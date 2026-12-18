"""WP-D (v0.9.4, R05 attempt 2): evidence-backed conditional repair completion.

A conditional repair task ("fix any failures until all tests pass") is
satisfied by a fresh, successful, relevant `run_test` execution on the current
workspace -- not by model prose, unrelated checks, stale results, empty suites,
collection errors or failed tests. Ordinary no-op tasks keep their read-evidence
guard. Bounded recovery for malformed/incomplete generated tests and literal
escaped newlines is exercised in test_v094_small_model_edit_recovery.py.
"""
from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod
from pedacito import loop
from pedacito.agent import Agent
from pedacito.config import Config
from pedacito.loop.phases import verify as phases_verify


class ScriptedClient:
    """Minimal scripted gather/answer client for the real two-phase loop."""

    def __init__(self, steps=(), replies=()):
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
        return self.steps.pop(0) if self.steps else {"action": "done"}

    def chat(self, messages, max_tokens=0, **kw):
        self.calls += 1
        self.chat_calls += 1
        if not self.replies:
            return "No changes: done."
        if len(self.replies) > 1:
            return self.replies.pop(0)
        return self.replies[0]


PALINDROME = (
    "def is_palindrome(text: str) -> bool:\n"
    "    cleaned = ''.join(c.lower() for c in text if c.isalnum())\n"
    "    return cleaned == cleaned[::-1]\n"
)

PASSING_TESTS = (
    "from palindrome import is_palindrome\n\n"
    "def test_racecar():\n    assert is_palindrome('racecar') is True\n\n"
    "def test_hello():\n    assert is_palindrome('hello') is False\n\n"
    "def test_panama():\n"
    "    assert is_palindrome('A man, a plan, a canal: Panama') is True\n"
)

FAILING_TESTS = (
    "from palindrome import is_palindrome\n\n"
    "def test_racecar():\n    assert is_palindrome('racecar') is False\n"
)

BROKEN_TESTS = (
    "from palindrome import is_palindrome\n\n"
    "def test_racecar(:\n    assert is_palindrome('racecar')\n"
)

NOOP = ("No changes: palindrome.py and test_palindrome.py are correct; "
        "run_test returned 3 passed.")


def _project(tmp_path, files):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "stub-model"
    cfg.refresh_summaries = 0
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.show_telemetry = False
    cfg.allow_shell = True
    cfg.allow_write = True
    cfg.verify_tests = True
    cfg.incremental_edit_loop = False
    cfg.backup = False
    cfg.sources = {}
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root)
    return root, idx, cfg


def _run_plan(tmp_path, files, task, steps, replies, *, max_tasks=3):
    root, idx, cfg = _project(tmp_path, files)
    client = ScriptedClient(steps, replies)
    plan = root / "PLAN.md"
    loop.write_plan(plan, "", [task])
    code = loop.run_loop(root, cfg, client, idx, plan, apply=True,
                         max_tasks=max_tasks, max_minutes=1,
                         stop_on_fail=False)
    return code, plan.read_text(encoding="utf-8"), client


# ---------------------------------------------------------------------------
# 1. Conditional repair task detection and strict test-outcome parsing
# ---------------------------------------------------------------------------

def test_conditional_repair_task_phrasing_is_recognized():
    for title in (
        "fix any failures until all tests pass",
        "Fix any failures",
        "fix all failing tests",
        "Run tests and fix any failures",
        "make all tests pass",
        "repair failing tests",
    ):
        assert phases_verify._is_conditional_repair_task(title), title
    for title in (
        "Fix the parser bug in calc.py",
        "Fix the failure handler in app.py",
        "Create test_palindrome.py with pytest tests",
        "Run pytest to verify all tests pass",
    ):
        assert not phases_verify._is_conditional_repair_task(title), title


