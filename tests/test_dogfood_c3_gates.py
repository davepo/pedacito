"""R-301 regression tests for the v0.8.6 Cycle 3 dogfood gate fixes.

Deterministic, offline coverage for the four defects fixed in Repair Work
Package R-301:

* B1  -- the frontend contract gate rolled back NEWLY CREATED files because
  of (A) a stale, untouched importer that still names an export of the file
  this reply just created, and (B) a new page referencing a local script /
  stylesheet asset that has not landed yet. Both are pending contracts, not
  breaches by this edit set, and must downgrade to notes. An importer this
  reply DID edit, or a target that already existed, stays blocking.
* B10 -- a bare arrow-function parameter (`btn =>`, `async btn =>`,
  `(btn, idx) =>`) was reported as `calls btn() but nothing in the project
  defines it`, rolling back working files. The gate re-proves the binding
  from the flagged file's applied buffer (tree-sitter first, a literal-
  blanked regex proof when the grammar is absent) before blocking.
* B2  -- how-to-answer / formatting meta-instructions ("Write the entire
  file in one reply", "around 300 lines", "keep under N lines", "with brief
  section comments", "do not modify any other file") became phantom coverage
  clauses. They are filtered from clause mining; prohibitions stay tracked
  as constraints (BUG-306) and real content clauses survive untouched.
* B4  -- a comment-only JS/TS test file created through the STRUCTURED edit
  path bypassed the assertion gate entirely (`validate_structured_reply`
  never ran it): `node --test` reported 0 tests / exit 0 and the task went
  green on a stub that verifies nothing. The structured preflight now runs
  the same `check_test_assertions` gate, including gather-phase mutations.

Every test is hermetic: no network, no model calls, no browser.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import spec, verify, webcheck  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import Result, StructuredEdit, StructuredIntent  # noqa: E402


def _result(rel, before, after, ok=True):
    return Result(ok, rel, "test", "", before, after)


def _undefined_call_err(rel, line, name):
    """The exact spec.py wording for an unbound call (B10's false positive)."""
    return (f"ContractError in {rel}:{line}: calls {name}() but nothing in "
            "the project defines it and no file in the module graph exports "
            "it -- the ReferenceError stops this module the first time the "
            "line runs (define it here, import it from the file that should "
            "own it, or remove the call)")


# ================================================================ B1 ========

_STALE_IMPORT_ERR = (
    "ContractError in src/main.js:3: imports 'Game' from src/game.js, but "
    "src/game.js does not export it (exports: [Snake, board])")
_DEFAULT_IMPORT_ERR = (
    "ContractError in src/main.js:1: imports the default export from "
    "src/game.js, but src/game.js has no default export (exports: ['Snake'])")
_REEXPORT_ERR = (
    "ContractError in src/barrel.js:2: re-exports 'Game' from src/game.js, "
    "but src/game.js does not export it (exports: ['Snake'])")
_MISSING_SCRIPT_ERR = (
    "FrontendContractError in index.html:5: references missing script asset "
    "'./src/main.js' -- create the file or fix the path; the browser would "
    "404 it")
_MISSING_CSS_ERR = (
    "FrontendContractError in index.html:6: references missing stylesheet "
    "asset './src/style.css' -- create the file or fix the path; the browser "
    "would 404 it")


def test_b1_stale_importer_of_newly_created_target_is_pending(tmp_path):
    created = [_result("src/game.js", "", "export class Snake {}\n")]
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [_STALE_IMPORT_ERR], results=created)
    assert blocking == []
    assert len(notes) == 1 and "pending contract" in notes[0]
    assert "src/game.js" in notes[0] and "src/main.js" in notes[0]


def test_b1_default_export_and_reexport_stale_importers_are_pending(tmp_path):
    created = [_result("src/game.js", "", "export class Snake {}\n")]
    for err in (_DEFAULT_IMPORT_ERR, _REEXPORT_ERR):
        blocking, notes = verify.creation_aware_frontend_errors(
            tmp_path, [err], results=created)
        assert blocking == [], err
        assert notes and "pending contract" in notes[0]


