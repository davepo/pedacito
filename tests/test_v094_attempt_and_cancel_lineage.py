"""WP01: interrupted task lineage and warm-agent attempt isolation.

Covers root-task lineage propagation on cancellation/review checkpoints and
accepted effects, resuming an interrupted durable root lineage across a fresh
config/process boundary, and explicitly rebinding a persistent warm-session
agent at valid task boundaries after a same-model retry advanced the attempt
id without weakening stale-worker fences.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints, edits, fileio, loop, review  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm import CancelledError  # noqa: E402
from pedacito.loop import types as loop_types  # noqa: E402
from pedacito.loop.phases import execute_step  # noqa: E402
from pedacito.loop.types import task_context  # noqa: E402


def _cfg(**overrides) -> Config:
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.post_edit_check = False
    cfg.checkpoints = False
    cfg.backup = False
    cfg.verify_answer = "off"
    cfg.sources = {}
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _project(tmp_path: Path, name: str = "proj") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "a.py").write_text("VALUE = 0\n", encoding="utf-8")
    (root / "b.py").write_text("OTHER = 0\n", encoding="utf-8")
    (root / "unrelated.py").write_text("USER = 0\n", encoding="utf-8")
    return root


def _fake_idx(root: Path):
    return SimpleNamespace(root=root, generation=1, files=[],
                           chunks=[], code_files=[], reference_files=[])


def _result(rel: str, old: str, new: str):
    return edits.Result(
        True, rel, "proposed", before=old, after=new,
        sha=hashlib.sha256(old.encode("utf-8")).hexdigest())


def test_cancellation_checkpoint_carries_root_lineage_and_effects(
        tmp_path, monkeypatch):
    root = _project(tmp_path)
    cfg = _cfg(checkpoints=True)
    rid = "task_root_cancel_lineage"
    ctx = task_context(cfg)
    ctx.root_task_id = rid
    ctx.task_id = rid
    idx = _fake_idx(root)
    client = SimpleNamespace(stats={}, cancel_event=None)

    def fake_ladder(r, c, cl, ag, ix, task, **kw):
        fileio.write(r / "a.py", "VALUE = 1\n")
        raise CancelledError("Stopped by user; no further work was done.")

    monkeypatch.setattr(loop, "_run_ladder", fake_ladder)
    with pytest.raises(CancelledError):
        execute_step.run_task(root, cfg, client, SimpleNamespace(), idx,
                              "Update a.py")

    entries = list(checkpoints.list_checkpoints(root))
    cancel = [c for c in entries if c.get("mode") == "cancelled"]
    assert len(cancel) == 1, entries
    entry = cancel[0]
    assert entry["root_task_id"] == rid
    assert entry.get("pre_run") is not True
    pre = [c for c in entries if c.get("pre_run")]
    assert pre and pre[0]["root_task_id"] == rid
    assert entry["parent_id"] == pre[0]["id"]

    effects = checkpoints.list_accepted_effects(root, root_task_id=rid)
    assert effects, "cancellation checkpoint must commit captured effects"
    a_effects = [e for e in effects if e.get("path") == "a.py"]
    assert a_effects
    assert entry.get("accepted_effects")
    assert any(str(e.get("effect_id") or "") in entry["accepted_effects"]
               for e in a_effects)

    # Unrelated external edit survives; root undo reverses the partial write.
    (root / "unrelated.py").write_text("USER = 1\n", encoding="utf-8")
    result = checkpoints.undo_root_task(root, rid)
    assert result["ok"], result
    assert (root / "a.py").read_text(encoding="utf-8") == "VALUE = 0\n"
    assert (root / "unrelated.py").read_text(encoding="utf-8") == "USER = 1\n"


def test_resume_adopts_intended_root_lineage_across_fresh_cfg(
        tmp_path, monkeypatch):
    root = _project(tmp_path)
    task = "Update a.py and b.py"
    rid = "task_root_interrupted_resume"

    cfg1 = _cfg(checkpoints=True)
    ctx1 = task_context(cfg1)
    ctx1.root_task_id = rid
    ctx1.task_id = rid
    idx = _fake_idx(root)
    client = SimpleNamespace(stats={}, cancel_event=None)

    def cancel_ladder(r, c, cl, ag, ix, t, **kw):
        fileio.write(r / "a.py", "VALUE = 1\n")
        raise CancelledError("Stopped by user; no further work was done.")

    monkeypatch.setattr(loop, "_run_ladder", cancel_ladder)
    with pytest.raises(CancelledError):
        execute_step.run_task(root, cfg1, client, SimpleNamespace(), idx, task)

    # A fresh config (new process/session) has no root id yet. Resumed work
    # must adopt the interrupted head checkpoint's lineage, not mint a new one.
    cfg2 = _cfg(checkpoints=True)
    assert not getattr(cfg2, "_root_task_id", "")
    idx2 = _fake_idx(root)

    def resume_ladder(r, c, cl, ag, ix, t, **kw):
        fileio.write(r / "b.py", "OTHER = 1\n")
        return loop_types.TaskResult(
            [_result("b.py", "OTHER = 0\n", "OTHER = 1\n")],
            "done", True, ["b.py"], ix)

    monkeypatch.setattr(loop, "_run_ladder", resume_ladder)
    tr = execute_step.run_task(root, cfg2, client, SimpleNamespace(), idx2, task)
    assert tr.applied is True
    assert task_context(cfg2).root_task_id == rid
    entries = list(checkpoints.list_checkpoints(root))
    assert entries and all(c.get("root_task_id") == rid for c in entries)

    effects = checkpoints.list_accepted_effects(root)
    assert {e.get("path") for e in effects} >= {"a.py", "b.py"}
    assert all(e.get("root_task_id") == rid for e in effects)

    # Interrupted partial edit and resumed edit reverse together; unrelated
    # external work is preserved byte-for-byte.
    (root / "unrelated.py").write_text("USER = 2\n", encoding="utf-8")
    result = checkpoints.undo_root_task(root, rid)
    assert result["ok"], result
    assert (root / "a.py").read_text(encoding="utf-8") == "VALUE = 0\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "OTHER = 0\n"
    assert (root / "unrelated.py").read_text(encoding="utf-8") == "USER = 2\n"


def test_resume_lineage_ignores_completed_or_unrelated_head(tmp_path):
    root = _project(tmp_path)
    completed = checkpoints.ensure_baseline(
        root, "baseline", root_task_id="task_completed")
    fileio.write(root / "a.py", "VALUE = 9\n")
    checkpoints.create_checkpoint(root, "completed run",
                                  root_task_id="task_completed")
    assert checkpoints.head_id(root) != completed["id"]

    cfg = _cfg()
    assert loop_types.resume_task_lineage(root, cfg, "Update a.py") != (
        "task_completed")

    # An interrupted head for a DIFFERENT task is not adopted.
    root2 = _project(tmp_path, "proj2")
    checkpoints.acquire_pre_run_checkpoint(
        root2, "baseline before Original task", root_task_id="task_original")
    cfg2 = _cfg()
    adopted = loop_types.resume_task_lineage(
        root2, cfg2, "Different task title")
    assert adopted != "task_original"


def test_review_acceptance_checkpoint_and_effect_keep_root_lineage(
        tmp_path, monkeypatch):
    root = _project(tmp_path)
    rid = "task_root_review_lineage"
    cfg = _cfg(checkpoints=True)
    # No cfg root id: lineage must resolve from the active pre-run effect
    # context and propagate to both the review checkpoint and accepted effect.
    checkpoints.acquire_pre_run_checkpoint(
        root, "baseline before review", root_task_id=rid)
    results = [_result("a.py", "VALUE = 0\n", "VALUE = 5\n")]

    def fake_run(page, nonce, writer, **kw):
        ok, detail = writer()
        assert ok, detail
        return "applied", "written"

    monkeypatch.setattr(review, "run", fake_run)
    out = execute_step._review(root, results, "Update a.py", cfg, None,
                               "stamp-review")
    assert out and out[0].message == "applied via review"
    head = checkpoints.list_checkpoints(root)
    by_id = {c["id"]: c for c in head}
    cp = by_id[checkpoints.head_id(root)]
    assert cp["root_task_id"] == rid
    effects = checkpoints.list_accepted_effects(root, root_task_id=rid)
    assert effects and effects[0]["path"] == "a.py"
    assert effects[0]["checkpoint_id"] == cp["id"]
    assert effects[0]["acceptance_type"] == "review"


def test_warm_agent_rebinds_at_task_boundary_after_retry(tmp_path, monkeypatch):
    root = _project(tmp_path)
    cfg = _cfg(auto_escalate=True, max_task_seconds=0,
               max_task_completion_tokens=0, max_total_model_calls=0)
    idx = _fake_idx(root)
    client = SimpleNamespace(stats={"completion_tokens": 0, "calls": 0},
                             cancel_event=None)
    agent = Agent(idx, client, cfg)
    ctx = task_context(cfg)
    ctx.attempt_id = 1
    cfg._attempt_id = 1
    agent._attempt_id = 1

    # First task: same-model escalation retry advances attempt_id 1 -> 2.
    cfg._pending_escalation_reason = "semantic failure"
    seen_attempts: list[int] = []

    def fake_once(r, c, cl, ag, ix, task, **kw):
        seen_attempts.append(int(task_context(c).attempt_id))
        return loop_types.TaskResult(
            [], "I produced an empty reply.", False, [], ix, tests_ok=False)

    monkeypatch.setattr(loop, "_run_task_once", fake_once)
    tr = execute_step._run_ladder_inner(
        root, cfg, client, agent, idx, "Update a.py", apply=True)
    assert seen_attempts == [1, 2]
    assert ctx.attempt_id == 2
    assert cfg._attempt_id == 2
    assert tr._attempt_id == 2
    # The attempt-1 agent object is still stale until a new task boundary.
    assert agent._attempt_id == 1
    assert agent._attempt_is_current() is False
    stale_reply = (
        "--- FILE: a.py\n<<<<<<< SEARCH\nVALUE = 0\n=======\n"
        "VALUE = 99\n>>>>>>> REPLACE\n")
    blocked = agent._apply_once(stale_reply, dry_run=False)
    assert blocked and all(not r.ok for r in blocked)
    assert "stale" in blocked[0].message.lower()
    assert (root / "a.py").read_text(encoding="utf-8") == "VALUE = 0\n"

    # Next new task/request is a valid boundary: run_task rebinds the persistent
    # agent to the current attempt so gathering succeeds across five asks.
    calls: list[tuple[int, bool]] = []

    def fake_ladder(r, c, cl, ag, ix, task, **kw):
        calls.append((int(getattr(ag, "_attempt_id", 0)),
                      ag._attempt_is_current()))
        return loop_types.TaskResult(
            [], "No changes: already correct", False, [], ix,
            settled=False, no_change_needed=True)

    monkeypatch.setattr(loop, "_run_ladder", fake_ladder)
    for _ in range(5):
        res = execute_step.run_task(root, cfg, client, agent, idx,
                                    "Check a.py")
        assert res.no_change_needed is True
        assert agent._attempt_id == 2
        assert agent._attempt_is_current() is True
    assert calls == [(2, True)] * 5


def test_explicit_bind_attempt_does_not_weaken_stale_fence(tmp_path):
    root = _project(tmp_path)
    cfg = _cfg()
    idx = _fake_idx(root)
    client = SimpleNamespace(stats={}, cancel_event=None)
    agent = Agent(idx, client, cfg)
    ctx = task_context(cfg)
    ctx.attempt_id = 1
    cfg._attempt_id = 1
    agent._attempt_id = 1
    assert agent._attempt_is_current() is True

    ctx.attempt_id = 2
    cfg._attempt_id = 2
    assert agent._attempt_is_current() is False
    # No implicit healing in the fence.
    assert agent._attempt_is_current() is False
    assert agent.bind_attempt() == 2
    assert agent._attempt_is_current() is True
    assert agent._attempt_id == 2
