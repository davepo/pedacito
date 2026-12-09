"""R-102 regression tests for the v0.8.6 dogfood gate fixes (F-03, F-04, F-11).

Deterministic, offline coverage for the defects fixed in Repair Work Package
R-102:

* F-03a -- a positive scoped edit request ("Modify only src/main.js", "keep ...
  without removing ...") combined with a relative preservation clause ("do not
  touch any other files") or an exception tail ("... other than src/main.js")
  must NOT be misread as a blanket "task forbids modifying existing files"
  refusal. A genuine blanket rule and an explicit hard-deny path still refuse.
* F-03b -- ``check_lost_exports`` must waive dropped exports when the task
  explicitly asks to replace/rewrite the whole file or remove the old
  stubs/symbols, while a named-file rewrite keeps its advisory warn and an
  unexplained drop still errors.
* F-03c / F-11 -- the coverage gate must strip review-packet / autopsy /
  verification-failure prose (CHECKPOINT DIFF, AUTOPSY, schema_rejection,
  incomplete:true) so gate prose never becomes a required source-file literal
  or a phantom coverage clause.
* F-04 -- the static JS undefined-identifier gate must never flag object-literal
  keys, destructured property names (including default values), member-access
  properties (``.prop``), or import/export specifier names as unbound
  identifiers, while a genuinely undefined read/write still fires.

Every test is hermetic: no network, no model calls, no browser.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import chunker_ts, index as index_mod, verify  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import Result  # noqa: E402
from pedacito.loop import answer  # noqa: E402

_TS = chunker_ts.TS_AVAILABLE
needs_ts = pytest.mark.skipif(not _TS, reason="tree-sitter grammar not installed")


# --------------------------------------------------------------------------- #
# shared fixtures
# --------------------------------------------------------------------------- #

def _project(tmp_path, files: dict[str, str]):
    """(root, idx, cfg) for a small on-disk project."""
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    cfg.use_memory = False
    cfg.backup = False
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx, cfg


def _agent(root, idx):
    return types.SimpleNamespace(index=idx)


class _Seq:
    """A minimal scripted answer client: one chat() reply per call, then ""."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.stream_truncated = False
        self.stats = {}

    def chat(self, messages, **kw):
        return self.replies.pop(0) if self.replies else ""

    def chat_json(self, messages, schema=None, **kw):
        return {"reasoning": "r", "action": "done"}


# =========================================================================== #
# F-03a -- negative prose / scoped edits are not a blanket "no existing files"
# =========================================================================== #

_DOGFOOD_TASK = (
    "Keep the vector fallbacks in place without removing the vector fallbacks. "
    "Modify only src/main.js. Do not touch any other files."
)


def test_f03a_scoped_edit_with_relative_preservation_is_not_blanket(tmp_path):
    root, idx, _cfg = _project(tmp_path, {
        "src/main.js": "let x = 1;\n",
        "src/other.js": "let y = 2;\n",
    })
    agent = _agent(root, idx)
    deny, forbids, exempt = answer.negative_file_scope(_DOGFOOD_TASK)
    # The relative "any other files" clause still reads as a blanket rule ...
    assert forbids is True
    # ... but the positive edit scope exempts the file the task names.
    assert "src/main.js" in exempt
    assert answer.forbidden_target_refusal(
        agent, "src/main.js", deny, forbids, set(), exempt) is None
    # A different existing file is still out of scope.
    refusal = answer.forbidden_target_refusal(
        agent, "src/other.js", deny, forbids, set(), exempt)
    assert refusal and "forbids modifying existing files" in refusal


def test_f03a_exception_tail_exempts_named_file(tmp_path):
    root, idx, _cfg = _project(tmp_path, {
        "src/main.js": "let x = 1;\n",
        "src/other.js": "let y = 2;\n",
    })
    agent = _agent(root, idx)
    task = "Do not modify any existing file other than src/main.js."
    deny, forbids, exempt = answer.negative_file_scope(task)
    assert forbids is True and "src/main.js" in exempt
    assert answer.forbidden_target_refusal(
        agent, "src/main.js", deny, forbids, set(), exempt) is None
    assert answer.forbidden_target_refusal(
        agent, "src/other.js", deny, forbids, set(), exempt) is not None


