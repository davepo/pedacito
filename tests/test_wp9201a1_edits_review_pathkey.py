"""WP-9201 Section 1a real-boundary regression tests.

Covers all three critical data-integrity areas without mocking away real
filesystems, WAL state, review staging/sign-off, or indexing:
(a) Diff Review mode write/append staging & rollback guard, partial accept
    re-indexing exclusion (R1-NEW-01, R4-NEW-04, R1-NEW-10), and dry-run
    external write honesty (R5-NEW-03).
(b) Atomic edit batch external-target safety (P1-1): mixed in-root +
    denied/failing external edit leaves zero in-root changes and clean WAL.
(c) Filesystem-aware path identity (W052): distinct Foo.py and foo.py on
    a case-sensitive filesystem across fileio.path_key, workspace._norm_path_key,
    structured edits, review dedupe/sign-off, and apply_edits_atomic.
(d) UTF-16LE with BOM (R6-NEW-03): clean AST indexing and apply_edits_atomic
    without false-stale aborts while preserving BOM and mixed EOLs.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import edits, fileio, index, review, security, session_ctx, workspace  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import Edit, StructuredEdit, StructuredIntent  # noqa: E402
from pedacito.loop.phases import execute_step  # noqa: E402


class _ScriptedClient:
    """Minimal LLMClient double that drives real Agent.gather/answer/apply."""

    def __init__(self, json_steps: list[dict], chat_replies: list[str]):
        self._json_steps = list(json_steps)
        self._chat_replies = list(chat_replies)
        self.stats = {
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost": 0.0,
            "seconds": 0.0,
        }
        self.chars_per_token = 4.0
        self.fewshot = []
        self.step_truncated = False
        self.truncated_field = ""
        self.stream_truncated = False
        self.last_finish_reason = "stop"
        self.last_reasoning_chars = 0
        self.site = ""
        self.cfg = None
        self.cancel_event = None

    def chat_json(self, messages, schema, max_tokens=512, **kw):
        self.stats["calls"] += 1
        if self._json_steps:
            return dict(self._json_steps.pop(0))
        return {"action": "done", "reasoning": "complete"}

    def chat(self, messages, max_tokens=2048, stream=False, **kw):
        self.stats["calls"] += 1
        if self._chat_replies:
            return self._chat_replies.pop(0)
        return "Done."


def _cfg_for_task(root: Path) -> Config:
    cfg = Config()
    cfg.sources = {}
    cfg.allow_write = True
    cfg.backup = True
    cfg.checkpoints = False
    cfg.verify_answer = "off"
    cfg.post_edit_check = False
    cfg.auto_heal_imports = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.incremental_edit_loop = False
    cfg.context_tokens = 32768
    cfg.max_tokens_answer = 4096
    cfg.max_tokens_step = 1024
    cfg._root = str(root)
    return cfg


def _drive_review_once(root: Path, cfg: Config, client: _ScriptedClient,
                       task: str, *, action: str,
                       files: list[str] | None = None):
    """Run execute_step.run_task in review mode with a real ReviewQueue."""
    idx = index.build([str(root)], cfg, root=root, summarise=False, verbose=False)
    agent = Agent(idx, client, cfg)
    q = review.ReviewQueue("ses-wp9201a1")
    observed_before_decision: dict[str, bytes] = {}
    decided = threading.Event()

    def listener(staged):
        def _decide():
            for d in staged.diffs:
                if not Path(d.rel).is_absolute():
                    p = Path(root) / d.rel
                    if p.exists():
                        observed_before_decision[d.rel] = p.read_bytes()
            ok, detail = q.decide(staged.review_id, action, files=files)
            assert ok, detail
            decided.set()

        threading.Thread(target=_decide, daemon=True).start()

    q.set_listener(listener)
    ctx = session_ctx.SessionContext(
        session_id="ses-wp9201a1", root=root, cfg=cfg, review_queue=q,
    )
    with session_ctx.use_session(ctx):
        tr = execute_step.run_task(
            root, cfg, client, agent, idx, task, apply=False, review=True,
        )
    assert decided.wait(5.0)
    return tr, observed_before_decision


# ---------------------------------------------------------------------------
# (a) Diff Review write/append staging, Reject/Accept honesty, partial accept
#     re-index exclusion, and dry-run external write honesty
# ---------------------------------------------------------------------------

def test_a1_diff_review_gather_write_reject_leaves_disk_untouched(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "test_todo.py"
    baseline = "def test_old():\n    assert 1 == 1\n"
    target.write_text(baseline, encoding="utf-8", newline="\n")

    cfg = _cfg_for_task(root)
    client = _ScriptedClient(
        json_steps=[
            {"action": "read", "file": "test_todo.py", "start": 1, "end": 10,
             "reasoning": "read test file"},
            {"action": "write", "file": "test_todo.py",
             "content": "def test_new():\n    assert 2 == 2\n",
             "reasoning": "rewrite test file"},
            {"action": "done", "reasoning": "staged"},
        ],
        chat_replies=["Staged the new test file."],
    )

    tr, before_dec = _drive_review_once(
        root, cfg, client, "Update test_todo.py", action="reject",
    )

    assert tr.applied is False
    assert before_dec["test_todo.py"] == baseline.encode("utf-8")
    assert target.read_text(encoding="utf-8") == baseline
    assert any("not written (cancelled)" in r.message for r in tr.results)


def test_a2_diff_review_gather_append_plus_answer_accept_no_duplicate(tmp_path):
    """R4-NEW-04: gather append + answer block must never double-apply lines."""
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "ROUND4_PRIOR.md"
    baseline = "# Round 4 Prior Work\n\nBaseline file.\n"
    target.write_text(baseline, encoding="utf-8", newline="\n")

    cfg = _cfg_for_task(root)
    marker = "ROUND4-PRIOR-COMPLETED-EDIT"
    answer_block = (
        "Added marker.\n\n"
        "--- FILE: ROUND4_PRIOR.md\n"
        "<<<<<<< SEARCH\n"
        "Baseline file.\n"
        "=======\n"
        "Baseline file.\n\n"
        f"{marker}\n"
        ">>>>>>> REPLACE\n"
    )
    client = _ScriptedClient(
        json_steps=[
            {"action": "read", "file": "ROUND4_PRIOR.md", "start": 1, "end": 10,
             "reasoning": "read doc"},
            {"action": "append", "file": "ROUND4_PRIOR.md",
             "content": f"{marker}\n", "reasoning": "append marker"},
            {"action": "done", "reasoning": "ready"},
        ],
        chat_replies=[answer_block],
    )

    tr, before_dec = _drive_review_once(
        root, cfg, client, f"Append {marker} to ROUND4_PRIOR.md",
        action="apply",
    )

    # Disk stayed untouched while review was pending.
    assert before_dec["ROUND4_PRIOR.md"] == baseline.encode("utf-8")
    assert tr.applied is True
    final_text = target.read_text(encoding="utf-8")
    assert final_text.count(marker) == 1
    assert final_text == f"# Round 4 Prior Work\n\nBaseline file.\n\n{marker}\n"


def test_a3_partial_diff_review_accept_excludes_unaccepted_from_reindex(
        tmp_path, capsys):
    """R1-NEW-10: declining test_todo.py in partial accept must not warn stale."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "seed.py").write_text("X = 1\n", encoding="utf-8")

    cfg = _cfg_for_task(root)
    answer_blocks = (
        "Created both files.\n\n"
        "--- FILE: todo.py\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "def add(x):\n    return x\n"
        ">>>>>>> REPLACE\n\n"
        "--- FILE: test_todo.py\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "def test_add():\n    assert True\n"
        ">>>>>>> REPLACE\n"
    )
    client = _ScriptedClient(
        json_steps=[
            {"action": "read", "file": "seed.py", "start": 1, "end": 5,
             "reasoning": "read seed"},
            {"action": "done", "reasoning": "ready"},
        ],
        chat_replies=[answer_blocks],
    )

    tr, _ = _drive_review_once(
        root, cfg, client, "Create todo.py and test_todo.py",
        action="apply", files=["todo.py"],
    )

    err = capsys.readouterr().err
    assert "could not be re-indexed" not in err
    assert "index left stale" not in err
    assert tr.applied is True
    assert (root / "todo.py").is_file()
    assert not (root / "test_todo.py").exists()
    assert "todo.py" in tr.idx.files
    assert "test_todo.py" not in tr.idx.files
    assert tr.changed == ["todo.py"]


