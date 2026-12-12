"""v0.9.0 Dogfood Repair Batch 3: campaign / calibration / roles repairs.

Covers the LOCAL_1 and HYBRID_5 dogfood findings fixed in this batch:

* H5-16 -- a LOCAL derived role profile must not inherit the hosted parent's
  provider-table prices (phantom local billing).
* B-18 / H5-13 -- `campaign report` carries the grounding verdict (JSON
  top-level ``grounding`` key + visible text section), git and non-git.
* H5-11 -- the review packet uses fresh post-apply evidence; a stale
  incomplete autopsy never false-fails an applied WP.
* H5-12 -- clear prose verdicts are extracted; an unparseable verdict gets
  ONE JSON-only reminder retry, then a deterministic-green fallback pass
  with an operator-sign-off caveat (never overriding a concrete defect).
* B-15 -- `# goal: ...` headings lose their literal prefix.
* B-16 -- redundant inferred back-edges on an explicit chain are silent;
  genuine mutual inferred cycles still warn.
* B-17 -- a 30s-style console heartbeat while a WP executes.
* B-04 / H5-01 -- explicit calibration persists timing/KV fields even with
  no prior micro card (best-effort, never fabricated).
* B-37 / H5-24 -- untouched default caps allow xhigh when the resolved spec
  advertises it; explicit pins stay strict.
* H5-22 -- a stale plan-time toggle clamp ("on") recovers the original
  requested level when the fresh card resolves a multi-level spec.
* B-32 -- image generation retries once after a raw HTTP 500 / empty-results
  VRAM-contention response and then fails with an actionable error.

Hermetic: scripted clients, monkeypatched card storage and HTTP posts, no
network and no real model server.
"""
from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import imagegen, modelcard, roles, servers, thinking  # noqa: E402
from pedacito.autopsy import Autopsy  # noqa: E402
from pedacito.campaign import (  # noqa: E402
    CampaignPlan, CampaignRunner, WorkPackage, _break_inferred_cycles,
    parse_spec, resolve_wp_thinking_decision,
)
from pedacito.campaign_gates import (  # noqa: E402
    ReviewPacket, TieredGateEvaluator, build_review_packet, parse_gate_verdict,
)
from pedacito.campaign_journal import load_campaign_journal  # noqa: E402
from pedacito.cli import dispatch  # noqa: E402
from pedacito.config.schema import Config  # noqa: E402
from test_features_misc import Model  # noqa: E402  (scripted calibration client)

LOCAL = "http://127.0.0.1:8080/v1"
DEEPSEEK = "https://api.deepseek.com/v1"
GEMINI = "https://generativelanguage.googleapis.com/v1beta"

_PRICE_KEYS = ("price_input_per_mtok", "price_output_per_mtok",
               "price_cached_per_mtok", "price_cache_write_per_mtok")


@pytest.fixture
def cards(tmp_path, monkeypatch):
    """Isolated model-card storage (never the real user's cards)."""
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def _local_cfg(**kw) -> Config:
    cfg = Config()
    cfg.base_url = LOCAL
    cfg.model = "test-model"
    cfg.vram_gb = 24
    cfg.sources = {}
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


# --------------------------------------------------------------------------- #
# H5-16: local derived profiles never inherit hosted prices
# --------------------------------------------------------------------------- #

def _hosted_parent() -> Config:
    cfg = Config()
    cfg.base_url = DEEPSEEK
    cfg.model = "deepseek-flash"
    cfg.sources = {}
    cfg.price_input_per_mtok = 2.0
    cfg.price_output_per_mtok = 8.0
    cfg.price_cached_per_mtok = 0.2
    cfg.price_cache_write_per_mtok = 2.5
    return cfg


def test_local_derived_profile_zeroes_inherited_hosted_prices():
    cfg = _hosted_parent()
    cfg.profiles = {"scout": {"base_url": LOCAL, "model": "qwen3:8b"}}
    new = roles.derive_config(cfg, "scout")
    assert new is not None and new._hosted_server is False
    for key in _PRICE_KEYS:
        assert getattr(new, key) == 0.0, key
    # The hosted parent keeps its own prices and sources untouched.
    assert cfg.price_input_per_mtok == 2.0
    assert cfg.price_output_per_mtok == 8.0
    assert "price_input_per_mtok" not in cfg.sources


