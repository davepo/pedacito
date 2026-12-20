"""Sync and asyncio clients for Pedacito's stdio JSONL-RPC session.

Both clients wrap one warm ``python -m pedacito rpc`` process. They spawn it
argv-only with ``shell=False`` (``subprocess.Popen`` / 
``asyncio.create_subprocess_exec``), keep stdout on the protocol stream, and
drain stderr separately so a chatty server can never block on a full pipe.

The wire contract is defined by :mod:`pedacito.rpc`; the versioned conformance
fixture lives in ``tests/fixtures/rpc_conformance_v052.json`` and the runner in
:mod:`pedacito.sdk.conformance`.
"""

from __future__ import annotations

import atexit
import asyncio
import inspect
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from .. import rpc as rpc_mod
from .. import instances as instances_mod
from .. import instance_paths
from .types import (
    AskResult,
    CutoverError,
    PermissionRequest,
    ProtocolMismatchError,
    RpcClosedError,
    RpcError,
    RpcEvent,
    RpcTimeoutError,
    UsageReport,
)

__all__ = [
    "AsyncPedacitoClient",
    "DEFAULT_TIMEOUT",
    "MAX_LINE",
    "PROTOCOL_VERSION",
    "PedacitoClient",
    "build_argv",
    "check_protocol",
]

#: The SDK targets this protocol generation. Within the same major version
#: every additive minor is accepted in both directions (newer servers may add
#: methods/frames/capabilities that older clients ignore); only a major
#: generation mismatch or a malformed version string is refused.
PROTOCOL_VERSION = rpc_mod.PROTOCOL_VERSION
DEFAULT_TIMEOUT = 300.0
MAX_LINE = rpc_mod.MAX_LINE
_STDERR_TAIL = 40
_VERSION_RE = re.compile(r"^([0-9]+)\.([0-9]+)(?:\.([0-9]+))?$")


def _split_version(value: str) -> tuple[int, int]:
    text = str(value if value is not None else "").strip()
    match = _VERSION_RE.match(text)
    if match is None:
        raise ProtocolMismatchError(
            f"server reported an unparseable protocol version {value!r}"
        )
    return int(match.group(1)), int(match.group(2))


def check_protocol(server_version: str,
                   expected: str = PROTOCOL_VERSION) -> None:
    """Raise :class:`ProtocolMismatchError` unless ``server_version`` is usable.

    W043 compatibility rule (identical in the JS SDK): accept older and newer
    additive minors within the same major generation, and reject a major
    mismatch or any malformed version string (for example ``0.5.2-beta`` or
    ``0.5.foo``).
    """
    s_major, _s_minor = _split_version(server_version)
    e_major, _e_minor = _split_version(expected)
    if s_major != e_major:
        raise ProtocolMismatchError(
            f"server speaks protocol {server_version!r}; this SDK speaks "
            f"{expected!r} (major version must match)")


def _normalise_permission_frame(frame: dict[str, Any]) -> dict[str, Any]:
    """Default a permission event with no vocabulary to the server's full
    decision set (including ``allow_session``), matching the JS SDK."""
    if frame.get("decision_vocabulary"):
        return frame
    out = dict(frame)
    out["decision_vocabulary"] = list(rpc_mod._DECISIONS)
    return out


def _merge_ask_payload(frame: dict[str, Any],
                       summary: dict[str, Any] | None) -> dict[str, Any]:
    """Combine the streamed ``kind:"result"`` summary with the terminal
    ``rpc_response.result``. The streamed engine frame can omit/null fields
    (notably ``changed``) that only the terminal response carries."""
    terminal = frame.get("result")
    base = dict(summary) if isinstance(summary, dict) else {}
    if isinstance(terminal, dict):
        if not base:
            return dict(terminal)
        for key, value in terminal.items():
            if value is not None or key not in base or key == "changed":
                base[key] = value
    return base


def _check_explicit_instance(instance: str | None) -> str | None:
    """Validate an explicit SDK instance against the frozen process identity."""
    if instance is None:
        return None
    name = instances_mod.validate_instance_name(str(instance))
    frozen = instances_mod.frozen_identity()
    if frozen is not None and frozen.name != name:
        raise instances_mod.InstanceSelectionError(
            f"instance mismatch: SDK requested {name!r}, but this process is "
            f"frozen as {frozen.name!r}")
    return name


def build_argv(
    project: str | Path = ".",
    *,
    profile: str | None = None,
    config_path: str | Path | None = None,
    python_exe: str | None = None,
    strict_cost: bool | None = None,
    max_cost: float | None = None,
    receipt: str | Path | None = None,
    instance: str | None = None,
) -> list[str]:
    """The argv-only command that starts a warm RPC session.

    ``shell=False`` is the caller's responsibility and every code path here
    uses it. ``python_exe`` lets a virtualenv or a test harness choose the
    interpreter explicitly instead of relying on ``sys.executable``.
    """
    exe = str(python_exe or sys.executable)
    root = Path(project).expanduser()
    argv = [exe, "-m", "pedacito", "rpc", root.as_posix()]
    explicit_instance = _check_explicit_instance(instance)
    if explicit_instance is None:
        frozen = instances_mod.frozen_identity()
        if frozen is not None and not frozen.is_personal:
            explicit_instance = frozen.name
    if explicit_instance:
        argv.extend(["--instance", explicit_instance])
    if profile:
        argv.extend(["--profile", str(profile)])
    if config_path:
        argv.extend(["--config",
                     Path(config_path).expanduser().as_posix()])
    if strict_cost:
        argv.append("--strict-cost")
    if max_cost is not None:
        argv.extend(["--max-cost", str(float(max_cost))])
    if receipt:
        argv.extend(["--receipt", str(Path(receipt).expanduser())])
    return argv