def test_test_run_parser_rejects_empty_collection_error_and_failures():
    good = (
        "RUN TEST: python -m pytest -q --tb=short --maxfail=3 -o addopts=\n"
        "EXIT: 0 (OK)\nSUMMARY: 3 passed in 0.00s\n"
        "PASSED: this scope is green."
    )
    parsed = phases_verify._parse_test_run_observation(good)
    assert parsed["ok"] is True and parsed["passed"] == 3

    bad_texts = {
        "prose": "All tests pass; no changes needed.",
        "failed": (
            "RUN TEST: python -m pytest -q test_x.py\n"
            "EXIT: 1 (FAILED)\nSUMMARY: 1 failed, 2 passed in 0.01s\n"
        ),
        "collection": (
            "RUN TEST: python -m pytest -q test_x.py\n"
            "EXIT: 2 (FAILED)\nCATEGORY: collection_error -- stopped\n"
            "SUMMARY: 1 error in 0.01s\n"
        ),
        "empty": (
            "RUN TEST: python -m pytest -q test_x.py\n"
            "EXIT: 5 (NOT COLLECTED)\nSUMMARY: no tests ran in 0.01s\n"
        ),
        "zero_passed": (
            "RUN TEST: python -m pytest -q test_x.py\n"
            "EXIT: 0 (OK)\nSUMMARY: 0 passed in 0.01s\n"
        ),
        "filtered": (
            "RUN TEST: python -m pytest -q test_x.py -k one\n"
            "EXIT: 0 (OK)\nSUMMARY: 1 passed, 2 deselected in 0.01s\n"
        ),
    }
    for label, text in bad_texts.items():
        parsed = phases_verify._parse_test_run_observation(text)
        assert parsed["ok"] is False, (label, parsed)


# ---------------------------------------------------------------------------
# 2. R05 attempt 2: fresh green test evidence completes the conditional task
# ---------------------------------------------------------------------------

