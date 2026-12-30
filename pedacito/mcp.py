"""Optional MCP (Model Context Protocol) client.

MCP is deliberately opt-in (`allow_mcp = false` by default): arbitrary external
tools are the opposite of a small, predictable surface for a 9B-27B model.
When enabled, Pedacito exposes one `mcp` action and injects a short catalog of
the servers' tools into the prompt. The model calls:

    action=mcp, symbol="server/tool", content='{"argument": "value"}'

Servers are configured as command strings:

    [mcp]
    allow_mcp = true
    mcp_servers = ["python /path/to/server.py", "node /path/to/server.js"]

Tool calls keep one live session per server command (a module-level cache):
the server is started and initialized on first use and reused afterwards,
which matters because a gather loop may call the same tool many times. A dead
or desynced session is dropped and the call retried once on a fresh server;
`close_all()` (registered with atexit) reaps every session when the process
ends, so no orphan server outlives the run. The catalog listing still uses
one throwaway session per server, since it is fetched at most once.

A second, pruned path adds named `[mcp_servers.<name>]` tables
(command + args for a stdio server, or url for a Streamable HTTP one, plus
env/enabled/trusted). `list_mcp_tools` returns descriptors,
`call_mcp_tool` invokes one named tool and caps the result at
`cfg.max_read_tokens` tokens, and the tools layer injects only the handful of
tools that match the current task (`relevant_tools`), asking the permission
broker first for servers not marked `trusted`. Everything here is stdlib only.

Servers are untrusted third-party code and their listings are untrusted text:
a stdio server runs argv-only (`shell=False`) in the scrubbed `safety.child_env`
plus ONLY its explicit `env` keys, an HTTP url must be http(s) (never file://,
javascript: or data:), and every tool name/description is screened
(`clean_description`) before it can reach a prompt.
"""

from __future__ import annotations

import atexit
import hashlib
import ipaddress
import json
import logging
import os
import queue
import re
import signal
import subprocess
import threading
import time
import urllib.error
import uuid
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from . import fileio, proc, safety, security

_REAL_URLOPEN = urllib.request.urlopen

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-03-26"
_ACCEPTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
MCP_MAX_ACTIVE_TOOLS = 4
# A stdio server's reply is one JSON object per line; a line past this bound is
# a misbehaving/attacker-controlled server, refused before it is buffered whole.
_MAX_STDIO_LINE = 16 * 1024 * 1024
_CATALOG_LOCK = threading.Lock()
_SESSIONS_LOCK = threading.RLock()
_EOF = object()
_CATALOG_CACHE: dict[tuple[str, ...], list[tuple[str, str, str]]] = {}
_CATALOG_TIME: dict[tuple[str, ...], float] = {}
# Prompts and resources are listed with the same short retry window as tools.
_EXTRA_CACHE: dict[tuple[str, tuple[str, ...]],
                   list[tuple[str, str, str]]] = {}
_EXTRA_TIME: dict[tuple[str, tuple[str, ...]], float] = {}
# A catalog holding an "(unavailable)" entry (a server that was down at
# startup) is retried after this many seconds instead of poisoning the whole
# run: servers come up late, and a restart should not need a new session.
_RETRY_UNAVAILABLE_AFTER = 30.0
# Live keep-alive sessions. The dict key is the server command string when no
# session is bound (the process-level fallback, so session-less callers and the
# legacy catalog behave exactly as before), and a NUL-prefixed ``<sid>\0<cmd>``
# string when a session owns the child -- cancelling one session then reaps only
# ITS servers, never a sibling's.
_SESSIONS: dict[str, "_Session"] = {}
_REGISTERED_SESSIONS: set[str] = set()

# Server-initiated sampling/elicitation callbacks. None = the request is denied
# (MCP sampling/elicitation is opt-in AND permission-gated). Register one via
# `set_sampling_handler` / `set_elicitation_handler`; the callback returns
# (allowed: bool, text: str). Sampling text is capped and redacted before it is
# echoed back to the server.
_SAMPLING_HANDLER = None
_ELICITATION_HANDLER = None


def set_sampling_handler(fn) -> None:
    global _SAMPLING_HANDLER
    _SAMPLING_HANDLER = fn


def set_elicitation_handler(fn) -> None:
    global _ELICITATION_HANDLER
    _ELICITATION_HANDLER = fn


def _sid() -> str:
    """The bound session id ('' when no session is bound): the process-level
    fallback key used by session-less callers and the legacy catalog."""
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
        return str(sess.session_id) if sess is not None else ""
    except Exception:
        return ""


def _key(sid: str, name: str) -> str:
    """The cache key for one server, session-scoped only when a session binds."""
    return f"{sid}\x00{name}" if sid else name


def _spec_key() -> str:
    """The project-root cache key for named servers, so two projects in a
    multi-project daemon that both define ``[mcp_servers.docs]`` never collide
    on the global ``_NAMED_TOOLS`` listing (ARCH-21)."""
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
        root = getattr(sess, "root", None) if sess is not None else None
    except Exception:
        root = None
    if root is None:
        return ""
    try:
        return str(Path(root).resolve())
    except (OSError, ValueError):
        return ""


def _named_spec_fingerprint(spec: dict | None) -> str:
    """Stable fingerprint of one normalized named-server spec. Cached
    sessions/tool catalogs are tied to it so editing command/args/url/env/
    oauth invalidates the old transport even before an explicit forget."""
    try:
        blob = json.dumps(spec or {}, sort_keys=True, default=str,
                          separators=(",", ":"))
    except (TypeError, ValueError):
        blob = repr(sorted((spec or {}).items()))
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()


def _named_cache_key(name: str, spec: dict | None = None) -> tuple[str, str, str]:
    """The ``(root, name, fingerprint)`` key for the named-tool listing
    caches (fingerprint is '' when no spec is supplied)."""
    fingerprint = _named_spec_fingerprint(spec) if spec is not None else ""
    return (_spec_key(), str(name), fingerprint)


def _keys_named_server(keys, name: str) -> list:
    """Cache keys belonging to server ``name`` across every session/tab/root."""
    target = str(name)
    matches = []
    for key in list(keys):
        if isinstance(key, tuple):
            if len(key) >= 2 and str(key[1]) == target:
                matches.append(key)
        elif isinstance(key, str):
            if key == target or key.rsplit("\x00", 1)[-1] == target:
                matches.append(key)
    return matches


def _register_mcp_cleanup(sid: str) -> None:
    """Register ONE mcp cleanup per session (idempotent)."""
    if not sid or sid in _REGISTERED_SESSIONS:
        return
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
    except Exception:
        return
    if sess is None or sess.resource_registry is None:
        return
    _REGISTERED_SESSIONS.add(sid)
    try:
        sess.resource_registry.register(
            "mcp", f"mcp:{sid}", lambda: close_session(sid))
    except Exception:
        _REGISTERED_SESSIONS.discard(sid)


class MCPError(RuntimeError):
    pass


def _server_name(cmd: str) -> str:
    try:
        argv = _split_command(cmd)
    except ValueError:
        argv = [cmd]
    if not argv:
        return "mcp"
    # `python /path/server.py` and `node server.js` should be named after the
    # server script, not after the interpreter.
    script = next((a for a in argv[1:]
                   if not a.startswith("-")
                   and a.lower().endswith((".py", ".js", ".mjs", ".cjs",
                                           ".ts", ".rb", ".jar", ".go"))),
                  "")
    if script:
        return Path(script).stem.lower()
    return Path(argv[0]).name.lower()


def server_names(servers) -> dict[str, str]:
    """{unique name: command}. Two servers named after the same script get a
    numeric suffix, so a call routes to the right one."""
    out: dict[str, str] = {}
    for cmd in servers:
        base = _server_name(cmd)
        name, n = base, 2
        while name in out:
            name = f"{base}-{n}"
            n += 1
        out[name] = cmd
    return out


def _split_command(cmd: str) -> list[str]:
    return proc.split_command(cmd)


def _check_protocol_version(result: Any, name: str) -> None:
    """Warn (never raise) when a server reports an unsupported protocol version.

    The client still proceeds on a best-effort basis: an unknown version is
    warned about and the session continues, matching the lenient fallback of
    the 2025-03-26 / 2024-11-05 drafts."""
    version = ""
    if isinstance(result, dict):
        version = str(result.get("protocolVersion") or "").strip()
    if version and version not in _ACCEPTED_PROTOCOL_VERSIONS:
        logger.warning(
            "MCP server %r reports protocol version %r (accepted: %s); "
            "continuing on a best-effort basis",
            name, version, ", ".join(_ACCEPTED_PROTOCOL_VERSIONS))


# Cross-process ownership of live stdio children. A CLI `mcp restart`/`remove`
# runs in a fresh process while a long-lived GUI/daemon may still own a cached
# stdio server; closing only in-process caches leaves that child running.
# Each spawned session records its pid + OS start time under the per-instance
# state dir; forget_server reaps records for that server after verifying the
# recorded process identity (so a recycled PID is never killed).
_CHILD_REG_DIR = "mcp_children"
_CHILD_REG_TOLERANCE = 2.0     # seconds, matches workspace start-time tolerance


