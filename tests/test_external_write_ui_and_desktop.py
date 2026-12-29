"""WP-8503: 2-Tier Desktop Launch, GUI/TUI/RPC External-Write & Local-Service Prompts.

Covers:
1. Clean 2-tier launch model in `pedacito.gui.desktop` & `pedacito.gui.server`
   (no `find_app_mode_browser` / `launch_app_mode` / `--app=` browser tier).
2. GUI `State` permission payload forwarding (`diff_preview`, `target_path`,
   `always_allow_blocked`, `always_allow_block_reason`, `service_ports`,
   `service_cli`), `decide_permission` / `/api/permission/decide` (`allow_session`),
   denylist persistence refusal, taint quarantine enforcement, and no wildcards.
3. TUI `_permission_hook` diff preview, `[y]/[s]/[w]/[n]` choices, blocked-path
   refusal, and `CAT_LOCAL_SERVICE` scoping (no `external_write:*` or
   `local_service:*` wildcards).
4. RPC `_permission_request` payload forwarding and grant/persistence rules.
5. Static DOM/CSS assertions on `pedacito/gui/static/app.js` & `app.css`.
"""
from __future__ import annotations

import io
import queue
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from pedacito import config as config_mod  # noqa: E402
from pedacito import rpc, security, session_ctx  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core as gui_core  # noqa: E402
from pedacito.gui import desktop as desktop_mod  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402


class _FakeClient:
    def cancel(self):
        return None


class _DummyServer:
    server_address = ("127.0.0.1", 8756)

    def serve_forever(self):
        return None

    def shutdown(self):
        return None

    def server_close(self):
        return None


def _run_with_gui_decision(state: gui_core.State, info: dict, decision: str,
                           timeout: float = 5.0) -> tuple[tuple[bool, str], dict]:
    import contextvars
    out: dict[str, tuple[bool, str]] = {}
    ctx_copy = contextvars.copy_context()

    def run():
        out["res"] = ctx_copy.run(state.request_permission, info)

    t = threading.Thread(target=run)
    t.start()
    deadline = time.monotonic() + timeout
    while state.pending_permission is None and time.monotonic() < deadline:
        time.sleep(0.01)
    pending = dict(state.pending_permission or {})
    assert pending, "GUI state did not expose pending_permission"
    ok, detail = state.decide_permission(pending["id"], decision)
    assert ok is True, detail
    t.join(timeout)
    assert not t.is_alive()
    return out["res"], pending


# ------------------------------------------------------- 1. 2-tier desktop ---

def test_2tier_desktop_retires_app_mode_and_uses_2_tiers(monkeypatch):
    assert not hasattr(desktop_mod, "find_app_mode_browser")
    assert not hasattr(desktop_mod, "launch_app_mode")
    assert not hasattr(desktop_mod, "_is_loopback_url")
    assert "find_app_mode_browser" not in desktop_mod.__all__
    assert "launch_app_mode" not in desktop_mod.__all__

    # Tier 1: native PySide6
    monkeypatch.setattr(desktop_mod, "desktop_available", lambda: (True, ""))
    monkeypatch.setattr(desktop_mod, "launch", lambda *a, **k: "started")
    t1 = desktop_mod.launch_desktop(_DummyServer(), "http://127.0.0.1:8756/")
    assert t1 == {
        "tier": 1, "native": True, "opened": True, "blocking": True, "reason": "",
    }

    # Tier 2: missing PySide6 or explicit --browser
    monkeypatch.setattr(desktop_mod, "desktop_available",
                        lambda: (False, "PySide6 missing"))
    t2 = desktop_mod.launch_desktop(_DummyServer(), "http://127.0.0.1:8756/")
    assert t2 == {
        "tier": 2, "native": False, "opened": False, "blocking": False,
        "reason": "PySide6 missing",
    }

    t2_browser = desktop_mod.launch_desktop(
        _DummyServer(), "http://127.0.0.1:8756/", browser_only=True)
    assert t2_browser == {
        "tier": 2, "native": False, "opened": False, "blocking": False,
        "reason": "explicit --browser",
    }


