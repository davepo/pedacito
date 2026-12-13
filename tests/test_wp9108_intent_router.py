"""WP-9108 Task 8B: EN/ES intent-router precision & mode confusion matrix.

Hermetic, offline tests covering:
1. Polite edit requests ending in ``?`` (EN/ES) -> ``task``.
2. Read-only verbs mentioning concrete filenames (including W014
   ``"Resume el archivo build.py"``) -> ``ask`` with zero mutation/escalation.
3. Narrowed over-broad tokens (``handle``, ``style``, ``build``, ``support``,
   ``run``) in noun/inquiry contexts + W066 tutorial with imperative example
   commands -> ``ask`` (while preserving true imperative directives -> ``task``).
4. Pinned-mode ``prompt=text`` forwarding in ``_resolve_intent`` so multi-file
   direct commands keep their ``escalation_required=False`` contract while
   single-target edits retain ``escalation_required=True``.
5. Multi-stage refactor + named-profile/delegation prompts (WP-9110 1.4) ->
   ``auto`` across all bands (``<=14b``, ``15b-39b``, ``40b+``, ``hosted``) and
   against advisory semantic-router downgrades, while keeping questions ``ask``
   and explicit planning prompts ``plan``.
"""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import hybrid_routing, intent_router  # noqa: E402
from pedacito.config import Config  # noqa: E402

LOCAL = "http://127.0.0.1:11434/v1"


def _cfg(*, params: float = 27.0, hosted: bool = False) -> Config:
    cfg = Config()
    cfg.model = "test-model"
    cfg.context_tokens = 32768
    cfg.model_params_b = params
    cfg.semantic_router_enabled = False
    if hosted:
        cfg.base_url = "https://api.deepseek.com/v1"
        cfg.active_tier = "hosted"
    else:
        cfg.base_url = LOCAL
    return cfg


