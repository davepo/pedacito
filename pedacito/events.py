"""Structured, local-only telemetry: one JSON object per line.

    from . import events
    log = events.get(root, cfg)              # shared per project root
    log.emit("step", action="read", file="a.py", obs_tokens=212)
    events.attach(client, log)               # per-call usage, cache hits, cost

Files live in `<root>/.pedacito/events/<stamp>-<pid>.jsonl`, one per process,
rotated by `prune()`. Nothing is sent anywhere. String fields are passed
through `safety.redact` so a secret that surfaced in a tool argument never
lands on disk. `log.txt` stays the human-readable summary; this is the
machine-readable record `pedacito eval` and `config --cost` read.

Typed failure fields (additive; read by `autopsy.py`, never free text):
`step.obs_code` and `tool_result.obs_code` (a harness marker category on an
observation),
`payload_cut` (a step's payload was cut off), `step_rejected` (a malformed
step, `reason="malformed"`), `llm_error` (`code` is `context_overflow` or
`schema_rejection`), `budget_stop` (a refused call: `reason_code` names the
budget), `timeout` (a request or the run deadline ran out: `timeout_s`,
`reason_code`), and `test_result` (`ok`, `stopped`). Raw observations and
server bodies are never written as these fields.
"""

from __future__ import annotations

import contextvars
import atexit
import json
import os
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import safety, session_ctx

EVENT_DIR = "events"
TEST_CATEGORY_KIND = "test_category"

# `_clean_value` leaves numbers untouched and only redacts/caps strings, so
# scalar telemetry fields the trace inspector reads back (`duration_ms`,
# `elapsed_ms` as numbers, `prefix_hash` as a hex digest) already pass through
# the emit path unchanged and survive a write/read round trip.


# Structured effect-accounting event fields carry resolved filesystem paths
# that local consumers and truth audits read back; scrub secrets inside them
# without masking the path strings themselves.
_PATH_PRESERVING_EVENT_KEYS = frozenset({
    "accepted_effects",
    "external_effects",
    "accepted_external_effects",
})

# WP-9902: local operational event logs (`.pedacito/events/*.jsonl`) scrub
# secrets but preserve literal workspace/reference paths so local inspection,
# trace diagnostics and effect audits never see `[REDACTED]` path corruption.
# Shareable surfaces (debug-report / exports) re-redact BOTH paths and secrets
# on read via `safety.redact_for_export` / autopsy.redact_debug_text.
_LOCAL_EVENT_REDACT_PATHS = False


