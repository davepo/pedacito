"""WP-9001b (ARCH-04 / ARCH-07) regression tests: canonical execution
boundaries, resolved sensitive-file refusal in ACP/LSP, the shared IP-pinned
SSRF HTTP helper, canonical `safety.scrub` sinks, and keyring namespace
scoping + bounded IPC timeout.

Every test here is hermetic: no network, no real keyring, no real language
server. The subprocess/sandbox integrations themselves are already covered by
`test_campaign.py` / `test_processes*.py`; these pin the *new* defenses.
"""
from __future__ import annotations

import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import acp, mcp, mcp_oauth, net, processes, secrets_store, tools  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.index import Index  # noqa: E402


# --------------------------------------------------------------------------- #
# net.py: shared IP-pinned SSRF helper
# --------------------------------------------------------------------------- #

def test_pin_host_header_keeps_name_and_port():
    from urllib.parse import urlparse
    assert net.pin_host_header(urlparse("https://example.com")) == "example.com"
    assert net.pin_host_header(urlparse("http://example.com:8080/x")) == "example.com:8080"
    assert net.pin_host_header(urlparse("http://[::1]:9/")) == "[::1]:9"


def test_urllib_opener_builds_a_pinned_opener():
    opener = net.urllib_opener("example.com", "1.2.3.4", "example.com:8080")
    assert isinstance(opener, urllib.request.OpenerDirector)


def test_pinned_request_refuses_private_host_before_any_io():
    # resolve_checked refuses the link-local address before `requests` is ever
    # touched, so this works even without the optional `requests` extra.
    with pytest.raises(ValueError):
        net.pinned_request("GET", "http://169.254.169.254/meta-data")


def test_webfetch_delegates_to_shared_net_helpers():
    import pedacito.webfetch as webfetch
    assert webfetch._pinned_adapter_class is net.pinned_adapter_class
    assert webfetch._pinned_get is net.pinned_get
    assert webfetch.requests is net.requests
    assert webfetch._PinnedAdapter is net.pinned_adapter_class()


# --------------------------------------------------------------------------- #
# mcp._HttpSession: stop discarding resolve_checked() IPs
# --------------------------------------------------------------------------- #

def test_http_session_pins_connection_to_validated_ip(monkeypatch):
    captured: dict = {}

    class _Resp:
        status = 200
        headers = {"Content-Type": "application/json", "Mcp-Session-Id": "s"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return b'{"jsonrpc":"2.0","id":1,"result":{}}'

    class _Opener:
        def open(self, req, timeout=None):
            return _Resp()

    def fake_opener(host, ip, header):
        captured.update(host=host, ip=ip, header=header)
        return _Opener()

    monkeypatch.setattr(net, "urllib_opener", fake_opener)
    monkeypatch.setattr(mcp, "_validate_mcp_host", lambda host, allow: ["1.2.3.4"])
    sess = mcp._HttpSession("http://example.com:8080/mcp")
    sess._post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, want_reply=True)
    assert captured == {"host": "example.com", "ip": "1.2.3.4",
                        "header": "example.com:8080"}


def test_oauth_post_form_pins_connection_to_validated_ip(monkeypatch):
    captured: dict = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return b'{"access_token": "tok", "token_type": "bearer"}'

    class _Opener:
        def open(self, req, timeout=None):
            return _Resp()

    def fake_opener(host, ip, header):
        captured.update(host=host, ip=ip, header=header)
        return _Opener()

    monkeypatch.setattr(net, "urllib_opener", fake_opener)
    monkeypatch.setattr(mcp_oauth.security, "resolve_checked",
                        lambda host, allow: ("", ["8.8.8.8"]))
    parsed = mcp_oauth._post_form("https://idp.example/token",
                                  {"grant_type": "authorization_code"})
    assert parsed["access_token"] == "tok"
    assert captured == {"host": "idp.example", "ip": "8.8.8.8",
                        "header": "idp.example"}


# --------------------------------------------------------------------------- #
# ACP + LSP: resolved sensitive files are refused before they reach a prompt
# --------------------------------------------------------------------------- #

