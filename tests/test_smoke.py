"""Offline smoke tests: no LLM server required.

Covers the config-simplification surface (templates parse, tier presets
apply, setup error carries a hint), the edit-block parser/renamer bugs
("nothing to review" on rename tasks), and the coverage ledger in agent.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import edits
from pedacito.agent import Agent
from pedacito.llm import LLMClient, LLMError


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


FAKE = Path(__file__).resolve().parent / "fake_llm.py"


# --------------------------------------------------------------------- config
def test_templates_are_valid_toml():
    for name in ("TEMPLATE", "REFERENCE_TEMPLATE"):
        text = getattr(config_mod, name)
        data = tomllib.loads(text)          # must not raise
        assert isinstance(data, dict)
    # The starter is profile-based and lists every opt-in capability.
    assert "[universal]" in config_mod.TEMPLATE
    assert "[indexing]" in config_mod.TEMPLATE
    assert "[agent]" in config_mod.TEMPLATE
    assert "[profiles.default]" in config_mod.TEMPLATE
    for key in ("allow_write", "allow_shell", "allow_screenshots",
                "allow_browser", "allow_diff", "allow_mcp",
                "semantic_search", "auto_diagnostics",
                "use_project_instructions"):
        assert key in config_mod.TEMPLATE
    assert "base_url" in config_mod.TEMPLATE
    assert "model" in config_mod.TEMPLATE


def test_profile_default_is_the_implicit_fallback(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        '[universal]\n'
        'timeout = 12.5\n'
        'allow_shell = true\n'
        '[profiles.default]\n'
        'base_url = "http://localhost:9/v1"\n'
        'model = "m"\n'
        'vram_gb = 8\n', encoding="utf-8")
    cfg = config_mod.load(root=tmp_path, explicit=p, use_env=False,
                          require_hardware=False, warn_budgets=False)
    assert cfg.active_profile == "default"
    assert cfg.base_url == "http://localhost:9/v1"
    assert cfg.timeout == 12.5
    assert cfg.allow_shell is True


def test_named_default_profile_still_wins(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        'default_profile = "other"\n'
        '[profiles.default]\n'
        'base_url = "http://localhost:1/v1"\n'
        'model = "default"\n'
        'vram_gb = 8\n'
        '[profiles.other]\n'
        'base_url = "http://localhost:2/v1"\n'
        'model = "other"\n'
        'vram_gb = 8\n', encoding="utf-8")
    cfg = config_mod.load(root=tmp_path, explicit=p, use_env=False,
                          require_hardware=False, warn_budgets=False)
    assert cfg.active_profile == "other"
    assert cfg.model == "other"


def test_interactive_setup_writes_profile_based_config(tmp_path, monkeypatch):
    import io

    def ask(prompt, default=""):
        if "VRAM" in prompt:
            return "24"
        if "tier" in prompt.lower():
            return "medium"
        if "Which model" in prompt:
            return "qwen-local"
        return default

    monkeypatch.setattr(config_mod, "discover_servers",
                        lambda timeout=2.0: [
                            ("Ollama", "http://localhost:11434/v1",
                             ["qwen-local"])])
    monkeypatch.setattr(config_mod, "_ask", ask)
    p = tmp_path / "config.toml"
    config_mod.interactive_setup(path=p, force=True, stdout=io.StringIO())
    data = tomllib.loads(p.read_text(encoding="utf-8"))
    assert data["default_profile"] == "qwen-local"
    raw = p.read_text(encoding="utf-8")
    assert "[universal]" in raw and "[agent]" in raw
    assert "[profiles.qwen-local]" in raw
    assert "[profiles.default]" not in raw
    prof = data["profiles"]["qwen-local"]
    assert prof["base_url"] == "http://localhost:11434/v1"
    assert prof["model"] == "qwen-local"
    assert data["universal"]["vram_gb"] == 24
    cfg = config_mod.load(explicit=p, use_env=False,
                          require_hardware=False, warn_budgets=False)
    assert cfg.active_profile == "qwen-local"
    assert cfg.model == "qwen-local"


def test_tier_preset_applies_without_profiles(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        '[server]\nbase_url = "http://localhost:9/v1"\n'
        'model = "m"\ntier = "small"\n'
        'vram_gb = 8\n', encoding="utf-8")
    cfg = config_mod.load(root=tmp_path, explicit=p, use_env=False)
    assert cfg.max_steps == config_mod.PRESETS["small"]["max_steps"]
    assert cfg.active_tier == "small"
    assert "tier 'small' preset" in cfg.sources["max_steps"]


def test_profile_tier_preset_never_clobbers_explicit_settings(tmp_path,
                                                              monkeypatch):
    """BUG-1001: the top-level `tier` preset applies only to fields still at
    their built-in default, but the same preset reached through a profile
    overwrote EVERYTHING -- an explicit `max_steps = 15` in the project's
    .pedacito.toml was silently squashed to the tier's 0, and the source line
    said 'tier preset' so the user could not even see which layer lied. Keys
    the profile itself spells out still win (it is a higher layer); only
    preset-derived keys must yield to an explicit file value."""
    user = tmp_path / "user.toml"
    user.write_text(
        'default_profile = "mymodel"\n\n'
        '[profiles.mymodel]\n'
        'base_url = "http://localhost:1234/v1"\n'
        'model = "qwen3-8b-thing"\nvram_gb = 12\n', encoding="utf-8")
    monkeypatch.setattr(config_mod, "USER_CONFIG", user)
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".pedacito.toml").write_text(
        "max_steps = 15\nrepair_rounds = 4\n", encoding="utf-8")

    cfg = config_mod.load(root=proj, use_env=False, warn_budgets=False)
    assert cfg.active_tier == "small"          # tier still guessed, still reported
    # Explicit project values survive the preset...
    assert cfg.max_steps == 15
    assert cfg.sources["max_steps"].startswith("project config")
    assert cfg.repair_rounds == 4
    # ...and fields left at their default still follow the preset.
    assert cfg.max_tokens_answer == config_mod.PRESETS["small"]["max_tokens_answer"]
    assert "tier preset" in cfg.sources["max_tokens_answer"]


def test_bad_tier_fails_loudly(tmp_path):
    p = tmp_path / "bad.toml"
    p.write_text('tier = "huge"\n', encoding="utf-8")
    with pytest.raises(config_mod.ConfigError):
        config_mod.load(root=tmp_path, explicit=p, use_env=False)


def test_default_profile_missing_gives_setup_hint(tmp_path, monkeypatch):
    fake = tmp_path / "user.toml"
    fake.write_text('default_profile = "gpu"\n', encoding="utf-8")
    monkeypatch.setattr(config_mod, "USER_CONFIG", fake)
    with pytest.raises(config_mod.ConfigError) as e:
        config_mod.load(root=tmp_path, use_env=False)
    assert "--setup" in str(e.value)


def test_missing_profile_error_names_the_configs_read(tmp_path, monkeypatch):
    """The reported confusion: XDG_CONFIG_HOME pointed at another directory,
    pedacito read a different config than the user edited, and the error just
    said "(none defined)" -- with no clue which files it had opened."""
    fake = tmp_path / "user.toml"
    fake.write_text('[profiles.gpu]\nmodel = "m"\n', encoding="utf-8")
    monkeypatch.setattr(config_mod, "USER_CONFIG", fake)
    with pytest.raises(config_mod.ConfigError) as e:
        config_mod.load(root=tmp_path, profile="qwen", use_env=False)
    msg = str(e.value)
    assert "Looked in:" in msg
    assert str(fake) in msg        # the file that WAS read
    assert "gpu" in msg            # and the profile it does define


def test_discover_servers_and_interactive_setup_exist():
    assert callable(config_mod.discover_servers)
    assert callable(config_mod.interactive_setup)


# --------------------------------------------------------------------- edits
RENAME_REPLY = """\
Renaming the module:

--- FILE: new_name.py
<<<<<<< SEARCH
=======
print("hi")
>>>>>>> REPLACE

