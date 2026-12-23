"""WP-9613 Repair 1 adversarial regressions for the six review blockers."""
from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import billing, campaign_cockpit, hybrid_routing as rescue
from pedacito.campaign_gates import ProfilePolicyEnforcer
from pedacito.config.loader import load
from pedacito.llm import LLMClient
from pedacito.outbound_policy import (
    Destination,
    OutboundRequest,
    evaluate_policy,
    make_segment,
)
from pedacito.local_server import LocalHTTPServer

FILE_CANARY = "CANARY-FILE-9613-r1"
LOG_CANARY = "CANARY-LOG-9613-r1"
BLOCK_CANARY = "CANARY-BLOCK-9613-r1"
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
        status = int(getattr(self.server, "status_code", 200))
        body_obj = getattr(self.server, "body", None) or {
            "advice": "local patch suggestion",
            "cost_usd": 0.01,
            "usage": {"prompt_tokens": 12, "completion_tokens": 4},
            "choices": [{"message": {"content": "local fix"},
                         "finish_reason": "stop"}],
        }
        body = json.dumps(body_obj).encode("utf-8")
        self.send_response(status)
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
        self.httpd.status_code = 200
        self.httpd.body = None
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

    def setTimeout(self, seconds: float):
        self.httpd.timeout = seconds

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
    consent: bool = True, revoked: bool = False, consent_provider: str = "",
    provider: str = "provider-a", base_url: str | None = None,
    model: str = "model-a",
    allowed_providers=("provider-a",),
    allowed_endpoints=None,
    categories=("file_content", "logs", "history"),
    rescue_max_cost: float = 0.05,
    max_cost: float = 1.0,
    prices: bool = True,
    max_tokens_answer: int = 512,
    local_only: bool = False, offline: bool = False,
) -> Path:
    path = tmp_path / name
    prof_base = base_url or f"{origin}/v1"
    lines = [
        f"hybrid_consent = {'true' if consent else 'false'}",
        f"hybrid_consent_revoked = {'true' if revoked else 'false'}",
        f'hybrid_consent_provider = "{consent_provider}"',
        'hybrid_rescue_policy = "balanced"',
        "hybrid_rescue_allowed_providers = [" +
        ", ".join(f'"{p}"' for p in allowed_providers) + "]",
        "hybrid_rescue_allowed_endpoints = [" +
        ", ".join(f'"{e}"' for e in (
            allowed_endpoints if allowed_endpoints is not None else (origin,))
        ) + "]",
        "hybrid_rescue_allowed_categories = [" +
        ", ".join(f'"{c}"' for c in categories) + "]",
        f"hybrid_rescue_max_cost_usd = {rescue_max_cost}",
        f"local_only = {'true' if local_only else 'false'}",
        f"offline = {'true' if offline else 'false'}",
        f"max_cost = {max_cost}",
        "strict_cost_budget = true",
        f"max_tokens_answer = {max_tokens_answer}",
        f'provider = "{provider}"',
        f'base_url = "{prof_base}"',
        f'model = "{model}"',
    ]
    if prices:
        lines.extend([
            "price_input_per_mtok = 1.0",
            "price_output_per_mtok = 2.0",
        ])
    lines.extend([
        "[profiles.mock]",
        f'base_url = "{prof_base}"',
        f'model = "{model}"',
        f'provider = "{provider}"',
    ])
    if prices:
        lines.extend([
            "price_input_per_mtok = 1.0",
            "price_output_per_mtok = 2.0",
        ])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _load_cfg(path: Path, root: Path):
    return load(root=root, explicit=str(path), profile="mock",
                require_hardware=False, warn_budgets=False)


def _dest(server: _Server, *, provider: str = "provider-a",
          model: str = "model-a", local: bool = False) -> dict:
    return {
        "provider": provider,
        "endpoint": server.endpoint,
        "upstream": "upstream-a",
        "transport": "compatibility",
        "model": model,
        "local": local,
    }


def _segments(*, with_logs: bool = True, path_text: str | None = None):
    segs = [{
        "id": "file:src/app.py", "kind": "file_content",
        "path": "src/app.py",
        "text": path_text or f"VALUE = '{FILE_CANARY}'\n",
    }]
    if with_logs:
        segs.append({
            "id": "log:logs/run.log", "kind": "logs", "path": "logs/run.log",
            "text": f"run failed with {LOG_CANARY}",
        })
    return segs


