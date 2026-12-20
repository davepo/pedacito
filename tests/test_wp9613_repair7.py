"""WP-9613 Repair 7 regressions: explicit-bound structural failures, scalar
subclass validation, and all-length shared-string accounting."""
from __future__ import annotations

import gc
import json
import math
import threading
import time
import weakref
from collections import UserDict
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from pedacito import billing
from pedacito import hybrid_routing as rescue
from pedacito.config import Config
from pedacito.config.loader import load
from pedacito.outbound_policy import Destination, make_segment
from pedacito.local_server import LocalHTTPServer


FILE_CANARY = "CANARY-FILE-9613-r7"
EXPLICIT_ALIASES = (
    "proven_input_bound", "input_token_bound", "proven_input_tokens")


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
    cfg.api_key = "sk-mock-wp9613-r7-000000000000"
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


class _DupDict(dict):
    """dict subclass whose .items() reports each key twice."""

    def items(self):
        out = []
        for key, value in dict.items(self):
            out.append((key, None))
            out.append((key, value))
        return out


class _FalseyInt(int):
    def __bool__(self):
        return False


class _TruthyInt(int):
    def __bool__(self):
        return True


class _RaisingBoolInt(int):
    def __bool__(self):
        raise RuntimeError("bool must not be called")


class _DeceptiveInt(int):
    def __int__(self):
        return 999


class _FalseyFloat(float):
    def __bool__(self):
        return False


class _TruthyFloat(float):
    def __bool__(self):
        return True


class _RaisingBoolFloat(float):
    def __bool__(self):
        raise RuntimeError("bool must not be called")


class _DeceptiveFloat(float):
    def __float__(self):
        return 999.0


class _FalseyStr(str):
    def __bool__(self):
        return False


class _TruthyStr(str):
    def __bool__(self):
        return True


class _RaisingBoolStr(str):
    def __bool__(self):
        raise RuntimeError("bool must not be called")


class _DeceptiveStr(str):
    def __str__(self):
        return "999"

    def __len__(self):
        return 999

    def __bool__(self):
        return False


class _ForgingStr(str):
    def __str__(self):
        return "512"


class _FreshSubclassList(list):
    def __iter__(self):
        for _ in range(1000):
            yield _FalseyStr("x" * 1023)


class _TrackedList(list):
    pass


class _TrackedStr(str):
    pass


class _NonStringKeyProbe(Mapping):
    def __init__(self):
        self.yielded = 0

    def __iter__(self):
        i = 0
        while True:
            self.yielded += 1
            yield i
            i += 1

    def __len__(self):
        return 0

    def __getitem__(self, key):
        return 0


def _scalar_variants(value):
    if isinstance(value, bool):
        return [value]
    if isinstance(value, int):
        return [value, _FalseyInt(value), _TruthyInt(value),
                _RaisingBoolInt(value), _DeceptiveInt(value)]
    if isinstance(value, float):
        return [value, _FalseyFloat(value), _TruthyFloat(value),
                _RaisingBoolFloat(value), _DeceptiveFloat(value)]
    if isinstance(value, str):
        return [value, _FalseyStr(value), _TruthyStr(value),
                _RaisingBoolStr(value), _DeceptiveStr(value)]
    return [value]


def _bill_rejects(value, **kwargs):
    _canonical, bad = billing._canonicalize_billing_containers(value, **kwargs)
    return bad


def _rescue_rejects(value, **kwargs):
    try:
        rescue._canonicalize_json_value(value, **kwargs)
    except rescue.RescueDenied as exc:
        assert "invalid_payload_structure" in exc.reasons
        return True
    return False


# --------------------------------------------------------------------------- #
# Blocker 1: explicit input bounds preserve structural failures
# --------------------------------------------------------------------------- #

