"""v0.5.2 dogfood Batch B: the complex-scaffold malformed-block flood, the
green-ratchet exit-5 lie, and the placeholder README left by a failed docs
step (PEDACITO_BUG_REPORT.md, qwopus3.5-9B local profile).

BUG-002  loop/answer: a degenerate reply started 1,965 incomplete REPLACE
         blocks; each became its own failed Result and the repair prompt
         echoed every one. Malformed reports are deduplicated, a flood
         collapses into ONE diagnostic naming the count, and the repair loop
         aborts re-anchoring on it. Ordinary repair feedback stays capped.
BUG-003  ratchet / loop/verify / orchestrator / scaffold: pytest exit 5
         ("no tests ran") is never a green pass when test files exist -- a
         rollback that restores a test file to a one-line stub is named, and
         the empty test files are reported as RED / unverified.
BUG-004  scaffold: a failed docs step writes a clean deterministic fallback
         README from the files actually generated, instead of leaving the
         3-line skeleton stub on disk.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (loop, ratchet, scaffold, testsel,  # noqa: E402
                      index as index_mod)
from pedacito import plan as plan_mod  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import Result  # noqa: E402
from pedacito.llm import LLMError  # noqa: E402
from pedacito.loop import verify as loop_verify  # noqa: E402


def _cfg(**kw) -> Config:
    c = Config()
    c.log_sessions = False
    c.log_events = False
    c.backup = False
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _edit(file, search, replace):
    return (f"--- FILE: {file}\n<<<<<<< SEARCH\n{search}\n=======\n{replace}\n"
            ">>>>>>> REPLACE\n")


class Scripted:
    """chat pops scripted replies; every call is recorded."""
    step_truncated = False
    stream_truncated = False

    def __init__(self, replies=("ok",)):
        self.replies = list(replies)
        self.chat_calls: list[list[dict]] = []
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}

    def chat(self, messages, max_tokens=0, stream=False, **kw):
        self.chat_calls.append([dict(m) for m in messages])
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


def _agent(tmp_path, client, files, **cfg_kw):
    for rel, text in files.items():
        _w(tmp_path, rel, text)
    cfg = _cfg(**cfg_kw)
    idx = index_mod.build([str(tmp_path)], cfg, client=None, summarise=False,
                          root=tmp_path, verbose=False)
    return Agent(idx, client, cfg)


# --------------------------------------------------------------------------- #
# BUG-002: runaway malformed edit blocks                                      #
# --------------------------------------------------------------------------- #

def test_malformed_flood_collapses_to_one_diagnostic_naming_the_count(tmp_path):
    """The dogfood shape: 1,965 incomplete blocks for one file in one reply
    must become ONE failed result naming the count, not 1,965 results."""
    reply = "--- FILE: main.py\n" * 1965
    agent = _agent(tmp_path, Scripted(), {"main.py": "x = 1\n"})
    results = agent._apply_once(reply, dry_run=True)
    bad = [r for r in results if not r.ok]
    assert len(bad) == 1
    assert bad[0].message.startswith("malformed edit blocks:")
    assert "1965" in bad[0].message
    assert "main.py" in bad[0].message


def test_malformed_flood_across_many_files_is_still_one_diagnostic(tmp_path):
    reply = "".join(f"--- FILE: f{i:02d}.py\n" for i in range(25))
    agent = _agent(tmp_path, Scripted(), {"main.py": "x = 1\n"})
    results = agent._apply_once(reply, dry_run=True)
    bad = [r for r in results if not r.ok]
    assert len(bad) == 1
    assert "25" in bad[0].message
    assert "+20 more file(s)" in bad[0].message


def test_small_malformed_reports_are_deduplicated(tmp_path):
    agent = _agent(tmp_path, Scripted(), {"main.py": "x = 1\n"})
    results = agent._apply_once("--- FILE: main.py\n" * 3, dry_run=True)
    bad = [r for r in results if not r.ok]
    assert len(bad) == 1
    assert "malformed edit block:" in bad[0].message   # singular, under the cap


def test_single_malformed_block_still_reported_for_repair(tmp_path):
    agent = _agent(tmp_path, Scripted(), {"lib.py": "x = 1\n"})
    broken = "--- FILE: lib.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n"
    results = agent._apply_once(broken, dry_run=True)
    bad = [r for r in results if not r.ok]
    assert len(bad) == 1 and "malformed edit block" in bad[0].message


def test_run_apply_aborts_reanchor_on_a_malformed_flood(tmp_path, capsys):
    """A degenerate reply is ONE malformed-format failure: the repair loop
    must not spend a single re-anchor call echoing 1,965 block errors."""
    client = Scripted(replies=["should never be asked"])
    agent = _agent(tmp_path, client, {"main.py": "x = 1\n"}, repair_rounds=3)
    reply = "--- FILE: main.py\n" * 1965
    results, _ = agent.apply(reply, dry_run=True, repair_rounds=3)
    assert len([r for r in results if not r.ok]) == 1
    assert client.chat_calls == []                    # no re-anchor round
    err = capsys.readouterr().err
    assert "1965" in err
    assert "aborting re-anchor" in err


def test_repair_feedback_is_deduped_and_capped(tmp_path):
    """Even ordinary (non-flood) failures keep the repair prompt tiny:
    identical reports dedupe, and the list caps with an omitted-count line."""
    files = {f"f{i:02d}.py": "x = 1\n" for i in range(30)}
    reply = "".join(_edit(f"f{i:02d}.py", "no such anchor", "y = 2")
                    for i in range(30))
    client = Scripted(replies=["I cannot fix these."])
    agent = _agent(tmp_path, client, files, repair_rounds=1)
    results, _ = agent.apply(reply, dry_run=True, repair_rounds=1)
    assert len([r for r in results if not r.ok]) == 30
    assert len(client.chat_calls) == 1                # one bounded repair ask
    prompt = client.chat_calls[0][1]["content"]
    assert "+10 more failure(s) omitted" in prompt
    assert len(prompt) < 20000, "the repair prompt exploded"


# --------------------------------------------------------------------------- #
# BUG-003: exit 5 is never green when test files exist                        #
# --------------------------------------------------------------------------- #

def _fake_pytest(monkeypatch, rc, out):
    monkeypatch.setattr(loop.proc_mod, "run",
                        lambda *a, **k: (rc, out, "", 0.0))


def test_exit5_with_a_stub_test_file_is_red(tmp_path, monkeypatch):
    """The dogfood shape: the ratchet restored tests/test_bookmarks.py to a
    one-line docstring; pytest exits 5. That is RED / unverified, not green."""
    _w(tmp_path, "tests/test_bookmarks.py",
       '"""tests/test_bookmarks.py -- tests for the bookmarks CLI"""\n')
    _fake_pytest(monkeypatch, 5, "no tests ran in 0.01s")
    ok, out = loop.run_verify(tmp_path, "python -m pytest -q", cfg=_cfg())
    assert ok is False
    assert "exit 5" in out and "0 tests" in out
    assert "tests/test_bookmarks.py" in out


def test_exit5_without_any_test_file_stays_exempt(tmp_path, monkeypatch):
    """Early scaffold: no test files exist yet, so exit 5 is still not a
    product failure (the pre-existing exemption must survive)."""
    _fake_pytest(monkeypatch, 5, "collected 0 items")
    ok, out = loop.run_verify(tmp_path, "pytest -q", cfg=_cfg())
    assert ok is True
    assert "no tests" in out.lower()


def test_exit5_with_executable_tests_is_red(tmp_path, monkeypatch):
    _w(tmp_path, "tests/test_real.py",
       "def test_ok():\n    assert True\n")
    _fake_pytest(monkeypatch, 5, "no tests ran in 0.01s")
    ok, out = loop.run_verify(tmp_path, "python -m pytest -q", cfg=_cfg())
    assert ok is False and "exit 5" in out


def test_project_has_tests_detects_stub_files_and_class_tests(tmp_path):
    assert loop_verify._project_has_tests(tmp_path) is False
    _w(tmp_path, "tests/test_stub.py", '"""only a docstring"""\n')
    assert loop_verify._project_has_tests(tmp_path) is True
    other = tmp_path / "classy"
    _w(other, "checks.py", "class TestStuff:\n    pass\n")
    assert loop_verify._project_has_tests(other) is True


def test_ratchet_test_file_helpers(tmp_path):
    _w(tmp_path, "tests/test_a.py", '"""stub"""\n')
    _w(tmp_path, "tests/test_b.py", "def test_ok():\n    assert True\n")
    _w(tmp_path, "src/app.py", "x = 1\n")
    assert ratchet.empty_test_files(tmp_path) == ["tests/test_a.py"]
    assert ratchet.empty_test_files(
        tmp_path, ["tests/test_b.py", "tests/test_a.py"]) == ["tests/test_a.py"]
    assert ratchet.is_test_file("tests/test_a.py")
    assert ratchet.is_test_file("foo_test.py")
    assert ratchet.is_test_file("tests\\test_win.py")
    assert not ratchet.is_test_file("testimony.py")
    assert not ratchet.is_test_file("tests/conftest.py")
    assert ratchet.test_definition_count(
        "def test_a():\n    pass\nclass TestB:\n    pass\n") == 2
    assert ratchet.test_definition_count('"""docstring only"""\n') == 0


def _ratchet_loop_cfg():
    cfg = _cfg()
    cfg.static_gate = False
    return cfg


def test_run_loop_rollback_warns_when_a_test_file_is_restored_to_a_stub(
        tmp_path, monkeypatch, capsys):
    """The full dogfood sequence: the tests task writes real tests, verify
    fails, the green ratchet restores the one-line stub -- and the rollback
    must name the file and say no executable tests remain."""
    stub = '"""tests/test_bookmarks.py -- tests for the bookmarks CLI"""\n'
    _w(tmp_path, "tests/test_bookmarks.py", stub)
    plan = tmp_path / "PLAN.md"
    loop.write_plan(plan, "", ["implement the bookmarks test suite"])
    idx = types.SimpleNamespace(root=tmp_path)

    def fake_run_task(root, cfg_, client, agent, idx_, task, apply=True,
                      review=False, answer_system=None, is_repair=False):
        _w(root, "tests/test_bookmarks.py",
           "def test_add():\n    assert 1 + 1 == 2\n")
        return loop.TaskResult(
            [Result(True, "tests/test_bookmarks.py", "applied")],
            "done", True, ["tests/test_bookmarks.py"], idx_)

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    monkeypatch.setattr(loop, "run_verify",
                        lambda root, cmd, **kw: (False, "1 failed"))
    code = loop.run_loop(tmp_path, _ratchet_loop_cfg(), None, idx, plan,
                         apply=True, verify="python -m pytest -q",
                         repair_rounds=0)
    assert code == 1
    assert (tmp_path / "tests/test_bookmarks.py").read_text(
        encoding="utf-8") == stub                     # rolled back to the stub
    err = capsys.readouterr().err
    assert "tests/test_bookmarks.py" in err
    assert "no executable tests" in err
    assert "exit 5" in err


def test_run_loop_rollback_warns_when_a_created_test_file_is_deleted(
        tmp_path, monkeypatch, capsys):
    _w(tmp_path, "app.py", "x = 1\n")
    plan = tmp_path / "PLAN.md"
    loop.write_plan(plan, "", ["add a test suite"])
    idx = types.SimpleNamespace(root=tmp_path)

    def fake_run_task(root, cfg_, client, agent, idx_, task, apply=True,
                      review=False, answer_system=None, is_repair=False):
        _w(root, "tests/test_new.py", "def test_n():\n    assert True\n")
        return loop.TaskResult([Result(True, "tests/test_new.py", "applied")],
                               "done", True, ["tests/test_new.py"], idx_)

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    monkeypatch.setattr(loop, "run_verify",
                        lambda root, cmd, **kw: (False, "1 failed"))
    code = loop.run_loop(tmp_path, _ratchet_loop_cfg(), None, idx, plan,
                         apply=True, verify="python -m pytest -q",
                         repair_rounds=0)
    assert code == 1
    assert not (tmp_path / "tests/test_new.py").exists()
    err = capsys.readouterr().err
    assert "tests/test_new.py" in err
    assert "removed by the rollback" in err


def test_complex_scaffold_names_empty_test_files(tmp_path, monkeypatch,
                                                 capsys):
    """`new --complex`: planned test files that hold no executable tests are
    named before verification and then rejected by the scaffold write gate --
    never a silent green."""
    _w(tmp_path, "main.py", '"""main.py -- CLI entry point"""\n')
    _w(tmp_path, "tests/test_bookmarks.py",
       '"""tests/test_bookmarks.py -- tests"""\n')
    plan = scaffold.Plan(
        "bookmarks", "a bookmark CLI",
        files=[scaffold.PlannedFile("main.py", "CLI entry point"),
               scaffold.PlannedFile("tests/test_bookmarks.py", "tests")],
        spec=scaffold.Spec("a bookmark CLI"))
    cfg = _cfg(interface_lock=False)
    idx = scaffold.skeleton_index(tmp_path, plan, cfg)

    monkeypatch.setattr(loop, "run_loop", lambda *a, **k: 0)
    monkeypatch.setattr(plan_mod, "gate_plan", lambda *a, **k: None)
    monkeypatch.setattr(scaffold, "_web_contract_gate", lambda *a, **k: [])
    monkeypatch.setattr(scaffold, "_first_import_error", lambda *a, **k: None)
    monkeypatch.setattr(scaffold, "fix_api_mismatches", lambda *a, **k: 0)
    monkeypatch.setattr(scaffold.apicheck, "find_mismatches",
                        lambda *a, **k: [])
    monkeypatch.setattr(scaffold, "verify_and_fix", lambda *a, **k: (True, ""))
    monkeypatch.setattr(scaffold, "_script_entry_gate", lambda *a, **k: [])
    monkeypatch.setattr(scaffold, "build_docs",
                        lambda *a, **k: {"done": [], "noop": [],
                                         "failed": [], "skipped": []})
    code = scaffold._run_complex(tmp_path, cfg, None, idx, plan,
                                 scaffold.Spec("a bookmark CLI"),
                                 verify="python -m pytest -q")
    # TUI-02: the comment-only stub is named first and then fails the run,
    # because pytest would collect 0 tests (exit 5).
    assert code == 1
    err = capsys.readouterr().err
    assert "tests/test_bookmarks.py" in err
    assert "no executable tests" in err or "no\nexecutable tests" in err
    assert "exit 5" in err


# --------------------------------------------------------------------------- #
# BUG-004: deterministic fallback README when the docs step fails             #
# --------------------------------------------------------------------------- #

def _docs_plan():
    return scaffold.Plan("bookmarks", "a bookmark CLI", files=[
        scaffold.PlannedFile("main.py", "CLI entry point"),
        scaffold.PlannedFile("bookmarks.py", "bookmark storage"),
        scaffold.PlannedFile("README.md", "project documentation"),
    ], spec=scaffold.Spec("a bookmark CLI"))


def _docs_project(tmp_path):
    _w(tmp_path, "main.py",
       "def main():\n    print('bookmarks')\n\n\n"
       "if __name__ == '__main__':\n    main()\n")
    _w(tmp_path, "bookmarks.py", "def load_bookmarks():\n    return []\n")
    plan = _docs_plan()
    scaffold.apply_skeleton(tmp_path, plan, verbose=False)
    idx = scaffold.skeleton_index(tmp_path, plan, Config())
    return plan, idx


def test_build_docs_failure_writes_a_deterministic_fallback_readme(
        tmp_path, monkeypatch, capsys):
    plan, idx = _docs_project(tmp_path)
    stub = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert len([ln for ln in stub.splitlines() if ln.strip()]) <= 3
    monkeypatch.setattr(testsel, "detect_test_command",
                        lambda root, cfg=None: "python -m pytest -q")
    client = Scripted(replies=["I cannot write that."])
    summary = scaffold.build_docs(client, _cfg(), idx, plan, verbose=True)
    # The docs step is still reported as failed -- the fallback is a
    # mitigation, not a model success -- but the note names the fallback.
    assert summary["done"] == [] and len(summary["failed"]) == 1
    assert summary["failed"][0][0] == "README.md"
    assert "fallback" in summary["failed"][0][1]
    text = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert text.startswith("# bookmarks")
    assert "a bookmark CLI" in text
    assert "## Files" in text
    assert "`main.py`" in text and "`bookmarks.py`" in text
    assert "## Run" in text and "python main.py" in text
    assert "## Tests" in text and "python -m pytest -q" in text
    assert len([ln for ln in text.splitlines() if ln.strip()]) > 4
    err = capsys.readouterr().err
    assert "deterministic fallback" in err


def test_fallback_readme_defaults_to_pytest_when_nothing_detected(
        tmp_path, monkeypatch):
    plan, idx = _docs_project(tmp_path)
    monkeypatch.setattr(testsel, "detect_test_command",
                        lambda root, cfg=None: "")
    summary = scaffold.build_docs(Scripted(replies=["no"]), _cfg(), idx,
                                  plan, verbose=False)
    assert len(summary["failed"]) == 1
    text = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "python -m pytest" in text


def test_fallback_readme_on_a_server_error(tmp_path, monkeypatch):
    plan, idx = _docs_project(tmp_path)
    monkeypatch.setattr(testsel, "detect_test_command",
                        lambda root, cfg=None: "")

    class Failing:
        stream_truncated = False

        def chat(self, *a, **k):
            raise LLMError("server down")

    summary = scaffold.build_docs(Failing(), _cfg(), idx, plan, verbose=False)
    assert len(summary["failed"]) == 1
    assert "fallback" in summary["failed"][0][1]
    text = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "## Files" in text and "## Tests" in text


def test_fallback_never_overwrites_real_readme(tmp_path, monkeypatch):
    plan, idx = _docs_project(tmp_path)
    real = "# bookmarks\n\n## Overview\n\nReal documentation, already good.\n"
    _w(tmp_path, "README.md", real)
    monkeypatch.setattr(testsel, "detect_test_command",
                        lambda root, cfg=None: "")
    summary = scaffold.build_docs(Scripted(replies=["no"]), _cfg(), idx,
                                  plan, verbose=False)
    assert len(summary["failed"]) == 1
    assert "fallback" not in summary["failed"][0][1]
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == real


def test_non_readme_doc_failure_gets_no_fallback(tmp_path, monkeypatch):
    _w(tmp_path, "a.py", "def a():\n    return 1\n")
    plan = scaffold.Plan("demo", "a demo", files=[
        scaffold.PlannedFile("a.py", "core"),
        scaffold.PlannedFile("docs/USAGE.md", "usage guide"),
    ], spec=scaffold.Spec("a demo"))
    scaffold.apply_skeleton(tmp_path, plan, verbose=False)
    idx = scaffold.skeleton_index(tmp_path, plan, Config())
    summary = scaffold.build_docs(Scripted(replies=["no"]), _cfg(), idx,
                                  plan, verbose=False)
    assert len(summary["failed"]) == 1
    assert summary["failed"][0][0] == "docs/USAGE.md"
    assert "fallback" not in summary["failed"][0][1]
    text = (tmp_path / "docs/USAGE.md").read_text(encoding="utf-8")
    assert "## Files" not in text                     # still the plain stub


def test_build_docs_success_path_is_unchanged(tmp_path):
    plan, idx = _docs_project(tmp_path)
    client = Scripted(replies=[_edit("README.md", "",
                                     "# Demo\n\nRun `python main.py`.\n")])
    summary = scaffold.build_docs(client, _cfg(), idx, plan, verbose=False)
    assert summary["done"] == ["README.md"] and not summary["failed"]
    text = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert text.startswith("# Demo")
    assert "deterministic" not in text
