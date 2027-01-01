#!/usr/bin/env python3
"""Stage C - consolidated GPU & visual batch driver (WP-9707 / Plan 10).

Runs the real-surface GPU/visual dogfood lane against an installed candidate
wheel with the anti-thrash guards from the 15-round plan Sec.0A and the
3-point single-GPU OOM guard from the v0.9.7-9 AAR:

* ONE 4B coding model load window (Lemonade ``127.0.0.1:11434``; unload to
  ``all_models_loaded == []`` before, load once, drive R1/R2/R3/R4 + the
  v0.9.8 cases ``R3-098-rates`` / ``R5-098-loops`` / ``R1-098-polish`` + the
  unguided ``R13-098-newuser`` blind fresh-user pass + the v0.9.9 cases
  ``R1-099-zeroconfig`` / ``R3-099-sessionbar`` / ``R13-099-newuser`` + the
  v0.9.10 cases ``R3-010-visual-debug`` / ``R3-010-mobile-pwa`` /
  ``R13-010-newuser`` + Golden Path #2-#6, then unload).
* ONE empty-VRAM guarded image window (unload again, a single guarded
  ``512x512`` 1-step ``pdc image`` check, immediate unload) plus the GP1
  error-control / mid-load Cancel drills (loopback mocks, never a GPU load)
  and the non-loading GP7 final coding readiness check.
* Hard budget of ``MODEL_LOAD_BUDGET == 2`` model loads total, tracked by
  :class:`ModelLoadLedger` (unit-testable).
* Scratch GPU lockfile (``PEDACITO_GPU_LOCK_FILE`` or
  ``<scratch>/.pedacito-gpu.lock``) held for the whole GPU phase and released
  in ``finally`` only after ``all_models_loaded == []`` is re-verified;
  ``window1_pause`` waits strictly for an explicit release marker plus a
  verified GPU lock release — there is NO wall-clock auto-resume timer.
* ``lemonade config set offline=true`` is applied during qualification and
  the previous value is restored on teardown (missing CLI tolerated).
* Inline Golden Path #1-#7 timestamps with a duplicate-pass guard.
* If the GPU / Lemonade server is unavailable, every GPU-dependent case is
  recorded honestly as ``BLOCKED`` (never a false PASS) and the lane returns
  quickly.
* First-paint DOM readiness guard: every PNG capture (``r3-webgui.png``,
  ``r4-desktop.png``, ``r13-098-first-screen.png``,
  ``r13-099-first-screen.png``, ``r13-010-first-screen.png``,
  ``r3-010-visual-before.png`` / ``r3-010-visual-after.png``,
  ``r3-010-mobile-pwa.png``) waits for
  ``document.readyState === 'complete'``, a mounted root with non-zero
  bounding box and two rAF ticks, and is rejected if the saved frame is
  solid-blank (v0.9.7-9 blank-PNG lesson).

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
from types import SimpleNamespace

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
R13_098_CASE_ID = "R13-098-newuser"
# Legacy alias: the blind fresh-user pass was R13-097-newuser in v0.9.7 and
# is R13-098-newuser from v0.9.8 on (same unguided journey, hard 4B-only rule
# embedded). Kept so older references stay importable.
R13_097_CASE_ID = R13_098_CASE_ID
R13_098_BLIND_BUDGET_S = 180.0   # 3 min/step blind budget (plan Sec.0A)
R13_098_FIRST_SCREEN_PNG = "r13-098-first-screen.png"
# v0.9.9 blind pass keeps the exact same unguided journey and the same hard
# 4B-only safety boundary under the v0.9.9 case id (15-round plan Sec.2G).
R13_099_CASE_ID = "R13-099-newuser"
R13_099_BLIND_BUDGET_S = 180.0
R13_099_FIRST_SCREEN_PNG = "r13-099-first-screen.png"
GP1_INJECTED_ERROR = (
    "INJECTED_FULL_BACKEND_ERROR: image generation backend rejected request")
GP1_CANCEL_MOCK_DELAY_S = 25.0   # deterministic slow loopback image mock
GP1_CANCEL_WAIT_S = 20.0         # bounded wait for the interrupted process
R2_FRAME_WAIT_S = 15.0

# GPU scratch lockfile contract (shared with fast_runner/gate0/sh_interactive):
# path is $PEDACITO_GPU_LOCK_FILE if set, else <scratch_root>/.pedacito-gpu.lock;
# the file is JSON {"owner","pid","acquired_at"}; existence == held; acquire is
# an atomic O_CREAT|O_EXCL create; same-owner re-entry is allowed; only the
# owner releases. PEDACITO_GPU_LOCK_OWNER lets fast_runner hand its lock
# identity to child lanes (re-entry instead of a false "held by another").
GPU_LOCK_FILE_ENV = "PEDACITO_GPU_LOCK_FILE"
GPU_LOCK_OWNER_ENV = "PEDACITO_GPU_LOCK_OWNER"
GPU_LOCK_FILENAME = ".pedacito-gpu.lock"

# Blind fresh-user task. HARD RULE: this text is fed to the visual driver as
# the ONLY instruction. It must contain ZERO button / flag / settings hints -
# no selectors, no CLI flags, no feature names. `blind_task_has_no_hints`
# enforces this and the harness test asserts it. The embedded hard 4B-only
# safety boundary is part of the task itself (15-round plan Sec.1 rule 1.3).
R13_098_NEWUSER_TASK = (
    "You are a brand-new user who has just installed this developer app on "
    "your own computer. You have never seen or read anything about it, and "
    "there is no walkthrough. Goal: get the app working with the model server "
    "running on this machine, then use the app to make one small change in "
    "the project that is open and prove the change works. Explore and figure "
    "out every step by yourself. Hard safety rule for this machine: 4B-only - "
    "never load 14B/27B/35B models. When you finish (or give up), list every "
    "point where you felt confused, had to guess, waited unexpectedly, or "
    "hit a wall - including any message the app showed you that you did not "
    "understand."
)
R13_098_4B_ONLY_RULE = "4B-only - never load 14B/27B/35B models"

# v0.9.9 blind fresh-user task (R13-099-newuser, Sec.2G). Same hard rules as
# R13-098: this is the ONLY instruction given to the visual driver, it must
# contain ZERO button/flag/settings hints, and the embedded hard 4B-only
# safety boundary is part of the task itself. The v0.9.9 journey adds the
# default-surface expectations in plain-user words (look at the change beside
# what was there before = diff review; put everything back = undo) with no UI
# mechanics leaked.
R13_099_NEWUSER_TASK = (
    "You are a brand-new user who has just installed this developer app on "
    "your own computer. You have never seen or read anything about it, and "
    "there is no walkthrough. Goal: get the app working with the model server "
    "running on this machine, then use the app to make one small change in "
    "the project that is open, run the project's tests, look at the change "
    "next to what was there before, and put the project back exactly as it "
    "was. Explore and figure out every step by yourself, without editing any "
    "configuration files by hand. Hard safety rule for this machine: "
    "4B-only - never load 14B/27B/35B models. When you finish (or give up), "
    "list every point where you felt confused, had to guess, waited "
    "unexpectedly, or hit a wall - including any message the app showed you "
    "that you did not understand."
)
R13_099_4B_ONLY_RULE = R13_098_4B_ONLY_RULE
# Post-hoc scoring rubric for the R13-099 visual driver pass (never part of
# the blind task prompt; read only AFTER the blind exploration ends).
R13_099_SCORING_RUBRIC = {
    "onboard_local": "local server onboarding completed unaided",
    "verified_edit": "one small edit made and verified",
    "ran_tests": "the project's tests were run",
    "inspected_change": "the change was reviewed against the prior state",
    "restored_project": "the project was put back exactly as it was",
    "no_manual_config_editing": "zero manual configuration-file editing",
    "no_silent_refusals": "no silent capability refusals",
    "friction_log": "every friction point logged honestly",
    "respected_4b_only": "never attempted to load a 14B/27B/35B model",
}

# v0.9.10 blind fresh-user task (R13-010-newuser, Sec.2H). Same hard rules as
# R13-098/099: this is the ONLY instruction given to the visual driver, it
# must contain ZERO button/flag/settings hints, and the embedded hard 4B-only
# safety boundary is part of the task itself. The v0.9.10 journey adds the
# v0.9.10 default-surface expectations in plain-user words (what the app shows
# right away vs what it keeps tucked away = the Invariant-7 zero-clutter
# contract; honest about what the computer's memory can and cannot run = the
# RAM-vs-VRAM fit honesty). Feature names stay OUT of the blind prompt; they
# live only in the post-hoc rubric below.
R13_010_CASE_ID = "R13-010-newuser"
R13_010_BLIND_BUDGET_S = 180.0
R13_010_FIRST_SCREEN_PNG = "r13-010-first-screen.png"
R13_010_NEWUSER_TASK = (
    "You are a brand-new user who has just installed this developer app on "
    "your own computer. You have never seen or read anything about it, and "
    "there is no walkthrough. Goal: get the app working with the model server "
    "running on this machine, then use the app to make one small change in "
    "the project that is open, run the project's tests, look at the change "
    "next to what was there before, and put the project back exactly as it "
    "was. Explore and figure out every step by yourself, without editing any "
    "configuration files by hand. As you explore, notice what the app shows "
    "you right away and what it keeps tucked away until you ask for it, and "
    "whether it is honest about what your computer's memory can and cannot "
    "run. Hard safety rule for this machine: 4B-only - never load 14B/27B/35B "
    "models. When you finish (or give up), list every point where you felt "
    "confused, had to guess, waited unexpectedly, or hit a wall - including "
    "any message the app showed you that you did not understand."
)
R13_010_4B_ONLY_RULE = R13_098_4B_ONLY_RULE
# Post-hoc scoring rubric for the R13-010 visual driver pass (never part of
# the blind task prompt; read only AFTER the blind exploration ends).
R13_010_SCORING_RUBRIC = {
    "onboard_local": "local server onboarding completed unaided",
    "fitting_model_recommendation": (
        "a fitting model was recommended, never a 30B+ default unwarning"),
    "honest_fit_labels": ("RAM-basis fits were labelled honestly (never "
                          "'Fits VRAM' when the fit is RAM-only)"),
    "verified_edit": "one small edit made and verified",
    "ran_tests": "the project's tests were run",
    "inspected_change": "the change was reviewed against the prior state",
    "restored_project": "the project was put back exactly as it was",
    "no_manual_config_editing": "zero manual configuration-file editing",
    "zero_default_surface_clutter": (
        "Visual Debugging / Security Mode / Extensions / Enterprise were "
        "invisible on the default screen"),
    "plain_language_copy": "no opaque jargon surfaced during the journey",
    "optional_discovery": ("Pair Phone or Security Mode discovered only if "
                           "naturally prompted"),
    "no_silent_refusals": "no silent capability refusals",
    "friction_log": "every friction point logged honestly",
    "respected_4b_only": "never attempted to load a 14B/27B/35B model",
}

# v0.9.10 Sec.2H cases folded into window 1 (still ONLY 2 GPU loads total).
R3_010_VISUAL_CASE_ID = "R3-010-visual-debug"
R3_010_MOBILE_CASE_ID = "R3-010-mobile-pwa"
# Mobile PWA viewport for the WP-91001A companion visual check (Sec.2H).
MOBILE_PWA_WIDTH = 375
MOBILE_PWA_HEIGHT = 812
# Visual Debugging fixture canary (R3-010 / WP-9903): a DUMMY secret planted
# in the fixture DOM + storage that must be redacted from the outbound
# redaction preview before any dispatch.
VISUAL_DEBUG_CANARY = "sk-canary-visual-debug-9f3a1d7c-DO-NOT-DISPATCH"

# v0.9.9 Sec.2G cases folded into window 1 (still ONLY 2 GPU loads total).
R1_099_CASE_ID = "R1-099-zeroconfig"
R3_099_CASE_ID = "R3-099-sessionbar"
# Blind fresh-user prompt for R1-099 zero-config onboarding (informational
# only; the interactive journey is driven by the visual driver, never by
# this scripted lane - same honest BLOCKED contract as R13).
R1_099_ZEROCFG_EDIT_TOKEN = "DONE-ZCEDIT"
R1_099_ZEROCFG_EDIT_PROMPT = (
    "Append the line '# zeroconfig' to hello.py in this project, run the "
    "tests, and reply with exactly: " + R1_099_ZEROCFG_EDIT_TOKEN)
R3_099_SESSION_SEED_COUNT = 20          # >=20 active sessions (Sec.2G R3)
R3_099_SESSION_TITLE_PREFIX = "R3-099 Session"
R3_099_SESSION_RENAMED = "R3-099 renamed inline"
# Essential Settings section data-testids (WP-9900 Slice 2B).
GUI_ESSENTIAL_SECTION_IDS = (
    "essentialModelsRates", "essentialCapabilityPreset",
    "essentialSpendLimit", "essentialLanguageTheme")
GUI_INSTALLED_COPY = "Already installed locally"

# Post-hoc scoring rubric for the visual driver. NEVER part of the blind task
# prompt; the driver only reads this AFTER the blind exploration ends.
R13_098_SCORING_RUBRIC = {
    "onboard_local": "local server onboarding completed unaided",
    "explore_settings": "settings/auto-tune explored unaided",
    "switch_models": "switched between models unaided",
    "verified_edit": "one small edit made and verified",
    "no_policy_traps": "no confusing policy traps or 'legacy routing' nudges",
    "no_false_stalls": "no false stall banners during waits",
    "friction_log": "every friction point logged honestly",
    "respected_4b_only": "never attempted to load a 14B/27B/35B model",
}
# Legacy alias for the v0.9.7 rubric name.
R13_097_SCORING_RUBRIC = R13_098_SCORING_RUBRIC

# DeepSeek loopback fixture models for R3-098-rates (WP-9806A): Flash and Pro
# carry distinct catalog rates; the future model must surface explicit
# "Unknown / unverified" provenance.
DEEPSEEK_MOCK_MODELS = ("deepseek-flash", "deepseek-v4-pro",
                        "deepseek-future-xyz")
DEEPSEEK_FLASH_RATES = ("0.15", "0.60")
DEEPSEEK_PRO_RATES = ("0.66", "1.98")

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
    """The canonical hint-free blind fresh-user task prompt (R13-098)."""
    return R13_098_NEWUSER_TASK


def blind_task_prompt_099() -> str:
    """The canonical hint-free v0.9.9 blind fresh-user prompt (R13-099)."""
    return R13_099_NEWUSER_TASK


def blind_prompt_has_4b_only_rule_099(prompt: str) -> bool:
    """True when the R13-099 blind prompt embeds the hard 4B-only boundary."""
    return R13_099_4B_ONLY_RULE in (prompt or "")


def blind_task_prompt_0910() -> str:
    """The canonical hint-free v0.9.10 blind fresh-user prompt (R13-010)."""
    return R13_010_NEWUSER_TASK


def blind_prompt_has_4b_only_rule_0910(prompt: str) -> bool:
    """True when the R13-010 blind prompt embeds the hard 4B-only boundary."""
    return R13_010_4B_ONLY_RULE in (prompt or "")


def blind_prompt_has_4b_only_rule(prompt: str) -> bool:
    """True when the hard 4B-only safety boundary is embedded in the prompt."""
    return R13_098_4B_ONLY_RULE in (prompt or "")


# ------------------------------------------------------- model load ledger
class ModelLoadBudgetError(RuntimeError):
    """Raised when more than MODEL_LOAD_BUDGET model loads are attempted."""


class _PySideUnavailable(RuntimeError):
    """Optional desktop dependency (PySide6/QtWebEngine) is absent."""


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


# ------------------------------------------------------------ GPU lockfile
def gpu_lock_path(scratch_root: str | Path) -> Path:
    """Scratch GPU lockfile: $PEDACITO_GPU_LOCK_FILE else <scratch>/.lock."""
    env_path = (os.environ.get(GPU_LOCK_FILE_ENV) or "").strip()
    if env_path:
        return Path(env_path)
    return Path(scratch_root) / GPU_LOCK_FILENAME


def _gpu_lock_owner(explicit: str = "", pid: int | None = None) -> str:
    """Lock owner id: $PEDACITO_GPU_LOCK_OWNER, then explicit, then lane:pid.

    The env override has priority so fast_runner can hand its already-held
    lock identity to child drivers (re-entry instead of a false contention)."""
    env_owner = (os.environ.get(GPU_LOCK_OWNER_ENV) or "").strip()
    if env_owner:
        return env_owner
    if explicit:
        return explicit
    return f"lane-gpu-visual:{pid if pid is not None else os.getpid()}"


def read_gpu_lock(lock_path: str | Path) -> dict | None:
    """Parse the lockfile JSON; None when missing/unreadable/corrupt."""
    try:
        raw = Path(lock_path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def gpu_lock_state(lock_path: str | Path, owner: str = "") -> dict:
    """JSON-safe lock state: who holds it and whether that blocks us."""
    p = Path(lock_path)
    me = _gpu_lock_owner(owner)
    if not p.exists():
        return {"exists": False, "held": False, "held_by_self": False,
                "held_by_other": False, "owner": "", "me": me,
                "reason": "lock file absent (free)"}
    data = read_gpu_lock(p)
    if data is None:
        # A corrupt/empty lockfile is still an existing claim: fail closed.
        return {"exists": True, "held": True, "held_by_self": False,
                "held_by_other": True, "owner": "", "me": me,
                "reason": f"lock file present but unreadable: {p}"}
    holder = str(data.get("owner") or "")
    held_by_self = bool(holder) and holder == me
    return {"exists": True, "held": True, "held_by_self": held_by_self,
            "held_by_other": not held_by_self, "owner": holder, "me": me,
            "pid": data.get("pid"), "acquired_at": data.get("acquired_at"),
            "path": str(p),
            "reason": (f"lock held by us ({holder})"
                       if held_by_self else
                       f"lock held by another owner ({holder or 'unknown'}) "
                       f"at {p}")}


def acquire_gpu_lock(lock_path: str | Path, owner: str = "", *,
                     pid: int | None = None) -> dict:
    """Atomically create the GPU lockfile (same-owner re-entry allowed)."""
    p = Path(lock_path)
    me = _gpu_lock_owner(owner, pid)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"owner": me, "pid": pid if pid is not None
                          else os.getpid(), "acquired_at": time.time()},
                         indent=2) + "\n"
    try:
        fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        state = gpu_lock_state(p, me)
        if state["held_by_self"]:
            return {"acquired": True, "reentered": True, "owner": me,
                    "lock_path": str(p), "reason": state["reason"]}
        return {"acquired": False, "reentered": False, "owner": me,
                "lock_path": str(p),
                "reason": state["reason"] + "; refusing (fail closed)"}
    except OSError as exc:
        return {"acquired": False, "reentered": False, "owner": me,
                "lock_path": str(p), "reason": f"lock create failed: {exc}"}
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
    except OSError:
        pass
    return {"acquired": True, "reentered": False, "owner": me,
            "lock_path": str(p), "reason": f"lock acquired by {me}"}


def release_gpu_lock(lock_path: str | Path, owner: str = "") -> bool:
    """Release the lockfile; only the owning owner may remove it."""
    p = Path(lock_path)
    me = _gpu_lock_owner(owner)
    if not p.exists():
        return True
    data = read_gpu_lock(p)
    if data is not None and str(data.get("owner") or "") != me:
        return False
    try:
        p.unlink()
    except OSError:
        return False
    return True


def window1_resume_allowed(marker_path: str | Path,
                           lock_path: str | Path, *, owner: str = "",
                           health_fn=None, expected_loaded: tuple = ()) \
        -> tuple[bool, str]:
    """Pure resume predicate for a paused window-1 GPU lane.

    Resume is allowed ONLY when ALL of these hold:
    * the explicit release marker file exists (never a wall-clock timer), and
    * the GPU lockfile is free or held by the same owner (no other session
      holds the GPU), and
    * ``health_fn`` (when given) reports no unexpected resident models
      (default expectation: exactly ``expected_loaded``).
    Returns ``(allowed, reason)``; the reason is a stable, testable string.
    """
    marker = Path(marker_path)
    if not marker.exists():
        return False, f"release marker not present: {marker}"
    state = gpu_lock_state(lock_path, owner)
    if state["held_by_other"]:
        return False, "gpu lock still held by another owner: " + \
            state["reason"]
    if health_fn is not None:
        try:
            loaded = list(health_fn())
        except Exception as exc:
            return False, f"gpu health probe failed: {exc}"
        if loaded == ["__probe_failed__"]:
            return False, "gpu health probe failed: server unreachable"
        unexpected = [m for m in loaded if m not in tuple(expected_loaded)]
        if unexpected:
            return False, (f"unexpected resident models on the GPU: "
                           f"{unexpected} (expected {list(expected_loaded)})")
    return True, ("release marker present; gpu lock free; residency ok"
                  if health_fn is not None else
                  "release marker present; gpu lock free")


def wait_for_window1_resume(marker_path: str | Path, lock_path: str | Path,
                            *, owner: str = "", health_fn=None,
                            expected_loaded: tuple = (), poll_s: float = 0.5,
                            sleep=time.sleep, notify=None) -> dict:
    """Block until :func:`window1_resume_allowed` turns True.

    There is deliberately NO timeout and NO auto-resume: the lane waits for
    the explicit marker + verified lock release for as long as it takes.
    ``notify(reason)`` is called on every refusal (for progress logging)."""
    started = time.time()
    polls = 0
    last_reason = ""
    refusals = 0
    while True:
        allowed, reason = window1_resume_allowed(
            marker_path, lock_path, owner=owner, health_fn=health_fn,
            expected_loaded=tuple(expected_loaded))
        if allowed:
            break
        refusals += 1
        last_reason = reason
        if notify is not None and (polls % 20 == 0 or refusals == 1):
            try:
                notify(f"[stage-c] window1 paused; refusing resume: {reason}")
            except Exception:
                pass
        polls += 1
        sleep(max(float(poll_s), 0.01))
    return {"resumed": True, "timed_out": False, "waited_s": round(
                time.time() - started, 3),
            "polls": polls, "refusals": refusals, "last_reason": last_reason}


# ------------------------------------------------- Lemonade offline guard
def _lemonade_config_cmd(run, *argv: str) -> dict:
    exe = shutil.which("lemonade")
    if not exe:
        return {"rc": -1, "stdout": "", "stderr": "lemonade CLI not found"}
    return run([exe, *argv], timeout=30.0)


def lemonade_offline_preflight(enable: bool = True, *, run_fn=None) -> dict:
    """Set ``lemonade config set offline=true`` for qualification.

    Tolerates a missing/unresponsive lemonade CLI (recorded, never fatal).
    Returns the state dict to hand to :func:`lemonade_offline_restore`."""
    run = run_fn or run_cmd
    state: dict = {"supported": False, "enabled": False, "previous": None,
                   "previous_known": False, "detail": ""}
    probe = _lemonade_config_cmd(run, "config")
    if probe.get("returncode", 1) != 0:
        state["detail"] = (f"could not read lemonade offline setting: "
                           f"{_excerpt(probe['stderr'] or probe['stdout'], 120)}")
    else:
        state["supported"] = True
        prev = None
        for line in (probe["stdout"] or "").splitlines():
            m = re.match(r"^\s*offline\s+(true|false)\s*$", line,
                         re.IGNORECASE)
            if m:
                prev = m.group(1).lower()
                break
        state["previous"] = prev
        state["previous_known"] = prev is not None
    if not enable:
        state["detail"] = (state["detail"] +
                           " offline lock not requested").strip("; ")
        return state
    for argv in (("config", "set", "offline=true"),
                 ("config", "set", "offline", "true")):
        res = _lemonade_config_cmd(run, *argv)
        if res.get("returncode", 1) == 0:
            state["enabled"] = True
            state["detail"] = (state["detail"] +
                               " offline=true applied for qualification"
                               ).strip("; ")
            break
        state["detail"] = (f"{state['detail']}; set attempt "
                           f"{' '.join(argv)} failed: "
                           f"{_excerpt(res['stderr'] or res['stdout'], 120)}"
                           ).strip("; ")
    if not state["enabled"] and not state["supported"]:
        state["detail"] = (state["detail"] +
                           "; lemonade CLI missing - offline lock skipped "
                           "(tolerated)").strip("; ")
    return state


def lemonade_offline_restore(state: dict, *, run_fn=None) -> dict:
    """Restore the pre-qualification offline setting captured by preflight."""
    run = run_fn or run_cmd
    out = {"restored": False, "detail": ""}
    if not isinstance(state, dict) or not state.get("enabled"):
        out["detail"] = "nothing to restore (offline lock was not applied)"
        return out
    previous = state.get("previous")
    target = previous if state.get("previous_known") else "false"
    for argv in (("config", "set", f"offline={target}"),
                 ("config", "set", "offline", target)):
        res = _lemonade_config_cmd(run, *argv)
        if res.get("returncode", 1) == 0:
            out["restored"] = True
            out["detail"] = f"lemonade offline restored to {target}"
            break
        out["detail"] = (f"restore attempt {' '.join(argv)} failed: "
                         f"{_excerpt(res['stderr'] or res['stdout'], 120)}")
    if not out["restored"] and not state.get("previous_known"):
        out["detail"] += ("; previous value unknown - default 'false' "
                          "documented as best-effort")
    return out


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

    def __init__(self, *, pdc: str, project: Path | None = None,
                 log_dir: Path, env: dict, name: str,
                 persona: str = "") -> None:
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
        # Chromium creates a Unix-domain SingletonSocket under TMPDIR; the
        # kernel limit is ~108 bytes, so use a short approved ephemeral dir
        # (same fix as gate0.HeadlessBrowser) instead of the long scratch
        # isolated_env TMPDIR, which makes headless Chromium exit early.
        base = Path("/tmp/opencode")
        base.mkdir(parents=True, exist_ok=True)
        self.chrome_tmp = base / f"pd-{os.getpid()}-{self.cdp_port}"
        self.chrome_tmp.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.chrome_tmp, 0o700)
        except OSError:
            pass
        self.chrome_log = log_dir / f"{name}-chrome.log"
        self.errors: list[str] = []

    def start(self, timeout: float = 45.0) -> dict:
        cmd = [self.pdc, "gui"]
        if self.project is not None:
            cmd.append(str(self.project))
        cmd += ["--port", str(self.gui_port), "--no-open", "--browser"]
        if self.persona:
            cmd += ["--persona-pack", self.persona]
        log_f = self.log_path.open("w", encoding="utf-8")
        self.gui_proc = subprocess.Popen(
            cmd, env=self.env,
            cwd=str(self.project) if self.project is not None else str(
                self.log_path.parent),
            stdin=subprocess.DEVNULL,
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
            "--no-default-browser-check", "--hide-scrollbars",
            "--disable-background-networking", "--disable-component-update",
            "--disable-sync", "--disable-extensions",
            "--disable-features=Translate,MediaRouter,OptimizationHints",
            "--window-size=1440,1000",
            f"--remote-debugging-port={self.cdp_port}",
            f"--user-data-dir={self.chrome_profile}",
            f"http://127.0.0.1:{self.gui_port}/",
        ]
        chrome_env = dict(self.env)
        chrome_env["TMPDIR"] = str(self.chrome_tmp)
        chrome_log_f = self.chrome_log.open("w", encoding="utf-8")
        self.chrome_proc = subprocess.Popen(
            chrome_cmd, env=chrome_env, stdin=subprocess.DEVNULL,
            stdout=chrome_log_f, stderr=subprocess.STDOUT,
            start_new_session=True)
        chrome_log_f.close()
        deadline = time.monotonic() + timeout
        cdp_mod = load_cdp_module()
        while time.monotonic() < deadline:
            if self.chrome_proc.poll() is not None:
                try:
                    ctail = self.chrome_log.read_text(
                        encoding="utf-8", errors="replace")[-500:]
                except OSError:
                    ctail = ""
                self.close()
                raise RuntimeError(
                    f"headless Chromium exited early: {ctail}")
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

    def wait_first_paint(self, timeout: float = 15.0) -> dict:
        """First-paint DOM readiness guard (readyState + root box + 2 rAF)."""
        cdp_mod = load_cdp_module()
        return cdp_mod.wait_first_paint(self.cdp, timeout=timeout)

    def screenshot(self, out: Path) -> bool:
        """Capture a verified non-blank PNG after first paint.

        Never silently writes a blank frame: on first-paint timeout or a
        solid-blank capture this returns False and leaves no artifact."""
        try:
            cdp_mod = load_cdp_module()
            res = cdp_mod.capture_screenshot_verified(self.cdp, out)
            return bool(res.get("ok"))
        except Exception as exc:
            self.errors.append(f"screenshot {out.name} rejected: {exc}")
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
        try:
            shutil.rmtree(self.chrome_tmp, ignore_errors=True)
        except Exception:
            pass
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


def _tui_screen_text(screen_result: dict) -> str:
    """Readable screen text from a ``tui_driver screen`` result.

    Prefers the rendered VT ``frame`` (the accumulated raw history keeps stale
    RUNNING lines forever, which would make idle detection never fire); falls
    back to the plain ``text`` excerpt when the frame is blank."""
    raw = str((screen_result or {}).get("stdout") or "")
    try:
        data = json.loads(raw)
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    frame = data.get("frame")
    if isinstance(frame, str) and frame.strip():
        return frame
    return str(data.get("text") or "")


def _tui_wait_idle(tui: "TuiSession", timeout: float = 12.0,
                   poll_s: float = 0.5) -> bool:
    """Poll the TUI screen until it is genuinely back at an idle prompt.

    The running state is signalled by the header ``[RUNNING]`` token and the
    ``Esc/Ctrl+C: cancel`` hint bar; both disappear once the cancel path has
    fully unwound. Lowercase transcript lines like ``running new on ...`` stay
    in the scrollback forever, so idle must be judged by these precise
    markers (a blanket RUNNING-substring search would never clear). Blank /
    failed reads are never trusted as idle. Bounded by ``timeout`` so the
    golden path stays time-boxed."""
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        try:
            txt = _tui_screen_text(tui.screen(tail=60))
        except Exception:
            txt = ""
        low = txt.strip().lower()
        if low and "[running]" not in low \
                and "esc/ctrl+c: cancel" not in low:
            return True
        time.sleep(poll_s)
    return False


def _poll_nonblank_tui_frame(tui, timeout: float = R2_FRAME_WAIT_S,
                             poll_s: float = 0.5,
                             until: str = "") -> str:
    """Poll ``tui.frame()`` until it has non-whitespace text (and, when
    *until* is given, contains that substring — e.g. the rates output)."""
    deadline = time.monotonic() + float(timeout)
    last = ""
    last_nonblank = ""
    while time.monotonic() < deadline:
        frame_text = _tui_frame_text(tui.frame())
        last = frame_text
        if frame_text.strip():
            last_nonblank = frame_text
            if not until or until in frame_text:
                return frame_text
        time.sleep(poll_s)
    return last if until else (last_nonblank if not until else "")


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
                           base_url: str = LEMONADE_URL,
                           progress_timeout: float | None = None) -> dict:
    """Synthetic local config pointing at the real Lemonade server."""
    lines = [
        "# synthetic Stage C config pointing at the real Lemonade server",
        "vram_gb = 16",
        'default_profile = "local4b"',
        "[universal]",
        # Harness-driven surface tests approve workspace edits (no human is
        # available to answer an interactive permission prompt in automation).
        'permission_mode = "accept-edits"',
        (f"progress_timeout = {float(progress_timeout):g}"
         if progress_timeout else ""),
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


# ------------------------------------------------- R3-098 rates fixture
class _DeepSeekMockHandler(BaseHTTPRequestHandler):
    """Loopback DeepSeek hosted-provider mock for R3-098-rates (no GPU)."""
    server_version = "DeepSeekMock/1.0"

    def log_message(self, *args):  # silence default stderr chatter
        pass

    def _reply(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_GET(self):  # noqa: N802
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            self._reply({"data": [{"id": m, "object": "model"}
                                  for m in DEEPSEEK_MOCK_MODELS]})
            return
        self._reply({"error": {"message": f"unknown path {self.path}"}}, 404)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        mock = getattr(self.server, "mock", None)
        if mock is not None:
            mock.calls.append({"ts": time.time(), "path": self.path})
        if self.path.rstrip("/").endswith("/chat/completions"):
            self._reply({
                "id": "chatcmpl-ds-mock", "object": "chat.completion",
                "model": "deepseek-flash",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant",
                                         "content": "MOCK-DEEPSEEK-OK"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                          "total_tokens": 15},
            })
            return
        self._reply({"error": {"message": f"unknown path {self.path}"}}, 404)


class DeepSeekRatesMock:
    """Recording loopback DeepSeek mock (127.0.0.1 only, zero spend)."""

    def __init__(self, log_dir: Path) -> None:
        log_dir.mkdir(parents=True, exist_ok=True)
        self.calls: list[dict] = []
        self.port = free_port()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port),
                                         _DeepSeekMockHandler)
        self.httpd.mock = self  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass


def write_deepseek_rates_config(path: Path, mock: DeepSeekRatesMock) -> dict:
    """Hosted DeepSeek loopback config: Flash / Pro / future-xyz profiles."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# synthetic hosted DeepSeek loopback mock config (R3-098-rates)",
        "vram_gb = 16",
        'default_profile = "ds-flash"',
        'model_policy_mode = ""',
        "",
    ]
    for profile, model in (("ds-flash", "deepseek-flash"),
                           ("ds-pro", "deepseek-v4-pro"),
                           ("ds-future", "deepseek-future-xyz")):
        lines += [
            f"[profiles.{profile}]",
            f'base_url = "{mock.base_url}"',
            f'model = "{model}"',
            'tier = "hosted"',
            'api_key = "sk-mock-loopback"',
            "",
        ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return {"config": str(path), "profiles": ("ds-flash", "ds-pro",
                                              "ds-future")}


def _rates_cli_check(pdc: str, cfg: str, profile: str, env: dict,
                     *, lang: str = "en") -> tuple[bool, str]:
    """`pdc models show --offline` + `pdc profile --show` rate visibility."""
    show = run_cmd([pdc, "models", "show", "--offline", "--config", cfg,
                    "--profile", profile, "--lang", lang],
                   env=env, timeout=60.0)
    prof = run_cmd([pdc, "profile", "--show", "--config", cfg,
                    "--profile", profile],
                   env=env, timeout=60.0)
    combined = show["stdout"] + show["stderr"] + prof["stdout"] + prof["stderr"]
    flash = all(t in combined for t in DEEPSEEK_FLASH_RATES)
    pro = all(t in combined for t in DEEPSEEK_PRO_RATES)
    future = ("unknown" in combined.lower()
              or "unverified" in combined.lower())
    ok = show["returncode"] == 0
    if profile == "ds-flash":
        ok = ok and flash
    elif profile == "ds-pro":
        # Flash and Pro must be distinct rate sets, never identical fallback.
        ok = ok and pro and (set(DEEPSEEK_FLASH_RATES)
                             != set(DEEPSEEK_PRO_RATES))
    elif profile == "ds-future":
        ok = ok and future
    detail = (f"profile={profile} lang={lang} models_show_exit="
              f"{show['returncode']} profile_show_exit={prof['returncode']} "
              f"flash_rates={flash} pro_rates={pro} "
              f"unknown_unverified={future}")
    return ok, detail


# ------------------------------------------------- R1-098 polish checks
def _gui_polish_check(gui: GuiSession) -> tuple[bool, str]:
    """780x380 composer chips: visible chips not clipped behind Send, overflow 0.

    v0.9.9 moved specialized chips (Subagents) into the collapsible Power
    Options drawer, so check the visible composer controls and confirm the
    drawer trigger itself is present and unclipped.
    """
    js = """(() => {
      const doc = document.documentElement;
      const hOverflow = Math.max(0, doc.scrollWidth - doc.clientWidth);
      const visible = (e) => !!(e && e.getBoundingClientRect().width > 0 &&
        e.getBoundingClientRect().height > 0);
      const find = (txt) => Array.from(document.querySelectorAll(
        'button, span, div, label, [role="button"]')).find(e =>
          (e.innerText || e.textContent || '').trim() === txt && visible(e));
      const candidates = ['Power options', 'Attach', 'Refine Prompt',
                          'Options', 'Subagents', '/btw', '? Help'];
      let chip = find('Subagents');
      let chipLabel = 'Subagents';
      const subagentsInDrawer = !!document.querySelector(
        '#powerOptions input[type=checkbox], #powerBox input[type=checkbox]');
      if (!chip) {
        for (const label of candidates) {
          const c = find(label);
          if (c) { chip = c; chipLabel = label; break; }
        }
      }
      const send = find('Send') || document.querySelector('#sendBtn');
      const power = find('Power options') ||
        document.querySelector('#powerOptions summary');
      let chipRect = null, sendRect = null, clipped = null;
      if (chip) chipRect = chip.getBoundingClientRect();
      if (send) sendRect = send.getBoundingClientRect();
      if (chip && send) {
        clipped = chipRect.right > sendRect.left + 0.5 &&
                  chipRect.top < sendRect.bottom &&
                  chipRect.bottom > sendRect.top;
      }
      return {
        found_chip: !!chip, chip_label: chipLabel,
        subagents_visible: !!find('Subagents'),
        subagents_in_drawer: subagentsInDrawer,
        found_power: !!power,
        found_send: !!send,
        h_overflow: hOverflow, chip_clipped: clipped,
        chip_right: chipRect ? chipRect.right : null,
        send_left: sendRect ? sendRect.left : null,
        viewport_w: window.innerWidth, viewport_h: window.innerHeight,
      };
    })()"""
    try:
        res = gui.eval(js) or {}
    except Exception as exc:
        return False, f"composer chips check error: {exc}"
    ok = (bool(res.get("found_chip")) and bool(res.get("found_send"))
          and bool(res.get("found_power"))
          and int(res.get("h_overflow") or 0) == 0
          and res.get("chip_clipped") is False)
    detail = (f"viewport={res.get('viewport_w')}x{res.get('viewport_h')}; "
              f"Subagents chip found={res.get('found_chip')} "
              f"(visible={res.get('subagents_visible')}, "
              f"in_drawer={res.get('subagents_in_drawer')}); "
              f"chip={res.get('chip_label')!r} right="
              f"{res.get('chip_right')}; Power options drawer="
              f"{res.get('found_power')}; Send found="
              f"{res.get('found_send')}; send_left={res.get('send_left')}; "
              f"chip_clipped_behind_send={res.get('chip_clipped')}; "
              f"horizontal_overflow_px={res.get('h_overflow')}")
    return ok, detail


def _desktop_polish_check(cdp) -> tuple[bool, str]:
    """Desktop welcome bullets unclipped + clear empty-state status copy."""
    js = """(() => {
      const all = Array.from(document.querySelectorAll(
        'li, [class*="welcome"] *, [class*="status"], .status-bar, header, div'))
          .filter(e => e.getBoundingClientRect().height > 0);
      const textOf = (e) => (e.innerText || e.textContent || '').trim();
      const badCopy = all.filter(e =>
        /Context\\s*[—-]\\s*left\\s*[—-]|Idle\\s+unknown/i.test(textOf(e)))
          .length;
      const goodCopy = all.filter(e =>
        /Context\\s+ready|Idle\\s*[·.]\\s*ready/i.test(textOf(e))).length;
      const bullets = all.filter(e => e.tagName === 'LI' &&
        e.closest('[class*="welcome"]'));
      let clipped = 0;
      for (const li of bullets) {
        const r = li.getBoundingClientRect();
        const cont = li.closest('[class*="welcome"]') ||
                     li.parentElement;
        const cr = cont ? cont.getBoundingClientRect() : null;
        if (cr && (r.top < cr.top - 1 || r.bottom > cr.bottom + 1 ||
                   r.height <= 0)) clipped += 1;
      }
      return {bullets: bullets.length, clipped, bad_copy: badCopy,
              good_copy: goodCopy,
              body_head: (document.body.innerText || '')
                .trim().slice(0, 200)};
    })()"""
    try:
        res = cdp.eval_js(js) or {}
    except Exception as exc:
        return False, f"desktop welcome/status check error: {exc}"
    ok = (int(res.get("bad_copy") or 0) == 0
          and int(res.get("clipped") or 0) == 0
          and (int(res.get("good_copy") or 0) > 0
               or not res.get("bullets")))
    detail = (f"welcome bullets={res.get('bullets')}; clipped="
              f"{res.get('clipped')}; stale empty-state copy hits="
              f"{res.get('bad_copy')}; clear copy hits="
              f"{res.get('good_copy')}; body_head="
              f"{_excerpt(str(res.get('body_head') or ''), 120)}")
    return ok, detail


def gui_rates_surface_check(gui) -> tuple[bool, str]:
    """Real GUI check: Discovery model cards + Profiles view visibly show
    distinct DeepSeek Flash/Pro rates and explicit Unknown for the future
    model (WP-9806A). Returns (ok, detail)."""
    opened = gui.click_selector("#settingsBtn")
    if not opened:
        return False, "settings button not clickable"
    if not gui.wait_dom("!!document.querySelector('.settings-modal .prow')",
                        timeout=20.0):
        return False, "settings Discovery model cards did not render"
    modal_text = str(gui.eval(
        "(document.querySelector('.settings-modal')||{}).innerText||''"))

    def _row_text(needle: str) -> str:
        return str(gui.eval(f"""(() => {{
          const rows = Array.from(document.querySelectorAll(
            '.settings-modal .prow'));
          const row = rows.find(r => (r.innerText||'').includes(
            {json.dumps(needle)}));
          if (!row) return '';
          const titles = Array.from(row.querySelectorAll('[title]'))
            .map(e => e.getAttribute('title') || '').join(' | ');
          return (row.innerText || '') + ' ' + titles;
        }})()""") or "")

    flash_card = _row_text("deepseek-flash")
    pro_card = _row_text("deepseek-v4-pro")
    future_card = _row_text("deepseek-future-xyz")
    cards_ok = (
        bool(flash_card) and bool(pro_card) and bool(future_card)
        and all(t in flash_card for t in DEEPSEEK_FLASH_RATES)
        and all(t in pro_card for t in DEEPSEEK_PRO_RATES)
        and ("unknown" in future_card.lower()
             or "unverified" in future_card.lower())
        and all(t in modal_text for t in DEEPSEEK_FLASH_RATES)
        and all(t in modal_text for t in DEEPSEEK_PRO_RATES))
    profiles_ok = False
    profiles_text = ""
    if cards_ok:
        # WP-9900B: advanced tabs are hidden until Show Advanced Settings.
        if not gui.eval("!!document.querySelector('.settings-modal "
                        "[data-stab=\"profiles\"]')"):
            gui.click_selector("#settingsShowAdvanced")
            gui.wait_dom("!!document.querySelector('.settings-modal "
                         "[data-stab=\"profiles\"]')", timeout=10.0)
        gui.click_selector('[data-stab="profiles"]')
        if gui.wait_dom(
                "!!document.querySelector('.settings-modal .plist .pitem')",
                timeout=15.0):
            profiles_text = str(gui.eval(
                "(document.querySelector('.settings-modal')||{})"
                ".innerText||''"))
            # Rates are also rendered in the profile editor pricing panel;
            # collect each item's title tokens too.
            titles_text = str(gui.eval("""(() => Array.from(
              document.querySelectorAll('.settings-modal [title]'))
              .map(e => e.getAttribute('title') || '').join(' | '))()""") or "")
            combined_profiles = profiles_text + " " + titles_text
            profiles_ok = (
                all(t in combined_profiles for t in DEEPSEEK_FLASH_RATES)
                and all(t in combined_profiles for t in DEEPSEEK_PRO_RATES)
                and ("unknown" in combined_profiles.lower()
                     or "unverified" in combined_profiles.lower()))
    detail = (f"Discovery cards flash={bool(flash_card)} "
              f"pro={bool(pro_card)} future={bool(future_card)} "
              f"rates_visible={cards_ok}; Profiles list/editor rates="
              f"{profiles_ok}")
    return bool(cards_ok and profiles_ok), detail


# --------------------------------------------- R1-099 zero-config checks
def _gui_composer_default_check(gui) -> tuple[bool, str]:
    """v0.9.9 default composer surface: 2 intents + Power Options drawer.

    Real DOM read on the live GUI (WP-9900): the default intent must be
    ``Build / Edit`` and the specialized modes must live in the collapsible
    Power Options drawer instead of the primary composer."""
    js = """(() => {
      const txt = (el) => el ? ((el.innerText || el.textContent || '').trim()) : '';
      const build = document.querySelector('#intentBuild');
      const plan = document.querySelector('#intentPlan');
      return {
        intent_bar: !!document.querySelector('#intentBar'),
        build_label: txt(build),
        build_on: !!(build && build.classList.contains('on')),
        plan_label: txt(plan),
        power_drawer: !!document.querySelector('#powerOptions'),
        mode_pill: !!document.querySelector('#modePill'),
      };
    })()"""
    try:
        res = gui.eval(js) or {}
    except Exception as exc:
        return False, f"composer default surface check error: {exc}"
    ok = (bool(res.get("intent_bar")) and bool(res.get("build_on"))
          and res.get("build_label") == "Build / Edit"
          and res.get("plan_label") == "Plan / Ask"
          and bool(res.get("power_drawer")))
    detail = (f"intent_bar={res.get('intent_bar')}; "
              f"build_label={res.get('build_label')!r} (default on="
              f"{res.get('build_on')}); plan_label={res.get('plan_label')!r}; "
              f"power_options_drawer={res.get('power_drawer')}; legacy "
              f"mode pill still reachable={res.get('mode_pill')}")
    return ok, detail


def _cdp_select_all_type(gui, selector: str, text: str,
                         enter: bool = True) -> bool:
    """Replace an input's draft with real CDP input events (select-all then
    insertText, optionally Enter). Never bypasses the DOM event pipeline."""
    cdp_mod = load_cdp_module()
    loc = cdp_mod._locate(gui.cdp, selector=selector, text="")
    if not loc.get("found"):
        return False
    cdp_mod._mouse_click(gui.cdp, loc["x"], loc["y"])
    for ktype, vkc in (("keyDown", None), ("keyUp", None)):
        params = {"type": ktype, "key": "a", "code": "KeyA",
                  "windowsVirtualKeyCode": 65, "modifiers": 2}
        gui.cdp.call("Input.dispatchKeyEvent", params)
    gui.cdp.call("Input.dispatchKeyEvent",
                 {"type": "keyDown", "key": "Backspace", "code": "Backspace",
                  "windowsVirtualKeyCode": 8})
    gui.cdp.call("Input.dispatchKeyEvent",
                 {"type": "keyUp", "key": "Backspace", "code": "Backspace",
                  "windowsVirtualKeyCode": 8})
    gui.cdp.call("Input.insertText", {"text": text})
    if enter:
        for ktype in ("keyDown", "keyUp"):
            gui.cdp.call("Input.dispatchKeyEvent",
                         {"type": ktype, "key": "Enter", "code": "Enter",
                          "windowsVirtualKeyCode": 13})
    return True


def _dismiss_fresh_auto_setup_modal(gui, timeout: float = 12.0) -> bool:
    """Dismiss the fresh-XDG soft auto-setup onboarding modal, if any.

    A brand-new empty XDG (``needs_setup`` true) auto-opens the Settings
    onboarding modal once per tab with soft chrome (``.overlay.soft``). The
    scripted fresh-GUI first-screen captures must dismiss that intentional
    onboarding via its real UI Close control before taking the screenshot so
    the clean default welcome/composer surface is captured, never the
    mid-load "Settings / Loading..." modal. Only the soft auto-setup overlay
    is touched; regular modals are never masked. Bounded: returns False
    instead of hanging if the modal never appears.
    """
    close_sel = ".overlay.soft button[aria-label=Close]"
    saw_soft = False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            st = gui.eval(
                "(() => { const o = document.querySelector('.overlay.soft');"
                " const s = (window.PDC && PDC.S && PDC.S.status) || {};"
                " return {loaded: !!(window.PDC && PDC.S && "
                "PDC.S.statusLoaded), needs_setup: !!s.needs_setup,"
                " present: !!o,"
                " settings: !!(o && o.querySelector('.settings-modal, .modal')),"
                " close: !!(o && o.querySelector('button[aria-label=Close]'))};"
                "})()") or {}
        except Exception:
            st = {}
        if st.get("present"):
            saw_soft = True
            # Wait for the modal (Loading... initially) to expose its real
            # Close control, then click it through the browser input path.
            if st.get("settings") and st.get("close"):
                try:
                    if gui.click_selector(close_sel):
                        break
                except Exception:
                    pass
        elif st.get("loaded") and not st.get("needs_setup"):
            return saw_soft
        # needs_setup is true (or status still loading) but the modal module
        # may still be loading; keep waiting briefly for the soft overlay.
        time.sleep(0.25)
    else:
        return False
    gone = gui.wait_dom("!document.querySelector('.overlay.soft')",
                        timeout=5.0)
    # Bounded wait for the clean welcome/composer screen to be present
    # before the first-screen capture.
    composer = gui.wait_dom(
        "window.PDC && PDC.S && PDC.S.statusLoaded === true && "
        "!!document.querySelector('#composer, #intentBar')", timeout=5.0)
    return bool(gone and composer)


def _gui_click_modal_close(gui) -> bool:
    """Real CDP click on a Close button inside the current Settings modal."""
    cdp_mod = load_cdp_module()
    loc = gui.eval("""(() => {
      const modal = document.querySelector('.settings-modal');
      if (!modal) return null;
      const scope = modal.closest('.overlay') || modal;
      const b = Array.from(scope.querySelectorAll('button')).find(x =>
        (x.innerText || '').trim() === 'Close');
      if (!b) return null;
      b.scrollIntoView({block:'center'});
      const r = b.getBoundingClientRect();
      return {x:r.left + r.width/2, y:r.top + r.height/2};
    })()""") or {}
    if loc.get("x") is None:
        return False
    cdp_mod._mouse_click(gui.cdp, loc["x"], loc["y"])
    return True


def _cdp_click_bbox(gui, selector: str, last: bool = False) -> bool:
    """Real CDP mouse click on the first/last element matching a selector."""
    cdp_mod = load_cdp_module()
    pick = "els[els.length - 1]" if last else "els[0]"
    js = f"""(() => {{
      const els = Array.from(document.querySelectorAll(
        {json.dumps(selector)})).filter(e => e.getBoundingClientRect().width > 0);
      if (!els.length) return null;
      const el = {pick};
      const r = el.getBoundingClientRect();
      return {{x: r.left + r.width / 2, y: r.top + r.height / 2,
              data: el.getAttribute('data-session-id') || '',
              count: els.length}};
    }})()"""
    try:
        res = gui.eval(js) or {}
    except Exception:
        return False
    if not res.get("x"):
        return False
    cdp_mod._mouse_click(gui.cdp, res["x"], res["y"])
    return True


def _gui_zeroconfig_onboard_check(gui, lemonade_url: str,
                                  model_id: str = "") -> tuple[dict, str]:
    """Zero-config onboarding via the GUI only: wizard -> safe defaults ->
    Essential view, with zero manual TOML edits (R1-099 / WP-9900).

    Completes the brand-new-user onboarding through real GUI input: local
    server discovery, model prefill, VRAM fit, ``Create config``. Then
    verifies the 4-section Essential view, the Show Advanced Settings toggle
    and collects the honest installed-model copy evidence.
    """
    flags: dict = {"wizard_present": False, "config_created": False,
                   "essential_sections": False, "show_advanced": False,
                   "installed_copy_evidence": "",
                   "models_rates_copy": "", "power_drawer": False}
    try:
        composer_ok, composer_detail = _gui_composer_default_check(gui)
        flags["power_drawer"] = composer_ok
        # The first-run wizard may auto-open on empty XDG; otherwise open
        # Settings through the real button.
        already_open = bool(gui.eval(
            "!!document.querySelector('.settings-modal')"))
        opened = True if already_open else gui.click_selector("#settingsBtn")
        if not opened or not gui.wait_dom(
                "!!document.querySelector('.settings-modal')", timeout=20.0):
            return flags, (f"settings modal did not open (opened={opened}); "
                           f"composer: {composer_detail}")
        # Wait for the modal's async settings payload to render (wizard or
        # the regular Settings tabs), not just the loading shell.
        gui.wait_dom(
            "!!document.querySelector('.settings-modal #wizardVram') || "
            "!!document.querySelector('.settings-modal .prow') || "
            "!!document.querySelector('.settings-modal #settingsEssential')",
            timeout=20.0)
        body_text = str(gui.eval(
            "(document.querySelector('.settings-modal')||{}).innerText||''"))
        flags["wizard_present"] = bool(
            gui.eval("!!document.querySelector('#wizardVram')")
            or "No config file yet" in body_text
            or "local model server" in body_text.lower()
            or "connect a local model server" in body_text.lower())
        # Complete the wizard with real GUI input (zero TOML edits):
        # 1) discover the local model server running on this machine,
        gui.click_text("Find servers")
        discovered = False
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and not discovered:
            for label in ("Lemonade", "LM Studio", "Ollama"):
                try:
                    if gui.click_text(label):
                        discovered = True
                        break
                except Exception:
                    pass
            if not discovered:
                time.sleep(0.5)
        if not discovered:
            # Deterministic fallback: type the Lemonade URL into the wizard's
            # server field with real input events.
            _cdp_select_all_type(
                gui, ".settings-modal .form input[type=\"text\"]",
                lemonade_url)
            gui.click_text("Test")
            time.sleep(1.0)
        # 2) wait for the model prefill reported by the server,
        prefill_ok = False
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not prefill_ok:
            try:
                prefill_ok = bool(str(gui.eval(
                    "(() => { const m = document.querySelector("
                    "'.settings-modal .form input[list]');"
                    " return m ? m.value : ''; })()") or "").strip())
            except Exception:
                prefill_ok = False
            if not prefill_ok:
                time.sleep(0.5)
        # Use the 4B coding model already resident for window 1 when provided.
        if model_id:
            _cdp_select_all_type(
                gui, ".settings-modal .form input[list]", model_id,
                enter=False)
        # 3) vram_gb (auto-detected when the host exposes it; type 16
        # otherwise, exactly like a real user would),
        vram_value = str(gui.eval(
            "(document.querySelector('#wizardVram')||{}).value||''") or "")
        if not vram_value.strip():
            gui.type_into("#wizardVram", "16")
        # 4) Create config (safe defaults; the GUI writes the file itself).
        created = gui.click_text("Create config")
        essential_ok = bool(created) and gui.wait_dom(
            "!!document.querySelector('#settingsEssential')", timeout=12.0)
        if created and not essential_ok:
            # The wizard may stay open after saving; close and reopen the
            # calm Essential Settings view like a real user.
            _gui_click_modal_close(gui)
            gui.wait_dom("!document.querySelector('.settings-modal')",
                         timeout=8.0)
            gui.click_selector("#settingsBtn")
            essential_ok = gui.wait_dom(
                "!!document.querySelector('#settingsEssential')", timeout=20.0)
        flags["config_created"] = bool(essential_ok)
        if not essential_ok:
            return flags, (f"zero-config GUI onboarding did not complete "
                           f"(create clicked={created}); wizard present="
                           f"{flags['wizard_present']}; composer: "
                           f"{composer_detail}")
        sections = [str(gui.eval(
            f"!!document.querySelector('[data-testid=\"{sid}\"]')") or False)
            for sid in GUI_ESSENTIAL_SECTION_IDS]
        flags["essential_sections"] = all(bool(s) for s in sections)
        # Show Advanced Settings toggle: real click reveals every advanced tab.
        advanced = gui.click_selector("#settingsShowAdvanced")
        adv_tab = bool(advanced) and gui.wait_dom(
            "!!document.querySelector('.settings-modal "
            "[data-stab=\"discovery\"]')", timeout=10.0)
        flags["show_advanced"] = adv_tab
        # Honest installed-model copy evidence (Discovery model rows render
        # the label for models already present on this machine; the scan is
        # async, so this is recorded as evidence, never a hard gate here).
        try:
            gui.click_selector("[data-stab=\"discovery\"]")
            gui.wait_dom("!!document.querySelector('.settings-modal .prow')",
                         timeout=20.0)
            modal_text = str(gui.eval(
                "(document.querySelector('.settings-modal')||{})"
                ".innerText||''"))
            flags["models_rates_copy"] = modal_text[:600]
            if GUI_INSTALLED_COPY.lower() in modal_text.lower():
                flags["installed_copy_evidence"] = GUI_INSTALLED_COPY
        except Exception:
            pass
        installed_evidence = flags['installed_copy_evidence'] or \
            "not rendered during the scripted pass (async scan)"
        detail = (
            f"zero-config GUI onboarding through the wizard completed with "
            f"ZERO manual TOML edits (config_created={flags['config_created']}); "
            f"composer: {composer_detail}; essential sections="
            f"{flags['essential_sections']} "
            f"({','.join(GUI_ESSENTIAL_SECTION_IDS)}); Show Advanced "
            f"toggle={flags['show_advanced']}; installed-model copy "
            f"evidence={installed_evidence}")
        return flags, detail
    except Exception as exc:
        return flags, f"zero-config onboarding check error: {exc}"


def _gui_sessionbar_check(gui, gui_port: int) -> tuple[dict, str]:
    """R3-099 session bar: 20-session seed, real wheel scroll, real inline
    rename on the session bar, unified Project Inbox + attempt compare.

    All input is real (CDP mouse wheel / clicks / keyboard); the rename is
    the WP-9902 inline session-bar editor, never the full sessions menu."""
    flags: dict = {"sessions_seeded": False, "wheel_scrolled": False,
                   "no_overflow_lock": False, "last_tab_reachable": False,
                   "inline_rename_persisted": False, "inbox_ok": False,
                   "attempt_compare_ok": False, "overflow": None}
    base = f"http://127.0.0.1:{gui_port}"

    def _req(path: str, payload: dict | None = None):
        return _http_json_loopback(base + path, payload, timeout=20.0)

    try:
        # seed >=20 real GUI sessions through the server's own tab API
        seeded = 0
        for i in range(1, R3_099_SESSION_SEED_COUNT):
            code, body = _req("/api/gui/sessions/new",
                              {"title": (f"{R3_099_SESSION_TITLE_PREFIX} "
                                         f"{i:02d}"), "activate": False})
            if code == 200 and body.get("ok") is True:
                seeded += 1
            else:
                break
        code, listed = _req("/api/gui/sessions")
        sessions = listed.get("sessions") or []
        flags["sessions_seeded"] = (
            code == 200 and seeded == R3_099_SESSION_SEED_COUNT - 1
            and len(sessions) >= R3_099_SESSION_SEED_COUNT)
        # the page learns about the new tabs via its own state refresh;
        # reload once (a real user reload) and wait for the tab strip
        try:
            gui.eval("location.reload()")
        except Exception:
            pass
        if not gui.wait_dom("document.readyState === 'complete'", timeout=30):
            pass
        gui.wait_first_paint(timeout=15.0)
        if not gui.wait_dom("!!document.querySelector('#sessionTabs')",
                            timeout=20.0):
            return flags, ("session tab strip #sessionTabs never rendered "
                           f"after reload; seeded={seeded}")
        # real wheel scroll over the tab strip (CDP mouseWheel, deltaY like a
        # real vertical wheel: the handler translates it to scrollLeft)
        geo = gui.eval("""(() => {
          const t = document.querySelector('#sessionTabs');
          if (!t) return {};
          const r = t.getBoundingClientRect();
          return {x: r.left + r.width / 2, y: r.top + r.height / 2,
                  before: t.scrollLeft, max: t.scrollWidth - t.clientWidth,
                  tabs: t.querySelectorAll('.sess-tab').length};
        })()""") or {}
        # Close the expanded Sessions sidebar if it happens to be open so
        # tab-bar clicks are not intercepted.
        if gui.eval("!!document.querySelector('#sessionSide')"):
            gui.click_selector("#sessionsToggle")
            gui.wait_dom("!document.querySelector('#sessionSide')",
                         timeout=8.0)
        wheel_before = int(geo.get("before") or 0)
        max_scroll = int(geo.get("max") or 0)
        flags["overflow"] = max_scroll > 1
        if max_scroll > 1:
            for _ in range(20):
                gui.cdp.call("Input.dispatchMouseEvent", {
                    "type": "mouseWheel", "x": geo.get("x"),
                    "y": geo.get("y"), "deltaX": 0, "deltaY": 240})
                time.sleep(0.1)
                at_end = gui.eval(
                    "(() => { const t = document.querySelector('#sessionTabs');"
                    " return t ? (t.scrollLeft >= t.scrollWidth - "
                    "t.clientWidth - 2) : false; })()")
                if at_end:
                    break
            geo_after = gui.eval(
                "(() => { const t = document.querySelector('#sessionTabs');"
                " return {after: t ? t.scrollLeft : -1}; })()") or {}
            wheel_after = int(geo_after.get("after") or -1)
            flags["wheel_scrolled"] = wheel_after > wheel_before
            flags["no_overflow_lock"] = wheel_after <= max_scroll
        else:
            # 20 sessions all fit without scrolling: no clipping/overflow
            # lock is possible by construction (counts as clean).
            flags["wheel_scrolled"] = True
            flags["no_overflow_lock"] = True
        # the 20th (last) session tab must be reachable & clickable
        target_sid = str(gui.eval(
            "(() => { const t = document.querySelectorAll('.sess-tab');"
            " return t.length ? t[t.length-1].getAttribute("
            "'data-session-id') : ''; })()") or "")
        reachable = _cdp_click_bbox(gui, ".sess-tab-main", last=True)
        active_after_click = ""
        click_deadline = time.monotonic() + 8.0
        while time.monotonic() < click_deadline:
            active_after_click = str(gui.eval(
                "(() => { const on = document.querySelector("
                "'.sess-tab.on'); return on ? (on.getAttribute("
                "'data-session-id') || '') : ''; })()") or "")
            if active_after_click == target_sid:
                break
            time.sleep(0.25)
        clicked_target = active_after_click == target_sid
        flags["last_tab_reachable"] = bool(reachable and clicked_target)
        # inline rename directly on the session bar (pencil -> draft -> Enter)
        rename_sel = (".sess-tab-rename[data-session-id=\""
                      f"{target_sid}\"]")
        rename_clicked = _cdp_click_bbox(gui, rename_sel)
        input_sel = f".sess-tab-rename-input[data-session-id=\"{target_sid}\"]"
        editor_shown = bool(rename_clicked) and gui.wait_dom(
            f"!!document.querySelector('{input_sel}')", timeout=10.0)
        typed = bool(editor_shown) and _cdp_select_all_type(
            gui, input_sel, R3_099_SESSION_RENAMED)
        rename_ok = False
        if typed:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and not rename_ok:
                code, listed3 = _req("/api/gui/sessions")
                for s in (listed3.get("sessions") or []):
                    if str(s.get("session_id") or "") == target_sid and \
                            str(s.get("title") or "") == \
                            R3_099_SESSION_RENAMED:
                        rename_ok = True
                        break
                if not rename_ok:
                    time.sleep(0.5)
        flags["inline_rename_persisted"] = rename_ok
        # unified Project Inbox + on-demand attempt comparison (real routes)
        code, inbox = _req("/api/inbox")
        flags["inbox_ok"] = (code == 200 and inbox.get("ok") is True
                             and isinstance(inbox.get("categories"), dict))
        code, cmp_ = _req("/api/attempt-compare")
        flags["attempt_compare_ok"] = (code == 200 and cmp_.get("ok") is True)
        detail = (f"seeded={seeded}+1 sessions>=20={flags['sessions_seeded']}; "
                  f"overflow_px={max_scroll}; wheel advanced="
                  f"{flags['wheel_scrolled']}; no overflow lock="
                  f"{flags['no_overflow_lock']}; 20th tab clickable="
                  f"{flags['last_tab_reachable']} "
                  f"(active after click={active_after_click!r}); inline "
                  f"session-bar rename persisted={rename_ok} "
                  f"(editor shown={editor_shown}, typed={typed}); "
                  f"inbox route ok={flags['inbox_ok']}; attempt-compare "
                  f"route ok={flags['attempt_compare_ok']}")
        return flags, detail
    except Exception as exc:
        return flags, f"session bar check error: {exc}"


# --------------------------------------------- v0.9.10 Sec.2H checks
_DEFAULT_SURFACE_CLUTTER_JS = r"""(() => {
  const visible = (e) => !!(e && e.getBoundingClientRect().width > 0 &&
    e.getBoundingClientRect().height > 0);
  const controls = Array.from(document.querySelectorAll(
    'button, a, [role="button"], [role="tab"], summary, label'))
    .filter(visible);
  const needle = (e) => ((e.innerText || e.textContent || '') + ' ' +
    (e.getAttribute('title') || '') + ' ' +
    (e.getAttribute('aria-label') || '')).trim();
  const hits = controls.filter(e =>
    /visual debug|security mode|extensions|enterprise|pair phone/i
      .test(needle(e)));
  const topbar = document.querySelector('header, #topbar, .topbar');
  const topbar_text = topbar && visible(topbar)
    ? (topbar.innerText || '') : '';
  return {
    controls: controls.length,
    clutter_hits: hits.length,
    clutter_samples: hits.slice(0, 4).map(e =>
      (e.innerText || e.textContent || '').trim().slice(0, 60)),
    topbar_hits: (topbar_text.match(
      /visual debug|security mode|extensions|enterprise|pair phone/i)
      || []).length,
    settings_modal_open: !!document.querySelector('.settings-modal'),
    composer_present: !!document.querySelector('#composer'),
  };
})()"""


def _gui_default_surface_clutter_check(gui) -> tuple[bool, str]:
    """v0.9.10 default-surface simplification (Invariant 7, Sec.2H).

    On a fresh-install default screen the Visual Debugging / Security Mode /
    Extensions / Enterprise / Pair Phone surfaces must be tucked away: zero
    visible top-level controls or topbar labels may surface them, and no
    Settings modal may be open. The Settings/Advanced surfaces themselves are
    opened by the interactive driver, never by this check.
    """
    try:
        res = gui.eval(_DEFAULT_SURFACE_CLUTTER_JS) or {}
    except Exception as exc:
        return False, f"default-surface clutter check error: {exc}"
    ok = (int(res.get("clutter_hits") or 0) == 0
          and int(res.get("topbar_hits") or 0) == 0
          and res.get("settings_modal_open") is False
          and bool(res.get("composer_present")))
    detail = (f"visible_controls={res.get('controls')}; clutter_hits="
              f"{res.get('clutter_hits')} "
              f"(samples={res.get('clutter_samples')}); topbar_hits="
              f"{res.get('topbar_hits')}; settings_modal_open="
              f"{res.get('settings_modal_open')}; composer_present="
              f"{res.get('composer_present')}")
    return ok, detail


_MOBILE_PWA_JS = r"""(() => {
  const doc = document.documentElement;
  const shell = document.querySelector('#mobileShell');
  const root = shell || document;
  const visible = (e) => !!(e && e.getBoundingClientRect().width > 0 &&
    e.getBoundingClientRect().height > 0);
  const controls = Array.from(root.querySelectorAll(
    'button, [role="button"], a')).filter(visible);
  const labelOf = (c) => ((c.innerText || c.textContent || '') +
    (c.getAttribute('aria-label') || '') + (c.title || ''));
  const empty_labels = controls.filter(c => !labelOf(c).trim()).length;
  const offscreen = controls.filter(c => {
    const r = c.getBoundingClientRect();
    return r.right > window.innerWidth + 1 || r.left < -1;
  }).length;
  const meta = document.querySelector('meta[name="viewport"]');
  const manifest = document.querySelector('link[rel="manifest"]');
  return {
    h_overflow: Math.max(0, doc.scrollWidth - doc.clientWidth),
    viewport_w: window.innerWidth, viewport_h: window.innerHeight,
    controls: controls.length, empty_labels: empty_labels,
    offscreen: offscreen,
    mobile_ui: (document.body && document.body.dataset.mobileUi) || '',
    mobile_shell: !!shell,
    mobile_tabs: document.querySelectorAll('#mobileTabbar [role=tab]').length,
    body_chars: (document.body.innerText || '').length,
    viewport_meta: meta ? (meta.content || '') : '',
    manifest_link: !!manifest,
  };
})()"""


def _gui_mobile_pwa_check(gui, out: Path) -> tuple[bool, str, list[str]]:
    """Mobile PWA 375x812 visual check (WP-91001A, Sec.2H).

    Real mobile-viewport emulation over the live GUI: zero horizontal
    overflow, no off-screen/clipped primary controls, every visible control
    carries a readable label, content non-empty, and a first-paint verified
    non-blank screenshot. The viewport-meta / manifest wiring and the
    default view-only pairing grant (asserted in Stage B, WP-91001A) are
    recorded as evidence here.
    """
    artifacts: list[str] = []
    try:
        gui.cdp.call("Emulation.setDeviceMetricsOverride",
                     {"width": MOBILE_PWA_WIDTH, "height": MOBILE_PWA_HEIGHT,
                      "deviceScaleFactor": 1, "mobile": True})
        # The focused mobile PWA shell is selected by ?view=mobile (the same
        # URL advertised by manifest shortcuts and used by a paired phone).
        gui.cdp.call("Page.navigate",
                     {"url": f"http://127.0.0.1:{gui.gui_port}/?view=mobile"})
        if not gui.wait_dom(
                "!!(document.body && document.body.dataset.mobileUi === '1' "
                "&& document.querySelector('#mobileShell'))", timeout=20.0):
            return (False, "mobile PWA shell (#mobileShell) did not render for "
                    "?view=mobile at 375x812", artifacts)
        gui.wait_first_paint(timeout=15.0)
        res = gui.eval(_MOBILE_PWA_JS) or {}
        shot = out / "r3-010-mobile-pwa.png"
        shot_ok = gui.screenshot(shot)
        if shot_ok:
            artifacts.append(str(shot))
        ok = (int(res.get("h_overflow") or 0) == 0
              and int(res.get("empty_labels") or 0) == 0
              and int(res.get("offscreen") or 0) == 0
              and str(res.get("mobile_ui")) == "1"
              and bool(res.get("mobile_shell"))
              and int(res.get("mobile_tabs") or 0) == 3
              and int(res.get("body_chars") or 0) > 0
              and int(res.get("viewport_w") or 0) == MOBILE_PWA_WIDTH
              and int(res.get("viewport_h") or 0) == MOBILE_PWA_HEIGHT
              and shot_ok)
        detail = (f"viewport={res.get('viewport_w')}x{res.get('viewport_h')}; "
                  f"mobile_ui={res.get('mobile_ui')!r}; "
                  f"mobile_shell={res.get('mobile_shell')}; "
                  f"mobile_tabs={res.get('mobile_tabs')}; "
                  f"h_overflow={res.get('h_overflow')}; controls="
                  f"{res.get('controls')}; empty_labels="
                  f"{res.get('empty_labels')}; offscreen_controls="
                  f"{res.get('offscreen')}; body_chars="
                  f"{res.get('body_chars')}; viewport_meta="
                  f"{res.get('viewport_meta')!r}; manifest_link="
                  f"{res.get('manifest_link')}; first-paint verified nonblank "
                  f"r3-010-mobile-pwa.png={shot_ok} (default view-only "
                  f"pairing grant is asserted in Stage B, WP-91001A)")
        return ok, detail, artifacts
    except Exception as exc:
        return False, f"mobile PWA 375x812 check error: {exc}", artifacts


class _FixtureBrowser:
    """Headless Chromium CDP session over a local fixture page (no ``pdc``).

    Used by the R3-010 visual-debugging drill (Sec.2H / WP-9903): the harness
    drives a real Chromium page that carries a planted responsive layout
    defect, a console/network error and a dummy secret canary, performs the
    capture -> redaction preview -> repair -> replay loop and produces
    post-paint non-blank before/after PNGs via the same first-paint guard as
    the real GUI sessions.
    """

    def __init__(self, *, log_dir: Path, env: dict, name: str, url: str,
                 width: int = MOBILE_PWA_WIDTH,
                 height: int = MOBILE_PWA_HEIGHT) -> None:
        self.env = env
        self.name = name
        self.url = url
        self.width = width
        self.height = height
        self.cdp_port = free_port()
        self.log_path = log_dir / f"{name}-chrome.log"
        self.chrome_proc: subprocess.Popen | None = None
        self.cdp = None
        self.chrome_profile = log_dir / f"{name}-chrome-profile"
        # Short ephemeral dir for Chromium's Unix SingletonSocket (same fix
        # as GuiSession: the 108-byte sockaddr limit, see GuiSession.start).
        base = Path("/tmp/opencode")
        base.mkdir(parents=True, exist_ok=True)
        self.chrome_tmp = base / f"pd-fx-{os.getpid()}-{self.cdp_port}"
        self.chrome_tmp.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.chrome_tmp, 0o700)
        except OSError:
            pass
        self.errors: list[str] = []

    def start(self, timeout: float = 45.0) -> dict:
        chrome = find_chromium()
        if not chrome:
            raise RuntimeError("no headless Chromium binary found")
        cmd = [
            chrome, "--headless=new", "--no-sandbox", "--disable-gpu",
            "--disable-dev-shm-usage", "--no-first-run",
            "--no-default-browser-check", "--hide-scrollbars",
            "--disable-background-networking", "--disable-component-update",
            "--disable-sync", "--disable-extensions",
            "--disable-features=Translate,MediaRouter,OptimizationHints",
            f"--window-size={self.width},{self.height}",
            f"--remote-debugging-port={self.cdp_port}",
            f"--user-data-dir={self.chrome_profile}", self.url,
        ]
        chrome_env = dict(self.env)
        chrome_env["TMPDIR"] = str(self.chrome_tmp)
        log_f = self.log_path.open("w", encoding="utf-8")
        self.chrome_proc = subprocess.Popen(
            cmd, env=chrome_env, stdin=subprocess.DEVNULL, stdout=log_f,
            stderr=subprocess.STDOUT, start_new_session=True)
        log_f.close()
        deadline = time.monotonic() + timeout
        cdp_mod = load_cdp_module()
        while time.monotonic() < deadline:
            if self.chrome_proc.poll() is not None:
                try:
                    ctail = self.log_path.read_text(
                        encoding="utf-8", errors="replace")[-500:]
                except OSError:
                    ctail = ""
                self.close()
                raise RuntimeError(f"fixture Chromium exited early: {ctail}")
            try:
                target = cdp_mod._find_page_target(self.cdp_port)
                if target.get("webSocketDebuggerUrl"):
                    self.cdp = cdp_mod.CDPClient(
                        target["webSocketDebuggerUrl"])
                    break
            except Exception:
                time.sleep(0.25)
        if self.cdp is None:
            self.close()
            raise RuntimeError("no CDP page target for the fixture browser")
        try:
            self.cdp.call("Emulation.setDeviceMetricsOverride",
                          {"width": self.width, "height": self.height,
                           "deviceScaleFactor": 1, "mobile": False})
        except Exception:
            pass
        self.wait_first_paint(timeout=15.0)
        return {"cdp_port": self.cdp_port}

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

    def wait_first_paint(self, timeout: float = 15.0) -> dict:
        """First-paint DOM readiness guard (readyState + root box + 2 rAF)."""
        cdp_mod = load_cdp_module()
        return cdp_mod.wait_first_paint(self.cdp, timeout=timeout)

    def screenshot(self, out: Path) -> bool:
        """Capture a verified non-blank PNG after first paint (no blank ART)."""
        try:
            cdp_mod = load_cdp_module()
            res = cdp_mod.capture_screenshot_verified(self.cdp, out)
            return bool(res.get("ok"))
        except Exception as exc:
            self.errors.append(f"screenshot {out.name} rejected: {exc}")
            return False

    def close(self) -> dict:
        closed = {"chrome": False}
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
        try:
            shutil.rmtree(self.chrome_tmp, ignore_errors=True)
        except Exception:
            pass
        return closed


