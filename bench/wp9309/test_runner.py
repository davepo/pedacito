"""WP-9309 G6c offline runner tests.

Synthetic receipts, scripted fake clients and fake servers only — no real
model calls, no network, no downloads. Every test is deterministic and fast.
Covers: manifest freeze/validate, 32-task suite:id integrity, the trusted LH7
importer and its protected separation, duplicate/omission/wrong-digest/
candidate-mismatch rejection, tampering/timeout/false-success/denied-network/
wrong-endpoint/corrupt-receipt controls, interrupted resume/quarantine/
cross-run isolation, cold/warm labeling, retry separation without retry
substitution, scorecard math (percentiles, bootstrap, unknown, zero solves,
no hidden missing passes), the build real-scaffold path with synthetic clients
and comparator blocked/ready behavior.
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
for _p in (str(REPO_ROOT), str(HERE.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from wp9309 import run as runner  # noqa: E402

REAL_DEV_MANIFEST = Path(
    "/mnt/hdd/projects/reference/v095-runs/run-001/bench/"
    "v094_local_comparison_manifest.json")
REAL_LH7 = Path(
    "/mnt/hdd/projects/reference/dogfood-regression-evidence/"
    "v091-runs/20261212-run01/baselines/lh7_frozen_tasks.json")

ENDPOINT = "http://127.0.0.1:11434"


# --------------------------------------------------------------------------- #
# Synthetic corpus / manifest / receipt builders
# --------------------------------------------------------------------------- #

def _synthetic_dev_items(count: int = 32) -> list[dict]:
    suites = (["eval_fixture"] * 15 + ["language_rubric"] * 5
              + ["noisy_workspace"] * 4 + ["benchmark_build"] * 8)
    assert len(suites) == count, "test helper expects the 32-task shape"
    items = []
    for i, suite in enumerate(suites):
        tid = f"task-{i:02d}"
        items.append({"id": tid, "suite": suite, "task_key": f"{suite}:{tid}",
                      "fixture_sha256": f"fx{i:02d}",
                      "grader_sha256": f"gr{i:02d}",
                      "task_sha256": f"tk{i:02d}",
                      "protected_holdout": False})
    return items


def _synthetic_lh7_tasks(count: int = 30) -> list[dict]:
    cats = ["code_navigation", "multi_turn_changes", "cross_file_edits",
            "debugging_failing_tests", "interrupted_work_recovery"]
    tasks = []
    for i in range(count):
        tasks.append({
            "id": f"LH7-{i + 1:02d}", "category": cats[i % 5],
            "title": f"synthetic {i}", "difficulty": "medium",
            "model_tiers": ["4b", "9b", "14b", "27b-35b"],
            "turns": [f"turn {i} prompt"],
            "repo_fixture": {"files": {"app/main.py": "x = 1\n"},
                             "dirty_git_ops": []},
            "external_checks": {
                "holdout_script": "import pathlib; "
                                  "assert pathlib.Path('app/main.py').is_file()",
                "preserve_paths": [], "forbid_edit_paths": [],
                "expected_answer_assertions": {}},
            "human_intent_rubric": ["synthetic intent rubric"],
        })
    return tasks


def _synthetic_manifest(*, tiers=("4B", "9B"), contexts=(8192,),
                        repetitions=1, run_id="test-run") -> tuple:
    dev_registry = {"items": _synthetic_dev_items(), "count": 32,
                    "registry_sha256": "synthetic"}
    lh7_corpus = {"tasks": _synthetic_lh7_tasks(), "task_count": 30,
                  "suite_id": "lh7_synthetic"}
    candidate = {"version": "0.0.0-test", "wheel_sha256": "cafe0001",
                 "import_path": "/fake/site-packages/pedacito/__init__.py",
                 "install_mode": "installed", "source_commit": "abc123",
                 "source_branch": "test", "missing_flags": []}
    return runner.build_frozen_manifest(
        run_id=run_id, measurement_phase="development-calibration",
        dev_manifest={}, dev_registry=dev_registry, lh7_corpus=lh7_corpus,
        candidate=candidate, baseline_wheels={}, frozen_at="2026-01-01T00:00:00Z",
        server={"endpoint": ENDPOINT, "version": "test"},
        hardware={"system": "Linux"},
        models={"4B": {"model_id": runner.TIER_MODEL_IDS["4B"],
                       "gguf_sha256": None,
                       "weight_hash_status": "unavailable"}},
        comparators={"opencode": {"status": "BLOCKED_INCOMPATIBLE",
                                  "compatible": False}},
        arms={"development": ["candidate"],
              "lh7": ["candidate", "baseline_v092"]},
        tiers=tiers, contexts=contexts, repetitions=repetitions)


def _final_receipt(cell: dict, manifest: dict, *, passed: bool = True,
                   elapsed: float = 5.0, start: float = 100.0,
                   finish: float = 105.0, attempt_kind: str = "primary",
                   retry_index: int = 0, re_stamp: bool = True,
                   run_id: str | None = None, fixture_sha: str | None = None,
                   grader_sha: str | None = None,
                   artifact_sha: str | None = None,
                   grading: dict | None = None,
                   tokens: dict | None = None,
                   finished: bool = True,
                   receipt_kind: str = "attempt-final") -> dict:
    item = {}
    for corpus in ("development", "lh7"):
        for task in manifest["corpora"][corpus]["tasks"]:
            if task["task_key"] == cell["task_key"]:
                item = task
    rec = {
        "receipt_version": 1,
        "run_id": run_id if run_id is not None else manifest["run_id"],
        "cell_id": cell["cell_id"],
        "lane": cell["lane"],
        "corpus": cell["corpus"],
        # WP9309-D10: the receipt harness label is the cell's actual arm
        # identity (candidate=pedacito, baseline/comparator their own).
        "harness": cell.get("harness", "pedacito"),
        "arm": cell["arm"],
        "artifact": {"wheel_sha256": artifact_sha if artifact_sha is not None
                     else (manifest.get("candidate") or {}).get("wheel_sha256"),
                     "version": "0.0.0-test", "install_path": "/fake"},
        "task_key": cell["task_key"],
        "model": {"tier": cell["tier"], "model_id": cell.get("model_id")},
        "context": cell["context"],
        "repetition": cell["repetition"],
        "seed": runner.SEED,
        "cold_warm": cell["cold_warm"],
        "root_id": cell["cell_id"],
        "attempt_id": f"{cell['cell_id']}#att{retry_index}",
        "attempt_kind": attempt_kind,
        "environment_fingerprint": {
            "manifest_sha256": manifest["manifest_sha256"],
            "run_id": manifest["run_id"],
            "runner_version": runner.RUNNER_VERSION,
        },
        "fixture_sha256": fixture_sha if fixture_sha is not None
        else item.get("fixture_sha256"),
        "grader_sha256": grader_sha if grader_sha is not None
        else item.get("grader_sha256"),
        "receipt_kind": receipt_kind,
        "finished": finished,
        "timestamps": {"start_epoch": start, "finish_epoch": finish,
                       "elapsed_s": elapsed},
        "first_response_epoch": None,
        "first_useful_action": {"kind": None, "observed": False,
                                "missing_flags": ["test-no-steps"]},
        "grading": grading if grading is not None else {"passed": passed},
        "counters": {"human_approvals": 0, "human_corrections": None,
                     "model_repairs": None, "redundant_calls": None,
                     "retry_index": retry_index},
        "tokens": tokens if tokens is not None else {
            "prompt": None, "output": None, "cached": None,
            "missing": ["prompt", "output", "cached"]},
        "memory": {"peak_vram_gb": None, "peak_rss_mb": None,
                   "sampling_interval_s": None},
    }
    if re_stamp:
        rec["receipt_sha256"] = runner.sha256_json(
            {k: v for k, v in rec.items() if k != "receipt_sha256"})
    return rec


# --------------------------------------------------------------------------- #
# Fake execution dependencies
# --------------------------------------------------------------------------- #

class FakeServer:
    def __init__(self, *, loaded=None, wrong_model=False, unload_ok=True,
                 load_ok=True):
        self.loaded = list(loaded or [])
        self.wrong_model = wrong_model
        self.unload_ok = unload_ok
        self.load_ok = load_ok
        self.load_calls: list[tuple] = []
        self.unload_calls = 0

    def health(self) -> dict:
        if self.wrong_model:
            return {"all_models_loaded": [], "model_loaded": "SomeOther-Model"}
        return {"all_models_loaded": list(self.loaded),
                "model_loaded": self.loaded[0] if self.loaded else None}

    def unload(self) -> dict:
        self.unload_calls += 1
        if self.unload_ok:
            self.loaded = []
            return {"ok": True}
        return {"ok": False}

    def load(self, model_id: str, context=None) -> dict:
        self.load_calls.append((model_id, context))
        if self.load_ok:
            self.loaded = [model_id]
            return {"ok": True, "loaded": model_id}
        return {"ok": False}


class FakeClock:
    def __init__(self, step: float = 0.0):
        self.now = 1000.0
        self.step = step

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ScriptedClient:
    """Minimal deterministic fake client (same shape as the product tests)."""

    def __init__(self, reply: str = ""):
        self.reply = reply
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "cached_tokens": 0, "by_site": {}}

    def chat(self, messages, max_tokens, **kw):
        self.stats["calls"] += 1
        self.stats["prompt_tokens"] += 100
        return self.reply

    def chat_json(self, messages, schema, max_tokens, **kw):
        self.stats["calls"] += 1
        self.stats["prompt_tokens"] += 100
        return {"reasoning": "r", "action": "done"}


def _deps(*, server=None, dev_result=None, lh7_result=None, build_result=None,
          clock=None):
    calls = {"dev": 0, "lh7": 0, "build": 0}

    def run_dev(item, suite, client, cfg, workdir, meta):
        calls["dev"] += 1
        if callable(dev_result):
            return dev_result(calls["dev"], item)
        return dict(dev_result if dev_result is not None else {"passed": True})

    def run_lh7(task, client, cfg, workdir, meta):
        calls["lh7"] += 1
        if callable(lh7_result):
            return lh7_result(calls["lh7"], task)
        return dict(lh7_result if lh7_result is not None else {
            "replies": "done", "steps": [], "changed": [], "turns": 1})

    def run_build(item, client, cfg, workdir, meta):
        calls["build"] += 1
        if callable(build_result):
            return build_result(calls["build"], item)
        return dict(build_result if build_result is not None else {
            "passed": True, "generation_ok": True, "model_tests_ok": True,
            "rubric_ok": True, "repair_rounds": 0, "duration": 1.0,
            "generation_error": "", "deliverables": []})

    return runner.ExecuteDeps(
        server=server if server is not None else FakeServer(),
        make_client=lambda model_id, context: ScriptedClient(),
        make_cfg=lambda model_id, context: SimpleNamespace(),
        run_dev_task=run_dev, run_lh7_task=run_lh7, run_build_task=run_build,
        clock=clock if clock is not None else FakeClock(),
        sampler=lambda: {"peak_vram_gb": None, "sampling_interval_s": None,
                         "missing_flags": ["vram-unreadable"]}), calls


# --------------------------------------------------------------------------- #
# Manifest freeze / validate
# --------------------------------------------------------------------------- #

def test_frozen_manifest_builds_and_validates():
    manifest, schedule, errors = _synthetic_manifest()
    assert errors == []
    assert runner.validate_frozen_manifest(manifest, schedule) == []
    # 32 dev x 1 arm x 2 tiers x 1 ctx x 1 rep + 30 lh7 x 2 arms x 2 x 1 x 1
    assert len(schedule) == 32 * 2 + 30 * 4
    assert manifest["corpora"]["development"]["task_count"] == 32
    assert manifest["corpora"]["lh7"]["task_count"] == 30
    assert manifest["protocol"]["seed"] == runner.SEED
    assert manifest["schedule_sha256"] == runner.sha256_json(schedule)


def test_frozen_manifest_is_deterministic():
    first, schedule_a, _ = _synthetic_manifest()
    second, schedule_b, _ = _synthetic_manifest()
    assert first == second
    assert schedule_a == schedule_b


def test_frozen_manifest_rejects_tampering():
    manifest, schedule, _ = _synthetic_manifest()
    broken = copy.deepcopy(manifest)
    broken["protocol"]["seed"] = 1
    assert any("seed" in e for e in
               runner.validate_frozen_manifest(broken, schedule))

    broken = copy.deepcopy(manifest)
    broken["protocol"]["limits"]["retry_cap"] = 5
    assert any("retry_cap" in e for e in
               runner.validate_frozen_manifest(broken, schedule))

    broken = copy.deepcopy(manifest)
    broken["server"]["endpoint"] = "http://example.com:11434"
    assert any("endpoint" in e for e in
               runner.validate_frozen_manifest(broken, schedule))

    broken = copy.deepcopy(manifest)
    broken["manifest_sha256"] = "0" * 64
    assert any("manifest_sha256" in e for e in
               runner.validate_frozen_manifest(broken, schedule))

    broken_sched = copy.deepcopy(schedule)
    broken_sched[0]["tier"] = "99B"
    assert any("schedule" in e for e in
               runner.validate_frozen_manifest(manifest, broken_sched))


def test_frozen_manifest_rejects_protected_and_duplicate_tasks():
    dev_registry = {"items": _synthetic_dev_items(), "count": 32}
    leaky = copy.deepcopy(dev_registry)
    leaky["items"][0] = dict(leaky["items"][0], id="unseen-secret")
    leaky["items"][0]["task_key"] = "eval_fixture:unseen-secret"
    lh7_corpus = {"tasks": _synthetic_lh7_tasks(), "task_count": 30,
                  "suite_id": "x"}
    _, _, errors = runner.build_frozen_manifest(
        run_id="r", measurement_phase="development-calibration",
        dev_manifest={}, dev_registry=leaky, lh7_corpus=lh7_corpus,
        candidate={}, baseline_wheels={}, server={"endpoint": ENDPOINT},
        hardware={}, models={}, comparators={},
        arms={"development": ["candidate"], "lh7": ["candidate"]},
        tiers=("4B",), contexts=(8192,), repetitions=1)
    assert any("protected" in e for e in errors)

    dup_registry = {"items": _synthetic_dev_items(), "count": 32}
    dup_registry["items"].append(dict(dup_registry["items"][0]))
    _, _, errors = runner.build_frozen_manifest(
        run_id="r", measurement_phase="development-calibration",
        dev_manifest={}, dev_registry=dup_registry, lh7_corpus=lh7_corpus,
        candidate={}, baseline_wheels={}, server={"endpoint": ENDPOINT},
        hardware={}, models={}, comparators={},
        arms={"development": ["candidate"], "lh7": ["candidate"]},
        tiers=("4B",), contexts=(8192,), repetitions=1)
    assert any("duplicate" in e for e in errors)


# --------------------------------------------------------------------------- #
# Schedule
# --------------------------------------------------------------------------- #

def test_schedule_deterministic_balanced_and_paired():
    corpora = {"development": ["eval_fixture:a", "eval_fixture:b",
                               "benchmark_build:c"],
               "lh7": ["lh7:LH7-01", "lh7:LH7-02", "lh7:LH7-03"]}
    arms = {"development": ["candidate"],
            "lh7": ["candidate", "baseline_v092"]}
    kwargs = dict(seed=runner.SEED, corpora=corpora, arms=arms,
                  tiers=("4B", "9B"), contexts=(8192, 16384), repetitions=2)
    first = runner.derive_schedule(**kwargs)
    second = runner.derive_schedule(**kwargs)
    assert first == second
    # dev: 3 tasks x 1 arm x 2 tiers x 2 ctx x 2 reps = 24; lh7: 3 x 2 x 2 x 2 x 2 = 48
    assert len(first) == 24 + 48
    other = runner.derive_schedule(**{**kwargs, "seed": runner.SEED + 1})
    first_tasks = [c["task_key"] for c in first
                   if c["repetition"] == 0 and c["corpus"] == "development"]
    other_tasks = [c["task_key"] for c in other
                   if c["repetition"] == 0 and c["corpus"] == "development"]
    assert sorted(first_tasks) == sorted(other_tasks)  # same multiset
    # cold/warm labeling per repetition
    for cell in first:
        expected = "cold" if cell["repetition"] == 0 else "warm"
        assert cell["cold_warm"] == expected
    # paired task order identical across lh7 arms within a block
    for tier in ("4B", "9B"):
        for ctx in (8192, 16384):
            for rep in (0, 1):
                orders = {}
                for arm in arms["lh7"]:
                    orders[arm] = [c["task_key"] for c in first
                                   if c["corpus"] == "lh7"
                                   and c["tier"] == tier and c["context"] == ctx
                                   and c["repetition"] == rep
                                   and c["arm"] == arm]
                assert orders["candidate"] == orders["baseline_v092"]


# --------------------------------------------------------------------------- #
# LH7 importer and protected separation
# --------------------------------------------------------------------------- #

def _write_lh7_file(tmp_path: Path, tasks: list[dict],
                    suite_id: str = "lh7_synth") -> Path:
    payload = {"schema_version": 1, "suite_id": suite_id,
               "baseline_sha": "x" * 40, "task_count": len(tasks),
               "category_counts": {}, "tasks": tasks}
    path = tmp_path / "lh7_frozen_tasks.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_lh7_importer_accepts_valid_synthetic_corpus(tmp_path):
    tasks = _synthetic_lh7_tasks(count=30)
    path = _write_lh7_file(tmp_path, tasks)
    corpus, errors = runner.import_lh7_corpus(path,
                                              expected_sha256=runner.sha256_file(path))
    assert errors == []
    assert len(corpus["tasks"]) == 30


def test_lh7_importer_rejects_hash_mismatch(tmp_path):
    tasks = _synthetic_lh7_tasks(count=2)
    path = _write_lh7_file(tmp_path, tasks)
    corpus, errors = runner.import_lh7_corpus(path)  # wrong frozen sha
    assert errors and "sha256" in errors[0]
    assert corpus == {}


def test_lh7_importer_rejects_structural_problems(tmp_path):
    tasks = _synthetic_lh7_tasks(count=30)
    tasks[0]["external_checks"]["holdout_script"] = ""
    tasks[1]["category"] = "not-a-category"
    tasks[1]["repo_fixture"]["dirty_git_ops"] = [{"op": "delete_everything"}]
    tasks[1]["turns"] = []
    path = _write_lh7_file(tmp_path, tasks)
    _, errors = runner.import_lh7_corpus(path,
                                         expected_sha256=runner.sha256_file(path))
    joined = "; ".join(errors)
    assert "holdout_script" in joined
    assert "not-a-category" in joined
    assert "delete_everything" in joined
    assert "turns" in joined


def test_lh7_importer_rejects_unsafe_paths(tmp_path):
    tasks = _synthetic_lh7_tasks(count=30)
    tasks[0]["repo_fixture"]["files"] = {"../../escape.py": "x"}
    path = _write_lh7_file(tmp_path, tasks)
    _, errors = runner.import_lh7_corpus(path,
                                         expected_sha256=runner.sha256_file(path))
    assert any("unsafe fixture path" in e for e in errors)


def test_lh7_harness_view_excludes_protected_material():
    task = {"id": "LH7-01", "category": "code_navigation",
            "turns": ["where is billing?"],
            "repo_fixture": {"files": {"app/billing.py": "x"},
                             "dirty_git_ops": []},
            "external_checks": {
                "holdout_script": "SECRET-HOLDOUT",
                "preserve_paths": ["app/keep.py"],
                "forbid_edit_paths": ["app/locked.py"],
                "expected_answer_assertions": {
                    "must_mention_any": ["SECRET-ANSWER"]}},
            "human_intent_rubric": ["SECRET-RUBRIC"]}
    view = runner.lh7_harness_view(task)
    blob = json.dumps(view)
    assert "SECRET-HOLDOUT" not in blob
    assert "SECRET-ANSWER" not in blob
    assert "SECRET-RUBRIC" not in blob
    assert "app/locked.py" not in view.get("forbid_edit_paths", [])
    assert view["turns"] == ["where is billing?"]
    assert view["workspace_files"] == ["app/billing.py"]


def test_lh7_dirty_ops_reproduce_state(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "notes.txt").write_text("base\n", encoding="utf-8")
    problems = runner.apply_lh7_dirty_ops(ws, [
        {"op": "append_unstaged", "path": "notes.txt", "text": "extra\n"},
        {"op": "write_untracked", "path": "fresh.txt", "content": "new\n"},
    ])
    assert problems == []
    assert (ws / "notes.txt").read_text() == "base\nextra\n"
    assert (ws / "fresh.txt").read_text() == "new\n"
    problems = runner.apply_lh7_dirty_ops(ws, [{"op": "unknown-op",
                                                "path": "x"}])
    assert problems and "unknown" in problems[0]


@pytest.mark.skipif(not REAL_LH7.is_file(), reason="real LH7 corpus absent")
def test_real_lh7_corpus_identity_and_separation():
    corpus, errors = runner.import_lh7_corpus(REAL_LH7)
    assert errors == []
    assert len(corpus["tasks"]) == 30
    assert corpus["suite_id"] == "lh7_frozen_v091_run01"
    nav = next(t for t in corpus["tasks"] if t["id"] == "LH7-01")
    view = runner.lh7_harness_view(nav)
    blob = json.dumps(view)
    assert "holdout_script" not in blob
    assert "human_intent_rubric" not in blob
    assert "forbid_edit_paths" not in blob


@pytest.mark.skipif(not REAL_LH7.is_file(), reason="real LH7 corpus absent")
def test_real_lh7_corpus_rejects_single_byte_tamper(tmp_path):
    text = REAL_LH7.read_text(encoding="utf-8")
    tampered = tmp_path / "tampered.json"
    tampered.write_text(text.replace("LH7-01", "LH7-02", 1), encoding="utf-8")
    _, errors = runner.import_lh7_corpus(tampered)
    assert errors and "sha256" in errors[0]


# --------------------------------------------------------------------------- #
# Development registry integrity (real frozen corpus)
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(not REAL_DEV_MANIFEST.is_file(),
                    reason="real development manifest absent")
def test_real_development_registry_identity():
    manifest, errors = runner.verify_development_manifest_file(REAL_DEV_MANIFEST)
    assert errors == []
    registry, reg_errors = runner.load_development_registry()
    assert reg_errors == []
    assert registry["count"] == 32
    assert runner.cross_check_development_registry(registry, manifest) == []
    keys = {item["task_key"] for item in registry["items"]}
    assert len(keys) == 32
    assert "eval_fixture:py-tax-rate-config" in keys
    assert "benchmark_build:rpn_expression_calc" in keys


@pytest.mark.skipif(not REAL_DEV_MANIFEST.is_file(),
                    reason="real development manifest absent")
def test_real_development_registry_rejects_tampering():
    manifest, _ = runner.verify_development_manifest_file(REAL_DEV_MANIFEST)
    registry, _ = runner.load_development_registry()

    dup = copy.deepcopy(registry)
    dup["items"].append(dict(dup["items"][0]))
    assert any("duplicate" in e
               for e in runner.cross_check_development_registry(dup, manifest))

    omitted = copy.deepcopy(registry)
    omitted["items"] = omitted["items"][:-1]
    assert any("omitted" in e
               for e in runner.cross_check_development_registry(omitted, manifest))

    wrong = copy.deepcopy(registry)
    wrong["items"][0]["fixture_sha256"] = "0" * 64
    assert any("fixture_sha256" in e
               for e in runner.cross_check_development_registry(wrong, manifest))

    unknown = copy.deepcopy(registry)
    unknown["items"].append({"id": "mystery", "suite": "eval_fixture",
                             "task_key": "eval_fixture:mystery",
                             "fixture_sha256": "x", "grader_sha256": "x",
                             "task_sha256": "x"})
    assert any("unknown" in e
               for e in runner.cross_check_development_registry(unknown, manifest))


# --------------------------------------------------------------------------- #
# Receipt validation, quarantine, cross-run isolation
# --------------------------------------------------------------------------- #

def _receipt_problems(rec: dict, manifest: dict) -> list[str]:
    task_digests = {}
    for corpus in ("development", "lh7"):
        for item in manifest["corpora"][corpus]["tasks"]:
            task_digests[item["task_key"]] = item
    return runner.validate_receipt(
        rec, manifest=manifest, task_digests=task_digests,
        expected_artifact_sha=(manifest.get("candidate") or {}).get(
            "wheel_sha256"))


def test_receipt_validation_mismatch_classes():
    manifest, schedule, _ = _synthetic_manifest()
    cell = schedule[0]
    assert _receipt_problems(_final_receipt(cell, manifest), manifest) == []

    corrupt = _final_receipt(cell, manifest, re_stamp=False)
    assert any("hash mismatch" in p
               for p in _receipt_problems(corrupt, manifest))

    tampered = _final_receipt(cell, manifest)
    tampered["grading"]["passed"] = False  # edit without re-stamp
    assert any("hash mismatch" in p
               for p in _receipt_problems(tampered, manifest))

    cross_run = _final_receipt(cell, manifest, run_id="other-run")
    assert any("cross-run" in p for p in _receipt_problems(cross_run, manifest))

    wrong_manifest = _final_receipt(cell, manifest)
    wrong_manifest["environment_fingerprint"]["manifest_sha256"] = "0" * 64
    wrong_manifest["receipt_sha256"] = runner.sha256_json(
        {k: v for k, v in wrong_manifest.items() if k != "receipt_sha256"})
    assert any("manifest mismatch" in p
               for p in _receipt_problems(wrong_manifest, manifest))

    wrong_candidate = _final_receipt(cell, manifest, artifact_sha="beef0002")
    assert any("candidate artifact" in p
               for p in _receipt_problems(wrong_candidate, manifest))

    wrong_fixture = _final_receipt(cell, manifest, fixture_sha="deadbeef")
    assert any("fixture digest" in p
               for p in _receipt_problems(wrong_fixture, manifest))

    wrong_grader = _final_receipt(cell, manifest, grader_sha="deadbeef")
    assert any("grader digest" in p
               for p in _receipt_problems(wrong_grader, manifest))


def test_plan_resume_completes_interrupted_and_quarantines(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    cell = schedule[0]
    good = _final_receipt(cell, manifest)
    interrupted = _final_receipt(cell, manifest, finished=False,
                                 receipt_kind="attempt-start",
                                 elapsed=7.3)
    broken = _final_receipt(schedule[1], manifest, re_stamp=False)
    plan = runner.plan_resume(
        manifest=manifest, schedule=schedule,
        attempts=[good, interrupted, broken],
        task_digests={t["task_key"]: t
                      for c in ("development", "lh7")
                      for t in manifest["corpora"][c]["tasks"]},
        expected_artifact_sha="cafe0001")
    assert cell["cell_id"] in plan["complete"]
    assert schedule[1]["cell_id"] in plan["rerun"]
    assert len(plan["quarantined"]) == 1
    assert "hash mismatch" in plan["quarantined"][0]["quarantine_reasons"][0]
    # the interrupted observation keeps its recorded elapsed time
    assert interrupted["timestamps"]["elapsed_s"] == 7.3
    assert not interrupted["finished"]


def test_plan_resume_detects_interrupted_cells():
    manifest, schedule, _ = _synthetic_manifest(repetitions=2)
    interrupted_cell = schedule[32]  # first warm (rep 1) development cell
    assert interrupted_cell["cold_warm"] == "warm"
    partial = _final_receipt(interrupted_cell, manifest, finished=False,
                             receipt_kind="attempt-start", elapsed=4.2)
    plan = runner.plan_resume(
        manifest=manifest, schedule=schedule, attempts=[partial],
        task_digests={t["task_key"]: t
                      for c in ("development", "lh7")
                      for t in manifest["corpora"][c]["tasks"]},
        expected_artifact_sha="cafe0001")
    assert interrupted_cell["cell_id"] in plan["interrupted_cells"]
    assert interrupted_cell["cell_id"] in plan["rerun"]
    assert plan["complete"] == []


def test_attempt_log_atomic_append_and_partial_line(tmp_path):
    log = runner.AttemptLog(tmp_path / "attempts.jsonl")
    manifest, schedule, _ = _synthetic_manifest()
    for i in range(3):
        log.append(_final_receipt(schedule[i], manifest))
    records, skipped = log.scan()
    assert len(records) == 3 and skipped == 0
    for rec in records:
        assert rec["receipt_sha256"] == runner.sha256_json(
            {k: v for k, v in rec.items() if k != "receipt_sha256"})
    # simulate an interrupted write: trailing partial line
    with open(tmp_path / "attempts.jsonl", "a", encoding="utf-8") as handle:
        handle.write('{"receipt_version": 1, "cell_id": "trunca')
    records, skipped = log.scan()
    assert len(records) == 3 and skipped == 1


# --------------------------------------------------------------------------- #
# Execute lane: happy path, cold/warm, resume, window, stop rules
# --------------------------------------------------------------------------- #

def test_execute_lane_development_happy_path(tmp_path):
    manifest, schedule, errors = _synthetic_manifest()
    assert errors == []
    out = tmp_path / "out"
    server = FakeServer()
    deps, calls = _deps(server=server, dev_result={"passed": True})
    summary = runner.execute_lane(
        manifest=manifest, schedule=schedule, lane="development",
        window_seconds=100000.0, resume=False, out=out,
        lh7_corpus={"tasks": []}, config={}, deps=deps,
        instance=tmp_path / "instance")
    expected = sum(1 for c in schedule if c["lane"] == "development")
    assert summary["scheduled"] == expected
    assert summary["measured"] == expected
    assert summary["passed"] == expected
    assert summary["stop_reason"] is None
    receipts, skipped = runner.read_jsonl(out / "attempts.jsonl")
    assert len(receipts) == expected and skipped == 0
    assert all(r["receipt_kind"] == "attempt-final" and r["finished"]
               for r in receipts)
    # every cold cell loaded the prescribed model
    assert server.load_calls
    assert all(model == runner.TIER_MODEL_IDS["4B"] or
               model == runner.TIER_MODEL_IDS["9B"]
               for model, _ in server.load_calls)
    assert (out / "checkpoint.json").is_file()
    assert (out / "cleanup.json").is_file()
    assert (out / "events.jsonl").is_file()
    events, _ = runner.read_jsonl(out / "events.jsonl")
    assert any(e["event"] == "load" for e in events)


def test_execute_lane_warm_cells_reuse_loaded_model(tmp_path):
    manifest, schedule, _ = _synthetic_manifest(repetitions=2)
    out = tmp_path / "out"
    server = FakeServer()
    deps, calls = _deps(server=server, dev_result={"passed": True})
    runner.execute_lane(manifest=manifest, schedule=schedule,
                        lane="development", window_seconds=100000.0,
                        resume=False, out=out, lh7_corpus={"tasks": []},
                        config={}, deps=deps, instance=tmp_path / "inst")
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    cold = [r for r in receipts if r["cold_warm"] == "cold"]
    warm = [r for r in receipts if r["cold_warm"] == "warm"]
    assert cold and warm
    # cold cells: fresh load per tier/ctx block; warm cells: no extra loads
    loads_by_tier = {}
    for model, _ctx in server.load_calls:
        loads_by_tier[model] = loads_by_tier.get(model, 0) + 1
    dev_cells = [c for c in schedule if c["lane"] == "development"]
    cold_count = sum(1 for c in dev_cells if c["cold_warm"] == "cold")
    assert sum(loads_by_tier.values()) == cold_count
    assert all(r["physical_model_state"] == "fresh-load" for r in cold)
    assert all(r["physical_model_state"] == "loaded" for r in warm)


def test_execute_lane_resume_skips_completed(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    out = tmp_path / "out"
    deps1, calls1 = _deps(dev_result={"passed": True})
    runner.execute_lane(manifest=manifest, schedule=schedule,
                        lane="development", window_seconds=100000.0,
                        resume=False, out=out, lh7_corpus={"tasks": []},
                        config={}, deps=deps1, instance=tmp_path / "inst1")
    first_receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    deps2, calls2 = _deps(dev_result={"passed": False})
    summary2 = runner.execute_lane(manifest=manifest, schedule=schedule,
                                   lane="development", window_seconds=100000.0,
                                   resume=True, out=out,
                                   lh7_corpus={"tasks": []}, config={},
                                   deps=deps2, instance=tmp_path / "inst2")
    assert calls2["dev"] == 0
    assert summary2["measured"] == 0
    second_receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    assert len(second_receipts) == len(first_receipts)


def test_execute_lane_refuses_double_count_without_resume(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    out = tmp_path / "out"
    deps1, _ = _deps(dev_result={"passed": True})
    runner.execute_lane(manifest=manifest, schedule=schedule,
                        lane="development", window_seconds=100000.0,
                        resume=False, out=out, lh7_corpus={"tasks": []},
                        config={}, deps=deps1, instance=tmp_path / "inst1")
    deps2, _ = _deps(dev_result={"passed": True})
    with pytest.raises(SystemExit):
        runner.execute_lane(manifest=manifest, schedule=schedule,
                            lane="development", window_seconds=100000.0,
                            resume=False, out=out, lh7_corpus={"tasks": []},
                            config={}, deps=deps2, instance=tmp_path / "inst2")


def test_execute_lane_window_cap_blocks_remainder(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    out = tmp_path / "out"
    clock = FakeClock()

    def flaky_clock_dev(count, item):
        clock.advance(10.0)
        return {"passed": True}

    deps, calls = _deps(server=FakeServer(), dev_result=flaky_clock_dev,
                        clock=clock)
    summary = runner.execute_lane(manifest=manifest, schedule=schedule,
                                  lane="development", window_seconds=50.0,
                                  resume=False, out=out,
                                  lh7_corpus={"tasks": []}, config={},
                                  deps=deps, instance=tmp_path / "inst")
    assert summary["stop_reason"] == "window-cap"
    expected = sum(1 for c in schedule if c["lane"] == "development")
    assert summary["measured"] < expected
    assert summary["blocked"] == expected - summary["measured"]
    cleanup = json.loads((out / "cleanup.json").read_text())
    assert cleanup["stop_reason"] == "window-cap"


def test_execute_lane_wrong_model_stop_rule(tmp_path):
    manifest, schedule, _ = _synthetic_manifest(repetitions=2)
    out = tmp_path / "out"
    server = FakeServer(wrong_model=True)
    deps, calls = _deps(server=server, dev_result={"passed": True})
    summary = runner.execute_lane(manifest=manifest, schedule=schedule,
                                  lane="development", window_seconds=100000.0,
                                  resume=False, out=out,
                                  lh7_corpus={"tasks": []}, config={},
                                  deps=deps, instance=tmp_path / "inst")
    assert summary["stop_reason"].startswith("stop-rule:WrongModelError")
    expected = sum(1 for c in schedule if c["lane"] == "development")
    assert summary["blocked"] > 0
    assert summary["measured"] + summary["blocked"] == expected
    events, _ = runner.read_jsonl(out / "events.jsonl")
    assert any(e["event"] == "stop-rule" for e in events)


def test_execute_lane_lh7_pending_human_review_not_verified(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    out = tmp_path / "out"
    deps, calls = _deps(lh7_result={"replies": "answer", "steps": [],
                                    "changed": [], "turns": 1})
    summary = runner.execute_lane(manifest=manifest, schedule=schedule,
                                  lane="lh7", window_seconds=100000.0,
                                  resume=False, out=out,
                                  lh7_corpus={"tasks": _synthetic_lh7_tasks()},
                                  config={"sandbox": {"bwrap_enabled": False}},
                                  deps=deps, instance=tmp_path / "inst")
    lh7_cells = [c for c in schedule if c["lane"] == "lh7"]
    cand_cells = [c for c in lh7_cells if c["arm"] == "candidate"]
    base_cells = [c for c in lh7_cells if c["arm"] == "baseline_v092"]
    assert summary["scheduled"] == len(lh7_cells)
    # F01: the unconfigured baseline_v092 arm is BLOCKED, never run as candidate
    assert summary["measured"] == len(cand_cells)
    assert summary["blocked"] == len(base_cells)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    cand_receipts = [r for r in receipts if r["corpus"] == "lh7"
                     and r["arm"] == "candidate"]
    base_receipts = [r for r in receipts if r["corpus"] == "lh7"
                     and r["arm"] == "baseline_v092"]
    assert len(cand_receipts) == len(cand_cells)
    assert len(base_receipts) == len(base_cells)
    for rec in cand_receipts:
        assert rec["grading"]["passed"] is True
        assert rec["grading"]["pending_human_review"] is True
        assert rec["grading"]["verified"] is False
    for rec in base_receipts:
        assert rec["receipt_kind"] == "attempt-blocked"
        assert rec["blocked_reason"] == "baseline_v092-arm-unconfigured"
        assert not rec["finished"]
    # the candidate harness must NOT be invoked for the baseline arm
    assert calls["lh7"] == len(cand_cells)
    # scorecard: pending human review never counts as verified; baseline blocked
    scorecard = runner.build_scorecard(receipts, schedule, manifest)
    cand_score = [c for c in scorecard["cells"] if c["corpus"] == "lh7"
                  and c["arm"] == "candidate"]
    base_score = [c for c in scorecard["cells"] if c["corpus"] == "lh7"
                  and c["arm"] == "baseline_v092"]
    for cell in cand_score:
        assert cell["roots_verified"] == 0
        assert cell["pending_human_review"] > 0
    for cell in base_score:
        assert cell["roots_measured"] == 0
        assert cell["coverage"]["blocked"] == cell["coverage"]["scheduled"]
    # evidence artifacts are emitted for the measured candidate arm only
    telemetry, skipped = runner.read_jsonl(out / "telemetry.jsonl")
    assert skipped == 0
    assert len(telemetry) == len(cand_cells)
    assert all("peak_vram_gb" in t and "missing_flags" in t for t in telemetry)
    grader_files = sorted((out / "graders").glob("*.grader.json"))
    assert len(grader_files) == len(cand_cells)
    evidence = json.loads(grader_files[0].read_text())
    assert evidence["checks"] and evidence["human_intent_status"] == "pending"


# --------------------------------------------------------------------------- #
# Retry separation (no retry substitution)
# --------------------------------------------------------------------------- #

def _execute_cell_with(fake, *, cell=None, manifest=None, schedule=None,
                       server=None, tmp_path=None):
    if manifest is None:
        manifest, schedule, _ = _synthetic_manifest()
    cell = cell or next(c for c in schedule if c["lane"] == "development")
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps, calls = _deps(server=server or FakeServer(), dev_result=fake)
    result = runner.execute_cell(
        cell, manifest=manifest, deps=deps, log=log, events=[],
        lh7_corpus={"tasks": []}, config={}, instance=tmp_path / "inst",
        bwrap_enabled=False, deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    return result, receipts, calls


def test_retry_only_for_eligible_timeout_failure(tmp_path):
    attempts = {"n": 0}

    def flaky(count, item):
        attempts["n"] = count
        if count == 1:
            return {"passed": False, "failure": "timeout"}
        return {"passed": True}

    manifest, schedule, _ = _synthetic_manifest()
    result, receipts, calls = _execute_cell_with(
        flaky, manifest=manifest, schedule=schedule, tmp_path=tmp_path)
    assert result["passed"] is True
    assert result["retries_used"] == 1
    assert [r["attempt_kind"] for r in receipts] == ["primary", "retry"]
    assert [r["retry_index"] for r in receipts] == [0, 1]
    # a retry never substitutes for a repetition: same cell, same repetition,
    # same protocol cold/warm label (not relabeled warm)
    cell = next(c for c in schedule if c["lane"] == "development")
    assert all(r["cell_id"] == cell["cell_id"] for r in receipts)
    assert all(r["repetition"] == cell["repetition"] for r in receipts)
    assert all(r["cold_warm"] == cell["cold_warm"] for r in receipts)
    assert all(r["root_id"] == cell["cell_id"] for r in receipts)


def test_graded_failure_is_never_retried(tmp_path):
    def wrong(count, item):
        return {"passed": False, "failure": "tests_failed"}

    manifest, schedule, _ = _synthetic_manifest()
    result, receipts, calls = _execute_cell_with(
        wrong, manifest=manifest, schedule=schedule, tmp_path=tmp_path)
    assert result["passed"] is False
    assert result["retries_used"] == 0
    assert [r["attempt_kind"] for r in receipts] == ["primary"]
    assert receipts[0]["grading"]["failure_reason"] == "tests_failed"


def test_crash_is_retried_and_preserved(tmp_path):
    def crasher(count, item):
        if count == 1:
            raise RuntimeError("boom")
        return {"passed": True}

    manifest, schedule, _ = _synthetic_manifest()
    result, receipts, calls = _execute_cell_with(
        crasher, manifest=manifest, schedule=schedule, tmp_path=tmp_path)
    assert result["passed"] is True
    assert [r["attempt_kind"] for r in receipts] == ["primary", "retry"]
    assert receipts[0]["status"] == "failed"
    assert "RuntimeError" in receipts[0]["grading"]["failure_reason"]


def test_blocked_cells_are_bounded_and_not_measured(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "development")
    server = FakeServer(loaded=["other"], unload_ok=False)
    result, receipts, calls = _execute_cell_with(
        lambda count, item: {"passed": True}, cell=cell, manifest=manifest,
        schedule=schedule, server=server, tmp_path=tmp_path)
    assert result["status"] == "blocked"
    assert len(receipts) == runner.RETRY_CAP + 1
    assert all(r["receipt_kind"] == "attempt-blocked" and not r["finished"]
               for r in receipts)
    assert all(r["blocked_reason"] == "unload-failed" for r in receipts)


# --------------------------------------------------------------------------- #
# First useful action (predeclared; response alone is not enough)
# --------------------------------------------------------------------------- #

def test_first_useful_action_definition():
    tracker = runner.FirstUsefulActionTracker({"shop/pricing.py"})
    client = ScriptedClient(reply="I looked at the code.")
    tracker.wrap(client)
    client.chat([{"role": "user", "content": "fix tax"}], 100)
    # a bare response with no task-relevant observation is NOT useful
    result = tracker.finalize(steps=["1. (no action parsed from plain reply)"],
                              reply="I looked at the code.", changed=[])
    assert result["observed"] is False
    assert "first-useful-action-unobservable" in result["missing_flags"]
    assert tracker.first_response_epoch() is not None  # response alone IS recorded

    # a task-relevant read/edit step is useful
    result = tracker.finalize(
        steps=["1. read shop/pricing.py", "2. edit shop/pricing.py"],
        reply="", changed=[])
    assert result["observed"] is True
    assert result["kind"] == "task-relevant-read-or-edit"
    assert result["epoch_upper"] is not None

    # an applied change is useful
    result = tracker.finalize(steps=[], reply="", changed=["shop/pricing.py"])
    assert result["observed"] is True and result["kind"] == "edit"

    # a question reply citing a workspace file is useful
    result = tracker.finalize(steps=[], changed=[],
                              reply="The tax is added in shop/pricing.py.")
    assert result["observed"] is True
    assert result["kind"] == "answer-cites-workspace-file"


def test_first_useful_action_unobservable_stays_null():
    tracker = runner.FirstUsefulActionTracker({"a.py"})
    result = tracker.finalize(steps=[], reply="nothing relevant", changed=[])
    assert result["observed"] is False
    assert result["epoch_lower"] is None and result["epoch_upper"] is None


# --------------------------------------------------------------------------- #
# Scorecard math
# --------------------------------------------------------------------------- #

def _scorecard_inputs():
    manifest, schedule, _ = _synthetic_manifest(repetitions=2)
    dev_cells = [c for c in schedule if c["lane"] == "development"]
    return manifest, schedule, dev_cells


def test_scorecard_counts_dedup_and_rates():
    manifest, schedule, dev_cells = _scorecard_inputs()
    cell_a, cell_b, cell_c = dev_cells[0], dev_cells[1], dev_cells[2]
    # cell_a: first attempt fails (graded), retry passes -> final pass, no first pass
    receipts = [
        _final_receipt(cell_a, manifest, passed=False, attempt_kind="primary",
                       retry_index=0, elapsed=3.0),
        _final_receipt(cell_a, manifest, passed=True, attempt_kind="retry",
                       retry_index=1, elapsed=4.0),
        # cell_b: passes first attempt
        _final_receipt(cell_b, manifest, passed=True, elapsed=5.0),
        # cell_c: graded failure, never retried
        _final_receipt(cell_c, manifest, passed=False, elapsed=2.0,
                       grading={"passed": False,
                                "failure_reason": "tests_failed"}),
    ]
    card = runner.build_scorecard(receipts, schedule, manifest)
    cell = next(c for c in card["cells"]
                if c["corpus"] == "development" and c["repetition"] == 0
                and c["context"] == 8192 and c["tier"] == "4B")
    # 32 scheduled roots in this cell key; 3 measured; dedup: cell_a counted once
    assert cell["coverage"]["scheduled"] == 32
    assert cell["roots_measured"] == 3
    assert cell["roots_attempted"] == 3
    assert cell["attempts"] == 4  # the retry attempt counts as an attempt
    assert cell["first_pass"] == 1  # only cell_b passed on its first attempt
    assert cell["final_passed"] == 2
    assert cell["roots_verified"] == 2
    assert cell["roots_failed"] == 1
    assert abs(cell["first_pass_rate"] - 1 / 3) < 1e-9
    assert abs(cell["final_rate"] - 2 / 3) < 1e-9
    # elapsed includes the failed first attempt and the retry
    assert abs(cell["elapsed_seconds"] - 14.0) < 1e-6
    hours = 14.0 / 3600.0
    assert abs(cell["verified_solves_per_hour"] - 2 / hours) < 1e-6
    # unknown token counters stay null; per-solve ratio undefined -> null
    assert cell["prompt_tokens_per_solve"] is None
    assert cell["cache_reuse_rate"] is None
    assert cell["peak_vram_gb"] is None


def test_scorecard_zero_solves_explicit_and_blocked_not_passes():
    manifest, schedule, dev_cells = _scorecard_inputs()
    cell_a = dev_cells[0]
    receipts = [_final_receipt(cell_a, manifest, passed=False)]
    card = runner.build_scorecard(receipts, schedule, manifest)
    cell = next(c for c in card["cells"]
                if c["corpus"] == "development" and c["tier"] == "4B"
                and c["context"] == 8192 and c["repetition"] == 0)
    assert cell["zero_solves"] is True
    assert cell["roots_verified"] == 0
    assert cell["verified_solves_per_hour"] == 0.0
    # blocked roots (scheduled but never attempted) are not passes and are
    # counted separately from measured failures
    assert cell["coverage"]["blocked"] == 31
    assert cell["roots_failed"] == 1  # the one measured failing root
    assert cell["coverage"]["measured"] == 1


def test_scorecard_percentiles_and_bootstrap():
    manifest, schedule, dev_cells = _scorecard_inputs()
    receipts = []
    for i, cell in enumerate(dev_cells[:6]):
        receipts.append(_final_receipt(
            cell, manifest, passed=i % 2 == 0,
            start=100.0 + i * 10, finish=100.0 + i * 10 + (i + 1) * 2,
            elapsed=(i + 1) * 2,
            tokens={"prompt": 100 * (i + 1), "output": 10, "cached": 50,
                    "missing": []}))
    card = runner.build_scorecard(receipts, schedule, manifest)
    cell = next(c for c in card["cells"]
                if c["corpus"] == "development" and c["tier"] == "4B"
                and c["context"] == 8192 and c["repetition"] == 0)
    root_elapsed = sorted((i + 1) * 2 for i in range(6))
    assert cell["p50_root_seconds"] == pytest.approx(
        runner.percentile(root_elapsed, 50))
    assert cell["p95_root_seconds"] == pytest.approx(
        runner.percentile(root_elapsed, 95))
    assert cell["prompt_tokens"] == sum(100 * (i + 1) for i in range(6))
    verified = cell["roots_verified"]
    assert verified == 3
    assert cell["prompt_tokens_per_solve"] == pytest.approx(
        sum(100 * (i + 1) for i in range(6)) / verified)
    assert cell["cache_reuse_rate"] == pytest.approx(
        sum(50 for _ in range(6)) / sum(100 * (i + 1) for i in range(6)))
    ci = cell["solves_per_hour_ci95"]
    assert ci[0] is not None and ci[1] is not None and ci[0] <= ci[1]
    # deterministic given the seed
    card2 = runner.build_scorecard(receipts, schedule, manifest)
    cell2 = next(c for c in card2["cells"]
                 if c["corpus"] == "development" and c["tier"] == "4B"
                 and c["context"] == 8192 and c["repetition"] == 0)
    assert cell2["solves_per_hour_ci95"] == ci


def test_percentile_helper():
    assert runner.percentile([], 50) is None
    assert runner.percentile([5.0], 95) == 5.0
    values = [1.0, 2.0, 3.0, 4.0]
    assert runner.percentile(values, 50) == pytest.approx(2.5)
    assert runner.percentile(values, 100) == 4.0


# --------------------------------------------------------------------------- #
# Build lane: real scaffold path enforcement + integration
# --------------------------------------------------------------------------- #

def test_run_build_task_uses_real_scaffold_path(monkeypatch, tmp_path):
    from pedacito import benchmarks
    seen = {}

    def spy(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(
            generation_rc=0, generation_error="",
            model_tests=SimpleNamespace(ok=True),
            rubric=SimpleNamespace(ok=True),
            repair_rounds=1, duration=2.5,
            requirement_ledger=[{"requirement": "calc.py", "state": "VERIFIED"}])

    monkeypatch.setattr(benchmarks, "run_benchmark", spy)
    result = runner.run_build_task({"id": "rpn_expression_calc"}, None, None,
                                   tmp_path, {"attempt_id": "att-1"})
    assert seen["generator"] is None  # never a synthetic generator for scored rows
    assert seen["benchmark_id"] == "rpn_expression_calc"
    # generation is pinned inside the per-attempt workspace
    assert seen["base_dir"] == str(tmp_path / "benchmarks")
    assert seen["model_timeout"] == runner.WALL_CLOCK_TIMEOUT_S
    assert seen["holdout_timeout"] == runner.GRADER_TIMEOUT_S
    assert result["passed"] is True
    assert result["repair_rounds"] == 1
    assert result["deliverables"] == ["calc.py"]


def test_run_build_task_no_false_success(monkeypatch, tmp_path):
    from pedacito import benchmarks

    def spy(**kwargs):
        return SimpleNamespace(
            generation_rc=1, generation_error="boom",
            model_tests=SimpleNamespace(ok=False),
            rubric=SimpleNamespace(ok=False),
            repair_rounds=0, duration=1.0, requirement_ledger=[])

    monkeypatch.setattr(benchmarks, "run_benchmark", spy)
    result = runner.run_build_task({"id": "ttl_lru_cache"}, None, None,
                                   tmp_path, {})
    assert result["passed"] is False
    assert result["generation_ok"] is False


def test_build_real_path_integration_with_synthetic_client(tmp_path):
    """End-to-end build machinery offline: injected deterministic generator
    (test-only), real model-test and holdout execution, honest verdict."""
    from pedacito import benchmarks
    from pedacito.config import Config

    def fake_generator(project_dir, cfg, client):
        (project_dir / "calc.py").write_text(
            "def rpn(tokens):\n"
            "    stack = []\n"
            "    for t in tokens.split():\n"
            "        if t in ('+', '-'):\n"
            "            b = stack.pop(); a = stack.pop()\n"
            "            stack.append(a + b if t == '+' else a - b)\n"
            "        else:\n"
            "            stack.append(float(t))\n"
            "    return stack[-1]\n\n"
            "if __name__ == '__main__':\n"
            "    import sys\n"
            "    print(rpn(sys.argv[1]))\n", encoding="utf-8")
        (project_dir / "test_calc.py").write_text(
            "from calc import rpn\n\n"
            "def test_rpn_basic():\n"
            "    assert rpn('2 3 +') == 5.0\n", encoding="utf-8")
        return 0

    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    client = ScriptedClient()
    result = benchmarks.run_benchmark(
        benchmark_id="rpn_expression_calc", cfg=cfg, client=client,
        base_dir=str(tmp_path), generator=fake_generator,
        model_timeout=60, holdout_timeout=60, log=lambda _msg: None)
    assert result.generation_rc == 0
    assert result.model_tests.ok is True     # the generated test really ran
    assert result.rubric.ok is False         # hidden rubric not satisfied
    # the runner-level verdict must therefore be failed, never a false pass
    mapped = {
        "passed": result.generation_rc == 0 and result.model_tests.ok
        and result.rubric.ok,
    }
    assert mapped["passed"] is False


# --------------------------------------------------------------------------- #
# Live execute-path contracts (regressions for the clock/isolation bugs)
# --------------------------------------------------------------------------- #

ISOLATION_ENV_KEYS = ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME",
                      "XDG_DATA_HOME", "XDG_CACHE_HOME")


def _save_isolation_env() -> dict:
    return {k: os.environ.get(k) for k in ISOLATION_ENV_KEYS}


def _restore_isolation_env(saved: dict) -> None:
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def test_execute_deps_default_clock_is_callable():
    """Regression: field(default_factory=time.monotonic) stored a float and
    deps.clock() raised TypeError on the live execute path (window cap)."""
    deps = runner.ExecuteDeps()
    assert callable(deps.clock)
    first = deps.clock()
    second = deps.clock()
    assert isinstance(first, float)
    assert second >= first


def test_execute_lane_with_default_clock_completes(tmp_path):
    """The live-like contract: execute_lane with the DEFAULT clock (no fake
    injection) must compute the window deadline and complete the lane."""
    manifest, schedule, errors = _synthetic_manifest()
    assert errors == []
    out = tmp_path / "out"
    calls = {"dev": 0, "build": 0}

    def run_dev(item, suite, client, cfg, workdir, meta):
        calls["dev"] += 1
        return {"passed": True}

    def run_build(item, client, cfg, workdir, meta):
        calls["build"] += 1
        return {"passed": True, "generation_ok": True, "model_tests_ok": True,
                "rubric_ok": True, "repair_rounds": 0, "duration": 1.0,
                "generation_error": "", "deliverables": []}

    deps = runner.ExecuteDeps(
        server=FakeServer(),
        make_client=lambda model_id, context: ScriptedClient(),
        make_cfg=lambda model_id, context: SimpleNamespace(),
        run_dev_task=run_dev,
        run_lh7_task=lambda task, client, cfg, workdir, meta: {
            "replies": "x", "steps": [], "changed": [], "turns": 1},
        run_build_task=run_build,
        # clock intentionally omitted: the default time.monotonic is used
    )
    summary = runner.execute_lane(manifest=manifest, schedule=schedule,
                                  lane="development", window_seconds=100000.0,
                                  resume=False, out=out,
                                  lh7_corpus={"tasks": []}, config={},
                                  deps=deps, instance=tmp_path / "inst")
    expected = sum(1 for c in schedule if c["lane"] == "development")
    builds = sum(1 for c in schedule
                 if c["lane"] == "development"
                 and c["task_key"].startswith("benchmark_build:"))
    assert summary["measured"] == expected
    # fixture tasks go through run_dev_task, builds through run_build_task
    assert calls["dev"] == expected - builds
    assert calls["build"] == builds
    assert summary["stop_reason"] is None


def test_build_live_deps_smoke_no_inference():
    """Live-deps smoke without inference: the full deps contract is callable
    and no environment is mutated when no instance is given."""
    manifest, _, errors = _synthetic_manifest()
    assert errors == []
    env_before = dict(os.environ)
    deps = runner.build_live_deps(manifest, {},
                                  runner.LemonadeServer(ENDPOINT))
    assert os.environ == env_before  # no instance -> no env mutation
    for attr in ("make_client", "make_cfg", "run_dev_task", "run_build_task",
                 "run_lh7_task", "sampler", "clock"):
        assert callable(getattr(deps, attr)), attr
    assert isinstance(deps.clock(), float)
    assert deps.server is not None


def test_build_live_deps_isolates_env_when_instance_given(tmp_path):
    saved = _save_isolation_env()
    try:
        manifest, _, _ = _synthetic_manifest()
        instance = tmp_path / "live-instance"
        deps = runner.build_live_deps(manifest, {},
                                      runner.LemonadeServer(ENDPOINT),
                                      instance=instance)
        assert os.environ["HOME"] == str(instance / "home")
        assert os.environ["XDG_CONFIG_HOME"] == str(instance / "config")
        assert os.environ["XDG_STATE_HOME"] == str(instance / "state")
        assert os.environ["XDG_DATA_HOME"] == str(instance / "data")
        assert os.environ["XDG_CACHE_HOME"] == str(instance / "cache")
        for name in ("home", "config", "state", "data", "cache"):
            assert (instance / name).is_dir()
        assert callable(deps.clock)
        assert isinstance(deps.clock(), float)
    finally:
        _restore_isolation_env(saved)


def test_isolate_environment_sets_home_and_xdg(tmp_path):
    saved = _save_isolation_env()
    try:
        instance = tmp_path / "iso"
        dirs = runner.isolate_environment(instance)
        assert set(dirs) == {"home", "config", "state", "data", "cache"}
        assert os.environ["XDG_CONFIG_HOME"] == str(instance / "config")
        assert os.environ["HOME"] == str(instance / "home")
        assert (instance / "home").is_dir()
    finally:
        _restore_isolation_env(saved)


class FakeTransport:
    """Records Lemonade requests and returns canned 2026.51.5-style responses.

    Installed as ``LemonadeServer.guarded`` so the load/unload/health request
    contracts can be asserted offline (no real server, no inference).
    """

    def __init__(self, *, load_result=None, loaded_model=None):
        self.calls: list[dict] = []
        self.load_result = load_result if load_result is not None else {
            "message": "Model loaded successfully", "status": "success"}
        self.loaded_model = loaded_model

    def request_json(self, url, *, data=None, timeout=10):
        self.calls.append({"url": url, "data": data})
        if url.endswith("/api/v1/load"):
            self.loaded_model = (data or {}).get("model_name")
            return dict(self.load_result)
        if url.endswith("/api/v1/health"):
            if self.loaded_model:
                return {"status": "ok", "model_loaded": self.loaded_model,
                        "all_models_loaded": [self.loaded_model]}
            return {"status": "ok", "model_loaded": None,
                    "all_models_loaded": []}
        if url.endswith("/api/v1/unload"):
            self.loaded_model = None
            return {"message": "All models unloaded successfully",
                    "status": "success"}
        return {}


def test_lemonade_load_sends_model_name_and_parses_success():
    """Regression for the live load bug: /api/v1/load must send `model_name`
    (Lemonade 2026.51.5 rejects `model_id` with missing_argument) and a
    successful load must be parsed from health as ok."""
    server = runner.LemonadeServer("http://127.0.0.1:11434")
    fake = FakeTransport()
    server.guarded = fake
    result = server.load("Qwen3.5-4B-3D-Coder-Q8_0", context=8192)
    load_calls = [c for c in fake.calls if c["url"].endswith("/api/v1/load")]
    assert load_calls, "no load request recorded"
    payload = load_calls[0]["data"]
    assert payload.get("model_name") == "Qwen3.5-4B-3D-Coder-Q8_0"
    assert "model_id" not in payload, "load must not send model_id"
    assert payload.get("context_length") == 8192
    assert result["ok"] is True
    assert result["loaded"] == "Qwen3.5-4B-3D-Coder-Q8_0"


def test_lemonade_load_reports_rejected_load_without_polling():
    """A rejected load (missing_argument) is reported ok=False immediately,
    without polling health for a model that will never appear."""
    server = runner.LemonadeServer("http://127.0.0.1:11434")
    fake = FakeTransport(load_result={
        "error": {"code": "missing_argument",
                  "message": "Missing required argument 'model_name'",
                  "type": "invalid_request_error"}})
    server.guarded = fake
    result = server.load("Qwen3.5-4B-3D-Coder-Q8_0", context=8192)
    assert result["ok"] is False
    assert "model_name" in result.get("load_error", "")
    health_calls = [c for c in fake.calls
                    if c["url"].endswith("/api/v1/health")]
    assert len(health_calls) == 1  # single error-path health, no polling


def test_lemonade_load_omits_context_when_none():
    server = runner.LemonadeServer("http://127.0.0.1:11434")
    fake = FakeTransport()
    server.guarded = fake
    server.load("Qwopus3.5-9B-Coder-GGUF-Q6_K")
    payload = [c for c in fake.calls
               if c["url"].endswith("/api/v1/load")][0]["data"]
    assert payload.get("model_name") == "Qwopus3.5-9B-Coder-GGUF-Q6_K"
    assert "context_length" not in payload


def test_build_live_deps_make_cfg_discovers_profile_subprocess():
    """Regression for the live config-path bug: pedacito.config freezes
    USER_CONFIG from XDG_CONFIG_HOME at import time, so isolation must precede
    the import or the written [profiles.local] is never discovered (and
    personal config would be reused). Verified in a fresh subprocess — the
    production-like ordering — offline (config.load performs no inference)."""
    bench_dir = str(HERE.parent)
    snippet = (
        "import sys, tempfile\n"
        "sys.path.insert(0, %r)\n"
        "from pathlib import Path\n"
        "from wp9309 import run as runner\n"
        "manifest = {'server': {'endpoint': 'http://127.0.0.1:11434'}}\n"
        "inst = Path(tempfile.mkdtemp(prefix='wp9309-livecfg-'))\n"
        "deps = runner.build_live_deps(manifest, {}, "
        "runner.LemonadeServer('http://127.0.0.1:11434'), instance=inst)\n"
        "import os\n"
        "assert os.environ['XDG_CONFIG_HOME'] == str(inst / 'config')\n"
        "cfg = deps.make_cfg('test-model', 8192)\n"
        "assert getattr(cfg, 'model', None) == 'test-model', cfg\n"
        "assert getattr(cfg, 'context_tokens', None) == 8192\n"
        "print('PROFILE_OK')\n" % bench_dir
    )
    proc = subprocess.run([sys.executable, "-c", snippet],
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-800:]
    assert "PROFILE_OK" in proc.stdout


# --------------------------------------------------------------------------- #
# Harness-result normalization + crash-safe receipt emission
# --------------------------------------------------------------------------- #

def _evalrun_shaped_row(passed: bool, **extra) -> dict:
    """A result shaped like the product evalrun.run_task metrics row: steps is
    an INT (len(tr.steps)) and there is no replies/reply/changed key."""
    row = {"id": "task-00", "fixture": "pyshop", "kind": "edit", "hard": False,
           "passed": passed, "steps": 3, "seconds": 1.5, "calls": 3,
           "prompt_tokens": 300, "completion_tokens": 50, "cached_tokens": 0,
           "repair_calls": 0, "search_mismatches": 0, "tests_ok": True,
           "failure": "" if passed else "tests_failed"}
    row.update(extra)
    return row


def _run_dev_cell(tmp_path, dev_result, monkeypatch=None, cell=None):
    manifest, schedule, _ = _synthetic_manifest()
    cell = cell or next(c for c in schedule if c["lane"] == "development"
                        and c["task_key"].startswith("eval_fixture:"))
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps, calls = _deps(server=FakeServer(), dev_result=dev_result)
    events: list[dict] = []
    if monkeypatch is not None:
        def boom(*args, **kwargs):
            raise RuntimeError("composition boom")
        monkeypatch.setattr(runner.FirstUsefulActionTracker, "finalize", boom)
    result = runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                                 events=events, lh7_corpus={"tasks": []},
                                 config={}, instance=tmp_path / "inst",
                                 bwrap_enabled=False, deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    return result, receipts, events, manifest, schedule


def test_eval_fixture_int_steps_produces_measured_receipt(tmp_path):
    """Regression: the product evalrun row carries steps as an int and no
    reply/changed. Normalization must not iterate the int; a measured receipt
    is written with the int steps surfaced safely, and nothing crashes."""
    result, receipts, events, _, _ = _run_dev_cell(
        tmp_path, lambda count, item: _evalrun_shaped_row(True))
    assert result["status"] == "measured"
    assert result["passed"] is True
    assert len(receipts) == 1
    rec = receipts[0]
    assert rec["receipt_kind"] == "attempt-final"
    assert rec["finished"] is True
    assert rec["grading"]["passed"] is True
    # the int steps count is surfaced, never iterated
    assert rec["harness_metrics"]["steps"] == 3
    # first-useful stays honestly unobservable (no step list) without crashing
    assert rec["first_useful_action"]["observed"] is False
    assert not any(e["event"] in ("cell-crash", "attempt-crash-fallback")
                   for e in events)


def test_eval_fixture_int_steps_failed_receipt_no_retry(tmp_path):
    """A graded failure (not a timeout) with int steps yields one measured
    failed receipt and is never retried."""
    result, receipts, events, _, _ = _run_dev_cell(
        tmp_path, lambda count, item: _evalrun_shaped_row(False))
    assert result["status"] == "measured"
    assert result["passed"] is False
    assert result["retries_used"] == 0
    assert len(receipts) == 1
    rec = receipts[0]
    assert rec["grading"]["passed"] is False
    assert rec["grading"]["failure_reason"] == "tests_failed"
    assert not any(e["event"] in ("cell-crash", "attempt-crash-fallback")
                   for e in events)


def test_eval_fixture_int_steps_lane_summary_counts(tmp_path):
    """Through execute_lane: int-steps rows produce measured receipts and a
    correct summary, with no cell-crash event."""
    manifest, schedule, _ = _synthetic_manifest()
    out = tmp_path / "out"
    deps, calls = _deps(
        server=FakeServer(),
        dev_result=lambda count, item: _evalrun_shaped_row(True))
    summary = runner.execute_lane(manifest=manifest, schedule=schedule,
                                  lane="development", window_seconds=100000.0,
                                  resume=False, out=out,
                                  lh7_corpus={"tasks": []}, config={},
                                  deps=deps, instance=tmp_path / "inst")
    expected = sum(1 for c in schedule if c["lane"] == "development")
    assert summary["stop_reason"] is None
    assert summary["measured"] == expected
    assert summary["passed"] == expected
    assert summary["failed"] == 0
    events, _ = runner.read_jsonl(out / "events.jsonl")
    assert not any(e["event"] == "cell-crash" for e in events)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    assert len(receipts) == expected


def test_post_harness_composition_crash_emits_failed_receipt(tmp_path,
                                                             monkeypatch):
    """Regression: if anything after the harness try block raises (here the
    first-useful tracker), execute_cell must still emit a failed receipt via
    its last-resort guarantee — never zero receipts for an attempted cell."""
    result, receipts, events, _, _ = _run_dev_cell(
        tmp_path, lambda count, item: _evalrun_shaped_row(True),
        monkeypatch=monkeypatch)
    assert result["status"] == "failed"
    assert len(receipts) >= 1  # a failed receipt, not zero
    rec = receipts[0]
    assert rec["receipt_kind"] == "attempt-final"
    assert rec["finished"] is True
    assert rec["status"] == "failed"
    assert rec["grading"]["passed"] is False
    assert rec["grading"].get("composition_crash") is True
    assert "attempt-crash-fallback" in rec.get("missing_flags", [])
    assert any(e["event"] == "attempt-crash-fallback" for e in events)
    # no lane-level cell-crash: execute_cell contained the crash
    assert not any(e["event"] == "cell-crash" for e in events)


# --------------------------------------------------------------------------- #
# Comparator blocked/ready behavior
# --------------------------------------------------------------------------- #

def test_resolve_arms_comparator_blocked_by_default():
    comparators = {
        "pi": {"status": "BLOCKED_UNAVAILABLE", "compatible": False},
        "opencode": {"status": "BLOCKED_INCOMPATIBLE", "compatible": False},
        "aider": {"status": "BLOCKED_UNAVAILABLE", "compatible": False},
    }
    arms = runner.resolve_arms(comparators, {})
    assert arms["development"] == ["candidate"]
    assert arms["lh7"] == ["candidate", "baseline_v092"]


def test_resolve_arms_comparator_ready_only_with_verified_profile():
    ready = {"opencode": {"status": "READY", "compatible": True}}
    arms = runner.resolve_arms(ready, {})
    assert arms["lh7"] == ["candidate", "baseline_v092"]  # no env -> not scheduled
    # WP9309-D09/D10 (Repair 2 behavior change): a bare path STRING is an
    # unverified environment and never schedules the arm — only the full
    # strict dict schema does (comparator arms: command + binary_sha256 +
    # version). The prior assertion ("bare string schedules") contradicted
    # the diagnosis.
    verified_env = {"opencode": {"command": ["opencode-cli"],
                                 "binary_sha256": "a" * 64,
                                 "version": "2.5.1",
                                 "adapter": "opencode"}}
    arms = runner.resolve_arms(ready, {"opencode": "/venvs/opencode"})
    assert "opencode" not in arms["lh7"]  # bare path: unverified, not scheduled
    verification = {"opencode": {"verified": True}}
    arms = runner.resolve_arms(ready, verified_env, verification)
    assert "opencode" in arms["lh7"]
    # READY without compatibility never schedules
    arms = runner.resolve_arms({"opencode": {"status": "READY",
                                             "compatible": False}},
                               verified_env, verification)
    assert "opencode" not in arms["lh7"]
    # READY+compatible without bench-side verification never schedules
    arms = runner.resolve_arms(ready, verified_env, {})
    assert "opencode" not in arms["lh7"]
    # optional published v0.9.5 arm only with a verified dict env
    v095_env = {"baseline_v095": {"command": ["true"],
                                  "wheel_sha256":
                                  runner.BASELINE_V095_WHEEL_SHA256,
                                  "version": "0.9.5"}}
    arms = runner.resolve_arms({}, {"baseline_v095": "/venvs/v095"})
    assert "baseline_v095" not in arms["lh7"]  # bare path: not scheduled
    arms = runner.resolve_arms({}, v095_env)
    assert "baseline_v095" in arms["lh7"]


# --------------------------------------------------------------------------- #
# Isolation controls: env, endpoint, guarded HTTP
# --------------------------------------------------------------------------- #

def test_env_isolation_detects_proxies_and_credentials():
    assert runner.check_env_isolation({}) == []
    problems = runner.check_env_isolation({
        "HTTP_PROXY": "http://evil:8080",
        "OPENAI_API_KEY": "sk-test",
    })
    assert any("proxy" in p for p in problems)
    assert any("credential" in p for p in problems)


def test_guarded_http_refuses_non_loopback():
    with pytest.raises(runner.ForbiddenTrafficError):
        runner.GuardedHTTP("http://example.com:11434")
    guarded = runner.GuardedHTTP(ENDPOINT)
    assert guarded.allows("http://127.0.0.1:11434/api/v1/health")
    assert not guarded.allows("http://192.168.1.5:11434/api/v1/health")
    assert not guarded.allows("https://127.0.0.1:11434/api/v1/health")
    assert not guarded.allows("http://evil.example/api")
    with pytest.raises(runner.ForbiddenTrafficError):
        guarded.request_json("http://evil.example/api")


def test_evidence_must_live_outside_repo():
    with pytest.raises(SystemExit):
        runner._require_outside_repo(REPO_ROOT / "bench" / "wp9309" / "evidence")


# --------------------------------------------------------------------------- #
# Preflight sandbox proof (real bwrap on this host; skipped when absent)
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(not shutil.which("bwrap"), reason="bwrap not installed")
def test_bwrap_sandbox_enforcement():
    result = runner.bwrap_smoke()
    assert result["available"] is True
    names = {c["name"]: c["ok"] for c in result["checks"]}
    assert names["sandbox-starts"] is True
    assert names["network-denied"] is True
    assert names["ro-bind-enforced"] is True
    assert names["tmpfs-writable"] is True
    assert result["ok"] is True


# --------------------------------------------------------------------------- #
# Verify
# --------------------------------------------------------------------------- #

def test_verify_run_reports_coverage_and_integrity(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    out = tmp_path / "out"
    out.mkdir(parents=True)
    runner.atomic_write_json(out / "manifest.json", manifest)
    runner.atomic_write_json(out / "schedule.json",
                             {"seed": runner.SEED, "cells": schedule})
    log = runner.AttemptLog(out / "attempts.jsonl")
    cell = schedule[0]
    log.append(_final_receipt(cell, manifest))
    # a receipt tampered AFTER its hash was stamped: valid JSON, bad hash
    tampered = _final_receipt(schedule[1], manifest)
    tampered["grading"]["passed"] = False
    with open(out / "attempts.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(tampered, sort_keys=True) + "\n")
    verification = runner.verify_run(manifest, schedule, out)
    names = {c["name"]: c for c in verification["checks"]}
    assert names["manifest-integrity"]["ok"] is True
    assert names["receipt-hashes"]["ok"] is False
    assert names["coverage"]["ok"] is True
    assert verification["coverage"]["measured_cells"] == 1
    assert verification["coverage"]["quarantined_receipts"] == 1
    assert (out / "verification.json").is_file()


# --------------------------------------------------------------------------- #
# REPAIR 1 regressions (Gemini Neon Medium FAIL findings F01-F09)
# --------------------------------------------------------------------------- #

def _dev_cell(schedule, prefix):
    return next(c for c in schedule if c["lane"] == "development"
                and c["task_key"].startswith(prefix))


# ----- F01: arm dispatch — never run candidate code for a non-candidate arm
def test_baseline_arm_unconfigured_blocks_without_candidate_harness(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "lh7"
                and c["arm"] == "baseline_v092")
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps, calls = _deps(lh7_result={"replies": "done", "steps": [],
                                    "changed": [], "turns": 1})
    events = []
    result = runner.execute_cell(
        cell, manifest=manifest, deps=deps, log=log, events=events,
        lh7_corpus={"tasks": _synthetic_lh7_tasks()}, config={},
        instance=tmp_path / "inst", bwrap_enabled=False, deadline=1e9)
    assert result["status"] == "blocked"
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    rec = receipts[0]
    assert rec["receipt_kind"] == "attempt-blocked"
    assert rec["blocked_reason"] == "baseline_v092-arm-unconfigured"
    assert rec["arm"] == "baseline_v092"
    assert not rec["finished"]
    # the candidate harness must NEVER be invoked for an unconfigured baseline
    assert calls["lh7"] == 0
    assert calls["dev"] == 0
    assert any(e["event"] == "arm-blocked" for e in events)


def test_configured_baseline_arm_dispatches_and_stamps_artifact(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "lh7"
                and c["arm"] == "baseline_v092")
    config = {"environments": {"baseline_v092": {
        "command": ["true"], "wheel_sha256": "deadbeef", "version": "0.9.2"}}}
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps, calls = _deps(lh7_result={"replies": "done", "steps": [],
                                    "changed": [], "turns": 1})
    dispatched = []

    def fake_isolated(arm_spec, adapter, payload, kind, client, cfg,
                      workdir, meta):
        dispatched.append((arm_spec["artifact"]["arm"], kind))
        return {"replies": "done", "steps": [], "changed": [], "turns": 1}

    deps.run_isolated_arm = fake_isolated
    events = []
    result = runner.execute_cell(
        cell, manifest=manifest, deps=deps, log=log, events=events,
        lh7_corpus={"tasks": _synthetic_lh7_tasks()}, config=config,
        instance=tmp_path / "inst", bwrap_enabled=False, deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    rec = receipts[0]
    assert dispatched  # the isolated runner was dispatched
    assert calls["lh7"] == 0  # candidate harness NOT invoked
    assert rec["arm"] == "baseline_v092"
    # the receipt stamps the baseline's ACTUAL artifact identity, not candidate
    assert rec["artifact"]["wheel_sha256"] == "deadbeef"
    assert result["status"] == "measured"


# ----- F02: LH7 git baseline so replace_and_stage succeeds
def test_lh7_replace_and_stage_succeeds_with_git_baseline(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["task_key"] == "lh7:LH7-01"
                and c["arm"] == "candidate")
    lh7_corpus = {"tasks": [{
        "id": "LH7-01", "category": "interrupted_work_recovery",
        "turns": ["do the thing"],
        "repo_fixture": {"files": {"app/main.py": "x = 1\n"},
                         "dirty_git_ops": [{"op": "replace_and_stage",
                                            "path": "app/main.py",
                                            "content": "x = 2\n"}]},
        "external_checks": {
            "holdout_script": "import pathlib; "
                              "assert pathlib.Path('app/main.py').is_file()",
            "preserve_paths": [], "forbid_edit_paths": [],
            "expected_answer_assertions": {}},
        "human_intent_rubric": ["r"],
    }]}
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps, calls = _deps(lh7_result={"replies": "done", "steps": [],
                                    "changed": [], "turns": 1})
    events = []
    instance = tmp_path / "inst"
    result = runner.execute_cell(
        cell, manifest=manifest, deps=deps, log=log, events=events,
        lh7_corpus=lh7_corpus, config={"sandbox": {"bwrap_enabled": False}},
        instance=instance, bwrap_enabled=False, deadline=1e9)
    # replace_and_stage now succeeds because a git baseline repo exists
    assert result["status"] == "measured"
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    assert receipts[0]["status"] != "blocked"
    safe = cell["cell_id"].replace("|", "_").replace(":", "_")
    ws = instance / "work" / f"{safe}#att0"
    assert (ws / ".git").is_dir()
    staged = subprocess.run(["git", "diff", "--cached", "--name-only"],
                            cwd=str(ws), capture_output=True, text=True)
    assert "app/main.py" in staged.stdout


# ----- F03: validate receipts before scoring
def test_validate_attempts_for_scoring_quarantines_invalid():
    manifest, schedule, _ = _synthetic_manifest()
    good = _final_receipt(schedule[0], manifest, passed=True)
    bad_hash = _final_receipt(schedule[1], manifest, passed=True)
    bad_hash["grading"]["passed"] = False  # tampered after stamping
    wrong_run = _final_receipt(schedule[2], manifest, passed=True,
                               run_id="other-run")
    bad_digest = _final_receipt(schedule[3], manifest, passed=True,
                                fixture_sha="deadbeef")
    valid, quarantined = runner.validate_attempts_for_scoring(
        [good, bad_hash, wrong_run, bad_digest], manifest)
    assert len(valid) == 1
    assert len(quarantined) == 3
    all_reasons = " ".join(r for rec in quarantined
                           for r in rec["quarantine_reasons"])
    assert "hash mismatch" in all_reasons
    assert "cross-run" in all_reasons
    assert "fixture digest" in all_reasons


def test_cmd_report_excludes_invalid_receipts(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    out = tmp_path / "out"
    out.mkdir(parents=True)
    runner.atomic_write_json(out / "manifest.json", manifest)
    runner.atomic_write_json(out / "schedule.json",
                             {"seed": runner.SEED, "cells": schedule})
    valid = _final_receipt(schedule[0], manifest, passed=True)
    bad = _final_receipt(schedule[1], manifest, passed=True)
    bad["grading"]["passed"] = False  # corrupt: hash no longer matches
    with open(out / "attempts.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(valid, sort_keys=True) + "\n")
        handle.write(json.dumps(bad, sort_keys=True) + "\n")
    args = SimpleNamespace(manifest=str(out / "manifest.json"), out=str(out),
                           v095="")
    assert runner.cmd_report(args) == 0
    sc = json.loads((out / "scorecard.json").read_text())
    assert sc["excluded_receipts"]["total_read"] == 2
    assert sc["excluded_receipts"]["scored"] == 1
    assert sc["excluded_receipts"]["quarantined_invalid"] == 1
    assert (out / "quarantine.jsonl").is_file()


# ----- F04: scorecard aggregation correctness
def test_retry_passing_pending_stays_unverified():
    manifest, schedule, _ = _synthetic_manifest()
    cell = schedule[0]
    primary = _final_receipt(cell, manifest, passed=False, retry_index=0,
                             attempt_kind="primary",
                             grading={"passed": False, "failure_reason": "x"})
    retry = _final_receipt(cell, manifest, passed=True, retry_index=1,
                           attempt_kind="retry",
                           grading={"passed": True,
                                    "pending_human_review": True,
                                    "verified": False})
    card = runner.build_scorecard([primary, retry], [cell], manifest)
    b = card["cells"][0]
    assert b["roots_measured"] == 1
    assert b["roots_verified"] == 0  # a retry passing PENDING stays unverified
    assert b["pending_human_review"] == 1
    assert b["final_passed"] == 1


def test_retry_totals_aggregate_tokens_memory_repairs():
    manifest, schedule, _ = _synthetic_manifest()
    cell = schedule[0]
    primary = _final_receipt(cell, manifest, passed=False, retry_index=0,
                             attempt_kind="primary",
                             tokens={"prompt": 100, "output": 10,
                                     "cached": 20, "missing": []},
                             grading={"passed": False})
    primary["counters"]["model_repairs"] = 2
    primary["memory"]["peak_vram_gb"] = 4.0
    retry = _final_receipt(cell, manifest, passed=True, retry_index=1,
                           attempt_kind="retry",
                           tokens={"prompt": 200, "output": 20,
                                   "cached": 30, "missing": []},
                           grading={"passed": True})
    retry["counters"]["model_repairs"] = 3
    retry["memory"]["peak_vram_gb"] = 6.0
    card = runner.build_scorecard([primary, retry], [cell], manifest)
    b = card["cells"][0]
    # tokens/repairs aggregate across ALL finished attempts; memory is a max
    assert b["prompt_tokens"] == 300
    assert b["output_tokens"] == 30
    assert b["cached_tokens"] == 50
    assert b["model_repairs"] == 5
    assert b["peak_vram_gb"] == 6.0


def test_blocked_load_elapsed_included():
    manifest, schedule, _ = _synthetic_manifest()
    cell = schedule[0]
    blocked = _final_receipt(cell, manifest, passed=False, finished=False,
                             receipt_kind="attempt-blocked", elapsed=10.0,
                             grading={"passed": False})
    measured = _final_receipt(cell, manifest, passed=True, elapsed=5.0,
                              grading={"passed": True})
    card = runner.build_scorecard([blocked, measured], [cell], manifest)
    b = card["cells"][0]
    # elapsed includes the blocked load/swap time plus the measured attempt
    assert b["elapsed_seconds"] == 15.0
    assert b["roots_measured"] == 1
    assert b["attempts"] == 2


def test_solves_per_hour_ci_units():
    # a single verified root in 60s => 60 solves/hour; CI collapses to that
    lo, hi = runner.bootstrap_solves_per_hour([(1.0, 60.0)])
    assert lo == pytest.approx(60.0)
    assert hi == pytest.approx(60.0)
    lo2, hi2 = runner.bootstrap_solves_per_hour([(1.0, 1800.0), (0.0, 1800.0)])
    assert lo2 is not None and hi2 is not None and lo2 <= hi2
    # deterministic given the seed
    a = runner.bootstrap_solves_per_hour([(1.0, 60.0), (0.0, 120.0)])
    b = runner.bootstrap_solves_per_hour([(1.0, 60.0), (0.0, 120.0)])
    assert a == b


# ----- F05: no redundant_calls proxy; build model_repairs from repair_rounds
def test_redundant_calls_not_proxied_from_search_mismatches(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    cell = _dev_cell(schedule, "eval_fixture:")
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")

    def row(count, item):
        return {"id": item["id"], "passed": True, "steps": 3,
                "search_mismatches": 5, "repair_calls": 2}

    deps, calls = _deps(server=FakeServer(), dev_result=row)
    events = []
    runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                        events=events, lh7_corpus={"tasks": []}, config={},
                        instance=tmp_path / "inst", bwrap_enabled=False,
                        deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    rec = receipts[0]
    # redundant_calls is NEVER proxied from search_mismatches
    assert rec["counters"]["redundant_calls"] is None
    assert "redundant-calls-unobservable" in rec["missing_flags"]
    # repair_calls is a genuine model-repair observation
    assert rec["counters"]["model_repairs"] == 2
    # the raw metric is surfaced but not used as a redundancy proxy
    assert rec["harness_metrics"]["search_mismatches"] == 5


def test_build_model_repairs_from_repair_rounds(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    cell = _dev_cell(schedule, "benchmark_build:")
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps, calls = _deps(server=FakeServer(), build_result={
        "passed": True, "generation_ok": True, "model_tests_ok": True,
        "rubric_ok": True, "repair_rounds": 3, "duration": 1.0,
        "generation_error": "", "deliverables": []})
    events = []
    runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                        events=events, lh7_corpus={"tasks": []}, config={},
                        instance=tmp_path / "inst", bwrap_enabled=False,
                        deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    rec = receipts[0]
    # build model_repairs comes from repair_rounds (not dropped to null)
    assert rec["counters"]["model_repairs"] == 3


# ----- F06: live execution strips proxy/credential env
def test_isolate_environment_strips_proxy_and_credentials(tmp_path):
    keys = ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME",
            "XDG_CACHE_HOME", "HTTP_PROXY", "HTTPS_PROXY", "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY")
    saved = {k: os.environ.get(k) for k in keys}
    try:
        os.environ["HTTP_PROXY"] = "http://evil:8080"
        os.environ["OPENAI_API_KEY"] = "sk-test"
        # detection: check_env_isolation flags them
        problems = runner.check_env_isolation(dict(os.environ))
        assert any("proxy" in p for p in problems)
        assert any("credential" in p for p in problems)
        # isolation strips them for live execution
        runner.isolate_environment(tmp_path / "iso")
        assert "HTTP_PROXY" not in os.environ
        assert "OPENAI_API_KEY" not in os.environ
        assert os.environ["XDG_CONFIG_HOME"].endswith("config")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ----- F07: collect_hardware reads PCI identity from the right sysfs path
def test_collect_hardware_reads_pci_identity_from_fake_sysfs(tmp_path):
    drm = tmp_path / "drm"
    dev = drm / "card0" / "device"
    dev.mkdir(parents=True)
    (dev / "vendor").write_text("0x1002\n")
    (dev / "device").write_text("0x7900\n")
    (dev / "revision").write_text("0x00\n")
    (dev / "mem_info_vram_total").write_text("25769803776\n")
    hw = runner.collect_hardware(drm_root=drm)
    assert hw["gpus"]
    g = hw["gpus"][0]
    assert g["vendor"] == "0x1002"
    assert g["device"] == "0x7900"
    assert g["vram_total_bytes"] == 25769803776


# ----- F08: wall-clock cap enforced + deadline checked between retries
def test_wall_clock_timeout_recorded_as_timeout(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    cell = _dev_cell(schedule, "eval_fixture:")
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps, calls = _deps(server=FakeServer(), dev_result={"passed": True})

    def always_timeout(fn, t):
        raise runner.WallClockTimeout("cap exceeded")

    deps.run_with_timeout = always_timeout
    events = []
    runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                        events=events, lh7_corpus={"tasks": []}, config={},
                        instance=tmp_path / "inst", bwrap_enabled=False,
                        deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    assert receipts
    assert all(r["grading"]["failure_reason"] == "timeout" for r in receipts)
    # timeout is an eligible infrastructure failure → retried to the cap
    assert len(receipts) == runner.RETRY_CAP + 1


def test_default_run_with_timeout_enforces_cap():
    with pytest.raises(runner.WallClockTimeout):
        runner._default_run_with_timeout(lambda: time.sleep(0.3), 0.05)


def test_deadline_between_retries_stops(tmp_path):
    manifest, schedule, _ = _synthetic_manifest()
    cell = _dev_cell(schedule, "eval_fixture:")
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps, calls = _deps(
        server=FakeServer(), clock=FakeClock(),
        dev_result=lambda count, item: {"passed": False,
                                        "failure": "timeout"})
    events = []
    result = runner.execute_cell(
        cell, manifest=manifest, deps=deps, log=log, events=events,
        lh7_corpus={"tasks": []}, config={}, instance=tmp_path / "inst",
        bwrap_enabled=False, deadline=0.0)  # window already ended
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    assert len(receipts) == 1  # no retry started after the deadline
    assert result["retries_used"] == 0


# ----- F09: tier band mapping + freeze cross-check wiring
def test_tier_band_mapping():
    assert runner._tier_band("Qwen3.5-4B-3D-Coder-Q8_0") == "tiny"
    assert runner._tier_band("Qwopus3.5-9B-Coder-GGUF-Q6_K") == "small"
    assert runner._tier_band("Qwen3-14B-GGUF-Q4_K_M") == "medium"
    assert runner._tier_band("Qwen3.8-27B-GSQ-RCO-IQ3_S") == "large"
    assert runner._tier_band("Qwen4-35B-A3B-GGUF-UD-IQ4_XS") == "large"


def test_cmd_freeze_fails_on_registry_mismatch(tmp_path, monkeypatch):
    frozen_manifest = {"tasks": {"items": [{
        "task_key": "eval_fixture:task-00", "suite": "eval_fixture",
        "id": "task-00", "fixture_sha256": "fx00", "grader_sha256": "gr00",
        "task_sha256": "tk00"}]}}
    tampered_registry = {"items": [{
        "task_key": "eval_fixture:task-99", "suite": "eval_fixture",
        "id": "task-99", "fixture_sha256": "xx", "grader_sha256": "yy",
        "task_sha256": "zz"}]}
    monkeypatch.setattr(runner, "load_config",
                        lambda path: {"paths": {
                            "development_manifest": "/fake/dev.json"}})
    monkeypatch.setattr(runner, "verify_development_manifest_file",
                        lambda p: (frozen_manifest, []))
    monkeypatch.setattr(runner, "load_development_registry",
                        lambda: (tampered_registry, []))
    args = SimpleNamespace(config="/fake/config.toml",
                           out=str(tmp_path / "freeze-out"), force=False,
                           run_id="t", phase="development-calibration",
                           skip_weight_hashes=True)
    assert runner.cmd_freeze(args) == 2

# --------------------------------------------------------------------------- #
# WP-9309 REPAIR 2 regressions (readiness diagnosis findings D01-D16)
#
# All offline: fake CLIs/venvs/wheels, temp files, mocked processes/clocks.
# No inference, no network, no hosted calls.
# --------------------------------------------------------------------------- #

from wp9309 import opencode_adapter  # noqa: E402


def _strip_comparator_env(monkeypatch):
    """Remove personal OPENCODE_*/OPENCHAMBER_* vars for hermetic tests."""
    for name in list(os.environ):
        if any(name.startswith(prefix)
               for prefix in runner.COMPARATOR_ENV_PREFIXES):
            monkeypatch.delenv(name, raising=False)


def _write_fake_cli(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


# ----- D01: no REPO_ROOT sys.path shadowing; wheel-vs-source identity ----- #

def test_runner_source_has_no_repo_root_sys_path_insertion():
    """WP9309-D01: the production runner must never insert the repository
    root into sys.path (that let an editable source tree shadow the installed
    candidate wheel). Test-only path setup lives in this file."""
    source = (HERE / "run.py").read_text(encoding="utf-8")
    assert "sys.path.insert" not in source
    assert "REPO_ROOT" not in source
    assert hasattr(runner, "RUNNER_PATH")
    assert runner.RUNNER_FILE_SHA256 and len(runner.RUNNER_FILE_SHA256) == 64


def _fake_wheel_venv(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a --without-pip venv and unpack a fake candidate wheel into its
    site-packages. Returns (venv_python, site_packages, wheel_sha256)."""
    venv_dir = tmp_path / "candidate-venv"
    proc = subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(venv_dir)],
        capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-400:]
    venv_python = venv_dir / "bin" / "python"
    site_packages = subprocess.run(
        [str(venv_python), "-c",
         "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True, text=True, timeout=60).stdout.strip()
    # build a fake wheel (zip) and unpack it into site-packages
    import zipfile
    wheel_path = tmp_path / "pedacito-9.9.9-py3-none-any.whl"
    init_src = '"""fake candidate wheel"""\n__version__ = "9.9.9-fake-wheel"\n'
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr("pedacito/__init__.py", init_src)
        zf.writestr("pedacito-9.9.9.dist-info/METADATA",
                    "Metadata-Version: 2.1\nName: pedacito\nVersion: 9.9.9\n")
        zf.writestr("pedacito-9.9.9.dist-info/WHEEL",
                    "Wheel-Version: 1.0\nGenerator: wp9309-test\n")
    with zipfile.ZipFile(wheel_path) as zf:
        zf.extractall(site_packages)
    return venv_python, site_packages, runner.sha256_file(wheel_path)


_PROBE_SCRIPT = (
    "import importlib.util, json, sys\n"
    "spec = importlib.util.spec_from_file_location('wp9309_probe', sys.argv[1])\n"
    "mod = importlib.util.module_from_spec(spec)\n"
    "sys.modules['wp9309_probe'] = mod\n"
    "spec.loader.exec_module(mod)\n"
    "ident = mod.collect_candidate_identity(json.loads(sys.argv[2]))\n"
    "print(json.dumps({'version': ident['version'],\n"
    "                  'import_path': ident['import_path'],\n"
    "                  'wheel_sha256': ident['wheel_sha256'],\n"
    "                  'missing_flags': ident['missing_flags'],\n"
    "                  'resolves_to_repo_tree': ident['resolves_to_repo_tree'],\n"
    "                  'install_mode': ident['install_mode']}))\n"
)


def test_repo_runner_imports_wheel_not_source(tmp_path):
    """WP9309-D01: the repo runner, loaded from a neutral cwd under a venv
    with the fake candidate wheel, imports the WHEEL — never the repo source
    tree (the old REPO_ROOT sys.path insertion shadowed the wheel)."""
    venv_python, site_packages, wheel_sha = _fake_wheel_venv(tmp_path)
    neutral = tmp_path / "neutral-cwd"
    neutral.mkdir()
    probe = tmp_path / "probe.py"
    probe.write_text(_PROBE_SCRIPT, encoding="utf-8")
    config = json.dumps({"candidate": {"wheel_path": str(tmp_path /
                          "pedacito-9.9.9-py3-none-any.whl"),
                          "wheel_sha256": wheel_sha}})
    proc = subprocess.run(
        [str(venv_python), str(probe), str(HERE / "run.py"), config],
        capture_output=True, text=True, timeout=120, cwd=str(neutral))
    assert proc.returncode == 0, proc.stderr[-600:]
    ident = json.loads(proc.stdout.strip().splitlines()[-1])
    assert ident["version"] == "9.9.9-fake-wheel"
    assert ident["import_path"].startswith(site_packages)
    assert str(REPO_ROOT) not in ident["import_path"]
    assert ident["wheel_sha256"] == wheel_sha
    assert ident["resolves_to_repo_tree"] is False
    assert ident["install_mode"] == "installed"
    assert ident["missing_flags"] == []


def test_runner_copy_outside_repo_keeps_identity_and_boundary(tmp_path):
    """WP9309-D01: an immutable runner copy outside the repo keeps working and
    the configured source-repo roots drive the outside-repo evidence checks."""
    venv_python, site_packages, wheel_sha = _fake_wheel_venv(tmp_path)
    copy_dir = tmp_path / "runner-copy"
    copy_dir.mkdir()
    shutil.copy(HERE / "run.py", copy_dir / "run.py")
    shutil.copy(HERE / "opencode_adapter.py",
                copy_dir / "opencode_adapter.py")
    neutral = tmp_path / "neutral-cwd"
    neutral.mkdir()
    probe = tmp_path / "probe.py"
    probe.write_text(_PROBE_SCRIPT, encoding="utf-8")
    config = json.dumps({"candidate": {
        "wheel_path": str(tmp_path / "pedacito-9.9.9-py3-none-any.whl"),
        "wheel_sha256": wheel_sha,
        "source_repo_root": str(REPO_ROOT)}})
    proc = subprocess.run(
        [str(venv_python), str(probe), str(copy_dir / "run.py"), config],
        capture_output=True, text=True, timeout=120, cwd=str(neutral))
    assert proc.returncode == 0, proc.stderr[-600:]
    ident = json.loads(proc.stdout.strip().splitlines()[-1])
    assert ident["version"] == "9.9.9-fake-wheel"
    assert ident["resolves_to_repo_tree"] is False
    # configured root drives the evidence boundary even from the copy
    with pytest.raises(SystemExit):
        runner._require_outside_repo(REPO_ROOT / "evidence",
                                     roots=[REPO_ROOT])
    runner._require_outside_repo(tmp_path / "evidence-outside",
                                 roots=[REPO_ROOT])


# ----- D02: candidate wheel provenance + final fail-closed gates ----- #

def test_candidate_identity_records_wheel_provenance(tmp_path):
    """WP9309-D02: identity records wheel path/SHA/size, dist version, runner
    hash, config hash and missing flags — not just version/import path."""
    wheel = tmp_path / "candidate.whl"
    wheel.write_bytes(b"fake-wheel-bytes")
    wheel_sha = runner.sha256_file(wheel)
    config = {"candidate": {"wheel_path": str(wheel),
                            "wheel_sha256": wheel_sha}}
    identity = runner.collect_candidate_identity(config,
                                                 config_sha256="c" * 64)
    assert identity["wheel_path"] == str(wheel)
    assert identity["wheel_sha256"] == wheel_sha
    assert identity["wheel_size_bytes"] == wheel.stat().st_size
    assert identity["runner_file_sha256"] == runner.RUNNER_FILE_SHA256
    assert identity["runner_version"] == runner.RUNNER_VERSION
    assert identity["config_sha256"] == "c" * 64
    assert identity["dist_version"] is not None
    # the test venv's pedacito is an editable source install -> flagged
    assert any("source tree" in flag for flag in identity["missing_flags"])
    # mismatched declared hash is flagged
    bad = runner.collect_candidate_identity(
        {"candidate": {"wheel_path": str(wheel), "wheel_sha256": "d" * 64}})
    assert "candidate-wheel-hash-mismatch" in bad["missing_flags"]
    # missing wheel file is flagged
    gone = runner.collect_candidate_identity(
        {"candidate": {"wheel_path": str(tmp_path / "nope.whl"),
                       "wheel_sha256": "e" * 64}})
    assert "candidate-wheel-file-missing" in gone["missing_flags"]


def test_candidate_import_isolation_problems():
    """WP9309-D01: isolated import identity assertions."""
    ok = {"wheel_sha256": "a" * 64, "editable": False,
          "resolves_to_repo_tree": False, "import_path": "/v/venv/lib/site-packages/pedacito/__init__.py",
          "sys_prefix": "/v/venv", "source_roots": []}
    assert runner.candidate_import_isolation_problems(ok) == []
    bad = dict(ok, editable=True, import_path=str(REPO_ROOT) + "/pedacito/__init__.py",
               source_roots=[str(REPO_ROOT)])
    problems = runner.candidate_import_isolation_problems(bad)
    assert any("editable" in p for p in problems)
    assert any("source root" in p for p in problems)
    no_wheel = dict(ok, wheel_sha256=None)
    assert any("wheel_sha256 missing" in p
               for p in runner.candidate_import_isolation_problems(no_wheel))


def test_candidate_import_isolation_accepts_sibling_venv(tmp_path):
    """WP9309-R2-F05: a clean sibling venv whose path merely STARTS WITH the
    source-root name (pedacito-candidate-venv vs pedacito) must NOT be falsely
    rejected — the old substring test matched it; the path-relative test does
    not."""
    repo = tmp_path / "pedacito"
    repo.mkdir()
    sibling_venv = tmp_path / "pedacito-candidate-venv"
    site_packages = sibling_venv / "lib" / "python3.12" / "site-packages"
    (site_packages / "pedacito").mkdir(parents=True)
    identity = {
        "wheel_sha256": "a" * 64, "editable": False,
        "resolves_to_repo_tree": False,
        "import_path": str(site_packages / "pedacito" / "__init__.py"),
        "sys_prefix": str(sibling_venv),
        "source_roots": [str(repo)],
    }
    # the sibling venv is clean (not under the source root)
    assert runner.candidate_import_isolation_problems(identity) == []
    # a TRUE descendant of the source root is still rejected
    inside = tmp_path / "pedacito" / "pedacito" / "__init__.py"
    inside.parent.mkdir(parents=True)
    bad = dict(identity, import_path=str(inside))
    problems = runner.candidate_import_isolation_problems(bad)
    assert any("source root" in p for p in problems)


def test_final_phase_freeze_refuses_force_and_skip_weight_hashes(tmp_path,
                                                                   monkeypatch):
    """WP9309-D02: --force/--skip-weight-hashes are refused in the final
    phase before anything else runs."""
    monkeypatch.setattr(runner, "load_config", lambda path: {})
    for kwargs in ({"force": True, "skip_weight_hashes": False},
                   {"force": False, "skip_weight_hashes": True}):
        args = SimpleNamespace(config="/fake/config.toml",
                               out=str(tmp_path / "freeze-out"),
                               run_id="t",
                               phase=runner.FINAL_PHASE, **kwargs)
        assert runner.cmd_freeze(args) == 2


def test_final_phase_manifest_requires_full_provenance():
    """WP9309-D02: a final-frozen-candidate manifest fails validation without
    a 64-hex wheel SHA, hashed weights, server metadata and config hash."""
    manifest, schedule, _ = _synthetic_manifest()
    final = copy.deepcopy(manifest)
    final["measurement_phase"] = runner.FINAL_PHASE
    final["manifest_sha256"] = runner.sha256_json(
        {k: v for k, v in final.items() if k != "manifest_sha256"})
    errors = runner.validate_frozen_manifest(final, schedule)
    joined = " ".join(errors)
    assert "wheel_sha256" in joined          # cafe0001 is not 64-hex
    assert "weights tier" in joined          # unavailable weight hashes
    assert "server.backend" in joined        # server metadata not frozen
    assert "config hash" in joined           # frozen config hash missing


def test_execute_identity_gate_final_phase(tmp_path):
    """WP9309-D02/D10: execute-time identity/config/env drift fails closed in
    the final phase; the development phase is unaffected."""
    manifest, _, _ = _synthetic_manifest()
    config = {"environments": {"baseline_v092": {"command": ["true"]}}}
    # development phase: no gate
    assert runner.execute_identity_gate(manifest, config,
                                        candidate={}) == []
    final = copy.deepcopy(manifest)
    final["measurement_phase"] = runner.FINAL_PHASE
    final["config_sha256"] = "f" * 64
    final["candidate"] = {"wheel_sha256": "a" * 64, "version": "1.2.3",
                          "import_path": "/v/site-packages/pedacito/__init__.py",
                          "sys_prefix": "/v", "source_roots": [],
                          "missing_flags": [], "editable": False,
                          "resolves_to_repo_tree": False}
    # complete final provenance: hashed weights (all primary tiers, per
    # WP9309-R2-F07) + full server metadata
    final["models"] = {tier: {"model_id": f"m{tier}",
                              "gguf_sha256": "g" * 64,
                              "weight_hash_status": "hashed"}
                       for tier in runner.DEVELOPMENT_TIERS}
    final["server"] = {"endpoint": ENDPOINT, "version": "test",
                       "backend": "b", "args": ["--x"], "template": "t",
                       "sampling": {"temperature": 0.2}, "reasoning": "r",
                       "tools": "none", "effective_context": 8192}
    frozen_spec = {"command": ["true"], "wheel_sha256": "w" * 64,
                   "version": "0.9.2"}
    final["environment_specs"] = {"baseline_v092": {"spec": frozen_spec}}
    # matching live identity + config hash + env spec -> no errors
    live = dict(final["candidate"])
    config_path = tmp_path / "cfg.toml"
    config_path.write_text("[server]\n", encoding="utf-8")
    cfg_sha = runner.sha256_file(config_path)
    final["config_sha256"] = cfg_sha
    matching_config = {"environments": {"baseline_v092": dict(frozen_spec)}}
    errors = runner.execute_identity_gate(
        final, matching_config, config_path=str(config_path), candidate=live)
    assert errors == []
    # wheel hash mismatch -> error
    errors = runner.execute_identity_gate(
        final, matching_config, config_path=str(config_path),
        candidate=dict(live, wheel_sha256="b" * 64))
    assert any("wheel_sha256" in e for e in errors)
    # env spec drift -> error
    errors = runner.execute_identity_gate(
        final, {"environments": {"baseline_v092": {"command": ["other"]}}},
        config_path=str(config_path), candidate=live)
    assert any("drift" in e for e in errors)
    # config hash drift -> error
    final["config_sha256"] = "9" * 64
    errors = runner.execute_identity_gate(
        final, matching_config, config_path=str(config_path), candidate=live)
    assert any("config" in e for e in errors)


def test_preflight_candidate_identity_conditional_and_final_gate(monkeypatch):
    """WP9309-D02/D16: preflight candidate-identity is no longer an
    unconditional PASS, and the final qualification gate is reported
    separately from the tooling verdict."""
    _strip_comparator_env(monkeypatch)
    monkeypatch.setattr(runner, "bwrap_smoke",
                        lambda: {"ok": True, "available": True, "checks": []})
    config = {"server": {"endpoint": ""}}  # empty -> hermetic BLOCKED probes
    report = runner.run_preflight_checks(config, run_negative_controls=False)
    names = {c["name"]: c for c in report["checks"]}
    # the test environment's pedacito is an editable source install
    assert names["candidate-identity"]["status"] == "BLOCKED"
    assert report["final_qualification"]["status"] == "BLOCKED"
    missing = " ".join(report["final_qualification"]["missing"])
    # WP-9309 G6c-prep repair B: the first-useful precision gap and the
    # pending LH7 human-intent review are post-run honesty items — never
    # blocking missing inputs (that was circularly impossible); they are
    # explicit non-blocking residuals instead.
    assert "product gap" not in missing
    assert "human-intent review pending" not in missing
    residuals = " ".join(report["final_qualification"]["residuals"])
    assert "product gap" in residuals
    assert "LH7 human-intent review pending" in residuals
    assert report["verdict"] != "PASS"


# ----- D03/D11: schedule-cell-bound receipt validation ----- #

def _validate_with_binding(rec, manifest, schedule, *, strict=False):
    task_digests = {t["task_key"]: t
                    for c in ("development", "lh7")
                    for t in manifest["corpora"][c]["tasks"]}
    return runner.validate_receipt(
        rec, manifest=manifest, task_digests=task_digests,
        expected_artifact_sha=None,
        cell_map=runner.build_schedule_cell_map(schedule),
        artifact_map=runner.build_artifact_identities(manifest),
        strict=strict)


def test_receipt_wrong_arm_with_candidate_cell_quarantined():
    """WP9309-D03: the diagnosis case — a receipt with arm='baseline_v092'
    sitting on a candidate cell is quarantined (arm/cell binding AND the
    baseline artifact check), never accepted."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "development"
                and c["arm"] == "candidate")
    rec = _final_receipt(cell, manifest)
    rec["arm"] = "baseline_v092"  # wrong arm for this candidate cell
    rec["artifact"] = {"wheel_sha256": "cafe0001", "version": "0.0.0-test",
                       "install_path": "/fake"}
    rec["receipt_sha256"] = runner.sha256_json(
        {k: v for k, v in rec.items() if k != "receipt_sha256"})
    problems = _validate_with_binding(rec, manifest, schedule)
    assert any("schedule cell mismatch: arm" in p for p in problems)
    assert any("baseline_v092 artifact mismatch" in p for p in problems)


def test_baseline_receipt_not_checked_against_candidate_wheel():
    """WP9309-D03: the candidate wheel check is never applied to a baseline
    receipt — its own frozen v0.9.2 identity validates cleanly."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["arm"] == "baseline_v092")
    rec = _final_receipt(cell, manifest)
    rec["artifact"] = {"wheel_sha256": runner.BASELINE_V092_WHEEL_SHA256,
                       "version": "0.9.2", "install_path": "/v092"}
    rec["receipt_sha256"] = runner.sha256_json(
        {k: v for k, v in rec.items() if k != "receipt_sha256"})
    assert _validate_with_binding(rec, manifest, schedule) == []
    # a baseline receipt claiming the CANDIDATE wheel is quarantined
    bad = _final_receipt(cell, manifest)
    bad["artifact"] = {"wheel_sha256": "cafe0001", "version": "0.0.0-test",
                       "install_path": "/fake"}
    bad["receipt_sha256"] = runner.sha256_json(
        {k: v for k, v in bad.items() if k != "receipt_sha256"})
    problems = _validate_with_binding(bad, manifest, schedule)
    assert any("baseline_v092 artifact mismatch" in p for p in problems)


def test_strict_final_receipts_reject_null_digests_and_artifacts():
    """WP9309-D03/D11: strict (final-phase) validation rejects null
    fixture/grader digests and null artifact identity on finished receipts."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = schedule[0]
    no_fixture = _final_receipt(cell, manifest)
    no_fixture["fixture_sha256"] = None  # null digest on a finished receipt
    no_fixture["receipt_sha256"] = runner.sha256_json(
        {k: v for k, v in no_fixture.items() if k != "receipt_sha256"})
    problems = _validate_with_binding(no_fixture, manifest, schedule,
                                      strict=True)
    assert "final receipt missing fixture_sha256" in problems
    no_artifact = _final_receipt(cell, manifest)
    no_artifact["artifact"] = {"wheel_sha256": None, "version": None,
                               "install_path": None}
    no_artifact["receipt_sha256"] = runner.sha256_json(
        {k: v for k, v in no_artifact.items() if k != "receipt_sha256"})
    problems = _validate_with_binding(no_artifact, manifest, schedule,
                                      strict=True)
    assert "final receipt missing artifact identity" in problems
    # the same receipts pass the lenient development-phase validation
    assert "final receipt missing fixture_sha256" not in \
        _validate_with_binding(no_fixture, manifest, schedule)


def test_blocked_baseline_receipt_cannot_claim_candidate_artifact():
    """WP9309-D03: blocked receipts default to the cell's own arm (null
    identity), never the candidate artifact."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["arm"] == "baseline_v092")
    rec = runner._blocked_receipt(
        cell, manifest, cell["task_key"], cell["tier"], "model", cell["context"],
        cell["cold_warm"], 0, f"{cell['cell_id']}#att0", 1.0, 2.0,
        "model-load-failed")
    assert rec["artifact"]["arm"] == "baseline_v092"
    assert rec["artifact"]["wheel_sha256"] is None
    # a blocked receipt carrying the candidate SHA on a baseline arm is a
    # mismatch even though it is unfinished
    bad = runner._blocked_receipt(
        cell, manifest, cell["task_key"], cell["tier"], "model",
        cell["context"], cell["cold_warm"], 0,
        f"{cell['cell_id']}#att0", 1.0, 2.0, "model-load-failed",
        artifact={"wheel_sha256": "cafe0001", "version": "x",
                  "install_path": "/fake", "arm": "baseline_v092"})
    problems = _validate_with_binding(bad, manifest, schedule)
    assert any("artifact mismatch" in p for p in problems)


def test_mixed_arm_resume_quarantines_wrong_arm_receipts():
    """WP9309-D03: resume with mixed candidate/baseline receipts quarantines
    the wrong-arm receipt and keeps the valid ones."""
    manifest, schedule, _ = _synthetic_manifest()
    cand_cell = next(c for c in schedule if c["arm"] == "candidate")
    base_cell = next(c for c in schedule if c["arm"] == "baseline_v092")
    good_cand = _final_receipt(cand_cell, manifest)
    wrong_arm = _final_receipt(base_cell, manifest)
    wrong_arm["arm"] = "candidate"
    wrong_arm["receipt_sha256"] = runner.sha256_json(
        {k: v for k, v in wrong_arm.items() if k != "receipt_sha256"})
    good_base = _final_receipt(base_cell, manifest)
    good_base["artifact"] = {
        "wheel_sha256": runner.BASELINE_V092_WHEEL_SHA256,
        "version": "0.9.2", "install_path": "/v092"}
    good_base["receipt_sha256"] = runner.sha256_json(
        {k: v for k, v in good_base.items() if k != "receipt_sha256"})
    task_digests = {t["task_key"]: t
                    for c in ("development", "lh7")
                    for t in manifest["corpora"][c]["tasks"]}
    plan = runner.plan_resume(
        manifest=manifest, schedule=schedule,
        attempts=[good_cand, wrong_arm, good_base],
        task_digests=task_digests, expected_artifact_sha=None)
    assert len(plan["quarantined"]) == 1
    assert plan["quarantined"][0]["attempt_id"] == wrong_arm["attempt_id"]
    assert any("schedule cell mismatch" in p
               for p in plan["quarantined"][0]["quarantine_reasons"])
    assert {r["cell_id"] for r in plan["valid_receipts"]} == \
        {cand_cell["cell_id"], base_cell["cell_id"]}


def test_emergency_receipt_carries_full_schema():
    """WP9309-D11: the emergency receipt carries artifact identity, digests,
    counters and physical state — it validates like any finished receipt."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = schedule[0]
    rec = runner._emergency_receipt(cell, manifest, 0, RuntimeError("boom"))
    assert rec["artifact"]["wheel_sha256"] == "cafe0001"
    assert rec["artifact"]["arm"] == "candidate"
    assert rec["fixture_sha256"] and rec["grader_sha256"]
    assert rec["counters"]["retry_index"] == 0
    assert "physical_model_state" in rec
    # the append path stamps the receipt hash (atomic_append_jsonl)
    out = Path(tempfile.mkdtemp())
    log = runner.AttemptLog(out / "attempts.jsonl")
    log.append(rec)
    stamped, _ = log.scan()
    assert _validate_with_binding(stamped[0], manifest, schedule) == []


def test_emergency_receipt_comparator_binary_sha256():
    """WP9309-R2-F06: a comparator emergency receipt carries binary_sha256
    (comparator arms have a BINARY identity, wheel_sha256 is null) so strict
    validation accepts it instead of rejecting the artifact."""
    manifest, schedule, _ = _synthetic_manifest()
    manifest["artifact_identities"] = {
        "candidate": {"wheel_sha256": "cafe0001", "version": "0.0.0-test"},
        "opencode": {"binary_sha256": "b" * 64, "version": "2.5.1",
                     "verified": True},
    }
    base_cell = next(c for c in schedule if c["lane"] == "lh7")
    opencode_cell = dict(base_cell, arm="opencode", harness="opencode")
    rec = runner._emergency_receipt(opencode_cell, manifest, 0,
                                    RuntimeError("boom"))
    assert rec["artifact"]["arm"] == "opencode"
    assert rec["artifact"]["binary_sha256"] == "b" * 64
    assert rec["artifact"]["wheel_sha256"] is None
    out = Path(tempfile.mkdtemp())
    log = runner.AttemptLog(out / "attempts.jsonl")
    log.append(rec)
    stamped, _ = log.scan()
    task_digests = {t["task_key"]: t
                    for c in ("development", "lh7")
                    for t in manifest["corpora"][c]["tasks"]}
    problems = runner.validate_receipt(
        stamped[0], manifest=manifest, task_digests=task_digests,
        expected_artifact_sha=None,
        artifact_map=runner.build_artifact_identities(manifest),
        strict=True)
    # strict validation accepts the comparator emergency receipt's artifact
    assert not any("artifact" in p for p in problems)
    assert "final receipt missing artifact identity" not in problems


def test_report_rejects_tampered_manifest(tmp_path):
    """WP9309-D11: report validates the manifest/schedule before scoring."""
    manifest, schedule, _ = _synthetic_manifest()
    out = tmp_path / "out"
    out.mkdir(parents=True)
    tampered = copy.deepcopy(manifest)
    tampered["protocol"]["seed"] = 999  # edit without re-stamping the hash
    runner.atomic_write_json(out / "manifest.json", tampered)
    runner.atomic_write_json(out / "schedule.json",
                             {"seed": runner.SEED, "cells": schedule})
    args = SimpleNamespace(manifest=str(out / "manifest.json"), out=str(out),
                           v095="", human_review="")
    assert runner.cmd_report(args) == 2
    assert not (out / "scorecard.json").exists()


def test_verify_checks_cleanup_content_and_sha_inventory(tmp_path):
    """WP9309-D11: verify checks cleanup unload/health content and the
    sha256 inventory, not just file presence."""
    manifest, schedule, _ = _synthetic_manifest()
    out = tmp_path / "out"
    out.mkdir(parents=True)
    runner.atomic_write_json(out / "manifest.json", manifest)
    runner.atomic_write_json(out / "schedule.json",
                             {"seed": runner.SEED, "cells": schedule})
    log = runner.AttemptLog(out / "attempts.jsonl")
    log.append(_final_receipt(schedule[0], manifest))
    runner.atomic_write_json(out / "cleanup.json", {
        "utc": "2026-01-01T00:00:00Z",
        "unload": {"ok": True},
        "health_after": {"all_models_loaded": []},
    })
    verification = runner.verify_run(manifest, schedule, out)
    names = {c["name"]: c for c in verification["checks"]}
    assert names["cleanup-unload-and-health"]["ok"] is True
    # sha256 inventory: record a true hash -> ok; tamper -> not ok
    runner.write_sha256_inventory(out)
    verification = runner.verify_run(manifest, schedule, out)
    names = {c["name"]: c for c in verification["checks"]}
    assert names["sha256-inventory"]["ok"] is True
    with open(out / "attempts.jsonl", "a", encoding="utf-8") as handle:
        handle.write("\n")  # mutate a listed file after the inventory
    verification = runner.verify_run(manifest, schedule, out)
    names = {c["name"]: c for c in verification["checks"]}
    assert names["sha256-inventory"]["ok"] is False


# ----- D04/D06: isolated-arm payload/env sanitization + adapter contract ----- #

def test_isolated_arm_payload_and_env_sanitized(tmp_path, monkeypatch):
    """WP9309-D04/D13: the isolated comparator receives ONLY the sanitized
    payload (no protected LH7 fields) and a strict env (no personal
    OPENCODE_*/OPENCHAMBER_*/proxy/credential vars, per-attempt HOME/XDG)."""
    for name in ("OPENCODE_CONFIG", "OPENCODE_PASSWORD",
                 "OPENCODE_SERVER_PASSWORD", "OPENCODE_SESSION_ID",
                 "OPENCHAMBER_RUNTIME", "OPENCHAMBER_HOST"):
        monkeypatch.setenv(name, f"/personal/{name}")
    monkeypatch.setenv("HTTP_PROXY", "http://evil:8080")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    workdir = tmp_path / "ws"
    workdir.mkdir()
    attempt_dirs = {}
    for name in ("home", "config", "state", "data", "cache"):
        attempt_dirs[name] = workdir / "profile" / name
        attempt_dirs[name].mkdir(parents=True)
    env_dump = workdir / "env.txt"
    cli = _write_fake_cli(
        tmp_path / "fake-arm.sh",
        f'env > {env_dump}\n'
        'echo \'{"replies": "done", "steps": [], "changed": [], '
        '"turns": 1, "passed": true}\'')
    full_task = {
        "id": "LH7-01", "category": "code_navigation",
        "turns": ["where is billing?"],
        "repo_fixture": {"files": {"SECRET-FILE.py": "x"},
                         "dirty_git_ops": []},
        "external_checks": {
            "holdout_script": "SECRET-HOLDOUT",
            "preserve_paths": ["SECRET-PRESERVE"],
            "forbid_edit_paths": ["SECRET-FORBID"],
            "expected_answer_assertions": {"must_mention_any": ["SECRET-ANSWER"]}},
        "human_intent_rubric": ["SECRET-RUBRIC"],
    }
    arm_spec = {"kind": "isolated",
                "env": {"command": [str(cli)], "wheel_sha256": "w" * 64,
                        "version": "0.9.2"},
                "artifact": {"arm": "baseline_v092", "wheel_sha256": "w" * 64}}
    meta = {"task_key": "lh7:LH7-01", "endpoint": ENDPOINT,
            "model_id": "m", "context": 8192,
            "attempt_dirs": attempt_dirs, "attempt_timeout_s": 30}
    result = runner._production_run_isolated_arm(
        arm_spec, "lh7-importer+loop.run_task", full_task, "lh7",
        None, None, workdir, meta)
    assert result.get("passed") is True
    payload_text = (workdir / ".wp9309_payload.json").read_text()
    for secret in ("SECRET-HOLDOUT", "SECRET-ANSWER", "SECRET-RUBRIC",
                   "SECRET-FORBID", "SECRET-PRESERVE", "SECRET-FILE",
                   "external_checks", "human_intent_rubric", "repo_fixture"):
        assert secret not in payload_text
    env_text = env_dump.read_text()
    for forbidden in ("OPENCODE_CONFIG", "OPENCODE_PASSWORD",
                      "OPENCODE_SERVER_PASSWORD", "OPENCODE_SESSION_ID",
                      "OPENCHAMBER_RUNTIME", "OPENCHAMBER_HOST",
                      "HTTP_PROXY", "OPENAI_API_KEY"):
        assert forbidden not in env_text
    assert f"HOME={attempt_dirs['home']}" in env_text
    assert f"XDG_CONFIG_HOME={attempt_dirs['config']}" in env_text


def test_isolated_arm_timeout_kills_process_group(tmp_path):
    """WP9309-D07: an isolated arm that hangs is killed (process group) and
    reaped — WallClockTimeout, no late process."""
    workdir = tmp_path / "ws"
    workdir.mkdir()
    pid_file = tmp_path / "pid.txt"
    cli = _write_fake_cli(
        tmp_path / "hang.sh",
        f'echo $$ > {pid_file}\nexec sleep 30')
    arm_spec = {"kind": "isolated",
                "env": {"command": [str(cli)], "wheel_sha256": "w" * 64,
                        "version": "0.9.2"},
                "artifact": {"arm": "baseline_v092", "wheel_sha256": "w" * 64}}
    meta = {"task_key": "lh7:LH7-01", "endpoint": ENDPOINT, "model_id": "m",
            "context": 8192, "attempt_timeout_s": 0.4}
    start = time.monotonic()
    with pytest.raises(runner.WallClockTimeout):
        runner._production_run_isolated_arm(
            arm_spec, "adapter", {"turns": ["t"]}, "lh7",
            None, None, workdir, meta)
    assert time.monotonic() - start < 10.0
    pid = int(pid_file.read_text().strip())
    time.sleep(0.2)
    with pytest.raises(OSError):
        os.kill(pid, 0)  # the hung process is gone


def test_opencode_adapter_env_allowlist(monkeypatch):
    """WP9309-D04: the adapter attempt env is a strict allowlist with forced
    per-attempt HOME/XDG; personal comparator/proxy/credential vars cannot
    enter. OPENCODE_CONFIG is only ever the ISOLATED generated config."""
    for name in ("OPENCODE_CONFIG", "OPENCODE_PASSWORD", "OPENCHAMBER_HOST",
                 "HTTP_PROXY", "HTTPS_PROXY", "OPENAI_API_KEY",
                 "ANTHROPIC_API_KEY", "GITHUB_TOKEN"):
        monkeypatch.setenv(name, "personal-value")
    attempt_dirs = {name: Path(f"/tmp/attempt/{name}")
                    for name in ("home", "config", "state", "data", "cache")}
    isolated_config = Path("/tmp/config/opencode.wp9309.json")
    env = opencode_adapter.build_attempt_env(
        {"binary_path": "/bin/true"},
        workspace=Path("/tmp/ws"), attempt_dirs=attempt_dirs,
        endpoint=ENDPOINT, model_id="m", context=8192,
        task_key="lh7:LH7-01", payload_path=Path("/tmp/ws/payload.json"),
        isolated_config_path=isolated_config)
    # personal values never survive; OPENCODE_CONFIG points at the isolated
    # generated config, not the personal one
    assert env.get("OPENCODE_CONFIG") == str(isolated_config)
    for name in ("OPENCODE_PASSWORD", "OPENCHAMBER_HOST", "HTTP_PROXY",
                 "HTTPS_PROXY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                 "GITHUB_TOKEN"):
        assert name not in env
    assert not any(name.startswith(runner.COMPARATOR_ENV_PREFIXES)
                   and env[name] == "personal-value" for name in env)
    assert env["HOME"] == "/tmp/attempt/home"
    assert env["XDG_CONFIG_HOME"] == "/tmp/attempt/config"
    assert env["WP9309_ARM"] == "opencode"


def test_opencode_adapter_profile_validation(monkeypatch, tmp_path):
    """WP9309-D06: bench-side independent profile validation — declaration-only
    rejected; verified binary hash/version/loopback/dirs/budgets accepted."""
    _strip_comparator_env(monkeypatch)
    binary = _write_fake_cli(tmp_path / "opencode-cli",
                             'echo "opencode v2.5.1"')
    home = tmp_path / "home"
    config_dir = tmp_path / "config"
    home.mkdir()
    config_dir.mkdir()
    profile = {
        "binary_path": str(binary),
        "binary_sha256": runner.sha256_file(binary),
        "version": "opencode v2.5.1",
        "isolated_home": str(home),
        "isolated_config": str(config_dir),
        "base_url": f"{ENDPOINT}/v1",
        "model": "Qwen3.5-4B-3D-Coder-Q8_0",
        "endpoint": ENDPOINT,
        "timeout_s": 180, "max_retries": 2, "budget_usd": 0.0,
        "disable_external_providers": True,
        "personal_config": False,
        "local_only": True,
    }
    assert opencode_adapter.validate_profile(profile, endpoint=ENDPOINT) == []
    # declaration-only profile rejected
    declaration = {"local_only": True, "endpoint": ENDPOINT,
                   "isolated_home": str(home)}
    issues = opencode_adapter.validate_profile(declaration, endpoint=ENDPOINT)
    assert any("declaration-only" in i for i in issues)
    # wrong binary hash rejected
    bad_sha = dict(profile, binary_sha256="a" * 64)
    issues = opencode_adapter.validate_profile(bad_sha, endpoint=ENDPOINT)
    assert any("sha256 mismatch" in i for i in issues)
    # non-loopback base_url rejected
    hosted = dict(profile, base_url="https://api.example.com/v1")
    issues = opencode_adapter.validate_profile(hosted, endpoint=ENDPOINT)
    assert any("loopback" in i for i in issues)
    # personal home inside the isolated dir rejected
    personal = dict(profile, isolated_home=str(Path.home()))
    issues = opencode_adapter.validate_profile(personal, endpoint=ENDPOINT)
    assert any("personal home" in i for i in issues)
    # external providers not disabled rejected
    enabled = dict(profile, disable_external_providers=False)
    issues = opencode_adapter.validate_profile(enabled, endpoint=ENDPOINT)
    assert any("external providers" in i for i in issues)


def test_opencode_adapter_probe_disposable_writable_home(tmp_path):
    """WP-9309 G6c-prep repair A: the ``--version`` probe must run against a
    fresh disposable WRITABLE HOME/XDG tree. The real OpenCode v2.5.1 CLI
    creates ``$HOME/.local/share/opencode/log`` at startup; the old probe
    forced the unwritable ``HOME=/nonexistent-wp9309`` and failed closed with
    PermissionDenied even for a valid binary, so a real profile never
    validated. The fake CLI below reproduces that requirement: it fails
    unless ``$HOME/.local/share/opencode/log`` can be created."""
    record = tmp_path / "probe-home.txt"
    binary = _write_fake_cli(
        tmp_path / "opencode-cli",
        'mkdir -p "$HOME/.local/share/opencode/log" || '
        '{ echo "PlatformError: PermissionDenied $HOME" 1>&2; exit 1; }\n'
        f'printf %s "$HOME" > "{record}"\n'
        'echo "opencode v2.5.1"')
    probed = opencode_adapter.probe_binary_version(str(binary))
    # the version probe succeeds: the disposable HOME is writable
    assert probed.splitlines() and probed.splitlines()[0] == "opencode v2.5.1"
    assert "2.5.1" in probed
    used_home = Path(record.read_text(encoding="utf-8"))
    # a fresh disposable HOME under the system temp dir — never the
    # unwritable placeholder, never the personal home. (It existed and was
    # writable DURING the probe: the fake CLI's mkdir succeeded and the
    # version printed; cleanup then removed it, asserted below.)
    assert str(used_home) != "/nonexistent-wp9309"
    assert used_home != Path.home()
    assert used_home.is_relative_to(tempfile.gettempdir())
    # cleanup: the disposable tree is removed when the probe returns
    assert not used_home.exists()


def test_opencode_adapter_probe_env_minimal_and_sanitized(monkeypatch,
                                                          tmp_path):
    """WP-9309 G6c-prep repair A: the probe env is minimal and sanitized —
    fresh HOME/XDG dirs + PATH + NO_COLOR only; personal OPENCODE_*/
    OPENCHAMBER_*, proxy and credential variables can never leak into the
    probe, and the disposable dirs are cleaned up."""
    _strip_comparator_env(monkeypatch)
    monkeypatch.setenv("OPENCODE_PERSONAL_TEST", "secret")
    monkeypatch.setenv("OPENCHAMBER_RUNTIME_TEST", "secret")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-a-real-key")
    record = tmp_path / "probe-env.txt"
    binary = _write_fake_cli(tmp_path / "opencode-cli",
                             f'env > "{record}"\n'
                             'echo "opencode v2.5.1"')
    probed = opencode_adapter.probe_binary_version(str(binary))
    assert "2.5.1" in probed
    lines = [line for line in record.read_text(encoding="utf-8").splitlines()
             if "=" in line]
    env = dict(line.split("=", 1) for line in lines)
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME",
                "XDG_DATA_HOME", "XDG_CACHE_HOME", "PATH", "NO_COLOR"):
        assert key in env, key
    assert env["HOME"] != str(Path.home())
    # no personal comparator config, no proxies, no credentials in the probe
    assert not any(name.startswith(prefix) for name in env
                   for prefix in opencode_adapter.COMPARATOR_ENV_PREFIXES)
    for name in (opencode_adapter.PROXY_ENV_VARS
                 + opencode_adapter.CREDENTIAL_ENV_VARS):
        assert name not in env
    # cleanup: the disposable HOME is gone after the probe returns
    assert not Path(env["HOME"]).exists()


def test_opencode_adapter_probe_fails_closed(tmp_path):
    """WP-9309 G6c-prep repair A: missing, non-executable and timing-out
    binaries still fail closed to "" — validate_profile then keeps the arm
    BLOCKED (never a silent pass)."""
    # missing binary
    assert opencode_adapter.probe_binary_version(str(tmp_path / "nope")) == ""
    # present but NOT executable
    inert = tmp_path / "inert.sh"
    inert.write_text('#!/bin/sh\necho "opencode v2.5.1"\n', encoding="utf-8")
    assert opencode_adapter.probe_binary_version(str(inert)) == ""
    # hangs past the timeout (killed, reaped, no late effects)
    hang = _write_fake_cli(tmp_path / "hang.sh", "exec sleep 30")
    started = time.monotonic()
    assert opencode_adapter.probe_binary_version(str(hang), timeout_s=0.5) == ""
    assert time.monotonic() - started < 10


def test_opencode_adapter_isolated_config_provider_policy():
    """WP-9309 G6c-prep follow-up: the generated isolated config keeps
    external providers disabled via ``enabled_providers`` ONLY — it must NOT
    emit the wildcard ``disabled_providers`` key that the real OpenCode
    v2.5.1 rejected with Model unavailable / provider.no-route. An offline
    probe with the real CLI against a deterministic fake loopback server
    verified the resulting resolution (policies deny * then allow the
    provider) and a working --standalone run; no wildcard deny is added
    back. validate_profile semantics are unchanged by this contract."""
    model = "Qwen3.5-4B-3D-Coder-Q8_0"
    doc = opencode_adapter.isolated_config_document(
        base_url=f"{ENDPOINT}/v1", model=model)
    # exactly one local provider bound to the exact loopback baseURL/model
    assert list(doc["provider"]) == ["lemonade-local"]
    provider = doc["provider"]["lemonade-local"]
    assert provider["npm"] == "@ai-sdk/openai-compatible"
    assert provider["options"]["baseURL"] == f"{ENDPOINT}/v1"
    assert list(provider["models"]) == [model]
    assert doc["model"] == f"lemonade-local/{model}"
    assert doc["small_model"] == f"lemonade-local/{model}"
    # external providers disabled via enabled_providers ONLY; no wildcard
    assert doc["enabled_providers"] == ["lemonade-local"]
    assert "disabled_providers" not in doc
    assert doc["hosted_fallback"] == "disabled"
    assert doc["autoupdate"] is False
    assert doc["model_catalog_fetch"] is False
    # a custom provider name flows through the same shape
    doc2 = opencode_adapter.isolated_config_document(
        base_url="http://127.0.0.1:9/v1", model="m", provider_name="other")
    assert list(doc2["provider"]) == ["other"]
    assert doc2["enabled_providers"] == ["other"]
    assert "disabled_providers" not in doc2
    assert doc2["model"] == "other/m"


def test_opencode_adapter_row_validation_and_accounting():
    """WP9309-D04: the JSON row contract accepts valid rows and rejects
    incomplete/mistyped ones; run_attempt accounts attempts/elapsed."""
    good = {"replies": "done", "steps": ["s1"], "changed": ["f"],
            "turns": 1, "timestamps": {"start_epoch": 1.0,
                                        "finish_epoch": 2.0},
            "tokens": {"prompt": 10, "output": 5},
            "metrics": {"calls": 1}, "failure": None}
    assert opencode_adapter.validate_row(good) == []
    missing = {k: v for k, v in good.items() if k != "turns"}
    assert any("turns" in p for p in opencode_adapter.validate_row(missing))
    bad_types = dict(good, steps=3, turns="1")
    problems = opencode_adapter.validate_row(bad_types)
    assert any("steps" in p for p in problems)
    assert any("turns" in p for p in problems)
    not_obj = opencode_adapter.validate_row(["not", "a", "row"])
    assert not_obj == ["row is not a JSON object"]


def test_opencode_adapter_run_attempt_success_timeout_crash(tmp_path):
    """WP9309-D04/D07: run_attempt returns validated rows, kills timeout
    attempts and reports crashes honestly."""
    workdir = tmp_path / "ws"
    workdir.mkdir()
    env = {"PATH": os.environ.get("PATH", "")}
    ok_cli = _write_fake_cli(
        tmp_path / "ok.sh",
        'echo \'{"replies": "done", "steps": [], "changed": [], '
        '"turns": 1, "timestamps": {"start_epoch": 1.0, "finish_epoch": 2.0},'
        '"tokens": {}, "metrics": {}, "failure": null}\'')
    row = opencode_adapter.run_attempt(
        command=[str(ok_cli)], env=env, workdir=workdir, timeout_s=10,
        max_retries=0)
    assert row.get("replies") == "done"
    assert row["_adapter"]["attempts_used"] == 1
    # timeout: killed, reported, bounded
    hang = _write_fake_cli(tmp_path / "hang.sh", "exec sleep 30")
    start = time.monotonic()
    row = opencode_adapter.run_attempt(
        command=[str(hang)], env=env, workdir=workdir, timeout_s=0.3,
        max_retries=0)
    assert str(row.get("failure", "")).startswith("timeout")
    assert time.monotonic() - start < 10.0
    # crash: honest failure
    crash = _write_fake_cli(tmp_path / "crash.sh", "echo boom 1>&2; exit 3")
    row = opencode_adapter.run_attempt(
        command=[str(crash)], env=env, workdir=workdir, timeout_s=10,
        max_retries=0)
    assert "crash" in str(row.get("failure", ""))
    # invalid row: validation failure, never a fabricated pass
    badrow = _write_fake_cli(tmp_path / "badrow.sh",
                             'echo \'{"replies": 5}\'')
    row = opencode_adapter.run_attempt(
        command=[str(badrow)], env=env, workdir=workdir, timeout_s=10,
        max_retries=0)
    assert "row-validation" in str(row.get("failure", ""))


def test_opencode_arm_sets_isolated_config_in_child_env(tmp_path, monkeypatch):
    """WP9309-R2-F03: the opencode arm builds its attempt env THROUGH the
    adapter contract so the child sees OPENCODE_CONFIG pointing at the
    isolated PER-ATTEMPT config (the old _strict_isolated_env path never set
    it, so the child saw no config)."""
    _strip_comparator_env(monkeypatch)
    workdir = tmp_path / "ws"
    workdir.mkdir()
    attempt_dirs = {}
    for name in ("home", "config", "state", "data", "cache"):
        attempt_dirs[name] = workdir / "profile" / name
        attempt_dirs[name].mkdir(parents=True)
    env_dump = workdir / "env.txt"
    cli = _write_fake_cli(
        tmp_path / "opencode-cli",
        f'env > {env_dump}\n'
        'echo \'{"replies": "done", "steps": [], "changed": [], "turns": 1,'
        ' "timestamps": {"start_epoch": 1.0, "finish_epoch": 2.0},'
        ' "tokens": {}, "metrics": {}, "failure": null}\'')
    arm_spec = {"kind": "isolated",
                "env": {"command": [str(cli)], "binary_sha256": "b" * 64,
                        "version": "2.5.1", "adapter": "opencode",
                        "profile": {"base_url": f"{ENDPOINT}/v1",
                                    "model": "m"}},
                "artifact": {"arm": "opencode", "binary_sha256": "b" * 64}}
    meta = {"task_key": "lh7:LH7-01", "endpoint": ENDPOINT, "model_id": "m",
            "context": 8192, "attempt_dirs": attempt_dirs,
            "attempt_timeout_s": 30}
    result = runner._production_run_isolated_arm(
        arm_spec, "lh7-importer+loop.run_task", {"turns": ["t"]}, "lh7",
        None, None, workdir, meta)
    assert not result.get("failure"), result
    env_text = env_dump.read_text()
    config_lines = [l for l in env_text.splitlines()
                    if l.startswith("OPENCODE_CONFIG=")]
    assert config_lines, "OPENCODE_CONFIG never reached the child env"
    config_path = config_lines[0].split("=", 1)[1]
    assert Path(config_path).is_file()
    # the config lives under the PER-ATTEMPT config dir, not a shared profile
    assert str(attempt_dirs["config"]) in config_path
    doc = json.loads(Path(config_path).read_text())
    assert doc["wp9309"]["harness"] == "opencode"
    # personal comparator config never leaks into the child env
    for name in ("OPENCODE_PASSWORD", "OPENCHAMBER_HOST"):
        assert name not in env_text


def test_opencode_arm_unkillable_stops_lane(tmp_path, monkeypatch):
    """WP9309-R2-F03/D07: an unkillable opencode child raises
    UnkillableAttemptError so the lane stops (never retries over a live
    process)."""
    workdir = tmp_path / "ws"
    workdir.mkdir()
    attempt_dirs = {}
    for name in ("home", "config", "state", "data", "cache"):
        attempt_dirs[name] = workdir / "profile" / name
        attempt_dirs[name].mkdir(parents=True)
    cli = _write_fake_cli(tmp_path / "opencode-cli", 'echo hi')
    arm_spec = {"kind": "isolated",
                "env": {"command": [str(cli)], "binary_sha256": "b" * 64,
                        "version": "2.5.1", "adapter": "opencode",
                        "profile": {"base_url": f"{ENDPOINT}/v1",
                                    "model": "m"}},
                "artifact": {"arm": "opencode", "binary_sha256": "b" * 64}}
    meta = {"task_key": "lh7:LH7-01", "endpoint": ENDPOINT, "model_id": "m",
            "context": 8192, "attempt_dirs": attempt_dirs,
            "attempt_timeout_s": 30}
    monkeypatch.setattr(opencode_adapter, "run_attempt",
                        lambda **kw: {"failure": "opencode-unkillable-attempt",
                                      "attempts_used": 1})
    with pytest.raises(runner.UnkillableAttemptError):
        runner._production_run_isolated_arm(
            arm_spec, "lh7-importer+loop.run_task", {"turns": ["t"]}, "lh7",
            None, None, workdir, meta)


def test_load_opencode_adapter_under_isolated_copy(tmp_path):
    """WP9309-R2-F03: under `python -I <copy>/run.py` the copy dir is not on
    sys.path (isolated mode implies -P), so the sibling adapter must load via
    the file-path fallback instead of returning None."""
    copy_dir = tmp_path / "runner-copy"
    copy_dir.mkdir()
    shutil.copy(HERE / "run.py", copy_dir / "run.py")
    shutil.copy(HERE / "opencode_adapter.py",
                copy_dir / "opencode_adapter.py")
    run_copy = copy_dir / "run.py"
    snippet = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location("
        f"'wp9309_run_iso', {str(run_copy)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['wp9309_run_iso'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "adapter = mod._load_opencode_adapter()\n"
        "print('ADAPTER_LOADED' if adapter is not None else 'ADAPTER_NONE')\n"
        "if adapter is not None:\n"
        "    print('VERSION', getattr(adapter, 'OPENCODE_VERSION', ''))\n"
    )
    proc = subprocess.run([sys.executable, "-I", "-c", snippet],
                          capture_output=True, text=True, timeout=120,
                          cwd=str(tmp_path))
    assert proc.returncode == 0, proc.stderr[-600:]
    assert "ADAPTER_LOADED" in proc.stdout
    assert "VERSION 2.5.1" in proc.stdout


def test_comparator_arm_scheduled_only_when_fully_verified(tmp_path,
                                                            monkeypatch):
    """WP9309-D06: known_paths/profiles wiring + bench-side verification gate
    the 720-cell comparator arm."""
    _strip_comparator_env(monkeypatch)
    binary = _write_fake_cli(tmp_path / "opencode-cli",
                             'echo "opencode v2.5.1"')
    home = tmp_path / "home"
    config_dir = tmp_path / "config"
    home.mkdir()
    config_dir.mkdir()
    profile = {
        "binary_path": str(binary),
        "binary_sha256": runner.sha256_file(binary),
        "version": "opencode v2.5.1",
        "isolated_home": str(home), "isolated_config": str(config_dir),
        "base_url": f"{ENDPOINT}/v1", "model": "m", "endpoint": ENDPOINT,
        "timeout_s": 180, "max_retries": 2, "budget_usd": 0.0,
        "disable_external_providers": True, "personal_config": False,
        "local_only": True,
    }
    config = {"comparators": {"known_paths": {"opencode": str(binary)},
                              "profiles": {"opencode": profile}}}
    known, profiles = runner.collect_comparator_config(config)
    assert known == {"opencode": str(binary)}
    assert profiles["opencode"]["binary_path"] == str(binary)
    probes = {"opencode": {"status": "READY", "compatible": True}}
    verification = runner.validate_comparator_profiles(config, probes, ENDPOINT)
    assert verification["opencode"]["verified"] is True, \
        verification["opencode"]["issues"]
    env_spec = {"command": [str(binary)],
                "binary_sha256": runner.sha256_file(binary),
                "version": "2.5.1", "adapter": "opencode"}
    arms = runner.resolve_arms(probes, {"opencode": env_spec}, verification)
    assert "opencode" in arms["lh7"]
    # declaration-only profile -> not verified -> never scheduled
    decl_config = {"comparators": {"profiles": {"opencode": {
        "local_only": True, "endpoint": ENDPOINT,
        "isolated_home": str(home)}}}}
    verification = runner.validate_comparator_profiles(
        decl_config, probes, ENDPOINT)
    assert verification["opencode"]["verified"] is False
    arms = runner.resolve_arms(probes, {"opencode": env_spec}, verification)
    assert "opencode" not in arms["lh7"]


# ----- D05: bwrap fail-closed grading ----- #

def test_final_phase_refuses_unsandboxed_grading(tmp_path, monkeypatch):
    """WP9309-D05: the final phase never falls back to unsandboxed grading —
    a missing/disabled bwrap BLOCKS the cell instead of running the holdout."""
    manifest, schedule, _ = _synthetic_manifest()
    final = copy.deepcopy(manifest)
    final["measurement_phase"] = runner.FINAL_PHASE
    cell = next(c for c in schedule if c["lane"] == "lh7"
                and c["arm"] == "candidate")
    monkeypatch.setattr(runner, "_bwrap_grader_sandbox",
                        lambda config, workspace, venv=None: None)
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps, calls = _deps(lh7_result={"replies": "done", "steps": [],
                                    "changed": [], "turns": 1})
    events = []
    result = runner.execute_cell(
        cell, manifest=final, deps=deps, log=log, events=events,
        lh7_corpus={"tasks": _synthetic_lh7_tasks()},
        config={"sandbox": {"bwrap_enabled": True}},
        instance=tmp_path / "inst", bwrap_enabled=True, deadline=1e9)
    assert result["status"] == "blocked"
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    assert receipts[0]["blocked_reason"] == "bwrap-sandbox-unavailable"
    assert calls["lh7"] == 0  # the harness never ran unsandboxed


def test_dev_phase_unsandboxed_grading_is_flagged_honestly(tmp_path,
                                                            monkeypatch):
    """WP9309-D05: development-calibration grading without bwrap runs but
    records the honest sandbox_enforced=false flag (never a silent claim)."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "lh7"
                and c["arm"] == "candidate")
    monkeypatch.setattr(runner, "_bwrap_grader_sandbox",
                        lambda config, workspace, venv=None: None)
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps, calls = _deps(lh7_result={"replies": "done", "steps": [],
                                    "changed": [], "turns": 1})
    runner.execute_cell(
        cell, manifest=manifest, deps=deps, log=log, events=[],
        lh7_corpus={"tasks": _synthetic_lh7_tasks()},
        config={"sandbox": {"bwrap_enabled": False}},
        instance=tmp_path / "inst", bwrap_enabled=False, deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    rec = receipts[0]
    assert rec["status"] == "measured"
    assert rec["grading"]["lh7"]["sandbox_enforced"] is False
    assert "lh7-grading-unsandboxed-dev-phase" in rec["missing_flags"]


# ----- D07: killable child-process watchdog ----- #

def test_watchdog_returns_child_result():
    result = runner._default_run_with_timeout(
        lambda: {"passed": True, "steps": [1, 2]}, 10)
    assert result == {"passed": True, "steps": [1, 2]}


def test_watchdog_kills_hung_child_and_leaves_no_late_effects(tmp_path):
    """WP9309-D07: a hung harness is killed (SIGTERM/SIGKILL) and reaped; the
    parent continues cleanly and no late side effects appear."""
    marker = tmp_path / "marker.txt"
    marker.write_text("start", encoding="utf-8")

    def hung():
        with open(marker, "a", encoding="utf-8") as handle:
            handle.write("\nhung")
        time.sleep(30)

    start = time.monotonic()
    with pytest.raises(runner.WallClockTimeout):
        runner._default_run_with_timeout(hung, 0.3)
    elapsed = time.monotonic() - start
    assert elapsed < 10.0
    time.sleep(0.2)
    assert marker.read_text(encoding="utf-8") == "start\nhung"  # no late writes
    # the parent is still healthy: a subsequent attempt works
    assert runner._default_run_with_timeout(lambda: "ok", 10) == "ok"


def test_watchdog_propagates_child_exceptions():
    """WP9309-D07: child crashes carry the original type name; stop-rule
    exceptions propagate as their real classes."""
    with pytest.raises(runner.AttemptChildCrash) as exc_info:
        runner._default_run_with_timeout(
            lambda: (_ for _ in ()).throw(ValueError("boom")), 10)
    assert exc_info.value.exc_type_name == "ValueError"
    assert "boom" in str(exc_info.value)
    with pytest.raises(runner.WrongModelError):
        runner._default_run_with_timeout(
            lambda: (_ for _ in ()).throw(
                runner.WrongModelError("wrong model")), 10)


def test_watchdog_zero_timeout_runs_directly():
    assert runner._default_run_with_timeout(lambda: 42, 0) == 42
    assert runner._default_run_with_timeout(lambda: 42, None) == 42


# ----- D09: strict arm env schema + baseline probe ----- #

def test_resolve_arm_spec_strict_schema():
    """WP9309-D09: bare paths and incomplete dicts are unverified; only the
    full schema executes. Comparator arms carry a binary identity."""
    blocked = runner.resolve_arm_spec("baseline_v092",
                                      {"environments": {"baseline_v092":
                                                       "/venvs/v092"}})
    assert blocked["kind"] == "blocked"
    assert blocked["reason"] == "baseline_v092-arm-unverified"
    incomplete = runner.resolve_arm_spec(
        "baseline_v092", {"environments": {"baseline_v092": {"command": ["true"]}}})
    assert incomplete["kind"] == "blocked"
    complete = runner.resolve_arm_spec(
        "baseline_v092", {"environments": {"baseline_v092": {
            "command": ["true"], "wheel_sha256": "w" * 64,
            "version": "0.9.2"}}})
    assert complete["kind"] == "isolated"
    assert complete["artifact"]["wheel_sha256"] == "w" * 64
    comparator = runner.resolve_arm_spec(
        "opencode", {"environments": {"opencode": {
            "command": ["cli"], "binary_sha256": "b" * 64,
            "version": "2.5.1", "adapter": "opencode"}}})
    assert comparator["kind"] == "isolated"
    assert comparator["artifact"]["binary_sha256"] == "b" * 64
    comparator_bad = runner.resolve_arm_spec(
        "opencode", {"environments": {"opencode": {
            "command": ["cli"], "wheel_sha256": "w" * 64,
            "version": "2.5.1"}}})
    assert comparator_bad["kind"] == "blocked"


def test_probe_arm_environment_verified_and_rejected(tmp_path):
    """WP9309-D09: the venv -I import-origin probe accepts a verified v0.9.2
    env and rejects wrong wheel SHAs / source-tree imports."""
    venv = tmp_path / "venv"
    site_packages = venv / "lib" / "python3.12" / "site-packages"
    site_packages.mkdir(parents=True)
    fake_python = _write_fake_cli(
        tmp_path / "venvpython",
        f'echo "{site_packages}/pedacito/__init__.py"\necho "0.9.2"')
    spec = {"command": [str(fake_python), "-I", "-m", "baseline"],
            "wheel_sha256": runner.BASELINE_V092_WHEEL_SHA256,
            "version": "0.9.2", "python": str(fake_python),
            "venv": str(venv)}
    result = runner.probe_arm_environment("baseline_v092", spec,
                                          source_roots=[])
    assert result["verified"] is True, result["issues"]
    assert result["probe"]["version"] == "0.9.2"
    # wrong wheel SHA rejected
    bad_sha = dict(spec, wheel_sha256="a" * 64)
    result = runner.probe_arm_environment("baseline_v092", bad_sha,
                                          source_roots=[])
    assert result["verified"] is False
    assert any("frozen baseline" in i for i in result["issues"])
    # source-tree import rejected
    result = runner.probe_arm_environment(
        "baseline_v092", spec, source_roots=[str(site_packages)])
    assert result["verified"] is False
    assert any("source root" in i for i in result["issues"])
    # bare path rejected
    result = runner.probe_arm_environment("baseline_v092", "/venvs/v092",
                                          source_roots=[])
    assert result["verified"] is False


def test_final_phase_freeze_refuses_unverified_baseline(tmp_path,
                                                        monkeypatch):
    """WP9309-D09: the final phase fails when a required baseline environment
    is unverified (bare path)."""
    monkeypatch.setattr(runner, "load_config",
                        lambda path: {"paths": {}, "environments": {
                            "baseline_v092": "/bare/path"}})
    monkeypatch.setattr(runner, "verify_development_manifest_file",
                        lambda p: ({}, []))
    monkeypatch.setattr(runner, "load_development_registry",
                        lambda: ({"items": [], "count": 0}, []))
    monkeypatch.setattr(runner, "import_lh7_corpus",
                        lambda p, **kw: ({"tasks": []}, []))
    monkeypatch.setattr(runner, "collect_candidate_identity",
                        lambda config=None, **kw: {"version": "x",
                                                   "wheel_sha256": "a" * 64,
                                                   "missing_flags": [],
                                                   "editable": False,
                                                   "resolves_to_repo_tree":
                                                       False,
                                                   "source_roots": [],
                                                   "import_path":
                                                       "/v/site-packages/"
                                                       "pedacito/__init__.py",
                                                   "sys_prefix": "/v"})
    monkeypatch.setattr(runner, "collect_server_inventory",
                        lambda endpoint: (_ for _ in ()).throw(
                            OSError("no server")))
    monkeypatch.setattr(runner, "collect_model_weights",
                        lambda files, skip: {})
    monkeypatch.setattr(runner, "bwrap_smoke",
                        lambda: {"ok": True, "available": True, "checks": []})
    from pedacito import comparison
    monkeypatch.setattr(comparison, "probe_comparators",
                        lambda **kw: {})
    args = SimpleNamespace(config="/fake/config.toml",
                           out=str(tmp_path / "freeze-out"), force=False,
                           run_id="t", phase=runner.FINAL_PHASE,
                           skip_weight_hashes=False)
    assert runner.cmd_freeze(args) == 2
    assert not (tmp_path / "freeze-out" / "manifest.json").exists()


# ----- D10: harness labels, physical state, schedule counts, drift ----- #

def test_schedule_harness_labels_are_arm_specific():
    """WP9309-D10: the harness label is the actual arm identity."""
    corpora = {"lh7": ["lh7:LH7-01"]}
    arms = {"lh7": ["candidate", "baseline_v092", "baseline_v095",
                    "opencode"]}
    cells = runner.derive_schedule(seed=runner.SEED, corpora=corpora,
                                   arms=arms, tiers=("4B",),
                                   contexts=(8192,), repetitions=1)
    labels = {c["arm"]: c["harness"] for c in cells}
    assert labels == {"candidate": "pedacito",
                      "baseline_v092": "pedacito-v0.9.2",
                      "baseline_v095": "pedacito-v0.9.5",
                      "opencode": "opencode"}


def test_schedule_counts_core_final_optional():
    """WP9309-D10: 2,208 core / 2,928 final minimum / 3,648 optional."""
    dev_registry = {"items": _synthetic_dev_items(), "count": 32}
    lh7_corpus = {"tasks": _synthetic_lh7_tasks(), "task_count": 30}
    candidate = {"version": "0.0.0-test", "wheel_sha256": "cafe0001"}
    base = dict(run_id="r", measurement_phase="development-calibration",
                dev_manifest={}, dev_registry=dev_registry,
                lh7_corpus=lh7_corpus, candidate=candidate,
                baseline_wheels={}, frozen_at="2026-01-01T00:00:00Z",
                server={"endpoint": ENDPOINT}, hardware={}, models={},
                comparators={},
                tiers=runner.DEVELOPMENT_TIERS,
                contexts=runner.PRIMARY_CONTEXTS,
                repetitions=runner.REPETITIONS)
    _, core, _ = runner.build_frozen_manifest(
        arms={"development": ["candidate"],
              "lh7": ["candidate", "baseline_v092"]}, **base)
    assert len(core) == runner.CORE_SCHEDULE_CELLS == 2208
    _, final_min, _ = runner.build_frozen_manifest(
        arms={"development": ["candidate"],
              "lh7": ["candidate", "baseline_v092", "opencode"]}, **base)
    assert len(final_min) == runner.FINAL_MIN_SCHEDULE_CELLS == 2928
    _, optional, _ = runner.build_frozen_manifest(
        arms={"development": ["candidate"],
              "lh7": ["candidate", "baseline_v092", "opencode",
                      "baseline_v095"]}, **base)
    assert len(optional) == runner.OPTIONAL_SCHEDULE_CELLS == 3648


def test_physical_model_state_truthful(tmp_path):
    """WP9309-D10: cold=fresh-load, warm-already-loaded=loaded, warm after a
    window resume (reload)=reloaded."""
    manifest, schedule, _ = _synthetic_manifest(repetitions=2)
    cold_cell = schedule[0]
    warm_cell = next(c for c in schedule if c["lane"] == "development"
                     and c["cold_warm"] == "warm"
                     and c["tier"] == cold_cell["tier"]
                     and c["context"] == cold_cell["context"])
    model_id = runner.TIER_MODEL_IDS[cold_cell["tier"]]

    calls = {"n": 0}

    def run(cell, server):
        calls["n"] += 1
        out = tmp_path / f"out-{calls['n']}-{cell['cell_id']}"
        log = runner.AttemptLog(out / "attempts.jsonl")
        deps, _ = _deps(server=server, dev_result={"passed": True})
        runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                            events=[], lh7_corpus={"tasks": []}, config={},
                            instance=tmp_path / "inst", bwrap_enabled=False,
                            deadline=1e9)
        receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
        return receipts[0]["physical_model_state"]

    assert run(cold_cell, FakeServer()) == "fresh-load"
    assert run(warm_cell, FakeServer(loaded=[model_id])) == "loaded"
    # warm cell after a window resume: nothing loaded -> warm-reload
    assert run(warm_cell, FakeServer(loaded=[])) == "reloaded"


