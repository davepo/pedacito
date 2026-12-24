"""WP-9621 Repair 2 core regressions (WP9621-F12 / F02 URL-addressed Gemini).

Loopback-only fixtures; no external network, paid probes or model calls.
"""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler

import pytest

from pedacito import billing
from pedacito import session_cutover as sc
from pedacito.config import Config
from pedacito.llm import LLMClient
from pedacito.local_server import LocalHTTPServer


class _Recorder:
    def __init__(self, name: str):
        self.name = name
        self.requests: list[dict] = []
        self.lock = threading.Lock()

    def record(self, path: str, body: dict) -> None:
        with self.lock:
            self.requests.append({"path": path, "body": body})

    def count(self) -> int:
        with self.lock:
            return len(self.requests)

    def paths(self) -> list[str]:
        with self.lock:
            return [r["path"] for r in self.requests]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        raw = self.rfile.read(n) if n > 0 else b""
        try:
            return json.loads(raw or b"{}")
        except Exception:
            return {}

    def _json(self, obj: dict, status: int = 200) -> None:
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):  # noqa: N802
        body = self._body()
        rec: _Recorder = self.server.rec
        path = self.path.split("?", 1)[0]
        rec.record(path, body)
        text = f"reply-from-{rec.name}"
        usage = {"prompt_tokens": 100, "completion_tokens": 50,
                 "total_tokens": 150}
        if path.endswith("/chat/completions"):
            self._json({
                "id": "cmpl-1", "object": "chat.completion",
                "model": str(body.get("model") or "loopback"),
                "choices": [{"index": 0, "message": {"role": "assistant",
                                                     "content": text},
                             "finish_reason": "stop"}],
                "usage": usage,
            })
            return
        if path.endswith("/messages"):
            self._json({
                "id": "msg_1", "type": "message", "role": "assistant",
                "model": str(body.get("model") or "claude-loopback"),
                "content": [{"type": "text", "text": text}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 100, "output_tokens": 50},
            })
            return
        if ":generateContent" in path or ":streamGenerateContent" in path:
            self._json({
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": text}]},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {
                    "promptTokenCount": 100,
                    "candidatesTokenCount": 50,
                    "totalTokenCount": 150,
                },
            })
            return
        if path.endswith("/responses"):
            self._json({
                "id": "resp_1", "object": "response", "status": "completed",
                "model": str(body.get("model") or "responses-loopback"),
                "output": [{"type": "message", "role": "assistant",
                            "content": [{"type": "output_text",
                                         "text": text}]}],
                "usage": {"input_tokens": 100, "output_tokens": 50,
                          "total_tokens": 150},
            })
            return
        self._json({"error": "unsupported path"}, status=404)