def _ensure_event_identity(kind: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Ensure delegated lifecycle events carry a non-empty ``run_id``.

    Callers may emit a child event outside the GUI run bus (e.g. a parallel
    scheduler thread); fall back to the current session run/bus id, the parent
    session id, or the child id so consumers never see an empty run id.
    """
    out = dict(fields or {})
    if str(kind or "") not in (
            "subagent_start", "subagent_step", "subagent_finished",
            "subagent_swap", "subagent_conflict", "subagent_evidence",
            "subagent_patchback", "subagent_failed"):
        return out
    if str(out.get("run_id") or "").strip():
        return out
    candidate = ""
    try:
        sess = session_ctx.current_session()
        if sess is not None:
            bus = getattr(sess, "event_bus", None)
            candidate = str(
                getattr(bus, "session_id", "")
                or getattr(sess, "session_id", "")
                or ""
            ).strip()
    except Exception:
        candidate = ""
    if not candidate:
        candidate = str(
            out.get("parent_session_id")
            or out.get("child_id")
            or out.get("session_id")
            or ""
        ).strip()
    if not candidate:
        candidate = f"run-{os.getpid()}"
    out["run_id"] = candidate
    return out


def _clean_value(
    v: Any, *, redact: bool, cap: int,
    redact_paths: bool = _LOCAL_EVENT_REDACT_PATHS,
) -> Any:
    if isinstance(v, str):
        return (
            safety.scrub(v, redact_paths=redact_paths)[:cap]
            if redact
            else v[:cap]
        )
    if isinstance(v, dict):
        out: dict[str, Any] = {}
        for k, x in v.items():
            sk = str(k)
            rk = safety.scrub(sk)[:cap] if redact else sk[:cap]
            keep_path = (not redact_paths) or (sk in _PATH_PRESERVING_EVENT_KEYS)
            out[rk] = _clean_value(
                x, redact=redact, cap=cap, redact_paths=not keep_path
            )
        return out
    if isinstance(v, (list, tuple)):
        return [
            _clean_value(x, redact=redact, cap=cap, redact_paths=redact_paths)
            for x in list(v)[:50]
        ]
    return v


@dataclass(frozen=True)
class EventEnvelope:
    """One sequenced, session-tagged event on a `SessionEventBus`."""

    seq: int
    session_id: str
    t: float
    kind: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "seq": self.seq,
            "session_id": self.session_id,
            "t": self.t,
            "kind": self.kind,
        }
        for k, v in self.payload.items():
            if k not in ("seq", "session_id", "t", "kind"):
                out[k] = v
        return out


class SessionEventBus:
    """Per-session monotonic event stream with bounded replay + optional JSONL sink."""

    def __init__(
        self,
        session_id: str,
        sink: EventLog | None = None,
        *,
        cap: int = 4000,
        redact: bool = True,
        redact_paths: bool = _LOCAL_EVENT_REDACT_PATHS,
    ) -> None:
        self.session_id = str(session_id)
        self._sink = sink
        self._cap = max(1, int(cap))
        self.redact = bool(redact)
        self.redact_paths = bool(redact_paths)
        self._cond = threading.Condition()
        self._events: deque[EventEnvelope] = deque(maxlen=self._cap)
        self._seq = 0
        self._t0 = time.time()
        self.closed = False
        self._listeners: list[Callable[[EventEnvelope], None]] = []
        self._listeners_lock = threading.Lock()

    @property
    def seq(self) -> int:
        with self._cond:
            return self._seq

    def emit(self, kind: str, _full: bool = False, **fields: Any) -> EventEnvelope:
        cap = 60000 if _full else 4000
        fields = _ensure_event_identity(str(kind), fields)
        cleaned = {
            (
                safety.scrub(str(k), redact_paths=self.redact_paths)[:cap]
                if self.redact else str(k)[:cap]
            ): _clean_value(
                v,
                redact=self.redact,
                cap=cap,
                redact_paths=self.redact_paths,
            )
            for k, v in fields.items()
        }
        with self._cond:
            self._seq += 1
            seq = self._seq
            env = EventEnvelope(
                seq=seq,
                session_id=self.session_id,
                t=round(time.time() - self._t0, 3),
                kind=str(kind),
                payload=cleaned,
            )
            self._events.append(env)
            self._cond.notify_all()

        with self._listeners_lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(env)
            except Exception:
                pass

        if self._sink is not None:
            try:
                sink_fields = {
                    k: v for k, v in fields.items()
                    if k not in ("session_id", "seq")
                }
                self._sink._emit_direct(
                    str(kind),
                    _full=_full,
                    session_id=self.session_id,
                    seq=seq,
                    **sink_fields,
                )
            except Exception:
                pass
        return env

    def replay(self, after_seq: int = 0) -> tuple[list[EventEnvelope], bool]:
        """Return `(events_after, resync_needed)` without blocking."""
        with self._cond:
            if after_seq > self._seq:
                return [], True
            if not self._events:
                return [], False
            oldest = self._events[0].seq
            if after_seq < oldest - 1:
                return [], True
            return [e for e in self._events if e.seq > after_seq], False

    def wait(
        self, after_seq: int, timeout: float = 15.0
    ) -> tuple[list[EventEnvelope], bool]:
        """Block up to `timeout` seconds until events newer than `after_seq` arrive."""
        with self._cond:
            if after_seq > self._seq:
                return [], True
            if not self.closed and self._seq <= after_seq:
                self._cond.wait(timeout)
            if after_seq > self._seq:
                return [], True
            if not self._events:
                return [], False
            oldest = self._events[0].seq
            if after_seq < oldest - 1:
                return [], True
            return [e for e in self._events if e.seq > after_seq], False

    def add_listener(self, fn: Callable[[EventEnvelope], None]) -> None:
        with self._listeners_lock:
            if fn not in self._listeners:
                self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[EventEnvelope], None]) -> None:
        with self._listeners_lock:
            try:
                self._listeners.remove(fn)
            except ValueError:
                pass

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()


class EventLog:
    """Append-only JSONL writer for one project root. Disabled logs are
    no-ops, and a write error disables the log rather than the run."""

    def __init__(self, root, enabled: bool = True, redact: bool = True,
                 keep: int = 20, redact_paths: bool = _LOCAL_EVENT_REDACT_PATHS):
        self.root = Path(root)
        self.enabled = bool(enabled)
        self.redact = bool(redact)
        self.redact_paths = bool(redact_paths)
        self.keep = int(keep or 0)
        self.path: Path | None = None
        self._lock = threading.Lock()
        self._t0 = time.time()
        self._counts: dict[str, int] = {}
        self._otel_exporter = None
        self._otel_lock = threading.Lock()
        # WP-8102: a transient write error (Windows sharing violation) retries
        # with bounded backoff and warns once instead of setting `enabled =
        # False`, which used to permanently silence logging for the session.
        self._warned = False
        self._warn_lock = threading.Lock()
        # `--jsonl`: also write every event, one per line, to this stream
        # (the real stdout, while human text is redirected to stderr).
        self.tee = None
        # Live observers, called as fn(kind, fields) for every emit (the GUI
        # streams steps from here). A failing listener is ignored.
        self.listeners: list = []

    def _open(self) -> Path | None:
        if self.path is not None:
            return self.path
        from . import instance_paths
        d = instance_paths.project_state_dir(self.root) / EVENT_DIR
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            self.enabled = False
            return None
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.path = d / f"{stamp}-{os.getpid()}.jsonl"
        if self.keep:
            prune(self.root, self.keep, current=self.path)
        return self.path

    def _emit_direct(
        self,
        kind: str,
        _full: bool = False,
        session_id: str = "",
        seq: int = 0,
        **fields,
    ) -> None:
        """Write one event directly to listeners/tee/JSONL without re-entering
        a SessionEventBus."""
        cap = 60000 if _full else 600
        fields = _ensure_event_identity(str(kind), fields)
        cleaned_fields = {
            (
                safety.scrub(str(k), redact_paths=self.redact_paths)[:cap]
                if self.redact else str(k)[:cap]
            ): self._clean(
                v, cap, redact_paths=self.redact_paths
            )
            for k, v in fields.items()
        }
        # WP-9004: snapshot the listener list under the log lock (a concurrent
        # attach/configure must not tear the iteration); listeners run OUTSIDE
        # the lock so a listener that emits cannot deadlock.
        with self._lock:
            listeners = list(self.listeners)
        for fn in listeners:
            try:
                fn(kind, dict(cleaned_fields))
            except Exception:
                pass
        if not self.enabled:
            return
        if str(kind) in ("subagent_start", "subagent_finished"):
            now_t = time.monotonic()
            try:
                root_key = str(Path(self.root).resolve())
            except Exception:
                root_key = str(self.root)
            key = (
                root_key,
                str(kind),
                str(fields.get("run_id") or ""),
                str(fields.get("child_id") or fields.get("session_id") or ""),
                str(fields.get("parent_session_id") or ""),
                str(fields.get("attempt_id") or ""),
            )
            with _lifecycle_dedup_lock:
                if len(_lifecycle_dedup) > 512:
                    for old_key, ts in list(_lifecycle_dedup.items()):
                        if now_t - ts > 2.5:
                            _lifecycle_dedup.pop(old_key, None)
                prev_t = _lifecycle_dedup.get(key)
                if prev_t is not None and (now_t - prev_t) <= 2.0:
                    return
                _lifecycle_dedup[key] = now_t
        try:
            rec: dict[str, Any] = {"t": round(time.time() - self._t0, 3), "kind": kind}
            if session_id:
                rec["session_id"] = str(session_id)
            if seq:
                rec["seq"] = int(seq)
            rec.update(cleaned_fields)
            line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
        except Exception as exc:
            self._warn_once(f"[events] could not serialise {kind}: {exc}")
            return
        with self._lock:
            self._counts[kind] = self._counts.get(kind, 0) + 1
            if self.tee is not None:
                try:
                    self.tee.write(line)
                    self.tee.flush()
                except (OSError, ValueError):
                    self.tee = None
            path = self._open()
            if path is None:
                return
            # WP-9004: the append (with its bounded retry) stays under the
            # lock -- two threads' lines can no longer interleave or land out
            # of order when a transient sharing violation forces a retry.
            self._write_line(path, line)

    def _warn_once(self, message: str) -> None:
        """One stderr warning per log, regardless of how many threads/errors
        race to report it."""
        with self._warn_lock:
            if self._warned:
                return
            self._warned = True
        print(message, file=sys.stderr)

    def _write_line(self, path: Path, line: str) -> None:
        """Append one line with a bounded retry/backoff. A transient Windows
        sharing violation must not permanently silence the log, so a failed
        append is retried a few times and, on final failure, only a single
        stderr warning is printed (the log stays enabled for the next write)."""
        delay = _WRITE_RETRY_BASE
        for attempt in range(_WRITE_RETRIES):
            try:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                return
            except OSError as exc:
                self._warn_once(
                    f"[events] could not write {path}: {exc} (will retry)")
                if attempt < _WRITE_RETRIES - 1:
                    time.sleep(delay)
                    delay = min(delay * 2, _WRITE_BACKOFF_MAX)
        self._warn_once(
            f"[events] giving up writing {path} after {_WRITE_RETRIES} "
            "attempts; logging stays enabled")

    def emit(
        self,
        kind: str,
        _full: bool = False,
        session_id: str = "",
        seq: int = 0,
        **fields,
    ) -> None:
        """Record one event (`_full`: keep long strings, for answers and
        diffs). Never raises."""
        sess = session_ctx.current_session()
        eff_sid = str(session_id or (sess.session_id if sess is not None else ""))
        eff_seq = int(seq or 0)
        if not eff_seq and sess is not None and sess.event_bus is not None:
            bus = sess.event_bus
            if not session_id or session_id == sess.session_id:
                try:
                    env = bus.emit(kind, _full=_full, **fields)
                    eff_seq = env.seq
                    if getattr(bus, "_sink", None) is self:
                        return
                except Exception:
                    pass
        self._emit_direct(
            kind, _full=_full, session_id=eff_sid, seq=eff_seq, **fields
        )

    def _clean(self, v, cap: int = 600, *,
               redact_paths: bool | None = None):
        eff = self.redact_paths if redact_paths is None else bool(redact_paths)
        return _clean_value(
            v, redact=self.redact, cap=cap, redact_paths=eff
        )

    def count(self, kind: str) -> int:
        """Events of `kind` emitted by this process so far."""
        return self._counts.get(kind, 0)


class _SessionEventAdapter:
    """Session-tagged view over a root `EventLog` (forwarding into the active
    `SessionEventBus` when bound without duplicate JSONL sink writes)."""

    def __init__(
        self,
        log: EventLog,
        *,
        session_id: str = "",
        bus: SessionEventBus | None = None,
    ) -> None:
        object.__setattr__(self, "_log", log)
        object.__setattr__(self, "_session_id", str(session_id or ""))
        object.__setattr__(self, "_bus", bus)

    def emit(
        self,
        kind: str,
        _full: bool = False,
        session_id: str = "",
        seq: int = 0,
        **fields,
    ) -> None:
        eff_sid = str(session_id or self._session_id)
        eff_seq = int(seq or 0)
        bus = self._bus
        if bus is not None and getattr(bus, "closed", False):
            bus = None
        sess = session_ctx.current_session()
        if sess is not None:
            cur_bus = getattr(sess, "event_bus", None)
            if cur_bus is not None and getattr(cur_bus, "closed", False):
                cur_bus = None
            # WP-9704: an adapter cached on a shared Agent across turns must
            # follow the current run's bus once the previous bus closed; it can
            # never write the previous run's session_id/run_id into a later
            # run's finish event.
            if bus is not None and cur_bus is not None and cur_bus is not bus:
                bus = cur_bus
            elif (bus is None and cur_bus is not None
                  and (not self._session_id
                       or self._session_id == sess.session_id)):
                bus = cur_bus
        if bus is not None and not eff_seq:
            if not session_id or session_id == getattr(bus, "session_id", ""):
                try:
                    env = bus.emit(kind, _full=_full, **fields)
                    eff_seq = env.seq
                    if getattr(bus, "_sink", None) is self._log:
                        return
                except Exception:
                    pass
        self._log._emit_direct(
            kind, _full=_full, session_id=eff_sid, seq=eff_seq, **fields
        )

    def count(self, kind: str) -> int:
        return self._log.count(kind)

    def __getattr__(self, name: str):
        return getattr(self._log, name)

    def __setattr__(self, name: str, value) -> None:
        setattr(self._log, name, value)


_NULL = EventLog(".", enabled=False)
_registry: dict[str, EventLog] = {}
_registry_lock = threading.Lock()
# WP-9902: process-wide lifecycle dedup across EventLog instances that target
# the same project events file (a custom sink and the registry log share the
# same `<stamp>-<pid>.jsonl` path).
_lifecycle_dedup: dict[tuple, float] = {}
_lifecycle_dedup_lock = threading.Lock()
# WP-8102: bounded global registry + retry budget for the JSONL writer.
_REGISTRY_MAX = 256
_WRITE_RETRIES = 3
_WRITE_RETRY_BASE = 0.05
_WRITE_BACKOFF_MAX = 0.4


def _configure_otel(log: EventLog, cfg: Any) -> None:
    """Attach one opt-in exporter to a root event log."""
    if not bool(getattr(cfg, "otel_enabled", False)):
        return
    with log._otel_lock:
        if log._otel_exporter is not None:
            return
        try:
            from .otel import OtelConfig, OtelExporter
            exporter = OtelExporter(OtelConfig(
                enabled=True,
                endpoint=str(getattr(cfg, "otel_endpoint", "") or ""),
                headers_env=str(getattr(cfg, "otel_headers_env", "") or ""),
                include_prompts=bool(
                    getattr(cfg, "otel_include_prompts", False)),
            ))
        except (TypeError, ValueError):
            # A broken optional telemetry configuration must not fail a task.
            return

        def forward(kind: str, fields: dict) -> None:
            payload = dict(fields or {})
            session_id = str(payload.pop("session_id", "") or "")
            seq = payload.pop("seq", 0)
            try:
                event = EventEnvelope(
                    seq=int(seq or 0), session_id=session_id, t=time.time(),
                    kind=str(kind), payload=payload)
                exporter.enqueue(event)
            except Exception:
                pass

        with log._lock:
            log.listeners.append(forward)
        log._otel_exporter = exporter


def _close_log_exporter(log: EventLog) -> None:
    """Close one log's opt-in OTel exporter (idempotent). The forward
    listener stays attached but `enqueue` on a closed exporter is a no-op."""
    with log._otel_lock:
        exporter = log._otel_exporter
        log._otel_exporter = None
    if exporter is not None:
        try:
            exporter.close()
        except Exception:
            pass


def _close_otel_exporters() -> None:
    with _registry_lock:
        logs = list(_registry.values())
    for log in logs:
        _close_log_exporter(log)


atexit.register(_close_otel_exporters)


def _get_root_log(root, cfg=None) -> EventLog:
    if root is None:
        return _NULL
    if cfg is not None and not getattr(cfg, "log_events", True):
        return _NULL
    key = str(Path(root).resolve())
    evicted: EventLog | None = None
    with _registry_lock:
        log = _registry.get(key)
        if log is None:
            log = EventLog(
                key,
                True,
                bool(getattr(cfg, "redact_secrets", True)),
                int(getattr(cfg, "keep_events", 20) or 0),
            )
            # Bound the process-global registry so a long-lived daemon/GUI
            # that opens many projects never leaks one EventLog per project.
            while len(_registry) >= _REGISTRY_MAX:
                try:
                    evicted = _registry.pop(next(iter(_registry)))
                except (StopIteration, KeyError):
                    pass
            _registry[key] = log
    # WP-9004: an evicted log's OTel exporter (worker thread + socket) must
    # be closed too, not just dropped from the registry. Closed outside the
    # registry lock: exporter.close() may join a worker thread.
    if evicted is not None:
        _close_log_exporter(evicted)
    return log


def close(root) -> None:
    """Release the shared EventLog for `root` (session/project close) so a
    long-running process does not hold every project's log (and its open
    counters) in memory. Idempotent. WP-9004: also closes the log's opt-in
    OTel exporter."""
    if root is None:
        return
    key = str(Path(root).resolve())
    with _registry_lock:
        log = _registry.pop(key, None)
    if log is not None:
        _close_log_exporter(log)


def get(root, cfg=None, *, session_id: str | None = None) -> EventLog | _SessionEventAdapter:
    """The EventLog (or session-tagged adapter) for `root` (disabled when
    `log_events` is off or `root` is None)."""
    log = _get_root_log(root, cfg)
    _configure_otel(log, cfg)
    sess = session_ctx.current_session()
    if session_id is not None:
        eff_sid = str(session_id)
    elif sess is not None:
        eff_sid = sess.session_id
    else:
        eff_sid = ""
    bus = None
    if sess is not None and sess.event_bus is not None:
        if not eff_sid or eff_sid == sess.session_id:
            bus = sess.event_bus
    if not eff_sid and bus is None:
        return log
    return _SessionEventAdapter(log, session_id=eff_sid, bus=bus)


def attach(client, log: EventLog | _SessionEventAdapter) -> None:
    """Route a client's per-call usage records into `log` (no-op for clients
    without an `on_call` hook, such as test doubles)."""
    if client is None or not hasattr(client, "on_call"):
        return
    client.on_call = lambda rec: log.emit("call", **rec)
    if hasattr(client, "on_start"):
        client.on_start = lambda info: log.emit("llm_start", **info)


def emit_prompt_report(log, report) -> None:
    """Emit one bounded `prompt_report` event for a PromptReport.

    The payload carries run/section IDs, counts, hashes and dispositions --
    never section text, source or credentials. Inspection failures must never
    break a run, so every error here is swallowed.
    """
    if log is None or report is None:
        return
    try:
        from . import prompt_inspect
        payload = prompt_inspect.event_payload(report)
    except Exception:
        return
    try:
        log.emit("prompt_report", **payload)
    except Exception:
        pass


class RunTelemetry:
    """Aggregated LLM usage for ONE run (a /new, /auto or task job), kept
    session/context-scoped so concurrent jobs never mix their numbers while
    sub-threads of the same session accumulate safely under a lock.
    `begin_run()` opens one in the active context; every `_account` folds into
    it via `note_call`; `end_run()` returns the summary and closes it."""

    def __init__(self):
        self._lock = threading.Lock()
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.reasoning_tokens = 0
        self.cached_tokens = 0
        self.cache_write_tokens = 0
        self.fresh_input_tokens = 0
        self.seconds = 0.0
        self.model = ""
        self.provider = ""
        self.thinking_level = ""
        self.hosted_calls = 0

    def note(self, rec: dict) -> None:
        with self._lock:
            self.calls += 1
            self.prompt_tokens += int(rec.get("prompt_tokens") or 0)
            self.completion_tokens += int(rec.get("completion_tokens") or 0)
            self.total_tokens += int(rec.get("total_tokens") or 0)
            self.reasoning_tokens += int(rec.get("reasoning_tokens") or 0)
            self.cached_tokens += int(rec.get("cached_tokens") or 0)
            self.cache_write_tokens += int(
                rec.get("cache_write_tokens") or 0)
            self.fresh_input_tokens += int(
                rec.get("fresh_input_tokens") or 0)
            self.seconds += float(rec.get("seconds") or 0.0)
            if rec.get("hosted"):
                self.hosted_calls += 1
            # Child/subagent calls accrue usage into the run but must never
            # rewrite the parent run's own model/provider/thinking identity.
            _is_child = bool(str(rec.get("child_id") or "").strip()) \
                or str(rec.get("site") or "").strip().lower() in (
                    "subagent", "scout")
            if not _is_child:
                if rec.get("model"):
                    self.model = str(rec["model"])
                if rec.get("provider"):
                    self.provider = str(rec["provider"])
                if rec.get("thinking_level"):
                    self.thinking_level = str(rec["thinking_level"])

    def summary(self) -> dict:
        with self._lock:
            tok_s = (self.completion_tokens / self.seconds
                     if self.seconds > 0 else 0.0)
            return {"calls": self.calls,
                    "prompt_tokens": self.prompt_tokens,
                    "completion_tokens": self.completion_tokens,
                    "total_tokens": self.total_tokens,
                    "reasoning_tokens": self.reasoning_tokens,
                    "cached_tokens": self.cached_tokens,
                    "cache_write_tokens": self.cache_write_tokens,
                    "fresh_input_tokens": self.fresh_input_tokens,
                    "elapsed_s": round(self.seconds, 3),
                    "tok_per_sec": round(tok_s, 1),
                    "model": self.model,
                    "provider": self.provider,
                    "thinking_level": self.thinking_level,
                    "hosted_calls": self.hosted_calls}


_CURRENT_RUN: contextvars.ContextVar[RunTelemetry | None] = (
    contextvars.ContextVar("pedacito_current_run", default=None)
)
# WP-9004: nested runs (/btw inside a task, a subagent inside a run) push a
# (ContextVar token, previous session telemetry, session) frame here so
# end_run RESTORES the outer collector instead of clearing it. A tuple (not
# a list) keeps each context's stack independent under copy_context().
_RUN_STACK: contextvars.ContextVar[tuple] = (
    contextvars.ContextVar("pedacito_run_stack", default=())
)


def begin_run() -> RunTelemetry:
    """Open a fresh run collector in the active context/session. A nested
    begin (a /btw side-question or subagent inside a running task) pushes a
    frame; the matching end_run restores the outer collector."""
    run = RunTelemetry()
    token = _CURRENT_RUN.set(run)
    sess = session_ctx.current_session()
    prev: RunTelemetry | None = None
    if sess is not None:
        with sess._lock:
            prev = sess.run_telemetry
            sess.run_telemetry = run
    _RUN_STACK.set(_RUN_STACK.get() + ((token, prev, sess),))
    return run


def current_run() -> RunTelemetry | None:
    sess = session_ctx.current_session()
    if sess is not None:
        with sess._lock:
            if sess.run_telemetry is not None:
                return sess.run_telemetry
    return _CURRENT_RUN.get()


def end_run() -> dict:
    """Close this context/session's collector and return its aggregated summary
    ({} when no run was open). With a begin_run frame on the stack the outer
    run is restored (nested /btw and subagents); without one the legacy
    clear-everything behaviour is preserved."""
    sess = session_ctx.current_session()
    stack = _RUN_STACK.get()
    if stack:
        token, prev, _begun_sess = stack[-1]
        _RUN_STACK.set(stack[:-1])
        run = _CURRENT_RUN.get()
        try:
            _CURRENT_RUN.reset(token)
        except ValueError:
            # Token minted in a different Context (copy_context boundary):
            # fall back to clearing, never crash a finished run.
            _CURRENT_RUN.set(None)
        if sess is not None:
            with sess._lock:
                # Restore only when the session still carries THIS run --
                # a newer run opened out of band must not be clobbered.
                if sess.run_telemetry is run:
                    sess.run_telemetry = prev
        return run.summary() if run is not None else {}
    run: RunTelemetry | None = None
    if sess is not None:
        with sess._lock:
            run = sess.run_telemetry
            sess.run_telemetry = None
    cv_run = _CURRENT_RUN.get()
    _CURRENT_RUN.set(None)
    if run is None:
        run = cv_run
    return run.summary() if run is not None else {}


def note_call(rec: dict) -> None:
    """Fold one finished LLM call into the active run, if any. Never raises."""
    run = current_run()
    if run is not None:
        try:
            run.note(rec)
        except Exception:
            pass


def emit_test_category(log, *, round_: int, category: str, node_id: str,
                       baseline: str, rerun: str, reason: str,
                       quarantined: bool = False) -> None:
    """One `test_category` event: why a red test run was or was not sent to
    repair (WP-4105D). `category` is a test_classify kind or `quarantined`;
    the field is not called `kind`, which is the event's own name."""
    log.emit(TEST_CATEGORY_KIND, round=int(round_), category=str(category),
             node_id=str(node_id or "")[:300], baseline=str(baseline),
             rerun=str(rerun), reason=str(reason or "")[:300],
             quarantined=bool(quarantined))


