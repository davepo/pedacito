"""WP-9613 Repair 4 regressions for C1/C2/C3/H2."""
from __future__ import annotations

import base64
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from pedacito import billing
from pedacito import hybrid_routing as rescue
from pedacito.config.loader import load
from pedacito.outbound_policy import (
    Destination,
    OutboundBlocked,
    OutboundPolicy,
    OutboundRequest,
    OutboundRule,
    SendGate,
    _extract_decoded_strings,
    final_inspection_reasons,
    make_segment,
    serialize_payload,
)
from pedacito.local_server import LocalHTTPServer

FILE_CANARY = "CANARY-FILE-9613-r4"
C1_BODY = 'é "CANARY-A" \\logs\tβ\r\n☃ CANARY-B "data"\n'
SECRET_CANARY = "sk-ant-api03-Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2Jh1Gf0Dc"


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
    model: str = "model-a", provider: str = "provider-a",
    max_tokens_answer: int = 512,
    rescue_max_cost: float = 0.05,
    max_cost: float = 1.0,
    categories=("file_content", "logs", "history"),
) -> Path:
    path = tmp_path / name
    cats = ", ".join(f'"{c}"' for c in categories)
    lines = [
        "hybrid_consent = true",
        'hybrid_rescue_policy = "balanced"',
        'hybrid_rescue_allowed_providers = ["provider-a"]',
        f'hybrid_rescue_allowed_endpoints = ["{origin}"]',
        f"hybrid_rescue_allowed_categories = [{cats}]",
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


def _dest(server: _Server, *, model: str = "model-a") -> dict:
    return {
        "provider": "provider-a",
        "endpoint": server.endpoint,
        "upstream": "upstream-a",
        "transport": "compatibility",
        "model": model,
        "local": False,
    }


def _destination(server: _Server, *, model: str = "model-a") -> Destination:
    return Destination(
        provider="provider-a", endpoint=server.endpoint,
        upstream="upstream-a", transport="compatibility",
        model=model, local=False)


def _params(server: _Server, *, segments=None, destination=None, **extra):
    out = {
        "blocker": {
            "reason": "local verifier fails after 2 retries",
            "local_model": "local-7b",
            "evidence": "unit check failed at src/app.py:2",
            "attempts": 2,
        },
        "destination": destination or _dest(server),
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


def _gate_policy(origin: str) -> OutboundPolicy:
    rule = OutboundRule(
        name="r4-direct",
        categories=("file_content", "history", "logs"),
        providers=("provider-a",),
        endpoints=(origin,),
        upstreams=("upstream-a",),
        projects=("demo",),
        paths=("*",),
        purposes=("inference",),
        channels=("hybrid",),
        max_sensitivity="internal",
    )
    return OutboundPolicy(rules=(rule,), require_consent=False,
                          allow_narrowing=True)


def _direct_request(server: _Server) -> OutboundRequest:
    seg = make_segment(
        "file:src/app.py", "file_content", f"VALUE = '{FILE_CANARY}'\n",
        path="src/app.py", project="demo")
    return OutboundRequest(
        destination=_destination(server),
        purpose="inference", channel="hybrid", project="demo",
        segments=(seg,), labels=(seg.label,))


def _scoped_policy(server: _Server) -> OutboundPolicy:
    rule = OutboundRule(
        name="scoped-rescue-authorized",
        categories=("file_content", "history", "logs"),
        providers=("provider-a",),
        endpoints=(server.origin,),
        upstreams=("upstream-a",),
        projects=("demo",),
        paths=("*",),
        purposes=("inference",),
        channels=("hybrid",),
        max_sensitivity="internal",
    )
    return OutboundPolicy(
        rules=(rule,), local_only=False, allow_narrowing=True,
        require_consent=True)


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


def _scoped_session(server: _Server, **kwargs) -> rescue.ScopedRescueSession:
    return rescue.ScopedRescueSession(
        "balanced", _scoped_policy(server), allowed_providers=("provider-a",),
        max_cost_usd=kwargs.pop("max_cost_usd", 0.05), **kwargs)


def _preview_payload(session, server: _Server, payload, *,
                     model: str = "gpt-4o-mini", max_cost_usd: float = 0.05):
    return session.preview(
        _blocker(), destination=_dest(server, model=model),
        segments=[_file_segment()], payload=payload,
        max_cost_usd=max_cost_usd, project="demo")


# --------------------------------------------------------------------------- #
# C1: fail-closed inspection traversal
# --------------------------------------------------------------------------- #

def test_c1_exact_cert_repro_and_valid_large_controls(tmp_path, server):
    root = tmp_path / "auto"
    root.mkdir()
    cfg = _load_cfg(
        _write_cfg(root, server.origin, categories=("file_content",)), root)
    segs = [
        {"id": "file:src/app.py", "kind": "file_content",
         "path": "src/app.py", "text": f"VALUE = '{FILE_CANARY}'\n"},
        {"id": "log:logs/run.log", "kind": "logs",
         "path": "logs/run.log", "text": C1_BODY},
    ]
    bad_extra = {"a": [str(i) for i in range(4100)],
                 "notes": json.dumps(C1_BODY)}
    with pytest.raises(rescue.RescueDenied):
        rescue.rescue_workflow_action(
            cfg, root, "preview",
            _params(server, segments=segs, extra=bad_extra))
    assert server.captures == []
    assert not (root / ".pedacito" / "rescue" / "state.json").exists()

    # Direct SendGate.quote refuses the same excluded body.
    policy = _gate_policy(server.origin)
    gate = SendGate(policy)
    req = _direct_request(server)
    payload = {
        "messages": [{"role": "user",
                      "content": f"VALUE = '{FILE_CANARY}'\n"}],
        **bad_extra,
    }
    with pytest.raises(OutboundBlocked) as excinfo:
        gate.quote(req, payload, excluded_texts=[C1_BODY])
    assert "excluded_segment_content_present" in excinfo.value.reasons
    assert server.captures == []

    # Full preview with logs allowed succeeds; explicit narrow dropping logs
    # must still refuse the escaped body in extra notes.
    root2 = tmp_path / "explicit"
    root2.mkdir()
    cfg2 = _load_cfg(_write_cfg(root2, server.origin), root2)
    full = rescue.rescue_workflow_action(
        cfg2, root2, "preview",
        _params(server, segments=segs, extra=bad_extra))["preview"]
    with pytest.raises(rescue.RescueDenied):
        rescue.rescue_workflow_action(
            cfg2, root2, "narrow",
            {"preview_id": full["preview_id"],
             "keep_segment_ids": ["file:src/app.py"]})
    assert server.captures == []

    # Valid large control: 4100 benign strings + >500KB benign file segment.
    root3 = tmp_path / "valid_large"
    root3.mkdir()
    cfg3 = _load_cfg(
        _write_cfg(root3, server.origin, rescue_max_cost=5.0,
                   max_cost=10.0, categories=("file_content",)), root3)
    large_seg = [{
        "id": "file:src/big.txt", "kind": "file_content",
        "path": "src/big.txt", "text": ("SAFE LINE DATA\n" * 35000),
    }]
    good_extra = {"a": [str(i) for i in range(4100)],
                  "notes": "completely safe"}
    pv = rescue.rescue_workflow_action(
        cfg3, root3, "preview",
        _params(server, segments=large_seg, extra=good_extra,
                max_cost_usd=5.0))["preview"]
    rescue.rescue_workflow_action(
        cfg3, root3, "authorize",
        {"preview_id": pv["preview_id"], "nonce": "r4-large"})
    out = rescue.rescue_workflow_action(
        cfg3, root3, "dispatch", {"nonce": "r4-large"})
    assert out["outcome"]["status"] == "consulted"
    assert len(server.captures) == 1


def test_c1_budgets_depth_nodes_fail_closed_and_leaf_controls(server):
    policy = _gate_policy(server.origin)
    gate = SendGate(policy)
    req = _direct_request(server)
    decision = gate.evaluate(req)

    # Depth-exceeding nested JSON wraps a secret.
    nested = SECRET_CANARY
    for _ in range(20):
        nested = json.dumps(nested)
    depth_data = serialize_payload({"notes": nested})
    reasons = final_inspection_reasons(
        depth_data, request=req, decision=decision, policy=policy)
    assert "payload_inspection_incomplete" in reasons
    assert rescue._payload_contains_blocked_text(
        depth_data, [SECRET_CANARY])
    assert not rescue._payload_contains_blocked_text(
        serialize_payload({"notes": "safe"}), [C1_BODY])

    # > max_items distinct strings.
    many_data = serialize_payload(
        {"a": [f"item-{i}" for i in range(66000)]})
    reasons_many = final_inspection_reasons(
        many_data, request=req, decision=decision, policy=policy)
    assert "payload_inspection_incomplete" in reasons_many
    assert rescue._payload_contains_blocked_text(many_data, ["blocked-body"])

    # > max_nodes non-string padding.
    pad_data = serialize_payload({"pad": [0] * 270000})
    reasons_pad = final_inspection_reasons(
        pad_data, request=req, decision=decision, policy=policy)
    assert "payload_inspection_incomplete" in reasons_pad
    assert rescue._payload_contains_blocked_text(pad_data, ["blocked-body"])

    # Exact extractor limits + leaf controls at max_depth.
    decoded, truncated = _extract_decoded_strings(
        json.dumps({"a": [str(i) for i in range(4100)]}))
    assert not truncated and len(decoded) >= 4101
    leaf_bs, truncated_bs = _extract_decoded_strings(
        "\\logs", max_depth=0)
    assert not truncated_bs and leaf_bs == ["\\logs"]
    leaf_br, truncated_br = _extract_decoded_strings(
        "[not json", max_depth=0)
    assert not truncated_br and leaf_br == ["[not json"]

    # Secret obfuscated at excessive depth fails closed via direct gate quote.
    escaped_secret = "\\u0073" + SECRET_CANARY[1:]
    secret_nested = escaped_secret
    for _ in range(20):
        secret_nested = json.dumps(secret_nested)
    with pytest.raises(OutboundBlocked) as excinfo:
        gate.quote(req, {"messages": [{"role": "user", "content": "hi"}],
                         "note": secret_nested})
    assert "payload_inspection_incomplete" in excinfo.value.reasons
    assert server.captures == []



def test_c1_depth_integration_and_header_fail_closed(tmp_path, server):
    root = tmp_path / "depth"
    root.mkdir()
    cfg = _load_cfg(
        _write_cfg(root, server.origin, categories=("file_content",)), root)
    segs = [
        {"id": "file:src/app.py", "kind": "file_content",
         "path": "src/app.py", "text": f"VALUE = '{FILE_CANARY}'\n"},
        {"id": "log:logs/run.log", "kind": "logs",
         "path": "logs/run.log", "text": C1_BODY},
    ]
    with pytest.raises(rescue.RescueDenied) as excinfo:
        rescue.rescue_workflow_action(
            cfg, root, "preview",
            _params(server, segments=segs,
                    extra={"pad": [0] * 270000}))
    assert "payload_inspection_incomplete" in excinfo.value.reasons
    assert server.captures == []

    policy = _gate_policy(server.origin)
    gate = SendGate(policy)
    req = _direct_request(server)
    decision = gate.evaluate(req)
    truncated_header = SECRET_CANARY
    for _ in range(20):
        truncated_header = json.dumps(truncated_header)
    with pytest.raises(OutboundBlocked) as excinfo:
        gate._prepare_headers(
            req, {"X-Note": truncated_header}, decision=decision)
    assert "header_inspection_incomplete" in excinfo.value.reasons

    class _Session:
        trust_env = True

        def __init__(self):
            self.headers = {"X-Note": truncated_header, "X-Safe": "ok"}

    sess = _Session()
    gate._sanitize_session(sess, req, decision)
    assert "X-Note" not in sess.headers
    assert sess.headers.get("X-Safe") == "ok"


# --------------------------------------------------------------------------- #
# C2/C3: canonical pre-serialized payload validation
# --------------------------------------------------------------------------- #

def test_c2_c3_exact_repros_and_invalid_raw_payloads(tmp_path, server):
    root = tmp_path / "c2c3"
    root.mkdir()
    cfg = _load_cfg(
        _write_cfg(root, server.origin, model="gpt-4o-mini",
                   rescue_max_cost=0.0015), root)
    session = rescue.rescue_session_from_cfg(cfg, root)
    bad_c2 = {"model": "o3",
              "messages": [{"role": "user", "content": "hello"}],
              "max_tokens": 512}
    raw_c2 = serialize_payload(bad_c2)
    for form in (raw_c2, bytearray(raw_c2), raw_c2.decode("utf-8")):
        with pytest.raises(rescue.RescueDenied) as excinfo:
            _preview_payload(session, server, form, max_cost_usd=0.0015)
        assert "payload_model_mismatch" in excinfo.value.reasons
    assert server.captures == []

    base = {"model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}]}
    bad_c3 = [
        ({**base, "n": 8, "max_tokens": 512},
         "unsupported_multiple_completions"),
        ({**base, "max_tokens": 1024}, "max_tokens_exceeds_policy"),
        ({**base, "best_of": 8}, "unsupported_multiple_completions"),
        ({**base, "num_completions": 8},
         "unsupported_multiple_completions"),
        ({**base, "num_generations": 8},
         "unsupported_multiple_completions"),
        ({**base, "generationConfig": {"candidateCount": 8}},
         "unsupported_multiple_completions"),
        ({**base, "generationConfig": {"maxOutputTokens": 1024}},
         "max_tokens_exceeds_policy"),
        ({**base, "max_completion_tokens": 1024},
         "max_tokens_exceeds_policy"),
        ({**base, "max_output_tokens": 1024},
         "max_tokens_exceeds_policy"),
        ({**base, "max_tokens": 512.9}, "invalid_max_tokens"),
        ({**base, "generationConfig": "bad"}, "invalid_generation_config"),
    ]
    for payload, expected in bad_c3:
        with pytest.raises(rescue.RescueDenied) as excinfo:
            _preview_payload(
                session, server, serialize_payload(payload),
                max_cost_usd=0.0015)
        assert expected in excinfo.value.reasons
    assert server.captures == []

    dup1 = (b'{"max_tokens":512,"messages":[{"content":"hi","role":"user"}],'
            b'"model":"gpt-4o-mini","model":"o3"}')
    dup2 = (b'{"max_tokens":512,"messages":[{"content":"hi","role":"user"}],'
            b'"model":"o3","model":"gpt-4o-mini"}')
    invalid_raw = [
        (dup1, "duplicate_payload_json_key"),
        (dup2, "duplicate_payload_json_key"),
        (b"[1,2]", "payload_must_be_json_object"),
        (b'"hi"', "payload_must_be_json_object"),
        (b"not-json", "invalid_payload_json"),
        (b"\xff\xfe", "invalid_payload_encoding"),
        (b'{"max_tokens":NaN}', "invalid_payload_json"),
    ]
    for raw, expected in invalid_raw:
        with pytest.raises(rescue.RescueDenied) as excinfo:
            _preview_payload(session, server, raw, max_cost_usd=0.0015)
        assert expected in excinfo.value.reasons
    assert server.captures == []

    dest = _destination(server, model="gpt-4o-mini")
    with pytest.raises(rescue.RescueDenied) as excinfo:
        rescue._normalize_wire_payload([1, 2], dest, max_output_tokens=512)
    assert "payload_must_be_json_object" in excinfo.value.reasons
    with pytest.raises(rescue.RescueDenied) as excinfo:
        rescue._coerce_json_object_payload({1: "x"})
    assert "invalid_payload_structure" in excinfo.value.reasons

    raw_billing = serialize_payload(
        {**base, "max_tokens": 512})
    quote = billing.quote_attempt(
        cfg, payload=raw_billing, wire_model="gpt-4o-mini", max_tokens=512)
    assert quote.upper_bound_proven is False
    assert "payload:non_dict" in quote.unknown_components


def test_c2_c3_valid_pre_serialized_dispatch_and_billing(tmp_path, server):
    root = tmp_path / "valid"
    root.mkdir()
    cfg = _load_cfg(
        _write_cfg(root, server.origin, model="gpt-4o-mini",
                   rescue_max_cost=5.0, max_cost=10.0), root)
    session = rescue.rescue_session_from_cfg(cfg, root)
    prompt = "hello world " * 700
    payload = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 256,
        "n": 1,
    }
    raw = serialize_payload(payload)
    for idx, dispatch_kwargs in enumerate(
            ({"payload": raw}, {"payload_bytes": raw})):
        pv = _preview_payload(
            session, server, raw, max_cost_usd=5.0)
        assert pv.payload_bytes == raw
        assert pv.payload["model"] == "gpt-4o-mini"
        assert pv.payload["max_tokens"] == 256
        assert pv.payload["n"] == 1
        quote = pv.billing_quote
        assert quote["bound_output_tokens"] == 256
        assert quote["bound_input_tokens"] >= len(prompt.encode("utf-8"))
        assert pv.estimated_upper_bound_usd >= (
            len(prompt.encode("utf-8")) / 1_000_000.0)
        consent = session.authorize(pv, nonce=f"r4-valid-{idx}")
        outcome = session.dispatch(consent, **dispatch_kwargs)
        assert outcome.status == "consulted"
        assert len(server.captures) == idx + 1
        wire_raw = server.captures[idx]["raw"]
        assert wire_raw == raw
        wire = json.loads(wire_raw.decode("utf-8"))
        assert wire["model"] == "gpt-4o-mini"
        assert wire["max_tokens"] == 256
        assert wire["n"] == 1


def test_c2_c3_tampered_state_refused_at_dispatch(tmp_path, server):
    variants = [
        {"model": "o3",
         "messages": [{"role": "user", "content": "hi"}],
         "max_tokens": 256},
        {"model": "gpt-4o-mini",
         "messages": [{"role": "user", "content": "hi"}],
         "max_tokens": 256, "n": 8},
        {"model": "gpt-4o-mini",
         "messages": [{"role": "user", "content": "hi"}],
         "max_tokens": 1024},
    ]
    for idx, bad in enumerate(variants):
        root = tmp_path / f"tamper_{idx}"
        root.mkdir()
        cfg = _load_cfg(
            _write_cfg(root, server.origin, model="gpt-4o-mini",
                       rescue_max_cost=5.0, max_cost=10.0), root)
        session = rescue.rescue_session_from_cfg(cfg, root)
        raw = serialize_payload({
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 256, "n": 1,
        })
        pv = _preview_payload(session, server, raw, max_cost_usd=5.0)
        consent = session.authorize(pv, nonce=f"r4-tamper-{idx}")
        state_file = root / ".pedacito" / "rescue" / "state.json"
        state = json.loads(state_file.read_text(encoding="utf-8"))
        tampered = serialize_payload(bad)
        state["previews"][0]["payload_b64"] = base64.b64encode(
            tampered).decode("ascii")
        state["previews"][0]["payload_hash"] = hashlib.sha256(
            tampered).hexdigest()
        state_file.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8")
        with pytest.raises(rescue.RescueError):
            session.dispatch(consent)
        assert server.captures == []


# --------------------------------------------------------------------------- #
# H2: canonical absolute state/lock paths
# --------------------------------------------------------------------------- #

def test_h2_exact_cert_relative_state_path_pinned_to_workspace(
        tmp_path, server, monkeypatch):
    parent = tmp_path / "parent"
    ws = parent / "ws"
    ws.mkdir(parents=True)
    monkeypatch.chdir(parent)
    sess = _scoped_session(server, workspace_root=ws,
                           state_path="relative.json")
    expected = (ws / "relative.json").resolve()
    assert sess.state_path == expected
    assert sess.state_path.is_absolute()
    sess.preview(
        _blocker(), destination=_destination(server),
        segments=[_file_segment()], max_cost_usd=0.05, project="demo")
    assert (ws / "relative.json").exists()
    assert (ws / "relative.json.lock").exists()
    assert not (parent / "relative.json").exists()
    assert not (parent / "relative.json.lock").exists()
    assert server.captures == []


def test_h2_nested_relative_paths_cwd_change_and_escape_rejects(
        tmp_path, server, monkeypatch):
    parent = tmp_path / "parent"
    ws = parent / "ws"
    other = tmp_path / "other"
    ws.mkdir(parents=True)
    other.mkdir()
    monkeypatch.chdir(parent)
    sess = _scoped_session(
        server, workspace_root="ws", state_path="sub/nested.json")
    pv = sess.preview(
        _blocker(), destination=_destination(server),
        segments=[_file_segment()], max_cost_usd=0.05, project="demo")
    consent = sess.authorize(pv, nonce="r4-nested")
    monkeypatch.chdir(other)
    outcome = sess.dispatch(consent)
    assert outcome.status == "consulted"
    assert (ws / "sub" / "nested.json").exists()
    assert (ws / "sub" / "nested.json.lock").exists()
    assert not (parent / "nested.json").exists()
    assert not (other / "nested.json").exists()
    assert len(server.captures) == 1

    # Direct constructor escapes / invalid candidates.
    esc_dir = tmp_path / "esc"
    esc_ws = esc_dir / "ws"
    esc_ws.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "sentinel.txt"
    outside_file.write_text("SENTINEL", encoding="utf-8")
    (esc_ws / "link_out").symlink_to(outside, target_is_directory=True)
    (esc_ws / "link_file.json").symlink_to(outside_file)
    for bad_state in (
        "../escape.json",
        str(outside / "outside.json"),
        ".",
        "link_out/state.json",
        "link_file.json",
        "   ",
        "a\x00b.json",
    ):
        with pytest.raises(rescue.RescueDenied):
            _scoped_session(
                server, workspace_root=esc_ws, state_path=bad_state)
    assert list(outside.iterdir()) == [outside_file]
    assert outside_file.read_text(encoding="utf-8") == "SENTINEL"
    assert not (esc_dir / "escape.json").exists()


def test_h2_post_init_mutation_and_workspace_none_cwd_independence(
        tmp_path, server, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    sess = _scoped_session(
        server, workspace_root=ws, state_path="state.json")
    sess.state_path = Path("../escape.json")
    with pytest.raises(rescue.RescueDenied):
        sess.preview(
            _blocker(), destination=_destination(server),
            segments=[_file_segment()], max_cost_usd=0.05, project="demo")
    assert not (tmp_path / "escape.json").exists()
    sess.state_path = Path("other_rel.json")
    sess.preview(
        _blocker(), destination=_destination(server),
        segments=[_file_segment()], max_cost_usd=0.05, project="demo")
    assert (ws / "other_rel.json").exists()
    assert not (tmp_path / "other_rel.json").exists()

    initial = tmp_path / "initial"
    other = tmp_path / "other"
    initial.mkdir()
    other.mkdir()
    monkeypatch.chdir(initial)
    sess2 = _scoped_session(server, workspace_root=None,
                            state_path="rel.json")
    expected = (initial / "rel.json").resolve()
    assert sess2.state_path == expected
    assert sess2.state_path.is_absolute()
    pv = sess2.preview(
        _blocker(), destination=_destination(server),
        segments=[_file_segment()], max_cost_usd=0.05, project="demo")
    consent = sess2.authorize(pv, nonce="r4-none")
    monkeypatch.chdir(other)
    outcome = sess2.dispatch(consent)
    assert outcome.status == "consulted"
    assert (initial / "rel.json").exists()
    assert (initial / "rel.json.lock").exists()
    assert not (other / "rel.json").exists()
    assert not (other / "rel.json.lock").exists()

    # Symlinked state/lock files remain refused with workspace_root=None.
    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    (sym_dir / "state_link.json").symlink_to(target)
    (sym_dir / "lock_name.json.lock").symlink_to(target)
    monkeypatch.chdir(sym_dir)
    with pytest.raises(rescue.RescueDenied):
        _scoped_session(server, workspace_root=None,
                        state_path="state_link.json")
    with pytest.raises(rescue.RescueDenied):
        _scoped_session(server, workspace_root=None,
                        state_path="lock_name.json")


def test_h2_factory_state_path_and_blank_nul_rejection(
        tmp_path, server, monkeypatch):
    parent = tmp_path / "parent"
    ws = parent / "ws"
    ws.mkdir(parents=True)
    cfg = _load_cfg(
        _write_cfg(ws, server.origin, model="gpt-4o-mini"), ws)
    monkeypatch.chdir(parent)
    session = rescue.rescue_session_from_cfg(
        cfg, ws, state_path="custom.json")
    pv = session.preview(
        _blocker(), destination=_dest(server, model="gpt-4o-mini"),
        segments=[_file_segment()], max_cost_usd=0.05, project="demo")
    assert pv.preview_id
    state_dir = ws / ".pedacito" / "rescue"
    assert (state_dir / "custom.json").exists()
    assert (state_dir / "custom.json.lock").exists()
    assert not (parent / "custom.json").exists()
    assert not (parent / "custom.json.lock").exists()
    for bad in ("   ", "a\x00b.json"):
        with pytest.raises(rescue.RescueDenied):
            rescue.rescue_session_from_cfg(cfg, ws, state_path=bad)
