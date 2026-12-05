"""WP-8005: End-of-Conversation Compaction (EoCC) and opt-in SAC.

Hermetic and offline: the handoff brief, thresholds, SingleActionCompactor and
SessionStore archival are exercised with synthetic conversations and an
injected token estimator; `compare_compaction_regimes` is a pure A/B gate over
synthetic eval reports.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import evalrun  # noqa: E402
from pedacito import fold  # noqa: E402
from pedacito import tiers  # noqa: E402
from pedacito.context_manager import (  # noqa: E402
    ContextManager,
    SingleActionCompactor,
    build_eocc_handoff_brief,
    eocc_thresholds,
)
from pedacito.loop import context as loop_context  # noqa: E402
from pedacito.session_store import SessionStore  # noqa: E402


class _Client:
    def estimate_tokens(self, text):
        return max(1, len(str(text or "")) // 4)


class _Agent:
    def __init__(self, cfg):
        self.cfg = cfg
        self.fold_count = 0
        self._lossy = False
        self._gather_task = "fix the login bug"
        self._changed_files = ["src/login.py", "tests/test_login.py"]
        self._sac_state = None
        self._failed_hypotheses = []
        self.events = []

    def _emit(self, kind, **fields):
        self.events.append((kind, fields))

    def _hook(self, name, **fields):
        self.events.append((f"hook:{name}", fields))


def _messages(turns=4, pad="padding " * 40):
    out = [
        {"role": "system", "content": "stable system prompt"},
        {"role": "user", "content": "stable map and task"},
    ]
    for i in range(turns):
        out.extend([
            {"role": "assistant", "content": f'{{"action":"read","file":"f{i}.py"}}'},
            {"role": "user", "content": f"RESULT:\n{i} {pad}"},
        ])
    return out


def _prefix(messages):
    return ContextManager(SimpleNamespace()).prefix_hash(messages)


# ---------------------------------------------------------------- off-switch
def test_eocc_default_on_and_off_switch_reverts_to_legacy():
    cfg = config_mod.Config()
    assert cfg.short_context_compaction is True
    assert cfg.compaction_regime == "eocc"
    ceiling, trigger = eocc_thresholds(cfg)
    assert ceiling > 0 and trigger > 0

    # short_context_compaction=False disables proactive EoCC entirely.
    off = config_mod.Config()
    off.short_context_compaction = False
    off.eocc_trigger_tokens = 1
    msgs = _messages()
    before = list(msgs)
    assert loop_context.maybe_eocc_compact(_Agent(off), msgs, _Client()) is False
    assert msgs == before

    # compaction_regime="legacy" reverts to legacy fold_middle on overflow only.
    legacy = config_mod.Config()
    legacy.compaction_regime = "legacy"
    legacy.eocc_trigger_tokens = 1
    assert loop_context.maybe_eocc_compact(_Agent(legacy), _messages(), _Client()) is False

    # default-on eocc DOES fire when the threshold is exceeded (past the
    # prefix + 1024 safety floor).
    on = config_mod.Config()
    on.eocc_ceiling_tokens = 100_000
    on.eocc_trigger_tokens = 1
    on_msgs = _messages(turns=20)
    assert loop_context.maybe_eocc_compact(_Agent(on), on_msgs, _Client()) is True
    assert on_msgs[3]["content"].startswith(fold.EOCC_HANDOFF_HEAD)


# ------------------------------------------------------- tier-tuned thresholds
def test_eocc_tier_tuned_ceilings_and_triggers():
    def band_for(model, **kw):
        cfg = config_mod.Config()
        cfg.model = model
        for key, value in kw.items():
            setattr(cfg, key, value)
        return tiers.resolve_model_band(cfg)

    b14 = band_for("qwen2.5-coder-7b", context_tokens=16384)
    assert b14.band == "<=14b"
    assert (b14.eocc_ceiling_tokens, b14.eocc_trigger_tokens) == (16384, 12288)

    b27 = band_for("gemma-3-27b", context_tokens=32768)
    assert b27.band == "15b-39b"
    assert (b27.eocc_ceiling_tokens, b27.eocc_trigger_tokens) == (24576, 18432)

    b35 = band_for("qwen3-35b-a3b", context_tokens=32768)
    assert b35.band == "15b-39b" and b35.is_moe and b35.total_params_b == 35.0

    # a small window scales the trigger below the ceiling proportionally
    b27_small = band_for("gemma-3-27b", context_tokens=8192)
    assert b27_small.band == "15b-39b"
    assert b27_small.eocc_trigger_tokens <= b27_small.eocc_ceiling_tokens
    assert b27_small.eocc_ceiling_tokens <= 8192
    assert b27_small.eocc_trigger_tokens == int(b27_small.eocc_ceiling_tokens * 0.75)

    b70 = band_for("llama-3.3-70b", context_tokens=65536)
    assert b70.band == "40b+"
    assert (b70.eocc_ceiling_tokens, b70.eocc_trigger_tokens) == (32768, 24576)

    b70_small = band_for("llama-3.3-70b", context_tokens=32768)
    assert (b70_small.eocc_ceiling_tokens, b70_small.eocc_trigger_tokens) == (24576, 18432)

    # hosted
    hosted = config_mod.Config()
    hosted.base_url = "https://api.openai.com/v1"
    hosted.context_tokens = 128000
    hb = tiers.resolve_model_band(hosted)
    assert hb.band == "hosted"
    assert (hb.eocc_ceiling_tokens, hb.eocc_trigger_tokens) == (32768, 24576)

    # explicit override clamps below the effective window
    capped = config_mod.Config()
    capped.eocc_ceiling_tokens = 100_000
    capped.eocc_trigger_tokens = 90_000
    cband = tiers.resolve_model_band(capped)
    assert cband.eocc_ceiling_tokens <= cband.effective_context_tokens
    assert cband.eocc_trigger_tokens <= cband.eocc_ceiling_tokens


# --------------------------------------- hybrid-deterministic brief + prefix
def test_eocc_hybrid_deterministic_brief_injects_anchors_and_preserves_prefix():
    brief = build_eocc_handoff_brief(
        SimpleNamespace(),
        user_goal="make the login form accessible",
        plan_progress="- [x] reproduce\n- [ ] fix",
        micro_facts={"stack": "flask", "tests": "pytest"},
        modified_files=["src/login.py", "tests/test_login.py"],
        diff_stat="2 files changed, +18 -4",
        recent_failures=["FAILED tests/test_login.py::test_submit"],
        continuation={"current_hypothesis": "bad label wiring",
                      "discarded_paths": ["css-only fix"],
                      "immediate_next_step": "rewrite the field labels"},
    )
    assert "make the login form accessible" in brief
    assert "- [x] reproduce" in brief
    assert "stack: flask" in brief
    assert "src/login.py" in brief
    assert "FAILED tests/test_login.py::test_submit" in brief
    assert "current_hypothesis" in brief

    # compact(mode="eocc") replaces messages[2:] and preserves the prefix.
    manager = ContextManager(SimpleNamespace())
    msgs = _messages(turns=6)
    head = manager.prefix_hash(msgs)
    result = manager.compact(msgs, mode="eocc", anchors={
        "user_goal": "fix the login bug", "modified_files": ["src/login.py"]})
    assert result.compacted and result.prefix_preserved
    assert manager.prefix_hash(msgs) == head
    assert msgs[3]["content"].startswith(fold.EOCC_HANDOFF_HEAD)
    assert "fix the login bug" in msgs[3]["content"]


# ------------------------------------------- EoCC compaction safety floor
def test_eocc_refuses_to_fire_when_len_messages_lte_4():
    manager = ContextManager(SimpleNamespace())
    # turns=0 -> 2 messages (bare prefix), turns=1 -> 4 messages (one pair).
    # Neither holds 2 full assistant/user pairs after messages[0:2], so EoCC
    # must never wipe a single just-read step 1 observation.
    for turns in (0, 1):
        msgs = _messages(turns=turns)
        before = list(msgs)
        result = manager.compact(msgs, mode="eocc",
                                 anchors={"user_goal": "fix the login bug"})
        assert result.compacted is False
        assert result.strategy == "none"
        assert msgs == before


def test_eocc_refuses_to_fire_when_it_would_not_reduce_tokens():
    # A tiny conversation: the handoff brief (EOCC_HANDOFF_HEAD + folded
    # action) is longer than the history it would replace, so compaction nets
    # no savings and must leave messages byte-identical.
    manager = ContextManager(SimpleNamespace())
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "b"},
        {"role": "assistant", "content": "c"},
        {"role": "user", "content": "d"},
    ]
    before = list(msgs)
    result = manager.compact(msgs, mode="eocc", anchors={})
    assert result.compacted is False
    assert result.strategy == "none"
    assert result.tokens_reclaimed == 0
    assert msgs == before


def test_eocc_effective_trigger_floor_prevents_step1_thrash_on_4k_window():
    # A 4096 window with a ~2971-token system prompt must NOT fire EoCC on the
    # first gathered steps: the static prefix + 1024 tokens of headroom is the
    # real floor, so a tiny trigger cannot compact -> re-add -> compact forever.
    cfg = config_mod.Config()
    cfg.context_tokens = 4096
    cfg.short_context_compaction = True
    cfg.compaction_regime = "eocc"
    cfg.eocc_ceiling_tokens = 100_000
    cfg.eocc_trigger_tokens = 1  # far below any sane floor
    agent = _Agent(cfg)
    system = "s" * (2971 * 4)  # ~2971 tokens under _Client (len // 4)
    msgs = [
        {"role": "system", "content": system},
        {"role": "user", "content": "stable map and task"},
    ]
    for _ in range(3):
        msgs.extend([
            {"role": "assistant", "content": '{"action":"read"}'},
            {"role": "user", "content": "RESULT:\nok"},
        ])
    before = list(msgs)
    assert loop_context.maybe_eocc_compact(agent, msgs, _Client()) is False
    assert msgs == before
    assert agent.fold_count == 0
    assert agent._lossy is False
    assert not any(kind == "compaction" for kind, _ in agent.events)


# ------------------------------------------------- security stays out of brief
def test_eocc_keeps_security_taint_and_policy_outside_brief():
    # The brief never carries taint / approval / permission / sandbox state:
    # build_eocc_handoff_brief reads none of those cfg fields, and compact()
    # injects only the deterministic anchors + bounded continuation.
    cfg = config_mod.Config()
    cfg.taint_mode = "strict"
    cfg.approval_policy = "ask"
    cfg.permission_mode = "danger"
    cfg.sandbox_mode = "danger"
    brief = build_eocc_handoff_brief(cfg, user_goal="do the thing",
                                     modified_files=["src/a.py"])
    for token in ("strict", "ask", "danger", "approval_policy",
                  "permission_mode", "sandbox_mode"):
        assert token not in brief

    # compact(mode="eocc") likewise never reads the security fields.
    manager = ContextManager(cfg)
    msgs = _messages(turns=4)
    manager.compact(msgs, mode="eocc", anchors={"user_goal": "do the thing"})
    assert "strict" not in msgs[3]["content"]
    assert "permission_mode" not in msgs[3]["content"]


# --------------------------------------- SessionStore lossless archival
def test_eocc_archives_segments_in_session_store_for_lossless_rewind_and_tree(tmp_path):
    with SessionStore(tmp_path) as store:
        sess = store.create_session(title="compaction test")
        t0 = store.append_turn(sess.session_id, "user", "please fix the login bug")
        t1 = store.append_turn(sess.session_id, "assistant", '{"action":"read"}')
        t2 = store.append_turn(sess.session_id, "user", "RESULT: ...")
        archive = store.archive_compaction_segment(
            sess.session_id,
            regime="eocc",
            pre_turn_id=t2.turn_id,
            tokens_before=1200,
            tokens_after=300,
            prefix_hash="abc123",
            archived_messages=[
                {"role": "assistant", "content": '{"action":"read"}'},
                {"role": "user", "content": "RESULT: secret-value"},
            ],
            handoff_brief="GOAL: fix login",
        )
        archives = store.list_compaction_archives(sess.session_id)
        assert len(archives) == 1 and archives[0].archive_id == archive.archive_id
        assert archives[0].regime == "eocc" and archives[0].prefix_hash == "abc123"
        # the live lineage is untouched by the archive
        lineage = store.lineage(sess.session_id)
        assert [t.turn_id for t in lineage] == [t0.turn_id, t1.turn_id, t2.turn_id]
        # archived count is exposed for /tree without losing any pre-compaction turn
        assert store.count_compaction_archives(sess.session_id) == 1


# -------------------------------------------------------- SAC semantic state
def test_sac_experimental_regime_updates_semantic_state_and_preserves_prefix():
    compactor = SingleActionCompactor(goal="fix login")
    compactor.update(known_facts=["login is in src/login.py"],
                     last_action_outcome="read src/login.py -> 40 lines",
                     next_step="edit the handler")
    state = compactor.state()
    assert state["goal"] == "fix login"
    assert "login is in src/login.py" in state["known_facts"]
    assert state["next_step"] == "edit the handler"

    msgs = _messages(turns=4)
    head = _prefix(msgs)
    compactor.reset_messages(msgs)
    assert _prefix(msgs) == head
    assert msgs[3]["content"].startswith(fold.SAC_STATE_HEAD)
    payload = json.loads(msgs[3]["content"][len(fold.SAC_STATE_HEAD):].strip())
    assert payload["goal"] == "fix login"

    # compact(mode="sac") preserves the prefix too.
    msgs2 = _messages(turns=5)
    head2 = _prefix(msgs2)
    result = ContextManager(SimpleNamespace()).compact(
        msgs2, mode="sac", sac_state={"goal": "fix login", "next_step": "run tests"})
    assert result.compacted and result.prefix_preserved
    assert _prefix(msgs2) == head2


# ------------------------------------------------------- bench A/B gate
def test_bench_compare_eocc_vs_legacy_ab_gate():
    legacy = {"summary": {"pass_rate": 0.9, "first_apply_clean": 0.8,
                          "ttft_ms": 300.0}, "rows": []}
    eocc = {"summary": {"pass_rate": 0.9, "first_apply_clean": 0.8,
                        "ttft_ms": 310.0}, "rows": []}
    for band in tiers.BANDS:
        gate = evalrun.compare_compaction_regimes(legacy, eocc, tier_band=band)
        assert gate["ok"] is True, gate
        assert gate["tier_band"] == band

    # a pass@1 drop is a hard regression
    worse = {"summary": {"pass_rate": 0.8, "first_apply_clean": 0.8,
                         "ttft_ms": 300.0}, "rows": []}
    gate = evalrun.compare_compaction_regimes(legacy, worse, tier_band="hosted")
    assert gate["ok"] is False and any("pass@1" in r for r in gate["regressions"])

    # a ttft blowup beyond the tolerance is a regression
    slow = {"summary": {"pass_rate": 0.9, "first_apply_clean": 0.8,
                        "ttft_ms": 500.0}, "rows": []}
    gate = evalrun.compare_compaction_regimes(legacy, slow, tier_band="40b+")
    assert gate["ok"] is False and any("ttft_ms" in r for r in gate["regressions"])

    with pytest.raises(ValueError):
        evalrun.compare_compaction_regimes(legacy, eocc, tier_band="bogus")


# ------------------------------------------------------ live anchor/archive path
def _live_setup(tmp_path, monkeypatch):
    (tmp_path / "PLAN.md").write_text(
        "- [x] reproduce the bug\n- [ ] apply the fix\n", encoding="utf-8")
    (tmp_path / ".pedacito").mkdir()
    (tmp_path / ".pedacito" / "micro_facts.json").write_text(
        json.dumps({"stack": "flask", "test_cmd": "pytest"}), encoding="utf-8")
    cfg = config_mod.Config()
    cfg._root = str(tmp_path)
    cfg.eocc_ceiling_tokens = 100_000
    cfg.eocc_trigger_tokens = 1
    from pedacito import session_ctx
    monkeypatch.setattr(session_ctx, "current_session",
                        lambda: SimpleNamespace(session_id="ses_live"))
    return cfg


def test_live_eocc_anchors_and_archive_inject_plan_microfacts_files_failures(
        tmp_path, monkeypatch):
    cfg = _live_setup(tmp_path, monkeypatch)
    agent = _Agent(cfg)
    agent._failed_hypotheses = [("patch A", "AssertionError: expected 1")]
    msgs = _messages(turns=20)
    msgs[3]["content"] = "RESULT:\nERROR: build failed\npadding"
    assert loop_context.maybe_eocc_compact(agent, msgs, _Client()) is True
    brief = msgs[3]["content"]
    assert "fix the login bug" in brief          # verbatim user goal
    assert "- [x] reproduce the bug" in brief      # PLAN.md progress
    assert "stack: flask" in brief                 # micro facts
    assert "src/login.py" in brief                 # modified files
    assert "file(s) modified" in brief             # compact diff stat
    assert "ERROR: build failed" in brief          # recent failure

    with SessionStore(tmp_path) as store:
        archives = store.list_compaction_archives("ses_live")
        assert len(archives) == 1
        a = archives[0]
        assert a.regime == "eocc"
        assert a.handoff_brief != ""
        assert a.tokens_before > 0 and a.tokens_after > 0
        assert a.prefix_hash
        archived = json.loads(a.archived_messages_json)
        assert len(archived) == 40                 # the pre-compaction segment


def test_live_eocc_never_includes_security_fields(tmp_path, monkeypatch):
    cfg = _live_setup(tmp_path, monkeypatch)
    cfg.taint_mode = "strict"
    cfg.approval_policy = "ask"
    cfg.permission_mode = "danger"
    cfg.sandbox_mode = "danger"
    agent = _Agent(cfg)
    msgs = _messages(turns=20)
    assert loop_context.maybe_eocc_compact(agent, msgs, _Client()) is True
    brief = msgs[3]["content"]
    for token in ("strict", "danger", "approval_policy", "permission_mode",
                  "sandbox_mode"):
        assert token not in brief


# ----------------------------------------- Blocker 1: CLI --compaction-ab wire
def test_eval_cli_compaction_ab_parser_and_run_cli(tmp_path, monkeypatch, capsys):
    from pedacito.cli.parser import build_parser
    import pedacito.llm as llm_mod

    parser = build_parser()
    ns = parser.parse_args(["eval", "--baseline", "base.json", "--compaction-ab"])
    assert ns.compaction_ab is True
    assert ns.tier_band == "all"

    ns_one = parser.parse_args(
        ["eval", "--baseline", "base.json", "--compaction-ab", "--tier-band", "15b-39b"])
    assert ns_one.tier_band == "15b-39b"

    # Synthetic baseline report (pass_rate=0.5 so candidate pass_rate=1.0 passes).
    base_pass = tmp_path / "base_pass.json"
    base_pass.write_text(json.dumps({
        "summary": {"pass_rate": 0.5, "first_apply_clean": 0.5, "ttft_ms": 200.0},
        "rows": [],
    }), encoding="utf-8")

    # Baseline with higher pass_rate so candidate fails the gate.
    base_fail = tmp_path / "base_fail.json"
    base_fail.write_text(json.dumps({
        "summary": {"pass_rate": 1.0, "first_apply_clean": 1.0, "ttft_ms": 200.0},
        "rows": [],
    }), encoding="utf-8")

    class _StubClient:
        def __init__(self, _cfg):
            pass

        def check(self):
            pass

        def warmup(self):
            pass

    monkeypatch.setattr(llm_mod, "LLMClient", _StubClient)
    task_id = evalrun.TASKS[0].id
    monkeypatch.setattr(
        evalrun, "run_task",
        lambda t, _c, _cfg: {
            "id": t.id, "fixture": t.fixture, "kind": "edit", "hard": False,
            "passed": True, "ok": True, "seconds": 0.1, "tokens": 100,
            "first_apply_clean": 1.0, "ttft_ms": 150.0,
        },
    )

    cfg = config_mod.Config()
    cfg.active_profile = ""

    args_ok = parser.parse_args([
        "eval", "--task", task_id,
        "--baseline", str(base_pass), "--compaction-ab",
    ])
    rc_ok = evalrun.run_cli(args_ok, cfg)
    assert rc_ok == 0
    out_ok = [line for line in capsys.readouterr().out.splitlines() if line.strip()][-1]
    payload_ok = json.loads(out_ok)
    assert payload_ok["ok"] is True
    assert [g["tier_band"] for g in payload_ok["gates"]] == list(tiers.BANDS)

    # Candidate that fails first_apply_clean triggers exit code 1 on single band.
    monkeypatch.setattr(
        evalrun, "run_task",
        lambda t, _c, _cfg: {
            "id": t.id, "fixture": t.fixture, "kind": "edit", "hard": False,
            "passed": True, "ok": True, "seconds": 0.1, "tokens": 100,
            "first_apply_clean": 0.0, "ttft_ms": 150.0,
        },
    )
    args_bad = parser.parse_args([
        "eval", "--task", task_id,
        "--baseline", str(base_fail), "--compaction-ab", "--tier-band", "15b-39b",
    ])
    rc_bad = evalrun.run_cli(args_bad, cfg)
    assert rc_bad == 1
    out_bad = [line for line in capsys.readouterr().out.splitlines() if line.strip()][-1]
    payload_bad = json.loads(out_bad)
    assert payload_bad["ok"] is False
    assert len(payload_bad["gates"]) == 1
    assert payload_bad["gates"][0]["tier_band"] == "15b-39b"


# ------------------------------------ Blocker 3: EoCC override clamping
def test_eocc_explicit_override_clamping():
    def _band(model="gemma-3-27b", **kw):
        cfg = config_mod.Config()
        cfg.model = model
        for k, v in kw.items():
            setattr(cfg, k, v)
        return tiers.resolve_model_band(cfg)

    # Ceiling-only below band default trigger: trigger clamps to ceiling.
    b_ceil = _band(context_tokens=32_768, eocc_ceiling_tokens=10_000)
    assert b_ceil.eocc_ceiling_tokens == 10_000
    assert b_ceil.eocc_trigger_tokens == 10_000
    assert b_ceil.eocc_trigger_tokens <= b_ceil.eocc_ceiling_tokens

    # Trigger-only above band default ceiling: caps at resolved ceiling, NOT ctx.
    b_trig = _band(context_tokens=65_536, eocc_trigger_tokens=50_000)
    assert b_trig.eocc_ceiling_tokens == 24_576
    assert b_trig.eocc_trigger_tokens == 24_576
    assert b_trig.eocc_trigger_tokens <= b_trig.eocc_ceiling_tokens

    # Both set with trigger > ceiling: trigger clamps to ceiling.
    b_both = _band(context_tokens=32_768, eocc_ceiling_tokens=12_000,
                   eocc_trigger_tokens=20_000)
    assert b_both.eocc_ceiling_tokens == 12_000
    assert b_both.eocc_trigger_tokens == 12_000

    # Hosted explicit overrides clamp to 49_152 / 36_864 maxima.
    hosted_hi = _band(
        base_url="https://api.openai.com/v1",
        context_tokens=128_000,
        eocc_ceiling_tokens=100_000,
        eocc_trigger_tokens=90_000,
    )
    assert hosted_hi.band == "hosted"
    assert hosted_hi.eocc_ceiling_tokens == tiers.HOSTED_MAX_CEILING_TOKENS
    assert hosted_hi.eocc_trigger_tokens == tiers.HOSTED_MAX_TRIGGER_TOKENS

    # Hosted with smaller ctx clamps below ctx as well.
    hosted_sm = _band(
        base_url="https://api.openai.com/v1",
        context_tokens=16_384,
        eocc_ceiling_tokens=49_152,
        eocc_trigger_tokens=36_864,
    )
    assert hosted_sm.eocc_ceiling_tokens <= 16_384
    assert hosted_sm.eocc_trigger_tokens <= hosted_sm.eocc_ceiling_tokens


# ------------------------------------ Blocker 4: compaction_regime="off"
def test_compaction_regime_off_disables_fold_and_eocc_while_legacy_folds():
    def _pressure_msgs():
        msgs = _messages(turns=10, pad="short")
        for m in msgs[2:12]:
            m["content"] = m["content"] + (" word" * 100)
        return msgs

    # compaction_regime="off": no EoCC and no fold_middle even under pressure.
    off_cfg = config_mod.Config()
    off_cfg.context_tokens = 1536
    off_cfg.max_tokens_step = 256
    off_cfg.reserve_tokens = 256
    off_cfg.compaction_regime = "off"
    off_cfg.short_context_compaction = True
    off_agent = _Agent(off_cfg)
    off_msgs = _pressure_msgs()
    loop_context.fit_messages(off_agent, off_msgs, _Client())
    assert off_agent.fold_count == 0
    assert not any(fold.STATE_HEAD in m.get("content", "") for m in off_msgs)
    assert not any(fold.EOCC_HANDOFF_HEAD in m.get("content", "") for m in off_msgs)

    # compaction_regime="legacy": no EoCC, but fold_middle still runs on overflow.
    leg_cfg = config_mod.Config()
    leg_cfg.context_tokens = 1536
    leg_cfg.max_tokens_step = 256
    leg_cfg.reserve_tokens = 256
    leg_cfg.compaction_regime = "legacy"
    leg_cfg.short_context_compaction = True
    leg_agent = _Agent(leg_cfg)
    leg_msgs = _pressure_msgs()
    assert loop_context.fit_messages(leg_agent, leg_msgs, _Client()) is True
    assert leg_agent.fold_count >= 1
    assert any(fold.STATE_HEAD in m.get("content", "") for m in leg_msgs)
    assert not any(fold.EOCC_HANDOFF_HEAD in m.get("content", "") for m in leg_msgs)


# ------------------------- Major 2: live archive branch/pre_turn_id & /tree
def test_live_archive_records_branch_and_pre_turn_and_render_tree_shows_count(
        tmp_path, monkeypatch):
    with SessionStore(tmp_path) as store:
        sess = store.create_session(title="branch archive test")
        t0 = store.append_turn(sess.session_id, "user", "initial goal")
        store.fork_branch(sess.session_id, "feat-eocc", from_turn_id=t0.turn_id)
        store.switch_branch(sess.session_id, "feat-eocc")
        t1 = store.append_turn(sess.session_id, "assistant", "reading code")

    cfg = config_mod.Config()
    cfg._root = str(tmp_path)
    cfg.eocc_ceiling_tokens = 100_000
    cfg.eocc_trigger_tokens = 1
    from pedacito import session_ctx
    monkeypatch.setattr(session_ctx, "current_session",
                        lambda: SimpleNamespace(session_id=sess.session_id))

    agent = _Agent(cfg)
    msgs = _messages(turns=20)
    assert loop_context.maybe_eocc_compact(agent, msgs, _Client()) is True

    with SessionStore(tmp_path) as store:
        archives = store.list_compaction_archives(sess.session_id)
        assert len(archives) == 1
        assert archives[0].branch_name == "feat-eocc"
        assert archives[0].pre_turn_id == t1.turn_id

        tree = store.render_tree(sess.session_id, ascii_only=True)
        assert "compaction_archives: 1" in tree
        assert "[1 archived compaction]" in tree
        # No turns dropped from the tree.
        assert t0.turn_id in tree
        assert t1.turn_id in tree