def _params(server: _Server, *, segments=None, files=None, **extra):
    out = {
        "blocker": {
            "reason": "local verifier fails after 2 retries",
            "local_model": "local-7b",
            "evidence": "unit check failed at src/app.py:2",
            "attempts": 2,
        },
        "destination": _dest(server),
        "segments": segments if segments is not None else _segments(),
        "max_cost_usd": 0.05,
        "project": "demo",
    }
    if files is not None:
        out["files"] = files
        out.pop("segments", None)
    out.update(extra)
    return out


def _state_json(root: Path) -> dict:
    return json.loads((root / ".pedacito" / "rescue" /
                       "state.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# Blocker 1: disclosure via files/extra + narrow / auto-narrow
# --------------------------------------------------------------------------- #

def test_auto_narrow_strips_files_extra_and_never_leaks_or_overrides(
        tmp_path, server):
    cfg = _load_cfg(_write_cfg(
        tmp_path, server.origin, categories=("file_content",)), tmp_path)
    files = _segments()
    extra = {
        "messages": [{"role": "user", "content": "CALLER-OVERRIDE"}],
        "files": [
            {"path": "src/app.py", "text": files[0]["text"]},
            {"path": "logs/run.log", "text": files[1]["text"]},
        ],
    }
    params = _params(server, files=files, extra=extra)
    out = rescue.rescue_workflow_action(cfg, tmp_path, "preview", params)
    preview = out["preview"]
    payload = preview["canonical_payload_json"]
    assert FILE_CANARY in payload
    assert LOG_CANARY not in payload
    assert "CALLER-OVERRIDE" not in payload
    assert "log:logs/run.log" in preview["dropped_segment_ids"]
    assert LOG_CANARY not in json.dumps(preview)
    state_text = (tmp_path / ".pedacito" / "rescue" /
                  "state.json").read_text(encoding="utf-8")
    assert LOG_CANARY not in state_text
    assert "CALLER-OVERRIDE" not in state_text
    # Blocked-category canary in an unrelated extra field is denied outright.
    bad_extra = dict(extra)
    bad_extra["leak"] = files[1]["text"]
    with pytest.raises(rescue.RescueDenied):
        rescue.rescue_workflow_action(cfg, tmp_path, "preview", _params(
            server, files=files, extra=bad_extra))
    assert server.captures == []


def test_explicit_narrow_strips_extra_files_and_narrowed_state_record(
        tmp_path, server):
    cfg = _load_cfg(_write_cfg(tmp_path, server.origin), tmp_path)
    files = _segments()
    extra = {
        "messages": [{"role": "user", "content": "CALLER-OVERRIDE"}],
        "files": [
            {"path": "src/app.py", "text": files[0]["text"]},
            {"path": "logs/run.log", "text": files[1]["text"]},
        ],
    }
    full = rescue.rescue_workflow_action(
        cfg, tmp_path, "preview",
        _params(server, files=files, extra=extra))
    full_p = full["preview"]
    assert FILE_CANARY in full_p["canonical_payload_json"]
    assert LOG_CANARY in full_p["canonical_payload_json"]
    assert "CALLER-OVERRIDE" not in full_p["canonical_payload_json"]
    narrowed = rescue.rescue_workflow_action(
        cfg, tmp_path, "narrow",
        {"preview_id": full_p["preview_id"],
         "keep_segment_ids": ["file:src/app.py"]})["preview"]
    payload = narrowed["canonical_payload_json"]
    assert FILE_CANARY in payload and LOG_CANARY not in payload
    assert "CALLER-OVERRIDE" not in payload
    assert LOG_CANARY not in json.dumps(narrowed)
    state = _state_json(tmp_path)
    narrow_rec = next(p for p in state["previews"]
                      if p["preview_id"] == narrowed["preview_id"])
    assert LOG_CANARY not in json.dumps(narrow_rec)
    assert "CALLER-OVERRIDE" not in json.dumps(narrow_rec)
    assert server.captures == []


# --------------------------------------------------------------------------- #
# Blocker 2: lost-update / replay across sessions and restarts
# --------------------------------------------------------------------------- #

def _make_session_preview(session, server, *, with_logs=False):
    return session.preview(
        rescue.RescueBlocker(reason="blocked", local_model="local-7b",
                             evidence="unit check failed", attempts=2),
        destination=rescue._coerce_destination(_dest(server)),
        segments=rescue._coerce_segments(
            _segments(with_logs=with_logs), project="demo"),
        max_cost_usd=0.05, project="demo")


@pytest.mark.parametrize("mutator", [
    "preview", "narrow", "decline", "try_another_local", "revoke"])
def test_stale_session_mutations_cannot_reset_consumed_nonce(
        tmp_path, server, mutator):
    cfg = _load_cfg(_write_cfg(tmp_path, server.origin), tmp_path)
    sess_a = rescue.rescue_session_from_cfg(cfg, tmp_path)
    pv1 = _make_session_preview(sess_a, server)
    pv2 = _make_session_preview(sess_a, server, with_logs=True)
    consent = sess_a.authorize(pv1, nonce="once-lost")
    # Session B loads state before the nonce is consumed (stale in memory).
    sess_b = rescue.rescue_session_from_cfg(cfg, tmp_path)
    outcome = sess_a.dispatch(consent)
    assert outcome.status == "consulted"
    assert len(server.captures) == 1

    if mutator == "preview":
        _make_session_preview(sess_b, server)
    elif mutator == "narrow":
        sess_b.narrow(pv2.preview_id, keep_segment_ids=["file:src/app.py"])
    elif mutator == "decline":
        sess_b.decline(pv2.preview_id)
    elif mutator == "try_another_local":
        local_dest = Destination(
            provider="local", endpoint="http://127.0.0.1:11434/v1",
            transport="compatibility", model="local-14b", local=True)
        res = sess_b.try_another_local(
            "local-14b", destination=local_dest,
            runner=lambda model, dest: {"success": True, "output": "local"},
            preview=pv2.preview_id)
        assert res.success is True
    elif mutator == "revoke":
        assert sess_b.revoke("once-lost") is True

    state = _state_json(tmp_path)
    stored = next(c for c in state["consents"] if c["nonce"] == "once-lost")
    assert stored["used"] is True
    assert stored["uses"] == 1
    fresh = rescue.rescue_session_from_cfg(cfg, tmp_path)
    with pytest.raises(rescue.RescueConsentError) as replay:
        fresh.dispatch("once-lost")
    assert "consent_replayed" in replay.value.reasons or \
        "consent_revoked" in replay.value.reasons
    assert len(server.captures) == 1


def test_lock_failure_refuses_dispatch_before_transport(tmp_path, server, monkeypatch):
    cfg = _load_cfg(_write_cfg(tmp_path, server.origin), tmp_path)
    session = rescue.rescue_session_from_cfg(cfg, tmp_path)
    session.authorize(_make_session_preview(session, server), nonce="lock-failure")

    def refuse(*args):
        raise OSError("lock unavailable")

    with monkeypatch.context() as patch:
        patch.setattr("msvcrt.locking" if os.name == "nt" else "fcntl.flock", refuse)
        with pytest.raises(OSError, match="lock unavailable"):
            session.dispatch("lock-failure")
    assert not server.captures
    assert session.dispatch("lock-failure").status == "consulted"
    assert len(server.captures) == 1


def test_concurrent_sessions_dispatch_once_and_finish_preserves_updates(
        tmp_path, server):
    cfg = _load_cfg(_write_cfg(tmp_path, server.origin), tmp_path)
    sess_a = rescue.rescue_session_from_cfg(cfg, tmp_path)
    pv = _make_session_preview(sess_a, server)
    consent = sess_a.authorize(pv, nonce="concurrent-once")
    sess_b = rescue.rescue_session_from_cfg(cfg, tmp_path)
    # A stale-session preview during A's transport wait must survive A's
    # _finish_consultation state write, and the nonce stays consumed.
    interleaved = {}

    def transport(envelope):
        _make_session_preview(sess_b, server)
        interleaved["advice"] = "local patch suggestion"
        return {"advice": interleaved["advice"], "cost_usd": 0.01}

    sess_a.transport = transport
    outcome = sess_a.dispatch(consent)
    assert outcome.status == "consulted"
    assert len(server.captures) == 0
    state = _state_json(tmp_path)
    assert len(state["previews"]) >= 2
    assert len(state["advices"]) == 1

    # Fresh root pair for concurrent dispatch race.
    root2 = tmp_path / "race"
    root2.mkdir()
    cfg2 = _load_cfg(_write_cfg(root2, server.origin, name="c2.toml"), root2)
    s1 = rescue.rescue_session_from_cfg(cfg2, root2)
    pv_race = _make_session_preview(s1, server)
    s1.authorize(pv_race, nonce="race-once")
    s2 = rescue.rescue_session_from_cfg(cfg2, root2)
    barrier = threading.Barrier(2)

    def _run(session):
        barrier.wait(timeout=5)
        try:
            return session.dispatch("race-once").status, None
        except Exception as exc:  # noqa: BLE001
            return None, exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_run, (s1, s2)))
    statuses = [r[0] for r in results if r[0] is not None]
    errors = [r[1] for r in results if r[1] is not None]
    assert statuses == ["consulted"]
    assert len(errors) == 1 and isinstance(errors[0], rescue.RescueConsentError)
    assert len(server.captures) == 1
    state2 = _state_json(root2)
    stored = next(c for c in state2["consents"] if c["nonce"] == "race-once")
    assert stored["used"] is True and stored["uses"] == 1
    fresh = rescue.rescue_session_from_cfg(cfg2, root2)
    with pytest.raises(rescue.RescueConsentError):
        fresh.dispatch("race-once")
    assert len(server.captures) == 1