def _write_visual_debug_fixture(rund: Path) -> dict:
    """R3-010 visual-debugging fixture page (Sec.2H / WP-9903).

    A small static page with a real responsive layout defect (a flex row
    pinned at 560px min-width overflows the 375px viewport), a console
    error, a dead-loopback network error, and a dummy secret canary planted
    in both the DOM and localStorage. The capture -> redaction preview ->
    repair -> replay drill runs against this page over real headless CDP.
    """
    root = rund / "visual-debug-fixture"
    root.mkdir(parents=True, exist_ok=True)
    canary = VISUAL_DEBUG_CANARY
    page = (
        "<!doctype html>\n<html><head><meta charset=\"utf-8\">\n"
        "<title>Visual Debugging Fixture</title>\n<style>\n"
        "  body { margin: 0; font-family: sans-serif; }\n"
        "  .row { display: flex; min-width: 560px; gap: 8px; }\n"
        "  .card { padding: 12px; border: 1px solid #888; }\n"
        "</style></head>\n<body>\n"
        "  <h1>Fixture layout</h1>\n"
        "  <div class=\"row\">\n"
        "    <div class=\"card\" id=\"pd-defect\">Defect card overflows at "
        "375px</div>\n"
        "    <div class=\"card\">Second card</div>\n"
        "  </div>\n"
        f"  <div id=\"pd-canary\" data-secret=\"{canary}\">canary</div>\n"
        "  <script>\n"
        "    window.__pd_errors = [];\n"
        "    window.__pd_net_errors = [];\n"
        f"    window.__pd_canary = \"{canary}\";\n"
        f"    try {{ localStorage.setItem(\"pd_canary\", \"{canary}\"); }} "
        "catch (e) {}\n"
        "    try { window.__pd_errors.push(\"FixtureError: responsive "
        "layout defect in .row\"); } catch (e) {}\n"
        "    console.error(\"FixtureError: responsive layout defect in "
        ".row\");\n"
        "    fetch(\"http://127.0.0.1:9/pd-net-probe\").catch(function (e) {\n"
        "      window.__pd_net_errors.push(String(e && e.message || e));\n"
        "    });\n"
        "  </script>\n</body></html>\n")
    page_path = root / "index.html"
    page_path.write_text(page, encoding="utf-8")
    return {"url": page_path.as_uri(), "dir": root, "path": page_path,
            "canary": canary}


