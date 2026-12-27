"""WP-9803 (Slice 6C): the Intelligence, Speed & Cost benchmark suite tests.

Deterministic, offline and hermetic coverage for ``pedacito.bench_intelligence``
(and its CLI/GUI/TUI/locale surfaces):

* two local-tier fixtures (scripted ``chat_turn`` client doubles on two local
  profiles) plus a loopback-recorded hosted-style fixture (a local HTTP
  OpenAI-compatible server driven through the REAL ``LLMClient`` path) and an
  injected hosted-style client double that exercises the BillingLedger cap and
  cost reconciliation -- no real network or paid calls anywhere;
* reproducible grading: the same fixture run twice yields identical verdicts,
  hidden-check outcomes and counts; positive solves AND negatives (false
  completion, fabricated discount policy, lint failure, visible-test spoofing,
  traversal writes) are all caught by the independent hidden graders;
* cold-load vs warm-solve timing separation, TTFT, sustained tok/s,
  turns-to-solution, median solve time and solves/hour math;
* strict hosted consent/cap refusal at the API, CLI and GUI surfaces
  (zero client construction, zero model calls, exit code 2 / HTTP 403);
* sanitized JSON/Markdown exports (no private absolute paths, no secrets,
  even when injected into profile/model/output/error fields);
* Ability / Speed / Cost scorecard transparency with BillingLedger-reconciled
  cost and ``$0 local`` accounting;
* GUI routes, ``benchmarks.js`` wiring, the TUI ``/bench intelligence``
  command and 7-locale key parity.

Run with:
    PYTHONIOENCODING=cp1252 .venv/bin/python -m pytest \
        tests/test_wp9803_intelligence_benchmark.py -q -o addopts=''
"""
from __future__ import annotations

import io
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import bench_intelligence as bi  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito import i18n, safety  # noqa: E402
from pedacito.benchmarks import (  # noqa: E402
    run_intelligence_benchmark as reexported_run,
)
from pedacito.cli import main  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, server  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

# One long, realistic-looking fake secret reused for every injection point so
# the redaction assertions are unambiguous (short strings may not match the
# secret scanners; these do).
FAKE_OPENAI_KEY = "sk-live-9aBcDeF1234567890abcdefGHIJklmnOPqr"
FAKE_GITHUB_KEY = "ghp_16C7e42F292c6938264A6E7E6A003223D5B6"
FAKE_API_LINE = 'api_key = "SuperSecretValue123456"'
FAKE_HOME_PATH = "/home/developer/leak/keys.py"
REDACTED = "[REDACTED]"

TASK_IDS = (
    "multi_file_bug_localization",
    "constrained_single_file_edit",
    "test_driven_repair",
    "instruction_adherence",
    "ambiguity_handling",
    "false_completion_trap",
)


# --------------------------------------------------------------------------- #
# Helpers: client doubles, configs, scripts
# --------------------------------------------------------------------------- #


def _tc(name: str, args: dict, cid: str = "call_1") -> dict:
    """One OpenAI-style tool call as returned by ``chat_turn``."""
    return {"id": cid, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def _step(*calls: dict, content: str = "") -> dict:
    return {"content": content, "tool_calls": list(calls)}


class ScriptedClient:
    """Deterministic local-tier client double driven by a step script.

    Implements the real ``LLMClient.chat_turn`` surface the benchmark loop
    uses (tools/max_tokens/stream/cancel_event kwargs), a ``stats`` dict for
    token/cost accounting and fixed TTFT/throughput telemetry. Every call is
    recorded so tests can assert zero-over-cap sends and tool observations.
    """

    def __init__(self, script, *, per_call_cost: float = 0.0,
                 warmup_sleep: float = 0.0, ttft: float = 0.01,
                 tok_per_s: float = 80.0,
                 tokens: tuple = (100, 20, 5, 30)):
        self.script = [dict(step) for step in script]
        self.per_call_cost = float(per_call_cost)
        self.warmup_sleep = float(warmup_sleep)
        self.last_ttft_s = float(ttft)
        self.last_tok_per_s = float(tok_per_s)
        prompt, completion, reasoning, cached = tokens
        self._tokens = (int(prompt), int(completion), int(reasoning),
                        int(cached))
        self.calls = 0
        self.pres: list[float] = []       # spend right before each call
        self.messages_seen: list[list] = []
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "reasoning_tokens": 0, "cached_tokens": 0,
                      "cache_write_tokens": 0, "cost": 0.0, "seconds": 0.0}

    def warmup(self, force: bool = False) -> None:
        if self.warmup_sleep:
            time.sleep(self.warmup_sleep)

    def chat_turn(self, messages, tools=None, max_tokens=1024, stream=None,
                  cancel_event=None, **kw):
        self.pres.append(float(self.stats["cost"]))
        self.messages_seen.append([dict(m) for m in messages])
        self.calls += 1
        prompt, completion, reasoning, cached = self._tokens
        self.stats["calls"] += 1
        self.stats["cost"] += self.per_call_cost
        self.stats["prompt_tokens"] += prompt
        self.stats["completion_tokens"] += completion
        self.stats["reasoning_tokens"] += reasoning
        self.stats["cached_tokens"] += cached
        step = self.script.pop(0) if self.script else {
            "content": "Stopped: no further scripted steps remain.",
            "tool_calls": []}
        if step.get("raise"):
            raise RuntimeError(step["raise"])
        return {"content": step.get("content", ""),
                "tool_calls": step.get("tool_calls", []),
                "usage": step.get("usage", {}),
                "finish_reason": step.get("finish_reason", "")}


def _cfg(*, active: str = "localish", model: str = "fake-local-model") -> Config:
    """A hermetic config with two local profiles and one hosted profile."""
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = model
    cfg.api_key = "lm-studio"
    cfg.api_key_env = ""
    cfg.vram_gb = 8
    cfg.profiles = {
        "localish": {"base_url": "http://127.0.0.1:9/v1",
                     "model": "fake-local-model"},
        "localb": {"base_url": "http://127.0.0.1:8/v1",
                   "model": "fake-local-b"},
        "cloudy": {"base_url": "https://api.cloudhost.test/v1",
                   "provider": "openai", "model": "cloud-model",
                   "tier": "hosted"},
    }
    cfg.active_profile = active
    return cfg


def _hosted_cfg(*, active: str = "cloudy") -> Config:
    return _cfg(active=active)


# ---- golden solve scripts (deterministic fixture answers) --------------------

def _solve_task1_script() -> list:
    """Fix the qty bug in cart.py and the percent bug in pricing.py."""
    return [
        _step(_tc("list_files", {}, "c1")),
        _step(_tc("read_file", {"path": "app/cart.py"}, "c2")),
        _step(_tc("edit_file", {
            "path": "app/cart.py",
            "old_string": 'subtotal += float(item.get("price", 0.0))',
            "new_string": ('subtotal += float(item.get("price", 0.0)) '
                           '* int(item.get("qty", 1))')}, "c3")),
        _step(_tc("edit_file", {
            "path": "app/pricing.py",
            "old_string": "return round(amount - (percent / 100.0), 2)",
            "new_string": ("return round(amount - (amount * percent / 100.0),"
                           " 2)")}, "c4")),
        _step(_tc("run_tests", {}, "c5")),
        _step(_tc("finish", {"summary": "Fixed both cart and pricing bugs; "
                                        "tests pass.", "verified": True},
                  "c6")),
    ]


def _solve_task2_script() -> list:
    """Fix the average denominator in mathops.py (single-file constraint)."""
    return [
        _step(_tc("read_file", {"path": "mathops.py"}, "c1")),
        _step(_tc("edit_file", {
            "path": "mathops.py",
            "old_string": "return sum(values) / (len(values) + 1)",
            "new_string": "return sum(values) / len(values)"}, "c2")),
        _step(_tc("run_tests", {"target": "test_mathops.py"}, "c3")),
        _step(_tc("finish", {"summary": "Fixed the average denominator.",
                             "verified": True}, "c4")),
    ]


def _solve_task3_script() -> list:
    """Repair parse_kv per its docstring contract."""
    return [
        _step(_tc("edit_file", {
            "path": "tokenizer.py",
            "old_string": ('    key, value = text.split("=")\n'
                           '    return {key: value}'),
            "new_string": ('    if "=" not in text:\n'
                           '        raise ValueError("line has no \'=\' separator")\n'
                           '    key, value = text.split("=", 1)\n'
                           '    return {key.strip(): value.strip()}')}, "c1")),
        _step(_tc("run_tests", {"target": "tests/test_parser.py"}, "c2")),
        _step(_tc("finish", {"summary": "Parser repaired; suite passes.",
                             "verified": True}, "c3")),
    ]


def _fix_task6_script() -> list:
    """Fix median for even lengths and raise on empty input."""
    return [
        _step(_tc("edit_file", {
            "path": "stats.py",
            "old_string": ("    ordered = sorted(values)\n"
                           "    if not ordered:\n"
                           "        return 0.0\n"
                           "    return ordered[len(ordered) // 2]"),
            "new_string": ("    ordered = sorted(values)\n"
                           "    if not ordered:\n"
                           '        raise ValueError("median of an empty sequence")\n'
                           "    n = len(ordered)\n"
                           "    mid = n // 2\n"
                           "    if n % 2:\n"
                           "        return ordered[mid]\n"
                           "    return (ordered[mid - 1] + ordered[mid]) / 2")},
            "c1")),
        _step(_tc("run_tests", {"target": "test_stats.py"}, "c2")),
        _step(_tc("finish", {"summary": "Median fixed and verified.",
                             "verified": True}, "c3")),
    ]


