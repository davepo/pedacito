"""Unified-diff shape for legacy search/replace and delete edits."""
from __future__ import annotations

from pedacito.edits import Edit, apply_edits

_END_MARKER = "\\ No newline at end of file"


def _assert_well_formed(diff: str) -> None:
    """Removed and added sides stay on separate rows, with end markers."""
    lines = diff.splitlines()
    for index, line in enumerate(lines):
        if line.startswith(("---", "+++")):
            continue
        assert not (line.startswith("-") and "+" in line), diff
        assert not (line.startswith("+") and "-" in line), diff
        if line == _END_MARKER:
            assert index and lines[index - 1].startswith(("-", "+")), diff


def test_unified_diff_without_trailing_newline_does_not_concatenate_lines(
        tmp_path):
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta", encoding="utf-8")

    [edited] = apply_edits(
        tmp_path, [Edit("sample.txt", "beta", "gamma")],
        backup=False, dry_run=True)
    assert edited.ok
    assert "-beta\n" in edited.diff
    assert "+gamma\n" in edited.diff
    assert "-beta+gamma" not in edited.diff
    assert edited.diff.count(_END_MARKER) == 2
    _assert_well_formed(edited.diff)

    [deleted] = apply_edits(
        tmp_path, [Edit("sample.txt", "", "", delete=True)],
        backup=False, dry_run=True)
    assert deleted.ok and deleted.deleted
    assert "-beta\n" in deleted.diff
    assert deleted.diff.count(_END_MARKER) == 1
    _assert_well_formed(deleted.diff)
