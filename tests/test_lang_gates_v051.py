"""WP-5105: non-Python deterministic gates (TS/JS, Rust, Go) & starter manifests.

Offline tests: every tool execution is mocked (`lang_gates.proc.run` /
`lang_gates._which`), while the real parsers run over canned tsc / biome /
eslint / cargo-NDJSON / go-vet output. Also pins baseline diffing, path
normalisation, impacted-test narrowing (vitest/jest/cargo/go), the starter
manifest generators, and the diagnostics / loop wiring.
"""
from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import diagnostics, lang_gates, scaffold, testsel  # noqa: E402
from pedacito import index as index_mod  # noqa: E402
from pedacito import loop  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.lang_gates import GateResult, LangDiagnostic  # noqa: E402


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _patch_tools(monkeypatch, available, responses):
    """Mock tool resolution + execution. `available` is the set of tool names
    that resolve; `responses` maps an argv marker to (returncode, output)."""
    monkeypatch.setattr(
        lang_gates, "_which",
        lambda name, *, environment=None:
            ("/usr/bin/" + name) if name in available else "")
    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        joined = " ".join(str(a) for a in argv)
        for marker, resp in responses.items():
            if marker in joined:
                rc, out = resp
                return rc, out, "", 0.05
        return 0, "", "", 0.05

    monkeypatch.setattr(lang_gates.proc, "run", fake_run)
    return calls


def _proj(tmp_path, files):
    root = tmp_path / "proj"
    for rel, text in files.items():
        _w(root, rel, text)
    cfg = Config()
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx, cfg


# --------------------------------------------------------------- dataclasses --

def test_identity_is_line_number_independent():
    a = LangDiagnostic("ts", "tsc", "src/app.ts", 12, 5, "TS2322", "error",
                       "mismatched types")
    b = LangDiagnostic("ts", "tsc", "src/app.ts", 99, 1, "TS2322", "error",
                       "mismatched types")
    assert a.identity() == b.identity()
    assert a.identity() == ("tsc", "src/app.ts", "TS2322", "mismatched types")
    c = LangDiagnostic("ts", "tsc", "src/app.ts", 12, 5, "TS2322", "error",
                       "a different message")
    assert a.identity() != c.identity()


def test_gate_result_fields():
    d = LangDiagnostic("rust", "cargo", "src/lib.rs", 2, 9, "E0308", "error",
                       "mismatched types")
    r = GateResult("rust", "cargo", "failed", (d,), (d,), 0.5, "1 error(s)")
    assert r.status == "failed" and r.diagnostics == (d,)
    assert r.new_diagnostics == (d,) and r.elapsed_s == 0.5
    assert r.raw_summary == "1 error(s)"


# ------------------------------------------------------------------- parsers --

TSC_OUT = (
    "src/app.ts(12,5): error TS2322: Type 'string' is not assignable to "
    "type 'number'.\n"
    "src/app.ts(20,1): warning TS6133: 'x' is declared but never read.\n"
    "other.ts(1,1): error TS2304: Cannot find name 'y'.\n"
    "Found 2 errors.\n")


def test_parse_tsc_concise_filters_to_changed():
    diags = lang_gates._parse_tsc(TSC_OUT, Path("/proj"), {"src/app.ts"}, "ts")
    assert len(diags) == 2           # other.ts filtered out, summary ignored
    assert diags[0].code == "TS2322" and diags[0].severity == "error"
    assert diags[0].line == 12 and diags[0].col == 5
    assert diags[0].file == "src/app.ts"
    assert diags[1].severity == "warning" and diags[1].code == "TS6133"


def test_parse_tsc_pretty_format():
    out = ("src/app.ts:12:5 - error TS2322: Type mismatch.\n")
    diags = lang_gates._parse_tsc(out, Path("/proj"), {"src/app.ts"}, "ts")
    assert len(diags) == 1 and diags[0].code == "TS2322"
    assert diags[0].line == 12 and diags[0].col == 5