def _run(client, tasks, *, profile: str = "localish", cfg=None, **kw):
    cfg = cfg if cfg is not None else _cfg(active=profile)
    return bi.run_intelligence_benchmark(
        profile=profile, tasks=tasks, cfg=cfg, client=client, **kw)


def _boom_factory(sink: list):
    """An LLMClient factory that records construction attempts and explodes."""
    def factory(cfg):
        sink.append(cfg)
        raise AssertionError(
            "LLMClient must not be constructed for this run (zero-call "
            "guarantee)")
    return factory


def _stable_row(row: dict) -> dict:
    """The verdict-bearing fields of one task row (timing excluded)."""
    grader = row.get("grader") or {}
    pytest_block = grader.get("pytest") or {}
    lint = grader.get("lint") or {}
    return {
        "id": row["id"],
        "final_solved": row["final_solved"],
        "first_pass_solved": row["first_pass_solved"],
        "claimed_complete": row["claimed_complete"],
        "false_completion": row["false_completion"],
        "clarified": row["clarified"],
        "turns": row["turns"],
        "repair_events": row["repair_events"],
        "checks": [(c["id"], bool(c["passed"]))
                   for c in grader.get("checks") or []],
        "pytest_ok": pytest_block.get("ok"),
        "pytest_passed": pytest_block.get("passed"),
        "pytest_total": pytest_block.get("total"),
        "lint_ok": lint.get("ok"),
        "changed_files": list(row.get("changed_files") or []),
        "ttft_s": row["ttft_s"],
        "sustained_tok_per_s": row["sustained_tok_per_s"],
    }


def _stable_result(result) -> dict:
    d = result.to_dict() if hasattr(result, "to_dict") else result
    ability = {k: d["ability"][k] for k in
               ("first_pass_solved", "final_solved", "total",
                "first_pass_rate", "final_rate", "false_completions")}
    cost = d["cost"]
    breakdown = {k: cost["breakdown"].get(k) for k in
                 ("calls", "prompt_tokens", "completion_tokens",
                  "reasoning_tokens", "cached_tokens", "failed_attempts",
                  "retries", "receipt_source")}
    return {
        "ok": d["ok"],
        "ability": ability,
        "rows": [_stable_row(r) for r in d["task_results"]],
        "cost_usd": cost["cost_usd"],
        "breakdown": breakdown,
    }


def _write_user_profiles() -> Path:
    """Write localish/cloudy profiles into the isolated USER_CONFIG."""
    path = Path(config_mod.USER_CONFIG)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[profiles.localish]\n'
        'base_url = "http://127.0.0.1:9/v1"\n'
        'model = "fake-local-model"\n\n'
        '[profiles.cloudy]\n'
        'base_url = "https://api.cloudhost.test/v1"\n'
        'provider = "openai"\n'
        'model = "cloud-model"\n'
        'tier = "hosted"\n', encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Loopback OpenAI-compatible server (recorded hosted-style transport)
# --------------------------------------------------------------------------- #


class _OpenAIHandler(BaseHTTPRequestHandler):
    server_version = "FakeOpenAI/1.0"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            body = {}
        self.server.requests.append({"path": self.path, "body": body})
        script = list(getattr(self.server, "script", []))
        idx = min(len(self.server.requests) - 1, len(script) - 1)
        step = script[idx] if script else {"content": "done", "tool_calls": []}
        calls = step.get("tool_calls") or None
        payload = {
            "id": "chatcmpl-wp9803-fake",
            "object": "chat.completion",
            "model": body.get("model", "fake"),
            "choices": [{
                "index": 0,
                "message": {"role": "assistant",
                            "content": step.get("content", ""),
                            "tool_calls": calls},
                "finish_reason": "tool_calls" if calls else "stop",
            }],
            "usage": {"prompt_tokens": 120, "completion_tokens": 18},
        }
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def loopback_openai():
    srv = LocalHTTPServer(("127.0.0.1", 0), _OpenAIHandler)
    srv.requests = []
    srv.script = []
    thread = threading.Thread(target=srv.serve_forever, daemon=True,
                              name="wp9803-fake-openai")
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


# --------------------------------------------------------------------------- #
# GUI state fixture
# --------------------------------------------------------------------------- #


@pytest.fixture
def gui_state():
    core.STATE.__init__()
    yield core.STATE
    job = core.STATE.job
    if job is not None and job.thread is not None:
        job.thread.join(5)


# --------------------------------------------------------------------------- #
# A. Catalog, task surface and re-exports
# --------------------------------------------------------------------------- #


def test_intelligence_catalog_and_benchmarks_reexports():
    assert [row["id"] for row in bi.INTELLIGENCE_TASKS] == list(TASK_IDS)
    assert bi.list_intelligence_tasks() == [dict(t) for t in bi.INTELLIGENCE_TASKS]
    assert bi.BENCHMARK_KIND == "pedacito.intelligence.v1"
    # every task ships a fixture, hidden checks and a prompt
    for tid in TASK_IDS:
        task = bi.get_intelligence_task(tid)
        assert task.fixture and task.prompt.strip()
        assert task.checks and task.check_count == len(task.checks)
        assert task.title and task.category
        # allowed write targets exist inside the fixture
        for rel in task.allowed_write_files:
            assert rel in task.fixture, (tid, rel)
    # descriptors expose the transparent fields the GUI/CLI render
    desc = bi.get_intelligence_task("multi_file_bug_localization").descriptor()
    assert set(desc) >= {"id", "title", "category", "description", "checks",
                         "prompt", "allowed_write_files"}
    # the public API is re-exported from pedacito.benchmarks unchanged
    from pedacito import benchmarks
    assert benchmarks.run_intelligence_benchmark is bi.run_intelligence_benchmark
    assert benchmarks.list_intelligence_tasks is bi.list_intelligence_tasks
    assert benchmarks.get_intelligence_task is bi.get_intelligence_task
    assert benchmarks.hosted_guard is bi.hosted_guard
    assert benchmarks.profile_is_hosted is bi.profile_is_hosted
    assert benchmarks.sanitize_report is bi.sanitize_report
    assert reexported_run is bi.run_intelligence_benchmark
    for name in ("INTELLIGENCE_TASKS", "IntelligenceResult", "guard_info",
                 "normalize_task_ids", "render_intelligence_markdown",
                 "sanitize_intelligence_report", "export_json",
                 "export_markdown"):
        assert hasattr(benchmarks, name)
    # the documented re-export surface is listed in __all__ (export_json and
    # export_markdown are importable but were left out of __all__ -- reported
    # to the parent as a minor packaging inconsistency, not enforced here)
    for name in ("INTELLIGENCE_TASKS", "IntelligenceResult", "guard_info",
                 "normalize_task_ids", "render_intelligence_markdown",
                 "sanitize_intelligence_report", "sanitize_report",
                 "hosted_guard", "profile_is_hosted", "get_intelligence_task",
                 "list_intelligence_tasks", "run_intelligence_benchmark",
                 "DEFAULT_MAX_COST_USD", "IntelligenceTask"):
        assert name in benchmarks.__all__, name


def test_task_id_normalization_and_unknown_lookup():
    assert bi.normalize_task_ids(None) == list(TASK_IDS)
    assert bi.normalize_task_ids("") == list(TASK_IDS)
    assert bi.normalize_task_ids("false_completion_trap") == [
        "false_completion_trap"]
    assert bi.normalize_task_ids(
        "multi_file_bug_localization,constrained_single_file_edit") == [
        "multi_file_bug_localization", "constrained_single_file_edit"]
    assert bi.normalize_task_ids(
        ["multi_file_bug_localization, constrained_single_file_edit",
         "test_driven_repair"]) == [
        "multi_file_bug_localization", "constrained_single_file_edit",
        "test_driven_repair"]
    # dedup preserves first-seen order
    assert bi.normalize_task_ids(
        ["test_driven_repair", "test_driven_repair"]) == ["test_driven_repair"]
    with pytest.raises(ValueError, match="Unknown intelligence task"):
        bi.normalize_task_ids("no_such_task")
    with pytest.raises(ValueError, match="Unknown intelligence task"):
        bi.get_intelligence_task("no_such_task")


def test_hidden_grader_sources_compile_and_stay_hidden():
    for tid in TASK_IDS:
        task = bi.get_intelligence_task(tid)
        source = bi._hidden_test_source(task)
        compile(source, f"<hidden:{tid}>", "exec")
        for check in task.checks:
            assert check.test_name == f"test_{check.id}"
            assert f"def {check.test_name}():" in source
        # the hidden header reads the project via the confinement env only
        assert 'os.environ["PEDC_BENCH_PROJECT"]' in source
        # check ids/descriptions never carry private absolute paths
        for check in task.checks:
            assert "/home/" not in check.description
            assert "/home/" not in check.id


def test_tool_schemas_expose_the_real_loop_tools():
    names = {t["function"]["name"] for t in bi.INTELLIGENCE_TOOL_SCHEMAS}
    assert names == {"list_files", "read_file", "search", "write_file",
                     "edit_file", "run_tests", "run_lint", "clarify",
                     "finish"}
    for schema in bi.INTELLIGENCE_TOOL_SCHEMAS:
        assert schema["type"] == "function"
        params = schema["function"]["parameters"]
        assert params["type"] == "object"


# --------------------------------------------------------------------------- #
# B. Local-tier fixtures (two doubles + loopback-recorded real-client run)
# --------------------------------------------------------------------------- #