def _structural_messages_cases():
    dag = [0, 0]
    for _ in range(30):
        dag = [dag, dag]
    cycle: list = []
    cycle.append(cycle)
    return [
        ("oversized",
         [{"role": "user", "content": "x" * 1000}] * 11000,
         "messages:non_canonical"),
        ("dag", dag, "messages:non_canonical"),
        ("cycle", cycle, "messages:non_canonical"),
        ("invalid_nested",
         [{"role": "user", "content": object()}],
         "messages:non_canonical"),
        ("malformed_unicode",
         [{"role": "user", "content": "\ud800"}],
         "messages:non_canonical"),
        ("nonfinite",
         [{"role": "user", "content": float("nan")}],
         "messages:non_canonical"),
        ("duplicate_keys",
         [{"role": "user", "content": "hi", "extra": _DupDict({"a": 1})}],
         "messages:non_canonical"),
        ("wrong_type", "bad", "messages:non_canonical"),
    ]


def test_r7_blocker1_structural_failures_survive_all_explicit_aliases():
    cfg = _billing_cfg()
    for label, bad_messages, expected in _structural_messages_cases():
        for alias in EXPLICIT_ALIASES:
            est = billing.estimate_payload_tokens(
                {}, messages=bad_messages, **{alias: 100})
            assert expected in est["unknown_components"], (label, alias)
            assert est["upper_bound_input_tokens"] is None, (label, alias)
            assert est["input_confidence"] == billing.COUNT_UNKNOWN, (
                label, alias)
            assert est["count_confidence"] == billing.COUNT_UNKNOWN, (
                label, alias)

            quote = billing.quote_attempt(
                cfg, payload=None, messages=bad_messages,
                max_tokens=64, **{alias: 100})
            assert expected in quote.unknown_components, (label, alias)
            assert quote.upper_bound_proven is False, (label, alias)
            assert quote.count_confidence == billing.COUNT_UNKNOWN, (
                label, alias)
            assert quote.billing_mode == billing.BILLING_METERED_API


def test_r7_blocker1_both_invalid_and_valid_payload_with_bad_messages():
    cfg = _billing_cfg()
    bad_payload = {"messages": [object()]}
    for alias in EXPLICIT_ALIASES:
        est = billing.estimate_payload_tokens(
            bad_payload, messages="bad", **{alias: 100})
        assert "payload:non_canonical" in est["unknown_components"]
        assert "messages:non_canonical" in est["unknown_components"]
        assert est["upper_bound_input_tokens"] is None
        assert est["input_confidence"] == billing.COUNT_UNKNOWN
        assert est["count_confidence"] == billing.COUNT_UNKNOWN
        quote = billing.quote_attempt(
            cfg, payload=bad_payload, messages="bad",
            max_tokens=64, **{alias: 100})
        assert "payload:non_canonical" in quote.unknown_components
        assert "messages:non_canonical" in quote.unknown_components
        assert quote.upper_bound_proven is False
        assert quote.count_confidence == billing.COUNT_UNKNOWN

        good_payload = {
            "messages": [{"role": "user", "content": "hi"}],
        }
        est = billing.estimate_payload_tokens(
            good_payload, messages=[object()], **{alias: 100})
        assert "messages:non_canonical" in est["unknown_components"]
        assert "payload:non_canonical" not in est["unknown_components"]
        assert est["upper_bound_input_tokens"] is None
        assert est["input_confidence"] == billing.COUNT_UNKNOWN
        assert est["count_confidence"] == billing.COUNT_UNKNOWN
        quote = billing.quote_attempt(
            cfg, payload=good_payload, messages=[object()],
            max_tokens=64, **{alias: 100})
        assert "messages:non_canonical" in quote.unknown_components
        assert quote.upper_bound_proven is False
        assert quote.count_confidence == billing.COUNT_UNKNOWN


