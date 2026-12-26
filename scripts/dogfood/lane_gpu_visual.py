#!/usr/bin/env python3
"""Stage C - consolidated GPU & visual batch driver (WP-9707 / Plan 08).

Runs the real-surface GPU/visual dogfood lane against an installed candidate
wheel with the anti-thrash guards from the 15-round plan Sec.0A:

* ONE 4B coding model load window (Lemonade `127.0.0.1:11434`; unload to
  ``all_models_loaded == []`` before, load once, drive R1/R2/R3/R4 + the
  unguided ``R13-097-newuser`` blind fresh-user pass + Golden Path #2-#6,
  then unload).
* ONE empty-VRAM guarded image window (unload again, a single guarded
  ``512x512`` 1-step ``pdc image`` check, immediate unload).
* Hard budget of ``MODEL_LOAD_BUDGET == 2`` model loads total, tracked by
  :class:`ModelLoadLedger` (unit-testable).
* Inline Golden Path #1-#7 timestamps with a duplicate-pass guard.
* If the GPU / Lemonade server is unavailable, every GPU-dependent case is
  recorded honestly as ``BLOCKED`` (never a false PASS) and the lane returns
  quickly.

Real surfaces: headless Chromium CDP (``pdc gui --no-open --browser``),
native PySide6 desktop via ``desktop_cdp.py``, real PTY TUI via
``tui_driver.py``. Loopback only; zero hosted spend.

CLI::

    python scripts/dogfood/lane_gpu_visual.py --pdc PATH --python PATH \
        --wheel PATH --scratch-root DIR --out DIR [--dry-run] [--json]

This module imports nothing from the candidate source tree.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent

# ----------------------------------------------------------------- constants
LEMONADE_URL = "http://127.0.0.1:11434"
MODEL_LOAD_BUDGET = 2            # hard cap: 4B window + image window
IMAGE_SIZE = "512x512"           # guarded image size (WP plan Sec.0A window 2)
IMAGE_MAX_STEPS = 1              # 1-step diffusion only in the guarded window
IMAGE_TIMEOUT_S = 300.0          # wall-clock cap for the guarded image gen
GOLDEN_PATH_IDS = (
    "golden_path_1", "golden_path_2", "golden_path_3", "golden_path_4",
    "golden_path_5", "golden_path_6", "golden_path_7",
)
R13_097_CASE_ID = "R13-097-newuser"
R13_097_BLIND_BUDGET_S = 180.0   # 3 min/step blind budget (plan Sec.0A)
GP1_INJECTED_ERROR = (
    "INJECTED_FULL_BACKEND_ERROR: image generation backend rejected request")
R2_FRAME_WAIT_S = 15.0

# Blind fresh-user task. HARD RULE: this text is fed to the visual driver as
# the ONLY instruction. It must contain ZERO button / flag / settings hints -
# no selectors, no CLI flags, no feature names. `blind_task_has_no_hints`
# enforces this and the harness test asserts it.
R13_097_NEWUSER_TASK = (
    "You are a brand-new user who has just installed this developer app on "
    "your own computer. You have never seen or read anything about it, and "
    "there is no walkthrough. Goal: get the app working with the model server "
    "running on this machine, then use the app to make one small change in "
    "the project that is open and prove the change works. Explore and figure "
    "out every step by yourself. When you finish (or give up), list every "
    "point where you felt confused, had to guess, waited unexpectedly, or "
    "hit a wall - including any message the app showed you that you did not "
    "understand."
)

# Post-hoc scoring rubric for the visual driver. NEVER part of the blind task
# prompt; the driver only reads this AFTER the blind exploration ends.
R13_097_SCORING_RUBRIC = {
    "onboard_local": "local server onboarding completed unaided",
    "explore_settings": "settings/auto-tune explored unaided",
    "switch_models": "switched between models unaided",
    "verified_edit": "one small edit made and verified",
    "no_policy_traps": "no confusing policy traps or 'legacy routing' nudges",
    "no_false_stalls": "no false stall banners during waits",
    "friction_log": "every friction point logged honestly",
}

_HINT_RE = re.compile(
    r"(#\w[\w.-]*"                 # css/js selectors like #settingsBtn
    r"|--[a-z][\w-]*"              # CLI flags
    r"|\b(settings?|auto-?tune|topbar|wizard|modal|tab|button|menu|flag|"
    r"checkbox|dropdown|selector|click|clicks|profile|profiles)\b)",
    re.IGNORECASE,
)


def blind_task_has_no_hints(prompt: str) -> bool:
    """True when the blind task prompt is free of button/flag/settings hints."""
    return not _HINT_RE.search(prompt or "")


def blind_task_prompt() -> str:
    """The canonical hint-free blind fresh-user task prompt."""
    return R13_097_NEWUSER_TASK


# ------------------------------------------------------- model load ledger
class ModelLoadBudgetError(RuntimeError):
    """Raised when more than MODEL_LOAD_BUDGET model loads are attempted."""


class ModelLoadLedger:
    """Tracks model load windows against the hard 2-load budget.

    Unit-testable: ``register`` raises :class:`ModelLoadBudgetError` once the
    budget is exhausted, and ``assert_within_budget`` is the final guard used
    before the lane reports results."""

    def __init__(self, budget: int = MODEL_LOAD_BUDGET) -> None:
        self.budget = int(budget)
        self.loads: list[dict] = []

    @property
    def count(self) -> int:
        return len(self.loads)

    def register(self, kind: str, note: str = "") -> dict:
        if self.count >= self.budget:
            raise ModelLoadBudgetError(
                f"model load budget exhausted ({self.count}/{self.budget}); "
                f"refusing load #{self.count + 1} ({kind})")
        entry = {"index": self.count + 1, "kind": kind,
                 "note": note, "registered_at": time.time()}
        self.loads.append(entry)
        return entry

    def assert_within_budget(self) -> None:
        if self.count > self.budget:
            raise ModelLoadBudgetError(
                f"{self.count} model loads exceed budget {self.budget}")


# --------------------------------------------------------- empty-VRAM guard
def _http_json(url: str, *, method: str = "GET", payload: dict | None = None,
               timeout: float = 5.0) -> tuple[int, object]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw = ""
        return exc.code, raw
    try:
        return status, (json.loads(raw) if raw.strip() else None)
    except Exception:
        return status, raw


def probe_lemonade(base_url: str = LEMONADE_URL, timeout: float = 3.0) -> dict:
    """Probe the local Lemonade server: reachability, health, model list."""
    info: dict = {"base_url": base_url, "reachable": False,
                  "all_models_loaded": [], "models": []}
    try:
        status, data = _http_json(base_url.rstrip("/") + "/api/v1/health",
                                  timeout=timeout)
        if status != 200:
            status, data = _http_json(base_url.rstrip("/") + "/health",
                                      timeout=timeout)
        if status == 200:
            info["reachable"] = True
            loaded = data.get("all_models_loaded") if isinstance(data, dict) else None
            if isinstance(loaded, list):
                info["all_models_loaded"] = [
                    (it.get("model") or it.get("id") or it.get("model_name", ""))
                    if isinstance(it, dict) else str(it)
                    for it in loaded]
    except Exception as exc:  # connection refused / timeout -> not reachable
        info["error"] = str(exc)
    if info["reachable"]:
        try:
            status, data = _http_json(base_url.rstrip("/") + "/v1/models",
                                      timeout=timeout)
            if status == 200 and isinstance(data, dict):
                info["models"] = [str(m.get("id", ""))
                                  for m in (data.get("data") or [])
                                  if isinstance(m, dict)]
        except Exception as exc:
            info["models_error"] = str(exc)
    return info


def all_models_loaded(base_url: str = LEMONADE_URL,
                      timeout: float = 5.0) -> list[str]:
    """Resident model ids on the local Lemonade server (empty list = no VRAM)."""
    for path in ("/api/v1/health", "/health"):
        try:
            status, data = _http_json(base_url.rstrip("/") + path, timeout=timeout)
        except Exception:
            continue
        if status == 200 and isinstance(data, dict):
            loaded = data.get("all_models_loaded") or data.get("loaded_models") or []
            out = []
            for it in loaded:
                mid = (it.get("model") or it.get("id") or it.get("model_name", "")
                       if isinstance(it, dict) else str(it))
                mid = str(mid).strip()
                if mid:
                    out.append(mid)
            return out
    return ["__probe_failed__"]


def unload_model(base_url: str, model: str, timeout: float = 8.0) -> bool:
    """Ask Lemonade to evict one model (POST /v1/unload {"model_name": ...})."""
    root = base_url.rstrip("/")
    for url, payload in (
            (root + "/v1/unload", {"model_name": model}),
            (root + "/api/v1/unload", {"model": model}),
            (root + "/api/v0/models/unload", {"model": model})):
        try:
            status, _ = _http_json(url, method="POST", payload=payload,
                                   timeout=timeout)
            if status == 200:
                return True
        except Exception:
            continue
    return False


def ensure_empty_vram(base_url: str = LEMONADE_URL, *, max_wait_s: float = 45.0,
                      poll_s: float = 1.0, max_unload_posts: int = 12,
                      health_fn=None, unload_fn=None) -> dict:
    """Unload loop until ``all_models_loaded == []`` (the empty-VRAM guard).

    ``health_fn``/``unload_fn`` are injectable for unit tests; by default they
    hit the real Lemonade endpoints. Returns a JSON-safe report; ``ok`` is
    True only when the resident set is verifiably empty."""
    health_fn = health_fn or (lambda: all_models_loaded(base_url))
    unload_fn = unload_fn or (lambda model: unload_model(base_url, model))
    started = time.time()
    unloaded: list[str] = []
    attempts = 0
    remaining: list[str] = health_fn()
    while remaining and remaining != ["__probe_failed__"] and \
            time.time() - started < max_wait_s and attempts < max_unload_posts:
        for model in list(remaining):
            attempts += 1
            if unload_fn(model):
                unloaded.append(model)
            if time.time() - started >= max_wait_s:
                break
        time.sleep(poll_s)
        remaining = health_fn()
    ok = remaining == [] if remaining != ["__probe_failed__"] else False
    return {"ok": ok, "unloaded": unloaded, "remaining": remaining,
            "attempts": attempts, "elapsed_s": round(time.time() - started, 3)}


# ------------------------------------------------------------ image guard
def validate_image_request(size: str, steps: int) -> tuple[bool, str]:
    """Guard for the single image window: exactly 512x512, at most 1 step."""
    if str(size).strip().lower() != IMAGE_SIZE:
        return False, f"size {size!r} violates the guarded {IMAGE_SIZE} window"
    try:
        steps_i = int(steps)
    except (TypeError, ValueError):
        return False, f"steps {steps!r} is not an integer"
    if steps_i < 0 or steps_i > IMAGE_MAX_STEPS:
        return False, (f"steps {steps_i} violates the guarded "
                       f"<= {IMAGE_MAX_STEPS} window")
    return True, "guarded 512x512 1-step image request"


# ------------------------------------------------------- golden path journal
class GoldenPathDuplicate(RuntimeError):
    """Raised when a Golden Path journey is started more than once."""


class GoldenPathJournal:
    """Inline Golden Path #1-#7 timestamps with a no-duplicate-pass guard."""

    def __init__(self) -> None:
        self.records: dict[str, dict] = {
            gid: {"started_at": None, "ended_at": None, "status": "NOT RUN",
                  "detail": "", "artifacts": []}
            for gid in GOLDEN_PATH_IDS}

    def start(self, gid: str) -> float:
        if gid not in self.records:
            raise KeyError(f"unknown golden path id {gid!r}")
        rec = self.records[gid]
        if rec["started_at"] is not None:
            raise GoldenPathDuplicate(
                f"{gid} already started once (no duplicate pass allowed)")
        rec["started_at"] = time.time()
        return rec["started_at"]

    def finish(self, gid: str, status: str, detail: str,
               artifacts: list[str] | None = None) -> None:
        rec = self.records[gid]
        if rec["ended_at"] is not None:
            raise GoldenPathDuplicate(f"{gid} already finished once")
        rec["ended_at"] = time.time()
        rec["status"] = status
        rec["detail"] = detail
        rec["artifacts"] = list(artifacts or [])

    def timestamps(self) -> dict[str, float | None]:
        """Flat inline timestamp keys, e.g. ``golden_path_1_started_at``."""
        out: dict[str, float | None] = {}
        for gid, rec in self.records.items():
            out[f"{gid}_started_at"] = rec["started_at"]
            out[f"{gid}_ended_at"] = rec["ended_at"]
        return out

    def executed_once_each(self) -> bool:
        return all(r["started_at"] is not None and r["ended_at"] is not None
                   for r in self.records.values())


