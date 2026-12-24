"""FUNC-12 (R03-101): Auto must apply each block once and clean stale locks."""

from __future__ import annotations

import pathlib

from pedacito import checkpoints, edits, memory, loop
from pedacito.config import Config


def test_auto_duplicate_append_guard_and_zero_byte_lock_cleanup(tmp_path):
    root = pathlib.Path(tmp_path)
    (root / "b.txt").write_text("beta b baseline\nR03_AUTO_DONE\n",
                                encoding="utf-8")
    # The answer phase re-emits the append whose SEARCH already quotes the
    # gather-phase appended line and whose REPLACE repeats that line again.
    reply = (
        "--- FILE: b.txt\n"
        "<<<<<<< SEARCH\n"
        "beta b baseline\nR03_AUTO_DONE\n"
        "=======\n"
        "beta b baseline\nR03_AUTO_DONE\nR03_AUTO_DONE\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(root, edits.parse_edits(reply), backup=False)
    assert len(results) == 1 and results[0].ok
    assert "already applied" in results[0].message
    assert (root / "b.txt").read_text(encoding="utf-8") == (
        "beta b baseline\nR03_AUTO_DONE\n")

    # A real memory save must not leave an empty memory.md.lock behind.
    stored, _msg = memory.remember(root, "fact: pytest runs locally")
    assert stored is True
    import os
    for name in ("memory.md.lock", "memory_records.json.lock"):
        lock = root / ".pedacito" / name
        if os.name == "nt" and lock.exists():
            # msvcrt locks a real byte; only zero-byte sidecars are stale.
            assert lock.read_bytes() == b"\0"
        else:
            assert not lock.exists()

    # Undo/restore cleans a stale empty PLAN.md.lock.
    (root / "PLAN.md").write_text("# Plan\n- [ ] x\n", encoding="utf-8")
    cp = checkpoints.create_checkpoint(root, "baseline", mode="task")
    (root / "PLAN.md.lock").write_text("", encoding="utf-8")
    restored = checkpoints.restore_checkpoint(root, cp["id"])
    assert restored["ok"] is True
    assert not (root / "PLAN.md.lock").exists()

    # Finishing an Auto loop cleans a stale empty PLAN.md.lock too.
    (root / "PLAN.md").write_text("# Plan\n- [x] x\n", encoding="utf-8")
    (root / "PLAN.md.lock").write_text("", encoding="utf-8")
    code = loop.run_loop(root, Config(), None, None, root / "PLAN.md",
                         apply=True, validate_plan=False)
    assert code == 0
    assert not (root / "PLAN.md.lock").exists()
