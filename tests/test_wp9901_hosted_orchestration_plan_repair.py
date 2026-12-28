"""WP-9901 Part A (slice 3C): hosted orchestration + plan self-repair tests.

Offline, deterministic, $0-spend coverage of the WP-9901 Part A working-tree
changes:

* hosted output-token budgets (:mod:`pedacito.config.budgets`), the transport
  clamp and the bounded one-raise output-cap escalation in ``interleaved``;
* a 3-mock loopback mini-dogfooding run over real 127.0.0.1 HTTP: hosted
  parent wire budget >= 8192, a >3,500-token ``write_file`` payload, a
  ``finish_reason: "length"`` truncated write turn recovering via chunked
  continuation, and explicit hosted ``general`` delegation across distinct
  configured profiles under a strict $5.00 cap with real patched-back files;
* hosted authority refusals: ``local_only``, local parent without
  ``auto_route_allow_hosted``, over-cap dispatch before wire, and unknown
  profile discovery listing configured names;
* profile/model-ID resolution spellings + task schema profile discovery;
* GUI/TUI strict-budget parity (``_apply_budget_options``, plan-execute route
  forwarding, ``_JobBudgetScope``, TUI session config loading);
* plan prose-path downgrade (user-config / runtime paths) and the bounded
  one-pass plan self-repair with security boundaries preserved.

The mock endpoints use reserved ``.test`` hostnames that a patched resolver
pins to 127.0.0.1, so hosted-classified endpoints stay strictly loopback: if
the resolver patch were ever missing the names fail closed instead of reaching
the real network.
"""
from __future__ import annotations

import io
import json
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import (  # noqa: E402
    delegation_plan,
    index as index_mod,
    interleaved,
    leases,
    plan as plan_mod,
    session_ctx,
    subagent,
    tools as tools_mod,
)
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.config import budgets as budgets_mod  # noqa: E402
from pedacito.llm import LLMClient, estimate_tokens  # noqa: E402
from pedacito.tools import execution as exec_tools  # noqa: E402
from pedacito.tools import schema as schema_mod  # noqa: E402
from pedacito.workspace_overlay import VirtualWorkspace  # noqa: E402
from tests.helpers.v092_harnesses import (  # noqa: E402
    LoopbackMultiProviderServer,
)

HOST_A = "mock-a.wp9901.test"
HOST_B = "mock-b.wp9901.test"
HOST_C = "mock-c.wp9901.test"
PARENT_MODEL = "wp9901-parent-model"
WORKER_B_MODEL = "wp9901-beta-coder"
WORKER_C_MODEL = "wp9901-gamma-model"

REPORT_LINES = tuple(
    f"line {i:03d}: alpha beta gamma delta epsilon zeta eta theta"
    for i in range(300)
)
BIG_REPORT = ('"""Generated report data."""\n\nREPORT_LINES = [\n'
              + "".join(f'    "{line}",\n' for line in REPORT_LINES)
              + "]\n")
ANCHOR_REPORT = ('"""Generated report data."""\n\nREPORT_LINES = [\n'
                 '    "ANCHOR",\n]\n')


@pytest.fixture(autouse=True)
def _isolate_subagent_singletons():
    """Keep scheduler/lease singletons clean across tests (WP-9109 pattern)."""
    leases.reset_default_lease_manager()
    subagent._active_schedulers.clear()
    yield
    leases.reset_default_lease_manager()
    subagent._active_schedulers.clear()


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _project(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    (root / "app.py").write_text("def add(a, b):\n    return a + b\n",
                                 encoding="utf-8")
    idx = index_mod.build([str(root)], Config(), client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx


def _install_hosted_dns(monkeypatch, ports_by_host: dict) -> None:
    """Pin the reserved ``.wp9901.test`` mock hostnames to 127.0.0.1.

    The names are never resolvable for real, so a missing patch fails closed
    (connection error) instead of touching the external network.
    """
    real_getaddrinfo = socket.getaddrinfo

    def _fake(host, port, *args, **kwargs):
        if isinstance(host, str):
            key = host.lower()
            if key in ports_by_host:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                         ("127.0.0.1", ports_by_host[key]))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _fake)


def _profiles(parent_url: str, b_url: str, c_url: str) -> dict:
    return {
        "host_a": {
            "base_url": parent_url, "model": PARENT_MODEL,
            "provider": "acmeproxy", "api_key": "sk-wp9901-parent-0000",
            "price_input_per_mtok": 1.0, "price_output_per_mtok": 2.0,
        },
        "host_b": {
            "base_url": b_url, "model": WORKER_B_MODEL,
            "provider": "betaproxy", "api_key": "sk-wp9901-beta-0000",
            "price_input_per_mtok": 1.0, "price_output_per_mtok": 2.0,
            "supported_thinking_levels": ["low", "medium", "high"],
            "aliases": ["Beta Worker"],
        },
        "host_c": {
            "base_url": c_url, "model": WORKER_C_MODEL,
            "provider": "gammaproxy", "api_key": "sk-wp9901-gamma-0000",
            "price_input_per_mtok": 1.0, "price_output_per_mtok": 2.0,
        },
    }


def _hosted_cfg(parent_url: str, b_url: str, c_url: str, **kw) -> Config:
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.allow_write = True
    cfg.allow_subagents = True
    cfg.context_tokens = 65536
    cfg.reserve_tokens = 1024
    cfg.base_url = parent_url
    cfg.model = PARENT_MODEL
    cfg.provider = "acmeproxy"
    cfg.api_key = "sk-wp9901-parent-0000"
    cfg.active_profile = "host_a"
    cfg.auto_route_allow_hosted = False
    cfg.profiles = _profiles(parent_url, b_url, c_url)
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _openai_body(tool_calls, finish_reason: str) -> dict:
    return {
        "id": "chatcmpl-wp9901",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "mock",
        "choices": [{"index": 0, "finish_reason": finish_reason,
                     "message": {"role": "assistant", "content": None,
                                 "tool_calls": tool_calls}}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 12},
    }


def _write_call(call_id: str, file: str, content: str) -> dict:
    return {"id": call_id, "type": "function", "function": {
        "name": "write_file",
        "arguments": json.dumps({"file": file, "content": content})}}


def _finish_call(call_id: str, summary: str) -> dict:
    return {"id": call_id, "type": "function", "function": {
        "name": "finish", "arguments": json.dumps({"summary": summary})}}


