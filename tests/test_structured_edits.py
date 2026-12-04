"""Unified-diff shape for structured edits without a trailing newline."""
from __future__ import annotations

from pedacito.edits import (
    StructuredEdit,
    StructuredIntent,
    materialize_structured_edits,
)

_END_MARKER = "\\ No newline at end of file"


def test_unified_diff_without_trailing_newline_does_not_concatenate_lines(
        tmp_path):
    (tmp_path / "module.py").write_text(
        'def greet():\n    return "hi"', encoding="utf-8")
    intents = [StructuredIntent("module.py", "greet", "change the greeting")]
    edits = [StructuredEdit(
        edit_action="replace_symbol",
        file="module.py",
        symbol="greet",
        search="",
        replacement='def greet():\n    return "bye"',
    )]

    materialized = materialize_structured_edits(tmp_path, intents, edits)
    assert materialized.ok, materialized.errors
    [record] = materialized.results
    assert record.ok
    assert '-    return "hi"\n' in record.diff
    assert '+    return "bye"\n' in record.diff
    assert 'return "hi"+' not in record.diff
    assert record.diff.count(_END_MARKER) == 2

    lines = record.diff.splitlines()
    for index, line in enumerate(lines):
        if line.startswith(("---", "+++")):
            continue
        assert not (line.startswith("-") and "+" in line), record.diff
        assert not (line.startswith("+") and "-" in line), record.diff
        if line == _END_MARKER:
            assert index and lines[index - 1].startswith(("-", "+")), \
                record.diff
