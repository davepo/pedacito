"""WP-8103 Edit Engine Integrity & Verification Honesty.

Covers the deterministic, self-contained pieces of the WP-8103 changes:

* ``_ANCHOR_RE`` accepts a bare ``LINES N`` as ``LINES N-N`` and clamps the
  off-by-one ``LINES 1-(N+1)`` trailing-newline slip to the real line count.
* A targeted (non-whole-file) edit that shrinks a file past the safe threshold
  is refused via ``unexpected_shrink_refusal``.
* Text ``write``/``append`` to binary asset extensions is refused, and PNG
  assets are validated by magic bytes + IHDR dimensions.
* Review diffs are deduplicated by canonical path (hunks merged in order),
  literal duplicates are refused, and the write pass is wrapped in the atomic
  preimage WAL (a mid-batch failure rolls the whole batch back).
* The goal loop never declares a goal met while edit clauses are unaccepted.
* Plan accounting: ``settled``/``no_change_needed`` split from ``applied``, and
  a plan task is not ticked done when nothing landed or only PLAN.md changed.
"""

from __future__ import annotations

import binascii
import struct
from pathlib import Path

import pytest

from pedacito.edits import (
    Edit,
    Result,
    apply_edits,
    duplicate_tail_refusal,
    parse_edits,
    unexpected_shrink_refusal,
)
from pedacito.loop.types import TaskResult


# --------------------------------------------------------------------------
# 1. LINES anchor: single-line form + off-by-one clamp
# --------------------------------------------------------------------------

def test_anchor_re_accepts_bare_single_line_LINES():
    text = ("--- FILE: pkg/a.py LINES 40\n"
            "<<<<<<< SEARCH\n"
            "=======\n"
            "new\n"
            ">>>>>>> REPLACE\n")
    edits = parse_edits(text)
    assert len(edits) == 1
    assert edits[0].file == "pkg/a.py"
    assert edits[0].lines == (40, 40)


def test_anchor_re_keeps_range_form():
    text = ("--- FILE: pkg/a.py LINES 40-60\n"
            "<<<<<<< SEARCH\n"
            "=======\n"
            "new\n"
            ">>>>>>> REPLACE\n")
    edits = parse_edits(text)
    assert edits[0].lines == (40, 60)


def test_single_line_LINES_anchor_applies(tmp_path):
    p = tmp_path / "f.py"
    p.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    text = ("--- FILE: f.py LINES 2\n"
            "<<<<<<< SEARCH\n"
            "=======\n"
            "b = 42\n"
            ">>>>>>> REPLACE\n")
    [res] = apply_edits(tmp_path, parse_edits(text), dry_run=True)
    assert res.ok, res.message
    assert res.after == "a = 1\nb = 42\nc = 3\n"


def test_clamp_off_by_one_trailing_newline_range(tmp_path):
    # 4 lines on disk, but the model wrote LINES 2-5 (counted the trailing
    # newline as an extra line). Clamped to 2-4 instead of failing.
    p = tmp_path / "f.txt"
    p.write_text("l1\nl2\nl3\nl4\n", encoding="utf-8")
    [res] = apply_edits(tmp_path, [Edit("f.txt", "", "X\nY\nZ\n", lines=(2, 5))],
                        dry_run=True)
    assert res.ok, res.message
    assert res.after == "l1\nX\nY\nZ\n"


def test_still_out_of_bounds_range_is_refused(tmp_path):
    p = tmp_path / "f.txt"
    p.write_text("l1\nl2\nl3\nl4\n", encoding="utf-8")
    [res] = apply_edits(tmp_path, [Edit("f.txt", "", "X\n", lines=(2, 99))],
                        dry_run=True)
    assert not res.ok
    assert "out of bounds" in res.message


# --------------------------------------------------------------------------
# 2. Unexpected shrink / truncation guard
# --------------------------------------------------------------------------

def test_unexpected_shrink_refusal_unit():
    before = "\n".join(f"line {i}" for i in range(1, 61)) + "\n"
    after = "\n".join(f"line {i}" for i in range(51, 61)) + "\n"
    refusal = unexpected_shrink_refusal("big.txt", before, after)
    assert refusal is not None and "shrink" in refusal
    # A small shrink (still over half kept) is allowed.
    after_ok = "\n".join(f"line {i}" for i in range(20, 61)) + "\n"
    assert unexpected_shrink_refusal("big.txt", before, after_ok) is None
    # A small file is never refused (below the floor).
    small = "\n".join(f"line {i}" for i in range(1, 11)) + "\n"
    assert unexpected_shrink_refusal("small.txt", small, "only\n") is None