@pytest.mark.parametrize("connective", [
    "other than", "except", "except for", "apart from", "besides", "excluding",
])
def test_f03a_exception_connectives(tmp_path, connective):
    root, idx, _cfg = _project(tmp_path, {"src/main.js": "let x = 1;\n"})
    agent = _agent(root, idx)
    task = f"Do not modify any existing files {connective} src/main.js."
    deny, forbids, exempt = answer.negative_file_scope(task)
    assert forbids is True
    assert answer.forbidden_target_refusal(
        agent, "src/main.js", deny, forbids, set(), exempt) is None


def test_f03a_preservation_prose_alone_is_not_blanket(tmp_path):
    root, idx, _cfg = _project(tmp_path, {"src/main.js": "let x = 1;\n"})
    agent = _agent(root, idx)
    task = ("Keep the vector fallbacks without removing the vector fallbacks. "
            "Modify only src/main.js.")
    deny, forbids, exempt = answer.negative_file_scope(task)
    assert forbids is False
    assert answer.forbidden_target_refusal(
        agent, "src/main.js", deny, forbids, set(), exempt) is None


def test_f03a_genuine_blanket_still_refuses(tmp_path):
    root, idx, _cfg = _project(tmp_path, {"src/main.js": "let x = 1;\n"})
    agent = _agent(root, idx)
    deny, forbids, exempt = answer.negative_file_scope(
        "Do not modify any existing files. Create docs/NOTES.md.")
    assert forbids is True and exempt == []
    refusal = answer.forbidden_target_refusal(
        agent, "src/main.js", deny, forbids, set(), exempt)
    assert refusal and "forbids modifying existing files" in refusal


def test_f03a_only_create_new_files_still_refuses(tmp_path):
    root, idx, _cfg = _project(tmp_path, {"src/main.js": "let x = 1;\n"})
    agent = _agent(root, idx)
    deny, forbids, exempt = answer.negative_file_scope(
        "Only create new files. Add docs/NOTES.md.")
    assert forbids is True
    assert answer.forbidden_target_refusal(
        agent, "src/main.js", deny, forbids, set(), exempt) is not None


def test_f03a_hard_deny_path_overrides_positive_scope(tmp_path):
    root, idx, _cfg = _project(tmp_path, {
        "src/main.js": "let x = 1;\n",
        "src/other.js": "let y = 2;\n",
    })
    agent = _agent(root, idx)
    task = "Do not modify src/other.js. Modify only src/main.js."
    deny, forbids, exempt = answer.negative_file_scope(task)
    # An explicit hard-deny path is refused even though a positive scope exists.
    refusal = answer.forbidden_target_refusal(
        agent, "src/other.js", deny, forbids, set(), exempt)
    assert refusal and "forbids modifying this file" in refusal
    assert answer.forbidden_target_refusal(
        agent, "src/main.js", deny, forbids, set(), exempt) is None


def test_f03a_incremental_loop_applies_scoped_edit(tmp_path):
    """End-to-end: the incremental edit loop must not refuse the scoped target."""
    root, idx, cfg = _project(tmp_path, {
        "src/main.js": "let x = 1;\n",
        "src/other.js": "let y = 2;\n",
    })
    cfg.incremental_edit_loop = True
    idx = index_mod.reindex_file(idx, "src/main.js", cfg, save=False)
    hunk = ("--- FILE: src/main.js\n<<<<<<< SEARCH\nlet x = 1;\n=======\n"
            "let x = 2;\n>>>>>>> REPLACE\n")
    agent = Agent(idx, _Seq([hunk]), cfg)
    results, _reply, _findings = agent.apply_edit_intents(
        _DOGFOOD_TASK, "gathered source",
        [{"file": "src/main.js", "symbol": "",
          "intended_change": "bump x"}], verbose=False)
    assert results, "no result produced"
    assert "forbids modifying" not in results[0].message
    assert results[0].ok is True
    assert (root / "src/main.js").read_text(encoding="utf-8") == "let x = 2;\n"


