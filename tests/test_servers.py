"""WP-7003: prefix-affinity routing wired into ``pedacito/servers.py``.

The server control plane exposes ``select_prefix_affinity_server`` as a thin
wrapper over :func:`inference_opt.select_prefix_affinity_server`, so routing
code that already imports ``servers`` can prefer the warm server holding the
best-matching prompt prefix.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import servers
from pedacito import inference_opt


def test_servers_exposes_select_prefix_affinity_server():
    assert callable(servers.select_prefix_affinity_server)


def test_prefix_affinity_picks_the_warm_server():
    pool = [
        {"name": "cold", "base_url": "http://127.0.0.1:8080/v1",
         "model_id": "qwen", "loaded_models": ["qwen"],
         "prefix_hashes": ["111111"]},
        {"name": "warm", "base_url": "http://127.0.0.1:8081/v1",
         "model_id": "qwen", "loaded_models": ["qwen"],
         "prefix_hashes": ["beefcafe"]},
    ]
    found = servers.select_prefix_affinity_server(pool, prefix_sha="beefcafe",
                                                  model_id="qwen")
    assert found is not None
    assert found["name"] == "warm"


def test_prefix_affinity_returns_none_without_a_match():
    pool = [{"name": "cold", "base_url": "http://127.0.0.1:8080/v1",
             "model_id": "qwen", "prefix_hashes": ["111111"]}]
    assert servers.select_prefix_affinity_server(
        pool, prefix_sha="nomatch", model_id="qwen") is None


def test_prefix_affinity_delegates_to_inference_opt():
    pool = [{"name": "x", "base_url": "http://127.0.0.1:8080/v1",
             "model_id": "m", "prefix_hashes": ["abc"]}]
    via_servers = servers.select_prefix_affinity_server(
        pool, prefix_sha="abc", model_id="m")
    via_inference = inference_opt.select_prefix_affinity_server(
        pool, prefix_sha="abc", model_id="m")
    assert via_servers == via_inference