def test_server_run_tier2_opens_standard_browser_unless_no_open(monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(gui_server, "create_server", lambda port=0: _DummyServer())
    monkeypatch.setattr(gui_server, "install_tee", lambda: None)
    monkeypatch.setattr(gui_server, "uninstall_tee", lambda orig: None)
    monkeypatch.setattr(gui_server, "install_runner", lambda: None)
    monkeypatch.setattr(gui_server, "uninstall_runner", lambda: None)
    monkeypatch.setattr(gui_server, "install_permission_broker", lambda: None)
    monkeypatch.setattr(gui_server, "uninstall_permission_broker", lambda: None)
    monkeypatch.setattr(gui_server.update_mod, "check_for_update_async", lambda **k: None)
    monkeypatch.setattr(gui_server.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(desktop_mod, "launch_desktop", lambda *a, **k: {
        "tier": 2, "native": False, "opened": False, "blocking": False,
        "reason": "PySide6 missing",
    })

    gui_server.run(port=0, open_browser=True, browser_only=False)
    assert len(opened) == 1
    opened.clear()
    gui_server.run(port=0, open_browser=False, browser_only=False)
    assert opened == []


# ---------------------------------------------- 2. GUI backend permission ---

def test_gui_external_write_forwards_fields_and_decisions(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()
    target_a = ext / "app.conf"
    target_b = ext / "other.conf"

    state = gui_core.State("test-gui-ext-write", load_global_threads=False)
    state.root = proj

    info_a = {
        "category": security.CAT_EXTERNAL_WRITE,
        "action_summary": "Approve external write to app.conf",
        "detail": f"{target_a}\n\n+key=1",
        "risk_level": "high",
        "reason": "writing outside the project root requires approval",
        "key": str(ext),
        "project_root": str(proj),
        "diff_preview": "--- a/app.conf\n+++ b/app.conf\n@@ -1 +1 @@\n-key=0\n+key=1\n",
        "target_path": str(target_a),
        "always_allow_blocked": False,
        "always_allow_block_reason": "",
    }

    # allow_once does NOT add folder to session/run grants
    res, pending = _run_with_gui_decision(state, info_a, "allow_once")
    assert res == (True, "")
    assert pending["diff_preview"].startswith("--- a/app.conf")
    assert pending["target_path"] == str(target_a)
    assert pending["always_allow_blocked"] is False
    assert (security.CAT_EXTERNAL_WRITE, str(ext)) not in state.run_allow
    assert (security.CAT_EXTERNAL_WRITE, str(ext)) not in state.session_allow

    # allow_session caches folder (never wildcard) so sibling file auto-approves
    res, _ = _run_with_gui_decision(state, info_a, "allow_session")
    assert res == (True, "")
    assert (security.CAT_EXTERNAL_WRITE, "*") not in state.session_allow
    assert (security.CAT_EXTERNAL_WRITE, str(ext)) in state.session_allow
    assert state.request_permission({
        **info_a,
        "target_path": str(target_b),
    }) == (True, "")

    # Taint quarantine bypasses cached folder grant and forces a prompt
    ctx = session_ctx.SessionContext(session_id="s-taint", root=proj)
    ctx.taint.quarantined = True
    with session_ctx.use_session(ctx):
        res_tainted, _ = _run_with_gui_decision(
            state, {**info_a, "target_path": str(target_b)}, "deny")
        assert res_tainted[0] is False

    # allow_always persists via save_trusted_external_write_root
    state2 = gui_core.State("test-gui-ext-always", load_global_threads=False)
    state2.root = proj
    res2, _ = _run_with_gui_decision(state2, info_a, "allow_always")
    assert res2 == (True, "")
    persisted = security.load_trusted_external_write_roots(proj)
    assert [p.resolve() for p in persisted] == [ext.resolve()]


def test_gui_external_write_blocks_persistence_on_denylisted_path(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    ssh_cfg = Path.home() / ".ssh" / "config"
    state = gui_core.State("test-gui-blocked", load_global_threads=False)
    state.root = proj

    info = {
        "category": security.CAT_EXTERNAL_WRITE,
        "action_summary": "Approve external write",
        "detail": str(ssh_cfg),
        "risk_level": "high",
        "key": str(ssh_cfg),
        "project_root": str(proj),
        "diff_preview": "+Host *\n",
        "target_path": str(ssh_cfg),
        "always_allow_blocked": True,
        "always_allow_block_reason": "credential / keychain / critical system directory",
    }
    res, pending = _run_with_gui_decision(state, info, "allow_always")
    assert res == (True, "")
    assert pending["always_allow_blocked"] is True
    assert "credential" in pending["always_allow_block_reason"]
    assert security.load_trusted_external_write_roots(proj) == ()
    assert (security.CAT_EXTERNAL_WRITE, str(ssh_cfg)) not in state.session_allow
    assert (security.CAT_EXTERNAL_WRITE, str(ssh_cfg)) not in state.run_allow

    # allow_session is also refused from caching on blocked paths
    res2, _ = _run_with_gui_decision(state, info, "allow_session")
    assert res2 == (True, "")
    assert (security.CAT_EXTERNAL_WRITE, str(ssh_cfg)) not in state.session_allow


def test_gui_local_service_scopes_key_and_records_ports(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    state = gui_core.State("test-gui-svc", load_global_threads=False)
    state.root = proj

    info = {
        "category": security.CAT_LOCAL_SERVICE,
        "action_summary": "Access local service CLI `lemonade` (loopback port 13305)",
        "detail": "lemonade status",
        "risk_level": "high",
        "key": "local_service:lemonade:13305",
        "project_root": str(proj),
        "service_ports": (13305,),
        "service_cli": "lemonade",
    }
    res, pending = _run_with_gui_decision(state, info, "allow_session")
    assert res == (True, "")
    assert pending["service_ports"] == [13305]
    assert pending["service_cli"] == "lemonade"
    assert state.active_local_service_ports() == (13305,)
    assert (security.CAT_LOCAL_SERVICE, "local_service:lemonade:13305") in state.session_allow
    assert (security.CAT_LOCAL_SERVICE, "*") not in state.session_allow
    assert (security.CAT_LOCAL_SERVICE, "local_service:*") not in state.session_allow

    # Cached grant applies when not tainted
    assert state.request_permission(info) == (True, "")

    # Taint quarantine blocks cached local_service grant
    ctx = session_ctx.SessionContext(session_id="s-svc-taint", root=proj)
    ctx.taint.quarantined = True
    with session_ctx.use_session(ctx):
        res_tainted, _ = _run_with_gui_decision(state, info, "deny")
        assert res_tainted[0] is False


def test_gui_route_permission_decide_accepts_allow_session(monkeypatch):
    from pedacito.gui import routes

    decide_handler = dict(
        (path, fn) for method, path, fn in routes.ROUTE_DEFS if method == "POST"
    )["/api/permission/decide"]

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui_core.STATE, "decide_permission",
        lambda pid, dec, session_id=None: (calls.append((pid, dec)), (True, ""))[1],
    )
    code, body = decide_handler({}, {"id": "perm-1", "decision": "allow_session"})
    assert code == 200
    assert body["ok"] is True
    assert calls == [("perm-1", "allow_session")]


# ---------------------------------------------- 3. TUI permission prompts ---

def test_tui_external_write_choices_and_blocked_path(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()
    target = ext / "settings.json"

    # [s] caches folder (never wildcard)
    out_s = io.StringIO()
    sess_s = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                        stdin=io.StringIO("s\n"), stdout=out_s)
    try:
        allowed, _ = security.request_permission(
            security.CAT_EXTERNAL_WRITE, "Approve external write",
            detail=str(target), key=str(ext), project_root=str(proj),
            diff_preview="--- a/settings.json\n+++ b/settings.json\n-old\n+new\n",
            target_path=str(target), always_allow_blocked=False)
        assert allowed is True
        assert str(ext) in sess_s._external_write_allows
        assert "external_write:*" not in sess_s._session_allows
        rendered = out_s.getvalue()
        # The transcript wraps at the terminal width (80 cols); a long Windows
        # temp path can split across lines, so compare against the unwrapped
        # text and also check the leaf name survives in the raw render.
        unwrapped = re.sub(r"\s+", "", rendered)
        assert str(target) in unwrapped
        assert target.name in rendered
        assert "[w]AlwaysAllowFolder" in unwrapped
    finally:
        sess_s.close()

    # [w] persists via save_trusted_external_write_root
    out_w = io.StringIO()
    sess_w = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                        stdin=io.StringIO("w\n"), stdout=out_w)
    try:
        allowed, _ = security.request_permission(
            security.CAT_EXTERNAL_WRITE, "Approve external write",
            detail=str(target), key=str(ext), project_root=str(proj),
            diff_preview="+new\n", target_path=str(target),
            always_allow_blocked=False)
        assert allowed is True
        persisted = security.load_trusted_external_write_roots(proj)
        assert [p.resolve() for p in persisted] == [ext.resolve()]
    finally:
        sess_w.close()

    # WP11: protected host paths are refused outright before any TUI prompt,
    # grant, or Always-Allow consideration (~/.ssh/config can never prompt).
    ssh_target = Path.home() / ".ssh" / "config"
    out_blk = io.StringIO()
    sess_blk = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                          stdin=io.StringIO("w\n"), stdout=out_blk)
    try:
        allowed, msg = security.request_permission(
            security.CAT_EXTERNAL_WRITE, "Approve external write",
            detail=str(ssh_target), key=str(ssh_target), project_root=str(proj),
            diff_preview="+Host *\n", target_path=str(ssh_target),
            always_allow_blocked=True,
            always_allow_block_reason="SSH keys/config")
        assert allowed is False
        assert msg.startswith("ERROR:")
        assert "protected system path" in msg
        assert "refused outright" in msg
        rendered_blk = out_blk.getvalue()
        assert "[w]" not in rendered_blk
        assert "Permission Required" not in rendered_blk
        assert str(ssh_target) not in sess_blk._external_write_allows
        assert str(ssh_target) not in sess_blk._session_allows
        persisted_after = security.load_trusted_external_write_roots(proj)
        assert [p.resolve() for p in persisted_after] == [ext.resolve()]
    finally:
        sess_blk.close()


def test_tui_local_service_prompt_scopes_without_wildcard(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    out = io.StringIO()
    sess = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                      stdin=io.StringIO("s\n"), stdout=out)
    try:
        allowed, _ = security.request_permission(
            security.CAT_LOCAL_SERVICE, "Access local service",
            detail="lemonade status", key="local_service:lemonade:13305",
            project_root=str(proj), service_ports=(13305,),
            service_cli="lemonade")
        assert allowed is True
        assert "local_service:lemonade:13305" in sess._local_service_allows
        assert 13305 in sess._local_service_ports
        assert "local_service:*" not in sess._session_allows
        rendered = out.getvalue()
        assert "lemonade" in rendered
        assert "localhost:13305" in rendered
    finally:
        sess.close()


# ---------------------------------------------- 4. RPC permission prompts ---

def test_rpc_external_write_and_local_service(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()
    target = ext / "cfg.toml"

    emitted: list[dict] = []
    always_calls: list[tuple] = []

    class _FakeOut:
        def emit(self, obj):
            emitted.append(obj)

        def close(self):
            return None

    srv = rpc.RpcServer(
        run=lambda *a, **k: SimpleNamespace(ok=True),
        explain=lambda *a, **k: "",
        status=lambda: {},
        switch=lambda *a, **k: {},
        input_stream=io.StringIO(""),
        output=_FakeOut(),
        always_apply=lambda *a: always_calls.append(a),
    )

    # 1) External write: allow_always persists when unblocked
    def answer_later(decision: str):
        deadline = time.monotonic() + 5.0
        while not srv._perm and time.monotonic() < deadline:
            time.sleep(0.01)
        rid = next(iter(srv._perm))
        with srv._mu:
            srv._perm[rid]["decision"] = decision
            srv._perm[rid]["event"].set()

    t = threading.Thread(target=answer_later, args=("allow_always",))
    t.start()
    allowed, _ = srv._permission_request({
        "category": security.CAT_EXTERNAL_WRITE,
        "key": str(ext),
        "project_root": str(proj),
        "diff_preview": "-a=1\n+a=2\n",
        "target_path": str(target),
        "always_allow_blocked": False,
        "always_allow_block_reason": "",
    })
    t.join(5.0)
    assert allowed is True
    assert emitted[-1]["diff_preview"] == "-a=1\n+a=2\n"
    assert emitted[-1]["target_path"] == str(target)
    assert [p.resolve() for p in security.load_trusted_external_write_roots(proj)] == [
        ext.resolve()
    ]

    # 2) Local service: allow_session records ports, never calls _always_apply
    t2 = threading.Thread(target=answer_later, args=("allow_session",))
    t2.start()
    allowed2, _ = srv._permission_request({
        "category": security.CAT_LOCAL_SERVICE,
        "key": "local_service:lemonade:13305",
        "detail": "lemonade status",
        "project_root": str(proj),
        "service_ports": (13305,),
        "service_cli": "lemonade",
    })
    t2.join(5.0)
    assert allowed2 is True
    assert emitted[-1]["service_ports"] == [13305]
    assert emitted[-1]["service_cli"] == "lemonade"
    assert srv.active_local_service_ports() == (13305,)
    assert always_calls == []


def test_rpc_permission_decision_echoes_request_context(tmp_path, monkeypatch):
    """Regression: the permission_decision event must retain the request's
    diff/target/service context so clients inspecting the latest frame still
    see what was approved."""
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()
    target = ext / "cfg.toml"
    emitted: list[dict] = []

    class _FakeOut:
        def emit(self, obj):
            emitted.append(obj)

        def close(self):
            return None

    srv = rpc.RpcServer(
        run=lambda *a, **k: SimpleNamespace(ok=True),
        explain=lambda *a, **k: "",
        status=lambda: {},
        switch=lambda *a, **k: {},
        input_stream=io.StringIO(""),
        output=_FakeOut(),
    )

    def answer_later(decision: str):
        deadline = time.monotonic() + 5.0
        while not srv._perm and time.monotonic() < deadline:
            time.sleep(0.01)
        rid = next(iter(srv._perm))
        with srv._mu:
            srv._perm[rid]["decision"] = decision
            srv._perm[rid]["event"].set()

    t = threading.Thread(target=answer_later, args=("allow_once",))
    t.start()
    allowed, _ = srv._permission_request({
        "category": security.CAT_EXTERNAL_WRITE,
        "key": str(ext),
        "project_root": str(proj),
        "diff_preview": "-a=1\n+a=2\n",
        "target_path": str(target),
        "always_allow_blocked": False,
        "always_allow_block_reason": "",
    })
    t.join(5.0)
    assert allowed is True
    assert emitted[-1]["kind"] == "permission_decision"
    assert emitted[-1]["diff_preview"] == "-a=1\n+a=2\n"
    assert emitted[-1]["target_path"] == str(target)

    emitted.clear()
    t2 = threading.Thread(target=answer_later, args=("allow_session",))
    t2.start()
    allowed2, _ = srv._permission_request({
        "category": security.CAT_LOCAL_SERVICE,
        "key": "local_service:lemonade:13305",
        "detail": "lemonade status",
        "project_root": str(proj),
        "service_ports": (13305,),
        "service_cli": "lemonade",
    })
    t2.join(5.0)
    assert allowed2 is True
    assert emitted[-1]["kind"] == "permission_decision"
    assert emitted[-1]["service_ports"] == [13305]
    assert emitted[-1]["service_cli"] == "lemonade"


# -------------------------- 4b. Security active grant provider wiring ---

def test_gui_session_grants_visible_via_security_and_cleared(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()
    target = ext / "app.conf"

    prev_hook = security.permission_handler()
    state = gui_core.REGISTRY.default()
    with state.lock:
        orig_root = state.root
        orig_run = set(state.run_allow)
        orig_sess = set(state.session_allow)
        orig_ports = set(state.local_service_ports)
    try:
        state.root = proj
        state.run_allow.clear()
        state.session_allow.clear()
        state.local_service_ports.clear()

        gui_core.install_permission_broker()
        assert security.active_external_write_roots() == ()
        assert security.active_local_service_ports() == ()

        res_w, _ = _run_with_gui_decision(state, {
            "category": security.CAT_EXTERNAL_WRITE,
            "action_summary": "Approve external write",
            "detail": str(target),
            "key": str(ext),
            "project_root": str(proj),
            "diff_preview": "+x=1\n",
            "target_path": str(target),
            "always_allow_blocked": False,
        }, "allow_session")
        assert res_w == (True, "")
        assert security.active_external_write_roots() == (ext.resolve(),)
        assert ext.resolve() in security.collect_external_write_roots(Config(), proj)

        res_p, _ = _run_with_gui_decision(state, {
            "category": security.CAT_LOCAL_SERVICE,
            "action_summary": "Access local service",
            "detail": "lemonade status",
            "key": "local_service:lemonade:13305",
            "project_root": str(proj),
            "service_ports": (13305,),
            "service_cli": "lemonade",
        }, "allow_session")
        assert res_p == (True, "")
        assert security.active_local_service_ports() == (13305,)

        gui_core.uninstall_permission_broker()
        assert security.active_external_write_roots() == ()
        assert security.active_local_service_ports() == ()
    finally:
        security.install_permission_hook(prev_hook)
        with state.lock:
            state.root = orig_root
            state.run_allow = orig_run
            state.session_allow = orig_sess
            state.local_service_ports = orig_ports


def test_tui_session_grants_visible_via_security_and_cleared(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()
    target = ext / "settings.json"

    prev_hook = security.permission_handler()
    security.install_permission_hook(None)
    sess = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                      stdin=io.StringIO("s\ns\n"), stdout=io.StringIO())
    try:
        assert security.active_external_write_roots() == ()
        assert security.active_local_service_ports() == ()

        allowed_w, _ = security.request_permission(
            security.CAT_EXTERNAL_WRITE, "Approve external write",
            detail=str(target), key=str(ext), project_root=str(proj),
            diff_preview="+new\n", target_path=str(target),
            always_allow_blocked=False)
        assert allowed_w is True
        assert security.active_external_write_roots() == (ext.resolve(),)
        assert ext.resolve() in security.collect_external_write_roots(Config(), proj)

        allowed_p, _ = security.request_permission(
            security.CAT_LOCAL_SERVICE, "Access local service",
            detail="lemonade status", key="local_service:lemonade:13305",
            project_root=str(proj), service_ports=(13305,),
            service_cli="lemonade")
        assert allowed_p is True
        assert security.active_local_service_ports() == (13305,)
    finally:
        sess.close()
    try:
        assert security.active_external_write_roots() == ()
        assert security.active_local_service_ports() == ()
    finally:
        security.install_permission_hook(prev_hook)


def test_rpc_session_grants_visible_via_security_and_cleared(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()
    target = ext / "cfg.toml"

    class _QueueIn:
        def __init__(self) -> None:
            self._q: queue.Queue[str] = queue.Queue()

        def readline(self) -> str:
            return self._q.get()

        def close(self) -> None:
            self._q.put("")

    class _FakeOut:
        def emit(self, _obj):
            return None

        def close(self):
            return None

    q_in = _QueueIn()
    srv = rpc.RpcServer(
        run=lambda *a, **k: SimpleNamespace(ok=True),
        explain=lambda *a, **k: "",
        status=lambda: {},
        switch=lambda *a, **k: {},
        input_stream=q_in,
        output=_FakeOut(),
    )
    prev_hook = security.permission_handler()
    security.install_permission_hook(None)
    serve_thread = threading.Thread(target=srv.serve, daemon=True)
    serve_thread.start()
    try:
        assert srv.wait_ready(5.0)
        assert security.active_external_write_roots() == ()
        assert security.active_local_service_ports() == ()

        def answer_later(decision: str):
            deadline = time.monotonic() + 5.0
            while not srv._perm and time.monotonic() < deadline:
                time.sleep(0.01)
            rid = next(iter(srv._perm))
            with srv._mu:
                srv._perm[rid]["decision"] = decision
                srv._perm[rid]["event"].set()

        t1 = threading.Thread(target=answer_later, args=("allow_session",))
        t1.start()
        ok_w, _ = security.request_permission(
            security.CAT_EXTERNAL_WRITE, "Approve external write",
            detail=str(target), key=str(ext), project_root=str(proj),
            diff_preview="+a=2\n", target_path=str(target),
            always_allow_blocked=False)
        t1.join(5.0)
        assert ok_w is True
        assert security.active_external_write_roots() == (ext.resolve(),)
        assert ext.resolve() in security.collect_external_write_roots(Config(), proj)

        t2 = threading.Thread(target=answer_later, args=("allow_session",))
        t2.start()
        ok_p, _ = security.request_permission(
            security.CAT_LOCAL_SERVICE, "Access local service",
            detail="lemonade status", key="local_service:lemonade:13305",
            project_root=str(proj), service_ports=(13305,),
            service_cli="lemonade")
        t2.join(5.0)
        assert ok_p is True
        assert security.active_local_service_ports() == (13305,)
    finally:
        q_in.close()
        serve_thread.join(5.0)
    try:
        assert not serve_thread.is_alive()
        assert security.active_external_write_roots() == ()
        assert security.active_local_service_ports() == ()
    finally:
        security.install_permission_hook(prev_hook)


def test_security_active_grant_providers_defense_in_depth_and_clear(tmp_path):
    ok_dir = tmp_path / "ok_ext"
    ok_dir.mkdir()
    ssh_dir = Path.home() / ".ssh"

    prev_hook = security.permission_handler()
    try:
        def dummy_hook(_info):
            return False, security.DENIED_MESSAGE

        security.set_permission_handler(dummy_hook)
        security.set_active_grant_providers(
            external_write_roots=lambda: [ok_dir, ssh_dir, Path("/"), "relative/path"],
            local_service_ports=lambda: [13305, 0, -1, 70000, True, "8080", 13305],
        )
        assert security.active_external_write_roots() == (ok_dir.resolve(),)
        assert security.active_local_service_ports() == (13305,)

        security.set_permission_handler(None)
        assert security.active_external_write_roots() == ()
        assert security.active_local_service_ports() == ()
    finally:
        security.install_permission_hook(prev_hook)


# ------------------------------------------- 5. Static frontend DOM/CSS ---

def test_gui_static_renders_external_write_diff_and_local_service():
    app_js = (ROOT / "pedacito" / "gui" / "static" / "app.js").read_text(
        encoding="utf-8")
    perm_js = (
        ROOT / "pedacito" / "gui" / "static" / "views" / "permission.js"
    ).read_text(encoding="utf-8")
    app_css = (ROOT / "pedacito" / "gui" / "static" / "app.css").read_text(
        encoding="utf-8")

    assert "./views/permission.js" in app_js
    assert "PDC.decidePermission = decidePermission" in app_js
    assert "syncPermissionModal(s)" in app_js

    for needle in (
        "external_write: 'External File Write'",
        "local_service: 'Local Service Access'",
        "function renderPermDiff(",
        "pp.diff_preview",
        "pp.target_path",
        "pp.always_allow_blocked",
        "pp.always_allow_block_reason",
        "pp.service_ports",
        "pp.service_cli",
        "Allow This Edit",
        "Allow Folder for Session",
        "Always Allow Folder",
        "Allow for Session",
        "'allow_session'",
    ):
        assert needle in perm_js, f"views/permission.js missing {needle!r}"

    # Pure DOM rendering: never use innerHTML in permission rendering
    perm_slice = perm_js[perm_js.index("function renderPermDiff"):]
    assert "innerHTML" not in perm_slice

    for cls in (
        ".pb-external_write",
        ".pb-local_service",
        ".perm-target",
        ".perm-diff",
        ".perm-diff-add",
        ".perm-diff-del",
        ".perm-diff-hunk",
        ".perm-blocked-note",
    ):
        assert cls in app_css, f"app.css missing {cls!r}"


# ------------------------------- 6. WP-9906B ext move/delete two-step gate ---

def _ext_broker_info(category: str, targets: list[dict], **extra) -> dict:
    info = {
        "category": category,
        "action_summary": "Brokered external operation",
        "detail": "external operation outside the project root",
        "risk_level": "high",
        "reason": "model requested it",
        "key": str(targets[0].get("src") or targets[0].get("path") or ""),
        "setting_key": "",
        "suggested_pattern": "",
        "project_root": "",
        "diff_preview": "",
        "target_path": "",
        "always_allow_blocked": True,
        "always_allow_block_reason": (
            "One-shot approval is mandatory; external move/delete cannot "
            "be remembered or allowed always."),
        "service_ports": (),
        "service_cli": "",
        "two_step": True,
        "one_shot": True,
        "targets": targets,
        "item_count": len(targets),
        "total_size": sum(int(t.get("size") or 0) for t in targets),
        "canonical_paths": [
            str(t.get("src") or t.get("path") or "") for t in targets],
        "operation": "move" if category == "external_move" else "delete",
        "permanent_delete": category == "external_delete",
        "undo_available": category == "external_move",
        "warning": ("Permanent delete \u2014 cannot be undone with /undo"
                    if category == "external_delete" else ""),
        "review_label": "",
        "hard_denied": False,
        "protected_host": False,
        "zero_override": False,
        "denylist_hits": [],
        "override_allowed": True,
        "entry_count": len(targets),
    }
    info.update(extra)
    return info


def test_gui_forwards_ext_move_delete_payload_and_fails_closed(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    state = gui_core.State("test-gui-ext-broker", load_global_threads=False)
    state.root = proj

    targets = [{"src": str(tmp_path / "ext" / "a.log"), "dst": "", "size": 2048,
                "is_dir": False}]
    info = _ext_broker_info("external_delete", targets)

    # The full two-step payload is forwarded to the browser modal verbatim.
    res, pending = _run_with_gui_decision(state, info, "allow_once")
    assert res == (True, "")
    assert pending["two_step"] is True
    assert pending["one_shot"] is True
    assert pending["operation"] == "delete"
    assert pending["targets"] == targets
    assert pending["canonical_paths"] == [targets[0]["src"]]
    assert pending["item_count"] == 1
    assert pending["total_size"] == 2048
    assert pending["permanent_delete"] is True
    assert pending["undo_available"] is False
    assert pending["warning"] == (
        "Permanent delete \u2014 cannot be undone with /undo")
    assert pending["hard_denied"] is False

    # Strictly one-shot: no session/run grant is ever created.
    assert (security.CAT_EXTERNAL_DELETE, info["key"]) \
        not in state.session_allow
    assert (security.CAT_EXTERNAL_DELETE, info["key"]) not in state.run_allow
    assert not any(
        str(k).startswith("external_delete")
        for k, _cat in list(state.session_allow) + list(state.run_allow))

    # Crafted session/always/project decisions fail closed (deny), and no
    # grant or config knob is ever created for these categories.
    res2, _ = _run_with_gui_decision(state, info, "allow_session")
    assert res2[0] is False
    res3, _ = _run_with_gui_decision(state, info, "allow_always")
    assert res3[0] is False
    assert (security.CAT_EXTERNAL_DELETE, info["key"]) \
        not in state.session_allow

    # A hard-denylisted payload (zero_override marker) refuses even allow_once.
    hard = _ext_broker_info(
        "external_delete", targets, zero_override=True,
        always_allow_block_reason="SSH keys/config")
    res4, _ = _run_with_gui_decision(state, hard, "allow_once")
    assert res4[0] is False


def test_tui_ext_move_delete_two_step_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "user_state")
    proj = tmp_path / "proj"
    proj.mkdir()
    targets = [{"src": str(tmp_path / "ext" / "a.log"), "dst": "",
                "size": 2048, "is_dir": False},
               {"src": str(tmp_path / "ext" / "b.log"), "dst": "",
                "size": 3072, "is_dir": False}]

    # Enter/EOF at step 1 keeps the action blocked; step 2 is never shown.
    out = io.StringIO()
    sess = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                      stdin=io.StringIO(""), stdout=out)
    try:
        allowed, _msg = sess._permission_hook(
            _ext_broker_info("external_delete", targets))
        assert allowed is False
        rendered = out.getvalue()
        assert "Approve One-Shot Delete" not in rendered
        assert "Keep Blocked" in rendered
    finally:
        sess.close()

    # Explicit review then y: one-shot approval, exact warning, exact paths,
    # and no cached grant/wildcard of any kind.
    out = io.StringIO()
    sess = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                      stdin=io.StringIO("r\ny\n"), stdout=out)
    try:
        allowed, msg = sess._permission_hook(
            _ext_broker_info("external_delete", targets))
        assert allowed is True
        assert "Allowed once" in msg
        rendered = re.sub(r"\s+", " ", out.getvalue())
        assert "Approve One-Shot Delete" in rendered
        assert "Permanent delete" in rendered
        assert "a.log" in rendered and "b.log" in rendered
        assert "5.0 KiB" in rendered or "5120" in rendered
        assert not sess._session_allows and not sess._run_allows
        assert not sess._external_write_allows
    finally:
        sess.close()

    # Hard-denylisted payload (backend marker): zero override — the [y]
    # approve option is never offered and the answer is a refusal.
    out = io.StringIO()
    sess = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                      stdin=io.StringIO("r\ny\n"), stdout=out)
    try:
        allowed, msg = sess._permission_hook(_ext_broker_info(
            "external_delete", targets, hard_denied=True,
            always_allow_block_reason="SSH keys/config"))
        assert allowed is False
        assert msg.startswith("ERROR:") or "refus" in msg.lower() \
            or msg == security.DENIED_MESSAGE
        rendered = out.getvalue()
        assert "Approve One-Shot Delete" not in rendered
        assert "no override" in rendered
        assert not sess._session_allows
    finally:
        sess.close()

    # External move: one-time approval, src -> dst pairs, /undo hint.
    move_targets = [{"src": str(tmp_path / "ext" / "a"),
                     "dst": str(tmp_path / "bkp" / "a"), "size": 4096,
                     "is_dir": True}]
    out = io.StringIO()
    sess = TuiSession(proj, Config(), client=_FakeClient(), headless=True,
                      stdin=io.StringIO("r\ny\n"), stdout=out)
    try:
        allowed, _msg = sess._permission_hook(
            _ext_broker_info("external_move", move_targets))
        assert allowed is True
        rendered = re.sub(r"\s+", " ", out.getvalue())
        assert "Approve One-Time Move" in rendered
        # The renderer wraps long paths (e.g. macOS pytest tmpdirs) with a
        # continuation indent; compare ignoring whitespace so the canonical
        # src -> dst pair must still be present in full.
        pair = f"{move_targets[0]['src']} -> {move_targets[0]['dst']}"
        assert re.sub(r"\s+", "", pair) in re.sub(r"\s+", "", out.getvalue())
        assert "/undo" in rendered
        assert "Always Allow" not in rendered.replace("cannot be remembered",
                                                      "")
        assert not sess._session_allows
    finally:
        sess.close()


def test_gui_static_ext_move_delete_two_step_assets():
    perm_js = (
        ROOT / "pedacito" / "gui" / "static" / "views" / "permission.js"
    ).read_text(encoding="utf-8")
    # WP-9906B styles live in the modularized stylesheet (app.css keeps its
    # <1000 LOC budget from WP-9022a).
    css = (ROOT / "pedacito" / "gui" / "static" / "styles"
           / "components.css").read_text(encoding="utf-8")

    for needle in (
        "external_move: 'External Move'",
        "external_delete: 'External Delete'",
        "function showExtBrokerModal(",
        "gui.perm.ext.keep_blocked",
        "Keep Blocked",
        "Review External Move",
        "Review External Delete",
        "Approve One-Shot Delete",
        "Approve One-Time Move",
        "Permanent delete",
        "pp.canonical_paths",
        "pp.targets",
        "pp.item_count",
        "pp.total_size",
        "extBrokerHardDenied",
    ):
        assert needle in perm_js, f"views/permission.js missing {needle!r}"

    # The two-step gate never renders persistent approval tiers.
    broker_slice = perm_js[perm_js.index("function showExtBrokerModal("):
                           perm_js.index("function showPermissionModal(")]
    assert "'allow_session'" not in broker_slice
    assert "'allow_always'" not in broker_slice
    assert "'allow_project'" not in broker_slice

    for cls in (
        ".pb-external_move",
        ".pb-external_delete",
        ".perm-ext-targets",
        ".perm-caution",
    ):
        assert cls in css, f"styles/components.css missing {cls!r}"