def test_acp_refuses_sensitive_resource_after_resolve(tmp_path):
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / "ok.txt").write_text("fine", encoding="utf-8")
    (tmp_path / "secret.key").write_text("PRIVATE", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to(tmp_path / "secret.key")
    server = object.__new__(acp.AcpServer)
    with pytest.raises(acp.AcpError):
        server._read_resource(tmp_path, ".env")
    # an in-repo symlink to a secret is refused after resolution
    with pytest.raises(acp.AcpError):
        server._read_resource(tmp_path, "link.txt")
    # an ordinary file still hydrates
    rel, body = server._read_resource(tmp_path, "ok.txt")
    assert rel == "ok.txt" and body == "fine"


def test_lsp_open_refuses_resolved_sensitive_file(tmp_path):
    from pedacito import lsp
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to(tmp_path / ".env")
    client = object.__new__(lsp.LSPClient)
    client.root = tmp_path
    with pytest.raises(lsp.LSPError):
        client.open("link.txt")


def test_lsp_gate_marks_sensitive_file_denied(tmp_path):
    from pedacito import lsp
    from pedacito.config import Config
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    cfg = Config()
    cfg.lsp_diagnostics_gate = True
    cfg.allow_lsp = True
    status, diags = lsp.collect_gate_diagnostics(
        tmp_path, [".env"], cfg=cfg, environment=None,
        deadline=time.monotonic() + 5.0)
    assert status == "denied" and diags == ()


def test_tool_lsp_refuses_sensitive_symlink(tmp_path):
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / "notes.txt").symlink_to(tmp_path / ".env")
    cfg = Config()
    cfg.allow_lsp = True
    idx = Index(tmp_path, [])
    out = tools.tool_lsp(idx, cfg, "definition", "notes.txt")
    assert out.startswith("ERROR")


# --------------------------------------------------------------------------- #
# campaign._run_wp_test_command: safe_mode / policy / quarantine gates
# --------------------------------------------------------------------------- #

def _wp(command: str):
    from pedacito.campaign import WorkPackage
    wp = WorkPackage("A", test_command=command)
    wp.micro_facts["_test_command_explicit"] = True
    return wp


def _runner(cfg):
    from pedacito.campaign import CampaignRunner
    runner = object.__new__(CampaignRunner)
    runner._run_test_commands = True
    runner.cfg = cfg
    runner.verdict_store = None
    runner._approved_commands = {}
    runner._test_executions = {}
    return runner


def test_campaign_test_command_refused_in_safe_mode(tmp_path):
    cfg = Config()
    cfg.safe_mode = True
    ok, detail = _runner(cfg)._run_wp_test_command(_wp("pytest -q"), tmp_path)
    assert ok is False and "safe mode" in detail


def test_campaign_test_command_refused_by_policy_deny(tmp_path, monkeypatch):
    import pedacito.policy as policy_mod

    class _Deny:
        decision = "deny"
        matched_rule = "[commands].deny"
        reason = "blocked by test"

    monkeypatch.setattr(policy_mod, "enforce", lambda *a, **k: _Deny())
    ok, detail = _runner(Config())._run_wp_test_command(_wp("pytest -q"), tmp_path)
    assert ok is False and "denied by policy" in detail


def test_campaign_test_command_quarantine_ask_refused_headless(tmp_path, monkeypatch):
    import pedacito.policy as policy_mod

    class _Ask:
        decision = "ask"
        matched_rule = "taint:quarantined"
        reason = "quarantined turn"

    monkeypatch.setattr(policy_mod, "enforce", lambda *a, **k: _Ask())
    ok, detail = _runner(Config())._run_wp_test_command(_wp("pytest -q"), tmp_path)
    assert ok is False and "quarantined" in detail


def test_campaign_test_command_still_runs_when_allowed(tmp_path):
    ok, detail = _runner(Config())._run_wp_test_command(
        _wp(f'"{sys.executable}" -c "print(\'WP9001B-OK\')"'), tmp_path)
    assert ok is True and "WP9001B-OK" in detail