def test_a4_dry_run_external_write_honest_status_and_no_disk_write(
        tmp_path, monkeypatch):
    """R5-NEW-03: dry-run external write never touches disk or emits green ok."""
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    root = tmp_path / "proj"
    root.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()
    outside = ext / "outside.txt"
    outside.write_text("original-outside\n", encoding="utf-8")

    cfg = _cfg_for_task(root)
    cfg.allowed_write_roots = (str(ext),)
    idx = index.build([str(root)], cfg, root=root, summarise=False, verbose=False)
    client = _ScriptedClient(
        json_steps=[
            {"action": "write", "file": str(outside),
             "content": "changed-outside\n", "reasoning": "write external"},
            {"action": "done", "reasoning": "done"},
        ],
        chat_replies=["Dry run finished."],
    )
    agent = Agent(idx, client, cfg)
    emitted: list[tuple[str, dict]] = []

    class _SpyEvents:
        def emit(self, kind, **fields):
            emitted.append((kind, fields))

    agent.events = _SpyEvents()
    tr = execute_step.run_task(
        root, cfg, client, agent, idx, f"Update {outside}",
        apply=False, review=False,
    )

    assert outside.read_text(encoding="utf-8") == "original-outside\n"
    assert tr.applied is False
    write_steps = [f for k, f in emitted if k == "step" and f.get("action") == "write"]
    assert write_steps, "expected a step event for the dry-run write"
    assert write_steps[0].get("error") is True
    assert write_steps[0].get("dry_run") is True