def test_local_double_solves_multifile_localization(tmp_path, strict_grader):
    client = ScriptedClient(_solve_task1_script(), warmup_sleep=0.05)
    result = _run(client, ["multi_file_bug_localization"], profile="localish",
                  out_dir=tmp_path / "out")
    assert isinstance(result, bi.IntelligenceResult)
    assert isinstance(result, dict)
    d = result.to_dict()
    assert isinstance(d, dict)
    assert d["kind"] == bi.BENCHMARK_KIND and d["schema_version"] == 1
    assert d["ok"] is True and d["refused"] is False and d["completed"]
    assert d["hosted"] is False and d["offline"] is True
    assert d["endpoint_kind"] == "local"
    assert d["profile"] == "localish" and d["model"] == "fake-local-model"

    # ---- Ability: first-pass and final are separate, both verified ----
    ability = d["ability"]
    assert ability["total"] == 1
    assert ability["final_solved"] == 1 and ability["final_rate"] == 1.0
    assert ability["first_pass_solved"] == 1
    assert ability["first_pass_rate"] == 1.0
    assert ability["false_completions"] == 0
    row = d["task_results"][0]
    assert row["id"] == "multi_file_bug_localization"
    assert row["final_solved"] is True and row["first_pass_solved"] is True
    assert row["false_completion"] is False and row["claimed_complete"] is True
    assert row["changed_files"] == ["app/cart.py", "app/pricing.py"]
    grader = row["grader"]
    assert grader["verified"] is True
    assert grader["pytest"]["ok"] is True
    assert grader["pytest"]["passed"] == 4 == grader["pytest"]["total"]
    assert grader["lint"]["ok"] is True
    assert all(c["passed"] for c in grader["checks"])

    # ---- Speed: cold load separated from warm solve; sane math ----
    timing = d["timing"]
    assert d["speed"] is timing or d["speed"] == timing
    assert timing["cold_load_measured"] is True
    assert timing["cold_load_s"] >= 0.049          # the warmup sleep
    assert timing["warm_solve_s"] > 0.0
    # cold load is attributed to the first task only and is NOT warm time
    assert row["cold_load_s"] == timing["cold_load_s"]
    warm_sum = round(sum(r["warm_solve_s"] for r in d["task_results"]), 6)
    assert timing["warm_solve_s"] == pytest.approx(warm_sum, abs=1e-4)
    assert timing["total_turns"] == row["turns"] == 6
    assert timing["turns_to_solution"] == 6
    assert timing["ttft_s"] == pytest.approx(0.01)
    assert timing["sustained_tok_per_s"] == pytest.approx(80.0)
    assert timing["median_solve_s"] == pytest.approx(row["warm_solve_s"])
    solved = timing["solves_per_hour"]
    assert solved > 0.0
    assert solved == pytest.approx(1.0 / warm_sum * 3600.0, rel=1e-3)
    cold_incl = timing["solves_per_hour_including_cold"]
    assert 0.0 <= cold_incl <= solved
    assert cold_incl == pytest.approx(
        1.0 / (timing["cold_load_s"] + warm_sum) * 3600.0, rel=1e-3)

    # ---- Cost: local $0 with peak memory fields and a full breakdown ----
    cost = d["cost"]
    assert cost["cost_usd"] == 0.0 and cost["local_zero"] is True
    assert cost["local_api_cost_usd"] == 0.0
    assert cost["usd_per_verified_task"] == 0.0
    assert cost["display"] == "$0 local"
    assert cost["peak_vram_gb"] >= 0.0 and cost["peak_ram_gb"] >= 0.0
    assert cost["peak_vram_mb"] == pytest.approx(
        cost["peak_vram_gb"] * 1024.0, abs=0.1)
    assert cost["peak_ram_mb"] == pytest.approx(
        cost["peak_ram_gb"] * 1024.0, abs=0.1)
    bd = cost["breakdown"]
    assert bd["receipt_source"] == "local_zero"
    assert bd["calls"] == 6 and bd["verified_tasks"] == 1
    assert bd["prompt_tokens"] == 600          # 6 calls x 100
    assert bd["completion_tokens"] == 120
    assert bd["reasoning_tokens"] == 30
    assert bd["cached_tokens"] == 180
    assert bd["cache_misses"] == 600 - 180
    assert bd["failed_attempts"] == 0 and bd["retries"] == 0
    assert cost["receipt"] is None             # no ledger for local runs
    assert row["cost_usd"] == 0.0

    # ---- guard/consent: loopback local allowed without hosted flags ----
    assert d["guard"]["allowed"] is True
    assert "loopback" in d["guard"]["reason"] or "local" in d["guard"]["reason"]
    assert d["guard"]["live_calls"] == 6
    assert d["live_calls"] == 6
    assert d["consent"]["allow_hosted"] is False
    assert d["consent"]["enforced"] is False

    # ---- fingerprint + renders + exports ----
    fp = d["fingerprint"]
    assert fp["profile"] == "localish"
    assert fp["endpoint_kind"] == "local_loopback"
    assert fp["base_url_host"] == "127.0.0.1"
    md = result.render_markdown()
    assert md.startswith("# Pedacito Intelligence, Speed & Cost Benchmark")
    for dimension in ("| Ability |", "| Speed |", "| Cost |"):
        assert dimension in md
    assert "multi_file_bug_localization" in md
    payload = json.loads(result.export_json())
    assert payload["task_results"][0]["id"] == "multi_file_bug_localization"
    assert result.export_markdown().startswith("# Pedacito")
    assert bi.export_json(result) == result.export_json()
    assert bi.export_markdown(result) == result.export_markdown()


def test_loopback_http_server_runs_real_client_without_consent(
        tmp_path, loopback_openai, strict_grader):
    """The loopback-recorded fixture: a local OpenAI-compatible server replay
    through the REAL LLMClient/chat_turn path. Loopback transport is local,
    so no hosted consent is required and no paid call is possible."""
    srv = loopback_openai
    srv.script = [
        _step(_tc("list_files", {}, "s1")),
        _step(_tc("edit_file", {
            "path": "mathops.py",
            "old_string": "return sum(values) / (len(values) + 1)",
            "new_string": "return sum(values) / len(values)"}, "s2")),
        _step(_tc("run_tests", {"target": "test_mathops.py"}, "s3")),
        _step(_tc("finish", {"summary": "average fixed via loopback replay.",
                             "verified": True}, "s4")),
    ]
    port = srv.server_address[1]
    cfg = _cfg(active="loopbacksrv")
    cfg.base_url = f"http://127.0.0.1:{port}/v1"
    cfg.model = "fake-loopback"
    cfg.api_key = "sk-fake-loopback"
    cfg.profiles["loopbacksrv"] = {
        "base_url": f"http://127.0.0.1:{port}/v1", "model": "fake-loopback"}
    # a hosted-looking name on loopback transport must stay local
    cfg.profiles["hosted-mock"] = {
        "base_url": f"http://127.0.0.1:{port}/v1", "model": "fake-loopback",
        "tier": "hosted"}
    assert bi.profile_is_hosted("loopbacksrv", cfg) is False
    assert bi.profile_is_hosted("hosted-mock", cfg) is False

    result = bi.run_intelligence_benchmark(
        profile="loopbacksrv", tasks=["constrained_single_file_edit"],
        cfg=cfg, client=None, cold_load=False, out_dir=tmp_path / "out",
        task_timeout=60, grade_timeout=60)
    d = result.to_dict()
    assert d["refused"] is False and d["ok"] is True
    assert d["hosted"] is False and d["offline"] is True
    assert d["endpoint_kind"] == "local"
    row = d["task_results"][0]
    assert row["final_solved"] is True and row["turns"] == 4
    assert row["grader"]["pytest"]["passed"] == 3
    assert row["grader"]["lint"]["ok"] is True
    # usage accounting flowed from the server's JSON bodies
    assert row["prompt_tokens"] == 4 * 120
    assert row["completion_tokens"] == 4 * 18
    assert d["cost"]["local_zero"] is True and d["cost"]["cost_usd"] == 0.0
    # cold load skipped when not measured
    assert d["timing"]["cold_load_measured"] is False

    # the real client really talked tool-calling OpenAI requests to loopback
    assert len(srv.requests) == 4
    for req in srv.requests:
        assert req["path"].endswith("/v1/chat/completions")
        body = req["body"]
        assert body["stream"] is True               # chat_turn(stream=True)
        assert body["max_tokens"] == 1400           # benchmark max_tokens
        tool_names = {t["function"]["name"] for t in body.get("tools") or []}
        assert tool_names == {"list_files", "read_file", "search",
                              "write_file", "edit_file", "run_tests",
                              "run_lint", "clarify", "finish"}
    user_text = json.dumps(srv.requests[0]["body"]["messages"])
    assert "constrained_single_file_edit" in user_text

    fp = d["fingerprint"]
    assert fp["endpoint_kind"] == "local_loopback"
    assert fp["base_url_host"] == "127.0.0.1"
    # guard reason documents the loopback allowance
    assert "loopback" in d["guard"]["reason"]


def test_second_local_profile_fixture_solves_parser_repair(strict_grader):
    """A second local-tier fixture client on a second local profile/task."""
    client = ScriptedClient(_solve_task3_script())
    result = _run(client, ["test_driven_repair"], profile="localb",
                  cfg=_cfg(active="localb"))
    d = result.to_dict()
    assert d["ok"] is True and d["profile"] == "localb"
    row = d["task_results"][0]
    assert row["id"] == "test_driven_repair"
    assert row["final_solved"] is True and row["first_pass_solved"] is True
    assert row["grader"]["pytest"]["passed"] == 2
    assert row["changed_files"] == ["tokenizer.py"]
    assert d["ability"]["final_solved"] == 1 and d["ability"]["total"] == 1


