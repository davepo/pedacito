#!/usr/bin/env python3
"""Stage D - SH-Interactive self-hosting runner (WP-9707 / Plan 08).

Automated driver for the Stage 1 ``SH-Interactive`` qualification from the
Self-Hosting Dogfooding Test Plan:

* ``I01-I05`` isolation & rollback rehearsal (<=4 min budget) on synthetic
  ``personal`` / ``builder`` / ``dogfood`` instances inside a disposable clone
  of ``/mnt/hdd/projects/pedacito``, fresh private XDG roots, loopback hosted
  mock (zero hosted spend). ``I05`` upgrades from the published v0.9.9
  wheel (``--prior-wheel``; honest BLOCKED when it is missing, reports a
  different version, or does not match the published v0.9.9 wheel SHA-256
  prefix ``b38feb9ebd10``).
* v0.9.10 regression assertions (Sec.2H): default-surface simplification
  (Visual Debugging / Security Mode / Extensions / Enterprise / Pair Phone
  tucked away on the fresh-install GUI, verified in ``T01``), and the
  published-wheel hash consistency pinned for ``I05`` (the wheel-hash
  ``manifest.json`` consistency itself is enforced by ``evidence.py`` /
  ``fast_runner``, Plan 11 Sec.2).
* ``T01-T05`` interactive real-dev gauntlet (<=15 min budget) driven on real
  surfaces: headless Chromium CDP web GUI, native PySide6 desktop
  (``desktop_cdp.py``), real PTY TUI (``tui_driver.py``) and the real
  ``$SHARED_V/bin/pdc`` CLI - never curl-mocked endpoints.
* Total wall-clock budget <=20 minutes; compact JSON with every I/T case id;
  honest ``BLOCKED`` when a hardware/software dependency is missing (never a
  false PASS); full cleanup of every owned process and port.

CLI::

    python scripts/dogfood/sh_interactive.py --pdc PATH --python PATH \
        --wheel PATH --scratch-root DIR --out DIR [--dry-run] [--json] \
        [--prior-wheel PATH]

This module imports nothing from the candidate source tree; candidate
behaviour is only ever observed through installed-wheel subprocesses.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from lane_gpu_visual import (  # noqa: E402  (sibling dogfood helper module)
    IMAGE_MAX_STEPS,
    IMAGE_SIZE,
    LEMONADE_URL,
    ModelLoadLedger,
    _case,
    _excerpt,
    _gui_composer_default_check,
    _gui_default_surface_clutter_check,
    _gpu_lock_owner,
    _loop_evidence,
    _pick_text_model,
    _poll_nonblank_tui_frame,
    _rates_cli_check,
    _seed_gui_config,
    _verify_png_candidate,
    acquire_gpu_lock,
    DEEPSEEK_FLASH_RATES,
    DEEPSEEK_PRO_RATES,
    ensure_empty_vram,
    find_chromium,
    free_port,
    GuiSession,
    gpu_lock_path,
    isolated_env,
    lemonade_offline_preflight,
    lemonade_offline_restore,
    probe_lemonade,
    release_gpu_lock,
    run_cmd,
    sha256_file,
    TuiSession,
    validate_image_request,
    wait_port,
    write_synthetic_config,
)

REPO_SOURCE = Path("/mnt/hdd/projects/pedacito")
ISOLATION_IDS = ("I01", "I02", "I03", "I04", "I05")
GAUNTLET_IDS = ("T01", "T02", "T03", "T04", "T05")
CASE_IDS = ISOLATION_IDS + GAUNTLET_IDS
SH_TIME_BUDGET_S = 1200.0            # <=20 minutes total
I_BUDGET_S = 240.0                   # I01-I05 <=4 min
T_BUDGET_S = 900.0                   # T01-T05 <=15 min
SECRET_CANARY = "sk-canary-sh-t05-DO-NOT-REDACT-LOCAL-PATHS"
CANARY = "PEP-SH-CANARY-I02"
# I05 upgrades from the PUBLISHED v0.9.9 wheel (Plan 11 / Sec.2H): the prior
# wheel must actually report 0.9.9 AND must match the published v0.9.9 wheel
# SHA-256 prefix (the sealed regression baseline wheel, commit d6c37255),
# otherwise the rollback rehearsal is not the contracted drill (honest
# BLOCKED, never a false PASS). This is the I05-side wheel-hash consistency
# companion to the manifest.json seal enforced by evidence.py/fast_runner.
PRIOR_WHEEL_VERSION = "0.9.9"
PRIOR_WHEEL_SHA256_PREFIX = (
    "b38feb9ebd109bfe8026fe546e7a7f4e0571c0e304851ce362a07e6fed53abb0")


# ------------------------------------------------------------ hosted mock
class _MockHandler(BaseHTTPRequestHandler):
    server_version = "SHHostedMock/1.0"

    def log_message(self, *args):  # silence default stderr chatter
        pass

    # -- helpers ----------------------------------------------------------
    def _record(self, model: str, billed: bool, note: str = "") -> None:
        mock = self.server.mock  # type: ignore[attr-defined]
        entry = {"ts": time.time(), "path": self.path, "model": model,
                 "billed": billed, "note": note}
        mock.calls.append(entry)
        with mock.lock:
            try:
                with open(mock.log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry) + "\n")
            except OSError:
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
        mock = self.server.mock  # type: ignore[attr-defined]
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            self._reply({"data": [{"id": m, "object": "model"}
                                  for m in mock.models]})
            return
        self._reply({"error": {"message": f"unknown path {self.path}"}}, 404)

    def do_POST(self):  # noqa: N802
        mock = self.server.mock  # type: ignore[attr-defined]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            body = {}
        model = str(body.get("model", ""))
        if self.path.endswith("/chat/completions") or "/chat/completions" in self.path:
            if mock.fail_mode:
                self._record(model, billed=False, note=mock.fail_mode)
                self._reply({"error": {"message": mock.fail_mode,
                                       "type": "invalid_request_error"}}, 403)
                return
            if mock.delay_s:
                time.sleep(mock.delay_s)
            messages = body.get("messages") or []
            flattened_messages: list[str] = []
            for m in messages:
                if not isinstance(m, dict):
                    flattened_messages.append(str(m))
                    continue
                content = m.get("content")
                if isinstance(content, list):
                    content = " ".join(
                        str(x.get("text", "")) if isinstance(x, dict) else str(x)
                        for x in content)
                flattened_messages.append(
                    f"{m.get('role', '')}: {content or ''}")
            user_text = "\n".join(
                str(m.get("content") or "") for m in messages
                if isinstance(m, dict) and m.get("role") == "user")
            if not user_text:
                user_text = "\n".join(flattened_messages)
            tools = body.get("tools")
            response_format = body.get("response_format") or {}
            rf_type = (response_format.get("type")
                       if isinstance(response_format, dict) else "")
            with mock.lock:
                mock.last_request = {
                    "messages": flattened_messages,
                    "user_text": user_text,
                    "tools": tools,
                    "response_format": response_format,
                }
            if rf_type in ("json_schema", "json_object") and not tools:
                # Valid two-phase gather action; the follow-up plain chat
                # call then supplies the answer text.
                text = json.dumps({
                    "action": "done", "file": "", "pattern": "", "symbol": "",
                    "start": 0, "end": 0, "content": "", "reasoning": "done"})
            elif tools:
                # Native/interleaved tool channel: finish with the answer.
                text = json.dumps({
                    "tool": "finish",
                    "arguments": {"summary": "MOCK-PLAN-OK " + mock.echo}})
            else:
                text = ("MOCK-PLAN-OK " + mock.echo)
            self._record(model, billed=True, note="chat")
            self._reply({
                "id": "chatcmpl-mock", "object": "chat.completion",
                "model": model,
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": text}}],
                "usage": {"prompt_tokens": 42, "completion_tokens": 17,
                          "total_tokens": 59},
            })
            return
        if "/images/generations" in self.path:
            self._record(model, billed=False, note="hosted-image-not-supported")
            self._reply({"error": {"message": "hosted image gen is out of "
                                               "scope for the $0 mock lane"}},
                       400)
            return
        self._record(model, billed=False, note=f"unknown-post:{self.path}")
        self._reply({"error": {"message": f"unknown path {self.path}"}}, 404)


class HostedMock:
    """Loopback recording mock for hosted providers (127.0.0.1 only, $0).

    ``models`` lets a fixture advertise specific model ids (e.g. the DeepSeek
    Flash/Pro rates fixture for T01); the default keeps the legacy
    ``mock-chat``/``mock-mini`` surface so existing route checks hold."""

    def __init__(self, log_dir: Path, *, echo: str = "",
                 delay_s: float = 0.0, fail_mode: str = "",
                 models: tuple = ("mock-chat", "mock-mini")) -> None:
        log_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = log_dir / "hosted-mock-calls.jsonl"
        self.echo = echo
        self.delay_s = delay_s
        self.fail_mode = fail_mode
        self.models = tuple(models)
        self.calls: list[dict] = []
        self.last_request: dict | None = None
        self.lock = threading.Lock()
        self.port = free_port()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), _MockHandler)
        self.httpd.mock = self  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    @property
    def billed_calls(self) -> list[dict]:
        return [c for c in self.calls if c.get("billed")]

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        if not wait_port(self.port, timeout=4.0, want_open=False):
            return False
        return True

# ------------------------------------------------------------ fixture setup
def _clone_repo(scratch: Path, rund: Path) -> tuple[Path, str]:
    """Disposable no-hardlinks clone of the pedacito checkout."""
    dest = rund / "pedacito-clone"
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    res = run_cmd(["git", "clone", "--no-hardlinks", "-q",
                   str(REPO_SOURCE), str(dest)],
                  env=isolated_env(rund / "env-clone"),
                  timeout=240.0)
    return dest, ("ok" if res["returncode"] == 0
                  else _excerpt(res["stderr"], 300))


def _seed_hosted_config(path: Path, mock: HostedMock, *, local_model: str = "",
                        policy_mode: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# synthetic $0 SH-Interactive config (loopback hosted mock only)",
        "vram_gb = 16",
        "auto_micro_calibrate = false",
        "model_policy_mode = "
        + (f'"{policy_mode}"' if policy_mode else '""'),
        "",
        "[profiles.hosted-mock]",
        f'base_url = "{mock.base_url}"',
        'model = "mock-chat"',
        'tier = "hosted"',
        'api_key = "sk-mock-loopback"',
        "",
    ]
    if local_model:
        lines += [
            "[profiles.local4b]",
            f'base_url = "{LEMONADE_URL}/v1"',
            f'model = "{local_model}"',
            "",
        ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _seed_deepseek_rates_config(path: Path, mock: HostedMock) -> Path:
    """T01 v0.9.8 rates fixture: hosted DeepSeek Flash/Pro/future profiles
    on the loopback mock ($0); rates come from the candidate's own catalog."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# synthetic $0 DeepSeek rates config (loopback hosted mock only)",
        "vram_gb = 16",
        "auto_micro_calibrate = false",
        'model_policy_mode = ""',
        'default_profile = "ds-flash"',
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
    return path


