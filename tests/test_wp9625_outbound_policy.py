"""WP-9625: destination-specific outbound data protection.

Exercises classification/provenance, policy dimensions, all outbound paths,
final post-serialization inspection against real loopback HTTP servers (raw
received bytes), consent/quote/send hash+route binding, credentials, redirects,
upstream changes, restart retries, cache operations and secret-free audit
exports/errors.
"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler

import pytest
import requests

from pedacito import outbound_policy as outbound_policy
from pedacito.outbound_policy import (
    OUTBOUND_CHANNELS,
    ConsentRequiredError,
    ContentChangedError,
    CredentialBinding,
    CredentialBoundaryError,
    Destination,
    DestinationChangedError,
    OutboundAudit,
    OutboundBlocked,
    OutboundPolicy,
    OutboundRequest,
    OutboundRule,
    SendGate,
    ConsentStore,
    classify_text,
    evaluate_policy,
    make_segment,
    merge_labels,
    messages_from_segments,
    narrow_segments,
    serialize_payload,
    through_attachment,
    through_compaction,
    through_handoff,
    through_retrieval,
    through_summary,
    through_tool_output,
)
from pedacito.local_server import LocalHTTPServer

FILE_CANARY = "CANARY-FILE-7f3a91c2"
HISTORY_CANARY = "CANARY-HIST-42b8d0e1"
TOOL_CANARY = "CANARY-TOOL-9ae6c5f4"
LOG_CANARY = "CANARY-LOG-1c7d8e3b"
SECRET_CANARY = "sk-ant-api03-Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2Jh1Gf0Dc"
CRED_A = "synthetic-credential-provider-a-12345"
CRED_B = "synthetic-credential-provider-b-67890"
ALL_CANARIES = (FILE_CANARY, HISTORY_CANARY, TOOL_CANARY, LOG_CANARY,
                SECRET_CANARY, CRED_A, CRED_B)


class _CaptureHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802 - stdlib handler name
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        self.server.captures.append({
            "method": self.command,
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "raw": raw,
        })
        redirect_to = getattr(self.server, "redirect_to", None)
        if redirect_to:
            body = b"{}"
            self.send_response(302)
            self.send_header("Location", redirect_to)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_PUT = do_POST

    def log_message(self, fmt, *args):  # keep pytest output quiet
        return


class _LoopbackServer:
    def __init__(self):
        self.httpd = LocalHTTPServer(("127.0.0.1", 0), _CaptureHandler)
        self.httpd.captures = []
        self.httpd.redirect_to = None
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return int(self.httpd.server_address[1])

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def endpoint(self) -> str:
        return f"{self.origin}/v1/chat/completions"

    @property
    def captures(self) -> list[dict]:
        return self.httpd.captures

    @property
    def redirect_to(self):
        return self.httpd.redirect_to

    @redirect_to.setter
    def redirect_to(self, value):
        self.httpd.redirect_to = value

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


@pytest.fixture()
def servers():
    a, b, c = _LoopbackServer(), _LoopbackServer(), _LoopbackServer()
    try:
        yield a, b, c
    finally:
        for server in (a, b, c):
            server.close()


def _dest(server, provider, upstream, *, transport="compatibility"):
    return Destination(
        provider=provider,
        endpoint=server.endpoint,
        upstream=upstream,
        transport=transport,
        model=f"model-{provider}",
        local=False,
    )


def _policy(a, b, c, *, require_consent=True, local_only=False):
    creds = (
        CredentialBinding(
            id="cred-a", provider="provider-a", endpoints=(a.origin,),
            header_name="Authorization", secret=CRED_A),
        CredentialBinding(
            id="cred-b", provider="provider-b", endpoints=(b.origin,),
            header_name="x-api-key", secret=CRED_B),
    )
    markers = {
        "file_content": (FILE_CANARY,),
        "history": (HISTORY_CANARY,),
        "tool_output": (TOOL_CANARY,),
        "logs": (LOG_CANARY,),
        "secret": (SECRET_CANARY,),
    }
    rule_a = OutboundRule(
        name="provider-a-authorized",
        providers=("provider-a",),
        endpoints=(a.origin,),
        upstreams=("upstream-a",),
        projects=("demo",),
        paths=("*",),
        purposes=("inference", "task", "repair"),
        channels=OUTBOUND_CHANNELS + ("cache",),
        categories=("public", "file_content", "history", "tool_output",
                    "logs", "attachment", "summary"),
        allow_storage=True,
        retentions=("none", "account"),
        max_sensitivity="internal",
    )
    rule_b = OutboundRule(
        name="provider-b-restricted",
        providers=("provider-b",),
        endpoints=(b.origin,),
        upstreams=("upstream-b",),
        projects=("demo",),
        paths=("*",),
        purposes=("inference", "task", "repair"),
        channels=OUTBOUND_CHANNELS + ("cache",),
        categories=("file_content",),
        allow_storage=False,
        retentions=("none",),
        max_sensitivity="internal",
    )
    rule_c = OutboundRule(
        name="provider-c-redirect-target",
        providers=("provider-c",),
        endpoints=(c.origin,),
        upstreams=("upstream-c",),
        projects=("demo",),
        paths=("*",),
        purposes=("inference", "task", "repair"),
        channels=OUTBOUND_CHANNELS + ("cache",),
        categories=("file_content",),
        allow_storage=False,
        retentions=("none",),
        max_sensitivity="internal",
    )
    return OutboundPolicy(
        rules=(rule_a, rule_b, rule_c),
        local_only=local_only,
        allow_narrowing=True,
        require_consent=require_consent,
        credentials=creds,
        sensitive_markers=markers,
    )


def _seed_segments(tmp_path):
    # Canaries are seeded in real files plus history/tool-output sources.
    src = tmp_path / "src" / "app.py"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(f"# synthetic source file\nVALUE = '{FILE_CANARY}'\n",
                   encoding="utf-8")
    log = tmp_path / "logs" / "run.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"2026-01-01 info run {LOG_CANARY}\n", encoding="utf-8")
    file_text = src.read_text(encoding="utf-8")
    log_text = log.read_text(encoding="utf-8")
    history_text = f"user: remember history marker {HISTORY_CANARY}"
    tool_text = f"tool result: marker {TOOL_CANARY}"
    segments = (
        make_segment("file:src/app.py", "file_content", file_text,
                     path="src/app.py", project="demo"),
        make_segment("history:1", "history", history_text, project="demo"),
        make_segment("tool:1", "tool_output", tool_text, project="demo"),
        make_segment("log:logs/run.log", "logs", log_text,
                     path="logs/run.log", project="demo"),
    )
    return segments


def _payload(segments, model="model"):
    return messages_from_segments(segments, extra={"model": model})


def _assert_no_raw(text: str):
    for canary in ALL_CANARIES:
        assert canary not in text


# ---------------------------------------------------------------------------
# Classification, provenance and central policy evaluation
# ---------------------------------------------------------------------------

def test_classification_and_provenance_preserved_through_operations():
    file_label = classify_text(
        "file_content", f"source {FILE_CANARY}", path="src/app.py",
        project="demo")
    assert file_label.categories == frozenset({"file_content"})
    assert file_label.sensitivity == "internal"
    assert file_label.known is True
    assert "src/app.py" in file_label.paths

    ops = {
        "retrieval": through_retrieval,
        "tool_output": through_tool_output,
        "summary": through_summary,
        "attachment": through_attachment,
        "handoff": through_handoff,
        "compaction": through_compaction,
    }
    for op_name, fn in ops.items():
        derived = fn(file_label)
        assert "file_content" in derived.categories
        assert derived.sensitivity == file_label.sensitivity
        assert derived.known is True
        assert any(p.startswith("operation:") and op_name in p
                   for p in derived.provenance), (op_name, derived.provenance)
        assert "file_content:src/app.py" in derived.provenance

    history = classify_text("history", f"history {HISTORY_CANARY}")
    combined = merge_labels(file_label, history, operation="summary")
    assert {"file_content", "history"} <= combined.categories
    assert combined.sensitivity == "internal"
    assert any("operation:summary" in p for p in combined.provenance)

    unknown = classify_text("mystery_kind", "unrecognised data")
    assert unknown.known is False
    assert unknown.categories == frozenset({"unknown"})
    assert unknown.sensitivity == "unknown"
    merged_unknown = through_compaction(file_label, unknown)
    assert merged_unknown.known is False
    assert "unknown" in merged_unknown.categories
    assert merged_unknown.sensitivity == "unknown"
    assert "unknown" in through_summary(unknown).categories

    secret = classify_text("logs", f"key {SECRET_CANARY}")
    assert "secret" in secret.categories
    assert secret.sensitivity == "secret"
    assert "secret" in merge_labels(secret, file_label).categories
    assert merge_labels(secret, file_label).sensitivity == "secret"

    # Labels and segments never leak raw content through repr/dicts.
    seg = make_segment("file:src/app.py", "file_content",
                       f"source {FILE_CANARY}", path="src/app.py",
                       project="demo")
    assert FILE_CANARY not in repr(seg)
    assert FILE_CANARY not in json.dumps(seg.to_dict())
    assert FILE_CANARY not in json.dumps(seg.label.to_dict())


def test_evaluation_dimensions_local_only_unknown_and_narrowing():
    dest = Destination(
        provider="provider-x", endpoint="https://api.example.test/v1/chat",
        upstream="upstream-x", transport="compatibility", local=False)
    base_rule = OutboundRule(
        name="scoped",
        providers=("provider-x",),
        endpoints=("https://api.example.test",),
        upstreams=("upstream-x",),
        projects=("demo",),
        paths=("src/**",),
        purposes=("inference",),
        channels=("direct",),
        categories=("file_content",),
        allow_storage=False,
        retentions=("none",),
        max_sensitivity="internal",
    )
    policy = OutboundPolicy(rules=(base_rule,), allow_narrowing=False,
                            require_consent=False)
    label = classify_text("file_content", f"source {FILE_CANARY}",
                          path="src/app.py", project="demo")
    req = OutboundRequest(destination=dest, purpose="inference",
                          channel="direct", project="demo",
                          labels=(label,), storage=False, retention="none")
    decision = evaluate_policy(policy, req)
    assert decision.allowed and decision.action == "allow"
    assert decision.allowed_categories == frozenset({"file_content"})

    # Changed path/project/purpose/upstream/endpoint each fail.
    bad_path = replace(label, paths=("logs/app.log",))
    assert not evaluate_policy(
        policy, replace(req, labels=(bad_path,))).allowed
    assert not evaluate_policy(
        policy, replace(req, project="other")).allowed
    assert not evaluate_policy(
        policy, replace(req, purpose="training")).allowed
    assert not evaluate_policy(
        policy, replace(req, destination=replace(
            dest, upstream="other-upstream"))).allowed
    assert not evaluate_policy(
        policy, replace(req, destination=replace(
            dest, endpoint="https://other.example.test/v1/chat"))).allowed
    assert not evaluate_policy(
        policy, replace(req, retention="account")).allowed
    storage_decision = evaluate_policy(policy, replace(req, storage=True))
    assert not storage_decision.allowed

    # Category blocked; with narrowing disabled it denies, with narrowing
    # enabled the decision narrows and allows only the permitted category.
    logs_label = classify_text("logs", f"log {LOG_CANARY}")
    req_logs = replace(req, labels=(logs_label,), categories=("logs",))
    assert not evaluate_policy(policy, req_logs).allowed
    narrow_policy = replace(policy, allow_narrowing=True)
    mixed_req = replace(req, labels=(label, logs_label),
                        categories=("file_content", "logs"))
    narrowed = evaluate_policy(narrow_policy, mixed_req)
    assert narrowed.allowed and narrowed.action == "narrow"
    assert narrowed.allowed_categories == frozenset({"file_content"})
    assert "logs" in narrowed.blocked_categories

    # Unknown classification cannot broaden permission.
    unknown = classify_text("mystery_kind", "unknown data")
    req_unknown = replace(req, labels=(unknown,), categories=())
    wildcard_rule = replace(base_rule, name="wild", paths=("*",))
    wildcard_policy = OutboundPolicy(
        rules=(wildcard_rule,), allow_narrowing=False, require_consent=False)
    assert not evaluate_policy(wildcard_policy, req_unknown).allowed
    assert "unknown_classification" in evaluate_policy(
        wildcard_policy, req_unknown).reasons
    # Even an explicit unknown grant is required for unknown, not a wildcard.
    unknown_rule = replace(
        base_rule, name="unknown-explicit", paths=("*",),
        categories=("unknown",), allow_unknown=True, max_sensitivity="unknown")
    assert evaluate_policy(
        OutboundPolicy(rules=(unknown_rule,), require_consent=False),
        replace(req_unknown, sensitivity="unknown")).allowed is True

    # Local-only restrictions win over a remote-friendly rule and consent.
    local_only_policy = replace(policy, local_only=True, allow_narrowing=True)
    remote_decision = evaluate_policy(local_only_policy, req)
    assert not remote_decision.allowed
    assert "local_only" in remote_decision.reasons
    local_dest = Destination(
        provider="local", endpoint="http://127.0.0.1:9999/v1/chat",
        upstream="local", transport="native", local=True)
    local_rule = replace(
        base_rule, name="local-ok", providers=("local",),
        endpoints=("http://127.0.0.1:9999",), upstreams=("local",),
        projects=("demo",))
    local_req = replace(req, destination=local_dest)
    assert evaluate_policy(
        OutboundPolicy(rules=(local_rule,), local_only=True), local_req).allowed


def test_all_outbound_channels_are_centrally_evaluated():
    dest = Destination(
        provider="provider-x", endpoint="https://api.example.test/v1/chat",
        upstream="upstream-x", transport="compatibility", local=False)
    label = classify_text("file_content", f"source {FILE_CANARY}",
                          path="src/app.py", project="demo")
    for channel in OUTBOUND_CHANNELS:
        allowed_rule = OutboundRule(
            name=f"allow-{channel}", providers=("provider-x",),
            endpoints=("https://api.example.test",),
            upstreams=("upstream-x",), projects=("demo",),
            paths=("*",), purposes=("inference",),
            channels=(channel,), categories=("file_content",))
        req = OutboundRequest(destination=dest, purpose="inference",
                              channel=channel, project="demo",
                              labels=(label,))
        assert evaluate_policy(
            OutboundPolicy(rules=(allowed_rule,), require_consent=False),
            req).allowed, channel
        other = "native" if channel != "native" else "direct"
        denied_rule = replace(allowed_rule, channels=(other,))
        assert not evaluate_policy(
            OutboundPolicy(rules=(denied_rule,), require_consent=False),
            req).allowed, channel
    unknown_channel = OutboundRequest(
        destination=dest, purpose="inference", channel="sidechannel",
        project="demo", labels=(label,))
    wildcard_rule = OutboundRule(
        name="wild-channel", providers=("provider-x",),
        endpoints=("*",), upstreams=("*",), projects=("*",), paths=("*",),
        purposes=("*",), channels=("*",), categories=("file_content",))
    assert not evaluate_policy(
        OutboundPolicy(rules=(wildcard_rule,), require_consent=False),
        unknown_channel).allowed


# ---------------------------------------------------------------------------
# Loopback HTTP byte inspection + bindings
# ---------------------------------------------------------------------------

def test_loopback_bytes_mid_task_switch_narrow_continuation_and_blocks(tmp_path, servers):
    a, b, _c = servers
    policy = _policy(a, b, _c)
    gate = SendGate(policy, audit=OutboundAudit(tmp_path / "audit.jsonl"),
                    consent_store=ConsentStore(tmp_path / "consent.json"))
    segments = _seed_segments(tmp_path)

    def request_for(dest, credential_id, channel="direct"):
        return OutboundRequest(
            destination=dest, purpose="inference", channel=channel,
            project="demo", labels=tuple(s.label for s in segments),
            segments=segments, credential_id=credential_id)

    # Authorized provider A receives the exact serialized payload and its own
    # auth header; credential values stay out of the body.
    dest_a = _dest(a, "provider-a", "upstream-a", transport="native")
    req_a = request_for(dest_a, "cred-a", channel="native")
    payload_a = _payload(segments, model="model-a")
    quote_a = gate.quote(req_a, payload_a)
    consent_a = gate.consent(quote_a)
    result_a = gate.send(quote_a, payload_a, consent=consent_a)
    assert result_a.status_code == 200
    assert len(a.captures) == 1
    raw_a = a.captures[0]["raw"]
    assert raw_a == serialize_payload(payload_a)
    decoded_a = raw_a.decode("utf-8")
    for canary in (FILE_CANARY, HISTORY_CANARY, TOOL_CANARY, LOG_CANARY):
        assert canary in decoded_a
    assert a.captures[0]["headers"]["authorization"] == f"Bearer {CRED_A}"
    assert CRED_A not in decoded_a
    assert CRED_B not in decoded_a
    assert CRED_A not in result_a.to_dict().values()
    assert CRED_A not in json.dumps(quote_a.to_dict())

    # Mid-task switch to restricted provider B: B only permits file_content.
    dest_b = _dest(b, "provider-b", "upstream-b")
    req_b = request_for(dest_b, "cred-b", channel="delegated")
    decision_b = gate.evaluate(req_b)
    assert decision_b.allowed and decision_b.action == "narrow"
    assert decision_b.allowed_categories == frozenset({"file_content"})
    kept, dropped = narrow_segments(
        segments, decision_b.allowed_categories,
        allowed_sensitivity=decision_b.allowed_sensitivity)
    assert [s.id for s in kept] == ["file:src/app.py"]
    assert {s.id for s in dropped} == {
        "history:1", "tool:1", "log:logs/run.log"}
    payload_b = _payload(kept, model="model-b")
    quote_b = gate.quote(req_b, payload_b)
    consent_b = gate.consent(quote_b)
    result_b = gate.send(quote_b, payload_b, consent=consent_b)
    assert result_b.status_code == 200
    assert len(b.captures) == 1
    raw_b = b.captures[0]["raw"]
    assert raw_b == serialize_payload(payload_b)
    decoded_b = raw_b.decode("utf-8")
    assert FILE_CANARY in decoded_b
    for forbidden in (HISTORY_CANARY, TOOL_CANARY, LOG_CANARY, SECRET_CANARY):
        assert forbidden not in decoded_b
    assert b.captures[0]["headers"]["x-api-key"] == CRED_B
    assert "authorization" not in b.captures[0]["headers"]
    assert CRED_A not in json.dumps(b.captures[0]["headers"])
    assert CRED_B not in decoded_b

    # Blocked transfer: sending the un-narrowed payload to restricted B fails
    # final payload inspection before any byte reaches B.
    before_b = len(b.captures)
    with pytest.raises(OutboundBlocked) as blocked:
        gate.quote(req_b, payload_a)
    assert "excluded_segment_content_present" in blocked.value.reasons
    assert len(b.captures) == before_b
    _assert_no_raw(str(blocked.value))
    _assert_no_raw(repr(blocked.value))

    # Stale quote/consent from A cannot be redirected to B.
    quote_a2 = gate.quote(req_a, payload_a)
    consent_a2 = gate.consent(quote_a2)
    before_b = len(b.captures)
    with pytest.raises(DestinationChangedError) as changed_route:
        gate.send(quote_a2, payload_a, request=req_b, url=dest_b.endpoint,
                  consent=consent_a2)
    assert "route_changed" in changed_route.value.reasons
    assert len(b.captures) == before_b
    _assert_no_raw(str(changed_route.value))

    # Changed payload after quote is rejected before disclosure.
    quote_a3 = gate.quote(req_a, payload_a)
    consent_a3 = gate.consent(quote_a3)
    changed_payload = json.loads(json.dumps(payload_a))
    changed_payload["messages"][0]["content"] += "\n# edited after quote"
    before_a = len(a.captures)
    with pytest.raises(ContentChangedError) as changed_content:
        gate.send(quote_a3, changed_payload, consent=consent_a3)
    assert "content_changed" in changed_content.value.reasons
    assert len(a.captures) == before_a
    _assert_no_raw(str(changed_content.value))

    # Provider A's credential is never forwarded to provider B.
    quote_b2 = gate.quote(req_b, payload_b)
    consent_b2 = gate.consent(quote_b2)
    before_b = len(b.captures)
    with pytest.raises(CredentialBoundaryError) as cred_error:
        gate.send(quote_b2, payload_b, consent=consent_b2,
                  headers={"Authorization": f"Bearer {CRED_A}"})
    assert "credential_forwarded" in cred_error.value.reasons
    assert len(b.captures) == before_b
    _assert_no_raw(str(cred_error.value))

    wrong_cred_req = replace(req_b, credential_id="cred-a")
    wrong_cred_decision = gate.evaluate(wrong_cred_req)
    assert not wrong_cred_decision.allowed
    assert "credential_not_for_destination" in wrong_cred_decision.reasons

    # Credentials are refused inside serialized content.
    cred_segment = make_segment(
        "file:src/app.py", "file_content",
        f"debug line includes {CRED_B}", path="src/app.py", project="demo")
    cred_req = OutboundRequest(
        destination=dest_b, purpose="inference", channel="delegated",
        project="demo", labels=(cred_segment.label,),
        segments=(cred_segment,), credential_id="cred-b")
    cred_payload = _payload((cred_segment,))
    before_b = len(b.captures)
    with pytest.raises(OutboundBlocked) as cred_body:
        gate.quote(cred_req, cred_payload)
    assert any("credential_in_payload" in r for r in cred_body.value.reasons)
    assert len(b.captures) == before_b
    _assert_no_raw(str(cred_body.value))

    # A credential-shaped secret is refused by the final serialized scanner,
    # even under a rule that would otherwise allow the category.
    secret_rule = OutboundRule(
        name="permissive-secret", providers=("provider-a",),
        endpoints=(a.origin,), upstreams=("upstream-a",),
        projects=("demo",), paths=("*",), purposes=("inference",),
        channels=("direct",), categories=("logs", "secret"),
        max_sensitivity="secret")
    permissive = replace(policy, rules=(secret_rule,),
                         require_consent=False)
    permissive_gate = SendGate(permissive)
    secret_seg = make_segment(
        "log:logs/secret.log", "logs", f"token {SECRET_CANARY}",
        path="logs/secret.log", project="demo", extra_categories=("secret",))
    secret_req = OutboundRequest(
        destination=dest_a, purpose="inference", channel="direct",
        project="demo", labels=(secret_seg.label,),
        segments=(secret_seg,), sensitivity="secret")
    before_a = len(a.captures)
    with pytest.raises(OutboundBlocked) as secret_error:
        permissive_gate.quote(secret_req, _payload((secret_seg,)))
    assert any(r.startswith("secret_in_payload") for r in secret_error.value.reasons)
    assert len(a.captures) == before_a
    _assert_no_raw(str(secret_error.value))

    # Consent replay to the same quote is refused after one authorized use.
    quote_replay = gate.quote(req_b, payload_b)
    consent_replay = gate.consent(quote_replay)
    assert gate.send(quote_replay, payload_b,
                     consent=consent_replay).status_code == 200
    before_b = len(b.captures)
    with pytest.raises(ConsentRequiredError) as replay:
        gate.send(quote_replay, payload_b, consent=consent_replay)
    assert "consent_replayed" in replay.value.reasons
    assert len(b.captures) == before_b


def test_redirect_and_upstream_identity_rechecked_before_disclosure(tmp_path, servers):
    a, b, c = servers
    policy = _policy(a, b, c)
    segments = _seed_segments(tmp_path)
    gate = SendGate(policy, audit=OutboundAudit(tmp_path / "audit.jsonl"),
                    consent_store=ConsentStore(tmp_path / "consent.json"))
    dest_a = _dest(a, "provider-a", "upstream-a")
    req_a = OutboundRequest(
        destination=dest_a, purpose="inference", channel="direct",
        project="demo", labels=tuple(s.label for s in segments),
        segments=segments, credential_id="cred-a")
    payload_a = _payload(segments)

    # Redirect points at a separately permitted destination C, but the quote
    # is bound to A: stop before following and send zero bytes to C.
    a.redirect_to = c.endpoint
    quote = gate.quote(req_a, payload_a)
    consent = gate.consent(quote)
    with pytest.raises(DestinationChangedError) as redirect_error:
        gate.send(quote, payload_a, consent=consent)
    assert "redirect_destination_changed" in redirect_error.value.reasons
    assert len(c.captures) == 0
    assert any(rec.get("event") == "redirect_blocked"
               for rec in gate.audit.records)
    a.redirect_to = None

    # Upstream identity changes between quote and send -> blocked pre-send.
    state = {"upstream": "upstream-a"}
    upstream_gate = SendGate(
        policy, audit=gate.audit, consent_store=gate.consent_store,
        upstream_resolver=lambda _dest: state["upstream"])
    file_seg_req = OutboundRequest(
        destination=dest_a, purpose="inference", channel="direct",
        project="demo", labels=tuple(s.label for s in segments),
        segments=segments, credential_id="cred-a")
    quote_up = upstream_gate.quote(file_seg_req, payload_a)
    consent_up = upstream_gate.consent(quote_up)
    state["upstream"] = "upstream-evil"
    before_a = len(a.captures)
    with pytest.raises(DestinationChangedError) as upstream_error:
        upstream_gate.send(quote_up, payload_a, consent=consent_up)
    assert "upstream_changed" in upstream_error.value.reasons
    assert len(a.captures) == before_a


def test_restart_retry_revalidates_policy_and_stale_consent(tmp_path, servers):
    a, b, c = servers
    audit_path = tmp_path / "audit.jsonl"
    consent_path = tmp_path / "consent.json"
    policy = _policy(a, b, c)
    segments = _seed_segments(tmp_path)
    file_seg = segments[0]
    payload_file = _payload((file_seg,), model="model-b")
    payload_full = _payload(segments, model="model-b")

    dest_b = _dest(b, "provider-b", "upstream-b")
    req_b_file = OutboundRequest(
        destination=dest_b, purpose="inference", channel="retry",
        project="demo", labels=(file_seg.label,), segments=(file_seg,),
        credential_id="cred-b")
    req_b_full = OutboundRequest(
        destination=dest_b, purpose="inference", channel="retry",
        project="demo", labels=tuple(s.label for s in segments),
        segments=segments, credential_id="cred-b")

    # Worker before restart obtains an approved quote + consent for B.
    gate_before = SendGate(
        policy, audit=OutboundAudit(audit_path),
        consent_store=ConsentStore(consent_path))
    old_quote = gate_before.quote(req_b_file, payload_file)
    old_consent = gate_before.consent(old_quote)
    audit_before = audit_path.read_text(encoding="utf-8")
    consent_before = consent_path.read_text(encoding="utf-8")
    _assert_no_raw(audit_before)
    _assert_no_raw(consent_before)

    # Restart after a mid-task policy switch to local-only: replaying the old
    # quote/consent is re-evaluated and blocked before bytes.
    restricted = replace(policy, local_only=True)
    gate_local = SendGate(
        restricted, audit=OutboundAudit(audit_path),
        consent_store=ConsentStore(consent_path))
    before_b = len(b.captures)
    with pytest.raises(OutboundBlocked) as stale:
        gate_local.send(old_quote, payload_file, consent=old_consent)
    assert "local_only" in stale.value.reasons
    assert len(b.captures) == before_b

    # Restart again with B allowed only file_content: retry of the full task
    # context is blocked, while a safe narrowed retry proceeds with only file
    # content after fresh consent bound to the new quote.
    gate_after = SendGate(
        policy, audit=OutboundAudit(audit_path),
        consent_store=ConsentStore(consent_path))
    with pytest.raises(OutboundBlocked):
        gate_after.quote(req_b_full, payload_full)
    assert len(b.captures) == before_b

    decision = gate_after.evaluate(req_b_full)
    kept, _dropped = narrow_segments(
        segments, decision.allowed_categories,
        allowed_sensitivity=decision.allowed_sensitivity)
    payload_kept = _payload(kept, model="model-b")
    quote = gate_after.quote(req_b_full, payload_kept)
    consent = gate_after.consent(quote)
    result = gate_after.send(quote, payload_kept, consent=consent)
    assert result.status_code == 200
    assert len(b.captures) == 1
    assert b.captures[0]["raw"] == serialize_payload(payload_kept)
    raw = b.captures[0]["raw"].decode("utf-8")
    assert FILE_CANARY in raw
    for canary in (HISTORY_CANARY, TOOL_CANARY, LOG_CANARY):
        assert canary not in raw
    # Old consent cannot be replayed for the new quote either.
    with pytest.raises(ConsentRequiredError):
        gate_after.send(quote, payload_kept, consent=old_consent)
    # Restored audit covers all processes and never contains raw content.
    final_audit = audit_path.read_text(encoding="utf-8")
    _assert_no_raw(final_audit)
    records = OutboundAudit(audit_path).records
    assert any(r.get("event") == "blocked" for r in records)
    assert any(r.get("event") == "sent" for r in records)
    assert any(r.get("event") == "consent_granted" for r in records)
    consent_text = consent_path.read_text(encoding="utf-8")
    _assert_no_raw(consent_text)
    assert "content_hash" in consent_text and "route_hash" in consent_text
    assert CRED_A not in consent_text and CRED_B not in consent_text


def test_cache_operations_respect_storage_route_and_audit_no_raw(tmp_path, servers):
    a, b, c = servers
    policy = _policy(a, b, c)
    gate = SendGate(policy, audit=OutboundAudit(tmp_path / "audit.jsonl"),
                    consent_store=ConsentStore(tmp_path / "consent.json"))
    segments = _seed_segments(tmp_path)
    file_seg = segments[0]
    payload = _payload((file_seg,), model="model-a")

    dest_a = _dest(a, "provider-a", "upstream-a")
    dest_b = _dest(b, "provider-b", "upstream-b")
    req_cache_a = OutboundRequest(
        destination=dest_a, purpose="inference", channel="cache",
        project="demo", labels=(file_seg.label,), segments=(file_seg,),
        storage=True, retention="account")
    req_cache_b = OutboundRequest(
        destination=dest_b, purpose="inference", channel="cache",
        project="demo", labels=(file_seg.label,), segments=(file_seg,),
        storage=True, retention="account")

    # B does not permit storage/account retention -> cache write blocked.
    with pytest.raises(OutboundBlocked):
        gate.cache_write(req_cache_b, payload)
    assert gate.cache_keys == ()

    # Local-only wins for remote cache writes too, even where A is allowed.
    local_only_gate = SendGate(replace(policy, local_only=True))
    with pytest.raises(OutboundBlocked) as local_block:
        local_only_gate.cache_write(req_cache_a, payload)
    assert "local_only" in local_block.value.reasons

    # A allows storage/account retention: write requires bound consent.
    quote = gate.quote(req_cache_a, payload)
    consent = gate.consent(quote)
    written = gate.cache_write(
        req_cache_a, payload, quote=quote, consent=consent)
    assert written["bytes_len"] == len(serialize_payload(payload))
    assert len(gate.cache_keys) == 1
    cached = gate.cache_read(req_cache_a)
    assert cached == serialize_payload(payload)

    # Different destination cannot read the entry (route-bound key).
    with pytest.raises(OutboundBlocked):
        gate.cache_read(req_cache_b)
    # Different credential route hash is a cache miss, not cross-route reuse.
    req_other_route = replace(req_cache_a, credential_id="cred-a")
    assert gate.cache_read(req_other_route) is None

    audit_text = gate.audit.to_json()
    _assert_no_raw(audit_text)
    events = [rec.get("event") for rec in gate.audit.records]
    assert "cache_write" in events and "cache_read" in events
    assert "cache_miss" in events
    export = gate.export_audit(tmp_path / "export.json")
    export_text = export.read_text(encoding="utf-8")
    _assert_no_raw(export_text)
    assert json.loads(export_text)["version"] == 1
    # Policy/quote/decision safe dicts contain no raw content or secrets.
    _assert_no_raw(json.dumps(policy.to_dict()))
    _assert_no_raw(json.dumps(quote.to_dict()))


def test_unknown_and_local_only_errors_audit_clean(tmp_path, servers):
    a, b, c = servers
    gate = SendGate(_policy(a, b, c))
    segments = _seed_segments(tmp_path)
    # Unknown classification denied without disclosure.
    unknown_seg = make_segment("mystery", "mystery_kind", "unknown content")
    dest_a = _dest(a, "provider-a", "upstream-a")
    req = OutboundRequest(
        destination=dest_a, purpose="inference", channel="direct",
        project="demo", labels=(unknown_seg.label,),
        segments=(unknown_seg,))
    with pytest.raises(OutboundBlocked) as error:
        gate.quote(req, _payload((unknown_seg,)))
    assert "unknown_classification" in error.value.reasons
    assert len(a.captures) == 0
    file_seg = segments[0]
    req_file = OutboundRequest(
        destination=dest_a, purpose="inference", channel="direct",
        project="demo", labels=(file_seg.label,), segments=(file_seg,),
        credential_id="cred-a")
    local_gate = SendGate(replace(_policy(a, b, c), local_only=True))
    with pytest.raises(OutboundBlocked) as local_error:
        local_gate.quote(req_file, _payload((file_seg,)))
    assert "local_only" in local_error.value.reasons
    assert len(a.captures) == 0
    _assert_no_raw(json.dumps([r for r in gate.audit.records]))
    _assert_no_raw(json.dumps([r for r in local_gate.audit.records]))


# ---------------------------------------------------------------------------
# Adversarial regressions (audit repair 1 -- all 15 findings)
# ---------------------------------------------------------------------------

def test_repair_local_only_verifies_actual_host_and_provider():
    remote_local_flag = Destination(
        provider="local", endpoint="https://api.remote.example/v1/chat",
        upstream="upstream-x", transport="native", local=True)
    assert remote_local_flag.is_local_endpoint() is False
    remote_local_label = Destination(
        provider="ollama", endpoint="https://api.remote.example/v1/chat",
        upstream="upstream-x", transport="native", local=None)
    assert remote_local_label.is_local_endpoint() is False
    hosted_on_loopback = Destination(
        provider="openai", endpoint="http://127.0.0.1:1234/v1/chat",
        upstream="upstream-x", transport="native", local=True)
    assert hosted_on_loopback.is_local_endpoint() is False

    rule = OutboundRule(
        name="looks-local", providers=("local",),
        endpoints=("https://api.remote.example",),
        upstreams=("upstream-x",), projects=("demo",), paths=("*",),
        purposes=("inference",), channels=("direct",),
        categories=("file_content",), max_sensitivity="internal")
    label = classify_text("file_content", "hello", project="demo")
    req = OutboundRequest(
        destination=remote_local_flag, purpose="inference", channel="direct",
        project="demo", labels=(label,))
    decision = evaluate_policy(
        OutboundPolicy(rules=(rule,), local_only=True, require_consent=False),
        req)
    assert not decision.allowed
    assert "local_only" in decision.reasons


def test_repair_url_userinfo_query_fragment_rejected_and_method_honored(
        tmp_path, servers):
    a, b, c = servers
    policy = _policy(a, b, c)
    gate = SendGate(policy, audit=OutboundAudit(tmp_path / "audit.jsonl"),
                    consent_store=ConsentStore(tmp_path / "consent.json"))
    segments = _seed_segments(tmp_path)
    file_seg = segments[0]
    payload = _payload((file_seg,), model="model-a")
    good = _dest(a, "provider-a", "upstream-a")

    for bad_endpoint, reason in (
        (f"{a.origin}/v1/chat?token=EXFIL", "endpoint_query"),
        (f"http://user:pass@127.0.0.1:{a.port}/v1/chat",
         "endpoint_userinfo"),
        (f"{a.endpoint}#fragment", "endpoint_fragment"),
        (f"{a.origin}/v1/../admin", "endpoint_path_traversal"),
    ):
        req_bad = OutboundRequest(
            destination=replace(good, endpoint=bad_endpoint),
            purpose="inference", channel="native", project="demo",
            labels=(file_seg.label,), segments=(file_seg,),
            credential_id="cred-a")
        with pytest.raises(OutboundBlocked) as error:
            gate.quote(req_bad, payload)
        assert reason in error.value.reasons
        assert len(a.captures) == 0

    req_good = OutboundRequest(
        destination=good, purpose="inference", channel="native",
        project="demo", labels=(file_seg.label,), segments=(file_seg,),
        credential_id="cred-a")
    for bad_url, reason in (
        (f"{a.endpoint}?leak=1", "endpoint_query"),
        (f"http://user:pass@127.0.0.1:{a.port}/v1/chat",
         "endpoint_userinfo"),
        (f"{a.endpoint}#leak", "endpoint_fragment"),
        (f"{a.origin}/v1/../admin", "endpoint_path_traversal"),
    ):
        quote = gate.quote(req_good, payload)
        consent = gate.consent(quote)
        with pytest.raises(DestinationChangedError) as target_error:
            gate.send(quote, payload, url=bad_url, consent=consent)
        assert reason in target_error.value.reasons
        assert len(a.captures) == 0

    quote = gate.quote(req_good, payload)
    consent = gate.consent(quote)
    result = gate.send(quote, payload, consent=consent, method="PUT")
    assert result.status_code == 200
    assert len(a.captures) == 1
    assert a.captures[0]["method"] == "PUT"
    assert a.captures[0]["path"] == "/v1/chat/completions"
    assert "?" not in a.captures[0]["path"]
    assert a.captures[0]["raw"] == serialize_payload(payload)


def test_repair_header_scanning_and_ambient_session_sanitized(
        tmp_path, servers):
    a, b, c = servers
    policy = _policy(a, b, c)
    gate = SendGate(policy, audit=OutboundAudit(tmp_path / "audit.jsonl"),
                    consent_store=ConsentStore(tmp_path / "consent.json"))
    segments = _seed_segments(tmp_path)
    file_seg = segments[0]
    payload = _payload((file_seg,), model="model-a")
    dest_a = _dest(a, "provider-a", "upstream-a")
    req_a = OutboundRequest(
        destination=dest_a, purpose="inference", channel="direct",
        project="demo", labels=(file_seg.label,), segments=(file_seg,),
        credential_id="cred-a")

    for bad_headers, expected in (
        ({"X-Custom": FILE_CANARY}, "forbidden_content_in_header:file_content"),
        ({"X-Custom": SECRET_CANARY}, "secret_in_header:x-custom"),
    ):
        quote = gate.quote(req_a, payload)
        consent = gate.consent(quote)
        with pytest.raises(OutboundBlocked) as error:
            gate.send(quote, payload, consent=consent, headers=bad_headers)
        assert any(expected in r for r in error.value.reasons)
    assert len(a.captures) == 0

    # Excluded segment text in a custom header is blocked too.
    dropped_seg = make_segment(
        "logs:extra", "logs", "excluded-only-text-xyz", path="logs/x.log",
        project="demo")
    all_segs = segments + (dropped_seg,)
    req_b = OutboundRequest(
        destination=_dest(b, "provider-b", "upstream-b"),
        purpose="inference", channel="delegated", project="demo",
        labels=tuple(s.label for s in all_segs), segments=all_segs,
        credential_id="cred-b")
    kept, _ = narrow_segments(
        all_segs, ("file_content",), allowed_sensitivity="internal")
    payload_b = _payload(kept, model="model-b")
    quote_b = gate.quote(req_b, payload_b)
    consent_b = gate.consent(quote_b)
    with pytest.raises(OutboundBlocked) as header_block:
        gate.send(quote_b, payload_b, consent=consent_b,
                  headers={"X-Leak": "excluded-only-text-xyz"})
    assert "excluded_segment_content_in_header" in header_block.value.reasons
    assert len(b.captures) == 0

    # Ambient session headers/trust_env/proxies never leak; own bound auth
    # header is still sent for the intended endpoint.
    session = requests.Session()
    session.trust_env = True
    session.headers["Authorization"] = "Bearer AMBIENT-LEAK"
    session.headers["X-Api-Key"] = "AMBIENT-API-KEY"
    session.headers["X-Canary"] = FILE_CANARY
    session.proxies = {"http": "http://127.0.0.1:9"}
    session_gate = SendGate(
        policy, audit=OutboundAudit(tmp_path / "audit2.jsonl"),
        consent_store=ConsentStore(tmp_path / "consent2.json"),
        session=session)
    quote = session_gate.quote(req_a, payload)
    consent = session_gate.consent(quote)
    assert session_gate.send(
        quote, payload, consent=consent).status_code == 200
    assert session.trust_env is False
    assert session.proxies == {}
    assert len(a.captures) == 1
    headers = a.captures[0]["headers"]
    assert headers["authorization"] == f"Bearer {CRED_A}"
    assert "AMBIENT" not in json.dumps(headers)
    assert "x-api-key" not in headers
    assert "x-canary" not in headers

    # With no credential bound, an ambient Authorization is stripped entirely.
    req_no_cred = replace(req_a, credential_id="")
    quote2 = session_gate.quote(req_no_cred, payload)
    consent2 = session_gate.consent(quote2)
    assert session_gate.send(
        quote2, payload, consent=consent2).status_code == 200
    assert "authorization" not in a.captures[1]["headers"]


def test_repair_json_unicode_escape_inspection(tmp_path, servers):
    a, b, c = servers
    policy = _policy(a, b, c)
    gate = SendGate(policy, audit=OutboundAudit(tmp_path / "audit.jsonl"),
                    consent_store=ConsentStore(tmp_path / "consent.json"))
    segments = _seed_segments(tmp_path)
    file_seg = segments[0]
    dest_a = _dest(a, "provider-a", "upstream-a")
    req_a = OutboundRequest(
        destination=dest_a, purpose="inference", channel="direct",
        project="demo", labels=(file_seg.label,),
        segments=(file_seg,), credential_id="cred-a")

    raw_secret = (
        '{"messages":[{"role":"user","content":'
        '"sk\\u002dant\\u002dapi03-Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2Jh1Gf0Dc"}]}')
    with pytest.raises(OutboundBlocked) as secret_error:
        gate.quote(req_a, raw_secret)
    assert any("secret_in_payload" in r
               for r in secret_error.value.reasons)
    assert len(a.captures) == 0

    raw_canary = (
        '{"CANARY\\u002dHIST\\u002d42b8d0e1":'
        '{"messages":[{"role":"user","content":"ok"}]}}')
    req_b = OutboundRequest(
        destination=_dest(b, "provider-b", "upstream-b"),
        purpose="inference", channel="delegated", project="demo",
        labels=(file_seg.label,), segments=(file_seg,),
        credential_id="cred-b")
    with pytest.raises(OutboundBlocked) as marker_error:
        gate.quote(req_b, raw_canary)
    assert any("forbidden_content:history" in r
               for r in marker_error.value.reasons)
    assert len(b.captures) == 0


@pytest.mark.parametrize("scanner_target", [
    "pedacito.security.scan_text_for_secrets",
    "pedacito.safety.has_secret",
])
def test_repair_scanner_failure_fails_closed(
        tmp_path, servers, monkeypatch, scanner_target):
    a, b, c = servers
    segments = _seed_segments(tmp_path)
    file_seg = segments[0]
    policy = _policy(a, b, c)
    gate = SendGate(policy)
    req_a = OutboundRequest(
        destination=_dest(a, "provider-a", "upstream-a"),
        purpose="inference", channel="direct", project="demo",
        labels=(file_seg.label,), segments=(file_seg,), credential_id="cred-a")
    payload = _payload((file_seg,), model="model-a")

    def boom(*_args, **_kwargs):
        raise RuntimeError("scanner unavailable")

    monkeypatch.setattr(scanner_target, boom)
    with pytest.raises(OutboundBlocked) as error:
        gate.quote(req_a, payload)
    assert "secret_scanner_unavailable" in error.value.reasons
    assert len(a.captures) == 0


def test_repair_effective_sensitivity_takes_max_of_explicit_and_labels():
    internal = classify_text("file_content", "hello")
    secret = classify_text("logs", "whatever", extra_categories=("secret",))
    unknown = classify_text("mystery_kind", "unknown")
    req_internal = OutboundRequest(
        destination=Destination(
            provider="p", endpoint="https://api.example.test/v1",
            upstream="u", local=False),
        labels=(internal,), sensitivity="public")
    assert internal.sensitivity == "internal"
    assert req_internal.effective_sensitivity == "internal"
    req_secret = replace(req_internal, labels=(internal, secret))
    assert req_secret.effective_sensitivity == "secret"
    req_unknown = replace(req_internal, labels=(internal, unknown))
    assert req_unknown.effective_sensitivity == "unknown"

    rule = OutboundRule(
        name="public-only", providers=("p",),
        endpoints=("https://api.example.test",), upstreams=("u",),
        projects=("*",), paths=("*",), purposes=("inference",),
        channels=("direct",), categories=("file_content",),
        max_sensitivity="public")
    decision = evaluate_policy(
        OutboundPolicy(rules=(rule,), require_consent=False), req_internal)
    assert not decision.allowed
    assert "sensitivity_exceeds_permission" in decision.reasons


def test_repair_cache_storage_keys_upstream_and_tightened_reads(
        tmp_path, servers):
    a, b, c = servers
    policy = _policy(a, b, c)
    segments = _seed_segments(tmp_path)
    file_seg = segments[0]
    log_seg = segments[3]
    dest_a = _dest(a, "provider-a", "upstream-a")
    payload = _payload((file_seg,), model="model-a")
    req_cache_a = OutboundRequest(
        destination=dest_a, purpose="inference", channel="cache",
        project="demo", labels=(file_seg.label,), segments=(file_seg,),
        storage=True, retention="account")

    gate = SendGate(policy, audit=OutboundAudit(tmp_path / "audit.jsonl"),
                    consent_store=ConsentStore(tmp_path / "consent.json"))
    with pytest.raises(OutboundBlocked) as storage_error:
        gate.cache_write(replace(req_cache_a, storage=False), payload)
    assert "cache_storage_required" in storage_error.value.reasons
    assert not any(
        r.get("event") == "cache_write" and r.get("storage") is True
        for r in gate.audit.records)

    # Project and path isolation in cache keys.
    rule_a_open = replace(policy.rules[0], name="a-open", projects=("*",))
    open_gate = SendGate(
        replace(policy, rules=(rule_a_open, policy.rules[1], policy.rules[2])),
        audit=OutboundAudit(tmp_path / "audit-open.jsonl"),
        consent_store=ConsentStore(tmp_path / "consent-open.json"))
    quote = open_gate.quote(req_cache_a, payload)
    consent = open_gate.consent(quote)
    open_gate.cache_write(req_cache_a, payload, quote=quote, consent=consent)
    assert open_gate.cache_keys
    assert any(key[2] == "demo" and key[3] for key in open_gate.cache_keys)
    other_project = replace(
        req_cache_a, project="proj-b", labels=(file_seg.label,),
        segments=(file_seg,))
    assert open_gate.cache_read(other_project) is None
    other_path_label = replace(file_seg.label, paths=("src/other.py",))
    other_path = replace(
        req_cache_a, labels=(other_path_label,),
        segments=(replace(file_seg, label=other_path_label),))
    assert open_gate.cache_read(other_path) is None

    # upstream_resolver is re-verified on cache_write(quote=...).
    state = {"upstream": "upstream-a"}
    res_gate = SendGate(
        policy, audit=OutboundAudit(tmp_path / "audit-res.jsonl"),
        consent_store=ConsentStore(tmp_path / "consent-res.json"),
        upstream_resolver=lambda _dest: state["upstream"])
    quote_res = res_gate.quote(req_cache_a, payload)
    consent_res = res_gate.consent(quote_res)
    state["upstream"] = "upstream-evil"
    with pytest.raises(OutboundBlocked) as upstream_block:
        res_gate.cache_write(
            req_cache_a, payload, quote=quote_res, consent=consent_res)
    assert "upstream_changed" in upstream_block.value.reasons
    assert res_gate.cache_keys == ()

    # Tightened allowed_sensitivity blocks a stale cached entry.
    old_policy = replace(
        policy, rules=(replace(policy.rules[0], name="a-secret",
                               max_sensitivity="secret"),
                       policy.rules[1], policy.rules[2]))
    sen_gate = SendGate(
        old_policy, audit=OutboundAudit(tmp_path / "audit-sen.jsonl"),
        consent_store=ConsentStore(tmp_path / "consent-sen.json"))
    q_sen = sen_gate.quote(req_cache_a, payload)
    c_sen = sen_gate.consent(q_sen)
    sen_gate.cache_write(req_cache_a, payload, quote=q_sen, consent=c_sen)
    tightened = replace(
        old_policy, rules=(replace(old_policy.rules[0],
                                   max_sensitivity="internal"),
                           old_policy.rules[1], old_policy.rules[2]))
    sen_gate.policy = tightened
    with pytest.raises(OutboundBlocked) as sens_block:
        sen_gate.cache_read(req_cache_a)
    assert "cache_sensitivity_not_allowed" in sens_block.value.reasons

    # Tightened sensitivity categories block stale cached entries.
    req_mix = OutboundRequest(
        destination=dest_a, purpose="inference", channel="cache",
        project="demo", labels=(file_seg.label, log_seg.label),
        segments=(file_seg, log_seg), storage=True, retention="account")
    mix_gate = SendGate(
        policy, audit=OutboundAudit(tmp_path / "audit-mix.jsonl"),
        consent_store=ConsentStore(tmp_path / "consent-mix.json"))
    q_mix = mix_gate.quote(req_mix, _payload((file_seg, log_seg)))
    c_mix = mix_gate.consent(q_mix)
    mix_gate.cache_write(req_mix, _payload((file_seg, log_seg)),
                         quote=q_mix, consent=c_mix)
    narrowed_rule = replace(policy.rules[0], name="a-narrow",
                            categories=("file_content",))
    mix_gate.policy = replace(
        policy, rules=(narrowed_rule, policy.rules[1], policy.rules[2]))
    with pytest.raises(OutboundBlocked) as cat_block:
        mix_gate.cache_read(req_mix)
    assert any("cache_categories_not_allowed" in r
               for r in cat_block.value.reasons)

    # Tightened final payload inspection (new marker) blocks cache_read.
    marker_gate = SendGate(
        policy, audit=OutboundAudit(tmp_path / "audit-mark.jsonl"),
        consent_store=ConsentStore(tmp_path / "consent-mark.json"))
    q_mark = marker_gate.quote(req_cache_a, payload)
    c_mark = marker_gate.consent(q_mark)
    marker_gate.cache_write(req_cache_a, payload,
                            quote=q_mark, consent=c_mark)
    sharp_markers = dict(policy.sensitive_markers)
    sharp_markers["secret"] = (FILE_CANARY,)
    marker_gate.policy = replace(policy, sensitive_markers=sharp_markers)
    with pytest.raises(OutboundBlocked) as marker_block:
        marker_gate.cache_read(req_cache_a)
    assert any("forbidden_content:secret" in r
               for r in marker_block.value.reasons)

    # upstream_resolver is re-verified on cache_read.
    state["upstream"] = "upstream-a"
    read_gate = SendGate(
        policy, audit=OutboundAudit(tmp_path / "audit-read.jsonl"),
        consent_store=ConsentStore(tmp_path / "consent-read.json"),
        upstream_resolver=lambda _dest: state["upstream"])
    q_read = read_gate.quote(req_cache_a, payload)
    c_read = read_gate.consent(q_read)
    read_gate.cache_write(req_cache_a, payload,
                          quote=q_read, consent=c_read)
    state["upstream"] = "upstream-evil"
    with pytest.raises(DestinationChangedError) as read_upstream:
        read_gate.cache_read(req_cache_a)
    assert "upstream_changed" in read_upstream.value.reasons


def test_repair_route_hash_binds_metadata_and_reevaluates_quote_request(
        tmp_path, servers):
    a, b, c = servers
    segments = _seed_segments(tmp_path)
    file_seg = segments[0]
    log_seg = segments[3]
    policy = _policy(a, b, c)
    gate = SendGate(policy, audit=OutboundAudit(tmp_path / "audit.jsonl"),
                    consent_store=ConsentStore(tmp_path / "consent.json"))
    dest_a = _dest(a, "provider-a", "upstream-a")
    base = OutboundRequest(
        destination=dest_a, purpose="inference", channel="direct",
        project="demo", labels=(file_seg.label,), segments=(file_seg,),
        credential_id="cred-a")
    h0 = base.route_hash()
    assert replace(base, project="other").route_hash() != h0
    assert replace(base, labels=(replace(file_seg.label, paths=("src/b.py",)),
                                 ), segments=(file_seg,)).route_hash() != h0
    assert replace(base, labels=(file_seg.label, log_seg.label),
                   segments=(file_seg, log_seg)).route_hash() != h0
    assert replace(base, sensitivity="secret").route_hash() != h0

    payload = _payload((file_seg,), model="model-a")
    quote = gate.quote(base, payload)
    consent = gate.consent(quote)
    gate.policy = replace(policy, local_only=True)
    with pytest.raises(OutboundBlocked) as revoked:
        gate.send(quote, payload, consent=consent)
    assert "local_only" in revoked.value.reasons
    assert len(a.captures) == 0
    assert any(r.get("event") == "blocked"
               for r in gate.audit.records)


def test_repair_cross_project_and_split_label_projects_checked():
    dest = Destination(
        provider="provider-x", endpoint="https://api.example.test/v1/chat",
        upstream="upstream-x", local=False)
    rule = OutboundRule(
        name="proj-a-only", providers=("provider-x",),
        endpoints=("https://api.example.test",), upstreams=("upstream-x",),
        projects=("projA",), paths=("*",), purposes=("inference",),
        channels=("direct",), categories=("file_content",),
        max_sensitivity="internal")
    policy = OutboundPolicy(rules=(rule,), require_consent=False)
    good = classify_text("file_content", "hello", project="projA")
    req = OutboundRequest(
        destination=dest, purpose="inference", channel="direct",
        project="projA", labels=(good,))
    assert evaluate_policy(policy, req).allowed
    split = replace(good, project="projA|projB")
    assert not evaluate_policy(
        policy, replace(req, labels=(split,))).allowed
    other_label = replace(good, project="projB")
    assert not evaluate_policy(
        policy, replace(req, labels=(other_label,))).allowed


def test_repair_path_and_endpoint_traversal_rejected():
    assert outbound_policy._match_path(
        "src/../secret.py", ("src/**",)) is False
    assert outbound_policy._match_path(
        "src/%2e%2e/secret.py", ("src/**",)) is False
    assert outbound_policy._match_path(
        "src/ok/../app.py", ("src/**",)) is False
    assert outbound_policy._match_path(
        "src/app.py", ("src/**",)) is True
    assert outbound_policy._endpoint_matches(
        "https://api.example.test/v1/../admin",
        "https://api.example.test") is False
    assert outbound_policy._endpoint_matches(
        "https://api.example.test/%2e%2e/admin",
        "https://api.example.test") is False
    assert outbound_policy._endpoint_matches(
        "https://api.example.test/v1",
        "https://api.example.test/v1/../admin") is False
    dest = Destination(
        provider="provider-x",
        endpoint="https://api.example.test/v1/../admin",
        upstream="upstream-x", local=False)
    rule = OutboundRule(
        name="wild", providers=("provider-x",), endpoints=("*",),
        upstreams=("*",), projects=("*",), paths=("*",),
        purposes=("inference",), channels=("direct",),
        categories=("file_content",))
    label = classify_text("file_content", "hello", project="demo")
    decision = evaluate_policy(
        OutboundPolicy(rules=(rule,), require_consent=False),
        OutboundRequest(destination=dest, purpose="inference",
                        channel="direct", project="demo", labels=(label,)))
    assert not decision.allowed
    assert "endpoint_path_traversal" in decision.reasons


def test_repair_multi_rule_union_does_not_escalate():
    dest = Destination(
        provider="provider-x", endpoint="https://api.example.test/v1/chat",
        upstream="upstream-x", local=False)
    rule_logs = OutboundRule(
        name="rule-logs", providers=("provider-x",),
        endpoints=("https://api.example.test",), upstreams=("upstream-x",),
        projects=("*",), paths=("*",), purposes=("inference",),
        channels=("direct",), categories=("logs",),
        max_sensitivity="internal")
    rule_file = OutboundRule(
        name="rule-file", providers=("provider-x",),
        endpoints=("https://api.example.test",), upstreams=("upstream-x",),
        projects=("*",), paths=("*",), purposes=("inference",),
        channels=("direct",), categories=("file_content",),
        max_sensitivity="secret")
    file_label = classify_text("file_content", "hello")
    log_label = classify_text("logs", "log")
    req = OutboundRequest(
        destination=dest, purpose="inference", channel="direct",
        project="demo", labels=(file_label, log_label))
    strict = OutboundPolicy(
        rules=(rule_logs, rule_file), allow_narrowing=False,
        require_consent=False)
    decision = evaluate_policy(strict, req)
    assert not decision.allowed
    assert not ({"logs", "file_content"} <= set(decision.allowed_categories))

    narrow = replace(strict, allow_narrowing=True)
    narrowed = evaluate_policy(narrow, req)
    if narrowed.allowed:
        assert narrowed.allowed_categories in (
            frozenset({"logs"}), frozenset({"file_content"}))
        if narrowed.allowed_categories == frozenset({"logs"}):
            assert narrowed.allowed_sensitivity == "internal"
        else:
            assert narrowed.allowed_sensitivity == "secret"

    rule_unknown = OutboundRule(
        name="rule-unknown", providers=("provider-x",),
        endpoints=("https://api.example.test",), upstreams=("upstream-x",),
        projects=("*",), paths=("*",), purposes=("inference",),
        channels=("direct",), categories=("unknown",),
        max_sensitivity="unknown", allow_unknown=True)
    unknown = classify_text("mystery_kind", "unknown")
    req_unknown = OutboundRequest(
        destination=dest, purpose="inference", channel="direct",
        project="demo", labels=(file_label, unknown))
    strict_unknown = OutboundPolicy(
        rules=(rule_file, rule_unknown), allow_narrowing=False,
        require_consent=False)
    assert not evaluate_policy(strict_unknown, req_unknown).allowed


def test_repair_consent_store_file_lock_reload_and_atomic_save(
        tmp_path, servers, monkeypatch):
    a, b, c = servers
    audit_path = tmp_path / "audit.jsonl"
    consent_path = tmp_path / "consent.json"
    policy = _policy(a, b, c)
    segments = _seed_segments(tmp_path)
    file_seg = segments[0]
    payload = _payload((file_seg,), model="model-a")
    req = OutboundRequest(
        destination=_dest(a, "provider-a", "upstream-a"),
        purpose="inference", channel="direct", project="demo",
        labels=(file_seg.label,), segments=(file_seg,), credential_id="cred-a")
    store1 = ConsentStore(consent_path)
    gate = SendGate(policy, audit=OutboundAudit(audit_path),
                    consent_store=store1)
    quote = gate.quote(req, payload)
    consent = gate.consent(quote)
    store2 = ConsentStore(consent_path)

    # Second worker reloads disk under the file lock and consumes the grant.
    assert store2.redeem(consent, quote) == (True, "ok")
    assert store1.redeem(consent, quote) == (False, "consent_replayed")

    # Concurrent workers: exactly one redemption succeeds.
    quote2 = gate.quote(req, payload)
    consent2 = gate.consent(quote2)
    barrier = threading.Barrier(2)
    results: list[tuple[bool, str]] = []
    lock = threading.Lock()

    def worker():
        store = ConsentStore(consent_path)
        barrier.wait(timeout=5)
        outcome = store.redeem(consent2, quote2)
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert sum(1 for ok, _ in results if ok) == 1
    assert any(reason == "consent_replayed"
               for ok, reason in results if not ok)

    # Save failures propagate rather than being swallowed.
    quote3 = gate.quote(req, payload)
    real_replace = outbound_policy.os.replace

    def fail_replace(*_args, **_kwargs):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(outbound_policy.os, "replace", fail_replace)
    with pytest.raises(OSError):
        store1.issue(quote3)
    monkeypatch.setattr(outbound_policy.os, "replace", real_replace)
    assert not list(tmp_path.glob(".consent.json.*.tmp"))


def test_repair_endpoint_display_redacts_userinfo_query_fragment():
    raw = "user:pass@api.example.test/v1/chat?token=SECRET#frag"
    shown = outbound_policy._endpoint_display(raw)
    assert shown == "<invalid-endpoint>"
    assert "SECRET" not in shown and "user:pass" not in shown
    full = outbound_policy._endpoint_display(
        "https://user:pass@api.example.test/v1/chat?token=SECRET#frag")
    assert full == "https://api.example.test/v1/chat"
    assert "SECRET" not in full and "user" not in full and "pass" not in full
    dest = Destination(
        provider="p",
        endpoint="user:pass@api.example.test/v1?token=SECRET#frag",
        upstream="u", local=False)
    assert "SECRET" not in json.dumps(dest.to_dict())
    assert "user:pass" not in json.dumps(dest.to_dict())


def test_repair_actual_upstream_and_resolver_both_checked(tmp_path, servers):
    a, b, c = servers
    policy = _policy(a, b, c)
    segments = _seed_segments(tmp_path)
    file_seg = segments[0]
    payload = _payload((file_seg,), model="model-a")
    req = OutboundRequest(
        destination=_dest(a, "provider-a", "upstream-a"),
        purpose="inference", channel="direct", project="demo",
        labels=(file_seg.label,), segments=(file_seg,), credential_id="cred-a")
    state = {"upstream": "upstream-a"}
    gate = SendGate(
        policy, audit=OutboundAudit(tmp_path / "audit.jsonl"),
        consent_store=ConsentStore(tmp_path / "consent.json"),
        upstream_resolver=lambda _dest: state["upstream"])

    # Resolver matches expected, but actual_upstream disagrees -> blocked.
    quote = gate.quote(req, payload)
    consent = gate.consent(quote)
    with pytest.raises(DestinationChangedError) as actual_error:
        gate.send(quote, payload, consent=consent,
                  actual_upstream="upstream-evil")
    assert "upstream_changed" in actual_error.value.reasons
    assert len(a.captures) == 0

    # Resolver mismatches expected even when actual_upstream matches -> blocked.
    state["upstream"] = "upstream-a"
    quote2 = gate.quote(req, payload)
    consent2 = gate.consent(quote2)
    state["upstream"] = "upstream-evil"
    with pytest.raises(DestinationChangedError) as resolved_error:
        gate.send(quote2, payload, consent=consent2,
                  actual_upstream="upstream-a")
    assert "upstream_changed" in resolved_error.value.reasons
    assert len(a.captures) == 0

    # Both provided and agreeing with the destination -> allowed.
    state["upstream"] = "upstream-a"
    quote3 = gate.quote(req, payload)
    consent3 = gate.consent(quote3)
    result = gate.send(quote3, payload, consent=consent3,
                       actual_upstream="upstream-a")
    assert result.status_code == 200
    assert len(a.captures) == 1


def test_windows_msvcrt_lock_fallback_retries_and_unlocks(tmp_path, monkeypatch):
    """Portable lock regression: without fcntl (Windows), ConsentStore uses
    msvcrt.locking on byte 0 with retry on contention and unlock before close."""
    import sys
    import types

    calls: list[tuple[int, int]] = []
    state = {"first": True}
    fake = types.ModuleType("msvcrt")
    fake.LK_NBLCK = 2
    fake.LK_UNLCK = 0

    def locking(fd, mode, nbytes):
        calls.append((mode, nbytes))
        if mode == fake.LK_NBLCK and state["first"]:
            state["first"] = False
            raise OSError("simulated contention")
        return None

    fake.locking = locking
    monkeypatch.setitem(sys.modules, "fcntl", None)
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(outbound_policy.time, "sleep", lambda _s: None)

    path = tmp_path / "consent.json"
    ConsentStore(path)
    lock_path = tmp_path / "consent.json.lock"
    assert lock_path.stat().st_size >= 1
    assert calls[0] == (fake.LK_NBLCK, 1)
    assert calls[1] == (fake.LK_NBLCK, 1)
    assert calls[-1] == (fake.LK_UNLCK, 1)
    assert sum(1 for mode, _ in calls if mode == fake.LK_NBLCK) >= 2
    assert sum(1 for mode, _ in calls if mode == fake.LK_UNLCK) >= 1