def test_targeted_shrink_guard_via_apply(tmp_path):
    p = tmp_path / "big.txt"
    p.write_text("\n".join(f"line {i}" for i in range(1, 61)) + "\n",
                 encoding="utf-8")
    search = "\n".join(f"line {i}" for i in range(1, 51))
    [res] = apply_edits(tmp_path, [Edit("big.txt", search, "tiny")], dry_run=True)
    assert not res.ok
    assert "shrink" in res.message


def test_small_targeted_edit_is_not_refused(tmp_path):
    p = tmp_path / "f.txt"
    p.write_text("\n".join(f"line {i}" for i in range(1, 61)) + "\n",
                 encoding="utf-8")
    [res] = apply_edits(tmp_path, [Edit("f.txt", "line 30", "line THIRTY")],
                        dry_run=True)
    assert res.ok, res.message


# --------------------------------------------------------------------------
# 3. Binary asset write refusal + PNG validation
# --------------------------------------------------------------------------

def test_write_refuses_binary_asset_extensions(tmp_path):
    from pedacito.config import Config
    from pedacito.index import Index
    from pedacito import tools
    idx = Index(tmp_path, [])
    cfg = Config()
    cfg.allow_write = True
    for name in ("img.png", "a.jpg", "f.wasm", "x.woff2", "d.pdf", "m.mp3"):
        obs = tools.dispatch(idx, cfg, {"action": "write", "file": name,
                                        "content": "placeholder text"})
        assert obs.startswith("ERROR"), (name, obs)
        assert "binary" in obs, (name, obs)
        assert not (tmp_path / name).exists()


def test_append_refuses_binary_asset_extensions(tmp_path):
    from pedacito.config import Config
    from pedacito.index import Index
    from pedacito import tools
    idx = Index(tmp_path, [])
    cfg = Config()
    cfg.allow_write = True
    obs = tools.dispatch(idx, cfg, {"action": "append", "file": "i.ico",
                                    "content": "more"})
    assert obs.startswith("ERROR") and "binary" in obs


def _png_bytes(width: int = 1, height: int = 1) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    chunk = b"IHDR" + ihdr
    crc = binascii.crc32(chunk) & 0xFFFFFFFF
    return sig + struct.pack(">I", len(ihdr)) + chunk + struct.pack(">I", crc)


def test_verify_png_asset_rejects_placeholder_text(tmp_path):
    from pedacito import imagegen
    p = tmp_path / "shot.png"
    # The classic 130-byte placeholder: real text, no PNG magic.
    p.write_bytes(b"placeholder image content" * 6)
    err = imagegen.verify_png_asset(p)
    assert err is not None and "not a valid PNG" in err


def test_verify_png_asset_accepts_real_png(tmp_path):
    from pedacito import imagegen
    p = tmp_path / "real.png"
    p.write_bytes(_png_bytes(32, 16))
    assert imagegen.verify_png_asset(p) is None


def test_verify_png_asset_rejects_zero_dimensions(tmp_path):
    from pedacito import imagegen
    p = tmp_path / "empty.png"
    p.write_bytes(_png_bytes(0, 0))
    err = imagegen.verify_png_asset(p)
    assert err is not None and "dimensions" in err


# --------------------------------------------------------------------------
# 4. Review dedup by canonical path + atomic WAL rollback
# --------------------------------------------------------------------------

def test_dedupe_review_diffs_merges_canonical_duplicates():
    from pedacito.review import FileDiff, Hunk, dedupe_review_diffs
    d1 = FileDiff("a.py", [], 1, 0, "sha", "after1", "m",
                  hunks=[Hunk(0, 1, 1, 1, 1, 1, 0)])
    d2 = FileDiff("./a.py", [], 1, 0, "sha", "after2", "m",
                  hunks=[Hunk(0, 2, 1, 2, 1, 1, 0)])
    out, errors = dedupe_review_diffs([d1, d2])
    assert not errors
    assert len(out) == 1
    assert [h.index for h in out[0].hunks] == [0, 1]


def test_dedupe_review_diffs_refuses_literal_duplicate():
    from pedacito.review import FileDiff, dedupe_review_diffs
    d1 = FileDiff("a.py", [], 1, 0, "sha", "after", "m")
    d2 = FileDiff("a.py", [], 1, 0, "sha", "after", "m")
    out, errors = dedupe_review_diffs([d1, d2])
    assert errors
    assert len(out) == 1