def _chat_requests(srv: LoopbackMultiProviderServer) -> list:
    return [r for r in srv.requests
            if r.get("path", "").endswith("/chat/completions")]


# ==========================================================================
# 1. Hosted output budgets (config/budgets.py) - offline unit coverage
# ==========================================================================

def test_hosted_budget_defaults_above_legacy_3000_and_aliases_agree():
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "mock-model"
    cfg.provider = "acme"
    cfg.active_tier = "hosted"          # declared hosted billing class
    assert budgets_mod.HOSTED_DEFAULT_OUTPUT_TOKENS >= 8192
    budget = budgets_mod.effective_hosted_output_budget(cfg)
    assert budget >= 8192
    # The old bare 3000 default must never come back for a hosted turn.
    assert budget > 3000
    # Readable aliases resolve identically.
    assert budgets_mod.effective_output_budget(cfg) == budget
    assert budgets_mod.resolve_effective_output_budget(cfg) == budget
    from pedacito import billing
    assert billing.effective_hosted_output_budget(cfg) == budget
    # Unknown catalog/provider ceiling => the hosted default stands.
    assert budgets_mod.hosted_output_token_ceiling(cfg) == 0


def test_hosted_budget_explicit_values_win_and_ceiling_bounds_them(
        monkeypatch):
    # Explicit user/profile value wins over the hosted default.
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "mock-model"
    cfg.active_tier = "hosted"
    cfg.max_tokens_answer = 4000
    cfg.sources["max_tokens_answer"] = "profile 'p' (explicit)"
    assert budgets_mod.effective_hosted_output_budget(cfg) == 4000
    # An explicit per-call request wins outright (bounded by the ceiling).
    assert budgets_mod.effective_hosted_output_budget(cfg, 5000) == 5000

    # A known provider/catalog ceiling bounds every hosted resolution.
    monkeypatch.setattr(budgets_mod, "hosted_catalog_output_tokens",
                        lambda _cfg: 3000)
    assert budgets_mod.hosted_output_token_ceiling(cfg) == 3000
    assert budgets_mod.effective_hosted_output_budget(cfg) == 3000
    assert budgets_mod.effective_hosted_output_budget(cfg, 5000) == 3000
    # clamp never raises above the requested value and never above ceiling.
    assert budgets_mod.clamp_hosted_output_tokens(cfg, 2500) == 2500
    assert budgets_mod.clamp_hosted_output_tokens(cfg, 99999) == 3000
    # A configured provider cap lower than the catalog cap also wins.
    cfg.max_output_tokens = 2048
    assert budgets_mod.hosted_output_token_ceiling(cfg) == 2048


def test_local_budget_behaviour_is_unchanged():
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "local-model"
    # No hosted signal: historical 3000 default and request passthrough.
    assert budgets_mod.effective_hosted_output_budget(cfg) == 3000
    assert budgets_mod.effective_hosted_output_budget(cfg, 1200) == 1200
    assert budgets_mod.clamp_hosted_output_tokens(cfg, 99999) == 99999
    local_tier = Config()
    local_tier.base_url = "http://127.0.0.1:9/v1"
    local_tier.model = "local-model"
    local_tier.active_tier = "large"
    assert budgets_mod.effective_hosted_output_budget(local_tier) == 3000


def test_responses_transport_clamps_hosted_output_to_provider_ceiling(
        monkeypatch):
    from pedacito import transport_openai
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "mock-model"
    cfg.active_tier = "hosted"
    # A catalog-advertised ceiling flows through hosted_output_token_ceiling
    # (which still applies the hosted-only gate for local endpoints).
    monkeypatch.setattr(budgets_mod, "hosted_catalog_output_tokens",
                        lambda _cfg: 4096)
    body = transport_openai.build_request(
        cfg, [{"role": "user", "content": "hi"}], 99999)
    assert body["max_output_tokens"] == 4096
    # A request below the ceiling passes through untouched.
    body2 = transport_openai.build_request(
        cfg, [{"role": "user", "content": "hi"}], 1024)
    assert body2["max_output_tokens"] == 1024
    # Local endpoints are never clamped by the hosted ceiling.
    local = Config()
    local.base_url = "http://127.0.0.1:9/v1"
    local.model = "local-model"
    body3 = transport_openai.build_request(
        local, [{"role": "user", "content": "hi"}], 99999)
    assert body3["max_output_tokens"] == 99999


# ==========================================================================
# 2. Loopback e2e: hosted parent wire budget, big write, truncation recovery
# ==========================================================================

def _loop_cfg(srv: LoopbackMultiProviderServer) -> Config:
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.allow_write = True
    cfg.context_tokens = 65536
    cfg.reserve_tokens = 1024
    cfg.base_url = srv.openai_base_url
    cfg.model = "mock-model"
    cfg.provider = "acme"
    cfg.api_key = "sk-wp9901-loop-0000"
    cfg.active_tier = "hosted"
    cfg.tier = "hosted"
    # Priced hosted model: a strict cap can reserve a conservative maximum.
    cfg.price_input_per_mtok = 1.0
    cfg.price_output_per_mtok = 2.0
    cfg.sources["price_input_per_mtok"] = "explicit"
    cfg.sources["price_output_per_mtok"] = "explicit"
    return cfg


def test_e2e_hosted_parent_wire_budget_and_big_write_payload(tmp_path):
    """A hosted parent sends max_tokens >= 8192 on the wire and lands a
    >3,500-token write_file payload in one complete turn (the old 3000
    default truncated exactly such payloads mid-JSON)."""
    root, idx = _project(tmp_path)
    assert estimate_tokens(BIG_REPORT) > 3500
    with LoopbackMultiProviderServer(models=["mock-model"],
                                     default_scenario={"text": "done"}) as srv:
        cfg = _loop_cfg(srv)
        budget = session_ctx.RunBudget(max_cost_usd=5.0)
        session_ctx.set_run_budget(budget, cfg)
        srv.enqueue(
            {"body": _openai_body(
                [_write_call("call_big", "generated_report.py", BIG_REPORT)],
                "tool_calls")},
            {"body": _openai_body(
                [_finish_call("call_fin", "wrote the full report")],
                "tool_calls")},
        )
        agent = Agent(idx, LLMClient(cfg), cfg)
        res = interleaved.run_interleaved(
            agent,
            "Create generated_report.py with the full generated report.",
            apply=True)
        assert res.ok is True, res.error
        assert res.stop_reason == interleaved.STOP_FINISH
        assert res.changed_files == ["generated_report.py"]
        written = (root / "generated_report.py").read_text(encoding="utf-8")
        assert written == BIG_REPORT
        chats = _chat_requests(srv)
        assert chats, "the hosted parent must dispatch over the wire"
        for req in chats:
            wire = req.get("json") or {}
            assert wire.get("max_tokens", 0) >= 8192
        # The strict cap was honoured end to end (priced hosted model).
        assert budget.strict is True
        assert budget.spent_usd <= 5.0
        assert budget.reserved_usd <= 5.0


