"""WP-91104 Plan 01A Slice 1C: coordinator delegation, prompt-cache prefix
stability, hosted-import pricing, strict_cost_budget separation, explicit
timeouts + Resume, and 7-locale parity.

Covers the plan Scope 1-5 contract:

1. Tailored per-slice delegation: hosted/frontier coordinators never receive
   the synthetic Turn-0 ``approved_roster_1`` injection (0 collisions) and the
   task schema asks them to author tailored per-slice briefs; the constrained
   local 4B/9B explicit-roster guard (R4-NEW-01 / R4-NEW-09) still executes;
   ``qwen4-35b-a3b-high`` resolves cleanly to ``qwen4-35b-a3b`` and never
   drifts to ``qwen3.8-flash`` or another model id.
2. Malformed XML tool-call recovery: leaked ``</arg_value><arg_key>`` pairs
   and ``file" string="true">`` attribute glitches recover to valid key/value
   arguments or produce a crisp structured retryable parse hint -- never a
   ``max_no_progress_steps`` spiral.
3. >=95% byte-identical static prefix stability across turns 1..N for both
   coordinator and subagent loops (deterministic loopback; 100% here).
4. Freshly imported hosted profile pricing/cache auto-population: 0
   ``unknown_pricing`` and 0 ``storage:unknown`` under ``strict_cost_budget =
   true`` for DeepSeek, OpenRouter/GLM and Alibaba DashScope/Qwen imports;
   implicit vs explicit cache modes with $0 DashScope storage.
5. ``strict_cost_budget`` default separation: general default false, explicit
   enable true, and the bundled builder persona/instance true + ``max_cost``
   5.0.
6. Explicit timeout + Resume: ``progress_timeout`` / ``max_task_seconds``
   surface human-readable copy ("Timed out after Xs waiting on model" /
   "Reached max_task_seconds", never opaque "cancelled"), hosted reasoning
   profiles default to ``progress_timeout >= 300s``, and resume metadata +
   one-click Resume exist across CLI/TUI/GUI surfaces (explicit-action only).
7. Locale parity: all 7 catalogs carry the new timeout/resume/conflict/
   delegation keys with identical placeholders.

Every test is offline and deterministic; no model calls, no network.
"""
from __future__ import annotations

import copy as _copy
import json
import re
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import delegation_plan as dp
from pedacito import i18n
from pedacito import index as index_mod
from pedacito import interleaved
from pedacito import prompts
from pedacito import subagent_patchback as patchback_mod
from pedacito.agent import Agent
from pedacito.config import Config
from pedacito.config import profile_alias as alias_mod
from pedacito.llm import CancelledError
from pedacito.loop import types as loop_types
from pedacito.personas import roles as roles_mod
from pedacito.tools import execution as execution_mod
from pedacito.tools import schema as schema_mod

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
STATIC = ROOT / "pedacito" / "gui" / "static"

UI_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

# The eight WP-91104 copy keys and their exact English contract values.
NEW_LOCALE_KEYS = {
    "timeout.progress": "Timed out after {seconds}s waiting on model",
    "timeout.max_task_seconds": "Reached max_task_seconds ({seconds}s)",
    "resume.action": "Resume",
    "resume.label": "Resume last run",
    "resume.hint": "Continue from the last checkpoint",
    "conflict.preview_title": "Conflict preview before merge",
    "conflict.preview_body": "{files} files conflict; review the diff "
                             "before merging",
    "delegation.brief_label": "Per-slice brief",
}

_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")

# Hosted vendor endpoints/models with verified signed-catalog rows.
HOSTED_IMPORTS = (
    ("https://api.deepseek.com/v1", "deepseek-chat", "deepseek"),
    ("https://api.deepseek.com/v1", "deepseek-reasoner", "deepseek"),
    ("https://openrouter.ai/api/v1", "z-ai/glm-5.3-flash", "openrouter"),
    ("https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
     "qwen4-35b-a3b", "alibaba"),
)


# ----------------------------------------------------------------- helpers
def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _cfg(**attrs) -> Config:
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    for key, value in attrs.items():
        setattr(cfg, key, value)
    return cfg


def _local_small_cfg(pack: str, model: str) -> Config:
    """A constrained local 4B/9B coordinator with two local worker profiles
    (the R4-NEW-01/R4-NEW-09 shape from tests/test_wp9207a_loop_eval_evolve)."""
    cfg = _cfg(prompt_pack=pack, active_profile="w4b",
               base_url="http://127.0.0.1:8080/v1", model=model,
               allow_subagents=True, allow_write=True, allow_shell=True)
    cfg.profiles = {
        "w4b": {"model": "Qwen3.5-4B", "base_url": "http://127.0.0.1:8080/v1",
                "provider": "openai", "server": "strata"},
        "w9b": {"model": "Qwen3.5-9B", "base_url": "http://127.0.0.1:8080/v1",
                "provider": "openai", "server": "strata"},
    }
    return cfg


def _hosted_cfg(model: str = "deepseek-flash",
                base_url: str = "https://api.deepseek.com/v1",
                provider: str = "deepseek") -> Config:
    """A hosted/frontier coordinator with credentialed worker profiles."""
    cfg = _cfg(model=model, base_url=base_url, provider=provider,
               tier="hosted", active_tier="hosted", active_profile="ds",
               api_key="sk-wp91104-test-0000000000",
               allow_subagents=True, allow_write=True)
    cfg.profiles = {
        "ds": {"model": model, "base_url": base_url,
               "provider": provider, "api_key": "sk-wp91104-test-0000000000"},
        "glm": {"model": "z-ai/glm-5.3-flash",
                "base_url": "https://openrouter.ai/api/v1",
                "provider": "openrouter",
                "api_key": "sk-wp91104-glm-0000000000"},
    }
    return cfg


def _approved_plan(cfg: Config, parent: str = "ds", worker: str = "glm"):
    return dp.build_delegation_plan(
        cfg, "Fix a.py", parent_ref=parent,
        workers=[{"profile": worker, "role": "general",
                  "brief": "fix a.py", "evidence_scope": ["a.py"]}],
        available_profiles={name: True for name in cfg.profiles})


