"""WP-8407: write tool-call payload chunking and whole-file rewrite continuation.

Covers CLI-09 (new-file write cut off mid-payload) and TUI-04 (whole-file
rewrite cut off mid-payload): the complete-line prefix is salvaged and the
model is asked to continue via ``append`` instead of losing the work.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.loop import gather as gather_mod
from pedacito.tools.write import trim_to_complete_lines


def test_trim_to_complete_lines_keeps_only_complete_lines():
    # the partial tail line is dropped, the trailing newline is kept so the
    # prefix can be joined to a suffix byte-for-byte
    assert trim_to_complete_lines("line1\nline2\nline3 partial") == \
        ("line1\nline2\n", 2)
    assert trim_to_complete_lines("a\nb\n") == ("a\nb\n", 2)
    # no newline at all = the whole string is a partial line: nothing usable
    assert trim_to_complete_lines("only-partial-line") == ("", 0)
    assert trim_to_complete_lines("") == ("", 0)
    assert trim_to_complete_lines("   \n") == ("", 0)


def test_salvage_write_prefix_extracts_path_and_trimmed_content():
    cut = {"action": "write", "file": "game.js",
           "content": "function main() {\n  draw();\n}  // <- cut mid"}
    salvaged = gather_mod.salvage_write_prefix(cut)
    assert salvaged is not None
    assert salvaged["action"] == "write"
    assert salvaged["file"] == "game.js"
    assert salvaged["content"] == "function main() {\n  draw();\n"
    assert salvaged["lines"] == 2


def test_salvage_write_prefix_handles_append_and_rejects_non_writes():
    cut = {"action": "append", "file": "index.html",
           "content": "<section>\n  <p>hi</p>\n</section>  "}
    salvaged = gather_mod.salvage_write_prefix(cut)
    assert salvaged["action"] == "append"
    assert salvaged["content"] == "<section>\n  <p>hi</p>\n"
    assert salvaged["lines"] == 2

    # not a write/append, or no usable content: no salvage
    assert gather_mod.salvage_write_prefix({"action": "read", "content": "x"}) \
        is None
    assert gather_mod.salvage_write_prefix({"action": "write", "file": "f",
                                            "content": ""}) is None
    assert gather_mod.salvage_write_prefix({"action": "write", "file": "f",
                                            "content": 42}) is None


def test_write_continuation_prompt_names_line_and_append():
    prompt = gather_mod.write_continuation_prompt(
        {"action": "write", "file": "game.js", "content": "a\nb\n",
         "lines": 2})
    assert "game.js" in prompt
    assert "from line 3" in prompt
    assert "`append`" in prompt
    assert "NOT applied" in prompt


def test_write_step_budget_floors_write_capable_steps_only():
    class _Cfg:
        max_tokens_step = 700

    class _Agent:
        cfg = _Cfg()

    write_schema = {"properties": {"action": {"enum": ["read", "write",
                                                       "append", "done"]}}}
    read_schema = {"properties": {"action": {"enum": ["read", "done"]}}}

    assert gather_mod._write_step_budget(_Agent(), write_schema) >= \
        gather_mod._WRITE_STEP_TOKEN_FLOOR
    assert gather_mod._write_step_budget(_Agent(), read_schema) == 700

    # an already-large budget is never lowered
    big = _Cfg()
    big.max_tokens_step = 16_000
    assert gather_mod._write_step_budget(
        type("A", (), {"cfg": big})(), write_schema) == 16_000