def test_local_profile_explicit_prices_survive():
    cfg = _hosted_parent()
    cfg.profiles = {"scout": {"base_url": LOCAL, "model": "qwen3:8b",
                              "price_input_per_mtok": 1.5}}
    new = roles.derive_config(cfg, "scout")
    assert new.price_input_per_mtok == 1.5
    assert new.price_output_per_mtok == 0.0
    assert new.price_cached_per_mtok == 0.0
    assert new.price_cache_write_per_mtok == 0.0


def test_hosted_derived_profile_keeps_inherited_prices():
    cfg = _hosted_parent()
    cfg.profiles = {"gate": {"base_url": "https://api.openai.com/v1",
                             "model": "gpt-5"}}
    new = roles.derive_config(cfg, "gate")
    assert new._hosted_server is True
    assert new.price_input_per_mtok == 2.0
    assert new.price_output_per_mtok == 8.0


# --------------------------------------------------------------------------- #
# B-15: goal prefix stripping in parse_spec
# --------------------------------------------------------------------------- #

def test_parse_spec_strips_goal_prefix_from_heading():
    goal, wps = parse_spec(
        "# goal: Make the scheduler honest\n\n"
        "## WP-1: Fix the lapse counter\nfiles: src/scheduler.py\n"
        "Update the threshold.\n")
    assert goal == "Make the scheduler honest"
    assert len(wps) == 1


def test_parse_spec_strips_goal_prefix_from_plain_line():
    goal, _ = parse_spec("goal: Make X\n\n## WP-1: T\nbody\n")
    assert goal == "Make X"
    goal2, _ = parse_spec("Goal: Make Y\n\n## WP-1: T\nbody\n")
    assert goal2 == "Make Y"
    # A heading without the prefix is unchanged.
    goal3, _ = parse_spec("# Make Z\n\n## WP-1: T\nbody\n")
    assert goal3 == "Make Z"


# --------------------------------------------------------------------------- #
# B-16: silent redundant back-edges, warned mutual inferred cycles
# --------------------------------------------------------------------------- #

def test_redundant_inferred_back_edge_on_explicit_chain_is_silent():
    wps = [WorkPackage("A"), WorkPackage("B"), WorkPackage("C")]
    explicit = {"A": [], "B": ["A"], "C": ["B"]}
    # A shared-file overlap infers A -> C, reversing the declared chain.
    deps, warnings = _break_inferred_cycles(wps, [("A", "C")], explicit)
    assert warnings == []
    assert deps == {"A": [], "B": ["A"], "C": ["B"]}


def test_transitive_redundant_inferred_edge_is_silent():
    wps = [WorkPackage("A"), WorkPackage("B"), WorkPackage("C")]
    explicit = {"A": [], "B": ["A"], "C": ["B"]}
    deps, warnings = _break_inferred_cycles(wps, [("C", "A")], explicit)
    assert warnings == []
    assert deps["C"] == ["B"]


def test_mutual_inferred_cycle_still_warns():
    wps = [WorkPackage("H1"), WorkPackage("H2")]
    deps, warnings = _break_inferred_cycles(
        wps, [("H2", "H1"), ("H1", "H2")], {"H1": [], "H2": []})
    assert deps["H2"] == ["H1"] and deps["H1"] == []
    assert warnings and "close a cycle" in warnings[0]


# --------------------------------------------------------------------------- #
# B-17: console heartbeat while a WP runs
# --------------------------------------------------------------------------- #

