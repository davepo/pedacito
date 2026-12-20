"""WP-9613 Repair 3 adversarial regressions for C1/C2/C3/H1/H2/H3."""
from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from pedacito import billing
from pedacito import hybrid_routing as rescue
from pedacito.config import Config
from pedacito.config.loader import load
from pedacito.outbound_policy import (
    Destination,
    OutboundBlocked,
    OutboundPolicy,
    OutboundRequest,
    OutboundRule,
    SendGate,
    make_segment,
)
from pedacito.outbound_policy import (
    final_inspection_reasons,
    serialize_payload,
)
from pedacito.local_server import LocalHTTPServer

FILE_CANARY = "CANARY-FILE-9613-r3"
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
        raw_body = getattr(self.server, "raw_body", None)
        if raw_body is not None:
            body = raw_body
        else:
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
        self.httpd.raw_body = None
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

    def set_response(self, *, obj=None, raw=None):
        self.httpd.raw_body = raw
        if obj is not None:
            self.httpd.response_obj = obj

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
    categories=("file_content", "logs", "history"),
) -> Path:
    path = tmp_path / name
    cats = ", ".join(f'"{c}"' for c in categories)
    lines = [
        "hybrid_consent = true",
        "hybrid_rescue_policy = \"balanced\"",
        "hybrid_rescue_allowed_providers = [\"provider-a\"]",
        f"hybrid_rescue_allowed_endpoints = [\"{origin}\"]",
        f"hybrid_rescue_allowed_categories = [{cats}]",
        f"hybrid_rescue_max_cost_usd = {rescue_max_cost}",
        "max_cost = 1.0",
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


def _params(server: _Server, *, segments=None, files=None,
            destination=None, **extra):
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
    elif files is None:
        out["segments"] = [{
            "id": "file:src/app.py", "kind": "file_content",
            "path": "src/app.py", "text": f"VALUE = '{FILE_CANARY}'\n",
        }]
    if files is not None:
        out["files"] = files
    out.update(extra)
    return out


def _state_text(root: Path) -> str:
    state_file = root / ".pedacito" / "rescue" / "state.json"
    return state_file.read_text(encoding="utf-8") if state_file.exists() else ""


def _state_json(root: Path) -> dict:
    return json.loads(
        (root / ".pedacito" / "rescue" / "state.json").read_text(
            encoding="utf-8"))


# --------------------------------------------------------------------------- #
# C1: JSON-escaped Unicode / nested JSON disclosure
# --------------------------------------------------------------------------- #

def test_c1_exact_cert_repro_auto_and_explicit_narrow_denied(tmp_path, server):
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
    with pytest.raises(rescue.RescueDenied):
        rescue.rescue_workflow_action(
            cfg, root, "preview",
            _params(server, segments=segs,
                    extra={"notes": json.dumps(C1_BODY)}))
    assert server.captures == []
    assert "CANARY-A" not in _state_text(root)
    assert "CANARY-B" not in _state_text(root)

    root2 = tmp_path / "explicit"
    root2.mkdir()
    cfg2 = _load_cfg(_write_cfg(root2, server.origin), root2)
    # Logs allowed on full preview: extra notes allowed, then explicit narrow
    # drops logs while notes still carry the escaped body -> denied.
    full = rescue.rescue_workflow_action(
        cfg2, root2, "preview",
        _params(server, segments=segs,
                extra={"notes": json.dumps(C1_BODY)}))["preview"]
    assert "CANARY-A" in full["canonical_payload_json"]
    with pytest.raises(rescue.RescueDenied):
        rescue.rescue_workflow_action(
            cfg2, root2, "narrow",
            {"preview_id": full["preview_id"],
             "keep_segment_ids": ["file:src/app.py"]})
    state = _state_json(root2)
    assert [p["preview_id"] for p in state["previews"]] == [
        full["preview_id"]]
    assert server.captures == []


def test_c1_nested_double_encoded_unicode_partial_and_key_variants(tmp_path,
                                                                 server):
    root = tmp_path / "variants"
    root.mkdir()
    cfg = _load_cfg(
        _write_cfg(root, server.origin, categories=("file_content",)), root)
    segs = [
        {"id": "file:src/app.py", "kind": "file_content",
         "path": "src/app.py", "text": f"VALUE = '{FILE_CANARY}'\n"},
        {"id": "log:logs/run.log", "kind": "logs",
         "path": "logs/run.log", "text": C1_BODY},
    ]
    partial = "\\u00e9" + C1_BODY[1:]
    variants = [
        {"notes": json.dumps(json.dumps(C1_BODY))},
        {"notes": json.dumps({"inner": [C1_BODY]})},
        {"notes": "prefix "
                  + json.dumps(C1_BODY, ensure_ascii=True)[1:-1]
                  + " suffix"},
        {"notes": partial},
        {"notes": json.dumps(partial)},
        {json.dumps(C1_BODY): "json-key-smuggling"},
        {"nested": {json.dumps(C1_BODY): ["key"]}},
    ]
    for bad_extra in variants:
        with pytest.raises(rescue.RescueDenied):
            rescue.rescue_workflow_action(
                cfg, root, "preview",
                _params(server, segments=segs, extra=bad_extra))
    assert server.captures == []
    assert "CANARY-A" not in _state_text(root)


def _gate_policy(origin: str) -> OutboundPolicy:
    rule = OutboundRule(
        name="r3-direct",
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
        destination=Destination(
            provider="provider-a", endpoint=server.endpoint,
            upstream="upstream-a", transport="compatibility",
            model="model-a", local=False),
        purpose="inference", channel="hybrid", project="demo",
        segments=(seg,), labels=(seg.label,))


def test_c1_direct_sendgate_quote_and_unicode_secret_final_inspection(server):
    policy = _gate_policy(server.origin)
    gate = SendGate(policy)
    req = _direct_request(server)
    payload = {
        "messages": [{"role": "user",
                      "content": f"VALUE = '{FILE_CANARY}'\n"}],
        "notes": json.dumps(C1_BODY),
    }
    with pytest.raises(OutboundBlocked) as excinfo:
        gate.quote(req, payload, excluded_texts=[C1_BODY])
    assert "excluded_segment_content_present" in excinfo.value.reasons

    # Secret obfuscated with unicode escapes is caught by final inspection.
    escaped_secret = "\\u0073" + SECRET_CANARY[1:]
    secret_payload = {
        "messages": [{"role": "user", "content": "hello"}],
        "note": escaped_secret,
    }
    decision = gate.evaluate(req)
    reasons = final_inspection_reasons(
        serialize_payload(secret_payload), request=req, decision=decision,
        policy=policy)
    assert any(r.startswith("secret_in_payload") for r in reasons)
    assert server.captures == []


# --------------------------------------------------------------------------- #
# C2/C3: canonical wire model + completion multiplicity
# --------------------------------------------------------------------------- #

def test_c2_c3_direct_billing_multiplicity_and_model_mismatch():
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.provider = "provider-a"
    cfg.model = "gpt-4o-mini"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9613-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = 1.0
    cfg.price_output_per_mtok = 2.0
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"

    payload = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 512,
    }
    est1 = billing.estimate_payload_tokens(dict(payload))
    est8 = billing.estimate_payload_tokens({**payload, "n": 8})
    assert est1["completion_multiplier"] == 1
    assert est8["completion_multiplier"] == 8
    assert est1["bound_output_tokens"] == 512
    assert est8["bound_output_tokens"] == 4096

    q1 = billing.quote_attempt(
        cfg, payload=payload, max_tokens=512, wire_model="gpt-4o-mini")
    q8 = billing.quote_attempt(
        cfg, payload={**payload, "n": 8}, max_tokens=512,
        wire_model="gpt-4o-mini")
    assert q1.bound_output_tokens == 512
    assert q8.bound_output_tokens == 4096
    assert q8.upper_bound_usd > 7 * q1.upper_bound_usd
    for key, value in (
        ("best_of", 8),
        ("num_completions", 8),
        ("num_generations", 8),
        ("generationConfig", {"candidateCount": 8}),
    ):
        q = billing.quote_attempt(
            cfg, payload={**payload, key: value}, max_tokens=512,
            wire_model="gpt-4o-mini")
        assert q.bound_output_tokens == 4096
    for bad in (0, -1, True, "8x"):
        est = billing.estimate_payload_tokens({**payload, "n": bad})
        assert "output:invalid_bound" in est["unknown_components"]
        q = billing.quote_attempt(
            cfg, payload={**payload, "n": bad}, max_tokens=512,
            wire_model="gpt-4o-mini")
        assert q.upper_bound_proven is False

    mismatch = billing.quote_attempt(
        cfg, payload={**payload, "model": "o3"}, max_tokens=512,
        wire_model="gpt-4o-mini")
    assert mismatch.upper_bound_proven is False
    assert "model:wire_mismatch" in mismatch.unknown_components


