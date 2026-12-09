"""F-08 / F-13 regression: thinking registry vs model-card consistency.

F-08: two calibrated cards with identical ``thinking_verified=False`` and
``"no reasoning observed during probe"`` produced *different* UI/TUI controls.
``Qwen3.5-4B`` matched the family DB by name (``qwen3.5`` -> toggle) while
``Qwopus3.5-9B`` / ``DaisyRose-27B`` fell through to ``none``, because the
unverified card was skipped and Layer 3 name guessing took over. The rule now
is: a calibrated card with a valid ``thinking_mode`` and
``supported_thinking_levels`` is *preserved* (``source="card_unverified"``,
``verified=False``) even when the live probe saw no separate reasoning
channel; only a card that itself recorded ``none`` / empty levels resolves to
``none``. Name guessing never contradicts the card's recorded verdict, and
the toggle/levels controls stay usable (Cycle 2 B1).

F-13: ``pdc config --profile NAME --resolved`` printed only token budgets. It
now also shows the resolved thinking fields (``thinking_level``,
``max_thinking_level``, ``thinking_mode``, ``supported_thinking_levels``,
``source``, ``verified``).

These tests are deterministic: no model calls, no network, no timing.
"""

from __future__ import annotations

from pedacito import thinking


def _negative_probe_card(**overrides):
    """A calibrated card whose live A/B probe saw no reasoning output."""
    card = {
        "thinking_verified": False,
        "thinking_mode": "toggle",
        "supported_thinking_levels": ["off", "on"],
        "thinking_default": "on",
        "thinking_wire_mechanism": "chat_template_kwargs",
        "thinking_ui_hint": "no reasoning observed during probe",
    }
    card.update(overrides)
    return card


def _verified_card(**overrides):
    card = {
        "thinking_verified": True,
        "thinking_mode": "levels",
        "supported_thinking_levels": ["off", "low", "medium", "high", "xhigh"],
        "thinking_default": "medium",
        "thinking_wire_mechanism": "anthropic_thinking",
        "thinking_ui_hint": "",
    }
    card.update(overrides)
    return card


# ------------------------------------------------------------------------- #
# F-08 / B1: a calibrated negative-probe card preserves its toggle/levels
# ------------------------------------------------------------------------- #

def test_negative_probe_cards_resolve_consistently_to_toggle():
    # The three model names that used to disagree now agree: the card's
    # recorded toggle spec is preserved even though the live probe saw no
    # separate reasoning channel (verified=False -> source="card_unverified").
    for model_id in ("Qwen3.5-4B", "Qwopus3.5-9B", "DaisyRose-27B"):
        spec = thinking.resolve_thinking_spec(model_id, model_card=_negative_probe_card())
        assert spec.mode == "toggle", model_id
        assert spec.levels == ("off", "on"), model_id
        assert spec.source == "card_unverified", model_id
        assert spec.verified is False, model_id
        assert "no reasoning observed" in spec.ui_hint, model_id
        assert spec.supports_thinking is True, model_id


def test_negative_probe_preserves_recorded_spec_over_the_family_guess():
    # Without the card, Qwen3.5-4B is guessed toggle by name...
    bare = thinking.resolve_thinking_spec("Qwen3.5-4B")
    assert bare.source == "family_db" and bare.mode == "toggle"
    # ...and the calibrated negative probe must not collapse that recorded
    # toggle spec to none.
    probed = thinking.resolve_thinking_spec(
        "Qwen3.5-4B", model_card=_negative_probe_card())
    assert probed.source == "card_unverified"
    assert probed.mode == "toggle"
    assert probed.supports_thinking is True


def test_negative_probe_card_beats_server_metadata():
    meta = {"mode": "toggle", "levels": ["off", "on"], "default": "on",
            "wire_hint": "ollama_think"}
    spec = thinking.resolve_thinking_spec(
        "qwen3-8b", server_metadata=meta,
        model_card=_negative_probe_card())
    assert spec.source == "card_unverified"
    assert spec.mode == "toggle"
    assert spec.levels == ("off", "on")


def test_unverified_card_without_a_negative_hint_still_falls_through():
    # A card that is merely unverified (no "no reasoning observed" verdict) must
    # NOT short-circuit: it keeps the pre-existing Layer 3 behaviour.
    spec = thinking.resolve_thinking_spec(
        "qwen3-8b", model_card=_verified_card(thinking_verified=False))
    assert spec.source == "family_db"
    assert spec.mode == "toggle"


def test_verified_card_still_takes_layer1_precedence():
    meta = {"mode": "toggle", "levels": ["off", "on"], "default": "on",
            "wire_hint": "ollama_think"}
    spec = thinking.resolve_thinking_spec(
        "qwen3-8b", server_metadata=meta, model_card=_verified_card())
    assert spec.source == "model_card"
    assert spec.mode == "levels"
    assert spec.verified is True


def test_uncalibrated_models_still_use_layers_2_and_3():
    # Layer 2: live server metadata still beats the family DB.
    meta = {"mode": "toggle", "levels": ["off", "on"], "default": "on",
            "wire_hint": "ollama_think"}
    spec = thinking.resolve_thinking_spec("qwen3-8b", server_metadata=meta)
    assert spec.source == "server_metadata" and spec.mode == "toggle"
    # Layer 3: family DB and the conservative fallback are unchanged.
    assert thinking.resolve_thinking_spec("qwen3-8b").source == "family_db"
    assert thinking.resolve_thinking_spec("totally-unknown-model").source \
        == "fallback"


# ------------------------------------------------------------------------- #
# F-13: `config --profile NAME --resolved` shows the thinking fields
# ------------------------------------------------------------------------- #

def test_config_resolved_outputs_thinking_fields(tmp_path, capsys):
    from pedacito import cli
    cfgfile = tmp_path / "c.toml"
    cfgfile.write_text(
        'vram_gb = 8\nauto_detect_context = false\n'
        '[profiles.p]\nbase_url = "http://localhost:1234/v1"\n'
        'model = "qwen3-8b"\nthinking_level = "on"\n'
        'max_thinking_level = "high"\n',
        encoding="utf-8")
    rc = cli.main(["config", "--config", str(cfgfile), "--profile", "p",
                   "--resolved", "--root", str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    for field in ("thinking_level", "max_thinking_level",
                  "supported_thinking_levels", "thinking_mode",
                  "source", "verified"):
        assert field in out, field
    # qwen3-8b resolves to a toggle spec with off/on.
    assert "toggle" in out
    assert "off, on" in out