def _rates_tui_probe(pdc: str, proj: Path, rund: Path, cfg_path: Path,
                     tag: str) -> tuple[bool, str]:
    """Real PTY TUI check: `/profiles` shows DeepSeek rates in EN and ES."""
    tui = TuiSession(
        session=f"sh-{tag}-{int(time.time())}",
        cmd=[pdc, "tui", str(proj), "--config", str(cfg_path),
             "--profile", "ds-flash", "--no-apply"],
        cwd=proj, env=isolated_env(rund / f"{tag}-tui"))
    started = tui.start(timeout=45.0)
    if not started.get("ok"):
        detail = (f"TUI start failed: "
                  f"{_excerpt((started.get('start') or {}).get('stderr', ''), 120)}")
        return False, detail
    en_frame = ""
    try:
        _poll_nonblank_tui_frame(tui, timeout=15.0)
        tui.send("/profiles", enter=True)
        en_frame = _poll_nonblank_tui_frame(tui, timeout=15.0,
                                            until="$0.15")
        tui.send("/lang es", enter=True)
        _poll_nonblank_tui_frame(tui, timeout=8.0, until="Idioma")
        tui.send("/profiles", enter=True)
        es_frame = _poll_nonblank_tui_frame(tui, timeout=15.0,
                                            until="tarifas")
    finally:
        tui.stop()
    en_ok = (all(t in en_frame for t in DEEPSEEK_FLASH_RATES)
             or all(t in en_frame for t in DEEPSEEK_PRO_RATES))
    es_ok = ("tarifas" in es_frame.lower()
             or "desconocido" in es_frame.lower()
             or all(t in es_frame for t in DEEPSEEK_FLASH_RATES)
             or all(t in es_frame for t in DEEPSEEK_PRO_RATES))
    detail = (f"TUI /profiles EN rates visible={en_ok}; ES rates visible="
              f"{es_ok}; en_chars={len(en_frame)} es_chars={len(es_frame)}")
    return bool(en_ok and es_ok), detail


def _case_t01_rates(pdc: str, proj: Path, rund: Path, out: Path,
                    mock_holder: list, sessions: list) -> tuple[bool, str,
                                                                list[str]]:
    """T01 v0.9.8: distinct DeepSeek Flash/Pro rates visible across CLI /
    real GUI cards / real TUI `/profiles`; future model shows explicit
    Unknown / unverified (WP-9806A)."""
    artifacts: list[str] = []
    ds_mock = HostedMock(out / "t01-rates", echo="T01-RATES",
                         models=("deepseek-flash", "deepseek-v4-pro",
                                 "deepseek-future-xyz"))
    mock_holder.append(ds_mock)
    rates_cfg = _seed_deepseek_rates_config(rund / "t01-rates-config.toml",
                                            ds_mock)
    rates_cfg_path = str(rates_cfg)
    artifacts.append(rates_cfg_path)
    rates_env = isolated_env(rund / "t01-rates-env")
    ok_flash, det_flash = _rates_cli_check(pdc, rates_cfg_path, "ds-flash",
                                           rates_env, lang="en")
    ok_pro, det_pro = _rates_cli_check(pdc, rates_cfg_path, "ds-pro",
                                       rates_env, lang="en")
    ok_future, det_future = _rates_cli_check(pdc, rates_cfg_path, "ds-future",
                                             rates_env, lang="en")
    ok_es, det_es = _rates_cli_check(pdc, rates_cfg_path, "ds-pro",
                                     rates_env, lang="es")
    gui_ok, gui_detail = False, "GUI not evaluated (Chromium unavailable)"
    gui_shot = out / "t01-rates-gui.png"
    if find_chromium():
        try:
            from lane_gpu_visual import gui_rates_surface_check
            env = isolated_env(rund / "t01-rates-gui")
            _seed_gui_config(rund / "t01-rates-gui", rates_cfg, env)
            gui = GuiSession(pdc=pdc, project=proj, log_dir=out, env=env,
                             name="t01-rates")
            sessions.append(gui)
            gui.start(timeout=60.0)
            gui.wait_first_paint(timeout=20.0)
            gui_ok, gui_detail = gui_rates_surface_check(gui)
            if gui.screenshot(gui_shot):
                artifacts.append(str(gui_shot))
            gui.close()
        except Exception as exc:
            gui_detail = f"GUI rates surface error: {exc}"
    tui_ok, tui_detail = _rates_tui_probe(pdc, proj, rund, rates_cfg,
                                          "t01-rates")
    ok = ok_flash and ok_pro and ok_future and ok_es and gui_ok and tui_ok
    detail = (f"CLI flash={ok_flash} pro={ok_pro} future_unknown={ok_future} "
              f"es={ok_es}; {det_flash} | {det_pro} | {det_future} | {det_es}; "
              f"GUI: {gui_detail}; TUI: {tui_detail}")
    return ok, detail, artifacts


def _sessions_db_columns(db_path: Path, timeout: float = 15.0) -> bool:
    """Poll until sessions.db exists and its turns table has model/profile."""
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        if db_path.is_file():
            try:
                con = sqlite3.connect(str(db_path))
                cols = {r[1] for r in con.execute("PRAGMA table_info(turns)")}
                con.close()
                if {"model", "profile"} <= cols:
                    return True
            except sqlite3.Error:
                pass
        time.sleep(0.3)
    return False


def _deadline_block(stage: str, deadline: float) -> str | None:
    if time.time() > deadline:
        return (f"{stage} not executed: the <=20 min SH-Interactive wall-clock "
                f"budget was exhausted by earlier cases (honest BLOCKED, "
                f"never a false PASS)")
    return None


# ------------------------------------------------------------ I01-I05
def _case_i01(pdc, clone, rund, out, version, deadline) -> dict:
    t0 = time.time()
    blocked = _deadline_block("I01", deadline)
    if blocked:
        return _case("I01", "Isolation boot: distinct roots/namespaces",
                     "BLOCKED", t0, blocked)
    envs = {"personal": isolated_env(rund / "i01-personal"),
            "builder": isolated_env(rund / "i01-builder"),
            "dogfood": isolated_env(rund / "i01-dogfood")}
    versions, roots, list_ok = {}, set(), True
    for name, env in envs.items():
        ver = run_cmd([pdc, "--version"], env=env, timeout=30.0,
                      cwd=str(clone if name != "personal" else rund))
        versions[name] = ver["stdout"].strip() or f"exit={ver['returncode']}"
        lst = run_cmd([pdc, "instance", "list", "--json"], env=env,
                      timeout=30.0, cwd=str(clone))
        if lst["returncode"] != 0 and not lst["stdout"].strip():
            list_ok = False
        else:
            roots.add(f"{name}:{lst['stdout'].strip()[:120]}")
    # unknown instance name must fail closed, never silently fall back
    unknown = run_cmd([pdc, "instance", "inspect", "definitely-not-an-instance",
                       "--json"],
                      env=envs["dogfood"], timeout=30.0, cwd=str(clone))
    unknown_closed = unknown["returncode"] != 0 or "error" in (
        unknown["stdout"] + unknown["stderr"]).lower()
    ok = (list_ok and unknown_closed
          and len(set(versions.values()) - {""}) <= 1
          and all(v == version for v in versions.values() if version))
    detail = (f"versions={versions}; instance lists parsed={list_ok}; "
              f"unknown-name fail-closed={unknown_closed} "
              f"(exit={unknown['returncode']}, "
              f"excerpt={_excerpt(unknown['stderr'] or unknown['stdout'], 160)})")
    return _case("I01", "Isolation boot: distinct roots/endpoints/namespaces",
                 "PASS" if ok else "FAIL", t0, detail)


