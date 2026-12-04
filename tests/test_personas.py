"""WP-6003: declarative personas, YAML-subset parsing and strict narrowing."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import config, personas, policy, security
from pedacito.config import Config


# --------------------------------------------------------------- YAML subset --

def test_yaml_subset_parses_nested_maps_sequences_and_scalars():
    text = """
    name: reviewer
    read_only: true
    max_steps: 12
    max_cost_usd: 0.25
    allowed_tools: [read, grep, "find"]
    nested:
      one: 1
      two: false
    nodes:
      - id: plan
        kind: persona_task
      - id: build
        depends_on: [plan]
    """
    data = personas.parse_yaml_subset(text)
    assert data["name"] == "reviewer"
    assert data["read_only"] is True
    assert data["max_steps"] == 12
    assert data["max_cost_usd"] == 0.25
    assert data["allowed_tools"] == ["read", "grep", "find"]
    assert data["nested"] == {"one": 1, "two": False}
    assert data["nodes"][0] == {"id": "plan", "kind": "persona_task"}
    assert data["nodes"][1]["depends_on"] == ["plan"]


def test_yaml_subset_block_scalars_and_comments():
    text = """
    literal: |
      first line
      second # not a comment
    folded: >
      one
      two
    plain: value   # trailing comment
    """
    data = personas.parse_yaml_subset(text)
    assert data["literal"] == "first line\nsecond # not a comment\n"
    assert "one two" in data["folded"]
    assert data["plain"] == "value"


def test_yaml_subset_rejects_outside_subset_content():
    with pytest.raises(personas.YamlSubsetError):
        personas.parse_yaml_subset("key value without a colon\n")


# ------------------------------------------------------------- bundled list --

def test_bundled_personas_are_complete_and_read_only_where_expected():
    assert personas.BUNDLED_PERSONAS == (
        "planner", "builder", "reviewer", "tester", "documenter", "creator")
    for name in personas.BUNDLED_PERSONAS:
        item = personas.load_persona(name)
        assert item.source == "bundled"
        assert item.system_prompt.strip()
        assert item.description.strip()
    planner = personas.load_persona("planner")
    reviewer = personas.load_persona("reviewer")
    builder = personas.load_persona("builder")
    assert planner.read_only and reviewer.read_only
    assert planner.permission_mode == "plan"
    assert not builder.read_only
    assert "write" in builder.allowed_tools


# ------------------------------------------------------------ project/user --

def _write_persona(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def test_project_persona_is_parsed(tmp_path):
    _write_persona(
        tmp_path / ".pedacito" / "agents" / "auditor.md",
        """---