def test_b1_edited_importer_keeps_the_error_blocking(tmp_path):
    # This reply owns BOTH sides of the contract: the mismatch is its breach.
    results = [
        _result("src/game.js", "", "export class Snake {}\n"),
        _result("src/main.js", "import { Game } from './game.js';\n",
                "import { Game } from './game.js';\n// touched\n"),
    ]
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [_STALE_IMPORT_ERR], results=results)
    assert blocking == [_STALE_IMPORT_ERR]
    assert notes == []


def test_b1_pre_existing_target_keeps_the_error_blocking(tmp_path):
    # The target was edited, not created: nothing about this edit set excuses
    # the stale importer.
    results = [_result("src/game.js", "export class Old {}\n",
                       "export class Snake {}\n")]
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [_STALE_IMPORT_ERR], results=results)
    assert blocking == [_STALE_IMPORT_ERR]
    assert notes == []


def test_b1_new_page_missing_local_asset_is_pending(tmp_path):
    created = [_result("index.html", "",
                       "<script src='./src/main.js'></script>\n")]
    for err in (_MISSING_SCRIPT_ERR, _MISSING_CSS_ERR):
        blocking, notes = verify.creation_aware_frontend_errors(
            tmp_path, [err], results=created)
        assert blocking == [], err
        assert notes and "pending contract" in notes[0]


def test_b1_existing_page_missing_asset_stays_blocking(tmp_path):
    results = [_result("index.html", "<html></html>\n",
                       "<script src='./src/main.js'></script>\n")]
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [_MISSING_SCRIPT_ERR], results=results)
    assert blocking == [_MISSING_SCRIPT_ERR]
    assert notes == []


def test_b1_queued_pending_files_still_downgrade(tmp_path):
    # The pre-existing WP-8104 mechanism is unchanged.
    err = ("ContractError in src/main.js:1: imports './engine.js', but no "
           "such file exists in the project -- create it or fix the path")
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [err], results=[], pending_files=["src/engine.js"])
    assert blocking == []
    assert notes and "[pending:" in notes[0]


def test_b1_no_results_keeps_everything_blocking(tmp_path):
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [_STALE_IMPORT_ERR, _MISSING_SCRIPT_ERR])
    assert blocking == [_STALE_IMPORT_ERR, _MISSING_SCRIPT_ERR]
    assert notes == []


def test_b1_end_to_end_spec_errors_on_created_target(tmp_path):
    # Real spec.verify_frontend_contracts output: only the NEW target is in
    # scope, yet the untouched importer's mismatch surfaces. It must not roll
    # the creation back.
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.js").write_text(
        "import { Game } from './game.js';\nnew Game();\n", encoding="utf-8")
    (tmp_path / "src" / "game.js").write_text(
        "export class Snake {}\n", encoding="utf-8")
    (tmp_path / "index.html").write_text(
        '<script type="module" src="./src/main.js"></script>',
        encoding="utf-8")
    errors = spec.verify_frontend_contracts(tmp_path, ["src/game.js"])
    assert errors, "spec must surface the stale importer's mismatch"
    created = [_result("src/game.js", "", "export class Snake {}\n")]
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, errors, results=created)
    assert blocking == []
    assert len(notes) == len(errors)


def test_b1_gate_never_raises_on_garbage(tmp_path):
    weird = [None, 42, "", "ContractError in :0: nonsense",
             _STALE_IMPORT_ERR]
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, weird, results=[object()])
    assert isinstance(blocking, list) and isinstance(notes, list)


# ================================================================ B10 =======

_ARROW_SRC = (
    "import { render } from './render.js';\n"
    "const buttons = Array.from(document.querySelectorAll('button'));\n"
    "buttons.forEach(btn => {\n"
    "  btn.addEventListener('click', () => render(btn));\n"
    "});\n"
    "const items = [1, 2, 3];\n"
    "items.forEach(b => { b.toString(); });\n"
    "items.map((btn, idx) => btn + idx);\n"
    "const f = async btn => { await btn(); };\n"
)


def _arrow_project(root):
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "main.js").write_text(_ARROW_SRC, encoding="utf-8")
    (root / "src" / "render.js").write_text(
        "export function render(x) { return x; }\n", encoding="utf-8")
    (root / "index.html").write_text(
        '<script type="module" src="./src/main.js"></script>',
        encoding="utf-8")