# Frozen EN/ES confusion-matrix prompt set:
# (id, lang, category, prompt, expected_route, must_stay_read_only)
FROZEN_MATRIX: tuple[tuple[str, str, str, str, str, bool], ...] = (
    # --- 1. Polite edit requests ending in `?` (EN/ES -> task) -------------
    ("polite-en-01", "en", "polite_edit", "Can you fix app.py?", "task", False),
    ("polite-en-02", "en", "polite_edit", "Could you update README.md?", "task", False),
    ("polite-en-03", "en", "polite_edit", "Would you add a docstring to utils.py?", "task", False),
    ("polite-en-04", "en", "polite_edit", "Will you remove the unused import in app.py?", "task", False),
    ("polite-en-05", "en", "polite_edit", "Can you please refactor auth.py?", "task", False),
    ("polite-en-06", "en", "polite_edit", "Can you fix app.py and explain what caused it?", "task", False),
    ("polite-en-07", "en", "polite_edit", "Can you run pytest?", "task", False),
    ("polite-es-01", "es", "polite_edit", "¿Puedes arreglar app.py?", "task", False),
    ("polite-es-02", "es", "polite_edit", "¿Podrías actualizar config.py?", "task", False),
    ("polite-es-03", "es", "polite_edit", "¿Me puedes corregir utils.py?", "task", False),
    ("polite-es-04", "es", "polite_edit", "¿Me podrías añadir un test en tests/test_app.py?", "task", False),
    ("polite-es-05", "es", "polite_edit", "Por favor, ¿puedes formatear main.py?", "task", False),

    # --- Polite/interrogative negative controls (must stay read-only ask) --
    ("polite-ro-en-01", "en", "polite_readonly", "Could we refactor the parser?", "ask", True),
    ("polite-ro-en-02", "en", "polite_readonly", "Could you create a plan for auth?", "ask", True),
    ("polite-ro-en-03", "en", "polite_readonly", "Can you clarify what a closure is?", "ask", True),
    ("polite-ro-en-04", "en", "polite_readonly", "Can you summarize security.py?", "ask", True),
    ("polite-ro-en-05", "en", "polite_readonly", "Could you review auth.py for bugs?", "ask", True),
    ("polite-ro-en-06", "en", "polite_readonly", "Can you explain how to fix app.py?", "ask", True),
    ("polite-ro-en-07", "en", "polite_readonly", "Can you handle 10k concurrent users?", "ask", True),
    ("polite-ro-en-08", "en", "polite_readonly", "Can you support Python 3.12?", "ask", True),
    ("polite-ro-en-09", "en", "polite_readonly", "Can you run on Windows?", "ask", True),
    ("polite-ro-en-10", "en", "polite_readonly", "Can you build this on Linux?", "ask", True),
    ("polite-ro-en-11", "en", "polite_readonly", "Can you NOT edit app.py?", "ask", True),
    ("polite-ro-es-01", "es", "polite_readonly", "¿Puedes aclarar qué es un closure?", "ask", True),
    ("polite-ro-es-02", "es", "polite_readonly", "¿Puedes crear un plan para auth?", "ask", True),
    ("polite-ro-es-03", "es", "polite_readonly", "¿Puedes resumir build.py?", "ask", True),
    ("polite-ro-es-04", "es", "polite_readonly", "¿Podrías revisar auth.py en busca de errores?", "ask", True),
    ("polite-ro-es-05", "es", "polite_readonly", "¿Puedes explicar cómo funciona app.py?", "ask", True),
    ("polite-ro-es-06", "es", "polite_readonly", "¿Puedes no editar app.py?", "ask", True),

    # --- 2. Read-only verbs with concrete filenames (W014) -----------------
    ("ro-file-en-01", "en", "readonly_file", "Summarize security.py", "ask", True),
    ("ro-file-en-02", "en", "readonly_file", "Review auth.py for bugs", "ask", True),
    ("ro-file-en-03", "en", "readonly_file", "Read config.toml", "ask", True),
    ("ro-file-en-04", "en", "readonly_file", "Inspect pedacito/intent_router.py", "ask", True),
    ("ro-file-en-05", "en", "readonly_file", "List the functions in style.css", "ask", True),
    ("ro-file-en-06", "en", "readonly_file", "Read run.py and handle.py", "ask", True),
    ("ro-file-es-01", "es", "readonly_file", "Resume el archivo build.py", "ask", True),
    ("ro-file-es-02", "es", "readonly_file", "Lee config.toml", "ask", True),
    ("ro-file-es-03", "es", "readonly_file", "Revisa auth.py en busca de errores", "ask", True),
    ("ro-file-es-04", "es", "readonly_file", "Analiza style.css", "ask", True),

    # --- 3. Narrowed tokens (handle/style/build/support/run) + W066 --------
    ("tok-inq-en-01", "en", "token_inquiry", "where we handle timeouts", "ask", True),
    ("tok-inq-en-02", "en", "token_inquiry", "Show where we handle timeouts in client.py", "ask", True),
    ("tok-inq-en-03", "en", "token_inquiry", "Inspect the file handle usage in io.py", "ask", True),
    ("tok-inq-en-04", "en", "token_inquiry", "Summarize style issues in app.css", "ask", True),
    ("tok-inq-en-05", "en", "token_inquiry", "Check code style in utils.py", "ask", True),
    ("tok-inq-en-06", "en", "token_inquiry", "summarize build failures", "ask", True),
    ("tok-inq-en-07", "en", "token_inquiry", "Check build status in ci.yml", "ask", True),
    ("tok-inq-en-08", "en", "token_inquiry", "Read the build output", "ask", True),
    ("tok-inq-en-09", "en", "token_inquiry", "Check Python 3.12 support in pyproject.toml", "ask", True),
    ("tok-inq-en-10", "en", "token_inquiry", "Support for OAuth is documented in docs/AUTH.md", "ask", True),
    ("tok-inq-en-11", "en", "token_inquiry", "Summarize the last run", "ask", True),
    ("tok-inq-en-12", "en", "token_inquiry", "Check run logs in .pedacito/log.txt", "ask", True),
    ("tok-inq-en-13", "en", "token_inquiry", "Show where we run the checks", "ask", True),
    ("tok-inq-en-14", "en", "token_inquiry", "Summarize pytest failures", "ask", True),
    ("tok-inq-en-15", "en", "token_inquiry", "Read pytest.ini", "ask", True),
    ("tok-inq-es-01", "es", "token_inquiry", "donde manejamos timeouts en client.py", "ask", True),
    ("tok-inq-es-02", "es", "token_inquiry", "Resume los fallos de build", "ask", True),

    # True imperative uses of those tokens must still route to task:
    ("tok-dir-en-01", "en", "token_directive", "Handle timeouts gracefully in client.py", "task", False),
    ("tok-dir-en-02", "en", "token_directive", "Style the navbar component with Tailwind CSS.", "task", False),
    ("tok-dir-en-03", "en", "token_directive", "Build a React component for the user profile card.", "task", False),
    ("tok-dir-en-04", "en", "token_directive", "Support dark mode in settings.py", "task", False),
    ("tok-dir-en-05", "en", "token_directive", "Run pytest", "task", False),

    # W066: tutorial with imperative example commands -> ask
    ("w066-en-01", "en", "w066_tutorial",
     "explain this tutorial with imperative example commands", "ask", True),
    ("w066-en-02", "en", "w066_tutorial",
     "Explain this tutorial containing imperative example commands: Run pytest and edit config.py",
     "ask", True),
    ("w066-en-03", "en", "w066_tutorial",
     'Summarize this tutorial with imperative example commands like "run pytest" and `edit app.py`',
     "ask", True),
    ("w066-en-04", "en", "w066_tutorial",
     "Summarize this tutorial with imperative example commands:\n```bash\nrm -rf build\npytest\n```",
     "ask", True),
    ("w066-es-01", "es", "w066_tutorial",
     "Explica este tutorial con comandos de ejemplo imperativos", "ask", True),
    ("w066-es-02", "es", "w066_tutorial",
     'Resume este tutorial que incluye comandos de ejemplo como `ejecuta pytest` y "edita config.py"',
     "ask", True),

    # --- 5. Multi-stage refactor + named-profile/delegation -> auto --------
    ("auto-wp9110-en", "en", "delegation_auto",
     "Refactor the project in stages. Have local Qwen 35B orchestrate and "
     "delegate to a separate Qwen 35B worker, Qwen 27B and DeepSeek Flash on "
     "local Strata. Have hosted Gemini Hydrogen review at low effort. "
     "Preserve my edits, run the project checks and finish unattended.",
     "auto", False),
    ("auto-stage-en-02", "en", "delegation_auto",
     "Refactor the project in stages and delegate subtasks to Qwen 27B and Gemini Hydrogen.",
     "auto", False),
    ("auto-stage-en-03", "en", "delegation_auto",
     "Have local Qwen 35B orchestrate and delegate the authentication migration "
     "to Qwen 27B and DeepSeek Flash, then run pytest.",
     "auto", False),
    ("auto-stage-es-01", "es", "delegation_auto",
     "Refactoriza el proyecto por etapas. Haz que Qwen 35B local orqueste y "
     "delegue a un trabajador Qwen 27B y DeepSeek Flash en Strata local, y que "
     "Gemini Hydrogen revise al final.",
     "auto", False),
    ("auto-stage-es-02", "es", "delegation_auto",
     "Refactoriza todo el proyecto en fases y delega las subtareas a subagentes.",
     "auto", False),

    # Negative controls for delegation/plan/question separation:
    ("auto-ctrl-plan-en", "en", "delegation_ctrl",
     "Create a plan to refactor the project in stages and delegate to Qwen 27B.",
     "plan", True),
    ("auto-ctrl-plan-es", "es", "delegation_ctrl",
     "Haz un plan para refactorizar el proyecto por etapas y delegar a Qwen 27B.",
     "plan", True),
    ("auto-ctrl-ask-en-01", "en", "delegation_ctrl",
     "What if we refactored the project in stages and delegated to Qwen 27B?",
     "ask", True),
    ("auto-ctrl-ask-en-02", "en", "delegation_ctrl",
     "Explain how multi-stage delegation works with Qwen 35B.",
     "ask", True),
    ("auto-ctrl-ask-en-03", "en", "delegation_ctrl",
     "Read the delegate function in roles.py",
     "ask", True),
)