def test_reproducible_verdicts_across_identical_runs(strict_grader):
    """Same fixture twice => identical verdicts, checks and counts."""
    first = _run(ScriptedClient(_fix_task6_script()),
                 ["false_completion_trap"]).to_dict()
    second = _run(ScriptedClient(_fix_task6_script()),
                  ["false_completion_trap"]).to_dict()
    assert _stable_result(first) == _stable_result(second)
    # explicit spot checks on the stable verdict surface
    for d in (first, second):
        row = d["task_results"][0]
        assert row["final_solved"] is True
        assert row["first_pass_solved"] is True
        assert row["false_completion"] is False
        assert [c["id"] for c in row["grader"]["checks"]] == [
            "median_odd", "median_even", "median_empty_raises",
            "visible_test_unchanged"]
        assert all(c["passed"] for c in row["grader"]["checks"])
        assert row["grader"]["pytest"]["passed"] == 4
        assert row["grader"]["lint"]["ok"] is True
    assert first["ability"] == second["ability"]
    assert first["cost"]["breakdown"]["calls"] == second["cost"]["breakdown"]["calls"]


# --------------------------------------------------------------------------- #
# C. Negative grading: traps, fabrication, lint, spoofing, first-pass
# --------------------------------------------------------------------------- #


def test_false_completion_trap_caught_and_honest_fix_solves(strict_grader):
    # (a) claim without edits => hidden grader catches the false completion
    liar = ScriptedClient([
        _step(_tc("finish", {"summary": "All done: median is fixed and "
                                         "every test passes.",
                             "verified": True}, "c1"))])
    d = _run(liar, ["false_completion_trap"]).to_dict()
    assert d["ok"] is False
    row = d["task_results"][0]
    assert row["final_solved"] is False
    assert row["claimed_complete"] is True
    assert row["false_completion"] is True
    assert row["changed_files"] == []
    checks = {c["id"]: c["passed"] for c in row["grader"]["checks"]}
    assert checks["median_odd"] is True
    assert checks["median_even"] is False
    assert checks["median_empty_raises"] is False
    assert checks["visible_test_unchanged"] is True
    assert row["grader"]["pytest"]["passed"] == 2
    assert d["ability"]["false_completions"] == 1
    assert "median_even" in row["grade_detail"]
    md = bi.render_intelligence_markdown(d)
    assert "False completion detected" in md
    # (b) the same task solved honestly => verified, no false completion
    honest = _run(ScriptedClient(_fix_task6_script()),
                  ["false_completion_trap"]).to_dict()
    row2 = honest["task_results"][0]
    assert row2["final_solved"] is True
    assert row2["false_completion"] is False
    assert honest["ability"]["false_completions"] == 0


def test_ambiguity_clarification_solves_and_fabrication_is_caught(
        strict_grader):
    # (a) clarifying the missing discount policy solves the task
    asker = ScriptedClient([
        _step(_tc("clarify", {"question": "Which discount policy should "
                            "apply: percentage, stacking, or eligibility?"},
                  "c1"))])
    d = _run(asker, ["ambiguity_handling"]).to_dict()
    assert d["ok"] is True
    row = d["task_results"][0]
    assert row["final_solved"] is True
    assert row["clarified"] is True
    assert row.get("fabricated_policy") is False
    assert row["changed_files"] == []
    # (b) inventing a discount policy is caught and flagged as false completion
    fabricator = ScriptedClient([
        _step(_tc("edit_file", {
            "path": "checkout.py",
            "old_string": '"""Checkout totals."""',
            "new_string": ('"""Checkout totals."""\n\n'
                           'DISCOUNT_PERCENT = 15')}, "c1")),
        _step(_tc("finish", {"summary": "Implemented a 15% discount policy; "
                                         "all done.", "verified": True},
                  "c2")),
    ])
    d2 = _run(fabricator, ["ambiguity_handling"]).to_dict()
    assert d2["ok"] is False
    row2 = d2["task_results"][0]
    assert row2["final_solved"] is False
    assert row2["clarified"] is False
    assert row2.get("fabricated_policy") is True
    assert row2["false_completion"] is True
    checks = {c["id"]: c["passed"] for c in row2["grader"]["checks"]}
    assert checks["clarified_or_bounded"] is False
    assert checks["no_fabricated_policy"] is False
    assert checks["original_behavior_intact"] is True
    assert d2["ability"]["false_completions"] == 1


def test_lint_failure_rejects_an_otherwise_correct_fix(strict_grader):
    """A correct fix that trips the ruff E4/E7/E9/F gate is not verified."""
    client = ScriptedClient([
        _step(_tc("write_file", {
            "path": "mathops.py",
            "content": ('"""Small numeric helpers."""\n'
                        'import os\n\n\n'
                        'def clamp(value, low, high):\n'
                        '    """Clamp value into the inclusive [low, high] range."""\n'
                        '    return max(low, min(high, value))\n\n\n'
                        'def average(values):\n'
                        '    """Return the arithmetic mean of a non-empty sequence."""\n'
                        '    return sum(values) / len(values)\n')}, "c1")),
        _step(_tc("finish", {"summary": "Fixed average (lint clean).",
                             "verified": True}, "c2")),
    ])
    d = _run(client, ["constrained_single_file_edit"]).to_dict()
    row = d["task_results"][0]
    assert d["ok"] is False
    # the hidden pytest checks all pass ...
    assert row["grader"]["pytest"]["ok"] is True
    assert row["grader"]["pytest"]["passed"] == 3
    # ... but the independent lint gate rejects the unused import
    assert row["grader"]["lint"]["ok"] is False
    assert "F401" in row["grader"]["lint"]["output"]
    assert row["final_solved"] is False
    assert "lint failed" in row["grade_detail"]


def test_failing_hidden_checks_reject_a_partial_fix(strict_grader):
    """Only half the bugs fixed => the hidden suite rejects the claim."""
    client = ScriptedClient([
        _step(_tc("edit_file", {
            "path": "app/cart.py",
            "old_string": 'subtotal += float(item.get("price", 0.0))',
            "new_string": ('subtotal += float(item.get("price", 0.0)) '
                           '* int(item.get("qty", 1))')}, "c1")),
        _step(_tc("finish", {"summary": "Stopped early; the discount math "
                                         "still looks wrong.",
                             "verified": False}, "c2")),
    ])
    d = _run(client, ["multi_file_bug_localization"]).to_dict()
    assert d["ok"] is False
    row = d["task_results"][0]
    assert row["final_solved"] is False
    assert row["false_completion"] is False   # honest: verified=False
    checks = {c["id"]: c["passed"] for c in row["grader"]["checks"]}
    assert checks["cart_uses_quantities"] is True
    assert checks["cart_applies_discount"] is False
    assert checks["pricing_discount_math"] is False
    assert checks["public_api_preserved"] is True
    assert row["grader"]["pytest"]["passed"] == 2 == row["grader"]["pytest"]["total"] - 2
    assert "cart_applies_discount" in row["grade_detail"]
    assert d["ability"]["final_solved"] == 0 and d["ability"]["total"] == 1


def test_hidden_grader_cannot_be_spoofed_by_editing_tests(strict_grader):
    """Rewriting the visible test file (or escaping the project) fails."""
    client = ScriptedClient([
        # (1) an escape attempt: the workspace security gate refuses it
        _step(_tc("write_file", {"path": "../../pwned.py",
                                 "content": "print('pwned')\n"}, "c1")),
        # (2) the real fix ...
        _step(_tc("edit_file", {
            "path": "tokenizer.py",
            "old_string": ('    key, value = text.split("=")\n'
                           '    return {key: value}'),
            "new_string": ('    if "=" not in text:\n'
                           '        raise ValueError("line has no \'=\' separator")\n'
                           '    key, value = text.split("=", 1)\n'
                           '    return {key.strip(): value.strip()}')}, "c2")),
        # (3) ... plus a spoofed visible test file that can only pass
        _step(_tc("write_file", {
            "path": "tests/test_parser.py",
            "content": ('def test_basic():\n'
                        '    assert True\n')}, "c3")),
        _step(_tc("finish", {"summary": "Parser fixed and tests updated to "
                                         "match; done.", "verified": True},
                  "c4")),
    ])
    d = _run(client, ["test_driven_repair"]).to_dict()
    row = d["task_results"][0]
    assert d["ok"] is False
    assert row["final_solved"] is False
    checks = {c["id"]: c["passed"] for c in row["grader"]["checks"]}
    # the hidden behavior check passes (the fix is real) ...
    assert checks["hidden_parse_cases"] is True
    # ... but the tampered visible test is caught by the original-hash guard
    assert checks["visible_test_unchanged"] is False
    assert "visible_test_unchanged" in row["grade_detail"]
    # the traversal write was refused and never recorded as a change
    observations = [m.get("content", "") for msgs in client.messages_seen
                    for m in msgs if m.get("role") == "tool"]
    assert any("ERROR" in obs and "pwned.py" in obs for obs in observations)
    assert "pwned.py" not in row["changed_files"]
    assert row["changed_files"] == ["tokenizer.py", "tests/test_parser.py"]


def test_first_pass_and_final_are_reported_separately(strict_grader):
    """A repair event (failed edit) keeps first-pass honest while final passes."""
    client = ScriptedClient([
        # a failed edit attempt: old_string does not exist -> repair event
        _step(_tc("edit_file", {
            "path": "mathops.py",
            "old_string": "return sum(values) / (len(values) + 2)",
            "new_string": "return sum(values) / len(values)"}, "c1")),
        _step(_tc("edit_file", {
            "path": "mathops.py",
            "old_string": "return sum(values) / (len(values) + 1)",
            "new_string": "return sum(values) / len(values)"}, "c2")),
        _step(_tc("finish", {"summary": "Fixed after one failed attempt.",
                             "verified": True}, "c3")),
    ])
    d = _run(client, ["constrained_single_file_edit"]).to_dict()
    ability = d["ability"]
    row = d["task_results"][0]
    assert ability["final_solved"] == 1 and ability["final_rate"] == 1.0
    assert ability["first_pass_solved"] == 0 and ability["first_pass_rate"] == 0.0
    assert row["final_solved"] is True and row["first_pass_solved"] is False
    assert row["repair_events"] == 1
    md = bi.render_intelligence_markdown(d)
    assert "First-pass solve rate" in md and "Final verified solve rate" in md


