"""WP-9613 Repair 5 regressions: recursive canonicalization and explicit nulls."""
from __future__ import annotations

import base64
import hashlib
import json
import threading
from collections import UserDict
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import MappingProxyType

import pytest

from pedacito import billing
from pedacito import hybrid_routing as rescue
from pedacito.config import Config
from pedacito.config.loader import load
from pedacito.outbound_policy import (
    Destination,
    make_segment,
    serialize_payload,
)
from pedacito.local_server import LocalHTTPServer


FILE_CANARY = "CANARY-FILE-9613-r5"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        self.server.captures.append({
            "path": self.path,
            "raw": raw,
            "headers": {k.lower(): v for k, v in self.headers.items()},
        })
        body = json.dumps(self.server.response_obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


class _Server:
    def __init__(self):
        self.httpd = LocalHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.captures = []
        self.httpd.response_obj = {
            "advice": "local patch suggestion",
            "cost_usd": 0.001,
            "usage": {"prompt_tokens": 12, "completion_tokens": 4},
            "choices": [{"message": {"content": "local fix"},
                         "finish_reason": "stop"}],
        }
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    @property
    def endpoint(self) -> str:
        return f"{self.origin}/v1/chat/completions"

    @property
    def captures(self):
        return self.httpd.captures

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


@pytest.fixture()
def server():
    srv = _Server()
    try:
        yield srv
    finally:
        srv.close()


def _write_cfg(
    tmp_path: Path, origin: str, *, name: str = "cfg.toml",
    model: str = "gpt-4o-mini", provider: str = "provider-a",
    max_tokens_answer: int = 512,
    rescue_max_cost: float = 0.05,
    max_cost: float = 1.0,
) -> Path:
    path = tmp_path / name
    lines = [
        "hybrid_consent = true",
        'hybrid_rescue_policy = "balanced"',
        'hybrid_rescue_allowed_providers = ["provider-a"]',
        f'hybrid_rescue_allowed_endpoints = ["{origin}"]',
        'hybrid_rescue_allowed_categories = '
        '["file_content", "logs", "history"]',
        f"hybrid_rescue_max_cost_usd = {rescue_max_cost}",
        f"max_cost = {max_cost}",
        "strict_cost_budget = true",
        f"max_tokens_answer = {max_tokens_answer}",
        f'provider = "{provider}"',
        f'base_url = "{origin}/v1"',
        f'model = "{model}"',
        "price_input_per_mtok = 1.0",
        "price_output_per_mtok = 2.0",
        "[profiles.mock]",
        f'base_url = "{origin}/v1"',
        f'model = "{model}"',
        f'provider = "{provider}"',
        "price_input_per_mtok = 1.0",
        "price_output_per_mtok = 2.0",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _load_cfg(path: Path, root: Path):
    return load(root=root, explicit=str(path), profile="mock",
                require_hardware=False, warn_budgets=False)


def _dest(server: _Server, *, model: str = "gpt-4o-mini") -> dict:
    return {
        "provider": "provider-a",
        "endpoint": server.endpoint,
        "upstream": "upstream-a",
        "transport": "compatibility",
        "model": model,
        "local": False,
    }


def _destination(server: _Server, *, model: str = "gpt-4o-mini") -> Destination:
    return Destination(
        provider="provider-a", endpoint=server.endpoint,
        upstream="upstream-a", transport="compatibility",
        model=model, local=False)


def _blocker() -> rescue.RescueBlocker:
    return rescue.RescueBlocker(
        reason="local verifier fails after 2 retries",
        local_model="local-7b",
        evidence="unit check failed at src/app.py:2",
        attempts=2)


def _file_segment():
    return make_segment(
        "file:src/app.py", "file_content", f"VALUE = '{FILE_CANARY}'\n",
        path="src/app.py", project="demo")


def _session_for(root: Path, server: _Server, *, rescue_max_cost: float):
    cfg = _load_cfg(
        _write_cfg(root, server.origin, rescue_max_cost=rescue_max_cost,
                   max_cost=max(1.0, rescue_max_cost * 20)), root)
    return rescue.rescue_session_from_cfg(cfg, root), cfg


def _preview_payload(
    session, server: _Server, payload=None, *,
    max_cost_usd: float = 0.05, extra=None, segments=None,
):
    return session.preview(
        _blocker(), destination=_dest(server),
        segments=segments if segments is not None else [_file_segment()],
        payload=payload, extra=extra,
        max_cost_usd=max_cost_usd, project="demo")


def _billing_cfg(*, model: str = "gpt-4o-mini") -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.provider = "provider-a"
    cfg.model = model
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9613-r5-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = 1.0
    cfg.price_output_per_mtok = 2.0
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
    return cfg


# --------------------------------------------------------------------------- #
# Critical: recursive JSON canonicalization and wire/billing parity
# --------------------------------------------------------------------------- #

def test_r5_critical_tuple_userdict_parity_low_and_high_cap(tmp_path, server):
    x = {
        "model": "gpt-4o-mini",
        "max_tokens": 512,
        "messages": ({"role": "user", "content": "hello " * 2000},),
    }
    raw = serialize_payload(x)
    raw_dict = json.loads(raw)

    low_root = tmp_path / "low"
    low_root.mkdir()
    low_session, _ = _session_for(
        low_root, server, rescue_max_cost=0.0015)
    for idx, form in enumerate((x, UserDict(x), raw, raw_dict)):
        with pytest.raises(rescue.RescueDenied) as excinfo:
            _preview_payload(
                low_session, server, form, max_cost_usd=0.0015)
        assert "max_cost_exceeds_consent_bound" in excinfo.value.reasons
        assert server.captures == []
    assert low_session.egress_calls == 0

    high_root = tmp_path / "high"
    high_root.mkdir()
    session, _ = _session_for(
        high_root, server, rescue_max_cost=0.05)
    previews = []
    for form in (UserDict(x), x, raw, raw_dict):
        pv = _preview_payload(session, server, form, max_cost_usd=0.05)
        previews.append(pv)
        assert isinstance(pv.payload["messages"], list)
        assert type(pv.payload["messages"]) is list
        assert type(pv.payload["messages"][0]) is dict
        assert pv.billing_quote["bound_input_tokens"] >= 12_000
    baseline_quote = previews[0].billing_quote
    for pv in previews[1:]:
        assert pv.billing_quote["bound_input_tokens"] == (
            baseline_quote["bound_input_tokens"])
        assert pv.estimated_upper_bound_usd == (
            previews[0].estimated_upper_bound_usd)
        assert pv.payload_bytes == raw
    assert server.captures == []

    forms = [
        (None, None),  # stored preview
        ({"payload": x}, x),
        ({"payload": UserDict(x)}, UserDict(x)),
        ({"payload": raw}, raw),
        ({"payload_bytes": raw}, None),
    ]
    for idx, (dispatch_kwargs, dispatch_payload) in enumerate(forms):
        pv = _preview_payload(
            session, server,
            x if idx in (0, 3, 4) else dispatch_payload,
            max_cost_usd=0.05)
        consent = session.authorize(pv, nonce=f"r5-parity-{idx}")
        outcome = session.dispatch(
            consent, **(dispatch_kwargs or {}))
        assert outcome.status == "consulted"
        assert len(server.captures) == idx + 1
        captured = server.captures[idx]["raw"]
        assert captured == raw
        assert pv.billing_quote["bound_input_tokens"] == (
            baseline_quote["bound_input_tokens"])
    state = json.loads(
        (high_root / ".pedacito" / "rescue" / "state.json").read_text(
            encoding="utf-8"))
    assert isinstance(state, dict)


def test_r5_nested_containers_tools_extra_dag_and_direct_billing(
        tmp_path, server):
    root = tmp_path / "nested"
    root.mkdir()
    session, cfg = _session_for(root, server, rescue_max_cost=0.05)

    nested_payload = {
        "model": "gpt-4o-mini",
        "max_tokens": 256,
        "messages": ({
            "role": "user",
            "content": (
                MappingProxyType({"type": "text", "text": "nested part " * 20}),
                UserDict({"type": "text", "text": "second part"}),
            ),
        },),
        "tools": (UserDict({"type": "web_search"}),),
    }
    pv = _preview_payload(
        session, server, nested_payload, max_cost_usd=0.05)
    assert type(pv.payload["messages"]) is list
    assert type(pv.payload["messages"][0]) is dict
    assert type(pv.payload["messages"][0]["content"]) is list
    assert all(type(p) is dict for p in pv.payload["messages"][0]["content"])
    assert type(pv.payload["tools"]) is list
    assert type(pv.payload["tools"][0]) is dict
    assert pv.billing_quote["provider_tool_usd"] >= 0.035
    assert pv.billing_quote["bound_input_tokens"] >= (
        len("nested part " * 20) + len("second part"))
    consent = session.authorize(pv, nonce="r5-nested-payload")
    outcome = session.dispatch(consent)
    assert outcome.status == "consulted"
    assert len(server.captures) == 1
    state_file = root / ".pedacito" / "rescue" / "state.json"
    assert isinstance(json.loads(state_file.read_text(encoding="utf-8")),
                      dict)

    # Provider tools and nested Mapping containers supplied through extra.
    extra_pv = _preview_payload(
        session, server, None, max_cost_usd=0.05,
        extra={
            "tools": (UserDict({"type": "web_search"}),),
            "content": UserDict({
                "parts": (
                    MappingProxyType({"type": "text", "text": "extra note"}),
                ),
            }),
        })
    assert extra_pv.billing_quote["provider_tool_usd"] >= 0.035
    assert type(extra_pv.payload["tools"]) is list
    assert type(extra_pv.payload["tools"][0]) is dict
    consent = session.authorize(extra_pv, nonce="r5-nested-extra")
    assert session.dispatch(consent).status == "consulted"
    assert len(server.captures) == 2
    assert isinstance(json.loads(state_file.read_text(encoding="utf-8")),
                      dict)

    # Valid shared-reference DAG is accepted and billed twice.
    shared = {"role": "user", "content": "DAG BODY " * 25}
    dag_payload = {
        "model": "gpt-4o-mini",
        "max_tokens": 256,
        "messages": [shared, shared],
    }
    dag_raw = serialize_payload(dag_payload)
    dag_pv = _preview_payload(
        session, server, dag_payload, max_cost_usd=0.05)
    assert dag_pv.payload["messages"][0] is not dag_pv.payload["messages"][1]
    assert dag_pv.billing_quote["bound_input_tokens"] >= (
        2 * len(shared["content"].encode("utf-8")))
    consent = session.authorize(dag_pv, nonce="r5-dag")
    assert session.dispatch(consent, payload=dag_payload).status == "consulted"
    assert server.captures[-1]["raw"] == dag_raw

    # Direct billing parity for tuple vs list containers and non-dict refusal.
    billing_cfg = _billing_cfg()
    list_payload = {
        "model": "gpt-4o-mini",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hello " * 100}],
        "tools": [UserDict({"type": "web_search"})],
    }
    tuple_payload = {
        "model": "gpt-4o-mini",
        "max_tokens": 64,
        "messages": ({"role": "user", "content": "hello " * 100},),
        "tools": (UserDict({"type": "web_search"}),),
    }
    list_quote = billing.quote_attempt(
        billing_cfg, payload=list_payload, max_tokens=64)
    tuple_quote = billing.quote_attempt(
        billing_cfg, payload=tuple_payload, max_tokens=64)
    assert list_quote.upper_bound_proven is True
    assert tuple_quote.upper_bound_proven is True
    assert tuple_quote.provider_tool_usd == list_quote.provider_tool_usd
    assert tuple_quote.provider_tool_usd >= 0.035
    assert tuple_quote.estimated_input_tokens == (
        list_quote.estimated_input_tokens)
    assert tuple_quote.tool_tokens == list_quote.tool_tokens
    assert tuple_quote.upper_bound_usd == list_quote.upper_bound_usd
    userdict_quote = billing.quote_attempt(
        billing_cfg, payload=UserDict(list_payload), max_tokens=64)
    assert userdict_quote.upper_bound_proven is False
    assert "payload:non_dict" in userdict_quote.unknown_components


def test_r5_non_json_cycles_keys_surrogates_and_subclasses(tmp_path, server):
    root = tmp_path / "bad"
    root.mkdir()
    session, _ = _session_for(root, server, rescue_max_cost=0.05)
    base = {
        "model": "gpt-4o-mini",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
    }

    cycle_dict = dict(base)
    cycle_dict["self"] = cycle_dict
    cycle_list = list(base["messages"])
    cycle_list.append(cycle_list)
    cycle_list_payload = {**base, "messages": cycle_list}
    user_a = UserDict()
    user_b = UserDict()
    user_a["b"] = user_b
    user_b["a"] = user_a
    mutual_cycle_payload = {**base, "extra": user_a}
    deep_payload = dict(base)
    cursor = deep_payload
    for _ in range(132):
        nxt = {}
        cursor["nested"] = nxt
        cursor = nxt

    class CollidingStr(str):
        def __hash__(self):
            return 7

        def __eq__(self, other):
            return False

    colliding = {CollidingStr("a"): 1, CollidingStr("a"): 2}

    class SneakyInt(int):
        def __int__(self):
            return 1

    class SneakyStr(str):
        def __str__(self):
            return "gpt-4o-mini"

    structural_bad = [
        ({**base, "extra": {"a"}}, "invalid_payload_structure"),
        ({**base, "extra": frozenset({1})}, "invalid_payload_structure"),
        ({**base, "extra": b"hi"}, "invalid_payload_structure"),
        ({**base, "extra": bytearray(b"hi")}, "invalid_payload_structure"),
        ({**base, "extra": object()}, "invalid_payload_structure"),
        ({**base, "temperature": float("nan")}, "invalid_payload_json"),
        ({**base, "temperature": float("inf")}, "invalid_payload_json"),
        ({**base, "temperature": float("-inf")}, "invalid_payload_json"),
        (cycle_dict, "invalid_payload_structure"),
        (cycle_list_payload, "invalid_payload_structure"),
        (mutual_cycle_payload, "invalid_payload_structure"),
        (deep_payload, "invalid_payload_structure"),
        ({**base, "extra": {"nested": {1: "a"}}},
         "invalid_payload_structure"),
        ({**base, "extra": colliding}, "duplicate_payload_json_key"),
        ({**base, "extra": {"bad": "\ud800"}}, "invalid_payload_encoding"),
        ({**base, "n": SneakyInt(8)}, "unsupported_multiple_completions"),
        ({**base, "model": SneakyStr("o3")}, "payload_model_mismatch"),
    ]
    for payload, expected in structural_bad:
        with pytest.raises(rescue.RescueDenied) as excinfo:
            _preview_payload(session, server, payload, max_cost_usd=0.05)
        assert expected in excinfo.value.reasons
    assert server.captures == []

    # JSON bytes carrying a lone surrogate escape is also refused.
    with pytest.raises(rescue.RescueDenied) as excinfo:
        _preview_payload(
            session, server,
            b'{"model":"gpt-4o-mini","max_tokens":64,'
            b'"messages":[{"role":"user","content":"hi"}],'
            b'"bad":"\\ud800"}',
            max_cost_usd=0.05)
    assert "invalid_payload_encoding" in excinfo.value.reasons

    # Non-Mapping extra and non-JSON nested extra are refused at preview.
    for bad_extra, expected in (
        (["not", "mapping"], "invalid_payload_structure"),
        (123, "invalid_payload_structure"),
        ({"bad": {"a"}}, "invalid_payload_structure"),
    ):
        with pytest.raises(rescue.RescueDenied) as excinfo:
            _preview_payload(
                session, server, None, max_cost_usd=0.05, extra=bad_extra)
        assert expected in excinfo.value.reasons
    assert server.captures == []

    # Exact reasons from direct normalization for subclass values.
    dest = _destination(server)
    with pytest.raises(rescue.RescueDenied) as excinfo:
        rescue._normalize_wire_payload(
            {**base, "n": SneakyInt(8)}, dest, max_output_tokens=512)
    assert "unsupported_multiple_completions" in excinfo.value.reasons
    with pytest.raises(rescue.RescueDenied) as excinfo:
        rescue._normalize_wire_payload(
            {**base, "model": SneakyStr("o3")}, dest,
            max_output_tokens=512)
    assert "payload_model_mismatch" in excinfo.value.reasons

    # dispatch(consent, payload=...) rejects malformed payloads with 0 egress.
    pv = _preview_payload(session, server, base, max_cost_usd=0.05)
    consent = session.authorize(pv, nonce="r5-dispatch-bad")
    dispatch_bad = [
        ({**base, "extra": {"a"}}, "invalid_payload_structure"),
        ({**base, "extra": b"hi"}, "invalid_payload_structure"),
        ({**base, "temperature": float("nan")}, "invalid_payload_json"),
        (cycle_dict, "invalid_payload_structure"),
        (deep_payload, "invalid_payload_structure"),
        ({**base, "extra": colliding}, "duplicate_payload_json_key"),
        ({**base, "extra": {"bad": "\ud800"}}, "invalid_payload_encoding"),
    ]
    for payload, expected in dispatch_bad:
        with pytest.raises(rescue.RescueDenied) as excinfo:
            session.dispatch(consent, payload=payload)
        assert expected in excinfo.value.reasons
    for payload in (
        {**base, "n": SneakyInt(8)},
        {**base, "model": SneakyStr("o3")},
    ):
        with pytest.raises(rescue.RescueError):
            session.dispatch(consent, payload=payload)
    with pytest.raises(rescue.RescueDenied) as excinfo:
        session.dispatch(consent, payload='{"a":"\ud800"}')
    assert "invalid_payload_encoding" in excinfo.value.reasons
    with pytest.raises(rescue.RescueError):
        session.dispatch(consent, payload=b'{"a":"\\ud800"}')
    assert server.captures == []


# --------------------------------------------------------------------------- #
# High: explicit JSON null rejection matrix
# --------------------------------------------------------------------------- #

def test_r5_explicit_null_exact_repro_and_full_matrix(tmp_path, server):
    root = tmp_path / "nulls"
    root.mkdir()
    session, _ = _session_for(root, server, rescue_max_cost=0.05)

    exact_raw = b'{"generationConfig":null,"n":null,"max_output_tokens":null}'
    with pytest.raises(rescue.RescueDenied):
        _preview_payload(session, server, exact_raw, max_cost_usd=0.05)
    assert server.captures == []

    base = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hi"}],
    }
    cases: list[tuple[dict, str]] = []
    for field in ("n", "best_of", "num_completions", "num_generations"):
        cases.append(({field: None}, "invalid_completion_count"))
    cases.append(({"generationConfig": {"candidateCount": None}},
                  "invalid_completion_count"))
    for field in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        cases.append(({field: None}, "invalid_max_tokens"))
    cases.append(({"generationConfig": {"maxOutputTokens": None}},
                  "invalid_max_tokens"))
    for bad_cfg in (None, [], 123, True, "bad"):
        cases.append(({"generationConfig": bad_cfg},
                      "invalid_generation_config"))
    cases.append(({"model": None}, "invalid_payload_model"))

    for bad_fields, expected in cases:
        # Path 1: Python dict payload.
        dict_payload = {**base, **bad_fields}
        with pytest.raises(rescue.RescueDenied) as excinfo:
            _preview_payload(
                session, server, dict_payload, max_cost_usd=0.05)
        assert expected in excinfo.value.reasons, (
            bad_fields, excinfo.value.reasons)

        # Path 2: pre-serialized JSON bytes.
        raw_payload = serialize_payload(dict_payload)
        with pytest.raises(rescue.RescueDenied) as excinfo:
            _preview_payload(
                session, server, raw_payload, max_cost_usd=0.05)
        assert expected in excinfo.value.reasons, (
            bad_fields, excinfo.value.reasons)

        # Path 3: segments + extra.
        with pytest.raises(rescue.RescueDenied) as excinfo:
            _preview_payload(
                session, server, None, max_cost_usd=0.05,
                extra=bad_fields)
        assert expected in excinfo.value.reasons, (
            bad_fields, excinfo.value.reasons)
    assert server.captures == []

    # Tampered state injecting explicit nulls is refused at dispatch.
    for idx, bad_fields in enumerate((
        {**base, "n": None, "max_tokens": 256},
        {**base, "generationConfig": None, "max_tokens": 256},
    )):
        tamper_root = tmp_path / f"tamper_{idx}"
        tamper_root.mkdir()
        tamper_session, _ = _session_for(
            tamper_root, server, rescue_max_cost=0.05)
        valid = {**base, "max_tokens": 256, "n": 1}
        pv = _preview_payload(
            tamper_session, server, valid, max_cost_usd=0.05)
        consent = tamper_session.authorize(pv, nonce=f"r5-null-{idx}")
        state_file = tamper_root / ".pedacito" / "rescue" / "state.json"
        state = json.loads(state_file.read_text(encoding="utf-8"))
        tampered = serialize_payload(bad_fields)
        state["previews"][0]["payload_b64"] = base64.b64encode(
            tampered).decode("ascii")
        state["previews"][0]["payload_hash"] = hashlib.sha256(
            tampered).hexdigest()
        state_file.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8")
        with pytest.raises(rescue.RescueError):
            tamper_session.dispatch(consent)
        assert server.captures == []

    # Direct billing defense-in-depth refuses every explicit None field.
    billing_cfg = _billing_cfg()
    billing_cases = [
        {"n": None},
        {"max_output_tokens": None},
        {"generationConfig": None},
        {"generationConfig": {"candidateCount": None}},
        {"generationConfig": {"maxOutputTokens": None}},
        {"model": None},
    ]
    billing_base = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 10,
    }
    for bad_fields in billing_cases:
        payload = {**billing_base, **bad_fields}
        quote = billing.quote_attempt(
            billing_cfg, payload=payload, max_tokens=10)
        assert quote.upper_bound_proven is False, bad_fields
        assert quote.unknown_components, bad_fields
        if "model" in bad_fields:
            assert "model:wire_mismatch" in quote.unknown_components
        else:
            assert "output:invalid_bound" in quote.unknown_components

    # Direct billing defense for non-list truthy messages/tools and non-JSON.
    dict_messages_est = billing.estimate_payload_tokens(
        {"messages": {"role": "user", "content": "hello" * 10},
         "max_tokens": 10})
    assert dict_messages_est["upper_bound_input_tokens"] > 0
    dict_tools_quote = billing.quote_attempt(
        billing_cfg,
        payload={**billing_base, "tools": {"type": "web_search"}},
        max_tokens=10)
    assert dict_tools_quote.upper_bound_proven is False
    assert "tool:unknown" in dict_tools_quote.unknown_components
    noncanonical = {**billing_base, "extra": {"tags": {"a", "b"}}}
    noncanon_quote = billing.quote_attempt(
        billing_cfg, payload=noncanonical, max_tokens=10)
    assert noncanon_quote.upper_bound_proven is False
    assert "payload:non_canonical" in noncanon_quote.unknown_components
    messages_arg_quote = billing.quote_attempt(
        billing_cfg, payload=billing_base,
        messages={"role": "user", "content": "hi"}, max_tokens=10)
    assert messages_arg_quote.upper_bound_proven is False
    assert "messages:non_canonical" in messages_arg_quote.unknown_components


