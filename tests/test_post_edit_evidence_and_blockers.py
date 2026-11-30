"""Post-edit verification evidence and environment-blocker retirement tests."""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import loop
from pedacito.config import Config


def _cfg() -> Config:
    cfg = Config()
    cfg.log_sessions = False
    return cfg


def _ok():
    return types.SimpleNamespace(ok=True, file="app.py")


def _result(idx, *, reply="Applied the requested edit.", steps=(),
            live_ok=None, live_kinds=None):
    return loop.TaskResult(
        [_ok()], reply, True, ["app.py"], idx, steps=list(steps),
        live_ok=live_ok, live_kinds=live_kinds)


def test_post_edit_procedural_miss_retries_without_remediation(
        tmp_path, monkeypatch):
    plan = tmp_path / "PLAN.md"
    title = "Change the palette and verify the page in the browser"
    loop.write_plan(plan, "update the palette", [title])
    idx = types.SimpleNamespace(root=tmp_path)
    cfg = _cfg()
    cfg.allow_browser = True
    cfg.allow_shell = True
    calls = []
    blocker_checks = []
    original_blocker = loop._environment_blocker_reason

    def track_blocker(task, tr, settings=None):
        blocker_checks.append(task)
        return original_blocker(task, tr, settings)

    def fake_run_task(root, settings, client, agent, idx_, task, **kwargs):
        calls.append(task)
        return _result(idx_, reply="The edit landed, but I did not run or "
                                  "observe the page.")

    monkeypatch.setattr(loop, "_environment_blocker_reason", track_blocker)
    monkeypatch.setattr(loop, "run_task", fake_run_task)
    code = loop.run_loop(tmp_path, cfg, None, idx, plan, apply=True,
                         repair_rounds=2)

    assert code == 1
    assert len(calls) == 2
    assert len(blocker_checks) == 2  # procedural_rerun was used both times
    assert "RETRY" in calls[1]
    plan_text = plan.read_text(encoding="utf-8")
    assert loop._REMEDIATION_TITLE not in plan_text
    assert "- [!]" in plan_text


def test_disabled_visual_tools_retire_and_allow_following_task(
        tmp_path, monkeypatch):
    plan = tmp_path / "PLAN.md"
    title = "Run the game and verify the page renders in the browser"
    following = "Update the release note"
    loop.write_plan(plan, "goal", [title, following])
    idx = types.SimpleNamespace(root=tmp_path)
    cfg = _cfg()
    cfg.allow_shell = True
    cfg.allow_browser = False
    cfg.allow_screenshots = False
    calls = []
    events = []

    class EventRecorder:
        def emit(self, name, **payload):
            events.append((name, payload))

    monkeypatch.setattr(loop.events_mod, "get",
                        lambda *_args, **_kwargs: EventRecorder())

    def fake_investigate(root, settings, agent, idx_, task,
                         answer_system=None):
        return loop.TaskResult(
            [], "I could not observe the page.", True, [], idx_,
            steps=["1. read app.py L1-20  (Inspect the page setup.)"])

    def fake_run_task(root, settings, client, agent, idx_, task, **kwargs):
        calls.append(task)
        return _result(idx_)

    monkeypatch.setattr(loop, "run_investigation_task", fake_investigate)
    monkeypatch.setattr(loop, "run_task", fake_run_task)
    code = loop.run_loop(tmp_path, cfg, None, idx, plan, apply=True,
                         stop_on_fail=True, repair_rounds=3)

    assert code == 1
    assert len(calls) == 1 and calls[0].startswith(following)
    plan_text = plan.read_text(encoding="utf-8")
    assert "- [!] " + title in plan_text
    assert "- [x] " + following in plan_text
    assert loop._REMEDIATION_TITLE not in plan_text
    retired = [payload for name, payload in events
               if name == "verification_retired"]
    assert len(retired) == 1
    assert retired[0]["reason"] == "environment_blocker"
    assert len(retired[0]["detail"]) <= 120
    assert len(retired[0]["task"]) <= 120


