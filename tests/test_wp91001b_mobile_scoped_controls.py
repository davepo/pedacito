"""WP-91001 (Plan 03 / Slice 3C): mobile companion preset-based scoped
controls, revision/replay fencing, pre-confirmation payloads, host-lock
safety, instant revocation, CLI/TUI grant surfaces, 7-locale parity and the
four Plan-03 self-hosting audit regressions.

Covers:

* A. Preset grants — new pairings default to View Only; loopback-only
  ``POST /api/remote/grant-device``; preset labels/capability sets;
  hard-forbidden capabilities 403; fine-grained Advanced capabilities bounded
  by the preset and time-limited; device listing carries grant status.
* B. Forbidden-action refusal — View Only keeps the exact Plan 02 read-only
  403 details; pause_approve/followup_approve are refused 403 on
  unrestricted shell, credential/policy/settings routes and on the
  blanket-approval decisions; refused decisions never resolve a waiter.
* C. Pre-confirmation payload — ``/api/remote/status`` carries the exact
  request, target file/session, diff hunk, consequences, max new spend,
  revision, device grant id and a fresh nonce BEFORE any decision.
* D. Revision/replay fencing — stale revision 409, missing binding 400,
  wrong/revoked grant 403, valid allow_once decides the parked waiter and
  bumps the revision, consumed request id 409, replayed nonce 403.
* E. Phone/desktop race — two concurrent identically-bound decisions: exactly
  one wins, the waiter is decided once (no double apply).
* F. Host lock / disconnect safety — locked host 403s every mutation, status
  reports locked, unlock restores with a fresh revision; mobile.js has no
  offline approval queue, no persistent sensitive browser storage, a lock
  banner and disabled-control wiring; the Plan 02 static POST inventory is
  preserved.
* G. Instant revocation — revoked device / superseded grant die immediately.
* H. CLI/TUI — ``pdc remote grant DEVICE PRESET`` parser + handler and the
  TUI ``/remote`` status/revoke/grant wiring.
* I. 7-locale parity — every catalog valid, identical key sets, the new
  gui.mobile.preconfirm.* / gui.remote.grant.* / gui.perm.* / tui.remote.* /
  cli.remote.help.* families nonempty everywhere, and every key referenced by
  mobile.js / permission.js / dialogs.js resolves in EN.
* J. Self-hosting regressions — in-workspace "Allow for Session" write/shell
  families + sandboxed workspace shell, the static CLI-behavior gate no
  longer misfires on package modules / .js files, GUI allow_subagents wiring
  + real ``subagent_start`` through the engine path, and aborted-run
  assistant turns persisted with tokens/cost/stop_reason (no duplicates).
* K. Mini-dogfooding — static preconfirm/lock DOM contracts, a live Chromium
  mobile-viewport check (when Playwright is available) and zero ``.tmp_home``
  scratch leakage.
"""
from __future__ import annotations

import inspect
import json
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_gui import Client  # noqa: E402

from pedacito import domcheck  # noqa: E402
from pedacito import i18n  # noqa: E402
from pedacito import remote_server as rs  # noqa: E402
from pedacito.gui import core as gui_core  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
LOCALES = ROOT / "pedacito" / "locales"
UI_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed")


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def remote(tmp_path, monkeypatch):
    """A loopback RemoteHandler server (the WP-91001 companion host) plus a
    Client that can send bearer/CSRF headers. Mirrors the Plan 02 fixture."""
    import pedacito.config as config_mod

    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "cfg" / "config.toml")
    manager = rs.RemoteManager(token_ttl_s=3600)
    rs.install_routes(manager)
    handler = rs.RemoteHandler.make(manager)
    srv = LocalHTTPServer(("127.0.0.1", 0), handler)
    port = srv.server_address[1]
    manager.configure_network(host="127.0.0.1", port=port, scheme="http")
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    client = Client(port)
    client.manager = manager
    try:
        yield client, manager, srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


@pytest.fixture
def clean_gui_state():
    """Reset the process-global GUI permission state around a test so parked
    waiters and session/run grants never leak between tests."""
    state = gui_core.STATE
    saved_root = getattr(state, "root", None)

    def _clear():
        for attr in ("run_allow", "session_allow"):
            grp = getattr(state, attr, None)
            if isinstance(grp, set):
                grp.clear()

    _clear()
    yield state
    _clear()
    state.root = saved_root


def _pair(client, manager, name=None):
    code = manager.pairing.issue_code()
    body = {"code": code}
    if name:
        body["device_name"] = name
    status, _headers, payload = client.req("POST", "/api/remote/pair", body)
    assert status == 200, payload
    return json.loads(payload)


def _grant(client, device_id, preset, **extra):
    """Host loopback admin grant (no bearer needed from loopback)."""
    body = {"device_id": device_id, "preset": preset, **extra}
    status, _headers, payload = client.req(
        "POST", "/api/remote/grant-device", body)
    return status, json.loads(payload)


def _auth_headers(token, csrf=None):
    h = {"Authorization": "Bearer " + token}
    if csrf:
        h["X-Pedacito-CSRF"] = csrf
    return h


class _FakeHandler:
    """Minimal handler stand-in for :meth:`RemoteManager.guard`."""

    def __init__(self, path, ip="127.0.0.1", headers=None):
        self.path = path
        self.client_address = (ip, 5555)
        self.headers = headers or {}


