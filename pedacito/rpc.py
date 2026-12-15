"""Interactive bidirectional JSONL-RPC over stdio - the machine-client transport.

This is the same socket protocol the GUI and IDE extensions speak, but riding
on the CLI process's stdin/stdout so *any* client (editor, IDE, Web UI, another
agent) can drive one warm ``pedacito`` session over a process boundary:
newline-delimited JSON requests in, newline-delimited JSON events out, all
human-facing diagnostics on stderr so stdout stays 100% parseable.

The win over ``pedacito ask`` is what survives between requests: the project
index (symbols, call graph, embeddings), the session's token/cost ledger and
the conversation history all stay in memory, so a client can hold one process
open and issue many ``ask``/``explain`` calls with no per-request warm-up.

Wire protocol (stdin, one JSON object per line)::

    {"id": 1, "method": "ask", "params": {"task": "...", "apply": true,
                                          "refine": true}}
    {"id": 2, "method": "steer", "params": {"text": "..."}}
    {"id": 3, "method": "permission_reply",
     "params": {"request_id": "a1b2c3d4", "decision": "allow_run"}}
    {"id": 4, "method": "cancel"}
    {"id": 5, "method": "status"}

Every stdout line is a JSON event. Events streamed while a task runs carry
``"req_id"`` (the string form of the request id) and ``"id"`` (the caller's
original id, unchanged) of the request that produced them, so both legacy
``req_id`` streamers and JSON-RPC 2.0 clients can pair updates with a request.
Every request gets exactly one terminal ``{"kind": "rpc_response", "id": ...}``
frame carrying that same original id. ``ask`` additionally streams the
engine's live events and ends with a compact ``{"kind": "result"}`` summary
frame (reply, applied files, steps, cost, and any `blockers:` gate findings
the run ended on) before its ``rpc_response``. ``--events off`` (or
``params.events = false``) keeps only the terminal frames.

Methods:

* ``ask`` / ``explain`` - run one agent turn with the warm index; ``ask``
  params: ``task`` (required), ``apply`` (default off - the safe default for
  machine clients), ``refine`` (expand the brief into a sectioned spec before
  planning), ``plan`` (true forces planning, false skips it), ``events``
  (default true; false = terminal frames only). ``explain`` accepts the
  question as ``question`` (also ``task``/``symbol``/``message``/``query``).
* ``steer`` - push a mid-run steering message into the active task's queue;
  drained at a step boundary, which never rewrites already-sent history, so
  the provider's prompt cache is preserved.
* ``permission_reply`` - answer a ``permission_request`` event the server
  emitted on stdout (mirrors the GUI's decision broker; ``params.request_id``
  + ``params.decision`` of ``allow_once|allow_run|always_allow|deny``).
* ``cancel`` - abort the active task; the process stays warm.
* ``consolidate`` (alias ``compact``) - compact the session history into a
  structured handoff checkpoint and reset the resume buffer to it; the next
  ``ask`` starts from the handoff alone. Refused while a task is running.
* ``switch_profile`` - change the model profile for subsequent requests,
  keeping the index.
* ``status`` - active profile, scout profile, session ledger, index health.

The server runs each task on a worker thread while the main thread keeps
reading stdin - that is what makes ``steer``/``permission_reply``/``cancel``
able to reach a busy task, exactly like the GUI's socket client.
"""
from __future__ import annotations

import json
import queue
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional, TextIO

from . import llm, security, session_ctx

# Default cap on a single stdin line - one JSON object per line; a longer
# line is refused rather than trusted to fit memory.
MAX_LINE = 10_000_000

# WP-4006 / D11-D12: the Pedacito session protocol version and the features a
# client may rely on across `rpc`, `acp` and the daemon.
PROTOCOL_VERSION = "0.5.2"
CAPABILITIES = {
    "sessions": True,
    "event_seq_replay": True,
    "permission_session_keyed": True,
    "policy_engine": True,
    # Additive 0.5.2 capability: `pedacito.sdk` ships a versioned conformance
    # suite (tests/fixtures/rpc_conformance_v052.json) that exercises every
    # method and frame below. Older 0.4.0 clients keep working unchanged
    # because only this capability key was added; no envelope or method changed.
    "sdk_conformance": True,
}

# How long a worker waits for a permission decision before the request is
# denied as if nobody answered (same policy as the GUI's broker).
PERMISSION_TIMEOUT = 120.0

# stdin closed while a task runs: how long its worker gets to finish and
# flush its frames, and how long after a forced cancel before the process
# stops waiting on it regardless.
EOF_JOIN_GRACE = 120.0
EOF_CANCEL_GRACE = 10.0

_TASK_METHODS = ("ask", "explain")

# The decision vocabulary, identical to the GUI's modal except `always_allow`
# accepted as an alias of `allow_always` (both spellings feel natural to
# clients that read our `permission_request` events).
_DECISIONS = ("allow_once", "allow_run", "allow_session",
              "allow_always", "always_allow", "deny")


