"""Session Resource Registry & deterministic cancellation cascade (D13).

Every session owns a set of resources it spawned or created: subprocesses,
dev servers, browser sessions, LSP clients, MCP server children, temp mirrors,
git worktrees, and review servers. Cancelling a session must reap EXACTLY its
own resources -- in the right order -- while a sibling session's resources stay
alive.

The registry is deliberately tiny and dependency-free (stdlib only): callers
register a `cleanup` callable when they acquire a resource, and `teardown_all`
runs every cleanup in priority-grouped LIFO order, catching every error so one
stuck resource can never block the others.

Windows teardown ordering matters: ``git worktree remove`` / ``shutil.rmtree``
on a temp mirror FAIL while a child process inside it still holds a file handle
or its CWD. So phase 1 tears down every active process/server first (LIFO),
then phase 2 removes filesystem artifacts (temp_mirror, worktree) after all the
processes are reaped.
"""

from __future__ import annotations

import atexit
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import weakref
from dataclasses import dataclass
from typing import Any, Callable

RESOURCE_KINDS = (
    "subprocess", "dev_server", "browser", "lsp", "mcp",
    "temp_mirror", "worktree", "review_server", "custom",
)

# Teardown priority groups: lower first. Phase 1 = live processes/servers that
# may hold file handles or a CWD inside a mirror/worktree; phase 2 = the
# filesystem artifacts those processes must stop touching before removal.
_PHASE = {
    "subprocess": 1,
    "dev_server": 1,
    "browser": 1,
    "lsp": 1,
    "mcp": 1,
    "review_server": 1,
    "custom": 1,
    "temp_mirror": 2,
    "worktree": 2,
}


@dataclass
class ManagedResource:
    """One registered resource and the callable that releases it."""

    resource_id: str
    session_id: str
    kind: str
    label: str
    cleanup: Callable[[], None]
    created_at: float


class SessionResourceRegistry:
    """Per-session resource tracker with deterministic, idempotent teardown."""

    def __init__(self, session_id: str) -> None:
        self.session_id = str(session_id)
        self._lock = threading.RLock()
        self._entries: list[ManagedResource] = []
        # Every live registry joins the global weak set so an unclean process
        # exit (a kill mid-run, an unhandled exception) still reaps resources.
        with _ALL_LOCK:
            _ALL_REGISTRIES.add(self)

    def register(
        self,
        kind: str,
        label: str,
        cleanup: Callable[[], None],
        *,
        resource_id: str | None = None,
    ) -> str:
        """Add `cleanup` and return the resource id it is stored under."""
        rid = str(resource_id) if resource_id is not None else (
            f"{kind}-{uuid.uuid4().hex[:12]}")
        res = ManagedResource(
            resource_id=rid,
            session_id=self.session_id,
            kind=str(kind),
            label=str(label or ""),
            cleanup=cleanup,
            created_at=time.time(),
        )
        with self._lock:
            self._entries.append(res)
        return rid

    def unregister(self, resource_id: str) -> None:
        """Forget one resource WITHOUT running its cleanup (it was released)."""
        rid = str(resource_id)
        with self._lock:
            for i, res in enumerate(self._entries):
                if res.resource_id == rid:
                    self._entries.pop(i)
                    return

    def list_resources(self) -> list[dict[str, Any]]:
        """JSON-safe snapshot of everything currently registered."""
        with self._lock:
            return [
                {
                    "resource_id": r.resource_id,
                    "session_id": r.session_id,
                    "kind": r.kind,
                    "label": r.label,
                    "created_at": r.created_at,
                }
                for r in self._entries
            ]

    def teardown_all(self, reason: str = "cancelled") -> dict[str, Any]:
        """Run every cleanup in priority-grouped LIFO order; never raises.

        Phase 1 (active processes/servers) runs before phase 2 (filesystem
        artifacts), LIFO within each phase, so a child process is reaped before
        the mirror or worktree it lives in is removed. Every exception is
        caught into ``errors`` and the entries are cleared, so a repeated call
        is a harmless no-op.
        """
        with self._lock:
            entries = list(self._entries)
            self._entries.clear()

        # sort: phase ascending, then registration index DESCENDING (LIFO).
        ordered = sorted(
            enumerate(entries),
            key=lambda item: (_PHASE.get(item[1].kind, 1), -item[0]),
        )
        torn_down: list[str] = []
        errors: list[dict[str, Any]] = []
        for _, res in ordered:
            try:
                res.cleanup()
                torn_down.append(res.resource_id)
            except Exception as exc:  # noqa: BLE001 - one stuck resource
                errors.append({
                    "resource_id": res.resource_id,
                    "kind": res.kind,
                    "error": f"{type(exc).__name__}: {exc}",
                })
        return {"torn_down": torn_down, "errors": errors}