def note_budget(root, cfg, rec: dict) -> None:
    """Emit one redacted ``run_budget`` event through the project event log.

    ``rec`` carries bounded metadata only -- deadline/remaining, max/reserved/
    spent USD, strict and ok -- never raw prompts, source, tool output or
    credentials. New fields are additive to the existing (session_id, seq)
    event envelope. Never raises.
    """
    try:
        get(root, cfg).emit("run_budget", **rec)
    except Exception:
        pass


def run_line(summary: dict) -> str:
    """The one-line aggregate of a finished run (`new`, `auto`, a task).
    Shared verbatim by the CLI stderr and the TUI transcript so both tell
    the same tokens/speed story. Empty string when the run made no calls."""
    if not summary or not int(summary.get("calls") or 0):
        return ""
    pt = int(summary.get("prompt_tokens") or 0)
    ct = int(summary.get("completion_tokens") or 0)
    bits = [f"{int(summary['calls'])} calls", f"{pt:,} in / {ct:,} out"]
    # WP-8106: always report hosted_calls (0 for a local-only run) so a run
    # summary makes the local/hosted split explicit.
    bits.append(f"hosted_calls={int(summary.get('hosted_calls') or 0)}")
    total = int(summary.get("total_tokens") or 0)
    reasoning = int(summary.get("reasoning_tokens") or 0)
    if total or reasoning:
        extra = f"{total:,} total" if total else ""
        if reasoning:
            extra += (", " if extra else "") + f"{reasoning:,} reasoning"
        bits.append(extra)
    bits.append(f"{float(summary.get('elapsed_s') or 0):.1f}s")
    tok_s = float(summary.get("tok_per_sec") or 0)
    if tok_s > 0:
        bits.append(f"{tok_s:.1f} tok/s")
    model = str(summary.get("model") or "")
    provider = str(summary.get("provider") or "")
    if model:
        bits.append(f"{provider}/{model}" if provider else model)
    elif provider:
        bits.append(provider)
    return "[run: " + ", ".join(bits) + "]"