def test_finish_consultation_reloads_before_saving_advice(tmp_path, server):
    cfg = _load_cfg(_write_cfg(tmp_path, server.origin), tmp_path)
    sess = rescue.rescue_session_from_cfg(cfg, tmp_path)
    pv = _make_session_preview(sess, server)
    sess.authorize(pv, nonce="finish-once")
    other = rescue.rescue_session_from_cfg(cfg, tmp_path)
    seen = {}

    def transport(envelope):
        # Interleave a state mutation from another session while bytes are
        # in flight; _finish_consultation must reload, not overwrite it.
        other_pv = _make_session_preview(other, server)
        seen["other_preview"] = other_pv.preview_id
        return {"advice": "ok", "cost_usd": 0.01}

    sess.transport = transport
    outcome = sess.dispatch("finish-once")
    assert outcome.status == "consulted"
    state = _state_json(tmp_path)
    ids = {p["preview_id"] for p in state["previews"]}
    assert seen["other_preview"] in ids
    stored = next(c for c in state["consents"] if c["nonce"] == "finish-once")
    assert stored["used"] is True
    assert len(state["advices"]) == 1


# --------------------------------------------------------------------------- #
# Blocker 3: destination billing / max_tokens / ambiguous liability
# --------------------------------------------------------------------------- #