class ScriptedTools:
    """A native `chat_tools` model double; records every request."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests: list[tuple[list, list]] = []

    def chat_tools(self, messages, tools, max_tokens, **kw):
        self.requests.append((_copy.deepcopy(messages), _copy.deepcopy(tools)))
        n = len(self.requests) - 1
        step = self.steps[n] if n < len(self.steps) \
            else [("finish", {"summary": "script exhausted"})]
        return {"content": "", "usage": {"completion_tokens": 20},
                "tool_calls": [
                    {"id": f"call_{n}_{i}", "type": "function",
                     "function": {"name": name,
                                  "arguments": args if isinstance(args, str)
                                  else json.dumps(args)}}
                    for i, (name, args) in enumerate(step)]}


class ProseClient:
    """A model double that leaks dirty prose instead of tool calls."""

    def __init__(self, contents):
        self.contents = list(contents)
        self.requests: list[list] = []

    def chat_tools(self, messages, tools, max_tokens, **kw):
        self.requests.append(_copy.deepcopy(messages))
        n = len(self.requests) - 1
        text = self.contents[n] if n < len(self.contents) else self.contents[-1]
        return {"content": text, "usage": {"completion_tokens": 20},
                "tool_calls": []}


class TimeoutClient:
    """A model double whose call aborts with a progress_timeout stall."""

    def __init__(self, message):
        self.message = message
        self.calls = 0

    def chat_tools(self, messages, tools, max_tokens, **kw):
        self.calls += 1
        raise CancelledError(self.message)


def _run(tmp_path: Path, cfg: Config, steps, task: str = "Fix a.py",
         apply: bool = False, files=None):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in (files or {"a.py": "VALUE = 1\n"}).items():
        _write(root, rel, text)
    cfg._root = str(root)
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    client = ScriptedTools(steps)
    result = interleaved.run_interleaved(Agent(idx, client, cfg), task,
                                        apply=apply)
    return root, client, result


def _load_config_text(text: str) -> Config:
    from pedacito import config as config_mod
    tmp = Path(tempfile.mkdtemp())
    path = tmp / "overlay.toml"
    path.write_text(text, encoding="utf-8")
    return config_mod.load(explicit=path, use_env=False,
                           require_hardware=False)


def _catalog(code: str) -> dict:
    data = json.loads((LOCALES / f"{code}.json").read_bytes().decode("utf-8"))
    assert isinstance(data, dict), code
    return data


# ============================================================================
# 1. Tailored per-slice delegation (retire rigid Turn-0 approved_roster_1)
# ============================================================================

def test_hosted_coordinator_zero_turn0_roster_collisions(tmp_path):
    """A hosted/frontier coordinator with an attached approved plan receives
    NO synthetic Turn-0 `approved_roster_1` injection: it authors tailored
    per-slice `task(role=..., profile=...)` calls itself."""
    from pedacito.tools import schema as sm
    cfg = _hosted_cfg()
    plan = _approved_plan(cfg)
    assert plan.valid, plan.issues
    cfg._delegation_plan = plan
    cfg._delegation_plan_executed = False

    dispatched: list[dict] = []

    def fake_dispatch(index, config, client, step, **kw):
        dispatched.append(dict(step))
        return "SUBAGENT RESULT (role=general): fixed a.py"

    original = execution_mod.tool_task_dispatch
    execution_mod.tool_task_dispatch = fake_dispatch
    try:
        root, client, result = _run(
            tmp_path, cfg, [[("finish", {"summary": "done"})]])
    finally:
        execution_mod.tool_task_dispatch = original

    assert result.stop_reason == "finish", result.error
    transcript = json.dumps(result.transcript, default=str)
    assert "approved_roster_1" not in transcript, \
        "hosted coordinator got a synthetic Turn-0 roster call"
    assert dispatched == [], "hosted coordinator auto-dispatched a roster"
    first_messages = client.requests[0][0]
    assert not any(m.get("role") == "assistant" for m in first_messages), \
        "hosted first request carries a synthetic assistant Turn-0"
    # The gate itself is scoped off for every hosted vendor endpoint.
    assert sm.approved_roster_auto_dispatch(cfg) is False
    assert sm.approved_delegation_step(cfg) is None


def test_roster_auto_dispatch_scoped_to_local_small_tiers():
    """`approved_roster_auto_dispatch` is True only for constrained local
    small tiers; hosted/frontier, mid tiers and subagents never auto-inject."""
    from pedacito.tools import schema as sm
    assert sm.approved_roster_auto_dispatch(_local_small_cfg("tiny",
                                                              "Qwen3.5-4B"))
    assert sm.approved_roster_auto_dispatch(_local_small_cfg("small",
                                                             "Qwen3.5-9B"))
    for model, base, provider in (
            ("deepseek-flash", "https://api.deepseek.com/v1", "deepseek"),
            ("z-ai/glm-5.3-flash", "https://openrouter.ai/api/v1",
             "openrouter"),
            ("qwen4-35b-a3b",
             "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
             "alibaba")):
        cfg = _cfg(model=model, base_url=base, provider=provider,
                   tier="hosted", active_tier="hosted",
                   prompt_pack="tiny")
        assert sm.approved_roster_auto_dispatch(cfg) is False, (model, base)
        # Even with an attached plan the hosted step stays None.
        assert sm.approved_delegation_step(cfg) is None
    # A subagent/child never auto-dispatches a roster, however small the tier.
    child = _local_small_cfg("tiny", "Qwen3.5-4B")
    child._subagent_role = "general"
    assert sm.approved_roster_auto_dispatch(child) is False
    child2 = _local_small_cfg("tiny", "Qwen3.5-4B")
    child2._depth = 1
    assert sm.approved_roster_auto_dispatch(child2) is False
    # No plan attached -> no synthetic step anywhere.
    plain = _local_small_cfg("tiny", "Qwen3.5-4B")
    assert sm.approved_delegation_step(plain) is None


def test_local_4b_explicit_roster_guard_executes_once(tmp_path, monkeypatch):
    """R4-NEW-01 regression: the constrained local 4B guard still executes an
    explicitly approved roster exactly once (no duplicate on later runs)."""
    cfg = _local_small_cfg("tiny", "Qwen3.5-4B")
    plan = dp.build_delegation_plan(
        cfg, "Fix a.py", parent_ref="w4b",
        workers=[{"profile": "w9b", "role": "general",
                  "brief": "fix a.py", "evidence_scope": ["a.py"]}],
        available_profiles={"w4b": True, "w9b": True})
    assert plan.valid, plan.issues
    cfg._delegation_plan = plan
    cfg._delegation_plan_executed = False

    step = schema_mod.approved_delegation_step(cfg)
    assert step is not None and step.get("action") == "task"
    assert step.get("role") == "general" and step.get("profile") == "w9b"
    assert step.get("content") == "fix a.py"
    assert tuple(step.get("evidence_scope") or ()) == ("a.py",)

    seen: list[dict] = []

    def fake_dispatch(index, config, client, step_, **kw):
        seen.append(dict(step_))
        return "SUBAGENT RESULT (role=general): fixed a.py"

    monkeypatch.setattr(execution_mod, "tool_task_dispatch", fake_dispatch)
    root, client, result = _run(
        tmp_path, cfg, [[("finish", {"summary": "done"})]])
    assert result.stop_reason == "finish", result.error
    assert len(seen) == 1, "approved roster did not dispatch exactly once"
    call = seen[0]
    # The interleaved loop strips the `action` key before dispatch; the
    # worker spec itself is the approved roster entry (R4-NEW-01).
    assert call.get("action", "task") == "task"
    assert call["role"] == "general"
    assert call["profile"] == "w9b"
    assert call["content"] == "fix a.py"
    assert tuple(call["evidence_scope"]) == ("a.py",)
    transcript = json.dumps(result.transcript, default=str)
    assert "approved_roster_1" in transcript, \
        "local 4B roster ran without the synthetic Turn-0 call"

    # The roster executes once per approved plan, not on every later run.
    root2 = tmp_path / "proj2"
    root2.mkdir(parents=True, exist_ok=True)
    _write(root2, "a.py", "VALUE = 1\n")
    cfg._root = str(root2)
    idx2 = index_mod.build([str(root2)], cfg, client=None, summarise=False,
                           root=root2, verbose=False)
    client2 = ScriptedTools([[("finish", {"summary": "done"})]])
    interleaved.run_interleaved(Agent(idx2, client2, cfg), "Fix a.py",
                                apply=False)
    assert len(seen) == 1, "roster re-executed on a later run"


def test_local_9b_small_pack_roster_guard_active(tmp_path, monkeypatch):
    """R4-NEW-09 tier coverage: the 9B `small` pack keeps the guard active."""
    from pedacito.tools import schema as sm
    cfg = _local_small_cfg("small", "Qwen3.5-9B")
    plan = dp.build_delegation_plan(
        cfg, "Fix a.py", parent_ref="w4b",
        workers=[{"profile": "w9b", "role": "general",
                  "brief": "fix a.py", "evidence_scope": ["a.py"]}],
        available_profiles={"w4b": True, "w9b": True})
    assert plan.valid, plan.issues
    cfg._delegation_plan = plan
    assert sm.approved_roster_auto_dispatch(cfg) is True
    step = sm.approved_delegation_step(cfg)
    assert step and step.get("action") == "task" and step.get("profile") == "w9b"

    seen: list[dict] = []
    monkeypatch.setattr(
        execution_mod, "tool_task_dispatch",
        lambda index, config, client, step_, **kw:
        seen.append(dict(step_)) or "SUBAGENT RESULT: fixed a.py")
    _run(tmp_path, cfg, [[("finish", {"summary": "done"})]])
    assert len(seen) == 1


def test_task_schema_copy_tailored_briefs_vs_auto_executed():
    """The task tool description tells a hosted coordinator to author tailored
    per-slice briefs itself, while a local small-tier roster still announces
    automatic execution."""
    hosted = _hosted_cfg()
    hplan = _approved_plan(hosted)
    assert hplan.valid, hplan.issues
    hosted._delegation_plan = hplan
    hdesc = schema_mod.task_tool_schema(hosted)["function"]["description"]
    assert "YOU must dispatch tailored" in hdesc
    assert "tailored per-slice" in hdesc
    assert "will be executed" not in hdesc

    local = _local_small_cfg("tiny", "Qwen3.5-4B")
    lplan = dp.build_delegation_plan(
        local, "Fix a.py", parent_ref="w4b",
        workers=[{"profile": "w9b", "role": "general",
                  "brief": "fix a.py", "evidence_scope": ["a.py"]}],
        available_profiles={"w4b": True, "w9b": True})
    assert lplan.valid, lplan.issues
    local._delegation_plan = lplan
    ldesc = schema_mod.task_tool_schema(local)["function"]["description"]
    assert "will be executed" in ldesc
    # Both variants demand a tailored per-slice brief and disjoint scopes.
    assert "tailored" in hdesc and "disjoint" in hdesc
    assert "tailored" in ldesc and "disjoint" in ldesc


def test_delegation_turn_rule_demands_tailored_per_slice_briefs():
    """The Turn-1 delegation rule (emitted for explicit multi-model requests)
    demands a tailored `content` brief per slice, never a placeholder roster
    label."""
    cfg = _hosted_cfg()
    cfg._delegation_plan = _approved_plan(cfg)
    rule = prompts.delegation_turn_rule(cfg)
    assert rule, "delegation rule not emitted for an attached roster"
    assert "tailored `content` brief per slice" in rule
    assert "never" in rule and "placeholder roster label" in rule
    assert "profile" in rule and "evidence_scope" in rule
    # A plain single-model run keeps the prompt byte-identical (no rule).
    plain = _cfg(allow_subagents=True)
    assert prompts.delegation_turn_rule(plain) == ""


def test_profile_alias_qwen4_high_resolves_without_drift():
    """`qwen4-35b-a3b-high` resolves to the configured `qwen4-35b-a3b` base
    with effort high -- never to `qwen3.8-flash` or any mismatched model."""
    profiles = {
        "qwen4-35b-a3b": {"model": "alibaba/qwen4-35b-a3b"},
        "qwen3.8-flash": {"model": "qwen3.8-flash"},
    }
    name, effort = alias_mod.split_profile_effort_alias(
        "qwen4-35b-a3b-high", profiles)
    assert (name, effort) == ("qwen4-35b-a3b", "high")
    assert name != "qwen3.8-flash"

    # A model-id-shaped alias resolves to the single profile carrying that
    # model (provider-prefixed ids match on their basename).
    name2, effort2 = alias_mod.split_profile_effort_alias(
        "qwen4-35b-a3b-high",
        {"team": {"model": "alibaba/qwen4-35b-a3b"},
         "flash": {"model": "qwen3.8-flash"}})
    assert (name2, effort2) == ("team", "high")

    # An exact configured name always wins over alias stripping.
    assert alias_mod.split_profile_effort_alias(
        "qwen4-35b-a3b-high", {"qwen4-35b-a3b-high": {"model": "x"}}
    ) == ("qwen4-35b-a3b-high", "")
    # Unknown names pass through untouched (callers keep their clear errors).
    assert alias_mod.split_profile_effort_alias("nope-high", profiles) \
        == ("nope-high", "")
    # A flash alias must never silently land on the qwen4 base.
    assert alias_mod.split_profile_effort_alias("qwen3.8-flash-high",
                                                 profiles)[0] \
        != "qwen4-35b-a3b"

    # The delegation-plan resolver maps the high alias to the exact model id.
    cfg = _cfg()
    cfg.profiles = {"ali": {"model": "alibaba/qwen4-35b-a3b",
                            "base_url": "https://dashscope-intl.aliyuncs.com/"
                                        "compatible-mode/v1",
                            "api_key": "sk-wp91104-test-0000000000"}}
    res, issues = dp.resolve_profile_ref(cfg, "qwen4-35b-a3b-high")
    assert not issues, issues
    assert res is not None
    assert res.profile_name == "ali"
    assert res.model_id == "alibaba/qwen4-35b-a3b"
    assert res.thinking_effort == "high"
    assert "qwen3.8" not in res.model_id

    # Effort application writes the reasoning fields onto the config copy.
    target = _cfg()
    alias_mod.apply_profile_effort_alias(target, "high")
    assert target.reasoning_effort == "high"
    assert target.thinking_level == "high"


def test_qwen_cheap_helper_and_explicit_profile_honored_verbatim():
    """Qwen's cheap helper is qwen4-35b-a3b (never qwen3.8-flash); an explicit
    task(role=..., profile=...) pins its configured model verbatim."""
    from pedacito import cost_router, providers

    base = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
    provider = providers.provider_for(base, "qwen4-max")
    assert provider.id == "qwen"
    assert provider.economics.cheap_subagent_model == "qwen4-35b-a3b"
    assert provider.economics.cheap_subagent_model != "qwen3.8-flash"

    # Negative/default control: an unprofiled subagent routes to qwen4-35b-a3b.
    cfg = _cfg(
        model="qwen4-max", base_url=base, provider="alibaba",
        active_profile="qwen4-max", allow_subagents=True,
        api_key="sk-wp91104-qwen-0000000000")
    cfg.profiles = {
        "qwen4-max": {"model": "qwen4-max", "base_url": base,
                      "provider": "alibaba",
                      "api_key": "sk-wp91104-qwen-0000000000"},
        "qwen4-35b-a3b": {
            "model": "alibaba/qwen4-35b-a3b", "base_url": base,
            "provider": "alibaba",
            "api_key": "sk-wp91104-qwen-0000000000"},
        "qwen4-35b-a3b-high": {
            "model": "alibaba/qwen4-35b-a3b", "base_url": base,
            "provider": "alibaba",
            "api_key": "sk-wp91104-qwen-0000000000"},
    }
    assert cost_router.cheap_subagent_model(cfg) == "qwen4-35b-a3b"
    decision = cost_router.select_cost_route(
        cfg, role="subagent", background=True, prompt_tokens=100)
    assert decision.selected_model == "qwen4-35b-a3b"
    assert decision.selected_model != "qwen3.8-flash"

    # Positive control: explicit task profile is honored verbatim, both via
    # the prepared child config marker and via the direct routing flag.
    prep, err = execution_mod._prepare_child_plan_item(
        None, cfg, None,
        {"role": "general", "content": "fix a.py",
         "profile": "qwen4-35b-a3b-high", "evidence_scope": ["a.py"]},
        parent_policy=None, root=None)
    assert err == "" and prep is not None, err
    child_cfg = prep["base_cfg"]
    assert child_cfg.model == "alibaba/qwen4-35b-a3b"
    assert child_cfg._explicit_task_profile == "qwen4-35b-a3b-high"
    assert cost_router.cheap_subagent_model(child_cfg) == ""
    child_route = cost_router.select_cost_route(
        child_cfg, role="subagent", background=True, prompt_tokens=100)
    assert child_route.selected_model == "alibaba/qwen4-35b-a3b"
    assert child_route.selected_model != "qwen3.8-flash"

    explicit = _copy.copy(cfg)
    explicit.model = "qwen4-max"
    explicit._explicit_task_profile = "qwen4-max"
    assert cost_router.cheap_subagent_model(explicit) == ""
    explicit_route = cost_router.select_cost_route(
        explicit, role="subagent", background=True, prompt_tokens=100)
    assert explicit_route.selected_model == "qwen4-max"
    assert explicit_route.selected_model != "qwen4-35b-a3b"


def test_conflict_preview_metadata_before_merge():
    """The structured conflict/diff preview payload is localized, bounded and
    deterministic (clean patchback preview before merge)."""
    meta = loop_types.conflict_preview_metadata(
        files=["a.py", "b.py"], diff_preview="+VALUE = 2\n", lang="en")
    assert meta["title"] == NEW_LOCALE_KEYS["conflict.preview_title"]
    assert meta["body"] == NEW_LOCALE_KEYS["conflict.preview_body"].format(
        files="2")
    assert meta["files"] == ["a.py", "b.py"]
    assert meta["diff_preview"] == "+VALUE = 2\n"
    again = loop_types.conflict_preview_metadata(
        files=["a.py", "b.py"], diff_preview="+VALUE = 2\n", lang="en")
    assert meta == again, "conflict preview is not deterministic"
    es = loop_types.conflict_preview_metadata(files=["a.py"], lang="es")
    assert es["title"] == i18n.t("conflict.preview_title", "es")
    assert es["title"] != meta["title"]


def test_child_diff_summary_deterministic_and_bounded():
    """`summarize_child_diff` yields a deterministic, bounded diff preview for
    the GUI/TUI review surface."""
    change = patchback_mod.ChildChange(
        rel="a.py", kind="modified", before_sha="b" * 64, after_sha="c" * 64,
        after_bytes=b"VALUE = 2\n", before_bytes=b"VALUE = 1\n")
    diff = patchback_mod.ChildDiff(changes=(change,))
    first = patchback_mod.summarize_child_diff(diff)
    second = patchback_mod.summarize_child_diff(diff)
    assert first == second
    assert first["files_touched"] == ["a.py"]
    assert first["files"][0]["added"] == 1
    assert first["files"][0]["removed"] == 1
    assert "+VALUE = 2" in first["diff_preview"]
    tiny = patchback_mod.summarize_child_diff(diff, preview_limit=200)
    assert len(tiny["diff_preview"]) <= 200 + len("\n...[diff preview "
                                                  "truncated]")


# ============================================================================
# 2. Malformed XML tool-call argument recovery
# ============================================================================

def test_recover_leaked_xml_arg_pairs():
    """Leaked `</arg_value><arg_key>` fragments recover to valid key/value
    arguments."""
    raw = ("<arg_key>file</arg_key><arg_value>a.py</arg_value>"
           "<arg_key>content</arg_key><arg_value>VALUE = 2</arg_value>")
    recovered = interleaved.recover_malformed_tool_arguments(raw)
    assert isinstance(recovered, dict)
    assert recovered.get("file") == "a.py"
    assert recovered.get("content") == "VALUE = 2"

    # Fragments embedded INSIDE a JSON string value are scrubbed, and the
    # leaked pair is extracted as a sibling argument.
    dirty_json = ('{"file": "game.py", "content": '
                  '"</arg_value><arg_key>path</arg_key><arg_value>x.py'
                  '</arg_value>"}')
    cleaned = interleaved.recover_malformed_tool_arguments(dirty_json)
    assert isinstance(cleaned, dict)
    assert cleaned.get("file") == "game.py"
    assert "</arg_value>" not in json.dumps(cleaned)
    assert "<arg_key>" not in json.dumps(cleaned)


def test_recover_string_attribute_glitch():
    """The `file" string="true">` token glitch recovers the key/value pair."""
    raw = '{"file" string="true">a.py", "content": "VALUE = 2"}'
    recovered = interleaved.recover_malformed_tool_arguments(raw)
    assert isinstance(recovered, dict)
    assert recovered.get("file") == "a.py"
    assert recovered.get("content") == "VALUE = 2"

    # Valid JSON is never altered (beyond scrubbing leaked markers).
    good = '{"file": "a.py", "content": "def f(): pass"}'
    assert interleaved.recover_malformed_tool_arguments(good) == \
        {"file": "a.py", "content": "def f(): pass"}


def test_load_args_recovers_or_returns_crisp_retryable_hint():
    """`_load_args` recovers dirty payloads or returns a crisp structured
    retryable parse hint -- never a bare opaque failure."""
    # Recoverable -> clean args, no error.
    args, err = interleaved._load_args(
        '{"file" string="true">a.py", "content": "x"}')
    assert err == ""
    assert args.get("file") == "a.py" and args.get("content") == "x"

    # Unrecoverable leak -> a hint that names the leak and demands one clean
    # JSON object (retryable guidance, not a dead end).
    _, err = interleaved._load_args('text string="true"> </arg_value>')
    assert "leaked xml" in err.lower() or "arg_value" in err
    assert "retry" in err.lower()
    assert "{" in err, "hint must show the expected clean JSON shape"
    _, err2 = interleaved._load_args('garbage </arg_value><arg_key>')
    assert err2 and ("leaked xml" in err2.lower() or "retry" in err2.lower())

    # Valid JSON keeps its exact behavior.
    args, err = interleaved._load_args('{"file": "a.py"}')
    assert err == "" and args == {"file": "a.py"}


def test_dirty_native_tool_calls_land_edits(tmp_path):
    """End-to-end: native tool calls whose JSON arguments leaked XML
    fragments recover and the edits land -- no `max_no_progress_steps`
    spiral."""
    dirty_attr = ('{"file" string="true">a.py", "search": "VALUE = 1", '
                  '"replace": "VALUE = 2"}')
    xml_pairs = ("<arg_key>file</arg_key><arg_value>a.py</arg_value>"
                 "<arg_key>search</arg_key><arg_value>VALUE = 1</arg_value>"
                 "<arg_key>replace</arg_key><arg_value>VALUE = 2</arg_value>")
    cfg = _cfg(model="glm-5.3-flash",
               base_url="https://openrouter.ai/api/v1", allow_write=True)
    root, client, result = _run(
        tmp_path, cfg,
        [[("edit_file", dirty_attr)], [("edit_file", xml_pairs)],
         [("finish", {"summary": "done"})]],
        apply=True)
    assert result.stop_reason == "finish", result.error
    assert result.stop_reason != "max_no_progress_steps"
    assert "a.py" in result.changed_files
    assert (root / "a.py").read_text(encoding="utf-8").strip() == "VALUE = 2"


def test_repeated_dirty_prose_stops_with_schema_hint(tmp_path):
    """A model that keeps replying dirty prose (no runnable call) aborts with
    a crisp schema diagnostic instead of spiraling into no-progress steps."""
    dirty = '{"file" string="true">a.py", "content": "VALUE = 2"}'
    cfg = _cfg(model="glm-5.3-flash",
               base_url="https://openrouter.ai/api/v1", allow_write=True)
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "a.py", "VALUE = 1\n")
    cfg._root = str(root)
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    client = ProseClient([dirty, dirty, dirty, dirty])
    result = interleaved.run_interleaved(Agent(idx, client, cfg),
                                         "Fix a.py", apply=True)
    assert result.stop_reason != "max_no_progress_steps"
    assert result.stop_reason == "error", result.stop_reason
    error = (result.error or "").lower()
    assert "json tool call" in error or "tool call" in error
    assert len(client.requests) <= 4, "loop did not bound dirty-prose turns"


# ============================================================================
# 3. >=95% byte-identical static prefix stability across turns
# ============================================================================

def test_static_prefix_byte_identical_across_builds():
    """The shared prefix builder is deterministic: no clock, counters,
    random IDs or unsorted mappings drift between builds."""
    cfg = _cfg(model="deepseek-flash",
               base_url="https://api.deepseek.com/v1", allow_write=True)
    first = interleaved.build_static_prefix(cfg)
    for _ in range(5):
        again = interleaved.build_static_prefix(_cfg(
            model="deepseek-flash",
            base_url="https://api.deepseek.com/v1", allow_write=True))
        assert again == first
    digests = {interleaved.static_prefix_digest(cfg) for _ in range(5)}
    assert len(digests) == 1, "static prefix digest drifted"
    # Canonical schema serialization is byte-stable (sorted keys).
    body_a = json.dumps(interleaved.canonical_tool_schemas(first["tools"]),
                        sort_keys=True, separators=(",", ":"))
    body_b = json.dumps(interleaved.canonical_tool_schemas(first["tools"]),
                        sort_keys=True, separators=(",", ":"))
    assert body_a == body_b
    # The system text and tool list are both non-empty and stable.
    assert first["system"].strip()
    assert first["tools"]


def _prefix_stability_ratio(requests) -> float:
    """The fraction of turns whose static prefix (system message + tool
    schema bytes) is byte-identical to the first turn's prefix."""
    if not requests:
        return 0.0
    prefixes = []
    for messages, tools in requests:
        system = next((m.get("content", "") for m in messages
                       if m.get("role") == "system"), "")
        prefixes.append((system,
                         json.dumps(tools, sort_keys=True,
                                    separators=(",", ":"))))
    head = prefixes[0]
    return sum(1 for p in prefixes if p == head) / len(prefixes)


