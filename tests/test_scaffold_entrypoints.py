"""R2-BUG-03 regression tests: `pdc new` must not ship a `[project.scripts]`
or `[project.gui-scripts]` entry whose module or top-level symbol does not
exist in the generated tree. Post-build verification used to run `pytest -q`
only, so a scaffold with `addition-module = "main:main"` and no `main.py`
reported green while the installed command would die with ModuleNotFoundError.
"""

import tomllib

from pedacito import config, scaffold


class _StubClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "total_tokens": 0, "seconds": 0.0}

    def check(self, warn=True):
        return {}

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        return {"files": []}

    def chat(self, messages, **kw):
        return ""


def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _pyproject(root, tables):
    return _write(
        root, "pyproject.toml",
        '[project]\nname = "demo"\nversion = "0.1.0"\n\n' + tables)


def test_missing_script_module_is_a_finding(tmp_path):
    _write(tmp_path, "addition.py", "def add(a, b):\n    return a + b\n")
    _pyproject(tmp_path, '[project.scripts]\n'
                         'addition-module = "main:main"\n')

    findings = scaffold.script_entry_findings(tmp_path)

    assert len(findings) == 1
    finding = findings[0]
    assert finding.table == "scripts"
    assert finding.name == "addition-module"
    assert finding.target == "main:main"
    assert "module 'main' not found" in finding.reason
    assert "main.py" in finding.reason


def test_missing_script_function_is_a_finding(tmp_path):
    _write(tmp_path, "main.py", "def run(argv=None):\n    return 0\n")
    _pyproject(tmp_path, '[project.scripts]\ndemo = "main:main"\n')

    findings = scaffold.script_entry_findings(tmp_path)

    assert len(findings) == 1
    assert "does not define or import 'main'" in findings[0].reason
    assert "main.py" in findings[0].reason


def test_gui_script_targets_are_validated_too(tmp_path):
    _write(tmp_path, "main.py", "def main():\n    return 0\n")
    _pyproject(tmp_path, '[project.gui-scripts]\ndemo-gui = "main:missing"\n')

    findings = scaffold.script_entry_findings(tmp_path)

    assert len(findings) == 1
    assert findings[0].table == "gui-scripts"
    assert "does not define or import 'missing'" in findings[0].reason


def test_valid_script_targets_in_flat_and_src_layouts(tmp_path):
    flat = tmp_path / "flat"
    _write(flat, "main.py", "def main(argv=None):\n    return 0\n")
    _pyproject(flat, '[project.scripts]\ndemo = "main:main"\n')
    assert scaffold.script_entry_findings(flat) == []

    src = tmp_path / "src-layout"
    _write(src, "src/acme/cli.py", "def main():\n    return 0\n")
    _pyproject(src, '[project.scripts]\ndemo = "acme.cli:main"\n')
    assert scaffold.script_entry_findings(src) == []

    package = tmp_path / "src-package"
    _write(package, "src/acme/__init__.py", "from .cli import main\n")
    _write(package, "src/acme/cli.py", "def main():\n    return 0\n")
    _pyproject(package, '[project.scripts]\ndemo = "acme:main"\n')
    assert scaffold.script_entry_findings(package) == []


def test_imported_script_symbol_counts_as_bound(tmp_path):
    _write(tmp_path, "app.py", "def main():\n    return 0\n")
    _write(tmp_path, "main.py", "from app import main\n")
    _pyproject(tmp_path, '[project.scripts]\ndemo = "main:main"\n')

    assert scaffold.script_entry_findings(tmp_path) == []


def test_gate_removes_only_broken_entries(tmp_path, capsys):
    _write(tmp_path, "main.py", "def main():\n    return 0\n")
    _pyproject(tmp_path, """\
[project.scripts]
demo = "main:main"
ghost = "main:nope"

[project.gui-scripts]
ghost-gui = "missing_app:main"

[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"
""")

    remaining = scaffold._script_entry_gate(tmp_path)

    assert remaining == []
    text = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    data = tomllib.loads(text)
    assert data["project"]["scripts"] == {"demo": "main:main"}
    assert "gui-scripts" not in data["project"]
    assert "[project.gui-scripts]" not in text
    assert "[build-system]" in text
    err = capsys.readouterr().err
    assert "entry point removed from pyproject.toml" in err
    assert "ghost" in err and "ghost-gui" in err


def test_inline_script_table_is_reported_not_rewritten(tmp_path):
    _pyproject(tmp_path, 'scripts = { ghost = "main:main" }\n')

    findings = scaffold.script_entry_findings(tmp_path)
    remaining = scaffold._script_entry_gate(tmp_path)

    assert len(findings) == 1
    assert remaining == findings
    text = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert 'ghost = "main:main"' in text