def test_write_files_rolls_back_on_mid_batch_failure(tmp_path, monkeypatch):
    from pedacito import fileio as fileio_mod
    from pedacito.review import FileDiff, write_files
    a = tmp_path / "a.txt"
    a.write_text("original-a\n", encoding="utf-8")
    b = tmp_path / "b.txt"
    b.write_text("original-b\n", encoding="utf-8")
    d_a = FileDiff("a.txt", [], 1, 0, "", "new-a\n", "m")
    d_a.sha = _sha_text("original-a\n")
    d_b = FileDiff("b.txt", [], 1, 0, "", "new-b\n", "m")
    d_b.sha = _sha_text("original-b\n")

    real_write = fileio_mod.write

    def _boom(path, text, style):
        if Path(path).name == "b.txt":
            raise OSError("disk full (simulated)")
        return real_write(path, text, style)

    monkeypatch.setattr(fileio_mod, "write", _boom)
    ok, detail = write_files(tmp_path, [d_a, d_b], None)
    assert not ok
    # a.txt was written first, then b.txt failed: the whole batch rolled back.
    assert a.read_text(encoding="utf-8") == "original-a\n"
    assert b.read_text(encoding="utf-8") == "original-b\n"


def _sha_text(s: str) -> str:
    import hashlib
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# 5. Goal loop: unaccepted clauses block a "met" goal
# --------------------------------------------------------------------------

def test_goal_met_requires_unaccepted_empty():
    from pedacito.goal_loop import _goal_met

    class _T:
        unaccepted = []
        ok = None

    tr = _T()
    assert _goal_met(True, True, True, tr) is True

    tr.unaccepted = ["R1"]
    assert _goal_met(True, True, True, tr) is False
    assert _goal_met(True, False, True, tr) is False


# --------------------------------------------------------------------------
# 6. Plan accounting: settled / no_change_needed split, PLAN.md refusal
# --------------------------------------------------------------------------

def test_taskresult_has_settled_and_no_change_needed_fields():
    tr = TaskResult([], "reply", False, [], None)
    assert tr.settled is False
    assert tr.no_change_needed is False
    tr = TaskResult([], "reply", False, [], None, settled=True,
                    no_change_needed=True)
    assert tr.settled is True and tr.no_change_needed is True


def test_settled_for_plan_refuses_edits_ok_zero():
    from pedacito.loop.orchestrator import _settled_for_plan

    class _R:
        def __init__(self, ok):
            self.ok = ok

    class _T:
        pass

    t = _T()
    t.results = []
    t.changed = []
    ok, why = _settled_for_plan(t, "PLAN.md")
    assert not ok and "edits_ok == 0" in why


def test_settled_for_plan_refuses_plan_md_only():
    from pedacito.loop.orchestrator import _settled_for_plan

    class _T:
        pass

    t = _T()
    t.results = []
    t.changed = ["PLAN.md"]
    ok, why = _settled_for_plan(t, "PLAN.md")
    assert not ok and "plan file" in why


def test_settled_for_plan_accepts_real_work():
    from pedacito.loop.orchestrator import _settled_for_plan

    class _R:
        def __init__(self, ok):
            self.ok = ok

    class _T:
        pass

    # An edit Result landed on a real file.
    t = _T()
    t.results = [_R(True)]
    t.changed = ["src/a.py"]
    assert _settled_for_plan(t, "PLAN.md")[0] is True

    # A gather-phase mutation (no edit Results, but a real file changed).
    t2 = _T()
    t2.results = []
    t2.changed = ["src/b.py"]
    assert _settled_for_plan(t2, "PLAN.md")[0] is True


# --------------------------------------------------------------------------
# 7. /goal exact-path verification
# --------------------------------------------------------------------------

def test_verify_goal_paths_met_when_named_paths_exist(tmp_path):
    from pedacito.goal_loop import verify_goal_paths
    (tmp_path / "report.txt").write_text("done\n", encoding="utf-8")
    (tmp_path / "app.js").write_text("x()\n", encoding="utf-8")
    met, reason = verify_goal_paths(tmp_path, "write report.txt and fix app.js")
    assert met is True and reason == ""


def test_verify_goal_paths_fails_on_missing_path(tmp_path):
    from pedacito.goal_loop import verify_goal_paths
    met, reason = verify_goal_paths(tmp_path, "create the missing.csv file")
    assert met is False
    assert "missing.csv" in reason and "does not exist" in reason


def test_verify_goal_paths_never_uses_plan_md(tmp_path):
    from pedacito.goal_loop import verify_goal_paths
    # PLAN.md exists but is harness prose; a goal naming only PLAN.md must not
    # be treated as a satisfied (or failed) path condition.
    (tmp_path / "PLAN.md").write_text("- [x] thing\n", encoding="utf-8")
    met, reason = verify_goal_paths(tmp_path, "the plan.md is up to date")
    assert met is True and reason == ""
    # A real named path that is missing still fails.
    met, reason = verify_goal_paths(tmp_path, "write the api_report.json")
    assert met is False


# --------------------------------------------------------------------------
# 8. Coverage meta-instruction stripping + hard-deny paths
# --------------------------------------------------------------------------

