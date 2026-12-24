"""v0.8.4 overnight-dogfood regressions for `pdc new` scaffolding.

CLI-03: `_explicit_spec_files` must not turn code snippets/prose into planned
files, nor add a root-level `main.js` beside a planned `src/main.js`.
CLI-02: the interface-contract prompt names the plan's real language instead of
telling a JS/TS project that bodies must be `pass`.
CLI-04: an explicit/`auto_verify` test command is skipped during `pdc new`
while the fresh scaffold has no test file for the runner to collect.
"""

from pedacito import config, scaffold


class _StubClient:
    """Plans a fixed file list; returns empty interface/build replies."""

    def __init__(self, files=None):
        self.files = files or []
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "total_tokens": 0, "seconds": 0.0}

    def check(self, warn=True):
        return {}

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        return {"project_name": "demo", "summary": "a demo",
                "files": self.files}

    def chat(self, messages, **kw):
        return ""


def _cfg():
    cfg = config.load(require_hardware=False)
    cfg.backup = False
    cfg.log_sessions = False
    cfg.log_events = False
    return cfg


def _plan(paths):
    return scaffold.Plan(
        "demo", "a demo",
        [scaffold.PlannedFile(p, "purpose") for p in paths],
        spec=scaffold.Spec("a demo project"))


# ---------------------------------------------------------------- CLI-03 ----
def test_explicit_spec_files_reject_command_and_html_snippets():
    text = ('Start it with `"start": "python3 -m http.server 8080"` and put '
            '<script type="module" src="src/main.js"></script> in the page.')
    assert scaffold._explicit_spec_files(text) == []


def test_explicit_spec_files_keep_real_backtick_order():
    text = "Build `core.py`, `main.py` and `test_core.py`."
    assert scaffold._explicit_spec_files(text) == [
        "core.py", "main.py", "test_core.py"]


def test_bare_filenames_only_count_in_a_file_list_context():
    prose = "The browser loads main.js when the page opens."
    assert scaffold._explicit_spec_files(prose) == []

    listed = ("Files:\n"
              "- index.html\n"
              "- src/main.js\n"
              "- styles.css\n")
    assert scaffold._explicit_spec_files(listed) == [
        "index.html", "src/main.js", "styles.css"]


def test_bare_basename_does_not_duplicate_a_prefixed_path():
    text = "Files:\n- src/main.js\n- main.js\n- tests/main.test.js\n"
    assert scaffold._explicit_spec_files(text) == [
        "src/main.js", "tests/main.test.js"]

    assert scaffold._explicit_spec_files(
        "Files:\n- main.js\n", ["src/main.js"]) == []


def test_explicit_spec_files_reject_unsafe_or_snippet_shaped_tokens():
    text = ("Use `--out=main.js`, `../escape.py`, `/etc/passwd`, `-bad.py`, "
            "`main.py.` and `http.server`.")
    assert scaffold._explicit_spec_files(text) == []


def test_build_plan_does_not_add_a_root_level_duplicate(tmp_path):
    client = _StubClient([{"path": "src/main.js", "purpose": "entry"}])
    spec = scaffold.Spec("A web page. Files:\n- src/main.js\n- main.js\n")
    plan = scaffold.build_plan(spec, client, _cfg(), tmp_path, verbose=False)
    paths = [f.path for f in plan.files]
    assert "src/main.js" in paths
    assert "main.js" not in paths


# ---------------------------------------------------------------- CLI-02 ----
def test_interface_prompt_matches_a_javascript_plan(tmp_path):
    plan = _plan(["index.html", "src/main.js"])
    client = _StubClient([])
    calls = []
    original = client.chat_json

    def record(messages, schema, max_tokens=0, **kw):
        calls.append(messages)
        return original(messages, schema, max_tokens=max_tokens, **kw)

    client.chat_json = record
    scaffold.build_interface(plan, client, _cfg(), verbose=False)

    system = calls[0][0]["content"]
    assert "JavaScript" in system
    assert "Bodies must be `pass`" not in system
    assert "not implemented" in system


