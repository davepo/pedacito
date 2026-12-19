"""Local-GPU model lease manager (D5).

Concurrent sessions can thrash a single GPU's KV cache by loading and
unloading models mid-conversation. This module is the local control plane
that serialises access to one local model pool:

    mgr = default_lease_manager()
    with mgr.acquire(session_id, base_url, model_id) as lease:
        ...   # the model is resident for this session until release

Rules (all best-effort, all local, no network in the hot path):

  * Hosted endpoints (``not servers.is_local_url``) bypass GPU serialization
    entirely and return an immediate lightweight lease, tracked only for
    accounting/telemetry.
  * Local endpoints share the pool lock (one pool when ``single_gpu_pool`` is
    true, else one pool per ``server_url``).
  * An active *exclusive* lease (calibrate, models scan) blocks every new
    local request until it releases; it never preempts an active lease.
  * The requested ``ModelKey`` already resident and non-exclusive is shared:
    the refcount increments immediately (cache affinity). A caller for a
    *different* model waits until the resident model's refcount drops to
    zero, so an active session's model is never evicted from under it.
  * Among queued waiters, those matching the last-resident model get a
    cache-affinity priority boost, bounded against starvation by a wait-time
    aging term.
  * ``do_not_evict`` and ``pin``/``unpin`` protect models from the auto-evict
    handshake (``can_evict``), which ``servers.evict_other_local_servers`` and
    ``servers.unload_server_model`` consult.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import urlparse

try:  # pragma: no cover - Windows has no fcntl; msvcrt is the equivalent.
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None


class LeaseLostError(RuntimeError):
    """Raised when an active GPU/device lease lost its ownership token or was revoked."""


class LeasePriority(IntEnum):
    LOW = 10          # background indexing / probes
    NORMAL = 20       # interactive / rpc / acp tasks
    HIGH = 30         # user-triggered urgent repair / foreground
    EXCLUSIVE = 100   # calibrate, models scan, explicit unload


class HandoffState(str, Enum):
    """Parent->child single-GPU handoff state-machine values (M9 contract)."""

    ACTIVE = "ACTIVE"
    SUSPENDING_PARENT = "SUSPENDING_PARENT"
    PARENT_UNLOADED = "PARENT_UNLOADED"
    CHILD_BATCH_RUNNING = "CHILD_BATCH_RUNNING"
    CHILD_UNLOADED = "CHILD_UNLOADED"
    RELOADING_PARENT = "RELOADING_PARENT"
    FAILED_RELOAD_RECOVERABLE = "FAILED_RELOAD_RECOVERABLE"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True)
class ModelKey:
    """One canonical (server, model) identity for a lease."""

    server_url: str      # servers.normalize_url(base_url)
    model_id: str


# --------------------------------------------------------------------------- #
# Hardware-aware scheduling telemetry (WP-9315 / Slice 15A)
# --------------------------------------------------------------------------- #

def _latency_stats(values: list[float]) -> dict[str, Any]:
    """JSON-safe summary for a latency sample list (seconds + milliseconds)."""
    vals = sorted(float(v) for v in values if isinstance(v, (int, float))
                  and math.isfinite(float(v)) and float(v) >= 0.0)
    if not vals:
        return {"count": 0, "min_s": 0.0, "avg_s": 0.0, "p50_s": 0.0,
                "p95_s": 0.0, "max_s": 0.0, "last_s": 0.0,
                "min_ms": 0.0, "avg_ms": 0.0, "p50_ms": 0.0,
                "p95_ms": 0.0, "max_ms": 0.0, "last_ms": 0.0}

    def _pct(q: float) -> float:
        idx = min(len(vals) - 1, max(0, int(math.ceil(q * len(vals))) - 1))
        return vals[idx]

    avg = sum(vals) / len(vals)
    last = float(values[-1]) if values else 0.0
    return {
        "count": len(vals),
        "min_s": round(vals[0], 6),
        "avg_s": round(avg, 6),
        "p50_s": round(_pct(0.50), 6),
        "p95_s": round(_pct(0.95), 6),
        "max_s": round(vals[-1], 6),
        "last_s": round(last, 6),
        "min_ms": round(vals[0] * 1000.0, 3),
        "avg_ms": round(avg * 1000.0, 3),
        "p50_ms": round(_pct(0.50) * 1000.0, 3),
        "p95_ms": round(_pct(0.95) * 1000.0, 3),
        "max_ms": round(vals[-1] * 1000.0, 3),
        "last_ms": round(last * 1000.0, 3),
    }


def _device_value_is_cpu(value: Any) -> bool:
    text = str(value or "").strip().lower().replace("_", "-")
    return text in ("cpu", "cpu-only", "cpuonly", "host", "none")


def _profile_cpu_only(body: Any) -> bool | None:
    """Explicit profile cpu_only/device flag, or None when it says nothing."""
    if not isinstance(body, dict):
        return None
    for key in ("cpu_only", "cpu-only", "force_cpu", "no_gpu"):
        if key in body:
            val = body.get(key)
            if isinstance(val, bool):
                return val
            if isinstance(val, str):
                t = val.strip().lower()
                if t in ("1", "true", "yes", "on"):
                    return True
                if t in ("0", "false", "no", "off"):
                    return False
    for key in ("device", "execution_device", "backend", "runtime_device"):
        if key in body and body.get(key) is not None:
            return _device_value_is_cpu(body.get(key))
    prov = str(body.get("provider") or "").strip().lower()
    if prov in ("cpu", "cpu-only", "llama.cpp-cpu", "llamacpp-cpu",
                "ollama-cpu", "vllm-cpu"):
        return True
    return None


def is_cpu_only_config(cfg: Any) -> bool:
    """True when the cfg explicitly asks for CPU-only execution."""
    if cfg is None:
        return False
    for key in ("cpu_only", "cpu-only", "force_cpu", "no_gpu"):
        val = getattr(cfg, key, None)
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, str) and val.strip().lower() in ("1", "true", "yes", "on"):
            return True
    for key in ("device", "execution_device", "backend", "runtime_device",
                "gpu_device"):
        if getattr(cfg, key, None) is not None:
            val = getattr(cfg, key, "")
            if str(val or "").strip() and _device_value_is_cpu(val):
                return True
    prov = str(getattr(cfg, "provider", "") or "").strip().lower()
    if prov in ("cpu", "cpu-only", "llama.cpp-cpu", "llamacpp-cpu",
                "ollama-cpu", "vllm-cpu"):
        return True
    return False


def is_cpu_only_target(cfg: Any, *, model_id: str = "",
                       server_url: str = "") -> bool:
    """True when cfg/profile configuration marks this target CPU-only.

    Explicit profile flags win over the top-level cfg flag so a user can
    mix a GPU profile and a CPU-only profile in one configuration.
    """
    body = None
    profiles = getattr(cfg, "profiles", None) if cfg is not None else None
    if isinstance(profiles, dict):
        canonical = canonical_device_url(server_url) if server_url else ""
        for name, entry in profiles.items():
            if not isinstance(entry, dict):
                continue
            entry_model = str(entry.get("model") or name or "")
            entry_url = str(entry.get("base_url") or "")
            if model_id and entry_model == model_id and (
                    not server_url or not entry_url
                    or canonical_device_url(entry_url) == canonical):
                body = entry
                break
            if model_id and entry_model == model_id and not entry_url:
                body = entry
                break
        if body is None and model_id:
            body = profiles.get(model_id)
    explicit = _profile_cpu_only(body)
    if explicit is not None:
        return bool(explicit)
    return is_cpu_only_config(cfg)


def _is_loopback_host(host: str) -> bool:
    h = str(host or "").strip().lower().strip("[]")
    return h in ("", "localhost", "127.0.0.1", "::1", "0:0:0:0:0:0:0:1",
                 "::ffff:127.0.0.1")


def is_lan_url(base_url: str) -> bool:
    """True for a private-LAN/mDNS endpoint that is not loopback."""
    try:
        parts = urlparse(str(base_url or "").strip())
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if _is_loopback_host(host):
        return False
    if not host:
        return False
    if host.endswith(".local"):
        return True
    try:
        import ipaddress
        addr = ipaddress.ip_address(host)
        return bool(addr.is_private or addr.is_link_local)
    except ValueError:
        # A non-loopback hostname/local DNS name is only treated as LAN when
        # the canonical local predicate accepts it; never classify public hosts.
        try:
            from . import servers as servers_mod
            return bool(servers_mod.is_local_url(base_url))
        except Exception:
            return False


def measure_hardware_headroom(
    cfg: Any = None,
    *,
    snapshot: dict | None = None,
    requested_ctx: int | None = None,
    free_vram_mb: float | None = None,
    kv_mb_per_1k: float = 128.0,
    min_ctx: int = 2048,
    warm: bool | None = None,
    model_weights_mb: float = 0.0,
    reserve_mb: float = 0.0,
) -> dict[str, Any]:
    """Measure VRAM / KV-cache headroom for ``cfg`` without raising.

    Combines a hardware snapshot (or explicit free VRAM) with the existing
    ``bound_context_by_headroom`` sizing contract. Missing telemetry is
    reported as unknown, never fabricated as zero headroom.

    An explicit per-profile free-VRAM measurement (the ``free_vram_mb``
    kwarg or the ``_free_vram_mb`` / ``free_vram_mb`` cfg attributes) wins
    over the generic host snapshot: on a GPU-less host the snapshot reports
    zero VRAM, which must not mask the value the profile actually measured.
    """
    snap = snapshot
    if snap is None:
        try:
            from . import profiler
            snap = profiler.snapshot()
        except Exception:
            snap = None
    total_gb = 0.0
    free_gb: float | None = None
    if isinstance(snap, dict):
        vram = snap.get("vram") if isinstance(snap.get("vram"), dict) else {}
        try:
            total_gb = float(vram.get("total_gb") or snap.get("vram_total_gb") or 0.0)
        except (TypeError, ValueError):
            total_gb = 0.0
        raw_free = vram.get("free_gb")
        if raw_free is None and total_gb > 0:
            try:
                used = float(vram.get("used_gb") or snap.get("vram_used_gb") or 0.0)
                raw_free = max(0.0, total_gb - used)
            except (TypeError, ValueError):
                raw_free = None
        if raw_free is not None:
            try:
                val = float(raw_free)
                if math.isfinite(val) and val >= 0.0:
                    free_gb = val
            except (TypeError, ValueError):
                pass
    # An explicit per-profile free-VRAM measurement wins over the generic
    # host snapshot: the snapshot reports zero VRAM on a GPU-less host,
    # which must not mask the value the profile actually measured.
    if free_vram_mb is None and cfg is not None:
        for attr in ("_free_vram_mb", "free_vram_mb"):
            raw = getattr(cfg, attr, None)
            if raw is not None and not isinstance(raw, bool):
                try:
                    val = float(raw)
                    if math.isfinite(val) and val >= 0.0:
                        free_vram_mb = val
                        break
                except (TypeError, ValueError):
                    pass
    free_mb = None
    if free_vram_mb is not None and not isinstance(free_vram_mb, bool):
        try:
            val = float(free_vram_mb)
            if math.isfinite(val) and val >= 0.0:
                free_mb = val
                # Keep the reported free VRAM consistent with the value the
                # headroom sizing actually uses.
                free_gb = val / 1024.0
        except (TypeError, ValueError):
            free_mb = None
    if free_mb is None and free_gb is not None:
        free_mb = free_gb * 1024.0

    req_ctx = requested_ctx
    if req_ctx is None and cfg is not None:
        try:
            req_ctx = int(getattr(cfg, "context_tokens", 0) or 0)
        except (TypeError, ValueError):
            req_ctx = 0
    req_ctx = max(0, int(req_ctx or 0))
    weights_mb = float(model_weights_mb or 0.0)
    if weights_mb <= 0.0 and cfg is not None:
        try:
            size_bytes = float(getattr(cfg, "model_size_bytes", 0) or 0.0)
            if math.isfinite(size_bytes) and size_bytes > 0:
                weights_mb = size_bytes / (1024.0 * 1024.0)
        except (TypeError, ValueError):
            weights_mb = 0.0
    if warm is None and cfg is not None:
        raw_warm = getattr(cfg, "_model_warm", None)
        if isinstance(raw_warm, bool):
            warm = raw_warm
    kv_rate = float(kv_mb_per_1k or 128.0)
    if cfg is not None:
        try:
            bpt = int(getattr(cfg, "kv_cache_bytes_per_token", 0) or 0)
            if bpt > 0:
                kv_rate = bpt * 1000.0 / (1024.0 * 1024.0)
        except (TypeError, ValueError):
            pass
    bounded = bound_context_by_headroom(
        req_ctx,
        free_vram_mb=free_mb,
        kv_mb_per_1k=kv_rate,
        min_ctx=min_ctx,
        warm=warm,
        model_weights_mb=weights_mb,
        reserve_mb=reserve_mb,
        enabled=True,
    )
    avail_mb: float | None = None
    if free_mb is not None:
        if warm is False and weights_mb > 0.0:
            avail_mb = max(0.0, free_mb - weights_mb - max(0.0, float(reserve_mb or 0.0)))
        else:
            avail_mb = max(0.0, free_mb - max(0.0, float(reserve_mb or 0.0)))
    kv_headroom_mb = avail_mb if avail_mb is not None else None
    if avail_mb is not None and kv_rate > 0:
        kv_headroom_tokens = int(math.floor((avail_mb / kv_rate) * 1000.0))
    else:
        kv_headroom_tokens = 0
    headroom_gb = (
        round(avail_mb / 1024.0, 3) if avail_mb is not None
        else (round(free_gb, 3) if free_gb is not None else 0.0)
    )
    return {
        "vram_total_gb": round(total_gb, 3),
        "vram_free_gb": round(free_gb, 3) if free_gb is not None else 0.0,
        "vram_headroom_gb": headroom_gb,
        "free_vram_mb": round(avail_mb, 3) if avail_mb is not None else 0.0,
        "kv_mb_per_1k": round(kv_rate, 6),
        "kv_headroom_mb": round(kv_headroom_mb, 3) if kv_headroom_mb is not None else 0.0,
        "kv_headroom_tokens": int(max(0, kv_headroom_tokens)),
        "requested_context_tokens": req_ctx,
        "context_window": int(bounded.get("context_window", req_ctx) or 0),
        "clamped": bool(bounded.get("clamped", False)),
        "reason": str(bounded.get("reason") or ""),
        "known": bool(avail_mb is not None),
        "model_weights_mb": round(max(0.0, weights_mb), 3),
        "warm": warm,
    }


# Cache-affinity priority boost for waiters matching the last-resident model,
# and the anti-starvation aging terms (priority points).
CACHE_AFFINITY_BOOST = 10.0
AGING_RATE = 10.0        # points per second of waiting
AGING_CAP = 100.0
# A default acquire times out after this many seconds.
DEFAULT_TIMEOUT_S = 300.0
# Cross-process device-lease liveness (LH2): a holder that fails to heartbeat
# within this many seconds (or whose PID is gone) is stale and reclaimable.
DEFAULT_HEARTBEAT_TTL_S = 30.0
# How often a queued cross-process waiter polls the record for visibility.
LEASE_POLL_INTERVAL_S = 0.05


def canonical_device_url(base_url: str) -> str:
    """One canonical device/pool identity per shared backend (LH2 / A5).

    Folds every loopback alias of the same endpoint onto one key --
    ``http://127.0.0.1:11434``, ``http://localhost:11434`` and
    ``http://[::1]:11434`` (plus trailing slashes, default ports, and the
    ``/v1``/``/api/v1`` suffix) all resolve to ``http://127.0.0.1:11434`` --
    so two processes that spell the same GPU-backed server differently still
    coordinate on the same cross-process lease record.
    """
    url = str(base_url or "").strip().rstrip("/")
    try:
        parts = urlparse(url)
    except ValueError:
        return url.lower()
    scheme = (parts.scheme or "http").lower()
    host = (parts.hostname or "").lower()
    if host in ("localhost", "::1", "0:0:0:0:0:0:0:1", "::ffff:127.0.0.1"):
        host = "127.0.0.1"
    port = parts.port
    if port is not None and (
            (scheme == "http" and port == 80)
            or (scheme == "https" and port == 443)):
        port = None
    host_part = f"[{host}]" if ":" in host else host
    port_part = f":{port}" if port is not None else ""
    path = parts.path.rstrip("/")
    for suffix in ("/api/v1", "/v1"):
        if path.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    return f"{scheme}://{host_part}{port_part}{path}"


@dataclass
class LeaseHandle:
    """A held lease. Release it (or use it as a context manager) to give the
    pool back. Hosted leases are no-ops for scheduling but still tracked."""

    lease_id: str
    session_id: str
    key: ModelKey
    priority: LeasePriority
    exclusive: bool
    do_not_evict: bool
    pinned: bool
    acquired_at: float
    _manager: "ModelLeaseManager" = field(repr=False)

    def release(self) -> None:
        if self._manager is not None:
            self._manager.release(self.lease_id)

    def verify(self) -> None:
        """Verify this handle's lease ownership is still active; raise
        :class:`LeaseLostError` if the underlying device token was lost."""
        if self._manager is not None:
            self._manager.verify_lease(self.lease_id)

    @property
    def lost(self) -> bool:
        if self._manager is None:
            return False
        return self._manager.is_lease_lost(self.lease_id)

    def __enter__(self) -> "LeaseHandle":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


@dataclass
class HandoffTicket:
    """An active parent->child GPU handoff reservation (M9 contract).

    The parent's slot is suspended but reserved: only this ticket's child may
    acquire the pool while it is active, and the parent's ``resume_parent``
    reclaims the slot ahead of any unrelated sibling waiter. ``acquire_child``
    and ``resume_parent`` are thin wrappers over the owning
    :class:`ModelLeaseManager` (which holds the actual pool state).
    """

    ticket_id: str
    parent_lease_id: str
    parent_session_id: str
    parent_key: ModelKey
    pool_key: str
    state: str  # HandoffState value
    created_at: float
    _manager: "ModelLeaseManager" = field(repr=False)

    def acquire_child(
        self,
        child_session_id: str,
        child_key: ModelKey | None = None,
        *,
        cfg: Any = None,
        cancel_event: threading.Event | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> LeaseHandle:
        """Acquire a lease for the handoff child on the reserved pool."""
        return self._manager._handoff_acquire_child(
            self.ticket_id, child_session_id, child_key, cfg=cfg,
            cancel_event=cancel_event, timeout_s=timeout_s)

    def resume_parent(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> LeaseHandle:
        """Reclaim the parent's reserved slot ahead of unrelated siblings."""
        return self._manager._handoff_resume_parent(
            self.ticket_id, cancel_event=cancel_event, timeout_s=timeout_s)

    def abort(self) -> None:
        """Unwind the handoff: release child leases, clear the reservation,
        and release the cross-process device token if the pool is now idle."""
        self._manager._handoff_abort(self.ticket_id)


