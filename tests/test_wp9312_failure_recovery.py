"""WP-9312 (12A): 7-class failure taxonomy, bounded recovery, and verifier hardening."""
from __future__ import annotations

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.config import Config
from pedacito.edits import Result
from pedacito.loop import repair as loop_repair
from pedacito.loop.phases import repair as phase_repair
from pedacito.loop.phases import verify as phase_verify
from pedacito.loop.types import TaskResult
from pedacito.verify import Finding


def _ok(file: str = "app.py", before: str = "x = 1\n", after: str = "x = 2\n") -> Result:
    return Result(True, file, "edit applied", before=before, after=after)


def _fail(file: str = "other.py", message: str = "SEARCH block did not match") -> Result:
    return Result(False, file, message)


def _cfg(*, v2: bool = True) -> Config:
    cfg = Config()
    cfg.failure_recovery_v2 = v2
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.backup = False
    cfg.static_gate = False
    cfg.frontend_contracts = False
    cfg.interface_lock = False
    cfg.lang_gates = False
    return cfg


# ---------------------------------------------------------------------------
# 1. 7-class failure taxonomy & independent controls
# ---------------------------------------------------------------------------

def test_canonical_seven_classes_and_bounded_actions_exposed_on_both_modules():
    expected_classes = (
        "invalid_edit_format",
        "missing_evidence",
        "wrong_assumption",
        "implementation_failure",
        "pre_existing_failure",
        "environment_fault",
        "model_limitation",
    )
    assert loop_repair.FAILURE_CLASSES == expected_classes
    assert phase_repair.FAILURE_CLASSES == expected_classes
    assert loop_repair.FailureClassification is phase_repair.FailureClassification
    assert callable(phase_repair.classify_failure_v2)
    assert callable(loop_repair.classify_failure_v2)


def test_branch_1_invalid_edit_format_re_read_and_narrow():
    # Malformed / non-matching edit block -> re_read (never blind retry), preserves partial
    cls_reread = loop_repair.classify_failure_v2(
        edit_errors=[_ok("a.py"), _fail("b.py", "SEARCH block did not match in b.py")]
    )
    assert cls_reread.failure_class == "invalid_edit_format"
    assert cls_reread.bounded_action == "re_read"
    assert cls_reread.preserve_partial is True
    assert cls_reread.external_edits_safe is True

    # Stale preimage -> re_read (protects external edits on disk)
    cls_stale = loop_repair.classify_failure_v2(
        edit_errors=[_fail("b.py", "stale preimage: b.py changed on disk since it was read")]
    )
    assert cls_stale.failure_class == "invalid_edit_format"
    assert cls_stale.bounded_action == "re_read"
    assert cls_stale.preserve_partial is True
    assert cls_stale.external_edits_safe is True

    # Ambiguous match -> narrow
    cls_narrow = loop_repair.classify_failure_v2(
        edit_errors=[_fail("b.py", "ambiguous: multiple matches for SEARCH block")]
    )
    assert cls_narrow.failure_class == "invalid_edit_format"
    assert cls_narrow.bounded_action == "narrow"
    assert cls_narrow.preserve_partial is True
    assert cls_narrow.external_edits_safe is True


def test_branch_2_missing_evidence_re_read():
    cls = loop_repair.classify_failure_v2(
        findings=[Finding("unread", "error", "pkg/core.py", "edited without reading lines 10-40")]
    )
    assert cls.failure_class == "missing_evidence"
    assert cls.bounded_action == "re_read"
    assert cls.preserve_partial is True
    assert cls.external_edits_safe is True
    assert cls.reason


def test_branch_3_wrong_assumption_reproduce_and_change_strategy():
    cls_strategy = loop_repair.classify_failure_v2(
        findings=[Finding("contract", "error", "pkg/api.py", "arity mismatch calling discount()")]
    )
    assert cls_strategy.failure_class == "wrong_assumption"
    assert cls_strategy.bounded_action == "change_strategy"
    assert cls_strategy.preserve_partial is False
    assert cls_strategy.external_edits_safe is True

    cls_repro = loop_repair.classify_failure_v2(
        findings=[Finding("wrong_assumption", "error", "app.py", "unreproduced assumption; changed on rerun")]
    )
    assert cls_repro.failure_class == "wrong_assumption"
    assert cls_repro.bounded_action == "reproduce"
    assert cls_repro.preserve_partial is False
    assert cls_repro.external_edits_safe is True