def test_local_first_to_hosted_is_priced_metered_and_denied_zero_captures(
        tmp_path, server):
    local_cfg = _load_cfg(_write_cfg(
        tmp_path, server.origin, name="local.toml",
        provider="local", base_url="http://127.0.0.1:11434/v1",
        model="local-7b", prices=False, max_cost=0.001,
        allowed_providers=("provider-a",)), tmp_path)
    cases = [
        _params(server, destination=_dest(
            server, model="unknown-hosted-model-xyz")),
        _params(server, max_cost_usd=0.00001),
        _params(server, segments=[{
            "id": "file:big", "kind": "file_content", "path": "big.py",
            "text": "x" * 20_000,
        }], max_cost_usd=0.00001),
    ]
    for params in cases:
        with pytest.raises(rescue.RescueDenied):
            rescue.rescue_workflow_action(
                local_cfg, tmp_path, "preview", params)
    assert server.captures == []

    # Priced hosted config: tiny cap and 20KB prompt exceed the proven bound.
    hosted_cfg = _load_cfg(_write_cfg(
        tmp_path, server.origin, name="hosted.toml",
        max_cost=0.00050, rescue_max_cost=0.05), tmp_path)
    with pytest.raises(rescue.RescueDenied):
        rescue.rescue_workflow_action(
            hosted_cfg, tmp_path, "preview",
            _params(server, max_cost_usd=0.00001))
    with pytest.raises(rescue.RescueDenied):
        rescue.rescue_workflow_action(
            hosted_cfg, tmp_path, "preview",
            _params(server, segments=[{
                "id": "file:big", "kind": "file_content",
                "path": "big.py", "text": "x" * 20_000,
            }], max_cost_usd=0.00050))
    assert server.captures == []


