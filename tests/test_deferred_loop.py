"""Deferred Polish Work Package D-04 regression tests.

Pins three loop-level fixes so they stay traceable:

* C4-M5 -- an optional coverage follow-up must not target a file outside the
  task's explicitly named / touched files (a docs task creating
  ``docs/TUI_NOTE.md`` must never chase a clause into an unrelated no-op edit
  of ``src/ui.js``).
* C5-H6 -- repeated identical no-op SEARCH/REPLACE blocks are a stalled edit,
  not a re-anchor failure; and a failed anchor/SEARCH feeds the repair prompt
  the closest surrounding context lines.
* C5-M9 -- a trivial single-file documentation/comment append collapses to one
  plan task instead of inventing redundant verification sub-tasks.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import verify  # noqa: E402
from pedacito.loop import answer as answer_mod  # noqa: E402
from pedacito.loop import gather as gather_mod  # noqa: E402
from pedacito.loop import planner as planner_mod  # noqa: E402
from pedacito.loop import repair as repair_mod  # noqa: E402


# --------------------------------------------------------------------------- #
# C4-M5 -- coverage follow-up scope
# --------------------------------------------------------------------------- #

def _chunk(file, qualname, kind="function", start=1, end=4):
    return SimpleNamespace(file=file, qualname=qualname, kind=kind, start=start,
                           end=end, scope_end=end, nlines=end - start + 1,
                           members=[])


class _ScopeIndex:
    """The surface ``coverage_intents`` uses, plus ``root``/``files``."""

    def __init__(self, root, files, symbols):
        self.root = root
        self.files = files
        self.symbols = symbols

    def in_file(self, rel):
        return self.symbols.get(rel, [])

    def find_symbol(self, term):
        return [c for cs in self.symbols.values()
                for c in cs if c.qualname == term]

    def resolve_file(self, name):
        for f in self.files:
            if f == name or f.endswith("/" + name) or Path(f).name == name:
                return f
        return None


def _coverage_probe(root, files, symbols, touched=(), task_text=""):
    probe = SimpleNamespace(
        index=_ScopeIndex(root, files, symbols),
        _coverage_edit_targets=list(touched),
        task_targets=task_text,
    )
    probe._task_file_targets = lambda text: gather_mod.task_file_targets(
        None, text)
    return probe


def test_c4m5_scope_keys_bare_agent_disables_the_gate():
    probe = SimpleNamespace()
    assert answer_mod.coverage_scope_keys(probe) is None


def test_c4m5_scope_keys_union_of_touched_and_named(tmp_path):
    probe = _coverage_probe(
        tmp_path,
        ["docs/TUI_NOTE.md", "src/ui.js"],
        {},
        touched=["docs/TUI_NOTE.md"],
        task_text="Append the smoke note to docs/TUI_NOTE.md",
    )
    keys = answer_mod.coverage_scope_keys(probe)
    assert "docs/tui_note.md" in keys
    assert "src/ui.js" not in keys


def test_c4m5_coverage_followup_drops_a_foreign_file(tmp_path):
    # A docs task creates docs/TUI_NOTE.md; the clause's term still resolves to
    # an unrelated code file. The follow-up must not target it.
    probe = _coverage_probe(
        tmp_path,
        ["docs/TUI_NOTE.md", "src/ui.js"],
        {"src/ui.js": [_chunk("src/ui.js", "render")]},
        touched=["docs/TUI_NOTE.md"],
        task_text="Append the smoke note to docs/TUI_NOTE.md",
    )
    req = verify.Requirement("polish the ui render", ["render"], "edit")
    intents = answer_mod.coverage_intents(probe, [req])
    assert [i["file"] for i in intents] == []


def test_c4m5_coverage_followup_keeps_a_touched_file(tmp_path):
    probe = _coverage_probe(
        tmp_path,
        ["docs/TUI_NOTE.md", "src/ui.js"],
        {"src/ui.js": [_chunk("src/ui.js", "render")]},
        touched=["src/ui.js"],
        task_text="Append the smoke note to docs/TUI_NOTE.md",
    )
    req = verify.Requirement("polish the ui render", ["render"], "edit")
    intents = answer_mod.coverage_intents(probe, [req])
    assert [i["file"] for i in intents] == ["src/ui.js"]


def test_c4m5_coverage_followup_keeps_a_task_named_file(tmp_path):
    # The task names src/ui.js even though the batch only touched the doc.
    probe = _coverage_probe(
        tmp_path,
        ["docs/TUI_NOTE.md", "src/ui.js"],
        {"src/ui.js": [_chunk("src/ui.js", "render")]},
        touched=["docs/TUI_NOTE.md"],
        task_text="Append the note and fix render in src/ui.js",
    )
    req = verify.Requirement("polish the ui render", ["render"], "edit")
    intents = answer_mod.coverage_intents(probe, [req])
    assert [i["file"] for i in intents] == ["src/ui.js"]


# --------------------------------------------------------------------------- #
# C5-H6 -- no-op stall detection and closest-context repair feedback
# --------------------------------------------------------------------------- #

def _block(file, search, replace):
    return (f"--- FILE: {file}\n<<<<<<< SEARCH\n{search}\n=======\n"
            f"{replace}\n>>>>>>> REPLACE\n")


def test_c5h6_noop_signature_detects_search_equals_replace():
    reply = _block("src/app.py", "x = 1", "x = 1")
    sig = answer_mod.noop_edit_signature(reply)
    assert sig, "a SEARCH == REPLACE reply must carry a no-op signature"
    assert "src/app.py" in sig


def test_c5h6_noop_signature_empty_for_a_real_edit():
    reply = _block("src/app.py", "x = 1", "x = 2")
    assert answer_mod.noop_edit_signature(reply) == ""


def test_c5h6_noop_signature_empty_for_no_blocks():
    assert answer_mod.noop_edit_signature("") == ""
    assert answer_mod.noop_edit_signature("just some prose, no blocks") == ""


def test_c5h6_noop_signature_detects_already_unchanged_content(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text(
        "# smoke note\n# verified locally\n", encoding="utf-8")
    # SEARCH matches the first line; REPLACE already sits in the file, so
    # applying it changes nothing.
    reply = _block("src/app.py", "# smoke note",
                   "# smoke note\n# verified locally")
    sig = answer_mod.noop_edit_signature(reply, root=tmp_path)
    assert sig, "an already-applied block must carry a no-op signature"


def test_c5h6_noop_signature_ignores_anchored_blocks():
    reply = ("--- FILE: src/app.py LINES 1-1\n<<<<<<< SEARCH\n=======\n"
             "x = 1\n>>>>>>> REPLACE\n")
    assert answer_mod.noop_edit_signature(reply) == ""


def test_c5h6_repair_source_shows_closest_context_on_anchor_miss(tmp_path):
    body = [f"line_{i:02d} = {i}" for i in range(1, 81)]
    body[59] = "def spin():"                    # 1-based line 60
    body[60] = "    return 42  # the real definition"   # line 61
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text(
        "\n".join(body) + "\n", encoding="utf-8")

    agent = SimpleNamespace(
        index=SimpleNamespace(root=tmp_path),
        cfg=SimpleNamespace(max_read_lines=20),
        gathered_source="",
    )
    failure = SimpleNamespace(file="src/app.py")
    # The SEARCH quotes line 60-61 but with a one-digit drift; it fails to
    # match, so the repair source must show the closest surrounding context.
    prev = _block("src/app.py",
                  "def spin():\n    return 43  # the real definition",
                  "def spin():\n    return 42  # the real definition")
    src = repair_mod.repair_source(agent, [failure], prev)
    # The closest context (around line 60-61) must appear, not just the
    # 20-line file head.
    assert "the real definition" in src, src


def test_repair_source_unknown_target_uses_gathered_source_not_new_file():
    agent = SimpleNamespace(
        index=SimpleNamespace(root=Path("/nonexistent")),
        cfg=SimpleNamespace(max_read_lines=20),
        gathered_source=("--- read shop/pricing.py\n"
                         "shop/pricing.py lines 1-20:\n"
                         " 3 | TAX_RATE = 0.08\n"),
    )
    failure = SimpleNamespace(file="(unknown file)")
    out = repair_mod.repair_source(agent, [failure])
    assert "shop/pricing.py" in out and "TAX_RATE = 0.08" in out
    assert "failed files are new" not in out


def test_c5h6_repair_source_uses_the_matching_files_needle(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text(
        ("def a():\n    return 1\n" * 40), encoding="utf-8")
    b_lines = []
    for i in range(30):
        b_lines.append(f"def fn_{i:02d}():")
        b_lines.append(f"    return {i}")
    (tmp_path / "src" / "b.py").write_text(
        "\n".join(b_lines) + "\n", encoding="utf-8")

    agent = SimpleNamespace(
        index=SimpleNamespace(root=tmp_path),
        cfg=SimpleNamespace(max_read_lines=15),
        gathered_source="",
    )
    failure = SimpleNamespace(file="src/b.py")
    # prev_blocks names a.py first (a different file) then b.py; the
    # closest-context fallback must use b.py's needle, not a.py's.
    prev = (_block("src/a.py", "def a():\n    return 2",
                   "def a():\n    return 3")
            + _block("src/b.py", "def fn_20():\n    return 21",
                     "def fn_20():\n    return 20"))
    src = repair_mod.repair_source(agent, [failure], prev)
    assert "return 20" in src, src


# --------------------------------------------------------------------------- #
# C5-M9 -- trivial single-file append collapses the plan
# --------------------------------------------------------------------------- #

def test_c5m9_trivial_append_goal_detected():
    assert planner_mod._trivial_append_goal(
        "Append 'Smoke: verified locally.' to docs/GUI-SMOKE.md")
    assert planner_mod._trivial_append_goal(
        "Add \"Smoke: verified locally.\" to docs/GUI-SMOKE.md")


def test_c5m9_trivial_append_goal_rejected():
    assert not planner_mod._trivial_append_goal("Implement the markdown parser")
    assert not planner_mod._trivial_append_goal(
        "Append the new parser to src/app.py")       # no quoted literal
    assert not planner_mod._trivial_append_goal(
        "Append 'x' to a.md and 'y' to b.md")        # two files


def test_c5m9_trivial_append_collapses_to_one_task():
    goal = "Append 'Smoke: verified locally.' to docs/GUI-SMOKE.md"
    titles = [
        "Append 'Smoke: verified locally.' to docs/GUI-SMOKE.md",
        "Verify the append landed in docs/GUI-SMOKE.md",
    ]
    out = planner_mod._filter_fresh_plan_titles(titles, goal, None)
    assert out == ["Append 'Smoke: verified locally.' to docs/GUI-SMOKE.md"]


def test_c5m9_trivial_append_drops_non_verify_extra_tasks():
    goal = "Append 'Smoke: verified locally.' to docs/GUI-SMOKE.md"
    titles = [
        "Append 'Smoke: verified locally.' to docs/GUI-SMOKE.md",
        "Read docs/GUI-SMOKE.md to confirm the line is present",
    ]
    out = planner_mod._filter_fresh_plan_titles(titles, goal, None)
    assert out == ["Append 'Smoke: verified locally.' to docs/GUI-SMOKE.md"]


def test_c5m9_nontrivial_plan_is_not_collapsed():
    goal = "Implement the markdown parser"
    titles = ["Implement the markdown parser",
              "Verify the parser parses its input"]
    out = planner_mod._filter_fresh_plan_titles(titles, goal, None)
    assert out == ["Implement the markdown parser"]
