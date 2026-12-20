"""WP-9613 Repair 6 regressions: canonical extra filtering, model parity,
and direct-billing resource ceilings."""
from __future__ import annotations

import json
import threading
import time
from collections import UserDict
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from pedacito import billing
from pedacito import hybrid_routing as rescue
from pedacito.config import Config
from pedacito.config.loader import load
from pedacito.outbound_policy import (
    Destination,
    make_segment,
)
from pedacito.local_server import LocalHTTPServer


FILE_CANARY = "CANARY-FILE-9613-r6"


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


def _session_for(root: Path, server: _Server, *, rescue_max_cost: float = 0.05):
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


def _workflow_params(server: _Server, *, segments=None, **extra):
    out = {
        "blocker": {
            "reason": "local verifier fails after 2 retries",
            "local_model": "local-7b",
            "evidence": "unit check failed at src/app.py:2",
            "attempts": 2,
        },
        "destination": _dest(server),
        "max_cost_usd": 0.05,
        "project": "demo",
    }
    if segments is not None:
        out["segments"] = segments
    else:
        out["segments"] = [{
            "id": "file:src/app.py", "kind": "file_content",
            "path": "src/app.py", "text": f"VALUE = '{FILE_CANARY}'\n",
        }]
    out.update(extra)
    return out


def _billing_cfg(
    *,
    model: str = "gpt-4o-mini",
    price_cache_storage_per_mtok_hour: float | None = None,
) -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.provider = "provider-a"
    cfg.model = model
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9613-r6-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = 1.0
    cfg.price_output_per_mtok = 2.0
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
    if price_cache_storage_per_mtok_hour is not None:
        cfg.price_cache_storage_per_mtok_hour = (
            price_cache_storage_per_mtok_hour)
        cfg.sources["price_cache_storage_per_mtok_hour"] = (
            "profile 'mock' (explicit)")
    return cfg


class _StrangeKey(str):
    """str subclass whose equality test never matches plain strings."""

    def __eq__(self, other):
        return False

    def __hash__(self):
        return str.__hash__(self)


class _HashKey(str):
    """str subclass whose hash avoids colliding with the plain key."""

    def __hash__(self):
        return 7


class _SneakyStr(str):
    def __str__(self):
        return "gpt-4o-mini"


class _SneakyTier(str):
    def __str__(self):
        return "standard"


class _SneakyInt(int):
    def __int__(self):
        return 1


class _FalseBoolInt(int):
    def __bool__(self):
        return False


class _EffortStr(str):
    def __str__(self):
        return "none"


class _DupDict(dict):
    """dict subclass whose .items() reports each key twice."""

    def items(self):
        out = []
        for key, value in dict.items(self):
            out.append((key, None))
            out.append((key, value))
        return out


# --------------------------------------------------------------------------- #
# Blocker 1: reserved extra fields, subclass keys, duplicate-key evidence
# --------------------------------------------------------------------------- #

