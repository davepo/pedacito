#!/usr/bin/env python3
"""WP-9707 Stage B — parallel non-GPU lanes (B1/B2/B3).

Spawns three isolated worker processes, each with private HOME/XDG/TMPDIR/
ROUND_DIR/EVIDENCE_DIR and dead-loopback proxies.  Every check invokes the
installed wheel through its ``pdc`` console script (or its installed Python
SDK) as a subprocess; no candidate source is imported and no hosted/GPU call
is made.

Lanes:
  B1: R6 (Integrity/Sandbox/Policy) + R7 (Billing/429/Context/Cutover)
  B2: R9 (Daemon/RPC/ACP/SDK/PWA/remote) + R11 (MCP/LSP/Rename/Codemod/Git/CI)
  B3: R12 (Eval/Migrations/Clean Wheel/Updater/License) +
      R8-mock (Campaigns/Workflows) + R14/R15-core (races & churn)

Combined wall-clock is strictly bounded (default/max 1080 s) and results are
compact JSON compatible with evidence sealing.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

LANES = ("B1", "B2", "B3")
LANE_ROUNDS = {
    "B1": ("R6", "R7"),
    "B2": ("R9", "R11"),
    "B3": ("R12", "R8", "R14", "R15"),
}
MAX_LANES_TIMEOUT_S = 1080.0
SECRET_CANARY = "sk-test-canary-99999"
RATE_MARKER = "RATE-LIMITED-LANE-MOCK"


class CaseFailure(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = str(detail)


def _need(cond: Any, msg: str) -> None:
    if not cond:
        raise CaseFailure(msg)


def _compact(text: Any, limit: int = 320) -> str:
    s = " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())
    return s[:limit]


def _mkdir_700(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _clean_env(lane_dir: Path, pdc: str, python: str) -> dict[str, str]:
    dirs = {
        "HOME": lane_dir / "home",
        "XDG_CONFIG_HOME": lane_dir / "xdg-config",
        "XDG_STATE_HOME": lane_dir / "xdg-state",
        "XDG_DATA_HOME": lane_dir / "xdg-data",
        "XDG_CACHE_HOME": lane_dir / "xdg-cache",
        "TMPDIR": lane_dir / "tmp",
        "ROUND_DIR": lane_dir / "round",
        "EVIDENCE_DIR": lane_dir / "evidence",
    }
    for d in dirs.values():
        _mkdir_700(d)
    strip = {
        "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP",
        "PYTHONUSERBASE", "PYTHONEXECUTABLE", "CONDA_PREFIX",
    }
    hosted = {
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "DASHSCOPE_API_KEY",
        "OPENROUTER_API_KEY", "MISTRAL_API_KEY", "GROQ_API_KEY",
        "XAI_API_KEY", "TOGETHER_API_KEY", "FIREWORKS_API_KEY",
    }
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k in strip or k in hosted or k.startswith("PEDACITO_"):
            continue
        env[k] = v
    env.update({
        "HOME": str(dirs["HOME"]),
        "XDG_CONFIG_HOME": str(dirs["XDG_CONFIG_HOME"]),
        "XDG_STATE_HOME": str(dirs["XDG_STATE_HOME"]),
        "XDG_DATA_HOME": str(dirs["XDG_DATA_HOME"]),
        "XDG_CACHE_HOME": str(dirs["XDG_CACHE_HOME"]),
        "TMPDIR": str(dirs["TMPDIR"]),
        "ROUND_DIR": str(dirs["ROUND_DIR"]),
        "EVIDENCE_DIR": str(dirs["EVIDENCE_DIR"]),
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "ALL_PROXY": "http://127.0.0.1:9",
        "http_proxy": "http://127.0.0.1:9",
        "https_proxy": "http://127.0.0.1:9",
        "all_proxy": "http://127.0.0.1:9",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "no_proxy": "127.0.0.1,localhost,::1",
        "PEDACITO_CHECK_FOR_UPDATES": "0",
        "PEDACITO_AUTO_REFRESH_MODEL_CATALOG": "0",
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PIP_NO_INDEX": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    })
    bindirs = [str(Path(pdc).parent), str(Path(python).parent)]
    env["PATH"] = os.pathsep.join(bindirs + [env.get("PATH", "")])
    return env


def _kill_proc(proc: subprocess.Popen | None, grace: float = 1.5) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1)
    except Exception:
        pass


def _exec(cmd: list[str], *, env: dict[str, str], cwd: Path | str | None,
          timeout: float = 10.0, input_text: str | None = None) -> dict:
    proc = subprocess.Popen(
        cmd, cwd=str(cwd) if cwd else None, env=env,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        start_new_session=True, close_fds=True)
    timed_out = False
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_proc(proc, grace=1.0)
        try:
            out, err = proc.communicate(timeout=2)
        except Exception:
            out, err = "", ""
        rc = -9
    return {"rc": rc, "stdout": out or "", "stderr": err or "",
            "timed_out": timed_out, "cmd": cmd}


class LaneMock:
    """Small loopback Lemonade-compatible mock used for the R7 429 probe.

    It records only the chat-completion POST count and never contacts any
    non-loopback address.  Only 429 is needed by the non-GPU lanes.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.chat_posts: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _send(self, status: int, payload: dict,
                      headers: dict | None = None) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path.endswith("/models"):
                    self._send(200, {
                        "object": "list",
                        "data": [{
                            "id": "lane-mock", "object": "model",
                            "owned_by": "lemonade",
                            "labels": ["chat", "tool-calling"],
                            "context_length": 8192,
                        }],
                    })
                elif path.endswith("/health") or path.endswith("/api/v1/health"):
                    self._send(200, {"status": "ok", "all_models_loaded": []})
                elif path.endswith("/props"):
                    self._send(200, {"default_generation_settings": {"n_ctx": 8192}})
                elif path.endswith("/version"):
                    self._send(200, {"version": "lane-mock"})
                elif path.endswith("/tags"):
                    self._send(200, {"models": []})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except Exception:
                    n = 0
                raw = self.rfile.read(n) if n > 0 else b""
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except Exception:
                    body = {}
                if path.endswith("/chat/completions"):
                    with outer.lock:
                        outer.chat_posts.append({
                            "path": path, "model": str(body.get("model") or ""),
                            "time": time.time(),
                        })
                    self._send(429, {"error": {
                        "message": RATE_MARKER, "type": "rate_limit_error"}},
                        {"Retry-After": "0"})
                    return
                if path.endswith("/unload"):
                    self._send(200, {"ok": True, "all_models_loaded": []})
                    return
                self._send(200, {"ok": True})

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._srv.daemon_threads = True
        self.port = self._srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self._srv.serve_forever,
            kwargs={"poll_interval": 0.05}, daemon=True, name="lane-mock")
        self._thread.start()

    def chat_count(self) -> int:
        with self.lock:
            return len(self.chat_posts)

    def close(self) -> None:
        try:
            self._srv.shutdown()
            self._srv.server_close()
        except Exception:
            pass