def _wait_pending(state, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = getattr(state, "pending_permission", None)
        if pending and pending.get("id"):
            return pending
        time.sleep(0.02)
    return None


def _park_waiter(state, info, result=None):
    """Park a real GUI permission waiter in a worker thread. Returns
    ``(thread, result, pid)`` where ``pid`` is filled once the request parks.
    """
    result = result if result is not None else {}

    def worker():
        ok, detail = state.request_permission(dict(info))
        result.update(ok=ok, detail=detail)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    pending = _wait_pending(state)
    assert pending and pending.get("id"), "permission request never parked"
    return t, result, pending["id"]


class _GrantDevice:
    """One paired device with its grant fields resolved for convenience."""

    def __init__(self, issued, manager):
        self.issued = issued
        self.manager = manager
        self.device_id = issued["device_id"]
        self.token = issued["token"]
        self.csrf = issued["csrf"]

    @property
    def headers(self):
        return _auth_headers(self.token, self.csrf)

    def device(self):
        return self.manager.token_store.get_device(self.device_id)

    @property
    def grant_id(self):
        return str(self.device().get("grant_id") or "")

    def binding(self, request_id, decision_revision=None, nonce=None):
        rev = (decision_revision if decision_revision is not None
               else self.manager.current_revision())
        if nonce is None:
            nonce = self.manager.issue_nonce(request_id, revision=rev)
        return {"revision": rev, "request_id": request_id,
                "device_grant_id": self.grant_id, "nonce": nonce}


# ---------------------------------------------------------------------------
# A. preset grants: defaults, loopback admin, bounded capabilities, listing
# ---------------------------------------------------------------------------

def test_new_pairing_defaults_to_view_only_preset(remote):
    client, manager, _port = remote
    issued = _pair(client, manager, name="phone")
    assert issued["preset"] == rs.PRESET_VIEW_ONLY == "view_only"
    assert issued["preset_label"] == "View Only"
    assert issued["capabilities"] == []
    assert issued["read_only"] is True
    dev = manager.token_store.get_device(issued["device_id"])
    assert dev["preset"] == rs.PRESET_VIEW_ONLY
    assert dev["capabilities"] == []
    assert dev["read_only"] is True
    assert dev["explicit_grant"] is False
    # Every later pairing defaults the same way.
    second = _pair(client, manager)
    assert second["preset"] == rs.PRESET_VIEW_ONLY


def test_grant_preset_labels_and_capability_sets():
    presets = rs.GRANT_PRESETS
    assert set(presets) == {"view_only", "pause_approve",
                            "followup_approve"}
    assert presets["view_only"]["label"] == "View Only"
    assert presets["pause_approve"]["label"] == "Pause & Approve Diffs"
    assert presets["followup_approve"]["label"] == "Follow-up + Approve"
    assert presets["view_only"]["capabilities"] == []
    pause = presets["pause_approve"]["capabilities"]
    assert set(pause) == {"pause", "stop", "approve_diff", "reject_diff",
                          "approve_permission", "reject_permission"}
    follow = presets["followup_approve"]["capabilities"]
    assert set(follow) == set(pause) | {"followup_prompt"}
    # Preset aliases normalize to the canonical ids (CLI/TUI spellings).
    assert rs.normalize_grant_preset("view-only") == rs.PRESET_VIEW_ONLY
    assert rs.normalize_grant_preset("Pause & Approve Diffs") \
        == rs.PRESET_PAUSE_APPROVE
    assert rs.normalize_grant_preset("follow-up + approve") \
        == rs.PRESET_FOLLOWUP_APPROVE
    assert rs.normalize_grant_preset("nonsense") is None


def test_hard_forbidden_capability_set_is_zero_override():
    forbidden = rs.GRANT_HARD_FORBIDDEN
    for cap in ("blanket_approve", "credentials", "policy_edit",
                "budget_raise", "unrestricted_shell", "shell", "write_file",
                "git_commit", "git_push", "settings_write"):
        assert cap in forbidden, cap
    # No preset can ever grant a hard-forbidden capability.
    for spec in rs.GRANT_PRESETS.values():
        assert not (set(spec["capabilities"]) & forbidden)


def test_grant_device_endpoint_is_loopback_local_admin_only():
    manager = rs.RemoteManager()
    issued = manager.pairing.pair(manager.pairing.issue_code())
    assert issued is not None
    # A remote client can never manage grants, even with a valid token.
    remote = _FakeHandler("/api/remote/grant-device", ip="192.168.1.50",
                          headers=_auth_headers(issued["token"]))
    status, body = manager.guard(remote, "POST")
    assert status == 403 and "local machine" in body["detail"]
    # Loopback is host-local admin: no token required.
    local = _FakeHandler("/api/remote/grant-device")
    assert manager.guard(local, "POST") is None
    assert getattr(manager._local, "local_admin", False) is True


def test_grant_device_unknown_device_and_missing_fields(remote):
    client, manager, _port = remote
    issued = _pair(client, manager)
    status, body = _grant(client, "no-such-device", "pause_approve")
    assert status == 404 and body["ok"] is False
    status, body = _grant(client, "", "pause_approve")
    assert status == 400
    status, body = _grant(client, issued["device_id"], "")
    assert status == 400
    status, body = _grant(client, issued["device_id"], "admin_everything")
    assert status == 400 and "unknown preset" in body["detail"]


def test_grant_device_hard_forbidden_capability_403(remote):
    client, manager, _port = remote
    issued = _pair(client, manager)
    for cap in ("blanket_approve", "credentials", "policy_edit",
                "budget_raise", "unrestricted_shell", "shell", "write_file",
                "git_commit", "git_push", "settings_write"):
        status, body = _grant(client, issued["device_id"],
                              "followup_approve", capabilities=[cap])
        assert status == 403, (cap, status, body)
        assert body["ok"] is False and body.get("forbidden") is True
    # The device keeps its untouched View Only grant.
    dev = manager.token_store.get_device(issued["device_id"])
    assert dev["preset"] == rs.PRESET_VIEW_ONLY


def test_grant_device_out_of_preset_capability_403(remote):
    client, manager, _port = remote
    issued = _pair(client, manager)
    # followup_prompt belongs to followup_approve only.
    status, body = _grant(client, issued["device_id"], "pause_approve",
                          capabilities=["followup_prompt"])
    assert status == 403 and body.get("forbidden") is True
    # Unit level: set_grant refuses out-of-preset capabilities outright.
    with pytest.raises(ValueError):
        manager.token_store.set_grant(issued["device_id"],
                                      "pause_approve",
                                      capabilities=["followup_prompt"])


def test_fine_grained_capabilities_are_bounded_and_time_limited(remote):
    client, manager, _port = remote
    issued = _pair(client, manager)
    dev_id = issued["device_id"]
    before = time.time()
    status, body = _grant(client, dev_id, "pause_approve",
                          capabilities=["approve_permission", "reject_diff"],
                          ttl_s=600, project_id="/tmp/proj",
                          session_id="sess-9")
    assert status == 200 and body["ok"] is True
    assert set(body["capabilities"]) == {"approve_permission", "reject_diff"}
    assert body["preset"] == "pause_approve"
    assert body["project_id"] == "/tmp/proj"
    assert body["session_id"] == "sess-9"
    # Time-bounded: grant expiry ~= now + ttl and never past token expiry.
    exp = int(body["grant_expires_at"])
    assert before + 590 <= exp <= before + 610
    dev = manager.token_store.get_device(dev_id)
    assert dev["grant_expires_at"] <= int(dev["expires_at"])
    assert manager.token_store.grant_is_valid(dev) is True
    # A zero TTL grant is expired on arrival (fail closed).
    status, body = _grant(client, dev_id, "pause_approve", ttl_s=0)
    assert status == 200
    dev = manager.token_store.get_device(dev_id)
    assert manager.token_store.grant_is_valid(
        dev, time.time() + 10) is False


def test_device_listing_includes_grant_status_fields(remote):
    client, manager, _port = remote
    issued = _pair(client, manager, name="phone")
    status, body = _grant(client, issued["device_id"], "followup_approve")
    assert status == 200
    status, _headers, payload = client.req("GET", "/api/remote/devices")
    assert status == 200
    listing = json.loads(payload)
    dev = next(d for d in listing["devices"]
               if d["id"] == issued["device_id"])
    for field in ("preset", "preset_label", "grant_id", "grant_expires_at",
                  "capabilities", "project_id", "session_id"):
        assert field in dev, field
    assert dev["preset"] == "followup_approve"
    assert dev["preset_label"] == "Follow-up + Approve"
    assert dev["grant_id"] == body["grant_id"]
    assert "followup_prompt" in dev["capabilities"]
    assert dev["read_only"] is False and dev["active"] is True


def test_grant_bumps_revision_and_status_reflects_preset(remote):
    client, manager, _port = remote
    issued = _pair(client, manager)
    rev0 = manager.current_revision()
    status, body = _grant(client, issued["device_id"], "pause_approve")
    assert status == 200
    assert manager.current_revision() > rev0
    headers = _auth_headers(issued["token"], issued["csrf"])
    status, _headers, payload = client.req(
        "GET", "/api/remote/status", headers=headers)
    assert status == 200
    st = json.loads(payload)
    assert st["preset"] == "pause_approve"
    assert st["preset_label"] == "Pause & Approve Diffs"
    assert st["grant_id"] == body["grant_id"]
    assert st["capabilities"] == body["capabilities"]
    assert st["grant_expires_at"] == body["grant_expires_at"]
    assert st["revision"] == manager.current_revision()
    assert st["locked"] is False and st["host_locked"] is False


# ---------------------------------------------------------------------------
# B. forbidden-action refusal (View Only exact Plan 02 details preserved)
# ---------------------------------------------------------------------------

def test_view_only_device_still_403_readonly_on_all_mutations(remote):
    """Plan 02 ``test_viewonly_mutating_routes_all_403`` contract preserved:
    a View Only companion (the new-pairing default) gets the exact read-only
    403 on every mutation -- never leaked as 'forbidden'."""
    client, manager, _port = remote
    issued = _pair(client, manager)
    headers = _auth_headers(issued["token"], issued["csrf"])
    mutations = [
        ("POST", "/api/settings/theme", {"theme": "slate"}),
        ("POST", "/api/runner/exec", {"command": ["echo", "hi"]}),
        ("POST", "/api/git/commit", {"message": "nope"}),
        ("POST", "/api/project", {"path": "/tmp/whatever"}),
        ("POST", "/api/run", {"mode": "task", "text": "x"}),
        ("POST", "/api/stop", {}),
        ("PUT", "/api/settings", {}),
        ("PATCH", "/api/settings", {}),
        ("DELETE", "/api/settings", {}),
    ]
    for method, path, body in mutations:
        status, _headers, payload = client.req(method, path, body,
                                               headers=headers)
        assert status == 403, (method, path, status, payload)
        assert "read-only" in json.loads(payload)["detail"], (method, path)


def test_view_only_permission_refusal_preserves_plan02_detail(remote):
    client, manager, _port = remote
    issued = _pair(client, manager)
    headers = _auth_headers(issued["token"], issued["csrf"])
    status, _headers, payload = client.req(
        "POST", "/api/remote/permission",
        {"id": "req-x", "decision": "allow_once"}, headers=headers)
    assert status == 403
    assert "permission responses are disabled" in \
        json.loads(payload)["detail"]


def test_pause_approve_and_followup_hard_forbidden_routes_403(remote):
    client, manager, _port = remote
    for preset in (rs.PRESET_PAUSE_APPROVE, rs.PRESET_FOLLOWUP_APPROVE):
        issued = _pair(client, manager, name=preset)
        status, _body = _grant(client, issued["device_id"], preset)
        assert status == 200
        headers = _auth_headers(issued["token"], issued["csrf"])
        forbidden_routes = [
            ("POST", "/api/runner/exec", {"command": ["rm", "-rf", "/"]}),
            ("POST", "/api/settings/credentials", {}),
            ("POST", "/api/settings/policy", {}),
            ("POST", "/api/settings/set", {"max_cost": 999}),
        ]
        for method, path, body in forbidden_routes:
            status, _headers, payload = client.req(method, path, body,
                                                   headers=headers)
            assert status == 403, (preset, method, path, status, payload)
            assert json.loads(payload).get("forbidden") is True, \
                (preset, path)


def test_mobile_forbidden_decisions_403_and_waiter_untouched(remote,
                                                             clean_gui_state):
    """allow_always / allow_project / allow_session / allow_run / allow are
    unconditionally refused (403 forbidden) from any device grant, and a
    refused decision never resolves the parked waiter."""
    client, manager, _port = remote
    issued = _pair(client, manager)
    status, _body = _grant(client, issued["device_id"],
                           "followup_approve")
    assert status == 200
    dev = _GrantDevice(issued, manager)

    info = {
        "category": "shell",
        "action_summary": "Run command: `echo scoped`",
        "detail": "echo scoped",
        "key": "echo scoped",
    }
    t, result, pid = _park_waiter(gui_core.STATE, info)
    try:
        for decision in sorted(rs.FORBIDDEN_MOBILE_DECISIONS |
                               {"allow", "allow_always", "allow_project",
                                "allow_session", "allow_run"}):
            binding = dev.binding(pid)
            body = {"id": pid, "decision": decision, **binding}
            status, resp = manager.handle_permission(body)
            assert status == 403, (decision, status, resp)
            assert resp.get("forbidden") is True, (decision, resp)
        time.sleep(0.3)
        assert t.is_alive(), "a refused decision must not resolve the waiter"
        assert result == {}
        pending = _wait_pending(gui_core.STATE)
        assert pending and pending.get("id") == pid
    finally:
        gui_core.STATE.decide_permission(pid, "deny")
        t.join(5)


def test_followup_capability_gates_run_routes(remote):
    """pause_approve may pause/stop + decide; only followup_approve may send
    follow-up prompts (/api/run, /api/ask, /api/chat, /api/auto)."""
    client, manager, _port = remote
    # pause_approve: /api/run is refused (no followup_prompt capability).
    issued = _pair(client, manager, name="pauser")
    _grant(client, issued["device_id"], "pause_approve")
    headers = _auth_headers(issued["token"], issued["csrf"])
    rev = manager.current_revision()
    nonce = manager.issue_nonce("run-1", revision=rev)
    grant_id = manager.token_store.get_device(issued["device_id"])["grant_id"]
    body = {"mode": "task", "text": "hello", "revision": rev,
            "request_id": "run-1", "device_grant_id": grant_id,
            "nonce": nonce}
    status, _headers, payload = client.req("POST", "/api/run", body,
                                           headers=headers)
    assert status == 403, (status, payload)
    assert "not permitted by the device grant" in \
        json.loads(payload)["detail"]
    # /api/stop IS allowed for pause_approve (pause/stop capability).
    rev = manager.current_revision()
    nonce = manager.issue_nonce("stop-1", revision=rev)
    grant_id = manager.token_store.get_device(issued["device_id"])["grant_id"]
    body = {"revision": rev, "request_id": "stop-1",
            "device_grant_id": grant_id, "nonce": nonce, "force": False}
    status, _headers, payload = client.req("POST", "/api/stop", body,
                                           headers=headers)
    assert status == 200, (status, payload)


# ---------------------------------------------------------------------------
# C. pre-confirmation payload (exact request / target / diff / spend / binding)
# ---------------------------------------------------------------------------

_RICH_PERM_INFO = {
    "category": "mode_escalation",
    "action_summary": "write: `src/a.py`",
    "detail": "src/a.py",
    "key": "allow_write:write:src/a.py",
    "setting_key": "allow_write",
    "project_root": "",
    "target_path": "src/a.py",
    "diff_preview": "--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n"
                    "-old line\n+new line\n",
    "risk_level": "medium",
    "reason": "allow_write is off in the config",
}


def test_status_confirmation_payload_before_decision(remote, clean_gui_state,
                                                     tmp_path):
    client, manager, _port = remote
    info = dict(_RICH_PERM_INFO, project_root=str(tmp_path))
    issued = _pair(client, manager, name="phone")
    _grant(client, issued["device_id"], "pause_approve")
    dev = _GrantDevice(issued, manager)

    t, result, pid = _park_waiter(gui_core.STATE, info)
    try:
        headers = dev.headers
        status, _headers, payload = client.req(
            "GET", "/api/remote/status", headers=headers)
        assert status == 200
        st = json.loads(payload)
        conf = st.get("confirmation")
        assert isinstance(conf, dict), "no pre-confirmation payload"
        # The EXACT request, target file/session and diff hunk are shown.
        assert conf["request_id"] == pid
        assert conf["request"] == "write: `src/a.py`"
        assert conf["target_file"] == "src/a.py"
        assert conf["target_session"], "target session must be present"
        assert "@@ -1 +1 @@" in conf["diff_hunk"]
        assert "src/a.py" in conf["consequences"]
        # Max new spend + the full binding ride along BEFORE any decision.
        assert isinstance(conf["max_new_spend"], (int, float))
        assert conf["max_new_spend"] >= 0
        assert conf["revision"] == manager.current_revision()
        assert conf["device_grant_id"] == dev.grant_id
        assert conf["nonce"].startswith("nonce-")
        # The waiter is still parked: nothing was decided by reading status.
        assert t.is_alive() and result == {}
        pending = _wait_pending(gui_core.STATE)
        assert pending and pending.get("id") == pid
    finally:
        gui_core.STATE.decide_permission(pid, "deny")
        t.join(5)


def test_confirmation_binding_decides_parked_waiter(remote, clean_gui_state,
                                                    tmp_path):
    """The pre-confirmation binding is exactly what the decision POST needs:
    allow_once with (revision, request_id, device_grant_id, nonce) resolves
    the parked waiter."""
    client, manager, _port = remote
    info = dict(_RICH_PERM_INFO, project_root=str(tmp_path))
    issued = _pair(client, manager)
    _grant(client, issued["device_id"], "followup_approve")
    dev = _GrantDevice(issued, manager)
    t, result, pid = _park_waiter(gui_core.STATE, info)
    try:
        headers = dev.headers
        status, _headers, payload = client.req(
            "GET", "/api/remote/status", headers=headers)
        conf = json.loads(payload)["confirmation"]
        body = {"id": pid, "decision": "allow_once",
                "revision": conf["revision"],
                "request_id": conf["request_id"],
                "device_grant_id": conf["device_grant_id"],
                "nonce": conf["nonce"]}
        status, resp = manager.handle_permission(body)
        assert status == 200, resp
        assert resp["decided"] == "allow_once"
        t.join(5)
        assert not t.is_alive()
        assert result.get("ok") is True
    finally:
        if t.is_alive():
            gui_core.STATE.decide_permission(pid, "deny")
        t.join(5)


# ---------------------------------------------------------------------------
# D. revision / replay fencing
# ---------------------------------------------------------------------------

def test_stale_revision_409(remote, clean_gui_state):
    client, manager, _port = remote
    issued = _pair(client, manager)
    _grant(client, issued["device_id"], "pause_approve")
    dev = _GrantDevice(issued, manager)
    t, result, pid = _park_waiter(gui_core.STATE, {
        "category": "shell", "action_summary": "Run: `echo d`",
        "detail": "echo d", "key": "echo d"})
    try:
        rev = manager.current_revision()
        binding = dev.binding(pid, decision_revision=rev - 1)
        status, resp = manager.handle_permission(
            {"id": pid, "decision": "allow_once", **binding})
        assert status == 409, resp
        assert resp.get("stale") is True or resp.get("stale_revision") is True
        assert resp.get("current_revision") == rev
        time.sleep(0.2)
        assert t.is_alive() and result == {}
    finally:
        gui_core.STATE.decide_permission(pid, "deny")
        t.join(5)


def test_missing_binding_400(remote, clean_gui_state):
    client, manager, _port = remote
    issued = _pair(client, manager)
    _grant(client, issued["device_id"], "pause_approve")
    dev = _GrantDevice(issued, manager)
    t, _result, pid = _park_waiter(gui_core.STATE, {
        "category": "shell", "action_summary": "Run: `echo m`",
        "detail": "echo m", "key": "echo m"})
    try:
        rev = manager.current_revision()
        # Every binding field is mandatory.
        partial = {"revision": rev, "request_id": pid,
                   "device_grant_id": dev.grant_id}  # nonce missing
        status, resp = manager.handle_permission(
            {"id": pid, "decision": "allow_once", **partial})
        assert status == 400, resp
        assert resp.get("binding_required") is True
        assert "nonce" in resp.get("missing", [])
        # An invalid (non-numeric) revision is a 400, not a crash.
        binding = dev.binding(pid)
        status, resp = manager.handle_permission(
            {"id": pid, "decision": "allow_once", **binding,
             "revision": "not-a-number"})
        assert status == 400 and resp.get("binding_invalid") is True
    finally:
        gui_core.STATE.decide_permission(pid, "deny")
        t.join(5)


def test_wrong_or_revoked_grant_403(remote, clean_gui_state):
    client, manager, _port = remote
    issued = _pair(client, manager)
    _grant(client, issued["device_id"], "pause_approve")
    dev = _GrantDevice(issued, manager)
    t, _result, pid = _park_waiter(gui_core.STATE, {
        "category": "shell", "action_summary": "Run: `echo g`",
        "detail": "echo g", "key": "echo g"})
    try:
        rev = manager.current_revision()
        binding = dev.binding(pid)
        status, resp = manager.handle_permission(
            {"id": pid, "decision": "allow_once", **binding,
             "device_grant_id": "grant-bogus"})
        assert status == 403, resp
        assert "grant" in resp["detail"].lower()
        # A superseded grant (re-granted with a new grant id) is refused too.
        _grant(client, issued["device_id"], "pause_approve")
        rev = manager.current_revision()
        nonce = manager.issue_nonce(pid, revision=rev)
        status, resp = manager.handle_permission(
            {"id": pid, "decision": "allow_once", "revision": rev,
             "request_id": pid, "device_grant_id": binding["device_grant_id"],
             "nonce": nonce})
        assert status == 403, resp
        time.sleep(0.2)
        assert t.is_alive()
    finally:
        gui_core.STATE.decide_permission(pid, "deny")
        t.join(5)


def test_valid_allow_once_decides_waiter_and_bumps_revision(
        remote, clean_gui_state):
    client, manager, _port = remote
    issued = _pair(client, manager)
    _grant(client, issued["device_id"], "pause_approve")
    dev = _GrantDevice(issued, manager)
    t, result, pid = _park_waiter(gui_core.STATE, {
        "category": "shell", "action_summary": "Run: `echo ok`",
        "detail": "echo ok", "key": "echo ok"})
    rev0 = manager.current_revision()
    try:
        binding = dev.binding(pid)
        status, resp = manager.handle_permission(
            {"id": pid, "decision": "allow_once", **binding})
        assert status == 200, resp
        assert resp["decided"] == "allow_once"
        t.join(5)
        assert not t.is_alive()
        assert result.get("ok") is True
        # The mutation bumped the revision: the old one is now stale.
        assert manager.current_revision() > rev0
        binding = dev.binding(pid, decision_revision=rev0)
        status, resp = manager.handle_permission(
            {"id": pid, "decision": "allow_once", **binding})
        assert status == 409 and resp.get("stale") is True
    finally:
        if t.is_alive():
            gui_core.STATE.decide_permission(pid, "deny")
        t.join(5)


def test_consumed_request_id_409_and_replayed_nonce_403(remote,
                                                        clean_gui_state):
    client, manager, _port = remote
    issued = _pair(client, manager)
    _grant(client, issued["device_id"], "followup_approve")
    dev = _GrantDevice(issued, manager)
    t, result, pid = _park_waiter(gui_core.STATE, {
        "category": "shell", "action_summary": "Run: `echo r`",
        "detail": "echo r", "key": "echo r"})
    try:
        binding = dev.binding(pid)
        status, resp = manager.handle_permission(
            {"id": pid, "decision": "allow_once", **binding})
        assert status == 200, resp
        t.join(5)
        consumed_nonce = binding["nonce"]
        rev = manager.current_revision()
        # Same request id again (current revision): already consumed -> 409.
        fresh = manager.issue_nonce(pid, revision=rev)
        status, resp = manager.handle_permission(
            {"id": pid, "decision": "deny", "revision": rev,
             "request_id": pid, "device_grant_id": dev.grant_id,
             "nonce": fresh})
        assert status == 409, resp
        assert resp.get("already_consumed") is True
        # A NEW request id reusing the consumed nonce: replay -> 403.
        status, resp = manager.handle_permission(
            {"id": "req-brand-new", "decision": "deny", "revision": rev,
             "request_id": "req-brand-new",
             "device_grant_id": dev.grant_id, "nonce": consumed_nonce})
        assert status == 403, resp
        assert resp.get("replay") is True
    finally:
        if t.is_alive():
            gui_core.STATE.decide_permission(pid, "deny")
        t.join(5)


# ---------------------------------------------------------------------------
# E. phone/desktop race: exactly one winner, one decision
# ---------------------------------------------------------------------------

def test_phone_desktop_race_single_winner_single_decision(
        remote, clean_gui_state, monkeypatch):
    client, manager, _port = remote
    issued = _pair(client, manager)
    _grant(client, issued["device_id"], "pause_approve")
    dev = _GrantDevice(issued, manager)

    decide_calls = []
    real_decide = gui_core.STATE.decide_permission

    def counting_decide(pid, decision, **kw):
        decide_calls.append((pid, decision))
        return real_decide(pid, decision, **kw)

    monkeypatch.setattr(gui_core.STATE, "decide_permission", counting_decide)

    t, result, pid = _park_waiter(gui_core.STATE, {
        "category": "shell", "action_summary": "Run: `echo race`",
        "detail": "echo race", "key": "echo race"})
    try:
        # One identically-bound decision from two "phones" at once.
        binding = dev.binding(pid)
        body = {"id": pid, "decision": "allow_once", **binding}
        barrier = threading.Barrier(2)
        outcomes = []

        def racer():
            barrier.wait(timeout=5)
            outcomes.append(manager.handle_permission(dict(body)))

        threads = [threading.Thread(target=racer, daemon=True)
                   for _ in range(2)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(10)
        assert len(outcomes) == 2
        winners = [o for o in outcomes if o[0] == 200]
        losers = [o for o in outcomes if o[0] in (403, 409)]
        assert len(winners) == 1, outcomes
        assert len(losers) == 1, outcomes
        loser_status, loser_body = losers[0]
        assert loser_body.get("stale") or loser_body.get("already_consumed") \
            or loser_body.get("replay"), loser_body
        t.join(5)
        assert not t.is_alive()
        assert result.get("ok") is True
        # The waiter was decided EXACTLY once: no double apply.
        assert decide_calls == [(pid, "allow_once")], decide_calls
    finally:
        if t.is_alive():
            gui_core.STATE.decide_permission(pid, "deny")
        t.join(5)


# ---------------------------------------------------------------------------
# F. host lock / disconnect safety
# ---------------------------------------------------------------------------

def test_host_lock_disables_mutations_and_status_reports_locked(remote):
    client, manager, _port = remote
    issued = _pair(client, manager)
    _grant(client, issued["device_id"], "followup_approve")
    dev = _GrantDevice(issued, manager)
    headers = dev.headers

    assert manager.set_host_locked(True) is True
    assert manager.is_host_locked() is True
    # Mutations are refused with an explicit locked marker ...
    rev = manager.current_revision()
    nonce = manager.issue_nonce("lock-1", revision=rev)
    body = {"mode": "task", "text": "x", "revision": rev,
            "request_id": "lock-1", "device_grant_id": dev.grant_id,
            "nonce": nonce}
    status, _headers, payload = client.req("POST", "/api/run", body,
                                           headers=headers)
    assert status == 403, payload
    locked_body = json.loads(payload)
    assert locked_body.get("locked") is True
    assert locked_body.get("host_locked") is True
    # ... and the status endpoint reports the lock honestly.
    status, _headers, payload = client.req(
        "GET", "/api/remote/status", headers=headers)
    assert status == 200
    st = json.loads(payload)
    assert st["locked"] is True and st["host_locked"] is True


def test_unlock_restores_with_fresh_revision(remote, clean_gui_state):
    client, manager, _port = remote
    issued = _pair(client, manager)
    _grant(client, issued["device_id"], "pause_approve")
    dev = _GrantDevice(issued, manager)
    t, result, pid = _park_waiter(gui_core.STATE, {
        "category": "shell", "action_summary": "Run: `echo lock`",
        "detail": "echo lock", "key": "echo lock"})
    try:
        rev_before = manager.current_revision()
        manager.set_host_locked(True)
        binding = dev.binding(pid)
        status, resp = manager.handle_permission(
            {"id": pid, "decision": "allow_once", **binding})
        assert status == 403 and resp.get("host_locked") is True
        # Host state changed while locked: the revision moved on.
        manager.bump_revision()
        manager.set_host_locked(False)
        assert manager.is_host_locked() is False
        # The pre-lock revision is stale after unlock ...
        status, resp = manager.handle_permission(
            {"id": pid, "decision": "allow_once", **binding})
        assert status == 409 and resp.get("stale") is True
        # ... while a fresh binding decides normally.
        fresh = dev.binding(pid)
        assert fresh["revision"] > rev_before
        status, resp = manager.handle_permission(
            {"id": pid, "decision": "allow_once", **fresh})
        assert status == 200, resp
        t.join(5)
        assert result.get("ok") is True
    finally:
        manager.set_host_locked(False)
        if t.is_alive():
            gui_core.STATE.decide_permission(pid, "deny")
        t.join(5)


def test_mobile_js_has_no_offline_queue_or_sensitive_storage():
    """No offline approval queueing and no persistent sensitive browser
    storage: the mobile shell may remember only non-sensitive UI prefs."""
    mob = (STATIC / "views" / "mobile.js").read_text(encoding="utf-8")
    low = mob.lower()
    assert "indexeddb" not in low
    assert "sessionstorage" not in low
    assert "approvalqueue" not in low.replace("_", "").replace("-", "")
    assert "queueapproval" not in low.replace("_", "").replace("-", "")
    # Offline/lost connections disable mutations instead of queueing them.
    assert "mobileMutationsBlocked" in mob
    assert re.search(r"mobileSafety\.offline", mob)
    # Every literal storage key/value stays free of sensitive material.
    sensitive = re.compile(
        r"token|csrf|grant|nonce|pending|approv|preconfirm|diff|spend|"
        r"credential|policy|budget|secret", re.IGNORECASE)
    for m in re.finditer(r"ls(?:Get|Set)\(\s*'([^']+)'", mob):
        assert not sensitive.search(m.group(1)), m.group(1)
    for m in re.finditer(r"lsSet\(\s*'[^']+'\s*,\s*'([^']*)'\s*\)", mob):
        assert not sensitive.search(m.group(1)), m.group(1)
    for m in re.finditer(r"localStorage\.(?:setItem|getItem)\(\s*'([^']+)'",
                         mob):
        assert not sensitive.search(m.group(1)), m.group(1)


def test_mobile_js_lock_banner_and_disabled_controls_wiring():
    mob = (STATIC / "views" / "mobile.js").read_text(encoding="utf-8")
    # Lock banner driven by the host status fields.
    assert "gui.mobile.locked" in mob
    assert "host_locked" in mob and "remoteStatus.locked" in mob
    assert "MobileBanner" in mob
    # Mutating controls are disabled (not hidden-then-fired) while locked or
    # offline: the guard runs before every mutating POST path.
    assert "mobileMutationsBlocked()" in mob
    assert mob.count("mobileMutationsBlocked()") >= 3
    assert "aria-disabled" in mob
    # The grant editor + device mutations consult the block guard.
    assert "grantEditorFor" in mob
    idx = mob.index("function grantEditorFor")
    seg = mob[idx:idx + 2500]
    assert "disabled" in seg


def test_mobile_js_preserves_plan02_static_post_inventory():
    """Plan 02's static pairing-POST inventory stays exactly the three
    explicit pairing actions: new WP-91001B paths ride path CONSTANTS, never
    bare literals inside PDC.api(...)."""
    mob = (STATIC / "views" / "mobile.js").read_text(encoding="utf-8")
    posts = set(re.findall(r"PDC\.api\(\s*'([^']+)'\s*,\s*\{", mob))
    assert posts == {"/api/remote/pair-code", "/api/remote/pair",
                     "/api/remote/revoke-device"}, posts
    # The grant/status paths exist only as constants.
    assert "const GRANT_DEVICE_PATH = '/api/remote/grant-device'" in mob
    assert "const REMOTE_STATUS_PATH = '/api/remote/status'" in mob
    # No model/runner endpoint is ever reachable from the mobile shell.
    paths = re.findall(r"PDC\.api\(\s*'([^']+)'", mob)
    for p in paths:
        for bad in ("/api/chat", "/api/ask", "/api/runner", "/api/run",
                    "/api/model", "/api/completions", "/api/generate"):
            assert not p.startswith(bad), (p, bad)


# ---------------------------------------------------------------------------
# G. instant revocation
# ---------------------------------------------------------------------------

def test_device_revocation_is_instant(remote):
    client, manager, _port = remote
    issued = _pair(client, manager)
    _grant(client, issued["device_id"], "pause_approve")
    dev = _GrantDevice(issued, manager)
    headers = dev.headers
    # Reads work while active ...
    status, _headers, _payload = client.req(
        "GET", "/api/remote/status", headers=headers)
    assert status == 200
    # One-click revoke kills the device immediately ...
    status, _headers, payload = client.req(
        "POST", "/api/remote/revoke-device",
        {"device_id": issued["device_id"]})
    assert status == 200 and json.loads(payload)["revoked"] is True
    # ... every subsequent request with the old token is dead (401/403).
    status, _headers, payload = client.req(
        "GET", "/api/remote/status", headers=headers)
    assert status in (401, 403), status
    status, _headers, payload = client.req(
        "POST", "/api/stop", {}, headers=headers)
    assert status in (401, 403), status
    # A parked-grant permission call with the dead grant id also fails.
    rev = manager.current_revision()
    nonce = manager.issue_nonce("dead-1", revision=rev)
    status, resp = manager.handle_permission(
        {"id": "dead-1", "decision": "allow_once", "revision": rev,
         "request_id": "dead-1", "device_grant_id": dev.grant_id,
         "nonce": nonce})
    assert status in (401, 403), resp


def test_superseded_grant_id_rejected(remote):
    client, manager, _port = remote
    issued = _pair(client, manager)
    _grant(client, issued["device_id"], "pause_approve")
    dev = _GrantDevice(issued, manager)
    old_grant = dev.grant_id
    # Re-granting mints a new grant id; the old one is superseded.
    _grant(client, issued["device_id"], "followup_approve")
    new_grant = dev.grant_id
    assert old_grant and new_grant and old_grant != new_grant
    rev = manager.current_revision()
    nonce = manager.issue_nonce("sup-1", revision=rev)
    status, resp = manager.handle_permission(
        {"id": "sup-1", "decision": "deny", "revision": rev,
         "request_id": "sup-1", "device_grant_id": old_grant,
         "nonce": nonce})
    assert status == 403, resp


# ---------------------------------------------------------------------------
# H. CLI + TUI grant surfaces
# ---------------------------------------------------------------------------

def test_cli_parser_remote_grant():
    from pedacito.cli.parser import build_parser
    parser = build_parser(lang="en")
    ns = parser.parse_args(["remote", "grant", "DEV1", "pause_approve"])
    assert ns.cmd == "remote" and ns.action == "grant"
    assert ns.device_id == "DEV1" and ns.preset == "pause_approve"
    ns = parser.parse_args([
        "remote", "grant", "DEV1", "--preset", "followup_approve",
        "--capability", "pause,stop", "--capability", "approve_permission",
        "--project", "/tmp/proj", "--session", "sess-1",
        "--ttl-seconds", "600", "--json"])
    assert ns.preset == "followup_approve"
    assert ns.capability == ["pause,stop", "approve_permission"]
    assert ns.project == "/tmp/proj" and ns.session == "sess-1"
    assert ns.ttl_s == 600.0 and ns.json is True
    # revoke still works beside grant.
    ns = parser.parse_args(["remote", "revoke", "DEV1"])
    assert ns.action == "revoke" and ns.device_id == "DEV1"


def test_cmd_remote_grant_posts_grant_device(monkeypatch, capsys):
    from pedacito import remote_connect
    from pedacito.cli import cmd_ops
    from pedacito.cli.parser import build_parser
    calls = []

    def fake(base_url, method, path, body=None, *, timeout=5.0):
        calls.append((base_url, method, path, body))
        return 200, {
            "ok": True, "preset": "pause_approve",
            "preset_label": "Pause & Approve Diffs",
            "grant_id": "grant-xyz", "grant_expires_at": 1234567890,
            "capabilities": ["pause", "stop"],
            "device": {"id": "DEV1"},
        }

    monkeypatch.setattr(remote_connect, "remote_request", fake)
    ns = build_parser(lang="en").parse_args([
        "remote", "grant", "DEV1", "pause_approve",
        "--capability", "pause,stop", "--url", "http://10.0.0.5:8756"])
    rc = cmd_ops._cmd_remote(ns)
    out = capsys.readouterr().out
    assert rc == 0
    assert calls and calls[0][1] == "POST"
    assert calls[0][2] == "/api/remote/grant-device"
    body = calls[0][3]
    assert body["device_id"] == "DEV1" and body["preset"] == "pause_approve"
    assert "pause" in body.get("capabilities", [])
    assert "grant-xyz" in out and "Pause & Approve Diffs" in out


def test_cmd_remote_grant_error_paths(monkeypatch, capsys):
    from pedacito import remote_connect
    from pedacito.cli import cmd_ops
    from pedacito.cli.parser import build_parser
    parser = build_parser(lang="en")

    # Missing preset is a usage error (exit 2).
    rc = cmd_ops._cmd_remote(parser.parse_args(["remote", "grant", "DEV1"]))
    assert rc == 2
    assert "PRESET" in capsys.readouterr().err

    # A refused grant (non-loopback admin) exits 1 with the detail.
    def refused(base_url, method, path, body=None, *, timeout=5.0):
        return 403, {"ok": False, "detail": "only available from the local "
                                           "machine"}

    monkeypatch.setattr(remote_connect, "remote_request", refused)
    rc = cmd_ops._cmd_remote(parser.parse_args(
        ["remote", "grant", "DEV1", "view_only"]))
    assert rc == 1
    assert "remote grant failed" in capsys.readouterr().err


def _tui_remote_stub():
    """A light stand-in that executes the REAL TUI /remote command methods."""
    from pedacito.tui.commands import CommandsMixin

    class Stub(CommandsMixin):
        lang = "en"

        def __init__(self):
            self.lines = []

        def _append(self, text, kind="system"):
            self.lines.append((str(kind), str(text)))

        def _tt(self, key, default, **kw):
            # Same contract as TuiSession._tt (render.py): catalog lookup in
            # self.lang with a formatted fallback.
            val = i18n.t(key, lang=getattr(self, "lang", "en"), **kw)
            if val == key:
                return default.format(**kw) if kw else default
            return val

        def _text(self):
            return "\n".join(t for _k, t in self.lines)

    return Stub()


def test_tui_remote_command_status_revoke_and_grant(monkeypatch):
    from pedacito import remote_connect
    calls = []
    devices = {"ok": True, "active_count": 1, "devices": [
        {"id": "d1", "name": "phone", "active": True, "revoked": False,
         "read_only": False, "preset": "pause_approve",
         "preset_label": "Pause & Approve Diffs", "grant_id": "grant-1",
         "grant_expires_at": 1234567890, "capabilities": ["pause", "stop"],
         "last_seen": 1, "expires_at": 2},
    ]}

    def fake(base_url, method, path, body=None, *, timeout=5.0):
        calls.append((method, path, body))
        if path == "/api/remote/devices":
            return 200, devices
        if path == "/api/remote/revoke-device":
            return 200, {"ok": True, "revoked": True}
        if path == "/api/remote/grant-device":
            return 200, {"ok": True, "grant_id": "grant-2",
                         "preset": "followup_approve",
                         "grant_expires_at": 1234567999}
        return 404, {"ok": False}

    monkeypatch.setattr(remote_connect, "remote_request", fake)
    stub = _tui_remote_stub()

    # Status lists the paired device with its grant status.
    stub._remote_command("status")
    text = stub._text()
    assert "d1" in text and "phone" in text
    assert "pause_approve" in text and "grant-1" in text

    # Revoke one device.
    stub.lines.clear()
    stub._remote_command("revoke d1")
    assert ("POST", "/api/remote/revoke-device", {"device_id": "d1"}) \
        in calls
    assert "d1" in stub._text()

    # Grant a new preset.
    stub.lines.clear()
    calls.clear()
    stub._remote_command("grant d1 followup_approve")
    assert any(p == "/api/remote/grant-device" for _m, p, _b in calls)
    assert "followup_approve" in stub._text()

    # Unknown preset is refused with the usage message (no request fired).
    stub.lines.clear()
    calls.clear()
    stub._remote_command("grant d1 teleport")
    assert not calls
    assert "teleport" in stub._text()

    # Bare /remote with no devices -> honest empty hint.
    stub.lines.clear()
    monkeypatch.setattr(remote_connect, "remote_request",
                        lambda *a, **k: (200, {"ok": True, "devices": []}))
    stub._remote_command("")
    assert "No devices paired" in stub._text()


def test_tui_remote_slash_command_registered():
    from pedacito.tui import common as tui_common
    import pedacito.tui.commands  # noqa: F401  (registration side effect)
    assert "/remote" in tui_common._SLASH_COMMANDS
    src = (ROOT / "pedacito" / "tui" / "commands.py").read_text(
        encoding="utf-8")
    # The dispatcher routes /remote to _remote_command.
    assert re.search(r'cmd == "remote":\s*\n\s*self\._remote_command\(arg\)',
                     src)
    assert "/remote" in src  # help text lists the command


# ---------------------------------------------------------------------------
# I. 7-locale parity
# ---------------------------------------------------------------------------

def _catalog(code):
    return json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))


