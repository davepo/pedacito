"""MCP 2.0: protocol bump, OAuth/PKCE, risk annotations, tool_search, sampling
gating, and the read-only stdio server."""
from __future__ import annotations

import base64
import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import mcp, mcp_oauth, mcp_server
from pedacito.config import Config


def test_protocol_version_is_2025_03_26():
    assert mcp.PROTOCOL_VERSION == "2025-03-26"
    assert "2024-11-05" in mcp._ACCEPTED_PROTOCOL_VERSIONS
    assert mcp.MCP_MAX_ACTIVE_TOOLS == 4


def test_normalise_named_spec_parses_mcp2_fields():
    spec = mcp.normalise_named_spec({
        "command": "python",
        "args": ["server.py"],
        "scopes": ["docs:read"],
        "oauth": {"client_id": "x", "authorization_url": "https://idp/a",
                  "token_url": "https://idp/t"},
        "allow_sampling": True,
        "allow_elicitation": False,
        "trusted": True,
    })
    assert spec["scopes"] == ("docs:read",)
    assert spec["oauth"]["client_id"] == "x"
    assert spec["allow_sampling"] is True
    assert spec["allow_elicitation"] is False
    # Defaults when absent.
    plain = mcp.normalise_named_spec({"command": "python"})
    assert plain["scopes"] == ()
    assert plain["oauth"] == {}
    assert plain["allow_sampling"] is False


def test_risk_level_mapping():
    assert mcp._risk_level({"annotations": {"destructiveHint": True}}) == "high"
    assert mcp._risk_level({"annotations": {"openWorldHint": True}}) == "high"
    assert mcp._risk_level({"annotations": {"readOnlyHint": True}}) == "low"
    assert mcp._risk_level({"annotations": {"idempotentHint": True}}) == "low"
    assert mcp._risk_level({"annotations": {}}) == "medium"
    assert mcp._risk_level({}) == "medium"


def test_parse_named_tools_carries_risk():
    out = mcp._parse_named_tools({"tools": [{
        "name": "rm",
        "description": "delete things",
        "inputSchema": {"type": "object"},
        "annotations": {"destructiveHint": True},
    }]})
    assert out[0]["risk_level"] == "high"
    assert out[0]["annotations"] == {"destructiveHint": True}


def test_tool_search_returns_top_k_with_risk_and_signature(monkeypatch):
    descriptors = [
        {"server": "docs", "name": "search_docs", "description": "search docs",
         "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
         "trusted": False, "risk_level": "low", "annotations": {}},
        {"server": "jira", "name": "create_issue",
         "description": "create a ticket", "input_schema": {},
         "trusted": False, "risk_level": "high", "annotations": {}},
    ]
    monkeypatch.setattr(mcp, "list_mcp_tools", lambda cfg: descriptors)
    hits = mcp.tool_search(Config(), "search the docs", limit=1)
    assert len(hits) == 1
    assert hits[0]["server"] == "docs"
    assert "risk" in hits[0] and "signature" in hits[0]


# ---------------------------------------------------------------- OAuth/PKCE

def test_pkce_challenge_is_base64url_sha256_of_verifier():
    verifier, challenge = mcp_oauth.generate_pkce_pair()
    assert 43 <= len(verifier) <= 128
    digest = hashlib.sha256(verifier.encode("utf-8")).digest()
    expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    assert challenge == expected


def test_oauth_token_json_roundtrip_and_expiry():
    import time
    tok = mcp_oauth.OAuthToken(access_token="a", refresh_token="r",
                               expires_at=time.time() + 3600,
                               scopes=("docs:read",))
    again = mcp_oauth.OAuthToken.from_json(tok.to_json())
    assert again.access_token == "a"
    assert again.scopes == ("docs:read",)
    assert not again.expired
    stale = mcp_oauth.OAuthToken(access_token="a", refresh_token="r",
                                 expires_at=time.time() - 1)
    assert stale.expired