def _add_budget_ask_params(params: dict[str, Any], *,
                           strict_cost: bool | None,
                           max_cost: float | None,
                           receipt: str | Path | None) -> None:
    if strict_cost is not None:
        params["strict_cost"] = bool(strict_cost)
    if max_cost is not None:
        params["max_cost"] = float(max_cost)
    if receipt:
        params["receipt"] = str(Path(receipt).expanduser())



def _usage_params(*, scope: str = "session", timezone: str = "UTC",
                  session_id: str | None = None,
                  root_task_id: str | None = None,
                  tree: str | None = None,
                  project_id: str | None = None,
                  campaign_id: str | None = None,
                  day: str | None = None,
                  breakdowns: list[str] | tuple[str, ...] | str | None = None,
                  include_comparison: bool = False,
                  **extra: Any) -> dict[str, Any]:
    params: dict[str, Any] = {"scope": str(scope or "session"),
                              "timezone": str(timezone or "UTC")}
    if session_id:
        params["session_id"] = str(session_id)
    rid = root_task_id or tree
    if rid:
        params["root_task_id"] = str(rid)
    if project_id:
        params["project_id"] = str(project_id)
    if campaign_id:
        params["campaign_id"] = str(campaign_id)
    if day:
        params["day"] = str(day)
    if breakdowns:
        if isinstance(breakdowns, str):
            params["breakdowns"] = [part.strip() for part in breakdowns.split(",")
                                    if part.strip()]
        else:
            params["breakdowns"] = [str(x) for x in breakdowns]
    if include_comparison:
        params["include_comparison"] = True
    for key, value in extra.items():
        if value is not None and key in (
                "statement_charges", "as_of", "breakdown"):
            params[key] = value
    return params


def _cutover_auth_params(*, actor: str | None = None,
                         delegated: bool = False,
                         read_only: bool = False,
                         project_controlled: bool = False,
                         authority: dict[str, Any] | None = None,
                         session_id: str | None = None,
                         ) -> dict[str, Any]:
    """WP-9621 caller-declared posture params for cutover methods.

    Omitted flags mean "act as the local owner surface".  Descendant workers
    (subagents, scheduled tasks, campaign workers, read-only or
    project-controlled clients) pass ``delegated``/``read_only``/
    ``project_controlled`` (or an explicit ``authority`` object); the server
    honors them and the frozen core refuses every policy write and
    inspection.  Trusted lineage identity still propagates, but never grants
    policy-write rights.

    ``session_id`` (WP9621-F08) scopes the call to one session's own
    canonical cutover ledger/ref; the server resolves it through the
    validated session-store reference or ledger lineage matching and never
    falls back to another session's chain.
    """
    params: dict[str, Any] = {}
    if actor:
        params["actor"] = str(actor)
    if delegated:
        params["delegated"] = True
    if read_only:
        params["read_only"] = True
    if project_controlled:
        params["project_controlled"] = True
    if authority:
        params["authority"] = dict(authority)
    if session_id:
        params["session_id"] = str(session_id)
    return params


def _cutover_raise(frame: dict[str, Any], method: str) -> None:
    """Raise the structured WP-9621 error when a frame carries one."""
    if frame.get("ok"):
        return
    cutover = CutoverError.from_frame(frame)
    if cutover is not None:
        raise cutover
    raise RpcError(str(frame.get("error") or f"{method} failed"), frame)

def _enrich_ask_result(result: AskResult, payload: dict[str, Any]) -> AskResult:
    """Surface receipt/budget metadata on AskResult.cost and direct attrs."""
    if not isinstance(payload, dict) or not isinstance(result, AskResult):
        return result
    try:
        cost = dict(result.cost or {})
    except Exception:
        cost = {}
    totals = payload.get("cost_totals")
    if isinstance(totals, dict):
        for key, value in totals.items():
            cost.setdefault(key, value)
    for key in (
        "receipt_path", "receipt", "budget_mode", "budget_label",
        "metered_api_usd", "flat_rate_quota_calls", "flat_rate_quota_tokens",
        "local_gpu_calls", "local_gpu_seconds", "electricity_usd_est",
        "budget_refused",
    ):
        if key in payload and key not in cost:
            cost[key] = payload[key]
    if "budget" in payload and "budget" not in cost:
        cost["budget"] = payload["budget"]
    try:
        result.cost.update(cost)
    except Exception:
        pass
    for attr in ("receipt_path", "receipt", "budget_mode", "budget_label",
                 "cost_totals", "budget", "budget_refused"):
        if attr in payload:
            try:
                object.__setattr__(result, attr, payload[attr])
            except Exception:
                pass
    if "receipt_path" in cost and not hasattr(result, "receipt_path"):
        try:
            object.__setattr__(result, "receipt_path", cost["receipt_path"])
        except Exception:
            pass
    return result


