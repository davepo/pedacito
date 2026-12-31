"""Agent Client Protocol (ACP) bridge over stdin/stdout.

ACP is JSON-RPC 2.0 for editors and agent hosts: the client asks the agent to
create a session, then sends prompts whose content blocks (text, `@file`
resources, images) stream back as ``session/update`` notifications. This module
is a *translation layer only*: every task runs through the exact same
``rpc.RpcServer`` used by ``pedacito rpc`` - same warm index, same permission
broker, same steering/cancel machinery, same result summary - so the two
transports can never drift apart.

Wire shape (one JSON object per line; stdout carries nothing else)::

    client -> agent   {"jsonrpc":"2.0","id":1,"method":"initialize","params":{...}}
    agent  -> client   {"jsonrpc":"2.0","id":1,"result":{...}}
    client -> agent   {"jsonrpc":"2.0","id":2,"method":"session/new",
                       "params":{"cwd":"/project"}}
    client -> agent   {"jsonrpc":"2.0","id":3,"method":"session/prompt",
                       "params":{"sessionId":"...","prompt":[
                         {"type":"text","text":"fix the retry"},
                         {"type":"resource","uri":"file:///project/a.py"},
                         {"type":"image","data":"<base64>","mimeType":"image/png"}]}}
    agent  -> client   {"jsonrpc":"2.0","method":"session/update",
                        "params":{"sessionId":"...","update":{
                          "sessionUpdate":"tool_call", ...}}}
    agent  -> client   {"jsonrpc":"2.0","id":"acp-perm-1",
                        "method":"session/request_permission","params":{...}}
    client -> agent   {"jsonrpc":"2.0","id":"acp-perm-1",
                       "result":{"outcome":{"outcome":"selected",
                                            "optionId":"allow_once"}}}
    agent  -> client   {"jsonrpc":"2.0","id":3,"result":{"stopReason":"end_turn"}}

Design notes:

* The bridge owns stdin and feeds RPC requests into a queue-backed stream;
  ``RpcServer.serve()`` remains the one dispatcher, worker-thread manager and
  permission broker. Nothing about task execution is reimplemented here.
* A prompt runs on a watcher thread so the read loop stays free for
  ``session/cancel`` and permission responses while a task is in flight.
* ``session/request_permission`` is the bidirectional half: the RPC broker's
  ``permission_request`` frame becomes a JSON-RPC *request* to the client, and
  the client's response is turned back into ``permission_reply``. A timeout or
  cancel still denies in the safe direction, exactly like the GUI.
* Human diagnostics go to stderr; EOF closes stdin, drains the active worker
  and exits 0 without leaving a pipe wait behind on Windows.
"""
from __future__ import annotations

import json
import re
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Optional, TextIO

from . import __version__
from . import rpc, safety, security, session_ctx

JSONRPC = "2.0"
PROTOCOL_VERSION = 1

#: ACP option ids the bridge offers, mapped to the RPC broker's vocabulary.
PERMISSION_OPTIONS = (
    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
    {"optionId": "allow_always", "name": "Always allow", "kind": "allow_always"},
    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
)

#: Cap on one embedded file so a 100 MB log cannot be pasted into a prompt.
MAX_RESOURCE_CHARS = 60_000
MAX_IMAGES = 4

# `@src/a.py` mentions inside a text block (same convention the engine's
# own gather phase understands). A capture without an extension is harmless:
# it only hydrates when the token names an existing project file.
_MENTION_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9_./\\-]+)")

_TRAILING = ".,:;!?)]}'\""