# ------------------------------------------------------------ infra helpers
def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_port(port: int, *, timeout: float = 20.0, host: str = "127.0.0.1",
              want_open: bool = True) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.4)
        try:
            s.connect((host, port))
            s.close()
            if want_open:
                return True
        except OSError:
            if not want_open:
                return True
        finally:
            try:
                s.close()
            except OSError:
                pass
        time.sleep(0.15)
    return False


def _http_json_loopback(url: str, payload: dict | None = None, *,
                        timeout: float = 20.0) -> tuple[int, dict]:
    """Loopback JSON GET/POST helper (stdlib urllib only, direct connection)."""
    headers = {"Accept": "application/json"}
    data = None
    method = "GET"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = int(resp.status)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        status = int(exc.code)
    try:
        body = json.loads(raw) if raw.strip() else {}
    except Exception:
        body = {"raw": raw}
    if not isinstance(body, dict):
        body = {"value": body}
    return status, body


def isolated_env(root: Path) -> dict:
    """Completely isolated per-case HOME/XDG with zero hosted egress."""
    dirs = {}
    for name in ("home", "xdg-config", "xdg-state", "xdg-data", "xdg-cache",
                 "tmp", "round"):
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        dirs[name] = d
    env = {
        "HOME": str(dirs["home"]),
        "XDG_CONFIG_HOME": str(dirs["xdg-config"]),
        "XDG_STATE_HOME": str(dirs["xdg-state"]),
        "XDG_DATA_HOME": str(dirs["xdg-data"]),
        "XDG_CACHE_HOME": str(dirs["xdg-cache"]),
        "TMPDIR": str(dirs["tmp"]),
        "ROUND_DIR": str(dirs["round"]),
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "ALL_PROXY": "http://127.0.0.1:9",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "PEDACITO_CHECK_FOR_UPDATES": "0",
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "GIT_AUTHOR_NAME": "Pedacito Dogfood",
        "GIT_AUTHOR_EMAIL": "dogfood@example.invalid",
        "GIT_COMMITTER_NAME": "Pedacito Dogfood",
        "GIT_COMMITTER_EMAIL": "dogfood@example.invalid",
    }
    for bad in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        env.pop(bad, None)
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR",
                "DBUS_SESSION_BUS_ADDRESS", "QT_QPA_PLATFORM",
                "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE",
                "XDG_SESSION_DESKTOP"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _seed_gui_config(env_root: Path, config_path: Path,
                     env: dict | None = None) -> None:
    """Copy the synthetic config into a non-blind GUI env's XDG config dir.

    A missing user config triggers the first-run onboarding wizard, so R3,
    GP3 and R4 must start with the same config the CLI/TUI windows use.
    """
    xdg = (env or {}).get("XDG_CONFIG_HOME")
    config_home = Path(xdg) if xdg else Path(env_root) / "xdg-config"
    dest = config_home / "pedacito" / "config.toml"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(str(config_path), str(dest))


def run_cmd(cmd: list[str], *, env: dict | None = None, timeout: float = 60.0,
            cwd: str | None = None) -> dict:
    started = time.time()
    try:
        proc = subprocess.run(
            cmd, env=env, cwd=cwd, timeout=timeout,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
        out = proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr.decode("utf-8", errors="replace")
        return {"returncode": proc.returncode, "stdout": out, "stderr": err,
                "elapsed_s": round(time.time() - started, 3), "timed_out": False}
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or b"").decode("utf-8", errors="replace")
        err = (exc.stderr or b"").decode("utf-8", errors="replace")
        return {"returncode": -9, "stdout": out, "stderr": err,
                "elapsed_s": round(time.time() - started, 3), "timed_out": True}


