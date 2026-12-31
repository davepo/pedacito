"""WP-91002 Part B, Slice 8C: LoRA adapter discovery & pass-through, calibration
fingerprint invalidation, redacted trajectory export, the three Plan 08
self-hosting harness fixes, 7-locale parity and the GUI secret-confirmation
wiring.

Fully offline and deterministic: the only sockets are loopback
``http.server`` instances on ephemeral 127.0.0.1 ports (never a real host,
never a paid model call). External-URL probes are proven absent by patching
the discovery HTTP helper, and the client secret-gate tests force the guard
on a loopback config so nothing ever leaves the machine.
"""
from __future__ import annotations

import dataclasses
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler

from pedacito.local_server import LocalHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# `gui` below is test_gui's server fixture: pytest hands it to each test as a
# parameter, which ruff otherwise reads as a redefinition.
# ruff: noqa: F811
from pedacito import (billing, delegation_plan,  # noqa: E402
                      discovery, export as export_mod, lora, modelcard,
                      profiles, security, session_ctx, subagent, trajectories)
from pedacito.config import Config  # noqa: E402
from pedacito.llm import client as client_mod  # noqa: E402
from pedacito.llm.client import LLMClient  # noqa: E402
from pedacito.llm.errors import CancelledError  # noqa: E402
from pedacito.llm.tokens import estimate_tokens  # noqa: E402
from test_gui import gui  # noqa: F401  (the shared GUI server fixture)

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
LOCALES = ROOT / "pedacito" / "locales"
UI_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")

LOCAL = "http://127.0.0.1:11434/v1"
HOSTED = "https://api.deepseek.com/v1"

# Synthetic fixtures only -- never a real credential.
SECRET = "sk-TESTSECRET0123456789abcd"
PRIVATE_PATH = "/home/alice/private/notes.txt"


def _cfg(model="m1", url=LOCAL, **kw):
    cfg = Config()
    cfg.base_url = url
    cfg.model = model
    cfg.sources = {}
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


# --------------------------------------------------------------------------- #
# Loopback stub server (discovery + request-builder integration)
# --------------------------------------------------------------------------- #

class _StubServer:
    """Loopback-only http.server with canned JSON routes.

    Records every HTTP method it sees so tests can prove discovery is
    GET-only and never triggers a load/download.
    """

    def __init__(self, routes: dict):
        self.routes = routes
        self.methods: list[str] = []
        self.paths: list[str] = []
        self.bodies: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _record(self):
                outer.methods.append(self.command)
                outer.paths.append(self.path.split("?")[0])

            def do_GET(self):
                self._record()
                data = outer.routes.get(self.path.split("?")[0])
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(data).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _reject(self):
                # Any non-GET verb is recorded (so tests can prove discovery
                # never POSTs) and refused: discovery must be GET-only.
                self._record()
                self.send_response(405)
                self.end_headers()

            do_POST = _reject
            do_PUT = _reject
            do_DELETE = _reject
            do_PATCH = _reject

        self._srv = LocalHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self._srv.serve_forever, kwargs={"poll_interval": 0.02},
            daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._srv.server_address[1]}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self._srv.shutdown()
        self._srv.server_close()
        self.thread.join(5)


# llama.cpp advertises loaded adapters on /lora-adapters and nested metadata
# under /props; vLLM lists LoRAs in /v1/models with a parent; Lemonade uses
# /api/v1/models with a root.
_ALL_ADAPTER_ROUTES = {
    "/lora-adapters": [
        {"id": "0", "name": "qwen-lora", "path": "/models/qwen-lora.gguf"},
    ],
    "/props": {
        "model_path": "/models/base.gguf",
        "lora_adapters": [{"id": "adv-1", "name": "advertised-lora"}],
    },
    "/v1/models": {
        "object": "list",
        "data": [
            {"id": "base-model", "object": "model"},
            {"id": "vllm-lora-a", "object": "model", "parent": "base-model"},
        ],
    },
    "/api/v1/models": {
        "object": "list",
        "data": [
            {"id": "lemon-lora-b", "object": "model", "root": "base-model"},
        ],
    },
}


# =========================================================================== #
# a. LoRA auto-discovery
# =========================================================================== #

def test_discovery_finds_server_advertised_adapters(tmp_path):
    with _StubServer(_ALL_ADAPTER_ROUTES) as srv:
        cfg = _cfg(url=srv.base_url + "/v1")
        recs = discovery.discover_lora_adapters(cfg, timeout=0.5)
    by_id = {r["id"]: r for r in recs}
    # llama.cpp /lora-adapters: numeric id collapses to the path identity.
    assert "/models/qwen-lora.gguf" in by_id
    assert by_id["/models/qwen-lora.gguf"]["source"] == "server"
    assert by_id["/models/qwen-lora.gguf"]["advertised"] is True
    assert by_id["/models/qwen-lora.gguf"]["compatible"] is True
    assert by_id["/models/qwen-lora.gguf"]["name"] == "qwen-lora"
    # llama.cpp /props nested lora_adapters metadata.
    assert "adv-1" in by_id
    assert by_id["adv-1"]["source"] == "server"
    # vLLM parent metadata.
    assert "vllm-lora-a" in by_id
    # Lemonade root metadata.
    assert "lemon-lora-b" in by_id
    # The base model itself is NOT an adapter.
    assert "base-model" not in by_id
    # Discovery is strictly GET: no load/download/POST ever happens.
    assert srv.methods and set(srv.methods) == {"GET"}


def test_discovery_file_adapters_in_configured_dirs(tmp_path):
    adapters = tmp_path / "adapters"
    adapters.mkdir()
    (adapters / "my-adapter.gguf").write_bytes(b"x" * 128)
    (adapters / "nested").mkdir()
    (adapters / "nested" / "deep.gguf").write_bytes(b"y" * 64)
    (adapters / "notes.txt").write_text("not an adapter", encoding="utf-8")
    cfg = _cfg(url="")
    cfg.lora_adapter_dirs = (str(adapters), str(tmp_path / "missing-dir"))
    recs = discovery.discover_lora_adapters(cfg, timeout=0.3)
    assert len(recs) == 2                       # only .gguf files
    assert all(r["source"] == "file" for r in recs)
    assert all(r["advertised"] is False for r in recs)
    assert all(r["compatible"] is True for r in recs)
    by_name = {r["name"]: r for r in recs}
    assert "my-adapter" in by_name and "deep" in by_name
    st = (adapters / "my-adapter.gguf").stat()
    rec = by_name["my-adapter"]
    assert rec["mtime_ns"] == int(st.st_mtime_ns)
    assert rec["size_bytes"] == st.st_size
    assert rec["path"].endswith("my-adapter.gguf")
    # Deterministic ordering (path-sorted).
    assert [r["path"] for r in recs] == sorted(
        (r["path"] for r in recs), key=str.casefold)


def test_discovery_missing_dirs_and_unreachable_server_never_raise(tmp_path):
    # Unreachable loopback port + missing directories: empty list, no raise.
    recs = discovery.discover_lora_adapters(
        None, base_url="http://127.0.0.1:1/v1",
        dirs=[str(tmp_path / "no-such-adapter-dir")], timeout=0.2)
    assert recs == []
    # Garbage inputs degrade to [] as well.
    assert discovery.discover_lora_adapters(None) == []
    assert discovery.discover_lora_adapters(object()) == []
    assert discovery.discover_lora_adapters(
        None, base_url="not-a-url",
        dirs=[(tmp_path / "also-missing").as_posix()], timeout=0.1) == []


def test_discovery_never_probes_external_urls(monkeypatch):
    calls: list[str] = []

    def _boom(url, timeout, headers=None, deadline=None):
        calls.append(url)
        raise AssertionError(f"external probe attempted: {url}")

    monkeypatch.setattr(discovery, "_get", _boom)
    # A hosted/public endpoint is never probed, even with a local-sounding
    # provider label; only configured local files would be returned (none).
    recs = discovery.discover_lora_adapters(
        None, base_url=HOSTED, provider="llamacpp",
        include_files=False, timeout=0.2)
    assert recs == []
    assert calls == []
    # A loopback endpoint IS probed (through the patched helper, recorded).
    recs2 = discovery.discover_lora_adapters(
        None, base_url="http://127.0.0.1:1/v1",
        include_files=False, timeout=0.2)
    assert recs2 == []
    assert calls and all("127.0.0.1" in c for c in calls)