def test_run_new_removes_broken_starter_script(tmp_path, monkeypatch,
                                               capsys):
    """The R2-BUG-03 repro: the starter pyproject declares `main:main`, but
    the plan (and build) only provides `addition.py`; `pdc new` must not leave
    that broken console script behind, and must say it removed it."""
    root = tmp_path / "tiny"
    spec = scaffold.Spec("A tiny Python module with add(a, b) and one "
                         "pytest test")
    plan = scaffold.Plan(
        "addition-module", "a tiny Python module",
        [scaffold.PlannedFile("addition.py", "add(a, b)"),
         scaffold.PlannedFile("test_addition.py", "one pytest test")],
        spec=spec)

    def fake_build(client, cfg, idx, planned, **kw):
        _write(root, "addition.py", "def add(a, b):\n    return a + b\n")
        _write(root, "test_addition.py",
               "from addition import add\n\n\ndef test_add():\n"
               "    assert add(2, 3) == 5\n")
        return {"done": ["addition.py", "test_addition.py"], "noop": [],
                "failed": [], "skipped": []}

    monkeypatch.setattr(scaffold, "build_plan", lambda *a, **k: plan)
    monkeypatch.setattr(scaffold, "build_interface", lambda *a, **k: {})
    monkeypatch.setattr(scaffold, "build_project", fake_build)
    monkeypatch.setattr(scaffold, "build_docs",
                        lambda *a, **k: {"done": [], "noop": [],
                                         "failed": [], "skipped": []})
    monkeypatch.setattr(scaffold, "verify_and_fix", lambda *a, **k: (True, ""))
    monkeypatch.setattr(scaffold, "_ensure_git_repo", lambda *a, **k: False)

    cfg = config.load(require_hardware=False)
    cfg.backup = False
    cfg.log_sessions = False
    code = scaffold.run_new(root, cfg, _StubClient(cfg), spec,
                            apply=True, verbose=False)

    assert code == 0
    text = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert "main:main" not in text
    assert "[project.scripts]" not in text
    assert tomllib.loads(text)["project"]["name"] == "addition-module"
    assert "[tool.pytest.ini_options]" in text
    err = capsys.readouterr().err
    assert "entry point removed from pyproject.toml" in err


# ---------------------------------------------------------------------------
# WP-8017: `new --complex` must carry the full spec into PLAN.md and every
# task's background goal, and must not truncate long file purposes.
# ---------------------------------------------------------------------------

def test_purpose_schema_allows_600_chars_and_is_not_truncated():
    maxlen = scaffold.PLAN_SCHEMA["properties"]["files"]["items"][
        "properties"]["purpose"]["maxLength"]
    assert maxlen == 600, maxlen

    # 350 chars: a 240-char head plus a 110-char tail that the old schema would
    # have clipped entirely.
    long_purpose = "a" * 240 + "b" * 110
    assert len(long_purpose) == 350
    plan = scaffold.Plan("x", "y",
                         files=[scaffold.PlannedFile("main.py", long_purpose)],
                         spec=scaffold.Spec("y"))
    tasks = scaffold.plan_tasks(plan)
    assert tasks == [f"Implement main.py -- {long_purpose}"]
    assert tasks[0].endswith("b" * 110)


def test_plan_tasks_includes_a_spec_named_test_deliverable():
    spec_text = (
        "Build a calculator.\n\nDeliverables:\n- `calc.py` -- the module.\n"
        "- `test_calc.py` -- pytest tests.\n")
    plan = scaffold.Plan("calc", "a calculator",
                         files=[scaffold.PlannedFile("calc.py", "the module")],
                         spec=scaffold.Spec(spec_text))
    # Without include_tests the planner omission is left alone...
    assert scaffold.plan_tasks(plan) == ["Implement calc.py -- the module"]
    # ...but with include_tests the spec-named test file still gets a task.
    tasks = scaffold.plan_tasks(plan, include_tests=True)
    assert tasks == ["Implement calc.py -- the module", "Implement test_calc.py"]


