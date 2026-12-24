"""WP-9613: explicit one-use scoped hybrid rescue acceptance tests.

Covers policy support, demonstrated-blocker preview with canonical bytes +
hash, decline with zero hosted egress, sensitive-data / local-only
enforcement (reusing WP-9625 outbound checks), narrowing consent, offline
fallback, stale-advice / changed-file refusal, single-use replay refusal,
binding drift refusal and matched offline/simulated comparison reporting.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler

import pytest

from pedacito import hybrid_routing as rescue
from pedacito.outbound_policy import (
    Destination,
    OutboundPolicy,
    OutboundRule,
    classify_text,
    make_segment,
    serialize_payload,
)
from pedacito.local_server import LocalHTTPServer

FILE_CANARY = "CANARY-FILE-9613-a1b2"
LOG_CANARY = "CANARY-LOG-9613-c3d4"
SECRET_CANARY = "sk-ant-api03-Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2Jh1Gf0Dc"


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
        body = json.dumps(self.server.response_body).encode("utf-8")
        self.send_response(int(self.server.status_code))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


class _LoopbackServer:
    def __init__(self):
        self.httpd = LocalHTTPServer(("127.0.0.1", 0), _CaptureHandler)
        self.httpd.captures = []
        self.httpd.response_body = {
            "advice": "local patch suggestion",
            "cost_usd": 0.01,
        }
        self.httpd.status_code = 200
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
    def captures(self) -> list[dict]:
        return self.httpd.captures

    @property
    def response_body(self) -> dict:
        return self.httpd.response_body

    @response_body.setter
    def response_body(self, value: dict):
        self.httpd.response_body = value

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


@pytest.fixture()
def server():
    srv = _LoopbackServer()
    try:
        yield srv
    finally:
        srv.close()


def _destination(server, *, provider="provider-a", endpoint=None, model="model-a",
                 upstream="upstream-a", local=False):
    return Destination(
        provider=provider,
        endpoint=endpoint or server.endpoint,
        upstream=upstream,
        transport="compatibility",
        model=model,
        local=local,
    )


def _policy(
    server,
    *,
    categories=("file_content", "history", "logs"),
    providers=("provider-a", "provider-b"),
    local_only=False,
    max_sensitivity="internal",
    endpoints=None,
):
    rule = OutboundRule(
        name="scoped-rescue-authorized",
        categories=categories,
        providers=providers,
        endpoints=(endpoints or (server.origin,)),
        upstreams=("upstream-a",),
        projects=("demo",),
        paths=("*",),
        purposes=("inference",),
        channels=("hybrid",),
        max_sensitivity=max_sensitivity,
    )
    return OutboundPolicy(
        rules=(rule,),
        local_only=local_only,
        allow_narrowing=True,
        require_consent=True,
    )


def _segments(*, with_logs=True, secret=False):
    text = f"# synthetic source\nVALUE = '{FILE_CANARY}'\n"
    if secret:
        text += f"API_KEY = '{SECRET_CANARY}'\n"
    segs = [
        make_segment("file:src/app.py", "file_content", text,
                     path="src/app.py", project="demo"),
    ]
    if with_logs:
        segs.append(make_segment(
            "log:logs/run.log", "logs",
            f"run failed with {LOG_CANARY}", path="logs/run.log",
            project="demo"))
    return tuple(segs)


def _blocker(**kwargs):
    return rescue.RescueBlocker(
        reason=kwargs.get("reason", "local verifier fails after 2 retries"),
        local_model=kwargs.get("local_model", "local-7b"),
        evidence=kwargs.get("evidence", "unit check failed at src/app.py:2"),
    )


def _session(server, *, policy_name="balanced", allowed_providers=(),
             outbound=None, offline=False, transport=None, max_cost_usd=0.05):
    return rescue.ScopedRescueSession(
        policy_name,
        outbound or _policy(server),
        allowed_providers=allowed_providers,
        max_cost_usd=max_cost_usd,
        transport=transport,
        offline=offline,
    )


def _preview(session, server, *, segments=None, files=None, max_cost_usd=0.05,
             destination=None, **kwargs):
    return session.preview(
        _blocker(**kwargs),
        destination=destination or _destination(server),
        segments=segments or _segments(),
        files=files,
        max_cost_usd=max_cost_usd,
        project="demo",
    )


# --------------------------------------------------------------------------- #
# Policies and preview contract
# --------------------------------------------------------------------------- #

def test_supported_policies_and_custom_explicit_providers(server):
    assert rescue.RESCUE_POLICIES == (
        "local_only", "local_preferred", "balanced", "quality_first", "custom")

    for name in ("local_preferred", "balanced", "quality_first"):
        sess = _session(server, policy_name=name)
        preview = _preview(sess, server)
        assert preview.status == "pending"
        assert preview.payload_hash == rescue._sha256_bytes(
            serialize_payload(preview.payload))
        assert preview.to_dict()["max_cost_usd"] == 0.05

    with pytest.raises(ValueError):
        rescue.RescuePolicy(name="custom")
    with pytest.raises(ValueError):
        rescue.RescuePolicy(name="unknown")
    with pytest.raises(rescue.RescueDenied):
        _session(server, policy_name="local_only").preview(
            _blocker(), destination=_destination(server),
            segments=_segments(), max_cost_usd=0.05, project="demo")

    custom_ok = _session(server, policy_name="custom",
                         allowed_providers=("provider-a",))
    assert _preview(custom_ok, server).destination.provider == "provider-a"

    custom_other = _session(server, policy_name="custom",
                            allowed_providers=("provider-b",))
    with pytest.raises(rescue.RescueDenied) as excinfo:
        _preview(custom_other, server)
    assert "provider_not_allowed" in excinfo.value.reasons
    assert server.captures == []


def test_preview_contains_exact_canonical_bytes_hash_blocker_destination_cost(server):
    sess = _session(server, max_cost_usd=0.05)
    preview = _preview(sess, server)
    shown = preview.to_dict()

    assert shown["blocker_reason"].startswith("local verifier fails")
    assert shown["destination"]["provider"] == "provider-a"
    assert shown["destination"]["endpoint"] == server.endpoint
    assert shown["destination"]["model"] == "model-a"
    assert shown["max_cost_usd"] == 0.05
    assert shown["payload_hash"] == rescue._sha256_bytes(preview.payload_bytes)
    assert preview.payload_bytes == serialize_payload(preview.payload)
    assert shown["canonical_payload_json"] == preview.payload_bytes.decode("utf-8")
    assert FILE_CANARY in shown["canonical_payload_json"]
    assert shown["canonical_bytes_len"] == len(preview.payload_bytes)

    # No hosted egress merely from previewing.
    assert server.captures == []
    assert sess.egress_calls == 0


def test_blocker_must_be_demonstrated(server):
    sess = _session(server)
    with pytest.raises(rescue.RescueDenied) as excinfo:
        sess.preview(
            rescue.RescueBlocker(reason="", evidence=""),
            destination=_destination(server),
            segments=_segments(),
            max_cost_usd=0.05,
            project="demo",
        )
    assert "blocker_not_demonstrated" in excinfo.value.reasons
    assert server.captures == []


# --------------------------------------------------------------------------- #
# Denial / sensitive data / local_only / offline
# --------------------------------------------------------------------------- #

def test_denial_zero_hosted_egress(server):
    sess = _session(server)
    preview = _preview(sess, server)
    outcome = sess.decline(preview)
    assert outcome.status == "declined"
    assert outcome.bytes_transferred == 0
    assert outcome.advice is None
    assert outcome.hosted_egress_attempted is False
    assert server.captures == []
    assert sess.egress_calls == 0
    assert sess.egress_bytes == 0

    with pytest.raises(rescue.RescueConsentError):
        sess.authorize(preview)


def test_sensitive_data_and_local_only_enforcement(server):
    # Principle-of-least-privilege: local_only is enforced by both the rescue
    # policy and WP-9625's outbound policy.
    local_policy = _session(server, policy_name="local_only")
    with pytest.raises(rescue.RescueDenied) as local_exc:
        _preview(local_policy, server)
    assert "local_only" in local_exc.value.reasons
    assert server.captures == []

    outbound_local_only = _session(
        server, policy_name="balanced",
        outbound=_policy(server, local_only=True))
    with pytest.raises(rescue.RescueDenied) as op_exc:
        _preview(outbound_local_only, server)
    assert "local_only" in op_exc.value.reasons
    assert server.captures == []

    # Sensitive secret canary is classified by WP-9625 and never offered for
    # hosted preview (zero egress).
    secret_seg = make_segment(
        "file:src/app.py", "file_content",
        f"API_KEY = '{SECRET_CANARY}'", path="src/app.py", project="demo")
    assert "secret" in secret_seg.label.categories
    assert classify_text("file_content", f"API_KEY = '{SECRET_CANARY}'").sensitivity == "secret"
    sensitive_sess = _session(server)
    with pytest.raises(rescue.RescueDenied) as sens_exc:
        _preview(sensitive_sess, server,
                 segments=_segments(secret=True))
    assert sens_exc.value.reasons
    assert server.captures == []
    assert sensitive_sess.egress_calls == 0

    # Custom policy refusing an unapproved provider also sends nothing.
    custom_denied = _session(server, policy_name="custom",
                             allowed_providers=("provider-b",))
    with pytest.raises(rescue.RescueDenied):
        _preview(custom_denied, server)
    assert server.captures == []


def test_offline_fallback(server):
    sess = _session(server, offline=True)
    preview = _preview(sess, server)
    consent = sess.authorize(preview)
    outcome = sess.dispatch(consent)
    assert outcome.status == "offline_fallback"
    assert outcome.bytes_transferred == 0
    assert outcome.advice is None
    assert outcome.hosted_egress_attempted is False
    assert server.captures == []
    assert sess.egress_bytes == 0
    assert consent.used is False
    assert sess.apply(outcome).status == "refused"

    # A transport that goes offline also degrades cleanly to local fallback.
    def offline_transport(envelope):
        raise rescue.OfflineUnavailable(("offline",))

    offline_sess = _session(server, transport=offline_transport)
    preview2 = _preview(offline_sess, server)
    consent2 = offline_sess.authorize(preview2)
    outcome2 = offline_sess.dispatch(consent2)
    assert outcome2.status == "offline_fallback"
    assert outcome2.bytes_transferred == 0
    assert outcome2.advice is None
    assert server.captures == []


# --------------------------------------------------------------------------- #
# Narrowed consent, binding drift and one-use replay
# --------------------------------------------------------------------------- #

def test_narrowed_consent_only_approved_subset_leaves(server):
    sess = _session(server)
    full = _preview(sess, server, segments=_segments(with_logs=True))
    assert FILE_CANARY in full.payload_bytes.decode("utf-8")
    assert LOG_CANARY in full.payload_bytes.decode("utf-8")
    assert server.captures == []

    narrowed = sess.narrow(full, keep_segment_ids=("file:src/app.py",))
    assert narrowed.narrowed_from == full.preview_id
    assert narrowed.payload_hash != full.payload_hash
    text = narrowed.payload_bytes.decode("utf-8")
    assert FILE_CANARY in text
    assert LOG_CANARY not in text
    assert [s.id for s in narrowed.segments] == ["file:src/app.py"]

    # Category-based narrowing works too and only keeps approved content.
    narrow_cat = sess.narrow(full, allowed_categories=("file_content",))
    assert LOG_CANARY not in narrow_cat.payload_bytes.decode("utf-8")
    with pytest.raises(rescue.RescueDenied):
        sess.narrow(full, allowed_categories=("file_content", "secret"))

    consent = sess.authorize(narrowed, nonce="narrow-consent-1")
    assert consent.payload_hash == narrowed.payload_hash
    outcome = sess.dispatch(consent)
    assert outcome.status == "consulted"
    assert outcome.bytes_transferred == len(narrowed.payload_bytes)
    assert len(server.captures) == 1
    raw = server.captures[0]["raw"].decode("utf-8")
    assert FILE_CANARY in raw
    assert LOG_CANARY not in raw
    assert outcome.advice is not None
    assert outcome.advice.text == "local patch suggestion"


def test_binding_drift_and_changed_route_refused(server):
    sess = _session(server)
    full = _preview(sess, server)
    narrowed = sess.narrow(full, keep_segment_ids=("file:src/app.py",))

    # Consent bound to full refuses narrowed payload, and vice versa.
    full_consent = sess.authorize(full, nonce="full-1")
    with pytest.raises(rescue.RescueConsentError) as drift1:
        sess.dispatch(full_consent, payload=narrowed.payload)
    assert "payload_hash_mismatch" in drift1.value.reasons

    narrow_consent = sess.authorize(narrowed, nonce="narrow-1")
    with pytest.raises(rescue.RescueConsentError) as drift2:
        sess.dispatch(narrow_consent, payload=full.payload)
    assert "payload_hash_mismatch" in drift2.value.reasons

    # Changed destination / route is refused.
    other_dest = _destination(server, provider="provider-b",
                              endpoint=server.origin + "/v2/chat/completions",
                              model="model-b")
    with pytest.raises(rescue.RescueConsentError) as route_exc:
        sess.dispatch(narrow_consent, destination=other_dest)
    assert "route_changed" in route_exc.value.reasons or \
        "destination_changed" in route_exc.value.reasons

    # Changed max cost bound is refused.
    with pytest.raises(rescue.RescueConsentError) as cost_exc:
        sess.dispatch(narrow_consent, max_cost_usd=0.50)
    assert "max_cost_mismatch" in cost_exc.value.reasons

    # Unknown nonce is refused.
    with pytest.raises(rescue.RescueConsentError):
        sess.dispatch("not-a-real-nonce")
    assert server.captures == []
    assert sess.egress_calls == 0


def test_single_use_replay_refused(server):
    sess = _session(server)
    preview = _preview(sess, server)
    consent = sess.authorize(preview, nonce="once-only-1")
    first = sess.dispatch(consent)
    assert first.status == "consulted"
    assert len(server.captures) == 1
    assert consent.used is True and consent.uses == 1

    with pytest.raises(rescue.RescueConsentError) as replay:
        sess.dispatch(consent)
    assert "consent_replayed" in replay.value.reasons
    assert len(server.captures) == 1
    assert sess.egress_calls == 1

    # Reusing the same nonce for a fresh authorization is also refused.
    preview2 = _preview(sess, server)
    with pytest.raises(rescue.RescueConsentError) as nonce_exc:
        sess.authorize(preview2, nonce="once-only-1")
    assert "nonce_reused" in nonce_exc.value.reasons
    assert len(server.captures) == 1


def test_max_cost_bound_enforced_against_reported_cost(server):
    server.response_body = {"advice": "too expensive", "cost_usd": 0.50}
    sess = _session(server, max_cost_usd=0.05)
    preview = _preview(sess, server, max_cost_usd=0.05)
    consent = sess.authorize(preview)
    outcome = sess.dispatch(consent)
    assert outcome.status == "cost_bound_exceeded"
    assert outcome.advice is None
    assert outcome.cost_usd == 0.50
    assert outcome.max_cost_usd == 0.05
    assert len(server.captures) == 1
    assert sess.apply(outcome).status == "refused"


# --------------------------------------------------------------------------- #
# Local retry, stale advice / changed files, local verification
# --------------------------------------------------------------------------- #

def test_try_another_local_model_has_zero_hosted_egress(server):
    sess = _session(server)
    preview = _preview(sess, server)
    local_dest = Destination(
        provider="local", endpoint="http://127.0.0.1:11434/v1",
        transport="compatibility", model="local-14b", local=True)
    calls = []

    def local_runner(model, dest):
        calls.append((model, dest.model if dest else ""))
        return {"success": True, "output": "local fix"}

    result = sess.try_another_local(
        "local-14b", destination=local_dest, runner=local_runner,
        preview=preview)
    assert result.executed is True
    assert result.success is True
    assert result.output == "local fix"
    assert result.hosted_egress_bytes == 0
    assert calls == [("local-14b", "local-14b")]
    assert preview.status == "resolved_locally"
    assert server.captures == []
    assert sess.egress_calls == 0
    with pytest.raises(rescue.RescueConsentError):
        sess.authorize(preview)

    with pytest.raises(rescue.RescueDenied) as excinfo:
        sess.try_another_local(
            "hosted-disguised", destination=_destination(server))
    assert "local_destination_required" in excinfo.value.reasons
    assert server.captures == []


def test_stale_advice_and_changed_files_after_consultation_refused(
        server, tmp_path):
    source = tmp_path / "src" / "app.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(f"VALUE = '{FILE_CANARY}'\n", encoding="utf-8")
    sess = _session(server)
    preview = _preview(sess, server, files=[source])
    consent = sess.authorize(preview)
    outcome = sess.dispatch(consent)
    assert outcome.status == "consulted"
    assert source.read_text(encoding="utf-8") == f"VALUE = '{FILE_CANARY}'\n"

    # Hosted advice is not blindly applied; it requires explicit local apply.
    apply_calls = []

    def local_apply(advice):
        apply_calls.append(advice.text)
        return {"applied": True}

    # Change the source file after consultation: advice is stale and refused.
    source.write_text(f"VALUE = '{FILE_CANARY}'\n# changed\n", encoding="utf-8")
    with pytest.raises(rescue.RescueStaleError) as stale:
        sess.apply(outcome, local_apply=local_apply,
                   local_verifier=lambda advice: True)
    assert "files_changed_after_consultation" in stale.value.reasons
    assert apply_calls == []
    assert any(e["event"] == "stale_advice_refused" for e in sess.events)

    # Changing a file after preview/authorization refuses the dispatch itself.
    preview2 = _preview(sess, server, files=[source])
    consent2 = sess.authorize(preview2)
    source.write_text("tampered before dispatch\n", encoding="utf-8")
    captures_before = len(server.captures)
    with pytest.raises(rescue.RescueConsentError) as changed:
        sess.dispatch(consent2)
    assert "files_changed" in changed.value.reasons
    assert len(server.captures) == captures_before


def test_local_application_and_independent_verification_contract(
        server, tmp_path):
    sess = _session(server)
    preview = _preview(sess, server, segments=_segments(with_logs=False))
    consent = sess.authorize(preview)
    outcome = sess.dispatch(consent)
    assert outcome.status == "consulted"
    assert outcome.requires_local_verification is True
    assert outcome.advice.requires_local_verification is True

    # Never blindly apply hosted advice.
    with pytest.raises(rescue.RescueError) as no_apply:
        sess.apply(outcome)
    assert "local_apply_required" in no_apply.value.reasons

    applied = []

    def local_apply(advice):
        applied.append(advice.text)
        return {"applied": True}

    with pytest.raises(rescue.RescueError) as no_verify:
        sess.apply(outcome, local_apply=local_apply)
    assert "local_verification_required" in no_verify.value.reasons

    verified = sess.apply(
        outcome, local_apply=local_apply,
        local_verifier=lambda advice: {
            "passed": True, "evidence": "local unit check passed"})
    assert verified.status == "verified"
    assert verified.applied is True and verified.verified is True
    assert verified.success is True
    assert applied == ["local patch suggestion"]

    # A second outcome whose independent verifier fails is not complete.
    outcome2 = sess.dispatch(sess.authorize(_preview(
        sess, server, segments=_segments(with_logs=False))))
    failed = sess.apply(
        outcome2, local_apply=lambda advice: None,
        local_verifier=lambda advice: {"passed": False,
                                       "evidence": "local check failed"})
    assert failed.status == "verification_failed"
    assert failed.applied is True and failed.verified is False
    assert failed.success is False


# --------------------------------------------------------------------------- #
# Matched offline/simulated comparison table
# --------------------------------------------------------------------------- #

def test_matched_offline_comparison_table(server):
    outbound = _policy(server)
    dest = _destination(server)
    segments = _segments(with_logs=False)
    scenarios = [
        {
            "id": "task-local-solves",
            "segments": segments,
            "local_model": "local-7b",
            "local": {"success": True, "corrections": 1,
                      "cost_usd": 0.0, "bytes_transferred": 0},
            "hosted": {"advice": "hosted patch", "cost_usd": 0.03,
                       "success": True, "corrections": 1},
        },
        {
            "id": "task-blocked-rescued",
            "segments": segments,
            "local_model": "local-7b",
            "blocker_reason": "local unit check failed after retries",
            "local": {"success": False, "corrections": 2,
                      "cost_usd": 0.0, "bytes_transferred": 0},
            "hosted": {"advice": "local patch suggestion",
                       "cost_usd": 0.02, "success": True,
                       "corrections": 1},
            "hybrid_corrections": 0,
        },
    ]
    result = rescue.run_matched_offline_comparison(
        scenarios, policy="balanced", outbound_policy=outbound,
        destination=dest, max_cost_usd=0.05,
    )
    assert result["live"] is False
    assert result["evidence_kind"] == "offline_simulated"
    assert "OFFLINE" in result["label"] and "SIMULATED" in result["label"]
    rows = result["rows"]
    assert len(rows) == 6
    assert {(r.task_id, r.mode) for r in rows} == {
        (task, mode)
        for task in ("task-local-solves", "task-blocked-rescued")
        for mode in ("local_only", "hosted_only", "hybrid")
    }
    by_key = {(r.task_id, r.mode): r for r in rows}
    for row in rows:
        assert row.label == rescue.OFFLINE_COMPARISON_LABEL
        assert "OFFLINE" in row.label and "SIMULATED" in row.label

    # Task that local solves: hybrid does no hosted egress and matches local.
    hybrid_local = by_key[("task-local-solves", "hybrid")]
    local_only = by_key[("task-local-solves", "local_only")]
    assert hybrid_local.success is True
    assert hybrid_local.cost_usd == 0.0
    assert hybrid_local.bytes_transferred == 0
    assert hybrid_local.corrections == local_only.corrections

    # Blocked task: local-only fails free, hosted-only pays/transfers, hybrid
    # consults once within bound and succeeds after local verification.
    local_blocked = by_key[("task-blocked-rescued", "local_only")]
    hosted_blocked = by_key[("task-blocked-rescued", "hosted_only")]
    hybrid_blocked = by_key[("task-blocked-rescued", "hybrid")]
    assert local_blocked.success is False
    assert local_blocked.cost_usd == 0.0
    assert hosted_blocked.success is True
    assert hosted_blocked.cost_usd == 0.02
    assert hosted_blocked.bytes_transferred > 0
    assert hybrid_blocked.success is True
    assert hybrid_blocked.cost_usd == 0.02
    assert hybrid_blocked.bytes_transferred > 0
    assert hybrid_blocked.corrections == 0

    table = result["table"]
    assert rescue.OFFLINE_COMPARISON_LABEL in table
    for mode in ("local_only", "hosted_only", "hybrid"):
        assert mode in table
    assert "bytes_transferred" in table and "corrections" in table
    assert "cost_usd" in table and "success" in table


def test_cold_import_stays_light_and_does_not_import_outbound_policy():
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    code = (
        "import sys; import pedacito.hybrid_routing; "
        "assert 'numpy' not in sys.modules; "
        "assert 'model2vec' not in sys.modules; "
        "assert 'pedacito.outbound_policy' not in sys.modules"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=root,
                          capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