def test_coordinator_prefix_stable_across_turns(tmp_path):
    """Coordinator loop: turns 1..N share a byte-identical static prefix
    (100% >= the 95% contract)."""
    cfg = _cfg(model="deepseek-flash",
               base_url="https://api.deepseek.com/v1", allow_write=True)
    steps = [[("read", {"file": "a.py"})],
             [("read", {"file": "a.py"})],
             [("read", {"file": "a.py"})],
             [("finish", {"summary": "done"})]]
    root, client, result = _run(tmp_path, cfg, steps)
    assert result.stop_reason == "finish", result.error
    assert len(client.requests) >= 3, "loopback did not reach >=3 turns"
    ratio = _prefix_stability_ratio(client.requests)
    assert ratio >= 0.95, f"prefix stability {ratio:.2%} < 95%"
    assert ratio == 1.0, "deterministic loopback must be byte-identical"
    # The digest of the live prefix equals the standalone builder digest
    # (the loop builds schemas with the workspace's apply flag).
    messages, tools = client.requests[0]
    system = next(m["content"] for m in messages if m.get("role") == "system")
    assert interleaved.build_static_prefix(
        cfg, apply=False, root=root)["system"] == system


def test_subagent_prefix_stable_across_turns(tmp_path):
    """Subagent loop: the same shared prefix builder feeds child turns and
    stays byte-identical; a depth-1 child never sees the `task` tool."""
    cfg = _cfg(model="deepseek-flash",
               base_url="https://api.deepseek.com/v1", allow_write=True)
    cfg._subagent_role = "general"
    steps = [[("read", {"file": "a.py"})],
             [("read", {"file": "a.py"})],
             [("read", {"file": "a.py"})],
             [("finish", {"summary": "done"})]]
    root, client, result = _run(tmp_path, cfg, steps, task="Inspect")
    assert result.stop_reason == "finish", result.error
    ratio = _prefix_stability_ratio(client.requests)
    assert ratio >= 0.95
    assert ratio == 1.0
    # Subagent prefix: stable digest, no task tool (child cannot re-delegate).
    digs = {interleaved.static_prefix_digest(cfg) for _ in range(3)}
    assert len(digs) == 1
    child = _cfg(model="deepseek-flash",
                 base_url="https://api.deepseek.com/v1")
    child._depth = 1
    child_prefix = interleaved.build_static_prefix(child)
    assert not any(s["function"]["name"] == "task"
                   for s in child_prefix["tools"])
    coord = _cfg(model="deepseek-flash",
                 base_url="https://api.deepseek.com/v1",
                 allow_subagents=True)
    coord_prefix = interleaved.build_static_prefix(coord)
    assert any(s["function"]["name"] == "task" for s in coord_prefix["tools"])


