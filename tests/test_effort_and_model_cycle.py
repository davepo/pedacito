from __future__ import annotations

from types import SimpleNamespace

from pedacito.cli.parser import build_parser
from pedacito.llm.client import (
    EFFORT_LEVELS,
    effort_transport_fields,
    parse_model_effort,
    resolve_effective_effort,
)
from pedacito.tui.commands import CommandsMixin
from pedacito.tui.input import parse_escape_sequence


def test_parse_model_effort_preserves_model_tags_and_urls():
    cases = {
        "qwen3:8b": ("qwen3:8b", ""),
        "llama3.2:latest": ("llama3.2:latest", ""),
        "deepseek-r1:14b-q4": ("deepseek-r1:14b-q4", ""),
        "qwen3:8b:low": ("qwen3:8b", "low"),
        "claude-sonnet-4-5:high": ("claude-sonnet-4-5", "high"),
        "gemini-2.5-pro:minimal": ("gemini-2.5-pro", "minimal"),
        "deepseek-r1:off": ("deepseek-r1", "off"),
        "deepseek-r1:none": ("deepseek-r1", "off"),
        "https://example.test/model:high": ("https://example.test/model:high", ""),
    }
    for model, expected in cases.items():
        assert parse_model_effort(model) == expected
    assert EFFORT_LEVELS == ("off", "minimal", "low", "medium", "high", "max")


def test_effort_resolution_obeys_config_ceiling_and_cli_precedence():
    cfg = SimpleNamespace(reasoning_effort="minimal", max_effort_level="medium")
    assert resolve_effective_effort(cfg, inline_effort="high") == "medium"
    assert resolve_effective_effort(
        cfg, inline_effort="minimal", cli_effort="max") == "medium"
    cfg.max_effort_level = "low"
    assert resolve_effective_effort(cfg, cli_effort="max") == "low"
    assert resolve_effective_effort(cfg) == "minimal"


def test_effort_transport_fields_cover_local_anthropic_and_gemini():
    local = SimpleNamespace(base_url="http://localhost:11434/v1",
                            model="qwen3:8b", provider="")
    kwargs, top = effort_transport_fields(local, "medium")
    assert kwargs["enable_thinking"] is True
    assert kwargs["thinking_budget"] > 0

    anthropic = SimpleNamespace(base_url="https://api.anthropic.com",
                                model="claude-sonnet-4-5", provider="anthropic")
    assert effort_transport_fields(anthropic, "minimal")[1]["thinking"] == {
        "type": "enabled", "budget_tokens": 1024}

    gemini = SimpleNamespace(base_url="https://generativelanguage.googleapis.com",
                             model="gemini-2.5-pro", provider="gemini")
    assert effort_transport_fields(gemini, "max")[1]["generationConfig"][
        "thinkingConfig"]["thinkingBudget"] == 24576


def test_effort_cli_flag_on_primary_commands():
    parser = build_parser()
    argv = {
        "ask": ["ask", ".", "-t", "task"],
        "chat": ["chat", "."],
        "tui": ["tui", "."],
        "auto": ["auto", "."],
        "goal": ["goal", ".", "-c", "done"],
        "plan": ["plan", "."],
        "eval": ["eval", "."],
    }
    for command, base in argv.items():
        args = parser.parse_args([*base, "--effort", "high"])
        assert args.effort == "high"


def test_tui_profile_cycle_busy_guard_and_ctrl_p_control():
    assert parse_escape_sequence("\x10") == ("CTRL_P", 1)

    class Dummy(CommandsMixin):
        def __init__(self, busy):
            self.cfg = SimpleNamespace(profiles={"small": {}, "large": {}},
                                       active_profile="small")
            self._busy = busy
            self.messages = []
            self.switched = []

        def _append(self, text, kind):
            self.messages.append((text, kind))

        def _profiles(self, name):
            self.switched.append(name)

    blocked = Dummy(True)
    blocked._cycle_profile(+1)
    assert blocked.switched == []
    assert blocked.cfg.active_profile == "small"
    assert "Cannot switch model mid-run" in blocked.messages[-1][0]

    idle = Dummy(False)
    idle._cycle_profile(+1)
    assert idle.switched == ["large"]
