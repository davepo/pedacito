"""FUNC-12 regression: a replayed Auto append must land exactly once."""

from __future__ import annotations

import pathlib

from pedacito import edits, loop, tools
from pedacito.config import Config
from pedacito.index import Index


def test_duplicate_auto_append_replay_is_idempotent(tmp_path):
    root = pathlib.Path(tmp_path)
    baseline = (
        "alpha line one\n"
        "alpha line two REEDIT-3\n"
        "R03C10_TASK_B2_EDITED\n"
    )
    (root / "b.txt").write_text(baseline, encoding="utf-8")
    cfg = Config()
    cfg.allow_write = True
    cfg.backup = False
    cfg.log_events = False
    cfg.log_sessions = False
    cfg._task_text = (
        "Append exactly one new line containing AUTO_MARKER_R03C10 to "
        "b.txt then stop. Do not add it twice.")
    idx = Index(root, [])

    # The C10 failure: gather appends the marker, then a second turn replays
    # the identical append action. The replay must be a no-op.
    first = tools.dispatch(idx, cfg, {
        "action": "append", "file": "b.txt",
        "content": "AUTO_MARKER_R03C10"})
    assert first.startswith("APPENDED 1 line(s)"), first
    replay = tools.dispatch(idx, cfg, {
        "action": "append", "file": "b.txt",
        "content": "AUTO_MARKER_R03C10"})
    assert "ALREADY APPENDED" in replay, replay
    assert (root / "b.txt").read_text(encoding="utf-8").count(
        "AUTO_MARKER_R03C10") == 1

    # An answer-phase edit block that re-appends the same tail line from an
    # older anchor must also be recognised as already applied.
    reply = (
        "--- FILE: b.txt\n"
        "<<<<<<< SEARCH\n"
        "alpha line one\nalpha line two REEDIT-3\n"
        "=======\n"
        "alpha line one\nalpha line two REEDIT-3\nAUTO_MARKER_R03C10\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(root, edits.parse_edits(reply), backup=False,
                                cfg=cfg)
    assert len(results) == 1 and results[0].ok, results
    assert "already applied" in results[0].message
    assert (root / "b.txt").read_text(encoding="utf-8").count(
        "AUTO_MARKER_R03C10") == 1

    # Intentional distinct appends in one reply still each apply once.
    distinct = (
        "--- FILE: b.txt\n"
        "<<<<<<< SEARCH\nAUTO_MARKER_R03C10\n"
        "=======\nAUTO_MARKER_R03C10\nDISTINCT_ONE\n"
        ">>>>>>> REPLACE\n"
        "--- FILE: b.txt\n"
        "<<<<<<< SEARCH\nDISTINCT_ONE\n"
        "=======\nDISTINCT_ONE\nDISTINCT_TWO\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(root, edits.parse_edits(distinct),
                                backup=False, cfg=cfg)
    assert len(results) == 1 and results[0].ok, results
    text = (root / "b.txt").read_text(encoding="utf-8")
    assert text.count("AUTO_MARKER_R03C10") == 1
    assert text.count("DISTINCT_ONE") == 1
    assert text.count("DISTINCT_TWO") == 1

    # Finishing an Auto run still cleans the zero-byte PLAN.md.lock.
    (root / "PLAN.md").write_text("# Plan\n- [x] x\n", encoding="utf-8")
    (root / "PLAN.md.lock").write_text("", encoding="utf-8")
    code = loop.run_loop(root, Config(), None, None, root / "PLAN.md",
                         apply=True, validate_plan=False)
    assert code == 0
    assert not (root / "PLAN.md.lock").exists()