@pytest.mark.parametrize("error", [
    "CreateProcessAsUserW failed (winerror 2)",
    "npm: command not found",
    "'node' is not recognized as an internal or external command",
    "Playwright error: Executable doesn't exist at "
    "C:\\browser-cache\\chromium.exe",
    "subprocess.Popen(['npm', 'start']) raised FileNotFoundError: "
    "[Errno 2] No such file or directory: 'npm'",
])
def test_missing_runtime_or_browser_retires_without_code_repair(
        tmp_path, monkeypatch, error):
    plan = tmp_path / "PLAN.md"
    title = "Change the page and verify the browser output"
    loop.write_plan(plan, "goal", [title])
    idx = types.SimpleNamespace(root=tmp_path)
    cfg = _cfg()
    cfg.allow_shell = True
    cfg.allow_browser = True
    calls = []

    def fake_run_task(root, settings, client, agent, idx_, task, **kwargs):
        calls.append(task)
        return _result(
            idx_, reply=f"VERDICT: FAILED\n{error}",
            steps=["1. browser http://localhost/ (Attempt observation.)"],
            live_ok=False, live_kinds=())

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    code = loop.run_loop(tmp_path, cfg, None, idx, plan, apply=True,
                         repair_rounds=2)

    assert code == 1
    assert len(calls) == 1
    plan_text = plan.read_text(encoding="utf-8")
    assert "- [!] " + title in plan_text
    assert loop._REMEDIATION_TITLE not in plan_text


def test_product_failure_with_live_evidence_still_gets_remediation(
        tmp_path, monkeypatch):
    plan = tmp_path / "PLAN.md"
    title = "Change the page and verify the browser output"
    loop.write_plan(plan, "goal", [title])
    idx = types.SimpleNamespace(root=tmp_path)
    cfg = _cfg()
    cfg.allow_shell = True
    cfg.allow_browser = True
    calls = []

    def fake_run_task(root, settings, client, agent, idx_, task, **kwargs):
        calls.append(task)
        if len(calls) == 1:
            return _result(
                idx_,
                reply="The browser shows the old color.\nVERDICT: FAILED: "
                      "expected #ff0000 but saw #000000.",
                steps=["1. run npm start (Start app.)",
                       "2. browser http://localhost/ (Observe page.)"],
                live_ok=True, live_kinds=("run", "browser"))
        if task.startswith(loop._REMEDIATION_TITLE):
            return _result(idx_)
        return _result(
            idx_, reply="The browser shows #ff0000.\nVERDICT: PASSED",
            steps=["1. run npm start (Start app.)",
                   "2. browser http://localhost/ (Observe page.)"],
            live_ok=True, live_kinds=("run", "browser"))

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    code = loop.run_loop(tmp_path, cfg, None, idx, plan, apply=True,
                         repair_rounds=1)

    assert code == 0
    assert len(calls) == 3
    assert calls[1].startswith(loop._REMEDIATION_TITLE)
    assert loop._REMEDIATION_TITLE in plan.read_text(encoding="utf-8")


def test_procedural_retry_note_never_promises_disabled_visual_tools():
    cfg = _cfg()
    cfg.allow_shell = True
    cfg.allow_browser = False
    cfg.allow_screenshots = False

    note = loop._build_procedural_retry_note(drove=False, cfg=cfg)

    assert "`browser`" not in note
    assert "`screenshot`" not in note
    assert "RETRY" in note


def test_environment_blocker_does_not_treat_app_data_file_error_as_tooling():
    tr = loop.TaskResult(
        [], "VERDICT: FAILED\nA unit test raised FileNotFoundError while "
        "asserting that the generated app data file exists.", True, [], None,
        steps=["1. run python -m pytest (Run the unit tests.)"],
        live_ok=True)

    assert loop._environment_blocker_reason(
        "Run the tests and verify the output", tr) == ""


def test_environment_blocker_reports_exact_capability_mismatch():
    title = "Run the game and verify the page in the browser"
    tr = loop.TaskResult([], "No live evidence was gathered.", True, [], None)
    cfg = types.SimpleNamespace(
        allow_shell=True, allow_browser=False, allow_screenshots=False)

    assert loop._environment_blocker_reason(title, tr, cfg) == (
        "disabled visual tools (allow_browser and allow_screenshots are off)")

    cfg.allow_shell = False
    assert loop._environment_blocker_reason(title, tr, cfg) == (
        "disabled visual tools (allow_browser and allow_screenshots are off)")
    cfg.allow_browser = True
    cfg.allow_screenshots = True
    assert loop._environment_blocker_reason(
        "Run the game and verify it starts", tr,
        types.SimpleNamespace(allow_shell=False, allow_browser=False,
                              allow_screenshots=False)) == (
            "disabled live execution tools (allow_shell, allow_browser, "
            "and allow_screenshots are off)")