@dataclass(frozen=True)
class LeaseWaitInfo:
    """A snapshot of one session's queue position while waiting on a lease.

    Immutable and JSON-safe via :meth:`to_dict` so callers can hold a copy
    past the lease lock without racing the pool state.
    """

    waiting: bool
    session_id: str
    requested_model: str
    requested_server: str
    holder_session_id: str     # "" if exclusive/unknown
    holder_model: str
    exclusive_holder: bool
    wait_seconds: float
    queue_position: int        # 1-based position in pool.waiters

    def to_dict(self) -> dict[str, Any]:
        return {
            "waiting": self.waiting,
            "session_id": self.session_id,
            "requested_model": self.requested_model,
            "requested_server": self.requested_server,
            "holder_session_id": self.holder_session_id,
            "holder_model": self.holder_model,
            "exclusive_holder": self.exclusive_holder,
            "wait_seconds": self.wait_seconds,
            "queue_position": self.queue_position,
        }


@dataclass
class _LeaseRecord:
    """Internal bookkeeping for one granted lease."""

    lease_id: str
    session_id: str
    key: ModelKey
    priority: LeasePriority
    exclusive: bool
    do_not_evict: bool
    pinned: bool
    acquired_at: float
    pool_key: str | None = None     # None -> hosted (no pool)
    lost: bool = False
    cancel_event: threading.Event | None = None


@dataclass
class _Waiter:
    """A queued acquisition request waiting for the pool."""

    key: ModelKey
    priority: LeasePriority
    exclusive: bool
    do_not_evict: bool
    pinned: bool
    session_id: str
    mc: int
    enqueued_at: float
    seq: int
    granted: bool = False
    cancelled: bool = False
    record: "_LeaseRecord | None" = None
    handoff_ticket_id: str | None = None   # set -> reserved for a handoff
    handoff_resume: bool = False           # set -> the parent's return slot
    cancel_event: threading.Event | None = None


@dataclass
class _HandoffState:
    """In-pool reservation held across a parent->child handoff."""

    ticket_id: str
    parent_lease_id: str
    parent_session_id: str
    parent_key: ModelKey
    parent_priority: LeasePriority
    parent_do_not_evict: bool
    parent_pinned: bool
    child_leases: list = field(default_factory=list)
    aborted: bool = False


@dataclass
class _Pool:
    """One serialisation domain (a single GPU pool or one server)."""

    key: str
    exclusive: "_LeaseRecord | None" = None
    active: list = field(default_factory=list)   # non-exclusive _LeaseRecord
    resident: "ModelKey | None" = None
    resident_mc: int = 0
    last_resident: "ModelKey | None" = None
    waiters: list = field(default_factory=list)  # _Waiter
    handoff: "_HandoffState | None" = None