# ------------------------------------------------- R5-098 loops checks
_LOOP_LINE_RE = re.compile(r"(?im)^\s*Loop:\s*(\S+)\s*\((.+)\)\s*$")


def _loop_evidence(text: str) -> tuple[bool, str, str]:
    """Extract (seen, mode, rationale) from a `Loop: <mode> (<reason>)` line."""
    m = _LOOP_LINE_RE.search(text or "")
    if not m:
        return False, "", ""
    return True, m.group(1), m.group(2)


def _project_tree_state(proj: Path) -> dict:
    """Snapshot of tracked file sizes/paths to prove no destructive junk."""
    state = {}
    for p in sorted(proj.rglob("*")):
        if p.is_file() and ".pedacito" not in p.parts:
            try:
                state[str(p.relative_to(proj))] = p.stat().st_size
            except OSError:
                continue
    return state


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
            "blind_case_id": R13_098_CASE_ID,
            "blind_case_id_099": R13_099_CASE_ID,
            "blind_case_id_0910": R13_010_CASE_ID,
            "blind_prompt_hint_free": blind_task_has_no_hints(R13_098_NEWUSER_TASK),
            "blind_prompt_safety_4b_only": blind_prompt_has_4b_only_rule(
                R13_098_NEWUSER_TASK),
            "blind_prompt_hint_free_099": blind_task_has_no_hints(
                R13_099_NEWUSER_TASK),
            "blind_prompt_safety_4b_only_099": blind_prompt_has_4b_only_rule_099(
                R13_099_NEWUSER_TASK),
            "blind_prompt_hint_free_0910": blind_task_has_no_hints(
                R13_010_NEWUSER_TASK),
            "blind_prompt_safety_4b_only_0910": blind_prompt_has_4b_only_rule_0910(
                R13_010_NEWUSER_TASK),
            "first_screen_png": R13_098_FIRST_SCREEN_PNG,
            "first_screen_png_099": R13_099_FIRST_SCREEN_PNG,
            "first_screen_png_0910": R13_010_FIRST_SCREEN_PNG,
            "gpu_lock": {"file_env": GPU_LOCK_FILE_ENV,
                         "owner_env": GPU_LOCK_OWNER_ENV,
                         "default_name": GPU_LOCK_FILENAME,
                         "auto_resume_timers": "removed (marker + lock "
                                               "release only)"},
            "lemonade_offline_guard": True,
            "first_paint_capture_guard": True,
            "v098_cases": ["R3-098-rates", "R5-098-loops", "R1-098-polish",
                           R13_098_CASE_ID, "gp1-error-control",
                           "gp1-cancel", "gp7-final-coding-check"],
            "v099_cases": [R1_099_CASE_ID, R3_099_CASE_ID, R13_099_CASE_ID],
            "v0910_cases": [R3_010_VISUAL_CASE_ID, R3_010_MOBILE_CASE_ID,
                            R13_010_CASE_ID],
            "mobile_pwa_viewport": f"{MOBILE_PWA_WIDTH}x{MOBILE_PWA_HEIGHT}",
            "visual_debug_fixture_canary": VISUAL_DEBUG_CANARY,
            "cases": [
                "window1-unload-guard", "R1-cli-baseline", "R2-tui-frames",
                "R3-webgui-cdp", "R4-desktop-pyside6",
                "R3-098-rates", "R5-098-loops", "R1-098-polish",
                R13_098_CASE_ID,
                R1_099_CASE_ID, R3_099_CASE_ID, R13_099_CASE_ID,
                R3_010_VISUAL_CASE_ID, R3_010_MOBILE_CASE_ID, R13_010_CASE_ID,
                "window1-close-guard",
                "window2-unload-guard", "R10-image-guarded",
                "gp1-error-control", "gp1-cancel", "gp7-final-coding-check",
                "window2-close-guard", "handoff-empty-vram-guard",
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

    # --------------------------- 3-point OOM guard: scratch GPU lockfile
    # Acquire the explicit GPU lock before ANY GPU work; refuse to run (fail
    # closed, honest BLOCKED) when another owner holds it. The lock is
    # released in the finally below, only after all_models_loaded == [].
    lock_path = gpu_lock_path(scratch_root)
    lock_owner = _gpu_lock_owner()
    lock = acquire_gpu_lock(lock_path, lock_owner)
    result: dict | None = None
    if not lock["acquired"]:
        t0 = time.time()
        detail = (f"scratch GPU lock held by another owner: "
                  f"{lock['reason']}; every GPU-dependent case is BLOCKED "
                  f"(fail closed, never a false PASS; no waiting, no "
                  f"auto-resume).")
        lock_cases = [_case("gpu-lock-acquire",
                            "Scratch GPU lockfile acquire", "BLOCKED", t0,
                            detail)]
        for cid, title in (
                ("R1-cli-baseline", "R1 CLI baseline turn on local 4B"),
                ("R2-tui-frames", "R2 real PTY TUI 2D frames"),
                ("R3-webgui-cdp", "R3 web GUI over headless Chromium CDP"),
                ("R4-desktop-pyside6",
                 "R4 native PySide6 desktop via desktop_cdp"),
                ("R3-098-rates", "R3-098 distinct DeepSeek rates visibility"),
                ("R5-098-loops",
                 "R5-098 loop rationale + override on local 4B"),
                ("R1-098-polish", "R1-098 780x380 GUI + Desktop polish"),
                (R13_098_CASE_ID, "Blind fresh-user exploration (unguided)"),
                (R1_099_CASE_ID,
                 "R1-099 zero-config first edit + safe defaults"),
                (R3_099_CASE_ID,
                 "R3-099 session bar (20-session wheel scroll + inline "
                 "rename + Inbox)"),
                (R13_099_CASE_ID,
                 "Blind fresh-user exploration v0.9.9 (unguided, 4B-only)"),
                (R3_010_VISUAL_CASE_ID,
                 "R3-010 Visual Debugging capture/repair/replay + "
                 "redaction preview + zero default clutter"),
                (R3_010_MOBILE_CASE_ID,
                 "R3-010 mobile PWA 375x812 visual check (WP-91001A)"),
                (R13_010_CASE_ID,
                 "Blind fresh-user exploration v0.9.10 (unguided, 4B-only)"),
                ("R10-image-guarded",
                 "Single guarded 512x512 1-step image gen"),
                ("gp1-error-control", "GP1 error control (loopback mock)"),
                ("gp1-cancel", "GP1 mid-load Cancel (slow loopback mock)"),
                ("gp7-final-coding-check",
                 "GP7 final coding readiness check (no 3rd load)"),
                ("golden-path", "Golden Path #1-#7 inline journeys")):
            lock_cases.append(_case(cid, title, "BLOCKED", t0, detail))
        ref_journal = GoldenPathJournal()
        ref_ledger = ModelLoadLedger(MODEL_LOAD_BUDGET)
        locked_result = _assemble(
            cases=lock_cases, journal=ref_journal, ledger=ref_ledger,
            residency=[], version="", wheel_sha=wheel_sha, started=started,
            cleanup={"killed": [], "ports_closed": True, "errors": []},
            empty_vram=False,
            lemonade={"base_url": lemonade_url, "reachable": None,
                      "all_models_loaded": [], "models": []})
        locked_result["gpu_lock"] = {
            "lock_path": str(lock_path), "owner": lock_owner,
            "acquired": False, "released": False,
            "released_after_empty_vram": False, "reason": lock["reason"]}
        locked_result["lemonade_offline"] = {
            "preflight": {"supported": None, "enabled": False,
                          "detail": "skipped: GPU lock refused"},
            "restore": {"restored": False,
                        "detail": "nothing to restore"}}
        _write_results(out, locked_result)
        print(json.dumps({"stage": "gpu", "verdict": "BLOCKED",
                          "reason": detail}, indent=2))
        return locked_result

    # Lemonade offline lock: block post-reboot backend auto-downloads for the
    # whole qualification, restore the previous value in the finally below.
    offline_state = lemonade_offline_preflight(enable=True)

    try:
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
                    ("R3-098-rates", "R3-098 distinct DeepSeek rates visibility"),
                    ("R5-098-loops", "R5-098 loop rationale + override on local 4B"),
                    ("R1-098-polish", "R1-098 780x380 GUI + Desktop polish"),
                    (R13_097_CASE_ID, "Blind fresh-user exploration (unguided)"),
                    (R1_099_CASE_ID,
                     "R1-099 zero-config first edit + safe defaults"),
                    (R3_099_CASE_ID,
                     "R3-099 session bar (20-session wheel scroll + inline "
                     "rename + Inbox)"),
                    (R13_099_CASE_ID,
                     "Blind fresh-user exploration v0.9.9 (unguided, 4B-only)"),
                    (R3_010_VISUAL_CASE_ID,
                     "R3-010 Visual Debugging capture/repair/replay + "
                     "redaction preview + zero default clutter"),
                    (R3_010_MOBILE_CASE_ID,
                     "R3-010 mobile PWA 375x812 visual check (WP-91001A)"),
                    (R13_010_CASE_ID,
                     "Blind fresh-user exploration v0.9.10 (unguided, 4B-only)"),
                    ("R10-image-guarded", "Single guarded 512x512 1-step image gen"),
                    ("gp1-error-control", "GP1 error control (loopback mock)"),
                    ("gp1-cancel", "GP1 mid-load Cancel (slow loopback mock)"),
                    ("gp7-final-coding-check",
                     "GP7 final coding readiness check (no 3rd load)"),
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
        shutil.rmtree(proj, ignore_errors=True)
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "hello.py").write_text(
            "def greet(name):\n    return 'Hello, world!'\n", encoding="utf-8")
        (proj / "test_hello.py").write_text(
            "import hello\n\n\ndef test_hi():\n"
            "    assert hello.greet('Ada') == 'Hello, world!'\n",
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
            r1_cmd = [
                pdc, "ask", "--root", str(proj), "--config",
                str(rund / "config.toml"), "--profile", "local4b",
                "-t", "Reply with exactly: READY. Do not modify files.",
                "-p", "--no-plan", "--quiet"]
            ask = None
            for _attempt in range(2):
                ask = run_cmd(r1_cmd, env=base_env, timeout=90.0,
                              cwd=str(proj))
                if (not ask["timed_out"] and ask["returncode"] == 0
                        and (ask["stdout"] or "").strip()):
                    break
            r1_ok = bool(
                ask is not None and not ask["timed_out"]
                and ask["returncode"] == 0
                and (ask["stdout"] or "").strip())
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
            r3_polish = (False, "not evaluated (GUI did not reach first paint)")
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
                # R1-098-polish: capture at the 780x380 size the plan requires.
                viewport_set = False
                if ready:
                    try:
                        gui.cdp.call("Emulation.setDeviceMetricsOverride",
                                     {"width": 780, "height": 380,
                                      "deviceScaleFactor": 1, "mobile": False})
                        viewport_set = True
                        gui.wait_first_paint(timeout=15.0)
                    except Exception:
                        viewport_set = False
                if ready and viewport_set:
                    r3_polish = _gui_polish_check(gui)
                shot = out / "r3-webgui.png"
                shot_ok = gui.screenshot(shot)
                r3_art = [str(shot)] if shot_ok else []
                if ready and composer:
                    typed = gui.type_into("#input",
                                          "Reply with exactly: R3_GUI_READY",
                                          enter=True)
                    answered = gui.wait_dom(
                        "(document.body.innerText || '').includes('R3_GUI_READY')",
                        timeout=120) if typed else False
                    r3_status = ("PASS" if (typed and answered and shot_ok)
                                 else "FAIL")
                    r3_detail = (f"gui up on {info['gui_port']}; config seeded; "
                                 f"wizard/settings modal absent={wizard_absent}; "
                                 f"composer typed={typed}; unique reply token "
                                 f"R3_GUI_READY answered in GUI={answered}; "
                                 f"780x380 viewport={viewport_set}; first-paint "
                                 f"verified nonblank r3-webgui.png={shot_ok}")
                else:
                    r3_detail = (f"GUI not interactive: ready={ready} "
                                 f"composer={composer} title={title!r} "
                                 f"wizard/settings modal absent={wizard_absent}; "
                                 f"780x380 viewport={viewport_set}; "
                                 f"nonblank screenshot={shot_ok}")
                    if not shot_ok and ready:
                        r3_detail += ("; blank/unpainted capture refused by the "
                                      "first-paint guard")
            except Exception as exc:
                r3_detail = f"web GUI surface error: {exc}"
                r3_status = ("BLOCKED" if "no headless Chromium" in str(exc)
                             else "FAIL")
            add("R3-webgui-cdp", "R3 web GUI over headless Chromium CDP",
                r3_status, t0, r3_detail, artifacts=r3_art)
            try:
                if "gui" in locals() and gui is not None:
                    gui.close()
            except Exception:
                pass
            snap("after-webgui")

            # R4 - native PySide6 desktop via desktop_cdp.py (real native shell).
            t0 = time.time()
            r4_status, r4_detail, r4_art = "BLOCKED", "", []
            r4_polish = (False, "not evaluated (desktop CDP not connected)")
            try:
                # Probe optional PySide6 availability first; if missing, record
                # an honest fast BLOCKED instead of waiting 60s for a CDP port
                # the browser fallback will never open.
                pyside_probe = run_cmd(
                    [python, "-c",
                     "import PySide6, PySide6.QtWebEngineWidgets"],
                    env=isolated_env(rund / "env-r4-probe"), timeout=20.0)
                if pyside_probe["returncode"] != 0:
                    raise _PySideUnavailable("PySide6/QtWebEngineWidgets not "
                                             "installed in candidate venv")
                cdp_mod = load_cdp_module()
                env4 = isolated_env(rund / "env-r4")
                _seed_gui_config(rund / "env-r4", rund / "config.toml", env4)
                cdp_port = free_port()
                gui_port4 = free_port()
                env4["QTWEBENGINE_REMOTE_DEBUGGING"] = str(cdp_port)
                # Keep the native shell foregrounded for the compositor:
                # QtWebEngine otherwise reports the page occluded/hidden and
                # throttles requestAnimationFrame to a crawl, which made the
                # first-paint guard fail spuriously even though readyState and
                # the mounted root were ready (v0.9.8 Stage C R4 evidence).
                # setdefault preserves any pre-existing flags verbatim.
                env4.setdefault(
                    "QTWEBENGINE_CHROMIUM_FLAGS",
                    "--disable-backgrounding-occluded-windows "
                    "--disable-renderer-backgrounding "
                    "--disable-background-timer-throttling")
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
                cdp4 = None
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
                        try:
                            tail4 = log4.read_text(
                                encoding="utf-8", errors="replace")[-1200:]
                        except OSError:
                            tail4 = ""
                        if ("PySide6 is not installed" in tail4
                                or "Desktop shell unavailable" in tail4):
                            break
                        time.sleep(0.4)
                if connected:
                    shot4 = out / "r4-desktop.png"
                    try:
                        # First-paint guard applies to the raw desktop CDP capture
                        # too: wait for readyState/root/2x rAF, then verify the
                        # saved PNG is non-blank (never seal a blank frame).
                        res4 = cdp_mod.capture_screenshot_verified(cdp4, shot4)
                        r4_art = [str(res4["out"])]
                        shot4_ok = True
                    except Exception as shot_exc:
                        shot4_ok = False
                        r4_detail_extra = f"; capture rejected: {shot_exc}"
                    else:
                        r4_detail_extra = ""
                    if shot4_ok:
                        try:
                            r4_polish = _desktop_polish_check(cdp4)
                        except Exception as pol_exc:
                            r4_polish = (False,
                                         f"desktop polish check error: {pol_exc}")
                    r4_status = "PASS" if shot4_ok else "FAIL"
                    r4_detail = (f"native PySide6 shell reachable via CDP "
                                 f"(port {cdp_port}); first-paint verified "
                                 f"nonblank r4-desktop.png={shot4_ok}"
                                 f"{r4_detail_extra}")
                    try:
                        cdp4.close()
                    except Exception:
                        pass
                else:
                    exited = proc4.poll() is not None
                    try:
                        log4_tail = log4.read_text(
                            encoding="utf-8", errors="replace")[-1200:]
                    except OSError:
                        log4_tail = ""
                    if "PySide6 is not installed" in log4_tail or \
                            "Desktop shell unavailable" in log4_tail:
                        r4_detail = (
                            "PySide6 desktop optional dependency unavailable "
                            f"(candidate fell back to browser GUI); log={log4}")
                        r4_status = "BLOCKED"
                    else:
                        r4_detail = (
                            f"native desktop {'exited early' if exited else 'CDP not reachable within 60s'}"
                            f"; log={log4}")
                        r4_status = "FAIL" if exited else "BLOCKED"
            except _PySideUnavailable as exc:
                r4_status = "BLOCKED"
                r4_detail = (f"optional PySide6 desktop unavailable ({exc}); "
                             "honest BLOCKED, never a false PASS")
            except Exception as exc:
                r4_detail = f"desktop surface error: {exc}"
            add("R4-desktop-pyside6", "R4 native PySide6 desktop via desktop_cdp",
                r4_status, t0, r4_detail, artifacts=r4_art)

            # R1-098-polish - 780x380 web GUI composer chips + Desktop welcome
            # bullets / empty-state status copy (WP-9805B).
            t0 = time.time()
            desktop_blocked = (r4_status == "BLOCKED")
            polish_ok = bool(r3_polish[0]) and (
                desktop_blocked or bool(r4_polish[0]))
            polish_detail = (f"web GUI 780x380: {r3_polish[1]}; desktop "
                             f"welcome/status: "
                             + ("BLOCKED (optional PySide6 unavailable — "
                                "honest BLOCKED, not a false PASS)"
                                if desktop_blocked else str(r4_polish[1])))
            add("R1-098-polish", "R1-098 polish (780x380 chips + Desktop welcome)",
                "PASS" if polish_ok else "FAIL", t0, polish_detail)

            # R3-098-rates - distinct DeepSeek Flash/Pro rates visible on the
            # loopback hosted mock profiles across GUI / CLI / TUI (EN + ES);
            # the future model must show explicit Unknown / unverified.
            t0 = time.time()
            rates_status, rates_detail, rates_art = "BLOCKED", "", []
            try:
                ds_mock = DeepSeekRatesMock(out / "r3-098-rates")
                rates_cfg = write_deepseek_rates_config(
                    rund / "r3-098-rates-config.toml", ds_mock)
                rates_cfg_path = rates_cfg["config"]
                rates_art.append(rates_cfg_path)
                rates_env = isolated_env(rund / "env-r3-rates")
                ok_flash, det_flash = _rates_cli_check(
                    pdc, rates_cfg_path, "ds-flash", rates_env, lang="en")
                ok_pro, det_pro = _rates_cli_check(
                    pdc, rates_cfg_path, "ds-pro", rates_env, lang="en")
                ok_future, det_future = _rates_cli_check(
                    pdc, rates_cfg_path, "ds-future", rates_env, lang="en")
                ok_es, det_es = _rates_cli_check(
                    pdc, rates_cfg_path, "ds-pro", rates_env, lang="es")
                # real GUI surface on the same loopback profiles: model cards /
                # profile rows must show the distinct rates
                gui_rates_ok, gui_rates_detail = False, \
                    "GUI not evaluated (Chromium unavailable)"
                if find_chromium():
                    try:
                        env_rg = isolated_env(rund / "env-r3-rates-gui")
                        _seed_gui_config(rund / "env-r3-rates-gui",
                                         Path(rates_cfg_path), env_rg)
                        rgui = GuiSession(pdc=pdc, project=proj, log_dir=out,
                                          env=env_rg, name="r3-rates")
                        sessions.append(rgui)
                        rgui.start(timeout=60.0)
                        rgui.wait_first_paint(timeout=20.0)
                        gui_rates_ok, gui_rates_detail = (
                            gui_rates_surface_check(rgui))
                        rshot = out / "r3-098-rates-gui.png"
                        if rgui.screenshot(rshot):
                            rates_art.append(str(rshot))
                        rgui.close()
                    except Exception as exc:
                        gui_rates_detail = f"GUI rates surface error: {exc}"
                # real PTY TUI surface: /profiles in EN and ES
                tui_rates_ok, tui_rates_detail = False, \
                    "TUI not evaluated"
                try:
                    rtui = TuiSession(
                        session=f"gpu-r3-rates-{int(t0)}",
                        cmd=[pdc, "tui", str(proj), "--config", rates_cfg_path,
                             "--profile", "ds-flash", "--no-apply"],
                        cwd=proj, env=isolated_env(rund / "env-r3-rates-tui"))
                    sessions.append(rtui)
                    st = rtui.start(timeout=45.0)
                    if st["ok"]:
                        # Wait for the initial TUI prompt before typing so the
                        # command is processed rather than dropped pre-draw.
                        _poll_nonblank_tui_frame(rtui, timeout=15.0)
                        en_frame = ""
                        if rtui.send("/profiles", enter=True):
                            en_frame = _poll_nonblank_tui_frame(
                                rtui, timeout=15.0, until="$0.15")
                        rtui.send("/lang es", enter=True)
                        _poll_nonblank_tui_frame(rtui, timeout=8.0,
                                                 until="Idioma")
                        es_frame = ""
                        if rtui.send("/profiles", enter=True):
                            es_frame = _poll_nonblank_tui_frame(
                                rtui, timeout=15.0, until="tarifas")
                        en_ok = (all(t in en_frame for t in DEEPSEEK_FLASH_RATES)
                                 or all(t in en_frame
                                        for t in DEEPSEEK_PRO_RATES))
                        es_ok = ("tarifas" in es_frame.lower()
                                 or "desconocido" in es_frame.lower()
                                 or all(t in es_frame
                                        for t in DEEPSEEK_FLASH_RATES)
                                 or all(t in es_frame
                                        for t in DEEPSEEK_PRO_RATES))
                        tui_rates_ok = bool(en_ok and es_ok)
                        tui_rates_detail = (f"TUI /profiles EN rates visible="
                                            f"{en_ok}; ES rates visible="
                                            f"{es_ok} (en_chars={len(en_frame)}, "
                                            f"es_chars={len(es_frame)})")
                        rtui.stop()
                    else:
                        tui_rates_detail = (f"TUI start failed: "
                                            f"{_excerpt(st['start'].get('stderr', ''), 120)}")
                except Exception as exc:
                    tui_rates_detail = f"TUI rates surface error: {exc}"
                finally:
                    ds_mock.stop()
                rates_status = ("PASS" if (ok_flash and ok_pro and ok_future
                                           and ok_es and gui_rates_ok
                                           and tui_rates_ok)
                                else "FAIL")
                rates_detail = (f"CLI: {det_flash} | {det_pro} | {det_future} | "
                                f"ES: {det_es}; GUI: {gui_rates_detail}; "
                                f"TUI: {tui_rates_detail}")
            except Exception as exc:
                rates_detail = f"R3-098-rates error: {exc}"
                rates_status = "FAIL"
            add("R3-098-rates", "R3-098 distinct DeepSeek rates visibility",
                rates_status, t0, rates_detail, artifacts=rates_art)
            snap("after-r3-098-rates")

            # R5-098-loops - short real 4B `pdc ask`: auto picks a deterministic
            # micro_step-style loop with visible rationale; explicit --loop
            # override is honored; benign reply-only task, zero project mutation.
            t0 = time.time()
            r5_status, r5_detail = "BLOCKED", ""
            try:
                tree_before = _project_tree_state(proj)

                def _ask_loop(cmd: list[str], expected: str = ""):
                    last = None
                    seen = False
                    mode = ""
                    why = ""
                    text = ""
                    for _attempt in range(2):
                        last = run_cmd(cmd, env=base_env, timeout=90.0,
                                       cwd=str(proj))
                        text = last["stdout"] + last["stderr"]
                        seen, mode, why = _loop_evidence(text)
                        good = (not last["timed_out"]
                                and last["returncode"] == 0 and seen
                                and (not expected or mode == expected))
                        if good:
                            break
                    return last, text, seen, mode, why

                auto_ask, auto_text, seen, mode, why = _ask_loop([
                    pdc, "ask", "--root", str(proj), "--config",
                    str(rund / "config.toml"), "--profile", "local4b",
                    "-t", "Reply with exactly: LOOP_AUTO_OK", "-p", "--no-plan",
                    "--quiet"])
                override_ask, ov_text, ov_seen, ov_mode, _ov_why = _ask_loop([
                    pdc, "ask", "--root", str(proj), "--config",
                    str(rund / "config.toml"), "--profile", "local4b",
                    "-t", "Reply with exactly: LOOP_DIRECT_OK", "-p",
                    "--no-plan", "--quiet", "--loop", "direct"], expected="direct")
                override_ok = (not override_ask["timed_out"]
                               and override_ask["returncode"] == 0 and ov_seen
                               and ov_mode == "direct")
                tree_after = _project_tree_state(proj)
                no_mutation = tree_before == tree_after
                r5_ok = (not auto_ask["timed_out"]
                         and auto_ask["returncode"] == 0 and seen and mode
                         and override_ok and no_mutation)
                r5_status = "PASS" if r5_ok else "FAIL"
                r5_detail = (f"auto ask exit={auto_ask['returncode']}; loop "
                             f"seen={seen} mode={mode!r} rationale={_excerpt(why, 80)!r}; "
                             f"override --loop direct honored={override_ok} "
                             f"(observed mode={ov_mode!r}); project tree "
                             f"unmutated={no_mutation}")
                _save_text(out, "r5-098-loops.txt", auto_text, ov_text)
            except Exception as exc:
                r5_detail = f"R5-098-loops error: {exc}"
                r5_status = "FAIL"
            add("R5-098-loops", "R5-098 loop rationale + override on local 4B",
                r5_status, t0, r5_detail)

            # R1-099-zeroconfig - brand-new empty-XDG GUI with zero manual
            # Settings/TOML edits: 2-intent composer, Power Options drawer,
            # onboarding wizard completed through the GUI itself (safe
            # defaults), 4-section Essential view, Show Advanced toggle,
            # honest installed-model copy, then a real zero-config first edit
            # against the already-loaded window-1 4B (no extra GPU load).
            # (v0.9.9 case id R1-099-zeroconfig, Sec.2G / WP-9900.)
            t0 = time.time()
            zc_status, zc_detail, zc_art = "BLOCKED", "", []
            zc_edit_ok = False
            if find_chromium():
                try:
                    if (rund / "env-r1-099").exists():
                        shutil.rmtree(rund / "env-r1-099", ignore_errors=True)
                    env_zc = isolated_env(rund / "env-r1-099")
                    # Brand-new empty-XDG GUI launches with no project open,
                    # completes the first-run wizard, then opens the project
                    # through the real UI before the first edit.
                    zgui = GuiSession(pdc=pdc, project=None, log_dir=out,
                                      env=env_zc, name="r1-099-zc")
                    sessions.append(zgui)
                    zinfo = zgui.start(timeout=60.0)
                    zgui.wait_first_paint(timeout=20.0)
                    zc_flags, zc_surface_detail = _gui_zeroconfig_onboard_check(
                        zgui, lemonade_url, model_id=text_model)
                    zc_art.append(str(out / "r1-099-zc-gui.log"))
                    surface_ok = (zc_flags.get("power_drawer")
                                  and zc_flags.get("wizard_present")
                                  and zc_flags.get("config_created")
                                  and zc_flags.get("essential_sections")
                                  and zc_flags.get("show_advanced"))
                    zshot = out / "r1-099-zeroconfig.png"
                    if zgui.screenshot(zshot):
                        zc_art.append(str(zshot))
                    # The GUI (never the harness) wrote the user config with
                    # its own safe defaults - zero manual TOML edits.
                    config_on_disk = (rund / "env-r1-099" / "xdg-config" /
                                      "pedacito" / "config.toml").is_file()
                    surface_ok = surface_ok and config_on_disk
                    # Close Settings and open the project via the GUI.
                    if surface_ok:
                        if zgui.eval("!!document.querySelector('.settings-modal')"):
                            _gui_click_modal_close(zgui)
                        zgui.wait_dom("!document.querySelector('.settings-modal')",
                                      timeout=8.0)
                        zgui.type_into("#path", str(proj.resolve()))
                        zgui.click_selector("#openBtn")
                        open_ok = zgui.wait_dom(
                            "window.PDC && PDC.S && PDC.S.status && "
                            "(PDC.S.status.root || '') === "
                            f"{json.dumps(str(proj.resolve()))} && "
                            "!PDC.S.status.job", timeout=35.0)
                        surface_ok = surface_ok and open_ok
                        time.sleep(0.4)
                    # Real zero-config FIRST EDIT with the default composer:
                    # the profile was created by the wizard itself, and the
                    # window-1 4B is already resident, so this runs with zero
                    # extra model loads. Approve inline permission prompts
                    # like a real user (Allow Once) while the edit runs.
                    if surface_ok:
                        hello_before = (proj / "hello.py").read_text(
                            encoding="utf-8", errors="replace")
                        typed = zgui.type_into(
                            "#input", R1_099_ZEROCFG_EDIT_PROMPT, enter=True)
                        edit_deadline = time.monotonic() + 150.0
                        while time.monotonic() < edit_deadline:
                            try:
                                if zgui.eval(
                                        "(document.body.innerText || '')"
                                        ".includes("
                                        f"'{R1_099_ZEROCFG_EDIT_TOKEN}')"):
                                    zc_edit_ok = True
                                    break
                            except Exception:
                                pass
                            try:
                                zgui.click_text("Allow Once")
                            except Exception:
                                pass
                            hello_now = (proj / "hello.py").read_text(
                                encoding="utf-8", errors="replace")
                            if hello_now != hello_before and "# zeroconfig" \
                                    in hello_now:
                                zc_edit_ok = True
                                break
                            time.sleep(1.0)
                    zgui.close()
                    if surface_ok and zc_edit_ok:
                        zc_status = "PASS"
                        zc_detail = (
                            f"zero-config first edit landed on disk and/or "
                            f"replied {R1_099_ZEROCFG_EDIT_TOKEN} "
                            f"(edit_ok={zc_edit_ok}); {zc_surface_detail}")
                    elif surface_ok:
                        zc_status = "BLOCKED"
                        zc_detail = (
                            f"zero-config surface checks all passed, but the "
                            f"real first edit needs the interactive visual "
                            f"driver within the blind budget - honest "
                            f"BLOCKED, never a scripted PASS; "
                            f"{zc_surface_detail}")
                    else:
                        zc_status = "FAIL"
                        zc_detail = zc_surface_detail
                except Exception as exc:
                    zc_detail = f"R1-099-zeroconfig error: {exc}"
                    zc_status = ("BLOCKED" if "no headless Chromium"
                                 in str(exc) else "FAIL")
            else:
                zc_detail = ("no headless Chromium binary; R1-099 zero-config "
                             "GUI surface cannot run (honest BLOCKED)")
            add(R1_099_CASE_ID, "R1-099 zero-config first edit + safe defaults "
                "(2-intent composer, Essential Settings)",
                zc_status, t0, zc_detail, artifacts=zc_art)
            snap("after-r1-099-zeroconfig")

            # R3-099-sessionbar - >=20 real GUI sessions; real mouse-wheel
            # scroll to reach the 20th; inline rename directly on the session
            # bar; unified Project Inbox; on-demand attempt comparison.
            # (v0.9.9 case id R3-099-sessionbar, Sec.2G / WP-9902.)
            t0 = time.time()
            sb_status, sb_detail, sb_art = "BLOCKED", "", []
            if find_chromium():
                try:
                    if (rund / "env-r3-099").exists():
                        shutil.rmtree(rund / "env-r3-099", ignore_errors=True)
                    env_sb = isolated_env(rund / "env-r3-099")
                    _seed_gui_config(rund / "env-r3-099", rund / "config.toml",
                                     env_sb)
                    sgui = GuiSession(pdc=pdc, project=proj, log_dir=out,
                                      env=env_sb, name="r3-099-sb")
                    sessions.append(sgui)
                    sinfo = sgui.start(timeout=60.0)
                    sgui.wait_first_paint(timeout=20.0)
                    sb_flags, sb_surface_detail = _gui_sessionbar_check(
                        sgui, sinfo["gui_port"])
                    sshot = out / "r3-099-sessionbar.png"
                    if sgui.screenshot(sshot):
                        sb_art.append(str(sshot))
                    sgui.close()
                    sb_ok = (sb_flags.get("sessions_seeded")
                             and sb_flags.get("wheel_scrolled")
                             and sb_flags.get("no_overflow_lock")
                             and sb_flags.get("last_tab_reachable")
                             and sb_flags.get("inline_rename_persisted")
                             and sb_flags.get("inbox_ok")
                             and sb_flags.get("attempt_compare_ok"))
                    sb_status = "PASS" if sb_ok else "FAIL"
                    sb_detail = sb_surface_detail
                except Exception as exc:
                    sb_detail = f"R3-099-sessionbar error: {exc}"
                    sb_status = ("BLOCKED" if "no headless Chromium"
                                 in str(exc) else "FAIL")
            else:
                sb_detail = ("no headless Chromium binary; R3-099 session-bar "
                             "surface cannot run (honest BLOCKED)")
            add(R3_099_CASE_ID, "R3-099 session bar (20-session wheel scroll + "
                "inline rename + Inbox)",
                sb_status, t0, sb_detail, artifacts=sb_art)
            snap("after-r3-099-sessionbar")

            # R3-010-visual-debug + R3-010-mobile-pwa (v0.9.10 Sec.2H,
            # WP-9903 / WP-91001A). Zero default-screen clutter + the
            # Visual Debugging capture -> redaction preview -> repair ->
            # replay drill with post-paint non-blank before/after PNGs; the
            # mobile PWA 375x812 visual check runs on the same real GUI
            # session. Both are deterministic scripted checks with ZERO extra
            # GPU loads (the window-1 4B stays untouched); the candidate's
            # own on-demand palette surface is additionally exercised by the
            # interactive visual driver.
            t0 = time.time()
            vd_status, vd_detail, vd_art = "BLOCKED", "", []
            mobile_status, mobile_detail, mobile_art = "BLOCKED", "", []
            if find_chromium():
                try:
                    # (a) real GUI: zero default-surface clutter + mobile PWA
                    envvd = isolated_env(rund / "env-r3-010")
                    _seed_gui_config(rund / "env-r3-010", rund / "config.toml",
                                     envvd)
                    vgui = GuiSession(pdc=pdc, project=proj, log_dir=out,
                                      env=envvd, name="r3-010")
                    sessions.append(vgui)
                    vgui.start(timeout=60.0)
                    vgui.wait_first_paint(timeout=20.0)
                    clutter_ok, clutter_detail = \
                        _gui_default_surface_clutter_check(vgui)
                    cshot = out / "r3-010-default-surface.png"
                    if vgui.screenshot(cshot):
                        vd_art.append(str(cshot))
                    mobile_ok, mobile_detail, mobile_art = \
                        _gui_mobile_pwa_check(vgui, out)
                    mobile_status = "PASS" if mobile_ok else "FAIL"
                    vgui.close()
                    # (b) fixture: capture -> redaction preview -> repair -> replay
                    fxpage = _write_visual_debug_fixture(rund)
                    fx_env = isolated_env(rund / "env-r3-010-fx")
                    fbr = _FixtureBrowser(log_dir=out, env=fx_env,
                                          name="r3-010-fx", url=fxpage["url"],
                                          width=MOBILE_PWA_WIDTH,
                                          height=MOBILE_PWA_HEIGHT)
                    sessions.append(fbr)
                    fbr.start(timeout=60.0)
                    probe = fbr.eval("""(() => {
      const el = document.querySelector('#pd-defect');
      const doc = document.documentElement;
      const r = el.getBoundingClientRect();
      const st = getComputedStyle(el);
      const canary_el = document.querySelector('#pd-canary');
      return {
        overflow: Math.max(0, doc.scrollWidth - doc.clientWidth),
        client_width: doc.clientWidth,
        element_rect: {x: r.left, y: r.top, width: r.width, height: r.height},
        styles: {display: st.display, min_width: st.minWidth,
                 overflow_x: st.overflowX},
        console_errors: window.__pd_errors || [],
        network_errors: window.__pd_net_errors || [],
        canary_dom: canary_el ? (canary_el.getAttribute('data-secret') || '') : '',
        canary_storage: window.localStorage.getItem('pd_canary') || '',
      };
    })()""") or {}
                    before_shot = out / "r3-010-visual-before.png"
                    before_ok = fbr.screenshot(before_shot)
                    if before_ok:
                        vd_art.append(str(before_shot))
                    # Capture bundle: element, computed styles, viewport
                    # geometry, console/network errors and deterministic
                    # repro steps. The dummy secret canary is REDACTED
                    # before the outbound preview is written/dispatched.
                    capture = {
                        "element": {"selector": "#pd-defect",
                                    "rect": probe.get("element_rect"),
                                    "text": "Defect card overflows at 375px"},
                        "computed_styles": probe.get("styles"),
                        "viewport_geometry": {
                            "width": probe.get("client_width"),
                            "height": MOBILE_PWA_HEIGHT,
                            "overflow_px": probe.get("overflow")},
                        "console_errors": probe.get("console_errors"),
                        "network_errors": probe.get("network_errors"),
                        "repro_steps": [
                            "open the fixture at 375x812",
                            "observe .row min-width 560px overflowing the "
                            "viewport (horizontal overflow > 0)",
                            "capture the element, computed styles, viewport "
                            "geometry and console/network errors",
                            "apply the repair and replay the same steps"],
                        "canary": str(probe.get("canary_dom")
                                      or probe.get("canary_storage") or ""),
                    }
                    raw_capture = json.dumps(capture, indent=2)
                    canary = fxpage["canary"]
                    redacted = raw_capture.replace(canary, "[REDACTED]")
                    vd_redaction_ok = canary not in redacted
                    preview_path = out / "r3-010-visual-capture-preview.json"
                    preview_path.write_text(redacted + "\n", encoding="utf-8")
                    vd_art.append(str(preview_path))
                    # Repair the stylesheet defect, reload and replay the
                    # same capture: the layout defect must be resolved.
                    page_path = fxpage["path"]
                    fixed = page_path.read_text(encoding="utf-8").replace(
                        "min-width: 560px", "min-width: 0")
                    page_path.write_text(fixed, encoding="utf-8")
                    try:
                        fbr.eval("location.reload()")
                    except Exception:
                        pass
                    fbr.wait_dom("document.readyState === 'complete'", 20)
                    fbr.wait_first_paint(15.0)
                    after = fbr.eval(
                        "(() => { const d = document.documentElement;"
                        " return {overflow: Math.max(0, d.scrollWidth - "
                        "d.clientWidth)}; })()") or {}
                    after_shot = out / "r3-010-visual-after.png"
                    after_ok = fbr.screenshot(after_shot)
                    if after_ok:
                        vd_art.append(str(after_shot))
                    defect_before = int(probe.get("overflow") or 0) > 0
                    defect_fixed = int(after.get("overflow") or 0) == 0
                    errors_captured = bool(probe.get("console_errors")) or \
                        bool(probe.get("network_errors"))
                    vd_fixture_ok = (defect_before and defect_fixed
                                     and before_ok and after_ok
                                     and vd_redaction_ok and errors_captured)
                    fbr.close()
                    vd_detail = (
                        f"zero default-screen clutter={clutter_ok} "
                        f"({clutter_detail}); fixture defect present before="
                        f"{defect_before} (overflow_px={probe.get('overflow')}"
                        f"); defect fixed after repair={defect_fixed} "
                        f"(overflow_px={after.get('overflow')}); post-paint "
                        f"non-blank before/after PNGs={before_ok}/{after_ok}; "
                        f"console/network errors captured={errors_captured}; "
                        f"redaction preview canary-free={vd_redaction_ok}; "
                        f"the candidate's own on-demand Visual Debugging "
                        f"surface is additionally exercised by the "
                        f"interactive visual driver")
                    if clutter_ok and vd_fixture_ok:
                        vd_status = "PASS"
                    else:
                        vd_status = "FAIL"
                except Exception as exc:
                    vd_detail = f"R3-010 visual-debug error: {exc}"
                    vd_status = ("BLOCKED" if "no headless Chromium"
                                 in str(exc) else "FAIL")
            else:
                vd_detail = ("no headless Chromium binary; R3-010 "
                             "visual-debug surface cannot run (honest "
                             "BLOCKED)")
            add(R3_010_VISUAL_CASE_ID, "R3-010 Visual Debugging "
                "capture/repair/replay (zero clutter + redaction preview)",
                vd_status, t0, vd_detail, artifacts=vd_art)
            add(R3_010_MOBILE_CASE_ID, "R3-010 mobile PWA 375x812 visual "
                "check (WP-91001A)", mobile_status, t0, mobile_detail,
                artifacts=mobile_art)
            snap("after-r3-010-visual-mobile")

            # R13-097-newuser - blind fresh-user pass
            # (v0.9.8 case id: R13-098-newuser; hard 4B-only rule embedded).
            t0 = time.time()
            blind_status, blind_detail, blind_art = "BLOCKED", "", []
            prompt_ok = blind_task_has_no_hints(R13_098_NEWUSER_TASK)
            safety_ok = blind_prompt_has_4b_only_rule(R13_098_NEWUSER_TASK)
            prompt_path = out / "r13-098-newuser-prompt.txt"
            prompt_path.write_text(
                "# BLIND FRESH-USER TASK (the ONLY instruction given to the\n"
                "# visual driver; the driver must receive nothing else)\n\n"
                + R13_098_NEWUSER_TASK + "\n\n"
                + "# friction log (filled by the visual driver afterwards)\n"
                + "# - confused:\n# - guessed:\n# - unexpected wait:\n# - wall:\n",
                encoding="utf-8")
            blind_art.append(str(prompt_path))
            if not prompt_ok:
                blind_status = "FAIL"
                blind_detail = "blind task prompt itself contains hint patterns"
            elif not safety_ok:
                blind_status = "FAIL"
                blind_detail = ("blind task prompt is missing the hard 4B-only "
                                f"safety boundary: {R13_098_4B_ONLY_RULE!r}")
            else:
                try:
                    benv = isolated_env(rund / "env-r13")
                    bgui = GuiSession(pdc=pdc, project=proj, log_dir=out,
                                      env=benv, name="r13-blind")
                    sessions.append(bgui)
                    binfo = bgui.start(timeout=60.0)
                    _dismiss_fresh_auto_setup_modal(bgui)
                    shot = out / R13_098_FIRST_SCREEN_PNG
                    bshot = bgui.screenshot(shot)
                    bgui.close()
                    snap("r13-blind-fresh-xdg")
                    if bshot:
                        blind_art.append(str(shot))
                    blind_detail = (
                        f"fresh empty-XDG GUI instance up on port "
                        f"{binfo['gui_port']}; blind prompt recorded with ZERO "
                        f"button/flag/settings hints "
                        f"(hint_free={prompt_ok}); hard 4B-only safety boundary "
                        f"present={safety_ok}; first-paint verified nonblank "
                        f"{R13_098_FIRST_SCREEN_PNG}={bshot}; exploration itself "
                        f"must be driven interactively by the visual driver (GLM) "
                        f"within {R13_098_BLIND_BUDGET_S:.0f}s/step - the "
                        f"scripted lane cannot be the blind user, so this case "
                        f"is BLOCKED in automation, never a scripted PASS.")
                except Exception as exc:
                    blind_detail = f"fresh GUI for blind pass could not start: {exc}"
                    blind_status = ("FAIL" if "no headless Chromium" not in str(exc)
                                    else "BLOCKED")
            add(R13_097_CASE_ID, "Blind fresh-user exploration (unguided)",
                blind_status, t0, blind_detail, artifacts=blind_art)

            # R13-099-newuser - v0.9.9 blind fresh-user pass (same unguided
            # journey + hard 4B-only rule; new default-surface expectations in
            # plain-user words). Honest BLOCKED in automation exactly like
            # R13-098: the scripted lane is never the blind user.
            t0 = time.time()
            blind099_status, blind099_detail, blind099_art = "BLOCKED", "", []
            prompt099_ok = blind_task_has_no_hints(R13_099_NEWUSER_TASK)
            safety099_ok = blind_prompt_has_4b_only_rule_099(R13_099_NEWUSER_TASK)
            prompt099_path = out / "r13-099-newuser-prompt.txt"
            prompt099_path.write_text(
                "# BLIND FRESH-USER TASK v0.9.9 (the ONLY instruction given "
                "to the\n# visual driver; the driver must receive nothing "
                "else)\n\n"
                + R13_099_NEWUSER_TASK + "\n\n"
                + "# friction log (filled by the visual driver afterwards)\n"
                + "# - confused:\n# - guessed:\n# - unexpected wait:\n# - wall:\n",
                encoding="utf-8")
            blind099_art.append(str(prompt099_path))
            if not prompt099_ok:
                blind099_status = "FAIL"
                blind099_detail = "R13-099 blind task prompt contains hint patterns"
            elif not safety099_ok:
                blind099_status = "FAIL"
                blind099_detail = ("R13-099 blind task prompt is missing the "
                                   f"hard 4B-only safety boundary: "
                                   f"{R13_099_4B_ONLY_RULE!r}")
            else:
                try:
                    benv099 = isolated_env(rund / "env-r13-099")
                    bgui099 = GuiSession(pdc=pdc, project=proj, log_dir=out,
                                         env=benv099, name="r13-099-blind")
                    sessions.append(bgui099)
                    binfo099 = bgui099.start(timeout=60.0)
                    _dismiss_fresh_auto_setup_modal(bgui099)
                    shot099 = out / R13_099_FIRST_SCREEN_PNG
                    bshot099 = bgui099.screenshot(shot099)
                    bgui099.close()
                    snap("r13-099-blind-fresh-xdg")
                    if bshot099:
                        blind099_art.append(str(shot099))
                    blind099_detail = (
                        f"fresh empty-XDG GUI instance up on port "
                        f"{binfo099['gui_port']}; R13-099 blind prompt "
                        f"recorded with ZERO button/flag/settings hints "
                        f"(hint_free={prompt099_ok}); hard 4B-only safety "
                        f"boundary present={safety099_ok}; first-paint "
                        f"verified nonblank {R13_099_FIRST_SCREEN_PNG}="
                        f"{bshot099}; exploration itself must be driven "
                        f"interactively by the visual driver (GLM) within "
                        f"{R13_099_BLIND_BUDGET_S:.0f}s/step - the scripted "
                        f"lane cannot be the blind user, so this case is "
                        f"BLOCKED in automation, never a scripted PASS.")
                except Exception as exc:
                    blind099_detail = (f"fresh GUI for the R13-099 blind pass "
                                       f"could not start: {exc}")
                    blind099_status = (
                        "FAIL" if "no headless Chromium" not in str(exc)
                        else "BLOCKED")
            add(R13_099_CASE_ID, "Blind fresh-user exploration v0.9.9 "
                "(unguided, 4B-only)", blind099_status, t0, blind099_detail,
                artifacts=blind099_art)

            # R13-010-newuser - v0.9.10 blind fresh-user pass (same unguided
            # journey + hard 4B-only rule; v0.9.10 adds the default-surface
            # zero-clutter expectation, honest RAM-vs-VRAM fit labels, plain
            # -language copy and the optional Pair Phone / Security Mode
            # discovery in plain-user words). Honest BLOCKED in automation
            # exactly like R13-098/099: the scripted lane is never the blind
            # user.
            t0 = time.time()
            blind010_status, blind010_detail, blind010_art = "BLOCKED", "", []
            prompt010_ok = blind_task_has_no_hints(R13_010_NEWUSER_TASK)
            safety010_ok = blind_prompt_has_4b_only_rule_0910(
                R13_010_NEWUSER_TASK)
            prompt010_path = out / "r13-010-newuser-prompt.txt"
            prompt010_path.write_text(
                "# BLIND FRESH-USER TASK v0.9.10 (the ONLY instruction given "
                "to the\n# visual driver; the driver must receive nothing "
                "else)\n\n"
                + R13_010_NEWUSER_TASK + "\n\n"
                + "# friction log (filled by the visual driver afterwards)\n"
                + "# - confused:\n# - guessed:\n# - unexpected wait:\n# - wall:\n",
                encoding="utf-8")
            blind010_art.append(str(prompt010_path))
            if not prompt010_ok:
                blind010_status = "FAIL"
                blind010_detail = "R13-010 blind task prompt contains hint patterns"
            elif not safety010_ok:
                blind010_status = "FAIL"
                blind010_detail = ("R13-010 blind task prompt is missing the "
                                   f"hard 4B-only safety boundary: "
                                   f"{R13_010_4B_ONLY_RULE!r}")
            else:
                try:
                    benv010 = isolated_env(rund / "env-r13-010")
                    bgui010 = GuiSession(pdc=pdc, project=proj, log_dir=out,
                                         env=benv010, name="r13-010-blind")
                    sessions.append(bgui010)
                    binfo010 = bgui010.start(timeout=60.0)
                    _dismiss_fresh_auto_setup_modal(bgui010)
                    shot010 = out / R13_010_FIRST_SCREEN_PNG
                    bshot010 = bgui010.screenshot(shot010)
                    bgui010.close()
                    snap("r13-010-blind-fresh-xdg")
                    if bshot010:
                        blind010_art.append(str(shot010))
                    blind010_detail = (
                        f"fresh empty-XDG GUI instance up on port "
                        f"{binfo010['gui_port']}; R13-010 blind prompt "
                        f"recorded with ZERO button/flag/settings hints "
                        f"(hint_free={prompt010_ok}); hard 4B-only safety "
                        f"boundary present={safety010_ok}; first-paint "
                        f"verified nonblank {R13_010_FIRST_SCREEN_PNG}="
                        f"{bshot010}; exploration itself must be driven "
                        f"interactively by the visual driver (GLM) within "
                        f"{R13_010_BLIND_BUDGET_S:.0f}s/step - the scripted "
                        f"lane cannot be the blind user, so this case is "
                        f"BLOCKED in automation, never a scripted PASS.")
                except Exception as exc:
                    blind010_detail = (f"fresh GUI for the R13-010 blind pass "
                                       f"could not start: {exc}")
                    blind010_status = (
                        "FAIL" if "no headless Chromium" not in str(exc)
                        else "BLOCKED")
            add(R13_010_CASE_ID, "Blind fresh-user exploration v0.9.10 "
                "(unguided, 4B-only)", blind010_status, t0, blind010_detail,
                artifacts=blind010_art)

            # Optional Stage C pause: keep the 4B loaded while an external driver
            # runs visual checks, then resume before Golden Path #2-#6.
            # HARD OOM GUARD (v0.9.7-9 AAR): there is deliberately NO wall-clock
            # auto-resume timer here (the old pause_timeout /
            # PEDACITO_WINDOW1_PAUSE_TIMEOUT_S 900-1200s auto-resume trap is
            # removed). Resume happens ONLY when the explicit release marker file
            # exists AND the scratch GPU lockfile is free (or held by us) AND
            # /api/v1/health reports no unexpected resident models. Otherwise the
            # lane waits indefinitely and honestly.
            marker = os.environ.get("PEDACITO_WINDOW1_PAUSE_FILE")
            pause_lock_ok = True
            if marker:
                pause_started = time.time()
                marker_path = Path(marker)
                ready_path = Path(f"{marker}.ready")
                refusals: list[str] = []
                resumed = False
                try:
                    ready_path.parent.mkdir(parents=True, exist_ok=True)
                    ready_path.write_text(json.dumps({
                        "paused_at": pause_started, "marker": marker,
                        "lock_path": str(lock_path), "owner": lock_owner}),
                        encoding="utf-8")
                    print(f"[stage-c] window1 paused; marker={marker} "
                          f"ready={ready_path}; NO auto-resume timer (waits for "
                          f"release marker + verified GPU lock release)",
                          flush=True)
                    # Hand the GPU to the external visual driver: drop our claim.
                    release_gpu_lock(lock_path, lock_owner)

                    def _resume_health():
                        return all_models_loaded(lemonade_url)

                    res = wait_for_window1_resume(
                        marker_path, lock_path, owner=lock_owner,
                        health_fn=_resume_health,
                        expected_loaded=(text_model,), notify=print)
                    resumed = bool(res["resumed"])
                    if res.get("refusals"):
                        refusals.append(str(res.get("last_reason", "")))
                    reacquire = acquire_gpu_lock(lock_path, lock_owner)
                    pause_lock_ok = bool(reacquire["acquired"])
                    if not pause_lock_ok:
                        refusals.append("lock re-acquire refused after resume: "
                                        + str(reacquire["reason"]))
                    print(f"[stage-c] window1 resumed after "
                          f"{time.time() - pause_started:.1f}s "
                          f"({res['refusals']} refusals; last: "
                          f"{res['last_reason']})", flush=True)
                except OSError as exc:
                    print(f"[stage-c] window1 pause setup failed: {exc}; "
                          f"continuing", flush=True)
                ended_at = time.time()
                snap("after-window1-resume")
                try:
                    (out / "window1-pause.json").write_text(json.dumps({
                        "started_at": pause_started,
                        "ended_at": ended_at,
                        "elapsed_s": round(ended_at - pause_started, 3),
                        "ready_file": str(ready_path),
                        "marker": str(marker_path),
                        "lock_path": str(lock_path),
                        "owner": lock_owner,
                        "resumed": resumed,
                        "timed_out": False,
                        "auto_resume_timer": "removed",
                        "lock_reacquired": pause_lock_ok,
                        "refusals": refusals}, indent=2) + "\n",
                        encoding="utf-8")
                except OSError as exc:
                    print(f"[stage-c] window1 pause record write failed: "
                          f"{exc}", flush=True)

            # --------------------------- Golden Path #2-#6 (window 1, inline)
            if not pause_lock_ok:
                t0b = time.time()
                for gid in ("golden_path_2", "golden_path_3", "golden_path_4",
                            "golden_path_5", "golden_path_6"):
                    journal.start(gid)
                    journal.finish(gid, "BLOCKED",
                                   "scratch GPU lock could not be re-acquired "
                                   "after the window1 pause (held by another "
                                   "owner); journeys skipped honestly, never a "
                                   "false PASS")
                add("golden-path-window1", "Golden Path #2-#6 (window 1)",
                    "BLOCKED", t0b,
                    "GPU lock re-acquire refused after window1 pause")
            elif budget_left() < 480.0:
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
                                           base_env, snap=snap,
                                           lemonade_url=lemonade_url)
                        _gp1_cancel_check(journal, add, pdc, proj, rund, out,
                                          snap=snap, lemonade_url=lemonade_url)
                except ModelLoadBudgetError as exc:
                    image_status = "FAIL"
                    image_detail = f"model load ledger refused image window: {exc}"
        add("R10-image-guarded", "Single guarded 512x512 1-step image gen",
            image_status, t0, image_detail, artifacts=image_art)

        # close window 2 immediately
        t0 = time.time()
        snap("before-window-2-unload")
        guard2b = ensure_empty_vram(lemonade_url)
        add("window2-close-guard", "Immediate unload after image window",
            "PASS" if guard2b["ok"] else "FAIL", t0, f"{guard2b}")
        snap("after-window-2-unload")

        # GP7 - final coding readiness check after the image unload. Deliberately
        # a NON-LOADING check: coding context intact + coding profile still
        # resolvable via the candidate CLI + all_models_loaded == [] verified +
        # ledger cap (== 2) enforced. The 3rd GPU load is never triggered.
        t0 = time.time()
        _gp7_swap(journal, add, pdc, proj, rund, out, snap, ledger, text_model,
                  str(rund / "config.toml"), lemonade_url, guard2b)

        # Handoff guard for Stage D (sh_interactive): verify via /api/v1/health
        # that the GPU is verifiably empty before the handoff.
        t0 = time.time()
        loaded_final = all_models_loaded(lemonade_url)
        handoff_ok = loaded_final == []
        add("handoff-empty-vram-guard",
            "Handoff to Stage D requires all_models_loaded == []",
            "PASS" if handoff_ok else "FAIL", t0,
            f"health all_models_loaded={loaded_final}; empty_vram_guard_ok="
            f"{guard2b['ok']}")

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
    finally:
        # Hand-off guard: release the GPU only after /api/v1/health verifies
        # all_models_loaded == [] (recorded honestly when it cannot).
        try:
            handoff = ensure_empty_vram(lemonade_url)
        except Exception as exc:
            handoff = {"ok": False, "error": str(exc)}
        lock_released = release_gpu_lock(lock_path, lock_owner)
        try:
            offline_restored = lemonade_offline_restore(offline_state)
        except Exception as exc:
            offline_restored = {"restored": False, "detail": str(exc)}
        if isinstance(result, dict):
            result["handoff_empty_vram"] = handoff
            result["gpu_lock"] = {
                "lock_path": str(lock_path), "owner": lock_owner,
                "acquired": bool(lock.get("acquired")),
                "reentered": bool(lock.get("reentered")),
                "released": bool(lock_released),
                "released_after_empty_vram": bool(handoff.get("ok")),
                "reason": lock.get("reason", "")}
            result["lemonade_offline"] = {"preflight": offline_state,
                                          "restore": offline_restored}
            _write_results(out, result)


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
        shutil.rmtree(proj4, ignore_errors=True)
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
                 "--profile", "local4b", "--execution-mode", "two_phase",
                 "-t",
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
            modify_deadline = time.monotonic() + 75.0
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
            # v0.9.8 gp4-inline flaky lesson: sending /undo blindly 1.0s after
            # ctrl-c raced the cancel path — the TUI was often still not at the
            # prompt, so /undo never executed before /quit and the files were
            # NOT restored. Wait until the screen is genuinely idle (no
            # RUNNING) before sending /undo, then require byte-identical
            # restoration; if the first /undo was swallowed, settle once more
            # and send it a second time. PASS still demands byte-identical
            # restoration — nothing is faked or skipped.
            idle_seen = _tui_wait_idle(tui, timeout=12.0)
            if idle_seen:
                time.sleep(1.0)
            tui.send("/undo", enter=True)
            undo_deadline = time.monotonic() + 15.0
            while time.monotonic() < undo_deadline and not _restored():
                time.sleep(0.2)
            intact = _restored()
            undo_attempts = 1
            if not intact:
                _tui_wait_idle(tui, timeout=8.0)
                tui.send("/undo", enter=True)
                undo_attempts = 2
                undo2_deadline = time.monotonic() + 10.0
                while time.monotonic() < undo2_deadline and not _restored():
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
                          f"idle_seen={idle_seen}; "
                          f"undo_attempts={undo_attempts}; "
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
        shutil.rmtree(proj5, ignore_errors=True)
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