def test_c2_extra_model_mismatch_and_canonical_wire_model(tmp_path, server):
    root = tmp_path / "c2"
    root.mkdir()
    cfg = _load_cfg(
        _write_cfg(root, server.origin, model="gpt-4o-mini"), root)
    dest = _dest(server, model="gpt-4o-mini")
    for bad_extra in (
        {"model": "o3"},
        {"model": "no-catalog-9613"},
        {"model": 123},
    ):
        with pytest.raises(rescue.RescueDenied):
            rescue.rescue_workflow_action(
                cfg, root, "preview",
                _params(server, destination=dest, extra=bad_extra))
    assert server.captures == []
    assert _state_text(root) == ""

    session = rescue.rescue_session_from_cfg(cfg, root)
    with pytest.raises(rescue.RescueDenied):
        session.preview(
            rescue.RescueBlocker(
                reason="blocked", local_model="local-7b", attempts=2),
            destination=dest,
            payload={"messages": [{"role": "user", "content": "hi"}],
                     "model": "o3"},
            max_cost_usd=0.05, project="demo")

    pv = rescue.rescue_workflow_action(
        cfg, root, "preview",
        _params(server, destination=dest, segments=[
            {"id": "file:src/app.py", "kind": "file_content",
             "path": "src/app.py", "text": f"VALUE = '{FILE_CANARY}'\n"},
        ]))["preview"]
    assert json.loads(pv["canonical_payload_json"])["model"] == "gpt-4o-mini"
    rescue.rescue_workflow_action(
        cfg, root, "authorize",
        {"preview_id": pv["preview_id"], "nonce": "c2-nomodel"})
    res = rescue.rescue_workflow_action(
        cfg, root, "dispatch", {"nonce": "c2-nomodel"})
    assert res["outcome"]["status"] == "consulted"
    assert len(server.captures) == 1
    wire = json.loads(server.captures[0]["raw"].decode("utf-8"))
    assert wire["model"] == "gpt-4o-mini"

    # Matching extra.model succeeds and sends the same model.
    pv2 = rescue.rescue_workflow_action(
        cfg, root, "preview",
        _params(server, destination=dest,
                extra={"model": "gpt-4o-mini"}))["preview"]
    assert json.loads(pv2["canonical_payload_json"])["model"] == "gpt-4o-mini"
    rescue.rescue_workflow_action(
        cfg, root, "authorize",
        {"preview_id": pv2["preview_id"], "nonce": "c2-match"})
    res2 = rescue.rescue_workflow_action(
        cfg, root, "dispatch", {"nonce": "c2-match"})
    assert res2["outcome"]["status"] == "consulted"
    assert len(server.captures) == 2
    wire2 = json.loads(server.captures[1]["raw"].decode("utf-8"))
    assert wire2["model"] == "gpt-4o-mini"