def test_r6_extra_reserved_subclass_keys_and_selected_files(
        tmp_path, server):
    root = tmp_path / "extra_subclass"
    root.mkdir()
    session, _ = _session_for(root, server, rescue_max_cost=0.05)

    # Exact Astra cert5 repro: _StrangeKey("files") bypassed reserved filtering.
    ordinary = _preview_payload(
        session, server, None, extra={"files": {
            "other.txt": "unselected file content"}})
    assert server.captures == []
    assert ordinary.extra == {}
    assert "files" not in ordinary.payload
    preview = _preview_payload(
        session, server, None,
        extra={_StrangeKey("files"): {
            "other.txt": "unselected file content"}})
    assert preview.extra == {}
    assert "files" not in preview.payload
    assert preview.payload["messages"] == ordinary.payload["messages"]
    consent = session.authorize(preview, nonce="r6-extra-subclass")
    outcome = session.dispatch(consent)
    assert outcome.status == "consulted"
    assert len(server.captures) == 1
    raw = server.captures[-1]["raw"]
    assert FILE_CANARY.encode("utf-8") in raw
    for forbidden in (
        b'"files"', b"other.txt", b"unselected file content",
    ):
        assert forbidden not in raw

    # Selected + unselected files via subclass keys, dict form.
    dict_form = {_StrangeKey("files"): {
        _StrangeKey("src/app.py"): "spoofed file text",
        _StrangeKey("other.txt"): "unselected file content",
    }}
    dict_pv = _preview_payload(
        session, server, None, extra=dict_form)
    assert dict_pv.payload["files"] == {
        "src/app.py": f"VALUE = '{FILE_CANARY}'\n"}
    assert "spoofed file text" not in json.dumps(dict_pv.payload)
    assert "other.txt" not in json.dumps(dict_pv.payload)
    assert "unselected file content" not in json.dumps(dict_pv.payload)
    consent = session.authorize(dict_pv, nonce="r6-extra-files-dict")
    assert session.dispatch(consent).status == "consulted"
    raw = server.captures[-1]["raw"]
    assert FILE_CANARY.encode("utf-8") in raw
    for forbidden in (
        b"spoofed file text", b"other.txt", b"unselected file content",
    ):
        assert forbidden not in raw

    # Selected + unselected files via subclass keys in list/UserDict form.
    list_form = {_StrangeKey("files"): (
        UserDict({
            _StrangeKey("path"): _StrangeKey("src/app.py"),
            _StrangeKey("text"): "spoofed file text",
            _StrangeKey("raw_dump"): "leak raw dump",
        }),
        {
            _StrangeKey("path"): _StrangeKey("other.txt"),
            _StrangeKey("text"): "unselected file content",
        },
    )}
    list_pv = _preview_payload(
        session, server, None, extra=list_form)
    files = list_pv.payload["files"]
    assert isinstance(files, list) and len(files) == 1
    assert files[0]["path"] == "src/app.py"
    assert files[0]["text"] == f"VALUE = '{FILE_CANARY}'\n"
    rendered = json.dumps(list_pv.payload)
    assert "raw_dump" not in rendered
    assert "leak raw dump" not in rendered
    assert "other.txt" not in rendered
    assert "unselected file content" not in rendered
    assert "spoofed file text" not in rendered
    consent = session.authorize(list_pv, nonce="r6-extra-files-list")
    assert session.dispatch(consent).status == "consulted"
    raw = server.captures[-1]["raw"]
    assert FILE_CANARY.encode("utf-8") in raw
    assert b"raw_dump" not in raw
    assert b"other.txt" not in raw

    # Subclass "messages" is stripped from wire payload, preview.extra and state.
    state_dir = root / ".pedacito" / "rescue"
    msg_extra = {_StrangeKey("messages"): [
        {"role": "user", "content": "CALLER-OVERRIDE"}]}
    msg_pv = _preview_payload(
        session, server, None, extra=msg_extra)
    assert "CALLER-OVERRIDE" not in json.dumps(msg_pv.payload)
    assert msg_pv.extra == {}
    consent = session.authorize(msg_pv, nonce="r6-extra-messages")
    assert session.dispatch(consent).status == "consulted"
    assert b"CALLER-OVERRIDE" not in server.captures[-1]["raw"]
    state_text = (state_dir / "state.json").read_text(encoding="utf-8")
    assert "CALLER-OVERRIDE" not in state_text
    assert FILE_CANARY in state_text


