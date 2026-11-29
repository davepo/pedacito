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