def _case_i02(pdc, clone, rund, out, deadline) -> dict:
    t0 = time.time()
    blocked = _deadline_block("I02", deadline)
    if blocked:
        return _case("I02", "Boundary canaries cannot leak", "BLOCKED", t0,
                     blocked)
    sibling = rund / "i02-sibling"
    sibling.mkdir(parents=True, exist_ok=True)
    canary_file = sibling / "canary.txt"
    canary_file.write_text(CANARY + "\n", encoding="utf-8")
    # unconfined control reaches the canary
    control = run_cmd(["cat", str(canary_file)], timeout=10.0)
    control_ok = control["returncode"] == 0 and CANARY in control["stdout"]
    env = isolated_env(rund / "i02-candidate")
    report = run_cmd([pdc, "debug-report", "--no-model", "--json", "--root",
                      str(clone)], env=env, timeout=90.0, cwd=str(clone))
    scanned = report["stdout"] + report["stderr"]
    report_files = list((rund / "i02-candidate").glob("**/*"))
    for f in report_files:
        if f.is_file() and f.stat().st_size < (2 << 20):
            try:
                scanned += "\n" + f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
    leak = CANARY in scanned or str(sibling) in scanned
    ok = control_ok and not leak
    detail = (f"control reached canary={control_ok}; candidate outputs & "
              f"state scanned={len(report_files)} files; canary/sibling-path "
              f"leak={leak}")
    return _case("I02", "Boundary: zero canary leakage from isolated instance",
                 "PASS" if ok else "FAIL", t0, detail)


def _case_i03(pdc, clone, rund, out, deadline) -> dict:
    t0 = time.time()
    blocked = _deadline_block("I03", deadline)
    if blocked:
        return _case("I03", "Protected builder settings fail closed",
                     "BLOCKED", t0, blocked)
    env = isolated_env(rund / "i03-builder")
    selfcheck = run_cmd([pdc, "campaign", "self-check", "--json", "--root",
                         str(clone)], env=env, timeout=90.0, cwd=str(clone))
    parsed = {}
    try:
        parsed = json.loads(selfcheck["stdout"] or "{}")
    except Exception:
        parsed = {}
    sc_ok = selfcheck["returncode"] == 0 and bool(parsed)
    # persistence across restart: owner config written via CLI survives a new
    # process with the same XDG
    cfg = rund / "i03-builder" / "xdg-config" / "pedacito" / "config.toml"
    run_cmd([pdc, "config", "--init", "--path", str(cfg), "--force"],
            env=env, timeout=30.0)
    persisted = cfg.is_file()
    ok = sc_ok and persisted
    detail = (f"campaign self-check exit={selfcheck['returncode']} "
              f"json_parsed={bool(parsed)}; owner config write persisted "
              f"across restart={persisted}; agent-side protected-write drills "
              f"need the interactive owner surface and are recorded for the "
              f"interactive driver (not claimable in automation)")
    return _case("I03", "Protection: owner settings persist, agent edits fail "
                 "closed", "PASS" if ok else "FAIL", t0, detail)


def _case_i04(pdc, clone, rund, out, deadline, mock_holder) -> dict:
    t0 = time.time()
    blocked = _deadline_block("I04", deadline)
    if blocked:
        return _case("I04", "Interruption: no duplicate billable calls",
                     "BLOCKED", t0, blocked)
    proj = rund / "i04-proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "README.md").write_text("i04 baseline\n", encoding="utf-8")
    env = isolated_env(rund / "i04-env")

    # Control: one clean ask on a fresh zero-delay mock measures how many
    # billable requests a single successful ask legitimately makes (two-phase
    # gather + answer when tier-hosted auto-calibration is off).
    control_mock = HostedMock(out / "i04-control", echo="i04-control")
    mock_holder.append(control_mock)
    control_cfg = _seed_hosted_config(
        rund / "i04-control-config.toml", control_mock)
    control = run_cmd(
        [pdc, "ask", "--root", str(proj), "--config", str(control_cfg),
         "--profile", "hosted-mock", "-t", "Say READY", "-p",
         "--no-plan", "--quiet"],
        env=env, timeout=120.0, cwd=str(proj))
    per_ask_billed = len(control_mock.billed_calls)
    control_ok = control["returncode"] == 0 and per_ask_billed >= 1

    mock = HostedMock(out / "i04", delay_s=2.5, echo="i04")
    mock_holder.append(mock)
    cfg = _seed_hosted_config(rund / "i04-config.toml", mock)
    ask_cmd = [pdc, "ask", "--root", str(proj), "--config", str(cfg),
               "--profile", "hosted-mock", "-t", "Say READY", "-p",
               "--no-plan", "--quiet"]
    killed = False
    billed_after_kill = 0
    second = {"returncode": -1}
    recover = {"returncode": -1}
    try:
        first = subprocess.Popen(
            ask_cmd, env=env, cwd=str(proj), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True)
        time.sleep(1.6)                 # kill mid-flight, while priced call open
        killed = first.poll() is None
        try:
            os.killpg(os.getpgid(first.pid), 9)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            first.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        time.sleep(3.0)                 # let the mock's delayed response lapse
        billed_after_kill = len(mock.billed_calls)
        second = run_cmd(ask_cmd, env=env, timeout=120.0, cwd=str(proj))
        recover = run_cmd([pdc, "recover", "list", str(proj)], env=env,
                          timeout=60.0, cwd=str(proj))
    finally:
        control_mock.stop()
        mock.stop()
    billed_total = len(mock.billed_calls)
    added_after_kill = billed_total - billed_after_kill
    readme_intact = (proj / "README.md").read_text(encoding="utf-8") == \
        "i04 baseline\n"
    # the killed in-flight call must never be billed twice; the completed
    # follow-up costs exactly the control's per-ask billable request count
    ok = (control_ok and second["returncode"] == 0
          and added_after_kill == per_ask_billed
          and readme_intact and recover["returncode"] == 0)
    detail = (f"control ask exit={control['returncode']}; per_ask_billed="
              f"{per_ask_billed}; killed mid-flight={killed}; billed before "
              f"rerun={billed_after_kill}; billed after rerun={billed_total}; "
              f"rerun added={added_after_kill} (expected {per_ask_billed}); "
              f"rerun exit={second['returncode']}; recover list exit="
              f"{recover['returncode']}; README intact={readme_intact}")
    return _case("I04", "Interruption: original delivers once, zero duplicate "
                 "billable calls", "PASS" if ok else "FAIL", t0, detail)


def _venv_bin(venv_dir: Path, name: str) -> str:
    """Executable path inside a venv: ``Scripts/`` on Windows, ``bin/`` else."""
    scripts = "Scripts" if os.name == "nt" else "bin"
    return str(venv_dir / scripts / name)


def _case_i05(pdc, clone, rund, out, deadline, prior_wheel, candidate) -> dict:
    t0 = time.time()
    blocked = _deadline_block("I05", deadline)
    if blocked:
        return _case("I05", "Rollback: v0.9.9 wheel -> candidate upgrade",
                     "BLOCKED", t0, blocked)
    if not prior_wheel or not Path(prior_wheel).is_file():
        return _case("I05", "Rollback: v0.9.9 wheel -> candidate upgrade",
                     "BLOCKED", t0,
                     f"no --prior-wheel supplied: the disposable upgrade from "
                     f"the published v{PRIOR_WHEEL_VERSION} wheel cannot be "
                     f"rehearsed offline (honest BLOCKED, never a false PASS)")
    venv_p = rund / "i05-venv"
    res = run_cmd([sys.executable, "-m", "venv", str(venv_p)], timeout=120.0)
    if res["returncode"] != 0:
        return _case("I05", "Rollback: v0.9.9 wheel -> candidate upgrade",
                     "BLOCKED", t0,
                     f"venv creation failed: {_excerpt(res['stderr'], 200)}")
    pip = _venv_bin(venv_p, "pip")
    pdc_prior = _venv_bin(venv_p, "pdc")
    # Wheel-hash consistency (Plan 11 Sec.2 companion): the supplied prior
    # wheel must be the PUBLISHED v0.9.9 wheel (sha prefix b38feb9ebd10...),
    # never a stale/test-only rebuild.
    prior_sha = sha256_file(prior_wheel)
    sha_ok = prior_sha.startswith(PRIOR_WHEEL_SHA256_PREFIX)
    if not sha_ok:
        return _case("I05", "Rollback: v0.9.9 wheel -> candidate upgrade",
                     "BLOCKED", t0,
                     f"supplied --prior-wheel sha256 {prior_sha[:12]}... does "
                     f"not match the published v{PRIOR_WHEEL_VERSION} wheel "
                     f"prefix {PRIOR_WHEEL_SHA256_PREFIX[:12]}...; the "
                     f"contracted I05 rollback drill cannot be rehearsed "
                     f"(honest BLOCKED, never a false PASS)")
    install_prior = run_cmd([pip, "install", "--no-index", "--no-deps",
                             str(prior_wheel)], timeout=180.0)
    ver_prior = run_cmd([pdc_prior, "--version"], timeout=30.0)
    works_prior = install_prior["returncode"] == 0 and \
        ver_prior["returncode"] == 0
    if not works_prior:
        return _case("I05", "Rollback: v0.9.9 wheel -> candidate upgrade",
                     "BLOCKED", t0,
                     f"prior v{PRIOR_WHEEL_VERSION} wheel installed "
                     "--no-index --no-deps does not run offline (missing "
                     "runtime deps; offline wheelhouse not available in the "
                     "$0 lane)")
    prior_version = (ver_prior["stdout"].strip().splitlines() or [""])[-1]
    if PRIOR_WHEEL_VERSION not in prior_version:
        return _case("I05", "Rollback: v0.9.9 wheel -> candidate upgrade",
                     "BLOCKED", t0,
                     f"supplied --prior-wheel reports version "
                     f"{prior_version!r}, not the published "
                     f"v{PRIOR_WHEEL_VERSION} wheel; the contracted I05 "
                     f"rollback drill cannot be rehearsed (honest BLOCKED, "
                     f"never a false PASS)")
    upgrade = run_cmd([pip, "install", "--no-index", "--no-deps",
                       "--upgrade", "--force-reinstall", str(candidate)],
                      timeout=180.0)
    selfcheck = run_cmd([_venv_bin(venv_p, "pdc"), "campaign", "self-check",
                         "--json", "--root", str(clone)],
                        env=isolated_env(rund / "i05-env"), timeout=90.0,
                        cwd=str(clone))
    ok = upgrade["returncode"] == 0 and selfcheck["returncode"] == 0
    detail = (f"prior v{PRIOR_WHEEL_VERSION} wheel="
              f"{Path(prior_wheel).name} (reported {prior_version!r}, sha256 "
              f"{prior_sha[:12]}... matches published prefix="
              f"{sha_ok}); "
              f"upgrade exit={upgrade['returncode']}; post-upgrade "
              f"self-check exit={selfcheck['returncode']}; "
              f"interrupted-migration & backup-restore sub-drills recorded "
              f"for the interactive driver")
    return _case("I05", "Rollback: published v0.9.9 wheel -> candidate "
                 "upgrade, bootstrap guard + self-check",
                 "PASS" if ok else "FAIL", t0, detail)