# ---------------------------------------------------------------------------
# Global registry set + single atexit handler
# ---------------------------------------------------------------------------
_ALL_LOCK = threading.Lock()
_ALL_REGISTRIES: "weakref.WeakSet[SessionResourceRegistry]" = weakref.WeakSet()


def _teardown_all_registries() -> None:
    """Unclean-exit safety net: reap every still-live session's resources."""
    with _ALL_LOCK:
        registries = list(_ALL_REGISTRIES)
    for registry in registries:
        try:
            registry.teardown_all(reason="atexit")
        except Exception:           # pragma: no cover - best effort
            pass


atexit.register(_teardown_all_registries)


# ---------------------------------------------------------------------------
# Apple Silicon unified-memory telemetry (pure parser + honest detector)
# ---------------------------------------------------------------------------

_GIB_BYTES = 1024 ** 3
_SYSCTL_KEY_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*[:=]\s*(.*?)\s*$")
_PROF_CHIP_RE = re.compile(
    r"^\s*(?:Chip|Processor Name|Processor)\s*:\s*(.+?)\s*$", re.IGNORECASE)
_PROF_MEMORY_RE = re.compile(
    r"^\s*Memory\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?B)\s*$", re.IGNORECASE)
_PROF_MODEL_RE = re.compile(
    r"^\s*Model Identifier\s*:\s*(.+?)\s*$", re.IGNORECASE)
_VM_PAGE_RE = re.compile(r"page size of\s+(\d+)\s+bytes", re.IGNORECASE)
_VM_PAGE_LINE_RE = re.compile(r"^([A-Za-z][A-Za-z _-]*):\s+(\d+)\.?\s*$")


def _normalize_platform(platform: str | None) -> str:
    raw = (str(platform).strip().lower() if platform is not None
           else str(sys.platform or "").strip().lower())
    if raw.startswith("darwin") or raw in ("macos", "mac", "osx"):
        return "darwin"
    return raw or "unknown"