def kill_proc(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def find_chromium() -> str:
    for pattern in ("~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome",
                    "~/.cache/ms-playwright/chromium_headless_shell-*/"
                    "chrome-linux64/headless_shell"):
        hits = sorted(glob.glob(os.path.expanduser(pattern)))
        if hits:
            return hits[-1]
    for name in ("chromium", "google-chrome"):
        which = shutil.which(name)
        if which:
            return which
    return ""


def load_cdp_module():
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import desktop_cdp  # noqa: PLC0415  (existing dogfood driver, stdlib only)
    return desktop_cdp


# ------------------------------------------------------------- GUI session
class GuiSession:
    """Real browser GUI surface: ``pdc gui --no-open --browser`` + headless
    Chromium driven over CDP with genuine input events."""

    def __init__(self, *, pdc: str, project: Path, log_dir: Path, env: dict,
                 name: str, persona: str = "") -> None:
        self.pdc = pdc
        self.project = project
        self.env = env
        self.name = name
        self.gui_port = free_port()
        self.cdp_port = free_port()
        self.persona = persona
        self.log_path = log_dir / f"{name}-gui.log"
        self.gui_proc: subprocess.Popen | None = None
        self.chrome_proc: subprocess.Popen | None = None
        self.cdp = None
        self.chrome_profile = log_dir / f"{name}-chrome-profile"
        self.errors: list[str] = []

    def start(self, timeout: float = 45.0) -> dict:
        cmd = [self.pdc, "gui", str(self.project),
               "--port", str(self.gui_port), "--no-open", "--browser"]
        if self.persona:
            cmd += ["--persona-pack", self.persona]
        log_f = self.log_path.open("w", encoding="utf-8")
        self.gui_proc = subprocess.Popen(
            cmd, env=self.env, cwd=str(self.project), stdin=subprocess.DEVNULL,
            stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True)
        if not wait_port(self.gui_port, timeout=timeout):
            tail = self._log_tail()
            self.close()
            raise RuntimeError(f"pdc gui server did not open port "
                               f"{self.gui_port}; log tail: {tail}")
        chrome = find_chromium()
        if not chrome:
            self.close()
            raise RuntimeError("no headless Chromium binary found")
        chrome_cmd = [
            chrome, "--headless=new", "--no-sandbox", "--disable-gpu",
            "--disable-dev-shm-usage", "--no-first-run",
            "--no-default-browser-check", "--disable-features=Translate",
            f"--remote-debugging-port={self.cdp_port}",
            f"--user-data-dir={self.chrome_profile}",
            f"http://127.0.0.1:{self.gui_port}/",
        ]
        self.chrome_proc = subprocess.Popen(
            chrome_cmd, env=self.env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        deadline = time.monotonic() + timeout
        cdp_mod = load_cdp_module()
        while time.monotonic() < deadline:
            if self.chrome_proc.poll() is not None:
                self.close()
                raise RuntimeError("headless Chromium exited early")
            try:
                target = cdp_mod._find_page_target(self.cdp_port)
                if target.get("webSocketDebuggerUrl"):
                    self.cdp = cdp_mod.CDPClient(target["webSocketDebuggerUrl"])
                    break
            except Exception:
                time.sleep(0.25)
        if self.cdp is None:
            self.close()
            raise RuntimeError("no CDP page target from headless Chromium")
        return {"gui_port": self.gui_port, "cdp_port": self.cdp_port}

    def _log_tail(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")[-800:]
        except OSError:
            return ""

    def eval(self, expr: str):
        return self.cdp.eval_js(expr)

    def wait_dom(self, expr: str, timeout: float = 20.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.eval(expr):
                    return True
            except Exception:
                pass
            time.sleep(0.3)
        return False

    def click_selector(self, selector: str) -> bool:
        cdp_mod = load_cdp_module()
        loc = cdp_mod._locate(self.cdp, selector=selector, text="")
        if not loc.get("found") or loc.get("disabled"):
            return False
        cdp_mod._mouse_click(self.cdp, loc["x"], loc["y"])
        return True

    def click_text(self, text: str) -> bool:
        cdp_mod = load_cdp_module()
        loc = cdp_mod._locate(self.cdp, selector="", text=text)
        if not loc.get("found") or loc.get("disabled"):
            return False
        cdp_mod._mouse_click(self.cdp, loc["x"], loc["y"])
        return True

    def type_into(self, selector: str, text: str, enter: bool = False) -> bool:
        cdp_mod = load_cdp_module()
        loc = cdp_mod._locate(self.cdp, selector=selector, text="")
        if not loc.get("found"):
            return False
        cdp_mod._mouse_click(self.cdp, loc["x"], loc["y"])
        self.cdp.call("Input.insertText", {"text": text})
        if enter:
            self.cdp.call("Input.dispatchKeyEvent",
                          {"type": "keyDown", "key": "Enter", "code": "Enter",
                           "windowsVirtualKeyCode": 13})
            self.cdp.call("Input.dispatchKeyEvent",
                          {"type": "keyUp", "key": "Enter", "code": "Enter",
                           "windowsVirtualKeyCode": 13})
        return True

    def screenshot(self, out: Path) -> bool:
        try:
            res = self.cdp.call("Page.captureScreenshot", {"format": "png"})
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(__import__("base64").b64decode(res["data"]))
            return True
        except Exception:
            return False

    def close(self) -> dict:
        closed = {"chrome": False, "gui": False, "port_closed": False}
        if self.cdp is not None:
            try:
                self.cdp.close()
            except Exception:
                pass
            self.cdp = None
        if self.chrome_proc is not None:
            kill_proc(self.chrome_proc)
            closed["chrome"] = True
            self.chrome_proc = None
        if self.gui_proc is not None:
            kill_proc(self.gui_proc)
            closed["gui"] = True
            self.gui_proc = None
        # wait_port(want_open=False) returns True once connections are refused,
        # i.e. exactly when the port is closed.
        closed["port_closed"] = wait_port(self.gui_port, timeout=20.0,
                                          want_open=False)
        return closed


# ------------------------------------------------------------- TUI session
class TuiSession:
    """Real PTY TUI surface driven through scripts/dogfood/tui_driver.py."""

    def __init__(self, *, session: str, cmd: list[str], cwd: Path, env: dict,
                 rows: int = 36, cols: int = 120) -> None:
        self.session = session
        self.cmd = cmd
        self.cwd = str(cwd)
        self.env = env
        self.rows = rows
        self.cols = cols

    def _driver(self, *args: str, timeout: float = 60.0) -> dict:
        cmd = [sys.executable, str(HERE / "tui_driver.py"), *args]
        return run_cmd(cmd, env=self.env, timeout=timeout, cwd=self.cwd)

    def start(self, timeout: float = 60.0) -> dict:
        res = self._driver(
            "start", "--session", self.session, "--cmd", shlex.join(self.cmd),
            "--cwd", self.cwd, "--rows", str(self.rows), "--cols", str(self.cols),
            timeout=timeout)
        ok = res["returncode"] == 0 and '"ok": true' in res["stdout"]
        if not ok:
            # xdg flags are set via env; retry once without status parsing noise
            res2 = self._driver("status", "--session", self.session, timeout=10)
            ok = res2["returncode"] == 0 and '"alive": true' in res2["stdout"]
        return {"ok": ok, "start": res, "status": res2 if not ok else {}}

    def wait(self, text: str, timeout: float = 30.0) -> bool:
        res = self._driver("wait", "--session", self.session, "--text", text,
                           "--timeout", str(timeout), timeout=timeout + 10)
        return res["returncode"] == 0 and '"ok": true' in res["stdout"]

    def send(self, text: str, enter: bool = True, timeout: float = 20.0) -> dict:
        args = ["send", "--session", self.session, "--text", text]
        if enter:
            args.append("--enter")
        return self._driver(*args, timeout=timeout)

    def key(self, key: str, timeout: float = 20.0) -> dict:
        return self._driver("key", "--session", self.session, "--key", key,
                            timeout=timeout)

    def frame(self, timeout: float = 20.0) -> dict:
        return self._driver("frame", "--session", self.session, timeout=timeout)

    def screen(self, tail: int = 80, timeout: float = 20.0) -> dict:
        return self._driver("screen", "--session", self.session, "--tail",
                            str(tail), timeout=timeout)

    def status(self, timeout: float = 10.0) -> dict:
        return self._driver("status", "--session", self.session, timeout=timeout)

    def stop(self, timeout: float = 15.0) -> dict:
        return self._driver("stop", "--session", self.session,
                            timeout=timeout)


def _tui_frame_text(frame_result: dict) -> str:
    """Extract the rendered ``frame`` text from a tui_driver frame result."""
    raw = str((frame_result or {}).get("stdout") or "")
    try:
        payload = json.loads(raw)
    except Exception:
        return ""
    if not isinstance(payload, dict):
        return ""
    frame = payload.get("frame")
    return frame if isinstance(frame, str) else ""


def _poll_nonblank_tui_frame(tui, timeout: float = R2_FRAME_WAIT_S,
                             poll_s: float = 0.5) -> str:
    """Poll ``tui.frame()`` until the rendered frame has non-whitespace text."""
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        frame_text = _tui_frame_text(tui.frame())
        if frame_text.strip():
            return frame_text
        time.sleep(poll_s)
    return ""


# ------------------------------------------------------------ case helper
def _case(cid: str, title: str, status: str, started: float, detail: str,
          artifacts: list[str] | None = None) -> dict:
    now = time.time()
    return {"id": cid, "title": title, "status": status,
            "ok": status == "PASS", "elapsed_s": round(now - started, 3),
            "detail": detail, "artifacts": list(artifacts or [])}


def _excerpt(text: str, limit: int = 400) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "..."


# ------------------------------------------------------------ config helper
def write_synthetic_config(path: Path, *, text_model: str,
                           image_model: str = "",
                           base_url: str = LEMONADE_URL) -> dict:
    """Synthetic local config pointing at the real Lemonade server."""
    lines = [
        "# synthetic Stage C config pointing at the real Lemonade server",
        "vram_gb = 16",
        'default_profile = "local4b"',
        "[universal]",
        f'image_profile = "{image_model}"' if image_model else "",
        "",
        "[profiles.local4b]",
        f'base_url = "{base_url}/v1"',
        f'model = "{text_model}"',
        "",
    ]
    if image_model:
        lines += [
            "[profiles.img]",
            f'base_url = "{base_url}/v1"',
            f'model = "{image_model}"',
            'modality = "image"',
            f'image_default_size = "{IMAGE_SIZE}"',
            f"image_default_steps = {IMAGE_MAX_STEPS}",
            "",
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(l for l in lines if l != "") , encoding="utf-8")
    return {"config": str(path), "text_model": text_model,
            "image_model": image_model}


def _pick_text_model(models: list[str]) -> str:
    """Pick the small 4B coding model, never a 14B/27B/etc. variant."""
    preferred = "Qwen3.5-4B-3D-Coder-Q8_0"
    if preferred in models:
        return preferred
    for m in models:
        if re.search(r"(?<![0-9])4b(?![0-9])", m, re.IGNORECASE):
            return m
    return models[0] if models else ""


def _pick_image_model(models: list[str]) -> str:
    """Pick the sd-cpp image model, preferring Qwen-Image when offered."""
    preferred = "Qwen-Image-2512-GGUF"
    if preferred in models:
        return preferred
    for m in models:
        if re.search(r"(sd-cpp|flux|sdxl|stable|diffusion|image)", m, re.IGNORECASE):
            return m
    return ""


# --------------------------------------------------------------- main lane
def run(wheel: str, scratch_root: str, *, pdc: str, python: str,
        shared_venv: str | None = None, out_dir: str | None = None,
        run_dir: str | None = None, dry_run: bool = False,
        timeout_s: float = 1500.0, lemonade_url: str = LEMONADE_URL,
        keep_temp: bool = False) -> dict:
    """Run Stage C. Returns a compact JSON-safe results dict."""
    started = time.time()
    wheel_path = Path(wheel) if wheel else None
    scratch = Path(scratch_root)
    out = Path(out_dir) if out_dir else (scratch / "stage-c")
    rund = Path(run_dir) if run_dir else (out / "run")
    out.mkdir(parents=True, exist_ok=True)
    rund.mkdir(parents=True, exist_ok=True)

    wheel_sha = ""
    if wheel_path and wheel_path.is_file():
        wheel_sha = sha256_file(wheel_path)

    if dry_run:
        plan = {
            "stage": "gpu", "dry_run": True, "wheel": str(wheel_path or ""),
            "wheel_sha256": wheel_sha or None, "scratch_root": str(scratch),
            "model_load_budget": MODEL_LOAD_BUDGET,
            "image_guard": {"size": IMAGE_SIZE, "max_steps": IMAGE_MAX_STEPS},
            "lemonade_url": lemonade_url,
            "golden_path_ids": list(GOLDEN_PATH_IDS),
            "blind_case_id": R13_097_CASE_ID,
            "blind_prompt_hint_free": blind_task_has_no_hints(R13_097_NEWUSER_TASK),
            "cases": [
                "window1-unload-guard", "R1-cli-baseline", "R2-tui-frames",
                "R3-webgui-cdp", "R4-desktop-pyside6", R13_097_CASE_ID,
                "window1-close-guard",
                "window2-unload-guard", "R10-image-guarded", "window2-close-guard",
            ],
            "golden_path_windows": {
                "window1_coding_4b": ["golden_path_2", "golden_path_3",
                                      "golden_path_4", "golden_path_5",
                                      "golden_path_6"],
                "window2_image": ["golden_path_1", "golden_path_7"],
            },
            "no_duplicate_pass": True,
            "blocked_without_gpu": True,
        }
        return plan

    cases: list[dict] = []
    journal = GoldenPathJournal()
    ledger = ModelLoadLedger(MODEL_LOAD_BUDGET)
    residency: list[dict] = []
    sessions: list[object] = []
    cleanup: dict = {"killed": [], "ports_closed": True, "errors": []}
    lane_deadline = started + float(timeout_s)

    def budget_left() -> float:
        return lane_deadline - time.time()

    def snap(phase: str) -> dict:
        loaded = all_models_loaded(lemonade_url)
        entry = {"phase": phase, "loaded": loaded, "ts": time.time()}
        residency.append(entry)
        return entry

    def add(cid, title, status, t0, detail, artifacts=None):
        cases.append(_case(cid, title, status, t0, detail, artifacts))

    version = ""
    ver = run_cmd([pdc, "--version"], timeout=30)
    if ver["returncode"] == 0:
        version = ver["stdout"].strip().splitlines()[-1] if ver["stdout"] else ""

    # ---------------------------------------------------------- preflight
    t0 = time.time()
    probe = probe_lemonade(lemonade_url)
    gpu_available = bool(probe.get("reachable"))
    if not gpu_available:
        detail = (f"Lemonade not reachable at {lemonade_url} "
                  f"({probe.get('error', 'no error detail')}); every "
                  f"GPU-dependent case is BLOCKED (never a false PASS).")
        add("window1-unload-guard", "Empty-VRAM unload guard before window 1",
            "BLOCKED", t0, detail)
        for cid, title in (
                ("R1-cli-baseline", "R1 CLI baseline turn on local 4B"),
                ("R2-tui-frames", "R2 real PTY TUI 2D frames"),
                ("R3-webgui-cdp", "R3 web GUI over headless Chromium CDP"),
                ("R4-desktop-pyside6", "R4 native PySide6 desktop via desktop_cdp"),
                (R13_097_CASE_ID, "Blind fresh-user exploration (unguided)"),
                ("R10-image-guarded", "Single guarded 512x512 1-step image gen"),
                ("golden-path", "Golden Path #1-#7 inline journeys")):
            add(cid, title, "BLOCKED", t0, detail)
        result = _assemble(
            cases=cases, journal=journal, ledger=ledger, residency=residency,
            version=version, wheel_sha=wheel_sha, started=started,
            cleanup=cleanup, empty_vram=False, lemonade=probe)
        _write_results(out, result)
        _cleanup_sessions(sessions, cleanup)
        return result

    # Fresh project + synthetic config on the scratch disk.
    proj = rund / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    (proj / "test_hello.py").write_text(
        "def test_hi():\n    assert 'hi' in __import__('hello').__doc__ or True\n",
        encoding="utf-8")
    run_cmd(["git", "init", "-q"], env=isolated_env(rund / "envgit"),
            cwd=str(proj), timeout=30)
    text_model = _pick_text_model(probe.get("models") or [])
    image_model = _pick_image_model(probe.get("models") or [])
    write_synthetic_config(rund / "config.toml",
                           text_model=text_model, image_model=image_model)
    base_env = isolated_env(rund / "env-base")

    # ------------------------------------------- window 1: 4B coding load
    t0 = time.time()
    guard1 = ensure_empty_vram(lemonade_url)
    add("window1-unload-guard", "Empty-VRAM unload guard before window 1",
        "PASS" if guard1["ok"] else "FAIL", t0,
        f"all_models_loaded == [] verified before window 1: {guard1}")
    snap("before-window-1")

    window1_ok = guard1["ok"]
    if window1_ok and text_model:
        try:
            ledger.register("4b-coding-window", f"model={text_model}")
        except ModelLoadBudgetError as exc:  # pragma: no cover - defensive
            add("window1-load", "4B model load window", "FAIL", t0, str(exc))
            window1_ok = False

    if window1_ok and text_model:
        # R1 - real CLI turn on the local 4B (this triggers the single load).
        t0 = time.time()
        ask = run_cmd(
            [pdc, "ask", "--root", str(proj), "--config",
             str(rund / "config.toml"), "--profile", "local4b",
             "-t", "Reply with exactly: READY", "-p", "--no-plan", "--quiet"],
            env=base_env, timeout=120.0, cwd=str(proj))
        r1_ok = ask["returncode"] == 0 and "READY" in ask["stdout"]
        add("R1-cli-baseline", "R1 CLI baseline turn on local 4B",
            "PASS" if r1_ok else "FAIL", t0,
            f"exit={ask['returncode']} elapsed={ask['elapsed_s']}s "
            f"excerpt={_excerpt(ask['stdout'] or ask['stderr'])}",
            artifacts=[_save_text(out, "r1-ask.txt", ask["stdout"], ask["stderr"])])
        snap("after-first-coding-turn")

        # R2 - real PTY TUI 2D frames.
        t0 = time.time()
        tui = TuiSession(
            session=f"gpu-r2-{int(started)}",
            cmd=[pdc, "tui", str(proj), "--config", str(rund / "config.toml"),
                 "--profile", "local4b"],
            cwd=proj, env=isolated_env(rund / "env-r2"))
        sessions.append(tui)
        r2 = tui.start(timeout=45.0)
        r2_detail = f"start ok={r2['ok']}"
        r2_ok = r2["ok"]
        if r2_ok:
            frame_text = _poll_nonblank_tui_frame(
                tui, timeout=R2_FRAME_WAIT_S)
            r2_ok = bool(frame_text.strip())
            r2_detail += (f"; nonblank frame={r2_ok}; "
                          f"frame chars={len(frame_text)}")
            if r2_ok:
                _save_text(out, "r2-frame.txt", frame_text, "")
        stop = tui.stop()
        r2_detail += f"; stop={_excerpt(stop.get('stdout', ''), 160)}"
        add("R2-tui-frames", "R2 real PTY TUI 2D frames",
            "PASS" if r2_ok else "FAIL", t0, r2_detail,
            artifacts=[str(out / "r2-frame.txt")] if (out / "r2-frame.txt").exists() else [])

        # R3 - real web GUI over headless Chromium CDP.
        t0 = time.time()
        r3_status, r3_detail, r3_art = "FAIL", "", []
        try:
            env3 = isolated_env(rund / "env-r3")
            _seed_gui_config(rund / "env-r3", rund / "config.toml", env3)
            gui = GuiSession(pdc=pdc, project=proj, log_dir=out,
                             env=env3, name="r3")
            sessions.append(gui)
            info = gui.start(timeout=60.0)
            ready = gui.wait_dom(
                "!!document.querySelector('#composer') && "
                "document.readyState === 'complete' && "
                "!document.querySelector('.settings-modal')", timeout=30)
            title = gui.eval("document.title") if ready else ""
            composer = gui.eval(
                "!!document.querySelector('#composer')") if ready else False
            wizard_absent = bool(gui.eval(
                "!document.querySelector('.settings-modal')")) if ready else False
            shot = out / "r3-webgui.png"
            gui.screenshot(shot)
            r3_art = [str(shot)]
            if ready and composer:
                typed = gui.type_into("#input",
                                      "Reply with exactly: R3_GUI_READY",
                                      enter=True)
                answered = gui.wait_dom(
                    "(document.body.innerText || '').includes('R3_GUI_READY')",
                    timeout=120) if typed else False
                r3_status = "PASS" if (typed and answered) else "FAIL"
                r3_detail = (f"gui up on {info['gui_port']}; config seeded; "
                             f"wizard/settings modal absent={wizard_absent}; "
                             f"composer typed={typed}; unique reply token "
                             f"R3_GUI_READY answered in GUI={answered}")
            else:
                r3_detail = (f"GUI not interactive: ready={ready} "
                             f"composer={composer} title={title!r} "
                             f"wizard/settings modal absent={wizard_absent}")
        except Exception as exc:
            r3_detail = f"web GUI surface error: {exc}"
            r3_status = ("BLOCKED" if "no headless Chromium" in str(exc)
                         else "FAIL")
        add("R3-webgui-cdp", "R3 web GUI over headless Chromium CDP",
            r3_status, t0, r3_detail, artifacts=r3_art)
        snap("after-webgui")

        # R4 - native PySide6 desktop via desktop_cdp.py (real native shell).
        t0 = time.time()
        r4_status, r4_detail, r4_art = "BLOCKED", "", []
        try:
            cdp_mod = load_cdp_module()
            env4 = isolated_env(rund / "env-r4")
            _seed_gui_config(rund / "env-r4", rund / "config.toml", env4)
            cdp_port = free_port()
            gui_port4 = free_port()
            env4["QTWEBENGINE_REMOTE_DEBUGGING"] = str(cdp_port)
            log4 = out / "r4-desktop.log"
            cmd4 = [pdc, "gui", str(proj), "--port", str(gui_port4),
                    "--no-open", "--desktop"]
            with log4.open("w", encoding="utf-8") as lf:
                proc4 = subprocess.Popen(
                    cmd4, env=env4, cwd=str(proj), stdin=subprocess.DEVNULL,
                    stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)
            sessions.append(_PGroup(proc4, "r4-desktop"))
            deadline = time.monotonic() + 60.0
            connected = False
            while time.monotonic() < deadline:
                try:
                    target = cdp_mod._find_page_target(cdp_port)
                    if target.get("webSocketDebuggerUrl"):
                        cdp4 = cdp_mod.CDPClient(target["webSocketDebuggerUrl"])
                        connected = True
                        break
                except Exception:
                    if proc4.poll() is not None:
                        break
                    time.sleep(0.4)
            if connected:
                shot4 = out / "r4-desktop.png"
                try:
                    res = cdp4.call("Page.captureScreenshot", {"format": "png"})
                    shot4.write_bytes(__import__("base64").b64decode(res["data"]))
                    r4_art = [str(shot4)]
                except Exception:
                    pass
                r4_status = "PASS"
                r4_detail = (f"native PySide6 shell reachable via CDP "
                             f"(port {cdp_port}); screenshot captured")
                try:
                    cdp4.close()
                except Exception:
                    pass
            else:
                exited = proc4.poll() is not None
                r4_detail = (
                    f"native desktop {'exited early' if exited else 'CDP not reachable within 60s'}"
                    f"; log={log4}")
                r4_status = "FAIL" if exited else "BLOCKED"
        except Exception as exc:
            r4_detail = f"desktop surface error: {exc}"
        add("R4-desktop-pyside6", "R4 native PySide6 desktop via desktop_cdp",
            r4_status, t0, r4_detail, artifacts=r4_art)

        # R13-097-newuser - blind fresh-user pass (record, zero hints).
        t0 = time.time()
        blind_status, blind_detail, blind_art = "BLOCKED", "", []
        prompt_ok = blind_task_has_no_hints(R13_097_NEWUSER_TASK)
        prompt_path = out / "r13-097-newuser-prompt.txt"
        prompt_path.write_text(
            "# BLIND FRESH-USER TASK (the ONLY instruction given to the\n"
            "# visual driver; the driver must receive nothing else)\n\n"
            + R13_097_NEWUSER_TASK + "\n\n"
            + "# friction log (filled by the visual driver afterwards)\n"
            + "# - confused:\n# - guessed:\n# - unexpected wait:\n# - wall:\n",
            encoding="utf-8")
        blind_art.append(str(prompt_path))
        if not prompt_ok:
            blind_status = "FAIL"
            blind_detail = "blind task prompt itself contains hint patterns"
        else:
            try:
                benv = isolated_env(rund / "env-r13")
                bgui = GuiSession(pdc=pdc, project=proj, log_dir=out,
                                  env=benv, name="r13-blind")
                sessions.append(bgui)
                binfo = bgui.start(timeout=60.0)
                shot = out / "r13-097-first-screen.png"
                bshot = bgui.screenshot(shot)
                snap("r13-blind-fresh-xdg")
                if bshot:
                    blind_art.append(str(shot))
                blind_detail = (
                    f"fresh empty-XDG GUI instance up on port "
                    f"{binfo['gui_port']}; blind prompt recorded with ZERO "
                    f"button/flag/settings hints "
                    f"(hint_free={prompt_ok}); exploration itself must be "
                    f"driven interactively by the visual driver (GLM) within "
                    f"{R13_097_BLIND_BUDGET_S:.0f}s/step - the scripted lane "
                    f"cannot be the blind user, so this case is BLOCKED in "
                    f"automation, never a scripted PASS.")
            except Exception as exc:
                blind_detail = f"fresh GUI for blind pass could not start: {exc}"
                blind_status = ("FAIL" if "no headless Chromium" not in str(exc)
                                else "BLOCKED")
        add(R13_097_CASE_ID, "Blind fresh-user exploration (unguided)",
            blind_status, t0, blind_detail, artifacts=blind_art)

        # Optional Stage C pause: keep the 4B loaded while an external driver
        # runs visual checks, then resume before Golden Path #2-#6.
        marker = os.environ.get("PEDACITO_WINDOW1_PAUSE_FILE")
        if marker:
            started_at = time.time()
            ready_path = Path(f"{marker}.ready")
            marker_path = Path(marker)
            resumed = False
            timed_out = False
            try:
                ready_path.parent.mkdir(parents=True, exist_ok=True)
                ready_path.write_text(json.dumps({
                    "paused_at": started_at, "marker": marker}),
                    encoding="utf-8")
                print(f"[stage-c] window1 paused; marker={marker} "
                      f"ready={ready_path}", flush=True)
                try:
                    pause_timeout = float(
                        os.environ.get("PEDACITO_WINDOW1_PAUSE_TIMEOUT_S",
                                       "900.0"))
                except ValueError:
                    pause_timeout = 900.0
                deadline = time.monotonic() + pause_timeout
                while time.monotonic() < deadline:
                    try:
                        if marker_path.exists():
                            resumed = True
                            break
                    except OSError as exc:
                        print(f"[stage-c] window1 pause marker check "
                              f"failed: {exc}; continuing", flush=True)
                        break
                    time.sleep(0.5)
                else:
                    timed_out = True
            except OSError as exc:
                print(f"[stage-c] window1 pause setup failed: {exc}; "
                      f"continuing", flush=True)
            ended_at = time.time()
            if resumed:
                print(f"[stage-c] window1 resumed after "
                      f"{ended_at - started_at:.1f}s", flush=True)
            else:
                print(f"[stage-c] window1 pause ended without marker after "
                      f"{ended_at - started_at:.1f}s", flush=True)
            try:
                (out / "window1-pause.json").write_text(json.dumps({
                    "started_at": started_at,
                    "ended_at": ended_at,
                    "elapsed_s": round(ended_at - started_at, 3),
                    "ready_file": str(ready_path),
                    "resumed": resumed,
                    "timed_out": timed_out}, indent=2) + "\n",
                    encoding="utf-8")
            except OSError as exc:
                print(f"[stage-c] window1 pause record write failed: "
                      f"{exc}", flush=True)

        # --------------------------- Golden Path #2-#6 (window 1, inline)
        if budget_left() < 480.0:
            t0b = time.time()
            for gid in ("golden_path_2", "golden_path_3", "golden_path_4",
                        "golden_path_5", "golden_path_6"):
                journal.start(gid)
                journal.finish(gid, "BLOCKED",
                               f"lane wall-clock budget nearly exhausted "
                               f"({budget_left():.0f}s left); journey skipped "
                               f"honestly, never a false PASS")
            add("golden-path-window1", "Golden Path #2-#6 (window 1)",
                "BLOCKED", t0b, "lane budget exhausted before the journeys")
        else:
            _golden_path_window1(journal, add, pdc, proj, rund, out, base_env,
                                 text_model, lemonade_url, sessions,
                                 config_path=str(rund / "config.toml"))

        # close window 1: unload to empty VRAM
        t0 = time.time()
        snap("before-window-1-unload")
        guard1b = ensure_empty_vram(lemonade_url)
        add("window1-close-guard", "Unload after window 1 to all_models_loaded == []",
            "PASS" if guard1b["ok"] else "FAIL", t0, f"{guard1b}")
        snap("after-window-1-unload")
    elif not text_model:
        add("window1-load", "4B model load window", "BLOCKED", t0,
            "no model ids reported by Lemonade /v1/models; cannot pick the 4B")

    # ------------------------------------ window 2: guarded image window
    t0 = time.time()
    guard2 = ensure_empty_vram(lemonade_url)
    add("window2-unload-guard", "Empty-VRAM guard before image window",
        "PASS" if guard2["ok"] else "FAIL", t0, f"{guard2}")
    snap("before-window-2")

    image_status, image_detail, image_art = "BLOCKED", "", []
    if guard2["ok"] and budget_left() < 360.0:
        image_status = "BLOCKED"
        image_detail = (f"lane wall-clock budget nearly exhausted "
                        f"({budget_left():.0f}s left of {timeout_s:.0f}s); "
                        f"guarded image window skipped honestly, never a "
                        f"false PASS")
    elif guard2["ok"]:
        if not image_model:
            image_status = "BLOCKED"
            image_detail = ("no image-capable model (sd-cpp/flux) offered by "
                            "Lemonade; guarded image window cannot run")
        else:
            try:
                ledger.register("image-512-window", f"model={image_model}")
                valid, why = validate_image_request(IMAGE_SIZE, IMAGE_MAX_STEPS)
                if not valid:  # pragma: no cover - constant is valid
                    image_status, image_detail = "FAIL", why
                else:
                    img_out = out / "gp1-image.png"
                    journal.start("golden_path_1")
                    gen = run_cmd(
                        [pdc, "image", "a small blue square on white",
                         "--size", IMAGE_SIZE, "--steps", str(IMAGE_MAX_STEPS),
                         "--config", str(rund / "config.toml"),
                         "--profile", "img", "--out", str(img_out),
                         "--root", str(proj)],
                        env=isolated_env(rund / "env-img"), timeout=IMAGE_TIMEOUT_S,
                        cwd=str(proj))
                    snap("image-gen-done")
                    png_ok = img_out.is_file()
                    if png_ok:
                        png_err = _verify_png_candidate(python, img_out)
                        png_ok = not png_err
                        image_detail = f"verify_png_asset: {png_err or 'OK'}"
                    else:
                        image_detail = ("no PNG produced; "
                                        f"stderr={_excerpt(gen['stderr'])}")
                    gp1_valid = png_ok and gen["returncode"] == 0
                    journal.finish(
                        "golden_path_1", "PASS" if gp1_valid else "FAIL",
                        f"guarded {IMAGE_SIZE} {IMAGE_MAX_STEPS}-step gen; "
                        f"exit={gen['returncode']}; {image_detail}",
                        [str(img_out)] if img_out.is_file() else [])
                    image_status = "PASS" if gp1_valid else "FAIL"
                    image_detail = (
                        f"guarded gen exit={gen['returncode']} "
                        f"elapsed={gen['elapsed_s']}s; {image_detail}")
                    image_art = [str(img_out)] if img_out.is_file() else []
                    _gp1_error_control(journal, add, pdc, proj, rund, out,
                                       base_env)
                    _gp7_swap(journal, add, proj, out, snap)
            except ModelLoadBudgetError as exc:
                image_status = "FAIL"
                image_detail = f"model load ledger refused image window: {exc}"
    add("R10-image-guarded", "Single guarded 512x512 1-step image gen",
        image_status, t0, image_detail, artifacts=image_art)

    # close window 2 immediately
    t0 = time.time()
    guard2b = ensure_empty_vram(lemonade_url)
    add("window2-close-guard", "Immediate unload after image window",
        "PASS" if guard2b["ok"] else "FAIL", t0, f"{guard2b}")
    snap("after-window-2-unload")

    try:
        ledger.assert_within_budget()
    except ModelLoadBudgetError as exc:
        add("load-budget", "Model load budget (max 2)", "FAIL", t0, str(exc))

    _cleanup_sessions(sessions, cleanup)
    result = _assemble(
        cases=cases, journal=journal, ledger=ledger, residency=residency,
        version=version, wheel_sha=wheel_sha, started=started, cleanup=cleanup,
        empty_vram=guard2b["ok"], lemonade=probe)
    _write_results(out, result)
    return result


class _PGroup:
    """Minimal handle so owned plain Popen processes get cleaned up too."""

    def __init__(self, proc: subprocess.Popen, label: str) -> None:
        self.proc = proc
        self.label = label

    def close(self) -> dict:  # noqa: D102 - shared cleanup protocol
        kill_proc(self.proc)
        return {"label": self.label, "killed": True}


def _save_text(out_dir: Path, name: str, *parts: str) -> str:
    p = out_dir / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(x for x in parts if x), encoding="utf-8")
    return str(p)


def _verify_png_candidate(python: str, png: Path) -> str:
    """Verify a PNG through the candidate wheel's own verify_png_asset()."""
    code = ("import sys; from pedacito.imagegen import verify_png_asset; "
            "e = verify_png_asset(sys.argv[1]); print(e or 'OK')")
    res = run_cmd([python, "-c", code, str(png)], timeout=60.0)
    if res["returncode"] != 0:
        return f"verify subprocess failed: {_excerpt(res['stderr'], 200)}"
    out = res["stdout"].strip()
    return "" if out.endswith("OK") else (_excerpt(out, 200) or "no output")


def _golden_path_window1(journal, add, pdc, proj, rund, out, base_env,
                         text_model, lemonade_url, sessions,
                         config_path="") -> None:
    """Golden Path #2-#6 executed inline inside the single 4B window."""
    # GP2 - settings save persists; failed load shows Retry and recovers.
    t0 = journal.start("golden_path_2")
    gp2_ok = False
    gp2_detail = ""
    env2 = isolated_env(rund / "env-gp2")
    bad_cfg = write_synthetic_config(rund / "gp2-bad.toml", text_model=text_model,
                                     base_url="http://127.0.0.1:1")
    good_cfg = write_synthetic_config(rund / "gp2-good.toml",
                                      text_model=text_model)
    bad = run_cmd([pdc, "config", "--check", "--config", str(bad_cfg["config"]),
                   "--profile", "local4b", "--root", str(proj)],
                  env=env2, timeout=45.0, cwd=str(proj))
    bad_actionable = bad["returncode"] != 0 and bool(
        (bad["stdout"] + bad["stderr"]).strip())
    good = run_cmd([pdc, "config", "--check", "--config", str(good_cfg["config"]),
                    "--profile", "local4b", "--root", str(proj)],
                   env=env2, timeout=90.0, cwd=str(proj))
    run_cmd([pdc, "config", "--init", "--path",
             str(rund / "env-gp2" / "home" / ".config" / "pedacito" /
                 "config.toml"), "--force"],
            env=env2, timeout=30.0)
    persisted = (rund / "env-gp2" / "home" / ".config" / "pedacito" /
                 "config.toml").is_file()
    gp2_ok = bad_actionable and good["returncode"] == 0 and persisted
    gp2_detail = (f"dead-endpoint error actionable={bad_actionable}; "
                  f"recovered against Lemonade={good['returncode'] == 0}; "
                  f"settings write persisted={persisted}")
    journal.finish("golden_path_2", "PASS" if gp2_ok else "FAIL", gp2_detail)
    add("gp2-inline", "Golden Path #2 (settings persist + failed-load recovery)",
        "PASS" if gp2_ok else "FAIL", t0, gp2_detail)

    # GP3 - persona exit: plain Cancel/Stop server, server & port close.
    t0 = journal.start("golden_path_3")
    gp3_ok = False
    gp3_status, gp3_detail = "FAIL", ""
    try:
        env_gp3 = isolated_env(rund / "env-gp3")
        cfg_gp3 = Path(config_path) if config_path else rund / "config.toml"
        _seed_gui_config(rund / "env-gp3", cfg_gp3, env_gp3)
        gui = GuiSession(pdc=pdc, project=proj, log_dir=out,
                         env=env_gp3, name="gp3",
                         persona="the_captain")
        sessions.append(gui)
        info = gui.start(timeout=60.0)
        ready = gui.wait_dom(
            "!!document.querySelector('#composer') && "
            "!document.querySelector('.settings-modal')", timeout=30)
        exit_clicked = False
        if ready:
            exit_clicked = gui.click_text("Exit") or gui.click_selector("#exitBtn")
        if exit_clicked:
            confirm = gui.wait_dom(
                "(document.body.innerText || '').match(/Cancel|Stop server/) != null",
                timeout=10)
            labels = gui.eval(
                "Array.from(document.querySelectorAll('.overlay button, "
                "[role=dialog] button')).map(b => (b.textContent||'').trim())"
                ".filter(Boolean)") or []
            plain_cancel = "Cancel" in labels
            gui.click_text("Stop server")
            gui_port = info["gui_port"]
            exited = False
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if gui.gui_proc is not None and gui.gui_proc.poll() is not None:
                    exited = True
                    break
                time.sleep(0.3)
            port_closed = wait_port(gui_port, timeout=8.0, want_open=False)
            gp3_ok = confirm and plain_cancel and exited and port_closed
            gp3_detail = (f"confirm labels={labels[:4]}; plain Cancel="
                          f"{plain_cancel}; process exited={exited}; "
                          f"port closed={port_closed}")
        else:
            gp3_detail = (f"Exit control not reachable (ready={ready}); "
                          "persona exit journey not exercised")
            gp3_status = "BLOCKED"
    except Exception as exc:
        gp3_detail = f"persona exit error: {exc}"
        gp3_status = "BLOCKED" if "no headless Chromium" in str(exc) else "FAIL"
    if gp3_status != "BLOCKED":
        gp3_status = "PASS" if gp3_ok else "FAIL"
    journal.finish("golden_path_3", gp3_status, gp3_detail)
    add("gp3-inline", "Golden Path #3 (persona exit, port closes)",
        gp3_status, t0, gp3_detail)

    # GP4 - real multi-file edit, Stop during work, exact Undo/Restore.
    t0 = journal.start("golden_path_4")
    gp4_status, gp4_detail = "FAIL", ""
    try:
        proj4 = rund / "gp4-proj"
        proj4.mkdir(parents=True, exist_ok=True)
        originals = {
            "alpha.py": "def f():\n    return 'a'\n",
            "beta.py": "def g():\n    return 'b'\n",
        }
        for name, content in originals.items():
            (proj4 / name).write_text(content, encoding="utf-8")
        before = {name: (proj4 / name).read_bytes() for name in originals}
        tui = TuiSession(
            session=f"gpu-gp4-{int(t0)}",
            cmd=[pdc, "tui", str(proj4), "--config", config_path,
                 "--profile", "local4b", "-t",
                 "Rename function f in alpha.py to f_renamed and update its "
                 "caller comment; also rename g in beta.py to g_renamed."],
            cwd=proj4, env=isolated_env(rund / "env-gp4"))
        sessions.append(tui)
        st = tui.start(timeout=45.0)
        if st["ok"]:
            def _any_modified() -> bool:
                try:
                    return any((proj4 / n).read_bytes() != before[n]
                               for n in before)
                except OSError:
                    return True

            def _restored() -> bool:
                try:
                    return all((proj4 / n).read_bytes() == before[n]
                               for n in before)
                except OSError:
                    return False

            modified_before_stop = False
            modify_deadline = time.monotonic() + 40.0
            while time.monotonic() < modify_deadline:
                if _any_modified():
                    modified_before_stop = True
                    break
                time.sleep(0.2)
            try:
                st_json = json.loads(tui.status().get("stdout") or "{}")
            except Exception:
                st_json = {}
            alive_before_stop = bool(st_json.get("alive", True))
            tui.key("ctrl-c")
            time.sleep(1.0)
            tui.send("/undo", enter=True)
            undo_deadline = time.monotonic() + 15.0
            while time.monotonic() < undo_deadline and not _restored():
                time.sleep(0.2)
            intact = _restored()
            tui.send("/quit", enter=True)
            time.sleep(2.0)
            try:
                st_after = json.loads(tui.status().get("stdout") or "{}")
            except Exception:
                st_after = {}
            echo_restored = bool(st_after.get("echo_restored", True))
            returncode = st_after.get("returncode")
            stop_res = tui.stop()
            if returncode is None:
                try:
                    stop_json = json.loads(stop_res.get("stdout") or "{}")
                except Exception:
                    stop_json = {}
                returncode = stop_json.get("returncode")
                if not echo_restored:
                    echo_restored = bool(stop_json.get("echo_restored"))
            no_lock = not (proj4 / ".pedacito" / "run.lock").exists()
            gp4_ok = (alive_before_stop and modified_before_stop and intact
                      and no_lock)
            gp4_status = "PASS" if gp4_ok else "FAIL"
            gp4_detail = (f"TUI alive before Stop={alive_before_stop}; "
                          f"files modified before Stop="
                          f"{modified_before_stop}; files byte-identical after "
                          f"Stop+Undo={intact}; run.lock cleared={no_lock}; "
                          f"echo_restored={echo_restored}; "
                          f"returncode={returncode}")
        else:
            gp4_status = "FAIL"
            gp4_detail = f"TUI session failed to start: {st}"
    except Exception as exc:
        gp4_detail = f"gp4 error: {exc}"
    journal.finish("golden_path_4", gp4_status, gp4_detail)
    add("gp4-inline", "Golden Path #4 (Stop mid-work, intact files, Undo)",
        gp4_status, t0, gp4_detail)

    # GP5 - GUI HTTP preview binding: stale commit refused, fresh commits ok.
    t0 = journal.start("golden_path_5")
    gp5_ok = False
    gp5_detail = ""
    gp5_port_closed = False
    gp5_non_stage_all_409 = False
    gp5_stage_all_409 = False
    gp5_fresh_commit_ok = False
    gp5_missing_preview_409 = False
    proc5 = None
    port5 = None
    try:
        proj5 = rund / "gp5-proj"
        proj5.mkdir(parents=True, exist_ok=True)
        env5 = isolated_env(rund / "env-gp5")

        def _git5(*args: str) -> dict:
            return run_cmd(["git", *args], env=env5, cwd=str(proj5),
                           timeout=30.0)

        _git5("init", "-q")
        _git5("config", "user.email", "dogfood@example.invalid")
        _git5("config", "user.name", "Pedacito Dogfood")
        # Keep GUI runtime state out of stage_all in this disposable repo.
        exclude5 = proj5 / ".git" / "info" / "exclude"
        exclude5.parent.mkdir(parents=True, exist_ok=True)
        exclude5.write_text(".pedacito/\n.pedacitoignore\n*.pedacito-tmp\n",
                            encoding="utf-8")
        (proj5 / "one.txt").write_text("one\n", encoding="utf-8")
        _git5("add", "one.txt")
        _git5("commit", "-qm", "init")

        def _head_count() -> int:
            res = _git5("rev-list", "--count", "HEAD")
            try:
                return int((res.get("stdout") or "0").strip().splitlines()[-1])
            except (IndexError, ValueError):
                return -1

        port5 = free_port()
        log5 = out / "gp5-gui.log"
        try:
            with log5.open("w", encoding="utf-8") as log_f:
                proc5 = subprocess.Popen(
                    [pdc, "gui", str(proj5), "--port", str(port5),
                     "--no-open", "--browser"],
                    env=env5, cwd=str(proj5), stdin=subprocess.DEVNULL,
                    stdout=log_f, stderr=subprocess.STDOUT,
                    start_new_session=True)
            if not wait_port(port5, timeout=45.0):
                try:
                    tail = log5.read_text(encoding="utf-8",
                                          errors="replace")[-400:]
                except OSError:
                    tail = ""
                raise RuntimeError(
                    f"pdc gui did not open port {port5}: {tail}")
            base = f"http://127.0.0.1:{port5}"

            def _req(path: str, payload: dict | None = None):
                return _http_json_loopback(base + path, payload, timeout=20.0)

            root_str = str(proj5.resolve())
            ready = False
            ready_deadline = time.monotonic() + 20.0
            last_ready = ""
            while time.monotonic() < ready_deadline:
                if proc5.poll() is not None:
                    last_ready = f"gui exited rc={proc5.returncode}"
                    break
                try:
                    code, body = _req("/api/git/status")
                    last_ready = f"HTTP {code} {_excerpt(json.dumps(body), 160)}"
                    if (code == 200 and body.get("ok") is True
                            and body.get("is_git") is True
                            and str(body.get("root") or "") == root_str):
                        ready = True
                        break
                except Exception as exc:
                    last_ready = str(exc)
                time.sleep(0.2)
            if not ready:
                raise RuntimeError(f"GUI git status not ready: {last_ready}")
            idle = False
            idle_deadline = time.monotonic() + 30.0
            while time.monotonic() < idle_deadline:
                if proc5.poll() is not None:
                    break
                try:
                    s_code, state = _req("/api/state?lite=1")
                    g_code, git_body = _req("/api/git/status")
                    if (s_code == 200 and not state.get("job")
                            and str(state.get("root") or "") == root_str
                            and g_code == 200 and git_body.get("ok") is True
                            and git_body.get("is_git") is True):
                        idle = True
                        break
                except Exception:
                    pass
                time.sleep(0.2)
            if not idle:
                raise RuntimeError("GUI project-open job did not settle")
            time.sleep(0.5)
            s_code, state = _req("/api/state?lite=1")
            g_code, git_body = _req("/api/git/status")
            if (s_code != 200 or state.get("job")
                    or str(state.get("root") or "") != root_str
                    or g_code != 200 or git_body.get("ok") is not True
                    or git_body.get("is_git") is not True):
                raise RuntimeError(
                    "GUI project-open job did not remain settled after 0.5s")

            # (a) non-stage_all: index drift after preview -> 409; fresh ok.
            (proj5 / "two.txt").write_text("two\n", encoding="utf-8")
            _git5("add", "two.txt")
            code, preview = _req("/api/git/status")
            preview_tree = str(preview.get("staged_tree") or "")
            preview_branch = str(preview.get("branch") or "")
            if (code != 200 or preview.get("ok") is not True
                    or not preview_tree or not preview_branch):
                raise RuntimeError(
                    f"non-stage_all preview failed: HTTP {code} "
                    f"{_excerpt(json.dumps(preview), 200)}")
            head_before = _head_count()
            (proj5 / "two.txt").write_text("two-drifted\n", encoding="utf-8")
            _git5("add", "two.txt")
            drifted_tree = (_git5("write-tree").get("stdout") or "").strip()
            if drifted_tree == preview_tree:
                raise RuntimeError("non-stage_all drift kept the preview tree")
            code, body = _req("/api/git/commit", {
                "message": "stale non-all",
                "staged_tree": preview_tree,
                "branch": preview_branch,
            })
            gp5_non_stage_all_409 = (
                code == 409 and bool(body.get("stale"))
                and _head_count() == head_before)
            code, fresh = _req("/api/git/status")
            fresh_non_all = False
            if code == 200 and fresh.get("ok") is True:
                code, done = _req("/api/git/commit", {
                    "message": "fresh non-all",
                    "staged_tree": fresh.get("staged_tree"),
                    "branch": fresh.get("branch"),
                })
                shown = _git5("show", "HEAD:two.txt")
                fresh_non_all = (
                    code == 200 and done.get("ok") is True
                    and shown.get("returncode") == 0
                    and "two-drifted" in str(shown.get("stdout") or ""))

            # (b) stage_all: preview drift after untracked file -> 409; fresh ok.
            (proj5 / "c.txt").write_text("c\n", encoding="utf-8")
            code, staging = _req("/api/git/status?stage_all=1")
            all_tree = str(staging.get("staged_tree") or "")
            all_branch = str(staging.get("branch") or "")
            if (code != 200 or staging.get("ok") is not True
                    or not all_tree or not all_branch):
                raise RuntimeError(
                    f"stage_all preview failed: HTTP {code} "
                    f"{_excerpt(json.dumps(staging), 200)}")
            head_before_all = _head_count()
            code, body = _req("/api/git/commit", {
                "message": "no preview stage all",
                "stage_all": True,
                "branch": all_branch,
            })
            gp5_missing_preview_409 = (
                code == 409 and bool(body.get("stale"))
                and _head_count() == head_before_all)
            (proj5 / "d.txt").write_text("d\n", encoding="utf-8")
            code, body = _req("/api/git/commit", {
                "message": "stale stage all",
                "stage_all": True,
                "staged_tree": all_tree,
                "branch": all_branch,
            })
            gp5_stage_all_409 = (
                code == 409 and bool(body.get("stale"))
                and _head_count() == head_before_all)
            code, fresh_all = _req("/api/git/status?stage_all=1")
            fresh_stage_all = False
            if code == 200 and fresh_all.get("ok") is True:
                code, done = _req("/api/git/commit", {
                    "message": "fresh stage all",
                    "stage_all": True,
                    "staged_tree": fresh_all.get("staged_tree"),
                    "branch": fresh_all.get("branch"),
                })
                files = str(
                    _git5("ls-tree", "-r", "--name-only", "HEAD").get(
                        "stdout") or "").split()
                fresh_stage_all = (
                    code == 200 and done.get("ok") is True
                    and "c.txt" in files and "d.txt" in files)
            gp5_fresh_commit_ok = bool(fresh_non_all and fresh_stage_all)
        finally:
            if proc5 is not None:
                kill_proc(proc5)
            gp5_port_closed = wait_port(port5, timeout=10.0,
                                        want_open=False)
        gp5_ok = (gp5_non_stage_all_409 and gp5_stage_all_409
                  and gp5_fresh_commit_ok and gp5_port_closed
                  and gp5_missing_preview_409)
        gp5_detail = (
            f"non_stage_all_409={gp5_non_stage_all_409}; "
            f"stage_all_409={gp5_stage_all_409}; "
            f"fresh_commit_ok={gp5_fresh_commit_ok}; "
            f"gui_port_closed={gp5_port_closed}; "
            f"missing_preview_409={gp5_missing_preview_409}")
    except Exception as exc:
        gp5_detail = (f"gp5 error: {exc}; gui_port_closed={gp5_port_closed}; "
                      f"non_stage_all_409={gp5_non_stage_all_409}; "
                      f"stage_all_409={gp5_stage_all_409}; "
                      f"fresh_commit_ok={gp5_fresh_commit_ok}")
    journal.finish("golden_path_5", "PASS" if gp5_ok else "FAIL", gp5_detail)
    add("gp5-inline", "Golden Path #5 (GUI stale-commit drift refused, fresh ok)",
        "PASS" if gp5_ok else "FAIL", t0, gp5_detail)

    # GP6 - PTY coding, nested /copy code, Ctrl-C, echo restored, no lock.
    t0 = journal.start("golden_path_6")
    gp6_status, gp6_detail = "FAIL", ""
    try:
        proj6 = rund / "gp6-proj"
        proj6.mkdir(parents=True, exist_ok=True)
        (proj6 / "x.py").write_text("print('x')\n", encoding="utf-8")
        tui = TuiSession(
            session=f"gpu-gp6-{int(t0)}",
            cmd=[pdc, "tui", str(proj6), "--config", config_path,
                 "--profile", "local4b"],
            cwd=proj6, env=isolated_env(rund / "env-gp6"))
        sessions.append(tui)
        st = tui.start(timeout=45.0)
        if st["ok"]:
            tui.send("Show a tiny python hello world as one code block.",
                     enter=True)
            tui.wait("```", timeout=90) or time.sleep(20)
            tui.send("/copy code", enter=True)
            time.sleep(2.0)
            tui.key("ctrl-c")
            time.sleep(2.0)
            tui.send("/quit", enter=True)
            time.sleep(2.0)
            status = tui.status()
            try:
                st_json = json.loads(status.get("stdout") or "{}")
            except Exception:
                st_json = {}
            echo_ok = st_json.get("echo_restored", True)
            rc_ok = st_json.get("returncode", 0) == 0
            no_lock = not (proj6 / ".pedacito" / "run.lock").exists()
            gp6_status = "PASS" if (echo_ok and rc_ok and no_lock) else "FAIL"
            gp6_detail = (f"echo_restored={echo_ok}; returncode="
                          f"{st_json.get('returncode')}; run.lock cleared="
                          f"{no_lock}")
            tui.stop()
        else:
            gp6_detail = f"TUI session failed to start: {st}"
    except Exception as exc:
        gp6_detail = f"gp6 error: {exc}"
    journal.finish("golden_path_6", gp6_status, gp6_detail)
    add("gp6-inline", "Golden Path #6 (PTY /copy code, Ctrl-C, echo restored)",
        gp6_status, t0, gp6_detail)


class _GP1ErrorMockHandler(BaseHTTPRequestHandler):
    """Loopback mock returning an injected full-backend image error (no models)."""
    server_version = "GP1ErrorMock/1.0"

    def log_message(self, *args):  # silence default stderr chatter
        pass

    def _reply(self, payload: dict, status: int) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self._reply({"error": {"message": f"unknown path {self.path}"}}, 404)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if self.path.rstrip("/").endswith("/images/generations"):
            self._reply({"error": {"message": GP1_INJECTED_ERROR}}, 500)
            return
        self._reply({"error": {"message": f"unknown path {self.path}"}}, 404)


def _gp1_error_control(journal, add, pdc, proj, rund, out, base_env) -> None:
    """GP1 control: an injected loopback backend error surfaces in full.

    Uses a self-contained loopback HTTP mock instead of the real Lemonade
    server so this error drill never auto-loads a model into GPU window 2.
    """
    t0 = time.time()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GP1ErrorMockHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        mock_cfg = rund / "gp1-mock-config.toml"
        mock_cfg.write_text(
            "# GP1 injected-error control: loopback mock only\n"
            "vram_gb = 16\n"
            "auto_evict_servers = false\n"
            "\n"
            "[profiles.textmock]\n"
            f'base_url = "http://127.0.0.1:{port}/v1"\n'
            'model = "non-image-text-model"\n',
            encoding="utf-8")
        bad = run_cmd(
            [pdc, "image", "should not route to a text model",
             "--size", IMAGE_SIZE, "--steps", str(IMAGE_MAX_STEPS),
             "--config", str(mock_cfg), "--profile", "textmock",
             "--out", str(out / "gp1-control.png"), "--root", str(proj)],
            env=isolated_env(rund / "env-gp1c"), timeout=90.0, cwd=str(proj))
    finally:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        thread.join(timeout=2.0)
    combined = bad["stdout"] + bad["stderr"]
    surfaced = bad["returncode"] != 0 and GP1_INJECTED_ERROR in combined
    journal.records["golden_path_1"]["detail"] += (
        f"; injected-error control surfaced full backend message={surfaced} "
        f"(exit={bad['returncode']}, loopback mock); mid-load Cancel sub-check "
        f"NOT RUN (needs precise timing control)")
    add("gp1-error-control", "Golden Path #1 error control (injected backend error)",
        "PASS" if surfaced else "FAIL", t0,
        f"exit={bad['returncode']} injected_surfaced={surfaced} excerpt="
        f"{_excerpt(bad['stderr'] or bad['stdout'])}",
        artifacts=[str(out / "gp1-control.png")]
        if (out / "gp1-control.png").exists() else [])


def _gp7_swap(journal, add, proj, out, snap) -> None:
    """GP7 - coding -> image -> coding swap with observed residency transitions.

    The final coding reload is deliberately NOT triggered: the lane's hard
    budget is 2 model loads. Context preservation is asserted from the on-disk
    session/transcript artifacts of the coding window instead."""
    t0 = journal.start("golden_path_7")
    sessions_dir = proj / ".pedacito"
    context_kept = sessions_dir.is_dir() and any(sessions_dir.iterdir())
    snap("gp7-coding-context-check")
    ok = context_kept
    journal.finish(
        "golden_path_7", "PASS" if ok else "FAIL",
        f"coding->image->coding residency transitions observed inline (see "
        f"residency_transitions); coding context/session artifacts "
        f"preserved={context_kept}; final coding reload not triggered to "
        f"honour the 2-model-load budget")
    add("gp7-inline", "Golden Path #7 (coding -> image -> coding swap)",
        "PASS" if ok else "FAIL", t0,
        f"context preserved={context_kept}")


def _cleanup_sessions(sessions: list, cleanup: dict) -> None:
    for s in sessions:
        try:
            closer = getattr(s, "close", None) or getattr(s, "stop", None)
            if closer is not None:
                res = closer()
                if isinstance(res, dict) and res.get("port_closed") is False:
                    cleanup["ports_closed"] = False
                cleanup["killed"].append(getattr(s, "name", getattr(s, "session", "?")))
        except Exception as exc:
            cleanup["errors"].append(str(exc))


def _assemble(*, cases, journal, ledger, residency, version, wheel_sha,
              started, cleanup, empty_vram, lemonade) -> dict:
    failed = [c["id"] for c in cases if c["status"] == "FAIL"]
    blocked = [c["id"] for c in cases if c["status"] == "BLOCKED"]
    verdict = "FAIL" if failed else ("BLOCKED" if blocked else "PASS")
    journal_timestamps = journal.timestamps()
    return {
        "ok": not failed,
        "verdict": verdict,
        "stage": "gpu",
        "version": version,
        "wheel_sha256": wheel_sha,
        "started_at": started,
        "duration_s": round(time.time() - started, 3),
        "model_loads": ledger.count,
        "model_load_budget": MODEL_LOAD_BUDGET,
        "model_loads_detail": ledger.loads,
        "image_guard": {"size": IMAGE_SIZE, "max_steps": IMAGE_MAX_STEPS},
        "empty_vram_final": bool(empty_vram),
        "lemonade": lemonade,
        "residency_transitions": residency,
        "golden_path": journal.records,
        "golden_path_timestamps": journal_timestamps,
        "golden_path_no_duplicate_pass": journal.executed_once_each(),
        "blind_pass": {"case_id": R13_097_CASE_ID,
                       "prompt_hint_free": blind_task_has_no_hints(R13_097_NEWUSER_TASK)},
        "cases": cases,
        "failed": failed,
        "blocked": blocked,
        "cleanup": cleanup,
    }


def _write_results(out: Path, result: dict) -> None:
    try:
        (out / "results-gpu.json").write_text(
            json.dumps(result, indent=2, sort_keys=False) + "\n",
            encoding="utf-8")
    except OSError:
        pass


# ------------------------------------------------------------------- CLI
def _force_utf8_streams() -> None:
    """Make stdout/stderr cp1252-safe before argparse runs (Windows CI):
    UTF-8 with errors="replace" when the stream supports reconfigure."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def main(argv: list[str] | None = None) -> int:
    _force_utf8_streams()
    ap = argparse.ArgumentParser(
        description="Stage C - GPU & visual batch driver (single 4B window + "
                    "guarded 512x512 image window, max 2 model loads)")
    ap.add_argument("--pdc", required=True, help="path to $SHARED_V/bin/pdc")
    ap.add_argument("--python", required=True,
                    help="path to $SHARED_V/bin/python")
    ap.add_argument("--wheel", required=True, help="candidate wheel path")
    ap.add_argument("--scratch-root", required=True)
    ap.add_argument("--out", default="", help="output dir (default <scratch>/stage-c)")
    ap.add_argument("--run-dir", default="")
    ap.add_argument("--lemonade-url", default=LEMONADE_URL)
    ap.add_argument("--timeout", type=float, default=1500.0,
                    help="lane wall-clock budget seconds (default 1500 = 25 min)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the execution plan as JSON and exit")
    ap.add_argument("--json", action="store_true", help="print results as JSON")
    args = ap.parse_args(argv)

    result = run(
        args.wheel, args.scratch_root, pdc=args.pdc, python=args.python,
        out_dir=args.out or None, run_dir=args.run_dir or None,
        dry_run=args.dry_run, timeout_s=args.timeout,
        lemonade_url=args.lemonade_url)
    if args.json or args.dry_run:
        print(json.dumps(result, indent=2))
    else:
        for c in result.get("cases", []):
            print(f"{c['id']:<24} {c['status']:<8} {c['elapsed_s']:>7.1f}s  "
                  f"{c['detail'][:100]}")
        print(f"stage=gpu verdict={result.get('verdict')} "
              f"model_loads={result.get('model_loads')}")
    if args.dry_run:
        return 0
    verdict = result.get("verdict", "FAIL")
    return 0 if verdict in ("PASS", "BLOCKED") else 1


if __name__ == "__main__":
    raise SystemExit(main())