--- FILE: old_name.py
<<<<<<< SEARCH
print("hi")
=======
>>>>>>> REPLACE
"""


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_parse_edits_roundtrip():
    blocks = edits.parse_edits(RENAME_REPLY)
    assert [b.file for b in blocks] == ["new_name.py", "old_name.py"]
    assert blocks[0].search == "" and "hi" in blocks[0].replace
    assert "hi" in blocks[1].search and blocks[1].replace.strip() == ""


def test_parse_edits_keeps_equals_banner_in_search():
    """A SEARCH that begins with a `/* ====...` comment banner must survive
    parsing intact. The separator matcher used to match the '=' run inside the
    banner, truncating the SEARCH to `/* ` (which then matched every comment
    opener -- the 'search block appears N times' failure on JS renames)."""
    reply = (
        "--- FILE: sentences.js\n"
        "<<<<<<< SEARCH\n"
        "/* =========================================================\n"
        "   sentences.js — Banco de oraciones\n"
        "=======\n"
        ">>>>>>> REPLACE\n"
    )
    blocks = edits.parse_edits(reply)
    assert len(blocks) == 1
    assert blocks[0].replace == ""
    assert blocks[0].search.startswith("/* =="), repr(blocks[0].search)
    assert "Banco de oraciones" in blocks[0].search



def test_rename_pair_applies(tmp_path):
    """The exact regression behind 'nothing to review' on rename tasks:
    deleting the source file's full content (EOF block without trailing
    newline in SEARCH) must pair with the create block. The protocol moves
    the source's REAL bytes into the new path and removes the old path, so
    the source contributes no Result of its own -- asserting on disk state
    is the honest check."""
    _write(tmp_path / "old_name.py", 'print("hi")')     # no trailing \n!
    blocks = edits.parse_edits(RENAME_REPLY)
    results = edits.apply_edits(tmp_path, blocks, backup=False, dry_run=True)
    by_file = {r.file: r for r in results}
    assert by_file["new_name.py"].ok, by_file["new_name.py"].message
    assert by_file["new_name.py"].renames_from == ("old_name.py",), \
        "rename pairing dropped -- this is the 'nothing to review' bug"
    # And for real this time: the move happens, old path is removed.
    results = edits.apply_edits(tmp_path, blocks, backup=False, dry_run=False)
    assert all(r.ok for r in results), [r.message for r in results]
    assert (tmp_path / "new_name.py").is_file()
    assert not (tmp_path / "old_name.py").exists()
    assert 'print("hi")' in (tmp_path / "new_name.py").read_text(encoding="utf-8")


def test_rename_pairs_by_name_affinity_not_alphabet(tmp_path):
    """With several same-directory candidates the alphabetical first is not
    necessarily the intended target: x.py must move to b_x.py (name
    affinity), not to a.py just because 'a' sorts first. Pass 1 used
    min(cand), silently moving the real bytes into the wrong file."""
    _write(tmp_path / "x.py", "print('real content')\n")
    reply = (
        "--- FILE: a.py\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "print('unrelated module')\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: b_x.py\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "# moved from x.py\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: x.py\n"
        "<<<<<<< SEARCH\n"
        "print('real content')\n"
        "=======\n"
        ">>>>>>> REPLACE\n"
    )
    blocks = edits.parse_edits(reply)
    results = edits.apply_edits(tmp_path, blocks, backup=False, dry_run=True)
    by_file = {r.file: r for r in results}
    assert by_file["b_x.py"].renames_from == ("x.py",), \
        "pass-1 pairing must rank by name affinity, not alphabetically"
    results = edits.apply_edits(tmp_path, blocks, backup=False, dry_run=False)
    assert all(r.ok for r in results), [r.message for r in results]
    assert "real content" in (tmp_path / "b_x.py").read_text(encoding="utf-8")
    assert not (tmp_path / "x.py").exists()
    assert "real content" not in (tmp_path / "a.py").read_text(encoding="utf-8")


def test_rename_with_opening_lines_search(tmp_path):
    """The answer prompt tells the model to quote only the FIRST few lines of
    the old file in the clearing block, never the whole file. That opening-
    lines search must still pair with the create block and move the source's
    real bytes -- requiring a search that reaches end-of-file here made the
    documented protocol fail and left the old file half-cleared."""
    _write(tmp_path / "old_name.py", "line1\nline2\nline3\nline4\nline5\n")
    reply = (
        "--- FILE: new_name.py\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "moved from old_name.py\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: old_name.py\n"
        "<<<<<<< SEARCH\n"
        "line1\nline2\nline3\n"
        "=======\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    assert all(r.ok for r in results), [r.message for r in results]
    assert (tmp_path / "new_name.py").is_file()
    assert not (tmp_path / "old_name.py").exists()
    assert "line5" in (tmp_path / "new_name.py").read_text(encoding="utf-8")


def test_rename_with_midfile_clear_block(tmp_path):
    """Models anchor the clearing block on any UNIQUE text they read -- often
    a script tag or snippet in the middle of a file, not its first lines. That
    mid-file clear must still pair with the create block and move the whole
    source, rather than deleting just the snippet and leaving a stub."""
    _write(tmp_path / "index.html",
           "<html>\n<head><title>x</title></head>\n<body>\n"
           "<script src=\"sentences.js\"></script>\n"
           "<p>real body content</p>\n</body>\n</html>\n")
    reply = (
        "--- FILE: renamed.html\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "<!-- placeholder: moved from index.html -->\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: index.html\n"
        "<<<<<<< SEARCH\n"
        "<script src=\"sentences.js\"></script>\n"
        "=======\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    assert all(r.ok for r in results), [r.message for r in results]
    assert (tmp_path / "renamed.html").is_file()
    assert not (tmp_path / "index.html").exists()
    assert "real body content" in (tmp_path / "renamed.html").read_text(encoding="utf-8")


def test_rename_placeholder_already_a_comment(tmp_path):
    """A rename placeholder the model already wrote as a comment (`/* ... */`)
    must be kept verbatim, not wrapped in a second `/* ... */` -- the
    double-wrap produced `/* /* ... */ */`, a syntax error that aborted the
    whole JS rename."""
    _write(tmp_path / "sentences.js",
           "/* =========================================================\n"
           "   sentences.js — Banco de oraciones\n"
           "   ========================================================= */\n"
           "var s = ['uno'];\n")
    reply = (
        "--- FILE: subjuntivo-imperativo.js\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "/* placeholder — real contents are moved from sentences.js */\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: sentences.js\n"
        "<<<<<<< SEARCH\n"
        "/* =========================================================\n"
        "   sentences.js — Banco de oraciones\n"
        "=======\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    assert all(r.ok for r in results), [r.message for r in results]
    assert (tmp_path / "subjuntivo-imperativo.js").is_file()
    assert not (tmp_path / "sentences.js").exists()
    body = (tmp_path / "subjuntivo-imperativo.js").read_text(encoding="utf-8")
    assert "/* placeholder" in body
    assert "var s = ['uno'];" in body




def test_rename_into_graveyard_moves_full_content(tmp_path):
    """A dead-code move into a SUBDIRECTORY (the documented graveyard
    workflow) must pair even though the paths differ by a directory. The old
    basename-only pairing compared the whole relative path, so it rejected
    the pair and the harness wrote the placeholder stub while stripping the
    live file's header -- a copy-like half-move instead of a real rename."""
    source = ("\"\"\"Dead module.\"\"\"\n"
              "import math\n"
              "import os\n"
              "\n"
              "def helper():\n"
              "    return math.pi\n")
    _write(tmp_path / "dead.py", source)
    reply = (
        "--- FILE: graveyard/dead.py\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "# Moved from dead.py (dead code)\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: dead.py\n"
        "<<<<<<< SEARCH\n"
        "\"\"\"Dead module.\"\"\"\n"
        "import math\n"
        "import os\n"
        "=======\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    by_file = {r.file: r for r in results}
    assert by_file["graveyard/dead.py"].renames_from == ("dead.py",), \
        [r.message for r in results]
    assert not (tmp_path / "dead.py").exists(), \
        "source was not removed -- this is the copy-instead-of-move bug"
    body = (tmp_path / "graveyard/dead.py").read_text(encoding="utf-8")
    assert "# Moved from dead.py" in body
    assert "def helper():" in body and "return math.pi" in body


def test_rename_nested_source_into_graveyard(tmp_path):
    """Moving game/enemies.py to graveyard/game/enemies.py must keep the
    surviving relative path as the pairing signal."""
    _write(tmp_path / "game" / "enemies.py", "class Enemy:\n    hp = 1\n")
    reply = (
        "--- FILE: graveyard/game/enemies.py\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "# Moved from game/enemies.py (dead code)\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: game/enemies.py\n"
        "<<<<<<< SEARCH\n"
        "class Enemy:\n"
        "=======\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    by_file = {r.file: r for r in results}
    assert by_file["graveyard/game/enemies.py"].renames_from == \
        ("game/enemies.py",), [r.message for r in results]
    assert not (tmp_path / "game" / "enemies.py").exists()
    assert "class Enemy:" in (tmp_path / "graveyard/game/enemies.py").read_text(encoding="utf-8")


def test_orphan_placeholder_never_truncates_the_live_source(tmp_path):
    """When a placeholder creation cannot be paired (an ambiguous basename
    move into an arbitrary folder), the clearing block for the old file must
    be refused too. Applying it alone stripped the first lines off the live
    file while the stub was written -- silent data loss."""
    original = "line1\nline2\nline3\nline4\nline5\n"
    _write(tmp_path / "notes.md", original)
    reply = (
        "--- FILE: docs/notes.md\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "# archived\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: notes.md\n"
        "<<<<<<< SEARCH\n"
        "line1\nline2\nline3\n"
        "=======\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    assert results and not any(r.ok for r in results), \
        [r.message for r in results]
    assert (tmp_path / "notes.md").read_text(encoding="utf-8") == original
    assert not (tmp_path / "docs" / "notes.md").exists()


def test_review_write_deletes_rename_source(tmp_path):
    """The review sign-off path must delete a rename's source file, not write
    an empty file over it. Writing '' first clobbered the source's bytes so
    the removal loop's sha check refused, leaving an empty old_name.py next
    to the renamed copy."""
    from pedacito import review
    _write(tmp_path / "old_name.py", "print('hi')\n")
    reply = (
        "--- FILE: new_name.py\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "moved from old_name.py\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: old_name.py\n"
        "<<<<<<< SEARCH\n"
        "print('hi')\n"
        "=======\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=True)
    diffs = review.diffs_from_results(results, root=tmp_path)
    backup_dir = tmp_path / "bak"
    backup_dir.mkdir()
    ok, detail = review.write_files(tmp_path, diffs, backup_dir)
    assert ok, detail
    assert (tmp_path / "new_name.py").is_file()
    assert not (tmp_path / "old_name.py").exists(), \
        "rename source left behind as an empty file: " + detail


def test_search_block_matches_at_eof_with_newline_tail(tmp_path):
    _write(tmp_path / "a.py", "x = 1\n")
    reply = ('--- FILE: a.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n'
             '>>>>>>> REPLACE\n')
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    assert results[0].ok, results[0].message
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 2\n"


def test_empty_search_overwrites_existing_file(tmp_path):
    """An EMPTY-SEARCH block against an existing file is a whole-file replace
    (the 'implement a stub' convention), not a failed anchor: there is nothing
    to match, so the file is replaced outright. This is what --complex's
    stub-implementing tasks rely on instead of reproducing the stub byte-for-byte."""
    _write(tmp_path / "assets.py",
           '"""doc"""\n\n\ndef foo():\n    raise NotImplementedError\n')
    reply = (
        "--- FILE: assets.py\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        '"""doc"""\n\n\ndef foo():\n    return 42\n'
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False,
                                allow_whole_file=True)
    assert results[0].ok, results[0].message
    assert "return 42" in (tmp_path / "assets.py").read_text(encoding="utf-8")
    assert "raise NotImplementedError" not in (tmp_path / "assets.py").read_text(encoding="utf-8")


def test_multiple_blocks_same_file_apply_sequentially(tmp_path):
    """The answer protocol tells the model to "use several blocks rather than
    one large one", so a reply with two or more edit blocks for ONE existing
    file is the normal case. merge_duplicate_files used to concatenate their
    SEARCH bodies into a single needle that appears nowhere in the file, so
    the whole group died as "block 1: search block not found" no matter how
    well each block anchored on its own -- in `auto`, that failed task then
    stopped the entire run with most of the plan still unchecked. Each block
    must instead apply in order against the text the previous one produced,
    landing as ONE cumulative Result for the file."""
    _write(tmp_path / "m.py", "import os\n\nx = 1\n\ny = 2\n")
    reply = (
        "--- FILE: m.py\n"
        "<<<<<<< SEARCH\nimport os\n=======\nimport math\nimport os\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: m.py\n"
        "<<<<<<< SEARCH\nx = 1\n=======\nx = 10\n>>>>>>> REPLACE\n\n"
        "--- FILE: m.py\n"
        "<<<<<<< SEARCH\ny = 2\n=======\ny = 20\n>>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    assert len(results) == 1, [r.message for r in results]
    assert results[0].ok, results[0].message
    assert "3 block(s)" in results[0].message
    body = (tmp_path / "m.py").read_text(encoding="utf-8")
    assert "import math" in body
    assert "x = 10" in body and "y = 20" in body


def test_later_block_anchors_on_earlier_replacement(tmp_path):
    """Sequential application means a later block can SEARCH text that only
    exists because an earlier block for the same file wrote it."""
    _write(tmp_path / "s.py", "value = 1\n")
    reply = (
        "--- FILE: s.py\n<<<<<<< SEARCH\nvalue = 1\n=======\n"
        "value = 2\nfinal = True\n>>>>>>> REPLACE\n\n"
        "--- FILE: s.py\n<<<<<<< SEARCH\nfinal = True\n=======\n"
        "final = False\n>>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    assert len(results) == 1
    assert results[0].ok, results[0].message
    assert (tmp_path / "s.py").read_text(encoding="utf-8") == "value = 2\nfinal = False\n"


def test_multiblock_dry_run_yields_one_cumulative_result(tmp_path):
    """The review flow depends on one Result per path: its diff must show the
    cumulative change (original -> final), not just the last block's."""
    _write(tmp_path / "d.py", "a = 1\nb = 2\n")
    reply = (
        "--- FILE: d.py\n<<<<<<< SEARCH\na = 1\n=======\na = 10\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: d.py\n<<<<<<< SEARCH\nb = 2\n=======\nb = 20\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=True)
    assert len(results) == 1
    assert results[0].ok, results[0].message
    assert results[0].before == "a = 1\nb = 2\n"
    assert results[0].after == "a = 10\nb = 20\n"
    assert "+a = 10" in results[0].diff and "+b = 20" in results[0].diff


def test_chunked_creation_still_concatenates_parts(tmp_path):
    """Several empty-SEARCH blocks for one NEW file are successive parts of
    that file (the behaviour the old merge existed for): their REPLACE bodies
    must still be concatenated in reply order, with no stray leading blank
    line from the join."""
    reply = (
        "--- FILE: new.py\n<<<<<<< SEARCH\n=======\nimport os\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: new.py\n<<<<<<< SEARCH\n=======\n\nx = 1\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    assert len(results) == 1
    assert results[0].ok, results[0].message
    assert (tmp_path / "new.py").read_text(encoding="utf-8") == "import os\n\nx = 1\n"


def test_empty_search_in_mixed_group_replaces_whole_file(tmp_path):
    """An empty SEARCH means "replace the whole file" (the stub protocol). A
    group of nothing but those goes through the overwrite branch; one mixed
    in with real edit blocks must reset the text at its position in the
    sequence instead of failing as an unlocatable search."""
    _write(tmp_path / "stub.py", "def f():\n    raise NotImplementedError\n")
    reply = (
        "--- FILE: stub.py\n<<<<<<< SEARCH\n=======\ndef f():\n    return 1\n"
        "\n\ng = 2\n>>>>>>> REPLACE\n\n"
        "--- FILE: stub.py\n<<<<<<< SEARCH\ng = 2\n=======\ng = 3\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    assert len(results) == 1
    assert results[0].ok, results[0].message
    assert (tmp_path / "stub.py").read_text(encoding="utf-8") == "def f():\n    return 1\n\n\ng = 3\n"


def test_edit_of_already_broken_file_applies_with_warning(tmp_path):
    """A file that does not parse BEFORE the edit (a stub written in the wrong
    language, a half-finished chunked write) can never be healed under the old
    "an edit must produce parsing text" rule: every incremental fix
    "produces" a file that still does not parse and was refused, locking the
    file in its broken state forever. Such edits are written with a loud
    warning instead. Clean files keep the full refusal, and a broken
    CREATION is still aborted -- new files have no excuse."""
    _write(tmp_path / "broken.py", "def f(:\n    pass\n")
    reply = ("--- FILE: broken.py\n<<<<<<< SEARCH\ndef f(:\n=======\n"
             "def f(::\n>>>>>>> REPLACE\n")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    assert results[0].ok, results[0].message
    assert "WARNING" in results[0].message
    assert "does not parse" in results[0].message
    assert (tmp_path / "broken.py").read_text(encoding="utf-8") == "def f(::\n    pass\n"

    # A CLEAN file broken by the edit is still refused and left untouched.
    _write(tmp_path / "clean.py", "x = 1\n")
    reply = ("--- FILE: clean.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = (\n"
             ">>>>>>> REPLACE\n")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    assert not results[0].ok
    assert "not written" in results[0].message
    assert (tmp_path / "clean.py").read_text(encoding="utf-8") == "x = 1\n"

    # A creation that does not parse is still aborted outright.
    reply = ("--- FILE: new.py\n<<<<<<< SEARCH\n=======\ndef f(:\n"
             ">>>>>>> REPLACE\n")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=False)
    assert not results[0].ok
    assert "creation aborted" in results[0].message
    assert not (tmp_path / "new.py").exists()


def test_unanchored_block_message_offers_empty_search_path(tmp_path):
    """The "search block not found" message is echoed verbatim to the model
    in the repair round, and the dominant real-world cause is a botched
    WHOLE-FILE rewrite (implementing a stub the model quoted from memory or
    translated into another language). The message itself must point at the
    supported escape hatch: an empty SEARCH replaces the entire file."""
    _write(tmp_path / "a.py", "x = 1\n")
    reply = ("--- FILE: a.py\n<<<<<<< SEARCH\ny = 999\n=======\nx = 2\n"
             ">>>>>>> REPLACE\n")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, dry_run=True)
    assert not results[0].ok
    assert "search block not found" in results[0].message
    assert "EMPTY SEARCH" in results[0].message


def test_apply_continues_when_model_defers(tmp_path):
    """A model that cleanly finishes with "the rest follows in the next turn"
    (rather than truncating) must trigger a follow-up turn -- otherwise a
    multi-file task stops at its first batch, 'only half the request was
    addressed'. The completion loop re-prompts and applies the remaining work
    until the model answers NOTHING MORE."""
    from pedacito import index as index_mod
    _write(tmp_path / "old.js", "var a = 1;\nvar b = 2;\n")
    idx = index_mod.Index(tmp_path, [])

    class StubClient:
        stream_truncated = False
        def __init__(self):
            self.prompts = []
        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            self.prompts.append(messages[-1]["content"])
            return "NOTHING MORE"

    client = StubClient()
    agent = Agent(idx, client, config_mod.Config())
    reply = (
        "--- FILE: new.js\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "// placeholder\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: old.js\n"
        "<<<<<<< SEARCH\n"
        "var a = 1;\n"
        "=======\n"
        ">>>>>>> REPLACE\n\n"
        "The HTML renames will follow in the next turn.\n"
    )
    results, _ = agent.apply(reply, dry_run=False,
                             task="rename old.js to new.js", gathered="")
    assert all(r.ok for r in results), [r.message for r in results]
    assert (tmp_path / "new.js").is_file()
    assert not (tmp_path / "old.js").exists()
    assert client.prompts, "deferral did not trigger a follow-up turn"
    assert "EDITS ALREADY DELIVERED" in client.prompts[0]


def test_completion_loop_has_no_default_round_cap(tmp_path):
    """Deferred work used to stop after six turns regardless of progress.
    With the default (0 = no cap) a model that keeps delivering blocks must
    be allowed to finish; only NOTHING MORE / no blocks / the token-derived
    budget ends the loop."""
    from pedacito import index as index_mod
    _write(tmp_path / "a.py", "x = 1\n")
    idx = index_mod.Index(tmp_path, [])

    class StubClient:
        stream_truncated = False

        def __init__(self):
            self.n = 0

        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            self.n += 1
            if self.n > 7:
                return "NOTHING MORE"
            return (f"--- FILE: f{self.n}.py\n<<<<<<< SEARCH\n=======\n"
                    f"x = {self.n}\n>>>>>>> REPLACE\n\n"
                    "More follows in the next turn.")

    client = StubClient()
    agent = Agent(idx, client, config_mod.Config())
    first = ("--- FILE: first.py\n<<<<<<< SEARCH\n=======\nx = 0\n"
             ">>>>>>> REPLACE\n\nMore follows in the next turn.")
    results, _ = agent.apply(first, dry_run=False, task="build files")
    assert all(r.ok for r in results), [r.message for r in results]
    assert client.n == 8, f"stopped after {client.n} completion turns"
    assert (tmp_path / "f7.py").is_file()


def test_apply_reasks_when_truncated_before_any_block(tmp_path):
    """A streamed reply cut off before completing even ONE block used to be
    trimmed to nothing and silently fail ('no edit blocks in the reply').
    It must instead re-ask the model for the file, so a whole-file write that
    overflowed the output limit is recovered rather than dropped."""
    from pedacito import index as index_mod
    _write(tmp_path / "a.py", '"""doc"""\n\n\ndef foo():\n    raise NotImplementedError\n')
    idx = index_mod.Index(tmp_path, [])

    class StubClient:
        stream_truncated = True          # the first reply is cut off
        def __init__(self):
            self.prompts = []
        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            self.prompts.append(messages[-1]["content"])
            self.stream_truncated = False      # the re-ask completes cleanly
            return (
                "--- FILE: a.py\n"
                "<<<<<<< SEARCH\n"
                "=======\n"
                '"""doc"""\n\n\ndef foo():\n    return 42\n'
                ">>>>>>> REPLACE\n"
            )

    client = StubClient()
    agent = Agent(idx, client, config_mod.Config())
    reply = ('--- FILE: a.py\n<<<<<<< SEARCH\n=======\n"""doc"""\n\n\n'
             'def foo():\n    return 4')          # truncated: no closing REPLACE
    results, _ = agent.apply(reply, dry_run=False,
                             task="implement a.py", gathered="")
    assert all(r.ok for r in results), [r.message for r in results]
    assert "return 42" in (tmp_path / "a.py").read_text(encoding="utf-8")
    assert client.prompts, "a cut-off reply with no complete block must re-ask"
    assert "CUT OFF" in client.prompts[0]


def test_repair_prompt_offers_whole_file_rewrite(tmp_path):
    """A locate miss on an existing file is very often a botched whole-file
    rewrite: the model implementing a stub quoted the old contents from
    memory -- or translated them into the language the file SHOULD be in --
    so no exact or fuzzy anchor survives. The base repair instruction ("copy
    the SEARCH text exactly") then steers it straight back into the same
    wall and a small model answers with prose. The repair prompt must offer
    the empty-SEARCH overwrite path whenever a block could not be anchored."""
    from pedacito import index as index_mod
    _write(tmp_path / "stub.js", "class A:\n    def run(self):\n        pass\n")
    idx = index_mod.Index(tmp_path, [])

    class StubClient:
        stream_truncated = False
        def __init__(self):
            self.prompts = []
        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            self.prompts.append("\n".join(m["content"] for m in messages))
            return "I cannot anchor that block."     # prose: repair gives up

    client = StubClient()
    agent = Agent(idx, client, config_mod.Config())
    reply = ("--- FILE: stub.js\n<<<<<<< SEARCH\nclass A {\n    run() {}\n"
             "}\n=======\nclass A {\n    run() { return 1; }\n}\n"
             ">>>>>>> REPLACE\n")
    results, _ = agent.apply(reply, dry_run=False,
                             task="implement stub.js", gathered="")
    assert not results[0].ok
    assert client.prompts, "no repair round happened"
    prompt = client.prompts[0]
    assert "WHOLE-FILE REWRITE" in prompt
    assert "EMPTY SEARCH" in prompt
    # The base instruction must defer to the notes instead of contradicting
    # them ("do not rewrite whole files" used to cancel the hint out).
    assert "Except where a note above says otherwise" in prompt


def test_truncated_repair_reply_gets_one_reask(tmp_path):
    """A repair reply cut off before its first block closes is a token-limit
    casualty, not a refusal: unlike the prose case (where re-sending cannot
    plausibly end differently), one smaller re-ask plausibly lands -- the
    empty-SEARCH whole-file form needs no re-quoting of the old text. apply()
    must tell the two apart: re-ask on truncation, stop on prose."""
    from pedacito import index as index_mod
    _write(tmp_path / "stub.js", "class A {\n    run() {}\n}\n")
    idx = index_mod.Index(tmp_path, [])

    class StubClient:
        def __init__(self):
            self.prompts = []
            self.stream_truncated = False
        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            self.prompts.append("\n".join(m["content"] for m in messages))
            if len(self.prompts) == 1:
                # First repair reply: cut off mid-block, before any REPLACE.
                self.stream_truncated = True
                return ("--- FILE: stub.js\n<<<<<<< SEARCH\n=======\n"
                        "class A {\n    run() { return 4")
            self.stream_truncated = False
            return ("--- FILE: stub.js\n<<<<<<< SEARCH\n=======\n"
                    "class A {\n    run() { return 42; }\n}\n"
                    ">>>>>>> REPLACE\n")

    client = StubClient()
    agent = Agent(idx, client, config_mod.Config())
    reply = ("--- FILE: stub.js\n<<<<<<< SEARCH\nclass Missing {\n"
             "=======\nclass A {\n    run() { return 1; }\n}\n"
             ">>>>>>> REPLACE\n")
    results, _ = agent.apply(reply, dry_run=False,
                             task="implement stub.js", gathered="")
    assert len(client.prompts) == 2, "truncated repair did not trigger a re-ask"
    assert "CUT OFF" in client.prompts[1]
    assert any(r.ok for r in results), [r.message for r in results]
    assert "return 42" in (tmp_path / "stub.js").read_text(encoding="utf-8")


def test_repair_prose_give_up_is_announced(tmp_path, capsys):
    """When a failing check sends the model a repair re-ask and the model
    answers in prose (no blocks), `_repair_from_findings` returns '' and the
    caller's loop stops -- but a run whose check still fails must not go
    quiet: the post-edit tests loop would otherwise end with the suite red
    and no line saying the fix attempt gave up."""
    from pedacito import index as index_mod, verify as verify_mod
    _write(tmp_path / "stub.js", "class A {\n    run() {}\n}\n")
    idx = index_mod.Index(tmp_path, [])

    class StubClient:
        stream_truncated = False
        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            return "I cannot fix this block."     # prose: repair gives up

    agent = Agent(idx, StubClient(), config_mod.Config())
    finding = verify_mod.Finding("tests", "error", "",
                                 "after your edits these tests fail")
    reply = ("--- FILE: stub.js\n<<<<<<< SEARCH\n=======\n"
             "class A {\n    run() {}\n}\n>>>>>>> REPLACE\n")
    assert agent._repair_from_findings("fix stub", reply, [finding], []) == ""
    err = capsys.readouterr().err
    assert "no usable fix" in err
    assert "failing checks remain" in err


def test_repair_for_failing_tests_carries_the_value_bound_rules(tmp_path):
    """P6: a repair round triggered by failing impacted tests carries the
    value-bound rules even when the task text never says "test" ("fix the
    cart total") -- the classic move there is weakening the red assertion
    instead of fixing the code."""
    from pedacito import index as index_mod, verify as verify_mod
    _write(tmp_path / "stub.js", "class A {}\n")
    idx = index_mod.Index(tmp_path, [])

    class StubClient:
        stream_truncated = False

        def __init__(self):
            self.systems = []

        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            self.systems.append(messages[0]["content"])
            return "no fix"          # prose: the repair gives up

    client = StubClient()
    agent = Agent(idx, client, config_mod.Config())
    finding = verify_mod.Finding("tests", "error", "",
                                 "after your edits these tests fail")
    agent._repair_from_findings("make the cart total right", "", [finding], [])
    assert "Rules for tests" in client.systems[-1]
    assert "weaken or delete an assertion" in client.systems[-1]
    # a non-tests finding (a lint placeholder, say) adds nothing
    other = verify_mod.Finding("placeholder", "error", "stub.js", "TODO left")
    agent._repair_from_findings("make the cart total right", "", [other], [])
    assert "Rules for tests" not in client.systems[-1]


def test_repair_llm_error_is_announced(tmp_path, capsys):
    """Same for a repair re-ask the server refuses outright: the exception
    is swallowed by design (a failed fix round must not kill the task), so
    at least the give-up must be visible."""
    from pedacito import index as index_mod, verify as verify_mod
    _write(tmp_path / "stub.js", "class A {\n    run() {}\n}\n")
    idx = index_mod.Index(tmp_path, [])

    class FailingClient:
        stream_truncated = False
        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            raise LLMError("server exploded")

    agent = Agent(idx, FailingClient(), config_mod.Config())
    finding = verify_mod.Finding("tests", "error", "",
                                 "after your edits these tests fail")
    reply = ("--- FILE: stub.js\n<<<<<<< SEARCH\n=======\n"
             "class A {\n    run() {}\n}\n>>>>>>> REPLACE\n")
    assert agent._repair_from_findings("fix stub", reply, [finding], []) == ""
    err = capsys.readouterr().err
    assert "re-ask failed (LLMError)" in err


def test_window_rewrite_guard(tmp_path):
    """A `write` lookup step only carries what the model has SEEN. In the
    field a model read 40 lines of a 488-line file, then `write`d back that
    window minus one line -- and the tool happily truncated the real file to
    a torso. The guard refuses the signature: big shrink (>2x) whose content
    is every line a verbatim, in-order copy of the original. A genuine
    rewrite (new wording) still goes through, a full re-quote that deletes
    one line is not a >2x shrink and stays legal, shrinking below the
    60-line floor is everyday work, and a refused write leaves the file
    untouched."""
    import pathlib
    from pedacito import tools as tools_mod

    class FakeIndex:
        root = pathlib.Path(tmp_path)
        files = []
        def resolve_file(self, f):
            return None

    cfg = config_mod.Config()
    cfg.allow_write = True
    idx = FakeIndex()
    lines = [f"const item_{i} = {i};" for i in range(200)]
    assert tools_mod.tool_write(idx, cfg, "big.js",
                                "\n".join(lines)).startswith("CREATED")

    # Middle-window verbatim excerpt, 40 of 200 lines: refused, file intact.
    excerpt = "\n".join(lines[80:120])
    obs = tools_mod.tool_write(idx, cfg, "big.js", excerpt)
    assert obs.startswith("ERROR"), obs
    assert "PARTIAL read" in obs or "lost fragment" in obs
    assert len((tmp_path / "big.js").read_text(encoding="utf-8").splitlines()) == 200, \
        "refused overwrite must not touch the file"

    # Re-quoting the whole file minus one line: not a >2x shrink, allowed.
    almost = "\n".join(lines[:17] + lines[18:])
    assert tools_mod.tool_write(idx, cfg, "big.js",
                                almost).startswith("WROTE")

    # Genuine rewrite with invented content (shorter): allowed.
    fresh = "\n".join(f"short_{i}" for i in range(30))
    assert "WROTE big.js (30 lines)" in tools_mod.tool_write(
        idx, cfg, "big.js", fresh)

    # A small file's verbatim shrink that drops its tail is still a lost
    # fragment: test_1a's 7-line README was written back as its 2-line
    # Changelog tail. A genuine rewrite with invented content is allowed.
    small_lines = lines[:7]
    assert tools_mod.tool_write(idx, cfg, "small.js",
                                "\n".join(small_lines)).startswith("CREATED")
    obs = tools_mod.tool_write(idx, cfg, "small.js",
                               "\n".join(small_lines[:3]))
    assert obs.startswith("ERROR"), obs
    assert "lost" in obs.lower() or "fragment" in obs.lower()
    assert (tmp_path / "small.js").read_text(encoding="utf-8") == \
        "\n".join(small_lines) + "\n"
    assert tools_mod.tool_write(
        idx, cfg, "small.js",
        "brand_new_a()\nbrand_new_b()\nbrand_new_c()").startswith("WROTE")


def test_write_guard_refuses_lost_head_fragment(tmp_path):
    """deepclitest incident: a model read a 42-line module, then `write`d a
    9-line fragment made of the file's tail plus new code. Every line was not
    a verbatim copy (the new helper was invented), so the older every-line
    guard missed it and the file was destroyed. A shrinking overwrite that
    reuses original lines but drops the first or last one must be refused,
    while a genuine rewrite with invented content still goes through."""
    import pathlib
    from pedacito import tools as tools_mod

    class FakeIndex:
        root = pathlib.Path(tmp_path)
        files = []
        def resolve_file(self, f):
            return None

    cfg = config_mod.Config()
    cfg.allow_write = True
    idx = FakeIndex()
    python_lines = [
        '"""Report command."""',
        "import json",
        "import sys",
        "",
    ] + [f"def helper_{i}(): return {i}" for i in range(12)] + [
        "def cmd_report(args):",
        "    return 0",
    ]
    original = "\n".join(python_lines) + "\n"
    (tmp_path / "reporting.py").write_text(original, encoding="utf-8")
    fragment = "\n".join([
        "    return 0",
        "",
        "def format_seconds(value)",
        "    return f\"{value}s\"",
        "",
    ])
    obs = tools_mod.tool_write(idx, cfg, "reporting.py", fragment)
    assert obs.startswith("ERROR"), obs
    assert "lost fragment" in obs or "beginning or end" in obs
    assert (tmp_path / "reporting.py").read_text(encoding="utf-8") == original, \
        "refused fragment overwrite must not touch the file"

    # A genuine rewrite that copies no original line is still allowed.
    fresh = "\n".join(f"def brand_new_{i}(): return {i}" for i in range(4))
    assert tools_mod.tool_write(idx, cfg, "reporting.py",
                                fresh).startswith("WROTE")


def test_write_guard_refuses_chunked_tail_loss(tmp_path):
    """test_1a O7: a 182-line module was written back as its first 120 lines
    (the model planned a chunked write and forgot the appends). The file
    still parsed and had not shrunk by more than half, so both older guards
    passed -- but checkLanding/calculateScore/isGameOver/restart were gone.
    Copied text that drops top-level definitions is now refused."""
    import pathlib
    from pedacito import tools as tools_mod

    class FakeIndex:
        root = pathlib.Path(tmp_path)
        files = []
        def resolve_file(self, f):
            return None

    cfg = config_mod.Config()
    cfg.allow_write = True
    idx = FakeIndex()
    lines = [f"def helper_{i}(): return {i}" for i in range(40)]
    original = "\n".join(lines) + "\n"
    (tmp_path / "core.py").write_text(original, encoding="utf-8")

    # First 25 of 40 lines: not a tiny fragment, not a >half shrink.
    chunk = "\n".join(lines[:25])
    obs = tools_mod.tool_write(idx, cfg, "core.py", chunk)
    assert obs.startswith("ERROR"), obs
    assert "lost fragment" in obs or "drops top-level" in obs
    assert (tmp_path / "core.py").read_text(encoding="utf-8") == original

    # A genuine rewrite with invented content still applies.
    fresh = "\n".join(f"def brand_new_{i}(): return {i}" for i in range(12))
    assert tools_mod.tool_write(idx, cfg, "core.py",
                                fresh).startswith("WROTE")


def test_write_refuses_tiny_fragment_and_invalid_syntax(tmp_path):
    """Two more destruction shapes from the deepclitest probe: a 2-line
    fragment written over a 42-line module, and a full-size overwrite whose
    Python does not parse. Both are refused and the original file survives;
    a recovery write over an already-broken file is still allowed."""
    import pathlib
    from pedacito import tools as tools_mod

    class FakeIndex:
        root = pathlib.Path(tmp_path)
        files = []
        def resolve_file(self, f):
            return None

    cfg = config_mod.Config()
    cfg.allow_write = True
    idx = FakeIndex()
    original = "\n".join(
        ['"""Module doc."""', "import json"]
        + [f"def helper_{i}(): return {i}" for i in range(20)]
        + ["def cmd_report(args):", "    return 0"]
    ) + "\n"
    (tmp_path / "reporting.py").write_text(original, encoding="utf-8")

    # 2-line fragment (also invalid syntax) -> refused, file intact.
    obs = tools_mod.tool_write(
        idx, cfg, "reporting.py",
        'def format_seconds(value)\n    return f"{value}s"')
    assert obs.startswith("ERROR"), obs
    assert (tmp_path / "reporting.py").read_text(encoding="utf-8") == original

    # Full-size rewrite with a syntax error -> refused by the syntax gate.
    big_broken = "\n".join(f"def brand_new_{i}(:" for i in range(20))
    obs = tools_mod.tool_write(idx, cfg, "reporting.py", big_broken)
    assert obs.startswith("ERROR"), obs
    assert "syntax" in obs.lower()
    assert (tmp_path / "reporting.py").read_text(encoding="utf-8") == original

    # A broken file may still be repaired by a write.
    (tmp_path / "reporting.py").write_text("def broken(:\n", encoding="utf-8")
    assert tools_mod.tool_write(
        idx, cfg, "reporting.py",
        "\n".join(f"def fixed_{i}(): return {i}" for i in range(12))
    ).startswith("WROTE")


def test_empty_search_overwrite_gets_the_write_guard(tmp_path):
    """An answer-phase empty-SEARCH whole-file replacement is the twin of the
    `write` action and must refuse the same fragment shapes; the guard used to
    live only in the tool, so a window re-quote from a partial read could
    erase everything outside the quoted window through the edit path."""
    original = "\n".join(f"def helper_{i}(): return {i}"
                         for i in range(40)) + "\n"
    (tmp_path / "mod.py").write_text(original, encoding="utf-8")

    # A verbatim 10-line window over a 40-line file: refused, file untouched.
    window = "\n".join(f"def helper_{i}(): return {i}" for i in range(10, 20))
    reply = ("--- FILE: mod.py\n<<<<<<< SEARCH\n=======\n"
             + window + "\n>>>>>>> REPLACE\n")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, allow_whole_file=True)
    assert len(results) == 1 and not results[0].ok
    assert ("PARTIAL read" in results[0].message
            or "lost fragment" in results[0].message)
    assert (tmp_path / "mod.py").read_text(encoding="utf-8") == original

    # The same guard covers an empty-SEARCH block mixed with a real edit.
    reply = ("--- FILE: mod.py\n<<<<<<< SEARCH\ndef helper_0(): return 0\n"
             "=======\ndef helper_0(): return 100\n>>>>>>> REPLACE\n"
             "--- FILE: mod.py\n<<<<<<< SEARCH\n=======\n"
             + window + "\n>>>>>>> REPLACE\n")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, allow_whole_file=True)
    assert any(not r.ok for r in results)
    assert (tmp_path / "mod.py").read_text(encoding="utf-8") == original

    # A genuine whole-file rewrite (invented content) still applies.
    fresh = "\n".join(f"def brand_new_{i}(): return {i}" for i in range(12))
    reply = ("--- FILE: mod.py\n<<<<<<< SEARCH\n=======\n"
             + fresh + "\n>>>>>>> REPLACE\n")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False, allow_whole_file=True)
    assert len(results) == 1 and results[0].ok
    assert (tmp_path / "mod.py").read_text(encoding="utf-8").startswith("def brand_new_0")


def test_single_line_reapply_after_earlier_landed_block(tmp_path):
    """test_1a P3: a gather `write` landed a two-block reply, then the answer
    phase re-sent both blocks. Block 1 was recognised as already applied, but
    block 2's REPLACE was a single line, which the old guard refused as too
    ambiguous -- a spurious FAIL for an edit already on disk. Once an earlier
    block proves the reply drifted ahead of the file, a single-line REPLACE
    that occurs exactly once is accepted too."""
    (tmp_path / "gen.py").write_text(
        "def clamp(v, lo, hi):\n"
        "    return max(lo, min(hi, v))\n"
        "\n"
        "WIDTH = 10\n", encoding="utf-8")
    reply = (
        "--- FILE: gen.py\n<<<<<<< SEARCH\n"
        "def clamp(v, lo, hi):\n    return v\n"
        "=======\ndef clamp(v, lo, hi):\n    return max(lo, min(hi, v))\n"
        ">>>>>>> REPLACE\n"
        "--- FILE: gen.py\n<<<<<<< SEARCH\nWIDTH = 5\n"
        "=======\nWIDTH = 10\n>>>>>>> REPLACE\n")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False)
    assert len(results) == 1 and results[0].ok, results
    assert "already applied" in results[0].message
    assert (tmp_path / "gen.py").read_text(encoding="utf-8") == (
        "def clamp(v, lo, hi):\n"
        "    return max(lo, min(hi, v))\n"
        "\n"
        "WIDTH = 10\n")

    # Without an earlier landed block the single-line miss stays a failure.
    (tmp_path / "flag.py").write_text("FLAG = True\nOTHER = 1\n", encoding="utf-8")
    reply = ("--- FILE: flag.py\n<<<<<<< SEARCH\nFLAG = False\n=======\n"
             "FLAG = True\n>>>>>>> REPLACE\n")
    res = edits.apply_edits(tmp_path, edits.parse_edits(reply), backup=False)
    assert len(res) == 1 and not res[0].ok
    assert "not found" in res[0].message


def test_anchored_whole_file_replacement_gets_the_write_guard(tmp_path):
    """A `LINES 1-N` header spanning the whole file is a whole-file rewrite
    even though its SEARCH text is non-empty. The fragment guard has to
    cover it: test_1a O7 saw a 214-line src/main.js reduced to a 52-line
    fragment through this shape after the `write` action had already refused
    the same content."""
    original = "\n".join(f"def helper_{i}(): return {i}"
                         for i in range(40)) + "\n"
    (tmp_path / "mod.py").write_text(original, encoding="utf-8")

    window = "\n".join(f"def helper_{i}(): return {i}" for i in range(10, 20))
    reply = ("--- FILE: mod.py LINES 1-40\n<<<<<<< SEARCH\n=======\n"
             + window + "\n>>>>>>> REPLACE\n")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False)
    assert len(results) == 1 and not results[0].ok
    assert ("PARTIAL read" in results[0].message
            or "lost fragment" in results[0].message)
    assert (tmp_path / "mod.py").read_text(encoding="utf-8") == original

    # A genuine whole-file rewrite (invented content) still applies.
    fresh = "\n".join(f"def brand_new_{i}(): return {i}" for i in range(12))
    reply = ("--- FILE: mod.py LINES 1-40\n<<<<<<< SEARCH\n=======\n"
             + fresh + "\n>>>>>>> REPLACE\n")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False)
    assert len(results) == 1 and results[0].ok
    assert (tmp_path / "mod.py").read_text(encoding="utf-8").startswith("def brand_new_0")


