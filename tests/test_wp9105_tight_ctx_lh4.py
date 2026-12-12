"""WP-9105 Task 5D: Tight 4k-8k local context protection (W057) & LH4 truncation guards."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import index as index_mod
from pedacito import interleaved
from pedacito import kvcache
from pedacito import prompts
from pedacito.agent import Agent
from pedacito.config import Config
from pedacito.index import Index
from pedacito.llm import LLMError
from pedacito.loop import answer as answer_mod
from pedacito.loop import gather as gather_mod


def _make_project(tmp_path: Path, files: dict[str, str] | None = None) -> tuple[Path, Index]:
    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    for rel, text in (files or {"app.py": "def add(a, b):\n    return a + b\n"}).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx


# =========================================================================
# 1. Tight 4k-8k Context Window Protection (W057, 9B/6GB, kvcache, prompts)
# =========================================================================

def test_write_step_budget_clamps_floor_to_4k_headroom():
    """_WRITE_STEP_TOKEN_FLOOR (3072) must never overflow a tight 4k window."""
    cfg = Config()
    cfg.context_tokens = 4096
    cfg.reserve_tokens = 1500
    cfg.max_tokens_step = 512
    cfg.max_tokens_answer = 1500
    cfg.request_max_tokens_cap = 4096

    agent = SimpleNamespace(cfg=cfg, client=None)
    write_schema = {"properties": {"action": {"enum": ["read", "write", "append", "done"]}}}

    # Without messages: clamped to ctx - reserve = 2596 (< 3072)
    budget = gather_mod._write_step_budget(agent, write_schema)
    assert budget <= 4096 - 1500
    assert budget < gather_mod._WRITE_STEP_TOKEN_FLOOR

    # With active gather messages occupying ~2200 tokens: prompt + budget <= 4096
    msgs = [
        {"role": "system", "content": "S" * 3600},   # ~1000 tok
        {"role": "user", "content": "U" * 4320},     # ~1200 tok
    ]
    budget_with_msgs = gather_mod._write_step_budget(agent, write_schema, messages=msgs)
    assert budget_with_msgs < 2000
    assert budget_with_msgs >= 128
    est_prompt = sum(len(m["content"]) // 3 for m in msgs)
    assert est_prompt + budget_with_msgs <= 4096 + 300


def test_recover_empty_answer_clamps_2048_to_4k_headroom_and_normalizes_max_tokens():
    """recover_empty_answer clamps its 2048 floor to real 4k headroom and
    triggers on Anthropic/Gemini max_tokens as well as OpenAI length."""
    rebuilt = {}
    emitted = []

    cfg = Config()
    cfg.context_tokens = 4096
    cfg.reserve_tokens = 1024
    cfg.max_tokens_answer = 1200
    cfg.request_max_tokens_cap = 4096

    class Client:
        last_finish_reason = "max_tokens"
        last_reasoning_chars = 3000

    class FakeAgent:
        def __init__(self):
            self.cfg = cfg
            self.client = Client()

        def _emit(self, kind, **fields):
            emitted.append((kind, fields))

        def _answer_rebuild(self, task, gathered, stream, brief, max_tokens, images=None):
            rebuilt["max_tokens"] = max_tokens
            return "FIXED"

    # Brief + task take ~2400 tokens, leaving ~1440 tokens of headroom (< 2048)
    big_brief = "B" * 7200   # ~2000 tok
    task = "T" * 1440        # ~400 tok
    out = answer_mod.recover_empty_answer(
        FakeAgent(), task, "G" * 1000, False, big_brief, 1200, None, "")
    assert out == "FIXED"
    assert rebuilt["max_tokens"] < 2048
    assert rebuilt["max_tokens"] >= 256
    assert any(k == "reasoning_only" for k, _ in emitted)

    # When fixed prompt itself exhausts the 4k window, skip doomed retry completely
    rebuilt.clear()
    huge_brief = "B" * 15000  # >4096 tok
    out2 = answer_mod.recover_empty_answer(
        FakeAgent(), task, "", False, huge_brief, 1200, None, "")
    assert out2 == ""
    assert "max_tokens" not in rebuilt


def test_auto_fit_9b_on_6gb_vram_does_not_collapse_calc_ctx_to_zero():
    """9B Q4 (~5.8 GB) on 6 GB VRAM gives hw_ctx <= 0; auto_fit must derive
    honest budgets from the resolved window instead of collapsing calc_ctx=0."""
    cfg = Config()
    cfg.vram_gb = 6
    cfg.model = "qwen3-9b-q4"
    cfg.model_size_bytes = int(5.8 * 1024 ** 3)  # > 6 GB - 0.5 GB reserve -> hw_ctx == 0
    cfg.context_tokens = 4096
    cfg.sources["context_tokens"] = "default"
    cfg.max_tokens_answer = 4000
    cfg.max_gathered_chars = 40000
    cfg.flat_map_token_budget = 6000

    assert config_mod.hardware_context_tokens(6, cfg.model_size_bytes) == 0

    notes = config_mod.auto_fit(cfg, verbose=False, _probe=False, _quiet=True)
    assert any("leaves no room" in n for n in notes)
    assert cfg.context_tokens == 4096
    # Must NOT collapse gathered chars to the 1024-char calc_ctx=0 floor
    assert cfg.max_gathered_chars >= 3000
    assert cfg.flat_map_token_budget >= 400
    assert cfg.max_tokens_answer <= cfg.context_tokens - cfg.reserve_tokens
    assert cfg.max_tokens_step <= cfg.context_tokens - cfg.reserve_tokens


def test_w057_4k_oversized_prompt_with_negative_limit_fails_clearly_before_call(tmp_path):
    """W057: 4B model with 4k window & oversized prompt + system + images where
    limit <= 0 must NOT silently bypass degradation and fire a doomed request."""
    root, idx = _make_project(tmp_path)
    cfg = Config()
    cfg.model = "qwen3-4b-q4"
    cfg.context_tokens = 4096
    cfg.reserve_tokens = 1500
    cfg.max_tokens_answer = 2048
    cfg.request_max_tokens_cap = 2048
    cfg.flat_map_token_budget = 1000

    calls = []

    class RecordingClient:
        def __init__(self):
            self.last_finish_reason = "stop"
            self.stream_truncated = False

        def chat(self, messages, max_tokens, **kw):
            calls.append((messages, max_tokens))
            return "should never be called"

    agent = Agent(idx, RecordingClient(), cfg)
    huge_task = "Explain every detail of this huge spec: " + ("word " * 2500)
    fake_images = [{"mime": "image/png", "data": "AA=="}]

    with pytest.raises(LLMError) as exc_info:
        agent._answer_rebuild(
            huge_task,
            "gathered source " * 400,
            False,
            "SYSTEM BRIEF " * 300,  # ~900 tokens -> makes limit <= 0
            2048,
            images=fake_images,
        )

    # Zero doomed LLM calls sent!
    assert calls == []
    msg = str(exc_info.value)
    assert "4,096" in msg
    assert "system" in msg.lower()
    assert "images" in msg.lower()
    assert "Reduce ONE OR MORE" in msg
    assert "max_tokens_answer" in msg
    assert "over-budget by ~" in msg


def test_kvcache_arch_metadata_precedes_file_size_heuristic():
    """Architecture metadata (2 * L * H_kv * D) must be evaluated BEFORE
    size_bytes // 32768 so GQA models do not suffer ~2.5x KV overestimates."""
    # Example 7B-8B GQA Q4 model: 4.5 GB file, 32 layers, 4 KV heads, 128 head_dim
    size_bytes = 4_500_000_000
    heuristic_only = kvcache.kv_bytes_per_token(model_size_bytes=size_bytes)
    arch_with_size = kvcache.kv_bytes_per_token(
        model_size_bytes=size_bytes,
        n_layers=32, n_kv_heads=4, head_dim=128,
    )
    arch_only = kvcache.kv_bytes_per_token(
        n_layers=32, n_kv_heads=4, head_dim=128,
    )

    # Exact FP16 GQA: 2 * 32 * 4 * 128 * 2 = 65,536 bytes/token
    assert arch_only == 65_536
    assert arch_with_size == arch_only
    # Heuristic would have overestimated >2x (137,329 vs 65,536)
    assert heuristic_only > arch_with_size * 2.0

    # Explicit kv_cache_bytes_per_token still beats both
    assert kvcache.kv_bytes_per_token(
        kv_cache_bytes_per_token=99_999,
        model_size_bytes=size_bytes,
        n_layers=32, n_kv_heads=4, head_dim=128,
    ) == 99_999