def test_c3_rescue_rejects_multiplicity_and_accepts_n1(tmp_path, server):
    root = tmp_path / "c3"
    root.mkdir()
    cfg = _load_cfg(
        _write_cfg(root, server.origin, model="gpt-4o-mini",
                   rescue_max_cost=0.0015), root)
    dest = _dest(server, model="gpt-4o-mini")
    bad_extras = [
        {"n": 8, "model": "gpt-4o-mini"},
        {"best_of": 8},
        {"generationConfig": {"candidateCount": 8}},
        {"n": 0},
        {"n": True},
        {"generationConfig": {"maxOutputTokens": 9999}},
    ]
    for bad_extra in bad_extras:
        with pytest.raises(rescue.RescueDenied):
            rescue.rescue_workflow_action(
                cfg, root, "preview",
                _params(server, destination=dest, max_cost_usd=0.0015,
                        extra=bad_extra))
    assert server.captures == []
    assert _state_text(root) == ""

    pv = rescue.rescue_workflow_action(
        cfg, root, "preview",
        _params(server, destination=dest, max_cost_usd=0.0015,
                extra={"n": 1, "model": "gpt-4o-mini"}))["preview"]
    rescue.rescue_workflow_action(
        cfg, root, "authorize",
        {"preview_id": pv["preview_id"], "nonce": "c3-n1"})
    res = rescue.rescue_workflow_action(
        cfg, root, "dispatch", {"nonce": "c3-n1"})
    assert res["outcome"]["status"] == "consulted"
    assert len(server.captures) == 1
    wire = json.loads(server.captures[0]["raw"].decode("utf-8"))
    assert wire["n"] == 1
    assert wire["model"] == "gpt-4o-mini"


