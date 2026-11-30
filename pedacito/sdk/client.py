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
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from .. import rpc as rpc_mod
from .types import (
    AskResult,
    PermissionRequest,
    ProtocolMismatchError,
    RpcClosedError,
    RpcError,
    RpcEvent,
    RpcTimeoutError,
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

#: The SDK targets this protocol generation. The server may be older within
#: the same major generation (all 0.x methods are additive); a newer minor is
#: refused because its extra frames could be misread.
PROTOCOL_VERSION = rpc_mod.PROTOCOL_VERSION
DEFAULT_TIMEOUT = 300.0
MAX_LINE = rpc_mod.MAX_LINE
_STDERR_TAIL = 40


def _split_version(value: str) -> tuple[int, int]:
    parts = str(value or "").strip().split(".")
    try:
        return int(parts[0]), int(parts[1] if len(parts) > 1 else 0)
    except (TypeError, ValueError) as exc:
        raise ProtocolMismatchError(
            f"server reported an unparseable protocol version {value!r}"
        ) from exc


def check_protocol(server_version: str,
                   expected: str = PROTOCOL_VERSION) -> None:
    """Raise :class:`ProtocolMismatchError` unless ``server_version`` is usable.

    Compatibility rule: the major generation must match and the server minor
    must not be newer than the client's (a newer server may emit frames this
    client does not know). Older 0.x servers remain accepted because the
    server keeps every 0.4.0 method and frame unchanged.
    """
    s_major, s_minor = _split_version(server_version)
    e_major, e_minor = _split_version(expected)
    if s_major != e_major or s_minor > e_minor:
        raise ProtocolMismatchError(
            f"server speaks protocol {server_version!r}; this SDK speaks "
            f"{expected!r} (major must match and the server must not be newer)")


def build_argv(
    project: str | Path = ".",
    *,
    profile: str | None = None,
    config_path: str | Path | None = None,
    python_exe: str | None = None,
) -> list[str]:
    """The argv-only command that starts a warm RPC session.

    ``shell=False`` is the caller's responsibility and every code path here
    uses it. ``python_exe`` lets a virtualenv or a test harness choose the
    interpreter explicitly instead of relying on ``sys.executable``.
    """
    exe = str(python_exe or sys.executable)
    root = Path(project).expanduser()
    argv = [exe, "-m", "pedacito", "rpc", root.as_posix()]
    if profile:
        argv.extend(["--profile", str(profile)])
    if config_path:
        argv.extend(["--config",
                     Path(config_path).expanduser().as_posix()])
    return argv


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
    ) -> None:
        self.project = Path(project).expanduser()
        self.profile = profile
        self.config_path = config_path
        self.python_exe = python_exe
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
                          python_exe=self.python_exe)

    def _spawn_env(self) -> dict[str, str]:
        env = dict(os.environ if self.env is None else self.env)
        env.setdefault("PYTHONUNBUFFERED", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
        return env

    def _cwd(self) -> str | None:
        try:
            return str(self.project.resolve()) if self.project.is_dir() else None
        except OSError:
            return None

    def start(self) -> dict[str, Any]:
        """Spawn the server (once) and verify its protocol version."""
        if self._closed:
            raise RpcClosedError("this client was closed; create a new one")
        if self._started:
            return self.hello_result
        try:
            self._proc = subprocess.Popen(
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
        self._started = True
        self._stdout_thread = threading.Thread(
            target=self._read_stdout, name="pedacito-sdk-out", daemon=True)
        self._stderr_thread = threading.Thread(
            target=self._read_stderr, name="pedacito-sdk-err", daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()
        atexit.register(self.close)
        try:
            hello = self.hello()
            check_protocol(str(hello.get("protocol_version") or ""))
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
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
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
        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=2.0)
        self._proc = None

    # -- streams -------------------------------------------------------- #
    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                text = line.rstrip("\r\n")
                if text:
                    self._stderr_tail.append(text[:2000])
        except (OSError, ValueError):
            pass

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                if len(line) > MAX_LINE:
                    self._queue.put(RpcError(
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
            self._queue.put(_EOF)

    def _dispatch_event(self, frame: dict[str, Any]) -> None:
        if self.on_event is not None:
            try:
                self.on_event(RpcEvent.from_frame(frame))
            except Exception:
                pass
        self._queue.put(frame)

    def _answer_permission(self, frame: dict[str, Any]) -> None:
        request = PermissionRequest.from_frame(frame)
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
        if not self._started:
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

    def ask(self, task: str, *, apply: bool = False, refine: bool = False,
            plan: bool | None = None, events: bool = True) -> AskResult:
        params: dict[str, Any] = {
            "task": str(task), "apply": bool(apply), "events": bool(events)}
        if refine:
            params["refine"] = True
        if plan is not None:
            params["plan"] = bool(plan)
        frame, summary = self._request("ask", params)
        if not frame.get("ok") and summary is None:
            raise RpcError(str(frame.get("error") or "ask failed"), frame)
        payload = summary if summary is not None else frame.get("result")
        return AskResult.from_payload(
            payload if isinstance(payload, dict) else {},
            raw={"response": frame, "result": summary})

    def explain(self, question: str) -> str:
        result = self._result("explain", {"question": str(question)})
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
    ) -> None:
        self.project = Path(project).expanduser()
        self.profile = profile
        self.config_path = config_path
        self.python_exe = python_exe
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
                          python_exe=self.python_exe)

    def _spawn_env(self) -> dict[str, str]:
        env = dict(os.environ if self.env is None else self.env)
        env.setdefault("PYTHONUNBUFFERED", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
        return env

    def _cwd(self) -> str | None:
        try:
            return str(self.project.resolve()) if self.project.is_dir() else None
        except OSError:
            return None

    async def start(self) -> dict[str, Any]:
        if self._closed:
            raise RpcClosedError("this client was closed; create a new one")
        if self._started:
            return self.hello_result
        try:
            self._proc = await asyncio.create_subprocess_exec(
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
        self._started = True
        self._queue = asyncio.Queue()
        self._write_lock = asyncio.Lock()
        self._id_lock = asyncio.Lock()
        self._tasks = [
            asyncio.create_task(self._read_stdout(),
                                name="pedacito-sdk-out"),
            asyncio.create_task(self._read_stderr(),
                                name="pedacito-sdk-err"),
        ]
        try:
            hello = await self.hello()
            check_protocol(str(hello.get("protocol_version") or ""))
        except BaseException:
            await self.close()
            raise
        self.hello_result = hello
        return hello

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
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
        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        self._proc = None

    async def _read_stderr(self) -> None:
        proc = self._proc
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

    async def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                if len(line) > MAX_LINE:
                    self._queue.put_nowait(
                        RpcError(f"server line exceeds {MAX_LINE} characters"))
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
                await self._dispatch_event(frame)
        except (OSError, ValueError, asyncio.CancelledError):
            pass
        finally:
            if self._queue is not None:
                self._queue.put_nowait(_EOF)

    async def _dispatch_event(self, frame: dict[str, Any]) -> None:
        if self.on_event is not None:
            try:
                result = self.on_event(RpcEvent.from_frame(frame))
                if inspect.isawaitable(result):
                    await result
            except Exception:
                pass
        if self._queue is not None:
            self._queue.put_nowait(frame)

    async def _answer_permission(self, frame: dict[str, Any]) -> None:
        request = PermissionRequest.from_frame(frame)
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
        if not self._started:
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

    async def ask(self, task: str, *, apply: bool = False, refine: bool = False,
                  plan: bool | None = None, events: bool = True) -> AskResult:
        params: dict[str, Any] = {
            "task": str(task), "apply": bool(apply), "events": bool(events)}
        if refine:
            params["refine"] = True
        if plan is not None:
            params["plan"] = bool(plan)
        frame, summary = await self._request("ask", params)
        if not frame.get("ok") and summary is None:
            raise RpcError(str(frame.get("error") or "ask failed"), frame)
        payload = summary if summary is not None else frame.get("result")
        return AskResult.from_payload(
            payload if isinstance(payload, dict) else {},
            raw={"response": frame, "result": summary})

    async def ask_stream(
        self, task: str, *, apply: bool = False, refine: bool = False,
        plan: bool | None = None,
    ) -> AsyncIterator[RpcEvent]:
        if not self._started:
            await self.start()
        req_id = await self._new_id()
        params: dict[str, Any] = {
            "task": str(task), "apply": bool(apply), "events": True}
        if refine:
            params["refine"] = True
        if plan is not None:
            params["plan"] = bool(plan)
        await self._write({"id": req_id, "method": "ask", "params": params})
        deadline = _monotonic() + self.timeout_s
        while True:
            frame = await self._next_frame(deadline)
            yield RpcEvent.from_frame(frame)
            if (frame.get("kind") == "rpc_response"
                    and frame.get("id") == req_id):
                return

    async def explain(self, question: str) -> str:
        result = await self._result("explain", {"question": str(question)})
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


class _Eof:
    """Sentinel object: one stdout reader per client, so a module singleton."""


_EOF = _Eof()


def _monotonic() -> float:
    # Resolved through the module namespace so a test can monkeypatch the
    # clock without re-importing the client.
    return time.monotonic()
