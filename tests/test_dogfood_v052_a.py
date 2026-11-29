"""Dogfood v0.5.2 Batch A regression tests (WP-5207a).

Pins the deterministic half of five reported bugs:

* BUG-006 -- a blank-line-removal edit falsely read as "already applied".
* BUG-008 -- an empty-SEARCH block on an existing non-empty file is refused
  instead of silently overwriting/duplicating the file.
* BUG-007 -- a subdirectory file path re-roots the project at that subdirectory.
* BUG-012 -- Plan Mode treats a literal URL as an escaping path.
* BUG-009 -- a single-file task is split into sentence fragments.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import edits, index as index_mod, plan  # noqa: E402
from pedacito.cli import common as cli_common  # noqa: E402
from pedacito.config import Config  # noqa: E402


def _block(path: str, search: str, replace: str) -> str:
    return (f"--- FILE: {path}\n<<<<<<< SEARCH\n{search}\n=======\n"
            f"{replace}\n>>>>>>> REPLACE\n")


# ---------------------------------------------------------------------------
# BUG-006: blank-line removal must not read as "already applied"
# ---------------------------------------------------------------------------
def test_blank_line_removal_is_not_already_applied(tmp_path):
    (tmp_path / "bookmarks.py").write_text(
        "import json\n\nfrom typing import Any\n", encoding="utf-8")
    reply = _block("bookmarks.py",
                   "import json\n\nfrom typing import Any",
                   "import json\nfrom typing import Any")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False)
    assert len(results) == 1 and results[0].ok, results[0].message
    # The blank line is actually removed.
    assert (tmp_path / "bookmarks.py").read_text(encoding="utf-8") == \
        "import json\nfrom typing import Any\n"


def test_blank_line_structure_is_preserved_in_already_applied_check():
    # The REPLACE content is NOT present verbatim (the blank line differs).
    text = "import json\n\nfrom typing import Any\n"
    repl = "import json\nfrom typing import Any"
    assert edits._replace_already_present(text, repl) is False
    # A genuine already-applied match (blank lines preserved) still counts.
    assert edits._replace_already_present(
        "def f():\n    return 1\n\n\ndef g():\n    return 2\n",
        "def g():\n    return 2") is True


# ---------------------------------------------------------------------------
# BUG-008: empty-SEARCH on an existing non-empty file is refused
# ---------------------------------------------------------------------------
def test_empty_search_on_existing_file_is_refused(tmp_path):
    (tmp_path / "test.py").write_text(
        "from bookmarks import load_bookmarks\n\ndef test_a():\n"
        "    assert True\n", encoding="utf-8")
    reply = _block("test.py", "", "def test_b():\n    assert False")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False)
    assert len(results) == 1 and not results[0].ok
    assert "empty-SEARCH" in results[0].message
    assert "LINES" in results[0].message and "SYMBOL" in results[0].message
    # File unchanged.
    assert "def test_a()" in (tmp_path / "test.py").read_text(encoding="utf-8")


def test_empty_search_still_creates_a_new_file(tmp_path):
    reply = _block("new.py", "", "x = 1\n")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False)
    assert len(results) == 1 and results[0].ok, results[0].message
    assert (tmp_path / "new.py").read_text(encoding="utf-8") == "x = 1\n"


def test_empty_search_overwrite_of_empty_file_still_works(tmp_path):
    (tmp_path / "empty.py").write_text("", encoding="utf-8")
    reply = _block("empty.py", "", "x = 1\n")
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply),
                                backup=False)
    assert len(results) == 1 and results[0].ok, results[0].message
    assert (tmp_path / "empty.py").read_text(encoding="utf-8") == "x = 1\n"


# ---------------------------------------------------------------------------
# BUG-007: a subdirectory path must not re-root the project
# ---------------------------------------------------------------------------
def test_infer_root_walks_up_to_the_project_marker(monkeypatch, tmp_path):
    # CWD is the project root with a marker; the path lives under tests/.
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    (project / "tests").mkdir()
    (project / "tests" / "test_bookmarks.py").write_text("x = 1\n",
                                                         encoding="utf-8")
    monkeypatch.chdir(project)
    root = index_mod.infer_root(["tests/test_bookmarks.py"])
    assert root == project.resolve()


def test_infer_root_keeps_a_standalone_file_in_a_temp_dir(tmp_path, monkeypatch):
    # A path in a temp dir with no markers and no top-level files stays
    # anchored at the file's own directory, not the caller's CWD.
    other = tmp_path / "standalone"
    other.mkdir()
    (other / "app.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    root = index_mod.infer_root([str(other / "app.py")])
    assert root == other.resolve()


def test_infer_root_uses_cwd_for_a_markerless_project_with_files(
        monkeypatch, tmp_path):
    # No .git/pyproject/etc., but the CWD has source files: it is the project
    # root, so a subdirectory path must not re-root at the subdirectory.
    project = tmp_path / "markerless"
    project.mkdir()
    (project / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (project / "tests").mkdir()
    (project / "tests" / "test_x.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.chdir(project)
    root = index_mod.infer_root(["tests/test_x.py"])
    assert root == project.resolve()


def test_cli_root_infers_project_for_subdir_path(monkeypatch, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".pedacito").mkdir()
    (project / "tests").mkdir()
    monkeypatch.chdir(project)
    args = SimpleNamespace(root=None, paths=["tests/test_bookmarks.py"])
    assert cli_common._root(args) == project.resolve()


def test_infer_root_marker_walk_finds_nearest_marker(monkeypatch, tmp_path):
    # The nearest marker (inner project) wins over an outer one.
    outer = tmp_path / "outer"
    inner = outer / "inner"
    inner.mkdir(parents=True)
    (outer / ".git").mkdir()
    (inner / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (inner / "src").mkdir()
    monkeypatch.chdir(outer)
    root = index_mod.infer_root(["inner/src/app.py"])
    assert root == inner.resolve()


# ---------------------------------------------------------------------------
# BUG-012: literal URLs are prose, not escaping paths
# ---------------------------------------------------------------------------
def _check_plan(root: Path, idx, title: str):
    path = root / "PLAN.md"
    path.write_text("# Plan\n\n- [ ] " + title + "\n", encoding="utf-8")
    return plan.check_plan(root, path, idx)


def _build_project(tmp_path: Path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text("def helper():\n    return 1\n",
                                 encoding="utf-8")
    idx = index_mod.build([str(root)], Config(), client=None, root=root,
                          summarise=False, verbose=False)
    return root, idx


@pytest.mark.parametrize("url", ["http://", "https://", "ftp://"])
def test_plan_ignores_url_literals(tmp_path, url):
    root, idx = _build_project(tmp_path)
    issues, _impact = _check_plan(
        root, idx,
        f"Validate the bookmark URL is not starting with {url} or a bad scheme")
    assert "path_escape" not in {i.code for i in issues}
    assert plan.check_plan_exit_code(issues) == 0


def test_plan_still_rejects_real_escaping_paths(tmp_path):
    root, idx = _build_project(tmp_path)
    issues, _impact = _check_plan(root, idx, "Update ../escape.py")
    assert "path_escape" in {i.code for i in issues}
    assert plan.check_plan_exit_code(issues) == 1


# ---------------------------------------------------------------------------
# BUG-009: a single-file task must not split into sentence fragments
# ---------------------------------------------------------------------------
def test_single_file_task_is_not_split():
    task = ("Rewrite tests/test_bookmarks.py to test load_bookmarks. Delete "
            "all existing content first. Use tmp_path to build the store. "
            "Write exactly 7 tests: add, list, remove by url, and search. "
            "Keep the file under 80 lines.")
    assert plan.requirement_titles(task) == []
    titles, how = plan.make_plan(task, None, None, Config(), Path("."))
    assert how == "requirements"
    assert titles == [task.strip()]


def test_multi_file_task_still_splits():
    task = ("- In tests/theory.test.js update the node:test imports.\n"
            "- In src/pattern.js add generateEuclidean.\n"
            "- In src/ui.js import Pattern and wire the sliders.")
    titles = plan.requirement_titles(task)
    assert len(titles) == 3


def test_bulleted_task_without_a_file_still_splits():
    task = ("- add retries to sync\n- log every retry\n"
            "- document it in the README")
    assert len(plan.requirement_titles(task)) == 3