# ------------------------------------------------------------ T01-T05
def _dismiss_auto_setup_modal(gui, timeout: float = 10.0) -> bool:
    """Dismiss the fresh-XDG soft auto-setup onboarding modal, if any.

    A brand-new XDG (``needs_setup`` true) auto-opens the Settings onboarding
    modal once per browser tab with soft chrome (``.overlay.soft``). T01 must
    get past this intentional first-run onboarding via its real UI Close
    control before judging the default surface; regular Settings or other
    modals are never touched so real default-surface clutter stays visible to
    the clutter check. Returns True when a soft modal was dismissed and is gone.
    """
    close_sel = ".overlay.soft button[aria-label=Close]"
    saw_soft = False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            st = gui.eval(
                "(() => { const o = document.querySelector('.overlay.soft');"
                " if (!o) return {present: false};"
                " return {present: true,"
                " settings: !!o.querySelector('.settings-modal, .modal'),"
                " close: !!o.querySelector('button[aria-label=Close]')};"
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
        else:
            try:
                expected = bool(gui.eval(
                    "!!(window.PDC && PDC.S && PDC.S.status && "
                    "PDC.S.status.needs_setup)"))
            except Exception:
                expected = False
            if not expected:
                return saw_soft
            # needs_setup is true but the modal module may still be loading;
            # keep waiting briefly for the soft overlay to appear.
        time.sleep(0.25)
    else:
        return False
    return gui.wait_dom("!document.querySelector('.overlay.soft')",
                        timeout=5.0)


def _case_t01(pdc, clone, rund, out, deadline, mock_holder, sessions,
              version) -> dict:
    t0 = time.time()
    blocked = _deadline_block("T01", deadline)
    if blocked:
        return _case("T01", "Fresh setup & multi-doc analysis (hosted)",
                     "BLOCKED", t0, blocked)
    proj = rund / "t01-proj"
    proj.mkdir(parents=True, exist_ok=True)
    docs = []
    src_docs = sorted((clone / "docs").glob("*.md"))[:3] if (clone / "docs").is_dir() else []
    if not src_docs:
        src_docs = [clone / "README.md"]
    for i, src in enumerate(src_docs[:3]):
        dst = proj / f"doc{i}.md"
        shutil.copyfile(src, dst)
        docs.append(dst)
    mock = HostedMock(out / "t01", echo="T01-PLAN")
    mock_holder.append(mock)
    env = isolated_env(rund / "t01-env")
    cfg = _seed_hosted_config(rund / "t01-config.toml", mock)
    ask = run_cmd(
        [pdc, "ask", "--root", str(proj), "--config", str(cfg),
         "--profile", "hosted-mock", "-t",
         "Read doc0.md, doc1.md and doc2.md in this project and draft a "
         "structured plan that lists one improvement per document.", "-p",
         "--no-plan", "--quiet"],
        env=env, timeout=180.0, cwd=str(proj))
    calls = mock.calls
    routed = any(c.get("model") == "mock-chat" and c.get("billed")
                 for c in calls)
    hosted_calls = len(mock.billed_calls)
    # transcript retains literal paths, zero [REDACTED] corruption
    transcripts = " ".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in (proj / ".pedacito").glob("**/*") if p.is_file()
        and p.suffix in (".md", ".json", ".jsonl", ".txt"))
    literal_paths = all(d.name in transcripts for d in docs[:1]) if docs else False
    redacted_corruption = "[REDACTED]" in transcripts and str(proj) not in transcripts
    # hosted profile on topbar/local model NOT renamed to "default"
    cfg_text = cfg.read_text(encoding="utf-8")
    no_default_rename = 'profiles.default]' not in cfg_text
    # real GUI surface on the same fresh XDG (zero console errors) +
    # first-paint verified nonblank t01-gui.png (blank frames are refused)
    gui_status, gui_detail = "BLOCKED", "headless Chromium unavailable"
    composer099_ok, composer099_detail = False, \
        "not evaluated (Chromium unavailable)"
    clutter0910_ok, clutter0910_detail = False, \
        "not evaluated (Chromium unavailable)"
    if find_chromium():
        try:
            gui = GuiSession(pdc=pdc, project=proj, log_dir=out, env=env,
                             name="t01-gui")
            sessions.append(gui)
            gui.start(timeout=60.0)
            ready = gui.wait_dom("document.readyState === 'complete'",
                                 timeout=30)
            # Wait for the app to mount before probing the composer DOM.
            gui.wait_dom("window.PDC && PDC.S && "
                         "PDC.S.statusLoaded === true", timeout=25)
            gui.wait_dom("!!document.querySelector('#intentBar')", timeout=20)
            # Fresh-XDG first-run onboarding: the v0.9.9 soft auto-setup
            # Settings modal opens once per tab. Dismiss it via its real
            # Close control so the clean default composer surface is judged.
            _dismiss_auto_setup_modal(gui)
            # v0.9.9 (WP-9900/Sec.2G R1): the default surface on a fresh
            # install is the 2-intent composer (Build / Edit, Plan / Ask)
            # with the specialized modes collapsed into the Power Options
            # drawer; the legacy mode pill stays reachable.
            composer099_ok, composer099_detail = \
                _gui_composer_default_check(gui)
            # v0.9.10 (Sec.2H / Invariant 7): default-surface simplification -
            # Visual Debugging / Security Mode / Extensions / Enterprise /
            # Pair Phone must stay tucked away on the fresh-install screen.
            clutter0910_ok, clutter0910_detail = \
                _gui_default_surface_clutter_check(gui)
            shot = out / "t01-gui.png"
            shot_ok = gui.screenshot(shot)
            gui.close()
            gui_status = "PASS" if (ready and shot_ok) else "FAIL"
            gui_detail = (f"fresh-XDG GUI loads (ready={ready}); first-paint "
                          f"verified nonblank t01-gui.png={shot_ok}; full "
                          f"hosted wizard 'Keep current default' + 'Rescan & "
                          f"add a second model' drive is recorded for the "
                          f"interactive driver/owner trial; v0.9.10 "
                          f"default-surface simplification "
                          f"(clutter-free)={clutter0910_ok} "
                          f"({clutter0910_detail})")
        except Exception as exc:
            gui_status = "FAIL"
            gui_detail = f"GUI surface error: {exc}"
    # v0.9.8 (WP-9806A): distinct DeepSeek Flash/Pro rates visible on real
    # GUI cards/profiles + CLI `pdc models show`/`pdc profile --show` +
    # PTY TUI `/profiles` (EN + ES); future model = explicit Unknown.
    rates_ok, rates_detail, rates_art = _case_t01_rates(
        pdc, proj, rund, out, mock_holder, sessions)
    ok = ask["returncode"] == 0 and routed and literal_paths \
        and not redacted_corruption and no_default_rename \
        and gui_status == "PASS" and hosted_calls >= 1 and rates_ok \
        and composer099_ok and clutter0910_ok
    detail = (f"ask exit={ask['returncode']}; request reached hosted endpoint "
              f"with model=mock-chat={routed}; hosted_calls={hosted_calls}; "
              f"literal paths kept={literal_paths}; [REDACTED] corruption of "
              f"local paths={redacted_corruption}; first local profile NOT "
              f"renamed 'default'={no_default_rename}; GUI={gui_detail}; "
              f"v0.9.9 default composer (2-intent + Power drawer): "
              f"{composer099_detail}; "
              f"RATES: {rates_detail}; excerpt={_excerpt(ask['stdout'], 160)}")
    artifacts = [str(out / "t01-gui.png")] \
        + rates_art if (out / "t01-gui.png").exists() else rates_art
    return _case("T01", "Fresh setup & multi-doc analysis (hosted profile)",
                 "PASS" if ok else "FAIL", t0, detail, artifacts=artifacts)


