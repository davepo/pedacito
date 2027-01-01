"""Extension capability contracts, deterministic effect-unwind and offline lifecycle.

An extension is an ordinary ``pedacito-package.toml`` folder (``kind``
``extension``/``command``/``tool``/``panel``/...).  Discovery is inert: only the
manifest is read.  Loading is explicit (``enable``/``load``), installs are
offline (local directory or a bundled starter extension), and every effect an
extension creates (tool, hook, listener, timer, panel, cleanup) is registered
through a scoped :class:`ExtensionContext` that unwinds all of it in reverse
dependency order on unload, disable, rollback, crash or test.

The extension context never exposes ``PolicyEngine`` or ``surrogate_proxy`` and
the loader verifies those boundaries were not mutated by an extension.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]

from . import fileio, pkg_manifest, safety, security

SUPPORTED_API_VERSION = 1
EXTENSION_LOCK_FILENAME = "extensions.lock.json"
STARTER_EXTENSIONS_DIRNAME = "starter_extensions"
DEFAULT_LOAD_TIMEOUT = 5.0
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_POLICY_GUARDED_ATTRS = (
    "PolicyEngine", "_KNOWN_CAPABILITIES", "_MUTATING_CAPABILITIES",
    "_WORKSPACE_MUTATING", "_READ_ONLY_ROLES", "PERMISSION_MODES",
    "APPROVAL_POLICIES", "SANDBOX_MODES", "_SANDBOX_MODE_STRICTNESS",
    "_STRICTNESS", "_MODE_STRICTNESS", "_APPROVAL_STRICTNESS",
)
_SURROGATE_GUARDED_ATTRS = (
    "_CREDENTIALS", "_HOST_CREDENTIALS", "_GLOBAL_APPROVED_HOSTS",
    "_LOCK", "_DEFAULT_LOCK", "_DEFAULT_PROXY",
    "SURROGATE_PREFIX", "SURROGATE_HEADER", "DEFAULT_HEADER",
    "DEFAULT_TEMPLATE",
)


class ExtensionError(ValueError):
    """Base error for invalid extension manifests or lifecycle operations."""


class ExtensionCompatibilityError(ExtensionError):
    """The extension targets an unsupported API or Pedacito version."""


class ExtensionDeniedError(PermissionError):
    """The extension attempted an action it did not declare permission for."""


@dataclass(frozen=True)
class CapabilityManifest:
    """Versioned, inert capability contract for one extension."""

    name: str
    version: str
    runtime: str
    api_version: int
    source: str
    permissions: tuple[str, ...]
    service_dependencies: tuple[str, ...]
    kind: str
    description: str
    capabilities: tuple[str, ...]
    entry_points: dict[str, str] = field(default_factory=dict)
    path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "runtime": self.runtime,
            "api_version": self.api_version,
            "source": self.source,
            "permissions": list(self.permissions),
            "service_dependencies": list(self.service_dependencies),
            "kind": self.kind,
            "description": self.description,
            "capabilities": list(self.capabilities),
            "entry_points": dict(self.entry_points),
            "path": self.path,
        }


def _manifest_root(path: Path | str) -> tuple[Path, Path]:
    manifest_path = pkg_manifest._manifest_path(path)
    root = (manifest_path.parent if manifest_path.is_file()
            else manifest_path)
    return manifest_path, root


def load_capability_manifest(path: Path | str) -> CapabilityManifest:
    """Read and validate one extension manifest without running any code.

    Unsupported ``api_version`` and an incompatible ``min_pedacito_version``
    raise :class:`ExtensionCompatibilityError`; other validation problems raise
    :class:`ExtensionError` (both are ``ValueError`` subclasses).
    """
    try:
        manifest_path, root = _manifest_root(path)
    except security.SecurityError as exc:
        raise ExtensionError(f"invalid extension path: {exc}") from exc
    except ValueError as exc:
        text = str(exc)
        if "api_version" in text or "min_pedacito_version" in text:
            raise ExtensionCompatibilityError(text) from exc
        raise ExtensionError(text) from exc
    except OSError as exc:
        raise ExtensionError(f"cannot read extension manifest: {exc}") from exc
    try:
        manifest = pkg_manifest.load_manifest(manifest_path)
    except security.SecurityError as exc:
        raise ExtensionError(f"invalid extension manifest: {exc}") from exc
    except ValueError as exc:
        text = str(exc)
        if "api_version" in text or "min_pedacito_version" in text:
            raise ExtensionCompatibilityError(text) from exc
        raise ExtensionError(text) from exc
    except OSError as exc:
        raise ExtensionError(f"cannot read extension manifest: {exc}") from exc
    if manifest.api_version != SUPPORTED_API_VERSION:
        raise ExtensionCompatibilityError(
            f"incompatible api_version {manifest.api_version}; supported: "
            f"{SUPPORTED_API_VERSION}")
    return CapabilityManifest(
        name=manifest.name,
        version=manifest.version,
        runtime=manifest.runtime,
        api_version=manifest.api_version,
        source=manifest.source,
        permissions=tuple(manifest.permissions),
        service_dependencies=tuple(manifest.service_dependencies),
        kind=manifest.kind,
        description=manifest.description,
        capabilities=tuple(manifest.capabilities),
        entry_points=dict(manifest.entry_points),
        path=root.as_posix(),
    )


# --------------------------------------------------------------------------- #
# deterministic effect-unwind context
# --------------------------------------------------------------------------- #

class _Registration:
    __slots__ = ("kind", "name", "fn", "dependencies", "capabilities",
                 "meta", "order", "timer", "stop_event", "_schedule",
                 "_tick")

    def __init__(self, kind: str, name: str, fn: Callable, *,
                 dependencies=(), capabilities=(), meta=None,
                 order: int = 0):
        self.kind = kind
        self.name = name
        self.fn = fn
        self.dependencies = tuple(dependencies)
        self.capabilities = tuple(capabilities)
        self.meta = dict(meta or {})
        self.order = order
        self.timer: threading.Timer | None = None
        self.stop_event: threading.Event | None = None
        self._schedule = None
        self._tick = None

    @property
    def is_alive(self) -> bool:
        timer = self.timer
        try:
            return bool(timer is not None and timer.is_alive())
        except Exception:
            return False


class ExtensionContext:
    """Scoped registration surface handed to an extension's ``register(ctx)``.

    Every managed effect is tracked and unwound deterministically in reverse
    dependency order.  Calling :meth:`unwind` more than once is safe and
    idempotent; after unwinding ``active_count`` is always zero.
    """

    def __init__(self, manifest: CapabilityManifest, *,
                 env: dict[str, str] | None = None):
        if not isinstance(manifest, CapabilityManifest):
            raise ExtensionError("ExtensionContext requires a CapabilityManifest")
        self.manifest = manifest
        self._regs: dict[str, _Registration] = {}
        self._order: list[_Registration] = []
        self._resource_cleanups: list[Callable[[], Any]] = []
        self._errors: list[str] = []
        self.activities: list[dict[str, Any]] = []
        self.state = "mounted"
        self.error = ""
        self._mounted = True
        self._unwound = False
        self._env = dict(env or {})

    # -- metadata / permissions -------------------------------------------
    @property
    def name(self) -> str:
        return self.manifest.name

    @property
    def version(self) -> str:
        return self.manifest.version

    @property
    def permissions(self) -> tuple[str, ...]:
        return tuple(self.manifest.permissions)

    @property
    def env(self) -> dict[str, str]:
        """A sanitized copy of the environment (never raw credentials)."""
        return dict(self._env)

    @property
    def errors(self) -> list[str]:
        return list(self._errors)

    def check_permission(self, capability: str) -> bool:
        """True only when the manifest explicitly grants ``capability``."""
        return isinstance(capability, str) and capability in self.manifest.permissions

    def require_permission(self, capability: str) -> None:
        if not self.check_permission(capability):
            raise ExtensionDeniedError(
                f"extension {self.manifest.name!r} does not declare "
                f"permission {capability!r}")

    def record_activity(self, action: str, *, capability: str | None = None,
                        **fields: Any) -> dict[str, Any]:
        """Record a permission-checked action; raises on undeclared capability."""
        if capability:
            self.require_permission(capability)
        record = {
            "action": safety.redact(str(action or "")),
            "capability": capability or "",
            **{str(k): _sanitize_export(v) for k, v in fields.items()},
        }
        self.activities.append(record)
        if len(self.activities) > 200:
            del self.activities[:-200]
        return record

    # -- registration ------------------------------------------------------
    def _ensure_mounted(self) -> None:
        if not self._mounted or self.state != "mounted":
            raise ExtensionError(
                f"extension context for {self.manifest.name!r} is not mounted "
                f"(state={self.state})")

    @staticmethod
    def _clean_name(name: Any, what: str = "registration") -> str:
        text = str(name or "").strip()
        if not text or not _NAME_RE.fullmatch(text):
            raise ExtensionError(f"invalid {what} name: {name!r}")
        return text

    @staticmethod
    def _clean_dependencies(dependencies: Any) -> tuple[str, ...]:
        if dependencies is None:
            return ()
        if isinstance(dependencies, str):
            dependencies = (dependencies,)
        if not isinstance(dependencies, (list, tuple, set, frozenset)):
            raise ExtensionError("dependencies must be a sequence of names")
        out: list[str] = []
        for dep in dependencies:
            if not isinstance(dep, str) or not dep.strip():
                raise ExtensionError("dependency names must be non-empty strings")
            text = dep.strip()
            if text not in out:
                out.append(text)
        return tuple(out)

    @staticmethod
    def _clean_capabilities(capabilities: Any) -> tuple[str, ...]:
        if capabilities is None:
            return ()
        if isinstance(capabilities, str):
            capabilities = (capabilities,)
        if not isinstance(capabilities, (list, tuple, set, frozenset)):
            raise ExtensionError("capabilities must be a sequence of strings")
        out: list[str] = []
        for cap in capabilities:
            if not isinstance(cap, str) or not cap.strip():
                raise ExtensionError("capabilities must be non-empty strings")
            text = cap.strip()
            if text not in out:
                out.append(text)
        return tuple(out)

    def _add(self, reg: _Registration) -> _Registration:
        if reg.name in self._regs:
            raise ExtensionError(f"registration already exists: {reg.name}")
        reg.order = len(self._order)
        self._regs[reg.name] = reg
        self._order.append(reg)
        return reg

    def register_tool(self, name: str, fn: Callable, *,
                      capabilities: tuple[str, ...] | list[str] = (),
                      dependencies: tuple[str, ...] | list[str] = (),
                      description: str = "") -> Callable:
        self._ensure_mounted()
        key = self._clean_name(name, "tool")
        if not callable(fn):
            raise ExtensionError(f"tool {key!r} must be callable")
        caps = self._clean_capabilities(capabilities)
        for cap in caps:
            self.require_permission(cap)
        deps = self._clean_dependencies(dependencies)
        reg = _Registration("tool", key, fn, dependencies=deps,
                            capabilities=caps,
                            meta={"description": str(description or "")})
        self._add(reg)
        return fn

    def register_hook(self, name: str, fn: Callable, *, event: str = "",
                      dependencies: tuple[str, ...] | list[str] = ()) -> Callable:
        self._ensure_mounted()
        key = self._clean_name(name, "hook")
        if not callable(fn):
            raise ExtensionError(f"hook {key!r} must be callable")
        deps = self._clean_dependencies(dependencies)
        self._add(_Registration("hook", key, fn, dependencies=deps,
                                meta={"event": str(event or "")}))
        return fn

    def register_listener(self, name: str, fn: Callable, *, event: str = "",
                          dependencies: tuple[str, ...] | list[str] = ()) -> Callable:
        self._ensure_mounted()
        key = self._clean_name(name, "listener")
        if not callable(fn):
            raise ExtensionError(f"listener {key!r} must be callable")
        deps = self._clean_dependencies(dependencies)
        self._add(_Registration("listener", key, fn, dependencies=deps,
                                meta={"event": str(event or "")}))
        return fn

    def register_timer(self, name: str, fn: Callable, *, interval: float = 1.0,
                       dependencies: tuple[str, ...] | list[str] = ()) -> Callable:
        self._ensure_mounted()
        key = self._clean_name(name, "timer")
        if not callable(fn):
            raise ExtensionError(f"timer {key!r} must be callable")
        try:
            value = float(interval)
        except (TypeError, ValueError) as exc:
            raise ExtensionError(
                f"timer {key!r} interval must be a positive number") from exc
        if not math.isfinite(value) or value <= 0:
            raise ExtensionError(
                f"timer {key!r} interval must be a positive finite number")
        deps = self._clean_dependencies(dependencies)
        reg = _Registration("timer", key, fn, dependencies=deps,
                            meta={"interval": value})
        self._add(reg)
        self._start_timer(reg)
        return fn

    def register_panel(self, name: str, provider: Callable | dict, *,
                       dependencies: tuple[str, ...] | list[str] = ()) -> Callable | dict:
        self._ensure_mounted()
        key = self._clean_name(name, "panel")
        if not callable(provider) and not isinstance(provider, dict):
            raise ExtensionError(
                f"panel {key!r} provider must be callable or a dict")
        deps = self._clean_dependencies(dependencies)
        self._add(_Registration("panel", key, provider, dependencies=deps))
        return provider

    def register_cleanup(self, name: str, fn: Callable, *,
                         dependencies: tuple[str, ...] | list[str] = ()) -> Callable:
        self._ensure_mounted()
        key = self._clean_name(name, "cleanup")
        if not callable(fn):
            raise ExtensionError(f"cleanup {key!r} must be callable")
        deps = self._clean_dependencies(dependencies)
        self._add(_Registration("cleanup", key, fn, dependencies=deps))
        return fn

    def _add_resource_cleanup(self, fn: Callable[[], Any]) -> None:
        if callable(fn):
            self._resource_cleanups.append(fn)

    # -- timers ------------------------------------------------------------
    def _start_timer(self, reg: _Registration) -> None:
        interval = float(reg.meta["interval"])
        reg.stop_event = threading.Event()

        def tick() -> None:
            if reg.stop_event is None or reg.stop_event.is_set():
                return
            try:
                reg.fn()
            except BaseException as exc:  # never let a timer crash the host
                self._errors.append(safety.redact(
                    f"timer {reg.name!r} failed: {type(exc).__name__}: {exc}"))
            if reg.stop_event.is_set() or self.state != "mounted":
                return
            _schedule()

        def _schedule() -> None:
            if reg.stop_event is None or reg.stop_event.is_set():
                return
            timer = threading.Timer(interval, tick)
            timer.daemon = True
            timer.name = f"pdc-ext-timer-{self.manifest.name}-{reg.name}"
            reg.timer = timer
            timer.start()

        reg._tick = tick
        reg._schedule = _schedule
        _schedule()

    @staticmethod
    def _stop_timer(reg: _Registration) -> None:
        stop_event = reg.stop_event
        if stop_event is not None:
            stop_event.set()
        timer = reg.timer
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
            try:
                if timer.is_alive() and timer is not threading.current_thread():
                    timer.join(timeout=0.5)
            except Exception:
                pass

    # -- introspection -----------------------------------------------------
    def _active_regs(self, kind: str | None = None) -> list[_Registration]:
        return [reg for reg in self._order
                if (kind is None or reg.kind == kind)
                and reg.name in self._regs]

    @property
    def tools(self) -> dict[str, Callable]:
        return {reg.name: reg.fn for reg in self._active_regs("tool")}

    @property
    def hooks(self) -> dict[str, Callable]:
        return {reg.name: reg.fn for reg in self._active_regs("hook")}

    @property
    def listeners(self) -> dict[str, Callable]:
        return {reg.name: reg.fn for reg in self._active_regs("listener")}

    @property
    def timers(self) -> dict[str, _Registration]:
        return {reg.name: reg for reg in self._active_regs("timer")}

    @property
    def panels(self) -> dict[str, Callable | dict]:
        return {reg.name: reg.fn for reg in self._active_regs("panel")}

    @property
    def active_count(self) -> int:
        return len(self._regs)

    def registration_names(self) -> list[str]:
        return [reg.name for reg in self._active_regs()]

    def status_data(self) -> dict[str, Any]:
        """Status/metadata snapshot, including results from managed panels."""
        panels: dict[str, Any] = {}
        for reg in self._active_regs("panel"):
            provider = reg.fn
            try:
                value = provider() if callable(provider) else provider
                panels[reg.name] = (dict(value) if isinstance(value, dict)
                                    else {"value": _sanitize_export(value)})
            except Exception as exc:
                panels[reg.name] = {"error": safety.redact(
                    f"{type(exc).__name__}: {exc}")}
        return {
            "name": self.manifest.name,
            "version": self.manifest.version,
            "runtime": self.manifest.runtime,
            "api_version": self.manifest.api_version,
            "state": self.state,
            "active_registrations": self.active_count,
            "tools": sorted(self.tools),
            "hooks": sorted(self.hooks),
            "listeners": sorted(self.listeners),
            "timers": sorted(self.timers),
            "panels": panels,
            "error": self.error,
        }

    # -- unwind ------------------------------------------------------------
    def _dependency_order(self) -> list[_Registration]:
        by_name = {reg.name: reg for reg in self._order
                   if reg.name in self._regs}
        ordered: list[_Registration] = []
        visited: set[str] = set()
        visiting: set[str] = set()

        def visit(reg: _Registration) -> None:
            if reg.name in visited or reg.name in visiting:
                return
            visiting.add(reg.name)
            for dep in reg.dependencies:
                target = by_name.get(dep)
                if target is not None:
                    visit(target)
            visiting.discard(reg.name)
            visited.add(reg.name)
            ordered.append(reg)

        for reg in self._order:
            if reg.name in by_name:
                visit(reg)
        return ordered

    def unwind(self, *, crashed: bool = False) -> list[str]:
        """Unregister/stop every effect in reverse dependency order."""
        if self._unwound:
            if crashed:
                self.state = "crashed"
            return []
        self._unwound = True
        self._mounted = False
        unwound: list[str] = []
        for reg in reversed(self._dependency_order()):
            try:
                if reg.kind == "timer":
                    self._stop_timer(reg)
                elif reg.kind == "cleanup":
                    reg.fn()
            except BaseException as exc:
                self._errors.append(safety.redact(
                    f"cleanup for {reg.name!r} failed: "
                    f"{type(exc).__name__}: {exc}"))
            self._regs.pop(reg.name, None)
            unwound.append(reg.name)
        self._order.clear()
        self._regs.clear()
        for cleanup in reversed(self._resource_cleanups):
            try:
                cleanup()
            except Exception:
                pass
        self._resource_cleanups.clear()
        self.state = "crashed" if crashed else "unwound"
        try:
            _ACTIVE_CONTEXTS.discard(self)
        except Exception:
            pass
        return unwound


# --------------------------------------------------------------------------- #
# protected boundary snapshot/restore
# --------------------------------------------------------------------------- #

def _copy_value(value: Any) -> Any:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, tuple):
        return tuple(value)
    if isinstance(value, list):
        return list(value)
    if isinstance(value, (set, frozenset)):
        return type(value)(value)
    return value


def _capture_boundary() -> dict[str, Any]:
    from . import policy, surrogate_proxy
    snap: dict[str, Any] = {"policy": {}, "surrogate": {}}
    for name in _POLICY_GUARDED_ATTRS:
        obj = getattr(policy, name, None)
        snap["policy"][name] = {
            "ref": obj,
            "copy": _copy_value(obj),
            "id": id(obj),
        }
    for name in _SURROGATE_GUARDED_ATTRS:
        obj = getattr(surrogate_proxy, name, None)
        snap["surrogate"][name] = {
            "ref": obj,
            "copy": _copy_value(obj),
            "id": id(obj),
        }
    return snap


def _boundary_unchanged(snapshot: dict[str, Any]) -> bool:
    from . import policy, surrogate_proxy
    for module, key, names in (
            (policy, "policy", _POLICY_GUARDED_ATTRS),
            (surrogate_proxy, "surrogate", _SURROGATE_GUARDED_ATTRS)):
        for name in names:
            before = snapshot[key][name]
            current = getattr(module, name, None)
            if id(current) != before["id"]:
                return False
            if current != before["copy"] and not (
                    isinstance(current, (dict, list, set, tuple))
                    and current == before["copy"]):
                # For class/other objects equality is identity (checked above);
                # mutable containers are compared by value.
                if isinstance(before["copy"], (dict, list, set, tuple)):
                    return False
    return True


def _restore_boundary(snapshot: dict[str, Any]) -> None:
    from . import policy, surrogate_proxy
    for module, key, names in (
            (policy, "policy", _POLICY_GUARDED_ATTRS),
            (surrogate_proxy, "surrogate", _SURROGATE_GUARDED_ATTRS)):
        for name in names:
            before = snapshot[key][name]
            ref = before["ref"]
            current = getattr(module, name, None)
            try:
                if current is not ref:
                    setattr(module, name, ref)
                    current = ref
                copy = before["copy"]
                if isinstance(current, dict) and isinstance(copy, dict):
                    if current != copy:
                        current.clear()
                        current.update(copy)
                elif isinstance(current, list) and isinstance(copy, list):
                    if current != copy:
                        current[:] = copy
                elif isinstance(current, set) and isinstance(copy, set):
                    if current != copy:
                        current.clear()
                        current.update(copy)
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# global active-context registry (test cleanup / deterministic unwind)
# --------------------------------------------------------------------------- #

_ACTIVE_CONTEXTS: "weakref.WeakSet[ExtensionContext]" = weakref.WeakSet()
_ACTIVE_MANAGERS: "weakref.WeakSet[ExtensionManager]" = weakref.WeakSet()
_ACTIVE_BY_STORE: dict[tuple[str, str], ExtensionContext] = {}


def unwind_all() -> list[str]:
    """Unwind every mounted context across all managers; returns unwound names."""
    unwound: list[str] = []
    seen: set[int] = set()
    for ctx in list(_ACTIVE_BY_STORE.values()) + list(_ACTIVE_CONTEXTS):
        if id(ctx) in seen:
            continue
        seen.add(id(ctx))
        try:
            unwound.extend(ctx.unwind())
        except Exception:
            pass
        try:
            _ACTIVE_CONTEXTS.discard(ctx)
        except Exception:
            pass
    _ACTIVE_BY_STORE.clear()
    for manager in list(_ACTIVE_MANAGERS):
        for name, ctx in list(getattr(manager, "_contexts", {}).items()):
            if id(ctx) in seen:
                continue
            seen.add(id(ctx))
            try:
                if ctx.state == "mounted":
                    unwound.extend(ctx.unwind())
            except Exception:
                pass
        try:
            manager._contexts.clear()
        except Exception:
            pass
    return unwound


def reset_active_extensions() -> list[str]:
    """Test helper: unwind and clear all active extension contexts."""
    return unwind_all()


# --------------------------------------------------------------------------- #
# source staging / lockfile helpers
# --------------------------------------------------------------------------- #

def _starter_extensions_root() -> Path:
    return Path(__file__).resolve().parent / STARTER_EXTENSIONS_DIRNAME


def starter_extension_path(name: str | Path) -> Path | None:
    key = str(name or "").strip()
    if not _NAME_RE.fullmatch(key):
        return None
    root = _starter_extensions_root()
    if not root.is_dir():
        return None
    try:
        candidate = security.resolve_safe_path(root, key)
    except (security.SecurityError, OSError, ValueError):
        return None
    if not candidate.is_dir():
        return None
    if not (candidate / pkg_manifest.MANIFEST_FILENAME).is_file():
        return None
    return candidate


def _extensions_root(scope: str, root: Path | str | None) -> Path:
    if scope == "user":
        if root is not None:
            return Path(root).expanduser().resolve()
        from . import instance_paths
        return instance_paths.user_state_dir() / "extensions"
    if scope == "project":
        base = (Path(root).expanduser().resolve() if root is not None
                else Path.cwd().resolve())
        return base / ".pedacito" / "extensions"
    raise ValueError("scope must be 'user' or 'project'")


def _safe_name(name: Any) -> str:
    key = str(name or "").strip()
    if not _NAME_RE.fullmatch(key):
        raise ExtensionError(f"invalid extension name: {name!r}")
    return key


def _tree_digest(root: Path) -> str:
    from . import packages as packages_mod
    return packages_mod._tree_sha256(root)


def _remove_tree(path: Path) -> None:
    from . import packages as packages_mod
    packages_mod._remove_tree(path)


def _make_owner_writable(root: Path) -> None:
    """Give the owner write access to a staged/snapshot tree (no symlinks).

    Installed-wheel starter extensions are unpacked read-only (0555/0444).
    Copying such a source with ``shutil.copytree`` preserves those modes, so
    later directory replacement/removal/cleanup can fail with PermissionError.
    Only owner bits are added (rwx for dirs, rw for files); group/other bits
    are preserved and symlinks/reparse points are never followed or chmodded.
    """
    root = Path(root)
    try:
        root_lstat = root.lstat()
    except OSError:
        return
    if stat.S_ISLNK(root_lstat.st_mode):
        return
    paths: list[Path] = [root]
    for dirpath, dirnames, filenames in os.walk(
            root, topdown=True, followlinks=False):
        base = Path(dirpath)
        for name in list(dirnames):
            child = base / name
            if child.is_symlink() or security.is_junction_or_reparse(child):
                dirnames.remove(name)
                continue
            paths.append(child)
        for name in filenames:
            child = base / name
            if child.is_symlink() or security.is_junction_or_reparse(child):
                continue
            paths.append(child)
    for path in sorted(set(paths), key=lambda p: (len(p.parts), p.as_posix())):
        try:
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                continue
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISDIR(info.st_mode):
                wanted = mode | stat.S_IRWXU
            elif stat.S_ISREG(info.st_mode):
                wanted = mode | stat.S_IRUSR | stat.S_IWUSR
            else:
                continue
            if wanted != mode:
                os.chmod(path, wanted)
        except OSError:
            continue


def _copy_tree_writable(source: str | Path, target: str | Path, *,
                        ignore: Callable[[str, list[str]], set[str]] | None = None
                        ) -> Path:
    """Copy a tree and ensure the copied tree is owner-writable."""
    dst = Path(target)
    shutil.copytree(source, dst, ignore=ignore)
    _make_owner_writable(dst)
    return dst


def _stage_local_source(source: str | Path, temp_root: Path
                        ) -> tuple[Path, str, bool]:
    """Copy a local/bundled extension source into ``temp_root`` safely.

    Returns ``(staged_dir, normalized_source, bundled)``.
    """
    raw = str(source)
    candidate = Path(raw).expanduser()
    bundled = False
    if not candidate.exists():
        starter = starter_extension_path(raw)
        if starter is None:
            raise ExtensionError(f"extension source not found: {raw}")
        candidate = starter
        bundled = True
    try:
        if candidate.is_absolute():
            source_path = security.resolve_safe_path(candidate.parent,
                                                     candidate.name)
        else:
            source_path = security.resolve_safe_path(Path.cwd(), candidate)
    except security.SecurityError as exc:
        raise ExtensionError(f"unsafe extension source path: {exc}") from exc
    if candidate.is_symlink() or security.is_junction_or_reparse(candidate):
        raise ExtensionError("extension source may not be a symlink/junction")
    if not source_path.is_dir():
        raise ExtensionError(
            f"extension source is not a directory: {source_path}")
    for item in source_path.rglob("*"):
        if item.is_symlink() or security.is_junction_or_reparse(item):
            raise ExtensionError(
                "extension source contains a link/reparse point: "
                f"{item.relative_to(source_path).as_posix()}")
    staged = temp_root / "extension"
    # Bytecode caches are build artifacts, not source: excluding them keeps
    # the lockfile sha256 reproducible across machines/checkouts even when a
    # local source tree carries a stale __pycache__.
    _copy_tree_writable(
        source_path, staged,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
    normalized = (f"bundled:{source_path.name}" if bundled
                  else source_path.as_posix())
    return staged, normalized, bundled


def _lock_entry(manifest: CapabilityManifest, source: str,
                digest: str, *, enabled: bool = False) -> dict[str, Any]:
    return {
        "version": manifest.version,
        "api_version": manifest.api_version,
        "runtime": manifest.runtime,
        "source": safety.redact(str(source or "")),
        "sha256": str(digest),
        "enabled": bool(enabled),
        "permissions": list(manifest.permissions),
        "service_dependencies": list(manifest.service_dependencies),
    }


def _sanitize_url_credentials(text: str) -> str:
    def replace(match: "re.Match[str]") -> str:
        raw = match.group(0)
        try:
            parsed = urlsplit(raw)
            host = parsed.hostname or ""
            if parsed.port:
                host = f"{host}:{parsed.port}"
            return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
        except Exception:
            return "[REDACTED]"
    return re.sub(r"https?://[^\s\"'<>]+", replace, text)


def _sanitize_export(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _sanitize_export(v) for k, v in sorted(
            value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_sanitize_export(v) for v in value]
    if isinstance(value, (str, Path)):
        text = _sanitize_url_credentials(str(value))
        try:
            return safety.redact_for_export(text)
        except Exception:
            return safety.redact(safety.redact_private_paths(text))
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _sanitize_export(str(value))


def _sanitized_env(cfg=None) -> dict[str, str]:
    try:
        if cfg is not None:
            from . import safety as safety_mod
            return dict(safety_mod.child_env(cfg))
        from . import surrogate_proxy
        return dict(surrogate_proxy.sanitize_env())
    except Exception:
        return {}


# --------------------------------------------------------------------------- #
# extension loading (crash-isolated, in-process)
# --------------------------------------------------------------------------- #

def _unique_module_name(manifest: CapabilityManifest, target: Path) -> str:
    digest = hashlib.sha256(
        f"{manifest.name}:{manifest.version}:{target.as_posix()}".encode(
            "utf-8")).hexdigest()[:12]
    return f"_pedacito_ext_{re.sub(r'[^A-Za-z0-9_]', '_', manifest.name)}_" \
           f"{digest}"


def _resolve_entrypoint(manifest: CapabilityManifest, target: Path
                        ) -> tuple[str, Path]:
    entry_points = manifest.entry_points or {}
    priority = ("main", "tool", "command", "panel")
    key = next((name for name in priority if name in entry_points), None)
    if key is None and entry_points:
        key = sorted(entry_points)[0]
    if key is None:
        raise ExtensionError(
            f"python extension {manifest.name!r} declares no entry_points")
    rel = str(entry_points[key])
    try:
        resolved = security.resolve_safe_path(target, rel)
    except (security.SecurityError, OSError, ValueError) as exc:
        raise ExtensionError(
            f"entry point {rel!r} escapes extension {manifest.name!r}: {exc}"
        ) from exc
    if resolved.is_dir():
        idx = security.resolve_safe_path(resolved, "__init__.py")
        if idx.is_file():
            resolved = idx
    if not resolved.is_file():
        raise ExtensionError(
            f"entry point {rel!r} for extension {manifest.name!r} is missing")
    if not resolved.resolve().is_relative_to(target.resolve()):
        raise ExtensionError(
            f"entry point {rel!r} escapes extension {manifest.name!r}")
    return key, resolved


def _run_python_entrypoint(manifest: CapabilityManifest, target: Path,
                           ctx: ExtensionContext, *,
                           timeout: float | None = DEFAULT_LOAD_TIMEOUT) -> None:
    _key, ep_path = _resolve_entrypoint(manifest, target)
    result: dict[str, Any] = {"error": None}

    def runner() -> None:
        added_path = False
        before_modules = set(sys.modules)
        old_dont_write = sys.dont_write_bytecode
        module_name = _unique_module_name(manifest, ep_path)
        try:
            sys.dont_write_bytecode = True
            sys.path.insert(0, str(target))
            added_path = True
            spec = importlib.util.spec_from_file_location(module_name, ep_path)
            if spec is None or spec.loader is None:
                raise ExtensionError(
                    f"cannot create import spec for {ep_path.name}")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
            register = getattr(module, "register", None)
            if callable(register):
                register(ctx)
        except BaseException as exc:  # recorded; never propagates to host
            result["error"] = exc
        finally:
            sys.dont_write_bytecode = old_dont_write
            if added_path:
                try:
                    sys.path.remove(str(target))
                except ValueError:
                    pass
            # Remove modules imported from this extension root so a later
            # upgrade/unload starts from a clean import state.
            for mod_name in list(sys.modules):
                if mod_name in before_modules:
                    continue
                mod = sys.modules.get(mod_name)
                mod_file = getattr(mod, "__file__", "") or ""
                if mod_name == module_name:
                    sys.modules.pop(mod_name, None)
                    continue
                try:
                    if mod_file and Path(mod_file).resolve().is_relative_to(
                            target.resolve()):
                        sys.modules.pop(mod_name, None)
                except Exception:
                    pass

    if timeout is not None and float(timeout) > 0:
        thread = threading.Thread(
            target=runner, daemon=True,
            name=f"pdc-ext-load-{manifest.name}")
        thread.start()
        thread.join(float(timeout))
        if thread.is_alive():
            raise TimeoutError(
                f"extension {manifest.name!r} load timed out after "
                f"{float(timeout):g}s")
    else:
        runner()
    error = result.get("error")
    if error is not None:
        raise error


# --------------------------------------------------------------------------- #
# extension manager
# --------------------------------------------------------------------------- #

class ExtensionManager:
    """Offline lifecycle manager for one user or project extension store."""

    def __init__(self, root: Path | str | None = None, *, scope: str = "user",
                 cfg=None, load_timeout: float | None = DEFAULT_LOAD_TIMEOUT):
        if scope not in ("user", "project"):
            raise ValueError("scope must be 'user' or 'project'")
        self.scope = scope
        self.root = (Path(root).expanduser().resolve() if root is not None
                     else None)
        self.store_root = _extensions_root(scope, root)
        self.cfg = cfg
        self.load_timeout = load_timeout
        self._contexts: dict[str, ExtensionContext] = {}
        self._lock = threading.RLock()
        _ACTIVE_MANAGERS.add(self)

    def _ctx_key(self, name: str) -> tuple[str, str]:
        try:
            store = self.store_root.resolve().as_posix()
        except Exception:
            store = self.store_root.as_posix()
        return store, name

    def _get_ctx(self, name: str) -> ExtensionContext | None:
        ctx = self._contexts.get(name)
        if ctx is not None:
            return ctx
        ctx = _ACTIVE_BY_STORE.get(self._ctx_key(name))
        if ctx is not None:
            self._contexts[name] = ctx
        return ctx

    def _set_ctx(self, name: str, ctx: ExtensionContext) -> None:
        self._contexts[name] = ctx
        _ACTIVE_BY_STORE[self._ctx_key(name)] = ctx
        if ctx.state == "mounted":
            _ACTIVE_CONTEXTS.add(ctx)

    def _pop_ctx(self, name: str) -> ExtensionContext | None:
        ctx = self._contexts.pop(name, None)
        stored = _ACTIVE_BY_STORE.pop(self._ctx_key(name), None)
        return ctx if ctx is not None else stored

    # -- paths & lockfile --------------------------------------------------
    @property
    def lock_path(self) -> Path:
        return self.store_root / EXTENSION_LOCK_FILENAME

    def read_lock(self) -> dict[str, Any]:
        empty = {"schema_version": 1, "extensions": {}}
        try:
            if not self.store_root.is_dir():
                return empty
            lock_path = security.resolve_safe_path(
                self.store_root, EXTENSION_LOCK_FILENAME)
            data = json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, security.SecurityError):
            return empty
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            return empty
        extensions = data.get("extensions")
        if not isinstance(extensions, dict):
            return empty
        return data

    def _normalized_lock(self, data: dict[str, Any]) -> dict[str, Any]:
        extensions = data.get("extensions") if isinstance(data, dict) else {}
        out_ext: dict[str, Any] = {}
        for name, entry in sorted((extensions or {}).items()):
            if not isinstance(name, str) or not isinstance(entry, dict):
                continue
            out_ext[name] = {
                "version": str(entry.get("version") or ""),
                "api_version": int(entry.get("api_version")
                                   or SUPPORTED_API_VERSION),
                "runtime": str(entry.get("runtime") or "declarative"),
                "source": safety.redact(str(entry.get("source") or "")),
                "sha256": str(entry.get("sha256") or ""),
                "enabled": bool(entry.get("enabled", False)),
                "permissions": [str(p) for p in (entry.get("permissions") or [])],
                "service_dependencies": [
                    str(d) for d in (entry.get("service_dependencies") or [])],
            }
        return {"schema_version": 1, "extensions": out_ext}

    def write_lock(self, data: dict[str, Any] | None = None) -> Path:
        if data is None:
            data = self.read_lock()
        normalized = self._normalized_lock(data)
        self.store_root.mkdir(parents=True, exist_ok=True)
        lock_path = security.resolve_safe_path(
            self.store_root, EXTENSION_LOCK_FILENAME)
        allowed, reason = security.check_sensitive_write(
            self.store_root, EXTENSION_LOCK_FILENAME, action="write")
        if not allowed:
            raise ExtensionError(reason)
        payload = json.dumps(normalized, indent=2, sort_keys=True).encode("utf-8")
        fileio.write_bytes(lock_path, payload)
        return lock_path

    def verify_lock(self) -> dict[str, Any]:
        lock = self.read_lock()
        errors: list[str] = []
        checked = 0
        for name, entry in sorted(lock["extensions"].items()):
            checked += 1
            if not _NAME_RE.fullmatch(name):
                errors.append(f"{name}: invalid extension name")
                continue
            try:
                target = security.resolve_safe_path(self.store_root, name)
            except (security.SecurityError, OSError, ValueError) as exc:
                errors.append(f"{name}: unsafe installed path: {exc}")
                continue
            if not target.is_dir():
                errors.append(f"{name}: installed extension directory is missing")
                continue
            try:
                manifest = load_capability_manifest(target)
            except (ExtensionError, OSError, ValueError) as exc:
                errors.append(f"{name}: manifest unreadable ({exc})")
                continue
            if manifest.version != str(entry.get("version") or ""):
                errors.append(
                    f"{name}: version mismatch (installed {manifest.version!r}, "
                    f"locked {entry.get('version')!r})")
            try:
                digest = _tree_digest(target)
            except (OSError, ValueError) as exc:
                errors.append(f"{name}: tree invalid ({exc})")
                continue
            if entry.get("sha256") and digest != str(entry.get("sha256")):
                errors.append(f"{name}: sha256 mismatch")
        return {"ok": not errors, "checked": checked, "errors": errors}

    # -- discovery / listing ----------------------------------------------
    @staticmethod
    def _manifest_info(manifest: CapabilityManifest, *, source: str,
                       path: Path, installed: bool, enabled: bool,
                       status: str, bundled: bool = False) -> dict[str, Any]:
        return {
            "name": manifest.name,
            "version": manifest.version,
            "api_version": manifest.api_version,
            "runtime": manifest.runtime,
            "source": manifest.source or source,
            "permissions": list(manifest.permissions),
            "service_dependencies": list(manifest.service_dependencies),
            "kind": manifest.kind,
            "description": manifest.description,
            "capabilities": list(manifest.capabilities),
            "entry_points": dict(manifest.entry_points),
            "path": path.as_posix(),
            "installed": bool(installed),
            "enabled": bool(enabled),
            "status": status,
            "bundled": bool(bundled),
            "valid": True,
            "ok": True,
            "errors": [],
        }

    def discover(self) -> list[dict[str, Any]]:
        """Inertly discover store and bundled starter extensions.

        Never imports/executes extension code and never raises for one malformed
        entry: invalid manifests are returned as rows with ``ok=False`` and an
        ``error`` message so discovery/startup cannot be blocked.
        """
        lock = self.read_lock()
        entries = lock["extensions"]
        rows: list[dict[str, Any]] = []
        if self.store_root.is_dir():
            try:
                children = sorted(self.store_root.iterdir(),
                                  key=lambda p: p.name)
            except OSError as exc:
                rows.append({
                    "name": "", "path": self.store_root.as_posix(),
                    "source": "store", "bundled": False, "installed": False,
                    "valid": False, "ok": False,
                    "error": f"cannot read extension store: {exc}",
                    "errors": [f"cannot read extension store: {exc}"],
                })
                children = []
            for child in children:
                name = child.name
                if name.startswith(".") or name == EXTENSION_LOCK_FILENAME:
                    continue
                if not child.is_dir():
                    continue
                entry = entries.get(name)
                installed = isinstance(entry, dict)
                try:
                    manifest = load_capability_manifest(child)
                    status = "disabled"
                    if installed:
                        ctx = self._get_ctx(manifest.name)
                        if ctx is not None and ctx.state == "crashed":
                            status = "crashed"
                        elif ctx is not None and ctx.state == "mounted":
                            status = "mounted"
                        elif entry and entry.get("enabled"):
                            status = "installed"
                    rows.append(self._manifest_info(
                        manifest, source="store", path=child,
                        installed=installed,
                        enabled=bool(entry.get("enabled")) if installed else False,
                        status=status))
                except BaseException as exc:
                    message = safety.redact(str(exc))
                    rows.append({
                        "name": name,
                        "path": child.as_posix(),
                        "source": "store",
                        "bundled": False,
                        "installed": installed,
                        "enabled": bool(entry.get("enabled")) if installed else False,
                        "valid": False,
                        "ok": False,
                        "error": message,
                        "errors": [message],
                    })
        # Discover bundled starters without executing any of them.
        starter_root = _starter_extensions_root()
        if starter_root.is_dir():
            try:
                starter_children = sorted(starter_root.iterdir(),
                                          key=lambda p: p.name)
            except OSError:
                starter_children = []
            for child in starter_children:
                if not child.is_dir() or child.name.startswith("."):
                    continue
                try:
                    manifest = load_capability_manifest(child)
                    installed = manifest.name in entries
                    status = "disabled"
                    if installed and entries.get(manifest.name, {}).get("enabled"):
                        status = "installed"
                    ctx = self._get_ctx(manifest.name)
                    if ctx is not None:
                        status = ("crashed" if ctx.state == "crashed"
                                  else "mounted" if ctx.state == "mounted"
                                  else status)
                    rows.append(self._manifest_info(
                        manifest, source=f"bundled:{manifest.name}",
                        path=child, installed=installed,
                        enabled=bool(entries.get(manifest.name, {}).get(
                            "enabled")) if installed else False,
                        status=status, bundled=True))
                except BaseException as exc:
                    message = safety.redact(str(exc))
                    rows.append({
                        "name": child.name,
                        "path": child.as_posix(),
                        "source": f"bundled:{child.name}",
                        "bundled": True, "installed": False, "enabled": False,
                        "valid": False, "ok": False,
                        "error": message, "errors": [message],
                    })
        return rows

    def _info_for_entry(self, name: str, entry: dict[str, Any],
                        manifest: CapabilityManifest | None = None,
                        path: Path | None = None) -> dict[str, Any]:
        ctx = self._get_ctx(name)
        status = "disabled"
        if ctx is not None and ctx.state == "crashed":
            status = "crashed"
        elif ctx is not None and ctx.state == "mounted":
            status = "mounted"
        elif entry.get("enabled"):
            status = "installed"
        info = {
            "name": name,
            "version": (manifest.version if manifest else
                        str(entry.get("version") or "")),
            "api_version": (manifest.api_version if manifest else
                            int(entry.get("api_version")
                                or SUPPORTED_API_VERSION)),
            "runtime": (manifest.runtime if manifest else
                        str(entry.get("runtime") or "declarative")),
            "permissions": list(manifest.permissions if manifest else
                                (entry.get("permissions") or [])),
            "service_dependencies": list(
                manifest.service_dependencies if manifest else
                (entry.get("service_dependencies") or [])),
            "source": safety.redact(str(entry.get("source") or "")),
            "enabled": bool(entry.get("enabled")),
            "status": status,
            "active_registrations": ctx.active_count if ctx is not None else 0,
            "path": (path.as_posix() if path is not None else ""),
            "sha256": str(entry.get("sha256") or ""),
            "scope": self.scope,
        }
        if ctx is not None and ctx.error:
            info["error"] = ctx.error
        return info

    def list_installed(self) -> list[dict[str, Any]]:
        lock = self.read_lock()
        out: list[dict[str, Any]] = []
        for name, entry in sorted(lock["extensions"].items()):
            if not _NAME_RE.fullmatch(name) or not isinstance(entry, dict):
                continue
            target = None
            manifest = None
            try:
                target = security.resolve_safe_path(self.store_root, name)
                if target.is_dir():
                    manifest = load_capability_manifest(target)
            except (ExtensionError, security.SecurityError, OSError, ValueError):
                pass
            if target is None:
                target = self.store_root / name
            out.append(self._info_for_entry(name, entry, manifest, target))
        return out

    # -- install / upgrade / rollback / remove -----------------------------
    def _prepare_source(self, source: str | Path, temp_root: Path
                        ) -> tuple[Path, str, CapabilityManifest, str]:
        staged, normalized, bundled = _stage_local_source(source, temp_root)
        manifest = load_capability_manifest(staged)
        if bundled:
            normalized = f"bundled:{manifest.name}"
        _safe_name(manifest.name)
        digest = _tree_digest(staged)
        return staged, normalized, manifest, digest

    def install(self, source: str | Path, *, trust: bool = False,
                dry_run: bool = False) -> dict[str, Any]:
        """Install an offline local directory or bundled starter extension."""
        text = str(source)
        lowered = text.lower()
        if lowered.startswith(("http://", "https://", "git+", "git@")):
            raise ExtensionError(
                "offline install only supports a local directory or a bundled "
                "starter extension name")
        with tempfile.TemporaryDirectory(prefix=".pdc-ext-install-") as temp:
            staged, normalized, manifest, digest = self._prepare_source(
                source, Path(temp))
            lock = self.read_lock()
            if manifest.name in lock["extensions"]:
                raise ExtensionError(
                    f"extension is already installed: {manifest.name} "
                    "(use upgrade to replace)")
            target = self.store_root / manifest.name
            if target.exists():
                raise ExtensionError(
                    f"extension is already installed: {manifest.name} "
                    "(use upgrade to replace)")
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "name": manifest.name,
                    "version": manifest.version,
                    "api_version": manifest.api_version,
                    "runtime": manifest.runtime,
                    "source": safety.redact(normalized),
                    "sha256": digest,
                    "enabled": False,
                    "status": "not-installed",
                    "permissions": list(manifest.permissions),
                    "service_dependencies": list(manifest.service_dependencies),
                    "path": target.as_posix(),
                    "scope": self.scope,
                }
            self.store_root.mkdir(parents=True, exist_ok=True)
            target = security.resolve_safe_path(self.store_root, manifest.name)
            allowed, reason = security.check_sensitive_write(
                self.store_root, manifest.name, action="install")
            if not allowed:
                raise ExtensionError(reason)
            try:
                with tempfile.TemporaryDirectory(
                        prefix=".pdc-ext-stage-", dir=self.store_root) as stage:
                    install_stage = Path(stage) / manifest.name
                    _copy_tree_writable(staged, install_stage)
                    fileio._os_replace(install_stage, target)
                if trust:
                    try:
                        pkg_manifest.trust_manifest(target)
                    except Exception:
                        pass
                lock["extensions"][manifest.name] = _lock_entry(
                    manifest, normalized, digest, enabled=False)
                self.write_lock(lock)
            except Exception:
                _remove_tree(target)
                raise
            return self._info_for_entry(
                manifest.name, lock["extensions"][manifest.name],
                manifest, target)

    def _snapshot_dir(self, name: str, version: str) -> Path:
        return self.store_root / ".versions" / name / version

    def upgrade(self, source: str | Path) -> dict[str, Any]:
        """Replace an installed extension, snapshotting the previous version."""
        with tempfile.TemporaryDirectory(prefix=".pdc-ext-upgrade-") as temp:
            staged, normalized, manifest, digest = self._prepare_source(
                source, Path(temp))
            lock = self.read_lock()
            old_entry = lock["extensions"].get(manifest.name)
            if not isinstance(old_entry, dict):
                raise ExtensionError(
                    f"extension is not installed: {manifest.name} "
                    "(use install first)")
            if not self.store_root.is_dir():
                raise ExtensionError(
                    f"extension store is missing: {self.store_root}")
            target = security.resolve_safe_path(self.store_root, manifest.name)
            if not target.is_dir():
                raise ExtensionError(
                    f"installed extension directory is missing: {manifest.name}")
            old_manifest = load_capability_manifest(target)
            old_version = old_manifest.version
            was_enabled = bool(old_entry.get("enabled"))
            snapshot = self._snapshot_dir(manifest.name, old_version)
            versions_name = self.store_root / ".versions" / manifest.name
            versions_name.mkdir(parents=True, exist_ok=True)
            if snapshot.exists():
                _make_owner_writable(snapshot)
                _remove_tree(snapshot)
            _copy_tree_writable(target, snapshot)
            try:
                (versions_name / f"{old_version}.entry.json").write_text(
                    json.dumps(old_entry, indent=2, sort_keys=True),
                    encoding="utf-8")
            except OSError:
                pass
            if self._get_ctx(manifest.name) is not None:
                self.unload(manifest.name)
            backup = Path(temp) / "old-backup"
            _copy_tree_writable(target, backup)
            try:
                with tempfile.TemporaryDirectory(
                        prefix=".pdc-ext-stage-", dir=self.store_root) as stage:
                    install_stage = Path(stage) / manifest.name
                    _copy_tree_writable(staged, install_stage)
                    _make_owner_writable(target)
                    _remove_tree(target)
                    fileio._os_replace(install_stage, target)
                new_entry = _lock_entry(manifest, normalized, digest,
                                        enabled=was_enabled)
                lock["extensions"][manifest.name] = new_entry
                self.write_lock(lock)
                if was_enabled:
                    ctx = self.load(manifest.name)
                    if ctx.state == "crashed":
                        raise ExtensionError(
                            f"new version crashed while loading: {ctx.error}")
            except BaseException as exc:
                # Restore previous active version on any failure after swap.
                try:
                    if self._get_ctx(manifest.name) is not None:
                        self.unload(manifest.name)
                    _make_owner_writable(target)
                    _remove_tree(target)
                    _copy_tree_writable(backup, target)
                    lock = self.read_lock()
                    lock["extensions"][manifest.name] = dict(old_entry)
                    self.write_lock(lock)
                    if was_enabled:
                        self.load(manifest.name)
                except Exception:
                    pass
                if isinstance(exc, (ExtensionError,
                                    ExtensionCompatibilityError)):
                    raise
                raise ExtensionError(
                    f"upgrade failed for {manifest.name}: {exc}") from exc
            return self._info_for_entry(
                manifest.name, lock["extensions"][manifest.name],
                manifest, target)

    def rollback(self, name: str) -> dict[str, Any]:
        key = _safe_name(name)
        lock = self.read_lock()
        entry = lock["extensions"].get(key)
        if not isinstance(entry, dict):
            raise ExtensionError(f"extension is not installed: {key}")
        versions_name = self.store_root / ".versions" / key
        current_version = str(entry.get("version") or "")
        candidates: list[Path] = []
        if versions_name.is_dir():
            for child in versions_name.iterdir():
                if not child.is_dir() or child.name.startswith("."):
                    continue
                if child.name == current_version:
                    continue
                candidates.append(child)
        if not candidates:
            raise ExtensionError(
                f"no previous version snapshot available for extension: {key}")

        def sort_key(path: Path):
            parsed = pkg_manifest._version_key(path.name)
            return (parsed is not None, parsed or (), path.stat().st_mtime)

        candidates.sort(key=sort_key)
        snapshot = candidates[-1]
        snapshot_manifest = load_capability_manifest(snapshot)
        digest = _tree_digest(snapshot)
        sidecar = versions_name / f"{snapshot.name}.entry.json"
        old_source = snapshot_manifest.source
        if sidecar.is_file():
            try:
                side = json.loads(sidecar.read_text(encoding="utf-8"))
                if isinstance(side, dict) and side.get("source"):
                    old_source = str(side["source"])
            except (OSError, ValueError):
                pass
        if not old_source:
            old_source = str(entry.get("source") or "")
        was_enabled = bool(entry.get("enabled"))
        target = security.resolve_safe_path(self.store_root, key)
        if self._get_ctx(key) is not None:
            self.unload(key)
        allowed, reason = security.check_sensitive_write(
            self.store_root, key, action="rollback")
        if not allowed:
            raise ExtensionError(reason)
        with tempfile.TemporaryDirectory(
                prefix=".pdc-ext-rollback-", dir=self.store_root) as stage:
            restored = Path(stage) / key
            _copy_tree_writable(snapshot, restored)
            backup = None
            if target.is_dir():
                backup = Path(stage) / "current-backup"
                _copy_tree_writable(target, backup)
            try:
                _make_owner_writable(target)
                _remove_tree(target)
                fileio._os_replace(restored, target)
                new_entry = _lock_entry(
                    snapshot_manifest, old_source, digest,
                    enabled=was_enabled)
                lock["extensions"][key] = new_entry
                self.write_lock(lock)
                if was_enabled:
                    self.load(key)
            except BaseException as exc:
                try:
                    if backup is not None and backup.is_dir():
                        _make_owner_writable(target)
                        _remove_tree(target)
                        _copy_tree_writable(backup, target)
                    lock = self.read_lock()
                    lock["extensions"][key] = dict(entry)
                    self.write_lock(lock)
                    if was_enabled:
                        self.load(key)
                except Exception:
                    pass
                raise ExtensionError(
                    f"rollback failed for {key}: {exc}") from exc
        return self._info_for_entry(
            key, lock["extensions"][key], snapshot_manifest, target)

    def _pin_trust(self, target: Path) -> None:
        try:
            pkg_manifest.untrust_manifest(target)
        except Exception:
            pass

    def remove(self, name: str) -> bool:
        key = _safe_name(name)
        lock = self.read_lock()
        entry = lock["extensions"].get(key)
        if not isinstance(entry, dict):
            return False
        self.unload(key)
        if not self.store_root.is_dir():
            return False
        target = security.resolve_safe_path(self.store_root, key)
        if target == self.store_root:
            raise ExtensionError("refusing to remove the extension store root")
        allowed, reason = security.check_sensitive_write(
            self.store_root, key, action="remove")
        if not allowed:
            raise ExtensionError(reason)
        if target.exists():
            self._pin_trust(target)
            _make_owner_writable(target)
            _remove_tree(target)
        versions_name = self.store_root / ".versions" / key
        if versions_name.exists():
            try:
                safe_versions = security.resolve_safe_path(
                    self.store_root, Path(".versions") / key)
                _make_owner_writable(safe_versions)
                _remove_tree(safe_versions)
            except Exception:
                pass
        lock["extensions"].pop(key, None)
        self.write_lock(lock)
        return True

    uninstall = remove

    # -- load / mount / enable / disable ----------------------------------
    def load(self, name: str) -> ExtensionContext:
        """Mount one installed extension with crash isolation.

        Import/register errors (or timeouts/boundary violations) mark the
        context ``crashed`` and unwind every registration; they never raise.
        """
        key = _safe_name(name)
        with self._lock:
            lock = self.read_lock()
            entry = lock["extensions"].get(key)
            if not isinstance(entry, dict):
                raise ExtensionError(f"extension is not installed: {key}")
            if not self.store_root.is_dir():
                raise ExtensionError(
                    f"extension store is missing: {self.store_root}")
            target = security.resolve_safe_path(self.store_root, key)
            if not target.is_dir():
                raise ExtensionError(
                    f"installed extension directory is missing: {key}")
            manifest = load_capability_manifest(target)
            existing = self._get_ctx(key)
            if existing is not None and existing.state == "mounted":
                return existing
            if existing is not None:
                try:
                    existing.unwind(crashed=existing.state == "crashed")
                except Exception:
                    pass
                self._pop_ctx(key)
                _ACTIVE_CONTEXTS.discard(existing)
            expected_sha = str(entry.get("sha256") or "")
            if expected_sha:
                try:
                    actual_sha = _tree_digest(target)
                except (OSError, ValueError) as exc:
                    raise ExtensionError(
                        f"installed extension tree is invalid: {exc}") from exc
                if actual_sha != expected_sha:
                    raise ExtensionError(
                        f"installed extension tree checksum does not match the "
                        f"lockfile: {key}")
            ctx = ExtensionContext(manifest, env=_sanitized_env(self.cfg))
            snapshot = _capture_boundary()
            try:
                if manifest.runtime == "python":
                    _run_python_entrypoint(
                        manifest, target, ctx, timeout=self.load_timeout)
                    if not _boundary_unchanged(snapshot):
                        _restore_boundary(snapshot)
                        raise ExtensionError(
                            "extension mutated protected PolicyEngine/"
                            "surrogate_proxy boundary")
            except BaseException as exc:
                message = safety.redact(
                    f"{type(exc).__name__}: {exc}")
                ctx.error = message
                ctx._errors.append(message)
                ctx.unwind(crashed=True)
                self._set_ctx(key, ctx)
                _ACTIVE_CONTEXTS.discard(ctx)
                return ctx
            self._set_ctx(key, ctx)
            return ctx

    def unload(self, name: str) -> list[str]:
        key = _safe_name(name)
        with self._lock:
            ctx = self._pop_ctx(key)
            if ctx is None:
                return []
            try:
                unwound = ctx.unwind()
            except Exception:
                unwound = []
            _ACTIVE_CONTEXTS.discard(ctx)
            return unwound

    def enable(self, name: str) -> dict[str, Any]:
        key = _safe_name(name)
        with self._lock:
            lock = self.read_lock()
            entry = lock["extensions"].get(key)
            if not isinstance(entry, dict):
                raise ExtensionError(f"extension is not installed: {key}")
            if not self.store_root.is_dir():
                raise ExtensionError(
                    f"extension store is missing: {self.store_root}")
            target = security.resolve_safe_path(self.store_root, key)
            if not target.is_dir():
                raise ExtensionError(
                    f"installed extension directory is missing: {key}")
            manifest = load_capability_manifest(target)
            existing = self._get_ctx(key)
            if existing is not None and existing.state == "mounted" \
                    and entry.get("enabled"):
                return self._info_for_entry(key, entry, manifest, target)
            entry["enabled"] = True
            lock["extensions"][key] = entry
            self.write_lock(lock)
            ctx = self.load(key)
            info = self._info_for_entry(key, entry, manifest, target)
            info["state"] = ctx.state
            info["active_registrations"] = ctx.active_count
            if ctx.error:
                info["error"] = ctx.error
            return info

    def disable(self, name: str) -> dict[str, Any]:
        key = _safe_name(name)
        with self._lock:
            lock = self.read_lock()
            entry = lock["extensions"].get(key)
            if not isinstance(entry, dict):
                raise ExtensionError(f"extension is not installed: {key}")
            unwound = self.unload(key)
            entry["enabled"] = False
            lock["extensions"][key] = entry
            self.write_lock(lock)
            target = None
            manifest = None
            try:
                target = security.resolve_safe_path(self.store_root, key)
                if target.is_dir():
                    manifest = load_capability_manifest(target)
            except Exception:
                pass
            info = self._info_for_entry(key, entry, manifest, target)
            info["unwound"] = list(unwound)
            return info

    # -- export ------------------------------------------------------------
    def _raw_manifest_data(self, target: Path) -> dict[str, Any]:
        try:
            manifest_path = security.resolve_safe_path(
                target, pkg_manifest.MANIFEST_FILENAME)
            raw = manifest_path.read_bytes()
            data = tomllib.loads(raw.decode("utf-8-sig"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def export_workflow(self, name: str, path: str | Path | None = None
                        ) -> dict[str, Any]:
        key = _safe_name(name)
        manifest: CapabilityManifest | None = None
        target: Path | None = None
        source = ""
        lock = self.read_lock()
        if isinstance(lock["extensions"].get(key), dict):
            try:
                candidate = security.resolve_safe_path(self.store_root, key)
                if candidate.is_dir():
                    manifest = load_capability_manifest(candidate)
                    target = candidate
                    source = str(lock["extensions"][key].get("source") or "")
            except Exception:
                manifest = None
        if manifest is None:
            starter = starter_extension_path(key)
            if starter is not None:
                manifest = load_capability_manifest(starter)
                target = starter
                source = f"bundled:{manifest.name}"
        if manifest is None or target is None:
            raise ExtensionError(f"extension not found: {key}")
        raw = self._raw_manifest_data(target)
        workflow = raw.get("workflow")
        if workflow is None and "steps" in raw:
            workflow = {"steps": raw.get("steps")}
        # Include entries from any explicit [workflow] table plus declared
        # entry_points/assets; all strings pass through export scrubbing.
        payload = {
            "schema_version": 1,
            "extension": {
                "name": manifest.name,
                "version": manifest.version,
                "runtime": manifest.runtime,
                "api_version": manifest.api_version,
                "kind": manifest.kind,
                "description": manifest.description,
                "source": manifest.source or source,
                "permissions": list(manifest.permissions),
                "service_dependencies": list(manifest.service_dependencies),
                "capabilities": list(manifest.capabilities),
                "entry_points": dict(manifest.entry_points),
                "assets": raw.get("assets") or {},
            },
            "workflow": workflow if isinstance(workflow, dict) else {
                "steps": workflow if isinstance(workflow, list) else []},
            "steps": (workflow.get("steps", []) if isinstance(workflow, dict)
                      else (workflow if isinstance(workflow, list) else [])),
        }
        safe = _sanitize_export(payload)
        if path is not None:
            out = Path(path).expanduser()
            out.parent.mkdir(parents=True, exist_ok=True)
            fileio.write_bytes(
                out,
                json.dumps(safe, indent=2, sort_keys=True).encode("utf-8"))
        return safe

    # -- harness -----------------------------------------------------------
    def test_extension(self, path: str | Path) -> dict[str, Any]:
        return test_extension(path)


# --------------------------------------------------------------------------- #
# offline extension test harness
# --------------------------------------------------------------------------- #

def test_extension(path: str | Path) -> dict[str, Any]:
    """Validate and mount an extension offline, asserting zero residual effects."""
    result: dict[str, Any] = {
        "ok": False, "errors": [], "checks": [], "name": "", "version": "",
    }

    def check(name: str, ok: bool, detail: str = "") -> bool:
        result["checks"].append({
            "name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            result["errors"].append(detail or f"{name} failed")
        return bool(ok)

    try:
        manifest = load_capability_manifest(path)
    except ExtensionCompatibilityError as exc:
        check("manifest", True)
        check("compatibility", False, safety.redact(str(exc)))
        return result
    except BaseException as exc:
        check("manifest", False, safety.redact(str(exc)))
        return result

    result["name"] = manifest.name
    result["version"] = manifest.version
    check("manifest", True)
    check("compatibility", True)
    ctx = ExtensionContext(manifest, env=_sanitized_env())
    snapshot = _capture_boundary()
    registered = True
    try:
        if manifest.runtime == "python":
            _run_python_entrypoint(
                manifest, Path(manifest.path or str(path)), ctx,
                timeout=DEFAULT_LOAD_TIMEOUT)
        check("register", True)
    except BaseException as exc:
        registered = False
        check("register", False, safety.redact(
            f"{type(exc).__name__}: {exc}"))
    try:
        ctx.unwind(crashed=not registered)
    except BaseException as exc:
        check("unwind", False, safety.redact(str(exc)))
    residual = ctx.active_count
    check("zero_residual", residual == 0,
          f"{residual} residual registration(s)")
    if ctx.state not in ("unwound", "crashed") or ctx.state == "mounted":
        check("unwound_state", False, f"unexpected state {ctx.state!r}")
    else:
        check("unwound_state", True)
    if not _boundary_unchanged(snapshot):
        _restore_boundary(snapshot)
        check("boundary_immutable", False,
              "extension mutated PolicyEngine/surrogate_proxy boundary")
    else:
        check("boundary_immutable", True)
    result["ok"] = not result["errors"]
    return result


# --------------------------------------------------------------------------- #
# module-level convenience functions
# --------------------------------------------------------------------------- #

def manager(root: Path | str | None = None, *, scope: str = "user",
            cfg=None) -> ExtensionManager:
    return ExtensionManager(root, scope=scope, cfg=cfg)


def _managers(root: Path | str | None, scope: str | None
              ) -> list[ExtensionManager]:
    if scope in (None, "all"):
        project_root = Path(root).expanduser() if root is not None else Path.cwd()
        return [ExtensionManager(None, scope="user"),
                ExtensionManager(project_root, scope="project")]
    return [ExtensionManager(root, scope=scope)]


def discover_extensions(root: Path | str | None = None,
                        scope: str | None = "user") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for mgr in _managers(root, scope):
        for row in mgr.discover():
            row = dict(row)
            row.setdefault("scope", mgr.scope)
            out.append(row)
    return out


def list_extensions(root: Path | str | None = None,
                    scope: str | None = "user") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for mgr in _managers(root, scope):
        out.extend(mgr.list_installed())
    return out


def install_extension(source, *, root=None, scope: str = "user",
                      trust: bool = False, dry_run: bool = False
                      ) -> dict[str, Any]:
    return ExtensionManager(root, scope=scope).install(
        source, trust=trust, dry_run=dry_run)


def upgrade_extension(source, *, root=None, scope: str = "user"
                      ) -> dict[str, Any]:
    return ExtensionManager(root, scope=scope).upgrade(source)


def enable_extension(name, *, root=None, scope: str = "user",
                     cfg=None) -> dict[str, Any]:
    return ExtensionManager(root, scope=scope, cfg=cfg).enable(name)


def disable_extension(name, *, root=None, scope: str = "user"
                      ) -> dict[str, Any]:
    return ExtensionManager(root, scope=scope).disable(name)


def rollback_extension(name, *, root=None, scope: str = "user"
                       ) -> dict[str, Any]:
    return ExtensionManager(root, scope=scope).rollback(name)


def remove_extension(name, *, root=None, scope: str = "user") -> bool:
    return ExtensionManager(root, scope=scope).remove(name)


def load_extension(name, *, root=None, scope: str = "user", cfg=None
                   ) -> ExtensionContext:
    return ExtensionManager(root, scope=scope, cfg=cfg).load(name)


def unload_extension(name, *, root=None, scope: str = "user") -> list[str]:
    return ExtensionManager(root, scope=scope).unload(name)


def export_workflow(name, *, root=None, scope: str = "user",
                    path: str | Path | None = None) -> dict[str, Any]:
    return ExtensionManager(root, scope=scope).export_workflow(name, path=path)


__all__ = [
    "SUPPORTED_API_VERSION",
    "EXTENSION_LOCK_FILENAME",
    "STARTER_EXTENSIONS_DIRNAME",
    "ExtensionError",
    "ExtensionCompatibilityError",
    "ExtensionDeniedError",
    "CapabilityManifest",
    "ExtensionContext",
    "ExtensionManager",
    "load_capability_manifest",
    "starter_extension_path",
    "manager",
    "discover_extensions",
    "list_extensions",
    "install_extension",
    "upgrade_extension",
    "enable_extension",
    "disable_extension",
    "rollback_extension",
    "remove_extension",
    "load_extension",
    "unload_extension",
    "export_workflow",
    "test_extension",
    "unwind_all",
    "reset_active_extensions",
]