def test_effective_max_tokens_on_wire_matches_quote_and_headroom(tmp_path,
                                                                 server):
    cfg = _load_cfg(_write_cfg(
        tmp_path, server.origin, max_tokens_answer=128), tmp_path)
    out = rescue.rescue_workflow_action(
        cfg, tmp_path, "preview", _params(server, segments=_segments(
            with_logs=False)))
    pv = out["preview"]
    assert json.loads(pv["canonical_payload_json"])["max_tokens"] == 128
    assert pv["billing_quote"]["max_output_tokens"] == 128
    consent = rescue.rescue_workflow_action(
        cfg, tmp_path, "authorize",
        {"preview_id": pv["preview_id"], "nonce": "wire-once"})
    assert consent["consent"]["nonce"] == "wire-once"
    dispatched = rescue.rescue_workflow_action(
        cfg, tmp_path, "dispatch", {"nonce": "wire-once"})
    assert dispatched["outcome"]["status"] == "consulted"
    assert len(server.captures) == 1
    wire = json.loads(server.captures[0]["raw"].decode("utf-8"))
    assert wire["max_tokens"] == 128

    # Ledger headroom denies before any wire bytes.
    root2 = tmp_path / "headroom"
    root2.mkdir()
    cfg2 = _load_cfg(_write_cfg(root2, server.origin, name="h.toml"), root2)
    ledger = billing.create_task_ledger(
        "headroom-r1", max_cost_usd=0.0005, strict=True,
        workspace_root=root2)
    sess = rescue.rescue_session_from_cfg(
        cfg2, root2, billing_ledger=ledger)
    pv2 = _make_session_preview(sess, server)
    c2 = sess.authorize(pv2, nonce="headroom-once")
    before = len(server.captures)
    with pytest.raises(rescue.RescueDenied):
        sess.dispatch(c2)
    assert len(server.captures) == before == 1


def test_5xx_and_settlement_exception_retain_ambiguous_liability(
        tmp_path, server, monkeypatch):
    cfg = _load_cfg(_write_cfg(tmp_path, server.origin), tmp_path)
    server.httpd.status_code = 500
    server.httpd.body = {"error": "upstream 500"}
    out = rescue.rescue_workflow_action(
        cfg, tmp_path, "preview", _params(
            server, segments=_segments(with_logs=False)))
    rescue.rescue_workflow_action(
        cfg, tmp_path, "authorize",
        {"preview_id": out["preview"]["preview_id"], "nonce": "fivexx"})
    result = rescue.rescue_workflow_action(
        cfg, tmp_path, "dispatch", {"nonce": "fivexx"})
    assert result["outcome"]["status"] == "consultation_failed"
    assert len(server.captures) == 1
    ledger_path = (tmp_path / ".pedacito" / "rescue" /
                   "billing_ledger.json")
    ledger_data = json.loads(ledger_path.read_text(encoding="utf-8"))
    entries = ledger_data["entries"]
    assert any(e.get("status") == "ambiguous_retained" and
               float(e.get("retained_liability_usd") or 0.0) > 0
               for e in entries)
    assert not any(e.get("status") == "released_unbilled" for e in entries)

    # Settlement exception after a 200 response also retains liability.
    root2 = tmp_path / "settle"
    root2.mkdir()
    cfg2 = _load_cfg(_write_cfg(root2, server.origin, name="s.toml"), root2)
    server.httpd.status_code = 200
    server.httpd.body = {"advice": "ok", "cost_usd": 0.01}
    led_path = root2 / ".pedacito" / "rescue" / "billing_ledger.json"
    ledger = billing.create_task_ledger(
        "settle-r1", max_cost_usd=2.0, strict=True,
        workspace_root=root2, ledger_path=led_path)
    sess = rescue.rescue_session_from_cfg(
        cfg2, root2, billing_ledger=ledger)
    pv = _make_session_preview(sess, server)
    sess.authorize(pv, nonce="settle-once")

    def _boom(*args, **kwargs):
        raise RuntimeError("settlement failure")

    monkeypatch.setattr(ledger, "settle", _boom, raising=False)
    outcome = sess.dispatch("settle-once")
    assert outcome.status == "consulted"
    data = json.loads(led_path.read_text(encoding="utf-8"))
    assert any(e.get("status") == "ambiguous_retained"
               for e in data["entries"])
    assert not any(e.get("status") == "released_unbilled"
                   for e in data["entries"])