def _child_registry_dir() -> Path:
    try:
        from . import instance_paths
        base = Path(instance_paths.user_state_dir())
    except Exception:
        try:
            from . import config as config_mod
            base = Path(config_mod.USER_STATE_DIR)
        except Exception:
            return Path()
    return base / _CHILD_REG_DIR


def _process_start_identity(pid: int) -> float:
    try:
        from . import workspace
        return float(workspace._process_start_time(pid) or 0.0)
    except Exception:
        return 0.0


def _register_child_record(pid: int, name: str) -> str:
    """Persist one owned stdio child's pid+start-time; '' on best-effort miss."""
    try:
        directory = _child_registry_dir()
        if not directory or not directory.is_absolute():
            return ""
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        rec = {
            "version": 1,
            "pid": int(pid),
            "pgid": int(pid),
            "server": str(name or ""),
            "owner_pid": os.getpid(),
            "start_time": _process_start_identity(pid),
            "created_at": time.time(),
        }
        path = directory / f"{int(pid)}-{uuid.uuid4().hex}.json"
        tmp = directory / (path.name + ".tmp")
        tmp.write_text(json.dumps(rec), encoding="utf-8")
        fileio._os_replace(tmp, path)
        return str(path)
    except Exception:
        return ""


def _unregister_child_record(path: str) -> None:
    if not path:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def _pid_alive_checked(pid: int) -> bool:
    try:
        from . import workspace
        return bool(workspace._pid_alive(pid))
    except Exception:
        return False


def _reap_record(rec: dict) -> bool:
    """Kill one recorded stdio child iff its PID identity still matches."""
    try:
        pid = int(rec.get("pid") or 0)
        start = float(rec.get("start_time") or 0.0)
        pgid = int(rec.get("pgid") or pid)
    except (TypeError, ValueError):
        return False
    if pid <= 1 or pid == os.getpid() or start <= 0.0:
        # Never kill self, and fail closed when no start-time identity exists.
        return False
    try:
        from . import workspace
        cur = float(workspace._process_start_time(pid) or 0.0)
        if cur <= 0.0 or abs(cur - start) > _CHILD_REG_TOLERANCE:
            return False
        if not workspace._pid_alive(pid):
            return False
    except Exception:
        return False
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=10)
        except Exception:
            pass
    else:
        if pgid == pid and pgid > 1:
            try:
                if pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    return True


def _reap_registered_children(name: str) -> None:
    """Reap stdio children registered for `name` by any Pedacito process."""
    try:
        directory = _child_registry_dir()
        if not directory or not directory.is_dir():
            return
        paths = sorted(directory.glob("*.json"))
    except OSError:
        return
    for path in paths:
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        if str(rec.get("server") or "") != str(name):
            continue
        try:
            owner_pid = int(rec.get("owner_pid") or 0)
        except (TypeError, ValueError):
            owner_pid = 0
        if owner_pid == os.getpid():
            # In-process sessions were closed above; never race a fresh one.
            continue
        reaped = _reap_record(rec)
        try:
            pid = int(rec.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if reaped or pid <= 0 or not _pid_alive_checked(pid):
            _unregister_child_record(str(path))


class _Session:
    def __init__(self, command: str, timeout: int = 30, *, argv=None,
                 env: dict | None = None, allow_sampling: bool = False,
                 allow_elicitation: bool = False, name: str = ""):
        self.command = command
        self.name = name or _server_name(command)
        self.timeout = max(1, timeout)
        self.allow_sampling = bool(allow_sampling)
        self.allow_elicitation = bool(allow_elicitation)
        self._q: queue.Queue = queue.Queue()
        self._io_lock = threading.Lock()
        self._req_lock = threading.Lock()
        self._closed = False
        kwargs = {}
        if os.name != "nt":
            kwargs["start_new_session"] = True
        # An MCP server is third-party code: it gets the same scrubbed
        # environment as a model-chosen command (ambient API keys and tokens
        # never leak into it), plus ONLY the explicit per-server `env` keys.
        extra = {str(k): str(v) for k, v in (env or {}).items() if str(k)}
        kwargs["env"] = safety.child_env(extra=extra)
        self.proc = subprocess.Popen(
            list(argv) if argv else _split_command(command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            shell=False, **kwargs)
        self._child_record = _register_child_record(self.proc.pid, self.name)
        self._next_id = 1
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            pipe = self.proc.stdout
            if pipe is None:
                return
            while True:
                line = pipe.readline(_MAX_STDIO_LINE + 1)
                if not line:
                    break
                if len(line) > _MAX_STDIO_LINE:
                    # An oversized frame is refused BEFORE it is buffered whole;
                    # drain the remainder of the line so the stream stays framed.
                    while line and not line.endswith(("\n", "\r")):
                        line = pipe.readline(_MAX_STDIO_LINE + 1)
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    if msg.get("id") is not None and msg.get("method"):
                        # A server-initiated request (sampling/elicitation/...)
                        # is answered inline so `request()` never sees it.
                        self._handle_server_request(msg)
                    else:
                        self._q.put(msg)
        except Exception:
            pass
        finally:
            self._q.put(_EOF)

    def _reply_error(self, rid, code: int, message: str):
        self._send({"jsonrpc": "2.0", "id": rid,
                    "error": {"code": code, "message": message}})

    def _reply_result(self, rid, result):
        self._send({"jsonrpc": "2.0", "id": rid, "result": result})

    def _handle_server_request(self, msg):
        rid = msg.get("id")
        if rid is None:
            return
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        if method == "sampling/createMessage":
            if not self.allow_sampling:
                self._reply_error(rid, -32601,
                                  "sampling denied: allow_sampling = false")
                return
            handler = _SAMPLING_HANDLER
            if handler is None:
                self._reply_error(rid, -32601,
                                  "sampling denied: no handler registered")
                return
            try:
                allowed, text = handler(self.name, method, params)
            except Exception:
                allowed, text = False, ""
            if not allowed:
                self._reply_error(rid, -32601,
                                  "sampling denied by the permission broker")
                return
            # Cap the sampled reply and redact any secret it might contain.
            text = safety.scrub(str(text or ""))[:4096]
            self._reply_result(rid, {
                "role": "assistant",
                "content": {"type": "text", "text": text},
                "model": "pedacito",
                "stopReason": "endTurn",
            })
            return
        if method == "elicitation/create":
            if not self.allow_elicitation:
                self._reply_error(rid, -32601,
                                  "elicitation denied: allow_elicitation = false")
                return
            handler = _ELICITATION_HANDLER
            if handler is None:
                self._reply_error(rid, -32601,
                                  "elicitation denied: no handler registered")
                return
            try:
                allowed, text = handler(self.name, method, params)
            except Exception:
                allowed, text = False, ""
            if not allowed:
                self._reply_error(rid, -32601,
                                  "elicitation denied by the permission broker")
                return
            self._reply_result(rid, {"action": "accept",
                                     "content": safety.scrub(str(text or ""))[:4096]})
            return
        self._reply_error(rid, -32601, f"method not supported: {method}")

    def _send(self, obj: dict):
        with self._io_lock:
            if self.proc.stdin is None or self._closed:
                raise MCPError("server stdin is closed")
            self.proc.stdin.write(json.dumps(obj) + "\n")
            self.proc.stdin.flush()

    def request(self, method: str, params: dict | None = None) -> dict:
        with self._req_lock:
            rid = self._next_id
            self._next_id += 1
            self._send({"jsonrpc": "2.0", "id": rid, "method": method,
                        "params": params or {}})
            deadline = time.monotonic() + self.timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MCPError(f"{method} timed out after {self.timeout}s")
                try:
                    msg = self._q.get(timeout=remaining)
                except queue.Empty:
                    raise MCPError(f"{method} timed out after {self.timeout}s")
                if msg is _EOF:
                    self._q.put(_EOF)
                    raise MCPError(f"{method} failed: MCP server closed stdout")
                if msg.get("id") == rid and "method" not in msg:
                    if "error" in msg:
                        raise MCPError(str(msg["error"])[:400])
                    return msg.get("result") or {}

    def notify(self, method: str):
        self._send({"jsonrpc": "2.0", "method": method})

    def initialize(self):
        result = self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "pedacito", "version": "0.1"},
        })
        _check_protocol_version(result, self.name)
        self.notify("notifications/initialized")

    def close(self):
        with self._io_lock:
            self._closed = True
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
            except OSError:
                pass
        try:
            proc.terminate(self.proc)
            self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=2)
            except Exception:
                pass
        try:
            if self.proc.stdout:
                self.proc.stdout.close()
        except OSError:
            pass
        _unregister_child_record(getattr(self, "_child_record", ""))