def test_reapplied_block_scores_already_applied(tmp_path):
    """Re-emitting a block whose SEARCH no longer matches because the edit
    already landed (a gather write mutated the file before the answer phase)
    used to fail the whole file; it now scores as a clean 'already applied'
    and leaves the bytes alone."""
    (tmp_path / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    reply = ("--- FILE: mod.py\n<<<<<<< SEARCH\ndef f():\n    return 1\n"
             "=======\ndef f():\n    return 2\n>>>>>>> REPLACE\n")
    first = edits.apply_edits(tmp_path, edits.parse_edits(reply), backup=False)
    assert first[0].ok
    assert (tmp_path / "mod.py").read_text(encoding="utf-8") == "def f():\n    return 2\n"

    again = edits.apply_edits(tmp_path, edits.parse_edits(reply), backup=False)
    assert len(again) == 1 and again[0].ok
    assert "already applied" in again[0].message
    assert (tmp_path / "mod.py").read_text(encoding="utf-8") == "def f():\n    return 2\n"

    # A single-line REPLACE is never treated as already-applied: too
    # ambiguous, so the miss stays a real failure.
    (tmp_path / "flag.py").write_text("FLAG = True\nOTHER = 1\n", encoding="utf-8")
    reply = ("--- FILE: flag.py\n<<<<<<< SEARCH\nFLAG = False\n=======\n"
             "FLAG = True\n>>>>>>> REPLACE\n")
    res = edits.apply_edits(tmp_path, edits.parse_edits(reply), backup=False)
    assert len(res) == 1 and not res[0].ok
    assert "not found" in res[0].message


def test_repeat_append_block_is_not_duplicated(tmp_path):
    """Repair rounds re-emitted the same append-style block (SEARCH = the
    anchor, REPLACE = anchor + the new test) and every pass appended the test
    again -- the suite ended with the same test pair three times. Once the
    REPLACE content sits verbatim at the matched span, the block scores as
    already applied instead of duplicating it."""
    (tmp_path / "test_app.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    reply = ("--- FILE: test_app.py\n"
             "<<<<<<< SEARCH\ndef test_a():\n    assert True\n=======\n"
             "def test_a():\n    assert True\n\n\n"
             "def test_b():\n    assert not False\n>>>>>>> REPLACE\n")
    first = edits.apply_edits(tmp_path, edits.parse_edits(reply), backup=False)
    assert first[0].ok
    once = (tmp_path / "test_app.py").read_text(encoding="utf-8")
    assert once.count("def test_b") == 1

    for _ in range(2):                       # two repair rounds re-emit it
        again = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                  backup=False)
        assert again[0].ok and "already applied" in again[0].message
    assert (tmp_path / "test_app.py").read_text(encoding="utf-8") == once


