"""WP-9621 Repair 1 core regressions (F01-F07, F09).

Loopback-only fixtures; no external network, paid probes or model calls.
"""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler

import pytest
import requests

from pedacito import billing
from pedacito import cutover_handoff as ch
from pedacito import model_policy as mp
from pedacito import session_cutover as sc
from pedacito.config import Config
from pedacito.llm import BudgetExceeded, LLMClient, LLMError
from pedacito.local_server import LocalHTTPServer
from pedacito.session_ctx import RunBudget, set_run_budget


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

    def reset(self) -> None:
        with self.lock:
            self.requests.clear()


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
        if ":generateContent" in path:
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
                  price_in: float, price_out: float) -> dict:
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


def _policy(*rules, initial="astra", enabled=True):
    return {"schema": sc.POLICY_SCHEMA, "revision": 0,
            "enabled": enabled, "initial_route": initial,
            "rules": list(rules)}


@pytest.fixture()
def trio():
    with _server("astra") as sa, _server("neon") as sn, _server("flash") as sf:
        yield {"astra": sa, "neon": sn, "flash": sf}


def _standard_cfg(servers, *, active="astra", prices=None):
    prices = prices or {
        "astra": (1.0, 0.0), "neon": (2.0, 1.0), "flash": (0.5, 1.25),
    }
    profiles = {}
    for name in ("astra", "neon", "flash"):
        pin, pout = prices[name]
        profiles[name] = _profile_body(
            name, servers[name], provider="openai",
            model=f"{name}-model", price_in=pin, price_out=pout)
    return _cfg_from_profiles(profiles, active)


# ------------------------------------------------------------------ F01


def test_f01_multi_turn_same_client_astra_neon_neon_flash(tmp_path, trio):
    cfg = _standard_cfg(trio)
    ledger = _ledger(tmp_path, name="f01")
    pol = _policy(
        {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
         "threshold": 200, "destination": "neon"},
        {"id": "spend", "metric": "settled_micro_usd", "operator": "gte",
         "threshold": 500, "mode": "settled", "destination": "flash"},
    )
    sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
    client = LLMClient(cfg)
    with billing.use_ledger(ledger, cfg):
        assert client.chat(
            [{"role": "user", "content": "seed"}], 10) == "reply-from-astra"
        assert client.chat(
            [{"role": "user", "content": "x" * 4000}],
            10) == "reply-from-neon"
        assert client.chat(
            [{"role": "user", "content": "short follow up"}],
            10) == "reply-from-neon"
        assert client.chat(
            [{"role": "user", "content": "fourth small"}],
            10) == "reply-from-flash"
    assert trio["astra"].rec.count() == 1
    assert trio["neon"].rec.count() == 2
    assert trio["flash"].rec.count() == 1
    st = sc.get_status(ledger, cfg, owner=True)
    assert st["stage"] == 2


# ------------------------------------------------------------------ F02


@pytest.mark.parametrize(
    "src_provider,src_model,dst_provider,dst_model,dst_path",
    [
        ("anthropic", "claude-sonnet-4", "openai", "neon-model",
         "/v1/chat/completions"),
        ("gemini", "gemini-2.5-pro", "openai", "neon-model",
         "/v1/chat/completions"),
        ("openai-responses", "gpt-5.4", "openai", "neon-model",
         "/v1/chat/completions"),
        ("openai", "astra-model", "anthropic", "claude-sonnet-4",
         "/v1/messages"),
    ],
)
def test_f02_cross_transport_cutover_loopback(
    tmp_path, src_provider, src_model, dst_provider, dst_model, dst_path,
):
    with _server("source") as src, _server("target") as dst:
        profiles = {
            "src": _profile_body("src", src, provider=src_provider,
                                 model=src_model, price_in=1.0,
                                 price_out=0.0),
            "dst": _profile_body("dst", dst, provider=dst_provider,
                                 model=dst_model, price_in=0.5,
                                 price_out=0.25),
        }
        cfg = _cfg_from_profiles(profiles, "src")
        ledger = _ledger(tmp_path, name="f02")
        pol = _policy(
            {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
             "threshold": 1, "destination": "dst"},
            initial="src",
        )
        sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
        client = LLMClient(cfg)
        with billing.use_ledger(ledger, cfg):
            out = client.chat([{"role": "user", "content": "cross"}], 10)
        assert out == "reply-from-target"
        assert src.rec.count() == 0
        assert dst.rec.count() == 1
        assert dst.rec.paths()[0] == dst_path


# ------------------------------------------------------------------ F03