class PedacitoClient:
    """Synchronous client over ``python -m pedacito rpc`` stdio JSONL-RPC.

    ``on_permission`` runs on the reader thread and returns one of the
    request's ``decision_vocabulary`` strings (``allow_once``, ``deny``, ...).
    Without a callback every prompt is denied, the safe direction. ``on_event``
    receives every parsed frame; callbacks must not block for long or the
    server's permission timeout will fire.
    """

    def __init__(
        self,
        project: str | Path = ".",
        *,
        profile: str | None = None,
        config_path: str | Path | None = None,
        python_exe: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT,
        on_permission: Callable[[PermissionRequest], str] | None = None,
        on_event: Callable[[RpcEvent], None] | None = None,
        argv: list[str] | None = None,
        env: dict[str, str] | None = None,
        strict_cost: bool | None = None,
        max_cost: float | None = None,
        receipt: str | Path | None = None,
        instance: str | None = None,
    ) -> None:
        self.project = Path(project).expanduser()
        self.profile = profile
        self.config_path = config_path
        self.python_exe = python_exe
        self.strict_cost = strict_cost
        self.max_cost = max_cost
        self.receipt = receipt
        self.instance = _check_explicit_instance(instance)
        self.timeout_s = max(0.1, float(timeout_s))
        self.on_permission = on_permission
        self.on_event = on_event
        self.argv = list(argv) if argv else None
        self.env = dict(env) if env else None
        self._proc: subprocess.Popen[str] | None = None
        self._queue: "queue.Queue[Any]" = queue.Queue()
        self._write_lock = threading.Lock()
        self._id_lock = threading.Lock()
        self._next_request = 1
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._worker_eof = threading.Event()
        self._stderr_tail: deque[str] = deque(maxlen=_STDERR_TAIL)
        self._started = False
        self._closed = False
        self.hello_result: dict[str, Any] = {}

    # -- lifecycle ------------------------------------------------------ #
    def __enter__(self) -> "PedacitoClient":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _command(self) -> list[str]:
        if self.argv:
            return list(self.argv)
        return build_argv(self.project, profile=self.profile,
                          config_path=self.config_path,
                          python_exe=self.python_exe,
                          strict_cost=self.strict_cost,
                          max_cost=self.max_cost,
                          receipt=self.receipt,
                          instance=self.instance)

    def _spawn_env(self) -> dict[str, str]:
        env = dict(os.environ if self.env is None else self.env)
        env.setdefault("PYTHONUNBUFFERED", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
        frozen = instances_mod.frozen_identity()
        if self.instance:
            existing = str(env.get(instances_mod.ENV_INSTANCE) or "")
            if existing and existing != self.instance:
                raise instances_mod.InstanceSelectionError(
                    f"conflicting SDK instance env: {existing!r} != "
                    f"{self.instance!r}")
            env[instances_mod.ENV_INSTANCE] = self.instance
            if frozen is not None:
                return instance_paths.apply_identity_env(env, identity=frozen)
            return env
        if frozen is not None:
            return instance_paths.apply_identity_env(env, identity=frozen)
        return instance_paths.apply_identity_env(env, source=env)

    def _expected_instance(self) -> str | None:
        if self.instance is not None:
            return self.instance
        frozen = instances_mod.frozen_identity()
        return frozen.name if frozen is not None else None

    def _verify_hello_instance(self, hello: dict[str, Any]) -> None:
        expected = self._expected_instance()
        if expected is None:
            return
        info = hello.get("instance")
        if isinstance(info, dict):
            actual = str(info.get("name") or "")
        elif isinstance(info, str):
            actual = info
        else:
            actual = ""
        if actual == expected:
            return
        # Legacy servers predate the identity field; only a personal client
        # tolerates an unreported identity, never a mismatched one.
        if not actual and expected == instances_mod.DEFAULT_INSTANCE_NAME:
            return
        raise RpcError(
            f"instance mismatch: server reported {actual or None!r}, "
            f"expected {expected!r}", {"hello": hello})

    def _cwd(self) -> str | None:
        try:
            return str(self.project.resolve()) if self.project.is_dir() else None
        except OSError:
            return None

    def _worker_alive(self) -> bool:
        proc = self._proc
        if not self._started or proc is None:
            return False
        if self._worker_eof.is_set():
            return False
        return proc.poll() is None

    def _teardown_worker(self) -> None:
        """Reap the current child and its reader threads without marking the
        client closed, so a crashed worker can be respawned cleanly."""
        proc = self._proc
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except (OSError, ValueError):
                pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                    except (OSError, ValueError):
                        pass
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                        except (OSError, ValueError):
                            pass
                        try:
                            proc.wait(timeout=2.0)
                        except (OSError, ValueError, subprocess.TimeoutExpired):
                            pass
            else:
                try:
                    proc.wait(timeout=0)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    pass
        current = threading.current_thread()
        for thread in (self._stdout_thread, self._stderr_thread):
            if (thread is not None and thread.is_alive()
                    and thread is not current):
                thread.join(timeout=2.0)
        self._proc = None
        self._stdout_thread = None
        self._stderr_thread = None
        self._started = False
        self.hello_result = {}
        self._queue = queue.Queue()

    def start(self) -> dict[str, Any]:
        """Spawn the server (once) and verify its protocol version. A cached
        worker that died is reaped and replaced instead of returning a stale
        hello or writing to a broken pipe."""
        if self._closed:
            raise RpcClosedError("this client was closed; create a new one")
        if self._started:
            if self._worker_alive():
                return self.hello_result
            self._teardown_worker()
        try:
            proc = subprocess.Popen(
                self._command(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                shell=False,
                cwd=self._cwd(),
                env=self._spawn_env(),
            )
        except (OSError, ValueError) as exc:
            raise RpcClosedError(f"could not start pedacito rpc: {exc}") from exc
        self._proc = proc
        self._started = True
        out_queue: "queue.Queue[Any]" = queue.Queue()
        self._queue = out_queue
        eof_event = threading.Event()
        self._worker_eof = eof_event
        self._stdout_thread = threading.Thread(
            target=self._read_stdout, args=(proc, out_queue, eof_event),
            name="pedacito-sdk-out", daemon=True)
        self._stderr_thread = threading.Thread(
            target=self._read_stderr, args=(proc,),
            name="pedacito-sdk-err", daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()
        atexit.register(self.close)
        try:
            hello = self.hello()
            check_protocol(str(hello.get("protocol_version") or ""))
            self._verify_hello_instance(hello)
        except BaseException:
            # A failed handshake must not leave a live child behind.
            self.close()
            raise
        self.hello_result = hello
        return hello

    def close(self) -> None:
        """Close stdin, wait briefly, then terminate/kill. Idempotent."""
        if self._closed:
            return
        self._closed = True
        self._teardown_worker()

    # -- streams -------------------------------------------------------- #
    def _read_stderr(self, proc: subprocess.Popen[str] | None = None) -> None:
        proc = proc if proc is not None else self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                text = line.rstrip("\r\n")
                if text:
                    self._stderr_tail.append(text[:2000])
        except (OSError, ValueError):
            pass

    def _read_stdout(
        self,
        proc: subprocess.Popen[str] | None = None,
        out_queue: "queue.Queue[Any] | None" = None,
        eof_event: threading.Event | None = None,
    ) -> None:
        proc = proc if proc is not None else self._proc
        out_queue = out_queue if out_queue is not None else self._queue
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                if len(line) > MAX_LINE:
                    out_queue.put(RpcError(
                        f"server line exceeds {MAX_LINE} characters"))
                    break
                text = line.strip()
                if not text:
                    continue
                try:
                    frame = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if frame.get("kind") == "permission_request":
                    self._answer_permission(frame)
                self._dispatch_event(frame)
        except (OSError, ValueError):
            pass
        finally:
            if eof_event is not None:
                eof_event.set()
            out_queue.put(_EOF)

    def _dispatch_event(self, frame: dict[str, Any]) -> None:
        if self.on_event is not None:
            try:
                self.on_event(RpcEvent.from_frame(frame))
            except Exception:
                pass
        self._queue.put(frame)

    def _answer_permission(self, frame: dict[str, Any]) -> None:
        request = PermissionRequest.from_frame(
            _normalise_permission_frame(frame))
        decision = "deny"
        if self.on_permission is not None:
            try:
                candidate = self.on_permission(request)
                if inspect.isawaitable(candidate):
                    candidate.close()  # a sync client cannot await it
                    candidate = "deny"
                decision = str(candidate or "deny")
            except Exception:
                decision = "deny"
        if decision not in request.decision_vocabulary:
            decision = "deny"
        try:
            self._request_async_write({
                "id": self._new_id(),
                "method": "permission_reply",
                "params": {"request_id": request.request_id,
                           "decision": decision},
            })
        except (RpcClosedError, OSError, ValueError):
            pass

    def _new_id(self) -> int:
        with self._id_lock:
            value = self._next_request
            self._next_request += 1
            return value

    def _request_async_write(self, frame: dict[str, Any]) -> None:
        self._write(frame)

    def _write(self, frame: dict[str, Any]) -> None:
        proc = self._proc
        if self._closed or proc is None or proc.stdin is None:
            raise RpcClosedError("pedacito rpc is not running")
        line = json.dumps(frame, ensure_ascii=False, default=str)
        if len(line) > MAX_LINE:
            raise RpcError(f"request line exceeds {MAX_LINE} characters")
        with self._write_lock:
            try:
                proc.stdin.write(line + "\n")
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise RpcClosedError(
                    f"could not write to pedacito rpc: {exc}") from exc

    def _next_frame(self, deadline: float) -> dict[str, Any]:
        remaining = max(0.01, deadline - _monotonic())
        try:
            item = self._queue.get(timeout=remaining)
        except queue.Empty:
            raise RpcTimeoutError(
                f"no response within {self.timeout_s:g}s "
                f"(stderr tail: {self.stderr_tail()})") from None
        if item is _EOF:
            raise RpcClosedError(
                "pedacito rpc closed before the terminal frame "
                f"(stderr tail: {self.stderr_tail()})")
        if isinstance(item, RpcError):
            raise item
        return item

    def stderr_tail(self, limit: int = 5) -> str:
        lines = list(self._stderr_tail)[-max(1, limit):]
        return " | ".join(lines) if lines else "(no stderr)"

    # -- requests ------------------------------------------------------- #
    def _request(self, method: str, params: dict[str, Any] | None = None,
                 *, timeout_s: float | None = None) -> tuple[dict[str, Any],
                                                              dict[str, Any] | None]:
        if not self._started or not self._worker_alive():
            self.start()
        req_id = self._new_id()
        self._write({"id": req_id, "method": method,
                     "params": dict(params or {})})
        deadline = _monotonic() + max(0.1, float(timeout_s or self.timeout_s))
        summary: dict[str, Any] | None = None
        while True:
            frame = self._next_frame(deadline)
            if (frame.get("kind") == "rpc_response"
                    and frame.get("id") == req_id):
                return frame, summary
            if frame.get("kind") == "result" and frame.get("id") == req_id:
                summary = frame
            if frame.get("kind") == "reply" and frame.get("id") == req_id:
                summary = summary or frame

    def _result(self, method: str,
                params: dict[str, Any] | None = None) -> dict[str, Any]:
        frame, _summary = self._request(method, params)
        if not frame.get("ok"):
            raise RpcError(str(frame.get("error") or f"{method} failed"), frame)
        result = frame.get("result")
        return dict(result) if isinstance(result, dict) else {}

    def hello(self) -> dict[str, Any]:
        return self._result("hello")

    def status(self) -> dict[str, Any]:
        return self._result("status")

    def usage(self, *, scope: str = "session", timezone: str = "UTC",
              session_id: str | None = None,
              root_task_id: str | None = None,
              tree: str | None = None,
              project_id: str | None = None,
              campaign_id: str | None = None,
              day: str | None = None,
              breakdowns: list[str] | tuple[str, ...] | str | None = None,
              include_comparison: bool = False,
              **extra: Any) -> UsageReport:
        params = _usage_params(
            scope=scope, timezone=timezone, session_id=session_id,
            root_task_id=root_task_id, tree=tree, project_id=project_id,
            campaign_id=campaign_id, day=day, breakdowns=breakdowns,
            include_comparison=include_comparison, **extra)
        return UsageReport.from_payload(self._result("usage", params))

    def ask(self, task: str, *, apply: bool = False, refine: bool = False,
            plan: bool | None = None, events: bool = True,
            strict_cost: bool | None = None, max_cost: float | None = None,
            receipt: str | Path | None = None) -> AskResult:
        params: dict[str, Any] = {
            "task": str(task), "apply": bool(apply), "events": bool(events)}
        if refine:
            params["refine"] = True
        if plan is not None:
            params["plan"] = bool(plan)
        _add_budget_ask_params(
            params, strict_cost=strict_cost, max_cost=max_cost,
            receipt=receipt)
        frame, summary = self._request("ask", params)
        if not frame.get("ok") and summary is None:
            raise RpcError(str(frame.get("error") or "ask failed"), frame)
        payload = _merge_ask_payload(frame, summary)
        result = AskResult.from_payload(
            payload if isinstance(payload, dict) else {},
            raw={"response": frame, "result": summary})
        return _enrich_ask_result(
            result, payload if isinstance(payload, dict) else {})

    def explain(self, question: str, *, strict_cost: bool | None = None,
                max_cost: float | None = None,
                receipt: str | Path | None = None) -> str:
        params: dict[str, Any] = {"question": str(question)}
        _add_budget_ask_params(
            params, strict_cost=strict_cost, max_cost=max_cost,
            receipt=receipt)
        result = self._result("explain", params)
        return str(result.get("reply") or "")

    def steer(self, text: str) -> dict[str, Any]:
        return self._result("steer", {"text": str(text)})

    def permission_reply(self, request_id: str,
                         decision: str) -> dict[str, Any]:
        return self._result("permission_reply",
                            {"request_id": str(request_id),
                             "decision": str(decision)})

    def cancel(self) -> dict[str, Any]:
        return self._result("cancel")

    def consolidate(self) -> dict[str, Any]:
        return self._result("consolidate")

    def switch_profile(self, profile: str, *,
                       kind: str = "main") -> dict[str, Any]:
        return self._result("switch_profile",
                            {"profile": str(profile), "kind": str(kind)})

    # -- WP-9621 workstream B: owner-only session cutover controls ---------
    # Every call is zero inference (no model, no provider, no network beyond
    # the warm RPC pipe).  Failures raise CutoverError carrying the structured
    # wp9621.error.v1 payload (code/reasons/details/pause).

    def _cutover_request(self, method: str,
                         params: dict[str, Any] | None = None,
                         ) -> dict[str, Any]:
        frame, _summary = self._request(method, params)
        _cutover_raise(frame, method)
        result = frame.get("result")
        return dict(result) if isinstance(result, dict) else {}

    def cutover_status(self, **auth: Any) -> dict[str, Any]:
        """Read the canonical cutover state (stage, counters, next trigger,
        pending pause, independent caps).  Zero inference."""
        return self._cutover_request(
            "cutover_status", _cutover_auth_params(**auth))

    def cutover_preview(self, policy: dict[str, Any], **auth: Any) -> dict[str, Any]:
        """Owner-only dry-run preview: permitted destinations, credential
        readiness, prices, context and consequences.  Zero inference."""
        params = _cutover_auth_params(**auth)
        params["policy"] = dict(policy)
        return self._cutover_request("cutover_preview", params)

    def cutover_save(self, policy: dict[str, Any], *,
                     expected_revision: int,
                     explicit_stage: int | None = None,
                     **auth: Any) -> dict[str, Any]:
        """Owner-only authorize/save with compare-and-swap.  Invalid edits
        leave the previous policy untouched."""
        params = _cutover_auth_params(**auth)
        params["policy"] = dict(policy)
        params["expected_revision"] = int(expected_revision)
        if explicit_stage is not None:
            params["explicit_stage"] = int(explicit_stage)
        return self._cutover_request("cutover_save", params)

    def cutover_edit(self, policy: dict[str, Any], *,
                     expected_revision: int,
                     resulting_stage: int,
                     **auth: Any) -> dict[str, Any]:
        """Explicit owner stage edit; the consequence is returned."""
        params = _cutover_auth_params(**auth)
        params["policy"] = dict(policy)
        params["expected_revision"] = int(expected_revision)
        params["resulting_stage"] = int(resulting_stage)
        return self._cutover_request("cutover_edit", params)

    def cutover_disable(self, *, expected_revision: int,
                        **auth: Any) -> dict[str, Any]:
        """Owner-only disable preserving history, liability and hard caps."""
        params = _cutover_auth_params(**auth)
        params["expected_revision"] = int(expected_revision)
        return self._cutover_request("cutover_disable", params)

    def cutover_resume(self, *, expected_revision: int | None = None,
                       expected_stage_revision: int | None = None,
                       resume_stage: int | None = None,
                       **auth: Any) -> dict[str, Any]:
        """Owner-only resume from a resumable pause; the stage only advances.
        The result payload mirrors the core decision (``ok``/``resumed``/
        ``paused``/``pending_pause``); hard refusals (stale revision,
        disabled policy) raise CutoverError with ``pause`` when resumable."""
        params = _cutover_auth_params(**auth)
        if expected_revision is not None:
            params["expected_revision"] = int(expected_revision)
        if expected_stage_revision is not None:
            params["expected_stage_revision"] = int(expected_stage_revision)
        if resume_stage is not None:
            params["resume_stage"] = int(resume_stage)
        return self._cutover_request("cutover_resume", params)


class AsyncPedacitoClient:
    """Asyncio client using ``asyncio.create_subprocess_exec`` (shell=False).

    On Windows the default Proactor event loop supports subprocess pipes on
    Python 3.11+; ``close()`` also closes stdin and awaits the child so no
    ``ResourceWarning`` is left behind. ``ask_stream`` is an async iterator
    whose last event is the terminal ``rpc_response``.
    """

    def __init__(
        self,
        project: str | Path = ".",
        *,
        profile: str | None = None,
        config_path: str | Path | None = None,
        python_exe: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT,
        on_permission: Callable[[PermissionRequest], Any] | None = None,
        on_event: Callable[[RpcEvent], Any] | None = None,
        argv: list[str] | None = None,
        env: dict[str, str] | None = None,
        strict_cost: bool | None = None,
        max_cost: float | None = None,
        receipt: str | Path | None = None,
        instance: str | None = None,
    ) -> None:
        self.project = Path(project).expanduser()
        self.profile = profile
        self.config_path = config_path
        self.python_exe = python_exe
        self.strict_cost = strict_cost
        self.max_cost = max_cost
        self.receipt = receipt
        self.instance = _check_explicit_instance(instance)
        self.timeout_s = max(0.1, float(timeout_s))
        self.on_permission = on_permission
        self.on_event = on_event
        self.argv = list(argv) if argv else None
        self.env = dict(env) if env else None
        self._proc: asyncio.subprocess.Process | None = None
        self._queue: asyncio.Queue[Any] | None = None
        self._write_lock: asyncio.Lock | None = None
        self._id_lock: asyncio.Lock | None = None
        self._next_request = 1
        self._tasks: list[asyncio.Task] = []
        self._eof_event: asyncio.Event | None = None
        self._stderr_tail: deque[str] = deque(maxlen=_STDERR_TAIL)
        self._started = False
        self._closed = False
        self.hello_result: dict[str, Any] = {}

    async def __aenter__(self) -> "AsyncPedacitoClient":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    def _command(self) -> list[str]:
        if self.argv:
            return list(self.argv)
        return build_argv(self.project, profile=self.profile,
                          config_path=self.config_path,
                          python_exe=self.python_exe,
                          strict_cost=self.strict_cost,
                          max_cost=self.max_cost,
                          receipt=self.receipt,
                          instance=self.instance)

    def _spawn_env(self) -> dict[str, str]:
        env = dict(os.environ if self.env is None else self.env)
        env.setdefault("PYTHONUNBUFFERED", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
        frozen = instances_mod.frozen_identity()
        if self.instance:
            existing = str(env.get(instances_mod.ENV_INSTANCE) or "")
            if existing and existing != self.instance:
                raise instances_mod.InstanceSelectionError(
                    f"conflicting SDK instance env: {existing!r} != "
                    f"{self.instance!r}")
            env[instances_mod.ENV_INSTANCE] = self.instance
            if frozen is not None:
                return instance_paths.apply_identity_env(env, identity=frozen)
            return env
        if frozen is not None:
            return instance_paths.apply_identity_env(env, identity=frozen)
        return instance_paths.apply_identity_env(env, source=env)

    def _expected_instance(self) -> str | None:
        if self.instance is not None:
            return self.instance
        frozen = instances_mod.frozen_identity()
        return frozen.name if frozen is not None else None

    def _verify_hello_instance(self, hello: dict[str, Any]) -> None:
        expected = self._expected_instance()
        if expected is None:
            return
        info = hello.get("instance")
        if isinstance(info, dict):
            actual = str(info.get("name") or "")
        elif isinstance(info, str):
            actual = info
        else:
            actual = ""
        if actual == expected:
            return
        # Legacy servers predate the identity field; only a personal client
        # tolerates an unreported identity, never a mismatched one.
        if not actual and expected == instances_mod.DEFAULT_INSTANCE_NAME:
            return
        raise RpcError(
            f"instance mismatch: server reported {actual or None!r}, "
            f"expected {expected!r}", {"hello": hello})

    def _cwd(self) -> str | None:
        try:
            return str(self.project.resolve()) if self.project.is_dir() else None
        except OSError:
            return None

    def _worker_alive(self) -> bool:
        proc = self._proc
        if not self._started or proc is None:
            return False
        if proc.returncode is not None:
            return False
        if self._eof_event is not None and self._eof_event.is_set():
            return False
        return True

    async def _teardown_worker(self) -> None:
        proc = self._proc
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except (OSError, ValueError):
                pass
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    try:
                        proc.terminate()
                    except (OSError, ValueError):
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        try:
                            proc.kill()
                        except (OSError, ValueError):
                            pass
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=1.0)
                        except (asyncio.TimeoutError, OSError, ValueError):
                            pass
            else:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=0.5)
                except (asyncio.TimeoutError, OSError, ValueError):
                    pass
        tasks = list(self._tasks)
        self._tasks = []
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._proc = None
        self._queue = None
        self._write_lock = None
        self._id_lock = None
        self._eof_event = None
        self._started = False
        self.hello_result = {}

    async def start(self) -> dict[str, Any]:
        if self._closed:
            raise RpcClosedError("this client was closed; create a new one")
        if self._started:
            if self._worker_alive():
                return self.hello_result
            await self._teardown_worker()
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._command(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._cwd(),
                env=self._spawn_env(),
                limit=MAX_LINE,
            )
        except (OSError, ValueError) as exc:
            raise RpcClosedError(f"could not start pedacito rpc: {exc}") from exc
        self._proc = proc
        self._started = True
        out_queue: asyncio.Queue[Any] = asyncio.Queue()
        self._queue = out_queue
        self._write_lock = asyncio.Lock()
        self._id_lock = asyncio.Lock()
        eof_event = asyncio.Event()
        self._eof_event = eof_event
        self._tasks = [
            asyncio.create_task(
                self._read_stdout(proc, out_queue, eof_event),
                name="pedacito-sdk-out"),
            asyncio.create_task(
                self._read_stderr(proc), name="pedacito-sdk-err"),
        ]
        try:
            hello = await self.hello()
            check_protocol(str(hello.get("protocol_version") or ""))
            self._verify_hello_instance(hello)
        except BaseException:
            await self.close()
            raise
        self.hello_result = hello
        return hello

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._teardown_worker()

    async def _read_stderr(
        self, proc: asyncio.subprocess.Process | None = None,
    ) -> None:
        proc = proc if proc is not None else self._proc
        if proc is None or proc.stderr is None:
            return
        while True:
            try:
                line = await proc.stderr.readline()
            except (OSError, ValueError):
                return
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            if text:
                self._stderr_tail.append(text[:2000])

    async def _read_stdout(
        self,
        proc: asyncio.subprocess.Process | None = None,
        out_queue: asyncio.Queue[Any] | None = None,
        eof_event: asyncio.Event | None = None,
    ) -> None:
        proc = proc if proc is not None else self._proc
        out_queue = out_queue if out_queue is not None else self._queue
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                if len(line) > MAX_LINE:
                    if out_queue is not None:
                        out_queue.put_nowait(
                            RpcError(
                                f"server line exceeds {MAX_LINE} characters"))
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                try:
                    frame = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if frame.get("kind") == "permission_request":
                    await self._answer_permission(frame)
                await self._dispatch_event(frame, out_queue)
        except (OSError, ValueError, asyncio.CancelledError):
            pass
        finally:
            if eof_event is not None:
                eof_event.set()
            if out_queue is not None:
                out_queue.put_nowait(_EOF)

    async def _dispatch_event(
        self, frame: dict[str, Any],
        out_queue: asyncio.Queue[Any] | None = None,
    ) -> None:
        if self.on_event is not None:
            try:
                result = self.on_event(RpcEvent.from_frame(frame))
                if inspect.isawaitable(result):
                    await result
            except Exception:
                pass
        target = out_queue if out_queue is not None else self._queue
        if target is not None:
            target.put_nowait(frame)

    async def _answer_permission(self, frame: dict[str, Any]) -> None:
        request = PermissionRequest.from_frame(
            _normalise_permission_frame(frame))
        decision = "deny"
        if self.on_permission is not None:
            try:
                candidate = self.on_permission(request)
                if inspect.isawaitable(candidate):
                    candidate = await candidate
                decision = str(candidate or "deny")
            except Exception:
                decision = "deny"
        if decision not in request.decision_vocabulary:
            decision = "deny"
        try:
            await self._write({"id": await self._new_id(),
                               "method": "permission_reply",
                               "params": {"request_id": request.request_id,
                                          "decision": decision}})
        except (RpcClosedError, OSError, ValueError):
            pass

    async def _new_id(self) -> int:
        assert self._id_lock is not None
        async with self._id_lock:
            value = self._next_request
            self._next_request += 1
            return value

    async def _write(self, frame: dict[str, Any]) -> None:
        proc = self._proc
        assert self._write_lock is not None
        if self._closed or proc is None or proc.stdin is None:
            raise RpcClosedError("pedacito rpc is not running")
        line = json.dumps(frame, ensure_ascii=False, default=str)
        if len(line) > MAX_LINE:
            raise RpcError(f"request line exceeds {MAX_LINE} characters")
        async with self._write_lock:
            try:
                proc.stdin.write((line + "\n").encode("utf-8"))
                await proc.stdin.drain()
            except (OSError, ValueError) as exc:
                raise RpcClosedError(
                    f"could not write to pedacito rpc: {exc}") from exc

    async def _next_frame(self, deadline: float) -> dict[str, Any]:
        assert self._queue is not None
        remaining = max(0.01, deadline - _monotonic())
        try:
            item = await asyncio.wait_for(self._queue.get(), timeout=remaining)
        except asyncio.TimeoutError:
            raise RpcTimeoutError(
                f"no response within {self.timeout_s:g}s "
                f"(stderr tail: {self.stderr_tail()})") from None
        if item is _EOF:
            raise RpcClosedError(
                "pedacito rpc closed before the terminal frame "
                f"(stderr tail: {self.stderr_tail()})")
        if isinstance(item, RpcError):
            raise item
        return item

    def stderr_tail(self, limit: int = 5) -> str:
        lines = list(self._stderr_tail)[-max(1, limit):]
        return " | ".join(lines) if lines else "(no stderr)"

    async def _request(
        self, method: str, params: dict[str, Any] | None = None,
        *, timeout_s: float | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        if not self._started or not self._worker_alive():
            await self.start()
        req_id = await self._new_id()
        await self._write({"id": req_id, "method": method,
                           "params": dict(params or {})})
        deadline = _monotonic() + max(0.1, float(timeout_s or self.timeout_s))
        summary: dict[str, Any] | None = None
        while True:
            frame = await self._next_frame(deadline)
            if (frame.get("kind") == "rpc_response"
                    and frame.get("id") == req_id):
                return frame, summary
            if frame.get("kind") == "result" and frame.get("id") == req_id:
                summary = frame
            if frame.get("kind") == "reply" and frame.get("id") == req_id:
                summary = summary or frame

    async def _result(self, method: str,
                      params: dict[str, Any] | None = None) -> dict[str, Any]:
        frame, _summary = await self._request(method, params)
        if not frame.get("ok"):
            raise RpcError(str(frame.get("error") or f"{method} failed"), frame)
        result = frame.get("result")
        return dict(result) if isinstance(result, dict) else {}

    async def hello(self) -> dict[str, Any]:
        return await self._result("hello")

    async def status(self) -> dict[str, Any]:
        return await self._result("status")

    async def usage(self, *, scope: str = "session", timezone: str = "UTC",
                    session_id: str | None = None,
                    root_task_id: str | None = None,
                    tree: str | None = None,
                    project_id: str | None = None,
                    campaign_id: str | None = None,
                    day: str | None = None,
                    breakdowns: list[str] | tuple[str, ...] | str | None = None,
                    include_comparison: bool = False,
                    **extra: Any) -> UsageReport:
        params = _usage_params(
            scope=scope, timezone=timezone, session_id=session_id,
            root_task_id=root_task_id, tree=tree, project_id=project_id,
            campaign_id=campaign_id, day=day, breakdowns=breakdowns,
            include_comparison=include_comparison, **extra)
        return UsageReport.from_payload(await self._result("usage", params))

    async def ask(self, task: str, *, apply: bool = False, refine: bool = False,
                  plan: bool | None = None, events: bool = True,
                  strict_cost: bool | None = None,
                  max_cost: float | None = None,
                  receipt: str | Path | None = None) -> AskResult:
        params: dict[str, Any] = {
            "task": str(task), "apply": bool(apply), "events": bool(events)}
        if refine:
            params["refine"] = True
        if plan is not None:
            params["plan"] = bool(plan)
        _add_budget_ask_params(
            params, strict_cost=strict_cost, max_cost=max_cost,
            receipt=receipt)
        frame, summary = await self._request("ask", params)
        if not frame.get("ok") and summary is None:
            raise RpcError(str(frame.get("error") or "ask failed"), frame)
        payload = _merge_ask_payload(frame, summary)
        result = AskResult.from_payload(
            payload if isinstance(payload, dict) else {},
            raw={"response": frame, "result": summary})
        return _enrich_ask_result(
            result, payload if isinstance(payload, dict) else {})

    async def ask_stream(
        self, task: str, *, apply: bool = False, refine: bool = False,
        plan: bool | None = None,
        strict_cost: bool | None = None,
        max_cost: float | None = None,
        receipt: str | Path | None = None,
    ) -> AsyncIterator[RpcEvent]:
        if not self._started or not self._worker_alive():
            await self.start()
        req_id = await self._new_id()
        params: dict[str, Any] = {
            "task": str(task), "apply": bool(apply), "events": True}
        if refine:
            params["refine"] = True
        if plan is not None:
            params["plan"] = bool(plan)
        _add_budget_ask_params(
            params, strict_cost=strict_cost, max_cost=max_cost,
            receipt=receipt)
        await self._write({"id": req_id, "method": "ask", "params": params})
        deadline = _monotonic() + self.timeout_s
        while True:
            frame = await self._next_frame(deadline)
            yield RpcEvent.from_frame(frame)
            if (frame.get("kind") == "rpc_response"
                    and frame.get("id") == req_id):
                return

    async def explain(self, question: str, *, strict_cost: bool | None = None,
                      max_cost: float | None = None,
                      receipt: str | Path | None = None) -> str:
        params: dict[str, Any] = {"question": str(question)}
        _add_budget_ask_params(
            params, strict_cost=strict_cost, max_cost=max_cost,
            receipt=receipt)
        result = await self._result("explain", params)
        return str(result.get("reply") or "")

    async def steer(self, text: str) -> dict[str, Any]:
        return await self._result("steer", {"text": str(text)})

    async def permission_reply(self, request_id: str,
                               decision: str) -> dict[str, Any]:
        return await self._result(
            "permission_reply",
            {"request_id": str(request_id), "decision": str(decision)})

    async def cancel(self) -> dict[str, Any]:
        return await self._result("cancel")

    async def consolidate(self) -> dict[str, Any]:
        return await self._result("consolidate")

    async def switch_profile(self, profile: str, *,
                             kind: str = "main") -> dict[str, Any]:
        return await self._result(
            "switch_profile", {"profile": str(profile), "kind": str(kind)})

    # -- WP-9621 workstream B: owner-only session cutover controls ---------
    # Async mirror of the synchronous client: zero inference, structured
    # wp9621.error.v1 failures as CutoverError, caller-declared postures for
    # descendant/read-only/project-controlled clients.

    async def _cutover_request(self, method: str,
                               params: dict[str, Any] | None = None,
                               ) -> dict[str, Any]:
        frame, _summary = await self._request(method, params)
        _cutover_raise(frame, method)
        result = frame.get("result")
        return dict(result) if isinstance(result, dict) else {}

    async def cutover_status(self, **auth: Any) -> dict[str, Any]:
        """Read the canonical cutover state.  Zero inference."""
        return await self._cutover_request(
            "cutover_status", _cutover_auth_params(**auth))

    async def cutover_preview(self, policy: dict[str, Any],
                              **auth: Any) -> dict[str, Any]:
        """Owner-only dry-run preview.  Zero inference."""
        params = _cutover_auth_params(**auth)
        params["policy"] = dict(policy)
        return await self._cutover_request("cutover_preview", params)

    async def cutover_save(self, policy: dict[str, Any], *,
                           expected_revision: int,
                           explicit_stage: int | None = None,
                           **auth: Any) -> dict[str, Any]:
        """Owner-only authorize/save with compare-and-swap."""
        params = _cutover_auth_params(**auth)
        params["policy"] = dict(policy)
        params["expected_revision"] = int(expected_revision)
        if explicit_stage is not None:
            params["explicit_stage"] = int(explicit_stage)
        return await self._cutover_request("cutover_save", params)

    async def cutover_edit(self, policy: dict[str, Any], *,
                           expected_revision: int,
                           resulting_stage: int,
                           **auth: Any) -> dict[str, Any]:
        """Explicit owner stage edit."""
        params = _cutover_auth_params(**auth)
        params["policy"] = dict(policy)
        params["expected_revision"] = int(expected_revision)
        params["resulting_stage"] = int(resulting_stage)
        return await self._cutover_request("cutover_edit", params)

    async def cutover_disable(self, *, expected_revision: int,
                              **auth: Any) -> dict[str, Any]:
        """Owner-only disable preserving history, liability and hard caps."""
        params = _cutover_auth_params(**auth)
        params["expected_revision"] = int(expected_revision)
        return await self._cutover_request("cutover_disable", params)

    async def cutover_resume(self, *, expected_revision: int | None = None,
                             expected_stage_revision: int | None = None,
                             resume_stage: int | None = None,
                             **auth: Any) -> dict[str, Any]:
        """Owner-only monotonic resume from a resumable pause."""
        params = _cutover_auth_params(**auth)
        if expected_revision is not None:
            params["expected_revision"] = int(expected_revision)
        if expected_stage_revision is not None:
            params["expected_stage_revision"] = int(expected_stage_revision)
        if resume_stage is not None:
            params["resume_stage"] = int(resume_stage)
        return await self._cutover_request("cutover_resume", params)


class _Eof:
    """Sentinel object: one stdout reader per client, so a module singleton."""


_EOF = _Eof()


def _monotonic() -> float:
    # Resolved through the module namespace so a test can monkeypatch the
    # clock without re-importing the client.
    return time.monotonic()
