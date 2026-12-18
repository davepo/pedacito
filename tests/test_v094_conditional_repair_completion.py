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


# ---------------------------------------------------------------------------
# 4. R05-n8toreky regression: wrapped ORIGINAL USER GOAL / CURRENT TASK steps
# ---------------------------------------------------------------------------

_R05_GOAL = (
    "Create palindrome.py defining is_palindrome(text: str) -> bool that "
    "ignores case and non-alphanumeric characters. Create test_palindrome.py "
    "with pytest tests for 'racecar' (True), 'hello' (False), and "
    "'A man, a plan, a canal: Panama' (True). Run the tests with run_test "
    "and fix any failures until all tests pass."
)


def _wrap_plan_step(goal: str, current: str, extra: str = "") -> str:
    body = (
        "ORIGINAL USER GOAL (background -- the CURRENT TASK below is the step "
        "to do now; every constraint in the goal still binds it):\n"
        f"{goal}\n\nCURRENT TASK\n{current}"
    )
    if extra:
        body += "\n\n" + extra
    return body


def test_wrapped_goal_step_credits_conditional_repair_and_keeps_non_repair_strict(
        tmp_path, monkeypatch):
    """Background goal text must not turn non-repair steps into conditional
    repairs, and wrapped conditional-repair steps must match `tracker.task`
    (which gather constructs from `clean_task_for_coverage(task)`)."""
    step1 = _wrap_plan_step(
        _R05_GOAL,
        "Create palindrome.py defining is_palindrome(text: str) -> bool that "
        "ignores case and non-alphanumeric characters",
    )
    step2 = _wrap_plan_step(
        _R05_GOAL,
        "Create test_palindrome.py with pytest tests for 'racecar' (True), "
        "'hello' (False), and 'A man, a plan, a canal: Panama' (True) "
        "Run the tests with run_test",
    )
    step3 = _wrap_plan_step(
        _R05_GOAL,
        "fix any failures until all tests pass",
        extra=(
            "CONTEXT FROM PRIOR INVESTIGATION\n\n"
            "### Create palindrome.py\nFILES CHANGED:\n- palindrome.py\n"
        ),
    )
    assert not phases_verify._is_conditional_repair_task(step1)
    assert not phases_verify._is_conditional_repair_task(step2)
    assert phases_verify._is_conditional_repair_task(step3)

    from pedacito import events as events_mod

    root, idx, cfg = _project(
        tmp_path / "wrapped_step",
        {"palindrome.py": PALINDROME, "test_palindrome.py": PASSING_TESTS,
         "pytest.ini": "[pytest]\naddopts = --nonexistent-plugin\n"},
    )
    cfg.log_events = True
    captured: list[tuple[str, dict]] = []
    elog = events_mod.get(root, cfg)
    elog.listeners.append(lambda kind, fields: captured.append(
        (str(kind or ""), dict(fields or {}))))

    client = ScriptedClient(
        [{"action": "run_test", "target": "test_palindrome.py"},
         {"action": "read", "file": "test_palindrome.py", "start": 1, "end": 20},
         {"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
         {"action": "done"}],
        [NOOP],
    )
    agent = Agent(idx, client, cfg)
    tr = loop.run_task(root, cfg, client, agent, idx, step3, apply=True)

    assert tr.tests_ok is True
    assert tr.unaccepted == []
    assert agent.requirements.outstanding_obligations() == []
    statuses = [rec for kind, rec in captured if kind == "two_phase_status"]
    assert statuses, "expected two_phase_status event"
    assert statuses[-1]["status"] == "complete"
    assert statuses[-1]["ok"] is True
    assert statuses[-1]["outstanding_count"] == 0

    # Generic conditional phrasing whose mined clause has no specific terms
    # ("make all tests pass") also grounds cleanly on fresh green evidence.
    root2, idx2, cfg2 = _project(
        tmp_path / "generic_cond",
        {"palindrome.py": PALINDROME, "test_palindrome.py": PASSING_TESTS},
    )
    step_generic = _wrap_plan_step(_R05_GOAL, "make all tests pass")
    client2 = ScriptedClient(
        [{"action": "run_test"}, {"action": "done"}],
        [NOOP],
    )
    agent2 = Agent(idx2, client2, cfg2)
    tr2 = loop.run_task(root2, cfg2, client2, agent2, idx2, step_generic,
                        apply=True)
    assert tr2.tests_ok is True
    assert agent2.requirements.outstanding_obligations() == []


def test_r05_planned_ask_two_phase_exits_zero_with_complete_terminal_truth(
        tmp_path, monkeypatch, capsys):
    """End-to-end deterministic reproduction of R05-n8toreky: multi-step
    planned `pdc ask --execution-mode two_phase --apply` with invalid
    pytest.ini addopts, gather-phase writes, and final conditional repair
    step completes with exit 0 and `two_phase_status` complete."""
    from pedacito import cli, events as events_mod

    proj = tmp_path / "repo"
    proj.mkdir()
    (proj / "README.md").write_text("# Palindrome\n", encoding="utf-8")
    (proj / "pytest.ini").write_text(
        "[pytest]\naddopts = --nonexistent-plugin\n", encoding="utf-8")
    cfg_file = tmp_path / "user.toml"
    cfg_file.write_text(
        "vram_gb = 8\n"
        "auto_micro_calibrate = false\n"
        "refresh_summaries = 0\n"
        "log_sessions = false\n"
        "show_telemetry = false\n"
        "allow_shell = true\n"
        "allow_write = true\n"
        "incremental_edit_loop = false\n"
        "backup = false\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "stub-model"
    cfg.refresh_summaries = 0
    cfg.log_sessions = False
    cfg.show_telemetry = False
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False,
                          root=proj)

    steps = [
        # Step 1: create palindrome.py via gather write
        {"action": "write", "file": "palindrome.py", "content": PALINDROME},
        {"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
        {"action": "done"},
        # Step 2: create test_palindrome.py via gather write and run_test
        {"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
        {"action": "write", "file": "test_palindrome.py",
         "content": PASSING_TESTS},
        {"action": "run_test"},
        {"action": "read", "file": "test_palindrome.py", "start": 1, "end": 20},
        {"action": "done"},
        # Step 3: conditional repair ("fix any failures until all tests pass")
        {"action": "run_test", "target": "test_palindrome.py"},
        {"action": "read", "file": "test_palindrome.py", "start": 1, "end": 20},
        {"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
        {"action": "done"},
    ]
    replies = [
        "Created palindrome.py.",
        "Created test_palindrome.py and ran tests.",
        NOOP,
    ]

    class _CliStubClient:
        def __init__(self, run_cfg):
            self.cfg = run_cfg
            self.on_call = None
            self.on_start = None
            self.site = ""
            self.fewshot: list = []
            self.chars_per_token = 0.0
            self.truncated_field = ""
            self.stream_truncated = False
            self.step_truncated = False
            self.partial_text = ""
            self.actions = 0
            self.calls = 0
            self.stats = {
                "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "total_tokens": 0, "reasoning_tokens": 0,
                "cached_tokens": 0, "cache_write_tokens": 0,
                "seconds": 0.0, "cost": 0.0,
            }

        def check(self, warn: bool = True):
            return ""

        def warmup(self):
            return None

        def cancel(self):
            return None

        def chat_json(self, messages, schema, max_tokens=0, **kw):
            step = steps.pop(0) if steps else {"action": "done"}
            self.calls += 1
            return {"reasoning": "r", **step}

        def chat(self, messages, max_tokens=0, schema=None, stream=False, **kw):
            self.calls += 1
            return replies.pop(0) if len(replies) > 1 else replies[0]

    monkeypatch.setattr(cli, "LLMClient", _CliStubClient)
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)

    captured_events: list[dict] = []
    real_get = events_mod.get

    def _spy_get(r, c=None):
        log = real_get(r, c)
        if not getattr(log, "_r05_spied", False):
            log._r05_spied = True
            log.listeners.append(
                lambda kind, fields: captured_events.append(
                    {"kind": str(kind or ""), **dict(fields or {})}))
        return log

    monkeypatch.setattr(events_mod, "get", _spy_get)

    code = cli.main([
        "ask", str(proj), "--root", str(proj), "-t", _R05_GOAL,
        "--config", str(cfg_file), "--model", "stub-model",
        "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase", "--plan", "--apply",
        "--allow-write", "--allow-shell", "--no-review",
    ])
    _out, err = capsys.readouterr()
    assert code == 0, err
    assert "terminal result 'outstanding'" not in err
    assert "All tasks complete." in err
    assert (proj / "palindrome.py").is_file()
    assert (proj / "test_palindrome.py").is_file()

    statuses = [e for e in captured_events if e.get("kind") == "two_phase_status"]
    assert statuses, "expected two_phase_status events"
    assert statuses[-1]["status"] == "complete"
    assert statuses[-1]["ok"] is True
    assert statuses[-1]["outstanding_count"] == 0

    addopts_retries = [
        e for e in captured_events
        if e.get("kind") == "step" and e.get("action") == "run_test"
        and "automatically retried with `-o addopts=`" in str(e.get("preview", ""))
    ]
    assert addopts_retries, "expected addopts retry evidence in run_test steps"


def test_r05_planned_ask_conditional_repair_without_green_tests_still_fails(
        tmp_path, monkeypatch, capsys):
    """Negative control: if the final conditional repair step skips `run_test`
    and claims no changes in prose, the planned CLI run must still exit 1."""
    from pedacito import cli

    proj = tmp_path / "repo"
    proj.mkdir()
    (proj / "README.md").write_text("# Palindrome\n", encoding="utf-8")
    cfg_file = tmp_path / "user.toml"
    cfg_file.write_text(
        "vram_gb = 8\n"
        "auto_micro_calibrate = false\n"
        "refresh_summaries = 0\n"
        "log_sessions = false\n"
        "show_telemetry = false\n"
        "allow_shell = true\n"
        "allow_write = true\n"
        "incremental_edit_loop = false\n"
        "backup = false\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "stub-model"
    cfg.refresh_summaries = 0
    cfg.log_sessions = False
    cfg.show_telemetry = False
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False,
                          root=proj)

    steps = [
        # Step 1: create palindrome.py
        {"action": "write", "file": "palindrome.py", "content": PALINDROME},
        {"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
        {"action": "done"},
        # Step 2: create test_palindrome.py (no run_test)
        {"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
        {"action": "write", "file": "test_palindrome.py",
         "content": PASSING_TESTS},
        {"action": "read", "file": "test_palindrome.py", "start": 1, "end": 20},
        {"action": "done"},
        # Step 3 (attempt 1 & retry): reads only, never runs run_test
        {"action": "read", "file": "test_palindrome.py", "start": 1, "end": 20},
        {"action": "done"},
        {"action": "read", "file": "test_palindrome.py", "start": 1, "end": 20},
        {"action": "done"},
    ]
    replies = [
        "Created palindrome.py.",
        "Created test_palindrome.py.",
        NOOP,
        NOOP,
    ]

    class _CliStubClient:
        def __init__(self, run_cfg):
            self.cfg = run_cfg
            self.on_call = None
            self.on_start = None
            self.site = ""
            self.fewshot: list = []
            self.chars_per_token = 0.0
            self.truncated_field = ""
            self.stream_truncated = False
            self.step_truncated = False
            self.partial_text = ""
            self.actions = 0
            self.calls = 0
            self.stats = {
                "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "total_tokens": 0, "reasoning_tokens": 0,
                "cached_tokens": 0, "cache_write_tokens": 0,
                "seconds": 0.0, "cost": 0.0,
            }

        def check(self, warn: bool = True):
            return ""

        def warmup(self):
            return None

        def cancel(self):
            return None

        def chat_json(self, messages, schema, max_tokens=0, **kw):
            step = steps.pop(0) if steps else {"action": "done"}
            self.calls += 1
            return {"reasoning": "r", **step}

        def chat(self, messages, max_tokens=0, schema=None, stream=False, **kw):
            self.calls += 1
            return replies.pop(0) if len(replies) > 1 else replies[0]

    monkeypatch.setattr(cli, "LLMClient", _CliStubClient)
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)

    code = cli.main([
        "ask", str(proj), "--root", str(proj), "-t", _R05_GOAL,
        "--config", str(cfg_file), "--model", "stub-model",
        "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase", "--plan", "--apply",
        "--allow-write", "--allow-shell", "--no-review",
    ])
    _out, err = capsys.readouterr()
    assert code == 1, err
    assert "lacks fresh green test evidence" in err
