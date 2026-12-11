"""WP-9020 — Bounded RLM-Style Recursive Composition & Decomposition Curricula.

Covers `pedacito.rlm_exec` (RlmBudget hard caps, RlmContext local-only
read-only sub-calls, map_chunks/chunk_text, run_rlm_script) and the
decomposition-curriculum trajectory generation in `pedacito.dataset` /
`pedacito.foundry`, plus the clean `extra_globals` / `rlm_ctx` extension point
in `pedacito.mcp_codemode` (zero regression to the existing sandbox).
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from pedacito import dataset, foundry, mcp_codemode, rlm_exec, session_ctx

_LOCAL_URL = "http://127.0.0.1:8000/v1"
_HOSTED_URL = "https://api.example.com/v1"


def _cfg(**kw):
    defaults = {
        "base_url": _LOCAL_URL,
        "provider": "",
        "server_type": "",
        "model": "test-model",
        "price_input_per_mtok": 0.0,
        "price_output_per_mtok": 0.0,
        "active_profile": "",
        "profile": "",
        "profiles": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _llm(answers=None):
    """A deterministic llm_fn returning `answers[i]` (or "ok")."""
    calls = []
    answers = list(answers) if answers else []

    def fn(prompt, chunk="", depth=0):
        calls.append({"prompt": prompt, "chunk": chunk, "depth": depth})
        if calls and answers and len(calls) <= len(answers):
            return answers[len(calls) - 1]
        return "ok"

    fn.calls = calls
    return fn


# =====================================================================
# chunk_text
# =====================================================================

def test_chunk_text_splits_with_overlap_and_bounds():
    assert rlm_exec.chunk_text("") == []
    assert rlm_exec.chunk_text("abc") == ["abc"]
    parts = rlm_exec.chunk_text("abcdefghij", max_chars=4, overlap=1)
    assert parts == ["abcd", "defg", "ghij"]
    assert all(len(p) <= 4 for p in parts)


def test_chunk_text_overlap_cannot_exceed_max_chars():
    parts = rlm_exec.chunk_text("a" * 20, max_chars=5, overlap=999)
    assert parts and all(len(p) <= 5 for p in parts)
    # overlap is clamped to max_chars-1, so the step becomes 1 (a sliding
    # window of width 5 over 20 chars -> 16 chunks).
    assert len(parts) == 16


# =====================================================================
# RlmBudget hard caps
# =====================================================================

def test_budget_hard_depth_ceiling_clamps():
    budget = rlm_exec.RlmBudget(max_depth=99)
    assert budget.max_depth == rlm_exec.MAX_DEPTH_HARD_CEILING


def test_budget_rejects_negative_or_excess_depth():
    budget = rlm_exec.RlmBudget(max_depth=2)
    with pytest.raises(rlm_exec.RlmBudgetError):
        budget.pre_call(3, 10, 100, {})
    with pytest.raises(rlm_exec.RlmBudgetError):
        budget.pre_call(-1, 10, 100, {})


def test_budget_shared_sub_call_counter():
    budget = rlm_exec.RlmBudget(max_sub_calls=3)
    for _ in range(3):
        budget.pre_call(1, 10, 100, {})
    with pytest.raises(rlm_exec.RlmBudgetError):
        budget.pre_call(1, 10, 100, {})


def test_budget_token_and_cost_caps_fail_closed_after_call():
    budget = rlm_exec.RlmBudget(max_tokens=100, max_cost_usd=0.01)
    budget.pre_call(1, 10, 100, {})
    with pytest.raises(rlm_exec.RlmBudgetError):
        budget.settle_call(None, 500, 0.0)
    budget2 = rlm_exec.RlmBudget(max_cost_usd=0.01)
    budget2.pre_call(1, 10, 100, {})
    with pytest.raises(rlm_exec.RlmBudgetError):
        budget2.settle_call(None, 10, 0.50)


def test_budget_deadline_and_cancel():
    budget = rlm_exec.RlmBudget(timeout_s=0.001)
    time.sleep(0.005)
    with pytest.raises(rlm_exec.RlmBudgetError):
        budget.pre_call(1, 10, 100, {})
    budget2 = rlm_exec.RlmBudget()
    budget2.cancel()
    assert budget2.cancel_event.is_set()
    with pytest.raises(rlm_exec.RlmBudgetError):
        budget2.pre_call(1, 10, 100, {})


def test_budget_integrates_with_run_budget_deadline():
    rb = session_ctx.RunBudget(deadline_monotonic=time.monotonic() - 1.0)
    budget = rlm_exec.RlmBudget(run_budget=rb)
    with pytest.raises(rlm_exec.RlmBudgetError):
        budget.pre_call(1, 10, 100, {})


# =====================================================================
# RlmContext sub_query
# =====================================================================

def test_sub_query_records_trace_and_budget():
    llm = _llm()
    rlm = rlm_exec.RlmContext(_cfg(), llm_fn=llm)
    out = rlm.sub_query("summarize", "some chunk text")
    assert out == "ok"
    assert rlm.budget.sub_calls == 1
    assert rlm.budget.depth_used == 1
    assert rlm.budget.tokens_used > 0
    assert len(rlm.trace) == 1
    assert rlm.trace[0]["depth"] == 1 and rlm.trace[0]["ok"] is True
    assert llm.calls and llm.calls[0]["chunk"] == "some chunk text"


def test_sub_query_redacts_chunk_and_result():
    token = "sk-" + "A" * 40

    def fn(prompt, chunk="", depth=0):
        assert token not in chunk
        return f"found token {token}"

    rlm = rlm_exec.RlmContext(_cfg(), llm_fn=fn)
    out = rlm.sub_query("extract", f"use this {token} carefully")
    assert token not in out
    assert "REDACTED" in out


def test_sub_query_taints_untrusted_chunk(monkeypatch):
    seen = []

    def fake_mark(source_kind, origin, text):
        seen.append((source_kind, origin, text))

    # taint.mark_from_text is imported lazily inside sub_query; verify it is
    # actually called by patching the taint module.
    import pedacito.taint as taint_mod
    monkeypatch.setattr(taint_mod, "mark_from_text", fake_mark)
    rlm = rlm_exec.RlmContext(_cfg(), llm_fn=_llm())
    rlm.sub_query("summarize", "a chunk")
    assert seen and seen[0][0] == "rlm_sub_query"


def test_sub_query_refuses_hosted_endpoint():
    called = []
    rlm = rlm_exec.RlmContext(
        _cfg(base_url=_HOSTED_URL),
        llm_fn=lambda p, c="", depth=0: called.append(1))
    with pytest.raises(rlm_exec.RlmSecurityError):
        rlm.sub_query("p", "c")
    assert not called


def test_auto_route_allow_hosted_true_still_refuses_hosted():
    rlm = rlm_exec.RlmContext(
        _cfg(base_url=_HOSTED_URL), auto_route_allow_hosted=True,
        llm_fn=_llm())
    with pytest.raises(rlm_exec.RlmSecurityError):
        rlm.sub_query("p")


def test_sub_query_allows_local_endpoint():
    rlm = rlm_exec.RlmContext(_cfg(base_url=_LOCAL_URL), llm_fn=_llm())
    assert rlm.sub_query("p", "c") == "ok"


def test_sub_query_allows_no_endpoint_with_injected_llm():
    rlm = rlm_exec.RlmContext(_cfg(base_url="", provider=""), llm_fn=_llm())
    assert rlm.sub_query("p") == "ok"


def test_sub_query_bounds_chunk_and_result():
    rlm = rlm_exec.RlmContext(
        _cfg(), llm_fn=lambda p, c="", depth=0: "x" * 20000,
        budget=rlm_exec.RlmBudget(max_chunk_chars=100, max_result_chars=50))
    out = rlm.sub_query("p", "y" * 5000)
    assert len(out) <= 50 + len(rlm_exec._TRUNC_NOTE)
    assert rlm_exec._TRUNC_NOTE in out


def test_sub_query_honours_depth_cap():
    rlm = rlm_exec.RlmContext(_cfg(), llm_fn=_llm(),
                              budget=rlm_exec.RlmBudget(max_depth=2))
    with pytest.raises(rlm_exec.RlmBudgetError):
        rlm.sub_query("p", depth=3)


def test_sub_query_cancelled_via_external_event():
    event = threading.Event()
    event.set()
    rlm = rlm_exec.RlmContext(_cfg(), llm_fn=_llm(), cancel_event=event)
    with pytest.raises(rlm_exec.RlmBudgetError):
        rlm.sub_query("p")


def test_read_only_cfg_pins_safe_mode_and_no_write_shell():
    rlm = rlm_exec.RlmContext(_cfg(allow_write=True, allow_shell=True,
                                   safe_mode=False), llm_fn=_llm())
    ro = rlm._read_only_cfg()
    assert ro.safe_mode is True
    assert ro.allow_write is False
    assert ro.allow_shell is False
    # The caller's config is not mutated.
    assert rlm.cfg.safe_mode is False
    assert rlm.cfg.allow_write is True


# =====================================================================
# map_chunks
# =====================================================================

def test_map_chunks_fanout_cap_is_hard():
    rlm = rlm_exec.RlmContext(_cfg(), llm_fn=_llm(),
                              budget=rlm_exec.RlmBudget(max_map_chunks=2))
    with pytest.raises(rlm_exec.RlmBudgetError):
        rlm.map_chunks(["a", "b", "c"], "summarize")


def test_map_chunks_returns_list_without_reduce():
    rlm = rlm_exec.RlmContext(_cfg(), llm_fn=_llm())
    out = rlm.map_chunks(["a", "b", "c"], "summarize")
    assert out == ["ok", "ok", "ok"]
    assert rlm.budget.sub_calls == 3


def test_map_chunks_reduce_returns_string():
    rlm = rlm_exec.RlmContext(_cfg(), llm_fn=_llm())
    out = rlm.map_chunks(["a", "b"], "summarize", reduce_prompt="combine")
    assert isinstance(out, str) and out == "ok"
    assert rlm.budget.sub_calls == 3  # 2 map + 1 reduce


def test_map_chunks_parallel_charges_shared_budget():
    rlm = rlm_exec.RlmContext(
        _cfg(), llm_fn=_llm(),
        budget=rlm_exec.RlmBudget(max_sub_calls=3))
    out = rlm.map_chunks(["a", "b", "c"], "summarize", max_workers=4)
    assert len(out) == 3
    assert rlm.budget.sub_calls == 3
    # a 4th chunk would exceed the shared call budget
    with pytest.raises(rlm_exec.RlmBudgetError):
        rlm.map_chunks(["d"], "summarize")


# =====================================================================
# run_rlm_script + mcp_codemode extra_globals
# =====================================================================

def test_run_rlm_script_binds_functions_and_reports_budget():
    out = rlm_exec.run_rlm_script(
        'parts = chunk_text("abcdefghij", max_chars=4, overlap=1)\n'
        'sums = map_chunks(parts, "summarize")\n'
        'result = len(sums)\n',
        cfg=_cfg(), llm_fn=_llm())
    assert out["ok"], out["error"]
    assert out["output"] == "3"
    assert out["sub_calls"] == 3
    assert out["depth_used"] == 1
    assert out["tokens_used"] > 0
    assert len(out["trace"]) == 3


def test_run_rlm_script_captures_sub_query_error():
    def boom(prompt, chunk="", depth=0):
        raise rlm_exec.RlmBudgetError("boom")

    out = rlm_exec.run_rlm_script(
        'result = sub_query("p", "c")\n', cfg=_cfg(), llm_fn=boom)
    assert not out["ok"]
    assert "boom" in out["error"]


def test_run_rlm_script_context_vars_bound():
    out = rlm_exec.run_rlm_script(
        'result = double(21)\n',
        cfg=_cfg(), llm_fn=_llm(),
        context_vars={"double": lambda x: x * 2})
    assert out["ok"] and out["output"] == "42"


def test_extra_globals_rejects_reserved_and_forbidden_names():
    for name in ("mcp", "print", "eval", "__import__", "json_loads"):
        with pytest.raises(mcp_codemode.CodemodeSecurityError):
            mcp_codemode.run_mcp_codemode(
                "result = 1", _cfg(), extra_globals={name: lambda: None})
    with pytest.raises(mcp_codemode.CodemodeSecurityError):
        mcp_codemode.run_mcp_codemode(
            "result = 1", _cfg(), extra_globals={"not_a_func": 42})
    with pytest.raises(mcp_codemode.CodemodeSecurityError):
        mcp_codemode.run_mcp_codemode(
            "result = 1", _cfg(), extra_globals={"bad-name": lambda: None})


def test_rlm_ctx_kwarg_binds_sub_query_map_chunks():
    rlm = rlm_exec.RlmContext(_cfg(), llm_fn=_llm())
    res = mcp_codemode.run_mcp_codemode(
        'parts = chunk_text("abcdefghij", max_chars=4, overlap=1)\n'
        'result = len(map_chunks(parts, "summarize"))\n',
        _cfg(), rlm_ctx=rlm)
    assert res.ok, res.error
    assert res.output == "3"


def test_extra_globals_does_not_weaken_existing_guards():
    # The sandbox still refuses the escape hatches even with extra globals.
    with pytest.raises(mcp_codemode.CodemodeSecurityError):
        mcp_codemode.validate_snippet("import os")
    res = mcp_codemode.run_mcp_codemode(
        "result = 2 ** 10000", _cfg(),
        extra_globals={"chunk_text": rlm_exec.chunk_text})
    assert not res.ok and "exponent" in res.error


# =====================================================================
# decomposition-curriculum trajectory generation
# =====================================================================

def _traj(path, *, verified=True, task_hash="task", messages=None, **meta):
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "metadata": {"verify_passed": verified, "task_hash": task_hash, **meta},
        "messages": messages or [
            {"role": "user", "content": "Analyze this chunk"},
            {"role": "assistant", "content": "Done"},
        ],
    }
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def test_curriculum_classifies_three_stages(tmp_path):
    root = tmp_path / "proj"
    traj = root / ".pedacito" / "trajectories"
    _traj(traj / "s1.json", task_hash="s1")  # default -> stage 1
    _traj(traj / "s2.json", task_hash="s2", map_reduce=True)
    _traj(traj / "s3.json", task_hash="s3", files_edited=3)
    examples = dataset.build_decomposition_curriculum([root])
    stages = {e["stage"] for e in examples}
    assert stages == set(dataset.CURRICULUM_STAGES)


def test_curriculum_drops_unverified(tmp_path):
    traj = tmp_path / ".pedacito" / "trajectories"
    _traj(traj / "unverified.json", verified=None)
    examples = dataset.build_decomposition_curriculum([tmp_path])
    assert examples == []


def test_curriculum_scrubs_secrets(tmp_path):
    token = "sk-" + "a" * 40
    traj = tmp_path / ".pedacito" / "trajectories"
    _traj(traj / "secret.json", task_hash="secret",
          messages=[{"role": "user", "content": f"token {token}"},
                    {"role": "assistant", "content": "ok"}])
    examples = dataset.build_decomposition_curriculum([tmp_path])
    assert examples, "the record should survive redaction"
    serialized = json.dumps(examples[0])
    assert token not in serialized
    assert "REDACTED" in serialized


def test_curriculum_trimmed_to_compact_budget(tmp_path):
    traj = tmp_path / ".pedacito" / "trajectories"
    _traj(traj / "big.json", task_hash="big",
          messages=[{"role": "user", "content": "short"},
                    {"role": "assistant", "content": "x" * 20000},
                    {"role": "assistant", "content": "tail"}])
    examples = dataset.build_decomposition_curriculum([tmp_path])
    assert examples
    text = json.dumps(examples[0])
    # 2048 tokens ~ 8192 chars budget
    assert len(text) < 12000


def test_curriculum_rejects_unknown_tier(tmp_path):
    with pytest.raises(ValueError, match="unsupported"):
        dataset.build_decomposition_curriculum([tmp_path], target_tier="bogus")


def test_export_curriculum_writes_jsonl_and_adds_synthetic(tmp_path):
    out = tmp_path / "curriculum.jsonl"
    result = dataset.export_decomposition_curriculum(tmp_path, out)
    assert result["ok"]
    assert result["examples"] == 3  # synthetic seeds when no real traces
    assert out.is_file()
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [r["stage"] for r in rows] == list(dataset.CURRICULUM_STAGES)
    assert all(r["metadata"]["curriculum"] == "decomposition_curriculum"
               for r in rows)


def test_export_curriculum_orders_by_stage(tmp_path):
    traj = tmp_path / ".pedacito" / "trajectories"
    _traj(traj / "m.json", task_hash="m", files_edited=3)      # stage 3
    _traj(traj / "a.json", task_hash="a")                       # stage 1
    out = tmp_path / "curriculum.jsonl"
    result = dataset.export_decomposition_curriculum(
        tmp_path, out, include_synthetic=False)
    assert result["ok"]
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    stage_order = {s: i for i, s in enumerate(dataset.CURRICULUM_STAGES)}
    assert rows[0]["stage"] == dataset.CURRICULUM_STAGES[0]
    assert rows[-1]["stage"] == dataset.CURRICULUM_STAGES[2]
    assert [stage_order[r["stage"]] for r in rows] == \
        sorted(stage_order[r["stage"]] for r in rows)


def test_foundry_wires_decomposition_curriculum_recipe(tmp_path):
    assert "decomposition_curriculum" in foundry.DATASET_RECIPES
    out = tmp_path / "curriculum.jsonl"
    result = foundry.build_curriculum_dataset(tmp_path, out, max_examples=10)
    assert result["ok"]
    assert result["path"] == str(out)
    assert result["examples"] >= 1
    assert out.is_file()