# --------------------------------------------------------------------------- #
# processes.start: defense-in-depth policy + safe_mode refusal
# --------------------------------------------------------------------------- #

def test_processes_start_refuses_safe_mode(tmp_path):
    cfg = Config()
    cfg.safe_mode = True
    with pytest.raises(ValueError):
        processes.start(tmp_path, "echo hi", cfg=cfg)


def test_processes_start_refuses_policy_deny(tmp_path, monkeypatch):
    import pedacito.policy as policy_mod

    class _Deny:
        decision = "deny"
        matched_rule = "[commands].deny"
        reason = "blocked by test"

    monkeypatch.setattr(policy_mod, "enforce", lambda *a, **k: _Deny())
    with pytest.raises(ValueError) as exc:
        processes.start(tmp_path, "echo hi", cfg=Config())
    assert "denied by policy" in str(exc.value)


# --------------------------------------------------------------------------- #
# secrets_store: namespace scoping + bounded IPC timeout + read cache
# --------------------------------------------------------------------------- #

def _clear_cache():
    with secrets_store._cache_lock:
        secrets_store._cache.clear()


def test_parse_keyring_ref_namespace_scoping():
    assert secrets_store.parse_keyring_ref("keyring:pedacito/openai") == ("pedacito", "openai")
    assert secrets_store.parse_keyring_ref("keyring:pedacito-mcp-oauth/tok") == ("pedacito-mcp-oauth", "tok")
    assert secrets_store.parse_keyring_ref("keyring:pedacito.custom/x") == ("pedacito.custom", "x")
    assert secrets_store.parse_keyring_ref("keyring:pedacito:x/y") == ("pedacito:x", "y")
    assert secrets_store.parse_keyring_ref("keyring:just-an-account") == ("pedacito", "just-an-account")
    for bad in ("keyring:chrome/pass", "keyring:login/x", "keyring:aws/creds",
                "keyring:customsvc/x"):
        with pytest.raises(secrets_store.SecretStoreError):
            secrets_store.parse_keyring_ref(bad)
    with pytest.raises(secrets_store.SecretStoreError):
        secrets_store.parse_keyring_ref("chrome/pass", allow_bare=True)


def test_keyring_blocking_call_times_out_cleanly(monkeypatch):
    _clear_cache()
    monkeypatch.setattr(secrets_store, "_KEYRING_TIMEOUT", 0.1)

    def hang(service, account):
        time.sleep(30)

    monkeypatch.setitem(sys.modules, "keyring", SimpleNamespace(get_password=hang))
    with pytest.raises(secrets_store.SecretStoreError) as exc:
        secrets_store.get_secret("pedacito", "x")
    assert "did not respond" in str(exc.value)


def test_keyring_read_cache_invalidated_on_set_and_delete(monkeypatch):
    _clear_cache()
    store: dict = {}
    calls = {"n": 0}

    def get(service, account):
        calls["n"] += 1
        return store.get((service, account))

    fake = SimpleNamespace(
        errors=SimpleNamespace(PasswordDeleteError=Exception),
        get_password=get,
        set_password=lambda svc, acc, val: store.__setitem__((svc, acc), val),
        delete_password=lambda svc, acc: store.pop((svc, acc), None),
    )
    monkeypatch.setitem(sys.modules, "keyring", fake)

    secrets_store.set_secret("pedacito", "k", "v1")
    assert secrets_store.get_secret("pedacito", "k") == "v1"
    assert secrets_store.get_secret("pedacito", "k") == "v1"
    assert calls["n"] == 1                    # second read served from cache

    secrets_store.set_secret("pedacito", "k", "v2")
    assert secrets_store.get_secret("pedacito", "k") == "v2"
    assert calls["n"] == 2                    # set invalidated the cache

    secrets_store.delete_secret("pedacito", "k")
    assert secrets_store.get_secret("pedacito", "k") == ""
    assert calls["n"] == 3                    # delete invalidated the cache
