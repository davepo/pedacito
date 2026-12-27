"""WP-7008: Final v0.7.0 release gate — zero core bloat, lazy imports, and
deterministic inference-optimization / KV-cache warm-start checks.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import kv_persist
from pedacito.config import Config
from pedacito.inference_opt import (
    check_speculative_fit,
    record_speculative_acceptance,
)

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_CORE_DEPS = {
    "requests",
    "cryptography",
    "tree-sitter",
    "tree-sitter-language-pack",
    "pytest",
    "ruff",
}

FORBIDDEN_CORE_DEPS = {
    "torch",
    "unsloth",
    "mlx-lm",
    "mlx_lm",
    "llamafactory",
    "axolotl",
    "pywebview",
    "pyqt6",
    "gi",
}

FORBIDDEN_COLD_MODULES = (
    "webview",
    "unsloth",
    "mlx_lm",
    "llamafactory",
    "axolotl",
    "torch",
)


def _dep_name(spec: str) -> str:
    for sep in (">=", "<=", "==", "!=", "~=", ">", "<", ";", "["):
        if sep in spec:
            spec = spec.split(sep, 1)[0]
    return spec.strip().lower()


def test_pyproject_core_dependencies_have_zero_ml_or_webview_bloat():
    with (ROOT / "pyproject.toml").open("rb") as fh:
        deps = tomllib.load(fh)["project"]["dependencies"]
    # Only Windows needs a bundled IANA database. Keep the unconditional
    # dependencies exact and reject an unguarded or duplicate tzdata entry.
    assert [d for d in deps if _dep_name(d) == "tzdata"] == [
        "tzdata; sys_platform == 'win32'"
    ]
    names = {_dep_name(d) for d in deps if _dep_name(d) != "tzdata"}
    assert names == EXPECTED_CORE_DEPS, (
        f"Expected strictly {sorted(EXPECTED_CORE_DEPS)}, got {sorted(names)}"
    )
    assert names.isdisjoint(FORBIDDEN_CORE_DEPS)


@pytest.mark.parametrize("entry_module", ["pedacito", "pedacito.cli"])
def test_cold_import_never_loads_webview_or_ml_extras(entry_module: str):
    probe = (
        f"import json, sys, {entry_module}; "
        f"mods = sorted(sys.modules); "
        f"print(json.dumps(mods))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(ROOT),
        shell=False,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    loaded = set(json.loads(proc.stdout.strip().splitlines()[-1]))
    hits = [
        m for m in loaded
        if any(m == bad or m.startswith(bad + ".") for bad in FORBIDDEN_COLD_MODULES)
    ]
    assert not hits, f"Cold-importing {entry_module} unexpectedly loaded: {hits}"


def test_kv_persist_warm_start_ttft_delta_deterministic_benchmark(monkeypatch):
    """Deterministic mock benchmark comparing cold miss vs slot restore hit TTFT."""
    messages = [
        {"role": "system", "content": "You are Pedacito."},
        {"role": "user", "content": "Index map:\n" + ("def f(): pass\n" * 200)},
        {"role": "user", "content": "Explain f()."},
    ]
    prefix_sha = kv_persist.prefix_hash(messages)

    class _FakeResp:
        def __init__(self, status_code: int):
            self.status_code = status_code

    class _MockSlotServer:
        def __init__(self):
            self.saved_slots: set[str] = set()
            self.actions: list[tuple[str, str]] = []

        def post(self, url, headers=None, json=None, timeout=None):
            filename = (json or {}).get("filename", "")
            if "action=save" in url:
                self.saved_slots.add(filename)
                self.actions.append(("save", filename))
                return _FakeResp(200)
            if "action=restore" in url:
                self.actions.append(("restore", filename))
                return _FakeResp(200 if filename in self.saved_slots else 404)
            return _FakeResp(404)

        def simulated_ttft_ms(self, *, slot_restored: bool) -> float:
            # Cold miss pays full prefix prefill (e.g. 420 ms for ~200 lines);
            # warm slot restore skips prefix prefill (e.g. 28 ms decode start).
            return 28.0 if slot_restored else 420.0

    server = _MockSlotServer()
    monkeypatch.setattr(kv_persist, "requests", server)

    # Cold run: restore misses, full prefill TTFT, then slot is saved.
    cold_restored = kv_persist.restore_slot_cache(
        "http://127.0.0.1:8080/v1",
        backend="llamacpp",
        model_id="qwen3-4b",
        prefix_sha=prefix_sha,
    )
    assert cold_restored is False
    cold_ttft_ms = server.simulated_ttft_ms(slot_restored=cold_restored)

    meta = kv_persist.save_slot_cache(
        "http://127.0.0.1:8080/v1",
        backend="llamacpp",
        model_id="qwen3-4b",
        prefix_sha=prefix_sha,
    )
    assert meta is not None
    assert kv_persist.prefix_is_safe_filename(meta.filename)

    # Warm restart with same prefix (different tail turn): restore hits & cuts TTFT.
    warm_messages = messages[:2] + [{"role": "user", "content": "Follow-up task."}]
    warm_sha = kv_persist.prefix_hash(warm_messages)
    assert warm_sha == prefix_sha

    warm_restored = kv_persist.restore_slot_cache(
        "http://127.0.0.1:8080/v1",
        backend="llamacpp",
        model_id="qwen3-4b",
        prefix_sha=warm_sha,
    )
    assert warm_restored is True
    warm_ttft_ms = server.simulated_ttft_ms(slot_restored=warm_restored)
    ttft_delta_ms = cold_ttft_ms - warm_ttft_ms
    assert ttft_delta_ms > 300.0
    assert warm_ttft_ms < cold_ttft_ms * 0.25


def test_speculative_fit_and_acceptance_telemetry_deterministic_benchmark():
    """Deterministic speculative decoding fit + acceptance telemetry gate."""
    cfg = Config()
    cfg.model = "qwen3-27b"
    cfg.model_size_bytes = 14 * 1024 ** 3
    cfg.context_tokens = 32768
    cfg.k_cache_quant = "q8_0"
    cfg.v_cache_quant = "q8_0"

    fit_ok = check_speculative_fit(
        cfg,
        draft_model="qwen3-0.6b",
        runtime="llamacpp",
        snapshot={"vram": {"total_gb": 24.0, "used_gb": 2.0, "free_gb": 22.0}},
    )
    assert fit_ok.fits is True
    assert fit_ok.recommended_flags == ("--model-draft", "qwen3-0.6b")

    fit_tight = check_speculative_fit(
        cfg,
        draft_model="qwen3-4b",
        runtime="llamacpp",
        snapshot={"vram": {"total_gb": 12.0, "used_gb": 1.0, "free_gb": 11.0}},
    )
    assert fit_tight.fits is False

    events: list[tuple[str, dict]] = []
    rate = record_speculative_acceptance(
        18, 24, event_bus=lambda kind, **fields: events.append((kind, fields))
    )
    assert rate == 0.75
    assert events == [
        ("speculative_telemetry", {"accepted": 18, "drafted": 24, "rate": 0.75})
    ]
