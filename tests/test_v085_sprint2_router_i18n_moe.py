"""WP-8524: v0.8.5 repair round 2 regressions.

BUG-001 -- Spanish polish/optimise verbs ("mejora", "ajusta", "estiliza",
           "rediseña", "optimiza", "pule", ...) are mutation verbs, so
           "Mejora el estilo CSS y la animación del sonar en el canvas"
           routes to a single-pass ``task``. Read-only Spanish questions
           ("¿Cómo mejorar el estilo CSS?", "Explica cómo funciona el sonar")
           stay safely ``ask`` with zero read-only violations.
BUG-011 -- a non-question prompt that opens with an explicit multi-file edit
           command ("Create src/assets.js and update src/renderer.js ...") is
           already fully specified; it routes to ``task`` without an
           unnecessary ask -> task mode-escalation prompt.
BUG-018 -- double-encoded UTF-8 mojibake is repaired across all seven locale
           files (spanish accents, French/German/Portuguese umlauts and the
           Japanese/Chinese translations).
MoE auto-fit -- a 30.7 GB local-MoE model on 24 GB VRAM keeps the configured
           window (partial RAM offload) with an accurate note, and preserves
           the raised local-MoE answer/build/map budgets. Dense models keep
           the existing "leaves no room" diagnosis.

Hermetic except for an optional live ``model2vec`` assertion that is skipped
when the extra is not installed (and pinned offline so it never downloads).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import intent_router  # noqa: E402
from pedacito import semantic_router as sem_router  # noqa: E402
from pedacito.config import Config  # noqa: E402

LOCAL = "http://127.0.0.1:11434/v1"
LOCALES = Path(__file__).resolve().parents[1] / "pedacito" / "locales"


def _route(prompt: str, *, semantic: bool = False, previous: str = ""):
    cfg = SimpleNamespace(
        model="m", base_url=LOCAL, provider="", active_tier="",
        model_params_b=0, model_active_params_b=0, model_arch="",
        context_tokens=8192, _hosted_server=False,
        semantic_router_enabled=semantic)
    return intent_router.route_intent(
        prompt, None, cfg, previous_route=previous,
        semantic_router_enabled=semantic)


# --------------------------------------------------------------------------- #
# BUG-001: Spanish polish/optimise verbs route to task; questions stay ask.
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("prompt", [
    "Mejora el estilo CSS y la animación del sonar en el canvas",
    "Mejora el estilo CSS y la animación del canvas",
    "Ajusta el diseño CSS de la interfaz",
    "Optimiza la animación en el canvas",
    "Estiliza la barra de navegación con Tailwind CSS",
    "Rediseña el layout de la landing en varios componentes",
])
def test_spanish_polish_verbs_heuristic_task(prompt):
    decision = _route(prompt)
    assert decision.resolved_route == "task", prompt
    assert decision.requires_mutation is True, prompt


@pytest.mark.parametrize("prompt", [
    "¿Cómo mejorar el estilo CSS?",
    "Explica cómo funciona el sonar",
    "¿Cómo funciona la animación del canvas?",
])
def test_spanish_read_only_questions_stay_ask(prompt):
    decision = _route(prompt)
    assert decision.resolved_route == "ask", prompt
    assert decision.requires_mutation is False, prompt


@pytest.mark.skipif(not sem_router.router_available(),
                    reason="model2vec/numpy not installed")
def test_spanish_polish_verbs_task_with_live_semantic_router(monkeypatch):
    # Never let a missing local cache turn this test into a download.
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    decision = _route(
        "Mejora el estilo CSS y la animación del sonar en el canvas",
        semantic=True)
    assert decision.resolved_route == "task"
    assert decision.requires_mutation is True
    # The advisory router may fall back to the heuristic when the model is not
    # cached, but the safe resolved route must be the same either way.
    assert decision.router_backend in ("model2vec", "heuristic")


# --------------------------------------------------------------------------- #
# BUG-011: explicit multi-file commands do not trigger mode escalation.
# --------------------------------------------------------------------------- #

LONG_MULTI_FILE = (
    "Create src/assets.js and update src/renderer.js to preload the four PNG "
    "sprites (run, jump, idle, fall) before the first frame so the canvas game "
    "never shows an empty texture.")


def test_explicit_multi_file_command_routes_task_without_escalation():
    decision = _route(LONG_MULTI_FILE, previous="ask")
    assert decision.resolved_route == "task"
    assert decision.requires_mutation is True
    assert decision.escalation_required is False


@pytest.mark.parametrize("prompt", [
    "Explain src/assets.js",
    "How does src/renderer.js preload the sprites?",
    "¿Cómo funciona el precargador de sprites?",
])
def test_read_only_file_questions_stay_ask(prompt):
    decision = _route(prompt, previous="ask")
    assert decision.resolved_route == "ask", prompt
    assert decision.requires_mutation is False, prompt


def test_single_target_edit_still_requires_escalation():
    # The multi-file exemption is deliberately narrow: a bare single-file edit
    # after a read-only turn still goes through PolicyEngine escalation.
    decision = _route("Edit app.py", previous="ask")
    assert decision.resolved_route == "task"
    assert decision.escalation_required is True


# --------------------------------------------------------------------------- #
# BUG-018: no double-encoded UTF-8 mojibake in any shipped locale.
# --------------------------------------------------------------------------- #

def _mojibake_bytes(value: str) -> bytes:
    out = bytearray()
    for ch in value:
        try:
            out += ch.encode("cp1252")
        except UnicodeEncodeError:
            if ord(ch) > 0xFF:
                raise
            out.append(ord(ch))
    return bytes(out)


def _repair(value: str) -> str:
    """Best-effort reverse of one round of UTF-8 -> single-byte decoding."""
    for encoding in ("cp1252", "latin-1"):
        try:
            fixed = value.encode(encoding).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        if fixed != value:
            return fixed
    # Some values mix already-correct characters ("…") with mojibake runs;
    # repair each maximal run that reconstructs to valid UTF-8.
    out: list[str] = []
    i, size = 0, len(value)
    while i < size:
        best = None
        for j in range(min(size, i + 8), i, -1):
            chunk = value[i:j]
            if all(ord(ch) < 128 for ch in chunk):
                continue
            try:
                fixed = _mojibake_bytes(chunk).decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
            if fixed != chunk and any(ord(ch) > 127 for ch in fixed):
                best = (j, fixed)
                break
        if best:
            out.append(best[1])
            i = best[0]
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def _locale_files() -> list[Path]:
    files = sorted(LOCALES.glob("*.json"))
    assert len(files) == 7, files
    return files


def test_all_locales_have_no_double_encoded_utf8():
    for path in _locale_files():
        values = json.loads(path.read_text(encoding="utf-8"))
        assert len(values) >= 1651, path
        for key, value in values.items():
            assert isinstance(value, str), (path.name, key)
            assert _repair(value) == value, (
                f"{path.name}:{key} still double-encoded: {value!r}")


def test_spanish_locale_mojibake_is_repaired():
    es = json.loads((LOCALES / "es.json").read_text(encoding="utf-8"))
    assert "últimos" in es["tui.checkpoints.summary"]
    assert "sesión" in es["tui.tree.markdown_header"]
    assert "más" in es["tui.tree.markdown_header"]
    assert "más" in es["tui.tree.markdown_more"]
    assert "También" in es["settings.high_contrast_hint"]


def test_all_locales_share_keys_and_placeholders():
    locale_values = {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in _locale_files()
    }
    base = locale_values["en"]
    placeholder = re.compile(r"\{[A-Za-z0-9_]+\}")
    for name, values in locale_values.items():
        assert set(values) == set(base), name
        for key in base:
            assert (set(placeholder.findall(values[key]))
                    == set(placeholder.findall(base[key]))), (name, key)


# --------------------------------------------------------------------------- #
# MoE auto-fit diagnostic polish.
# --------------------------------------------------------------------------- #

def _auto_fit_cfg(model: str, tier: str) -> Config:
    cfg = Config()
    cfg.base_url = LOCAL
    cfg.model = model
    cfg.vram_gb = 24
    cfg.sources = {}
    cfg.auto_detect_context = False
    cfg.active_tier = tier
    cfg.model_size_bytes = int(30.7 * 1024 ** 3)
    cfg.context_tokens = 131_072
    cfg.max_tokens_answer = 24_000
    cfg.max_tokens_build = 32_000
    cfg.flat_map_token_budget = 12_000
    return cfg


def test_moe_auto_fit_keeps_window_with_partial_offload_note():
    cfg = _auto_fit_cfg("m", "local-moe")
    notes = config_mod.auto_fit(
        cfg, verbose=False, _probe=False, _quiet=True)

    assert any("MoE exceeds" in note and "partial RAM offload" in note
               for note in notes), notes
    assert not any("leaves no room" in note for note in notes), notes
    assert "partial RAM offload" in " ".join(notes)
    assert "131,072 tokens" in " ".join(notes)

    # The functional behaviour is unchanged: keep the window and the raised
    # local-MoE budgets (fast partial RAM offload).
    assert cfg.context_tokens == 131_072
    assert cfg.max_tokens_answer == 24_000
    assert cfg.max_tokens_build == 32_000
    assert cfg.flat_map_token_budget >= 12_000


def test_dense_auto_fit_keeps_existing_no_room_note():
    cfg = _auto_fit_cfg("dense-30b", "")
    notes = config_mod.auto_fit(
        cfg, verbose=False, _probe=False, _quiet=True)

    assert any("leaves no room after the 0.5 GB system reserve" in note
               for note in notes), notes
    assert not any("partial RAM offload" in note for note in notes), notes
    assert cfg.context_tokens == 131_072