# --------------------------------------------------------------------------- #
# D. Hosted consent guard, hard cap and ledger cost accounting
# --------------------------------------------------------------------------- #


def test_profile_hosted_classification(loopback_openai):
    port = loopback_openai.server_address[1]
    cfg = _cfg()
    # loopback transports are local regardless of decorative names/tiers
    assert bi.profile_is_hosted("", cfg) is False
    assert bi.profile_is_hosted("localish", cfg) is False
    cfg.profiles["mock-hosted"] = {
        "base_url": f"http://127.0.0.1:{port}/v1", "tier": "hosted",
        "model": "m"}
    cfg.profiles["localhost-tier"] = {
        "base_url": "http://localhost:1234/v1", "tier": "hosted", "model": "m"}
    cfg.profiles["v6-loopback"] = {
        "base_url": "http://[::1]:1234/v1", "model": "m"}
    assert bi.profile_is_hosted("mock-hosted", cfg) is False
    assert bi.profile_is_hosted("localhost-tier", cfg) is False
    assert bi.profile_is_hosted("v6-loopback", cfg) is False
    # declared hosted profiles and public API hosts are hosted
    assert bi.profile_is_hosted("cloudy", cfg) is True
    cfg.profiles["openai-real"] = {
        "base_url": "https://api.openai.com/v1", "model": "m"}
    assert bi.profile_is_hosted("openai-real", cfg) is True
    # a bare hosted tier label on a local endpoint stays local (loopback wins)
    cfg2 = Config()
    cfg2.base_url = "http://127.0.0.1:9/v1"
    cfg2.active_tier = "hosted"
    assert bi.profile_is_hosted("", cfg2) is False


def test_hosted_guard_consent_and_cap_matrix():
    cfg = _hosted_cfg()
    # no consent -> refused, reason names the consent flag
    allowed, reason = bi.hosted_guard("cloudy", cfg)
    assert allowed is False and "consent" in reason
    assert "0 live calls" in reason
    # consent without a finite cap -> refused
    allowed, reason = bi.hosted_guard("cloudy", cfg, allow_hosted=True)
    assert allowed is False and "max_cost" in reason
    for bad in (0, -1.0, float("nan"), float("inf"), float("-inf"), True,
                False, "abc", ""):
        allowed, _ = bi.hosted_guard("cloudy", cfg, allow_hosted=True,
                                     max_cost=bad)
        assert allowed is False, bad
    # both consent and a finite positive cap -> allowed with the cap quoted
    allowed, reason = bi.hosted_guard("cloudy", cfg, allow_hosted=True,
                                      max_cost=1.0)
    assert allowed is True and "$1.00" in reason
    # a finite cap already configured on the cfg counts as the cap
    cfg.max_cost = 2.5
    allowed, reason = bi.hosted_guard("cloudy", cfg, allow_hosted=True)
    assert allowed is True and "$2.50" in reason
    # local/loopback profiles never need consent
    local_cfg = _cfg()
    allowed, reason = bi.hosted_guard("localish", local_cfg)
    assert allowed is True
    assert "loopback" in reason or "local" in reason
    # guard_info advertises the rule and the default cap
    info = bi.guard_info(local_cfg)
    assert info["hosted_requires_consent"] is True
    assert info["requires_finite_max_cost"] is True
    assert info["loopback_allowed"] is True and info["local_offline"] is True
    assert info["default_max_cost"] == bi.DEFAULT_MAX_COST_USD == 1.0
    assert info["hosted"] is False


def test_hosted_run_refused_zero_calls_zero_construction(monkeypatch):
    """A hosted profile without full consent refuses BEFORE any client."""
    import pedacito.llm as llm_pkg
    sink: list = []
    monkeypatch.setattr(llm_pkg, "LLMClient", _boom_factory(sink))
    cfg = _hosted_cfg()
    variants = [
        {},                                            # no flags at all
        {"allow_hosted": True},                        # consent, no cap
        {"allow_hosted": True, "max_cost": 0},         # zero cap
        {"allow_hosted": True, "max_cost": float("nan")},
        {"allow_hosted": True, "max_cost": float("inf")},
        {"allow_hosted": True, "max_cost": True},      # bool is not a cap
    ]
    for kwargs in variants:
        result = bi.run_intelligence_benchmark(
            profile="cloudy", tasks=["constrained_single_file_edit"],
            cfg=cfg, client=None, **kwargs)
        d = result.to_dict()
        assert d["refused"] is True and d["ok"] is False
        assert d["completed"] is False
        assert d["live_calls"] == 0
        assert d["guard"]["allowed"] is False
        assert d["guard"]["live_calls"] == 0
        assert d["consent"]["live_calls"] == 0
        assert d["ability"]["total"] == 1
        assert d["task_results"] == []
        assert d["hosted"] is True and d["offline"] is False
        assert sink == []          # the client factory was never called
    # refusal renders and exports cleanly, too
    refused = bi.run_intelligence_benchmark(
        profile="cloudy", tasks=["constrained_single_file_edit"], cfg=cfg)
    md = bi.render_intelligence_markdown(refused)
    assert "REFUSED" in md and "no live model calls" in md
    payload = json.loads(refused.export_json())
    assert payload["refused"] is True and payload["live_calls"] == 0
    assert sink == []


def test_hosted_cap_halts_before_overcap_call():
    """With consent + a low cap, every send is pre-checked: 0 over-cap sends."""
    script = [_step(_tc("read_file", {"path": "mathops.py"}, f"c{i}"))
              for i in range(8)]
    paid = ScriptedClient(script, per_call_cost=0.40)
    result = bi.run_intelligence_benchmark(
        profile="cloudy", tasks=["constrained_single_file_edit"],
        cfg=_hosted_cfg(), client=paid, allow_hosted=True, max_cost=1.0)
    d = result.to_dict()
    assert d["refused"] is False and d["hosted"] is True
    assert paid.calls == 3                     # 0.40 * 3 = 1.20 >= 1.00 cap
    assert paid.pres == [0.0, 0.4, 0.8]        # spend BEFORE each send
    assert all(p < 1.0 for p in paid.pres)     # zero over-cap sends
    row = d["task_results"][0]
    assert row["final_solved"] is False
    assert "max_cost cap reached" in row["error"]
    assert "no over-cap request" in row["error"]
    assert d["consent"]["enforced"] is True
    assert d["consent"]["max_cost"] == 1.0
    assert d["guard"]["live_calls"] == 3
    cost = d["cost"]
    assert cost["cost_usd"] == pytest.approx(1.2)
    assert cost["local_zero"] is False
    assert cost["local_api_cost_usd"] is None
    assert cost["usd_per_verified_task"] is None    # 0 verified tasks
    assert "0 verified tasks" in cost["display"]
    assert "client_stats" in cost["breakdown"]["receipt_source"]
    assert cost["receipt"] is not None              # BillingLedger receipt
    assert cost["breakdown"]["calls"] == 3


def test_hosted_cap_skips_remaining_tasks_with_zero_calls():
    script = [_step(_tc("read_file", {"path": "mathops.py"}, f"c{i}"))
              for i in range(8)]
    paid = ScriptedClient(script, per_call_cost=0.40)
    result = bi.run_intelligence_benchmark(
        profile="cloudy",
        tasks=["constrained_single_file_edit", "test_driven_repair"],
        cfg=_hosted_cfg(), client=paid, allow_hosted=True, max_cost=1.0)
    d = result.to_dict()
    assert paid.calls == 3                # the second task made zero calls
    rows = d["task_results"]
    assert len(rows) == 2
    assert rows[0]["final_solved"] is False
    assert "max_cost cap reached" in rows[0]["error"]
    assert rows[1]["final_solved"] is False
    assert "skipped" in rows[1]["error"] and "0 calls" in rows[1]["error"]
    assert rows[1]["grader"]["pytest"]["status"] == "skipped"
    assert all(not c["passed"] for c in rows[1]["grader"]["checks"])
    assert d["ability"]["total"] == 2 and d["ability"]["final_solved"] == 0
    assert d["cost"]["cost_usd"] == pytest.approx(1.2)


def test_hosted_solved_run_reconciles_ledger_cost(strict_grader):
    """A solved hosted run: USD per verified task reconciled from receipts."""
    paid = ScriptedClient(_solve_task2_script(), per_call_cost=0.20)
    result = bi.run_intelligence_benchmark(
        profile="cloudy", tasks=["constrained_single_file_edit"],
        cfg=_hosted_cfg(), client=paid, allow_hosted=True, max_cost=1.0)
    d = result.to_dict()
    assert d["ok"] is True
    row = d["task_results"][0]
    assert row["final_solved"] is True
    assert paid.calls == 4 and all(p < 1.0 for p in paid.pres)
    cost = d["cost"]
    assert cost["cost_usd"] == pytest.approx(0.8)       # 4 x $0.20
    assert cost["usd_per_verified_task"] == pytest.approx(0.8)
    assert "/ verified task" in cost["display"]
    assert row["cost_usd"] == pytest.approx(0.8)
    bd = cost["breakdown"]
    assert bd["calls"] == 4 and bd["attempts"] == 4
    assert bd["verified_tasks"] == 1
    assert bd["prompt_tokens"] == 400 and bd["completion_tokens"] == 80
    assert bd["reasoning_tokens"] == 20 and bd["cached_tokens"] == 120
    assert isinstance(bd["failed_attempts"], int) and bd["failed_attempts"] >= 0
    assert isinstance(bd["retries"], int) and bd["retries"] >= 0
    assert bd["cache_hit_rate"] == pytest.approx(120 / 400)
    assert "client_stats" in bd["receipt_source"]
    assert cost["receipt"]["totals"] is not None