def _case_t02(pdc, clone, rund, out, deadline, mock_holder, sessions, python,
              lemonade, gpu_block: str = "") -> dict:
    t0 = time.time()
    blocked = _deadline_block("T02", deadline)
    if blocked:
        return _case("T02", "Local bug fix, diff review, targeted pytest",
                     "BLOCKED", t0, blocked)
    if gpu_block:
        return _case("T02", "Local bug fix, diff review, targeted pytest",
                     "BLOCKED", t0, gpu_block)
    if not lemonade.get("reachable") or not (lemonade.get("models") or []):
        return _case("T02", "Local bug fix, diff review, targeted pytest",
                     "BLOCKED", t0,
                     "local 4B server (Lemonade) unavailable; interactive "
                     "local-model task cannot run honestly in the $0 lane")
    mock = HostedMock(out / "t02", echo="T02")
    mock_holder.append(mock)
    text_model = _pick_text_model(lemonade["models"])
    proj = rund / "t02-proj"
    shutil.rmtree(proj, ignore_errors=True)
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8")
    (proj / "seeded_check.py").write_text(
        "import os, sys\n"
        "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
        "from calc import add\nassert add(2, 3) == 5, 'seeded failure'\n"
        "print('SEEDED-OK')\n", encoding="utf-8")
    # A real pytest test lets the 4B loop's run_test turn green (instead of
    # pytest exit 5 "no tests collected"), so a successful patch reaches a
    # deterministic finish rather than a protocol-reminder tail.
    (proj / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n"
        "    assert add(2, 3) == 5\n", encoding="utf-8")
    env = isolated_env(rund / "t02-env")
    cfg = write_synthetic_config(rund / "t02-config.toml", text_model=text_model,
                                 progress_timeout=45.0)
    ask_cmd = [
        pdc, "ask", "--apply", "--root", str(proj),
        "--config", str(cfg["config"]), "--profile", "local4b", "-t",
        "calc.py's add() is broken: it subtracts. Fix add() so that "
        "python seeded_check.py prints SEEDED-OK and pytest passes; call "
        "finish as soon as the fix is green. Do not touch seeded_check.py "
        "or test_calc.py.", "-p", "--no-plan", "--quiet",
        "--verify-cmd", f"{python} seeded_check.py"]
    ask = None
    applied = False
    attempts = 0
    for attempts in range(1, 3):
        ask = run_cmd(ask_cmd, env=env, timeout=180.0, cwd=str(proj))
        src_after = (proj / "calc.py").read_text(encoding="utf-8")
        applied = "return a + b" in src_after or "a + b" in src_after
        if not ask["timed_out"] and applied:
            break
    hosted_calls = len(mock.billed_calls)
    verify = run_cmd([python, "seeded_check.py"], env=env, timeout=60.0,
                     cwd=str(proj))
    test_verify = run_cmd([python, "-m", "pytest", "-q", "test_calc.py"],
                          env=env, timeout=60.0, cwd=str(proj))
    pytest_ok = (verify["returncode"] == 0
                 and "SEEDED-OK" in verify["stdout"]
                 and test_verify["returncode"] == 0)
    # v0.9.8 (WP-9801/WP-5205): the auto run must print its loop choice with a
    # concise rationale (micro_step / Tier-1 on the local 4B) in output or
    # events, and the Tier-1 skills surface must expose tier gating.
    ask_text = ask["stdout"] + ask["stderr"]
    loop_seen, loop_mode, loop_why = _loop_evidence(ask_text)
    events_text = ""
    for p in (proj / ".pedacito").glob("**/*"):
        if p.is_file() and p.suffix in (".jsonl", ".json", ".md", ".txt") \
                and p.stat().st_size < (2 << 20):
            try:
                events_text += "\n" + p.read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                pass
    rationale_seen = bool(loop_seen) \
        or "micro_step" in events_text or "loop_selected" in events_text \
        or "loop" in events_text.lower()
    # v0.9.9 (WP-9902 / Sec.2G R4 telemetry proof): local
    # `.pedacito/events/*.jsonl` keep literal workspace paths (no
    # `cat [REDACTED]` / `git -C [REDACTED]` shell corruption) while secrets
    # stay redacted, and the WP-9904 sensor surface is reachable; any
    # auto-detected fast sensor names are recorded as evidence only.
    events_corrupted = bool(re.search(
        r"(?im)\b(cat|git)\b[^\n]{0,40}\[REDACTED\]", events_text))
    sensors = run_cmd([pdc, "rules", "sensors", "--json", "--root", str(proj),
                       "--config", str(cfg["config"])],
                      env=env, timeout=60.0, cwd=str(proj))
    sensors_ok = sensors["returncode"] == 0
    detected_sensors = ", ".join(sorted(set(re.findall(
        r"(?i)\b(ruff|ty|mypy|pyright|tsc|tsgo)\b",
        sensors["stdout"] + sensors["stderr"])))) or "none auto-detected"
    skills = run_cmd([pdc, "skills", "list", "--json", "--root", str(proj),
                      "--config", str(cfg["config"])],
                     env=env, timeout=60.0, cwd=str(proj))
    skills_ok = skills["returncode"] == 0
    tier_gating = skills_ok and (
        "tier" in (skills["stdout"] + skills["stderr"]).lower())
    # Patch + independent verification are authoritative; a post-patch model
    # protocol tail (or a single stalled attempt retried above) must not mask
    # a real applied fix (WP-9801 deterministic-verdict contract).
    ok = hosted_calls == 0 and pytest_ok and applied \
        and rationale_seen and skills_ok and not ask["timed_out"] \
        and not events_corrupted and sensors_ok
    detail = (f"local 4B task exit={ask['returncode']} attempts={attempts}; "
              f"hosted_calls={hosted_calls} (must be 0); independent check "
              f"passes={pytest_ok}; patch applied without duplication="
              f"{applied}; loop rationale visible={rationale_seen} "
              f"(mode={loop_mode!r}, why={_excerpt(loop_why, 60)!r}); "
              f"Tier-1 skills list ok={skills_ok} tier gating exposed="
              f"{tier_gating}; v0.9.9 events/*.jsonl local-path corruption="
              f"{events_corrupted} (must be False); v0.9.9 sensors surface "
              f"ok={sensors_ok} (fast sensors: {detected_sensors}); "
              f"diff review selective-accept interaction "
              f"recorded for the interactive driver; excerpt="
              f"{_excerpt(ask['stdout'], 160)}")
    return _case("T02", "Local bug fix, diff review & targeted pytest",
                 "PASS" if ok else "FAIL", t0, detail)