def test_f03a_coverage_seed_filter_exempts_scoped_file(tmp_path):
    root, _idx, _cfg = _project(tmp_path, {
        "src/main.js": "let x = 1;\n",
        "src/other.js": "let y = 2;\n",
    })
    denied = verify._deny_seed_filter(_DOGFOOD_TASK, root=root)
    assert denied("src/main.js") is False
    assert denied("src/other.js") is True


# =========================================================================== #
# F-03b -- check_lost_exports waives explicit replacement / stub removal
# =========================================================================== #

_SHIP_BEFORE = "export class Ship { constructor() {} }\nexport const KEEP = 1;\n"
_SHIP_AFTER = "export const KEEP = 1;\n"


def _ship_agent(tmp_path):
    root, idx, _cfg = _project(tmp_path, {
        "src/ship.js": _SHIP_BEFORE,
        "src/main.js": "import { Ship } from './ship.js';\nnew Ship();\n",
    })
    return _agent(root, idx)


def _ship_result():
    return Result(True, "src/ship.js", "replaced contents",
                  before=_SHIP_BEFORE, after=_SHIP_AFTER, whole_file=True)


def test_f03b_remove_old_class_stubs_waives_dropped_class(tmp_path):
    agent = _ship_agent(tmp_path)
    found = verify.check_lost_exports(
        agent, [_ship_result()], task="Remove the old class stubs entirely.")
    assert found == []


def test_f03b_replace_whole_file_waives_dropped_exports(tmp_path):
    agent = _ship_agent(tmp_path)
    found = verify.check_lost_exports(
        agent, [_ship_result()],
        task="Replace the whole file with the new implementation.")
    assert found == []


def test_f03b_named_removal_waives_that_symbol(tmp_path):
    agent = _ship_agent(tmp_path)
    found = verify.check_lost_exports(
        agent, [_ship_result()], task="remove Ship and keep the rest")
    assert found == []


def test_f03b_unexplained_drop_still_errors(tmp_path):
    agent = _ship_agent(tmp_path)
    found = verify.check_lost_exports(agent, [_ship_result()], task="")
    assert any(f.kind == "lost_exports" and f.severity == "error"
               and "Ship" in f.message for f in found)


def test_f03b_named_file_rewrite_keeps_warn(tmp_path):
    agent = _ship_agent(tmp_path)
    found = verify.check_lost_exports(
        agent, [_ship_result()], task="rewrite ship.js")
    assert found and found[0].severity == "warn"


def test_f03b_stub_waiver_only_matches_declared_stubs(tmp_path):
    # "remove the old class stubs" waives the dropped CLASS (Ship) but not an
    # unrelated dropped const that is not a class/function stub.
    before = ("export class Ship { constructor() {} }\n"
              "export const TRACK_IDS = [1];\n")
    after = "export const OTHER = 2;\n"
    root, idx, _cfg = _project(tmp_path, {
        "src/ship.js": before,
        "src/main.js": ("import { Ship, TRACK_IDS } from './ship.js';\n"
                        "new Ship();\nconsole.log(TRACK_IDS);\n"),
    })
    agent = _agent(root, idx)
    r = Result(True, "src/ship.js", "replaced contents", before=before,
               after=after, whole_file=True)
    found = verify.check_lost_exports(
        agent, [r], task="Remove the old class stubs entirely.")
    # Ship (a class stub) is waived; TRACK_IDS (a const, not a stub) still flags.
    msgs = " ".join(f.message for f in found)
    assert "Ship" not in msgs
    assert "TRACK_IDS" in msgs


# =========================================================================== #
# F-03c / F-11 -- coverage gate strips review-packet / autopsy prose
# =========================================================================== #

_GATE_TASK = (
    "Add the thrust vector to src/main.js.\n\n"
    "Repair instructions (fix these before anything else):\n"
    "Gate reasons:\n"
    "- CHECKPOINT DIFF shows the old stub still present.\n"
    '- AUTOPSY {"category": "schema_rejection", "incomplete": true, '
    '"evidence": ["no terminal event"]}\n'
    "- VERIFY FINDINGS\n"
    "- static: src/render.js:74 boostCooldown no binding\n"
)