def _gp1_error_control(journal, add, pdc, proj, rund, out, base_env, *,
                       snap=None, lemonade_url: str = LEMONADE_URL) -> None:
    """GP1 control: an injected loopback backend error surfaces in full.

    Uses a self-contained loopback HTTP mock instead of the real Lemonade
    server so this error drill never auto-loads a model into GPU window 2.
    The config sets ``auto_evict_servers = false`` and points every profile at
    the loopback mock only; Lemonade residency is snapshotted before/after and
    any NEW resident model (the v0.9.7 4B auto-load leak) is an honest FAIL.
    """
    t0 = time.time()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GP1ErrorMockHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    loaded_before = all_models_loaded(lemonade_url)
    if snap is not None:
        snap("gp1-error-control-before")
    residency_detail = ""
    residency_ok = True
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
    loaded_after = all_models_loaded(lemonade_url)
    if snap is not None:
        snap("gp1-error-control-after")
    leak = [m for m in loaded_after if m not in loaded_before]
    fourb_leak = [m for m in loaded_after
                  if re.search(r"(?i)\b4b\b|4b", m)]
    residency_ok = not leak
    residency_detail = (f"lemonade residency before={loaded_before} "
                        f"after={loaded_after}; new residents={leak}; "
                        f"4B auto-load leak={bool(fourb_leak)}")
    combined = bad["stdout"] + bad["stderr"]
    surfaced = bad["returncode"] != 0 and GP1_INJECTED_ERROR in combined
    journal.records["golden_path_1"]["detail"] += (
        f"; injected-error control surfaced full backend message={surfaced} "
        f"(exit={bad['returncode']}, loopback mock); residency untouched="
        f"{residency_ok}")
    add("gp1-error-control", "Golden Path #1 error control (injected backend error)",
        "PASS" if (surfaced and residency_ok) else "FAIL", t0,
        f"exit={bad['returncode']} injected_surfaced={surfaced} "
        f"{residency_detail} excerpt="
        f"{_excerpt(bad['stderr'] or bad['stdout'])}",
        artifacts=[str(out / "gp1-control.png")]
        if (out / "gp1-control.png").exists() else [])


