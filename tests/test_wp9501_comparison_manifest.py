"""WP-9501 slice 01d: frozen v0.9.4 development tasks and local manifest.

Offline only: no model calls, no hosted endpoints and no access to the
protected v0.9.8 unseen holdout.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import comparison  # noqa: E402


def _sample_manifest(**overrides):
    tasks = comparison.freeze_development_tasks()
    protocol = {
        "seed": 20260903,
        "paired_repetitions": 3,
        "cold_warm_order": ["cold", "warm", "warm"],
        "context_budgets": [8192, 16384],
        "limits": {"wall_clock_timeout_s": 180, "retry_cap": 2},
        "tool_permissions": {"mode": "sandboxed_local_only"},
    }
    kwargs = dict(
        repo_root=Path(__file__).resolve().parents[1],
        tasks=tasks,
        tiers=[{
            "tier": "4B",
            "model_id": "m",
            "model_sha256": "a" * 64,
            "template": {"family": "qwen3.5"},
            "server": {"name": "lemonade"},
            "context": {"evaluation_context_budgets": [8192]},
            "limits": {"retry_cap": 2},
        }],
        hardware={"cpu": {"name": "test"}, "os": {"system": "Linux"}},
        protocol=protocol,
        comparators={
            "entry": {
                name: {"status": "BLOCKED_UNAVAILABLE", "compatible": False}
                for name in comparison.COMPARATOR_HARNESSES
            },
        },
        frozen_at="2026-12-18T00:00:00Z",
    )
    kwargs.update(overrides)
    return comparison.build_manifest(**kwargs)


def test_freeze_development_tasks_covers_all_four_suites_and_no_unseen():
    frozen = comparison.freeze_development_tasks()
    assert frozen["scope"] == "development"
    assert frozen["unseen_tasks_included"] is False
    assert frozen["protected_unseen_release"] == "0.9.8"
    assert frozen["suite_counts"] == {
        "benchmark_build": 8,
        "language_rubric": 5,
        "noisy_workspace": 4,
        "eval_fixture": 15,
    }
    assert frozen["count"] == 32
    keys = [item["task_key"] for item in frozen["items"]]
    assert len(keys) == len(set(keys))
    ids = [item["id"] for item in frozen["items"]]
    assert "canvas_3d_viewer" in ids
    assert "rpn_expression_calc" in ids
    assert "py-bulk-off-by-one" in ids
    for item in frozen["items"]:
        assert item["suite"] in comparison.DEVELOPMENT_SUITES
        assert item["protected_holdout"] is False
        assert len(item["task_sha256"]) == 64
        assert len(item["fixture_sha256"]) == 64
        assert len(item["grader_sha256"]) == 64
        assert "unseen" not in item["id"].lower()
        assert "holdout" not in item["id"].lower()


def test_freeze_development_tasks_is_stable():
    first = comparison.freeze_development_tasks()
    second = comparison.freeze_development_tasks()
    assert first == second
    assert first["registry_sha256"] == second["registry_sha256"]


def test_build_manifest_is_reproducible_and_valid():
    first = _sample_manifest()
    second = _sample_manifest()
    assert first == second
    assert comparison.validate_manifest(first) == []
    assert first["manifest_sha256"] == second["manifest_sha256"]
    assert first["protocol"]["task_order"]
    assert len(first["protocol"]["task_order"]) == 32


def test_validate_manifest_rejects_unseen_or_hosted_fallback():
    manifest = _sample_manifest()
    manifest["policy"]["unseen_tasks_included"] = True
    manifest["policy"]["hosted_fallback"] = "allowed"
    manifest["tasks"]["items"].append({
        "id": "UNSEEN-01", "suite": "unseen_holdout",
        "protected_holdout": True,
    })
    manifest["manifest_sha256"] = comparison.sha256_json(
        {k: v for k, v in manifest.items() if k != "manifest_sha256"})
    errors = comparison.validate_manifest(manifest)
    assert any("unseen" in e for e in errors)
    assert any("hosted_fallback" in e for e in errors)
    assert any("non-development" in e or "protected" in e for e in errors)


def test_manifest_hash_detects_tampering():
    manifest = _sample_manifest()
    manifest["protocol"]["seed"] = 1
    errors = comparison.validate_manifest(manifest)
    assert "manifest_sha256 does not match manifest contents" in errors


@pytest.mark.parametrize("url", [
    "https://api.openai.com/v1",
    "https://api.anthropic.com",
    "http://192.168.1.50:11434",
    "http://10.0.0.5:8000",
    "https://user:pass@127.0.0.1:11434",
    "ftp://127.0.0.1",
    "",
])
def test_local_endpoint_guard_rejects_hosted_or_credential_links(url):
    with pytest.raises(comparison.LocalOnlyViolation):
        comparison.validate_local_endpoint(url)


def test_local_endpoint_guard_allows_loopback_and_explicit_lan():
    assert comparison.validate_local_endpoint("http://127.0.0.1:11434")
    assert comparison.validate_local_endpoint("http://localhost:8000/")
    assert comparison.validate_local_endpoint("http://[::1]:11434")
    assert comparison.validate_local_endpoint(
        "http://192.168.1.50:11434", allow_lan=True)
    assert not comparison.is_local_endpoint("https://example.com")
    with pytest.raises(comparison.LocalOnlyViolation):
        comparison.validate_local_endpoint("https://example.com", allow_lan=True)


def test_probe_comparators_reports_ready_unavailable_and_incompatible(monkeypatch):
    monkeypatch.setattr(comparison.shutil, "which",
                        lambda name: "/usr/bin/pi" if name == "pi" else None)
    local_profile = {
        "pi": {
            "local_only": True,
            "endpoint": "http://127.0.0.1:11434/v1",
            "isolated_home": True,
        },
    }
    result = comparison.probe_comparators(
        ("pi", "opencode", "aider"),
        known_paths={"opencode": __file__},
        profiles=local_profile,
        version_probe=lambda path: "1.2.3",
    )
    assert result["pi"]["status"] == "READY"
    assert result["pi"]["compatible"] is True
    assert result["pi"]["version"] == "1.2.3"
    assert result["opencode"]["status"] == "BLOCKED_INCOMPATIBLE"
    assert result["opencode"]["available"] is True
    assert result["opencode"]["compatible"] is False
    assert result["aider"]["status"] == "BLOCKED_UNAVAILABLE"
    assert result["aider"]["available"] is False


def test_probe_comparators_refuses_personal_or_hosted_profiles():
    result = comparison.probe_comparators(
        ("pi", "opencode"),
        which=lambda name: f"/usr/bin/{name}",
        profiles={
            "pi": {"local_only": True, "isolated_home": True,
                   "personal_config": True,
                   "endpoint": "http://127.0.0.1:11434"},
            "opencode": {"local_only": True, "isolated_home": True,
                         "endpoint": "https://api.openai.com/v1"},
        },
        version_probe=lambda path: "",
    )
    assert result["pi"]["status"] == "BLOCKED_INCOMPATIBLE"
    assert "personal" in result["pi"]["reason"]
    assert result["opencode"]["status"] == "BLOCKED_INCOMPATIBLE"
    assert "hosted" in result["opencode"]["reason"]


def test_comparison_plan_is_seeded_and_declares_cold_warm_order():
    ids = [f"t{i}" for i in range(10)]
    first = comparison.comparison_plan(ids, seed=7, repetitions=3)
    second = comparison.comparison_plan(ids, seed=7, repetitions=3)
    other = comparison.comparison_plan(ids, seed=8, repetitions=3)
    assert first == second
    assert first["cold_warm_order"] == ["cold", "warm", "warm"]
    assert first["task_order"] != other["task_order"]
    assert sorted(first["task_order"]) == sorted(ids)
    assert first["context_budgets"] == [8192, 16384]
    assert first["task_order_sha256"] == comparison.sha256_json(
        first["task_order"])


def test_collect_local_environment_rejects_hosted_without_network(monkeypatch):
    calls = []

    def boom(url, timeout=3.0):
        calls.append(url)
        raise AssertionError("network must not be called")

    with pytest.raises(comparison.LocalOnlyViolation):
        comparison.collect_local_environment(
            "https://api.openai.com", fetcher=boom)
    assert calls == []


def test_collect_local_environment_parses_loopback_metadata():
    def fake(url, timeout=3.0):
        if url.endswith("/health"):
            return {"version": "2026.50.10", "all_models_loaded": [],
                    "telemetry": {"enabled": False}}
        if url.endswith("/system-info"):
            return {
                "OS Version": "TestOS",
                "Processor": "Test CPU",
                "Physical Memory": "32 GB",
                "devices": {
                    "cpu": {"cores": 6, "threads": 12, "name": "Test CPU"},
                    "amd_gpu": [{"name": "Test GPU", "vram_gb": 24.0}],
                    "nvidia_gpu": [],
                    "amd_npu": {"available": False},
                },
            }
        return {"data": [{
            "id": "model-a", "recipe": "llamacpp",
            "recipe_options": {"ctx_size": 32768},
            "context_length": 32768, "max_context_window": 65536,
            "size": 4.8, "labels": ["chat"],
        }]}

    env = comparison.collect_local_environment(
        "http://127.0.0.1:11434", fetcher=fake)
    assert env["server"]["status"] == "AVAILABLE"
    assert env["server"]["version"] == "2026.50.10"
    assert env["server"]["models"][0]["id"] == "model-a"
    assert env["hardware"]["cpu"]["logical_threads"] == 12
    assert env["hardware"]["gpus"]["amd"][0]["name"] == "Test GPU"


def test_write_manifest_writes_valid_json_atomically(tmp_path):
    manifest = _sample_manifest()
    out = tmp_path / "bench" / "manifest.json"
    written = comparison.write_manifest(out, manifest)
    assert written == out
    loaded = json.loads(out.read_text(encoding="utf-8"))
    assert loaded == manifest
    assert not out.with_name(f".{out.name}.tmp").exists()
    bad = dict(manifest)
    bad["schema_version"] = 99
    with pytest.raises(ValueError):
        comparison.write_manifest(tmp_path / "bad.json", bad)