def test_parse_biome_json():
    data = {"diagnostics": [{
        "category": "lint/suspicious/noDebugger",
        "severity": "error",
        "description": "Unexpected debugger statement.",
        "location": {"path": {"file": "src/app.ts"},
                     "span": [7, 15], "sourceCode": "let x;\ndebugger;\n"},
    }]}
    diags = lang_gates._parse_biome(json.dumps(data), Path("/proj"),
                                    {"src/app.ts"}, "ts")
    assert len(diags) == 1
    assert diags[0].tool == "biome"
    assert diags[0].code == "lint/suspicious/noDebugger"
    assert diags[0].severity == "error"
    assert diags[0].line == 2        # span starts on the second line


def test_parse_eslint_json(tmp_path):
    data = [{"filePath": str(tmp_path / "src/app.js"),
             "messages": [{"ruleId": "no-unused-vars", "severity": 2,
                           "message": "'x' is assigned but never used.",
                           "line": 3, "column": 7},
                          {"ruleId": "semi", "severity": 1,
                           "message": "Missing semicolon.",
                           "line": 4, "column": 1}]}]
    diags = lang_gates._parse_eslint(json.dumps(data), tmp_path,
                                     {"src/app.js"}, "js")
    assert len(diags) == 2
    assert diags[0].file == "src/app.js"    # absolute path normalised
    assert diags[0].severity == "error" and diags[0].code == "no-unused-vars"
    assert diags[1].severity == "warning"


CARGO_OUT = (
    '{"reason":"compiler-artifact","target":{"name":"demo"}}\n'
    '{"reason":"compiler-message","message":{"message":"mismatched types",'
    '"code":{"code":"E0308"},"level":"error","spans":[{"file_name":"src/lib.rs",'
    '"line_start":2,"column_start":9,"is_primary":true}]}}\n'
    '{"reason":"compiler-message","message":{"message":"unused variable",'
    '"code":{"code":"unused_variables"},"level":"warning","spans":'
    '[{"file_name":"src/lib.rs","line_start":5,"column_start":9,'
    '"is_primary":true}]}}\n'
    '{"reason":"build-finished","success":false}\n')


def test_parse_cargo_ndjson_filters_reason_and_changed():
    diags = lang_gates._parse_cargo(CARGO_OUT, Path("/proj"), {"src/lib.rs"})
    assert len(diags) == 2           # artifact/build-finished skipped
    assert diags[0].tool == "cargo" and diags[0].code == "E0308"
    assert diags[0].severity == "error" and diags[0].line == 2
    assert diags[1].severity == "warning"
    # A span outside the changed set is dropped.
    assert lang_gates._parse_cargo(CARGO_OUT, Path("/proj"), {"src/other.rs"}) == []


GO_OUT = ("# example.com/demo/pkg/auth\n"
          "pkg/auth/auth.go:12:5: fmt.Printf format %d has arg of wrong type\n"
          "pkg/auth/auth.go:20: unreachable code\n")


def test_parse_go_vet():
    diags = lang_gates._parse_go_vet(GO_OUT, Path("/proj"),
                                     {"pkg/auth/auth.go"})
    assert len(diags) == 2           # the `# package` header is skipped
    assert diags[0].tool == "go_vet" and diags[0].line == 12
    assert diags[0].col == 5 and diags[0].severity == "error"
    assert diags[1].col == 0         # column optional


# ----------------------------------------------------------- path normalising --

def test_norm_path_strips_root_and_backslashes(tmp_path):
    assert lang_gates._norm_path(tmp_path, str(tmp_path / "src/app.ts")) \
        == "src/app.ts"
    assert lang_gates._norm_path(tmp_path, "src\\app.ts") == "src/app.ts"
    assert lang_gates._norm_path(tmp_path, "./src/app.ts") == "src/app.ts"
    assert lang_gates._norm_path(tmp_path, "") == ""


# ------------------------------------------------------------------ TS gate --