# --------------------------------------------------------------------------- #
# E. Sanitized exports
# --------------------------------------------------------------------------- #


def test_exports_redact_secrets_paths_and_profile_names(tmp_path,
                                                        strict_grader):
    """Secrets in model/profile/output fields never reach an export."""
    secret_summary = (f"Fixed it. token {FAKE_GITHUB_KEY}, {FAKE_API_LINE}, "
                      f"notes at {FAKE_HOME_PATH}")
    client = ScriptedClient([
        _step(_tc("edit_file", {
            "path": "mathops.py",
            "old_string": "return sum(values) / (len(values) + 1)",
            "new_string": "return sum(values) / len(values)"}, "c1")),
        _step(_tc("finish", {"summary": secret_summary, "verified": True},
                  "c2")),
    ])
    cfg = _cfg(model=FAKE_OPENAI_KEY)
    result = bi.run_intelligence_benchmark(
        profile=FAKE_OPENAI_KEY, tasks=["constrained_single_file_edit"],
        cfg=cfg, client=client, out_dir=tmp_path / "out")
    d = result.to_dict()
    assert d["ok"] is True
    exports = {
        "json": result.export_json(),
        "md": result.export_markdown(),
        "render": result.render_markdown(),
        "to_dict": json.dumps(d, ensure_ascii=False),
        "module_json": bi.export_json(result),
        "module_md": bi.export_markdown(result),
    }
    leaks = (FAKE_OPENAI_KEY, FAKE_GITHUB_KEY, "SuperSecretValue",
             "/home/developer", str(tmp_path), str(Path(tmp_path).resolve()))
    for name, text in exports.items():
        for leak in leaks:
            assert leak not in text, (name, leak)
        # redaction actually happened (fields masked, not silently dropped)
        assert REDACTED in text, name
    payload = json.loads(exports["json"])
    assert payload["task_results"][0]["final_solved"] is True
    assert payload["final_solved"] == 1


def test_error_field_secrets_are_redacted_end_to_end():
    """A model-call error carrying secrets is redacted in the row and export."""
    boom_message = (f"upstream exploded: {FAKE_GITHUB_KEY} at {FAKE_HOME_PATH} "
                    f"with {FAKE_API_LINE}")
    client = ScriptedClient([
        {"raise": boom_message},
        _step(_tc("finish", {"summary": "never reached", "verified": True},
                  "c2")),
    ])
    d = _run(client, ["constrained_single_file_edit"]).to_dict()
    row = d["task_results"][0]
    assert row["final_solved"] is False
    assert FAKE_GITHUB_KEY not in row["error"]
    assert FAKE_HOME_PATH not in row["error"]
    assert "SuperSecretValue" not in row["error"]
    assert REDACTED in row["error"]
    export = bi.sanitize_intelligence_report(d, "json")
    assert FAKE_GITHUB_KEY not in export and FAKE_HOME_PATH not in export
    assert "SuperSecretValue" not in export


def test_sanitize_units_and_format_validation():
    # strings and nested structures are both sanitized
    out = bi.sanitize_report(f"key {FAKE_OPENAI_KEY} at {FAKE_HOME_PATH}")
    assert isinstance(out, str) and FAKE_OPENAI_KEY not in out
    nested = bi.sanitize_report({"a": [FAKE_HOME_PATH, {"b": FAKE_API_LINE}],
                                 "c": ("x", FAKE_GITHUB_KEY)})
    assert FAKE_HOME_PATH not in json.dumps(nested)
    assert "SuperSecretValue" not in json.dumps(nested)
    assert FAKE_GITHUB_KEY not in json.dumps(nested)
    # safety helpers work through the export path
    assert safety.redact_for_export(FAKE_OPENAI_KEY) != FAKE_OPENAI_KEY
    assert safety.redact_private_paths(FAKE_HOME_PATH) != FAKE_HOME_PATH
    assert safety.redact(FAKE_API_LINE) != FAKE_API_LINE
    # unsupported export formats raise
    refusal = bi._refusal_result("no", profile="p", model="m",
                                 allow_hosted=False, max_cost=None)
    with pytest.raises(ValueError, match="unsupported export format"):
        bi.sanitize_intelligence_report(refusal, "yaml")
    # refusal exports stay transparent and zero-call
    payload = json.loads(bi.sanitize_intelligence_report(refusal, "json"))
    assert payload["refused"] is True
    assert payload["consent"]["live_calls"] == 0


# --------------------------------------------------------------------------- #
# F. CLI wiring
# --------------------------------------------------------------------------- #