def _is_current_day(path: Path, today: str) -> bool:
    """True when an event file belongs to today's session/audit trail.

    Event files are named ``YYYYMMDD-HHMMSS-<pid>.jsonl``. Names are the
    primary signal (a file written just before midnight keeps its date
    stamp); mtime covers a file whose clock stamp differs from local time.
    """
    if path.name.startswith(today):
        return True
    # A dated name is authoritative: an old audit file copied/restored today
    # must not become immortal just because its mtime moved.
    if len(path.name) >= 9 and path.name[:8].isdigit() \
            and path.name[8] == "-":
        return False
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).strftime(
            "%Y%m%d") == today
    except OSError:
        return True


def active_path(root) -> Path | None:
    """The event file currently owned by this process for `root`, if opened.

    Used by `workspace.prune` so a maintenance pass never deletes the live
    event stream (including one started before midnight and named with an
    older date)."""
    if root is None:
        return None
    key = str(Path(root).resolve())
    with _registry_lock:
        log = _registry.get(key)
    path = getattr(log, "path", None) if log is not None else None
    return Path(path) if path is not None else None


def prune(root, keep: int | None, current: Path | None = None,
          *, dry_run: bool = False) -> int:
    """Delete all but the newest `keep` event files; returns how many.

    A zero/omitted retention count keeps every event file. The current file
    and every file from today are exempt: a long session can open a new
    EventLog (a resumed/parallel job) and must never rotate away its own
    still-growing audit trail. ``dry_run`` reports what would be removed
    without unlinking anything.
    """
    from . import instance_paths
    d = instance_paths.project_state_dir(Path(root)) / EVENT_DIR
    if keep is None:
        return 0
    try:
        keep_n = int(keep)
    except (TypeError, ValueError):
        return 0
    if keep_n <= 0 or not d.is_dir():
        return 0
    today = datetime.now().strftime("%Y%m%d")
    try:
        current_resolved = Path(current).resolve() if current is not None else None
    except OSError:
        current_resolved = None
    protected_count = 1 if current is not None else 0
    files = []
    for p in d.glob("*.jsonl"):
        same_current = p == current
        if not same_current and current_resolved is not None:
            try:
                same_current = p.resolve() == current_resolved
            except OSError:
                same_current = False
        if same_current:
            continue
        if _is_current_day(p, today):
            protected_count += 1
            continue
        files.append(p)
    files.sort(key=lambda p: p.name, reverse=True)
    removed = 0
    for p in files[max(0, keep_n - protected_count):]:
        if dry_run:
            removed += 1
            continue
        try:
            p.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def load(root, limit_files: int = 5, max_events: int = 20000) -> list[dict]:
    """Events from the newest `limit_files` files, oldest first (for eval
    reports and `config --cost`), bounded to `max_events` records."""
    from . import instance_paths
    d = instance_paths.project_state_dir(Path(root)) / EVENT_DIR
    if not d.is_dir():
        return []
    out: list[dict] = []
    cap = max(1, int(max_events or 20000))
    for p in sorted(d.glob("*.jsonl"), key=lambda p: p.name)[-limit_files:]:
        try:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
                    if len(out) >= cap:
                        return out
        except OSError:
            continue
    return out


def cache_hit_ratio(stats: dict) -> float:
    """Fraction of prompt tokens the server served from its cache."""
    pt = int(stats.get("prompt_tokens") or 0)
    return (int(stats.get("cached_tokens") or 0) / pt) if pt else 0.0
