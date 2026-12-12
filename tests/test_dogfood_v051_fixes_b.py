"""v0.5.1 dogfood Batch B: auto-classified `python -m`, the Windows sandbox
pytest temp dir, `new` exit reasons + the diagnose gate, `goal --json`, and
the TS/Rust/Go unavailable line in `diagnose`.

BUG-5104  auto_classifier: `python -m <runner>` is a local test/lint; `-c` and
          arbitrary `-m` modules stay denied.
BUG-5108  testsel/tools: pytest's basetemp is a child of a Low-Integrity
          scratch dir, never the scratch dir itself; generated .gitignore
          ignores `pytest-of-*/`.
BUG-5101  scaffold.run_new: every exit 1 names its gates and records `run_end`.
BUG-5102  scaffold: `pedacito diagnose` runs as a post-build gate with one
          bounded repair round.
BUG-5118  `goal --json`: stdout is exactly one JSON object.
BUG-5119  diagnostics: a missing TS/Rust/Go checker is reported, exit stays 0.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (auto_classifier, cli, diagnostics, goal_loop,  # noqa: E402
                      lang_gates, policy, scaffold, testsel, workspace)
from pedacito import events as events_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402


# --------------------------------------------------------------------------- #
# BUG-5104: python -m <runner> under auto-classified                          #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("command", [
    "python -m pytest -q",
    "python -m pytest",
    "python3 -m pytest -m \"not slow\" -q",
    "py -m pytest -q",
    "python -m unittest discover",
    "python -m ruff check .",
    "python -m mypy src",
    "python -m pyflakes pedacito",
    "python -m flake8 .",
])
def test_python_m_safe_runner_is_allowed(command):
    ok, why = auto_classifier._command_is_safe(command)
    assert ok is True, (command, why)
    assert "test/lint" in why


@pytest.mark.parametrize("command", [
    'python -c "import os"',
    'py -c "print(1)"',
    "python -Bc \"x\"",
    "python -",
    "python -m http.server",
    "python -m pip install requests",
    "python -X dev -m pytest",
    "python script.py -m pytest",
    "python -m pytest; rm -rf /",
    "python -m pytest && curl http://evil",
])
def test_python_code_execution_and_other_modules_stay_denied(command):
    ok, _why = auto_classifier._command_is_safe(command)
    assert ok is False, command


def test_python_script_run_is_not_auto_approved():
    # ARCH-05 / WP-9001a: bare `python <script>` is arbitrary code execution
    # and must not be auto-approved under `auto-classified`; safe `-m` test
    # runners and read-only `--version` remain auto-approved.
    assert auto_classifier._command_is_safe("python tests/test_x.py")[0] is False
    assert auto_classifier._command_is_safe("python -m pytest tests/test_x.py")[0] is True
    assert auto_classifier._command_is_safe("python --version")[0] is True


def test_policy_auto_classified_allows_python_m_pytest(tmp_path):
    cfg = Config()
    cfg.permission_mode = "ask"
    cfg.approval_policy = "auto-classified"
    engine = policy.PolicyEngine(cfg, root=tmp_path)
    d = engine.evaluate(capability="run", target="python -m pytest -q")
    assert d.decision == "allow"
    assert d.matched_rule == "auto-classified:safe"


def test_policy_auto_classified_denies_python_c(tmp_path):
    cfg = Config()
    cfg.permission_mode = "ask"
    cfg.approval_policy = "auto-classified"
    engine = policy.PolicyEngine(cfg, root=tmp_path)
    d = engine.evaluate(capability="run", target="python -c \"import os\"")
    assert d.decision == "deny"


# --------------------------------------------------------------------------- #
# BUG-5108: pytest temp layout inside the Windows sandbox                    #
# --------------------------------------------------------------------------- #

def test_basetemp_is_a_child_that_does_not_exist_yet(tmp_path):
    scratch = str(tmp_path / "pdc-pytest-x")
    base = Path(testsel._pytest_basetemp(scratch))
    assert base.parent == Path(scratch)
    assert base != Path(scratch)
    assert not base.exists()


def test_temp_env_points_at_the_writable_scratch_dir(tmp_path):
    scratch = str(tmp_path / "pdc-pytest-x")
    env = testsel._pytest_temp_env(scratch)
    assert env == {"TMPDIR": scratch, "TMP": scratch, "TEMP": scratch}


def _capture_run_command(monkeypatch, root, command="python -m pytest -q"):
    seen: dict = {}

    def fake_run(argv, **kw):
        seen["argv"] = list(argv)
        seen["env"] = dict(kw.get("env") or {})
        seen["writable"] = tuple(kw.get("writable_dirs") or ())
        seen["scratch_existed_during_run"] = all(
            Path(p).is_dir() for p in seen["writable"])
        return 0, "1 passed", "", 0.1

    from pedacito import proc
    monkeypatch.setattr(proc, "run", fake_run)
    ok, out = testsel.run_command(root, Config(), command, timeout=60)
    return ok, out, seen


def test_run_command_gives_pytest_a_private_basetemp_in_scratch(tmp_path,
                                                                monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    ok, _out, seen = _capture_run_command(monkeypatch, root)
    assert ok is True
    assert seen["scratch_existed_during_run"] is True
    scratch = Path(seen["writable"][0])
    basetemps = [a.split("=", 1)[1] for a in seen["argv"]
                 if a.startswith("--basetemp=")]
    assert len(basetemps) == 1
    base = Path(basetemps[0])
    assert base.parent == scratch and base != scratch
    assert seen["env"]["TMP"] == str(scratch)
    assert seen["env"]["TEMP"] == str(scratch)
    assert not scratch.exists(), "scratch dir is removed after the run"


def test_tool_run_test_uses_the_same_scratch_layout(tmp_path, monkeypatch):
    from pedacito import proc, tools
    calls: list = []

    def fake_run(argv, **kw):
        calls.append((list(argv), dict(kw.get("env") or {}),
                      tuple(kw.get("writable_dirs") or ())))
        return 0, "1 passed", "", 0.1

    monkeypatch.setattr(proc, "run", fake_run)
    monkeypatch.setattr(tools, "_policy_denied", lambda *a, **k: "")
    monkeypatch.setattr(tools, "_run_gate", lambda cfg, cmd, root: "")
    monkeypatch.setattr(tools, "_emit_test_result", lambda *a, **k: None)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "test_a.py").write_text("def test_a():\n    assert True\n",
                                    encoding="utf-8")
    tools.tool_run_test(SimpleNamespace(root=root), Config(), target="test_a.py")
    runs = [c for c in calls if any(a.startswith("--basetemp=") for a in c[0])]
    assert len(runs) == 1
    argv, env, writable = runs[0]
    scratch = Path(writable[0])
    base = Path(next(a for a in argv if a.startswith("--basetemp="))
                .split("=", 1)[1])
    assert base.parent == scratch and base != scratch
    assert env["TMP"] == str(scratch) and env["TEMP"] == str(scratch)


def test_gitignore_ignores_pytest_of_trees(tmp_path):
    from pedacito import select as select_mod
    assert "pytest-of-*/" in workspace.GITIGNORE_ENTRIES
    assert "pytest-of-*/" in scaffold.STARTER_GITIGNORE.splitlines()
    (tmp_path / ".git").mkdir()
    workspace._add_to_gitignore(tmp_path)
    lines = (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "pytest-of-*/" in lines
    matcher = select_mod.Matcher.from_files(tmp_path)
    assert matcher.excluded("pytest-of-davep/pytest-0/test_x0/a.txt") is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sandbox only")
def test_windows_sandbox_pytest_writes_its_temp_tree(tmp_path):
    """A real `python -m pytest` under the Low-Integrity sandbox: tmp_path and
    tempfile subdirectories must be writable (BUG-5108)."""
    from pedacito import sandbox_win
    if not sandbox_win.probe().available:
        pytest.skip("Windows sandbox unavailable on this host")
    root = tmp_path / "proj"
    root.mkdir()
    (root / "test_temp.py").write_text(
        "import os, tempfile\n"
        "def test_tmp_path(tmp_path):\n"
        "    (tmp_path / 'a.txt').write_text('x')\n"
        "def test_nested_tempfile():\n"
        "    d = tempfile.mkdtemp()\n"
        "    os.makedirs(os.path.join(d, 'x', 'y'))\n"
        "    open(os.path.join(d, 'x', 'y', 'f.txt'), 'w').write('z')\n",
        encoding="utf-8")
    cfg = Config()
    ok, out = testsel.run_command(root, cfg, "python -m pytest -q -p no:cacheprovider",
                                  timeout=120)
    assert ok is True, out
    assert "2 passed" in out
    assert not any(p.name.startswith("pytest-of-") for p in root.iterdir())


# --------------------------------------------------------------------------- #
# BUG-5101: `new` exit reasons and run_end event                              #
# --------------------------------------------------------------------------- #

class _FakeLog:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def emit(self, kind, _full=False, **fields):
        self.events.append((kind, fields))


def _run_new_with(monkeypatch, tmp_path, *, code, issues, **kw):
    log = _FakeLog()
    monkeypatch.setattr(events_mod, "get", lambda root, cfg=None, **k: log)

    def fake_run_new_body(root, cfg, client, spec, *, issues: list, **options):
        issues.extend(to_add)
        return code

    to_add = issues
    monkeypatch.setattr(scaffold, "_run_new", fake_run_new_body)
    rc = scaffold.run_new(tmp_path, Config(), None, scaffold.Spec("demo"),
                          apply=True, **kw)
    return rc, log


def test_new_exit_1_prints_every_failing_gate(tmp_path, monkeypatch, capsys):
    rc, log = _run_new_with(
        monkeypatch, tmp_path, code=1,
        issues=[("tests", "the generated tests do not pass (pytest -q)"),
                ("entry point", "1 broken console-script target(s) remain")])
    assert rc == 1
    err = capsys.readouterr().err
    assert ("new: 2 issue(s) -- tests: the generated tests do not pass "
            "(pytest -q); entry point: 1 broken console-script target(s) "
            "remain") in err
    kinds = [k for k, _f in log.events]
    assert kinds == ["run_end"]
    fields = log.events[0][1]
    assert fields["code"] == 1
    assert [i["gate"] for i in fields["issues"]] == ["tests", "entry point"]


def test_new_exit_1_without_a_reason_still_names_a_gate(tmp_path, monkeypatch,
                                                        capsys):
    rc, log = _run_new_with(monkeypatch, tmp_path, code=1, issues=[])
    assert rc == 1
    err = capsys.readouterr().err
    assert "new: 1 issue(s) -- build: a step reported failure without detail" \
        in err
    assert log.events[0][1]["code"] == 1


def test_new_exit_0_is_quiet_and_records_run_end(tmp_path, monkeypatch, capsys):
    rc, log = _run_new_with(monkeypatch, tmp_path, code=0, issues=[])
    assert rc == 0
    assert "issue(s)" not in capsys.readouterr().err
    assert [k for k, _f in log.events] == ["run_end"]
    assert log.events[0][1]["code"] == 0


def test_new_refusal_exit_2_writes_no_run_end(tmp_path, monkeypatch, capsys):
    rc, log = _run_new_with(monkeypatch, tmp_path, code=2, issues=[])
    assert rc == 2
    assert "issue(s)" not in capsys.readouterr().err
    assert log.events == []


def test_run_new_refusal_path_exits_2_on_a_populated_directory(tmp_path):
    (tmp_path / "main.py").write_text("print('hi')\n", encoding="utf-8")
    rc = scaffold.run_new(tmp_path, Config(), None, scaffold.Spec("demo"),
                          apply=True)
    assert rc == 2


# --------------------------------------------------------------------------- #
# BUG-5102: diagnose post-build gate with one bounded repair round            #
# --------------------------------------------------------------------------- #

def _plan():
    return SimpleNamespace(project_name="demo",
                           files=[SimpleNamespace(path="main.py")])


def _gate_env(monkeypatch, results):
    calls = {"fix": 0, "diag": 0}
    queue = list(results)

    def fake_diag(root, cfg, **kw):
        calls["diag"] += 1
        return queue.pop(0)

    def fake_fix(client, cfg, idx, py_rels, name, backup_dir, label, output,
                 verbose=True):
        calls["fix"] += 1
        calls["fix_label"] = label
        calls["fix_output"] = output
        return 1

    monkeypatch.setattr(diagnostics, "run", fake_diag)
    monkeypatch.setattr(scaffold, "_fix_from_output", fake_fix)
    return calls


def test_diagnose_gate_is_quiet_when_clean(tmp_path, monkeypatch):
    calls = _gate_env(monkeypatch, [(True, "CHECK ruff: PASS (0.1s)")])
    issues: list = []
    red = scaffold._diagnose_gate(tmp_path, Config(), None, None, _plan(),
                                  verbose=False, issues=issues)
    assert red is False
    assert calls["fix"] == 0 and calls["diag"] == 1
    assert issues == []


def test_diagnose_gate_repairs_once_then_reports_what_remains(tmp_path,
                                                              monkeypatch,
                                                              capsys):
    red_report = "CHECK ruff: FAIL (0.1s)\nmain.py:1:1: F401 unused import"
    calls = _gate_env(monkeypatch, [(False, red_report), (False, red_report)])
    issues: list = []
    red = scaffold._diagnose_gate(tmp_path, Config(), None, None, _plan(),
                                  verbose=False, issues=issues)
    assert red is True
    assert calls["fix"] == 1, "exactly one bounded repair round"
    assert calls["diag"] == 2
    assert calls["fix_label"] == "pedacito diagnose"
    assert "F401" in calls["fix_output"]
    assert issues == [("diagnose", "findings remain after one repair round")]
    assert "BUILD INCOMPLETE" in capsys.readouterr().err


def test_diagnose_gate_clears_after_one_repair(tmp_path, monkeypatch):
    calls = _gate_env(monkeypatch,
                      [(False, "CHECK ruff: FAIL"), (True, "CHECK ruff: PASS")])
    issues: list = []
    red = scaffold._diagnose_gate(tmp_path, Config(), None, None, _plan(),
                                  verbose=False, issues=issues)
    assert red is False
    assert calls["fix"] == 1 and calls["diag"] == 2
    assert issues == []


def test_failed_label_names_the_file():
    assert scaffold._failed_label(("cli.py", "boom")) == "cli.py"
    assert scaffold._failed_label("tasks.py") == "tasks.py"


def test_starter_project_is_gated_by_diagnose_on_the_write_path():
    import inspect
    body = inspect.getsource(scaffold._run_new)
    assert "_diagnose_gate(" in body
    assert body.count("_diagnose_gate(") >= 2, "plain and complex paths"


# --------------------------------------------------------------------------- #
# BUG-5118: goal --json stdout is one JSON object                            #
# --------------------------------------------------------------------------- #

class _GoalStub:
    def __init__(self, cfg):
        self.cfg = cfg
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "total_tokens": 0, "reasoning_tokens": 0,
                      "cached_tokens": 0, "cache_write_tokens": 0,
                      "seconds": 0.0, "cost": 0.0}

    def check(self, warn: bool = True):
        return ""

    def warmup(self):
        return None

    def cancel(self):
        return None


def _goal_result(met=False):
    it = goal_loop.GoalIteration(
        iteration=1, task_ok=True, deterministic_green=False,
        verifier_met=None, verifier_reason="", changed_files=("app.py",),
        cost_usd=0.0, elapsed_s=0.5, failure_fingerprint="")
    return goal_loop.GoalResult(met=met, stop_reason="max_iterations",
                                iterations=(it,), total_cost_usd=0.0,
                                total_elapsed_s=0.5)


def test_goal_json_stdout_is_exactly_one_object(tmp_path, monkeypatch, capsys):
    from pedacito import index as index_mod
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("LIMIT = 10\n", encoding="utf-8")
    cfg_file = tmp_path / "user.toml"
    cfg_file.write_text("vram_gb = 8\nrefresh_summaries = 0\n"
                        "log_sessions = false\nshow_telemetry = false\n",
                        encoding="utf-8")
    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "stub-model"
    idx = index_mod.build([str(proj)], cfg, client=None, summarise=False,
                          root=proj)

    def fake_loop(root, run_cfg, client, index, spec, **kw):
        print("No further edits are needed -- the answer prose.")
        print("**What was changed** ...")
        return _goal_result()

    monkeypatch.setattr(cli, "LLMClient", _GoalStub)
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)
    monkeypatch.setattr(goal_loop, "run_goal_loop", fake_loop)
    code = cli.main(["goal", str(proj), "-c", "all tests pass",
                     "--verify", "python -m pytest -q",
                     "--max-iterations", "1", "--json",
                     "--config", str(cfg_file), "--model", "stub-model",
                     "--url", "http://127.0.0.1:9/v1"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == 1
    assert payload["stop_reason"] == "max_iterations"
    assert payload["met"] is False
    assert "answer prose" not in captured.out
    assert "answer prose" in captured.err


# --------------------------------------------------------------------------- #
# BUG-5119: diagnose names an absent TS/Rust/Go checker, exit stays 0        #
# --------------------------------------------------------------------------- #

def _no_tools(monkeypatch):
    monkeypatch.setattr(lang_gates, "_resolve_cmd", lambda name, env: None)


def test_diagnose_reports_missing_tsc_for_typescript(tmp_path, monkeypatch):
    _no_tools(monkeypatch)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "format.ts").write_text("const count: number = ;\n",
                                                encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    ok, report = diagnostics.run(tmp_path, Config())
    assert ok is True
    assert "CHECK tsc: UNAVAILABLE (not installed)" in report
    assert "CHECK eslint: UNAVAILABLE (not installed)" in report


def test_diagnose_reports_missing_cargo_and_go(tmp_path, monkeypatch):
    _no_tools(monkeypatch)
    (tmp_path / "Cargo.toml").write_text("[package]\nname='x'\n",
                                         encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "lib.rs").write_text("pub fn f() {}\n", encoding="utf-8")
    (tmp_path / "go.mod").write_text("module x\n", encoding="utf-8")
    (tmp_path / "main.go").write_text("package main\n", encoding="utf-8")
    ok, report = diagnostics.run(tmp_path, Config())
    assert ok is True
    assert "CHECK cargo check: UNAVAILABLE (not installed)" in report
    assert "CHECK go vet: UNAVAILABLE (not installed)" in report


def test_diagnose_python_project_has_no_toolchain_line(tmp_path, monkeypatch):
    _no_tools(monkeypatch)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n",
                                             encoding="utf-8")
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    ok, report = diagnostics.run(tmp_path, Config(), files=["main.py"])
    assert ok is True
    assert not [ln for ln in report.splitlines() if "UNAVAILABLE" in ln]
    assert not [ln for ln in report.splitlines() if ln.startswith("CHECK tsc")]


def test_missing_lang_tools_is_empty_without_language_files(tmp_path,
                                                            monkeypatch):
    _no_tools(monkeypatch)
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    assert diagnostics._missing_lang_tools(tmp_path, ["main.py"]) == []
    assert diagnostics._missing_lang_tools(tmp_path, []) == []
