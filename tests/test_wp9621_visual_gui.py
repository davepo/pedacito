"""WP-9621 production GUI route auth, cached status and owner journeys."""
from __future__ import annotations

import uuid

import pytest

from pedacito import billing
from pedacito import session_cutover as sc
from pedacito.gui import core, server
from pedacito.gui.routes import sessions as routes
from pedacito.session_store import SessionStore
from tests.test_wp9621_visual_common import (
    POLICY, billing_bytes, cfg_for, forbid_model, project, stored_session,
)


def _state(root, cfg, sid):
    state = core.State("gui-" + uuid.uuid4().hex[:10], load_global_threads=False)
    state.root = root
    state.cfg = cfg
    state.threads[state.thread_id]["session_store_id"] = sid
    return state


def _call(method, sid, body=None, query=None):
    return routes._sessions_route(
        method, f"/api/sessions/{sid}/cutover", query or {}, body)


def _save(sid, *, action="save", expected=None, stage=None, policy=None):
    body = {"action": action, "policy": policy or POLICY}
    if expected is not None:
        body["expected_revision"] = expected
    if stage is not None:
        body["resulting_stage"] = stage
    code, payload = _call("POST", sid, body)
    assert code == 200 and payload["ok"] is True, payload
    code, payload = _call("POST", sid, {"action": "confirm"})
    assert code == 200 and payload["ok"] is True, payload
    return payload


def test_gui_start_mid_session_full_cycle_cancel_and_stale(tmp_path, monkeypatch):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root, mode="gui")
    state = _state(root, cfg, sid)
    monkeypatch.setattr(server, "STATE", state)
    forbid_model(monkeypatch)
    before = billing_bytes(root)
    code, payload = _call("GET", sid)
    assert code == 200 and payload["status"]["no_chain_enabled"] is True
    code, payload = _call("POST", sid, {"action": "preview", "policy": POLICY})
    assert code == 200 and payload["needs_confirmation"] is True
    assert payload["draft"]["expected_revision"] == 0
    assert payload["preview"]["inference_calls"] == 0
    assert billing_bytes(root) == before
    code, payload = _call("POST", sid, {"action": "cancel"})
    assert code == 200 and payload["state_changed"] is False
    assert billing_bytes(root) == before

    saved = _save(sid)
    assert saved["result"]["policy_revision"] == 1
    assert saved["status"]["active_route"] == "astra"
    edited = _save(sid, action="edit", expected=1, stage=1)
    assert edited["result"]["policy_revision"] == 2
    assert edited["result"]["active_route"] == "neon"

    code, payload = _call("POST", sid, {
        "action": "edit", "policy": POLICY, "expected_revision": 1,
        "resulting_stage": 0,
    })
    assert code == 200
    code, payload = _call("POST", sid, {"action": "confirm"})
    assert code == 409 and payload["code"] == "stale_decision"
    code, payload = _call("GET", sid, query={"refresh": ["1"]})
    assert payload["status"]["policy_revision"] == 2

    code, payload = _call("POST", sid, {
        "action": "disable", "expected_revision": 2,
    })
    assert code == 200 and payload["needs_confirmation"] is True
    code, payload = _call("POST", sid, {"action": "confirm"})
    assert code == 200 and payload["result"]["enabled"] is False
    assert payload["result"]["history_preserved"] is True
    assert payload["result"]["liability_preserved"] is True
    code, payload = _call("POST", sid, {"action": "resume"})
    assert code == 409 and "policy_disabled" in payload["reasons"]


@pytest.mark.parametrize("key,value,code", [
    ("delegated", "true", "delegated_not_owner"),
    ("read_only", "true", "read_only"),
    ("project_controlled", "true", "project_controlled_not_owner"),
    ("actor", "delegated", "owner_required"),
])
def test_gui_owner_only_fail_closed(tmp_path, monkeypatch, key, value, code):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root, mode="gui")
    state = _state(root, cfg, sid)
    monkeypatch.setattr(server, "STATE", state)
    forbid_model(monkeypatch)
    before = billing_bytes(root)
    status, payload = _call("GET", sid, query={key: [value]})
    assert status == 403 and payload["code"] == code
    status, payload = _call("POST", sid, {
        "action": "preview", "policy": POLICY, key: value,
    })
    assert status == 403 and payload["code"] == code
    assert billing_bytes(root) == before


