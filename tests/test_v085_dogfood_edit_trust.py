"""WP-8512 (Edit Security & Incremental Edit Loop Trust) regression tests.

Covers the three live dogfood failures:

* BUG-014 -- ``pedacito.edits.apply_edits`` must refuse text creation /
  modification of binary assets (``.png``/``.jpg``/``.webp``/``.gif``/
  ``.mp3``/``.ico``, ...), leaving the filesystem untouched.
* BUG-007 -- a task that says "do not modify any existing file" (or
  "do not modify <path>") is honoured by the incremental edit loop and the
  ordinary apply path: an edit targeting an existing file is refused.
* BUG-008 -- an incremental edit intent that names a NEW file
  (``symbol="new file"``) resolves cleanly and creates the file instead of
  failing with "edit intent cannot be resolved to a project file".
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from a1_support import make_project

from pedacito import index as index_mod
from pedacito.agent import Agent
from pedacito.edits import Edit, apply_edits


class _Seq:
    """A minimal scripted answer client: one chat() reply per call, then ""."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.chat_calls = 0
        self.stream_truncated = False
        self.stats = {}

    def chat(self, messages, **kw):
        self.chat_calls += 1
        if self.replies:
            return self.replies.pop(0)
        return ""

    def chat_json(self, messages, schema=None, **kw):
        return {"reasoning": "r", "action": "done"}


# ---------------------------------------------------------------- BUG-014
@pytest.mark.parametrize("name", [
    "assets/fake_text.png", "assets/fake_text.jpg", "assets/fake_text.webp",
    "assets/fake_text.gif", "assets/fake_text.mp3", "assets/fake_text.ico",
])
def test_bug014_binary_creation_is_refused_and_leaves_no_file(tmp_path, name):
    results = apply_edits(
        tmp_path, [Edit(name, "", "this is plain text not a binary asset")],
        backup=False)
    [result] = results
    assert not result.ok
    assert "generate_image" in result.message
    assert name in result.message
    assert not (tmp_path / name).exists()


def test_bug014_binary_overwrite_is_refused_and_bytes_unchanged(tmp_path):
    (tmp_path / "assets").mkdir(parents=True)
    original = b"\x89PNG\r\n\x1a\nfake-binary-bytes"
    (tmp_path / "assets" / "existing.png").write_bytes(original)

    [result] = apply_edits(
        tmp_path, [Edit("assets/existing.png", "PNG", "plain text replaces it")],
        backup=False)
    assert not result.ok
    assert "generate_image" in result.message
    assert (tmp_path / "assets" / "existing.png").read_bytes() == original


@pytest.mark.parametrize("name,content", [
    ("a.py", "x = 1\n"),
    ("b.js", "const x = 1;\n"),
    ("c.md", "# hello\n\nsome body text\n"),
])
def test_bug014_normal_text_creation_is_unaffected(tmp_path, name, content):
    [result] = apply_edits(tmp_path, [Edit(name, "", content)], backup=False)
    assert result.ok, result.message
    assert (tmp_path / name).read_text(encoding="utf-8").startswith(
        content.splitlines()[0])


def test_bug014_delete_of_binary_asset_is_still_allowed(tmp_path):
    (tmp_path / "assets").mkdir(parents=True)
    (tmp_path / "assets" / "old.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    [result] = apply_edits(
        tmp_path, [Edit("assets/old.png", "", "", delete=True)], backup=False)
    assert result.ok and result.deleted
    assert not (tmp_path / "assets" / "old.png").exists()


# ---------------------------------------------------------------- BUG-007
_STATE_JS = "let state = { count: 0 };\n"
_NOTES_HUNK = (
    "--- FILE: docs/NOTES.md\n<<<<<<< SEARCH\n=======\n"
    "# Notes\n\nCreated by this task.\n>>>>>>> REPLACE\n")


def _blanket_project(tmp_path):
    root, idx, cfg = make_project(
        tmp_path, incremental_edit_loop=True, use_memory=False, backup=False)
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "state.js").write_text(_STATE_JS, encoding="utf-8")
    idx = index_mod.reindex_file(idx, "src/state.js", cfg, save=False)
    return root, idx, cfg