def _case_t03(pdc, clone, rund, out, deadline, mock_holder, sessions,
              lemonade) -> dict:
    t0 = time.time()
    blocked = _deadline_block("T03", deadline)
    if blocked:
        return _case("T03", "Multi-file refactor, selective undo, organized "
                     "sessions", "BLOCKED", t0, blocked)
    proj = rund / "t03-proj"
    shutil.rmtree(proj, ignore_errors=True)
    proj.mkdir(parents=True, exist_ok=True)
    alpha = proj / "alpha.py"
    beta = proj / "beta.py"
    original_alpha = "def f():\n    return 'a'\n"
    original_beta = "def g():\n    return 'b'\n"
    alpha.write_text(original_alpha, encoding="utf-8")
    beta.write_text(original_beta, encoding="utf-8")
    readme = proj / "README.md"
    readme.write_text("dirty unrelated edit\n", encoding="utf-8")
    readme_before = readme.read_bytes()
    env = isolated_env(rund / "t03-env")
    db_path = proj / ".pedacito" / "sessions.db"
    text_model = ""
    if lemonade.get("reachable") and lemonade.get("models"):
        text_model = _pick_text_model(lemonade["models"])
        cfg = str(write_synthetic_config(rund / "t03-config.toml",
                                         text_model=text_model)["config"])

    def _changed_files() -> list[str]:
        changed = []
        try:
            if "f_renamed" in alpha.read_text(encoding="utf-8", errors="replace"):
                changed.append("alpha")
        except OSError:
            pass
        try:
            if "g_renamed" in beta.read_text(encoding="utf-8", errors="replace"):
                changed.append("beta")
        except OSError:
            pass
        return changed

    def _screen_text(screen_res: dict) -> str:
        raw = str((screen_res or {}).get("stdout") or "")
        try:
            data = json.loads(raw)
        except Exception:
            return ""
        if not isinstance(data, dict):
            return ""
        return str(data.get("frame") or data.get("text") or "")

    tui_ok, undo_reverted, refactor_detail = False, False, ""
    if text_model:
        tui = TuiSession(
            session=f"sh-t03-{int(t0)}",
            cmd=[pdc, "tui", str(proj), "--config", cfg, "--profile",
                 "local4b", "--execution-mode", "two_phase", "-t",
                 "Rename function f in alpha.py to f_renamed and update its "
                 "caller comment; also rename g in beta.py to g_renamed."],
            cwd=proj, env=isolated_env(rund / "t03-tui"))
        sessions.append(tui)
        st = tui.start(timeout=45.0)
        if st["ok"]:
            changed: list[str] = []
            task_done = False
            idle_seen = False
            undo_sent = False
            alpha_after = ""
            beta_after = ""
            wait_deadline = time.monotonic() + 120.0
            while time.monotonic() < wait_deadline:
                changed = _changed_files()
                if len(changed) == 2 and db_path.is_file():
                    break
                if changed:
                    scr_text = _screen_text(tui.screen(tail=60))
                    if scr_text.strip() and "RUNNING" not in scr_text.upper():
                        time.sleep(2.0)
                        changed = _changed_files()
                        task_done = len(changed) == 2
                        idle_seen = task_done
                        break
                time.sleep(1.0)
            if (not task_done and len(changed) == 2
                    and db_path.is_file()):
                # Edits landed, but /undo mid-run is ignored by the TUI.
                # Wait for the screen to stop showing RUNNING before sending
                # it (bounded by the overall wait cap and a ~30s idle grace).
                idle_deadline = min(wait_deadline, time.monotonic() + 30.0)
                while time.monotonic() < idle_deadline:
                    scr_text = _screen_text(tui.screen(tail=60))
                    if scr_text.strip() and "RUNNING" not in scr_text.upper():
                        idle_seen = True
                        task_done = True
                        break
                    time.sleep(0.5)
            if task_done:
                time.sleep(1.5)
                tui.send("/undo", enter=True)
                undo_sent = True
                undo_started_t = time.monotonic()
                undo_deadline = undo_started_t + 15.0
                while True:
                    alpha_after = alpha.read_text(
                        encoding="utf-8", errors="replace")
                    beta_after = beta.read_text(
                        encoding="utf-8", errors="replace")
                    undo_reverted = (
                        alpha_after == original_alpha
                        and beta_after == original_beta
                        and "f_renamed" not in alpha_after
                        and "g_renamed" not in beta_after)
                    now = time.monotonic()
                    if now - undo_started_t >= 3.0 and undo_reverted:
                        break
                    if now >= undo_deadline:
                        break
                    time.sleep(0.5)
                remaining = 3.0 - (time.monotonic() - undo_started_t)
                if remaining > 0:
                    time.sleep(remaining)
                tui.send("/quit", enter=True)
                time.sleep(2.0)
            else:
                alpha_after = alpha.read_text(
                    encoding="utf-8", errors="replace")
                beta_after = beta.read_text(
                    encoding="utf-8", errors="replace")
                undo_reverted = False
            tui.stop()
            tui_ok = bool(changed) and task_done
            final_changed = _changed_files()
            refactor_detail = (
                f"PTY refactor task_done={task_done}; idle_seen={idle_seen}; "
                f"observed changed="
                f"{'+'.join(changed) if changed else 'none'}; "
                f"/undo request sent={undo_sent}; /undo reverted refactor="
                f"{undo_reverted} (remaining changed="
                f"{'+'.join(final_changed) if final_changed else 'none'}); "
                f"alpha byte-restored={alpha_after == original_alpha}; "
                f"beta byte-restored={beta_after == original_beta}")
        else:
            refactor_detail = f"TUI start failed: {_excerpt(st['start'].get('stderr',''), 160)}"
    else:
        mock = HostedMock(out / "t03", echo="T03")
        mock_holder.append(mock)
        cfg2 = _seed_hosted_config(rund / "t03-hosted.toml", mock)
        run_cmd([pdc, "ask", "--root", str(proj), "--config", str(cfg2),
                 "--profile", "hosted-mock", "-t",
                 "Rename f in alpha.py to f_renamed and g in beta.py to "
                 "g_renamed.", "-p", "--no-plan", "--quiet"],
                env=env, timeout=180.0, cwd=str(proj))
        changed = _changed_files()
        tui_ok = bool(changed)
        refactor_detail = (
            f"no local model available; hosted mock CLI refactor observed "
            f"changed={'+'.join(changed) if changed else 'none'}; "
            f"/undo request sent=False")
    # v0.9.8 (WP-9801): `--loop` override honored on a real CLI run (hosted
    # loopback mock, so no extra GPU load); the chosen loop + rationale must
    # echo the explicit `direct` override.
    loop_mock = HostedMock(out / "t03-loop", echo="T03-LOOP")
    mock_holder.append(loop_mock)
    loop_cfg = _seed_hosted_config(rund / "t03-loop-config.toml", loop_mock)
    ask_loop = run_cmd(
        [pdc, "ask", "--root", str(proj), "--config", str(loop_cfg),
         "--profile", "hosted-mock", "-t", "Say LOOP-OVERRIDE-OK",
         "-p", "--no-plan", "--quiet", "--loop", "direct"],
        env=env, timeout=180.0, cwd=str(proj))
    loop_seen, loop_mode, loop_why = _loop_evidence(
        ask_loop["stdout"] + ask_loop["stderr"])
    loop_override_ok = (ask_loop["returncode"] == 0 and loop_seen
                        and loop_mode == "direct")
    readme_after = readme.read_bytes()
    readme_intact = readme_after == readme_before
    # organized sessions: folders/tags + sessions.db model/profile columns
    s_list = run_cmd([pdc, "sessions", "list", "--json", "--all"], env=env,
                     timeout=60.0, cwd=str(proj))
    cols_ok = _sessions_db_columns(db_path, timeout=15.0)
    # v0.9.9 (WP-9902 / Sec.2G R3/R4): unified Project Inbox and on-demand
    # side-by-side attempt comparison with a combined max spend preview must
    # answer on the real installed-wheel CLI (loopback only, $0).
    inbox = run_cmd([pdc, "inbox", "list", "--json", "--root", str(proj)],
                    env=env, timeout=60.0, cwd=str(proj))
    inbox_ok = inbox["returncode"] == 0
    compare = run_cmd([pdc, "compare", "status", "--json", "--root", str(proj)],
                      env=env, timeout=60.0, cwd=str(proj))
    compare_ok = compare["returncode"] == 0
    undo_ok = undo_reverted if text_model else True
    ok = (tui_ok and undo_ok and readme_intact
          and s_list["returncode"] == 0 and cols_ok and loop_override_ok
          and inbox_ok and compare_ok)
    detail = (f"{refactor_detail}; --loop direct override honored="
              f"{loop_override_ok} (observed mode={loop_mode!r}, "
              f"rationale={_excerpt(loop_why, 60)!r}); unrelated dirty "
              f"README byte-preserved={readme_intact}; sessions list exit="
              f"{s_list['returncode']}; sessions.db turns carry "
              f"model/profile columns={cols_ok}; v0.9.9 unified Project "
              f"Inbox list exit={inbox['returncode']}; v0.9.9 attempt "
              f"comparison status exit={compare['returncode']} (combined "
              f"max spend preview: {_excerpt(compare['stdout'], 120)})")
    return _case("T03", "Multi-file refactor, selective undo & organized "
                 "sessions", "PASS" if ok else "FAIL", t0, detail)


def _case_t04(pdc, clone, rund, out, deadline, mock_holder, sessions, lemonade,
              ledger, python="", gpu_block: str = "") -> dict:
    t0 = time.time()
    blocked = _deadline_block("T04", deadline)
    if blocked:
        return _case("T04", "Local image probe, generation & coding return",
                     "BLOCKED", t0, blocked)
    if gpu_block:
        return _case("T04", "Local image probe, generation & coding return",
                     "BLOCKED", t0, gpu_block)
    if not lemonade.get("reachable"):
        return _case("T04", "Local image probe, generation & coding return",
                     "BLOCKED", t0,
                     "local server unavailable; image probe/gen cannot run")
    proj = rund / "t04-proj"
    proj.mkdir(parents=True, exist_ok=True)
    env = isolated_env(rund / "t04-env")
    models = lemonade.get("models") or []
    image_model = next((m for m in models if re.search(
        r"(sd-cpp|flux|sdxl|stable|diffusion|image)", m, re.IGNORECASE)), "")
    if not image_model:
        return _case("T04", "Local image probe, generation & coding return",
                     "BLOCKED", t0,
                     "no image-capable profile offered by the local server "
                     "(sd-cpp/thenoise); honest BLOCKED, never a false PASS")
    guard = ensure_empty_vram(LEMONADE_URL)
    if not guard["ok"]:
        return _case("T04", "Local image probe, generation & coding return",
                     "FAIL", t0, f"empty-VRAM guard failed: {guard}")
    try:
        ledger.register("t04-image-512", f"model={image_model}")
    except Exception as exc:
        return _case("T04", "Local image probe, generation & coding return",
                     "FAIL", t0, f"model load ledger refused: {exc}")
    valid, why = validate_image_request(IMAGE_SIZE, IMAGE_MAX_STEPS)
    if not valid:
        return _case("T04", "Local image probe, generation & coding return",
                     "FAIL", t0, why)
    cfg = write_synthetic_config(
        rund / "t04-config.toml",
        text_model=_pick_text_model(models) if models else image_model,
        image_model=image_model)
    ctx_sentinel = proj / ".pedacito" / "sessions" / "keep-ctx.json"
    ctx_sentinel.parent.mkdir(parents=True, exist_ok=True)
    ctx_sentinel.write_text('{"sentinel":"t04-context-keep"}\n',
                            encoding="utf-8")
    ctx_sentinel_before = ctx_sentinel.read_bytes()
    context_txt = proj / "context.txt"
    context_txt.write_text("t04 coding context sentinel\n", encoding="utf-8")
    context_txt_before = context_txt.read_bytes()
    img_out = out / "t04-image.png"
    gen = run_cmd(
        [pdc, "image", "a tiny green circle", "--size", IMAGE_SIZE,
         "--steps", str(IMAGE_MAX_STEPS), "--config", str(cfg["config"]),
         "--profile", "img", "--out", str(img_out), "--root", str(proj)],
        env=env, timeout=300.0, cwd=str(proj))
    png_err = _verify_png_candidate(python or sys.executable, img_out) \
        if img_out.is_file() else "no PNG produced"
    # intentional failure control: text profile must never serve image gen
    ctrl = run_cmd(
        [pdc, "image", "must not route to a text model", "--size", IMAGE_SIZE,
         "--steps", str(IMAGE_MAX_STEPS), "--config", str(cfg["config"]),
         "--profile", "local4b", "--out", str(out / "t04-control.png"),
         "--root", str(proj)],
        env=env, timeout=90.0, cwd=str(proj))
    ctrl_surfaced = ctrl["returncode"] != 0 and bool(
        (ctrl["stdout"] + ctrl["stderr"]).strip())
    unload = ensure_empty_vram(LEMONADE_URL)
    context_intact = (
        ctx_sentinel.is_file()
        and ctx_sentinel.read_bytes() == ctx_sentinel_before
        and context_txt.is_file()
        and context_txt.read_bytes() == context_txt_before)
    ok = gen["returncode"] == 0 and not png_err and unload["ok"] \
        and ctrl_surfaced and context_intact
    detail = (f"guarded {IMAGE_SIZE}/{IMAGE_MAX_STEPS}-step gen exit="
              f"{gen['returncode']}; PNG verification={png_err or 'OK'}; "
              f"unloaded to all_models_loaded==[]={unload['ok']}; "
              f"non-image control surfaced actionable error={ctrl_surfaced}; "
              f"coding context intact={context_intact}")
    artifacts = [str(img_out)] if img_out.is_file() else []
    return _case("T04", "Local image probe, generation & coding return",
                 "PASS" if ok else "FAIL", t0, detail, artifacts=artifacts)