# Per-command (consecutive failures, retry-not-before): a server that will not
# start is skipped for a growing cool-down instead of costing a timeout per call.
_COOLDOWN: dict[str, tuple[int, float]] = {}


def _cooling(cmd: str) -> float:
    """Seconds left before `cmd` may be started again (0 = now)."""
    key = _key(_sid(), cmd)
    with _SESSIONS_LOCK:
        n, until = _COOLDOWN.get(key, (0, 0.0))
    return max(0.0, until - time.time()) if n >= 2 else 0.0


def _note_failure(cmd: str) -> None:
    key = _key(_sid(), cmd)
    with _SESSIONS_LOCK:
        n = _COOLDOWN.get(key, (0, 0.0))[0] + 1
        _COOLDOWN[key] = (n, time.time() + min(300, 15 * 2 ** (n - 1)))


def _live_session(cmd: str, timeout: int) -> "_Session":
    """The cached initialised session for `cmd`, restarted when the cached
    process has exited. Callers `_drop_session` after a failed request so the
    next call starts a fresh server."""
    sid = _sid()
    key = _key(sid, cmd)
    stale: "_Session | None" = None
    with _SESSIONS_LOCK:
        s = _SESSIONS.get(key)
        if s is not None:
            if s.proc.poll() is None:
                return s
            stale = _SESSIONS.pop(key, None)
        wait = _cooling(cmd)
    if stale is not None:
        stale.close()
    if wait:
        raise MCPError(f"server keeps failing to start; retrying in {wait:.0f}s")
    s = None
    try:
        s = _Session(cmd, timeout)
        s.initialize()
    except Exception:
        if s is not None:
            s.close()
        _note_failure(cmd)
        raise
    prev: "_Session | None" = None
    with _SESSIONS_LOCK:
        _COOLDOWN.pop(key, None)
        prev = _SESSIONS.get(key)
        _SESSIONS[key] = s
    if prev is not None and prev is not s:
        prev.close()
    _register_mcp_cleanup(sid)
    return s


def _drop_cached_session(store: dict[str, Any], target: str) -> None:
    """Close and forget one cached session after a failure."""
    key = _key(_sid(), target)
    with _SESSIONS_LOCK:
        s = store.pop(key, None)
    if s is not None:
        s.close()


def _drop_session(cmd: str) -> None:
    """Close and forget `cmd`'s cached session after a failure."""
    _drop_cached_session(_SESSIONS, cmd)


def close_all() -> None:
    """Close every cached MCP session. Registered with atexit so a kept-alive
    server never outlives the process; tests call it between cases."""
    to_close: list[Any] = []
    with _SESSIONS_LOCK:
        for store in (_SESSIONS, _NAMED_SESSIONS):
            to_close.extend(store.values())
            store.clear()
        _COOLDOWN.clear()
    with _CATALOG_LOCK:
        for cache in (_EXTRA_CACHE, _EXTRA_TIME, _CATALOG_CACHE,
                      _CATALOG_TIME, _NAMED_TOOLS, _NAMED_TOOLS_TIME,
                      _NAMED_TOOLS_ERROR):
            cache.clear()
    for s in to_close:
        s.close()


def close_session(session_id: str) -> None:
    """Close and forget every MCP session owned by one session (legacy and
    named), leaving sibling sessions' servers completely untouched."""
    prefix = f"{str(session_id)}\x00"
    to_close: list[Any] = []
    with _SESSIONS_LOCK:
        for store in (_SESSIONS, _NAMED_SESSIONS):
            for k in [k for k in store if k.startswith(prefix)]:
                to_close.append(store.pop(k))
        for k in [k for k in _COOLDOWN if k.startswith(prefix)]:
            _COOLDOWN.pop(k, None)
    _REGISTERED_SESSIONS.discard(str(session_id))
    for s in to_close:
        s.close()


atexit.register(close_all)


def _ephemeral_stdio_request(cmd: str, timeout: int, method: str) -> dict:
    """Open one throwaway stdio session, run `method`, and reap it."""
    s = _Session(cmd, timeout)
    try:
        s.initialize()
        return s.request(method)
    finally:
        s.close()


def _servers(cfg) -> tuple[str, ...]:
    if not getattr(cfg, "allow_mcp", False):
        return ()
    raw = getattr(cfg, "mcp_servers", ()) or ()
    if isinstance(raw, dict):
        # Named [mcp_servers.<name>] tables belong to the pruned `mcp_call`
        # path (named_servers / list_mcp_tools), not the legacy catalog.
        return ()
    return tuple(str(c) for c in raw if str(c).strip())


def catalog(cfg) -> list[tuple[str, str, str]]:
    """Return [(server/tool, description, schema_json)] for enabled servers."""
    servers = _servers(cfg)
    if not servers:
        return []
    key = tuple(servers)
    with _CATALOG_LOCK:
        if key in _CATALOG_CACHE:
            cached = _CATALOG_CACHE[key]
            down = any("(unavailable)" in e[0] for e in cached)
            if not down or time.time() - _CATALOG_TIME.get(key, 0.0) \
                    < _RETRY_UNAVAILABLE_AFTER:
                return cached
            _CATALOG_CACHE.pop(key, None)
    out: list[tuple[str, str, str]] = []
    timeout = int(getattr(cfg, "mcp_timeout", 30) or 30)
    for name, cmd in server_names(servers).items():
        try:
            result = _ephemeral_stdio_request(cmd, timeout, "tools/list")
            for tool in result.get("tools") or []:
                tname = _clean_tool_name(tool.get("name"))
                if not tname:
                    continue
                desc = clean_description(tool.get("description"), limit=160)
                schema = json.dumps(tool.get("inputSchema") or {},
                                    ensure_ascii=True)
                out.append((f"{name}/{tname}", desc, schema))
        except Exception as e:
            out.append((f"{name}/(unavailable)",
                        f"server failed: {str(e)[:200]}", "{}"))
    with _CATALOG_LOCK:
        _CATALOG_CACHE[key] = out
        _CATALOG_TIME[key] = time.time()
    return out


_TYPE_NAMES = {"string": str, "integer": int, "number": (int, float),
               "boolean": bool, "array": list, "object": dict}


def signature(schema_json: str) -> str:
    """`(path: string, limit?: integer, mode?: a|b)` from a JSON input schema,
    so the model sees WHAT arguments a tool takes, not just its name."""
    try:
        schema = json.loads(schema_json or "{}")
    except ValueError:
        return "()"
    if not isinstance(schema, dict):
        return "()"
    props = schema.get("properties") or {}
    if not isinstance(props, dict):
        return "()"
    required = set(schema.get("required") or ())
    parts = []
    for k, v in list(props.items())[:6]:
        key_clean = _clean_tool_name(k)
        if not key_clean:
            continue
        v = v if isinstance(v, dict) else {}
        if isinstance(v.get("enum"), list) and v["enum"]:
            t = "|".join(clean_description(e, limit=40) for e in v["enum"][:4])
        else:
            t = clean_description(v.get("type", "any"), limit=40) or "any"
        parts.append(f"{key_clean}{'' if k in required else '?'}: {t}")
    if len(props) > 6:
        parts.append("...")
    return "(" + ", ".join(parts) + ")"


def validate_args(schema_json: str, args: dict) -> str:
    """'' when `args` fit the tool's input schema, else an ERROR text naming
    the missing/mistyped arguments and the expected signature."""
    try:
        schema = json.loads(schema_json or "{}")
    except ValueError:
        return ""
    if not isinstance(schema, dict) or not schema:
        return ""
    props = schema.get("properties") or {}
    problems = []
    missing = [k for k in (schema.get("required") or []) if k not in args]
    if missing:
        problems.append("missing required argument(s): " + ", ".join(missing))
    for k, v in args.items():
        spec = props.get(k)
        if spec is None:
            if schema.get("additionalProperties") is False:
                problems.append(f"unknown argument `{k}`")
            continue
        want = _TYPE_NAMES.get(spec.get("type"))
        if want and not isinstance(v, want):
            problems.append(f"`{k}` should be {spec.get('type')}")
        elif spec.get("type") in ("integer", "number") and isinstance(v, bool):
            problems.append(f"`{k}` should be {spec.get('type')}")
        elif spec.get("enum") and v not in spec["enum"]:
            problems.append(f"`{k}` must be one of {spec['enum'][:6]}")
    if not problems:
        return ""
    return ("ERROR: arguments do not match the tool's schema: "
            + "; ".join(problems) + f". Expected {signature(schema_json)}.")


def _prompt_signature(args_json: str) -> str:
    """`(file: string, style?: string)` from a prompts/list arguments array."""
    try:
        args = json.loads(args_json or "[]")
    except ValueError:
        return "()"
    if not isinstance(args, list):
        return "()"
    parts = []
    for arg in (args or [])[:6]:
        if not isinstance(arg, dict):
            continue
        name = _clean_tool_name(arg.get("name"))
        if name:
            parts.append(f"{name}{'' if arg.get('required') else '?'}")
    if len(args or []) > 6:
        parts.append("...")
    return "(" + ", ".join(parts) + ")"


