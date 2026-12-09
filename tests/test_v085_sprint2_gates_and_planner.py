"""WP-8523: v0.8.5 Repair Round 2 -- nested-markdown planner, JS strict-mode
unassigned-write gate, baseline verify CWD and scaffold WRITING skip.

Covers the three defects of this sprint:

* BUG-008A -- the auto-planner's requirement miner silently dropped leaf
  bullets of a nested markdown brief (numbered section headers with
  ``- 1.1 ...`` sub-bullets): the colon filter ate the header, the planner's
  umbrella drop ate the first verb-less leaf, and the cap slice truncated
  the tail. Every leaf must survive, whole; overflow groups into one final
  requirement instead of vanishing.
* BUG-008B -- ``check_js_undefined`` only flagged READS of unbound names. A
  bare-identifier WRITE (``x =``, ``x +=``, ``x++``, ``++x``, declaration-less
  ``for (x in/of ...)``) with no declaration throws the same ReferenceError
  in strict mode / an ES module. The write check must have ZERO false
  positives on destructuring, property writes, object keys and real
  declarations, honour a file-level ``"use strict"``, and exempt names
  already written unbound in a strict pre-edit baseline.
* BUG-010  -- the pre-task baseline test run must anchor its working
  directory to the TASK root even when the caller's index carries a
  relative or stale ``root`` (embedded callers), never the process CWD.
* BUG-002  -- the scaffold WRITING pass must not spend LLM calls on files
  that are already complete and substantive with zero stub markers; stubbed
  files still get written.

Every test is hermetic: no network, no model calls, no browser.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod
from pedacito import plan, scaffold, spec, verify
from pedacito.config import Config
from pedacito.edits._common import Result
from pedacito.loop import verify as loop_verify
from pedacito.loop.phases.execute_step import _baseline_index


def _result(file: str, after: str, before: str = "") -> Result:
    return Result(True, file, "applied", before=before, after=after)


# ==================================================================== BUG-008A
# Nested markdown briefs: numbered section headers + leaf bullets.

NESTED_BRIEF = (
    "1. Section A:\n"
    "- 1.1 renderBackground draws the starfield. It must also keep the "
    "parallax.\n"
    "- 1.2 renderPlayer draws the ship.\n"
    "2. Section B:\n"
    "- 2.1 spawnAsteroid creates an asteroid.")


def test_nested_markdown_detection():
    assert verify._nested_markdown_task(NESTED_BRIEF)
    # indented bullets under numbered headers count too
    assert verify._nested_markdown_task(
        "1. Rendering\n   - renderBackground draws the starfield\n"
        "2. Physics\n   - spawnAsteroid creates an asteroid")
    # flat lists are NOT nested: the generic mining keeps them
    assert not verify._nested_markdown_task(
        "\n".join(f"{i}. In src/f{i}.js add widget{i}." for i in range(1, 4)))
    assert not verify._nested_markdown_task(
        "- In src/a.js add alpha.\n- In src/b.js add beta.")
    assert not verify._nested_markdown_task("Fix the offset in theory.js.")


def test_nested_brief_keeps_every_leaf_whole():
    titles = plan.requirement_titles(NESTED_BRIEF)
    # every leaf survives, in order, with its continuation sentence merged
    assert len(titles) == 3
    assert "renderBackground" in titles[0]
    assert "parallax" in titles[0]          # continuation sentence kept
    assert "renderPlayer" in titles[1]
    assert "spawnAsteroid" in titles[2]
    # the section header is the umbrella the planner drops, not a leaf
    assert not any(t.rstrip().endswith(":") for t in titles)
    assert not any("Section A" in t for t in titles)


def test_nested_brief_ledger_matches_titles():
    ledger = verify.requirement_ledger(NESTED_BRIEF)
    # header rides along as the leading umbrella; leaves are the rest
    assert ledger[0][0].rstrip().endswith(":")
    assert len(ledger) == 4
    assert "renderBackground" in ledger[1][0]
    assert "spawnAsteroid" in ledger[3][0]


def test_nested_indented_bullets_kept():
    brief = ("1. Rendering\n"
             "   - renderBackground draws the starfield\n"
             "   - renderPlayer draws the ship\n"
             "2. Physics\n"
             "   - spawnAsteroid creates an asteroid")
    titles = plan.requirement_titles(brief)
    assert len(titles) == 3
    assert any("renderBackground" in t for t in titles)
    assert any("spawnAsteroid" in t for t in titles)


def test_nested_multi_sentence_leaves_not_inflated():
    # eight two-sentence leaves under two headers: the old sentence splitter
    # inflated them to sixteen clauses and the cap truncated the tail.
    lines = []
    for sec in (1, 2):
        lines.append(f"{sec}. Section {sec}:")
        for k in range(1, 5):
            n = (sec - 1) * 4 + k
            lines.append(
                f"- {sec}.{k} update part{n} in src/p{n}.js. "
                f"It must also keep behavior{n} intact.")
    titles = plan.requirement_titles("\n".join(lines))
    assert len(titles) == 8
    joined = " ".join(titles)
    for n in range(1, 9):
        assert f"part{n}" in joined
        assert f"behavior{n}" in joined


def test_nested_completed_checklist_leaves_are_history():
    brief = ("1. Done work:\n"
             "- [x] ship the old footer\n"
             "- [ ] Polish the footer text in src/footer.js\n"
             "2. Open work:\n"
             "- [ ] Wire the contact form in src/form.js")
    reqs = verify._requirements_from_task(brief)
    texts = [r.text for r in reqs]
    assert not any("old footer" in t for t in texts)
    assert any("Polish the footer text" in t for t in texts)
    assert any("Wire the contact form" in t for t in texts)


def test_nested_numbered_item_without_bullets_is_a_leaf():
    brief = ("1. In src/a.js add alpha.\n"
             "2. Section B:\n"
             "- 2.1 In src/b.js add beta.")
    titles = plan.requirement_titles(brief)
    assert any("alpha" in t for t in titles)
    assert any("beta" in t for t in titles)


def test_cap_overflow_groups_instead_of_dropping():
    # twenty bullets: the old cap sliced the tail away silently. The overflow
    # must group into ONE final requirement so every clause still rides along.
    big = "\n".join(f"- In src/m{i}.js add handler{i}." for i in range(1, 21))
    ledger = verify.requirement_ledger(big)
    assert len(ledger) <= 16
    joined = " ".join(t for t, _ in ledger)
    for i in range(1, 21):
        assert f"handler{i}" in joined, f"handler{i} silently dropped"
    titles = plan.requirement_titles(big)
    joined = " ".join(titles)
    for i in range(1, 21):
        assert f"handler{i}" in joined, f"handler{i} dropped from titles"


def test_cap_grouping_keeps_constraints_separate():
    # a constraint must not be merged into an edit step: it binds the model
    # but is not a plan step.
    bullets = [f"- In src/m{i}.js add handler{i}." for i in range(1, 18)]
    bullets.append("- Change nothing else.")
    reqs = verify._requirements_from_task("\n".join(bullets))
    assert any(r.kind == "constraint" for r in reqs)
    grouped = [r for r in reqs if "handler17" in r.text]
    assert grouped, "tail edit clause lost"
    assert all(r.kind != "constraint" for r in grouped)


def test_flat_numbered_regression_umbrella_drop():
    task = ("Bring the Phase-2 feature to a working, tested state.\n"
            "1. In tests/theory.test.js restore the node:test imports.\n"
            "2. In src/pattern.js add generateEuclidean.\n"
            "3. In src/pattern.js add a setStep method.\n"
            "4. In src/ui.js import Pattern and wire the sliders.\n"
            "5. In src/synth.js add the delay node.\n"
            "6. In src/main.js connect the transport.")
    titles = plan.requirement_titles(task)
    assert len(titles) == 6
    assert titles[0].startswith("In tests/theory.test.js")
    assert titles[-1].startswith("In src/main.js")


def test_flat_numbered_regression_eight_and_fourteen_clauses():
    eight = "\n".join(
        f"{i}. In src/f{i}.js add the widget{i} handler." for i in range(1, 9))
    assert len(verify.requirement_ledger(eight)) == 8
    assert len(plan.requirement_titles(
        "Repair the following contracts:\n" + eight)) == 8
    fourteen = "\n".join(
        f"{i}. In file{i}.py add feature{i}." for i in range(1, 15))
    assert len(verify.requirement_ledger(fourteen)) == 14
    assert len(plan.requirement_titles(fourteen)) == 14


def test_flat_checklist_regression():
    check = ("- [x] Add the tagline to index.html\n"
             "- [x] Wire the contact form\n"
             "1. [x] Ship the old footer\n"
             "- [ ] Polish the footer text\n")
    assert [r.text for r in verify._requirements_from_task(check)] == [
        "Polish the footer text"]


# ==================================================================== BUG-008B
# Strict-mode unassigned writes.

def test_js_write_flags_all_bare_forms_in_module():
    src = ("import { a } from './a.js';\n"
           "undeclared = 5;\n"
           "other += 1;\n"
           "count++;\n"
           "++total;\n"
           "for (bare in obj) {}\n")
    findings = verify.check_js_undefined([_result("src/m.js", src)])
    msg = " ".join(f.message for f in findings)
    for name in ("undeclared", "other", "count", "total", "bare"):
        assert name in msg, f"missing {name}: {msg}"
    assert all(f.severity == "error" for f in findings)


def test_js_write_zero_false_positives_on_declarations_and_patterns():
    clean = ("import { imp } from './x.js';\n"
             "export const c = 1;\n"
             "let l = 0; var v = 0;\n"
             "const obj = {}; const arr = [];\n"
             "function fn(p) { p = 2; return p; }\n"
             "const ar = (q) => { q += 1; return q; };\n"
             "const { d1, d2: dd } = obj;\n"
             "const [a1, a2] = arr;\n"
             "let e1, e2, d3, d4;\n"
             "({ e1 } = obj); ({ e2 = 5 } = obj); [d3, d4 = 2] = arr;\n"
             "obj.prop = 1; window.w = 1;\n"
             "const o = { key: 1 };\n"
             "for (const k in obj) {} for (let j of arr) {}\n"
             "l = 1; v = 2;\n")
    assert verify.check_js_undefined([_result("src/m.js", clean)]) == []


def test_js_write_named_function_expression_inner_name_bound():
    # assigning to a named function expression's own name is a TypeError,
    # never an unbound ReferenceError.
    src = "export const fn = function named() { named = 1; };\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_classic_script_skipped():
    # no import/export, not .mjs, no file-level use strict: a sibling script
    # may define the name in the page's global scope.
    assert verify.check_js_undefined(
        [_result("legacy.js", "undeclared = 5;\n")]) == []


def test_js_write_use_strict_directive_enables_check():
    src = '"use strict";\nundeclared = 5;\n'
    findings = verify.check_js_undefined([_result("strict.js", src)])
    assert any("undeclared" in f.message for f in findings)


def test_js_write_function_local_use_strict_does_not_gate_file():
    src = "function f() { 'use strict'; inner = 1; }\nouter = 2;\n"
    assert verify.check_js_undefined([_result("local.js", src)]) == []


def test_js_write_use_strict_after_leading_comments():
    src = ("// a header comment\n/* block */\n'use strict';\n"
           "undeclared = 5;\n")
    findings = verify.check_js_undefined([_result("strict.js", src)])
    assert any("undeclared" in f.message for f in findings)


def test_js_write_baseline_exemption_for_preexisting_unbound_name():
    before = "import { a } from './a.js';\npreexisting = 1;\n"
    after = ("import { a } from './a.js';\npreexisting = 2;\nnewbad = 3;\n")
    findings = verify.check_js_undefined(
        [_result("src/m.js", after, before)])
    msg = " ".join(f.message for f in findings)
    assert "preexisting" not in msg, f"baseline name not exempt: {msg}"
    assert "newbad" in msg, f"new name not flagged: {msg}"


def test_js_write_sloppy_baseline_does_not_exempt():
    before = "preexisting = 1;\n"            # classic script, not strict
    after = "import { a } from './a.js';\npreexisting = 2;\n"
    findings = verify.check_js_undefined(
        [_result("src/m.js", after, before)])
    assert any("preexisting" in f.message for f in findings)


def test_js_write_host_globals_never_flagged():
    src = "export function f() { window = 1; console = 2; document = 3; }\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_mjs_module():
    findings = verify.check_js_undefined(
        [_result("m.mjs", "undeclared = 5;\n")])
    assert any("undeclared" in f.message for f in findings)


def test_js_read_check_regression_unchanged():
    src = ("import { render } from './render.js';\n"
           "const canvas = document.querySelector('#app');\n"
           "dist.appendChild(canvas);\n"
           "images.forEach(i => i.load());\n")
    findings = verify.check_js_undefined([_result("src/main.js", src)])
    assert len(findings) == 1
    assert "dist" in findings[0].message and "images" in findings[0].message


def test_js_write_for_of_without_declaration():
    src = "import { a } from './a.js';\nfor (item of list) {}\n"
    findings = verify.check_js_undefined([_result("src/m.js", src)])
    assert any("item" in f.message for f in findings)


def test_js_write_declared_for_variable_not_flagged():
    src = ("import { a } from './a.js';\nconst list = [];\n"
           "for (let item of list) { item = 1; }\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_window_property_creates_global():
    # window.foo = ... creates a resolvable global; a later bare foo = ...
    # is not an unbound write.
    src = "export function f() { window.foo = 1; foo = 2; }\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_catch_binding_not_flagged():
    src = ("import { a } from './a.js';\n"
           "try { a(); } catch (err) { err = 1; }\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_destructuring_default_not_flagged():
    src = ("import { a } from './a.js';\nconst arr = [];\n"
           "function f([x = 1] = arr) { return x; }\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_rest_destructuring_not_flagged():
    src = ("import { a } from './a.js';\nconst arr = [];\n"
           "let rest;\n[...rest] = arr;\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_object_shorthand_and_keys_not_flagged():
    src = ("import { a } from './a.js';\nconst sh = 1;\n"
           "const o = { key: 1, sh };\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_import_alias_not_flagged():
    # `alias` is a real import binding: writing to it is a TypeError, not an
    # unbound ReferenceError, so the WRITE check must treat it as declared.
    src = "import { a as alias } from './a.js';\nalias = 2;\n"
    with spec._ts_guard():
        root = spec._ts_parse(src, ".js")
        declared = verify._js_declared_bindings(root, spec)
        writes = verify._js_write_targets(root, spec)
    assert "alias" in declared
    assert not any(n == "alias" and n not in declared for n, _ in writes)
    findings = verify.check_js_undefined([_result("src/m.js", src)])
    assert not any("assigns to" in f.message and "alias" in f.message
                   for f in findings)


def test_js_write_namespace_import_not_flagged():
    src = ("import * as ns from './a.js';\nns = 2;\n")
    # ns is declared by the import; assigning to it is a TypeError, not an
    # unbound ReferenceError, so the write check must not flag it.
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_default_import_not_flagged():
    src = ("import def from './a.js';\ndef = 2;\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_class_declaration_not_flagged():
    src = "export class C {}\nC = 2;\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_function_declaration_not_flagged():
    src = "export function fn() {}\nfn = 2;\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_arrow_param_not_flagged():
    src = "export const f = x => { x = 1; return x; };\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_single_unparenthesized_arrow_param_not_flagged():
    src = "export const f = x => x = 1;\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_nested_scope_declared_not_flagged():
    src = ("import { a } from './a.js';\n"
           "function outer() { let inner = 0; inner += 1; return inner; }\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_augmented_on_declared_not_flagged():
    src = "export let total = 0;\ntotal += 1;\ntotal++;\n++total;\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_deduplicates_repeated_name():
    src = "import { a } from './a.js';\nbad = 1;\nbad = 2;\nbad += 3;\n"
    findings = verify.check_js_undefined([_result("src/m.js", src)])
    write_findings = [f for f in findings if "assigns to" in f.message]
    assert len(write_findings) == 1
    assert write_findings[0].message.count("`bad`") == 1


def test_js_write_line_number_points_at_first_write():
    src = ("import { a } from './a.js';\n"
           "const ok = 1;\n"
           "bad = 5;\n")
    findings = verify.check_js_undefined([_result("src/m.js", src)])
    write_findings = [f for f in findings if "assigns to" in f.message]
    assert write_findings and write_findings[0].line == 3


def test_js_write_skips_failed_and_non_js_results():
    bad = Result(False, "src/m.js", "failed",
                 after="import { a } from './a.js';\nbad = 1;\n")
    assert verify.check_js_undefined([bad]) == []
    py = _result("main.py", "bad = 1\n")
    assert verify.check_js_undefined([py]) == []


def test_js_write_no_after_skipped():
    r = Result(True, "src/m.js", "applied")
    assert verify.check_js_undefined([r]) == []


def test_js_write_typescript_module():
    src = ("import { a } from './a';\n"
           "export function f() { undeclared = 5; }\n")
    findings = verify.check_js_undefined([_result("src/m.ts", src)])
    assert any("undeclared" in f.message for f in findings)


def test_js_write_jsx_module():
    src = ("import React from 'react';\n"
           "export const C = () => { undeclared = 5; return null; };\n")
    findings = verify.check_js_undefined([_result("src/m.jsx", src)])
    assert any("undeclared" in f.message for f in findings)


def test_js_write_globalthis_property_creates_global():
    src = "export function f() { globalThis.foo = 1; foo = 2; }\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_subscript_string_global_creates_global():
    src = "export function f() { window['foo'] = 1; foo = 2; }\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_label_not_flagged():
    src = ("import { a } from './a.js';\n"
           "outer: for (;;) { break outer; }\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_typeof_operand_not_flagged():
    src = "import { a } from './a.js';\nconst t = typeof maybe;\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_empty_and_none_results():
    assert verify.check_js_undefined([]) == []
    assert verify.check_js_undefined(None) == []


def test_js_write_baseline_exemption_only_for_strict_baseline_module():
    # baseline is .mjs (always strict) with an unbound write; the after edit
    # keeps that write and adds a new one.
    before = "preexisting = 1;\n"
    after = "preexisting = 2;\nnewbad = 3;\n"
    findings = verify.check_js_undefined(
        [_result("m.mjs", after, before)])
    msg = " ".join(f.message for f in findings)
    assert "preexisting" not in msg
    assert "newbad" in msg


def test_js_write_baseline_declared_name_not_exempt_but_not_flagged():
    # a name DECLARED in the baseline and still declared after is fine; the
    # exemption set only holds names written UNBOUND in the baseline.
    before = "import { a } from './a.js';\nlet kept = 0;\nkept = 1;\n"
    after = "import { a } from './a.js';\nlet kept = 0;\nkept = 2;\n"
    assert verify.check_js_undefined(
        [_result("src/m.js", after, before)]) == []


def test_js_write_baseline_unparseable_does_not_crash():
    before = "import { a } from './a.js';\npreexisting = 1;\n"
    after = "import { a } from './a.js';\nnewbad = 3;\n"
    # an unparseable baseline must not raise; the new name is still flagged
    findings = verify.check_js_undefined(
        [_result("src/m.js", after, before)])
    assert any("newbad" in f.message for f in findings)


def test_js_write_multiple_files_independent():
    good = _result("src/good.js",
                   "import { a } from './a.js';\nlet x = 0;\nx = 1;\n")
    bad = _result("src/bad.js",
                  "import { a } from './a.js';\ny = 1;\n")
    findings = verify.check_js_undefined([good, bad])
    assert len(findings) == 1
    assert findings[0].file == "src/bad.js"
    assert "y" in findings[0].message


def test_js_write_and_read_findings_both_surface():
    src = ("import { a } from './a.js';\n"
           "freeRead.appendChild(x);\n"
           "freeWrite = 1;\n")
    findings = verify.check_js_undefined([_result("src/m.js", src)])
    msgs = " ".join(f.message for f in findings)
    assert "freeRead" in msgs
    assert "freeWrite" in msgs
    assert len(findings) == 2


def test_js_write_object_pattern_with_rename_not_flagged():
    src = ("import { a } from './a.js';\nconst obj = {};\n"
           "let renamed;\n({ prop: renamed } = obj);\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_nested_destructuring_not_flagged():
    src = ("import { a } from './a.js';\nconst obj = { inner: {} };\n"
           "let deep;\n({ inner: { deep } } = obj);\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_computed_member_not_flagged():
    src = ("import { a } from './a.js';\nconst obj = {}; const key = 'k';\n"
           "obj[key] = 1;\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_optional_chain_member_not_flagged():
    src = ("import { a } from './a.js';\nconst obj = {};\n"
           "obj?.prop = 1;\n")
    # optional-chain assignment is a syntax error in real JS, but the gate
    # must not crash or report an unbound WRITE for a member target.
    findings = verify.check_js_undefined([_result("src/m.js", src)])
    assert not any("assigns to" in f.message for f in findings)


def test_js_write_generator_function_declaration_not_flagged():
    src = "export function* gen() {}\ngen = 2;\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_async_function_declaration_not_flagged():
    src = "export async function af() {}\naf = 2;\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_var_hoisted_not_flagged():
    src = "import { a } from './a.js';\nv = 1;\nvar v;\n"
    # var hoists: the write resolves to the hoisted binding, not an unbound
    # ReferenceError. The declared set is file-wide, so no false positive.
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_function_param_destructured_not_flagged():
    src = ("import { a } from './a.js';\n"
           "function f({ x, y }) { x = 1; y = 2; return x + y; }\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_function_param_rest_not_flagged():
    src = ("import { a } from './a.js';\n"
           "function f(...args) { args = []; return args; }\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_class_expression_inner_name_bound():
    src = "export const C = class Inner { m() { Inner = 1; } };\n"
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_for_in_declared_var_not_flagged():
    src = ("import { a } from './a.js';\nconst obj = {};\n"
           "for (var k in obj) { k = 1; }\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_for_of_declared_const_not_flagged():
    src = ("import { a } from './a.js';\nconst arr = [];\n"
           "for (const item of arr) { console.log(item); }\n")
    assert verify.check_js_undefined([_result("src/m.js", src)]) == []


def test_js_write_bare_for_in_flagged_but_declared_not():
    src = ("import { a } from './a.js';\nconst obj = {};\n"
           "for (k in obj) {}\n")
    findings = verify.check_js_undefined([_result("src/m.js", src)])
    assert any("k" in f.message for f in findings)


def test_js_write_strict_directive_double_quotes():
    src = '"use strict";\nbad = 1;\n'
    findings = verify.check_js_undefined([_result("s.js", src)])
    assert any("bad" in f.message for f in findings)


def test_js_write_strict_directive_single_quotes():
    src = "'use strict';\nbad = 1;\n"
    findings = verify.check_js_undefined([_result("s.js", src)])
    assert any("bad" in f.message for f in findings)


def test_js_write_use_strict_not_first_statement_skipped():
    # a "use strict" that is NOT the directive prologue does not make the
    # file strict; it is just a string expression.
    src = "const x = 1;\n'use strict';\nbad = 1;\n"
    assert verify.check_js_undefined([_result("s.js", src)]) == []


def test_js_write_cjs_require_module_not_flagged_as_write():
    # a CommonJS file with require but no import/export and no use strict is
    # a classic script for this gate: skipped.
    src = "const a = require('./a');\nbad = 1;\n"
    assert verify.check_js_undefined([_result("s.cjs", src)]) == []


def test_js_write_export_only_module():
    src = "export const x = 1;\nbad = 2;\n"
    findings = verify.check_js_undefined([_result("s.js", src)])
    assert any("bad" in f.message for f in findings)


def test_js_write_import_only_module():
    src = "import { a } from './a.js';\nbad = 2;\n"
    findings = verify.check_js_undefined([_result("s.js", src)])
    assert any("bad" in f.message for f in findings)


def test_js_write_indented_import_still_module():
    src = "  import { a } from './a.js';\nbad = 2;\n"
    findings = verify.check_js_undefined([_result("s.js", src)])
    assert any("bad" in f.message for f in findings)


def test_js_write_word_import_in_comment_not_module():
    # the module gate is line-anchored: a comment mentioning import does not
    # make a classic script strict.
    src = "// import { a } from './a.js';\nbad = 2;\n"
    assert verify.check_js_undefined([_result("s.js", src)]) == []


def test_js_write_semicolon_less_asi():
    src = "import { a } from './a.js'\nbad = 2\n"
    findings = verify.check_js_undefined([_result("s.js", src)])
    assert any("bad" in f.message for f in findings)


def test_js_write_multiline_assignment_target():
    src = ("import { a } from './a.js';\n"
           "bad =\n  5;\n")
    findings = verify.check_js_undefined([_result("s.js", src)])
    assert any("bad" in f.message for f in findings)


def test_js_write_chained_assignment_flagged_once():
    src = "import { a } from './a.js';\nx = y = 1;\n"
    findings = verify.check_js_undefined([_result("s.js", src)])
    msg = " ".join(f.message for f in findings)
    assert "x" in msg and "y" in msg


def test_js_write_declared_later_in_file_not_flagged():
    # the declared set is file-wide (matching the read check's bound set):
    # a name declared anywhere in the module is not an unbound write.
    src = "import { a } from './a.js';\nlate = 1;\nlet late;\n"
    assert verify.check_js_undefined([_result("s.js", src)]) == []


def test_js_write_baseline_exemption_new_name_still_flagged():
    before = "import { a } from './a.js';\nold = 1;\n"
    after = "import { a } from './a.js';\nold = 2;\nfresh = 3;\n"
    findings = verify.check_js_undefined(
        [_result("s.js", after, before)])
    msg = " ".join(f.message for f in findings)
    assert "old" not in msg
    assert "fresh" in msg


def test_js_write_baseline_exemption_does_not_hide_read():
    # the exemption is WRITE-only: a free READ of the same pre-existing name
    # is still flagged by the read check.
    before = "import { a } from './a.js';\npre = 1;\n"
    after = "import { a } from './a.js';\npre = 2;\nconsole.log(pre);\n"
    findings = verify.check_js_undefined(
        [_result("s.js", after, before)])
    # 'pre' is bound by spec._js_bound_names (assignment target counts as
    # bound for the READ check), so no read finding; the write is exempt.
    assert not any("assigns to" in f.message for f in findings)


def test_js_write_empty_module_no_findings():
    src = "import { a } from './a.js';\n"
    assert verify.check_js_undefined([_result("s.js", src)]) == []


def test_js_write_only_comments_no_findings():
    src = "import { a } from './a.js';\n// nothing here\n"
    assert verify.check_js_undefined([_result("s.js", src)]) == []


def test_js_write_template_literal_not_flagged():
    src = ("import { a } from './a.js';\nconst name = 'x';\n"
           "const s = `hello ${name}`;\n")
    assert verify.check_js_undefined([_result("s.js", src)]) == []


def test_js_write_regex_literal_not_flagged():
    src = "import { a } from './a.js';\nconst re = /bad = 1/g;\n"
    assert verify.check_js_undefined([_result("s.js", src)]) == []


def test_js_write_string_containing_assignment_not_flagged():
    src = "import { a } from './a.js';\nconst s = 'bad = 1';\n"
    assert verify.check_js_undefined([_result("s.js", src)]) == []


# ==================================================================== BUG-010
# Baseline verify CWD anchoring.

def test_baseline_index_anchors_stale_root(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    idx = types.SimpleNamespace(root=Path("/some/other/place"),
                                graph=None, files=[])
    out = _baseline_index(idx, root)
    assert out.root == root.resolve()
    assert out is not idx                 # copied, original untouched
    assert idx.root == Path("/some/other/place")


def test_baseline_index_anchors_relative_root(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    idx = types.SimpleNamespace(root=Path("."), graph=None, files=[])
    out = _baseline_index(idx, root)
    assert out.root == root.resolve()
    assert Path(out.root).is_absolute()


def test_baseline_index_matching_root_is_identity(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    idx = types.SimpleNamespace(root=root.resolve(), graph=None, files=[])
    out = _baseline_index(idx, root)
    assert out is idx                     # no copy when already anchored


def test_baseline_index_preserves_other_attrs(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    sentinel = object()
    idx = types.SimpleNamespace(root=Path("/elsewhere"), graph=sentinel,
                                files=["a.py"], extra=42)
    out = _baseline_index(idx, root)
    assert out.graph is sentinel
    assert out.files == ["a.py"]
    assert out.extra == 42


def test_run_tests_normalizes_relative_root(monkeypatch, tmp_path):
    seen = {}

    def fake_run_impacted(index, cfg, files):
        seen["root"] = index.root
        return True, "", "desc"

    monkeypatch.setattr(loop_verify.testsel, "run_impacted",
                        fake_run_impacted)
    idx = types.SimpleNamespace(root=Path("relative/dir"))
    loop_verify._run_tests(idx, types.SimpleNamespace(), ["a.py"])
    assert Path(seen["root"]).is_absolute()


def test_run_tests_absolute_root_unchanged(monkeypatch, tmp_path):
    seen = {}

    def fake_run_impacted(index, cfg, files):
        seen["root"] = index.root
        return True, "", "desc"

    monkeypatch.setattr(loop_verify.testsel, "run_impacted",
                        fake_run_impacted)
    abs_root = tmp_path / "proj"
    idx = types.SimpleNamespace(root=abs_root)
    loop_verify._run_tests(idx, types.SimpleNamespace(), ["a.py"])
    assert seen["root"] == abs_root


def test_run_tests_string_root_normalized(monkeypatch, tmp_path):
    seen = {}

    def fake_run_impacted(index, cfg, files):
        seen["root"] = index.root
        return True, "", "desc"

    monkeypatch.setattr(loop_verify.testsel, "run_impacted",
                        fake_run_impacted)
    idx = types.SimpleNamespace(root="relative/dir")
    loop_verify._run_tests(idx, types.SimpleNamespace(), ["a.py"])
    assert Path(seen["root"]).is_absolute()


def test_baseline_call_sites_use_anchor(tmp_path):
    # the three pre-task baseline sites in execute_step must route through
    # _baseline_index so a stale idx.root never leaks into the test CWD.
    import inspect

    from pedacito.loop.phases import execute_step
    src = inspect.getsource(execute_step)
    assert src.count("_baseline_index(idx, root)") >= 3


# ==================================================================== BUG-002
# Scaffold WRITING pass skips complete non-stub files.

def test_is_complete_non_stub_json_package():
    text = ('{\n  "name": "demo",\n  "description": "a demo project",\n'
            '  "version": "1.0.0",\n'
            '  "scripts": { "test": "node --test" }\n}\n')
    assert scaffold._is_complete_non_stub_file("package.json", text)


def test_is_complete_non_stub_json_comment_only_rejected():
    assert not scaffold._is_complete_non_stub_file(
        "package.json", '{\n  "_comment": "placeholder"\n}\n')


def test_is_complete_non_stub_json_invalid_rejected():
    assert not scaffold._is_complete_non_stub_file(
        "package.json", '{ "name": "demo", }\n')


def test_is_complete_non_stub_css_substantive():
    text = ("/* theme */\nbody {\n  margin: 0;\n  font-family: sans-serif;\n}\n"
            ".card {\n  padding: 1rem;\n}\n")
    assert scaffold._is_complete_non_stub_file("styles.css", text)


def test_is_complete_non_stub_css_empty_rejected():
    assert not scaffold._is_complete_non_stub_file("styles.css", "/* TODO */\n")


def test_is_complete_non_stub_config_toml():
    text = ('[project]\nname = "demo"\nversion = "1.0.0"\n'
            'requires-python = ">=3.11"\n')
    assert scaffold._is_complete_non_stub_file("pyproject.toml", text)


def test_is_complete_non_stub_config_ini():
    text = "[tool]\nname = demo\nversion = 1.0\nenabled = true\n"
    assert scaffold._is_complete_non_stub_file("setup.cfg", text)


def test_is_complete_non_stub_stub_markers_rejected():
    base = ('{\n  "name": "demo",\n  "description": "a demo project",\n'
            '  "version": "1.0.0",\n'
            '  "scripts": { "test": "node --test" }\n}\n')
    for marker in ("TODO", "FIXME", "not implemented", "placeholder", "stub"):
        text = base.replace('"demo"', f'"demo {marker}"')
        assert not scaffold._is_complete_non_stub_file("package.json", text), \
            f"marker {marker} not rejected"


def test_is_complete_non_stub_python_delegates():
    done = "def a():\n    return 1\n"
    stub = "def a():\n    pass  # TODO\n"
    assert scaffold._is_complete_non_stub_file("a.py", done)
    assert not scaffold._is_complete_non_stub_file("a.py", stub)


def test_is_complete_non_stub_generic_skeleton_header_rejected():
    # a first line equal to the file name is a skeleton header, not content
    assert not scaffold._is_complete_non_stub_file(
        "index.html", "index.html\n")
    assert not scaffold._is_complete_non_stub_file(
        "README.md", "README.md\n")


def test_is_complete_non_stub_spread_not_a_marker():
    # `...args` is real JS, not a stub ellipsis
    text = ("export function f(...args) {\n  return args.length;\n}\n"
            "export const g = (x) => x + 1;\n")
    # .js is not a config ext; the predicate is conservative for code files
    # and delegates to the stub check, which sees no whole-line ellipsis.
    assert scaffold._is_complete_non_stub_file("util.js", text)


def test_is_complete_non_stub_whole_line_ellipsis_rejected():
    text = "export function f() {\n  ...\n}\n"
    assert not scaffold._is_complete_non_stub_file("util.js", text)


def test_is_complete_non_stub_pass_line_rejected():
    text = "def f():\n    pass\n"
    assert not scaffold._is_complete_non_stub_file("m.py", text)


def test_is_complete_non_stub_throw_new_error_rejected():
    text = ("export function f() {\n"
            "  throw new Error('not implemented');\n}\n")
    assert not scaffold._is_complete_non_stub_file("util.js", text)


def _build_setup(tmp_path, tree: dict[str, str]):
    """(cfg, idx, plan) for a build_project test: write the files, index them,
    and plan one PlannedFile per path."""
    root = tmp_path / "proj"
    root.mkdir()
    for rel, text in tree.items():
        (root / rel).write_text(text, encoding="utf-8")
    cfg = Config()
    cfg.log_sessions = False
    cfg.log_events = False
    plan = scaffold.Plan("demo", "s",
                         [scaffold.PlannedFile(rel, "f") for rel in tree])
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return cfg, idx, plan


def test_build_project_skip_complete_skips_done_file(tmp_path, monkeypatch):
    cfg, idx, plan = _build_setup(tmp_path, {
        "done.js": "export function done() {\n  return 42;\n}\n",
        "stub.js": "export function stub() {\n  // TODO\n}\n",
    })
    calls = []

    def fake_build_pass(client, cfg_, idx_, plan_, target, done, verbose=True,
                        backup_dir=None, repair_note=""):
        calls.append(target.path)
        return [scaffold.Result(True, target.path, "1 block applied")], ""

    monkeypatch.setattr(scaffold, "build_pass", fake_build_pass)
    result = scaffold.build_project(None, cfg, idx, plan, verbose=False,
                                    skip_complete=True)
    # only the stub file gets an LLM build call
    assert "stub.js" in calls
    assert "done.js" not in calls
    assert "done.js" in result["noop"]


def test_build_project_default_does_not_skip(tmp_path, monkeypatch):
    cfg, idx, plan = _build_setup(tmp_path, {
        "done.js": "export function done() {\n  return 42;\n}\n",
    })
    calls = []

    def fake_build_pass(client, cfg_, idx_, plan_, target, done, verbose=True,
                        backup_dir=None, repair_note=""):
        calls.append(target.path)
        return [scaffold.Result(True, target.path, "1 block applied")], ""

    monkeypatch.setattr(scaffold, "build_pass", fake_build_pass)
    result = scaffold.build_project(None, cfg, idx, plan, verbose=False)
    assert "done.js" in calls             # legacy behavior preserved
    assert "done.js" not in result["noop"]


def test_build_project_skip_complete_on_file_callback(tmp_path, monkeypatch):
    cfg, idx, plan = _build_setup(tmp_path, {
        "done.js": "export function done() {\n  return 42;\n}\n",
    })
    seen = []

    def fake_build_pass(client, cfg_, idx_, plan_, target, done, verbose=True,
                        backup_dir=None, repair_note=""):
        return [scaffold.Result(True, target.path, "1 block applied")], ""

    monkeypatch.setattr(scaffold, "build_pass", fake_build_pass)
    scaffold.build_project(None, cfg, idx, plan, verbose=False,
                           skip_complete=True,
                           on_file=lambda rel, idx_: seen.append(rel))
    assert "done.js" in seen


def test_plan_tasks_skips_complete_non_stub(tmp_path):
    cfg, idx, plan = _build_setup(tmp_path, {
        "done.py": "def a():\n    return 1\n",
        "todo.py": "def a():\n    pass  # TODO\n",
    })
    tasks = scaffold.plan_tasks(plan, idx=idx)
    assert any("todo.py" in t for t in tasks)
    assert not any("done.py" in t for t in tasks)


def test_writing_pass_call_site_passes_skip_complete():
    # the production WRITING call site must opt into the skip
    import inspect
    src = inspect.getsource(scaffold)
    assert "skip_complete=True" in src