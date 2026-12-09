from __future__ import annotations

from types import SimpleNamespace

import pytest

from pedacito import loop
from pedacito.config import Config
from pedacito.llm import CancelledError, LLMError


@pytest.mark.parametrize("carried", [
    "CONTEXT FROM PRIOR INVESTIGATION\nThe previous attempt ran npm test "
    "and pytest and used a headless browser.",
    "### FAILED LIVE TEST:\n`pytest` failed; use a headless browser to "
    "investigate it.",
])
def test_carried_test_and_browser_prose_does_not_enable_checks(
        tmp_path, carried):
    cfg = Config()
    cfg.verify_tests = False
    cfg.verify_dom = False
    task = f"ORIGINAL USER GOAL: Improve the helper.\nCURRENT TASK: Fix it.\n\n{carried}"

    saved = loop._infer_task_checks(tmp_path, cfg, task)

    assert saved == {}
    assert cfg.verify_tests is False
    assert cfg.verify_dom is False


def test_evidence_addendum_does_not_enable_dom(tmp_path):
    cfg = Config()
    cfg.verify_tests = False
    cfg.verify_dom = False

    saved = loop._infer_task_checks(
        tmp_path, cfg, "ORIGINAL USER GOAL: Improve the helper.\n"
        "CURRENT TASK: Refactor it.\n\nEVIDENCE: use the browser tools.")

    assert saved == {}
    assert cfg.verify_dom is False


def test_strip_carried_context_uses_earliest_marker_and_normalizes_crlf():
    task = ("ORIGINAL USER GOAL: Update the helper.\r\n"
            "CURRENT TASK: Refactor it.\r\n\r\n"
            "### FAILED LIVE TEST:\r\npytest failed\r\n\r\n"
            "EVIDENCE: browser details")

    assert loop._strip_carried_context(task) == (
        "ORIGINAL USER GOAL: Update the helper.\nCURRENT TASK: Refactor it.")


def test_user_goal_and_current_task_can_name_checks(tmp_path):
    cfg = Config()
    cfg.allow_shell = False
    cfg.verify_tests = False
    cfg.verify_dom = False
    # WP-8104: verify_tests is auto-enabled only when a real test file exists
    # on disk (a prose mention of `pytest` is not a suite).
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_verification.py").write_text(
        "def test_x():\n    assert True\n", encoding="utf-8")
    task = ("ORIGINAL USER GOAL: Improve verification.\n"
            "CURRENT TASK: Run pytest and domcheck.")

    saved = loop._infer_task_checks(tmp_path, cfg, task)

    assert saved == {"verify_tests": False, "verify_dom": False}
    assert cfg.verify_tests is True
    assert cfg.verify_dom is True


def test_preexisting_check_flags_are_not_saved_or_changed(tmp_path):
    cfg = Config()
    cfg.verify_tests = True
    cfg.verify_dom = True

    saved = loop._infer_task_checks(
        tmp_path, cfg, "Run pytest and verify in the browser.")

    assert saved == {}
    assert cfg.verify_tests is True
    assert cfg.verify_dom is True


def _ladder_cfg():
    cfg = Config()
    cfg.verify_tests = False
    cfg.verify_dom = False
    cfg.auto_escalate = False
    return cfg


def _ladder_task():
    return "ORIGINAL USER GOAL: Improve checks.\nCURRENT TASK: Run pytest."


def test_run_ladder_restores_inferred_flags_after_normal_return(
        tmp_path, monkeypatch):
    cfg = _ladder_cfg()
    # WP-8104: verify_tests inference needs a real test file on disk.
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_checks.py").write_text(
        "def test_x():\n    assert True\n", encoding="utf-8")
    seen = []

    def fake_once(root, active_cfg, client, agent, idx, task, **kwargs):
        seen.append((active_cfg.verify_tests, active_cfg.verify_dom))
        return SimpleNamespace(results=[], applied=False, changed=[],
                               reply="done", idx=idx)

    monkeypatch.setattr(loop, "_run_task_once", fake_once)
    loop._run_ladder(tmp_path, cfg, object(), object(), None, _ladder_task())

    assert seen == [(True, False)]
    assert cfg.verify_tests is False
    assert cfg.verify_dom is False


@pytest.mark.parametrize("error", [
    LLMError("worker failed"),
    CancelledError("cancelled"),
])
def test_run_ladder_restores_inferred_flags_after_exception(
        tmp_path, monkeypatch, error):
    cfg = _ladder_cfg()

    def fake_once(*args, **kwargs):
        raise error

    monkeypatch.setattr(loop, "_run_task_once", fake_once)
    with pytest.raises(type(error)):
        loop._run_ladder(tmp_path, cfg, object(), object(), None,
                         _ladder_task())

    assert cfg.verify_tests is False
    assert cfg.verify_dom is False


def test_run_ladder_accepts_legacy_infer_returning_none(
        tmp_path, monkeypatch):
    cfg = _ladder_cfg()
    monkeypatch.setattr(loop, "_infer_task_checks", lambda *args: None)
    monkeypatch.setattr(
        loop, "_run_task_once",
        lambda root, active_cfg, client, agent, idx, task, **kwargs:
        SimpleNamespace(results=[], applied=False, changed=[], reply="done",
                        idx=idx))

    loop._run_ladder(tmp_path, cfg, object(), object(), None, _ladder_task())

    assert cfg.verify_tests is False
    assert cfg.verify_dom is False