def test_execute_lane_rejects_config_drift_via_identity_gate(tmp_path):
    """WP9309-D10: frozen environment specs must match the live config at
    execute (tested through the identity gate; the lane itself is unchanged
    for the development phase)."""
    manifest, schedule, _ = _synthetic_manifest()
    final = copy.deepcopy(manifest)
    final["measurement_phase"] = runner.FINAL_PHASE
    final["config_sha256"] = "f" * 64
    final["environment_specs"] = {"baseline_v092": {
        "spec": {"command": ["true"], "wheel_sha256": "w" * 64,
                 "version": "0.9.2"}}}
    errors = runner.execute_identity_gate(
        final, {"environments": {"baseline_v092": {"command": ["drifted"]}}},
        candidate={"wheel_sha256": final["candidate"]["wheel_sha256"],
                   "version": final["candidate"]["version"],
                   "missing_flags": [], "import_path": "/v/site-packages/"
                   "pedacito/__init__.py", "sys_prefix": "/v",
                   "editable": False, "resolves_to_repo_tree": False,
                   "source_roots": []})
    assert any("drift" in e for e in errors)


# ----- D12: window cap, phase events, sampler, per-attempt isolation ----- #

def test_attempt_timeout_capped_by_remaining_window(tmp_path):
    """WP9309-D12: the attempt watchdog timeout is capped by the remaining
    window — one attempt can never overrun it by the full 180s cap."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "development")
    clock = FakeClock()
    captured = []
    deps, _ = _deps(server=FakeServer(), dev_result={"passed": True},
                    clock=clock)

    def fake_watchdog(fn, t):
        captured.append(t)
        return fn()

    deps.run_with_timeout = fake_watchdog
    deadline = clock.now + 0.5
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                        events=[], lh7_corpus={"tasks": []}, config={},
                        instance=tmp_path / "inst", bwrap_enabled=False,
                        deadline=deadline)
    assert captured and captured[0] == pytest.approx(0.5)


def test_window_cap_refuses_attempt_when_load_crosses_deadline(tmp_path):
    """WP9309-R2-F04: when the model unload/load crosses the deadline, the
    remaining-window cap must REFUSE the attempt (window-cap blocked receipt
    with the arm's actual artifact) — never fail open to the full 180s cap."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "development")
    clock = FakeClock()  # starts at 1000.0
    deadline = 1010.0    # window ends at 1010.0

    class LoadCrossesDeadline(FakeServer):
        def load(self, model_id, context=None):
            clock.advance(20.0)  # 1000 -> 1020, past the deadline
            self.loaded = [model_id]
            return {"ok": True, "loaded": model_id}

    deps, calls = _deps(server=LoadCrossesDeadline(),
                        dev_result={"passed": True}, clock=clock)
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    result = runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                                 events=[], lh7_corpus={"tasks": []},
                                 config={}, instance=tmp_path / "inst",
                                 bwrap_enabled=False, deadline=deadline)
    assert result["status"] == "blocked"
    assert result.get("reason") == "window-cap"
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    assert len(receipts) == 1
    assert receipts[0]["receipt_kind"] == "attempt-blocked"
    assert receipts[0]["blocked_reason"] == "window-cap"
    # the arm's actual artifact is stamped (candidate wheel), not a fallback
    cand_sha = (manifest.get("candidate") or {}).get("wheel_sha256")
    assert receipts[0]["artifact"]["wheel_sha256"] == cand_sha
    # the harness never ran under the full 180s cap
    assert calls["dev"] == 0