def test_branch_4_implementation_failure_narrow():
    cls = loop_repair.classify_failure_v2(
        test_output="FAILED tests/test_calc.py::test_div - AssertionError: assert 2 == 3\n1 failed in 0.05s"
    )
    assert cls.failure_class == "implementation_failure"
    assert cls.bounded_action == "narrow"
    assert cls.preserve_partial is True
    assert cls.external_edits_safe is True


def test_branch_5_pre_existing_failure_preserve_and_reproduce_controls():
    baseline = "FAILED tests/test_old.py::test_legacy - assert 1 == 2\n1 failed in 0.05s"
    same_red = "FAILED tests/test_old.py::test_legacy - assert 1 == 2\n1 failed in 0.05s"
    cls_preserve = loop_repair.classify_failure_v2(
        test_output=same_red,
        baseline_failures=baseline,
    )
    assert cls_preserve.failure_class == "pre_existing_failure"
    assert cls_preserve.bounded_action == "preserve"
    assert cls_preserve.preserve_partial is True
    assert cls_preserve.external_edits_safe is True

    # Independent control: adding a NEW failure alongside baseline failure must NOT
    # be misclassified as pre_existing_failure.
    with_new = (
        "FAILED tests/test_old.py::test_legacy - assert 1 == 2\n"
        "FAILED tests/test_new.py::test_regression - assert 5 == 6\n"
        "2 failed in 0.05s"
    )
    cls_new = loop_repair.classify_failure_v2(
        test_output=with_new,
        baseline_failures=baseline,
    )
    assert cls_new.failure_class == "implementation_failure"
    assert cls_new.bounded_action == "narrow"

    # Suspected pre-existing without parsed node ids -> reproduce
    cls_repro = phase_repair.classify_failure_v2(
        findings=[Finding("tests", "warn", "", "failure appears pre-existing and predates task")],
        baseline_failures=["unparsed baseline record"],
    )
    assert cls_repro.failure_class == "pre_existing_failure"
    assert cls_repro.bounded_action == "reproduce"
    assert cls_repro.preserve_partial is True


def test_branch_6_environment_fault_ask_and_restore():
    cls_ask = loop_repair.classify_failure_v2(
        env_error="pytest: command not found"
    )
    assert cls_ask.failure_class == "environment_fault"
    assert cls_ask.bounded_action == "ask"
    assert cls_ask.preserve_partial is True
    assert cls_ask.external_edits_safe is True

    cls_restore = loop_repair.classify_failure_v2(
        env_error="I/O error during partial write; disk corrupt, restore required"
    )
    assert cls_restore.failure_class == "environment_fault"
    assert cls_restore.bounded_action == "restore"
    assert cls_restore.preserve_partial is False
    assert cls_restore.external_edits_safe is False

    # Independent control: a real test node failing with ImportError/ModuleNotFoundError
    # stays implementation_failure/wrong_assumption, while runner missing dependency is env fault.
    cls_runner_dep = loop_repair.classify_failure_v2(
        test_output="ModuleNotFoundError: No module named 'nonexistent_runner_dep'"
    )
    assert cls_runner_dep.failure_class == "environment_fault"
    cls_test_node = loop_repair.classify_failure_v2(
        test_output="FAILED tests/test_x.py::test_y - AssertionError: bad output\n1 failed in 0.05s"
    )
    assert cls_test_node.failure_class == "implementation_failure"