def test_e2e_truncated_write_turn_recovers_with_chunked_fallback(tmp_path):
    """A finish_reason='length' turn with clipped write_file JSON is aborted
    (never executed) and the bounded retry writes the file via a chunked
    write_file + edit_file continuation instead of discarding the turn."""
    root, idx = _project(tmp_path)
    truncated_args = json.dumps(
        {"file": "generated_report.py", "content": BIG_REPORT})[:200]
    with pytest.raises(ValueError):
        json.loads(truncated_args)          # the clip really is invalid JSON
    with LoopbackMultiProviderServer(models=["mock-model"],
                                     default_scenario={"text": "done"}) as srv:
        cfg = _loop_cfg(srv)
        edit_args = {"file": "generated_report.py",
                     "search": '    "ANCHOR",\n',
                     "replace": "".join(f'    "{line}",\n'
                                        for line in REPORT_LINES)}
        srv.enqueue(
            # Turn 1: output-cap truncation mid write_file JSON.
            {"body": _openai_body(
                [{"id": "call_trunc", "type": "function", "function": {
                    "name": "write_file", "arguments": truncated_args}}],
                "length")},
            # Turn 2: chunked continuation - small write + edit append.
            {"body": _openai_body(
                [_write_call("call_w1", "generated_report.py", ANCHOR_REPORT),
                 {"id": "call_e1", "type": "function", "function": {
                     "name": "edit_file",
                     "arguments": json.dumps(edit_args)}}],
                "tool_calls")},
            # Turn 3: clean finish.
            {"body": _openai_body(
                [_finish_call("call_fin", "wrote the full report")],
                "tool_calls")},
        )
        events: list = []
        agent = Agent(idx, LLMClient(cfg), cfg)
        res = interleaved.run_interleaved(
            agent,
            "Create generated_report.py with the full generated report.",
            apply=True,
            on_event=lambda kind, fields: events.append((kind, fields)))
        assert res.ok is True, res.error
        assert res.stop_reason == interleaved.STOP_FINISH
        written = (root / "generated_report.py").read_text(encoding="utf-8")
        assert written == BIG_REPORT
        # Telemetry: one write-aware truncation + one bounded retry.
        trunc = [f for k, f in events if k == "truncated_turn"]
        retry = [f for k, f in events if k == "truncation_retry"]
        assert len(trunc) == 1 and len(retry) == 1
        assert trunc[0]["terminal"] == interleaved.FINISH_OUTPUT_CAP
        assert trunc[0]["write_truncation"] is True
        assert trunc[0]["will_retry"] is True
        assert trunc[0]["aborted_calls"] == ["write_file"]
        assert retry[0]["retry"] == 1
        assert retry[0]["write_truncation"] is True
        # The clipped call was aborted but its tool id stays in the transcript.
        tool_ids = [m.get("tool_call_id") for m in res.transcript
                    if m.get("role") == "tool"]
        assert {"call_trunc", "call_w1", "call_e1", "call_fin"} <= set(tool_ids)
        for req in _chat_requests(srv):
            assert (req.get("json") or {}).get("max_tokens", 0) >= 8192


def test_output_budget_escalation_is_hosted_only_and_bounded(tmp_path):
    """The one-shot output-cap raise fires only for hosted runs and never
    twice; write-aware nudges steer chunked continuation."""
    root, idx = _project(tmp_path)
    events: list = []
    hosted_cfg = Config()
    hosted_cfg.base_url = "http://127.0.0.1:9/v1"
    hosted_cfg.model = "mock-model"
    hosted_cfg.active_tier = "hosted"
    hosted_cfg.log_events = False
    ws = VirtualWorkspace(root, apply=False, cfg=hosted_cfg)
    loop = interleaved._Loop(
        Agent(idx, LLMClient(hosted_cfg), hosted_cfg), "task", ws,
        cancel_event=None, on_event=lambda k, f: events.append((k, f)))
    loop._request_max_tokens = 3000
    assert loop._maybe_escalate_output_budget(
        interleaved.FINISH_OUTPUT_CAP) is True
    assert loop._request_max_tokens >= 8192
    assert loop._output_budget_escalated is True
    # Bounded: at most one raise per run.
    assert loop._maybe_escalate_output_budget(
        interleaved.FINISH_OUTPUT_CAP) is False
    esc = [f for k, f in events if k == "output_budget_escalated"]
    assert len(esc) == 1
    assert esc[0]["previous_tokens"] == 3000
    assert esc[0]["max_tokens"] == loop._request_max_tokens
    # Non output-cap terminals never escalate.
    loop._output_budget_escalated = False
    assert loop._maybe_escalate_output_budget(interleaved.FINISH_NORMAL) \
        is False

    # A local run never escalates, even with a large explicit budget.
    local_events: list = []
    local_cfg = Config()
    local_cfg.base_url = "http://127.0.0.1:9/v1"
    local_cfg.model = "local-model"
    local_cfg.max_tokens_answer = 16384
    local_cfg.sources["max_tokens_answer"] = "explicit"
    local_ws = VirtualWorkspace(root, apply=False, cfg=local_cfg)
    local_loop = interleaved._Loop(
        Agent(idx, LLMClient(local_cfg), local_cfg), "task", local_ws,
        cancel_event=None, on_event=lambda k, f: local_events.append((k, f)))
    local_loop._request_max_tokens = 3000
    assert local_loop._maybe_escalate_output_budget(
        interleaved.FINISH_OUTPUT_CAP) is False
    assert not [k for k, _ in local_events if k == "output_budget_escalated"]

    # Nudge shapes: write truncation steers chunking, prose continues.
    write_nudge = loop._truncation_recovery_nudge(
        interleaved.FINISH_OUTPUT_CAP,
        [SimpleNamespace(name="write_file")], "")
    assert "Split the change into smaller complete calls" in write_nudge
    tool_nudge = loop._truncation_recovery_nudge(
        interleaved.FINISH_OUTPUT_CAP, [SimpleNamespace(name="read")], "")
    assert "Re-emit from the last committed state" in tool_nudge
    prose_nudge = loop._truncation_recovery_nudge(
        interleaved.FINISH_OUTPUT_CAP, None, "some partial prose")
    assert "Continue concisely" in prose_nudge
    assert loop._is_write_truncation(
        [SimpleNamespace(name="edit_file")], "") is True
    assert loop._is_write_truncation(
        None, 'clipped {"write_file": {"file": "a.py", "content": "...') \
        is True
    assert loop._is_write_truncation(None, "plain prose only") is False