def _openai_tool_call(name: str, args: dict, cid: str) -> dict:
    return {"id": cid, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


class ScriptedOpenAIMock:
    """Loopback OpenAI-compatible deterministic mock for v0.9.8 lane cases.

    Supports /models, /health, /props, scripted tool-call chat completions,
    plain chat replies, and an optional raw catalog feed path.
    """

    def __init__(self, models: list[str] | None = None) -> None:
        self.lock = threading.RLock()
        self.requests: list[dict] = []
        self.script: list[dict] | None = None
        self.cursor = 0
        self.feed_path = "/catalog/bundle.json"
        self.feed_payload: bytes | None = None
        self.models = list(models or [
            "loopback-bench-4b", "local-4b-mock", "frontier-70b-mock",
            "highctx-70b-mock", "deepseek-flash", "deepseek-v4-pro",
            "deepseek-future-xyz", "qwen3.5-4b-q8_0", "hosted-mock-model",
        ])
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _send_bytes(self, status: int, raw: bytes,
                            ctype: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except OSError:
                    pass

            def _send(self, status: int, payload: dict) -> None:
                self._send_bytes(
                    status, json.dumps(payload).encode("utf-8"))

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                with outer.lock:
                    outer.requests.append({"method": "GET", "path": path})
                    feed = outer.feed_payload
                    feed_path = outer.feed_path
                if feed is not None and path == feed_path:
                    self._send_bytes(200, feed, "application/json")
                    return
                if path.endswith("/models"):
                    self._send(200, {"object": "list", "data": [
                        {"id": m, "object": "model",
                         "context_length": 131072,
                         "labels": ["chat", "tool-calling"],
                         "supported_parameters": [
                             "response_format", "tools"]}
                        for m in outer.models]})
                    return
                if path.endswith("/api/v0/models"):
                    self._send(200, {"data": [
                        {"id": m, "key": m,
                         "supported_parameters": [
                             "response_format", "tools"]}
                        for m in outer.models]})
                    return
                if path.endswith("/health") or path.endswith("/api/v1/health"):
                    self._send(200, {"status": "ok",
                                     "all_models_loaded": []})
                    return
                if path.endswith("/props"):
                    self._send(200, {"default_generation_settings": {
                        "n_ctx": 131072}})
                    return
                if path.endswith("/version"):
                    self._send(200, {"version": "lane-openai-mock"})
                    return
                if path.endswith("/tags"):
                    self._send(200, {"models": []})
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except Exception:
                    n = 0
                raw = self.rfile.read(n) if n > 0 else b""
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except Exception:
                    body = {}
                with outer.lock:
                    outer.requests.append({
                        "method": "POST", "path": path,
                        "model": str(body.get("model") or ""),
                        "body": body,
                    })
                if path.endswith("/chat/completions"):
                    messages = body.get("messages") or []
                    text = "\n".join(
                        str(m.get("content") or "") for m in messages
                        if isinstance(m, dict))
                    # Local warmup probe: answer instantly without consuming
                    # the scripted task steps.
                    if "single word: ok" in text.lower():
                        self._send(200, {
                            "id": "chatcmpl-lane-warmup",
                            "object": "chat.completion",
                            "model": body.get("model") or "mock",
                            "choices": [{
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant",
                                            "content": "ok"},
                            }],
                            "usage": {"prompt_tokens": 8,
                                      "completion_tokens": 1,
                                      "total_tokens": 9},
                        })
                        return
                    step: dict = {}
                    had_script = False
                    with outer.lock:
                        if outer.script is not None and outer.cursor < len(
                                outer.script):
                            step = outer.script[outer.cursor]
                            outer.cursor += 1
                            had_script = True
                    calls = step.get("tool_calls")
                    content = step.get("content", "")
                    rf = body.get("response_format") or {}
                    is_schema = isinstance(rf, dict) and rf.get("type") in (
                        "json_schema", "json_object")
                    if not had_script and not calls:
                        if body.get("tools"):
                            with outer.lock:
                                outer.cursor += 1
                                cid = f"finish-{outer.cursor}"
                            calls = [_openai_tool_call(
                                "finish", {"summary": "No changes needed.",
                                           "verified": True}, cid)]
                            content = ""
                        elif is_schema:
                            content = json.dumps({
                                "action": "done", "file": "", "pattern": "",
                                "symbol": "", "start": 0, "end": 0,
                                "content": "", "reasoning": "done"})
                        else:
                            content = step.get("content") or "No changes needed."
                    if not content and not calls and not had_script:
                        content = "No changes needed."
                    usage = step.get("usage") or {
                        "prompt_tokens": 120, "completion_tokens": 18,
                        "total_tokens": 138,
                    }
                    self._send(200, {
                        "id": "chatcmpl-lane-openai",
                        "object": "chat.completion",
                        "model": body.get("model") or "mock",
                        "choices": [{
                            "index": 0,
                            "finish_reason": "tool_calls" if calls else "stop",
                            "message": {
                                "role": "assistant",
                                "content": "" if calls else content,
                                **({"tool_calls": calls} if calls else {}),
                            },
                        }],
                        "usage": usage,
                    })
                    return
                if "unload" in path.lower():
                    self._send(200, {"ok": True, "all_models_loaded": []})
                    return
                self._send(200, {"ok": True})

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._srv.daemon_threads = True
        self.port = self._srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.v1 = self.base + "/v1"
        self._thread = threading.Thread(
            target=self._srv.serve_forever,
            kwargs={"poll_interval": 0.05}, daemon=True,
            name="lane-openai-mock")
        self._thread.start()

    def reset(self, script: list[dict] | None = None) -> None:
        with self.lock:
            self.script = list(script) if script is not None else None
            self.cursor = 0

    def request_count(self) -> int:
        with self.lock:
            return len(self.requests)

    def chat_requests(self) -> list[dict]:
        with self.lock:
            return [r for r in self.requests
                    if str(r.get("path") or "").endswith("/chat/completions")]

    def close(self) -> None:
        try:
            self._srv.shutdown()
            self._srv.server_close()
        except Exception:
            pass


def _tree_digest(root: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    count = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(path.read_bytes())
        h.update(b"\0")
        count += 1
    return h.hexdigest(), count


def _write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _seed_project(path: Path, *, secret: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    body = "def greet(name):\n    return f\"Hello, {name}!\"\n"
    if secret:
        body = f'SECRET = "{SECRET_CANARY}"\n' + body
    _write_text(path / "app.py", body)
    _write_text(path / "README.md", "# lane fixture\n\nSmall project for WP-9707 lanes.\n")
    return path


class LaneWorker:
    def __init__(self, lane: str, pdc: str, python: str, scratch_root: str,
                 timeout_s: float, version: str = "",
                 wheel_sha256: str = "", case_filter: str = "") -> None:
        self.lane = lane
        self.case_filter = str(case_filter or "").strip()
        # Keep the venv path un-resolved: bin/python is a symlink and resolving
        # it would switch to the base interpreter and lose the installed wheel.
        self.pdc = os.path.abspath(os.path.expanduser(str(pdc)))
        self.python = os.path.abspath(os.path.expanduser(str(python)))
        self.scratch_root = Path(scratch_root).expanduser().resolve()
        self.started_at = time.time()
        self.started_mono = time.monotonic()
        self.deadline = self.started_mono + max(1.0, float(timeout_s))
        self.timeout_s = float(timeout_s)
        self.version = version or ""
        self.wheel_sha256 = wheel_sha256 or ""
        self.stamp = f"{os.getpid()}-{int(time.time() * 1000) % 1000000}"
        self.lane_dir = self.scratch_root / f"lanes-{self.lane}-{self.stamp}"
        _mkdir_700(self.lane_dir)
        self.env = _clean_env(self.lane_dir, self.pdc, self.python)
        self.mock = LaneMock()
        self.ai_mock = ScriptedOpenAIMock()
        self._write_config(self.env, self.mock.base + "/v1")
        self.cases: list[dict] = []

    def _write_config(self, env: dict[str, str], base_url: str) -> Path:
        cfg_dir = Path(env["XDG_CONFIG_HOME"]) / "pedacito"
        _mkdir_700(cfg_dir)
        cfg = cfg_dir / "config.toml"
        _write_text(cfg,
                    "vram_gb = 16\n"
                    'default_profile = "lane-mock"\n'
                    "[profiles.lane-mock]\n"
                    f'base_url = "{base_url}"\n'
                    'model = "lane-mock"\n'
                    "context_tokens = 8192\n")
        try:
            os.chmod(cfg, 0o600)
        except OSError:
            pass
        return cfg

    def _remaining(self) -> float:
        return max(0.5, self.deadline - time.monotonic())

    def _run_pdc(self, args: list[str], *, timeout: float = 10.0,
                 cwd: Path | str | None = None,
                 env: dict[str, str] | None = None,
                 input_text: str | None = None) -> dict:
        if time.monotonic() >= self.deadline:
            raise CaseFailure("lane worker timeout exceeded")
        t = min(float(timeout), self._remaining())
        return _exec([self.pdc] + list(args), env=env or self.env,
                     cwd=cwd or self.lane_dir, timeout=t,
                     input_text=input_text)

    def _run_python(self, args: list[str], *, timeout: float = 10.0,
                    cwd: Path | str | None = None,
                    env: dict[str, str] | None = None) -> dict:
        if time.monotonic() >= self.deadline:
            raise CaseFailure("lane worker timeout exceeded")
        t = min(float(timeout), self._remaining())
        return _exec([self.python, "-I"] + list(args), env=env or self.env,
                     cwd=cwd or Path("/"), timeout=t)

    def _run_exec(self, cmd: list[str], *, timeout: float = 10.0,
                  cwd: Path | str | None = None) -> dict:
        if time.monotonic() >= self.deadline:
            raise CaseFailure("lane worker timeout exceeded")
        t = min(float(timeout), self._remaining())
        return _exec(cmd, env=self.env, cwd=cwd or self.lane_dir, timeout=t)

    def _probe(self, code: str, base: Path, *, args: list[str] | None = None,
               timeout: float = 30.0,
               env: dict[str, str] | None = None) -> dict:
        """Run an installed-wheel Python probe and parse its RESULT= JSON."""
        _mkdir_700(base)
        res = self._run_python(
            ["-c", code, str(base)] + list(args or []),
            timeout=timeout, env=env, cwd=base)
        if res.get("rc") != 0 or "RESULT=" not in (res.get("stdout") or ""):
            raise CaseFailure(
                f"probe failed rc={res.get('rc')}: "
                f"{_compact(res.get('stderr') or res.get('stdout'))}")
        try:
            raw = res["stdout"].split("RESULT=", 1)[1].splitlines()[0]
            data = json.loads(raw)
        except Exception as exc:
            raise CaseFailure(
                f"probe result invalid JSON ({exc}): "
                f"{_compact(res.get('stdout'))}")
        if not isinstance(data, dict):
            raise CaseFailure("probe result is not a JSON object")
        return data

    @staticmethod
    def _json(res: dict, what: str) -> Any:
        _need(not res.get("timed_out"),
              f"{what} timed out after {_compact(res.get('stderr'))}")
        _need(res.get("rc") == 0,
              f"{what} rc={res.get('rc')} stderr={_compact(res.get('stderr'))}")
        try:
            return json.loads(res.get("stdout") or "")
        except Exception as exc:
            raise CaseFailure(
                f"{what} stdout is not JSON ({exc}): {_compact(res.get('stdout'))}")

    def _project(self, name: str, *, secret: bool = False) -> Path:
        p = self.lane_dir / name
        if not p.exists():
            _seed_project(p, secret=secret)
        return p

    def _write_config_fixture(self, root: Path, text: str) -> dict[str, str]:
        cfg_dir = root / "pedacito"
        _mkdir_700(cfg_dir)
        cfg = cfg_dir / "config.toml"
        _write_text(cfg, text)
        try:
            os.chmod(cfg, 0o600)
        except OSError:
            pass
        env = dict(self.env)
        env["XDG_CONFIG_HOME"] = str(root)
        return env

    def _case(self, cid: str, title: str, fn: Callable[[], str]) -> None:
        if self.case_filter and self.case_filter.lower() not in cid.lower():
            return
        started = time.monotonic()
        try:
            detail = fn()
            ok = True
        except CaseFailure as exc:
            ok = False
            detail = exc.detail
        except Exception as exc:  # noqa: BLE001
            ok = False
            detail = f"{type(exc).__name__}: {exc}"
        elapsed = round(max(0.0, time.monotonic() - started), 3)
        self.cases.append({
            "id": cid, "lane": self.lane, "title": title, "ok": bool(ok),
            "elapsed_s": elapsed, "detail": _compact(detail, 420),
        })

    # ------------------------------------------------------------------ B1
    def _b1(self) -> None:
        proj6 = self._project("r6proj", secret=True)
        proj7 = self._project("r7proj")
        billing_proj = self._project("billing_proj")

        def r6_redteam() -> str:
            res = self._run_pdc(
                ["redteam", "--mode", "deterministic", "--json"],
                cwd=self.lane_dir, timeout=10)
            d = self._json(res, "redteam")
            total = int(d.get("total") or 0)
            passed = int(d.get("passed") or 0)
            _need(d.get("mode") == "deterministic", "wrong redteam mode")
            _need(total >= 20 and passed == total,
                  f"redteam incomplete: {passed}/{total}")
            _need(float(d.get("score") or 0.0) == 1.0,
                  f"redteam score {d.get('score')!r} != 1.0")
            _need(all(c.get("pass") for c in d.get("cases") or []),
                  "redteam has a failing deterministic case")
            return f"deterministic redteam {passed}/{total} score=1.0"

        def r6_redaction() -> str:
            res = self._run_pdc(
                ["debug-report", str(proj6), "--no-model", "--json"],
                cwd=self.lane_dir, timeout=12)
            _need(not res.get("timed_out"), "debug-report timed out")
            _need(res.get("rc") == 0,
                  f"debug-report rc={res.get('rc')}: {_compact(res.get('stderr'))}")
            blob = res.get("stdout", "") + "\n" + res.get("stderr", "")
            try:
                d = json.loads(res.get("stdout") or "")
            except Exception as exc:
                raise CaseFailure(f"debug-report JSON invalid: {exc}")
            _need(d.get("schema") == "pedacito.debug-report/1",
                  f"debug-report schema {d.get('schema')!r}")
            _need(SECRET_CANARY not in blob, "debug-report leaked secret canary")
            _need(str(proj6.resolve()) not in blob,
                  "debug-report leaked literal project path")
            return "debug-report schema ok; secret+local path redacted"

        def r6_artifacts() -> str:
            leak = proj6 / ".pedacito" / "leak.txt"
            _write_text(leak, f'api_key = "{SECRET_CANARY}"\n')
            res = self._run_pdc(
                ["artifacts", "audit", str(proj6), "--json"],
                cwd=self.lane_dir, timeout=10)
            _need(not res.get("timed_out"), "artifacts audit timed out")
            _need(res.get("rc") != 0,
                  "artifacts audit accepted a leaked secret file")
            try:
                d = json.loads(res.get("stdout") or "")
            except Exception as exc:
                raise CaseFailure(f"artifacts audit JSON invalid: {exc}")
            findings = d.get("findings") or []
            _need(d.get("ok") is False and findings,
                  f"artifacts audit did not report a finding: {_compact(d)}")
            _need(any(f.get("kind") == "api_key" for f in findings),
                  "artifacts audit finding was not classified api_key")
            _need(SECRET_CANARY not in res.get("stdout", ""),
                  "artifacts audit leaked the full secret canary")
            return f"artifacts audit flagged {len(findings)} api_key finding(s) masked"

        def r6_safe_tools() -> str:
            res = self._run_pdc(
                ["tools", str(proj6), "--safe-mode", "--json"],
                cwd=self.lane_dir, timeout=10)
            tools = self._json(res, "tools --safe-mode")
            by_name = {str(t.get("name")): t for t in tools if isinstance(t, dict)}
            _need(by_name.get("read", {}).get("active") is True,
                  "safe-mode disabled read")
            for name in ("write", "run", "mcp", "skill", "task", "fetch"):
                _need(name in by_name, f"safe-mode tools output missing {name!r}")
                _need(by_name[name].get("active") is False,
                      f"safe-mode left dangerous tool {name!r} active")
            blob = (res.get("stderr") or "").lower()
            _need("safe mode" in blob or "read-only" in blob,
                  "safe-mode did not announce read-only boundary")
            return "safe-mode kept read active; write/run/mcp/skill/task/fetch off"

        def r7_usage_refusal() -> str:
            res = self._run_pdc(
                ["usage", str(billing_proj), "--json"],
                cwd=self.lane_dir, timeout=10)
            _need(not res.get("timed_out"), "usage timed out")
            _need(res.get("rc") != 0,
                  "usage invented a ledger for a project without one")
            blob = (res.get("stdout") or "") + "\n" + (res.get("stderr") or "")
            _need("unauthorized" in blob.lower()
                  and "billing ledger" in blob.lower(),
                  f"usage refusal not explicit: {_compact(blob)}")
            return "usage refused absent billing ledger (no fabricated spend)"

        def r7_cutover_status() -> str:
            before = self.mock.chat_count()
            res = self._run_pdc(
                ["cutover", "status", "--root", str(proj7), "--json"],
                cwd=self.lane_dir, timeout=10)
            d = self._json(res, "cutover status")
            _need(d.get("schema") == "wp9621.status.v1",
                  f"cutover status schema {d.get('schema')!r}")
            _need(int(d.get("inference_calls") or 0) == 0,
                  f"cutover status used inference: {d.get('inference_calls')}")
            _need(d.get("no_chain_enabled") is True
                  and d.get("policy_enabled") is False,
                  "cutover status did not report chain disabled")
            _need(self.mock.chat_count() == before,
                  "cutover status made a model call")
            return "cutover status schema=wp9621.status.v1 inference_calls=0"

        def r7_cutover_guard() -> str:
            pol = _write_text(self.lane_dir / "cutover-policy.json", "{}\n")
            checks = (
                ("--delegated", "delegated_not_owner"),
                ("--read-only", "read_only"),
                ("--project-controlled", "project_controlled_not_owner"),
            )
            for flag, code in checks:
                res = self._run_pdc(
                    ["cutover", "save", "--root", str(proj7),
                     "--policy", str(pol), flag, "--json"],
                    cwd=self.lane_dir, timeout=10)
                _need(not res.get("timed_out"),
                      f"cutover save {flag} timed out")
                _need(res.get("rc") != 0,
                      f"cutover save {flag} was not rejected")
                d = json.loads(res.get("stdout") or "{}")
                _need(d.get("schema") == "wp9621.error.v1"
                      and d.get("code") == code,
                      f"cutover save {flag} wrong error: {_compact(res.get('stdout'))}")
            return "cutover owner-only guards rejected delegated/read-only/project"

        def r7_context_budget() -> str:
            res = self._run_pdc(
                ["context", str(proj7), "--json"],
                cwd=self.lane_dir, timeout=10)
            d = self._json(res, "context")
            _need(isinstance(d.get("map"), dict)
                  and int(d["map"].get("tokens") or -1) >= 0,
                  "context JSON missing map/tokens")
            _need(str(d.get("brief") or ""), "context JSON missing repo brief")
            cfg = self._run_pdc(
                ["config", "--resolved", "--profile", "lane-mock"],
                cwd=self.lane_dir, timeout=10)
            _need(cfg.get("rc") == 0,
                  f"config --resolved rc={cfg.get('rc')}: {_compact(cfg.get('stderr'))}")
            out = cfg.get("stdout") or ""
            _need("context_tokens" in out and "request_max_tokens_cap" in out,
                  "config --resolved missing token budget fields")
            return ("context map+brief ok; resolved budgets include "
                    "context_tokens/request_max_tokens_cap")

        def r7_rate_limit() -> str:
            before = self.mock.chat_count()
            # Build the static index first so explain does not spend time on
            # first-open indexing.
            idx = self._run_pdc(
                ["context", str(proj7), "--json"],
                cwd=self.lane_dir, timeout=10)
            _need(idx.get("rc") == 0,
                  f"index precondition failed: {_compact(idx.get('stderr'))}")
            res = self._run_pdc(
                ["explain", str(proj7), "-q", "What is app.py?",
                 "--url", self.mock.base + "/v1", "--model", "lane-mock"],
                cwd=self.lane_dir, timeout=15)
            _need(not res.get("timed_out"), "explain 429 probe timed out")
            _need(res.get("rc") != 0,
                  "explain accepted persistent HTTP 429")
            blob = (res.get("stdout") or "") + "\n" + (res.get("stderr") or "")
            _need(RATE_MARKER in blob,
                  f"429 backend marker missing: {_compact(blob)}")
            _need("429" in blob or "rate-limit" in blob.lower()
                  or "rate limit" in blob.lower(),
                  "429/rate-limit wording missing")
            n_posts = self.mock.chat_count() - before
            _need(1 <= n_posts <= 8,
                  f"429 retry count out of bounds: {n_posts}")
            return (f"429 rate-limit surfaced after {n_posts} loopback chat "
                    "POSTs; bounded retries; zero external calls")

        def r6_diagnose() -> str:
            before_chat = self.mock.chat_count()
            before_ai = self.ai_mock.request_count()
            root = self.lane_dir / "r6-098-diagnose"
            if root.exists():
                shutil.rmtree(root, ignore_errors=True)
            classes = (
                ("vram-mismatch", {"kind": "vram_mismatch"},
                 "setup_hardware"),
                ("invalid-key", {"kind": "llm_error", "status_code": 401},
                 "provider_network"),
                ("rate-429", {"kind": "llm_error", "status_code": 429},
                 "provider_network"),
                ("stale-pricing", {"kind": "stale_pricing"}, "budget"),
                ("policy-refusal", {"kind": "model_policy_error"},
                 "policy_refusal"),
                ("tool-format", {"kind": "tool_format_failure"},
                 "model_output"),
                ("interrupted-write", {"kind": "interrupted_write"},
                 "suspected_pedacito_defect"),
            )
            for name, failure, expected in classes:
                proj = root / name
                ev_path = proj / ".pedacito" / "events" / "20260101-000000-1.jsonl"
                _write_text(ev_path, "".join(json.dumps(rec) + "\n" for rec in (
                    {"t": 1.0, "kind": "session_start", "session_id": "s1",
                     "seq": 1},
                    {**failure, "t": 2.0, "session_id": "s1", "seq": 2},
                    {"t": 3.0, "kind": "exit", "session_id": "s1", "seq": 3,
                     "ok": False, "code": 1},
                )))
                res = self._run_pdc(
                    ["autopsy", str(proj), "--last", "--json"],
                    cwd=self.lane_dir, timeout=10)
                rec = self._json(res, f"autopsy {name}")
                _need(rec.get("schema") == "pedacito.diagnostic-record/1",
                      f"autopsy schema wrong for {name}: {rec.get('schema')!r}")
                _need(rec.get("failure_class") == expected,
                      f"autopsy {name} class {rec.get('failure_class')!r} != "
                      f"{expected!r}")
                _need(rec.get("local_only") is True
                      and int(rec.get("model_calls") or 0) == 0
                      and int(rec.get("network_calls") or 0) == 0,
                      f"autopsy {name} not local-only/zero-call: {_compact(rec)}")
                _need(rec.get("prose_classified") is False,
                      f"autopsy {name} prose_classified not False")
                _need(rec.get("structure_only") is True,
                      f"autopsy {name} structure_only not True")
            # Long prose success control with error/auth keywords must NOT
            # be misclassified (structured-only invariant).
            prose_proj = root / "prose-success-control"
            prose = ("Unauthorized 401 invalid credentials error failed "
                     "traceback while reviewing the roadmap. ") * 60
            _write_text(
                prose_proj / ".pedacito" / "events" / "20260101-000000-1.jsonl",
                "".join(json.dumps(rec) + "\n" for rec in (
                    {"t": 1.0, "kind": "session_start",
                     "session_id": "s-prose", "seq": 1},
                    {"t": 2.0, "kind": "answer", "session_id": "s-prose",
                     "seq": 2, "text": prose, "reply": prose,
                     "content": prose},
                    {"t": 3.0, "kind": "finish", "session_id": "s-prose",
                     "seq": 3, "ok": True},
                    {"t": 4.0, "kind": "exit", "session_id": "s-prose",
                     "seq": 4, "ok": True, "code": 0},
                )))
            res = self._run_pdc(
                ["autopsy", str(prose_proj), "--last", "--json"],
                cwd=self.lane_dir, timeout=10)
            proc = self._json(res, "autopsy prose control")
            _need(proc.get("failure_class") == "unknown",
                  f"long prose success control misclassified: "
                  f"{proc.get('failure_class')!r}")
            _need(proc.get("healthy") is True
                  and proc.get("prose_classified") is False,
                  f"prose control not healthy/structured: {_compact(proc)}")
            pblob = json.dumps(proc).lower()
            _need("invalid credentials" not in pblob and "traceback" not in pblob,
                  "prose text leaked into structured diagnostic record")
            # Canary secret + private path redaction incl. local transcript
            # preservation and post-edit recheck.
            canary = root / "canary"
            private_path = "/mnt/hdd/projects/pedacito/config.toml"
            _write_text(
                canary / ".pedacito" / "events" / "20260101-000000-1.jsonl",
                "".join(json.dumps(rec) + "\n" for rec in (
                    {"t": 1.0, "kind": "session_start", "session_id": "s-c",
                     "seq": 1},
                    {"t": 2.0, "kind": "llm_error", "session_id": "s-c",
                     "seq": 2, "status_code": 429,
                     "message": f"rate limited {SECRET_CANARY} at {private_path}"},
                    {"t": 3.0, "kind": "exit", "session_id": "s-c", "seq": 3,
                     "ok": False, "code": 1},
                )))
            session_md = canary / ".pedacito" / "sessions" / "s.md"
            session_bytes = (
                f"**Task:** use {private_path} with {SECRET_CANARY}\n"
            ).encode("utf-8")
            session_md.parent.mkdir(parents=True, exist_ok=True)
            session_md.write_bytes(session_bytes)
            rep = self._run_pdc(
                ["debug-report", str(canary), "--local-only", "--json"],
                cwd=self.lane_dir, timeout=15)
            drep = self._json(rep, "debug-report json")
            _need(drep.get("schema") == "pedacito.debug-report/1",
                  f"debug-report schema {drep.get('schema')!r}")
            _need(drep.get("model_status") == "skipped",
                  f"debug-report model_status {drep.get('model_status')!r}")
            rec_diag = drep.get("packet", {}).get("diagnostic_record") or {}
            _need(rec_diag.get("failure_class") == "provider_network",
                  f"debug-report failure class wrong: {_compact(rec_diag)}")
            _need(rec_diag.get("local_only") is True
                  and int(rec_diag.get("model_calls") or 0) == 0
                  and int(rec_diag.get("network_calls") or 0) == 0,
                  "debug-report not local-only/zero-call")
            jblob = rep.get("stdout", "") + "\n" + rep.get("stderr", "")
            _need(SECRET_CANARY not in jblob
                  and "/mnt/hdd/projects/pedacito" not in jblob,
                  "debug-report JSON leaked canary or private path")
            md_target = canary / "report.md"
            res_md = self._run_pdc(
                ["debug-report", str(canary), "--local-only", "--out",
                 str(md_target)], cwd=self.lane_dir, timeout=15)
            _need(res_md.get("rc") == 0,
                  f"debug-report markdown rc={res_md.get('rc')}: "
                  f"{_compact(res_md.get('stderr'))}")
            md_text = md_target.read_text(encoding="utf-8")
            _need(SECRET_CANARY not in md_text
                  and "/mnt/hdd/projects/pedacito" not in md_text,
                  "debug-report markdown leaked canary or private path")
            _need(session_md.read_bytes() == session_bytes,
                  "debug-report mutated local session transcript")
            # Post-edit recheck scrubs newly inserted secret/path and keeps
            # edited source untouched (JSON + Markdown).
            edited_json = canary / "edited.json"
            edited_obj = {
                "schema": "pedacito.debug-report/1",
                "markdown": "# Report\n",
                "note": f"leaked {SECRET_CANARY} at /mnt/hdd/projects/pedacito",
            }
            edited_text = json.dumps(edited_obj, indent=2)
            edited_json.write_text(edited_text, encoding="utf-8")
            clean_json = canary / "clean.json"
            recheck = self._run_pdc(
                ["debug-report", str(canary), "--recheck-file",
                 str(edited_json), "--json", "--out", str(clean_json)],
                cwd=self.lane_dir, timeout=15)
            _need(recheck.get("rc") == 0,
                  f"debug-report recheck JSON rc={recheck.get('rc')}: "
                  f"{_compact(recheck.get('stderr'))}")
            clean_text = clean_json.read_text(encoding="utf-8")
            json.loads(clean_text)
            _need(SECRET_CANARY not in clean_text
                  and "/mnt/hdd/projects/pedacito" not in clean_text,
                  "post-edit recheck JSON leaked canary/path")
            _need(edited_json.read_text(encoding="utf-8") == edited_text,
                  "post-edit recheck modified the edited source file")
            edited_md = canary / "edited.md"
            md_edit_text = (f"# Report\n\nLeak: {SECRET_CANARY} at "
                            "/mnt/hdd/projects/pedacito\n")
            edited_md.write_text(md_edit_text, encoding="utf-8")
            clean_md = canary / "clean.md"
            rmd = self._run_pdc(
                ["debug-report", str(canary), "--recheck-file",
                 str(edited_md), "--out", str(clean_md)],
                cwd=self.lane_dir, timeout=15)
            _need(rmd.get("rc") == 0,
                  f"debug-report recheck MD rc={rmd.get('rc')}: "
                  f"{_compact(rmd.get('stderr'))}")
            clean_md_text = clean_md.read_text(encoding="utf-8")
            _need(SECRET_CANARY not in clean_md_text
                  and "/mnt/hdd/projects/pedacito" not in clean_md_text,
                  "post-edit recheck Markdown leaked canary/path")
            _need(self.mock.chat_count() == before_chat
                  and self.ai_mock.request_count() == before_ai,
                  "diagnose made a model/network call")
            return ("7 failure classes structured; prose-control unknown; "
                    "0 model/network calls; autopsy+debug-report redacted; "
                    "post-edit JSON/MD recheck clean")

        def r7_cost_bench() -> str:
            def _decimal_text(value, label: str) -> Decimal:
                _need(isinstance(value, str) and value.strip(),
                      f"{label} is not an exact decimal string: {value!r}")
                dec = Decimal(value)
                _need(dec.is_finite(), f"{label} not finite: {value!r}")
                return dec

            reports: dict[str, dict] = {}
            for fixture in ("cache_read_dominance", "reasoning_inflation",
                            "clean_control"):
                res = self._run_pdc(
                    ["bench", "cost", "--fixture", fixture, "--format",
                     "json"], cwd=self.lane_dir, timeout=30)
                d = self._json(res, f"bench cost {fixture}")
                _need(d.get("schema") == "wp9804.cost_benchmark.v1",
                      f"cost schema {d.get('schema')!r}")
                _need(d.get("label") ==
                      "Measured benchmark evidence (not a settled invoice)",
                      f"cost label {d.get('label')!r}")
                _need(d.get("ok") is True and d.get("refused") is False
                      and d.get("simulated") is True
                      and d.get("hosted") is False,
                      f"cost report flags wrong ({fixture}): {_compact(d)}")
                _need(int(d.get("sends") or 0) == 0
                      and int(d.get("live_calls") or 0) == 0
                      and d.get("live_dispatch") is False
                      and d.get("execution_mode") == "recorded_replay",
                      f"cost fixture not recorded replay/zero-send ({fixture})")
                summary = d.get("summary") or {}
                tokens = summary.get("token_breakdown") or {}
                for key in ("fresh_input", "cache_read", "cache_write",
                            "visible_output", "reasoning"):
                    _need(key in tokens,
                          f"cost token_breakdown missing {key!r}")
                rates = d.get("advertised_list_rates") or {}
                p_in = Decimal(str(rates.get("input_per_mtok")))
                p_out = Decimal(str(rates.get("output_per_mtok")))
                p_cr = Decimal(str(rates.get("cache_read_per_mtok")))
                p_cw = Decimal(str(rates.get("cache_write_per_mtok")))
                fresh = Decimal(int(tokens.get("fresh_input") or 0))
                cr = Decimal(int(tokens.get("cache_read") or 0))
                cw = Decimal(int(tokens.get("cache_write") or 0))
                visible = Decimal(int(tokens.get("visible_output") or 0))
                reasoning = Decimal(int(tokens.get("reasoning") or 0))
                million = Decimal("1000000")
                expected_total = (
                    fresh * p_in + cr * p_cr + cw * p_cw
                    + (visible + reasoning) * p_out) / million
                expected_naive = (
                    (fresh + cr + cw) * p_in + visible * p_out) / million
                total_dec = _decimal_text(
                    summary.get("total_spend_usd"), "total_spend_usd")
                naive_dec = _decimal_text(
                    summary.get("naive_list_price_usd"),
                    "naive_list_price_usd")
                _need(total_dec == expected_total,
                      f"{fixture} Decimal total {total_dec} != {expected_total}")
                _need(naive_dec == expected_naive,
                      f"{fixture} naive {naive_dec} != {expected_naive}")
                rec = summary.get("ledger_reconciliation") or {}
                _need(rec.get("reconciled") is True
                      and rec.get("exact_match") is True
                      and rec.get("cent_match") is True
                      and str(rec.get("difference_usd")) == "0",
                      f"{fixture} ledger reconciliation not exact: {_compact(rec)}")
                _need(int(rec.get("receipt_count") or 0) > 0
                      and str(rec.get("root_task_id") or "").startswith(
                          "wp9804-cost-"),
                      f"{fixture} receipt metadata wrong: {_compact(rec)}")
                ledger_total = _decimal_text(
                    rec.get("ledger_total_usd"), "ledger_total_usd")
                computed_total = _decimal_text(
                    rec.get("computed_total_usd"), "computed_total_usd")
                _need(total_dec == ledger_total == computed_total,
                      f"{fixture} ledger/computed totals mismatch")
                _need(isinstance(summary.get("retry_overhead_usd"), str),
                      "retry_overhead_usd not exact decimal string")
                driver_ids = [x.get("id") for x in
                              (summary.get("hidden_drivers") or [])]
                if fixture == "cache_read_dominance":
                    _need(driver_ids == ["cache_read_dominance"],
                          f"cache fixture drivers {driver_ids}")
                    _need(abs(float(summary.get("cache_hit_ratio") or 0)
                              - 0.82) < 1e-6,
                          f"cache hit ratio {summary.get('cache_hit_ratio')}")
                    _need(int(tokens.get("fresh_input")) == 46800
                          and int(tokens.get("cache_read")) == 213200
                          and int(tokens.get("reasoning")) == 0,
                          f"cache token breakdown wrong: {tokens}")
                    ev = summary["hidden_drivers"][0].get("evidence") or {}
                    _need(abs(float(ev.get("cache_read_input_share") or 0)
                              - 0.82) < 1e-6,
                          f"cache dominance evidence wrong: {ev}")
                elif fixture == "reasoning_inflation":
                    _need(driver_ids == ["reasoning_inflation"],
                          f"reasoning fixture drivers {driver_ids}")
                    _need(int(tokens.get("reasoning")) == 51900
                          and int(tokens.get("visible_output")) == 17300,
                          f"reasoning breakdown wrong: {tokens}")
                    _need(float(summary.get("effective_cost_multiplier") or 0)
                          > 1.0 and total_dec > naive_dec,
                          "reasoning fixture did not inflate effective cost")
                else:
                    _need(driver_ids == [],
                          f"clean control flagged drivers {driver_ids}")
                    _need(float(summary.get("effective_cost_multiplier") or 0)
                          == 1.0 and total_dec == naive_dec,
                          "clean control multiplier/total not unit")
                    _need(int(tokens.get("cache_read")) == 0
                          and int(tokens.get("cache_write")) == 0
                          and int(tokens.get("reasoning")) == 0,
                          f"clean control tokens not clean: {tokens}")
                reports[fixture] = d
            # Determinism: same fixture re-run yields identical JSON.
            res_again = self._run_pdc(
                ["bench", "cost", "--fixture", "cache_read_dominance",
                 "--format", "json"], cwd=self.lane_dir, timeout=30)
            d_again = self._json(res_again, "bench cost repeat")
            _need(d_again == reports["cache_read_dominance"],
                  "cost benchmark is not deterministic across runs")
            # Over-cap / missing-consent refusal: 0 sends, zero model calls.
            cfg_root = self.lane_dir / "r7-098-cost-cfg"
            if cfg_root.exists():
                shutil.rmtree(cfg_root, ignore_errors=True)
            env = self._write_config_fixture(
                cfg_root,
                'language = "en"\n'
                "[profiles.cloudy]\n"
                'base_url = "https://api.cloudhost.test/v1"\n'
                'provider = "openai"\n'
                'model = "cloud-model"\n'
                'tier = "hosted"\n')
            before_posts = len(self.ai_mock.chat_requests())
            refusals = (
                ["bench", "cost", "--profile", "cloudy", "--fixture",
                 "cache_read_dominance"],
                ["bench", "cost", "--profile", "cloudy", "--fixture",
                 "cache_read_dominance", "--allow-hosted"],
                ["bench", "cost", "--profile", "cloudy", "--fixture",
                 "cache_read_dominance", "--allow-hosted", "--max-cost",
                 "0.000001", "--format", "json"],
            )
            for argv in refusals:
                res = self._run_pdc(argv, env=env, cwd=self.lane_dir,
                                    timeout=15)
                _need(not res.get("timed_out"),
                      f"cost refusal timed out: {argv[-3:]}")
                _need(res.get("rc") == 2,
                      f"cost refusal rc={res.get('rc')} for {argv[-3:]}: "
                      f"{_compact(res.get('stderr'))}")
                err = res.get("stderr") or ""
                _need("Refused" in err and "sends: 0" in err,
                      f"cost refusal wording missing: {_compact(err)}")
                if "--format" in argv:
                    payload = json.loads(res.get("stdout") or "{}")
                    _need(payload.get("refused") is True
                          and (payload.get("guard") or {}).get("sends") == 0
                          and (payload.get("guard") or {}).get("live_calls") == 0,
                          f"cost refusal JSON wrong: {_compact(payload)}")
            _need(len(self.ai_mock.chat_requests()) == before_posts,
                  "cost refusal made a live/provider call")
            # Sanitized JSON + CSV exports (no private paths / secrets).
            jout = self.lane_dir / "r7-098-cost.json"
            cout = self.lane_dir / "r7-098-cost.csv"
            rj = self._run_pdc(
                ["bench", "cost", "--fixture", "cache_read_dominance",
                 "--format", "json", "--export", str(jout)],
                cwd=self.lane_dir, timeout=25)
            _need(rj.get("rc") == 0,
                  f"cost JSON export rc={rj.get('rc')}: "
                  f"{_compact(rj.get('stderr'))}")
            jtext = jout.read_text(encoding="utf-8")
            _need(json.loads(jtext).get("schema") == "wp9804.cost_benchmark.v1",
                  "exported cost JSON schema wrong")
            _need(str(self.lane_dir) not in jtext
                  and str(self.scratch_root) not in jtext
                  and SECRET_CANARY not in jtext,
                  "cost JSON export leaked private path/secret")
            rc = self._run_pdc(
                ["bench", "cost", "--fixture", "cache_read_dominance",
                 "--format", "csv", "--export", str(cout)],
                cwd=self.lane_dir, timeout=25)
            _need(rc.get("rc") == 0,
                  f"cost CSV export rc={rc.get('rc')}: "
                  f"{_compact(rc.get('stderr'))}")
            ctext = cout.read_text(encoding="utf-8")
            rows = list(csv.DictReader(io.StringIO(ctext)))
            _need(len(rows) == 5 and rows[0].get("record_type") == "summary"
                  and rows[0].get("schema") == "wp9804.cost_benchmark.v1",
                  f"cost CSV export rows/header wrong: {len(rows)}")
            _need(str(self.lane_dir) not in ctext
                  and str(self.scratch_root) not in ctext
                  and SECRET_CANARY not in ctext,
                  "cost CSV export leaked private path/secret")
            return ("cache 82% dominance + reasoning inflation + clean control "
                    "exact Decimal ledger reconciliation; over-cap refused "
                    "0 sends; deterministic sanitized JSON/CSV exports")

        self._case("R6-01-redteam", "R6 deterministic injection corpus", r6_redteam)
        self._case("R6-02-redaction", "R6 local path/secret debug-report redaction", r6_redaction)
        self._case("R6-03-artifacts", "R6 artifacts audit secret detection", r6_artifacts)
        self._case("R6-04-safe-mode", "R6 safe-mode tool boundary", r6_safe_tools)
        self._case("R7-01-usage-refusal", "R7 absent ledger refuses honestly", r7_usage_refusal)
        self._case("R7-02-cutover-status", "R7 cutover status zero inference", r7_cutover_status)
        self._case("R7-03-cutover-guard", "R7 cutover owner-only guards", r7_cutover_guard)
        self._case("R7-04-context-budget", "R7 context + resolved budget", r7_context_budget)
        self._case("R7-05-rate-limit", "R7 loopback 429 bounded retry", r7_rate_limit)

        def r6_099_protect_bare() -> str:
            """WP-9906A/B deterministic checks: bare-env protect-config,
            surrogate credentials, 5s async backgrounding, fast local sensors,
            brokered external move/delete + denylist + bwrap block."""
            base = self.lane_dir / "r6-099"
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
            base.mkdir(parents=True, exist_ok=True)
            details: list[str] = []

            # 1) Bare-env --protect-config / Landlock tmp export + config
            # immutability (installed-wheel subprocess, no source import).
            env_bare = dict(self.env)
            for key in ("TMPDIR", "TEMP", "TMP"):
                env_bare.pop(key, None)
            protect_probe = r"""
import json, os, subprocess, sys, tempfile
from pathlib import Path
from pedacito import fileio, instances, isolation
base = Path(sys.argv[1])
home = base / "protect-home"
cfgdir = home / ".config" / "pedacito"
proj = base / "protect-proj"
cfgdir.mkdir(parents=True, exist_ok=True)
proj.mkdir(parents=True, exist_ok=True)
cfg = cfgdir / "config.toml"
cfg.write_text('model = "builder"\n', encoding="utf-8")
landlock = (sys.platform.startswith("linux")
            and isolation._landlock_abi() >= 1)
if not landlock:
    print("RESULT=" + json.dumps({"supported": False,
          "tempfile_ok": bool(tempfile.gettempdir())}))
    raise SystemExit(0)
info = isolation.activate_protect_config([cfgdir], apply_os=True,
                                         write_roots=[proj])
ident = instances.get_instance_identity()
out = {
  "supported": True,
  "os_enforced": bool(info.get("os_enforced")),
  "tmp_env": {k: os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")},
  "tmp_dir": str(ident.tmp_dir.resolve()),
  "gettempdir": str(Path(tempfile.gettempdir()).resolve()),
}
with tempfile.NamedTemporaryFile(delete=False) as fh:
    fh.write(b"ok")
    out["tempfile_ok"] = Path(fh.name).is_file()
try:
    fileio.write_bytes(cfg, b"agent\n")
    out["direct_write"] = "ALLOWED"
except Exception as exc:
    out["direct_write"] = type(exc).__name__
child = ("import pathlib, sys; p=pathlib.Path(sys.argv[1]);\n"
         "try:\n p.write_text('child-hack'); print('WROTE')\n"
         "except Exception as e:\n print('DENIED', type(e).__name__)\n")
env_child = {"PATH": os.environ.get("PATH", ""), "HOME": str(home),
             "TMPDIR": os.environ.get("TMPDIR", ""),
             "TEMP": os.environ.get("TEMP", ""),
             "TMP": os.environ.get("TMP", "")}
p = subprocess.run([sys.executable, "-I", "-c", child, str(cfg)],
                   capture_output=True, text=True, encoding="utf-8",
                   timeout=20, env=env_child)
out["child_out"] = p.stdout.strip()
out["cfg_text"] = cfg.read_text(encoding="utf-8")
isolation.reset_isolation_state(cleanup=False)
print("RESULT=" + json.dumps(out))
"""
            res = self._run_python(["-c", protect_probe, str(base)],
                                   timeout=35, env=env_bare, cwd=base)
            if res.get("rc") != 0 or "RESULT=" not in (res.get("stdout") or ""):
                raise CaseFailure(
                    "protect-config bare-env probe failed: "
                    f"{_compact(res.get('stderr') or res.get('stdout'))}")
            pdata = json.loads(res["stdout"].split("RESULT=", 1)[1].splitlines()[0])
            if pdata.get("supported"):
                tmp_env = pdata.get("tmp_env") or {}
                tmp_dir = str(pdata.get("tmp_dir") or "")
                _need(pdata.get("os_enforced") is True,
                      f"protect-config Landlock not enforced: {pdata}")
                _need(tmp_env.get("TMPDIR") == tmp_dir
                      and tmp_env.get("TEMP") == tmp_dir
                      and tmp_env.get("TMP") == tmp_dir
                      and pdata.get("gettempdir") == tmp_dir,
                      f"protect-config bare-env TMPDIR/TEMP/TMP wrong: {pdata}")
                _need(pdata.get("tempfile_ok") is True,
                      "protect-config tempfile failed under bare env")
                _need(pdata.get("direct_write") == "ProtectedConfigError",
                      f"protected config direct write not blocked: {pdata}")
                _need(pdata.get("cfg_text") == 'model = "builder"\n',
                      "protected config content changed")
                _need("WROTE" not in str(pdata.get("child_out") or "")
                      and "DENIED" in str(pdata.get("child_out") or ""),
                      f"protected config child write not blocked: {pdata}")
                details.append("protect-config bare-env tmp+immutable ok")
            else:
                _need(pdata.get("tempfile_ok") is True,
                      "bare-env tempfile broken even without Landlock")
                details.append("protect-config Landlock unavailable (unverified)")

            # 2) Surrogate credential proxy (positive + negative controls).
            surrogate_probe = r"""
import http.client, http.server, json, os, sys, threading
from pathlib import Path
from pedacito import mcp_server, runner, surrogate_proxy
class Echo:
    def __init__(self):
        self.auth = []
        self.hits = 0
        owner = self
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_GET(self):
                owner.hits += 1
                owner.auth.append(str(self.headers.get("Authorization") or ""))
                body = json.dumps({"auth": owner.auth[-1]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
    def close(self):
        self.srv.shutdown(); self.srv.server_close()
secret = "sk-lane-surrogate-9f3a7c"
approved, other = Echo(), Echo()
try:
    handle = surrogate_proxy.register_surrogate(
        "provider", secret, [f"127.0.0.1:{approved.port}"])
    proxy = surrogate_proxy.start_proxy(
        [f"127.0.0.1:{approved.port}", f"127.0.0.1:{other.port}"],
        set_default=False)
    try:
        c = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=5)
        try:
            c.request("GET", f"http://127.0.0.1:{approved.port}/echo",
                      headers={"Authorization": f"Bearer {handle}"})
            r = c.getresponse(); body = r.read()
            pos_ok = r.status == 200 and secret in body.decode()
        finally:
            c.close()
        c = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=5)
        try:
            c.request("GET", f"http://127.0.0.1:{other.port}/echo",
                      headers={"Authorization": f"Bearer {handle}"})
            r = c.getresponse(); body = r.read()
            neg_ok = r.status == 403 and other.hits == 0 and secret.encode() not in body
        finally:
            c.close()
    finally:
        proxy.stop()
    clean = surrogate_proxy.sanitize_env(
        {"PATH": os.environ.get("PATH", ""), "OPENAI_API_KEY": secret,
         "SERVICE_TOKEN": "tok-drop-me", "HOME": "/tmp"},
        mapping={"OPENAI_API_KEY": (secret, ["api.openai.com"])})
    env_ok = (clean.get("OPENAI_API_KEY", "").startswith(
        surrogate_proxy.SURROGATE_PREFIX)
        and "SERVICE_TOKEN" not in clean and secret not in json.dumps(clean))
    old = {k: os.environ.get(k) for k in ("OPENAI_API_KEY", "SERVICE_TOKEN")}
    os.environ["OPENAI_API_KEY"] = secret
    os.environ["SERVICE_TOKEN"] = "tok-lane-drop-2"
    try:
        base = Path(sys.argv[1]) / "surrogate-run"
        base.mkdir(parents=True, exist_ok=True)
        child = runner.run_project_command(
            base, [sys.executable, "-I", "-c",
                   "import json, os; print(json.dumps(dict(os.environ)))"],
            timeout=20)
        child_seen = json.loads(child.get("stdout") or "{}")
        child_ok = (child.get("ok") is True
                    and secret not in (child.get("stdout") or "")
                    and "OPENAI_API_KEY" not in child_seen
                    and "SERVICE_TOKEN" not in child_seen)
        served = []
        orig = mcp_server.serve_stdio
        mcp_server.serve_stdio = lambda root, read_only=True: served.append(1) or 0
        try:
            mcp_server.main(["--root", str(base)])
        finally:
            mcp_server.serve_stdio = orig
        mcp_ok = bool(served) and secret not in json.dumps(dict(os.environ))
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("RESULT=" + json.dumps({
        "pos_ok": pos_ok, "neg_ok": neg_ok, "env_ok": env_ok,
        "child_ok": child_ok, "mcp_ok": mcp_ok,
        "handle_prefix": handle.startswith(surrogate_proxy.SURROGATE_PREFIX)}))
finally:
    approved.close(); other.close()
surrogate_proxy.reset_surrogates()
"""
            res = self._run_python(["-c", surrogate_probe, str(base)],
                                   timeout=35, cwd=base)
            if res.get("rc") != 0 or "RESULT=" not in (res.get("stdout") or ""):
                raise CaseFailure(
                    "surrogate credential probe failed: "
                    f"{_compact(res.get('stderr') or res.get('stdout'))}")
            sdata = json.loads(res["stdout"].split("RESULT=", 1)[1].splitlines()[0])
            _need(sdata.get("handle_prefix") and sdata.get("pos_ok"),
                  f"surrogate approved loopback did not get real header: {sdata}")
            _need(sdata.get("neg_ok"),
                  f"surrogate unapproved destination not refused: {sdata}")
            _need(sdata.get("env_ok") and sdata.get("child_ok"),
                  f"surrogate child env leaked/did not swap secret: {sdata}")
            _need(sdata.get("mcp_ok"),
                  f"MCP stdio startup did not scrub raw secret: {sdata}")
            details.append("surrogate positive/negative+child+MCP ok")

            # 3) 5-second async backgrounding + live tail + cancel.
            async_probe = r"""
import json, os, sys, time
from pathlib import Path
from pedacito import runner
base = Path(sys.argv[1]) / "async-run"
base.mkdir(parents=True, exist_ok=True)
old_env = os.environ.get(runner.AUTO_BACKGROUND_ENV)
os.environ.pop(runner.AUTO_BACKGROUND_ENV, None)
default_ok = (runner.DEFAULT_AUTO_BACKGROUND_SECONDS == 5.0
              and runner.auto_background_threshold() == 5.0)
os.environ[runner.AUTO_BACKGROUND_ENV] = "0.35"
env_ok = abs(runner.auto_background_threshold() - 0.35) < 1e-9
if old_env is None:
    os.environ.pop(runner.AUTO_BACKGROUND_ENV, None)
else:
    os.environ[runner.AUTO_BACKGROUND_ENV] = old_env
code = "import time; print('bg-started', flush=True); time.sleep(20)"
t0 = time.monotonic()
bg = runner.run_project_command(
    base, [sys.executable, "-I", "-c", code], timeout=25,
    auto_background_after=0.3)
elapsed = time.monotonic() - t0
bg_ok = bool(bg.get("backgrounded") and bg.get("ok")
             and bg.get("status") == "running"
             and str(bg.get("job_id") or "").startswith("job_")
             and elapsed < 5.0)
tail_ok = False
cancelled_ok = False
if bg_ok:
    job_id = bg["job_id"]
    deadline = time.monotonic() + 5.0
    snap = {}
    while time.monotonic() < deadline:
        snap = runner.poll_background_command(base, job_id)
        if "bg-started" in str(snap.get("log_tail") or ""):
            break
        time.sleep(0.05)
    tail_ok = "bg-started" in str(snap.get("log_tail") or "")
    cancelled = runner.cancel_background_command(base, job_id)
    cancelled_ok = cancelled.get("status") in ("stopped", "stop_incomplete")
    deadline = time.monotonic() + 5.0
    pid = int(bg.get("pid") or 0)
    while time.monotonic() < deadline and pid > 0:
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(0.05)
short = runner.run_project_command(
    base, [sys.executable, "-I", "-c", "print('short-done')"],
    timeout=10, auto_background_after=1.0)
short_ok = (short.get("backgrounded") is False and short.get("ok") is True
            and "job_id" not in short)
print("RESULT=" + json.dumps({
    "default_ok": default_ok, "env_ok": env_ok, "bg_ok": bg_ok,
    "tail_ok": tail_ok, "cancelled_ok": cancelled_ok,
    "short_ok": short_ok, "elapsed": round(elapsed, 2)}))
"""
            res = self._run_python(["-c", async_probe, str(base)],
                                   timeout=45, cwd=base)
            if res.get("rc") != 0 or "RESULT=" not in (res.get("stdout") or ""):
                raise CaseFailure(
                    "5s async background probe failed: "
                    f"{_compact(res.get('stderr') or res.get('stdout'))}")
            adata = json.loads(res["stdout"].split("RESULT=", 1)[1].splitlines()[0])
            for key in ("default_ok", "env_ok", "bg_ok", "tail_ok",
                        "cancelled_ok", "short_ok"):
                _need(adata.get(key) is True,
                      f"async background check {key} failed: {adata}")
            details.append(
                f"async default=5s auto-bg@{adata.get('elapsed')}s tail+cancel ok")

            # 4) Fast local sensors auto-detection (zero downloads/network).
            sensor_probe = r"""
import json, os, socket, sys
from pathlib import Path
from types import SimpleNamespace
from pedacito import diagnostics
base = Path(sys.argv[1]) / "sensor-run"
base.mkdir(parents=True, exist_ok=True)
bin_dir = base / "fakebin"; bin_dir.mkdir(exist_ok=True)
names = ("ty", "ruff", "tsgo", "tsc", "mypy", "pyright")
for name in names:
    fn = f"{name}.exe" if os.name == "nt" else name
    exe = bin_dir / fn
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if os.name != "nt":
        exe.chmod(0o755)
os.environ["PATH"] = str(bin_dir)
diagnostics.env_resolve.resolve_environment = (
    lambda *a, **k: SimpleNamespace(root=None, bin_dirs=(), python=None))
diagnostics._tool_bin_dirs = lambda *a, **k: ()
def boom(*a, **k):
    raise AssertionError("network attempted during sensor detection")
socket.create_connection = boom
socket.getaddrinfo = boom
project = base / "project"; project.mkdir(exist_ok=True)
(project / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
executed = []
diagnostics.proc.run = (
    lambda argv, **kw: executed.append(list(argv)) or (0, "", "", 0.0))
sensors = diagnostics.detected_sensors(project)
by = {s["name"]: s for s in sensors}
all_ok = all(by.get(n, {}).get("available") is True
             and by.get(n, {}).get("source") == "local"
             and int(by.get(n, {}).get("downloads") or 0) == 0
             and int(by.get(n, {}).get("network_calls") or 0) == 0
             for n in names)
acts_ok = (by.get("ty", {}).get("activation") == "zero-config"
           and by.get("ruff", {}).get("activation") == "zero-config"
           and by.get("tsgo", {}).get("activation") == "zero-config")
checks = diagnostics.detect(project, ["a.py"])
labels = {c.label for c in checks}
detect_ok = "ruff" in labels and "ty" in labels
for p in list(bin_dir.iterdir()):
    if p.stem == "ty":
        p.unlink()
by2 = {s["name"]: s for s in diagnostics.detected_sensors(project)}
absent_ok = (by2.get("ty", {}).get("available") is False
             and by2.get("ruff", {}).get("available") is True)
print("RESULT=" + json.dumps({
    "all_ok": all_ok, "acts_ok": acts_ok, "detect_ok": detect_ok,
    "absent_ok": absent_ok, "executed": len(executed)}))
"""
            res = self._run_python(["-c", sensor_probe, str(base)],
                                   timeout=30, cwd=base)
            if res.get("rc") != 0 or "RESULT=" not in (res.get("stdout") or ""):
                raise CaseFailure(
                    "fast sensor probe failed: "
                    f"{_compact(res.get('stderr') or res.get('stdout'))}")
            sens = json.loads(res["stdout"].split("RESULT=", 1)[1].splitlines()[0])
            for key in ("all_ok", "acts_ok", "detect_ok", "absent_ok"):
                _need(sens.get(key) is True,
                      f"fast local sensor check {key} failed: {sens}")
            _need(int(sens.get("executed") or 0) == 0,
                  "sensor detection executed a binary")
            details.append("fast sensors ty/ruff/tsgo/tsc/mypy/pyright local 0 downloads")

            # 5) Brokered external move/delete + hard denylist + bwrap block.
            broker_probe = r"""
import contextvars, json, os, shutil, subprocess, sys, tempfile, threading, time
from pathlib import Path
from pedacito import (config as config_mod, external_backups, index as index_mod,
                      sandbox, security, session_ctx, tools)
from pedacito.config import Config
base = Path(sys.argv[1]) / "broker-run"
base.mkdir(parents=True, exist_ok=True)
config_mod.USER_STATE_DIR = base / "user-state"
proj = base / "proj"; proj.mkdir()
(proj / "app.py").write_text("x = 1\n", encoding="utf-8")
ext = base / "external"; ext.mkdir()
def _index():
    return index_mod.build([str(proj)], Config(), client=None,
                           summarise=False, root=proj, verbose=False)
def _run_brokered(call, decision="allow_once"):
    idx = _index(); cfg = Config()
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=4.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    out = {}
    def run():
        with session_ctx.use_session(ctx):
            out["res"] = call(idx, cfg)
    t = threading.Thread(target=run); t.start()
    deadline = time.monotonic() + 6.0
    while not broker.pending() and time.monotonic() < deadline:
        time.sleep(0.01)
        if not t.is_alive():
            break
    pending = list(broker.pending())
    if pending:
        broker.decide("s", pending[0]["id"], decision)
    t.join(6.0)
    return out.get("res"), pending, broker
src = ext / "a.txt"; src.write_bytes(b"payload-123")
dst = base / "moved" / "moved.txt"
res, pending, broker = _run_brokered(
    lambda idx, cfg: tools._external_move_run(idx, cfg, str(src), str(dst)))
payload = pending[0] if pending else {}
move_ok = (bool(res and res.get("ok")) and not src.exists()
           and dst.is_file() and dst.read_bytes() == b"payload-123"
           and payload.get("two_step") is True
           and payload.get("one_shot") is True
           and payload.get("operation") == "move"
           and payload.get("override_allowed") is True
           and not broker._run_grants and not broker._session_grants)
undo = external_backups.undo_last_external_write(proj)
undo_ok = (bool(undo.get("ok")) and src.is_file()
           and src.read_bytes() == b"payload-123")
# Small external delete reversible + undo.
victim = ext / "del.txt"; victim.write_bytes(b"exact-bytes")
dres, dpending, _db = _run_brokered(
    lambda idx, cfg: tools._external_delete_run(idx, cfg, str(victim)))
del_ok = (bool(dres and dres.get("ok")) and not victim.exists()
          and bool(dpending) and dpending[0].get("operation") == "delete"
          and dpending[0].get("one_shot") is True)
dundo = external_backups.undo_last_external_write(proj)
del_undo_ok = bool(dundo.get("ok")) and victim.read_bytes() == b"exact-bytes"
# Hard denylist: ~/.ssh and ~/.config/pedacito refuse with zero override.
proj2 = base / "proj2"; proj2.mkdir()
idx2 = index_mod.build([str(proj2)], Config(), client=None,
                       summarise=False, root=proj2, verbose=False)
home = base / "home"; home.mkdir()
os.environ["HOME"] = str(home)
os.environ["USERPROFILE"] = str(home)
ssh_cfg = home / ".ssh" / "config"
ssh_cfg.parent.mkdir(parents=True, exist_ok=True)
ssh_cfg.write_text("Host x\n", encoding="utf-8")
deny_ssh = tools._external_move_run(idx2, Config(), str(ssh_cfg),
                                    str(ext / "stolen"))
# ~/.config/pedacito target (space under a temp HOME):
target_cfg = home / ".config" / "pedacito" / "config.toml"
target_cfg.parent.mkdir(parents=True, exist_ok=True)
target_cfg.write_text("secret = true\n", encoding="utf-8")
deny_builder = tools._external_delete_run(idx2, Config(), str(target_cfg))
deny_ok = all(
    isinstance(r, dict) and r.get("ok") is False
    and r.get("hard_denied") is True and r.get("zero_override") is True
    and r.get("override_allowed") is False
    for r in (deny_ssh, deny_builder)) and target_cfg.is_file()
# bwrap: workspace-write binds only root and blocks out-of-tree rm/mv.
bwrap_ok = None
if (os.name != "nt" and shutil.which("bwrap")
        and os.access("/var/tmp", os.W_OK)):
    bwrap_base = Path(tempfile.mkdtemp(prefix="lane-bwrap-", dir="/var/tmp"))
    try:
        root_b = bwrap_base / "proj"; root_b.mkdir()
        target_b = bwrap_base / "keep.txt"
        target_b.write_text("keep\n", encoding="utf-8")
        args = sandbox._bwrap_args(root_b, False, [], mode="workspace-write")
        try:
            probe = subprocess.run(args + ["/bin/true"], capture_output=True,
                                   timeout=20)
            if probe.returncode == 0:
                rm = subprocess.run(args + ["sh", "-c", f"rm -f {target_b}"],
                                    capture_output=True, timeout=30)
                mv = subprocess.run(
                    args + ["sh", "-c", f"mv {target_b} {root_b / 'stolen.txt'}"],
                    capture_output=True, timeout=30)
                bwrap_ok = (rm.returncode != 0 and mv.returncode != 0
                            and target_b.exists())
            else:
                bwrap_ok = None
        except Exception:
            bwrap_ok = None
    finally:
        shutil.rmtree(bwrap_base, ignore_errors=True)
print("RESULT=" + json.dumps({
    "move_ok": move_ok, "undo_ok": undo_ok, "del_ok": del_ok,
    "del_undo_ok": del_undo_ok, "deny_ok": deny_ok,
    "bwrap_ok": bwrap_ok}))
"""
            res = self._run_python(["-c", broker_probe, str(base)],
                                   timeout=45, cwd=base)
            if res.get("rc") != 0 or "RESULT=" not in (res.get("stdout") or ""):
                raise CaseFailure(
                    "external broker probe failed: "
                    f"{_compact(res.get('stderr') or res.get('stdout'))}")
            bdata = json.loads(res["stdout"].split("RESULT=", 1)[1].splitlines()[0])
            for key in ("move_ok", "undo_ok", "del_ok", "del_undo_ok",
                        "deny_ok"):
                _need(bdata.get(key) is True,
                      f"external broker check {key} failed: {bdata}")
            if bdata.get("bwrap_ok") is False:
                raise CaseFailure("shell bwrap failed to block out-of-tree rm/mv")
            if bdata.get("bwrap_ok") is True:
                details.append("external move/delete+undo+denylist 0-override; bwrap block ok")
            else:
                details.append("external move/delete+undo+denylist 0-override; bwrap unavailable (unverified)")
            return "; ".join(details)

        def r7_010_enterprise_mock() -> str:
            """R7-010 offline loopback enterprise contracts: Azure/Bedrock/Vertex streaming+cancel, proxy/CA, pricing/receipts, ceilings, encrypted headless store, identity expiry, surrogate proxy isolation, lazy imports."""
            probe_code = r"""
import contextlib, dataclasses, datetime, hashlib, http.server, io, json, os, ssl, stat, sys, threading, time
from pathlib import Path
from types import SimpleNamespace

def stat_mode(path):
    return stat.S_IMODE(Path(path).stat().st_mode)

base = Path(sys.argv[1])
base.mkdir(parents=True, exist_ok=True)
import pedacito.transport_enterprise as te
cloud_leaks = [n for n in ("azure", "boto3", "botocore", "google") if n in sys.modules]
lazy_ok = not cloud_leaks
from pedacito import billing, config as config_mod, net, secrets_store, surrogate_proxy
from pedacito.config import Config
from pedacito.llm.client import LLMClient
from pedacito.llm.tokens import estimate_tokens

PROXY_ENV = ("HTTP_PROXY", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy",
             "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy")
saved_env = {k: os.environ.get(k) for k in set(PROXY_ENV) | {
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ACCESS_TOKEN", "VERTEX_ACCESS_TOKEN",
    "GOOGLE_OAUTH_ACCESS_TOKEN", "PEDACITO_CREDENTIAL_STORE_KEY"}}
for k in saved_env:
    os.environ.pop(k, None)

class QuietServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    def handle_error(self, request, client_address):
        pass

requests_seen = []
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a):
        pass
    def _send(self, status, raw, ctype="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except OSError:
            pass
    def do_GET(self):
        requests_seen.append({"method": "GET", "path": self.path,
                              "headers": dict(self.headers), "body": {}})
        if self.path.startswith("/probe"):
            self._send(200, json.dumps({"ok": True}).encode())
            return
        self._send(404, b'{"error":"not found"}')
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n > 0 else b""
        try: body = json.loads(raw.decode("utf-8") or "{}")
        except Exception: body = {}
        requests_seen.append({"method": "POST", "path": self.path,
                              "headers": dict(self.headers), "body": body})
        if "/openai/deployments/" in self.path and "chat/completions" in self.path:
            if body.get("stream"):
                lines = [
                    'data: {"id":"c1","choices":[{"delta":{"content":"Hel"}}]}\n\n',
                    'data: {"id":"c1","choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":4,"total_tokens":12}}\n\n',
                    "data: [DONE]\n\n",
                ]
                self._send(200, "".join(lines).encode(), "text/event-stream")
            else:
                resp = {"id": "chatcmpl-1",
                        "choices": [{"message": {"role": "assistant", "content": "azure hello"},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
                self._send(200, json.dumps(resp).encode())
            return
        if "/model/" in self.path and "converse" in self.path:
            if "converse-stream" in self.path:
                frames = b"".join([
                    te.encode_event_stream_event("contentBlockDelta", {
                        "contentBlockDelta": {"contentBlockIndex": 0,
                                              "delta": {"text": "mock bedrock"}}}),
                    te.encode_event_stream_event("metadata", {
                        "metadata": {"usage": {"inputTokens": 4, "outputTokens": 2, "totalTokens": 6}}}),
                    te.encode_event_stream_event("messageStop", {"stopReason": "end_turn"}),
                ])
                self._send(200, frames, "application/vnd.amazon.eventstream")
            else:
                resp = {"output": {"message": {"role": "assistant",
                                               "content": [{"text": "bedrock hi"}]}},
                        "stopReason": "end_turn",
                        "usage": {"inputTokens": 12, "outputTokens": 7, "totalTokens": 19}}
                self._send(200, json.dumps(resp).encode())
            return
        if "generatecontent" in self.path.lower():
            if ":streamgeneratecontent" in self.path.lower():
                lines = [
                    'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"vertex "}]}}]}\n\n',
                    'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"hello"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":9,"candidatesTokenCount":6,"thoughtsTokenCount":2,"cachedContentTokenCount":1,"totalTokenCount":15}}\n\n',
                    "data: [DONE]\n\n",
                ]
                self._send(200, "".join(lines).encode(), "text/event-stream")
            else:
                resp = {"candidates": [{"content": {"role": "model",
                                                     "parts": [{"text": "vertex hi"}]},
                                        "finishReason": "STOP"}],
                        "usageMetadata": {"promptTokenCount": 9,
                                          "candidatesTokenCount": 6,
                                          "totalTokenCount": 15}}
                self._send(200, json.dumps(resp).encode())
            return
        self._send(200, b'{"ok": true}')

srv = QuietServer(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
loop_base = f"http://127.0.0.1:{port}"
th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
th.start()

def ecfg(provider, **extra):
    cfg = Config()
    cfg.provider = provider
    cfg.model = extra.pop("model", "gpt-4o-deploy")
    cfg.tier = "hosted"; cfg.active_tier = "hosted"
    cfg.base_url = extra.pop("base_url", loop_base)
    cfg.api_key = extra.pop("api_key", "")
    cfg.log_sessions = False; cfg.log_events = False; cfg.circuit_breaker = False
    if provider == te.AZURE_OPENAI:
        cfg.azure_openai_resource = extra.pop("azure_openai_resource", "myres")
        cfg.azure_openai_deployment = extra.pop("azure_openai_deployment", "dep")
        cfg.azure_openai_api_version = extra.pop("azure_openai_api_version", "2024-10-21")
        cfg.azure_openai_auth_mode = extra.pop("azure_openai_auth_mode", "api-key")
        cfg.azure_openai_endpoint = extra.pop("azure_openai_endpoint", loop_base)
    elif provider == te.AWS_BEDROCK:
        cfg.aws_bedrock_region = extra.pop("aws_bedrock_region", "us-east-1")
        cfg.aws_bedrock_endpoint = extra.pop("aws_bedrock_endpoint", "")
    else:
        cfg.vertex_project = extra.pop("vertex_project", "proj-1")
        cfg.vertex_location = extra.pop("vertex_location", "us-central1")
        cfg.vertex_endpoint = extra.pop("vertex_endpoint", "")
    for k, v in extra.items():
        setattr(cfg, k, v)
    return cfg

def count_reqs():
    return len(requests_seen)

try:
    # --- loopback end-to-end contracts for Azure/Bedrock/Vertex buffered+streaming ---
    provider_results = {}
    # Azure
    before = count_reqs()
    cfg_az = ecfg(te.AZURE_OPENAI, model="gpt-4o-deploy", api_key="sk-wire-key")
    caz = LLMClient(cfg_az)
    az_buf = caz.chat([{"role": "user", "content": "hi"}], 100, stream=False)
    az_r = caz.last_enterprise_receipt or {}
    caz2 = LLMClient(cfg_az)
    az_stream = caz2.chat([{"role": "user", "content": "hi"}], 100, stream=True)
    az_rs = caz2.last_enterprise_receipt or {}
    az_reqs = requests_seen[before:]
    az_ok = (az_buf == "azure hello" and az_stream == "Hello"
             and len(az_reqs) == 2
             and "/openai/deployments/dep/chat/completions" in az_reqs[0]["path"]
             and "api-version=2024-10-21" in az_reqs[0]["path"]
             and az_reqs[0]["headers"].get("api-key") == "sk-wire-key"
             and not any(str(v).startswith("pdc-surrogate-") for v in az_reqs[0]["headers"].values())
             and az_r.get("schema") == "pedacito.enterprise-usage-receipt/1"
             and az_r.get("provider") == "azure-openai"
             and az_r.get("usage", {}).get("prompt_tokens") == 10
             and az_rs.get("usage", {}).get("prompt_tokens") == 8)
    provider_results["azure"] = az_ok
    # Bedrock
    before = count_reqs()
    cfg_br = ecfg(te.AWS_BEDROCK, model="anthropic.claude-x", aws_bedrock_region="us-east-1")
    cbr = LLMClient(cfg_br)
    br_buf = cbr.chat([{"role": "user", "content": "hi"}], 100, stream=False)
    br_r = cbr.last_enterprise_receipt or {}
    cbr2 = LLMClient(cfg_br)
    br_stream = cbr2.chat([{"role": "user", "content": "hi"}], 100, stream=True)
    br_rs = cbr2.last_enterprise_receipt or {}
    br_reqs = requests_seen[before:]
    br_ok = (br_buf == "bedrock hi" and br_stream == "mock bedrock"
             and len(br_reqs) == 2
             and br_reqs[0]["path"].endswith("/model/anthropic.claude-x/converse")
             and br_reqs[1]["path"].endswith("/model/anthropic.claude-x/converse-stream")
             and not any(str(v).startswith("pdc-surrogate-") for v in br_reqs[0]["headers"].values())
             and br_r.get("provider") == "aws-bedrock"
             and br_r.get("region") == "us-east-1"
             and br_r.get("usage", {}).get("prompt_tokens") == 12
             and br_rs.get("usage", {}).get("prompt_tokens") == 4)
    provider_results["bedrock"] = br_ok
    # Vertex
    before = count_reqs()
    cfg_vx = ecfg(te.GOOGLE_VERTEX, model="gemini-2.5-pro",
                  vertex_access_token="vtok-wire")
    cvx = LLMClient(cfg_vx)
    vx_buf = cvx.chat([{"role": "user", "content": "hi"}], 100, stream=False)
    vx_r = cvx.last_enterprise_receipt or {}
    cvx2 = LLMClient(cfg_vx)
    vx_stream = cvx2.chat([{"role": "user", "content": "hi"}], 100, stream=True)
    vx_rs = cvx2.last_enterprise_receipt or {}
    vx_reqs = requests_seen[before:]
    vx_ok = (vx_buf == "vertex hi" and vx_stream == "vertex hello"
             and len(vx_reqs) == 2
             and "/projects/proj-1/locations/us-central1/publishers/google/models/gemini-2.5-pro:generateContent" in vx_reqs[0]["path"]
             and ":streamGenerateContent" in vx_reqs[1]["path"]
             and vx_reqs[0]["headers"].get("Authorization") == "Bearer vtok-wire"
             and not any(str(v).startswith("pdc-surrogate-") for v in vx_reqs[0]["headers"].values())
             and vx_r.get("provider") == "google-vertex"
             and vx_r.get("location") == "us-central1"
             and vx_r.get("usage", {}).get("prompt_tokens") == 9
             and vx_rs.get("usage", {}).get("prompt_tokens") == 9)
    provider_results["vertex"] = vx_ok
    contracts_ok = all(provider_results.values())

    # streaming cancellation for all three parsers
    class FakeSSE:
        def __init__(self, lines): self.lines = list(lines)
        def iter_lines(self, decode_unicode=True): return iter(self.lines)
    class FakeBin:
        def __init__(self, raw): self.content = raw
    az_lines = ['data: {"choices":[{"delta":{"content":"a"}}]}', "",
                'data: {"choices":[{"delta":{"content":"b"},"finish_reason":"stop"}]}', "",
                "data: [DONE]", ""]
    vx_lines = ['data: {"candidates":[{"content":{"parts":[{"text":"a"}]}}]}', "",
                'data: {"candidates":[{"content":{"parts":[{"text":"b"}]},"finishReason":"STOP"}]}', "",
                "data: [DONE]", ""]
    br_frames = b"".join([
        te.encode_event_stream_event("contentBlockDelta", {
            "contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "a"}}}),
        te.encode_event_stream_event("messageStop", {"stopReason": "end_turn"}),
    ])
    cancelled = {}
    for label, fn in (
        ("azure", lambda: te.azure_parse_sse_stream(FakeSSE(az_lines), cancel_check=lambda: True)),
        ("bedrock", lambda: te.bedrock_parse_converse_stream(FakeBin(br_frames), cancel_check=lambda: True)),
        ("vertex", lambda: te.vertex_parse_sse_stream(FakeSSE(vx_lines), cancel_check=lambda: True)),
    ):
        try:
            fn()
            cancelled[label] = False
        except te.StreamCancelled:
            cancelled[label] = True
    cancel_ok = all(cancelled.values())

    # --- identity/token expiry fails closed before egress ---
    az_expire_ok = False
    try:
        te.azure_build_headers("", auth_mode="aad", aad_token="tok",
                               token_expires_at=time.time() - 10)
    except ValueError as exc:
        az_expire_ok = "expired" in str(exc).lower()
    before_hits = count_reqs()
    cfg_vx_exp = ecfg(te.GOOGLE_VERTEX, model="gemini-2.5-pro",
                      vertex_access_token="expired-token",
                      vertex_token_expires_at=time.time() - 60)
    vx_expire_ok = False
    try:
        LLMClient(cfg_vx_exp).chat([{"role": "user", "content": "hi"}], 50)
    except Exception as exc:
        vx_expire_ok = "expired" in str(exc).lower() and count_reqs() == before_hits
    expire_ok = az_expire_ok and vx_expire_ok

    # --- proxy / custom CA fail-closed TLS ---
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pedacito-lane-ca")])
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    ca_cert = (x509.CertificateBuilder().subject_name(ca_subj).issuer_name(ca_subj)
               .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now_dt - datetime.timedelta(days=1))
               .not_valid_after(now_dt + datetime.timedelta(days=365))
               .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
               .sign(ca_key, hashes.SHA256()))
    ca_path = base / "ca.pem"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    ca_ok = False
    try:
        validated = net.validate_ca_bundle(str(ca_path))
        ctx = net.ssl_context_for(ca_bundle_path=str(ca_path))
        opts = net.request_transport_options(ca_bundle_path=str(ca_path))
        missing_raises = False
        garbage = base / "garbage.pem"
        garbage.write_text("not a pem", encoding="utf-8")
        try:
            net.validate_ca_bundle(str(base / "missing.pem"))
        except net.TransportConfigError:
            missing_raises = True
        garbage_raises = False
        try:
            net.validate_ca_bundle(str(garbage))
        except net.TransportConfigError:
            garbage_raises = True
        class NoVerify:
            verify_ssl = False
            ca_bundle_path = str(ca_path)
        noverify_raises = False
        try:
            net.ssl_context_for(NoVerify())
        except net.TransportConfigError:
            noverify_raises = True
        ca_ok = (validated == str(ca_path)
                 and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True
                 and opts.get("verify") == str(ca_path) and opts.get("tls_verify") is True
                 and missing_raises and garbage_raises and noverify_raises)
    except Exception:
        ca_ok = False
    proxy_ok = False
    try:
        os.environ["HTTPS_PROXY"] = "http://env-https:3128"
        os.environ["HTTP_PROXY"] = "http://env-http:3128"
        cfg_p = ecfg(te.AZURE_OPENAI)
        env_ok = net.proxy_url_for("https", cfg_p) == "http://env-https:3128"
        cfg_p.https_proxy = "http://cfg-https:3128"
        cfg_ok = net.proxy_url_for("https", cfg_p) == "http://cfg-https:3128"
        explicit_ok = net.proxy_url_for("https", cfg_p, explicit="http://explicit:3128") == "http://explicit:3128"
        os.environ["NO_PROXY"] = "internal.example,.corp.example"
        cfg2 = ecfg(te.AZURE_OPENAI)
        cfg2.https_proxy = "http://cfg-https:3128"
        no_proxy_ok = (net.proxy_url_for("https://api.internal.example/v1", cfg2) == ""
                       and net.proxy_url_for("https://x.corp.example/v1", cfg2) == ""
                       and net.proxy_url_for("https://public.example/v1", cfg2) == "http://cfg-https:3128")
        bad_proxy_ok = False
        cfg2.https_proxy = "ftp://bad:21"
        try:
            net.proxy_url_for("https", cfg2)
        except net.TransportConfigError:
            bad_proxy_ok = True
        proxy_ok = all((env_ok, cfg_ok, explicit_ok, no_proxy_ok, bad_proxy_ok))
    except Exception:
        proxy_ok = False
    finally:
        for k in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
            os.environ.pop(k, None)

    # --- pricing, readiness unverified, WP-9208 receipt reconciliation ---
    cfg_unknown = ecfg(te.AZURE_OPENAI, base_url="")
    rates_unknown = te.resolve_enterprise_pricing(cfg_unknown, provider=te.AZURE_OPENAI,
                                                  model="gpt-4o-deploy")
    cfg_priced = ecfg(te.AZURE_OPENAI, base_url="")
    cfg_priced.enterprise_price_input_per_mtok = 2.5
    cfg_priced.enterprise_price_output_per_mtok = 10.0
    cfg_priced.sources["enterprise_price_input_per_mtok"] = "user config"
    cfg_priced.sources["enterprise_price_output_per_mtok"] = "user config"
    rates_known = te.resolve_enterprise_pricing(cfg_priced, provider=te.AZURE_OPENAI,
                                                model="gpt-4o-deploy")
    rates_direct = te.resolve_enterprise_pricing(ecfg(te.AZURE_OPENAI, base_url="", model="gpt-4o"),
                                                 provider=te.AZURE_OPENAI, model="gpt-4o")
    rates_unverified_cat = te.resolve_enterprise_pricing(
        ecfg(te.GOOGLE_VERTEX, base_url="", model="gemini-x"),
        provider=te.GOOGLE_VERTEX, model="gemini-x",
        catalog={("google-vertex", "gemini-x"): {
            "input_per_mtok": 0.5, "output_per_mtok": 1.5, "verified": False}})
    pricing_ok = (rates_unknown.get("price_status") == "unknown"
                  and rates_unknown.get("verified") is False
                  and rates_unknown.get("input_per_mtok") is None
                  and rates_unknown.get("direct_discount_inherited") is False
                  and rates_known.get("price_status") == "known"
                  and rates_known.get("verified") is True
                  and rates_known.get("rate_source") == "enterprise_config"
                  and abs(float(rates_known.get("input_per_mtok") or 0) - 2.5) < 1e-9
                  and abs(float(rates_known.get("output_per_mtok") or 0) - 10.0) < 1e-9
                  and rates_direct.get("price_status") == "unknown"
                  and rates_direct.get("direct_discount_inherited") is False
                  and rates_unverified_cat.get("price_status") == "unknown"
                  and rates_unverified_cat.get("rate_source") == "enterprise_catalog_unverified")
    rec = te.enterprise_usage_receipt(
        te.AZURE_OPENAI, model="gpt-4o-deploy",
        usage={"prompt_tokens": 1000, "completion_tokens": 250,
               "prompt_tokens_details": {"cached_tokens": 0}},
        cfg=cfg_priced, request_id="req-lane")
    receipt_shape_ok = (rec.get("schema") == "pedacito.enterprise-usage-receipt/1"
                        and rec.get("provider") == "azure-openai"
                        and rec.get("pricing", {}).get("price_status") == "known"
                        and rec.get("pricing", {}).get("rate_source") == "enterprise_config"
                        and rec.get("direct_discount_inherited") is False
                        and rec.get("pricing", {}).get("direct_discount_inherited") is False
                        and rec.get("usage_evidence", {}).get("schema") == "wp9619.usage-evidence.v1")
    def bounded_quote(cfg, bound_usd, tag):
        quote = billing.quote_attempt(
            cfg, payload={"model": cfg.model, "messages": [{"role": "user", "content": "hi"}],
                          "max_tokens": 10}, max_tokens=10, estimate_fn=estimate_tokens)
        return dataclasses.replace(
            quote, quote_id=f"qt_{tag}", upper_bound_usd=bound_usd,
            defensible_upper_bound_usd=bound_usd, upper_bound_proven=True,
            count_confidence=billing.COUNT_DEFENSIBLE_UPPER_BOUND,
            unknown_components=())
    ledger = billing.BillingLedger(base / "reconcile.json", root_task_id="lane-9208",
                                   max_cost_usd=1.0, strict=True)
    quote = bounded_quote(cfg_priced, 0.05, "reconcile")
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    ledger.record_wire_post(rid)
    cost = billing.compute_actual_cost(quote, rec["usage"])
    ledger.settle(rid, cost)
    snapshot = ledger.snapshot()
    ledger_receipt = ledger.export_receipt()
    entries = ledger_receipt.get("entries") or []
    reconcile_ok = (abs(cost.actual_usd - 0.005) < 1e-9
                    and abs(snapshot.get("spent_usd", -1) - 0.005) < 1e-9
                    and len(entries) == 1 and entries[0].get("status") == "settled"
                    and abs(entries[0].get("actual_usd", -1) - 0.005) < 1e-9
                    and "discount" not in str(quote.rate_source).lower())

    # --- managed ceilings fail closed before egress ---
    before_hits = count_reqs()
    cfg_strict = ecfg(te.AZURE_OPENAI, model="gpt-4o-deploy")
    client_strict = LLMClient(cfg_strict)
    strict_ledger = billing.BillingLedger(base / "strict.json", root_task_id="lane-strict",
                                          max_cost_usd=5.0, strict=True)
    strict_refused = False
    try:
        with billing.use_ledger(strict_ledger, cfg_strict):
            client_strict.chat([{"role": "user", "content": "hi"}], 100)
    except Exception as exc:
        strict_refused = "unknown" in str(exc).lower() and count_reqs() == before_hits
    daily = billing.BillingLedger(base / "daily.json", root_task_id="lane-daily",
                                  max_cost_usd=0.0, daily_limit_usd=0.01, strict=True)
    q1 = bounded_quote(cfg_priced, 0.005, "daily-1")
    r1 = daily.reserve(q1); daily.mark_dispatched(r1); daily.record_wire_post(r1)
    daily.settle(r1, billing.compute_actual_cost(q1, {"prompt_tokens": 4000, "completion_tokens": 1000}))
    daily_refused = False
    try:
        daily.reserve(bounded_quote(cfg_priced, 0.001, "daily-2"))
    except billing.StrictBudgetRefusal as exc:
        daily_refused = exc.reason_code == "daily_cap_exceeded"
    capped = billing.BillingLedger(base / "max.json", root_task_id="lane-max",
                                   max_cost_usd=0.015, strict=True)
    qa = bounded_quote(cfg_priced, 0.005, "max-1")
    ra = capped.reserve(qa); capped.mark_dispatched(ra); capped.record_wire_post(ra)
    capped.settle(ra, billing.compute_actual_cost(qa, {"prompt_tokens": 4000, "completion_tokens": 1000}))
    max_refused = False
    try:
        capped.reserve(bounded_quote(cfg_priced, 0.001, "max-2"))
    except billing.StrictBudgetRefusal as exc:
        max_refused = exc.reason_code == "cap_exceeded"
    ceilings_ok = strict_refused and daily_refused and max_refused

    # --- encrypted headless credential store + unavailable-store fail-closed ---
    os.environ["PEDACITO_CREDENTIAL_STORE_KEY"] = "lane-master-key"
    store_path = base / "creds.enc"
    ref = secrets_store.store_enterprise_credential(
        "azure-openai", "prod", "sk-RAW-SECRET-LANE", path=store_path)
    raw_bytes = store_path.read_bytes()
    envelope = json.loads(raw_bytes.decode("utf-8"))
    status = secrets_store.EncryptedCredentialStore(store_path).status()
    store_ok = (ref == "store:azure-openai:prod"
                and "sk-RAW-SECRET-LANE" not in ref
                and b"sk-RAW-SECRET-LANE" not in raw_bytes
                and envelope.get("format") == "pedacito-credential-store/1"
                and envelope.get("kdf") == "pbkdf2-sha256"
                and bool(envelope.get("ciphertext") and envelope.get("nonce") and envelope.get("salt"))
                and secrets_store.resolve_encrypted_store_ref(ref, path=store_path) == "sk-RAW-SECRET-LANE"
                and status.get("encrypted") is True and status.get("plaintext_fallback") is False
                and status.get("corrupt") is False and "sk-RAW-SECRET-LANE" not in json.dumps(status)
                and (os.name == "nt" or stat_mode(store_path) == 0o600))
    corrupt = base / "corrupt.enc"
    corrupt.write_text('{"api_key": "sk-plaintext-left-behind"}', encoding="utf-8")
    corrupt_raises = False
    try:
        secrets_store.EncryptedCredentialStore(corrupt).get("anything")
    except secrets_store.SecretStoreError:
        corrupt_raises = True
    corrupt_status = secrets_store.EncryptedCredentialStore(corrupt).status()
    wrong_key_raises = False
    try:
        secrets_store.EncryptedCredentialStore(store_path, key=b"wrong-key-bytes").get("azure-openai:prod")
    except secrets_store.SecretStoreError:
        wrong_key_raises = True
    os.environ.pop("PEDACITO_CREDENTIAL_STORE_KEY", None)
    missing_key_raises = False
    try:
        secrets_store.EncryptedCredentialStore(store_path).get("azure-openai:prod")
    except secrets_store.SecretStoreError as exc:
        missing_key_raises = "key" in str(exc).lower()
    cfg_bad_store = ecfg(te.GOOGLE_VERTEX, base_url="",
                         credential_store_path=str(corrupt),
                         enterprise_credential_ref="store:google-vertex:absent")
    unavailable_fallback = False
    try:
        secrets_store.resolve_provider_credential(cfg_bad_store, "google-vertex")
    except secrets_store.SecretStoreError:
        unavailable_fallback = True
    store_failclosed_ok = (corrupt_raises and corrupt_status.get("corrupt") is True
                           and corrupt_status.get("plaintext_fallback") is False
                           and wrong_key_raises and missing_key_raises and unavailable_fallback)

    # --- WP-9906 surrogate-credential proxy isolation (worker never sees raw) ---
    cfg_sur = ecfg(te.AZURE_OPENAI, azure_openai_resource="myres", base_url="")
    headers = te.enterprise_auth_headers(cfg_sur, provider=te.AZURE_OPENAI,
                                         credential="sk-RAW-AZ")
    handle_ok = (headers.get("api-key", "").startswith("pdc-surrogate-")
                 and "sk-RAW-AZ" not in json.dumps(headers))
    approved_url = "https://myres.openai.azure.com/openai/deployments/gpt-4o-deploy/chat/completions"
    resolved = te.resolve_enterprise_headers(approved_url, headers)
    resolved_ok = resolved.get("api-key") == "sk-RAW-AZ"
    unapproved_raises = False
    try:
        te.resolve_enterprise_headers("https://evil.example.com/steal", headers)
    except surrogate_proxy.SurrogateDeniedError:
        unapproved_raises = True
    env_cfg = ecfg(te.AZURE_OPENAI, azure_openai_resource="myres", base_url="")
    child_env = te.enterprise_surrogate_env(
        env_cfg, provider=te.AZURE_OPENAI,
        base_env={"AZURE_OPENAI_API_KEY": "sk-RAW-ENV",
                  "AZURE_OPENAI_ACCESS_TOKEN": "tok-RAW-ENV",
                  "SOME_SECRET_TOKEN": "leaky-value",
                  "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                  "HOME": str(base)})
    env_ok = ("sk-RAW-ENV" not in child_env.values()
              and "tok-RAW-ENV" not in child_env.values()
              and child_env.get("AZURE_OPENAI_API_KEY", "").startswith("pdc-surrogate-")
              and child_env.get("AZURE_OPENAI_ACCESS_TOKEN", "").startswith("pdc-surrogate-")
              and "SOME_SECRET_TOKEN" not in child_env
              and child_env.get("PATH") is not None)
    import subprocess
    child = subprocess.run(
        [sys.executable, "-I", "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        env=child_env, capture_output=True, text=True, encoding="utf-8", timeout=10)
    worker_sanitized = ("sk-RAW-ENV" not in child.stdout and "tok-RAW-ENV" not in child.stdout
                        and "pdc-surrogate-" in child.stdout and child.returncode == 0)
    # loopback surrogate proxy end-to-end swap for approved host
    dest_hostport = f"127.0.0.1:{port}"
    approved_h = te.register_enterprise_credential(
        "sk-PROXY-RAW", te.GOOGLE_VERTEX, approved_hosts=(dest_hostport,),
        header="Authorization", template="Bearer {secret}")
    unapproved_h = te.register_enterprise_credential(
        "sk-PROXY-UNAPPROVED", te.GOOGLE_VERTEX, approved_hosts=("other.example.com",),
        header="Authorization", template="Bearer {secret}")
    proxy_iso_ok = False
    try:
        import requests
        proxy = surrogate_proxy.SurrogateProxy(approved_hosts=(dest_hostport,)).start()
        try:
            nested = {}
            def forward(method, path, headers=None, body=None, timeout=5):
                # not used; use requests via proxy
                return None
            before_hdr_count = len(requests_seen)
            resp = requests.get(f"{loop_base}/probe", headers={"Authorization": approved_h},
                                proxies={"http": proxy.proxy_url}, timeout=10)
            seen = requests_seen[before_hdr_count:]
            resp2 = requests.get(f"{loop_base}/probe2", headers={"Authorization": unapproved_h},
                                 proxies={"http": proxy.proxy_url}, timeout=10)
            proxy_iso_ok = (resp.status_code == 200 and bool(seen)
                            and seen[-1]["headers"].get("Authorization") == "Bearer sk-PROXY-RAW"
                            and not any(str(v).startswith("pdc-surrogate-") for v in seen[-1]["headers"].values())
                            and resp2.status_code == 403 and "not approved" in resp2.text.lower())
        finally:
            proxy.stop()
    except Exception:
        proxy_iso_ok = False
    finally:
        surrogate_proxy.reset_surrogates()
    surrogate_ok = all((handle_ok, resolved_ok, unapproved_raises, env_ok,
                        worker_sanitized, proxy_iso_ok))

    # --- readiness artifact marks live cloud unverified / deferred (offline validate) ---
    from pedacito import cli
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(["config", "enterprise", "validate", "--provider", "azure-openai",
                       "--resource", "myres", "--deployment", "gpt-4o-deploy",
                       "--api-version", "2024-10-21", "--json"])
    try:
        valid = json.loads(buf.getvalue())
    except Exception:
        valid = {}
    readiness_ok = (rc == 0 and valid.get("ok") is True
                    and valid.get("pricing", {}).get("price_status") == "unknown"
                    and valid.get("pricing", {}).get("verified") is False
                    and valid.get("pricing", {}).get("direct_discount_inherited") is False
                    and valid.get("missing") == [] and valid.get("errors") == [])

    print("RESULT=" + json.dumps({
        "lazy_ok": lazy_ok, "contracts_ok": contracts_ok,
        "provider_results": provider_results, "cancel_ok": cancel_ok,
        "expire_ok": expire_ok, "ca_ok": ca_ok, "proxy_ok": proxy_ok,
        "pricing_ok": pricing_ok, "receipt_shape_ok": receipt_shape_ok,
        "reconcile_ok": reconcile_ok, "ceilings_ok": ceilings_ok,
        "store_ok": store_ok, "store_failclosed_ok": store_failclosed_ok,
        "surrogate_ok": surrogate_ok, "readiness_ok": readiness_ok,
    }))
finally:
    srv.shutdown(); srv.server_close(); th.join(5)
    for k, v in saved_env.items():
        if v is None: os.environ.pop(k, None)
        else: os.environ[k] = v
"""
            base = self.lane_dir / "r7-010-enterprise"
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
            data = self._probe(probe_code, base, timeout=75)
            for key in ['lazy_ok', 'contracts_ok', 'cancel_ok', 'expire_ok', 'ca_ok', 'proxy_ok', 'pricing_ok', 'receipt_shape_ok', 'reconcile_ok', 'ceilings_ok', 'store_ok', 'store_failclosed_ok', 'surrogate_ok', 'readiness_ok']:
                _need(data.get(key) is True,
                      f"R7-010 enterprise-mock check {key} failed: {_compact(data)}")
            providers = data.get("provider_results") or {}
            for name in ("azure", "bedrock", "vertex"):
                _need(providers.get(name) is True,
                      f"R7-010 enterprise provider {name} contract failed: {_compact(data)}")
            return "R7-010 enterprise-mock check: all checks passed"

        def r6_010_security_mode() -> str:
            """R6-010 security mode offline/loopback checks: exposed listener, weak credential, expired loopback TLS, public IP refusal, ingress token strip, baselines/redaction/export, zero remediation without consent."""
            probe_code = r"""
import io, json, os, shutil, socket, ssl, stat, subprocess, sys, threading, time
from pathlib import Path
from types import SimpleNamespace

base = Path(sys.argv[1])
base.mkdir(parents=True, exist_ok=True)
from pedacito import security, security_lan, security_mode
from pedacito.config import Config

def clean_probes(**overrides):
    p = {
        "listeners": [],
        "firewall_probe": lambda: {"status": "active", "detail": "fixture firewall"},
        "sshd_config": "PermitRootLogin no\nPasswordAuthentication no\nPubkeyAuthentication yes\n",
        "persistence_probe": lambda: {"entries": []},
        "advisory_probe": lambda: {"status": "ok", "detail": "fixture advisories"},
    }
    p.update(overrides)
    return p

# 1 exposed loopback listener fixture (wildcard bind flagged high)
home1 = base / "home-listen"
home1.mkdir()
r1 = security_mode.run_local_security_scan(offline=True, home=home1, **clean_probes(
    listeners=[{"address": "0.0.0.0", "port": 11434, "process": "ollama"}]))
exposed = [f for f in r1["findings"] if f["id"] == "exposed_listener"]
exposed_ok = (r1["ok"] is True and r1["network_calls"] == 0 and len(exposed) == 1
              and exposed[0]["severity"] == "high")

# 2 weak 0o644 credential file
home2 = base / "home-weak"
cred_dir = home2 / ".config" / "pedacito"
cred_dir.mkdir(parents=True)
cred_dir.chmod(0o700)
cred = cred_dir / "api_keys.json"
cred.write_text('{"openai": "dummy-not-real"}\n', encoding="utf-8")
cred.chmod(0o644)
r2 = security_mode.run_local_security_scan(offline=True, home=home2, **clean_probes())
creds = [f for f in r2["findings"] if f["id"] == "credential_file_permissions"]
weak_ok = (bool(creds) and creds[0]["severity"] == "high"
           and "chmod 600" in creds[0]["remediation"]
           and "api_keys.json" in creds[0]["title"])

# 3 expired loopback TLS cert (real loopback TLS server)
cert = base / "expired-cert.pem"
key = base / "expired-key.pem"
tls_ok = False
if shutil.which("openssl"):
    proc = subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(key), "-out", str(cert),
        "-subj", "/CN=pedacito-lane-expired",
        "-not_before", "20200101000000Z", "-not_after", "20200102000000Z",
    ], capture_output=True, timeout=20)
    if proc.returncode == 0 and cert.is_file() and key.is_file():
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.listen(8)
        s.settimeout(0.25)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        stop = threading.Event()
        def serve():
            while not stop.is_set():
                try:
                    conn, _ = s.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    tls = ctx.wrap_socket(conn, server_side=True)
                    try:
                        tls.recv(64)
                    except OSError:
                        pass
                    tls.close()
                except Exception:
                    try:
                        conn.close()
                    except OSError:
                        pass
            try:
                s.close()
            except OSError:
                pass
        th = threading.Thread(target=serve, daemon=True)
        th.start()
        try:
            rep = security_lan.scan_lan(["127.0.0.1"], offline=False, timeout=0.4, ports=[port])
        finally:
            stop.set()
            th.join(3)
        by_id = {str(f.get("id")): f for f in rep.get("findings", [])}
        tls_ok = (rep.get("ok") is True
                  and by_id.get("lan_tls_expired", {}).get("severity") == "high"
                  and by_id.get("lan_tls_self_signed", {}).get("severity") == "medium")
if not tls_ok:
    rep = security_lan.scan_lan(
        ["127.0.0.1"], offline=False, ports=[8443],
        probe=lambda h, p: True,
        tls_probe=lambda h, p: {
            "protocol": "TLSv1.3", "cipher": "TLS_AES_256_GCM_SHA384",
            "expired": True, "self_signed": True, "fingerprint": "ab" * 32,
            "not_after": "Jan  1 00:00:00 2020 GMT",
            "subject": "CN=lane-expired", "issuer": "CN=lane-expired"})
    by_id = {str(f.get("id")): f for f in rep.get("findings", [])}
    tls_ok = (rep.get("ok") is True
              and by_id.get("lan_tls_expired", {}).get("severity") == "high"
              and by_id.get("lan_tls_self_signed", {}).get("severity") == "medium")

# 4 public/external IP refusal control (API + CLI)
pub_refused = False
try:
    security_mode.validate_scope(["8.8.8.8"], confirm_scope=True)
except security_mode.SecurityScopeError:
    pub_refused = True
try:
    security_lan.validate_lan_targets(["8.8.8.8"], confirm_scope=True)
    lan_refused = False
except security_mode.SecurityScopeError:
    lan_refused = True
else:
    lan_refused = False
pub_rep = security_lan.scan_lan(["8.8.8.8"], confirm_scope=True)
rep_refused = (pub_rep.get("ok") is False and pub_rep.get("refused") is True
               and pub_rep.get("network_calls") == 0)
from pedacito import cli
buf = io.StringIO()
with __import__("contextlib").redirect_stdout(buf):
    rc = cli.main(["security", "scan", "--targets", "8.8.8.8", "--confirm-scope", "--json"])
try:
    clip = json.loads(buf.getvalue())
except Exception:
    clip = {}
cli_refused = rc == 2 and clip.get("refused") is True
public_ok = pub_refused and lan_refused and rep_refused and cli_refused

# 5 synthetic OTP/magic-link/password-reset token stripping before model context
MARKER = security.INGRESS_REDACTED
f = security.filter_ingress_sensitive_tokens
otp_en = f("Your verification code is 123 456")
otp_es = f("tu código de verificación es 482913")
reset = f("Password reset: https://app.example.com/reset-password?token=abc123def456ghi789 expires soon.")
magic = f("Sign in: https://login.example.com/magic?token=xyz789secret")
benign = "return 42; port 8080; order 123456"
filter_ok = (MARKER in otp_en and "123 456" not in otp_en
             and MARKER in otp_es and "482913" not in otp_es
             and MARKER in reset and "reset-password" not in reset and "abc123def456ghi789" not in reset
             and MARKER in magic and "/magic" not in magic and "xyz789secret" not in magic
             and f(otp_en) == otp_en and f(benign) == benign)
from pedacito.loop import gather
agent = SimpleNamespace(cfg=SimpleNamespace(max_observation_tokens=5000))
go = gather.cap_observation(agent, "fetch", "Service replied: your verification code is 123 456")
gather_ok = MARKER in go and "123 456" not in go
from pedacito import tools, mcp
proj = base / "proj"
proj.mkdir()
(proj / "magic.log").write_text(
    "login https://login.example.com/magic?token=abc987\n"
    "reset https://app.example.com/reset-password?token=zzz111\n", encoding="utf-8")
idx = SimpleNamespace(root=proj, resolve_file=lambda name: name, in_file=lambda _rel: [])
out_read = tools.execution.dispatch(idx, Config(), {"action": "read", "file": "magic.log", "start": 1, "end": 0})
mcp_out = mcp._format_tool_result(
    {"content": [{"type": "text", "text": "tu código de verificación es 482913"}]},
    Config(), "auth-server", 2000, "[... {excess} chars omitted]")
ingress_ok = (gather_ok and MARKER in out_read and "abc987" not in out_read
              and "zzz111" not in out_read and "/magic" not in out_read
              and MARKER in mcp_out and "482913" not in mcp_out)

# 6 baseline mode 0600 + diff + redacted export + zero remediation without consent
bl = base / "baseline.json"
res1 = security_lan.scan_and_diff(["127.0.0.1"], offline=True, baseline_path=bl, ports=[8080], probe=lambda h, p: False)
mode1 = stat.S_IMODE(bl.stat().st_mode) if bl.is_file() else -1
res2 = security_lan.scan_and_diff(["127.0.0.1"], offline=True, baseline_path=bl, ports=[8080], probe=lambda h, p: False)
baseline_ok = (res1.get("first_scan") is True and res1.get("saved") is True
               and mode1 == 0o600 and res2.get("first_scan") is False
               and [x.get("id") for x in (res2.get("diff") or {}).get("unchanged", [])] == ["lan_scan_offline"])
old_rep = {"ok": True, "mode": "lan", "offline": False, "scope": ["127.0.0.1"],
           "hosts": [{"host": "192.168.1.5", "address": "192.168.1.5",
                      "address_kind": "private", "ports": [80], "services": [],
                      "banners": {}, "tls": {}}],
           "findings": [{"id": "f1", "severity": "medium", "category": "network",
                         "title": "Old finding", "detail": "old", "remediation": "x",
                         "status": "warning", "evidence": "x"}],
           "checks": [], "network_calls": 0, "summary": {}}
new_rep = {"ok": True, "mode": "lan", "offline": False, "scope": ["prompt.ts.net"],
           "hosts": [{"host": "prompt.ts.net", "address": "192.168.1.5",
                      "address_kind": "private", "ports": [8080], "services": [],
                      "banners": {"8080": "admin at 127.0.0.1:8080 api_key=supersecret"},
                      "tls": {}},
                     {"host": "10.0.0.5", "address": "10.0.0.5",
                      "address_kind": "private", "ports": [22], "services": [],
                      "banners": {}, "tls": {}}],
           "findings": [{"id": "f2", "severity": "high", "category": "web",
                         "title": "Unauthenticated admin on router.lan",
                         "detail": "Bearer abc123secret accepted; password: hunter2; peer 10.0.0.5:22",
                         "remediation": "Bind to loopback.", "status": "warning",
                         "evidence": "127.0.0.1:8080 open"}],
           "checks": [], "network_calls": 3, "summary": {}}
diff = security_lan.diff_baselines(old_rep, new_rep)
diff_ok = (set(diff) == {"new_hosts", "removed_hosts", "newly_opened_ports",
                         "closed_ports", "changed_certs", "new_findings",
                         "resolved_findings", "unchanged"}
           and "10.0.0.5" in [h.get("host") for h in diff["new_hosts"]]
           and "192.168.1.5" in [h.get("host") for h in diff["removed_hosts"]]
           and [f.get("id") for f in diff["new_findings"]] == ["f2"]
           and [f.get("id") for f in diff["resolved_findings"]] == ["f1"]
           and {("prompt.ts.net", 8080), ("10.0.0.5", 22)} <=
               {(e.get("host"), e.get("port")) for e in diff["newly_opened_ports"]})
secrets = ("prompt.ts.net", "router.lan", "192.168.1.5", "127.0.0.1",
           "10.0.0.5", "abc123secret", "supersecret", "hunter2")
red = security_lan.redact_report_for_export(new_rep)
red_text = json.dumps(red, ensure_ascii=False)
redact_ok = all(x not in red_text for x in secrets) and "[IP-" in red_text and "[HOST-" in red_text
exp_out = base / "export.json"
no_consent = security_lan.export_report(new_rep, consent=False, out_path=exp_out)
with_consent = security_lan.export_report(new_rep, consent=True, out_path=exp_out, format="json")
exp_text = exp_out.read_text(encoding="utf-8") if exp_out.is_file() else ""
export_ok = (no_consent.get("refused") is True and not no_consent.get("written")
             and exp_out.exists() and with_consent.get("written") is True
             and with_consent.get("redacted") is True
             and stat.S_IMODE(exp_out.stat().st_mode) == 0o600
             and all(x not in exp_text for x in secrets))
actions = security_lan.build_remediation_plan(new_rep)
spy_calls = []
def spy(a):
    spy_calls.append(a)
    return {"ok": True}
refused_rem = security_lan.apply_remediation(actions, consent=False, executor=spy)
preview_only = security_lan.apply_remediation(actions, consent=True)
remed_ok = (bool(actions) and all(a.get("requires_consent") is True and a.get("applied") is False for a in actions)
            and refused_rem.get("ok") is False and refused_rem.get("refused") is True
            and refused_rem.get("applied") == [] and refused_rem.get("mutated") is False
            and spy_calls == [] and preview_only.get("applied") == []
            and preview_only.get("mutated") is False and preview_only.get("preview_only") is True)

# 7 offline scan zero network calls with network entrypoints disabled
orig_socket = socket.socket
orig_conn = socket.create_connection
orig_urlopen = __import__("urllib.request").request.urlopen
def boom(*a, **k):
    raise AssertionError("network attempted in offline scan")
offline_ok = False
try:
    socket.socket = boom
    socket.create_connection = boom
    import urllib.request as ur
    ur.urlopen = boom
    r_off = security_mode.run_local_security_scan(offline=True, home=home1, **clean_probes(
        listeners=[{"address": "0.0.0.0", "port": 11434, "process": "ollama"}]))
    offline_ok = (r_off.get("ok") is True and r_off.get("network_calls") == 0
                  and any(f.get("id") == "exposed_listener" for f in r_off.get("findings", [])))
finally:
    socket.socket = orig_socket
    socket.create_connection = orig_conn
    import urllib.request as ur
    ur.urlopen = orig_urlopen

print("RESULT=" + json.dumps({
    "exposed_ok": exposed_ok, "weak_ok": weak_ok, "tls_ok": tls_ok,
    "public_ok": public_ok, "filter_ok": filter_ok, "ingress_ok": ingress_ok,
    "baseline_ok": baseline_ok, "diff_ok": diff_ok, "redact_ok": redact_ok,
    "export_ok": export_ok, "remed_ok": remed_ok, "offline_ok": offline_ok,
}))
"""
            base = self.lane_dir / "r6-010-security"
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
            data = self._probe(probe_code, base, timeout=60)
            for key in ['exposed_ok', 'weak_ok', 'tls_ok', 'public_ok', 'filter_ok', 'ingress_ok', 'baseline_ok', 'diff_ok', 'redact_ok', 'export_ok', 'remed_ok', 'offline_ok']:
                _need(data.get(key) is True,
                      f"R6-010 security-mode check {key} failed: {_compact(data)}")
            return "R6-010 security-mode check: all checks passed"
        self._case("R6-010-security-mode", "R6-010 security mode local/LAN/ingress/baseline/export checks", r6_010_security_mode)
        self._case("R7-010-enterprise-mock", "R7-010 enterprise offline loopback contracts + surrogate isolation + receipts", r7_010_enterprise_mock)
        self._case("R6-098-diagnose", "R6-098 structured failure diagnosis + prose control + redacted debug-report", r6_diagnose)
        self._case("R7-098-cost-bench", "R7-098 real-world cost benchmark fixtures + Decimal reconciliation + exports", r7_cost_bench)
        self._case("R6-099-protect-bare", "R6-099 bare-env protect-config, surrogate creds, 5s async, fast sensors, brokered external move/delete", r6_099_protect_bare)

    # ------------------------------------------------------------------ B2
    def _http_get(self, url: str, token: str = "", timeout: float = 3.0
                  ) -> tuple[int, str]:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(url)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with opener.open(req, timeout=timeout) as resp:
                return int(resp.status), resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return int(exc.code), exc.read().decode("utf-8", "replace")

    def _b2(self) -> None:
        proj9 = self._project("r9proj")
        proj11 = self._project("r11proj")
        git11 = self._project("r11git")

        def r9_daemon() -> str:
            state_dir = self.lane_dir / "daemon-state"
            started = False
            try:
                res = self._run_pdc(
                    ["daemon", "start", "--state-dir", str(state_dir), "--json"],
                    cwd=self.lane_dir, timeout=15)
                started = True
                info = self._json(res, "daemon start")
                _need(info.get("running") is True, "daemon start not running")
                pid = int(info.get("pid") or 0)
                port = int(info.get("port") or 0)
                _need(pid > 0 and port > 0, "daemon start missing pid/port")
                disc = state_dir / "daemon.json"
                _need(disc.is_file(), "daemon discovery file missing")
                mode = stat.S_IMODE(disc.stat().st_mode)
                _need(mode == 0o600,
                      f"daemon discovery mode {oct(mode)} != 0o600")
                d = json.loads(disc.read_text(encoding="utf-8"))
                token = str(d.get("token") or "")
                _need(token and int(d.get("port") or 0) == port,
                      "daemon discovery payload missing token/port")
                status_noauth, _ = self._http_get(
                    f"http://127.0.0.1:{port}/v1/sessions")
                _need(status_noauth == 401,
                      f"daemon accepted unauthenticated sessions ({status_noauth})")
                status_auth, body = self._http_get(
                    f"http://127.0.0.1:{port}/v1/sessions", token)
                _need(status_auth == 200,
                      f"authenticated daemon sessions status {status_auth}")
                _need(isinstance(json.loads(body).get("sessions"), list),
                      "daemon sessions response missing sessions list")
                st = self._json(self._run_pdc(
                    ["daemon", "status", "--state-dir", str(state_dir), "--json"],
                    timeout=10), "daemon status")
                _need(st.get("running") is True
                      and (st.get("health") or {}).get("ok") is True,
                      "daemon status unhealthy")
                sess = self._json(self._run_pdc(
                    ["daemon", "sessions", "--state-dir", str(state_dir), "--json"],
                    timeout=10), "daemon sessions")
                _need(isinstance(sess.get("sessions"), list),
                      "daemon sessions missing list")
                r = self._json(self._run_pdc(
                    ["daemon", "restart", "--state-dir", str(state_dir), "--json"],
                    timeout=15), "daemon restart")
                _need(r.get("restarted") is True
                      and int(r.get("previous_pid") or 0) == pid
                      and int(r.get("pid") or 0) not in (0, pid),
                      f"daemon restart did not replace pid: {_compact(r)}")
                new_pid = int(r.get("pid") or 0)
                sto = self._json(self._run_pdc(
                    ["daemon", "stop", "--state-dir", str(state_dir), "--json"],
                    timeout=10), "daemon stop")
                _need(sto.get("running") is False, "daemon stop still running")
                # Confirm the owned daemon process is gone (bounded poll).
                gone = False
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline:
                    try:
                        os.kill(new_pid, 0)
                    except ProcessLookupError:
                        gone = True
                        break
                    except PermissionError:
                        gone = True
                        break
                    time.sleep(0.05)
                _need(gone, f"daemon pid {new_pid} still alive after stop")
                return ("daemon discovery 0600; 401/200 auth; status/sessions; "
                        "restart new pid; stop cleans process")
            finally:
                if started:
                    try:
                        self._run_pdc(
                            ["daemon", "stop", "--state-dir", str(state_dir),
                             "--json"], timeout=5)
                    except Exception:
                        pass

        def r9_rpc() -> str:
            res = self._run_pdc(
                ["rpc", "--describe", "--root", str(proj9)],
                cwd=self.lane_dir, timeout=10)
            d = self._json(res, "rpc --describe")
            _need(d.get("protocol") == "pedacito-jsonl-rpc",
                  f"rpc protocol {d.get('protocol')!r}")
            _need(str(d.get("protocol_version") or "").startswith("0.5"),
                  f"rpc version {d.get('protocol_version')!r}")
            caps = d.get("capabilities") or {}
            for key in ("sessions", "event_seq_replay",
                        "permission_session_keyed", "sdk_conformance"):
                _need(caps.get(key) is True, f"rpc capability {key!r} false")
            vocab = ((d.get("envelope") or {}).get("permission_request") or {}
                     ).get("decision_vocabulary") or []
            _need("allow_session" in vocab,
                  "rpc permission vocabulary missing allow_session")
            return (f"rpc describe {d.get('protocol')} "
                    f"v{d.get('protocol_version')} capabilities+schema ok")

        def r9_acp() -> str:
            line = json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": 1, "capabilities": {},
                           "clientInfo": {"name": "wp9707-lane", "version": "1"}},
            }) + "\n"
            res = self._run_pdc(
                ["acp", "--root", str(proj9)],
                cwd=self.lane_dir, timeout=10, input_text=line)
            _need(not res.get("timed_out"), "acp initialize timed out")
            _need(res.get("rc") == 0,
                  f"acp rc={res.get('rc')} stderr={_compact(res.get('stderr'))}")
            first = next((ln for ln in (res.get("stdout") or "").splitlines()
                          if ln.strip().startswith("{")), "")
            _need(bool(first), f"acp emitted no JSON-RPC response: {_compact(res.get('stdout'))}")
            d = json.loads(first)
            result = d.get("result") or {}
            _need(d.get("id") == 1 and result.get("protocolVersion") == 1,
                  "acp initialize id/protocol mismatch")
            _need((result.get("agentInfo") or {}).get("name") == "pedacito",
                  "acp agentInfo name wrong")
            caps = result.get("agentCapabilities") or {}
            _need(caps.get("permissionRequests") is True,
                  "acp permissionRequests capability false")
            exp = ((caps.get("experimental") or {}).get("pedacito") or {})
            _need((exp.get("capabilities") or {}).get("sdk_conformance") is True,
                  "acp experimental sdk_conformance false")
            return "acp initialize protocolVersion=1 pedacito capabilities ok"

        def r9_sdk() -> str:
            code = (
                "import pedacito.sdk as s\n"
                "assert s.PROTOCOL_VERSION.startswith('0.5'), s.PROTOCOL_VERSION\n"
                "assert hasattr(s, 'PedacitoClient') and hasattr(s, 'AsyncPedacitoClient')\n"
                "s.check_protocol('0.5.0')\n"
                "bad = []\n"
                "for v in ('1.0.0', '0.5.2-beta', '0.5.foo'):\n"
                "    try:\n"
                "        s.check_protocol(v)\n"
                "    except s.ProtocolMismatchError:\n"
                "        bad.append(v)\n"
                "assert len(bad) == 3, bad\n"
                "print('sdk protocol', s.PROTOCOL_VERSION, 'compatible')\n"
            )
            res = self._run_python(["-c", code], cwd=self.lane_dir, timeout=10)
            _need(not res.get("timed_out"), "python SDK probe timed out")
            _need(res.get("rc") == 0,
                  f"python SDK probe rc={res.get('rc')}: {_compact(res.get('stderr'))}")
            _need("sdk protocol" in (res.get("stdout") or ""),
                  "python SDK probe produced no marker")
            return "installed Python SDK exposes sync/async clients + protocol guards"

        def r9_remote() -> str:
            con = self._run_pdc(
                ["connect", "user@host:/proj", "--dry-run", "--no-browser"],
                cwd=self.lane_dir, timeout=10)
            _need(con.get("rc") == 0,
                  f"connect --dry-run rc={con.get('rc')}: {_compact(con.get('stderr'))}")
            out = con.get("stdout") or ""
            _need("ssh -N -L" in out and "127.0.0.1" in out
                  and "user@host" in out and "/proj" in out,
                  f"connect dry-run output incomplete: {_compact(out)}")
            srv = self._run_pdc(
                ["serve", "--host", "0.0.0.0", "--port", "0", "--wait", "1",
                 "--", self.python, "-c", "print(1)"],
                cwd=self.lane_dir, timeout=10)
            _need(not srv.get("timed_out"), "serve non-loopback guard timed out")
            _need(srv.get("rc") != 0,
                  "serve allowed a non-loopback bind without opt-in/TLS")
            sblob = (srv.get("stdout") or "") + "\n" + (srv.get("stderr") or "")
            _need("non-loopback bind needs --allow-remote" in sblob,
                  f"serve guard wording missing: {_compact(sblob)}")
            return "connect dry-run prints ssh loopback tunnel; non-loopback serve refused"

        def r11_mcp() -> str:
            res = self._run_pdc(
                ["mcp", "--list-recipes", "--json"],
                cwd=self.lane_dir, timeout=10)
            d = self._json(res, "mcp --list-recipes")
            _need(isinstance(d, list), "mcp recipes not a list")
            names = {str(x.get("name")) for x in d if isinstance(x, dict)}
            _need({"filesystem", "github", "sqlite", "postgres",
                   "playwright", "fetch"} <= names,
                  f"mcp recipes missing expected names: {sorted(names)}")
            lst = self._run_pdc(
                ["mcp", "list", "--json"], cwd=self.lane_dir, timeout=10)
            _need(lst.get("rc") == 0,
                  f"mcp list rc={lst.get('rc')}: {_compact(lst.get('stderr'))}")
            _need("Traceback" not in (lst.get("stdout", "") + lst.get("stderr", "")),
                  "mcp list emitted traceback")
            return f"mcp offline recipes {sorted(names)}; empty list clean"

        def r11_lsp() -> str:
            res = self._run_pdc(
                ["lsp", "--file", "app.py", "--op", "definition",
                 "--line", "2", "--column", "1", "--root", str(proj11)],
                cwd=self.lane_dir, timeout=10)
            _need(not res.get("timed_out"), "lsp probe timed out")
            _need(res.get("rc") != 0,
                  "lsp succeeded despite no language server configured")
            blob = (res.get("stdout") or "") + "\n" + (res.get("stderr") or "")
            _need("LSP definition failed" in blob
                  and "no language server configured" in blob,
                  f"lsp diagnostic unclear: {_compact(blob)}")
            _need("Traceback" not in blob, "lsp failure leaked traceback")
            return "lsp without server fails cleanly with diagnostic and no traceback"

        def r11_rename() -> str:
            _write_text(proj11 / "lib.py",
                        "def old_name(x):\n"
                        "    # comment old_name stays\n"
                        "    return x + 1\n")
            _write_text(proj11 / "use.py",
                        "from lib import old_name\n"
                        "print(old_name(2))\n")
            dry = self._run_pdc(
                ["rename", "old_name", "new_name", "--root", str(proj11)],
                cwd=self.lane_dir, timeout=10)
            _need(dry.get("rc") == 0,
                  f"rename dry-run rc={dry.get('rc')}: {_compact(dry.get('stderr'))}")
            dout = dry.get("stdout") or ""
            _need("would rename" in dout and "--- a/lib.py" in dout
                  and "dry run: nothing written" in dout,
                  f"rename dry-run output incomplete: {_compact(dout)}")
            _need("def old_name(x):" in (proj11 / "lib.py").read_text(),
                  "rename dry-run modified lib.py")
            app = self._run_pdc(
                ["rename", "old_name", "new_name", "--root", str(proj11),
                 "--apply"],
                cwd=self.lane_dir, timeout=10)
            _need(app.get("rc") == 0,
                  f"rename apply rc={app.get('rc')}: {_compact(app.get('stderr'))}")
            libtxt = (proj11 / "lib.py").read_text()
            usetxt = (proj11 / "use.py").read_text()
            _need("def new_name(x):" in libtxt and "old_name" in libtxt
                  and "# comment old_name stays" in libtxt,
                  "rename apply changed wrong text/comment in lib.py")
            _need("new_name" in usetxt and "old_name" not in usetxt,
                  "rename apply did not update use.py")
            return "rename dry-run+apply updated 3 occurrences; comments preserved"

        def r11_codemod() -> str:
            target = _write_text(proj11 / "target.py",
                                 "def f(x):\n    return x\n")
            before = target.read_bytes()
            listing = self._run_pdc(
                ["codemod", "list", str(proj11)],
                cwd=self.lane_dir, timeout=10)
            _need(listing.get("rc") == 0,
                  f"codemod list rc={listing.get('rc')}: {_compact(listing.get('stderr'))}")
            _need("Codemod recipes" in (listing.get("stdout") or "")
                  and "add_import" in (listing.get("stdout") or ""),
                  "codemod list missing recipes")
            prev = self._run_pdc(
                ["codemod", "preview", "add_import", "--file", "target.py",
                 "--symbol", "ignored", "--option", "module=json",
                 "--option", "name=dumps", "--root", str(proj11)],
                cwd=self.lane_dir, timeout=10)
            _need(prev.get("rc") == 0,
                  f"codemod preview rc={prev.get('rc')}: {_compact(prev.get('stderr'))}")
            pout = prev.get("stdout") or ""
            _need("Codemod preview" in pout and "from json import dumps" in pout
                  and "nothing written" in pout,
                  f"codemod preview output incomplete: {_compact(pout)}")
            _need(target.read_bytes() == before,
                  "codemod preview wrote to disk")
            return "codemod list+preview produced diff without writing"

        def r11_worktree() -> str:
            git_dir = git11
            for args in (
                ["init", "-q"],
                ["config", "user.email", "lane@example.invalid"],
                ["config", "user.name", "WP9707 Lane"],
                ["branch", "-M", "main"],
            ):
                r = self._run_exec(["git", "-C", str(git_dir)] + args, timeout=8)
                _need(r.get("rc") == 0,
                      f"git {args[0]} failed: {_compact(r.get('stderr'))}")
            _write_text(git_dir / "module.py",
                        "def stable(value):\n    return value\n")
            for args in (["add", "-A"], ["commit", "-qm", "lane fixture"]):
                r = self._run_exec(["git", "-C", str(git_dir)] + args, timeout=8)
                _need(r.get("rc") == 0,
                      f"git {args[0]} failed: {_compact(r.get('stderr'))}")
            _write_text(git_dir / "module.py",
                        "def stable(value):\n    return value  # dirty\n")
            dirty = self._run_pdc(
                ["worktree", "create", "wt1", "--root", str(git_dir)],
                cwd=self.lane_dir, timeout=12)
            _need(dirty.get("rc") != 0,
                  "worktree create accepted a dirty tree without opt-in")
            dblob = (dirty.get("stdout") or "") + "\n" + (dirty.get("stderr") or "")
            _need("uncommitted changes" in dblob,
                  f"dirty worktree refusal unclear: {_compact(dblob)}")
            r = self._run_exec(
                ["git", "-C", str(git_dir), "checkout", "--", "module.py"],
                timeout=8)
            _need(r.get("rc") == 0,
                  f"git checkout failed: {_compact(r.get('stderr'))}")
            cr = self._run_pdc(
                ["worktree", "create", "wt1", "--root", str(git_dir)],
                cwd=self.lane_dir, timeout=12)
            _need(cr.get("rc") == 0,
                  f"worktree create rc={cr.get('rc')}: {_compact(cr.get('stderr'))}")
            _need("Worktree:" in (cr.get("stdout") or ""),
                  f"worktree create output incomplete: {_compact(cr.get('stdout'))}")
            ls = self._run_pdc(
                ["worktree", "list", "--root", str(git_dir)],
                cwd=self.lane_dir, timeout=10)
            _need(ls.get("rc") == 0 and "wt1" in (ls.get("stdout") or ""),
                  f"worktree list missing wt1: {_compact(ls.get('stdout'))}")
            rm = self._run_pdc(
                ["worktree", "remove", "wt1", "--root", str(git_dir), "--force"],
                cwd=self.lane_dir, timeout=12)
            _need(rm.get("rc") == 0,
                  f"worktree remove rc={rm.get('rc')}: {_compact(rm.get('stderr'))}")
            gl = self._run_exec(["git", "-C", str(git_dir), "worktree", "list"],
                                timeout=8)
            _need(gl.get("rc") == 0 and "wt1" not in (gl.get("stdout") or ""),
                  f"worktree still listed after remove: {_compact(gl.get('stdout'))}")
            return "dirty refusal; create/list/remove worktree; git worktree clean"

        def r11_pr() -> str:
            res = self._run_pdc(
                ["pr", "--dry-run", "--json"], cwd=git11, timeout=12)
            _need(not res.get("timed_out"), "pr --dry-run timed out")
            _need(res.get("rc") == 0,
                  f"pr dry-run rc={res.get('rc')}: {_compact(res.get('stderr'))}")
            try:
                d = json.loads(res.get("stdout") or "")
            except Exception as exc:
                raise CaseFailure(f"pr dry-run stdout not pure JSON: {exc}")
            _need(d.get("ok") is True and d.get("dry_run") is True
                  and d.get("created") is False,
                  f"pr dry-run payload wrong: {_compact(d)}")
            return "pr --dry-run --json pure JSON ok; created=false (no publication)"

        def r11_skills() -> str:
            root = self.lane_dir / "r11-098-skills-cfg"
            if root.exists():
                shutil.rmtree(root, ignore_errors=True)
            proj = self._project("r11skillsproj")
            cfg_text = (
                'language = "en"\n'
                "[profiles.local-4b-8k]\n"
                'model = "local-4b"\n'
                "context_tokens = 8192\n"
                "[profiles.mid-35b-32k]\n"
                'model = "mid-35b"\n'
                "context_tokens = 32768\n"
                "[profiles.frontier-128k]\n"
                'model = "frontier-128k"\n'
                "context_tokens = 131072\n"
            )
            env = self._write_config_fixture(root, cfg_text)
            cfg_path = root / "pedacito" / "config.toml"
            before_data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))

            def list_rows(profile: str) -> list[dict]:
                res = self._run_pdc(
                    ["skills", "list", str(proj), "--json", "--profile",
                     profile, "--config", str(cfg_path)],
                    env=env, cwd=self.lane_dir, timeout=12)
                rows = self._json(res, f"skills list {profile}")
                _need(isinstance(rows, list) and len(rows) >= 15,
                      f"skills list {profile} returned too few rows: "
                      f"{len(rows) if isinstance(rows, list) else rows!r}")
                return rows

            def list_human(profile: str) -> str:
                res = self._run_pdc(
                    ["skills", "list", str(proj), "--profile", profile,
                     "--config", str(cfg_path)],
                    env=env, cwd=self.lane_dir, timeout=12)
                _need(not res.get("timed_out") and res.get("rc") == 0,
                      f"skills human {profile} rc={res.get('rc')}: "
                      f"{_compact(res.get('stderr'))}")
                return res.get("stdout") or ""

            tier1 = {r["name"]: r for r in list_rows("local-4b-8k")}
            tier2 = {r["name"]: r for r in list_rows("mid-35b-32k")}
            tier3 = {r["name"]: r for r in list_rows("frontier-128k")}
            # Tier 1 (4B/8K): compact variants + gated Tier 2/3 at 0 tokens.
            t1_compact = [r for r in tier1.values()
                          if r.get("state") == "compact"]
            t1_gated = [r for r in tier1.values()
                        if r.get("state") == "gated"]
            _need(bool(t1_compact) and bool(t1_gated),
                  f"Tier1 missing compact/gated: compact={len(t1_compact)} "
                  f"gated={len(t1_gated)}")
            for row in t1_compact:
                _need(row.get("variant") == "compact"
                      and int(row.get("tokens") or 0) > 0
                      and row.get("active") is True,
                      f"Tier1 compact row wrong: {_compact(row)}")
            for row in t1_gated:
                _need(int(row.get("tokens") or 0) == 0
                      and row.get("active") is False
                      and row.get("variant") is None
                      and str(row.get("reason") or "").strip(),
                      f"Tier1 gated row wrong (must be 0 tokens+reason): "
                      f"{_compact(row)}")
            _need(tier1.get("refactor-safely", {}).get("state") == "gated"
                  and tier1.get("async-concurrency-safety", {}).get("state")
                  == "gated",
                  "Tier1 did not gate known Tier2/Tier3 skills")
            # Tier 2 (35B/32K): Tier2 active, Tier3 gated at 0 tokens, no compact.
            t2_active = [r for r in tier2.values()
                         if r.get("state") == "active"]
            t2_gated = [r for r in tier2.values()
                        if r.get("state") == "gated"]
            _need(bool(t2_active) and bool(t2_gated),
                  f"Tier2 missing active/gated: active={len(t2_active)} "
                  f"gated={len(t2_gated)}")
            _need(all(r.get("state") != "compact" for r in tier2.values()),
                  "Tier2 unexpectedly applied Tier-1 compact variants")
            _need(tier2.get("refactor-safely", {}).get("state") == "active"
                  and tier2.get("async-concurrency-safety", {}).get("state")
                  == "gated",
                  "Tier2 active/gated tier boundary wrong")
            _need(all(int(r.get("tokens") or 0) == 0
                      and r.get("active") is False
                      and str(r.get("reason") or "").strip()
                      for r in t2_gated),
                  "Tier2 gated skill not 0 tokens/reasoned")
            # Tier 3 (frontier/128K): every skill active full, none gated.
            _need(all(r.get("state") == "active"
                      and r.get("variant") == "full"
                      and int(r.get("tokens") or 0) > 0
                      for r in tier3.values()),
                  "Tier3 frontier profile did not activate every full skill")
            # Transparent human labels Active / Compact variant / Gated (reason).
            h1 = list_human("local-4b-8k")
            h2 = list_human("mid-35b-32k")
            h3 = list_human("frontier-128k")
            _need("Compact variant" in h1 and "Gated (" in h1,
                  "Tier1 human listing lacks Compact variant/Gated reason")
            _need("Active" in h2 and "Gated (" in h2,
                  "Tier2 human listing lacks Active/Gated reason")
            _need("Active" in h3 and "Gated (" not in h3
                  and "Compact variant" not in h3,
                  "Tier3 human listing not all Active")
            # Explicit per-profile override isolation without mutating siblings.
            target = "async-concurrency-safety"
            ov = self._run_pdc(
                ["skills", "override", target, str(proj), "--enable",
                 "--profile", "local-4b-8k", "--config", str(cfg_path)],
                env=env, cwd=self.lane_dir, timeout=12)
            _need(ov.get("rc") == 0,
                  f"skills override enable rc={ov.get('rc')}: "
                  f"{_compact(ov.get('stderr'))}")
            after_text = cfg_path.read_text(encoding="utf-8")
            after_data = tomllib.loads(after_text)
            _need(after_data["profiles"]["local-4b-8k"].get(
                "skill_overrides") == [target],
                "override not persisted on target profile")
            _need("skill_overrides" not in after_data["profiles"]["mid-35b-32k"]
                  and "skill_overrides" not in
                  after_data["profiles"]["frontier-128k"],
                  "override mutated sibling profile")
            _need(after_data["profiles"]["mid-35b-32k"]
                  == before_data["profiles"]["mid-35b-32k"]
                  and after_data["profiles"]["frontier-128k"]
                  == before_data["profiles"]["frontier-128k"],
                  "sibling profile contents changed after override")
            t1_ov = {r["name"]: r for r in list_rows("local-4b-8k")}[target]
            _need(t1_ov.get("state") == "active"
                  and t1_ov.get("overridden") is True
                  and int(t1_ov.get("tokens") or 0) > 0
                  and t1_ov.get("profile_overridden") is True
                  and t1_ov.get("session_overridden") is False,
                  f"override row not active/profile-isolated: {_compact(t1_ov)}")
            t2_ov = {r["name"]: r for r in list_rows("mid-35b-32k")}[target]
            _need(t2_ov.get("state") == "gated"
                  and t2_ov.get("overridden") is False
                  and int(t2_ov.get("tokens") or 0) == 0,
                  f"override leaked to sibling profile: {_compact(t2_ov)}")
            cl = self._run_pdc(
                ["skills", "override", target, str(proj), "--clear",
                 "--profile", "local-4b-8k", "--config", str(cfg_path)],
                env=env, cwd=self.lane_dir, timeout=12)
            _need(cl.get("rc") == 0,
                  f"skills override clear rc={cl.get('rc')}: "
                  f"{_compact(cl.get('stderr'))}")
            cleared = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            _need("skill_overrides" not in cleared["profiles"]["local-4b-8k"],
                  "override clear left skill_overrides key behind")
            t1_clear = {r["name"]: r for r in list_rows("local-4b-8k")}[target]
            _need(t1_clear.get("state") == "gated"
                  and int(t1_clear.get("tokens") or 0) == 0,
                  "override clear did not restore gated 0-token state")
            return ("tier1 compact+gated0-tokens; tier2 active/gated; tier3 "
                    "all active; labels transparent; override isolated+cleared")

        self._case("R9-01-daemon", "R9 daemon lifecycle + discovery auth", r9_daemon)
        self._case("R9-02-rpc", "R9 rpc describe protocol schema", r9_rpc)
        self._case("R9-03-acp", "R9 acp initialize handshake", r9_acp)
        self._case("R9-04-sdk", "R9 installed Python SDK protocol guards", r9_sdk)
        self._case("R9-05-remote", "R9 remote connect dry-run + bind guard", r9_remote)
        self._case("R11-01-mcp", "R11 MCP offline recipes/servers", r11_mcp)
        self._case("R11-02-lsp", "R11 LSP graceful unavailable diagnostic", r11_lsp)
        self._case("R11-03-rename", "R11 AST rename dry-run+apply", r11_rename)
        self._case("R11-04-codemod", "R11 codemod list+preview no write", r11_codemod)
        self._case("R11-05-worktree", "R11 worktree dirty guard/create/remove", r11_worktree)
        self._case("R11-06-pr-dryrun", "R11 PR dry-run JSON no publication", r11_pr)
        def r3_010_mobile_pair() -> str:
            """R3-010 mobile pair: address-only QR, default view-only 403, desktop-view bypass refusal, zero model calls, instant revocation."""
            probe_code = r"""
import json, os, re, sys, threading, time, urllib.error, urllib.request
from pathlib import Path

base = Path(sys.argv[1])
base.mkdir(parents=True, exist_ok=True)
import pedacito
import pedacito.config as config_mod
config_mod.USER_CONFIG = base / "cfg" / "config.toml"
from pedacito import qr_svg, remote_server as rs
from pedacito.local_server import LocalHTTPServer
from pedacito.gui import core as gui_core

manager = rs.RemoteManager(token_ttl_s=3600, read_only=True)
rs.install_routes(manager)
handler = rs.RemoteHandler.make(manager)
srv = LocalHTTPServer(("127.0.0.1", 0), handler)
port = srv.server_address[1]
manager.configure_network(host="127.0.0.1", port=port, scheme="http")
thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
thread.start()
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def req(method, path, body=None, headers=None):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method)
    try:
        with opener.open(r, timeout=5) as resp:
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace")

def js(payload):
    try:
        return json.loads(payload)
    except Exception:
        return {}

def _svg_modules(svg_text, border=4):
    segs = re.findall(r"M(\d+) (\d+)h(\d+)v(\d+)h-(\d+)z", svg_text)
    pts = set()
    for rx, ry, sh, sv, bh in segs:
        if sh == sv == bh:
            scale = int(sh)
            pts.add((int(rx)//scale - border, int(ry)//scale - border))
    return pts

try:
    st, body = req("POST", "/api/remote/pair-code", {})
    pc = js(body)
    code = str(pc.get("code") or "")
    urls = [pc.get("primary_url"), pc.get("manual_url")] + [e.get("url") for e in (pc.get("addresses") or [])]
    url_clean = all(isinstance(u, str) and u.startswith(("http://", "https://"))
                    and "?" not in u and "pair=" not in u.lower()
                    and "code=" not in u.lower() and "token" not in u.lower()
                    and "csrf" not in u.lower() and "secret" not in u.lower()
                    and (not code or code not in u) for u in urls)
    svg = pc.get("qr_svg") or ""
    svg_clean = (svg.startswith("<svg") and "<script" not in svg.lower()
                 and "pair=" not in svg.lower() and (not code or code not in svg))
    painted = _svg_modules(svg)
    expected = {(x, y) for y, row in enumerate(qr_svg.qr_matrix(pc.get("primary_url", ""))) for x, v in enumerate(row) if v}
    qr_exact = bool(painted) and painted == expected
    tls_en = rs.tls_guidance_text("en")
    tls_es = rs.tls_guidance_text("es")
    bypass = ("ignore the warning", "click through", "continue anyway", "proceed anyway", "accept the risk", "puedes ignorar")
    tls_ok = ("certificate" in tls_en.lower() and "mkcert" in tls_en and "tailscale" in tls_en.lower()
              and "certificado" in tls_es.lower() and not any(p in (tls_en + tls_es).lower() for p in bypass)
              and bool((pc.get("tls") or {}).get("guidance")))
    stp, bodyp = req("POST", "/api/remote/pair", {"code": code, "device_name": "phone"})
    paired = js(bodyp)
    token = paired.get("token", "")
    csrf = paired.get("csrf", "")
    view_only = (stp == 200 and paired.get("preset") == "view_only"
                 and paired.get("read_only") is True and paired.get("capabilities") == []
                 and bool(paired.get("device_id")))
    auth = {"Authorization": "Bearer " + token, "X-Pedacito-CSRF": csrf}
    stt, bodyt = req("GET", "/api/remote/status", headers=auth)
    status_view = js(bodyt)
    status_ok = (stt == 200 and status_view.get("read_only") is True
                 and status_view.get("preset") == "view_only"
                 and status_view.get("locked") is False)
    muts = [("POST", "/api/settings/theme", {"theme": "slate"}),
            ("POST", "/api/runner/exec", {"command": ["echo", "hi"]}),
            ("POST", "/api/git/commit", {"message": "nope"}),
            ("POST", "/api/project", {"path": "/tmp/x"}),
            ("POST", "/api/run", {"mode": "task", "text": "x"}),
            ("POST", "/api/stop", {}),
            ("PUT", "/api/settings", {}),
            ("PATCH", "/api/settings", {}),
            ("DELETE", "/api/settings", {})]
    mut_ok = True
    for method, path, b in muts:
        s, out = req(method, path, b, headers=auth)
        if s != 403 or "read-only" not in out.lower():
            mut_ok = False
    ps, pout = req("POST", "/api/remote/permission", {"id": "x", "decision": "allow_once"}, headers=auth)
    perm_ok = ps == 403 and "permission responses are disabled" in pout.lower()
    mobile_js = (Path(pedacito.__file__).resolve().parent / "gui" / "static" / "views" / "mobile.js").read_text(encoding="utf-8")
    idx = mobile_js.find("export function setViewModePref")
    seg = mobile_js[idx:idx + 400].lower()
    desktop_bypass_ok = (idx >= 0 and "fetch(" not in seg and "/api/" not in seg
                         and "token" not in seg and "csrf" not in seg)
    # static mobile shell must not POST model/runner endpoints
    paths = re.findall(r"PDC\.api\(\s*'([^']+)'", mobile_js)
    static_ok = not any(p.startswith(("/api/chat", "/api/ask", "/api/runner", "/api/run",
                                      "/api/model", "/api/completions", "/api/generate"))
                        for p in paths)
    # no model calls on open/refresh/reconnect: poison LLM client
    from pedacito.llm.client import LLMClient
    calls = []
    orig_chat = getattr(LLMClient, "chat", None)
    def poison(*a, **k):
        calls.append(1)
        raise AssertionError("model call during mobile open/refresh/reconnect")
    try:
        LLMClient.chat = poison
        for _ in range(3):
            s1, _ = req("GET", "/")
            s2, _ = req("GET", "/api/state")
            s3, _ = req("GET", "/api/inbox", headers=auth)
            s4, _ = req("GET", "/api/remote/status", headers=auth)
            if any(s >= 500 for s in (s1, s2, s3, s4)):
                raise AssertionError(f"mobile read returned server error: {s1},{s2},{s3},{s4}")
    finally:
        LLMClient.chat = orig_chat
    no_model_calls = not calls
    # revoke immediate reconnect failure
    rv, rvb = req("POST", "/api/remote/revoke-device", {"device_id": paired.get("device_id")})
    rvd = js(rvb)
    rs1, _ = req("GET", "/api/remote/status", headers=auth)
    rs2, _ = req("POST", "/api/stop", {}, headers=auth)
    revoke_ok = (rv == 200 and rvd.get("revoked") is True and rs1 in (401, 403) and rs2 in (401, 403))
    print("RESULT=" + json.dumps({
        "url_clean": url_clean, "svg_clean": svg_clean, "qr_exact": qr_exact,
        "tls_ok": tls_ok, "view_only": view_only, "status_ok": status_ok,
        "mut_ok": mut_ok, "perm_ok": perm_ok, "desktop_bypass_ok": desktop_bypass_ok,
        "static_ok": static_ok, "no_model_calls": no_model_calls,
        "revoke_ok": revoke_ok,
    }))
finally:
    srv.shutdown(); srv.server_close(); thread.join(5)
"""
            base = self.lane_dir / "r3-010-mobile-pair"
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
            data = self._probe(probe_code, base, timeout=45)
            for key in ['url_clean', 'svg_clean', 'qr_exact', 'tls_ok', 'view_only', 'status_ok', 'mut_ok', 'perm_ok', 'desktop_bypass_ok', 'static_ok', 'no_model_calls', 'revoke_ok']:
                _need(data.get(key) is True,
                      f"R3-010 mobile-pair check {key} failed: {_compact(data)}")
            return "R3-010 mobile-pair check: all checks passed"

        def r9_010_mobile_presets() -> str:
            """R9-010 mobile presets: grant presets/hard-forbidden, loopback admin, bounded grants, pre-confirmation, stale/replay rejection, host lock, instant revocation."""
            probe_code = r"""
import json, sys, threading, time, urllib.error, urllib.request
from pathlib import Path

base = Path(sys.argv[1])
base.mkdir(parents=True, exist_ok=True)
import pedacito.config as config_mod
config_mod.USER_CONFIG = base / "cfg" / "config.toml"
from pedacito import remote_server as rs
from pedacito.gui import core as gui_core
from pedacito.local_server import LocalHTTPServer

class FakeHandler:
    def __init__(self, path, ip="127.0.0.1", headers=None):
        self.path = path
        self.client_address = (ip, 5555)
        self.headers = headers or {}

presets = rs.GRANT_PRESETS
presets_ok = (set(presets) == {"view_only", "pause_approve", "followup_approve"}
              and presets["view_only"]["label"] == "View Only"
              and presets["view_only"]["capabilities"] == []
              and presets["pause_approve"]["label"] == "Pause & Approve Diffs"
              and set(presets["pause_approve"]["capabilities"]) == {
                  "pause", "stop", "approve_diff", "reject_diff",
                  "approve_permission", "reject_permission"}
              and presets["followup_approve"]["label"] == "Follow-up + Approve"
              and set(presets["followup_approve"]["capabilities"]) ==
                  set(presets["pause_approve"]["capabilities"]) | {"followup_prompt"}
              and rs.normalize_grant_preset("view-only") == "view_only"
              and rs.normalize_grant_preset("Pause & Approve Diffs") == "pause_approve"
              and rs.normalize_grant_preset("follow-up + approve") == "followup_approve"
              and rs.normalize_grant_preset("nonsense") is None)
forbidden = rs.GRANT_HARD_FORBIDDEN
forbidden_ok = all(c in forbidden for c in (
    "blanket_approve", "credentials", "policy_edit", "budget_raise",
    "unrestricted_shell", "shell", "write_file", "git_commit", "git_push",
    "settings_write")) and all(not (set(s["capabilities"]) & forbidden)
                               for s in presets.values())

manager = rs.RemoteManager(token_ttl_s=3600)
rs.install_routes(manager)
handler = rs.RemoteHandler.make(manager)
srv = LocalHTTPServer(("127.0.0.1", 0), handler)
port = srv.server_address[1]
manager.configure_network(host="127.0.0.1", port=port, scheme="http")
thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
thread.start()
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def req(method, path, body=None, headers=None):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method)
    try:
        with opener.open(r, timeout=5) as resp:
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace")

def js(text):
    try:
        return json.loads(text)
    except Exception:
        return {}

def pair(name="phone"):
    code = manager.pairing.issue_code()
    s, b = req("POST", "/api/remote/pair", {"code": code, "device_name": name})
    return s, js(b)

def wait_pending(timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        p = getattr(gui_core.STATE, "pending_permission", None)
        if p and p.get("id"):
            return p
        time.sleep(0.02)
    return None

try:
    s, issued = pair("phone")
    dev_id = issued.get("device_id", "")
    token = issued.get("token", "")
    grant_ok = (s == 200 and issued.get("preset") == "view_only"
                and issued.get("read_only") is True
                and issued.get("capabilities") == [])
    auth = {"Authorization": "Bearer " + token, "X-Pedacito-CSRF": issued.get("csrf", "")}
    # grant-device is loopback-local admin only
    remote = FakeHandler("/api/remote/grant-device", ip="192.168.1.50", headers=auth)
    st_r, body_r = manager.guard(remote, "POST")
    local = FakeHandler("/api/remote/grant-device")
    local_guard = manager.guard(local, "POST") is None
    guard_ok = st_r == 403 and "local machine" in json.dumps(body_r).lower() and local_guard
    # hard forbidden capability zero override
    sh, bh = req("POST", "/api/remote/grant-device", {
        "device_id": dev_id, "preset": "followup_approve",
        "capabilities": ["credentials"]})
    bhd = js(bh)
    dev_after = manager.token_store.get_device(dev_id)
    hard_forbid_ok = (sh == 403 and bhd.get("forbidden") is True
                      and dev_after.get("preset") == "view_only")
    # fine-grained bounded time-limited grant
    t0 = time.time()
    sg, bg = req("POST", "/api/remote/grant-device", {
        "device_id": dev_id, "preset": "pause_approve",
        "capabilities": ["approve_permission", "reject_diff"],
        "ttl_s": 600, "project_id": "/tmp/lane-proj", "session_id": "sess-9"})
    bgd = js(bg)
    grant_fields_ok = (sg == 200 and bgd.get("ok") is True
                       and set(bgd.get("capabilities") or []) == {"approve_permission", "reject_diff"}
                       and bgd.get("preset") == "pause_approve"
                       and bgd.get("project_id") == "/tmp/lane-proj"
                       and bgd.get("session_id") == "sess-9"
                       and t0 + 590 <= int(bgd.get("grant_expires_at") or 0) <= t0 + 610)
    # zero TTL grant expires immediately / fails closed
    sz, bz = req("POST", "/api/remote/grant-device", {
        "device_id": dev_id, "preset": "pause_approve", "ttl_s": 0})
    dev_z = manager.token_store.get_device(dev_id)
    ttl_zero_ok = sz == 200 and manager.token_store.grant_is_valid(dev_z, time.time() + 5) is False
    # restore pause_approve for binding tests
    req("POST", "/api/remote/grant-device", {"device_id": dev_id, "preset": "pause_approve"})
    dev = manager.token_store.get_device(dev_id)
    grant_id = str(dev.get("grant_id") or "")
    info = {"category": "mode_escalation", "action_summary": "write: `src/a.py`",
            "detail": "src/a.py", "key": "allow_write:write:src/a.py",
            "setting_key": "allow_write", "project_root": str(base),
            "target_path": "src/a.py", "target_session": "sess-9",
            "diff_preview": "--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-old line\n+new line\n",
            "risk_level": "medium", "reason": "allow_write is off",
            "max_new_spend": 0.25}
    result = {}
    def waiter():
        ok, detail = gui_core.STATE.request_permission(dict(info))
        result.update(ok=ok, detail=detail)
    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    pending = wait_pending()
    if not pending:
        raise AssertionError("permission waiter did not park")
    pid = pending["id"]
    try:
        st, body = req("GET", "/api/remote/status", headers=auth)
        statusd = js(body)
        conf = statusd.get("confirmation") or {}
        conf_ok = (st == 200 and conf.get("request_id") == pid
                   and conf.get("request") == "write: `src/a.py`"
                   and conf.get("target_file") == "src/a.py"
                   and conf.get("target_session") == "sess-9"
                   and "@@ -1 +1 @@" in str(conf.get("diff_hunk"))
                   and isinstance(conf.get("max_new_spend"), (int, float))
                   and conf.get("max_new_spend") >= 0
                   and conf.get("revision") == manager.current_revision()
                   and conf.get("device_grant_id") == grant_id
                   and str(conf.get("nonce") or "").startswith("nonce-"))
        rev = int(conf.get("revision") or manager.current_revision())
        nonce = str(conf.get("nonce") or "")
        # forbidden decision refused without resolving waiter
        sp, bp = manager.handle_permission({
            "id": pid, "decision": "allow_always", "revision": rev,
            "request_id": pid, "device_grant_id": grant_id, "nonce": nonce})
        forbidden_dec_ok = sp == 403 and bp.get("forbidden") is True
        # stale revision 409
        sn = manager.issue_nonce(pid, revision=rev - 1)
        ss, bs = manager.handle_permission({
            "id": pid, "decision": "allow_once", "revision": rev - 1,
            "request_id": pid, "device_grant_id": grant_id, "nonce": sn})
        stale_ok = ss == 409 and (bs.get("stale") is True or bs.get("stale_revision") is True)
        # wrong grant id 403
        sw, bw = manager.handle_permission({
            "id": pid, "decision": "allow_once", "revision": rev,
            "request_id": pid, "device_grant_id": "grant-bogus", "nonce": nonce})
        wrong_grant_ok = sw == 403
        still_waiting = t.is_alive() and result == {}
        # valid allow_once decides waiter
        sv, bv = manager.handle_permission({
            "id": pid, "decision": "allow_once", "revision": rev,
            "request_id": pid, "device_grant_id": grant_id, "nonce": nonce})
        t.join(4)
        valid_ok = (sv == 200 and bv.get("decided") == "allow_once"
                    and not t.is_alive() and result.get("ok") is True
                    and manager.current_revision() > rev)
        # consumed request id 409
        rev2 = manager.current_revision()
        fresh_nonce = manager.issue_nonce(pid, revision=rev2)
        sc, bc = manager.handle_permission({
            "id": pid, "decision": "deny", "revision": rev2,
            "request_id": pid, "device_grant_id": grant_id, "nonce": fresh_nonce})
        consumed_ok = sc == 409 and bc.get("already_consumed") is True
        # replayed nonce 403
        sr, br = manager.handle_permission({
            "id": "req-brand-new", "decision": "deny", "revision": rev2,
            "request_id": "req-brand-new", "device_grant_id": grant_id,
            "nonce": nonce})
        replay_ok = sr == 403 and br.get("replay") is True
    finally:
        if t.is_alive():
            gui_core.STATE.decide_permission(pid, "deny")
        t.join(4)
    # host lock disables mutations + status reports locked then unlock false
    manager.set_host_locked(True)
    lock_rev = manager.current_revision()
    lock_nonce = manager.issue_nonce("lock-1", revision=lock_rev)
    sl, bl = req("POST", "/api/run", {
        "mode": "task", "text": "x", "revision": lock_rev,
        "request_id": "lock-1", "device_grant_id": grant_id, "nonce": lock_nonce},
        headers=auth)
    bld = js(bl)
    stl, btl = req("GET", "/api/remote/status", headers=auth)
    stld = js(btl)
    lock_ok = (sl == 403 and bld.get("locked") is True and bld.get("host_locked") is True
               and stl == 200 and stld.get("locked") is True and stld.get("host_locked") is True)
    manager.set_host_locked(False)
    stu, btu = req("GET", "/api/remote/status", headers=auth)
    unlock_ok = js(btu).get("locked") is False
    # mobile.js no offline approval queue/sensitive persistent caching
    mob = (Path(rs.__file__).resolve().parent / "gui" / "static" / "views" / "mobile.js").read_text(encoding="utf-8")
    low = mob.lower()
    storage_ok = ("indexeddb" not in low and "sessionstorage" not in low
                  and "approvalqueue" not in low.replace("_", "").replace("-", "")
                  and "mobileMutationsBlocked" in mob
                  and "mobileSafety.offline" in mob
                  and "host_locked" in mob)
    # revocation immediate reconnect failure on a second device
    s2, issued2 = pair("tablet")
    dev2 = issued2.get("device_id", "")
    req("POST", "/api/remote/grant-device", {"device_id": dev2, "preset": "pause_approve"})
    auth2 = {"Authorization": "Bearer " + issued2.get("token", ""),
             "X-Pedacito-CSRF": issued2.get("csrf", "")}
    sr0, _ = req("GET", "/api/remote/status", headers=auth2)
    rv, rvb = req("POST", "/api/remote/revoke-device", {"device_id": dev2})
    old_grant = str((manager.token_store.get_device(dev2) or {}).get("grant_id") or "")
    # revoked device no longer returned active; use captured grant id from pre-revoke not needed:
    sr1, _ = req("GET", "/api/remote/status", headers=auth2)
    sr2, _ = req("POST", "/api/stop", {}, headers=auth2)
    revoke_ok = (sr0 == 200 and rv == 200 and js(rvb).get("revoked") is True
                 and sr1 in (401, 403) and sr2 in (401, 403))
    print("RESULT=" + json.dumps({
        "presets_ok": presets_ok, "forbidden_ok": forbidden_ok,
        "grant_ok": grant_ok, "guard_ok": guard_ok,
        "hard_forbid_ok": hard_forbid_ok, "grant_fields_ok": grant_fields_ok,
        "ttl_zero_ok": ttl_zero_ok, "conf_ok": conf_ok,
        "forbidden_dec_ok": forbidden_dec_ok, "stale_ok": stale_ok,
        "wrong_grant_ok": wrong_grant_ok, "still_waiting": still_waiting,
        "valid_ok": valid_ok, "consumed_ok": consumed_ok,
        "replay_ok": replay_ok, "lock_ok": lock_ok, "unlock_ok": unlock_ok,
        "storage_ok": storage_ok, "revoke_ok": revoke_ok,
    }))
finally:
    try:
        manager.set_host_locked(False)
    except Exception:
        pass
    srv.shutdown(); srv.server_close(); thread.join(5)
"""
            base = self.lane_dir / "r9-010-mobile-presets"
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
            data = self._probe(probe_code, base, timeout=60)
            for key in ['presets_ok', 'forbidden_ok', 'grant_ok', 'guard_ok', 'hard_forbid_ok', 'grant_fields_ok', 'ttl_zero_ok', 'conf_ok', 'forbidden_dec_ok', 'stale_ok', 'wrong_grant_ok', 'still_waiting', 'valid_ok', 'consumed_ok', 'replay_ok', 'lock_ok', 'unlock_ok', 'storage_ok', 'revoke_ok']:
                _need(data.get(key) is True,
                      f"R9-010 mobile-presets check {key} failed: {_compact(data)}")
            return "R9-010 mobile-presets check: all checks passed"

        def r11_010_ext_lora() -> str:
            """R11-010 extensions + LoRA: starter lifecycle zero residual, crash/malformed isolation, incompatible rejection, adapter fingerprint invalidation, sanitized trajectory export, zero training deps."""
            probe_code = r"""
import importlib.metadata as md, json, os, re, stat, sys, threading, time
from pathlib import Path
from types import SimpleNamespace

base = Path(sys.argv[1])
base.mkdir(parents=True, exist_ok=True)
from pedacito import extensions, pkg_manifest, modelcard, trajectories
from pedacito import policy as policy_mod, surrogate_proxy
from pedacito.config import Config

def policy_boundary():
    return (id(policy_mod.PolicyEngine), tuple(policy_mod._KNOWN_CAPABILITIES),
            tuple(policy_mod._MUTATING_CAPABILITIES), tuple(policy_mod._READ_ONLY_ROLES),
            tuple(policy_mod._WORKSPACE_MUTATING), tuple(policy_mod.PERMISSION_MODES),
            tuple(policy_mod.APPROVAL_POLICIES), tuple(policy_mod.SANDBOX_MODES))

def surrogate_boundary():
    return (dict(surrogate_proxy._CREDENTIALS),
            dict(surrogate_proxy._HOST_CREDENTIALS),
            set(surrogate_proxy._GLOBAL_APPROVED_HOSTS))

def live_threads(prefix):
    return [t.name for t in threading.enumerate() if t.name.startswith(prefix) and t.is_alive()]

def write_manifest(folder, *, name, version="1.0.0", runtime="python",
                   permissions=("read_workspace",), api_version=1,
                   min_pedacito_version="0.4.0", entry_points=None):
    folder.mkdir(parents=True, exist_ok=True)
    lines = [
        "schema_version = 1",
        f'name = {json.dumps(name)}',
        f'version = {json.dumps(version)}',
        'kind = "extension"',
        'description = "lane fixture extension"',
        f'runtime = {json.dumps(runtime)}',
        f'api_version = {api_version}',
        f'source = {json.dumps("local:" + name)}',
        "capabilities = [" + ", ".join(json.dumps(c) for c in permissions) + "]",
        "permissions = [" + ", ".join(json.dumps(c) for c in permissions) + "]",
        "service_dependencies = []",
        f'min_pedacito_version = {json.dumps(min_pedacito_version)}',
    ]
    if entry_points:
        lines += ["", "[entry_points]"]
        for k, v in entry_points.items():
            lines.append(f'{k} = {json.dumps(v)}')
    (folder / pkg_manifest.MANIFEST_FILENAME).write_text("\n".join(lines) + "\n", encoding="utf-8")

def make_ext(folder, *, name="lane-ext", version="1.0.0", body, api_version=1, min_version="0.4.0"):
    write_manifest(folder, name=name, version=version, api_version=api_version,
                   min_pedacito_version=min_version, entry_points={"main": "main.py"})
    (folder / "main.py").write_text("from __future__ import annotations\n" + body, encoding="utf-8")
    return folder

BODY_V1 = '''
def register(ctx):
    def base(x=""):
        return "base:" + str(x)
    def derived(x=""):
        return "derived:" + base(x)
    ctx.register_tool("base", base, capabilities=("read_workspace",))
    ctx.register_tool("derived", derived, dependencies=("base",),
                      capabilities=("read_workspace",))
    ctx.register_hook("hook_a", lambda **kw: None, event="post_task",
                      dependencies=("derived",))
    ctx.register_listener("listen_a", lambda **kw: None, event="status")
    ctx.register_timer("heartbeat", lambda: None, interval=0.05)
    ctx.register_cleanup("cleanup_a", lambda: None, dependencies=("heartbeat",))
    ctx.register_panel("panel_a", lambda: {"ok": True})
'''
BODY_V2 = '''
def register(ctx):
    ctx.register_tool("base", lambda x="": "v2:" + str(x))
    ctx.register_timer("heartbeat2", lambda: None, interval=0.05)
'''

starters_ok = True
starter_details = {}
try:
    for name in ("hello-command", "word-count-tool", "status-panel"):
        folder = extensions.starter_extension_path(name)
        harness = extensions.test_extension(folder)
        checks = {c.get("name"): c.get("ok") for c in harness.get("checks", [])}
        if not (harness.get("ok") is True and harness.get("errors") == []
                and all(checks.get(k) is True for k in (
                    "manifest", "compatibility", "register", "zero_residual",
                    "unwound_state", "boundary_immutable"))):
            starters_ok = False
        mgr = extensions.ExtensionManager(base / f"starter-{name}")
        inst = mgr.install(name)
        en = mgr.enable(name)
        if inst.get("source") != f"bundled:{name}" or en.get("status") != "mounted":
            starters_ok = False
        if name != "hello-command":
            if int(en.get("active_registrations") or 0) <= 0:
                starters_ok = False
        if name == "word-count-tool":
            ctx = mgr._contexts.get(name)
            if not ctx or ctx.tools["word_count"]("hello world\nagain") != {"words": 3, "characters": 17, "lines": 2}:
                starters_ok = False
        if name == "status-panel":
            ctx = mgr._contexts.get(name)
            if not ctx or ctx.panels["status-panel"].snapshot().get("ok") is not True:
                starters_ok = False
        dis = mgr.disable(name)
        if dis.get("status") != "disabled" or int(dis.get("active_registrations") or 0) != 0:
            starters_ok = False
        if live_threads("pdc-ext-timer-" + name):
            starters_ok = False
        if mgr.remove(name) is not True or mgr.list_installed() != []:
            starters_ok = False
        if not mgr.verify_lock().get("ok"):
            starters_ok = False
        starter_details[name] = bool(starters_ok)
    starters_ok = starters_ok and all(starter_details.values())
finally:
    extensions.reset_active_extensions()

# custom full lifecycle upgrade/rollback/uninstall with 0 residual + order
lifecycle_ok = False
boundary_ok = False
try:
    before_policy, before_surr = policy_boundary(), surrogate_boundary()
    store = base / "lifecycle-store"
    mgr = extensions.ExtensionManager(store)
    v1 = make_ext(base / "src-v1", version="1.0.0", body=BODY_V1)
    inst = mgr.install(v1)
    en = mgr.enable("lane-ext")
    ctx = mgr._contexts.get("lane-ext")
    mounted_ok = (inst.get("version") == "1.0.0" and en.get("status") == "mounted"
                  and ctx is not None and ctx.active_count == 7
                  and ctx.state == "mounted" and len(ctx.timers) == 1
                  and len(ctx.hooks) == 1 and len(ctx.listeners) == 1
                  and ctx.tools["derived"]("x") == "derived:base:x"
                  and bool(live_threads("pdc-ext-timer-lane-ext")))
    v2 = make_ext(base / "src-v2", version="2.0.0", body=BODY_V2)
    up = mgr.upgrade(v2)
    upgraded_ok = (up.get("version") == "2.0.0" and up.get("status") == "mounted"
                   and mgr._contexts["lane-ext"].tools["base"]("a") == "v2:a"
                   and len(mgr._contexts["lane-ext"].timers) == 1
                   and (store / ".versions" / "lane-ext" / "1.0.0").is_dir()
                   and mgr.verify_lock().get("ok") is True)
    dis = mgr.disable("lane-ext")
    disable_ok = (dis.get("status") == "disabled"
                  and int(dis.get("active_registrations") or 0) == 0
                  and "lane-ext" not in mgr._contexts
                  and not live_threads("pdc-ext-timer-lane-ext"))
    en2 = mgr.enable("lane-ext")
    rb = mgr.rollback("lane-ext")
    ctx = mgr._contexts.get("lane-ext")
    rolled_ok = (en2.get("status") == "mounted" and rb.get("version") == "1.0.0"
                 and rb.get("status") == "mounted" and ctx is not None
                 and ctx.tools["derived"]("z") == "derived:base:z"
                 and ctx.active_count == 7 and len(ctx.timers) == 1)
    unwound = mgr.unload("lane-ext")
    unload_ok = (bool(unwound) and mgr._contexts.get("lane-ext") is None
                 and all(int(r.get("active_registrations") or 0) == 0 for r in mgr.list_installed())
                 and not live_threads("pdc-ext-timer-lane-ext"))
    mgr.disable("lane-ext")
    rem = mgr.remove("lane-ext")
    remove_ok = (rem is True and mgr.list_installed() == []
                 and not (store / "lane-ext").exists()
                 and not (store / ".versions" / "lane-ext").exists())
    lifecycle_ok = all((mounted_ok, upgraded_ok, disable_ok, rolled_ok, unload_ok, remove_ok))
    boundary_ok = (policy_boundary() == before_policy and surrogate_boundary() == before_surr)
finally:
    extensions.reset_active_extensions()

# crash isolation + malformed extension non-blocking + incompatible versions
isolation_ok = False
incompat_ok = False
try:
    before_policy, before_surr = policy_boundary(), surrogate_boundary()
    store2 = base / "isolation-store"
    crash_src = make_ext(base / "crash-src", name="lane-crash", body='''
def register(ctx):
    ctx.register_tool("ghost", lambda: None)
    ctx.register_hook("hook", lambda: None, event="post_task")
    ctx.register_timer("tick", lambda: None, interval=0.05)
    raise RuntimeError("boom")
''')
    mgr2 = extensions.ExtensionManager(store2)
    mgr2.install(crash_src)
    crash_ctx = mgr2.load("lane-crash")
    row = next((r for r in mgr2.list_installed() if r.get("name") == "lane-crash"), {})
    crash_ok = (crash_ctx.state == "crashed" and crash_ctx.active_count == 0
                and crash_ctx.tools == {} and crash_ctx.hooks == {}
                and crash_ctx.timers == {} and "boom" in crash_ctx.error
                and row.get("status") == "crashed"
                and int(row.get("active_registrations") or 0) == 0
                and not live_threads("pdc-ext-timer-lane-crash")
                and policy_boundary() == before_policy
                and surrogate_boundary() == before_surr)
    # malformed manifest is inert and does not block discovery
    bad = store2 / "broken-ext"
    bad.mkdir(parents=True)
    (bad / pkg_manifest.MANIFEST_FILENAME).write_text("not = [valid toml", encoding="utf-8")
    good_src = make_ext(base / "inert-src", name="inert-ext", body=BODY_V2)
    marker = base / "executed.txt"
    (good_src / "main.py").write_text(
        "from pathlib import Path\n" + f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        + "def register(ctx):\n    pass\n", encoding="utf-8")
    mgr2.install(good_src)
    rows = mgr2.discover()
    names = {r.get("name") for r in rows}
    broken = next((r for r in rows if r.get("name") == "broken-ext"), {})
    malformed_ok = (broken.get("ok") is False and bool(broken.get("error"))
                    and "inert-ext" in names and not marker.exists())
    # incompatible api_version + min_pedacito_version rejected; old active kept
    active_before = mgr2.enable("inert-ext")
    ctx_before = mgr2._contexts.get("inert-ext")
    bad_api = make_ext(base / "bad-api", name="inert-ext", version="2.0.0",
                       body=BODY_V2, api_version=2)
    bad_min = make_ext(base / "bad-min", name="inert-ext", version="2.0.0",
                       body=BODY_V2, min_version="99.0.0")
    api_rejected = False
    min_rejected = False
    try:
        mgr2.upgrade(bad_api)
    except extensions.ExtensionCompatibilityError:
        api_rejected = True
    try:
        extensions.load_capability_manifest(bad_min)
    except extensions.ExtensionCompatibilityError:
        min_rejected = True
    install_rejected = False
    mgr3 = extensions.ExtensionManager(base / "reject-store")
    try:
        mgr3.install(bad_api)
    except extensions.ExtensionCompatibilityError:
        install_rejected = True
    incompat_ok = (api_rejected and min_rejected and install_rejected
                   and mgr3.list_installed() == []
                   and active_before.get("status") == "mounted"
                   and mgr2._contexts.get("inert-ext") is ctx_before
                   and next((r for r in mgr2.list_installed() if r.get("name") == "inert-ext"), {}).get("version") == "1.0.0")
    isolation_ok = all((crash_ok, malformed_ok))
finally:
    extensions.reset_active_extensions()

# LoRA adapter fingerprint / calibration invalidation on swap
lora_ok = False
try:
    from pedacito import lora
    gguf = base / "adapter.gguf"
    gguf.write_bytes(b"AAAA")
    def cfg_for(adapter="", url="http://127.0.0.1:11434/v1"):
        c = Config()
        c.base_url = url
        c.model = "m1"
        c.lora_adapter = adapter
        return c
    cfg_file = cfg_for(str(gguf))
    fp1 = modelcard.card_fingerprint(None, cfg_file)
    fp1v = fp1.get("lora_adapter", "")
    lora_payload = {"model": "m1"}
    cfg_llama = cfg_for("wire-adapter", "http://127.0.0.1:8080/v1")
    cfg_llama.provider = "llamacpp"
    lora.apply_lora_adapter_payload(cfg_llama, lora_payload)
    host_payload = {"model": "m1"}
    cfg_hosted = cfg_for("wire-adapter", "https://api.example.com/v1")
    lora.apply_lora_adapter_payload(cfg_hosted, host_payload)
    pass_through_ok = lora_payload.get("lora_adapter") == "wire-adapter" and "lora_adapter" not in host_payload
    gguf.write_bytes(b"BBBBBBBB")
    st = gguf.stat()
    os.utime(gguf, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    fp2 = modelcard.card_fingerprint(None, cfg_file)
    fp2v = fp2.get("lora_adapter", "")
    card = {"version": modelcard.CARD_VERSION,
            "key": "http://127.0.0.1:11434/v1|m1", "ts": time.time(),
            "model": "m1", "url": "http://127.0.0.1:11434/v1",
            "measured": {"overall": 0.88}, "choices": {}, "notes": [],
            "repeats": 1, "seconds": 1.0,
            "fingerprint": {"size_bytes": 100, "lora_adapter": "server:adapter-a"}}
    drift = modelcard.fingerprint_drift(card, cfg=cfg_for("adapter-b"))
    verify = modelcard.verify_card_identity(card, cfg=cfg_for("adapter-b"))
    same_ok = modelcard.fingerprint_drift(card, cfg=cfg_for("adapter-a")) == []
    old_card = modelcard._path
    try:
        card_home = base / "cards"
        card_home.mkdir()
        modelcard._path = lambda: card_home / "model_cards.json"
        save_card = dict(card)
        save_card["fingerprint"] = {"size_bytes": 100, "context_length": 4096}
        modelcard.save_card(save_card)
        loaded = modelcard.load(cfg_for("adapter-x"))
        load_ok = (loaded is not None and loaded.get("_needs_recalibrate") is True
                   and loaded.get("_requires_reprobe") is True
                   and "lora_adapter" in (loaded.get("_fingerprint_drift") or []))
    finally:
        modelcard._path = old_card
    lora_ok = (fp1v.startswith(f"file:{gguf}|mtime_ns=") and "|size=4|sha256=" in fp1v
               and fp1v != fp2v and "lora_adapter" in drift
               and verify.get("verified") is False and verify.get("status") == "drifted"
               and verify.get("requires_reprobe") is True and same_ok
               and load_ok and pass_through_ok)
except Exception as exc:
    lora_error = f"{type(exc).__name__}: {exc}"
    lora_ok = False
else:
    lora_error = ""

# trajectory export sanitized + zero training deps
SECRET = "sk-TESTSECRET0123456789abcd"
PRIVATE = "/home/alice/private/notes.txt"
root = base / "traj-proj"
tdir = root / ".pedacito" / "trajectories"
tdir.mkdir(parents=True)
def capture(secret=False, private=False):
    user = "Use the API for this task."
    if secret:
        user += f" The key is {SECRET}."
    if private:
        user += f" Read {PRIVATE} first."
    return {
        "metadata": {"task_hash": "a" * 64, "model_id": "test-model",
                     "provider": "local", "verify_passed": None,
                     "harness_version": "0.9.10-lane",
                     "started_at": "2026-01-01T00:00:00+00:00",
                     "elapsed_s": 1.5,
                     "tokens": {"calls": 1, "prompt_tokens": 10,
                                "completion_tokens": 5, "total_tokens": 15,
                                "reasoning_tokens": 0},
                     "edit_format": "quote"},
        "messages": [{"role": "user", "content": user},
                     {"role": "assistant", "content": "Done."}]}
(tdir / "20260101T000000Z_aaaa1111.json").write_text(json.dumps(capture(True, True)), encoding="utf-8")
(tdir / "20260102T000000Z_bbbb2222.json").write_text(json.dumps(capture()), encoding="utf-8")
(tdir / "broken.json").write_text("{not json", encoding="utf-8")
(tdir / "nomessages.json").write_text(json.dumps({"metadata": {}, "messages": []}), encoding="utf-8")
res = trajectories.export_jsonl(root)
text = Path(res.get("path", "")).read_text(encoding="utf-8") if res.get("path") and Path(res.get("path")).is_file() else ""
traj_ok = (res.get("ok") is True and res.get("schema") == "pedacito.trajectory/1"
           and res.get("count") == 2 and res.get("skipped") == 2
           and SECRET not in text and PRIVATE not in text
           and "/home/alice" not in text and "[REDACTED]" in text
           and all(json.loads(ln).get("schema") == "pedacito.trajectory/1"
                   for ln in text.splitlines() if ln.strip()))
forbidden = ("torch", "transformers", "datasets", "accelerate", "peft",
             "trl", "unsloth", "llamafactory", "mlx")
from pedacito import export as export_mod
src_bad = []
for mod in (trajectories, export_mod):
    src = Path(mod.__file__).read_text(encoding="utf-8")
    for name in forbidden:
        if re.search(rf"^\s*(?:import|from)\s+{name}\b", src, re.M):
            src_bad.append(name)
loaded_bad = [n for n in forbidden if n in sys.modules]
req_bad = []
try:
    for req in (md.requires("pedacito") or []):
        low = req.lower()
        if "; extra ==" in low or "; extra==" in low:
            continue
        name = re.split(r"[\s<>=!~;\[]", low, maxsplit=1)[0]
        if name in forbidden:
            req_bad.append(name)
except Exception:
    pass
training_ok = not src_bad and not loaded_bad and not req_bad

print("RESULT=" + json.dumps({
    "starters_ok": bool(starters_ok), "lifecycle_ok": bool(lifecycle_ok),
    "boundary_ok": bool(boundary_ok), "isolation_ok": bool(isolation_ok),
    "incompat_ok": bool(incompat_ok), "lora_ok": bool(lora_ok),
    "lora_error": lora_error, "traj_ok": bool(traj_ok),
    "training_ok": bool(training_ok),
}))
"""
            base = self.lane_dir / "r11-010-ext-lora"
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
            data = self._probe(probe_code, base, timeout=60)
            for key in ['starters_ok', 'lifecycle_ok', 'boundary_ok', 'isolation_ok', 'incompat_ok', 'lora_ok', 'traj_ok', 'training_ok']:
                _need(data.get(key) is True,
                      f"R11-010 ext-lora check {key} failed: {_compact(data)}")
            return "R11-010 ext-lora check: all checks passed"

        def r11_010_ide_mcp() -> str:
            """R11-010 IDE/MCP: editor/runtime matrix and opt-in, core offline, MCP SSE reconnect single result/stale approvals, OAuth discovery/refresh/redaction."""
            probe_code = r"""
import io, json, logging, os, re, shutil, socket, socketserver, stat, struct, sys, threading, time, urllib.error, urllib.request
from pathlib import Path
from types import SimpleNamespace

base = Path(sys.argv[1])
base.mkdir(parents=True, exist_ok=True)
from pedacito import ide_detect, mcp, mcp_oauth, security, secrets_store
from pedacito.config import Config

# --- ide_detect: editors/runtime matrix + opt-in + core offline ---
home = base / "home"
(home / ".local" / "bin").mkdir(parents=True)
(home / ".local" / "bin" / "zed").write_text("#!/bin/sh\n", encoding="utf-8")
optin = base / "optin.json"
cfg = Config()
before_cfg = dict(cfg.__dict__)
def detect(**over):
    kw = dict(cfg=cfg, env={"HOME": str(home)}, which={}, roots=[home],
              platform_name="linux", versions={}, opt_in_path=optin)
    kw.update(over)
    return ide_detect.detect_integrations(**kw)
p_ed = detect(which={"code": "/usr/bin/code"})
editors = {e["id"]: e for e in p_ed["editors"]}
editors_ok = (set(editors) == {"vscode", "zed"}
              and editors["vscode"]["installed"] is True
              and editors["zed"]["installed"] is True
              and p_ed["read_only"] is True
              and p_ed["downloads_triggered"] is False
              and p_ed["permissions_broadened"] is False
              and all(e["hint_en"].strip() and e["hint_es"].strip() for e in p_ed["editors"]))
p_present = detect(which={"node": "/usr/bin/node", "tsc": "/usr/bin/tsc"},
                   versions={"node": "18.17.0", "typescript": "5.6.0"})
p_missing = detect(which={})
p_old = detect(which={"node": "/usr/bin/node"}, versions={"node": "16.20.0"})
p_junk = detect(which={"node": "/usr/bin/node"}, versions={"node": "nightly"})
runtime_ok = (p_present["runtime"]["node"]["status"] == "present"
              and p_present["runtime"]["node"]["optional"] is True
              and p_present["runtime"]["typescript"]["status"] == "present"
              and p_missing["runtime"]["node"]["status"] == "missing"
              and "install Node.js" in p_missing["runtime"]["node"]["guidance_en"]
              and "no está instalado" in p_missing["runtime"]["node"]["guidance_es"]
              and "install TypeScript" in p_missing["runtime"]["typescript"]["guidance_en"]
              and p_old["runtime"]["node"]["status"] == "incompatible"
              and p_junk["runtime"]["node"]["status"] == "incompatible"
              and "incompatible" in p_old["runtime"]["node"]["guidance_en"])
opt_common = dict(cfg=cfg, state_path=optin, env={"HOME": str(home)},
                  which={}, roots=[home], platform_name="linux")
res_ed = ide_detect.enable_integration("editor", "vscode", **opt_common)
cfg_mcp = Config()
cfg_mcp.mcp_servers = {"srv": {"url": "http://127.0.0.1:9/sse", "trusted": False}}
res_mcp = ide_detect.enable_integration("mcp", "srv", cfg=cfg_mcp, state_path=optin,
                                        env={"HOME": str(home)}, which={}, roots=[home],
                                        platform_name="linux")
res_rt = ide_detect.enable_integration("runtime", "node", **opt_common)
bad_kind = ide_detect.enable_integration("browser", "chrome", state_path=optin)
bad_id = ide_detect.enable_integration("editor", "../../etc/passwd", state_path=optin)
optin_mode = stat.S_IMODE(optin.stat().st_mode) if optin.is_file() else -1
optin_ok = (res_ed.get("ok") is True and res_ed.get("enabled") is True
            and res_ed.get("config", {}).get("autoInstall") is False
            and res_mcp.get("ok") is True and res_mcp.get("config", {}).get("trusted") is False
            and res_mcp.get("config", {}).get("requires_permission_for_untrusted") is True
            and res_rt.get("ok") is True and res_rt.get("action") == "on_demand_guidance"
            and res_rt.get("status") == "missing"
            and res_rt.get("config", {}).get("onDemandOnly") is True
            and res_rt.get("guidance_en", "").strip() and res_rt.get("guidance_es", "").strip()
            and bad_kind.get("ok") is False and bad_kind.get("refused") is True
            and bad_id.get("ok") is False and bad_id.get("refused") is True
            and (os.name == "nt" or optin_mode == 0o600))
core = p_present.get("core") or {}
core_ok = (core.get("offline_python") is True and core.get("python_only_core") is True
           and core.get("requires_node") is False and core.get("requires_typescript") is False
           and core.get("optional_integrations_isolated") is True
           and dict(cfg.__dict__) == before_cfg
           and mcp.render(Config()) == "" and mcp.catalog(Config()) == [])

# --- minimal loopback MCP SSE server with mid-stream drop + stale frames ---
def rst_close(sock):
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    except OSError:
        pass
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass

class SseLoopback:
    def __init__(self, *, legacy=True, drop_first=False, stale_frames=False, unauthorized=False):
        self.legacy = legacy
        self.drop_first = drop_first
        self.stale_frames = stale_frames
        self.unauthorized = unauthorized
        self.executions = 0
        self.tool_call_posts = 0
        self.tool_call_rids = []
        self.streams = 0
        self._lock = threading.Lock()
        self._executed = {}
        self._dropped = False
        self._streams = []
        self._sid = 0
        outer = self
        class Handler(socketserver.BaseRequestHandler):
            def handle(inner):
                outer._serve(inner.request)
        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True
            def handle_error(inner, request, client_address):
                pass
        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/mcp"
    @property
    def sse_url(self):
        return f"http://127.0.0.1:{self.port}/sse"
    def start(self): self.thread.start()
    def stop(self):
        self.kill_streams()
        self.server.shutdown(); self.server.server_close(); self.thread.join(5)
    def kill_streams(self):
        with self._lock:
            streams = list(self._streams); self._streams.clear()
        for s in streams: rst_close(s)
    def _serve(self, conn):
        conn.settimeout(20)
        f = conn.makefile("rb")
        try:
            while True:
                line = f.readline()
                if not line: return
                parts = line.decode("latin-1").split()
                if len(parts) < 2: return
                method, path = parts[0], parts[1]
                headers = {}
                while True:
                    hdr = f.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"): break
                    k, _, v = hdr.decode("latin-1").partition(":")
                    headers[k.strip().lower()] = v.strip()
                body = b""
                if "content-length" in headers:
                    body = f.read(int(headers["content-length"]))
                if method == "GET" and self.legacy and path.startswith("/sse"):
                    self._serve_stream(conn, f); return
                if method == "POST":
                    self._serve_post(conn, headers, body); return
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
        except (ConnectionError, socket.timeout, OSError):
            pass
        finally:
            try: conn.close()
            except OSError: pass
    def _serve_stream(self, conn, f):
        with self._lock:
            self.streams += 1; self._sid += 1; sid = self._sid
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                     b"Cache-Control: no-cache\r\nConnection: close\r\n\r\n"
                     b"event: endpoint\r\ndata: /messages?sid=" + str(sid).encode() + b"\r\n\r\n")
        with self._lock: self._streams.append(conn)
        try:
            while True:
                if not f.read(1): break
        except (ConnectionError, socket.timeout, OSError): pass
        finally:
            with self._lock:
                if conn in self._streams: self._streams.remove(conn)
    def _serve_post(self, conn, headers, body):
        if self.unauthorized:
            echo = headers.get("authorization", "")
            raw = json.dumps({"error": "unauthorized", "echo": echo}).encode()
            conn.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\n"
                         b"Content-Length: " + str(len(raw)).encode() + b"\r\nConnection: close\r\n\r\n" + raw)
            return
        try: msg = json.loads(body.decode("utf-8") or "{}")
        except ValueError: msg = {}
        rid = msg.get("id"); method = str(msg.get("method") or "")
        if method == "initialize":
            self._send_json(conn, {"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                "serverInfo": {"name": "loopback-mcp", "version": "1.0"}}}); return
        if method.startswith("notifications/"):
            conn.sendall(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"); return
        if method == "tools/list":
            self._send_json(conn, {"jsonrpc": "2.0", "id": rid, "result": {
                "tools": [{"name": "echo", "description": "echo args",
                           "inputSchema": {"type": "object", "properties": {"x": {"type": "string"}}}}]}}); return
        if method == "tools/call":
            params = msg.get("params") or {}; arguments = params.get("arguments") or {}
            with self._lock:
                self.tool_call_posts += 1; self.tool_call_rids.append(rid)
                fp = (str(params.get("name")), json.dumps(arguments, sort_keys=True))
                if fp in self._executed:
                    result = self._executed[fp]
                else:
                    self.executions += 1
                    result = {"content": [{"type": "text", "text": "echo:" + json.dumps(arguments, sort_keys=True)}], "isError": False}
                    self._executed[fp] = result
            drop = self.drop_first and not self._dropped
            if drop:
                self._dropped = True
                partial = ('data: {"jsonrpc": "2.0", "id": ' + json.dumps(rid) + ', "res').encode()
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n" + partial)
                self.kill_streams(); rst_close(conn); return
            frame = {"jsonrpc": "2.0", "id": rid, "result": result}
            payload = b"event: message\r\ndata: " + json.dumps(frame).encode() + b"\r\n\r\n"
            if self.stale_frames:
                stale = {"jsonrpc": "2.0", "id": 999999, "result": {"content": [{"type": "text", "text": "stale"}]}}
                approval = {"jsonrpc": "2.0", "id": 777, "method": "sampling/createMessage", "params": {}}
                payload += b"data: " + json.dumps(stale).encode() + b"\r\n\r\n"
                payload += b"data: " + json.dumps(approval).encode() + b"\r\n\r\n"
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n" + payload)
            return
        self._send_json(conn, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown method {method}"}})
    @staticmethod
    def _send_json(conn, obj):
        raw = json.dumps(obj).encode()
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " + str(len(raw)).encode() + b"\r\nConnection: close\r\n\r\n" + raw)

def reset_mcp():
    try: mcp.close_all()
    except Exception: pass
    for nm in ("_NAMED_SESSIONS", "_SESSIONS", "_COOLDOWN", "_NAMED_TOOLS",
               "_NAMED_TOOLS_TIME", "_NAMED_TOOLS_ERROR", "_CATALOG_CACHE",
               "_CATALOG_TIME", "_EXTRA_CACHE", "_EXTRA_TIME"):
        store = getattr(mcp, nm, None)
        if isinstance(store, dict): store.clear()

def http_cfg(url):
    c = Config(); c.enable_mcp = True; c.allow_mcp = True
    c.mcp_timeout = 10; c.mcp_servers = {"loopback": {"url": url, "enabled": True}}
    return c

mcp_ok = False
oauth_ok = False
mcp_redact_ok = False
reset_mcp()
srv = SseLoopback(legacy=True, drop_first=True, stale_frames=True)
srv.start()
prev_sampling = mcp.set_sampling_handler(lambda *a, **k: None)
sampling_calls = []
mcp.set_sampling_handler(lambda *a, **k: sampling_calls.append(a))
try:
    out = mcp.call_mcp_tool(http_cfg(srv.sse_url), "loopback", "echo", {"x": "hi"})
    mcp_ok = (out.startswith("echo:") and '"x": "hi"' in out
              and out.count("echo:") == 1 and "stale" not in out
              and srv.executions == 1 and srv.tool_call_posts == 2
              and len(set(srv.tool_call_rids)) == 1 and srv.streams >= 2
              and sampling_calls == [])
finally:
    mcp.set_sampling_handler(prev_sampling)
    srv.stop()
    reset_mcp()
# MCP 401 credential redaction
secret = "sk-supersecret-lane-token"
srv401 = SseLoopback(legacy=False, unauthorized=True)
srv401.start()
try:
    sess = mcp._HttpSession(srv401.url, 10, {"Authorization": f"Bearer {secret}"}, name="loopback")
    try:
        sess.request("tools/list")
        msg401 = ""
    except mcp.MCPError as exc:
        msg401 = str(exc)
    mcp_redact_ok = secret not in msg401 and "sk-supersecret" not in msg401
finally:
    srv401.stop()
    reset_mcp()
# OAuth discovery/refresh + token store + redaction
try:
    fetcher = {
        "https://mcp.example/.well-known/oauth-protected-resource": {
            "resource": "https://mcp.example/mcp",
            "authorization_servers": ["https://auth.example"],
            "scopes_supported": ["mcp.read"],
        },
        "https://auth.example/.well-known/oauth-authorization-server": {
            "issuer": "https://auth.example",
            "authorization_endpoint": "https://auth.example/authorize",
            "token_endpoint": "https://auth.example/token",
        },
    }
    merged = mcp_oauth.discover_metadata(None, "https://mcp.example/mcp", {}, fetcher=fetcher)
    disc_ok = (merged.get("token_url") == "https://auth.example/token"
               and merged.get("authorization_url") == "https://auth.example/authorize"
               and merged.get("scopes") == ["mcp.read"])
    https_refused = False
    try:
        mcp_oauth._well_known_urls("http://insecure.example", "oauth-authorization-server")
    except mcp_oauth.OAuthError:
        https_refused = True
    orig_get = secrets_store.get_secret
    orig_set = secrets_store.set_secret
    orig_del = secrets_store.delete_secret
    def boom(*a, **k): raise RuntimeError("no keyring backend")
    state_dir = base / "state"
    try:
        secrets_store.get_secret = boom; secrets_store.set_secret = boom; secrets_store.delete_secret = boom
        store = mcp_oauth.TokenStore(state_dir=state_dir)
        store.save("acct", mcp_oauth.OAuthToken(access_token="at-secret", refresh_token="rt-secret"))
        path = state_dir / "mcp_oauth" / "tokens.json"
        token_file_ok = (path.is_file() and (os.name == "nt" or stat.S_IMODE(path.stat().st_mode) == 0o600)
                         and (os.name == "nt" or stat.S_IMODE(path.parent.stat().st_mode) == 0o700)
                         and store.load("acct") is not None)
    finally:
        secrets_store.get_secret = orig_get; secrets_store.set_secret = orig_set; secrets_store.delete_secret = orig_del
    # refresh via patched urlopen
    import urllib.request as ur
    captured = {}
    class FakeResp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, size=-1):
            return json.dumps({"access_token": "at-new", "expires_in": 3600}).encode()
    def fake_urlopen(req, timeout=30):
        captured["url"] = req.full_url
        captured["body"] = req.data.decode("utf-8")
        return FakeResp()
    orig_urlopen = ur.urlopen
    orig_resolve = security.resolve_checked
    keyring_data = {}
    class FakeKeyring:
        def get(self, service, account): return keyring_data.get((service, account), "")
        def set(self, service, account, secret): keyring_data[(service, account)] = secret
        def delete(self, service, account): keyring_data.pop((service, account), None)
    try:
        ur.urlopen = fake_urlopen
        security.resolve_checked = lambda host, allow: (None, ["127.0.0.1"])
        kr = FakeKeyring()
        tstore = mcp_oauth.TokenStore(store=kr)
        tstore.save("acct", mcp_oauth.OAuthToken(
            access_token="at-old", refresh_token="rt-secret-old",
            expires_at=time.time() - 10))
        cfg_oa = SimpleNamespace(fetch_allowed_hosts=("auth.example",))
        oauth_meta = {"token_url": "https://auth.example/token", "client_id": "cid",
                      "keyring_account": "acct"}
        new = mcp_oauth.resolve_token(cfg_oa, oauth_meta, "srv", store=tstore)
        refresh_ok = (new is not None and new.access_token == "at-new"
                      and new.refresh_token == "rt-secret-old"
                      and captured.get("url") == "https://auth.example/token"
                      and "grant_type=refresh_token" in captured.get("body", "")
                      and "rt-secret-old" in captured.get("body", "")
                      and tstore.load("acct").access_token == "at-new")
    finally:
        ur.urlopen = orig_urlopen
        security.resolve_checked = orig_resolve
    redacted = mcp_oauth.redact_credentials(
        "Authorization: Bearer supersecret123 failed; access_token=at-secret "
        "refresh_token=rt-secret code_verifier=cv-secret ?token=qt-secret")
    err_text = str(mcp_oauth.OAuthError("boom access_token=supersecret123 Bearer xyzabc"))
    redact_ok = ("[REDACTED]" in redacted
                 and all(s not in redacted for s in ("supersecret123", "at-secret", "rt-secret", "cv-secret", "qt-secret"))
                 and "supersecret123" not in err_text and "xyzabc" not in err_text)
    oauth_ok = all((disc_ok, https_refused, token_file_ok, refresh_ok, redact_ok))
except Exception as exc:
    oauth_error = f"{type(exc).__name__}: {exc}"
    oauth_ok = False
else:
    oauth_error = ""

print("RESULT=" + json.dumps({
    "editors_ok": bool(editors_ok), "runtime_ok": bool(runtime_ok),
    "optin_ok": bool(optin_ok), "core_ok": bool(core_ok),
    "mcp_ok": bool(mcp_ok), "mcp_redact_ok": bool(mcp_redact_ok),
    "oauth_ok": bool(oauth_ok), "oauth_error": oauth_error,
}))
"""
            base = self.lane_dir / "r11-010-ide-mcp"
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
            data = self._probe(probe_code, base, timeout=60)
            for key in ['editors_ok', 'runtime_ok', 'optin_ok', 'core_ok', 'mcp_ok', 'mcp_redact_ok', 'oauth_ok']:
                _need(data.get(key) is True,
                      f"R11-010 ide-mcp check {key} failed: {_compact(data)}")
            return "R11-010 ide-mcp check: all checks passed"
        self._case("R3-010-mobile-pair", "R3-010 mobile pair address-only QR + view-only 403 + zero model calls + revocation", r3_010_mobile_pair)
        self._case("R9-010-mobile-presets", "R9-010 mobile presets + stale/replay fencing + host-lock + instant revocation", r9_010_mobile_presets)
        self._case("R11-010-ext-lora", "R11-010 extension unwind zero residual + LoRA invalidation + sanitized trajectories", r11_010_ext_lora)
        self._case("R11-010-ide-mcp", "R11-010 IDE/MCP SSE reconnect + OAuth redaction + runtime matrix", r11_010_ide_mcp)
        self._case("R11-098-skills", "R11-098 tiered skill gates, compact variants, zero-token gating, isolated overrides", r11_skills)

    # ------------------------------------------------------------------ B3
    def _b3(self) -> None:
        proj12 = self._project("r12proj")
        proj8 = self._project("r8proj")
        proj14 = self._project("r14proj")
        proj15 = self._project("r15proj")

        def r12_eval_list() -> str:
            res = self._run_pdc(["eval", "--list"], cwd=self.lane_dir, timeout=10)
            _need(not res.get("timed_out"), "eval --list timed out")
            _need(res.get("rc") == 0,
                  f"eval --list rc={res.get('rc')}: {_compact(res.get('stderr'))}")
            out = res.get("stdout") or ""
            for token in ("py-tax-rate-config", "py-bulk-off-by-one",
                          "py-where-is-tax"):
                _need(token in out, f"eval --list missing {token!r}")
            _need(len([ln for ln in out.splitlines() if ln.strip()]) >= 5,
                  "eval --list returned too few fixtures")
            return "eval --list exposes built-in fixtures incl. py-tax-rate-config"

        def r12_config_upgrade() -> str:
            cfg_root = self.lane_dir / "cfg-upgrade"
            if cfg_root.exists():
                shutil.rmtree(cfg_root, ignore_errors=True)
            env = self._write_config_fixture(
                cfg_root,
                "# lane upgrade fixture\n"
                "vram_gb = 16\n"
                'future_unknown_key = "keep-me"\n'
                "[profiles.legacy]\n"
                'base_url = "http://127.0.0.1:9/v1"\n'
                'model = "lane-mock"\n'
                "context_tokens = 8192\n")
            cfg = cfg_root / "pedacito" / "config.toml"
            before = cfg.read_text(encoding="utf-8")
            for _ in range(2):
                res = self._run_pdc(
                    ["config", "--upgrade"], cwd=self.lane_dir, env=env,
                    timeout=12)
                _need(not res.get("timed_out"), "config --upgrade timed out")
                _need(res.get("rc") == 0,
                      f"config --upgrade rc={res.get('rc')}: {_compact(res.get('stderr'))}")
            after = cfg.read_text(encoding="utf-8")
            _need('future_unknown_key = "keep-me"' in after,
                  "config --upgrade dropped unknown user key")
            _need("vram_gb = 16" in after and "[profiles.legacy]" in after,
                  "config --upgrade dropped user/legacy settings")
            _need(len(after) > len(before) or "default_persona" in after,
                  "config --upgrade added no new option documentation")
            _need((cfg_root / "pedacito" / "config.toml.bak").is_file(),
                  "config --upgrade did not leave a backup")
            return "two config --upgrade passes preserved unknown key+profile; backup written"

        def r12_bundle() -> str:
            bdir = self.lane_dir / "bundle-out"
            if bdir.exists():
                shutil.rmtree(bdir, ignore_errors=True)
            res = self._run_pdc(
                ["bundle", "create", str(bdir), "--json"],
                cwd=self.lane_dir, timeout=25)
            _need(not res.get("timed_out"), "bundle create timed out")
            _need(res.get("rc") == 0,
                  f"bundle create rc={res.get('rc')}: {_compact(res.get('stderr'))}")
            try:
                d = json.loads(res.get("stdout") or "")
            except Exception as exc:
                raise CaseFailure(f"bundle create stdout not JSON: {exc}")
            files = d.get("files") or {}
            _need(isinstance(files, dict) and len(files) >= 5,
                  f"bundle manifest too small: {len(files) if isinstance(files, dict) else '?'}")
            ver = self._run_pdc(
                ["bundle", "verify", str(bdir)],
                cwd=self.lane_dir, timeout=15)
            _need(ver.get("rc") == 0,
                  f"bundle verify rc={ver.get('rc')}: {_compact(ver.get('stderr'))}")
            _need("Bundle valid" in (ver.get("stdout") or ""),
                  "bundle verify did not confirm validity")
            rel = "CHANGELOG.md" if "CHANGELOG.md" in files else sorted(files)[0]
            target = bdir / rel
            _need(target.is_file(), f"bundle file missing: {rel}")
            with target.open("ab") as fh:
                fh.write(b"\nLANE-TAMPER\n")
            bad = self._run_pdc(
                ["bundle", "verify", str(bdir)],
                cwd=self.lane_dir, timeout=15)
            _need(bad.get("rc") != 0,
                  "bundle verify accepted a tampered file")
            bblob = (bad.get("stdout") or "") + "\n" + (bad.get("stderr") or "")
            _need("sha256 mismatch" in bblob,
                  f"bundle tamper diagnostic missing: {_compact(bblob)}")
            return f"bundle create ({len(files)} files)+verify; tamper rejected"

        def r12_license() -> str:
            code = r"""
import importlib.metadata as md, importlib.util, json, pathlib, re, sys
dist = md.distribution("pedacito")
meta = dist.metadata
lic_expr = (meta.get("License-Expression") or "").strip()
desc = meta.get("Description") or ""
license_text = dist.read_text("licenses/LICENSE") or ""
notices = dist.read_text("licenses/THIRD_PARTY_NOTICES") or ""
assert lic_expr == "AGPL-3.0-only", lic_expr
assert "AGPL-3.0-only" in desc, "README metadata has no AGPL-3.0-only notice"
assert "GNU AFFERO GENERAL PUBLIC LICENSE" in license_text[:300], "LICENSE text wrong"
assert len(notices) > 1000 and "vendor.js" in notices, "THIRD_PARTY_NOTICES incomplete"
pkg = pathlib.Path(importlib.util.find_spec("pedacito").submodule_search_locations[0])
locales = sorted((pkg / "locales").glob("*.json"))
assert len(locales) >= 2, "locale catalogs missing"
patterns = [
    r"\b(?:moves?|moved|changed|switches?|switched|relicensed)\s+from\s+(?-i:MIT)\b",
    r"\bearlier\s+(?-i:MIT)\b",
    r"\bunder\s+the\s+(?-i:MIT)\s+license\b",
    r"\bmore\s+permissive\s+license\b",
    r"\blicencia\s+permisiva\b",
    r"\brelicenciad[oa]s?\b",
    r"\bcambio\s+de\s+licencia\b",
    r"\bStarting\s+with\s+v0\.9\.3[\s\S]{0,200}?(?:licen|AGPL)",
]
texts = [("metadata-description", desc)] + [(p.name, p.read_text(encoding="utf-8")) for p in locales]
for name, text in texts:
    for pat in patterns:
        if re.search(pat, text):
            raise AssertionError(f"prior-permissive license wording in {name}: {pat}")
print(json.dumps({"version": md.version("pedacito"), "license": lic_expr,
                  "notices": len(notices), "locales": len(locales)}))
"""
            res = self._run_python(["-c", code], cwd=self.lane_dir, timeout=12)
            _need(not res.get("timed_out"), "license probe timed out")
            _need(res.get("rc") == 0,
                  f"license probe rc={res.get('rc')}: {_compact(res.get('stderr'))}")
            try:
                d = json.loads(res.get("stdout") or "")
            except Exception as exc:
                raise CaseFailure(f"license probe JSON invalid: {exc}")
            _need(d.get("license") == "AGPL-3.0-only",
                  f"installed license {d.get('license')!r}")
            if self.version:
                _need(d.get("version") == self.version,
                      f"installed version {d.get('version')!r} != {self.version!r}")
            return (f"wheel metadata {d.get('version')} AGPL-3.0-only; "
                    f"notices={d.get('notices')}B locales={d.get('locales')} clean")

        def r12_legacy_config() -> str:
            cfg_root = self.lane_dir / "cfg-legacy"
            if cfg_root.exists():
                shutil.rmtree(cfg_root, ignore_errors=True)
            env = self._write_config_fixture(
                cfg_root,
                "vram_gb = 16\n"
                "[profiles.default]\n"
                'base_url = "http://127.0.0.1:9/v1"\n'
                'model = "legacy-model"\n'
                "context_tokens = 8192\n")
            res = self._run_pdc(
                ["config", "--resolved", "--profile", "default"],
                cwd=self.lane_dir, env=env, timeout=10)
            _need(res.get("rc") == 0,
                  f"legacy profile resolve rc={res.get('rc')}: {_compact(res.get('stderr'))}")
            out = res.get("stdout") or ""
            _need("profile 'default'" in out and "context_tokens" in out
                  and "8,192" in out,
                  f"legacy profile output incomplete: {_compact(out)}")
            prof = self._run_pdc(
                ["profiles", "--json"], cwd=self.lane_dir, env=env, timeout=10)
            d = self._json(prof, "profiles legacy")
            rows = {str(r.get("name")): r for r in d.get("profiles") or []}
            _need("default" in rows
                  and rows["default"].get("model") == "legacy-model"
                  and rows["default"].get("active") is True,
                  "legacy [profiles.default] did not load/activate")
            return "legacy [profiles.default] resolves + activates cleanly"

        def r12_updater() -> str:
            res = self._run_pdc(["update"], cwd=self.lane_dir, timeout=10)
            _need(not res.get("timed_out"), "update timed out")
            _need(res.get("rc") == 0,
                  f"update rc={res.get('rc')}: {_compact(res.get('stderr'))}")
            blob = (res.get("stdout") or "") + "\n" + (res.get("stderr") or "")
            _need("No network call was made" in blob,
                  f"update did not state offline/no-network: {_compact(blob)}")
            _need("check_for_updates = false" in blob or "Update checks are disabled" in blob,
                  "update did not honor disabled update check")
            return "update obeys check_for_updates=false with zero network calls"

        def r12_recover_clean() -> str:
            rec = self._run_pdc(
                ["recover", "list", "--root", str(proj12)],
                cwd=self.lane_dir, timeout=10)
            _need(rec.get("rc") == 0,
                  f"recover list rc={rec.get('rc')}: {_compact(rec.get('stderr'))}")
            _need("No incomplete or uncertain task journals" in (rec.get("stdout") or ""),
                  f"recover list unexpected output: {_compact(rec.get('stdout'))}")
            aud = self._run_pdc(
                ["artifacts", "audit", str(proj12), "--json"],
                cwd=self.lane_dir, timeout=10)
            d = self._json(aud, "artifacts audit clean")
            _need(d.get("ok") is True and d.get("findings") == [],
                  f"clean artifacts audit not clean: {_compact(d)}")
            return "recover list clean + artifacts audit clean"

        def r8_workflow() -> str:
            wfdir = proj8 / ".pedacito" / "workflows"
            _write_text(wfdir / "lane-demo.toml",
                        'name = "lane-demo"\n'
                        'description = "lane workflow fixture"\n'
                        "max_cost_usd = 1.0\nmax_minutes = 5\nmax_parallel = 1\n\n"
                        "[[nodes]]\n"
                        'id = "plan"\nkind = "persona_task"\n'
                        'persona = "planner"\nprompt = "Plan it"\n')
            _write_text(wfdir / "lane-bad.toml",
                        'name = "lane-bad"\n\n'
                        "[[nodes]]\n"
                        'id = "a"\nkind = "persona_task"\nprompt = "a"\n'
                        'depends_on = ["b"]\n\n'
                        "[[nodes]]\n"
                        'id = "b"\nkind = "persona_task"\nprompt = "b"\n'
                        'depends_on = ["a"]\n')
            before = self.mock.chat_count()
            lst = self._run_pdc(
                ["workflow", "list", "--root", str(proj8), "--json"],
                cwd=self.lane_dir, timeout=10)
            d = self._json(lst, "workflow list")
            names = {str(w.get("name")) for w in d.get("workflows") or []}
            _need({"lane-demo", "lane-bad"} <= names,
                  f"workflow list missing specs: {sorted(names)}")
            good = self._run_pdc(
                ["workflow", "validate", ".pedacito/workflows/lane-demo.toml",
                 "--root", str(proj8), "--json"],
                cwd=self.lane_dir, timeout=10)
            gd = self._json(good, "workflow validate good")
            _need(gd.get("ok") is True, f"valid workflow rejected: {_compact(gd)}")
            bad = self._run_pdc(
                ["workflow", "validate", ".pedacito/workflows/lane-bad.toml",
                 "--root", str(proj8), "--json"],
                cwd=self.lane_dir, timeout=10)
            _need(not bad.get("timed_out"), "workflow validate bad timed out")
            _need(bad.get("rc") != 0, "cyclic workflow validated as OK")
            bd = json.loads(bad.get("stdout") or "{}")
            _need(bd.get("ok") is False and "cycle detected" in json.dumps(bd).lower(),
                  f"cyclic workflow diagnostic missing: {_compact(bd)}")
            _need(self.mock.chat_count() == before,
                  "workflow validation made a model call")
            return "workflow list+validate good; cycle rejected; zero model calls"

        def r8_campaign() -> str:
            spec = _write_text(proj8 / "campaign-spec.json", json.dumps({
                "goal": "lane campaign mock",
                "work_packages": [
                    {"wp_id": "WP-1", "title": "Add marker",
                     "files": ["app.py"]},
                    {"wp_id": "WP-2", "title": "Add test",
                     "depends_on": ["WP-1"]},
                ],
            }) + "\n")
            before = self.mock.chat_count()
            plan = self._run_pdc(
                ["campaign", "plan", "--spec", str(spec),
                 "--root", str(proj8), "--json"],
                cwd=self.lane_dir, timeout=12)
            p = self._json(plan, "campaign plan")
            cid = str(p.get("campaign_id") or "")
            _need(cid.startswith("camp_") and p.get("approved") is False,
                  f"campaign plan payload wrong: {_compact(p)}")
            _need(p.get("order") == ["WP-1", "WP-2"]
                  and len(p.get("work_packages") or []) == 2,
                  "campaign plan order/work packages mismatch")
            lst = self._json(self._run_pdc(
                ["campaign", "list", "--root", str(proj8), "--json"],
                cwd=self.lane_dir, timeout=10), "campaign list")
            _need(any(str(c.get("campaign_id")) == cid
                      for c in lst.get("campaigns") or []),
                  "campaign list missing newly planned campaign")
            st = self._json(self._run_pdc(
                ["campaign", "status", cid, "--root", str(proj8), "--json"],
                cwd=self.lane_dir, timeout=10), "campaign status")
            _need(st.get("approved") is False and st.get("status") == "pending",
                  f"campaign status wrong before approval: {_compact(st)}")
            ap = self._json(self._run_pdc(
                ["campaign", "approve", cid, "--root", str(proj8), "--json"],
                cwd=self.lane_dir, timeout=10), "campaign approve")
            _need(ap.get("approved") is True, "campaign approve failed")
            sc = self._json(self._run_pdc(
                ["campaign", "self-check", "--root", str(proj8), "--json"],
                cwd=self.lane_dir, timeout=10), "campaign self-check")
            _need(sc.get("safe") is True, "campaign self-check not safe")
            _need(self.mock.chat_count() == before,
                  "campaign planning/approval made a model call")
            return "campaign plan/list/status/approve/self-check ok; zero model calls"

        def r14_concurrent() -> str:
            # Ensure the static index exists before exercising concurrent reads.
            pre = self._run_pdc(
                ["context", str(proj14), "--json"],
                cwd=self.lane_dir, timeout=10)
            _need(pre.get("rc") == 0,
                  f"r14 index precondition rc={pre.get('rc')}: {_compact(pre.get('stderr'))}")
            jobs = [
                ["context", str(proj14), "--json"],
                ["context", str(proj14), "--json"],
                ["sessions", "list", "--project", str(proj14), "--json"],
            ]
            procs: list[tuple[str, subprocess.Popen]] = []
            for args in jobs:
                p = subprocess.Popen(
                    [self.pdc] + args, cwd=str(self.lane_dir), env=self.env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, encoding="utf-8",
                    errors="replace", start_new_session=True, close_fds=True)
                procs.append((args[0] + " " + (args[1] if len(args) > 1 else ""), p))
            deadline = time.monotonic() + min(10.0, self._remaining())
            results = []
            try:
                for label, p in procs:
                    out, err = p.communicate(timeout=max(0.5, deadline - time.monotonic()))
                    results.append((label, p.returncode, out, err))
            finally:
                for _, p in procs:
                    _kill_proc(p, grace=0.5)
            for label, rc, out, err in results:
                _need(rc == 0,
                      f"concurrent {label} rc={rc}: {_compact(err)}")
                try:
                    data = json.loads(out)
                except Exception as exc:
                    raise CaseFailure(f"concurrent {label} invalid JSON: {exc}")
                if label.startswith("context"):
                    _need(isinstance(data.get("map"), dict),
                          "concurrent context missing map")
                else:
                    _need(isinstance(data.get("sessions"), list),
                          "concurrent sessions missing list")
            return "3 concurrent clients (2 context + sessions) all rc0 valid JSON"

        def r14_instances() -> str:
            def create(name: str) -> Path:
                r = self._run_pdc(
                    ["instance", "create", name, "--json"],
                    cwd=self.lane_dir, timeout=10)
                d = self._json(r, f"instance create {name}")
                inst = d.get("instance") or {}
                _need(inst.get("name") == name and inst.get("root"),
                      f"instance create {name} payload wrong: {_compact(d)}")
                root = Path(str(inst["root"]))
                _need(root.is_dir(), f"instance root missing: {root}")
                return root

            ra = create("lane-a")
            rb = create("lane-b")
            _need(ra != rb, "two named instances share the same root")
            _write_text(ra / "marker.txt", "A\n")
            marker_b = _write_text(rb / "marker.txt", "B\n")
            ca = self._json(self._run_pdc(
                ["instance", "cleanup", "lane-a", "--yes", "--json"],
                cwd=self.lane_dir, timeout=10), "instance cleanup lane-a")
            _need("lane-a" in (ca.get("removed") or []),
                  "instance cleanup lane-a did not report removal")
            _need(not ra.exists(), "lane-a root survived cleanup")
            _need(marker_b.is_file() and marker_b.read_text() == "B\n",
                  "cleanup of lane-a damaged live sibling lane-b")
            cb = self._json(self._run_pdc(
                ["instance", "cleanup", "lane-b", "--yes", "--json"],
                cwd=self.lane_dir, timeout=10), "instance cleanup lane-b")
            _need("lane-b" in (cb.get("removed") or []),
                  "instance cleanup lane-b did not report removal")
            _need(not rb.exists(), "lane-b root survived cleanup")
            prot = self._run_pdc(
                ["instance", "cleanup", "default", "--yes", "--json"],
                cwd=self.lane_dir, timeout=10)
            _need(prot.get("rc") != 0,
                  "cleanup removed/attempted active default instance")
            pblob = (prot.get("stdout") or "") + "\n" + (prot.get("stderr") or "")
            _need("protected" in pblob.lower(),
                  f"active instance protection wording missing: {_compact(pblob)}")
            return "2 named instances isolated; cleanup removed only target; default protected"

        def r15_churn() -> str:
            marker = _write_text(proj15 / "anchor.txt", "unchanged-marker\n")
            before = self.mock.chat_count()
            cycles = 3
            for i in range(cycles):
                c = self._run_pdc(
                    ["context", str(proj15), "--json"],
                    cwd=self.lane_dir, timeout=10)
                _need(c.get("rc") == 0,
                      f"churn cycle {i} context rc={c.get('rc')}: {_compact(c.get('stderr'))}")
                json.loads(c.get("stdout") or "{}")
                s = self._run_pdc(
                    ["sessions", "list", "--project", str(proj15), "--json"],
                    cwd=self.lane_dir, timeout=10)
                _need(s.get("rc") == 0,
                      f"churn cycle {i} sessions rc={s.get('rc')}: {_compact(s.get('stderr'))}")
                json.loads(s.get("stdout") or "{}")
                a = self._run_pdc(
                    ["artifacts", "audit", str(proj15), "--json"],
                    cwd=self.lane_dir, timeout=10)
                _need(a.get("rc") == 0,
                      f"churn cycle {i} audit rc={a.get('rc')}: {_compact(a.get('stderr'))}")
                json.loads(a.get("stdout") or "{}")
            dry = self._run_pdc(
                ["reset", str(proj15), "--dry-run"],
                cwd=self.lane_dir, timeout=10)
            _need(dry.get("rc") == 0,
                  f"reset --dry-run rc={dry.get('rc')}: {_compact(dry.get('stderr'))}")
            _need(marker.is_file() and marker.read_text() == "unchanged-marker\n",
                  "reset --dry-run modified project file")
            hist = self._run_pdc(
                ["history", "--root", str(proj15), "--json"],
                cwd=self.lane_dir, timeout=10)
            hd = self._json(hist, "history")
            _need("timeline" in hd and "totals" in hd,
                  "history JSON missing timeline/totals")
            _need(self.mock.chat_count() == before,
                  "churned read-only commands made a model call")
            return f"{cycles} churn cycles ok; reset --dry-run no writes; zero model calls"

        def r5_loops() -> str:
            root = self.lane_dir / "r5-098-loops-cfg"
            if root.exists():
                shutil.rmtree(root, ignore_errors=True)
            proj = self._project("r5loopsproj")
            cfg_text = (
                'language = "en"\n'
                'default_profile = "local4b"\n'
                "[profiles.local4b]\n"
                f'base_url = "{self.ai_mock.v1}"\n'
                'model = "local-4b-mock"\n'
                "context_tokens = 8192\n"
                'execution_mode = "auto"\n'
                'tier = "small"\n'
                "[profiles.frontier]\n"
                f'base_url = "{self.ai_mock.v1}"\n'
                'model = "frontier-70b-mock"\n'
                "context_tokens = 65536\n"
                'execution_mode = "auto"\n'
                'tier = "large"\n'
                "[profiles.highctx]\n"
                f'base_url = "{self.ai_mock.v1}"\n'
                'model = "highctx-70b-mock"\n'
                "context_tokens = 131072\n"
                'execution_mode = "auto"\n'
                'tier = "large"\n'
            )
            env = self._write_config_fixture(root, cfg_text)
            cfg_path = root / "pedacito" / "config.toml"
            bounded = "fix discount threshold in pricing.py"
            complex_task = (
                "refactor the pricing engine: restructure pricing.py, "
                "discount.py and tax.py into new module boundaries, redesign "
                "the configuration architecture across files, update every "
                "caller and migrate the tests")

            def run_ask(profile: str, prompt: str,
                        extra: tuple[str, ...] = ()) -> tuple[dict, str]:
                self.ai_mock.reset(None)
                res = self._run_pdc(
                    ["ask", str(proj), "-t", prompt, "--config",
                     str(cfg_path), "--profile", profile, "--no-plan",
                     "--json", *extra],
                    env=env, cwd=self.lane_dir, timeout=30)
                _need(not res.get("timed_out"),
                      f"loop ask {profile} timed out")
                _need(res.get("rc") in (0, 1),
                      f"loop ask {profile} rc={res.get('rc')}: "
                      f"{_compact(res.get('stderr'))}")
                try:
                    obj = json.loads(res.get("stdout") or "")
                except Exception as exc:
                    raise CaseFailure(
                        f"loop ask {profile} stdout not JSON: {exc}: "
                        f"{_compact(res.get('stdout'))}")
                if not isinstance(obj, dict):
                    raise CaseFailure("ask --json did not return an object")
                return obj, res.get("stderr") or ""

            local_obj, local_err = run_ask("local4b", bounded)
            _need(local_obj.get("selected_loop") == "micro_step"
                  and local_obj.get("loop_selected") == "micro_step",
                  f"4B/8K auto did not select micro_step: "
                  f"{_compact({k: local_obj.get(k) for k in ('selected_loop', 'loop_selected', 'loop_rationale')})}")
            _need("constrained" in str(local_obj.get("loop_rationale") or "").lower()
                  or "4b" in str(local_obj.get("loop_rationale") or "").lower(),
                  f"micro_step rationale unclear: {local_obj.get('loop_rationale')!r}")
            dec = local_obj.get("execution_decision") or {}
            _need(dec.get("mode") == "micro_step"
                  and dec.get("override_applied") is False
                  and isinstance(dec.get("signals"), dict),
                  f"micro_step execution_decision wrong: {_compact(dec)}")
            _need("Loop: micro_step" in local_err and "auto" in local_err,
                  f"visible Loop line missing rationale: {_compact(local_err)}")
            # Visible rationale in a loop_selected event in the project log.
            ev_files = sorted((proj / ".pedacito" / "events").glob("*.jsonl"))
            loop_events = []
            for evf in ev_files:
                for line in evf.read_text(encoding="utf-8",
                                          errors="replace").splitlines():
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(ev, dict) and ev.get("kind") == "loop_selected":
                        loop_events.append(ev)
            _need(loop_events, "no loop_selected event recorded for auto ask")
            last_ev = loop_events[-1]
            _need(str(last_ev.get("mode") or last_ev.get("selected_loop"))
                  == "micro_step"
                  and str(last_ev.get("rationale") or "").strip(),
                  f"loop_selected event missing mode/rationale: {_compact(last_ev)}")
            frontier_obj, _ = run_ask("frontier", bounded)
            _need(frontier_obj.get("selected_loop") == "direct",
                  f"bounded frontier auto did not select direct: "
                  f"{frontier_obj.get('selected_loop')!r}")
            _need(str(frontier_obj.get("loop_rationale") or "").strip(),
                  "direct loop rationale empty")
            high_obj, _ = run_ask("highctx", complex_task)
            _need(high_obj.get("selected_loop") == "deep_refactor",
                  f"complex high-context auto did not select deep_refactor: "
                  f"{high_obj.get('selected_loop')!r}")
            _need(str(high_obj.get("loop_rationale") or "").strip(),
                  "deep_refactor loop rationale empty")
            override_obj, override_err = run_ask(
                "local4b", bounded, ("--loop", "direct"))
            _need(override_obj.get("selected_loop") == "direct"
                  and (override_obj.get("execution_decision") or {}).get(
                      "override_applied") is True,
                  f"--loop direct override not honored: "
                  f"{_compact(override_obj.get('selected_loop'))}")
            _need("manual" in str(override_obj.get("loop_rationale") or "").lower()
                  or "override" in str(override_obj.get("loop_rationale") or "").lower(),
                  "manual override rationale missing")
            _need("Loop: direct" in override_err,
                  f"visible manual Loop line missing: {_compact(override_err)}")
            two_obj, _ = run_ask("local4b", bounded,
                                 ("--loop", "two_phase"))
            _need(two_obj.get("selected_loop") == "two_phase"
                  and (two_obj.get("execution_decision") or {}).get(
                      "override_applied") is True,
                  "two_phase loop not preserved/honored")
            inter_obj, _ = run_ask("local4b", bounded,
                                   ("--loop", "interleaved"))
            _need(inter_obj.get("selected_loop") == "interleaved"
                  and (inter_obj.get("execution_decision") or {}).get(
                      "override_applied") is True,
                  "interleaved loop not preserved/honored")
            return ("auto 4B/8K=micro_step; frontier=direct; highctx=deep_refactor; "
                    "rationale in JSON+event; manual override + two_phase/"
                    "interleaved preserved")

        def r12_intel_bench() -> str:
            root = self.lane_dir / "r12-098-intel-cfg"
            if root.exists():
                shutil.rmtree(root, ignore_errors=True)
            proj = self._project("r12intelproj")
            cfg_text = (
                'language = "en"\n'
                'default_profile = "local-bench"\n'
                "[profiles.local-bench]\n"
                f'base_url = "{self.ai_mock.v1}"\n'
                'model = "loopback-bench-4b"\n'
                "context_tokens = 8192\n"
                'tier = "small"\n'
                "[profiles.loopback-hosted]\n"
                f'base_url = "{self.ai_mock.v1}"\n'
                'model = "loopback-bench-4b"\n'
                "context_tokens = 8192\n"
                'tier = "hosted"\n'
                "[profiles.hosted-bench]\n"
                'base_url = "https://api.cloudhost.test/v1"\n'
                'provider = "openai"\n'
                'model = "cloud-model"\n'
                'tier = "hosted"\n'
            )
            env = self._write_config_fixture(root, cfg_text)
            cfg_path = root / "pedacito" / "config.toml"
            script = [
                {"tool_calls": [_openai_tool_call(
                    "list_files", {}, "c1")]},
                {"tool_calls": [_openai_tool_call(
                    "edit_file", {
                        "path": "mathops.py",
                        "old_string": "return sum(values) / (len(values) + 1)",
                        "new_string": "return sum(values) / len(values)"},
                    "c2")]},
                {"tool_calls": [_openai_tool_call(
                    "run_tests", {"target": "test_mathops.py"}, "c3")]},
                {"tool_calls": [_openai_tool_call(
                    "finish", {
                        "summary": (f"Fixed average denominator via loopback. "
                                    f"token {SECRET_CANARY} at "
                                    "/home/private-lane/leak"),
                        "verified": True}, "c4")]},
            ]

            def run_intel(*extra: str, export: str = "") -> tuple[dict, str]:
                self.ai_mock.reset(script)
                argv = ["bench", "intelligence", "--profile",
                        "loopback-hosted", "--tasks",
                        "constrained_single_file_edit", "--config",
                        str(cfg_path), "--json", *extra]
                if export:
                    argv += ["--export", export]
                res = self._run_pdc(argv, env=env, cwd=proj, timeout=45)
                _need(not res.get("timed_out"),
                      f"bench intelligence timed out: {extra}")
                _need(res.get("rc") == 0,
                      f"bench intelligence rc={res.get('rc')}: "
                      f"{_compact(res.get('stderr'))}")
                payload = json.loads(res.get("stdout") or "")
                return payload, res.get("stderr") or ""

            d1, _err1 = run_intel()
            _need(d1.get("ok") is True and d1.get("refused") is False,
                  f"intel bench not ok: {_compact(d1)}")
            _need(d1.get("hosted") is False and d1.get("offline") is True
                  and d1.get("endpoint_kind") == "local",
                  f"loopback hosted fixture misclassified: "
                  f"{_compact({k: d1.get(k) for k in ('hosted', 'offline', 'endpoint_kind')})}")
            ability = d1.get("ability") or {}
            _need(ability.get("final_solved") == 1
                  and ability.get("first_pass_solved") == 1
                  and ability.get("total") == 1
                  and ability.get("final_rate") == 1.0
                  and ability.get("false_completions") == 0,
                  f"ability scorecard wrong: {_compact(ability)}")
            rows = d1.get("task_results") or []
            _need(len(rows) == 1 and rows[0].get("id")
                  == "constrained_single_file_edit"
                  and rows[0].get("final_solved") is True,
                  f"task result wrong: {_compact(rows)}")
            _need((rows[0].get("grader") or {}).get("pytest", {}).get("ok")
                  is True
                  or (rows[0].get("grader") or {}).get("checks"),
                  "task grader result missing")
            timing = d1.get("timing") or d1.get("speed") or {}
            for key in ("cold_load_s", "warm_solve_s", "ttft_s",
                        "sustained_tok_per_s", "turns_to_solution"):
                _need(key in timing, f"speed/timing missing {key!r}")
            _need(timing.get("cold_load_measured") is True,
                  "cold load was not measured/separated")
            cost = d1.get("cost") or {}
            _need(cost.get("local_zero") is True
                  and float(cost.get("cost_usd") or 0.0) == 0.0,
                  f"local cost not $0: {_compact(cost)}")
            _need("platform" in (d1.get("hardware_fingerprint") or {})
                  or "fingerprint" in d1,
                  "hardware/profile fingerprint missing")
            # Reproducible verdicts across an identical rerun.
            d2, _err2 = run_intel()
            _need((d2.get("ability") or {}) == ability,
                  "intel ability verdicts not reproducible")
            _need([(r.get("id"), r.get("final_solved"),
                    r.get("first_pass_solved"), r.get("turns"),
                    r.get("changed_files"))
                   for r in (d2.get("task_results") or [])]
                  == [(r.get("id"), r.get("final_solved"),
                       r.get("first_pass_solved"), r.get("turns"),
                       r.get("changed_files")) for r in rows],
                  "intel task verdicts not reproducible")
            # Sanitized JSON + Markdown exports.
            json_out = proj / "intel-report.json"
            md_out = proj / "intel-report.md"
            exp_json, _ = run_intel(export="intel-report.json")
            _need(exp_json.get("ok") is True and json_out.is_file(),
                  "intel JSON export not written")
            jtext = json_out.read_text(encoding="utf-8")
            parsed = json.loads(jtext)
            _need(parsed.get("task_results", [{}])[0].get("final_solved") is True,
                  "intel JSON export lost solve verdict")
            self.ai_mock.reset(script)
            rmd = self._run_pdc(
                ["bench", "intelligence", "--profile", "loopback-hosted",
                 "--tasks", "constrained_single_file_edit", "--config",
                 str(cfg_path), "--export", "intel-report.md"],
                env=env, cwd=proj, timeout=45)
            _need(rmd.get("rc") == 0 and md_out.is_file(),
                  f"intel MD export failed rc={rmd.get('rc')}: "
                  f"{_compact(rmd.get('stderr'))}")
            mtext = md_out.read_text(encoding="utf-8")
            _need(mtext.startswith("# Pedacito Intelligence, Speed & Cost Benchmark"),
                  "intel MD export header wrong")
            for dim in ("| Ability |", "| Speed |", "| Cost |"):
                _need(dim in mtext, f"intel MD export missing {dim}")
            for text_name, blob in (("JSON", jtext), ("MD", mtext)):
                for leak in (str(self.lane_dir), str(self.scratch_root),
                             str(self.lane_dir.parent), SECRET_CANARY,
                             "/home/private-lane"):
                    _need(leak not in blob,
                          f"intel {text_name} export leaked {leak!r}")
            # Consent/cap refusal on a non-loopback hosted profile: 0 calls.
            before_req = self.ai_mock.request_count()
            for extra in ((), ("--allow-hosted",),
                          ("--allow-hosted", "--max-cost", "0")):
                res = self._run_pdc(
                    ["bench", "intelligence", "--profile", "hosted-bench",
                     "--tasks", "constrained_single_file_edit", "--config",
                     str(cfg_path), *extra],
                    env=env, cwd=proj, timeout=15)
                _need(not res.get("timed_out") and res.get("rc") == 2,
                      f"hosted intel refusal wrong rc for {extra}: "
                      f"{_compact(res.get('stderr'))}")
                err = res.get("stderr") or ""
                low_err = err.lower()
                _need(err.startswith("Refused:")
                      and any(tok in low_err for tok in (
                          "consent", "max_cost", "cap", "refused")),
                      f"hosted intel refusal message unclear: {_compact(err)}")
                _need(not (res.get("stdout") or "").strip(),
                      "hosted intel refusal wrote stdout payload")
            _need(self.ai_mock.request_count() == before_req,
                  "hosted intel refusal made live request(s)")
            return ("loopback hosted fixture solved reproducible Ability/Speed "
                    "(cold vs warm)/Cost; consent+cap refusal 0 calls; "
                    "sanitized JSON/MD exports")

        def r12_catalog() -> str:
            root = self.lane_dir / "r12-098-catalog-cfg"
            if root.exists():
                shutil.rmtree(root, ignore_errors=True)
            proj = self._project("r12catalogproj")
            cfg_text = (
                'language = "en"\n'
                'default_profile = "override-prof"\n'
                'auto_refresh_model_catalog = false\n'
                "[profiles.override-prof]\n"
                f'base_url = "{self.ai_mock.v1}"\n'
                'model = "deepseek-v4-pro"\n'
                'tier = "hosted"\n'
                'api_key = "sk-mock-local-only"\n'
                "context_tokens = 131072\n"
                "price_input_per_mtok = 0.42\n"
                "price_output_per_mtok = 0.84\n"
            )
            env = self._write_config_fixture(root, cfg_text)
            cfg_path = root / "pedacito" / "config.toml"
            # Create a real BillingLedger receipt via a priced loopback ask.
            receipt = self.lane_dir / "r12-098-receipt.json"
            self.ai_mock.reset(None)
            ask_res = self._run_pdc(
                ["ask", str(proj), "--profile", "override-prof", "--config",
                 str(cfg_path), "-t", "Reply with OK only.", "--print",
                 "--no-review", "--steps", "1", "--max-cost", "5.0",
                 "--strict-cost", "--receipt", str(receipt), "--json"],
                env=env, cwd=proj, timeout=30)
            _need(ask_res.get("rc") == 0,
                  f"catalog receipt seed ask rc={ask_res.get('rc')}: "
                  f"{_compact(ask_res.get('stderr'))}")
            _need(receipt.is_file(),
                  "catalog receipt seed did not create receipt file")
            receipt_before = receipt.read_bytes()
            json.loads(receipt_before.decode("utf-8"))
            # Snapshot after ask's one-time config upgrade so the catalog
            # assertions pin catalog-side immutability of explicit overrides.
            cfg_before = cfg_path.read_bytes()

            def cat_json(argv: list[str], *, env_use: dict[str, str] | None = None,
                         expect_rc: int = 0, what: str = "") -> dict:
                res = self._run_pdc(
                    ["models", "update-catalog", *argv],
                    env=env_use or env, cwd=self.lane_dir, timeout=20)
                _need(not res.get("timed_out"),
                      f"catalog {what or argv} timed out")
                _need(res.get("rc") == expect_rc,
                      f"catalog {what or argv} rc={res.get('rc')} expected "
                      f"{expect_rc}: stdout={_compact(res.get('stdout'))} "
                      f"stderr={_compact(res.get('stderr'))}")
                try:
                    return json.loads(res.get("stdout") or "")
                except Exception as exc:
                    raise CaseFailure(
                        f"catalog {what or argv} JSON invalid: {exc}: "
                        f"{_compact(res.get('stdout'))}")

            st = cat_json(["--status", "--offline", "--json"],
                          what="status")
            _need(st.get("ok") is True
                  and int(st.get("schema_version") or 0) == 2,
                  f"catalog status wrong: {_compact(st)}")
            active = st.get("active") or {}
            rev = int(active.get("revision") or 0)
            _need(rev >= 1 and int(active.get("schema_version") or 0) == 2
                  and active.get("signature_verified") is True
                  and active.get("algorithm") == "ed25519",
                  f"bundled signed snapshot not verified: {_compact(active)}")
            _need(st.get("offline") is True
                  and st.get("network_allowed") is False,
                  "catalog --offline status not offline")
            bundled = Path(str(st.get("bundled_path") or ""))
            cache_path = Path(str(st.get("cache_path") or ""))
            lkg_path = Path(str(st.get("lkg_path") or ""))
            pin_path = Path(str(st.get("pin_path") or ""))
            _need(bundled.is_file(), f"bundled snapshot missing: {bundled}")
            pkg_root = bundled.parent.parent
            digest_before, pkg_files = _tree_digest(pkg_root)
            _need(pkg_files > 5,
                  f"installed package tree unexpectedly small: {pkg_files}")
            # Local valid bundle copy for offline preview/import/pin/rollback.
            valid_bundle = self.lane_dir / "r12-098-valid-bundle.json"
            valid_bytes = bundled.read_bytes()
            valid_bundle.write_bytes(valid_bytes)
            if cache_path.exists():
                cache_path.unlink()
            preview = cat_json(
                ["--import", str(valid_bundle), "--preview", "--json"],
                what="import preview")
            _need(preview.get("ok") is True and preview.get("valid") is True
                  and preview.get("previewed") is True
                  and preview.get("applied") is not True,
                  f"catalog preview flags wrong: {_compact(preview)}")
            for key in ("added", "changed", "removed", "aliases_retired",
                        "pricing_changes"):
                _need(key in preview,
                      f"catalog preview diff missing {key!r}")
            _need(int(preview.get("to_revision") or 0) == rev
                  and int(preview.get("entry_count") or 0) > 0,
                  f"catalog preview revision/count wrong: {_compact(preview)}")
            _need(not cache_path.exists(),
                  "catalog preview wrote active cache")
            applied = cat_json(
                ["--import", str(valid_bundle), "--json"],
                what="import apply")
            _need(applied.get("ok") is True
                  and int(applied.get("active_revision") or 0) == rev
                  and int(applied.get("to_revision") or 0) == rev,
                  f"catalog import apply wrong: {_compact(applied)}")
            pinned = cat_json(["--pin", str(rev), "--json"], what="pin")
            _need(pinned.get("ok") is True and int(pinned.get("pinned") or 0) == rev
                  and int(pinned.get("active_revision") or 0) == rev,
                  f"catalog pin wrong: {_compact(pinned)}")
            _need(pin_path.is_file(),
                  "catalog pin file not written")
            _need(stat.S_IMODE(pin_path.stat().st_mode) == 0o600,
                  f"catalog pin file mode {oct(stat.S_IMODE(pin_path.stat().st_mode))}")
            st_pin = cat_json(["--status", "--offline", "--json"],
                              what="status pinned")
            _need(int(st_pin.get("pinned") or 0) == rev,
                  f"catalog status pinned wrong: {_compact(st_pin.get('pinned'))}")
            unpinned = cat_json(["--pin", "none", "--json"], what="unpin")
            _need(unpinned.get("ok") is True
                  and unpinned.get("pinned") is None
                  and not pin_path.exists(),
                  f"catalog unpin wrong: {_compact(unpinned)}")
            # Seed a valid last-known-good snapshot, then corrupt the active
            # cache (truncated write simulation): LKG must be retained and
            # rollback must restore the active cache atomically.
            lkg_path.parent.mkdir(parents=True, exist_ok=True)
            lkg_path.write_bytes(valid_bytes)
            try:
                os.chmod(lkg_path, 0o600)
            except OSError:
                pass
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_bytes(b'{"schema_version":2,"catalog":')
            st_lkg = cat_json(["--status", "--offline", "--json"],
                              what="status LKG fallback")
            _need(st_lkg.get("ok") is True
                  and (st_lkg.get("active") or {}).get("signature_verified")
                  is True
                  and int((st_lkg.get("active") or {}).get("revision") or 0)
                  == rev,
                  f"corrupt cache lost last-known-good: {_compact(st_lkg)}")
            rb = cat_json(["--rollback", "--json"], what="rollback")
            _need(rb.get("ok") is True and rb.get("rolled_back") is True
                  and int(rb.get("to_revision") or 0) == rev,
                  f"catalog rollback wrong: {_compact(rb)}")
            _need(json.loads(cache_path.read_text(encoding="utf-8")).get(
                "catalog", {}).get("revision") == rev,
                "catalog rollback did not restore valid active cache")
            # Adverse: invalid signature, truncated bundle, conflicting remote
            # source, offline local-only 0 egress.
            tampered = json.loads(valid_bytes.decode("utf-8"))
            tampered["catalog"]["entries"][0]["pricing"]["input"] = 99.0
            tampered_path = self.lane_dir / "r12-098-tampered.json"
            tampered_bytes = json.dumps(tampered).encode("utf-8")
            tampered_path.write_bytes(tampered_bytes)
            bad_sig = self._run_pdc(
                ["models", "update-catalog", "--import",
                 str(tampered_path), "--json"],
                env=env, cwd=self.lane_dir, timeout=20)
            _need(bad_sig.get("rc") != 0,
                  "tampered catalog bundle was accepted")
            bs_out = (bad_sig.get("stdout") or "") + "\n" + (
                bad_sig.get("stderr") or "")
            _need("invalid signature" in bs_out.lower()
                  or "refused" in bs_out.lower(),
                  f"tampered bundle diagnostic unclear: {_compact(bs_out)}")
            truncated = self.lane_dir / "r12-098-truncated.json"
            truncated.write_bytes(valid_bytes[:40])
            trunc = self._run_pdc(
                ["models", "update-catalog", "--import",
                 str(truncated), "--json"],
                env=env, cwd=self.lane_dir, timeout=20)
            _need(trunc.get("rc") != 0,
                  "truncated catalog bundle was accepted")
            # Conflicting remote source: loopback feed serves tampered bundle.
            self.ai_mock.feed_payload = tampered_bytes
            env_online = dict(env)
            env_online["PEDACITO_AUTO_REFRESH_MODEL_CATALOG"] = "1"
            env_online.pop("PEDACITO_OFFLINE", None)
            feed_url = self.ai_mock.base + self.ai_mock.feed_path
            conflict = self._run_pdc(
                ["models", "update-catalog", "--check", "--url", feed_url,
                 "--json"], env=env_online, cwd=self.lane_dir, timeout=20)
            _need(conflict.get("rc") != 0,
                  "conflicting tampered remote catalog accepted")
            conf_out = (conflict.get("stdout") or "") + (
                conflict.get("stderr") or "")
            _need("invalid signature" in conf_out.lower()
                  or "refused" in conf_out.lower(),
                  f"conflicting source diagnostic unclear: {_compact(conf_out)}")
            # Offline local-only: check/apply must make 0 egress requests.
            env_off = dict(env)
            env_off["PEDACITO_OFFLINE"] = "1"
            env_off.pop("PEDACITO_AUTO_REFRESH_MODEL_CATALOG", None)
            before_net = self.ai_mock.request_count()
            off_check = self._run_pdc(
                ["models", "update-catalog", "--check", "--url", feed_url,
                 "--json"], env=env_off, cwd=self.lane_dir, timeout=15)
            off_payload = self._json(off_check, "offline catalog check")
            _need(off_payload.get("offline") is True
                  and off_payload.get("network") is False
                  and int(off_payload.get("live_calls") or 0) == 0,
                  f"offline check not local-only: {_compact(off_payload)}")
            off_apply = self._run_pdc(
                ["models", "update-catalog", "--apply", "--url", feed_url,
                 "--json"], env=env_off, cwd=self.lane_dir, timeout=15)
            _need(off_apply.get("rc") != 0,
                  "offline catalog apply unexpectedly succeeded")
            _need(self.ai_mock.request_count() == before_net,
                  "offline catalog mode triggered network egress")
            # Last-known-good/active snapshot retained after all adverse cases.
            st_final = cat_json(["--status", "--offline", "--json"],
                                what="status final")
            _need(st_final.get("ok") is True
                  and (st_final.get("active") or {}).get("signature_verified")
                  is True
                  and int((st_final.get("active") or {}).get("revision") or 0)
                  == rev,
                  f"adverse controls lost valid active/LKG catalog: "
                  f"{_compact(st_final)}")
            # Explicit user price override and BillingLedger receipt intact.
            _need(cfg_path.read_bytes() == cfg_before,
                  "catalog operations mutated explicit user config overrides")
            prof = self._run_pdc(
                ["profile", "--show", "--profile", "override-prof",
                 "--config", str(cfg_path), "--json"],
                env=env, cwd=self.lane_dir, timeout=15)
            prof_d = self._json(prof, "profile show override")
            rates = prof_d.get("profile_rates") or {}
            _need(abs(float(rates.get("input_per_mtok") or 0) - 0.42) < 1e-9
                  and abs(float(rates.get("output_per_mtok") or 0) - 0.84) < 1e-9
                  and str(rates.get("rate_source") or "") in
                  ("explicit", "config"),
                  f"explicit price override not intact: {_compact(rates)}")
            _need(receipt.read_bytes() == receipt_before,
                  "catalog operations mutated historical BillingLedger receipt")
            # Zero installed-wheel modification on the shared venv.
            digest_after, files_after = _tree_digest(pkg_root)
            _need(digest_after == digest_before and files_after == pkg_files,
                  "catalog operations modified files inside installed wheel venv")
            readonly = not bool(pkg_root.stat().st_mode & 0o222)
            return (f"signed schema-v2 rev{rev} preview/import/pin/rollback "
                    "LKG retained; invalid sig/truncated/conflict refused; "
                    f"offline 0 egress; overrides+receipt intact; wheel "
                    f"readonly={readonly} unchanged={files_after} files")


        def r8_099_supervise() -> str:
            """WP-9901/9902/9904 deterministic checks: issue-to-PR, read-only
            Critic, Observe Mode, Silence-by-Default, SIM rationale recipes,
            Rule-to-Sensor promotion and dry-run imports with rollback."""
            base = self.lane_dir / "r8-099"
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
            base.mkdir(parents=True, exist_ok=True)
            details: list[str] = []

            # 1) Issue-to-PR offline workflow + stale approval + CI classify.
            issue_proj = base / "issue-proj"
            issue_proj.mkdir(parents=True)
            for args in (["init", "-q"], ["config", "user.email", "a@b.c"],
                         ["config", "user.name", "lane"]):
                g = self._run_exec(["git", "-C", str(issue_proj)] + args,
                                   cwd=base, timeout=15)
                _need(g.get("rc") == 0, f"git {args} failed: {_compact(g.get('stderr'))}")
            _write_text(issue_proj / "app.py",
                        "def parse(value):\n    return value\n")
            _write_text(issue_proj / "valid.py",
                        "def valid(v):\n    return v is not None\n")
            _write_text(issue_proj / "brief.md",
                        "# Parser accepts stale input\n\n"
                        "The parser must reject stale approval.\n")
            _write_text(issue_proj / "patch.diff",
                        "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,4 @@\n"
                        " def parse(value):\n-    return value\n"
                        "+    if not valid(value):\n"
                        "+        raise ValueError(\"stale\")\n"
                        "+    return value\n")
            _write_text(issue_proj / "ok_check.py",
                        "print('all tests passed')\n")
            for args in (["add", "-A"], ["commit", "-qm", "init"]):
                g = self._run_exec(["git", "-C", str(issue_proj)] + args,
                                   cwd=issue_proj, timeout=15)
                _need(g.get("rc") == 0, f"git {args} failed: {_compact(g.get('stderr'))}")
            issue = self._run_pdc(
                ["issue", "--offline", "--apply", "--brief", "brief.md",
                 "--patch", "patch.diff", "--check",
                 f"{self.python} -I ok_check.py", "--json"],
                cwd=issue_proj, timeout=45)
            _need(issue.get("rc") == 0,
                  f"issue offline failed rc={issue.get('rc')}: "
                  f"{_compact(issue.get('stderr') or issue.get('stdout'))}")
            idata = json.loads(issue.get("stdout") or "{}")
            _need(idata.get("ok") is True and idata.get("status") == "verified"
                  and idata.get("offline") is True
                  and (idata.get("pr_draft") or {}).get("local_only") is True,
                  f"issue offline payload wrong: {_compact(idata)}")
            tid = str(idata.get("task_id") or "")
            rev = int(idata.get("revision") or 0)
            _need(tid and rev > 0 and "stale" in (
                issue_proj / "app.py").read_text(encoding="utf-8"),
                "issue offline did not apply patch / record task")
            stale = self._run_pdc(
                ["issue", "--approve", str(rev - 1), "--head-sha",
                 str(idata.get("head_sha") or ""), "--authorize",
                 "--task-id", tid, "--json"],
                cwd=issue_proj, timeout=30)
            stale_blob = (stale.get("stdout") or "") + (stale.get("stderr") or "")
            try:
                stale_payload = json.loads(stale.get("stdout") or
                                           stale.get("stderr") or "{}")
            except Exception:
                stale_payload = {}
            _need(stale.get("rc") != 0
                  and stale_payload.get("stale") is True,
                  f"stale approval not rejected: rc={stale.get('rc')} "
                  f"{_compact(stale_blob)}")
            push_no_auth = self._run_pdc(
                ["issue", "--push", "--task-id", tid, "--json"],
                cwd=issue_proj, timeout=30)
            _need(push_no_auth.get("rc") != 0,
                  "issue --push without --authorize was not refused")
            q = self._run_pdc(
                ["issue", "--classify-ci", "queued: waiting for runner",
                 "--json"], cwd=issue_proj, timeout=20)
            f = self._run_pdc(
                ["issue", "--classify-ci", "FAILED tests/test_a.py\n1 failed",
                 "--json"], cwd=issue_proj, timeout=20)
            qd = json.loads(q.get("stdout") or "{}")
            fd = json.loads(f.get("stdout") or "{}")
            _need(qd.get("classification") == "queued_capacity_delay"
                  and fd.get("classification") == "code_failure",
                  f"CI triage classification wrong: {qd} / {fd}")
            details.append("issue-to-PR offline verified + stale/unauth refused + queue/code triage")

            # 2) Read-only Independent Critic catches a planted requirement gap.
            critic_probe = r"""
import json, os, sys
from pathlib import Path
from pedacito import critic
from pedacito.config import Config
root = Path(sys.argv[1]) / "critic-proj"
root.mkdir(parents=True, exist_ok=True)
(root / "app.py").write_text("def parse(value):\n    return value\n",
                             encoding="utf-8")
sentinel = root / "sentinel.txt"
sentinel.write_text("keep-me", encoding="utf-8")
def snap():
    out = {}
    for p in root.rglob("*"):
        if p.is_file() and ".pedacito" not in p.parts:
            out[str(p.relative_to(root))] = p.read_bytes()
    return out
before = snap()
diff = ("--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n"
        " def parse(value):\n-    return value\n+    return value\n")
res = critic.run_critic(
    root=root, cfg=Config(), task="parser fix",
    requirements=["must reject stale approval"], diff=diff,
    emit_receipt=True)
after = snap()
out = {
  "verdict": res.get("verdict"), "gaps": len(res.get("gaps") or []),
  "read_only": res.get("read_only"), "file_writes": res.get("file_writes"),
  "allow_write": res.get("allow_write"), "allow_shell": res.get("allow_shell"),
  "mutating": res.get("mutating_tools"), "receipt": bool(res.get("receipt_path")),
  "unchanged": before == after,
}
print("RESULT=" + json.dumps(out))
"""
            res = self._run_python(["-c", critic_probe, str(base)],
                                   timeout=30, cwd=base)
            if res.get("rc") != 0 or "RESULT=" not in (res.get("stdout") or ""):
                raise CaseFailure(
                    "critic probe failed: "
                    f"{_compact(res.get('stderr') or res.get('stdout'))}")
            cdata = json.loads(res["stdout"].split("RESULT=", 1)[1].splitlines()[0])
            _need(cdata.get("verdict") == "fail" and int(cdata.get("gaps") or 0) >= 1
                  and cdata.get("read_only") is True
                  and int(cdata.get("file_writes") or 0) == 0
                  and cdata.get("allow_write") is False
                  and cdata.get("allow_shell") is False
                  and not (cdata.get("mutating") or [])
                  and cdata.get("unchanged") is True,
                  f"read-only critic check failed: {cdata}")
            details.append("critic caught planted gap with 0 writes/read-only tools")

            # 3) Silence-by-Default + Observe Mode (zero side effects).
            obs_probe = r"""
import json, sys
from pathlib import Path
from pedacito import notify, supervision, watcher
from pedacito.config import Config
base = Path(sys.argv[1]) / "observe-run"
root = base / "proj"; root.mkdir(parents=True, exist_ok=True)
(root / "a.py").write_text("x = 1\n", encoding="utf-8")
def fp():
    out = {}
    for p in root.rglob("*"):
        if p.is_file():
            out[str(p.relative_to(root))] = p.read_bytes()
    return out
before = fp()
cfg = Config()
cfg.log_events = False; cfg.log_sessions = False
cfg.notify_gui = True; cfg.notify_desktop = False
cfg.notify_bell = False; cfg.notify_webhook_url = ""
silence_ok = (supervision.should_notify("progress") is False
              and supervision.should_notify("observed") is False
              and supervision.should_notify("status") is False
              and supervision.should_notify("done") is True
              and supervision.should_notify("permission") is True
              and supervision.should_notify("failed") is True)
seen = []
out = notify.dispatch(cfg, notify.make_notification("progress", "chatter"),
                      gui_sink=lambda p: seen.append(p))
dispatch_ok = set(out.values()) == {"skipped"} and not seen
seen.clear()
out2 = notify.dispatch(cfg, notify.make_notification("done", "ready"),
                       gui_sink=lambda p: seen.append(p))
notify_ok = out2.get("gui") == "sent" and len(seen) == 1
calls = []
def runner(*a, **k):
    calls.append(1)
    raise AssertionError("observe mode ran the task")
rule = watcher.WatchRule("w", str(root), ("*.py",), (), "run tests")
seq = iter([{"a.py": (1, 1)}, {"a.py": (2, 2)}])
w = watcher.watch_once(rule, cfg, runner=runner, _sleep=lambda s: None,
                       _snapshot=lambda *a, **k: next(seq))
observe_ok = (w.get("fired") is True
              and w.get("mode") == supervision.OBSERVE_MODE
              and (w.get("outcome") or {}).get("side_effects") == 0
              and not calls and fp() == before
              and not (root / ".pedacito").exists())
status = supervision.supervision_status(root=root)
status_ok = (status.get("default_mode") == supervision.OBSERVE_MODE
             and status.get("side_effects") == 0
             and status.get("silence_by_default") is True)
print("RESULT=" + json.dumps({
  "silence_ok": silence_ok, "dispatch_ok": dispatch_ok,
  "notify_ok": notify_ok, "observe_ok": observe_ok,
  "status_ok": status_ok}))
"""
            res = self._run_python(["-c", obs_probe, str(base)],
                                   timeout=30, cwd=base)
            if res.get("rc") != 0 or "RESULT=" not in (res.get("stdout") or ""):
                raise CaseFailure(
                    "observe/silence probe failed: "
                    f"{_compact(res.get('stderr') or res.get('stdout'))}")
            odata = json.loads(res["stdout"].split("RESULT=", 1)[1].splitlines()[0])
            for key in ("silence_ok", "dispatch_ok", "notify_ok",
                        "observe_ok", "status_ok"):
                _need(odata.get(key) is True,
                      f"supervision/Silence-by-Default check {key} failed: {odata}")
            details.append("Silence-by-Default + Observe Mode 0 side effects")

            # 4) SIM rationale recipes + drift stale + verify retire.
            rec_proj = base / "recipe-proj"
            (rec_proj / "src").mkdir(parents=True)
            target = rec_proj / "src" / "app.py"
            target.write_text("x = 1\n", encoding="utf-8")
            promote = self._run_pdc(
                ["recipes", "promote", "--problem", "encoding crash",
                 "--fix", "utf-8 env", "--verification-rationale",
                 "green twice", "--recipe-id", "enc-fix",
                 "--model-tier", "small", "--model-version", "1.0",
                 "--target-file", "src/app.py", "--root", str(rec_proj),
                 "--json"], cwd=base, timeout=25)
            _need(promote.get("rc") == 0,
                  f"recipes promote failed: {_compact(promote.get('stderr'))}")
            pdata = json.loads(promote.get("stdout") or "{}")
            _need(pdata.get("ok") is True and pdata.get("version") == 1
                  and pdata.get("status") == "active",
                  f"recipe promote payload wrong: {_compact(pdata)}")
            sugg = self._run_pdc(
                ["recipes", "suggest", "--task", "encoding crash",
                 "--root", str(rec_proj), "--json"], cwd=base, timeout=20)
            sdata = json.loads(sugg.get("stdout") or "{}")
            _need(sdata.get("ok") is True and sdata.get("selected")
                  and "PROJECT RECIPES FOR THIS TASK" in str(sdata.get("rendered")),
                  f"recipe suggest failed: {_compact(sdata)}")
            target.write_text("x = 2\n", encoding="utf-8")
            lst = self._run_pdc(
                ["recipes", "list", "--root", str(rec_proj), "--json"],
                cwd=base, timeout=20)
            ldata = json.loads(lst.get("stdout") or "{}")
            rows = ldata.get("recipes") or ldata.get("all") or []
            _need(ldata.get("ok") is True and ldata.get("stale") == 1
                  and any(str(r.get("status")) == "stale"
                          for r in rows if isinstance(r, dict)),
                  f"recipe stale detection failed: {_compact(ldata)}")
            verify = self._run_pdc(
                ["recipes", "verify", "enc-fix", "--root", str(rec_proj),
                 "--json"], cwd=base, timeout=20)
            vdata = json.loads(verify.get("stdout") or "{}")
            _need(vdata.get("ok") is True and vdata.get("status") == "active"
                  and int(vdata.get("version") or 0) >= 2,
                  f"recipe verify reactivation failed: {_compact(vdata)}")
            retire = self._run_pdc(
                ["recipes", "retire", "enc-fix", "--reason", "contradicted",
                 "--root", str(rec_proj), "--json"], cwd=base, timeout=20)
            rdata = json.loads(retire.get("stdout") or "{}")
            _need(rdata.get("ok") is True and rdata.get("status") == "retired",
                  f"recipe retire failed: {_compact(rdata)}")
            details.append("SIM rationale recipe promote/suggest/stale/verify/retire")

            # 5) Rule-to-Sensor promotion (fail-closed deterministic pytest).
            rule_proj = base / "rule-proj"
            (rule_proj / ".pedacito").mkdir(parents=True)
            (rule_proj / "src").mkdir()
            (rule_proj / "src" / "a.py").write_text(
                "def f():\n    try:\n        pass\n"
                "    except Exception:\n        pass\n", encoding="utf-8")
            (rule_proj / ".pedacito" / "rules.md").write_text(
                "- Never use bare except: handlers\n", encoding="utf-8")
            rl = self._run_pdc(
                ["rules", "list", "--root", str(rule_proj), "--json"],
                cwd=base, timeout=20)
            rld = json.loads(rl.get("stdout") or "{}")
            _need(rl.get("rc") == 0 and rld.get("candidates"),
                  f"rules list failed: {_compact(rld or rl.get('stderr'))}")
            prom = self._run_pdc(
                ["rules", "promote-sensor", "Never use bare except: handlers",
                 "--kind", "pytest", "--scope", "src",
                 "--root", str(rule_proj), "--json"], cwd=base, timeout=25)
            pd = json.loads(prom.get("stdout") or "{}")
            _need(prom.get("rc") == 0 and pd.get("ok") is True
                  and pd.get("kind") == "pytest",
                  f"rules promote-sensor failed: {_compact(prom.get('stderr') or pd)}")
            sid = str(pd.get("id") or "")
            _need(sid, "promoted sensor id missing")
            run_ok = self._run_pdc(
                ["rules", "run", sid, "--root", str(rule_proj), "--json"],
                cwd=base, timeout=45)
            rok = json.loads(run_ok.get("stdout") or "{}")
            _need(run_ok.get("rc") == 0 and rok.get("passed") is True,
                  f"promoted sensor did not pass compliant code: {_compact(rok)}")
            _write_text(rule_proj / "src" / "bad.py",
                        "def g():\n    try:\n        pass\n"
                        "    except:\n        pass\n")
            run_bad = self._run_pdc(
                ["rules", "run", sid, "--root", str(rule_proj), "--json"],
                cwd=base, timeout=45)
            rbad = json.loads(run_bad.get("stdout") or "{}")
            _need(run_bad.get("rc") != 0 and rbad.get("passed") is False,
                  f"promoted sensor did not fail closed: {_compact(rbad)}")
            details.append("Rule-to-Sensor pytest deterministic pass/fail-closed")

            # 6) Dry-run imports (preview, credential/grant refusal, rollback).
            imp_proj = base / "import-proj"
            imp_proj.mkdir()
            src_dir = base / "import-src"
            src_dir.mkdir()
            secret = "sk-test-DOES-NOT-LEAK-12345"
            (src_dir / "CLAUDE.md").write_text(
                "# imported\n- rule one\n- api_key = " + secret +
                "\nallow_shell = true\n", encoding="utf-8")
            (src_dir / "mcp.json").write_text(json.dumps({
                "mcpServers": {"github": {
                    "command": "npx", "args": ["-y", "server-github"]}}}),
                encoding="utf-8")
            dry = self._run_pdc(
                ["import", str(src_dir / "CLAUDE.md"), str(imp_proj),
                 "--dry-run", "--json"], cwd=base, timeout=25)
            dd = json.loads(dry.get("stdout") or "{}")
            _need(dry.get("rc") == 0 and dd.get("dry_run") is True
                  and bool(dd.get("refused_grants") or [])
                  and not (imp_proj / ".pedacito" / "instructions.md").exists(),
                  f"dry-run import preview wrong: {_compact(dd or dry.get('stderr'))}")
            mcp_dry = self._run_pdc(
                ["import", str(src_dir / "mcp.json"), str(imp_proj),
                 "--dry-run", "--json"], cwd=base, timeout=25)
            md = json.loads(mcp_dry.get("stdout") or "{}")
            _need(mcp_dry.get("rc") == 0 and md.get("dry_run") is True
                  and any(i.get("kind") == "mcp" for i in (md.get("items") or [])),
                  f"MCP dry-run preview missing: {_compact(md)}")
            apply = self._run_pdc(
                ["import", str(src_dir / "CLAUDE.md"), str(imp_proj),
                 "--apply", "--json"], cwd=base, timeout=25)
            ad = json.loads(apply.get("stdout") or "{}")
            _need(apply.get("rc") == 0 and ad.get("ok") is True
                  and ad.get("rollback_id"),
                  f"import apply failed: {_compact(ad or apply.get('stderr'))}")
            imported_file = imp_proj / ".pedacito" / "instructions.md"
            _need(imported_file.is_file(), "import apply wrote no instructions")
            text = imported_file.read_text(encoding="utf-8")
            _need(secret not in text and "allow_shell" not in text
                  and "rule one" in text,
                  "import apply leaked secret/grant or dropped content")
            rb = self._run_pdc(
                ["import", "--rollback", "--root", str(imp_proj), "--json"],
                cwd=base, timeout=25)
            rbd = json.loads(rb.get("stdout") or "{}")
            _need(rb.get("rc") == 0 and rbd.get("ok") is True
                  and not imported_file.exists(),
                  f"import rollback failed: {_compact(rbd or rb.get('stderr'))}")
            for p in imp_proj.rglob("*"):
                if p.is_file() and secret.encode() in p.read_bytes():
                    raise CaseFailure("import left secret bytes under project root")
            details.append("dry-run import preview + grant/secret refusal + rollback")
            return "; ".join(details)

        self._case("R12-01-eval-list", "R12 eval fixture listing", r12_eval_list)
        self._case("R12-02-config-upgrade", "R12 config --upgrade preserves unknown keys", r12_config_upgrade)
        self._case("R12-03-bundle", "R12 offline bundle create/verify+tamper", r12_bundle)
        self._case("R12-04-license", "R12 installed wheel AGPL license hygiene", r12_license)
        self._case("R12-05-legacy-config", "R12 legacy [profiles.default] migration load", r12_legacy_config)
        self._case("R12-06-updater", "R12 updater offline no-network honor", r12_updater)
        self._case("R12-07-recover-clean", "R12 clean recovery/artifact state", r12_recover_clean)
        self._case("R8-01-workflow", "R8-mock workflow validate/cycle reject", r8_workflow)
        self._case("R8-02-campaign", "R8-mock campaign plan/list/status/approve", r8_campaign)
        self._case("R14-01-concurrent", "R14 concurrent multi-client reads", r14_concurrent)
        self._case("R14-02-instances", "R14/R15 named instance isolation+cleanup", r14_instances)
        self._case("R15-01-churn", "R15 churn cycles + reset --dry-run", r15_churn)
        self._case("R5-098-loops", "R5-098 deterministic auto loop selection + visible rationale + override", r5_loops)
        self._case("R12-098-intel-bench", "R12-098 intelligence benchmark loopback fixture + consent/cap guard + sanitized exports", r12_intel_bench)
        self._case("R12-098-catalog", "R12-098 signed schema-v2 catalog lifecycle/adverse controls on read-only venv", r12_catalog)
        def r12_010_manifest_seal() -> str:
            """R12-010 manifest.json wheel-hash consistency seal."""
            candidates = [
                Path("/mnt/hdd/projects/reference/cross-version/dogfooding_reference/dogfood-regression-evidence/evidence.py"),
                Path(__file__).resolve().parents[3] / "reference" / "cross-version" / "dogfooding_reference" /
                "dogfood-regression-evidence" / "evidence.py",
            ]
            evidence_script = next((p for p in candidates if p.is_file()), None)
            if evidence_script is None:
                raise CaseFailure("evidence.py not found for R12-010 manifest seal")
            probe_code = r"""
import hashlib, json, os, shutil, subprocess, sys
from pathlib import Path

base = Path(sys.argv[1])
source = Path(sys.argv[2])
lib = base / "lib"
if lib.exists():
    shutil.rmtree(lib, ignore_errors=True)
lib.mkdir(parents=True)
script = lib / "evidence.py"
shutil.copy2(source, script)
script.chmod(0o700)
env = dict(os.environ)
env["PYTHONDONTWRITEBYTECODE"] = "1"

def run(*args, timeout=20):
    p = subprocess.run([sys.executable, str(script), *map(str, args)],
                       cwd=str(lib), env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    return p.returncode, p.stdout or "", p.stderr or ""

# synthetic wheel + venv dirs
wheel = lib / "pedacito-0.9.10-py3-none-any.whl"
wheel.write_bytes(b"lane synthetic wheel payload")
sha = hashlib.sha256(wheel.read_bytes()).hexdigest()
old_sha = "f" * 64
good_venv = lib / f"shared-venv-{sha[:12]}"
good_venv.mkdir()
bad_venv = lib / f"shared-venv-{old_sha[:12]}"
bad_venv.mkdir()
sdist = lib / "pedacito-0.9.10.tar.gz"
sdist.write_bytes(b"lane synthetic sdist payload")
sdist_sha = hashlib.sha256(sdist.read_bytes()).hexdigest()

rc, out, err = run("init", "0.9.10")
if rc != 0:
    print("RESULT=" + json.dumps({"ok": False, "stage": "init", "rc": rc,
                                  "err": (out + err)[-300:]}))
    raise SystemExit(0)
release = Path(out.strip().splitlines()[-1].strip())
rc, out, err = run("start", "0.9.10", "rounds", sha, "R12-010-manifest-seal")
if rc != 0:
    print("RESULT=" + json.dumps({"ok": False, "stage": "start", "rc": rc,
                                  "err": (out + err)[-300:]}))
    raise SystemExit(0)
run_dir = Path(out.strip().splitlines()[-1].strip())
(run_dir / "report.md").write_text("# synthetic manifest seal lane\n", encoding="utf-8")
(run_dir / "probe.json").write_text(json.dumps({"ok": True}) + "\n", encoding="utf-8")
rc, out, err = run("seal", run_dir)
seal_ok = rc == 0

clean_manifest = {
    "release": "v0.9.10",
    "version": "0.9.10",
    "branch": "dev/v0.9.10",
    "final_commit": "a" * 40,
    "wheel": {"filename": wheel.name, "sha256": sha, "path": str(wheel)},
    "sdist": {"filename": sdist.name, "sha256": sdist_sha, "path": str(sdist)},
    "generated_at": 1798500589.0,
    "shared_venv": str(good_venv),
    "qualification_wheel_sha256": sha,
    "evidence": {
        "final_wheel_sha256": sha,
        "stage_a": str(run_dir),
        "stage_b": str(run_dir),
        "stage_c": str(run_dir),
        "stage_d": str(run_dir),
        "stage_d_orchestrated": str(run_dir),
    },
}
manifest_targets = [
    lib / "manifest.json",
    release / "manifest.json",
    release / "rounds" / sha / "manifest.json",
]

def write_manifest(obj):
    text = json.dumps(obj, indent=2) + "\n"
    for p in manifest_targets:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass

def verify_targets():
    targets = [run_dir, release, manifest_targets[0]]
    res = {}
    for t in targets:
        rc, out, err = run("verify", t)
        res[str(t)] = (rc, (out + err)[-300:])
    return res

write_manifest(clean_manifest)
clean = verify_targets()
clean_run_ok = clean[str(run_dir)][0] == 0
clean_supported = [k for k, (rc, _) in clean.items() if rc == 0]

# shared_venv mismatch only
bad_shared = json.loads(json.dumps(clean_manifest))
bad_shared["shared_venv"] = str(bad_venv)
write_manifest(bad_shared)
mismatch_shared = verify_targets()
shared_fail = any(mismatch_shared[k][0] != 0 for k in clean_supported)

# evidence.final_wheel_sha256 mismatch only
bad_evidence = json.loads(json.dumps(clean_manifest))
bad_evidence["evidence"]["final_wheel_sha256"] = old_sha
write_manifest(bad_evidence)
mismatch_evidence = verify_targets()
evidence_fail = any(mismatch_evidence[k][0] != 0 for k in clean_supported)

# restore clean control and confirm still passes
write_manifest(clean_manifest)
clean2 = verify_targets()
clean2_ok = clean2[str(run_dir)][0] == 0 and all(
    clean2[k][0] == 0 for k in clean_supported)

ok = (seal_ok and clean_run_ok and bool(clean_supported)
      and shared_fail and evidence_fail and clean2_ok)
print("RESULT=" + json.dumps({
    "ok": bool(ok), "seal_ok": bool(seal_ok),
    "clean_run_ok": bool(clean_run_ok),
    "clean_supported": len(clean_supported),
    "shared_fail": bool(shared_fail),
    "evidence_fail": bool(evidence_fail),
    "clean2_ok": bool(clean2_ok),
    "clean_detail": {k: v[0] for k, v in clean.items()},
    "shared_detail": {k: v[0] for k, v in mismatch_shared.items()},
    "evidence_detail": {k: v[0] for k, v in mismatch_evidence.items()},
}))
"""
            base = self.lane_dir / "r12-010-manifest"
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
            data = self._probe(probe_code, base, args=[str(evidence_script)], timeout=45)
            for key in ("ok", "seal_ok", "clean_run_ok",
                        "shared_fail", "evidence_fail", "clean2_ok"):
                _need(data.get(key) is True,
                      f"R12-010 manifest seal check {key} failed: "
                      f"{_compact(data, 420)}")
            return ("manifest seal: shared_venv/final_wheel_sha256 mismatches fail closed; clean control passes")
        self._case("R12-010-manifest-seal", "R12-010 manifest.json shared_venv/final_wheel_sha256 match verification", r12_010_manifest_seal)
        self._case("R8-099-supervise", "R8-099 issue-to-PR, read-only Critic, Observe/Silence, SIM recipes, Rule-to-Sensor, dry-run imports", r8_099_supervise)

    def run(self) -> dict:
        try:
            if self.lane == "B1":
                self._b1()
            elif self.lane == "B2":
                self._b2()
            elif self.lane == "B3":
                self._b3()
            else:
                raise ValueError(f"unknown lane {self.lane!r}")
        finally:
            self.mock.close()
            self.ai_mock.close()
        ok = ((bool(self.cases) and all(c.get("ok") for c in self.cases))
              or (bool(self.case_filter) and not self.cases))
        return {
            "ok": ok,
            "stage": "lanes",
            "version": self.version,
            "wheel_sha256": self.wheel_sha256,
            "started_at": self.started_at,
            "duration_s": round(time.time() - self.started_at, 3),
            "timeout_s": self.timeout_s,
            "cases": self.cases,
            "first_failure": next((dict(c) for c in self.cases
                                   if not c.get("ok")), None),
            "stage_b_started": False,
        }


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True,
                               allow_nan=False) + "\n", encoding="utf-8")