def test_run_ts_gate_tsc_plus_eslint(tmp_path, monkeypatch):
    _w(tmp_path, "tsconfig.json", "{}")
    _w(tmp_path, "src/app.ts", "const x: number = 's';\n")
    eslint_out = json.dumps([{"filePath": str(tmp_path / "src/app.ts"),
                              "messages": []}])
    calls = _patch_tools(monkeypatch, {"tsc", "eslint"},
                         {"tsc": (1, TSC_OUT), "eslint": (0, eslint_out)})
    results = lang_gates.run_ts_gate(tmp_path, ["src/app.ts"])
    tools = [r.tool for r in results]
    assert tools == ["tsc", "eslint"]
    tsc = results[0]
    assert tsc.status == "failed" and len(tsc.diagnostics) == 2
    assert tsc.new_diagnostics == tsc.diagnostics   # no baseline
    assert results[1].status == "passed"
    # argv-only, incremental tsc, no shell
    assert any("--incremental" in c and "--noEmit" in c for c in calls)


def test_run_ts_gate_prefers_biome_when_configured(tmp_path, monkeypatch):
    _w(tmp_path, "tsconfig.json", "{}")
    _w(tmp_path, "biome.json", "{}")
    _w(tmp_path, "src/app.ts", "debugger;\n")
    biome_out = json.dumps({"diagnostics": []})
    calls = _patch_tools(monkeypatch, {"tsc", "biome"},
                         {"tsc": (0, ""), "biome": (0, biome_out)})
    results = lang_gates.run_ts_gate(tmp_path, ["src/app.ts"])
    assert [r.tool for r in results] == ["tsc", "biome"]
    assert any("biome" in " ".join(c) and "--reporter=json" in c
               for c in calls)


def test_run_ts_gate_missing_tools_unavailable(tmp_path, monkeypatch):
    _w(tmp_path, "tsconfig.json", "{}")
    _w(tmp_path, "src/app.ts", "x\n")
    _patch_tools(monkeypatch, set(), {})
    results = lang_gates.run_ts_gate(tmp_path, ["src/app.ts"])
    assert results and all(r.status == "unavailable" for r in results)
    assert all(r.diagnostics == () for r in results)


def test_run_ts_gate_no_js_files_is_empty(tmp_path):
    assert lang_gates.run_ts_gate(tmp_path, ["main.py"]) == []


# ----------------------------------------------------------------- Rust gate --

def test_run_rust_gate_parses_and_diffs_baseline(tmp_path, monkeypatch):
    _w(tmp_path, "Cargo.toml", "[package]\nname='demo'\n")
    _w(tmp_path, "src/lib.rs", "pub fn f() {}\n")
    _patch_tools(monkeypatch, {"cargo"}, {"cargo": (101, CARGO_OUT)})
    results = lang_gates.run_rust_gate(tmp_path, ["src/lib.rs"])
    assert len(results) == 1 and results[0].status == "failed"
    assert len(results[0].diagnostics) == 2
    # Baseline removes the pre-existing error; only the warning is new.
    pre = results[0].diagnostics[0].identity()
    results2 = lang_gates.run_rust_gate(tmp_path, ["src/lib.rs"],
                                        baseline={pre})
    assert len(results2[0].new_diagnostics) == 1
    assert results2[0].new_diagnostics[0].severity == "warning"


def test_run_rust_gate_missing_cargo_unavailable(tmp_path, monkeypatch):
    _w(tmp_path, "Cargo.toml", "[package]\nname='demo'\n")
    _w(tmp_path, "src/lib.rs", "x\n")
    _patch_tools(monkeypatch, set(), {})
    results = lang_gates.run_rust_gate(tmp_path, ["src/lib.rs"])
    assert results[0].status == "unavailable"


def test_run_rust_gate_no_manifest_is_empty(tmp_path, monkeypatch):
    _patch_tools(monkeypatch, {"cargo"}, {})
    assert lang_gates.run_rust_gate(tmp_path, ["src/lib.rs"]) == []


# ------------------------------------------------------------------- Go gate --