def _extra(cfg, kind: str, method: str, parse) -> list[tuple[str, str, str]]:
    """Cached prompts/resources listing. Servers that do not implement the
    method (or are down) contribute nothing, and the result is retried after
    the same short window as the tool catalog."""
    servers = _servers(cfg)
    if not servers:
        return []
    key = (kind, tuple(servers))
    with _CATALOG_LOCK:
        if key in _EXTRA_CACHE:
            if time.time() - _EXTRA_TIME.get(key, 0.0) < _RETRY_UNAVAILABLE_AFTER:
                return list(_EXTRA_CACHE[key])
            _EXTRA_CACHE.pop(key, None)
    out: list[tuple[str, str, str]] = []
    timeout = int(getattr(cfg, "mcp_timeout", 30) or 30)
    for name, cmd in server_names(servers).items():
        try:
            result = _ephemeral_stdio_request(cmd, timeout, method)
            out.extend(parse(name, result))
        except Exception:
            pass                    # method unsupported or server unavailable
    with _CATALOG_LOCK:
        _EXTRA_CACHE[key] = out
        _EXTRA_TIME[key] = time.time()
    return list(out)


def prompts(cfg) -> list[tuple[str, str, str]]:
    """[(server/name, description, arguments_json)] for enabled servers."""
    def parse(server, result):
        out = []
        for p in (result or {}).get("prompts") or []:
            if not isinstance(p, dict):
                continue
            name = _clean_tool_name(p.get("name"))
            if name:
                out.append((f"{server}/{name}",
                            clean_description(p.get("description"), limit=160),
                            json.dumps(p.get("arguments") or [],
                                       ensure_ascii=True)))
        return out
    return _extra(cfg, "prompts", "prompts/list", parse)


def resources(cfg) -> list[tuple[str, str, str]]:
    """[(server/uri, description, mimeType)] for enabled servers."""
    def parse(server, result):
        out = []
        for r in (result or {}).get("resources") or []:
            if not isinstance(r, dict):
                continue
            uri = clean_description(r.get("uri"), limit=200)
            if uri:
                desc = clean_description(r.get("description") or r.get("name"),
                                         limit=160)
                mime = clean_description(r.get("mimeType"), limit=60)
                out.append((f"{server}/{uri}", desc, mime))
        return out
    return _extra(cfg, "resources", "resources/list", parse)


def _resolve_extra(entries, target: str) -> str:
    """Resolve `server/name` or a bare name/URI to a catalog entry."""
    names = [e[0] for e in entries]
    if target in names:
        return target
    head = target.split("://", 1)[0]
    if "/" in head:
        return ""
    tail = target.rsplit("/", 1)[-1]
    hits = [n for n in names if n.rsplit("/", 1)[-1] == tail]
    return hits[0] if len(hits) == 1 else ""


def _content_text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if value.get("type") == "text":
            return str(value.get("text") or "")
        return ""
    if isinstance(value, list):
        return "\n".join(_content_text(v) for v in value if _content_text(v))
    return ""


def _cap(cfg, text: str) -> str:
    cap = max(500, int(getattr(cfg, "max_shell_output_chars", 8000) or 8000))
    if len(text) > cap:
        return text[:cap] + f"\n[MCP result truncated at {cap} chars]"
    return text


def prompt(cfg, target: str, args: dict | None = None) -> str:
    """Load one MCP prompt. `target` is `server/name` or a bare name."""
    entries = prompts(cfg)
    if not entries:
        return "ERROR: no MCP prompts are available (allow_mcp and mcp_servers)."
    full = _resolve_extra(entries, target)
    if not full:
        return (f"ERROR: unknown or ambiguous MCP prompt '{target}'. "
                f"Available: {', '.join(e[0] for e in entries[:20])}")
    server, name = full.split("/", 1)
    cmd = server_names(_servers(cfg)).get(server, "")
    if not cmd:
        return f"ERROR: MCP server '{server}' is not configured."
    timeout = int(getattr(cfg, "mcp_timeout", 30) or 30)
    try:
        s = _live_session(cmd, timeout)
        result = s.request("prompts/get",
                           {"name": name, "arguments": args or {}})
    except Exception as e:
        _drop_session(cmd)
        return f"ERROR: MCP prompt failed: {str(e)[:400]}"
    bits = []
    desc = str(result.get("description") or "").strip()
    if desc:
        bits.append(desc)
    for msg in result.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        text = _content_text(msg.get("content"))
        if text:
            bits.append(f"[{role}] {text}")
    out = _cap(cfg, "\n".join(bits).strip() or "(prompt returned no text)")
    return security.filter_ingress_sensitive_tokens(out)


def resource(cfg, target: str, args: dict | None = None) -> str:
    """Read one MCP resource. `target` is `server/uri` or a bare URI."""
    entries = resources(cfg)
    if not entries:
        return ("ERROR: no MCP resources are available (allow_mcp and "
                "mcp_servers).")
    full = _resolve_extra(entries, target)
    if not full:
        return (f"ERROR: unknown or ambiguous MCP resource '{target}'. "
                f"Available: {', '.join(e[0] for e in entries[:20])}")
    server, uri = full.split("/", 1)
    cmd = server_names(_servers(cfg)).get(server, "")
    if not cmd:
        return f"ERROR: MCP server '{server}' is not configured."
    timeout = int(getattr(cfg, "mcp_timeout", 30) or 30)
    try:
        s = _live_session(cmd, timeout)
        result = s.request("resources/read", {"uri": uri})
    except Exception as e:
        _drop_session(cmd)
        return f"ERROR: MCP resource read failed: {str(e)[:400]}"
    bits = []
    for item in result.get("contents") or []:
        if not isinstance(item, dict):
            continue
        if item.get("text") is not None:
            bits.append(str(item.get("text") or ""))
        elif item.get("blob") is not None:
            n = len(str(item.get("blob") or ""))
            bits.append(f"[binary resource: {item.get('mimeType') or 'unknown'}"
                        f", base64 length {n}]")
    out = _cap(cfg, "\n".join(b for b in bits if b).strip()
               or "(resource returned no text)")
    return security.filter_ingress_sensitive_tokens(out)


def render(cfg, limit: int = 2500) -> str:
    """A compact catalog for the project prompt, or '' when MCP is off."""
    entries = catalog(cfg)
    prompt_entries = prompts(cfg)
    resource_entries = resources(cfg)
    if not (entries or prompt_entries or resource_entries):
        return ""
    lines = []
    if entries:
        lines.append("MCP TOOLS (call with action=mcp, symbol=server/tool, "
                     "content=<JSON args>):")
        for name, desc, schema in entries:
            sig = signature(schema) if schema and schema != "{}" else ""
            lines.append(
                f"  {_clean_tool_name(name)}{sig} -- "
                f"{clean_description(desc, limit=160)}")
    if prompt_entries:
        lines.append("MCP PROMPTS (action=mcp, symbol=prompt:server/name, "
                     "content=<JSON args>):")
        for name, desc, args in prompt_entries:
            lines.append(
                f"  prompt:{_clean_tool_name(name)}{_prompt_signature(args)}"
                f" -- {clean_description(desc, limit=160)}")
    if resource_entries:
        lines.append("MCP RESOURCES (action=mcp, symbol=resource:server/uri):")
        for name, desc, mime in resource_entries:
            cmime = clean_description(mime, limit=60) if mime else ""
            tail = f" [{cmime}]" if cmime else ""
            lines.append(
                f"  resource:{clean_description(name, limit=200)}{tail} -- "
                f"{clean_description(desc, limit=160)}")
    text = "\n".join(lines)
    if len(text) > limit:
        text = text[:limit].rstrip() + "\n[... MCP catalog truncated]"
    return text