def test_heartbeat_prints_liveness_while_wp_runs(tmp_path, capsys):
    plan = CampaignPlan(campaign_id="c", goal="g",
                        project_root=str(tmp_path))
    wp = WorkPackage("WP-1")
    runner = CampaignRunner(plan)
    runner._HEARTBEAT_INTERVAL_S = 0.05
    with runner._heartbeat(wp):
        time.sleep(0.2)
    out = capsys.readouterr().out
    assert "[campaign WP-1] still running" in out
    assert "elapsed" in out
    # The daemon thread is stopped on exit: no further lines appear.
    time.sleep(0.12)
    assert capsys.readouterr().out == ""


def test_fast_wp_prints_no_heartbeat(tmp_path, capsys):
    plan = CampaignPlan(campaign_id="c", goal="g",
                        project_root=str(tmp_path))
    runner = CampaignRunner(plan)
    runner._HEARTBEAT_INTERVAL_S = 30.0
    with runner._heartbeat(WorkPackage("WP-1")):
        pass
    assert capsys.readouterr().out == ""


# --------------------------------------------------------------------------- #
# B-18 / H5-13: grounding verdict in `campaign report` (non-git)
# --------------------------------------------------------------------------- #

def test_campaign_report_json_and_text_include_grounding(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    code = dispatch.main(["campaign", "plan", "Improve the docs", "--json"])
    assert code == 0
    campaign_id = json.loads(capsys.readouterr().out)["campaign_id"]
    assert dispatch.main(["campaign", "approve", campaign_id]) == 0
    capsys.readouterr()

    # Mark WP-1 applied with a brief claiming green tests against a red run.
    journal = load_campaign_journal(tmp_path, campaign_id)
    wp = journal.plan.work_packages[0]
    wp.status = "applied"
    wp.handoff_brief = "All tests passed."
    wp.micro_facts["_test_output"] = "1 failed, 2 passed in 0.4s"
    journal.record_wp(wp)
    journal.save()

    code = dispatch.main(["campaign", "report", campaign_id, "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    grounding = payload["grounding"]
    assert grounding["ok"] is False
    assert grounding["material_count"] >= 1
    assert grounding["summary"]
    kinds = [f["kind"] for f in grounding["findings"]]
    assert "false_test_pass" in kinds
    assert all(f.get("wp_id") == wp.wp_id for f in grounding["findings"])
    assert grounding["work_packages"][wp.wp_id]["ok"] is False

    code = dispatch.main(["campaign", "report", campaign_id])
    assert code == 0
    out = capsys.readouterr().out
    assert "Grounding check:" in out
    assert "false_test_pass" in out

    # A grounded brief flips the aggregate verdict to ok.
    journal = load_campaign_journal(tmp_path, campaign_id)
    journal.plan.work_packages[0].handoff_brief = "Updated the docs."
    journal.save()
    code = dispatch.main(["campaign", "report", campaign_id, "--json"])
    assert code == 0
    grounding = json.loads(capsys.readouterr().out)["grounding"]
    assert grounding["ok"] is True and grounding["material_count"] == 0
    assert "grounded" in grounding["summary"]


# --------------------------------------------------------------------------- #
# H5-11: fresh post-apply evidence in the review packet
# --------------------------------------------------------------------------- #

_DIFF = ("--- a/mod.py\n+++ b/mod.py\n@@ -1 +1 @@\n"
         "-VALUE = 1\n+VALUE = 2\n")


def test_packet_supersedes_stale_autopsy_with_fresh_diff(tmp_path):
    (tmp_path / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    wp = WorkPackage("A", changed_files=["mod.py"], status="applied")
    stale = Autopsy(
        category="unread_edit",
        evidence=({"kind": "edit", "detail": "this task never read the file"},),
        next_steps=("re-read the file",), incomplete=True)
    packet = build_review_packet(
        tmp_path, wp=wp, autopsy_result=stale, git_diff=_DIFF,
        test_output="1 passed in 0.1s")
    assert packet.autopsy.get("category") == "clean"
    assert packet.autopsy.get("incomplete") is False
    assert "mod.py" in packet.changed_files


def test_packet_keeps_typed_failure_autopsy(tmp_path):
    (tmp_path / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    wp = WorkPackage("A", changed_files=["mod.py"])
    typed = Autopsy(category="test_regression",
                    evidence=({"kind": "test", "detail": "1 failed"},),
                    next_steps=("run_failing_test_scope",), incomplete=False)
    packet = build_review_packet(
        tmp_path, wp=wp, autopsy_result=typed, git_diff=_DIFF,
        test_output="1 failed, 2 passed")
    assert packet.autopsy.get("category") == "test_regression"


def test_packet_changed_files_include_runner_list_without_diff(tmp_path):
    wp = WorkPackage("A", changed_files=["mod.py"])
    packet = build_review_packet(
        tmp_path, wp=wp, git_diff="", checkpoint_diff="",
        test_output="skipped (no test files exist on disk yet)")
    assert "mod.py" in packet.changed_files


def test_gate_prompt_shows_runner_status(tmp_path):
    class Caller:
        def __init__(self):
            self.calls = []

        def __call__(self, messages, max_tokens, schema, tools):
            self.calls.append(messages)
            return '{"verdict":"approved"}'

    caller = Caller()
    wp = WorkPackage("A", title="t", status="applied")
    TieredGateEvaluator(llm_caller=caller).evaluate(
        ReviewPacket(wp_id="A"), wp=wp)
    assert "runner status: applied" in caller.calls[0][1]["content"]


# --------------------------------------------------------------------------- #
# H5-12: prose verdicts, one JSON-only retry, deterministic-green fallback
# --------------------------------------------------------------------------- #

class ScriptedCaller:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[dict] = []

    def __call__(self, messages, max_tokens, schema, tools):
        self.calls.append({"messages": messages, "tools": tools})
        return self.replies.pop(0) if self.replies else self.replies_default

    replies_default = "gibberish"


def test_parse_gate_verdict_extracts_clear_prose_declarations():
    d = parse_gate_verdict(
        "Verdict: PASS. The diff matches the spec and the tests are green.")
    assert d.verdict == "approved"
    assert parse_gate_verdict("I approve this change.").verdict == "approved"
    assert parse_gate_verdict(
        "Verdict: REJECT. Missing error handling.").verdict == "rejected"
    assert parse_gate_verdict(
        "The decision is needs_repair: fix the import.").verdict == "needs_repair"


def test_parse_gate_verdict_hedged_or_conflicting_prose_fails_closed():
    for raw in (
            "Need likely verdict reject or request_changes? This looks risky.",
            "The verdict is probably approved.",
            "Verdict: PASS. Actually verdict: REJECT.",
            "gibberish"):
        d = parse_gate_verdict(raw)
        assert d.verdict == "request_changes", raw
        assert "unparseable verdict" in d.reasons[0], raw


def test_evaluator_retries_once_with_json_reminder():
    caller = ScriptedCaller(
        "Hmm, the diff has several issues. Need likely verdict reject or "
        "request_changes?",
        '{"verdict":"approved","reasons":["diff and tests agree"]}')
    evaluator = TieredGateEvaluator(llm_caller=caller)
    decision = evaluator.evaluate(ReviewPacket(wp_id="A"))
    assert decision.verdict == "approved"
    assert len(caller.calls) == 2 and evaluator.turns == 2
    assert all(c["tools"] == () for c in caller.calls)
    reminder = caller.calls[1]["messages"][-1]["content"]
    assert "ONLY one JSON object" in reminder


def test_evaluator_clean_json_stays_single_turn():
    caller = ScriptedCaller('{"verdict":"approved","reasons":["ok"]}')
    evaluator = TieredGateEvaluator(llm_caller=caller)
    assert evaluator.evaluate(ReviewPacket(wp_id="A")).verdict == "approved"
    assert len(caller.calls) == 1 and evaluator.turns == 1


def test_evaluator_explicit_prose_reject_is_not_retried():
    caller = ScriptedCaller("Verdict: REJECT. Missing error handling.")
    evaluator = TieredGateEvaluator(llm_caller=caller)
    decision = evaluator.evaluate(ReviewPacket(wp_id="A"))
    assert decision.verdict == "rejected"
    assert len(caller.calls) == 1


def _green_packet() -> ReviewPacket:
    return ReviewPacket(
        wp_id="A", tier="tier2", changed_files=["mod.py"],
        checkpoint_diff=_DIFF, test_output="2 passed in 0.1s")


def test_evaluator_deterministic_green_fallback_pass_with_caveat():
    caller = ScriptedCaller("gibberish", "still gibberish")
    evaluator = TieredGateEvaluator(llm_caller=caller)
    decision = evaluator.evaluate(_green_packet())
    assert decision.verdict == "approved"
    assert len(caller.calls) == 2              # exactly one reminder retry
    assert "deterministic evidence" in decision.reasons[0]
    assert "Caveat" in decision.reasons[0]


def test_evaluator_fallback_refused_on_red_tests():
    caller = ScriptedCaller("gibberish", "still gibberish")
    packet = _green_packet()
    packet.test_output = "1 failed, 2 passed in 0.4s"
    decision = TieredGateEvaluator(llm_caller=caller).evaluate(packet)
    assert decision.verdict == "request_changes"
    assert "unparseable verdict" in decision.reasons[0]


def test_evaluator_fallback_refused_on_verify_findings():
    caller = ScriptedCaller("gibberish", "still gibberish")
    packet = _green_packet()
    packet.verify_findings = ["stale reference: old_symbol"]
    decision = TieredGateEvaluator(llm_caller=caller).evaluate(packet)
    assert decision.verdict == "request_changes"


def test_evaluator_retry_explicit_reject_wins_over_fallback():
    caller = ScriptedCaller("gibberish",
                            '{"verdict":"rejected","reasons":["broken"]}')
    decision = TieredGateEvaluator(llm_caller=caller).evaluate(_green_packet())
    assert decision.verdict == "rejected"
    assert decision.reasons == ["broken"]


# --------------------------------------------------------------------------- #
# B-04 / H5-01: calibration persists timing/KV without a prior micro card
# --------------------------------------------------------------------------- #

class _TimingModel(Model):
    """The scripted calibration client plus real speed/KV timing evidence on
    the two micro-probe calls (llama.cpp-style server timings)."""

    def __init__(self):
        super().__init__(True)
        self.last_timings: dict = {}
        self.prompt_tokens = self.completion_tokens = 0
        self.elapsed_s = self.request_started_at = self.first_token_at = 0.0
        self.stream_tok_per_s = 0.0
        self.probes: list[str] = []

    def chat(self, messages, max_tokens, **kw):
        last = str(messages[-1].get("content", ""))
        if "Summarize the snippet" in last:
            self.probes.append("speed")
            self.last_timings = {"prompt_n": 900, "predicted_n": 60,
                                 "prompt_per_second": 600.0,
                                 "predicted_per_second": 40.0}
        elif "Reply with the single word OK" in last:
            self.probes.append("kv")
            self.last_timings = {"prompt_n": 20, "predicted_n": 2,
                                 "prompt_per_second": 600.0,
                                 "predicted_per_second": 40.0}
        else:
            self.last_timings = {}
        return super().chat(messages, max_tokens, **kw)


def _save_card(cfg, *, measured=None, fingerprint=None):
    card = {"version": modelcard.CARD_VERSION, "key": modelcard.card_key(cfg),
            "ts": time.time(), "model": cfg.model, "url": cfg.base_url,
            "measured": measured or {}, "choices": {"temperature": 0.3},
            "notes": [], "repeats": 1, "seconds": 1.0, "tier": 0}
    if fingerprint is not None:
        card["fingerprint"] = fingerprint
    modelcard.save_card(card)
    return card


def test_calibrate_persists_timing_and_kv_without_prior_card(cards):
    cfg = _local_cfg(model_size_bytes=5_000_000_000)
    client = _TimingModel()
    card = modelcard.calibrate(client, cfg, verbose=False, quick=True)
    m = card["measured"]
    assert m["prefill_tok_per_s"] == 600.0
    assert m["decode_tok_per_s"] == 40.0
    assert m["kv_cache_hit_ok"] is True
    assert client.probes == ["speed", "kv"]


def test_calibrate_fake_client_without_timings_fabricates_nothing(cards):
    cfg = _local_cfg(model_size_bytes=5_000_000_000)
    card = modelcard.calibrate(Model(True), cfg, verbose=False, quick=True)
    m = card["measured"]
    assert m.get("prefill_tok_per_s") is None
    assert m.get("decode_tok_per_s") is None
    assert m.get("kv_cache_hit_ok") is None


def test_calibrate_full_carry_over_skips_the_probes(cards):
    cfg = _local_cfg(model_size_bytes=5_000_000_000)
    _save_card(cfg, measured={"prefill_tok_per_s": 600.0,
                              "decode_tok_per_s": 40.0,
                              "kv_cache_hit_ok": True,
                              "interleaved_ok": True},
               fingerprint={"size_bytes": 5_000_000_000})

    class CountingModel(Model):
        def __init__(self):
            super().__init__(True)
            self.seen: list[str] = []

        def chat(self, messages, max_tokens, **kw):
            self.seen.append(str(messages))
            return super().chat(messages, max_tokens, **kw)

    client = CountingModel()
    card = modelcard.calibrate(client, cfg, verbose=False, quick=True)
    m = card["measured"]
    assert m["prefill_tok_per_s"] == 600.0 and m["decode_tok_per_s"] == 40.0
    assert m["kv_cache_hit_ok"] is True and m["interleaved_ok"] is True
    assert not any("Summarize the snippet" in s for s in client.seen)


# --------------------------------------------------------------------------- #
# B-37 / H5-24: default caps follow the spec; explicit pins stay strict
# --------------------------------------------------------------------------- #

def _gemini_cfg() -> Config:
    cfg = Config()
    cfg.base_url = GEMINI
    cfg.provider = "gemini"
    cfg.model = "gemini-3-pro"
    cfg.sources = {"max_thinking_level": "default",
                   "max_effort_level": "default"}
    return cfg


def test_default_caps_allow_xhigh_when_spec_supports_it(cards):
    assert thinking.max_thinking_ceiling(_gemini_cfg()) == "xhigh"


def test_explicit_pin_still_strict_over_xhigh_spec(cards):
    cfg = _gemini_cfg()
    cfg.max_thinking_level = "high"
    cfg.sources["max_thinking_level"] = "config file"
    assert thinking.max_thinking_ceiling(cfg) == "high"
    cfg.max_thinking_level = "medium"
    assert thinking.max_thinking_ceiling(cfg) == "medium"


def test_toggle_spec_without_xhigh_keeps_default_cap(cards):
    cfg = Config()
    cfg.base_url = DEEPSEEK
    cfg.provider = "deepseek"
    cfg.model = "deepseek-reasoner"
    cfg.sources = {"max_thinking_level": "default",
                   "max_effort_level": "default"}
    assert thinking.max_thinking_ceiling(cfg) == "high"


def test_simple_namespace_ceiling_unchanged():
    from types import SimpleNamespace
    cfg = SimpleNamespace(max_thinking_level="high", max_effort_level="low")
    assert thinking.max_thinking_ceiling(cfg) == "low"


# --------------------------------------------------------------------------- #
# H5-22: stale plan-time toggle clamp recovers the requested level
# --------------------------------------------------------------------------- #

def test_stale_toggle_clamp_recovers_requested_level(cards):
    cfg = Config()
    cfg.base_url = GEMINI
    cfg.provider = "gemini"
    cfg.model = "gemini-3-pro"
    wp = WorkPackage("WP-1", title="fix the lapse counter",
                     thinking_level="on")
    plan = CampaignPlan(campaign_id="c", goal="g", project_root="/tmp")
    plan.metadata["thinking_decisions"] = {
        "WP-1": {"requested_level": "low", "effective_level": "on"}}
    dec = resolve_wp_thinking_decision(wp, plan, cfg)
    assert dec["effective_level"] == "low"
    assert dec["wp_id"] == "WP-1"


def test_explicit_concrete_level_is_never_rewritten(cards):
    cfg = Config()
    cfg.base_url = GEMINI
    cfg.provider = "gemini"
    cfg.model = "gemini-3-pro"
    wp = WorkPackage("WP-1", title="t", thinking_level="high")
    plan = CampaignPlan(campaign_id="c", goal="g", project_root="/tmp")
    plan.metadata["thinking_decisions"] = {
        "WP-1": {"requested_level": "low"}}
    dec = resolve_wp_thinking_decision(wp, plan, cfg)
    assert dec["effective_level"] == "high"


# --------------------------------------------------------------------------- #
# B-32: image-gen VRAM contention retry + actionable error
# --------------------------------------------------------------------------- #

_PNG_B64 = base64.b64encode(base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/x8AAusB9Y9Zl1sAAAAASUVORK5CYII=")).decode("ascii")


class _Resp:
    def __init__(self, status: int, payload=None, text: str = ""):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self):
        return self._payload

    def close(self):
        pass


def _img_cfg() -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "flux-schnell"
    cfg.modality = "image"
    cfg.image_profile = "flux"
    cfg.profiles = {"flux": {"base_url": cfg.base_url,
                             "model": "flux-schnell", "modality": "image"}}
    cfg.auto_evict_servers = True
    cfg.auto_fit = False
    cfg.auto_detect_context = False
    cfg.timeout = 5.0
    return cfg


def _patch_eviction(monkeypatch) -> list:
    evictions: list[str] = []

    def fake_evict(server, model="", config=None, **kw):
        evictions.append(str(model))
        return {"ok": True, "applicable": True,
                "evicted": [{"ok": True, "model": "qwen3.8-flash"}],
                "skipped": [],
                "message": ("VRAM handoff: unloaded qwen3.8-flash from "
                            "Lemonade before generating")}

    monkeypatch.setattr(servers, "evict_resident_llms_for_image", fake_evict)
    monkeypatch.setattr(servers, "evict_other_local_servers",
                        lambda *a, **k: {"ok": True, "evicted": []})
    monkeypatch.setattr(imagegen.time, "sleep", lambda s: None)
    return evictions


def _patch_posts(monkeypatch, responses) -> list:
    posts: list[dict] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        posts.append(json or {})
        return responses.pop(0)

    monkeypatch.setattr(imagegen.requests, "post", fake_post)
    return posts


def test_raw_500_no_results_retries_after_eviction(monkeypatch, tmp_path):
    evictions = _patch_eviction(monkeypatch)
    posts = _patch_posts(monkeypatch, [
        _Resp(500, text="generate_image returned no results"),
        _Resp(200, {"data": [{"b64_json": _PNG_B64}]}),
    ])
    result = imagegen.generate_image(_img_cfg(), "a brick wall",
                                     root=tmp_path)
    assert result["ok"] is True
    assert result["retried"] is True
    assert len(posts) == 2
    assert len(evictions) == 2                 # proactive + contention retry
    assert "VRAM-contention" in result["vram_handoff"]


def test_http200_empty_data_retries_once(monkeypatch, tmp_path):
    _patch_eviction(monkeypatch)
    posts = _patch_posts(monkeypatch, [
        _Resp(200, {"data": []}),
        _Resp(200, {"data": [{"b64_json": _PNG_B64}]}),
    ])
    result = imagegen.generate_image(_img_cfg(), "a metal grate",
                                     root=tmp_path)
    assert result["ok"] is True and result["retried"] is True
    assert len(posts) == 2


def test_persistent_contention_raises_actionable_vram_error(
        monkeypatch, tmp_path):
    _patch_eviction(monkeypatch)
    posts = _patch_posts(monkeypatch, [
        _Resp(500, text="generate_image returned no results"),
        _Resp(500, text="generate_image returned no results"),
    ])
    with pytest.raises(imagegen.ImageGenError) as exc:
        imagegen.generate_image(_img_cfg(), "a brick wall", root=tmp_path)
    message = str(exc.value)
    assert "HTTP 500" in message
    assert "not fit" in message and "lease" in message
    assert len(posts) == 2                     # one retry, never a loop