_PACKET_TASK = (
    "Add the thrust vector to src/main.js.\n\n"
    "REVIEW PACKET wp=WP-1 tier=tier2 git=yes\n\n"
    "CHANGED FILES\n- src/main.js\n\n"
    "CHECKPOINT DIFF\n--- a/src/main.js\n+++ b/src/main.js\n@@ ...\n\n"
    "AUTOPSY\n{\"category\": \"schema_rejection\", \"incomplete\": true}\n\n"
    "TEST OUTPUT\n1 passed\n"
)


def test_f11_strip_review_packet_context_removes_gate_prose():
    for task in (_GATE_TASK, _PACKET_TASK):
        cleaned = verify.strip_review_packet_context(task)
        assert "Add the thrust vector to src/main.js." in cleaned
        for token in ("CHECKPOINT DIFF", "AUTOPSY", "schema_rejection",
                      "incomplete", "VERIFY FINDINGS", "REVIEW PACKET"):
            assert token not in cleaned, token


def test_f11_clean_task_for_coverage_keeps_only_user_brief():
    for task in (_GATE_TASK, _PACKET_TASK):
        cleaned = verify.clean_task_for_coverage(task)
        assert "Add the thrust vector to src/main.js." in cleaned
        assert "schema_rejection" not in cleaned
        assert "incomplete" not in cleaned
        assert "CHECKPOINT DIFF" not in cleaned
        assert "Repair instructions" not in cleaned


def test_f11_requirements_miner_ignores_gate_prose():
    for task in (_GATE_TASK, _PACKET_TASK):
        reqs = verify._requirements_from_task(task)
        texts = " ".join(r.text for r in reqs)
        lits = [l for r in reqs for l in r.literals]
        assert "schema_rejection" not in texts
        assert "schema_rejection" not in lits
        assert "incomplete" not in lits
        assert "CHECKPOINT DIFF" not in texts
        # The real clause survives.
        assert any("thrust vector" in r.text for r in reqs)


def test_f11_coverage_no_false_missing_literal_from_gate_prose(tmp_path):
    """End-to-end: an edit addressing the real clause must not raise a coverage
    warning demanding gate-telemetry literals in the source file."""
    root, _idx, _cfg = _project(tmp_path, {"src/main.js": "let x = 1;\n"})
    r = Result(True, "src/main.js", "applied", before="let x = 1;\n",
               after="let x = 1;\nconst thrustVector = 2;\n")
    findings = verify.check_coverage(
        verify.clean_task_for_coverage(_GATE_TASK), "added the thrust vector",
        [r], root=root)
    msgs = " ".join(f.message for f in findings)
    assert "schema_rejection" not in msgs
    assert "incomplete" not in msgs
    assert not any(f.kind == "coverage" and "missing" in f.message
                   for f in findings), msgs


def test_f11_clean_task_is_idempotent():
    clean = "Add the thrust vector to src/main.js. Keep the vector fallbacks."
    assert verify.strip_review_packet_context(clean) == clean
    assert verify.clean_task_for_coverage(clean) == clean


def test_f11_user_prose_mentioning_gate_words_is_preserved():
    task = "Add a TEST OUTPUT panel to src/ui.js. Add an AUTOPSY view."
    assert verify.strip_review_packet_context(task) == task


def test_f11_gate_prose_before_new_task_marker_is_cut_but_task_survives():
    task = ("Add x to a.js.\n\nAUTOPSY\n{\"incomplete\": true}\n\n"
            "NEW TASK\nAdd y to b.js.")
    cleaned = verify.strip_review_packet_context(task)
    assert "Add y to b.js." in cleaned
    assert "incomplete" not in cleaned


# =========================================================================== #
# F-04 -- JS undefined-identifier gate: properties / destructuring / specifiers
# =========================================================================== #

def _js_result(after: str, before: str = "", file: str = "src/render.js"):
    return Result(True, file, "applied", before=before, after=after)


