"""WP-4201B: Continuous quality gate CI baseline tests.

Fast deterministic tests covering:
- perf_budget.json schema validation (valid + invalid cases)
- prompt-bloat guard pass + synthetic bloat fail
- dead-code AST reachability sweep pass + synthetic dead function fail + allowlist bypass
- scripts/quality_gate.py CLI exit codes, --json, and --multiplier scaling
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import quality_gate  # noqa: E402
from pedacito import prompts  # noqa: E402


# ------------------------------------------------------- perf_budget.json schema
def test_perf_budget_schema_is_valid():
    data = quality_gate.load_perf_budget(REPO_ROOT / "perf_budget.json")
    assert data["schema_version"] == 1
    budgets = data["budgets"]
    assert budgets["cold_import_pedacito_ms"]["max_ms"] == 250
    assert budgets["cold_import_pedacito_ms"]["median_of"] == 5
    assert budgets["cold_import_cli_ms"]["max_ms"] == 300
    assert budgets["cold_import_cli_ms"]["median_of"] == 5
    assert budgets["index_fixture_50_files_ms"]["max_ms"] == 750
    assert budgets["index_fixture_50_files_ms"]["median_of"] == 3
    assert budgets["gui_api_state_poll_ms"]["max_ms"] == 40
    assert budgets["gui_api_state_poll_ms"]["median_of"] == 5
    assert budgets["lean_prompt_max_tokens"]["max_tokens"] == 1450
    assert budgets["standard_gather_prompt_max_tokens"]["max_tokens"] == 3600


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"schema_version": 2, "budgets": {}},
        {"schema_version": 1, "budgets": {"cold_import_pedacito_ms": {"max_ms": 900, "median_of": 5}}},
        {
            "schema_version": 1,
            "budgets": {
                "cold_import_pedacito_ms": {"max_ms": 0, "median_of": 5},
                "cold_import_cli_ms": {"max_ms": 300, "median_of": 5},
                "index_fixture_50_files_ms": {"max_ms": 600, "median_of": 3},
                "gui_api_state_poll_ms": {"max_ms": 40, "median_of": 5},
                "lean_prompt_max_tokens": {"max_tokens": 1450},
                "standard_gather_prompt_max_tokens": {"max_tokens": 3600},
            },
        },
        {
            "schema_version": 1,
            "budgets": {
                "cold_import_pedacito_ms": {"max_ms": 250, "median_of": 5},
                "cold_import_cli_ms": {"max_ms": 300, "median_of": 5},
                "index_fixture_50_files_ms": {"max_ms": 600, "median_of": 3},
                "gui_api_state_poll_ms": {"max_ms": 40, "median_of": 5},
                "lean_prompt_max_tokens": {"max_tokens": -1},
                "standard_gather_prompt_max_tokens": {"max_tokens": 3600},
            },
        },
    ],
)
def test_perf_budget_schema_rejects_invalid_configs(tmp_path, bad_payload):
    bad_file = tmp_path / "perf_budget.json"
    bad_file.write_text(json.dumps(bad_payload), encoding="utf-8")
    with pytest.raises(ValueError):
        quality_gate.load_perf_budget(bad_file)


# ----------------------------------------------------------- prompt bloat guard
def test_prompt_bloat_passes_on_current_repo():
    res = quality_gate.check_prompt_bloat(REPO_ROOT, REPO_ROOT / "perf_budget.json")
    assert res["ok"] is True
    assert res["checks"]["lean_twophase"]["ok"] is True
    assert res["checks"]["lean_interleaved"]["ok"] is True
    assert res["checks"]["standard_gather"]["ok"] is True
    assert res["checks"]["lean_twophase"]["tokens"] <= 1450
    assert res["checks"]["lean_interleaved"]["tokens"] <= 1450
    assert res["checks"]["standard_gather"]["tokens"] <= 3600


def test_prompt_bloat_fails_on_synthetic_lean_bloat(monkeypatch):
    monkeypatch.setattr(
        prompts,
        "lean_gather_system",
        lambda _cfg: "bloated directive " * 1200,
    )
    res = quality_gate.check_prompt_bloat(REPO_ROOT, REPO_ROOT / "perf_budget.json")
    assert res["ok"] is False
    assert res["checks"]["lean_twophase"]["ok"] is False
    assert res["checks"]["lean_interleaved"]["ok"] is True
    assert res["checks"]["standard_gather"]["ok"] is True


def test_prompt_bloat_fails_on_synthetic_standard_bloat(monkeypatch):
    monkeypatch.setattr(
        prompts,
        "gather_system",
        lambda _cfg, _base, _help: "bloated standard rule " * 2500,
    )
    res = quality_gate.check_prompt_bloat(REPO_ROOT, REPO_ROOT / "perf_budget.json")
    assert res["ok"] is False
    assert res["checks"]["standard_gather"]["ok"] is False
    assert res["checks"]["lean_twophase"]["ok"] is True


# ---------------------------------------------------- dead-code reachability sweep
def test_dead_code_sweep_passes_on_current_repo():
    res = quality_gate.check_dead_code(
        REPO_ROOT,
        REPO_ROOT / "scripts" / "dead_code_allowlist.json",
        use_vulture=False,
    )
    assert res["ok"] is True, res
    assert res["unreachable_modules"] == []
    assert res["unreachable_symbols"] == []
    assert res["scanned_files"] > 50


def _write_synthetic_pkg(
    tmp_path: Path,
    *,
    extra_cli_body: str = "",
    extra_module: tuple[str, str] | None = None,
    allow_modules: dict[str, str] | None = None,
    allow_symbols: dict[str, str] | None = None,
) -> tuple[Path, Path]:
    pkg = tmp_path / "pedacito"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text('"""Synthetic package."""\n', encoding="utf-8")
    (pkg / "helper.py").write_text(
        "def active_helper() -> int:\n    return 7\n",
        encoding="utf-8",
    )
    cli_src = (
        "from .helper import active_helper\n\n"
        "def main() -> int:\n"
        "    return active_helper()\n\n"
        + extra_cli_body
    )
    (pkg / "cli.py").write_text(cli_src, encoding="utf-8")
    if extra_module is not None:
        mod_name, mod_src = extra_module
        (pkg / mod_name).write_text(mod_src, encoding="utf-8")

    allow_file = tmp_path / "dead_code_allowlist.json"
    allow_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "modules": allow_modules or {},
                "symbols": allow_symbols or {},
            }
        ),
        encoding="utf-8",
    )
    return tmp_path, allow_file


def test_dead_code_catches_synthetic_dead_function_and_allowlist_bypasses(tmp_path):
    dead_code = (
        "\ndef _synthetic_dead_fn() -> int:\n"
        "    return 42\n"
    )
    root, allow_file = _write_synthetic_pkg(tmp_path, extra_cli_body=dead_code)
    res_fail = quality_gate.check_dead_code(root, allow_file, use_vulture=False)
    assert res_fail["ok"] is False
    assert [s["symbol"] for s in res_fail["unreachable_symbols"]] == [
        "pedacito/cli.py::_synthetic_dead_fn"
    ]

    # Adding the symbol to the allowlist bypasses the failure cleanly.
    allow_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "modules": {},
                "symbols": {
                    "pedacito/cli.py::_synthetic_dead_fn": "synthetic test allowlist",
                },
            }
        ),
        encoding="utf-8",
    )
    res_pass = quality_gate.check_dead_code(root, allow_file, use_vulture=False)
    assert res_pass["ok"] is True
    assert res_pass["unreachable_symbols"] == []


def test_dead_code_catches_dead_cycle_and_unreachable_module(tmp_path):
    cycle_code = (
        "\ndef _dead_a() -> int:\n"
        "    return _dead_b()\n\n"
        "def _dead_b() -> int:\n"
        "    return _dead_a()\n"
    )
    root, allow_file = _write_synthetic_pkg(
        tmp_path,
        extra_cli_body=cycle_code,
        extra_module=("orphan.py", "def unused_mod_fn():\n    return 1\n"),
    )
    res = quality_gate.check_dead_code(root, allow_file, use_vulture=False)
    assert res["ok"] is False
    assert [m["module"] for m in res["unreachable_modules"]] == ["pedacito.orphan"]
    assert {s["symbol"] for s in res["unreachable_symbols"]} >= {
        "pedacito/cli.py::_dead_a",
        "pedacito/cli.py::_dead_b",
    }


# --------------------------------------------------------- CLI & CI integration
def test_quality_gate_cli_exit_codes_and_json(monkeypatch, capsys):
    rc = quality_gate.main(["--dead-code", "--prompt-bloat", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert set(out["gates"]) == {"dead_code", "prompt_bloat"}

    # Regression forces exit code 1.
    monkeypatch.setattr(
        quality_gate,
        "check_prompt_bloat",
        lambda *_a, **_kw: {"ok": False, "checks": {"lean_twophase": {"tokens": 9999, "max_tokens": 1450, "ok": False}}},
    )
    rc_fail = quality_gate.main(["--prompt-bloat", "--json"])
    assert rc_fail == 1
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail["ok"] is False


@pytest.mark.slow
def test_quality_gate_subprocess_cli_exits_zero():
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "quality_gate.py"),
            "--dead-code",
            "--prompt-bloat",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True


def test_perf_multiplier_scales_ceilings_and_rejects_nonpositive(monkeypatch):
    with pytest.raises(ValueError):
        quality_gate.check_perf(REPO_ROOT, REPO_ROOT / "perf_budget.json", multiplier=0)

    monkeypatch.setattr(quality_gate, "_measure_cold_import_ms", lambda _r, _n: (300.0, [300.0]))
    monkeypatch.setattr(quality_gate, "_measure_cold_import_cli_ms", lambda _r, _n: (50.0, [50.0]))
    monkeypatch.setattr(quality_gate, "_measure_index_fixture_ms", lambda _n: (200.0, [200.0]))
    monkeypatch.setattr(quality_gate, "_measure_gui_api_state_ms", lambda _n: (2.0, [2.0]))
    monkeypatch.setattr(quality_gate, "_measure_session_store_query_ms", lambda _n: (20.0, [20.0]))
    monkeypatch.setattr(quality_gate, "_measure_read_batch_overhead_ms", lambda _n: (2.0, [2.0], 3.0, [3.0]))

    res_1x = quality_gate.check_perf(REPO_ROOT, REPO_ROOT / "perf_budget.json", multiplier=1.0)
    assert res_1x["ok"] is False
    assert res_1x["metrics"]["cold_import_pedacito_ms"]["ok"] is False
    assert res_1x["metrics"]["cold_import_pedacito_ms"]["scaled_max_ms"] == 250.0

    res_2x = quality_gate.check_perf(REPO_ROOT, REPO_ROOT / "perf_budget.json", multiplier=2.0)
    assert res_2x["ok"] is True
    assert res_2x["metrics"]["cold_import_pedacito_ms"]["ok"] is True
    assert res_2x["metrics"]["cold_import_pedacito_ms"]["scaled_max_ms"] == 500.0


def test_ci_workflow_wires_quality_gates_job():
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "quality-gates:" in ci_text
    assert "python scripts/quality_gate.py --all --multiplier 2.0" in ci_text