def test_discovery_for_profile_and_url_helpers():
    cfg = _cfg(url="http://127.0.0.1:1/v1")
    cfg.profiles = {"p1": {"model": "m1", "base_url": "http://127.0.0.1:1/v1",
                           "lora_adapter_dirs": ()}}
    cfg.lora_adapter_dirs = ()
    recs = discovery.discover_lora_adapters_for_profile(cfg, "p1", timeout=0.2)
    assert recs == []
    recs2 = discovery.discover_lora_adapters_for_url(
        "http://127.0.0.1:1/v1", timeout=0.2)
    assert recs2 == []


# =========================================================================== #
# b. Loopback local-server pass-through
# =========================================================================== #

def _simple_cfg(base_url, *, provider="", server_kind="", lora="my-adapter",
                tier="", active_tier="", hosted=False, responses=False):
    return SimpleNamespace(
        base_url=base_url, provider=provider, server_kind=server_kind,
        lora_adapter=lora, tier=tier, active_tier=active_tier,
        _hosted_server=hosted, openai_responses=responses)


def test_lora_payload_included_for_local_compatible_runtimes():
    loop = "http://127.0.0.1:8080/v1"
    for kwargs in ({"provider": "llamacpp"}, {"provider": "lemonade"},
                   {"server_kind": "vllm"}, {"provider": ""},
                   {"provider": "openai-compatible"}):
        payload = lora.apply_lora_adapter_payload(
            _simple_cfg(loop, **kwargs), {"model": "m"})
        assert payload.get("lora_adapter") == "my-adapter", kwargs
    # LAN endpoint is local too.
    payload = lora.apply_lora_adapter_payload(
        _simple_cfg("http://192.168.1.50:8080/v1", provider="llamacpp"),
        {"model": "m"})
    assert payload.get("lora_adapter") == "my-adapter"


def test_lora_payload_omitted_for_hosted_external_and_incompatible():
    # Hosted/public URL.
    assert "lora_adapter" not in lora.apply_lora_adapter_payload(
        _simple_cfg(HOSTED, provider="deepseek"), {"model": "m"})
    # Explicit hosted tier even on a loopback URL.
    assert "lora_adapter" not in lora.apply_lora_adapter_payload(
        _simple_cfg("http://127.0.0.1:8080/v1", tier="hosted"), {"model": "m"})
    assert "lora_adapter" not in lora.apply_lora_adapter_payload(
        _simple_cfg("http://127.0.0.1:8080/v1",
                    active_tier="hosted"), {"model": "m"})
    # _hosted_server flag.
    assert "lora_adapter" not in lora.apply_lora_adapter_payload(
        _simple_cfg("http://127.0.0.1:8080/v1", hosted=True), {"model": "m"})
    # Incompatible local runtimes.
    for runtime in ("ollama", "lmstudio", "sglang", "koboldcpp", "mlx"):
        assert "lora_adapter" not in lora.apply_lora_adapter_payload(
            _simple_cfg("http://127.0.0.1:8080/v1", provider=runtime),
            {"model": "m"}), runtime
    # Empty adapter never attaches.
    assert "lora_adapter" not in lora.apply_lora_adapter_payload(
        _simple_cfg("http://127.0.0.1:8080/v1", lora="  "), {"model": "m"})
    # No endpoint at all.
    assert "lora_adapter" not in lora.apply_lora_adapter_payload(
        _simple_cfg(""), {"model": "m"})


def test_lora_payload_omitted_for_native_transports():
    loop = "http://127.0.0.1:8080/v1"
    for provider in ("anthropic", "gemini", "google", "openai-responses",
                     "responses"):
        assert "lora_adapter" not in lora.apply_lora_adapter_payload(
            _simple_cfg(loop, provider=provider), {"model": "m"}), provider
    # The Responses transport flag short-circuits even a local config.
    assert "lora_adapter" not in lora.apply_lora_adapter_payload(
        _simple_cfg(loop, responses=True), {"model": "m"})