def test_f03_pooled_preconnect_error_with_revocation_never_replays(
    tmp_path, monkeypatch, trio,
):
    cfg = _standard_cfg(trio)
    ledger = _ledger(tmp_path, name="f03")
    pol = _policy(
        {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
         "threshold": 1, "destination": "neon"})
    sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
    replay_calls: list[str] = []

    class _ReplaySession:
        def post(self, url, **kw):
            replay_calls.append(url)
            raise AssertionError("revoked cutover request must not replay")

        def close(self):
            pass

    class _RevokingRefusingSession:
        def __init__(self):
            self.revoked = False

        def post(self, url, **kw):
            if not self.revoked:
                sc.disable_policy(ledger, cfg, expected_revision=1, owner=True)
                self.revoked = True
            raise requests.exceptions.ConnectionError(
                "NewConnectionError: Failed to establish a new connection: "
                "[Errno 111] Connection refused")

        def close(self):
            pass

    client = LLMClient(cfg)
    client._session = _RevokingRefusingSession()
    client._session_used = True
    monkeypatch.setattr(requests, "Session", lambda: _ReplaySession())
    with billing.use_ledger(ledger, cfg):
        with pytest.raises(LLMError):
            client.chat([{"role": "user", "content": "revoked"}], 10)
    assert replay_calls == []
    assert trio["astra"].rec.count() == 0
    assert trio["neon"].rec.count() == 0
    assert trio["flash"].rec.count() == 0
    st = sc.get_status(ledger, cfg, owner=True)
    assert st["policy_enabled"] is False


# ------------------------------------------------------------------ F04


def test_f04_preventive_excludes_passed_expensive_stage(tmp_path, trio):
    prices = {"astra": (1000.0, 0.0), "neon": (1.0, 0.0),
              "flash": (0.1, 0.0)}
    cfg = _standard_cfg(trio, prices=prices)
    ledger = _ledger(tmp_path, name="f04-passed")
    pol = _policy(
        {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
         "threshold": 1, "destination": "neon"},
        {"id": "spend", "metric": "settled_micro_usd", "operator": "gte",
         "threshold": 10_000_000, "mode": "preventive",
         "destination": "flash"},
    )
    sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True,
                   explicit_stage=1)
    seed_cfg = _standard_cfg(trio, prices={
        "astra": (1.0, 0.0), "neon": (1.0, 0.0), "flash": (0.1, 0.0)})
    q_seed = billing.quote_attempt(
        seed_cfg, payload={"model": "astra-model",
                           "messages": [{"role": "user", "content": "x"}]},
        max_tokens=1, wire_model="astra-model")
    rid = ledger.reserve(q_seed)
    ledger.mark_dispatched(rid)
    ledger.settle(rid, billing.compute_actual_cost(
        q_seed, {"prompt_tokens": 9_900_000, "completion_tokens": 0}))
    client = LLMClient(cfg)
    with billing.use_ledger(ledger, cfg):
        out = client.chat([{"role": "user", "content": "x" * 1000}], 10)
    assert out == "reply-from-neon"
    assert trio["astra"].rec.count() == 0
    assert trio["neon"].rec.count() == 1
    assert trio["flash"].rec.count() == 0
    st = sc.get_status(ledger, cfg, owner=True)
    assert st["stage"] == 1


def test_f04_monotonic_rebuild_reprices_selected_destination(tmp_path, trio):
    prices = {"astra": (1000.0, 0.0), "neon": (1.0, 0.0),
              "flash": (0.1, 0.0)}
    cfg = _standard_cfg(trio, prices=prices)
    ledger = _ledger(tmp_path, name="f04-rebuild")
    pol = _policy(
        {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
         "threshold": 100, "destination": "neon"},
        {"id": "spend", "metric": "settled_micro_usd", "operator": "gte",
         "threshold": 10_000_000, "mode": "preventive",
         "destination": "flash"},
    )
    sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
    seed_cfg = _standard_cfg(trio, prices={
        "astra": (1.0, 0.0), "neon": (1.0, 0.0), "flash": (0.1, 0.0)})
    q_seed = billing.quote_attempt(
        seed_cfg, payload={"model": "astra-model",
                           "messages": [{"role": "user", "content": "x"}]},
        max_tokens=1, wire_model="astra-model")
    rid = ledger.reserve(q_seed)
    ledger.mark_dispatched(rid)
    ledger.settle(rid, billing.compute_actual_cost(
        q_seed, {"prompt_tokens": 9_900_000, "completion_tokens": 0}))
    client = LLMClient(cfg)
    with billing.use_ledger(ledger, cfg):
        out = client.chat([{"role": "user", "content": "x" * 1000}], 10)
    assert out == "reply-from-neon"
    assert trio["astra"].rec.count() == 0
    assert trio["neon"].rec.count() == 1
    assert trio["flash"].rec.count() == 0
    st = sc.get_status(ledger, cfg, owner=True)
    assert st["stage"] == 1