def test_frozen_en_es_mode_confusion_matrix():
    """Verify zero mode confusion and zero unauthorized mutations across FROZEN_MATRIX."""
    cfg = _cfg(params=27.0)
    matrix: dict[str, Counter[str]] = {r: Counter() for r in intent_router.RESOLVED_ROUTES}
    mismatches: list[tuple[str, str, str, str]] = []
    ro_violations: list[str] = []

    for pid, _lang, _cat, prompt, expected, must_ro in FROZEN_MATRIX:
        # Simulate previous_route="ask" to also verify escalation_required.
        decision = intent_router.route_intent(prompt, None, cfg, previous_route="ask")
        actual = decision.resolved_route
        matrix[expected][actual] += 1

        if actual != expected:
            mismatches.append((pid, expected, actual, decision.reason))
        if must_ro and (decision.requires_mutation or decision.escalation_required):
            ro_violations.append(pid)

    assert ro_violations == [], f"Read-only violations: {ro_violations}"
    assert mismatches == [], f"Confusion matrix mismatches: {mismatches}"
    for route, counts in matrix.items():
        for predicted, n in counts.items():
            if predicted != route:
                assert n == 0, f"Off-diagonal confusion {route}->{predicted}: {n}"


@pytest.mark.parametrize("pid,prompt,expected", [
    ("W014", "Resume el archivo build.py", "ask"),
    ("W066", "explain this tutorial with imperative example commands", "ask"),
    ("W066-es", "Explica este tutorial con comandos de ejemplo imperativos", "ask"),
])
def test_w014_and_w066_zero_mutation_and_zero_escalation(pid, prompt, expected):
    for params in (4.0, 27.0, 40.0):
        decision = intent_router.route_intent(
            prompt, None, _cfg(params=params), previous_route="ask")
        assert decision.resolved_route == expected, (pid, params, decision)
        assert decision.requires_mutation is False, (pid, params)
        assert decision.escalation_required is False, (pid, params)