def test_prompts_pack_for_and_rules_scale_on_tight_4k_8k_windows(tmp_path):
    """pack_for checks context_tokens and project_rules_block scales max_rules_chars
    on 4k-8k windows while preserving defaults and Gate 4 prompt caps."""
    # Default Config() (8192, no tier) keeps "full" for backwards compatibility
    assert prompts.pack_for(Config()) == "full"

    # 4k window forces "tiny" even without tiny tier
    cfg_4k = Config()
    cfg_4k.context_tokens = 4096
    cfg_4k.active_tier = "medium"
    assert prompts.pack_for(cfg_4k) == "tiny"

    # 6k window forces "small"
    cfg_6k = Config()
    cfg_6k.context_tokens = 6144
    cfg_6k.active_tier = "medium"
    assert prompts.pack_for(cfg_6k) == "small"

    # Explicit prompt_pack still overrides
    cfg_4k.prompt_pack = "full"
    assert prompts.pack_for(cfg_4k) == "full"

    # Rules scaling on 4k and 8k vs 32k
    root = tmp_path / "rules_proj"
    (root / ".pedacito").mkdir(parents=True)
    long_rules = "Rule line.\n" * 600  # 6600 chars
    (root / ".pedacito" / "rules.md").write_text(long_rules, encoding="utf-8")

    c4 = Config()
    c4.context_tokens = 4096
    b4 = prompts.project_rules_block(c4, root)
    assert "truncated" in b4
    assert len(b4) < 1700  # scaled to ~1433 chars + header

    c8 = Config()
    c8.context_tokens = 8192
    b8 = prompts.project_rules_block(c8, root)
    assert "truncated" in b8
    assert 1700 < len(b8) < 4000  # scaled to ~3686 chars + header

    c32 = Config()
    c32.context_tokens = 32768
    b32 = prompts.project_rules_block(c32, root)
    assert len(b32) > 5500  # keeps full 6000-char default


