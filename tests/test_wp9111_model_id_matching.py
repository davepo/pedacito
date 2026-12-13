"""WP9111 / Issue #8: HF cache GGUF path and Lemonade checkpoint model ID matching."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler

import pytest

from pedacito import config as config_mod
from pedacito.llm import LLMClient
from pedacito.local_server import LocalHTTPServer


def _client(model: str = "Qwopus3.5-9B-Coder-GGUF-Q6_K") -> LLMClient:
    return LLMClient(config_mod.Config(
        base_url="http://127.0.0.1:8000/api/v1",
        model=model,
        provider="lemonade",
    ))


def test_issue8_exact_repro_hf_cache_gguf_with_infix_matches_recipe_id():
    """Exact Issue #8 repro: Lemonade returns an HF cache GGUF path whose
    filename adds '-Exp-', while the HF repo dir and quant tag match."""
    client = _client("Qwopus3.5-9B-Coder-GGUF-Q6_K")
    requested = "Qwopus3.5-9B-Coder-GGUF-Q6_K"
    served = (
        "/mnt/secondary/models/hf_models/"
        "models--Jackrong--Qwopus3.5-9B-Coder-GGUF/"
        "snapshots/0a758aadac96f341f2f6554a615040e5d39a6e38/"
        "Qwopus3.5-9B-coder-Exp-Q6_K.gguf"
    )
    assert client._model_ids_match(requested, served) is True
    assert client._model_ids_match(served, requested) is True


def test_hf_cache_gguf_windows_path_matches_recipe_and_checkpoint():
    """Windows backslash HF hub cache paths match both recipe IDs and checkpoints."""
    client = _client("Qwopus3.5-9B-Coder-GGUF-Q6_K")
    win_path = (
        r"C:\Users\alice\.cache\huggingface\hub"
        r"\models--Jackrong--Qwopus3.5-9B-Coder-GGUF"
        r"\snapshots\0a758aadac96f341f2f6554a615040e5d39a6e38"
        r"\Qwopus3.5-9B-coder-Exp-Q6_K.gguf"
    )
    assert client._model_ids_match("Qwopus3.5-9B-Coder-GGUF-Q6_K", win_path) is True
    assert client._model_ids_match(win_path, "Qwopus3.5-9B-Coder-GGUF-Q6_K") is True
    assert client._model_ids_match("Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K", win_path) is True
    assert client._model_ids_match(win_path, "Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K") is True


def test_hf_cache_gguf_checkpoint_org_and_filename_variants():
    """<org>/<repo>:<quant> and <org>/<repo>:<filename>.gguf match same org+repo+quant,
    while rejecting a different org."""
    client = _client()
    served = (
        "/mnt/secondary/models/hf_models/"
        "models--Jackrong--Qwopus3.5-9B-Coder-GGUF/"
        "snapshots/0a758aadac96f341f2f6554a615040e5d39a6e38/"
        "Qwopus3.5-9B-coder-Exp-Q6_K.gguf"
    )
    assert client._model_ids_match("Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K", served) is True
    assert client._model_ids_match(
        "Jackrong/Qwopus3.5-9B-Coder-GGUF:Qwopus3.5-9B-coder-Exp-Q6_K.gguf",
        served,
    ) is True
    assert client._model_ids_match(
        "Qwopus3.5-9B-Coder-GGUF-Q6_K",
        "Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K",
    ) is True
    # Different org on explicit <org>/<repo>:<quant> MUST be rejected.
    assert client._model_ids_match("OtherOrg/Qwopus3.5-9B-Coder-GGUF:Q6_K", served) is False
    assert client._model_ids_match(
        "OtherOrg/Qwopus3.5-9B-Coder-GGUF:Q6_K",
        "Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K",
    ) is False


@pytest.mark.parametrize(
    "quant",
    [
        "Q6_K",
        "Q4_K_M",
        "UD-IQ4_XS",
        "IQ3_S",
        "Q8_0",
        "BF16",
        "F16",
        "Q2_0",
        "Q4_K_XL",
        "UD-Q4_K_XL",
        "IQ2_XXS",
        "IQ4_NL",
        "MXFP4_MOE",
        "TQ1_0",
        "Q4_0_4_8",
    ],
)
def test_hf_cache_gguf_exact_quant_tags_match(quant):
    client = _client()
    recipe = f"DemoModel-9B-GGUF-{quant}"
    checkpoint = f"SomeOrg/DemoModel-9B-GGUF:{quant}"
    hf_path = (
        f"/cache/hf/models--SomeOrg--DemoModel-9B-GGUF/"
        f"snapshots/deadbeef/DemoModel-9B-Exp-{quant}.gguf"
    )
    assert client._model_ids_match(recipe, hf_path) is True
    assert client._model_ids_match(checkpoint, hf_path) is True


@pytest.mark.parametrize(
    ("requested_quant", "served_quant"),
    [
        ("Q6_K", "Q4_K_M"),
        ("Q6_K", "Q6_K_L"),
        ("Q4_K", "Q4_K_M"),
        ("Q4_K_M", "Q4_K_S"),
        ("UD-IQ4_XS", "IQ4_XS"),
        ("BF16", "F16"),
        ("Q8_0", "Q8_K_XL"),
        ("Q2_0", "Q2_K"),
    ],
)
def test_hf_cache_gguf_different_quant_rejected(requested_quant, served_quant):
    client = _client()
    recipe = f"Qwopus3.5-9B-Coder-GGUF-{requested_quant}"
    served = (
        "/mnt/secondary/models/hf_models/"
        "models--Jackrong--Qwopus3.5-9B-Coder-GGUF/"
        f"snapshots/0a758aad/Qwopus3.5-9B-coder-Exp-{served_quant}.gguf"
    )
    assert client._model_ids_match(recipe, served) is False
    assert client._model_ids_match(served, recipe) is False


def test_strict_negative_guards_different_model_non_hf_and_mmproj():
    client = _client("Qwopus3.5-9B-Coder-GGUF-Q6_K")
    requested = "Qwopus3.5-9B-Coder-GGUF-Q6_K"

    # Different quant on exact same HF repo -> False
    wrong_quant = (
        "/mnt/secondary/models/hf_models/"
        "models--Jackrong--Qwopus3.5-9B-Coder-GGUF/"
        "snapshots/0a758aad/Qwopus3.5-9B-coder-Exp-Q4_K_M.gguf"
    )
    assert client._model_ids_match(requested, wrong_quant) is False

    # Completely different models -> False
    assert client._model_ids_match(
        requested,
        "/mnt/secondary/models/Qwen4-35B-A3B-UD-IQ4_XS.gguf",
    ) is False
    assert client._model_ids_match(
        requested,
        "/mnt/secondary/models/OtherModel-9B-Q6_K.gguf",
    ) is False
    assert client._model_ids_match(
        requested,
        "/mnt/secondary/models/hf_models/"
        "models--OtherOrg--OtherModel-9B-GGUF/"
        "snapshots/abc123/OtherModel-9B-Q6_K.gguf",
    ) is False

    # Stray non-HF GGUF path with extra '-Exp-' without entry mapping -> False
    assert client._model_ids_match(
        requested,
        "/mnt/secondary/models/Qwopus3.5-9B-coder-Exp-Q6_K.gguf",
    ) is False

    # Vision projector mmproj file in the same repo MUST NOT match the LLM -> False
    assert client._model_ids_match(
        "Qwopus3.5-9B-Coder-GGUF-F16",
        "/mnt/secondary/models/hf_models/"
        "models--Jackrong--Qwopus3.5-9B-Coder-GGUF/"
        "snapshots/0a758aad/mmproj-F16.gguf",
    ) is False


def test_multipart_gguf_shards_match_posix_and_windows():
    client = _client("Qwen4-35B-A3B-GGUF-UD-IQ4_XS")
    posix_shard = (
        "/mnt/secondary/models/hf_models/models--unsloth--Qwen4-35B-A3B-GGUF/"
        "snapshots/252c8a4e/UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf"
    )
    win_shard_with_infix = (
        r"D:\hf_cache\models--unsloth--Qwen4-35B-A3B-GGUF"
        r"\snapshots\252c8a4e\UD-IQ4_XS"
        r"\Qwen4-35B-A3B-Exp-UD-IQ4_XS-00001-of-00002.gguf"
    )
    wrong_quant_shard = (
        "/mnt/secondary/models/hf_models/models--unsloth--Qwen4-35B-A3B-GGUF/"
        "snapshots/252c8a4e/Q8_0/Qwen4-35B-A3B-Exp-Q8_0-00001-of-00002.gguf"
    )
    assert client._model_ids_match("Qwen4-35B-A3B-GGUF-UD-IQ4_XS", posix_shard) is True
    assert client._model_ids_match("Qwen4-35B-A3B-GGUF-UD-IQ4_XS", win_shard_with_infix) is True
    assert client._model_ids_match("unsloth/Qwen4-35B-A3B-GGUF:UD-IQ4_XS", win_shard_with_infix) is True
    assert client._model_ids_match("Qwen4-35B-A3B-GGUF-UD-IQ4_XS", wrong_quant_shard) is False


def test_entry_names_and_checkpoint_alias_matching():
    client = _client("fast-coder")
    served_q6 = (
        "/mnt/secondary/models/hf_models/"
        "models--Jackrong--Qwopus3.5-9B-Coder-GGUF/"
        "snapshots/0a758aad/Qwopus3.5-9B-coder-Exp-Q6_K.gguf"
    )
    served_q4 = (
        "/mnt/secondary/models/hf_models/"
        "models--Jackrong--Qwopus3.5-9B-Coder-GGUF/"
        "snapshots/0a758aad/Qwopus3.5-9B-coder-Exp-Q4_K_M.gguf"
    )
    entry = {
        "id": "fast-coder",
        "checkpoint": "Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K",
        "model_path": served_q6,
        "path": served_q6,
    }
    names = client._entry_names(entry)
    assert "fast-coder" in names
    assert "jackrong/qwopus3.5-9b-coder-gguf:q6_k" in names
    assert served_q6.lower() in names
    assert client._pick_model([entry], "Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K") is entry

    # Even without model_path, checkpoint bridges custom recipe alias -> HF GGUF path.
    ckpt_only_entry = {
        "id": "fast-coder",
        "checkpoint": "Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K",
    }
    assert client._model_ids_match("fast-coder", served_q6, ckpt_only_entry) is True
    assert client._model_ids_match(served_q6, "fast-coder", ckpt_only_entry) is True
    # Wrong quant MUST still fail even with checkpoint entry!
    assert client._model_ids_match("fast-coder", served_q4, ckpt_only_entry) is False

    # Non-transitivity guard: unquantized alias MUST NOT bridge two different @quants.
    at_entry = {
        "id": "qwen3-8b-instruct@q4_k_m",
        "aliases": ["qwen3-8b-instruct"],
    }
    assert client._model_ids_match(
        "qwen3-8b-instruct@q4_k_m",
        "qwen3-8b-instruct@q8_0",
        at_entry,
    ) is False


def test_lemonade_readiness_accepts_hf_cache_gguf_and_rejects_wrong_quant():
    """End-to-end readiness check against a mock Lemonade server."""
    state = {
        "served_model": (
            "/mnt/secondary/models/hf_models/"
            "models--Jackrong--Qwopus3.5-9B-Coder-GGUF/"
            "snapshots/0a758aadac96f341f2f6554a615040e5d39a6e38/"
            "Qwopus3.5-9B-coder-Exp-Q6_K.gguf"
        ),
    }

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, payload: dict):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.endswith("/models"):
                self._send(200, {
                    "data": [{
                        "id": "Qwopus3.5-9B-Coder-GGUF-Q6_K",
                        "checkpoint": "Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K",
                        "owned_by": "lemonade",
                        "recipe": "llamacpp",
                        "context_length": 32768,
                    }],
                })
                return
            if self.path.endswith("/health"):
                self._send(200, {
                    "status": "ok",
                    "all_models_loaded": [{
                        "model_name": "Qwopus3.5-9B-Coder-GGUF-Q6_K",
                        "checkpoint": "Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K",
                    }],
                })
                return
            self._send(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            if self.path.endswith("/chat/completions"):
                self._send(200, {
                    "id": "chatcmpl-1",
                    "object": "chat.completion",
                    "model": state["served_model"],
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
                })
                return
            self._send(404, {"error": "not found"})

    srv = LocalHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}/api/v1"
        cfg = config_mod.Config(
            base_url=base_url,
            model="Qwopus3.5-9B-Coder-GGUF-Q6_K",
            provider="lemonade",
        )
        rep = LLMClient(cfg).check_readiness(probe_generation=True, force=True)
        assert rep["status"] == "generation_verified"
        assert rep["ok"] is True

        # Now serve the wrong quant -> MUST report wrong_served_model!
        state["served_model"] = (
            "/mnt/secondary/models/hf_models/"
            "models--Jackrong--Qwopus3.5-9B-Coder-GGUF/"
            "snapshots/0a758aadac96f341f2f6554a615040e5d39a6e38/"
            "Qwopus3.5-9B-coder-Exp-Q4_K_M.gguf"
        )
        rep_bad = LLMClient(cfg).check_readiness(probe_generation=True, force=True)
        assert rep_bad["status"] == "wrong_served_model"
        assert rep_bad["ok"] is False
    finally:
        srv.shutdown()
        srv.server_close()
