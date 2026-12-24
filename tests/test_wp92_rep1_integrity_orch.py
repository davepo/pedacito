"""WP-92 REP-1 real-boundary regression tests.

Covers the seven post-dogfood defects:
  1. W059 fail-closed checkpoint fast-path writability probe (rename/apply);
  2. R1-NEW-02 successful ranged reads satisfy file-read requirements;
  3. R1-NEW-D malformed prose/placeholder write paths never reach disk;
  4. R4-NEW-09 real delegation briefs, patch-back event, dirty-file
     preservation, and temporary sub-* branch cleanup;
  5. R11-NEW-03 offline/clean-cache tree-sitter unavailable degrades cleanly;
  6. R7V2-NEW-06 non-git scheduler run does not self-conflict on run.lock;
  7. R8-NEW-08 auto --worktree startup rollback and R8-NEW-12 explicit
     campaign mutex_groups from spec JSON.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    campaign,
    checkpoints,
    chunker_ts,
    edits,
    index as index_mod,
    interleaved,
    scheduler,
    session_ctx,
    subagent,
    workspace,
)
from pedacito.agent import Agent  # noqa: E402
from pedacito.cli import _cmd_rename  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits.validate_targets import (  # noqa: E402
    _validate,
    syntax_check,
)


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _cfg(**attrs) -> Config:
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    cfg.backup = False
    for key, value in attrs.items():
        setattr(cfg, key, value)
    return cfg


def _index(root: Path, cfg) -> object:
    return index_mod.build([str(root)], cfg, client=None, summarise=False,
                           root=root, verbose=False)


class _StepClient:
    """Deterministic chat_json double for the real gather boundary."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.i = 0
        self.n = 0
        self.stats = {"calls": 0, "prompt_tokens": 0,
                      "completion_tokens": 0}
        self.stream_truncated = False
        self.step_truncated = False
        self.truncated_field = ""
        self.last_finish_reason = ""

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        self.n += 1
        self.stats["calls"] += 1
        if self.i < len(self.steps):
            step = self.steps[self.i]
            self.i += 1
        else:
            step = {"action": "done"}
        return step

    def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
        return ""


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True,
        text=True, encoding="utf-8", timeout=60,
    ).stdout


def _init_git(root: Path) -> None:
    if not shutil.which("git"):
        pytest.skip("git is not installed")
    root.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init", "-q"],
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "t"],
        ["config", "core.autocrlf", "false"],
    ):
        _git(root, *args)


# ---------------------------------------------------------------- 1. W059
def test_w059_rename_fail_closed_when_checkpoint_store_read_only(
        tmp_path, capsys):
    if os.name == "nt":
        pytest.skip("POSIX chmod read-only directory semantics")
    root = tmp_path / "proj"
    root.mkdir()
    target = _write(root, "rename_target.py",
                    "def old_func():\n    return 1\n")
    cp1 = checkpoints.create_checkpoint(root, "base", mode="manual")
    before = target.read_bytes()
    manifests_before = sorted(
        p.name for p in (
            checkpoints.checkpoint_root(root) / checkpoints.MANIFEST_DIR
        ).glob("*.json"))
    ckpt_dir = checkpoints.checkpoint_root(root)
    os.chmod(ckpt_dir, 0o555)
    try:
        args = SimpleNamespace(
            old="old_func", new="new_func", file=None, strings=False,
            include_labels=False, apply=True, root=str(root), config=None,
            profile=None, paths=[],
        )
        code = _cmd_rename(args)
    finally:
        os.chmod(ckpt_dir, 0o755)
    err = capsys.readouterr().err
    assert code == 2 and "checkpoint" in err.lower()
    assert target.read_bytes() == before
    assert checkpoints.head_id(root) == cp1["id"]
    assert sorted(
        p.name for p in (ckpt_dir / checkpoints.MANIFEST_DIR).glob("*.json")
    ) == manifests_before
    assert not list(ckpt_dir.glob(".write-probe-*"))