# ==========================================================================
# 3. 3-mock hosted delegation e2e (strict $5.00 cap) + negative controls
# ==========================================================================

def _delegation_stack(tmp_path, monkeypatch):
    """Three loopback mocks + DNS pinning + a hosted parent config."""
    root, idx = _project(tmp_path)
    srv_a = LoopbackMultiProviderServer(models=[PARENT_MODEL]).start()
    srv_b = LoopbackMultiProviderServer(models=[WORKER_B_MODEL]).start()
    srv_c = LoopbackMultiProviderServer(models=[WORKER_C_MODEL]).start()
    _install_hosted_dns(monkeypatch, {
        HOST_A: srv_a.port, HOST_B: srv_b.port, HOST_C: srv_c.port})
    parent_url = f"http://{HOST_A}:{srv_a.port}/v1"
    b_url = f"http://{HOST_B}:{srv_b.port}/v1"
    c_url = f"http://{HOST_C}:{srv_c.port}/v1"
    cfg = _hosted_cfg(parent_url, b_url, c_url)
    return root, idx, cfg, srv_a, srv_b, srv_c


def test_e2e_hosted_parent_delegates_general_workers_under_strict_cap(
        tmp_path, monkeypatch):
    """The full production fan-out: a hosted parent (auto_route_allow_hosted
    False) delegates two write-capable `general` subagents across two more
    hosted profiles/endpoints under a strict $5.00 RunBudget; real files are
    patched back into the project and every hosted wire budget is >= 8192."""
    root, idx, cfg, srv_a, srv_b, srv_c = _delegation_stack(tmp_path,
                                                            monkeypatch)
    budget = session_ctx.RunBudget(max_cost_usd=5.0)
    session_ctx.set_run_budget(budget, cfg)
    srv_b.enqueue(
        {"tool_calls": [{"id": "wb1", "name": "write_file",
                         "arguments": {"file": "worker_b_result.py",
                                       "content": "RESULT_B = 2\n"}}]},
        {"tool_calls": [{"id": "wb2", "name": "finish",
                         "arguments": {"summary": "worker b wrote its "
                                                  "result"}}]},
    )
    srv_c.enqueue(
        {"tool_calls": [{"id": "wc1", "name": "write_file",
                         "arguments": {"file": "worker_c_result.py",
                                       "content": "RESULT_C = 3\n"}}]},
        {"tool_calls": [{"id": "wc2", "name": "finish",
                         "arguments": {"summary": "worker c wrote its "
                                                  "result"}}]},
    )
    client = LLMClient(cfg)
    out = exec_tools.tool_task_dispatch(idx, cfg, client, {
        "role": "general",
        "tasks": [
            {"role": "general",
             "content": "Write worker_b_result.py containing RESULT_B = 2",
             "profile": "host_b", "evidence_scope": ["worker_b_result.py"]},
            {"role": "general",
             "content": "Write worker_c_result.py containing RESULT_C = 3",
             "profile": "host_c", "evidence_scope": ["worker_c_result.py"]},
        ],
    })
    # Both hosted workers ran to done on their own distinct profiles.
    assert "status=done" in out, out
    assert "host_b" in out and "host_c" in out
    assert WORKER_B_MODEL in out and WORKER_C_MODEL in out
    # Actual patch/file results landed in the project root.
    assert (root / "worker_b_result.py").read_text(
        encoding="utf-8") == "RESULT_B = 2\n"
    assert (root / "worker_c_result.py").read_text(
        encoding="utf-8") == "RESULT_C = 3\n"
    # Each worker dispatched to its OWN hosted endpoint/model over the wire.
    b_chats = _chat_requests(srv_b)
    c_chats = _chat_requests(srv_c)
    assert b_chats and {r.get("model") for r in b_chats} == {WORKER_B_MODEL}
    assert c_chats and {r.get("model") for r in c_chats} == {WORKER_C_MODEL}
    for req in b_chats + c_chats:
        assert (req.get("json") or {}).get("max_tokens", 0) >= 8192
    # The strict $5.00 cap never overshot.
    assert budget.strict is True
    assert budget.spent_usd <= 5.0
    assert budget.reserved_usd <= 5.0
    # The parent endpoint itself was never silently billed.
    assert _chat_requests(srv_a) == []


def test_e2e_local_only_refuses_hosted_delegation_with_zero_dispatch(
        tmp_path, monkeypatch):
    """local_only is a hard invariant: even a hosted parent refuses, and no
    HTTP request leaves for any mock endpoint."""
    root, idx, cfg, srv_a, srv_b, srv_c = _delegation_stack(tmp_path,
                                                            monkeypatch)
    cfg.local_only = True
    assert delegation_plan.hosted_delegation_allowed(
        cfg, local_only=True,
        parent_res=SimpleNamespace(is_hosted=True)) is False
    out = exec_tools.tool_task_dispatch(idx, cfg, LLMClient(cfg), {
        "role": "general", "content": "write it", "profile": "host_b",
        "evidence_scope": ["worker_b_result.py"]})
    assert out.startswith("ERROR")
    assert "refused" in out and "local_only" in out
    assert srv_a.requests == [] and srv_b.requests == [] \
        and srv_c.requests == []
    assert not (root / "worker_b_result.py").exists()