def test_interface_prompt_keeps_python_contract_for_python_plans(tmp_path):
    plan = _plan(["main.py", "tests/test_main.py"])
    client = _StubClient([])
    calls = []
    original = client.chat_json

    def record(messages, schema, max_tokens=0, **kw):
        calls.append(messages)
        return original(messages, schema, max_tokens=max_tokens, **kw)

    client.chat_json = record
    scaffold.build_interface(plan, client, _cfg(), verbose=False)

    assert calls[0][0]["content"] == scaffold.INTERFACE_SYSTEM
    assert "Bodies must be `pass`" in scaffold.INTERFACE_SYSTEM


def test_interface_prompt_covers_go_rust_web_and_mixed_plans():
    assert "Go project" in scaffold._interface_system(_plan(["main.go"]))
    assert "Rust project" in scaffold._interface_system(_plan(["src/main.rs"]))
    assert "HTML/CSS" in scaffold._interface_system(_plan(["index.html"]))
    mixed = scaffold._interface_system(_plan(["main.py", "src/app.js"]))
    assert "multi-language" in mixed


# ---------------------------------------------------------------- CLI-04 ----
def test_test_command_guard_recognises_the_common_runners(tmp_path):
    for cmd in ("npm test", "pytest", "python -m pytest -q", "node --test",
                "cargo test", "go test ./..."):
        assert scaffold._test_command_has_no_tests(tmp_path, cmd), cmd
    for cmd in ("make check", "python -c 'import main'", "ruff check ."):
        assert not scaffold._test_command_has_no_tests(tmp_path, cmd), cmd


def test_test_command_guard_sees_existing_test_files(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "app.test.js").write_text("// test\n",
                                                   encoding="utf-8")
    assert not scaffold._test_command_has_no_tests(tmp_path, "npm test")

    rust = tmp_path / "rust"
    (rust / "tests").mkdir(parents=True)
    (rust / "tests" / "cli.rs").write_text("#[test]\nfn t() {}\n",
                                           encoding="utf-8")
    assert not scaffold._test_command_has_no_tests(rust, "cargo test")

    go = tmp_path / "go"
    go.mkdir()
    (go / "main_test.go").write_text("package main\n", encoding="utf-8")
    assert not scaffold._test_command_has_no_tests(go, "go test ./...")


def _stub_new_build(monkeypatch):
    monkeypatch.setattr(scaffold, "build_interface", lambda *a, **k: {})
    monkeypatch.setattr(scaffold, "build_project", lambda *a, **k: {
        "done": [], "noop": [], "failed": [], "skipped": [], "capped": False,
        "aborted": False})
    monkeypatch.setattr(scaffold, "build_docs", lambda *a, **k: {
        "done": [], "noop": [], "failed": [], "skipped": []})
    monkeypatch.setattr(scaffold, "_web_contract_gate", lambda *a, **k: [])
    monkeypatch.setattr(scaffold, "_diagnose_gate", lambda *a, **k: False)
    monkeypatch.setattr(scaffold, "_script_entry_gate", lambda *a, **k: [])
    # These CLI-04 tests stub the build, so the scaffold writes only header
    # stubs; the TUI-02 assertion/parse gate is covered separately.
    monkeypatch.setattr(scaffold, "_scaffold_write_gate", lambda *a, **k: [])


def test_new_skips_explicit_npm_test_without_test_files(tmp_path, monkeypatch,
                                                       capsys):
    _stub_new_build(monkeypatch)
    monkeypatch.setattr(scaffold, "build_plan",
                        lambda *a, **k: _plan(["index.html", "src/main.js"]))
    calls = []
    monkeypatch.setattr(
        scaffold, "verify_and_fix",
        lambda *a, **k: calls.append(k.get("explicit_cmd")) or (True, ""))

    root = tmp_path / "web"
    code = scaffold.run_new(root, _cfg(), _StubClient(),
                            scaffold.Spec("a web page"),
                            apply=True, verify="npm test", verbose=True)

    assert code == 0
    assert calls == []
    err = capsys.readouterr().err
    assert "no test files exist on disk yet" in err and "npm test" in err