def test_gui_foreign_session_and_tampered_ledger_ref_denied(tmp_path, monkeypatch):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root, "owner", "gui")
    other = stored_session(root, "foreign", "gui")
    state = _state(root, cfg, sid)
    monkeypatch.setattr(server, "STATE", state)
    forbid_model(monkeypatch)
    status, payload = _call("GET", other)
    assert status == 403 and payload["code"] == "owner_required"
    assert "session_not_owner" in payload["reasons"]
    status, payload = routes._sessions_cutover("../secret", {}, None, "GET")
    assert status == 400 and payload["code"] == "validation_failed"

    _save(sid)
    with SessionStore(root) as store:
        store.save_cutover_ref(sid, {"ledger_path": "/etc/passwd"})
    status, payload = _call("GET", sid, query={"refresh": ["1"]})
    assert status == 403
    assert payload["code"] == "owner_required"
    assert "ledger_ref_unauthorized" in payload["reasons"]
    assert "root:" not in str(payload)


def test_gui_cached_polling_refresh_zero_inference_and_bytes(tmp_path, monkeypatch):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root, mode="gui")
    state = _state(root, cfg, sid)
    monkeypatch.setattr(server, "STATE", state)
    monkeypatch.setattr(core, "USER_CONFIG", tmp_path / "user-config.toml")
    forbid_model(monkeypatch)
    _save(sid)
    before = billing_bytes(root)
    calls = 0
    real = sc.get_status

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(sc, "get_status", counting)
    calls = 0
    code, first = _call("GET", sid, query={"refresh": ["1"]})
    code2, second = _call("GET", sid)
    assert code == code2 == 200
    assert first["status"]["cached"] is False
    assert second["status"]["cached"] is True
    assert calls == 1
    state.status(lite=True)  # legacy poll does not reproject cutover state
    assert calls == 1
    code, third = _call("GET", sid, query={"refresh": ["1"]})
    assert code == 200 and third["status"]["cached"] is False
    assert calls == 2
    assert billing_bytes(root) == before


def test_gui_pause_reason_and_resume(tmp_path, monkeypatch):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root, mode="gui")
    state = _state(root, cfg, sid)
    monkeypatch.setattr(server, "STATE", state)
    forbid_model(monkeypatch)
    _save(sid)
    with SessionStore(root, read_only=True) as store:
        ref = store.load_cutover_ref(sid)
    ledger = billing.BillingLedger(ref["ledger_path"])
    result = sc.record_pause(ledger, {
        "reason_code": "credential_missing",
        "blocking_reasons": ["credential_missing"],
        "resumable": True,
        "message": "Restore the destination credential before resume.",
    }, expected_policy_revision=1)
    assert result["ok"] is True
    code, payload = _call("GET", sid, query={"refresh": ["1"]})
    assert code == 200
    pause = payload["status"]["pending_pause"]
    assert pause["reason_code"] == "credential_missing"
    assert pause["resumable"] is True
    code, payload = _call("POST", sid, {"action": "resume", "resume_stage": 0})
    assert code == 200
    assert payload["result"]["resumed"] is True
    assert payload["status"]["pending_pause"] is None


def test_gui_reconnect_same_session_and_fresh_session_no_inheritance(tmp_path, monkeypatch):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root, "owner", "gui")
    other = stored_session(root, "fresh", "gui")
    first = _state(root, cfg, sid)
    monkeypatch.setattr(server, "STATE", first)
    forbid_model(monkeypatch)
    _save(sid)
    reconnected = _state(root, cfg, sid)
    monkeypatch.setattr(server, "STATE", reconnected)
    code, payload = _call("GET", sid)
    assert code == 200 and payload["status"]["policy_revision"] == 1
    fresh = _state(root, cfg, other)
    monkeypatch.setattr(server, "STATE", fresh)
    code, payload = _call("GET", other)
    assert code == 200 and payload["status"]["no_chain_enabled"] is True


def test_legacy_session_list_and_unknown_routes_preserved(tmp_path, monkeypatch):
    root = project(tmp_path)
    cfg = cfg_for(root)
    sid = stored_session(root, mode="gui")
    state = _state(root, cfg, sid)
    monkeypatch.setattr(server, "STATE", state)
    forbid_model(monkeypatch)
    code, payload = routes._sessions_route("GET", "/api/sessions", {}, None)
    assert code == 200 and payload["ok"] is True
    assert sid in {row["session_id"] for row in payload["sessions"]}
    code, payload = routes._sessions_route(
        "POST", f"/api/sessions/{sid}/not-a-route", {}, {})
    assert code == 404 and payload["ok"] is False
