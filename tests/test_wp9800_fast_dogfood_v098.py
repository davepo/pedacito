#!/usr/bin/env python3
"""WP-9800 negative-control tests for the Plan 10 v0.9.8 dogfood harness.

Fast (stdlib + pytest only, loopback networking at most, no GPU, no Chrome,
no live drivers).  Proves the v0.9.8 hardening contracts:

* Gate 0 fails fast on identical/missing DeepSeek pricing and on card/profile
  surfaces that omit visible rates or explicit Unknown/Unverified wording.
* ``lane_gpu_visual`` refuses window-1 auto-resume: resume happens ONLY on an
  explicit release marker + verified GPU lock release + expected residency,
  with NO wall-clock auto-resume timer anywhere in the source.
* ``fast_runner`` GPU lockfile helpers (atomic acquire, same-owner re-entry,
  owner-only release, ``PEDACITO_GPU_LOCK_FILE`` override), the fail-closed
  Lemonade health check, the ``LemonadeOfflineGuard`` restore-on-exception
  behaviour and the reorganized ``EVIDENCE_STORE`` path.
* First-paint / blank-PNG guards: solid single-color PNGs are rejected and
  leave no artifact; varied PNGs pass; the readiness query demands
  ``document.readyState === 'complete'``, a non-zero bounding box and two
  ``requestAnimationFrame`` ticks.
* v0.9.8 case coverage contracts: GPU dry-run plan carries ``R13-098-newuser``
  with the hard 4B-only boundary and zero hint words; ``lanes_nongpu``
  registers the new B1/B2/B3 case ids; ``sh_interactive`` keeps the T01-T05
  v0.9.8 markers and a valid dry-run; ``cost_ledger`` queries a synthetic
  sqlite DB read-only.
* GPU phase guards / health handoff presence: empty-VRAM verification before
  gpu/sh handoff, Lemonade offline guard usage, GP1/GP7 checks and the
  preserved ``MODEL_LOAD_BUDGET == 2``.

ASCII-only and cp1252-safe by construction.
"""
from __future__ import annotations

import ast
import base64
import hashlib
import http.server
import importlib.util
import inspect
import json
import os
import re
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
DOGFOOD = REPO / "scripts" / "dogfood"
IS_WINDOWS = os.name == "nt"

EXPECTED_EVIDENCE_STORE = (
    "/mnt/hdd/projects/reference/cross-version/dogfooding_reference/"
    "dogfood-regression-evidence/evidence.py"
)

_LOADED: dict = {}


def load_script(name: str):
    """Import ``scripts/dogfood/<name>.py`` by path (cached per process)."""
    if name in _LOADED:
        return _LOADED[name]
    path = DOGFOOD / f"{name}.py"
    assert path.is_file(), f"script not landed yet: {path}"
    spec = importlib.util.spec_from_file_location(f"wp9800_{name}", path)
    module = importlib.util.module_from_spec(spec)
    saved_path = list(sys.path)
    saved_dwb = sys.dont_write_bytecode
    sys.path.insert(0, str(DOGFOOD))
    sys.dont_write_bytecode = True  # keep scripts/dogfood/__pycache__ clean
    try:
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
        sys.dont_write_bytecode = saved_dwb
    _LOADED[name] = module
    return module


def script_source(name: str) -> str:
    return (DOGFOOD / f"{name}.py").read_text(encoding="utf-8",
                                              errors="replace")