def test_run_go_gate_scopes_to_unique_packages(tmp_path, monkeypatch):
    _w(tmp_path, "go.mod", "module example.com/demo\n\ngo 1.21\n")
    _w(tmp_path, "pkg/auth/auth.go", "package auth\n")
    _w(tmp_path, "pkg/auth/more.go", "package auth\n")
    _w(tmp_path, "pkg/store/store.go", "package store\n")
    calls = _patch_tools(monkeypatch, {"go"}, {"vet": (1, GO_OUT)})
    changed = ["pkg/auth/auth.go", "pkg/auth/more.go", "pkg/store/store.go"]
    results = lang_gates.run_go_gate(tmp_path, changed)
    assert results[0].tool == "go_vet"
    # One argv, deduped package dirs, sorted.
    vet_argv = next(c for c in calls if "vet" in c)
    assert vet_argv[1:] == ["vet", "./pkg/auth", "./pkg/store"]
    assert len(results[0].diagnostics) == 2   # both lines name changed auth.go


def test_run_go_gate_missing_go_unavailable(tmp_path, monkeypatch):
    _w(tmp_path, "go.mod", "module x\n")
    _w(tmp_path, "pkg/a.go", "package pkg\n")
    _patch_tools(monkeypatch, set(), {})
    results = lang_gates.run_go_gate(tmp_path, ["pkg/a.go"])
    assert results[0].status == "unavailable"


# --------------------------------------------------------------- dispatcher --

def test_run_lang_gates_dispatches_by_extension(tmp_path, monkeypatch):
    _w(tmp_path, "tsconfig.json", "{}")
    _w(tmp_path, "Cargo.toml", "[package]\nname='demo'\n")
    _w(tmp_path, "go.mod", "module x\n")
    _w(tmp_path, "src/app.ts", "x\n")
    _w(tmp_path, "src/lib.rs", "x\n")
    _w(tmp_path, "pkg/a.go", "package pkg\n")
    _patch_tools(monkeypatch, {"tsc", "eslint", "cargo", "go"},
                 {"tsc": (0, ""), "eslint": (0, "[]"),
                  "cargo": (0, ""), "vet": (0, "")})
    changed = ["src/app.ts", "src/lib.rs", "pkg/a.go", "main.py"]
    results = lang_gates.run_lang_gates(tmp_path, changed)
    langs = {r.language for r in results}
    assert langs == {"ts", "rust", "go"}      # Python skipped
    assert all(r.status == "passed" for r in results)


def test_run_lang_gates_python_only_is_empty(tmp_path):
    assert lang_gates.run_lang_gates(tmp_path, ["main.py", "pkg/x.py"]) == []
    assert lang_gates.run_lang_gates(tmp_path, []) == []


def test_run_lang_gates_missing_tools_never_crash(tmp_path, monkeypatch):
    _w(tmp_path, "tsconfig.json", "{}")
    _w(tmp_path, "Cargo.toml", "[package]\nname='demo'\n")
    _w(tmp_path, "go.mod", "module x\n")
    _patch_tools(monkeypatch, set(), {})
    changed = ["src/app.ts", "src/lib.rs", "pkg/a.go"]
    results = lang_gates.run_lang_gates(tmp_path, changed)
    assert results and all(r.status == "unavailable" for r in results)


def test_run_lang_gates_isolates_a_broken_gate(tmp_path, monkeypatch):
    _w(tmp_path, "Cargo.toml", "[package]\nname='demo'\n")
    _w(tmp_path, "go.mod", "module x\n")
    _patch_tools(monkeypatch, {"cargo", "go"}, {"cargo": (0, ""), "vet": (0, "")})

    def boom(*a, **k):
        raise RuntimeError("gate exploded")

    monkeypatch.setattr(lang_gates, "run_rust_gate", boom)
    results = lang_gates.run_lang_gates(tmp_path, ["src/lib.rs", "pkg/a.go"])
    # The Go gate still ran; the Rust failure is reported unavailable.
    assert any(r.language == "go" and r.status == "passed" for r in results)
    assert any(r.status == "unavailable" for r in results)


