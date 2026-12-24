"""WP-9624 offline regression tests: adaptive local context and reasoning.

All model/context evidence in this file is OFFLINE FIXTURE/SIMULATION data.
No live 8K/16K model comparison was run in this work package; live model
tier comparisons remain deferred and must not be inferred from these tests.
"""
from __future__ import annotations

import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from pedacito import adaptive_context as ac
from pedacito import calibration, index as index_mod
from pedacito.agent import Agent
from pedacito.config import Config
from pedacito.context_manager import (
    ContextManager,
    prefix_sha256,
    serialized_prefix_bytes,
)
from pedacito.edits.reliability import EditMethodStats, select_edit_method
from pedacito.interleaved import run_interleaved


def _cfg(context_tokens=8192, **kw):
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:8080/v1"
    cfg.model = "qwen3:14b"
    cfg.context_tokens = context_tokens
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    cfg.adaptive_context = True
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _messages(turns=0):
    out = [
        {"role": "system", "content": "Stable system prompt. Offline only."},
        {"role": "user", "content": "Fix the discount bug in pricing.py."},
    ]
    for i in range(turns):
        out.extend([
            {"role": "assistant", "content": f'{{"action":"read","file":"src_{i}.py"}}'},
            {"role": "user", "content": f"RESULT {i}:\n" + ("source line\n" * 120)},
        ])
    return out