# --------------------------------------------------------------------- PNGs
def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return (len(data).to_bytes(4, "big") + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


def make_png(width: int = 16, height: int = 16,
             pixel=lambda x, y: b"\x10\x20\x30") -> bytes:
    """Minimal valid non-interlaced 8-bit RGB PNG built with stdlib only."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # filter type 0 (None)
        for x in range(width):
            rows.extend(pixel(x, y))
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(bytes(rows), 6))
            + _png_chunk(b"IEND", b""))


SOLID_PNG = make_png()
VARIED_PNG = make_png(pixel=lambda x, y: bytes((x * 16 % 256, y * 16 % 256, 200)))


# ------------------------------------------------------------------ helpers
class _StopSleep(Exception):
    """Raised by the fake sleep to prove wait_for_window1_resume never ends."""


def make_fake_sleep(limit: int, action=None):
    calls = {"n": 0}

    def sleep(seconds):
        calls["n"] += 1
        if action is not None:
            action(calls["n"])
        if calls["n"] > limit:
            raise _StopSleep(f"sleep called {calls['n']} times: helper never "
                             "returned on its own")
    sleep.calls = calls
    return sleep


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _HealthHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence stderr chatter
        pass

    def do_GET(self):
        payload = getattr(self.server, "payload", None)
        body = payload if isinstance(payload, (bytes, bytearray)) else \
            json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def health_server(payload):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
    srv.payload = payload
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv


# =========================================================================
# 1. Gate 0 fail-fast negative controls
# =========================================================================
def test_gate0_check_deepseek_pricing_negative_controls():
    gate = load_script("gate0")
    check = gate.check_deepseek_pricing
    flash = dict(gate.DEEPSEEK_FLASH_RATES)
    pro = dict(gate.DEEPSEEK_PRO_RATES)

    # distinct verified pricing -> ok
    ok, msg = check(flash, pro)
    assert ok is True, msg
    assert "distinct" in msg.lower()

    # identical input/output/cache rates -> fail fast with a clear reason
    same = {"price_input_per_mtok": 0.15, "price_output_per_mtok": 0.60,
            "price_cached_per_mtok": 0.003}
    ok, msg = check(same, dict(same))
    assert ok is False
    assert "distinct" in msg.lower() or "identical" in msg.lower(), msg

    # identical input rate only -> still fails
    ok, msg = check({"price_input_per_mtok": 0.15,
                     "price_output_per_mtok": 0.60},
                    {"price_input_per_mtok": 0.15,
                     "price_output_per_mtok": 1.98})
    assert ok is False and "not distinct" in msg.lower(), msg

    # identical cache-read rate only -> fails
    ok, msg = check({"price_input_per_mtok": 0.15,
                     "price_output_per_mtok": 0.60,
                     "price_cached_per_mtok": 0.022},
                    {"price_input_per_mtok": 0.66,
                     "price_output_per_mtok": 1.98,
                     "price_cached_per_mtok": 0.022})
    assert ok is False and "cache" in msg.lower(), msg

    # missing rates -> fail fast
    ok, msg = check({"price_output_per_mtok": 0.60}, pro)
    assert ok is False and "missing" in msg.lower(), msg
    ok, msg = check(flash, {})
    assert ok is False and "missing" in msg.lower(), msg

    # non-positive rates -> fail fast
    ok, msg = check({"price_input_per_mtok": 0.0,
                     "price_output_per_mtok": 0.60}, pro)
    assert ok is False and "positive" in msg.lower(), msg
    ok, msg = check(flash, {"price_input_per_mtok": -1.0,
                            "price_output_per_mtok": 1.98})
    assert ok is False and "positive" in msg.lower(), msg

    # garbage payloads fail closed
    ok, msg = check(None, pro)
    assert ok is False
    ok, msg = check(flash, "not-a-dict")
    assert ok is False

    # alternate key spellings are understood
    ok, msg = check({"input_per_mtok": 0.15, "output_per_mtok": 0.60},
                    {"input": 0.66, "output": 1.98})
    assert ok is True, msg


def test_gate0_check_card_rates_text_negative_controls():
    gate = load_script("gate0")
    check = gate.check_card_rates_text
    flash = dict(gate.DEEPSEEK_FLASH_RATES)

    # visible rates -> ok
    text = ("deepseek-flash  input $0.15 /Mtok  output $0.60 /Mtok  "
            "cache $0.003 /Mtok  effective 2026-12 catalog verified")
    ok, msg = check(text, flash)
    assert ok is True, msg

    # known rates but the surface omits them -> fail fast
    ok, msg = check("deepseek-flash row with no pricing at all", flash)
    assert ok is False and "omit" in msg.lower(), msg

    # partially visible (missing the cache token) -> fail fast
    ok, msg = check("deepseek-flash input $0.15 output $0.60 (no cache rate)",
                    flash)
    assert ok is False and "omit" in msg.lower(), msg

    # unknown rates without explicit Unknown/Unverified wording -> fail fast
    ok, msg = check("deepseek-future-xyz listed with no provenance",
                    {"unknown": True})
    assert ok is False and "unknown" in msg.lower(), msg

    # unknown rates with explicit wording -> ok (both spellings)
    ok, msg = check("deepseek-future-xyz: rates Unknown / unverified "
                    "host estimate", {"unknown": True})
    assert ok is True, msg
    ok, msg = check("deepseek-future-xyz rate source: unverified",
                    {"rate_source": "unverified_host_estimate"})
    assert ok is True, msg

    # rates payload missing input/output but no unknown marker -> fail fast
    ok, msg = check("some surface", {"price_cached_per_mtok": 0.003})
    assert ok is False, msg

    # non-dict rates payload -> fail fast
    ok, msg = check("surface", "not-a-dict")
    assert ok is False and "dict" in msg.lower(), msg


def test_gate0_g03_failure_path_uses_rate_helpers_and_fails_fast():
    """The real G0.3 case must route through the helpers and raise GateFailure."""
    gate = load_script("gate0")
    runner_cls = next(v for v in vars(gate).values()
                      if isinstance(v, type) and hasattr(v, "case_g03"))
    src = inspect.getsource(runner_cls.case_g03)
    assert "check_deepseek_pricing(" in src, (
        "G0.3 must verify persisted DeepSeek Flash/Pro pricing via "
        "check_deepseek_pricing()")
    assert src.count("check_card_rates_text(") >= 3, (
        "G0.3 must verify visible rates on import rows and post-import "
        "card/profile surfaces via check_card_rates_text()")
    assert "GateFailure" in src, "G0.3 must fail fast with GateFailure"
    # every helper call site must convert ok=False into a raised GateFailure
    assert re.search(r"if not ok(?:2)?:\s*\n\s*raise GateFailure", src), (
        "G0.3 rate-check failures must raise GateFailure immediately")
    # G0.3 is registered in the gate case table
    full = script_source("gate0")
    assert '("G0.3",' in full, "G0.3 case not registered in run_gate0"
    # G0.5 fresh-CLI dry-run checks exist (delegated to _fresh_cli_onboarding)
    g05 = inspect.getsource(runner_cls.case_g05)
    g05_helper = inspect.getsource(runner_cls._fresh_cli_onboarding)
    g05_all = g05 + g05_helper
    for token in ("doctor", "config", "--init", "ask"):
        assert token in g05_all, f"G0.5 fresh-CLI check missing {token!r}"


# =========================================================================
# 2. GPU lock / no auto-resume negative controls
# =========================================================================
def test_window1_resume_refuses_while_gpu_lock_held(tmp_path):
    lane = load_script("lane_gpu_visual")
    marker = tmp_path / "release.marker"
    lock = tmp_path / ".pedacito-gpu.lock"
    lock.write_text(json.dumps({"owner": "other-session", "pid": 4242,
                                "acquired_at": "now"}), encoding="utf-8")
    marker.write_text("release", encoding="utf-8")

    # explicit marker exists BUT another owner holds the GPU lock -> refuse
    allowed, reason = lane.window1_resume_allowed(marker, lock,
                                                  owner="me")
    assert allowed is False
    assert "lock" in reason.lower(), reason

    # corrupt lockfile is still an existing claim (fail closed)
    lock.write_text("not-json", encoding="utf-8")
    allowed, reason = lane.window1_resume_allowed(marker, lock, owner="me")
    assert allowed is False and "unreadable" in reason.lower(), reason
    lock.unlink()

    # no marker at all -> refuse even with a free lock
    marker.unlink()
    allowed, reason = lane.window1_resume_allowed(marker, lock, owner="me")
    assert allowed is False and "marker" in reason.lower(), reason

    # marker + free lock + expected empty residency -> allowed
    marker.write_text("release", encoding="utf-8")
    allowed, reason = lane.window1_resume_allowed(
        marker, lock, owner="me", health_fn=lambda: [])
    assert allowed is True, reason

    # marker + lock held by the SAME owner -> allowed (hand-off back to us)
    lock.write_text(json.dumps({"owner": "me", "pid": 1}), encoding="utf-8")
    allowed, reason = lane.window1_resume_allowed(
        marker, lock, owner="me", health_fn=lambda: [])
    assert allowed is True, reason
    lock.unlink()

    # unexpected resident models -> refuse
    allowed, reason = lane.window1_resume_allowed(
        marker, lock, owner="me", health_fn=lambda: ["Qwen-14B"],
        expected_loaded=("Qwen-4B",))
    assert allowed is False and "unexpected" in reason.lower(), reason

    # expected resident model present -> allowed
    allowed, reason = lane.window1_resume_allowed(
        marker, lock, owner="me", health_fn=lambda: ["Qwen-4B"],
        expected_loaded=("Qwen-4B",))
    assert allowed is True, reason

    # unreachable health probe -> refuse (fail closed)
    allowed, reason = lane.window1_resume_allowed(
        marker, lock, owner="me",
        health_fn=lambda: ["__probe_failed__"])
    assert allowed is False and "unreachable" in reason.lower(), reason

    # raising health probe -> refuse (fail closed)
    def boom():
        raise OSError("connection refused")
    allowed, reason = lane.window1_resume_allowed(
        marker, lock, owner="me", health_fn=boom)
    assert allowed is False and "health" in reason.lower(), reason


def test_wait_for_window1_resume_has_no_wall_clock_auto_resume(tmp_path):
    lane = load_script("lane_gpu_visual")
    src = script_source("lane_gpu_visual")
    tree = ast.parse(src)

    # (static) the v0.9.7 auto-resume trap is gone for good: no code
    # identifier and no string constant may revive pause_timeout /
    # PEDACITO_WINDOW1_PAUSE_TIMEOUT_S (prose in comments is fine).
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and "pause_timeout" in node.id.lower():
            pytest.fail(f"auto-resume identifier reintroduced: {node.id}")
        if isinstance(node, ast.Attribute) and "pause_timeout" in node.attr.lower():
            pytest.fail(f"auto-resume attribute reintroduced: {node.attr}")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            low = node.value.lower()
            assert "pause_timeout" not in low, (
                "auto-resume env/timeout key must stay removed from code: "
                f"{node.value!r}")
            assert "pedacito_window1_pause_timeout_s" not in low, (
                "PEDACITO_WINDOW1_PAUSE_TIMEOUT_S must stay removed from "
                "code strings")

    # (static) the wait helper takes no timeout/deadline parameter and can
    # only ever return timed_out=False
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef)
              and n.name == "wait_for_window1_resume")
    argnames = {a.arg for a in fn.args.args} | {a.arg for a in fn.args.kwonlyargs}
    assert not (argnames & {"timeout", "deadline", "max_wait_s", "timeout_s"}), (
        f"wait_for_window1_resume must not accept a wall-clock budget: "
        f"{sorted(argnames)}")
    returned = [n for n in ast.walk(fn) if isinstance(n, ast.Return)
                and isinstance(n.value, ast.Dict)]
    assert returned, "wait_for_window1_resume must return a summary dict"
    for ret in returned:
        keys = {k.value for k in ret.value.keys if isinstance(k, ast.Constant)}
        assert "timed_out" in keys
        idx = [i for i, k in enumerate(ret.value.keys)
               if isinstance(k, ast.Constant) and k.value == "timed_out"][0]
        val = ret.value.values[idx]
        assert isinstance(val, ast.Constant) and val.value is False, (
            "timed_out must be a literal False (never an auto-resume timeout)")

    # (behavioral) while the lock is held by another owner and no marker
    # exists, the helper blocks forever: the fake sleep explodes instead of
    # the helper ever returning "resumed".
    marker = tmp_path / "release.marker"
    lock = tmp_path / ".pedacito-gpu.lock"
    lock.write_text(json.dumps({"owner": "other-session", "pid": 1}),
                    encoding="utf-8")
    sleeper = make_fake_sleep(6)
    with pytest.raises(_StopSleep):
        lane.wait_for_window1_resume(marker, lock, owner="me", sleep=sleeper)
    assert not marker.exists() and lock.exists()

    # (behavioral) it resumes exactly when the marker appears AND the lock is
    # released - time alone never resumes it.
    marker2 = tmp_path / "release2.marker"
    lock2 = tmp_path / "gpu2.lock"
    lock2.write_text(json.dumps({"owner": "other-session", "pid": 1}),
                     encoding="utf-8")

    def unblock(n):
        if n == 3:
            marker2.write_text("release", encoding="utf-8")
            lock2.unlink()

    sleeper2 = make_fake_sleep(10, action=unblock)
    res = lane.wait_for_window1_resume(marker2, lock2, owner="me",
                                       sleep=sleeper2)
    assert res["resumed"] is True
    assert res["timed_out"] is False
    assert res["refusals"] >= 3, res
    assert marker2.exists() and not lock2.exists()


# =========================================================================
# 3. fast_runner GPU lock helpers / Lemonade guards / evidence store
# =========================================================================
def test_fast_runner_gpu_lock_helpers(tmp_path, monkeypatch):
    fr = load_script("fast_runner")
    lock = tmp_path / "scratch" / ".pedacito-gpu.lock"

    # gpu_lock_path default + PEDACITO_GPU_LOCK_FILE override
    monkeypatch.delenv("PEDACITO_GPU_LOCK_FILE", raising=False)
    assert fr.gpu_lock_path(tmp_path / "scratch") == \
        tmp_path / "scratch" / ".pedacito-gpu.lock"
    override = tmp_path / "custom.lock"
    monkeypatch.setenv("PEDACITO_GPU_LOCK_FILE", str(override))
    assert fr.gpu_lock_path(tmp_path / "scratch") == override

    # atomic acquire; empty owner refused
    with pytest.raises(fr.GpuLockError):
        fr.acquire_gpu_lock(lock, "")
    first = fr.acquire_gpu_lock(lock, "owner-a")
    assert first["reentered"] is False
    assert lock.exists()

    # same-owner re-entry works and does not clobber the file
    again = fr.acquire_gpu_lock(lock, "owner-a")
    assert again["reentered"] is True
    before = lock.read_text(encoding="utf-8")

    # contention: another owner fails closed without modifying the lockfile
    with pytest.raises(fr.GpuLockContention):
        fr.acquire_gpu_lock(lock, "owner-b")
    assert lock.read_text(encoding="utf-8") == before

    # release only by the owner
    assert fr.release_gpu_lock(lock, "owner-b") is False
    assert lock.exists()
    assert fr.release_gpu_lock(lock, "owner-a") is True
    assert not lock.exists()
    assert fr.release_gpu_lock(lock, "owner-a") is False  # already gone

    # corrupt/unreadable lockfile: fail closed for everyone
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("garbage-not-json", encoding="utf-8")
    with pytest.raises(fr.GpuLockContention):
        fr.acquire_gpu_lock(lock, "owner-c")
    assert fr.release_gpu_lock(lock, "owner-c") is False  # unreadable
    lock.unlink()


def test_fast_runner_lemonade_health_loopback():
    fr = load_script("fast_runner")
    srv = health_server({"status": "ok", "all_models_loaded": []})
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        info = fr.check_lemonade_empty(base, timeout=2.0)
        assert info["ok"] is True and info["reachable"] is True, info
        assert info["loaded"] == []
        # fail-closed assert passes on an empty residency
        assert fr.assert_lemonade_empty(base, timeout=2.0)["ok"] is True

        srv.payload = {"status": "ok",
                       "all_models_loaded": [{"model": "Qwen-4B"}]}
        info = fr.check_lemonade_empty(base, timeout=2.0)
        assert info["ok"] is False and info["reachable"] is True, info
        assert info["loaded"] == ["Qwen-4B"]
        assert "Qwen-4B" in info["error"]
        with pytest.raises(fr.LemonadeNotReadyError):
            fr.assert_lemonade_empty(base, timeout=2.0)

        # malformed / missing-key payloads fail closed
        srv.payload = b"{not json"
        info = fr.check_lemonade_empty(base, timeout=2.0)
        assert info["ok"] is False and info["reachable"] is True, info
        srv.payload = {"status": "ok"}
        info = fr.check_lemonade_empty(base, timeout=2.0)
        assert info["ok"] is False and "all_models_loaded" in info["error"]
        srv.payload = {"all_models_loaded": "not-a-list"}
        info = fr.check_lemonade_empty(base, timeout=2.0)
        assert info["ok"] is False and "not a list" in info["error"]
    finally:
        srv.shutdown()
        srv.server_close()

    # unreachable server: fail closed (never a false ok)
    dead = free_port()
    info = fr.check_lemonade_empty(f"http://127.0.0.1:{dead}", timeout=1.0)
    assert info["ok"] is False and info["reachable"] is False, info
    with pytest.raises(fr.LemonadeNotReadyError):
        fr.assert_lemonade_empty(f"http://127.0.0.1:{dead}", timeout=1.0)


def test_fast_runner_parse_lemonade_offline():
    fr = load_script("fast_runner")
    assert fr.parse_lemonade_offline("offline true\n") is True
    assert fr.parse_lemonade_offline("  OFFLINE  FALSE \nother: 1\n") is False
    assert fr.parse_lemonade_offline("no offline key here") is None
    assert fr.parse_lemonade_offline("") is None


def test_fast_runner_offline_guard_restores_on_exception(monkeypatch):
    fr = load_script("fast_runner")
    calls: list = []

    monkeypatch.setattr(
        fr, "lemonade_offline_state",
        lambda **kw: {"available": True, "offline": False, "error": ""})

    def fake_set(value, *, timeout=10.0):
        calls.append(value)
        return {"ok": True, "value": bool(value), "error": ""}

    monkeypatch.setattr(fr, "set_lemonade_offline", fake_set)

    guard = fr.LemonadeOfflineGuard(enabled=True, timeout=1.0)
    with pytest.raises(RuntimeError):
        with guard:
            assert guard.changed is True
            assert guard.previous is False
            raise RuntimeError("boom")
    # previous state restored even though the body raised
    assert calls == [True, False], calls
    assert guard.changed is False

    # already-offline host: no toggle, nothing to restore
    calls.clear()
    monkeypatch.setattr(
        fr, "lemonade_offline_state",
        lambda **kw: {"available": True, "offline": True, "error": ""})
    guard2 = fr.LemonadeOfflineGuard(enabled=True, timeout=1.0)
    with guard2:
        assert guard2.changed is False
        assert guard2.reason == "already offline"
    assert calls == []

    # missing lemonade CLI: skipped, never fatal
    calls.clear()
    monkeypatch.setattr(
        fr, "lemonade_offline_state",
        lambda **kw: {"available": False, "offline": None, "error": ""})
    guard3 = fr.LemonadeOfflineGuard(enabled=True, timeout=1.0)
    with guard3:
        assert guard3.skipped is True
    assert calls == []

    # disabled: no interaction at all
    calls.clear()
    guard4 = fr.LemonadeOfflineGuard(enabled=False)
    with guard4:
        assert guard4.skipped is True and guard4.changed is False
    assert calls == []


def test_fast_runner_evidence_store_reorganized_path():
    fr = load_script("fast_runner")
    assert str(fr.EVIDENCE_STORE).replace("\\", "/") == EXPECTED_EVIDENCE_STORE, (
        f"EVIDENCE_STORE must point at the reorganized dogfooding reference: "
        f"{fr.EVIDENCE_STORE}")


# =========================================================================
# 4. First-paint / blank PNG negative controls
# =========================================================================
def test_png_is_nonblank_rejects_solid_accepts_varied(tmp_path):
    gate = load_script("gate0")
    cdp = load_script("desktop_cdp")

    # gate0 API: bytes/path -> bool
    assert gate.png_is_nonblank(SOLID_PNG) is False
    assert gate.png_is_nonblank(VARIED_PNG) is True
    assert gate.png_is_nonblank(b"") is False
    assert gate.png_is_nonblank(b"not a png at all" * 8) is False
    solid_path = tmp_path / "solid.png"
    solid_path.write_bytes(SOLID_PNG)
    assert gate.png_is_nonblank(solid_path) is False

    # desktop_cdp API: path -> (bool, reason)
    varied_path = tmp_path / "varied.png"
    varied_path.write_bytes(VARIED_PNG)
    ok, why = cdp.png_is_nonblank(solid_path)
    assert ok is False and "blank" in why.lower(), why
    ok, why = cdp.png_is_nonblank(varied_path)
    assert ok is True, why
    ok, why = cdp.png_is_nonblank(tmp_path / "missing.png")
    assert ok is False, why


class _Gate0FakeBrowser:
    """Minimal stand-in exposing eval()/call() like gate0.HeadlessBrowser."""

    def __init__(self, png_bytes):
        self.png = png_bytes
        self.screenshots = 0

    def eval(self, js):
        assert "readyState" in js
        return {"ok": True, "root": "#app", "readyState": "complete",
                "width": 800, "height": 600}

    def call(self, method, params=None):
        assert method == "Page.captureScreenshot"
        self.screenshots += 1
        return {"data": base64.b64encode(self.png).decode("ascii")}


def test_gate0_capture_screenshot_verified_rejects_blank(tmp_path):
    gate = load_script("gate0")
    out = tmp_path / "r3-webgui.png"

    fake = _Gate0FakeBrowser(SOLID_PNG)
    with pytest.raises(gate.GateFailure) as excinfo:
        gate.capture_screenshot_verified(fake, out, timeout=2.0)
    assert "blank" in str(excinfo.value).lower()
    assert not out.exists(), "a blank PNG must never be left as an artifact"

    ok_fake = _Gate0FakeBrowser(VARIED_PNG)
    res = gate.capture_screenshot_verified(ok_fake, out, timeout=2.0)
    assert Path(res).exists() and Path(res).read_bytes() == VARIED_PNG


class _CdpFake:
    """Minimal CDPClient stand-in for desktop_cdp guards.

    Returns BOTH ``readyState`` and ``ready_state`` keys so the test passes
    regardless of which spelling the driver reads (the real JS emits
    ``readyState``; see cross-review findings).
    """

    def __init__(self, png_bytes, raf_ticks=2):
        self.png = png_bytes
        self.raf_ticks = raf_ticks
        self.screenshots = 0

    def eval_js(self, expr):
        if "requestAnimationFrame" in expr:
            return {"raf_ticks": self.raf_ticks}
        return {"readyState": "complete", "ready_state": "complete",
                "root": {"sel": "#app", "width": 1024, "height": 768},
                "body_children": 5}

    def call(self, method, params=None):
        assert method == "Page.captureScreenshot"
        self.screenshots += 1
        return {"data": base64.b64encode(self.png).decode("ascii")}


def test_desktop_cdp_capture_rejects_blank_and_never_saves(tmp_path):
    cdp = load_script("desktop_cdp")
    out = tmp_path / "r4-desktop.png"

    fake = _CdpFake(SOLID_PNG)
    with pytest.raises(RuntimeError) as excinfo:
        cdp.capture_screenshot_verified(fake, out, timeout=2.0)
    assert "blank" in str(excinfo.value).lower()
    assert not out.exists(), "blank PNG must be unlinked, not sealed"

    ok_fake = _CdpFake(VARIED_PNG)
    res = cdp.capture_screenshot_verified(ok_fake, out, timeout=2.0)
    assert res["ok"] is True
    assert Path(res["out"]).read_bytes() == VARIED_PNG

    # fewer than two rAF ticks -> first-paint guard refuses the capture
    no_paint = _CdpFake(VARIED_PNG, raf_ticks=1)
    out2 = tmp_path / "never.png"
    with pytest.raises(RuntimeError):
        cdp.capture_screenshot_verified(no_paint, out2, timeout=2.0)
    assert not out2.exists()
    assert no_paint.screenshots == 0, "must not capture before first paint"


def test_gui_session_screenshot_blank_returns_false_without_artifact(
        tmp_path, monkeypatch):
    lane = load_script("lane_gpu_visual")

    class _FakeCdpModule:
        @staticmethod
        def capture_screenshot_verified(cdp, out_path, **kwargs):
            raise RuntimeError("blank screenshot rejected (solid frame); "
                               "file not saved")

    monkeypatch.setattr(lane, "load_cdp_module",
                        lambda: _FakeCdpModule)
    gui = lane.GuiSession(pdc="pdc", project=tmp_path, log_dir=tmp_path,
                          env={}, name="wp9800-blank")
    out = tmp_path / "r13-098-first-screen.png"
    assert gui.screenshot(out) is False
    assert not out.exists(), "no blank artifact may remain"
    assert any("rejected" in e for e in gui.errors), gui.errors


def test_wait_first_paint_query_contract():
    gate = load_script("gate0")
    cdp = load_script("desktop_cdp")

    # gate0 readiness JS: readyState complete + non-zero bbox + 2x rAF
    gsrc = inspect.getsource(gate.wait_first_paint)
    assert "document.readyState !== 'complete'" in gsrc
    assert "getBoundingClientRect" in gsrc
    assert "r.width > 0 && r.height > 0" in gsrc
    assert gsrc.count("requestAnimationFrame") >= 2, (
        "must await two requestAnimationFrame ticks")

    # desktop_cdp readiness JS + rAF counter
    dsrc = inspect.getsource(cdp._first_paint_state_js)
    assert "document.readyState" in dsrc
    assert "r.width > 0 && r.height > 0" in dsrc
    raf = cdp._RAF_TWO_TICKS_JS
    assert "n >= 2" in raf and "requestAnimationFrame" in raf
    wsrc = inspect.getsource(cdp.wait_first_paint)
    assert "raf_ticks" in wsrc and ">= 2" in wsrc


# =========================================================================
# 5. v0.9.8 case coverage contracts
# =========================================================================
FORBIDDEN_HINT_WORDS = (
    "settings", "auto-tune", "topbar", "wizard", "modal", "tab", "button",
    "menu", "flag", "checkbox", "dropdown", "selector", "click", "profile",
)


def test_lane_gpu_visual_dry_run_plan_v098(tmp_path):
    lane = load_script("lane_gpu_visual")
    plan = lane.run("", str(tmp_path), pdc="pdc", python=sys.executable,
                    out_dir=str(tmp_path / "stage-c"), dry_run=True)
    assert plan.get("dry_run") is True
    assert plan.get("stage") == "gpu"
    assert plan.get("model_load_budget") == 2

    cases = plan.get("cases") or []
    assert "R13-098-newuser" in cases, (
        f"dry-run plan missing the v0.9.8 blind case: {cases}")
    assert plan.get("blind_case_id") == "R13-098-newuser"
    v098 = set(plan.get("v098_cases") or [])
    for cid in ("R3-098-rates", "R5-098-loops", "R1-098-polish",
                "R13-098-newuser", "gp1-error-control", "gp1-cancel",
                "gp7-final-coding-check"):
        assert cid in v098, f"dry-run v098_cases missing {cid}"
        assert cid in cases, f"dry-run cases missing {cid}"

    # hard 4B-only safety boundary embedded; zero hint words in the blind prompt
    assert plan.get("blind_prompt_hint_free") is True
    assert plan.get("blind_prompt_safety_4b_only") is True
    prompt = lane.R13_098_NEWUSER_TASK
    assert lane.R13_098_4B_ONLY_RULE in prompt
    assert lane.blind_task_has_no_hints(prompt) is True
    low = prompt.lower()
    for word in FORBIDDEN_HINT_WORDS:
        assert not re.search(r"\b" + re.escape(word.lower()) + r"\b", low), (
            f"blind prompt leaks forbidden hint word {word!r}")
    # a prompt missing the boundary must be detected
    assert lane.blind_prompt_has_4b_only_rule("explore freely") is False

    # OOM-guard + first-paint guard advertised in the plan
    guard = plan.get("gpu_lock") or {}
    assert "removed" in str(guard.get("auto_resume_timers", "")).lower()
    assert plan.get("lemonade_offline_guard") is True
    assert plan.get("first_paint_capture_guard") is True


def test_lanes_nongpu_v098_case_registration():
    lanes = load_script("lanes_nongpu")
    worker = lanes.LaneWorker
    b1 = inspect.getsource(worker._b1)
    b2 = inspect.getsource(worker._b2)
    b3 = inspect.getsource(worker._b3)
    assert '"R6-098-diagnose"' in b1, "B1 must register R6-098-diagnose"
    assert '"R7-098-cost-bench"' in b1, "B1 must register R7-098-cost-bench"
    assert '"R11-098-skills"' in b2, "B2 must register R11-098-skills"
    assert '"R5-098-loops"' in b3, "B3 must register R5-098-loops"
    assert '"R12-098-intel-bench"' in b3, \
        "B3 must register R12-098-intel-bench"
    assert '"R12-098-catalog"' in b3, "B3 must register R12-098-catalog"
    # R6-098 must cover the long-prose control and canary redaction contract
    assert "prose" in b1.lower() and "redact" in b1.lower()
    # R12-098 catalog must exercise signed update / tamper / rollback
    assert "signed" in b3.lower() or "tamper" in b3.lower()


def test_sh_interactive_v098_markers_and_dry_run(tmp_path):
    sh = load_script("sh_interactive")
    plan = sh.run("", str(tmp_path), pdc="pdc", python=sys.executable,
                  out_dir=str(tmp_path / "stage-d"), dry_run=True)
    assert plan.get("dry_run") is True
    assert plan.get("stage") == "sh"
    for cid in ("T01", "T02", "T03", "T04", "T05"):
        assert cid in (plan.get("case_ids") or []), \
            f"dry-run case_ids missing {cid}"
    assert plan.get("gpu_lock", {}).get("fail_closed") is True
    assert plan.get("empty_vram_before_model_phases") is True
    assert plan.get("lemonade_offline_guard") is True
    assert plan.get("first_paint_capture_guard") is True

    # v0.9.8 markers/helpers inside each T-case
    t01 = inspect.getsource(sh._case_t01)
    assert "_case_t01_rates(" in t01 and "v0.9.8" in t01
    t02 = inspect.getsource(sh._case_t02)
    assert "_loop_evidence(" in t02 and "skills" in t02 and "v0.9.8" in t02
    t03 = inspect.getsource(sh._case_t03)
    assert '"--loop", "direct"' in t03 and "v0.9.8" in t03
    t05 = inspect.getsource(sh._case_t05)
    assert "autopsy" in t05 and "v0.9.8" in t05


def _make_ledger_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE session_v2 ("
            "id TEXT, project_id TEXT, title TEXT, directory TEXT, "
            "scope TEXT, model TEXT, cost REAL, tokens_input INTEGER, "
            "tokens_output INTEGER, tokens_reasoning INTEGER, "
            "tokens_cache_read INTEGER, tokens_cache_write INTEGER, "
            "time_created INTEGER, time_updated INTEGER)")
        conn.execute(
            "INSERT INTO session_v2 VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ses_wp9800", "proj-1", "WP-9800 fixture", "/repo/demo",
             "/repo/demo",
             json.dumps({"id": "deepseek-flash", "providerID": "deepseek"}),
             0.25, 1200, 300, 40, 500, 100,
             1767000000000, 1767000060000))
        conn.commit()
    finally:
        conn.close()


def _run_cost_ledger(tmp_path: Path, extra: list):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [sys.executable, str(DOGFOOD / "cost_ledger.py"), *extra],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=str(REPO), env=env, text=True, encoding="utf-8",
        errors="replace")
    try:
        out, err = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:  # pragma: no cover
        proc.kill()
        raise AssertionError("cost_ledger.py hung")
    return proc.returncode, out, err


def test_cost_ledger_readonly_query_on_synthetic_db(tmp_path):
    db = tmp_path / "opencode.db"
    _make_ledger_db(db)
    before_mtime = db.stat().st_mtime_ns
    before_sha = hashlib.sha256(db.read_bytes()).hexdigest()

    # --help works
    rc, out, err = _run_cost_ledger(tmp_path, ["--help"])
    assert rc == 0, err
    assert "--db" in out and "--json" in out and "--markdown" in out

    # JSON mode: one row, exact cost/tokens, strict JSON
    rc, out, err = _run_cost_ledger(tmp_path, ["--db", str(db), "--json"])
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["ok"] is True, payload
    assert payload["totals"]["sessions"] == 1
    assert len(payload["sessions"]) == 1
    row = payload["sessions"][0]
    assert row["session_id"] == "ses_wp9800"
    assert row["cost_usd"] == 0.25
    assert row["model"] == "deepseek-flash"
    assert row["provider"] == "deepseek"
    assert row["tokens_input"] == 1200 and row["tokens_output"] == 300
    assert row["tokens_cache_read"] == 500
    assert row["elapsed_s"] > 0

    # Markdown mode: table + TOTAL row, no 'pending' cost cells
    rc, out, err = _run_cost_ledger(tmp_path, ["--db", str(db)])
    assert rc == 0, err
    assert "| **TOTAL**" in out
    assert "ses_wp9800" in out
    assert "$0.2500" in out
    assert "pending" not in out.lower()

    # read-only proof: database bytes and mtime unchanged
    assert db.stat().st_mtime_ns == before_mtime
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before_sha

    # missing db fails cleanly (rc 2, ok=False, skipped=True)
    rc, out, err = _run_cost_ledger(
        tmp_path, ["--db", str(tmp_path / "nope.db"), "--json"])
    assert rc == 2
    payload = json.loads(out)
    assert payload["ok"] is False and payload["skipped"] is True


# =========================================================================
# 6. GPU phase guards / health handoff presence
# =========================================================================
def test_fast_runner_gpu_phase_guard_wiring():
    src = script_source("fast_runner")
    # empty-VRAM verification is required before gpu/sh handoff
    assert "assert_lemonade_empty()" in src
    assert "health_required = bool(is_gpu_stage and real_stage)" in src
    # ordering inside _run_helper: lock -> health -> stage call -> health again
    i_lock = src.index("lock_info = acquire_gpu_lock(lock, owner)")
    i_health = src.index("assert_lemonade_empty()", i_lock)
    i_call = src.index("mod, fn_name", i_lock)
    assert i_lock < i_health < i_call, (
        "GPU lock and empty-VRAM check must precede the gpu/sh stage call")
    assert src.count("assert_lemonade_empty()") >= 2, (
        "post-stage empty-VRAM re-verification is required")
    # lock released between the gpu and sh stages of --stage all
    assert "gpu_lock_held(_gpu_between_lock)" in src
    # offline guard + lock identity handoff to child lanes
    assert "LemonadeOfflineGuard" in src
    assert "PEDACITO_GPU_LOCK_OWNER" in src


def test_lane_and_sh_use_offline_guard_and_gp_checks():
    lane_src = script_source("lane_gpu_visual")
    sh_src = script_source("sh_interactive")

    # both GPU/sh drivers toggle and restore the Lemonade offline lock
    assert "lemonade_offline_preflight(enable=True)" in lane_src
    assert "lemonade_offline_restore(" in lane_src
    assert "lemonade_offline_preflight(enable=True)" in sh_src
    assert "lemonade_offline_restore(" in sh_src

    # GP1 error-control residency snapshots (before/after) + GP1 cancel + GP7
    lane_mod = load_script("lane_gpu_visual")
    gp1 = inspect.getsource(lane_mod._gp1_error_control)
    assert 'snap("gp1-error-control-before")' in gp1
    assert 'snap("gp1-error-control-after")' in gp1
    gp1c = inspect.getsource(lane_mod._gp1_cancel_check)
    assert "gp1-cancel" in gp1c or "cancel" in gp1c.lower()
    assert '"gp7-final-coding-check"' in lane_src
    assert "gp7_final_coding" in lane_src or "gp7" in lane_src.lower()

    # hard 2-load budget preserved
    assert lane_mod.MODEL_LOAD_BUDGET == 2

    # sh_interactive fails closed on a non-empty VRAM before local phases
    assert "ensure_empty_vram(" in sh_src
    assert "gpu_block" in sh_src


# =========================================================================
# 7. v0.9.8 harness repair regressions (R4 rAF guard, gp4 Stop+Undo,
#    fast_runner --prior-wheel forwarding)
# =========================================================================
class _FlakyRafCdp:
    """Fake CDPClient: the first rAF probe reports a throttled 1-tick page."""

    def __init__(self, steady_ticks=2):
        self.steady_ticks = steady_ticks
        self.calls = []
        self.raf_calls = 0

    def eval_js(self, expr):
        if "requestAnimationFrame" in expr:
            self.raf_calls += 1
            if self.raf_calls == 1:
                return {"raf_ticks": 1}
            return {"raf_ticks": self.steady_ticks}
        return {"readyState": "complete", "ready_state": "complete",
                "root": {"sel": "#app", "width": 1024, "height": 768},
                "body_children": 5}

    def call(self, method, params=None):
        self.calls.append(method)
        return {}


def test_wait_first_paint_focuses_page_and_retries_throttled_raf():
    cdp = load_script("desktop_cdp")

    # A single throttled instant must not fail the whole guard: bringToFront /
    # focus emulation is attempted and the two-tick rAF probe is retried
    # within a bounded budget (still requiring two REAL rAF ticks).
    fake = _FlakyRafCdp(steady_ticks=2)
    res = cdp.wait_first_paint(fake, timeout=6.0, poll_s=0.05)
    assert res["ok"] is True and res["raf_ticks"] == 2
    assert res["raf_attempts"] >= 2, res
    assert "Page.bringToFront" in fake.calls, (
        "wait_first_paint must attempt to foreground the page so rAF is "
        "not background-throttled")

    # rAF that never reaches two real ticks still fails (no bypass / fake).
    stuck = _FlakyRafCdp(steady_ticks=1)
    res2 = cdp.wait_first_paint(stuck, timeout=2.0, poll_s=0.05)
    assert res2["ok"] is False
    assert "requestAnimationFrame did not tick twice" in res2["reason"]
    assert stuck.raf_calls >= 2, "the rAF probe must have been retried"


def test_desktop_and_r4_launch_set_raf_friendly_chromium_flags():
    dsrc = script_source("desktop_cdp")
    assert "QTWEBENGINE_CHROMIUM_FLAGS" in dsrc
    for flag in ("--disable-backgrounding-occluded-windows",
                 "--disable-renderer-backgrounding",
                 "--disable-background-timer-throttling"):
        assert flag in dsrc, f"desktop launch missing {flag}"
    lane_src = script_source("lane_gpu_visual")
    # R4 launches --desktop directly in lane_gpu_visual too; the flags must be
    # supplied there (setdefault preserves pre-existing env verbatim).
    assert "QTWEBENGINE_CHROMIUM_FLAGS" in lane_src
    assert "--disable-backgrounding-occluded-windows" in lane_src


def _idle_clock_factory():
    """Fake monotonic/sleep pair that advances on sleep (hermetic, no waits)."""
    state = {"t": 0.0}
    fake_time = SimpleNamespace(
        monotonic=lambda: state["t"],
        sleep=lambda s: state.__setitem__("t", state["t"] + max(float(s), 0.01)))
    return state, fake_time


def test_tui_wait_idle_prefers_frame_and_never_trusts_blank():
    lane = load_script("lane_gpu_visual")
    reads = {"n": 0}

    class _FakeTui:
        def screen(self, tail=60, timeout=20.0):
            reads["n"] += 1
            if reads["n"] <= 3:
                frame = "[RUNNING] pdc tui (local4b) > "
                # stale lowercase transcript lines linger forever
                text = ("running new on Qwen3.5-4B ...\n" + frame)
            else:
                frame = "pdc tui (local4b) > composer idle"
                text = "running new on Qwen3.5-4B ...\n" + frame
            return {"returncode": 0, "stdout": json.dumps(
                {"ok": True, "frame": frame, "text": text})}

    class _BlankTui:
        def screen(self, tail=60, timeout=20.0):
            return {"returncode": 0, "stdout": json.dumps(
                {"ok": True, "frame": "", "text": ""})}

    state, fake_time = _idle_clock_factory()
    real_time = lane.time
    try:
        lane.time = fake_time
        # idle detection prefers the rendered VT frame: stale RUNNING text in
        # the accumulated history must not block it forever
        tui = _FakeTui()
        assert lane._tui_wait_idle(tui, timeout=5.0, poll_s=0.1) is True
        assert reads["n"] >= 4

        # blank / failed reads are NEVER trusted as idle
        assert lane._tui_wait_idle(_BlankTui(), timeout=1.0,
                                   poll_s=0.05) is False
    finally:
        lane.time = real_time


def test_gp4_stop_undo_waits_for_idle_prompt_before_undo():
    lane_src = script_source("lane_gpu_visual")
    i_ctrlc = lane_src.index('tui.key("ctrl-c")')
    i_idle = lane_src.index("_tui_wait_idle(tui", i_ctrlc)
    i_undo = lane_src.index('tui.send("/undo"', i_idle)
    assert i_ctrlc < i_idle < i_undo, (
        "gp4-inline must wait for the TUI to be genuinely idle (no RUNNING) "
        "between ctrl-c and the first /undo")
    lane_mod = load_script("lane_gpu_visual")
    assert callable(lane_mod._tui_wait_idle)
    idle_helper = inspect.getsource(lane_mod._tui_wait_idle)
    assert "[RUNNING]" in idle_helper and "esc/ctrl+c: cancel" in idle_helper
    assert "monotonic" in idle_helper


def test_fast_runner_accepts_and_forwards_prior_wheel(monkeypatch):
    fr = load_script("fast_runner")
    captured = {}

    def fake_execute(args):
        captured["prior_wheel"] = getattr(args, "prior_wheel", "MISSING")
        return 0, {"ok": True}

    monkeypatch.setattr(fr, "execute_stages", fake_execute)
    rc = fr.main(["--wheel", "/tmp/candidate.whl", "--stage", "sh",
                  "--scratch-root", "/tmp/scratch",
                  "--prior-wheel", "/tmp/prior.whl"])
    assert rc == 0
    assert captured["prior_wheel"] == "/tmp/prior.whl"

    # default (no --prior-wheel): empty string, never a crash
    rc2 = fr.main(["--wheel", "/tmp/candidate.whl", "--stage", "gpu",
                   "--scratch-root", "/tmp/scratch"])
    assert rc2 == 0
    assert captured["prior_wheel"] == ""


def test_call_stage_fn_signature_filters_prior_wheel():
    fr = load_script("fast_runner")

    def stage_without_prior(wheel, scratch_root, *, pdc, python):
        return {"prior": None}

    def stage_with_prior(wheel, scratch_root, *, pdc, python, prior_wheel=""):
        return {"prior": prior_wheel}

    kwargs = {"wheel": "w", "scratch_root": "s", "pdc": "p", "python": "p",
              "prior_wheel": "/tmp/prior.whl"}
    # stages without a prior_wheel parameter ignore it (signature filtering)
    assert fr._call_stage_fn(
        SimpleNamespace(run=stage_without_prior), "run", (), kwargs
    ) == {"prior": None}
    # sh_interactive.run accepts and receives it
    assert fr._call_stage_fn(
        SimpleNamespace(run=stage_with_prior), "run", (), kwargs
    ) == {"prior": "/tmp/prior.whl"}