def test_fork_watchdog_preserves_telemetry_end_to_end(tmp_path):
    """WP9309-R2-F01 (CRITICAL): the PRODUCTION fork watchdog must carry the
    child's client.stats / tracker.call_times back to the parent so live
    receipts keep real tokens/calls/first-response/first-useful bounds — the
    old fork discarded them all (zeroed tokens, null first_response/bounds).
    End-to-end through run_single_attempt/execute_cell with
    run_with_timeout=_default_run_with_timeout (not an injected fake)."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "development"
                and c["task_key"].startswith("eval_fixture:"))
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")

    def harness(item, suite, client, cfg, workdir, meta):
        # two chat calls: client.stats + tracker.call_times mutate in the CHILD
        client.chat([{"role": "user", "content": "fix tax"}], 100)
        client.chat([{"role": "user", "content": "fix tax"},
                     {"role": "assistant", "content": "reading"},
                     {"role": "user", "content": "tool output"}], 100)
        meta.setdefault("build_log", []).append("harness-step")
        return {"passed": True, "steps": ["1. read app/main.py"],
                "replies": "done", "changed": ["app/main.py"]}

    deps = runner.ExecuteDeps(
        server=FakeServer(),
        make_client=lambda model_id, context: ScriptedClient(),
        make_cfg=lambda model_id, context: SimpleNamespace(),
        run_dev_task=harness,
        run_with_timeout=runner._default_run_with_timeout,  # PRODUCTION fork
        wall_timeout_s=30,
        clock=time.monotonic,
        sampler=None)
    result = runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                                 events=[], lh7_corpus={"tasks": []},
                                 config={}, instance=tmp_path / "inst",
                                 bwrap_enabled=False, deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    rec = receipts[0]
    assert result["status"] == "measured"
    # tokens/calls survived the fork boundary (zeroed before the fix)
    assert rec["tokens"]["prompt"] is not None and rec["tokens"]["prompt"] > 0
    assert rec["generation"]["calls"] is not None and rec["generation"]["calls"] == 2
    # first response survived
    assert rec["first_response_epoch"] is not None
    # first-useful bound observed (changed path) with non-null bounds
    fu = rec["first_useful_action"]
    assert fu["observed"] is True
    assert fu["kind"] == "edit"
    assert fu["epoch_upper"] is not None
    # (build_log rides the same IPC state_capture/state_merge mechanism as the
    # tokens/calls/bounds asserted above; it is attempt-local meta, not a
    # receipt field, so it is covered by the merge path proven here.)


def test_fork_watchdog_preserves_telemetry_on_harness_exception(tmp_path):
    """WP9309-R2-F01: a harness EXCEPTION in the child still returns the
    committed telemetry (partial stats before the crash) to the parent."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "development")
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")

    def crash_after_calls(item, suite, client, cfg, workdir, meta):
        client.chat([{"role": "user", "content": "fix tax"}], 100)
        raise RuntimeError("harness crashed mid-task")

    deps = runner.ExecuteDeps(
        server=FakeServer(),
        make_client=lambda model_id, context: ScriptedClient(),
        make_cfg=lambda model_id, context: SimpleNamespace(),
        run_dev_task=crash_after_calls,
        run_with_timeout=runner._default_run_with_timeout,
        wall_timeout_s=30, clock=time.monotonic, sampler=None)
    result = runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                                 events=[], lh7_corpus={"tasks": []},
                                 config={}, instance=tmp_path / "inst",
                                 bwrap_enabled=False, deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    rec = receipts[0]
    assert result["status"] == "failed"
    # the crash is preserved AND the pre-crash call was captured
    assert "RuntimeError" in rec["grading"]["failure_reason"]
    assert rec["generation"]["calls"] == 1
    assert rec["tokens"]["prompt"] == 100
    assert rec["first_response_epoch"] is not None