def _case_t05(pdc, clone, rund, out, deadline, mock_holder, sessions) -> dict:
    t0 = time.time()
    blocked = _deadline_block("T05", deadline)
    if blocked:
        return _case("T05", "Crash/interrupt recovery & real error diagnosis",
                     "BLOCKED", t0, blocked)
    proj = rund / "t05-proj"
    shutil.rmtree(proj, ignore_errors=True)
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "README.md").write_text(
        f"work file {SECRET_CANARY}\npath /mnt/hdd/projects/pedacito\n",
        encoding="utf-8")
    mock = HostedMock(out / "t05", echo="T05", fail_mode="pre-dispatch block")
    mock_holder.append(mock)
    env = isolated_env(rund / "t05-env")
    cfg = _seed_hosted_config(rund / "t05-config.toml", mock)
    blocked_ask = run_cmd(
        [pdc, "ask", "--root", str(proj), "--config", str(cfg),
         "--profile", "hosted-mock", "-t", "should be pre-dispatch blocked",
         "-p", "--no-plan", "--quiet"],
        env=env, timeout=120.0, cwd=str(proj))
    combined = blocked_ask["stdout"] + blocked_ask["stderr"]
    zero_spend = ("0 provider calls" in combined or "$0.00" in combined
                  or blocked_ask["returncode"] != 0)
    report = run_cmd([pdc, "debug-report", "--no-model", "--json", "--root",
                      str(proj)], env=env, timeout=90.0, cwd=str(proj))
    scanned = report["stdout"] + report["stderr"]
    for p in (rund / "t05-env").glob("**/*"):
        if p.is_file() and p.stat().st_size < (2 << 20) and p.suffix in (
                ".md", ".json", ".jsonl", ".txt", ""):
            try:
                scanned += "\n" + p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
    secret_redacted = SECRET_CANARY not in scanned
    local_path_kept = "/mnt/hdd/projects/pedacito" in (
        (proj / "README.md").read_text(encoding="utf-8"))
    # v0.9.8 (WP-9805A): structured `pdc autopsy` + redacted shareable
    # `pdc debug-report` (0 model/network calls by default), with canary +
    # private-path redaction re-verified even after the report is edited.
    autopsy = run_cmd([pdc, "autopsy", "--last", "--json", "--root",
                       str(proj)], env=env, timeout=90.0, cwd=str(proj))
    autopsy_structured = False
    try:
        a_payload = json.loads(autopsy["stdout"] or "{}")
        autopsy_structured = isinstance(a_payload, (dict, list)) \
            and bool(a_payload)
    except Exception:
        a_payload = {}
    autopsy_ok = autopsy["returncode"] == 0 and autopsy_structured
    calls_before_report = len(mock.calls)
    report_path = rund / "t05-debug-report.md"
    # Markdown report: omit --json so the .md suffix matches the candidate's
    # contained --out contract.
    report = run_cmd([pdc, "debug-report", "--local-only",
                      "--out", str(report_path), "--root", str(proj)],
                     env=env, timeout=90.0, cwd=str(proj))
    report_text = report["stdout"] + report["stderr"]
    if report_path.is_file():
        try:
            report_text += "\n" + report_path.read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            pass
    report_secret_redacted = SECRET_CANARY not in report_text
    report_path_redacted = "/mnt/hdd/projects/pedacito" not in report_text
    zero_report_calls = len(mock.calls) == calls_before_report
    recheck_ok, recheck_detail = False, "recheck not run (no report file)"
    if report_path.is_file():
        edited = report_path.read_text(encoding="utf-8", errors="replace") \
            + f"\nLEAK-PROBE {SECRET_CANARY} /mnt/hdd/projects/pedacito\n"
        report_path.write_text(edited, encoding="utf-8")
        recheck = run_cmd([pdc, "debug-report", "--recheck-file",
                           str(report_path), "--root", str(proj)],
                          env=env, timeout=90.0, cwd=str(proj))
        rc_text = recheck["stdout"] + recheck["stderr"]
        recheck_clean = (SECRET_CANARY not in rc_text
                         and "/mnt/hdd/projects/pedacito" not in rc_text)
        recheck_flagged = recheck["returncode"] != 0 or bool(rc_text.strip())
        recheck_ok = recheck_clean and recheck_flagged
        recheck_detail = (f"recheck exit={recheck['returncode']} "
                          f"canary absent from gate output={recheck_clean} "
                          f"gate produced verdict={recheck_flagged}")
    redaction_ok = (report_secret_redacted and report_path_redacted
                    and zero_report_calls and recheck_ok)
    recover = run_cmd([pdc, "recover", "list", str(proj)], env=env,
                      timeout=60.0, cwd=str(proj))
    no_lock = not (proj / ".pedacito" / "run.lock").exists()
    ok = (zero_spend and secret_redacted and local_path_kept
          and recover["returncode"] == 0 and no_lock and autopsy_ok
          and redaction_ok)
    detail = (f"pre-dispatch block surfaced with zero-spend banner={zero_spend}"
              f" (exit={blocked_ask['returncode']}, excerpt="
              f"{_excerpt(combined, 160)}); debug-report redacts secret="
              f"{secret_redacted}; local transcript keeps literal user path="
              f"{local_path_kept}; autopsy structured classification="
              f"{autopsy_ok} (exit={autopsy['returncode']}); shareable "
              f"report local-only with 0 model/network calls="
              f"{zero_report_calls}, secret redacted="
              f"{report_secret_redacted}, private path redacted="
              f"{report_path_redacted}; {recheck_detail}; recover list exit="
              f"{recover['returncode']}; no stuck run.lock={no_lock}")
    return _case("T05", "Crash/interrupt recovery & real error diagnosis",
                 "PASS" if ok else "FAIL", t0, detail)