_WP91001B_FAMILIES = (
    "gui.remote.grant.",
    "gui.mobile.preconfirm.",
    "gui.mobile.locked",
    "gui.mobile.disconnected",
    "gui.mobile.offline_note",
    "gui.perm.allow_sandbox_shell",
    "gui.perm.allow_workspace_session",
    "gui.perm.allow_family_session",
    "gui.perm.refused_403",
    "gui.perm.stale_revision",
    "tui.remote.",
    "gui.tui.remote.",
    "cli.remote.help.",
)


def test_all_seven_locale_catalogs_valid_and_key_parity():
    catalogs = {code: _catalog(code) for code in UI_CODES}
    en = catalogs["en"]
    for code, catalog in catalogs.items():
        assert set(catalog) == set(en), {
            "missing": sorted(set(en) - set(catalog))[:20],
            "extra": sorted(set(catalog) - set(en))[:20],
        }
        for key, value in catalog.items():
            assert isinstance(value, str) and value.strip(), (code, key)


def test_wp91001b_keys_present_and_nonempty_in_every_locale():
    catalogs = {code: _catalog(code) for code in UI_CODES}
    for code, catalog in catalogs.items():
        for family in _WP91001B_FAMILIES:
            keys = [k for k in catalog if k.startswith(family)]
            assert keys, (code, family)
            for key in keys:
                assert catalog[key].strip(), (code, key)
    # The contract-named keys exist explicitly in EN.
    en = catalogs["en"]
    for key in (
            "gui.remote.grant.title",
            "gui.remote.grant.preset_view_only",
            "gui.remote.grant.preset_pause_approve",
            "gui.remote.grant.preset_followup_approve",
            "gui.remote.grant.advanced",
            "gui.remote.grant.capabilities",
            "gui.remote.grant.ttl",
            "gui.remote.grant.apply",
            "gui.remote.grant.saved",
            "gui.remote.grant.failed",
            "gui.remote.grant.forbidden",
            "gui.mobile.preconfirm.title",
            "gui.mobile.preconfirm.request",
            "gui.mobile.preconfirm.target",
            "gui.mobile.preconfirm.session",
            "gui.mobile.preconfirm.diff",
            "gui.mobile.preconfirm.consequences",
            "gui.mobile.preconfirm.max_spend",
            "gui.mobile.preconfirm.approve",
            "gui.mobile.preconfirm.reject",
            "gui.mobile.preconfirm.stale_revision",
            "gui.mobile.preconfirm.consumed",
            "gui.mobile.preconfirm.replay",
            "gui.mobile.preconfirm.locked",
            "gui.mobile.preconfirm.offline",
            "gui.mobile.locked",
            "gui.mobile.disconnected",
            "gui.perm.allow_sandbox_shell",
            "gui.perm.allow_workspace_session",
            "gui.perm.allow_family_session",
            "cli.remote.help.preset",
    ):
        assert key in en, key