# ------------------------------------------------------------------ budgets
def test_default_budgets_fit_small_windows():
    """The historical failure: defaults sized for 32k+ models made every
    step overflow an 8k local server (and DeepSeek's real window). The
    default context_tokens must be small enough that the per-step prompt
    budget is sane without any user tuning."""
    cfg = config_mod.Config()
    assert cfg.context_tokens <= 8192
    usable = cfg.context_tokens - cfg.reserve_tokens
    assert cfg.max_tokens_answer <= usable
    assert cfg.max_tokens_step <= usable
    # Every shipped tier preset must survive its own sanity check.
    for name, vals in config_mod.PRESETS.items():
        c = config_mod.Config()
        for k, v in vals.items():
            setattr(c, k, v)
        assert not config_mod.budget_warnings(c), f"preset {name} is over-budget"


def test_auto_fit_clamps_hosted_profile_to_small_window():
    """The DeepSeek symptom, reproduced offline: a `tier = "hosted"` config
    pointed at an 8k local server asked for reply budgets (16k answer, 32k
    cap) that exceed the whole window -- llama.cpp answers every request
    with a flat 400 ("kept hitting limits"). auto_fit must rewrite every
    budget so prompt + max_tokens fits inside context_tokens, and the
    result must pass budget_warnings with nothing left to complain about."""
    cfg = config_mod.Config()
    cfg.vram_gb = 8
    for k, v in config_mod.PRESETS["hosted"].items():
        setattr(cfg, k, v)
    cfg.context_tokens = 8192
    cfg.sources["context_tokens"] = "explicit"   # pretend the user set it
    cfg.auto_detect_context = False              # no server in this test
    notes = config_mod.auto_fit(cfg, verbose=False)
    assert notes, "hosted budgets on an 8k window must trigger auto-fit"
    usable = cfg.context_tokens - cfg.reserve_tokens
    assert usable >= 512, "reserve must shrink first to keep usable space"
    for key in ("max_tokens_step", "max_tokens_summary", "max_tokens_answer",
                "max_tokens_build", "max_tokens_plan"):
        v = getattr(cfg, key)
        assert v <= cfg.context_tokens - 512, f"{key}={v} still overflows"
    assert cfg.request_max_tokens_cap <= usable
    # map + gathered source + one step must share the remaining window
    map_tok = cfg.flat_map_token_budget
    gathered_tok = cfg.max_gathered_chars // 4
    assert map_tok + gathered_tok + cfg.max_tokens_step <= usable + 1
    assert not config_mod.budget_warnings(cfg), \
        f"post-fit warnings: {config_mod.budget_warnings(cfg)}"


def test_top_level_sampler_table_is_accepted(tmp_path):
    cfgfile = tmp_path / "c.toml"
    cfgfile.write_text('vram_gb = 8\n[sampler]\ntop_k = 40\n', encoding="utf-8")
    cfg = config_mod.load(explicit=cfgfile, use_env=False)
    assert cfg.sampler == {"top_k": 40}


def test_config_command_reports_invalid_profile_tier(tmp_path, monkeypatch, capsys):
    from pedacito.cli import main
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "none.toml")
    cfgfile = tmp_path / "c.toml"
    cfgfile.write_text(
        'default_profile = "ok"\nvram_gb = 8\n'
        '[profiles.ok]\nmodel = "m"\n[profiles.bad]\ntier = "bogus"\n',
        encoding="utf-8")
    assert main(["config", "--config", str(cfgfile), "--root", str(tmp_path)]) == 0
    assert "bad" in capsys.readouterr().out


def test_vram_setting_mandatory_for_local_servers(tmp_path):
    """vram_gb is required for local runs (auto-fit needs it), but hosted
    APIs run elsewhere and must not demand local specs."""
    local = tmp_path / "local.toml"
    local.write_text('[server]\nbase_url = "http://localhost:1234/v1"\n'
                     'model = "m"\n', encoding="utf-8")
    with pytest.raises(config_mod.ConfigError) as e:
        config_mod.load(explicit=local, use_env=False)
    assert "vram_gb" in str(e.value)

    # The short alias lands on the canonical field.
    local.write_text('[server]\nbase_url = "http://localhost:1234/v1"\n'
                     'model = "m"\nvram = 8\n', encoding="utf-8")
    cfg = config_mod.load(explicit=local, use_env=False)
    assert cfg.vram_gb == 8

    hosted = tmp_path / "hosted.toml"
    hosted.write_text('[server]\nbase_url = "https://api.deepseek.com/v1"\n'
                      'model = "deepseek-chat"\njson_mode = "object"\n',
                      encoding="utf-8")
    cfg = config_mod.load(explicit=hosted, use_env=False)
    assert config_mod.missing_hardware(cfg) == []


def test_vram_estimate_caps_the_context_window():
    """VRAM is a hard cap for the context window: planning for a larger
    tier/default window than the GPU can hold spills the KV cache and tanks
    tokens/sec. The fallback is used only when the size is unknown."""
    def cfg_for(vram: int) -> config_mod.Config:
        c = config_mod.Config()
        c.base_url = "http://127.0.0.1:1/v1"
        c.model = "m"
        c.vram_gb = vram
        c.context_tokens = 8192
        c.sources["context_tokens"] = "tier 'small' preset"
        c.auto_detect_context = False
        c.model_size_bytes = 16_500_000_000
        return c

    # 19 GB VRAM - 16.5 GB model - 0.5 GB reserve leaves only a small
    # window, so the 8k fallback is reduced to what actually fits.
    low = cfg_for(19)
    config_mod.auto_fit(low, verbose=False)
    limit = config_mod.hardware_context_tokens(low.vram_gb,
                                               low.model_size_bytes)
    assert 0 < limit < 8192
    assert low.context_tokens == limit

    # More VRAM raises the window past the fallback.
    high = cfg_for(48)
    config_mod.auto_fit(high, verbose=False)
    assert high.context_tokens > 8192

    # An explicit context_tokens is never replaced by the estimate.
    explicit = cfg_for(48)
    explicit.context_tokens = 12000
    explicit.sources["context_tokens"] = "config file"
    config_mod.auto_fit(explicit, verbose=False)
    assert explicit.context_tokens == 12000


def test_kv_cache_quantization_refines_the_vram_estimate():
    """The VRAM estimate assumes a 16-bit KV cache. When the runtime is using
    quantized K/V caches, matching hints must scale the per-token cache down
    instead of pretending the configured window does not fit."""
    model = 19_000_000_000
    base = config_mod.hardware_context_tokens(24, model)
    quantized = config_mod.hardware_context_tokens(24, model, "q8_0", "q5_1")
    measured = config_mod.hardware_context_tokens(
        24, model, kv_cache_bytes_per_token=96 * 1024)

    assert 0 < base < quantized < measured
    # f16 K + f16 V -> q8_0 K + q5_1 V is roughly half the cache.
    assert quantized > base * 1.8

    with pytest.raises(config_mod.ConfigError):
        config_mod.kv_quant_bits("q2_banana")


def test_auto_fit_uses_kv_cache_hints():
    """auto_fit must pass the profile's K/V cache hints into the estimate so
    budgets are sized for the context the GPU actually holds."""
    def cfg_for(k: str, v: str) -> config_mod.Config:
        c = config_mod.Config()
        c.base_url = "http://127.0.0.1:1/v1"
        c.model = "m"
        c.vram_gb = 24
        c.auto_detect_context = False
        c.model_size_bytes = 19_000_000_000
        c.k_cache_quant = k
        c.v_cache_quant = v
        return c

    plain = cfg_for("", "")
    quant = cfg_for("q8_0", "q5_1")
    config_mod.auto_fit(plain, verbose=False)
    config_mod.auto_fit(quant, verbose=False)
    assert quant.context_tokens > plain.context_tokens
    assert quant.max_tokens_answer > plain.max_tokens_answer


