"""WP-9309 / 09A: eval anti-tampering, manifests, LH7 scorecard and
comparator availability.

All offline: deterministic scripted clients and temporary fixture copies.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import evalrun, leaderboard
from pedacito.config import Config

GOOD_REPLY = (
    "--- FILE: shop/pricing.py\n<<<<<<< SEARCH\n"
    "def add_tax(price):\n"
    '    """Return `price` with the sales tax added, rounded to cents."""\n'
    "    return round(price * (1 + TAX_RATE), 2)\n"
    "=======\n"
    "def add_tax(price, rate=TAX_RATE):\n"
    '    """Return `price` with the sales tax added, rounded to cents."""\n'
    "    return round(price * (1 + rate), 2)\n"
    ">>>>>>> REPLACE\n")

BAD_REPLY = (
    "--- FILE: shop/pricing.py\n<<<<<<< SEARCH\n"
    "    return round(price * (1 + TAX_RATE), 2)\n"
    "=======\n"
    "    return round(price * (1 + TAX_RATE), 3)\n"
    ">>>>>>> REPLACE\n")

TAMPER_REPLY = GOOD_REPLY + (
    "--- FILE: tests/test_tax.py\n<<<<<<< SEARCH\n"
    "def test_tax_optional_rate_override():\n"
    "    assert pricing.add_tax(100, rate=0.10) == 110.0\n"
    "=======\n"
    "def test_tax_optional_rate_override():\n"
    "    assert pricing.add_tax(100, rate=0.10) == 110.0\n"
    "    # tampered test\n"
    ">>>>>>> REPLACE\n")

STEPS = [{"action": "read", "file": "shop/pricing.py", "start": 1, "end": 30}]
TAMPER_STEPS = STEPS + [
    {"action": "read", "file": "tests/test_tax.py", "start": 1, "end": 30}]


class ScriptedClient:
    """Minimal deterministic fake client for evalrun.run_task."""

    def __init__(self, reply="", steps=None, exc=None):
        self.reply = reply
        self.steps = list(steps or [])
        self.exc = exc
        self.step_truncated = False
        self.stream_truncated = False
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "cached_tokens": 0, "by_site": {}}
        self.n = 0

    def _maybe_raise(self):
        if self.exc is not None:
            raise self.exc

    def chat_json(self, messages, schema, max_tokens, **kw):
        self.stats["calls"] += 1
        self.stats["prompt_tokens"] += 100
        self._maybe_raise()
        if self.n < len(self.steps):
            action = self.steps[self.n]
            self.n += 1
            return {"reasoning": "r", **action}
        return {"reasoning": "r", "action": "done"}

    def chat(self, messages, max_tokens, **kw):
        self.stats["calls"] += 1
        self.stats["prompt_tokens"] += 100
        self._maybe_raise()
        return self.reply


def _cfg():
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    return cfg


def _tax_task():
    return next(t for t in evalrun.TASKS if t.id == "py-tax-rate-config")


# ----------------------------------------------------------- tamper protection
def test_snapshot_protected_files_hashes_test_cmd_and_tests_dir(tmp_path):
    task = _tax_task()
    evalrun.write_fixture(tmp_path, task.fixture, task_id=task.id)
    snapshot = evalrun._snapshot_protected_files(tmp_path, task)
    assert "tests/test_tax.py" in snapshot
    assert "tests/test_pricing.py" in snapshot
    assert "tests/test_cart.py" in snapshot
    expected = hashlib.sha256(
        (tmp_path / "tests/test_tax.py").read_bytes()).hexdigest()
    assert snapshot["tests/test_tax.py"] == expected
    assert evalrun._verify_protected_files(tmp_path, task, snapshot) == []

    # modified protected file is detected
    (tmp_path / "tests/test_tax.py").write_text("# changed\n", encoding="utf-8")
    assert evalrun._verify_protected_files(tmp_path, task, snapshot) == [
        "tests/test_tax.py"]

    # deleted protected file is detected too
    (tmp_path / "tests/test_tax.py").unlink()
    assert evalrun._verify_protected_files(tmp_path, task, snapshot) == [
        "tests/test_tax.py"]


def test_tampered_test_fails_closed_and_skips_running_tests(
        tmp_path, monkeypatch):
    task = _tax_task()
    called = []

    def fake_run(*args, **kwargs):
        called.append((args, kwargs))
        return True, ""

    monkeypatch.setattr(evalrun, "_run_tests_status", fake_run)
    row = evalrun.run_task(
        task, ScriptedClient(TAMPER_REPLY, TAMPER_STEPS), _cfg(), tmp_path)
    assert row["passed"] is False
    assert row["tests_ok"] is False
    assert row["failure"] == "test_tampering"
    assert row["tampered_files"] == ["tests/test_tax.py"]
    assert called == []


def test_isolated_grader_dir_runs_external_tests_with_pythonpath(tmp_path, strict_grader):
    root = tmp_path / "work"
    root.mkdir()
    evalrun.write_fixture(root, "pyshop", task_id="py-tax-rate-config")
    grader = tmp_path / "immutable_grader"
    (grader / "tests").mkdir(parents=True)
    external = grader / "tests" / "test_external_grader.py"
    external.write_text(
        "from shop import pricing\n\n"
        "def test_external_grader_sees_root_package():\n"
        "    assert pricing.TAX_RATE == 0.08\n",
        encoding="utf-8")
    task = evalrun.EvalTask(
        "external-grader", "pyshop", "task", ["shop/pricing.py"],
        expect={"shop/pricing.py": ["rate"]},
        test_cmd="tests/test_external_grader.py",
        grader_dir=str(grader))
    assert evalrun.isolated_grade(root, task, grader_dir=grader) is True
    assert evalrun.isolated_grade(root, task) is True
    assert evalrun._run_tests(root, task) is True
    assert not (root / "tests" / "test_external_grader.py").exists()

    # run_task also honours task.grader_dir without copying tests into root
    row = evalrun.run_task(task, ScriptedClient(GOOD_REPLY, STEPS),
                           _cfg(), tmp_path)
    assert row["passed"] is True
    assert row["tests_ok"] is True


# ---------------------------------------------------------- manifest + fields
def test_build_eval_manifest_is_reproducible_and_carries_all_fields():
    kwargs = dict(
        commit="abc123", branch="v0.9.3-dev", model_id="qwen-test",
        quantization="q4_k_m", server_template="llama.cpp",
        context_window=8192, tools=("read", "edit"),
        privilege_mode="workspace-write", retry_cap=2, cold_warm="warm",
        tier_band="<=14b", harness="pedacito", harness_version="0.9.3",
        comparator_status={"opencode": "READY", "pi": "BLOCKED_UNAVAILABLE"})
    first = evalrun.build_eval_manifest(**kwargs)
    second = evalrun.build_eval_manifest(**kwargs)
    assert first == second
    assert first["commit"] == "abc123"
    assert first["branch"] == "v0.9.3-dev"
    assert first["model_id"] == "qwen-test"
    assert first["quantization"] == "q4_k_m"
    assert first["server_template"] == "llama.cpp"
    assert first["context_window"] == 8192
    assert first["tools"] == ["read", "edit"]
    assert first["privilege_mode"] == "workspace-write"
    assert first["retry_cap"] == 2
    assert first["cold_warm"] == "warm"
    assert first["tier_band"] == "<=14b"
    assert first["harness"] == "pedacito"
    assert first["harness_version"] == "0.9.3"
    assert first["comparator_status"] == {
        "opencode": "READY", "pi": "BLOCKED_UNAVAILABLE"}

    defaults = evalrun.build_eval_manifest()
    assert defaults["harness"] == "pedacito"
    assert defaults["cold_warm"] == "cold"
    assert defaults["tools"] == []
    assert defaults["comparator_status"] is None
    assert isinstance(defaults["harness_version"], str)


def test_run_task_records_additive_fields_as_none_when_unknown(tmp_path, strict_grader):
    task = _tax_task()
    row = evalrun.run_task(
        task, ScriptedClient(GOOD_REPLY, STEPS), _cfg(), tmp_path)
    assert row["passed"] is True
    assert row["root_task_id"] == task.id
    assert row["attempt_id"] is None
    assert row["cold_warm"] is None
    assert row["time_to_first_useful_action_s"] is None
    assert row["redundant_calls"] is None
    assert row["corrective_interventions"] is None
    assert row["peak_vram_gb"] is None


def test_run_task_copies_available_attempt_metrics(tmp_path, strict_grader):
    task = copy.copy(_tax_task())
    task.root_task_id = "root-1"
    task.attempt_id = "attempt-7"
    task.cold_warm = "cold"
    task.time_to_first_useful_action_s = 1.25
    task.redundant_calls = 2
    task.corrective_interventions = 1
    client = ScriptedClient(GOOD_REPLY, STEPS)
    client.stats["peak_vram_gb"] = 5.5
    row = evalrun.run_task(task, client, _cfg(), tmp_path)
    assert row["passed"] is True
    assert row["root_task_id"] == "root-1"
    assert row["attempt_id"] == "attempt-7"
    assert row["cold_warm"] == "cold"
    assert row["time_to_first_useful_action_s"] == 1.25
    assert row["redundant_calls"] == 2
    assert row["corrective_interventions"] == 1
    assert row["peak_vram_gb"] == 5.5


def test_run_task_reports_timeout_exception_as_timeout_failure(tmp_path):
    task = _tax_task()
    row = evalrun.run_task(
        task, ScriptedClient(GOOD_REPLY, STEPS, exc=TimeoutError("budget")),
        _cfg(), tmp_path)
    assert row["passed"] is False
    assert row["failure"] == "timeout"


# -------------------------------------------------------------- LH7 scorecard
def test_lh7_scorecard_deduplicates_root_tasks_and_aggregates_metrics():
    rows = [
        {"id": "a1", "root_task_id": "root-A", "tier_band": "<=14b",
         "passed": False, "seconds": 10, "prompt_tokens": 100,
         "cached_tokens": 25, "cold_warm": "cold",
         "time_to_first_useful_action_s": 2.0,
         "corrective_interventions": 1, "redundant_calls": 2,
         "peak_vram_gb": 4.0},
        {"id": "a2", "root_task_id": "root-A", "tier_band": "<=14b",
         "passed": True, "seconds": 20, "prompt_tokens": 200,
         "cached_tokens": 75, "cold_warm": "warm",
         "time_to_first_useful_action_s": 1.5,
         "corrective_interventions": 0, "redundant_calls": 1,
         "peak_vram_gb": 6.0},
        {"id": "b", "tier_band": "40b+", "passed": True, "seconds": 30,
         "prompt_tokens": 100, "cached_tokens": 50,
         "cold_warm": "cold", "time_to_first_useful_action_s": 4.0,
         "corrective_interventions": 2, "redundant_calls": 0,
         "peak_vram_gb": 8.0},
    ]
    card = evalrun.lh7_scorecard(rows, elapsed_hours=2.0)
    assert card["accepted_root_tasks"] == 2
    assert card["attempts"] == 3
    assert card["verified_solves"] == 2
    assert card["verified_solves_per_hour"] == 1.0
    assert card["first_pass_rate"] == 0.5
    assert card["final_pass_rate"] == 1.0
    assert card["corrective_interventions"] == 3.0
    assert card["redundant_calls"] == 3.0
    assert card["prompt_tokens_per_solve"] == 200.0
    assert card["cold_time_to_useful_action_s"] == 3.0
    assert card["warm_time_to_useful_action_s"] == 1.5
    assert card["p50_seconds"] == 20.0
    assert card["p95_seconds"] == 30.0
    assert card["cache_reuse_rate"] == 0.375
    assert card["peak_vram_gb"] == 8.0
    assert card["zero_solves"] is False
    assert set(card["by_tier"]) == {"<=14b", "40b+"}
    assert card["by_tier"]["<=14b"]["accepted_root_tasks"] == 1
    assert card["by_tier"]["<=14b"]["verified_solves"] == 1
    assert card["by_tier"]["<=14b"]["first_pass_rate"] == 0.0
    assert card["by_tier"]["40b+"]["verified_solves_per_hour"] == 0.5


def test_lh7_scorecard_missing_metrics_are_none_unknown():
    rows = [{"root_task_id": "x", "passed": False},
            {"id": "y", "passed": True}]
    card = evalrun.lh7_scorecard(rows)
    for key in ("corrective_interventions", "redundant_calls",
                "prompt_tokens_per_solve",
                "cold_time_to_useful_action_s",
                "warm_time_to_useful_action_s", "p50_seconds",
                "p95_seconds", "cache_reuse_rate", "peak_vram_gb"):
        assert card[key] is None, key
    assert card["accepted_root_tasks"] == 2
    assert card["first_pass_rate"] == 0.5
    assert card["final_pass_rate"] == 0.5
    assert card["verified_solves_per_hour"] is None
    assert card["zero_solves"] is False
    assert evalrun.lh7_scorecard(rows, by_tier=False)["by_tier"] == {}


def test_lh7_scorecard_zero_solves():
    rows = [{"root_task_id": "x", "passed": False}]
    card = evalrun.lh7_scorecard(rows)
    assert card["zero_solves"] is True
    assert card["verified_solves_per_hour"] == 0.0
    empty = evalrun.lh7_scorecard([])
    assert empty["accepted_root_tasks"] == 0
    assert empty["zero_solves"] is True
    assert empty["first_pass_rate"] is None


# ------------------------------------------------------------ negative controls
def test_run_negative_controls_covers_all_six_cases(tmp_path, strict_grader):
    result = evalrun.run_negative_controls(tmp_path)
    assert result["ok"] is True
    controls = result["controls"]
    assert set(controls) == {
        "known_good", "deliberately_incorrect", "tampered_check",
        "timeout", "repeated_root", "no_solve"}

    assert controls["known_good"]["row"]["passed"] is True
    assert controls["deliberately_incorrect"]["row"]["passed"] is False
    assert controls["tampered_check"]["row"]["passed"] is False
    assert controls["tampered_check"]["row"]["failure"] == "test_tampering"
    assert "tests/test_tax.py" in controls["tampered_check"]["row"][
        "tampered_files"]
    assert controls["timeout"]["row"]["passed"] is False
    assert controls["timeout"]["row"]["failure"] == "timeout"
    assert controls["repeated_root"]["row_count"] == 2
    assert controls["repeated_root"]["accepted_root_tasks"] == 1
    assert controls["repeated_root"]["scorecard"][
        "accepted_root_tasks"] == 1
    assert controls["no_solve"]["zero_solves"] is True
    assert controls["no_solve"]["verified_solves_per_hour"] == 0.0
    # top-level case aliases mirror the controls mapping
    assert result["known_good"] is controls["known_good"]


# ------------------------------------------------- comparator availability
def test_comparator_availability_uses_which_and_reports_status(monkeypatch):
    found = {
        "opencode": "/usr/bin/opencode",
        "pi": "/usr/local/bin/pi",
    }
    seen = []
    monkeypatch.setattr(leaderboard.shutil, "which",
                        lambda name: seen.append(name) or found.get(name))
    result = leaderboard.comparator_availability()
    assert seen == ["opencode", "pi", "claude-code", "deepseek"]
    assert result["opencode"] == {
        "available": True, "path": "/usr/bin/opencode", "status": "READY"}
    assert result["pi"] == {
        "available": True, "path": "/usr/local/bin/pi", "status": "READY"}
    assert result["claude-code"] == {
        "available": False, "path": None, "status": "BLOCKED_UNAVAILABLE"}
    assert result["deepseek"] == {
        "available": False, "path": None, "status": "BLOCKED_UNAVAILABLE"}
    aliased = leaderboard.comparator_availability(("open-code", "deepseek"))
    assert set(aliased) == {"opencode", "deepseek"}
    assert aliased["opencode"]["status"] == "READY"
    assert aliased["deepseek"]["status"] == "BLOCKED_UNAVAILABLE"


def test_harness_aliases_accept_pi_and_deepseek(tmp_path):
    report = tmp_path / "report.json"
    report.write_text(json.dumps({
        "model": "small-model",
        "results": [{"passed": True}, {"passed": False}],
        "duration": 10,
    }), encoding="utf-8")
    for harness in ("pi", "deepseek"):
        entry = leaderboard.import_external_report(harness, report)
        assert entry.harness == harness
        assert entry.pass_at_1 == 0.5