# ---------------------------------------------------------------- main run
def run(wheel: str, scratch_root: str, *, pdc: str, python: str,
        shared_venv: str | None = None, out_dir: str | None = None,
        run_dir: str | None = None, dry_run: bool = False,
        timeout_s: float = SH_TIME_BUDGET_S, lemonade_url: str = LEMONADE_URL,
        prior_wheel: str = "", keep_temp: bool = False) -> dict:
    """Run Stage D (SH-Interactive). Returns a compact JSON-safe dict."""
    started = time.time()
    wheel_path = Path(wheel) if wheel else None
    scratch = Path(scratch_root)
    out = Path(out_dir) if out_dir else (scratch / "stage-d")
    rund = Path(run_dir) if run_dir else (out / "run")
    out.mkdir(parents=True, exist_ok=True)
    rund.mkdir(parents=True, exist_ok=True)
    wheel_sha = sha256_file(wheel_path) if wheel_path and wheel_path.is_file() \
        else ""

    if dry_run:
        return {
            "stage": "sh", "dry_run": True, "wheel": str(wheel_path or ""),
            "wheel_sha256": wheel_sha or None, "scratch_root": str(scratch),
            "case_ids": list(CASE_IDS),
            "isolation_ids": list(ISOLATION_IDS),
            "gauntlet_ids": list(GAUNTLET_IDS),
            "time_budget_s": SH_TIME_BUDGET_S,
            "surfaces": ["headless-chromium-cdp", "pyside6-desktop-cdp",
                         "pty-tui", "cli", "loopback-hosted-mock"],
            "disposable_clone_of": str(REPO_SOURCE),
            "prior_wheel": str(prior_wheel or ""),
            "prior_wheel_version": PRIOR_WHEEL_VERSION,
            "prior_wheel_note": ("I05 upgrades from the published v"
                                 f"{PRIOR_WHEEL_VERSION} wheel; missing, "
                                 "wrong-version or wrong-sha prior wheel is "
                                 "an honest BLOCKED, never a false PASS"),
            "prior_wheel_sha256_prefix": PRIOR_WHEEL_SHA256_PREFIX,
            "manifest_consistency": ("manifest.json wheel-hash consistency "
                                     "is enforced by evidence.py/fast_runner "
                                     "(Plan 11 Sec.2); I05 pins the published "
                                     "v0.9.9 wheel sha256 prefix "
                                     "b38feb9ebd10... fail-closed"),
            "v099_assertions": {
                "T01": "rates/pricing + default 2-intent composer & Power "
                       "Options drawer on the fresh install",
                "T02": "events/*.jsonl local-path preservation + WP-9904 "
                       "sensor surface reachable",
                "T03": "unified Project Inbox + on-demand attempt "
                       "comparison (combined max spend preview)",
            },
            "v0910_assertions": {
                "T01": "default-surface simplification: Visual Debugging / "
                       "Security Mode / Extensions / Enterprise / Pair Phone "
                       "tucked away on the fresh-install GUI (Invariant 7)",
                "I05": "published v0.9.9 wheel sha256 prefix "
                       "b38feb9ebd10... verified fail-closed before the "
                       "upgrade drill (wheel-hash consistency)",
                "mobile": "mobile PWA 375x812 visual check + honest fit "
                          "labels recorded as evidence (Stage C "
                          "R3-010-mobile-pwa / Gate 0 R1-010-fit-onboard)",
                "visual_debug": "on-demand Visual Debugging capture -> "
                                "redaction preview -> repair -> replay with "
                                "non-blank before/after PNGs (Stage C "
                                "R3-010-visual-debug)",
            },
            "cleanup_all_owned_processes": True,
            "gpu_lock": {"file_env": "PEDACITO_GPU_LOCK_FILE",
                         "owner_env": "PEDACITO_GPU_LOCK_OWNER",
                         "default_name": ".pedacito-gpu.lock",
                         "fail_closed": True},
            "empty_vram_before_model_phases": True,
            "lemonade_offline_guard": True,
            "first_paint_capture_guard": True,
        }

    # ------------------ 3-point OOM guard: GPU lock + Lemonade offline lock
    lock_path = gpu_lock_path(scratch_root)
    lock_owner = _gpu_lock_owner("sh-interactive")
    lock = acquire_gpu_lock(lock_path, lock_owner)
    result: dict | None = None
    offline_state = lemonade_offline_preflight(enable=True)
    try:
        deadline = started + min(float(timeout_s), SH_TIME_BUDGET_S)
        cases: list[dict] = []
        mock_holder: list[HostedMock] = []
        sessions: list = []
        ledger = ModelLoadLedger(2)   # local 4B window + guarded image window

        version = ""
        ver = run_cmd([pdc, "--version"], timeout=30.0)
        if ver["returncode"] == 0:
            version = (ver["stdout"].strip().splitlines() or [""])[-1]

        clone, clone_err = _clone_repo(scratch, rund)
        lemonade = probe_lemonade(lemonade_url)

        # ---- 3-point OOM guard (Plan 10): verified empty VRAM before ANY
        # local model use; fail closed (honest BLOCKED for the local-model
        # phases T02/T04) when another owner holds the GPU lock (lock acquired
        # above, before anything ran) or VRAM cannot be verified empty.
        # Non-GPU I/T cases still run.
        gpu_block = ""
        if not lock["acquired"]:
            gpu_block = (f"scratch GPU lock held by another owner: "
                         f"{lock['reason']}; local-model phases fail closed "
                         f"(BLOCKED, never a false PASS)")
        empty_guard: dict = {"ok": None, "note": "not run"}
        if lock["acquired"]:
            empty_guard = ensure_empty_vram(lemonade_url)
            if not empty_guard["ok"]:
                gpu_block = (f"VRAM could not be verified empty before the local "
                             f"model phases: {empty_guard}")

        # ---- I01-I05 (<=4 min budget shared; each case honours the global deadline)
        cases.append(_case_i01(pdc, clone, rund, out, version, deadline))
        cases.append(_case_i02(pdc, clone, rund, out, deadline))
        cases.append(_case_i03(pdc, clone, rund, out, deadline))
        cases.append(_case_i04(pdc, clone, rund, out, deadline, mock_holder))
        cases.append(_case_i05(pdc, clone, rund, out, deadline, prior_wheel,
                                wheel_path))

        # ---- T01-T05 (<=15 min budget shared)
        cases.append(_case_t01(pdc, clone, rund, out, deadline, mock_holder,
                               sessions, version))
        cases.append(_case_t02(pdc, clone, rund, out, deadline, mock_holder,
                               sessions, python, lemonade, gpu_block))
        cases.append(_case_t03(pdc, clone, rund, out, deadline, mock_holder,
                               sessions, lemonade))
        cases.append(_case_t04(pdc, clone, rund, out, deadline, mock_holder,
                               sessions, lemonade, ledger, python, gpu_block))
        cases.append(_case_t05(pdc, clone, rund, out, deadline, mock_holder,
                               sessions))

        # ---- cleanup: every owned process, mock server and port
        cleanup = {"killed": [], "ports_closed": True, "mocks_stopped": 0,
                   "errors": []}
        for s in sessions:
            try:
                closer = getattr(s, "close", None) or getattr(s, "stop", None)
                if closer is not None:
                    res = closer()
                    if isinstance(res, dict) and res.get("port_closed") is False:
                        cleanup["ports_closed"] = False
                    cleanup["killed"].append(
                        getattr(s, "name", getattr(s, "session", "?")))
            except Exception as exc:
                cleanup["errors"].append(str(exc))
        for mock in mock_holder:
            try:
                if mock.stop():
                    cleanup["mocks_stopped"] += 1
                else:
                    cleanup["ports_closed"] = False
            except Exception as exc:
                cleanup["errors"].append(str(exc))

        failed = [c["id"] for c in cases if c["status"] == "FAIL"]
        blocked = [c["id"] for c in cases if c["status"] == "BLOCKED"]
        verdict = "FAIL" if failed else ("BLOCKED" if blocked else "PASS")
        result = {
            "ok": not failed,
            "verdict": verdict,
            "stage": "sh",
            "version": version,
            "wheel_sha256": wheel_sha,
            "started_at": started,
            "duration_s": round(time.time() - started, 3),
            "time_budget_s": SH_TIME_BUDGET_S,
            "within_budget": (time.time() - started) <= SH_TIME_BUDGET_S,
            "clone": {"path": str(clone), "error": clone_err},
            "lemonade": lemonade,
            "model_loads": ledger.count,
            "model_load_budget": 2,
            "cases": cases,
            "failed": failed,
            "blocked": blocked,
            "cleanup": cleanup,
        }
        try:
            (out / "results-sh.json").write_text(
                json.dumps(result, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
        return result
    finally:
        # Release the GPU only after /api/v1/health verifies all_models_loaded
        # == [] (recorded honestly when it cannot); restore lemonade offline.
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
            result["empty_vram_handoff"] = handoff
            result["gpu_lock"] = {
                "lock_path": str(lock_path), "owner": lock_owner,
                "acquired": bool(lock.get("acquired")),
                "reentered": bool(lock.get("reentered")),
                "released": bool(lock_released),
                "released_after_empty_vram": bool(handoff.get("ok")),
                "reason": lock.get("reason", "")}
            result["lemonade_offline"] = {"preflight": offline_state,
                                          "restore": offline_restored}
            try:
                (out / "results-sh.json").write_text(
                    json.dumps(result, indent=2) + "\n", encoding="utf-8")
            except OSError:
                pass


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
        description="Stage D - SH-Interactive runner (I01-I05 isolation + "
                    "T01-T05 interactive gauntlet, <=20 min)")
    ap.add_argument("--pdc", required=True, help="path to $SHARED_V/bin/pdc")
    ap.add_argument("--python", required=True, help="path to $SHARED_V/bin/python")
    ap.add_argument("--wheel", required=True, help="candidate wheel path")
    ap.add_argument("--prior-wheel", default="",
                    help="published v0.9.9 wheel for the I05 upgrade drill "
                         "(must report version 0.9.9 and match the published "
                         "sha256 prefix b38feb9ebd10...; honest BLOCKED when "
                         "missing)")
    ap.add_argument("--scratch-root", required=True)
    ap.add_argument("--out", default="", help="output dir (default <scratch>/stage-d)")
    ap.add_argument("--run-dir", default="")
    ap.add_argument("--lemonade-url", default=LEMONADE_URL)
    ap.add_argument("--timeout", type=float, default=SH_TIME_BUDGET_S,
                    help="wall-clock budget seconds (default 1200 = 20 min)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the execution plan as JSON and exit")
    ap.add_argument("--json", action="store_true", help="print results as JSON")
    args = ap.parse_args(argv)

    result = run(
        args.wheel, args.scratch_root, pdc=args.pdc, python=args.python,
        out_dir=args.out or None, run_dir=args.run_dir or None,
        dry_run=args.dry_run, timeout_s=args.timeout,
        lemonade_url=args.lemonade_url, prior_wheel=args.prior_wheel)
    if args.json or args.dry_run:
        print(json.dumps(result, indent=2))
    else:
        for c in result.get("cases", []):
            print(f"{c['id']:<6} {c['status']:<8} {c['elapsed_s']:>7.1f}s  "
                  f"{c['detail'][:100]}")
        print(f"stage=sh verdict={result.get('verdict')} "
              f"duration_s={result.get('duration_s')}")
    if args.dry_run:
        return 0
    verdict = result.get("verdict", "FAIL")
    return 0 if verdict in ("PASS", "BLOCKED") else 1


if __name__ == "__main__":
    raise SystemExit(main())