def test_kv_cache_config_aliases_and_spellings(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(
        '[hardware]\n'
        'vram_gb = 24\n'
        'k_cache_type = "Q8_0"\n'
        'v_cache_quantization = "Q5.1"\n'
        'kv_cache_bytes_per_token = 131072\n', encoding="utf-8")
    cfg = config_mod.load(explicit=path, use_env=False)
    assert cfg.k_cache_quant == "q8_0"
    assert cfg.v_cache_quant == "q5_1"
    assert cfg.kv_cache_bytes_per_token == 131072

    bad = tmp_path / "bad.toml"
    bad.write_text('[hardware]\nvram_gb = 24\nk_cache_quant = "nope"\n',
                   encoding="utf-8")
    with pytest.raises(config_mod.ConfigError):
        config_mod.load(explicit=bad, use_env=False)


def test_lemonade_loaded_options_win_over_list_default(monkeypatch):
    """Lemonade's model-list context_length may be the registry/default value
    even when the model was loaded (or saved) with a larger ctx_size. The
    health and per-model options endpoints report the real one."""
    from pedacito import llm as llm_mod

    def fake_get(url, **kwargs):
        class R:
            status_code = 200

            def json(self):
                if url.endswith("/options"):
                    return {"resolved_ctx_size": 32768,
                            "effective": {"ctx_size": 32768}}
                if url.endswith("/health"):
                    return {"all_models_loaded": [{
                        "model_name": "qwen_coder_25",
                        "recipe_options": {"ctx_size": 32768},
                        "max_context_window": 262144,
                    }]}
                return {"data": []}

        return R()

    monkeypatch.setattr(llm_mod.requests, "get", fake_get)
    cfg = config_mod.Config(base_url="http://localhost:13305/v1",
                            model="qwen_coder_25")
    client = llm_mod.LLMClient(cfg)
    assert client._lemonade_health_context("http://localhost:13305") == \
        (32768, 262144)
    assert client._lemonade_options_context("http://localhost:13305") == 32768

    got = client._absorb_model_list([{
        "id": "qwen_coder_25",
        "owned_by": "lemonade",
        "size": 18.5,
        "context_length": 16384,
        "recipe_options": {"ctx_size": 32768},
        "max_context_window": 262144,
    }], "openai-models")
    assert got["context_length"] == 32768


def test_explicit_context_sizes_budgets_above_the_vram_estimate():
    """A configured context_tokens is authoritative for budget fitting, just
    like a server-reported one. The VRAM estimate may warn about cache spill,
    but it must not shrink every reply budget to the estimate (the symptom
    that made a 32k profile behave like an 8k one)."""
    cfg = config_mod.Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "m"
    cfg.vram_gb = 24
    for key, value in config_mod.PRESETS["small"].items():
        setattr(cfg, key, value)
        cfg.sources[key] = "tier 'small' preset"
    cfg.context_tokens = 32768
    cfg.sources["context_tokens"] = "config file"
    cfg.auto_detect_context = False
    cfg.model_size_bytes = 19_000_000_000

    cfg.max_tokens_answer = 1500
    cfg.sources["max_tokens_answer"] = "tier 'small' preset"
    notes = config_mod.auto_fit(cfg, verbose=False)

    hw = config_mod.hardware_context_tokens(24, 19_000_000_000)
    assert cfg.context_tokens == 32768
    assert cfg.max_tokens_answer > hw
    assert any("configured context" in n for n in notes)


def test_server_configured_context_wins_over_vram_estimate(monkeypatch):
    """A server's CONFIGURED context length is a fact -- it is exactly what
    the server will accept -- while the VRAM estimate is a heuristic with no
    knowledge of the model's KV architecture or quantization. Clamping to a
    wrong estimate is what converted a working 262k-token setup into a 12k
    window whose reply budgets no thinking model could emit JSON inside
    (the 'kept running past the token limit ... max_tokens=1500' failure).
    The estimate must stay a speed advisory: warn about KV spill, but keep
    the server's window and fit budgets to THAT."""
    import pedacito.llm as llm_mod

    class FakeServer:
        def __init__(self, cfg):
            self.cfg = cfg

        def model_info(self):
            return {"size_bytes": int(17.2 * 1024 ** 3),
                    "context_length": 262144,
                    "max_context_length": 262144,
                    "source": "lemonade"}

    monkeypatch.setattr(llm_mod, "LLMClient", FakeServer)
    cfg = config_mod.Config()
    cfg.base_url = "http://localhost:13305/v1"
    cfg.model = "qwen3-32b"
    cfg.vram_gb = 24
    for key, value in config_mod.PRESETS["large"].items():
        setattr(cfg, key, value)
    cfg.sources = {key: "tier 'large' preset"
                   for key in config_mod.PRESETS["large"]}
    notes = config_mod.auto_fit(cfg, verbose=False)
    assert cfg.context_tokens == 262144
    assert any("spill" in n for n in notes), notes
    # Budgets are fitted to the SERVER's window, not the tiny VRAM estimate.
    assert cfg.max_tokens_plan >= config_mod.PRESETS["large"]["max_tokens_plan"]
    assert cfg.max_tokens_answer >= config_mod.PRESETS["large"]["max_tokens_answer"]
    assert cfg.max_tokens_build >= config_mod.PRESETS["large"]["max_tokens_build"]
    assert cfg.request_max_tokens_cap > 12000


def test_auto_fit_respects_explicit_values_that_still_fit():
    """auto_fit only clamps numbers that physically cannot work; a user who
    explicitly sets a modest value keeps it untouched."""
    cfg = config_mod.Config()
    cfg.vram_gb = 8
    cfg.context_tokens = 8192
    cfg.auto_detect_context = False
    cfg.max_tokens_answer = 1000
    cfg.sources["max_tokens_answer"] = "config file"
    before = dict(vars(cfg))
    config_mod.auto_fit(cfg, verbose=False)
    assert cfg.max_tokens_answer == 1000
    assert cfg.sources.get("max_tokens_answer") == "config file"
    del before


def test_auto_detected_output_cap_does_not_override_explicit_budgets(tmp_path):
    """An explicit max_tokens_* value is a user instruction, not a guess.

    The hosted Qwen heuristic auto-sets max_output_tokens = 8000. That
    detected ceiling may govern tier/default budgets, but it must never
    rewrite budgets the user spelled out themselves (the reported bug:
    explicit 32k/32k/16k budgets were printed as 8000 by auto-fit).
    """
    path = tmp_path / "c.toml"
    path.write_text(
        '[server]\n'
        'base_url = "https://api.example.com/v1"\n'
        'model = "qwen3-32b"\n'
        'max_tokens_answer = 32000\n'
        'max_tokens_step = 32000\n'
        'max_tokens_plan = 16000\n'
        'max_tokens_build = 32000\n', encoding="utf-8")
    cfg = config_mod.load(explicit=path, use_env=False)
    assert cfg.max_output_tokens == 8000
    assert "auto-detected" in cfg.sources["max_output_tokens"]
    want = {
        "max_tokens_answer": 32000,
        "max_tokens_step": 32000,
        "max_tokens_plan": 16000,
        "max_tokens_build": 32000,
    }
    config_mod.auto_fit(cfg, verbose=False)
    for key, value in want.items():
        assert getattr(cfg, key) == value, \
            f"{key} was changed by an auto-detected output cap"
        assert cfg.sources[key].startswith("--config")

    # auto_fit = false must not perform that rewrite either.
    cfg2 = config_mod.load(explicit=path, use_env=False)
    cfg2.auto_fit = False
    config_mod.auto_fit(cfg2, verbose=False)
    for key, value in want.items():
        assert getattr(cfg2, key) == value


def test_explicit_output_cap_is_still_a_hard_cap(tmp_path):
    """When the user sets max_output_tokens themselves it is a deliberate
    physical limit, so it still bounds reply budgets."""
    path = tmp_path / "c.toml"
    path.write_text(
        '[server]\n'
        'base_url = "https://api.example.com/v1"\n'
        'model = "m"\n'
        'max_output_tokens = 8000\n'
        'max_tokens_answer = 32000\n', encoding="utf-8")
    cfg = config_mod.load(explicit=path, use_env=False)
    assert cfg.sources["max_output_tokens"].startswith("--config")
    assert cfg.sources["max_tokens_answer"].startswith("--config")
    config_mod.auto_fit(cfg, verbose=False)
    assert cfg.max_tokens_answer == 8000


def test_evict_overflow_turns_clips_oldest_result():
    """Gather-loop history grows every step; when it outgrows the window the
    oldest RESULT turn must be clipped (head kept, so the file/line header
    the coverage ledger parses survives) and the newest turns left intact --
    the run degrades gracefully instead of 400ing forever."""
    from pedacito.agent import _evict_overflow_turns
    from pedacito.llm import estimate_tokens

    cfg = config_mod.Config()
    cfg.context_tokens = 4096
    cfg.max_tokens_step = 512
    cfg.reserve_tokens = 1024      # room = 4096-512-512 = 3072 tokens
    msgs = [{"role": "system", "content": "map + task"},
            {"role": "assistant", "content": "thinking"},
            {"role": "user", "content": "RESULT:\n" + "\n".join(
                f"line {i} " + "x" * 60 for i in range(300))},
            {"role": "assistant", "content": "more thinking"},
            {"role": "user", "content": "RESULT:\nyoung " + "y" * 100}]
    room = cfg.context_tokens - cfg.max_tokens_step - cfg.reserve_tokens // 2
    total_before = sum(estimate_tokens(m["content"]) for m in msgs)
    assert total_before > room, "fixture must actually overflow"
    changed = _evict_overflow_turns(msgs, client=None, cfg=cfg)
    assert changed, "oversized history must be trimmed"
    room = cfg.context_tokens - cfg.max_tokens_step - cfg.reserve_tokens // 2
    assert sum(estimate_tokens(m["content"]) for m in msgs) <= room
    assert msgs[0]["content"] == "map + task"          # untouched
    old = next(m for m in msgs if m["content"].startswith("RESULT:\nline"))
    assert "older read dropped" in old["content"]       # clip notice present
    assert any("young" in m["content"] for m in msgs)   # newest survives


def test_evict_overflow_turns_makes_progress_on_short_turns():
    """A short RESULT turn can reach a fixed point where head+tail clipping is
    the same size as the original. Re-clipping it forever used to hang the
    gather loop right after the first trim notice (the model then looked
    "idle-unloaded" because no further request was ever sent). The eviction
    pass must drop such a turn instead of spinning."""
    from pedacito.agent import _evict_overflow_turns
    from pedacito.llm import estimate_tokens

    cfg = config_mod.Config()
    cfg.context_tokens = 4096
    cfg.max_tokens_step = 512
    cfg.reserve_tokens = 1024      # room = 4096-512-512 = 3072 tokens
    room = cfg.context_tokens - cfg.max_tokens_step - cfg.reserve_tokens // 2

    system = "x" * int((room - 310) * 3.6)
    old1 = "RESULT:\n" + "\n".join(f"line {i}" for i in range(10))
    old2 = "RESULT:\nshort"
    young = "RESULT:\nyoung " + "y" * 1000
    msgs = [{"role": "system", "content": system},
            {"role": "assistant", "content": "thinking"},
            {"role": "user", "content": old1},
            {"role": "assistant", "content": "more thinking"},
            {"role": "user", "content": old2},
            {"role": "assistant", "content": "yet more thinking"},
            {"role": "user", "content": young}]
    assert sum(estimate_tokens(m["content"]) for m in msgs) > room

    changed = _evict_overflow_turns(msgs, client=None, cfg=cfg)

    assert changed
    assert sum(estimate_tokens(m["content"]) for m in msgs) <= room
    assert any("young" in m["content"] for m in msgs)   # newest survives
    assert not any(m["content"] == old1 for m in msgs)  # stuck turn dropped


def test_gather_stops_on_repeated_no_new_source_read(tmp_path):
    """A small model can lock onto one range and emit the same `read` dozens
    of times. The duplicate adds no source, yet the old loop echoed the same
    numbered lines back and never reset progress, so it ran to the context
    budget. The gather phase must detect the no-op, stop feeding the pattern,
    and move on to the answer with the source already collected."""
    from pedacito import index as index_mod

    _write(tmp_path / "PLAN.md", "\n".join(
        f"line {i}: parkour control note" for i in range(1, 14)) + "\n")
    cfg = config_mod.Config()
    cfg.stuck_recovery = False       # the legacy cap; recovery has its own test
    idx = index_mod.build([str(tmp_path)], cfg, client=None,
                          summarise=False, root=tmp_path, verbose=False)

    class StubClient:
        stream_truncated = False
        step_truncated = False

        def __init__(self):
            self.calls = 0

        def chat_json(self, messages, schema, max_tokens=0, **kw):
            self.calls += 1
            return {"action": "read", "file": "PLAN.md", "start": 1,
                    "end": 13, "reasoning": "Check plan for parkour control"}

    client = StubClient()
    agent = Agent(idx, client, cfg)
    gathered = agent.gather("fix parkour controls in PLAN.md", verbose=False)

    assert client.calls == 3, f"gather kept repeating reads: {client.calls}"
    assert len(agent.steps_log) == 3
    assert "parkour control note" in gathered


def test_gather_does_not_redispatch_an_identical_grep(tmp_path, monkeypatch):
    """The graveyard run emitted `grep static/js/main.js` three times in a
    row. A repeated navigation step cannot change its result when nothing
    mutating ran in between, so it must not be dispatched again (which, with
    semantic_search on, meant re-embedding the whole project each time)."""
    from pedacito import index as index_mod
    import pedacito.agent as agent_mod

    _write(tmp_path / "a.py", "x = 1\n")
    cfg = config_mod.Config()
    cfg.semantic_search = False
    cfg.stuck_recovery = False
    idx = index_mod.build([str(tmp_path)], cfg, client=None,
                          summarise=False, root=tmp_path, verbose=False)
    dispatched = []
    real_dispatch = agent_mod.dispatch

    def counting_dispatch(*args, **kwargs):
        dispatched.append(args)
        return real_dispatch(*args, **kwargs)

    monkeypatch.setattr(agent_mod, "dispatch", counting_dispatch)

    class StubClient:
        stream_truncated = False
        step_truncated = False

        def __init__(self):
            self.calls = 0

        def chat_json(self, messages, schema, max_tokens=0, **kw):
            self.calls += 1
            return {"action": "grep", "pattern": "static/js/main.js",
                    "file": "", "reasoning": "Check main.js"}

    client = StubClient()
    agent = Agent(idx, client, cfg)
    gathered = agent.gather("find references", verbose=False)

    assert client.calls == 3
    assert len(dispatched) == 1, \
        f"identical grep was dispatched {len(dispatched)} times"
    assert "Repeating it cannot add information" in gathered


def test_apply_stops_after_repeated_truncation(tmp_path):
    """A model that re-emits one oversized block every round must not spin
    the continuation loop for the whole char budget (each round generates
    the full max_tokens_answer -- minutes of GPU per attempt, the 'system
    bogged down' failure). After the generic re-ask and ONE escalated
    single-chunk ask, the loop gives up."""
    from pedacito import index as index_mod
    _write(tmp_path / "a.py", "x = 1\n")
    idx = index_mod.Index(tmp_path, [])

    class StubClient:
        def __init__(self):
            self.prompts = []
            self.stream_truncated = True

        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            self.prompts.append(messages[-1]["content"])
            # Every attempt is cut off before any complete block.
            return "--- FILE: a.py\n<<<<<<< SEARCH\n=======\n" + "y" * 200

    client = StubClient()
    agent = Agent(idx, client, config_mod.Config())
    reply = "--- FILE: a.py\n<<<<<<< SEARCH\n=======\n" + "y" * 100
    results, _ = agent.apply(reply, dry_run=False,
                             task="implement a.py", gathered="")
    assert results == [], results
    assert len(client.prompts) == 2, \
        f"expected generic re-ask + one escalated ask, got {client.prompts}"
    assert "CUT OFF" in client.prompts[0]
    assert "FIRST ~30 lines" in client.prompts[1]


def test_truncated_json_gets_token_limit_error():
    """A thinking model that spends its whole budget on reasoning returns
    no JSON at all and finish_reason='length'. chat_json must report THAT
    (with actionable advice), not the generic 'would not produce valid JSON'
    message that sends users hunting for a broken grammar.

    The salvage path is covered by test_truncated_action_is_recovered: when
    enough of the object survived to repair, the step is reused instead of
    costing another round trip."""
    p2 = _free_port()
    # No FAKE_ACTIONS: the server's default script is read-then-done, so the
    # first reply is truncated-but-recoverable; the retry escalation then
    # meets the plain `done` object, which parses fine. That proves the
    # recovery path end to end without needing a second server.
    env = dict(os.environ, FAKE_PORT=str(p2),
               FAKE_ACTIONS=json.dumps([{"action": "read", "file": "a.txt",
                                         "start": 1, "end": 2,
                                         "content": "trunc",
                                         "_finish": "length"},
                                        {"action": "done", "reasoning": ""}]),
               FAKE_REPLY="")
    proc = subprocess.Popen([sys.executable, str(FAKE)], env=env,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", p2), 0.5):
                    break
            except OSError:
                if proc.poll() is not None:
                    pytest.fail("fake_llm exited early")
                time.sleep(0.1)
        cfg = config_mod.Config()
        cfg.base_url = f"http://127.0.0.1:{p2}/v1"
        cfg.model = "fake-model"
        client = LLMClient(cfg)
        obj = client.chat_json([{"role": "user", "content": "go"}],
                               {"type": "object"}, max_tokens=64)
        assert obj.get("action") == "read", \
            f"salvage failed: {obj!r}"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_unrecoverable_truncation_raises_token_limit_error():
    """When NOTHING parseable survives (a thinking model that emitted only
    prose before the cutoff), chat_json must raise the token-limit LLMError
    with 'token limit' and 'max_tokens_step' in the message -- not the
    generic grammar-failure text."""
    p2 = _free_port()
    s = socket.socket()
    s.bind(("127.0.0.1", p2))
    s.listen(8)
    import threading

    def serve():
        while True:
            try:
                conn, _ = s.accept()
            except OSError:
                return
            try:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                body_len = 0
                head, _, rest = data.partition(b"\r\n\r\n")
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        body_len = int(line.split(b":")[1])
                while len(rest) < body_len:
                    rest += conn.recv(4096)
                payload = {
                    "choices": [{"message": {
                        "content": "I need to think about this very carefully "
                                   "because the task requires reading several "
                                   "files and considering many options..."},
                        "finish_reason": "length"}], "usage": {}}
                b_ = json.dumps(payload).encode()
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json"
                             b"\r\nContent-Length: " + str(len(b_)).encode()
                             + b"\r\n\r\n" + b_)
            finally:
                conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        cfg = config_mod.Config()
        cfg.base_url = f"http://127.0.0.1:{p2}/v1"
        cfg.model = "fake-model"
        client = LLMClient(cfg)
        with pytest.raises(LLMError) as exc:
            client.chat_json([{"role": "user", "content": "go"}],
                             {"type": "object"}, max_tokens=64)
        msg = str(exc.value)
        assert "token limit" in msg.lower(), msg
        assert "max_tokens_step" in msg, msg
    finally:
        s.close()


def test_truncated_no_json_gets_no_reasoning_reask():
    """A schema step that dies at the token limit BEFORE emitting any JSON
    (a thinking model spending its whole budget on the preamble -- the
    frequent local-server 'kept running past the token limit' failure) must
    be re-asked ONCE with an explicit no-reasoning instruction instead of
    erroring on the first doomed reply. A model that still cannot stop
    rambling falls through to the token-limit error."""

    from pedacito.tools import STEP_SCHEMA
    from pedacito.config import Config

    cfg = Config()
    cfg.json_mode = "object"

    class Fake(LLMClient):
        def __init__(self, replies):
            object.__init__(self)
            self.cfg = cfg
            self.replies = list(replies)
            self.n = 0
            self.seen = []

        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            reply, fr = self.replies[min(self.n, len(self.replies) - 1)]
            self.n += 1
            self.last_finish_reason = fr
            self.seen.append(messages)
            return reply

    good = ('{"action":"done","file":"","start":0,"end":0,"pattern":"",'
            '"symbol":"","content":"","reasoning":"ok"}')
    c = Fake([("I need to think about this very carefully...", "length"),
              (good, "stop")])
    obj = c.chat_json([{"role": "user", "content": "t"}], STEP_SCHEMA,
                      max_tokens=700)
    assert obj["action"] == "done"
    assert c.n == 2                      # one nudge re-ask, then success
    nudge = [m["content"] for m in c.seen[1] if m["role"] == "user"][-1]
    assert "cut off" in nudge and "JSON" in nudge

    c2 = Fake([("prose prose prose", "length")] * 3)
    with pytest.raises(LLMError) as exc:
        c2.chat_json([{"role": "user", "content": "t"}], STEP_SCHEMA,
                     max_tokens=700)
    assert "token limit" in str(exc.value).lower()
    assert c2.n == 2                     # nudge once, then give up with advice


# --------------------------------------------------------------------- agent
class FakeIndex:
    def __init__(self, root, files):
        self.root = root
        self.files = list(files)


def test_coverage_ledger_normalises_paths(tmp_path):
    """A read whose output head carries a './'-prefixed or differently-cased
    path must still count as coverage for the index key 'pkg/mod.py' -- the
    ledger/lookup mismatch here made tasks look 'unread' and killed the
    review stage."""
    from pedacito import tools
    from pedacito.agent import _READ_HEAD_RX

    _write(tmp_path / "pkg" / "mod.py", "a = 1\nb = 2\n")
    index = FakeIndex(tmp_path, ["pkg/mod.py"])
    index.resolve_file = lambda f: "pkg/mod.py"   # minimal Index stub
    cfg = config_mod.Config()

    agent = Agent(index, client=None, cfg=cfg)
    agent._read_spans = {}
    obs = tools.tool_read(index, cfg, "./PKG/mod.py", 1, 2)
    m = _READ_HEAD_RX.match(obs)
    assert m, f"tool_read output not recognised: {obs!r}"
    key = m.group(1).strip().lower().lstrip("./")
    agent._read_spans[key] = [(int(m.group(2)), int(m.group(3)))]
    assert agent._compute_unread("edit pkg/mod.py") == []


def test_compute_unread_reports_missing(tmp_path):
    _write(tmp_path / "pkg" / "mod.py", "a = 1\nb = 2\n")
    agent = Agent(FakeIndex(tmp_path, ["pkg/mod.py"]), client=None,
                  cfg=config_mod.Config())
    agent._read_spans = {}
    missing = agent._compute_unread("edit pkg/mod.py")
    assert len(missing) == 1 and "not yet read" in missing[0]


def test_hosted_configs_are_never_clamped_or_warned():
    """The user-facing rule: hosted tier = no artificial token limits.

    A `tier = "hosted"` config (or any non-localhost base_url) must NOT get
    local-window treatment: budget_warnings stays silent, auto_fit is a
    no-op even when the declared context_tokens is tiny, and chat_json's
    truncation-retry ceiling is generous instead of being capped by
    (context - reserve). This is the regression test for deepseek runs that
    died at 'tried up to max_tokens=9600, ceiling 16384'.
    """
    import pathlib
    import tempfile
    from pedacito.config import load, auto_fit, budget_warnings, is_hosted, PRESETS

    def mk(text):
        p = pathlib.Path(tempfile.mkdtemp()) / "c.toml"
        p.write_text(text + '\n[hardware]\n'
                     'vram_gb = 8\n', encoding="utf-8")
        return load(explicit=p)

    cfg = mk('tier = "hosted"\nbase_url = "https://api.deepseek.com/v1"'
             '\nmodel = "deepseek-chat"\njson_mode = "object"\n')
    assert is_hosted(cfg)
    assert budget_warnings(cfg) == []
    before = (cfg.max_tokens_step, cfg.max_tokens_answer, cfg.max_steps)
    assert auto_fit(cfg, verbose=False) == []
    assert (cfg.max_tokens_step, cfg.max_tokens_answer, cfg.max_steps) == before
    assert cfg.max_steps == 0           # no lookup-step limit by default

    # Even an absurdly small declared window must not shrink hosted budgets.
    cfg2 = mk('tier = "hosted"\nbase_url = "https://api.deepseek.com/v1"'
              '\nmodel = "m"\njson_mode = "object"\ncontext_tokens = 8192\n')
    assert auto_fit(cfg2, verbose=False) == []
    assert cfg2.max_tokens_answer == PRESETS["hosted"]["max_tokens_answer"]

    # Local profiles keep the old protective behaviour.
    cfg3 = mk('[server]\nbase_url = "http://localhost:1234/v1"\nmodel = "m"\n'
              'tier = "small"\ncontext_tokens = 8192\nmax_tokens_answer = 99999\n')
    assert not is_hosted(cfg3)
    assert budget_warnings(cfg3)
    auto_fit(cfg3, verbose=False)
    assert cfg3.max_tokens_answer <= cfg3.context_tokens - 512


def test_write_step_budget_and_chunking():
    """DeepSeek regression: one write step must fit the provider's real
    per-message output limit, and oversized writes are refused with chunking
    instructions instead of silently storing a truncated file.

    Covers max_write_lines (config + hosted preset), tools.dispatch's
    pre-flight guard, tool_write's post-write chunk note, and llm.repair_truncated_json
    salvaging an action from a mid-string-truncated reply.
    """
    import pathlib
    import tempfile
    from pedacito.config import load, PRESETS
    from pedacito import tools
    from pedacito.llm import repair_truncated_json

    def mk(text):
        p = pathlib.Path(tempfile.mkdtemp()) / "c.toml"
        p.write_text(text + '\n[hardware]\n'
                     'vram_gb = 8\n', encoding="utf-8")
        return load(explicit=p)

    cfg = mk('tier = "hosted"\nbase_url = "https://api.deepseek.com/v1"'
             '\nmodel = "deepseek-chat"\njson_mode = "object"\nallow_write = true\n')
    assert cfg.allow_write is True
    assert cfg.max_write_lines == PRESETS["hosted"]["max_write_lines"] == 120
    # A step budget that fits under deepseek's ~8k-token message ceiling.
    assert cfg.max_tokens_step <= 8000

    class FakeIndex:
        root = pathlib.Path(tempfile.mkdtemp())
        files = []
        def resolve_file(self, f):
            return None

    big = "\n".join(f"line {i}" for i in range(300))
    obs = tools.dispatch(FakeIndex(), cfg, {"action": "write",
                                            "file": "a.txt", "content": big})
    assert "Chunked write" in obs and "300 lines" in obs and "minify" in obs

    small = "\n".join(f"line {i}" for i in range(5))
    obs2 = tools.dispatch(FakeIndex(), cfg, {"action": "write",
                                             "file": "b.txt", "content": small})
    assert obs2.startswith("CREATED b.txt (5 lines)")

    # Post-write note when a written file still exceeds the step budget.
    cfgw = mk('tier = "hosted"\nbase_url = "https://api.deepseek.com/v1"'
              '\nmodel = "m"\njson_mode = "object"\nallow_write = true\n')
    idx = FakeIndex()
    idx.root.mkdir(parents=True, exist_ok=True)
    obs3 = tools.tool_write(idx, cfgw, "c.txt", big)
    assert "WROTE c.txt (300 lines)" in obs3 or "CREATED c.txt (300 lines)" in obs3
    assert "per-step write budget" in obs3

    # Truncated-reply salvage: action + args survive a cut-off reasoning tail.
    text = ('{"action": "read", "file": "a.txt", "start": 1, "end": 10, '
            '"reasoning": "I will now read the whole file and then explain')
    fixed = repair_truncated_json(text)
    assert fixed is not None
    import json as _json
    obj = _json.loads(fixed)
    assert obj["action"] == "read" and obj["file"] == "a.txt"


def test_json_mode_aliases_and_deepseek_autodetect(tmp_path, monkeypatch):
    """DeepSeek's docs say response_format {"type": "json_object"}, so users
    reasonably write json_mode = "json_object" in their config -- every
    spelling must land on the internal "object" mode, and a DeepSeek target
    must never be left running with json_schema (which it rejects)."""
    for raw, want in (("json_object", "object"), ("JSON_OBJECT", "object"),
                      ("json", "object"), ("  object ", "object"),
                      ("schema", "schema"), ("json_schema", "schema")):
        assert config_mod._coerce("json_mode", raw) == want
    with pytest.raises(config_mod.ConfigError):
        config_mod._coerce("json_mode", "json-object")

    def load(text):
        p = tmp_path / f"c{abs(hash(text))}.toml"
        p.write_text(text + '\n[hardware]\n'
                     'vram_gb = 8\n', encoding="utf-8")
        for k in [k for k in os.environ if k.startswith("PEDACITO_")]:
            monkeypatch.delenv(k, raising=False)
        return config_mod.load(explicit=p, use_env=True)

    # remote host, no json_mode written -> auto-switch to object
    cfg = load('[server]\nbase_url = "https://api.deepseek.com/v1"\n'
               'model = "deepseek-chat"\napi_key = "sk-x"\n')
    assert cfg.json_mode == "object"
    assert "auto-detected" in cfg.sources["json_mode"]
    assert config_mod.is_hosted(cfg)
    assert config_mod.budget_warnings(cfg) == []

    # deepseek model served LOCALLY (localhost) -> still object mode
    cfg = load('[server]\nbase_url = "http://localhost:1234/v1"\n'
               'model = "deepseek-r1-distill-27b"\n')
    assert cfg.json_mode == "object"

    # explicit schema + deepseek -> loud switch, never silent failure
    cfg = load('[server]\nbase_url = "https://api.deepseek.com/v1"\n'
               'model = "deepseek-chat"\njson_mode = "schema"\n')
    assert cfg.json_mode == "object"

    # plain local model untouched
    cfg = load('[server]\nbase_url = "http://localhost:1234/v1"\n'
               'model = "qwen3-27b"\n')
    assert cfg.json_mode == "schema"
    assert not config_mod.is_hosted(cfg)


def test_single_quoted_dict_reply_salvage():
    """Some hosted models in json_object mode emit Python-style dicts with
    single quotes. chat_json must convert them instead of burning all three
    retries and dying with 'would not produce valid JSON'."""
    reply = ("{'action': 'read', 'file': 'subj-imp/index.html', "
             "'start': 405, 'end': 445, "
             "'reasoning': 'See subj-imp script tag'}")
    client = LLMClient.__new__(LLMClient)          # no network needed
    client.cfg = config_mod.Config(base_url="http://x.invalid/v1", model="m",
                        json_mode="object")
    client.stats = {"calls": 0, "prompt_tokens": 0,
                    "completion_tokens": 0, "seconds": 0}
    client.last_finish_reason = "stop"
    schema = {"properties": {"action": {}, "file": {}}}
    seen = {"n": 0}

    def fake_chat(messages, max_tokens, schema=None, **kw):
        seen["n"] += 1
        return reply
    client.chat = fake_chat
    obj = client.chat_json([{"role": "user", "content": "hi"}],
                           schema=schema, max_tokens=100)
    assert obj["action"] == "read"
    assert obj["file"] == "subj-imp/index.html"
    assert seen["n"] == 1                     # salvaged on the first try


def test_step_truncation_salvage_no_escalation():
    """A gather-step reply cut off inside 'reasoning' must be accepted on the
    FIRST salvage attempt (schema steps have no large fields to grow into),
    set client.step_truncated so gather() can warn the model, and never burn
    the old 7000->14000->28000 escalation loop that killed DeepSeek runs.
    A schema WITH a large field (answer-style) must still escalate-retry."""
    import json as _json
    from pedacito.llm import LLMClient
    from pedacito.tools import STEP_SCHEMA
    from pedacito.config import Config

    cfg = Config(); cfg.json_mode = "object"

    class Fake(LLMClient):
        def __init__(self, replies, finish="length"):
            object.__init__(self)
            self.cfg = cfg; self.replies = list(replies); self.n = 0
            self.last_finish_reason = finish
        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            r = self.replies[min(self.n, len(self.replies) - 1)]; self.n += 1
            return r

    cut = ('{"action":"read","file":"a.txt","start":1,"end":40,'
           '"pattern":"","symbol":"","content":"","reasoning":"See the im')
    c = Fake([cut])
    obj = c.chat_json([{"role": "user", "content": "t"}], STEP_SCHEMA, max_tokens=7000)
    assert obj["action"] == "read" and obj["file"] == "a.txt"
    assert c.step_truncated is True
    assert c.n == 1                      # accepted immediately, no retry loop

    good = _json.dumps({"action": "done", "file": "", "start": 0, "end": 0,
                        "pattern": "", "symbol": "", "content": "",
                        "reasoning": "ok"})
    c2 = Fake([good], finish="stop")
    obj2 = c2.chat_json([{"role": "user", "content": "t"}], STEP_SCHEMA, max_tokens=7000)
    assert obj2["action"] == "done" and c2.step_truncated is False and c2.n == 1

    big = {"type": "object",
           "properties": {"action": {"type": "string"},
                          "content": {"type": "string", "maxLength": 16000}},
           "required": ["action", "content"], "additionalProperties": False}
    # content cut mid-string (closing quote present, like a real DeepSeek
    # cut-off): the salvage is PARTIAL content -- acting on half a file would
    # corrupt it -- so the reply is NOT accepted immediately. It escalates
    # once, and only at the retry ceiling is the last partial reply salvaged
    # whole (flagged step_truncated) rather than raising blind.
    cut_q = '{"action":"edit","content":"' + ("y" * 9000) + '"'
    c3 = Fake([cut_q])
    obj3 = c3.chat_json([{"role": "user", "content": "t"}], big, max_tokens=8000)
    assert obj3["action"] == "edit" and len(obj3["content"]) > 5000
    assert c3.n >= 2                     # escalated before accepting partials
    assert c3.step_truncated is True     # gather() will warn the model

    # A truncated whole-file write that survives salvage is PARTIAL content:
    # it must never be executed blind (half a file on disk). The step is
    # flagged step_truncated and the partial reply is returned so dispatch()
    # in agent.py can refuse it with the chunked-append recipe instead.
    c4 = Fake(['{"action":"edit","content":"' + ("x" * 9000)])
    obj4 = c4.chat_json([{"role": "user", "content": "t"}], big, max_tokens=8000)
    assert obj4["action"] == "edit" and len(obj4["content"]) > 5000
    assert c4.step_truncated is True     # dispatch refuses + teaches chunking
    assert c4.n >= 2                     # escalated before accepting partials


def test_step_truncation_names_the_cut_payload_field():
    """Bug W (run 13): the salvage-accept branch assumed a truncated step
    reply can only die inside 'reasoning' ("a recovered action is
    COMPLETE"). False when the budget runs out inside an arg:
    repair_truncated_json keeps an unterminated string's FRAGMENT (or
    drops the key whole), so a browser step salvaged from a cut `pattern`
    carries half a JS program -- and the old code dispatched it while the
    model believed its measurement eval had run. chat_json must name the
    cut field (truncated_field) so gather() can refuse the step, treat
    'reasoning' as the benign case, and not be fooled by escaped quotes
    inside a JS payload."""
    from pedacito.llm import LLMClient
    from pedacito.tools import STEP_SCHEMA
    from pedacito.config import Config

    cfg = Config(); cfg.json_mode = "object"

    class Fake(LLMClient):
        def __init__(self, replies, finish="length"):
            object.__init__(self)
            self.cfg = cfg; self.replies = list(replies); self.n = 0
            self.last_finish_reason = finish
        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            r = self.replies[min(self.n, len(self.replies) - 1)]; self.n += 1
            return r

    msgs = [{"role": "user", "content": "t"}]

    # Cut inside `pattern`: the salvage keeps the half JS as a fragment.
    cut_pat = ('{"action":"browser","file":"","start":2,"end":0,'
               '"pattern":"press Enter; eval new Promise(res => { '
               'const img = ctx.getImageData(0, 0, 9, 9).data; const r = img[')
    c = Fake([cut_pat])
    obj = c.chat_json(msgs, STEP_SCHEMA, max_tokens=2500)
    assert obj["action"] == "browser"
    assert obj["pattern"].endswith("const r = img[")   # half a program
    assert c.step_truncated is True
    assert c.truncated_field == "pattern"

    # Escaped quotes inside the JS must not masquerade as JSON keys: the
    # last UNESCAPED key opened is still `pattern`.
    cut_esc = ('{"action":"browser","file":"","start":0,"end":0,'
               '"pattern":"eval JSON.stringify({\\"time\\": d.time, '
               '\\"scale\\": d.sc')
    c2 = Fake([cut_esc])
    obj2 = c2.chat_json(msgs, STEP_SCHEMA, max_tokens=2500)
    assert obj2["action"] == "browser"
    assert c2.truncated_field == "pattern"

    # The benign classic: cut inside 'reasoning' -- every arg survived.
    cut_reason = ('{"action":"read","file":"a.txt","start":1,"end":40,'
                  '"pattern":"","symbol":"","to":"","command":"",'
                  '"content":"","reasoning":"See the im')
    c3 = Fake([cut_reason])
    obj3 = c3.chat_json(msgs, STEP_SCHEMA, max_tokens=2500)
    assert obj3["action"] == "read" and obj3["file"] == "a.txt"
    assert c3.truncated_field == "reasoning"

    # A clean reply names nothing.
    good = ('{"action":"done","file":"","start":0,"end":0,"pattern":"",'
            '"symbol":"","to":"","command":"","content":"",'
            '"reasoning":"ok"}')
    c4 = Fake([good], finish="stop")
    c4.chat_json(msgs, STEP_SCHEMA, max_tokens=2500)
    assert c4.step_truncated is False and c4.truncated_field == ""


# ------------------------------------------------------------------- scaffold
def test_new_dry_run_writes_nothing(tmp_path):
    """A bare `pedacito new` (no --apply/--review/--plan-only) must be a true
    dry run: it prints the plan and a skeleton preview but leaves the target
    directory empty. The old code wrote the skeleton and the build passes
    unconditionally, so 'new' and 'new --apply' produced identical trees."""
    from pedacito import scaffold

    class Stub:
        stats = {"calls": 0, "completion_tokens": 0, "seconds": 0}
        def chat_json(self, messages, schema, max_tokens=0, **kw):
            return {"project_name": "md2html", "summary": "markdown to html",
                    "files": [{"path": "main.py", "purpose": "CLI entry"},
                              {"path": "parser.py", "purpose": "parse markdown"}]}
        def chat(self, *a, **k):
            return ""

    code = scaffold.run_new(tmp_path, config_mod.Config(), Stub(),
                            scaffold.Spec("markdown to html"),
                            apply=False, review=False, plan_only=False,
                            verbose=False)
    assert code == 0
    assert list(tmp_path.iterdir()) == [], "dry run wrote files to disk"


def test_starter_pyproject_has_script_entry():
    """The starter pyproject must wire a console-script entry point so a
    generated CLI project is actually runnable after `pip install -e .`."""
    from pedacito.scaffold import STARTER_PYPROJECT
    data = tomllib.loads(STARTER_PYPROJECT.format(
        name="md2html", summary="markdown to html"))
    assert data["project"]["scripts"] == {"md2html": "main:main"}


def test_apply_skeleton_pyproject_only_for_python_plans(tmp_path):
    """A JS/HTML project must not get a starter pyproject.toml: it misleads
    the repo brief, linter detection, and the model about the stack. Python
    plans still get one; .gitignore is universal and stays."""
    from pedacito import scaffold

    js_plan = scaffold.Plan("Temple Dash", "canvas game", files=[
        scaffold.PlannedFile("index.html", "shell"),
        scaffold.PlannedFile("src/game-core.js", "pure logic"),
        scaffold.PlannedFile("tests/game-core.test.js", "node --test"),
    ], spec=scaffold.Spec("canvas game"))
    created = scaffold.apply_skeleton(tmp_path / "js", js_plan,
                                      dry_run=False, verbose=False)
    assert "pyproject.toml" not in created
    assert not (tmp_path / "js" / "pyproject.toml").exists()
    assert (tmp_path / "js" / ".gitignore").exists()

    py_plan = scaffold.Plan("md2html", "markdown to html", files=[
        scaffold.PlannedFile("main.py", "CLI entry"),
    ], spec=scaffold.Spec("markdown to html"))
    created = scaffold.apply_skeleton(tmp_path / "py", py_plan,
                                      dry_run=False, verbose=False)
    assert "pyproject.toml" in created
    assert (tmp_path / "py" / "pyproject.toml").exists()


def test_first_import_error_detects_cross_file_mismatch(tmp_path):
    """Files are generated independently, so one module can import a name
    another defines differently. The post-build import check must surface
    that mismatch instead of leaving the project to fail on first run."""
    from pedacito import scaffold
    pkg = tmp_path / "md2html"
    pkg.mkdir()
    (tmp_path / "main.py").write_text(
        "from md2html.parser import parse_markdown\n", encoding="utf-8")
    (pkg / "__init__.py").write_text("from .parser import parse_markdown\n", encoding="utf-8")
    (pkg / "parser.py").write_text("def parse(text):\n    return text\n", encoding="utf-8")
    plan = scaffold.Plan("md2html", "y", files=[
        scaffold.PlannedFile("main.py", ""),
        scaffold.PlannedFile("md2html/__init__.py", ""),
        scaffold.PlannedFile("md2html/parser.py", ""),
    ], spec=scaffold.Spec("y"))
    err = scaffold._first_import_error(tmp_path, plan)
    assert err and "parse_markdown" in err, err


def test_build_interface_fixes_contract_in_one_call(tmp_path):
    """The interface step writes signature stubs for every source file in a
    single call, so the per-file build implements a fixed contract instead of
    inventing a different API per file (the cause of cross-file import bugs)."""
    from pedacito import scaffold

    class Stub:
        def chat_json(self, messages, schema, max_tokens=0, **kw):
            assert schema["required"] == ["files"]
            return {"files": [
                {"path": "parser.py",
                 "code": "def parse_markdown(text):\n    \"\"\"parse\"\"\"\n    raise NotImplementedError\n"},
                {"path": "renderer.py",
                 "code": "def render_html(blocks):\n    \"\"\"render\"\"\"\n    raise NotImplementedError\n"},
            ]}

    plan = scaffold.Plan("md2html", "y", files=[
        scaffold.PlannedFile("parser.py", "parse"),
        scaffold.PlannedFile("renderer.py", "render"),
    ], spec=scaffold.Spec("y"))
    stubs = scaffold.build_interface(plan, Stub(), config_mod.Config(),
                                     verbose=False)
    assert stubs["parser.py"].startswith("def parse_markdown")
    assert stubs["renderer.py"].startswith("def render_html")

    # Those stubs are what the skeleton writes for source files.
    scaffold.apply_skeleton(tmp_path, plan, dry_run=False,
                            verbose=False, stubs=stubs)
    assert "parse_markdown" in (tmp_path / "parser.py").read_text(encoding="utf-8")


def test_stub_language_error_flags_wrong_language():
    """The interface call answers for the whole plan in one reply, and small
    models drift: the classic failure is Python stubs (class X: + def +
    docstrings) for a plan's .js frontend files, because the scaffold is a
    Python project. _stub_language_error is the deterministic net that
    catches the drift before it poisons every later build task."""
    from pedacito import scaffold
    from pedacito.chunker_ts import TS_AVAILABLE

    # Valid stubs in their own language pass.
    assert scaffold._stub_language_error(
        "main.py", "def main():\n    pass\n") is None
    assert scaffold._stub_language_error(
        "app.js", "class App {\n    run() {}\n}\n") is None
    # Broken Python is caught without tree-sitter.
    assert scaffold._stub_language_error("main.py", "def main(:\n") is not None
    # Python syntax in a .js file is the classic drift.
    if TS_AVAILABLE:
        why = scaffold._stub_language_error(
            "app.js",
            'class App:\n    """doc"""\n\n    def run(self):\n        pass\n')
        assert why and "javascript" in why
    # Extensions with no checker are trusted as-is.
    assert scaffold._stub_language_error("notes.gemini", "=> / link\n") is None


def test_build_interface_retries_wrong_language_stubs(tmp_path):
    """A wrong-language stub is worse than no stub: the implementer cannot
    anchor SEARCH blocks against text its own syntax checker calls invalid.
    build_interface validates every stub against its extension, retries the
    bad ones once (same names, right language), and drops whatever still
    fails so the file falls back to its header comment and its build task
    creates it from scratch with an empty SEARCH."""
    from pedacito import scaffold
    from pedacito.chunker_ts import TS_AVAILABLE

    calls = []

    class Stub:
        def chat_json(self, messages, schema, max_tokens=0, **kw):
            calls.append(messages[-1]["content"])
            if len(calls) == 1:
                return {"files": [
                    {"path": "main.py",
                     "code": "def main():\n    \"\"\"run\"\"\"\n    raise NotImplementedError\n"},
                    {"path": "static/app.js",
                     "code": "class App:\n    \"\"\"the app\"\"\"\n\n    def run(self):\n        pass\n"},
                    {"path": "static/broken.js",
                     "code": "def also_wrong():\n    pass\n"},
                ]}
            # The retry fixes app.js but leaves broken.js wrong-language.
            return {"files": [
                {"path": "static/app.js",
                 "code": "class App {\n    run() {\n        throw new Error(\"not implemented\");\n    }\n}\n"},
                {"path": "static/broken.js",
                 "code": "def still_wrong():\n    pass\n"},
            ]}

    plan = scaffold.Plan("game", "y", files=[
        scaffold.PlannedFile("main.py", "entry"),
        scaffold.PlannedFile("static/app.js", "app"),
        scaffold.PlannedFile("static/broken.js", "bad"),
    ], spec=scaffold.Spec("y"))
    stubs = scaffold.build_interface(plan, Stub(), config_mod.Config(),
                                     verbose=False)
    assert stubs["main.py"].startswith("def main()")
    if TS_AVAILABLE:
        assert len(calls) == 2, "wrong-language stubs did not trigger a retry"
        assert "WRONG LANGUAGE" in calls[1]
        assert "static/app.js" in calls[1]
        assert stubs["static/app.js"].startswith("class App {"), \
            "the retried stub did not replace the wrong-language one"
        assert "static/broken.js" not in stubs, \
            "a stub still wrong-language after the retry must be dropped"
    else:
        assert len(calls) == 1, "no JS grammar: nothing is checked or retried"





def test_lemonade_model_metadata_is_absorbed():
    """Lemonade extends OpenAI /v1/models with `size` (GB), context_length,
    and max_context_window instead of LM Studio's size_bytes. Those must
    feed the same hardware estimate, or Lemonade silently loses the feature."""
    from pedacito.llm import LLMClient, _server_root

    cfg = config_mod.Config(base_url="http://localhost:13305/api/v1",
                            model="Qwen3-0.6B-GGUF")
    got = LLMClient(cfg)._absorb_model_list([{
        "id": "Qwen3-0.6B-GGUF",
        "owned_by": "lemonade",
        "recipe": "llamacpp",
        "size": 0.38,
        "context_length": 8192,
        "max_context_window": 40960,
    }], "openai-models")
    assert got["source"] == "lemonade"
    assert got["size_bytes"] == int(0.38 * 1024 ** 3)
    assert got["context_length"] == 8192
    assert got["max_context_length"] == 40960
    # Both API prefixes are stripped before native endpoints are built.
    assert _server_root("http://host:13305/api/v1") == "http://host:13305"
    assert _server_root("http://host:13305/v1/") == "http://host:13305"


def test_tier_budgets_are_monotonic():
    """Each larger local tier must be at least as generous as the one below
    it. The old presets had large's step (1000) and build (8000) SMALLER than
    medium's (1500 / 16000), which made the tier name misleading."""
    keys = ("max_tokens_summary", "max_tokens_step", "max_tokens_answer",
            "max_tokens_plan", "max_tokens_build", "flat_map_token_budget",
            "max_gathered_chars", "max_read_lines", "max_spec_chars",
            "max_new_files", "max_steps", "context_tokens", "reserve_tokens",
            "repair_rounds")
    for lower, higher in (("tiny", "small"), ("small", "medium"),
                          ("medium", "large"), ("large", "hosted")):
        for key in keys:
            assert config_mod.PRESETS[higher][key] >= \
                config_mod.PRESETS[lower][key], \
                f"{key}: {higher} ({config_mod.PRESETS[higher][key]}) < " \
                f"{lower} ({config_mod.PRESETS[lower][key]})"


def test_hardware_budgets_override_tier_values():
    """A medium profile is only a fallback once the model size and VRAM are
    known: 19 GB of weights on 48 GB VRAM with a 32k window has enough room
    for larger reply budgets than the medium preset, and an explicit user
    value must still win."""
    cfg = config_mod.Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "m"
    cfg.vram_gb = 48
    for key, value in config_mod.PRESETS["medium"].items():
        setattr(cfg, key, value)
        cfg.sources[key] = "tier 'medium' preset"
    cfg.context_tokens = 32768
    cfg.sources["context_tokens"] = "server"
    cfg.auto_detect_context = False
    cfg.model_size_bytes = 19_000_000_000
    config_mod.auto_fit(cfg, verbose=False)
    assert cfg.max_tokens_step > config_mod.PRESETS["medium"]["max_tokens_step"]
    assert cfg.max_tokens_answer > config_mod.PRESETS["medium"]["max_tokens_answer"]
    assert cfg.max_tokens_build > config_mod.PRESETS["medium"]["max_tokens_build"]
    assert cfg.max_gathered_chars > \
        config_mod.PRESETS["medium"]["max_gathered_chars"]

    cfg2 = config_mod.Config()
    cfg2.base_url = "http://127.0.0.1:1/v1"
    cfg2.model = "m"
    cfg2.vram_gb = 48
    for key, value in config_mod.PRESETS["medium"].items():
        setattr(cfg2, key, value)
        cfg2.sources[key] = "tier 'medium' preset"
    cfg2.context_tokens = 32768
    cfg2.sources["context_tokens"] = "server"
    cfg2.auto_detect_context = False
    cfg2.model_size_bytes = 19_000_000_000
    cfg2.max_tokens_answer = 2000
    cfg2.sources["max_tokens_answer"] = "config file"
    config_mod.auto_fit(cfg2, verbose=False)
    assert cfg2.max_tokens_answer == 2000
    assert cfg2.sources["max_tokens_answer"] == "config file"


def test_explicit_max_tokens_override_vram_calculation_and_tier():
    """The user's explicit budget wins over both the tier default and the
    VRAM calculation (as long as it fits the server window)."""
    cfg = config_mod.Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "m"
    cfg.vram_gb = 24
    for key, value in config_mod.PRESETS["medium"].items():
        setattr(cfg, key, value)
        cfg.sources[key] = "tier 'medium' preset"
    cfg.context_tokens = 32768
    cfg.sources["context_tokens"] = "config file"
    cfg.auto_detect_context = False
    cfg.model_size_bytes = 19_000_000_000
    cfg.max_tokens_answer = 20000
    cfg.sources["max_tokens_answer"] = "config file"
    config_mod.auto_fit(cfg, verbose=False)
    assert cfg.max_tokens_answer == 20000
    assert cfg.sources["max_tokens_answer"] == "config file"


def test_truncation_reask_carries_gathered_source(tmp_path):
    """A continuation is a fresh conversation. Without the source the model
    already saw, a small model asks for the file again -- in native tool-call
    syntax that cannot run in the answer phase -- instead of emitting edits."""
    from pedacito import index as index_mod
    _write(tmp_path / "a.py", "x = 1\n")
    idx = index_mod.Index(tmp_path, [])

    class StubClient:
        stream_truncated = True

        def __init__(self):
            self.prompts = []

        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            self.prompts.append(messages[-1]["content"])
            self.stream_truncated = False
            return ("--- FILE: a.py\n<<<<<<< SEARCH\nx = 1\n=======\n"
                    "x = 2\n>>>>>>> REPLACE\n")

    client = StubClient()
    agent = Agent(idx, client, config_mod.Config())
    gathered = "--- read a.py\n1 | x = 1\n"
    reply = ("--- FILE: a.py\n<<<<<<< SEARCH\n=======\nx = 1")
    results, _ = agent.apply(reply, dry_run=False, task="change a.py",
                             gathered=gathered)
    assert all(r.ok for r in results), [r.message for r in results]
    assert client.prompts, "truncated reply was not re-asked"
    assert "SOURCE YOU REQUESTED" in client.prompts[0]
    assert "1 | x = 1" in client.prompts[0]


def test_streaming_stops_a_degenerate_tool_call_loop(monkeypatch):
    """A model that ignores the answer-phase brief and streams the same
    `<tool_call>read` block forever must be stopped after a few opens instead
    of generating until the token cap (the case that had to be cancelled)."""
    chunk = 'data: {"choices":[{"delta":{"content":"<tool_call>read\\n' \
            '</think>\\n"},"finish_reason":null}]}'

    class Response:
        status_code = 200
        text = ""

        def __init__(self):
            self.closed = False
            self.consumed = 0

        def iter_lines(self, decode_unicode=False):
            for _ in range(30):
                self.consumed += 1
                yield chunk
            yield "data: [DONE]"

        def close(self):
            self.closed = True

    response = Response()
    monkeypatch.setattr("pedacito.llm.requests.post",
                        lambda *a, **k: response)
    cfg = config_mod.Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "m"
    client = LLMClient(cfg)
    reply = client.chat([{"role": "user", "content": "go"}],
                        max_tokens=100, stream=True)
    assert response.closed, "the runaway stream was not closed"
    assert response.consumed < 30, "kept reading every chunk"
    assert reply.count("<tool_call>") <= 6
    assert client.stream_truncated is False   # our stop, not the provider's


def test_streaming_empty_answer_with_hidden_reasoning_disables_thinking(
        monkeypatch):
    """Fix ZD (run 13f): Qwen3 streamed ~4 minutes of reasoning_content --
    which the delta loop skips without a trace -- until the 20k-token
    answer budget died at finish_reason "length", returning an EMPTY
    reply; the identical retry thought again, and the frog verification
    (whose measurement had CONFIRMED its criterion) stopped the whole run.
    An empty streamed completion with hidden reasoning behind it must
    retry INSIDE chat() with thinking disabled, in both local spellings
    (chat_template_kwargs for llama.cpp/LM Studio, flat `think` for
    Ollama -- run 13f's actual server)."""
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)
    reasoning = ('data: {"choices":[{"delta":{"reasoning_content":"hmm"},'
                 '"finish_reason":null}]}')
    length_end = 'data: {"choices":[{"delta":{},"finish_reason":"length"}]}'
    content = ('data: {"choices":[{"delta":{"content":"REPORT"},'
               '"finish_reason":null}]}')
    stop_end = 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'

    class Resp:
        status_code = 200
        text = ""

        def __init__(self, lines):
            self._lines = lines

        def iter_lines(self, decode_unicode=False):
            yield from self._lines
            yield "data: [DONE]"

        def close(self):
            pass

    posts = []

    def fake_post(*a, **k):
        posts.append(k["json"])
        if len(posts) == 1:
            return Resp([reasoning] * 3 + [length_end])
        return Resp([content, stop_end])

    monkeypatch.setattr("pedacito.llm.requests.post", fake_post)
    cfg = config_mod.Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "m"
    client = LLMClient(cfg)
    reply = client.chat([{"role": "user", "content": "go"}],
                        max_tokens=100, stream=True)
    assert reply == "REPORT"
    assert len(posts) == 2
    assert "chat_template_kwargs" not in posts[0]   # thinking was ON
    assert "think" not in posts[0]
    assert posts[1]["chat_template_kwargs"] == {"enable_thinking": False,
                                                "thinking": False}
    assert posts[1]["think"] is False               # Ollama's spelling
    assert client.last_finish_reason == "stop"
    # A later answer rebuild/retry in the same task must keep the workaround.
    assert client.chat([{"role": "user", "content": "again"}],
                       max_tokens=100, stream=True) == "REPORT"
    assert posts[2]["chat_template_kwargs"] == {
        "enable_thinking": False, "thinking": False}