def test_conditional_repair_noop_completes_on_fresh_green_run_test(tmp_path):
    task = "fix any failures until all tests pass"
    steps = [
        {"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
        {"action": "run_test"},
        {"action": "done"},
    ]
    code, plan_text, _client = _run_plan(
        tmp_path,
        {"palindrome.py": PALINDROME, "test_palindrome.py": PASSING_TESTS},
        task, steps, [NOOP], max_tasks=1,
    )
    assert code == 0
    assert f"- [x] {task}" in plan_text

    # Direct run_task: the conditional completion also grounds the two-phase
    # result truth (obligations accepted + verified, tests_ok green).
    with tempfile.TemporaryDirectory() as d:
        root, idx, cfg = _project(
            Path(d),
            {"palindrome.py": PALINDROME,
             "test_palindrome.py": PASSING_TESTS})
        client = ScriptedClient(steps, [NOOP])
        agent = Agent(idx, client, cfg)
        tr = loop.run_task(root, cfg, client, agent, idx, task, apply=True)
        assert tr.tests_ok is True
        assert tr.unaccepted == []
        assert tr.test_runs and tr.test_runs[-1]["ok"] is True
        assert agent.requirements.outstanding_obligations() == []


def test_conditional_repair_accepts_targeted_run_covering_all_tests(tmp_path):
    """R05 attempt 2 task 5 ran only `test_palindrome.py`; with it being the
    workspace's only test file that is full evidence."""
    task = "fix any failures until all tests pass"
    steps = [
        {"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
        {"action": "run_test", "target": "test_palindrome.py"},
        {"action": "done"},
    ]
    code, plan_text, _client = _run_plan(
        tmp_path,
        {"palindrome.py": PALINDROME, "test_palindrome.py": PASSING_TESTS},
        task, steps, [NOOP], max_tasks=1,
    )
    assert code == 0
    assert f"- [x] {task}" in plan_text


# ---------------------------------------------------------------------------
# 3. Negative controls: no prose/unrelated/stale/empty/red evidence qualifies
# ---------------------------------------------------------------------------

def _assert_conditional_rejected(tmp_path, files, steps, replies=None):
    task = "fix any failures until all tests pass"
    code, plan_text, _client = _run_plan(
        tmp_path, files, task, steps, replies or [NOOP])
    assert code == 1
    assert f"- [x] {task}" not in plan_text
    assert "- [!] fix any failures" in plan_text


def test_conditional_repair_rejects_failed_test_run(tmp_path):
    _assert_conditional_rejected(
        tmp_path,
        {"palindrome.py": PALINDROME, "test_palindrome.py": FAILING_TESTS},
        [{"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
         {"action": "run_test"}, {"action": "done"}],
    )


def test_conditional_repair_rejects_collection_error(tmp_path):
    _assert_conditional_rejected(
        tmp_path,
        {"palindrome.py": PALINDROME, "test_palindrome.py": BROKEN_TESTS},
        [{"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
         {"action": "run_test"}, {"action": "done"}],
    )


def test_conditional_repair_rejects_empty_suite(tmp_path):
    _assert_conditional_rejected(
        tmp_path,
        {"palindrome.py": PALINDROME,
         "test_palindrome.py": "# placeholder only; no tests here\n"},
        [{"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
         {"action": "run_test"}, {"action": "done"}],
    )


def test_conditional_repair_rejects_unrelated_passing_check(tmp_path):
    _assert_conditional_rejected(
        tmp_path,
        {"palindrome.py": PALINDROME, "test_palindrome.py": FAILING_TESTS,
         "test_other.py": "def test_unrelated():\n    assert True\n"},
        [{"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
         {"action": "run_test", "target": "test_other.py"},
         {"action": "done"}],
    )


def test_conditional_repair_rejects_prose_without_run_test(tmp_path):
    _assert_conditional_rejected(
        tmp_path,
        {"palindrome.py": PALINDROME, "test_palindrome.py": PASSING_TESTS},
        [{"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
         {"action": "done"}],
    )


def test_conditional_repair_rejects_stale_or_changed_workspace_evidence(
        tmp_path):
    root, _idx, _cfg = _project(
        tmp_path, {"palindrome.py": PALINDROME,
                   "test_palindrome.py": PASSING_TESTS})
    obs = (
        "RUN TEST: python -m pytest -q --tb=short --maxfail=3 -o addopts=\n"
        "EXIT: 0 (OK)\nSUMMARY: 3 passed in 0.00s\nPASSED: this scope is green."
    )
    fp = phases_verify._workspace_fingerprint(root)
    run = {
        "action": "run_test", "target": "", "filter": "",
        "output": obs, "ok": True, "stale_after": False,
        "workspace_fingerprint": fp,
    }
    tr = types.SimpleNamespace(
        test_runs=[run], tests_ok=None, tests_infra="",
        tests_preexisting_only=False)
    task = "fix any failures until all tests pass"
    assert phases_verify._conditional_repair_miss(root, task, tr) == ""

    stale_after = dict(run, stale_after=True)
    tr.test_runs = [stale_after]
    assert "predates" in phases_verify._conditional_repair_miss(
        root, task, tr)

    tr.test_runs = [dict(run, workspace_fingerprint="old-fingerprint")]
    assert "stale" in phases_verify._conditional_repair_miss(root, task, tr)

    # Changing the workspace after the green run invalidates the evidence.
    (root / "palindrome.py").write_text(
        "def is_palindrome(text):\n    return False\n", encoding="utf-8")
    tr.test_runs = [run]
    assert "stale" in phases_verify._conditional_repair_miss(root, task, tr)


def test_ordinary_noop_guard_still_rejects_no_read_evidence(tmp_path):
    """Preserve the ordinary no-op guard for non-conditional tasks."""
    task = "Update calc.py to return a + b"
    code, plan_text, _client = _run_plan(
        tmp_path,
        {"calc.py": "def add(a, b):\n    return a - b\n"},
        task,
        [{"action": "done"}],
        ["No changes: calc.py is already correct."],
        max_tasks=3,
    )
    assert code == 1
    assert f"- [x] {task}" not in plan_text
    assert "- [!] Update calc.py" in plan_text