def test_wp91001b_placeholders_match_english_per_key():
    catalogs = {code: _catalog(code) for code in UI_CODES}
    en = catalogs["en"]
    placeholder = re.compile(r"\{([^{}]+)\}")
    for code, catalog in catalogs.items():
        for key in en:
            if not key.startswith(_WP91001B_FAMILIES):
                continue
            assert (sorted(set(placeholder.findall(en[key])))
                    == sorted(set(placeholder.findall(catalog[key])))), \
                (code, key, en[key], catalog[key])


def test_ui_referenced_gui_keys_exist_in_en():
    """Every PDC.t('gui.*') key referenced by the mobile/permission/dialogs
    views resolves in the EN catalog (the fallback chain must never hit the
    raw key for shipped UI strings)."""
    en = _catalog("en")
    referenced = set()
    for name in ("views/mobile.js", "views/permission.js", "views/dialogs.js"):
        text = (STATIC / name).read_text(encoding="utf-8")
        for m in re.finditer(r"['\"`](gui\.[A-Za-z0-9_.]+)['\"`]", text):
            key = m.group(1)
            if key.endswith("."):
                continue
            referenced.add(key)
    assert referenced, "no gui.* keys found in the UI views?"
    missing = sorted(k for k in referenced if k not in en)
    assert not missing, missing
    # The Plan 03 families are all resolvable through i18n itself.
    for key in ("gui.mobile.locked", "gui.mobile.preconfirm.request",
                "gui.remote.grant.apply", "gui.perm.allow_sandbox_shell",
                "tui.remote.title", "cli.remote.help.preset"):
        for code in UI_CODES:
            text = i18n.t(key, lang=code)
            assert text and text != key, (code, key)