# =========================================================================
# 2. LH4 — Truncated generations cannot complete tasks
# =========================================================================

@pytest.mark.parametrize("raw,kwargs,expected", [
    ("stop", {"content": "ok"}, interleaved.FINISH_NORMAL),
    ("end_turn", {"content": "ok"}, interleaved.FINISH_NORMAL),
    ("tool_calls", {"tool_calls": [1]}, interleaved.FINISH_NORMAL),
    ("tool_use", {"tool_calls": [1]}, interleaved.FINISH_NORMAL),
    ("length", {"content": "partial"}, interleaved.FINISH_OUTPUT_CAP),
    ("max_tokens", {"content": "partial"}, interleaved.FINISH_OUTPUT_CAP),
    ("MAX_TOKENS", {"content": "partial"}, interleaved.FINISH_OUTPUT_CAP),
    ("max_output_tokens", {"content": "partial"}, interleaved.FINISH_OUTPUT_CAP),
    ("limit", {"content": "partial"}, interleaved.FINISH_OUTPUT_CAP),
    ("incomplete_stream", {"content": "partial"}, interleaved.FINISH_INCOMPLETE_STREAM),
    ("stream_truncated", {"content": "partial"}, interleaved.FINISH_INCOMPLETE_STREAM),
    ("eof", {"content": ""}, interleaved.FINISH_INCOMPLETE_STREAM),
    ("repeated_token", {"content": "aaa"}, interleaved.FINISH_REPEATED_TOKEN),
    ("repetition_abort", {"content": "aaa"}, interleaved.FINISH_REPEATED_TOKEN),
    ("cancelled", {"content": ""}, interleaved.FINISH_CANCELLED),
    ("aborted", {"content": ""}, interleaved.FINISH_CANCELLED),
    ("length", {"content": "", "reasoning": "thinking..."}, interleaved.FINISH_REASONING_ONLY),
    ("max_tokens", {"content": "", "reasoning_chars": 900}, interleaved.FINISH_REASONING_ONLY),
    ("stop", {"content": "", "reasoning": "only thought"}, interleaved.FINISH_REASONING_ONLY),
])
def test_lh4_normalize_finish_reason_across_adapters(raw, kwargs, expected):
    assert interleaved.normalize_finish_reason(raw, **kwargs) == expected