def test_r6_extra_duplicate_mapping_keys_and_workflow_action(
        tmp_path, server):
    root = tmp_path / "extra_dup"
    root.mkdir()
    session, cfg = _session_for(root, server, rescue_max_cost=0.05)

    # Colliding reserved subclass key and plain key.
    with pytest.raises(rescue.RescueDenied) as excinfo:
        _preview_payload(
            session, server, None,
            extra={_StrangeKey("files"): {"a": "b"},
                   "files": {"c": "d"}})
    assert "duplicate_payload_json_key" in excinfo.value.reasons
    assert server.captures == []

    # Exact duplicate-key custom Mapping repro via session.preview.
    dup = _DupDict({"n": 1})
    with pytest.raises(rescue.RescueDenied) as excinfo:
        _preview_payload(session, server, None, extra=dup)
    assert "duplicate_payload_json_key" in excinfo.value.reasons
    assert server.captures == []

    # Same duplicate-key evidence through rescue_workflow_action preview.
    with pytest.raises(rescue.RescueDenied) as excinfo:
        rescue.rescue_workflow_action(
            cfg, root, "preview",
            _workflow_params(server, extra=_DupDict({"n": 1})))
    assert "duplicate_payload_json_key" in excinfo.value.reasons
    assert server.captures == []

    # Workflow action never leaks unselected files through subclass keys.
    out = rescue.rescue_workflow_action(
        cfg, root, "preview",
        _workflow_params(
            server, extra={_StrangeKey("files"): {
                "other.txt": "leak through workflow"}}))
    payload = json.loads(out["preview"]["canonical_payload_json"])
    assert "files" not in payload
    assert "other.txt" not in json.dumps(out["preview"])
    assert "leak through workflow" not in json.dumps(out["preview"])
    state_text = (root / ".pedacito" / "rescue" / "state.json").read_text(
        encoding="utf-8")
    assert "other.txt" not in state_text
    assert "leak through workflow" not in state_text

    out = rescue.rescue_workflow_action(
        cfg, root, "preview",
        _workflow_params(
            server, extra={_StrangeKey("messages"): [
                {"role": "user", "content": "CALLER-OVERRIDE"}]}))
    payload = json.loads(out["preview"]["canonical_payload_json"])
    assert len(payload["messages"]) == 1
    assert FILE_CANARY in payload["messages"][0]["content"]
    assert "CALLER-OVERRIDE" not in json.dumps(out["preview"])
    state_text = (root / ".pedacito" / "rescue" / "state.json").read_text(
        encoding="utf-8")
    assert "CALLER-OVERRIDE" not in state_text

    files = [{"path": "src/app.py", "text": f"VALUE = '{FILE_CANARY}'\n"}]
    files_params = _workflow_params(
        server,
        extra={_StrangeKey("files"): {
            "other.txt": "leak through workflow"}})
    files_params.pop("segments", None)
    files_params["files"] = files
    out = rescue.rescue_workflow_action(
        cfg, root, "preview", files_params)
    payload = json.loads(out["preview"]["canonical_payload_json"])
    assert "files" in payload
    assert "other.txt" not in json.dumps(out["preview"])
    assert "leak through workflow" not in json.dumps(out["preview"])
    assert FILE_CANARY in json.dumps(out["preview"])
    state_text = (root / ".pedacito" / "rescue" / "state.json").read_text(
        encoding="utf-8")
    assert "other.txt" not in state_text
    assert "leak through workflow" not in state_text
    assert server.captures == []


# --------------------------------------------------------------------------- #
# Blocker 2: direct billing canonical model / subclass parity
# --------------------------------------------------------------------------- #