class AcpError(Exception):
    """A JSON-RPC error with a protocol code (invalid params, unknown method)."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)
        self.data = data


class _Prompt:
    """One in-flight ``session/prompt`` request."""

    __slots__ = ("jsonrpc_id", "session_id", "rpc_id", "event", "frame",
                 "streamed", "streamed_text", "task", "last_result_before",
                 "generation", "finished", "cancelled", "terminal_received")

    def __init__(self, jsonrpc_id: Any, session_id: str, rpc_id: str,
                 generation: int = 0):
        self.jsonrpc_id = jsonrpc_id
        self.session_id = session_id
        self.rpc_id = rpc_id
        self.generation = int(generation)
        self.event = threading.Event()
        self.frame: Optional[dict] = None
        self.streamed = False
        self.streamed_text = ""
        self.task = ""
        self.last_result_before = None
        self.finished = False
        self.cancelled = False
        self.terminal_received = False


class AcpOut(rpc.RpcOut):
    """An ``RpcOut`` that translates RPC frames into ACP notifications.

    Reuses the base class's line buffering, JSON validation, result counting
    and close semantics; only the final ``emit`` step changes. Engine events
    arrive through ``write()`` (the EventLog tee), terminal frames through
    ``emit()`` - both land in ``AcpServer._on_frame``.
    """

    def __init__(self, bridge: "AcpServer", real_out: TextIO):
        super().__init__(real_out, lambda: None)
        self._bridge = bridge

    def emit(self, obj: dict) -> None:  # noqa: D401 - interface method
        self._bridge._on_frame(obj)


class AcpServer:
    """JSON-RPC 2.0 ACP front end wrapping one warm ``rpc.RpcServer``."""

    def __init__(
        self,
        server: rpc.RpcServer,
        *,
        project_root: Optional[Path] = None,
        input_stream: Optional[TextIO] = None,
        output_stream: Optional[TextIO] = None,
        set_profile: Optional[Callable[[str], Any]] = None,
        set_execution_mode: Optional[Callable[[str], Any]] = None,
        on_images: Optional[Callable[[list], None]] = None,
        version: str = __version__,
        base_cfg: Any = None,
        get_last_result: Optional[Callable[[], Any]] = None,
    ):
        self.server = server
        self._in = input_stream if input_stream is not None else sys.stdin
        self._out = output_stream if output_stream is not None else sys.stdout
        self.version = str(version)
        self._base_cfg = base_cfg
        self._get_last_result = get_last_result
        self.project_root = (Path(project_root).expanduser().resolve()
                             if project_root is not None else None)
        self._set_profile = set_profile
        self._set_execution_mode = set_execution_mode
        self._on_images = on_images

        self.out = AcpOut(self, self._out)
        server.out = self.out

        self._write_lock = threading.Lock()
        self._closed = False
        self._lock = threading.RLock()
        self._sessions: dict[str, dict] = {}
        self._prompts: dict[str, _Prompt] = {}
        self._active: Optional[_Prompt] = None
        self._last_session: str = ""
        self._pending_perms: dict[str, tuple] = {}
        self._perm_seq = 0
        self._req_seq = 0
        self._generation = 0
        self._watchers: list[threading.Thread] = []
        self._prev_permission_hook = None
        self._initialized = False

    # ------------------------------------------------------------------ #
    # output
    # ------------------------------------------------------------------ #
    @property
    def closed(self) -> bool:
        return self._closed

    def _write(self, obj: dict) -> None:
        """Serialize exactly one JSON-RPC frame, atomically."""
        try:
            line = json.dumps(obj, ensure_ascii=False, default=str) + "\n"
        except (TypeError, ValueError):
            return
        with self._write_lock:
            if self._closed:
                return
            try:
                self._out.write(line)
                self._out.flush()
            except (ValueError, OSError):
                self._closed = True
                self.out.close()

    def _notify(self, method: str, params: dict) -> None:
        self._write({"jsonrpc": JSONRPC, "method": method, "params": params})

    def _respond(self, req_id: Any, result: Any) -> None:
        self._write({"jsonrpc": JSONRPC, "id": req_id, "result": result})

    def _fail(self, req_id: Any, code: int, message: str,
              data: Any = None) -> None:
        err: dict = {"code": int(code), "message": str(message)}
        if data is not None:
            err["data"] = data
        self._write({"jsonrpc": JSONRPC, "id": req_id, "error": err})

    def _session_update(self, session_id: str, update: dict) -> None:
        self._notify("session/update",
                     {"sessionId": session_id, "update": update})

    # ------------------------------------------------------------------ #
    # ACP capabilities
    # ------------------------------------------------------------------ #
    def _initialize(self, params: dict) -> dict:
        from . import instance_paths as _instance_paths
        try:
            _instance_paths.check_requested_instance(
                params.get("instance", params.get("pedacitoInstance")),
                source="acp initialize")
        except _instance_paths.instances.InstanceError as exc:
            raise AcpError(-32002, str(exc)) from exc
        self._initialized = True
        ident = _instance_paths.current_identity()
        runtime_meta = {
            "core": "python",
            "offlinePython": True,
            "nodeOptional": True,
            "typescriptOptional": True,
            "editorNeutral": True,
            "protocol": "acp",
        }
        pedacito_meta = {
            "protocolVersion": rpc.PROTOCOL_VERSION,
            "capabilities": dict(rpc.CAPABILITIES),
            "instance": _instance_paths.identity_payload(ident),
            "editorNeutral": True,
            "runtime": dict(runtime_meta),
            "session": {
                "tree": True,
                "fork": True,
                "rewind": True,
                "list": True,
                "diffPreview": True,
                "maxDiffBytes": 64 * 1024,
            },
        }
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "agentInfo": {"name": "pedacito", "version": self.version},
            "agentCapabilities": {
                "loadSession": False,
                "promptCapabilities": {
                    "text": True,
                    "resources": True,
                    "embeddedContext": True,
                    "image": True,
                    "audio": False,
                },
                "mcpCapabilities": {"http": False, "sse": False},
                "streaming": True,
                "permissionRequests": True,
                "experimental": {"pedacito": pedacito_meta},
            },
            "_meta": {
                "pedacitoProtocolVersion": rpc.PROTOCOL_VERSION,
                "capabilities": dict(rpc.CAPABILITIES),
                "instance": _instance_paths.identity_payload(ident),
                "instanceName": ident.name,
                "editorNeutral": True,
                "runtime": dict(runtime_meta),
            },
        }

    # ------------------------------------------------------------------ #
    # sessions
    # ------------------------------------------------------------------ #
    def _session_new(self, params: dict) -> dict:
        from . import instance_paths as _instance_paths
        try:
            _instance_paths.check_requested_instance(
                params.get("instance", params.get("pedacitoInstance")),
                source="acp session/new")
        except _instance_paths.instances.InstanceError as exc:
            raise AcpError(-32002, str(exc)) from exc
        cwd = params.get("cwd") or params.get("project")
        root = self.project_root
        if cwd:
            try:
                candidate = Path(str(cwd)).expanduser().resolve()
            except OSError as exc:
                raise AcpError(-32602, f"invalid cwd {cwd!r}: {exc}") from exc
            if not candidate.is_dir():
                raise AcpError(-32602, f"cwd is not a directory: {cwd}")
            if root is not None and candidate != root:
                # One project per stdio process: even a directory nested in
                # the bound tree is a different project boundary here. Use
                # `pedacito daemon` for concurrent workspace sessions.
                raise AcpError(
                    -32002,
                    f"this agent is bound to {root} and speaks one "
                    f"project per process; {candidate} is a different "
                    "workspace. Use `pedacito daemon` (multiple workspace "
                    "sessions) or start another `pedacito acp` process for "
                    "that project")
            root = candidate
        if root is None:
            root = Path.cwd().resolve()

        profile = str(params.get("profile") or "").strip()
        from .loop.modes import resolve_loop_override
        canonical_mode = params.get("execution_mode")
        if canonical_mode is None or (
                isinstance(canonical_mode, str)
                and not canonical_mode.strip()):
            canonical_mode = params.get("executionMode")
        mode, mode_error = resolve_loop_override(
            execution_mode=canonical_mode, loop=params.get("loop"))
        if mode_error:
            raise AcpError(-32602, mode_error)

        sid = uuid.uuid4().hex
        ctx = self._new_session_context(sid, root, profile, mode)
        # Apply profile/mode only to THIS session's cloned cfg. The callback
        # runs inside the session context so `pedacito acp` can resolve a
        # profile without touching another session's (or process-global) cfg.
        # When a base cfg was supplied the clone is authoritative and the
        # legacy callback is not invoked at all: a caller-owned callback can
        # never mutate the shared config.
        if self._base_cfg is None:
            with session_ctx.use_session(ctx):
                if profile:
                    self._apply_profile(profile)
                if mode:
                    self._apply_execution_mode(mode)
        elif profile and ctx.cfg is not None:
            profiles = getattr(ctx.cfg, "profiles", {}) or {}
            if profiles and profile not in profiles:
                have = ", ".join(sorted(profiles)) or "none"
                raise AcpError(
                    -32602, f"unknown profile {profile!r}; available: {have}")
        if ctx.cfg is not None:
            try:
                if profile:
                    ctx.cfg.active_profile = profile
                if mode:
                    ctx.cfg.execution_mode = mode
            except Exception:
                pass
        from . import policy as policy_mod
        with self._lock:
            self._sessions[sid] = {
                "id": sid,
                "root": root,
                "profile": profile or None,
                "execution_mode": mode or None,
                "ctx": ctx,
                "session_ctx": ctx,
                "cfg": ctx.cfg,
                "policy": ctx.policy,
                "policy_fingerprint": policy_mod.policy_fingerprint(
                    ctx.cfg, root),
                "permission_broker": ctx.permission_broker,
                "event_bus": ctx.event_bus,
            }
            self._last_session = sid
        # Make an empty ACP session visible to session/list and session/tree
        # before its first model turn. The store closes before this request
        # returns so WAL handles do not leak on Windows.
        try:
            from . import session_store
            with session_store.SessionStore(root) as store:
                store.create_session(
                    session_id=sid, mode="acp",
                    title=str(params.get("title") or "")[:200])
        except Exception:
            pass
        result: dict = {"sessionId": sid, "_meta": {"pedacitoProtocolVersion":
                                                   rpc.PROTOCOL_VERSION}}
        # Optional resume: return the prior session's redacted lineage so a
        # client can seed a continuation, without mutating the new session.
        resume_ref = str(params.get("resume")
                         or params.get("resumeSessionId") or "").strip()
        if resume_ref:
            from . import session_store
            try:
                with session_store.SessionStore(root) as store:
                    prior = store.get_session(resume_ref)
                    if prior is not None:
                        result["resume"] = store.handoff_payload(
                            prior.session_id, target_mode="task")
            except Exception:
                pass
        return result

    def _new_session_context(self, sid: str, root: Path, profile: str,
                             mode: str) -> session_ctx.SessionContext:
        """Build one session's isolated runtime state (cloned cfg + services)."""
        from . import events as events_mod
        from . import policy as policy_mod

        cfg = session_ctx.clone_config(self._base_cfg)
        if cfg is None:
            try:
                cfg = session_ctx.clone_config(
                    getattr(self.server, "_cfg", None))
            except Exception:
                cfg = None
        if cfg is None:
            try:
                from . import config as config_mod
                cfg = config_mod.Config()
            except Exception:
                cfg = None
        ctx = session_ctx.SessionContext(
            session_id=sid, root=root, cfg=cfg,
            idx=getattr(self.server, "_index", None),
            client=getattr(self.server, "_client", None),
            mode="acp",
        )
        log = None
        try:
            log = events_mod.get(root, cfg)
            if not hasattr(log, "_emit_direct"):
                log = getattr(log, "_log", None)
        except Exception:
            log = None
        ctx.event_bus = events_mod.SessionEventBus(sid, sink=log)
        # WP-9009: the ACP bridge routes gated tool calls through the RPC
        # permission broker (`server._permission_request`), which ACP translates
        # into `session/request_permission`. The session must NOT carry its own
        # `SessionPermissionBroker` here -- `security.request_permission` checks
        # `current_session().permission_broker` FIRST, so a broker on this
        # context would swallow every prompt and never reach the RPC broker.
        if cfg is not None:
            ctx.policy = policy_mod.PolicyEngine(
                cfg, root=root, event_bus=ctx.event_bus,
                budget_ledger=ctx.budget_ledger)
        if profile and cfg is not None:
            profiles = getattr(cfg, "profiles", {}) or {}
            entry = profiles.get(profile) if isinstance(profiles, dict) else None
            if isinstance(entry, dict):
                for key, value in entry.items():
                    if hasattr(cfg, key):
                        try:
                            setattr(cfg, key, value)
                        except Exception:
                            pass
            try:
                cfg.active_profile = profile
            except Exception:
                pass
        if mode and cfg is not None:
            try:
                cfg.execution_mode = mode
            except Exception:
                pass
        return ctx

    def _apply_profile(self, profile: str) -> None:
        if self._set_profile is None:
            return
        try:
            self._set_profile(profile)
        except SystemExit as exc:
            raise AcpError(-32602, f"unknown profile {profile!r}: {exc}") from exc
        except (ValueError, KeyError, OSError, RuntimeError) as exc:
            raise AcpError(-32602, f"cannot use profile {profile!r}: {exc}") from exc

    def _apply_execution_mode(self, mode: str) -> None:
        from .loop.modes import resolve_loop_override
        mode, mode_error = resolve_loop_override(execution_mode=mode)
        if mode_error:
            raise AcpError(-32602, mode_error)
        if self._set_execution_mode is None:
            return
        try:
            self._set_execution_mode(mode)
        except (ValueError, KeyError, OSError, RuntimeError) as exc:
            raise AcpError(-32602,
                           f"cannot use executionMode {mode!r}: {exc}") from exc

    def _session(self, params: dict) -> dict:
        sid = params.get("sessionId") or params.get("session_id") or ""
        session = self._sessions.get(str(sid))
        if session is None:
            raise AcpError(-32001, f"session not found: {sid!r}")
        return session

    @staticmethod
    def _redact_text(value: Any, *, limit: int = 4000) -> str:
        text = safety.redact(str(value or ""))
        text = security.redact_secrets_in_text(
            text, redact_acknowledged=True)
        return text[:limit]

    def _session_tree(self, params: dict) -> dict:
        session = self._session(params)
        from . import session_store
        sid = str(session["id"])
        with session_store.SessionStore(session["root"]) as store:
            record = store.get_session(sid)
            if record is None:
                record = store.create_session(session_id=sid, mode="acp")
            branches = store.list_branches(sid)
            turns: dict[str, Any] = {}
            turn_order: dict[str, int] = {}
            for branch in branches:
                for turn in store.lineage(sid, branch_name=branch.branch_name):
                    if turn.turn_id in turns:
                        continue
                    turn_order[turn.turn_id] = len(turn_order)
                    parent_turn_id = str(turn.parent_turn_id or "").strip()
                    turns[turn.turn_id] = {
                        "turnId": self._redact_text(turn.turn_id, limit=200),
                        "parentTurnId": self._redact_text(
                            parent_turn_id, limit=200)
                        if parent_turn_id and parent_turn_id.casefold() != "none"
                        else None,
                        "branchName": self._redact_text(
                            turn.branch_name, limit=200),
                        "role": self._redact_text(turn.role, limit=40),
                        "content": self._redact_text(turn.content, limit=4000),
                        "checkpointId": self._redact_text(
                            turn.checkpoint_id, limit=200)
                        if turn.checkpoint_id else None,
                        "createdAt": turn.created_at,
                    }
            branch_rows = [{
                "branchName": self._redact_text(b.branch_name, limit=200),
                "headTurnId": self._redact_text(b.head_turn_id, limit=200)
                if b.head_turn_id else None,
                "parentBranch": self._redact_text(
                    b.parent_branch, limit=200) if b.parent_branch else None,
                "forkTurnId": self._redact_text(
                    b.fork_turn_id, limit=200) if b.fork_turn_id else None,
                "summary": self._redact_text(b.summary, limit=1000),
            } for b in branches]
            ordered_turns = [
                turns[tid] for tid in sorted(
                    turns,
                    key=lambda tid: (turns[tid]["createdAt"], turn_order[tid]),
                )
            ]
            return {
                "sessionId": sid,
                "branches": branch_rows,
                "turns": ordered_turns[:2000],
                "activeBranch": self._redact_text(
                    record.active_branch, limit=200),
                "headTurnId": self._redact_text(
                    record.head_turn_id, limit=200)
                if record.head_turn_id else None,
            }

    def _session_fork(self, params: dict) -> dict:
        session = self._session(params)
        name = str(params.get("branchName") or "").strip()
        if not name:
            raise AcpError(-32602, "branchName must be a non-empty string")
        from_turn = str(params.get("fromTurnId") or "").strip() or None
        from . import session_store
        with session_store.SessionStore(session["root"]) as store:
            sid = str(session["id"])
            if store.get_session(sid) is None:
                store.create_session(session_id=sid, mode="acp")
            try:
                if any(branch.branch_name == name
                       for branch in store.list_branches(sid)):
                    raise ValueError(f"branch already exists: {name!r}")
                branch = store.fork_branch(
                    sid, name, from_turn_id=from_turn)
                store.switch_branch(sid, branch.branch_name)
            except (ValueError, OSError) as exc:
                raise AcpError(-32602, str(exc)) from exc
            return {
                "branchName": self._redact_text(branch.branch_name, limit=200),
                "headTurnId": branch.head_turn_id,
            }

    def _session_rewind(self, params: dict) -> dict:
        session = self._session(params)
        turn_id = str(params.get("turnId") or "").strip()
        if not turn_id:
            raise AcpError(-32602, "turnId must be a non-empty string")
        from . import session_store
        with session_store.SessionStore(session["root"]) as store:
            try:
                result = store.rewind(
                    str(session["id"]), turn_id,
                    restore_files=params.get("restoreFiles", True) is not False)
            except (ValueError, OSError) as exc:
                raise AcpError(-32602, str(exc)) from exc
            return {
                "ok": bool(result.ok),
                "checkpointId": self._redact_text(
                    result.checkpoint_id, limit=200)
                if result.checkpoint_id else None,
                "restoredFiles": [
                    self._redact_text(name, limit=1000)
                    for name in (getattr(result, "restored_files", ()) or [])
                ],
            }

    def _session_list(self, params: dict) -> dict:
        active = self._sessions.get(self._last_session)
        root = (self.project_root or
                (Path(active["root"]) if active else Path.cwd().resolve()))
        from . import session_store
        try:
            limit = min(100, max(1, int(params.get("limit", 100) or 100)))
        except (TypeError, ValueError):
            raise AcpError(-32602, "limit must be an integer")
        with session_store.SessionStore(root) as store:
            records = store.list_sessions(
                limit=limit,
                include_archived=bool(params.get("includeArchived", False)))
            sessions = [{
                "sessionId": self._redact_text(record.session_id, limit=200),
                "title": self._redact_text(record.title, limit=500),
                "mode": self._redact_text(record.mode, limit=40),
                "activeBranch": self._redact_text(
                    record.active_branch, limit=200),
                "headTurnId": self._redact_text(
                    record.head_turn_id, limit=200)
                if record.head_turn_id else None,
                "createdAt": record.created_at,
                "updatedAt": record.updated_at,
                "pinned": bool(record.pinned),
                "archived": bool(record.archived),
            } for record in records]
            return {"sessions": sessions}

    def _emit_diff_previews(self, prompt: _Prompt) -> None:
        """Emit bounded, redacted inline diffs for the just-finished task."""
        if self._get_last_result is None:
            return
        try:
            task_result = self._get_last_result()
        except Exception:
            return
        if task_result is None or task_result is prompt.last_result_before:
            return
        results = getattr(task_result, "results", None)
        if not isinstance(results, (list, tuple)):
            return
        for edit in results:
            file_name = self._redact_text(
                getattr(edit, "file", "") or getattr(edit, "path", ""),
                limit=1000)
            diff = str(getattr(edit, "diff", "") or "")
            if not file_name or not diff:
                continue
            diff = safety.redact(diff)
            diff = security.redact_secrets_in_text(
                diff, redact_acknowledged=True)
            if security.scan_text_for_secrets(diff):
                continue
            data = diff.encode("utf-8", errors="replace")
            if len(data) > 64 * 1024:
                suffix = "\n[diff preview truncated at 64 KiB]\n"
                data = data[:64 * 1024 - len(suffix.encode("ascii"))]
                while data:
                    try:
                        diff = data.decode("utf-8") + suffix
                        break
                    except UnicodeDecodeError:
                        data = data[:-1]
            hunks = len(re.findall(r"^@@", diff, flags=re.MULTILINE))
            self._session_update(prompt.session_id, {
                "sessionUpdate": "diff_preview",
                "file": file_name,
                "unifiedDiff": diff,
                "hunks": hunks,
                "applied": bool(getattr(task_result, "applied", False)
                                and getattr(edit, "ok", False)),
            })

    # ------------------------------------------------------------------ #
    # prompt content
    # ------------------------------------------------------------------ #
    def _build_prompt(self, root: Path, blocks: Any) -> tuple[str, list]:
        if isinstance(blocks, str):
            blocks = [{"type": "text", "text": blocks}]
        if not isinstance(blocks, list) or not blocks:
            raise AcpError(-32602,
                           "params.prompt must be a non-empty array of "
                           "content blocks")
        texts: list[str] = []
        images: list[dict] = []
        for block in blocks:
            if not isinstance(block, dict):
                raise AcpError(-32602, "each prompt content block must be an "
                                       "object")
            kind = str(block.get("type") or "text")
            if kind == "text":
                text = block.get("text")
                if not isinstance(text, str):
                    raise AcpError(-32602, "text content block needs a "
                                           "string 'text'")
                # Hydrate @mentions on the caller's own text only; an
                # embedded resource's body must not pull in further files.
                texts.append(self._hydrate_mentions(root, text))
            elif kind in ("resource", "resource_link"):
                texts.append(self._resource_block(root, block))
            elif kind == "image":
                images.append(self._image_block(block, len(images) + 1))
            else:
                raise AcpError(-32602,
                               f"unsupported content block type {kind!r}")
        if len(images) > MAX_IMAGES:
            raise AcpError(-32602,
                           f"too many image blocks ({len(images)}; max {MAX_IMAGES})")
        text = "\n\n".join(t for t in texts if t).strip()
        return text, images

    def _resource_block(self, root: Path, block: dict) -> str:
        resource = block.get("resource")
        if not isinstance(resource, dict):
            resource = block
        raw_path = (resource.get("path") or block.get("path")
                    or resource.get("uri") or block.get("uri") or "")
        embedded = resource.get("text") if "text" in resource else None
        if not raw_path:
            if isinstance(embedded, str):
                return embedded[:MAX_RESOURCE_CHARS]
            raise AcpError(-32602, "resource block needs a path or uri")
        rel, body = self._read_resource(root, raw_path, embedded)
        return f"[file: {rel}]\n{body}"

    def _read_resource(self, root: Path, raw_path: Any,
                       embedded: Any = None) -> tuple[str, str]:
        target = _uri_to_path(raw_path)
        if embedded is None:
            try:
                path = security.resolve_safe_path(root, target)
            except security.SecurityError as exc:
                raise AcpError(-32602, str(exc)) from exc
            except OSError as exc:
                raise AcpError(-32602, f"cannot read {target!r}: {exc}") from exc
            if security.is_sensitive_path(path):
                # ARCH-07: a resolved (symlink-followed) sensitive file must
                # never be embedded in a prompt, even via @mention.
                raise AcpError(-32602,
                               f"refusing to read sensitive file: {target}")
            if not path.is_file():
                raise AcpError(-32602, f"resource not found: {target}")
            try:
                body = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                raise AcpError(-32602, f"cannot read {target!r}: {exc}") from exc
        else:
            if not isinstance(embedded, str):
                raise AcpError(-32602, "resource 'text' must be a string")
            try:
                path = security.resolve_safe_path(root, target)
                rel = path.relative_to(root).as_posix()
            except (security.SecurityError, OSError, ValueError) as exc:
                raise AcpError(-32602, str(exc)) from exc
            if security.is_sensitive_path(path):
                raise AcpError(-32602,
                               f"refusing to read sensitive file: {target}")
            body = embedded
        body = body[:MAX_RESOURCE_CHARS]
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            rel = path.name
        return rel, body

    def _hydrate_mentions(self, root: Path, text: str) -> str:
        """Embed `@path` mentions the same safe way resource blocks are."""
        if not text or "@" not in text:
            return text
        seen: set[str] = set()
        additions: list[str] = []
        for match in _MENTION_RE.finditer(text):
            raw = match.group(1).rstrip(_TRAILING)
            if not raw or raw in seen:
                continue
            seen.add(raw)
            try:
                rel, body = self._read_resource(root, raw, embedded=None)
            except AcpError:
                # A mention that is not a readable project file is left for
                # the engine's own @mention parser (which reports it in-turn).
                continue
            additions.append(f"[file: {rel}]\n{body}")
        if not additions:
            return text
        return text + "\n\n" + "\n\n".join(additions)

    @staticmethod
    def _image_block(block: dict, n: int) -> dict:
        data = block.get("data")
        mime = str(block.get("mimeType") or block.get("mime")
                   or "image/png").strip()
        if not isinstance(data, str) or not data.strip():
            raise AcpError(-32602, "image content block needs base64 'data'")
        from . import imagegen
        try:
            return imagegen.normalize_image_attachment({
                "name": f"acp-image-{n}",
                "mime": mime,
                "data_b64": data,
            })
        except (ValueError, TypeError) as exc:
            raise AcpError(-32602, f"invalid image block: {exc}") from exc

    def _clear_grants(self, session: dict | None = None, *,
                      include_session: bool = False) -> None:
        """W074: clear run-scoped (or session-scoped on policy narrowing) grants."""
        srv = self.server
        mu = getattr(srv, "_mu", None)
        if mu is not None:
            with mu:
                if hasattr(srv, "_run_allowed"):
                    srv._run_allowed.clear()
                if include_session:
                    if hasattr(srv, "_allowed"):
                        srv._allowed.clear()
                    if hasattr(srv, "_local_service_ports"):
                        srv._local_service_ports.clear()
        if session is not None:
            ctx = session.get("ctx") or session.get("session_ctx")
            broker = getattr(ctx, "permission_broker", None) if ctx else None
            if broker is not None:
                fn = getattr(
                    broker,
                    "clear_session_grants" if include_session
                    else "clear_run_grants",
                    None,
                )
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass

    def _revalidate_session_policy_and_grants(self, session: dict | None) -> None:
        """W074: reload managed/project policy and expire session grants on change."""
        if session is None:
            return
        from . import policy as policy_mod
        ctx = session.get("ctx") or session.get("session_ctx")
        cfg = session.get("cfg") or (getattr(ctx, "cfg", None) if ctx else None)
        root = session.get("root") or (getattr(ctx, "root", None) if ctx else None)
        pol = (getattr(ctx, "policy", None) if ctx else None) or session.get("policy")
        changed = False
        if pol is not None and hasattr(pol, "revalidate"):
            try:
                changed = bool(pol.revalidate())
            except Exception:
                pass
        elif cfg is not None:
            try:
                pol = policy_mod.PolicyEngine(
                    cfg, root=root,
                    event_bus=getattr(ctx, "event_bus", None) if ctx else None,
                    budget_ledger=getattr(ctx, "budget_ledger", None) if ctx else None)
                if ctx is not None:
                    ctx.policy = pol
                session["policy"] = pol
            except Exception:
                pol = None
        new_fp = policy_mod.policy_fingerprint(cfg, root)
        prev_fp = session.get("policy_fingerprint")
        if prev_fp is not None and new_fp != prev_fp:
            changed = True
        session["policy_fingerprint"] = new_fp
        if changed:
            self._clear_grants(session, include_session=True)

    # ------------------------------------------------------------------ #
    # prompt lifecycle
    # ------------------------------------------------------------------ #
    def _prompt(self, req_id: Any, params: dict) -> None:
        """Start a prompt on a watcher thread; the response is sent later."""
        session = self._session(params)
        self._revalidate_session_policy_and_grants(session)
        root = session["root"]
        text, images = self._build_prompt(root, params.get("prompt"))
        if not text.strip():
            raise AcpError(-32602, "prompt is empty")
        if self._on_images is not None:
            try:
                self._on_images(images)
            except Exception as exc:       # a transport bug must not deadlock
                raise AcpError(-32602,
                               f"cannot attach images: {exc}") from exc
        with self._lock:
            self._req_seq += 1
            rpc_id = f"acp-{session['id'][:8]}-{self._req_seq}"
            prompt = _Prompt(req_id, session["id"], rpc_id,
                             generation=self._generation)
            prompt.task = text
            if self._get_last_result is not None:
                try:
                    prompt.last_result_before = self._get_last_result()
                except Exception:
                    prompt.last_result_before = None
            self._prompts[rpc_id] = prompt
            if self._active is None:
                # A new active prompt gets a fresh generation; a busy-refused
                # sibling never invalidates the active prompt's permissions.
                self._generation += 1
                prompt.generation = self._generation
                self._active = prompt
        msg = {
            "id": rpc_id,
            "method": "ask",
            "params": {
                "task": text,
                "apply": rpc._flag(params.get("apply"), default=False),
                "plan": params.get("plan"),
                "events": True,
            },
        }
        # WP-9009 (ARCH-21): bind the session context while the task is launched
        # so the RPC worker thread (spawned via `spawn_thread_with_context`)
        # inherits the correct SessionContext -- `set_mode`/policy/taint/scoping
        # then resolve against THIS session, never a sibling or the process.
        ctx = session.get("ctx") or session.get("session_ctx")
        try:
            if ctx is not None:
                with session_ctx.use_session(ctx):
                    frame = self.server.dispatch(msg)
            else:
                frame = self.server.dispatch(msg)
        except Exception as exc:           # dispatcher bug != dead session
            frame = {"kind": "rpc_response", "ok": False,
                     "error": f"internal error: {exc!r}"}
        if frame is not None:
            # Refused before launching (busy, missing task, ...). ACP still
            # answers with a stopReason the client can act on.
            prompt.frame = frame
            prompt.event.set()
            self._finish_prompt(prompt)
            return
        watcher = threading.Thread(
            target=self._prompt_worker, args=(prompt,),
            daemon=True, name="pedacito-acp-prompt")
        with self._lock:
            self._watchers.append(watcher)
        watcher.start()

    def _prompt_worker(self, prompt: _Prompt) -> None:
        prompt.event.wait()
        self._finish_prompt(prompt)

    def _persist_acp_turn(self, prompt: _Prompt, task: str, reply: str) -> None:
        """Best-effort mirror of one ACP turn into the SessionStore.

        Never raises: an ACP host must not have its protocol stream broken by
        a local store write.
        """
        from . import session_store
        try:
            session = self._sessions.get(prompt.session_id)
            root = session["root"] if session else None
            _cfg = None
            if session:
                _ctx = session.get("ctx") or session.get("session_ctx")
                _cfg = session.get("cfg")
                if _cfg is None and _ctx is not None:
                    _cfg = getattr(_ctx, "cfg", None)
            _model = str(getattr(_cfg, "model", "") or "")
            _profile = str(getattr(_cfg, "active_profile", "") or "")
            with session_store.SessionStore(root) as store:
                sid = prompt.session_id
                record = store.get_session(sid)
                if record is None:
                    first = (task.splitlines() or [""])[0][:200]
                    record = store.create_session(
                        session_id=sid, mode="acp", title=first,
                        metadata={"model": _model, "profile": _profile})
                if task:
                    store.append_turn(sid, "user", task,
                                      model=_model, profile=_profile)
                if reply:
                    store.append_turn(sid, "assistant", reply,
                                      model=_model, profile=_profile)
        except Exception:
            pass

    @staticmethod
    def _pending_matches(pending: Any, sid: str, generation: int,
                         rpc_id: str) -> bool:
        """True when a pending permission belongs to this prompt/generation."""
        if not isinstance(pending, tuple) or not pending:
            return False
        if len(pending) >= 4:
            _req, p_sid, p_gen, p_rpc = pending[0], pending[1], pending[2], pending[3]
            if str(p_sid) != str(sid):
                return False
            if str(p_rpc or ""):
                return str(p_rpc) == str(rpc_id)
            return int(p_gen) == int(generation)
        if len(pending) >= 2:
            return str(pending[1]) == str(sid)
        return False

    def _finish_prompt(self, prompt: _Prompt) -> None:
        # One terminal result per prompt request: duplicate terminal frames or
        # a second watcher/refusal path must never emit a second response.
        with self._lock:
            if prompt.finished:
                return
            prompt.finished = True
            prompt.terminal_received = True
            sid = prompt.session_id
            for rid, pending in list(self._pending_perms.items()):
                if self._pending_matches(pending, sid, prompt.generation,
                                         prompt.rpc_id):
                    self._pending_perms.pop(rid, None)
            self._prompts.pop(prompt.rpc_id, None)
            was_active = self._active is prompt
            if was_active:
                self._active = None
                self._last_session = sid
        self._clear_grants(
            self._sessions.get(prompt.session_id), include_session=False)
        frame = prompt.frame or {}
        stop, error = _stop_reason(frame)
        result = frame.get("result") if isinstance(frame.get("result"),
                                                   dict) else {}
        reply = ""
        if stop == "end_turn":
            if prompt.streamed:
                # WP-9009: the reply already went out as `agent_message_chunk`
                # deltas; persist the ACCUMULATED text so the SessionStore keeps
                # the full assistant turn instead of an empty one.
                reply = str(getattr(prompt, "streamed_text", "") or "")
            else:
                reply = str(result.get("reply") or "")
                if reply:
                    self._session_update(prompt.session_id, {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": reply},
                    })
        payload: dict = {"stopReason": stop}
        self._persist_acp_turn(prompt, prompt.task or "", reply)
        if stop == "end_turn":
            self._emit_diff_previews(prompt)
        meta: dict = {}
        if error:
            meta["error"] = error
        summary = {k: result.get(k) for k in
                   ("applied", "changed", "blockers", "cost", "steps",
                    "tests_ok", "session", "permission_timeout")
                   if k in result}
        if summary:
            meta["pedacito"] = summary
        if meta:
            payload["_meta"] = meta
        self._respond(prompt.jsonrpc_id, payload)

    def _cancel(self, req_id: Any, params: dict, *, notify: bool) -> None:
        sid = params.get("sessionId") or params.get("session_id")
        if sid:
            self._session(params)                # validate the session id
        elif not (self._active is not None or self._last_session):
            raise AcpError(-32001, "session not found: no active session")
        requested = str(
            params.get("requestId") or params.get("request_id")
            or params.get("turnId") or params.get("turn_id") or "").strip()
        frame = None
        active_present = False
        with self._lock:
            active = self._active
            active_present = active is not None
            # WP-9202: the RPC cancel is global to the one warm server. Only
            # dispatch it when the active prompt actually belongs to the
            # requesting ACP session (and optional request/turn id), so a
            # cancel addressed to an idle sibling session is a no-op rather
            # than killing another session's run.
            owns_active = False
            if active is not None:
                owns_active = (not sid
                               or str(sid) == str(active.session_id))
                if owns_active and requested:
                    owned = {str(active.jsonrpc_id), str(active.rpc_id)}
                    owns_active = requested in owned
            if owns_active:
                active.cancelled = True
                # Invalidate the prompt's permission generation and clear any
                # pending permission replies so a late client approval can
                # never be applied after cancel.
                self._generation += 1
                self._pending_perms.clear()
                frame = self.server.dispatch({
                    "id": f"acp-cancel-{uuid.uuid4().hex[:6]}",
                    "method": "cancel"})
        if not notify:
            if frame is None:
                result = {"cancelled": False, "active": active_present}
            else:
                result = (frame or {}).get("result") or {"cancelled": True}
            self._respond(req_id, result)

    # ------------------------------------------------------------------ #
    # frame translation (worker thread)
    # ------------------------------------------------------------------ #
    def _active_session_id(self) -> str:
        with self._lock:
            if self._active is not None:
                return self._active.session_id
            return self._last_session

    def _on_frame(self, frame: Any) -> None:
        try:
            self._translate(frame)
        except Exception as exc:           # telemetry must never break a task
            try:
                print(f"[acp:frame-error] {exc!r}", file=sys.stderr)
            except (ValueError, OSError):
                pass

    def _translate(self, frame: Any) -> None:
        if not isinstance(frame, dict):
            return
        kind = frame.get("kind")
        if kind == "permission_request":
            self._ask_permission(frame)
        elif kind == "step":
            self._tool_call(frame)
        elif kind == "llm_stream":
            self._stream_chunk(frame)
        elif kind == "plan_updated":
            self._plan_update(frame)
        elif kind == "rpc_response":
            sid = str(frame.get("id"))
            with self._lock:
                prompt = self._prompts.get(sid)
                if prompt is not None:
                    if (prompt.finished or prompt.terminal_received
                            or prompt.frame is not None):
                        # Duplicate/stale terminal frame: ignore; exactly one
                        # result is emitted per prompt request.
                        prompt = None
                    else:
                        prompt.terminal_received = True
                        prompt.frame = frame
            if prompt is not None:
                prompt.event.set()
        elif kind in ("rate_limit", "rate_limit_pause"):
            sid = self._active_session_id()
            self._clear_grants(
                self._sessions.get(sid) if sid else None,
                include_session=False)

    def _stream_chunk(self, frame: dict) -> None:
        with self._lock:
            prompt = self._active
        reasoning = str(frame.get("delta_reasoning") or "")
        content = str(frame.get("delta_content") or "")
        if not (reasoning or content):
            return
        sid = prompt.session_id if prompt is not None else self._active_session_id()
        if not sid:
            return
        if reasoning:
            self._session_update(sid, {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": reasoning},
            })
        if content:
            if prompt is not None:
                prompt.streamed = True
                prompt.streamed_text += content
            self._session_update(sid, {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": content},
            })

    def _tool_call(self, frame: dict) -> None:
        sid = self._active_session_id()
        if not sid:
            return
        step = frame.get("n")
        tool_id = f"step-{step}" if step is not None else \
            f"step-{uuid.uuid4().hex[:6]}"
        action = str(frame.get("action") or "tool")
        detail = str(frame.get("detail") or "")
        title = f"{action}: {detail}" if detail else action
        raw = {"action": action, "detail": detail, "step": step,
               "obs_chars": frame.get("obs_chars")}
        self._session_update(sid, {
            "sessionUpdate": "tool_call",
            "toolCallId": tool_id,
            "title": title,
            "kind": action,
            "status": "in_progress",
            "rawInput": raw,
        })
        self._session_update(sid, {
            "sessionUpdate": "tool_call_update",
            "toolCallId": tool_id,
            "title": title,
            "kind": action,
            "status": "completed",
            "rawOutput": {"obs_chars": frame.get("obs_chars")},
        })

    def _plan_update(self, frame: dict) -> None:
        sid = self._active_session_id()
        if not sid:
            return
        path = str(frame.get("path") or "")
        entries = []
        if path:
            try:
                for line in Path(path).read_text(
                        encoding="utf-8", errors="replace").splitlines():
                    text = line.strip()
                    if not text.startswith("- [") or len(text) < 6:
                        continue
                    mark = text[3:4].lower()
                    status = ("completed" if mark == "x" else
                              "failed" if mark in ("!", "-") else "pending")
                    entries.append({
                        "content": text[5:].strip(), "priority": "medium",
                        "status": status,
                    })
                if entries and all(e["status"] == "pending" for e in entries):
                    entries[0]["status"] = "in_progress"
            except OSError:
                entries = []
        if not entries:
            entries = [{"content": path or "plan updated",
                        "priority": "medium", "status": "in_progress"}]
        self._session_update(sid, {"sessionUpdate": "plan",
                                   "entries": entries})

    def _session_set_mode(self, req_id: Any, params: dict) -> dict | None:
        session = self._session(params)
        cfg = session.get("cfg")
        mode = str(params.get("mode") or "").strip().lower()
        if mode not in ("plan", "code"):
            raise AcpError(-32602, "mode must be 'plan' or 'code'")
        current = str(getattr(cfg, "permission_mode", "ask") or "ask")
        if cfg is not None:
            if mode == "plan":
                if current != "plan":
                    cfg._permission_mode_before_plan = current
                cfg.permission_mode = "plan"
            elif current == "plan":
                cfg.permission_mode = str(
                    getattr(cfg, "_permission_mode_before_plan", "") or "ask")
        # WP-9009: the session's PolicyEngine cached its `mode` at construction,
        # so flipping `cfg.permission_mode` alone left `ctx.policy` stale (a
        # "plan" ceiling the policy still read as "ask"). Rebind it so the
        # permission ceiling and the config stay in lockstep.
        ctx = session.get("ctx")
        if cfg is not None and ctx is not None:
            try:
                from . import policy as policy_mod
                rebuilt = policy_mod.PolicyEngine(
                    cfg, root=ctx.root, event_bus=ctx.event_bus,
                    budget_ledger=ctx.budget_ledger)
                ctx.policy = rebuilt
                session["policy"] = rebuilt
                self._revalidate_session_policy_and_grants(session)
            except Exception:
                pass
        permission_mode = str(getattr(cfg, "permission_mode", "ask") or "ask")
        self._session_update(session["id"], {
            "sessionUpdate": "current_mode_update",
            "currentModeId": mode,
        })
        if mode == "plan":
            self._plan_update({"path": self._current_plan_path(session)})
        if bool(params.get("execute")):
            if mode != "code":
                raise AcpError(-32602, "plan execution requires mode 'code'")
            if params.get("confirmed") is not True:
                raise AcpError(
                    -32602, "plan execution requires confirmed=true")
            self._execute_plan(req_id, session)
            return None
        return {"sessionId": session["id"], "mode": mode,
                "permission_mode": permission_mode}

    @staticmethod
    def _current_plan_path(session: dict) -> Path | None:
        root = Path(session["root"])
        plans = root / ".pedacito" / "plans"
        try:
            candidates = sorted(
                (p for p in plans.glob("*.md") if p.is_file()),
                key=lambda p: p.stat().st_mtime_ns,
            )
        except OSError:
            candidates = []
        if candidates:
            return candidates[-1]
        cfg = session.get("cfg")
        raw = str(getattr(cfg, "auto_plan_file", "") or "PLAN.md")
        path = Path(raw)
        return path if path.is_absolute() else root / path

    def _execute_plan(self, req_id: Any, session: dict) -> None:
        root = Path(session["root"])
        candidate = self._current_plan_path(session)
        if candidate is None:
            raise AcpError(-32002, "there is no plan artifact to execute")
        try:
            from . import security as security_mod
            path = security_mod.resolve_safe_path(root, candidate)
        except (OSError, ValueError, security.SecurityError) as exc:
            raise AcpError(-32602, f"invalid plan path: {exc}") from exc
        if security.is_sensitive_path(path):
            raise AcpError(-32602, "sensitive files cannot be used as plans")
        try:
            plan_text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise AcpError(-32002, f"cannot read plan: {exc}") from exc
        task = (
            "Execute the following user-approved plan in its listed order. "
            "Use the existing checklist as the source of truth, verify each "
            "step, and do not replace it with a newly generated plan.\n\n"
            + plan_text
        )
        self._prompt(req_id, {
            "sessionId": session["id"],
            "prompt": [{"type": "text", "text": task}],
            "apply": True,
            "plan": False,
        })

    # ------------------------------------------------------------------ #
    # permissions (agent -> client request, client response back to RPC)
    # ------------------------------------------------------------------ #
    def _ask_permission(self, frame: dict) -> None:
        request_id = str(frame.get("request_id") or "")
        with self._lock:
            prompt = self._prompts.get(str(frame.get("req_id")))
            active = self._active
            stale = (
                prompt is None or active is not prompt
                or prompt.finished or prompt.terminal_received
                or prompt.cancelled
                or prompt.generation != self._generation
                or (active is not None
                    and active.generation != self._generation)
            )
            if stale:
                # Stale permission request after cancel/finish/generation
                # change or crash/reconnect: ignore it safely (never grant,
                # never emit a stale approval frame).
                return
            sid = prompt.session_id
            self._perm_seq += 1
            req_id = f"acp-perm-{self._perm_seq}"
            self._pending_perms[req_id] = (
                request_id, sid, prompt.generation, prompt.rpc_id)
        params = {
            "sessionId": sid,
            "toolCall": {
                "toolCallId": request_id,
                "title": str(frame.get("action_summary")
                             or frame.get("key") or "permission request"),
                "kind": str(frame.get("category") or "tool"),
                "status": "pending",
                "rawInput": {"detail": frame.get("detail") or "",
                             "key": frame.get("key") or ""},
            },
            "options": [dict(o) for o in PERMISSION_OPTIONS],
            "_meta": {
                "requestId": request_id,
                "category": frame.get("category") or "",
                "riskLevel": frame.get("risk_level") or "medium",
                "reason": frame.get("reason") or "",
                "timeoutSeconds": frame.get("timeout_seconds"),
                "deadline": frame.get("deadline"),
                "expires_at": frame.get("expires_at"),
                "decisionVocabulary": frame.get("decision_vocabulary"),
            },
        }
        self._write({"jsonrpc": JSONRPC, "id": req_id,
                     "method": "session/request_permission", "params": params})

    def _handle_response(self, msg: dict) -> None:
        rid = msg.get("id")
        with self._lock:
            pending = self._pending_perms.pop(rid, None)
            if pending is None:
                return                    # late/unknown response: just ignore
            request_id, sid = pending[0], pending[1]
            generation = int(pending[2]) if len(pending) >= 4 else None
            rpc_id = str(pending[3]) if len(pending) >= 4 else ""
            active = self._active
            stale = (
                active is None or active.finished or active.terminal_received
                or active.cancelled
                or active.generation != self._generation
                or str(active.session_id) != str(sid)
                or (generation is not None
                    and (generation != self._generation
                         or active.generation != generation))
                or (rpc_id and active.rpc_id != rpc_id)
            )
            if stale:
                # Stale permission response after cancel/finish/generation
                # change: reject/ignore without dispatching a reply.
                return
        decision = _decision_from(msg)
        self.server.dispatch({
            "id": f"acp-pr-{uuid.uuid4().hex[:6]}",
            "method": "permission_reply",
            "params": {"request_id": request_id, "decision": decision},
        })

    # ------------------------------------------------------------------ #
    # read loop
    # ------------------------------------------------------------------ #
    def handle(self, msg: Any) -> None:
        """Process one decoded JSON-RPC message (request, response or
        notification)."""
        if not isinstance(msg, dict):
            self._fail(None, -32600, "request must be a JSON object")
            return
        if "method" not in msg:
            if "id" in msg and ("result" in msg or "error" in msg):
                self._handle_response(msg)
                return
            rid = msg.get("id")
            if rid is not None:
                self._fail(rid, -32600, "invalid request: missing method")
            return
        if msg.get("jsonrpc") not in (None, JSONRPC):
            rid = msg.get("id")
            if rid is not None:
                self._fail(rid, -32600,
                           f"jsonrpc must be {JSONRPC!r}")
            return
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            rid = msg.get("id")
            if rid is not None:
                self._fail(rid, -32600, "invalid request: bad method")
            return
        notify = "id" not in msg
        req_id = msg.get("id")
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if not notify:
                self._fail(req_id, -32602, "params must be an object")
            return
        try:
            if method == "initialize":
                result = self._initialize(params)
            elif method == "session/new":
                result = self._session_new(params)
            elif method == "session/tree":
                result = self._session_tree(params)
            elif method == "session/fork":
                result = self._session_fork(params)
            elif method == "session/rewind":
                result = self._session_rewind(params)
            elif method == "session/list":
                result = self._session_list(params)
            elif method == "session/prompt":
                if notify:
                    return
                self._prompt(req_id, params)
                return
            elif method == "session/set_mode":
                result = self._session_set_mode(req_id, params)
                if result is None:
                    return
            elif method == "session/execute_plan":
                if notify:
                    return
                self._session_set_mode(req_id, {
                    **params, "mode": "code", "execute": True,
                })
                return
            elif method == "session/cancel":
                self._cancel(req_id, params, notify=notify)
                return
            else:
                raise AcpError(-32601, f"unknown method {method!r}")
        except AcpError as exc:
            if not notify:
                self._fail(req_id, exc.code, exc.message, exc.data)
            return
        except Exception as exc:           # never kill the transport
            if not notify:
                self._fail(req_id, -32603, f"internal error: {exc!r}")
            return
        if not notify:
            self._respond(req_id, result)

    def _handle_line(self, line: str) -> None:
        line = _normalize_line(line)
        if not line:
            return
        if len(line) > rpc.MAX_LINE:
            self._fail(None, -32600,
                       f"request line exceeds {rpc.MAX_LINE} characters")
            return
        try:
            msg = json.loads(line)
        except ValueError as exc:
            self._fail(None, -32700, f"parse error: {exc}")
            return
        self.handle(msg)

    @staticmethod
    def _read_line(stream) -> str:
        """Read one input line with a hard size bound (a bounded `readline`),
        so an oversized frame is refused before it is buffered whole in RAM."""
        try:
            return stream.readline(rpc.MAX_LINE + 1)
        except TypeError:                     # queue-backed test input
            return stream.readline()

    def serve(self) -> int:
        """Read ACP messages until stdin EOF, then drain and exit 0."""
        # WP-9009 (ARCH-21): install the RPC permission broker hook directly
        # (the RPC `serve()` read loop was never fed by the ACP bridge and is
        # now gone) so gated tool calls route through `_ask_permission`.
        self._prev_permission_hook = security.permission_handler()
        security.install_permission_hook(self.server._permission_request)
        security.set_active_grant_providers(
            external_write_roots=self.server.active_external_write_roots,
            local_service_ports=self.server.active_local_service_ports,
        )
        self.server._set_active(None)
        self.server._ready.set()
        try:
            while True:
                try:
                    line = self._read_line(self._in)
                except (EOFError, KeyboardInterrupt, ValueError, OSError):
                    break
                if line == "":
                    break
                self._handle_line(line)
        finally:
            self._shutdown()
        return 0

    def _shutdown(self) -> None:
        """EOF: restore the permission hook, close every session context and
        watcher, let terminal frames flush, and close stdout."""
        if security.permission_handler() == self.server._permission_request:
            security.install_permission_hook(self._prev_permission_hook)
        with self._lock:
            watchers = list(self._watchers)
        # The worker already emitted its terminal frame; give each watcher a
        # bounded grace first, then force-answer anything still wedged so the
        # process exits.
        for watcher in watchers:
            watcher.join(timeout=5.0)
        with self._lock:
            stuck = [p for p in self._prompts.values() if not p.event.is_set()]
        for prompt in stuck:
            prompt.event.set()
        for watcher in watchers:
            if watcher.is_alive():
                watcher.join(timeout=2.0)
        with self._lock:
            self._prompts.clear()
            self._pending_perms.clear()
        # WP-9009: close every SessionContext so resources (event buses, MCP/LSP
        # sessions, worktrees) are torn down deterministically at EOF instead of
        # leaking until process exit.
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            ctx = session.get("ctx")
            if ctx is not None:
                close = getattr(ctx, "close", None)
                if callable(close):
                    try:
                        close("acp shutdown")
                    except (OSError, RuntimeError, ValueError):
                        pass
        with self._write_lock:
            self._closed = True
        self.out.close()