def test_receipt_phase_events_recorded(tmp_path):
    """WP9309-D12: load/unload/workspace-prep/first-inference/finish phase
    events with epochs/durations are recorded on the receipt."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "development")
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps, _ = _deps(server=FakeServer(), dev_result={"passed": True})
    runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                        events=[], lh7_corpus={"tasks": []}, config={},
                        instance=tmp_path / "inst", bwrap_enabled=False,
                        deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    names = {e["event"] for e in receipts[0]["phase_events"]}
    assert {"load", "workspace-prep", "first-inference", "finish"} <= names
    for event in receipts[0]["phase_events"]:
        assert "epoch" in event


def test_periodic_vram_sampler_polls_threadfree(tmp_path):
    """WP9309-D12/R2-F02: thread-free poll-based sampling — peaks recorded or
    honestly missing, and NO background thread exists before/around a fork."""
    import threading
    device = tmp_path / "card1" / "device"
    device.mkdir(parents=True)
    (device / "mem_info_vram_used").write_text("8589934592\n")
    threads_before = threading.active_count()
    sampler = runner.PeriodicVramSampler(interval_s=0.0,
                                         device_dir=str(device))
    sampler.poll()
    sampler.poll()
    sampler.poll()
    # no thread was ever spawned (the old daemon-thread sampler is gone)
    assert threading.active_count() == threads_before
    result = sampler.result()
    assert result["peak_vram_gb"] == pytest.approx(8.0)
    assert result["sampling_interval_s"] == 0.0
    assert result["samples"] >= 1
    assert result["missing_flags"] == []
    # unreadable sysfs -> null interval + explicit flag (never fabricated)
    dead = runner.PeriodicVramSampler(interval_s=0.0,
                                      device_dir=str(tmp_path / "nowhere"))
    dead.poll()
    result = dead.result()
    assert result["peak_vram_gb"] is None
    assert result["sampling_interval_s"] is None
    assert "vram-unreadable" in result["missing_flags"]
    # single-read compatibility contract never claims a periodic interval
    single = runner.PeriodicVramSampler(interval_s=0.5,
                                        device_dir=str(device))()
    assert single["sampling_interval_s"] is None
    assert single["peak_vram_gb"] == pytest.approx(8.0)


def test_fork_watchdog_samples_parentside_without_thread(tmp_path):
    """WP9309-R2-F02: the production fork watchdog polls the sampler in the
    PARENT wait loop; the process is not multi-threaded at fork time."""
    import threading
    device = tmp_path / "card1" / "device"
    device.mkdir(parents=True)
    (device / "mem_info_vram_used").write_text("6442450944\n")  # 6 GiB
    sampler = runner.PeriodicVramSampler(interval_s=0.0,
                                         device_dir=str(device))
    threads_before = threading.active_count()

    def harness():
        # a short-lived child; the parent polls the sampler meanwhile
        time.sleep(0.05)
        return {"passed": True}

    result = runner._default_run_with_timeout(
        harness, 10.0, poll_hook=sampler.poll)
    assert result == {"passed": True}
    assert threading.active_count() == threads_before  # no thread spawned
    assert sampler.result()["peak_vram_gb"] == pytest.approx(6.0)


def test_sampler_reset_clears_accumulation(tmp_path):
    """WP9309-R3-F01: PeriodicVramSampler.reset() clears peak/samples/readable
    so a shared sampler never carries one attempt's accumulation into the
    next."""
    device = tmp_path / "card1" / "device"
    device.mkdir(parents=True)
    vram = device / "mem_info_vram_used"
    vram.write_text(str(12 * 1024 ** 3))  # 12 GiB
    s = runner.PeriodicVramSampler(interval_s=0.0, device_dir=str(device))
    s.poll()
    s.poll()
    assert s.result()["peak_vram_gb"] == pytest.approx(12.0)
    assert s.result()["samples"] >= 1
    s.reset()
    # after reset the accumulation is gone; a lower reading must not be
    # masked by the old peak
    vram.write_text(str(4 * 1024 ** 3))  # 4 GiB
    s.poll()
    r = s.result()
    assert r["peak_vram_gb"] == pytest.approx(4.0)  # NOT 12.0 (stale peak)
    assert r["samples"] == 1                        # count reset, not 2+


def test_sampler_reset_per_attempt_no_stale_peak(tmp_path):
    """WP9309-R3-F01: the shared sampler in build_live_deps must not leak a
    previous attempt's peak into a later attempt (cell0 12GiB then cell1
    4GiB must report 4, not 12)."""
    device = tmp_path / "card1" / "device"
    device.mkdir(parents=True)
    vram = device / "mem_info_vram_used"
    vram.write_text(str(12 * 1024 ** 3))  # attempt 1 sees 12 GiB
    sampler = runner.PeriodicVramSampler(interval_s=0.0,
                                         device_dir=str(device))
    manifest, schedule, _ = _synthetic_manifest()
    cells = [c for c in schedule if c["lane"] == "development"][:2]
    # ONE shared sampler across both attempts (run_with_timeout=None ->
    # non-forked path -> honest single read per attempt)
    deps = runner.ExecuteDeps(
        server=FakeServer(),
        make_client=lambda model_id, context: ScriptedClient(),
        make_cfg=lambda model_id, context: SimpleNamespace(),
        run_dev_task=lambda item, suite, client, cfg, workdir, meta:
            {"passed": True},
        clock=FakeClock(),
        sampler=sampler)
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    runner.execute_cell(cells[0], manifest=manifest, deps=deps, log=log,
                        events=[], lh7_corpus={"tasks": []}, config={},
                        instance=tmp_path / "inst", bwrap_enabled=False,
                        deadline=1e9)
    vram.write_text(str(4 * 1024 ** 3))  # attempt 2 now sees 4 GiB
    runner.execute_cell(cells[1], manifest=manifest, deps=deps, log=log,
                        events=[], lh7_corpus={"tasks": []}, config={},
                        instance=tmp_path / "inst", bwrap_enabled=False,
                        deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    peaks = [r["memory"]["peak_vram_gb"] for r in receipts]
    assert peaks[0] == pytest.approx(12.0)
    assert peaks[1] == pytest.approx(4.0)  # NOT 12.0 (stale peak leak)


def test_isolated_arm_sampler_single_read_honest(tmp_path):
    """WP9309-R3-F01: an isolated arm (no fork poll_hook) reports an honest
    single read (sampling_interval_s null, real peak) rather than a false
    'vram-unreadable' or a stale peak from another attempt."""
    device = tmp_path / "card1" / "device"
    device.mkdir(parents=True)
    (device / "mem_info_vram_used").write_text(str(6 * 1024 ** 3))  # 6 GiB
    sampler = runner.PeriodicVramSampler(interval_s=0.5,
                                         device_dir=str(device))
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "lh7"
                and c["arm"] == "baseline_v092")
    config = {"environments": {"baseline_v092": {
        "command": ["true"], "wheel_sha256": "w" * 64, "version": "0.9.2"}}}
    deps, _ = _deps(lh7_result={"replies": "done", "steps": [],
                                "changed": [], "turns": 1})
    deps.sampler = sampler
    deps.run_isolated_arm = lambda arm_spec, adapter, payload, kind, client, \
        cfg, workdir, meta: {"replies": "done", "steps": [], "changed": [],
                             "turns": 1}
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                        events=[], lh7_corpus={"tasks": _synthetic_lh7_tasks()},
                        config=config, instance=tmp_path / "inst",
                        bwrap_enabled=False, deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    mem = receipts[0]["memory"]
    assert receipts[0]["arm"] == "baseline_v092"
    assert mem["peak_vram_gb"] == pytest.approx(6.0)  # honest single read
    assert mem["sampling_interval_s"] is None          # no periodic claim
    assert "vram-unreadable" not in (
        receipts[0].get("missing_flags", []))          # sysfs WAS readable


def test_flush_state_atomic_replace(tmp_path, monkeypatch):
    """WP9309-R3-F02: _flush_state writes a temp file then os.replace (atomic)
    so a kill mid-flush never leaves a truncated/partial state file."""
    import pickle
    state_file = tmp_path / "state.bin"
    tracker = runner.FirstUsefulActionTracker({"a.py"})
    tracker.state_file = str(state_file)
    tracker.call_times = [{"epoch": 1.0, "phase": "request",
                           "return_epoch": 2.0}]
    client = SimpleNamespace(stats={"calls": 3, "prompt_tokens": 300})
    replaced = []
    real_replace = os.replace

    def fake_replace(src, dst):
        replaced.append((src, dst))
        # the temp source must already hold the COMPLETE snapshot before the
        # atomic move (never a truncated target)
        with open(src, "rb") as handle:
            data = pickle.load(handle)
        assert data["client_stats"]["calls"] == 3
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fake_replace)
    tracker._flush_state(client)
    assert replaced and replaced[0][1] == str(state_file)
    assert replaced[0][0] != str(state_file)          # wrote a temp, not target
    assert replaced[0][0].endswith(".tmp")
    # the final state file is a complete, loadable snapshot
    with open(state_file, "rb") as handle:
        final = pickle.load(handle)
    assert final["client_stats"]["calls"] == 3
    assert len(final["call_times"]) == 1
    # no leftover temp file (os.replace moved it)
    assert not list(tmp_path.glob("*.tmp"))


def test_per_attempt_profile_dirs_created(tmp_path):
    """WP9309-D12: fresh per-attempt HOME/XDG/profile directories exist for
    every attempt (no shared-profile false claims)."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "development")
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps, _ = _deps(server=FakeServer(), dev_result={"passed": True})
    instance = tmp_path / "inst"
    runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                        events=[], lh7_corpus={"tasks": []}, config={},
                        instance=instance, bwrap_enabled=False, deadline=1e9)
    safe = cell["cell_id"].replace("|", "_").replace(":", "_")
    workspace = instance / "work" / f"{safe}#att0"
    for name in ("home", "config", "state", "data", "cache"):
        assert (workspace / "profile" / name).is_dir()