def _external_read_covered(allowed, key: str) -> bool:
    """True when `key` (a resolved external directory path) is already covered
    by a session grant for `CAT_EXTERNAL_READ`: it equals a granted directory
    root or sits inside one. An overly broad granted root only ever matches
    exactly, never as a prefix, and symlinks are resolved before comparing."""
    if not key:
        return False
    for cat, k in allowed:
        if cat != security.CAT_EXTERNAL_READ:
            continue
        if security._external_read_grant_matches(key, k):
            return True
    return False


def _external_write_covered(allowed, key: str) -> bool:
    """True when `key` (a resolved external write target or folder) is covered
    by a session grant for `CAT_EXTERNAL_WRITE`. Overly broad or host-denylisted
    granted roots never prefix-match."""
    if not key:
        return False
    for cat, k in allowed:
        if cat != security.CAT_EXTERNAL_WRITE:
            continue
        if security._external_write_grant_matches(key, k):
            return True
    return False

_METHODS = _TASK_METHODS + ("steer", "permission_reply", "cancel",
                            "consolidate", "switch_profile", "status",
                            "hello")

#: Per-method documentation for `pedacito rpc --describe`. Kept next to the
#: dispatcher so a machine client can discover the wire without scraping help.
_METHOD_DOCS: dict[str, dict] = {
    "ask": {
        "params": {"task": "string (required; aliases: message, query)",
                   "apply": "bool (default false)",
                   "refine": "bool",
                   "plan": "bool (null = engine decides)",
                   "events": "bool (default true; false = terminal frames only)"},
        "result": "reply, applied, changed, edits, clauses, blockers, steps, "
                  "tests_ok, cost, session",
    },
    "explain": {
        "params": {"question": "string (required; aliases: task, symbol, "
                               "message, query)"},
        "result": "reply",
    },
    "steer": {"params": {"text": "string (required)"},
              "result": "queued"},
    "permission_reply": {
        "params": {"request_id": "string from a permission_request event",
                   "decision": "one of " + ", ".join(_DECISIONS)},
        "result": "request_id, decision",
    },
    "cancel": {"params": {}, "result": "cancelled, active"},
    "consolidate": {"params": {}, "result": "session handoff summary "
                                               "(alias: compact)"},
    "switch_profile": {
        "params": {"profile": "string (required)", "kind": "main|scout"},
        "result": "profile, kind",
    },
    "status": {"params": {}, "result": "profile, model, tier, scout, steps, "
                                       "writes, index, session, cache_hit, "
                                       "context_utilization_pct, busy, "
                                       "protocol_version, capabilities"},
    "hello": {"params": {}, "result": "protocol_version, capabilities"},
}


def describe() -> dict:
    """The machine-readable protocol description printed by `--describe`."""
    return {
        "protocol": "pedacito-jsonl-rpc",
        "protocol_version": PROTOCOL_VERSION,
        "capabilities": dict(CAPABILITIES),
        "transport": {
            "request": "stdin, one JSON object per line",
            "event": "stdout, one JSON object per line; diagnostics on stderr",
            "eof": "stdin EOF flushes the active task's terminal frame, then "
                   "the process exits 0",
        },
        "envelope": {
            "request": {"id": "int|string (optional)",
                        "method": "string",
                        "params": "object (optional)"},
            "event": {"kind": "string", "req_id": "string",
                      "id": "original request id (int|string)",
                      "t": "seconds since the session started"},
            "response": {"kind": "rpc_response", "id": "int|string",
                         "method": "string", "ok": "bool",
                         "result": "object (when ok)", "error": "string"},
            "result": {"kind": "result", "id": "int|string",
                       "req_id": "string", "reply": "string|null",
                       "applied": "bool", "changed": "string[]",
                       "blockers": "string[]", "cost": "object"},
            "permission_request": {
                "kind": "permission_request", "request_id": "string",
                "req_id": "string", "turn_id": "int|null",
                "category": "string", "key": "string",
                "decision_vocabulary": list(_DECISIONS),
                "timeout_seconds": "float"},
        },
        "events": {"flag": "--events on|off (default on)",
                   "per_request": "params.events = false disables the "
                                  "incremental engine events for that request"},
        "methods": _METHOD_DOCS,
    }


def _flag(value: Any, *, default: bool = True) -> bool:
    """A per-request boolean that also accepts the JSON-ish spellings a
    shell/CLI client may send ("off", "false", 0, ...)."""
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "off", "no")
    return bool(value)


def _bounded_readline(stream) -> str:
    """Read one line with a hard size bound (``readline(MAX_LINE + 1)``), so an
    oversized frame is refused before it is buffered whole. Queue-backed test
    inputs (no ``size`` argument) fall back to an unbounded ``readline()``."""
    try:
        return stream.readline(MAX_LINE + 1)
    except TypeError:
        return stream.readline()