def main(server: rpc.RpcServer, **kwargs) -> int:
    """Wrap `server` in an ACP bridge and serve until stdin EOF."""
    return AcpServer(server, **kwargs).serve()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _normalize_line(line: str) -> str:
    """Normalize one ACP input line for CRLF/LF parity.

    A Windows editor bridge may write ``\\r\\n`` while a POSIX bridge writes
    ``\\n`` (and a classic-Mac client ``\\r``). Strip the line terminator and
    surrounding whitespace so both frame identically on stdin; the JSON payload
    inside is unaffected because JSON ignores outer whitespace.
    """
    return str(line or "").rstrip("\r\n").strip()


def _uri_to_path(raw: Any) -> str:
    """A `file://` URI or a plain path as a path string."""
    text = str(raw or "").strip()
    if text.startswith("file:"):
        text = text[5:]
        if text.startswith("//"):
            # file:///C:/x -> C:/x on Windows; file://host/x keeps the host
            text = text[2:]
            if text.startswith("localhost/"):
                text = text[len("localhost/"):]
        # Percent escapes in a URI path.
        try:
            from urllib.parse import unquote
            text = unquote(text)
        except (ValueError, TypeError):
            pass
        if re.match(r"^/[A-Za-z]:", text):
            text = text[1:]
    return text


