"""WP-8302: three-tier hybrid intent & specialty delegation wiring.

Covers the optional CPU semantic router's advisory integration into
``pedacito.intent_router`` (chat-type routing), ``pedacito.roles`` (specialty
delegation), ``pedacito.cost_router`` / ``pedacito.llm.routing`` (telemetry
echo), plus the security invariants that the router is strictly advisory and
the lazy-loading invariant that ``model2vec``/``numpy`` never enter
``sys.modules`` on a cold import.

Everything is offline: the semantic router is mocked via
``register_router_backend`` or ``monkeypatch`` and no model2vec/numpy download
or subprocess ever runs (except the one lazy-import probe, which only imports
stdlib + pedacito).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cost_router, intent_router, roles  # noqa: E402
from pedacito import semantic_router as sem_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm import routing as llm_routing  # noqa: E402
from pedacito.semantic_router import (  # noqa: E402
    SemanticRouteResult,
    SemanticRouter,
    SpecialtyRouteResult,
)

ROOT = Path(__file__).resolve().parents[1]

LOCAL = "http://127.0.0.1:11434/v1"
DEEPSEEK = "https://api.deepseek.com/v1"


# --------------------------------------------------------------------------- #
# Deterministic mock semantic router.
# --------------------------------------------------------------------------- #

def _chat_result(route, confidence, backend="mock", model="mock-model",
                 latency_ms=1.5, scores=None, fallback_reason=""):
    return SemanticRouteResult(route, confidence, latency_ms, backend, model,
                               scores or {}, fallback_reason)


def _spec_result(specialty, complexity, confidence, backend="mock",
                 model="mock-model", latency_ms=1.5, scores=None,
                 fallback_reason=""):
    return SpecialtyRouteResult(specialty, complexity, confidence, latency_ms,
                                backend, model, scores or {}, fallback_reason)


class _MockRouter(SemanticRouter):
    """A controllable semantic router that records every call it serves.

    ``chat`` is ``(route, confidence)``; ``specialty`` is
    ``(specialty, complexity, confidence)``. ``None`` makes the corresponding
    method return a low-confidence fallback so a call is observable but never
    authoritative.
    """

    backend = "mock"

    def __init__(self, calls, chat=None, specialty=None, model="mock-model"):
        self.model = model
        self.calls = calls
        self._chat = chat
        self._specialty = specialty

    def route_chat(self, prompt):
        self.calls.append(("chat", prompt))
        if self._chat is None:
            return _chat_result("ask", 0.5)
        route, confidence = self._chat
        return _chat_result(route, confidence, model=self.model)

    def route_specialty(self, prompt):
        self.calls.append(("specialty", prompt))
        if self._specialty is None:
            return _spec_result("", "", 0.0, model=self.model)
        specialty, complexity, confidence = self._specialty
        return _spec_result(specialty, complexity, confidence, model=self.model)


def _install_mock(monkeypatch, chat=None, specialty=None):
    """Point ``get_semantic_router`` at a recording mock and return its calls."""
    calls: list = []

    def factory(**kwargs):
        return _MockRouter(calls, chat=chat, specialty=specialty)

    monkeypatch.setattr("pedacito.semantic_router.get_semantic_router", factory)
    sem_mod.reset_router_cache()
    return calls


def _cfg(params: float = 27.0) -> Config:
    cfg = Config()
    cfg.model = "test-model"
    cfg.context_tokens = 32768
    cfg.model_params_b = params
    return cfg


# --------------------------------------------------------------------------- #
# Tier 1: deterministic rules always win, never invoking the semantic router.
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("prompt", [
    "What if we refactored the parser?",
    "How does the retry loop work?",
    "¿cómo funciona la autenticación?",
    "Explain the authentication flow.",
    "Could we refactor the parser?",
])
def test_tier1_hypothetical_questions_never_call_semantic_router(monkeypatch, prompt):
    calls = _install_mock(monkeypatch, chat=("auto", 0.99))
    cfg = _cfg(params=40)  # autonomous band would otherwise allow auto
    decision = intent_router.route_intent(
        prompt, None, cfg, semantic_router_enabled=True)
    assert calls == [], prompt
    assert decision.resolved_route == "ask", prompt
    assert decision.requires_mutation is False, prompt
    assert decision.router_backend == "deterministic", prompt
    assert decision.router_confidence == 1.0


@pytest.mark.parametrize("pinned", ["ask", "task", "auto", "plan"])
def test_tier1_pinned_modes_never_call_semantic_router(monkeypatch, pinned):
    calls = _install_mock(monkeypatch, chat=("auto", 0.99))
    cfg = _cfg(params=40)
    decision = intent_router.route_intent(
        "Fix the failing login test", None, cfg,
        pinned_mode=pinned, semantic_router_enabled=True)
    assert calls == []
    assert decision.resolved_route == pinned
    assert decision.router_backend == "deterministic"


def test_tier1_explicit_plan_and_negated_never_call_semantic_router(monkeypatch):
    calls = _install_mock(monkeypatch, chat=("auto", 0.99))
    cfg = _cfg(params=40)
    plan = intent_router.route_intent(
        "Plan the migration", None, cfg, semantic_router_enabled=True)
    assert plan.resolved_route == "plan"
    assert plan.router_backend == "deterministic"
    assert calls == []

    negated = intent_router.route_intent(
        "do not change anything, just explain the config", None, cfg,
        semantic_router_enabled=True)
    assert negated.resolved_route == "ask"
    assert negated.router_backend == "deterministic"
    assert calls == []


@pytest.mark.parametrize("prompt,expected", [
    ("/ask what is the entry point?", "ask"),
    ("/task fix the failing login test", "task"),
    ("/auto build the whole feature", "auto"),
    ("/plan migrate the auth system", "plan"),
    ("/how do I reset my config?", "ask"),
])
def test_tier1_leading_slash_commands_never_call_semantic_router(
        monkeypatch, prompt, expected):
    """Explicit leading slash commands are Tier 1 (0 ms): they resolve
    deterministically and never invoke the semantic router. ``/how`` maps to the
    read-only ``ask`` side channel."""
    calls = _install_mock(monkeypatch, chat=("auto", 0.99))
    cfg = _cfg(params=40)
    decision = intent_router.route_intent(
        prompt, None, cfg, semantic_router_enabled=True)
    assert calls == [], prompt
    assert decision.resolved_route == expected, prompt
    assert decision.router_backend == "deterministic", prompt
    assert decision.router_confidence == 1.0, prompt
    assert decision.requires_mutation is (expected in ("task", "auto")), prompt
    if prompt.startswith("/how"):
        assert decision.reason == "explicit /how command"


@pytest.mark.parametrize("prompt", [
    "qué pasaría si refactorizamos esto",
    "que pasaria si refactorizamos esto",
    "cómo funciona el enrutador",
    "por qué falla la validación",
    "no cambies nada, solo explica el flujo",
    "sin modificar el código, describe la arquitectura",
])
def test_tier1_spanish_hypothetical_and_readonly_never_call_semantic_router(
        monkeypatch, prompt):
    """Spanish hypothetical/read-only prompts must stay read-only ``ask`` at
    Tier 1, exactly like the English guards, without touching the router."""
    calls = _install_mock(monkeypatch, chat=("auto", 0.99))
    cfg = _cfg(params=40)
    decision = intent_router.route_intent(
        prompt, None, cfg, semantic_router_enabled=True)
    assert calls == [], prompt
    assert decision.resolved_route == "ask", prompt
    assert decision.requires_mutation is False, prompt
    assert decision.router_backend == "deterministic", prompt


def test_tier1_spanish_plan_never_calls_semantic_router(monkeypatch):
    calls = _install_mock(monkeypatch, chat=("auto", 0.99))
    cfg = _cfg(params=40)
    decision = intent_router.route_intent(
        "haz un plan para migrar la autenticación", None, cfg,
        semantic_router_enabled=True)
    assert calls == []
    assert decision.resolved_route == "plan"
    assert decision.router_backend == "deterministic"


def test_spanish_edit_prompt_semantic_task_stays_task(monkeypatch):
    """A Spanish imperative edit routed by the semantic router as ``task`` stays
    ``task`` -- it is not demoted to ``ask`` because English regexes missed it."""
    prompt = "arregla este error en la validación"
    calls = _install_mock(monkeypatch, chat=("task", 0.9))
    cfg = _cfg(params=27)
    decision = intent_router.route_intent(
        prompt, None, cfg, semantic_router_enabled=True)
    assert calls == [("chat", prompt)]
    assert decision.resolved_route == "task"
    assert decision.requires_mutation is True
    assert decision.router_backend == "mock"


def test_confident_semantic_task_not_demoted_by_english_only_mutation_regex(
        monkeypatch):
    """Tier-1 already caught questions/read-only prompts, so a confident
    semantic ``task`` on a phrasing the English mutation regexes miss is kept
    instead of being blindly demoted to ``ask``."""
    prompt = "deja listo el bug de validación"
    _install_mock(monkeypatch, chat=("task", 0.9))
    cfg = _cfg(params=27)
    decision = intent_router.route_intent(
        prompt, None, cfg, semantic_router_enabled=True)
    assert decision.resolved_route == "task"
    assert decision.router_backend == "mock"


# --------------------------------------------------------------------------- #
# Tier 2: confident semantic verdict selects the route and records telemetry.
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("route,prompt,params,requires_mutation", [
    ("ask", "summarize the project README", 27.0, False),
    ("task", "fix the failing login test", 27.0, True),
    ("auto", "build the whole feature across the backend and frontend", 27.0, True),
    ("plan", "prepare a roadmap for the migration", 27.0, False),
])
def test_tier2_semantic_route_selects_and_records_telemetry(
        monkeypatch, route, prompt, params, requires_mutation):
    calls = _install_mock(monkeypatch, chat=(route, 0.9))
    cfg = _cfg(params=params)
    decision = intent_router.route_intent(
        prompt, None, cfg, semantic_router_enabled=True,
        semantic_router_model="mock-model")
    assert calls == [("chat", prompt)]
    assert decision.resolved_route == route
    assert decision.requires_mutation is requires_mutation
    assert decision.router_backend == "mock"
    assert decision.router_model == "mock-model"
    assert decision.router_confidence == pytest.approx(0.9)
    assert decision.router_latency_ms >= 0.0
    assert decision.router_fallback_reason == ""


def test_tier2_semantic_how_route_maps_to_readonly_ask(monkeypatch):
    calls = _install_mock(monkeypatch, chat=("how", 0.9))
    cfg = _cfg(params=27)
    decision = intent_router.route_intent(
        "give me step by step instructions for deploying", None, cfg,
        semantic_router_enabled=True)
    assert calls == [("chat", "give me step by step instructions for deploying")]
    assert decision.resolved_route == "ask"          # `how` is a side channel
    assert decision.requires_mutation is False
    assert decision.router_backend == "mock"


def test_tier2_deterministic_band_does_not_silently_promote_ambiguous_auto(
        monkeypatch):
    """A <=14b deterministic band never promotes an ambiguous prompt to auto
    without explicit multi-file/architecture intent, even at high confidence."""
    _install_mock(monkeypatch, chat=("auto", 0.99))
    cfg = _cfg(params=14)  # deterministic band
    decision = intent_router.route_intent(
        "fix the failing login test", None, cfg, semantic_router_enabled=True)
    assert decision.resolved_route == "task"
    assert decision.requires_mutation is True
    assert decision.router_backend == "mock"
    # An explicit multi-file/architecture request IS allowed to auto.
    multi = intent_router.route_intent(
        "refactor the parser across several modules", None, cfg,
        semantic_router_enabled=True)
    assert multi.resolved_route == "auto"
    assert multi.router_backend == "mock"


# --------------------------------------------------------------------------- #
# Tier 3: graceful fallback with accurate fallback_reason.
# --------------------------------------------------------------------------- #

def test_tier3_disabled_falls_back_to_heuristic(monkeypatch):
    calls = _install_mock(monkeypatch, chat=("auto", 0.99))
    cfg = _cfg(params=27)
    # No semantic_router_enabled -> disabled by default; the router is never
    # consulted and the heuristic classifier decides.
    decision = intent_router.route_intent(
        "summarize the project README", None, cfg)
    assert calls == []
    assert decision.resolved_route == "ask"
    assert decision.router_backend == "heuristic"
    assert decision.router_confidence == 0.0
    assert decision.router_fallback_reason == "disabled"


def test_tier3_below_threshold_falls_back_to_heuristic(monkeypatch):
    calls = _install_mock(monkeypatch, chat=("task", 0.5))
    cfg = _cfg(params=27)
    decision = intent_router.route_intent(
        "summarize the project README", None, cfg, semantic_router_enabled=True)
    assert calls == [("chat", "summarize the project README")]
    assert decision.resolved_route == "ask"
    assert decision.router_backend == "heuristic"
    assert decision.router_fallback_reason == "below_threshold"
    # BUG-001: a below-threshold fallback carries the model's REAL top
    # confidence (0.5 here), not a misleading 0.0, so /status and Trace
    # Inspector show the actual score next to `fallback: below_threshold`.
    assert decision.router_confidence == pytest.approx(0.5)


def test_tier3_not_installed_extra_falls_back(monkeypatch):
    monkeypatch.setattr(sem_mod, "router_available", lambda: False)
    sem_mod.reset_router_cache()
    cfg = _cfg(params=27)
    decision = intent_router.route_intent(
        "summarize the project README", None, cfg, semantic_router_enabled=True)
    assert decision.resolved_route == "ask"
    assert decision.router_backend == "heuristic"
    assert decision.router_fallback_reason == "not_installed"


def test_tier3_router_exception_falls_back(monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("model2vec exploded")

    monkeypatch.setattr("pedacito.semantic_router.get_semantic_router", boom)
    sem_mod.reset_router_cache()
    cfg = _cfg(params=27)
    decision = intent_router.route_intent(
        "summarize the project README", None, cfg, semantic_router_enabled=True)
    assert decision.resolved_route == "ask"
    assert decision.router_backend == "heuristic"
    assert decision.router_fallback_reason == "error"


def test_tier3_backend_load_failure_maps_to_error(monkeypatch):
    def broken_router(**kwargs):
        return _MockRouter([], chat=("task", 0.0))  # never consulted below
    monkeypatch.setattr("pedacito.semantic_router.get_semantic_router",
                        broken_router)

    class _LoadFailRouter(SemanticRouter):
        backend = "model2vec"
        model = "model2vec"

        def route_chat(self, prompt):
            return _chat_result("auto", 0.0, backend="model2vec",
                                fallback_reason="RuntimeError: weights not cached")

        def route_specialty(self, prompt):
            return _spec_result("", "", 0.0, backend="model2vec")

    monkeypatch.setattr("pedacito.semantic_router.get_semantic_router",
                        lambda **kw: _LoadFailRouter())
    sem_mod.reset_router_cache()
    cfg = _cfg(params=27)
    decision = intent_router.route_intent(
        "summarize the project README", None, cfg, semantic_router_enabled=True)
    assert decision.resolved_route == "ask"
    assert decision.router_backend == "heuristic"
    assert decision.router_fallback_reason == "error"


# --------------------------------------------------------------------------- #
# Specialty & complexity delegation (roles.py / cost_router.py / llm.routing).
# --------------------------------------------------------------------------- #

def _specialty_cfg(hosted=False):
    cfg = Config()
    cfg.base_url = LOCAL
    cfg.model = "general-8b"
    cfg.vram_gb = 24
    cfg.sources = {}
    cfg.active_profile = "worker"
    cfg.auto_route_specialties = True
    cfg.auto_route_allow_hosted = False
    cfg.semantic_router_enabled = True
    profiles = {
        "worker": {"model": "general-8b", "specialties": ["general"]},
        "ui": {"model": "ui-12b", "specialties": ["frontend_ui"]},
    }
    if hosted:
        # sql_data exists ONLY on a hosted profile, so a semantic sql_data
        # recommendation must not be able to select it while hosted is off.
        profiles["hosted-sql"] = {"model": "deepseek-sql", "base_url": DEEPSEEK,
                                  "specialties": ["sql_data"]}
    else:
        profiles["sql"] = {"model": "sql-12b", "specialties": ["sql_data"]}
    cfg.profiles = profiles
    return cfg


def test_specialty_delegation_feeds_semantic_recommendation(monkeypatch):
    calls = _install_mock(monkeypatch, specialty=("sql_data", "multi_file", 0.95))
    cfg = _specialty_cfg()
    name, tag = roles.select_specialist_profile(
        "summarize the quarterly figures", None, cfg)
    assert tag == "sql_data"
    assert name == "sql"
    assert calls and calls[0][0] == "specialty"
    telemetry = cfg._semantic_specialty_telemetry
    assert telemetry["specialty"] == "sql_data"
    assert telemetry["complexity"] == "multi_file"
    assert telemetry["router_backend"] == "mock"
    assert telemetry["router_confidence"] == pytest.approx(0.95)


def test_specialty_quick_qa_and_general_never_force_a_specialist(monkeypatch):
    for tag in ("quick_qa", "general"):
        _install_mock(monkeypatch, specialty=(tag, "simple", 0.95))
        cfg = _specialty_cfg()
        name, won = roles.select_specialist_profile(
            "summarize the quarterly figures", None, cfg)
        assert won != tag
        assert name in ("", "worker")


def test_hosted_guard_is_never_bypassed_by_semantic_router(monkeypatch):
    """A 0.99-confidence semantic recommendation still cannot select a hosted
    profile while ``auto_route_allow_hosted`` is False."""
    _install_mock(monkeypatch, specialty=("sql_data", "multi_file", 0.99))
    cfg = _specialty_cfg(hosted=True)
    name, tag = roles.select_specialist_profile(
        "summarize the quarterly figures", None, cfg)
    assert (name, tag) == ("", "")          # hosted profile dropped, no local fit
    assert cfg.auto_route_allow_hosted is False


def test_hosted_only_semantic_boost_does_not_suppress_local_specialist(
        monkeypatch):
    """An advisory boost for a hosted-only specialty must not suppress a valid
    local specialist that already matches via keyword scores."""
    _install_mock(monkeypatch, specialty=("sql_data", "multi_file", 0.99))
    cfg = _specialty_cfg(hosted=True)
    # "page" alone scores frontend_ui locally; the boosted sql_data tag exists
    # only on the hosted profile, which the local-only pool drops.
    name, tag = roles.select_specialist_profile("make the page nicer", None, cfg)
    assert (name, tag) == ("ui", "frontend_ui")
    assert cfg.auto_route_allow_hosted is False


def test_cost_router_echoes_semantic_advice_on_local_short_circuit():
    cfg = Config()          # default local base_url -> early return
    cfg.model = "local-model"
    decision = cost_router.select_cost_route(
        cfg, semantic_specialty="sql_data", semantic_complexity="multi_file",
        semantic_telemetry={"router_backend": "mock", "router_confidence": 0.9,
                            "router_latency_ms": 2.0,
                            "router_fallback_reason": ""})
    assert decision.specialty == "sql_data"
    assert decision.complexity == "multi_file"
    assert decision.router_backend == "mock"
    assert decision.router_confidence == 0.9
    assert decision.router_latency_ms == 2.0
    assert decision.router_fallback_reason == ""


def test_cost_router_defaults_unchanged_without_advice():
    cfg = Config()
    cfg.model = "local-model"
    decision = cost_router.select_cost_route(cfg)
    assert decision.specialty == ""
    assert decision.complexity == ""
    assert decision.router_backend == "heuristic"
    assert decision.router_confidence == 1.0


def test_llm_routing_specialty_advice_seams(monkeypatch):
    _install_mock(monkeypatch,
                  specialty=("translation_i18n", "simple", 0.9))
    cfg = Config()
    cfg.semantic_router_enabled = True
    (specialty, complexity), telemetry = llm_routing.specialty_advice(
        "translate the UI strings", cfg)
    assert (specialty, complexity) == ("translation_i18n", "simple")
    assert telemetry["router_backend"] == "mock"
    assert telemetry["router_fallback_reason"] == ""


def test_llm_routing_specialty_advice_disabled_by_default():
    cfg = Config()
    advice, telemetry = llm_routing.specialty_advice("write a SQL query", cfg)
    assert advice is None
    assert telemetry["router_fallback_reason"] == "disabled"


# --------------------------------------------------------------------------- #
# Security guardrails.
# --------------------------------------------------------------------------- #

def test_hypothetical_stays_readonly_ask_even_at_high_confidence(monkeypatch):
    calls = _install_mock(monkeypatch, chat=("auto", 0.99))
    cfg = _cfg(params=40)
    decision = intent_router.route_intent(
        "What if we refactored the parser?", None, cfg,
        semantic_router_enabled=True)
    assert decision.resolved_route == "ask"
    assert decision.requires_mutation is False
    assert calls == []               # Tier 1 guard won, router never consulted


def test_escalation_guard_still_required_with_semantic_router(monkeypatch, tmp_path):
    """A high-confidence semantic ``task`` still sets ``escalation_required``
    after an ``ask`` turn, and ``PolicyEngine.evaluate_escalation`` still gates
    the mutation in plan mode."""
    from pedacito import policy
    _install_mock(monkeypatch, chat=("task", 0.99))
    cfg = _cfg(params=4)
    cfg.permission_mode = "plan"
    decision = intent_router.route_intent(
        "fix the failing login test", None, cfg,
        semantic_router_enabled=True, previous_route="ask")
    assert decision.resolved_route == "task"
    assert decision.escalation_required is True

    engine = policy.PolicyEngine(cfg, root=tmp_path)
    verdict = engine.evaluate_escalation(from_route="ask", to_route="task")
    assert verdict.decision == "deny"          # plan mode denies the mutation


# --------------------------------------------------------------------------- #
# register_router_backend plugs a whole backend through the wiring.
# --------------------------------------------------------------------------- #

def test_register_router_backend_substitution_wires_through():
    calls: list = []

    class _Sub(SemanticRouter):
        backend = "wp8302-sub"

        def __init__(self, model_name="x", **kwargs):
            self.model = model_name

        def route_chat(self, prompt):
            calls.append(prompt)
            return SemanticRouteResult("task", 0.95, 0.5, "wp8302-sub",
                                       self.model, {"task": 0.95})

        def route_specialty(self, prompt):
            return SpecialtyRouteResult("coding", "simple", 0.95, 0.5,
                                        "wp8302-sub", self.model, {"coding": 0.95})

    original = sem_mod._router_backends.get("model2vec")
    try:
        sem_mod.register_router_backend(
            "model2vec", lambda model_name="x", **kw: _Sub(model_name))
        sem_mod.reset_router_cache()
        cfg = _cfg(params=27)
        decision = intent_router.route_intent(
            "fix the failing login test", None, cfg,
            semantic_router_enabled=True)
        assert decision.resolved_route == "task"
        assert decision.router_backend == "wp8302-sub"
        assert calls == ["fix the failing login test"]
    finally:
        if original is not None:
            sem_mod._router_backends["model2vec"] = original
        else:
            sem_mod._router_backends.pop("model2vec", None)
        sem_mod.reset_router_cache()


# --------------------------------------------------------------------------- #
# Lazy-loading: model2vec / numpy never enter sys.modules on a cold import.
# --------------------------------------------------------------------------- #

def test_cold_import_never_pulls_model2vec_or_numpy():
    code = (
        "import sys\n"
        "import pedacito.intent_router\n"
        "import pedacito.llm.routing\n"
        "import pedacito.cost_router\n"
        "import pedacito.roles\n"
        "import pedacito.hybrid_routing\n"
        "assert 'model2vec' not in sys.modules, 'model2vec leaked into sys.modules'\n"
        "assert 'numpy' not in sys.modules, 'numpy leaked into sys.modules'\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), check=True)