def test_r7_blocker1_explicit_bound_positive_controls_and_precedence():
    cfg = _billing_cfg()
    resolvable_payloads = (
        {"previous_response_id": "resp_123", "max_tokens": 64},
        {"cachedContent": "cache_123", "max_tokens": 64},
        {"cached_content": "cache_123", "max_tokens": 64},
        {
            "max_tokens": 64,
            "messages": [{
                "role": "user",
                "content": [{
                    "type": "image_url",
                    "image_url": {"url": "https://example.com/a.png"},
                }],
            }],
        },
    )
    for payload in resolvable_payloads:
        for alias in EXPLICIT_ALIASES:
            est = billing.estimate_payload_tokens(
                payload, **{alias: 100})
            assert est["upper_bound_input_tokens"] == 100, (payload, alias)
            assert est["input_confidence"] == (
                billing.COUNT_DEFENSIBLE_UPPER_BOUND)
            assert est["unknown_components"] == [], (payload, alias)
            quote = billing.quote_attempt(
                cfg, payload=payload, max_tokens=64, **{alias: 100})
            assert quote.upper_bound_proven is True, (payload, alias)
            assert quote.unknown_components == ()

    # Known text keeps its larger calculated bound.
    known = {
        "messages": [{"role": "user", "content": "hello world" * 100}],
        "max_tokens": 64,
    }
    baseline = billing.estimate_payload_tokens(known)
    for alias in EXPLICIT_ALIASES:
        bounded = billing.estimate_payload_tokens(known, **{alias: 100})
        assert bounded["upper_bound_input_tokens"] == (
            baseline["upper_bound_input_tokens"])
        assert bounded["upper_bound_input_tokens"] > 100
        assert bounded["input_confidence"] == (
            billing.COUNT_DEFENSIBLE_UPPER_BOUND)

    # First non-None alias wins, including invalid first candidates.
    precedence = billing.estimate_payload_tokens(
        {"messages": [{"role": "user", "content": "hi"}]},
        proven_input_bound=200, input_token_bound=300,
        proven_input_tokens=400)
    assert precedence["upper_bound_input_tokens"] == 200
    invalid_first = billing.estimate_payload_tokens(
        {"messages": [{"role": "user", "content": "hi"}]},
        proven_input_bound=-1, input_token_bound=300)
    assert invalid_first["upper_bound_input_tokens"] is None
    assert "input:invalid_proven_bound" in (
        invalid_first["unknown_components"])

    # Invalid explicit bounds and unrelated uncertainties remain unproven.
    for alias in EXPLICIT_ALIASES:
        invalid_bound = billing.estimate_payload_tokens(
            {"messages": [{"role": "user", "content": "hi"}]},
            **{alias: -1})
        assert invalid_bound["upper_bound_input_tokens"] is None
        assert invalid_bound["input_confidence"] == billing.COUNT_UNKNOWN
        assert "input:invalid_proven_bound" in (
            invalid_bound["unknown_components"])
        quote = billing.quote_attempt(
            cfg, payload={"messages": [{"role": "user", "content": "hi"}]},
            max_tokens=64, **{alias: -1})
        assert quote.upper_bound_proven is False
        assert "input:invalid_proven_bound" in quote.unknown_components

    uncertain_payloads = (
        ({"max_tokens": None}, {"output:invalid_bound"}),
        ({"tools": [123], "max_tokens": 64}, {"tool:unknown"}),
        ({"cache_control": {"type": "ephemeral"}, "max_tokens": 64},
         {"storage:ttl_unknown"}),
    )
    for payload, expected in uncertain_payloads:
        for alias in EXPLICIT_ALIASES:
            est = billing.estimate_payload_tokens(
                payload, **{alias: 100})
            assert est["count_confidence"] == billing.COUNT_UNKNOWN
            assert expected <= set(est["unknown_components"])
            quote = billing.quote_attempt(
                cfg, payload=payload, max_tokens=64, **{alias: 100})
            assert quote.upper_bound_proven is False
            assert expected <= set(quote.unknown_components)


# --------------------------------------------------------------------------- #
# Blocker 2: falsey scalar subclasses cannot bypass token validation
# --------------------------------------------------------------------------- #

