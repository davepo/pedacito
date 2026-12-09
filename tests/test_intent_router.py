"""ROUTE-01: an explicit create verb outranks a scoped read-only negation.

"Do not modify any existing file; create src/foo.js" protects what already
exists and asks for a new file, so it is a `task`. Pure read-only prompts
("Explain how X works; do not modify anything", "Review foo.py, don't edit")
must stay read-only `ask` so the safety invariant is preserved.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import intent_router  # noqa: E402

LOCAL = "http://127.0.0.1:11434/v1"


def _route(prompt: str):
    cfg = SimpleNamespace(
        model="m", base_url=LOCAL, provider="", active_tier="",
        model_params_b=0, model_active_params_b=0, model_arch="",
        context_tokens=8192, _hosted_server=False,
        semantic_router_enabled=False)
    return intent_router.route_intent(prompt, None, cfg)


@pytest.mark.parametrize("prompt", [
    "Do not modify any existing file; create src/foo.js",
    "Do not modify existing files; create tests/foo.py",
    "don't touch existing files, but add a new file at tests/bar.py",
    "Don't edit the parser; write a new file src/fast_parser.py",
    "No modifiques los archivos existentes; crea src/foo.js",
    "No modifiques ningún archivo existente; crea src/foo.js",
    "No modifiques ningun archivo existente; crea src/foo.js",
    "No modifiques ningún archivo existente; escribe un archivo nuevo",
    "No edites el parser; crea src/bar.py",
    "No cambies los archivos actuales; genera src/gen.js",
    "No toques los archivos existentes; agrega una prueba en tests/test_x.py",
    "No modifiques los ficheros existentes; añade un nuevo módulo",
    "No borres el código existente; escribe un fichero nuevo",
])
def test_explicit_create_wins_over_scoped_negation(prompt):
    decision = _route(prompt)
    assert decision.resolved_route == "task", prompt
    assert decision.requires_mutation is True, prompt


@pytest.mark.parametrize("prompt", [
    "Explain how X works; do not modify anything",
    "Review foo.py, don't edit",
    "do not change anything, just explain the config",
    "Do not modify any existing file; do not create any new files",
    "Do not create any new files; do not modify existing files",
    "Explica cómo funciona X; no modifiques nada",
    "no modifiques nada",
    "No modifiques ningún archivo existente",
    "No toques ningún archivo existente, solo explica el error",
])
def test_pure_read_only_prompts_stay_ask(prompt):
    decision = _route(prompt)
    assert decision.resolved_route == "ask", prompt
    assert decision.requires_mutation is False, prompt


@pytest.mark.parametrize("verb", [
    "crea", "crear", "escribe", "escribir", "agrega", "añade", "genera",
])
def test_spanish_create_verbs_with_concrete_target_are_task(verb):
    # A scoped read-only negation plus a Spanish create verb naming a concrete
    # target (a file path or "un archivo nuevo") is a create request, not ask.
    for target in ("src/foo.js", "un archivo nuevo"):
        decision = _route(
            f"No modifiques ningún archivo existente; {verb} {target}")
        assert decision.resolved_route == "task", (verb, target)
        assert decision.requires_mutation is True, (verb, target)