def test_e2e_local_parent_without_optin_refuses_hosted_delegation(
        tmp_path, monkeypatch):
    """A local parent without auto_route_allow_hosted never auto-routes to a
    hosted worker; the opt-in flag is what unlocks local -> hosted."""
    root, idx, cfg, srv_a, srv_b, srv_c = _delegation_stack(tmp_path,
                                                            monkeypatch)
    local_cfg = Config()
    local_cfg.log_events = False
    local_cfg.log_sessions = False
    local_cfg.allow_write = True
    local_cfg.allow_subagents = True
    local_cfg.base_url = f"http://127.0.0.1:{srv_a.port}/v1"
    local_cfg.model = PARENT_MODEL
    local_cfg.provider = "acmeproxy"
    local_cfg.active_profile = "loc"
    local_cfg.auto_route_allow_hosted = False
    local_cfg.profiles = {
        "loc": {"base_url": local_cfg.base_url, "model": PARENT_MODEL},
        "host_b": cfg.profiles["host_b"],
    }
    assert delegation_plan.parent_profile_is_hosted(local_cfg) is False
    assert delegation_plan.hosted_delegation_allowed(local_cfg) is False
    # Hosted parent needs no opt-in; local parent only with the opt-in.
    assert delegation_plan.hosted_delegation_allowed(cfg) is True
    opted_in = Config()
    for attr in ("log_events", "log_sessions", "allow_write",
                 "allow_subagents", "base_url", "model", "provider",
                 "active_profile", "profiles"):
        setattr(opted_in, attr, getattr(local_cfg, attr))
    opted_in.auto_route_allow_hosted = True
    assert delegation_plan.hosted_delegation_allowed(opted_in) is True

    out = exec_tools.tool_task_dispatch(idx, local_cfg,
                                        LLMClient(local_cfg), {
        "role": "general", "content": "write it", "profile": "host_b",
        "evidence_scope": ["worker_b_result.py"]})
    assert out.startswith("ERROR")
    assert "refused" in out and "auto_route_allow_hosted" in out
    assert srv_a.requests == [] and srv_b.requests == [] \
        and srv_c.requests == []
    assert not (root / "worker_b_result.py").exists()


def test_e2e_strict_cap_exceeded_refuses_worker_before_dispatch(
        tmp_path, monkeypatch):
    """A strict cap the worker reservation cannot fit refuses the child
    BEFORE any HTTP dispatch (ledger/policy refusal, zero wire requests)."""
    root, idx, cfg, srv_a, srv_b, srv_c = _delegation_stack(tmp_path,
                                                            monkeypatch)
    budget = session_ctx.RunBudget(max_cost_usd=0.0001)
    session_ctx.set_run_budget(budget, cfg)
    out = exec_tools.tool_task_dispatch(idx, cfg, LLMClient(cfg), {
        "role": "general", "content": "write it", "profile": "host_b",
        "evidence_scope": ["worker_b_result.py"]})
    assert out.startswith("ERROR")
    assert "budget refused" in out and "Strict cost cap" in out
    assert srv_a.requests == [] and srv_b.requests == [] \
        and srv_c.requests == []
    assert not (root / "worker_b_result.py").exists()
    assert budget.spent_usd == 0.0


def test_unknown_profile_error_lists_configured_names(tmp_path, monkeypatch):
    """An unresolvable profile returns an actionable missing_profile error
    that enumerates every configured profile name."""
    root, idx, cfg, srv_a, srv_b, srv_c = _delegation_stack(tmp_path,
                                                            monkeypatch)
    out = exec_tools.tool_task_dispatch(idx, cfg, LLMClient(cfg), {
        "role": "general", "content": "write it", "profile": "nope-9000",
        "evidence_scope": ["x.py"]})
    assert out.startswith("ERROR")
    assert "nope-9000" in out
    for name in ("host_a", "host_b", "host_c"):
        assert name in out
    assert srv_a.requests == [] and srv_b.requests == [] \
        and srv_c.requests == []


# ==========================================================================
# 4. Profile/model-ID resolution & task schema discovery (offline)
# ==========================================================================

def test_profile_ref_resolution_spellings_and_authority():
    cfg = _hosted_cfg(
        f"http://{HOST_A}:9101/v1", f"http://{HOST_B}:9102/v1",
        f"http://{HOST_C}:9103/v1")
    # Exact configured profile name.
    res, issues = delegation_plan.resolve_profile_ref(cfg, "host_b")
    assert res is not None and issues == []
    assert (res.profile_name, res.model_id, res.is_hosted) == (
        "host_b", WORKER_B_MODEL, True)
    # Bare model id, provider/model pair and alias.
    for ref in (WORKER_B_MODEL, f"betaproxy/{WORKER_B_MODEL}", "Beta Worker"):
        res2, issues2 = delegation_plan.resolve_profile_ref(cfg, ref)
        assert res2 is not None and issues2 == [], (ref, issues2)
        assert res2.profile_name == "host_b"
    # <profile>:<thinking> carries the effort through.
    res3, issues3 = delegation_plan.resolve_profile_ref(cfg, "host_b:low")
    assert res3 is not None and issues3 == []
    assert res3.profile_name == "host_b" and res3.thinking_effort == "low"
    # provider/model#variant strips the non-thinking variant suffix.
    res4, issues4 = delegation_plan.resolve_profile_ref(
        cfg, f"{WORKER_B_MODEL}#high")
    assert res4 is not None and issues4 == []
    assert res4.profile_name == "host_b" and res4.thinking_effort == "high"
    # Unknown ref: actionable missing_profile listing configured names.
    bad, bad_issues = delegation_plan.resolve_profile_ref(cfg, "nope-9000")
    assert bad is None
    assert any(i.code == "missing_profile" and i.blocking for i in bad_issues)
    message = bad_issues[0].message
    assert "Available profiles:" in message
    for name in ("host_a", "host_b", "host_c"):
        assert name in message
    # Parent hosted authority comes from the parent's own endpoint.
    assert delegation_plan.parent_profile_is_hosted(cfg) is True
    assert delegation_plan.hosted_delegation_allowed(cfg) is True
    assert delegation_plan.hosted_delegation_allowed(cfg, local_only=True) \
        is False


def test_task_schema_advertises_configured_profile_names():
    cfg = Config()
    cfg.allow_subagents = True
    assert schema_mod.configured_profile_names(cfg) == []
    cfg.profiles = {"host_c": {"model": WORKER_C_MODEL},
                    "host_a": {"model": PARENT_MODEL},
                    "host_b": {"model": WORKER_B_MODEL}}
    assert schema_mod.configured_profile_names(cfg) == [
        "host_a", "host_b", "host_c"]
    # Compact function tool: names ride on the description.
    compact = schema_mod.task_tool_schema(cfg)
    assert "Configured profiles: host_a, host_b, host_c." in \
        compact["function"]["description"]
    # Extended function tool: names ride on the profile argument too.
    extended = schema_mod.task_tool_schema(cfg, extended=True)
    profile_desc = extended["function"]["parameters"]["properties"]["profile"]\
        ["description"]
    assert "host_a" in profile_desc and "host_c" in profile_desc
    # The gather schema exposes the same discovery on the task profile prop.
    schema = tools_mod.schema_for(cfg)
    assert "profile" in schema["properties"]
    assert "Configured profiles: host_a, host_b, host_c." in \
        schema["properties"]["profile"]["description"]
    # No profiles configured => no note anywhere (byte-stable schema).
    bare = Config()
    bare.allow_subagents = True
    bare_schema = schema_mod.task_tool_schema(bare)
    assert "Configured profiles" not in bare_schema["function"]["description"]