def test_bug007_blanket_rule_refuses_existing_file_and_creates_new(tmp_path):
    root, idx, cfg = _blanket_project(tmp_path)
    client = _Seq([_NOTES_HUNK])
    agent = Agent(idx, client, cfg)

    results, _reply, _findings = agent.apply_edit_intents(
        "Do not modify any existing file. Create docs/NOTES.md.",
        "gathered source",
        [
            {"file": "src/state.js", "symbol": "",
             "intended_change": "change the state shape"},
            {"file": "docs/NOTES.md", "symbol": "new file",
             "intended_change": "create the notes file"},
        ],
        verbose=False)

    assert results[0].ok is False
    assert "forbids modifying" in results[0].message
    assert "src/state.js" in results[0].message
    assert results[1].ok is True
    # The existing file was never written.
    assert (root / "src" / "state.js").read_text(encoding="utf-8") == _STATE_JS
    # The new file was created.
    notes = root / "docs" / "NOTES.md"
    assert notes.exists()
    assert "Created by this task" in notes.read_text(encoding="utf-8")


def test_bug007_explicit_deny_path_is_refused(tmp_path):
    root, idx, cfg = _blanket_project(tmp_path)
    client = _Seq([_NOTES_HUNK])
    agent = Agent(idx, client, cfg)

    results, _reply, _findings = agent.apply_edit_intents(
        "Do not modify src/state.js. Create docs/NOTES.md.",
        "gathered source",
        [
            {"file": "src/state.js", "symbol": "",
             "intended_change": "change the state shape"},
            {"file": "docs/NOTES.md", "symbol": "new file",
             "intended_change": "create the notes file"},
        ],
        verbose=False)

    assert results[0].ok is False
    assert "forbids modifying" in results[0].message
    assert results[1].ok is True
    assert (root / "src" / "state.js").read_text(encoding="utf-8") == _STATE_JS
    assert (root / "docs" / "NOTES.md").exists()


def test_bug007_only_create_new_files_phrasing_is_honoured(tmp_path):
    root, idx, cfg = _blanket_project(tmp_path)
    client = _Seq([_NOTES_HUNK])
    agent = Agent(idx, client, cfg)

    results, _reply, _findings = agent.apply_edit_intents(
        "Only create new files. Add docs/NOTES.md.",
        "gathered source",
        [
            {"file": "src/state.js", "symbol": "",
             "intended_change": "change the state shape"},
            {"file": "docs/NOTES.md", "symbol": "new file",
             "intended_change": "create the notes file"},
        ],
        verbose=False)

    assert results[0].ok is False
    assert results[1].ok is True
    assert (root / "src" / "state.js").read_text(encoding="utf-8") == _STATE_JS
    assert (root / "docs" / "NOTES.md").exists()


# ---------------------------------------------------------------- BUG-008
def test_bug008_create_intent_resolves_to_a_new_file(tmp_path):
    root, idx, cfg = _blanket_project(tmp_path)
    agent = Agent(idx, _Seq([]), cfg)

    target, failure = agent._resolve_edit_intent(
        {"file": "docs/SECTOR_NOTES.md", "symbol": "new file",
         "intended_change": "create the sector notes"})
    assert failure is None
    assert target is not None
    assert target["file"] == "docs/SECTOR_NOTES.md"
    assert target["symbol"] == ""
    assert target["start"] == 1 and target["end"] == 0


def test_bug008_incremental_loop_creates_the_new_file(tmp_path):
    root, idx, cfg = _blanket_project(tmp_path)
    hunk = (
        "--- FILE: docs/SECTOR_NOTES.md\n<<<<<<< SEARCH\n=======\n"
        "# Sector notes\n\nnotes go here.\n>>>>>>> REPLACE\n")
    client = _Seq([hunk])
    agent = Agent(idx, client, cfg)

    results, _reply, _findings = agent.apply_edit_intents(
        "Create docs/SECTOR_NOTES.md", "gathered source",
        [{"file": "docs/SECTOR_NOTES.md", "symbol": "new file",
          "intended_change": "create the sector notes"}],
        verbose=False)

    assert results[0].ok is True, results[0].message
    assert "cannot be resolved to a project file" not in results[0].message
    assert (root / "docs" / "SECTOR_NOTES.md").exists()
    assert "notes go here" in (
        root / "docs" / "SECTOR_NOTES.md").read_text(encoding="utf-8")


def test_bug008_escaping_new_path_is_still_refused(tmp_path):
    root, idx, cfg = _blanket_project(tmp_path)
    agent = Agent(idx, _Seq([]), cfg)

    target, failure = agent._resolve_edit_intent(
        {"file": "../outside.md", "symbol": "new file",
         "intended_change": "escape the root"})
    assert target is None
    assert failure is not None
