"""WP-8522 (Campaign Gate Triad, Non-Git Worktree Clamp, Large-File Chunk
Continuation & Hard-Blocking ``empty_tests``): Repair Round 2 regression tests.

Deterministic and offline coverage for the six defects fixed in this round:

* BUG-003: ``plan_campaign`` clamps ``use_worktrees`` in a non-git dir and
  decomposes a freeform / monolithic single-WP goal into structured packages.
* BUG-004: a ``rejected`` / ``request_changes`` gate with concrete fixes routes
  through the repair controller (up to ``max_repair_attempts``) before gating.
* BUG-005: clean WPs get a clean autopsy (not ``unknown``/``incomplete``),
  reconciled incremental blocks are not ``partial_batch``, and a project with
  no test files on disk reports its suite as honestly skipped.
* BUG-006: ``diagnostics.detect`` skips ``npx --no-install eslint`` when ESLint
  is not installed/configured for the project.
* BUG-007: the Campaign worker honors the resolved auto-fit ``max_tokens_answer``
  and the single-small-chunk recovery keeps asking for the next chunk.
* BUG-009: a test file that still has zero assertions after the preflight retry
  is hard-rejected (stripped before ``apply_edits``).
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import autopsy, diagnostics  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.campaign import (  # noqa: E402
    CampaignRunner,
    WorkPackage,
    approve_plan,
    build_agent_wp_executor,
    default_test_command,
    has_test_files,
    plan_campaign,
)
from pedacito.campaign_gates import (  # noqa: E402
    RepairEscalationController,
    ReviewPacketBuilder,
    TieredGateEvaluator,
    make_gate_hook,
)
from pedacito.config import Config  # noqa: E402
from pedacito import index as index_mod  # noqa: E402
from pedacito.edits import parse_edits  # noqa: E402


def _proj(tmp_path: Path, name: str = "proj") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    return root


def _agent(tmp_path: Path, client, files=None, **cfg_kw) -> Agent:
    for rel, text in (files or {}).items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg = Config()
    cfg.backup = False
    cfg.log_events = False
    cfg.max_gathered_chars = 10 ** 7
    for key, value in cfg_kw.items():
        setattr(cfg, key, value)
    idx = index_mod.build([str(tmp_path)], cfg, client=None, summarise=False,
                          root=tmp_path, verbose=False)
    return Agent(idx, client, cfg)


# --------------------------------------------------------------------------- #
# BUG-003: use_worktrees clamp + freeform decomposition
# --------------------------------------------------------------------------- #

def test_plan_campaign_clamps_use_worktrees_in_non_git(tmp_path):
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=tmp_path, is_git=False,
                         use_worktrees=True)
    assert plan.is_git is False
    assert plan.use_worktrees is False


def test_plan_campaign_decomposes_numbered_goal_with_empty_wps(tmp_path):
    goal = ("1. Add retries to the network client\n"
            "2. Document the retry policy\n"
            "3. Add a smoke test")
    plan = plan_campaign(goal, [], project_root=tmp_path, is_git=False)
    wps = plan.work_packages
    assert [w.wp_id for w in wps] == ["WP-1", "WP-2", "WP-3"]
    assert wps[0].title == "Add retries to the network client"
    assert wps[1].title == "Document the retry policy"
    # titles are concise, never a raw multi-paragraph dump
    assert all(len(w.title) <= 100 for w in wps)


def test_plan_campaign_decomposes_monolithic_freeform_wp(tmp_path):
    """The CLI/cockpit synthesize ``{"wp_id": "WP-1", "title": goal}`` for a
    spec-less goal; plan_campaign must decompose that instead of carrying the
    raw goal in the title."""
    goal = ("1. Add retries\n2. Document it\n3. Test it")
    plan = plan_campaign(goal, [{"wp_id": "WP-1", "title": goal}],
                         project_root=tmp_path, is_git=False)
    assert [w.wp_id for w in plan.work_packages] == ["WP-1", "WP-2", "WP-3"]


def test_plan_campaign_single_prose_goal_gets_title_and_description(tmp_path):
    goal = ("Refactor the whole codebase to use async everywhere and remove "
            "sync wrappers.")
    plan = plan_campaign(goal, [], project_root=tmp_path, is_git=False)
    wps = plan.work_packages
    assert len(wps) == 1
    assert wps[0].wp_id == "WP-1"
    assert wps[0].title == goal
    assert wps[0].description == goal
    assert "spec_hint" in plan.metadata


def test_plan_campaign_long_prose_title_is_capped(tmp_path):
    goal = " ".join(f"word{i}" for i in range(300))
    plan = plan_campaign(goal, [], project_root=tmp_path, is_git=False)
    wps = plan.work_packages
    assert len(wps) == 1
    assert len(wps[0].title) <= 100
    assert wps[0].description == goal


# --------------------------------------------------------------------------- #
# BUG-004: rejected gate routes through the 2-retry repair cap
# --------------------------------------------------------------------------- #

def _gate_repair_controller(root: Path) -> RepairEscalationController:
    return RepairEscalationController(
        root, max_repair_attempts=2,
        autofix=lambda r, f, cfg=None: SimpleNamespace(verified=False),
        codemod=lambda r, f, cfg=None: False)


def test_gate_rejection_runs_repair_cap_then_gates(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    calls = {"executor": 0}

    def executor(wp, ctx):
        calls["executor"] += 1
        ctx.ws.write("mod.py", "VALUE = 2\n")
        return {"ok": True, "summary": "edited", "changed_files": ["mod.py"]}

    hook = make_gate_hook(TieredGateEvaluator(
        llm_caller=lambda m, t, s, tools:
            '{"verdict":"rejected","required_fixes":["use a named constant"]}'))

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            gate_hook=hook,
                            repair_controller=_gate_repair_controller(root),
                            max_repair_attempts=2)
    result = runner.run()

    wp = plan.work_packages[0]
    assert result["gated"] == ["A"]
    assert wp.status == "gated"
    assert wp.repair_attempts == 2
    assert calls["executor"] == 3       # 1 initial apply + 2 targeted repairs


def test_gate_rejection_feeds_required_fixes_into_repair_context(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    seen_contexts = []

    def executor(wp, ctx):
        seen_contexts.append((wp.micro_facts or {}).get("_repair_context"))
        ctx.ws.write("mod.py", "VALUE = 2\n")
        return {"ok": True, "summary": "edited", "changed_files": ["mod.py"]}

    hook = make_gate_hook(TieredGateEvaluator(
        llm_caller=lambda m, t, s, tools:
            '{"verdict":"rejected","required_fixes":["use a named constant"],'
            '"reasons":["magic number"]}'))

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            gate_hook=hook,
                            repair_controller=_gate_repair_controller(root),
                            max_repair_attempts=2)
    runner.run()

    # The first repair round carried the gate's required_fixes into the
    # executor's prompt context.
    assert any("use a named constant" in (c or "") for c in seen_contexts)


def test_gate_hard_rejection_no_fixes_is_immediate_gate(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("mod.py", "VALUE = 2\n")
        return {"ok": True, "summary": "edited", "changed_files": ["mod.py"]}

    hook = make_gate_hook(TieredGateEvaluator(
        llm_caller=lambda m, t, s, tools: '{"verdict":"rejected"}'))

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            gate_hook=hook,
                            repair_controller=_gate_repair_controller(root),
                            max_repair_attempts=2)
    result = runner.run()

    wp = plan.work_packages[0]
    assert result["gated"] == ["A"]
    assert wp.status == "gated"
    assert wp.repair_attempts == 0       # no recoverable fixes -> no repair


# --------------------------------------------------------------------------- #
# BUG-005: clean autopsy, reconciled blocks, honest skipped tests
# --------------------------------------------------------------------------- #

def test_clean_autopsy_rewrites_unknown_incomplete(tmp_path):
    builder = ReviewPacketBuilder(tmp_path, wp=WorkPackage("A"))
    payload = builder._collect_autopsy(
        autopsy.Autopsy("unknown", (), (), True))
    assert payload["category"] == "clean"
    assert payload["incomplete"] is False
    assert payload.get("status") == "ok"


def test_clean_autopsy_preserves_real_categories(tmp_path):
    builder = ReviewPacketBuilder(tmp_path, wp=WorkPackage("A"))
    payload = builder._collect_autopsy(
        autopsy.Autopsy("test_regression", (), (), False))
    assert payload["category"] == "test_regression"


def test_reconciled_incremental_partial_is_not_partial_batch():
    assert autopsy.typed_category(
        {"kind": "incremental_partial", "failed": 1, "reconciled": 1}) == ""
    assert autopsy.typed_category(
        {"kind": "incremental_partial", "failed": 2, "reconciled": 2}) == ""
    # Not fully reconciled -> still partial_batch.
    assert autopsy.typed_category(
        {"kind": "incremental_partial", "failed": 2, "reconciled": 1}) \
        == "partial_batch"
    # No reconciled field (older log) -> still partial_batch.
    assert autopsy.typed_category(
        {"kind": "incremental_partial", "failed": 1}) == "partial_batch"


def test_test_output_marks_skip_when_no_test_files(tmp_path):
    builder = ReviewPacketBuilder(
        tmp_path, wp=WorkPackage("A", test_command="npm test"))
    out = builder._collect_test_output(builder.wp)
    assert "skipped (no test files exist on disk yet)" in out


def test_has_test_files_detects_pytest_and_js(tmp_path):
    assert has_test_files(tmp_path) is False
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("def test_a(): assert True\n",
                                                   encoding="utf-8")
    assert has_test_files(tmp_path) is True


def test_default_test_command_empty_without_test_files(tmp_path):
    (tmp_path / "package.json").write_text(
        '{"scripts": {"test": "vitest run"}}', encoding="utf-8")
    assert default_test_command(["src/app.js"], project_root=tmp_path) == ""
    assert default_test_command(["mod.py"], project_root=tmp_path) == ""


# --------------------------------------------------------------------------- #
# BUG-006: skip npx --no-install eslint when ESLint is absent
# --------------------------------------------------------------------------- #

def test_eslint_available_vanilla_project_is_false(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "")
    (tmp_path / "package.json").write_text('{"name": "vanilla"}',
                                           encoding="utf-8")
    assert diagnostics._eslint_available(tmp_path) is False


def test_eslint_available_detects_local_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "")
    (tmp_path / "node_modules" / ".bin" / "eslint").parent.mkdir(parents=True)
    (tmp_path / "node_modules" / ".bin" / "eslint").write_text(
        "", encoding="utf-8")
    assert diagnostics._eslint_available(tmp_path) is True


def test_eslint_available_detects_package_declaration(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "")
    (tmp_path / "package.json").write_text(
        '{"devDependencies": {"eslint": "^9.0.0"}}', encoding="utf-8")
    assert diagnostics._eslint_available(tmp_path) is True


def test_eslint_available_detects_config_plus_global(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics.shutil, "which",
                        lambda name: "/usr/bin/" + name
                        if name == "eslint" else "")
    (tmp_path / ".eslintrc.json").write_text("{}", encoding="utf-8")
    assert diagnostics._eslint_available(tmp_path) is True


def test_detect_skips_eslint_when_not_available(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"name": "vanilla"}',
                                           encoding="utf-8")
    monkeypatch.setattr(diagnostics, "_eslint_available",
                        lambda root, env=None: False)
    monkeypatch.setattr(diagnostics, "_which_in",
                        lambda name, env=None: "/usr/bin/" + name
                        if name == "npx" else "")
    checks = diagnostics.detect(tmp_path, ["app.js"])
    assert all(c.label != "eslint" for c in checks)


def test_detect_adds_eslint_when_available(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"name": "vanilla"}',
                                           encoding="utf-8")
    monkeypatch.setattr(diagnostics, "_eslint_available",
                        lambda root, env=None: True)
    monkeypatch.setattr(diagnostics, "_which_in",
                        lambda name, env=None: "/usr/bin/" + name
                        if name == "npx" else "")
    checks = diagnostics.detect(tmp_path, ["app.js"])
    assert any(c.label == "eslint" for c in checks)


# --------------------------------------------------------------------------- #
# BUG-007: campaign honors auto-fit max_tokens_answer
# --------------------------------------------------------------------------- #

def test_build_agent_wp_executor_autofits_the_config(monkeypatch):
    calls = []

    def fake_auto_fit(cfg, verbose=False):
        calls.append(cfg)
        cfg.max_tokens_answer = 24000

    monkeypatch.setattr("pedacito.config.auto_fit", fake_auto_fit)
    cfg = Config()
    cfg.max_tokens_answer = 8192
    executor = build_agent_wp_executor(cfg)
    assert callable(executor)
    assert calls == [cfg]
    assert cfg.max_tokens_answer == 24000


def test_single_chunk_recovery_continues_until_done(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    chunk1 = ("--- FILE: a.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n"
              ">>>>>>> REPLACE\n")
    chunk2 = ("--- FILE: b.py\n<<<<<<< SEARCH\n=======\ny = 3\n"
              ">>>>>>> REPLACE\n")

    class ChunkClient:
        def __init__(self):
            self.replies = [
                (True, "--- FILE: a.py\n<<<<<<< SEARCH\n=======\n" + "y" * 200),
                (False, chunk1),   # the single small chunk, finish == stop
                (False, chunk2),   # the next chunk
                (False, "NOTHING MORE"),
            ]
            self.prompts = []
            self.stream_truncated = True
            self.last_finish_reason = "length"

        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            self.prompts.append(messages[-1]["content"])
            truncated, text = self.replies.pop(0)
            self.stream_truncated = truncated
            self.last_finish_reason = "length" if truncated else "stop"
            return text

    client = ChunkClient()
    agent = _agent(tmp_path, client, {"a.py": "x = 1\n"})
    initial = "--- FILE: a.py\n<<<<<<< SEARCH\n=======\n" + "y" * 100
    results, _ = agent.apply(initial, False, task="implement", gathered="")

    ok_files = {r.file for r in results if r.ok}
    assert ok_files == {"a.py", "b.py"}
    assert len(client.prompts) == 4
    assert any("NEXT chunk" in p for p in client.prompts)
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 2\n"
    assert (tmp_path / "b.py").exists()


# --------------------------------------------------------------------------- #
# BUG-009: persistent empty test stub is hard-rejected
# --------------------------------------------------------------------------- #

def test_preflight_hard_rejects_persistent_empty_test_stub(tmp_path):
    stub_reply = ("--- FILE: tests/empty_stub.test.js\n"
                  "<<<<<<< SEARCH\n=======\n"
                  "describe('suite', () => {});\n"
                  ">>>>>>> REPLACE\n")

    class StubClient:
        stream_truncated = False
        last_finish_reason = "stop"

        def chat(self, messages, max_tokens, stream=False, **kw):
            return stub_reply       # the model repeats the identical stub

    agent = _agent(tmp_path, StubClient())

    def fake_repair(task, reply, errors, results, findings=None,
                    test_lock=True):
        return stub_reply           # retry returns the identical zero-assert stub

    agent._repair_from_findings = fake_repair

    reply, findings = agent.preflight("add a test", stub_reply, "")

    # The stub was stripped BEFORE apply_edits: nothing is written to disk.
    assert parse_edits(reply) == []
    assert "empty_stub.test.js" not in reply
    assert not (tmp_path / "tests" / "empty_stub.test.js").exists()
    # The refusal is recorded and the empty_tests error remains in findings.
    assert agent._refused_empty_tests == ["tests/empty_stub.test.js"]
    assert any(f.kind == "empty_tests" and f.severity == "error"
               for f in findings)


def test_preflight_keeps_real_test_assertions(tmp_path):
    good = ("--- FILE: tests/real.test.js\n"
            "<<<<<<< SEARCH\n=======\n"
            "const assert = require('node:assert');\n"
            "assert.strictEqual(2, 2);\n"
            ">>>>>>> REPLACE\n")

    class Client:
        stream_truncated = False
        last_finish_reason = "stop"

        def chat(self, messages, max_tokens, stream=False, **kw):
            return good

    agent = _agent(tmp_path, Client())
    reply, findings = agent.preflight("add a test", good, "")
    assert "real.test.js" in reply
    assert not any(f.kind == "empty_tests" and f.severity == "error"
                   for f in findings)
    assert not getattr(agent, "_refused_empty_tests", None)