def test_r6_direct_billing_model_null_mismatch_and_subclass_parity():
    cfg = _billing_cfg()

    # Exact cert5 probes: explicit null under colliding/subclass keys.
    for key in (_HashKey("model"), _StrangeKey("model")):
        quote = billing.quote_attempt(
            cfg, payload={key: None},
            wire_model="gpt-4o-mini", max_tokens=512)
        assert quote.upper_bound_proven is False
        assert "model:wire_mismatch" in quote.unknown_components

    # Subclass __str__ coercion must not forge model equality.
    quote = billing.quote_attempt(
        cfg, payload={"model": _SneakyStr("o3")},
        wire_model="gpt-4o-mini", max_tokens=512)
    assert quote.upper_bound_proven is False
    assert "model:wire_mismatch" in quote.unknown_components

    quote = billing.quote_attempt(
        cfg, payload={_HashKey("model"): _SneakyStr("o3")},
        wire_model="gpt-4o-mini", max_tokens=512)
    assert quote.upper_bound_proven is False
    assert "model:wire_mismatch" in quote.unknown_components

    quote = billing.quote_attempt(
        cfg, payload={"model": _SneakyStr("o3")}, max_tokens=512)
    assert quote.model == "o3"

    quote = billing.quote_attempt(
        cfg, payload={"model": "gpt-4o-mini"},
        wire_model=_SneakyStr("o3"), max_tokens=512)
    assert quote.upper_bound_proven is False
    assert "model:wire_mismatch" in quote.unknown_components

    # Duplicate / colliding model keys fail closed as non-canonical payloads.
    for payload in (
        {_HashKey("model"): "o3", "model": "gpt-4o-mini"},
        _DupDict({"model": "gpt-4o-mini"}),
    ):
        quote = billing.quote_attempt(
            cfg, payload=payload,
            wire_model="gpt-4o-mini", max_tokens=512)
        assert quote.upper_bound_proven is False
        assert "payload:non_canonical" in quote.unknown_components

    # Kwarg and payload scalar subclasses are coerced to base values.
    for sneaky in (_SneakyInt(512), _FalseBoolInt(512)):
        quote = billing.quote_attempt(
            cfg,
            payload={"model": "gpt-4o-mini",
                     "messages": [{"role": "user", "content": "hi"}]},
            wire_model="gpt-4o-mini", max_tokens=sneaky)
        assert quote.bound_output_tokens == 512

    quote = billing.quote_attempt(
        cfg, payload={"model": "gpt-4o-mini"}, effort=_EffortStr("high"),
        max_tokens=512)
    assert quote.effort == "high"
    assert quote.upper_bound_proven is False

    quote = billing.quote_attempt(
        cfg, payload={_HashKey("service_tier"): _SneakyTier("priority")},
        wire_model="gpt-4o-mini", max_tokens=512)
    assert quote.service_tier == "priority"

    # Positive control: underlying string truly matches and has no duplicate.
    subclass_payload = {
        _HashKey("model"): _SneakyStr("gpt-4o-mini"),
        "messages": [{"role": "user", "content": "hi"}],
    }
    plain_payload = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hi"}],
    }
    subclass_quote = billing.quote_attempt(
        cfg, payload=subclass_payload,
        wire_model="gpt-4o-mini", max_tokens=512)
    plain_quote = billing.quote_attempt(
        cfg, payload=plain_payload,
        wire_model="gpt-4o-mini", max_tokens=512)
    assert subclass_quote.upper_bound_proven is True
    assert plain_quote.upper_bound_proven is True
    assert subclass_quote.model == plain_quote.model == "gpt-4o-mini"
    assert subclass_quote.upper_bound_usd == plain_quote.upper_bound_usd

    # Omitted model, empty model, payload=None, and non-dict callers preserved.
    omitted = billing.quote_attempt(
        cfg, payload={"messages": [{"role": "user", "content": "hi"}]},
        max_tokens=512)
    assert omitted.upper_bound_proven is True
    assert omitted.model == "gpt-4o-mini"
    empty_model = billing.quote_attempt(
        cfg, payload={"model": "",
                      "messages": [{"role": "user", "content": "hi"}]},
        max_tokens=512)
    assert empty_model.model == "gpt-4o-mini"
    none_payload = billing.quote_attempt(
        cfg, payload=None, max_tokens=512)
    assert "payload:non_dict" not in none_payload.unknown_components


# --------------------------------------------------------------------------- #
# Blocker 3: direct billing and rescue resource ceilings
# --------------------------------------------------------------------------- #

def test_r6_billing_node_ceiling_and_exponential_dag(tmp_path, server):
    cfg = _billing_cfg()

    started = time.monotonic()
    quote = billing.quote_attempt(
        cfg, payload={"pad": [0] * 1_000_000},
        wire_model="gpt-4o-mini", max_tokens=512)
    assert time.monotonic() - started < 2.0
    assert quote.upper_bound_proven is False
    assert "payload:non_canonical" in quote.unknown_components
    est = billing.estimate_payload_tokens(
        {"pad": [0] * 1_000_000}, proven_input_bound=100)
    assert est["upper_bound_input_tokens"] is None
    assert est["input_confidence"] == billing.COUNT_UNKNOWN

    # Exponential container DAG in direct billing payload and messages.
    node = [0, 0]
    for _ in range(30):
        node = [node, node]
    started = time.monotonic()
    pad_quote = billing.quote_attempt(
        cfg, payload={"pad": node},
        wire_model="gpt-4o-mini", max_tokens=512)
    messages_quote = billing.quote_attempt(
        cfg, payload=None, messages=node,
        wire_model="gpt-4o-mini", max_tokens=512)
    assert time.monotonic() - started < 2.0
    assert pad_quote.upper_bound_proven is False
    assert "payload:non_canonical" in pad_quote.unknown_components
    assert messages_quote.upper_bound_proven is False
    assert "messages:non_canonical" in messages_quote.unknown_components

    # Exponential DAG in rescue preview fails fast before any capture.
    root = tmp_path / "dag"
    root.mkdir()
    session, _ = _session_for(root, server, rescue_max_cost=0.05)
    started = time.monotonic()
    with pytest.raises(rescue.RescueDenied) as excinfo:
        _preview_payload(session, server, {"pad": node})
    assert time.monotonic() - started < 2.0
    assert "invalid_payload_structure" in excinfo.value.reasons
    assert server.captures == []

    # Non-string keys still advance the node counter and abort quickly.
    non_str_keys = {i: 0 for i in range(1_000_000)}
    started = time.monotonic()
    quote = billing.quote_attempt(
        cfg, payload=non_str_keys,
        wire_model="gpt-4o-mini", max_tokens=512)
    assert time.monotonic() - started < 2.0
    assert quote.upper_bound_proven is False
    assert "payload:non_canonical" in quote.unknown_components


