"""WP-7002: the open small-model leaderboard standard and `bench submit`.

The tests exercise the pure entry builder, validation, all four external
adapter families, redacted atomic export, the comparison table, the CLI wiring
and the optional reproducible container definition. Nothing touches a model,
a GPU or the network.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import benchmarks, leaderboard  # noqa: E402
from pedacito.cli import build_parser, main  # noqa: E402


def _row(*, ok=True, tokens=1000, prompt=100, cached=25, seconds=10.0,
         repairs=0, generation_rc=0):
    return {
        "rubric": {"ok": ok, "passed": 10 if ok else 7, "total": 10},
        "model_tests": {"ok": ok, "ran": True},
        "stats": {"total_tokens": tokens, "prompt_tokens": prompt,
                  "cached_tokens": cached},
        "duration": seconds,
        "repair_rounds": repairs,
        "generation_rc": generation_rc,
    }


def _entry(**overrides):
    payload = leaderboard.build_submission(
        [_row(), _row()], model_id="qwen2.5-coder:7b", quantization="q4_k_m",
        gpu_name="RTX 3060", vram_gb=12.0)
    data = payload.to_dict()
    data.update(overrides)
    return data


# --------------------------------------------------------------- entry builder

def test_build_submission_aggregates_metrics():
    entry = leaderboard.build_submission(
        [_row(), _row(ok=False, tokens=500, seconds=5.0)],
        model_id="qwen2.5-coder:7b", quantization="q4_k_m",
        gpu_name="RTX 3060", vram_gb=12.0,
        harness="pedacito", harness_version="0.7.0")
    assert entry.schema_version == leaderboard.LEADERBOARD_SCHEMA_VERSION
    assert entry.tasks_total == 2 and entry.tasks_passed == 1
    assert entry.pass_at_1 == 0.5
    assert entry.first_apply_clean == 0.5
    assert entry.tokens_per_solved == 1500.0
    assert entry.wall_clock_s == 15.0
    assert entry.kv_cache_hit_pct == pytest.approx(25.0)
    # DF-034: --vram-gb records GPU capacity, not the measured peak.
    assert entry.vram_gb == 12.0
    assert entry.peak_vram_gb == 0.0
    assert entry.recorded_at.endswith("Z")
    assert len(entry.provenance_sha256) == 64


def test_provenance_is_deterministic_and_metric_sensitive():
    first = leaderboard.build_submission([_row()], model_id="m")
    second = leaderboard.build_submission([_row()], model_id="m")
    changed = leaderboard.build_submission([_row(tokens=2000)], model_id="m")
    assert first.provenance_sha256 == second.provenance_sha256
    assert first.provenance_sha256 != changed.provenance_sha256


def test_empty_results_are_valid_but_zero():
    entry = leaderboard.build_submission([], model_id="m")
    assert entry.tasks_total == 0 and entry.tasks_passed == 0
    assert entry.pass_at_1 == 0.0 and entry.tokens_per_solved == 0.0
    ok, errors = leaderboard.validate_submission(entry.to_dict())
    assert ok, errors


def test_benchmark_result_exposes_leaderboard_defaults():
    fields = benchmarks.BenchmarkResult.__dataclass_fields__
    for name in ("first_apply_clean", "kv_cache_hit_pct", "peak_vram_gb"):
        assert fields[name].default == 0.0


# ----------------------------------------------------------------- validation

def test_validate_submission_accepts_a_built_entry():
    ok, errors = leaderboard.validate_submission(_entry())
    assert ok, errors


@pytest.mark.parametrize("change", [
    {"schema_version": 99},
    {"harness": ""},
    {"pass_at_1": 1.5},
    {"first_apply_clean": -0.1},
    {"kv_cache_hit_pct": 101.0},
    {"tokens_per_solved": -1},
    {"tasks_total": 2, "tasks_passed": 3},
    {"recorded_at": "not-a-date"},
    {"provenance_sha256": "ABC"},
])
def test_validate_submission_reports_bad_fields(change):
    payload = _entry()
    payload.update(change)
    ok, errors = leaderboard.validate_submission(payload)
    assert not ok and errors


def test_validate_submission_rejects_non_object():
    ok, errors = leaderboard.validate_submission([])  # type: ignore[arg-type]
    assert not ok and errors


# ------------------------------------------------------------ external imports

def test_import_aider_report(tmp_path):
    path = tmp_path / "aider.json"
    path.write_text(json.dumps({
        "model": "aider-model", "aider_version": "0.70.0",
        "tests_outcomes": [True, True, True, False],
        "pass_rate_1": 0.75, "duration": 120, "total_tokens": 4000,
        "gpu_name": "RTX 3060",
    }), encoding="utf-8")
    entry = leaderboard.import_external_report("aider", path)
    assert entry.harness == "aider"
    assert entry.model_id == "aider-model"
    assert entry.harness_version == "0.70.0"
    assert entry.tasks_total == 4 and entry.tasks_passed == 3
    assert entry.pass_at_1 == 0.75
    assert entry.wall_clock_s == 120.0
    assert entry.tokens_per_solved == pytest.approx(4000 / 3)


def test_import_opencode_report(tmp_path):
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps({
        "model": "opencode-model",
        "results": [{"passed": True, "tokens": 100},
                    {"passed": False, "tokens": 100}],
        "duration": 5,
    }), encoding="utf-8")
    entry = leaderboard.import_external_report("opencode", path)
    assert entry.harness == "opencode"
    assert entry.tasks_total == 2 and entry.tasks_passed == 1
    assert entry.pass_at_1 == 0.5


def test_import_claude_code_report(tmp_path):
    path = tmp_path / "claude.json"
    path.write_text(json.dumps({
        "model_id": "claude-code-model", "claude_code_version": "2.0",
        "tests_total": 10, "tests_passed": 8,
        "duration": 50, "total_tokens": 800,
    }), encoding="utf-8")
    entry = leaderboard.import_external_report("claude-code", path)
    assert entry.harness == "claude-code"
    assert entry.tasks_total == 10 and entry.tasks_passed == 8
    assert entry.pass_at_1 == 0.8


def test_import_generic_entry_round_trips(tmp_path):
    built = leaderboard.build_submission([_row()], model_id="generic-model",
                                         harness="generic")
    path = tmp_path / "generic.json"
    path.write_text(json.dumps(built.to_dict()), encoding="utf-8")
    entry = leaderboard.import_external_report("generic", path)
    assert entry == built


def test_import_rejects_unknown_harness_and_missing_model(tmp_path):
    path = tmp_path / "report.json"
    path.write_text(json.dumps({"results": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown harness"):
        leaderboard.import_external_report("nope", path)
    with pytest.raises(ValueError, match="does not name its model"):
        leaderboard.import_external_report("aider", path)


# --------------------------------------------------------------- export safety

def test_write_submission_is_atomic_and_redacts(tmp_path):
    entry = leaderboard.build_submission(
        [_row()], model_id="sk-" + "a" * 48, gpu_name="RTX 3060")
    out = tmp_path / "nested" / "submission.json"
    written = leaderboard.write_submission(entry, out)
    assert written == out and out.is_file()
    text = out.read_text(encoding="utf-8")
    assert "sk-" + "a" * 48 not in text
    payload = json.loads(text)
    ok, errors = leaderboard.validate_submission(payload)
    assert ok, errors
    assert not list(tmp_path.glob("**/*.tmp"))


def test_write_submission_refuses_a_surviving_secret(tmp_path, monkeypatch):
    entry = leaderboard.build_submission(
        [_row()], model_id="AKIAIOSFODNN7EXAMPLE")
    monkeypatch.setattr(leaderboard.safety, "redact", lambda text: text)
    out = tmp_path / "submission.json"
    with pytest.raises(ValueError, match="Refusing to write"):
        leaderboard.write_submission(entry, out)
    assert not out.exists()


def test_write_submission_redacts_unquoted_and_prose_secrets(tmp_path):
    """BUG-01: `bench submit` redacts unquoted `password=...` and prose."""
    entry = leaderboard.build_submission(
        [_row()], model_id="qwen3-8b",
        gpu_name="RTX 4090 password=mySuperSecretValue99")
    out = tmp_path / "submission.json"
    written = leaderboard.write_submission(entry, out)
    text = written.read_text(encoding="utf-8")
    assert "mySuperSecretValue99" not in text
    assert "[REDACTED]" in text

    prose = leaderboard.build_submission(
        [_row()], model_id="qwen3-8b",
        gpu_name="Confirm the password is mySuperSecretValue99.")
    out2 = tmp_path / "submission2.json"
    written2 = leaderboard.write_submission(prose, out2)
    text2 = written2.read_text(encoding="utf-8")
    assert "mySuperSecretValue99" not in text2
    assert "[REDACTED]" in text2


def test_render_leaderboard_table_sorts_and_escapes(tmp_path):
    fast = leaderboard.build_submission([_row()], model_id="fast|model")
    slow = leaderboard.build_submission([_row(ok=False)], model_id="slow")
    table = leaderboard.render_leaderboard_table([slow, fast])
    lines = table.splitlines()
    assert "| Model |" in lines[0]
    assert "fast\\|model" in table
    assert table.index("fast\\|model") < table.index("slow")
    assert leaderboard.render_leaderboard_table([]) == "No leaderboard entries."


# -------------------------------------------------------------------- CLI wiring

def test_parser_keeps_legacy_bench_and_adds_submit():
    parser = build_parser()
    legacy = parser.parse_args(["bench", "all", "--json", "--strict"])
    assert legacy.benchmark == "all" and legacy.json and legacy.strict
    submit = parser.parse_args([
        "bench", "submit", "--from-run", "run.json", "--out", "out.json",
        "--table", "--model-id", "m", "--gpu-name", "RTX", "--vram-gb", "12",
        "--quantization", "q4", "--harness-version", "1",
        "--benchmark-suite", "pedacito-core"])
    assert submit.benchmark == "submit"
    assert submit.from_run == "run.json" and submit.out == "out.json"
    assert submit.table and submit.model_id == "m"
    assert submit.gpu_name == "RTX" and submit.vram_gb == 12


def test_cli_submit_from_run_writes_and_prints_json(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    run = tmp_path / "run.json"
    run.write_text(json.dumps({"model": "cli-model",
                               "results": [_row(), _row()]}),
                   encoding="utf-8")
    out = tmp_path / "submission.json"
    code = main(["bench", "submit", "--from-run", str(run),
                 "--out", str(out), "--json"])
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["model_id"] == "cli-model"
    assert out.is_file() and json.loads(out.read_text(encoding="utf-8"))


def test_cli_submit_import_table(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    report = tmp_path / "aider.json"
    report.write_text(json.dumps({
        "model": "aider-model",
        "tests_outcomes": [True, False],
        "duration": 10,
    }), encoding="utf-8")
    code = main(["bench", "submit", "--import-harness", "aider",
                 str(report), "--table"])
    assert code == 0
    assert "| Model |" in capsys.readouterr().out


def test_cli_submit_rejects_missing_input_and_bad_harness(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["bench", "submit"]) == 2
    assert main(["bench", "submit", "--from-run", "missing.json"]) == 2
    report = tmp_path / "report.json"
    report.write_text("{}", encoding="utf-8")
    assert main(["bench", "submit", "--import-harness", "unknown",
                 str(report)]) == 2


def test_cli_submit_refuses_surviving_secret(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(leaderboard.safety, "redact", lambda text: text)
    run = tmp_path / "run.json"
    run.write_text(json.dumps({
        "model": "AKIAIOSFODNN7EXAMPLE",
        "results": [_row()],
    }), encoding="utf-8")
    out = tmp_path / "submission.json"
    assert main(["bench", "submit", "--from-run", str(run),
                 "--out", str(out)]) == 2
    assert not out.exists()
    assert "Refusing" in capsys.readouterr().err


def test_cli_submit_json_and_table_redact_stdout(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    secret = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
    run = tmp_path / "run.json"
    run.write_text(json.dumps({
        "model": "qwen3-8b",
        "gpu_name": f"RTX 4090 {secret}",
        "results": [_row()],
    }), encoding="utf-8")
    out = tmp_path / "submission.json"
    assert main(["bench", "submit", "--from-run", str(run),
                 "--out", str(out), "--json"]) == 0
    stdout_json = capsys.readouterr().out
    assert secret not in stdout_json
    assert secret not in out.read_text(encoding="utf-8")

    assert main(["bench", "submit", "--from-run", str(run), "--table"]) == 0
    assert secret not in capsys.readouterr().out

    assert main(["bench", "submit", "--from-run", str(run),
                 "--table", "--json"]) == 0
    assert secret not in capsys.readouterr().out


# ------------------------------------------------------------------ container

def test_container_definition_exists_outside_the_package():
    root = Path(__file__).resolve().parents[1]
    container = root / "bench_container"
    dockerfile = (container / "Dockerfile").read_text(encoding="utf-8")
    entrypoint = (container / "entrypoint.py").read_text(encoding="utf-8")
    readme = (container / "README.md").read_text(encoding="utf-8")
    assert "python:3.11" in dockerfile
    assert "bench_container/entrypoint.py" in dockerfile
    assert "shell=False" in entrypoint
    assert "safety.child_env" in entrypoint
    assert "timeout=timeout" in entrypoint
    assert "docker build" in readme
    assert not (root / "pedacito" / "bench_container").exists()


# ------------------------------------------------------- BOM tolerance (BUG-03)

def _bom(payload) -> bytes:
    return b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8")


def test_import_external_report_accepts_utf8_bom(tmp_path):
    path = tmp_path / "aider-bom.json"
    path.write_bytes(_bom({
        "model": "bom-model", "tests_outcomes": [True, False],
        "duration": 10,
    }))

    entry = leaderboard.import_external_report("aider", path)

    assert entry.model_id == "bom-model"
    assert entry.tasks_total == 2 and entry.tasks_passed == 1


def test_cli_submit_from_run_accepts_utf8_bom(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run = tmp_path / "run-bom.json"
    run.write_bytes(_bom({"model": "bom-cli-model",
                          "results": [_row(), _row()]}))
    out = tmp_path / "submission.json"

    assert main(["bench", "submit", "--from-run", str(run),
                 "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["model_id"] \
        == "bom-cli-model"


def test_cli_submit_import_harness_accepts_utf8_bom(tmp_path, monkeypatch,
                                                    capsys):
    monkeypatch.chdir(tmp_path)
    report = tmp_path / "aider-bom.json"
    report.write_bytes(_bom({
        "model": "bom-aider", "tests_outcomes": [True, False],
        "duration": 10,
    }))

    assert main(["bench", "submit", "--import-harness", "aider",
                 str(report), "--table"]) == 0
    out = capsys.readouterr().out
    assert "| Model |" in out
    assert "bom-aider" in out