def test_branch_7_model_limitation_change_strategy_and_ask():
    cls_ctx = loop_repair.classify_failure_v2(
        findings=[Finding("context_overflow", "error", "", "prompt exceeded maximum context length")]
    )
    assert cls_ctx.failure_class == "model_limitation"
    assert cls_ctx.bounded_action == "change_strategy"
    assert cls_ctx.preserve_partial is True
    assert cls_ctx.external_edits_safe is True

    cls_cap = loop_repair.classify_failure_v2(
        findings=[Finding("budget_hit", "error", "", "max_task_completion_tokens reached; escalation_suggested")]
    )
    assert cls_cap.failure_class == "model_limitation"
    assert cls_cap.bounded_action == "ask"
    assert cls_cap.preserve_partial is True
    assert cls_cap.external_edits_safe is True


# ---------------------------------------------------------------------------
# 2. v0.9.2 flag-off compatibility & v2 partial/external edit preservation
# ---------------------------------------------------------------------------

def test_flag_off_preserves_v092_repair_behavior(tmp_path):
    """N0-C5: With cfg.failure_recovery_v2=False (default), v0.9.2 behavior is unchanged."""
    assert Config().failure_recovery_v2 is False
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")

    captured_prompts: list[str] = []

    class FakeAgent:
        cfg = _cfg(v2=False)
        index = types.SimpleNamespace(root=tmp_path)

        def _task_budget_exceeded(self, _label):
            return False

        def _repair_source(self, _failures, _prev=""):
            return "FILE: a.py\n    1| x = 1"

        def _failed_block_texts(self, _reply, _failures):
            return ""

        def _role_client(self, _role):
            return object()

        def _answer_sys(self, _task):
            return "SYS"

        def _record_failed_hypothesis(self, *_a):
            pass

        def _format_hypothesis_ledger(self):
            return ""

        def _auto_rehydrate(self, _findings):
            return ""

        def _rehydration_rounds_left(self):
            return 0

        def _chat_at(self, *_a, **_k):
            return ""

        def _chat_needs(self, _fn, msgs):
            captured_prompts.append(msgs[-1]["content"])
            return "--- FILE: a.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE\n"

        def _collapse_repair_turns(self, *_a, **_k):
            pass

        def _arm_repair_test_lock(self, *_a, **_k):
            pass

    agent = FakeAgent()
    # Even with an infra/env finding, v0.9.2 does not short-circuit or inject BOUNDED RECOVERY
    out = loop_repair.repair_from_findings(
        agent, "fix a.py", "old", [Finding("infra", "error", "a.py", "command not found")], []
    )
    assert out
    assert len(captured_prompts) == 1
    assert "BOUNDED RECOVERY" not in captured_prompts[0]