# ============================================================================
# 4. Freshly imported hosted pricing / cache modes under strict budgets
# ============================================================================

def _imported_hosted_cfg(base_url: str, model: str, provider: str) -> Config:
    """A config shaped like a freshly imported hosted profile: the verified
    signed-catalog pricing merged onto the profile (Slice 1B import flow)."""
    from pedacito import model_catalog
    prices = model_catalog.verified_profile_prices(base_url, model)
    assert prices, f"no verified catalog pricing for {base_url} {model}"
    cfg = _cfg(base_url=base_url, model=model, provider=provider,
               tier="hosted", active_tier="hosted", active_profile="p1",
               api_key="sk-wp91104-test-0000000000",
               circuit_breaker=False)
    for key, value in prices.items():
        setattr(cfg, key, value)
        cfg.sources[key] = "profile 'p1' (explicit)"
    return cfg


def test_verified_profile_prices_cover_hosted_vendors():
    """DeepSeek, OpenRouter/GLM and DashScope/Qwen hosted imports all resolve
    verified signed-catalog pricing; local endpoints stay resolver-driven."""
    from pedacito import model_catalog
    for base, model, _provider in HOSTED_IMPORTS:
        prices = model_catalog.verified_profile_prices(base, model)
        assert prices.get("price_input_per_mtok") is not None, (base, model)
        assert prices.get("price_output_per_mtok") is not None, (base, model)
        assert prices["price_input_per_mtok"] >= 0.0
    # An offline builtin estimate is never persisted as verified pricing.
    assert model_catalog.verified_profile_prices(
        "http://127.0.0.1:8080/v1", "deepseek-chat") == {}


