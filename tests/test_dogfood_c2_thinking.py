"""B1 regression tests for the v0.8.6 Cycle 2 dogfood fix (calibrated thinking).

Deterministic, offline coverage for Repair Work Package R-201:

* B1 -- a calibrated card with a valid ``thinking_mode`` and
  ``supported_thinking_levels`` (e.g. ``toggle`` / ``["off", "on"]``) must be
  *preserved* even when ``thinking_verified=False`` and the hint is "no
  reasoning observed during probe": Lemonade answers reasoning in-band and
  emits no separate ``reasoning_content`` block, so the probe's negative result
  does not mean the model cannot think. Collapsing it to ``mode="none"`` broke
  the v0.8.6 thinking dropdown and ``/think`` for Qwen3.5-family models.
  Only a card that itself recorded ``thinking_mode="none"`` / empty levels
  resolves to ``none``.

* ``Qwopus3.5-9B-Coder`` (a Qwen3.5-family rebrand) must resolve to ``toggle``
  (``off``, ``on``) from the Layer 3 family DB even before calibration.

No network, no model calls, no timing.
"""

from __future__ import annotations

from pedacito import thinking


def _unverified_card(mode="toggle", levels=("off", "on"), **overrides):
    """A calibrated card whose live A/B probe saw no separate reasoning block."""
    card = {
        "thinking_verified": False,
        "thinking_mode": mode,
        "supported_thinking_levels": list(levels),
        "thinking_default": (
            "on" if mode == "toggle" else ("medium" if levels else "none")
        ),
        "thinking_wire_mechanism": "chat_template_kwargs",
        "thinking_ui_hint": "no reasoning observed during probe",
    }
    card.update(overrides)
    return card


# ------------------------------------------------------------------------- #
# B1: a calibrated card preserves its recorded mode/levels when unverified
# ------------------------------------------------------------------------- #

def test_toggle_card_preserved_across_sibling_names():
    # Qwen3.5-4B, Qwopus3.5-9B and DaisyRose-27B carry identical card fields and
    # must resolve identically: the recorded toggle spec survives the probe's
    # "no reasoning observed" verdict (verified=False -> source=card_unverified).
    for model_id in ("Qwen3.5-4B", "Qwopus3.5-9B", "DaisyRose-27B"):
        spec = thinking.resolve_thinking_spec(model_id, model_card=_unverified_card())
        assert spec.mode == "toggle", model_id
        assert spec.levels == ("off", "on"), model_id
        assert spec.default == "on", model_id
        assert spec.wire_hint == "chat_template_kwargs", model_id
        assert spec.source == "card_unverified", model_id
        assert spec.verified is False, model_id
        assert "no reasoning observed" in spec.ui_hint, model_id
        assert spec.supports_thinking is True, model_id


def test_levels_card_preserved():
    card = _unverified_card(
        "levels", ("off", "low", "medium", "high", "xhigh"),
        thinking_default="medium",
        thinking_wire_mechanism="anthropic_thinking")
    spec = thinking.resolve_thinking_spec("gemini-2.5-pro", model_card=card)
    assert spec.mode == "levels"
    assert spec.levels == ("off", "low", "medium", "high", "xhigh")
    assert spec.wire_hint == "anthropic_thinking"
    assert spec.source == "card_unverified"
    assert spec.verified is False
    assert spec.supports_thinking is True


def test_always_on_levels_card_preserved():
    card = _unverified_card(
        "always_on_levels", ("low", "medium", "high"),
        thinking_default="medium",
        thinking_wire_mechanism="reasoning_effort")
    spec = thinking.resolve_thinking_spec("gpt-oss-120b", model_card=card)
    assert spec.mode == "always_on_levels"
    assert spec.levels == ("low", "medium", "high")
    assert spec.wire_hint == "reasoning_effort"
    assert spec.source == "card_unverified"
    assert spec.supports_off is False


def test_card_recording_none_still_resolves_to_none():
    # The only way a calibrated card resolves to `none` is when it recorded
    # `thinking_mode="none"` (or empty supported levels) itself.
    spec = thinking.resolve_thinking_spec(
        "qwen3-8b", model_card=_unverified_card("none", ()))
    assert spec.mode == "none"
    assert spec.levels == ()
    assert spec.source == "card_unverified"
    assert spec.supports_thinking is False


def test_card_with_empty_levels_still_resolves_to_none():
    spec = thinking.resolve_thinking_spec(
        "qwen3-8b", model_card=_unverified_card("toggle", ()))
    assert spec.mode == "none"
    assert spec.levels == ()
    assert spec.source == "card_unverified"


def test_verified_card_still_wins_as_model_card():
    card = _unverified_card(thinking_verified=True)
    spec = thinking.resolve_thinking_spec("qwen3-8b", model_card=card)
    assert spec.source == "model_card"
    assert spec.verified is True
    assert spec.mode == "toggle"


def test_merely_unverified_card_without_hint_still_falls_through():
    # A card that is unverified but never recorded a negative-probe hint is not
    # a calibration verdict; Layer 3 name guessing still applies.
    card = _unverified_card(thinking_ui_hint="")
    spec = thinking.resolve_thinking_spec("qwen3-8b", model_card=card)
    assert spec.source == "family_db"
    assert spec.mode == "toggle"


# ------------------------------------------------------------------------- #
# family DB: Qwopus (Qwen3.5 rebrand) resolves to toggle before calibration
# ------------------------------------------------------------------------- #

def test_qwopus_family_resolves_to_toggle_before_calibration():
    for model_id in ("Qwopus3.5-9B-Coder", "Qwopus3.5-9B", "Qwopus3-8B",
                     "qwopus3_5-9b-coder"):
        spec = thinking.resolve_thinking_spec(model_id)
        assert spec.source == "family_db", model_id
        assert spec.mode == "toggle", model_id
        assert spec.levels == ("off", "on"), model_id
        assert spec.wire_hint == "chat_template_kwargs", model_id
        assert spec.supports_thinking is True, model_id


def test_qwopus_family_matches_other_qwen35_aliases():
    # Qwopus and the plain qwen3.5 spellings resolve identically pre-calibration.
    qwopus = thinking.resolve_thinking_spec("Qwopus3.5-9B-Coder")
    qwen = thinking.resolve_thinking_spec("Qwen3.5-9B")
    assert qwopus.mode == qwen.mode == "toggle"
    assert qwopus.levels == qwen.levels == ("off", "on")
    assert qwopus.wire_hint == qwen.wire_hint