def test_strip_meta_instructions_removes_phrases():
    from pedacito.verify import strip_meta_instructions
    assert strip_meta_instructions(
        "Add a save button; use the write action") == "Add a save button"
    assert strip_meta_instructions(
        "Rename the helper, keep all other lines identical.") == "Rename the helper"
    assert "ASCII only" not in strip_meta_instructions(
        "Rewrite the file ASCII only.")
    # The real clause survives when a meta phrase is absent.
    assert strip_meta_instructions(
        "Fix the off-by-one in pricing.py") == "Fix the off-by-one in pricing.py"


def test_deny_paths_from_task_extracts_paths():
    from pedacito.verify import deny_paths_from_task
    deny = deny_paths_from_task(
        "Add a button. do not modify game.js and never touch styles.css")
    assert "game.js" in deny
    assert "styles.css" in deny
    assert deny_paths_from_task("Add a button.") == []


def test_write_allowlist_includes_created_and_excludes_deny():
    from types import SimpleNamespace
    from pedacito.loop.answer import write_allowlist
    cfg = SimpleNamespace(
        auto_allowlist=True,
        _task_reads=["pkg/app.py"],
        _task_allowlist=["pkg/app.py"],
        _task_mutations=["pkg/new_file.py"],
        _task_deny=["pkg/forbidden.py"],
    )
    agent = SimpleNamespace(cfg=cfg)
    allowed = write_allowlist(agent)
    assert "pkg/new_file.py" in allowed          # task-created path included
    assert "pkg/forbidden.py" not in allowed      # hard-deny path excluded


# --------------------------------------------------------------------------
# 9. Duplicate append/tail suppression + create-over-existing refusal
# --------------------------------------------------------------------------

def test_duplicate_tail_refusal():
    body = "a\nb\nc\n"
    # A single line that exactly matches the tail is still a duplicate tail.
    assert duplicate_tail_refusal("f.txt", body, "c") is not None
    assert duplicate_tail_refusal("f.txt", body, "b\nc") is not None
    assert "duplicate the tail" in duplicate_tail_refusal("f.txt", body, "b\nc")
    assert duplicate_tail_refusal("f.txt", body, "x\ny") is None    # not a tail
    assert duplicate_tail_refusal("f.txt", body, "c\n") is not None  # trailing NL


def test_create_targets_existing_file_is_refused(tmp_path):
    p = tmp_path / "f.py"
    p.write_text("x = 1\n", encoding="utf-8")
    [res] = apply_edits(tmp_path, [Edit("f.py", "", "x = 2\n")], dry_run=True)
    assert not res.ok
    assert "existing" in res.message


# --------------------------------------------------------------------------
# 10. Duplicate CSS/JS lint
# --------------------------------------------------------------------------

def test_check_duplicate_css_selectors():
    from pedacito.verify import check_duplicate_css_js
    r = Result(True, "a.css", "m", after=".btn { color: red; }\n.btn { color: blue; }\n")
    findings = check_duplicate_css_js([r])
    assert any(f.kind == "duplicate" and "btn" in f.message for f in findings)


def test_check_duplicate_js_exports_cases_keys():
    from pedacito.verify import check_duplicate_css_js
    src = (
        "export const foo = 1;\n"
        "export const foo = 2;\n"
        "switch (x) { case 1: break; case 1: break; }\n"
        "const o = { a: 1, a: 2 };\n"
    )
    r = Result(True, "a.js", "m", after=src)
    findings = check_duplicate_css_js([r])
    msgs = " ".join(f.message for f in findings)
    assert "export" in msgs and "foo" in msgs
    assert "case" in msgs and "1" in msgs
    assert "object key" in msgs and "a" in msgs


def test_check_duplicate_css_js_skips_clean_files():
    from pedacito.verify import check_duplicate_css_js
    r = Result(True, "a.js", "m",
               after="export const a = 1;\nexport const b = 2;\n"
                     "const o = { x: 1, y: 2 };\n")
    assert check_duplicate_css_js([r]) == []


# --------------------------------------------------------------------------
# 11. Review queue dedup wiring
# --------------------------------------------------------------------------

def test_review_queue_stage_dedupes_canonical_duplicates(tmp_path):
    from pedacito.review import FileDiff, Hunk, ReviewQueue
    d1 = FileDiff("a.py", [], 1, 0, "sha", "after1", "m",
                  hunks=[Hunk(0, 1, 1, 1, 1, 1, 0)])
    d2 = FileDiff("./a.py", [], 1, 0, "sha", "after2", "m",
                  hunks=[Hunk(0, 2, 1, 2, 1, 1, 0)])
    q = ReviewQueue("ses_abc123")
    staged = q.stage(task="t", diffs=[d1, d2],
                     writer=lambda: (True, "ok"))
    assert len([d for d in staged.diffs if not d.removed_source]) == 1
    assert len(staged.diffs[0].hunks) == 2