@pytest.mark.parametrize("base,model,provider", HOSTED_IMPORTS)
def test_fresh_import_strict_budget_no_unknown_pricing(tmp_path, base, model,
                                                      provider):
    """A freshly imported hosted profile is strict_cost_budget-ready: 0
    unknown components and a proven upper bound, so the ledger never refuses
    with `unknown_pricing`."""
    from pedacito import billing
    cfg = _imported_hosted_cfg(base, model, provider)
    cfg.strict_cost_budget = True
    rates = billing.resolve_rates(cfg, wire_model=model, endpoint=base)
    assert rates.price_status != billing.PRICE_STATUS_UNKNOWN
    quote = billing.quote_attempt(cfg, messages=[{"role": "user",
                                                  "content": "hi"}],
                                 max_tokens=64, wire_model=model,
                                 endpoint=base)
    assert quote.price_status != billing.PRICE_STATUS_UNKNOWN
    assert "unknown_pricing" not in quote.unknown_components
    assert not any(c.startswith("storage:") for c in quote.unknown_components)
    assert quote.upper_bound_proven is True
    ledger = billing.BillingLedger(
        Path(tempfile.mkdtemp()) / "ledger.json", root_task_id="t-import",
        max_cost_usd=5.0, strict=True)
    assert ledger.reserve(quote) is not None, "strict reserve refused a " \
        "freshly imported hosted profile"