def test_streaming_empty_answer_retries_are_bounded(monkeypatch):
    """Fix ZD bound: an instantly-empty completion (no reasoning -- an EOS
    flake) retries IDENTICAL (no thinking flags to send), and after two
    retries chat() hands the empty string back to the caller's own
    machinery (run_investigation_task's stand-in, run_task's re-ask)
    instead of looping forever."""
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)

    class Resp:
        status_code = 200
        text = ""

        def iter_lines(self, decode_unicode=False):
            yield 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'
            yield "data: [DONE]"

        def close(self):
            pass

    posts = []

    def fake_post(*a, **k):
        posts.append(k["json"])
        return Resp()

    monkeypatch.setattr("pedacito.llm.requests.post", fake_post)
    cfg = config_mod.Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "m"
    client = LLMClient(cfg)
    reply = client.chat([{"role": "user", "content": "go"}],
                        max_tokens=100, stream=True)
    assert reply == ""
    assert len(posts) == 3                  # 1 attempt + 2 retries, no more
    assert all("think" not in p for p in posts)   # no reasoning: no switch


def test_stream_collector_counts_hidden_reasoning(monkeypatch):
    """Fix ZD diagnostic: the reasoning chars and finish reason an empty
    completion leaves behind -- chat()'s escalation decision reads them,
    and run 13f proved they were invisible before (two ~4-minute attempts,
    zero trace in the log)."""
    reasoning = ('data: {"choices":[{"delta":{"reasoning_content":"hmm"},'
                 '"finish_reason":null}]}')
    length_end = 'data: {"choices":[{"delta":{},"finish_reason":"length"}]}'

    class Resp:
        status_code = 200
        text = ""

        def iter_lines(self, decode_unicode=False):
            yield reasoning
            yield reasoning
            yield reasoning
            yield length_end
            yield "data: [DONE]"

        def close(self):
            pass

    monkeypatch.setattr("pedacito.llm.requests.post", lambda *a, **k: Resp())
    cfg = config_mod.Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "m"
    client = LLMClient(cfg)
    reply = client._chat_once([{"role": "user", "content": "go"}],
                              100, None, True, None)
    assert reply == ""
    assert client.last_reasoning_chars == 9         # 3 x "hmm"
    assert client.last_finish_reason == "length"
    assert client.stream_truncated is True          # budget died mid-thought