# ==========================================================================
# 5. GUI/TUI strict budget parity
# ==========================================================================

def test_gui_apply_budget_options_propagates_and_never_downgrades_strict():
    from pedacito.gui import jobs as jobs_mod
    # Positive cap + strict upgrade from a request body.
    cfg = Config()
    cfg.sources = {}
    jobs_mod._apply_budget_options(
        cfg, {"max_cost_usd": "5.0", "strict_cost_budget": "true"})
    assert cfg.max_cost == 5.0 and cfg.strict_cost_budget is True
    assert cfg.sources.get("max_cost") == "gui request"
    assert cfg.sources.get("strict_cost_budget") == "gui request"
    # Alias keys (max_cost / strict_cost) coerce the same way.
    cfg2 = Config()
    cfg2.sources = {}
    jobs_mod._apply_budget_options(cfg2, {"max_cost": 2.5, "strict_cost": 1})
    assert cfg2.max_cost == 2.5 and cfg2.strict_cost_budget is True
    # An advisory request never downgrades a configured strict cap.
    cfg3 = Config()
    cfg3.max_cost = 5.0
    cfg3.strict_cost_budget = True
    cfg3.sources = {}
    jobs_mod._apply_budget_options(
        cfg3, {"strict_cost_budget": False, "max_cost_usd": ""})
    assert cfg3.strict_cost_budget is True and cfg3.max_cost == 5.0
    # Invalid values are ignored (no bool/NaN/negative coercion).
    cfg4 = Config()
    cfg4.sources = {}
    jobs_mod._apply_budget_options(
        cfg4, {"max_cost_usd": "abc", "strict_cost_budget": "maybe"})
    jobs_mod._apply_budget_options(cfg4, {"max_cost_usd": -1})
    jobs_mod._apply_budget_options(cfg4, {"max_cost_usd": True})
    assert cfg4.max_cost == 0.0 and cfg4.strict_cost_budget is False
    # Strict config resolves as strict mode - never advisory/uncapped.
    strict, cap, mode = jobs_mod._budget_settings(cfg)
    assert (strict, cap, mode) == (True, 5.0, "strict")


def test_gui_job_budget_scope_uses_configured_strict_cap(tmp_path):
    from pedacito.gui import jobs as jobs_mod
    root = tmp_path / "proj"
    root.mkdir()
    cfg = Config()
    cfg.max_cost = 5.0
    cfg.strict_cost_budget = True
    cfg.price_input_per_mtok = 1.0
    cfg.price_output_per_mtok = 2.0
    cfg.sources = {}
    scope = jobs_mod._JobBudgetScope(None, cfg, root=root)
    with scope:
        assert scope.strict is True
        assert scope.max_cost == 5.0
        assert scope.mode == "strict"
        assert scope.active is True
        assert scope.ledger is not None
        assert scope.receipt_path is not None
        assert scope.receipt_path.parent == root / ".pedacito" / "receipts"
        assert scope.preflight_error == ""
    # A bare config with no cap stays uncapped (no fake strict mode).
    bare = Config()
    bare.sources = {}
    bare_scope = jobs_mod._JobBudgetScope(None, bare, root=root)
    assert (bare_scope.strict, bare_scope.max_cost, bare_scope.mode) == (
        False, 0.0, "uncapped")


def test_plan_execute_route_forwards_budget_body_fields(tmp_path,
                                                         monkeypatch):
    from pedacito.gui import server
    from pedacito.gui import jobs as jobs_mod
    from pedacito.gui.routes import jobs as route_jobs
    root = tmp_path / "proj"
    root.mkdir()
    (root / "PLAN.md").write_text("- [ ] do the thing\n", encoding="utf-8")
    cfg = Config()
    cfg.sources = {}
    cfg.permission_mode = "ask"
    state = route_jobs.STATE
    monkeypatch.setattr(state, "root", root)
    monkeypatch.setattr(state, "cfg", cfg)
    monkeypatch.setattr(state, "plan_path", None)
    monkeypatch.setattr(state, "job", None)
    monkeypatch.setattr(state, "bus",
                        SimpleNamespace(publish=lambda *a, **k: None))
    monkeypatch.setattr(server, "plan_payload",
                        lambda: {"exists": True, "path": "PLAN.md"})
    captured: dict = {}

    def fake_spawn(kind, title, fn, echo=None):
        captured["kind"] = kind
        captured["fn"] = fn
        return SimpleNamespace(id="job_wp9901")

    monkeypatch.setattr(jobs_mod, "spawn", fake_spawn)
    monkeypatch.setattr(jobs_mod, "run_auto",
                        lambda job, opts: captured.update(opts=opts))

    status, body = route_jobs._plan_execute(None, {
        "max_cost_usd": 5.0, "strict_cost_budget": True})
    assert status == 200 and body["ok"] and body["job"] == "job_wp9901"
    assert captured["kind"] == "auto"
    captured["fn"](SimpleNamespace())
    opts = captured["opts"]
    assert opts["max_cost_usd"] == 5.0
    assert opts["strict_cost_budget"] is True

    # Empty/None budget fields are not forwarded at all.
    captured.clear()
    status, body = route_jobs._plan_execute(
        None, {"max_cost_usd": None, "strict_cost_budget": ""})
    assert status == 200
    captured["fn"](SimpleNamespace())
    assert "max_cost_usd" not in captured["opts"]
    assert "strict_cost_budget" not in captured["opts"]


