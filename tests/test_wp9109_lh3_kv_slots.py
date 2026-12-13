"""WP-9109 Task 9D: LH3 Verified Live Slot Identity, KV Compatibility,
Retention, Equivalent chat()/chat_turn() Persistence & Warm Follow-Up Path.

Strictly offline using an ephemeral local ``ThreadingHTTPServer`` simulating
a multi-slot llama.cpp server (no network calls, no live GPU required).
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import kv_persist, modelcard
from pedacito.config import Config
from pedacito.llm import LLMClient
from pedacito.llm.transports import local as local_transport
from pedacito.local_server import LocalHTTPServer


# ------------------------------------------------------------------ fixtures


@pytest.fixture(autouse=True)
def _clean_state():
    local_transport.invalidate_readiness("*", reason="test_setup")
    kv_persist.invalidate_slot_ownership("*", None, reason="test_setup")
    yield
    local_transport.invalidate_readiness("*", reason="test_teardown")
    kv_persist.invalidate_slot_ownership("*", None, reason="test_teardown")


def _cfg(
    base_url: str,
    model: str = "qwen3-8b",
    *,
    kv_cache_persist: bool = True,
    session_id: str = "",
    slot_save_dir: Path | None = None,
    **kw,
) -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = model
    cfg.server_kind = "llamacpp"
    cfg.kv_cache_persist = kv_cache_persist
    cfg.log_events = False
    cfg.json_mode = "object"
    cfg.auto_fit = False
    cfg.context_tokens = 32768
    cfg.reserve_tokens = 4096
    cfg.max_tokens_step = 1500
    if session_id:
        cfg._session_id = session_id
    if slot_save_dir is not None:
        cfg.kv_slot_save_dir = str(slot_save_dir)
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _start_llama_slot_server(state: dict):
    """Spin up a deterministic multi-slot llama.cpp-compatible HTTP server."""
    lock = threading.Lock()
    state.setdefault("lock", lock)
    state.setdefault("slot_count", 2)
    state.setdefault("next_slot", 0)
    state.setdefault("emit_slot_id", True)
    state.setdefault("generation", "gen-1")
    state.setdefault("models_data", [{
        "id": "qwen3-8b",
        "size_bytes": 4_500_000_000,
        "context_length": 32768,
        "quantization": "q4_k_m",
    }])
    state.setdefault("v0_models_data", [{"id": "qwen3-8b", "state": "loaded"}])
    state.setdefault("warmup_chats", [])
    state.setdefault("turn_chats", [])
    state.setdefault("tokenize_calls", [])
    state.setdefault("slot_saves", [])
    state.setdefault("slot_restores", [])
    state.setdefault("saved_files", {})  # filename -> {"slot_id": int, "bytes": int}
    state.setdefault("slot_dir", None)
    state.setdefault("served_model", "")
    state.setdefault("chat_barrier", None)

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

        def _send_sse(self, chunks: list[dict], headers: dict | None = None):
            body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            raw = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(raw)))
            if state.get("generation"):
                self.send_header("X-Server-Generation", str(state["generation"]))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/v1/models":
                self._send_json(200, {"data": state.get("models_data", [])})
                return
            if self.path == "/api/v0/models":
                self._send_json(200, {"data": state.get("v0_models_data", [])})
                return
            if self.path == "/health":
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
                with lock:
                    state["tokenize_calls"].append(payload)
                self._send_json(200, {"count": 200})
                return

            if self.path.startswith("/slots/"):
                rest = self.path[len("/slots/"):]
                slot_part, _, query = rest.partition("?")
                slot_id = int(slot_part)
                action = ""
                for kv in query.split("&"):
                    if kv.startswith("action="):
                        action = kv.split("=", 1)[1]
                filename = str(payload.get("filename") or "")
                if action == "save":
                    with lock:
                        state["slot_saves"].append({
                            "slot_id": slot_id,
                            "filename": filename,
                            "generation": state.get("generation", ""),
                        })
                        state["saved_files"][filename] = {
                            "slot_id": slot_id,
                            "generation": state.get("generation", ""),
                        }
                        if state.get("slot_dir") is not None and filename:
                            p = Path(state["slot_dir"]) / filename
                            p.parent.mkdir(parents=True, exist_ok=True)
                            p.write_bytes(b"KV" * 64)
                    self._send_json(200, {"id_slot": slot_id, "filename": filename, "n_saved": 128})
                    return
                if action == "restore":
                    with lock:
                        exists = filename in state["saved_files"]
                        state["slot_restores"].append({
                            "slot_id": slot_id,
                            "filename": filename,
                            "hit": exists,
                            "generation": state.get("generation", ""),
                        })
                    if exists:
                        self._send_json(200, {"id_slot": slot_id, "filename": filename, "n_restored": 128})
                    else:
                        self._send_json(404, {"error": "slot cache not found"})
                    return
                self._send_json(400, {"error": "unknown action"})
                return

            if self.path == "/v1/chat/completions":
                msgs = payload.get("messages") or []
                is_warmup = (
                    len(msgs) <= 2
                    and any("Reply with the single word: ok" in str(m.get("content", "")) for m in msgs)
                )
                if is_warmup:
                    with lock:
                        state["warmup_chats"].append(payload)
                    resp = {
                        "id": "chatcmpl-warmup",
                        "model": state.get("served_model") or payload.get("model"),
                        "choices": [{
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
                    }
                    self._send_json(200, resp)
                    return

                # Real chat / chat_turn request.
                barrier = state.get("chat_barrier")
                if barrier is not None:
                    barrier.wait(timeout=5)

                with lock:
                    req_slot = payload.get("id_slot")
                    if req_slot is not None and int(req_slot) >= 0:
                        assigned_slot = int(req_slot)
                    else:
                        assigned_slot = state["next_slot"] % max(1, int(state["slot_count"]))
                        state["next_slot"] += 1
                    state["turn_chats"].append({
                        "payload": payload,
                        "assigned_slot": assigned_slot,
                        "requested_slot": req_slot,
                        "stream": bool(payload.get("stream")),
                        "has_tools": bool(payload.get("tools")),
                    })
                    emit_slot = bool(state.get("emit_slot_id", True))
                    model_out = state.get("served_model") or payload.get("model")

                if payload.get("stream"):
                    chunk1 = {
                        "id": "chatcmpl-sse",
                        "model": model_out,
                        "choices": [{"index": 0, "delta": {"role": "assistant", "content": "answer"}, "finish_reason": None}],
                    }
                    chunk2 = {
                        "id": "chatcmpl-sse",
                        "model": model_out,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 24, "completion_tokens": 4, "total_tokens": 28},
                        "timings": {"prompt_n": 24, "predicted_n": 4, "prompt_per_second": 500.0, "predicted_per_second": 50.0},
                    }
                    if emit_slot:
                        chunk2["id_slot"] = assigned_slot
                        chunk2["timings"]["id_slot"] = assigned_slot
                    self._send_sse([chunk1, chunk2])
                    return

                resp = {
                    "id": "chatcmpl-turn",
                    "model": model_out,
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": f"slot-{assigned_slot}-ok"},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 24, "completion_tokens": 4, "total_tokens": 28},
                    "timings": {"prompt_n": 24, "predicted_n": 4, "prompt_per_second": 500.0, "predicted_per_second": 50.0},
                }
                if emit_slot:
                    resp["id_slot"] = assigned_slot
                    resp["timings"]["id_slot"] = assigned_slot
                self._send_json(200, resp)
                return

            self._send_json(404, {"error": "not found"})

    server = LocalHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}/v1"


# ----------------------------------------- 1. Two slots, two concurrent convs


def test_lh3_two_server_slots_concurrent_conversations_own_verified_slots():
    """Two concurrent distinct conversations on a 2-slot server each capture,
    save, and restore their OWN verified slot — never blindly touching slot 0."""
    state = {"slot_count": 2, "chat_barrier": threading.Barrier(2)}
    srv, url = _start_llama_slot_server(state)
    try:
        cfg_a = _cfg(url, session_id="ses-alpha")
        cfg_b = _cfg(url, session_id="ses-beta")
        client_a = LLMClient(cfg_a)
        client_b = LLMClient(cfg_b)
        client_a.warmup()
        assert state["slot_saves"] == []
        assert state["slot_restores"] == []

        msgs_a = [
            {"role": "system", "content": "System A"},
            {"role": "user", "content": "Task A prefix"},
        ]
        msgs_b = [
            {"role": "system", "content": "System B"},
            {"role": "user", "content": "Task B prefix"},
        ]
        results: dict[str, str] = {}
        errors: list[BaseException] = []

        def run_a():
            try:
                results["a"] = client_a.chat(msgs_a, max_tokens=32, stream=False)
            except BaseException as exc:
                errors.append(exc)

        def run_b():
            try:
                results["b"] = client_b.chat(msgs_b, max_tokens=32, stream=False)
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=run_a)
        t2 = threading.Thread(target=run_b)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        assert errors == []
        assert len(state["slot_saves"]) == 2
        # Cold first turn had no verified ownership yet -> 0 speculative restores.
        assert state["slot_restores"] == []

        saved_slots = {s["slot_id"] for s in state["slot_saves"]}
        assert saved_slots == {0, 1}
        slot_a = client_a._last_verified_slot_id
        slot_b = client_b._last_verified_slot_id
        assert {slot_a, slot_b} == {0, 1}

        # Remove barrier for reload verification.
        state["chat_barrier"] = None

        # Simulate unload/reload of the same model on the same server generation.
        local_transport.invalidate_readiness(url, "qwen3-8b", reason="unload")

        # Each session restores its OWN verified slot and sends matching id_slot!
        client_a2 = LLMClient(cfg_a)
        client_b2 = LLMClient(cfg_b)
        client_a2.chat(
            msgs_a + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "follow-up A"}],
            max_tokens=32, stream=False,
        )
        client_b2.chat(
            msgs_b + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "follow-up B"}],
            max_tokens=32, stream=False,
        )

        assert len(state["slot_restores"]) == 2
        assert state["slot_restores"][0]["slot_id"] == slot_a
        assert state["slot_restores"][0]["hit"] is True
        assert state["slot_restores"][1]["slot_id"] == slot_b
        assert state["slot_restores"][1]["hit"] is True

        # Follow-up requests explicitly routed to each session's restored slot.
        assert state["turn_chats"][-2]["requested_slot"] == slot_a
        assert state["turn_chats"][-1]["requested_slot"] == slot_b

        # Session C with IDENTICAL prefix to Session A must NOT restore Session A's slot!
        cfg_c = _cfg(url, session_id="ses-unauthorized")
        client_c = LLMClient(cfg_c)
        restores_before = len(state["slot_restores"])
        client_c.chat(msgs_a + [{"role": "user", "content": "snooping"}], max_tokens=32, stream=False)
        assert len(state["slot_restores"]) == restores_before
        assert state["turn_chats"][-1]["requested_slot"] is None
    finally:
        srv.shutdown()


# ----------------------------------------- 2. Unverified slot never touches 0


def test_lh3_unverified_slot_never_touches_slot_zero():
    """When server omits slot_id / id_slot, client cold-prefills cleanly with
    ZERO /slots/* save or restore calls (never defaulting to slot 0)."""
    state = {"emit_slot_id": False}
    srv, url = _start_llama_slot_server(state)
    try:
        cfg = _cfg(url, session_id="ses-no-slot")
        client = LLMClient(cfg)
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello"}]
        out1 = client.chat(msgs, max_tokens=32, stream=False)
        assert out1
        out2 = client.chat_turn(msgs + [{"role": "user", "content": "next"}], max_tokens=32, stream=False)
        assert out2["content"]
        assert state["slot_saves"] == []
        assert state["slot_restores"] == []
        assert kv_persist.get_slot_ownership_snapshot() == []
    finally:
        srv.shutdown()


# ----------------------------------------- 3. Repeated unload/reload swaps


def test_lh3_repeated_unload_reload_swaps_never_suppress_restore_chat_and_chat_turn():
    """Repeated unload/reload cycles clear stale restore suppression on BOTH
    chat() and chat_turn(), while warm turns within an epoch do not clobber VRAM."""
    state = {"slot_count": 2, "next_slot": 1}  # First assignment is slot 1 (not 0!)
    srv, url = _start_llama_slot_server(state)
    try:
        cfg = _cfg(url, session_id="ses-swap")
        client = LLMClient(cfg)
        client.warmup()
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "prefix"}]

        # Cold turn 1 via chat(): assigns slot 1 and saves slot 1.
        client.chat(msgs, max_tokens=32, stream=False)
        assert client._last_verified_slot_id == 1
        assert len(state["slot_restores"]) == 0
        assert [s["slot_id"] for s in state["slot_saves"]] == [1]

        # Warm turn 2 (same epoch) via chat(): no redundant disk restore!
        client.chat(
            msgs + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "warm 1"}],
            max_tokens=32, stream=False,
        )
        assert len(state["slot_restores"]) == 0
        assert state["turn_chats"][-1]["requested_slot"] == 1

        # Unload/reload #1 -> SAME client must NOT suppress restore!
        local_transport.invalidate_readiness(url, "qwen3-8b", reason="unload")
        client.chat(
            msgs + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "after reload 1"}],
            max_tokens=32, stream=False,
        )
        assert len(state["slot_restores"]) == 1
        assert state["slot_restores"][-1]["slot_id"] == 1
        assert state["slot_restores"][-1]["hit"] is True

        # Warm turn after reload #1 -> still no redundant restore within new epoch.
        client.chat_turn(
            msgs + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "warm after reload 1"}],
            max_tokens=32, stream=False,
        )
        assert len(state["slot_restores"]) == 1

        # Unload/reload #2 -> native chat_turn() MUST restore slot 1 identically!
        local_transport.invalidate_readiness(url, "qwen3-8b", reason="model_swap")
        res = client.chat_turn(
            msgs + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "after reload 2"}],
            tools=[{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}],
            max_tokens=32,
            stream=False,
        )
        assert res["content"]
        assert len(state["slot_restores"]) == 2
        assert state["slot_restores"][-1]["slot_id"] == 1
        assert state["slot_restores"][-1]["hit"] is True
        assert state["turn_chats"][-1]["requested_slot"] == 1
        assert state["turn_chats"][-1]["has_tools"] is True
        # chat_turn() also saved slot 1 after the turn!
        assert state["slot_saves"][-1]["slot_id"] == 1

        # Streaming SSE chat_turn() also captures verified slot & saves.
        local_transport.invalidate_readiness(url, "qwen3-8b", reason="unload")
        res_sse = client.chat_turn(
            msgs + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "after reload 3 sse"}],
            max_tokens=32,
            stream=True,
        )
        assert res_sse["content"] == "answer"
        assert len(state["slot_restores"]) == 3
        assert state["slot_restores"][-1]["slot_id"] == 1
        assert state["slot_saves"][-1]["slot_id"] == 1
    finally:
        srv.shutdown()


# ----------------------------------------- 4. Persistence off -> 0 slot calls


def test_lh3_persistence_off_clean_cold_prefill_zero_slot_calls():
    """With kv_cache_persist=False, both chat() and chat_turn() make 0 slot calls."""
    state = {"slot_count": 2}
    srv, url = _start_llama_slot_server(state)
    try:
        cfg = _cfg(url, kv_cache_persist=False, session_id="ses-off")
        client = LLMClient(cfg)
        client.warmup()
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello"}]
        client.chat(msgs, max_tokens=32, stream=False)
        client.chat_turn(msgs + [{"role": "user", "content": "tool turn"}], max_tokens=32, stream=False)
        assert state["slot_saves"] == []
        assert state["slot_restores"] == []
        assert all(tc["requested_slot"] is None for tc in state["turn_chats"])
    finally:
        srv.shutdown()


# ------------------------------ 5. Server restart, fingerprint drift & A3


def test_lh3_server_restart_invalidates_kv_and_readiness_and_cold_prefills():
    """Server restart (new server_generation) invalidates both readiness and
    persisted slot ownership so the next turn cold-prefills safely."""
    state = {"slot_count": 2, "next_slot": 1, "generation": "boot-1"}
    srv, url = _start_llama_slot_server(state)
    try:
        cfg = _cfg(url, session_id="ses-restart")
        c1 = LLMClient(cfg)
        c1.warmup()
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "prefix"}]
        c1.chat(msgs, max_tokens=32, stream=False)
        assert len(state["slot_saves"]) == 1
        assert state["slot_saves"][0]["slot_id"] == 1

        # Server restarts with a new generation!
        state["generation"] = "boot-2"
        c2 = LLMClient(cfg)
        c2.warmup()  # Detects boot-2 != boot-1 -> re-probes & purges KV ownership!
        assert len(state["warmup_chats"]) == 2
        assert kv_persist.get_slot_ownership_snapshot() == []

        # Next turn MUST cold-prefill with 0 restore calls!
        c2.chat(msgs + [{"role": "user", "content": "post-restart"}], max_tokens=32, stream=False)
        assert state["slot_restores"] == []
        assert state["turn_chats"][-1]["requested_slot"] is None
    finally:
        srv.shutdown()


def test_lh3_a3_repointed_alias_and_legacy_card_refuse_kv_restore(tmp_path, monkeypatch):
    """A3: Repointing an alias to a different quant/artifact OR encountering a
    legacy model card without a fingerprint refuses KV restore, invalidates
    readiness, and cold-prefills cleanly."""
    monkeypatch.setattr(modelcard, "_path", lambda: tmp_path / "model_cards.json")
    state = {
        "slot_count": 2,
        "next_slot": 1,
        "generation": "gen-a3",
        "models_data": [{
            "id": "qwen3-8b@q4_k_m",
            "aliases": ["coder-alias"],
            "size_bytes": 4_500_000_000,
            "context_length": 32768,
            "quantization": "q4_k_m",
        }],
        "v0_models_data": [{"id": "qwen3-8b@q4_k_m", "state": "loaded"}],
        "served_model": "qwen3-8b@q4_k_m",
    }
    srv, url = _start_llama_slot_server(state)
    try:
        cfg = _cfg(url, model="coder-alias", session_id="ses-a3")
        c1 = LLMClient(cfg)
        rep1 = c1.check_readiness(probe_generation=True, force=True)
        assert rep1["status"] == "generation_verified"
        assert rep1["resolved_model"] == "qwen3-8b@q4_k_m"

        # Save a valid fingerprinted model card for q4_k_m.
        card = {
            "version": modelcard.CARD_VERSION,
            "key": modelcard.card_key(cfg),
            "ts": time.time(),
            "model": "coder-alias",
            "url": url,
            "measured": {"overall": 0.9},
            "choices": {"temperature": 0.3},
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

        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "a3 prefix"}]
        c1.chat(msgs, max_tokens=32, stream=False)
        assert len(state["slot_saves"]) == 1

        # Repoint "coder-alias" -> "qwen3-8b@q8_0" (different quant + size + resolved id)!
        state["models_data"] = [{
            "id": "qwen3-8b@q8_0",
            "aliases": ["coder-alias"],
            "size_bytes": 8_500_000_000,
            "context_length": 32768,
            "quantization": "q8_0",
        }]
        state["v0_models_data"] = [{"id": "qwen3-8b@q8_0", "state": "loaded"}],
        state["v0_models_data"] = [{"id": "qwen3-8b@q8_0", "state": "loaded"}]
        state["served_model"] = "qwen3-8b@q8_0"

        c2 = LLMClient(cfg)
        c2.warmup()  # Detects alias repointing -> re-probes & purges KV ownership!
        assert len(state["warmup_chats"]) == 2
        assert kv_persist.get_slot_ownership_snapshot() == []

        # Cold-prefills cleanly with 0 restores!
        c2.chat(msgs + [{"role": "user", "content": "after repoint"}], max_tokens=32, stream=False)
        assert state["slot_restores"] == []

        # Now install a LEGACY card WITHOUT fingerprint dict and simulate unload:
        # verify_card_identity returns verified=False -> MUST refuse KV restore!
        legacy_card = {
            "version": modelcard.CARD_VERSION,
            "key": modelcard.card_key(cfg),
            "ts": time.time(),
            "model": "coder-alias",
            "url": url,
            "measured": {"overall": 0.9},
            "choices": {"temperature": 0.3},
        }
        modelcard.save_card(legacy_card)
        local_transport.invalidate_readiness(url, "coder-alias", reason="unload")

        c3 = LLMClient(cfg)
        c3.chat_turn(msgs + [{"role": "user", "content": "legacy card turn"}], max_tokens=32, stream=False)
        assert state["slot_restores"] == []
    finally:
        srv.shutdown()


# -------------------- 6. 10 warm follow-ups: 0 redundant warmup/tokenize


def test_lh3_ten_warm_followups_across_chat_and_chat_turn_zero_redundant_probes():
    """10 short follow-ups across BOTH chat() and chat_turn() on a resident
    model perform ZERO redundant warmup generations or tokenizer probes, and
    invalidate properly on unload, server restart, or quantization change."""
    state = {"slot_count": 2, "generation": "gen-warm"}
    srv, url = _start_llama_slot_server(state)
    try:
        cfg = _cfg(url, session_id="ses-warm10")
        msgs = [{"role": "system", "content": "You are Pedacito."}, {"role": "user", "content": "Repo map"}]

        # Cold setup: 1 warmup + 1 tokenizer probe.
        c0 = LLMClient(cfg)
        c0.warmup()
        assert len(state["warmup_chats"]) == 1
        assert len(state["tokenize_calls"]) == 1
        assert state["slot_saves"] == []
        assert state["slot_restores"] == []
        expected_cpt = c0.chars_per_token
        assert expected_cpt > 0

        # 10 warm follow-ups alternating chat() and chat_turn() across fresh clients!
        for i in range(10):
            ci = LLMClient(cfg)
            ci.warmup()
            assert ci._last_warmup_cached is True
            assert ci.chars_per_token == pytest.approx(expected_cpt)
            turn_msgs = msgs + [{"role": "user", "content": f"follow-up {i}"}]
            if i % 2 == 0:
                out = ci.chat(turn_msgs, max_tokens=32, stream=False)
                assert out
            else:
                res = ci.chat_turn(turn_msgs, max_tokens=32, stream=False)
                assert res["content"]

        # ZERO redundant warmup generations or tokenizer probes!
        assert len(state["warmup_chats"]) == 1
        assert len(state["tokenize_calls"]) == 1
        assert len(state["turn_chats"]) == 10

        # Invalidation 1: Unload -> re-probes once.
        state["v0_models_data"] = [{"id": "qwen3-8b", "state": "not-loaded"}]
        LLMClient(cfg).warmup()
        assert len(state["warmup_chats"]) == 2
        assert len(state["tokenize_calls"]) == 2
        state["v0_models_data"] = [{"id": "qwen3-8b", "state": "loaded"}]

        # Invalidation 2: Server restart -> re-probes once & purges KV ownership.
        state["generation"] = "gen-warm-2"
        LLMClient(cfg).warmup()
        assert len(state["warmup_chats"]) == 3
        assert len(state["tokenize_calls"]) == 3
        assert kv_persist.get_slot_ownership_snapshot() == []

        # Invalidation 3: Quantization / template config change -> re-probes once.
        cfg_q8 = _cfg(url, session_id="ses-warm10", model_quant="q8_0")
        LLMClient(cfg_q8).warmup()
        assert len(state["warmup_chats"]) == 4
        assert len(state["tokenize_calls"]) == 4
    finally:
        srv.shutdown()


# ------------------------------------ 7. Bounded retention & clear helper


def test_lh3_bounded_retention_eviction_and_clear_helper(tmp_path):
    """enforce_retention bounds count & bytes (oldest-first, protecting active
    and non-slot files), save_slot_cache enforces it on disk, and
    clear_persisted_kv removes persisted slot files and ownership records."""
    slot_dir = tmp_path / "slots"
    slot_dir.mkdir()

    # Non-slot file must NEVER be deleted by retention or clear.
    keep_note = slot_dir / "README.txt"
    keep_note.write_text("keep me", encoding="utf-8")

    names = [f"{i:016x}.bin" for i in range(1, 6)]
    base_mtime = time.time() - 500
    for idx, name in enumerate(names):
        p = slot_dir / name
        p.write_bytes(b"X" * 100)
        os.utime(p, (base_mtime + idx * 10, base_mtime + idx * 10))

    # 1) Count cap: max_files=3 evicts the 2 oldest files.
    res_count = kv_persist.enforce_retention(slot_dir, max_files=3, max_bytes=10_000)
    assert res_count["evicted_files"] == [names[0], names[1]]
    assert res_count["remaining_files"] == 3
    assert res_count["remaining_bytes"] == 300
    assert keep_note.exists()

    # 2) Byte cap: max_bytes=200 evicts next oldest (names[2]), keeping newest 2.
    res_bytes = kv_persist.enforce_retention(
        slot_dir, max_files=10, max_bytes=200, protect_filenames={names[4]},
    )
    assert res_bytes["evicted_files"] == [names[2]]
    assert res_bytes["remaining_files"] == 2
    assert res_bytes["remaining_bytes"] == 200
    assert (slot_dir / names[3]).exists()
    assert (slot_dir / names[4]).exists()
    assert keep_note.exists()

    # 3) save_slot_cache integrates retention automatically when slot_save_dir is set.
    state = {"slot_count": 2, "slot_dir": slot_dir}
    srv, url = _start_llama_slot_server(state)
    try:
        meta = kv_persist.save_slot_cache(
            url,
            backend="llamacpp",
            model_id="qwen3-8b",
            prefix_sha="a" * 64,
            slot_id=1,
            session_id="ses-ret",
            server_generation="gen-1",
            fingerprint_sig="fp-1",
            require_verified_slot=True,
            slot_save_dir=slot_dir,
            max_files=2,
            max_bytes=10_000,
        )
        assert meta is not None
        assert (slot_dir / meta.filename).exists()
        remaining_bins = [p.name for p in slot_dir.iterdir() if p.name.endswith(".bin")]
        assert len(remaining_bins) == 2
        assert meta.filename in remaining_bins
        assert len(kv_persist.get_slot_ownership_snapshot()) == 1
    finally:
        srv.shutdown()

    # 4) clear_persisted_kv removes all <hex>.bin files and clears registry.
    cleared = kv_persist.clear_persisted_kv(slot_dir)
    assert len(cleared["deleted_files"]) == 2
    assert cleared["deleted_bytes"] > 0
    assert cleared["cleared_records"] == 1
    assert [p.name for p in slot_dir.iterdir()] == ["README.txt"]
    assert kv_persist.get_slot_ownership_snapshot() == []