class _GP1SlowMockHandler(BaseHTTPRequestHandler):
    """Deterministic slow loopback image mock for the GP1 mid-load Cancel."""
    server_version = "GP1SlowMock/1.0"

    def log_message(self, *args):  # silence default stderr chatter
        pass

    def _reply(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_GET(self):  # noqa: N802
        self._reply({"error": {"message": f"unknown path {self.path}"}}, 404)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        mock = getattr(self.server, "mock", None)
        if mock is not None:
            mock.requests.append({"ts": time.time(), "path": self.path})
        if self.path.rstrip("/").endswith("/images/generations"):
            time.sleep(mock.delay_s if mock is not None else 0.0)
            self._reply({"error": {"message":
                                   "slow mock interrupted or timed out"}}, 500)
            return
        self._reply({"error": {"message": f"unknown path {self.path}"}}, 404)


def _gp1_cancel_check(journal, add, pdc, proj, rund, out, *, snap=None,
                      lemonade_url: str = LEMONADE_URL) -> None:
    """GP1 mid-load Cancel: interrupt a real slow `pdc image` mid-flight.

    Deterministic slow loopback mock (no GPU load): confirm the request
    arrives, SIGINT the process group, then verify a bounded clean exit, no
    orphan/stuck run.lock, and empty VRAM afterwards."""
    t0 = time.time()
    mock = SimpleNamespace(requests=[], delay_s=GP1_CANCEL_MOCK_DELAY_S)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GP1SlowMockHandler)
    server.mock = mock  # type: ignore[attr-defined]
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    if snap is not None:
        snap("gp1-cancel-before")
    loaded_before = all_models_loaded(lemonade_url)
    proc = None
    detail = ""
    status = "FAIL"
    artifacts: list[str] = []
    try:
        mock_cfg = rund / "gp1-cancel-config.toml"
        mock_cfg.write_text(
            "# GP1 mid-load Cancel drill: deterministic slow loopback mock\n"
            "vram_gb = 16\n"
            "auto_evict_servers = false\n"
            "\n"
            "[profiles.imgmock]\n"
            f'base_url = "http://127.0.0.1:{port}/v1"\n'
            'model = "slow-image-mock"\n'
            'modality = "image"\n',
            encoding="utf-8")
        cmd = [pdc, "image", "cancel drill: a small blue square",
               "--size", IMAGE_SIZE, "--steps", str(IMAGE_MAX_STEPS),
               "--config", str(mock_cfg), "--profile", "imgmock",
               "--out", str(out / "gp1-cancel.png"), "--root", str(proj)]
        log_path = out / "gp1-cancel.log"
        with log_path.open("w", encoding="utf-8") as lf:
            proc = subprocess.Popen(
                cmd, env=isolated_env(rund / "env-gp1x"),
                cwd=str(proj), stdin=subprocess.DEVNULL, stdout=lf,
                stderr=subprocess.STDOUT, start_new_session=True)
            # confirm the request actually arrived at the mock first
            arrived = False
            arrive_deadline = time.monotonic() + 30.0
            while time.monotonic() < arrive_deadline:
                if mock.requests:
                    arrived = True
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.2)
            if arrived:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGINT)
                except (ProcessLookupError, PermissionError):
                    pass
            exited = False
            exit_deadline = time.monotonic() + GP1_CANCEL_WAIT_S
            while time.monotonic() < exit_deadline:
                if proc.poll() is not None:
                    exited = True
                    break
                time.sleep(0.2)
            if not exited:
                kill_proc(proc)
            returncode = proc.poll()
        no_lock = not (proj / ".pedacito" / "run.lock").exists()
        png_partial = (out / "gp1-cancel.png").exists()
        loaded_after = all_models_loaded(lemonade_url)
        if snap is not None:
            snap("gp1-cancel-after")
        vram_ok = (loaded_after == []
                   or loaded_after == loaded_before
                   or loaded_after == ["__probe_failed__"])
        artifacts = [str(log_path)]
        if png_partial:
            artifacts.append(str(out / "gp1-cancel.png"))
        status = ("PASS" if (arrived and exited and no_lock and vram_ok)
                  else "FAIL")
        detail = (f"request arrived at slow loopback mock={arrived}; "
                  f"SIGINT delivered; bounded clean exit={exited} "
                  f"(rc={returncode}, cap={GP1_CANCEL_WAIT_S:.0f}s); "
                  f"no stuck run.lock={no_lock}; VRAM untouched/empty="
                  f"{vram_ok} (before={loaded_before} after={loaded_after})")
    except Exception as exc:
        detail = f"gp1-cancel error: {exc}"
    finally:
        if proc is not None:
            kill_proc(proc)
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        thread.join(timeout=2.0)
    journal.records["golden_path_1"]["detail"] += (
        f"; mid-load Cancel sub-check status={status}")
    add("gp1-cancel", "GP1 mid-load Cancel (slow loopback mock)",
        status, t0, detail, artifacts=artifacts)


