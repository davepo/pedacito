"""WP-8007: unified chat composer and size-agnostic intent router."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

from pedacito import how, intent_router, kv_persist, policy, security
from pedacito.config import Config
from pedacito.gui import core, jobs, server
from pedacito.loop import orchestrator
from pedacito.tui import TuiSession


def _cfg(*, params: float = 0.0, hosted: bool = False,
         permission_mode: str = "ask") -> Config:
    cfg = Config()
    cfg.model = "test-model"
    cfg.context_tokens = 32768
    cfg.model_params_b = params
    cfg.permission_mode = permission_mode
    if hosted:
        cfg.base_url = "https://api.deepseek.com/v1"
        cfg.active_tier = "hosted"
    return cfg


def _fixed_messages() -> list[dict]:
    return [
        {"role": "system", "content": "static system prompt"},
        {"role": "user", "content": "initial anchor"},
        {"role": "assistant", "content": "prior answer"},
    ]


def test_intent_router_hypothetical_questions_never_mutate():
    cfg = _cfg(params=27)
    questions = (
        "What if we refactored the parser?",
        "How does the retry loop work?",
        "Would changing the cache break tests?",
        "Why does the build fail?",
        "Explain the authentication flow.",
        "Does the retry loop work?",
    )
    for prompt in questions:
        decision = intent_router.route_intent(prompt, None, cfg)
        assert decision.resolved_route == "ask", prompt
        assert decision.requires_mutation is False, prompt
        assert decision.badge_label == "Read-only Q&A"
        assert decision.confidence >= 0.9

    # An explicit pin is always respected, even over the hypothetical guard.
    pinned = intent_router.route_intent(
        "What if we refactored the parser?", None, cfg, pinned_mode="task")
    assert pinned.resolved_route == "task"
    assert pinned.requires_mutation is True
    assert pinned.badge_label == "Single-step Task"
    # A direct imperative edit with no question mark still routes to task.
    assert intent_router.route_intent(
        "Fix the failing login test", None, cfg).resolved_route == "task"


def test_intent_router_size_agnostic_bands_14b_27b_40b_hosted():
    prompt = "Add a dashboard and wire it into the API."
    profiles = (
        (_cfg(params=14), "<=14b", "deterministic", "task"),
        (_cfg(params=27), "15b-39b", "hybrid", "auto"),
        (_cfg(params=40), "40b+", "autonomous", "auto"),
        (_cfg(hosted=True), "hosted", "autonomous", "auto"),
    )
    for cfg, band, strictness, route in profiles:
        decision = intent_router.route_intent(prompt, None, cfg)
        assert decision.band == band
        assert decision.routing_strictness == strictness
        assert decision.resolved_route == route
        assert decision.requires_mutation is True

    # Every band, including autonomous/hosted, keeps the read-only guard.
    for cfg, _band, _strict, _route in profiles:
        guarded = intent_router.route_intent(
            "What if we refactored the parser?", None, cfg)
        assert guarded.resolved_route == "ask"
        assert guarded.requires_mutation is False


def _engine(cfg: Config, root: Path, monkeypatch) -> policy.PolicyEngine:
    monkeypatch.setattr("pedacito.team_policy.load_managed_policy", lambda: {})
    return policy.PolicyEngine(cfg, root=root)


def test_permission_mode_escalation_guard_blocks_silent_mutation_in_plan_and_ask(
        tmp_path, monkeypatch):
    plan = _engine(_cfg(params=4, permission_mode="plan"), tmp_path, monkeypatch)
    denied = plan.evaluate_escalation(from_route="ask", to_route="task")
    assert denied.decision == "deny"

    ask = _engine(_cfg(params=4, permission_mode="ask"), tmp_path, monkeypatch)
    needs_confirmation = ask.evaluate_escalation(
        from_route="ask", to_route="auto")
    assert needs_confirmation.decision == "ask"

    for mode in ("accept-edits", "workspace-write", "danger"):
        allowed = _engine(
            _cfg(params=4, permission_mode=mode), tmp_path, monkeypatch)
        assert allowed.evaluate_escalation(
            from_route="ask", to_route="task").decision == "allow"

    # The orchestrator returns a refusal packet instead of editing files.
    cfg = _cfg(params=4, permission_mode="plan")
    cfg._last_intent_route = "ask"
    refused = orchestrator.run_task(
        tmp_path, cfg, None, None, None, "Fix the failing login test")
    assert refused.applied is False
    assert refused.results == []
    assert "blocked" in refused.reply.lower()

    # ask mode requires the permission broker; a deny stops the turn too.
    cfg = _cfg(params=4, permission_mode="ask")
    cfg._last_intent_route = "ask"
    monkeypatch.setattr(security, "request_permission",
                        lambda *a, **k: (False, "denied in test"))
    refused = orchestrator.run_task(
        tmp_path, cfg, None, None, None, "Fix the failing login test")
    assert refused.applied is False
    assert "denied" in refused.reply.lower()


def test_gui_unified_chat_endpoint_returns_route_badge_and_preserves_legacy_aliases(
        tmp_path, monkeypatch):
    cfg = _cfg(hosted=True)
    monkeypatch.setattr(core.STATE, "cfg", cfg, raising=False)
    monkeypatch.setattr(core.STATE, "root", None, raising=False)
    monkeypatch.setattr(core.STATE, "last_resolved_route", "", raising=False)
    spawned: list[str] = []

    def fake_spawn(kind, title, fn, *, echo=None, **kwargs):
        spawned.append(kind)
        return SimpleNamespace(id=101)

    monkeypatch.setattr(jobs, "spawn", fake_spawn)

    status, body = server.POST_ROUTES["/api/chat"](
        {}, {"prompt": "What if we refactored the parser?",
             "mode": "auto-route"})
    assert status == 202
    assert body["ok"] is True and body["job"] == 101
    assert body["resolved_route"] == "ask"
    assert body["route_badge"] == "Read-only Q&A"
    assert spawned[-1] == "explain"

    # The routed job carries the same metadata jobs attach to messages.
    decision = intent_router.route_intent(
        "What if we refactored the parser?", None, cfg)
    routed = server._routed_body(
        {"prompt": "What if we refactored the parser?"}, decision, "")
    assert routed["resolved_route"] == "ask"
    assert jobs._route_fields(routed) == {
        "resolved_route": "ask", "route_badge": "Read-only Q&A",
        "escalation_required": False,
    }

    status, body = server.POST_ROUTES["/api/chat"](
        {}, {"prompt": "Fix the failing login test", "mode": "task"})
    assert status == 202 and body["resolved_route"] == "task"
    assert body["route_badge"] == "Single-step Task"
    assert spawned[-1] == "task"

    # The Plan pill spawns the plan-generation (auto) job in plan-only mode.
    status, body = server.POST_ROUTES["/api/chat"](
        {}, {"prompt": "Outline the migration", "mode": "plan"})
    assert status == 202
    assert body["resolved_route"] == "plan"
    assert body["route_badge"] == "Plan"
    assert spawned[-1] == "auto"
    plan_decision = intent_router.route_intent(
        "Outline the migration", None, cfg, pinned_mode="plan")
    plan_routed = server._routed_body(
        {"prompt": "Outline the migration"}, plan_decision, "")
    assert plan_routed["mode"] == "auto"
    assert jobs.auto_plan_only(plan_routed) is True

    # POST /api/run with auto-route must NOT eagerly advance STATE before the
    # job guard runs; once STATE records "ask" (via run_explain), a following
    # ask -> task decision carries previous_route="ask" and escalation_required.
    monkeypatch.setattr(core.STATE, "last_resolved_route", "", raising=False)
    status, legacy = server.POST_ROUTES["/api/run"](
        {}, {"mode": "auto-route", "text": "Does the retry loop work?"})
    assert status == 202 and legacy == {"ok": True, "job": 101}
    assert core.STATE.last_resolved_route == ""

    monkeypatch.setattr(core.STATE, "last_resolved_route", "ask", raising=False)
    next_decision, previous = server._resolve_chat_decision(
        "Fix the failing login test", "auto-route")
    assert previous == "ask"
    assert next_decision.resolved_route == "task"
    assert next_decision.escalation_required is True
    next_routed = server._routed_body(
        {"text": "Fix the failing login test"}, next_decision, previous)
    assert next_routed["previous_route"] == "ask"
    assert next_routed["escalation_required"] is True

    # Legacy aliases keep the exact old (job-only) payload and mode mapping.
    before = len(spawned)
    for path, expected_kind in (("/api/ask", "explain"),
                                ("/api/auto", "auto"),
                                ("/api/new", "new")):
        status, legacy = server.POST_ROUTES[path](
            {}, {"text": "legacy prompt"})
        assert status == 202
        assert legacy == {"ok": True, "job": 101}
        assert spawned[before] == expected_kind
        before += 1
    status, legacy = server.POST_ROUTES["/api/run"](
        {}, {"mode": "task", "text": "legacy task"})
    assert status == 202 and legacy == {"ok": True, "job": 101}

    status, help_body = server.POST_ROUTES["/api/how"](
        {}, {"query": "how do I disable thinking?", "use_model": False})
    assert status == 200
    assert help_body["ok"] is True and help_body["used_model"] is False


def test_how_side_channel_does_not_mutate_transcript_or_prefix_hash(
        tmp_path, monkeypatch):
    messages = _fixed_messages()
    monkeypatch.setattr(core.STATE, "messages", messages, raising=False)
    monkeypatch.setattr(core.STATE, "_mid", 3, raising=False)
    before = json.dumps(messages, sort_keys=True)
    before_hash = kv_persist.prefix_hash(messages)

    answer = how.ask_how_ephemeral(
        "how do I disable thinking?", cfg=_cfg(params=4))
    assert answer["ok"] is True
    assert "disable_thinking" in answer["answer"]
    assert json.dumps(messages, sort_keys=True) == before
    assert kv_persist.prefix_hash(messages) == before_hash


def test_tui_unified_composer_and_backwards_compat_commands(
        tmp_path, monkeypatch):
    cfg = _cfg(params=4, permission_mode="accept-edits")
    monkeypatch.setattr(
        "pedacito.update.check_for_update_async", lambda *a, **k: None)
    out = io.StringIO()
    session = TuiSession(tmp_path, cfg, headless=True, stdout=out)
    try:
        calls: list[tuple] = []
        monkeypatch.setattr(session, "run_ask",
                            lambda text, plan=False: calls.append(
                                ("ask", text, plan)))
        monkeypatch.setattr(session, "run_task",
                            lambda text: calls.append(("task", text)))
        monkeypatch.setattr(session, "run_auto",
                            lambda text: calls.append(("auto", text)))
        monkeypatch.setattr(session, "_auto_with_nudge",
                            lambda text: calls.append(("auto-nudge", text)))
        monkeypatch.setattr(session, "show_plan",
                            lambda text="": calls.append(("plan", text)))

        assert session.chat_mode == "auto-route"
        # WP-9900A: the default auto-route chat mode renders as the user-facing
        # two-intent label Build/Edit in the TUI header.
        assert "[Build/Edit]" in "\n".join(session.header_lines(140))

        session.handle_line("How does the retry loop work?")
        assert calls[-1][0] == "ask"
        session.handle_line("Fix the failing login test")
        assert calls[-1][0] == "task"

        session.handle_line("/ask what is the entry point?")
        assert calls[-1] == ("ask", "what is the entry point?", False)
        session.handle_line("/auto build the whole feature")
        assert calls[-1] == ("auto-nudge", "build the whole feature")
        session.handle_line("/plan")
        assert calls[-1][0] == "plan"

        session.handle_line("/chat-mode plan")
        assert session.chat_mode == "plan"
        session.handle_line("Outline the migration")
        assert calls[-1] == ("plan", "Outline the migration")

        # /how is an ephemeral overlay: transcript length is untouched.
        transcript_before = len(session.transcript)
        monkeypatch.setattr(
            "pedacito.tui.commands.how_mod.ask_how_ephemeral",
            lambda question, cfg=None: {
                "ok": True, "answer": "Use disable_thinking = true."})
        session.handle_line("/how how do I disable thinking?")
        assert session.how_open is True
        assert "disable_thinking" in session.how_answer
        assert len(session.transcript) == transcript_before

        # ASCII-only route badges are safe under Windows cp1252.
        for badge in ("[Ask]", "[Task]", "[Auto]", "[Plan]"):
            badge.encode("cp1252")
    finally:
        session.close()


def test_intent_router_planning_questions_stay_ask_while_commands_plan():
    cfg = _cfg(params=27)
    for prompt in (
        "What if we plan the migration?",
        "How does the planner break this into steps?",
        "Could we create a plan for auth?",
    ):
        decision = intent_router.route_intent(prompt, None, cfg)
        assert decision.resolved_route == "ask", prompt
        assert decision.requires_mutation is False, prompt

    for prompt in (
        "Plan the migration",
        "Create a plan for auth",
    ):
        decision = intent_router.route_intent(prompt, None, cfg)
        assert decision.resolved_route == "plan", prompt
        assert decision.requires_mutation is False, prompt


def test_policy_evaluate_escalation_managed_sandbox_and_taint(
        tmp_path, monkeypatch):
    # Managed policy allow_write=False denies escalation even in accept-edits.
    monkeypatch.setattr(
        "pedacito.team_policy.load_managed_policy",
        lambda: {"capabilities": {"allow_write": False}})
    managed_engine = policy.PolicyEngine(
        _cfg(params=4, permission_mode="accept-edits"), root=tmp_path)
    managed_verdict = managed_engine.evaluate_escalation(
        from_route="ask", to_route="task")
    assert managed_verdict.decision == "deny"
    assert "managed_write_disabled" in managed_verdict.matched_rule

    # sandbox_mode="read-only" denies escalation even in accept-edits.
    monkeypatch.setattr("pedacito.team_policy.load_managed_policy", lambda: {})
    ro_cfg = _cfg(params=4, permission_mode="accept-edits")
    ro_cfg.sandbox_mode = "read-only"
    ro_engine = policy.PolicyEngine(ro_cfg, root=tmp_path)
    ro_verdict = ro_engine.evaluate_escalation(
        from_route="ask", to_route="auto")
    assert ro_verdict.decision == "deny"
    assert "sandbox_read_only" in ro_verdict.matched_rule

    # Taint quarantine downgrades accept-edits to ask (or deny when
    # approval_policy="never").
    monkeypatch.setattr(
        "pedacito.taint.quarantine_gate",
        lambda cap, target: (True, "quarantined in test"))
    taint_cfg = _cfg(params=4, permission_mode="accept-edits")
    taint_engine = policy.PolicyEngine(taint_cfg, root=tmp_path)
    taint_ask = taint_engine.evaluate_escalation(
        from_route="ask", to_route="task")
    assert taint_ask.decision == "ask"
    assert "taint_quarantined" in taint_ask.matched_rule

    taint_never_cfg = _cfg(params=4, permission_mode="accept-edits")
    taint_never_cfg.approval_policy = "never"
    taint_never_engine = policy.PolicyEngine(taint_never_cfg, root=tmp_path)
    taint_deny = taint_never_engine.evaluate_escalation(
        from_route="ask", to_route="task")
    assert taint_deny.decision == "deny"
    assert "taint_quarantined" in taint_deny.matched_rule


def test_gui_escalation_fallback_and_denied_retry_does_not_advance_state(
        tmp_path, monkeypatch):
    monkeypatch.setattr("pedacito.team_policy.load_managed_policy", lambda: {})
    monkeypatch.setattr(core.STATE, "last_resolved_route", "ask", raising=False)

    # Missing previous_route falls back to STATE.last_resolved_route="ask".
    plan_cfg = _cfg(params=4, permission_mode="plan")
    plan_cfg._last_intent_route = "ask"
    blocked = jobs._escalation_blocked(
        plan_cfg, tmp_path, {"text": "Edit app.py"}, "task")
    assert "blocked" in blocked.lower()
    # A denied call must not advance route state, so retrying stays blocked.
    assert core.STATE.last_resolved_route == "ask"
    assert plan_cfg._last_intent_route == "ask"
    retry_blocked = jobs._escalation_blocked(
        plan_cfg, tmp_path, {"text": "Edit app.py"}, "task")
    assert "blocked" in retry_blocked.lower()

    # Empty previous_route also falls back to STATE.last_resolved_route="ask".
    allow_cfg = _cfg(params=4, permission_mode="accept-edits")
    allow_cfg._last_intent_route = "ask"
    assert jobs._escalation_blocked(
        allow_cfg, tmp_path,
        {"text": "Edit app.py", "previous_route": ""}, "task") == ""


def test_gui_plan_only_auto_skips_mutating_guard_and_records_plan(
        tmp_path, monkeypatch):
    monkeypatch.setattr("pedacito.team_policy.load_managed_policy", lambda: {})
    cfg = _cfg(params=4, permission_mode="plan")
    cfg._last_intent_route = "ask"
    monkeypatch.setattr(core.STATE, "last_resolved_route", "ask", raising=False)
    monkeypatch.setattr(core.STATE, "root", tmp_path, raising=False)
    monkeypatch.setattr(core.STATE, "cfg", cfg, raising=False)

    fake_project = SimpleNamespace(cfg=cfg, client=SimpleNamespace(),
                                   root=tmp_path, agent=None, idx=None)
    monkeypatch.setattr(jobs, "_ensure_index", lambda job: None)
    monkeypatch.setattr(jobs, "_project", lambda: fake_project)
    monkeypatch.setattr(jobs, "_echo_user", lambda *a, **k: None)
    monkeypatch.setattr(jobs, "_apply_security_choices", lambda *a, **k: None)
    monkeypatch.setattr(jobs, "_set_pinned_refs", lambda *a, **k: None)

    guard_calls: list[tuple] = []
    monkeypatch.setattr(
        jobs, "_escalation_blocked",
        lambda *a, **k: (guard_calls.append(a), "should not run")[1])

    class _StopAfterGuard(RuntimeError):
        pass

    monkeypatch.setattr(
        jobs, "_evict_other_servers",
        lambda _cfg: (_ for _ in ()).throw(_StopAfterGuard()))

    try:
        jobs.run_auto(
            SimpleNamespace(id=1, cancel_event=None),
            {"text": "Outline the migration", "plan_only": True})
    except _StopAfterGuard:
        pass
    assert guard_calls == []
    assert core.STATE.last_resolved_route == "plan"
    assert cfg._last_intent_route == "plan"


def test_tui_mixed_entrypoint_ask_to_task_and_auto_guarded(
        tmp_path, monkeypatch):
    monkeypatch.setattr("pedacito.team_policy.load_managed_policy", lambda: {})
    monkeypatch.setattr(
        "pedacito.update.check_for_update_async", lambda *a, **k: None)

    # 1) permission_mode="plan": /ask -> plain edit is blocked (run_task not called)
    #    and /ask -> /auto is blocked before PLAN.md generation.
    plan_cfg = _cfg(params=4, permission_mode="plan")
    session = TuiSession(tmp_path, plan_cfg, headless=True, stdout=io.StringIO())
    try:
        monkeypatch.setattr(session, "_evict_servers", lambda: None)
        monkeypatch.setattr(
            session, "_ensure_backend",
            lambda: (SimpleNamespace(), SimpleNamespace(), SimpleNamespace()))
        monkeypatch.setattr(session, "_sync_pins", lambda: None)
        monkeypatch.setattr(session, "_refresh_warmup", lambda c: None)
        monkeypatch.setattr(
            session, "_run_in_worker",
            lambda fn: {"result": "read-only answer", "error": None})

        session.handle_line("/ask how does auth work?")
        assert session._last_route == "ask"
        assert plan_cfg._last_intent_route == "ask"

        task_calls: list[str] = []
        monkeypatch.setattr(session, "run_task",
                            lambda text: task_calls.append(text))
        session.handle_line("Fix the failing login test")
        assert task_calls == []
        assert session._last_route == "ask"

        auto_worker_calls: list[object] = []
        monkeypatch.setattr(
            session, "_run_in_worker",
            lambda fn: (auto_worker_calls.append(fn), {"result": 0, "error": None})[1])
        session.run_auto("Build the new billing service")
        assert auto_worker_calls == []
        assert session._last_route == "ask"
    finally:
        session.close()

    # 2) permission_mode="accept-edits": /ask -> plain edit is allowed.
    allow_cfg = _cfg(params=4, permission_mode="accept-edits")
    session2 = TuiSession(tmp_path, allow_cfg, headless=True, stdout=io.StringIO())
    try:
        monkeypatch.setattr(session2, "_evict_servers", lambda: None)
        monkeypatch.setattr(
            session2, "_ensure_backend",
            lambda: (SimpleNamespace(), SimpleNamespace(), SimpleNamespace()))
        monkeypatch.setattr(session2, "_sync_pins", lambda: None)
        monkeypatch.setattr(session2, "_refresh_warmup", lambda c: None)
        monkeypatch.setattr(
            session2, "_run_in_worker",
            lambda fn: {"result": "read-only answer", "error": None})

        session2.handle_line("/ask how does auth work?")
        assert session2._last_route == "ask"

        task_calls2: list[str] = []
        monkeypatch.setattr(session2, "run_task",
                            lambda text: task_calls2.append(text))
        session2.handle_line("Fix the failing login test")
        assert task_calls2 == ["Fix the failing login test"]
        assert session2._last_route == "task"
    finally:
        session2.close()