# --------------------------------------------------------------------------- #
# Blocker 4: WP-9618 consent revocation / provider constraint enforcement
# --------------------------------------------------------------------------- #

def test_revocation_local_only_offline_and_provider_constraint_zero_egress(
        tmp_path, server):
    cfg = _load_cfg(_write_cfg(tmp_path, server.origin), tmp_path)
    sess = rescue.rescue_session_from_cfg(cfg, tmp_path)
    pv = _make_session_preview(sess, server)
    consent = sess.authorize(pv, nonce="revoke-once")
    cfg.hybrid_consent_revoked = True
    policy = rescue.outbound_policy_from_cfg(cfg)
    assert policy.local_only is True
    with pytest.raises(rescue.RescueDenied) as revoked:
        sess.dispatch(consent)
    assert any("consent_revoked" in r or "revoked" in r
               for r in revoked.value.reasons)
    with pytest.raises(rescue.RescueDenied):
        rescue.rescue_workflow_action(
            cfg, tmp_path, "preview",
            _params(server, segments=_segments(with_logs=False)))
    client = LLMClient(cfg)
    with pytest.raises(rescue.RescueDenied):
        client.rescue_action("preview", _params(
            server, segments=_segments(with_logs=False)), root=tmp_path)
    with pytest.raises(rescue.RescueDenied):
        client.scoped_rescue_session(root=tmp_path)
    with pytest.raises(rescue.RescueDenied):
        ProfilePolicyEnforcer(cfg).scoped_rescue_context(tmp_path)
    assert server.captures == []

    # local_only / offline configs fail closed and zero egress.
    for kw in ({"local_only": True}, {"offline": True}):
        c = _load_cfg(_write_cfg(
            tmp_path, server.origin,
            name=f"c-{list(kw)[0]}.toml", **kw), tmp_path)
        for key, value in kw.items():
            setattr(c, key, value)
        assert rescue.outbound_policy_from_cfg(c).local_only is True
        with pytest.raises(rescue.RescueDenied):
            rescue.rescue_workflow_action(
                c, tmp_path, "preview",
                _params(server, segments=_segments(with_logs=False)))
    assert server.captures == []

    # Provider constraint is a restriction, never an addition.
    prov_cfg = _load_cfg(_write_cfg(
        tmp_path, server.origin, name="prov.toml",
        consent_provider="provider-a",
        allowed_providers=("provider-a", "provider-b")), tmp_path)
    rule = rescue.outbound_policy_from_cfg(prov_cfg).rules[0]
    assert rule.providers == ("provider-a",)
    bad = _params(server, destination=_dest(
        server, provider="provider-b", model="model-b"),
        segments=_segments(with_logs=False))
    with pytest.raises(rescue.RescueDenied):
        rescue.rescue_workflow_action(
            prov_cfg, tmp_path, "preview", bad)
    assert server.captures == []

    # Runtime provider mismatch after authorization denies dispatch.
    cfg2 = _load_cfg(_write_cfg(tmp_path, server.origin, name="p2.toml"),
                     tmp_path)
    sess2 = rescue.rescue_session_from_cfg(cfg2, tmp_path)
    pv2 = _make_session_preview(sess2, server)
    sess2.authorize(pv2, nonce="prov-shift")
    cfg2.hybrid_consent_provider = "provider-b"
    with pytest.raises(rescue.RescueDenied):
        sess2.dispatch("prov-shift")
    assert server.captures == []


