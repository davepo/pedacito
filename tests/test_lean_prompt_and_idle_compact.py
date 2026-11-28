"""WP-4201A: the `lean` prompt profile and idle compaction.

Two features, both additive on `prompt_profile = "standard"` (the default, which
must stay byte-identical):

* `prompt_profile = "lean"` ships a stripped-down imperative system prompt and
  a 4-tool core -- read/write/run/done in the two-phase gather engine,
  read/edit_file/write_file/(run)/finish interleaved -- with zero skill
  catalog, zero auto-injected skills and zero web/browser/MCP/LSP boilerplate.
  The combined system prompt + 4-tool schema must stay under 1,450 estimated
  tokens (llm.estimate_tokens).

* `idle_compact_seconds` compacts an interactive conversation into one STATE
  digest while preserving the byte-identical `messages[0:2]` KV-cache prefix.
  `fold.idle_compact` returns a redacted `IdleCompactResult` (counts and prefix
  hashes only, never message text).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import fold, interleaved, prompts, tools
from pedacito.agent import Agent
from pedacito.config import Config, ConfigError
from pedacito.llm import estimate_tokens


def _lean() -> Config:
    cfg = Config()
    cfg.prompt_profile = "lean"
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    return cfg


def _conversation(pairs: int = 8) -> list[dict]:
    msgs = [{"role": "system", "content": "SYS"},
            {"role": "user", "content": "MAP+TASK"}]
    for i in range(pairs):
        msgs += [
            {"role": "assistant",
             "content": json.dumps({"action": "read", "file": "a.py",
                                    "start": i + 1, "end": i + 10})},
            {"role": "user",
             "content": f"RESULT:\na.py lines {i + 1}-{i + 10}:\n"
                        + "x" * 60 + "\n"},
        ]
    return msgs


# ---------------------------------------------------------------- constants
def test_lean_core_action_constants_match_the_contract():
    assert prompts.LEAN_CORE_ACTIONS_TWOPHASE == ("read", "write", "run",
                                                   "done")
    assert prompts.LEAN_CORE_ACTIONS_INTERLEAVED == (
        "read_file", "edit_file", "write_file", "run_command", "finish")


def test_is_lean_profile_predicate():
    assert prompts.is_lean_profile(_lean()) is True
    assert prompts.is_lean_profile(Config()) is False
    cfg = Config()
    cfg.prompt_profile = "LEAN"
    assert prompts.is_lean_profile(cfg) is True          # case-insensitive


# ------------------------------------------------------------ token budget
def test_lean_gather_prompt_and_schema_stay_under_1450_tokens():
    cfg = _lean()
    system = prompts.lean_gather_system(cfg)
    schema = tools.schema_for(cfg)
    total = estimate_tokens(system) + estimate_tokens(json.dumps(schema))
    assert total <= 1450, total
    assert system.strip()


def test_lean_interleaved_prompt_and_schema_stay_under_1450_tokens():
    cfg = _lean()
    system = prompts.lean_interleaved_system(cfg)
    schemas = interleaved.build_tool_schemas(cfg)
    total = estimate_tokens(system) + estimate_tokens(json.dumps(schemas))
    assert total <= 1450, total
    assert system.strip()


# ------------------------------------------------ the default stays unchanged
def test_standard_profile_is_not_the_lean_core():
    cfg = Config()
    assert prompts.is_lean_profile(cfg) is False
    names = tools.schema_action_names(tools.schema_for(cfg))
    assert set(names) >= {"read", "grep", "find", "outline", "done"}
    assert "skill" in names or "skill" in [
        t.name for t in tools.inspect_tools(cfg, None, "x")]
    # the interleaved default schema keeps the full core
    assert interleaved.tool_names(interleaved.build_tool_schemas(cfg)) == [
        "read", "grep", "find", "outline", "edit_file", "write_file",
        "delete_file", "run_test", "git", "diff", "finish"]


def test_standard_gather_system_is_not_the_lean_prompt():
    from pedacito.agent import GATHER_BASE, TOOL_HELP  # noqa: F401
    # The lean prompt is a strict subset of the standard system text, never the
    # other way around: the standard prompt still carries the full rule set.
    standard = prompts.gather_system(Config(), GATHER_BASE, TOOL_HELP)
    assert "skill" in standard.lower() or "Actions:" in standard
    assert len(standard) > len(prompts.lean_gather_system(_lean()))


# ------------------------------------------------------------- two-phase core
def test_lean_twophase_core_is_filtered_by_allow_write_and_shell():
    cfg = _lean()
    assert list(tools.schema_action_names(tools.schema_for(cfg))) == [
        "read", "done"]
    cfg.allow_write = True
    assert list(tools.schema_action_names(tools.schema_for(cfg))) == [
        "read", "write", "done"]
    cfg.allow_shell = True
    assert list(tools.schema_action_names(tools.schema_for(cfg))) == [
        "read", "write", "run", "done"]


def test_inspect_tools_parity_in_lean_mode():
    cfg = _lean()
    cfg.allow_write = True
    cfg.allow_shell = True
    schema_names = tools.schema_action_names(tools.schema_for(cfg))
    inspected = tools.inspect_tools(cfg, None, "anything")
    by_name = {t.name: t for t in inspected}
    assert set(by_name) == {"read", "write", "run", "done"}
    assert [n for n in schema_names if by_name[n].active] == list(schema_names)
    assert by_name["done"].active and by_name["read"].active
    assert by_name["write"].active and by_name["run"].active
    # gated off: write/run drop to config_disabled, read/done stay active
    cfg2 = _lean()
    inspected2 = tools.inspect_tools(cfg2, None, "x")
    by2 = {t.name: t for t in inspected2}
    assert set(by2) == {"read", "write", "run", "done"}
    assert by2["read"].active and by2["done"].active
    assert not by2["write"].active and by2["write"].reason == "config_disabled"
    assert not by2["run"].active and by2["run"].reason == "config_disabled"


def test_lean_gather_system_has_no_skill_catalog():
    cfg = _lean()
    cfg.allow_write = True
    cfg.allow_shell = True
    text = prompts.lean_gather_system(cfg)
    assert "skill" not in text.lower()
    assert "browser" not in text.lower() and "mcp" not in text.lower()
    assert "lsp" not in text.lower() and "web" not in text.lower()
    # and the schema never offers the skill action in lean mode
    assert "skill" not in tools.schema_action_names(tools.schema_for(cfg))


# --------------------------------------------------------- interleaved core
def test_interleaved_lean_four_tool_core():
    cfg = _lean()
    assert interleaved.tool_names(interleaved.build_tool_schemas(cfg)) == [
        "read", "edit_file", "write_file", "finish"]
    cfg.allow_shell = True
    assert interleaved.tool_names(interleaved.build_tool_schemas(cfg)) == [
        "read", "edit_file", "write_file", "run", "finish"]
    # finish stays last, and no optional tool leaks in even when configured
    cfg.allow_mcp = True
    cfg.allow_lsp = True
    cfg.enable_lsp = True
    assert interleaved.tool_names(interleaved.build_tool_schemas(cfg)) == [
        "read", "edit_file", "write_file", "run", "finish"]


# ------------------------------------------------------------ idle compact
def test_idle_compact_preserves_the_byte_identical_prefix():
    msgs = _conversation(8)
    head = [dict(m) for m in msgs[:2]]
    res = fold.idle_compact(msgs)
    assert res.compacted is True
    assert res.prefix_hash_before == res.prefix_hash_after
    assert msgs[:2] == head
    assert res.messages_after < res.messages_before
    assert res.chars_reclaimed > 0


def test_idle_compact_never_compacts_under_four_messages():
    msgs = [{"role": "system", "content": "S"},
            {"role": "user", "content": "U"},
            {"role": "assistant", "content": "{}"}]
    before = [dict(m) for m in msgs]
    res = fold.idle_compact(msgs)
    assert res.compacted is False
    assert msgs == before
    assert res.prefix_hash_before == res.prefix_hash_after


def test_idle_compact_result_is_redacted():
    msgs = _conversation(8)
    res = fold.idle_compact(msgs)
    assert isinstance(res, fold.IdleCompactResult)
    for field in ("compacted", "messages_before", "messages_after",
                  "chars_reclaimed", "prefix_hash_before", "prefix_hash_after"):
        assert hasattr(res, field)
    # none of the result carries raw message content
    blob = json.dumps(res.__dict__) if hasattr(res, "__dict__") else ""
    assert "RESULT:" not in blob


def test_idle_elapsed_trigger_with_mocked_monotonic_clock(monkeypatch):
    import pedacito.agent as agent_mod

    class Clock:
        def __init__(self):
            self.t = 0.0

        def monotonic(self):
            return self.t

        def time(self):
            return self.t

    clock = Clock()
    monkeypatch.setattr(agent_mod, "time", clock)

    cfg = Config()
    cfg.idle_compact_seconds = 10
    agent = Agent(None, None, cfg)
    agent._messages = _conversation(8)
    head = [dict(m) for m in agent._messages[:2]]

    agent.mark_activity()                       # t=0
    assert agent.idle_compact_if_due() is None  # not idle yet
    clock.t = 9
    assert agent.idle_compact_if_due() is None  # still under the threshold
    clock.t = 11
    res = agent.idle_compact_if_due()
    assert res is not None and res.compacted is True
    assert res.prefix_hash_before == res.prefix_hash_after
    assert agent._messages[:2] == head
    # the idle clock was re-stamped: a second check within the window is a no-op
    clock.t = 12
    assert agent.idle_compact_if_due() is None


def test_idle_compact_disabled_by_default():
    agent = Agent(None, None, Config())
    agent._messages = _conversation(8)
    assert agent.idle_compact_if_due() is None


# ------------------------------------------------------------------- config
def test_prompt_profile_and_idle_compact_seconds_defaults():
    cfg = Config()
    assert cfg.prompt_profile == "standard"
    assert cfg.idle_compact_seconds == 0


def test_config_validates_prompt_profile_enum():
    assert config_mod._coerce("prompt_profile", "lean") == "lean"
    assert config_mod._coerce("prompt_profile", "STANDARD") == "standard"
    with pytest.raises(ConfigError):
        config_mod._coerce("prompt_profile", "bogus")


def test_config_validates_idle_compact_seconds_non_negative():
    assert config_mod._coerce("idle_compact_seconds", 30) == 30
    with pytest.raises(ConfigError):
        config_mod._coerce("idle_compact_seconds", -1)


def test_lean_profile_loads_through_the_enum_and_env():
    assert config_mod._parse_env("prompt_profile", "lean") == "lean"
    with pytest.raises(ConfigError):
        config_mod._parse_env("idle_compact_seconds", "-5")