def test_unpriced_hosted_profile_strict_refuses_unknown_pricing(tmp_path):
    """Control: a hosted model WITHOUT verified pricing still refuses under a
    strict cap (the auto-population is what removes the stop, not a blanket
    waiver)."""
    from pedacito import billing
    cfg = _cfg(base_url="https://api.deepseek.com/v1",
               model="unlisted-hosted-x1", provider="deepseek",
               tier="hosted", active_tier="hosted",
               api_key="sk-wp91104-test-0000000000",
               circuit_breaker=False, strict_cost_budget=True)
    rates = billing.resolve_rates(cfg, wire_model="unlisted-hosted-x1",
                                  endpoint=cfg.base_url)
    assert rates.price_status == billing.PRICE_STATUS_UNKNOWN
    quote = billing.quote_attempt(cfg, messages=[{"role": "user",
                                                  "content": "hi"}],
                                  max_tokens=64,
                                  wire_model="unlisted-hosted-x1",
                                  endpoint=cfg.base_url)
    ledger = billing.BillingLedger(
        Path(tempfile.mkdtemp()) / "ledger.json", root_task_id="t-unpriced",
        max_cost_usd=5.0, strict=True)
    with pytest.raises(billing.StrictBudgetRefusal) as excinfo:
        ledger.reserve(quote)
    assert excinfo.value.reason_code == "unknown_pricing"


def test_dashscope_zero_storage_and_cache_modes(tmp_path):
    """DashScope/Qwen explicit prompt caching bills per-token cache writes
    with $0/hour storage: no `storage:unknown` under a strict cap. Without a
    cache-write price the storage exposure stays unknown and refuses. Cache
    modes: DashScope explicit, DeepSeek/OpenRouter implicit; an explicit
    setting always wins."""
    from pedacito import billing, providers
    base = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
    payload = {"model": "qwen4-35b-a3b", "messages": [
        {"role": "system", "content": [
            {"type": "text", "text": "cache me",
             "cache_control": {"type": "ephemeral", "ttl": "5m"}}]},
        {"role": "user", "content": "hi"}], "max_tokens": 64}

    priced = _imported_hosted_cfg(base, "qwen4-35b-a3b", "alibaba")
    priced.strict_cost_budget = True
    priced.price_cache_write_per_mtok = 0.15
    priced.sources["price_cache_write_per_mtok"] = "profile 'p1' (explicit)"
    priced.prompt_cache = "explicit"
    quote = billing.quote_attempt(priced, payload=payload, max_tokens=64)
    assert "storage:unknown" not in quote.unknown_components
    assert "storage:ttl_unknown" not in quote.unknown_components
    assert quote.storage_bound_usd == 0.0
    assert quote.cache_storage_usd == 0.0
    assert quote.upper_bound_proven is True
    ledger = billing.BillingLedger(
        Path(tempfile.mkdtemp()) / "ledger.json", root_task_id="t-ds",
        max_cost_usd=5.0, strict=True)
    assert ledger.reserve(quote) is not None

    # Freshly imported DashScope/Qwen needs no manual cache-write price to
    # prove $0 storage under strict mode (the catalog has no verified write
    # rate; worst-case input still bounds cache writes).
    imported = _imported_hosted_cfg(base, "qwen4-35b-a3b", "alibaba")
    imported.strict_cost_budget = True
    imported.prompt_cache = "explicit"
    plain_quote = billing.quote_attempt(imported, payload=payload,
                                        max_tokens=64)
    assert "storage:unknown" not in plain_quote.unknown_components
    assert plain_quote.storage_bound_usd == 0.0
    ledger2 = billing.BillingLedger(
        Path(tempfile.mkdtemp()) / "ledger.json", root_task_id="t-ds2",
        max_cost_usd=5.0, strict=True)
    assert ledger2.reserve(plain_quote) is not None

    # Control: a non-DashScope route with explicit cache markers and no
    # storage price still refuses with unknown_storage under strict mode.
    or_base = "https://openrouter.ai/api/v1"
    or_cfg = _imported_hosted_cfg(or_base, "z-ai/glm-5.3-flash", "openrouter")
    or_cfg.strict_cost_budget = True
    or_payload = {"model": "z-ai/glm-5.3-flash", "messages": [
        {"role": "system", "content": [
            {"type": "text", "text": "cache me",
             "cache_control": {"type": "ephemeral", "ttl": "5m"}}]},
        {"role": "user", "content": "hi"}], "max_tokens": 64}
    or_quote = billing.quote_attempt(or_cfg, payload=or_payload, max_tokens=64)
    assert "storage:unknown" in or_quote.unknown_components
    ledger3 = billing.BillingLedger(
        Path(tempfile.mkdtemp()) / "ledger.json", root_task_id="t-or",
        max_cost_usd=5.0, strict=True)
    with pytest.raises(billing.StrictBudgetRefusal) as excinfo:
        ledger3.reserve(or_quote)
    assert excinfo.value.reason_code == "unknown_storage"

    # Cache-mode table: implicit vs explicit per provider; explicit wins.
    auto = _cfg(base_url=base, model="qwen4-35b-a3b")
    assert providers.cache_mode_for(auto) == "explicit"
    ds_auto = _cfg(base_url="https://api.deepseek.com/v1",
                   model="deepseek-chat")
    assert providers.cache_mode_for(ds_auto) == "implicit"
    or_auto = _cfg(base_url="https://openrouter.ai/api/v1",
                   model="z-ai/glm-5.3-flash")
    assert providers.cache_mode_for(or_auto) == "implicit"
    override = _cfg(base_url="https://api.deepseek.com/v1",
                    model="deepseek-chat", prompt_cache="explicit")
    assert providers.cache_mode_for(override) == "explicit"


# ============================================================================
# 5. strict_cost_budget default separation
# ============================================================================