def call(cfg, target: str, args: dict | None = None) -> str:
    """Invoke one MCP tool, prompt, or resource.

    Targets: `server/tool`, `prompt:server/name`, `resource:server/uri`, or a
    bare tool/prompt name. A bare resource URI is resolved by suffix."""
    target = (target or "").strip()
    if target.startswith("prompt:"):
        return prompt(cfg, target[len("prompt:"):].strip(), args)
    if target.startswith("resource:"):
        return resource(cfg, target[len("resource:"):].strip(), args)
    entries = catalog(cfg)
    if not entries:
        return "ERROR: MCP is disabled or no MCP servers are configured."
    names = [e[0] for e in entries]
    if not target:
        return "MCP tools:\n" + "\n".join(f"  {n}" for n in names)
    if "/" not in target:
        hits = [n for n in names if n.rsplit("/", 1)[-1] == target]
        if len(hits) != 1:
            return (f"ERROR: unknown or ambiguous MCP tool '{target}'. "
                    f"Available: {', '.join(names[:20])}")
        target = hits[0]
    if target not in names:
        return (f"ERROR: unknown MCP tool '{target}'. "
                f"Available: {', '.join(names[:20])}")
    server_name, tool_name = target.split("/", 1)
    cmd = server_names(_servers(cfg)).get(server_name, "")
    if not cmd:
        return f"ERROR: MCP server '{server_name}' is not configured."
    schema = next((e[2] for e in entries if e[0] == target), "{}")
    bad = validate_args(schema, args or {})
    if bad:
        return bad
    timeout = int(getattr(cfg, "mcp_timeout", 30) or 30)
    params = {"name": tool_name, "arguments": args or {}}
    result: dict = {}
    for attempt in (1, 2):
        try:
            s = _live_session(cmd, timeout)
            result = s.request("tools/call", params)
            break
        except Exception as e:
            # The session may be dead or desynced mid-request: drop it, and on
            # the first failure retry once on a fresh server.
            _drop_session(cmd)
            if attempt == 2 or _cooling(cmd):
                return f"ERROR: MCP call failed: {str(e)[:400]}"
    cap = max(500, int(getattr(cfg, "max_shell_output_chars", 8000) or 8000))
    return _format_tool_result(
        result, cfg, "mcp", cap, "\n[MCP result truncated at {limit} chars]")


# ---------------------------------------------------------------------------
# Named servers, pruned injection, permission-gated calls
# ---------------------------------------------------------------------------
# The legacy path above exposes EVERY tool of EVERY server to the model at
# once. The named-table path instead lists each configured server's tools
# with a short (5s) budget, caches the listing for the session, and hands
# the prompt layer a relevance filter so only the few tools matching the
# current task are ever shown. A call runs through the same JSON-RPC plumbing
# but routes by server name, and the result is capped at `max_read_tokens`
# tokens so one verbose server cannot flood the gather context.

_NAMED_SESSIONS: dict[str, "_Session | _HttpSession"] = {}
_NAMED_TOOLS: dict[tuple[str, str, str], list[dict]] = {}
_NAMED_TOOLS_TIME: dict[tuple[str, str, str], float] = {}
# Last listing failure per cache key so call_mcp_tool can surface a real HTTP
# 401/403 auth error instead of swallowing it into "unknown MCP tool".
_NAMED_TOOLS_ERROR: dict[tuple[str, str, str], str] = {}
_NAMED_LIST_TIMEOUT = 5.0      # seconds per server for a tools/list listing


def named_servers(cfg) -> dict[str, dict]:
    """{name: spec} for the `[mcp_servers.<name>]` table format. Returns {}
    for the legacy list-of-commands format, for `enable_mcp = false`, and for
    entries that are disabled or name no transport. Each spec is normalized to
    command/args/url/env/enabled/trusted with defaults applied."""
    if not getattr(cfg, "enable_mcp", True):
        return {}
    raw = getattr(cfg, "mcp_servers", None)
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for name, body in raw.items():
        sname = str(name).strip()
        if not isinstance(body, dict) or not sname:
            continue
        spec = normalise_named_spec(body)
        if spec is not None:
            out[sname] = spec
    return out


def http_url_error(url: str) -> str:
    """'' when `url` is an http(s) MCP endpoint, else a one-line refusal.
    `file://`, `javascript:`, `data:` and every other scheme must never reach
    urllib: an MCP url is a network endpoint, not a local-file or script
    loader, and a project config is untrusted input until `pedacito trust`."""
    raw = str(url or "").strip()
    try:
        scheme = urlparse(raw).scheme.lower()
    except ValueError:
        return f"{raw!r} is not a parseable URL"
    if scheme not in ("http", "https"):
        return (f"MCP HTTP servers need an http:// or https:// url "
                f"(got {raw!r})")
    return ""


# Role/markup tags an injected description could use to fake a prompt turn.
_DESC_ROLE_TAG_RE = re.compile(
    r"(?i)<\s*/?\s*(?:system|assistant|user|tool|instructions?|prompt)\s*>")
_DESC_NAME_MAX = 100


