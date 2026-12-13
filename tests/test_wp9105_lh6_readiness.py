"""WP-9105 Task 5E: LH6 truthful model readiness, LH3 warmup/tokenizer reuse
with single-flight coalescing, and A3 legacy-card / alias-repoint invalidation.

All tests are strictly offline using mocked transports or an ephemeral local
``ThreadingHTTPServer`` (no live hosted API calls).
"""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import modelcard
from pedacito.config import Config
from pedacito.gui import core, jobs
from pedacito.llm import LLMClient
from pedacito.llm.transports import local as local_transport
from pedacito.local_server import LocalHTTPServer


# ------------------------------------------------------------------ fixtures


@pytest.fixture(autouse=True)
def _clean_readiness_cache():
    local_transport.invalidate_readiness("*", reason="test_setup")
    yield
    local_transport.invalidate_readiness("*", reason="test_teardown")


def _local_cfg(base_url: str = "http://127.0.0.1:1234/v1",
               model: str = "qwen3-8b", **kw) -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = model
    cfg.log_events = False
    cfg.json_mode = "object"
    cfg.auto_fit = False
    cfg.context_tokens = 32768
    cfg.reserve_tokens = 4096
    cfg.max_tokens_step = 1500
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _hosted_cfg(base_url: str = "https://api.openai.com/v1",
                model: str = "gpt-4o", **kw) -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = model
    cfg.api_key = "sk-test-offline"
    cfg.log_events = False
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


class _FakeResp:
    def __init__(self, status: int = 200, body=None, text: str = "",
                 headers: dict | None = None):
        self.status_code = status
        self._body = body
        self.text = text or (json.dumps(body) if body is not None else "")
        self.headers = headers or {}
        self.closed = False

    def json(self):
        if self._body is None and self.text:
            return json.loads(self.text)
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def close(self):
        self.closed = True