def test_token_store_roundtrip_with_injected_backend():
    class Mem:
        def __init__(self):
            self.data = {}

        def get(self, service, account):
            return self.data.get((service, account), "")

        def set(self, service, account, secret):
            self.data[(service, account)] = secret

        def delete(self, service, account):
            self.data.pop((service, account), None)

    store = mcp_oauth.TokenStore(Mem())
    import time
    tok = mcp_oauth.OAuthToken(access_token="secret-token", refresh_token="r",
                               expires_at=time.time() + 60)
    store.save("docs", tok)
    loaded = store.load("docs")
    assert loaded is not None and loaded.access_token == "secret-token"
    store.delete("docs")
    assert store.load("docs") is None


def test_token_exchange_requires_https_and_refuses_private():
    with pytest.raises(mcp_oauth.OAuthError):
        mcp_oauth._post_form("http://example.com/token", {"grant_type": "x"})
    with pytest.raises(mcp_oauth.OAuthError):
        mcp_oauth._post_form("https://169.254.169.254/token",
                             {"grant_type": "x"})


def test_state_verification_is_constant_time():
    assert mcp_oauth._constant_time_equal("abc", "abc")
    assert not mcp_oauth._constant_time_equal("abc", "abd")
    assert not mcp_oauth._constant_time_equal("", "x")


# ---------------------------------------------------------- sampling gating

def _bare_session(**kw):
    s = mcp._Session.__new__(mcp._Session)
    s.name = "test"
    s.allow_sampling = kw.get("allow_sampling", False)
    s.allow_elicitation = kw.get("allow_elicitation", False)
    s.sent = []
    s._send = s.sent.append
    return s


def test_sampling_denied_by_default():
    mcp.set_sampling_handler(None)
    s = _bare_session()
    s._handle_server_request({"jsonrpc": "2.0", "id": 1,
                              "method": "sampling/createMessage", "params": {}})
    assert s.sent[0]["error"]["message"].startswith("sampling denied")


def test_sampling_requires_handler_even_when_allowed():
    mcp.set_sampling_handler(None)
    s = _bare_session(allow_sampling=True)
    s._handle_server_request({"jsonrpc": "2.0", "id": 1,
                              "method": "sampling/createMessage", "params": {}})
    assert "no handler" in s.sent[0]["error"]["message"]


def test_sampling_runs_handler_and_redacts(monkeypatch):
    mcp.set_sampling_handler(lambda name, method, params: (True, "sk-abcdefghijklmnopqrstuvwx"))
    try:
        s = _bare_session(allow_sampling=True)
        s._handle_server_request({"jsonrpc": "2.0", "id": 2,
                                  "method": "sampling/createMessage",
                                  "params": {"maxTokens": 4096}})
        result = s.sent[0]["result"]
        assert result["role"] == "assistant"
        assert "sk-" not in result["content"]["text"]     # redacted
    finally:
        mcp.set_sampling_handler(None)


def test_elicitation_denied_by_default():
    s = _bare_session()
    s._handle_server_request({"jsonrpc": "2.0", "id": 1,
                              "method": "elicitation/create", "params": {}})
    assert "elicitation denied" in s.sent[0]["error"]["message"]


# ------------------------------------------------------- read-only stdio server

def _make_index(tmp_path):
    (tmp_path / "app.py").write_text(
        "def hello(name):\n    return f'hi {name}'\n\n"
        "def goodbye():\n    return 'bye'\n", encoding="utf-8")
    cfg = Config()
    from pedacito import index as index_mod
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)
    return idx


def test_mcp_server_lists_five_readonly_tools():
    schema = mcp_server._tool_schema()
    names = {t["name"] for t in schema["tools"]}
    assert names == {"find", "outline", "callers", "context", "read"}


def test_mcp_server_find_tool(tmp_path):
    from pedacito import mcp_server as ms
    server = ms._McpServer(tmp_path)
    server._idx, server._cfg = _make_index(tmp_path), Config()
    out = server.call_tool("find", {"pattern": "hello"})
    assert "hello" in out
    out = server.call_tool("read", {"file": "app.py", "start": 1, "end": 2})
    assert "def hello" in out