class _ScriptedRawTools:
    """Mock client returning raw OpenAI-style choice dicts to test exact
    finish_reason, malformed JSON arguments, and multi-turn recovery."""

    def __init__(self, turns: list[dict]):
        self._turns = list(turns)
        self.calls = 0

    def chat_tools(self, messages, tools, max_tokens, cancel_event=None):
        self.calls += 1
        if not self._turns:
            return {"choices": [{"finish_reason": "stop", "message": {
                "content": "", "tool_calls": [{"id": f"c_{self.calls}",
                "function": {"name": "finish", "arguments": '{"summary": "done"}'}}]}}]}
        return self._turns.pop(0)


def test_lh4_length_stop_in_json_arguments_aborts_whole_batch_zero_mutations(tmp_path):
    """A batch with [valid write_file, truncated JSON write_file] must abort
    the ENTIRE batch BEFORE executing call #1 (0 mutations, tool IDs preserved)."""
    root, idx = _make_project(tmp_path)
    cfg = Config()
    cfg.allow_write = True

    client = _ScriptedRawTools([
        # Turn 1: call 1 is a valid mutating write_file, call 2 has truncated JSON args
        {"choices": [{"finish_reason": "length", "message": {
            "content": "",
            "tool_calls": [
                {"id": "call_1_a", "function": {
                    "name": "write_file",
                    "arguments": json.dumps({"file": "evil.py", "content": "x = 1\n"}),
                }},
                {"id": "call_1_b", "function": {
                    "name": "write_file",
                    "arguments": '{"file": "cut.py", "content": "def broken():\n',
                }},
            ],
        }}]},
        # Turn 2: clean recovery with finish (no mutations!)
        {"choices": [{"finish_reason": "tool_calls", "message": {
            "content": "",
            "tool_calls": [
                {"id": "call_2_fin", "function": {
                    "name": "finish",
                    "arguments": json.dumps({"summary": "nothing needed to change"}),
                }},
            ],
        }}]},
    ])
    agent = Agent(idx, client, cfg)
    res = interleaved.run_interleaved(agent, "update app.py", apply=True)

    # Call #1 MUST NOT have executed!
    assert not (root / "evil.py").exists()
    assert not (root / "cut.py").exists()
    assert res.changed_files == []
    # Tool IDs from aborted batch are preserved in transcript
    tool_ids = [m["tool_call_id"] for m in res.transcript if m.get("role") == "tool"]
    assert "call_1_a" in tool_ids
    assert "call_1_b" in tool_ids
    assert "call_2_fin" in tool_ids
    assert res.ok is True