# ------------------------------------------------------------------ F05


def test_f05_run_budget_refusal_leaves_stage_unchanged_and_zero_sends(
    tmp_path, trio,
):
    cfg = _standard_cfg(trio)
    ledger = _ledger(tmp_path, name="f05")
    pol = _policy(
        {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
         "threshold": 1, "destination": "neon"})
    sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
    budget = RunBudget(max_cost_usd=1e-9)
    set_run_budget(budget, cfg)
    client = LLMClient(cfg)
    with billing.use_ledger(ledger, cfg):
        with pytest.raises(BudgetExceeded):
            client.chat([{"role": "user", "content": "no budget"}], 10)
    assert trio["astra"].rec.count() == 0
    assert trio["neon"].rec.count() == 0
    assert trio["flash"].rec.count() == 0
    st = sc.get_status(ledger, cfg, owner=True)
    assert st["stage"] == 0
    with ledger._locked_state(mutate=False) as state:
        assert not state.get("active_reservations")
        assert int(state["routing"]["stage"]) == 0


# ------------------------------------------------------------------ F06


def test_f06_local_only_mode_rejects_hosted_routes(tmp_path, trio):
    cfg = _standard_cfg(trio)
    cfg.local_only = False
    cfg.model_policy_mode = "local_only"
    pol = _policy(
        {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
         "threshold": 1, "destination": "neon"})
    prev = sc.preview_policy(cfg, pol, owner=True)
    assert prev["ok"] is False
    assert "local_only_boundary" in json.dumps(prev)
    with pytest.raises(sc.CutoverValidationError) as ei:
        sc.save_policy(_ledger(tmp_path, name="f06-save"), cfg, pol,
                       expected_revision=0, owner=True)
    assert "local_only_boundary" in (ei.value.reasons or [])
    # Live route validation after switching mode also fails closed.
    cfg2 = _standard_cfg(trio)
    ledger = _ledger(tmp_path, name="f06-live")
    sc.save_policy(ledger, cfg2, pol, expected_revision=0, owner=True)
    saved = sc.get_status(ledger, cfg2, owner=True)["policy"]
    cfg2.model_policy_mode = "local_only"
    with pytest.raises(sc.CutoverValidationError) as ei2:
        sc._resolve_live_route(cfg2, saved, "neon")
    assert "local_only_boundary" in (ei2.value.reasons or [])
    payload = {"model": "astra-model",
               "messages": [{"role": "user", "content": "local"}]}
    q = billing.quote_attempt(cfg2, payload=payload, max_tokens=10,
                              wire_model="astra-model")
    prep = sc.prepare_attempt(ledger, cfg2, q,
                              payload_digest_value="local",
                              payload=payload)
    assert prep["status"] == "paused"
    assert prep["pause"]["reason_code"] == "local_only_boundary"


# ------------------------------------------------------------------ F07


def test_f07_stale_save_policy_does_not_mutate_ledger(tmp_path, trio):
    cfg = _standard_cfg(trio)
    canon = _ledger(tmp_path, name="f07-canon")
    src = _ledger(tmp_path, name="f07-src")
    payload = {"model": "astra-model",
               "messages": [{"role": "user", "content": "src"}]}
    q = billing.quote_attempt(cfg, payload=payload, max_tokens=10,
                              wire_model="astra-model")
    rid = src.reserve(q)
    src.mark_dispatched(rid)
    src.settle(rid, billing.compute_actual_cost(
        q, {"prompt_tokens": 100, "completion_tokens": 50}))
    pol = _policy(
        {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
         "threshold": 1, "destination": "neon"})
    sc.save_policy(canon, cfg, pol, expected_revision=0, owner=True)
    before_bytes = canon.ledger_path.read_bytes()
    with canon._locked_state(mutate=False) as st:
        before_rev = int(st["revision"])
        before_entries = len(st["entries"])
    with pytest.raises(sc.CutoverStaleError):
        sc.save_policy(canon, cfg, pol, expected_revision=99, owner=True,
                       source_ledgers=[src])
    after_bytes = canon.ledger_path.read_bytes()
    assert after_bytes == before_bytes
    with canon._locked_state(mutate=False) as st:
        assert int(st["revision"]) == before_rev
        assert len(st["entries"]) == before_entries


# ------------------------------------------------------------------ F09