# -------------------------------------------------------- 2. R1-NEW-02
def test_r1_new_02_ranged_reads_satisfy_file_read_requirements(tmp_path):
    root = tmp_path / "proj"
    files = ("alpha.txt", "beta.txt", "gamma.txt", "delta.txt")
    for name in files:
        lines = [f"header {name}"] + [f"pad {name} {i}" for i in range(2, 50)] \
            + [f"tail {name}", "END"]
        _write(root, name, "\n".join(lines) + "\n")
    cfg = _cfg()
    idx = _index(root, cfg)
    task = (
        "Every one of alpha.txt, beta.txt, gamma.txt and delta.txt ends "
        "with a line END. In each of these four files, replace the final "
        "line END with two lines: END and CHANGE_MARKER_7419."
    )
    steps = [{"action": "done", "reasoning": "identified all files"}]
    for name in files:
        steps.append({
            "action": "read", "file": name, "start": 49, "end": 51,
            "reasoning": "read end of file",
        })
    steps.append({"action": "done", "reasoning": "read all targets"})
    client = _StepClient(steps)
    agent = Agent(idx, client, cfg)
    agent.gather(task, verbose=False)
    assert client.n == 6, f"ranged reads looped: {agent.steps_log}"
    assert agent._compute_unread(task) == []
    assert all(req.state == "READ"
               for req in agent.requirements.items if req.kind == "edit")

    # A stray `symbol` alongside an explicit range is ignored (small-model
    # R1-NEW-02 repro: read delta.txt start=... end=... symbol=END).
    client2 = _StepClient([
        {"action": "read", "file": name, "start": 49, "end": 51,
         "symbol": "END", "reasoning": "read end"}
        for name in files
    ] + [{"action": "done", "reasoning": "read all targets"}])
    agent2 = Agent(idx, client2, cfg)
    agent2.gather(task, verbose=False)
    assert client2.n == 5
    assert agent2._compute_unread(task) == []
    assert set(agent2._read_spans) == set(files)


# -------------------------------------------------------- 3. R1-NEW-D
def test_r1_new_d_malformed_write_paths_never_create_files(tmp_path):
    bad = "N/A (applies to alpha.txt, beta.txt, gamma.txt, and delta.txt)"
    root = tmp_path / "proj"
    _write(root, "alpha.txt", "A\n")
    _write(root, "beta.txt", "B\n")
    cfg = _cfg(allow_write=True, auto_allowlist=False)
    idx = _index(root, cfg)
    for malformed in (bad, "N/A", "Target files: alpha.txt, beta.txt"):
        agent = Agent(idx, _StepClient([
            {"action": "write", "file": malformed, "content": "junk\n",
             "reasoning": "write"},
            {"action": "done"},
        ]), cfg)
        agent.gather("Update alpha.txt and beta.txt", verbose=False)
        assert not (root / "N").exists()
        assert not (root / malformed).exists()
        assert (root / "alpha.txt").read_text(encoding="utf-8") == "A\n"
        assert (root / "beta.txt").read_text(encoding="utf-8") == "B\n"

    # Direct edit engine boundary.
    result = edits.apply_edits(
        root, [edits.Edit(bad, "", "junk\n")], backup=False)
    assert result and not result[0].ok
    assert not (root / "N").exists()

    # Interleaved tool boundary.
    class _Client:
        def __init__(self):
            self.n = 0
            self.last_finish_reason = "stop"

        def chat(self, messages, max_tokens, **kw):
            self.n += 1
            if self.n == 1:
                return json.dumps({
                    "tool": "write_file",
                    "arguments": {"file": bad, "content": "junk\n"},
                })
            return '{"tool": "finish", "arguments": {"summary": "done"}}'

    agent_i = Agent(idx, _Client(), cfg)
    res = interleaved.run_interleaved(
        agent_i, "Update alpha.txt and beta.txt", apply=True,
        checkpoint=False)
    assert not res.changed_files
    assert not (root / "N").exists()


