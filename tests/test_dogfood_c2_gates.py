"""R-206 regression tests for the v0.8.6 Cycle 2 dogfood gate fix (B10).

Deterministic, offline coverage for the defect fixed in Repair Work Package
R-206:

* B10 -- a task that names its edit targets in a positive sentence and ends
  with a RELATIVE exclusion ("Update src/sonar.js and tests/sonar.test.js ...
  Do not modify any other file.") must NOT be misread as a blanket ban on the
  named targets. The named files stay editable while every OTHER existing
  file is still refused. A genuine absolute blanket rule ("Do not modify any
  existing file", "Only create new files") keeps forbidding ALL existing
  files, and an explicit hard-deny / preservation clause ("do not touch
  src/b.js", "leave src/b.js untouched") never becomes an exemption.

Every test is hermetic: no network, no model calls, no browser.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod, verify  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.loop import answer  # noqa: E402


# --------------------------------------------------------------------------- #
# shared fixtures
# --------------------------------------------------------------------------- #

def _project(tmp_path, files: dict[str, str]):
    """(root, idx, cfg) for a small on-disk project."""
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    cfg.use_memory = False
    cfg.backup = False
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx, cfg


def _agent(root, idx):
    return types.SimpleNamespace(index=idx)


class _Seq:
    """A minimal scripted answer client: one chat() reply per call, then ""."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.stream_truncated = False
        self.stats = {}

    def chat(self, messages, **kw):
        return self.replies.pop(0) if self.replies else ""

    def chat_json(self, messages, schema=None, **kw):
        return {"reasoning": "r", "action": "done"}


# =========================================================================== #
# B10 -- relative "any other file" exclusion exempts the named target files
# =========================================================================== #

_B10_TASK = (
    "Update src/sonar.js and tests/sonar.test.js to fix ping radius. "
    "Do not modify any other file."
)


def _sonar_project(tmp_path):
    return _project(tmp_path, {
        "src/sonar.js": "const pingRadius = 10;\n",
        "tests/sonar.test.js": "import '../src/sonar.js';\n",
        "src/main.js": "let z = 3;\n",
    })


def test_b10_named_targets_allowed_other_existing_file_refused(tmp_path):
    root, idx, _cfg = _sonar_project(tmp_path)
    agent = _agent(root, idx)
    deny, forbids, exempt = answer.negative_file_scope(_B10_TASK)
    # The relative "any other file" clause still reads as a blanket rule ...
    assert forbids is True
    assert deny == []
    # ... but the targets named in the positive sentence are exempt.
    assert "src/sonar.js" in exempt
    assert "tests/sonar.test.js" in exempt
    assert answer.forbidden_target_refusal(
        agent, "src/sonar.js", deny, forbids, set(), exempt) is None
    assert answer.forbidden_target_refusal(
        agent, "tests/sonar.test.js", deny, forbids, set(), exempt) is None
    # Any OTHER existing file is still out of scope.
    refusal = answer.forbidden_target_refusal(
        agent, "src/main.js", deny, forbids, set(), exempt)
    assert refusal and "forbids modifying existing files" in refusal


def test_b10_genuine_blanket_still_refuses_named_file(tmp_path):
    root, idx, _cfg = _sonar_project(tmp_path)
    agent = _agent(root, idx)
    deny, forbids, exempt = answer.negative_file_scope(
        "Do not modify any existing file.")
    assert forbids is True and exempt == []
    refusal = answer.forbidden_target_refusal(
        agent, "src/sonar.js", deny, forbids, set(), exempt)
    assert refusal and "forbids modifying existing files" in refusal


def test_b10_hard_deny_inside_relative_clause_still_refuses(tmp_path):
    root, idx, _cfg = _project(tmp_path, {
        "src/a.js": "let a = 1;\n",
        "src/b.js": "let b = 2;\n",
        "src/c.js": "let c = 3;\n",
    })
    agent = _agent(root, idx)
    task = "Edit src/a.js. Do not touch src/b.js or any other file."
    # The positive target is exempt; the hard-deny path never is.
    parsed = verify.blanket_exempt_paths(task)
    assert "src/a.js" in parsed
    assert "src/b.js" not in parsed
    deny, forbids, exempt = answer.negative_file_scope(task)
    assert "src/b.js" in deny
    assert answer.forbidden_target_refusal(
        agent, "src/a.js", deny, forbids, set(), exempt) is None
    refusal_b = answer.forbidden_target_refusal(
        agent, "src/b.js", deny, forbids, set(), exempt)
    assert refusal_b and "forbids modifying this file" in refusal_b


def test_b10_relative_tail_after_deny_list_refuses_other_files(tmp_path):
    """The verify-side gate sees the relative tail hanging off the deny list
    ("do not touch src/b.js or any other file"): the named target stays in
    scope, the hard-deny path and every OTHER existing file are refused."""
    root, _idx, _cfg = _project(tmp_path, {
        "src/a.js": "let a = 1;\n",
        "src/b.js": "let b = 2;\n",
        "src/c.js": "let c = 3;\n",
    })
    task = "Edit src/a.js. Do not touch src/b.js or any other file."
    assert verify._forbids_any_existing_file(task) is True
    denied = verify._deny_seed_filter(task, root=root)
    assert denied("src/a.js") is False
    assert denied("src/b.js") is True
    assert denied("src/c.js") is True


