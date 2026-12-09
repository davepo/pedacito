"""H5 (v0.8.6 Cycle 5 dogfood): `pdc new` left `README.md` as a stub.

The skeleton pass writes a short header for a planned README (`README.md` plus
a one-line purpose, or a title plus a placeholder comment). The build then
treated that stub as "already complete": the zero-edit no-op acceptance and
the `skip_complete` writing pass both counted it finished, so the docs/build
prompt was never asked and the project shipped a 3-line README.

These tests are deterministic: no model server, no network. They pin the
completeness predicates, the docs prompt a Markdown build target receives, and
the docs-only `build_project` path that used to skip it.
"""

from __future__ import annotations

from pedacito import config, scaffold


class _Scripted:
    """Records every prompt and returns queued replies."""

    def __init__(self, replies=("",)):
        self.replies = list(replies)
        self.chat_calls: list[list[dict]] = []

    def chat(self, messages, max_tokens=0, stream=False, **kw):
        self.chat_calls.append([dict(m) for m in messages])
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


def _cfg() -> config.Config:
    cfg = config.Config()
    cfg.backup = False
    cfg.log_sessions = False
    cfg.log_events = False
    return cfg


def _edit(file: str, search: str, replace: str) -> str:
    return (f"--- FILE: {file}\n<<<<<<< SEARCH\n{search}\n=======\n{replace}\n"
            ">>>>>>> REPLACE\n")


REAL_README = (
    "# demo\n\n"
    "## Overview & Architecture\n\n"
    "A tiny demo project with one entry point.\n\n"
    "## Quick Start\n\n"
    "```bash\npython main.py\n```\n\n"
    "## Running Tests\n\n"
    "```bash\npython -m pytest -q\n```\n"
)

# The shapes the skeleton / interface passes can leave on disk.
STUB_HEADER = "README.md\n\nproject documentation\n"
STUB_TITLE_DESC = "# demo\n\nA tiny demo project.\n"
STUB_TITLE_COMMENT = "# demo\n\n<!-- project documentation -->\n"
STUB_FIVE_LINES = (
    "# demo\n\nA tiny demo project.\n\nMore prose without any section.\n"
)


def _project(tmp_path, *, readme=STUB_HEADER):
    """A small project with a real entry point and a stubbed README."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "main.py").write_text(
        "def main():\n    print('demo')\n\n\n"
        "if __name__ == '__main__':\n    main()\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text(readme, encoding="utf-8")
    plan = scaffold.Plan(
        "demo", "a tiny demo project",
        [scaffold.PlannedFile("main.py", "entry point"),
         scaffold.PlannedFile("README.md", "project documentation")],
        spec=scaffold.Spec("a tiny demo project"),
    )
    idx = scaffold.skeleton_index(root, plan, _cfg())
    return root, plan, idx


# ------------------------------------------------------- completeness gate ----
def test_short_readme_stubs_are_never_complete():
    for stub in (STUB_HEADER, STUB_TITLE_DESC, STUB_TITLE_COMMENT,
                 STUB_FIVE_LINES):
        assert not scaffold._is_complete_non_stub_file("README.md", stub), stub
        assert not scaffold._stub_is_implemented("README.md", "", stub), stub
        assert scaffold._readme_is_stub(stub), stub


def test_real_readme_with_sections_is_complete():
    assert scaffold._is_complete_non_stub_file("README.md", REAL_README)
    assert scaffold._stub_is_implemented("README.md", "", REAL_README)
    assert not scaffold._readme_is_stub(REAL_README)
    # A short document is still real when it carries a section.
    short = "# demo\n\n## Run\n\n`python main.py`\n"
    assert scaffold._is_complete_non_stub_file("README.md", short)


def test_non_readme_docs_and_code_keep_their_existing_semantics():
    # The stub rules only target documentation; code still delegates to the
    # normal language check.
    assert scaffold._is_complete_non_stub_file(
        "a.py", "def a():\n    return 1\n")
    assert not scaffold._is_complete_non_stub_file(
        "a.py", "def a():\n    pass\n")


# -------------------------------------------------------- build_pass target ----
def test_build_pass_asks_for_a_real_readme_not_a_noop(tmp_path):
    root, plan, idx = _project(tmp_path)
    client = _Scripted([_edit("README.md", "", REAL_README)])

    results, _reply = scaffold.build_pass(
        client, _cfg(), idx, plan,
        scaffold.PlannedFile("README.md", "project documentation"), [],
        verbose=False)
    assert [r.ok for r in results] == [True], [r.message for r in results]
    text = (root / "README.md").read_text(encoding="utf-8")
    assert text == REAL_README

    # The docs contract is used, not the Python interface-fill prompt.
    system = client.chat_calls[0][0]["content"]
    user = client.chat_calls[0][1]["content"]
    assert "You are writing one documentation file" in system
    assert "A README must contain these sections" in system
    assert "empty SEARCH" in user


def test_build_pass_does_not_accept_a_zero_edit_reply_for_a_stub_readme(
        tmp_path):
    root, plan, idx = _project(tmp_path, readme=STUB_TITLE_DESC)
    client = _Scripted(["no changes needed"])

    results, reply = scaffold.build_pass(
        client, _cfg(), idx, plan,
        scaffold.PlannedFile("README.md", "project documentation"), [],
        verbose=False)
    assert reply == "no changes needed"
    assert results and all(not r.ok for r in results), \
        [r.message for r in results]
    assert "fallback" in results[0].message
    # A stub is never left behind: the deterministic README describes the
    # files that actually exist.
    text = (root / "README.md").read_text(encoding="utf-8")
    assert text != STUB_TITLE_DESC
    assert "## Files" in text and "## Tests" in text
    assert "`main.py`" in text


# ----------------------------------------------- skip_complete writing pass ----
def test_build_project_does_not_skip_a_stub_readme(tmp_path):
    # A docs-only plan (no source files) falls back to `plan.files` for its
    # targets, so the README reaches `build_pass` itself -- the path that used
    # to see the 3-line stub as already complete and skip it.
    root, _plan, _idx = _project(tmp_path, readme=STUB_TITLE_DESC)
    plan = scaffold.Plan(
        "demo", "a tiny demo project",
        [scaffold.PlannedFile("README.md", "project documentation")],
        spec=scaffold.Spec("a tiny demo project"),
    )
    idx = scaffold.skeleton_index(root, plan, _cfg())
    client = _Scripted([_edit("README.md", "", REAL_README)])

    summary = scaffold.build_project(
        client, _cfg(), idx, plan, verbose=False, skip_complete=True)

    assert "README.md" not in summary["noop"]
    assert "README.md" in summary["done"]
    assert summary["failed"] == []
    assert (root / "README.md").read_text(encoding="utf-8") == REAL_README


# ------------------------------------------------------- deterministic fix ----
def test_docs_fallback_replaces_a_five_line_title_and_prose_stub(
        tmp_path, monkeypatch):
    from pedacito import testsel

    root, plan, idx = _project(tmp_path, readme=STUB_FIVE_LINES)
    monkeypatch.setattr(testsel, "detect_test_command",
                        lambda _root, _cfg=None: "python -m pytest -q")
    summary = scaffold.build_docs(
        _Scripted(["no"]), _cfg(), idx, plan, verbose=False)

    assert summary["failed"] and "fallback" in summary["failed"][0][1]
    text = (root / "README.md").read_text(encoding="utf-8")
    assert "## Files" in text and "## Tests" in text
    assert "python -m pytest -q" in text