class ModelLeaseManager:
    """Thread-safe lease manager for local model servers.

    ``single_gpu_pool=True`` (the default) treats every local endpoint as one
    GPU: at most one distinct model is resident at a time. ``False`` gives
    each ``server_url`` its own pool.
    """

    def __init__(self, *, single_gpu_pool: bool = True,
                 cross_process: bool = False,
                 lease_dir: str | Path | None = None,
                 device_lease: "CrossProcessDeviceLease | None" = None) -> None:
        self.single_gpu_pool = bool(single_gpu_pool)
        self._cond = threading.Condition()
        self._pools: dict[str, _Pool] = {}
        self._leases: dict[str, _LeaseRecord] = {}
        self._pinned: set[ModelKey] = set()
        # Eviction guards held across an HTTP unload handshake (ARCH-14
        # TOCTOU). ModelKey(url, "") marks the whole server; an exact key
        # marks one model. While marked, new acquisitions for the key queue
        # instead of granting, so a session cannot slip in between the
        # can_evict check and the unload landing on the server.
        self._evicting: set[ModelKey] = set()
        self._seq = 0
        self._clock = time.monotonic
        # Cross-process device arbitration (LH2): when enabled, a local pool
        # additionally reserves a file-backed device token so cooperating
        # processes (GUI/TUI/CLI/daemon) cannot overlap incompatible loads.
        if device_lease is not None:
            self._device_lease = device_lease
        elif cross_process:
            self._device_lease = CrossProcessDeviceLease(lease_dir)
        else:
            self._device_lease = None
        # pool_key -> cross-process token currently held by THIS process.
        self._device_tokens: dict[str, str] = {}
        # pool_keys where a thread is performing the (blocking) file acquire.
        self._device_acquiring: set[str] = set()
        # Hardware-aware scheduling telemetry (WP-9315 / Slice 15A). Kept under
        # a tiny dedicated lock so recording never inverts _cond ordering.
        self._metrics_lock = threading.Lock()
        self._metric_load_latencies: list[float] = []
        self._metric_swap_latencies: list[float] = []
        self._metric_queue_waits: list[float] = []
        self._metric_foreground_latencies: list[float] = []
        self._metric_cancellations: dict[str, int] = {}
        self._metric_headroom: dict[str, Any] = {}
        self._metric_verified_tasks = 0
        self._metric_tasks_total = 0
        self._metric_queue_max_depth = 0
        self._metric_residency_events: list[dict[str, Any]] = []
        self._metric_switches = 0
        self._metric_started_at = self._clock()

    # ------------------------------------------------------------- identity
    def _new_id(self) -> str:
        return f"lease_{uuid.uuid4().hex}"

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _profile_body(self, cfg: Any, *, model_id: str = "",
                      server_url: str = "") -> dict[str, Any] | None:
        """Best-effort matching profile table entry for cfg/key."""
        profiles = getattr(cfg, "profiles", None) if cfg is not None else None
        if not isinstance(profiles, dict):
            return None
        canonical = canonical_device_url(server_url) if server_url else ""
        for name, entry in profiles.items():
            if not isinstance(entry, dict):
                continue
            entry_model = str(entry.get("model") or name or "")
            entry_url = str(entry.get("base_url") or "")
            if model_id and entry_model == model_id:
                if not entry_url or not server_url or \
                        canonical_device_url(entry_url) == canonical:
                    return entry
            if not entry_url and server_url and not model_id:
                return entry
        if model_id:
            entry = profiles.get(model_id)
            if isinstance(entry, dict):
                return entry
        return None

    def _target_is_cpu_only(self, cfg: Any, *, model_id: str = "",
                            server_url: str = "") -> bool:
        if cfg is None:
            return False
        body = self._profile_body(cfg, model_id=model_id,
                                  server_url=server_url)
        explicit = _profile_cpu_only(body)
        if explicit is not None:
            return bool(explicit)
        return is_cpu_only_config(cfg)

    def _pool_key(self, server_url: str, cfg: Any = None, *,
                  model_id: str = "") -> str:
        """The canonical serialisation domain for ``server_url``.

        CPU-only targets never share the GPU pool. Explicitly configured
        devices always split (respecting verified topology); on unknown
        topology, loopback endpoints share ``_gpu_pool`` while a non-loopback
        LAN server gets its own ``lan:<host>`` pool (independent LAN
        capacity). When ``single_gpu_pool=False`` pools split by explicit
        device or canonical server URL as before.
        """
        if self._target_is_cpu_only(cfg, model_id=model_id,
                                    server_url=server_url):
            return f"cpu:{canonical_device_url(server_url)}"
        device = self._explicit_device(server_url, cfg)
        if device:
            return f"device:{device}"
        if self.single_gpu_pool:
            if is_lan_url(server_url):
                try:
                    host = (urlparse(str(server_url or "").strip()).hostname
                            or "").lower()
                except ValueError:
                    host = canonical_device_url(server_url)
                return f"lan:{host}" if host else "_gpu_pool"
            return "_gpu_pool"
        return canonical_device_url(server_url)

    def _explicit_device(self, server_url: str, cfg: Any) -> str:
        """A configured disjoint device id (``gpu0``/``gpu1``) for this
        server, or "" when the topology is unknown and must not be split."""
        if cfg is None:
            return ""
        canonical = canonical_device_url(server_url)
        mapping = getattr(cfg, "gpu_devices", None)
        if isinstance(mapping, dict):
            for key, value in mapping.items():
                if canonical_device_url(key) == canonical and value:
                    return str(value)
        # Per-profile explicit device (body.gpu_device / body.device).
        profiles = getattr(cfg, "profiles", None)
        if isinstance(profiles, dict):
            for name, entry in profiles.items():
                if not isinstance(entry, dict):
                    continue
                entry_url = str(entry.get("base_url") or "")
                if entry_url and canonical_device_url(entry_url) != canonical:
                    continue
                device = entry.get("gpu_device")
                if device is None:
                    raw = entry.get("device")
                    if raw is not None and not _device_value_is_cpu(raw):
                        device = raw
                if device:
                    return str(device).strip()
        device = str(getattr(cfg, "gpu_device", "") or "").strip()
        if device and _device_value_is_cpu(device):
            return ""
        return device

    def _pool(self, pool_key: str) -> _Pool:
        pool = self._pools.get(pool_key)
        if pool is None:
            pool = _Pool(pool_key)
            self._pools[pool_key] = pool
        return pool

    def _aging(self, waiter: _Waiter, now: float) -> float:
        return min(AGING_CAP, max(0.0, now - waiter.enqueued_at) * AGING_RATE)

    # ------------------------------------------------------- cross-process
    def _ensure_device_token(self, pool_key: str, session_id: str,
                             key: ModelKey,
                             cancel_event: threading.Event | None,
                             timeout_s: float) -> None:
        """Ensure THIS process holds the cross-process device token for
        ``pool_key`` (LH2). Single-flight: exactly one thread per pool does
        the blocking file acquire; the rest wait for it under ``self._cond``.
        """
        if self._device_lease is None:
            return
        deadline = None
        if timeout_s and timeout_s > 0:
            deadline = self._clock() + float(timeout_s)
        while True:
            with self._cond:
                tok = self._device_tokens.get(pool_key)
                if tok is not None:
                    check_tok = tok
                else:
                    check_tok = None
                if check_tok is None:
                    if pool_key not in self._device_acquiring:
                        self._device_acquiring.add(pool_key)
                        is_acquirer = True
                    else:
                        is_acquirer = False
            if check_tok is not None:
                try:
                    self._device_lease.verify_ownership(check_tok)
                    return
                except LeaseLostError:
                    self._handle_device_token_lost(pool_key, check_tok)
                    raise
            if is_acquirer:
                if deadline is not None and self._clock() >= deadline:
                    with self._cond:
                        self._device_acquiring.discard(pool_key)
                        self._cond.notify_all()
                    raise TimeoutError(
                        f"timed out waiting for device lease on {pool_key}")
                remaining = None
                if deadline is not None:
                    remaining = max(0.0, deadline - self._clock())
                try:
                    tok = self._device_lease.acquire(
                        pool_key, session_id=session_id,
                        server_url=key.server_url, model_id=key.model_id,
                        timeout_s=remaining if remaining is not None
                        else timeout_s, cancel_event=cancel_event)
                except BaseException:
                    with self._cond:
                        self._device_acquiring.discard(pool_key)
                        self._cond.notify_all()
                    raise
                self._device_lease.register_loss_callback(
                    tok,
                    lambda lost_tok, pk=pool_key: self._handle_device_token_lost(
                        pk, lost_tok),
                )
                with self._cond:
                    self._device_tokens[pool_key] = tok
                    self._device_acquiring.discard(pool_key)
                    self._cond.notify_all()
                return
            # Not the acquirer: wait (bounded) for the token or the failure.
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("lease acquisition cancelled")
            if deadline is not None and self._clock() >= deadline:
                raise TimeoutError(
                    f"timed out waiting for device lease on {pool_key}")
            with self._cond:
                if pool_key in self._device_tokens:
                    continue
                self._cond.wait(timeout=LEASE_POLL_INTERVAL_S)

    def _handle_device_token_lost(self, pool_key: str, token: str) -> None:
        """Mark active leases for ``pool_key`` lost and notify/abort owners."""
        lost_records: list[tuple[str, ModelKey, threading.Event | None]] = []
        with self._cond:
            if self._device_tokens.get(pool_key) == token:
                self._device_tokens.pop(pool_key, None)
            for rec in self._leases.values():
                if rec.pool_key == pool_key and not rec.lost:
                    rec.lost = True
                    lost_records.append(
                        (rec.session_id, rec.key, rec.cancel_event))
        for sid, key, ev in lost_records:
            if ev is not None and hasattr(ev, "set"):
                try:
                    ev.set()
                except Exception:
                    pass
            self._emit_event("lease_lost", {
                "session_id": sid,
                "model_id": key.model_id,
                "server_url": key.server_url,
                "pool_key": pool_key,
            })

    def is_lease_lost(self, lease_id: str) -> bool:
        with self._cond:
            rec = self._leases.get(lease_id)
            return bool(rec.lost) if rec is not None else False

    def verify_lease(self, lease_id: str) -> None:
        """Verify ``lease_id`` still holds valid ownership; raise
        :class:`LeaseLostError` when revoked or token lost."""
        with self._cond:
            rec = self._leases.get(lease_id)
            if rec is None:
                raise LeaseLostError(f"lease {lease_id} is no longer held")
            if rec.lost:
                raise LeaseLostError(
                    f"device lease lost for {rec.key.server_url}/{rec.key.model_id}")
            pool_key = rec.pool_key
            tok = (self._device_tokens.get(pool_key)
                   if pool_key is not None else None)
        if pool_key is not None and self._device_lease is not None:
            if tok is None:
                raise LeaseLostError(
                    f"device lease lost for pool {pool_key}")
            try:
                self._device_lease.verify_ownership(tok)
            except LeaseLostError:
                self._handle_device_token_lost(pool_key, tok)
                raise

    def verify_url(self, base_url: str, *, cfg: Any = None) -> None:
        """If this manager currently holds a local device lease/token for
        ``base_url``, verify ownership is still active on disk."""
        if self._device_lease is None:
            return
        from . import servers as servers_mod
        if not servers_mod.is_local_url(base_url):
            return
        url = servers_mod.normalize_url(base_url)
        pool_key = self._pool_key(url, cfg)
        with self._cond:
            lost = any(
                rec.pool_key == pool_key and rec.lost
                for rec in self._leases.values()
            )
            tok = self._device_tokens.get(pool_key)
        if lost:
            raise LeaseLostError(
                f"device lease lost for {url} (pool={pool_key})")
        if tok is not None:
            try:
                self._device_lease.verify_ownership(tok)
            except LeaseLostError:
                self._handle_device_token_lost(pool_key, tok)
                raise

    def _release_device_if_idle(self, pool_key: str) -> None:
        """Give the cross-process device token back when the pool is fully
        idle (no active/exclusive lease, waiter, or active handoff)."""
        if self._device_lease is None:
            return
        with self._cond:
            pool = self._pools.get(pool_key)
            if pool is not None and (pool.exclusive or pool.active
                                     or pool.waiters or pool.handoff):
                return
            tok = self._device_tokens.pop(pool_key, None)
        if tok is not None:
            self._device_lease.release(tok)

    # ------------------------------------------------------------- acquire
    def _max_concurrency(self, cfg: Any, key: ModelKey) -> int:
        body = self._profile_body(cfg, model_id=key.model_id,
                                  server_url=key.server_url)
        if self._target_is_cpu_only(cfg, model_id=key.model_id,
                                    server_url=key.server_url):
            # CPU-only execution respects explicit CPU limits; default to one
            # stream rather than silently oversubscribing the host.
            for source in (body or {}, cfg):
                if source is None:
                    continue
                for attr in ("cpu_max_concurrency", "cpu_concurrency",
                             "cpu_workers", "max_concurrency"):
                    raw = (source.get(attr) if isinstance(source, dict)
                           else getattr(source, attr, None))
                    try:
                        val = int(raw or 0)
                    except (TypeError, ValueError):
                        val = 0
                    if val > 0:
                        return val
            return 1
        mc = 0
        if isinstance(body, dict):
            try:
                mc = int(body.get("max_concurrency") or 0)
            except (TypeError, ValueError):
                mc = 0
        if mc <= 0 and cfg is not None:
            mc = int(getattr(cfg, "max_concurrency", 0) or 0)
        if mc > 0:
            return mc
        # A tiered local-MoE server is single-stream by design.
        try:
            from . import config as config_mod
            if config_mod.is_local_moe(cfg, model=key.model_id,
                                       base_url=key.server_url):
                return 1
        except Exception:
            pass
        return 0          # 0 -> shared access for the same ModelKey

    # ------------------------------------------------------ hardware telemetry
    def _record_latency(self, bucket: list[float], seconds: Any) -> None:
        try:
            val = float(seconds)
        except (TypeError, ValueError):
            return
        if not math.isfinite(val) or val < 0.0:
            return
        with self._metrics_lock:
            bucket.append(val)
            if len(bucket) > 1024:
                del bucket[:-512]

    def record_load_latency(self, seconds: float, *, model_id: str = "",
                            server_url: str = "", cold: bool = True,
                            verified: bool = True) -> None:
        """Record a measured model load latency (seconds)."""
        del model_id, server_url, cold, verified
        self._record_latency(self._metric_load_latencies, seconds)

    # Intentional alias for callers/tests that use the shorter verb.
    record_load = record_load_latency

    def record_swap_latency(self, seconds: float, *, from_model: str = "",
                            to_model: str = "", server_url: str = "",
                            verified: bool = True) -> None:
        """Record a measured unload/load swap latency (seconds)."""
        del from_model, to_model, server_url, verified
        self._record_latency(self._metric_swap_latencies, seconds)
        with self._metrics_lock:
            self._metric_switches += 1

    record_swap = record_swap_latency

    def record_queue_wait(self, seconds: float, *, model_id: str = "",
                          server_url: str = "") -> None:
        del model_id, server_url
        self._record_latency(self._metric_queue_waits, seconds)

    def record_cancellation(self, kind: str = "cancelled") -> int:
        key = str(kind or "cancelled").strip().lower() or "cancelled"
        with self._metrics_lock:
            self._metric_cancellations[key] = (
                self._metric_cancellations.get(key, 0) + 1)
            return sum(self._metric_cancellations.values())

    record_cancel = record_cancellation

    def record_foreground_latency(self, seconds: float, *,
                                  responsive: bool | None = None,
                                  source: str = "") -> None:
        del responsive, source
        self._record_latency(self._metric_foreground_latencies, seconds)

    record_foreground_probe = record_foreground_latency
    record_foreground = record_foreground_latency

    def record_verified_task(self, verified: bool = True,
                             count: int = 1) -> None:
        n = max(0, int(count or 0))
        if n <= 0:
            return
        with self._metrics_lock:
            self._metric_tasks_total += n
            if verified:
                self._metric_verified_tasks += n

    record_task = record_verified_task
    record_verified_tasks = record_verified_task

    def record_headroom(self, *, vram_total_gb: float | None = None,
                        vram_free_gb: float | None = None,
                        vram_headroom_gb: float | None = None,
                        kv_headroom_tokens: int | None = None,
                        kv_headroom_mb: float | None = None,
                        requested_context_tokens: int | None = None,
                        context_window: int | None = None,
                        clamped: bool | None = None, reason: str = "",
                        model_id: str = "", server_url: str = "") -> None:
        updates: dict[str, Any] = {}
        for key, val in (
            ("vram_total_gb", vram_total_gb),
            ("vram_free_gb", vram_free_gb),
            ("vram_headroom_gb", vram_headroom_gb),
            ("kv_headroom_tokens", kv_headroom_tokens),
            ("kv_headroom_mb", kv_headroom_mb),
            ("requested_context_tokens", requested_context_tokens),
            ("context_window", context_window),
            ("clamped", clamped),
        ):
            if val is not None:
                updates[key] = val
        if reason:
            updates["reason"] = str(reason)
        if model_id:
            updates["model_id"] = str(model_id)
        if server_url:
            updates["server_url"] = str(server_url)
        if not updates:
            return
        with self._metrics_lock:
            self._metric_headroom.update(updates)

    def measure_headroom(self, cfg: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Measure VRAM/KV headroom for cfg and record it in telemetry."""
        result = measure_hardware_headroom(cfg, **kwargs)
        self.record_headroom(
            vram_total_gb=result.get("vram_total_gb"),
            vram_free_gb=result.get("vram_free_gb"),
            vram_headroom_gb=result.get("vram_headroom_gb"),
            kv_headroom_tokens=result.get("kv_headroom_tokens"),
            kv_headroom_mb=result.get("kv_headroom_mb"),
            requested_context_tokens=result.get("requested_context_tokens"),
            context_window=result.get("context_window"),
            clamped=result.get("clamped"),
            reason=str(result.get("reason") or ""),
        )
        return result

    def reset_metrics(self) -> None:
        """Clear accumulated telemetry (tests / fresh scenario boundaries)."""
        with self._metrics_lock:
            self._metric_load_latencies.clear()
            self._metric_swap_latencies.clear()
            self._metric_queue_waits.clear()
            self._metric_foreground_latencies.clear()
            self._metric_cancellations.clear()
            self._metric_headroom.clear()
            self._metric_residency_events.clear()
            self._metric_verified_tasks = 0
            self._metric_tasks_total = 0
            self._metric_queue_max_depth = 0
            self._metric_switches = 0
            self._metric_started_at = self._clock()

    def _note_queue_depth(self, depth: int) -> None:
        with self._metrics_lock:
            if depth > self._metric_queue_max_depth:
                self._metric_queue_max_depth = int(depth)

    def _note_residency(self, event: str, key: ModelKey,
                        previous: ModelKey | None = None) -> None:
        with self._metrics_lock:
            self._metric_residency_events.append({
                "event": str(event),
                "server_url": key.server_url,
                "model_id": key.model_id,
                "previous_model": previous.model_id if previous else "",
                "ts": self._clock(),
            })
            if len(self._metric_residency_events) > 256:
                del self._metric_residency_events[:-128]
            if event == "resident" and previous is not None \
                    and previous != key:
                self._metric_switches += 1

    def telemetry(self) -> dict[str, Any]:
        """Return a JSON-safe hardware-aware scheduling telemetry snapshot."""
        with self._metrics_lock:
            load_vals = list(self._metric_load_latencies)
            swap_vals = list(self._metric_swap_latencies)
            queue_vals = list(self._metric_queue_waits)
            fg_vals = list(self._metric_foreground_latencies)
            cancellations = dict(self._metric_cancellations)
            headroom = dict(self._metric_headroom)
            verified = self._metric_verified_tasks
            tasks_total = self._metric_tasks_total
            max_depth = self._metric_queue_max_depth
            res_events = list(self._metric_residency_events)
            switches = self._metric_switches
            started = self._metric_started_at
        with self._cond:
            current_waiters = sum(len(p.waiters) for p in self._pools.values())
            resident_entries: list[dict[str, str]] = []
            seen_keys: set[tuple[str, str]] = set()
            for pool in self._pools.values():
                if pool.resident is not None:
                    k = (pool.resident.server_url, pool.resident.model_id)
                    if k not in seen_keys:
                        seen_keys.add(k)
                        resident_entries.append({
                            "server_url": pool.resident.server_url,
                            "model_id": pool.resident.model_id,
                        })
                for rec in pool.active:
                    k = (rec.key.server_url, rec.key.model_id)
                    if k not in seen_keys:
                        seen_keys.add(k)
                        resident_entries.append({
                            "server_url": rec.key.server_url,
                            "model_id": rec.key.model_id,
                        })
        load_stats = _latency_stats(load_vals)
        swap_stats = _latency_stats(swap_vals)
        queue_stats = _latency_stats(queue_vals)
        fg_stats = _latency_stats(fg_vals)
        now = self._clock()
        try:
            elapsed = max(0.0, float(now) - float(started))
        except (TypeError, ValueError):
            elapsed = 0.0
        budget_ms = 250.0
        responsive = (fg_stats["p95_ms"] <= budget_ms) if fg_stats["count"] else True
        verified_rate = (verified / elapsed * 3600.0) if elapsed > 0 and verified else 0.0
        tasks_rate = (tasks_total / elapsed * 3600.0) if elapsed > 0 and tasks_total else 0.0
        cancel_total = sum(cancellations.values())
        observed_models: list[str] = []
        for row in resident_entries:
            if row["model_id"] and row["model_id"] not in observed_models:
                observed_models.append(row["model_id"])
        for ev in res_events:
            mid = str(ev.get("model_id") or "")
            if ev.get("event") in ("resident", "reuse") and mid \
                    and mid not in observed_models:
                observed_models.append(mid)
        residency = {
            "resident": resident_entries,
            "resident_models": [e["model_id"] for e in resident_entries],
            "active_count": len(resident_entries),
            "observed_models": observed_models,
            "count": len(observed_models),
            "switches": switches,
            "events": res_events,
        }
        headroom_out = {
            "vram_total_gb": float(headroom.get("vram_total_gb", 0.0) or 0.0),
            "vram_free_gb": float(headroom.get("vram_free_gb", 0.0) or 0.0),
            "vram_headroom_gb": float(headroom.get("vram_headroom_gb", 0.0) or 0.0),
            "kv_headroom_tokens": int(headroom.get("kv_headroom_tokens", 0) or 0),
            "kv_headroom_mb": float(headroom.get("kv_headroom_mb", 0.0) or 0.0),
            "requested_context_tokens": int(
                headroom.get("requested_context_tokens", 0) or 0),
            "context_window": int(headroom.get("context_window", 0) or 0),
            "clamped": bool(headroom.get("clamped", False)),
            "reason": str(headroom.get("reason") or ""),
        }
        return {
            "load_latency": load_stats,
            "load_latency_ms": load_stats["avg_ms"],
            "load_latency_s": load_stats["avg_s"],
            "swap_latency": swap_stats,
            "swap_latency_ms": swap_stats["avg_ms"],
            "swap_latency_s": swap_stats["avg_s"],
            "queue": {
                "current_depth": current_waiters,
                "max_depth": max_depth,
                "count": queue_stats["count"],
                "wait": queue_stats,
                "wait_ms": queue_stats["avg_ms"],
                "max_wait_ms": queue_stats["max_ms"],
                "p95_wait_ms": queue_stats["p95_ms"],
            },
            "queue_depth": current_waiters,
            "queue_wait_ms": queue_stats["avg_ms"],
            "vram": {
                "total_gb": headroom_out["vram_total_gb"],
                "free_gb": headroom_out["vram_free_gb"],
                "headroom_gb": headroom_out["vram_headroom_gb"],
            },
            "vram_headroom_gb": headroom_out["vram_headroom_gb"],
            "kv_headroom": {
                "tokens": headroom_out["kv_headroom_tokens"],
                "mb": headroom_out["kv_headroom_mb"],
                "requested_tokens": headroom_out["requested_context_tokens"],
                "context_window": headroom_out["context_window"],
                "clamped": headroom_out["clamped"],
                "reason": headroom_out["reason"],
            },
            "kv_headroom_tokens": headroom_out["kv_headroom_tokens"],
            "kv_headroom_mb": headroom_out["kv_headroom_mb"],
            "headroom": headroom_out,
            "residency": residency,
            "resident_models": residency["resident_models"],
            "cancellations": {
                "total": cancel_total,
                "by_kind": cancellations,
            },
            "cancelled": cancel_total,
            "foreground": {
                "count": fg_stats["count"],
                "latency": fg_stats,
                "avg_ms": fg_stats["avg_ms"],
                "p95_ms": fg_stats["p95_ms"],
                "max_ms": fg_stats["max_ms"],
                "responsive": responsive,
                "budget_ms": budget_ms,
            },
            "foreground_responsiveness": fg_stats,
            "foreground_responsiveness_ms": fg_stats["p95_ms"],
            "throughput": {
                "verified_tasks": verified,
                "tasks": tasks_total,
                "elapsed_s": round(elapsed, 6),
                "verified_tasks_per_hour": round(verified_rate, 3),
                "tasks_per_hour": round(tasks_rate, 3),
            },
            "verified_tasks": verified,
            "verified_tasks_per_hour": round(verified_rate, 3),
            "samples": {
                "load_latency_s": load_vals[-100:],
                "swap_latency_s": swap_vals[-100:],
                "queue_wait_s": queue_vals[-100:],
                "foreground_latency_s": fg_vals[-100:],
            },
        }

    metrics_snapshot = telemetry
    hardware_metrics = telemetry
    hardware_telemetry = telemetry
    metrics = telemetry

    def acquire(
        self,
        session_id: str,
        base_url: str,
        model_id: str,
        *,
        cfg: Any = None,
        priority: LeasePriority = LeasePriority.NORMAL,
        exclusive: bool = False,
        do_not_evict: bool = False,
        pin: bool = False,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        cancel_event: threading.Event | None = None,
        foreground: bool = False,
    ) -> LeaseHandle:
        """Acquire a lease for ``(base_url, model_id)``.

        Hosted endpoints return immediately. Local endpoints serialize on the
        pool; ``exclusive`` drains all active leases first. Raises
        ``TimeoutError`` after ``timeout_s`` and ``RuntimeError`` when
        ``cancel_event`` is set.
        """
        from . import servers as servers_mod

        # Clamp the acquire timeout to the active run's remaining deadline so a
        # model lease wait never runs past a deadline (session_ctx.RunBudget).
        try:
            from . import session_ctx
            rb = session_ctx.current_run_budget(cfg)
            if rb is not None and rb.deadline_monotonic is not None:
                remaining = float(rb.deadline_monotonic) - self._clock()
                if remaining <= 0:
                    raise TimeoutError(
                        "run deadline passed before the model lease was acquired")
                if timeout_s and timeout_s > 0:
                    timeout_s = min(float(timeout_s), remaining)
                else:
                    timeout_s = remaining
        except TimeoutError:
            raise
        except Exception:
            pass        # best-effort clamp; acquire still honours timeout_s

        url = servers_mod.normalize_url(base_url)
        key = ModelKey(url, model_id)
        if not servers_mod.is_local_url(base_url):
            rec = self._acquire_hosted(session_id, key, priority, exclusive,
                                       do_not_evict, pin)
            if foreground or priority >= LeasePriority.HIGH:
                self.record_foreground_latency(0.0, source="hosted")
            return rec
        return self._acquire_local(session_id, key, priority, exclusive,
                                   do_not_evict, pin, timeout_s, cancel_event,
                                   cfg, foreground=foreground)

    def _acquire_hosted(self, session_id: str, key: ModelKey,
                        priority: LeasePriority, exclusive: bool,
                        do_not_evict: bool, pin: bool) -> LeaseHandle:
        with self._cond:
            rec = _LeaseRecord(self._new_id(), session_id, key, priority,
                               exclusive, do_not_evict, pin, self._clock(), None)
            self._leases[rec.lease_id] = rec
        return self._handle(rec)

    def _acquire_local(self, session_id: str, key: ModelKey,
                       priority: LeasePriority, exclusive: bool,
                       do_not_evict: bool, pin: bool, timeout_s: float,
                       cancel_event: threading.Event | None,
                       cfg: Any, *, handoff_ticket_id: str | None = None,
                       handoff_resume: bool = False,
                       pool_key_override: str | None = None,
                       foreground: bool = False) -> LeaseHandle:
        mc = self._max_concurrency(cfg, key)
        pool_key = (pool_key_override if pool_key_override is not None
                    else self._pool_key(key.server_url, cfg,
                                        model_id=key.model_id))
        deadline = None
        if timeout_s and timeout_s > 0:
            deadline = self._clock() + float(timeout_s)
        waited_s = 0.0
        acquire_started = self._clock()
        wait_info: LeaseWaitInfo | None = None
        # Cross-process device reservation (LH2): block here (with
        # cancellation/timeout and single-flight) only while another process
        # owns the device; this is the process boundary of GPU arbitration.
        self._ensure_device_token(pool_key, session_id, key, cancel_event,
                                  timeout_s)
        with self._cond:
            pool = self._pool(pool_key)
            waiter = _Waiter(key, priority, exclusive, do_not_evict, pin,
                             session_id, mc, self._clock(), self._next_seq(),
                             cancel_event=cancel_event)
            waiter.handoff_ticket_id = handoff_ticket_id
            waiter.handoff_resume = handoff_resume
            pool.waiters.append(waiter)
            self._note_queue_depth(len(pool.waiters))
            self._drain(pool)
            if not waiter.granted:
                # Snapshot the wait state under the lock; emit it below once
                # the lock is released (never emit while holding ``_cond``).
                wait_info = self._wait_info_locked(pool, waiter)

        # Announce the wait BEFORE blocking on it (ARCH-14): the UI must see
        # ``lease_waiting`` while the session is queued, not only after the
        # lease finally lands. Emitted outside ``_cond`` (lock-order safety).
        if wait_info is not None:
            self._emit_lease_waiting(session_id, key, wait_info)

        dropped = False
        try:
            with self._cond:
                while not waiter.granted:
                    if waiter.cancelled:
                        # release_session() dropped this waiter; exit immediately
                        # instead of hanging until the acquire timeout.
                        self.record_cancellation("release_session")
                        raise RuntimeError("lease acquisition cancelled")
                    if cancel_event is not None and cancel_event.is_set():
                        self._drop_waiter(pool, waiter)
                        self._drain(pool)
                        dropped = True
                        self.record_cancellation("cancel_event")
                        raise RuntimeError("lease acquisition cancelled")
                    if deadline is not None and self._clock() >= deadline:
                        self._drop_waiter(pool, waiter)
                        self._drain(pool)
                        dropped = True
                        self.record_cancellation("timeout")
                        raise TimeoutError(
                            f"timed out waiting for model lease on "
                            f"{key.server_url}/{key.model_id}")
                    wait = 0.05
                    if deadline is not None:
                        wait = min(wait, max(0.0, deadline - self._clock()))
                    self._cond.wait(timeout=wait)
                waited_s = round(max(0.0, self._clock() - waiter.enqueued_at), 2)
                rec = waiter.record
                assert rec is not None
                # ``rec`` was registered in ``self._leases`` atomically inside
                # ``_grant`` under this same lock: there is no window where the
                # pool counts the lease but can_evict/release_session cannot see
                # it (ARCH-14 grant/register split-brain).
        finally:
            # If this waiter dropped out (cancel/timeout) it may have been the
            # last user of the pool; give the cross-process device back.
            if dropped:
                self._release_device_if_idle(pool_key)

        self.record_queue_wait(waited_s, model_id=key.model_id,
                               server_url=key.server_url)
        if foreground or priority >= LeasePriority.HIGH:
            try:
                fg_s = max(0.0, self._clock() - acquire_started)
            except Exception:
                fg_s = waited_s
            self.record_foreground_latency(fg_s, source="lease")
        if wait_info is not None:
            self._emit_lease_acquired(session_id, key, waited_s)
        return self._handle(rec)

    def _handle(self, rec: _LeaseRecord) -> LeaseHandle:
        return LeaseHandle(
            lease_id=rec.lease_id,
            session_id=rec.session_id,
            key=rec.key,
            priority=rec.priority,
            exclusive=rec.exclusive,
            do_not_evict=rec.do_not_evict,
            pinned=rec.pinned,
            acquired_at=rec.acquired_at,
            _manager=self,
        )

    def _drop_waiter(self, pool: _Pool, waiter: _Waiter) -> None:
        if waiter in pool.waiters:
            pool.waiters.remove(waiter)

    # -------------------------------------------------------- wait telemetry
    def _holder_locked(self, pool: _Pool) -> tuple[str, str, bool]:
        """Resolve the current pool holder while holding ``self._cond``.

        Returns ``(holder_session_id, holder_model, exclusive_holder)``. An
        exclusive holder (calibrate / models scan) reports an empty session id
        because it is a system-level hold rather than another user session.
        """
        if pool.exclusive is not None:
            return "", pool.exclusive.key.model_id, True
        if pool.active:
            return pool.active[0].session_id, pool.active[0].key.model_id, False
        return "", "", False

    def _wait_info_locked(self, pool: _Pool, waiter: _Waiter) -> LeaseWaitInfo:
        """Build a :class:`LeaseWaitInfo` for ``waiter`` while holding the lock."""
        holder_sid, holder_model, exclusive = self._holder_locked(pool)
        position = 1
        try:
            position = pool.waiters.index(waiter) + 1
        except ValueError:
            position = 1
        return LeaseWaitInfo(
            waiting=True,
            session_id=waiter.session_id,
            requested_model=waiter.key.model_id,
            requested_server=waiter.key.server_url,
            holder_session_id=holder_sid,
            holder_model=holder_model,
            exclusive_holder=exclusive,
            wait_seconds=round(max(0.0, self._clock() - waiter.enqueued_at), 2),
            queue_position=position,
        )

    def wait_state(self, session_id: str) -> LeaseWaitInfo | None:
        """Return the current wait state for ``session_id``, or ``None``.

        Inspects every pool under ``self._cond`` for a queued waiter owned by
        ``session_id`` and reports its holder, elapsed wait and 1-based queue
        position. Returns ``None`` when the session is idle or already holds a
        lease.
        """
        with self._cond:
            for pool in self._pools.values():
                for waiter in pool.waiters:
                    if waiter.session_id == session_id:
                        return self._wait_info_locked(pool, waiter)
        return None

    def _emit_event(self, kind: str, payload: dict[str, Any]) -> None:
        """Best-effort (never raises) event emit to the active session's event
        bus and, when a GUI tab exists, that tab's ``State`` bus.

        Must be called OUTSIDE ``self._cond``: emitting into an event bus while
        holding the lease lock can invert lock ordering and deadlock.
        """
        try:
            from . import session_ctx

            sess = session_ctx.current_session()
            if sess is not None:
                bus = getattr(sess, "event_bus", None)
                emit = getattr(bus, "emit", None)
                if callable(emit):
                    emit(kind, **payload)
        except Exception:
            pass
        try:
            from .gui import core as gui_core

            state = gui_core.REGISTRY.get(payload.get("session_id", ""),
                                          create=False)
            if state is not None:
                bus = getattr(state, "bus", None)
                publish = getattr(bus, "publish", None)
                if callable(publish):
                    publish(kind, **payload)
        except Exception:
            pass

    def _emit_lease_waiting(self, session_id: str, key: ModelKey,
                            info: LeaseWaitInfo) -> None:
        self._emit_event("lease_waiting", {
            "session_id": session_id,
            "model_id": key.model_id,
            "holder_session_id": info.holder_session_id,
            "holder_model": info.holder_model,
            "queue_position": info.queue_position,
        })

    def _emit_lease_acquired(self, session_id: str, key: ModelKey,
                             waited_s: float) -> None:
        self._emit_event("lease_acquired", {
            "session_id": session_id,
            "model_id": key.model_id,
            "waited_s": waited_s,
        })

    # ------------------------------------------------------------ scheduling
    def _eviction_blocked_locked(self, url: str, model_id: str) -> bool:
        """Whether an in-flight eviction guard blocks new grants for a key.

        ``ModelKey(url, "")`` in ``_evicting`` marks the whole server; an
        exact key marks one model. A server-wide unload (``model_id == ""``)
        is blocked by any guard on that server."""
        if ModelKey(url, "") in self._evicting:
            return True
        if model_id:
            return ModelKey(url, model_id) in self._evicting
        return any(k.server_url == url for k in self._evicting)

    def _drain(self, pool: _Pool) -> None:
        """Grant as many queued waiters as the current pool state allows."""
        while True:
            if pool.handoff is not None:
                # Reserved return priority: while a handoff is active, only
                # the handoff's own child/resume waiters may acquire; sibling
                # tabs queue behind the reservation (LH2 / M9).
                self._drain_handoff(pool)
                return
            if pool.exclusive is not None:
                return                       # exclusive holds the pool
            if not pool.active:
                waiter = self._pick_waiter(pool)
                if waiter is None:
                    return
                self._grant(pool, waiter)
                continue
            # A resident model is loaded: only same-key shared waiters
            # proceed, and never ahead of an exclusive or sufficiently aged
            # cross-model head waiter (ARCH-14 exclusive starvation).
            resident = pool.resident
            mc = pool.resident_mc
            if mc == 0 or len(pool.active) < mc:
                same = self._first_same_key(pool, resident)
                if same is not None and not self._head_waiter_blocks(pool,
                                                                     same):
                    self._grant(pool, same)
                    continue
            return

    def _drain_handoff(self, pool: _Pool) -> None:
        """Grant only the active handoff's own waiters (child + parent resume);
        unrelated siblings remain queued behind the reserved slot."""
        ho = pool.handoff
        if ho is None:
            return
        if pool.exclusive is not None:
            return
        if not pool.active:
            waiter = self._pick_handoff_waiter(pool, ho.ticket_id)
            if waiter is None:
                return
            self._grant(pool, waiter)
            return
        resident = pool.resident
        mc = pool.resident_mc
        if mc == 0 or len(pool.active) < mc:
            same = self._first_handoff_same_key(pool, ho.ticket_id, resident)
            if same is not None:
                self._grant(pool, same)
                return

    def _pick_handoff_waiter(self, pool: _Pool,
                             ticket_id: str) -> "_Waiter | None":
        now = self._clock()
        candidates = [w for w in pool.waiters
                      if w.handoff_ticket_id == ticket_id
                      and not self._eviction_blocked_locked(w.key.server_url,
                                                            w.key.model_id)]
        if not candidates:
            return None
        exclusive = [w for w in candidates if w.exclusive]
        if exclusive:
            return max(exclusive,
                       key=lambda w: (self._aging(w, now), -w.seq))
        return max(candidates, key=lambda w: self._waiter_score(w, pool, now))

    def _first_handoff_same_key(self, pool: _Pool, ticket_id: str,
                                resident: ModelKey) -> "_Waiter | None":
        for w in pool.waiters:
            if w.handoff_ticket_id == ticket_id and not w.exclusive \
                    and w.key == resident \
                    and not self._eviction_blocked_locked(w.key.server_url,
                                                          w.key.model_id):
                return w
        return None

    def _head_waiter_blocks(self, pool: _Pool, same: _Waiter) -> bool:
        """Whether ``same`` (a same-key shared waiter) must yield the pool.

        An exclusive waiter (calibrate / models scan / explicit unload) always
        blocks further same-key sharing so the pool can drain toward it. A
        cross-model waiter blocks once its priority + aging score catches up
        with the same-key waiter's score (which carries the cache-affinity
        boost), bounding starvation without giving up cache affinity for
        short waits.
        """
        now = self._clock()
        same_score = self._waiter_score(same, pool, now)
        for w in pool.waiters:
            if w is same:
                continue
            if self._eviction_blocked_locked(w.key.server_url,
                                             w.key.model_id):
                continue
            if w.exclusive:
                return True
            if w.key != pool.resident \
                    and self._waiter_score(w, pool, now) >= same_score:
                return True
        return False

    def _pick_waiter(self, pool: _Pool) -> "_Waiter | None":
        now = self._clock()
        candidates = [w for w in pool.waiters
                      if not self._eviction_blocked_locked(w.key.server_url,
                                                           w.key.model_id)]
        if not candidates:
            return None
        # Exclusive waiters (calibrate / models scan) win when the pool frees.
        exclusive = [w for w in candidates if w.exclusive]
        if exclusive:
            return max(exclusive,
                       key=lambda w: (self._aging(w, now), -w.seq))
        best: _Waiter | None = None
        best_score: float | None = None
        for w in candidates:
            score = self._waiter_score(w, pool, now)
            if best is None or score > best_score:
                best, best_score = w, score
        return best

    def _waiter_score(self, w: _Waiter, pool: _Pool, now: float) -> float:
        score = float(int(w.priority))
        if w.key == pool.last_resident:
            score += CACHE_AFFINITY_BOOST
        score += self._aging(w, now)
        return score

    def _first_same_key(self, pool: _Pool, resident: ModelKey) -> "_Waiter | None":
        for w in pool.waiters:
            if not w.exclusive and w.key == resident \
                    and not self._eviction_blocked_locked(w.key.server_url,
                                                          w.key.model_id):
                return w
        return None

    def _grant(self, pool: _Pool, waiter: _Waiter) -> None:
        pool.waiters.remove(waiter)
        rec = _LeaseRecord(self._new_id(), waiter.session_id, waiter.key,
                           waiter.priority, waiter.exclusive,
                           waiter.do_not_evict, waiter.pinned, self._clock(),
                           pool.key, cancel_event=waiter.cancel_event)
        # Register atomically with the grant (ARCH-14): from the moment the
        # pool counts this lease, can_evict / release_session / snapshot see
        # it too. Caller holds ``self._cond``.
        self._leases[rec.lease_id] = rec
        waiter.granted = True
        waiter.record = rec
        if waiter.exclusive:
            pool.exclusive = rec
        else:
            prev_resident = pool.resident
            was_active = bool(pool.active)
            pool.active.append(rec)
            pool.resident = waiter.key
            pool.resident_mc = waiter.mc
            pool.last_resident = waiter.key
            if not was_active or prev_resident != waiter.key:
                self._note_residency(
                    "resident" if (not was_active or prev_resident is None)
                    else "switch", waiter.key, prev_resident)
            elif prev_resident == waiter.key:
                self._note_residency("reuse", waiter.key, prev_resident)
        if (waiter.handoff_ticket_id is not None and pool.handoff is not None
                and pool.handoff.ticket_id == waiter.handoff_ticket_id
                and not waiter.handoff_resume):
            pool.handoff.child_leases.append(rec.lease_id)

    # -------------------------------------------------------------- release
    def release(self, lease_id: str) -> bool:
        with self._cond:
            had_lease = lease_id in self._leases
            pool_key = self._release_locked(lease_id)
            self._cond.notify_all()
        if pool_key is not None:
            self._release_device_if_idle(pool_key)
        return had_lease

    def _release_locked(self, lease_id: str) -> str | None:
        rec = self._leases.pop(lease_id, None)
        if rec is None or rec.pool_key is None:
            return None
        pool = self._pools.get(rec.pool_key)
        if pool is None:
            return rec.pool_key
        if rec.exclusive:
            if pool.exclusive is rec:
                pool.exclusive = None
        else:
            if rec in pool.active:
                pool.active.remove(rec)
            if not pool.active:
                pool.resident = None
        self._drain(pool)
        return rec.pool_key

    def release_session(self, session_id: str) -> int:
        """Release every lease held by ``session_id`` (hosted included) and
        cancel its queued waiters. Returns the number of leases released.

        Dropped waiters are marked ``cancelled`` and woken so their acquire
        calls raise immediately instead of hanging until the acquire timeout
        (ARCH-14 300s hang)."""
        touched: set[str] = set()
        with self._cond:
            ids = [lid for lid, rec in self._leases.items()
                   if rec.session_id == session_id]
            for lid in ids:
                pool_key = self._release_locked(lid)
                if pool_key is not None:
                    touched.add(pool_key)
            for pool in self._pools.values():
                dropped = [w for w in pool.waiters
                           if w.session_id == session_id]
                if dropped:
                    for w in dropped:
                        w.cancelled = True
                        pool.waiters.remove(w)
                        self.record_cancellation("release_session")
                    self._drain(pool)
                    touched.add(pool.key)
            self._cond.notify_all()
        for pool_key in touched:
            self._release_device_if_idle(pool_key)
        return len(ids)

    # -------------------------------------------------------------- eviction
    def can_evict(self, base_url: str, model_id: str = "") -> bool:
        """False when a model is protected from the auto-evict handshake.

        With ``model_id`` given, only leases of that model block eviction;
        with ``model_id == ""``, any lease on the server does. A
        ``do_not_evict`` or ``pinned`` lease, and any *non-exclusive* lease
        (an active session's model), protect the model. An exclusive lease
        (calibrate / models scan) only blocks *new* acquisitions, never the
        holder's own load/unload, so it does not veto eviction here. An
        in-flight eviction guard on the same key also blocks a second
        concurrent eviction."""
        from . import servers as servers_mod

        url = servers_mod.normalize_url(base_url)
        with self._cond:
            return self._can_evict_locked(url, model_id)

    def _can_evict_locked(self, url: str, model_id: str) -> bool:
        """``can_evict`` body; caller holds ``self._cond``."""
        if self._eviction_blocked_locked(url, model_id):
            return False
        for rec in self._leases.values():
            if rec.key.server_url != url:
                continue
            if model_id and rec.key.model_id != model_id:
                continue
            if rec.do_not_evict or rec.pinned:
                return False
            if not rec.exclusive:
                return False
        for key in self._pinned:
            if key.server_url == url and (not model_id
                                          or key.model_id == model_id):
                return False
        return True

    @contextmanager
    def eviction_lease(self, base_url: str, model_id: str = "") -> Iterator[bool]:
        """Hold an eviction guard across an HTTP unload handshake (ARCH-14
        TOCTOU).

        Yields ``True`` when the caller may proceed with the unload: the
        model is not leased/pinned, and from this moment new acquisitions
        for the key queue behind the guard instead of granting, so no
        session can slip in between the eviction check and the unload
        landing. Yields ``False`` when the model is protected or another
        eviction already holds the guard -- the caller must skip the unload.

        The guard is a mark, not a drain: it never waits on active leases
        for *other* models, so the auto-evict handshake is not stalled by an
        unrelated busy session. Always releases the guard on exit, even when
        the body raises. ``model_id == ""`` guards the whole server.
        """
        from . import servers as servers_mod

        url = servers_mod.normalize_url(base_url)
        key = ModelKey(url, str(model_id or ""))
        acquired = False
        with self._cond:
            if self._can_evict_locked(url, key.model_id):
                self._evicting.add(key)
                acquired = True
        try:
            yield acquired
        finally:
            if acquired:
                with self._cond:
                    self._evicting.discard(key)
                    for pool in self._pools.values():
                        self._drain(pool)
                    self._cond.notify_all()

    def pin(self, base_url: str, model_id: str, *,
            cfg: Any = None) -> dict[str, Any]:
        """Pin a model so the evict handshake leaves it resident.

        Passes through to Lemonade / the server pin API when available and
        gracefully no-ops offline / on non-Lemonade runtimes.
        """
        from . import servers as servers_mod

        url = servers_mod.normalize_url(base_url)
        with self._cond:
            self._pinned.add(ModelKey(url, model_id))
        server_result: dict[str, Any] = {}
        try:
            server_result = servers_mod.pin_server_model(
                base_url, model_id, pinned=True, config=cfg)
        except Exception:
            pass
        return {"ok": True, "server_url": url, "model_id": model_id,
                "pinned": True, "server": server_result}

    def unpin(self, base_url: str, model_id: str, *,
              cfg: Any = None) -> dict[str, Any]:
        from . import servers as servers_mod

        url = servers_mod.normalize_url(base_url)
        with self._cond:
            self._pinned.discard(ModelKey(url, model_id))
        server_result: dict[str, Any] = {}
        try:
            server_result = servers_mod.pin_server_model(
                base_url, model_id, pinned=False, config=cfg)
        except Exception:
            pass
        return {"ok": True, "server_url": url, "model_id": model_id,
                "pinned": False, "server": server_result}

    def recover_abandoned_leases(
        self,
        *,
        abandoned_session_ids: Iterable[str] = (),
        active_session_ids: Iterable[str] = (),
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Safe startup/recovery lease reclaim (see module helper)."""
        return reclaim_abandoned_leases(
            self, abandoned_session_ids=abandoned_session_ids,
            active_session_ids=active_session_ids, dry_run=dry_run)

    # ------------------------------------------------------------- reconcile
    def reconcile(self, cfg: Any) -> dict[str, Any]:
        """Inspect server health / loaded models and reconcile stale pinned
        tracking. Never raises and never blocks on a sleeping server."""
        from . import servers as servers_mod

        out: dict[str, Any] = {"ok": True, "servers": [], "stale_cleared": 0}
        try:
            states = servers_mod.list_server_states(cfg) if cfg is not None else []
        except Exception:
            states = []
        for st in states:
            url = servers_mod.normalize_url(str(st.get("base_url") or ""))
            loaded = {str(m) for m in (st.get("loaded_models") or []) if m}
            online = bool(st.get("online"))
            out["servers"].append({
                "url": url,
                "online": online,
                "loaded_models": sorted(loaded),
            })
            if not online:
                # An offline / sleeping server reports no loaded models; that
                # is not evidence its pins are stale. Keep them (ARCH-14
                # offline pin wipe) and reconcile again when it is back.
                continue
            with self._cond:
                stale = [k for k in self._pinned
                         if k.server_url == url and k.model_id not in loaded]
            for k in stale:
                with self._cond:
                    self._pinned.discard(k)
                out["stale_cleared"] += 1
        return out

    # -------------------------------------------------------------- handoff
    def suspend_for_handoff(
        self,
        parent_lease: LeaseHandle,
        child_key: ModelKey | None = None,
        *,
        cancel_event: threading.Event | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> HandoffTicket:
        """Atomically suspend ``parent_lease`` while holding reserved return
        priority for the parent on the same pool (M9 / LH2).

        Prevents self-deadlock (including same-model ``max_concurrency=1``):
        the parent leaves the pool so its own child can acquire, and prevents
        unrelated sibling tabs/processes from stealing the GPU mid-handoff.
        """
        del child_key  # accepted for contract parity; acquire_child may use it
        del cancel_event, timeout_s
        with self._cond:
            rec = self._leases.get(parent_lease.lease_id)
            if rec is None or rec.pool_key is None:
                raise ValueError("parent lease is not held (or is hosted)")
            if rec.exclusive:
                raise ValueError("cannot hand off an exclusive lease")
            pool = self._pools.get(rec.pool_key)
            if pool is None:
                raise ValueError("unknown pool for the parent lease")
            if pool.handoff is not None:
                raise RuntimeError("a handoff is already active on this pool")
            # Suspend WITHOUT draining: remove the parent from the active set
            # but keep the reserved slot open for the handoff participants.
            self._leases.pop(rec.lease_id, None)
            if rec in pool.active:
                pool.active.remove(rec)
            if not pool.active:
                pool.resident = None
            ticket_id = f"handoff_{uuid.uuid4().hex}"
            pool.handoff = _HandoffState(
                ticket_id=ticket_id,
                parent_lease_id=rec.lease_id,
                parent_session_id=rec.session_id,
                parent_key=rec.key,
                parent_priority=rec.priority,
                parent_do_not_evict=rec.do_not_evict,
                parent_pinned=rec.pinned,
            )
            ticket = HandoffTicket(
                ticket_id=ticket_id, parent_lease_id=rec.lease_id,
                parent_session_id=rec.session_id, parent_key=rec.key,
                pool_key=rec.pool_key,
                state=HandoffState.SUSPENDING_PARENT.value,
                created_at=self._clock(), _manager=self)
        self._emit_event("subagent_swap", {
            "parent_session_id": rec.session_id,
            "from_state": "ACTIVE", "to_state": "SUSPENDING_PARENT",
            "server_url": rec.key.server_url, "loaded_model": rec.key.model_id,
        })
        return ticket

    def resume_from_handoff(
        self,
        ticket: HandoffTicket,
        *,
        cancel_event: threading.Event | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> LeaseHandle:
        """Reclaim the parent's reserved slot (alias of
        ``ticket.resume_parent``) once the child batch has finished."""
        return self._handoff_resume_parent(ticket.ticket_id,
                                           cancel_event=cancel_event,
                                           timeout_s=timeout_s)

    def _handoff_pool(self, ticket_id: str) -> _Pool:
        """Locate the pool backing an active handoff, else raise."""
        for pool in self._pools.values():
            if pool.handoff is not None and pool.handoff.ticket_id == ticket_id:
                if pool.handoff.aborted:
                    raise RuntimeError("handoff aborted")
                return pool
        raise RuntimeError("handoff ticket is no longer active")

    def _handoff_acquire_child(
        self, ticket_id: str, child_session_id: str,
        child_key: ModelKey | None, *, cfg: Any = None,
        cancel_event: threading.Event | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> LeaseHandle:
        with self._cond:
            pool = self._handoff_pool(ticket_id)
            ho = pool.handoff
            if child_key is None:
                child_key = ho.parent_key
        return self._acquire_local(
            child_session_id, child_key, LeasePriority.HIGH, False,
            False, False, timeout_s, cancel_event, cfg,
            handoff_ticket_id=ticket_id, pool_key_override=pool.key)

    def _handoff_resume_parent(
        self, ticket_id: str, *, cancel_event: threading.Event | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> LeaseHandle:
        with self._cond:
            pool = self._handoff_pool(ticket_id)
            ho = pool.handoff
            pool_key = pool.key
            session_id = ho.parent_session_id
            key = ho.parent_key
            priority = ho.parent_priority
            do_not_evict = ho.parent_do_not_evict
            pinned = ho.parent_pinned
        handle = self._acquire_local(
            session_id, key, priority, False, do_not_evict, pinned,
            timeout_s, cancel_event, None, handoff_ticket_id=ticket_id,
            handoff_resume=True, pool_key_override=pool_key)
        # Reservation fulfilled: release the reserved slot for siblings.
        with self._cond:
            pool = self._pools.get(pool_key)
            if pool is not None and pool.handoff is not None \
                    and pool.handoff.ticket_id == ticket_id:
                pool.handoff = None
                self._drain(pool)
                self._cond.notify_all()
        self._emit_event("subagent_swap", {
            "parent_session_id": session_id,
            "from_state": "RELOADING_PARENT", "to_state": "ACTIVE",
            "loaded_model": key.model_id, "server_url": key.server_url,
        })
        return handle

    def _handoff_abort(self, ticket_id: str) -> None:
        pool_key: str | None = None
        with self._cond:
            for pool in self._pools.values():
                if pool.handoff is not None \
                        and pool.handoff.ticket_id == ticket_id:
                    ho = pool.handoff
                    pool_key = pool.key
                    for lid in list(ho.child_leases):
                        self._release_locked(lid)
                    pool.handoff = None
                    self._drain(pool)
                    self._cond.notify_all()
                    break
        if pool_key is not None:
            self._release_device_if_idle(pool_key)

    @contextmanager
    def eviction_guard(
        self,
        key: ModelKey,
        *,
        owner_lease_id: str = "",
        server_wide: bool = False,
    ) -> Iterator[bool]:
        """An eviction guard matching the M9 contract signature.

        Wraps :meth:`eviction_lease`; ``server_wide`` guards the whole server
        (``model_id == ""``). ``owner_lease_id`` is accepted for contract
        parity: the guard already never bypasses another holder's active or
        pinned lease, and an exclusive (calibrate/scan) lease never vetoes its
        own holder's unload.
        """
        del owner_lease_id
        url = key.server_url
        model_id = "" if server_wide else key.model_id
        with self.eviction_lease(url, model_id) as allowed:
            yield allowed

    def snapshot(self) -> dict[str, Any]:
        """JSON-safe accounting of active leases, pinned models and waiters."""
        with self._cond:
            leases = [{
                "lease_id": rec.lease_id,
                "session_id": rec.session_id,
                "server_url": rec.key.server_url,
                "model_id": rec.key.model_id,
                "priority": int(rec.priority),
                "exclusive": rec.exclusive,
                "do_not_evict": rec.do_not_evict,
                "pinned": rec.pinned,
                "acquired_at": rec.acquired_at,
                "hosted": rec.pool_key is None,
            } for rec in self._leases.values()]
            pinned = [{"server_url": k.server_url, "model_id": k.model_id}
                      for k in sorted(self._pinned, key=lambda k: (k.server_url,
                                                                   k.model_id))]
            now = self._clock()
            waiters: list[dict[str, Any]] = []
            for pool in self._pools.values():
                holder_sid, holder_model, exclusive = self._holder_locked(pool)
                for position, waiter in enumerate(pool.waiters, start=1):
                    waiters.append({
                        "session_id": waiter.session_id,
                        "server_url": waiter.key.server_url,
                        "model_id": waiter.key.model_id,
                        "wait_seconds": round(
                            max(0.0, now - waiter.enqueued_at), 2),
                        "holder_session_id": holder_sid,
                        "holder_model": holder_model,
                        "exclusive_holder": exclusive,
                        "queue_position": position,
                    })
        handoffs = [
            {"ticket_id": pool.handoff.ticket_id,
             "parent_session_id": pool.handoff.parent_session_id,
             "parent_model": pool.handoff.parent_key.model_id,
             "child_leases": list(pool.handoff.child_leases),
             "aborted": pool.handoff.aborted}
            for pool in self._pools.values() if pool.handoff is not None]
        metrics = self.telemetry()
        return {"active_leases": leases, "pinned": pinned,
                "single_gpu_pool": self.single_gpu_pool, "waiters": waiters,
                "handoffs": handoffs, "metrics": metrics,
                "resident_models": metrics["resident_models"]}


def _pid_alive(pid: int) -> bool:
    """Cross-OS PID liveness check (Linux/macOS/Windows, zombie-aware)."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    try:
        from . import workspace as workspace_mod
        return bool(workspace_mod._pid_alive(pid_int))
    except Exception:
        if os.name == "nt":  # pragma: no cover - Windows fallback
            return True
        try:
            os.kill(pid_int, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True


class _Flock:
    """A brief, OS-released-on-crash advisory lock guarding a read-modify-write
    of one lease record. ``fcntl.flock`` on POSIX, ``msvcrt.locking`` on
    Windows. Never held across a wait: a killed process drops it instantly."""

    def __init__(self, path: str) -> None:
        self.path = str(path)
        self.fd: int | None = None

    def __enter__(self) -> "_Flock":
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:  # pragma: no cover - Windows
                import msvcrt
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\0")
                except OSError:
                    pass
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        except Exception:
            os.close(fd)
            raise
        self.fd = fd
        return self

    def __exit__(self, *exc: Any) -> None:
        fd, self.fd = self.fd, None
        if fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            else:  # pragma: no cover - Windows
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)


class CrossProcessDeviceLease:
    """Crash-recoverable file-backed device lease for cooperating local
    processes (GUI, TUI, CLI, daemon, scheduler) with no always-on daemon.

    Lock directory: ``USER_STATE_DIR/leases/`` (overridable for tests). Each
    canonical pool identity gets one JSON record guarded by a brief
    ``fcntl.flock``/``msvcrt`` lock. A record carries a unique ownership
    token (generation + UUID + PID + process start time) plus a heartbeat, so:

    * a crashed process leaves a record whose heartbeat expires / PID dies and
      is reclaimed cleanly by the next waiter (never wedging the GPU);
    * an old/stale owner's ``release(token)`` NEVER clears a newer
      reservation (the token no longer matches the record's).
    """

    def __init__(self, lease_dir: str | Path | None = None, *,
                 heartbeat_ttl_s: float = DEFAULT_HEARTBEAT_TTL_S,
                 poll_interval_s: float = LEASE_POLL_INTERVAL_S) -> None:
        if lease_dir is None:
            from . import instance_paths
            lease_dir = instance_paths.user_state_dir() / "leases"
        self.lease_dir = Path(lease_dir)
        self.lease_dir.mkdir(parents=True, exist_ok=True)
        self.heartbeat_ttl_s = float(heartbeat_ttl_s)
        self.heartbeat_interval_s = max(0.05, self.heartbeat_ttl_s / 3.0)
        self.poll_interval_s = float(poll_interval_s)
        self._pid = os.getpid()
        self._started_at = _process_start_time(self._pid)
        self._owner_id = f"{self._pid}:{uuid.uuid4().hex[:8]}"
        self._held: dict[str, str] = {}            # pool_hash -> token
        self._lost_tokens: set[str] = set()
        self._on_lost_callbacks: dict[str, list[Any]] = {}
        self._heartbeats: dict[str, tuple[threading.Thread,
                                          threading.Event]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------- paths
    @staticmethod
    def _pool_hash(pool_key: str) -> str:
        key = str(pool_key)
        if "://" in key:                     # URL alias -> canonical identity
            key = canonical_device_url(key)
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]

    def _record_path(self, pool_hash: str) -> Path:
        return self.lease_dir / f"{pool_hash}.lease"

    @staticmethod
    def _lock_path(record_path: Path) -> Path:
        return Path(str(record_path) + ".lock")

    @staticmethod
    def _token_pool_hash(token: str) -> str:
        return token.split(":", 1)[0]

    # ------------------------------------------------------- record helpers
    def _read_record(self, path: Path) -> dict[str, Any] | None:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        if not raw.strip():
            return None
        try:
            record = json.loads(raw)
        except ValueError:
            return None          # corrupt -> reclaimable
        return record if isinstance(record, dict) else None

    def _write_record(self, path: Path, record: dict[str, Any] | None) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(record or {}, sort_keys=True),
                       encoding="utf-8")
        os.replace(tmp, path)

    def _stale(self, record: dict[str, Any] | None) -> bool:
        if not record:
            return True
        pid = int(record.get("pid", 0) or 0)
        if pid <= 0:
            return True
        if pid != self._pid:
            if not _pid_alive(pid):
                return True
            rec_start = float(record.get("started_at", 0) or 0)
            if rec_start > 0.0:
                cur_start = _process_start_time(pid)
                if cur_start > 0.0 and abs(rec_start - cur_start) > 2.0:
                    return True
            # Owner process is alive with matching identity: NEVER steal its
            # GPU lease solely because wall-clock heartbeat TTL elapsed across
            # host suspend/resume (W060).
            return False
        rec_start = float(record.get("started_at", 0) or 0)
        if (rec_start > 0.0 and self._started_at > 0.0
                and abs(rec_start - self._started_at) > 2.0):
            return True
        return False

    def register_loss_callback(self, token: str, callback) -> None:
        """Register ``callback(token)`` to be invoked if ``token`` is lost."""
        if not token or not callable(callback):
            return
        already_lost = False
        with self._lock:
            if token in self._lost_tokens:
                already_lost = True
            else:
                self._on_lost_callbacks.setdefault(token, []).append(callback)
        if already_lost:
            try:
                callback(token)
            except Exception:
                pass

    def _on_token_lost(self, token: str,
                       record: dict[str, Any] | None = None) -> None:
        del record
        pool_hash = self._token_pool_hash(token)
        with self._lock:
            self._lost_tokens.add(token)
            if len(self._lost_tokens) > 256:
                self._lost_tokens = set(list(self._lost_tokens)[-128:])
            if self._held.get(pool_hash) == token:
                self._held.pop(pool_hash, None)
            callbacks = self._on_lost_callbacks.pop(token, [])
        self._stop_heartbeat(token)
        for cb in callbacks:
            try:
                cb(token)
            except Exception:
                pass

    def verify_ownership(self, token: str) -> None:
        """Verify ``token`` still owns its on-disk lease record. Raises
        :class:`LeaseLostError` when the record was revoked or overwritten."""
        if not token:
            raise LeaseLostError("missing device lease token")
        with self._lock:
            if token in self._lost_tokens:
                raise LeaseLostError(
                    f"device lease ownership lost (token={token})")
        pool_hash = self._token_pool_hash(token)
        record_path = self._record_path(pool_hash)
        lost = False
        record = None
        with _Flock(str(self._lock_path(record_path))):
            record = self._read_record(record_path)
            if not record or record.get("token") != token:
                lost = True
        if lost:
            self._on_token_lost(token, record)
            raise LeaseLostError(
                f"device lease ownership lost for {pool_hash} (token={token})")

    def revoke(self, pool_key: str) -> bool:
        """Explicitly revoke any held lease record for ``pool_key`` on disk."""
        pool_hash = self._pool_hash(str(pool_key or ""))
        record_path = self._record_path(pool_hash)
        revoked_tok = ""
        with _Flock(str(self._lock_path(record_path))):
            record = self._read_record(record_path)
            if record:
                revoked_tok = str(record.get("token") or "")
                self._write_record(record_path, None)
        if revoked_tok:
            self._on_token_lost(revoked_tok, None)
        return bool(revoked_tok)

    # ------------------------------------------------------------- acquire
    def acquire(
        self,
        pool_key: str,
        *,
        session_id: str,
        server_url: str,
        model_id: str,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        cancel_event: threading.Event | None = None,
    ) -> str:
        """Reserve the device slot for ``pool_key`` and return an ownership
        token. Blocks (with cancellation/timeout) while a live other owner
        holds the slot; recovers a stale record cleanly."""
        pool_key = str(pool_key or "")
        pool_hash = self._pool_hash(pool_key)
        with self._lock:
            existing = self._held.get(pool_hash)
        if existing is not None:
            self.verify_ownership(existing)
            return existing
        record_path = self._record_path(pool_hash)
        lock_path = self._lock_path(record_path)
        deadline = None
        if timeout_s and timeout_s > 0:
            deadline = time.monotonic() + float(timeout_s)
        token = ""
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("lease acquisition cancelled")
            with _Flock(str(lock_path)):
                record = self._read_record(record_path)
                if not record or self._stale(record):
                    generation = (int(record.get("generation", 0)) + 1
                                  if record else 1)
                    token = f"{pool_hash}:{generation}:{uuid.uuid4().hex[:16]}"
                    self._write_record(record_path, {
                        "token": token,
                        "generation": generation,
                        "owner_id": self._owner_id,
                        "pid": self._pid,
                        "started_at": self._started_at,
                        "heartbeat_at": time.time(),
                        "heartbeat_mono": time.monotonic(),
                        "server_url": str(server_url or ""),
                        "model_id": str(model_id or ""),
                        "session_id": str(session_id or ""),
                        "pool_key": pool_key,
                    })
                    break
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(
                    f"timed out waiting for device lease on {pool_key}")
            time.sleep(self.poll_interval_s)
        with self._lock:
            self._held[pool_hash] = token
        self._start_heartbeat(token)
        return token

    # ------------------------------------------------------------ heartbeat
    def heartbeat(self, token: str) -> None:
        """Refresh the record's liveness stamp. Raises :class:`LeaseLostError`
        when the token is no longer the active owner on disk."""
        pool_hash = self._token_pool_hash(token)
        record_path = self._record_path(pool_hash)
        lost = False
        record = None
        with _Flock(str(self._lock_path(record_path))):
            record = self._read_record(record_path)
            if record and record.get("token") == token:
                record["heartbeat_at"] = time.time()
                record["heartbeat_mono"] = time.monotonic()
                self._write_record(record_path, record)
            else:
                lost = True
        if lost:
            self._on_token_lost(token, record)
            raise LeaseLostError(
                f"device lease ownership lost for {pool_hash} (token={token})")

    def _start_heartbeat(self, token: str) -> None:
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(self.heartbeat_interval_s):
                path = self._record_path(self._token_pool_hash(token))
                lost = False
                record = None
                try:
                    with _Flock(str(self._lock_path(path))):
                        record = self._read_record(path)
                        if not record or record.get("token") != token:
                            lost = True
                        else:
                            record["heartbeat_at"] = time.time()
                            record["heartbeat_mono"] = time.monotonic()
                            self._write_record(path, record)
                except Exception:
                    return
                if lost:
                    self._on_token_lost(token, record)
                    return

        thread = threading.Thread(target=loop, daemon=True,
                                  name=f"pedacito-lease-hb-{token[:8]}")
        with self._lock:
            self._heartbeats[token] = (thread, stop)
        thread.start()

    def _stop_heartbeat(self, token: str) -> None:
        with self._lock:
            entry = self._heartbeats.pop(token, None)
        if entry is not None:
            entry[1].set()

    # ------------------------------------------------------------- release
    def release(self, token: str) -> bool:
        """Release the slot ONLY if ``token`` still owns it. A stale owner's
        token never clears a newer reservation. Returns True when released."""
        pool_hash = self._token_pool_hash(token)
        with self._lock:
            held = self._held.get(pool_hash)
            if held is not None and held != token:
                return False
            self._held.pop(pool_hash, None)
            self._on_lost_callbacks.pop(token, None)
        record_path = self._record_path(pool_hash)
        cleared = False
        with _Flock(str(self._lock_path(record_path))):
            record = self._read_record(record_path)
            if record and record.get("token") == token:
                self._write_record(record_path, None)
                cleared = True
        self._stop_heartbeat(token)
        return cleared

    def current_holder(self, pool_key: str) -> dict[str, Any] | None:
        """The live record for ``pool_key`` (or None). Unknown external owners
        are reported, never silently claimed."""
        record = self._read_record(
            self._record_path(self._pool_hash(str(pool_key))))
        if not record:
            return None
        out = dict(record)
        out["stale"] = self._stale(record)
        return out

    def reclaim_stale(self, *, dry_run: bool = False) -> list[dict[str, Any]]:
        """Clear abandoned on-disk device leases whose owner is provably dead.

        A record is stale only when its PID is gone (or reused with a
        different process start time); a live owner is NEVER stolen even if
        its wall-clock heartbeat is old. Returns the reclaimed stale records
        (empty for a clean directory)."""
        reclaimed: list[dict[str, Any]] = []
        try:
            paths = sorted(self.lease_dir.glob("*.lease"))
        except OSError:
            return reclaimed
        for path in paths:
            lock_path = self._lock_path(path)
            try:
                with _Flock(str(lock_path)):
                    record = self._read_record(path)
                    if not record or not self._stale(record):
                        continue
                    info = {
                        "lease_file": path.name,
                        "pool_key": str(record.get("pool_key") or ""),
                        "session_id": str(record.get("session_id") or ""),
                        "pid": int(record.get("pid") or 0),
                        "token": str(record.get("token") or ""),
                    }
                    if not dry_run:
                        self._write_record(path, None)
                    reclaimed.append(info)
            except Exception:
                continue
        return reclaimed


def reclaim_abandoned_leases(
    manager: Any,
    *,
    abandoned_session_ids: Iterable[str] = (),
    active_session_ids: Iterable[str] = (),
    dry_run: bool = False,
) -> dict[str, Any]:
    """Release leases owned by abandoned worker sessions, never active ones.

    ``abandoned_session_ids`` must come from an authoritative ownership marker
    (for example an orphaned Pedacito worktree state dir). Any session still
    named in ``active_session_ids`` is preserved. Stale cross-process device
    records with provably dead owners are swept too; live/unrelated records
    are untouched. Never raises."""
    report: dict[str, Any] = {
        "released": 0, "released_sessions": [], "skipped_active": [],
        "stale_device_records": [], "errors": [],
    }
    abandoned = [str(s).strip() for s in (abandoned_session_ids or ())
                 if str(s or "").strip()]
    active = {str(s).strip() for s in (active_session_ids or ())
              if str(s or "").strip()}
    for sid in sorted(set(abandoned)):
        if sid in active:
            report["skipped_active"].append(sid)
            continue
        release = getattr(manager, "release_session", None) if manager is not None else None
        if callable(release):
            try:
                n = int(release(sid))
                if n:
                    report["released"] += n
                    report["released_sessions"].append(sid)
            except Exception as exc:
                report["errors"].append(
                    f"{sid}: {type(exc).__name__}: {exc}")
    # Sweep stale cross-process records even without an in-process manager.
    device_lease = getattr(manager, "_device_lease", None) if manager is not None else None
    if device_lease is not None:
        sweeper = getattr(device_lease, "reclaim_stale", None)
        if callable(sweeper):
            try:
                report["stale_device_records"] = list(
                    sweeper(dry_run=dry_run) or ())
            except Exception as exc:
                report["errors"].append(
                    f"device_lease: {type(exc).__name__}: {exc}")
    return report


def bound_context_by_headroom(
    requested_ctx: int,
    *,
    free_vram_mb: float | None,
    kv_mb_per_1k: float = 128.0,
    min_ctx: int = 2048,
    warm: bool | None = None,
    model_weights_mb: float = 0.0,
    reserve_mb: float = 0.0,
    enabled: bool | None = None,
    cfg: Any = None,
) -> dict[str, Any]:
    """Bound ``requested_ctx`` to measured VRAM KV headroom without swap/OOM.

    When ``inference_headroom_v2`` is disabled (via ``enabled=False`` or
    ``cfg.inference_headroom_v2 == False``), v0.9.2 behavior is preserved:
    ``requested_ctx`` is returned unchanged with ``clamped=False``.

    When ``warm`` is False (cold load) and ``model_weights_mb > 0``, weights
    and ``reserve_mb`` are deducted from ``free_vram_mb`` before sizing KV.
    When ``warm`` is True (model already resident), ``free_vram_mb`` already
    excludes resident weights so they are not double-counted.
    """
    req = max(0, int(requested_ctx or 0))
    if enabled is None:
        is_enabled = (
            bool(getattr(cfg, "inference_headroom_v2", False))
            if cfg is not None
            else True
        )
    else:
        is_enabled = bool(enabled)
    if not is_enabled:
        return {"context_window": req, "clamped": False, "reason": "flag_off"}
    if req <= 0:
        return {"context_window": 0, "clamped": False, "reason": "unbounded_request"}
    if free_vram_mb is None or isinstance(free_vram_mb, bool):
        return {"context_window": req, "clamped": False, "reason": "no_vram_telemetry"}
    try:
        free_mb = float(free_vram_mb)
    except (TypeError, ValueError):
        return {"context_window": req, "clamped": False, "reason": "no_vram_telemetry"}
    if not math.isfinite(free_mb):
        return {"context_window": req, "clamped": False, "reason": "no_vram_telemetry"}

    try:
        kv_rate = float(kv_mb_per_1k)
    except (TypeError, ValueError):
        kv_rate = 0.0
    if not math.isfinite(kv_rate) or kv_rate <= 0.0:
        return {"context_window": req, "clamped": False, "reason": "invalid_kv_rate"}

    weights_mb = (
        max(0.0, float(model_weights_mb or 0.0))
        if not isinstance(model_weights_mb, bool)
        else 0.0
    )
    res_mb = (
        max(0.0, float(reserve_mb or 0.0))
        if not isinstance(reserve_mb, bool)
        else 0.0
    )
    if not math.isfinite(weights_mb):
        weights_mb = 0.0
    if not math.isfinite(res_mb):
        res_mb = 0.0

    if warm is False and weights_mb > 0.0:
        avail_mb = max(0.0, free_mb - weights_mb - res_mb)
    else:
        avail_mb = max(0.0, free_mb - res_mb)

    supported = int(math.floor((avail_mb / kv_rate) * 1000.0)) if avail_mb > 0.0 else 0
    while supported > 0 and (supported * kv_rate / 1000.0) > avail_mb:
        supported -= 1

    floor_raw = int(min_ctx) if min_ctx is not None else 0
    floor_ctx = min(req, max(0, floor_raw))
    if supported >= floor_ctx:
        if supported < req:
            reason = (
                "cold_headroom_clamped"
                if (warm is False and weights_mb > 0.0)
                else "headroom_clamped"
            )
            return {"context_window": supported, "clamped": True, "reason": reason}
        return {"context_window": req, "clamped": False, "reason": "within_headroom"}

    return {
        "context_window": floor_ctx,
        "clamped": floor_ctx < req,
        "reason": "min_ctx_floor" if floor_ctx < req else "within_min_ctx",
    }


def reconcile_lease_ownership(
    manager: ModelLeaseManager | None,
    lease_handle: LeaseHandle | str | None,
    *,
    reason: str = "",
) -> dict[str, Any]:
    """Verify whether ``lease_handle`` is still owned by the current holder.

    - Never steals a live lease owned by the current or another live holder.
    - Cleanly releases stale/lost-server leases without double-releasing.
    - Preserves queue/suspend/handoff ordering and pinned models.
    """
    why = str(reason or "").strip()
    if manager is None or lease_handle is None:
        return {
            "ok": True,
            "lease_id": "",
            "owned": False,
            "released": False,
            "already_released": False,
            "stale": False,
            "lost": False,
            "pins_preserved": True,
            "reason": why or "no_lease",
        }

    is_handle = isinstance(lease_handle, LeaseHandle)
    lease_id = lease_handle.lease_id if is_handle else str(lease_handle or "")
    expected_sid = lease_handle.session_id if is_handle else ""
    if not lease_id:
        return {
            "ok": True,
            "lease_id": "",
            "owned": False,
            "released": False,
            "already_released": False,
            "stale": False,
            "lost": False,
            "pins_preserved": True,
            "reason": why or "no_lease",
        }

    with manager._cond:
        rec = manager._leases.get(lease_id)
        if rec is None:
            return {
                "ok": True,
                "lease_id": lease_id,
                "owned": False,
                "released": False,
                "already_released": True,
                "stale": False,
                "lost": False,
                "pins_preserved": True,
                "reason": why or "already_released",
            }
        if expected_sid and rec.session_id != expected_sid:
            return {
                "ok": True,
                "lease_id": lease_id,
                "owned": False,
                "released": False,
                "already_released": False,
                "stale": False,
                "lost": False,
                "pins_preserved": True,
                "reason": why or "holder_mismatch",
            }
        pool_key = rec.pool_key
        rec_lost = bool(rec.lost)
        tok = manager._device_tokens.get(pool_key) if pool_key is not None else None

    if pool_key is None:
        if rec_lost:
            released = bool(manager.release(lease_id))
            return {
                "ok": True,
                "lease_id": lease_id,
                "owned": False,
                "released": released,
                "already_released": not released,
                "stale": True,
                "lost": True,
                "pins_preserved": True,
                "reason": why or "lease_lost",
            }
        return {
            "ok": True,
            "lease_id": lease_id,
            "owned": True,
            "released": False,
            "already_released": False,
            "stale": False,
            "lost": False,
            "pins_preserved": True,
            "reason": why or "owned",
        }

    lost = rec_lost
    if not lost and manager._device_lease is not None:
        if tok is None:
            lost = True
        else:
            try:
                manager._device_lease.verify_ownership(tok)
            except LeaseLostError:
                manager._handle_device_token_lost(pool_key, tok)
                lost = True
            else:
                try:
                    holder = manager._device_lease.current_holder(pool_key)
                except Exception:
                    holder = None
                if holder is not None and holder.get("stale"):
                    manager._handle_device_token_lost(pool_key, tok)
                    lost = True

    if lost:
        released = bool(manager.release(lease_id))
        return {
            "ok": True,
            "lease_id": lease_id,
            "owned": False,
            "released": released,
            "already_released": not released,
            "stale": True,
            "lost": True,
            "pins_preserved": True,
            "reason": why or "lease_lost",
        }

    return {
        "ok": True,
        "lease_id": lease_id,
        "owned": True,
        "released": False,
        "already_released": False,
        "stale": False,
        "lost": False,
        "pins_preserved": True,
        "reason": why or "owned",
    }


reconcile_abandoned_leases = reclaim_abandoned_leases


def _process_start_time(pid: int) -> float:
    """Cross-OS immutable process start time (0.0 when unavailable)."""
    try:
        from . import workspace as workspace_mod
        return float(workspace_mod._process_start_time(int(pid)) or 0.0)
    except Exception:
        try:
            return float(os.path.getmtime(f"/proc/{int(pid)}"))
        except Exception:
            return 0.0


# ------------------------------------------------------------------ singleton
_default_manager: ModelLeaseManager | None = None
_default_lock = threading.Lock()

def default_lease_manager() -> ModelLeaseManager:
    """The process-default lease manager (one GPU pool).

    Cross-process arbitration (LH2) is ON by default so separate OS processes
    (GUI/TUI/CLI/daemon/scheduler) automatically serialize incompatible local
    loads via :class:`CrossProcessDeviceLease`. Tests isolate the lease dir via
    the ``USER_STATE_DIR`` fixture; production must never silently disable it.
    """
    global _default_manager
    if _default_manager is None:
        with _default_lock:
            if _default_manager is None:
                _default_manager = ModelLeaseManager(cross_process=True)
    return _default_manager


def reset_default_lease_manager() -> None:
    """Drop the process-default manager (for tests)."""
    global _default_manager
    with _default_lock:
        _default_manager = None


__all__ = [
    "LeaseLostError", "LeasePriority", "HandoffState", "ModelKey",
    "LeaseHandle", "LeaseWaitInfo", "HandoffTicket", "CrossProcessDeviceLease",
    "ModelLeaseManager", "bound_context_by_headroom", "canonical_device_url",
    "default_lease_manager", "reconcile_lease_ownership",
    "reclaim_abandoned_leases", "reconcile_abandoned_leases",
    "reset_default_lease_manager", "is_cpu_only_config",
    "is_cpu_only_target", "is_lan_url", "measure_hardware_headroom",
]