# -------------------------------------------------------- 4. R4-NEW-09
def test_r4_new_09_real_briefs_patchback_dirty_preserve_and_branch_cleanup(
        tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("git is not installed")
    root = tmp_path / "proj"
    _init_git(root)
    alpha = _write(root, "alpha.py", "VALUE = 1\n")
    readme = _write(root, "README.md", "original readme\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    readme.write_text("user dirty readme\n", encoding="utf-8", newline="\n")

    prompt = ("Fix the bug in alpha.py and preserve my edits. "
              "Do not modify README.md.")
    cfg = _cfg(
        allow_write=True, allow_subagents=True,
        permission_mode="workspace-write",
        active_profile="w4b",
        model="Qwen3.5-4B",
        base_url="http://127.0.0.1:8080/v1",
        provider="openai",
    )
    cfg._root = str(root)
    cfg.profiles = {
        "w4b": {"model": "Qwen3.5-4B",
                "base_url": "http://127.0.0.1:8080/v1",
                "provider": "openai"},
        "w9b": {"model": "Qwen3.5-9B",
                "base_url": "http://127.0.0.1:8080/v1",
                "provider": "openai"},
    }
    cfg.roles = {}
    plan = SimpleNamespace(
        prompt=prompt,
        workers=[SimpleNamespace(evidence_scope=("alpha.py",))],
    )
    cfg._delegation_plan = plan

    events: list[tuple[str, dict]] = []
    parent = session_ctx.SessionContext(
        root=root, cfg=cfg, idx=None, client=None, mode="interactive")
    parent.event_bus = SimpleNamespace(
        emit=lambda kind, **fields: events.append((kind, fields)))

    def runner(ctx, spec, evidence=None):
        assert prompt in spec.brief
        assert "alpha.py" in spec.brief
        assert "Delegated general stage for" not in spec.brief
        (ctx.root / "alpha.py").write_text(
            "VALUE = 2\n", encoding="utf-8", newline="\n")
        return subagent.SubagentOutcome(
            "general", ctx.session_id, True, "updated alpha.py", [])

    # Real git scheduler boundary: placeholder brief materialized, edit
    # patch-backed into parent, dirty README preserved, temp branch removed.
    out = subagent.run_parallel_subagents(
        parent,
        [subagent.SubagentSpec(
            "general", "Delegated general stage for w9b",
            evidence_scope=("alpha.py",), profile="w9b", child_id="sub-1")],
        runner=runner,
    )
    assert out and out[0].ok
    assert out[0].patch_result is not None
    assert out[0].patch_result.action == "applied"
    assert alpha.read_text(encoding="utf-8") == "VALUE = 2\n"
    assert readme.read_text(encoding="utf-8") == "user dirty readme\n"
    assert any(kind == "subagent_patchback" and fields.get("action") == "applied"
               for kind, fields in events)
    branches = _git(root, "branch", "--list", "pedacito/sub-*").strip()
    assert branches == ""

    # No-op worker also must not leak its temporary worktree/branch.
    events.clear()

    def noop_runner(ctx, spec, evidence=None):
        return subagent.SubagentOutcome(
            "general", ctx.session_id, True, "no changes", [])

    out2 = subagent.run_parallel_subagents(
        parent,
        [subagent.SubagentSpec(
            "general", "Delegated general stage for w9b",
            evidence_scope=("alpha.py",), profile="w9b", child_id="sub-2")],
        runner=noop_runner,
    )
    assert out2 and out2[0].ok
    assert _git(root, "branch", "--list", "pedacito/sub-*").strip() == ""
    assert list((root / ".pedacito" / "worktrees").glob("sub-*")) == []


def test_roles_derive_config_ignores_live_server_metadata_keys():
    from pedacito import roles as roles_mod
    cfg = _cfg(
        active_profile="w9b",
        model="Qwopus3.5-9B",
        base_url="http://127.0.0.1:11434/v1",
        provider="openai",
    )
    cfg.profiles = {
        "w9b": {
            "model": "Qwopus3.5-9B",
            "base_url": "http://127.0.0.1:11434/v1",
            "labels": ["chat", "tool-calling"],
            "recipe": "llamacpp",
            "vision": False,
            "is_image_model": False,
        },
        "w4b": {
            "model": "Qwen3.5-4B-3D-Coder-Q8_0",
            "base_url": "http://127.0.0.1:11434/v1",
            "labels": ["chat", "vision", "tool-calling"],
            "recipe": "llamacpp",
            "vision": True,
            "is_image_model": False,
        },
    }
    derived = roles_mod.derive_config(cfg, "w4b")
    assert derived is not None
    assert derived.model == "Qwen3.5-4B-3D-Coder-Q8_0"
    assert derived.active_profile == "w4b"


def test_r4_new_09_gather_roster_passes_real_prompt_targets_and_scope(
        tmp_path, monkeypatch):
    root = tmp_path / "proj"
    _write(root, "alpha.py", "A = 1\n")
    _write(root, "beta.py", "B = 1\n")
    cfg = _cfg(
        allow_write=True, allow_subagents=True,
        prompt_pack="tiny", active_profile="w4b",
        model="Qwen3.5-4B", base_url="http://127.0.0.1:8080/v1",
        provider="openai",
    )
    cfg.profiles = {
        "w4b": {"model": "Qwen3.5-4B",
                "base_url": "http://127.0.0.1:8080/v1",
                "provider": "openai"},
        "w9b": {"model": "Qwen3.5-9B",
                "base_url": "http://127.0.0.1:8080/v1",
                "provider": "openai"},
    }
    prompt = "Fix bugs in alpha.py and beta.py. Have w9b review."
    from pedacito import delegation_plan as dp
    plan = dp.build_delegation_plan(
        cfg, prompt, parent_ref="w4b",
        workers=[{"profile": "w9b", "role": "general",
                  "evidence_scope": ["alpha.py"]},
                 {"profile": "w4b", "role": "verifier"}],
        available_profiles={"w4b": True, "w9b": True})
    assert plan.valid, plan.issues
    cfg._delegation_plan = plan
    cfg._delegation_plan_executed = False
    idx = _index(root, cfg)
    seen: list[dict] = []

    def fake_dispatch(index, config, client, step, **kw):
        seen.append(dict(step))
        return "SUBAGENT RESULT (role=general): done"

    import pedacito.tools.execution as execution_mod
    monkeypatch.setattr(execution_mod, "tool_task_dispatch", fake_dispatch)
    agent = Agent(idx, _StepClient([{"action": "done"}]), cfg)
    agent.gather(prompt, verbose=False)
    assert seen, "approved roster did not dispatch"
    items = seen[0].get("tasks") or [seen[0]]
    assert len(items) == 2
    for item in items:
        content = str(item.get("content") or "")
        assert prompt in content
        assert "alpha.py" in content and "beta.py" in content
        assert not content.startswith(("Delegated ", "Independent review by "))
    assert "alpha.py" in str(items[0].get("content"))
    assert "scoped context" in str(items[0].get("content")).lower()


# -------------------------------------------------------- 5. R11-NEW-03
def test_r11_new_03_ts_go_edits_degrade_on_missing_grammar(
        tmp_path, monkeypatch):
    import pedacito.edits.validate_targets as vt
    monkeypatch.setattr(
        vt, "has_syntax_error",
        lambda *_a, **_k: (_ for _ in ()).throw(
            chunker_ts.TreeSitterUnavailableError(
                "tree-sitter grammar is not installed locally; offline")))
    monkeypatch.setattr(vt, "TS_AVAILABLE", True)
    root = tmp_path / "proj"
    _write(root, "src/lib/format.ts",
           "export function formatPrice(cents: number): string {\n"
           "  return '$' + (cents / 100);\n}\n")
    _write(root, "store.go",
           'package store\nfunc Price() string { return "$1" }\n')
    for rel, search, replace in (
        ("src/lib/format.ts", "return '$' + (cents / 100);",
         "return '$' + (cents / 100).toFixed(2);"),
        ("store.go", 'return "$1"', 'return "$1.00"'),
    ):
        result = edits.apply_edits(
            root, [edits.Edit(rel, search, replace)], backup=False)
        assert result and result[0].ok, result and result[0].message
        assert "syntax gate skipped" in result[0].message
    assert _validate(root / "src/lib/format.ts", "export const x = 1;\n") is None
    err, unavailable = syntax_check(
        root / "store.go", "package store\n")
    assert err is None and unavailable is True


# -------------------------------------------------------- 6. R7V2-NEW-06
def test_r7v2_new_06_non_git_scheduler_does_not_self_conflict(
        tmp_path, monkeypatch):
    cfg = _cfg()
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, "a.txt", "hello\n")
    # Mutated via lock-held flag; scheduler must keep the parent lock and give
    # the child a lock-handoff bootstrap instead of letting it re-acquire.
    seen: dict = {}

    def fake_run(argv, *, timeout=None, cwd=None, env=None):
        seen["argv"] = list(argv)
        seen["timeout"] = timeout
        seen["locked_during_child"] = (
            workspace._DEFAULT_LOCK_MANAGER.is_locked(root))
        return {"returncode": 0, "stdout": '{"cost_usd": 0.0}',
                "stderr": "", "timed_out": False, "spawn_error": False}

    monkeypatch.setattr(scheduler, "run_command", fake_run)
    monkeypatch.setattr(scheduler.sandbox, "enforce_unattended_gate",
                        lambda *a, **k: None)
    monkeypatch.setattr(scheduler.notify, "dispatch",
                        lambda c, note: {"event": note.event})
    out = scheduler.run_task_guarded(cfg, root, "Say OK.", max_minutes=0)
    assert out["ok"] is True and out["event"] == "done"
    assert seen["locked_during_child"] is True
    argv = seen["argv"]
    assert "-c" in argv
    bootstrap = argv[argv.index("-c") + 1]
    assert "workspace.acquire_lock = lambda" in bootstrap
    assert "ask" in argv
    assert workspace._DEFAULT_LOCK_MANAGER.is_locked(root) is False

    # An unrelated live lock still blocks the schedule (mutual exclusion).
    workspace.acquire_lock(root, session_id="other-run")
    try:
        out_busy = scheduler.run_task_guarded(
            cfg, root, "Say OK.", max_minutes=0,
            runner=lambda *_a, **_k: {"ok": True, "output": "",
                                      "cost_usd": 0.0})
        assert out_busy["event"] == "busy" and out_busy["ok"] is False
    finally:
        workspace.release_lock(root)


# -------------------------------------------------------- 7. R8-NEW-08 / 12
def test_r8_new_08_auto_worktree_startup_failure_cleans_worktree_and_branch(
        tmp_path):
    from pedacito.cli import cmd_run as cmd_run_mod

    root = tmp_path / "repo"
    _init_git(root)
    _write(root, "beta.py", "BETA = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    # Dirty tracked root + untracked PLAN.md that is absent in a new worktree.
    beta = _write(root, "beta.py", "BETA = 2\n")
    plan = _write(root, "PLAN.md", "- [ ] keep dirty root\n")
    cfg = _cfg()
    cfg.auto_plan_file = "PLAN.md"
    args = SimpleNamespace(
        worktree="wt_auto", plan=None, task=None, spec=None, apply=True,
    )
    code = cmd_run_mod._cmd_auto_body(args, cfg, None, None, root)
    assert code == 2
    assert not (root / ".pedacito" / "worktrees" / "wt_auto").exists()
    assert _git(root, "branch", "--list", "pedacito/wt_auto").strip() == ""
    assert beta.read_text(encoding="utf-8") == "BETA = 2\n"
    assert plan.read_text(encoding="utf-8") == "- [ ] keep dirty root\n"


def test_r8_new_12_plan_campaign_honors_explicit_mutex_groups(tmp_path):
    root = tmp_path / "camp"
    root.mkdir()
    _write(root, "alpha.py", "ALPHA = 1\n")
    _write(root, "beta.py", "BETA = 1\n")
    _write(root, "gamma.py", "GAMMA = 1\n")
    spec = json.loads(json.dumps({
        "goal": "Mutex test",
        "work_packages": [
            {"wp_id": "WP-1", "title": "Update alpha",
             "description": "Set ALPHA = 2 in alpha.py",
             "target_files": ["alpha.py"], "mutex_groups": ["shared"]},
            {"wp_id": "WP-2", "title": "Update beta",
             "description": "Set BETA = 2 in beta.py",
             "target_files": ["beta.py"], "dependencies": ["WP-1"]},
            {"wp_id": "WP-3", "title": "Update gamma",
             "description": "Set GAMMA = 2 in gamma.py",
             "target_files": ["gamma.py"], "mutex_groups": ["shared"]},
        ],
    }))
    cfg = _cfg()
    plan = campaign.plan_campaign(
        spec["goal"], spec["work_packages"], project_root=root, cfg=cfg)
    assert plan.mutex_locks.get("shared") == ["WP-1", "WP-3"]
    groups = {wp.wp_id: wp.mutex_groups for wp in plan.work_packages}
    assert "shared" in groups["WP-1"] and "shared" in groups["WP-3"]
    assert groups["WP-2"] == []