def test_outbound_policy_no_wildcard_fallback_empty_or_mismatch(server):
    base = SimpleNamespace(
        hybrid_consent=True, local_only=False, offline=False,
        hybrid_consent_revoked=False,
        hybrid_rescue_allowed_providers=(),
        hybrid_consent_provider="",
        hybrid_rescue_allowed_endpoints=(),
        profiles={}, base_url="", provider="",
        hybrid_rescue_allowed_categories=("file_content",),
        hybrid_rescue_max_sensitivity="internal",
    )
    policy = rescue.outbound_policy_from_cfg(base)
    rule = policy.rules[0]
    assert rule.providers != ("*",) and "*" not in rule.providers
    assert rule.endpoints != ("*",) and "*" not in rule.endpoints
    assert policy.local_only is True
    req = OutboundRequest(
        destination=Destination(
            provider="any", endpoint="https://evil.example/v1",
            transport="compatibility", model="x", local=False),
        purpose="inference", channel="hybrid", project="demo",
        segments=(make_segment("s", "file_content", "hello", project="demo"),))
    assert evaluate_policy(policy, req).allowed is False

    mismatch = SimpleNamespace(**vars(base))
    mismatch.hybrid_rescue_allowed_providers = ("provider-b",)
    mismatch.hybrid_consent_provider = "provider-a"
    mismatch.hybrid_rescue_allowed_endpoints = (server.origin,)
    policy2 = rescue.outbound_policy_from_cfg(mismatch)
    rule2 = policy2.rules[0]
    assert "*" not in rule2.providers and "*" not in rule2.endpoints
    assert policy2.local_only is True

    wild = SimpleNamespace(**vars(base))
    wild.hybrid_rescue_allowed_providers = ("*",)
    wild.hybrid_rescue_allowed_endpoints = ("*",)
    policy3 = rescue.outbound_policy_from_cfg(wild)
    rule3 = policy3.rules[0]
    assert "*" not in rule3.providers and "*" not in rule3.endpoints
    assert policy3.local_only is True
    assert evaluate_policy(policy3, req).allowed is False


# --------------------------------------------------------------------------- #
# Blocker 6: path traversal and workspace containment
# --------------------------------------------------------------------------- #

def test_path_traversal_apply_state_files_and_clean_errors(tmp_path, server):
    root = tmp_path / "ws"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_text(f"OUTSIDE {BLOCK_CANARY}\n", encoding="utf-8")
    (root / "linkdir").symlink_to(outside, target_is_directory=True)
    (root / "link.txt").symlink_to(outside_file)
    cfg = _load_cfg(_write_cfg(root, server.origin), root)

    for bad_files in (
        ["../outside/secret.txt"],
        [str(outside_file)],
        ["link.txt"],
    ):
        with pytest.raises(rescue.RescueError):
            rescue.rescue_workflow_action(
                cfg, root, "preview",
                _params(server, files=bad_files))
    with pytest.raises(rescue.RescueError):
        rescue.rescue_workflow_action(
            cfg, root, "preview",
            _params(server, segments=_segments(with_logs=False),
                    snapshot_paths=["../outside/secret.txt"]))
    assert server.captures == []
    assert BLOCK_CANARY not in (
        root / ".pedacito" / "rescue" / "state.json").read_text(
            encoding="utf-8") if (
        root / ".pedacito" / "rescue" / "state.json").exists() else True

    # Caller state_path cannot switch durable state outside .pedacito/rescue.
    evil_state = tmp_path / "evil_state.json"
    out = rescue.rescue_workflow_action(
        cfg, root, "preview",
        _params(server, segments=_segments(with_logs=False),
                state_path=str(evil_state)))
    assert out["preview"]["preview_id"]
    assert not evil_state.exists()
    assert (root / ".pedacito" / "rescue" / "state.json").exists()
    with pytest.raises(rescue.RescueDenied):
        rescue.rescue_session_from_cfg(
            cfg, root, state_path="../evil.json")
    cfg.hybrid_rescue_state_path = str(tmp_path / "cfg_evil_state.json")
    rescue.rescue_workflow_action(
        cfg, root, "preview",
        _params(server, segments=_segments(with_logs=False)))
    assert not (tmp_path / "cfg_evil_state.json").exists()

    # Missing snapshot file is a clean 4xx cockpit error, not FileNotFound.
    with pytest.raises(campaign_cockpit.CockpitError) as missing:
        campaign_cockpit.rescue_action(
            root, cfg, "preview",
            _params(server, segments=_segments(with_logs=False),
                    snapshot_paths=["does-not-exist.py"]))
    assert 400 <= missing.value.status < 500

    # Authorize/dispatch then attempt outside writes via apply_path.
    preview_id = out["preview"]["preview_id"]
    rescue.rescue_workflow_action(
        cfg, root, "authorize",
        {"preview_id": preview_id, "nonce": "path-once"})
    dispatched = rescue.rescue_workflow_action(
        cfg, root, "dispatch", {"nonce": "path-once"})
    assert dispatched["outcome"]["status"] == "consulted"
    before = len(server.captures)
    for bad_apply in (
        "../outside/apply.txt",
        str(outside / "abs_apply.txt"),
        "linkdir/escape.txt",
        "link.txt",
    ):
        with pytest.raises(campaign_cockpit.CockpitError) as denied:
            campaign_cockpit.rescue_action(
                root, cfg, "apply",
                {"consultation_id": dispatched["consultation_id"],
                 "apply_path": bad_apply, "verify_command": "true"})
        assert denied.value.status == 403
    assert not (outside / "apply.txt").exists()
    assert not (outside / "abs_apply.txt").exists()
    assert not (outside / "escape.txt").exists()
    assert len(server.captures) == before

    # Corrupt payload_b64 yields RescueConsentError, not binascii.Error.
    state_path = root / ".pedacito" / "rescue" / "state.json"
    raw = json.loads(state_path.read_text(encoding="utf-8"))
    raw["previews"][0]["payload_b64"] = "!!!not-valid-base64!!!"
    state_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(rescue.RescueConsentError) as corrupt:
        rescue.rescue_session_from_cfg(cfg, root)
    assert "rescue_state_corrupt" in corrupt.value.reasons