name: auditor
description: Audit one change
model_profile: big
allowed_tools: [read, grep]
denied_tools: [write, run]
permission_mode: plan
approval_policy: never
read_only: true
max_steps: 4
max_cost_usd: 0.10
---
You are the Auditor. Report findings with file:line.
""",
    )
    item = personas.load_persona("auditor", tmp_path)
    assert item.name == "auditor"
    assert item.source == "project"
    assert item.description == "Audit one change"
    assert item.model_profile == "big"
    assert item.allowed_tools == ("read", "grep")
    assert item.denied_tools == ("write", "run")
    assert item.permission_mode == "plan"
    assert item.approval_policy == "never"
    assert item.read_only is True
    assert item.max_steps == 4
    assert item.max_cost_usd == 0.10
    assert "Auditor" in item.system_prompt


def test_user_persona_is_loaded_and_project_overrides_it(tmp_path, monkeypatch):
    user_dir = tmp_path / "user"
    monkeypatch.setattr(config, "user_config_dir", lambda: user_dir)
    _write_persona(user_dir / "agents" / "custom.md",
                   "---\ndescription: from user\n---\nUSER PROMPT\n")
    assert personas.load_persona("custom", tmp_path).source == "user"
    assert personas.load_persona("custom", tmp_path).system_prompt == "USER PROMPT"

    _write_persona(tmp_path / ".pedacito" / "agents" / "custom.md",
                   "---\ndescription: from project\n---\nPROJECT PROMPT\n")
    item = personas.load_persona("custom", tmp_path)
    assert item.source == "project"
    assert item.system_prompt == "PROJECT PROMPT"


def test_list_personas_includes_bundled_user_and_project(tmp_path, monkeypatch):
    user_dir = tmp_path / "user"
    monkeypatch.setattr(config, "user_config_dir", lambda: user_dir)
    _write_persona(user_dir / "agents" / "useronly.md",
                   "---\ndescription: user only\n---\nUSER\n")
    _write_persona(tmp_path / ".pedacito" / "agents" / "projectonly.md",
                   "---\ndescription: project only\n---\nPROJECT\n")
    items = personas.list_personas(tmp_path)
    names = {item.name for item in items}
    assert set(personas.BUNDLED_PERSONAS) <= names
    assert {"useronly", "projectonly"} <= names
    sources = {item.name: item.source for item in items}
    assert sources["useronly"] == "user"
    assert sources["projectonly"] == "project"
    assert names == {item.name for item in items}


def test_malformed_personas_are_refused(tmp_path):
    path = tmp_path / ".pedacito" / "agents" / "broken.md"
    _write_persona(path, "---\nname: broken\nno closing marker\n")
    with pytest.raises(personas.PersonaError):
        personas.load_persona("broken", tmp_path)

    _write_persona(path, "---\npermission_mode: superuser\n---\nprompt\n")
    with pytest.raises(personas.PersonaError):
        personas.load_persona("broken", tmp_path)

    _write_persona(path, "---\nname: broken\n---\n\n")
    with pytest.raises(personas.PersonaError):
        personas.load_persona("broken", tmp_path)


def test_invalid_names_and_utf16_are_refused(tmp_path):
    with pytest.raises(personas.PersonaError):
        personas.load_persona("../escape", tmp_path)
    with pytest.raises(personas.PersonaError):
        personas.load_persona("", tmp_path)
    path = tmp_path / ".pedacito" / "agents" / "utf16.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe" + "prompt".encode("utf-16-le"))
    with pytest.raises(personas.PersonaError):
        personas.load_persona("utf16", tmp_path)


def test_escaping_symlink_is_ignored(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("---\nname: linked\n---\nOUTSIDE\n", encoding="utf-8")
    agents = tmp_path / ".pedacito" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    link = agents / "linked.md"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")
    # An escaping link is never read; the name is unknown and not bundled.
    with pytest.raises(personas.PersonaError):
        personas.load_persona("linked", tmp_path)
    assert "linked" not in {item.name for item in personas.list_personas(tmp_path)}


def test_contained_file_rejects_escape(tmp_path):
    agents = tmp_path / "agents"
    agents.mkdir()
    with pytest.raises(security.SecurityError):
        security.resolve_safe_path(agents, "../escape.md")
    assert personas._contained_file(agents, "../escape.md") is None


# ------------------------------------------------------ config narrowing ----

def test_persona_cannot_widen_modes_or_flags():
    cfg = Config()
    cfg.permission_mode = "ask"
    cfg.approval_policy = "ask"
    cfg.allow_write = False
    cfg.allow_shell = False
    persona = personas.AgentPersona(
        name="danger", description="", system_prompt="PROMPT", source="project",
        permission_mode="danger", approval_policy="never",
        allowed_tools=("read", "write"), denied_tools=("run",))
    out = personas.apply_persona_to_config(cfg, persona)
    assert out.permission_mode == "ask"          # danger is wider: refused
    assert out.approval_policy == "never"        # never is stricter: applied
    assert out.allow_write is False              # a persona never enables it
    assert out.allow_shell is False
    assert cfg.permission_mode == "ask"          # input config untouched
    assert getattr(cfg, "persona_system_prompt", "") == ""


def test_read_only_persona_forces_plan_and_clears_mutating_flags():
    cfg = Config()
    cfg.permission_mode = "workspace-write"
    cfg.allow_write = True
    cfg.allow_shell = True
    cfg.allow_mcp = True
    persona = personas.AgentPersona(
        name="ro", description="", system_prompt="PROMPT", source="project",
        read_only=True)
    out = personas.apply_persona_to_config(cfg, persona)
    assert out.permission_mode == "plan"
    assert out.allow_write is False
    assert out.allow_shell is False
    assert out.allow_mcp is False
    assert out.policy is not None and out.policy.mode == "plan"


def test_step_and_cost_caps_only_lower():
    cfg = Config()
    cfg.max_steps = 10
    cfg.max_cost = 1.0
    persona = personas.AgentPersona(
        name="cap", description="", system_prompt="P", source="project",
        max_steps=50, max_cost_usd=2.0)
    out = personas.apply_persona_to_config(cfg, persona)
    assert out.max_steps == 10
    assert out.max_cost == 1.0

    cfg.max_steps = 0
    cfg.max_cost = 0.0
    out = personas.apply_persona_to_config(cfg, persona)
    assert out.max_steps == 50
    assert out.max_cost == 2.0

    persona = personas.AgentPersona(
        name="cap", description="", system_prompt="P", source="project",
        max_steps=3, max_cost_usd=0.25)
    out = personas.apply_persona_to_config(cfg, persona)
    assert out.max_steps == 3
    assert out.max_cost == 0.25


def test_persona_tool_lists_intersect_with_parent_policy():
    cfg = Config()
    cfg.permission_mode = "ask"
    parent = policy.PolicyEngine(cfg, _forced_mode="ask")
    parent.allowed_tools = ("read", "write", "run")
    parent.denied_tools = ("browser",)
    cfg.policy = parent
    persona = personas.AgentPersona(
        name="narrow", description="", system_prompt="P", source="project",
        allowed_tools=("read", "write", "mcp"),
        denied_tools=("run",), max_cost_usd=0.5)
    out = personas.apply_persona_to_config(cfg, persona)
    assert out.policy.allowed_tools == ("read", "write")
    assert set(out.policy.denied_tools) == {"browser", "run"}
    assert out.policy.max_cost_usd == 0.5


# --------------------------------------------------------- policy child -----

def test_child_policy_accepts_narrowing_parameters_only():
    cfg = Config()
    cfg.permission_mode = "ask"
    parent = policy.PolicyEngine(cfg, _forced_mode="ask")
    parent.allowed_tools = ("read", "write", "run")
    parent.denied_tools = ("browser",)
    child = parent.child_policy(
        role="",
        permission_mode="danger",        # wider: refused
        approval_policy="never",         # stricter: applied
        allowed_tools=("read", "write", "mcp"),
        denied_tools=("run",),
        max_cost_usd=0.5,
    )
    assert child.mode == "ask"
    assert child.approval_policy == "never"
    assert child.allowed_tools == ("read", "write")
    assert set(child.denied_tools) == {"browser", "run"}
    assert child.max_cost_usd == 0.5

    ok = child.evaluate(policy.PolicyRequest(
        "read", "src/app.py", metadata={"tool": "read"}))
    assert ok.decision == "allow"
    blocked = child.evaluate(policy.PolicyRequest(
        "read", "src/app.py", metadata={"tool": "mcp"}))
    assert blocked.decision == "deny"
    assert blocked.matched_rule == "policy:tool_not_allowed"
    denied = child.evaluate(policy.PolicyRequest("run", "git status"))
    assert denied.decision == "deny"
    assert denied.matched_rule == "policy:tool_denied"


def test_child_policy_persona_cost_cap_denies_mutating_work():
    cfg = Config()
    cfg.permission_mode = "workspace-write"
    parent = policy.PolicyEngine(cfg, _forced_mode="workspace-write")
    child = parent.child_policy(role="", max_cost_usd=0.5)
    child.budget_ledger = SimpleNamespace(spent_cost_usd=1.0)
    decision = child.evaluate(policy.PolicyRequest("write", "src/app.py"))
    assert decision.decision == "deny"
    assert decision.matched_rule == "budget:persona_max_cost_usd"


def test_narrow_helpers_are_idempotent_and_defensive():
    assert policy.narrow_permission_mode("ask", "danger") == "ask"
    assert policy.narrow_permission_mode("danger", "plan") == "plan"
    assert policy.narrow_permission_mode("bogus", "") == "ask"
    assert policy.narrow_approval_policy("auto-safe", "never") == "never"
    assert policy.narrow_approval_policy("never", "ask") == "never"
    assert policy.narrow_approval_policy("bogus", "nonsense") == "ask"


def test_persona_to_dict_redacts_secrets():
    persona = personas.AgentPersona(
        name="x", description="api_key = 'sk-abcdefghijklmnopqrstuvwxyz'",
        system_prompt="token: ghp_" + "a" * 30, source="project")
    data = persona.to_dict()
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in data["description"]
    assert "ghp_" + "a" * 30 not in data["system_prompt"]