# ---------------------------------------------------------------------------
# J1. in-workspace "Allow for Session": workspace writes, shell families,
#     sandboxed workspace shell
# ---------------------------------------------------------------------------

def _proj(tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "scripts").mkdir(parents=True)
    (root / "src" / "a.py").write_text("def a():\n    return 1\n",
                                       encoding="utf-8")
    (root / "src" / "b.py").write_text("def b():\n    return 2\n",
                                       encoding="utf-8")
    (root / "scripts" / "run_local_full_pytest.sh").write_text(
        "#!/usr/bin/env bash\npython -m pytest -q\n", encoding="utf-8")
    return root


def test_shell_command_family_classification():
    from pedacito import security
    fam = security.shell_command_family
    assert fam("pytest tests/test_a.py -q") == "pytest"
    assert fam("python -m pytest tests/test_b.py") == "pytest"
    assert fam("git status --porcelain") == "git"
    assert fam("git diff HEAD") == "git"
    # Destructive, remote, installer and inline-code commands never family.
    assert fam("git push origin dev/v0.9.10") == ""
    assert fam("git remote add origin x") == ""
    assert fam("pip install requests") == ""
    assert fam("python -m pip install requests") == ""
    assert fam("rm -rf build") == ""
    assert fam("python -c 'import os'") == ""
    assert fam("bash -c 'echo hi'") == ""
    # Chained/injected commands never family.
    assert fam("pytest -q && rm -rf /") == ""


def test_sandbox_workspace_shell_allowed_guards(tmp_path):
    from pedacito import security
    root = _proj(tmp_path)
    ok = security.sandbox_workspace_shell_allowed
    assert ok("bash scripts/run_local_full_pytest.sh", root=root) is True
    assert ok("python -m pytest -q", root=root) is True
    assert ok("git status --porcelain", root=root) is True
    # Destructive / installer / remote-push / out-of-tree all refused.
    assert ok("rm -rf build", root=root) is False
    assert ok("pip install requests", root=root) is False
    assert ok("git push origin main", root=root) is False
    assert ok("bash ../outside.sh", root=root) is False
    assert ok("bash /etc/passwd", root=root) is False
    assert ok("python -c 'print(1)'", root=root) is False