def test_timeout_status(tmp_path, monkeypatch):
    _w(tmp_path, "Cargo.toml", "[package]\nname='demo'\n")
    _w(tmp_path, "src/lib.rs", "x\n")
    monkeypatch.setattr(lang_gates, "_which",
                        lambda name, *, environment=None: "/usr/bin/cargo")

    def slow_run(argv, **kw):
        return None, "", "timeout", 90.0

    monkeypatch.setattr(lang_gates.proc, "run", slow_run)
    results = lang_gates.run_rust_gate(tmp_path, ["src/lib.rs"])
    assert results[0].status == "timeout"


# ----------------------------------------------------- testsel: language tags --

def test_one_language_recognizes_rs_and_go():
    assert testsel._one_language(["src/lib.rs"]) == "rs"
    assert testsel._one_language(["pkg/a.go", "pkg/b.go"]) == "go"
    assert testsel._one_language(["a.py"]) == "py"
    assert testsel._one_language(["a.ts"]) == "js"
    assert testsel._one_language(["a.py", "b.rs"]) == ""
    assert testsel._one_language([]) == ""


# ------------------------------------------------- testsel: vitest/jest narrow --

def test_narrow_command_vitest():
    cmd, narrowed = testsel.narrow_command(
        "npx --no-install vitest", ["src/app.test.ts"])
    assert narrowed and cmd == "npx --no-install vitest run src/app.test.ts"
    # An explicit `run` is not doubled.
    cmd, _ = testsel.narrow_command("vitest run", ["a.test.ts"])
    assert cmd == "vitest run a.test.ts"
    # Non-JS entries are not forwarded.
    assert testsel.narrow_command("vitest", ["notes.md"]) == ("vitest", False)


def test_narrow_command_jest():
    cmd, narrowed = testsel.narrow_command(
        "npx --no-install jest", ["src/app.test.ts"])
    assert narrowed
    assert cmd == "npx --no-install jest --findRelatedTests src/app.test.ts"
    assert testsel.narrow_command("jest", ["x.py"]) == ("jest", False)


def test_run_impacted_narrows_vitest(tmp_path, monkeypatch):
    root, idx, cfg = _proj(tmp_path, {
        "package.json": '{"scripts": {"test": "vitest run"}, '
                        '"devDependencies": {"vitest": "^1"}}',
        "src/app.ts": "export const x = 1;\n",
        "src/app.test.ts": "test('x', () => {});\n",
    })
    calls = []
    monkeypatch.setattr(testsel, "run_command",
                        lambda r, c, command, timeout=None, **k:
                        (calls.append(command) or (True, "ok")))
    ok, _out, desc = testsel.run_impacted(idx, cfg, ["src/app.ts"])
    assert ok
    assert calls == ["npx --no-install vitest run src/app.test.ts"]
    assert "impacted tests" in desc


def test_run_impacted_narrows_jest(tmp_path, monkeypatch):
    root, idx, cfg = _proj(tmp_path, {
        "package.json": '{"scripts": {"test": "jest"}, '
                        '"devDependencies": {"jest": "^29"}}',
        "src/app.js": "module.exports = 1;\n",
        "src/app.test.js": "test('x', () => {});\n",
    })
    calls = []
    monkeypatch.setattr(testsel, "run_command",
                        lambda r, c, command, timeout=None, **k:
                        (calls.append(command) or (True, "ok")))
    ok, _out, _desc = testsel.run_impacted(idx, cfg, ["src/app.js"])
    assert ok
    assert calls == ["npx --no-install jest --findRelatedTests src/app.test.js"]


def test_run_impacted_explicit_test_command_not_overridden(tmp_path,
                                                           monkeypatch):
    root, idx, cfg = _proj(tmp_path, {
        "package.json": '{"scripts": {"test": "vitest run"}}',
        "src/app.test.ts": "test('x', () => {});\n",
    })
    cfg.test_command = "npm test"
    calls = []
    monkeypatch.setattr(testsel, "run_command",
                        lambda r, c, command, timeout=None, **k:
                        (calls.append(command) or (True, "ok")))
    testsel.run_impacted(idx, cfg, ["src/app.test.ts"])
    assert calls and calls[0].startswith("npm test")


# ----------------------------------------------- testsel: cargo/go still safe --