# --------------------------------------------------------------------------- #
# H1: disk revision binding
# --------------------------------------------------------------------------- #

def test_h1a_snapshot_paths_cannot_drop_disk_backed_file(tmp_path, server):
    root = tmp_path / "h1a"
    root.mkdir()
    (root / "a").write_text("DISK_A", encoding="utf-8")
    (root / "b").write_text("DISK_B", encoding="utf-8")
    cfg = _load_cfg(_write_cfg(root, server.origin), root)
    params = _params(server, files=[{"path": "a"}], snapshot_paths=["b"])
    params.pop("segments", None)
    pv = rescue.rescue_workflow_action(
        cfg, root, "preview", params)["preview"]
    consent = rescue.rescue_workflow_action(
        cfg, root, "authorize",
        {"preview_id": pv["preview_id"], "nonce": "h1a"})["consent"]
    assert set(consent["file_paths"]) == {"a", "b"}
    assert pv["file_hashes"]["a"] == hashlib.sha256(
        b"DISK_A").hexdigest()

    (root / "a").write_text("CHANGED", encoding="utf-8")
    for dp in (
        {"nonce": "h1a"},
        {"nonce": "h1a", "snapshot_paths": ["b"]},
        {"nonce": "h1a", "current_files": {"b": "DISK_B"}},
    ):
        with pytest.raises(rescue.RescueConsentError) as exc:
            rescue.rescue_workflow_action(cfg, root, "dispatch", dp)
        assert "files_changed" in exc.value.reasons
    assert server.captures == []

    (root / "a").write_text("DISK_A", encoding="utf-8")
    res = rescue.rescue_workflow_action(
        cfg, root, "dispatch", {"nonce": "h1a"})
    assert res["outcome"]["status"] == "consulted"
    assert len(server.captures) == 1

    (root / "a").write_text("CHANGED_AFTER", encoding="utf-8")
    with pytest.raises(rescue.RescueStaleError):
        rescue.rescue_workflow_action(
            cfg, root, "apply",
            {"consultation_id": res["consultation_id"],
             "snapshot_paths": ["b"], "apply_path": "result.txt",
             "verify_command": "true"})
    assert not (root / "result.txt").exists()