def _turn_id(value: Any) -> Optional[int]:
    """The numeric turn id a client's request maps to, when it carries one.

    The GUI keys permission popups and live rows by an integer turn id; RPC
    clients either send plain int ids or prefixed ones (``"r11"``, ``"req11"``)
    - both spellings resolve here so a permission event can name its turn.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip()
    for prefix in ("req", "turn", "r"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


class RpcOut:
    """Thread-safe JSONL writer for stdout - the one stream every frame obeys.

    Doubles as ``EventLog.tee``'s consumer: the engine writes each event as a
    JSON line, we parse it back, tag it with the active request's ``req_id``
    and forward it, counting terminal ``result`` events so the server knows
    whether the engine already spoke for itself. A line we cannot round-trip
    is dropped to stderr, never written raw onto stdout.
    """

    def __init__(self, real_out: TextIO,
                 tag: Callable[[], Optional[str]] = lambda: None,
                 suppress: tuple = (),
                 id_tag: Optional[Callable[[], Any]] = None):
        self._out = real_out
        self._tag = tag
        # Optional companion to `tag`: it returns the caller's ORIGINAL
        # request id (int or str), which every streamed event frame carries
        # as `"id"` so a JSON-RPC 2.0 transport can pair updates with the
        # request that produced them without re-parsing `req_id`.
        self._id_tag = id_tag
        self._suppress = tuple(suppress)
        self._lock = threading.Lock()
        self._buf_lock = threading.Lock()
        self._buf = ""
        self._closed = False
        # Live event streaming. ``False`` still writes terminal frames
        # (rpc_response/result/reply/permission_request) but drops the
        # engine's incremental events - `pedacito rpc --events off`.
        self.events = True
        self._results = 0  # `kind:"result"` events let through - see _task_worker

    @property
    def results(self) -> int:
        with self._lock:
            return self._results

    @results.setter
    def results(self, value: int) -> None:
        with self._lock:
            self._results = value

    # -- EventLog.tee duck-type ------------------------------------------ #
    def write(self, s: str) -> Optional[int]:
        if self._closed:
            return 0
        n = len(s)
        # Buffer assembly is under its own lock so two producers cannot
        # interleave byte fragments into a malformed JSON line; complete
        # lines are emitted through the ordinary per-frame lock.
        with self._buf_lock:
            self._buf += s
            lines: list[str] = []
            while True:
                nl = self._buf.find("\n")
                if nl < 0:
                    break
                line, self._buf = self._buf[:nl], self._buf[nl + 1:]
                lines.append(line)
        for line in lines:
            self._emit_line(line)
        return n

    def flush(self) -> None:
        pass  # frames go out whole; the buffer holds at most one partial line

    def close(self) -> None:
        self._closed = True

    @property
    def closed(self) -> bool:
        return self._closed

    def _emit_line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except ValueError:
            self._to_stderr(line)
            return
        if not isinstance(event, dict):
            self._to_stderr(line)
            return
        if event.get("kind") in self._suppress:
            return
        if not self.events:
            return
        req = self._tag()
        if req is not None:
            event["req_id"] = req
            original = self._id_tag() if self._id_tag is not None else None
            if original is not None:
                event["id"] = original
        if event.get("kind") == "result":
            with self._lock:
                self._results += 1
        self.emit(event)

    def emit(self, obj: dict) -> None:
        """Serialize + write one frame under the lock (atomic JSONL line)."""
        try:
            line = json.dumps(obj, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return
        with self._lock:
            if self._closed:
                return
            try:
                self._out.write(line + "\n")
                self._out.flush()
            except (ValueError, OSError):
                self._closed = True

    def _to_stderr(self, line: str) -> None:
        with self._lock:
            try:
                sys.stderr.write(f"[rpc:dropped] {line[:500]}\n")
            except (ValueError, OSError):
                pass


class RpcServer:
    """The stdin loop + the method dispatcher.

    All engine/CLI knowledge arrives as injected callables so the dispatch,
    tagging and permission-broker logic is unit-testable with plain fakes -
    the transport is the product here, not the task execution.
    """

    def __init__(
        self,
        *,
        run: Callable[..., Any],            # (task, apply, refine, plan) -> TaskResult
        explain: Callable[[str], str],      # symbol -> human report
        status: Callable[[], dict],         # -> status payload
        switch: Callable[[str, str], str],  # (ref, kind) -> profile name for the session
        input_stream: Optional[TextIO] = None,
        output: Optional[RpcOut] = None,
        ensure_lock: Optional[Callable[[], Any]] = None,
        save_checkpoint: Optional[Callable[[], None]] = None,
        always_apply: Optional[Callable[[str, str, str], None]] = None,
        consolidate: Optional[Callable[[], dict]] = None,
        permission_timeout: float = PERMISSION_TIMEOUT,
        events: bool = True,
    ):
        self._run = run
        self._explain = explain
        self._status = status
        self._switch = switch
        self._ensure_lock = ensure_lock
        self._save_checkpoint = save_checkpoint
        self._consolidate = consolidate
        self._in = input_stream if input_stream is not None else sys.stdin
        self._perm_timeout = max(1.0, float(permission_timeout))
        self._events = bool(events)
        self.out = output or RpcOut(sys.stdout, lambda: self._tag_for(None),
                                    id_tag=lambda: self._id_for(None))
        self._mu = threading.Lock()
        self._active: Optional[str] = None      # req_id of the running task
        self._active_raw: Any = None            # caller's original id value
        self._seq = 0
        self._busy = threading.Event()
        self._cancel = threading.Event()
        self._ready = threading.Event()          # serve() has installed its hook
        self._client = None                     # LLMClient, for mid-stream cancel
        self._worker: Optional[threading.Thread] = None
        self._steer_q: "queue.Queue[str]" = queue.Queue()

        # -- permission broker state (mirrors gui/core.py STATE) ------------
        # one slot per outstanding request; the worker parks on its event, the
        # stdin thread fills it from permission_reply
        self._perm: dict[str, dict] = {}
        self._perm_seq = 0
        self._allowed: set = set()          # (category, key) -> session-allowed
        # WP-9009: run-scoped grants (`allow_run`) live apart from session-scoped
        # ones so a new run clears only the run grants, never `allow_session`.
        self._run_allowed: set = set()       # (category, key) -> run-allowed
        self._local_service_ports: set[int] = set()
        # glue callback: (category, key, setting_key) -> flip live cfg knobs
        self._always_apply = always_apply

    def active_local_service_ports(self) -> tuple[int, ...]:
        with self._mu:
            return tuple(sorted(self._local_service_ports))

    def active_external_write_roots(self) -> tuple[Path, ...]:
        out: dict[str, Path] = {}
        with self._mu:
            allowed = list(self._allowed | self._run_allowed)
        for cat, k in allowed:
            if cat != security.CAT_EXTERNAL_WRITE:
                continue
            text = str(k or "").strip()
            if not text:
                continue
            try:
                p = Path(text)
                if not p.is_absolute():
                    continue
                if security.is_external_always_allow_blocked(p)[0]:
                    continue
                resolved = p.resolve()
                out[resolved.as_posix()] = resolved
            except (OSError, ValueError):
                continue
        return tuple(sorted(out.values(), key=lambda p: p.as_posix()))

    # ------------------------------------------------------------------ #
    # event tagging
    # ------------------------------------------------------------------ #
    def _tag_for(self, explicit: Optional[str]) -> Optional[str]:
        if explicit is not None:
            return explicit
        with self._mu:
            return self._active

    def _id_for(self, explicit: Any = None) -> Any:
        """The original request id (int or str), for ACP/JSON-RPC pairing."""
        if explicit is not None:
            return explicit
        with self._mu:
            return self._active_raw

    def _set_active(self, req_id: Optional[str], *,
                    expected: Optional[str] = None,
                    raw: Any = None) -> None:
        with self._mu:
            if expected is not None and self._active != expected:
                return
            self._active = req_id
            self._active_raw = req_id if raw is None else raw
            if req_id is None:
                self._busy.clear()
            else:
                self._busy.set()

    def bind_input(self, stream: TextIO) -> None:
        """Point the request loop at another stream.

        Transports that own stdin themselves (the ACP bridge) feed requests
        through a queue and let `serve()` do the dispatching, tagging and
        permission brokerage exactly as it does for a raw JSONL client.
        """
        self._in = stream

    def wait_ready(self, timeout: Optional[float] = None) -> bool:
        """Block until `serve()` has installed the permission broker (or the
        timeout expires). Transports that dispatch from their own thread use
        this so a first request cannot race the hook installation."""
        return self._ready.wait(timeout)

    def _frame(self, req_id: Any, method: str, *, result: Any = None,
               error: Any = None) -> dict:
        frame = {"kind": "rpc_response", "id": req_id, "method": method,
                 "ok": error is None}
        if result is not None:
            frame["result"] = result
        if error is not None:
            frame["error"] = str(error)
        if result is None and error is None:
            frame["result"] = {"ok": True}
        return frame

    # ------------------------------------------------------------------ #
    # dispatch (runs on the stdin thread)
    # ------------------------------------------------------------------ #
    def dispatch(self, msg: dict) -> Optional[dict]:
        """Handle one decoded request; return the frame to emit, or None when
        the method streams its own frames from a worker thread."""
        req_id = msg.get("id")
        if req_id is None or req_id == "":
            self._seq += 1
            req_id = f"srv-{uuid.uuid4().hex[:8]}-{self._seq}"
        method = str(msg.get("method") or msg.get("op") or "")
        if method == "compact":       # OpenCode-style alias
            method = "consolidate"
        params = msg.get("params")
        if not isinstance(params, dict):
            params = {}

        if method in _TASK_METHODS:
            if self._busy.is_set():
                return self._frame(req_id, method,
                                   error="busy: one task at a time; steer or "
                                         "cancel the active one first")
            return self._start_task(req_id, method, params)

        if method == "switch_profile":
            if self._busy.is_set():
                return self._frame(req_id, method,
                                   error="busy: cannot switch profiles mid-task")
            ref = str(params.get("profile") or params.get("ref") or "")
            kind = str(params.get("kind") or "main")
            if kind not in ("main", "scout"):
                return self._frame(req_id, method,
                                   error="kind must be 'main' or 'scout'")
            if not ref:
                return self._frame(req_id, method, error="missing params.profile")
            try:
                name = self._switch(ref, kind)
            except SystemExit:
                return self._frame(req_id, method,
                                   error=f"unknown {kind} profile {ref!r}")
            except (ValueError, KeyError, OSError) as exc:
                return self._frame(req_id, method, error=str(exc))
            return self._frame(req_id, method,
                               result={"profile": name, "kind": kind})

        if method == "status":
            try:
                payload = dict(self._status())
            except (ValueError, KeyError, OSError) as exc:
                return self._frame(req_id, method, error=str(exc))
            payload["busy"] = self._busy.is_set()
            payload["protocol_version"] = PROTOCOL_VERSION
            payload["capabilities"] = dict(CAPABILITIES)
            return self._frame(req_id, method, result=payload)

        if method == "hello":
            return self._frame(req_id, method, result={
                "protocol_version": PROTOCOL_VERSION,
                "capabilities": dict(CAPABILITIES),
            })

        if method == "consolidate":
            if self._busy.is_set():
                return self._frame(req_id, method,
                                   error="busy: cannot consolidate mid-task")
            if self._consolidate is None:
                return self._frame(req_id, method,
                                   error="consolidate is not wired in this "
                                         "session")
            try:
                payload = dict(self._consolidate())
            except (ValueError, KeyError, OSError) as exc:
                return self._frame(req_id, method, error=str(exc))
            return self._frame(req_id, method, result=payload)

        if method == "permission_reply":
            rid = str(params.get("request_id") or params.get("id") or "")
            decision = str(params.get("decision") or "")
            if decision not in _DECISIONS:
                # Validate before looking up the slot: an invalid decision
                # must never consume a pending request.
                return self._frame(req_id, method,
                                   error=f"decision must be one of {list(_DECISIONS)}")
            with self._mu:
                slot = self._perm.get(rid)
                if slot is None:
                    return self._frame(
                        req_id, method,
                        error=f"no pending permission request {rid!r}")
                if slot["decision"]:
                    return self._frame(
                        req_id, method,
                        error=f"permission request {rid!r} was already answered")
                slot["decision"] = decision
                slot["event"].set()
            return self._frame(req_id, method,
                               result={"request_id": rid, "decision": decision})

        if method == "steer":
            if not self._busy.is_set():
                return self._frame(req_id, method,
                                   error="no active task to steer")
            text = str(params.get("text") or "")
            if not text.strip():
                return self._frame(req_id, method, error="missing params.text")
            with self._mu:
                q = self._steer_q
            q.put(text)
            return self._frame(req_id, method, result={"queued": True})

        if method == "cancel":
            active = self._tag_for(None)
            self._cancel.set()
            # nudge a mid-stream LLM call so it raises CancelledError now
            # rather than at the next step boundary
            with self._mu:
                client = self._client
            if client is not None:
                try:
                    client.cancel()
                except Exception:
                    pass
            with self._mu:
                for slot in self._perm.values():
                    if not slot["decision"]:
                        slot["decision"] = "deny"
                        slot["event"].set()
            return self._frame(req_id, method,
                               result={"cancelled": True,
                                       "active": active is not None})

        return self._frame(req_id, method,
                           error=f"unknown method {method!r}; expected one of "
                                 f"{list(_METHODS)}")

    # ------------------------------------------------------------------ #
    # task worker
    # ------------------------------------------------------------------ #
    def _start_task(self, req_id: Any, method: str, params: dict) -> Optional[dict]:
        """Launch the worker thread; it emits all frames for this request.
        Returns a frame only when the request is refused before launching."""
        task = params.get("task") or params.get("message") or params.get("query")
        if method == "explain":
            task = params.get("symbol") or task or params.get("question")
        if not str(task or "").strip():
            return self._frame(req_id, method, error="missing params.task")
        apply_ = bool(params.get("apply", False))
        refine = params.get("refine")
        plan = params.get("plan")
        if apply_ and self._ensure_lock is not None:
            try:
                self._ensure_lock()
            except SystemExit as exc:
                return self._frame(req_id, method, error=str(exc))
        self._cancel.clear()
        with self._mu:
            self._steer_q = queue.Queue()
            # WP-9009: a new run clears only the run-scoped `allow_run` grants;
            # `allow_session`/`allow_always` grants survive across turns.
            self._run_allowed = set()
        # Per-request `events` lets a client ask for a quiet turn (only the
        # terminal frames); the server-wide `--events off` is the floor.
        if hasattr(self.out, "events"):
            self.out.events = (self._events
                               and _flag(params.get("events"), default=True))
        self._set_active(str(req_id), raw=req_id)
        # WP-9009 (ARCH-21): spawn the worker through the session-context
        # propagator so the bound `SessionContext` (ACP/daemon/GUI) follows the
        # task into its thread; `threading.Thread` alone dropped the contextvars
        # and left `set_mode`/policy/taint scoping a no-op.
        worker = session_ctx.spawn_thread_with_context(
            self._task_worker,
            args=(req_id, method, str(task), apply_, refine, plan),
            name="pedacito-rpc")
        self._worker = worker
        return None

    def _task_worker(self, req_id: Any, method: str, task: str,
                     apply_: bool, refine: Any, plan: Any) -> None:
        terminal_frames: list[dict] = []
        try:
            if method == "explain":
                reply = self._explain(task)
                terminal_frames.append({"kind": "reply", "id": req_id,
                                        "req_id": str(req_id),
                                        "reply": reply})
                terminal_frames.append(
                    self._frame(req_id, method, result={"reply": reply}))
                return
            before = self.out.results
            res = self._run(task, apply=apply_, refine=refine, plan=plan)
            cancelled = self._cancel.is_set()
            payload = self._summary(res)
            if not cancelled and payload["applied"] and self._save_checkpoint:
                self._save_checkpoint(task)
            # the engine's own `result` event already streamed through the
            # tee (tagged, full detail) unless the run ended before it spoke
            # (planned path, early error, cancel) - only duplicate then
            if self.out.results == before:
                frame = {"kind": "result", "id": req_id, "req_id": str(req_id),
                         **payload}
                if cancelled:
                    frame["cancelled"] = True
                terminal_frames.append(frame)
            if cancelled:
                terminal_frames.append(
                    self._frame(req_id, method, error="cancelled",
                                result=payload))
                return
            terminal_frames.append(self._frame(req_id, method, result=payload))
        except (llm.LLMError, llm.CancelledError, llm.BudgetExceeded) as exc:
            terminal_frames.append(self._frame(req_id, method, error=str(exc)))
        except OSError as exc:
            terminal_frames.append(self._frame(req_id, method, error=str(exc)))
        except Exception as exc:  # a crashed worker must not kill the session
            terminal_frames.append(
                self._frame(req_id, method, error=f"internal error: {exc!r}"))
        finally:
            self._set_active(None, expected=str(req_id))
            with self._mu:
                for slot in self._perm.values():
                    if not slot["decision"]:
                        slot["decision"] = "deny"
                        slot["event"].set()
            for frame in terminal_frames:
                self.out.emit(frame)

    @staticmethod
    def _summary(res: Any) -> dict:
        stats = getattr(res, "stats", None) or {}
        applied = bool(getattr(res, "applied", False))
        results = getattr(res, "results", None) or []
        # `edits.Result` spells the fields `file`/`ok`; test doubles and
        # other result shapes use `path`/`applied`. Accept both so a real
        # apply reports its changed files instead of an empty list.
        changed = sorted({
            str(getattr(r, "file", "") or getattr(r, "path", ""))
            for r in results
            if getattr(r, "ok", getattr(r, "applied", False))
            and (getattr(r, "file", "") or getattr(r, "path", ""))
        }) if applied else []
        # Gate findings the run ended on: the edits landed, so `applied` is
        # honestly true, but "applied" alone let one RPC `ask` answer a
        # feature whose module graph could not link. A caller that only reads
        # `applied` cannot tell delivered from broken; these lines can.
        blocks = []
        for f in (getattr(res, "findings", None) or []):
            if getattr(f, "severity", "error") != "error":
                continue
            kind = str(getattr(f, "kind", "finding") or "finding")
            text = str(getattr(f, "message", f) or "").strip()
            where = str(getattr(f, "file", "") or "")
            blocks.append(f"{kind}: {where}: {text}"[:400] if where
                          else f"{kind}: {text}"[:400])
        # R8 provenance (BUG-215): the clause map, its legend, and the edit
        # clauses no patch evidenced used to reach only the review page and
        # the JSONL result frame. Carry them in the RPC summary too, so a
        # machine client can show which requirement each edit serves and
        # which requirements went unaccepted -- not just bare changed files.
        from . import fileio
        clauses = getattr(res, "clauses", None) or {}
        edits = []
        for r in results:
            f = str(getattr(r, "file", "") or getattr(r, "path", ""))
            if not f:
                continue
            edits.append({
                "file": f,
                "ok": bool(getattr(r, "ok", getattr(r, "applied", False))),
                "clauses": list(clauses.get(fileio.normalise_rel(f), ())),
            })
        return {
            "reply": getattr(res, "reply", None),
            "applied": applied,
            "changed": changed,
            "edits": edits,
            "clause_texts": getattr(res, "clause_texts", None) or {},
            "unaccepted": list(getattr(res, "unaccepted", None) or []),
            "blockers": sorted(set(blocks))[:20],
            "ok": bool(getattr(res, "ok", True)),
            "steps": getattr(res, "steps", None),
            "tests_ok": getattr(res, "tests_ok", None),
            "cost": {k: stats.get(k) for k in
                     ("calls", "prompt_tokens", "completion_tokens",
                      "cached_tokens", "cost", "seconds") if k in stats},
            "session": stats.get("session"),
        }

    # ------------------------------------------------------------------ #
    # permission broker (called from the worker thread via the tee)
    # ------------------------------------------------------------------ #
    def _record_local_service_ports(self, ports) -> None:
        with self._mu:
            for port in (ports or ()):
                if (isinstance(port, int) and not isinstance(port, bool)
                        and 1 <= port <= 65535):
                    self._local_service_ports.add(port)

    @staticmethod
    def _taint_quarantined(capability: str, detail: str = "") -> bool:
        try:
            from . import taint
            quarantined, _ = taint.quarantine_gate(capability, detail or "")
            return bool(quarantined)
        except Exception:
            return False

    @staticmethod
    def _is_external_write_blocked(key: str, target_path: str = "",
                                   flagged: bool = False) -> bool:
        if flagged:
            return True
        for cand in (key, target_path):
            text = str(cand or "").strip()
            if not text:
                continue
            try:
                if security.is_external_always_allow_blocked(Path(text))[0]:
                    return True
            except (OSError, ValueError):
                return True
        return False

    def _permission_request(self, info: dict) -> tuple[bool, str]:
        """The `security.install_permission_hook` broker: publish one
        ``permission_request`` event, park, and answer the gated call.

        Mirrors `gui/core.py`'s `STATE.request_permission` check order: the
        run/session allow cache first, then the live ask. The worker thread
        parks; the stdin thread stays free to deliver ``permission_reply`` or
        ``cancel``. Timeout / cancel / closed stream all deny in the safe
        direction - "no answer is no".
        """
        category = str(info.get("category") or "")
        key = str(info.get("key") or info.get("detail") or "")
        setting_key = str(info.get("setting_key") or "")
        project_root = str(info.get("project_root") or "")
        diff_preview = str(info.get("diff_preview") or "")[:4000]
        target_path = str(info.get("target_path") or "")
        always_allow_blocked = bool(info.get("always_allow_blocked"))
        always_allow_block_reason = str(
            info.get("always_allow_block_reason") or "")
        service_cli = str(info.get("service_cli") or "")
        _raw_ports = info.get("service_ports")
        if isinstance(_raw_ports, int):
            _raw_ports = (_raw_ports,)
        service_ports = tuple(
            int(p) for p in (_raw_ports or ())
            if isinstance(p, int) and not isinstance(p, bool)
            and 1 <= int(p) <= 65535
        )
        with self._mu:
            granted = self._allowed | self._run_allowed
            if category == security.CAT_EXTERNAL_WRITE:
                check_target = target_path or key
                if not self._taint_quarantined("external_write", check_target):
                    if (not always_allow_blocked
                            and ((category, key) in granted
                                 or _external_write_covered(
                                     granted, check_target))):
                        return True, ""
            elif category == security.CAT_LOCAL_SERVICE:
                if (category, key) in granted:
                    if not self._taint_quarantined("local_service", key):
                        self._record_local_service_ports(service_ports)
                        return True, ""
            else:
                if (category, key) in granted:
                    # A cached mutating grant (shell/test/mcp/web/install/…) is
                    # refused while the turn is taint-quarantined: a prior allow
                    # must never silently auto-approve a later quarantined
                    # action through the session allow cache (SEC-03 / WP-9001a).
                    capability = security._CATEGORY_CAPABILITY.get(category)
                    if capability is None or not self._taint_quarantined(
                            capability, key):
                        return True, ""
                if category == security.CAT_EXTERNAL_READ and _external_read_covered(
                        granted, key):
                    return True, ""
            self._perm_seq += 1
            rid = f"perm-{self._perm_seq}"
            ev = threading.Event()
            self._perm[rid] = {"event": ev, "decision": "", "info": info}
        req_id = self._tag_for(None)
        self.out.emit({
            "kind": "permission_request",
            "id": self._id_for(None),
            "req_id": req_id, "request_id": rid,
            "turn_id": _turn_id(req_id), "category": category, "key": key,
            "action_summary": str(info.get("action_summary") or ""),
            "detail": str(info.get("detail") or ""),
            "risk_level": str(info.get("risk_level") or "medium"),
            "reason": str(info.get("reason") or ""),
            "setting_key": setting_key,
            "diff_preview": diff_preview,
            "target_path": target_path,
            "always_allow_blocked": always_allow_blocked,
            "always_allow_block_reason": always_allow_block_reason,
            "service_ports": list(service_ports),
            "service_cli": service_cli,
            "decision_vocabulary": list(_DECISIONS),
            "timeout_seconds": self._perm_timeout,
        })
        deadline = time.monotonic() + self._perm_timeout
        # 0.5s beats keep the wait interruptible by cancel, same rhythm as
        # the GUI's broker.
        while not ev.wait(0.5):
            if time.monotonic() > deadline or self._cancel.is_set():
                break
        with self._mu:
            slot = self._perm.pop(rid, None)
        decision = (slot or {}).get("decision") or ""
        if decision == "allow_once":
            if category == security.CAT_LOCAL_SERVICE:
                self._record_local_service_ports(service_ports)
            return True, ""
        if decision in ("allow_run", "allow_session",
                        "allow_always", "always_allow"):
            # `allow_run` grants are run-scoped and cleared between runs;
            # `allow_session`/`allow_always` persist for the session.
            run_scope = decision == "allow_run"
            if category == security.CAT_EXTERNAL_WRITE:
                blocked = self._is_external_write_blocked(
                    key, target_path, always_allow_blocked)
                if not blocked:
                    with self._mu:
                        (self._run_allowed if run_scope
                         else self._allowed).add((category, key))
                    if decision in ("allow_always", "always_allow"):
                        try:
                            security.save_trusted_external_write_root(
                                project_root, Path(key))
                        except (OSError, ValueError):
                            pass
                return True, ""
            if category == security.CAT_LOCAL_SERVICE:
                with self._mu:
                    (self._run_allowed if run_scope
                     else self._allowed).add((category, key))
                self._record_local_service_ports(service_ports)
                return True, ""
            with self._mu:
                (self._run_allowed if run_scope
                 else self._allowed).add((category, key))
            if decision not in ("allow_run", "allow_session") \
                    and self._always_apply is not None:
                try:
                    self._always_apply(category, key, setting_key)
                except Exception:
                    pass  # in-memory grant already recorded still stands
            if category == security.CAT_EXTERNAL_READ \
                    and decision not in ("allow_run", "allow_session"):
                # Persist the resolved external directory root as an
                # Always-Allow for this project (overly broad roots are
                # refused by save_trusted_external_root).
                try:
                    security.save_trusted_external_root(project_root, Path(key))
                except (OSError, ValueError):
                    pass
            return True, ""
        return False, security.DENIED_MESSAGE

    def was_allowed(self, category: str, key: str) -> bool:
        """True when this (category, key) is in the session/run allow cache."""
        with self._mu:
            return (category, key) in self._allowed \
                or (category, key) in self._run_allowed

    def set_client(self, client) -> None:
        """The live LLMClient, so `cancel` can interrupt a streamed call (and
        a profile switch can re-point it)."""
        with self._mu:
            self._client = client

    def steer_queue(self) -> "queue.Queue[str]":
        """The queue the active task drains at step boundaries; the wiring
        assigns it to `cfg._steer` when a task starts (`steer` puts into it)."""
        with self._mu:
            return self._steer_q

    # ------------------------------------------------------------------ #
    # main loop
    # ------------------------------------------------------------------ #
    def serve(self) -> int:
        """Read stdin until EOF / a broken pipe. Returns the process exit code."""
        self._ready.clear()
        prev_hook = security.permission_handler()
        my_hook = self._permission_request
        security.install_permission_hook(my_hook)
        security.set_active_grant_providers(
            external_write_roots=self.active_external_write_roots,
            local_service_ports=self.active_local_service_ports,
        )
        self._set_active(None)
        self._ready.set()
        try:
            while True:
                try:
                    line = _bounded_readline(self._in)
                except (EOFError, KeyboardInterrupt, ValueError):
                    break
                if line == "":
                    break  # stdin closed
                if len(line) > MAX_LINE:
                    self.out.emit(self._frame(None, None,
                                              error=f"request line exceeds "
                                                    f"{MAX_LINE} characters"))
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError as exc:
                    self.out.emit(self._frame(None, None,
                                              error=f"invalid JSON: {exc}"))
                    continue
                if not isinstance(msg, dict):
                    self.out.emit(self._frame(None, None,
                                              error="request must be a JSON object"))
                    continue
                try:
                    frame = self.dispatch(msg)
                except Exception as exc:  # dispatcher bug != dead session
                    frame = self._frame(msg.get("id"),
                                        str(msg.get("method")
                                            or msg.get("op") or ""),
                                        error=f"internal error: {exc!r}")
                if frame is not None:
                    self.out.emit(frame)
        finally:
            # EOF: stdin is gone, but the active task's reply still belongs on
            # stdout. Let the worker run out (any permission it parks on is
            # denied -- nobody is left to answer it) and flush its frames
            # before closing the stream. A task that outstays EOF_JOIN_GRACE
            # is cancelled so the process can still exit.
            deadline = time.monotonic() + EOF_JOIN_GRACE
            forced = False
            worker = self._worker
            while worker is not None and worker.is_alive():
                with self._mu:
                    for slot in self._perm.values():
                        if not slot["decision"]:
                            slot["decision"] = "deny"
                            slot["event"].set()
                if time.monotonic() > deadline:
                    if forced:
                        break                 # wedged worker: let the process go
                    self._cancel.set()        # grace spent: wind the task down
                    with self._mu:
                        client = self._client
                    if client is not None:
                        try:
                            client.cancel()
                        except Exception:
                            pass
                    forced = True
                    deadline = time.monotonic() + EOF_CANCEL_GRACE
                worker.join(timeout=0.5)
            self._cancel.set()
            with self._mu:
                for slot in self._perm.values():
                    if not slot["decision"]:
                        slot["decision"] = "deny"
                        slot["event"].set()
            if security.permission_handler() == my_hook:
                security.install_permission_hook(prev_hook)
            self.out.close()
        return 0


__all__ = ["RpcOut", "RpcServer", "MAX_LINE", "PERMISSION_TIMEOUT",
           "EOF_JOIN_GRACE", "EOF_CANCEL_GRACE", "describe"]
