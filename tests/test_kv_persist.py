"""WP-7003: persistent prefix KV-cache save/restore (``pedacito/kv_persist.py``).

Covers the stable-prefix hash, the safe ``<sha256[:16]>.bin`` filename contract,
and the best-effort slot save/restore HTTP shape (time-boxed, never raising).
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import kv_persist
from pedacito.kv_persist import (
    SlotCacheMeta,
    prefix_hash,
    prefix_is_safe_filename,
    restore_slot_cache,
    save_slot_cache,
)


class _FakeResponse:
    def __init__(self, status_code: int, text: str = ""):
        self.status_code = status_code
        self.text = text

    def json(self):
        return {}


class _FakeRequests:
    """Records one POST and returns a canned response."""

    def __init__(self, status_code: int = 200, raise_exc: Exception | None = None):
        self.status_code = status_code
        self.raise_exc = raise_exc
        self.calls: list[tuple] = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append((url, headers, json, timeout))
        if self.raise_exc is not None:
            raise self.raise_exc
        return _FakeResponse(self.status_code)


# ------------------------------------------------------------------ prefix hash

def test_prefix_hash_is_sha256_of_canonical_json_of_first_two_messages():
    messages = [
        {"role": "system", "content": "you are pedacito"},
        {"role": "user", "content": "add retries"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "now"},
    ]
    canonical = json.dumps(messages[:2], sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True)
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert prefix_hash(messages) == expected


def test_prefix_hash_ignores_everything_after_the_stable_prefix():
    a = [{"role": "system", "content": "x"}, {"role": "user", "content": "y"}]
    b = [{"role": "system", "content": "x"}, {"role": "user", "content": "y"},
         {"role": "assistant", "content": "different tail"}]
    assert prefix_hash(a) == prefix_hash(b)


def test_prefix_hash_is_deterministic_across_calls():
    messages = [{"role": "user", "content": "hola"}]
    assert prefix_hash(messages) == prefix_hash(messages)


def test_prefix_hash_handles_empty_and_short_input():
    assert prefix_hash([]) == prefix_hash([])
    assert isinstance(prefix_hash([{"role": "user", "content": "x"}]), str)


# ----------------------------------------------------------------- safe filenames

def test_safe_filename_contract_accepts_hex_bin():
    assert prefix_is_safe_filename("a" * 16 + ".bin")
    assert prefix_is_safe_filename("0123456789abcdef.bin")


def test_safe_filename_contract_rejects_path_traversal_and_separators():
    assert not prefix_is_safe_filename("../etc/passwd")
    assert not prefix_is_safe_filename("a/../b.bin")
    assert not prefix_is_safe_filename("a\\b.bin")
    assert not prefix_is_safe_filename("..")
    assert not prefix_is_safe_filename("")
    assert not prefix_is_safe_filename("no-extension")


def test_save_filename_is_pure_hex_dot_bin(monkeypatch):
    # The filename the server receives is always <hex>.bin with no separators.
    fake = _FakeRequests(status_code=200)
    monkeypatch.setattr(kv_persist, "requests", fake)
    meta = save_slot_cache("http://127.0.0.1:8080/v1", backend="llamacpp",
                           model_id="m", prefix_sha="a" * 64, slot_id=0)
    assert meta is not None
    assert meta.filename == "a" * 16 + ".bin"
    assert prefix_is_safe_filename(meta.filename)


# ------------------------------------------------------------------ slot save

def test_save_slot_cache_posts_to_the_slot_endpoint(monkeypatch):
    fake = _FakeRequests(status_code=200)
    monkeypatch.setattr(kv_persist, "requests", fake)
    meta = save_slot_cache("http://127.0.0.1:8080/v1", backend="llamacpp",
                           model_id="qwen", prefix_sha="f" * 64, slot_id=3)
    assert meta is not None
    url, headers, body, timeout = fake.calls[0]
    assert url == "http://127.0.0.1:8080/slots/3?action=save"
    assert body == {"filename": "f" * 16 + ".bin"}
    assert timeout <= 5.0
    assert isinstance(meta, SlotCacheMeta)
    assert meta.slot_id == 3
    assert meta.model_id == "qwen"
    assert meta.prefix_sha256 == "f" * 64


def test_save_slot_cache_strips_the_v1_suffix(monkeypatch):
    fake = _FakeRequests(status_code=200)
    monkeypatch.setattr(kv_persist, "requests", fake)
    save_slot_cache("http://127.0.0.1:8080/api/v1", backend="llamacpp",
                    model_id="m", prefix_sha="a" * 64)
    assert fake.calls[0][0] == "http://127.0.0.1:8080/slots/0?action=save"


def test_save_slot_cache_returns_none_on_error(monkeypatch):
    monkeypatch.setattr(kv_persist, "requests",
                        _FakeRequests(raise_exc=OSError("down")))
    assert save_slot_cache("http://127.0.0.1:8080/v1", backend="b",
                           model_id="m", prefix_sha="a" * 64) is None


def test_save_slot_cache_returns_none_on_non_2xx(monkeypatch):
    monkeypatch.setattr(kv_persist, "requests", _FakeRequests(status_code=404))
    assert save_slot_cache("http://127.0.0.1:8080/v1", backend="b",
                           model_id="m", prefix_sha="a" * 64) is None


def test_save_slot_cache_timeout_is_capped_at_five_seconds(monkeypatch):
    fake = _FakeRequests(status_code=200)
    monkeypatch.setattr(kv_persist, "requests", fake)
    save_slot_cache("http://127.0.0.1:8080/v1", backend="b", model_id="m",
                    prefix_sha="a" * 64, timeout=999.0)
    assert fake.calls[0][3] == 5.0


def test_save_slot_cache_clamps_negative_timeout(monkeypatch):
    fake = _FakeRequests(status_code=200)
    monkeypatch.setattr(kv_persist, "requests", fake)
    save_slot_cache("http://127.0.0.1:8080/v1", backend="b", model_id="m",
                    prefix_sha="a" * 64, timeout=-1)
    assert fake.calls[0][3] == 0.05


# ----------------------------------------------------------------- slot restore

def test_restore_slot_cache_returns_true_on_2xx(monkeypatch):
    monkeypatch.setattr(kv_persist, "requests", _FakeRequests(status_code=200))
    assert restore_slot_cache("http://127.0.0.1:8080/v1", backend="b",
                              model_id="m", prefix_sha="a" * 64) is True


def test_restore_slot_cache_returns_false_on_error_and_non_2xx(monkeypatch):
    monkeypatch.setattr(kv_persist, "requests",
                        _FakeRequests(raise_exc=TimeoutError()))
    assert restore_slot_cache("http://127.0.0.1:8080/v1", backend="b",
                              model_id="m", prefix_sha="a" * 64) is False
    monkeypatch.setattr(kv_persist, "requests", _FakeRequests(status_code=500))
    assert restore_slot_cache("http://127.0.0.1:8080/v1", backend="b",
                              model_id="m", prefix_sha="a" * 64) is False


def test_restore_slot_cache_uses_the_restore_action(monkeypatch):
    fake = _FakeRequests(status_code=200)
    monkeypatch.setattr(kv_persist, "requests", fake)
    restore_slot_cache("http://127.0.0.1:8080/v1", backend="b", model_id="m",
                       prefix_sha="a" * 64, slot_id=1)
    assert fake.calls[0][0] == "http://127.0.0.1:8080/slots/1?action=restore"
