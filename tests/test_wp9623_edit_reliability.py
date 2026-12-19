"""WP-9623: offline edit-reliability regression suite.

Covers revision-bound exact anchors and symbol edits, deterministic mechanical
operations, unambiguous formatting recovery vs ambiguous refusal, mixed
line-ending preservation, overlapping-edit refusal, cancellation and
interrupted multi-file commit rollback, selective Undo preserving newer user
edits, unsupported-syntax refusal, and capability-based edit-method selection.

All model-comparison evidence here is offline fixture data. No live 4B through
35B+ model was run; that comparison remains deferred and is labelled as such
by ``LIVE_MODEL_COMPARISON_STATUS``.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import fileio, journal  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import (  # noqa: E402
    LIVE_MODEL_COMPARISON_STATUS,
    Edit,
    EditMethodStats,
    ExactAnchor,
    ReliabilityError,
    SymbolEdit,
    file_revision,
    mechanical_rename_identifier,
    mechanical_replace_exact,
    parse_reply_with_recovery,
    select_edit_method,
    selective_undo,
    stage_edits,
)


def _cfg() -> Config:
    cfg = Config()
    cfg.backup = False
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    return cfg


def _write(root: Path, rel: str, text: str | bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def _anchor(rel: str, old: str, new: str, root: Path, *,
            occurrence: int = 0) -> ExactAnchor:
    text = fileio.read_text(root / rel)
    start = -1
    pos = 0
    for _ in range(occurrence + 1):
        start = text.index(old, pos)
        pos = start + 1
    return ExactAnchor(rel, file_revision(root / rel), start,
                       start + len(old), old, new)


# ---------------------------------------------------------------------------
# Duplicate symbols
# ---------------------------------------------------------------------------
def test_duplicate_symbol_refused_and_qualified_symbol_disambiguates(tmp_path):
    root = tmp_path / "dup"
    src = "def helper():\n    return 1\n\n\ndef helper():\n    return 2\n"
    _write(root, "app.py", src)
    rev = file_revision(root / "app.py")
    out = stage_edits(
        root,
        [SymbolEdit("app.py", "helper", "def helper():\n    return 3", rev)],
        cfg=_cfg(), backup=False)
    assert not out.ok
    assert any("ambiguous" in e and "refusing to guess" in e
               for e in out.errors)
    assert (root / "app.py").read_text(encoding="utf-8") == src

    # Qualified names disambiguate the two methods explicitly.
    qsrc = (
        "class A:\n"
        "    def run(self):\n"
        "        return 1\n\n\n"
        "class B:\n"
        "    def run(self):\n"
        "        return 2\n"
    )
    _write(root, "classes.py", qsrc)
    qrev = file_revision(root / "classes.py")
    out = stage_edits(
        root,
        [SymbolEdit("classes.py", "A.run",
                    "def run(self):\n    return 10", qrev)],
        cfg=_cfg(), backup=False)
    assert out.ok, out.errors
    results = out.batch.commit()
    assert all(r.ok for r in results), results
    final = (root / "classes.py").read_text(encoding="utf-8")
    assert "class A:\n    def run(self):\n        return 10" in final
    assert "class B:\n    def run(self):\n        return 2" in final


# ---------------------------------------------------------------------------
# Stale anchors / revision drift
# ---------------------------------------------------------------------------
def test_stale_exact_anchor_refused_at_stage(tmp_path):
    root = tmp_path / "proj"
    _write(root, "app.py", "def f():\n    return 1\n")
    rev = file_revision(root / "app.py")
    anchor = ExactAnchor("app.py", rev, 21, 28, "return 1", "return 2")
    # The file changes after the anchor revision was captured.
    _write(root, "app.py", "# user edit\ndef f():\n    return 1\n")
    out = stage_edits(root, [anchor], cfg=_cfg(), backup=False)
    assert not out.ok
    assert any("stale anchor" in e for e in out.errors)
    assert (root / "app.py").read_text(encoding="utf-8") == \
        "# user edit\ndef f():\n    return 1\n"

    # Explicit expected_sha256 drift is also refused before staging.
    stale_out = stage_edits(
        root, [Edit("app.py", "return 1", "return 9")],
        cfg=_cfg(), backup=False, expected_sha256={"app.py": rev})
    assert not stale_out.ok
    assert any("stale revision" in e for e in stale_out.errors)


def test_drift_recheck_at_apply_time_preserves_newer_user_edit(tmp_path):
    root = tmp_path / "proj"
    _write(root, "app.py", "def f():\n    return 1\n")
    anchor = _anchor("app.py", "return 1", "return 2", root)
    out = stage_edits(root, [anchor], cfg=_cfg(), backup=False)
    assert out.ok, out.errors
    newer = "def f():\n    return 1\n\n# newer user work\n"
    _write(root, "app.py", newer)
    results = out.batch.commit()
    assert results and not results[0].ok
    assert "drift" in results[0].message.lower()
    assert (root / "app.py").read_text(encoding="utf-8") == newer


# ---------------------------------------------------------------------------
# Malformed output: unambiguous recovery vs unsafe refusal
# ---------------------------------------------------------------------------
def test_malformed_reply_unambiguous_recovery_and_ambiguous_refusal(tmp_path):
    root = tmp_path / "proj"
    _write(root, "app.py", "value = 1\n")
    reply = (
        "```\r\n"
        "--- file: app.py\r\n"
        "<<<<<<< search\r\n"
        "value = 1\r\n"
        "=======\r\n"
        "value = 2\r\n"
        ">>>>>>> replace\r\n"
        "```\r\n"
    )
    parsed = parse_reply_with_recovery(reply)
    assert len(parsed.edits) == 1
    assert parsed.edits[0].file == "app.py"
    assert parsed.edits[0].search == "value = 1"
    assert parsed.edits[0].replace == "value = 2"
    assert any("line endings" in r for r in parsed.recoveries)
    assert any("marker" in r for r in parsed.recoveries)
    assert any("header" in r for r in parsed.recoveries)
    assert any("fence" in r for r in parsed.recoveries)
    out = stage_edits(root, parsed.edits, cfg=_cfg(), backup=False)
    assert out.ok, out.errors
    assert all(r.ok for r in out.batch.commit())
    assert (root / "app.py").read_text(encoding="utf-8") == "value = 2\n"

    # Missing separator is ambiguous (cannot tell search from replace).
    with pytest.raises(ReliabilityError) as exc:
        parse_reply_with_recovery(
            "--- FILE: app.py\n<<<<<<< SEARCH\nvalue = 2\n"
            ">>>>>>> REPLACE\n")
    assert "ambiguous formatting" in str(exc.value)

    # One valid block plus one malformed block must not partially parse.
    with pytest.raises(ReliabilityError):
        parse_reply_with_recovery(
            "--- FILE: app.py\n<<<<<<< SEARCH\nvalue = 1\n=======\n"
            "value = 2\n>>>>>>> REPLACE\n"
            "--- FILE: other.py\n<<<<<<< SEARCH\nx\n")
    assert (root / "app.py").read_text(encoding="utf-8") == "value = 2\n"


# ---------------------------------------------------------------------------
# Mixed line endings
# ---------------------------------------------------------------------------
def test_mixed_line_endings_preserved(tmp_path):
    root = tmp_path / "proj"
    raw = b"x = 1\r\ny = 2\nz = 3\r\n"
    path = _write(root, "mixed.py", raw)
    anchor = _anchor("mixed.py", "y = 2\n", "y = 20\n", root)
    out = stage_edits(root, [anchor], cfg=_cfg(), backup=False)
    assert out.ok, out.errors
    results = out.batch.commit()
    assert all(r.ok for r in results), results
    assert path.read_bytes() == b"x = 1\r\ny = 20\nz = 3\r\n"


# ---------------------------------------------------------------------------
# Overlapping edits
# ---------------------------------------------------------------------------
def test_overlapping_edits_refused(tmp_path):
    root = tmp_path / "proj"
    src = "value = 1\nother = 2\n"
    _write(root, "app.py", src)
    rev = file_revision(root / "app.py")
    first = ExactAnchor("app.py", rev, 0, 9, "value = 1", "value = 10")
    second = ExactAnchor("app.py", rev, 4, 13, "e = 1\noth", "e = 1\nnew")
    out = stage_edits(root, [first, second], cfg=_cfg(), backup=False)
    assert not out.ok
    assert any("overlapping edits" in e for e in out.errors)
    assert (root / "app.py").read_text(encoding="utf-8") == src

    # Two symbol edits on the same symbol overlap.
    _write(root, "sym.py", "def value():\n    return 1\n")
    srev = file_revision(root / "sym.py")
    sym_out = stage_edits(
        root,
        [SymbolEdit("sym.py", "value", "def value():\n    return 3", srev),
         SymbolEdit("sym.py", "value", "def value():\n    return 4", srev)],
        cfg=_cfg(), backup=False)
    assert not sym_out.ok
    assert any("overlapping edits" in e for e in sym_out.errors)

    # Legacy search/replace blocks resolving to the same span overlap too.
    legacy = stage_edits(
        root,
        [Edit("app.py", "value = 1", "value = 10"),
         Edit("app.py", "value = 1", "value = 11")],
        cfg=_cfg(), backup=False)
    assert not legacy.ok
    assert any("overlapping edits" in e for e in legacy.errors)
    assert (root / "app.py").read_text(encoding="utf-8") == src

    # Non-overlapping anchors on the same file are allowed.
    ok_out = stage_edits(
        root,
        [ExactAnchor("app.py", rev, 0, 9, "value = 1", "value = 9"),
         ExactAnchor("app.py", rev, 10, 19, "other = 2", "other = 8")],
        cfg=_cfg(), backup=False)
    assert ok_out.ok, ok_out.errors
    assert all(r.ok for r in ok_out.batch.commit())
    assert (root / "app.py").read_text(encoding="utf-8") == \
        "value = 9\nother = 8\n"


# ---------------------------------------------------------------------------
# Cancellation / interrupted multi-file batch
# ---------------------------------------------------------------------------
def test_cancelled_commit_writes_nothing(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    _write(root, "a.py", "A = 1\n")
    _write(root, "b.py", "B = 1\n")
    ops = [
        _anchor("a.py", "A = 1", "A = 2", root),
        _anchor("b.py", "B = 1", "B = 2", root),
    ]
    out = stage_edits(root, ops, cfg=_cfg(), backup=False)
    assert out.ok, out.errors
    from pedacito import steering
    from pedacito.llm import CancelledError

    class _CancelledInbox:
        def checkpoint(self):
            raise CancelledError("cancelled before apply")

    monkeypatch.setattr(steering, "ControlInbox", _CancelledInbox)
    cfg = _cfg()
    cfg._steer = _CancelledInbox()
    results = out.batch.commit(cfg=cfg)
    assert results and not results[0].ok
    assert "cancelled" in results[0].message.lower()
    assert (root / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "B = 1\n"
    assert not list(journal._atomic_root(root).glob("*.json"))


def test_interrupted_multi_file_commit_rolls_back(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    _write(root, "a.py", "A = 1\n")
    _write(root, "b.py", "B = 1\n")
    ops = [
        _anchor("a.py", "A = 1", "A = 2", root),
        _anchor("b.py", "B = 1", "B = 2", root),
    ]
    out = stage_edits(root, ops, cfg=_cfg(), backup=False)
    assert out.ok, out.errors
    real_write = fileio.write
    calls = {"n": 0}

    def interrupting_write(path, text, style=None, **kw):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("simulated interruption mid-commit")
        return real_write(path, text, style, **kw)

    monkeypatch.setattr(fileio, "write", interrupting_write)
    results = out.batch.commit()
    assert len(results) == 1 and not results[0].ok
    assert "rolled back" in results[0].message.lower()
    assert (root / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "B = 1\n"
    assert not list(journal._atomic_root(root).glob("*.json"))


# ---------------------------------------------------------------------------
# Selective Undo preserving newer user edits
# ---------------------------------------------------------------------------
def test_selective_undo_preserves_newer_user_edits_and_unrelated_files(tmp_path):
    root = tmp_path / "proj"
    _write(root, "a.py", "A = 1\n")
    _write(root, "b.py", "B = 1\n")
    _write(root, "d.py", "D = 1\n")
    ops = [
        _anchor("a.py", "A = 1", "A = 2", root),
        _anchor("b.py", "B = 1", "B = 2", root),
        _anchor("d.py", "D = 1", "D = 2", root),
        Edit("c.py", "", "C = 1"),
    ]
    out = stage_edits(root, ops, cfg=_cfg(), backup=False)
    assert out.ok, out.errors
    results = out.batch.commit()
    assert all(r.ok for r in results), results
    assert (root / "a.py").read_text(encoding="utf-8") == "A = 2\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert (root / "d.py").read_text(encoding="utf-8") == "D = 2\n"
    assert (root / "c.py").read_text(encoding="utf-8") == "C = 1\n"

    # Undo only a.py; b.py, c.py and d.py stay applied.
    first = selective_undo(root, files=["a.py"])
    assert first.ok, first
    assert first.restored == ("a.py",)
    assert (root / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert (root / "c.py").is_file()

    # Newer user work in b.py must not be overwritten; c.py removed, d.py
    # restored, and an unrelated file is untouched.
    _write(root, "b.py", "B = 2\n# newer user edit\n")
    _write(root, "unrelated.py", "U = 1\n")
    second = selective_undo(root, files=["b.py", "c.py", "d.py"])
    assert not second.ok
    assert second.removed == ("c.py",)
    assert second.restored == ("d.py",)
    assert [rel for rel, _why in second.skipped] == ["b.py"]
    assert "newer" in second.skipped[0][1]
    assert (root / "b.py").read_text(encoding="utf-8") == \
        "B = 2\n# newer user edit\n"
    assert not (root / "c.py").exists()
    assert (root / "d.py").read_text(encoding="utf-8") == "D = 1\n"
    assert (root / "unrelated.py").read_text(encoding="utf-8") == "U = 1\n"


# ---------------------------------------------------------------------------
# Unsupported syntax check refusal
# ---------------------------------------------------------------------------
def test_unsupported_syntax_check_refused_before_apply(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    _write(root, "data.xyz", "value = 1\n")
    anchor = _anchor("data.xyz", "value = 1", "value = 2", root)
    out = stage_edits(root, [anchor], cfg=_cfg(), backup=False)
    assert not out.ok
    assert any("unsupported syntax check" in e for e in out.errors)
    assert (root / "data.xyz").read_text(encoding="utf-8") == "value = 1\n"

    # A tree-sitter language whose grammar is unavailable offline is refused.
    from pedacito import chunker_ts
    _write(root, "thing.rb", "def value\n  1\nend\n")
    ruby = _anchor("thing.rb", "1", "2", root)
    monkeypatch.setattr(chunker_ts, "TS_AVAILABLE", False)
    rb_out = stage_edits(root, [ruby], cfg=_cfg(), backup=False)
    assert not rb_out.ok
    assert any("unsupported syntax check" in e for e in rb_out.errors)
    assert (root / "thing.rb").read_text(encoding="utf-8") == \
        "def value\n  1\nend\n"


# ---------------------------------------------------------------------------
# Deterministic mechanical operations
# ---------------------------------------------------------------------------
def test_mechanical_identifier_rename_and_exact_replace(tmp_path):
    root = tmp_path / "proj"
    src = (
        "total = 100\n\n\n"
        "def calc(total):\n"
        "    return total + total\n\n\n"
        "print(total)\n"
    )
    _write(root, "mod.py", src)
    anchors = mechanical_rename_identifier(
        root, "mod.py", "total", "amount", within_symbol="calc")
    assert len(anchors) == 3
    out = stage_edits(root, list(anchors), cfg=_cfg(), backup=False)
    assert out.ok, out.errors
    assert all(r.ok for r in out.batch.commit())
    final = (root / "mod.py").read_text(encoding="utf-8")
    assert "def calc(amount):\n    return amount + amount" in final
    assert "total = 100" in final
    assert "print(total)" in final

    exact = mechanical_replace_exact(root, "mod.py", "total = 100",
                                     "total = 200")
    out2 = stage_edits(root, [exact], cfg=_cfg(), backup=False)
    assert out2.ok, out2.errors
    assert all(r.ok for r in out2.batch.commit())
    assert "total = 200" in (root / "mod.py").read_text(encoding="utf-8")

    # Ambiguous mechanical changes are refused, never guessed.
    _write(root, "dup.py", "def f():\n    value = 1\n    return value\n"
                           "\n\ndef f():\n    value = 2\n"
                           "    return value\n")
    with pytest.raises(ReliabilityError, match="ambiguous"):
        mechanical_rename_identifier(root, "dup.py", "value", "result",
                                     within_symbol="f")
    _write(root, "twice.py", "same\nsame\n")
    with pytest.raises(ReliabilityError, match="occurs 2 times"):
        mechanical_replace_exact(root, "twice.py", "same", "other")


# ---------------------------------------------------------------------------
# Capability-based method selection + offline fixture comparison
# ---------------------------------------------------------------------------
def test_select_edit_method_requires_repeatable_safe_measured_gain():
    baseline = EditMethodStats(
        attempts=10, verified_solves=5, format_failures=2,
        anchor_failures=1, wrong_edits=0, interventions=2,
        elapsed_seconds=12.0, repeat_rates=(0.4, 0.6))
    better = EditMethodStats(
        attempts=10, verified_solves=8, format_failures=0,
        anchor_failures=0, wrong_edits=0, interventions=0,
        elapsed_seconds=8.0, repeat_rates=(0.7, 0.9))
    decision = select_edit_method(
        {"search_replace": baseline, "symbol": better})
    assert decision.method == "symbol" and decision.promoted

    # No evidence keeps the baseline.
    assert select_edit_method(None).method == "search_replace"

    # Higher solve rate but any increased wrong edits is rejected.
    risky = EditMethodStats(
        attempts=10, verified_solves=10, wrong_edits=1,
        repeat_rates=(0.9, 1.0))
    risky_decision = select_edit_method(
        {"search_replace": baseline, "symbol": risky})
    assert risky_decision.method == "search_replace"
    assert not risky_decision.promoted

    # A single good repeat is not repeatable enough to change defaults.
    noisy = EditMethodStats(
        attempts=10, verified_solves=8, wrong_edits=0,
        repeat_rates=(0.9,))
    assert select_edit_method(
        {"search_replace": baseline, "symbol": noisy}).method == \
        "search_replace"

    # A measured larger-tier regression blocks a 4B promotion.
    tier_9b = {"symbol": EditMethodStats(
        attempts=10, verified_solves=4, wrong_edits=1,
        repeat_rates=(0.4, 0.4))}
    base_9b = {"search_replace": EditMethodStats(
        attempts=10, verified_solves=6, wrong_edits=0,
        repeat_rates=(0.6, 0.6))}
    blocked = select_edit_method(
        {"search_replace": baseline, "symbol": better},
        other_tiers={"9B": {
            "symbol": tier_9b["symbol"],
            "search_replace": base_9b["search_replace"],
        }})
    assert blocked.method == "search_replace"
    assert "regresses measured tier 9B" in blocked.reason

    # Deterministic mechanical tasks always select mechanical.
    mech = select_edit_method(None, task_kind="mechanical_rename")
    assert mech.method == "mechanical"


def test_offline_method_comparison_fixture_is_not_live_model_evidence(tmp_path):
    """Offline fixture harness: records the WP-9623 comparison metrics.

    This is deterministic fixture data, not a live 4B/35B+ model run.
    """
    assert LIVE_MODEL_COMPARISON_STATUS.startswith("deferred")

    root = tmp_path / "fixture"
    _write(root, "app.py", "value = 1\nother = 2\n")
    records = {
        "mechanical": {
            "first_pass_verified_solves": 0, "format_failures": 0,
            "anchor_failures": 0, "wrong_edits": 0, "interventions": 0,
            "elapsed_seconds": 0.0,
        },
        "exact_anchor": {
            "first_pass_verified_solves": 0, "format_failures": 0,
            "anchor_failures": 0, "wrong_edits": 0, "interventions": 0,
            "elapsed_seconds": 0.0,
        },
        "search_replace": {
            "first_pass_verified_solves": 0, "format_failures": 0,
            "anchor_failures": 0, "wrong_edits": 0, "interventions": 0,
            "elapsed_seconds": 0.0,
        },
    }
    # Mechanical fixture: rename token.
    mech_ops = mechanical_rename_identifier(root, "app.py", "other", "second")
    mech_out = stage_edits(root, list(mech_ops), cfg=_cfg(), backup=False)
    if mech_out.ok:
        results = mech_out.batch.commit()
        records["mechanical"]["first_pass_verified_solves"] = int(
            all(r.ok for r in results))
    # Exact anchor fixture: minimal replacement bound to the source revision.
    text = fileio.read_text(root / "app.py")
    idx = text.index("value = 1")
    anchor = ExactAnchor("app.py", file_revision(root / "app.py"),
                         idx, idx + len("value = 1"), "value = 1", "value = 5")
    anchor_out = stage_edits(root, [anchor], cfg=_cfg(), backup=False)
    if anchor_out.ok:
        results = anchor_out.batch.commit()
        records["exact_anchor"]["first_pass_verified_solves"] = int(
            all(r.ok for r in results))
    # Search/replace fixture: stale anchor case should fail at anchor stage.
    stale = Edit("app.py", "value = 999\n", "value = 5")
    sr_out = stage_edits(root, [stale], cfg=_cfg(), backup=False)
    if sr_out.ok:
        results = sr_out.batch.commit()
        records["search_replace"]["first_pass_verified_solves"] = int(
            all(r.ok for r in results))
    else:
        records["search_replace"]["anchor_failures"] = 1

    assert records["mechanical"]["first_pass_verified_solves"] == 1
    assert records["exact_anchor"]["first_pass_verified_solves"] == 1
    assert records["search_replace"]["first_pass_verified_solves"] == 0
    assert records["search_replace"]["anchor_failures"] == 1
    for row in records.values():
        assert row["wrong_edits"] == 0
        assert set(row) == {
            "first_pass_verified_solves", "format_failures",
            "anchor_failures", "wrong_edits", "interventions",
            "elapsed_seconds",
        }
    # Live-model comparison is explicitly deferred, not claimed.
    assert "no live 4b through 35b+ model comparison" in \
        LIVE_MODEL_COMPARISON_STATUS.lower()