def test_b10_spec_arrow_param_false_positive_becomes_a_note(tmp_path):
    _arrow_project(tmp_path)
    errors = spec.verify_frontend_contracts(tmp_path, ["src/main.js"])
    assert any("nothing in the project defines it" in e for e in errors)
    created = [_result("src/main.js", "", _ARROW_SRC)]
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, errors, results=created)
    assert blocking == []
    assert len(notes) == len(errors)
    assert all("arrow parameter" in n for n in notes)


def test_b10_webcheck_does_not_flag_arrow_param_calls(tmp_path):
    _arrow_project(tmp_path)
    assert webcheck.run(tmp_path) == []


@pytest.mark.parametrize("src,name", [
    ("buttons.forEach(btn => { btn(); });\n", "btn"),
    ("const f = async ev => { await ev(); };\n", "ev"),
    ("items.map((btn, idx) => { btn(idx); });\n", "btn"),
    ("items.map((btn, idx) => { idx(btn); });\n", "idx"),
    ("rows.forEach(({ id }) => { id(); });\n", "id"),
    ("nums.forEach((n = 1) => { n(); });\n", "n"),
    ("nums.forEach((...rest) => { rest(); });\n", "rest"),
])
def test_b10_arrow_param_shapes_are_proven_bound(tmp_path, src, name):
    rel = "src/main.js"
    (tmp_path / "src").mkdir()
    (tmp_path / rel).write_text(src, encoding="utf-8")
    err = _undefined_call_err(rel, 1, name)
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [err], results=[_result(rel, "", src)])
    assert blocking == [], (src, name)
    assert notes and "arrow parameter" in notes[0]


def test_b10_proof_reads_the_applied_buffer_not_disk(tmp_path):
    rel = "src/main.js"
    (tmp_path / "src").mkdir()
    # disk: no binding
    (tmp_path / rel).write_text("ghost();\n", encoding="utf-8")
    applied = "items.forEach(ghost => { ghost(); });\n"
    err = _undefined_call_err(rel, 1, "ghost")
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [err], results=[_result(rel, "", applied)])
    assert blocking == [] and notes


def test_b10_proof_falls_back_to_disk_without_results(tmp_path):
    rel = "src/main.js"
    (tmp_path / "src").mkdir()
    (tmp_path / rel).write_text(
        "items.forEach(ghost => { ghost(); });\n", encoding="utf-8")
    err = _undefined_call_err(rel, 1, "ghost")
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [err], results=None)
    assert blocking == [] and notes


def test_b10_regex_fallback_when_tree_sitter_is_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(spec, "_ts_parse", lambda text, suffix: None)
    rel = "src/main.js"
    (tmp_path / "src").mkdir()
    for src, name in (
        ("buttons.forEach(btn => { btn(); });\n", "btn"),
        ("const f = async ev => { await ev(); };\n", "ev"),
        ("items.map((btn, idx) => { btn(idx); });\n", "btn"),
    ):
        (tmp_path / rel).write_text(src, encoding="utf-8")
        err = _undefined_call_err(rel, 1, name)
        blocking, notes = verify.creation_aware_frontend_errors(
            tmp_path, [err], results=[_result(rel, "", src)])
        assert blocking == [], (src, name)
        assert notes and "arrow parameter" in notes[0]


def test_b10_real_undefined_call_stays_blocking(tmp_path):
    rel = "src/main.js"
    (tmp_path / "src").mkdir()
    src = "items.forEach(btn => { btn(); });\nnotDefinedAnywhere();\n"
    (tmp_path / rel).write_text(src, encoding="utf-8")
    err = _undefined_call_err(rel, 2, "notDefinedAnywhere")
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [err], results=[_result(rel, "", src)])
    assert blocking == [err]
    assert notes == []


def test_b10_string_literal_never_proves_a_binding(tmp_path, monkeypatch):
    rel = "src/main.js"
    (tmp_path / "src").mkdir()
    src = 'const s = "btn => btn()";\nbtn();\n'
    (tmp_path / rel).write_text(src, encoding="utf-8")
    err = _undefined_call_err(rel, 2, "btn")
    for parse in (None, spec._ts_parse):
        if parse is None:
            monkeypatch.setattr(spec, "_ts_parse", lambda text, suffix: None)
        else:
            monkeypatch.setattr(spec, "_ts_parse", parse)
        blocking, _notes = verify.creation_aware_frontend_errors(
            tmp_path, [err], results=[_result(rel, "", src)])
        assert blocking == [err], "a string literal is not a binding"