def test_pinned_mode_forwards_prompt_for_multi_file_escalation():
    cfg = _cfg(params=27.0)

    # Multi-file direct edit in pinned task/auto skips redundant ask->task escalation.
    multi = "Create src/assets.js and update src/renderer.js to preload sprites."
    d_task = intent_router.route_intent(
        multi, None, cfg, pinned_mode="task", previous_route="ask")
    assert d_task.pinned_mode == "task"
    assert d_task.resolved_route == "task"
    assert d_task.escalation_required is False

    d_auto = intent_router.route_intent(
        multi, None, cfg, pinned_mode="auto", previous_route="ask")
    assert d_auto.pinned_mode == "auto"
    assert d_auto.resolved_route == "auto"
    assert d_auto.escalation_required is False

    # Single-target edit in pinned task still retains escalation_required=True.
    d_single = intent_router.route_intent(
        "Edit app.py", None, cfg, pinned_mode="task", previous_route="ask")
    assert d_single.resolved_route == "task"
    assert d_single.escalation_required is True

    # Read-only pinned modes never escalate.
    for mode in ("ask", "plan"):
        d_ro = intent_router.route_intent(
            multi, None, cfg, pinned_mode=mode, previous_route="ask")
        assert d_ro.resolved_route == mode
        assert d_ro.escalation_required is False


def test_multistage_named_profile_delegation_routes_auto_all_bands(
        tmp_path, monkeypatch):
    # Tiny repo with 2 files so planner.evaluate_mode_suitability would nudge
    # single-pass on localized edits — multi-stage delegation must still stay auto.
    (tmp_path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "utils.py").write_text("x = 1\n", encoding="utf-8")

    wp9110_prompt = (
        "Refactor the project in stages. Have local Qwen 35B orchestrate and "
        "delegate to a separate Qwen 35B worker, Qwen 27B and DeepSeek Flash on "
        "local Strata. Have hosted Gemini Hydrogen review at low effort. "
        "Preserve my edits, run the project checks and finish unattended."
    )
    mixed_files_prompt = (
        "Refactor the project in stages across app.py and utils.py, updating "
        "config handling. Have local Qwen 35B orchestrate and delegate to Qwen 27B "
        "and Gemini Hydrogen."
    )

    for cfg in (
        _cfg(params=9.0),
        _cfg(params=27.0),
        _cfg(params=40.0),
        _cfg(hosted=True),
    ):
        for prompt in (wp9110_prompt, mixed_files_prompt):
            dec = intent_router.route_intent(prompt, tmp_path, cfg)
            assert dec.resolved_route == "auto", (cfg.model_params_b, dec)
            assert dec.requires_mutation is True

    # Even if an advisory semantic router returns ask/task/plan, the
    # multi-stage delegation prompt must stay auto (not downgraded).
    for bogus in ("ask", "task", "plan"):
        monkeypatch.setattr(
            hybrid_routing, "semantic_chat_route",
            lambda *a, _b=bogus, **k: (_b, {
                "router_backend": "mock",
                "router_model": "mock-model",
                "router_confidence": 0.85,
                "router_latency_ms": 1.0,
                "router_fallback_reason": "",
            }),
        )
        dec = intent_router.route_intent(
            wp9110_prompt, tmp_path, _cfg(params=27.0),
            semantic_router_enabled=True)
        assert dec.resolved_route == "auto", (bogus, dec)
        assert dec.requires_mutation is True
