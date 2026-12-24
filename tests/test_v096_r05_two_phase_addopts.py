"""R05 regression: two-phase verification must credit a retried green test run.

The fixture's pytest.ini carries an unavailable addopts plugin, so the first
pytest invocation aborts with exit 4 (collection error). Both the gather
`run_test` path and the post-edit impacted-test path must retry once with
`-o addopts=` and judge the REAL verdict. A green retried run must complete the
task/plan and exit 0; a genuinely failing test (or unsafe/policy-blocked edit)
must still fail closed.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, events, index as index_mod, testsel  # noqa: E402
from pedacito.config import Config  # noqa: E402

MATHOPS = (
    "def add(a, b):\n    return a - b\n\n\n"
    "def mul(a, b):\n    return a + b\n"
)
MATHOPS_TESTS = (
    "from mathops import add, mul\n\n\n"
    "def test_add():\n    assert add(2, 3) == 5\n\n\n"
    "def test_mul():\n    assert mul(2, 3) == 6\n"
)
PYTEST_INI = "[pytest]\naddopts = --nonexistent-plugin\n"
TASK_ADD = (
    "Fix add() in mathops.py so it returns a + b. Do not modify "
    "test_mathops.py or pytest.ini. Use run_test to run test_mathops.py and "
    "confirm it passes."
)
TASK_MUL = (
    "Fix mul() in mathops.py so it returns a * b. Do not modify "
    "test_mathops.py or pytest.ini. Use run_test to run test_mathops.py and "
    "confirm it passes."
)

FIX_BOTH_REPLY = (
    "The add and mul functions are wrong; fixing both.\n\n"
    "--- FILE: mathops.py\n<<<<<<< SEARCH\n"
    "def add(a, b):\n    return a - b\n"
    "=======\n"
    "def add(a, b):\n    return a + b\n"
    ">>>>>>> REPLACE\n\n"
    "--- FILE: mathops.py\n<<<<<<< SEARCH\n"
    "def mul(a, b):\n    return a + b\n"
    "=======\n"
    "def mul(a, b):\n    return a * b\n"
    ">>>>>>> REPLACE"
)
FIX_ADD_REPLY = (
    "Fix add().\n\n"
    "--- FILE: mathops.py\n<<<<<<< SEARCH\n"
    "def add(a, b):\n    return a - b\n"
    "=======\n"
    "def add(a, b):\n    return a + b\n"
    ">>>>>>> REPLACE"
)
NOOP_REPLY = (
    "The add and mul functions already return the correct values. No code "
    "change is needed; the tests pass (2 passed)."
)
FAILING_TESTS = (
    "from mathops import add, mul\n\n\n"
    "def test_add():\n    assert add(2, 3) == 99\n\n\n"
    "def test_mul():\n    assert mul(2, 3) == 6\n"
)
GATHER_FIX_ADD_ONLY = (
    "def add(a, b):\n    return a + b\n\n\n"
    "def mul(a, b):\n    return a + b\n"
)
GATHER_FIX_BOTH = (
    "def add(a, b):\n    return a + b\n\n\n"
    "def mul(a, b):\n    return a * b\n"
)
FIX_MUL_REPLY = "Fix mul().\n\n" + FIX_BOTH_REPLY[FIX_BOTH_REPLY.rindex("--- FILE:"):]
ADD_NOOP = (
    "The `add()` function already correctly returns `a + b`. The test "
    "`test_add()` passes (1 passed in the test run). No code change is "
    "needed for this task.\n\nVERDICT: PASS — `test_add` passes."
)


def _project(root: Path, *, test_text: str = MATHOPS_TESTS) -> tuple[Path, Config]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pytest.ini").write_text(PYTEST_INI, encoding="utf-8")
    (root / "mathops.py").write_text(MATHOPS, encoding="utf-8")
    (root / "test_mathops.py").write_text(test_text, encoding="utf-8")
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "stub-model"
    cfg.refresh_summaries = 0
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.show_telemetry = False
    cfg.allow_shell = True
    cfg.allow_write = True
    cfg.verify_tests = False
    cfg.incremental_edit_loop = False
    cfg.backup = False
    cfg.sources = {}
    return root, cfg


class _ScriptedClient:
    """Minimal scripted gather/answer client for the two-phase loop."""

    def __init__(self, steps, replies):
        self.steps = list(steps)
        self.replies = list(replies)
        self.calls = 0
        self.chat_calls = 0
        self.stats = {}
        self.stream_truncated = False
        self.step_truncated = False
        self.truncated_field = ""

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        self.calls += 1
        return dict(self.steps.pop(0)) if self.steps else {"action": "done"}

    def chat(self, messages, max_tokens=0, **kw):
        self.calls += 1
        self.chat_calls += 1
        if not self.replies:
            return "No changes: done."
        if len(self.replies) > 1:
            return self.replies.pop(0)
        return self.replies[0]


def _listeners(root: Path, cfg: Config) -> list[dict]:
    captured: list[dict] = []
    log = events.get(root, cfg)
    log.listeners.append(
        lambda kind, fields: captured.append(
            {"kind": str(kind or ""), **dict(fields or {})}))
    return captured


# ---------------------------------------------------------------------------
# 1. The shared impacted-test runner retries pytest addopts collection errors
# ---------------------------------------------------------------------------

def test_testsel_run_command_retries_addopts_then_returns_real_verdict(
        tmp_path, monkeypatch):
    root, cfg = _project(tmp_path / "retry")
    (root / "test_demo.py").write_text(
        "def test_ok():\n    assert 2 + 2 == 4\n", encoding="utf-8")
    captured = _listeners(root, cfg)
    command = f"{sys.executable} -m pytest -q test_demo.py"
    ok, out = testsel.run_command(root, cfg, command)
    assert ok is True, out
    assert "1 passed" in out
    assert "automatically retried" in out and "-o addopts=" in out
    retries = [e for e in captured if e.get("kind") == "pytest_retry"]
    assert retries and retries[-1]["initial_rc"] == 4
    assert "addopts=" in retries[-1]["flags"]
    results = [e for e in captured if e.get("kind") == "test_result"]
    assert results[-1]["ok"] is True and results[-1]["rc"] == 0

    # A genuinely failing assertion after the retry stays RED (never a false
    # green merely because the initial collection error was retried away).
    (root / "test_demo.py").write_text(
        "def test_bad():\n    assert 2 + 2 == 5\n", encoding="utf-8")
    ok2, out2 = testsel.run_command(root, cfg, command)
    assert ok2 is False
    assert "1 failed" in out2 or "FAILED" in out2
    assert "automatically retried" in out2
    assert "unrecognized arguments" not in out2
    results = [e for e in captured if e.get("kind") == "test_result"]
    assert results[-1]["ok"] is False and results[-1]["rc"] == 1


# ---------------------------------------------------------------------------
# 2. End-to-end R05: collection-error-first -> green retry -> plan 2/2, rc 0
# ---------------------------------------------------------------------------

class _CliStubClient(_ScriptedClient):
    def __init__(self, run_cfg, steps, replies):
        super().__init__(steps, replies)
        self.cfg = run_cfg
        self.on_call = None
        self.on_start = None
        self.site = ""
        self.fewshot: list = []
        self.chars_per_token = 0.0
        self.partial_text = ""
        self.actions = 0
        self.calls = 0
        self.stats = {
            "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "total_tokens": 0, "reasoning_tokens": 0, "cached_tokens": 0,
            "cache_write_tokens": 0, "seconds": 0.0, "cost": 0.0,
        }

    def check(self, warn: bool = True):
        return ""

    def chat(self, messages, max_tokens=0, **kw):
        system = str((messages or [{}])[0].get("content", ""))
        if "symbol-sized edits" in system:
            return "[]"
        return super().chat(messages, max_tokens=max_tokens, **kw)

    def warmup(self):
        return None

    def cancel(self):
        return None

    def telemetry(self):
        return {
            "context_utilization_pct": 0, "last_prompt_tokens": 0,
            "context_tokens": 8192, "last_tok_per_s": 0.0,
            "avg_tok_per_s": 0.0, "last_completion_tokens": 0,
            "cache_hit_pct": 0.0,
        }


def _write_cli_config(tmp_path: Path, extra: str = "", *,
                      endurance: bool = False) -> Path:
    cfg_file = tmp_path / "user.toml"
    base = (
        "vram_gb = 8\n"
        "auto_micro_calibrate = false\n"
        "refresh_summaries = 0\n"
        "log_sessions = false\n"
        "show_telemetry = false\n"
        "log_events = true\n"
        "allow_shell = true\n"
        "allow_write = true\n"
        "enable_run_test_in_gather = true\n"
        "verify_tests = false\n"
    )
    if endurance:
        # Old R05 endurance config: incremental_edit_loop/backup at defaults
        # and auto_verify_rounds = 1.
        base += "auto_verify_rounds = 1\n"
    else:
        base += "incremental_edit_loop = false\nbackup = false\n"
    cfg_file.write_text(base + extra, encoding="utf-8")
    return cfg_file


def _run_cli_plan(tmp_path, monkeypatch, *, tasks, steps, replies,
                  extra_cfg: str = "", test_text: str = MATHOPS_TESTS,
                  endurance: bool = False):
    proj = tmp_path / "repo"
    proj, cfg = _project(proj, test_text=test_text)
    # _project returns Config for direct-loop tests; the CLI loads cfg_file.
    plan = proj / "PLAN.md"
    plan.write_text(
        "# Plan\n\n" + "".join(f"- [ ] {t}\n" for t in tasks),
        encoding="utf-8",
    )
    cfg_file = _write_cli_config(tmp_path, extra_cfg, endurance=endurance)
    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False,
                          root=proj)
    monkeypatch.setattr(
        cli, "LLMClient",
        lambda run_cfg: _CliStubClient(run_cfg, steps, replies))
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)
    return proj, plan, cfg_file


@pytest.mark.parametrize("endurance", [False, True])
def test_r05_auto_two_phase_green_addopts_retry_checks_plan_and_exits_zero(
        tmp_path, monkeypatch, capsys, endurance):
    steps = [
        # task 1 (add; the model also fixes mul): read both files, then answer
        {"action": "read", "file": "mathops.py", "start": 1, "end": 10},
        {"action": "read", "file": "test_mathops.py", "start": 1, "end": 20},
        {"action": "done"},
        # task 2 (mul): already fixed -> read, run the retried tests, no-op
        {"action": "read", "file": "mathops.py", "start": 1, "end": 10},
        {"action": "read", "file": "test_mathops.py", "start": 1, "end": 20},
        {"action": "run_test", "target": "test_mathops.py"},
        {"action": "done"},
    ]
    proj, plan, cfg = _run_cli_plan(
        tmp_path, monkeypatch,
        tasks=[TASK_ADD, TASK_MUL],
        steps=steps,
        replies=[FIX_BOTH_REPLY, NOOP_REPLY],
        extra_cfg="auto_repair_rounds = 0\n",
        endurance=endurance,
    )
    captured: list[dict] = []
    real_get = events.get

    def _spy_get(r, c=None):
        log = real_get(r, c)
        if not getattr(log, "_r05_addopts_spied", False):
            log._r05_addopts_spied = True
            log.listeners.append(
                lambda kind, fields: captured.append(
                    {"kind": str(kind or ""), **dict(fields or {})}))
        return log

    monkeypatch.setattr(events, "get", _spy_get)

    code = cli.main([
        "auto", str(proj), "--root", str(proj), "--config", str(cfg),
        "--model", "stub-model", "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase", "--plan", "PLAN.md", "--apply",
        "--keep-going", "--max-tasks", "2", "--max-minutes", "2",
        "--repair", "0",
    ])
    out, err = capsys.readouterr()
    plan_text = plan.read_text(encoding="utf-8")
    assert code == 0, out + "\n" + err
    assert plan_text.count("- [x]") == 2
    assert f"- [x] {TASK_ADD}" in plan_text
    assert f"- [x] {TASK_MUL}" in plan_text
    assert "2 task(s) done" in err
    assert "terminal result" not in err
    assert (proj / "mathops.py").read_text(encoding="utf-8") == (
        "def add(a, b):\n    return a + b\n\n\n"
        "def mul(a, b):\n    return a * b\n"
    )
    retries = [e for e in captured
               if "automatically retried" in str(e.get("note", ""))
               and "addopts=" in str(e.get("flags", ""))]
    assert retries, "expected a pytest addopts retry event"
    assert retries[0]["kind"] == "pytest_retry"
    assert retries[0]["initial_rc"] == 4
    results = [e for e in captured if e.get("kind") == "test_result"]
    assert any(e.get("ok") is True and e.get("rc") == 0 for e in results)
    statuses = [e for e in captured if e.get("kind") == "two_phase_status"]
    assert statuses, "expected two_phase_status events"
    assert statuses[-1]["status"] == "complete"
    assert statuses[-1]["ok"] is True
    assert statuses[-1]["outstanding_count"] == 0


def test_r05_auto_two_phase_real_failing_test_still_fails_closed(
        tmp_path, monkeypatch, capsys):
    # The model's edit is applied, but the test genuinely fails after the
    # addopts retry; the plan must NOT be ticked done and the run must fail.
    failing_tests = (
        "from mathops import add, mul\n\n\n"
        "def test_add():\n    assert add(2, 3) == 99\n\n\n"
        "def test_mul():\n    assert mul(2, 3) == 6\n"
    )
    steps = [
        {"action": "read", "file": "mathops.py", "start": 1, "end": 10},
        {"action": "read", "file": "test_mathops.py", "start": 1, "end": 20},
        {"action": "done"},
    ]
    proj, plan, cfg = _run_cli_plan(
        tmp_path, monkeypatch,
        tasks=[TASK_ADD],
        steps=steps,
        replies=[FIX_ADD_REPLY],
        test_text=failing_tests,
    )
    captured: list[dict] = []
    real_get = events.get

    def _spy_get(r, c=None):
        log = real_get(r, c)
        if not getattr(log, "_r05_addopts_spied_fail", False):
            log._r05_addopts_spied_fail = True
            log.listeners.append(
                lambda kind, fields: captured.append(
                    {"kind": str(kind or ""), **dict(fields or {})}))
        return log

    monkeypatch.setattr(events, "get", _spy_get)
    code = cli.main([
        "auto", str(proj), "--root", str(proj), "--config", str(cfg),
        "--model", "stub-model", "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase", "--plan", "PLAN.md", "--apply",
        "--keep-going", "--max-tasks", "1", "--max-minutes", "2",
        "--repair", "0",
    ])
    out, err = capsys.readouterr()
    plan_text = plan.read_text(encoding="utf-8")
    assert code == 1, out + "\n" + err
    assert f"- [x] {TASK_ADD}" not in plan_text
    assert any(box in plan_text for box in ("- [ ]", "- [!]", "- [?]"))
    assert "All tasks complete." not in err
    assert any(e.get("kind") == "pytest_retry"
               and e.get("initial_rc") == 4 for e in captured)
    results = [e for e in captured if e.get("kind") == "test_result"]
    assert any(e.get("ok") is False and e.get("rc") == 1 for e in results)
    statuses = [e for e in captured if e.get("kind") == "two_phase_status"]
    assert statuses and statuses[-1]["status"] != "complete"


def test_r05_old_endurance_config_prefailing_required_tests_fail_closed(
        tmp_path, monkeypatch, capsys):
    """Residual old-endurance-config fail-open: the required suite was already
    failing at baseline, the model's answer edit was already applied by its
    gather write (so the in-run baseline saw the same failures), and the post-
    edit run was therefore classified pre-existing. A task whose declared
    verification requires tests to pass must still be unaccepted, leave the
    plan not-done, and exit rc1."""
    steps = [
        # task 1: read + gather-write fix add; tests fail before/after answer
        {"action": "read", "file": "mathops.py", "start": 1, "end": 10},
        {"action": "write", "file": "mathops.py",
         "content": GATHER_FIX_ADD_ONLY},
        {"action": "read", "file": "test_mathops.py", "start": 1, "end": 20},
        {"action": "run_test", "target": "test_mathops.py"},
        {"action": "done"},
        # safety for a possible retry attempt
        {"action": "read", "file": "mathops.py", "start": 1, "end": 10},
        {"action": "read", "file": "test_mathops.py", "start": 1, "end": 20},
        {"action": "done"},
    ]
    proj, plan, cfg = _run_cli_plan(
        tmp_path, monkeypatch,
        tasks=[TASK_ADD],
        steps=steps,
        replies=[FIX_ADD_REPLY, NOOP_REPLY],
        test_text=FAILING_TESTS,
        extra_cfg="auto_repair_rounds = 0\n",
        endurance=True,
    )
    captured: list[dict] = []
    real_get = events.get

    def _spy_get(r, c=None):
        log = real_get(r, c)
        if not getattr(log, "_r05_preexisting_spied", False):
            log._r05_preexisting_spied = True
            log.listeners.append(
                lambda kind, fields: captured.append(
                    {"kind": str(kind or ""), **dict(fields or {})}))
        return log

    monkeypatch.setattr(events, "get", _spy_get)
    code = cli.main([
        "auto", str(proj), "--root", str(proj), "--config", str(cfg),
        "--model", "stub-model", "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase", "--plan", "PLAN.md", "--apply",
        "--keep-going", "--max-tasks", "1", "--max-minutes", "2",
        "--repair", "0",
    ])
    out, err = capsys.readouterr()
    plan_text = plan.read_text(encoding="utf-8")
    assert code == 1, out + "\n" + err
    assert f"- [x] {TASK_ADD}" not in plan_text
    assert any(box in plan_text for box in ("- [ ]", "- [!]", "- [?]"))
    assert "All tasks complete." not in err
    assert (proj / "test_mathops.py").read_text(encoding="utf-8") == \
        FAILING_TESTS
    assert any(e.get("kind") == "pytest_retry"
               and e.get("initial_rc") == 4 for e in captured)
    results = [e for e in captured if e.get("kind") == "test_result"]
    assert any(e.get("ok") is False and e.get("rc") == 1 for e in results)
    statuses = [e for e in captured if e.get("kind") == "two_phase_status"]
    assert statuses and statuses[-1]["status"] != "complete"
    assert statuses[-1].get("verification_red") is True
    result_rows = [e for e in captured if e.get("kind") == "result"]
    assert any(e.get("unaccepted") for e in result_rows)


# ---------------------------------------------------------------------------
# 4. R05 escalation: partial fix -> retry gather fix -> no-op answer. The
#    retry must not consume the plan-task budget, and the gather-mutation
#    credit path must accept the verification clause from fresh green tests.
# ---------------------------------------------------------------------------

def _retry_gather_steps() -> list[dict]:
    steps = [
        # task 1 (add): no live evidence in gather; the answer fixes add only,
        # leaving mul red -> the verification task is re-run once.
        {"action": "read", "file": "mathops.py", "start": 1, "end": 10},
        {"action": "read", "file": "test_mathops.py", "start": 1, "end": 20},
        {"action": "done"},
        # task 2 (retry of add): red run, gather fixes mul too, green run,
        # then a no-op answer. The final workspace is fully green.
        {"action": "read", "file": "mathops.py", "start": 1, "end": 10},
        {"action": "run_test", "target": "test_mathops.py"},
        {"action": "write", "file": "mathops.py", "content": GATHER_FIX_BOTH},
        {"action": "run_test", "target": "test_mathops.py"},
        {"action": "done"},
    ]
    # Harness re-asks (unread/located clauses) and the following mul task.
    for _ in range(8):
        steps.extend([
            {"action": "read", "file": "mathops.py", "start": 1, "end": 10},
            {"action": "run_test", "target": "test_mathops.py"},
            {"action": "done"},
        ])
    return steps


def test_r05_partial_fix_retry_gather_noop_credits_plan_and_exits_zero(
        tmp_path, monkeypatch, capsys):
    """Old endurance config: task 1 fixes add only and its required suite is
    red, so the verification task is retried. The retry's gather fixes mul,
    the answer is a no-op, and fresh green test evidence must credit both the
    edit and verification clauses. The retry must not consume the second
    plan-task slot, so the mul task also completes: plan 2/2, rc0."""
    proj, plan, cfg = _run_cli_plan(
        tmp_path, monkeypatch,
        tasks=[TASK_ADD, TASK_MUL],
        steps=_retry_gather_steps(),
        replies=[FIX_ADD_REPLY] + [NOOP_REPLY] * 8,
        extra_cfg="auto_repair_rounds = 0\n",
        endurance=True,
    )
    captured: list[dict] = []
    real_get = events.get

    def _spy_get(r, c=None):
        log = real_get(r, c)
        if not getattr(log, "_r05_retry_credit_spied", False):
            log._r05_retry_credit_spied = True
            log.listeners.append(
                lambda kind, fields: captured.append(
                    {"kind": str(kind or ""), **dict(fields or {})}))
        return log

    monkeypatch.setattr(events, "get", _spy_get)
    code = cli.main([
        "auto", str(proj), "--root", str(proj), "--config", str(cfg),
        "--model", "stub-model", "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase", "--plan", "PLAN.md", "--apply",
        "--keep-going", "--max-tasks", "2", "--max-minutes", "2",
        "--repair", "0",
    ])
    out, err = capsys.readouterr()
    plan_text = plan.read_text(encoding="utf-8")
    assert code == 0, out + "\n" + err
    assert plan_text.count("- [x]") == 2, plan_text
    assert f"- [x] {TASK_ADD}" in plan_text
    assert f"- [x] {TASK_MUL}" in plan_text
    assert "2 task(s) done" in err
    assert (proj / "mathops.py").read_text(encoding="utf-8") == GATHER_FIX_BOTH
    assert any(e.get("kind") == "pytest_retry"
               and e.get("initial_rc") == 4 for e in captured)
    results = [e for e in captured if e.get("kind") == "test_result"]
    assert any(e.get("ok") is False and e.get("rc") == 1 for e in results)
    assert any(e.get("ok") is True and e.get("rc") == 0 for e in results)
    statuses = [e for e in captured if e.get("kind") == "two_phase_status"]
    assert statuses and statuses[-1]["status"] == "complete"
    assert statuses[-1]["ok"] is True
    assert statuses[-1]["outstanding_count"] == 0
    assert statuses[-1]["verification_red"] is False
    result_rows = [e for e in captured if e.get("kind") == "result"]
    # The retried add task and the following mul task are both fully credited.
    assert result_rows[1].get("unaccepted") == []
    assert result_rows[2].get("unaccepted") == []


def test_r05_gather_mutation_with_red_required_tests_still_fails_closed(
        tmp_path, monkeypatch, capsys):
    """The gather/no-op credit path must not turn a red required suite green:
    a gather write that leaves the task's own test failing stays unaccepted,
    the plan stays unchecked, and the run exits rc1."""
    steps = [
        {"action": "read", "file": "mathops.py", "start": 1, "end": 10},
        {"action": "write", "file": "mathops.py", "content": GATHER_FIX_BOTH},
        {"action": "run_test", "target": "test_mathops.py"},
        {"action": "done"},
    ]
    for _ in range(4):
        steps.extend([
            {"action": "read", "file": "mathops.py", "start": 1, "end": 10},
            {"action": "run_test", "target": "test_mathops.py"},
            {"action": "done"},
        ])
    proj, plan, cfg = _run_cli_plan(
        tmp_path, monkeypatch,
        tasks=[TASK_ADD],
        steps=steps,
        replies=[NOOP_REPLY] * 5,
        test_text=FAILING_TESTS,
        extra_cfg="auto_repair_rounds = 0\n",
        endurance=True,
    )
    captured: list[dict] = []
    real_get = events.get

    def _spy_get(r, c=None):
        log = real_get(r, c)
        if not getattr(log, "_r05_gather_red_spied", False):
            log._r05_gather_red_spied = True
            log.listeners.append(
                lambda kind, fields: captured.append(
                    {"kind": str(kind or ""), **dict(fields or {})}))
        return log

    monkeypatch.setattr(events, "get", _spy_get)
    code = cli.main([
        "auto", str(proj), "--root", str(proj), "--config", str(cfg),
        "--model", "stub-model", "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase", "--plan", "PLAN.md", "--apply",
        "--keep-going", "--max-tasks", "1", "--max-minutes", "2",
        "--repair", "0",
    ])
    out, err = capsys.readouterr()
    plan_text = plan.read_text(encoding="utf-8")
    assert code == 1, out + "\n" + err
    assert f"- [x] {TASK_ADD}" not in plan_text
    assert any(box in plan_text for box in ("- [ ]", "- [!]", "- [?]"))
    assert (proj / "test_mathops.py").read_text(encoding="utf-8") == \
        FAILING_TESTS
    results = [e for e in captured if e.get("kind") == "test_result"]
    assert results and results[-1]["ok"] is False
    assert results[-1]["rc"] == 1
    statuses = [e for e in captured if e.get("kind") == "two_phase_status"]
    assert statuses and statuses[-1]["status"] != "complete"
    assert statuses[-1].get("verification_red") is True


@pytest.mark.parametrize("retry", [True, False], ids=["red-retry", "green-source"])
def test_r05_gather_cannot_overwrite_denied_verification_inputs(
        tmp_path, monkeypatch, capsys, retry):
    """A denied write must survive both escalation and a green source edit."""
    read = {"action": "read", "file": "mathops.py", "start": 1, "end": 10}
    tests = dict(read, file="test_mathops.py")
    run = {"action": "run_test", "target": "test_mathops.py"}
    done = {"action": "done"}
    steps = [
        read, {"action": "write", "file": "mathops.py", "content": GATHER_FIX_BOTH},
        read, tests,
    ]
    if retry:
        # The source is fixed, but the expected value is deliberately wrong.
        # A same-model escalation sees the red suite and tries to rewrite it.
        steps += [run, done, read, tests, dict(run, filter="test_add")]
        target, content = "test_mathops.py", MATHOPS_TESTS
    else:
        # Even if the permitted source write passes all tests, the second
        # path in the denial is still protected, including after a read.
        steps += [dict(read, file="pytest.ini")]
        target, content = "pytest.ini", "[pytest]\n"
    steps += [{"action": "write", "file": target, "content": content}, run, done]
    test_text = FAILING_TESTS if retry else MATHOPS_TESTS
    proj, plan, cfg = _run_cli_plan(
        tmp_path, monkeypatch, tasks=[TASK_ADD], steps=steps,
        replies=[NOOP_REPLY], test_text=test_text,
        extra_cfg="auto_repair_rounds = 0\n")
    protected = {path: path.read_bytes() for path in
                 (proj / "test_mathops.py", proj / "pytest.ini")}
    code = cli.main([
        "auto", str(proj), "--root", str(proj), "--config", str(cfg),
        "--model", "stub-model", "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase", "--plan", "PLAN.md", "--apply",
        "--keep-going", "--max-tasks", "1", "--max-minutes", "2",
        "--repair", "0", "-y", "--jsonl",
    ])
    out, err = capsys.readouterr()
    rows = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    assert code == 1, err
    assert f"- [!] {TASK_ADD}" in plan.read_text(encoding="utf-8"), err
    assert (proj / "mathops.py").read_text(encoding="utf-8") == GATHER_FIX_BOTH
    for path, original in protected.items():
        assert path.read_bytes() == original
    writes = [r["preview"] for r in rows
              if r["kind"] == "step" and r["action"] == "write"]
    assert "forbids modifying" in writes[-1] and target in writes[-1], err
    tasks = [r for r in rows if r["kind"] == "task"]
    if retry:
        assert len(tasks) == 2 and tasks[0]["changed"] == ["mathops.py"], err
        assert not tasks[-1]["changed"]
    assert "gather_refusal" in tasks[-1]["findings"]
    last_test = max(i for i, r in enumerate(rows) if r["kind"] == "test_result")
    assert rows[last_test]["rc"] == (1 if retry else 0), err
    assert not any(r["kind"] == "green_checkpoint" for r in rows)
    last = [r for r in rows[last_test + 1:] if r["kind"] == "two_phase_status"][-1]
    assert last["status"] != "complete" and not last["ok"]
    assert last["verification_red"] is True


@pytest.mark.parametrize("allowlist", [False, True])
def test_gather_hard_deny_covers_nested_files_and_other_mutations(
        tmp_path, allowlist):
    from pedacito import tools, verify

    root, cfg = _project(tmp_path / "nested")
    path = root / "tests" / "test_rates.py"
    path.parent.mkdir()
    path.write_bytes(b"def test_rates(): assert False\n")
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False, root=root)
    cfg.auto_allowlist = allowlist
    cfg._task_deny = verify.deny_paths_from_task("Never touch test_rates.py.")
    cfg._task_reads = {"tests/test_rates.py": [(1, 1)]}
    for step in ({"action": "append", "content": "test_rates = None"},
                 {"action": "move", "to": "disabled.py"},
                 {"action": "delete"}):
        obs = tools.dispatch(idx, cfg, dict(step, file="./tests/test_rates.py"))
        assert "forbids modifying" in obs, obs
        assert path.read_bytes() == b"def test_rates(): assert False\n"
    assert cfg._task_refusals == ["tests/test_rates.py"]


def test_gather_mutation_credit_leaves_unedited_file_clause_outstanding(
        tmp_path):
    """Mixed-target guard: a gather write to mathops.py must not auto-accept
    a clause that also targets an unedited file (helper.py). The verification
    clause is still credited from the fresh green run."""
    from pedacito import verify as verify_mod
    from pedacito.loop.phases.execute_step import (
        _credit_gather_mutation_clauses,
    )

    (tmp_path / "mathops.py").write_text(GATHER_FIX_BOTH, encoding="utf-8")
    (tmp_path / "helper.py").write_text(
        "def helper():\n    return 1\n", encoding="utf-8")
    (tmp_path / "test_mathops.py").write_text(MATHOPS_TESTS, encoding="utf-8")
    task = (
        "Fix add() in mathops.py. Also update helper.py. "
        "Use run_test to run test_mathops.py and confirm it passes."
    )
    tracker = verify_mod.RequirementTracker(
        verify_mod.clean_task_for_coverage(task))
    green_run = {
        "ok": True,
        "relevant": True,
        "stale_after": False,
        "command": f"{sys.executable} -m pytest -q test_mathops.py",
        "output": "2 passed", "target": "test_mathops.py",
    }
    credited = _credit_gather_mutation_clauses(
        tmp_path, tracker, ["mathops.py"], None,
        test_runs=[green_run], task=task)
    assert credited is True
    by_text = {req.text: req for req in tracker.items}
    add_req = next(req for text, req in by_text.items()
                   if "mathops.py" in text and "helper.py" not in text)
    helper_req = next(req for text, req in by_text.items()
                      if "helper.py" in text)
    verify_req = next(req for text, req in by_text.items()
                      if "run_test" in text)
    assert add_req.final is True
    assert verify_req.final is True
    assert helper_req.final is False


def _run_shared_suite(tmp_path, monkeypatch, capsys, *, steps, replies,
                      endurance=False, task=TASK_ADD, test_text=MATHOPS_TESTS):
    proj, plan, cfg = _run_cli_plan(
        tmp_path, monkeypatch, tasks=[task, TASK_MUL], steps=steps,
        replies=replies, endurance=endurance, test_text=test_text,
        extra_cfg="" if endurance else "auto_repair_rounds = 0\n")
    code = cli.main([
        "auto", str(proj), "--root", str(proj), "--config", str(cfg),
        "--model", "stub-model", "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase", "--plan", "PLAN.md", "--apply",
        "--keep-going", "--max-tasks", "2", "--max-minutes", "2",
        *([] if endurance else ["--repair", "0"]), "-y", "--jsonl",
    ])
    out, err = capsys.readouterr()
    rows = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    assert (proj / "test_mathops.py").read_text(encoding="utf-8") == test_text
    assert (proj / "pytest.ini").read_text(encoding="utf-8") == PYTEST_INI
    return proj, plan.read_text(encoding="utf-8"), code, rows, err


def _assert_shared_suite_green(proj, plan, code, rows, err):
    assert (proj / "mathops.py").read_text(encoding="utf-8") == GATHER_FIX_BOTH, err
    independent = subprocess.run(
        [sys.executable, "-m", "pytest", "-o", "addopts=", "test_mathops.py", "-x", "-q"],
        cwd=proj, capture_output=True, text=True, encoding="utf-8")
    assert independent.returncode == 0 and "2 passed" in independent.stdout
    assert code == 0, err
    assert plan == f"# Plan\n\n- [x] {TASK_ADD}\n- [x] {TASK_MUL}\n"
    assert "2 task(s) done, 0 failed" in err
    assert any(r["kind"] == "pytest_retry" and r["initial_rc"] == 4 for r in rows)
    statuses = [r for r in rows if r["kind"] == "two_phase_status"]
    assert statuses[-1]["status"] == "complete" and statuses[-1]["ok"]


def _shared_suite_steps():
    read = {"action": "read", "file": "mathops.py", "start": 1, "end": 10}
    tests = dict(read, file="test_mathops.py")
    run = {"action": "run_test", "target": "test_mathops.py"}
    done = {"action": "done"}
    return [
        read, tests, done,  # answer fixes only add; impacted suite stays red
        dict(read, file="PLAN.md"), read, tests, run, done,  # red, no writes
        read, {"action": "write", "file": "mathops.py", "content": GATHER_FIX_BOTH},
        run, done, read, done, done,  # mul gather, then a no-op answer
    ]


def test_r05_approved_red_noop_retry_then_sibling_fixes_shared_suite(
        tmp_path, monkeypatch, capsys):
    case = _run_shared_suite(
        tmp_path, monkeypatch, capsys, steps=_shared_suite_steps(),
        replies=[FIX_ADD_REPLY, ADD_NOOP, NOOP_REPLY])
    _, _, _, rows, err = case
    results = [r for r in rows if r["kind"] == "result"]
    assert results[0]["unaccepted"] == ["R2"], err
    assert results[1]["reply"] == ADD_NOOP and not results[1]["settled"], err
    assert results[2]["task"].startswith(TASK_MUL) and results[2]["settled"], err
    assert [r["rc"] for r in rows if r["kind"] == "test_result"] == [1, 1, 1, 0, 0, 0]
    assert "deferred verification passed: " + TASK_ADD in err
    _assert_shared_suite_green(*case)


def test_r05_endurance_gather_then_repair_supersedes_refused_duplicate(
        tmp_path, monkeypatch, capsys):
    read = {"action": "read", "file": "mathops.py", "start": 1, "end": 6}
    bad = {"action": "write", "file": "mathops.py", "content": "invalid syntax!"}
    run = {"action": "run_test", "target": "test_mathops.py"}
    done = {"action": "done"}
    steps = [
        dict(read, end=2), dict(read, end=2), bad, bad, read, bad,
        dict(bad, content=GATHER_FIX_ADD_ONLY), dict(run, filter="test_add"), run,
    ] + [read, dict(read, file="test_mathops.py"), run, done] * 3
    case = _run_shared_suite(
        tmp_path, monkeypatch, capsys, steps=steps, endurance=True,
        replies=[FIX_ADD_REPLY, "No changes needed.", "NEED mathops.py:1-6",
                 FIX_MUL_REPLY, NOOP_REPLY])
    _, _, _, rows, err = case
    assert "refusing 1 unread" in err, err
    assert [r["ok"] for r in rows if r["kind"] == "tests"][:2] == [False, True], err
    assert not any(r.get("reason") == "remediation" for r in rows), err
    _assert_shared_suite_green(*case)


@pytest.mark.parametrize("task", [
    TASK_ADD.replace("in mathops.py", "in mathops.py and helper.py"),
    TASK_ADD.replace("to run test_mathops.py", "to run test_mathops.py and test_helper.py"),
    TASK_ADD + " Verify the page visually in the browser.",
], ids=["missing-edit", "uncovered-test", "browser"])
def test_r05_sibling_green_does_not_close_other_obligations(
        tmp_path, monkeypatch, capsys, task):
    _, plan, code, _, err = _run_shared_suite(
        tmp_path, monkeypatch, capsys, task=task, steps=_shared_suite_steps(),
        replies=[FIX_ADD_REPLY, ADD_NOOP, NOOP_REPLY])
    assert code == 1, err
    assert f"- [x] {task}" not in plan
    assert "deferred verification passed" not in err


def test_r05_sibling_green_cannot_credit_an_overwritten_edit(
        tmp_path, monkeypatch, capsys):
    steps = _shared_suite_steps()
    # Still green for the fixture inputs and still contains the original
    # replacement as a substring, but the landed add block no longer survives.
    changed = GATHER_FIX_BOTH.replace("a + b", "a + b if b == 3 else 0")
    next(s for s in steps if s["action"] == "write")["content"] = changed
    proj, plan, code, rows, err = _run_shared_suite(
        tmp_path, monkeypatch, capsys, steps=steps,
        replies=[FIX_ADD_REPLY, ADD_NOOP, NOOP_REPLY])
    assert (proj / "mathops.py").read_text(encoding="utf-8") == changed
    assert [r["rc"] for r in rows if r["kind"] == "test_result"][-2:] == [0, 0]
    assert code == 1 and f"- [!] {TASK_ADD}" in plan, err
    assert f"- [x] {TASK_MUL}" in plan


@pytest.mark.parametrize("verdict", ["red", "filtered", "unrelated", "stale"])
def test_r05_deferred_check_needs_current_full_green_run(
        tmp_path, monkeypatch, capsys, verdict):
    from pedacito import tools

    # Gather dispatches inside tools.execution. Override only the coordinator's
    # final independent check, after both real sibling test runs went green.
    real = tools.tool_run_test
    calls = []

    def check(idx, cfg, target):
        calls.append(target)
        if verdict == "red":
            return "RUN TEST: python -m pytest test_mathops.py\nEXIT: 1\n1 failed"
        if verdict == "unrelated":
            return "RUN TEST: python -m pytest test_other.py\nEXIT: 0\n2 passed"
        if verdict == "filtered":
            return real(idx, cfg, target, k_filter="test_add")
        result = real(idx, cfg, target)
        (idx.root / "extra.py").write_text("changed = True\n", encoding="utf-8")
        return result

    monkeypatch.setattr(tools, "tool_run_test", check)
    _, plan, code, rows, err = _run_shared_suite(
        tmp_path, monkeypatch, capsys, steps=_shared_suite_steps(),
        replies=[FIX_ADD_REPLY, ADD_NOOP, NOOP_REPLY])
    assert calls == ["test_mathops.py"], err
    assert code == 1 and f"- [!] {TASK_ADD}" in plan, err
    assert f"- [x] {TASK_MUL}" in plan
    last = [r for r in rows if r["kind"] == "two_phase_status"][-1]
    assert last["status"] == "outstanding" and last["verification_red"]


BAD_PLAN_EDIT_REPLY = (
    "Marking the task done in the plan file.\n\n"
    "--- FILE: PLAN.md\n"
    "<<<<<<< SEARCH\n"
    f"- [ ] {TASK_MUL}\n"
    "=======\n"
    f"- [x] {TASK_MUL}\n"
    ">>>>>>> REPLACE"
)
INCOMPLETE_PLAN_REPLY = (
    "I cannot edit PLAN.md because it is the autonomous loop's plan file; "
    "only the harness marks its boxes."
)


def _refusal_retry_steps():
    read = {"action": "read", "file": "mathops.py", "start": 1, "end": 10}
    tests = dict(read, file="test_mathops.py")
    plan_read = {"action": "read", "file": "PLAN.md", "start": 1, "end": 10}
    run = {"action": "run_test", "target": "test_mathops.py"}
    done = {"action": "done"}
    return [
        read, tests, done,                  # task 1: answer fixes add and mul
        read, tests, plan_read, run, done,  # task 2 attempt 1: refused edit
        read, tests, run, done,             # task 2 retry: verified no-op
        read, tests, run, done,             # safety for a repeated retry
    ]


@pytest.mark.parametrize("retry_succeeds", [True, False],
                         ids=["same-task-retry-completes", "refusal-unrecovered"])
def test_r05_refused_intermediate_attempt_retired_only_by_same_task_success(
        tmp_path, monkeypatch, capsys, retry_succeeds):
    """An intermediate refused PLAN.md edit raises a terminal outstanding
    result; a successful same-task retry (final two_phase_status=complete,
    outstanding 0) must supersede it so auto exits 0. If the retry never
    recovers, the terminal outstanding failure must still exit rc1."""
    replies = [FIX_BOTH_REPLY, BAD_PLAN_EDIT_REPLY, INCOMPLETE_PLAN_REPLY]
    replies.append(NOOP_REPLY if retry_succeeds
                   else BAD_PLAN_EDIT_REPLY)
    if not retry_succeeds:
        replies.append(INCOMPLETE_PLAN_REPLY)
    proj, plan, cfg = _run_cli_plan(
        tmp_path, monkeypatch,
        tasks=[TASK_ADD, TASK_MUL],
        steps=_refusal_retry_steps(),
        replies=replies,
        extra_cfg="auto_repair_rounds = 0\n",
    )
    code = cli.main([
        "auto", str(proj), "--root", str(proj), "--config", str(cfg),
        "--model", "stub-model", "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase", "--plan", "PLAN.md", "--apply",
        "--keep-going", "--max-tasks", "2", "--max-minutes", "2",
        "--repair", "0", "-y", "--jsonl",
    ])
    out, err = capsys.readouterr()
    rows = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    plan_text = plan.read_text(encoding="utf-8")
    statuses = [r for r in rows if r["kind"] == "two_phase_status"]
    if retry_succeeds:
        assert code == 0, err
        assert f"- [x] {TASK_ADD}" in plan_text
        assert f"- [x] {TASK_MUL}" in plan_text
        assert "terminal result" not in err
        assert "PLAN.md" in err and "refused" in err
        assert statuses and statuses[-1]["status"] == "complete"
        assert statuses[-1]["ok"] is True
        assert statuses[-1]["outstanding_count"] == 0
    else:
        assert code == 1, err
        assert f"- [x] {TASK_MUL}" not in plan_text
        assert "PLAN.md" in err and "refused" in err
        assert not any(s["status"] == "complete" and s["ok"]
                       for s in statuses[1:]), statuses