def test_workspace_write_scope_allowed_guards(tmp_path):
    from pedacito import security
    root = _proj(tmp_path)
    scope = security.workspace_write_scope_allowed
    assert scope(raw_key="allow_write:write:src/a.py",
                 setting_key="allow_write", detail="src/a.py",
                 project_root=str(root)) is True
    assert scope(raw_key="allow_write:write:src/b.py",
                 setting_key="allow_write", detail="src/b.py",
                 project_root=str(root)) is True
    # Out-of-tree, protected config and non-write escalations refused.
    assert scope(raw_key="allow_write:write:/etc/passwd",
                 setting_key="allow_write", detail="/etc/passwd",
                 project_root=str(root)) is False
    assert scope(raw_key="allow_write:write:../outside.py",
                 setting_key="allow_write", detail="../outside.py",
                 project_root=str(root)) is False
    assert scope(raw_key="allow_write:write:.pedacito/policy.toml",
                 setting_key="allow_write", detail=".pedacito/policy.toml",
                 project_root=str(root)) is False
    assert scope(raw_key="allow_browser:open", setting_key="allow_browser",
                 detail="https://x", project_root=str(root)) is False


def _broker(tmp_path, *, timeout_s=60.0):
    from pedacito import security
    root = _proj(tmp_path)
    pending = []
    got = threading.Event()

    def on_pending(req):
        pending.append(req)
        got.set()

    broker = security.SessionPermissionBroker(
        "ses-wp91001b", interactive=True, timeout_s=timeout_s,
        root=root, on_pending=on_pending)
    return broker, root, pending, got


def _request_in_thread(broker, info, results):
    def worker():
        results.append(broker.request(dict(info)))
    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return t


def test_broker_workspace_write_session_grant_covers_all_files(tmp_path):
    """One 'Allow for Session' on an in-workspace write covers every other
    workspace file in the same session/root without re-prompting."""
    broker, root, pending, got = _broker(tmp_path)
    results: list = []
    first = {
        "category": "mode_escalation",
        "action_summary": "write: `src/a.py`",
        "detail": "src/a.py",
        "key": "allow_write:write:src/a.py",
        "setting_key": "allow_write",
        "project_root": str(root),
        "target_path": "src/a.py",
    }
    t = _request_in_thread(broker, first, results)
    assert got.wait(15), "first write escalation never prompted"
    req = pending[0]
    ok, _msg = broker.decide(broker.session_id, req.request_id,
                             "allow_session")
    assert ok is True
    t.join(15)
    assert not t.is_alive()
    assert results and results[0][0] is True

    # Different files, same root/session: auto-approved, NO new prompt.
    for rel in ("src/b.py", "src/c_new.py"):
        results.clear()
        pending.clear()
        got.clear()
        info = dict(first, key=f"allow_write:write:{rel}",
                    detail=rel, target_path=rel,
                    action_summary=f"write: `{rel}`")
        t = _request_in_thread(broker, info, results)
        t.join(15)
        assert not t.is_alive(), f"{rel} re-prompted (broker parked)"
        assert results and results[0][0] is True, (rel, results)
        assert not pending, f"{rel} must not prompt after the session grant"


def test_broker_external_and_protected_targets_still_prompt(tmp_path):
    """The workspace-write session grant never escapes the workspace: the
    external-write category still prompts, another project root still
    prompts, and the new scoped sentinel refuses protected/out-of-tree
    targets."""
    from pedacito.gui import core as gui_core
    from pedacito import security

    broker, root, pending, got = _broker(tmp_path)
    results: list = []
    inside = {
        "category": "mode_escalation",
        "action_summary": "write: `src/a.py`",
        "detail": "src/a.py",
        "key": "allow_write:write:src/a.py",
        "setting_key": "allow_write",
        "project_root": str(root),
        "target_path": "src/a.py",
    }
    # Grant the workspace sentinel first via an in-tree write.
    t = _request_in_thread(broker, inside, results)
    assert got.wait(15)
    broker.decide(broker.session_id, pending[0].request_id, "allow_session")
    t.join(15)
    assert results and results[0][0] is True

    # The external-write category (outside the workspace) still prompts.
    results.clear()
    pending.clear()
    got.clear()
    external = {
        "category": "external_write",
        "action_summary": "write outside",
        "detail": "/tmp/outside.py",
        "key": "/tmp/outside.py",
        "project_root": str(root),
        "target_path": "/tmp/outside.py",
    }
    t = _request_in_thread(broker, external, results)
    assert got.wait(15), "external write must still prompt"
    broker.decide(broker.session_id, pending[0].request_id, "deny")
    t.join(15)
    assert results and results[0][0] is False

    # A different project root is a different scope: it prompts again.
    other = tmp_path / "other-proj"
    other.mkdir()
    results.clear()
    pending.clear()
    got.clear()
    elsewhere = dict(inside, project_root=str(other),
                     key="allow_write:write:elsewhere.py",
                     detail="elsewhere.py", target_path="elsewhere.py")
    t = _request_in_thread(broker, elsewhere, results)
    assert got.wait(15), "another project root must still prompt"
    broker.decide(broker.session_id, pending[0].request_id, "deny")
    t.join(15)

    # The Plan-03 scoped mechanism itself refuses protected/out-of-tree
    # targets even with the sentinel present.
    session_allow = {(security.CAT_MODE_ESCALATION,
                      security.WORKSPACE_WRITE_SENTINEL)}
    empty: set = set()
    assert gui_core._workspace_write_covered(
        empty, session_allow, inside, str(root)) is True
    for bad in ("/tmp/outside.py", "../outside.py", ".pedacito/policy.toml"):
        assert gui_core._workspace_write_covered(
            empty, session_allow,
            dict(inside, key=f"allow_write:write:{bad}", detail=bad,
                 target_path=bad), str(root)) is False, bad


def test_broker_shell_family_session_grant(tmp_path):
    """'Allow for Session' on a shell command grants by safe command family:
    pytest/python -m pytest/git status variants are covered; git push, rm and
    installers still prompt."""
    broker, root, pending, got = _broker(tmp_path)
    results: list = []

    def shell(detail):
        return {"category": "shell", "action_summary": f"Run: `{detail}`",
                "detail": detail, "key": detail,
                "project_root": str(root)}

    first = shell("pytest tests/test_a.py -q")
    t = _request_in_thread(broker, first, results)
    assert got.wait(15)
    broker.decide(broker.session_id, pending[0].request_id, "allow_session")
    t.join(15)
    assert results and results[0][0] is True

    # Family variants: auto-approved without prompting.
    for detail in ("pytest -q tests/test_b.py",
                   "python -m pytest tests/test_a.py",
                   "pytest"):
        results.clear()
        pending.clear()
        got.clear()
        t = _request_in_thread(broker, shell(detail), results)
        t.join(15)
        assert not t.is_alive(), detail
        assert results and results[0][0] is True, (detail, results)
        assert not pending, detail

    # A new family (git) prompts once; safe git variants are then covered.
    results.clear()
    pending.clear()
    got.clear()
    t = _request_in_thread(broker, shell("git status --porcelain"), results)
    assert got.wait(15), "git status must prompt as a new family"
    broker.decide(broker.session_id, pending[0].request_id, "allow_session")
    t.join(15)
    results.clear()
    pending.clear()
    got.clear()
    t = _request_in_thread(broker, shell("git diff HEAD"), results)
    t.join(15)
    assert results and results[0][0] is True and not pending

    # git push / rm / installers still prompt (never covered by a family).
    for detail in ("git push origin dev/v0.9.10",
                   "rm -rf build",
                   "pip install requests"):
        results.clear()
        pending.clear()
        got.clear()
        t = _request_in_thread(broker, shell(detail), results)
        assert got.wait(15), f"{detail} must still prompt"
        broker.decide(broker.session_id, pending[0].request_id, "deny")
        t.join(15)
        assert results and results[0][0] is False, detail


def test_broker_allow_sandbox_shell(tmp_path):
    """The 'allow_sandbox_shell' option covers a sandboxed workspace script
    but refuses destructive/install/remote-push/out-of-tree commands."""
    broker, root, pending, got = _broker(tmp_path)
    results: list = []

    def shell(detail):
        return {"category": "shell", "action_summary": f"Run: `{detail}`",
                "detail": detail, "key": detail,
                "project_root": str(root)}

    script = "bash scripts/run_local_full_pytest.sh"
    t = _request_in_thread(broker, shell(script), results)
    assert got.wait(15)
    ok, _msg = broker.decide(broker.session_id, pending[0].request_id,
                             "allow_sandbox_shell")
    assert ok is True
    t.join(15)
    assert results and results[0][0] is True

    # The same sandboxed workspace script is covered for the session.
    results.clear()
    pending.clear()
    got.clear()
    t = _request_in_thread(broker, shell(script), results)
    t.join(15)
    assert results and results[0][0] is True and not pending

    # Dangerous commands still prompt despite the sandbox sentinel.
    for detail in ("rm -rf build", "pip install requests",
                   "git push origin main", "bash ../outside.sh"):
        results.clear()
        pending.clear()
        got.clear()
        t = _request_in_thread(broker, shell(detail), results)
        assert got.wait(15), f"{detail} must still prompt"
        broker.decide(broker.session_id, pending[0].request_id, "deny")
        t.join(15)
        assert results and results[0][0] is False, detail


def test_gui_state_mode_escalation_session_covers_workspace_files(
        tmp_path, clean_gui_state):
    """The GUI broker hook: 'Allow for Session' on one in-workspace write
    covers subsequent workspace files in the same project/session."""
    state = gui_core.STATE
    root = _proj(tmp_path)
    state.root = str(root)
    base = {
        "category": "mode_escalation",
        "action_summary": "write: `src/a.py`",
        "detail": "src/a.py",
        "key": "allow_write:write:src/a.py",
        "setting_key": "allow_write",
        "project_root": str(root),
        "target_path": "src/a.py",
    }
    t, result, pid = _park_waiter(state, base)
    try:
        ok, _msg = state.decide_permission(pid, "allow_session")
        assert ok is True
        t.join(5)
        assert result.get("ok") is True
    finally:
        if t.is_alive():
            state.decide_permission(pid, "deny")
        t.join(5)
    # A different workspace file: covered by the session grant, no prompt.
    second = dict(base, key="allow_write:write:src/b.py", detail="src/b.py",
                  target_path="src/b.py",
                  action_summary="write: `src/b.py`")
    ok, msg = state.request_permission(second)
    assert ok is True, (ok, msg)
    assert not _wait_pending(state, timeout=0.5), \
        "second workspace file must not re-prompt"


# ---------------------------------------------------------------------------
# J2. static CLI-behavior gate: package modules / .js are never "CLIs"
# ---------------------------------------------------------------------------

def _gate_proj(tmp_path):
    """Mirror the real repo layout: library package modules and browser ES
    modules that a false `gate_error` used to execute as standalone CLIs."""
    root = tmp_path / "gateproj"
    (root / "pedacito" / "gui" / "static" / "views").mkdir(parents=True)
    (root / "pedacito" / "gui" / "routes").mkdir(parents=True)
    (root / "pedacito" / "remote_server.py").write_text(
        "def run_remote():\n    return 0\n", encoding="utf-8")
    (root / "pedacito" / "gui" / "static" / "views" / "mobile.js").write_text(
        "export function view() { return 1; }\n", encoding="utf-8")
    (root / "pedacito" / "gui" / "routes" / "__init__.py").write_text(
        "ROUTES = {}\n", encoding="utf-8")
    return root