def test_r7_blocker2_valid_and_zero_kwarg_scalars_all_subclasses():
    cfg = _billing_cfg()
    valid_values = (512, 512.0, "512")
    absent_values = (0, 0.0, "0", "")
    for base in valid_values + absent_values:
        for value in _scalar_variants(base):
            quote = billing.quote_attempt(
                cfg, payload={}, max_tokens=value)
            if base in valid_values:
                assert quote.bound_output_tokens == 512, (base, value)
                assert quote.upper_bound_proven is True, (base, value)
                assert "output:invalid_bound" not in (
                    quote.unknown_components)
            else:
                assert quote.bound_output_tokens == 0, (base, value)
                assert quote.upper_bound_proven is False, (base, value)
                assert "output:unbounded" in quote.unknown_components
                assert "output:invalid_bound" not in (
                    quote.unknown_components)

            capped = billing.quote_attempt(
                cfg, payload={"max_tokens": 64}, max_tokens=value)
            assert capped.bound_output_tokens == 64, (base, value)
            assert capped.upper_bound_proven is True, (base, value)
            assert "output:invalid_bound" not in capped.unknown_components


def test_r7_blocker2_invalid_kwarg_scalars_all_subclasses_and_containers():
    cfg = _billing_cfg()
    invalid_values = (
        -1, -1.0, "-1", 1.5, "1.5",
        math.nan, math.inf, -math.inf,
        "bad", "12x", True, False,
        [], {}, (), set(), b"512", b"", UserDict(),
    )
    for base in invalid_values:
        for value in _scalar_variants(base):
            quote = billing.quote_attempt(
                cfg, payload={}, max_tokens=value)
            assert quote.bound_output_tokens == 0, (base, value)
            assert quote.upper_bound_proven is False, (base, value)
            assert "output:invalid_bound" in quote.unknown_components, (
                base, value)
            assert quote.count_confidence == billing.COUNT_UNKNOWN

            # Invalid kwarg is flagged even with a valid payload cap.
            capped = billing.quote_attempt(
                cfg, payload={"max_tokens": 64}, max_tokens=value)
            assert capped.bound_output_tokens == 64, (base, value)
            assert capped.upper_bound_proven is False, (base, value)
            assert "output:invalid_bound" in capped.unknown_components, (
                base, value)
            assert capped.count_confidence == billing.COUNT_UNKNOWN

    # Deceptive string coercion cannot forge a valid token bound.
    for value in (_ForgingStr("bad"), _DeceptiveStr("bad")):
        quote = billing.quote_attempt(cfg, payload={}, max_tokens=value)
        assert quote.upper_bound_proven is False
        assert "output:invalid_bound" in quote.unknown_components


def test_r7_blocker2_payload_scalar_subclasses_and_explicit_empty():
    cfg = _billing_cfg()
    for value in _scalar_variants(512):
        quote = billing.quote_attempt(
            cfg, payload={"max_tokens": value})
        assert quote.bound_output_tokens == 512, value
        assert quote.upper_bound_proven is True, value
    for base in (-1, -1.0, "-1", 1.5, "bad", True, False):
        for value in _scalar_variants(base):
            quote = billing.quote_attempt(
                cfg, payload={"max_tokens": value})
            assert quote.upper_bound_proven is False, (base, value)
            assert "output:invalid_bound" in quote.unknown_components, (
                base, value)
            assert "payload:non_canonical" not in quote.unknown_components, (
                base, value)
    for value in (None, "", _FalseyStr(""), _DeceptiveStr(""),
                  _ForgingStr("")):
        quote = billing.quote_attempt(
            cfg, payload={"max_tokens": value})
        assert quote.upper_bound_proven is False, value
        assert "output:invalid_bound" in quote.unknown_components, value
    for value in ([], {}, ()):
        quote = billing.quote_attempt(
            cfg, payload={"max_tokens": value})
        assert quote.upper_bound_proven is False, value
        assert "output:invalid_bound" in quote.unknown_components, value