def test_cargo_narrow_integration_only_unchanged():
    assert testsel.narrow_command("cargo test", ["tests/a.rs"],
                                  changed=["tests/a.rs"]) \
        == ("cargo test --test a", True)
    assert testsel.narrow_command("cargo test", ["tests/a.rs"],
                                  changed=["src/lib.rs"]) \
        == ("cargo test", False)


def test_go_narrow_package_scoped_unchanged():
    assert testsel.narrow_command("go test ./...", ["store/store_test.go"],
                                  changed=["store/store.go"]) \
        == ("go test ./store/...", True)


# --------------------------------------------------------- starter manifests --

def test_starter_package_json_is_valid_and_deterministic():
    a = scaffold.starter_package_json("My App", "a demo")
    b = scaffold.starter_package_json("My App", "a demo")
    assert a == b
    data = json.loads(a)
    assert data["name"] == "my-app"
    assert data["scripts"]["test"] == "node --test"
    assert "devDependencies" not in data
    ts = json.loads(scaffold.starter_package_json("My App", typescript=True))
    assert ts["scripts"]["typecheck"] == "tsc --noEmit"
    assert "typescript" in ts["devDependencies"]


def test_starter_tsconfig_json_is_valid():
    data = json.loads(scaffold.starter_tsconfig_json())
    assert data["compilerOptions"]["noEmit"] is True
    assert data["compilerOptions"]["strict"] is True


def test_starter_cargo_toml_is_valid_toml():
    text = scaffold.starter_cargo_toml("My Crate", "a demo")
    data = tomllib.loads(text)
    assert data["package"]["name"] == "my_crate"
    assert data["package"]["edition"] == "2021"
    assert text == scaffold.starter_cargo_toml("My Crate", "a demo")


def test_starter_go_mod_is_valid():
    text = scaffold.starter_go_mod("My Module")
    assert text.startswith("module my-module\n")
    assert "\ngo 1.21\n" in text


def test_apply_skeleton_ts_plan_gets_manifests(tmp_path):
    plan = scaffold.Plan(project_name="demo", summary="s", files=[
        scaffold.PlannedFile("src/app.ts", "app"),
        scaffold.PlannedFile("src/app.test.ts", "tests"),
    ])
    created = scaffold.apply_skeleton(tmp_path, plan, verbose=False)
    assert "package.json" in created and "tsconfig.json" in created
    json.loads((tmp_path / "package.json").read_text(encoding="utf-8"))
    json.loads((tmp_path / "tsconfig.json").read_text(encoding="utf-8"))


def test_apply_skeleton_rust_and_go_plans(tmp_path):
    rust = scaffold.Plan(project_name="rs-demo", summary="s", files=[
        scaffold.PlannedFile("src/lib.rs", "lib"),
        scaffold.PlannedFile("tests/a.rs", "integration"),
    ])
    created = scaffold.apply_skeleton(tmp_path / "rs", rust, verbose=False)
    assert "Cargo.toml" in created
    tomllib.loads((tmp_path / "rs/Cargo.toml").read_text(encoding="utf-8"))

    go = scaffold.Plan(project_name="go-demo", summary="s", files=[
        scaffold.PlannedFile("pkg/a.go", "a"),
        scaffold.PlannedFile("pkg/a_test.go", "tests"),
    ])
    created = scaffold.apply_skeleton(tmp_path / "go", go, verbose=False)
    assert "go.mod" in created
    assert (tmp_path / "go/go.mod").read_text(encoding="utf-8").startswith("module")


def test_apply_skeleton_no_extras_skips_manifests(tmp_path):
    plan = scaffold.Plan(project_name="demo", summary="s", files=[
        scaffold.PlannedFile("src/app.ts", "app"),
    ], no_extras=True)
    created = scaffold.apply_skeleton(tmp_path, plan, verbose=False)
    assert "package.json" not in created and "tsconfig.json" not in created