def test_flag_on_repair_from_findings_uses_bounded_guidance_and_fails_closed(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    captured_prompts: list[str] = []
    emitted: list[tuple[str, dict]] = []

    class FakeAgent:
        cfg = _cfg(v2=True)
        index = types.SimpleNamespace(root=tmp_path)

        def _emit(self, name, **kw):
            emitted.append((name, kw))

        def _task_budget_exceeded(self, _label):
            return False

        def _repair_source(self, _failures, _prev=""):
            return "FILE: a.py\n    1| x = 1"

        def _failed_block_texts(self, _reply, _failures):
            return ""

        def _role_client(self, _role):
            return object()

        def _answer_sys(self, _task):
            return "SYS"

        def _record_failed_hypothesis(self, *_a):
            pass

        def _format_hypothesis_ledger(self):
            return ""

        def _auto_rehydrate(self, _findings):
            return ""

        def _rehydration_rounds_left(self):
            return 0

        def _chat_at(self, *_a, **_k):
            return ""

        def _chat_needs(self, _fn, msgs):
            captured_prompts.append(msgs[-1]["content"])
            return "--- FILE: a.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE\n"

        def _collapse_repair_turns(self, *_a, **_k):
            pass

        def _arm_repair_test_lock(self, *_a, **_k):
            pass

    agent = FakeAgent()
    # Environment fault fails closed without calling the model
    out_env = loop_repair.repair_from_findings(
        agent, "fix a.py", "old", [Finding("infra", "error", "", "pytest: command not found")], []
    )
    assert out_env == ""
    assert captured_prompts == []
    assert emitted[-1][0] == "failure_classified"
    assert emitted[-1][1]["failure_class"] == "environment_fault"

    # Implementation failure injects BOUNDED RECOVERY (narrow)
    out_impl = loop_repair.repair_from_findings(
        agent, "fix a.py", "old", [Finding("syntax", "error", "a.py", "ast.parse error")], []
    )
    assert out_impl
    assert len(captured_prompts) == 1
    assert "BOUNDED RECOVERY (implementation_failure -> narrow)" in captured_prompts[0]


def test_post_edit_v2_preserves_partial_progress_and_isolates_baseline_and_env(
    tmp_path, monkeypatch
):
    from pedacito import events as events_mod, loop

    cfg = _cfg(v2=True)
    cfg.verify_tests = True
    cfg.allow_shell = True
    cfg.repair_rounds = 2

    emitted_events: list[tuple[str, dict]] = []

    class FakeLog:
        def emit(self, kind, **fields):
            emitted_events.append((kind, fields))

    monkeypatch.setattr(events_mod, "get", lambda *_a, **_k: FakeLog())

    repair_calls = []

    class FakeAgent:
        def _repair_from_findings(self, task, reply, errors, results):
            repair_calls.append(list(errors))
            return ""

        def _apply_once(self, reply, dry_run, backup_dir=None):
            return []

    # 1. Pre-existing baseline failure isolates & preserves partial valid edits
    baseline_out = "FAILED tests/test_old.py::test_old - assert 1 == 2\n1 failed in 0.05s"
    monkeypatch.setattr(loop, "_run_tests", lambda *_a, **_k: (False, baseline_out, "pytest -q"))
    partial = [_ok("a.py", "x = 1\n", "x = 2\n"), _fail("b.py", "SEARCH block did not match")]
    res1, _rep1, tests_ok1, preexisting1 = loop._post_edit_tests(
        tmp_path, cfg, FakeAgent(), types.SimpleNamespace(root=tmp_path),
        "update a.py", partial, "reply", None, (False, baseline_out, "pytest -q"), ["a.py"]
    )
    assert tests_ok1 is False
    assert preexisting1 is True
    assert repair_calls == []
    assert res1[0].ok is True and res1[0].file == "a.py"
    fc_events = [f for k, f in emitted_events if k == "failure_classified"]
    assert fc_events
    assert fc_events[-1]["failure_class"] == "pre_existing_failure"
    assert fc_events[-1]["bounded_action"] == "preserve"

    # 2. Environment fault fails closed without calling repair & preserves partial valid edits
    monkeypatch.setattr(
        loop, "_run_tests",
        lambda *_a, **_k: (False, "bash: pytest: command not found", "pytest -q"),
    )
    res2, _rep2, tests_ok2, preexisting2 = loop._post_edit_tests(
        tmp_path, cfg, FakeAgent(), types.SimpleNamespace(root=tmp_path),
        "update a.py", [_ok("a.py", "x = 1\n", "x = 2\n")], "reply", None, None, ["a.py"]
    )
    assert tests_ok2 is False
    assert preexisting2 is False
    assert repair_calls == []
    assert cfg._tests_infra_kind in ("missing_dependency", "infra")
    assert res2[0].ok is True
    fc_events_2 = [f for k, f in emitted_events if k == "failure_classified"]
    assert fc_events_2[-1]["failure_class"] == "environment_fault"


def test_gate_and_repair_from_findings_ignore_stale_prior_batch_edit_errors(
    tmp_path, monkeypatch
):
    from pedacito import events as events_mod, loop

    cfg = _cfg(v2=True)
    cfg.static_gate = True
    cfg.repair_rounds = 1

    emitted_events: list[tuple[str, dict]] = []

    class FakeLog:
        def emit(self, kind, **fields):
            emitted_events.append((kind, fields))

    monkeypatch.setattr(events_mod, "get", lambda *_a, **_k: FakeLog())
    monkeypatch.setattr(
        loop,
        "_new_static_errors",
        lambda *_a, **_k: ["app.py:1: undefined name 'missing_sym'"],
    )

    captured_prompts: list[str] = []

    class FakeAgent:
        def __init__(self):
            self.cfg = cfg
            self.index = types.SimpleNamespace(root=tmp_path)

        def _emit(self, name, **kw):
            emitted_events.append((name, kw))

        def _task_budget_exceeded(self, _label):
            return False

        def _repair_source(self, _failures, _prev=""):
            return ""

        def _failed_block_texts(self, _reply, _failures):
            return ""

        def _role_client(self, _role):
            return object()

        def _answer_sys(self, _task):
            return "SYS"

        def _record_failed_hypothesis(self, *_a):
            pass

        def _format_hypothesis_ledger(self):
            return ""

        def _auto_rehydrate(self, _findings):
            return ""

        def _rehydration_rounds_left(self):
            return 0

        def _chat_needs(self, _fn, msgs):
            captured_prompts.append(msgs[-1]["content"])
            return ""

        def _repair_from_findings(self, task, reply, errors, results, findings=None, *, test_lock=True):
            return loop_repair.repair_from_findings(
                self, task, reply, errors, results, findings=findings, test_lock=test_lock
            )

    stale_results = [_ok("app.py"), _fail("stale.py", "SEARCH block did not match")]
    loop._post_edit_tests(
        tmp_path, cfg, FakeAgent(), types.SimpleNamespace(root=tmp_path),
        "fix app.py", stale_results, "reply", None, None, ["app.py"],
    )
    fc_events = [f for k, f in emitted_events if k == "failure_classified"]
    assert len(fc_events) >= 2
    assert all(ev["failure_class"] == "implementation_failure" for ev in fc_events)
    assert all(ev["bounded_action"] == "narrow" for ev in fc_events)
    assert captured_prompts and "BOUNDED RECOVERY (implementation_failure -> narrow)" in captured_prompts[0]


def test_post_edit_v2_protects_external_edits_during_frontend_rollback(tmp_path, monkeypatch):
    from pedacito import loop, verify

    cfg = _cfg(v2=True)
    cfg.frontend_contracts = True
    cfg.repair_rounds = 0

    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    (backup_dir / "ext.js").write_text("original();\n", encoding="utf-8")
    (backup_dir / "owned.js").write_text("owned_original();\n", encoding="utf-8")

    # ext.js was edited externally AFTER our recorded `Result.after` ("agent_write();\n")
    (tmp_path / "ext.js").write_text("external_user_edit();\n", encoding="utf-8")
    # owned.js still holds our recorded `Result.after`
    (tmp_path / "owned.js").write_text("broken_agent_write();\n", encoding="utf-8")

    monkeypatch.setattr(
        loop, "_new_frontend_errors",
        lambda *_a, **_k: ["FrontendContractError in owned.js:1: missing #app"],
    )
    monkeypatch.setattr(verify, "creation_aware_frontend_errors", lambda _r, fe, **_k: (fe, []))

    class FakeAgent:
        def _repair_from_findings(self, *_a):
            return ""

        def _apply_once(self, *_a):
            return []

    results = [
        _ok("ext.js", "original();\n", "agent_write();\n"),
        _ok("owned.js", "owned_original();\n", "broken_agent_write();\n"),
    ]
    idx = types.SimpleNamespace(root=tmp_path)
    loop._post_edit_tests(
        tmp_path, cfg, FakeAgent(), idx, "update ui", results, "reply",
        backup_dir, None, ["ext.js", "owned.js"],
    )

    # External edit on disk was NOT overwritten; owned broken edit WAS rolled back
    assert (tmp_path / "ext.js").read_text(encoding="utf-8") == "external_user_edit();\n"
    assert (tmp_path / "owned.js").read_text(encoding="utf-8") == "owned_original();\n"


def test_post_edit_v2_rollback_frontend_fails_closed_on_read_error_and_untracked_backup_diff(
    tmp_path, monkeypatch
):
    from pedacito import fileio, loop, verify

    cfg = _cfg(v2=True)
    cfg.frontend_contracts = True
    cfg.repair_rounds = 0

    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    (backup_dir / "unreadable.js").write_text("orig_unreadable();\n", encoding="utf-8")
    (backup_dir / "untracked_ext.js").write_text("orig_untracked();\n", encoding="utf-8")
    (backup_dir / "owned.js").write_text("owned_original();\n", encoding="utf-8")

    (tmp_path / "unreadable.js").write_text("externally_changed_unreadable();\n", encoding="utf-8")
    (tmp_path / "untracked_ext.js").write_text("external_change_without_result();\n", encoding="utf-8")
    (tmp_path / "owned.js").write_text("broken_agent_write();\n", encoding="utf-8")

    orig_read = fileio.read

    def faulty_read(path, *a, **kw):
        if Path(path).name == "unreadable.js":
            raise OSError("simulated disk read error")
        return orig_read(path, *a, **kw)

    monkeypatch.setattr(fileio, "read", faulty_read)
    monkeypatch.setattr(
        loop, "_new_frontend_errors",
        lambda *_a, **_k: ["FrontendContractError in owned.js:1: missing #app"],
    )
    monkeypatch.setattr(verify, "creation_aware_frontend_errors", lambda _r, fe, **_k: (fe, []))

    class FakeAgent:
        def _repair_from_findings(self, *_a):
            return ""

        def _apply_once(self, *_a):
            return []

    results = [
        _ok("unreadable.js", "orig_unreadable();\n", "agent_write();\n"),
        _ok("owned.js", "owned_original();\n", "broken_agent_write();\n"),
    ]
    idx = types.SimpleNamespace(root=tmp_path)
    loop._post_edit_tests(
        tmp_path, cfg, FakeAgent(), idx, "update ui", results, "reply",
        backup_dir, None, ["unreadable.js", "owned.js"],
    )

    # Read error failed closed (file untouched); untracked backup diff failed closed; owned rolled back
    assert (tmp_path / "unreadable.js").read_text(encoding="utf-8") == "externally_changed_unreadable();\n"
    assert (tmp_path / "untracked_ext.js").read_text(encoding="utf-8") == "external_change_without_result();\n"
    assert (tmp_path / "owned.js").read_text(encoding="utf-8") == "owned_original();\n"


# ---------------------------------------------------------------------------
# 3. Independent verifier hardening (phases/verify.py)
# ---------------------------------------------------------------------------

def test_verifier_rejects_model_self_certification_without_independent_evidence():
    # Bare prose claims of passing/fixed without runner/live evidence -> rejected
    tr_bare = TaskResult([], "All tests pass and the bug is fixed.\nVERDICT: PASSED", True, [], None)
    miss = phase_verify._evidence_failure("Verify the tests pass", tr_bare)
    assert "self-certification rejected" in miss

    # Read-only steps are NOT runner evidence
    tr_reads = TaskResult(
        [], "The issue is fixed; all tests pass.", True, [], None,
        steps=["1. read app.py L1-20  (Inspect fix.)"],
    )
    assert phase_verify.is_self_certification(tr_reads.reply, tr=tr_reads) is True
    assert "self-certification rejected" in phase_verify._evidence_failure(
        "Verify the fix works", tr_reads
    )

    # Browser-only step does NOT certify "all tests pass" without runner evidence
    tr_browser = TaskResult(
        [], "All tests pass.\nVERDICT: PASSED", True, [], None,
        steps=["1. browser http://localhost:8000/  (Open page.)"],
        live_ok=True, live_kinds=("browser",),
    )
    assert "self-certification rejected" in phase_verify._evidence_failure(
        "Verify all tests pass", tr_browser
    )

    # Contradicted by independent runner (tests_ok=False) -> rejected
    tr_red = TaskResult(
        [], "All tests pass.\nVERDICT: PASSED", True, [], None,
        steps=["1. run_test pytest -q  (Run suite.)"],
        live_ok=True, tests_ok=False,
    )
    assert "independent test runner failed" in phase_verify._evidence_failure(
        "Verify all tests pass", tr_red
    )

    # Independent runner evidence confirms pass -> accepted
    tr_green = TaskResult(
        [], "All tests pass.\nVERDICT: PASSED", True, [], None,
        steps=["1. run_test pytest -q  (Run suite.)"],
        live_ok=True, tests_ok=True,
    )
    assert phase_verify.detect_self_certification(tr_green.reply, tr=tr_green) == ""
    assert phase_verify._evidence_failure("Verify all tests pass", tr_green) == ""


def test_verifier_detects_skipped_runner_failure_and_baseline_distinctly():
    # 1. Skipped checks (collected 0 items / all skipped / exit 5 / tests not run)
    v_zero = phase_verify.classify_check_outcome("collected 0 items\nno tests ran", returncode=5)
    assert v_zero.status == "skipped"
    assert v_zero.skipped is True
    assert v_zero.verified is False
    assert v_zero.runner_failed is False
    assert v_zero.baseline_only is False

    v_skip_only = phase_verify.classify_check_outcome("3 skipped in 0.02s", returncode=0)
    assert v_skip_only.status == "skipped"
    assert v_skip_only.skipped is True
    assert v_skip_only.verified is False

    # Self-certification over skipped checks is rejected
    v_self_skip = phase_verify.classify_check_outcome(
        "3 skipped in 0.02s", returncode=0, reply="All tests pass!"
    )
    assert v_self_skip.status == "self_certification_rejected"
    assert v_self_skip.self_certified is True
    assert v_self_skip.skipped is True
    assert v_self_skip.verified is False

    # Control: real passes alongside skipped individual tests ARE a valid pass
    v_pass_with_skip = phase_verify.classify_check_outcome("4 passed, 1 skipped in 0.10s", returncode=0)
    assert v_pass_with_skip.status == "passed"
    assert v_pass_with_skip.verified is True

    # 2. Runner failures (missing binary, non-zero exit without verdicts, timeout)
    v_missing = phase_verify.classify_check_outcome("bash: pytest: command not found", returncode=127)
    assert v_missing.status == "runner_error"
    assert v_missing.runner_failed is True
    assert v_missing.skipped is False
    assert v_missing.verified is False

    v_nonzero_empty = phase_verify.classify_check_outcome("", returncode=2)
    assert v_nonzero_empty.status == "runner_error"
    assert v_nonzero_empty.runner_failed is True
    assert v_nonzero_empty.verified is False

    # 3. Baseline failures vs new failures
    base = "FAILED tests/test_a.py::test_old - assert 1 == 2\n1 failed in 0.05s"
    v_base = phase_verify.classify_check_outcome(
        base, returncode=1, baseline_failures=base
    )
    assert v_base.status == "baseline_failure"
    assert v_base.baseline_only is True
    assert v_base.runner_failed is False
    assert v_base.skipped is False
    assert v_base.verified is False

    v_new_fail = phase_verify.classify_check_outcome(
        "FAILED tests/test_a.py::test_old - assert 1 == 2\n"
        "FAILED tests/test_b.py::test_new - assert 3 == 4\n2 failed in 0.05s",
        returncode=1,
        baseline_failures=base,
    )
    assert v_new_fail.status == "failed"
    assert v_new_fail.baseline_only is False
    assert v_new_fail.verified is False


def test_post_edit_v2_repairs_target_test_that_failed_at_baseline(tmp_path, monkeypatch):
    """BLOCKER-3 regression: on a bug-fix task where the task's own target test
    failed at baseline, failure_recovery_v2 must NOT dismiss it as
    pre_existing_failure and break out of repair early."""
    from pedacito import events as events_mod, loop

    (tmp_path / "pricing.py").write_text("def bulk_discount(q):\n    return 10 if q > 10 else 0\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_pricing.py").write_text(
        "from pricing import bulk_discount\n\n"
        "def test_bulk_discount_threshold():\n"
        "    assert bulk_discount(10) == 10\n",
        encoding="utf-8",
    )

    cfg = _cfg(v2=True)
    cfg.verify_tests = True
    cfg.allow_shell = True
    cfg.repair_rounds = 1

    emitted_events: list[tuple[str, dict]] = []

    class FakeLog:
        def emit(self, kind, **fields):
            emitted_events.append((kind, fields))

    monkeypatch.setattr(events_mod, "get", lambda *_a, **_k: FakeLog())

    target_fail_out = (
        "FAILED tests/test_pricing.py::test_bulk_discount_threshold - assert 0 == 10\n"
        "1 failed in 0.05s"
    )
    unrelated_fail_out = (
        "FAILED tests/test_unrelated.py::test_legacy - assert 1 == 2\n"
        "1 failed in 0.05s"
    )
    both_fail_out = (
        "FAILED tests/test_pricing.py::test_bulk_discount_threshold - assert 0 == 10\n"
        "FAILED tests/test_unrelated.py::test_legacy - assert 1 == 2\n"
        "2 failed in 0.05s"
    )

    # Case 1: Target test fails at baseline and still fails after initial edit ->
    # MUST enter repair (NOT classify as pre_existing_failure) and turn green.
    runs = [(False, target_fail_out, "pytest -q"), (True, "1 passed in 0.05s", "pytest -q")]
    monkeypatch.setattr(loop, "_run_tests", lambda *_a, **_k: runs.pop(0))

    repair_calls = []

    class FakeAgent:
        def _repair_from_findings(self, task, reply, errors, results):
            repair_calls.append([e.message for e in errors])
            return "--- FILE: pricing.py\n<<<<<<< SEARCH\n    return 10 if q > 10 else 0\n=======\n    return 10 if q >= 10 else 0\n>>>>>>> REPLACE\n"

        def _apply_once(self, reply, dry_run, backup_dir=None):
            return [_ok("pricing.py", "    return 10 if q > 10 else 0\n", "    return 10 if q >= 10 else 0\n")]

    res, _rep, tests_ok, preexisting = loop._post_edit_tests(
        tmp_path, cfg, FakeAgent(), types.SimpleNamespace(root=tmp_path),
        "Fix bulk_discount in pricing.py so tests/test_pricing.py passes",
        [_ok("pricing.py", "x", "y")], "reply", None,
        (False, target_fail_out, "pytest -q"), ["pricing.py"],
    )
    assert tests_ok is True
    assert preexisting is False
    assert len(repair_calls) == 1
    assert "tests/test_pricing.py::test_bulk_discount_threshold" in repair_calls[0][0]
    fc_events = [f for k, f in emitted_events if k == "failure_classified"]
    assert fc_events[-1]["failure_class"] == "implementation_failure"
    assert fc_events[-1]["bounded_action"] == "narrow"

    # Case 2: Both target test and unrelated test fail at baseline; after initial
    # edit target still fails -> repairs; once target passes and only unrelated
    # baseline failure remains -> isolates as pre_existing_failure.
    emitted_events.clear()
    repair_calls2 = []

    class FakeAgent2:
        def _repair_from_findings(self, task, reply, errors, results):
            repair_calls2.append([e.message for e in errors])
            return "--- FILE: pricing.py\n<<<<<<< SEARCH\n    return 10 if q > 10 else 0\n=======\n    return 10 if q >= 10 else 0\n>>>>>>> REPLACE\n"

        def _apply_once(self, reply, dry_run, backup_dir=None):
            return [_ok("pricing.py", "a", "b")]

    runs2 = [(False, both_fail_out, "pytest -q"), (False, unrelated_fail_out, "pytest -q")]
    monkeypatch.setattr(loop, "_run_tests", lambda *_a, **_k: runs2.pop(0))

    _res2, _rep2, tests_ok2, preexisting2 = loop._post_edit_tests(
        tmp_path, cfg, FakeAgent2(), types.SimpleNamespace(root=tmp_path),
        "Fix bulk_discount in pricing.py",
        [_ok("pricing.py", "x", "y")], "reply", None,
        (False, both_fail_out, "pytest -q"), ["pricing.py"],
    )
    assert len(repair_calls2) == 1
    assert "tests/test_pricing.py::test_bulk_discount_threshold" in repair_calls2[0][0]
    assert tests_ok2 is False
    assert preexisting2 is True
    fc_events2 = [f for k, f in emitted_events if k == "failure_classified"]
    assert fc_events2[0]["failure_class"] == "implementation_failure"
    assert fc_events2[-1]["failure_class"] == "pre_existing_failure"