def _parse_sysctl_output(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    bare: list[str] = []
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        m = _SYSCTL_KEY_RE.match(line)
        if m:
            values[m.group(1).strip().lower()] = m.group(2).strip()
        else:
            bare.append(stripped)
    if "hw.memsize" not in values and len(bare) == 1 \
            and re.fullmatch(r"\d+", bare[0]):
        values["hw.memsize"] = bare[0]
    return values


def _parse_system_profiler(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in str(text or "").splitlines():
        m = _PROF_CHIP_RE.match(line)
        if m:
            out.setdefault("chip", m.group(1).strip())
            continue
        m = _PROF_MODEL_RE.match(line)
        if m:
            out.setdefault("model", m.group(1).strip())
            continue
        m = _PROF_MEMORY_RE.match(line)
        if m:
            amount = float(m.group(1))
            unit = m.group(2).upper()
            scale = {"B": 1, "KB": 1024, "MB": 1024 ** 2,
                     "GB": _GIB_BYTES, "TB": 1024 ** 4}.get(unit, 1)
            out["total_memory_bytes"] = str(int(amount * scale))
    return out


def _parse_vm_stat_extra(text: str) -> dict[str, Any]:
    page_size = 0
    pages: dict[str, int] = {}
    for line in str(text or "").splitlines():
        m = _VM_PAGE_RE.search(line)
        if m:
            page_size = int(m.group(1))
            continue
        m = _VM_PAGE_LINE_RE.match(line.strip())
        if m:
            pages[m.group(1).strip().lower()] = int(m.group(2))
    free_bytes = None
    if pages:
        free_pages = (pages.get("pages free", 0)
                      + pages.get("pages inactive", 0)
                      + pages.get("pages speculative", 0)
                      + pages.get("pages purgeable", 0))
        free_bytes = free_pages * (page_size or 4096)
    return {"page_size": page_size, "free_bytes": free_bytes}


def _arm64_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value or "").strip().lower()
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("", "0", "false", "no", "off", "n"):
        return False
    try:
        return int(text, 0) != 0
    except ValueError:
        return "arm64" in text


def parse_apple_unified_memory(
    data: Any = None,
    *,
    sysctl_text: str = "",
    vm_stat_text: str = "",
    system_profiler_text: str = "",
    platform: str | None = None,
) -> dict[str, Any]:
    """Pure parser for Apple Silicon unified-memory telemetry.

    Accepts raw `sysctl` output (``hw.memsize``, ``machdep.cpu.brand_string``,
    ``hw.optional.arm64``, ``hw.machine``, ``hw.model``), optional ``vm_stat``
    text, and optional ``system_profiler SPHardwareDataType`` text (or a dict
    of the same fields via `data`). Returns the stable structured contract::

        {available, platform, apple_silicon, unified_memory,
         total_memory_bytes, reason}

    On a non-Darwin platform it ALWAYS returns ``available=False`` and
    ``unified_memory=False`` with an explicit reason -- it never fabricates a
    native macOS/Apple Silicon pass on Linux.
    """
    if isinstance(data, str):
        if not sysctl_text:
            if ("System Profiler" in data or "Hardware Overview" in data
                    or re.search(r"^\s*(?:Chip|Memory)\s*:", data, re.M)):
                system_profiler_text = system_profiler_text or data
            else:
                sysctl_text = data
    elif isinstance(data, dict):
        sysctl_parts = []
        for key, value in data.items():
            sysctl_parts.append(f"{key}: {value}")
        sysctl_text = sysctl_text or "\n".join(sysctl_parts)
        for key in ("total_memory_bytes", "brand_string", "model"):
            if key in data and key == "total_memory_bytes":
                sysctl_text += f"\nhw.memsize: {data[key]}"
            elif key == "brand_string":
                sysctl_text += f"\nmachdep.cpu.brand_string: {data[key]}"
            elif key == "model":
                sysctl_text += f"\nhw.model: {data[key]}"

    plat_raw = platform if platform is not None else "darwin"
    plat = _normalize_platform(plat_raw)
    result: dict[str, Any] = {
        "available": False,
        "platform": plat,
        "apple_silicon": False,
        "unified_memory": False,
        "total_memory_bytes": 0,
        "reason": "",
        "brand_string": "",
        "model": "",
        "source": "",
        "page_size": 0,
        "free_memory_bytes": None,
    }
    if plat != "darwin":
        result["reason"] = (
            f"Apple unified-memory telemetry is unavailable on "
            f"{plat or 'unknown'} (requires native Darwin/macOS).")
        return result

    sysctl = _parse_sysctl_output(sysctl_text)
    prof = _parse_system_profiler(system_profiler_text)
    vm = _parse_vm_stat_extra(vm_stat_text)

    mem_raw = sysctl.get("hw.memsize") or prof.get("total_memory_bytes") or ""
    total_bytes = 0
    try:
        total_bytes = int(str(mem_raw).strip())
    except (TypeError, ValueError):
        total_bytes = 0
    brand = sysctl.get("machdep.cpu.brand_string") or prof.get("chip") or ""
    model = sysctl.get("hw.model") or sysctl.get("hw.product") \
        or prof.get("model") or ""
    machine = sysctl.get("hw.machine") or ""
    arm_opt = sysctl.get("hw.optional.arm64")
    cputype = sysctl.get("hw.cputype", "")
    apple_silicon = bool(
        "apple" in brand.lower()
        or _arm64_truthy(arm_opt)
        or "arm64" in machine.lower()
        or "apple" in machine.lower()
        or str(cputype).strip() in ("16777228", "0x0100000c"))
    result.update({
        "apple_silicon": apple_silicon,
        "total_memory_bytes": int(total_bytes) if total_bytes > 0 else 0,
        "brand_string": brand,
        "model": model,
        "page_size": int(vm.get("page_size") or 0),
        "free_memory_bytes": vm.get("free_bytes"),
    })
    if not apple_silicon:
        result["reason"] = (
            "not Apple Silicon (machdep.cpu.brand_string / "
            "hw.optional.arm64 do not indicate Apple arm64 hardware)")
        return result
    if total_bytes <= 0:
        result["reason"] = (
            "Apple Silicon detected but hw.memsize was unavailable; total "
            "unified memory is unknown")
        return result
    result["available"] = True
    result["unified_memory"] = True
    result["source"] = "sysctl" if sysctl else "system_profiler"
    result["reason"] = "Apple Silicon unified memory detected"
    return result


def _run_text(argv: list[str], timeout: float = 2.0) -> str:
    try:
        proc = subprocess.run(
            [str(a) for a in argv], shell=False, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=max(0.05, float(timeout)), stdin=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout or ""


def detect_apple_unified_memory(
    platform: str | None = None,
    *,
    run=None,
    which=None,
    sysctl_text: str | None = None,
    vm_stat_text: str | None = None,
    system_profiler_text: str | None = None,
) -> dict[str, Any]:
    """Detect Apple Silicon unified memory honestly on the current host.

    With any ``*_text`` argument supplied this is a pure parse (defaulting the
    platform to ``darwin`` only when the caller did not pass one). With no
    text it checks ``platform``/`sys.platform` FIRST: on Linux/Windows it
    returns ``available=False, unified_memory=False`` with a reason and never
    executes `sysctl`/`vm_stat`. Only on Darwin does it invoke
    `sysctl -n <key>` (argv-only, time-boxed) and optionally `vm_stat` /
    `system_profiler` when present.
    """
    if sysctl_text is not None or vm_stat_text is not None \
            or system_profiler_text is not None:
        plat = platform if platform is not None else "darwin"
        return parse_apple_unified_memory(
            sysctl_text=sysctl_text or "",
            vm_stat_text=vm_stat_text or "",
            system_profiler_text=system_profiler_text or "",
            platform=plat)
    plat_raw = sys.platform if platform is None else str(platform)
    plat = _normalize_platform(plat_raw)
    if plat != "darwin":
        return parse_apple_unified_memory(platform=plat)
    find = which or shutil.which
    runner = run or _run_text

    def _call(argv: list[str]) -> str:
        try:
            try:
                return str(runner(argv, timeout=2.0) or "")
            except TypeError:
                return str(runner(argv) or "")
        except Exception:
            return ""

    sysctl_exe = find("sysctl")
    parts: list[str] = []
    if sysctl_exe:
        for key in ("hw.memsize", "hw.optional.arm64",
                    "machdep.cpu.brand_string", "hw.model", "hw.machine",
                    "hw.cputype"):
            out = _call([sysctl_exe, "-n", key]).strip()
            if out:
                parts.append(f"{key}: {out}")
    sysctl_text = "\n".join(parts)
    vm_text = ""
    vm_exe = find("vm_stat")
    if vm_exe:
        vm_text = _call([vm_exe])
    prof_text = ""
    if not sysctl_text:
        prof_exe = find("system_profiler")
        if prof_exe:
            prof_text = _call([prof_exe, "SPHardwareDataType"])
    return parse_apple_unified_memory(
        sysctl_text=sysctl_text, vm_stat_text=vm_text,
        system_profiler_text=prof_text, platform="darwin")


# Convenience aliases for callers/tests using descriptive names.
parse_apple_silicon_unified_memory = parse_apple_unified_memory
parse_apple_unified_memory_telemetry = parse_apple_unified_memory
detect_apple_silicon_unified_memory = detect_apple_unified_memory
detect_apple_unified_memory_telemetry = detect_apple_unified_memory
apple_unified_memory_telemetry = detect_apple_unified_memory
apple_unified_memory = detect_apple_unified_memory


__all__ = [
    "RESOURCE_KINDS",
    "ManagedResource",
    "SessionResourceRegistry",
    "parse_apple_unified_memory",
    "parse_apple_silicon_unified_memory",
    "parse_apple_unified_memory_telemetry",
    "detect_apple_unified_memory",
    "detect_apple_silicon_unified_memory",
    "detect_apple_unified_memory_telemetry",
    "apple_unified_memory_telemetry",
    "apple_unified_memory",
]