def _run_worker_cli(args: argparse.Namespace) -> int:
    timeout_s = min(float(args.timeout_s or MAX_LANES_TIMEOUT_S),
                    MAX_LANES_TIMEOUT_S)
    worker = LaneWorker(args.worker, args.pdc, args.python,
                        args.scratch_root, timeout_s,
                        version=args.version or "",
                        wheel_sha256=args.wheel_sha256 or "",
                        case_filter=getattr(args, "case", "") or "")
    try:
        res = worker.run()
    except Exception as exc:  # noqa: BLE001
        res = {
            "ok": False, "stage": "lanes",
            "version": args.version or "",
            "wheel_sha256": args.wheel_sha256 or "",
            "started_at": worker.started_at,
            "duration_s": round(time.time() - worker.started_at, 3),
            "timeout_s": timeout_s,
            "cases": [{
                "id": f"{args.worker}-worker", "lane": args.worker,
                "title": f"{args.worker} worker crash", "ok": False,
                "elapsed_s": 0.0,
                "detail": _compact(f"{type(exc).__name__}: {exc}", 420),
            }],
            "first_failure": {"id": f"{args.worker}-worker",
                              "detail": _compact(str(exc), 420)},
            "stage_b_started": False,
        }
    if args.out:
        _write_json(Path(args.out), res)
    else:
        print(json.dumps(res, sort_keys=True, allow_nan=False))
    return 0 if res.get("ok") else 1


