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
import time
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
        "harness": "pedacito",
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
    arms = runner.resolve_arms(ready, {"opencode": "/venvs/opencode"})
    assert "opencode" in arms["lh7"]
    # READY without compatibility never schedules
    arms = runner.resolve_arms({"opencode": {"status": "READY",
                                             "compatible": False}},
                               {"opencode": "/venvs/opencode"})
    assert "opencode" not in arms["lh7"]
    # optional published v0.9.5 arm only when its env is configured
    arms = runner.resolve_arms({}, {"baseline_v095": "/venvs/v095"})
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