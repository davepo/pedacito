"""WP-9310 (10A): Adaptive execution strategy, kill-switches, cancel checkpoints,
and bounded ladder budget/attempt_id inheritance.
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import intent_router, loop, roles  # noqa: E402
from pedacito.config import Config, EXEC_FIELDS, USER_ONLY_FIELDS  # noqa: E402
from pedacito.llm import CancelledError, LLMError  # noqa: E402
from pedacito.loop import types as loop_types  # noqa: E402
from pedacito.loop.phases import execute_step as ex  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Config reversible kill-switches (N0-C5)
# ---------------------------------------------------------------------------

def test_v093_kill_switch_defaults_and_trust_boundaries():
    cfg = Config()
    flags = (
        "adaptive_execution",
        "retrieval_dep_links",
        "context_budget_v2",
        "failure_recovery_v2",
        "inference_headroom_v2",
    )
    for flag in flags:
        assert getattr(cfg, flag) is False
        assert flag not in EXEC_FIELDS
        assert flag not in USER_ONLY_FIELDS


# ---------------------------------------------------------------------------
# 2. classify_task_profile
# ---------------------------------------------------------------------------

def test_classify_task_profile_mechanical_single_file():
    prof = intent_router.classify_task_profile(
        "Rename old_helper to new_helper in utils.py",
        paths=["utils.py"],
    )
    assert isinstance(prof, intent_router.TaskProfile)
    assert prof.scope == "single_file"
    assert prof.risk == "low"
    assert prof.mechanical is True
    assert prof.ambiguous is False
    assert prof.acceptance_kind == "edit_only"


def test_classify_task_profile_mechanical_format_multi_file():
    prof = intent_router.classify_task_profile(
        "Format src/a.py and src/b.py with ruff",
    )
    assert prof.scope == "multi_file"
    assert prof.risk == "low"
    assert prof.mechanical is True
    assert prof.ambiguous is False
    assert prof.acceptance_kind == "edit_only"


def test_classify_task_profile_mechanical_with_explicit_tests():
    prof = intent_router.classify_task_profile(
        "Rename foo_bar to baz_qux in app.py and run pytest",
        paths=["app.py"],
    )
    assert prof.mechanical is True
    assert prof.ambiguous is False
    assert prof.acceptance_kind == "tests"


@pytest.mark.parametrize("prompt", ["", "   ", "fix it", "improve the code", "clean this up"])
def test_classify_task_profile_ambiguous_prompts(prompt):
    prof = intent_router.classify_task_profile(prompt)
    assert prof.ambiguous is True
    assert prof.acceptance_kind == "clarify"
    assert prof.mechanical is False


def test_classify_task_profile_paths_resolve_ambiguity():
    prof = intent_router.classify_task_profile("fix it", paths=["pricing.py"])
    assert prof.ambiguous is False
    assert prof.scope == "single_file"
    assert prof.acceptance_kind == "tests"


def test_classify_task_profile_multi_file_and_repo_wide():
    multi = intent_router.classify_task_profile(
        "Update parser.py and formatter.py to handle empty tokens",
    )
    assert multi.scope == "multi_file"
    assert multi.ambiguous is False
    assert multi.mechanical is False
    assert multi.acceptance_kind == "tests"

    repo = intent_router.classify_task_profile(
        "Refactor authentication across the entire repository in auth.py, "
        "session.py, tokens.py, and middleware.py",
    )
    assert repo.scope == "repo_wide"
    assert repo.risk == "high"
    assert repo.mechanical is False
    assert repo.ambiguous is False
    assert repo.acceptance_kind == "tests"


def test_classify_task_profile_grounding_question():
    prof = intent_router.classify_task_profile(
        "Explain how pedacito/intent_router.py classifies prompts",
    )
    assert prof.scope == "single_file"
    assert prof.risk == "low"
    assert prof.mechanical is False
    assert prof.ambiguous is False
    assert prof.acceptance_kind == "grounding"


# ---------------------------------------------------------------------------
# 3. select_execution_strategy
# ---------------------------------------------------------------------------

def test_select_execution_strategy_disabled_parity():
    cfg = Config()
    cfg.model = "qwen2.5-coder-7b"
    cfg.adaptive_execution = False
    prof = intent_router.classify_task_profile("Rename x to y in a.py")
    dec = intent_router.select_execution_strategy(prof, cfg=cfg)
    assert isinstance(dec, intent_router.StrategyDecision)
    assert dec.strategy == "two_phase"
    assert dec.execution_mode == "two_phase"
    assert dec.reason == "adaptive_disabled"
    assert dec.strategy_reason == "adaptive_disabled"

    hosted_cfg = Config()
    hosted_cfg.base_url = "https://api.deepseek.com/v1"
    hosted_cfg.active_tier = "hosted"
    hosted_cfg.adaptive_execution = False
    dec_hosted = intent_router.select_execution_strategy(prof, cfg=hosted_cfg)
    assert dec_hosted.strategy == "interleaved"
    assert dec_hosted.execution_mode == "interleaved"
    assert dec_hosted.reason == "adaptive_disabled"


def test_select_execution_strategy_choices_and_reasons():
    hosted = Config()
    hosted.base_url = "https://api.deepseek.com/v1"
    hosted.active_tier = "hosted"
    hosted.adaptive_execution = True

    mech = intent_router.classify_task_profile("Rename helper_a to helper_b in utils.py")
    d_mech = intent_router.select_execution_strategy(mech, cfg=hosted)
    assert d_mech.strategy == "deterministic_first"
    assert d_mech.execution_mode == "two_phase"
    assert "deterministic_first" in d_mech.strategy_reason

    ambig = intent_router.classify_task_profile("fix it")
    d_ambig = intent_router.select_execution_strategy(ambig, cfg=hosted)
    assert d_ambig.strategy == "clarify"
    assert "clarify" in d_ambig.strategy_reason

    multi = intent_router.classify_task_profile(
        "Update parser.py and formatter.py and run pytest",
    )
    d_inter = intent_router.select_execution_strategy(multi, cfg=hosted)
    assert d_inter.strategy == "interleaved"
    assert d_inter.execution_mode == "interleaved"
    assert "interleaved" in d_inter.strategy_reason

    local_small = Config()
    local_small.model = "qwen2.5-coder-7b"
    local_small.adaptive_execution = True
    d_two = intent_router.select_execution_strategy(multi, cfg=local_small)
    assert d_two.strategy == "two_phase"
    assert d_two.execution_mode == "two_phase"
    assert "two_phase" in d_two.strategy_reason


def test_select_execution_strategy_respects_pins_local_only_and_budgets():
    cfg = Config()
    cfg.base_url = "https://api.deepseek.com/v1"
    cfg.active_tier = "hosted"
    cfg.adaptive_execution = True
    cfg.auto_route_allow_hosted = False
    cfg.local_only = True

    multi = intent_router.classify_task_profile(
        "Update a.py and b.py and run pytest",
    )
    # local_only=True prevents hosted interleaved routing.
    d_local = intent_router.select_execution_strategy(
        multi, cfg=cfg, explicit_model="local-pinned-7b",
    )
    assert d_local.local_only is True
    assert d_local.allow_hosted is False
    assert d_local.model == "local-pinned-7b"
    assert d_local.explicit_override is True
    assert d_local.strategy == "two_phase"

    # Explicit execution_mode always wins.
    d_pinned = intent_router.select_execution_strategy(
        intent_router.classify_task_profile("fix it"),
        cfg=cfg,
        explicit_mode="interleaved",
    )
    assert d_pinned.strategy == "interleaved"
    assert d_pinned.execution_mode == "interleaved"
    assert d_pinned.explicit_override is True

    # Tight hard budget constrains hosted multi-file task to bounded two_phase.
    budget_cfg = Config()
    budget_cfg.base_url = "https://api.deepseek.com/v1"
    budget_cfg.active_tier = "hosted"
    budget_cfg.adaptive_execution = True
    budget_cfg.max_task_seconds = 60
    d_budget = intent_router.select_execution_strategy(multi, cfg=budget_cfg)
    assert d_budget.budget_constrained is True
    assert d_budget.strategy == "two_phase"
    assert d_budget.execution_mode == "two_phase"


# ---------------------------------------------------------------------------
# 4. execute_step strategy_selected event & redaction
# ---------------------------------------------------------------------------

def test_run_task_emits_redacted_strategy_selected_event(tmp_path, monkeypatch):
    cfg = Config()
    cfg.adaptive_execution = True
    cfg.model = "qwen2.5-coder-7b"
    cfg.log_sessions = False
    cfg.checkpoints = False
    cfg.backup = False

    seen = {}

    def fake_ladder(root, c, client, agent, idx, task, **kw):
        seen["ladder"] = True
        return loop_types.TaskResult([], "done", False, [], idx)

    monkeypatch.setattr(loop, "_run_ladder", fake_ladder)

    client = SimpleNamespace(stats={}, cancel_event=None)
    idx = SimpleNamespace(root=tmp_path, files=[])
    agent = SimpleNamespace(index=idx, client=client, cfg=cfg)

    tr = loop.run_task(
        tmp_path, cfg, client, agent, idx,
        "Rename foo to bar in utils.py with key sk-proj-secret1234567890abcdef",
        apply=False,
    )
    assert seen.get("ladder") is True
    assert tr.reply == "done"

    event_files = list((tmp_path / ".pedacito" / "events").glob("*.jsonl"))
    assert event_files
    records = [
        json.loads(line)
        for line in event_files[0].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    strat_events = [r for r in records if r.get("kind") == "strategy_selected"]
    assert len(strat_events) == 1
    ev = strat_events[0]
    assert ev["strategy"] == "deterministic_first"
    assert ev["strategy_reason"]
    assert ev["root_task_id"].startswith("task_")
    assert "sk-proj-secret1234567890abcdef" not in json.dumps(ev)


def test_run_task_adaptive_disabled_emits_no_strategy_event(tmp_path, monkeypatch):
    cfg = Config()
    cfg.adaptive_execution = False
    cfg.log_sessions = False
    cfg.checkpoints = False
    cfg.backup = False

    monkeypatch.setattr(
        loop, "_run_ladder",
        lambda r, c, cl, ag, idx, t, **kw: loop_types.TaskResult([], "ok", False, [], idx),
    )
    client = SimpleNamespace(stats={}, cancel_event=None)
    idx = SimpleNamespace(root=tmp_path, files=[])
    agent = SimpleNamespace(index=idx, client=client, cfg=cfg)
    loop.run_task(tmp_path, cfg, client, agent, idx, "Rename x to y in a.py", apply=False)

    event_files = list((tmp_path / ".pedacito" / "events").glob("*.jsonl"))
    if event_files:
        records = [
            json.loads(line)
            for line in event_files[0].read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert not [r for r in records if r.get("kind") == "strategy_selected"]


# ---------------------------------------------------------------------------
# 5. Cooperative cancel checkpoints in _recover_no_edit_reply & run_investigation_task
# ---------------------------------------------------------------------------

def test_recover_no_edit_reply_checks_cancel_before_answer(tmp_path):
    cancel_ev = threading.Event()
    cancel_ev.set()
    cfg = Config()
    cfg._cancel_event = cancel_ev
    calls = []

    class DummyAgent:
        def __init__(self):
            self.cfg = cfg
            self.client = SimpleNamespace(cancel_event=cancel_ev)

        def answer(self, *a, **k):
            calls.append("answer")
            return "No changes: done"

        def apply(self, *a, **k):
            calls.append("apply")
            return [], ""

    agent = DummyAgent()
    with pytest.raises(CancelledError):
        ex._recover_no_edit_reply(
            tmp_path, agent, "Update app.py", "source", "prose reply",
            dry_run=True, backup_dir=None,
        )
    assert calls == []


def test_recover_no_edit_reply_checks_cancel_between_rounds(tmp_path):
    cancel_ev = threading.Event()
    cfg = Config()
    cfg._cancel_event = cancel_ev
    calls = []

    class DummyAgent:
        def __init__(self):
            self.cfg = cfg
            self.client = SimpleNamespace(cancel_event=cancel_ev)

        def answer(self, *a, **k):
            calls.append("answer")
            cancel_ev.set()  # cancel arrives after round 1 before round 2
            return "still no blocks"

        def apply(self, *a, **k):
            calls.append("apply")
            return [], "still no blocks"

    agent = DummyAgent()
    with pytest.raises(CancelledError):
        ex._recover_no_edit_reply(
            tmp_path, agent, "Update app.py", "source", "prose reply",
            dry_run=True, backup_dir=None,
        )
    assert calls == ["answer", "apply"]


def test_run_investigation_task_checks_cancel_before_retry(tmp_path):
    cancel_ev = threading.Event()
    cfg = Config()
    cfg._cancel_event = cancel_ev
    cfg.log_sessions = False
    calls = []

    class DummyAgent:
        def __init__(self):
            self.cfg = cfg
            self.client = SimpleNamespace(cancel_event=cancel_ev)
            self.steps_log = []
            self.live_evidence_ok = None
            self.live_evidence_kinds = set()

        def gather(self, task):
            calls.append("gather")
            return "gathered"

        def answer(self, *a, **k):
            calls.append("answer")
            # First answer returns empty (unusable) and user cancels before retry.
            cancel_ev.set()
            return ""

    agent = DummyAgent()
    idx = SimpleNamespace(root=tmp_path)
    with pytest.raises(CancelledError):
        ex.run_investigation_task(tmp_path, cfg, agent, idx, "Investigate failure")
    assert calls == ["gather", "answer"]


def test_run_investigation_task_checks_cancel_before_gather_and_answer(tmp_path):
    cancel_ev = threading.Event()
    cancel_ev.set()
    cfg = Config()
    cfg._cancel_event = cancel_ev
    cfg.log_sessions = False
    calls = []

    class DummyAgent:
        def __init__(self):
            self.cfg = cfg
            self.client = SimpleNamespace(cancel_event=cancel_ev)
            self.steps_log = []

        def gather(self, task):
            calls.append("gather")
            return "gathered"

        def answer(self, *a, **k):
            calls.append("answer")
            return "report"

    with pytest.raises(CancelledError):
        ex.run_investigation_task(
            tmp_path, cfg, DummyAgent(), SimpleNamespace(root=tmp_path), "Check logs",
        )
    assert calls == []


# ---------------------------------------------------------------------------
# 6. _run_ladder_inner remaining-budget inheritance & monotonic attempt_id
# ---------------------------------------------------------------------------

def test_run_ladder_inherits_remaining_budgets_and_advances_attempt_id(
    tmp_path, monkeypatch,
):
    cfg = Config()
    cfg.max_task_seconds = 100
    cfg.max_task_completion_tokens = 1000
    cfg._pending_escalation_reason = "semantic failure"

    weak = SimpleNamespace(stats={"completion_tokens": 0, "calls": 0})
    strong = SimpleNamespace(stats={"completion_tokens": 0, "calls": 0})
    seen: list[dict] = []

    def fake_once(root, c, client, agent, idx, task, **kw):
        ctx = loop_types.task_context(c)
        seen.append({
            "client": client,
            "attempt_id": ctx.attempt_id,
            "max_task_seconds": c.max_task_seconds,
            "max_task_completion_tokens": c.max_task_completion_tokens,
        })
        if client is weak:
            weak.stats["completion_tokens"] += 350
            weak.stats["calls"] += 2
            return loop_types.TaskResult(
                [SimpleNamespace(ok=True, file="a.py", message="ok", diff="")],
                "done", True, ["a.py"], idx,
                tests_ok=False,
                stats={"seconds": 25.0, "completion_tokens": 350, "calls": 2},
            )
        return loop_types.TaskResult(
            [SimpleNamespace(ok=True, file="a.py", message="ok", diff="")],
            "fixed", True, ["a.py"], idx,
            tests_ok=True,
            stats={"seconds": 10.0, "completion_tokens": 200, "calls": 1},
        )

    monkeypatch.setattr(loop, "_run_task_once", fake_once)
    monkeypatch.setattr(roles, "client_for", lambda c, role, cl: strong if role == "escalate" else cl)
    monkeypatch.setattr("pedacito.agent.Agent", lambda idx, c, cfg_arg: object())
    monkeypatch.setattr(loop, "_rollback_attempt", lambda root, c, tr, base_idx=None: base_idx)

    tr = loop._run_ladder(tmp_path, cfg, weak, object(), None, "fix bug")
    assert tr.tests_ok is True
    assert len(seen) == 2

    # Monotonic attempt_id across transitions.
    assert seen[0]["client"] is weak and seen[0]["attempt_id"] == 1
    assert seen[1]["client"] is strong and seen[1]["attempt_id"] == 2

    # Remaining budget inherited (not reset to 100s / 1000 tokens).
    assert seen[0]["max_task_seconds"] == 100
    assert seen[0]["max_task_completion_tokens"] == 1000
    assert 0 < seen[1]["max_task_seconds"] <= 75.0
    assert seen[1]["max_task_completion_tokens"] == 650

    # Original cfg ceilings restored after ladder exits.
    assert cfg.max_task_seconds == 100
    assert cfg.max_task_completion_tokens == 1000


def test_run_ladder_stops_when_budget_exhausted_on_attempt_1(tmp_path, monkeypatch):
    cfg = Config()
    cfg.max_task_seconds = 30
    cfg.max_task_completion_tokens = 500
    cfg._pending_escalation_reason = "semantic failure"

    weak = SimpleNamespace(stats={"completion_tokens": 0, "calls": 0})
    strong = SimpleNamespace(stats={"completion_tokens": 0, "calls": 0})
    calls = []

    def fake_once(root, c, client, agent, idx, task, **kw):
        calls.append(client)
        weak.stats["completion_tokens"] += 520
        return loop_types.TaskResult(
            [SimpleNamespace(ok=True, file="a.py", message="ok", diff="")],
            "partial", True, ["a.py"], idx,
            tests_ok=False,
            stats={"seconds": 10.0, "completion_tokens": 520, "calls": 2},
        )

    monkeypatch.setattr(loop, "_run_task_once", fake_once)
    monkeypatch.setattr(roles, "client_for", lambda c, role, cl: strong if role == "escalate" else cl)
    monkeypatch.setattr("pedacito.agent.Agent", lambda idx, c, cfg_arg: object())

    tr = loop._run_ladder(tmp_path, cfg, weak, object(), None, "fix bug")
    assert calls == [weak]
    assert tr.budget_hit is True
    assert "max_task_completion_tokens" in tr.budget_reason
    assert cfg.max_task_seconds == 30
    assert cfg.max_task_completion_tokens == 500


def test_run_ladder_fallback_on_llm_error_inherits_budget_and_advances_attempt(
    tmp_path, monkeypatch,
):
    cfg = Config()
    cfg.max_task_seconds = 60
    cfg.max_task_completion_tokens = 800

    weak = SimpleNamespace(stats={"completion_tokens": 0, "calls": 0})
    fb = SimpleNamespace(stats={"completion_tokens": 0, "calls": 0})
    seen: list[dict] = []

    def fake_once(root, c, client, agent, idx, task, **kw):
        ctx = loop_types.task_context(c)
        seen.append({
            "client": client,
            "attempt_id": ctx.attempt_id,
            "max_task_completion_tokens": c.max_task_completion_tokens,
        })
        if client is weak:
            weak.stats["completion_tokens"] += 200
            weak.stats["calls"] += 1
            raise LLMError("server dropped")
        return loop_types.TaskResult([], "ok", False, [], idx)

    monkeypatch.setattr(loop, "_run_task_once", fake_once)
    monkeypatch.setattr(roles, "client_for", lambda c, role, cl: fb if role == "fallback" else cl)
    monkeypatch.setattr("pedacito.agent.Agent", lambda idx, c, cfg_arg: object())

    tr = loop._run_ladder(tmp_path, cfg, weak, object(), None, "fix bug")
    assert tr.reply == "ok"
    assert len(seen) == 2
    assert seen[0]["attempt_id"] == 1 and seen[0]["max_task_completion_tokens"] == 800
    assert seen[1]["attempt_id"] == 2 and seen[1]["max_task_completion_tokens"] == 600
    assert cfg.max_task_completion_tokens == 800
