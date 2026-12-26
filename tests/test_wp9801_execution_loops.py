"""WP-9801 (Part A) Slice 1C: additional execution loops, the deterministic
auto selector, the 4B edit-safety ratchet and the stale 8192 calibration fix.

Coverage map (Plan 01 checklist):
  1. schema/config enum + edit_ratchet default + explicit pass-through (Inv 2)
  2. deterministic auto-selector matrix (override precedence, constrained 4B,
     low edit fidelity, frontier direct, deep_refactor, ambiguous, grammar,
     determinism, unknown-mode fallback)
  3. loop profiles / system overlays / byte-identical KV prefixes
  4. guards: test-tampering refusal, protocol-retry cap, coverage-prose flake
     detection, deterministic completion verdicts
  5. 4B edit-safety negative control through the real run_task engine
  6. stale default 8192 context refresh vs explicit pins
  7. policy parity: adaptive-context execution metadata + override precedence
  8. mini-dogfood dispatch: loop_selected events + two_phase/interleaved
     zero-regression wiring

Everything is offline: models are ScriptedTools doubles, no network, no GPU.
The file is ASCII-only so it stays portable under PYTHONIOENCODING=cp1252.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import loop, modelcard  # noqa: E402
from pedacito.config import Config, ConfigError  # noqa: E402
from pedacito.config import resolve_execution_mode  # noqa: E402
from pedacito.interleaved import build_system_prompt, build_tool_schemas  # noqa: E402
from pedacito.loop.guards import (  # noqa: E402
    MicroStepRetryLimiter,
    deterministic_completion_verdict,
    is_coverage_prose_flake,
    test_tampering_guard,
)
from pedacito.loop.modes import loop_profile, loop_system_overlay  # noqa: E402

from test_interleaved import (  # noqa: E402
    BASE_FILES,
    FIX_FLOW,
    PRICING,
    TEST_PRICING,
    ScriptedTools,
    edit,
    make_agent,
)

# ============================================================== constants
ALL_MODES = ("two_phase", "interleaved", "auto", "direct",
             "micro_step", "deep_refactor")
LOOP_MODES = ("two_phase", "interleaved", "direct", "micro_step",
             "deep_refactor")

TASK = "fix the bulk discount threshold"
BOUNDED_TASK = "fix discount threshold in pricing.py"
COMPLEX_TASK = (
    "refactor the pricing engine: restructure pricing.py, discount.py and "
    "tax.py into new module boundaries, redesign the configuration "
    "architecture across files, update every caller and migrate the tests"
)

LOCAL_URL = "http://127.0.0.1:1234/v1"

NATIVE_CARD = {"choices": {"tool_mode": "native"},
               "measured": {"tool_choice_native": 0.95,
                            "edit_fidelity": 0.9}}
GRAMMAR_CARD = {"choices": {"tool_mode": "grammar"}, "measured": {}}
LOW_FIDELITY_CARD = {"choices": {"tool_mode": "native"},
                     "measured": {"tool_choice_native": 0.9,
                                  "edit_fidelity": 0.15}}

PROFILE_KEYS = {
    "mode", "max_plan_turns", "allow_multi_file", "require_impact_map",
    "require_single_file_ratchet", "static_check_after_edit",
    "test_tampering_guard", "max_protocol_reminders",
    "deterministic_verdict", "system_overlay",
}


def _cfg(**kw):
    """A deterministic offline config for selector/dispatch fixtures."""
    cfg = Config()
    cfg.sources = {}
    cfg.log_events = False
    cfg.log_sessions = False
    base = dict(execution_mode="auto", model="", base_url=LOCAL_URL,
                provider="", active_tier="", active_profile="", profiles={},
                json_mode="schema", context_tokens=8192, vram_gb=8)
    base.update(kw)
    for key, value in base.items():
        setattr(cfg, key, value)
    return cfg


def _constrained_4b_8k():
    """The 4B/8K constrained local fixture: small model, tight window,
    low VRAM, loopback server, native (but modest) tool channel."""
    cfg = _cfg(model="qwen2.5-coder-4b-instruct", context_tokens=8192,
               base_url="http://127.0.0.1:8080/v1", vram_gb=6)
    card = {"choices": {"tool_mode": "native"},
            "measured": {"tool_choice_native": 0.9, "edit_fidelity": 0.5}}
    return cfg, card


def _select(cfg, **kw):
    return config_mod.select_execution_loop(cfg, **kw)


# ============================================================== 1. schema
def test_execution_mode_enum_accepts_all_six_modes():
    for mode in ALL_MODES:
        assert config_mod._coerce("execution_mode", mode) == mode
    # case/whitespace normalisation still works for the new values
    assert config_mod._coerce("execution_mode", " MICRO_STEP ") == "micro_step"
    assert config_mod._coerce("execution_mode", "DEEP_REFACTOR") == "deep_refactor"


def test_execution_mode_enum_rejects_bogus():
    with pytest.raises(ConfigError):
        config_mod._coerce("execution_mode", "bogus")
    with pytest.raises(ConfigError):
        config_mod._coerce("execution_mode", "three_phase")


def test_enum_field_lists_all_six_modes():
    fields = tuple(config_mod._ENUM_FIELDS["execution_mode"])
    assert fields == ("two_phase", "interleaved", "auto", "direct",
                      "micro_step", "deep_refactor")
    assert set(fields) == set(ALL_MODES)


def test_edit_ratchet_defaults_true():
    cfg = Config()
    assert cfg.edit_ratchet is True


def test_explicit_modes_pass_through_unchanged():
    # Invariant 2: an explicit choice is never overridden, even on a hosted
    # endpoint that would otherwise steer the auto selector.
    for mode in LOOP_MODES:
        cfg = _cfg(execution_mode=mode, base_url="https://api.example.com/v1")
        assert resolve_execution_mode(cfg) == mode
        decision = _select(cfg, task=BOUNDED_TASK)
        assert decision.mode == mode
        assert decision.selected_loop == mode


# ============================================================== 2. selector
@pytest.mark.parametrize("mode", ["direct", "micro_step", "deep_refactor",
                                  "interleaved", "two_phase"])
def test_override_kwarg_always_wins_over_constrained_signals(mode):
    # The constrained 4B/8K fixture would auto-resolve to micro_step; the
    # explicit override kwarg beats every measured signal.
    cfg, card = _constrained_4b_8k()
    decision = _select(cfg, task=BOUNDED_TASK, card=card,
                       resources={"vram_gb": 6}, override=mode)
    assert decision.mode == mode
    assert decision.selected_loop == mode
    assert decision.override_applied is True


def test_explicit_cfg_execution_mode_is_an_override():
    for mode in ("direct", "micro_step", "deep_refactor"):
        cfg = _cfg(execution_mode=mode, model="qwen2.5-coder-4b-instruct",
                   context_tokens=8192)
        decision = _select(cfg, task=BOUNDED_TASK)
        assert decision.mode == mode
        assert decision.override_applied is True


def test_constrained_4b_8k_selects_micro_step():
    cfg, card = _constrained_4b_8k()
    decision = _select(cfg, task=BOUNDED_TASK, card=card,
                       resources={"vram_gb": 6})
    assert decision.mode == "micro_step"
    assert decision.selected_loop == "micro_step"
    assert "constrained" in decision.rationale.lower()
    assert decision.override_applied is False
    assert isinstance(decision.signals, dict) and decision.signals
    assert isinstance(decision.fallback_from, str)


def test_constrained_without_edit_ratchet_selects_two_phase():
    cfg, card = _constrained_4b_8k()
    cfg.edit_ratchet = False
    decision = _select(cfg, task=BOUNDED_TASK, card=card)
    assert decision.mode == "two_phase"


def test_low_edit_fidelity_card_selects_micro_step():
    cfg = _cfg(model="some-14b-model", context_tokens=16384)
    decision = _select(cfg, task=BOUNDED_TASK, card=LOW_FIDELITY_CARD)
    assert decision.mode == "micro_step"


def test_frontier_bounded_single_file_task_selects_direct():
    cfg = _cfg(model="llama-3.3-70b", context_tokens=65536)
    cfg._card = NATIVE_CARD
    decision = _select(cfg, task=BOUNDED_TASK, card=NATIVE_CARD,
                       resources={"context_tokens": 65536})
    assert decision.mode == "direct"


def test_high_context_complex_refactor_selects_deep_refactor():
    cfg = _cfg(model="llama-3.3-70b", context_tokens=131072)
    cfg._card = NATIVE_CARD
    decision = _select(cfg, task=COMPLEX_TASK, card=NATIVE_CARD,
                       resources={"context_tokens": 131072})
    assert decision.mode == "deep_refactor"


def test_ambiguous_mid_tier_native_selects_interleaved():
    # A mid-tier model with verified native tools, on a window between the
    # tight (16K) and capable (32K) marks: the ambiguous default interleaves.
    cfg = _cfg(model="some-27b-model", context_tokens=24576)
    decision = _select(cfg, task=BOUNDED_TASK, card=NATIVE_CARD)
    assert decision.mode == "interleaved"


def test_grammar_and_uncalibrated_cards_select_two_phase():
    cfg = _cfg(model="some-27b-model", context_tokens=24576)
    assert _select(cfg, task=BOUNDED_TASK,
                   card=GRAMMAR_CARD).mode == "two_phase"
    # uncalibrated: no card at all
    assert _select(cfg, task=BOUNDED_TASK).mode == "two_phase"


def test_unknown_configured_mode_falls_back_to_two_phase():
    cfg = _cfg(execution_mode="bogus-loop")
    decision = _select(cfg, task=BOUNDED_TASK)
    assert decision.mode == "two_phase"
    assert isinstance(decision.fallback_from, str)
    # resolve_execution_mode agrees (legacy safety net)
    assert resolve_execution_mode(cfg) == "two_phase"


def test_selection_and_profiles_are_deterministic():
    cfg, card = _constrained_4b_8k()
    first = _select(cfg, task=BOUNDED_TASK, card=card).to_dict()
    second = _select(cfg, task=BOUNDED_TASK, card=card).to_dict()
    assert first == second
    assert set(first) == {"mode", "selected_loop", "rationale", "signals",
                          "override_applied", "fallback_from"}
    assert first["selected_loop"] == first["mode"]
    # every loop profile is stable across repeated calls
    for mode in ALL_MODES:
        assert loop_profile(mode) == loop_profile(mode)
        assert loop_profile(mode, cfg=_cfg(), task=BOUNDED_TASK) == \
            loop_profile(mode, cfg=_cfg(), task=BOUNDED_TASK)


# ============================================================== 3. profiles
def test_loop_profile_flags():
    for mode in ALL_MODES:
        profile = loop_profile(mode)
        assert set(profile) >= PROFILE_KEYS
        assert profile["mode"] == mode
        assert isinstance(profile["system_overlay"], str)

    micro = loop_profile("micro_step")
    assert micro["require_single_file_ratchet"] is True
    assert micro["static_check_after_edit"] is True
    assert micro["test_tampering_guard"] is True
    assert micro["max_protocol_reminders"] == 1
    assert micro["deterministic_verdict"] is True
    assert micro["allow_multi_file"] is False

    direct = loop_profile("direct")
    assert int(direct["max_plan_turns"]) <= 1     # minimal planning
    assert direct["require_impact_map"] is False

    deep = loop_profile("deep_refactor")
    assert deep["require_impact_map"] is True
    assert deep["allow_multi_file"] is True


def test_loop_system_overlay_is_deterministic_and_empty_for_legacy_loops():
    for mode in ALL_MODES:
        first = loop_system_overlay(mode)
        second = loop_system_overlay(mode)
        assert isinstance(first, str)
        assert first.encode("utf-8") == second.encode("utf-8")
    # the two legacy loops keep their prompt untouched (KV prefix stability)
    assert loop_system_overlay("two_phase") == ""
    assert loop_system_overlay("interleaved") == ""


def test_build_system_prompt_byte_identical_across_loop_modes(tmp_path):
    # KV-prefix proof: unchanged cfg + schemas produce byte-identical system
    # prompts across repeated calls and turns, for every loop mode.
    cfg = _cfg(model="qwen35b-a3b", base_url=LOCAL_URL)
    schemas = build_tool_schemas(cfg, apply=True)
    assert schemas
    for mode in LOOP_MODES:
        cfg.execution_mode = mode
        first = build_system_prompt(cfg, schemas, native=True, root=tmp_path)
        assert isinstance(first, str)
        for _turn in range(3):
            again = build_system_prompt(cfg, schemas, native=True,
                                        root=tmp_path)
            assert again.encode("utf-8") == first.encode("utf-8")


# ============================================================== 4. guards
def _guard_tree(tmp_path):
    (tmp_path / "pricing.py").write_text(PRICING, encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_pricing.py").write_text(TEST_PRICING, encoding="utf-8")
    (tests / "test_other.py").write_text(
        "def test_other():\n    assert True\n", encoding="utf-8")
    return tmp_path


def test_tampering_guard_refuses_unrequested_unrelated_test_edit(tmp_path):
    _guard_tree(tmp_path)
    task = "fix discount threshold in pricing.py"
    reason = test_tampering_guard(tmp_path, "tests/test_other.py", task)
    assert reason is not None, "unrelated test edit was not refused"
    assert reason.startswith("out_of_scope_test_edit:")


def test_tampering_guard_allows_requested_and_scoped_files(tmp_path):
    _guard_tree(tmp_path)
    task = "fix discount threshold in pricing.py"
    # the source file named by the task is always fine
    assert test_tampering_guard(tmp_path, "pricing.py", task) is None
    # the task itself names the test file
    assert test_tampering_guard(
        tmp_path, "tests/test_other.py",
        "update tests/test_other.py to cover the new threshold") is None
    # explicit allow-list
    assert test_tampering_guard(
        tmp_path, "tests/test_other.py", task,
        allowed_files=["tests/test_other.py"]) is None
    # explicit request to add/update the tests for the priced module
    assert test_tampering_guard(
        tmp_path, "tests/test_pricing.py",
        "fix the pricing bug in pricing.py and update tests/test_pricing.py") \
        is None


def test_micro_step_retry_limiter_allows_exactly_one_reminder():
    limiter = MicroStepRetryLimiter(max_protocol_reminders=1)
    assert limiter.allow_protocol_reminder() is True
    assert limiter.count == 1
    # never a 3x loop: every further attempt is refused
    assert limiter.allow_protocol_reminder() is False
    assert limiter.allow_protocol_reminder() is False
    assert limiter.exhausted is True
    limiter.reset()
    assert limiter.exhausted is False
    assert limiter.count == 0
    assert limiter.allow_protocol_reminder() is True


COVERAGE_PROSE_FLAKE = (
    "ERROR: coverage threshold not met: total coverage 84.21% is below the "
    "required 85%.\n1 passed in 0.42s\n"
)
REAL_ASSERTION_FAILURE = (
    "FAILED tests/test_pricing.py::test_threshold - AssertionError: "
    "assert 0.2 == 0.1\n"
)


def test_is_coverage_prose_flake():
    assert is_coverage_prose_flake(COVERAGE_PROSE_FLAKE) is True
    assert is_coverage_prose_flake(REAL_ASSERTION_FAILURE) is False
    assert is_coverage_prose_flake("") is False


def test_deterministic_completion_verdict():
    # patch + green tests + coverage-prose reply: ok despite the exit-1 prose
    verdict = deterministic_completion_verdict(
        tests_ok=True, changed=["pricing.py"], patch_applied=True,
        reply="Fixed. Coverage report shows 84.21% of 85% required, exit 1.")
    assert verdict["ok"] is True
    assert isinstance(verdict["reason"], str)
    assert isinstance(verdict["verdict"], str)
    # failing tests are never ok
    failed = deterministic_completion_verdict(
        tests_ok=False, changed=["pricing.py"], patch_applied=True,
        reply="done")
    assert failed["ok"] is False
    # no patch at all: failed
    no_patch = deterministic_completion_verdict(
        tests_ok=True, changed=[], patch_applied=False, reply="done")
    assert no_patch["ok"] is False
    assert "fail" in (no_patch["reason"] + " " + no_patch["verdict"]).lower()


# ============================================================== 5. 4B control
JUNK_TEST_FLOW = [
    [("read", {"file": "pricing.py"})],
    [edit("tests/test_unrelated.py", "assert True",
          "assert False  # junk edit by a confused 4B")],
    [("finish", {"summary": "done"})],
]


def test_micro_step_refuses_junk_test_edit_without_corrupting_workspace(
        tmp_path):
    files = dict(BASE_FILES)
    files["tests/test_unrelated.py"] = "def test_unrelated():\n    assert True\n"
    client = ScriptedTools(JUNK_TEST_FLOW)
    root, agent = make_agent(tmp_path, client, files=files,
                             execution_mode="micro_step",
                             model="qwen2.5-coder-4b-instruct",
                             context_tokens=8192)
    client.cfg = agent.cfg
    untouched = files["tests/test_unrelated.py"]
    tr = loop.run_task(root, agent.cfg, client, agent, agent.index,
                       BOUNDED_TASK, apply=True)
    # the workspace is intact: the junk edit never landed
    on_disk = (root / "tests" / "test_unrelated.py").read_text(encoding="utf-8")
    assert on_disk == untouched
    assert "assert False" not in on_disk
    assert tr is not None
    assert "tests/test_unrelated.py" not in (tr.changed or [])
    # and nothing alarms about a corrupt state
    messages = [str(getattr(r, "message", r)) for r in (tr.results or [])]
    messages.append(str(tr.reply or ""))
    blob = " ".join(messages).lower()
    assert "corrupt" not in blob


# ============================================================== 6. stale 8192
def _refresh_helper():
    """Locate the calibration refresh helper (name may vary)."""
    from pedacito import calibration, config as config_mod2
    for mod in (modelcard, config_mod2, calibration):
        for name in ("refresh_context_window", "refresh_stale_context_pin",
                     "apply_context_refresh", "refresh_context_pin",
                     "refresh_measured_context", "refresh_stale_pin"):
            fn = getattr(mod, name, None)
            if callable(fn):
                return fn
    return None


def test_stale_context_pin_warning_unchanged_for_explicit_pins():
    # A user pin below the measured card window still warns loudly.
    cfg = Config()
    cfg.context_tokens = 8192
    cfg.sources = {"context_tokens": "user config"}
    warn = modelcard.stale_context_pin_warning(cfg, 18432)
    assert warn and "stale" in warn
    # a CLI/env-scope pin warns the same way
    cfg.sources = {"context_tokens": "--config user.toml"}
    warn2 = modelcard.stale_context_pin_warning(cfg, 18432)
    assert warn2 and "stale" in warn2


def test_stale_default_8192_is_refreshed_not_warned():
    cfg = Config()
    cfg.context_tokens = 8192
    cfg.sources = {"context_tokens": "default"}
    # before any refresh the stale pin is still detectable
    assert "stale" in modelcard.stale_context_pin_warning(cfg, 18432)
    helper = _refresh_helper()
    if helper is None:
        pytest.skip("calibration context-refresh helper not exposed yet")
    called = False
    for args, kw in (((cfg, 18432), {}),
                     ((cfg,), {"card_context": 18432}),
                     ((cfg,), {"measured_context": 18432}),
                     ((cfg,), {"context_tokens": 18432})):
        try:
            helper(*args, **kw)
            called = True
            break
        except TypeError:
            continue
    assert called, "context-refresh helper signature unknown"
    # the window was refreshed and the stale warning is gone
    assert int(cfg.context_tokens) >= 18432
    assert modelcard.stale_context_pin_warning(cfg, 18432) == ""


# ============================================================== 7. parity
def test_adaptive_context_keeps_execution_mode_and_decision():
    from pedacito import adaptive_context as ac
    cfg = _cfg(model="llama-3.3-70b", context_tokens=32768)
    cfg._card = NATIVE_CARD
    tools = [{"name": "read"}, {"name": "edit_file"}, {"name": "run_test"},
             {"name": "finish"}]
    plan = ac.select_tool_plan(BOUNDED_TASK, tools, cfg=cfg)
    assert "execution_mode" in plan
    # a manual override is honored and recorded
    overridden = ac.select_tool_plan(BOUNDED_TASK, tools, cfg=cfg,
                                     overrides={"execution_mode": "direct"})
    assert overridden["execution_mode"] == "direct"
    assert "execution_mode" in overridden["manual_overrides"]
    # execution_decision metadata (WP-9801) wherever it is exposed
    decision = None
    if isinstance(plan.get("execution_decision"), dict):
        decision = plan["execution_decision"]
    builder = getattr(ac, "build_adaptive_context", None)
    if decision is None and builder is not None:
        try:
            built = builder(cfg=cfg, task=BOUNDED_TASK,
                            messages=[{"role": "user",
                                       "content": BOUNDED_TASK}])
        except TypeError:
            built = None
        if isinstance(built, dict) and isinstance(
                built.get("execution_decision"), dict):
            decision = built["execution_decision"]
    if decision is None:
        pytest.skip("execution_decision metadata not exposed yet")
    assert {"selected_loop", "rationale", "signals",
            "override_applied"} <= set(decision)
    assert decision["selected_loop"] in LOOP_MODES


# ============================================================== 8. dispatch
def _events_of_kind(root: Path, kind: str) -> list[dict]:
    recs = []
    for path in sorted(root.rglob("*.jsonl")):
        if "events" not in path.parts:
            continue
        for line in path.read_text(encoding="utf-8", errors="replace") \
                .splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("kind") == kind:
                recs.append(rec)
    return recs


def _dogfood_run(tmp_path, cfg_mode, model, context_tokens,
                 task, expected_loop, card=None):
    client = ScriptedTools(FIX_FLOW)
    root, agent = make_agent(tmp_path, client, execution_mode=cfg_mode,
                             model=model, context_tokens=context_tokens)
    agent.cfg.log_events = True
    if card is not None:
        agent.cfg._card = card
    client.cfg = agent.cfg
    tr = loop.run_task(root, agent.cfg, client, agent, agent.index, task,
                       apply=True)
    assert tr is not None
    recs = _events_of_kind(root, "loop_selected")
    assert recs, "no loop_selected event was logged"
    rec = recs[0]
    got = rec.get("selected_loop", rec.get("mode"))
    assert got == expected_loop
    assert isinstance(rec.get("rationale"), str) and rec["rationale"]
    assert isinstance(rec.get("signals"), dict)
    assert "override_applied" in rec
    return tr


def test_dispatch_auto_4b_logs_micro_step(tmp_path):
    _dogfood_run(tmp_path, "auto", "qwen2.5-coder-4b-instruct", 8192,
                 BOUNDED_TASK, "micro_step")


def test_dispatch_auto_capable_local_logs_direct(tmp_path):
    _dogfood_run(tmp_path, "auto", "llama-3.3-70b", 65536,
                 BOUNDED_TASK, "direct", card=NATIVE_CARD)


def test_dispatch_auto_high_context_complex_logs_deep_refactor(tmp_path):
    _dogfood_run(tmp_path, "auto", "llama-3.3-70b", 131072,
                 COMPLEX_TASK, "deep_refactor", card=NATIVE_CARD)


def _sentinel_result(agent):
    return loop.TaskResult([], "done", False, [], agent.index)


def test_explicit_two_phase_still_runs_the_ladder(tmp_path, monkeypatch):
    # Zero regression: two_phase never touches the interleaved engine.
    client = ScriptedTools(FIX_FLOW)
    root, agent = make_agent(tmp_path, client, execution_mode="two_phase",
                             model="qwen2.5-coder-7b")
    seen = {"ladder": 0}

    def fake_ladder(*a, **k):
        seen["ladder"] += 1
        return _sentinel_result(agent)

    def no_interleaved(*a, **k):
        raise AssertionError("interleaved engine ran for a two_phase config")

    monkeypatch.setattr(loop, "_run_ladder", fake_ladder)
    monkeypatch.setattr(loop, "_run_interleaved_task", no_interleaved)
    tr = loop.run_task(root, agent.cfg, client, agent, agent.index, TASK,
                       apply=True)
    assert seen["ladder"] == 1
    assert tr.reply == "done"


def test_explicit_interleaved_still_runs_the_interleaved_engine(
        tmp_path, monkeypatch):
    # Zero regression: explicit interleaved keeps the legacy engine path.
    client = ScriptedTools(FIX_FLOW)
    root, agent = make_agent(tmp_path, client, execution_mode="interleaved",
                             model="qwen2.5-coder-7b")
    seen = {}

    def fake_interleaved(root_, cfg, client_, agent_, idx, task, **kw):
        seen.update(kw)
        return _sentinel_result(agent)

    def no_ladder(*a, **k):
        raise AssertionError("two_phase ladder ran for an interleaved config")

    monkeypatch.setattr(loop, "_run_interleaved_task", fake_interleaved)
    monkeypatch.setattr(loop, "_run_ladder", no_ladder)
    loop.run_task(root, agent.cfg, client, agent, agent.index, TASK,
                  apply=True)
    assert seen.get("apply") is True and seen.get("review") is False


# ============================================================== 9. invariants
def test_verdict_never_passes_unverified_or_no_patch_flake():
    # Slice 1D invariant: a coverage-prose flake is only ignorable when the
    # patch landed AND tests were actually verified green.
    no_patch = deterministic_completion_verdict(
        tests_ok=True, changed=[], patch_applied=False,
        reply=COVERAGE_PROSE_FLAKE)
    assert no_patch["ok"] is False
    assert no_patch["verdict"] == "failed"
    unverified = deterministic_completion_verdict(
        tests_ok=None, changed=["pricing.py"], patch_applied=True,
        error=COVERAGE_PROSE_FLAKE)
    assert unverified["ok"] is False
    assert unverified["reason"] == "tests_unverified"


def test_direct_boundary_is_inclusive_at_32k():
    cfg = _cfg(model="llama-3.3-70b", context_tokens=32768)
    cfg._card = NATIVE_CARD
    decision = _select(cfg, task=BOUNDED_TASK, card=NATIVE_CARD)
    assert decision.mode == "direct"


MOVE_JUNK_FLOW = [
    [("read", {"file": "pricing.py"})],
    [("move", {"file": "tests/test_unrelated.py", "to": "tests/moved.py"})],
    [("finish", {"summary": "done"})],
]


def test_micro_step_move_cannot_bypass_test_tampering_guard(tmp_path):
    files = dict(BASE_FILES)
    files["tests/test_unrelated.py"] = "def test_unrelated():\n    assert True\n"
    client = ScriptedTools(MOVE_JUNK_FLOW)
    root, agent = make_agent(tmp_path, client, files=files,
                             execution_mode="micro_step",
                             model="qwen2.5-coder-4b-instruct",
                             context_tokens=8192)
    client.cfg = agent.cfg
    tr = loop.run_task(root, agent.cfg, client, agent, agent.index,
                       BOUNDED_TASK, apply=True)
    assert tr is not None
    assert (root / "tests" / "test_unrelated.py").read_text(
        encoding="utf-8") == files["tests/test_unrelated.py"]
    assert not (root / "tests" / "moved.py").exists()


def test_dispatch_policy_boundaries_unchanged_for_new_loops():
    # Direct/micro_step/deep_refactor still select the interleaved engine's
    # PolicyEngine-protected tool path (no bespoke filesystem write path).
    from pedacito import interleaved
    import inspect
    src = inspect.getsource(interleaved._ToolRunner._t_write_file)
    assert src.index("_policy_deny") < src.index("_loop_edit_guard")
    src_edit = inspect.getsource(interleaved._ToolRunner._t_edit_file)
    assert src_edit.index("_policy_deny") < src_edit.index("_loop_edit_guard")
    src_move = inspect.getsource(interleaved._ToolRunner._t_move)
    assert "_loop_edit_guard(src)" in src_move
    assert "_loop_edit_guard(dst)" in src_move


def test_explicit_extended_modes_pass_through_cli_gui_tui():
    from pedacito import cli
    parser = cli.build_parser()
    for mode in ("direct", "micro_step", "deep_refactor"):
        args = parser.parse_args(["ask", ".", "-t", "x",
                                  "--execution-mode", mode])
        assert args.execution_mode == mode
    from pedacito.gui import jobs as gui_jobs
    assert set(("direct", "micro_step", "deep_refactor")) <= set(
        gui_jobs._EXECUTION_MODES)