def test_strict_cost_budget_default_separation():
    """General default false; explicit enable true; a daily ceiling flips the
    strict path on; the bundled builder persona/instance turns it on with a
    hard $5.00 cap."""
    assert Config().strict_cost_budget is False
    assert _load_config_text("strict_cost_budget = true\n") \
        .strict_cost_budget is True
    # The strict ceiling stays off for a general config without a daily cap.
    assert _load_config_text("max_cost = 10.0\n").strict_cost_budget is False
    # A daily ceiling flips strict enforcement on (existing loader contract).
    daily = _load_config_text("daily_max_cost = 2.5\n")
    assert daily.strict_cost_budget is True
    assert "daily_max_cost" in str(
        daily.sources.get("strict_cost_budget", ""))

    # The bundled builder persona (delegated `--instance builder` shape)
    # pairs strict mode with the $5.00 cap; other personas never enable it.
    builder = roles_mod.load_persona("builder")
    assert builder.strict_cost_budget is True
    assert builder.max_cost_usd == 5.0
    applied = roles_mod.apply_persona_to_config(Config(), builder)
    assert applied.strict_cost_budget is True
    assert applied.max_cost == 5.0
    assert applied.sources.get("strict_cost_budget") == "persona:builder"
    planner = roles_mod.load_persona("planner")
    assert planner.strict_cost_budget is False
    assert roles_mod.apply_persona_to_config(
        Config(), planner).strict_cost_budget is False

    # The CLI surfaces the persona flag an instance dispatch uses.
    from pedacito import cli
    parser = cli.build_parser("en")
    args = parser.parse_args(["chat", "--persona", "builder", "fix bug"])
    assert args.persona == "builder"


# ============================================================================
# 6. Explicit timeouts + one-click Resume
# ============================================================================

def test_timeout_copy_explicit_never_cancelled():
    """Both timeout kinds surface honest, machine-readable copy; the opaque
    `cancelled` string is never a timeout stop message."""
    progress = loop_types.timeout_user_message("progress_timeout", 300)
    seconds_stop = loop_types.timeout_user_message("max_task_seconds", 900)
    assert progress == "Timed out after 300s waiting on model"
    assert seconds_stop == "Reached max_task_seconds (900s)"
    for message in (progress, seconds_stop):
        low = message.lower()
        assert low != "cancelled"
        assert "cancelled" not in low
    # server_stall normalizes onto progress_timeout.
    assert loop_types.timeout_user_message("server_stall", 120) == \
        "Timed out after 120s waiting on model"
    # Canonical stop messages keep the same explicit shape.
    assert loop_types.timeout_stop_message("progress_timeout", 300) == \
        "Timed out: progress_timeout (300s) reached"
    assert loop_types.timeout_stop_message("max_task_seconds", 900) == \
        "Timed out: max_task_seconds (900s) reached"
    # Text classification recognizes both kinds (incl. the localized
    # "waiting on model" copy) and real user cancels.
    kind, msg = loop_types.timeout_reason_from_text(
        "Timed out: progress_timeout (300s) reached")
    assert kind == "progress_timeout" and "progress_timeout" in msg
    cfg300 = _cfg(progress_timeout=300.0)
    kind, msg = loop_types.timeout_reason_from_text(
        "Timed out after 300s waiting on model", cfg=cfg300)
    assert kind == "progress_timeout" and "300" in msg
    kind, msg = loop_types.timeout_reason_from_text(
        "Reached max_task_seconds (900s)")
    assert kind == "max_task_seconds" and "900" in msg
    assert loop_types.timeout_reason_from_text("user cancelled the run") \
        == ("", "")


def test_timeout_copy_localized_in_every_locale():
    """The timeout copy comes from the locale catalogs in all 7 languages and
    fills the {seconds} placeholder."""
    en_progress = loop_types.timeout_user_message("progress_timeout", 300,
                                                  lang="en")
    en_seconds = loop_types.timeout_user_message("max_task_seconds", 900,
                                                 lang="en")
    for code in UI_CODES:
        progress = loop_types.timeout_user_message("progress_timeout", 300,
                                                   lang=code)
        seconds = loop_types.timeout_user_message("max_task_seconds", 900,
                                                  lang=code)
        assert "300" in progress and "900" in seconds
        assert progress == i18n.t("timeout.progress", code, seconds="300")
        assert seconds == i18n.t("timeout.max_task_seconds", code,
                                 seconds="900")
        assert progress != "timeout.progress" and seconds \
            != "timeout.max_task_seconds"
        if code != "en":
            assert progress != en_progress, code
            assert seconds != en_seconds, code
    # Resume action/label/hint resolve per locale too.
    for code in UI_CODES:
        action = i18n.t("resume.action", code)
        label = i18n.t("resume.label", code)
        hint = i18n.t("resume.hint", code)
        assert action and action != "resume.action", code
        assert label and label != "resume.label", code
        assert hint and hint != "resume.hint", code
        if code != "en":
            assert action != "Resume", code


def test_hosted_reasoning_progress_timeout_default(tmp_path):
    """Hosted reasoning profiles default to progress_timeout >= 300s; local
    defaults stay untouched and an explicit value always wins."""
    hosted = _load_config_text(
        'model = "deepseek-reasoner"\n'
        'base_url = "https://api.deepseek.com/v1"\n')
    assert hosted.progress_timeout >= 300.0
    for model in ("glm-5.3-flash", "qwen4-max"):
        cfg = _load_config_text(
            f'model = "{model}"\n'
            'base_url = "https://api.openrouter.ai/api/v1"\n'
            if model.startswith("glm") else
            f'model = "{model}"\n'
            'base_url = "https://dashscope-intl.aliyuncs.com/'
            'compatible-mode/v1"\n')
        assert cfg.progress_timeout >= 300.0, model
    # A locally served model with a reasoning name keeps the 120s default.
    local = _load_config_text(
        'model = "deepseek-reasoner"\n'
        'base_url = "http://127.0.0.1:8080/v1"\n'
        'vram_gb = 24\n')
    assert local.progress_timeout == 120.0
    # An explicit progress_timeout always wins over the auto default.
    explicit = _load_config_text(
        'model = "deepseek-reasoner"\n'
        'base_url = "https://api.deepseek.com/v1"\n'
        'progress_timeout = 45\n')
    assert explicit.progress_timeout == 45.0


def test_progress_timeout_stop_ends_with_explicit_copy_and_resume(tmp_path):
    """End-to-end: a progress_timeout stall stops with the explicit
    `progress_timeout` reason (never `cancelled`), the localized copy, and
    explicit-only resume metadata."""
    cfg = _cfg(model="deepseek-reasoner",
               base_url="https://api.deepseek.com/v1",
               progress_timeout=300.0)
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "a.py", "VALUE = 1\n")
    cfg._root = str(root)
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    client = TimeoutClient(
        "progress_timeout: no response or token progress after 300s")
    result = interleaved.run_interleaved(Agent(idx, client, cfg),
                                         "Fix a.py", apply=False)
    assert result.stop_reason == "progress_timeout"
    assert result.stop_reason != "cancelled"
    assert result.timeout_kind == "progress_timeout"
    assert result.error == "Timed out after 300s waiting on model"
    assert "cancelled" not in (result.error or "").lower()
    assert result.resume_available is True
    assert result.resume_hint == "Continue from the last checkpoint"
    meta = result.resume
    assert isinstance(meta, dict) and meta
    assert meta.get("requires_explicit_action") is True
    assert meta.get("action") == "Resume"
    assert meta.get("timeout_kind") == "progress_timeout"
    assert meta.get("stop_reason") != "cancelled"


