"""Focused stage unit tests for the pedacito.edits decomposition (WP-8201b).

Covers each pipeline stage (validate_targets, classify_renames, resolve_anchor,
apply_group, commit_batch) and the backwards-compatible ``pedacito.edits``
facade, independently of the LLM / loop machinery.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

from pedacito import edits
from pedacito.edits import (
    Edit,
    _ANCHOR_RE,
    _clamp_line_range,
    _creation_text,
    _is_placeholder_only,
    _placeholder_comment,
    _plausible_new_path,
    _replace_already_present,
    apply_edits,
    apply_edits_atomic,
    classify_renames,
    duplicate_tail_refusal,
    fragment_refusal,
    locate,
    parse_edits,
    resolve_inside,
    syntax_error,
    unexpected_shrink_refusal,
)

# The stage submodules are imported by the facade, but `apply_group` and
# `classify_renames` are shadowed at package level by same-named functions, so
# reach the submodules directly for the module-level tests.
apply_group_mod = importlib.import_module("pedacito.edits.apply_group")
commit_batch_mod = importlib.import_module("pedacito.edits.commit_batch")
resolve_anchor_mod = importlib.import_module("pedacito.edits.resolve_anchor")
validate_targets_mod = importlib.import_module("pedacito.edits.validate_targets")


def _block(path: str, search: str, replace: str) -> str:
    return (f"--- FILE: {path}\n"
            f"<<<<<<< SEARCH\n{search}\n=======\n{replace}\n"
            f">>>>>>> REPLACE\n")


# --------------------------------------------------------------------------
# backwards-compatible facade
# --------------------------------------------------------------------------

def test_facade_reexports_symbols():
    for name in ("apply_edits", "apply_edits_atomic", "Edit", "Result",
                 "_ANCHOR_RE", "parse_edits", "locate", "fragment_refusal",
                 "materialize_structured_edits", "parse_structured_reply",
                 "STRUCTURED_SCHEMA", "StructuredReplyError", "syntax_error",
                 "normalise_symbol_indent", "_replace_already_present",
                 "malformed_blocks", "parse_edit_actions", "Span"):
        assert hasattr(edits, name), name
    assert edits.EditResult is edits.Result


def test_facade_fileio_is_shared_module():
    import pedacito.fileio as fileio_mod
    assert edits.fileio is fileio_mod


def test_facade_submodules_reachable():
    assert edits.validate_targets is validate_targets_mod
    assert edits.resolve_anchor is resolve_anchor_mod
    assert edits.commit_batch is commit_batch_mod
    # apply_group / classify_renames are shadowed at package level by the
    # same-named functions; the submodules stay reachable via importlib and
    # the functions are callable.
    assert callable(edits.apply_group)
    assert callable(edits.classify_renames)


# --------------------------------------------------------------------------
# validate_targets
# --------------------------------------------------------------------------

def test_validate_python_syntax():
    assert validate_targets_mod._validate(Path("a.py"), "x = 1\n") is None
    assert validate_targets_mod._validate(Path("a.py"), "def f(:\n") is not None


def test_syntax_error():
    assert syntax_error("m.py", "def f(:\n") is not None
    assert syntax_error("m.py", "def f():\n    return 1\n") is None


def test_fragment_refusal_tiny_fragment():
    big = "\n".join(f"line{i}" for i in range(25))
    assert fragment_refusal("big.py", big, "tiny\n") is not None
    assert fragment_refusal("big.py", big, big) is None


def test_fragment_refusal_wipe():
    assert fragment_refusal("a.py", "x = 1\n", "") is not None


def test_unexpected_shrink_refusal():
    big = "\n".join(f"line{i}" for i in range(60))
    assert unexpected_shrink_refusal("big.py", big, "line0\n") is not None
    small = "\n".join(f"line{i}" for i in range(5))
    assert unexpected_shrink_refusal("small.py", small, "line0\n") is None


def test_plausible_new_path():
    assert _plausible_new_path("src/app.py")
    assert not _plausible_new_path("tile.className = 'tile';")
    assert not _plausible_new_path("")


def test_resolve_inside(tmp_path):
    root = tmp_path.resolve()
    assert resolve_inside(root, "a.py") == root / "a.py"
    assert resolve_inside(root, "../outside.py") is None


# --------------------------------------------------------------------------
# classify_renames
# --------------------------------------------------------------------------

def test_is_placeholder_only():
    assert _is_placeholder_only("/* moved from old.js */")
    assert not _is_placeholder_only("def f():\n    return 1")


def test_placeholder_comment():
    assert _placeholder_comment("moved", ".py") == "# moved\n"
    assert _placeholder_comment("moved", ".html") == "moved\n"


def test_creation_text():
    g = [Edit("n.py", "", "a"), Edit("n.py", "", "b")]
    assert _creation_text(g) == "a\nb\n"


def test_classify_renames_pairs_same_dir(tmp_path):
    root = tmp_path.resolve()
    (root / "old.py").write_text("def foo():\n    return 1\n", encoding="utf-8")
    groups = {
        "new.py": [Edit("new.py", "", "/* moved from old.py */")],
        "old.py": [Edit("old.py", "def foo():\n    return 1\n", "")],
    }
    renames, by_file, orphans = classify_renames(groups, root, None)
    assert renames == {"old.py": "new.py"}
    assert orphans == set()
    assert "old.py" not in by_file          # a pure source drops out


# --------------------------------------------------------------------------
# resolve_anchor
# --------------------------------------------------------------------------

def test_anchor_re_bare_lines():
    m = _ANCHOR_RE.match("a.py LINES 40")
    assert m and m.group("start") == "40" and m.group("end") is None


def test_anchor_re_range():
    m = _ANCHOR_RE.match("a.py LINES 40-60")
    assert m and m.group("start") == "40" and m.group("end") == "60"


def test_locate_unique():
    span = locate("a\nb\nc\n", "b")
    assert span is not None and (span.start, span.stop) == (2, 3)


def test_locate_ambiguous_returns_none():
    assert locate("a\nb\na\nb\n", "b") is None


def test_clamp_line_range():
    assert _clamp_line_range(1, 3, 2) == (1, 2)
    assert _clamp_line_range(1, 4, 2) is None
    assert _clamp_line_range(1, 11, 10) == (1, 10)
    assert _clamp_line_range(1, 12, 10) is None


# --------------------------------------------------------------------------
# apply_group
# --------------------------------------------------------------------------

def test_replace_already_present():
    assert _replace_already_present("a\nb\n", "a\nb\n") is True
    assert _replace_already_present("a\nb\n", "z\n") is False


def test_duplicate_tail_refusal():
    assert duplicate_tail_refusal("x.py", "a\nb\nc\n", "b\nc\n") is not None
    assert duplicate_tail_refusal("x.py", "a\nb\nc\n", "z\n") is None


def test_apply_group_simple_edit(tmp_path):
    path = tmp_path / "f.py"
    original = "a = 1\nb = 2\n"
    group = [Edit("f.py", "b = 2", "b = 42")]
    outcome = apply_group_mod.apply_group("f.py", path, group, original, None,
                                          None, "")
    assert outcome.result is None
    assert outcome.final == "a = 1\nb = 42\n"
    assert outcome.note == "applied 1 block(s)"


def test_apply_group_missing_search(tmp_path):
    path = tmp_path / "f.py"
    original = "a = 1\nb = 2\n"
    group = [Edit("f.py", "zzz", "q")]
    outcome = apply_group_mod.apply_group("f.py", path, group, original, None,
                                          None, "")
    assert outcome.result is not None
    assert outcome.result.ok is False


# --------------------------------------------------------------------------
# commit_batch
# --------------------------------------------------------------------------

def test_apply_edits_basic(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    res = apply_edits(tmp_path, parse_edits(_block("a.py", "x = 1", "x = 2")),
                      backup=False)
    assert res[0].ok
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 2\n"


def test_apply_edits_locked_to_root(tmp_path):
    res = apply_edits(tmp_path, [Edit("../victim.py", "x = 1", "x = 2")],
                      backup=False)
    assert not res[0].ok


def test_apply_edits_delete(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    res = apply_edits(tmp_path, [Edit("a.py", "", "", delete=True)],
                      backup=False)
    assert res[0].ok and res[0].deleted
    assert not (tmp_path / "a.py").exists()


def test_apply_edits_rename(tmp_path):
    (tmp_path / "old.py").write_text("def foo():\n    return 1\n",
                                     encoding="utf-8")
    reply = ("--- FILE: new.py\n<<<<<<< SEARCH\n=======\n"
             "/* moved from old.py */\n>>>>>>> REPLACE\n"
             "--- FILE: old.py\n<<<<<<< SEARCH\n"
             "def foo():\n    return 1\n=======\n>>>>>>> REPLACE\n")
    res = apply_edits(tmp_path, parse_edits(reply), backup=False)
    assert any(r.ok for r in res)
    assert (tmp_path / "new.py").exists()
    assert not (tmp_path / "old.py").exists()
    assert "def foo()" in (tmp_path / "new.py").read_text(encoding="utf-8")


def test_apply_edits_atomic_basic(tmp_path):
    (tmp_path / "b.py").write_text("a = 1\n", encoding="utf-8")
    res = apply_edits_atomic(
        tmp_path, parse_edits(_block("b.py", "a = 1", "a = 2")), backup=False)
    assert res[0].ok
    assert (tmp_path / "b.py").read_text(encoding="utf-8") == "a = 2\n"


def test_structured_materialization_roundtrip(tmp_path):
    (tmp_path / "c.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    intents, edits_list = edits.parse_structured_reply(json.dumps({
        "version": 1,
        "intents": [{"file": "c.py", "symbol": "f", "why": "fix it"}],
        "edits": [{"edit_action": "replace_symbol", "file": "c.py",
                   "symbol": "f", "search": "",
                   "replacement": "def f():\n    return 2"}],
    }))
    mat = edits.materialize_structured_edits(tmp_path, intents, edits_list)
    assert mat.ok, mat.errors
    assert mat.results[0].ok