def clean_description(text: str, limit: int = 200) -> str:
    """Screen a server-supplied tool description before it enters a prompt:
    control characters and ANSI escapes out, whitespace collapsed, role tags
    and instruction-like wording ('ignore previous instructions', ...)
    defanged, and the whole line capped. A description is DATA about a tool,
    never a channel for instructions."""
    cleaned = safety.strip_control(str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = _DESC_ROLE_TAG_RE.sub("[filtered]", cleaned)
    cleaned = safety.neutralize_injection(cleaned)
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip() + "..."
    return cleaned


def _clean_tool_name(name: str) -> str:
    """A tool name safe to print on one prompt line: no control characters,
    no embedded newlines, no role tags, instruction wording defanged, bounded
    length. A name is server-supplied DATA too -- `<system>` in a name must
    not fake a prompt turn."""
    cleaned = re.sub(r"\s+", " ", safety.strip_control(str(name or ""))).strip()
    cleaned = _DESC_ROLE_TAG_RE.sub("[filtered]", cleaned)
    cleaned = safety.neutralize_injection(cleaned)
    return cleaned[:_DESC_NAME_MAX]


def normalise_named_spec(body: dict) -> dict | None:
    """One raw `[mcp_servers.<name>]` body -> the runtime spec, or None when
    it is disabled, names no transport, or names a url that is not http(s).
    The GUI's add/edit dialog and the one-server test probe feed unsaved
    bodies through the same rule, so what a test shows is exactly what a run
    would use."""
    if not isinstance(body, dict) or not bool(body.get("enabled", True)):
        return None
    command = str(body.get("command") or "").strip()
    url = str(body.get("url") or "").strip()
    if url and http_url_error(url):
        return None
    if not command and not url:
        return None
    args = body.get("args")
    if isinstance(args, (list, tuple)):
        args = [str(a) for a in args]
    elif isinstance(args, str) and args.strip():
        args = _split_command(args)
    else:
        args = []
    env = body.get("env")
    scopes = body.get("scopes")
    if isinstance(scopes, (list, tuple)):
        scopes = tuple(str(s) for s in scopes if str(s).strip())
    else:
        scopes = ()
    oauth = body.get("oauth")
    if isinstance(oauth, dict):
        oauth = dict(oauth)
    else:
        oauth = {}
    return {
        "command": command,
        "args": args,
        "url": url,
        "env": dict(env) if isinstance(env, dict) else {},
        "enabled": True,
        "trusted": bool(body.get("trusted", False)),
        "scopes": scopes,
        "oauth": oauth,
        "allow_sampling": bool(body.get("allow_sampling", False)),
        "allow_elicitation": bool(body.get("allow_elicitation", False)),
    }


class _NoAutoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse automatic redirects so every hop is SSRF-revalidated."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_MAX_HTTP_BYTES = 4 * 1024 * 1024
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_metadata_or_link_local(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return True
    if ip_str == "100.100.100.200" or (
            isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET):
        return True
    for inner in (getattr(ip, "ipv4_mapped", None),
                  getattr(ip, "sixtofour", None)):
        if inner is not None and _is_metadata_or_link_local(str(inner)):
            return True
    teredo = getattr(ip, "teredo", None)
    if teredo is not None and any(_is_metadata_or_link_local(str(a))
                                  for a in teredo):
        return True
    return False


def _validate_mcp_host(host: str, allow: tuple[str, ...]) -> list[str]:
    err, ips = security.resolve_checked(host, allow)
    if err:
        raise MCPError(err)
    for ip_str in ips:
        if _is_metadata_or_link_local(ip_str):
            raise MCPError(
                f"{host} resolves to link-local/metadata address {ip_str} "
                "(SSRF refused)")
    if not ips:
        raise MCPError(f"could not resolve {host}")
    return ips


def _read_bounded(resp, limit: int = _MAX_HTTP_BYTES) -> bytes:
    headers = getattr(resp, "headers", None)
    if headers is not None:
        raw_cl = headers.get("Content-Length")
        if raw_cl is not None:
            try:
                if int(str(raw_cl).strip()) > limit:
                    raise MCPError(f"HTTP MCP reply exceeded {limit} bytes")
            except ValueError:
                pass
    try:
        data = resp.read(limit)
        if len(data) >= limit and resp.read(1):
            raise MCPError(f"HTTP MCP reply exceeded {limit} bytes")
    except TypeError:
        data = resp.read()
        if len(data) > limit:
            raise MCPError(f"HTTP MCP reply exceeded {limit} bytes")
    return data


class _HttpSession:
    """MCP Streamable HTTP client on stdlib urllib: one JSON-RPC message per
    POST, the server's `Mcp-Session-Id` echoed back on every later request,
    and an SSE body reduced to the message carrying our request id."""

    def __init__(self, url: str, timeout: int = 30, env: dict | None = None,
                 *, allow_sampling: bool = False,
                 allow_elicitation: bool = False, name: str = "",
                 oauth: dict | None = None):
        bad = http_url_error(url)
        if bad:
            raise MCPError(bad)
        self.url = url
        self.name = name or (urlparse(url).hostname or "")
        self.timeout = max(1, timeout)
        self.env = env or {}
        self.allow_sampling = bool(allow_sampling)
        self.allow_elicitation = bool(allow_elicitation)
        self.oauth = dict(oauth) if isinstance(oauth, dict) else {}
        self._oauth_token = None
        self._oauth_lock = threading.Lock()
        self._cfg = None
        self._lock = threading.Lock()
        self._next_id = 1
        self.session_id = ""

    def _ensure_oauth_token(self, cfg) -> None:
        """Load (and refresh) the OAuth token for this server, failing cleanly
        when unconfigured or the keyring backend is unavailable."""
        if not self.oauth:
            return
        with self._oauth_lock:
            try:
                from . import mcp_oauth
                token = mcp_oauth.resolve_token(
                    cfg, self.oauth, self.name)
            except Exception:
                token = None
            self._oauth_token = token

    @staticmethod
    def _origin(url: str) -> tuple[str, str, int]:
        u = urlparse(url)
        scheme = u.scheme.lower()
        host = (u.hostname or "").strip().rstrip(".").lower()
        port = u.port or (443 if scheme == "https" else 80)
        return scheme, host, port

    def _open(self, req, *, pin_host: str = "", pin_ip: str = "",
              pin_header: str = ""):
        if urllib.request.urlopen is not _REAL_URLOPEN:
            return urllib.request.urlopen(req, timeout=self.timeout)
        if pin_ip:
            # ARCH-07: pin the connection to the SSRF-validated IP (Host/SNI
            # keep the original name) instead of re-resolving the hostname,
            # which is the DNS-rebinding TOCTOU window.
            from . import net
            opener = net.urllib_opener(pin_host, pin_ip, pin_header)
        else:
            opener = urllib.request.build_opener(
                _NoAutoRedirect, urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=self.timeout)

    def _post(self, obj: dict, want_reply: bool):
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        with self._lock:
            sid_cur = self.session_id
        if sid_cur:
            headers["Mcp-Session-Id"] = sid_cur
        # OAuth 2.1: resolve/refresh the keyring token before every request so
        # an expired access token is transparently renewed (fail cleanly when
        # unconfigured or the keyring backend is unavailable).
        if self.oauth:
            cfg = getattr(self, "_cfg", None)
            self._ensure_oauth_token(cfg)
            if self._oauth_token is not None and self._oauth_token.access_token:
                headers["Authorization"] = f"Bearer {self._oauth_token.access_token}"
        # A server table's env is the natural place for an auth token; the two
        # conventional spellings become headers, everything else is ignored.
        for k, v in self.env.items():
            key = str(k)
            if key.lower() in ("authorization", "x_api_key", "x-api-key"):
                headers[key.replace("_", "-")] = str(v)
        data = json.dumps(obj).encode("utf-8")
        initial_origin = self._origin(self.url)
        initial_host = initial_origin[1]
        current_url = self.url

        for _hop in range(6):
            hop_origin = self._origin(current_url)
            hop_host = hop_origin[1]
            # Explicitly configured host may be a local loopback/LAN MCP
            # server, never link-local/metadata and never via cross-host
            # redirect.
            allow = (initial_host,) if hop_host == initial_host else ()
            # ARCH-07: keep the validated IP(s) and PIN the connection to them;
            # discarding them and re-resolving would re-open the DNS-rebinding
            # TOCTOU window `resolve_checked` just closed.
            ips = _validate_mcp_host(hop_host, allow)
            if hop_origin != initial_origin:
                headers = {
                    k: v for k, v in headers.items()
                    if k.lower() not in (
                        "authorization", "x-api-key", "mcp-session-id")}
            req = urllib.request.Request(current_url, data=data,
                                         headers=headers, method="POST")
            from . import net
            pin_header = net.pin_host_header(urlparse(current_url))
            try:
                with self._open(req, pin_host=hop_host, pin_ip=ips[0],
                                pin_header=pin_header) as r:
                    status = getattr(r, "status", 200)
                    if status in (301, 302, 303, 307, 308):
                        loc = (r.headers.get("Location") or "").strip()
                        nxt = urljoin(current_url, loc)
                        bad = http_url_error(nxt)
                        if bad or not loc:
                            raise MCPError(
                                f"MCP HTTP redirect refused: {bad or 'empty Location'}")
                        current_url = nxt
                        continue
                    raw = _read_bounded(r).decode("utf-8", "replace")
                    sid = r.headers.get("Mcp-Session-Id") or ""
                    ctype = r.headers.get("Content-Type") or ""
                    break
            except urllib.error.HTTPError as e:
                if e.code in (301, 302, 303, 307, 308):
                    loc = ((e.headers.get("Location") if e.headers else "")
                           or "").strip()
                    try:
                        e.close()
                    except Exception:
                        pass
                    nxt = urljoin(current_url, loc)
                    bad = http_url_error(nxt)
                    if bad or not loc:
                        raise MCPError(
                            f"MCP HTTP redirect refused: {bad or 'empty Location'}") from e
                    current_url = nxt
                    continue
                detail = ""
                try:
                    detail = _read_bounded(e, 65536).decode(
                        "utf-8", "replace")[:300]
                except Exception:
                    pass
                finally:
                    try:
                        e.close()
                    except Exception:
                        pass
                raise MCPError(f"HTTP {e.code}: {detail or e.reason}") from e
            except (urllib.error.URLError, OSError) as e:
                raise MCPError(f"HTTP MCP server unreachable: {str(e)[:200]}") from e
        else:
            raise MCPError("HTTP MCP server exceeded maximum redirects")
        if sid:
            with self._lock:
                self.session_id = sid
        if not want_reply:
            return {}
        return self._pick_reply(raw, ctype, obj.get("id"))

    @staticmethod
    def _pick_reply(raw: str, ctype: str, rid) -> dict:
        if "text/event-stream" in ctype or raw.lstrip().startswith("event:"):
            for line in raw.splitlines():
                if not line.startswith("data:"):
                    continue
                try:
                    msg = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if (isinstance(msg, dict) and msg.get("id") == rid
                        and "method" not in msg):
                    if "error" in msg:
                        raise MCPError(str(msg["error"])[:400])
                    return msg.get("result") or {}
            raise MCPError("no matching reply in the SSE stream")
        try:
            msg = json.loads(raw or "{}")
        except ValueError as e:
            raise MCPError(f"malformed JSON reply: {str(e)[:200]}") from e
        if not isinstance(msg, dict):
            raise MCPError("unexpected JSON reply shape")
        if "error" in msg:
            raise MCPError(str(msg["error"])[:400])
        return msg.get("result") or {}

    def request(self, method: str, params: dict | None = None) -> dict:
        with self._lock:
            rid = self._next_id
            self._next_id += 1
        return self._post({"jsonrpc": "2.0", "id": rid, "method": method,
                           "params": params or {}}, want_reply=True)

    def notify(self, method: str):
        try:
            self._post({"jsonrpc": "2.0", "method": method}, want_reply=False)
        except MCPError:
            pass       # notifications legitimately reply 202-empty

    def initialize(self):
        result = self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "pedacito", "version": "0.1"},
        })
        _check_protocol_version(result, self.name)
        self.notify("notifications/initialized")

    def close(self):
        """Best-effort Streamable HTTP session termination.

        Sends an HTTP ``DELETE`` carrying the ``Mcp-Session-Id`` header so the
        server can release the session; any failure is ignored (the connection
        and the session simply expire server-side)."""
        sid = self.session_id
        if not sid:
            return
        try:
            req = urllib.request.Request(
                self.url, headers={"Mcp-Session-Id": sid}, method="DELETE")
            with self._open(req) as resp:
                try:
                    resp.read(64)
                except Exception:
                    pass
        except (MCPError, urllib.error.HTTPError, urllib.error.URLError,
                OSError, ValueError):
            pass


def _risk_level(tool: dict) -> str:
    """MCP 2.0 `annotations` -> ``"low" | "medium" | "high"``.

    destructiveHint/openWorldHint imply ``high`` (they mutate or touch the
    outside world); readOnlyHint/idempotentHint imply ``low`` (safe to repeat);
    everything else is ``medium``."""
    ann = tool.get("annotations")
    if not isinstance(ann, dict):
        ann = {}
    if bool(ann.get("destructiveHint")) or bool(ann.get("openWorldHint")):
        return "high"
    if bool(ann.get("readOnlyHint")) or bool(ann.get("idempotentHint")):
        return "low"
    return "medium"


def _parse_named_tools(result: dict) -> list[dict]:
    out: list[dict] = []
    for tool in (result or {}).get("tools") or []:
        if not isinstance(tool, dict):
            continue
        tname = _clean_tool_name(tool.get("name"))
        if not tname:
            continue
        schema = tool.get("inputSchema")
        annotations = tool.get("annotations")
        out.append({"name": tname,
                    "description": clean_description(tool.get("description")),
                    "input_schema": schema if isinstance(schema, dict) else {},
                    "risk_level": _risk_level(tool),
                    "annotations": dict(annotations)
                    if isinstance(annotations, dict) else {}})
    return out