def test_request_builder_sends_lora_to_local_server_wire():
    """End-to-end: a local compatible client actually puts `lora_adapter` on
    the wire (loopback stub server only -- nothing leaves the machine)."""
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                received.append(json.loads(self.rfile.read(n).decode("utf-8")))
            except ValueError:
                received.append({})
            resp = {
                "id": "chatcmpl-wp91002b", "object": "chat.completion",
                "created": 0, "model": "test-model",
                "choices": [{"index": 0,
                             "message": {"role": "assistant", "content": "ok"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1,
                          "total_tokens": 6},
            }
            body = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = LocalHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        cfg = _cfg(url=f"http://127.0.0.1:{srv.server_address[1]}/v1",
                   model="test-model", lora_adapter="wire-adapter",
                   provider="llamacpp")
        cfg.log_sessions = False
        cfg.log_events = False
        cfg.circuit_breaker = False
        cfg.max_output_tokens = 100
        reply = LLMClient(cfg).chat(
            [{"role": "user", "content": "hello"}], 50)
        assert reply == "ok"
        assert received, "the stub server never saw a request"
        assert received[0].get("lora_adapter") == "wire-adapter"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


# =========================================================================== #
# c. Calibration fingerprint invalidation on adapter attach/remove/swap
# =========================================================================== #

@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolated model-card storage (never the real user's cards)."""
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def _card(model="m1", url=LOCAL, fingerprint=None, ts=None, version=None):
    card = {"version": modelcard.CARD_VERSION if version is None else version,
            "key": f"{url.rstrip('/')}|{model}",
            "ts": time.time() if ts is None else ts,
            "model": model, "url": url,
            "measured": {"overall": 0.88},
            "choices": {"prompt_pack": "coder", "temperature": 0.1},
            "notes": [], "repeats": 3, "seconds": 1.0}
    if fingerprint is not None:
        card["fingerprint"] = fingerprint
    return card


def test_fingerprint_identity_covers_server_ids_and_local_files(tmp_path):
    # Empty adapter -> no fingerprint field at all.
    assert "lora_adapter" not in modelcard.card_fingerprint(
        {"size_bytes": 10}, _cfg())
    # Server-advertised id is kept verbatim under a `server:` identity.
    fp = modelcard.card_fingerprint(
        None, _cfg(lora_adapter="qwen-lora"))
    assert fp["lora_adapter"] == "server:qwen-lora"
    # A local file contributes mtime, size and content digest.
    gguf = tmp_path / "adapter.gguf"
    gguf.write_bytes(b"AAAA")
    cfg_file = _cfg(lora_adapter=str(gguf))
    fp1 = modelcard.card_fingerprint(None, cfg_file)["lora_adapter"]
    assert fp1.startswith(f"file:{gguf}|mtime_ns=")
    assert "|size=4|sha256=" in fp1
    # Editing the file (content + explicit mtime bump) changes identity.
    gguf.write_bytes(b"BBBBBB")
    st = gguf.stat()
    import os
    os.utime(gguf, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    fp2 = modelcard.card_fingerprint(None, cfg_file)["lora_adapter"]
    assert fp1 != fp2
    # The canonical identity form round-trips unchanged.
    from pedacito.lora import lora_adapter_fingerprint_value
    assert lora_adapter_fingerprint_value(fp2) == fp2
    assert lora_adapter_fingerprint_value("") == ""


def test_fingerprint_drift_attach_remove_and_swap():
    plain_fp = {"size_bytes": 100, "context_length": 4096}
    card_plain = _card(fingerprint=dict(plain_fp))
    card_with = _card(fingerprint=dict(plain_fp,
                                        lora_adapter="server:adapter-x"))
    cfg_none = _cfg()
    cfg_x = _cfg(lora_adapter="adapter-x")
    cfg_y = _cfg(lora_adapter="adapter-y")
    # Backward compatibility: no adapter anywhere -> no drift.
    assert modelcard.fingerprint_drift(card_plain, cfg=cfg_none) == []
    # Attaching drifts, removing drifts, swapping drifts.
    assert "lora_adapter" in modelcard.fingerprint_drift(card_plain, cfg=cfg_x)
    assert "lora_adapter" in modelcard.fingerprint_drift(card_with, cfg=cfg_none)
    assert "lora_adapter" in modelcard.fingerprint_drift(card_with, cfg=cfg_y)
    # Same adapter on both sides: no drift.
    assert "lora_adapter" not in modelcard.fingerprint_drift(card_with,
                                                             cfg=cfg_x)
    # verify_card_identity surfaces the drift and demands a re-probe.
    res = modelcard.verify_card_identity(card_with, cfg=cfg_y)
    assert res["verified"] is False
    assert res["status"] == "drifted"
    assert res["requires_reprobe"] is True
    assert "lora_adapter" in res["drift"]
    res_ok = modelcard.verify_card_identity(card_with, cfg=cfg_x)
    assert res_ok["verified"] is True


def test_local_gguf_swap_invalidates_saved_card(tmp_path):
    gguf = tmp_path / "swap.gguf"
    gguf.write_bytes(b"AAAA")
    cfg = _cfg(lora_adapter=str(gguf))
    fp = modelcard.card_fingerprint(None, cfg)
    assert fp["lora_adapter"].startswith(f"file:{gguf}|")
    card = _card(fingerprint={"size_bytes": 100,
                              "lora_adapter": fp["lora_adapter"]})
    assert modelcard.fingerprint_drift(card, cfg=cfg) == []
    # Swap the file content at the same path: stale calibration.
    gguf.write_bytes(b"BBBBBBBB")
    assert "lora_adapter" in modelcard.fingerprint_drift(card, cfg=cfg)
    # Swap to a different advertised server id.
    card2 = _card(fingerprint={"size_bytes": 100,
                               "lora_adapter": "server:adapter-a"})
    assert "lora_adapter" in modelcard.fingerprint_drift(
        card2, cfg=_cfg(lora_adapter="adapter-b"))


def test_modelcard_load_flags_recalibrate_on_adapter_change(home):
    fp = {"size_bytes": 100, "context_length": 4096}
    modelcard.save_card(_card(fingerprint=dict(fp)))
    # No adapter configured: the legacy-style card stays valid.
    loaded = modelcard.load(_cfg())
    assert loaded is not None
    assert loaded.get("_needs_recalibrate") is False
    assert "lora_adapter" not in (loaded.get("_fingerprint_drift") or [])
    # Adapter attached: the card is shown but flagged for recalibration.
    loaded2 = modelcard.load(_cfg(lora_adapter="adapter-x"))
    assert loaded2 is not None
    assert loaded2["_needs_recalibrate"] is True
    assert loaded2["_requires_reprobe"] is True
    assert "lora_adapter" in (loaded2.get("_fingerprint_drift") or [])
    # Adapter removed again: still drifted against the same plain card only
    # when the card itself stored one; a plain card stays valid.
    loaded3 = modelcard.load(_cfg())
    assert loaded3.get("_needs_recalibrate") is False


def test_compat_invalidation_reflects_adapter_change():
    from pedacito import inference_opt
    info = {"size_bytes": 8_000_000_000, "context_length": 8192,
            "digest": "abc123", "quantization": "Q4_K_M",
            "runtime": "llamacpp", "tokenizer": "qwen2",
            "template": "chatml"}
    cfg_none = _cfg()
    cfg_ad = _cfg(lora_adapter="adapter-x")
    card = _card(fingerprint=modelcard.card_fingerprint(info, cfg_none))
    card["compat"] = inference_opt.compatibility_diagnostics(
        cfg_none, info=info, card={}, thinking={})
    same = modelcard.compat_invalidation(card, cfg_none)
    swap = modelcard.compat_invalidation(card, cfg_ad)
    assert "lora_adapter" not in (same.get("changed") or [])
    assert swap["stale"] is True
    assert "lora_adapter" in (swap.get("changed") or [])
    # Removing an adapter flips the digest back.
    card_ad = _card(fingerprint=modelcard.card_fingerprint(info, cfg_ad))
    card_ad["compat"] = inference_opt.compatibility_diagnostics(
        cfg_ad, info=info, card={}, thinking={})
    removal = modelcard.compat_invalidation(card_ad, cfg_none)
    assert removal["stale"] is True
    assert "lora_adapter" in (removal.get("changed") or [])
    # load() merges compat invalidation into the recalibrate flags.
    from pedacito import modelcard as mc
    mc.save_card(card_ad)
    loaded = mc.load(cfg_none)
    assert loaded is not None
    assert loaded["_needs_recalibrate"] is True


def test_calibration_map_and_profile_rows_carry_adapter(home):
    modelcard.save_card(_card(fingerprint={"size_bytes": 100}))
    cfg = _cfg(active_profile="p1")
    cfg.profiles = {
        "p1": {"model": "m1", "base_url": LOCAL, "lora_adapter": "ad-a"},
        "p2": {"model": "m1", "base_url": LOCAL},
    }
    # Profile rows expose the effective adapter (profile body wins, else cfg).
    rows = {r["name"]: r for r in profiles.list_profiles(cfg)}
    assert rows["p1"]["lora_adapter"] == "ad-a"
    assert rows["p2"]["lora_adapter"] == ""
    cfg.lora_adapter = "cfg-adapter"
    rows2 = {r["name"]: r for r in profiles.list_profiles(cfg)}
    assert rows2["p1"]["lora_adapter"] == "ad-a"
    assert rows2["p2"]["lora_adapter"] == "cfg-adapter"
    # The calibration badge cache is keyed with the adapter signature: a swap
    # must never serve the previous (stale) map.
    first = modelcard.calibration_map(cfg)
    assert "p1" in first and "p2" in first
    cfg.profiles["p1"]["lora_adapter"] = "ad-b"
    second = modelcard.calibration_map(cfg)
    assert second is not first
    # The swapped profile's card (saved without an adapter fingerprint) now
    # drifts against the profile's configured adapter.
    assert second["p1"].get("calibrated_stale") is True


# =========================================================================== #
# d. Redacted trajectory export
# =========================================================================== #

def _capture(*, secret=False, private_path=False, messages=None) -> dict:
    user = "Use the API for this task."
    if secret:
        user += f" The key is {SECRET}."
    if private_path:
        user += f" Read {PRIVATE_PATH} first."
    return {
        "metadata": {
            "task_hash": "a" * 64, "model_id": "test-model",
            "provider": "local", "verify_passed": None,
            "harness_version": "0.9.10-test", "started_at":
                "2026-01-01T00:00:00+00:00", "elapsed_s": 1.5,
            "tokens": {"calls": 1, "prompt_tokens": 10,
                       "completion_tokens": 5, "total_tokens": 15,
                       "reasoning_tokens": 0},
            "edit_format": "quote",
        },
        "messages": messages if messages is not None else [
            {"role": "user", "content": user},
            {"role": "assistant", "content": "Done."},
        ],
    }


def _write_trajectories(root: Path) -> dict:
    tdir = root / ".pedacito" / "trajectories"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "20260101T000000Z_aaaa1111.json").write_text(
        json.dumps(_capture(secret=True, private_path=True)),
        encoding="utf-8")
    (tdir / "20260102T000000Z_bbbb2222.json").write_text(
        json.dumps(_capture()), encoding="utf-8")
    (tdir / "broken.json").write_text("{not json at all", encoding="utf-8")
    (tdir / "nomessages.json").write_text(
        json.dumps({"metadata": {}, "messages": []}), encoding="utf-8")
    return {"good": 2, "skipped": 2}


def test_export_jsonl_redacts_secrets_and_private_paths(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _write_trajectories(root)
    res = trajectories.export_jsonl(root)
    assert res["ok"] is True
    assert res["schema"] == trajectories.EXPORT_SCHEMA == "pedacito.trajectory/1"
    assert res["count"] == 2
    assert res["skipped"] == 2                  # broken JSON + empty messages
    assert res["path"].endswith("trajectories_export.jsonl")
    out = Path(res["path"])
    assert out.is_file()
    text = out.read_text(encoding="utf-8")
    # Every line is one valid JSON record with the export schema.
    lines = [ln for ln in text.splitlines() if ln.strip()]
    assert len(lines) == 2
    for ln in lines:
        rec = json.loads(ln)
        assert rec["schema"] == "pedacito.trajectory/1"
        assert isinstance(rec["messages"], list) and rec["messages"]
        assert isinstance(rec["metadata"], dict)
    # Union redaction: the synthetic secret and the private host path are
    # absent from the exported file; the redaction marker is present.
    assert SECRET not in text
    assert "TESTSECRET" not in text
    assert PRIVATE_PATH not in text
    assert "/home/alice" not in text
    assert "[REDACTED]" in text
    assert res["redacted"] >= 1


def test_export_jsonl_stdout_mode_writes_no_file(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _write_trajectories(root)
    res = trajectories.export_jsonl(root, out_path="-", include_content=True)
    assert res["path"] == ""
    assert res["count"] == 2
    content = res["content"]
    assert content.endswith("\n")
    for ln in content.splitlines():
        if ln.strip():
            assert json.loads(ln)["schema"] == "pedacito.trajectory/1"
    assert SECRET not in content
    assert PRIVATE_PATH not in content
    # Nothing was written to the default location either.
    assert not (root / ".pedacito" / "trajectories_export.jsonl").exists()


def test_export_jsonl_rejects_unknown_format_and_missing_root(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    with pytest.raises(trajectories.TrajectoryExportError):
        trajectories.export_jsonl(root, fmt="csv")
    with pytest.raises(trajectories.TrajectoryExportError):
        trajectories.export_jsonl(tmp_path / "no-such-project")


def test_cli_trajectories_export(tmp_path, capsys):
    from pedacito import cli
    root = tmp_path / "proj"
    root.mkdir()
    _write_trajectories(root)
    # `--out` is project-relative (absolute targets outside the root are
    # refused by the safe-path gate, like the GUI route).
    out = root / "export.jsonl"
    code = cli.main(["trajectories", "export", "--root", str(root),
                     "--out", "export.jsonl"])
    assert code == 0
    err = capsys.readouterr().err
    assert "exported 2 trajectory record(s)" in err
    # One capture carried the secret + private path (redacted in one scrub
    # pass); the clean capture adds nothing; both malformed captures skip.
    assert "1 redacted, 2 skipped" in err
    text = out.read_text(encoding="utf-8")
    assert SECRET not in text and PRIVATE_PATH not in text
    assert json.loads(text.splitlines()[0])["schema"] == "pedacito.trajectory/1"

    # --json prints the summary without the content.
    code = cli.main(["trajectories", "export", "--root", str(root),
                     "--out", "export.jsonl", "--json"])
    assert code == 0
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert summary["ok"] is True
    assert summary["count"] == 2
    assert summary["schema"] == "pedacito.trajectory/1"
    assert "content" not in summary

    # --out - streams the redacted JSONL to stdout.
    code = cli.main(["trajectories", "export", "--root", str(root),
                     "--out", "-"])
    assert code == 0
    captured = capsys.readouterr()
    assert captured.out.strip()
    assert SECRET not in captured.out
    assert PRIVATE_PATH not in captured.out
    for ln in captured.out.splitlines():
        if ln.strip():
            assert json.loads(ln)["schema"] == "pedacito.trajectory/1"

    # Unknown action is refused by the parser (exit 2); a missing root
    # returns 2 with an honest stderr message.
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["trajectories", "import", "--root", str(root)])
    assert excinfo.value.code == 2
    assert cli.main(["trajectories", "export", "--root",
                     (tmp_path / "nope").as_posix()]) == 2


def test_export_has_zero_training_dependencies():
    """Core export stays stdlib-only: no training framework may be imported
    or required by the export path."""
    forbidden = ("torch", "transformers", "datasets", "accelerate", "peft",
                 "trl", "unsloth", "llamafactory", "mlx")
    for module in (trajectories, export_mod):
        source = Path(module.__file__).read_text(encoding="utf-8")
        for name in forbidden:
            assert not re.search(
                rf"^\s*(?:import|from)\s+{name}\b", source, re.M), \
                f"{module.__name__} imports training dependency {name!r}"
    # The export ran above without any of these in-process; assert the
    # export module graph itself stays clean for a fresh interpreter import.
    code = (
        "import sys; sys.path.insert(0, %r);"
        "import pedacito.trajectories, pedacito.export;"
        "bad = [m for m in (%s) if m in sys.modules];"
        "print('CLEAN' if not bad else bad)" % (
            str(ROOT), repr(tuple(forbidden))))
    proc = subprocess.run([sys.executable, "-c", code],
                          capture_output=True, text=True, encoding="utf-8",
                          timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().endswith("CLEAN")


# =========================================================================== #
# e. Regression: Plan 08 self-hosting harness fixes
# =========================================================================== #

# ---- e1. Outbound secret gate (SecretConfirmationRequired) -----------------

def _finding():
    return security.SecretFinding(
        file="tests/test_export.py", line=3, kind="api_key",
        masked_preview="sk-T...abcd", fingerprint="fp-wp91002b-1",
        raw_match=SECRET, secret=SECRET)


def test_secret_decision_mapping_fail_closed():
    m = security.map_secret_confirmation_decision
    assert m("redact") == security.SECRET_DECISION_REDACT
    assert m("redact_and_send") == security.SECRET_DECISION_REDACT
    assert m("acknowledge") == security.SECRET_DECISION_ACKNOWLEDGE
    assert m("ack") == security.SECRET_DECISION_ACKNOWLEDGE
    assert m("auto_redact") == security.SECRET_DECISION_AUTO_REDACT
    assert m("auto-redact") == security.SECRET_DECISION_AUTO_REDACT
    assert m("session_auto_redact") == security.SECRET_DECISION_AUTO_REDACT
    assert m("cancel") == security.SECRET_DECISION_CANCEL
    assert m("deny") == security.SECRET_DECISION_CANCEL
    # A broker message like "acknowledge: approved" keeps its leading verb.
    assert m("", message="acknowledge: approved") == \
        security.SECRET_DECISION_ACKNOWLEDGE
    # Unknown approvals NEVER become a raw send: they redact.
    assert m("", allowed=True) == security.SECRET_DECISION_REDACT
    assert m("please-send-it", allowed=True) == \
        security.SECRET_DECISION_REDACT
    # Unknown denials and empty answers fail closed to cancel.
    assert m("", allowed=False) == security.SECRET_DECISION_CANCEL
    assert m("") == security.SECRET_DECISION_CANCEL
    assert m("gibberish") == security.SECRET_DECISION_CANCEL
    # GUI broker legacy decisions map onto the canonical secret actions.
    assert m("allow_once") == security.SECRET_DECISION_ACKNOWLEDGE
    assert m("allow_session") == security.SECRET_DECISION_AUTO_REDACT
    assert m("allow_always") == security.SECRET_DECISION_AUTO_REDACT
    assert m("deny") == security.SECRET_DECISION_CANCEL


def test_secret_confirmation_resolution_actions():
    cfg = _cfg()
    # Cancel does not set any redaction/ack state (fail closed).
    assert security.resolve_outbound_secret_confirmation(
        [_finding()], "api.example.com", cfg,
        decision="cancel") == security.SECRET_DECISION_CANCEL
    assert not getattr(cfg, "_outbound_redact_secrets", False)
    assert not getattr(cfg, "_outbound_acknowledge_fingerprints", ())
    # Redact flips the per-run redaction flag only.
    cfg2 = _cfg()
    assert security.resolve_outbound_secret_confirmation(
        [_finding()], "h", cfg2, decision="redact") == \
        security.SECRET_DECISION_REDACT
    assert getattr(cfg2, "_outbound_redact_secrets", False) is True
    # Auto-redact is session/run-scoped and never persists globally.
    cfg3 = _cfg()
    assert security.resolve_outbound_secret_confirmation(
        [_finding()], "h", cfg3, decision="auto_redact") == \
        security.SECRET_DECISION_AUTO_REDACT
    assert security.outbound_auto_redact_active(cfg3) is True
    assert security.outbound_auto_redact_active(_cfg()) is False
    # Acknowledge records the transient per-config fingerprint set.
    cfg4 = _cfg()
    assert security.resolve_outbound_secret_confirmation(
        [_finding()], "h", cfg4, decision="acknowledge") == \
        security.SECRET_DECISION_ACKNOWLEDGE
    assert "fp-wp91002b-1" in getattr(
        cfg4, "_outbound_acknowledge_fingerprints", ())


def test_auto_redact_is_session_scoped_and_never_persisted(tmp_path):
    cfg = _cfg()
    sess = session_ctx.SessionContext(root=tmp_path, cfg=cfg,
                                      mode="interactive")
    with session_ctx.use_session(sess):
        action = security.resolve_outbound_secret_confirmation(
            [_finding()], "h", cfg, decision="auto_redact")
        assert action == security.SECRET_DECISION_AUTO_REDACT
        # The flag lives on the active session and this run's config only.
        assert sess.outbound_secret_auto_redact is True
        assert cfg._outbound_auto_redact_session is True
        assert security.outbound_auto_redact_active(None) is True
    # A later session/run starts safe again: nothing global was persisted.
    cfg_fresh = _cfg()
    sess_fresh = session_ctx.SessionContext(root=tmp_path, cfg=cfg_fresh,
                                            mode="interactive")
    assert security.outbound_auto_redact_active(cfg_fresh) is False
    with session_ctx.use_session(sess_fresh):
        assert security.outbound_auto_redact_active(None) is False
        assert not getattr(sess_fresh, "outbound_secret_auto_redact", False)
    # No config file was written: the knob is memory-only.
    assert not list(tmp_path.glob("*.toml"))


def test_secret_confirmation_broker_payload_is_masked(tmp_path):
    captured: dict = {}

    def hook(info):
        captured.clear()
        captured.update(info)
        return True, "auto_redact"

    security.install_permission_hook(hook)
    try:
        cfg = _cfg()
        sess = session_ctx.SessionContext(root=tmp_path, cfg=cfg,
                                          mode="interactive")
        with session_ctx.use_session(sess):
            action = security.resolve_outbound_secret_confirmation(
                [_finding()], "api.example.com", cfg)
        assert action == security.SECRET_DECISION_AUTO_REDACT
        # The broker payload carries masked findings and the canonical
        # choices -- never raw secret values, never a global allow.
        assert captured["category"] == security.CAT_SECRET_CONFIRMATION
        assert captured["secret_confirmation"] is True
        assert captured["raw_secret_values"] is False
        assert captured["choices"] == list(
            security.SECRET_CONFIRMATION_ACTIONS)
        assert captured["always_allow_blocked"] is True
        assert captured["always_allow_block_reason"]
        detail = str(captured.get("detail") or "")
        assert SECRET not in detail
        assert "sk-T...abcd" in detail          # masked preview only
        assert "api_key" in detail
    finally:
        security.install_permission_hook(None)


def test_handle_outbound_secret_confirmation_wrapper():
    class _Exc(Exception):
        findings = [_finding()]
        host = "api.example.com"

    cfg = _cfg()
    assert security.handle_outbound_secret_confirmation(
        _Exc(), cfg, decision="redact") == security.SECRET_DECISION_REDACT
    assert getattr(cfg, "_outbound_redact_secrets", False) is True


def _loopback_chat_server(handler):
    srv = LocalHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return srv, thread


def _chat_handler(received: list):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                received.append(
                    json.loads(self.rfile.read(n).decode("utf-8")))
            except ValueError:
                received.append({})
            resp = {
                "id": "chatcmpl-wp91002b", "object": "chat.completion",
                "created": 0, "model": "test-model",
                "choices": [{"index": 0,
                             "message": {"role": "assistant", "content": "ok"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1,
                          "total_tokens": 6},
            }
            body = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.send_response(404)
            self.end_headers()

    return Handler


def _secret_gate_cfg(srv):
    cfg = _cfg(url=f"http://127.0.0.1:{srv.server_address[1]}/v1",
               model="test-model")
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.max_output_tokens = 100
    return cfg


def test_client_retries_redacted_request_never_resends_raw(monkeypatch):
    """The Auto-mode dead-end fix: a caught SecretConfirmationRequired retries
    the SAME request only when redacted/acknowledged; cancel fails closed with
    zero wire traffic."""
    # Force the outbound guard on for this loopback probe (the guard itself
    # is external-only; nothing here can leave the machine).
    monkeypatch.setattr(client_mod, "is_external_provider", lambda cfg: True)

    # --- redact: retried once, redacted on the wire ------------------------
    received: list[dict] = []
    srv, thread = _loopback_chat_server(_chat_handler(received))
    try:
        cfg = _secret_gate_cfg(srv)
        hook_calls: list[dict] = []

        def hook(info):
            hook_calls.append(info)
            return True, "redact"

        security.install_permission_hook(hook)
        try:
            reply = LLMClient(cfg).chat(
                [{"role": "user", "content": f"key {SECRET}"}], 50)
        finally:
            security.install_permission_hook(None)
        assert reply == "ok"
        assert len(hook_calls) == 1
        assert hook_calls[0]["secret_confirmation"] is True
        assert len(received) == 1              # exactly one retry, not two
        assert SECRET not in received[0]["messages"][0]["content"]
    finally:
        srv.shutdown(); srv.server_close(); thread.join(5)

    # --- acknowledge: explicit per-request ack sends as-is -----------------
    received2: list[dict] = []
    srv2, thread2 = _loopback_chat_server(_chat_handler(received2))
    try:
        cfg2 = _secret_gate_cfg(srv2)

        def hook2(info):
            return True, "acknowledge"

        security.install_permission_hook(hook2)
        try:
            reply = LLMClient(cfg2).chat(
                [{"role": "user", "content": f"key {SECRET}"}], 50)
        finally:
            security.install_permission_hook(None)
        assert reply == "ok"
        assert len(received2) == 1
        # Raw send happens ONLY because the user explicitly acknowledged.
        assert SECRET in received2[0]["messages"][0]["content"]
    finally:
        srv2.shutdown(); srv2.server_close(); thread2.join(5)

    # --- cancel: fail closed, nothing hits the wire ------------------------
    received3: list[dict] = []
    srv3, thread3 = _loopback_chat_server(_chat_handler(received3))
    try:
        cfg3 = _secret_gate_cfg(srv3)

        def hook3(info):
            return False, "cancel"

        security.install_permission_hook(hook3)
        try:
            with pytest.raises(CancelledError):
                LLMClient(cfg3).chat(
                    [{"role": "user", "content": f"key {SECRET}"}], 50)
        finally:
            security.install_permission_hook(None)
        assert received3 == []
    finally:
        srv3.shutdown(); srv3.server_close(); thread3.join(5)


def test_client_noninteractive_run_auto_redacts(monkeypatch):
    """No broker installed at all: a script never blocks; it redacts."""
    monkeypatch.setattr(client_mod, "is_external_provider", lambda cfg: True)
    received: list[dict] = []
    srv, thread = _loopback_chat_server(_chat_handler(received))
    try:
        cfg = _secret_gate_cfg(srv)
        reply = LLMClient(cfg).chat(
            [{"role": "user", "content": f"key {SECRET}"}], 50)
        assert reply == "ok"
        assert len(received) == 1
        assert SECRET not in received[0]["messages"][0]["content"]
    finally:
        srv.shutdown(); srv.server_close(); thread.join(5)


def test_gui_job_secret_confirmation_handler(monkeypatch):
    """`gui.jobs.handle_job_secret_confirmation` is non-fatal for safe
    actions and raises CancelledError only for cancel."""
    from pedacito.gui import jobs as gui_jobs

    class _Job:
        stop_reason = ""

    exc = SimpleNamespace(findings=[_finding()], host="api.example.com")

    # auto_redact via the broker hook: handled, never fatal.
    def hook(info):
        return True, "auto_redact"

    security.install_permission_hook(hook)
    try:
        cfg = _cfg()
        action = gui_jobs.handle_job_secret_confirmation(_Job(), cfg, exc)
        assert action == security.SECRET_DECISION_AUTO_REDACT
        assert security.outbound_auto_redact_active(cfg) is True
    finally:
        security.install_permission_hook(None)

    # cancel: raises so the job stops honestly and nothing is sent.
    def hook_cancel(info):
        return False, "cancel"

    security.install_permission_hook(hook_cancel)
    try:
        cfg2 = _cfg()
        with pytest.raises(CancelledError):
            gui_jobs.handle_job_secret_confirmation(_Job(), cfg2, exc)
    finally:
        security.install_permission_hook(None)


# ---- e2. Auto-mode write-capable `general` delegation ----------------------

def _delegation_cfg(profiles_map, active="parent", **kw):
    cfg = _cfg()
    cfg.profiles = profiles_map
    cfg.active_profile = active
    cfg.allow_subagents = True
    cfg.allow_write = True
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


_WORKER_PROFILES = {
    "parent": {"model": "parent-model", "base_url": "http://127.0.0.1:8001/v1"},
    "worker-a": {"model": "wa", "base_url": "http://127.0.0.1:8002/v1"},
    "worker-b": {"model": "wb", "base_url": "http://127.0.0.1:8003/v1"},
}


def test_infer_delegation_role_implementation_beats_research():
    infer = delegation_plan.infer_delegation_role
    assert infer("implement the parser fix and edit src/parser.py") == "general"
    assert infer("refactor the module") == "general"
    # Implementation verbs win over incidental research words.
    assert infer("inspect the codebase and implement the fix") == "general"
    # Research-only stays read-only explore.
    assert infer("research the existing architecture") == "explore"
    assert infer("investigate and analyze the module layout") == "explore"
    # Explicit roles are honored.
    assert infer("role: explore the docs") == "explore"
    assert infer("ambiguous task") == "general"
    assert infer("ambiguous task", default="explore") == "explore"


def test_auto_delegation_plan_builds_general_workers_with_disjoint_scopes():
    from pedacito.loop import planner
    cfg = _delegation_cfg(dict(_WORKER_PROFILES))
    text = ("Implement the new feature: add the parser fix in src/parser.py "
            "and wire the UI in src/ui.js, with tests.")
    plan = planner.maybe_attach_delegation_plan(text, cfg, auto=True)
    assert plan is not None
    assert plan.valid is True
    workers = list(plan.workers)
    assert len(workers) >= 2
    # Auto implementation goals delegate WRITE-CAPABLE general workers...
    assert all(w.role == "general" for w in workers)
    # ...on the separate configured worker profiles (never the parent)...
    names = {w.profile.profile_name for w in workers}
    assert "parent" not in names
    assert names <= {"worker-a", "worker-b"}
    # ...with disjoint evidence scopes partitioning the named files.
    scopes = [tuple(w.evidence_scope) for w in workers]
    all_files = [f for scope in scopes for f in scope]
    assert len(all_files) == len(set(all_files))
    assert set(all_files) == {"src/parser.py", "src/ui.js"}
    # The plan is attached to the run config for the gather path.
    assert cfg._delegation_plan is plan


def test_auto_delegation_research_goal_stays_explore():
    from pedacito.loop import planner
    cfg = _delegation_cfg(dict(_WORKER_PROFILES))
    text = ("Research and analyze the existing architecture; inspect the "
            "module layout and report findings.")
    plan = planner.maybe_attach_delegation_plan(text, cfg, auto=True)
    assert plan is not None
    assert all(w.role == "explore" for w in plan.workers)


def test_auto_delegation_disabled_without_authority_or_workers():
    from pedacito.loop import planner
    text = "Implement the feature in src/a.py."
    # allow_subagents off -> no plan.
    cfg = _delegation_cfg(dict(_WORKER_PROFILES), allow_subagents=False)
    assert planner.maybe_attach_delegation_plan(text, cfg, auto=True) is None
    # No separate worker profiles (only the active parent) -> no plan.
    cfg2 = _delegation_cfg({"only-parent": {
        "model": "m", "base_url": "http://127.0.0.1:8001/v1"}},
        active="only-parent")
    assert planner.maybe_attach_delegation_plan(text, cfg2, auto=True) is None
    # safe_mode / read-only permission modes deny write-capable general.
    cfg3 = _delegation_cfg(dict(_WORKER_PROFILES), safe_mode=True)
    assert planner.maybe_attach_delegation_plan(text, cfg3, auto=True) is None
    cfg4 = _delegation_cfg(dict(_WORKER_PROFILES), permission_mode="plan")
    assert planner.maybe_attach_delegation_plan(text, cfg4, auto=True) is None


# ---- e3. Monotonic unique child_id per run_id ------------------------------

@pytest.fixture
def fresh_run_ids():
    subagent.reset_run_child_ids()
    yield
    subagent.reset_run_child_ids()


def _sched_parent(tmp_path):
    cfg = SimpleNamespace(
        base_url="", model="", provider="", profiles={}, roles={},
        max_concurrency=1, price_input_per_mtok=0.0,
        price_output_per_mtok=0.0, price_cached_per_mtok=0.0,
        price_cache_write_per_mtok=0.0, max_output_tokens=700)
    return session_ctx.SessionContext(root=tmp_path, cfg=cfg,
                                      mode="interactive")


class _FakeBudget:
    def reserve(self, spec, target):
        return f"tok-{spec.child_id}"

    def settle(self, reservation, actual_usd):
        pass


def test_child_id_allocator_monotonic_across_waves(fresh_run_ids):
    wave1 = [subagent.allocate_run_child_id("run-x") for _ in range(2)]
    wave2 = [subagent.allocate_run_child_id("run-x") for _ in range(2)]
    assert wave1 == ["1", "2"]
    # The second wave continues monotonically; "1" is never reused.
    assert wave2 == ["3", "4"]
    # A colliding explicit preferred id gets a collision suffix.
    assert subagent.allocate_run_child_id("run-x", "1") == "1-2"
    assert subagent.allocate_run_child_id("run-x", "1") == "1-3"
    # A different run starts fresh at "1".
    assert subagent.allocate_run_child_id("run-y") == "1"


def test_scheduler_waves_share_unique_child_ids_and_events(tmp_path,
                                                           fresh_run_ids):
    class FakeBus:
        def __init__(self):
            self.events = []

        def emit(self, kind, **fields):
            self.events.append((kind, fields))

    parent = _sched_parent(tmp_path)
    bus = FakeBus()
    parent.event_bus = bus

    def runner(ctx, spec, evidence=None):
        return subagent.SubagentOutcome("explore", ctx.session_id, True,
                                        "ok", [])

    wave1_specs = [subagent.SubagentSpec("explore", "a", ("a/**",)),
                   subagent.SubagentSpec("explore", "b", ("b/**",))]
    s1 = subagent.SubagentScheduler(parent, wave1_specs,
                                    budget_guard=_FakeBudget(),
                                    run_id="run-e", emit_events=True,
                                    runner=runner)
    s1.run()
    wave2_specs = [subagent.SubagentSpec("explore", "c", ("c/**",)),
                   subagent.SubagentSpec("explore", "d", ("d/**",))]
    s2 = subagent.SubagentScheduler(parent, wave2_specs,
                                    budget_guard=_FakeBudget(),
                                    run_id="run-e", emit_events=True,
                                    runner=runner)
    s2.run()

    ids1 = [s.child_id for s in s1.specs]
    ids2 = [s.child_id for s in s2.specs]
    assert ids1 == ["1", "2"]
    # The second scheduler wave in the SAME run continues monotonically.
    assert ids2 == ["3", "4"]
    # Every subagent_start/subagent_finished (kind, child_id) pair is unique
    # in the run: no duplicate event ids, ever.
    pairs = [(kind, str(fields.get("child_id")))
             for kind, fields in bus.events
             if kind in ("subagent_start", "subagent_finished")]
    assert len(pairs) == 8
    assert len({pair for pair in pairs}) == len(pairs)
    starts = {fields.get("child_id") for kind, fields in bus.events
              if kind == "subagent_start"}
    finished = {fields.get("child_id") for kind, fields in bus.events
                if kind == "subagent_finished"}
    assert starts == finished == {"1", "2", "3", "4"}


def test_retry_child_claims_fresh_unique_id_with_dep_remap(tmp_path,
                                                           fresh_run_ids):
    parent = _sched_parent(tmp_path)
    specs = [
        subagent.SubagentSpec("general", "x", ("x/**",), child_id="1"),
        subagent.SubagentSpec("verifier", "y", ("y/**",), child_id="2",
                              depends_on=("1",)),
    ]
    sched = subagent.SubagentScheduler(
        parent, specs, budget_guard=_FakeBudget(), run_id="run-r",
        emit_events=False,
        runner=lambda ctx, spec, evidence=None:
        subagent.SubagentOutcome("explore", ctx.session_id, True, "ok", []))
    assert [s.child_id for s in sched.specs] == ["1", "2"]

    attempt = sched.retry_child("1")
    assert attempt == 2
    new_ids = {s.child_id for s in sched.specs}
    # The retry claims a fresh monotonic id: never "1" or "2" again.
    assert "1" not in new_ids
    assert new_ids == {"3", "2"}
    # Dependency edges were remapped to the new id.
    by_id = {s.child_id: s for s in sched.specs}
    assert by_id["2"].depends_on == ("3",)
    assert sched._retry_aliases["1"] == "3"

    # A second retry gets yet another fresh unique id.
    attempt2 = sched.retry_child("3")
    assert attempt2 == 3
    by_id2 = {s.child_id: s for s in sched.specs}
    assert by_id2["2"].depends_on == ("4",)
    assert sched._retry_aliases == {"1": "3", "3": "4"}


def test_assign_child_ids_collision_suffix_and_remap(fresh_run_ids):
    specs = [
        subagent.SubagentSpec("explore", "a", child_id="1"),
        subagent.SubagentSpec("explore", "b", child_id="1",
                              depends_on=("1",)),
    ]
    out = subagent._assign_child_ids(specs, run_id="run-c")
    ids = [s.child_id for s in out]
    assert ids[0] == "1"
    assert ids[1] != "1"                    # collision-suffixed, unique
    assert len(set(ids)) == 2
    # The dependent still points at the first "1" child (edge preserved).
    assert out[1].depends_on == ("1",)


def test_billing_ledger_attributes_per_unique_child(tmp_path, fresh_run_ids):
    # Allocate one monotonic id per wave exactly like the schedulers do.
    child_ids = [subagent.allocate_run_child_id("run-bill") for _ in range(4)]
    assert child_ids == ["1", "2", "3", "4"]

    ledger = billing.create_task_ledger("root-wp91002b", max_cost_usd=1.0,
                                        strict=False, workspace_root=tmp_path)

    def _settle_for(cid: str) -> None:
        cfg = Config()
        cfg.base_url = "http://127.0.0.1:1/v1"
        cfg.provider = "openai"
        cfg.model = "gpt-mock"
        cfg.tier = "hosted"
        cfg.active_tier = "hosted"
        cfg.active_profile = "mock"
        cfg.api_key = "sk-mock-wp91002b-000000000000"
        cfg.log_sessions = False
        cfg.log_events = False
        cfg.circuit_breaker = False
        cfg.price_input_per_mtok = 10.0
        cfg.price_output_per_mtok = 30.0
        cfg.sources = {}
        quote = billing.quote_attempt(
            cfg,
            payload={"model": "gpt-mock",
                     "messages": [{"role": "user", "content": "hi"}],
                     "max_tokens": 10},
            max_tokens=10, estimate_fn=estimate_tokens)
        quote = dataclasses.replace(
            quote, quote_id=f"qt_{cid}", child_id=cid, role="worker",
            upper_bound_usd=0.05, defensible_upper_bound_usd=0.05,
            upper_bound_proven=True,
            count_confidence=billing.COUNT_DEFENSIBLE_UPPER_BOUND,
            unknown_components=())
        rid = ledger.reserve(quote)
        cost = billing.compute_actual_cost(
            quote, {"prompt_tokens": 100, "completion_tokens": 50})
        ledger.settle(rid, cost)

    for cid in child_ids:
        _settle_for(cid)

    snap = ledger.snapshot()
    by_child = snap["by_child"]
    # Each unique child gets its own bucket -- no collapsed "1" bucket.
    assert sorted(by_child) == ["1", "2", "3", "4"]
    for cid in child_ids:
        usage = ledger.usage_for_child(cid)
        assert usage["matched"] is True
        assert usage["calls"] == 1
        assert usage["tokens_in"] == 100 and usage["tokens_out"] == 50
        assert abs(by_child[cid]["metered_api_usd"] - usage["cost_usd"]) < 1e-9
    # An id never allocated in this run matches nothing.
    assert ledger.usage_for_child("9")["matched"] is False


# =========================================================================== #
# f. 7-locale parity for every new WP-91002B key
# =========================================================================== #

_NEW_KEY_PREFIXES = ("settings.lora.", "settings.trajectory.", "tui.lora.",
                     "tui.trajectories.", "gui.perm.secret.")


def _catalog(code: str) -> dict:
    return json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))


def test_wp91002b_new_locale_keys_present_in_all_seven_catalogs():
    catalogs = {code: _catalog(code) for code in UI_CODES}
    en = catalogs["en"]
    new_keys = sorted(k for k in en if k.startswith(_NEW_KEY_PREFIXES))
    assert len(new_keys) == 54, new_keys
    for code, catalog in catalogs.items():
        assert set(catalog) == set(en), (
            code, sorted(set(en) - set(catalog)),
            sorted(set(catalog) - set(en)))
        for key in new_keys:
            value = catalog.get(key)
            assert isinstance(value, str) and value.strip(), (code, key)


def test_wp91002b_new_locale_placeholders_match_english():
    en = _catalog("en")
    for code in UI_CODES:
        catalog = _catalog(code)
        for key in en:
            if not key.startswith(_NEW_KEY_PREFIXES):
                continue
            assert set(_PLACEHOLDER.findall(en[key])) == \
                set(_PLACEHOLDER.findall(catalog[key])), (code, key)


def test_wp91002b_referenced_js_tui_keys_exist_in_every_locale():
    """Every `t()` key the new UI code actually references exists in all
    seven catalogs (no orphan fallbacks, no missing translations)."""
    catalogs = {code: _catalog(code) for code in UI_CODES}
    en = catalogs["en"]

    js_keys = set()
    providers_js = (STATIC / "views" / "settings_providers.js").read_text(
        encoding="utf-8")
    for m in re.finditer(r"\bt\(\s*'([A-Za-z0-9_.]+)'", providers_js):
        if m.group(1).startswith(_NEW_KEY_PREFIXES):
            js_keys.add(m.group(1))
    perm_js = (STATIC / "views" / "permission.js").read_text(encoding="utf-8")
    for m in re.finditer(r"PDC\.t\(\s*'([A-Za-z0-9_.]+)'", perm_js):
        if m.group(1).startswith(_NEW_KEY_PREFIXES):
            js_keys.add(m.group(1))
    tui_keys = set()
    commands_py = (ROOT / "pedacito" / "tui" / "commands.py").read_text(
        encoding="utf-8")
    for m in re.finditer(r'\btt\(\s*"([A-Za-z0-9_.]+)"', commands_py):
        if m.group(1).startswith(_NEW_KEY_PREFIXES):
            tui_keys.add(m.group(1))
    referenced = js_keys | tui_keys
    # The worker-reported key families are all actually referenced somewhere.
    assert any(k.startswith("settings.lora.") for k in js_keys)
    assert any(k.startswith("settings.trajectory.") for k in js_keys)
    assert any(k.startswith("gui.perm.secret.") for k in js_keys)
    assert any(k.startswith("tui.lora.") for k in tui_keys)
    assert any(k.startswith("tui.trajectories.") for k in tui_keys)
    for key in referenced:
        assert key in en, f"EN catalog missing referenced key {key}"
        for code, catalog in catalogs.items():
            assert key in catalog, f"{code}: missing referenced key {key}"


# =========================================================================== #
# g. GUI wiring (source-level + syntax + browser behavior)
# =========================================================================== #

def test_permission_js_secret_confirmation_wiring():
    src = (STATIC / "views" / "permission.js").read_text(encoding="utf-8")
    # The category is a known label...
    assert "secret_confirmation: 'Outbound Secrets'" in src
    # ...detected from both the flag and the category...
    assert "pp.secret_confirmation" in src
    assert "cat === 'secret_confirmation'" in src
    # ...with the dedicated title/desc/hint keys...
    for key in ("gui.perm.secret.title", "gui.perm.secret.desc",
                "gui.perm.secret.auto_redact_hint"):
        assert key in src, key
    # The buttons block: remote fails closed first, then the local branch
    # with the four canonical decisions in the mandated order.
    block_start = src.index("if (isSecretConfirm) {\n"
                            "    // WP-91002B: outbound secret confirmation.")
    block = src[block_start:src.index("} else if (remoteGrant) {",
                                      block_start)]
    inner_remote = block[block.index("if (remoteGrant) {"):
                         block.index("} else {")]
    local_branch = block[block.index("} else {"):]
    positions = [local_branch.index(f"'gui.perm.secret.{name}'") for name in
                 ("redact", "acknowledge", "auto_redact", "cancel")]
    assert positions == sorted(positions)
    # The primary button is Redact & send; Cancel is danger.
    redact_pos = local_branch.index("'gui.perm.secret.redact'")
    assert "{ primary: true }" in local_branch[redact_pos:redact_pos + 200]
    cancel_pos = local_branch.index("'gui.perm.secret.cancel'")
    assert "danger: true" in local_branch[cancel_pos:cancel_pos + 200]
    # Keyboard: Y/S/P never auto-approve a secret confirmation; Esc cancels.
    guard_start = src.index("secret confirmation never auto-approves")
    guard_end = src.index("return;", guard_start) + len("return;")
    guard = src[guard_start:guard_end]
    assert "choose(remoteGrant ? 'deny' : 'cancel')" in guard
    assert "k === 'y'" in guard and "k === 's'" in guard and "k === 'p'" in guard
    assert "allow_once" not in guard
    assert "k === 'escape'" in guard
    # Remote/PWA fails closed to Cancel only (no raw-ack tier at all).
    assert "'deny'" in inner_remote
    assert "allow_once" not in inner_remote
    assert "acknowledge" not in inner_remote
    assert "auto_redact" not in inner_remote


def test_settings_providers_lora_and_trajectory_sections_wired():
    providers = (STATIC / "views" / "settings_providers.js").read_text(
        encoding="utf-8")
    settings_js = (STATIC / "settings.js").read_text(encoding="utf-8")
    assert "function loraAdapterSection" in providers
    assert "function trajectoryExportSection" in providers
    assert "loraAdapterSection, loraAdaptersFor, trajectoryExportSection" \
        in providers
    # settings.js renders both sections (advanced Profiles tab only).
    assert "loraAdapterSection" in settings_js
    assert "trajectoryExportSection" in settings_js
    # The payload contract key is consumed, and the export route is POSTed.
    assert "lora_adapters" in providers
    assert "/api/trajectories/export" in providers
    # settings.js stays under the modularization line cap (no new lines
    # were added there for WP-91002B).
    assert len(settings_js.splitlines()) < 1800


def test_permission_js_passes_node_syntax_check():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    for rel in ("views/permission.js", "views/settings_providers.js"):
        target = STATIC / rel
        proc = subprocess.run([node, "--check", target.as_posix()],
                              capture_output=True, text=True,
                              encoding="utf-8", timeout=60)
        assert proc.returncode == 0, f"{rel}: {proc.stderr}"


def test_secret_confirmation_modal_behavior(gui):
    """Browser-level: the dedicated modal offers exactly the four canonical
    actions in order, Y/S/P never approve, Esc cancels, and a paired device
    grant fails closed to Cancel only."""
    from pedacito import domcheck
    if not domcheck.available()[0]:
        pytest.skip("Requires Playwright and Chromium")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 940})
            page.set_default_timeout(8000)
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"http://127.0.0.1:{gui.port}/",
                      wait_until="domcontentloaded")
            page.wait_for_selector("#sendBtn")
            result = page.evaluate("""async () => {
                const {syncPermissionModal: sync} =
                    await import('/static/views/permission.js');
                const calls = [];
                const api = PDC.api;
                PDC.api = (url, body) => {
                    if (url === '/api/permission/decide'
                        || url === '/api/remote/permission') {
                        calls.push({url: url, body: body});
                        return new Promise(() => {});
                    }
                    return api(url, body);
                };
                const secret = {
                    id: 'sec-1', session_id: 'ses-1', created_at: 1,
                    category: 'secret_confirmation',
                    secret_confirmation: true,
                    action_summary: 'Outbound secrets detected',
                    detail: '  - tests/test_export.py:3 [api_key] sk-T...abcd',
                    risk_level: 'high',
                    choices: ['redact', 'acknowledge', 'cancel', 'auto_redact'],
                };
                sync({pending_permission: secret});
                const box = PDC.topModal().box;
                const text = box.textContent;
                const buttons = Array.from(
                    box.querySelectorAll('.modal-foot button'),
                    b => b.textContent);
                const primary = box.querySelector('.modal-foot button.primary');
                // Y/S/P must never auto-approve.
                for (const key of ['y', 's', 'p']) {
                    document.dispatchEvent(
                        new KeyboardEvent('keydown', {key: key}));
                }
                const afterKeys = calls.slice();
                // Esc cancels (fail closed).
                document.dispatchEvent(
                    new KeyboardEvent('keydown', {key: 'Escape'}));
                const afterEsc = calls.slice();
                // Redact button sends the canonical decision.
                PDC.remote = null;
                sync({pending_permission: {...secret, id: 'sec-2',
                                          created_at: 2}});
                const box2 = PDC.topModal().box;
                box2.querySelector('.modal-foot button.primary').click();
                const afterRedact = calls.slice();
                // Paired device: Cancel-only, and it sends deny (cancel).
                PDC.remote = {token: 'fake'};
                sync({pending_permission: {...secret, id: 'sec-3',
                                          created_at: 3, revision: 1,
                                          device_grant_id: 'g1',
                                          nonce: 'n1'}});
                const box3 = PDC.topModal().box;
                const remoteButtons = Array.from(
                    box3.querySelectorAll('.modal-foot button'),
                    b => b.textContent);
                box3.querySelector('.modal-foot button').click();
                const afterRemote = calls.slice();
                PDC.remote = null;
                return {text: text, buttons: buttons,
                        primary: primary ? primary.textContent : '',
                        afterKeys: afterKeys, afterEsc: afterEsc,
                        afterRedact: afterRedact, remoteButtons: remoteButtons,
                        afterRemote: afterRemote};
            }""")
            assert not errors, errors
            # Title + masked detail + session-scoped hint.
            assert "Outbound secrets detected" in result["text"]
            assert "sk-T...abcd" in result["text"]
            assert SECRET not in result["text"]
            assert "session/run" in result["text"]
            # Exactly the four canonical actions, in order.
            assert result["buttons"] == [
                "Redact & send", "Acknowledge & send as-is",
                "Auto-redact outbound secrets & continue", "Cancel"]
            assert result["primary"] == "Redact & send"
            # Y/S/P produced no decision at all.
            assert result["afterKeys"] == []
            # Esc cancels fail-closed.
            assert len(result["afterEsc"]) == 1
            assert result["afterEsc"][0]["body"]["decision"] == "cancel"
            assert result["afterEsc"][0]["url"] == "/api/permission/decide"
            # The primary (Redact & send) button posts the canonical action.
            assert len(result["afterRedact"]) == 2
            assert result["afterRedact"][1]["body"]["decision"] == "redact"
            # Remote/PWA: Cancel only, sending deny (which maps to cancel).
            assert result["remoteButtons"] == ["Cancel"]
            assert len(result["afterRemote"]) == 3
            assert result["afterRemote"][2]["url"] == "/api/remote/permission"
            assert result["afterRemote"][2]["body"]["decision"] == "deny"
        finally:
            browser.close()