def test_r5_explicit_null_positive_omitted_and_valid_controls(
        tmp_path, server):
    root = tmp_path / "positive"
    root.mkdir()
    session, _ = _session_for(root, server, rescue_max_cost=0.05)

    base_messages = [{"role": "user", "content": "hi"}]
    valid_forms = [
        ({"messages": base_messages}, 512),
        (serialize_payload({"messages": base_messages}), 512),
        ({"model": "gpt-4o-mini", "messages": base_messages,
          "generationConfig": {}}, 512),
        ({"model": "gpt-4o-mini", "messages": base_messages,
          "generationConfig": {"candidateCount": 1,
                               "maxOutputTokens": 256}}, 256),
        (UserDict({
            "model": "gpt-4o-mini",
            "messages": base_messages,
            "generationConfig": UserDict({
                "candidateCount": 1, "maxOutputTokens": 256}),
        }), 256),
        (serialize_payload({
            "model": "gpt-4o-mini",
            "messages": base_messages,
            "generationConfig": {"candidateCount": 1,
                                 "maxOutputTokens": 256},
        }), 256),
    ]
    for idx, (form, expected_max_tokens) in enumerate(valid_forms):
        pv = _preview_payload(
            session, server, form, max_cost_usd=0.05)
        assert pv.payload["model"] == "gpt-4o-mini"
        assert pv.payload["max_tokens"] == expected_max_tokens
        consent = session.authorize(pv, nonce=f"r5-positive-{idx}")
        outcome = session.dispatch(consent)
        assert outcome.status == "consulted"
        assert len(server.captures) == idx + 1
        wire = json.loads(server.captures[-1]["raw"].decode("utf-8"))
        assert wire["model"] == "gpt-4o-mini"
        assert wire["max_tokens"] == expected_max_tokens

    # Segments path with omitted optional fields also succeeds cleanly.
    pv = _preview_payload(session, server, None, max_cost_usd=0.05)
    assert pv.payload["model"] == "gpt-4o-mini"
    assert pv.payload["max_tokens"] == 512
    consent = session.authorize(pv, nonce="r5-positive-segments")
    assert session.dispatch(consent).status == "consulted"
    assert len(server.captures) == len(valid_forms) + 1
    state_file = root / ".pedacito" / "rescue" / "state.json"
    assert isinstance(json.loads(state_file.read_text(encoding="utf-8")),
                      dict)