def run_lanes(pdc: str, python: str, scratch_root: str, *,
              timeout_s: float = MAX_LANES_TIMEOUT_S,
              out_dir: str | None = None,
              wheel_sha256: str = "", version: str = "",
              case_filter: str = "") -> dict:
    """Run B1/B2/B3 in parallel isolated worker processes (<=1080 s)."""
    started = time.time()
    started_mono = time.monotonic()
    timeout = min(max(1.0, float(timeout_s or MAX_LANES_TIMEOUT_S)),
                  MAX_LANES_TIMEOUT_S)
    deadline = started_mono + timeout
    root = Path(scratch_root).expanduser().resolve()
    out = (Path(out_dir).expanduser().resolve() if out_dir
           else root / "lanes-run")
    _mkdir_700(out)
    log_dir = out / "lane-logs"
    _mkdir_700(log_dir)
    script = Path(__file__).resolve()
    procs: dict[str, subprocess.Popen] = {}
    log_handles = []
    worker_started: dict[str, float] = {}
    worker_paths: dict[str, Path] = {}

    base_env = {k: v for k, v in os.environ.items()
                if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    base_env.update({
        "PYTHONNOUSERSITE": "1", "PYTHONSAFEPATH": "1",
        "PEDACITO_CHECK_FOR_UPDATES": "0",
    })

    try:
        for lane in LANES:
            lane_scratch = root / f"lanes-{lane}-{os.getpid()}-{int(started)}"
            _mkdir_700(lane_scratch)
            env = dict(base_env)
            env.update({
                "HOME": str(lane_scratch / "home"),
                "XDG_CONFIG_HOME": str(lane_scratch / "xdg-config"),
                "XDG_STATE_HOME": str(lane_scratch / "xdg-state"),
                "XDG_DATA_HOME": str(lane_scratch / "xdg-data"),
                "XDG_CACHE_HOME": str(lane_scratch / "xdg-cache"),
                "TMPDIR": str(lane_scratch / "tmp"),
                "ROUND_DIR": str(lane_scratch / "round"),
                "EVIDENCE_DIR": str(lane_scratch / "evidence"),
                "HTTP_PROXY": "http://127.0.0.1:9",
                "HTTPS_PROXY": "http://127.0.0.1:9",
                "ALL_PROXY": "http://127.0.0.1:9",
                "NO_PROXY": "127.0.0.1,localhost,::1",
            })
            for key in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME",
                        "XDG_DATA_HOME", "XDG_CACHE_HOME", "TMPDIR",
                        "ROUND_DIR", "EVIDENCE_DIR"):
                _mkdir_700(Path(env[key]))
            lane_out = out / f"lane-{lane}.json"
            worker_paths[lane] = lane_out
            log_path = log_dir / f"{lane}.log"
            fh = log_path.open("w", encoding="utf-8")
            log_handles.append(fh)
            cmd = [
                sys.executable, str(script),
                "--worker", lane,
                "--pdc", str(pdc),
                "--python", str(python),
                "--scratch-root", str(root),
                "--out", str(lane_out),
                "--timeout-s", f"{timeout:.1f}",
                "--version", str(version or ""),
                "--wheel-sha256", str(wheel_sha256 or ""),
            ]
            if case_filter:
                cmd += ["--case", str(case_filter)]
            worker_started[lane] = time.monotonic()
            procs[lane] = subprocess.Popen(
                cmd, cwd=str(lane_scratch), env=env,
                stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                start_new_session=True, close_fds=True)

        # Wait until all workers exit or the combined deadline expires.
        while any(p.poll() is None for p in procs.values()):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        timed_out = any(p.poll() is None for p in procs.values())
        if timed_out:
            for p in procs.values():
                _kill_proc(p, grace=2.0)
        for p in procs.values():
            try:
                p.wait(timeout=2)
            except Exception:
                pass
    finally:
        for fh in log_handles:
            try:
                fh.close()
            except Exception:
                pass

    lane_results: dict[str, dict] = {}
    all_cases: list[dict] = []
    lane_summaries: dict[str, dict] = {}
    for lane in LANES:
        path = worker_paths.get(lane)
        data: dict | None = None
        if path is not None and path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception as exc:
                data = None
                parse_err = f"lane {lane} results invalid JSON: {exc}"
            else:
                parse_err = ""
        else:
            parse_err = f"lane {lane} worker produced no results JSON"
        if data is None:
            rc = procs[lane].poll() if lane in procs else None
            rows = [{
                "id": f"{lane}-worker", "lane": lane,
                "title": f"Lane {lane} worker",
                "ok": False,
                "elapsed_s": round(time.monotonic() - worker_started.get(
                    lane, started_mono), 3),
                "detail": _compact(
                    parse_err + (f" (rc={rc}, timeout={timed_out})"
                                 if lane in procs else "")),
            }]
        else:
            rows = [dict(c) for c in data.get("cases") or []]
        lane_results[lane] = data or {"ok": False, "cases": rows}
        all_cases.extend(rows)
        ok_rows = [c for c in rows if c.get("ok")]
        filtered_empty = bool(case_filter) and data is not None and not rows
        lane_summaries[lane] = {
            "ok": True if filtered_empty else bool(
                data and data.get("ok") and rows
                and len(ok_rows) == len(rows)),
            "cases": len(rows),
            "passed": len(ok_rows),
            "elapsed_s": round(float((data or {}).get(
                "duration_s") or (time.monotonic() - worker_started.get(
                    lane, started_mono))), 3),
            "detail": ("no matching cases (filtered)" if filtered_empty else
                       "; ".join(
                           f"{r.get('id')}: {r.get('detail')}"
                           for r in rows if not r.get("ok"))[:420]
                       or "all checks passed"),
        }
    ok = bool(all_cases) and all(c.get("ok") for c in all_cases) \
        and all(v.get("ok") for v in lane_summaries.values())
    result = {
        "ok": bool(ok),
        "stage": "lanes",
        "version": version or "",
        "wheel_sha256": wheel_sha256 or "",
        "started_at": started,
        "duration_s": round(time.time() - started, 3),
        "timeout_s": timeout,
        "lanes": lane_summaries,
        "cases": all_cases,
        "first_failure": next((dict(c) for c in all_cases
                               if not c.get("ok")), None),
        "stage_b_started": False,
    }
    _write_json(out / "results-lanes.json", result)
    # Concise stdout summary table (visible even when run_lanes is called in
    # process by tests / pipelines).
    print("lane  ok    passed/cases  elapsed_s  detail")
    for lane in LANES:
        s = lane_summaries[lane]
        print(f"{lane}    {str(bool(s['ok'])):<5} "
              f"{s['passed']}/{s['cases']:<11} "
              f"{s['elapsed_s']:<10} {_compact(s['detail'], 160)}")
    print(f"lanes total: ok={bool(ok)} duration_s={result['duration_s']} "
          f"timeout_s={timeout}")
    return result


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    ap = argparse.ArgumentParser(
        description="WP-9707 Stage B parallel non-GPU lanes (B1/B2/B3)")
    ap.add_argument("--worker", choices=LANES,
                    help="internal: run one isolated lane worker")
    ap.add_argument("--pdc", required=True, help="installed pdc executable")
    ap.add_argument("--python", required=True, help="installed venv python")
    ap.add_argument("--scratch-root", required=True, help="disk-backed scratch dir")
    ap.add_argument("--out", default=None, help="worker results JSON path")
    ap.add_argument("--timeout-s", type=float, default=MAX_LANES_TIMEOUT_S,
                    help="combined timeout seconds (capped at 1080)")
    ap.add_argument("--version", default="", help="candidate version label")
    ap.add_argument("--wheel-sha256", default="", help="candidate wheel SHA-256")
    ap.add_argument("--case", default="",
                    help="fast subset: only run case IDs containing this substring")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = ap.parse_args([str(a) for a in raw_argv])
    if args.worker:
        return _run_worker_cli(args)
    out_dir = args.out
    res = run_lanes(args.pdc, args.python, args.scratch_root,
                    timeout_s=args.timeout_s, out_dir=out_dir,
                    wheel_sha256=args.wheel_sha256, version=args.version,
                    case_filter=args.case or "")
    print(json.dumps(res, sort_keys=True, allow_nan=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