def _start_mock_server(state: dict):
    """Spin up an ephemeral local HTTP server backed by mutable `state`."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, code: int, obj, headers: dict | None = None):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if state.get("generation"):
                self.send_header("X-Server-Generation", str(state["generation"]))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            state["gets"].append(self.path)
            if self.path == "/v1/models":
                if state.get("models_status", 200) != 200:
                    self._send_json(
                        state["models_status"],
                        {"error": state.get("models_error", "disabled")},
                    )
                    return
                self._send_json(200, {"data": state.get("models_data", [])})
                return
            if self.path == "/api/v0/models":
                if not state.get("enable_v0_models", True):
                    self._send_json(404, {"error": "not found"})
                    return
                self._send_json(200, {"data": state.get("v0_models_data", [])})
                return
            if self.path == "/health":
                if not state.get("enable_health", True):
                    self._send_json(404, {"error": "not found"})
                    return
                self._send_json(200, {
                    "status": "ok",
                    "server_generation": state.get("generation", "gen-1"),
                })
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            if self.path in ("/api/v0/tokenize", "/tokenize"):
                state["tokenize_calls"].append(payload)
                self._send_json(200, {"count": 200})
                return
            if self.path == "/v1/chat/completions":
                msgs = payload.get("messages") or []
                is_warmup = (
                    len(msgs) <= 2
                    and any("Reply with the single word: ok" in str(m.get("content", ""))
                            for m in msgs)
                )
                if is_warmup:
                    if state.get("warmup_delay_s"):
                        time.sleep(float(state["warmup_delay_s"]))
                    state["warmup_chats"].append(payload)
                else:
                    state["turn_chats"].append(payload)

                if state.get("chat_status", 200) != 200:
                    self._send_json(
                        state["chat_status"],
                        state.get("chat_error_body", {"error": "server error"}),
                    )
                    return

                reply_text = "ok" if is_warmup else "answer"
                resp = {
                    "id": "chatcmpl-test",
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": reply_text},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14},
                }
                if state.get("echo_model", True):
                    resp["model"] = state.get("served_model") or payload.get("model")
                self._send_json(200, resp)
                return
            self._send_json(404, {"error": "not found"})

    server = LocalHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}/v1"


# ------------------------------------------------ 1. LH6 truthful readiness


def test_lh6_hosted_listed_never_bills_and_never_claims_generating(monkeypatch, tmp_path):
    posts = []
    monkeypatch.setattr(
        "pedacito.llm.requests.get",
        lambda url, **kw: _FakeResp(200, {"data": [{"id": "gpt-4o"}]}),
    )
    monkeypatch.setattr(
        "pedacito.llm.requests.post",
        lambda url, **kw: posts.append(url) or _FakeResp(200, {}),
    )
    cfg = _hosted_cfg(model="gpt-4o")
    client = LLMClient(cfg)
    report = client.check_readiness(probe_generation=True, force=True)

    assert report["status"] == "listed"
    assert report["ok"] is True
    assert report["hosted"] is True
    assert report["listed"] is True
    assert report["generation_verified"] is False
    assert "no billing" in report["evidence"].lower() or "avoid billing" in report["evidence"].lower()
    assert posts == []

    # GUI check_model must also avoid billing and never report "reachable and generating".
    st = core.State(session_id="lh6-hosted-listed", load_global_threads=False)
    monkeypatch.setattr(jobs, "STATE", st)
    monkeypatch.setattr(
        jobs, "_project",
        lambda need_index=False: SimpleNamespace(cfg=cfg, client=client, root=tmp_path),
    )
    job = st.begin_job("check", "checking model")
    jobs.check_model(job)
    assert posts == []
    assert st.model_checked is True
    assert st.model_ok is True
    assert "reachable and generating" not in st.model_status.lower()
    assert "listed" in st.model_status.lower()


def test_lh6_missing_model_hosted_and_local_skip_generation(monkeypatch, tmp_path):
    posts = []
    monkeypatch.setattr(
        "pedacito.llm.requests.get",
        lambda url, **kw: _FakeResp(200, {"data": [{"id": "other-model-a"}, {"id": "other-model-b"}]}),
    )
    monkeypatch.setattr(
        "pedacito.llm.requests.post",
        lambda url, **kw: posts.append(url) or _FakeResp(200, {}),
    )

    for cfg in (
        _hosted_cfg(model="missing-hosted"),
        _local_cfg(model="missing-local"),
    ):
        client = LLMClient(cfg)
        report = client.check_readiness(probe_generation=True, force=True)
        assert report["status"] == "missing_model"
        assert report["ok"] is False
        assert report["reachable"] is True
        assert report["listed"] is False
        assert "other-model-a" in report["listed_models"]
        assert "missing" in report["evidence"].lower()
        assert report["next_step"]
    assert posts == []

    st = core.State(session_id="lh6-missing", load_global_threads=False)
    monkeypatch.setattr(jobs, "STATE", st)
    cfg = _local_cfg(model="missing-local")
    monkeypatch.setattr(
        jobs, "_project",
        lambda need_index=False: SimpleNamespace(cfg=cfg, client=LLMClient(cfg), root=tmp_path),
    )
    job = st.begin_job("check", "checking model")
    jobs.check_model(job)
    assert st.model_ok is False
    assert "missing_model" in st.model_status
    assert "reachable and generating" not in st.model_status.lower()


def test_lh6_inaccessible_auth_failure_and_local_oom_suggests_smaller_preset(monkeypatch, tmp_path):
    posts = []
    with monkeypatch.context() as m:
        m.setattr(
            "pedacito.llm.requests.get",
            lambda url, **kw: _FakeResp(403, {"error": "forbidden: model access denied"}, text="forbidden: model access denied"),
        )
        m.setattr(
            "pedacito.llm.requests.post",
            lambda url, **kw: posts.append(url) or _FakeResp(200, {}),
        )
        report = LLMClient(_hosted_cfg(model="gpt-4o")).check_readiness(probe_generation=True, force=True)
        assert report["status"] == "inaccessible"
        assert report["ok"] is False
        assert report["reachable"] is True
        assert "403" in report["evidence"]
        assert posts == []

    # Local OOM during warmup should report inaccessible + a measured smaller preset diff.
    state = {
        "gets": [], "warmup_chats": [], "turn_chats": [], "tokenize_calls": [],
        "models_data": [{"id": "qwen3-32b"}],
        "v0_models_data": [{"id": "qwen3-32b", "state": "not-loaded"}],
        "chat_status": 500,
        "chat_error_body": {"error": "cudaMalloc failed: out of memory allocating KV cache for context_length=32768"},
    }
    srv, base_url = _start_mock_server(state)
    try:
        cfg = _local_cfg(
            base_url=base_url,
            model="qwen3-32b",
            context_tokens=32768,
            reserve_tokens=4096,
            max_tokens_step=1500,
        )
        client = LLMClient(cfg)
        st = core.State(session_id="lh6-oom", load_global_threads=False)
        monkeypatch.setattr(jobs, "STATE", st)
        monkeypatch.setattr(
            jobs, "_project",
            lambda need_index=False: SimpleNamespace(cfg=cfg, client=client, root=tmp_path),
        )
        job = st.begin_job("check", "checking model")
        report = jobs.check_model(job)
        assert report["status"] == "inaccessible"
        assert report["ok"] is False
        assert report["suggested_preset"] is not None
        assert report["suggested_preset"]["preset"] == "small"
        changes = report["suggested_preset"]["changes"]
        assert changes["context_tokens"] == {"from": 32768, "to": 8192}
        assert "32,768 -> 8,192" in report["next_step"]
        assert st.model_ok is False
        assert "small" in st.model_status
        assert "32,768 -> 8,192" in st.model_status
    finally:
        srv.shutdown()


def test_lh6_list_disabled_gateway_hosted_and_local(monkeypatch):
    posts = []

    def fake_get(url, **kw):
        return _FakeResp(404, {"error": "models endpoint disabled"}, text="models endpoint disabled")

    with monkeypatch.context() as m:
        m.setattr("pedacito.llm.requests.get", fake_get)
        m.setattr(
            "pedacito.llm.requests.post",
            lambda url, **kw: posts.append(url) or _FakeResp(200, {}),
        )
        hosted_rep = LLMClient(_hosted_cfg()).check_readiness(probe_generation=True, force=True)
        assert hosted_rep["status"] == "unverified_identity"
        assert hosted_rep["ok"] is None
        assert hosted_rep["reachable"] is True
        assert posts == []

    # Local list-disabled gateway where chat succeeds WITHOUT echoing "model":
    # reply succeeds (generation_ok=True), but identity remains unverified_identity.
    state_no_echo = {
        "gets": [], "warmup_chats": [], "turn_chats": [], "tokenize_calls": [],
        "models_status": 404,
        "enable_v0_models": False,
        "enable_health": False,
        "echo_model": False,
    }
    srv1, url1 = _start_mock_server(state_no_echo)
    try:
        rep1 = LLMClient(_local_cfg(base_url=url1, model="gw-model")).check_readiness(
            probe_generation=True, force=True,
        )
        assert rep1["status"] == "unverified_identity"
        assert rep1["ok"] is None
        assert rep1["generation_ok"] is True
        assert rep1["identity_verified"] is False
    finally:
        srv1.shutdown()

    # Local list-disabled gateway where chat succeeds AND echoes matching "model":
    state_echo = {
        "gets": [], "warmup_chats": [], "turn_chats": [], "tokenize_calls": [],
        "models_status": 405,
        "enable_v0_models": False,
        "enable_health": False,
        "echo_model": True,
    }
    srv2, url2 = _start_mock_server(state_echo)
    try:
        rep2 = LLMClient(_local_cfg(base_url=url2, model="gw-model")).check_readiness(
            probe_generation=True, force=True,
        )
        assert rep2["status"] == "generation_verified"
        assert rep2["ok"] is True
        assert rep2["identity_verified"] is True
        assert rep2["resolved_model"] == "gw-model"
    finally:
        srv2.shutdown()


def test_lh6_alias_mapping_and_wrong_served_model():
    # Alias mapping: "fast-coder" resolves to "qwen3-8b-instruct@q4_k_m".
    alias_state = {
        "gets": [], "warmup_chats": [], "turn_chats": [], "tokenize_calls": [],
        "models_data": [{
            "id": "qwen3-8b-instruct@q4_k_m",
            "aliases": ["fast-coder"],
            "size_bytes": 5_000_000_000,
            "context_length": 32768,
        }],
        "v0_models_data": [{"id": "qwen3-8b-instruct@q4_k_m", "state": "loaded"}],
        "served_model": "qwen3-8b-instruct@q4_k_m",
        "echo_model": True,
    }
    srv1, url1 = _start_mock_server(alias_state)
    try:
        rep = LLMClient(_local_cfg(base_url=url1, model="fast-coder")).check_readiness(
            probe_generation=True, force=True,
        )
        assert rep["status"] == "generation_verified"
        assert rep["ok"] is True
        assert rep["alias_mapped"] is True
        assert rep["resolved_model"] == "qwen3-8b-instruct@q4_k_m"
    finally:
        srv1.shutdown()

    # Wrong served model: server lists requested model, but chat returns a different model.
    wrong_state = {
        "gets": [], "warmup_chats": [], "turn_chats": [], "tokenize_calls": [],
        "models_data": [{"id": "wanted-model"}],
        "v0_models_data": [{"id": "other-loaded-model", "state": "loaded"}],
        "served_model": "other-loaded-model",
        "echo_model": True,
    }
    srv2, url2 = _start_mock_server(wrong_state)
    try:
        rep = LLMClient(_local_cfg(base_url=url2, model="wanted-model")).check_readiness(
            probe_generation=True, force=True,
        )
        assert rep["status"] == "wrong_served_model"
        assert rep["ok"] is False
        assert rep["served_model"] == "other-loaded-model"
        assert "other-loaded-model" in rep["evidence"]
    finally:
        srv2.shutdown()


def test_lh6_non_probe_states_reachable_and_resident():
    state = {
        "gets": [], "warmup_chats": [], "turn_chats": [], "tokenize_calls": [],
        "models_data": [{"id": "qwen3-8b"}],
        "v0_models_data": [{"id": "qwen3-8b", "state": "loaded"}],
    }
    srv, url = _start_mock_server(state)
    try:
        rep = LLMClient(_local_cfg(base_url=url, model="qwen3-8b")).check_readiness(
            probe_generation=False, force=True,
        )
        assert rep["status"] == "resident"
        assert rep["ok"] is True
        assert rep["resident"] is True
        assert rep["generation_verified"] is False
        assert state["warmup_chats"] == []

        state["models_status"] = 404
        state["enable_v0_models"] = False
        rep_reach = LLMClient(_local_cfg(base_url=url, model="qwen3-8b")).check_readiness(
            probe_generation=False, force=True,
        )
        assert rep_reach["status"] == "reachable"
        assert rep_reach["ok"] is None
        assert rep_reach["reachable"] is True
        assert state["warmup_chats"] == []
    finally:
        srv.shutdown()


def test_lh6_stale_green_status_avoided_after_profile_change(monkeypatch, tmp_path):
    st = core.State(session_id="lh6-profile-switch", load_global_threads=False)
    monkeypatch.setattr(jobs, "STATE", st)
    cfg_a = _local_cfg(model="model-a")
    cfg_b = _local_cfg(model="model-b", active_profile="other")
    st.cfg = cfg_a
    st.model_ok = None

    class ProfileSwitchingClient:
        def __init__(self, cfg):
            self.cfg = cfg
            self.cancel_event = None

        def check_readiness(self, *, probe_generation=True, force=False):
            # Simulate user switching profile mid-check.
            with st.lock:
                st.cfg = cfg_b
                st.model_ok = None
                st.model_status = "profile switched; click the model chip to check"
            return {
                "status": "generation_verified",
                "ok": True,
                "requested_model": "model-a",
                "resolved_model": "model-a",
                "listed_models": ["model-a"],
                "evidence": "ok",
                "next_step": "",
            }

    monkeypatch.setattr(
        jobs, "_project",
        lambda need_index=False: SimpleNamespace(cfg=cfg_a, client=ProfileSwitchingClient(cfg_a), root=tmp_path),
    )
    monkeypatch.setattr(jobs, "_isolated_client", lambda c, _cfg: c)
    job = st.begin_job("check", "checking model")
    jobs.check_model(job)
    assert st.model_ok is None
    assert "profile switched" in st.model_status


# ------------------------------------ 2. LH3 warmup & tokenizer probe reuse


def test_lh3_ten_warm_followups_across_fresh_clients_zero_redundant_probes():
    state = {
        "gets": [], "warmup_chats": [], "turn_chats": [], "tokenize_calls": [],
        "models_data": [{"id": "qwen3-8b"}],
        "v0_models_data": [{"id": "qwen3-8b", "state": "loaded"}],
        "generation": "gen-1",
    }
    srv, url = _start_mock_server(state)
    try:
        cfg = _local_cfg(base_url=url, model="qwen3-8b")
        # Cold turn 1
        c1 = LLMClient(cfg)
        c1.warmup()
        reply1 = c1.chat([{"role": "user", "content": "follow-up 0"}], max_tokens=32, stream=False)
        assert reply1 == "answer"
        assert len(state["warmup_chats"]) == 1
        assert len(state["tokenize_calls"]) == 1
        expected_cpt = c1.chars_per_token
        assert expected_cpt > 0

        # 10 warm follow-ups across fresh isolated LLMClient instances
        for i in range(1, 11):
            ci = LLMClient(cfg)
            ci.warmup()
            assert ci.chars_per_token == pytest.approx(expected_cpt)
            assert ci._last_warmup_cached is True
            out = ci.chat([{"role": "user", "content": f"follow-up {i}"}], max_tokens=32, stream=False)
            assert out == "answer"

        assert len(state["warmup_chats"]) == 1
        assert len(state["tokenize_calls"]) == 1
        assert len(state["turn_chats"]) == 11

        # Explicit user force=True still re-probes when requested.
        LLMClient(cfg).warmup(force=True)
        assert len(state["warmup_chats"]) == 2
        assert len(state["tokenize_calls"]) == 2
    finally:
        srv.shutdown()


def test_lh3_single_flight_coalescing_across_concurrent_clients():
    state = {
        "gets": [], "warmup_chats": [], "turn_chats": [], "tokenize_calls": [],
        "models_data": [{"id": "qwen3-8b"}],
        "v0_models_data": [{"id": "qwen3-8b", "state": "loaded"}],
        "generation": "gen-sf",
        "warmup_delay_s": 0.12,
    }
    srv, url = _start_mock_server(state)
    try:
        cfg = _local_cfg(base_url=url, model="qwen3-8b")
        barrier = threading.Barrier(5)
        clients = [LLMClient(cfg) for _ in range(5)]
        errors: list[BaseException] = []

        def worker(c: LLMClient):
            try:
                barrier.wait(timeout=5)
                c.warmup()
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(c,)) for c in clients]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert errors == []
        assert len(state["warmup_chats"]) == 1
        assert len(state["tokenize_calls"]) == 1
        assert all(c.chars_per_token > 0 for c in clients)
    finally:
        srv.shutdown()


def test_lh3_invalidation_on_unload_restart_fingerprint_and_explicit_api():
    state = {
        "gets": [], "warmup_chats": [], "turn_chats": [], "tokenize_calls": [],
        "models_data": [{"id": "qwen3-8b"}],
        "v0_models_data": [{"id": "qwen3-8b", "state": "loaded"}],
        "generation": "gen-1",
    }
    srv, url = _start_mock_server(state)
    try:
        cfg = _local_cfg(base_url=url, model="qwen3-8b")
        LLMClient(cfg).warmup()
        assert len(state["warmup_chats"]) == 1

        # Warm reuse works.
        LLMClient(cfg).warmup()
        assert len(state["warmup_chats"]) == 1

        # 1) Model unloaded -> next warmup re-probes.
        state["v0_models_data"] = [{"id": "qwen3-8b", "state": "not-loaded"}]
        LLMClient(cfg).warmup()
        assert len(state["warmup_chats"]) == 2
        state["v0_models_data"] = [{"id": "qwen3-8b", "state": "loaded"}]

        # 2) Server restart (new server_generation) -> next warmup re-probes.
        state["generation"] = "gen-2"
        LLMClient(cfg).warmup()
        assert len(state["warmup_chats"]) == 3

        # 3) Explicit invalidate_readiness(url, model, reason="unload") -> re-probes.
        removed = local_transport.invalidate_readiness(url, "qwen3-8b", reason="unload")
        assert removed >= 1
        LLMClient(cfg).warmup()
        assert len(state["warmup_chats"]) == 4

        # 4) Template / quantization config change -> re-probes.
        cfg_new_quant = _local_cfg(base_url=url, model="qwen3-8b", model_quant="q8_0")
        LLMClient(cfg_new_quant).warmup()
        assert len(state["warmup_chats"]) == 5
    finally:
        srv.shutdown()


# ------------------------------ 3. A3 legacy card & alias repoint invalidation


def test_a3_legacy_card_without_fingerprint_marked_unverified_and_requires_reprobe(tmp_path, monkeypatch):
    monkeypatch.setattr(modelcard, "_path", lambda: tmp_path / "model_cards.json")
    cfg = _local_cfg(model="qwen3-8b")
    legacy_card = {
        "version": modelcard.CARD_VERSION,
        "key": modelcard.card_key(cfg),
        "ts": time.time(),
        "model": "qwen3-8b",
        "url": cfg.base_url,
        "measured": {"overall": 0.85, "size_bytes": 4_000_000_000, "context_length": 16384},
        "choices": {"temperature": 0.3, "temperature_answer": 0.3},
    }
    modelcard.save_card(legacy_card)

    loaded = modelcard.load(cfg)
    assert loaded is not None
    assert loaded["_identity_unverified"] is True
    assert loaded["_requires_reprobe"] is True

    # Identity verification flags legacy card without fingerprint as unverified.
    res = modelcard.verify_card_identity(loaded, info={}, cfg=cfg)
    assert res["verified"] is False
    assert res["status"] == "unverified_identity"
    assert res["requires_reprobe"] is True
    assert res["legacy_no_fingerprint"] is True
    assert "quantization" in res["missing_identity_fields"]

    # Contradicting live info against legacy measured size/context catches drift!
    res_drift = modelcard.verify_card_identity(
        loaded,
        info={"size_bytes": 8_000_000_000, "context_length": 32768},
        cfg=cfg,
    )
    assert res_drift["verified"] is False
    assert res_drift["status"] == "drifted"
    assert "size_bytes" in res_drift["drift"]
    assert "context_length" in res_drift["drift"]


def test_a3_repointed_alias_invalidates_card_and_triggers_reprobe(tmp_path, monkeypatch):
    monkeypatch.setattr(modelcard, "_path", lambda: tmp_path / "model_cards.json")
    monkeypatch.setattr(
        LLMClient, "model_info", local_transport._LocalTransportMixin.model_info
    )
    state = {
        "gets": [], "warmup_chats": [], "turn_chats": [], "tokenize_calls": [],
        "models_data": [{
            "id": "qwen3-8b@q4_k_m",
            "aliases": ["team-alias"],
            "size_bytes": 4_500_000_000,
            "context_length": 32768,
            "quantization": "q4_k_m",
        }],
        "v0_models_data": [{"id": "qwen3-8b@q4_k_m", "state": "loaded"}],
        "served_model": "qwen3-8b@q4_k_m",
        "generation": "gen-alias-1",
    }
    srv, url = _start_mock_server(state)
    try:
        cfg = _local_cfg(base_url=url, model="team-alias")
        rep1 = LLMClient(cfg).check_readiness(probe_generation=True, force=True)
        assert rep1["status"] == "generation_verified"
        assert rep1["resolved_model"] == "qwen3-8b@q4_k_m"
        assert len(state["warmup_chats"]) == 1

        # Save fingerprinted card for the alias pointing at q4_k_m.
        card = {
            "version": modelcard.CARD_VERSION,
            "key": modelcard.card_key(cfg),
            "ts": time.time(),
            "model": "team-alias",
            "url": url,
            "measured": {"overall": 0.9},
            "choices": {"temperature": 0.3, "temperature_answer": 0.3},
            "fingerprint": modelcard.card_fingerprint(
                {
                    "size_bytes": 4_500_000_000,
                    "context_length": 32768,
                    "quantization": "q4_k_m",
                    "resolved_model": "qwen3-8b@q4_k_m",
                },
                cfg,
            ),
        }
        modelcard.save_card(card)

        # Warm follow-up reuses cache cleanly while alias target is unchanged.
        LLMClient(cfg).warmup()
        assert len(state["warmup_chats"]) == 1

        # Repoint "team-alias" to q8_0 (different artifact + quantization + resolved id)!
        state["models_data"] = [{
            "id": "qwen3-8b@q8_0",
            "aliases": ["team-alias"],
            "size_bytes": 8_500_000_000,
            "context_length": 32768,
            "quantization": "q8_0",
        }]
        state["v0_models_data"] = [{"id": "qwen3-8b@q8_0", "state": "loaded"}]
        state["served_model"] = "qwen3-8b@q8_0"

        # Card verification detects repointed alias & invalidates readiness.
        id_res = modelcard.verify_card_identity(
            modelcard.load(cfg),
            info={
                "size_bytes": 8_500_000_000,
                "context_length": 32768,
                "quantization": "q8_0",
                "resolved_model": "qwen3-8b@q8_0",
            },
            cfg=cfg,
        )
        assert id_res["verified"] is False
        assert id_res["alias_repointed"] is True
        assert "quantization" in id_res["drift"]
        assert "resolved_model" in id_res["drift"]

        # Next check_readiness / warmup MUST re-probe instead of reusing stale readiness!
        rep2 = LLMClient(cfg).check_readiness(probe_generation=True, force=False)
        assert rep2["status"] == "generation_verified"
        assert rep2["resolved_model"] == "qwen3-8b@q8_0"
        assert len(state["warmup_chats"]) == 2
        assert len(state["tokenize_calls"]) == 2
    finally:
        srv.shutdown()


def test_a3_legacy_card_without_fingerprint_and_repointed_alias_forces_reprobe(tmp_path, monkeypatch):
    """Gate G regression: warm cache + legacy card without fingerprint + repointed alias
    must invalidate readiness and perform a fresh probe, then reuse cache on follow-ups.
    """
    monkeypatch.setattr(modelcard, "_path", lambda: tmp_path / "model_cards.json")
    state = {
        "gets": [], "warmup_chats": [], "turn_chats": [], "tokenize_calls": [],
        "models_data": [{
            "id": "model-q4",
            "aliases": ["prod-alias"],
            "size_bytes": 4_500_000_000,
            "context_length": 32768,
            "quantization": "q4_k_m",
        }],
        "enable_v0_models": False,
        "enable_health": False,
        "served_model": "model-q4",
        "generation": "gen-legacy-1",
    }
    srv, url = _start_mock_server(state)
    try:
        cfg = _local_cfg(base_url=url, model="prod-alias")

        # 1. Warm cache populated for prod-alias -> model-q4.
        c1 = LLMClient(cfg)
        c1.warmup()
        assert len(state["warmup_chats"]) == 1
        assert c1._last_warmup_cached is False

        # 2. Legacy card WITHOUT fingerprint dict is on disk (no drift fields).
        legacy_card = {
            "version": modelcard.CARD_VERSION,
            "key": modelcard.card_key(cfg),
            "ts": time.time(),
            "model": "prod-alias",
            "url": url,
            "measured": {"overall": 0.88},
            "choices": {"temperature": 0.3, "temperature_answer": 0.3},
        }
        modelcard.save_card(legacy_card)
        id_check = modelcard.verify_card_identity(
            modelcard.load(cfg, allow_stale=True),
            info={
                "size_bytes": 8_500_000_000,
                "context_length": 32768,
                "quantization": "q8_0",
                "resolved_model": "model-q8",
            },
            cfg=cfg,
        )
        assert id_check["legacy_no_fingerprint"] is True
        assert id_check["requires_reprobe"] is True
        assert id_check["drift"] == []
        assert id_check["alias_repointed"] is False

        # 3. Repoint prod-alias -> model-q8 and verify check_readiness re-probes.
        state["models_data"] = [{
            "id": "model-q8",
            "aliases": ["prod-alias"],
            "size_bytes": 8_500_000_000,
            "context_length": 32768,
            "quantization": "q8_0",
        }]
        state["served_model"] = "model-q8"

        rep = LLMClient(cfg).check_readiness(probe_generation=True, force=False)
        assert rep["status"] == "generation_verified"
        assert rep["resolved_model"] == "model-q8"
        assert rep["cached"] is False
        assert len(state["warmup_chats"]) == 2

        # 4. Subsequent warm follow-ups within the same verified generation hit cache.
        c_follow = LLMClient(cfg)
        c_follow.warmup()
        assert c_follow._last_warmup_cached is True
        rep_follow = LLMClient(cfg).check_readiness(probe_generation=True, force=False)
        assert rep_follow["cached"] is True
        assert len(state["warmup_chats"]) == 2

        # 5. Also verify direct warmup() path invalidates on legacy card + repointed alias.
        state["models_data"] = [{
            "id": "model-q6",
            "aliases": ["prod-alias"],
            "size_bytes": 6_500_000_000,
            "context_length": 32768,
            "quantization": "q6_k",
        }]
        state["served_model"] = "model-q6"

        c_reprobe = LLMClient(cfg)
        c_reprobe.warmup()
        assert c_reprobe._last_warmup_cached is False
        assert len(state["warmup_chats"]) == 3

        c_reuse = LLMClient(cfg)
        c_reuse.warmup()
        assert c_reuse._last_warmup_cached is True
        assert len(state["warmup_chats"]) == 3
    finally:
        srv.shutdown()


def test_a3_legacy_card_requires_reprobe_once_without_alias_repoint(tmp_path, monkeypatch):
    """When a legacy card without fingerprint is present and identity was not yet
    verified for it, warmup()/check_readiness() re-probes once and then reuses cache.
    """
    monkeypatch.setattr(modelcard, "_path", lambda: tmp_path / "model_cards.json")
    state = {
        "gets": [], "warmup_chats": [], "turn_chats": [], "tokenize_calls": [],
        "models_data": [{"id": "qwen3-8b"}],
        "v0_models_data": [{"id": "qwen3-8b", "state": "loaded"}],
        "generation": "gen-legacy-once",
    }
    srv, url = _start_mock_server(state)
    try:
        cfg = _local_cfg(base_url=url, model="qwen3-8b")
        c1 = LLMClient(cfg)
        c1.warmup()
        assert len(state["warmup_chats"]) == 1

        legacy_card = {
            "version": modelcard.CARD_VERSION,
            "key": modelcard.card_key(cfg),
            "ts": time.time(),
            "model": "qwen3-8b",
            "url": url,
            "measured": {"overall": 0.9},
            "choices": {"temperature": 0.3, "temperature_answer": 0.3},
        }
        modelcard.save_card(legacy_card)

        c2 = LLMClient(cfg)
        c2.warmup()
        assert c2._last_warmup_cached is False
        assert len(state["warmup_chats"]) == 2

        c3 = LLMClient(cfg)
        c3.warmup()
        assert c3._last_warmup_cached is True
        rep = LLMClient(cfg).check_readiness(probe_generation=True, force=False)
        assert rep["cached"] is True
        assert len(state["warmup_chats"]) == 2
    finally:
        srv.shutdown()