def test_b10_incremental_loop_applies_named_target(tmp_path):
    """End-to-end: the observed Cycle 2 refusal came from the apply path; the
    incremental edit loop must not refuse the explicitly named target."""
    root, idx, cfg = _sonar_project(tmp_path)
    cfg.incremental_edit_loop = True
    idx = index_mod.reindex_file(idx, "src/sonar.js", cfg, save=False)
    hunk = ("--- FILE: src/sonar.js\n<<<<<<< SEARCH\nconst pingRadius = 10;\n"
            "=======\nconst pingRadius = 12;\n>>>>>>> REPLACE\n")
    agent = Agent(idx, _Seq([hunk]), cfg)
    results, _reply, _findings = agent.apply_edit_intents(
        _B10_TASK, "gathered source",
        [{"file": "src/sonar.js", "symbol": "",
          "intended_change": "fix ping radius"}], verbose=False)
    assert results, "no result produced"
    assert "forbids modifying" not in results[0].message
    assert results[0].ok is True
    assert (root / "src/sonar.js").read_text(encoding="utf-8") == \
        "const pingRadius = 12;\n"


def test_b10_coverage_seed_filter_exempts_named_targets(tmp_path):
    root, _idx, _cfg = _sonar_project(tmp_path)
    denied = verify._deny_seed_filter(_B10_TASK, root=root)
    assert denied("src/sonar.js") is False
    assert denied("tests/sonar.test.js") is False
    assert denied("src/main.js") is True


# =========================================================================== #
# B10 -- parser level: relative wording variants and protected clauses
# =========================================================================== #

@pytest.mark.parametrize("tail", [
    "Do not modify any other file.",
    "Do not modify any other files.",
    "Do not touch other files.",
    "Do not modify no other files.",
    "Do not modify anything else.",
    "Do not change nothing else.",
])
def test_b10_relative_wording_collects_named_targets(tail):
    task = f"Update src/a.js and src/b.js. {tail}"
    exempt = verify.blanket_exempt_paths(task)
    assert "src/a.js" in exempt
    assert "src/b.js" in exempt


def test_b10_deny_clause_paths_never_exempt():
    task = ("Update src/a.js. Do not modify src/b.js or src/c.js. "
            "Do not touch any other file.")
    exempt = verify.blanket_exempt_paths(task)
    assert "src/a.js" in exempt
    assert "src/b.js" not in exempt
    assert "src/c.js" not in exempt


def test_b10_leave_untouched_paths_never_exempt(tmp_path):
    root, idx, _cfg = _project(tmp_path, {
        "src/a.js": "let a = 1;\n",
        "src/b.js": "let b = 2;\n",
    })
    agent = _agent(root, idx)
    task = ("Update src/a.js. Leave src/b.js untouched. "
            "Do not modify any other file.")
    deny, forbids, exempt = answer.negative_file_scope(task)
    assert forbids is True
    assert exempt == ["src/a.js"]
    assert answer.forbidden_target_refusal(
        agent, "src/a.js", deny, forbids, set(), exempt) is None
    refusal = answer.forbidden_target_refusal(
        agent, "src/b.js", deny, forbids, set(), exempt)
    assert refusal and "forbids modifying existing files" in refusal


@pytest.mark.parametrize("task", [
    "Update src/a.js. Do not modify any existing file.",
    "Update src/a.js. Never touch existing files.",
    "Only create new files. Add docs/NOTES.md.",
])
def test_b10_absolute_ban_gains_no_implicit_exemption(tmp_path, task):
    root, idx, _cfg = _project(tmp_path, {"src/a.js": "let a = 1;\n"})
    agent = _agent(root, idx)
    deny, forbids, exempt = answer.negative_file_scope(task)
    assert forbids is True and exempt == []
    refusal = answer.forbidden_target_refusal(
        agent, "src/a.js", deny, forbids, set(), exempt)
    assert refusal and "forbids modifying existing files" in refusal


def test_b10_exception_tail_still_wins_over_absolute_ban(tmp_path):
    """R-102 behaviour is preserved: an explicit exception tail on an absolute
    blanket rule still exempts exactly the named file."""
    root, idx, _cfg = _project(tmp_path, {
        "src/a.js": "let a = 1;\n",
        "src/b.js": "let b = 2;\n",
    })
    agent = _agent(root, idx)
    task = "Do not modify any existing file other than src/a.js."
    deny, forbids, exempt = answer.negative_file_scope(task)
    assert forbids is True and exempt == ["src/a.js"]
    assert answer.forbidden_target_refusal(
        agent, "src/a.js", deny, forbids, set(), exempt) is None
    assert answer.forbidden_target_refusal(
        agent, "src/b.js", deny, forbids, set(), exempt) is not None