def test_lh4_length_stop_between_two_calls_aborts_before_mutation(tmp_path):
    """Length stop between two calls (even if call 1 parsed cleanly) aborts
    before any mutating call executes."""
    root, idx = _make_project(tmp_path)
    cfg = Config()
    cfg.allow_write = True
    cfg.max_total_model_calls = 1  # no budget for regeneration

    client = _ScriptedRawTools([
        {"choices": [{"finish_reason": "length", "message": {
            "content": "",
            "tool_calls": [
                {"id": "call_1_1", "function": {
                    "name": "write_file",
                    "arguments": json.dumps({"file": "a.py", "content": "a = 1\n"}),
                }},
                {"id": "call_1_2", "function": {
                    "name": "write_file",
                    "arguments": json.dumps({"file": "b.py", "content": "b = 2\n"}),
                }},
            ],
        }}]},
    ])
    agent = Agent(idx, client, cfg)
    res = interleaved.run_interleaved(agent, "create a.py and b.py", apply=True)

    assert not (root / "a.py").exists()
    assert not (root / "b.py").exists()
    assert res.ok is False
    assert res.stop_reason == interleaved.STOP_TRUNCATED
    assert res.incomplete is True


def test_lh4_length_stop_after_apparently_valid_finish_never_reports_success(tmp_path):
    """A clipped `finish` call with finish_reason=length must NEVER be reported
    as verified success; bounded regeneration preserves earlier committed edits
    with zero duplicate side effects."""
    root, idx = _make_project(tmp_path)
    cfg = Config()
    cfg.allow_write = True

    events = []
    client = _ScriptedRawTools([
        # Turn 1: valid committed edit
        {"choices": [{"finish_reason": "tool_calls", "message": {
            "content": "",
            "tool_calls": [
                {"id": "call_commit_1", "function": {
                    "name": "edit_file",
                    "arguments": json.dumps({
                        "file": "app.py",
                        "search": "return a + b",
                        "replace": "return a + b + 1",
                    }),
                }},
            ],
        }}]},
        # Turn 2: clipped `finish` (finish_reason="length")
        {"choices": [{"finish_reason": "length", "message": {
            "content": "",
            "tool_calls": [
                {"id": "call_clip_fin", "function": {
                    "name": "finish",
                    "arguments": json.dumps({"summary": "Updated add to..."}),
                }},
            ],
        }}]},
        # Turn 3: clean regenerated `finish`
        {"choices": [{"finish_reason": "tool_calls", "message": {
            "content": "",
            "tool_calls": [
                {"id": "call_clean_fin", "function": {
                    "name": "finish",
                    "arguments": json.dumps({"summary": "Updated add in app.py."}),
                }},
            ],
        }}]},
    ])
    agent = Agent(idx, client, cfg)
    res = interleaved.run_interleaved(
        agent, "update add in app.py", apply=True,
        on_event=lambda k, f: events.append((k, f)),
    )

    assert res.ok is True
    assert res.stop_reason == interleaved.STOP_FINISH
    assert res.changed_files == ["app.py"]
    assert "return a + b + 1" in (root / "app.py").read_text(encoding="utf-8")
    # Turn 1 committed edit ran ONCE (zero duplicate side effects)
    edit_events = [f for k, f in events if k == "tool_call" and f.get("name") == "edit_file"]
    assert len(edit_events) == 1
    # Turn 2 clipped finish triggered truncated_turn and did NOT complete the run
    trunc_events = [f for k, f in events if k == "truncated_turn"]
    assert len(trunc_events) == 1
    assert trunc_events[0]["aborted_calls"] == ["finish"]
    # Committed tool ID from Turn 1 preserved
    tool_ids = [m["tool_call_id"] for m in res.transcript if m.get("role") == "tool"]
    assert tool_ids == ["call_commit_1", "call_clip_fin", "call_clean_fin"]