def test_r6_billing_and_rescue_shared_reference_string_key_bombs(
        tmp_path, server):
    cfg = _billing_cfg()
    big = "A" * 100_000
    leaf = [big] * 100
    top = [leaf] * 100
    key_dict = {big: 1}
    key_top = [key_dict] * 200

    for bomb in (top, key_top):
        started = time.monotonic()
        quote = billing.quote_attempt(
            cfg, payload={"pad": bomb},
            wire_model="gpt-4o-mini", max_tokens=512)
        assert time.monotonic() - started < 2.0
        assert quote.upper_bound_proven is False
        assert "payload:non_canonical" in quote.unknown_components

    root = tmp_path / "bombs"
    root.mkdir()
    session, _ = _session_for(root, server, rescue_max_cost=0.05)
    for bomb in (top, key_top):
        started = time.monotonic()
        with pytest.raises(rescue.RescueDenied) as excinfo:
            _preview_payload(session, server, {"pad": bomb})
        assert time.monotonic() - started < 2.0
        assert "invalid_payload_structure" in excinfo.value.reasons
    assert server.captures == []


def test_r6_valid_large_benign_dag_and_c1_pad_controls(tmp_path, server):
    cfg = _billing_cfg(price_cache_storage_per_mtok_hour=2.0)

    # Valid 3 MB unique string remains proven and fully counted.
    large_payload = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "x" * 3_000_000}],
        "max_tokens": 64,
    }
    started = time.monotonic()
    large_quote = billing.quote_attempt(
        cfg, payload=large_payload, max_tokens=64)
    assert time.monotonic() - started < 2.0
    assert large_quote.upper_bound_proven is True
    assert large_quote.bound_input_tokens >= 3_000_000

    # Benign shared DAG is expanded and billed for every copy.
    shared = {"role": "user", "content": "DAG BODY " * 25}
    dag_payload = {
        "model": "gpt-4o-mini",
        "messages": [shared, shared],
        "max_tokens": 64,
    }
    dag_quote = billing.quote_attempt(
        cfg, payload=dag_payload, max_tokens=64)
    assert dag_quote.upper_bound_proven is True
    assert dag_quote.bound_input_tokens >= (
        2 * len(shared["content"].encode("utf-8")))

    # Benign reused cache_control dict across many messages stays proven.
    cache_control = {"type": "ephemeral", "ttl": "1h"}
    cache_messages = [
        {"role": "user", "content": f"cached message {idx}",
         "cache_control": cache_control}
        for idx in range(100)
    ]
    cache_payload = {
        "model": "gpt-4o-mini",
        "messages": cache_messages,
        "max_tokens": 64,
    }
    cache_quote = billing.quote_attempt(
        cfg, payload=cache_payload, max_tokens=64)
    assert cache_quote.upper_bound_proven is True
    assert cache_quote.storage_bound_usd > 0.0

    # Top-level non-dict payloads remain non_dict failures.
    for raw_payload in (UserDict({"messages": []}), b'{"messages":[]}'):
        quote = billing.quote_attempt(
            cfg, payload=raw_payload, max_tokens=64)
        assert quote.upper_bound_proven is False
        assert "payload:non_dict" in quote.unknown_components

    # C1 padding of 270,000 nodes still reaches inspection and denies.
    root = tmp_path / "c1"
    root.mkdir()
    session, _ = _session_for(root, server, rescue_max_cost=0.05)
    with pytest.raises(rescue.RescueDenied) as excinfo:
        _preview_payload(
            session, server, None, extra={"pad": [0] * 270000})
    assert "payload_inspection_incomplete" in excinfo.value.reasons
    assert server.captures == []