def test_apply_skeleton_python_plan_has_no_js_manifests(tmp_path):
    plan = scaffold.Plan(project_name="py-demo", summary="s", files=[
        scaffold.PlannedFile("main.py", "entry"),
    ])
    created = scaffold.apply_skeleton(tmp_path, plan, verbose=False)
    assert "pyproject.toml" in created
    assert "package.json" not in created and "Cargo.toml" not in created


# ------------------------------------------------------------------- config --

def test_config_lang_gates_defaults_true():
    assert Config().lang_gates is True


# ------------------------------------------------------- diagnostics wiring --

def test_diagnostics_run_delegates_cargo_to_lang_gates(tmp_path, monkeypatch):
    _w(tmp_path, "Cargo.toml", "[package]\nname='demo'\n")
    _w(tmp_path, "src/lib.rs", "pub fn f() {}\n")
    monkeypatch.setattr(diagnostics, "_which",
                        lambda name, **k: "/usr/bin/cargo" if name == "cargo" else "")
    _patch_tools(monkeypatch, {"cargo"}, {"cargo": (101, CARGO_OUT)})
    ok, report = diagnostics.run(tmp_path, Config(), ["src/lib.rs"])
    assert not ok
    assert "CHECK cargo check: FAIL" in report
    assert "E0308" in report


def test_diagnostics_run_clean_cargo_passes(tmp_path, monkeypatch):
    _w(tmp_path, "Cargo.toml", "[package]\nname='demo'\n")
    _w(tmp_path, "src/lib.rs", "pub fn f() {}\n")
    monkeypatch.setattr(diagnostics, "_which",
                        lambda name, **k: "/usr/bin/cargo" if name == "cargo" else "")
    _patch_tools(monkeypatch, {"cargo"}, {"cargo": (0, "")})
    ok, report = diagnostics.run(tmp_path, Config(), ["src/lib.rs"])
    assert ok and "CHECK cargo check: PASS" in report


# ------------------------------------------------------------ loop wiring --

def test_new_lang_errors_renders_only_new_errors(tmp_path, monkeypatch):
    cfg = Config()
    d_new = LangDiagnostic("rust", "cargo", "src/lib.rs", 2, 9, "E0308",
                           "error", "mismatched types")
    d_warn = LangDiagnostic("rust", "cargo", "src/lib.rs", 5, 1, "W001",
                            "warning", "unused")
    res = GateResult("rust", "cargo", "failed", (d_new, d_warn), (d_new,),
                     0.1, "")
    monkeypatch.setattr(lang_gates, "run_lang_gates",
                        lambda *a, **k: [res])
    out = loop._new_lang_errors(tmp_path, cfg, ["src/lib.rs"])
    assert len(out) == 1                 # warning excluded, only new error
    assert "src/lib.rs:2:9" in out[0] and "E0308" in out[0]


def test_new_lang_errors_disabled_or_python_only(tmp_path, monkeypatch):
    cfg = Config()
    cfg.lang_gates = False
    monkeypatch.setattr(lang_gates, "run_lang_gates",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    assert loop._new_lang_errors(tmp_path, cfg, ["src/lib.rs"]) == []
    cfg.lang_gates = True
    assert loop._new_lang_errors(tmp_path, cfg, ["main.py"]) == []


def test_capture_lang_baseline_no_manifest_is_none(tmp_path):
    cfg = Config()
    loop._capture_lang_baseline(tmp_path, cfg)
    assert cfg._lang_baseline is None


def test_capture_lang_baseline_records_identities(tmp_path, monkeypatch):
    _w(tmp_path, "Cargo.toml", "[package]\nname='demo'\n")
    _w(tmp_path, "src/lib.rs", "pub fn f() {}\n")
    d = LangDiagnostic("rust", "cargo", "src/lib.rs", 2, 9, "E0308",
                       "error", "mismatched types")
    res = GateResult("rust", "cargo", "failed", (d,), (d,), 0.1, "")
    monkeypatch.setattr(lang_gates, "run_lang_gates",
                        lambda *a, **k: [res])
    cfg = Config()
    loop._capture_lang_baseline(tmp_path, cfg)
    assert cfg._lang_baseline == {d.identity()}