@needs_ts
def test_f04_destructured_fields_with_defaults_not_flagged():
    src = ("export function draw(ctx, ship) {\n"
           "  const { boostCooldown = 0, shield = 0 } = ship;\n"
           "  ctx.fillRect(boostCooldown, shield);\n"
           "}\n")
    assert verify.check_js_undefined([_js_result(src)]) == []


@needs_ts
def test_f04_object_properties_member_access_and_keys_not_flagged():
    src = ("export function draw(ctx, ship, t) {\n"
           "  const { boostCooldown, shield } = ship;\n"
           "  const engineColor = ship.engineColor;\n"
           "  const pulse = Math.sin(t);\n"
           "  const owner = ship.owner;\n"
           "  const bob = Math.sin(t) * 2;\n"
           "  const state = { boostCooldown, shield, engineColor, pulse, "
           "owner, bob };\n"
           "  ctx.translate(ship.x, ship.y + bob);\n"
           "  ctx.fillStyle = engineColor;\n"
           "  return state.boostCooldown + state.shield + ship.engineColor;\n"
           "}\n")
    assert verify.check_js_undefined([_js_result(src)]) == []


@needs_ts
def test_f04_reexport_specifier_names_not_flagged():
    src = "export { boostCooldown, shield } from './ship.js';\n"
    assert verify.check_js_undefined([_js_result(src)]) == []


@needs_ts
def test_f04_import_alias_source_name_not_flagged():
    src = ("import { boostCooldown as bc } from './ship.js';\n"
           "export const x = bc;\n")
    assert verify.check_js_undefined([_js_result(src)]) == []


@needs_ts
def test_f04_export_alias_not_flagged():
    src = "const boostCooldown = 1;\nexport { boostCooldown as bc };\n"
    assert verify.check_js_undefined([_js_result(src)]) == []


@needs_ts
def test_f04_namespace_export_not_flagged():
    src = "export * as ship from './ship.js';\n"
    assert verify.check_js_undefined([_js_result(src)]) == []


@needs_ts
@pytest.mark.parametrize("src", [
    # nested destructuring defaults
    ("export function f(ctx, ship) {\n"
     "  const { stats: { boostCooldown = 0, shield = 0 } = {} } = ship;\n"
     "  ctx.fillRect(boostCooldown, shield);\n}\n"),
    # let / var destructuring defaults
    ("export function f(ship) {\n"
     "  let { boostCooldown = 0, shield = 0 } = ship;\n"
     "  return boostCooldown + shield;\n}\n"),
    ("export function f(ship) {\n"
     "  var { boostCooldown = 0, shield = 0 } = ship;\n"
     "  return boostCooldown + shield;\n}\n"),
    # for-of destructuring defaults
    ("export function f(ctx, ships) {\n"
     "  for (const { boostCooldown = 0, shield = 0 } of ships) {\n"
     "    ctx.fillRect(boostCooldown, shield);\n  }\n}\n"),
    # destructuring defaults with rest
    ("export function f(ship) {\n"
     "  const { boostCooldown = 0, ...rest } = ship;\n"
     "  return boostCooldown + rest.shield;\n}\n"),
    # destructured parameter with defaults
    ("export function f(ctx, { boostCooldown = 0, shield = 0 }) {\n"
     "  ctx.fillRect(boostCooldown, shield);\n}\n"),
])
def test_f04_destructuring_default_variants_not_flagged(src):
    assert verify.check_js_undefined([_js_result(src)]) == []


@needs_ts
def test_f04_genuinely_undefined_read_still_flagged():
    src = ("import { render } from './render.js';\n"
           "const canvas = document.querySelector('#app');\n"
           "dist.appendChild(canvas);\n")
    findings = verify.check_js_undefined([_js_result(src, file="src/main.js")])
    assert any("dist" in f.message for f in findings)


@needs_ts
def test_f04_genuinely_unbound_write_still_flagged():
    src = "import { a } from './a.js';\nundeclared = 5;\n"
    findings = verify.check_js_undefined([_js_result(src, file="src/m.js")])
    assert any("undeclared" in f.message for f in findings)
