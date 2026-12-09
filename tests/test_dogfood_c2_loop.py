"""Dogfood cycle 2 loop regressions (R-205).

B8 -- a successful `generate_image` during gather must not be turned into a
FAILED task when the answer phase re-emits a text block for the image path:
the block is a satisfied no-op, while a text edit to a binary asset this run
did NOT generate is still refused.

B9 -- a `read` past EOF (or a whole-file read that overflows the read page)
must clamp to the real lines and credit the read-before-edit ledger, so a
later edit is never rejected as "this file was never read".
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from a1_support import Scripted  # noqa: E402
from pedacito import index as index_mod  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import parse_edits  # noqa: E402
from pedacito.verify import check_unread  # noqa: E402

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"not really a png but binary enough\x00"
JS_CONSTANTS = "\n".join(
    f"export function f{i}() {{ return {i}; }}" for i in range(1, 58)) + "\n"


def _project(tmp_path, files, **cfg_attrs):
    """(root, idx, cfg) for a small on-disk project; `cfg_attrs` set on config."""
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            p.write_bytes(data)
        else:
            p.write_text(data, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    for k, v in cfg_attrs.items():
        setattr(cfg, k, v)
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx, cfg


# ---------------------------------------------------------------- B9: reads
def test_read_past_eof_clamps_and_credits_the_ledger(tmp_path):
    """`read L1-100` on a 57-line file records a real span and the later edit
    is not rejected as unread -- even when the read page is smaller than the
    file (the shape that used to return a skeleton view)."""
    _root, idx, cfg = _project(
        tmp_path, {"src/constants.js": JS_CONSTANTS}, max_read_lines=40)
    steps = [{"action": "read", "file": "src/constants.js", "start": 1,
              "end": 100, "reasoning": "see the constants"},
             {"action": "done"}]
    client = Scripted(steps)
    agent = Agent(idx, client, cfg)
    gathered = agent.gather("Update src/constants.js", verbose=False)

    spans = agent._read_spans.get("src/constants.js") or []
    assert spans, "the clamped read never reached the read ledger"
    assert spans[0][0] == 1 and 1 < spans[0][1] <= 57
    assert agent._compute_unread("Update src/constants.js") == []
    assert "lines 1-" in gathered
    assert "SKELETON view" not in gathered, (
        "a plain file read must not be answered with a skeleton view")
    assert client.n == len(steps), "the read caused pointless retries"

    edits = parse_edits(
        "--- FILE: src/constants.js\n<<<<<<< SEARCH\n"
        f"{JS_CONSTANTS.splitlines()[0]}\n=======\n"
        "export function f1() { return 42; }\n>>>>>>> REPLACE\n")
    assert edits
    assert [f for f in check_unread(agent, edits, []) if f.kind == "unread"] == []


def test_full_file_read_records_exact_eof_range(tmp_path):
    """When EOF fits one page, the requested `L1-100` becomes `1-57` and the
    ledger stores exactly that clamped range."""
    _root, idx, cfg = _project(tmp_path, {"src/constants.js": JS_CONSTANTS})
    steps = [{"action": "read", "file": "src/constants.js", "start": 1,
              "end": 100, "reasoning": "whole file"},
             {"action": "done"}]
    agent = Agent(idx, Scripted(steps), cfg)
    gathered = agent.gather("Update src/constants.js", verbose=False)

    assert "src/constants.js lines 1-57:" in gathered
    assert agent._read_spans["src/constants.js"] == [(1, 57)]
    assert agent._compute_unread("Update src/constants.js") == []


def test_skeleton_read_still_credits_the_file(tmp_path, monkeypatch):
    """A SKELETON view is a successful read: its file/range is credited so a
    later edit is never rejected as unread, and the step counts as progress."""
    import pedacito.agent as agent_mod

    _root, idx, cfg = _project(tmp_path, {"src/constants.js": JS_CONSTANTS})
    real_dispatch = agent_mod.dispatch

    def fake_dispatch(index, config, step, client=None, **kw):
        if str(step.get("action") or "") == "read":
            return ("src/constants.js [module]  [lines 1-57] -- SKELETON view "
                    "(57 lines, bodies folded):\nfunction f1()  [lines 1-1]\n"
                    "function f2()  [lines 2-2]")
        return real_dispatch(index, config, step, client=client, **kw)

    monkeypatch.setattr(agent_mod, "dispatch", fake_dispatch)
    steps = [{"action": "read", "file": "src/constants.js", "start": 1,
              "end": 100, "reasoning": "whole file"},
             {"action": "done"}]
    client = Scripted(steps)
    agent = Agent(idx, client, cfg)
    agent.gather("Update src/constants.js", verbose=False)

    assert agent._read_spans["src/constants.js"] == [(1, 57)]
    assert agent._compute_unread("Update src/constants.js") == []
    assert client.n == len(steps)


# ------------------------------------------------------- B8: generated images
def test_gather_tracks_generated_image_paths(tmp_path, monkeypatch):
    """A successful `generate_image` step records its output path for the
    answer phase; a failed one records nothing."""
    import pedacito.agent as agent_mod

    root, idx, cfg = _project(tmp_path, {"app.py": "X = 1\n"})
    real_dispatch = agent_mod.dispatch

    def fake_dispatch(index, config, step, client=None, **kw):
        if str(step.get("action") or "") == "generate_image":
            rel = str(step.get("file") or "generated.png")
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(PNG_BYTES)
            if rel.endswith("broken.png"):
                return "ERROR: generate_image failed: no image profile"
            return (f"Generated image saved to {rel} "
                    "(png, 512x512, 128 bytes).")
        return real_dispatch(index, config, step, client=client, **kw)

    monkeypatch.setattr(agent_mod, "dispatch", fake_dispatch)
    steps = [{"action": "generate_image", "file": "assets/bell.png",
              "prompt": "a bell", "reasoning": "draw it"},
             {"action": "generate_image", "file": "assets/broken.png",
              "prompt": "fail", "reasoning": "try"},
             {"action": "done"}]
    agent = Agent(idx, Scripted(steps), cfg)
    agent.gather("Create a bell icon", verbose=False)

    assert "assets/bell.png" in cfg._task_generated_images
    assert "assets/broken.png" not in cfg._task_generated_images
    assert cfg._task_generated_images is agent._generated_images


def _image_reply(rel: str) -> str:
    return (f"--- FILE: {rel}\n<<<<<<< SEARCH\n"
            "not real png text\n=======\nother text\n>>>>>>> REPLACE\n")


def test_generated_binary_text_block_is_a_skipped_noop(tmp_path):
    """The answer's text block for an image this run already generated is an
    ok Result with an informational note -- and the PNG bytes are untouched."""
    root, idx, cfg = _project(
        tmp_path, {"assets/bell.png": PNG_BYTES, "app.py": "X = 1\n"})
    cfg._task_generated_images = {"assets/bell.png"}
    agent = Agent(idx, Scripted([]), cfg)

    before = (root / "assets/bell.png").read_bytes()
    results = agent._apply_once(_image_reply("assets/bell.png"), False, None)

    assert results and all(r.ok for r in results), results
    assert any("generate_image already wrote" in r.message for r in results)
    assert (root / "assets/bell.png").read_bytes() == before


def test_unrelated_binary_text_block_is_still_refused(tmp_path):
    """Only images generated in THIS run are skipped; a foreign binary asset
    still gets the BUG-014 refusal and is never overwritten."""
    root, idx, cfg = _project(
        tmp_path, {"assets/other.png": PNG_BYTES, "app.py": "X = 1\n"})
    cfg._task_generated_images = set()
    agent = Agent(idx, Scripted([]), cfg)

    before = (root / "assets/other.png").read_bytes()
    results = agent._apply_once(_image_reply("assets/other.png"), False, None)

    assert results and all(not r.ok for r in results), results
    assert any("binary asset" in r.message for r in results)
    assert (root / "assets/other.png").read_bytes() == before


def test_generated_image_intent_is_already_done_not_failed(tmp_path):
    """The incremental intent path resolves a generated image to an ok
    `[ALREADY DONE ...]` receipt instead of `[FAILED ...]`."""
    _root, idx, cfg = _project(
        tmp_path, {"assets/bell.png": PNG_BYTES, "app.py": "X = 1\n"})
    cfg._task_generated_images = {"assets/bell.png"}
    agent = Agent(idx, Scripted([]), cfg)

    intent = {"file": "assets/bell.png", "symbol": "",
              "intended_change": "draw the bell icon"}
    target, failure = agent._resolve_edit_intent(intent)
    assert failure is None and target and target.get("already_generated")

    results, reply, _findings = agent.apply_edit_intents(
        "Create a bell icon", "", [intent], verbose=False)
    assert results and all(r.ok for r in results), results
    assert "ALREADY DONE assets/bell.png" in reply
    assert "[FAILED" not in reply


def test_binary_asset_helpers_keep_the_generated_distinction():
    """The shared helpers are the single source of the skip-vs-refuse rule."""
    from pedacito.edits.validate_targets import (
        binary_asset_text_refusal,
        generated_asset_text_skip,
    )

    generated = {"assets/bell.png"}
    assert binary_asset_text_refusal("assets/bell.png") is not None
    assert binary_asset_text_refusal("assets/bell.png", generated) is None
    assert "skipped" in generated_asset_text_skip("assets/bell.png", generated)
    assert generated_asset_text_skip("assets/other.png", generated) is None
    assert generated_asset_text_skip("app.py", generated) is None