class _FakeVerdictStore:
    def export_handoff(self, task_id):
        return {
            "revision": "r1",
            "task": {"objective": "demo"},
            "evidence": [{"summary": "one evidence item"}],
        }

    def evaluate(self, task_id):
        return {"state": "Implemented", "verified": False, "revision": "r1"}


def test_f09_build_handoff_does_not_duplicate_evidence():
    rec = ch.build_handoff(session_id="s", task_id="t",
                           verdict_store=_FakeVerdictStore())
    assert len(rec["evidence"]) == 1
    assert rec["evidence"][0]["untrusted"] is True


def _neon_cfg(cfg, server):
    route, profile = mp._find_route(
        "neon", cfg, *mp.routes_from_cfg(cfg)[:2])
    neon_cfg = mp.apply_route_to_cfg(cfg, route, selected_profile="neon")
    return neon_cfg


def test_f09_commit_attempt_checks_tools_and_vision_payload(tmp_path, trio):
    cfg = _standard_cfg(trio)
    route, _profile = mp._find_route(
        "neon", cfg, *mp.routes_from_cfg(cfg)[:2])
    neon_cfg = mp.apply_route_to_cfg(cfg, route, selected_profile="neon")
    pol = _policy(
        {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
         "threshold": 1, "destination": "neon"})
    tools_payload = {
        "model": "neon-model",
        "messages": [{"role": "user", "content": "tools"}],
        "tools": [{"type": "function", "function": {"name": "x"}}],
    }
    # Explicit payload at commit catches incompatible tools even when prepare
    # had no payload-checked capability facts.
    ledger = _ledger(tmp_path, name="f09-tools")
    sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
    q = billing.quote_attempt(neon_cfg, payload=tools_payload, max_tokens=10,
                              wire_model="neon-model",
                              endpoint=neon_cfg.base_url + "/chat/completions")
    digest = sc.payload_digest(tools_payload)
    prep = sc.prepare_attempt(ledger, neon_cfg, q,
                              payload_digest_value=digest)
    assert prep["status"] == "ready"
    neon_cfg.profiles["neon"]["supports_tools"] = False
    with pytest.raises(sc.CutoverPaused) as ei:
        sc.commit_attempt(ledger, neon_cfg, q, prep,
                          payload_digest_value=digest,
                          payload=tools_payload)
    assert ei.value.pause.get("reason_code") == "incompatible_tools"
    assert trio["neon"].rec.count() == 0

    # Stored capability facts from prepare also protect commit when the live
    # profile capability changed between prepare and commit.
    cfg2 = _standard_cfg(trio)
    neon_cfg2 = _neon_cfg(cfg2, trio["neon"])
    vision_payload = {
        "model": "neon-model",
        "messages": [{"role": "user", "content": [
            {"type": "image_url",
             "image_url": {"url": "data:image/png;base64,AA=="}}]}],
    }
    ledger2 = _ledger(tmp_path, name="f09-vision")
    sc.save_policy(ledger2, cfg2, pol, expected_revision=0, owner=True)
    q2 = billing.quote_attempt(
        neon_cfg2,
        payload={"model": "neon-model",
                 "messages": [{"role": "user", "content": "vision"}]},
        max_tokens=10, wire_model="neon-model",
        endpoint=neon_cfg2.base_url + "/chat/completions")
    digest2 = sc.payload_digest(vision_payload)
    prep2 = sc.prepare_attempt(ledger2, neon_cfg2, q2,
                               payload_digest_value=digest2,
                               payload=vision_payload)
    assert prep2["status"] == "ready"
    neon_cfg2.profiles["neon"]["supports_vision"] = False
    with pytest.raises(sc.CutoverPaused) as ei2:
        sc.commit_attempt(ledger2, neon_cfg2, q2, prep2,
                          payload_digest_value=digest2)
    assert ei2.value.pause.get("reason_code") == "incompatible_vision"
    assert trio["neon"].rec.count() == 0


def test_f09_resume_cutover_read_only_ledger_structured_error(tmp_path, trio):
    cfg = _standard_cfg(trio)
    ledger = _ledger(tmp_path, name="f09-ro")
    pol = _policy(
        {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
         "threshold": 1, "destination": "neon"})
    sc.save_policy(ledger, cfg, pol, expected_revision=0, owner=True)
    ro = billing.BillingLedger.open_read_only(ledger.ledger_path)
    with pytest.raises(sc.CutoverAuthorizationError) as ei:
        sc.resume_cutover(ro, cfg, expected_revision=1, owner=True)
    assert ei.value.code == "read_only"