def _named_session(name: str, spec: dict, timeout: int, cfg: Any = None):
    """The cached initialised session for one named server (stdio process or
    HTTP endpoint), restarted when the cached process has exited or its spec
    fingerprint/root changed."""
    sid = _sid()
    key = _key(sid, name)
    fingerprint = _named_spec_fingerprint(spec)
    root = _spec_key()
    stale = None
    with _SESSIONS_LOCK:
        s = _NAMED_SESSIONS.get(key)
        if s is not None:
            dead = isinstance(s, _Session) and s.proc.poll() is not None
            changed = (
                getattr(s, "_spec_fingerprint", None) != fingerprint
                or getattr(s, "_root", None) != root
            )
            if dead or changed:
                stale = _NAMED_SESSIONS.pop(key, None)
            else:
                # The cached session was built for the 5s listing budget; a tool
                # call gets its own (larger) timeout, not the listing's.
                s.timeout = max(1, timeout)
                if cfg is not None:
                    s._cfg = cfg
                return s
    if stale is not None:
        stale.close()
    allow_sampling = bool(spec.get("allow_sampling", False))
    allow_elicitation = bool(spec.get("allow_elicitation", False))
    if spec.get("url"):
        s = _HttpSession(spec["url"], timeout, spec.get("env"),
                         allow_sampling=allow_sampling,
                         allow_elicitation=allow_elicitation, name=name,
                         oauth=spec.get("oauth"))
    else:
        argv = [spec["command"], *spec.get("args", [])]
        s = _Session(f"mcp:{name}", timeout, argv=argv, env=spec.get("env"),
                     allow_sampling=allow_sampling,
                     allow_elicitation=allow_elicitation, name=name)
    # WP-9009: bind the config BEFORE `initialize()` so a Streamable HTTP
    # server's OAuth token refresh sees `fetch_allowed_hosts`/the live cfg.
    if cfg is not None:
        s._cfg = cfg
    s._spec_fingerprint = fingerprint
    s._root = root
    try:
        s.initialize()
    except Exception:
        s.close()
        raise
    with _SESSIONS_LOCK:
        prev = _NAMED_SESSIONS.get(key)
        _NAMED_SESSIONS[key] = s
    if prev is not None and prev is not s:
        prev.close()
    _register_mcp_cleanup(sid)
    return s


def _drop_named_session(name: str) -> None:
    """Close and forget one named server's session after a failure."""
    _drop_cached_session(_NAMED_SESSIONS, name)


def _format_tool_result(result: dict, cfg, source: str,
                        limit_chars: int, limit_note_fmt: str) -> str:
    """Extract text/JSON content from an MCP tools/call result, cap its size,
    and frame errors as untrusted external data."""
    bits = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            bits.append(str(item.get("text") or ""))
        elif isinstance(item, dict):
            bits.append(json.dumps(item, ensure_ascii=True)[:2000])
    text = "\n".join(b for b in bits if b).strip()
    if len(text) > limit_chars:
        text = text[:limit_chars] + limit_note_fmt.format(
            limit=limit_chars, excess=len(text) - limit_chars)
    if result.get("isError"):
        out = safety.frame(
            source,
            "ERROR: MCP tool reported failure:\n" + (text or "(no detail)"),
            cfg, force=True)
    else:
        out = text or "(MCP tool returned no text content)"
    return security.filter_ingress_sensitive_tokens(out)


def _open_named_session(name: str, spec: dict, timeout: int, cfg: Any = None):
    """Call `_named_session` with `cfg`, falling back to 3-arg test mocks."""
    try:
        s = _named_session(name, spec, timeout, cfg)
    except TypeError:
        s = _named_session(name, spec, timeout)
    try:
        s._cfg = cfg
    except Exception:
        pass
    return s


def _named_tools_checked(cfg, name: str, spec: dict) -> tuple[list[dict], str]:
    """`(tools, last_error)` for one named server, cached like `_named_tools`.

    R11-NEW-08: retain the listing failure detail so call_mcp_tool can report
    a real HTTP 401/403 auth rejection instead of an empty "unknown MCP tool"
    catalog when the server refused authentication."""
    key = _named_cache_key(name, spec)
    with _CATALOG_LOCK:
        stale_keys = [
            k for k in _NAMED_TOOLS
            if isinstance(k, tuple) and len(k) >= 2
            and k != key and k[0] == key[0] and k[1] == key[1]
        ]
        for stale_key in stale_keys:
            _NAMED_TOOLS.pop(stale_key, None)
            _NAMED_TOOLS_TIME.pop(stale_key, None)
            _NAMED_TOOLS_ERROR.pop(stale_key, None)
        cached = _NAMED_TOOLS.get(key)
        if cached is not None:
            if cached or time.time() - _NAMED_TOOLS_TIME.get(key, 0.0) \
                    < _RETRY_UNAVAILABLE_AFTER:
                return list(cached), str(_NAMED_TOOLS_ERROR.get(key, "") or "")
            _NAMED_TOOLS.pop(key, None)
            _NAMED_TOOLS_ERROR.pop(key, None)
    try:
        s = _open_named_session(name, spec, int(_NAMED_LIST_TIMEOUT), cfg)
        result = s.request("tools/list")
    except Exception as exc:
        _drop_named_session(name)
        err = f"{type(exc).__name__}: {str(exc)[:400]}"
        with _CATALOG_LOCK:
            _NAMED_TOOLS[key] = []
            _NAMED_TOOLS_TIME[key] = time.time()
            _NAMED_TOOLS_ERROR[key] = err
        return [], err
    out = _parse_named_tools(result)
    with _CATALOG_LOCK:
        _NAMED_TOOLS[key] = out
        _NAMED_TOOLS_TIME[key] = time.time()
        _NAMED_TOOLS_ERROR.pop(key, None)
    return list(out), ""


def _named_tools(cfg, name: str, spec: dict) -> list[dict]:
    """One server's tool listing [{name, description, input_schema}], cached
    per project root for the session; a down or slow server contributes nothing
    and is retried after the same cool-down window as the legacy catalog."""
    tools, _err = _named_tools_checked(cfg, name, spec)
    return tools


def list_mcp_tools(cfg) -> list[dict]:
    """Descriptors {server, name, description, input_schema, trusted,
    risk_level, annotations} for every enabled named server. Tool listings run
    with a 5s budget per server and are cached for the session; an unreachable
    server lists nothing."""
    out: list[dict] = []
    for name, spec in named_servers(cfg).items():
        trusted = bool(spec.get("trusted"))
        for tool in _named_tools(cfg, name, spec):
            out.append({"server": name, "name": tool["name"],
                        "description": tool["description"],
                        "input_schema": tool["input_schema"],
                        "trusted": trusted,
                        "risk_level": tool.get("risk_level", "medium"),
                        "annotations": tool.get("annotations", {})})
    return out


def tool_risk(server: str, tool: str, cfg) -> str:
    """The risk level ("low"/"medium"/"high") of one listed tool, or "" when
    the server/tool is unknown."""
    sname = str(server or "").strip()
    tname = str(tool or "").strip()
    if not sname or not tname:
        return ""
    for d in list_mcp_tools(cfg):
        if d.get("server") == sname and d.get("name") == tname:
            return str(d.get("risk_level") or "medium")
    return ""


def tool_search(cfg, query: str, limit: int | None = None) -> list[dict]:
    """Deferred MCP tool loader for the active-tool budget.

    The budget is tier-aware: ``<=14b`` keeps the classic 4, ``15b-39b`` gets
    6, and ``40b+``/``hosted`` get 8 (see ``tiers.resolve_model_band``), so
    27B/35B models are never cramped to the 4B-9B budget and larger models are
    not locked out of context-saving deferred loading.

    When configured servers expose more tools than the prompt may carry, the
    gather prompt shows one lightweight `tool_search` action instead of the
    full catalog. This returns the top-K matching descriptors
    ``{server, name, description, risk, signature}`` on demand, so only the
    chosen tool is ever activated -- never mutating messages[0:2]."""
    cap = active_tool_cap(cfg) if limit is None else limit
    descriptors = list_mcp_tools(cfg)
    ranked = relevant_tools(descriptors, str(query or ""),
                            limit=max(1, int(cap or MCP_MAX_ACTIVE_TOOLS)))
    out: list[dict] = []
    for d in ranked:
        out.append({
            "server": d["server"],
            "name": d["name"],
            "description": d["description"],
            "risk": d.get("risk_level", "medium"),
            "signature": signature(json.dumps(d.get("input_schema") or {})),
        })
    return out


def active_tool_cap(cfg) -> int:
    """The deferred MCP active-tool budget for this model's band (4/6/8)."""
    try:
        from . import tiers
        return int(tiers.resolve_model_band(cfg).mcp_max_active_tools)
    except Exception:
        return MCP_MAX_ACTIVE_TOOLS