@contextmanager
def _server(name: str):
    srv = LocalHTTPServer(("127.0.0.1", 0), _Handler)
    srv.rec = _Recorder(name)
    th = threading.Thread(target=srv.serve_forever,
                          kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()


def _profile_body(name: str, srv, *, provider: str, model: str,
                  price_in: float, price_out: float,
                  suffix: str | None = None) -> dict:
    if suffix is None:
        suffix = "/v1beta" if provider == "gemini" else "/v1"
    return {
        "base_url": f"http://127.0.0.1:{srv.server_address[1]}{suffix}",
        "provider": provider,
        "model": model,
        "tier": "hosted",
        "api_key": f"sk-{name}-loopback-000000000000",
        "price_input_per_mtok": price_in,
        "price_output_per_mtok": price_out,
        "price_cached_per_mtok": 0.0,
        "price_cache_write_per_mtok": 0.0,
        "context_tokens": 400000,
    }


def _cfg_from_profiles(profiles: dict, active: str) -> Config:
    cfg = Config()
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = active
    cfg.profiles = profiles
    body = profiles[active]
    cfg.provider = body["provider"]
    cfg.model = body["model"]
    cfg.base_url = body["base_url"]
    cfg.api_key = body["api_key"]
    cfg.price_input_per_mtok = body["price_input_per_mtok"]
    cfg.price_output_per_mtok = body["price_output_per_mtok"]
    cfg.price_cached_per_mtok = body["price_cached_per_mtok"]
    cfg.price_cache_write_per_mtok = body["price_cache_write_per_mtok"]
    cfg.context_tokens = body["context_tokens"]
    for k in ("price_input_per_mtok", "price_output_per_mtok",
              "price_cached_per_mtok", "price_cache_write_per_mtok"):
        cfg.sources[k] = "test explicit"
    return cfg


def _ledger(tmp_path, *, name="ledger", strict=False, max_cost=0.0):
    return billing.create_task_ledger(
        f"task_{name}", max_cost_usd=max_cost, strict=strict,
        ledger_path=tmp_path / f"{name}.json", project_id="proj_cutover")


def _policy(*rules, initial="src", enabled=True):
    return {"schema": sc.POLICY_SCHEMA, "revision": 0,
            "enabled": enabled, "initial_route": initial,
            "rules": list(rules)}


def _two_profile_cfg(src, dst, *, src_provider, src_model,
                     dst_provider, dst_model) -> Config:
    profiles = {
        "src": _profile_body("src", src, provider=src_provider,
                             model=src_model, price_in=1.0, price_out=0.0),
        "dst": _profile_body("dst", dst, provider=dst_provider,
                             model=dst_model, price_in=0.5, price_out=0.25),
    }
    return _cfg_from_profiles(profiles, "src")


# -------------------------------------------------- Gemini destination switches


def test_repair2_openai_to_gemini_switch(tmp_path):
    with _server("source") as src, _server("target") as dst:
        cfg = _two_profile_cfg(
            src, dst, src_provider="openai", src_model="astra-model",
            dst_provider="gemini", dst_model="gemini-2.5-pro")
        ledger = _ledger(tmp_path, name="r2-openai-gemini")
        pol = _policy(
            {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
             "threshold": 1, "destination": "dst"},
            initial="src")
        sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
        client = LLMClient(cfg)
        with billing.use_ledger(ledger, cfg):
            out = client.chat([{"role": "user", "content": "cross"}], 10)
        assert out == "reply-from-target"
        assert src.rec.count() == 0
        assert dst.rec.count() == 1
        assert dst.rec.paths() == [
            "/v1beta/models/gemini-2.5-pro:generateContent"]
        st = sc.get_status(ledger, cfg, owner=True)
        assert st["stage"] == 1


def test_repair2_gemini_stage0_no_switch(tmp_path):
    with _server("gem") as gem:
        profiles = {
            "gem": _profile_body(
                "gem", gem, provider="gemini", model="gemini-2.5-pro",
                price_in=0.5, price_out=0.25),
        }
        cfg = _cfg_from_profiles(profiles, "gem")
        ledger = _ledger(tmp_path, name="r2-gemini-stay")
        pol = _policy(
            {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
             "threshold": 999999, "destination": "gem"},
            initial="gem")
        sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
        client = LLMClient(cfg)
        with billing.use_ledger(ledger, cfg):
            out = client.chat([{"role": "user", "content": "stay"}], 10)
        assert out == "reply-from-gem"
        assert gem.rec.count() == 1
        assert gem.rec.paths() == [
            "/v1beta/models/gemini-2.5-pro:generateContent"]
        st = sc.get_status(ledger, cfg, owner=True)
        assert st["stage"] == 0


def test_repair2_gemini_to_gemini_next_stage_switch(tmp_path):
    with _server("source") as src, _server("target") as dst:
        cfg = _two_profile_cfg(
            src, dst, src_provider="gemini", src_model="gemini-2.5-pro",
            dst_provider="gemini", dst_model="gemini-2.5-flash")
        ledger = _ledger(tmp_path, name="r2-gemini-gemini")
        pol = _policy(
            {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
             "threshold": 1, "destination": "dst"},
            initial="src")
        sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
        client = LLMClient(cfg)
        with billing.use_ledger(ledger, cfg):
            out = client.chat([{"role": "user", "content": "switch"}], 10)
        assert out == "reply-from-target"
        assert src.rec.count() == 0
        assert dst.rec.count() == 1
        assert dst.rec.paths() == [
            "/v1beta/models/gemini-2.5-flash:generateContent"]
        st = sc.get_status(ledger, cfg, owner=True)
        assert st["stage"] == 1


# --------------------------------------------- preserved cross-transport pairs


def test_repair2_gemini_to_openai_compat_preserved(tmp_path):
    with _server("source") as src, _server("target") as dst:
        cfg = _two_profile_cfg(
            src, dst, src_provider="gemini", src_model="gemini-2.5-pro",
            dst_provider="openai", dst_model="neon-model")
        ledger = _ledger(tmp_path, name="r2-gemini-openai")
        pol = _policy(
            {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
             "threshold": 1, "destination": "dst"},
            initial="src")
        sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
        client = LLMClient(cfg)
        with billing.use_ledger(ledger, cfg):
            out = client.chat([{"role": "user", "content": "cross"}], 10)
        assert out == "reply-from-target"
        assert src.rec.count() == 0
        assert dst.rec.count() == 1
        assert dst.rec.paths() == ["/v1/chat/completions"]
        st = sc.get_status(ledger, cfg, owner=True)
        assert st["stage"] == 1


def test_repair2_multi_turn_openai_gemini_gemini_same_client(tmp_path):
    with _server("astra") as astra, _server("gem") as gem:
        cfg = _two_profile_cfg(
            astra, gem, src_provider="openai", src_model="astra-model",
            dst_provider="gemini", dst_model="gemini-2.5-pro")
        ledger = _ledger(tmp_path, name="r2-multiturn")
        pol = _policy(
            {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
             "threshold": 200, "destination": "dst"},
            initial="src")
        sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
        client = LLMClient(cfg)
        with billing.use_ledger(ledger, cfg):
            assert client.chat(
                [{"role": "user", "content": "seed"}], 10) == "reply-from-astra"
            assert client.chat(
                [{"role": "user", "content": "x" * 4000}],
                10) == "reply-from-gem"
            assert client.chat(
                [{"role": "user", "content": "short follow up"}],
                10) == "reply-from-gem"
        assert astra.rec.count() == 1
        assert gem.rec.count() == 2
        assert gem.rec.paths() == [
            "/v1beta/models/gemini-2.5-pro:generateContent",
            "/v1beta/models/gemini-2.5-pro:generateContent",
        ]
        st = sc.get_status(ledger, cfg, owner=True)
        assert st["stage"] == 1


# -------------------------------------------------- URL-model extraction units


def test_repair2_extract_url_addressed_model_units():
    extract = sc.extract_url_addressed_model
    assert extract(
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "gemini-2.5-pro:generateContent") == "gemini-2.5-pro"
    assert extract(
        "http://127.0.0.1:1234/v1beta/models/"
        "gemini-2.5-pro:streamGenerateContent?alt=sse") == "gemini-2.5-pro"
    assert extract(
        "https://example.test/v1beta/models/models/"
        "gemini-2.5-pro:generateContent") == "gemini-2.5-pro"
    assert extract(
        "https://example.test/v1beta/models/"
        "gemini%2D2.5%2Dpro:generateContent") == "gemini-2.5-pro"
    assert sc._norm_url_model("models/gemini-2.5-pro") == "gemini-2.5-pro"
    assert extract("http://127.0.0.1:1/v1/chat/completions") == ""
    assert extract("http://127.0.0.1:1/v1/messages") == ""
    assert extract("http://127.0.0.1:1/v1/responses") == ""
    assert extract("https://example.test/v1beta/models/foo:embedContent") == ""
    assert extract("https://example.test/generateContent") == ""
    assert extract("") == ""


# ------------------------------------------ validate_dispatch URL model checks


def _gemini_dispatch_permit(tmp_path, name, srv, model="gemini-2.5-pro"):
    profiles = {
        "gem": _profile_body(
            "gem", srv, provider="gemini", model=model,
            price_in=0.5, price_out=0.25),
    }
    cfg = _cfg_from_profiles(profiles, "gem")
    ledger = _ledger(tmp_path, name=name)
    pol = _policy(
        {"id": "stay", "metric": "next_input_tokens", "operator": "gte",
         "threshold": 999999, "destination": "gem"},
        initial="gem")
    sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
    payload = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
    endpoint = f"{cfg.base_url}/models/{model}:generateContent"
    quote = billing.quote_attempt(
        cfg, payload=payload, max_tokens=10, wire_model=model,
        endpoint=endpoint)
    digest = sc.payload_digest(payload)
    prep = sc.prepare_attempt(
        ledger, cfg, quote, payload_digest_value=digest,
        payload=payload, max_tokens=10)
    assert prep["status"] == "ready"
    commit = sc.commit_attempt(
        ledger, cfg, quote, prep, payload_digest_value=digest,
        payload=payload)
    return ledger, cfg, digest, commit["permit"]


def test_repair2_validate_dispatch_wrong_gemini_model_url_denies_permit(
    tmp_path,
):
    with _server("gem") as gem:
        ledger, cfg, digest, permit = _gemini_dispatch_permit(
            tmp_path, "r2-wrong-model", gem)
        wrong_url = (
            f"{cfg.base_url}/models/wrong-model:generateContent")
        with pytest.raises(sc.CutoverStaleError) as ei:
            sc.validate_dispatch(
                ledger, cfg, permit, url=wrong_url,
                payload_digest_value=digest)
        assert "destination_model_mismatch" in (ei.value.reasons or ())
        permit_id = str(permit.get("permit_id") or "")
        with ledger._locked_state(mutate=False) as state:
            stored = state["routing"]["permits"][permit_id]
            assert stored["state"] == "denied"
            assert "destination_model_mismatch" in stored["denied_reasons"]
        assert gem.rec.count() == 0


def test_repair2_validate_dispatch_foreign_host_denies(tmp_path):
    with _server("gem") as gem:
        ledger, cfg, digest, permit = _gemini_dispatch_permit(
            tmp_path, "r2-foreign-host", gem)
        foreign_url = (
            "http://127.0.0.1:9/v1beta/models/"
            "gemini-2.5-pro:generateContent")
        with pytest.raises(sc.CutoverStaleError) as ei:
            sc.validate_dispatch(
                ledger, cfg, permit, url=foreign_url,
                payload_digest_value=digest)
        assert "destination_mismatch" in (ei.value.reasons or ())
        permit_id = str(permit.get("permit_id") or "")
        with ledger._locked_state(mutate=False) as state:
            stored = state["routing"]["permits"][permit_id]
            assert stored["state"] == "denied"
            assert "destination_mismatch" in stored["denied_reasons"]
        assert gem.rec.count() == 0


# ------------------------------------- fail-closed prepare / changed endpoints


def test_repair2_prepare_payload_hardcoded_mismatched_gemini_url_fails_closed(
    tmp_path,
):
    with _server("gem") as gem:
        bad_suffix = "/v1beta/models/wrong-model:generateContent"
        profiles = {
            "gem": _profile_body(
                "gem", gem, provider="gemini", model="gemini-2.5-pro",
                price_in=0.5, price_out=0.25, suffix=bad_suffix),
        }
        cfg = _cfg_from_profiles(profiles, "gem")
        ledger = _ledger(tmp_path, name="r2-bad-url")
        pol = _policy(
            {"id": "stay", "metric": "next_input_tokens", "operator": "gte",
             "threshold": 999999, "destination": "gem"},
            initial="gem")
        sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
        client = LLMClient(cfg)
        with billing.use_ledger(ledger, cfg):
            with pytest.raises(sc.CutoverStaleError) as ei:
                client.chat([{"role": "user", "content": "bad url"}], 10)
        assert "retarget_loop" in (ei.value.reasons or ())
        assert gem.rec.count() == 0


def test_repair2_mutated_gemini_destination_base_url_pauses_route_changed(
    tmp_path,
):
    with _server("source") as src, _server("target") as dst:
        cfg = _two_profile_cfg(
            src, dst, src_provider="openai", src_model="astra-model",
            dst_provider="gemini", dst_model="gemini-2.5-pro")
        ledger = _ledger(tmp_path, name="r2-mutated-dst")
        pol = _policy(
            {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
             "threshold": 1, "destination": "dst"},
            initial="src")
        sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
        client = LLMClient(cfg)
        cfg.profiles["dst"]["base_url"] = "http://127.0.0.1:9/v1beta"
        with billing.use_ledger(ledger, cfg):
            with pytest.raises(sc.CutoverPaused) as ei:
                client.chat([{"role": "user", "content": "changed"}], 10)
        assert "route_changed" in (ei.value.reasons or ())
        assert (ei.value.pause.get("reason_code") == "route_changed"
                or "route_changed"
                in (ei.value.pause.get("blocking_reasons") or ()))
        assert src.rec.count() == 0
        assert dst.rec.count() == 0


# ------------------------------------- R02 profile-scoped explicit prices


_PRICE_KEYS = (
    "price_input_per_mtok",
    "price_output_per_mtok",
    "price_cached_per_mtok",
    "price_cache_write_per_mtok",
)


def test_r02_cutover_strict_priced_profile_allows_and_unknown_refuses(
    tmp_path,
):
    with _server("src") as src, _server("dst") as dst:
        # Loader-shaped provenance: active profile owns explicit price_*.
        cfg = _two_profile_cfg(
            src, dst, src_provider="openai", src_model="astra-model",
            dst_provider="openai", dst_model="neon-model")
        for key in _PRICE_KEYS:
            cfg.sources[key] = "profile 'src' (via --profile; explicit)"
        cfg.profiles["dst"].update({
            "price_input_per_mtok": 2.0,
            "price_output_per_mtok": 1.0,
            "price_cached_per_mtok": 0.5,
            "price_cache_write_per_mtok": 1.0,
        })
        cfg.strict_cost_budget = True
        ledger = _ledger(
            tmp_path, name="r02-priced", strict=True, max_cost=1.0)
        pol = _policy(
            {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
             "threshold": 1, "destination": "dst"},
            initial="src")
        sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
        client = LLMClient(cfg)
        with billing.use_ledger(ledger, cfg):
            out = client.chat([{"role": "user", "content": "priced"}], 10)
        assert out == "reply-from-dst"
        assert src.rec.count() == 0
        assert dst.rec.count() == 1
        assert sc.get_status(ledger, cfg, owner=True)["stage"] == 1
        with ledger._locked_state(mutate=False) as state:
            settled = [e for e in state["entries"]
                       if e.get("status") == "settled"]
        assert settled and settled[-1]["price_status"] == "known"
        assert "profile 'dst'" in settled[-1]["rate_source"]

    with _server("src2") as src2, _server("dst2") as dst2:
        # Destination with no explicit price fields must still fail closed.
        cfg2 = _two_profile_cfg(
            src2, dst2, src_provider="openai", src_model="astra-model",
            dst_provider="openai", dst_model="neon-model")
        # Same endpoint keeps the approved route fingerprint stable so the
        # failure is specifically strict unknown-pricing refusal.
        cfg2.profiles["dst"]["base_url"] = cfg2.profiles["src"]["base_url"]
        for key in _PRICE_KEYS:
            cfg2.sources[key] = "profile 'src' (via --profile; explicit)"
            cfg2.profiles["dst"].pop(key, None)
        cfg2.strict_cost_budget = True
        ledger2 = _ledger(
            tmp_path, name="r02-unknown", strict=True, max_cost=1.0)
        pol2 = _policy(
            {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
             "threshold": 1, "destination": "dst"},
            initial="src")
        sc.save_policy(ledger2, cfg2, pol2, expected_revision=0, owner=True)
        client2 = LLMClient(cfg2)
        with billing.use_ledger(ledger2, cfg2):
            with pytest.raises(Exception) as ei:
                client2.chat([{"role": "user", "content": "unknown"}], 10)
        assert "unknown" in str(ei.value).lower()
        assert src2.rec.count() == 0
        assert dst2.rec.count() == 0
        assert sc.get_status(ledger2, cfg2, owner=True)["stage"] == 0