def test_stream_collector_counts_ollama_reasoning_field(monkeypatch):
    """Ollama streams hidden thinking as `reasoning`, not `reasoning_content`."""
    reasoning = ('data: {"choices":[{"delta":{"reasoning":"hmm"},'
                 '"finish_reason":null}]}')

    class Resp:
        status_code = 200
        text = ""

        def iter_lines(self, decode_unicode=False):
            yield reasoning
            yield "data: [DONE]"

        def close(self):
            pass

    monkeypatch.setattr("pedacito.llm.requests.post", lambda *a, **k: Resp())
    cfg = config_mod.Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "m"
    client = LLMClient(cfg)
    client._chat_once([{"role": "user", "content": "go"}], 100, None, True, None)
    assert client.last_reasoning_chars == 3


def test_repair_truncated_json_keeps_false_and_null_values():
    from pedacito.llm import repair_truncated_json
    fixed = repair_truncated_json('{"a": false, "b": null, "c": true, "d": "cut')
    assert json.loads(fixed) == {"a": False, "b": None, "c": True, "d": "cut"}


def test_answer_brief_does_not_prime_native_tool_call_syntax():
    """Naming `<tool_call>`/`<invoke>` even to forbid them is enough to make
    some small models emit them in the answer phase. The brief must describe
    the rule without printing the trigger tokens."""
    from pedacito.agent import EDIT_FORMAT
    low = EDIT_FORMAT.lower()
    assert "<tool_call>" not in low
    assert "<invoke" not in low
    assert "no tools are available" in low