def _decision_from(msg: dict) -> str:
    """Map an ACP permission response to the RPC broker's decision string."""
    if msg.get("error"):
        return "deny"
    result = msg.get("result")
    if not isinstance(result, dict):
        return "deny"
    outcome = result.get("outcome")
    option = ""
    if isinstance(outcome, dict):
        if str(outcome.get("outcome") or "") == "cancelled":
            return "deny"
        option = str(outcome.get("optionId") or "")
    if not option:
        option = str(result.get("optionId") or result.get("decision") or "")
    if option == "allow_once":
        return "allow_once"
    if option in ("allow_always", "always_allow"):
        return "allow_always"
    if option == "allow_run":
        # A run-only decision must never be persisted: it maps to the RPC
        # broker's run-scoped grant, not to "allow_always" (which writes
        # external_read_roots.json).
        return "allow_run"
    return "deny"


def _stop_reason(frame: dict) -> tuple[str, str]:
    """ACP stopReason plus the error text, from one terminal RPC frame."""
    if not isinstance(frame, dict):
        return "error", "internal error: no terminal frame"
    result = frame.get("result")
    res = result if isinstance(result, dict) else {}
    if frame.get("ok"):
        return "end_turn", ""
    error = str(frame.get("error") or "")
    low = error.lower()
    # Honest timeout reporting: a "Timed out: ..." abort is an error stop
    # reason, never misreported as a user cancellation even when the RPC
    # result also carries cancelled=True.
    if error.startswith("Timed out:") or low.startswith("timed out:"):
        return "error", error
    if error == "cancelled" or res.get("cancelled") \
            or "cancelled" in low or "canceled" in low \
            or "stopped by user" in low:
        return "cancelled", ""
    return "error", error or "task failed"


__all__ = ["AcpError", "AcpOut", "AcpServer", "PROTOCOL_VERSION",
           "PERMISSION_OPTIONS", "MAX_RESOURCE_CHARS", "JSONRPC", "main"]