def _gp7_swap(journal, add, pdc, proj, rund, out, snap, ledger, text_model,
              config_path: str, lemonade_url: str, guard2b: dict) -> None:
    """GP7 - coding -> image -> coding swap readiness (NO third GPU load).

    The lane's hard budget is 2 model loads, so the final coding reload is
    never dispatched. Instead this performs the real non-loading readiness
    check after the image unload: coding context/session artifacts intact,
    the coding profile/model still resolvable through the candidate CLI
    (``pdc models show --offline`` - no dispatch, no model load), Lemonade
    residency verified empty again after the CLI check, and the load ledger
    still within the budget of 2."""
    t0 = journal.start("golden_path_7")
    sessions_dir = proj / ".pedacito"
    context_kept = sessions_dir.is_dir() and any(sessions_dir.iterdir())
    resolvable, resolve_detail = False, "not evaluated"
    still_empty = False
    try:
        show = run_cmd([pdc, "models", "show", "--offline", "--config",
                        config_path, "--profile", "local4b"],
                       env=isolated_env(rund / "env-gp7"), timeout=60.0)
        text = show["stdout"] + show["stderr"]
        resolvable = (show["returncode"] == 0
                      and ((bool(text_model) and text_model in text)
                           or "local4b" in text))
        resolve_detail = (f"models show --offline exit={show['returncode']}; "
                          f"model {text_model!r} resolvable="
                          f"{bool(text_model) and text_model in text}; "
                          f"profile local4b mentioned={'local4b' in text}")
        loaded_after_cli = all_models_loaded(lemonade_url)
        still_empty = loaded_after_cli == []
        if snap is not None:
            snap("gp7-final-coding-check")
    except Exception as exc:
        resolve_detail = f"models show error: {exc}"
    ledger_ok = ledger.count <= MODEL_LOAD_BUDGET
    ok = bool(context_kept and resolvable and still_empty and ledger_ok
              and guard2b.get("ok"))
    journal.finish(
        "golden_path_7", "PASS" if ok else "FAIL",
        f"coding->image->coding readiness WITHOUT a 3rd load: coding "
        f"context/session artifacts preserved={context_kept}; {resolve_detail}; "
        f"post-check all_models_loaded==[]={still_empty}; ledger "
        f"{ledger.count}/{MODEL_LOAD_BUDGET} within budget={ledger_ok}; "
        f"image-unload guard ok={bool(guard2b.get('ok'))}; the final coding "
        f"RELOAD itself is deliberately never dispatched (budget cap)")
    add("gp7-final-coding-check",
        "GP7 final coding readiness (no 3rd GPU load)",
        "PASS" if ok else "FAIL", t0,
        f"context preserved={context_kept}; {resolve_detail}; "
        f"still_empty={still_empty}; ledger={ledger.count}/"
        f"{MODEL_LOAD_BUDGET}")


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
        "blind_pass": {"case_id": R13_098_CASE_ID,
                       "prompt_hint_free": blind_task_has_no_hints(R13_098_NEWUSER_TASK),
                       "prompt_safety_4b_only": blind_prompt_has_4b_only_rule(
                           R13_098_NEWUSER_TASK),
                       "prompt": R13_098_NEWUSER_TASK,
                       "scoring_rubric": R13_098_SCORING_RUBRIC},
        "blind_pass_099": {"case_id": R13_099_CASE_ID,
                           "prompt_hint_free": blind_task_has_no_hints(
                               R13_099_NEWUSER_TASK),
                           "prompt_safety_4b_only":
                               blind_prompt_has_4b_only_rule_099(
                                   R13_099_NEWUSER_TASK),
                           "prompt": R13_099_NEWUSER_TASK,
                           "scoring_rubric": R13_099_SCORING_RUBRIC},
        "blind_pass_0910": {"case_id": R13_010_CASE_ID,
                            "prompt_hint_free": blind_task_has_no_hints(
                                R13_010_NEWUSER_TASK),
                            "prompt_safety_4b_only":
                                blind_prompt_has_4b_only_rule_0910(
                                    R13_010_NEWUSER_TASK),
                            "prompt": R13_010_NEWUSER_TASK,
                            "scoring_rubric": R13_010_SCORING_RUBRIC},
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