def test_h1b_inline_cannot_overwrite_disk_binding_and_alias(tmp_path, server):
    root = tmp_path / "h1b"
    root.mkdir()
    (root / "a").write_text("DISK_A", encoding="utf-8")
    cfg = _load_cfg(_write_cfg(root, server.origin), root)
    files = [
        {"path": "a"},
        {"path": "a", "id": "another", "text": "inline"},
    ]
    pv = rescue.rescue_workflow_action(
        cfg, root, "preview",
        _params(server, files=files, extra={}))["preview"]
    consent = rescue.rescue_workflow_action(
        cfg, root, "authorize",
        {"preview_id": pv["preview_id"], "nonce": "h1b"})["consent"]
    assert "a" in consent["file_paths"]
    assert pv["file_hashes"]["a"] == hashlib.sha256(
        b"DISK_A").hexdigest()

    old_disk = "DISK_A"
    (root / "a").write_text("CHANGED", encoding="utf-8")
    for dp in (
        {"nonce": "h1b"},
        {"nonce": "h1b", "current_files": {"a": "inline"}},
        {"nonce": "h1b", "current_files": {"a": old_disk}},
    ):
        with pytest.raises(rescue.RescueConsentError) as exc:
            rescue.rescue_workflow_action(cfg, root, "dispatch", dp)
        assert "files_changed" in exc.value.reasons
    assert server.captures == []

    # Reversed order plus ./a alias retains disk binding.
    root2 = tmp_path / "h1b_alias"
    root2.mkdir()
    (root2 / "a").write_text("DISK_A", encoding="utf-8")
    cfg2 = _load_cfg(_write_cfg(root2, server.origin), root2)
    files2 = [
        {"path": "./a", "text": "inline"},
        {"path": "a"},
    ]
    pv2 = rescue.rescue_workflow_action(
        cfg2, root2, "preview",
        _params(server, files=files2, extra={}))["preview"]
    consent2 = rescue.rescue_workflow_action(
        cfg2, root2, "authorize",
        {"preview_id": pv2["preview_id"], "nonce": "h1b2"})["consent"]
    assert "a" in consent2["file_paths"]
    (root2 / "a").write_text("CHANGED", encoding="utf-8")
    with pytest.raises(rescue.RescueConsentError):
        rescue.rescue_workflow_action(
            cfg2, root2, "dispatch",
            {"nonce": "h1b2", "current_files": {"a": "inline"}})
    assert len(server.captures) == 0

    # Unchanged disk a dispatches cleanly when disk matches baseline.
    (root / "a").write_text("DISK_A", encoding="utf-8")
    res = rescue.rescue_workflow_action(
        cfg, root, "dispatch",
        {"nonce": "h1b", "current_files": {"a": old_disk}})
    assert res["outcome"]["status"] == "consulted"
    assert len(server.captures) == 1


# --------------------------------------------------------------------------- #
# H2: state containment / symlink escapes
# --------------------------------------------------------------------------- #

def test_h2_symlinked_pedacito_or_rescue_dir_refused_no_outside_writes(
        tmp_path, server):
    for target in (".pedacito/rescue", ".pedacito"):
        root = tmp_path / ("h2_" + target.replace("/", "_"))
        root.mkdir()
        cfg = _load_cfg(_write_cfg(root, server.origin), root)
        outside = tmp_path / ("outside_" + target.replace("/", "_"))
        outside.mkdir()
        if target == ".pedacito/rescue":
            (root / ".pedacito").mkdir()
            (root / ".pedacito" / "rescue").symlink_to(
                outside, target_is_directory=True)
        else:
            (root / ".pedacito").symlink_to(outside, target_is_directory=True)
        with pytest.raises(rescue.RescueDenied):
            rescue.rescue_state_dir(cfg, root)
        with pytest.raises(rescue.RescueDenied):
            rescue.rescue_session_from_cfg(cfg, root)
        with pytest.raises(rescue.RescueDenied):
            rescue.rescue_workflow_action(
                cfg, root, "preview", _params(server))
        assert list(outside.iterdir()) == []
        assert server.captures == []


def test_h2_symlinked_individual_state_files_refused(tmp_path, server):
    names = (
        "state.json",
        "audit.jsonl",
        "billing_ledger.json",
        "outbound_consent.json",
        "state.json.lock",
    )
    for idx, name in enumerate(names):
        root = tmp_path / f"h2file_{idx}"
        root.mkdir()
        cfg = _load_cfg(_write_cfg(root, server.origin), root)
        state_dir = root / ".pedacito" / "rescue"
        state_dir.mkdir(parents=True)
        outside_file = tmp_path / f"outside_{idx}.dat"
        outside_file.write_text("SENTINEL", encoding="utf-8")
        (state_dir / name).symlink_to(outside_file)
        with pytest.raises(rescue.RescueDenied):
            rescue.rescue_session_from_cfg(cfg, root)
        assert outside_file.read_text(encoding="utf-8") == "SENTINEL"
        assert not (state_dir / "state.json").is_symlink() or \
            name == "state.json"
        assert server.captures == []