def test_mcp_server_handle_initialize_and_unknown_tool():
    server = mcp_server._McpServer(Path("."))
    resp = server.handle({"method": "initialize", "id": 1, "params": {}})
    assert resp["protocolVersion"] == "2025-03-26"
    err = server.handle({"method": "bogus/method", "id": 2})
    assert "error" in err


# ---------------------------------------------------- OAuth SSRF & scheme gate

def test_post_form_uses_monkeypatched_urlopen(monkeypatch):
    """`_post_form` must honour a monkeypatched `urllib.request.urlopen` (the
    test seam) while still refusing a private/loopback token endpoint first."""
    import urllib.request
    import urllib.error

    captured = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return b'{"access_token": "tok", "token_type": "bearer"}'

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(mcp_oauth.security, "resolve_checked",
                        lambda host, allow: ("", ["8.8.8.8"]))
    parsed = mcp_oauth._post_form("https://idp.example/token",
                                  {"grant_type": "authorization_code"})
    assert parsed["access_token"] == "tok"
    assert captured["url"].startswith("https://idp.example/token")
    assert captured["method"] == "POST"


def test_authorize_pkce_rejects_non_https_authorization_url():
    """The authorization URL is opened in the user's browser: an http://,
    file:// or javascript: URL must be refused before `webbrowser.open`."""
    for bad in ("http://evil.example/auth", "file:///etc/passwd",
                "javascript:alert(1)"):
        oauth = {"authorization_url": bad,
                 "token_url": "https://idp.example/token",
                 "client_id": "c"}
        opened = []

        def browser(url):
            opened.append(url)

        with pytest.raises(mcp_oauth.OAuthError):
            mcp_oauth.authorize_pkce(Config(), "srv", oauth,
                                     browser_open=browser)
        assert opened == []


# ------------------------------------------ high-risk MCP tools never cache

def test_mcp_call_high_risk_uses_distinct_high_key(monkeypatch, tmp_path):
    """A destructive/openWorld tool must prompt with risk_level="high" and a
    DISTINCT key (`server.tool:high`), never the medium cached key."""
    from pedacito import mcp as mcp_mod
    from pedacito import security as security_mod
    from pedacito import tools as tools_mod
    from pedacito.index import Index

    cfg = Config()
    cfg.enable_mcp = True
    cfg.mcp_servers = {"srv": {"command": "python", "args": ["s.py"],
                               "trusted": False}}
    monkeypatch.setattr(mcp_mod, "named_servers",
                        lambda c: {"srv": {"command": "python",
                                           "args": ["s.py"], "trusted": False}})
    monkeypatch.setattr(mcp_mod, "tool_risk", lambda s, t, c: "high")
    monkeypatch.setattr(mcp_mod, "call_mcp_tool",
                        lambda c, s, t, a, timeout=15: "ok")

    seen = []
    security_mod.install_permission_hook(
        lambda info: seen.append(info) or (False, ""))
    try:
        out = tools_mod.tool_mcp_call(Index(tmp_path, []), cfg, "srv",
                                      "rm", {})
    finally:
        security_mod.install_permission_hook(None)
    assert out == security_mod.MCP_DENIED_MESSAGE
    assert seen, "the high-risk tool must prompt the broker"
    assert seen[0]["risk_level"] == "high"
    assert seen[0]["key"] == "srv.rm:high"


# -------------------------------------------- stdio server read-path guards

def test_mcp_server_read_refuses_traversal_and_sensitive(tmp_path):
    from pedacito import mcp_server as ms
    server = ms._McpServer(tmp_path)
    server._idx, server._cfg = _make_index(tmp_path), Config()
    (tmp_path / ".env").write_text("API_KEY=x\n", encoding="utf-8")
    # traversal is refused before dispatch
    assert server.call_tool("read", {"file": "../secret.txt",
                                     "start": 1, "end": 2}).startswith(
        "ERROR")
    # a sensitive file is refused before dispatch (never read into the prompt)
    out = server.call_tool("read", {"file": ".env", "start": 1, "end": 2})
    assert "sensitive" in out and "API_KEY" not in out
    # a plain indexed file still reads
    assert "def hello" in server.call_tool(
        "read", {"file": "app.py", "start": 1, "end": 2})