def test_tui_session_config_preserves_strict_budget(tmp_path, monkeypatch):
    from pedacito.tui import session as tui_session
    root = tmp_path / "proj"
    root.mkdir()
    strict_cfg = Config()
    strict_cfg.max_cost = 5.0
    strict_cfg.strict_cost_budget = True
    monkeypatch.setattr(tui_session.config_mod, "load", lambda **kw: strict_cfg)
    # The loader preserves the configured strict budget (no Config() fallback).
    assert tui_session._load_session_config(root) is strict_cfg
    # A broken config still opens a usable default session.
    def boom(**kw):
        raise RuntimeError("broken config")
    monkeypatch.setattr(tui_session.config_mod, "load", boom)
    fallback = tui_session._load_session_config(root)
    assert isinstance(fallback, Config) and fallback.max_cost == 0.0
    # A headless session built without a cfg picks up the strict budget.
    monkeypatch.setattr(tui_session.config_mod, "load",
                        lambda **kw: strict_cfg)
    out = io.StringIO()
    sess = tui_session.TuiSession(root, None, headless=True, stdout=out,
                                  width=120, height=30, lang="en")
    try:
        assert sess.cfg is strict_cfg
        assert sess.cfg.max_cost == 5.0
        assert sess.cfg.strict_cost_budget is True
    finally:
        sess.close()


# ==========================================================================
# 6. Auto plan check & bounded one-pass self-repair
# ==========================================================================

def _plan_file(root: Path, text: str) -> Path:
    path = root / "PLAN.md"
    path.write_text(text, encoding="utf-8")
    return path


def test_runtime_prose_paths_do_not_hard_block_auto(tmp_path):
    """User-config/home-relative/OS-runtime paths and bare runtime filenames
    in prose downgrade to warnings; Auto is not blocked by missing_file /
    path_escape for them."""
    root, _idx = _project(tmp_path)
    plan_path = _plan_file(root, (
        "# Plan\n\n"
        "- [ ] Review ~/.config/pedacito/model_catalog.pin.json handling "
        "in app.py\n"
        "- [ ] Inspect /tmp/build.log for catalog misses and bare "
        "model_catalog.pin.json mentions\n"
        "- [ ] Update app.py to log the catalog source\n"))
    issues, _impact = plan_mod.check_plan(root, plan_path, None)
    blocking = [i for i in plan_mod.blocking_issues(issues)
                if i.code != "invalid_plan"]
    assert blocking == [], [(i.code, i.message) for i in blocking]
    warned = {i.code for i in issues if i.severity == plan_mod.WARNING}
    assert "path_escape" in warned and "missing_file" in warned
    # The execution boundary lets the run proceed.
    assert plan_mod.gate_plan(root, plan_path, None,
                              stream=io.StringIO()) is None


def test_explicit_repo_intent_for_runtime_name_still_blocks(tmp_path):
    """A clear repo edit/create target on the runtime filename is NOT
    downgraded: 'Update model_catalog.pin.json ...' stays a blocking
    missing_file error even without any repair client."""
    root, _idx = _project(tmp_path)
    plan_path = _plan_file(
        root, "- [ ] Update model_catalog.pin.json to pin the catalog\n")
    issues, _impact = plan_mod.check_plan(root, plan_path, None)
    blocking = [i for i in plan_mod.blocking_issues(issues)]
    assert any(i.code == "missing_file" and i.severity == plan_mod.ERROR
               for i in blocking), [(i.code, i.severity) for i in blocking]
    stream = io.StringIO()
    assert plan_mod.gate_plan(root, plan_path, None, stream=stream) == 1
    rendered = stream.getvalue()
    assert "[error]" in rendered and "model_catalog.pin.json" in rendered


def test_gate_plan_self_repair_one_pass_via_callback(tmp_path):
    """A genuine structural error (forward dependency) triggers exactly one
    injected repair pass; the corrected plan is written and the gate opens."""
    root, _idx = _project(tmp_path)
    original = ("- [ ] Update app.py (depends on 3)\n"
                "- [ ] Add helper.py\n"
                "- [ ] Verify tests pass\n")
    plan_path = _plan_file(root, original)
    issues, _impact = plan_mod.check_plan(root, plan_path, None)
    repairable = plan_mod.repairable_plan_issues(issues)
    assert [i.code for i in repairable] == ["task_order"]
    calls: list = []

    def repair_cb(prompt, plan_text, blocker_text, **kwargs):
        calls.append({"prompt": prompt, "plan_text": plan_text,
                      "blocker_text": blocker_text})
        return {"plan": "# Plan\n\n"
                        "- [ ] Add helper.py\n"
                        "- [ ] Update app.py (depends on 1)\n"
                        "- [ ] Verify tests pass\n",
                "notes": "reordered the dependency"}

    cfg = Config()
    cfg.sources = {}
    stream = io.StringIO()
    gate = plan_mod.gate_plan(root, plan_path, None, cfg=cfg,
                              repair_callback=repair_cb, stream=stream)
    assert gate is None
    assert len(calls) == 1
    fixed = plan_path.read_text(encoding="utf-8")
    assert "Add helper.py" in fixed and "(depends on 3)" not in fixed
    assert cfg._plan_repair_passes == 1
    assert cfg._plan_repair_recovered is True
    assert "resolved" in stream.getvalue()
    # The repair prompt carries the plan, the blocker text and the file path.
    assert "BLOCKERS" in calls[0]["prompt"]
    assert "PLAN FILE" in calls[0]["prompt"]
    assert "depends on later task" in calls[0]["blocker_text"]
    assert calls[0]["plan_text"] == original


def test_failed_repair_reverts_and_single_pass_is_bounded(tmp_path):
    """A repair that does not clear the blockers reverts the file byte-for-
    byte and the pass counter stops further attempts (max 1)."""
    root, _idx = _project(tmp_path)
    original = ("- [ ] Update app.py (depends on 3)\n"
                "- [ ] Add helper.py\n"
                "- [ ] Verify tests pass\n")
    plan_path = _plan_file(root, original)
    calls: list = []

    def bad_cb(**kwargs):
        calls.append(kwargs)
        # Still broken: one task claiming a dependency on task 3.
        return {"plan": "- [ ] Update app.py (depends on 3)\n"}

    cfg = Config()
    cfg.sources = {}
    stream = io.StringIO()
    gate = plan_mod.gate_plan(root, plan_path, None, cfg=cfg,
                              repair_callback=bad_cb, stream=stream)
    assert gate == 1
    assert len(calls) == 1
    # The half-rewritten checklist was restored.
    assert plan_path.read_text(encoding="utf-8") == original
    assert cfg._plan_repair_recovered is False
    # A second gate call never retries: the single pass is used up.
    gate2 = plan_mod.gate_plan(root, plan_path, None, cfg=cfg,
                               repair_callback=bad_cb, stream=io.StringIO())
    assert gate2 == 1
    assert len(calls) == 1
    assert plan_path.read_text(encoding="utf-8") == original