def test_new_runs_verify_once_a_test_file_exists(tmp_path, monkeypatch):
    _stub_new_build(monkeypatch)
    monkeypatch.setattr(
        scaffold, "build_plan",
        lambda *a, **k: _plan(["index.html", "src/main.js",
                               "tests/app.test.js"]))
    calls = []
    monkeypatch.setattr(
        scaffold, "verify_and_fix",
        lambda *a, **k: calls.append(k.get("explicit_cmd")) or (True, ""))

    root = tmp_path / "web"
    code = scaffold.run_new(root, _cfg(), _StubClient(),
                            scaffold.Spec("a web page"),
                            apply=True, verify="npm test", verbose=False)

    assert code == 0
    assert calls == ["npm test"]


def test_complex_does_not_hand_a_missing_test_command_to_the_loop(
        tmp_path, monkeypatch):
    from pedacito import loop
    from pedacito import plan as plan_mod
    root = tmp_path / "web"
    root.mkdir()
    plan = _plan(["src/main.js"])
    seen = {}

    def fake_loop(root_, cfg, client, idx_, plan_file, **kw):
        seen["verify"] = kw.get("verify")
        seen["verify_final"] = kw.get("verify_final")
        return 0

    monkeypatch.setattr(loop, "run_loop", fake_loop)
    monkeypatch.setattr(plan_mod, "gate_plan", lambda *a, **k: None)
    monkeypatch.setattr(scaffold, "_web_contract_gate", lambda *a, **k: [])
    monkeypatch.setattr(scaffold, "_script_entry_gate", lambda *a, **k: [])
    monkeypatch.setattr(scaffold, "build_docs", lambda *a, **k: {
        "done": [], "noop": [], "failed": [], "skipped": []})
    monkeypatch.setattr(scaffold, "verify_and_fix", lambda *a, **k: (True, ""))

    code = scaffold._run_complex(root, _cfg(), None, None, plan, plan.spec,
                                 verify="npm test", verbose=False)

    assert code == 0
    assert seen["verify"] == ""
    assert seen["verify_final"] is False


# ------------------------------------------------------------ TUI-01/TUI-02
def test_scaffold_write_gate_strips_self_path_and_accepts_clean_files(tmp_path):
    plan = _plan(["index.html", "src/main.js", "tests/app.test.js"])
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / "index.html").write_text(
        "index.html\n<!DOCTYPE html>\n", encoding="utf-8")
    (tmp_path / "src" / "main.js").write_text(
        "src/main.js\nconst app = document.querySelector('#app');\n",
        encoding="utf-8")
    (tmp_path / "tests" / "app.test.js").write_text(
        "const assert = require('node:assert');\nassert.ok(true);\n",
        encoding="utf-8")

    issues = scaffold._scaffold_write_gate(tmp_path, plan, _cfg(),
                                           verbose=False)
    assert issues == []
    # the self-path echo line was stripped from disk
    assert (tmp_path / "index.html").read_text(
        encoding="utf-8") == "<!DOCTYPE html>\n"
    assert (tmp_path / "src" / "main.js").read_text(
        encoding="utf-8") == "const app = document.querySelector('#app');\n"


def test_scaffold_write_gate_flags_broken_package_json(tmp_path):
    plan = _plan(["package.json"])
    (tmp_path / "package.json").write_text(
        "package.json\n{not valid json}\n", encoding="utf-8")
    issues = scaffold._scaffold_write_gate(tmp_path, plan, _cfg(),
                                           verbose=False)
    assert any("package.json" in i and "JSON" in i for i in issues)