# ================================================================ B2 ========

_DOGFOOD_TASK = (
    "Create src/game.js implementing Snake. Write the entire file in one "
    "reply, around 300 lines, with brief section comments. Do not modify "
    "any other file.")


def test_b2_meta_instructions_never_become_coverage_clauses():
    clean = verify.clean_task_for_coverage(_DOGFOOD_TASK)
    assert "one reply" not in clean
    assert "300 lines" not in clean
    assert "section comments" not in clean
    assert "any other file" not in clean
    reqs = verify._requirements_from_task(clean)
    assert [r.text for r in reqs] == ["Create src/game.js implementing Snake"]
    # The raw-task mining path filters pure-meta clauses too.
    raw = verify._requirements_from_task(_DOGFOOD_TASK)
    assert [(r.text, r.kind) for r in raw] == [
        ("Create src/game.js implementing Snake", "edit"),
        ("Do not modify any other file", "constraint")]


def test_b2_line_count_and_comment_guidance_are_filtered():
    reqs = verify._requirements_from_task(
        "Keep under 200 lines. Add a score counter.")
    assert [r.text for r in reqs] == ["Add a score counter"]
    reqs = verify._requirements_from_task(
        "Write the whole file in a single reply. Do not modify any other "
        "files.")
    assert [(r.text, r.kind) for r in reqs] == [
        ("Do not modify any other files", "constraint")]
    # A mixed clause keeps its real content.
    reqs = verify._requirements_from_task(
        "Implement the board, around 300 lines, with brief comments.")
    assert len(reqs) == 1 and "Implement the board" in reqs[0].text


def test_b2_coverage_gate_raises_no_phantom_warning(tmp_path):
    clean = verify.clean_task_for_coverage(_DOGFOOD_TASK)
    edit = _result("src/game.js", "", "export class Snake {}\n")
    findings = verify.check_coverage(clean, "Created the game.", [edit])
    assert findings == []
    for phrase in ("one reply", "300 lines", "section comments",
                   "any other file"):
        assert not any(phrase in f.message for f in findings)


def test_b2_clean_task_without_meta_is_byte_identical():
    clean = "Add a score counter and render the board."
    assert verify.strip_meta_instructions(clean) == clean
    assert verify.clean_task_for_coverage(clean) == clean


def test_b2_prohibitions_stay_tracked_as_constraints():
    # BUG-306 guard: the meta filter must not swallow prohibitions.
    for c in ("Do not modify game.js.", "Keep index.html unchanged.",
              "Touch nothing else."):
        reqs = verify._requirements_from_task(c)
        assert reqs and all(r.kind == "constraint" for r in reqs), c


def test_b2_content_comment_clause_survives():
    reqs = verify._requirements_from_task(
        "Add comments explaining the algorithm.")
    assert [r.text for r in reqs] == ["Add comments explaining the algorithm"]
    reqs = verify._requirements_from_task("Compute the sum in one pass.")
    assert [r.text for r in reqs] == ["Compute the sum in one pass"]


def test_b2_insertion_literals_stay_exact():
    # The prohibition tail is a constraint, not a strip that reshapes the
    # edit clause: the quoted literal survives verbatim.
    task = ('Add the tagline "Consultant, builder, lifelong tinker" to '
            "index.html. Do not change anything else.")
    reqs = verify._requirements_from_task(task)
    edit = [r for r in reqs if r.is_edit]
    assert len(edit) == 1
    assert edit[0].literals == ["Consultant, builder, lifelong tinker"]


# ================================================================ B4 ========

_COMMENT_ONLY = "// Snake tests\n// TODO: write real assertions\n"
_REAL_JS_TESTS = (
    "import { test } from 'node:test';\n"
    "import assert from 'node:assert';\n"
    "test('moves', () => { assert.equal(1, 1); });\n"
)