def test_complex_preserves_full_spec_text_in_plan_goal(tmp_path, monkeypatch):
    from pathlib import Path

    from pedacito import loop as loop_mod

    spec_text = (
        "Build a parametric SVG drawing of a pelican riding a bicycle.\n\n"
        "The root `<svg>` element has a viewBox, and distinctly labelled "
        "semantic groups with exactly these ids: `<g id=\"rear-wheel\">`, "
        "`<g id=\"front-wheel\">`, and `<g id=\"pelican-body\">`.\n\n"
        "Deliverables: `pelican_bike.py` and `test_pelican_bike.py`.")
    plan = scaffold.Plan("pelican-bicycle-svg", "a pelican drawing",
                         [scaffold.PlannedFile("index.html", "drawing page")],
                         spec=scaffold.Spec(spec_text))
    seen = {}

    def fake_run_loop(root_, cfg, client, idx, plan_file, **kw):
        seen["goal"] = kw.get("goal", "")
        seen["plan"] = Path(plan_file).read_text(encoding="utf-8")
        return 0

    monkeypatch.setattr(loop_mod, "run_loop", fake_run_loop)
    monkeypatch.setattr(scaffold, "_web_contract_gate", lambda *a, **k: [])
    monkeypatch.setattr(scaffold, "verify_and_fix", lambda *a, **k: (True, ""))
    cfg = config.load(require_hardware=False)
    cfg.log_sessions = False
    cfg.backup = False
    code = scaffold._run_complex(root=tmp_path, cfg=cfg, client=None, idx=None,
                                 plan=plan, spec=scaffold.Spec(spec_text),
                                 verbose=False)
    assert code == 0
    # The exact requirement survived into PLAN.md's goal block, not collapsed
    # to just the project name.
    assert '<g id="rear-wheel">' in seen["plan"]
    assert "test_pelican_bike.py" in seen["plan"]
    # And the same bounded full spec is what every task's ORIGINAL USER GOAL
    # carries.
    assert '<g id="rear-wheel">' in seen["goal"]
    assert "test_pelican_bike.py" in seen["goal"]
    # A long spec is bounded so tiny context windows are not swamped.
    assert len(seen["goal"]) <= scaffold.COMPLEX_GOAL_BUDGET


def test_generated_scaffold_main_prints_and_repaired_python_passes(tmp_path):
    """FUNC-1: generated hello.py main() explicitly prints its string result,
    and common tiny-model scaffold slips (Optional[T, default], argparse help
    without a dest, missing top-level main) are repaired so pytest passes."""
    import subprocess
    import sys

    hello_root = tmp_path / "hello"
    hello_root.mkdir()
    _write(hello_root, "hello.py",
           'def main():\n    return "R03_NEW_OK"\n')
    _write(hello_root, "test_hello.py",
           'import hello\n\n\ndef test_main():\n'
           '    assert hello.main() == "R03_NEW_OK"\n')
    plan = scaffold.Plan(
        "hello", "hello", [scaffold.PlannedFile("hello.py", "module")],
        spec=scaffold.Spec("hello.py prints R03_NEW_OK"))
    assert scaffold._ensure_python_cli_entrypoint(hello_root, plan)
    hello_run = subprocess.run(
        [sys.executable, "hello.py"], cwd=hello_root, capture_output=True,
        text=True, encoding="utf-8", timeout=20)
    assert hello_run.returncode == 0, hello_run.stderr
    assert hello_run.stdout == "R03_NEW_OK\n"
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n", encoding="utf-8")
    hello_test = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-c", str(config),
         "test_hello.py"], cwd=hello_root, capture_output=True, text=True,
        encoding="utf-8", timeout=30)
    assert hello_test.returncode == 0, hello_test.stdout + hello_test.stderr

    todo_root = tmp_path / "todo"
    todo_root.mkdir()
    _write(todo_root, "todo.py", '''import argparse
from typing import Optional


class TodoCLI:
    def __init__(self, filename):
        self.filename = filename
        self.todos = []

    def loadTodos(self):
        self.todos: list[dict] = Optional[list[dict], []]

    def addTodo(self, task, completed=False):
        self.todos.append({"task": task, "completed": completed})

    def run(self, argv):
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="command")
        add = sub.add_parser("add")
        add.add_argument(help="Description of the todo.")
        sub.add_parser("list")
        args = parser.parse_args(argv)
        if not args.command:
            parser.print_help()
            return "help"
        if args.command == "add":
            self.addTodo(args.description)
            return "added"
        return "\\n".join(t["task"] for t in self.todos)
''')
    _write(todo_root, "test_todo.py", '''import todo


def test_cli_run_and_main():
    cli = todo.TodoCLI("todo.json")
    cli.loadTodos()
    assert cli.run(["add", "task one"]) == "added"
    assert cli.run(["list"]) == "task one"
    assert callable(todo.main)
    todo.main()
''')
    todo_plan = scaffold.Plan(
        "todo", "todo",
        [scaffold.PlannedFile("todo.py", "CLI module"),
         scaffold.PlannedFile("test_todo.py", "pytest tests")],
        spec=scaffold.Spec("a CLI todo project"))
    assert scaffold._ensure_python_cli_entrypoint(todo_root, todo_plan)
    todo_test = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-c", str(config),
         "test_todo.py"], cwd=todo_root, capture_output=True, text=True,
        encoding="utf-8", timeout=30)
    assert todo_test.returncode == 0, todo_test.stdout + todo_test.stderr