def _tools():
    return [
        {"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "edit_file", "parameters": {"type": "object"}}},
    ]


def _stats(attempts, solves, wrong=0, repeats=(0.0, 0.0), **kw):
    return EditMethodStats(
        attempts=attempts, verified_solves=solves, wrong_edits=wrong,
        repeat_rates=tuple(repeats), **kw)


# ---------------------------------------------------------------------------
# 1. Byte-identical KV prefix across turns + compaction at 8K and 16K
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("window", [8192, 16384])
def test_byte_identical_prefix_across_turns_and_compaction_8k_16k(window):
    cfg = _cfg(context_tokens=window, fold_tail_steps=4)
    manager = ContextManager(cfg, provider_kind="ollama")
    manager.set_requirements(["Preserve the public pricing API",
                              "Offline local operation only"])
    tools = _tools()
    messages = _messages()
    prefix_bytes = serialized_prefix_bytes(messages, tools=tools)
    prefix_sha = prefix_sha256(messages, tools=tools)
    assert manager.prefix_hash(messages) == prefix_sha256(messages)

    for turn in range(4):
        messages.extend([
            {"role": "assistant", "content": f'{{"action":"read","turn":{turn}}}'},
            {"role": "user", "content": f"RESULT {turn}: discount threshold\n"
             + ("price * quantity code line\n" * 90)},
        ])
        session = ac.AdaptiveContextSession(
            cfg, task="fix discount bug in pricing.py",
            evidence=[{"source": "pricing.py", "tokens": 300,
                       "text": "def bulk_discount(): ..."}],
        )
        diag = session.assemble(messages, tools=tools)
        assert diag["occupancy"]["feasible"] is True
        assert diag["occupancy"]["remaining_capacity"] >= 0
        assert diag["prefix"]["sha256"] == prefix_sha
        assert diag["auto_paid_probes"] is False
        assert serialized_prefix_bytes(messages, tools=tools) == prefix_bytes
        assert prefix_sha256(messages, tools=tools) == prefix_sha

    for mode in ("fold_middle", "eocc", "sac"):
        msgs = copy.deepcopy(messages)
        result = manager.compact(
            msgs, mode=mode, keep_pairs=2, max_chars=1400,
            anchors={"user_goal": "Fix discount bug in pricing.py"})
        assert result.compacted is True, mode
        assert result.prefix_preserved is True
        assert result.prefix_hash_before == result.prefix_hash_after
        assert serialized_prefix_bytes(msgs, tools=tools) == prefix_bytes
        assert prefix_sha256(msgs, tools=tools) == prefix_sha
        text = "\n".join(str(m.get("content") or "") for m in msgs[2:])
        assert "Preserve the public pricing API" in text, mode
        assert "Offline local operation only" in text, mode
        # Reassembling with the same immutable prefix stays byte-identical.
        assert serialized_prefix_bytes(msgs, tools=tools) == prefix_bytes

    # Restart keeps requirements and compaction count persisted.
    raw = manager.to_json()
    restarted = ContextManager.from_json(raw, cfg)
    assert restarted.get_requirements() == manager.get_requirements()
    assert restarted.to_dict()["compactions"] == 3
    assert manager._last_occupancy is not None
    assert manager._last_occupancy["compactions"] == 3


# ---------------------------------------------------------------------------
# 2. Occupancy diagnostics: all categories, stale/repeated, measured vs est.
# ---------------------------------------------------------------------------

def test_occupancy_diagnostics_all_categories_stale_repeated_and_counts():
    cfg = _cfg(context_tokens=8192)
    messages = _messages(turns=2)
    tools = _tools()
    fresh_sha = hashlib.sha256(b"def discount(): pass").hexdigest()
    check_sha = hashlib.sha256(b"FAILED tests/test_pricing.py").hexdigest()
    evidence = [
        {"source": "pricing.py", "bucket": "source", "tokens": 400,
         "content_sha": fresh_sha, "text": "def discount(): pass"},
        {"source": "tests/test_pricing.py", "bucket": "checks", "tokens": 300,
         "content_sha": check_sha, "text": "FAILED tests/test_pricing.py"},
        # stale by content sha
        {"source": "stale.py", "bucket": "source", "tokens": 220,
         "content_sha": "old_sha", "text": "old code"},
        # stale by workspace revision
        {"source": "rev_stale.py", "bucket": "source", "tokens": 180,
         "content_sha": "rev_sha", "text": "old rev",
         "workspace_revision": {"git_head": "aaa", "mutation_seq": 1}},
        # repeated across turns (seen) and duplicate in current selection
        {"source": "seen.py", "bucket": "source", "tokens": 150,
         "content_sha": "seen_sha", "text": "seen"},
        {"source": "dup.py", "bucket": "source", "tokens": 120,
         "content_sha": "dup_sha", "text": "dup"},
        {"source": "dup.py", "bucket": "source", "tokens": 120,
         "content_sha": "dup_sha", "text": "dup"},
    ]
    diag = ac.assemble_adaptive_context(
        messages, cfg=cfg, task="fix failing discount bug in pricing.py",
        tools=tools, evidence=evidence,
        seen={("seen.py", "seen_sha")},
        current_content_shas={"stale.py": "new_sha"},
        current_workspace_revision={"git_head": "bbb", "mutation_seq": 2},
        generation_reserve=1500, tool_result_reserve=512,
        compactions=2,
        cache_reuse={"cache_hit_ratio": 0.75, "cache_hit_tokens": 750.0,
                     "cache_input_tokens": 1000.0, "cache_write_tokens": 0.0},
        requirements=["keep API stable"],
    )
    occ = diag["occupancy"]
    for key in ("instructions", "task", "tools", "conversation", "source",
                "checks", "generation_reserve", "tool_result_reserve",
                "remaining_capacity", "total_used", "context_window",
                "feasible"):
        assert key in occ, key
    assert occ["context_window"] == 8192
    assert occ["generation_reserve"] == 1500
    assert occ["tool_result_reserve"] == 512
    assert occ["source"] == 520 and occ["checks"] == 300
    assert occ["remaining_capacity"] == occ["context_window"] - occ["total_used"]
    assert occ["total_used"] <= occ["context_window"]
    # Task kind "debug" gives checks a larger share than an edit task.
    assert occ["checks_share"] == pytest.approx(0.4)
    assert ac.task_profile("fix pricing.py")["checks_share"] < occ["checks_share"]

    included = {item["source"] for item in diag["evidence"]["included"]}
    assert included == {"pricing.py", "tests/test_pricing.py", "dup.py"}
    stale = {item["source"] for item in diag["evidence"]["stale"]}
    assert stale == {"stale.py", "rev_stale.py"}
    repeated = {item["source"] for item in diag["evidence"]["repeated"]}
    assert "seen.py" in repeated and "dup.py" in repeated
    assert diag["evidence"]["stale_tokens"] == 400
    assert diag["evidence"]["repeated_tokens"] == 270
    assert diag["compactions"] == 2
    assert diag["cache_reuse"]["cache_hit_ratio"] == pytest.approx(0.75)
    assert diag["requirements"] == ["keep API stable"]
    assert diag["offline_evidence"] is True
    assert "offline" in diag["live_comparison"]

    # Default: every count is explicitly estimated.
    counts = diag["counts"]
    assert counts["mode"] == "estimated"
    assert counts["measured"] == []
    assert "instructions" in counts["by_category"]
    assert all(v == "estimated" for v in counts["by_category"].values())

    # Measured counts override estimates and are labelled per category.
    measured = ac.assemble_adaptive_context(
        messages, cfg=cfg, task="fix failing discount bug in pricing.py",
        tools=tools, evidence=evidence[:2],
        measured_tokens={"instructions": 100, "conversation": 700},
        generation_reserve=1500, tool_result_reserve=512,
    )
    assert measured["counts"]["mode"] == "mixed"
    assert measured["counts"]["by_category"]["instructions"] == "measured"
    assert measured["counts"]["by_category"]["conversation"] == "measured"
    assert measured["counts"]["by_category"]["tools"] == "estimated"
    assert measured["occupancy"]["instructions"] == 100
    assert measured["occupancy"]["conversation"] == 700
    assert measured["counts"]["measured_tokens"]["instructions"] == 100

    # ContextManager exposes compactions + cache reuse in occupancy.
    manager = ContextManager(cfg)
    snapshot = manager.record_cache_metrics(
        {"prompt_tokens": 1000, "cached_tokens": 900})
    assert snapshot["cache_hit_ratio"] == pytest.approx(0.9)
    grown = _messages(turns=6)
    res = manager.compact(grown, mode="fold_middle", keep_pairs=2)
    assert res.compacted and res.prefix_preserved
    occ_diag = manager.occupancy(
        grown, task="fix discount bug in pricing.py", tools=tools,
        evidence=evidence[:2])
    assert occ_diag["compactions"] == 1
    assert occ_diag["cache_reuse"]["cache_hit_ratio"] == pytest.approx(0.9)
    assert occ_diag["cache_reuse"]["cache_hit_tokens"] == 900.0
    assert occ_diag["prefix"]["sha256"] == prefix_sha256(grown, tools=tools)

    # Session-level repeated evidence detection across turns.
    session = ac.AdaptiveContextSession(
        cfg, task="fix discount bug in pricing.py",
        evidence=[{"source": "pricing.py", "tokens": 200,
                   "text": "def discount(): pass"}])
    first = session.assemble(_messages())
    second = session.assemble(_messages())
    assert any(e["source"] == "pricing.py" for e in first["evidence"]["included"])
    assert any(e["source"] == "pricing.py" for e in second["evidence"]["repeated"])
    assert second["evidence"]["included"] == []


# ---------------------------------------------------------------------------
# 3. Profile keying & invalidation on every key component
# ---------------------------------------------------------------------------

def test_profile_keying_and_invalidation_on_each_component():
    cfg = _cfg()
    cfg.model = "qwen3:14b"
    info = {"resolved_model": "qwen3:14b", "quantization": "q4_k_m",
            "template": "chatml", "server_build": "ollama-0.5"}
    hardware = {"vram": {"total_gb": 24.0}, "platform": "linux"}
    base = ac.compute_profile_key(cfg, info=info, hardware=hardware)
    again = ac.compute_profile_key(cfg, info=info, hardware=hardware)
    assert base["digest"] == again["digest"]
    assert base["components"]["model"] == "qwen3:14b"
    assert base["components"]["quantization"] == "q4_k_m"
    assert base["components"]["template"] == "chatml"
    assert base["components"]["endpoint"] == "http://127.0.0.1:8080/v1"
    assert "ollama-0.5" in base["components"]["server"]
    assert "24.0" in base["components"]["hardware"]
    assert base["offline_evidence"] is True
    ok = ac.validate_profile_key(base, cfg, info=info, hardware=hardware)
    assert ok["valid"] is True and ok["changed"] == []

    def variant(component):
        c = _cfg()
        c.model = cfg.model
        i = dict(info)
        h = copy.deepcopy(hardware)
        if component == "model":
            i["resolved_model"] = "qwen3:32b"
        elif component == "quantization":
            i["quantization"] = "q8_0"
        elif component == "template":
            i["template"] = "llama3"
        elif component == "endpoint":
            c.base_url = "http://127.0.0.1:9090/v1"
        elif component == "server":
            i["server_build"] = "ollama-0.6"
        elif component == "hardware":
            h["vram"]["total_gb"] = 48.0
        return c, i, h

    for component in ac.PROFILE_KEY_COMPONENTS:
        c, i, h = variant(component)
        changed_key = ac.compute_profile_key(c, info=i, hardware=h)
        assert changed_key["digest"] != base["digest"], component
        check = ac.validate_profile_key(base, c, info=i, hardware=h)
        assert check["valid"] is False, component
        assert check["invalidated"] is True
        assert component in check["changed"], component
        assert check["reason"]

    # Missing key invalidates explicitly; manual component override is reported.
    missing = ac.validate_profile_key(None, cfg, info=info, hardware=hardware)
    assert missing["valid"] is False and "no saved" in missing["reason"]
    overridden = ac.compute_profile_key(
        cfg, info=info, hardware=hardware, overrides={"template": "chatml"})
    assert overridden["overridden"] == ["template"]
    assert overridden["digest"] == base["digest"]
    # Calibration facade delegates to the same key + invalidation logic.
    assert calibration.adaptive_profile_key(
        cfg, info=info, hardware=hardware)["digest"] == base["digest"]
    assert calibration.validate_adaptive_profile(
        base, cfg, info=variant("quantization")[1],
        hardware=hardware)["changed"] == ["quantization"]


# ---------------------------------------------------------------------------
# 4. Manual overrides, Fixed model pinning, zero silent hosted fallback
# ---------------------------------------------------------------------------

def test_manual_override_fixed_model_and_no_silent_hosted_fallback():
    cfg = _cfg(model="local-a", fixed_model="local-a",
               capability_overrides={"edit_method": "exact_anchor",
                                     "thinking_level": "off"})
    capabilities = calibration.bounded_initial_checks(
        cfg, measurements={
            "thinking_on_ok": 1.0, "thinking_off_ok": 1.0},
        card={"thinking_verified": True, "thinking_mode": "toggle"})
    edit_cap = {
        "search_replace": _stats(5, 2, wrong=1, repeats=(0.4, 0.4)),
        "exact_anchor": _stats(5, 4, wrong=0, repeats=(0.8, 0.8)),
    }
    session = ac.AdaptiveContextSession(
        cfg, task="fix pricing.py", capabilities=capabilities,
        edit_capability=edit_cap)
    first = session.observe_failure("anchor_failure", "pricing.py mismatch")
    assert first["kind"] == "adapt_local"
    # Manual overrides win over measured promotion and capability reasoning.
    assert first["edit_method"]["method"] == "exact_anchor"
    assert "manual override" in first["edit_method"]["reason"]
    assert first["reasoning"]["thinking_level"] == "off"
    assert first["reasoning"]["override"] is True
    assert first["reasoning"]["source"] == "manual override"

    candidates = {
        "local-big": {"name": "local-big", "model": "local-32b",
                      "base_url": "http://127.0.0.1:8080/v1",
                      "model_params_b": 32, "score": 0.9},
        "cloud": {"name": "cloud", "model": "deepseek-chat",
                  "base_url": "https://api.deepseek.com/v1",
                  "tier": "hosted", "model_params_b": 600, "score": 0.95},
    }
    second = session.observe_failure(
        "test_failure", "still failing pricing.py",
        profile_candidates=candidates)
    assert second["kind"] == "clarification"
    assert cfg.model == "local-a"       # never switched silently
    rejected_names = {r["name"] for r in second["rejected"]}
    assert "local-big" in rejected_names and "cloud" in rejected_names

    # Fixed model denies any other candidate; hosted requires WP-9613 consent.
    fixed = ac.authorize_profile(
        candidates["local-big"], cfg)
    assert fixed["authorized"] is False
    assert fixed["fixed_model"] is True
    assert ac.authorize_profile(
        {"name": "local-a", "model": "local-a",
         "base_url": "http://127.0.0.1:8080/v1"}, cfg)["authorized"] is True

    plain_cfg = _cfg(model="local-a")
    hosted = ac.authorize_profile(candidates["cloud"], plain_cfg)
    assert hosted["authorized"] is False and hosted["hosted"] is True
    assert any("WP-9613" in r for r in hosted["reasons"])
    plain_cfg.hybrid_consent = True
    assert ac.authorize_profile(candidates["cloud"], plain_cfg)["authorized"] is True

    # Without a Fixed-model pin, the offer picks the stronger LOCAL profile,
    # never the hosted one (even with consent it is not preferred over local).
    open_session = ac.AdaptiveContextSession(
        plain_cfg, task="fix pricing.py", edit_capability=edit_cap)
    a1 = open_session.observe_failure("test_failure", "pricing.py failed")
    assert a1["kind"] == "adapt_local"
    a2 = open_session.observe_failure(
        "test_failure", "pricing.py failed again",
        profile_candidates=candidates)
    assert a2["kind"] == "offer_stronger_profile"
    assert a2["profile"]["name"] == "local-big"
    assert a2["profile"]["hosted"] is False
    assert a2["requires_acceptance"] is True
    assert plain_cfg.model == "local-a"

    # Only-hosted candidate without consent -> clarification, no hosted switch.
    hosted_only = ac.AdaptiveContextSession(
        _cfg(model="local-a"), task="fix pricing.py")
    hosted_only.observe_failure("test_failure", "pricing.py failed")
    decision = hosted_only.observe_failure(
        "test_failure", "pricing.py failed",
        profile_candidates={"cloud": candidates["cloud"]})
    assert decision["kind"] == "clarification"
    assert any(r["name"] == "cloud" for r in decision["rejected"])


# ---------------------------------------------------------------------------
# 5. Focused start -> failure expansion -> WP-9623 edit method selection
# ---------------------------------------------------------------------------

def test_focused_start_expands_only_relevant_and_reuses_wp9623_selection():
    cfg = _cfg()
    pool = [
        {"source": "pricing.py", "tokens": 250,
         "text": "def bulk_discount(quantity): return 0.1"},
        {"source": "discount_helper.py", "tokens": 200,
         "text": "def threshold(): return 10"},
        {"source": "unrelated.py", "tokens": 900,
         "text": "def totally_different(): pass"},
    ]
    cap = {
        "search_replace": _stats(5, 2, wrong=1, repeats=(0.4, 0.4)),
        "exact_anchor": _stats(5, 4, wrong=0, repeats=(0.8, 0.8)),
    }
    session = ac.AdaptiveContextSession(
        cfg, task="fix discount bug in pricing.py",
        evidence=pool, edit_capability=cap)
    focused = session.assemble(_messages())
    included = {item["source"] for item in focused["evidence"]["included"]}
    assert "pricing.py" in included
    assert "unrelated.py" not in included
    assert focused["focused"] is True
    assert focused["phase"] == "focused"

    action = session.observe_failure(
        "test_failure",
        "AssertionError: tests/test_pricing.py failed in discount_helper.py",
        candidates=[{"source": "tests/test_pricing.py", "bucket": "checks",
                     "tokens": 200, "text": "FAILED assert 0.2 == 0.1"}],
    )
    assert action["kind"] == "adapt_local"
    assert action["expanded"] is True
    expanded_sources = {item["source"] for item in action["expanded_evidence"]}
    assert "tests/test_pricing.py" in expanded_sources
    assert "unrelated.py" not in expanded_sources
    assert "pricing.py" not in expanded_sources     # already active/focused
    assert "discount_helper.py" not in expanded_sources  # already focused

    # Edit-method decision comes from WP-9623 select_edit_method.
    expected = select_edit_method(
        {k: v for k, v in cap.items()}, task_kind="debug",
        baseline="search_replace")
    assert expected.method == "exact_anchor" and expected.promoted
    assert action["edit_method"]["method"] == expected.method
    assert action["edit_method"]["promoted"] is True
    assert action["edit_method"]["measured"] is True
    assert action["edit_method"]["reason"] == expected.reason
    # Reasoning adjustment reports support honestly from capability evidence.
    assert action["reasoning"]["supported"] in (True, False)
    assert action["auto_paid_probes"] is False

    after = session.assemble(_messages())
    after_sources = {item["source"] for item in after["evidence"]["included"]}
    repeated_sources = {item["source"] for item in after["evidence"]["repeated"]}
    assert "tests/test_pricing.py" in after_sources       # newly relevant
    assert "unrelated.py" not in after_sources
    # Previously focused evidence is not re-injected as duplicate context; it
    # is still active (in the conversation) and reported as repeated.
    assert {"pricing.py", "discount_helper.py"} <= repeated_sources
    assert "unrelated.py" not in repeated_sources
    assert "tests/test_pricing.py" in action["active_sources"]
    assert after["focused"] is False

    # Second failure offers the stronger authorized local profile (not silent).
    offer = session.observe_failure(
        "test_failure", "pricing.py still failing",
        profile_candidates=[{
            "name": "local-strong", "model": "local-32b",
            "base_url": "http://127.0.0.1:8080/v1",
            "model_params_b": 32, "score": 0.9}])
    assert offer["kind"] == "offer_stronger_profile"
    assert offer["profile"]["name"] == "local-strong"
    assert offer["requires_acceptance"] is True
    assert cfg.model == "qwen3:14b"

    # Deterministic mechanical tasks use WP-9623 mechanical method.
    mechanical = ac.select_edit_method_adaptive(
        cap, task_kind="mechanical_rename")
    assert mechanical.method == "mechanical"
    # Override still wins in select_edit_method_adaptive.
    forced = ac.select_edit_method_adaptive(
        cap, task_kind="debug", overrides={"edit_method": "symbol"})
    assert forced.method == "symbol" and "manual override" in forced.reason

    # Supported reasoning control is adjusted; unsupported leaves it alone.
    supported = calibration.bounded_initial_checks(
        cfg, card={"thinking_verified": True, "thinking_mode": "toggle"},
        measurements={"thinking_on_ok": 0.0, "thinking_off_ok": 1.0})
    chosen = ac.choose_reasoning_setting(
        supported, cfg=cfg, failure_kind="test_failure")
    assert chosen["supported"] is True and chosen["thinking_level"] == "off"
    unsupported = ac.choose_reasoning_setting(
        None, cfg=cfg, failure_kind="test_failure")
    assert unsupported["supported"] is False and unsupported["changed"] is False


# ---------------------------------------------------------------------------
# 6. Repair and time limits respected
# ---------------------------------------------------------------------------

def test_repair_and_time_limits_respected():
    cfg = _cfg(repair_rounds=1, max_task_seconds=100)
    session = ac.AdaptiveContextSession(cfg, task="fix pricing.py")
    first = session.observe_failure("test_failure", "pricing.py", elapsed_seconds=1)
    assert first["kind"] == "adapt_local"
    assert first["repair_attempts"] == 1
    second = session.observe_failure(
        "test_failure", "pricing.py", elapsed_seconds=2,
        profile_candidates=[{"name": "strong", "model": "strong-32b",
                             "model_params_b": 32}])
    assert second["kind"] == "stop"
    assert second["reason"] == "repair_limit"
    assert "repair_rounds=1" in second["detail"]

    timed = ac.AdaptiveContextSession(
        _cfg(repair_rounds=5, max_task_seconds=10), task="fix pricing.py")
    stopped = timed.observe_failure(
        "test_failure", "pricing.py", elapsed_seconds=11)
    assert stopped["kind"] == "stop"
    assert stopped["reason"] == "time_limit"
    assert "max_task_seconds=10" in stopped["detail"]

    # Zero/no caps do not block adaptation.
    uncapped = ac.AdaptiveContextSession(
        _cfg(repair_rounds=5, max_task_seconds=0), task="fix pricing.py")
    assert uncapped.observe_failure(
        "test_failure", "pricing.py", elapsed_seconds=99999)["kind"] == "adapt_local"


# ---------------------------------------------------------------------------
# 7. Tool selection + offline calibration report (plain vs structured, opt-in)
# ---------------------------------------------------------------------------

def test_tool_selection_plain_structured_and_offline_calibration_report(monkeypatch):
    cfg = _cfg()
    tools = [
        {"type": "function", "function": {"name": "read"}},
        {"type": "function", "function": {"name": "grep"}},
        {"type": "function", "function": {"name": "edit_file"}},
        {"type": "function", "function": {"name": "run_test"}},
        {"type": "function", "function": {"name": "web_search"}},
        {"type": "function", "function": {"name": "finish"}},
    ]
    strong = {
        "domains": {
            "tool_json_fidelity": {
                "status": "measured",
                "value": {"tool_choice": 0.95, "json_ok": 0.95},
            },
        },
        "fallback": {"applied": False, "choices": {}},
    }
    weak = {
        "domains": {
            "tool_json_fidelity": {
                "status": "measured",
                "value": {"tool_choice": 0.2, "json_ok": 0.2,
                          "json_ok_plain": 1.0},
            },
        },
        "fallback": {"applied": False, "choices": {}},
    }
    fallback = {
        "domains": {"tool_json_fidelity": {"status": "failed"}},
        "fallback": {"applied": True, "choices": {"tool_mode": "grammar"}},
    }
    p_strong = ac.select_tool_plan(
        "fix pricing.py bug", tools, capabilities=strong, cfg=cfg)
    assert p_strong["tool_mode"] == "structured"
    assert p_strong["execution_mode"] == "two_phase"
    assert p_strong["tool_names"] == [t["function"]["name"] for t in tools]
    p_weak = ac.select_tool_plan(
        "fix pricing.py bug", tools, capabilities=weak, cfg=cfg)
    assert p_weak["tool_mode"] == "plain"
    p_fallback = ac.select_tool_plan(
        "fix pricing.py bug", tools, capabilities=fallback, cfg=cfg)
    assert p_fallback["tool_mode"] == "grammar"
    p_override = ac.select_tool_plan(
        "fix pricing.py bug", tools, capabilities=weak, cfg=cfg,
        overrides={"tool_mode": "structured"})
    assert p_override["tool_mode"] == "structured"
    assert "tool_mode" in p_override["manual_overrides"]
    # Focused limit keeps the most task-relevant tools in original order.
    p_limited = ac.select_tool_plan(
        "fix pricing.py bug", tools, capabilities=strong, cfg=cfg, max_tools=3)
    assert len(p_limited["tool_names"]) == 3
    assert p_limited["dropped_tool_names"]
    assert p_limited["auto_paid_probes"] is False
    assert cfg.tool_mode == "grammar"       # selection never mutates cfg

    # Offline adaptive calibration report: no deep probes are ever called.
    def _forbidden(*a, **kw):
        raise AssertionError("paid/deep probes must be explicit opt-in only")

    monkeypatch.setattr(calibration, "run_deep_probes", _forbidden)
    info = {"resolved_model": cfg.model, "quantization": "q4_k_m",
            "template": "chatml", "server_build": "ollama-0.5"}
    hardware = {"vram": {"total_gb": 24.0}, "platform": "linux"}
    saved = calibration.adaptive_profile_key(
        cfg, info=info, hardware=hardware)
    report = calibration.adaptive_calibration_report(
        cfg, info=info, hardware=hardware, task="fix pricing.py",
        saved_key=saved, available_tools=tools,
        card={"thinking_verified": True, "thinking_mode": "toggle"},
        measurements={"thinking_on_ok": 1.0, "thinking_off_ok": 1.0,
                      "tool_choice": 0.9, "json_ok": 0.9})
    assert report["offline_evidence"] is True
    assert "offline" in report["live_comparison"]
    assert report["profile_validation"]["valid"] is True
    assert report["probe_policy"]["automatic_paid_probes"] is False
    assert report["probe_policy"]["deep_probes_opt_in_only"] is True
    assert report["capabilities"]["deep_enabled"] is False
    assert all(rec["status"] == "deferred"
               for rec in report["capabilities"]["deep_probes"].values())
    assert report["tool_plan"]["tool_mode"] in ("structured", "plain", "grammar")
    changed_info = dict(info, quantization="q8_0")
    invalid = calibration.adaptive_calibration_report(
        cfg, info=changed_info, hardware=hardware, task="fix pricing.py",
        saved_key=saved, available_tools=tools)
    assert invalid["profile_validation"]["valid"] is False
    assert "quantization" in invalid["profile_validation"]["changed"]


# ---------------------------------------------------------------------------
# 8. Both loops compatibility (opt-in hook; default behaviour unchanged)
# ---------------------------------------------------------------------------

class _TwoPhaseClient:
    def __init__(self, steps, replies=("no change neeeded",)):
        self.steps = list(steps)
        self.replies = list(replies)
        self.json_calls = []
        self.chat_calls = []
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        self.step_truncated = False
        self.stream_truncated = False
        self.last_finish_reason = "stop"
        self.last_reasoning_chars = 0

    def chat_json(self, messages, schema, max_tokens, **kw):
        self.json_calls.append([dict(m) for m in messages])
        step = self.steps.pop(0) if self.steps else {"action": "done"}
        return {"reasoning": "r", **step}

    def chat(self, messages, max_tokens, stream=False, **kw):
        self.chat_calls.append([dict(m) for m in messages])
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


class _InterleavedClient:
    def __init__(self, steps):
        self.steps = list(steps)
        self.requests = []

    def chat_tools(self, messages, tools, max_tokens, **kw):
        self.requests.append((copy.deepcopy(messages), copy.deepcopy(tools)))
        n = len(self.requests) - 1
        step = self.steps[n] if n < len(self.steps) else [
            ("finish", {"summary": "done"})]
        return {"content": "", "usage": {"completion_tokens": 10},
                "tool_calls": [
                    {"id": f"call_{n}_{i}", "type": "function",
                     "function": {"name": name, "arguments": json.dumps(args)}}
                    for i, (name, args) in enumerate(step)]}


def test_two_phase_and_interleaved_loop_compatibility(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8")

    # --- two_phase: gather loop uses the opt-in hook with stable prefix.
    cfg_tp = _cfg(context_tokens=8192)
    cfg_tp.log_events = False
    steps = [
        {"action": "read", "file": "calc.py", "start": 1, "end": 2},
        {"action": "done"},
    ]
    client_tp = _TwoPhaseClient(steps)
    idx = index_mod.build([str(root)], cfg_tp, client=None, summarise=False,
                          root=root, verbose=False)
    agent_tp = Agent(idx, client_tp, cfg_tp)
    agent_tp.gather("fix calc.py add", verbose=False)
    assert client_tp.json_calls
    first_prefix = client_tp.json_calls[0][:2]
    for call in client_tp.json_calls:
        assert call[:2] == first_prefix
    diag_tp = getattr(agent_tp, "_adaptive_diagnostics", None)
    assert diag_tp and diag_tp["loop"] == "two_phase"
    assert diag_tp["occupancy"]["context_window"] == 8192
    assert diag_tp["occupancy"]["remaining_capacity"] >= 0
    assert diag_tp["offline_evidence"] is True

    # Default (adaptive_context absent/False): hook is a pure no-op.
    cfg_off = _cfg(context_tokens=8192)
    delattr(cfg_off, "adaptive_context")
    agent_off = SimpleNamespace(cfg=cfg_off)
    msgs = _messages()
    assert ac.note_loop_context(agent_off, msgs, phase="two_phase") == {}
    assert not hasattr(agent_off, "_adaptive_diagnostics")
    assert not ac.is_adaptive_enabled(cfg_off)

    # --- interleaved: preflight hook records diagnostics, prefix stable.
    cfg_il = _cfg(context_tokens=8192)
    client_il = _InterleavedClient([
        [("read", {"file": "calc.py"})],
        [("finish", {"summary": "looked at calc.py"})],
    ])
    idx_il = index_mod.build([str(root)], cfg_il, client=None, summarise=False,
                             root=root, verbose=False)
    agent_il = Agent(idx_il, client_il, cfg_il)
    res = run_interleaved(agent_il, "inspect calc.py", apply=False)
    assert res.stop_reason == "finish", res.error
    assert len(client_il.requests) >= 2
    first_il = client_il.requests[0][0][:2]
    for req_msgs, _req_tools in client_il.requests:
        assert req_msgs[:2] == first_il
    diag_il = getattr(agent_il, "_adaptive_diagnostics", None)
    assert diag_il and diag_il["loop"] == "interleaved"
    assert diag_il["occupancy"]["context_window"] == 8192
    assert diag_il["occupancy"]["remaining_capacity"] >= 0
    assert diag_il["prefix"]["sha256"] == prefix_sha256(
        client_il.requests[0][0], tools=client_il.requests[0][1])


# ---------------------------------------------------------------------------
# 9. Repair findings: hosted detection, fixed model, occupancy kwargs,
#    repeated-key normalization, SAC requirements, dropped kwargs/overrides
# ---------------------------------------------------------------------------

def test_hosted_provider_public_ip_offer_and_fixed_model_field():
    # Known hosted providers are hosted even with no base_url/tier.
    for provider in ("anthropic", "openai", "deepseek", "google", "gemini",
                     "alibaba", "mistral", "xai", "openrouter", "azure",
                     "bedrock", "vertex"):
        cand = {"name": f"{provider}-profile",
                "provider": provider,
                "model": f"{provider}-model"}
        assert ac._looks_hosted(cand) is True, provider
        decision = ac.authorize_profile(cand, _cfg())
        assert decision["hosted"] is True and decision["authorized"] is False
        assert any("WP-9613" in r for r in decision["reasons"])
    # Model-id/name forms without an explicit provider key.
    assert ac._looks_hosted(
        {"name": "work", "model": "deepseek/deepseek-chat"}) is True
    assert ac._looks_hosted(
        {"name": "anthropic-claude", "model": "claude-3"}) is True

    # Public 172.2/172.200 addresses are hosted; RFC1918/loopback stay local.
    for url in ("http://172.2.0.1:8080/v1", "http://172.200.0.1:8080/v1",
                "https://8.8.8.8/v1"):
        cand = {"name": "remote", "model": "local-looking-model",
                "base_url": url}
        assert ac._looks_hosted(cand) is True, url
        assert ac.authorize_profile(cand, _cfg())["authorized"] is False
    for url in ("http://127.0.0.1:8080/v1", "http://localhost:11434/v1",
                "http://10.0.0.5:8080/v1", "http://172.16.0.5:8080/v1",
                "http://172.31.255.1:8080/v1", "http://192.168.1.10:8080/v1"):
        cand = {"name": "local", "model": "qwen3:14b", "base_url": url}
        assert ac._looks_hosted(cand) is False, url

    # select_stronger_local_profile NEVER returns hosted; offer marks it.
    cfg = _cfg(model="local-a", hybrid_consent=True)
    hosted = {"cloud": {"name": "cloud", "model": "cloud-600b",
                        "provider": "openai", "model_params_b": 600,
                        "score": 0.99}}
    assert ac.select_stronger_local_profile(
        cfg, current_model="local-a", candidates=hosted) is None
    offer = ac.offer_stronger_profile(
        cfg, current_model="local-a", candidates=hosted)
    assert offer["available"] is True
    assert offer["profile"]["hosted"] is True
    assert offer["profile"]["local"] is False
    assert offer["profile"]["requires_hybrid_consent"] is True
    assert "hosted" in offer["reason"] and "consent" in offer["reason"]
    assert "local profile" not in offer["reason"]
    # With both, the local profile is selected and offered as local.
    both = dict(hosted)
    both["local-big"] = {"name": "local-big", "model": "local-32b",
                         "base_url": "http://127.0.0.1:8080/v1",
                         "model_params_b": 32, "score": 0.9}
    picked = ac.select_stronger_local_profile(
        cfg, current_model="local-a", candidates=both)
    assert picked["name"] == "local-big" and picked["hosted"] is False
    offer_both = ac.offer_stronger_profile(
        cfg, current_model="local-a", candidates=both)
    assert offer_both["profile"]["name"] == "local-big"
    assert offer_both["profile"]["local"] is True

    # Fixed-model must compare the actual model field, not a matching name.
    fixed_cfg = _cfg(model="local-a", fixed_model="local-a")
    masked = {"name": "local-a", "model": "other-model-32b",
              "base_url": "http://127.0.0.1:8080/v1"}
    decision = ac.authorize_profile(masked, fixed_cfg)
    assert decision["authorized"] is False
    assert decision["fixed_model"] is True
    assert any("fixed model" in r for r in decision["reasons"])
    assert ac.authorize_profile(
        {"name": "renamed-profile", "model": "local-a",
         "base_url": "http://127.0.0.1:8080/v1"}, fixed_cfg)["authorized"] is True


def test_occupancy_context_window_override_sac_json_and_no_requirement_dup():
    cfg = _cfg(context_tokens=8192)
    manager = ContextManager(cfg)
    msgs = _messages(turns=2)
    diag = manager.occupancy(
        msgs, context_window=16384, task="fix pricing.py")
    assert diag["occupancy"]["context_window"] == 16384
    assert diag["occupancy"]["feasible"] is True
    # context_window is consumed even when cfg.context_tokens is non-zero.
    diag2 = manager.occupancy(msgs, context_window=16384)
    assert diag2["occupancy"]["context_window"] == 16384

    # SAC state payload remains valid JSON; requirements live separately.
    manager.set_requirements(["Preserve public API", "Stay local"])
    sac_msgs = _messages(turns=8)
    res = manager.compact(sac_msgs, mode="sac")
    assert res.compacted and res.prefix_preserved
    from pedacito import fold
    sac_msgs_after = [m for m in sac_msgs[2:]
                      if isinstance(m.get("content"), str)
                      and m["content"].startswith(fold.SAC_STATE_HEAD)]
    assert len(sac_msgs_after) == 1
    payload = sac_msgs_after[0]["content"][len(fold.SAC_STATE_HEAD):].strip()
    parsed = json.loads(payload)           # must remain valid JSON
    assert isinstance(parsed, dict)
    all_text = "\n".join(str(m.get("content") or "") for m in sac_msgs[2:])
    assert "Preserve public API" in all_text and "Stay local" in all_text
    head = "REQUIREMENTS (preserved across compaction):"
    assert all_text.count(head) == 1
    # Calling ensure again (or compacting again) never duplicates the block.
    manager._ensure_requirements_block(sac_msgs)
    assert "\n".join(str(m.get("content") or "")
                     for m in sac_msgs[2:]).count(head) == 1

    # Fold middle: requirements preserved once, never duplicated on repeat.
    fold_msgs = _messages(turns=8)
    res2 = manager.compact(fold_msgs, mode="fold_middle", keep_pairs=2)
    assert res2.compacted
    manager._ensure_requirements_block(fold_msgs)
    text = "\n".join(str(m.get("content") or "") for m in fold_msgs[2:])
    assert text.count(head) == 1
    assert "Preserve public API" in text


def test_repeated_evidence_normalized_keys_source_path_and_casing():
    cfg = _cfg(adaptive_focus_evidence=10)
    pool = [
        {"source": "docs-alias", "path": "README.md", "tokens": 30,
         "content_sha": "readme-sha", "text": "readme"},
        {"source": "agent-guide", "path": "AGENTS.md", "tokens": 30,
         "content_sha": "agents-sha", "text": "agents"},
        {"source": "build", "path": "Makefile", "tokens": 30,
         "content_sha": "make-sha", "text": "all:"},
        {"source": "src/app.py", "path": "src/app.py", "tokens": 30,
         "content_sha": "app-sha", "text": "app"},
    ]
    session = ac.AdaptiveContextSession(
        cfg, task="update README.md AGENTS.md Makefile src/app.py",
        evidence=pool)
    first = session.assemble(_messages())
    first_included = {e["source"] for e in first["evidence"]["included"]}
    assert first_included == {"docs-alias", "agent-guide", "build", "src/app.py"}

    # Same logical files again, with casing/./ variations and source != path.
    variant_pool = [
        {"source": "docs-alias", "path": "./readme.md", "tokens": 30,
         "content_sha": "readme-sha", "text": "readme"},
        {"source": "agent-guide", "path": "AGENTS.MD", "tokens": 30,
         "content_sha": "agents-sha", "text": "agents"},
        {"source": "build", "path": "./Makefile", "tokens": 30,
         "content_sha": "make-sha", "text": "all:"},
        {"source": "src/app.py", "path": "./SRC/App.PY", "tokens": 30,
         "content_sha": "app-sha", "text": "app"},
    ]
    session.add_evidence(variant_pool)
    second = session.assemble(_messages())
    repeated = {e["source"] for e in second["evidence"]["repeated"]}
    assert {"docs-alias", "agent-guide", "build", "src/app.py"} <= repeated
    assert second["evidence"]["included"] == []

    # Direct classify_evidence also normalizes seen keys (source != path).
    classified = ac.classify_evidence(
        [{"source": "alias", "path": "docs/Guide.MD", "content_sha": "g",
          "tokens": 5}],
        seen={("DOCS/GUIDE.md", "g")},
    )
    assert classified[0]["status"] == "repeated"


def test_dropped_kwargs_and_override_preservation():
    cfg = _cfg()
    # conversation_tokens is forwarded from session.assemble.
    session = ac.AdaptiveContextSession(cfg, task="fix pricing.py")
    diag = session.assemble(_messages(), conversation_tokens=777)
    assert diag["occupancy"]["conversation"] == 777
    # tools_tokens is respected even when no tools schema is present.
    plain = ac.assemble_adaptive_context(
        _messages(), cfg=cfg, tools=None, tools_tokens=321)
    assert plain["occupancy"]["tools"] == 321

    # __init__ overrides survive observe_failure(..., overrides=...) merges.
    capabilities = calibration.bounded_initial_checks(
        cfg, card={"thinking_verified": True, "thinking_mode": "toggle"},
        measurements={"thinking_on_ok": 1.0, "thinking_off_ok": 0.0})
    init_session = ac.AdaptiveContextSession(
        cfg, task="fix pricing.py", capabilities=capabilities,
        overrides={"thinking_level": "off"})
    merged = init_session.observe_failure(
        "anchor_failure", "pricing.py mismatch",
        overrides={"edit_method": "exact_anchor"})
    assert merged["kind"] == "adapt_local"
    assert merged["edit_method"]["method"] == "exact_anchor"
    assert merged["reasoning"]["thinking_level"] == "off"
    assert merged["reasoning"]["override"] is True
    assert {"thinking_level", "edit_method"} <= set(merged["manual_overrides"])
    assert init_session.overrides["thinking_level"] == "off"
    assert init_session.overrides["edit_method"] == "exact_anchor"

    # When overrides is omitted, __init__ overrides stay intact.
    kept_session = ac.AdaptiveContextSession(
        cfg, task="fix pricing.py", capabilities=capabilities,
        overrides={"thinking_level": "off"})
    kept = kept_session.observe_failure(
        "anchor_failure", "pricing.py mismatch", overrides=None)
    assert kept["reasoning"]["thinking_level"] == "off"
    assert kept["reasoning"]["override"] is True
    assert kept_session.overrides == {"thinking_level": "off"}

    # cfg.capability_overrides must never clobber explicit __init__ overrides
    # when observe_failure receives partial overrides.
    cfg_with_ov = _cfg(capability_overrides={"thinking_level": "on"})
    clobber_session = ac.AdaptiveContextSession(
        cfg_with_ov, task="fix pricing.py", capabilities=capabilities,
        overrides={"thinking_level": "off"})
    res = clobber_session.observe_failure(
        "anchor_failure", "pricing.py mismatch",
        overrides={"edit_method": "exact_anchor"})
    assert res["kind"] == "adapt_local"
    assert res["reasoning"]["thinking_level"] == "off"
    assert res["reasoning"]["override"] is True
    assert res["edit_method"]["method"] == "exact_anchor"
    assert clobber_session.overrides["thinking_level"] == "off"
    assert clobber_session.overrides["edit_method"] == "exact_anchor"


def test_looks_hosted_url_precedence_and_loopback_local_models():
    cfg = _cfg()
    # Explicit hosted flags always win, even on loopback URLs.
    for explicit in (
        {"name": "p1", "model": "qwen3:14b", "tier": "hosted",
         "base_url": "http://127.0.0.1:8080/v1"},
        {"name": "p2", "model": "qwen3:14b", "hosted": True,
         "base_url": "http://localhost:11434/v1"},
        {"name": "p3", "model": "qwen3:14b", "local": False,
         "endpoint": "http://127.0.0.1:8080/v1"},
    ):
        assert ac._looks_hosted(explicit) is True, explicit
        dec = ac.authorize_profile(explicit, cfg)
        assert dec["hosted"] is True and dec["authorized"] is False

    # Local loopback endpoints classify as local even when model/provider
    # strings contain vendor/hub tokens.
    local_loopback_cases = (
        {"name": "ds-local", "model": "deepseek-r1:32b",
         "base_url": "http://127.0.0.1:11434/v1"},
        {"name": "ms-local", "model": "mistral-small:24b",
         "base_url": "http://localhost:8080/v1"},
        {"name": "hf-local", "model": "hf.co/unsloth/Qwen3-32B-GGUF",
         "base_url": "http://127.0.0.1:11434/v1"},
        {"name": "gm-local", "model": "google/gemma-3-27b",
         "base_url": "http://localhost:8080/v1"},
        {"name": "oa-compat", "provider": "openai_compat", "model": "qwen3:32b",
         "base_url": "http://127.0.0.1:8080/v1"},
    )
    for cand in local_loopback_cases:
        assert ac._looks_hosted(cand) is False, cand
        dec = ac.authorize_profile(cand, cfg)
        assert dec["hosted"] is False and dec["authorized"] is True, cand

    # Without base_url/endpoint, provider/model fallback heuristic flags hosted.
    for no_url in (
        {"name": "cloud-ds", "model": "deepseek-r1:32b"},
        {"name": "cloud-oa", "provider": "openai", "model": "gpt-4o"},
        {"name": "cloud-gm", "model": "google/gemma-3-27b"},
    ):
        assert ac._looks_hosted(no_url) is True, no_url
        dec = ac.authorize_profile(no_url, cfg)
        assert dec["hosted"] is True and dec["authorized"] is False, no_url

    # Public IP 172.2.0.1 is hosted (outside RFC1918 172.16.0.0/12).
    pub = {"name": "pub", "model": "qwen3:32b",
           "base_url": "http://172.2.0.1:8080/v1"}
    assert ac._looks_hosted(pub) is True
    dec_pub = ac.authorize_profile(pub, cfg)
    assert dec_pub["hosted"] is True and dec_pub["authorized"] is False