def test_max_task_seconds_stop_ends_with_explicit_copy_and_resume(tmp_path):
    """End-to-end: the wall-clock stop surfaces `max_task_seconds` copy and
    resume metadata, never an opaque `cancelled`."""
    cfg = _cfg(model="deepseek-flash",
               base_url="https://api.deepseek.com/v1",
               max_task_seconds=0.001)
    root, client, result = _run(tmp_path, cfg,
                                [[("finish", {"summary": "done"})]])
    assert result.stop_reason == "max_task_seconds"
    assert result.timeout_kind == "max_task_seconds"
    assert result.error.startswith("Reached max_task_seconds")
    assert "cancelled" not in (result.error or "").lower()
    assert result.resume_available is True
    meta = result.resume
    assert meta.get("requires_explicit_action") is True
    assert meta.get("timeout_kind") == "max_task_seconds"


def test_resume_metadata_explicit_only_contract():
    """Resume metadata is explicit-action-only and never masks a timeout as a
    plain cancel."""
    meta = loop_types.resume_metadata(
        stop_reason="progress_timeout",
        error="Timed out: progress_timeout (300s) reached",
        checkpoint_id="cp-1", task="Fix a.py", lang="en")
    assert meta["available"] is True
    assert meta["requires_explicit_action"] is True
    assert meta["action"] == "Resume"
    assert meta["label"] == "Resume"
    assert meta["hint"] == "Continue from the last checkpoint"
    assert meta["checkpoint_id"] == "cp-1"
    assert meta["timeout_kind"] == "progress_timeout"
    assert "progress_timeout" in meta["timeout_message"]
    # A real user cancel stays a cancel: no fake timeout kind, still
    # explicit-action-only resume.
    plain = loop_types.resume_metadata(stop_reason="cancelled", lang="en")
    assert plain["timeout_kind"] == ""
    assert plain["requires_explicit_action"] is True
    assert plain["available"] is True


def test_tui_timeout_resume_surfaces():
    """The TUI renders the explicit timeout line + one-step Resume hint and
    never rewrites a real user cancel into a timeout."""
    from pedacito.tui.common import timeout_resume_hint, timeout_stop_notice
    line = timeout_stop_notice("Timed out: progress_timeout (300s) reached",
                               lang="en")
    assert line == "Timed out after 300s waiting on model"
    line2 = timeout_stop_notice("Reached max_task_seconds (900s)", lang="en")
    assert line2 == "Reached max_task_seconds (900s)"
    # A genuine cancel is not a timeout stop.
    assert timeout_stop_notice("user cancelled the run", lang="en") == ""
    assert timeout_stop_notice("", lang="en") == ""
    # Localized line in a community locale.
    es = timeout_stop_notice(
        "Timed out: progress_timeout (300s) reached", lang="es")
    assert es == i18n.t("timeout.progress", "es", seconds="300")
    assert es != line
    # The one-step Resume hint is the locale copy.
    hint = timeout_resume_hint(lang="en")
    assert hint == "Continue from the last checkpoint"
    assert timeout_resume_hint(lang="en", checkpoint_id="cp-9") == hint


def test_cli_resume_flags_parse():
    """CLI surfaces accept an explicit Resume: `chat --resume [ID]`,
    `tui --resume [ID]` and `issue --resume ID`."""
    from pedacito import cli
    parser = cli.build_parser("en")
    args = parser.parse_args(["chat", "--resume", "sess-1", "fix bug"])
    assert args.resume == "sess-1"
    args = parser.parse_args(["tui", "--resume"])
    assert args.resume == "latest"
    args = parser.parse_args(["issue", "--resume", "W-1"])
    assert args.resume == "W-1"


def test_gui_resume_is_explicit_one_click():
    """The GUI Resume is a one-click EXPLICIT action: the state descriptor
    always demands a user action, the route refuses a non-explicit resume,
    and the workspace banner wires the button to `/api/run/resume` with
    `explicit: true`."""
    from pedacito.gui.core import State
    from pedacito.gui.routes.jobs import _run_resume
    state = State(load_global_threads=False)
    descriptor = state.resumable_run_state()
    assert descriptor["available"] is False
    assert descriptor["requires_explicit_action"] is True
    code, body = _run_resume(None, {})
    assert code == 400
    assert body["ok"] is False
    assert body["requires_explicit_action"] is True
    # Static wiring: the banner only renders for an available resumable run
    # and the button POSTs the explicit resume.
    workspace = (STATIC / "views" / "workspace.js").read_text(
        encoding="utf-8")
    assert "resumeRunBanner" in workspace
    assert "rr.available && rr.requires_explicit_action" in workspace
    assert "/api/run/resume" in workspace
    assert re.search(r"explicit:\s*true", workspace)
    assert "PDC.t('resume.action'" in workspace
    chat = (STATIC / "views" / "chat.js").read_text(encoding="utf-8")
    assert "conflict.preview_title" in chat
    assert "conflict.preview_body" in chat


# ============================================================================
# 7. 7-locale parity for the new copy keys
# ============================================================================

def test_new_copy_keys_present_in_every_catalog():
    """All 7 catalogs carry the 8 new keys as non-empty strings with the exact
    English contract values in `en`."""
    en = _catalog("en")
    for key, value in NEW_LOCALE_KEYS.items():
        assert en[key] == value, (key, en[key])
    for code in UI_CODES:
        catalog = _catalog(code)
        for key in NEW_LOCALE_KEYS:
            assert key in catalog, (code, key)
            text = catalog[key]
            assert isinstance(text, str) and text.strip(), (code, key)


def test_new_copy_placeholders_identical_across_locales():
    """{seconds} / {files} placeholders match English in every locale."""
    en = _catalog("en")
    for code in UI_CODES:
        catalog = _catalog(code)
        for key in NEW_LOCALE_KEYS:
            assert sorted(set(_PLACEHOLDER.findall(catalog[key]))) == \
                sorted(set(_PLACEHOLDER.findall(en[key]))), (code, key)
    assert set(_PLACEHOLDER.findall(en["timeout.progress"])) == {"seconds"}
    assert set(_PLACEHOLDER.findall(en["timeout.max_task_seconds"])) == \
        {"seconds"}
    assert set(_PLACEHOLDER.findall(en["conflict.preview_body"])) == {"files"}


def test_locale_key_sets_parity_with_english():
    """Every locale has exactly the English key set (pre-existing gaps would
    surface here; none are removed by this slice)."""
    en = set(_catalog("en"))
    for code in UI_CODES:
        other = set(_catalog(code))
        assert other == en, {
            "missing": sorted(en - other),
            "extra": sorted(other - en),
        }


def test_backend_copy_resolves_through_locale_catalogs():
    """The backend timeout/resume/conflict copy is the locale catalog text
    (placeholders filled), in every language."""
    for code in UI_CODES:
        catalog = _catalog(code)
        assert loop_types.timeout_user_message("progress_timeout", 300,
                                               lang=code) == \
            catalog["timeout.progress"].format(seconds="300")
        assert loop_types.timeout_user_message("max_task_seconds", 900,
                                               lang=code) == \
            catalog["timeout.max_task_seconds"].format(seconds="900")
        meta = loop_types.resume_metadata(
            stop_reason="max_task_seconds",
            error="Reached max_task_seconds (900s)", lang=code)
        assert meta["action"] == catalog["resume.action"]
        assert meta["hint"] == catalog["resume.hint"]
        preview = loop_types.conflict_preview_metadata(
            files=["a.py"], lang=code)
        assert preview["title"] == catalog["conflict.preview_title"]
        assert preview["body"] == catalog["conflict.preview_body"].format(
            files="1")
        assert catalog["delegation.brief_label"].strip()