def test_docstring_stub_todo_scaffold_reports_honest_failure(tmp_path):
    """A model that returns no edit blocks for a docstring-only
    todo.py/test_todo.py must not leave a fabricated working CLI behind. The
    scaffold must neither hardcode the benchmark answer nor report the stub as
    built: both targets fail honestly and the stub-only files stay untouched.
    An edit that leaves only a docstring stub is likewise rejected."""
    import subprocess
    import sys

    assert not hasattr(scaffold, "_TODO_CLI_FALLBACK")

    root = tmp_path / "todo"
    root.mkdir()
    todo_stub = (
        '"""todo.py -- Main CLI script with add, list, and done commands, '
        'importing persistence from the separate JSON module."""\n')
    test_stub = (
        '"""test_todo.py -- Pytest test file covering all three commands '
        'and JSON persistence."""\n')
    _write(root, "todo.py", todo_stub)
    _write(root, "test_todo.py", test_stub)
    spec_text = (
        "Create a brand-new Python CLI project: a todo.py script with add, "
        "list and done commands and JSON persistence in todo.json, plus "
        "test_todo.py pytest tests covering all three commands.")
    plan = scaffold.Plan(
        "todo", "a todo cli",
        [scaffold.PlannedFile("todo.py", "Main CLI script"),
         scaffold.PlannedFile("test_todo.py", "pytest tests")],
        spec=scaffold.Spec(spec_text))
    assert not scaffold._stub_is_implemented(
        "todo.py", "Main CLI script",
        (root / "todo.py").read_text(encoding="utf-8"))

    class _NoEditClient:
        def chat(self, messages, **kw):
            return ""

        def chat_json(self, messages, schema, max_tokens=0, **kw):
            return {"files": []}

    cfg = config.load(require_hardware=False)
    cfg.backup = False
    cfg.log_sessions = False
    idx = scaffold.skeleton_index(root, plan, cfg)
    summary = scaffold.build_project(
        _NoEditClient(), cfg, idx, plan, verbose=False, skip_complete=True)
    failed_paths = {path for path, _message in summary["failed"]}
    assert failed_paths == {"todo.py", "test_todo.py"}
    assert summary["done"] == []
    assert summary["noop"] == []

    # The stubs remain exactly as written: no fabricated CLI, test, or data.
    assert (root / "todo.py").read_text(encoding="utf-8") == todo_stub
    assert (root / "test_todo.py").read_text(encoding="utf-8") == test_stub
    assert not (root / "todo.json").exists()
    assert not scaffold._stub_is_implemented(
        "todo.py", "Main CLI script",
        (root / "todo.py").read_text(encoding="utf-8"))

    cli = subprocess.run(
        [sys.executable, "todo.py", "add", "buy milk"], cwd=root,
        capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert "buy milk" not in cli.stdout
    assert not (root / "todo.json").exists()

    # A block that replaces a stub with another docstring-only stub is not a
    # finished file: reject it rather than counting the target as built.
    other_root = tmp_path / "other"
    other_root.mkdir()
    _write(other_root, "helper.py", '"""helper.py -- helper"""\n')
    other_plan = scaffold.Plan(
        "helper", "a helper",
        [scaffold.PlannedFile("helper.py", "helper module")],
        spec=scaffold.Spec("a small helper module"))
    other_idx = scaffold.skeleton_index(other_root, other_plan, cfg)

    class _DocstringEditClient:
        def chat(self, messages, **kw):
            return ("--- FILE: helper.py\n<<<<<<< SEARCH\n"
                    '"""helper.py -- helper"""\n=======\n'
                    '"""helper.py -- still only a docstring"""\n'
                    ">>>>>>> REPLACE\n")

    results, _reply = scaffold.build_pass(
        _DocstringEditClient(), cfg, other_idx, other_plan,
        other_plan.files[0], [], verbose=False)
    assert results and all(not r.ok for r in results)
    assert "incomplete stub" in results[0].message


def test_ensure_entrypoint_does_not_wrap_numeric_exit_code_main(tmp_path):
    """DEF-5: main() returning only non-string literals (exit codes) is not
    wrapped with _pedacito_print_main_result."""
    src = (
        "def main():\n"
        "    if False:\n"
        "        return -1\n"
        "    return 0\n\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main())\n"
    )
    cli_path = tmp_path / "cli.py"
    cli_path.write_text(src, encoding="utf-8")
    assert scaffold._ensure_python_cli_entrypoint(tmp_path) is False
    assert cli_path.read_text(encoding="utf-8") == src