def test_repair_returning_prose_fails_validation_and_restores_plan(
        tmp_path):
    """A repair reply that is prose without any checklist syntax must fail
    post-repair validation (invalid_plan counts as a remaining blocker),
    restore the original plan byte-for-byte and keep the gate closed.

    Regression for the pre-fix hole: the post-repair recheck used to filter
    ``invalid_plan`` out, so a junk "repair" left a checklist-destroying
    document on disk and ``gate_plan`` returned None (Auto proceeded with a
    non-executable plan).
    """
    root, _idx = _project(tmp_path)
    original = ("- [ ] Update app.py (depends on 3)\n"
                "- [ ] Add helper.py\n"
                "- [ ] Verify tests pass\n")
    plan_path = _plan_file(root, original)
    calls: list = []

    def prose_cb(**kwargs):
        calls.append(kwargs)
        return {"plan": "I reviewed the plan.\n\nThe dependency ordering "
                        "looks correct to me.\nNo changes needed.",
                "notes": "refused to rewrite"}

    cfg = Config()
    cfg.sources = {}
    stream = io.StringIO()
    gate = plan_mod.gate_plan(root, plan_path, None, cfg=cfg,
                              repair_callback=prose_cb, stream=stream)
    assert gate == 1
    # The prose never landed: the original checklist is restored exactly.
    assert plan_path.read_text(encoding="utf-8") == original
    assert cfg._plan_repair_recovered is False
    # Exactly one bounded pass was consumed for this plan.
    assert len(calls) == 1
    assert cfg._plan_repair_passes == 1
    # A second gate call does not retry: the single pass is used up.
    gate2 = plan_mod.gate_plan(root, plan_path, None, cfg=cfg,
                               repair_callback=prose_cb,
                               stream=io.StringIO())
    assert gate2 == 1
    assert len(calls) == 1
    assert plan_path.read_text(encoding="utf-8") == original


def test_repair_single_line_junk_does_not_replace_plan_with_one_task(
        tmp_path):
    """Bare single-line junk like "No changes needed." must never be wrapped
    into a one-task replacement that silently drops every original task; the
    gate stays closed and the full original checklist is restored.

    Regression for the pre-fix milder variant: single-line replies were fed
    through ``_plan_text_from_titles`` and became a 1-task plan (gate opened,
    original tasks gone).
    """
    root, _idx = _project(tmp_path)
    original = ("- [ ] Update app.py (depends on 3)\n"
                "- [ ] Add helper.py\n"
                "- [ ] Verify tests pass\n")
    plan_path = _plan_file(root, original)
    calls: list = []

    def junk_cb(**kwargs):
        calls.append(kwargs)
        return {"plan": "No changes needed.", "notes": "refused"}

    cfg = Config()
    cfg.sources = {}
    gate = plan_mod.gate_plan(root, plan_path, None, cfg=cfg,
                              repair_callback=junk_cb, stream=io.StringIO())
    assert gate == 1
    restored = plan_path.read_text(encoding="utf-8")
    assert restored == original
    # Every original task survived; none was dropped or replaced.
    for task in ("Update app.py (depends on 3)", "Add helper.py",
                 "Verify tests pass"):
        assert task in restored
    assert "No changes needed" not in restored
    assert cfg._plan_repair_recovered is False
    assert len(calls) == 1
    assert cfg._plan_repair_passes == 1


def test_security_blockers_are_never_repaired(tmp_path):
    """Containment/sensitive/protected boundary errors block and are never
    handed to the repair model, even alongside a repairable structural
    error; the callback is not invoked."""
    root, _idx = _project(tmp_path)
    calls: list = []

    def never(**kwargs):
        calls.append(kwargs)
        return {"plan": "- [ ] everything is fine now\n"}

    cfg = Config()
    cfg.sources = {}
    # Traversal + structural error mixed: no repair at all.
    plan_path = _plan_file(
        root, "- [ ] Update ../outside.py (depends on 3)\n"
              "- [ ] Add helper.py\n")
    issues, _impact = plan_mod.check_plan(root, plan_path, None)
    codes = {i.code for i in plan_mod.blocking_issues(issues)}
    assert "path_escape" in codes
    assert plan_mod.repairable_plan_issues(issues) == []
    stream = io.StringIO()
    gate = plan_mod.gate_plan(root, plan_path, None, cfg=cfg,
                              repair_callback=never, stream=stream)
    assert gate == 1
    assert calls == []

    # Sensitive user-config paths stay blocked, not downgraded, not repaired.
    sensitive_path = _plan_file(root, "- [ ] Update ~/.ssh/config\n")
    s_issues, _s_impact = plan_mod.check_plan(root, sensitive_path, None)
    s_blocking = plan_mod.blocking_issues(s_issues)
    assert s_blocking and all(i.severity == plan_mod.ERROR
                              for i in s_blocking)
    assert plan_mod.repairable_plan_issues(s_issues) == []
    gate2 = plan_mod.gate_plan(root, sensitive_path, None, cfg=cfg,
                               repair_callback=never, stream=io.StringIO())
    assert gate2 == 1
    assert calls == []


def test_gate_plan_uses_cfg_repair_client_wiring(tmp_path):
    """loop/planner.generate_tasks exposes the planner client on
    ``cfg._plan_repair_client``; the execution-boundary gate picks it up when
    no explicit client is passed, so generated plans get the same one-pass
    self-repair."""
    root, _idx = _project(tmp_path)
    original = ("- [ ] Update app.py (depends on 3)\n"
                "- [ ] Add helper.py\n"
                "- [ ] Verify tests pass\n")
    plan_path = _plan_file(root, original)
    fixed = ("# Plan\n\n"
             "- [ ] Add helper.py\n"
             "- [ ] Update app.py (depends on 1)\n"
             "- [ ] Verify tests pass\n")

    class FakeRepairClient:
        def __init__(self):
            self.calls = []

        def chat_json(self, messages, schema, max_tokens=0,
                      disable_thinking=False):
            self.calls.append({"messages": messages, "schema": schema,
                               "max_tokens": max_tokens})
            return {"plan": fixed, "notes": "fixed order"}

    client = FakeRepairClient()
    cfg = Config()
    cfg.sources = {}
    cfg._plan_repair_client = client          # planner.generate_tasks wiring
    gate = plan_mod.gate_plan(root, plan_path, None, cfg=cfg,
                              stream=io.StringIO())
    assert gate is None
    assert len(client.calls) == 1
    assert plan_path.read_text(encoding="utf-8") == fixed
    assert cfg._plan_repair_recovered is True