def test_cli_gate_skips_package_modules_and_js(monkeypatch, tmp_path):
    """False gate_error regression: tasks naming a package module or a .js
    asset are never executed as standalone CLI scripts."""
    from pedacito import runner
    from pedacito.loop.answer import validate_requested_cli_behavior
    root = _gate_proj(tmp_path)
    executed: list = []

    def fake_run(base, argv, timeout=8, **kwargs):
        executed.append((str(base), list(argv)))
        return {"ok": True, "stdout": "", "stderr": "",
                "command": " ".join(argv), "exit_code": 0}

    monkeypatch.setattr(runner, "run_project_command", fake_run)
    cases = [
        ("Make the CLI work: run `python pedacito/remote_server.py` to "
         "start the server.", ["pedacito/remote_server.py"]),
        ("The mobile page: node pedacito/gui/static/views/mobile.js must "
         "load.", ["pedacito/gui/static/views/mobile.js"]),
        ("Update the routes: python pedacito/gui/routes/__init__.py should "
         "list them.", ["pedacito/gui/routes/__init__.py"]),
    ]
    for task, files in cases:
        executed.clear()
        findings = validate_requested_cli_behavior(root, task, files)
        assert findings == [], (task, findings)
        assert executed == [], (task, executed)


def test_cli_gate_still_validates_real_cli_script(monkeypatch, tmp_path):
    """Positive control: an actual executable CLI entrypoint with an
    ``if __name__ == "__main__"`` guard is still validated/executed."""
    from pedacito import runner
    from pedacito.loop.answer import validate_requested_cli_behavior
    root = _gate_proj(tmp_path)
    (root / "tools").mkdir()
    (root / "tools" / "cli.py").write_text(
        "import argparse\n\n\n"
        "def main():\n"
        "    parser = argparse.ArgumentParser(prog='cli')\n"
        "    parser.parse_args()\n"
        "    print('PEDACITO-CLI-OK')\n\n\n"
        "if __name__ == '__main__':\n"
        "    main()\n", encoding="utf-8")
    executed: list = []

    def fake_run(base, argv, timeout=8, **kwargs):
        executed.append((str(base), list(argv)))
        return {"ok": True, "stdout": "PEDACITO-CLI-OK\n", "stderr": "",
                "command": " ".join(argv), "exit_code": 0}

    monkeypatch.setattr(runner, "run_project_command", fake_run)
    task = ("Add a flag: the CLI `python tools/cli.py --help` must print "
            "exactly 'PEDACITO-CLI-OK'.")
    findings = validate_requested_cli_behavior(root, task, ["tools/cli.py"])
    assert executed, "a real CLI entrypoint must still be executed"
    assert findings == [], findings
    # And a genuinely broken script still produces a concrete finding.
    (root / "tools" / "broken.py").write_text(
        "raise NameError('boom')\n"
        "if __name__ == '__main__':\n"
        "    pass\n", encoding="utf-8")
    monkeypatch.setattr(runner, "run_project_command",
                        lambda base, argv, timeout=8, **kwargs: {
                            "ok": False, "exit_code": 1, "stdout": "",
                            "stderr": "Traceback ... NameError: boom",
                            "command": " ".join(argv)})
    findings = validate_requested_cli_behavior(
        root, "fix it: `python tools/broken.py` must run", ["tools/broken.py"])
    assert findings, "a failing real CLI script must still be reported"


def test_cli_gate_probe_disables_auto_background_and_filters_full_runner(
        monkeypatch, tmp_path):
    """Internal CLI probe must pass auto_background_after=0 (never detach a
    background job) and skip full test-suite runners without explicit --help."""
    from pedacito import runner
    from pedacito.loop.answer import validate_requested_cli_behavior
    root = _gate_proj(tmp_path)
    (root / "tools").mkdir()
    (root / "tools" / "cli.py").write_text(
        "import argparse\n\n\n"
        "def main():\n"
        "    parser = argparse.ArgumentParser(prog='cli')\n"
        "    parser.parse_args()\n"
        "    print('PEDACITO-CLI-OK')\n\n\n"
        "if __name__ == '__main__':\n"
        "    main()\n", encoding="utf-8")
    scripts = root / "scripts"
    scripts.mkdir()
    (scripts / "run_local_full_pytest.sh").write_text(
        "#!/usr/bin/env bash\necho FULL-SUITE-RAN\n", encoding="utf-8")
    executed: list = []

    def fake_run(base, argv, timeout=8, **kwargs):
        executed.append((list(argv), dict(kwargs), timeout))
        return {"ok": True, "stdout": "PEDACITO-CLI-OK\nusage: cli\n",
                "stderr": "", "command": " ".join(argv), "exit_code": 0}

    monkeypatch.setattr(runner, "run_project_command", fake_run)
    # Positive control: normal CLI probe runs with auto-background disabled.
    findings = validate_requested_cli_behavior(
        root, "Add a flag: the CLI `python tools/cli.py --help` must print "
        "'PEDACITO-CLI-OK'.", ["tools/cli.py"])
    assert findings == []
    assert len(executed) == 1
    argv, kwargs, timeout = executed[0]
    assert "--help" in argv and timeout == 8
    assert kwargs.get("auto_background_after") == 0
    # Negative control: full-suite runner without --help is skipped.
    executed.clear()
    findings = validate_requested_cli_behavior(
        root, "Run `scripts/run_local_full_pytest.sh --prepush`; the CLI "
        "must still work.", ["scripts/run_local_full_pytest.sh"])
    assert findings == []
    assert executed == [], executed
    # Explicit --help is allowed, still with auto-background disabled.
    executed.clear()
    findings = validate_requested_cli_behavior(
        root, "Run `scripts/run_local_full_pytest.sh --help`; the CLI must "
        "print usage.", ["scripts/run_local_full_pytest.sh"])
    assert findings == []
    assert len(executed) == 1
    assert "--help" in executed[0][0]
    assert executed[0][1].get("auto_background_after") == 0


# ---------------------------------------------------------------------------
# J3. GUI allow_subagents=true: task schema, delegation prompt, real
#     subagent_start through the engine path
# ---------------------------------------------------------------------------

def _delegation_cfg(tmp_path, *, allow_subagents=True):
    from pedacito import index as index_mod
    from pedacito.config import Config
    root = tmp_path / "subproj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("def alpha(x):\n    return x + 1\n",
                                       encoding="utf-8")
    cfg = Config()
    cfg.backup = False
    cfg.log_events = False
    cfg.log_sessions = True
    cfg.sources = {}
    cfg.active_profile = "qwen27_local"
    cfg.base_url = "http://127.0.0.1:8080/v1"
    cfg.model = "Qwen3-27B"
    cfg.allow_subagents = allow_subagents
    cfg.execution_mode = "two_phase"
    cfg.profiles = {
        "qwen27_local": {
            "model": "Qwen3-27B",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
            "aliases": ["Qwen 27B"],
        },
        "deepseek_strata": {
            "model": "DeepSeek-Flash",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
        },
    }
    cfg._root = str(root)
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx, cfg


def test_task_tool_schema_lists_profiles_and_delegation_rule(tmp_path):
    from pedacito import interleaved
    _root, _idx, cfg = _delegation_cfg(tmp_path)
    # The task tool is registered for delegating runs ...
    schemas = interleaved.build_tool_schemas(cfg, apply=True)
    names = [s.get("function", {}).get("name") for s in schemas]
    assert "task" in names, names
    task_schema = next(s for s in schemas
                       if s.get("function", {}).get("name") == "task")
    desc = task_schema["function"]["description"]
    # ... whose description lists the CONFIGURED profile names.
    assert "qwen27_local" in desc and "deepseek_strata" in desc
    # allow_subagents=false never registers the task tool.
    cfg.allow_subagents = False
    names = [s.get("function", {}).get("name")
             for s in interleaved.build_tool_schemas(cfg, apply=True)]
    assert "task" not in names
    # The system prompt carries the delegation rule for the task tool.
    cfg.allow_subagents = True
    prompt = interleaved.build_system_prompt(cfg, schemas, native=True)
    assert "task" in prompt.lower()
    assert re.search(r"(?i)delegat|subagent|sub-agent", prompt)


def test_gui_job_runner_applies_allow_subagents_opt(tmp_path):
    """The GUI job runner path applies the per-run allow_subagents option to
    the cloned run config (safe_mode still wins)."""
    from pedacito.gui import jobs as gui_jobs
    from pedacito.config import Config
    cfg = Config()
    cfg.allow_subagents = False
    gui_jobs._apply_run_capability_opts(cfg, {"allow_subagents": True})
    assert cfg.allow_subagents is True
    gui_jobs._apply_run_capability_opts(cfg, {"allow_subagents": False})
    assert cfg.allow_subagents is False
    # safe_mode overrides the delegation toggle (Invariant: zero weakening).
    cfg.safe_mode = True
    gui_jobs._apply_run_capability_opts(cfg, {"allow_subagents": True})
    assert cfg.allow_subagents is False
    # run_task records the opts on the job for the abort-persistence path.
    src = inspect.getsource(gui_jobs.run_task)
    assert "_run_opts" in src


class _CaptureBus:
    def __init__(self):
        self.events = []
        self.closed = False

    def emit(self, kind, **fields):
        self.events.append((str(kind), dict(fields)))

    def kinds(self):
        return [k for k, _ in self.events]


class _TwoPhaseDouble:
    """Scripted two-phase model double (chat_json + chat)."""

    def __init__(self, steps=(), replies=("done",)):
        self.steps = list(steps)
        self.replies = list(replies)
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        self.site = ""

    def chat_json(self, messages, schema, max_tokens, **kw):
        step = self.steps.pop(0) if self.steps else {"action": "done"}
        return {"reasoning": "r", **step}

    def chat(self, messages, max_tokens, stream=False, **kw):
        return self.replies.pop(0) if len(self.replies) > 1 \
            else self.replies[0]


def test_subagent_start_emitted_through_engine_path(tmp_path, monkeypatch):
    """Real engine path: the `task` tool dispatch runs a child through
    _run_prepared_child and emits subagent_start on the session bus (the same
    path the GUI job runner's loop uses). No event is faked."""
    from pedacito import session_ctx
    from pedacito.tools import execution as exec_tools
    root, idx, cfg = _delegation_cfg(tmp_path)
    cfg.allow_subagents = True
    bus = _CaptureBus()
    parent_client = _TwoPhaseDouble(
        steps=[{"action": "done"}], replies=["parent done"])
    child_client = _TwoPhaseDouble(
        steps=[{"action": "read", "file": "src/a.py", "start": 1, "end": 3},
               {"action": "done"}],
        replies=["src/a.py:1 defines alpha."])

    monkeypatch.setattr(
        exec_tools, "_create_profile_client",
        lambda base_cfg, *, parent_client=None: child_client)
    monkeypatch.setattr(exec_tools, "_verify_profile_client",
                        lambda client, *a, **k: "")

    sess = session_ctx.SessionContext(root=root, cfg=cfg, event_bus=bus,
                                      session_id="ses-parent", mode="task")
    with session_ctx.use_session(sess):
        out = exec_tools.tool_task_dispatch(
            idx, cfg, parent_client,
            {"role": "explore", "content": "what does alpha do?",
             "profile": "qwen27_local"})
    assert out.startswith("HELPER RESULT"), out
    assert "subagent_start" in bus.kinds(), bus.events
    start = next(f for k, f in bus.events if k == "subagent_start")
    assert start.get("role") == "explore"
    assert start.get("profile") == "qwen27_local"
    assert start.get("child_id")