def _block(rel: str, search: str, replace: str) -> str:
    return (f"--- FILE: {rel}\n<<<<<<< SEARCH\n{search}\n=======\n"
            f"{replace}\n>>>>>>> REPLACE\n")


def test_rename_never_reads_or_removes_a_source_outside_the_root(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    secret = tmp_path / "secret.py"
    secret.write_text("TOKEN = 1\n", encoding="utf-8")
    reply = (_block("new.py", "", "# moved from secret.py")
             + _block("../secret.py", "TOKEN = 1", ""))
    results = edits.apply_edits(root, edits.parse_edits(reply), backup=False)
    assert secret.read_text(encoding="utf-8") == "TOKEN = 1\n"
    assert not (root / "new.py").exists()
    assert any("outside project root" in r.message for r in results)


def test_ambiguous_exact_match_is_never_resolved_by_fuzzy_anchoring():
    line = "    value = compute(alpha, beta)"
    hay = "\n".join(["def f():", line, "    return value", "",
                     "def g():", line, "    return value",
                     "def h():", "    value = compute(alpha, gamma)",
                     "    return value"])
    cfg = type("C", (), {"fuzzy_match": True, "fuzzy_min_ratio": 0.5,
                         "max_read_lines": 200})()
    assert edits.locate(hay, line, cfg) is None


def test_fuzzy_anchor_matches_a_near_miss():
    hay = "\n".join(["def a():", "    x = 1", "    return x", "",
                     "def b():", "    y = 2", "    return y"])
    needle = "def b():\n    y = 3\n    return y"
    cfg = type("C", (), {"fuzzy_match": True, "fuzzy_min_ratio": 0.6,
                         "max_read_lines": 200})()
    span = edits.locate(hay, needle, cfg, replacement="X")
    assert span is not None and span.fuzzy
    assert hay[span.start:span.stop] == "def b():\n    y = 2\n    return y"
    assert edits.locate(hay, needle, None) is None


def test_non_utf8_file_is_refused_not_a_crash(tmp_path):
    p = tmp_path / "latin.txt"
    p.write_bytes("caf\xe9 = 1\n".encode("latin-1"))
    results = edits.apply_edits(tmp_path, edits.parse_edits(
        _block("latin.txt", "= 1", "= 2")), backup=False)
    assert not results[0].ok and "UTF-8" in results[0].message
    assert p.read_bytes() == "caf\xe9 = 1\n".encode("latin-1")


def test_backup_dir_keeps_the_first_snapshot_of_a_file(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    snap = tmp_path / "snap"
    for old, new in (("one", "uno"), ("uno", "eins")):
        res = edits.apply_edits(tmp_path, edits.parse_edits(
            _block("a.txt", old, new)), backup_dir=snap)
        assert res[0].ok, res[0].message
    assert (snap / "a.txt").read_bytes() == b"one\r\ntwo\r\n"
    assert (tmp_path / "a.txt").read_bytes() == b"eins\r\ntwo\r\n"


def test_dry_run_does_not_create_directories(tmp_path):
    edits.apply_edits(tmp_path, edits.parse_edits(
        _block("newdir/mod.py", "", "x = 1")), backup=False, dry_run=True)
    assert not (tmp_path / "newdir").exists()


# ------------------------------------------------- structured output modes
class _JsonResp:
    """Minimal buffered chat-completions reply."""
    status_code = 200
    text = ""

    def __init__(self, content='{"action": "done", "file": "", '
                                '"reasoning": "probe"}'):
        self._content = content

    def json(self):
        return {"choices": [{"message": {"content": self._content},
                             "finish_reason": "stop"}]}


def _client(base_url: str = "http://127.0.0.1:1/v1") -> LLMClient:
    cfg = config_mod.Config()
    cfg.base_url = base_url
    cfg.model = "m"
    return LLMClient(cfg)


def test_schema_example_covers_every_field_type():
    from pedacito.llm import _schema_example
    schema = {"properties": {
        "action": {"type": "string", "enum": ["read", "done"]},
        "start": {"type": "integer"},
        "ratio": {"type": "number"},
        "flag": {"type": "boolean"},
        "items": {"type": "array"},
        "nested": {"type": "object"},
        "text": {"type": "string"},
    }}
    assert json.loads(_schema_example(schema)) == {
        "action": "read", "start": 0, "ratio": 0, "flag": False,
        "items": [], "nested": {}, "text": ""}
    assert _schema_example({}) == "{}"


def test_unsupported_schema_mode_falls_back_to_a_few_shot_example(monkeypatch):
    """With the probe verdict `_schema_supported is False`, chat_json must
    prompt with the field list plus a concrete example instead of sending a
    response_format the server 400s on."""
    posts = []

    def fake_post(*a, **k):
        posts.append(k["json"])
        return _JsonResp('{"ok": true}')

    monkeypatch.setattr("pedacito.llm.requests.post", fake_post)
    client = _client()
    client._schema_supported = False
    schema = {"properties": {
        "action": {"type": "string", "enum": ["read", "done"]},
        "reasoning": {"type": "string"}}}
    out = client._chat_once([{"role": "user", "content": "go"}],
                            100, schema, False, None)
    assert out == '{"ok": true}'
    body = posts[0]
    assert "response_format" not in body
    prompt = body["messages"][-1]["content"]
    assert "Reply with one JSON object only" in prompt
    assert '{"action": "read", "reasoning": ""}' in prompt


def test_supported_schema_mode_sends_the_grammar(monkeypatch):
    posts = []

    def fake_post(*a, **k):
        posts.append(k["json"])
        return _JsonResp('{"ok": true}')

    monkeypatch.setattr("pedacito.llm.requests.post", fake_post)
    client = _client()
    client._schema_supported = True
    schema = {"properties": {"action": {"type": "string"}}}
    client._chat_once([{"role": "user", "content": "go"}],
                      100, schema, False, None)
    fmt = posts[0]["response_format"]
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["schema"] == schema


def test_probe_json_modes_tries_all_three_and_remembers_the_verdict(
        monkeypatch, tmp_path):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "config.toml")
    posts = []

    def fake_post(*a, **k):
        posts.append(k["json"])
        return _JsonResp()

    monkeypatch.setattr("pedacito.llm.requests.post", fake_post)
    client = _client()
    results = client.probe_json_modes()
    assert [(m, ok) for m, ok, _ in results] == [
        ("json_schema", True), ("json_object", True), ("prompt", True)]
    assert client._schema_supported is True
    assert posts[0]["response_format"]["type"] == "json_schema"
    assert posts[1]["response_format"] == {"type": "json_object"}
    assert "response_format" not in posts[2]
    # the verdict is remembered per server+model, so runs skip the probe
    from pedacito import llm as llm_mod
    assert llm_mod._load_mode_cache(client.cfg.base_url, "m") is True


def test_probe_json_modes_records_a_negative_verdict(monkeypatch, tmp_path):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "config.toml")
    monkeypatch.setattr("pedacito.llm.requests.post",
                        lambda *a, **k: _JsonResp("sorry, I cannot"))
    client = _client()
    results = client.probe_json_modes()
    assert [ok for _m, ok, _ in results] == [False, False, False]
    assert client._schema_supported is False
    from pedacito import llm as llm_mod
    assert llm_mod._load_mode_cache(client.cfg.base_url, "m") is False


def test_probe_json_modes_survives_server_errors(monkeypatch, tmp_path):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "config.toml")

    class Boom:
        status_code = 500
        text = "boom"

    monkeypatch.setattr("pedacito.llm.requests.post", lambda *a, **k: Boom())
    client = _client()
    results = client.probe_json_modes()
    assert len(results) == 3
    assert all(not ok for _m, ok, _d in results)
    assert "500" in results[0][2]
    assert client._schema_supported is False


def test_probe_json_modes_skips_the_verdict_in_object_mode(monkeypatch,
                                                           tmp_path):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "config.toml")
    monkeypatch.setattr("pedacito.llm.requests.post",
                        lambda *a, **k: _JsonResp())
    client = _client()
    client.cfg.json_mode = "object"
    results = client.probe_json_modes()
    assert all(ok for _m, ok, _ in results)
    assert client._schema_supported is None       # verdict not adopted...
    assert not (tmp_path / "server_modes.json").exists()   # ...nor saved


def test_mode_cache_roundtrip_expiry_and_corruption(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "config.toml")
    from pedacito import llm as llm_mod
    assert llm_mod._load_mode_cache("http://x/v1", "m") is None
    llm_mod._save_mode_cache("http://x/v1", "m", True)
    assert llm_mod._load_mode_cache("http://x/v1", "m") is True
    assert llm_mod._load_mode_cache("http://x/v1", "other") is None
    assert llm_mod._load_mode_cache("http://x/v1/", "m") is True  # rstrip'd
    path = tmp_path / "server_modes.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["http://x/v1|m"]["ts"] = time.time() - llm_mod._MODE_CACHE_TTL - 10
    path.write_text(json.dumps(data), encoding="utf-8")
    assert llm_mod._load_mode_cache("http://x/v1", "m") is None   # stale
    path.write_text("{not json", encoding="utf-8")
    assert llm_mod._load_mode_cache("http://x/v1", "m") is None   # corrupt


# ------------------------------------------------------- tokenizer probing
def test_calibrate_tokenizer_reads_the_count_shape(monkeypatch):
    from pedacito.llm import _TOKENIZER_SAMPLE
    urls = []

    class Resp:
        status_code = 200

        def json(self):
            return {"count": len(_TOKENIZER_SAMPLE) // 2}

    def fake_post(url, **k):
        urls.append(url)
        return Resp()

    monkeypatch.setattr("pedacito.llm.requests.post", fake_post)
    client = _client()
    client.calibrate_tokenizer(force=True)
    assert urls == ["http://127.0.0.1:1/api/v0/tokenize"]   # first hit wins
    assert abs(client.chars_per_token - 2.0) < 0.05
    assert 48 <= client.estimate_tokens("x" * 100) <= 52


def test_calibrate_tokenizer_falls_back_to_the_llamacpp_endpoint(monkeypatch):
    from pedacito.llm import _TOKENIZER_SAMPLE
    urls = []

    class Missing:
        status_code = 404

        def json(self):
            return {}

    class Tokens:
        status_code = 200

        def json(self):
            return {"tokens": ["t"] * (len(_TOKENIZER_SAMPLE) // 4)}

    def fake_post(url, **k):
        urls.append(url)
        return Missing() if len(urls) == 1 else Tokens()

    monkeypatch.setattr("pedacito.llm.requests.post", fake_post)
    client = _client()
    client.calibrate_tokenizer(force=True)
    assert urls == ["http://127.0.0.1:1/api/v0/tokenize",
                    "http://127.0.0.1:1/tokenize"]
    assert abs(client.chars_per_token - 4.0) < 0.1


def test_calibrate_tokenizer_keeps_the_heuristic_without_an_endpoint(
        monkeypatch):
    class Missing:
        status_code = 404

        def json(self):
            return {}

    monkeypatch.setattr("pedacito.llm.requests.post",
                        lambda *a, **k: Missing())
    client = _client()
    client.calibrate_tokenizer(force=True)
    assert client.chars_per_token == 0.0
    from pedacito import llm as llm_mod
    assert client.estimate_tokens("hello world") == \
        llm_mod.estimate_tokens("hello world")


def test_calibrate_tokenizer_rejects_implausible_ratios(monkeypatch):
    class Resp:
        status_code = 200

        def json(self):
            return {"count": 1}          # ~700 chars/token: nonsense

    monkeypatch.setattr("pedacito.llm.requests.post", lambda *a, **k: Resp())
    client = _client()
    client.calibrate_tokenizer(force=True)
    assert client.chars_per_token == 0.0


@pytest.mark.live_probe
def test_model_info_takes_the_largest_context_length(monkeypatch):
    class GetResp:
        status_code = 404

        def json(self):
            return {}

    class ShowResp:
        status_code = 200

        def json(self):
            return {"size": 4_000_000_000,
                    "model_info": {"llama.context_length": 4096,
                                   "qwen2.context_length": 32768}}

    posts = []

    def fake_post(url, **k):
        posts.append(url)
        return ShowResp()

    monkeypatch.setattr("pedacito.llm.requests.get", lambda *a, **k: GetResp())
    monkeypatch.setattr("pedacito.llm.requests.post", fake_post)
    info = _client().model_info()
    assert posts == ["http://127.0.0.1:1/api/show"]
    assert info["size_bytes"] == 4_000_000_000
    assert info["context_length"] == 32768
    assert info["max_context_length"] == 32768
    assert info["source"] == "ollama"


# ------------------------------------------------------------- tiny tier
def test_guess_tier_boundaries():
    g = config_mod._guess_tier
    assert g("local", {"model": "qwen3-4b"}) == "tiny"
    assert g("local", {"model": "qwen2.5-3b-instruct"}) == "tiny"
    assert g("local", {"model": "llama-3.2-8b"}) == "small"
    assert g("local", {"model": "qwen-14b"}) == "medium"
    assert g("local", {"model": "gemma-3-27b"}) == "large"
    assert g("local", {"model": "deepseek-r1-distill"}) == "hosted"
    assert g("work", {"model": "x", "base_url": "https://api.example.com/v1"}) \
        == "hosted"
    assert g("local", {"model": "something"}) is None


def test_tiny_preset_fits_a_4k_window():
    assert config_mod.PRESET_TIERS[0] == "tiny"
    t = config_mod.PRESETS["tiny"]
    assert t["context_tokens"] == 4096
    assert t["compact_step_schema"] is True
    # the step prompt's worst case must fit beside the reserve
    assert (t["flat_map_token_budget"] + t["max_gathered_chars"] // 4
            + t["max_tokens_step"] <= t["context_tokens"] - t["reserve_tokens"])