def test_files_path_list_revision_binding_and_private_redacted_state(
        tmp_path, server):
    root = tmp_path / "ws2"
    root.mkdir()
    source = root / "src" / "app.py"
    source.parent.mkdir(parents=True)
    source.write_text(f"VALUE = '{FILE_CANARY}'\n", encoding="utf-8")
    cfg = _load_cfg(_write_cfg(root, server.origin), root)
    params = _params(server, files=["src/app.py"])
    params["blocker"]["evidence"] = f"leaked {SECRET_CANARY}"
    out = rescue.rescue_workflow_action(cfg, root, "preview", params)
    preview = out["preview"]
    assert preview["file_hashes"]
    assert SECRET_CANARY not in json.dumps(out)
    state_path = root / ".pedacito" / "rescue" / "state.json"
    state_text = state_path.read_text(encoding="utf-8")
    assert SECRET_CANARY not in state_text
    assert "[REDACTED]" in state_text
    rescue.rescue_workflow_action(
        cfg, root, "authorize",
        {"preview_id": preview["preview_id"], "nonce": "files-list-once"})
    source.write_text(f"VALUE = '{FILE_CANARY}'\n# changed\n",
                      encoding="utf-8")
    with pytest.raises(rescue.RescueConsentError) as changed:
        rescue.rescue_workflow_action(
            cfg, root, "dispatch", {"nonce": "files-list-once"})
    assert "files_changed" in changed.value.reasons
    assert server.captures == []
    if os.name != "nt":
        rescue_dir = root / ".pedacito" / "rescue"
        for lname in ("state.json.lock", "outbound_consent.json.lock",
                      "billing_ledger.json.lock"):
            assert (rescue_dir / lname).stat().st_mode & 0o777 == 0o600
        assert state_path.stat().st_mode & 0o777 == 0o600


def test_llmclient_rescue_action_forwards_billing_ledger(tmp_path, server):
    cfg = _load_cfg(_write_cfg(tmp_path, server.origin), tmp_path)
    cfg._root = str(tmp_path)
    ledger = billing.create_task_ledger(
        "client-headroom", max_cost_usd=0.0005, strict=True,
        workspace_root=tmp_path)
    cfg._billing_ledger = ledger
    client = LLMClient(cfg)
    params = _params(server, segments=_segments(with_logs=False))
    pv = client.rescue_action("preview", params, root=tmp_path)
    rescue.rescue_workflow_action(
        cfg, tmp_path, "authorize",
        {"preview_id": pv["preview"]["preview_id"], "nonce": "client-ledger"},
        billing_ledger=ledger)
    with pytest.raises(rescue.RescueDenied) as refused:
        client.rescue_action("dispatch", {"nonce": "client-ledger"},
                             root=tmp_path)
    assert any("billing" in r or "max_cost" in r
               for r in refused.value.reasons)
    assert server.captures == []