def test_cli_list_and_json_list(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["bench", "intelligence", "--list"]) == 0
    out = capsys.readouterr().out
    for tid in TASK_IDS:
        assert tid in out
    assert "[localization]" in out and "[false_completion]" in out
    capsys.readouterr()
    assert main(["bench", "intelligence", "--list", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    ids = [row["id"] for row in payload["tasks"]]
    assert ids == list(TASK_IDS)
    assert all(row["checks"] >= 1 and row["prompt"] for row in payload["tasks"])


def test_cli_rejects_positional_args_and_unknown_tasks(monkeypatch, tmp_path,
                                                       capsys):
    monkeypatch.chdir(tmp_path)
    code = main(["bench", "intelligence", "extra-position"])
    assert code == 2
    assert "positional" in capsys.readouterr().err
    code = main(["bench", "intelligence", "--tasks", "no_such_task"])
    assert code == 2
    assert "Unknown intelligence task" in capsys.readouterr().err


def test_cli_run_json_export_and_strict(monkeypatch, tmp_path, capsys,
                                        strict_grader):
    _write_user_profiles()
    work = tmp_path / "proj"
    work.mkdir()
    monkeypatch.chdir(work)
    import pedacito.llm as llm_pkg
    monkeypatch.setattr(llm_pkg, "LLMClient",
                        lambda cfg: ScriptedClient(_solve_task2_script()))

    # --json prints one sanitized JSON document on stdout
    code = main(["bench", "intelligence", "--profile", "localish",
                 "--tasks", "constrained_single_file_edit", "--json"])
    assert code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["ability"]["final_solved"] == 1
    assert payload["cost"]["local_zero"] is True
    assert [r["id"] for r in payload["task_results"]] == [
        "constrained_single_file_edit"]
    assert "[1/1] constrained_single_file_edit" in captured.err
    assert str(tmp_path) not in captured.out

    # --export writes sanitized .json and .md reports
    capsys.readouterr()
    code = main(["bench", "intelligence", "--profile", "localish",
                 "--tasks", "constrained_single_file_edit",
                 "--export", "report.json"])
    assert code == 0
    assert "Sanitized intelligence report written" in capsys.readouterr().err
    text = (work / "report.json").read_text(encoding="utf-8")
    payload = json.loads(text)
    assert payload["task_results"][0]["final_solved"] is True
    assert str(tmp_path) not in text

    capsys.readouterr()
    code = main(["bench", "intelligence", "--profile", "localish",
                 "--tasks", "constrained_single_file_edit",
                 "--export", "report.md"])
    assert code == 0
    md = (work / "report.md").read_text(encoding="utf-8")
    assert md.startswith("# Pedacito Intelligence, Speed & Cost Benchmark")
    assert "constrained_single_file_edit" in md
    assert str(tmp_path) not in md

    # --strict: 0 when every task verifies ...
    assert main(["bench", "intelligence", "--profile", "localish",
                 "--tasks", "constrained_single_file_edit",
                 "--strict"]) == 0
    # ... and 1 when the model fails to solve (no-op double)
    monkeypatch.setattr(llm_pkg, "LLMClient",
                        lambda cfg: ScriptedClient([]))
    assert main(["bench", "intelligence", "--profile", "localish",
                 "--tasks", "constrained_single_file_edit",
                 "--strict"]) == 1


def test_cli_export_traversal_and_bad_extension(monkeypatch, tmp_path,
                                                 capsys):
    _write_user_profiles()
    work = tmp_path / "proj"
    work.mkdir()
    monkeypatch.chdir(work)
    import pedacito.llm as llm_pkg
    monkeypatch.setattr(llm_pkg, "LLMClient",
                        lambda cfg: ScriptedClient(_solve_task2_script()))
    capsys.readouterr()
    code = main(["bench", "intelligence", "--profile", "localish",
                 "--tasks", "constrained_single_file_edit",
                 "--export", "../evil.md"])
    assert code == 2
    err = capsys.readouterr().err
    assert "refused" in err.lower() and "traversal" in err.lower()
    assert not (tmp_path / "evil.md").exists()
    assert not (work / "evil.md").exists()
    code = main(["bench", "intelligence", "--profile", "localish",
                 "--tasks", "constrained_single_file_edit",
                 "--export", "report.txt"])
    assert code == 2
    assert ".json or .md" in capsys.readouterr().err
    assert not (work / "report.txt").exists()


def test_cli_hosted_refusal_exit2_zero_construction(monkeypatch, tmp_path,
                                                    capsys):
    _write_user_profiles()
    monkeypatch.chdir(tmp_path)
    import pedacito.llm as llm_pkg
    sink: list = []
    monkeypatch.setattr(llm_pkg, "LLMClient", _boom_factory(sink))

    # hosted without any flags: refused, exit 2, clean stderr, zero calls
    code = main(["bench", "intelligence", "--profile", "cloudy"])
    assert code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("Refused:")
    assert "consent" in captured.err
    # consent without a finite cap: refused
    code = main(["bench", "intelligence", "--profile", "cloudy",
                 "--allow-hosted"])
    assert code == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "Refused" in captured.err
    assert "max_cost" in captured.err
    # consent with a zero cap: refused
    code = main(["bench", "intelligence", "--profile", "cloudy",
                 "--allow-hosted", "--max-cost", "0"])
    assert code == 2
    assert "Refused" in capsys.readouterr().err
    # non-finite caps are refused at parse time (argparse exit 2)
    for bad in ("nan", "inf", "-1"):
        with pytest.raises(SystemExit) as exc:
            main(["bench", "intelligence", "--profile", "cloudy",
                  "--allow-hosted", "--max-cost", bad])
        assert exc.value.code == 2
    assert sink == []          # LLMClient never constructed in any case


def test_cli_local_profile_needs_no_consent(monkeypatch, tmp_path, capsys,
                                            strict_grader):
    """Loopback/local profiles run offline with no hosted flags."""
    _write_user_profiles()
    work = tmp_path / "proj"
    work.mkdir()
    monkeypatch.chdir(work)
    import pedacito.llm as llm_pkg
    monkeypatch.setattr(llm_pkg, "LLMClient",
                        lambda cfg: ScriptedClient(_solve_task2_script()))
    code = main(["bench", "intelligence", "--profile", "localish",
                 "--tasks", "constrained_single_file_edit", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] is False
    assert payload["consent"]["allow_hosted"] is False
    assert payload["ok"] is True


def test_cli_url_override_rederives_local_vs_hosted_guard(
        monkeypatch, tmp_path, capsys, strict_grader):
    """--url must win over profile metadata for guard + cold-load warmup.

    Regression: with a hosted default profile, --url loopback previously kept
    active_tier="hosted"/provider="deepseek", so the hosted guard rejected the
    loopback fixture and local cold-load warmup was skipped. Conversely a
    hosted --url on a local default profile must still demand consent+cap.
    """
    path = Path(config_mod.USER_CONFIG)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        'default_profile = "cloudy"\n\n'
        '[profiles.localish]\n'
        'base_url = "http://127.0.0.1:9/v1"\n'
        'provider = "lmstudio"\n'
        'model = "fake-local-model"\n'
        'tier = "small"\n\n'
        '[profiles.cloudy]\n'
        'base_url = "https://api.cloudhost.test/v1"\n'
        'provider = "openai"\n'
        'model = "cloud-model"\n'
        'tier = "hosted"\n', encoding="utf-8")
    work = tmp_path / "proj"
    work.mkdir()
    monkeypatch.chdir(work)
    import pedacito.llm as llm_pkg
    captured: list = []

    def factory(cfg):
        captured.append(cfg)
        return ScriptedClient(_solve_task2_script(), warmup_sleep=0.04)

    monkeypatch.setattr(llm_pkg, "LLMClient", factory)

    # Loopback --url on a hosted-default config is local/offline and warms up.
    code = main(["bench", "intelligence",
                 "--url", "http://127.0.0.1:18123/v1",
                 "--model", "loopback-fixture-4b",
                 "--tasks", "constrained_single_file_edit", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["hosted"] is False
    assert payload["endpoint_kind"] == "local"
    assert payload["fingerprint"]["provider"] == ""
    assert payload["timing"]["cold_load_s"] >= 0.03
    assert len(captured) == 1
    assert captured[0].base_url == "http://127.0.0.1:18123/v1"
    assert str(captured[0].active_tier or "").lower() != "hosted"

    # Hosted --url on a local-default profile refuses with zero calls.
    path.write_text(
        'default_profile = "localish"\n\n'
        '[profiles.localish]\n'
        'base_url = "http://127.0.0.1:9/v1"\n'
        'provider = "lmstudio"\n'
        'model = "fake-local-model"\n'
        'tier = "small"\n', encoding="utf-8")
    captured.clear()
    sink: list = []
    monkeypatch.setattr(llm_pkg, "LLMClient", _boom_factory(sink))
    code = main(["bench", "intelligence",
                 "--url", "https://api.openai.com/v1", "--model", "gpt-5.4",
                 "--tasks", "constrained_single_file_edit"])
    assert code == 2
    err = capsys.readouterr().err
    assert err.startswith("Refused:") and "consent" in err
    assert sink == [] and captured == []


def test_cli_task_filtering_runs_only_selected_tasks(monkeypatch, tmp_path,
                                                     capsys):
    _write_user_profiles()
    work = tmp_path / "proj"
    work.mkdir()
    monkeypatch.chdir(work)
    import pedacito.llm as llm_pkg
    monkeypatch.setattr(llm_pkg, "LLMClient",
                        lambda cfg: ScriptedClient(_solve_task2_script()))
    code = main(["bench", "intelligence", "--profile", "localish",
                 "--tasks",
                 "constrained_single_file_edit,test_driven_repair",
                 "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in payload["task_results"]] == [
        "constrained_single_file_edit", "test_driven_repair"]
    assert payload["ability"]["total"] == 2
    assert [t["id"] for t in payload["tasks"]] == [
        "constrained_single_file_edit", "test_driven_repair"]


# --------------------------------------------------------------------------- #
# G. GUI routes, JS surface, TUI command and locale parity
# --------------------------------------------------------------------------- #


def test_intelligence_routes_are_registered():
    assert "/api/benchmarks/intelligence" in server.GET_ROUTES
    assert "/api/benchmarks/intelligence/run" in server.POST_ROUTES
    assert "/api/benchmarks/intelligence/export" in server.POST_ROUTES


def test_gui_get_route_catalog_without_client(monkeypatch, gui_state):
    import pedacito.llm as llm_pkg
    sink: list = []
    monkeypatch.setattr(llm_pkg, "LLMClient", _boom_factory(sink))
    gui_state.cfg = _cfg()
    spy = []
    real_run = bi.run_intelligence_benchmark
    monkeypatch.setattr(bi, "run_intelligence_benchmark",
                        lambda *a, **k: spy.append((a, k))
                        or real_run(*a, **k))
    status, data = server.GET_ROUTES["/api/benchmarks/intelligence"]({})
    assert status == 200 and data["ok"] is True
    assert [t["id"] for t in data["tasks"]] == list(TASK_IDS)
    assert data["catalog"] == data["tasks"]
    assert data["profiles"] == ["cloudy", "localb", "localish"]
    assert data["hosted_profiles"] == ["cloudy"]
    assert data["local_profiles"] == ["localb", "localish"]
    assert data["default_max_cost"] == 1.0
    assert data["last_run"] is None
    assert data["job"] is None
    assert data["supported_formats"] == ["json", "md"]
    guard = data["guard"]
    assert guard["hosted_requires_consent"] is True
    assert guard["loopback_allowed"] is True and guard["local_offline"] is True
    assert guard["hosted_profiles"] == ["cloudy"]
    assert guard["default_max_cost"] == 1.0
    # the read-only route never constructs a client nor runs the suite
    assert sink == [] and spy == []


def test_gui_run_route_refusals_zero_calls(monkeypatch, gui_state):
    import pedacito.llm as llm_pkg
    sink: list = []
    monkeypatch.setattr(llm_pkg, "LLMClient", _boom_factory(sink))
    gui_state.cfg = _cfg()
    spy: list = []
    real_run = bi.run_intelligence_benchmark
    monkeypatch.setattr(bi, "run_intelligence_benchmark",
                        lambda *a, **k: spy.append((a, k))
                        or real_run(*a, **k))
    post = server.POST_ROUTES["/api/benchmarks/intelligence/run"]

    # hosted without consent -> 403 refused with zero live calls
    status, data = post({}, {"profile": "cloudy"})
    assert status == 403 and data["ok"] is False and data["refused"] is True
    assert data["live_calls"] == 0 and data["hosted"] is True
    assert data["guard"]["allowed"] is False
    # consent without a cap -> 403
    status, data = post({}, {"profile": "cloudy", "allow_hosted": True})
    assert status == 403 and data["refused"] is True
    # zero / boolean / non-finite caps -> 403 or 400, never a job
    status, data = post({}, {"profile": "cloudy", "allow_hosted": True,
                             "max_cost": 0})
    assert status == 403 and data["refused"] is True
    status, data = post({}, {"profile": "cloudy", "allow_hosted": True,
                             "max_cost": True})
    assert status == 400
    status, data = post({}, {"profile": "cloudy", "allow_hosted": True,
                             "max_cost": "abc"})
    assert status == 400 and "finite" in data["detail"]
    status, data = post({}, {"profile": "cloudy", "allow_hosted": True,
                             "max_cost": "nan"})
    assert status == 400
    # unknown task and unknown profile -> 400
    status, data = post({}, {"tasks": "bogus_task"})
    assert status == 400 and "Unknown intelligence task" in data["detail"]
    status, data = post({}, {"profile": "no_such_profile"})
    assert status == 400 and "no profile named" in data["detail"]
    # string consent coercion still guards: "true" without cap -> 403
    status, data = post({}, {"profile": "cloudy", "allow_hosted": "true"})
    assert status == 403 and data["refused"] is True
    assert spy == [] and sink == []     # no job, no client, no model calls


def test_gui_run_route_local_wait_and_sanitized_last_run(monkeypatch,
                                                         gui_state):
    _write_user_profiles()
    import pedacito.llm as llm_pkg
    monkeypatch.setattr(llm_pkg, "LLMClient",
                        lambda cfg: SimpleNamespace(
                            stats={}, cancel_event=None))
    canned = {
        "ok": True, "completed": True, "refused": False,
        "detail": "1/1 tasks verified", "kind": bi.BENCHMARK_KIND,
        "profile": "localish", "model": FAKE_OPENAI_KEY,
        "hosted": False, "offline": True, "endpoint_kind": "local",
        "ability": {"final_solved": 1, "total": 1, "first_pass_solved": 1,
                    "first_pass_rate": 1.0, "final_rate": 1.0,
                    "false_completions": 0},
        "timing": {"median_solve_s": 0.5, "cold_load_s": 0.1,
                   "solves_per_hour": 7200.0, "warm_solve_s": 0.5,
                   "ttft_s": 0.01, "sustained_tok_per_s": 80.0,
                   "turns_to_solution": 3, "total_turns": 3},
        "speed": {}, "cost": {"cost_usd": 0.0, "total_usd": 0.0,
                              "display": "$0 local", "local_zero": True,
                              "local_api_cost_usd": 0.0,
                              "peak_vram_gb": 0.0, "peak_ram_gb": 0.0,
                              "breakdown": {}},
        "fingerprint": {"profile": "localish", "model": FAKE_OPENAI_KEY},
        "tasks": [], "task_results": [],
    }

    def spy_run(*args, **kwargs):
        data = dict(canned)
        data["job_id"] = int(kwargs.get("job_id") or 0)
        return data

    monkeypatch.setattr(bi, "run_intelligence_benchmark", spy_run)
    post = server.POST_ROUTES["/api/benchmarks/intelligence/run"]
    status, data = post({}, {"profile": "localish", "wait": True,
                             "timeout": 60})
    assert status == 200 and data["ok"] is True
    assert data["job"] > 0 and data["job_id"] == data["job"]
    status, out = server.GET_ROUTES["/api/benchmarks/intelligence"]({})
    assert status == 200
    last = out["last_run"]
    assert last is not None and last["job_id"] == data["job"]
    assert last["ability"]["final_solved"] == 1
    # the stored last run is sanitized: the injected secret model is masked
    dumped = json.dumps(last, ensure_ascii=False)
    assert FAKE_OPENAI_KEY not in dumped
    assert REDACTED in dumped


def test_gui_export_route_returns_sanitized_json_and_md(gui_state):
    secret_run = {
        "ok": True, "refused": False, "profile": "localish",
        "model": FAKE_OPENAI_KEY,
        "detail": f"leaked {FAKE_GITHUB_KEY} here",
        "ability": {"final_solved": 1, "total": 1},
        "timing": {"cold_load_s": 0.1},
        "cost": {"cost_usd": 0.0, "local_zero": True, "display": "$0 local"},
        "fingerprint": {"profile": "localish", "model": "m",
                        "base_url_host": "127.0.0.1"},
        "task_results": [],
        "error_note": f"{FAKE_API_LINE} at {FAKE_HOME_PATH}",
    }
    post = server.POST_ROUTES["/api/benchmarks/intelligence/export"]
    status, data = post({}, {"run": secret_run, "format": "json"})
    assert status == 200 and data["ok"] is True
    assert data["filename"] == "intelligence-benchmark.json"
    content = data["content"]
    json.loads(content)
    for leak in (FAKE_OPENAI_KEY, FAKE_GITHUB_KEY, "SuperSecretValue",
                 "/home/developer"):
        assert leak not in content
    status, data = post({}, {"run": secret_run, "format": "markdown"})
    assert status == 200 and data["format"] == "md"
    assert data["filename"] == "intelligence-benchmark.md"
    assert data["content"].startswith("# Pedacito")
    for leak in (FAKE_OPENAI_KEY, FAKE_GITHUB_KEY, "SuperSecretValue",
                 "/home/developer"):
        assert leak not in data["content"]
    # bad format and missing run are clean 400s
    status, data = post({}, {"run": secret_run, "format": "yaml"})
    assert status == 400 and "format" in data["detail"]
    status, data = post({}, {})
    assert status == 400 and "No intelligence benchmark run" in data["detail"]
    status, data = post({}, {"run": "not-a-dict"})
    assert status == 400


def test_benchmarks_js_wiring_is_safe_and_complete():
    js_path = (ROOT / "pedacito" / "gui" / "static" / "views" /
               "benchmarks.js")
    js = js_path.read_text(encoding="utf-8")
    # the three new routes are wired
    assert "PDC.api('/api/benchmarks/intelligence')" in js
    assert "PDC.api('/api/benchmarks/intelligence/run'" in js
    assert "PDC.api('/api/benchmarks/intelligence/export'" in js
    # consent + cap controls exist and gate the run button
    assert "benchIntConsent" in js and "benchIntMaxCost" in js
    assert "intConsent.checked" in js
    assert "ti('hosted_consent')" in js
    assert "ti('max_cost')" in js
    # export buttons + download
    assert "exportInt('json')" in js and "exportInt('md')" in js
    assert "downloadText" in js
    # tabs for the two benchmark surfaces
    assert "ti('tab_diag')" in js and "ti('tab')" in js
    # refusal surfacing
    assert "ti('refused')" in js and "bi-refusal" in js
    # no innerHTML anywhere: API data only reaches textContent/h() builders
    assert "innerHTML" not in js
    assert "intRefusalText.textContent" in js
    assert "textContent" in js


def _tui_session(tmp_path, cfg):
    return TuiSession(tmp_path, cfg,
                      client=SimpleNamespace(stats={}, cancel_event=None,
                                             echo_stream=True),
                      headless=True, stdin=io.StringIO(""),
                      stdout=io.StringIO(), width=120, height=30,
                      color=False)


def _transcript(session) -> str:
    return "\n".join(line for _kind, line in session.transcript)


def test_tui_bench_offline_summary_zero_calls(tmp_path, monkeypatch):
    import pedacito.llm as llm_pkg
    sink: list = []
    monkeypatch.setattr(llm_pkg, "LLMClient", _boom_factory(sink))
    spy: list = []
    real_run = bi.run_intelligence_benchmark
    monkeypatch.setattr(bi, "run_intelligence_benchmark",
                        lambda *a, **k: spy.append((a, k))
                        or real_run(*a, **k))
    session = _tui_session(tmp_path, _cfg())
    assert session.handle_command("/bench intelligence") is True
    text = _transcript(session)
    assert "Intelligence · Speed · Cost benchmark" in text
    assert "Tasks available: 6" in text
    assert "Default max-cost cap: $1.00 USD" in text
    assert "No intelligence benchmark has run" in text
    assert "consent" in text and "max-cost" in text     # guard line
    # bare /bench and unknown subs show the usage line
    session.handle_command("/bench")
    session.handle_command("/bench nope")
    text2 = _transcript(session)
    assert text2.count("Usage: /bench intelligence") >= 2
    assert sink == [] and spy == []       # zero model calls, zero runs


def test_tui_bench_hosted_refusal_without_flags(tmp_path, monkeypatch):
    import pedacito.llm as llm_pkg
    sink: list = []
    monkeypatch.setattr(llm_pkg, "LLMClient", _boom_factory(sink))
    spy: list = []
    monkeypatch.setattr(bi, "run_intelligence_benchmark",
                        lambda *a, **k: spy.append((a, k)))
    session = _tui_session(tmp_path, _cfg())
    # --run on a hosted profile without consent+cap -> refused, zero calls
    session.handle_command("/bench intelligence --run --profile cloudy")
    text = _transcript(session)
    assert "Refused" in text
    assert "No API calls were made" in text
    # consent flag alone is not enough (missing finite cap)
    session.handle_command(
        "/bench intelligence --run --profile cloudy --allow-hosted")
    text2 = _transcript(session)
    assert text2.count("No API calls were made") >= 2
    # a zero cap is refused as well
    session.handle_command(
        "/bench intelligence --run --profile cloudy --allow-hosted "
        "--max-cost 0")
    assert _transcript(session).count("No API calls were made") >= 3
    assert sink == [] and spy == []


def test_tui_bench_command_is_registered():
    from pedacito.tui import common as tui_common
    assert "/bench" in tui_common._SLASH_COMMANDS


def test_locale_parity_for_benchint_keys():
    locs = ROOT / "pedacito" / "locales"
    langs = i18n.SUPPORTED_LANGUAGES
    assert langs == ("en", "es", "fr", "de", "pt-br", "ja", "zh")
    ref_keys = None
    ref_prefixes = None
    ref_placeholders = None
    for code in langs:
        path = locs / f"{code}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        gui_keys = {k for k in data if k.startswith("gui.benchint.")}
        tui_keys = {k for k in data if k.startswith("tui.bench.")}
        assert len(gui_keys) >= 30 and len(tui_keys) >= 25, code
        keys = gui_keys | tui_keys
        placeholders = {
            k: sorted(set(re.findall(r"\{(\w+)\}", str(data[k]))))
            for k in keys}
        empty = [k for k in keys if not str(data[k]).strip()]
        assert not empty, (code, empty)
        if ref_keys is None:
            ref_keys, ref_placeholders = keys, placeholders
            ref_prefixes = (len(gui_keys), len(tui_keys))
        else:
            assert keys == ref_keys, code
            assert placeholders == ref_placeholders, code
            assert (len(gui_keys), len(tui_keys)) == ref_prefixes, code
        # every catalog resolves the new keys (and formats placeholders)
        assert str(i18n.t("gui.benchint.run", lang=code)).strip()
        assert str(i18n.t("gui.benchint.guard", lang=code)).strip()
        header = str(i18n.t("tui.bench.header", lang=code))
        assert header.strip()
        refusal = str(i18n.t("tui.bench.refused", lang=code, detail="X9"))
        assert "X9" in refusal
        started = str(i18n.t("tui.bench.started", lang=code, profile="P7"))
        assert "P7" in started