def test_r7_blocker2_explicit_input_aliases_scalar_subclasses():
    cfg = _billing_cfg()
    messages = [{"role": "user", "content": "hi"}]
    for alias in EXPLICIT_ALIASES:
        for value in _scalar_variants(512):
            est = billing.estimate_payload_tokens(
                {"messages": messages}, **{alias: value})
            assert est["upper_bound_input_tokens"] == 512, (alias, value)
            assert est["input_confidence"] == (
                billing.COUNT_DEFENSIBLE_UPPER_BOUND)
            assert "input:invalid_proven_bound" not in (
                est["unknown_components"])
        for value in [
            *_scalar_variants(0),
            *_scalar_variants(0.0),
            *_scalar_variants("0"),
        ]:
            est = billing.estimate_payload_tokens(
                {}, **{alias: value})
            assert est["upper_bound_input_tokens"] == 0, (alias, value)
            assert est["input_confidence"] == (
                billing.COUNT_DEFENSIBLE_UPPER_BOUND)
            assert "input:invalid_proven_bound" not in (
                est["unknown_components"])
        invalid_inputs = (
            -1, -1.0, "-1", 1.5, math.nan, math.inf,
            "bad", "", True, False, [], {}, (), b"512", UserDict(),
        )
        for base in invalid_inputs:
            for value in _scalar_variants(base):
                est = billing.estimate_payload_tokens(
                    {"messages": messages}, **{alias: value})
                assert est["upper_bound_input_tokens"] is None, (
                    alias, base, value)
                assert est["input_confidence"] == billing.COUNT_UNKNOWN
                assert "input:invalid_proven_bound" in (
                    est["unknown_components"]), (alias, base, value)
                quote = billing.quote_attempt(
                    cfg, payload={"messages": messages}, max_tokens=64,
                    **{alias: value})
                assert quote.upper_bound_proven is False, (
                    alias, base, value)
                assert "input:invalid_proven_bound" in (
                    quote.unknown_components)


def test_r7_blocker2_omitted_callers_and_rescue_wire_policy(tmp_path, server):
    cfg = _billing_cfg()
    omitted = billing.quote_attempt(
        cfg, payload={"max_tokens": 64, "messages": [
            {"role": "user", "content": "hi"}]})
    assert omitted.bound_output_tokens == 64
    assert omitted.upper_bound_proven is True
    zero = billing.quote_attempt(
        cfg, payload={"messages": [{"role": "user", "content": "hi"}]},
        max_tokens=0)
    assert zero.bound_output_tokens == 0
    assert zero.upper_bound_proven is False
    assert "output:unbounded" in zero.unknown_components
    assert "output:invalid_bound" not in zero.unknown_components

    root = tmp_path / "rescue_wire_policy"
    root.mkdir()
    session, _ = _session_for(root, server, rescue_max_cost=0.05)
    for bad in (False, True, 0, -1, 1.0, "512", None, [], {}):
        with pytest.raises(rescue.RescueDenied) as excinfo:
            _preview_payload(session, server, {"max_tokens": bad})
        assert "invalid_max_tokens" in excinfo.value.reasons, bad
        assert server.captures == []
    preview = _preview_payload(session, server, {"max_tokens": 32})
    assert preview.payload["max_tokens"] == 32

    # Destination model is bound unless omitted; rescue policy stays strict.
    assert _destination(server).model == "gpt-4o-mini"


# --------------------------------------------------------------------------- #
# Blocker 3: all-length shared string accounting in both canonicalizers
# --------------------------------------------------------------------------- #

def test_r7_blocker3_exact_1023_repeated_billing_and_rescue(
        tmp_path, server):
    cfg = _billing_cfg()
    s = "x" * 1023
    payload = {"pad": [s] * 17000}
    started = time.monotonic()
    quote = billing.quote_attempt(
        cfg, payload=payload, max_tokens=64)
    assert time.monotonic() - started < 2.0
    assert quote.upper_bound_proven is False
    assert "payload:non_canonical" in quote.unknown_components
    assert quote.count_confidence == billing.COUNT_UNKNOWN
    est = billing.estimate_payload_tokens(payload)
    assert est["upper_bound_input_tokens"] is None
    assert est["input_confidence"] == billing.COUNT_UNKNOWN
    assert est["count_confidence"] == billing.COUNT_UNKNOWN
    assert "payload:non_canonical" in est["unknown_components"]

    root = tmp_path / "exact_1023"
    root.mkdir()
    session, _ = _session_for(root, server, rescue_max_cost=0.05)
    with pytest.raises(rescue.RescueDenied) as excinfo:
        _preview_payload(session, server, payload)
    assert "invalid_payload_structure" in excinfo.value.reasons
    assert server.captures == []
    with pytest.raises(rescue.RescueDenied) as excinfo:
        _preview_payload(session, server, None, extra=payload)
    assert "invalid_payload_structure" in excinfo.value.reasons
    assert server.captures == []


