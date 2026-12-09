"""F-02 regression: open-ended `LINES` anchors and malformed header suffixes.

Dogfooding showed a model emitting::

    --- FILE: src/entities.js LINES 1-EOF
    <<<<<<< SEARCH
    =======
    ...
    >>>>>>> REPLACE

`_ANCHOR_RE` only accepted a numeric end, so the header fell through as a
literal path: Pedacito created the stray file ``src/entities.js LINES 1-EOF``
and left ``src/entities.js`` untouched. Models also spell the end ``END``.

These tests are deterministic: no model calls, no network, no timing.
"""

from __future__ import annotations

from pathlib import Path

from pedacito.edits import apply_edits, parse_edits


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


# --------------------------------------------------------------- parsing
def test_parse_lines_1_eof_uses_the_real_path():
    edits = parse_edits(
        "--- FILE: src/entities.js LINES 1-EOF\n"
        "<<<<<<< SEARCH\n=======\nconst entities = [];\n"
        ">>>>>>> REPLACE\n")
    assert len(edits) == 1
    assert edits[0].file == "src/entities.js"
    # The parser has no file text, so it records the start and flags the
    # open end; the apply stage extends it to the real last line.
    assert edits[0].lines == (1, 1)
    assert edits[0].to_eof is True


def test_parse_lines_end_anchor_is_case_insensitive():
    edits = parse_edits(
        "--- FILE: src/entities.js lines 5-end\n"
        "<<<<<<< SEARCH\n=======\nconst x = 1;\n>>>>>>> REPLACE\n")
    assert edits[0].file == "src/entities.js"
    assert edits[0].lines == (5, 5)
    assert edits[0].to_eof is True


def test_parse_malformed_lines_suffix_strips_to_the_path():
    edits = parse_edits(
        "--- FILE: src/entities.js LINES abc-def\n"
        "<<<<<<< SEARCH\n=======\nconst x = 1;\n>>>>>>> REPLACE\n")
    assert [e.file for e in edits] == ["src/entities.js"]
    assert edits[0].lines is None
    assert edits[0].to_eof is False


# ---------------------------------------------------------------- apply
def test_lines_1_eof_replaces_the_whole_file(tmp_path):
    _write(tmp_path, "src/entities.js", "a = 1\nb = 2\nc = 3\nd = 4\n")
    reply = ("--- FILE: src/entities.js LINES 1-EOF\n"
             "<<<<<<< SEARCH\n=======\n"
             "export const entities = [];\n"
             "export const ids = [];\n"
             ">>>>>>> REPLACE\n")
    [res] = apply_edits(tmp_path, parse_edits(reply), backup=False)
    assert res.ok, res.message
    assert (tmp_path / "src/entities.js").read_text(encoding="utf-8") == (
        "export const entities = [];\nexport const ids = [];\n")
    assert not (tmp_path / "src/entities.js LINES 1-EOF").exists()


def test_lines_5_end_replaces_from_line_five(tmp_path):
    _write(tmp_path, "src/entities.js",
           "".join(f"line {i}\n" for i in range(1, 9)))
    reply = ("--- FILE: src/entities.js LINES 5-END\n"
             "<<<<<<< SEARCH\n=======\nkept tail\n>>>>>>> REPLACE\n")
    [res] = apply_edits(tmp_path, parse_edits(reply), backup=False)
    assert res.ok, res.message
    assert (tmp_path / "src/entities.js").read_text(encoding="utf-8") == (
        "line 1\nline 2\nline 3\nline 4\nkept tail\n")
    assert not (tmp_path / "src/entities.js LINES 5-END").exists()


def test_malformed_lines_suffix_never_creates_a_stray_file(tmp_path):
    original = "a = 1\nb = 2\n"
    _write(tmp_path, "src/entities.js", original)
    reply = ("--- FILE: src/entities.js LINES abc-def\n"
             "<<<<<<< SEARCH\n=======\nrewritten\n>>>>>>> REPLACE\n")
    edits = parse_edits(reply)
    assert [e.file for e in edits] == ["src/entities.js"]
    results = apply_edits(tmp_path, edits, backup=False)
    # The block is stripped to the real path; an empty SEARCH against the
    # existing file is refused with the actionable LINES/symbol guidance.
    assert not results[0].ok
    assert "LINES" in results[0].message
    assert not (tmp_path / "src/entities.js LINES abc-def").exists()
    assert (tmp_path / "src/entities.js").read_text(encoding="utf-8") == original