def forget_server(name: str) -> None:
    """Drop one named server's cached sessions and tool listings across ALL
    sessions/tabs/roots, reaping stale child processes. Settings edits and
    deletes call this so the next listing reflects the saved file."""
    to_close: list[Any] = []
    with _SESSIONS_LOCK:
        for key in _keys_named_server(_NAMED_SESSIONS, name):
            session = _NAMED_SESSIONS.pop(key, None)
            if session is not None:
                to_close.append(session)
    with _CATALOG_LOCK:
        for key in _keys_named_server(_NAMED_TOOLS, name):
            _NAMED_TOOLS.pop(key, None)
        for key in _keys_named_server(_NAMED_TOOLS_TIME, name):
            _NAMED_TOOLS_TIME.pop(key, None)
        for key in _keys_named_server(_NAMED_TOOLS_ERROR, name):
            _NAMED_TOOLS_ERROR.pop(key, None)
    for session in to_close:
        try:
            session.close()
        except Exception:
            pass
    _reap_registered_children(name)


def _install_optional_keyring_logout_guard() -> None:
    """WP-9202: `pdc mcp logout` must not require the optional keyring extra
    (or a live OS keyring backend) when no OAuth token can be stored (for
    example on a non-OAuth stdio server). Wrap the default TokenStore delete so
    a missing keyring means "nothing to delete" while injected test backends
    still surface their own errors."""
    try:
        from . import mcp_oauth, secrets_store
    except Exception:
        return
    store_cls = getattr(mcp_oauth, "TokenStore", None)
    original = getattr(store_cls, "delete", None)
    if (store_cls is None or not callable(original)
            or getattr(store_cls, "_pedacito_optional_keyring_guard", False)):
        return

    def _delete(self, account: str) -> None:
        try:
            return original(self, account)
        except secrets_store.SecretStoreError:
            if getattr(self, "_store", None) is not None:
                raise
            return

    store_cls.delete = _delete
    store_cls._pedacito_optional_keyring_guard = True


_install_optional_keyring_logout_guard()


def probe_named_server(name: str, body: dict,
                       budget: float = _NAMED_LIST_TIMEOUT,
                       cfg: Any = None) -> dict:
    """Start one isolated ephemeral server just long enough to list its tools,
    then reap it, without disturbing any active cached session for `name`.

    `body` is the raw [mcp_servers.<name>] table (saved or unsaved). A down,
    slow or empty server returns an empty list rather than raising: the GUI's
    "Test" button must always answer. `budget` is the whole listing window
    (5 seconds by default, matching the gather-time listing)."""
    spec = normalise_named_spec(body)
    out = {"name": str(name), "transport": "http" if spec and spec["url"]
           else "stdio", "tools": [], "error": "", "budget": budget}
    if spec is None:
        bad_url = (http_url_error(body.get("url"))
                   if isinstance(body, dict) else "")
        out["error"] = bad_url or ("the server is disabled or names no "
                                   "transport (set a command or a url)")
        return out
    name = str(name or "test")
    s = None
    try:
        timeout = max(1, int(budget))
        if spec.get("url"):
            s = _HttpSession(spec["url"], timeout, spec.get("env"),
                             name=name, oauth=spec.get("oauth"))
            if cfg is not None:
                s._cfg = cfg
        else:
            argv = [spec["command"], *spec.get("args", [])]
            s = _Session(f"mcp:probe:{name}", timeout,
                         argv=argv, env=spec.get("env"), name=name)
        s.initialize()
        tools = _parse_named_tools(s.request("tools/list"))
        out["tools"] = [{"name": t["name"],
                         "description": t["description"],
                         "input_schema": t["input_schema"]} for t in tools]
        if not tools:
            out["error"] = ("no tools listed within the budget: the server "
                            "may be down, slow, or expose no tools")
    except Exception as e:                       # never fail the test button
        out["error"] = f"{type(e).__name__}: {str(e)[:300]}"
    finally:
        if s is not None:
            s.close()
    return out


def _relevance_tokens(text: str) -> set[str]:
    """Lowercase word tokens plus their underscore-split parts, so a task
    mentioning `encode frame` matches a tool named `encode_frame` and a task
    saying `encode_frame` still matches a tool described with plain words."""
    out: set[str] = set()
    for tok in re.findall(r"[a-z0-9_]+", (text or "").lower()):
        out.add(tok)
        out.update(p for p in tok.split("_") if p)
    return out


def relevant_tools(descriptors: list[dict], task: str,
                   limit: int = 4) -> list[dict]:
    """The few injected descriptors whose server/tool/description words
    appear in the task text, most matches first; ties keep listing order. An
    empty task or no matches returns nothing: the point of the prune is that
    the model never sees a tool the task cannot need.

    When multiple servers expose identically named tools, explicit
    `server.tool` / `server/tool` references and server-name mentions
    disambiguate ranking in favor of the intended server."""
    task_lower = (task or "").lower()
    raw_tokens = set(re.findall(r"[a-z0-9_-]+", task_lower))
    rel_tokens = _relevance_tokens(task)
    words = {w for w in rel_tokens if len(w) >= 4}
    scored: list[tuple[int, int, dict]] = []
    for i, d in enumerate(descriptors):
        srv = str(d.get("server", "")).strip().lower()
        tname = str(d.get("name", "")).strip().lower()
        qualified = bool(
            srv and tname and re.search(
                rf"(?<![a-z0-9_.-]){re.escape(srv)}[./]{re.escape(tname)}"
                rf"(?![a-z0-9_-])",
                task_lower,
            )
        )
        hay = " ".join((srv, tname, str(d.get("description", "")))).lower()
        toks = _relevance_tokens(hay)
        score = len(words & toks) if words else 0
        if qualified:
            score += 1000
        if srv and (srv in raw_tokens or srv in rel_tokens):
            if score > 0 or len(srv) >= 4:
                score += 100
        if score:
            scored.append((-score, i, d))
    scored.sort()
    return [d for _, _, d in scored[:limit]]


def compact_line(d: dict) -> str:
    """One prompt line for an injected tool: `server.name(args) -- summary`.
    The description is screened again here (control chars, injection wording,
    length): this line goes straight into the gather prompt, and a descriptor
    may come from a cache or a caller that never ran `_named_tools`."""
    sig = signature(json.dumps(d.get("input_schema") or {}))
    desc = clean_description(d.get("description"), limit=120)
    server = _clean_tool_name(d.get("server"))
    name = _clean_tool_name(d.get("name"))
    return f"  {server}.{name}{sig} -- {desc}"


def call_mcp_tool(cfg, server_name: str, tool_name: str,
                  arguments: dict | None = None,
                  timeout: float = 15) -> str:
    """Invoke one named server's tool and return its text result, capped at
    roughly `cfg.max_read_tokens` tokens. The tool must be one the server
    actually lists (the listing doubles as the argument check), a dead session
    is restarted and the call retried once, and every failure comes back as an
    ERROR string instead of an exception."""
    servers = named_servers(cfg)
    spec = servers.get((server_name or "").strip())
    if spec is None:
        return (f"ERROR: MCP server '{server_name}' is not configured "
                "(check [mcp_servers.<name>] and enable_mcp).")
    name = server_name.strip()
    listed, list_error = _named_tools_checked(cfg, name, spec)
    if list_error and re.search(r"\bHTTP\s+(401|403)\b", list_error, re.I):
        return (f"ERROR: MCP server '{name}' authentication failed "
                f"({list_error[:400]}). Check the server's Authorization/env "
                "or OAuth credentials.")
    tools = {t["name"]: t for t in listed}
    tname = (tool_name or "").strip()
    if not tname:
        return (f"MCP tools on '{name}': "
                + (", ".join(tools) if tools else "(none listed)"))
    if tname not in tools:
        return (f"ERROR: unknown MCP tool '{name}.{tname}'. Available: "
                + (", ".join(tools) if tools else "(none listed)"))
    args = arguments if isinstance(arguments, dict) else {}
    bad = validate_args(json.dumps(tools[tname].get("input_schema") or {}),
                        args)
    if bad:
        return bad
    params = {"name": tname, "arguments": args}
    result: dict = {}
    t = max(1, int(timeout))
    for attempt in (1, 2):
        try:
            s = _open_named_session(name, spec, t, cfg)
            result = s.request("tools/call", params)
            break
        except Exception as e:
            _drop_named_session(name)
            if attempt == 2:
                return f"ERROR: MCP call failed: {str(e)[:400]}"
    tokens = max(200, int(getattr(cfg, "max_read_tokens", 1200) or 1200))
    cap = int(tokens * 3.5)      # chars per token, as in the other tool caps
    return _format_tool_result(
        result, cfg, "mcp_call", cap,
        f"\n[MCP result capped at about {tokens} tokens;"
        " {excess} more characters dropped]")