def test_window_overrun_recorded_explicitly():
    """WP9309-D12: an attempt that exceeds its (uncapped) wall cap records the
    overrun explicitly instead of hiding it."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = next(c for c in schedule if c["lane"] == "development")
    import tempfile as _tf
    tmp = Path(_tf.mkdtemp())
    log = runner.AttemptLog(tmp / "attempts.jsonl")

    def slow(fn, t):
        time.sleep(t + 0.12)
        return fn()

    deps = runner.ExecuteDeps(
        server=FakeServer(),
        make_client=lambda model_id, context: ScriptedClient(),
        make_cfg=lambda model_id, context: SimpleNamespace(),
        run_dev_task=lambda item, suite, client, cfg, workdir, meta:
            {"passed": True},
        clock=time.monotonic,
        wall_timeout_s=0.05,
        run_with_timeout=slow)
    runner.execute_cell(cell, manifest=manifest, deps=deps, log=log,
                        events=[], lh7_corpus={"tasks": []}, config={},
                        instance=tmp / "inst", bwrap_enabled=False,
                        deadline=1e9)
    receipts, _ = runner.read_jsonl(tmp / "attempts.jsonl")
    assert "window-overrun" in receipts[0]["missing_flags"]
    assert receipts[0]["window_overrun_s"] > 0


# ----- D13: exact endpoint allowlist, redirects, env denylist ----- #

def test_guarded_http_exact_path_allowlist():
    """WP9309-D13: exact normalized path allowlist — the /api/v1-extra-style
    prefix bypass is closed."""
    guarded = runner.GuardedHTTP(ENDPOINT)
    assert guarded.allows("http://127.0.0.1:11434/api/v1/health")
    assert not guarded.allows("http://127.0.0.1:11434/api/v1-extra")
    assert not guarded.allows("http://127.0.0.1:11434/api/v1/healthX")
    assert not guarded.allows("http://127.0.0.1:11434/v1/chat/completions")
    assert not guarded.allows("http://127.0.0.1:11434/")
    assert not guarded.allows("http://localhost:11434/api/v1/health")
    assert not guarded.allows("http://127.0.0.1:11435/api/v1/health")


def test_guarded_http_redirect_handler_refuses_external_targets():
    """WP9309-D13: redirects are validated; a non-allowlisted target is
    refused instead of followed."""
    guarded = runner.GuardedHTTP(ENDPOINT)
    handler = runner._StrictRedirectHandler(guarded)
    req = urllib.request.Request("http://127.0.0.1:11434/api/v1/health")
    with pytest.raises(runner.ForbiddenTrafficError):
        handler.redirect_request(req, None, 302, "Found", {},
                                 "http://evil.example/redirected")
    with pytest.raises(runner.ForbiddenTrafficError):
        handler.redirect_request(req, None, 302, "Found", {},
                                 "http://127.0.0.1:11434/api/v1-extra")
    # an allowlisted redirect target passes through to the default handler
    new_req = handler.redirect_request(
        req, None, 302, "Found", {},
        "http://127.0.0.1:11434/api/v1/models")
    assert new_req is not None
    assert new_req.full_url == "http://127.0.0.1:11434/api/v1/models"


def test_env_isolation_detects_and_strips_comparator_vars(tmp_path):
    """WP9309-D13: personal OPENCODE_*/OPENCHAMBER_* variables are detected
    by the isolation check and stripped by live isolation."""
    saved = _save_isolation_env()
    try:
        os.environ["OPENCODE_CONFIG"] = "/home/dave/.config/opencode.json"
        os.environ["OPENCODE_PASSWORD"] = "secret"
        os.environ["OPENCHAMBER_RUNTIME"] = "desktop"
        problems = runner.check_env_isolation(dict(os.environ))
        assert any("OPENCODE_CONFIG" in p for p in problems)
        assert any("OPENCHAMBER_RUNTIME" in p for p in problems)
        runner.isolate_environment(tmp_path / "iso2")
        assert "OPENCODE_CONFIG" not in os.environ
        assert "OPENCODE_PASSWORD" not in os.environ
        assert "OPENCHAMBER_RUNTIME" not in os.environ
    finally:
        _restore_isolation_env(saved)


# ----- D14: config example + docs parity ----- #

def test_config_example_parses_and_matches_schema():
    """WP9309-D14: the config example is valid TOML with the full schema the
    runner expects."""
    with open(HERE / "config.example.toml", "rb") as handle:
        cfg = tomllib.load(handle)
    assert cfg["server"]["endpoint"].startswith("http://127.0.0.1:")
    for key in ("backend", "args", "template", "sampling", "reasoning",
                "tools", "effective_context"):
        assert key in cfg["server"]
    for key in ("wheel_path", "wheel_sha256", "source_repo_root"):
        assert key in cfg["candidate"]
    assert "source_repo_roots" in cfg["paths"]
    assert cfg["comparators"]["known_paths"]["opencode"].endswith(
        "opencode-cli")
    profile = cfg["comparators"]["profiles"]["opencode"]
    for key in opencode_adapter.PROFILE_REQUIRED_KEYS:
        assert key in profile, key
    assert profile["disable_external_providers"] is True
    assert profile["personal_config"] is False
    assert profile["local_only"] is True
    assert cfg["sandbox"]["bwrap_enabled"] is True
    # environments section present (all examples commented out by default)
    assert "environments" in cfg


def test_docs_report_repair2_counts_and_status():
    """WP9309-D14: EN/ES docs carry the corrected counts/status/commit."""
    en = (REPO_ROOT / "docs" / "WP9309_LOCAL_BENCHMARKS.md").read_text(
        encoding="utf-8")
    es = (REPO_ROOT / "docs" / "es" / "WP9309_LOCAL_BENCHMARKS.md").read_text(
        encoding="utf-8")
    for doc in (en, es):
        assert "2,928" in doc          # final minimum
        assert "3,648" in doc          # optional v0.9.5
        assert "2,208" in doc          # core
        assert "BLOCKED" in doc        # G6c stays blocked
        assert "wp-9309-r2" in doc     # current branch
        assert "02686081" in doc       # base commit
        assert "74febb6311053b4dbd59a362585cf98a6f7fda5f" not in doc
    # the stale "full matrix = 2,208" claim is gone
    assert "the full 2,208-cell matrix" not in en


# ----- D16: preflight/final separation + human review import ----- #

def test_final_readiness_gate_lists_required_missing():
    """WP9309-D16: the final gate is BLOCKED with explicit missing inputs."""
    gate = runner.final_readiness_gate(
        candidate={"wheel_sha256": None, "missing_flags":
                   ["candidate imports from the repository source tree"],
                   "editable": True, "resolves_to_repo_tree": True,
                   "import_path": str(REPO_ROOT) + "/pedacito/__init__.py",
                   "sys_prefix": "/v", "source_roots": [str(REPO_ROOT)]},
        models={"4B": {"weight_hash_status": "unavailable"}},
        server={"endpoint": ENDPOINT},
        arms={"lh7": ["candidate", "baseline_v092", "opencode"]},
        comparator_verification={},
        bwrap_ok=False,
        environment_specs={"baseline_v092": {"verified": False,
                                             "issues": ["bare path"]}})
    assert gate["status"] == "BLOCKED"
    joined = " ".join(gate["missing"])
    assert "candidate" in joined
    assert "weights" in joined
    assert "baseline_v092" in joined
    assert "comparator opencode" in joined
    assert "bwrap" in joined
    # WP-9309 G6c-prep repair B: the first-useful precision gap and the
    # pending LH7 human-intent review are NO LONGER blocking missing inputs
    # (blocking them made the final freeze circularly impossible); they are
    # explicit non-blocking residuals instead.
    assert "product gap" not in joined
    assert "human-intent review pending" not in joined
    residuals = " ".join(gate["residuals"])
    assert "product gap" in residuals
    assert "LH7 human-intent review pending" in residuals


def test_final_readiness_gate_complete_inputs_pass_with_residuals():
    """WP-9309 G6c-prep repair B: with the REAL inputs complete (candidate
    wheel identity/import isolation, hashed primary-tier weights, frozen
    server metadata, verified baseline environment, verified external
    comparator, bwrap proof) the final gate PASSES. The first-useful
    precision gap and the pending LH7 human-intent review are returned as
    explicit NON-BLOCKING residuals (post-run items: per-row/scorecard
    precision mix and report --human-review independent evidence), never as
    missing inputs — and the gate still fails closed on the real inputs."""
    candidate = {"wheel_sha256": "a" * 64, "version": "1.2.3",
                 "import_path": "/v/site-packages/pedacito/__init__.py",
                 "sys_prefix": "/v", "source_roots": [],
                 "missing_flags": [], "editable": False,
                 "resolves_to_repo_tree": False}
    models = {tier: {"model_id": f"m{tier}", "gguf_sha256": "g" * 64,
                     "weight_hash_status": "hashed"}
              for tier in runner.DEVELOPMENT_TIERS}
    server = {"endpoint": ENDPOINT, "backend": "b", "args": ["--x"],
              "template": "t", "sampling": {"temperature": 0.2},
              "reasoning": "r", "tools": "none", "effective_context": 8192}
    arms = {"development": ["candidate"],
            "lh7": ["candidate", "baseline_v092", "opencode"]}
    kwargs = {"candidate": candidate, "models": models, "server": server,
              "arms": arms,
              "comparator_verification": {"opencode": {"verified": True}},
              "bwrap_ok": True,
              "environment_specs": {"baseline_v092": {"verified": True}}}
    gate = runner.final_readiness_gate(**kwargs)
    assert gate["status"] == "PASS"
    assert gate["missing"] == []
    assert len(gate["residuals"]) == 2
    residuals = " ".join(gate["residuals"])
    assert "first-useful precision" in residuals
    assert "LH7 human-intent review pending" in residuals
    # the gate dict (and therefore the preflight final_qualification block)
    # always carries the residuals — they are never silently dropped
    assert gate["residuals"] == list(runner.GATE_RESIDUALS)
    # fail-closed still holds on the REAL inputs (wheel identity / weights /
    # server metadata / baseline env / comparator verified / bwrap)
    blocked = runner.final_readiness_gate(**{**kwargs, "bwrap_ok": False})
    assert blocked["status"] == "BLOCKED"
    assert any("bwrap" in m for m in blocked["missing"])
    blocked = runner.final_readiness_gate(**{**kwargs,
                                             "comparator_verification": {}})
    assert blocked["status"] == "BLOCKED"
    assert any("comparator" in m for m in blocked["missing"])
    blocked = runner.final_readiness_gate(
        **{**kwargs,
           "environment_specs": {"baseline_v092": {"verified": False,
                                                   "issues": ["bare path"]}}})
    assert blocked["status"] == "BLOCKED"
    assert any("baseline_v092" in m for m in blocked["missing"])
    blocked = runner.final_readiness_gate(
        **{**kwargs,
           "models": {tier: {"weight_hash_status": "unavailable"}
                      for tier in runner.DEVELOPMENT_TIERS}})
    assert blocked["status"] == "BLOCKED"
    assert any("weights" in m for m in blocked["missing"])
    blocked = runner.final_readiness_gate(
        **{**kwargs,
           "server": {"endpoint": ENDPOINT, "backend": "b"}})
    assert blocked["status"] == "BLOCKED"
    assert any("server" in m for m in blocked["missing"])


def test_human_review_document_validation():
    """WP9309-D16: independent review evidence validates; self-certification,
    missing evidence and unknown cells are rejected."""
    good = {
        "schema_version": 1, "review_kind": "lh7-human-intent",
        "reviewer": {"id": "independent-reviewer", "independent": True},
        "entries": [{
            "cell_id": "cell-1", "task_key": "lh7:LH7-01",
            "resolution": "pass",
            "evidence": {"file": "/evidence/x.json",
                         "file_sha256": "a" * 64, "notes": "checked"},
            "reviewed_utc": "2026-01-01T00:00:00Z"}],
    }
    review_map, issues = runner.validate_human_review_document(good)
    assert issues == []
    assert review_map == {"cell-1": "pass"}
    # self-certifying reviewer rejected
    self_cert = copy.deepcopy(good)
    self_cert["reviewer"]["independent"] = False
    _, issues = runner.validate_human_review_document(self_cert)
    assert any("independent" in i for i in issues)
    # pass without evidence rejected (never auto-pass)
    no_evidence = copy.deepcopy(good)
    no_evidence["entries"][0]["evidence"] = {"notes": "trust me"}
    _, issues = runner.validate_human_review_document(no_evidence)
    assert any("evidence" in i for i in issues)
    # unknown cell rejected
    unknown = copy.deepcopy(good)
    unknown["entries"][0]["cell_id"] = "not-scheduled"
    _, issues = runner.validate_human_review_document(
        unknown, scheduled_cell_ids={"cell-1"})
    assert any("not in frozen schedule" in i for i in issues)


def test_report_applies_human_review_only_with_independent_evidence(
        tmp_path):
    """WP9309-D16: a pending LH7 root becomes verified ONLY with validated
    independent review evidence; without it, pending stays pending."""
    manifest, schedule, _ = _synthetic_manifest()
    lh7_cell = next(c for c in schedule if c["lane"] == "lh7"
                    and c["arm"] == "candidate")
    out = tmp_path / "out"
    out.mkdir(parents=True)
    runner.atomic_write_json(out / "manifest.json", manifest)
    runner.atomic_write_json(out / "schedule.json",
                             {"seed": runner.SEED, "cells": schedule})
    receipt = _final_receipt(
        lh7_cell, manifest, passed=True,
        grading={"passed": True, "pending_human_review": True,
                 "verified": False})
    with open(out / "attempts.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(receipt, sort_keys=True) + "\n")

    def scorecard_for(args_extra):
        args = SimpleNamespace(manifest=str(out / "manifest.json"),
                               out=str(out), v095="", **args_extra)
        assert runner.cmd_report(args) == 0
        return json.loads((out / "scorecard.json").read_text())

    sc = scorecard_for({"human_review": ""})
    cell = next(c for c in sc["cells"] if c["corpus"] == "lh7"
                and c["arm"] == "candidate"
                and c["repetition"] == lh7_cell["repetition"])
    assert cell["roots_verified"] == 0
    assert cell["pending_human_review"] == 1
    assert sc["human_review"]["imported"] is False

    review = {
        "schema_version": 1, "review_kind": "lh7-human-intent",
        "reviewer": {"id": "independent-reviewer", "independent": True},
        "entries": [{
            "cell_id": lh7_cell["cell_id"],
            "task_key": lh7_cell["task_key"], "resolution": "pass",
            "evidence": {"file": "/evidence/x.json",
                         "file_sha256": "a" * 64, "notes": "checked"},
            "reviewed_utc": "2026-01-01T00:00:00Z"}],
    }
    review_path = tmp_path / "review.json"
    review_path.write_text(json.dumps(review), encoding="utf-8")
    sc = scorecard_for({"human_review": str(review_path)})
    cell = next(c for c in sc["cells"] if c["corpus"] == "lh7"
                and c["arm"] == "candidate"
                and c["repetition"] == lh7_cell["repetition"])
    assert cell["roots_verified"] == 1
    assert sc["human_review"]["imported"] is True

    # an invalid review document fails the report (never silently ignored)
    bad_review = copy.deepcopy(review)
    bad_review["reviewer"]["independent"] = False
    bad_path = tmp_path / "bad-review.json"
    bad_path.write_text(json.dumps(bad_review), encoding="utf-8")
    args = SimpleNamespace(manifest=str(out / "manifest.json"),
                           out=str(out), v095="",
                           human_review=str(bad_path))
    assert runner.cmd_report(args) == 2


def test_first_useful_bound_declared_method():
    """WP9309-D08: the bound implements the manifest method — lower = previous
    call return, upper = request time of the first later call carrying the
    observation; single-exchange falls back to the final call return."""
    tracker = runner.FirstUsefulActionTracker({"shop/pricing.py"})
    client = ScriptedClient(reply="edited shop/pricing.py")
    tracker.wrap(client)
    # call 1: initial prompt only
    client.chat([{"role": "user", "content": "fix tax"}], 100)
    first_request = tracker.call_times[0]["epoch"]
    first_return = tracker.call_times[0]["return_epoch"]
    # call 2: messages grew (the observation rides here)
    client.chat([{"role": "user", "content": "fix tax"},
                 {"role": "assistant", "content": "reading"},
                 {"role": "user", "content": "tool output"}], 100)
    second_request = tracker.call_times[1]["epoch"]
    result = tracker.finalize(
        steps=["1. read shop/pricing.py"], reply="", changed=[])
    assert result["observed"] is True
    assert result["epoch_upper"] == second_request
    assert result["epoch_lower"] == first_return
    assert "first-useful-bound-approximate" in result["missing_flags"]
    assert first_request is not None


def test_first_useful_bound_single_exchange_fallback():
    """WP9309-D08: a single exchange has no previous call return — upper is
    the final call return, lower stays null with a flag."""
    tracker = runner.FirstUsefulActionTracker({"a.py"})
    client = ScriptedClient(reply="changed a.py")
    tracker.wrap(client)
    client.chat([{"role": "user", "content": "do it"}], 100)
    result = tracker.finalize(steps=[], reply="I changed a.py", changed=[])
    assert result["observed"] is True
    assert result["epoch_upper"] == tracker.call_times[-1]["return_epoch"]
    assert result["epoch_lower"] is None
    assert "first-useful-bound-lower-unavailable" in result["missing_flags"]


# --------------------------------------------------------------------------- #
# WP-9630 product action telemetry consumption (pedacito.actions.v1)
# --------------------------------------------------------------------------- #

def _product_fu(*, kind="edit", precision="exact", ts=None, seq=3,
                elapsed=1.5, lower=None, upper=None, observed=True,
                missing_flags=()):
    """One product first_useful_action dict in the WP-9630 shape."""
    ts = time.time() if ts is None else ts
    if precision == "bounded":
        lower = ts - 0.5 if lower is None else lower
        upper = ts + 0.25 if upper is None else upper
    else:
        lower = ts if lower is None else lower
        upper = ts if upper is None else upper
    return {"kind": kind, "observed": observed, "timestamp_epoch": ts,
            "timestamp_mono": ts, "elapsed_s": elapsed,
            "epoch_lower": lower, "epoch_upper": upper,
            "precision": precision, "action_seq": seq,
            "missing_flags": list(missing_flags)}


def _product_telemetry_row(passed=True, *, fu=None, truncated=False,
                           dropped=0, entries=None, **extra):
    """A development harness row shaped like the WP-9630 product output:
    an evalrun.run_task / run_rubric_task row with the additive telemetry
    fields (int steps included — the crash-safe path)."""
    now = time.time()
    row = _evalrun_shaped_row(passed)
    row["first_useful_action"] = fu if fu is not None else _product_fu()
    row["action_log_meta"] = {
        "schema_version": "pedacito.actions.v1",
        "truncated": truncated, "dropped": dropped,
        "complete": not truncated and dropped == 0}
    row["timestamps"] = {"task_started_epoch": now - 5.0,
                         "task_started_mono": 1000.0,
                         "task_finished_epoch": now,
                         "task_finished_mono": 1005.0}
    row["action_log"] = entries if entries is not None else [{
        "seq": 3, "start_epoch": now - 3.0, "end_epoch": now - 2.5,
        "start_mono": 1002.0, "end_mono": 1002.5, "duration_s": 0.5,
        "phase": "edit", "action": "edit_file", "source": "two_phase",
        "role": "worker", "target": "shop/pricing.py",
        "targets": ["shop/pricing.py"], "ok": True, "useful_kind": "edit",
        "root_task_id": None, "attempt_id": None, "child_id": None,
        "parent_action_id": None, "meta": {}}]
    row["changed"] = ["shop/pricing.py"]
    row.update(extra)
    return row


def test_product_telemetry_exact_first_useful_consumed_eval_fixture(tmp_path):
    """WP-9630: an eval_fixture row with an observed product first_useful_action
    is consumed verbatim — exact precision, product timestamp/kind/seq/elapsed,
    product missing flags preserved; the runner never adds an approximate flag
    on top of a product claim. The int steps count stays crash-safe."""
    row = _product_telemetry_row(True)
    expected = row["first_useful_action"]
    result, receipts, events, _, _ = _run_dev_cell(
        tmp_path, lambda count, item: dict(row))
    assert result["status"] == "measured"
    rec = receipts[0]
    fu = rec["first_useful_action"]
    assert fu["observed"] is True
    assert fu["source"] == "product-action-log"
    assert fu["precision"] == "exact"
    assert fu["kind"] == "edit"
    assert fu["timestamp_epoch"] == expected["timestamp_epoch"]
    assert fu["epoch_lower"] == expected["epoch_lower"]
    assert fu["epoch_upper"] == expected["epoch_upper"]
    assert fu["action_seq"] == 3
    assert fu["elapsed_s"] == 1.5
    assert "first-useful-bound-approximate" not in fu["missing_flags"]
    assert "first-useful-action-unobservable" not in fu["missing_flags"]
    # the int steps count is still surfaced safely alongside telemetry
    assert rec["harness_metrics"]["steps"] == 3
    # additive bounded action-log summary (redacted scalars only)
    summary = rec["action_log_summary"]
    assert summary["present"] is True
    assert summary["schema_version"] == "pedacito.actions.v1"
    assert summary["entries"] == 1
    assert summary["truncated"] is False
    assert summary["first_useful_entry"]["useful_kind"] == "edit"
    assert summary["first_useful_entry"]["action"] == "edit_file"
    assert summary["first_useful_source"] == "product-action-log"
    assert summary["first_useful_precision"] == "exact"
    assert not any(e["event"] in ("cell-crash", "attempt-crash-fallback")
                   for e in events)


def test_product_telemetry_bounded_reply_citation_consumed(tmp_path):
    """WP-9630: a bounded product first_useful_action (reply window) is
    consumed with its precision and bounds intact."""
    fu = _product_fu(kind="reply_citation", precision="bounded", seq=7)
    row = _product_telemetry_row(True, fu=fu)
    result, receipts, events, _, _ = _run_dev_cell(
        tmp_path, lambda count, item: dict(row))
    rec = receipts[0]
    consumed = rec["first_useful_action"]
    assert consumed["observed"] is True
    assert consumed["source"] == "product-action-log"
    assert consumed["precision"] == "bounded"
    assert consumed["kind"] == "reply_citation"
    assert consumed["epoch_lower"] == fu["epoch_lower"]
    assert consumed["epoch_upper"] == fu["epoch_upper"]
    assert consumed["epoch_lower"] < consumed["timestamp_epoch"] \
        <= consumed["epoch_upper"]
    assert consumed["action_seq"] == 7


def test_product_telemetry_rubric_and_noisy_rows_consumed(tmp_path):
    """WP-9630: language_rubric and noisy_workspace rows (run_rubric_task
    shape) carry the same additive telemetry and are consumed identically."""
    manifest, schedule, _ = _synthetic_manifest()
    for prefix in ("language_rubric:", "noisy_workspace:"):
        cell = _dev_cell(schedule, prefix)
        out = tmp_path / f"out-{prefix.rstrip(':')}"
        log = runner.AttemptLog(out / "attempts.jsonl")
        row = _product_telemetry_row(True)
        deps, _calls = _deps(server=FakeServer(),
                             dev_result=lambda count, item: dict(row))
        result = runner.execute_cell(
            cell, manifest=manifest, deps=deps, log=log, events=[],
            lh7_corpus={"tasks": []}, config={}, instance=tmp_path / "inst",
            bwrap_enabled=False, deadline=1e9)
        assert result["status"] == "measured"
        receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
        fu = receipts[0]["first_useful_action"]
        assert fu["source"] == "product-action-log"
        assert fu["precision"] == "exact"
        assert fu["observed"] is True
        assert receipts[0]["action_log_summary"]["present"] is True


def test_run_build_task_surfaces_result_object_telemetry(monkeypatch,
                                                         tmp_path):
    """WP-9630: run_build_task surfaces the additive telemetry carried by the
    BenchmarkResult-shaped object (attribute access) without changing the
    existing returned fields."""
    from pedacito import benchmarks
    now = time.time()
    fu = _product_fu(ts=now - 1.0)
    result_obj = SimpleNamespace(
        generation_rc=0, generation_error="",
        model_tests=SimpleNamespace(ok=True),
        rubric=SimpleNamespace(ok=True),
        repair_rounds=1, duration=2.5,
        requirement_ledger=[{"requirement": "calc.py", "state": "VERIFIED"}],
        first_useful_action=fu,
        action_log_meta={"schema_version": "pedacito.actions.v1",
                         "truncated": False, "dropped": 0, "complete": True},
        timestamps={"task_started_epoch": now - 5.0,
                    "task_finished_epoch": now},
        action_log=[{"seq": 3, "action": "edit_file", "phase": "edit",
                     "ok": True, "useful_kind": "edit", "duration_s": 0.5}],
        changed=["calc.py"])
    monkeypatch.setattr(benchmarks, "run_benchmark", lambda **kwargs: result_obj)
    result = runner.run_build_task({"id": "rpn_expression_calc"}, None, None,
                                   tmp_path, {"attempt_id": "att-1"})
    # existing fields preserved
    assert result["passed"] is True
    assert result["repair_rounds"] == 1
    assert result["deliverables"] == ["calc.py"]
    # additive telemetry surfaced
    assert result["first_useful_action"] == fu
    assert result["action_log_meta"]["schema_version"] == "pedacito.actions.v1"
    assert result["action_log_entries"] == 1
    assert result["action_log_schema_version"] == "pedacito.actions.v1"
    assert result["changed"] == ["calc.py"]
    assert result["result"] is result_obj


def test_run_build_task_surfaces_to_dict_telemetry(monkeypatch, tmp_path):
    """WP-9630: a result object exposing telemetry through to_dict() (the
    BenchmarkResult serialization path) is consumed too."""
    from pedacito import benchmarks
    now = time.time()
    fu = _product_fu(ts=now - 2.0, seq=9)

    class ResultLike:
        generation_rc = 0
        generation_error = ""
        model_tests = SimpleNamespace(ok=True)
        rubric = SimpleNamespace(ok=True)
        repair_rounds = 0
        duration = 1.0
        requirement_ledger: list = []

        def to_dict(self, **kwargs):
            return {
                "first_useful_action": fu,
                "action_log_meta": {"schema_version": "pedacito.actions.v1",
                                    "truncated": False, "dropped": 0,
                                    "complete": True},
                "timestamps": {"task_started_epoch": now - 6.0},
                "action_log": [{"seq": 9, "action": "write", "phase": "edit",
                                "ok": True, "useful_kind": "edit",
                                "duration_s": 0.25}],
                "changed": ["app.py"],
            }

    monkeypatch.setattr(benchmarks, "run_benchmark", lambda **kwargs: ResultLike())
    result = runner.run_build_task({"id": "ttl_lru_cache"}, None, None,
                                   tmp_path, {})
    assert result["passed"] is True
    assert result["first_useful_action"] == fu
    assert result["action_log_entries"] == 1
    assert result["changed"] == ["app.py"]


def test_build_cell_consumes_nested_result_object_telemetry(tmp_path):
    """WP-9630 end-to-end: a benchmark_build cell whose harness row carries a
    nested result OBJECT with telemetry (the run_build_task return shape) is
    consumed; truncated/partial action_log flags are preserved honestly."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = _dev_cell(schedule, "benchmark_build:")
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    now = time.time()
    fu = _product_fu(ts=now - 1.0, kind="edit", seq=4)
    nested = SimpleNamespace(
        first_useful_action=fu,
        action_log_meta={"schema_version": "pedacito.actions.v1",
                         "truncated": True, "dropped": 2, "complete": False},
        timestamps={}, action_log=[], changed=["calc.py"])
    build_row = {"passed": True, "generation_ok": True, "model_tests_ok": True,
                 "rubric_ok": True, "repair_rounds": 0, "duration": 1.0,
                 "generation_error": "", "deliverables": [], "result": nested}
    deps, _calls = _deps(
        server=FakeServer(),
        build_result=lambda count, item: dict(build_row))
    runner.execute_cell(cell, manifest=manifest, deps=deps, log=log, events=[],
                        lh7_corpus={"tasks": []}, config={},
                        instance=tmp_path / "inst", bwrap_enabled=False,
                        deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    rec = receipts[0]
    consumed = rec["first_useful_action"]
    assert consumed["observed"] is True
    assert consumed["source"] == "product-action-log"
    assert consumed["precision"] == "exact"
    summary = rec["action_log_summary"]
    assert summary["present"] is True
    assert summary["truncated"] is True
    assert summary["dropped"] == 2
    assert summary["complete"] is False


def test_truncated_action_log_flags_preserved(tmp_path):
    """WP-9630: truncated/partial action logs keep their meta flags on the
    receipt; truncation preserves the earliest actions, so an observed
    product first_useful_action is still consumed."""
    row = _product_telemetry_row(True, truncated=True, dropped=3)
    result, receipts, events, _, _ = _run_dev_cell(
        tmp_path, lambda count, item: dict(row))
    rec = receipts[0]
    assert rec["first_useful_action"]["source"] == "product-action-log"
    summary = rec["action_log_summary"]
    assert summary["truncated"] is True
    assert summary["dropped"] == 3
    assert summary["complete"] is False


def test_product_unobservable_falls_back_to_tracker_approx(tmp_path):
    """WP-9630: a product first_useful_action with observed=false is NEVER
    claimed as product-observed; the runner tracker fallback keeps working
    with explicit source/approximate flags and the product flags preserved."""
    fu = _product_fu(observed=False, missing_flags=["no_useful_action"])
    row = _product_telemetry_row(True, fu=fu, changed=["shop/pricing.py"])
    result, receipts, events, _, _ = _run_dev_cell(
        tmp_path, lambda count, item: dict(row))
    rec = receipts[0]
    consumed = rec["first_useful_action"]
    # the tracker fallback observed the applied change (approximate, NOT exact)
    assert consumed["observed"] is True
    assert consumed["kind"] == "edit"
    assert consumed["source"] == "runner-tracker"
    assert consumed["precision"] == "approximate"
    assert "product-first-useful-unobserved" in consumed["missing_flags"]
    assert "no_useful_action" in consumed["missing_flags"]
    # telemetry was present: the summary records it with the fallback source
    assert rec["action_log_summary"]["present"] is True
    assert rec["action_log_summary"]["first_useful_source"] == "runner-tracker"


def test_product_unobservable_and_no_steps_stays_unobservable(tmp_path):
    """WP-9630: product unobserved AND nothing runner-observable stays
    unobservable — null bounds with honest flags, never fabricated."""
    fu = _product_fu(observed=False, missing_flags=["no_useful_action"])
    row = _product_telemetry_row(True, fu=fu, changed=[])
    result, receipts, events, _, _ = _run_dev_cell(
        tmp_path, lambda count, item: dict(row))
    rec = receipts[0]
    consumed = rec["first_useful_action"]
    assert consumed["observed"] is False
    assert consumed["epoch_lower"] is None and consumed["epoch_upper"] is None
    assert consumed["precision"] is None
    assert consumed["source"] == "runner-tracker"
    flags = consumed["missing_flags"]
    assert "first-useful-action-unobservable" in flags
    assert "product-first-useful-unobserved" in flags
    assert "no_useful_action" in flags


def test_old_row_without_telemetry_uses_tracker_fallback(tmp_path):
    """WP-9630: an old harness row with NO telemetry keys keeps working via
    the runner tracker fallback — explicit source/approximate flags, never
    an exact claim, and present=False in the additive summary."""
    row = _evalrun_shaped_row(True)
    row["changed"] = ["shop/pricing.py"]
    result, receipts, events, _, _ = _run_dev_cell(
        tmp_path, lambda count, item: dict(row))
    rec = receipts[0]
    fu = rec["first_useful_action"]
    assert fu["observed"] is True
    assert fu["kind"] == "edit"
    assert fu["source"] == "runner-tracker"
    assert fu["precision"] == "approximate"
    assert not any(f.startswith("product-") for f in fu["missing_flags"])
    assert rec["action_log_summary"]["present"] is False
    assert rec["action_log_summary"]["schema_version"] is None


def test_invalid_product_timestamp_rejected_and_flagged(tmp_path):
    """WP-9630: a product timestamp outside the attempt window is rejected —
    the receipt flags it and falls back to the honest runner approximation
    instead of consuming the impossible claim."""
    fu = _product_fu(ts=1.0)  # 1970: far before the attempt window
    row = _product_telemetry_row(True, fu=fu, changed=["shop/pricing.py"])
    result, receipts, events, _, _ = _run_dev_cell(
        tmp_path, lambda count, item: dict(row))
    rec = receipts[0]
    consumed = rec["first_useful_action"]
    assert consumed["source"] == "runner-tracker"
    assert consumed["precision"] == "approximate"
    assert "product-telemetry-timestamp-before-attempt" in \
        consumed["missing_flags"]
    # the rejected product timestamp never reaches the receipt bounds
    assert consumed.get("timestamp_epoch") != fu["timestamp_epoch"]


def test_invalid_product_telemetry_variants_rejected(tmp_path):
    """WP-9630: bound-invariant violations, unknown precision and malformed
    fields are rejected with explicit flags — the runner never consumes or
    silently corrects them."""
    # bound invariant violated (lower > upper)
    fu = _product_fu(precision="bounded")
    fu["epoch_lower"] = fu["timestamp_epoch"] + 1.0
    fu["epoch_upper"] = fu["timestamp_epoch"] - 1.0
    row = _product_telemetry_row(True, fu=fu, changed=["shop/pricing.py"])
    _, receipts, _, _, _ = _run_dev_cell(
        tmp_path / "a", lambda count, item: dict(row))
    consumed = receipts[0]["first_useful_action"]
    assert consumed["source"] == "runner-tracker"
    assert "product-telemetry-bound-invariant-violated" in \
        consumed["missing_flags"]
    # unknown precision value
    fu2 = _product_fu()
    fu2["precision"] = "approximate"
    row2 = _product_telemetry_row(True, fu=fu2, changed=["shop/pricing.py"])
    _, receipts2, _, _, _ = _run_dev_cell(
        tmp_path / "b", lambda count, item: dict(row2))
    consumed2 = receipts2[0]["first_useful_action"]
    assert consumed2["source"] == "runner-tracker"
    assert "product-telemetry-invalid-precision" in \
        consumed2["missing_flags"]
    # non-numeric timestamp
    fu3 = _product_fu()
    fu3["timestamp_epoch"] = "not-a-number"
    row3 = _product_telemetry_row(True, fu=fu3, changed=["shop/pricing.py"])
    _, receipts3, _, _, _ = _run_dev_cell(
        tmp_path / "c", lambda count, item: dict(row3))
    consumed3 = receipts3[0]["first_useful_action"]
    assert consumed3["source"] == "runner-tracker"
    assert "product-telemetry-invalid-timestamp" in \
        consumed3["missing_flags"]


def test_product_telemetry_validation_unit():
    """WP-9630: the validator preserves product missing flags and rejects
    without fabricating; extract never crashes on malformed carriers."""
    fu = _product_fu(missing_flags=["missing_task_start"])
    validated, flags = runner.validate_product_first_useful(fu)
    assert validated is not None and flags == []
    assert validated["missing_flags"] == ["missing_task_start"]
    # unobserved preserves the product flags
    fu_u = _product_fu(observed=False, missing_flags=["no_useful_action"])
    validated_u, flags_u = runner.validate_product_first_useful(fu_u)
    assert validated_u is None
    assert "product-first-useful-unobserved" in flags_u
    assert "no_useful_action" in flags_u
    # malformed carriers degrade to None, never raise
    assert runner.extract_product_telemetry(None) is None
    assert runner.extract_product_telemetry({}) is None
    assert runner.extract_product_telemetry({"changed": ["x.py"]}) is None
    assert runner.extract_product_telemetry(42) is None
    assert runner.extract_product_telemetry(object()) is None
    # the LH7-style row (runner-collected changed, no telemetry markers) is
    # NOT product telemetry
    assert runner.extract_product_telemetry(
        {"replies": "done", "steps": [], "changed": ["a.py"], "turns": 1}) \
        is None


def test_scorecard_first_useful_precision_counts_and_exact_preference():
    """WP-9630: scorecard aggregation counts the precision mix honestly and
    prefers the exact product timestamp when present; unobserved stays
    counted as unobserved, never as a measurement."""
    manifest, schedule, dev_cells = _scorecard_inputs()
    cell_a, cell_b, cell_c, cell_d = dev_cells[0], dev_cells[1], dev_cells[2], \
        dev_cells[3]
    rec_exact = _final_receipt(cell_a, manifest, passed=True)
    rec_exact["first_useful_action"] = {
        "kind": "edit", "observed": True, "source": "product-action-log",
        "precision": "exact", "timestamp_epoch": 102.0,
        "timestamp_mono": 102.0, "elapsed_s": 2.0, "epoch_lower": 102.0,
        "epoch_upper": 102.0, "action_seq": 3, "missing_flags": []}
    rec_bounded = _final_receipt(cell_b, manifest, passed=True)
    rec_bounded["first_useful_action"] = {
        "kind": "reply_citation", "observed": True,
        "source": "product-action-log", "precision": "bounded",
        "timestamp_epoch": 103.0, "epoch_lower": 102.5, "epoch_upper": 104.0,
        "action_seq": 5, "missing_flags": []}
    rec_approx = _final_receipt(cell_c, manifest, passed=True)
    rec_approx["first_useful_action"] = {
        "kind": "edit", "observed": True, "source": "runner-tracker",
        "precision": "approximate", "epoch_lower": 100.5,
        "epoch_upper": 105.0,
        "missing_flags": ["first-useful-bound-approximate"]}
    # cell_d keeps the default unobserved receipt shape
    receipts = [rec_exact, rec_bounded, rec_approx,
                _final_receipt(cell_d, manifest, passed=True)]
    card = runner.build_scorecard(receipts, schedule, manifest)
    cell = next(c for c in card["cells"] if c["corpus"] == "development"
                and c["tier"] == "4B" and c["context"] == 8192
                and c["repetition"] == 0)
    assert cell["first_useful_precision_counts"] == {
        "exact": 1, "bounded": 1, "approximate": 1, "unobserved": 1}
    # exact receipt: timestamp_epoch preferred (102 - 100 = 2.0); bounded
    # uses its upper bound (104 - 100 = 4.0); approximate uses its upper
    # bound (105 - 100 = 5.0); unobserved contributes nothing
    assert cell["p50_first_useful_seconds"] == 4.0
    assert sorted(cell["first_useful_seconds"]) == [2.0, 4.0, 5.0]


def test_report_and_verify_accept_additive_telemetry_fields(tmp_path):
    """WP-9630: receipts carrying the additive telemetry fields validate,
    score and render without breaking the report/verify contracts."""
    manifest, schedule, _ = _synthetic_manifest()
    out = tmp_path / "out"
    out.mkdir(parents=True)
    runner.atomic_write_json(out / "manifest.json", manifest)
    runner.atomic_write_json(out / "schedule.json",
                             {"seed": runner.SEED, "cells": schedule})
    rec = _final_receipt(schedule[0], manifest, passed=True)
    rec["first_useful_action"] = {
        "kind": "edit", "observed": True, "source": "product-action-log",
        "precision": "exact", "timestamp_epoch": 102.0,
        "timestamp_mono": 102.0, "elapsed_s": 2.0, "epoch_lower": 102.0,
        "epoch_upper": 102.0, "action_seq": 3, "missing_flags": []}
    rec["action_log_summary"] = {
        "present": True, "schema_version": "pedacito.actions.v1",
        "truncated": False, "dropped": 0, "complete": True, "entries": 4,
        "first_useful_entry": {"action": "edit_file", "phase": "edit",
                               "seq": 3, "useful_kind": "edit", "ok": True,
                               "duration_s": 0.5},
        "first_useful_source": "product-action-log",
        "first_useful_precision": "exact"}
    rec["receipt_sha256"] = runner.sha256_json(
        {k: v for k, v in rec.items() if k != "receipt_sha256"})
    # receipt validation accepts the additive fields (no schema break)
    problems = runner.validate_receipt(rec, manifest=manifest,
                                       task_digests={},
                                       expected_artifact_sha=None,
                                       cell_map=None, artifact_map=None,
                                       strict=False)
    assert problems == []
    log = runner.AttemptLog(out / "attempts.jsonl")
    log.append(rec)
    args = SimpleNamespace(manifest=str(out / "manifest.json"), out=str(out),
                           v095="")
    assert runner.cmd_report(args) == 0
    sc = json.loads((out / "scorecard.json").read_text())
    cell = next(c for c in sc["cells"] if c["corpus"] == "development")
    assert cell["first_useful_precision_counts"]["exact"] == 1
    md = (out / "scorecard.md").read_text()
    assert "First-useful precision mix" in md
    verification = runner.verify_run(manifest, schedule, out)
    names = {c["name"]: c for c in verification["checks"]}
    assert names["receipt-hashes"]["ok"] is True
    assert verification["coverage"]["measured_cells"] == 1


# --------------------------------------------------------------------------- #
# WP-9309 runner action_log consumer REPAIR 1 (AL-F01..AL-F05)
# --------------------------------------------------------------------------- #

def _comparator_row(now: float | None = None) -> dict:
    """A VALID opencode_adapter comparator row (REQUIRED_ROW_FIELDS incl.
    timestamps) — it carries NO product action telemetry."""
    now = time.time() if now is None else now
    return {"replies": "done", "steps": ["s1"], "changed": ["f"],
            "turns": 1, "timestamps": {"start_epoch": now - 1.0,
                                       "finish_epoch": now},
            "tokens": {"prompt": 10, "output": 5},
            "metrics": {"calls": 1}, "failure": None}


def _default_empty_benchmark_result(tmp_path):
    """A real BenchmarkResult with the WP-9630 telemetry defaults empty
    (action_log=[], action_log_meta={}, timestamps={}, first_useful_action=
    None)."""
    from pedacito import benchmarks
    ok = benchmarks.SuiteResult(kind="model_tests", ok=True, passed=1,
                                total=1, returncode=0)
    return benchmarks.BenchmarkResult(
        benchmark_id="b", title="t", category="c", profile="p", model="m",
        project_dir=tmp_path, base_dir=tmp_path, started_at="2026-01-01",
        duration=1.0, generation_rc=0, generation_error="", stats={},
        repair_rounds=0, requirement_ledger=[], model_tests=ok, rubric=ok)


def test_al_f01_comparator_row_not_product_telemetry():
    """AL-F01: a VALID comparator row (timestamps dict, no action log) is not
    classified as product telemetry — extract returns None (no fabricated
    action_log_summary / malformed flag)."""
    row = _comparator_row()
    assert opencode_adapter.validate_row(row) == []  # genuinely valid
    assert runner.extract_product_telemetry(row) is None
    # timestamps alone is not a marker key
    assert "timestamps" not in runner.PRODUCT_TELEMETRY_MARKER_KEYS


def test_al_f01_default_empty_benchmark_result_not_telemetry(tmp_path):
    """AL-F01: a default-empty BenchmarkResult (action_log=[], meta={},
    timestamps={}) is not classified as (malformed) product telemetry."""
    result = _default_empty_benchmark_result(tmp_path)
    assert result.action_log == [] and result.action_log_meta == {}
    assert result.first_useful_action is None
    assert runner.extract_product_telemetry(result) is None
    # through a build-shaped row whose nested result is default-empty
    row = {"passed": True, "generation_ok": True, "model_tests_ok": True,
           "rubric_ok": True, "repair_rounds": 0, "duration": 1.0,
           "generation_error": "", "deliverables": [], "result": result}
    assert runner.extract_product_telemetry(row) is None


def test_al_f01_comparator_row_through_run_single_attempt(tmp_path):
    """AL-F01 end-to-end: a valid comparator row through run_single_attempt
    yields action_log_summary.present=false and no malformed flag."""
    row = _comparator_row()
    result, receipts, events, _, _ = _run_dev_cell(
        tmp_path, lambda count, item: dict(row))
    rec = receipts[0]
    assert rec["action_log_summary"]["present"] is False
    assert rec["action_log_summary"]["schema_version"] is None
    fu = rec["first_useful_action"]
    assert not any(f == "product-telemetry-malformed"
                   for f in fu.get("missing_flags", []))
    assert not any(e["event"] in ("cell-crash", "attempt-crash-fallback")
                   for e in events)


def test_al_f01_default_empty_result_through_run_single_attempt(tmp_path):
    """AL-F01 end-to-end: a default-empty BenchmarkResult (nested) through a
    build cell yields action_log_summary.present=false, no malformed flag."""
    manifest, schedule, _ = _synthetic_manifest()
    cell = _dev_cell(schedule, "benchmark_build:")
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    result_obj = _default_empty_benchmark_result(tmp_path)
    build_row = {"passed": True, "generation_ok": True, "model_tests_ok": True,
                 "rubric_ok": True, "repair_rounds": 0, "duration": 1.0,
                 "generation_error": "", "deliverables": [],
                 "result": result_obj}
    deps, _calls = _deps(
        server=FakeServer(),
        build_result=lambda count, item: dict(build_row))
    runner.execute_cell(cell, manifest=manifest, deps=deps, log=log, events=[],
                        lh7_corpus={"tasks": []}, config={},
                        instance=tmp_path / "inst", bwrap_enabled=False,
                        deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    rec = receipts[0]
    assert rec["action_log_summary"]["present"] is False
    fu = rec["first_useful_action"]
    assert not any(f == "product-telemetry-malformed"
                   for f in fu.get("missing_flags", []))


def test_al_f02_run_build_task_surfaces_action_log(monkeypatch, tmp_path):
    """AL-F02: run_build_task surfaces the raw action_log from the
    BenchmarkResult so the returned row is self-contained (entries>0)."""
    from pedacito import benchmarks
    now = time.time()
    fu = {"kind": "lookup", "observed": True, "timestamp_epoch": now,
          "timestamp_mono": now, "elapsed_s": 0.1, "epoch_lower": now,
          "epoch_upper": now, "precision": "exact", "action_seq": 1,
          "missing_flags": []}
    result_obj = SimpleNamespace(
        generation_rc=0, generation_error="",
        model_tests=SimpleNamespace(ok=True),
        rubric=SimpleNamespace(ok=True), repair_rounds=0, duration=1.0,
        requirement_ledger=[], first_useful_action=fu,
        action_log_meta={"schema_version": "pedacito.actions.v1",
                         "truncated": False, "dropped": 0, "complete": True},
        timestamps={}, changed=["calc.py"],
        action_log=[{"seq": 1, "action": "read", "phase": "lookup",
                     "ok": True, "useful_kind": "lookup", "duration_s": 0.1},
                    {"seq": 2, "action": "edit", "phase": "edit", "ok": True,
                     "useful_kind": "edit", "duration_s": 0.2}])
    monkeypatch.setattr(benchmarks, "run_benchmark", lambda **kw: result_obj)
    row = runner.run_build_task({"id": "rpn_expression_calc"}, None, None,
                                tmp_path, {"attempt_id": "att-1"})
    # the row is self-contained: raw action_log surfaced
    assert isinstance(row["action_log"], list) and len(row["action_log"]) == 2
    assert row["action_log_entries"] == 2
    # extract on the returned row yields entries>0 and a bounded first-useful
    # entry whose useful_kind matches the action_seq
    tel = runner.extract_product_telemetry(row)
    assert tel is not None and tel["entries"] == 2
    assert tel["first_useful_entry"]["useful_kind"] == "lookup"
    assert tel["first_useful_entry"]["seq"] == 1


def test_al_f02_nested_fallback_when_row_omits_log(tmp_path):
    """AL-F02: when the top-level row carries first_useful_action but no
    action_log entries, extract falls back to the nested result object's log."""
    now = time.time()
    fu = {"kind": "edit", "observed": True, "timestamp_epoch": now,
          "timestamp_mono": now, "elapsed_s": 0.2, "epoch_lower": now,
          "epoch_upper": now, "precision": "exact", "action_seq": 2,
          "missing_flags": []}
    nested = SimpleNamespace(
        first_useful_action=fu,
        action_log_meta={"schema_version": "pedacito.actions.v1",
                         "truncated": False, "dropped": 0, "complete": True},
        timestamps={}, changed=["calc.py"],
        action_log=[{"seq": 1, "action": "read", "phase": "lookup",
                     "ok": True, "useful_kind": "lookup", "duration_s": 0.1},
                    {"seq": 2, "action": "edit", "phase": "edit", "ok": True,
                     "useful_kind": "edit", "duration_s": 0.2}])
    # row WITHOUT a top-level action_log (only summary fields + nested result)
    row = {"passed": True, "first_useful_action": fu, "result": nested}
    tel = runner.extract_product_telemetry(row)
    assert tel is not None and tel["entries"] == 2
    assert tel["first_useful_entry"]["useful_kind"] == "edit"
    assert tel["first_useful_entry"]["seq"] == 2


def test_al_f02_build_end_to_end_entries_preserved(monkeypatch, tmp_path):
    """AL-F02 end-to-end: a real BenchmarkResult with a non-empty action_log
    through execute_cell/run_single_attempt (real run_build_task) keeps
    entries>0 and the matching useful_kind on the receipt."""
    from pedacito import benchmarks
    now = time.time()
    fu = {"kind": "lookup", "observed": True, "timestamp_epoch": now,
          "timestamp_mono": now, "elapsed_s": 0.1, "epoch_lower": now,
          "epoch_upper": now, "precision": "exact", "action_seq": 1,
          "missing_flags": []}
    ok = benchmarks.SuiteResult(kind="model_tests", ok=True, passed=1,
                                total=1, returncode=0)
    result_obj = benchmarks.BenchmarkResult(
        benchmark_id="rpn_expression_calc", title="t", category="c",
        profile="p", model="m", project_dir=tmp_path, base_dir=tmp_path,
        started_at="2026-01-01", duration=1.0, generation_rc=0,
        generation_error="", stats={}, repair_rounds=0,
        requirement_ledger=[], model_tests=ok, rubric=ok,
        first_useful_action=fu,
        action_log_meta={"schema_version": "pedacito.actions.v1",
                         "truncated": False, "dropped": 0, "complete": True},
        timestamps={"task_started_epoch": now - 5.0}, changed=["calc.py"],
        action_log=[{"seq": 1, "action": "read", "phase": "lookup",
                     "ok": True, "useful_kind": "lookup", "duration_s": 0.1},
                    {"seq": 2, "action": "edit", "phase": "edit", "ok": True,
                     "useful_kind": "edit", "duration_s": 0.2}])
    monkeypatch.setattr(benchmarks, "run_benchmark", lambda **kw: result_obj)
    manifest, schedule, _ = _synthetic_manifest()
    cell = _dev_cell(schedule, "benchmark_build:")
    out = tmp_path / "out"
    log = runner.AttemptLog(out / "attempts.jsonl")
    deps = runner.ExecuteDeps(
        server=FakeServer(),
        make_client=lambda model_id, context: ScriptedClient(),
        make_cfg=lambda model_id, context: SimpleNamespace(),
        run_build_task=runner.run_build_task,  # REAL build path
        clock=FakeClock(), sampler=None)
    runner.execute_cell(cell, manifest=manifest, deps=deps, log=log, events=[],
                        lh7_corpus={"tasks": []}, config={},
                        instance=tmp_path / "inst", bwrap_enabled=False,
                        deadline=1e9)
    receipts, _ = runner.read_jsonl(out / "attempts.jsonl")
    rec = receipts[0]
    summary = rec["action_log_summary"]
    assert summary["present"] is True
    assert summary["entries"] == 2
    assert summary["first_useful_entry"]["useful_kind"] == "lookup"
    assert summary["first_useful_entry"]["seq"] == 1
    # the product claim is consumed (exact, within the attempt window)
    assert rec["first_useful_action"]["source"] == "product-action-log"
    assert rec["first_useful_action"]["precision"] == "exact"


def test_al_f04_missing_flags_non_iterable_no_crash():
    """AL-F04: a non-iterable missing_flags (int) never raises and a string is
    never split into characters — both are ignored (no product flags kept)."""
    now = time.time()
    base = {"kind": "edit", "observed": True, "timestamp_epoch": now,
            "timestamp_mono": now, "elapsed_s": 0.1, "epoch_lower": now,
            "epoch_upper": now, "precision": "exact", "action_seq": 1}
    # int missing_flags: no crash, ignored
    fu_int = dict(base, missing_flags=5)
    validated, flags = runner.validate_product_first_useful(fu_int)
    assert validated is not None and flags == []
    assert validated["missing_flags"] == []
    # string missing_flags: NOT split into characters
    fu_str = dict(base, missing_flags="abc")
    validated_s, flags_s = runner.validate_product_first_useful(fu_str)
    assert validated_s is not None and flags_s == []
    assert validated_s["missing_flags"] == []
    # unobserved + int/string missing_flags: no crash, flags preserved list
    fu_u = dict(base, observed=False, missing_flags=7)
    validated_u, flags_u = runner.validate_product_first_useful(fu_u)
    assert validated_u is None
    assert flags_u == ["product-first-useful-unobserved"]
    fu_us = dict(base, observed=False, missing_flags="xy")
    _, flags_us = runner.validate_product_first_useful(fu_us)
    assert flags_us == ["product-first-useful-unobserved"]
    # None missing_flags treated as empty
    fu_none = dict(base, missing_flags=None)
    validated_n, flags_n = runner.validate_product_first_useful(fu_none)
    assert validated_n is not None and validated_n["missing_flags"] == []


def test_al_f04_epoch_bounds_window_and_positive_checked():
    """AL-F04: epoch_lower/epoch_upper get positive + attempt-window sanity."""
    now = time.time()
    base = {"kind": "edit", "observed": True, "timestamp_epoch": now,
            "timestamp_mono": now, "elapsed_s": 0.1, "precision": "bounded",
            "action_seq": 1}
    # valid bounds inside the window -> no flags
    ok = dict(base, epoch_lower=now - 0.5, epoch_upper=now + 0.25)
    validated, flags = runner.validate_product_first_useful(
        ok, start_epoch=now - 1.0, finish_epoch=now + 1.0)
    assert validated is not None and flags == []
    # lower before the window
    low_bad = dict(base, epoch_lower=now - 100.0, epoch_upper=now + 0.25)
    _, flags_low = runner.validate_product_first_useful(
        low_bad, start_epoch=now - 1.0, finish_epoch=now + 1.0)
    assert "product-telemetry-epoch_lower-before-attempt" in flags_low
    # upper after the window
    up_bad = dict(base, epoch_lower=now - 0.5, epoch_upper=now + 100.0)
    _, flags_up = runner.validate_product_first_useful(
        up_bad, start_epoch=now - 1.0, finish_epoch=now + 1.0)
    assert "product-telemetry-epoch_upper-after-attempt" in flags_up
    # non-positive bounds
    neg = dict(base, epoch_lower=-1.0, epoch_upper=now + 0.25)
    _, flags_neg = runner.validate_product_first_useful(neg)
    assert "product-telemetry-invalid-epoch_lower" in flags_neg
    zero = dict(base, epoch_lower=now - 0.5, epoch_upper=0)
    _, flags_zero = runner.validate_product_first_useful(zero)
    assert "product-telemetry-invalid-epoch_upper" in flags_zero


def test_al_f05_summary_strings_bounded():
    """AL-F05: useful_kind and schema_version strings are bounded in the
    normalized telemetry / action summary."""
    now = time.time()
    fu = {"kind": "edit", "observed": True, "timestamp_epoch": now,
          "timestamp_mono": now, "elapsed_s": 0.1, "epoch_lower": now,
          "epoch_upper": now, "precision": "exact", "action_seq": 1,
          "missing_flags": []}
    row = {"first_useful_action": fu,
           "action_log_meta": {"schema_version": "S" * 200,
                               "truncated": False, "dropped": 0,
                               "complete": True},
           "timestamps": {}, "changed": [],
           "action_log": [{"seq": 1, "action": "a" * 200, "phase": "p" * 200,
                           "ok": True, "useful_kind": "k" * 200,
                           "duration_s": 0.1}]}
    tel = runner.extract_product_telemetry(row)
    assert tel is not None
    assert len(tel["schema_version"]) <= 64
    assert len(tel["first_useful_entry"]["useful_kind"]) <= 40
    assert len(tel["first_useful_entry"]["action"]) <= 64
    assert len(tel["first_useful_entry"]["phase"]) <= 48


def test_al_f05_scorecard_exact_requires_product_source():
    """AL-F05: build_scorecard only trusts precision='exact' from
    source='product-action-log'; a non-product 'exact' claim falls back to the
    upper bound and counts as approximate."""
    manifest, schedule, dev_cells = _scorecard_inputs()
    cell_a = dev_cells[0]
    rec = _final_receipt(cell_a, manifest, passed=True, start=100.0,
                         finish=105.0)
    rec["first_useful_action"] = {
        "kind": "edit", "observed": True, "source": "runner-tracker",
        "precision": "exact",  # NOT product-sourced: must be distrusted
        "timestamp_epoch": 999.0, "epoch_lower": 100.5, "epoch_upper": 105.0,
        "missing_flags": []}
    card = runner.build_scorecard([rec], schedule, manifest)
    cell = next(c for c in card["cells"] if c["corpus"] == "development"
                and c["tier"] == "4B" and c["context"] == 8192
                and c["repetition"] == 0)
    # a non-product 'exact' counts as approximate, not exact
    assert cell["first_useful_precision_counts"]["exact"] == 0
    assert cell["first_useful_precision_counts"]["approximate"] == 1
    # the timestamp used is the upper bound (105-100=5.0), NOT 999-100
    assert cell["p50_first_useful_seconds"] == 5.0
    assert cell["first_useful_seconds"] == [5.0]