def test_h2_symlinked_applied_dir_refused_by_rescue_local_apply(
        tmp_path, server):
    root = tmp_path / "h2applied"
    root.mkdir()
    cfg = _load_cfg(_write_cfg(root, server.origin), root)
    state_dir = root / ".pedacito" / "rescue"
    state_dir.mkdir(parents=True)
    outside = tmp_path / "outside_applied"
    outside.mkdir()
    (state_dir / "applied").symlink_to(outside, target_is_directory=True)
    advice = rescue.RescueAdvice(
        consultation_id="cid-h2", nonce="n", preview_id="p",
        text="some advice")
    with pytest.raises(rescue.RescueDenied):
        rescue.rescue_local_apply(root, cfg)(advice)
    assert list(outside.iterdir()) == []


# --------------------------------------------------------------------------- #
# H3: compatibility responses / empty advice / artifact validation
# --------------------------------------------------------------------------- #

def test_h3_compat_response_formats_advice(tmp_path, server):
    cases = [
        ({"choices": [{"message": {"content": "actual-response"}}]},
         "actual-response"),
        ({"content": [{"type": "text", "text": "part-1"},
                      {"type": "text", "text": "part-2"}]},
         "part-1\npart-2"),
        ({"output": [{"content": [{"type": "output_text",
                                   "text": "resp-out"}]}]},
         "resp-out"),
        ({"candidates": [{"content": {"parts": [{"text": "gemini-out"}]}}]},
         "gemini-out"),
    ]
    for idx, (obj, expected) in enumerate(cases):
        root = tmp_path / f"h3formats_{idx}"
        root.mkdir()
        cfg = _load_cfg(_write_cfg(root, server.origin), root)
        server.set_response(obj=obj, raw=None)
        pv = rescue.rescue_workflow_action(
            cfg, root, "preview", _params(server))["preview"]
        nonce = f"h3-format-{idx}"
        rescue.rescue_workflow_action(
            cfg, root, "authorize",
            {"preview_id": pv["preview_id"], "nonce": nonce})
        res = rescue.rescue_workflow_action(
            cfg, root, "dispatch", {"nonce": nonce})
        out = res["outcome"]
        assert out["status"] == "consulted", obj
        assert res["consultation_id"]
        state = _state_json(root)
        stored = next(a for a in state["advices"]
                      if a["consultation_id"] == res["consultation_id"])
        assert stored["text"] == expected


def test_h3_empty_and_nonmapping_responses_fail_without_storing_advice(
        tmp_path, server):
    cases = [
        ({"obj": {}, "raw": None}),
        ({"obj": {"choices": []}, "raw": None}),
        ({"obj": {"choices": [{"message": {"content": ""}}]}, "raw": None}),
        ({"obj": {"choices": [{"message": {"content": "   "}}]}, "raw": None}),
        ({"obj": {"advice": None}, "raw": None}),
        ({"obj": None, "raw": b""}),
        ({"obj": None, "raw": b"null"}),
        ({"obj": None, "raw": b"[]"}),
    ]
    for idx, item in enumerate(cases):
        root = tmp_path / f"h3empty_{idx}"
        root.mkdir()
        cfg = _load_cfg(_write_cfg(root, server.origin), root)
        server.set_response(obj=item["obj"], raw=item["raw"])
        pv = rescue.rescue_workflow_action(
            cfg, root, "preview", _params(server))["preview"]
        nonce = f"h3-empty-{idx}"
        rescue.rescue_workflow_action(
            cfg, root, "authorize",
            {"preview_id": pv["preview_id"], "nonce": nonce})
        res = rescue.rescue_workflow_action(
            cfg, root, "dispatch", {"nonce": nonce})
        out = res["outcome"]
        assert out["status"] == "consultation_failed", item
        assert out["reason"] == "empty_advice"
        assert out["advice"] is None
        assert res["consultation_id"] == ""
        state = _state_json(root)
        assert state["advices"] == []
    assert len(server.captures) == len(cases)


