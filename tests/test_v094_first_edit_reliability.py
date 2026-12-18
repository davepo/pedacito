"""WP15: first-edit setup reliability and executable verification.

Deterministic fixtures cover:
* bounded setup-stage timings and a structured setup-budget failure;
* setup-failure vs edit-failure attribution;
* offline diagnostics and unavailable-model handling;
* first-edit verification detecting deleted existing behavior, redundant
  unreachable output and incorrect success claims;
* the runner executing pytest/python with the runtime interpreter from the
  resolved project root (never a PATH shim or bare console-script pytest).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import diagnostics, runner, setup_wizard  # noqa: E402
from pedacito.config import Config  # noqa: E402


@pytest.fixture(autouse=True)
def _offline_no_linter(monkeypatch):
    """Keep diagnostics checks deterministic and offline: no real linter."""
    monkeypatch.setattr(diagnostics, "_which_in", lambda *a, **k: "")
    monkeypatch.setattr(diagnostics, "_which", lambda *a, **k: "")


def _fake_hw(*, runtimes=(), running_servers=()):
    return setup_wizard.HardwareProbe(
        "linux", "x86_64", 16.0, None, "unknown", 100.0,
        tuple(runtimes), tuple(running_servers))


# ---------------------------------------------------------------------------
# Setup: bounded stage timings, cold setup budget, failure attribution
# ---------------------------------------------------------------------------

def test_setup_exposes_bounded_stage_timings_for_dry_run(monkeypatch):
    monkeypatch.setattr(setup_wizard, "probe_hardware",
                        lambda **k: _fake_hw(runtimes=("ollama",)))
    monkeypatch.setattr(setup_wizard.servers, "pull_model",
                        lambda *a, **k: {"ok": True, "dry_run": True,
                                         "argv": ["ollama", "pull", "m"]})
    monkeypatch.setattr(setup_wizard.servers, "serve_model",
                        lambda *a, **k: {"ok": True, "dry_run": True,
                                         "argv": ["ollama", "serve"]})
    monkeypatch.setattr(setup_wizard, "router_cache_status",
                        lambda: {"installed": False, "model": "m",
                                 "pre_cache_argv": []})

    res = setup_wizard.run_setup(
        dry_run=True, runtime="ollama", model="qwen2.5-coder:7b")

    assert res["ok"] is True and res["dry_run"] is True
    assert res["failure_kind"] == ""
    timings = res["timings"]
    assert isinstance(timings, dict)
    assert timings["total"] >= 0
    for stage in ("validate_runtime", "hardware_probe", "recommend_models",
                  "select", "plan", "router"):
        assert stage in timings, stage
        assert isinstance(timings[stage], (int, float))
        assert 0 <= timings[stage] <= timings["total"] + 1e-6
    details = res["stage_timings"]
    assert details["max_seconds"] is None
    for stage, info in details["stages"].items():
        assert info["bounded_seconds"] <= info["budget_seconds"] + 1e-9, stage
        assert info["seconds"] >= info["bounded_seconds"] - 1e-9
        assert isinstance(info["within_budget"], bool)
        assert info["status"] in ("ok", "error")


def test_cold_setup_budget_returns_structured_setup_failure(monkeypatch):
    called = []

    def never_reached(**kwargs):
        called.append(True)
        return _fake_hw()

    monkeypatch.setattr(setup_wizard, "probe_hardware", never_reached)
    # Expire the budget before the first probe even on coarse system clocks.
    monkeypatch.setattr(setup_wizard._SetupTimer, "elapsed", lambda self: 0.000002)

    res = setup_wizard.run_setup(dry_run=True, max_seconds=0.000001)

    assert res["ok"] is False
    assert res["failure_kind"] == "setup"
    assert res["failed_stage"] == "hardware_probe"
    assert res["status"] == "failed"
    assert "budget" in res["error"]
    assert not called
    assert res["failure"]["kind"] == "setup"
    assert res["failure"]["stage"] == "hardware_probe"
    assert res["timings"]["total"] <= 0.000001 + 1e-6


def test_setup_failure_is_distinguished_from_edit_failure(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n",
                                  encoding="utf-8")
    before = diagnostics.snapshot_existing_behavior(root)

    setup_failure = setup_wizard.run_setup(runtime="bogus")
    assert setup_failure["ok"] is False
    assert setup_failure["failure_kind"] == "setup"
    assert setup_failure["failed_stage"] == "validate_runtime"
    assert "timings" in setup_failure

    edit_failure = diagnostics.verify_first_edit(
        root, before=before, task="fix add", reply="Done. Fixed add.",
        changed_files=[], applied_edits=0, verification=None)
    assert edit_failure["ok"] is False
    assert edit_failure["failure_kind"] == "edit"

    # Setup failed even though the edit succeeded -> attributed to setup.
    only_setup = diagnostics.classify_first_edit_outcome(
        setup_failure, {"ok": True})
    assert only_setup["ok"] is False
    assert only_setup["failure_kind"] == "setup"
    assert only_setup["failed_stage"] == "validate_runtime"

    # Setup succeeded, edit failed -> attributed to edit.
    only_edit = diagnostics.classify_first_edit_outcome(
        {"ok": True}, edit_failure)
    assert only_edit["ok"] is False
    assert only_edit["failure_kind"] == "edit"
    assert only_edit["failed_stage"] == "claim"

    # Setup succeeded, edit claimed ok but verification failed -> edit.
    bad_verify = diagnostics.classify_first_edit_outcome(
        {"ok": True}, {"ok": True}, verification={"ran": True, "ok": False})
    assert bad_verify["failure_kind"] == "edit"
    assert bad_verify["failed_stage"] == "verification"

    both_ok = diagnostics.classify_first_edit_outcome(
        {"ok": True}, {"ok": True}, verification=True)
    assert both_ok["ok"] is True and both_ok["failure_kind"] == ""


def test_unavailable_model_is_reported_not_crashed(monkeypatch):
    from pedacito.llm import LLMError

    class _DeadClient:
        def __init__(self, cfg):
            self.cfg = cfg

        def check(self, warn=False):
            raise LLMError("connection refused")

        def warmup(self):
            raise AssertionError("warmup must not run after a failed check")

    monkeypatch.setattr(setup_wizard, "LLMClient", _DeadClient)
    cal, smoke = setup_wizard._calibrate_and_smoke(
        base_url="http://127.0.0.1:1/v1", model="m", vram_gb=8,
        tier="tiny", runtime="ollama", skip_smoke=False)
    assert cal["ok"] is False and cal["skipped"] is True
    assert "server not reachable" in cal["reason"]
    assert smoke["ok"] is False and smoke["skipped"] is True
    assert "server not reachable" in smoke["reason"]


def test_offline_diagnostics_run_and_quick_findings(tmp_path, monkeypatch):
    (tmp_path / "app.py").write_text("def f():\n    return 1\n",
                                     encoding="utf-8")
    ok, report = diagnostics.run(tmp_path, Config(), files=["app.py"])
    assert ok is True
    assert "No linter/type checker detected" in report
    assert diagnostics.quick_findings(tmp_path, ["app.py"])["app.py"] == []
    (tmp_path / "bad.py").write_text("def f(:\n    pass\n", encoding="utf-8")
    bad = diagnostics.quick_findings(tmp_path, ["bad.py"])["bad.py"]
    assert bad and "syntax error" in bad[0]


# ---------------------------------------------------------------------------
# First-edit behavior preservation and success-claim truthfulness
# ---------------------------------------------------------------------------

def _write_hello_project(root: Path, *, body: str = '    return ""\n') -> Path:
    root.mkdir(parents=True, exist_ok=True)
    hello = root / "hello.py"
    hello.write_text(
        '"""Small local greeting project."""\n\n\n'
        "def greet():\n"
        '    """Return a greeting to print."""\n' + body,
        encoding="utf-8")
    return hello


def test_broken_overwrite_deleting_existing_symbol_is_detected(tmp_path):
    root = tmp_path / "proj"
    hello = _write_hello_project(root)
    before = diagnostics.snapshot_existing_behavior(root)
    old_symbols = before["files"]["hello.py"]["symbols"]
    assert "function:greet" in old_symbols

    # R13 broken overwrite: the existing greet() behavior disappears.
    hello.write_text(
        "import hello\n\nif __name__ == '__main__':\n"
        "    print(hello.greet())\n", encoding="utf-8")
    task = ("Make this small local project print a greeting and prove it "
            "works without paying for a hosted model.")

    deleted = diagnostics.deleted_existing_behavior(before, root, task=task)
    assert any(item["file"] == "hello.py"
               and item["symbol"] == "greet"
               and item["kind"] == "function" for item in deleted)
    assert diagnostics.behavior_findings(deleted)

    verdict = diagnostics.verify_first_edit(
        root, before=before, task=task, reply="done",
        changed_files=["hello.py"], verification=True)
    assert verdict["ok"] is False
    assert verdict["failure_kind"] == "edit"
    assert verdict["failed_stage"] == "behavior_deleted"
    assert verdict["deleted_behavior"]
    assert "greet" in " ".join(verdict["violations"])


def test_rewrite_that_retains_existing_symbol_is_valid(tmp_path):
    root = tmp_path / "proj"
    hello = _write_hello_project(root)
    before = diagnostics.snapshot_existing_behavior(root)
    hello.write_text(
        '"""Small local greeting project."""\n\n\n'
        "def greet():\n"
        '    """Return a greeting to print."""\n'
        '    return "Hello, world!"\n', encoding="utf-8")
    verdict = diagnostics.verify_first_edit(
        root, before=before,
        task="Make greet return an English greeting.",
        reply="Done. greet() now returns a greeting.",
        changed_files=["hello.py"], verification={"ran": True, "ok": True})
    assert verdict["ok"] is True
    assert verdict["deleted"] == []
    assert verdict["claim_findings"] == []


def test_intentional_deletion_named_in_task_is_allowed(tmp_path):
    root = tmp_path / "proj"
    hello = _write_hello_project(root)
    before = diagnostics.snapshot_existing_behavior(root)
    hello.write_text("VALUE = 1\n", encoding="utf-8")
    allowed = diagnostics.verify_first_edit(
        root, before=before, task="delete greet from hello.py",
        reply="Done.", changed_files=["hello.py"], verification=True)
    assert allowed["ok"] is True
    assert allowed["deleted"] == []
    # A generic rewrite instruction is not blanket permission to delete.
    rewrite = diagnostics.verify_first_edit(
        root, before=before, task="rewrite hello.py",
        reply="Done.", changed_files=["hello.py"], verification=True)
    assert rewrite["ok"] is False
    assert any(item["symbol"] == "greet"
               for item in rewrite["deleted"])


def test_incorrect_success_claims_are_flagged(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    calc = root / "calc.py"
    calc.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    before = diagnostics.snapshot_existing_behavior(root)

    # Honest no-op text is not a success claim.
    assert diagnostics.incorrect_success_claims(
        "No files were changed.", changed_files=[], applied_edits=0) == []

    # Zero edit but the reply claims success.
    zero = diagnostics.verify_first_edit(
        root, before=before, task="fix add",
        reply="Done. Fixed add(a, b) and tests pass.",
        changed_files=[], applied_edits=0, verification=None)
    assert zero["ok"] is False
    assert zero["failed_stage"] == "claim"
    assert any("without any applied edit" in item
               for item in zero["claim_findings"])

    # Edit applied, but the reply claims tests pass while verification fails.
    calc.write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
    wrong = diagnostics.verify_first_edit(
        root, before=before, task="fix add",
        reply="Fixed calc.py so add returns a+b. test_calc.py passed.",
        changed_files=["calc.py"], verification={"ran": True, "ok": False})
    assert wrong["ok"] is False
    assert wrong["failure_kind"] == "edit"
    assert any("verification failed" in item
               for item in wrong["claim_findings"])
    assert "independent verification failed" in wrong["violations"]

    # Claiming tests passed with no verification evidence is also flagged.
    no_evidence = diagnostics.verify_first_edit(
        root, before=before, task="fix add",
        reply="Fixed calc.py and all tests pass.",
        changed_files=["calc.py"], verification=None)
    assert no_evidence["ok"] is False
    assert any("without independent verification evidence" in item
               for item in no_evidence["claim_findings"])

    # Correct edit with passing independent verification is accepted.
    calc.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    good = diagnostics.verify_first_edit(
        root, before=before, task="fix add",
        reply="Fixed calc.py so add returns a+b. test_calc.py passed.",
        changed_files=["calc.py"], verification={"ran": True, "ok": True})
    assert good["ok"] is True
    assert good["failure_kind"] == ""


def test_redundant_unreachable_output_is_detected(tmp_path):
    # R05 trial 07: a valid first return plus a leftover unreachable return.
    calc = tmp_path / "calc.py"
    calc.write_text(
        "def add(a, b):\n    return a + b\n    return a - b\n",
        encoding="utf-8")
    found = diagnostics.quick_findings(tmp_path, ["calc.py"])["calc.py"]
    assert any("unreachable statement after return" in item
               and item.startswith("calc.py:3:") for item in found)

    # Baseline diff only reports the unreachable line an edit introduced.
    baseline = diagnostics.quick_findings(tmp_path, ["calc.py"])
    calc.write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8")
    fixed = diagnostics.quick_findings(tmp_path, ["calc.py"])
    assert diagnostics.new_findings(baseline, fixed) == {}

    # A valid edit to a clean file is not reported as unreachable.
    clean = tmp_path / "clean.py"
    clean.write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
    assert diagnostics.quick_findings(tmp_path, ["clean.py"])["clean.py"] == []


# ---------------------------------------------------------------------------
# Runner: runtime interpreter + project-root execution
# ---------------------------------------------------------------------------

def _write_failing_shim(path: Path, marker: str, code: int = 99) -> None:
    if os.name == "nt":
        path = path.with_suffix(".cmd")
        path.write_text(f"@echo off\r\necho {marker}\r\nexit /b {code}\r\n",
                        encoding="utf-8")
    else:
        path.write_text(f"#!/bin/sh\necho {marker}\nexit {code}\n",
                        encoding="utf-8")
        path.chmod(path.stat().st_mode | 0o111)


def test_runner_uses_runtime_interpreter_and_project_root(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "hello.py").write_text(
        'def greet():\n    return "Hello, world!"\n', encoding="utf-8")
    (root / "tests" / "test_greet.py").write_text(
        "import os\n"
        "from hello import greet\n\n\n"
        "def test_greet_from_project_root():\n"
        "    assert greet() == 'Hello, world!'\n"
        "    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n"
        "    assert os.path.samefile(os.getcwd(), root)\n",
        encoding="utf-8")

    # A misleading PATH: bare pytest/python shims must NOT be what runs.
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    _write_failing_shim(bindir / "pytest", "WRONG_PYTEST")
    _write_failing_shim(bindir / "python", "WRONG_PYTHON")
    _write_failing_shim(bindir / "python3", "WRONG_PYTHON")
    monkeypatch.setenv(
        "PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))

    targets = runner.detect_runnable_targets(root)
    test_target = next(c for c in targets["commands"] if c["kind"] == "test")
    assert test_target["argv"][0] == sys.executable
    assert test_target["argv"][1:3] == ["-m", "pytest"]

    # Bare string command (the R13 runner-observation path) is normalized.
    res = runner.run_project_command(root, "pytest -q")
    assert res["ok"] is True, res
    assert res["cwd"] == str(root.resolve())
    assert res["project_root"] == str(root.resolve())
    assert res["root"] == str(root.resolve())
    assert res["argv"][:3] == [sys.executable, "-m", "pytest"]
    assert res["interpreter"] == sys.executable
    assert res["python"] == sys.executable
    assert "WRONG_PYTEST" not in res["stdout"]

    # Detected target dict executes the same way.
    res2 = runner.run_project_command(root, test_target)
    assert res2["ok"] is True, res2
    assert res2["cwd"] == str(root.resolve())

    # Bare `python -c` also uses the runtime interpreter from the project root.
    probe = runner.run_project_command(
        root, ["python", "-c",
               "import os, hello; print(hello.greet()); print(os.getcwd())"])
    assert probe["ok"] is True, probe
    assert probe["argv"][0] == sys.executable
    assert probe["argv"][1:3] == ["-c", "import os, hello; print(hello.greet()); print(os.getcwd())"]
    assert "Hello, world!" in probe["stdout"]
    assert str(root.resolve()) in probe["stdout"]

    # Failure results carry the same execution metadata.
    bad = runner.run_project_command(
        root, [sys.executable, "-c", "import sys; sys.exit(3)"])
    assert bad["ok"] is False
    assert bad["cwd"] == str(root.resolve())
    assert bad["project_root"] == str(root.resolve())
    assert bad["interpreter"] == sys.executable

    contract = runner.execution_contract(root)
    assert contract["cwd"] == str(root.resolve())
    assert contract["project_root"] == str(root.resolve())
    assert contract["python"] == sys.executable
    assert contract["pytest_argv"] == [sys.executable, "-m", "pytest", "-q"]
    assert json.dumps(contract)