def test_scaffold_write_gate_flags_broken_pyproject_toml(tmp_path):
    plan = _plan(["pyproject.toml", "main.py"])
    (tmp_path / "main.py").write_text("def main():\n    return 0\n",
                                      encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndescription = "\\"\n', encoding="utf-8")
    issues = scaffold._scaffold_write_gate(tmp_path, plan, _cfg(),
                                           verbose=False)
    assert any("pyproject.toml" in i and "TOML" in i for i in issues)


def test_apply_skeleton_escapes_special_pyproject_description(tmp_path):
    import tomllib
    spec_text = 'Build a "quoted"\\path tool.\n'
    plan = scaffold.Plan(
        "demo", "", [scaffold.PlannedFile("main.py", "entry")],
        spec=scaffold.Spec(spec_text))
    scaffold.apply_skeleton(tmp_path, plan, dry_run=False, verbose=False)
    data = tomllib.loads((tmp_path / "pyproject.toml").read_text(
        encoding="utf-8"))
    assert data["project"]["description"] == 'Build a "quoted"\\path tool'


def test_interface_and_completeness_reject_bare_self_path_stubs(tmp_path):
    class Stub:
        def chat_json(self, messages, schema, max_tokens=0, **kw):
            return {"files": [
                {"path": "calc.py", "code": "calc.py"},
                {"path": "test_calc.py", "code": "test_calc.py"},
            ]}

    plan = _plan(["calc.py", "test_calc.py"])
    assert scaffold.build_interface(plan, Stub(), _cfg(), verbose=False) == {}
    assert not scaffold._stub_is_implemented("calc.py", "", "calc.py")
    assert not scaffold._stub_is_implemented("test_calc.py", "",
                                             "test_calc.py")


def test_scaffold_write_gate_flags_comment_only_test_stub(tmp_path):
    plan = _plan(["tests/logic.test.js"])
    (tmp_path / "tests").mkdir(parents=True)
    (tmp_path / "tests" / "logic.test.js").write_text("// nothing here\n",
                                                       encoding="utf-8")
    issues = scaffold._scaffold_write_gate(tmp_path, plan, _cfg(),
                                           verbose=False)
    assert any("tests/logic.test.js" in i for i in issues)


def test_scaffold_strip_leading_self_path_is_reusable():
    assert scaffold._strip_leading_self_path(
        "package.json", "package.json\n{\"name\": \"x\"}\n") == \
        "{\"name\": \"x\"}\n"


# ---------------------------------------------------------------- CLI-01 ----
def test_validate_package_json_rejects_misplaced_test_and_missing_fields():
    broken = '{"test": "node --test tests/*.test.js"}\n'
    issues = scaffold._validate_package_json(broken)
    assert any('"name"' in i for i in issues)
    assert any('"description"' in i for i in issues)
    assert any('top-level "test"' in i for i in issues)


def test_validate_package_json_accepts_a_complete_manifest():
    good = scaffold.starter_package_json("demo", "a demo project")
    assert scaffold._validate_package_json(good) == []


def test_validate_package_json_requires_a_test_script_when_scripts_present():
    no_test = ('{"name": "demo", "description": "a demo", '
               '"scripts": {"start": "node main.js"}}\n')
    issues = scaffold._validate_package_json(no_test, has_tests=True)
    assert any('"test" command' in i for i in issues)


def test_scaffold_write_gate_flags_misplaced_test_manifest(tmp_path):
    plan = _plan(["src/main.js", "tests/app.test.js"])
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "main.js").write_text("// main\n", encoding="utf-8")
    (tmp_path / "tests" / "app.test.js").write_text(
        "const assert = require('node:assert');\nassert.ok(true);\n",
        encoding="utf-8")
    (tmp_path / "package.json").write_text(
        '{"test": "node --test tests/*.test.js"}\n', encoding="utf-8")
    issues = scaffold._scaffold_write_gate(tmp_path, plan, _cfg(),
                                           verbose=False)
    assert any("package.json" in i for i in issues)


# ---------------------------------------------------------------- CLI-03 ----
def test_run_new_no_git_skips_git_init(tmp_path, monkeypatch, capsys):
    _stub_new_build(monkeypatch)
    monkeypatch.setattr(scaffold, "build_plan",
                        lambda *a, **k: _plan(["main.py"]))
    called = []
    monkeypatch.setattr(scaffold, "_ensure_git_repo",
                        lambda root: called.append(root) or True)

    root = tmp_path / "proj"
    code = scaffold.run_new(root, _cfg(), _StubClient(),
                            scaffold.Spec("a python cli"),
                            apply=True, no_git=True, verbose=False)
    assert code == 0
    assert called == []          # no git init was attempted


def test_run_new_defaults_to_git_init(tmp_path, monkeypatch):
    _stub_new_build(monkeypatch)
    monkeypatch.setattr(scaffold, "build_plan",
                        lambda *a, **k: _plan(["main.py"]))
    called = []
    monkeypatch.setattr(scaffold, "_ensure_git_repo",
                        lambda root: called.append(root) or True)

    root = tmp_path / "proj"
    code = scaffold.run_new(root, _cfg(), _StubClient(),
                            scaffold.Spec("a python cli"),
                            apply=True, verbose=False)
    assert code == 0
    assert called == [root]
