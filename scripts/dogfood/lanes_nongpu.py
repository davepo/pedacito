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
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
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
                 wheel_sha256: str = "") -> None:
        self.lane = lane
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

        self._case("R6-01-redteam", "R6 deterministic injection corpus", r6_redteam)
        self._case("R6-02-redaction", "R6 local path/secret debug-report redaction", r6_redaction)
        self._case("R6-03-artifacts", "R6 artifacts audit secret detection", r6_artifacts)
        self._case("R6-04-safe-mode", "R6 safe-mode tool boundary", r6_safe_tools)
        self._case("R7-01-usage-refusal", "R7 absent ledger refuses honestly", r7_usage_refusal)
        self._case("R7-02-cutover-status", "R7 cutover status zero inference", r7_cutover_status)
        self._case("R7-03-cutover-guard", "R7 cutover owner-only guards", r7_cutover_guard)
        self._case("R7-04-context-budget", "R7 context + resolved budget", r7_context_budget)
        self._case("R7-05-rate-limit", "R7 loopback 429 bounded retry", r7_rate_limit)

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
        ok = bool(self.cases) and all(c.get("ok") for c in self.cases)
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
                        wheel_sha256=args.wheel_sha256 or "")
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
              wheel_sha256: str = "", version: str = "") -> dict:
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
        lane_summaries[lane] = {
            "ok": bool(data and data.get("ok") and rows
                       and len(ok_rows) == len(rows)),
            "cases": len(rows),
            "passed": len(ok_rows),
            "elapsed_s": round(float((data or {}).get(
                "duration_s") or (time.monotonic() - worker_started.get(
                    lane, started_mono))), 3),
            "detail": "; ".join(
                f"{r.get('id')}: {r.get('detail')}"
                for r in rows if not r.get("ok"))[:420] or "all checks passed",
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
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = ap.parse_args([str(a) for a in raw_argv])
    if args.worker:
        return _run_worker_cli(args)
    out_dir = args.out
    res = run_lanes(args.pdc, args.python, args.scratch_root,
                    timeout_s=args.timeout_s, out_dir=out_dir,
                    wheel_sha256=args.wheel_sha256, version=args.version)
    print(json.dumps(res, sort_keys=True, allow_nan=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