def test_h3_consulted_apply_writes_nonempty_verified_artifact(
        tmp_path, server):
    root = tmp_path / "h3apply"
    root.mkdir()
    cfg = _load_cfg(_write_cfg(root, server.origin), root)
    server.set_response(
        obj={"choices": [{"message": {"content": "actual-response"}}]},
        raw=None)
    pv = rescue.rescue_workflow_action(
        cfg, root, "preview", _params(server))["preview"]
    rescue.rescue_workflow_action(
        cfg, root, "authorize",
        {"preview_id": pv["preview_id"], "nonce": "h3-apply"})
    res = rescue.rescue_workflow_action(
        cfg, root, "dispatch", {"nonce": "h3-apply"})
    assert res["outcome"]["status"] == "consulted"
    applied = rescue.rescue_workflow_action(
        cfg, root, "apply",
        {"consultation_id": res["consultation_id"],
         "apply_path": "result.txt", "verify_command": "true"})
    assert applied["ok"] is True
    result = applied["result"]
    assert result["status"] == "verified"
    assert result["applied"] is True and result["verified"] is True
    assert result["success"] is True
    artifact = root / "result.txt"
    assert artifact.is_file() and artifact.stat().st_size > 0
    assert artifact.read_text(encoding="utf-8") == "actual-response"


def test_h3_tampered_empty_advice_and_zero_byte_custom_apply_refused(
        tmp_path, server):
    root = tmp_path / "h3tamper"
    root.mkdir()
    cfg = _load_cfg(_write_cfg(root, server.origin), root)
    pv = rescue.rescue_workflow_action(
        cfg, root, "preview", _params(server))["preview"]
    rescue.rescue_workflow_action(
        cfg, root, "authorize",
        {"preview_id": pv["preview_id"], "nonce": "h3-tamper"})
    res = rescue.rescue_workflow_action(
        cfg, root, "dispatch", {"nonce": "h3-tamper"})
    consultation_id = res["consultation_id"]
    assert consultation_id

    state_path = root / ".pedacito" / "rescue" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["advices"][0]["text"] = ""
    state_path.write_text(json.dumps(state), encoding="utf-8")
    applied = rescue.rescue_workflow_action(
        cfg, root, "apply",
        {"consultation_id": consultation_id,
         "apply_path": "result.txt", "verify_command": "true"})
    assert applied["ok"] is False
    assert applied["result"]["reason"] == "empty_advice"
    assert applied["result"]["applied"] is False
    assert applied["result"]["verified"] is False
    assert not (root / "result.txt").exists()

    # Direct rescue_local_apply also refuses empty advice before writing.
    empty_advice = rescue.RescueAdvice(
        consultation_id=consultation_id, nonce="n", preview_id="p", text="")
    with pytest.raises(rescue.RescueDenied) as empty_exc:
        rescue.rescue_local_apply(root, cfg, "empty.txt")(empty_advice)
    assert "empty_advice" in empty_exc.value.reasons
    assert not (root / "empty.txt").exists()

    # Custom local_apply writing zero-byte artifact never reaches verifier.
    root2 = tmp_path / "h3zero"
    root2.mkdir()
    cfg2 = _load_cfg(_write_cfg(root2, server.origin), root2)
    session = rescue.rescue_session_from_cfg(
        cfg2, root2, transport=lambda envelope: {
            "advice": "custom advice", "cost_usd": 0.001})
    dest = Destination(
        provider="provider-a", endpoint=server.endpoint,
        upstream="upstream-a", transport="compatibility",
        model="model-a", local=False)
    pv2 = session.preview(
        rescue.RescueBlocker(
            reason="blocked", local_model="local-7b", attempts=2),
        destination=dest,
        segments=({"id": "file:src/app.py", "kind": "file_content",
                   "path": "src/app.py", "text": "hello"},),
        max_cost_usd=0.05, project="demo")
    consent = session.authorize(pv2, nonce="h3-zero")
    outcome = session.dispatch(consent)
    assert outcome.status == "consulted"
    artifact = root2 / "zero.txt"
    calls = []

    def zero_apply(advice):
        artifact.write_text("", encoding="utf-8")
        return {"applied_path": str(artifact)}

    def verifier(advice):
        calls.append(advice)
        return True

    result = session.apply(outcome, local_apply=zero_apply,
                           local_verifier=verifier)
    assert result.status == "apply_failed"
    assert result.applied is False
    assert result.verified is False
    assert result.success is False
    assert result.reason == "empty_or_missing_applied_artifact"
    assert calls == []