def test_b4_comment_only_js_test_creation_is_an_error():
    for rel in ("tests/snake.test.js", "snake.spec.js", "tests/snake.test.ts",
                "src/__tests__/snake.spec.mjs"):
        findings = verify.check_test_assertions(
            [_result(rel, "", _COMMENT_ONLY)])
        assert len(findings) == 1, rel
        assert findings[0].kind == "empty_tests"
        assert findings[0].severity == "error"
        assert "zero real assertions" in findings[0].message


def test_b4_real_assertions_pass():
    for body in (
        _REAL_JS_TESTS,
        "test('x', () => { expect(2).toBe(2); });\n",
        "test('x', (t) => { t.equal(2, 2); });\n",
        "test('x', () => { value.should.equal(2); });\n",
    ):
        assert verify.check_test_assertions(
            [_result("tests/snake.test.js", "", body)]) == []


def test_b4_text_reply_check_flags_comment_only_stub(tmp_path):
    agent = types.SimpleNamespace(
        cfg=types.SimpleNamespace(static_gate=True, _task_mutations=[]),
        index=types.SimpleNamespace(root=tmp_path),
        requirements=None, _is_repair=False)
    reply = ("--- FILE: tests/snake.test.js\n"
             "<<<<<<< SEARCH\n=======\n" + _COMMENT_ONLY +
             ">>>>>>> REPLACE\n")
    findings = verify.check(agent, "Add tests for snake", reply,
                            [_result("tests/snake.test.js", "",
                                     _COMMENT_ONLY)])
    assert any(f.kind == "empty_tests" and f.severity == "error"
               for f in findings)


def _structured_stub_intents():
    return ([StructuredIntent("tests/snake.test.js", "", "add tests")],
            [StructuredEdit("append", "tests/snake.test.js", "", "",
                            _COMMENT_ONLY)])


def test_b4_structured_preflight_rejects_comment_only_test(tmp_path):
    intents, edits = _structured_stub_intents()
    errors = verify.validate_structured_reply(
        tmp_path, intents, edits,
        allowed_files={"tests/snake.test.js"}, read_spans={}, cfg=Config())
    assert any("tests/snake.test.js" in e and "zero real assertions" in e
               for e in errors)
    # Nothing was written: the stub never reaches disk.
    assert not (tmp_path / "tests" / "snake.test.js").exists()


def test_b4_structured_preflight_accepts_real_assertions(tmp_path):
    intents = [StructuredIntent("tests/snake.test.js", "", "add tests")]
    edits = [StructuredEdit("append", "tests/snake.test.js", "", "",
                            _REAL_JS_TESTS)]
    errors = verify.validate_structured_reply(
        tmp_path, intents, edits,
        allowed_files={"tests/snake.test.js"}, read_spans={}, cfg=Config())
    assert errors == []


def test_b4_structured_preflight_sees_gather_phase_stub(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "gather.test.js").write_text(
        "// gathered stub\n", encoding="utf-8")
    cfg = Config()
    cfg._task_mutations = ["tests/gather.test.js"]
    intents = [StructuredIntent("src/a.js", "", "create it")]
    edits = [StructuredEdit("append", "src/a.js", "", "",
                            "export const a = 1;\n")]
    errors = verify.validate_structured_reply(
        tmp_path, intents, edits, allowed_files={"src/a.js"},
        read_spans={}, cfg=cfg)
    assert any("gather.test.js" in e and "zero real assertions" in e
               for e in errors)


def test_b4_structured_preflight_rejects_python_stub_too(tmp_path):
    intents = [StructuredIntent("test_snake.py", "", "add tests")]
    edits = [StructuredEdit("append", "test_snake.py", "", "",
                            "# TODO: write tests\ndef test_a():\n    pass\n")]
    errors = verify.validate_structured_reply(
        tmp_path, intents, edits, allowed_files={"test_snake.py"},
        read_spans={}, cfg=Config())
    assert any("test_snake.py" in e and "zero real assertions" in e
               for e in errors)


def test_b4_unchanged_python_file_and_non_test_file_still_skip():
    # The WP-8104 unchanged-file skip for Python and the non-test exemption
    # are preserved.
    stub = "# only comments\n"
    assert verify.check_test_assertions(
        [_result("test_x.py", stub, stub)]) == []
    assert verify.check_test_assertions(
        [_result("helper.js", "", "// nothing\n")]) == []