# ---------------------------------------------------------------------------
# (b) Atomic edit batch external-target safety (P1-1)
# ---------------------------------------------------------------------------

def test_b_atomic_batch_mixed_in_root_and_denied_external_aborts_all(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    security.install_permission_hook(None)
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()
    in_root = proj / "app.py"
    in_root.write_text("LIMIT = 10\n", encoding="utf-8")
    outside = ext / "outside.txt"
    outside.write_text("OUT = 1\n", encoding="utf-8")

    cfg = Config()
    cfg.sources = {}
    cfg.allowed_write_roots = ()
    cfg.atomic_edits = True

    batch = [
        Edit("app.py", "LIMIT = 10", "LIMIT = 99"),
        Edit(str(outside), "OUT = 1", "OUT = 99"),
    ]
    results = edits.apply_edits_atomic(proj, batch, backup=True, cfg=cfg)

    assert any(not r.ok for r in results)
    assert not any(r.ok for r in results)
    # Zero partial commit: in-root file and external file are untouched.
    assert in_root.read_text(encoding="utf-8") == "LIMIT = 10\n"
    assert outside.read_text(encoding="utf-8") == "OUT = 1\n"
    # Clean WAL state: no lingering active transactions or preimage dirs.
    atomic_dir = proj / ".pedacito" / "atomic"
    if atomic_dir.exists():
        leftover = [p.name for p in atomic_dir.iterdir() if p.name != ".lock"]
        assert leftover == []


def test_b2_atomic_batch_rolls_back_first_external_when_second_external_fails(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    security.install_permission_hook(None)
    proj = tmp_path / "proj"
    proj.mkdir()
    ext_ok = tmp_path / "ext_ok"
    ext_ok.mkdir()
    ext_denied = tmp_path / "ext_denied"
    ext_denied.mkdir()

    in_root = proj / "app.py"
    in_root.write_text("LIMIT = 10\n", encoding="utf-8")
    ok_file = ext_ok / "first.txt"
    ok_file.write_text("FIRST = 1\n", encoding="utf-8")
    denied_file = ext_denied / "second.txt"
    denied_file.write_text("SECOND = 1\n", encoding="utf-8")

    cfg = Config()
    cfg.sources = {}
    cfg.allowed_write_roots = (str(ext_ok),)
    cfg.atomic_edits = True

    batch = [
        Edit("app.py", "LIMIT = 10", "LIMIT = 99"),
        Edit(str(ok_file), "FIRST = 1", "FIRST = 99"),
        Edit(str(denied_file), "SECOND = 1", "SECOND = 99"),
    ]
    results = edits.apply_edits_atomic(proj, batch, backup=True, cfg=cfg)

    assert not any(r.ok for r in results)
    assert in_root.read_text(encoding="utf-8") == "LIMIT = 10\n"
    assert ok_file.read_text(encoding="utf-8") == "FIRST = 1\n"
    assert denied_file.read_text(encoding="utf-8") == "SECOND = 1\n"
    atomic_dir = proj / ".pedacito" / "atomic"
    if atomic_dir.exists():
        leftover = [p.name for p in atomic_dir.iterdir() if p.name != ".lock"]
        assert leftover == []


# ---------------------------------------------------------------------------
# (c) Case-sensitive path identity (W052): Foo.py vs foo.py
# ---------------------------------------------------------------------------

def test_c_case_sensitive_foo_and_Foo_kept_distinct_end_to_end(tmp_path):
    if not fileio.is_path_case_sensitive(tmp_path):
        pytest.skip("requires a case-sensitive filesystem")

    proj = tmp_path / "proj"
    proj.mkdir()
    upper = proj / "Foo.py"
    lower = proj / "foo.py"
    upper.write_text("class Box:\n    LABEL = 'upper'\n", encoding="utf-8")
    lower.write_text("class box:\n    LABEL = 'lower'\n", encoding="utf-8")
    assert upper.stat().st_ino != lower.stat().st_ino

    assert fileio.path_key("Foo.py", root=proj) == "Foo.py"
    assert fileio.path_key("foo.py", root=proj) == "foo.py"
    assert workspace._norm_path_key(upper) != workspace._norm_path_key(lower)

    # 1. Structured edits preserve both distinct files and contents.
    mat = edits.materialize_structured_edits(
        proj,
        [
            StructuredIntent("Foo.py", "Box", "update upper label"),
            StructuredIntent("foo.py", "box", "update lower label"),
        ],
        [
            StructuredEdit("search_replace", "Foo.py", "Box",
                           "LABEL = 'upper'", "LABEL = 'UPPER-STRUCT'"),
            StructuredEdit("search_replace", "foo.py", "box",
                           "LABEL = 'lower'", "LABEL = 'LOWER-STRUCT'"),
        ],
    )
    assert mat.ok, mat.errors
    assert set(mat.files) == {"Foo.py", "foo.py"}
    assert "UPPER-STRUCT" in mat.buffers["Foo.py"]
    assert "LOWER-STRUCT" not in mat.buffers["Foo.py"]
    assert "LOWER-STRUCT" in mat.buffers["foo.py"]
    assert "UPPER-STRUCT" not in mat.buffers["foo.py"]

    # 2. Review dedupe + write_files keep both distinct.
    diffs = review.diffs_from_results(mat.results, proj)
    deduped, dup_errors = review.dedupe_review_diffs(diffs, root=proj)
    assert not dup_errors
    assert {d.rel for d in deduped} == {"Foo.py", "foo.py"}
    ok, detail = review.write_files(proj, deduped, None)
    assert ok, detail
    assert "UPPER-STRUCT" in upper.read_text(encoding="utf-8")
    assert "LOWER-STRUCT" in lower.read_text(encoding="utf-8")

    # 3. apply_edits_atomic commits both without false-stale abort.
    cfg = Config()
    cfg.sources = {}
    cfg.atomic_edits = True
    atomic_res = edits.apply_edits_atomic(
        proj,
        [
            Edit("Foo.py", "LABEL = 'UPPER-STRUCT'", "LABEL = 'UPPER-ATOMIC'"),
            Edit("foo.py", "LABEL = 'LOWER-STRUCT'", "LABEL = 'LOWER-ATOMIC'"),
        ],
        backup=False,
        cfg=cfg,
    )
    assert len(atomic_res) == 2 and all(r.ok for r in atomic_res), atomic_res
    assert "UPPER-ATOMIC" in upper.read_text(encoding="utf-8")
    assert "LOWER-ATOMIC" in lower.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# (d) UTF-16LE BOM indexing & atomic edit (R6-NEW-03)
# ---------------------------------------------------------------------------

def test_d_utf16le_bom_indexed_and_applied_atomically(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    target = proj / "utf16_mixed.py"
    raw_text = "LIMIT = 10\r\ndef get_limit():\n    return LIMIT\r\n"
    target.write_bytes(b"\xff\xfe" + raw_text.encode("utf-16-le"))

    cfg = Config()
    cfg.sources = {}
    cfg.atomic_edits = True

    idx = index.build([str(proj)], cfg, root=proj, summarise=False, verbose=False)
    err = capsys.readouterr().err
    assert "syntax error" not in err
    assert "utf16_mixed.py" in idx.files
    assert any(c.qualname == "get_limit" for c in idx.in_file("utf16_mixed.py"))

    res = edits.apply_edits_atomic(
        proj,
        [Edit("utf16_mixed.py", "LIMIT = 10", "LIMIT = 25")],
        backup=True,
        cfg=cfg,
    )
    assert len(res) == 1 and res[0].ok, res
    raw_after = target.read_bytes()
    assert raw_after.startswith(b"\xff\xfe")
    assert raw_after[2:].decode("utf-16-le") == (
        "LIMIT = 25\r\ndef get_limit():\n    return LIMIT\r\n"
    )

    idx = index.reindex_file(idx, "utf16_mixed.py", cfg)
    err2 = capsys.readouterr().err
    assert "could not be re-indexed" not in err2
    assert "index left stale" not in err2