def test_subagent_start_without_profile_reuses_parent_client(tmp_path):
    """Profile-less delegation still emits subagent_start (the coordinator's
    local profile is reused as the child client boundary)."""
    from pedacito import session_ctx
    from pedacito.tools import execution as exec_tools
    root, idx, cfg = _delegation_cfg(tmp_path)
    cfg.allow_subagents = True
    bus = _CaptureBus()
    client = _TwoPhaseDouble(
        steps=[{"action": "read", "file": "src/a.py", "start": 1, "end": 3},
               {"action": "done"}],
        replies=["alpha returns x + 1"])
    sess = session_ctx.SessionContext(root=root, cfg=cfg, event_bus=bus,
                                      session_id="ses-parent2", mode="task")
    with session_ctx.use_session(sess):
        out = exec_tools.tool_task_dispatch(
            idx, cfg, client, {"role": "explore",
                               "content": "inspect src/a.py"})
    assert out.startswith("HELPER RESULT"), out
    assert "subagent_start" in bus.kinds(), bus.events


# ---------------------------------------------------------------------------
# J4. aborted-run assistant turns persisted (budget stops, no duplicates)
# ---------------------------------------------------------------------------

def test_budget_abort_stop_reason_classification():
    from pedacito.gui import jobs as gui_jobs
    f = gui_jobs._budget_abort_stop_reason
    assert f("run stopped: budget_stop reached") == "budget_stop"
    assert f("max_minutes exhausted") == "budget_stop"
    assert f("output tokens >= max_task_completion_tokens=1000") \
        == "max_task_completion_tokens"
    assert f("calls >= max_total_model_calls=50") == "max_total_model_calls"
    assert f("all good") == ""


def test_aborted_run_assistant_turn_persisted(tmp_path, clean_gui_state):
    """A run aborted on a budget stop still persists its partial assistant
    turn into sessions.db with tokens/cost/stop_reason (STATE mirror path)."""
    from pedacito import session_store
    from pedacito.gui import jobs as gui_jobs
    state = gui_core.STATE
    root = _proj(tmp_path)
    saved_root = state.root
    state.root = str(root)
    try:
        state.new_thread()
        state.add_message("user", "refactor the helper and run pytest")
        # Simulate the abort finalization the job runner performs.
        job = SimpleNamespace(
            stop_reason="budget_stop",
            client=SimpleNamespace(stats={
                "prompt_tokens": 120, "completion_tokens": 45,
                "cost": 0.0031, "calls": 2}),
            _feed=None,
        )
        mid = gui_jobs._finalize_aborted_assistant(
            state, job, text="partial answer before the budget stop",
            stop_reason="budget_stop",
            stats={"tokens_in": 120, "tokens_out": 45, "cost": 0.0031},
            extra={"kind": "result", "level": "warn"})
        assert mid, "no assistant turn was finalized"
        state.save_active_thread(force=True)

        with session_store.SessionStore(root) as store:
            sessions = store.list_sessions(mode="gui", limit=10)
            assert sessions, "no mirrored GUI session"
            turns = store.list_turns(sessions[0].session_id)
            assistants = [t for t in turns if t.role == "assistant"]
            assert len(assistants) == 1, [t.content for t in assistants]
            turn = assistants[0]
            assert turn.tokens_in == 120
            assert turn.tokens_out == 45
            assert turn.cost_usd > 0
            assert turn.stop_reason == "budget_stop"
            # Idempotent: finalizing again + mirroring never duplicates.
            mid2 = gui_jobs._finalize_aborted_assistant(
                state, job, text="partial answer before the budget stop",
                stop_reason="budget_stop",
                stats={"tokens_in": 120, "tokens_out": 45, "cost": 0.0031})
            assert mid2 == mid
            state.save_active_thread(force=True)
            turns = store.list_turns(sessions[0].session_id)
            assistants = [t for t in turns if t.role == "assistant"]
            assert len(assistants) == 1
    finally:
        state.root = saved_root


def test_normal_run_assistant_turn_not_duplicated(tmp_path,
                                                  clean_gui_state):
    """A normal (non-aborted) run mirrors exactly one assistant turn, even
    when the mirror runs twice."""
    from pedacito import session_store
    state = gui_core.STATE
    root = _proj(tmp_path)
    saved_root = state.root
    state.root = str(root)
    try:
        state.new_thread()
        state.add_message("user", "normal task")
        state.add_message("assistant", "finished normally", kind="result",
                          stats={"tokens_in": 10, "tokens_out": 5,
                                 "cost": 0.001})
        state.save_active_thread(force=True)
        state.save_active_thread(force=True)
        with session_store.SessionStore(root) as store:
            sessions = store.list_sessions(mode="gui", limit=10)
            turns = store.list_turns(sessions[0].session_id)
            assistants = [t for t in turns if t.role == "assistant"]
            assert len(assistants) == 1
            assert assistants[0].content == "finished normally"
    finally:
        state.root = saved_root


# ---------------------------------------------------------------------------
# K. mini-dogfooding: static contracts, live mobile check, no scratch
# ---------------------------------------------------------------------------

def test_no_tmp_home_scratch_in_repo():
    """Tests must use tmp_path; the repo never grows a .tmp_home scratch."""
    assert not (ROOT / ".tmp_home").exists()


def test_mobile_preconfirm_static_dom_contract():
    """The pre-confirmation panel renders every binding field and the exact
    request/target/diff/consequences/spend rows before any confirm."""
    perm = (STATIC / "views" / "permission.js").read_text(encoding="utf-8")
    assert "mobilePreconfirm" in perm
    assert "preconfirmBlock" in perm
    assert "'data-preconfirm'" in perm
    # Every labelled row resolves its own i18n key.
    for field in ("request", "target", "session", "diff", "consequences",
                  "max_spend"):
        assert f"gui.mobile.preconfirm.{field}" in perm, field
    # The decision POST carries the full binding (revision, grant id, nonce).
    assert "device_grant_id" in perm
    assert "nonce" in perm
    assert "revision" in perm
    # Stale/replay refusals surface honestly and never retry silently.
    assert "gui.perm.stale_revision" in perm
    assert "gui.perm.refused_403" in perm
    assert "_status === 409" in perm or "_status===409" in perm
    assert "_status === 403" in perm or "_status===403" in perm


@requires_pw
def test_mobile_lock_banner_disables_mutating_controls(remote,
                                                       clean_gui_state):
    """Live check: the mobile shell renders the pre-confirmation panel for a
    pending permission, shows the honest lock banner on a locked host, and
    fires zero mutating requests while locked (no offline approval queue)."""
    from playwright.sync_api import sync_playwright

    client, manager, port = remote
    code = manager.pairing.issue_code()
    base = f"http://127.0.0.1:{port}"

    # Park a real GUI permission waiter with a rich pre-confirmation payload.
    waiter: dict = {}

    def worker():
        waiter["result"] = gui_core.STATE.request_permission({
            "category": "mode_escalation",
            "action_summary": "write: `src/a.py`",
            "detail": "src/a.py",
            "key": "allow_write:write:src/a.py",
            "setting_key": "allow_write",
            "project_root": "/tmp/whatever",
            "target_path": "src/a.py",
            "diff_preview": "@@ -1 +1 @@\n-old\n+new\n",
            "risk_level": "medium",
        })

    wthread = threading.Thread(target=worker, daemon=True)
    wthread.start()
    pending = None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        pending = gui_core.STATE.pending_permission
        if pending:
            break
        time.sleep(0.02)
    assert pending and pending.get("id"), "permission never parked"
    pid = pending["id"]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 375, "height": 812})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        try:
            page.goto(base + "/?pair=" + code, wait_until="domcontentloaded",
                      timeout=20000)
            page.wait_for_function(
                "() => window.PDC && PDC.remote && "
                "(PDC.remote.token || PDC.remote.csrf)", timeout=20000)
            page.wait_for_selector("#mobileShell", timeout=15000)
            # The pending permission surfaces the pre-confirmation panel with
            # the exact request, target and diff rows before any confirm.
            page.wait_for_selector("#mobilePreconfirm", timeout=20000)
            preconfirm_text = page.inner_text("#mobilePreconfirm")
            assert "write: `src/a.py`" in preconfirm_text, preconfirm_text
            assert "src/a.py" in preconfirm_text
            assert "@@ -1 +1 @@" in preconfirm_text, preconfirm_text
            # Answer the waiter so the modal clears.
            gui_core.STATE.decide_permission(pid, "deny")
            wthread.join(5)
            page.wait_for_selector("#mobilePreconfirm",
                                   state="detached", timeout=20000)
            # A stale in-flight state poll can re-open the modal for a beat;
            # dismiss anything that lingers before touching the shell.
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if page.locator(".overlay").count() == 0:
                    break
                page.keyboard.press("Escape")
                page.wait_for_timeout(200)
            page.wait_for_timeout(300)

            # Lock the host: the lock banner appears on the next probe.
            assert manager.set_host_locked(True) is True
            page.click("#mobileTab-session")
            page.wait_for_selector("#mobileLockBanner", timeout=15000)
            banner_text = page.inner_text("#mobileLockBanner")
            assert "host computer is locked" in banner_text, banner_text

            # While locked, cycling every tab + refresh fires NO mutating
            # request at all (read-only probes only; never an offline queue).
            requests_seen: list = []
            page.on("request",
                    lambda r: requests_seen.append((r.method, r.url)))
            for tab in ("inbox", "review", "session"):
                page.click(f"#mobileTab-{tab}")
                page.wait_for_timeout(350)
            clicked = False
            for _attempt in range(3):
                try:
                    page.click("#mobileRefresh", timeout=5000)
                    clicked = True
                    break
                except Exception:
                    # A lingering modal intercepts the click: dismiss it.
                    for _ in range(5):
                        if page.locator(".overlay").count() == 0:
                            break
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(200)
            assert clicked, "the refresh control stayed unreachable"
            page.wait_for_timeout(500)
            methods = {m for m, _url in requests_seen}
            assert methods <= {"GET", "HEAD", "OPTIONS"}, requests_seen
            manager.set_host_locked(False)
            assert not errors, errors
        finally:
            manager.set_host_locked(False)
            if gui_core.STATE.pending_permission:
                gui_core.STATE.decide_permission(
                    gui_core.STATE.pending_permission["id"], "deny")
            browser.close()