@pytest.mark.parametrize("length", [1, 2, 1023, 1024])
def test_r7_blocker3_small_shared_char_boundaries_both(length):
    s = "x" * length
    shared_once = [s]
    repeated_pair = [s, s]
    shared_twice = [shared_once, shared_once]
    shared_repeated = [repeated_pair, repeated_pair]
    cases = (
        ({"s": s}, 0, False),
        (repeated_pair, length, False),
        (repeated_pair, length - 1, True),
        (shared_twice, length, False),
        (shared_twice, length - 1, True),
        (shared_repeated, 3 * length, False),
        (shared_repeated, 3 * length - 1, True),
    )
    for value, limit, expected_reject in cases:
        assert _bill_rejects(value, max_shared_chars=limit) is (
            expected_reject), (length, limit)
        assert _rescue_rejects(value, max_shared_chars=limit) is (
            expected_reject), (length, limit)


def test_r7_blocker3_repeated_keys_values_subclasses_and_multiple_ids():
    key = "k" * 1023
    subclass_key = _FalseyStr("k" * 1023)
    subclass_value = _FalseyStr("y" * 1023)
    a = "a" * 1023
    b = "b" * 1023
    cases = (
        ([{key: 1}, {key: 2}], 1023),
        ([{key: 1}, key], 1023),
        ([{subclass_key: 1}, {subclass_key: 2}], 1023),
        ([subclass_value, subclass_value], 1023),
        ([a, a, b, b], 2046),
    )
    for value, exact_limit in cases:
        assert _bill_rejects(value, max_shared_chars=exact_limit) is False
        assert _rescue_rejects(value, max_shared_chars=exact_limit) is False
        assert _bill_rejects(value, max_shared_chars=exact_limit - 1) is True
        assert _rescue_rejects(value, max_shared_chars=exact_limit - 1) is True

    # Same object as key in one mapping and value in another charges once.
    shared_subclass = _FalseyStr("z" * 1023)
    mixed = [{shared_subclass: 1}, shared_subclass]
    assert _bill_rejects(mixed, max_shared_chars=1023) is False
    assert _rescue_rejects(mixed, max_shared_chars=1023) is False
    assert _bill_rejects(mixed, max_shared_chars=1022) is True
    assert _rescue_rejects(mixed, max_shared_chars=1022) is True


