"""WP-8409: v0.8.4 gates and honesty fixes (TUI-02, CLI-10, TUI-03, DOM-01, CLI-05).

One section per defect from the overnight dogfood report:

  TUI-02  frontend-gate false-green: a rollback must mark the write failed and
          surface the concrete gate failure; a sibling file queued in the plan
          must be pending, not a hard contract error.
  CLI-10  the stub-test assertion gate must cover gather/shell writes, not just
          answer-phase edit results.
  TUI-03  a plain "Create <new file>" task must be framed as a creation and get
          a targeted empty-SEARCH retry instead of failing.
  DOM-01  `onended` gain cleanup must not false-positive `audio_graph_disconnected`.
  CLI-05  coverage must not treat inline-code fragments (file paths, ellipsis
          snippets, slash-abbreviated property expressions) as verbatim literals.

Every test is hermetic: monkeypatched gates/runner, no network, no browser.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import domcheck, index as index_mod, loop, verify  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import Result, apply_edits, symbol_shrink_refusal  # noqa: E402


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


# ==================================================================== TUI-02

def test_frontend_rollback_marks_result_failed_and_surfaces_violation(
        tmp_path, monkeypatch):
    """Fix 1: a rejected write must come back ok=False with the concrete
    gate failure in the findings, never a silent `verify: 0 error(s)`."""
    _w(tmp_path, "main.js", "document.getElementById('app');\n")
    backup = tmp_path / "snapshot"
    _w(backup, "main.js", "document.getElementById('app');\n")
    err = ("FrontendContractError in main.js:1: queries DOM element "
           "'#missing', but index.html only defines ids ['app']")
    monkeypatch.setattr(loop, "_new_frontend_errors",
                        lambda root, c, files: [err])

    class _Agent:
        def _repair_from_findings(self, *a, **k):
            return ""

        def _apply_once(self, *a, **k):
            return []

    cfg = _cfg(frontend_contracts=True, verify_tests=False, repair_rounds=0)
    collect = []
    broken = "document.getElementById('missing');\n"
    res, _reply, tests_ok, _pre = loop._post_edit_tests(
        tmp_path, cfg, _Agent(), types.SimpleNamespace(root=tmp_path), "task",
        [_result("main.js", "document.getElementById('app');\n", broken)],
        "reply", backup, None, ["main.js"], collect=collect)

    assert tests_ok is False
    assert res[0].ok is False
    assert "rolled back after unresolved frontend contract failure" \
        in res[0].message
    assert any(f.kind == "frontend" and "queries DOM element '#missing'"
               in f.message for f in collect)
    # the workspace went back to its pre-task bytes
    assert (tmp_path / "main.js").read_text(
        encoding="utf-8") == "document.getElementById('app');\n"


def test_pending_script_asset_is_not_a_hard_error(tmp_path):
    """Fix 2: an index.html <script src="src/main.js"> whose sibling is still
    queued in the plan must be pending, not a hard contract error."""
    asset = ("FrontendContractError in index.html:5: references missing "
             "script asset 'src/main.js' -- create the file or fix the path; "
             "the browser would 404 it")
    blocking, notes = verify.creation_aware_frontend_errors(
        tmp_path, [asset], pending_files=["src/main.js"])
    assert blocking == []
    assert notes and "pending" in notes[0]
    # not queued -> still blocking
    blocking, _ = verify.creation_aware_frontend_errors(
        tmp_path, [asset], pending_files=["src/other.js"])
    assert blocking == [asset]


def test_queued_plan_files_mines_scaffold_siblings():
    files = verify.queued_plan_files([
        "- [ ] Create index.html loading src/main.js via <script src>",
        "- [ ] Create src/main.js",
    ])
    assert "index.html" in files and "src/main.js" in files


# ==================================================================== CLI-10

def test_assertion_gate_flags_gather_written_stub():
    stub = Result(True, "tests/stub.test.js", "gather-phase mutation",
                  after="// nothing here\n")
    findings = verify.check_test_assertions([], gather_edits=[stub])
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert findings[0].kind == "empty_tests"
    assert findings[0].file == "tests/stub.test.js"


def test_assertion_gate_accepts_real_gather_assertions():
    real = Result(True, "tests/real.test.js", "gather-phase mutation",
                  after="const assert = require('node:assert');\n"
                        "assert.strictEqual(2, 2);\n")
    assert verify.check_test_assertions([], gather_edits=[real]) == []


def test_check_wires_gather_mutations_into_assertion_gate(tmp_path):
    """`verify.check` must hand the gather-mutation ledger to the assertion
    gate, so a comment-only stub written during lookup is rejected."""
    _w(tmp_path, "tests/stub.test.js", "// nothing here\n")
    cfg = _cfg()
    cfg._task_mutations = ["tests/stub.test.js"]
    idx = index_mod.build([str(tmp_path)], cfg, root=tmp_path,
                          summarise=False, verbose=False)
    agent = Agent(idx, None, cfg)
    findings = verify.check(agent, "add tests", "no edits", [])
    assert any(f.kind == "empty_tests" and f.file == "tests/stub.test.js"
               for f in findings)


# ==================================================================== TUI-03

def test_create_targets_mines_only_create_verbs():
    assert verify.create_targets(
        "Create src/levels.js with a level system") == ["src/levels.js"]
    assert verify.create_targets("Add a test for main.py") == []
    got = verify.create_targets(
        "Create index.html that loads src/main.js")
    assert "index.html" in got and "src/main.js" in got


def test_create_file_task_retries_with_empty_search_guidance(
        tmp_path, monkeypatch, capsys):
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "goal", ["Create src/levels.js"])
    idx = types.SimpleNamespace(root=tmp_path)
    attempts = []

    def fake_run_task(root, cfg_, client, agent, idx_, task, **kw):
        attempts.append(task)
        if len(attempts) == 1:
            return loop.TaskResult(
                [Result(False, "src/levels.js",
                        "no edit matched: this path does not exist yet. To "
                        "CREATE the file, emit exactly one block for it with "
                        "an EMPTY SEARCH section")],
                "reply", False, [], idx_)
        return loop.TaskResult(
            [Result(True, "src/levels.js", "applied", "", "", "// levels\n")],
            "reply", True, ["src/levels.js"], idx_)

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    cfg = _cfg()
    code = loop.run_loop(tmp_path, cfg, None, idx, plan_path, apply=True)
    assert code == 0
    assert len(attempts) == 2
    # the retry carried the empty-SEARCH creation guidance
    assert "EMPTY SEARCH" in attempts[1]
    text = plan_path.read_text(encoding="utf-8")
    assert "- [x] Create src/levels.js" in text


def test_create_targets_guidance_is_injected(tmp_path, monkeypatch, capsys):
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "goal", ["Create src/levels.js"])
    idx = types.SimpleNamespace(root=tmp_path)
    seen = []

    def fake_run_task(root, cfg_, client, agent, idx_, task, **kw):
        seen.append(task)
        return loop.TaskResult(
            [Result(True, "src/levels.js", "applied", "", "", "// levels\n")],
            "reply", True, ["src/levels.js"], idx_)

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    cfg = _cfg()
    code = loop.run_loop(tmp_path, cfg, None, idx, plan_path, apply=True)
    assert code == 0
    assert seen and "CREATE-NEW-FILE GUIDANCE" in seen[0]
    assert "EMPTY SEARCH" in seen[0]


# ==================================================================== DOM-01

def _anode(nid, ntype, ctx=1):
    return {"id": nid, "ctx": ctx, "type": ntype, "started": False}


def _actx(cid=1, kind="realtime", state="running", dest=2):
    return {"id": cid, "kind": kind, "state": state, "resumeCalls": 1,
            "resumeInGesture": 1, "createdInGesture": True, "dest": dest}


def _audio_report(nodes, edges, starts, contexts, gains, connects,
                  ever_edges=None):
    rep = {"nodes": nodes, "edges": edges, "starts": starts,
           "contexts": contexts, "paramIssues": [], "gains": gains,
           "connectCalls": connects}
    if ever_edges is not None:
        rep["everEdges"] = ever_edges
    return rep


def _probe(play=False):
    return {"playClicked": play, "playLabel": "Play", "stepToggled": False,
            "stepsActiveBefore": 0, "stepCandidates": 0,
            "startedBefore": 0, "startedAfter": 0, "mediaPlaying": 0,
            "audioMode": ""}


def _onended_cleanup_report(ever_edges):
    nodes = [_anode(2, "AudioDestinationNode"),
             _anode(3, "OscillatorNode"),
             _anode(4, "GainNode"),
             _anode(5, "GainNode")]
    # live edges after `onended = () => { osc.disconnect(); gain.disconnect(); }`:
    # only osc (a started source) keeps its outgoing edge; the intermediate
    # GainNode (never started) dropped gain -> master, and master -> dest.
    edges = [{"from": 3, "to": 4, "param": False}]
    starts = [{"node": 3, "ctx": 1, "time": 0}]
    gains = {"4": {"value": 1, "auto": []}, "5": {"value": 1, "auto": []}}
    return _audio_report(nodes, edges, starts, [_actx()], gains, 3,
                         ever_edges=ever_edges)


def test_onended_gain_cleanup_does_not_false_positive():
    rep = _onended_cleanup_report(
        ever_edges=[{"from": 3, "to": 4}, {"from": 4, "to": 5},
                    {"from": 5, "to": 2}])
    found = domcheck._audio_findings(rep, _probe())
    assert "audio_graph_disconnected" not in [f.kind for f in found]


def test_onended_without_monotonic_edges_still_reports_disconnect():
    # the pre-fix shape (no everEdges): the historical path is broken, so the
    # gate must still catch a genuinely disconnected graph.
    rep = _onended_cleanup_report(ever_edges=None)
    found = domcheck._audio_findings(rep, _probe())
    assert "audio_graph_disconnected" in [f.kind for f in found]


# ==================================================================== CLI-05

def test_literal_is_code_fragment():
    assert verify._literal_is_code_fragment("src/input.js")
    assert verify._literal_is_code_fragment(
        'window.addEventListener("keydown",...)')
    assert verify._literal_is_code_fragment("Math.atan2(..., ...)")
    assert verify._literal_is_code_fragment("event.clientX/clientY")
    assert verify._literal_is_code_fragment("README.md")
    # prose copy is never a code fragment
    assert not verify._literal_is_code_fragment("Here's a bit about me...")
    assert not verify._literal_is_code_fragment("Our Mission")
    assert not verify._literal_is_code_fragment("I build thoughtful software.")
    assert not verify._literal_is_code_fragment("and/or")


def test_coverage_ignores_inline_code_literals():
    task = ('Update `src/input.js` to bind `window.addEventListener("keydown",'
            ' ...)` computing `Math.atan2(..., ...)` and read `event.clientX/'
            'clientY`.')
    reqs = verify._requirements_from_task(task)
    literals = [lit for r in reqs for lit in r.literals]
    assert "src/input.js" not in literals
    assert not any("..." in lit or "\u2026" in lit for lit in literals)
    assert not any("clientX/clientY" in lit for lit in literals)
    assert not any("Math.atan2" in lit for lit in literals)


def test_coverage_keeps_prose_literals_with_ellipsis():
    reqs = verify._requirements_from_task(
        'Remove the "Our Mission" sub heading and add a '
        '"Here\'s a bit about me..." heading.')
    literals = [lit for r in reqs for lit in r.literals]
    assert "Here's a bit about me..." in literals
    assert "Our Mission" in literals


# ==================================================================== GUI-02/04

def test_js_undefined_flags_bare_free_identifiers():
    res = [_result("src/main.js", "", (
        "import { render } from './render.js';\n"
        "const canvas = document.querySelector('#app');\n"
        "dist.appendChild(canvas);\n"
        "images.forEach(i => i.load());\n"))]
    findings = verify.check_js_undefined(res)
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert "dist" in findings[0].message and "images" in findings[0].message


def test_js_undefined_accepts_bound_imported_and_global_names():
    res = [_result("src/main.js", "", (
        "import { dist } from './dist.js';\n"
        "const images = [new Image()];\n"
        "function render() { return window.innerWidth; }\n"
        "dist.appendChild(images[0]);\n"
        "console.log(typeof missing);\n"))]
    assert verify.check_js_undefined(res) == []


def test_js_undefined_skips_classic_scripts_and_property_names():
    # a classic script (no import/export) may reference a sibling <script>'s
    # global; the check stays silent rather than guessing
    res = [_result("legacy.js", "", "dist.append(1);\nimages.push(2);\n")]
    assert verify.check_js_undefined(res) == []
    # property names (`obj.dist`) are not bare references, and `typeof` never
    # throws -- a real module using only globals/bindings is clean
    res = [_result("src/main.js", "", (
        "export function setup(dom) {\n"
        "  dom.title = 'x';\n"
        "  return typeof dom;\n"
        "}\n"))]
    assert verify.check_js_undefined(res) == []


# ==================================================================== CLI-14

def test_literal_edit_format_meta_instructions_are_not_copy():
    for meta in ("SEARCH/REPLACE", "LINES 3-12", "do not modify",
                 "emit edit block", "anchored SEARCH/REPLACE"):
        assert verify._literal_is_code_fragment(meta), meta
    assert not verify._literal_is_code_fragment("Our Mission")
    assert not verify._literal_is_code_fragment("I build thoughtful software.")


def test_coverage_ignores_edit_format_meta_literals():
    task = ('Use a normal anchored "SEARCH/REPLACE" block and '
            '"do not modify" anything else, then emit an "edit block" for '
            '"LINES 3-12".')
    reqs = verify._requirements_from_task(task)
    literals = [lit for r in reqs for lit in r.literals]
    assert "SEARCH/REPLACE" not in literals
    assert "do not modify" not in literals
    assert "LINES 3-12" not in literals
    assert "edit block" not in literals


# ============================================================ WP-8419 TUI-08
# for-of/for-in loop variables and destructured parameters are bound names,
# never free identifiers.

def test_js_undefined_binds_for_of_and_for_in_loop_vars():
    res = [_result("src/main.js", "", (
        "export function run(floor, obj) {\n"
        "  for (const p of floor.plates) { console.log(p.x, p.y); }\n"
        "  for (const k in obj) { console.log(k); }\n"
        "  for (const {x, y} of floor.plates) { console.log(x, y); }\n"
        "}\n"))]
    assert verify.check_js_undefined(res) == []


def test_js_undefined_binds_destructured_params_with_defaults():
    res = [_result("src/main.js", "", (
        "export function play({type = 'sine', freq, dur, peak, attack}, "
        "[left, right]) {\n"
        "  return type + freq + dur + peak + attack + left + right;\n"
        "}\n"))]
    assert verify.check_js_undefined(res) == []


# ============================================================ WP-8419 P3-02

def test_js_tdz_flags_const_and_let_self_shadow():
    res = [_result("src/main.js", "", (
        "const TOWERS = TOWERS;\n"
        "let x = x + 1;\n"
        "export { TOWERS, x };\n"))]
    findings = verify.check_js_tdz(res)
    assert len(findings) == 2
    names = {f.line: f.message for f in findings}
    assert "TOWERS" in names[1] and "x" in names[2]


def test_js_tdz_skips_recursive_arrows_and_property_access():
    res = [_result("src/main.js", "", (
        "const f = () => f();\n"
        "const obj = { x: obj.x };\n"
        "const sh = { x };\n"
        "export { f, obj, sh, x };\n"))]
    assert verify.check_js_tdz(res) == []


# ============================================================ WP-8419 CLI-06

def test_duplicate_object_keys_are_scoped_per_object():
    # two separate objects each with an `x` key are NOT duplicates, and a
    # `Score: ` string literal is not a key.
    src = ("const a = { x: 1, y: 2 };\n"
           "const b = { x: 3 };\n"
           "function g() { return { name: 'a', val: 1 }; }\n"
           "const s = 'Score: ' + label;\n")
    assert verify._duplicate_object_keys(src, suffix=".js") == []
    # a real duplicate WITHIN one object is still flagged
    dup = "const o = { a: 1, a: 2 };\n"
    assert verify._duplicate_object_keys(dup, suffix=".js") == ["a"]


def test_check_duplicate_css_js_does_not_false_positive_across_objects():
    src = ("const a = { x: 1, y: 2 };\n"
           "const b = { x: 3 };\n"
           "const s = 'Score: ' + label;\n")
    findings = verify.check_duplicate_css_js([_result("main.js", "", src)])
    assert findings == []


# ============================================================ WP-8419 CLI-07

def test_deny_paths_from_task_mines_hard_deny_files():
    task = "Fix the level but do not modify src/game.js or package.json."
    assert verify.deny_paths_from_task(task) == ["src/game.js", "package.json"]


def test_exclude_denied_seeds_strips_denied_file_references(tmp_path):
    from pedacito.verify import Requirement
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "game.js").write_text("// game\n", encoding="utf-8")
    (tmp_path / "src" / "levels.js").write_text("// levels\n", encoding="utf-8")
    req = Requirement("remove the old copy", ["old", "copy"])
    req.anchors = [("src/game.js", 1, 1), ("src/levels.js", 1, 1)]
    req.terms = ["old", "game.js", "levels.js"]
    out = verify.exclude_denied_seeds(
        [req], "Fix it; do not modify src/game.js", root=tmp_path)
    assert out[0].anchors == [("src/levels.js", 1, 1)]
    assert "game.js" not in out[0].terms
    assert "levels.js" in out[0].terms


def test_unmet_requirements_skips_denied_files(tmp_path):
    from pedacito.verify import Requirement, RequirementTracker
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "game.js").write_text(
        "legacy-mode\n", encoding="utf-8")
    (tmp_path / "src" / "levels.js").write_text(
        "legacy-mode\n", encoding="utf-8")
    task = "Remove the phrase 'legacy-mode'; do not modify src/game.js"
    req = Requirement(task, ["legacy-mode"], kind="edit")
    req.literals = ["legacy-mode"]
    req.literal_remove = True
    tracker = RequirementTracker(task)
    tracker.items = [req]
    hits = verify.unmet_requirements(tmp_path, task, [], tracker=tracker)
    # src/game.js is hard-deny, so the only literal_hits point at levels.js
    for r in hits:
        assert all(h[0] == "src/levels.js" for h in r.literal_hits)


def test_deny_seed_filter_honours_blanket_rule(tmp_path):
    (tmp_path / "a.py").write_text("x\n", encoding="utf-8")
    denied = verify._deny_seed_filter(
        "add a feature; do not modify any existing file", root=tmp_path)
    assert denied("a.py")
    # a fresh creation is still in scope under the blanket rule
    assert not denied("brand_new.py")


# ============================================================ WP-8419 CLI-15

def _big_function(lines=31):
    return ("def updateGame(self):\n"
            + "\n".join(f"    line{i}()" for i in range(1, lines + 1)) + "\n")


def test_symbol_shrink_refusal_flags_large_block_deletion():
    needle = _big_function(31)
    repl = "def updateGame(self):\n    pass\n"
    refusal = symbol_shrink_refusal("game.py", needle, repl)
    assert refusal is not None and "shrink" in refusal
    # explicit rewrite/delete intent sanctions the shrink
    assert symbol_shrink_refusal("game.py", needle, repl,
                                 task="rewrite updateGame") is None
    # a block at or below the floor is never refused
    assert symbol_shrink_refusal("game.py", _big_function(24), repl) is None


def test_symbol_shrink_guard_via_apply(tmp_path):
    from pedacito.edits import parse_edits
    p = tmp_path / "game.py"
    p.write_text(_big_function(31)
                 + "def draw():\n    return 1\n"
                 + "def reset():\n    return 2\n", encoding="utf-8")
    reply = ("--- FILE: game.py SYMBOL updateGame\n"
             "<<<<<<< SEARCH\n=======\n"
             "def updateGame(self):\n    pass\n"
             ">>>>>>> REPLACE\n")
    [res] = apply_edits(tmp_path, parse_edits(reply), dry_run=True)
    assert not res.ok
    assert "shrink" in res.message
