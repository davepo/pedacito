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


# ------------------------------------------------------------- GUI-01/TUI-04
def test_salvage_write_prefix_recognises_create_and_write_file_aliases():
    # `create` / `write_file` / `create_file` are the interleaved/native
    # spellings; each must salvage onto a real `write` verb.
    for verb in ("create", "write_file", "create_file"):
        cut = {"action": verb, "file": "src/main.js",
               "content": "import x from 'y';\nconst a = 1;\n// cut"}
        salvaged = gather_mod.salvage_write_prefix(cut)
        assert salvaged is not None, verb
        assert salvaged["action"] == "write", verb
        assert salvaged["file"] == "src/main.js"
        assert salvaged["content"] == "import x from 'y';\nconst a = 1;\n"
        assert salvaged["lines"] == 2


def test_write_step_budget_raises_toward_answer_within_headroom():
    class _Cfg:
        max_tokens_step = 700
        max_tokens_answer = 4096
        context_tokens = 8192
        reserve_tokens = 1024

    class _Agent:
        cfg = _Cfg()

    write_schema = {"properties": {"action": {"enum": ["write", "done"]}}}

    # floor applies first, then raise toward answer, capped by headroom
    budget = gather_mod._write_step_budget(_Agent(), write_schema)
    assert budget >= gather_mod._WRITE_STEP_TOKEN_FLOOR
    assert budget == min(_Cfg.max_tokens_answer,
                         _Cfg.context_tokens - _Cfg.reserve_tokens)

    # a tight headroom never lets the budget exceed what the window holds
    tight = _Cfg()
    tight.context_tokens = 4096
    tight.reserve_tokens = 0
    tight.max_tokens_answer = 8192
    assert gather_mod._write_step_budget(
        type("A", (), {"cfg": tight})(), write_schema) == 4096


# ------------------------------------------------------------- TUI-01/GUI-08
def test_strip_leading_self_path_drops_the_echo_line():
    from pedacito.tools.write import _strip_leading_self_path

    assert _strip_leading_self_path(
        "package.json", "package.json\n{\"name\": \"x\"}\n") == \
        "{\"name\": \"x\"}\n"
    assert _strip_leading_self_path(
        "src/main.js", "src/main.js\nimport x from 'y';\n") == \
        "import x from 'y';\n"
    assert _strip_leading_self_path(
        "index.html", "index.html\n<!DOCTYPE html>\n") == \
        "<!DOCTYPE html>\n"
    # basename alone is enough
    assert _strip_leading_self_path(
        "src/main.js", "main.js\nconst a = 1;\n") == "const a = 1;\n"


def test_strip_leading_self_path_leaves_real_files_alone():
    from pedacito.tools.write import _strip_leading_self_path

    # line 1 is not the file's own path
    assert _strip_leading_self_path(
        "main.py", "import os\nprint('hi')\n") == "import os\nprint('hi')\n"
    # path matches but the next line is not file content
    assert _strip_leading_self_path(
        "notes.md", "notes.md\njust some prose\n") == "notes.md\njust some prose\n"
    # no newline at all
    assert _strip_leading_self_path("a.py", "a.py") == "a.py"


def test_binary_asset_refusal_is_explicit():
    from pedacito.tools import write as write_mod
    from pedacito.tools.schema import BINARY_ASSET_EXTS

    class _Idx:
        root = Path("/tmp")

    class _Cfg:
        backup = False

    msg = write_mod.tool_write(_Idx(), _Cfg(), "sprite.png", "not an image")
    assert "binary asset protected: cannot overwrite sprite.png with text" in msg
    assert BINARY_ASSET_EXTS and ".png" in BINARY_ASSET_EXTS