def test_r7_blocker3_positive_controls_unique_dynamic_large_dag_cache():
    # Unique equal-content strings with distinct identities stay accepted.
    unique = {"pad": [
        (b"x" * 1023).decode("ascii") for _ in range(17000)]}
    assert _bill_rejects(unique) is False
    assert _rescue_rejects(unique) is False

    # Dynamically generated distinct string-subclass instances are not
    # mistaken for repeated identities after id reuse.
    dynamic = _FreshSubclassList()
    assert _bill_rejects(dynamic, max_shared_chars=10) is False
    assert _rescue_rejects(dynamic, max_shared_chars=10) is False

    # A single large unique string is the first occurrence and free.
    large_unique = {"s": "x" * 3_000_000}
    assert _bill_rejects(large_unique, max_shared_chars=100) is False
    assert _rescue_rejects(large_unique, max_shared_chars=100) is False

    # Benign shared DAG is expanded, and billing counts each message copy.
    cfg = _billing_cfg(price_cache_storage_per_mtok_hour=2.0)
    shared = {"role": "user", "content": "DAG BODY " * 25}
    dag_payload = {
        "model": "gpt-4o-mini",
        "messages": [shared, shared],
        "max_tokens": 64,
    }
    assert _bill_rejects(dag_payload) is False
    assert _rescue_rejects(dag_payload) is False
    dag_quote = billing.quote_attempt(
        cfg, payload=dag_payload, max_tokens=64)
    assert dag_quote.upper_bound_proven is True
    assert dag_quote.bound_input_tokens >= (
        2 * len(shared["content"].encode("utf-8")))

    # Reused small cache_control dictionaries remain accepted and priced.
    cache_control = {"type": "ephemeral", "ttl": "1h"}
    cache_payload = {
        "model": "gpt-4o-mini",
        "messages": [
            {"role": "user", "content": f"cached message {idx}",
             "cache_control": cache_control}
            for idx in range(100)
        ],
        "max_tokens": 64,
    }
    assert _bill_rejects(cache_payload) is False
    assert _rescue_rejects(cache_payload) is False
    cache_quote = billing.quote_attempt(
        cfg, payload=cache_payload, max_tokens=64)
    assert cache_quote.upper_bound_proven is True
    assert cache_quote.storage_bound_usd > 0.0


def test_r7_blocker3_identity_tables_released_without_cyclic_gc():
    def run_billing():
        s = _TrackedStr("x" * 1023)
        outer = _TrackedList([s])
        list_ref = weakref.ref(outer)
        str_ref = weakref.ref(s)
        billing._canonicalize_billing_containers(outer)
        del outer, s
        return list_ref, str_ref

    def run_rescue():
        s = _TrackedStr("x" * 1023)
        outer = _TrackedList([s])
        list_ref = weakref.ref(outer)
        str_ref = weakref.ref(s)
        rescue._canonicalize_json_value(outer)
        del outer, s
        return list_ref, str_ref

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        for list_ref, str_ref in (run_billing(), run_rescue()):
            assert list_ref() is None
            assert str_ref() is None
    finally:
        if was_enabled:
            gc.enable()
        gc.collect()


def test_r7_blocker3_resource_ceilings_preserved(tmp_path, server):
    cfg = _billing_cfg()

    started = time.monotonic()
    quote = billing.quote_attempt(
        cfg, payload={"pad": [0] * 1_000_000}, max_tokens=64)
    assert time.monotonic() - started < 2.0
    assert quote.upper_bound_proven is False
    assert "payload:non_canonical" in quote.unknown_components
    started = time.monotonic()
    assert _rescue_rejects({"pad": [0] * 1_000_000}) is True
    assert time.monotonic() - started < 2.0

    node = [0, 0]
    for _ in range(30):
        node = [node, node]
    started = time.monotonic()
    pad_quote = billing.quote_attempt(
        cfg, payload={"pad": node}, max_tokens=64)
    messages_quote = billing.quote_attempt(
        cfg, payload=None, messages=node, max_tokens=64)
    assert time.monotonic() - started < 2.0
    assert pad_quote.upper_bound_proven is False
    assert "payload:non_canonical" in pad_quote.unknown_components
    assert messages_quote.upper_bound_proven is False
    assert "messages:non_canonical" in messages_quote.unknown_components
    assert _rescue_rejects(node) is True

    # Non-string key iteration stops at the 262,144-node ceiling.
    probe = _NonStringKeyProbe()
    started = time.monotonic()
    assert _bill_rejects(probe) is True
    assert time.monotonic() - started < 2.0
    assert probe.yielded == 262144

    # 270,000 integer padding still reaches C1 inspection denial.
    root = tmp_path / "c1"
    root.mkdir()
    session, _ = _session_for(root, server, rescue_max_cost=0.05)
    with pytest.raises(rescue.RescueDenied) as excinfo:
        _preview_payload(
            session, server, None, extra={"pad": [0] * 270000})
    assert "payload_inspection_incomplete" in excinfo.value.reasons
    assert server.captures == []