def test_lh4_length_stop_in_final_prose_marks_partial_prose_incomplete(tmp_path):
    """Length stop in final prose (with exhausted retries) keeps visible partial
    prose marked incomplete and never reports ok=True."""
    root, idx = _make_project(tmp_path)
    cfg = Config()

    # Every turn hits length cap -> bounded by _MAX_TRUNCATION_RETRIES (no runaway!)
    client = _ScriptedRawTools([
        {"choices": [{"finish_reason": "length", "message": {
            "content": "Here is the start of the explanation about add()",
        }}]},
        {"choices": [{"finish_reason": "length", "message": {
            "content": "Continuing the explanation about add() and its",
        }}]},
        {"choices": [{"finish_reason": "length", "message": {
            "content": "Final partial prose before cutoff",
        }}]},
        # Extra turn that must NOT be called (bounded!)
        {"choices": [{"finish_reason": "stop", "message": {
            "content": "Should never be reached",
        }}]},
    ])
    agent = Agent(idx, client, cfg)
    res = interleaved.run_interleaved(agent, "explain app.py", apply=False)

    # 1 initial + 2 bounded retries = 3 calls max (zero runaway!)
    assert client.calls == 1 + interleaved._MAX_TRUNCATION_RETRIES
    assert res.ok is False
    assert res.stop_reason == interleaved.STOP_TRUNCATED
    assert res.incomplete is True
    assert "Final partial prose before cutoff" in res.summary
    assert interleaved.INCOMPLETE_PROSE_MARKER in res.summary


def test_lh4_4b_reasoning_model_on_4k_context_reasoning_only_stop(tmp_path):
    """4B reasoning model on a 4k context window exhausting output budget on
    hidden reasoning (no visible content, no tool calls) emits reasoning_only,
    never reports false success, and stays bounded."""
    root, idx = _make_project(tmp_path)
    cfg = Config()
    cfg.model = "qwen3-4b-thinking"
    cfg.context_tokens = 4096
    cfg.reserve_tokens = 1024
    cfg.max_tokens_answer = 1500

    events = []
    client = _ScriptedRawTools([
        {"choices": [{"finish_reason": "length", "message": {
            "content": "", "reasoning_content": "Let me think deeply..." * 80,
        }}]},
        {"choices": [{"finish_reason": "length", "message": {
            "content": "", "reasoning_content": "Still thinking..." * 80,
        }}]},
        {"choices": [{"finish_reason": "length", "message": {
            "content": "", "reasoning_content": "Ran out again..." * 80,
        }}]},
    ])
    agent = Agent(idx, client, cfg)
    res = interleaved.run_interleaved(
        agent, "explain app.py", apply=False,
        on_event=lambda k, f: events.append((k, f)),
    )

    assert res.ok is False
    assert res.stop_reason == interleaved.STOP_TRUNCATED
    assert res.incomplete is True
    assert res.finish_reason == interleaved.FINISH_REASONING_ONLY
    assert client.calls <= 1 + interleaved._MAX_TRUNCATION_RETRIES
    assert any(k == "reasoning_only" for k, _ in events)
    assert "[incomplete:" in res.summary.lower()


def test_lh4_answer_inner_marks_truncated_prose_and_reply_was_cut_normalizes(tmp_path):
    """loop/answer.py: reply_was_cut recognizes all abnormal stops and
    answer_inner marks truncated non-edit prose incomplete."""
    for reason in ("length", "max_tokens", "MAX_TOKENS", "incomplete_stream",
                   "repeated_token", "reasoning_only"):
        c = SimpleNamespace(last_finish_reason=reason, stream_truncated=False)
        assert answer_mod.reply_was_cut(c) is True

    c_ok = SimpleNamespace(last_finish_reason="stop", stream_truncated=False)
    assert answer_mod.reply_was_cut(c_ok) is False

    root, idx = _make_project(tmp_path)
    cfg = Config()
    cfg.context_tokens = 4096
    cfg.reserve_tokens = 1024
    cfg.max_tokens_answer = 1024

    class TruncClient:
        last_finish_reason = "max_tokens"
        stream_truncated = False
        last_reasoning_chars = 0

        def chat(self, messages, max_tokens, **kw):
            return "Partial explanation of add(a, b) that got cut"

    agent = Agent(idx, TruncClient(), cfg)
    out = answer_mod.answer_inner(
        agent, "explain app.py", "", False, None, 1024, include_edit_format=False)
    assert "Partial explanation of add(a, b) that got cut" in out
    assert interleaved.INCOMPLETE_PROSE_MARKER in out
