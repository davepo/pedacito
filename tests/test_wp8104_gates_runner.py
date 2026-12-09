"""WP-8104: Deterministic Gates & Test Runner Accuracy (v0.8.1).

Covers the five acceptance areas:
  1. creation-order-aware frontend contract gate (verified pre-edit parse
     baseline, pending sibling imports, concrete file:line output, failed
     candidates saved outside the ratchet);
  2. Windows PATHEXT executable resolution, doc-only test skip, infra
     not_run vs failed verdicts, and the "infra: infra:" double-prefix fix;
  3. scaffold test-inference guard (no verify_tests on prose alone) and
     unverified ([?]) plan marking for red/unrun tasks;
  4. the test-file assertion-count gate (comment-only / empty stubs);
  5. domcheck audio_dead_transport scoping to sequencer-style UIs.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import domcheck, loop, proc, spec, test_classify, testsel, verify  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import Result  # noqa: E402
from pedacito.loop import planner  # noqa: E402


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _result(rel: str, before: str, after: str, ok: bool = True) -> Result:
    return Result(ok, rel, "applied", "", before, after)


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.log_sessions = cfg.log_events = False
    cfg.use_memory = cfg.backup = False
    cfg.static_gate = False
    cfg.frontend_contracts = False
    cfg.interface_lock = False
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


# ============================================================ 1. frontend gate

def test_pre_edit_parse_baseline_python(tmp_path):
    results = [
        _result("good.py", "x = 1\n", "x = 2\n"),
        _result("broken.py", "def f(:\n", "def g(:\n"),
        _result("new.py", "", "y = 3\n"),          # a creation
    ]
    base = verify.pre_edit_parse_baseline(results)
    assert base["good.py"] is True
    assert base["broken.py"] is False
    assert base["new.py"] is True                 # nothing existed to break


def test_pre_edit_parse_baseline_js_uses_gate_validator(monkeypatch):
    calls = []

    def fake_problem(rel, text, ts_ok=False):
        calls.append(rel)
        return None if text.strip() else "1: empty"

    monkeypatch.setattr(spec, "_fe_js_syntax_problem", fake_problem)
    results = [_result("a.js", "console.log(1);\n", "console.log(2);\n"),
               _result("b.js", "", "console.log(3);\n")]
    base = verify.pre_edit_parse_baseline(results)
    assert base == {"a.js": True, "b.js": True}   # creation: trivially clean
    assert calls == ["a.js"]                      # no parser paid for ""


def test_parse_error_with_clean_baseline_stays_blocking(monkeypatch):
    monkeypatch.setattr(spec, "_fe_js_syntax_problem",
                        lambda rel, text, ts_ok=False: None)
    err = "FrontendContractError in main.js:4: does not parse -- boom"
    blocking, notes = verify.creation_aware_frontend_errors(
        Path("."), [err], results=[_result("main.js", "ok();\n", "bad(\n")])
    assert blocking == [err] and notes == []


def test_parse_error_with_broken_baseline_is_pre_existing(monkeypatch):
    monkeypatch.setattr(
        spec, "_fe_js_syntax_problem",
        lambda rel, text, ts_ok=False: None if "GOOD" in text else "1: boom")
    err = "FrontendContractError in main.js:4: does not parse -- boom"
    blocking, notes = verify.creation_aware_frontend_errors(
        Path("."), [err],
        results=[_result("main.js", "BROKEN(\n", "still bad(\n")])
    assert blocking == []
    assert len(notes) == 1 and "pre-existing" in notes[0]


def test_parse_error_without_baseline_info_stays_blocking():
    err = "FrontendContractError in main.js:4: does not parse -- boom"
    blocking, notes = verify.creation_aware_frontend_errors(
        Path("."), [err], results=None)
    assert blocking == [err] and notes == []


def test_pending_sibling_import_is_not_a_hard_error():
    err = ("ContractError in src/main.js:3: imports './engine.js', but no "
           "such file exists in the project -- create it or fix the path")
    blocking, notes = verify.creation_aware_frontend_errors(
        Path("."), [err], pending_files=["src/engine.js"])
    assert blocking == []
    assert len(notes) == 1 and "pending" in notes[0]
    # not queued -> still a hard contract error
    blocking, notes = verify.creation_aware_frontend_errors(
        Path("."), [err], pending_files=["src/other.js"])
    assert blocking == [err] and notes == []


def test_pending_import_resolves_extensionless_and_index(tmp_path):
    err = ("ContractError in main.js:1: imports './engine', but no such "
           "file exists in the project -- create it or fix the path")
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [err], pending_files=["engine.js"])
    assert blocking == [] and notes
    err2 = ("ContractError in main.js:1: imports './lib', but no such "
            "file exists in the project -- create it or fix the path")
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [err2], pending_files=["lib/index.js"])
    assert blocking == [] and notes


def test_pending_asset_and_python_module():
    asset = ("FrontendContractError in index.html:5: references missing "
             "script asset 'js/app.js' -- create the file or fix the path; "
             "the browser would 404 it")
    blocking, notes = verify.creation_aware_frontend_errors(
        Path("."), [asset], pending_files=["js/app.js"])
    assert blocking == [] and notes
    pymod = ("ContractError in pkg/a.py:2: imports '.sibling' from package "
             "'pkg', but that module does not exist in the project")
    blocking, notes = verify.creation_aware_frontend_errors(
        Path("."), [pymod], pending_files=["pkg/sibling.py"])
    assert blocking == [] and notes
    blocking, notes = verify.creation_aware_frontend_errors(
        Path("."), [pymod], pending_files=[])
    assert blocking == [pymod]


def test_error_location_and_concrete_formatting():
    err = ("FrontendContractError in src/main.js:12: queries DOM element "
           "'#nope', but index.html only defines ids []")
    assert verify.frontend_error_location(err) == ("src/main.js", 12)
    lines = verify.format_frontend_violations([err])
    assert lines and lines[0].startswith("src/main.js:12:")
    assert "queries DOM element" in lines[0]
    assert verify.frontend_error_location("opaque message") == ("", 0)


def test_queued_plan_files_mines_path_tokens():
    files = verify.queued_plan_files([
        "- [ ] Create src/engine.js and wire it into `main.js`",
        "- [ ] Update pkg/mod.py",
        "no paths here",
    ])
    assert "src/engine.js" in files and "main.js" in files
    assert "pkg/mod.py" in files


def test_save_failed_candidates_outside_the_ratchet(tmp_path):
    results = [_result("src/a.js", "old();\n", "broken candidate();\n")]
    saved = verify.save_failed_candidates(
        tmp_path, results, label="frontend-contract", reason="gate red")
    assert saved is not None
    assert saved.parent == tmp_path / ".pedacito" / "failed_candidates"
    assert (saved / "src" / "a.js").read_text(
        encoding="utf-8") == "broken candidate();\n"
    manifest = json.loads((saved / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["files"] == ["src/a.js"]
    assert manifest["label"] == "frontend-contract"
    # the workspace itself is untouched: no candidate file leaked into it
    assert not (tmp_path / "src" / "a.js").exists()


def test_save_failed_candidates_bounds_and_safety(tmp_path):
    assert verify.save_failed_candidates(tmp_path, []) is None
    assert verify.save_failed_candidates(tmp_path, None) is None
    evil = [_result("../escape.js", "", "x();\n")]
    assert verify.save_failed_candidates(tmp_path, evil) is None
    assert not (tmp_path.parent / "escape.js").exists()
    # a second save in the same second does not clobber the first
    r = [_result("a.js", "", "one();\n")]
    d1 = verify.save_failed_candidates(tmp_path, r, label="gate")
    d2 = verify.save_failed_candidates(tmp_path, r, label="gate")
    assert d1 != d2 and d1.is_dir() and d2.is_dir()


# ------------------------------- loop integration: gate output + rollback ----

class _Agent:
    def __init__(self, reply=""):
        self.calls = []
        self.reply = reply

    def _repair_from_findings(self, task, reply, errors, results):
        self.calls.append(list(errors))
        return self.reply

    def _apply_once(self, reply, dry_run, backup_dir=None):
        return []


def test_frontend_gate_prints_file_line_details(tmp_path, monkeypatch, capsys):
    _w(tmp_path, "main.js", "document.getElementById('app');\n")
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "goal", ["task A"])
    idx = types.SimpleNamespace(root=tmp_path)
    err = ("FrontendContractError in main.js:1: queries DOM element "
           "'#missing', but index.html only defines ids ['app']")
    monkeypatch.setattr(loop, "_new_frontend_errors",
                        lambda root, cfg, files: [err])
    tr = loop.TaskResult(
        [_result("main.js", "document.getElementById('app');\n",
                 "document.getElementById('missing');\n")],
        "reply", True, ["main.js"], idx)
    monkeypatch.setattr(loop, "run_task",
                        lambda *a, **k: tr)
    cfg = _cfg(frontend_contracts=True)
    code = loop.run_loop(tmp_path, cfg, None, idx, plan_path, apply=True,
                         repair_rounds=0)
    out = capsys.readouterr().err
    assert "main.js:1:" in out                    # concrete, not opaque
    assert "frontend gate" in out
    assert code == 1                              # gate red -> failed step
    # WP-8104: the failed candidate was preserved outside the ratchet
    fc = tmp_path / ".pedacito" / "failed_candidates"
    assert fc.is_dir() and any(fc.iterdir())


def test_pending_sibling_import_passes_gate_until_created(tmp_path,
                                                          monkeypatch,
                                                          capsys):
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "goal",
                    ["Create main.js importing engine.js",
                     "Create engine.js"])
    idx = types.SimpleNamespace(root=tmp_path)
    err = ("ContractError in main.js:1: imports './engine.js', but no such "
           "file exists in the project -- create it or fix the path")

    def fake_fe(root, cfg, files):
        return [err] if "main.js" in (files or []) else []

    monkeypatch.setattr(loop, "_new_frontend_errors", fake_fe)

    def fake_run_task(root, cfg_, client, agent, idx_, task, **kw):
        rel = "main.js" if "main.js" in task else "engine.js"
        return loop.TaskResult(
            [_result(rel, "", "export const x = 1;\n")],
            "reply", True, [rel], idx_)

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    cfg = _cfg(frontend_contracts=True)
    code = loop.run_loop(tmp_path, cfg, None, idx, plan_path, apply=True,
                         repair_rounds=0)
    assert code == 0
    text = plan_path.read_text(encoding="utf-8")
    assert "- [x] Create main.js importing engine.js" in text
    assert "- [x] Create engine.js" in text


def test_rollback_frontend_saves_candidates_first(tmp_path, monkeypatch):
    _w(tmp_path, "main.js", "document.getElementById('app');\n")
    backup = tmp_path / "snapshot"
    _w(backup, "main.js", "document.getElementById('app');\n")
    err = ("FrontendContractError in main.js:1: queries DOM element "
           "'#missing', but index.html only defines ids ['app']")
    monkeypatch.setattr(loop, "_new_frontend_errors",
                        lambda root, cfg, files: [err])
    cfg = _cfg(frontend_contracts=True, verify_tests=False, repair_rounds=0)
    agent, collect = _Agent(), []
    broken = "document.getElementById('missing');\n"
    _res, _reply, tests_ok, _pre = loop._post_edit_tests(
        tmp_path, cfg, agent, types.SimpleNamespace(root=tmp_path), "task",
        [_result("main.js", "document.getElementById('app');\n", broken)],
        "reply", backup, None, ["main.js"], collect=collect)
    assert tests_ok is False and agent.calls == []
    # the rejected candidate is inspectable outside the ratchet...
    fc = tmp_path / ".pedacito" / "failed_candidates"
    saved = list(fc.glob("*/main.js"))
    assert saved and saved[0].read_text(encoding="utf-8") == broken
    # ...while the workspace went back to its pre-task bytes
    assert (tmp_path / "main.js").read_text(
        encoding="utf-8") == "document.getElementById('app');\n"


# ==================================================== 2. PATHEXT / runner ------

def test_pathext_entries_sources(monkeypatch):
    assert proc.pathext_entries({"PATHEXT": ".CMD;.EXE"}) == [".cmd", ".exe"]
    assert proc.pathext_entries({"pathext": ".BAT"}) == [".bat"]
    monkeypatch.delenv("PATHEXT", raising=False)
    assert proc.pathext_entries({}) == [".com", ".exe", ".bat", ".cmd"]


@pytest.mark.skipif(os.name != "nt", reason="Windows PATHEXT resolution")
def test_resolve_executable_finds_cmd_shims(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "npm.cmd").write_text("@echo off\r\n", encoding="utf-8")
    (bin_dir / "npx.cmd").write_text("@echo off\r\n", encoding="utf-8")
    (bin_dir / "tool.exe").write_text("", encoding="utf-8")
    (bin_dir / "run.bat").write_text("@echo off\r\n", encoding="utf-8")
    monkeypatch.delenv("PATHEXT", raising=False)
    env = {"PATH": str(bin_dir)}                  # scrubbed: no PATHEXT
    assert proc.resolve_executable(["npm", "test"], env, tmp_path)[0] == \
        str(bin_dir / "npm.cmd")
    assert proc.resolve_executable(["npx", "x"], env, tmp_path)[0] == \
        str(bin_dir / "npx.cmd")
    assert proc.resolve_executable(["tool"], env, tmp_path)[0] == \
        str(bin_dir / "tool.exe")
    assert proc.resolve_executable(["run"], env, tmp_path)[0] == \
        str(bin_dir / "run.bat")
    # arguments pass through verbatim
    assert proc.resolve_executable(["npm", "test", "--", "x"], env,
                                   tmp_path)[1:] == ["test", "--", "x"]


@pytest.mark.skipif(os.name != "nt", reason="Windows PATHEXT resolution")
def test_resolve_executable_leaves_explicit_and_missing_alone(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "npm.cmd"
    shim.write_text("@echo off\r\n", encoding="utf-8")
    env = {"PATH": str(bin_dir)}
    # an explicit existing path is untouched
    assert proc.resolve_executable([str(shim), "test"], env, tmp_path) == \
        [str(shim), "test"]
    # nothing resolves: the original argv reaches Popen for an honest error
    assert proc.resolve_executable(["missing-tool"], env, tmp_path) == \
        ["missing-tool"]
    assert proc.resolve_executable([], env, tmp_path) == []


def test_resolve_executable_is_posix_noop(monkeypatch, tmp_path):
    monkeypatch.setattr(proc.os, "name", "posix")
    assert proc.resolve_executable(["npm", "test"], {}, tmp_path) == \
        ["npm", "test"]


@pytest.mark.skipif(os.name != "nt", reason="Windows PATHEXT resolution")
def test_with_venv_path_restores_pathext(monkeypatch, tmp_path):
    monkeypatch.delenv("PATHEXT", raising=False)
    env = proc.with_venv_path({"PATH": str(tmp_path)}, tmp_path,
                              bin_dirs=[])
    assert any(k.upper() == "PATHEXT" for k in env)
    assert ".cmd" in env["PATHEXT"].lower()


@pytest.mark.skipif(os.name != "nt", reason="Windows .cmd shim execution")
def test_proc_run_executes_cmd_shim_in_scrubbed_env(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "pdc-fake-tool.cmd").write_text(
        "@echo off\r\necho hello-from-cmd\r\n", encoding="utf-8")
    monkeypatch.delenv("PATHEXT", raising=False)
    env = {"PATH": str(bin_dir)}                  # scrubbed child env
    rc, out, stopped, _secs = proc.run(
        ["pdc-fake-tool"], cwd=tmp_path, env=env, timeout=30)
    assert stopped == "" and rc == 0
    assert "hello-from-cmd" in out


@pytest.mark.skipif(os.name != "nt", reason="Windows .cmd shim execution")
def test_proc_spawn_executes_cmd_shim(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "pdc-fake-tool.cmd").write_text(
        "@echo off\r\necho spawned-from-cmd\r\n", encoding="utf-8")
    monkeypatch.delenv("PATHEXT", raising=False)
    child = proc.spawn(["pdc-fake-tool"], cwd=tmp_path,
                       env={"PATH": str(bin_dir)},
                       stdout=subprocess.PIPE)
    try:
        out = child.stdout.read().decode("utf-8", "replace")
        child.wait(timeout=30)
    finally:
        proc.terminate(child)
    assert "spawned-from-cmd" in out


# ------------------------------------------------------- doc-only skip --------

def test_is_doc_only_change_truth_table():
    assert testsel.is_doc_only_change(["README.md"])
    assert testsel.is_doc_only_change(["docs/guide.md", "docs/img.png"])
    assert testsel.is_doc_only_change(["LICENSE", "CHANGELOG.md", "a.txt",
                                       "notes.rst"])
    assert testsel.is_doc_only_change(["./README.md", "docs\\x.md"])
    assert not testsel.is_doc_only_change([])
    assert not testsel.is_doc_only_change(["README.md", "main.py"])
    assert not testsel.is_doc_only_change(["src/app.js"])
    assert not testsel.is_doc_only_change(["license_manager.py"])


def _fake_index(tmp_path):
    return types.SimpleNamespace(
        root=tmp_path, files=[],
        graph=types.SimpleNamespace(
            importers={}, callers_files=lambda f: [],
            dependents=lambda f: [], impact=lambda f, depth=2: {}))


def test_run_impacted_skips_doc_only_edits(tmp_path, monkeypatch):
    _w(tmp_path, "package.json", json.dumps(
        {"scripts": {"test": "node --test"}}))
    _w(tmp_path, "a.test.js", "require('node:test').test('x', () => {});\n")
    called = []
    monkeypatch.setattr(testsel, "run_command",
                        lambda *a, **k: called.append(a) or (True, ""))
    ok, out, desc = testsel.run_impacted(
        _fake_index(tmp_path), Config(), ["README.md", "docs/g.md"])
    assert ok and out == "" and desc == testsel.DOC_ONLY_DESC
    assert called == []                           # no subprocess was paid


def test_run_tests_maps_skips_to_not_run(monkeypatch, tmp_path):
    for desc in (testsel.DOC_ONLY_DESC, testsel.NO_TEST_FILES_DESC,
                 "no test command detected"):
        monkeypatch.setattr(testsel, "run_impacted",
                            lambda *a, _d=desc, **k: (True, "", _d))
        assert loop._run_tests(_fake_index(tmp_path), Config(),
                               ["README.md"]) is None


# ------------------------------------------- no test files on disk ------------

def test_run_impacted_skips_runner_without_test_files(tmp_path, monkeypatch):
    _w(tmp_path, "package.json", json.dumps(
        {"scripts": {"test": "node --test"}}))
    called = []
    monkeypatch.setattr(testsel, "run_command",
                        lambda *a, **k: called.append(a) or (True, ""))
    ok, out, desc = testsel.run_impacted(
        _fake_index(tmp_path), Config(), ["main.js"])
    assert ok and desc == testsel.NO_TEST_FILES_DESC and called == []
    # once a real test file exists, the runner runs
    _w(tmp_path, "a.test.js", "require('node:test').test('x', () => {});\n")
    ok, out, desc = testsel.run_impacted(
        _fake_index(tmp_path), Config(), ["main.js"])
    assert called and desc != testsel.NO_TEST_FILES_DESC


def test_explicit_test_command_is_never_skipped(tmp_path, monkeypatch):
    _w(tmp_path, "package.json", json.dumps(
        {"scripts": {"test": "node --test"}}))
    called = []
    monkeypatch.setattr(testsel, "run_command",
                        lambda *a, **k: called.append(a) or (True, ""))
    cfg = Config()
    cfg.test_command = "node --test"
    testsel.run_impacted(_fake_index(tmp_path), cfg, ["main.js"])
    assert called


def test_infer_task_checks_needs_real_test_files(tmp_path, monkeypatch,
                                                 capsys):
    cfg = _cfg(allow_shell=True, verify_tests=False)
    task = "Scaffold a game; add an npm test script and run pytest later"
    saved = loop._infer_task_checks(tmp_path, cfg, task)
    assert saved == {} and cfg.verify_tests is False
    assert "no test file exists on disk" in capsys.readouterr().err
    # a real test file on disk flips the guard
    _w(tmp_path, "tests/test_game.py", "def test_x():\n    assert True\n")
    saved = loop._infer_task_checks(tmp_path, cfg, task)
    assert saved == {"verify_tests": False} and cfg.verify_tests is True
    loop._restore_task_checks(cfg, saved)
    assert cfg.verify_tests is False


def test_infer_task_checks_js_test_files_count(tmp_path):
    _w(tmp_path, "game.test.js", "test('x', () => {});\n")
    cfg = _cfg(allow_shell=True, verify_tests=False)
    saved = loop._infer_task_checks(tmp_path, cfg, "wire up npm test")
    assert cfg.verify_tests is True and saved == {"verify_tests": False}


# ----------------------------------------- infra not_run vs failed ------------

def test_verdict_kind_distinguishes_infra():
    assert testsel.verdict_kind(True, "") == "passed"
    assert testsel.verdict_kind(False, "1 failed, 2 passed") == "failed"
    assert testsel.verdict_kind(
        False, "could not run `npm test`: FileNotFoundError") == "not_run"
    assert testsel.verdict_kind(
        False, "`npm test` was stopped (timeout) after 300s") == "not_run"
    assert testsel.verdict_kind(
        False, "ERROR: denied by policy: nope") == "not_run"


def test_format_reason_strips_duplicate_prefix():
    assert test_classify.format_reason(
        "infra", "infra: the run stopped") == "the run stopped"
    assert test_classify.format_reason(
        "timeout", "timeout: the rerun stopped") == "the rerun stopped"
    assert test_classify.format_reason("infra", "INFRA: x") == "x"
    assert test_classify.format_reason("infra", "other text") == "other text"
    assert test_classify.format_reason("", "infra: x") == "infra: x"


def test_infra_stop_is_not_run_and_never_repaired(tmp_path, monkeypatch,
                                                  capsys):
    _w(tmp_path, "tests/test_c.py", "def test_x():\n    assert True\n")
    monkeypatch.setattr(
        loop, "_run_tests",
        lambda *a: (False, "could not run `pytest -q`: spawn failed",
                    "pytest -q"))
    cfg = _cfg(verify_tests=True, allow_shell=True, repair_rounds=1,
               test_command="pytest -q")
    agent, collect = _Agent(), []
    _res, _reply, tests_ok, pre = loop._post_edit_tests(
        tmp_path, cfg, agent, types.SimpleNamespace(root=tmp_path), "task",
        [_result("a.py", "x = 1\n", "x = 2\n")], "reply", None, None,
        ["a.py"], collect=collect)
    err = capsys.readouterr().err
    assert agent.calls == []                      # no model repair on infra
    assert tests_ok is False and pre is False     # red stays red...
    assert cfg._tests_infra_kind == "infra"       # ...but typed not_run
    assert "NOT RUN (infrastructure: infra)" in err
    assert "infra: infra:" not in err             # double-prefix bug fixed
    assert any("NOT RUN" in f.message and "UNVERIFIED" in f.message
               for f in collect)


def test_timeout_double_prefix_is_gone(tmp_path, monkeypatch, capsys):
    _w(tmp_path, "tests/test_c.py", "def test_x():\n    assert True\n")
    monkeypatch.setattr(
        loop, "_run_tests",
        lambda *a: (False, "`pytest -q` was stopped (timeout) after 300s",
                    "pytest -q"))
    cfg = _cfg(verify_tests=True, allow_shell=True, repair_rounds=1,
               test_command="pytest -q")
    agent, collect = _Agent(), []
    loop._post_edit_tests(
        tmp_path, cfg, agent, types.SimpleNamespace(root=tmp_path), "task",
        [_result("a.py", "x = 1\n", "x = 2\n")], "reply", None, None,
        ["a.py"], collect=collect)
    err = capsys.readouterr().err
    assert "timeout: timeout:" not in err
    assert cfg._tests_infra_kind == "timeout"


def test_cli_tests_status_reports_infra_as_not_run():
    from pedacito.cli.cmd_run import _tests_status
    tr = types.SimpleNamespace(tests_ok=False, tests_preexisting_only=False,
                               tests_infra="timeout")
    assert _tests_status(tr) == "not_run"
    tr = types.SimpleNamespace(tests_ok=False, tests_preexisting_only=False,
                               tests_infra="")
    assert _tests_status(tr) == "failed"


# ============================================ 3. unverified plan marking -------

def test_mark_unverified_writes_terminal_box(tmp_path):
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "goal", ["task A", "task B"])
    assert planner.mark_unverified(plan_path, "task A")
    text = plan_path.read_text(encoding="utf-8")
    assert "- [?] task A" in text and "- [x] task A" not in text
    lines = planner.read_plan(plan_path)
    assert planner._is_unchecked(lines[0]) is None   # terminal, never re-picked
    nxt = planner.next_task(lines)
    assert nxt is not None and nxt[1] == "task B"
    assert not planner.mark_done(plan_path, "task A")  # not unchecked anymore


def _loop_run(tmp_path, monkeypatch, tr):
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "goal", ["task A"])
    idx = types.SimpleNamespace(root=tmp_path)
    monkeypatch.setattr(loop, "run_task", lambda *a, **k: tr)
    cfg = _cfg()
    code = loop.run_loop(tmp_path, cfg, None, idx, plan_path, apply=True)
    return code, plan_path.read_text(encoding="utf-8")


def test_red_task_is_unverified_not_done(tmp_path, monkeypatch, capsys):
    _w(tmp_path, "a.py", "GOOD = 1\n")
    idx = types.SimpleNamespace(root=tmp_path)
    tr = loop.TaskResult([_result("a.py", "GOOD = 1\n", "GOOD = 2\n")],
                         "reply", True, ["a.py"], idx, tests_ok=False)
    code, text = _loop_run(tmp_path, monkeypatch, tr)
    err = capsys.readouterr().err
    assert code == 0                              # non-strict contract stays
    assert "- [?] task A" in text and "- [x] task A" not in text
    assert "0 task(s) done, 1 unverified (gate RED), 0 failed" in err
    assert "marked UNVERIFIED" in err


def test_infra_unrun_task_is_unverified_not_done(tmp_path, monkeypatch,
                                                 capsys):
    _w(tmp_path, "a.py", "GOOD = 1\n")
    idx = types.SimpleNamespace(root=tmp_path)
    tr = loop.TaskResult([_result("a.py", "GOOD = 1\n", "GOOD = 2\n")],
                         "reply", True, ["a.py"], idx, tests_ok=False,
                         tests_infra="missing_dependency")
    code, text = _loop_run(tmp_path, monkeypatch, tr)
    err = capsys.readouterr().err
    assert code == 0
    assert "- [?] task A" in text and "- [x] task A" not in text
    assert "tests NOT RUN (infrastructure: missing_dependency)" in err


def test_unlaunchable_check_marks_unverified(tmp_path, monkeypatch, capsys):
    _w(tmp_path, "a.py", "GOOD = 1\n")
    idx = types.SimpleNamespace(root=tmp_path)
    tr = loop.TaskResult([_result("a.py", "GOOD = 1\n", "GOOD = 2\n")],
                         "reply", True, ["a.py"], idx)
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "goal", ["task A"])
    monkeypatch.setattr(loop, "run_task", lambda *a, **k: tr)
    cfg = _cfg()
    code = loop.run_loop(tmp_path, cfg, None, idx, plan_path, apply=True,
                         verify="pedacito-nonexistent-check-xyz",
                         repair_rounds=0)
    err = capsys.readouterr().err
    text = plan_path.read_text(encoding="utf-8")
    assert code == 0
    assert "could not launch" in err
    assert "- [?] task A" in text and "- [x] task A" not in text


def test_green_task_still_ticks_done(tmp_path, monkeypatch):
    _w(tmp_path, "a.py", "GOOD = 1\n")
    idx = types.SimpleNamespace(root=tmp_path)
    tr = loop.TaskResult([_result("a.py", "GOOD = 1\n", "GOOD = 2\n")],
                         "reply", True, ["a.py"], idx, tests_ok=True)
    code, text = _loop_run(tmp_path, monkeypatch, tr)
    assert code == 0 and "- [x] task A" in text


def test_gui_and_tui_render_unverified_box():
    from pedacito.gui.jobs import parse_plan
    tasks = parse_plan("- [ ] a\n- [x] b\n- [!] c\n- [?] d\n")
    assert [t["status"] for t in tasks] == \
        ["todo", "done", "failed", "unverified"]
    from pedacito.tui.common import _PLAN_RE
    m = _PLAN_RE.match("- [?] d")
    assert m and m.group(1) == "?"


# ============================================ 4. assertion-count gate ----------

def test_py_comment_only_stub_is_rejected():
    findings = verify.check_test_assertions(
        [_result("test_x.py", "", "# TODO: write tests\ndef test_a():\n    pass\n")])
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert findings[0].kind == "empty_tests"
    assert "zero real assertions" in findings[0].message


def test_py_real_assertions_pass():
    for body in (
        "def test_a():\n    assert 1 + 1 == 2\n",
        "import unittest\nclass T(unittest.TestCase):\n"
        "    def test_a(self):\n        self.assertEqual(2, 2)\n",
        "import pytest\ndef test_a():\n    with pytest.raises(ValueError):\n"
        "        int('x')\n",
    ):
        assert verify.check_test_assertions(
            [_result("test_x.py", "", body)]) == []


def test_js_empty_stub_is_rejected_and_real_assertions_pass():
    stub = "// nothing here\nconst x = 1;\n"
    findings = verify.check_test_assertions(
        [_result("a.test.js", "", stub)])
    assert len(findings) == 1 and findings[0].severity == "error"
    empty_case = "require('node:test').test('x', () => {});\n"
    assert verify.check_test_assertions(
        [_result("a.spec.js", "", empty_case)])
    for body in (
        "const assert = require('node:assert');\n"
        "require('node:test').test('x', () => { assert.strictEqual(2, 2); });\n",
        "test('x', () => { expect(2).toBe(2); });\n",
        "test('x', (t) => { t.is(2, 2); });\n",
        "test('x', () => { value.should.equal(2); });\n",
    ):
        assert verify.check_test_assertions(
            [_result("a.test.js", "", body)]) == []


def test_assertion_gate_ignores_unchanged_and_non_test_files():
    stub = "# only comments\n"
    assert verify.check_test_assertions(
        [_result("test_x.py", stub, stub)]) == []      # unchanged
    assert verify.check_test_assertions(
        [_result("main.py", "", "x = 1\n")]) == []     # not a test file
    assert verify.check_test_assertions(
        [_result("helper.js", "", "// nothing\n")]) == []


def test_assertion_gate_counts_only_real_assertions():
    # an `assert` inside a comment or string is not an assertion
    body = ('def test_a():\n'
            '    s = "assert True"\n'
            '    # assert False\n'
            '    pass\n')
    assert verify.check_test_assertions([_result("test_x.py", "", body)])
    assert verify._py_assertion_count("assert 1 == 1\n") == 1
    assert verify._js_assertion_count("// assert(1)\n/* expect(2) */\n") == 0


# ============================================ 5. domcheck audio scoping --------

def _actx(cid=1, kind="realtime", state="running", resume=0,
          resume_gesture=0, created_gesture=False, dest=2):
    return {"id": cid, "kind": kind, "state": state, "resumeCalls": resume,
            "resumeInGesture": resume_gesture,
            "createdInGesture": created_gesture, "dest": dest}


def _anode(nid, ntype, ctx=1):
    return {"id": nid, "ctx": ctx, "type": ntype, "started": False}


def _areport(nodes=(), edges=(), starts=(), contexts=(), gains=None,
             connects=0):
    return {"nodes": list(nodes), "edges": list(edges),
            "starts": list(starts), "contexts": list(contexts),
            "paramIssues": [], "gains": gains or {},
            "connectCalls": connects}


def _aprobe(play=True, before=0, after=0, media=0, steps=0, mode=""):
    return {"playClicked": play, "playLabel": "Play", "stepToggled": False,
            "stepsActiveBefore": 0, "stepCandidates": steps,
            "startedBefore": before, "startedAfter": after,
            "mediaPlaying": media, "audioMode": mode}


def test_effects_game_context_creation_is_sufficient():
    # an effects-driven game: context created on Start, a gain wired at
    # init, but no sequencer grid and no pre-built sources -- sounds fire
    # on game events, not on the probe's Play click.
    rep = _areport(contexts=[_actx(created_gesture=True)], connects=1)
    assert domcheck._audio_findings(rep, _aprobe()) == []


def test_explicit_effects_opt_out_attribute():
    # even a sequencer-shaped report honors data-audio-mode="effects"
    rep = _areport(
        nodes=[_anode(2, "AudioDestinationNode"),
               _anode(3, "OscillatorNode"), _anode(4, "GainNode")],
        edges=[{"from": 3, "to": 4, "param": False},
               {"from": 4, "to": 2, "param": False}],
        contexts=[_actx(created_gesture=True)],
        gains={"4": {"value": 0.5, "auto": []}}, connects=2)
    assert domcheck._audio_findings(rep, _aprobe(steps=4, mode="effects")) \
        == []


def test_sequencer_dead_transport_still_caught():
    rep = _areport(
        nodes=[_anode(2, "AudioDestinationNode"),
               _anode(3, "OscillatorNode"), _anode(4, "GainNode")],
        edges=[{"from": 3, "to": 4, "param": False},
               {"from": 4, "to": 2, "param": False}],
        contexts=[_actx(created_gesture=True)],
        gains={"4": {"value": 0.5, "auto": []}}, connects=2)
    found = domcheck._audio_findings(rep, _aprobe(steps=4))
    assert [f.kind for f in found] == ["audio_dead_transport"]
    # the classic shape (pre-built sources, no step grid) is still caught
    found = domcheck._audio_findings(rep, _aprobe())
    assert [f.kind for f in found] == ["audio_dead_transport"]


def test_no_context_no_sources_still_flags_wired_sequencer():
    # step grid present, connectCalls recorded, but no context ever created
    rep = _areport(connects=2)
    found = domcheck._audio_findings(rep, _aprobe(steps=4))
    assert [f.kind for f in found] == ["audio_dead_transport"]


def test_audio_mark_js_reads_the_opt_out_attribute():
    assert "data-audio-mode" in domcheck._AUDIO_MARK_JS
    assert "audioMode" in domcheck._AUDIO_MARK_JS


def test_run_audio_probe_passes_audio_mode():
    class _Page:
        def __init__(self):
            self.clicked = []

        def evaluate(self, script):
            if script == domcheck._AUDIO_MARK_JS:
                return {"stepMarked": False, "stepsActive": 0,
                        "stepCandidates": 0, "playMarked": True,
                        "playLabel": "Start", "audioMode": "effects"}
            if script == domcheck._AUDIO_SLIDER_JS:
                return 0
            if "starts.length" in script:
                return 0
            if "__pdcAudioReport()" in script:
                return {"starts": []}
            return 0

        def click(self, selector, timeout=0):
            self.clicked.append(selector)

        def wait_for_timeout(self, ms):
            pass

    page = _Page()
    probe = domcheck._run_audio_probe(page)
    assert probe["audioMode"] == "effects"
    assert probe["playClicked"] is True
    assert '[data-pdc-probe="play"]' in page.clicked
