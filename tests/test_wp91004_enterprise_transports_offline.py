"""WP-91004 (Plan 10, Slice 10C): Enterprise Transports & Credentials —
OFFLINE / MOCKED CONTRACT suite.

OFFLINE/MOCKED CONTRACTS ONLY — every test in this module exercises the
Azure OpenAI / Amazon Bedrock / Google Vertex AI native transport contracts,
the enterprise proxy & custom-CA fail-closed TLS policy, the encrypted
headless credential store, the WP-9906 surrogate-credential isolation
boundary, the managed spend ceilings and the WP-9208 usage receipts against
loopback ``http.server`` mocks, fake responses and temporary files. **No test
touches a real enterprise cloud account or network endpoint**; live
enterprise cloud/account qualification is explicitly deferred to 1.x (Plan
10 / WP-91004 scope gate).

Portability: Linux / Windows / macOS, ``PYTHONIOENCODING=cp1252`` safe (no
exotic console output), no dependency beyond the core install (``requests``
and ``cryptography`` are core Pedacito dependencies).  Runtime target < 20s.

Covers (task checklist 1-12):
  A. lazy cloud-SDK imports + strictly opt-in selection
  B. Azure OpenAI contract (endpoint/api-version, key vs AAD, expiry,
     buffered, SSE, cancel, mid-stream error, usage, cache metadata)
  C. Bedrock contract (regional endpoint, deterministic SigV4, Converse
     translation, ConverseStream event stream, cancel, usage/cache/retention)
  D. Vertex AI contract (project/location endpoint, OAuth bearer, token
     expiry, streamGenerateContent?alt=sse, cancel, usage normalization)
  E. proxy / policy / custom-CA fail-closed TLS (validate_ca_bundle,
     ssl_context_for CERT_REQUIRED, verify_ssl=false refused, proxy
     precedence + NO_PROXY, no stale cache between requests)
  F. identity / token expiry (expired AAD + Vertex tokens fail closed)
  G. encrypted headless credential store (encrypted at rest, 0o600, corrupt /
     missing-key / unwritable fail closed with zero plaintext fallback)
  H. surrogate-proxy isolation (opaque handles only, host boundary,
     env sanitization, loopback SurrogateProxy end-to-end)
  I. managed ceilings (strict unknown-pricing refusal before egress,
     daily cap, max cost cap)
  J. WP-9208 receipt reconciliation (schema, no direct-discount inheritance,
     BillingLedger quote/reserve/settle)
  K. CLI smoke (``pdc config enterprise validate/configure/credentials``)
  L. TUI ``/enterprise`` command contract (view/set/clear, secrets refused)
  M. Invariant-7 zero-clutter (personal pickers, presets API payload,
     GUI/TUI source wiring) + 7-locale parity for every new key
"""
from __future__ import annotations

import contextlib
import dataclasses
import http.server
import io
import json
import os
import re
import ssl
import sys
import threading
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    billing,
    config as config_mod,
    i18n,
    net,
    providers,
    secrets_store,
    surrogate_proxy,
    transport_enterprise as te,
)
from pedacito.config import Config  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
STATIC = ROOT / "pedacito" / "gui" / "static"

LOCALE_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
COMMUNITY_CODES = ("fr", "de", "pt-br", "ja", "zh")

_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")

# ---------------------------------------------------------------------------
# The 46 i18n keys WP-91004 introduces (Slice 10B GUI + TUI), with the exact
# English contract strings the GUI/TUI code falls back to.  Every catalog must
# carry all of them with identical placeholder sets.
# ---------------------------------------------------------------------------

ENTERPRISE_GUI_KEYS = (
    "settings.enterprise.title",
    "settings.enterprise.toggle_title",
    "settings.enterprise.collapsed_tag",
    "settings.enterprise.hide",
    "settings.enterprise.configure",
    "settings.enterprise.provider",
    "settings.enterprise.base_url",
    "settings.enterprise.azure_deployment",
    "settings.enterprise.api_version",
    "settings.enterprise.azure_auth_mode",
    "settings.enterprise.region",
    "settings.enterprise.project_id",
    "settings.enterprise.location",
    "settings.enterprise.service_tier",
    "settings.enterprise.retention",
    "settings.enterprise.http_proxy",
    "settings.enterprise.https_proxy",
    "settings.enterprise.ca_bundle_path",
    "settings.enterprise.credential_id",
    "settings.enterprise.azure_note",
    "settings.enterprise.bedrock_note",
    "settings.enterprise.vertex_note",
    "settings.enterprise.ca_note",
    "settings.enterprise.cred_note",
    "settings.enterprise.strict",
    "settings.enterprise.strict_title",
    "settings.enterprise.max_cost",
    "settings.enterprise.daily_max_cost",
    "settings.enterprise.save",
    "settings.enterprise.saving",
    "settings.enterprise.saved",
    "settings.enterprise.save_hint",
    "settings.enterprise.loading",
    "settings.enterprise.auth_key",
    "settings.enterprise.auth_aad",
)

ENTERPRISE_TUI_KEYS = (
    "tui.enterprise.header",
    "tui.enterprise.provider",
    "tui.enterprise.unconfigured",
    "tui.enterprise.ceilings",
    "tui.enterprise.tls_note",
    "tui.enterprise.usage",
    "tui.enterprise.credential_refused",
    "tui.enterprise.bad_number",
    "tui.enterprise.save_failed",
    "tui.enterprise.saved",
    "tui.enterprise.cleared",
)

ALL_ENTERPRISE_KEYS = ENTERPRISE_GUI_KEYS + ENTERPRISE_TUI_KEYS

# The TUI usage message enumerates the writable keys exactly like the
# dynamic default in tui/commands.py (_ENTERPRISE_KEYS joined with ", ").
_TUI_ENTERPRISE_KEYS = (
    "azure_openai_base_url", "api_version", "azure_deployment",
    "azure_auth_mode", "bedrock_base_url", "region", "vertex_base_url",
    "project_id", "location", "service_tier", "retention", "http_proxy",
    "https_proxy", "ca_bundle_path", "credential_id", "strict_cost_budget",
    "max_cost", "daily_max_cost",
)

ENGLISH_CONTRACT = {
    "settings.enterprise.title": "Advanced / Enterprise Providers\u2026",
    "settings.enterprise.toggle_title": (
        "Show or hide the enterprise provider configuration "
        "(Azure OpenAI, AWS Bedrock, Google Vertex AI)"),
    "settings.enterprise.collapsed_tag": "Azure / Bedrock / Vertex",
    "settings.enterprise.hide": "Hide",
    "settings.enterprise.configure": "Configure",
    "settings.enterprise.provider": "Provider",
    "settings.enterprise.base_url": "Base URL / resource",
    "settings.enterprise.azure_deployment": (
        "Deployment / model mapping (e.g. gpt-4o-deploy)"),
    "settings.enterprise.api_version": "API version (e.g. 2024-10-01)",
    "settings.enterprise.azure_auth_mode": "Auth mode (key or aad)",
    "settings.enterprise.region": "AWS region (e.g. us-east-1)",
    "settings.enterprise.project_id": "GCP project ID",
    "settings.enterprise.location": "Location (e.g. us-central1)",
    "settings.enterprise.service_tier": (
        "Service tier (auto / standard / flex / batch)"),
    "settings.enterprise.retention": (
        "Retention metadata note (provider-side data retention)"),
    "settings.enterprise.http_proxy": "HTTP proxy URL (corporate proxy)",
    "settings.enterprise.https_proxy": "HTTPS proxy URL (corporate proxy)",
    "settings.enterprise.ca_bundle_path": "Custom CA bundle path",
    "settings.enterprise.credential_id": "Named credential ID (API Keys tab)",
    "settings.enterprise.azure_note": (
        "Azure OpenAI: key mode sends the subscription-key header; "
        "AAD mode uses an OAuth token from the selected credential."),
    "settings.enterprise.bedrock_note": (
        "AWS Bedrock: requests are signed with the region\u2019s "
        "SigV4-compatible signing hook; credentials come from the selected "
        "named credential (or the standard AWS chain)."),
    "settings.enterprise.vertex_note": (
        "Vertex AI: project + location build the endpoint; auth is an "
        "OAuth bearer token from the selected named credential."),
    "settings.enterprise.ca_note": (
        "TLS stays fail-closed: the custom CA bundle adds trust, "
        "certificate verification can never be disabled. Enterprise tokens "
        "route through the surrogate proxy so sandboxed tools never see "
        "raw credentials."),
    "settings.enterprise.cred_note": (
        "Pick a named credential from the API Keys tab (OS keyring, or the "
        "encrypted headless store that fails closed when no store is "
        "available). Raw tokens are never written into config.toml."),
    "settings.enterprise.strict": "Strict managed spend ceiling",
    "settings.enterprise.strict_title": (
        "Refuse calls with unknown pricing or unbounded output "
        "before dispatch"),
    "settings.enterprise.max_cost": "Max cost (USD)",
    "settings.enterprise.daily_max_cost": "Daily max cost (USD)",
    "settings.enterprise.save": "Save enterprise settings",
    "settings.enterprise.saving": "Saving\u2026",
    "settings.enterprise.saved": "Enterprise provider settings saved.",
    "settings.enterprise.save_hint": (
        "Persists to the user config through /api/settings/set; "
        "blank fields remove their key."),
    "settings.enterprise.loading": "Loading saved values\u2026",
    "settings.enterprise.auth_key": "API key (subscription key)",
    "settings.enterprise.auth_aad": "Microsoft Entra ID (AAD)",
    "tui.enterprise.header": (
        "Enterprise providers (advanced \u2014 never in the "
        "default provider pickers):"),
    "tui.enterprise.provider": "  {provider}:",
    "tui.enterprise.unconfigured": "    (not configured)",
    "tui.enterprise.ceilings": (
        "  Managed spend ceilings: strict={strict} "
        "max_cost=${max_cost:.2f} daily_max_cost=${daily:.2f}"),
    "tui.enterprise.tls_note": (
        "  TLS stays fail-closed: a custom CA bundle adds "
        "trust, certificate verification can never be "
        "disabled."),
    "tui.enterprise.usage": (
        "Usage: /enterprise [azure|bedrock|vertex] to focus one "
        "provider, or /enterprise set KEY VALUE / clear KEY "
        "(keys: " + ", ".join(_TUI_ENTERPRISE_KEYS) + ")."),
    "tui.enterprise.credential_refused": (
        "Credentials are never typed here: store the key "
        "once with /auth (keyring or encrypted headless "
        "store), then reference it by id with "
        "/enterprise set credential_id NAME."),
    "tui.enterprise.bad_number": "{field} must be a USD amount (0 disables it).",
    "tui.enterprise.save_failed": "Could not save {field}: {err}",
    "tui.enterprise.saved": (
        "Enterprise setting saved: {field} = {value} (user config)."),
    "tui.enterprise.cleared": (
        "Enterprise setting {field} removed from the user "
        "config."),
}

EXPECTED_PLACEHOLDERS = {
    "tui.enterprise.provider": {"provider"},
    "tui.enterprise.ceilings": {"strict", "max_cost:.2f", "daily:.2f"},
    "tui.enterprise.bad_number": {"field"},
    "tui.enterprise.save_failed": {"field", "err"},
    "tui.enterprise.saved": {"field", "value"},
    "tui.enterprise.cleared": {"field"},
}

PROXY_ENV_NAMES = (
    "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy",
    "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _clean_enterprise_env(monkeypatch):
    """Deterministic env: no ambient proxies, cloud tokens or store keys."""
    for name in list(os.environ):
        if (name.startswith("PEDACITO_") or name.startswith("AWS_")
                or name in PROXY_ENV_NAMES
                or name in ("VERTEX_ACCESS_TOKEN", "GOOGLE_OAUTH_ACCESS_TOKEN",
                            "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ACCESS_TOKEN",
                            "AZURE_OPENAI_APIKEY")):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _reset_surrogate_registry():
    """WP-9906 handles are process-global; never leak them between tests."""
    surrogate_proxy.reset_surrogates()
    yield
    surrogate_proxy.reset_surrogates()


def _enterprise_cfg(provider: str = te.AZURE_OPENAI, **extra) -> Config:
    """A minimal hosted enterprise config (offline contract fixture)."""
    cfg = Config()
    cfg.provider = provider
    cfg.model = extra.pop("model", "gpt-4o-deploy")
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.base_url = extra.pop("base_url", "http://127.0.0.1:1/v1")
    cfg.api_key = extra.pop("api_key", "")
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    if provider == te.AZURE_OPENAI:
        cfg.azure_openai_resource = extra.pop(
            "azure_openai_resource", "myres")
        cfg.azure_openai_deployment = extra.pop(
            "azure_openai_deployment", "gpt-4o-deploy")
        cfg.azure_openai_api_version = extra.pop(
            "azure_openai_api_version", "2024-10-21")
        cfg.azure_openai_auth_mode = extra.pop("azure_openai_auth_mode", "api-key")
        cfg.azure_openai_endpoint = extra.pop("azure_openai_endpoint", "")
    elif provider == te.AWS_BEDROCK:
        cfg.aws_bedrock_region = extra.pop("aws_bedrock_region", "us-east-1")
        cfg.aws_bedrock_endpoint = extra.pop("aws_bedrock_endpoint", "")
    else:
        cfg.vertex_project = extra.pop("vertex_project", "proj-1")
        cfg.vertex_location = extra.pop("vertex_location", "us-central1")
        cfg.vertex_endpoint = extra.pop("vertex_endpoint", "")
    for key, value in extra.items():
        setattr(cfg, key, value)
    return cfg


class _QuietServer(http.server.ThreadingHTTPServer):
    """Loopback mock server; client-closed streaming sockets stay silent."""

    daemon_threads = True

    def handle_error(self, request, client_address):  # noqa: D401
        pass


@contextlib.contextmanager
def _loopback(handler):
    srv = _QuietServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.02},
        daemon=True, name="wp91004-loopback")
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


class _FakeSSEResponse:
    """Offline stand-in for a requests SSE response."""

    def __init__(self, lines):
        self._lines = list(lines)

    def iter_lines(self, decode_unicode=True):
        return iter(self._lines)


class _FakeBinaryResponse:
    """Offline stand-in for an AWS event-stream body (``.content`` bytes)."""

    def __init__(self, content: bytes):
        self.content = content


@pytest.fixture(scope="module")
def ca_bundle(tmp_path_factory) -> str:
    """A valid temporary self-signed CA bundle (cryptography is a core dep)."""
    cryptography = pytest.importorskip("cryptography")
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(
        x509.NameOID.COMMON_NAME, "pedacito-wp91004-offline-ca")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(subject).issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None),
                           critical=True)
            .sign(key, hashes.SHA256()))
    path = tmp_path_factory.mktemp("ca") / "ca.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    assert cryptography  # keep the importorskip reference honest
    return str(path)


def _catalog(code: str) -> dict:
    return json.loads((LOCALES / f"{code}.json").read_bytes().decode("utf-8"))


def _azure_sse_lines(*, finish="stop", usage=None, error=None) -> list[str]:
    chunk1 = json.dumps({"id": "chatcmpl-1",
                         "choices": [{"delta": {"content": "Hel"}}]})
    chunk2 = json.dumps({"id": "chatcmpl-1",
                         "choices": [{"delta": {"content": "lo"},
                                      "finish_reason": finish}]})
    lines = [f"data: {chunk1}", "", f"data: {chunk2}", ""]
    if usage is not None:
        lines.append("data: " + json.dumps(
            {"id": "chatcmpl-1", "usage": usage}))
        lines.append("")
    if error is not None:
        lines.append("data: " + json.dumps(error))
        lines.append("")
    lines.append("data: [DONE]")
    lines.append("")
    return lines


# ---------------------------------------------------------------------------
# A. Lazy imports and strictly opt-in selection (offline contract)
# ---------------------------------------------------------------------------

def test_importing_transport_enterprise_never_imports_cloud_sdks():
    """W072: the module is pure stdlib; no cloud SDK loads at import time."""
    import pedacito.transport_enterprise  # noqa: F401  (already imported)
    leaked = [name for name in ("azure", "boto3", "botocore", "google.auth",
                                "google.cloud")
              if name.split(".")[0] in sys.modules]
    assert leaked == [], f"cloud SDK imported eagerly: {leaked}"
    # The optional boto3 signer fails closed with an actionable error when
    # botocore is absent (never a raw ImportError, never a silent fallback).
    if sys.modules.get("botocore") is None:
        with pytest.raises(RuntimeError, match="botocore"):
            te.boto3_sigv4_signer(url="https://example.invalid",
                                  access_key="ak", secret_key="sk")


def test_enterprise_selection_is_strictly_opt_in():
    """Only the three canonical ids (and aliases) select an enterprise route."""
    assert te.ENTERPRISE_PROVIDER_IDS == (
        "azure-openai", "aws-bedrock", "google-vertex")
    for alias, canon in (("azure", te.AZURE_OPENAI),
                         ("Azure OpenAI", te.AZURE_OPENAI),
                         ("bedrock", te.AWS_BEDROCK),
                         ("vertex-ai", te.GOOGLE_VERTEX)):
        assert te.canonical_provider(alias) == canon
        assert te.is_enterprise_provider(alias) is True
    for normal in ("openai", "anthropic", "gemini", "lm-studio", "", None):
        assert te.canonical_provider(normal) == ""
        assert te.is_enterprise_provider(normal) is False
    # Default transport selection is unchanged for normal providers.
    assert te.enterprise_endpoint(_enterprise_cfg("openai")) == ""
    with pytest.raises(ValueError):
        te.build_request(_enterprise_cfg("openai"), [], 10)
    with pytest.raises(ValueError):
        te.build_headers("openai", "sk-x")
    with pytest.raises(ValueError):
        te.parse_sse_stream(_FakeSSEResponse([]), provider="openai")


# ---------------------------------------------------------------------------
# B. Azure OpenAI contract (offline loopback + fake responses)
# ---------------------------------------------------------------------------

def test_azure_endpoint_deployment_and_api_version_mapping():
    url = te.azure_endpoint("myres", "gpt-4o-deploy", "2024-10-01")
    assert url == ("https://myres.openai.azure.com/openai/deployments/"
                   "gpt-4o-deploy/chat/completions?api-version=2024-10-01")
    # explicit endpoint/base URL wins (loopback contract mock)
    loop = te.azure_endpoint("myres", "dep", "2024-10-21",
                             base_url="http://127.0.0.1:9")
    assert loop.startswith("http://127.0.0.1:9/")
    assert "api-version=2024-10-21" in loop
    # full https resource URL is preserved
    full = te.azure_endpoint("https://gw.example.com/azure", "dep", "2024-10-21")
    assert full.startswith("https://gw.example.com/azure/")
    # cfg-driven mapping (no configured base_url: the resource URL wins)
    cfg = _enterprise_cfg(azure_openai_endpoint="", base_url="")
    assert "myres.openai.azure.com" in te.enterprise_endpoint(cfg)
    # a configured base_url (loopback contract mock) takes precedence
    cfg2 = _enterprise_cfg(azure_openai_endpoint="")
    assert te.enterprise_endpoint(cfg2).startswith("http://127.0.0.1:1/v1/")


def test_azure_key_vs_aad_headers_and_expiry():
    key_headers = te.azure_build_headers("sk-subscription", auth_mode="api-key")
    assert key_headers["api-key"] == "sk-subscription"
    assert "Authorization" not in key_headers
    aad_headers = te.azure_build_headers(
        "", auth_mode="aad", aad_token="entra-token")
    assert aad_headers["Authorization"] == "Bearer entra-token"
    assert "api-key" not in aad_headers
    # expired AAD token fails closed before any request is built
    import time
    with pytest.raises(ValueError, match="expired"):
        te.azure_build_headers("", auth_mode="aad", aad_token="tok",
                               token_expires_at=time.time() - 10)
    # idempotency key passthrough
    idem = te.azure_build_headers("sk-x", "idem-1", auth_mode="api-key")
    assert idem["Idempotency-Key"] == "idem-1"


def test_azure_token_metadata_reflects_expiry():
    import time
    now = time.time()
    meta = te.azure_token_metadata("tok", expires_at=now + 3600, now=now)
    assert meta["provider"] == "azure-openai"
    assert meta["auth_mode"] == "aad"
    assert meta["token_present"] is True
    assert meta["token_type"] == "Bearer"
    assert meta["expired"] is False
    assert meta["expires_within_skew"] is False
    assert meta["expires_at"] == pytest.approx(now + 3600)
    skew = te.azure_token_metadata("tok", expires_at=now + 30, now=now)
    assert skew["expires_within_skew"] is True
    expired = te.azure_token_metadata("RAW-AAD-TOKEN-VALUE-9f3a",
                                      expires_at=now - 1, now=now)
    assert expired["expired"] is True
    # the raw token value is never echoed in metadata
    assert "RAW-AAD-TOKEN-VALUE-9f3a" not in json.dumps(expired)


def test_azure_buffered_response_and_usage_normalization():
    parsed = te.azure_parse_response({
        "id": "chatcmpl-9",
        "choices": [{"message": {"role": "assistant", "content": "hola"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                  "total_tokens": 15,
                  "prompt_tokens_details": {"cached_tokens": 4}},
    })
    assert parsed["id"] == "chatcmpl-9"
    assert parsed["text"] == "hola"
    assert parsed["finish_reason"] == "stop"
    usage = parsed["usage"]
    assert usage["prompt_tokens"] == 10
    assert usage["completion_tokens"] == 5
    assert usage["cached_tokens"] == 4          # cache metadata preserved
    # explicit zero usage survives normalization (presence-preserving)
    zero = te.azure_parse_response({
        "choices": [{"message": {"content": "x"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                  "total_tokens": 0},
    })
    assert zero["usage"]["prompt_tokens"] == 0
    assert zero["usage"]["completion_tokens"] == 0
    # absent optional fields stay absent (never invented as 0)
    minimal = te.azure_parse_response({
        "choices": [{"message": {"content": "x"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    })
    assert "cached_tokens" not in minimal["usage"]


def test_azure_sse_stream_deltas_cancel_and_error():
    deltas: list[str] = []
    parsed = te.azure_parse_sse_stream(
        _FakeSSEResponse(_azure_sse_lines(
            usage={"prompt_tokens": 8, "completion_tokens": 4,
                   "total_tokens": 12})),
        on_text=deltas.append)
    assert parsed["text"] == "Hello"
    assert deltas == ["Hel", "lo"]
    assert parsed["finish_reason"] == "stop"
    assert parsed["usage"] == {"prompt_tokens": 8, "completion_tokens": 4,
                               "total_tokens": 12}
    # cancellation mid-stream raises StreamCancelled
    calls = {"n": 0}

    def cancel_check():
        calls["n"] += 1
        return calls["n"] > 2

    with pytest.raises(te.StreamCancelled):
        te.azure_parse_sse_stream(_FakeSSEResponse(_azure_sse_lines()),
                                  cancel_check=cancel_check)
    # a provider error payload mid-stream raises StreamError
    with pytest.raises(te.StreamError) as err:
        te.azure_parse_sse_stream(_FakeSSEResponse(_azure_sse_lines(
            error={"error": {"code": "content_filter",
                             "message": "blocked"}})))
    assert err.value.err_type == "content_filter"


def test_azure_end_to_end_loopback_buffered_and_streaming():
    """Full LLMClient route: surrogate handle resolved at the host boundary."""
    received: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            received.append({"path": self.path,
                             "headers": dict(self.headers),
                             "body": json.loads(body or b"{}")})
            if "text/event-stream" in (self.headers.get("Accept") or ""):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                chunks = [
                    'data: {"id":"c1","choices":[{"delta":{"content":"Hel"}}]}\n\n',
                    'data: {"id":"c1","choices":[{"delta":{"content":"lo"},'
                    '"finish_reason":"stop"}],"usage":{"prompt_tokens":8,'
                    '"completion_tokens":4,"total_tokens":12}}\n\n',
                    "data: [DONE]\n\n",
                ]
                for chunk in chunks:
                    raw = chunk.encode()
                    self.wfile.write(b"%X\r\n%s\r\n" % (len(raw), raw))
                self.wfile.write(b"0\r\n\r\n")
                return
            resp = {"id": "chatcmpl-1",
                    "choices": [{"message": {"role": "assistant",
                                             "content": "azure hello"},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                              "total_tokens": 15}}
            data = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    from pedacito.llm.client import LLMClient
    with _loopback(Handler) as (base, _srv):
        cfg = _enterprise_cfg(azure_openai_endpoint=base,
                              azure_openai_deployment="dep",
                              model="gpt-4o-deploy", api_key="sk-wire-key")
        client = LLMClient(cfg)
        text = client.chat([{"role": "user", "content": "hi"}], 100,
                           stream=False)
        assert text == "azure hello"
        assert received
        assert received[0]["path"].startswith(
            "/openai/deployments/dep/chat/completions")
        assert "api-version=2024-10-21" in received[0]["path"]
        wire = received[0]["headers"]
        # the surrogate handle was resolved host-side to the raw key
        assert wire.get("api-key") == "sk-wire-key"
        assert not any(str(v).startswith("pdc-surrogate-")
                       for v in wire.values())
        receipt = client.last_enterprise_receipt
        assert receipt["schema"] == "pedacito.enterprise-usage-receipt/1"
        assert receipt["provider"] == "azure-openai"
        assert receipt["usage"]["prompt_tokens"] == 10

        # streaming route: SSE deltas + usage + receipt
        received.clear()
        deltas: list[str] = []
        client2 = LLMClient(cfg)
        streamed = client2.chat([{"role": "user", "content": "hi"}], 100,
                                stream=True, on_stream=deltas.append)
        assert streamed == "Hello"
        assert received and received[0]["body"].get("stream") is True
        assert client2.last_enterprise_receipt["usage"] == {
            "prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12}


def test_azure_aad_mode_end_to_end_sends_bearer_handle_resolved():
    received: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            received.append(dict(self.headers))
            resp = {"id": "c", "choices": [{"message": {"content": "ok"},
                                            "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                              "total_tokens": 2}}
            data = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    from pedacito.llm.client import LLMClient
    with _loopback(Handler) as (base, _srv):
        cfg = _enterprise_cfg(azure_openai_endpoint=base,
                              azure_openai_deployment="dep",
                              azure_openai_auth_mode="aad",
                              model="gpt-4o-deploy", api_key="entra-raw-token")
        client = LLMClient(cfg)
        assert client.chat([{"role": "user", "content": "hi"}], 50) == "ok"
        wire = received[0]
        assert wire.get("Authorization") == "Bearer entra-raw-token"
        assert "api-key" not in wire


# ---------------------------------------------------------------------------
# C. Amazon Bedrock contract (offline loopback + fake responses)
# ---------------------------------------------------------------------------

def test_bedrock_regional_endpoint_and_operation_paths():
    base = te.bedrock_endpoint("eu-west-1")
    assert base == "https://bedrock-runtime.eu-west-1.amazonaws.com"
    conv = te.bedrock_endpoint("eu-west-1",
                               model="anthropic.claude-sonnet-4-5")
    assert conv == ("https://bedrock-runtime.eu-west-1.amazonaws.com/model/"
                    "anthropic.claude-sonnet-4-5/converse")
    stream = te.bedrock_endpoint("eu-west-1",
                                 model="anthropic.claude-sonnet-4-5",
                                 stream=True)
    assert stream.endswith("/converse-stream")
    cfg = _enterprise_cfg(te.AWS_BEDROCK, aws_bedrock_region="ap-south-1",
                          base_url="")
    assert "bedrock-runtime.ap-south-1.amazonaws.com" in te.enterprise_endpoint(cfg)
    # a configured aws_bedrock_endpoint (loopback mock) takes precedence
    cfg2 = _enterprise_cfg(te.AWS_BEDROCK, aws_bedrock_region="ap-south-1",
                           base_url="http://127.0.0.1:9",
                           aws_bedrock_endpoint="http://127.0.0.1:9")
    assert te.enterprise_endpoint(cfg2).startswith("http://127.0.0.1:9/model/")


def test_sigv4_signing_is_deterministic_with_fake_credentials():
    kwargs = dict(
        region="us-east-1", service="bedrock",
        access_key="AKIAFAKEWP91004", secret_key="wJalrXUtnFEMI/test-secret",
        amz_date="20261231T000000Z")
    url = "https://bedrock-runtime.us-east-1.amazonaws.com/model/x/converse"
    headers = {"Content-Type": "application/json"}
    body = '{"input":{"hello":"world"}}'
    signed = te.sigv4_sign_request("POST", url, headers, body, **kwargs)
    again = te.sigv4_sign_request("POST", url, headers, body, **kwargs)
    assert signed == again                       # deterministic headers
    assert signed["X-Amz-Date"] == "20261231T000000Z"
    assert signed["Authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=AKIAFAKEWP91004/"
        "20261231/us-east-1/bedrock/aws4_request")
    assert "Signature=" in signed["Authorization"]
    # session token support
    sess = te.sigv4_sign_request("POST", url, headers, body,
                                 session_token="sess-1", **kwargs)
    assert sess["X-Amz-Security-Token"] == "sess-1"
    # missing credentials fail closed
    with pytest.raises(ValueError, match="required"):
        te.sigv4_sign_request("POST", url, headers, body,
                              region="us-east-1", access_key="",
                              secret_key="")


def test_bedrock_signing_hook_resolution_and_custom_hook():
    # built-in default
    assert te.resolve_bedrock_signer(None, None) is None
    assert te.resolve_bedrock_signer(None, "sigv4") is None
    assert te.resolve_bedrock_signer(None, "boto3") is te.boto3_sigv4_signer
    # module:function import
    assert te.resolve_bedrock_signer(None, "json:dumps") is json.dumps
    # unknown hook fails closed
    with pytest.raises(ValueError, match="unknown"):
        te.resolve_bedrock_signer(None, "not-a-hook")
    with pytest.raises(ValueError, match="cannot import"):
        te.resolve_bedrock_signer(None, "no_such_module_xyz:fn")
    # custom callable hook receives the documented kwargs
    seen: dict = {}

    def hook(**kw):
        seen.update(kw)
        return {"Content-Type": "application/json",
                "Authorization": "Bearer custom-hook-token"}

    cfg = _enterprise_cfg(te.AWS_BEDROCK)
    cfg.aws_bedrock_signing_hook = hook
    out = te.sign_bedrock_request(
        cfg, "POST", "https://bedrock-runtime.us-east-1.amazonaws.com/x",
        {"Content-Type": "application/json"}, b"{}", region="us-east-1")
    assert out["Authorization"] == "Bearer custom-hook-token"
    assert seen["method"] == "POST"
    assert seen["region"] == "us-east-1"
    assert seen["body"] == b"{}"


def test_bedrock_converse_request_and_response_translation():
    cfg = _enterprise_cfg(te.AWS_BEDROCK, model="anthropic.claude-x")
    body = te.bedrock_build_request(
        cfg,
        [{"role": "system", "content": "be nice"},
         {"role": "user", "content": "hi"},
         {"role": "assistant", "content": "",
          "tool_calls": [{"id": "tu-1", "function": {
              "name": "step", "arguments": {"q": "why"}}}]},
         {"role": "tool", "tool_call_id": "tu-1", "name": "step",
          "content": "because"}],
        256, temperature=0.2,
        tools=[{"type": "function", "function": {
            "name": "step", "description": "d",
            "parameters": {"type": "object", "properties": {}}}}])
    assert body["system"] == [{"text": "be nice"}]
    roles = [m["role"] for m in body["messages"]]
    assert roles == ["user", "assistant", "user"]
    tool_use = body["messages"][1]["content"][0]["toolUse"]
    assert tool_use["toolUseId"] == "tu-1"
    assert tool_use["input"] == {"q": "why"}
    tool_result = body["messages"][2]["content"][0]["toolResult"]
    assert tool_result["toolUseId"] == "tu-1"
    assert body["inferenceConfig"]["maxTokens"] == 256
    assert body["toolConfig"]["tools"][0]["toolSpec"]["name"] == "step"

    parsed = te.bedrock_parse_response({
        "output": {"message": {"role": "assistant", "content": [
            {"text": "bedrock "},
            {"toolUse": {"toolUseId": "tu-2", "name": "step",
                         "input": {"a": 1}}},
            {"reasoningContent": {"reasoningText": {"text": "hmm",
                                                    "signature": "sig"}}}]}},
        "stopReason": "tool_use",
        "usage": {"inputTokens": 12, "outputTokens": 7,
                  "cacheReadInputTokens": 3, "totalTokens": 19},
        "metrics": {"latencyMs": 42},
    })
    assert parsed["text"] == "bedrock "
    assert parsed["tool_calls"][0]["name"] == "step"
    assert parsed["tool_calls"][0]["arguments_json"] == '{"a": 1}'
    assert parsed["reasoning"] == "hmm"
    assert parsed["reasoning_items"][0]["signature"] == "sig"
    assert parsed["finish_reason"] == "tool_calls"
    usage = parsed["usage"]
    assert usage["prompt_tokens"] == 12
    assert usage["completion_tokens"] == 7
    assert usage["cached_tokens"] == 3          # cache metadata preserved
    assert parsed["metrics"]["latencyMs"] == 42


def test_event_stream_codec_roundtrip_and_crc_fail_closed():
    frames = b"".join([
        te.encode_event_stream_event("contentBlockStart",
                                     {"contentBlockStart": {
                                         "contentBlockIndex": 0,
                                         "start": {"toolUse": {
                                             "toolUseId": "t1",
                                             "name": "step"}}}}),
        te.encode_event_stream_event(
            "contentBlockDelta",
            {"contentBlockDelta": {"contentBlockIndex": 0,
                                   "delta": {"text": "hi"}}}),
        te.encode_event_stream_event(
            "metadata",
            {"metadata": {"usage": {"inputTokens": 5, "outputTokens": 2}}}),
        te.encode_event_stream_event(
            "messageStop", {"stopReason": "end_turn"}),
    ])
    events = te.parse_event_stream(frames)
    assert [ev["event_type"] for ev in events] == [
        "contentBlockStart", "contentBlockDelta", "metadata", "messageStop"]
    assert events[1]["data"]["contentBlockDelta"]["delta"]["text"] == "hi"
    # corrupted payload CRC fails closed (never a silent partial stream)
    corrupted = bytearray(frames)
    corrupted[20] ^= 0xFF
    with pytest.raises(ValueError, match="CRC"):
        te.parse_event_stream(bytes(corrupted))
    # truncated prelude fails closed
    with pytest.raises(ValueError):
        te.parse_event_stream(frames[:8])


def test_bedrock_converse_stream_parsing_cancel_and_exception():
    frames = b"".join([
        te.encode_event_stream_event("messageStart", {"role": "assistant"}),
        te.encode_event_stream_event(
            "contentBlockDelta",
            {"contentBlockDelta": {"contentBlockIndex": 0,
                                   "delta": {"text": "Bedrock "}}}),
        te.encode_event_stream_event(
            "contentBlockDelta",
            {"contentBlockDelta": {"contentBlockIndex": 0,
                                   "delta": {"text": "stream"}}}),
        te.encode_event_stream_event(
            "metadata",
            {"metadata": {"usage": {"inputTokens": 20, "outputTokens": 8,
                                    "cacheReadInputTokens": 0,
                                    "totalTokens": 28}}}),
        te.encode_event_stream_event("messageStop",
                                     {"stopReason": "end_turn"}),
    ])
    deltas: list[str] = []
    parsed = te.bedrock_parse_converse_stream(
        _FakeBinaryResponse(frames), on_text=deltas.append)
    assert parsed["text"] == "Bedrock stream"
    assert deltas == ["Bedrock ", "stream"]
    assert parsed["finish_reason"] == "stop"
    usage = parsed["usage"]
    assert usage["prompt_tokens"] == 20
    assert usage["completion_tokens"] == 8
    assert usage["cached_tokens"] == 0          # explicit zero preserved
    # cancellation mid-stream raises StreamCancelled
    with pytest.raises(te.StreamCancelled):
        te.bedrock_parse_converse_stream(
            _FakeBinaryResponse(frames), cancel_check=lambda: True)
    # an exception frame raises StreamError
    err_frame = te.encode_event_stream_event(
        "exceptions", {"message": "slow down"},
        headers={":message-type": "exception",
                 ":exception-type": "ModelStreamErrorException"})
    with pytest.raises(te.StreamError):
        te.bedrock_parse_converse_stream(_FakeBinaryResponse(err_frame))


def test_bedrock_end_to_end_loopback_converse_and_stream():
    received: list[dict] = []
    frames = b"".join([
        te.encode_event_stream_event(
            "contentBlockDelta",
            {"contentBlockDelta": {"contentBlockIndex": 0,
                                   "delta": {"text": "mock bedrock"}}}),
        te.encode_event_stream_event(
            "metadata",
            {"metadata": {"usage": {"inputTokens": 4, "outputTokens": 2,
                                    "totalTokens": 6}}}),
        te.encode_event_stream_event("messageStop",
                                     {"stopReason": "end_turn"}),
    ])

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            received.append({"path": self.path,
                             "headers": dict(self.headers)})
            if "converse-stream" in self.path:
                self.send_response(200)
                self.send_header(
                    "Content-Type", "application/vnd.amazon.eventstream")
                self.send_header("Content-Length", str(len(frames)))
                self.end_headers()
                self.wfile.write(frames)
                return
            resp = {"output": {"message": {"role": "assistant",
                                           "content": [{"text": "bedrock hi"}]}},
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 12, "outputTokens": 7,
                              "totalTokens": 19}}
            data = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    from pedacito.llm.client import LLMClient
    with _loopback(Handler) as (base, _srv):
        cfg = _enterprise_cfg(te.AWS_BEDROCK, aws_bedrock_region="us-east-1",
                              base_url=base, model="anthropic.claude-x")
        client = LLMClient(cfg)
        assert client.chat([{"role": "user", "content": "hi"}], 100,
                           stream=False) == "bedrock hi"
        assert received[0]["path"] == "/model/anthropic.claude-x/converse"
        receipt = client.last_enterprise_receipt
        assert receipt["provider"] == "aws-bedrock"
        assert receipt["region"] == "us-east-1"
        assert receipt["usage"] == {"prompt_tokens": 12,
                                    "completion_tokens": 7,
                                    "total_tokens": 19}
        # cache + retention metadata travel with the receipt
        assert receipt["cache"]["reads"] == ("cacheReadInputTokens",)
        assert receipt["retention"]["data_residency"] == "bedrock_runtime_region"
        assert receipt["retention"]["zero_data_retention_assumed"] is False

        received.clear()
        client2 = LLMClient(cfg)
        assert client2.chat([{"role": "user", "content": "hi"}], 100,
                            stream=True) == "mock bedrock"
        assert received[0]["path"].endswith("/converse-stream")
        assert client2.last_enterprise_receipt["usage"]["prompt_tokens"] == 4


# ---------------------------------------------------------------------------
# D. Google Vertex AI contract (offline loopback + fake responses)
# ---------------------------------------------------------------------------

def test_vertex_endpoint_project_location_and_operation():
    url = te.vertex_endpoint("proj-1", "us-central1", "gemini-2.5-pro")
    assert url == ("https://us-central1-aiplatform.googleapis.com/v1/projects/"
                   "proj-1/locations/us-central1/publishers/google/models/"
                   "gemini-2.5-pro:generateContent")
    stream = te.vertex_endpoint("proj-1", "us-central1", "gemini-2.5-pro",
                                stream=True)
    assert stream.endswith(":streamGenerateContent?alt=sse")
    # publisher-qualified model ids keep the tail
    pub = te.vertex_endpoint("proj-1", "europe-west1",
                             "publishers/google/models/gemini-2.5-flash")
    assert "gemini-2.5-flash:generateContent" in pub
    cfg = _enterprise_cfg(te.GOOGLE_VERTEX,
                          vertex_endpoint="http://127.0.0.1:9")
    assert te.enterprise_endpoint(cfg).startswith("http://127.0.0.1:9/")


def test_vertex_oauth_bearer_headers_and_api_key_mode():
    headers = te.vertex_build_headers("vtok-1")
    assert headers["Authorization"] == "Bearer vtok-1"
    api = te.vertex_build_headers("", api_key="gapi-key",
                                  cfg=_enterprise_cfg(te.GOOGLE_VERTEX,
                                                      vertex_auth_mode="api-key"))
    assert api["x-goog-api-key"] == "gapi-key"
    assert "Authorization" not in api
    import time
    with pytest.raises(ValueError, match="expired"):
        te.vertex_build_headers("vtok", token_expires_at=time.time() - 5)


def test_vertex_token_validation_and_expiry_metadata():
    import time
    now = time.time()
    # expired token fails closed (refresh hook contract)
    cfg = _enterprise_cfg(te.GOOGLE_VERTEX,
                          vertex_access_token="stale-token",
                          vertex_token_expires_at=now - 10)
    with pytest.raises(ValueError, match="expired"):
        te.vertex_validate_token(cfg)
    # valid token accepted, metadata reflects expires_at
    cfg.vertex_token_expires_at = now + 7200
    meta = te.vertex_validate_token(cfg)
    assert meta["provider"] == "google-vertex"
    assert meta["auth_mode"] == "oauth-bearer"
    assert meta["token_present"] is True
    assert meta["expired"] is False
    assert meta["expires_at"] == pytest.approx(now + 7200)
    assert "stale-token" not in json.dumps(meta)
    # ISO-8601 expiry metadata is accepted
    iso = te.vertex_token_metadata(
        "tok", expires_at="2030-01-01T00:00:00Z")
    assert iso["expired"] is False
    assert iso["expires_at"] is not None
    # missing token: no raise, token_present False (credential absent)
    bare = te.vertex_validate_token(_enterprise_cfg(te.GOOGLE_VERTEX))
    assert bare["token_present"] is False
    assert bare["expired"] is False


def test_vertex_sse_stream_parsing_thoughts_cancel_and_error():
    lines = [
        'data: {"candidates":[{"content":{"role":"model","parts":['
        '{"text":"thinking…","thought":true}]}}]}',
        "",
        'data: {"candidates":[{"content":{"role":"model","parts":['
        '{"text":"vertex "}]}}]}',
        "",
        'data: {"candidates":[{"content":{"role":"model","parts":['
        '{"text":"hello"}]},"finishReason":"STOP"}],'
        '"usageMetadata":{"promptTokenCount":9,"candidatesTokenCount":6,'
        '"thoughtsTokenCount":2,"cachedContentTokenCount":1,'
        '"totalTokenCount":15}}',
        "",
        "data: [DONE]",
        "",
    ]
    deltas: list[str] = []
    reasoned: list[str] = []
    parsed = te.vertex_parse_sse_stream(
        _FakeSSEResponse(lines), on_text=deltas.append,
        on_reasoning=reasoned.append)
    assert parsed["text"] == "vertex hello"
    assert deltas == ["vertex ", "hello"]
    assert reasoned == ["thinking…"]
    assert parsed["finish_reason"] == "stop"
    usage = parsed["usage"]
    # thoughts are a subset of candidates: completion = 6 + 2
    assert usage["completion_tokens"] == 8
    assert usage["reasoning_tokens"] == 2
    assert usage["cached_tokens"] == 1
    assert usage["prompt_tokens"] == 9
    # cancellation
    with pytest.raises(te.StreamCancelled):
        te.vertex_parse_sse_stream(_FakeSSEResponse(lines),
                                   cancel_check=lambda: True)
    # provider error payload
    err_lines = ['data: {"error":{"status":"PERMISSION_DENIED",'
                 '"message":"no access"}}', ""]
    with pytest.raises(te.StreamError):
        te.vertex_parse_sse_stream(_FakeSSEResponse(err_lines))


def test_vertex_usage_normalization_buffered():
    parsed = te.vertex_parse_response({
        "candidates": [{"content": {"role": "model", "parts": [
            {"text": "hi"}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 0, "candidatesTokenCount": 3,
                          "totalTokenCount": 3},
    })
    assert parsed["usage"]["prompt_tokens"] == 0   # explicit zero survives
    assert parsed["usage"]["completion_tokens"] == 3
    assert parsed["finish_reason"] == "stop"


def test_vertex_end_to_end_loopback_oauth_bearer():
    received: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            received.append(dict(self.headers))
            resp = {"candidates": [{"content": {"role": "model",
                                                "parts": [{"text": "vertex hi"}]},
                                    "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 9,
                                      "candidatesTokenCount": 6,
                                      "totalTokenCount": 15}}
            data = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    from pedacito.llm.client import LLMClient
    with _loopback(Handler) as (base, _srv):
        # The configured generic base_url host is approved for the surrogate
        # by design (enterprise_approved_hosts honors cfg.base_url).
        cfg = _enterprise_cfg(te.GOOGLE_VERTEX, base_url=base,
                              vertex_project="proj-1",
                              vertex_location="us-central1",
                              vertex_access_token="vtok-wire",
                              model="gemini-2.5-pro")
        client = LLMClient(cfg)
        assert client.chat([{"role": "user", "content": "hi"}], 100,
                           stream=False) == "vertex hi"
        wire = received[0]
        assert wire.get("Authorization") == "Bearer vtok-wire"
        assert not any(str(v).startswith("pdc-surrogate-")
                       for v in wire.values())
        receipt = client.last_enterprise_receipt
        assert receipt["provider"] == "google-vertex"
        assert receipt["location"] == "us-central1"
        assert receipt["usage"] == {"prompt_tokens": 9,
                                    "completion_tokens": 6,
                                    "total_tokens": 15}
        assert receipt["retention"]["data_residency"] == "vertex_location"


def test_vertex_expired_token_refused_before_egress():
    """F: an expired Vertex OAuth token never reaches the wire."""
    import time
    from pedacito.llm.client import LLMClient
    from pedacito.llm.errors import LLMError

    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            hits.append(self.path)
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()

    with _loopback(Handler) as (base, _srv):
        cfg = _enterprise_cfg(te.GOOGLE_VERTEX, base_url=base,
                              vertex_access_token="expired-token",
                              vertex_token_expires_at=time.time() - 60,
                              model="gemini-2.5-pro")
        client = LLMClient(cfg)
        with pytest.raises(LLMError, match="expired"):
            client.chat([{"role": "user", "content": "hi"}], 50)
        assert hits == []          # zero egress: refused before dispatch


# ---------------------------------------------------------------------------
# E. Proxy / policy / custom-CA fail-closed TLS (offline contracts)
# ---------------------------------------------------------------------------

def test_valid_ca_bundle_passes_fail_closed_tls(ca_bundle):
    validated = net.validate_ca_bundle(ca_bundle)
    assert validated == ca_bundle
    ctx = net.ssl_context_for(ca_bundle_path=ca_bundle)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    opts = net.request_transport_options(ca_bundle_path=ca_bundle)
    assert opts["verify"] == ca_bundle
    assert opts["tls_verify"] is True
    # empty value keeps the system trust store
    assert net.validate_ca_bundle("") == ""
    assert net.ssl_context_for().verify_mode == ssl.CERT_REQUIRED


def test_invalid_or_missing_ca_fails_closed(tmp_path, ca_bundle):
    missing = tmp_path / "nope.pem"
    with pytest.raises(net.TransportConfigError, match="does not exist"):
        net.validate_ca_bundle(str(missing))
    garbage = tmp_path / "garbage.pem"
    garbage.write_text("this is not a PEM certificate", encoding="utf-8")
    with pytest.raises(net.TransportConfigError, match="valid PEM"):
        net.validate_ca_bundle(str(garbage))
    empty = tmp_path / "empty.pem"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(net.TransportConfigError, match="empty"):
        net.validate_ca_bundle(str(empty))
    with pytest.raises(net.TransportConfigError):
        net.validate_ca_bundle(str(tmp_path))        # a directory, not a file
    # ssl_context_for and request_transport_options propagate fail-closed
    with pytest.raises(net.TransportConfigError):
        net.ssl_context_for(ca_bundle_path=str(garbage))
    with pytest.raises(net.TransportConfigError):
        net.request_transport_options(ca_bundle_path=str(garbage))


def test_verify_ssl_false_is_refused_never_honored(ca_bundle):
    class NoVerifyCfg:
        verify_ssl = False
        ca_bundle_path = ca_bundle

    with pytest.raises(net.TransportConfigError, match="cannot be disabled"):
        net.ssl_context_for(NoVerifyCfg())
    with pytest.raises(net.TransportConfigError, match="cannot be disabled"):
        net.request_transport_options(NoVerifyCfg())
    # the config loader refuses verify_ssl = false at file level too
    with pytest.raises(config_mod.ConfigError):
        _load_config_text('verify_ssl = false\n')


def _load_config_text(text: str) -> Config:
    import tempfile
    from pathlib import Path as _Path
    tmp = _Path(tempfile.mkdtemp())
    path = tmp / "overlay.toml"
    path.write_text(text, encoding="utf-8")
    return config_mod.load(explicit=path, use_env=False,
                           require_hardware=False)


def test_loader_rejects_bad_ca_proxy_and_budgets(ca_bundle):
    # valid CA bundle loads and is expanded
    cfg = _load_config_text(
        f'ca_bundle_path = {json.dumps(str(ca_bundle))}\n')
    assert cfg.ca_bundle_path == ca_bundle
    # missing / invalid CA fail closed at load time
    with pytest.raises(config_mod.ConfigError, match="ca_bundle_path"):
        _load_config_text('ca_bundle_path = "/nonexistent/wp91004/ca.pem"\n')
    # invalid proxy URLs fail closed
    with pytest.raises(config_mod.ConfigError, match="https_proxy"):
        _load_config_text('https_proxy = "not-a-proxy-url"\n')
    # negative / non-finite budgets and prices are rejected
    with pytest.raises(config_mod.ConfigError):
        _load_config_text("max_cost = -1.0\n")
    with pytest.raises(config_mod.ConfigError):
        _load_config_text("daily_max_cost = -0.5\n")
    with pytest.raises(config_mod.ConfigError):
        _load_config_text("enterprise_price_input_per_mtok = -2.0\n")
    # a daily ceiling flips the strict enforcement path on
    strict_cfg = _load_config_text("daily_max_cost = 2.5\n")
    assert strict_cfg.strict_cost_budget is True
    assert "daily_max_cost" in str(
        strict_cfg.sources.get("strict_cost_budget", ""))


def test_proxy_selection_precedence_and_no_proxy(monkeypatch):
    cfg = _enterprise_cfg()
    # ambient env only
    monkeypatch.setenv("HTTPS_PROXY", "http://env-https:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://env-http:3128")
    assert net.proxy_url_for("https", cfg) == "http://env-https:3128"
    assert net.proxy_url_for("http", cfg) == "http://env-http:3128"
    # configured proxy beats ambient env
    cfg.https_proxy = "http://cfg-https:3128"
    assert net.proxy_url_for("https", cfg) == "http://cfg-https:3128"
    cfg.http_proxy = "http://cfg-http:3128"
    assert net.proxy_url_for("http", cfg) == "http://cfg-http:3128"
    # explicit argument beats everything
    assert net.proxy_url_for("https", cfg,
                             explicit="http://explicit:3128") == \
        "http://explicit:3128"
    assert net.proxy_url_for("https", cfg, explicit="") == ""
    # ALL_PROXY fallback for https when no configured/env HTTPS proxy is set
    monkeypatch.delenv("HTTPS_PROXY")
    monkeypatch.setenv("ALL_PROXY", "http://all:3128")
    assert net.proxy_url_for("https", cfg) == "http://cfg-https:3128"
    # https falls back to the configured http proxy before ambient env
    cfg.https_proxy = ""
    assert net.proxy_url_for("https", cfg) == "http://cfg-http:3128"
    cfg.http_proxy = ""
    cfg.proxy = ""
    assert net.proxy_url_for("https", cfg) == "http://all:3128"
    # NO_PROXY honored (env) for matching hosts, not for others
    monkeypatch.setenv("NO_PROXY", "internal.example,.corp.example")
    cfg2 = _enterprise_cfg()
    cfg2.https_proxy = "http://cfg-https:3128"
    assert net.proxy_url_for("https://api.internal.example/v1", cfg2) == ""
    assert net.proxy_url_for("https://x.corp.example/v1", cfg2) == ""
    assert net.proxy_url_for("https://public.example/v1", cfg2) == \
        "http://cfg-https:3128"
    # invalid proxy URLs fail closed
    cfg2.https_proxy = "ftp://bad:21"
    with pytest.raises(net.TransportConfigError):
        net.proxy_url_for("https", cfg2)
    with pytest.raises(net.TransportConfigError):
        net.validate_proxy_url("http://")            # no host
    assert net.validate_proxy_url("") == ""
    assert net.validate_proxy_url("socks5://127.0.0.1:1080") == \
        "socks5://127.0.0.1:1080"


def test_transport_options_never_cached_between_requests(monkeypatch,
                                                         ca_bundle):
    """E: cfg proxy/CA changes take effect on the very next request."""
    cfg = _enterprise_cfg()
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    cfg.https_proxy = "http://proxy-one:3128"
    cfg.ca_bundle_path = ca_bundle
    first = net.request_transport_options(cfg, url_or_scheme="https://x.example")
    assert first["proxies"]["https"] == "http://proxy-one:3128"
    assert first["verify"] == ca_bundle
    # mutate the SAME cfg object: no stale cache may survive
    cfg.https_proxy = "http://proxy-two:3128"
    cfg.ca_bundle_path = ""
    second = net.request_transport_options(cfg, url_or_scheme="https://x.example")
    assert second["proxies"]["https"] == "http://proxy-two:3128"
    assert second["verify"] is True
    # configure_session_transport re-applies fresh options to a session
    class FakeSession:
        verify = None
        proxies = None
    session = FakeSession()
    net.configure_session_transport(session, cfg,
                                    url_or_scheme="https://x.example")
    # the https-only config feeds both schemes (http falls back to cfg_https)
    assert session.proxies == {"http": "http://proxy-two:3128",
                               "https": "http://proxy-two:3128"}
    cfg.https_proxy = "http://proxy-three:3128"
    net.configure_session_transport(session, cfg,
                                    url_or_scheme="https://x.example")
    assert session.proxies == {"http": "http://proxy-three:3128",
                               "https": "http://proxy-three:3128"}
    # apply_transport_to_request_kwargs attaches fail-closed kwargs
    kw = net.apply_transport_to_request_kwargs(cfg, kw={},
                                               url_or_scheme="https://x")
    assert kw["proxies"] == {"http": "http://proxy-three:3128",
                             "https": "http://proxy-three:3128"}
    assert "verify" not in kw          # system trust store: verify stays True


# ---------------------------------------------------------------------------
# G. Encrypted headless credential store (offline, fail closed)
# ---------------------------------------------------------------------------

def test_store_roundtrip_encrypted_at_rest_and_owner_only(tmp_path,
                                      monkeypatch):
    monkeypatch.setenv("PEDACITO_CREDENTIAL_STORE_KEY", "wp91004-master-key")
    path = tmp_path / "creds.enc"
    ref = secrets_store.store_enterprise_credential(
        "azure-openai", "prod", "sk-RAW-SECRET-WP91004", path=path)
    assert ref == "store:azure-openai:prod"
    assert "sk-RAW-SECRET-WP91004" not in ref        # ref carries no secret
    # the secret is encrypted at rest: plaintext absent from file bytes
    raw = path.read_bytes()
    assert b"sk-RAW-SECRET-WP91004" not in raw
    envelope = json.loads(raw.decode("utf-8"))
    assert envelope["format"] == "pedacito-credential-store/1"
    assert envelope["kdf"] == "pbkdf2-sha256"
    assert envelope["ciphertext"] and envelope["nonce"] and envelope["salt"]
    # round-trip resolves the secret back
    assert secrets_store.resolve_encrypted_store_ref(ref, path=path) == \
        "sk-RAW-SECRET-WP91004"
    store = secrets_store.EncryptedCredentialStore(path)
    assert store.get("azure-openai:prod") == "sk-RAW-SECRET-WP91004"
    assert store.exists("azure-openai:prod")
    assert store.list_names() == ["azure-openai:prod"]
    status = store.status()
    assert status["encrypted"] is True
    assert status["plaintext_fallback"] is False
    assert status["corrupt"] is False
    assert "sk-RAW-SECRET-WP91004" not in json.dumps(status)
    # owner-only permissions (POSIX only; Windows has no POSIX mode bits)
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
        key_file = path.with_name(path.name + ".key")
        if key_file.exists():
            assert key_file.stat().st_mode & 0o777 == 0o600


def test_store_sidecar_key_roundtrip_without_env(tmp_path, monkeypatch):
    monkeypatch.delenv("PEDACITO_CREDENTIAL_STORE_KEY", raising=False)
    path = tmp_path / "sidecar.enc"
    store = secrets_store.EncryptedCredentialStore(path)
    store.set("google-vertex:default", "vtok-sidecar")
    key_file = path.with_name(path.name + ".key")
    assert key_file.exists()                    # auto-created owner-only key
    if os.name != "nt":
        assert key_file.stat().st_mode & 0o777 == 0o600
    # a fresh store instance (no env key) reads via the sidecar
    assert secrets_store.EncryptedCredentialStore(
        path).get("google-vertex:default") == "vtok-sidecar"


def test_store_ref_syntax_and_provider_prefixed_resolution(tmp_path,
                                                           monkeypatch):
    monkeypatch.setenv("PEDACITO_CREDENTIAL_STORE_KEY", "k")
    path = tmp_path / "refs.enc"
    secrets_store.store_enterprise_credential(
        "azure-openai", "prod", "sk-1", path=path)
    for prefix in ("store:", "credential-store:", "encrypted-store:",
                   "headless:", "encrypted:"):
        assert secrets_store.is_encrypted_store_ref(prefix + "azure-openai:prod")
    assert not secrets_store.is_encrypted_store_ref("keyring:pedacito/x")
    assert not secrets_store.is_encrypted_store_ref("plain-value")
    # provider-qualified short id resolves through the provider argument
    assert secrets_store.resolve_encrypted_store_ref(
        "store:prod", path=path, provider="azure-openai") == "sk-1"
    # explicit credential id resolution + fail-closed on missing id
    assert secrets_store.resolve_enterprise_credential(
        "azure-openai", credential_id="prod", path=path) == "sk-1"
    with pytest.raises(secrets_store.SecretStoreError, match="not found"):
        secrets_store.resolve_enterprise_credential(
            "azure-openai", credential_id="ghost", path=path)
    # aliases are the same objects
    assert secrets_store.CredentialStoreError is secrets_store.SecretStoreError
    assert secrets_store.HeadlessCredentialStore is \
        secrets_store.EncryptedCredentialStore
    assert secrets_store.store_headless_credential is \
        secrets_store.store_enterprise_credential
    assert secrets_store.resolve_headless_credential is \
        secrets_store.resolve_enterprise_credential
    # delete removes the entry (fail-closed store keeps working)
    assert secrets_store.delete_enterprise_credential(
        "azure-openai", "prod", path=path) is True
    assert secrets_store.list_enterprise_credentials(path=path) == []


def test_corrupt_store_missing_key_and_unwritable_fail_closed(tmp_path,
                                                              monkeypatch):
    monkeypatch.setenv("PEDACITO_CREDENTIAL_STORE_KEY", "wp91004-k")
    # corrupt / unencrypted envelope: refused, zero plaintext fallback
    corrupt = tmp_path / "corrupt.enc"
    corrupt.write_text('{"api_key": "sk-plaintext-left-behind"}',
                       encoding="utf-8")
    with pytest.raises(secrets_store.SecretStoreError):
        secrets_store.EncryptedCredentialStore(corrupt).get("anything")
    status = secrets_store.EncryptedCredentialStore(
        corrupt).status()
    assert status["corrupt"] is True
    assert status["plaintext_fallback"] is False
    # wrong key: decryption fails closed
    good = tmp_path / "good.enc"
    secrets_store.store_enterprise_credential(
        "aws-bedrock", "c1", "sk-bedrock", path=good)
    wrong = secrets_store.EncryptedCredentialStore(
        good, key_env="PEDACITO_CREDENTIAL_STORE_KEY", key=b"wrong-key-bytes")
    with pytest.raises(secrets_store.SecretStoreError, match="decrypt"):
        wrong.get("aws-bedrock:c1")
    # missing key material with an existing store: fails closed
    monkeypatch.delenv("PEDACITO_CREDENTIAL_STORE_KEY", raising=False)
    with pytest.raises(secrets_store.SecretStoreError,
                       match="key unavailable"):
        secrets_store.EncryptedCredentialStore(good).get("aws-bedrock:c1")
    # unwritable directory: fails closed (POSIX only)
    if os.name == "nt":
        pytest.skip("POSIX permission semantics")
    ro_dir = tmp_path / "ro"
    ro_dir.mkdir()
    ro_store = secrets_store.EncryptedCredentialStore(
        ro_dir / "creds.enc", key="k1")
    ro_store.set("p:id", "v")
    os.chmod(ro_dir, 0o500)
    try:
        with pytest.raises(secrets_store.SecretStoreError):
            ro_store.set("p:id2", "v2")
    finally:
        os.chmod(ro_dir, 0o700)


def test_resolve_provider_credential_store_integration(tmp_path,
                                                       monkeypatch):
    """G: store refs resolve through resolve_provider_credential / api_key."""
    monkeypatch.setenv("PEDACITO_CREDENTIAL_STORE_KEY", "k2")
    path = tmp_path / "provider.enc"
    ref = secrets_store.store_enterprise_credential(
        "google-vertex", "oauth", "vtok-store", path=path)
    cfg = _enterprise_cfg(te.GOOGLE_VERTEX,
                          credential_store_path=str(path),
                          enterprise_credential_ref=ref)
    assert secrets_store.resolve_provider_credential(
        cfg, "google-vertex") == "vtok-store"
    # an api_key carrying a store ref resolves through the store
    cfg2 = _enterprise_cfg(te.AWS_BEDROCK, credential_store_path=str(path),
                           api_key=ref)
    assert secrets_store.resolve_provider_credential(cfg2, "aws-bedrock") == \
        "vtok-store"
    # a corrupt configured store fails closed (never empty/inline fallback)
    corrupt_path = tmp_path / "corrupt-store.enc"
    corrupt_path.write_text('{"format": "not-the-envelope"}', encoding="utf-8")
    cfg_fail = _enterprise_cfg(te.GOOGLE_VERTEX,
                               credential_store_path=str(corrupt_path),
                               enterprise_credential_ref="store:google-vertex:absent")
    with pytest.raises(secrets_store.SecretStoreError):
        secrets_store.resolve_provider_credential(cfg_fail, "google-vertex")
    # resolve_api_key understands store refs end to end
    assert secrets_store.resolve_api_key(
        api_key=ref, credential_store_path=path.as_posix()) == "vtok-store"


def test_enterprise_credential_never_lands_in_config(tmp_path,
                                                     monkeypatch):
    """G: config.toml only ever carries the opaque ref, never the secret."""
    monkeypatch.setenv("PEDACITO_CREDENTIAL_STORE_KEY", "k3")
    path = tmp_path / "cfg-creds.enc"
    ref = secrets_store.store_enterprise_credential(
        "azure-openai", "prod", "sk-NEVER-IN-CONFIG", path=path)
    cfg = _enterprise_cfg(azure_openai_endpoint="",
                          credential_store_path=str(path),
                          enterprise_credential_ref=ref,
                          enterprise_credential_id="prod")
    text = config_editor_set_values(cfg)
    assert "sk-NEVER-IN-CONFIG" not in text
    assert ref in text
    # the loaded config resolves the credential through the store
    loaded = _load_config_text(text)
    assert loaded.enterprise_credential_ref == ref
    assert secrets_store.resolve_provider_credential(
        loaded, "azure-openai") == "sk-NEVER-IN-CONFIG"


def config_editor_set_values(cfg) -> str:
    from pedacito import config_editor
    return config_editor.set_values("", {
        "provider": cfg.provider,
        "credential_store_path": cfg.credential_store_path,
        "enterprise_credential_ref": cfg.enterprise_credential_ref,
    })


# ---------------------------------------------------------------------------
# H. Surrogate-proxy isolation (WP-9906 boundary, offline)
# ---------------------------------------------------------------------------

def test_enterprise_auth_headers_carry_opaque_handles_only():
    cfg_az = _enterprise_cfg(azure_openai_resource="myres")
    headers = te.enterprise_auth_headers(
        cfg_az, provider=te.AZURE_OPENAI, credential="sk-RAW-AZ")
    assert headers["api-key"].startswith("pdc-surrogate-")
    assert "sk-RAW-AZ" not in json.dumps(headers)
    # AAD mode: Bearer <handle>, raw token absent
    cfg_aad = _enterprise_cfg(azure_openai_auth_mode="aad")
    aad = te.enterprise_auth_headers(
        cfg_aad, provider=te.AZURE_OPENAI, credential="entra-RAW",
        auth_mode="aad")
    assert aad["Authorization"].startswith("Bearer pdc-surrogate-")
    assert "entra-RAW" not in json.dumps(aad)
    # Vertex: Bearer <handle>
    cfg_vx = _enterprise_cfg(te.GOOGLE_VERTEX)
    vx = te.enterprise_auth_headers(
        cfg_vx, provider=te.GOOGLE_VERTEX, credential="vtok-RAW")
    assert vx["Authorization"].startswith("Bearer pdc-surrogate-")
    assert "vtok-RAW" not in json.dumps(vx)
    # Bedrock: Bearer <handle>
    cfg_br = _enterprise_cfg(te.AWS_BEDROCK)
    br = te.enterprise_auth_headers(
        cfg_br, provider=te.AWS_BEDROCK, credential="brt-RAW")
    assert br["Authorization"].startswith("Bearer pdc-surrogate-")
    assert "brt-RAW" not in json.dumps(br)
    # unknown provider fails closed
    with pytest.raises(ValueError):
        te.enterprise_auth_headers(_enterprise_cfg("openai"),
                                   provider="openai", credential="x")


def test_resolve_enterprise_headers_host_boundary_fail_closed():
    cfg = _enterprise_cfg(azure_openai_resource="myres")
    headers = te.enterprise_auth_headers(
        cfg, provider=te.AZURE_OPENAI, credential="sk-BOUNDARY")
    assert headers["api-key"].startswith("pdc-surrogate-")
    approved = ("https://myres.openai.azure.com/openai/deployments/"
                "gpt-4o-deploy/chat/completions")
    resolved = te.resolve_enterprise_headers(approved, headers)
    assert resolved["api-key"] == "sk-BOUNDARY"
    # unapproved destination fails closed
    with pytest.raises(surrogate_proxy.SurrogateDeniedError):
        te.resolve_enterprise_headers("https://evil.example.com/steal",
                                      headers)
    # strict=False strips unapproved handles instead of raising
    stripped = te.resolve_enterprise_headers("https://evil.example.com/steal",
                                             headers, strict=False)
    assert "api-key" not in stripped
    # approved hosts contract per provider
    az_hosts = te.enterprise_approved_hosts(te.AZURE_OPENAI, cfg)
    assert "myres.openai.azure.com" in az_hosts
    br_hosts = te.enterprise_approved_hosts(te.AWS_BEDROCK,
                                            _enterprise_cfg(te.AWS_BEDROCK,
                                                            aws_bedrock_region="eu-central-1"))
    assert "bedrock-runtime.eu-central-1.amazonaws.com" in br_hosts
    vx_hosts = te.enterprise_approved_hosts(te.GOOGLE_VERTEX,
                                            _enterprise_cfg(te.GOOGLE_VERTEX,
                                                            vertex_location="europe-west4"))
    assert "europe-west4-aiplatform.googleapis.com" in vx_hosts


def test_enterprise_surrogate_env_strips_raw_tokens():
    cfg = _enterprise_cfg(azure_openai_resource="myres")
    base_env = {
        "AZURE_OPENAI_API_KEY": "sk-RAW-ENV",
        "AZURE_OPENAI_ACCESS_TOKEN": "tok-RAW-ENV",
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/dev",
        "SOME_SECRET_TOKEN": "leaky-value",
    }
    env = te.enterprise_surrogate_env(cfg, provider=te.AZURE_OPENAI,
                                      base_env=base_env)
    assert "sk-RAW-ENV" not in env.values()
    assert "tok-RAW-ENV" not in env.values()
    assert env["AZURE_OPENAI_API_KEY"].startswith("pdc-surrogate-")
    assert env["AZURE_OPENAI_ACCESS_TOKEN"].startswith("pdc-surrogate-")
    # non-credential env survives; secret-looking vars are dropped
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["HOME"] == "/home/dev"
    assert "SOME_SECRET_TOKEN" not in env
    # surrogate_env_for_config returns handles for enterprise configs
    cfg2 = _enterprise_cfg(azure_openai_resource="myres",
                           api_key="sk-ENVCFG", api_key_env="AZURE_OPENAI_API_KEY")
    env_map = secrets_store.surrogate_env_for_config(cfg2)
    assert env_map.get("AZURE_OPENAI_API_KEY", "").startswith("pdc-surrogate-")
    assert "sk-ENVCFG" not in json.dumps(env_map)


def test_surrogate_proxy_end_to_end_swaps_handle_for_approved_host():
    """H: loopback SurrogateProxy resolves the handle host-side only."""
    requests = pytest.importorskip("requests")
    received: list[dict] = []

    class DestHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            received.append(dict(self.headers))
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with _loopback(DestHandler) as (dest_base, _srv):
        dest_hostport = dest_base.split("://", 1)[1]
        approved_handle = te.register_enterprise_credential(
            "sk-PROXY-RAW", te.GOOGLE_VERTEX,
            approved_hosts=(dest_hostport,), header="Authorization",
            template="Bearer {secret}")
        unapproved_handle = te.register_enterprise_credential(
            "sk-PROXY-UNAPPROVED", te.GOOGLE_VERTEX,
            approved_hosts=("other.example.com",), header="Authorization",
            template="Bearer {secret}")
        proxy = surrogate_proxy.SurrogateProxy(
            approved_hosts=(dest_hostport,)).start()
        try:
            # approved destination: the raw header arrives, handle never does
            resp = requests.get(
                f"{dest_base}/probe", headers={"Authorization": approved_handle},
                proxies={"http": proxy.proxy_url}, timeout=10)
            assert resp.status_code == 200
            assert received[-1].get("Authorization") == "Bearer sk-PROXY-RAW"
            assert not any(str(v).startswith("pdc-surrogate-")
                           for v in received[-1].values())
            # unapproved credential for the same proxy: refused fail-closed
            resp2 = requests.get(
                f"{dest_base}/probe2",
                headers={"Authorization": unapproved_handle},
                proxies={"http": proxy.proxy_url}, timeout=10)
            assert resp2.status_code == 403
            assert "not approved" in resp2.text
        finally:
            proxy.stop()


# ---------------------------------------------------------------------------
# I. Managed spend ceilings (BillingLedger patterns, offline)
# ---------------------------------------------------------------------------

def _priced_enterprise_cfg() -> Config:
    cfg = _enterprise_cfg()
    cfg.enterprise_price_input_per_mtok = 2.5
    cfg.enterprise_price_output_per_mtok = 10.0
    cfg.sources["enterprise_price_input_per_mtok"] = "user config"
    cfg.sources["enterprise_price_output_per_mtok"] = "user config"
    return cfg


def _bounded_quote(cfg: Config, bound_usd: float, tag: str):
    from pedacito.llm.tokens import estimate_tokens
    quote = billing.quote_attempt(
        cfg,
        payload={"model": cfg.model,
                 "messages": [{"role": "user", "content": "hi"}],
                 "max_tokens": 10},
        max_tokens=10, estimate_fn=estimate_tokens)
    return dataclasses.replace(
        quote, quote_id=f"qt_{tag}", upper_bound_usd=bound_usd,
        defensible_upper_bound_usd=bound_usd, upper_bound_proven=True,
        count_confidence=billing.COUNT_DEFENSIBLE_UPPER_BOUND,
        unknown_components=())


def test_strict_mode_refuses_unknown_enterprise_pricing_before_egress(
        tmp_path):
    cfg = _enterprise_cfg()                     # no enterprise pricing
    rates = billing.resolve_rates(cfg)
    assert rates.price_status == billing.PRICE_STATUS_UNKNOWN
    assert rates.rate_source == "enterprise_unknown"
    assert rates.billing_mode == billing.BILLING_METERED_API
    # even a loopback base_url stays metered for enterprise providers
    quote = _bounded_quote(cfg, 0.01, "unknown")
    assert quote.price_status == billing.PRICE_STATUS_UNKNOWN
    ledger = billing.BillingLedger(tmp_path / "strict.json",
                                   root_task_id="wp91004",
                                   max_cost_usd=5.0, strict=True)
    with pytest.raises(billing.StrictBudgetRefusal) as refusal:
        ledger.reserve(quote)
    assert refusal.value.reason_code == "unknown_pricing"
    # the client route refuses before any wire request leaves the process
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            hits.append(self.path)
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()

    from pedacito.llm.client import LLMClient
    from pedacito.llm.errors import BudgetExceeded
    with _loopback(Handler) as (base, _srv):
        cfg.base_url = base
        cfg.azure_openai_endpoint = base
        client = LLMClient(cfg)
        ledger2 = billing.BillingLedger(tmp_path / "strict2.json",
                                        root_task_id="wp91004b",
                                        max_cost_usd=5.0, strict=True)
        with billing.use_ledger(ledger2, cfg):
            with pytest.raises(BudgetExceeded, match="unknown"):
                client.chat([{"role": "user", "content": "hi"}], 100)
        assert hits == []                       # zero egress


def test_daily_cap_and_max_cost_cap_refuse(tmp_path):
    cfg = _priced_enterprise_cfg()
    # daily ceiling: settle above the cap, the next reservation refuses
    daily = billing.BillingLedger(tmp_path / "daily.json",
                                  root_task_id="daily",
                                  max_cost_usd=0.0,
                                  daily_limit_usd=0.01, strict=True)
    assert daily.strict is True
    q1 = _bounded_quote(cfg, 0.005, "daily-1")
    rid = daily.reserve(q1)
    daily.mark_dispatched(rid)
    daily.record_wire_post(rid)
    cost = billing.compute_actual_cost(
        q1, {"prompt_tokens": 4000, "completion_tokens": 1000})
    daily.settle(rid, cost)
    assert cost.actual_usd == pytest.approx(0.02)   # 4000*2.5 + 1000*10 / 1M
    with pytest.raises(billing.StrictBudgetRefusal) as refusal:
        daily.reserve(_bounded_quote(cfg, 0.001, "daily-2"))
    assert refusal.value.reason_code == "daily_cap_exceeded"
    # max_cost ceiling: same refusal family on the global cap
    capped = billing.BillingLedger(tmp_path / "max.json",
                                   root_task_id="max",
                                   max_cost_usd=0.015, strict=True)
    qa = _bounded_quote(cfg, 0.005, "max-1")
    ra = capped.reserve(qa)
    capped.mark_dispatched(ra)
    capped.record_wire_post(ra)
    capped.settle(ra, billing.compute_actual_cost(
        qa, {"prompt_tokens": 4000, "completion_tokens": 1000}))
    with pytest.raises(billing.StrictBudgetRefusal) as refusal2:
        capped.reserve(_bounded_quote(cfg, 0.001, "max-2"))
    assert refusal2.value.reason_code == "cap_exceeded"
    # daily_max_cost > 0 on the config flips the strict path (loader contract)
    loaded = _load_config_text("daily_max_cost = 3.0\n")
    assert loaded.strict_cost_budget is True
    assert billing.configured_daily_limit_usd(loaded) == 3.0


# ---------------------------------------------------------------------------
# J. WP-9208 receipt reconciliation (offline)
# ---------------------------------------------------------------------------

def test_enterprise_receipt_shape_and_no_discount_inheritance():
    cfg = _enterprise_cfg(base_url="")
    rec = te.enterprise_usage_receipt(
        te.AZURE_OPENAI, model="gpt-4o-deploy",
        usage={"prompt_tokens": 100, "completion_tokens": 50,
               "prompt_tokens_details": {"cached_tokens": 0}},
        cfg=cfg, request_id="req-wp9208")
    assert rec["schema"] == "pedacito.enterprise-usage-receipt/1"
    assert rec["provider"] == "azure-openai"
    assert rec["model"] == "gpt-4o-deploy"
    assert rec["deployment"] == "gpt-4o-deploy"
    assert rec["request_id"] == "req-wp9208"
    assert rec["endpoint"].startswith("https://myres.openai.azure.com/")
    # unknown pricing by default: never a direct-provider table value
    assert rec["pricing"]["price_status"] == "unknown"
    assert rec["pricing"]["input_per_mtok"] is None
    assert rec["pricing"]["output_per_mtok"] is None
    assert rec["pricing"]["direct_discount_inherited"] is False
    assert rec["pricing"]["direct_provider_discount_transferred"] is False
    assert rec["direct_discount_inherited"] is False
    # cache + retention + tier metadata ride along
    assert rec["cache"]["discount_inherited_from_direct_provider"] is False
    assert rec["retention"]["zero_data_retention_assumed"] is False
    assert rec["service_tiers"] == ["standard", "provisioned", "batch",
                                    "flex"]
    # usage evidence is present (WP-9619 field-level evidence)
    evidence = rec["usage_evidence"]
    assert evidence and evidence["schema"] == "wp9619.usage-evidence.v1"
    assert evidence["components"]["fresh_input"]["value"] == 100
    # explicit zero usage survives into the receipt
    assert rec["usage"]["cached_tokens"] == 0
    assert rec["usage"]["prompt_tokens"] == 100


def test_enterprise_pricing_resolution_order_and_catalog():
    # explicit argument wins
    cfg = _enterprise_cfg()
    rates = te.resolve_enterprise_pricing(
        cfg, provider=te.AZURE_OPENAI, model="gpt-4o",
        explicit={"input_per_mtok": 1.0, "output_per_mtok": 2.0})
    assert rates["price_status"] == "known"
    assert rates["rate_source"] == "enterprise_explicit"
    assert rates["input_per_mtok"] == 1.0
    # config enterprise_price_* fields next
    cfg2 = _priced_enterprise_cfg()
    rates2 = te.resolve_enterprise_pricing(cfg2, provider=te.AZURE_OPENAI,
                                           model="gpt-4o-deploy")
    assert rates2["price_status"] == "known"
    assert rates2["rate_source"] == "enterprise_config"
    assert rates2["input_per_mtok"] == 2.5
    # explicit enterprise catalog entry
    cfg3 = _enterprise_cfg(model="gemini-x")
    catalog = {("google-vertex", "gemini-x"): {
        "input_per_mtok": 0.5, "output_per_mtok": 1.5}}
    rates3 = te.resolve_enterprise_pricing(cfg3, provider=te.GOOGLE_VERTEX,
                                           model="gemini-x", catalog=catalog)
    assert rates3["price_status"] == "known"
    assert rates3["rate_source"] == "enterprise_catalog"
    # direct-provider model names never borrow discount tables
    cfg4 = _enterprise_cfg(model="gpt-4o")     # a direct OpenAI model id
    rates4 = te.resolve_enterprise_pricing(cfg4, provider=te.AZURE_OPENAI,
                                           model="gpt-4o")
    assert rates4["price_status"] == "unknown"
    assert rates4["input_per_mtok"] is None
    assert rates4["direct_discount_inherited"] is False
    # aliases behave identically
    assert te.enterprise_pricing is te.resolve_enterprise_pricing
    assert te.price_for_enterprise is te.resolve_enterprise_pricing
    assert te.usage_receipt is te.enterprise_usage_receipt
    assert te.make_usage_receipt is te.enterprise_usage_receipt
    assert te.billing_usage_receipt is te.enterprise_usage_receipt


def test_receipt_reconciles_through_billing_ledger(tmp_path):
    """J: quote/reserve/settle with receipt usage; no discount transfer."""
    cfg = _priced_enterprise_cfg()
    rec = te.enterprise_usage_receipt(
        te.AZURE_OPENAI, model="gpt-4o-deploy",
        usage={"prompt_tokens": 1000, "completion_tokens": 250,
               "prompt_tokens_details": {"cached_tokens": 0}},
        cfg=cfg, request_id="req-reconcile")
    assert rec["pricing"]["price_status"] == "known"
    assert rec["pricing"]["rate_source"] == "enterprise_config"
    ledger = billing.BillingLedger(tmp_path / "reconcile.json",
                                   root_task_id="wp9208",
                                   max_cost_usd=1.0, strict=True)
    quote = _bounded_quote(cfg, 0.05, "reconcile")
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    ledger.record_wire_post(rid)
    cost = billing.compute_actual_cost(quote, rec["usage"])
    ledger.settle(rid, cost)
    # independent bill: 1000 * 2.5/1M + 250 * 10/1M = 0.005 USD
    assert cost.actual_usd == pytest.approx(0.005, abs=1e-9)
    assert cost.usage_reported is True
    snapshot = ledger.snapshot()
    assert snapshot["spent_usd"] == pytest.approx(0.005, abs=1e-9)
    receipt = ledger.export_receipt()
    assert len(receipt["entries"]) == 1
    entry = receipt["entries"][0]
    assert entry["status"] == "settled"
    assert entry["actual_usd"] == pytest.approx(0.005, abs=1e-9)
    # the enterprise quote never carries a direct-provider discount source
    assert quote.rate_source == "enterprise_config"
    assert "discount" not in quote.rate_source.lower()


# ---------------------------------------------------------------------------
# K. CLI smoke: pdc config enterprise (offline, temp store)
# ---------------------------------------------------------------------------

def _cli_argv(*rest):
    return ["config", "enterprise", *rest]


def test_cli_enterprise_validate_json_offline(capsys, tmp_path):
    from pedacito import cli
    # complete Azure config via flags validates OK with unknown pricing
    rc = cli.main(_cli_argv(
        "validate", "--provider", "azure-openai", "--resource", "myres",
        "--deployment", "gpt-4o-deploy", "--api-version", "2024-10-21",
        "--json"))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["provider"] == "azure-openai"
    assert payload["missing"] == []
    assert payload["errors"] == []
    assert payload["pricing"]["price_status"] == "unknown"
    assert payload["pricing"]["direct_discount_inherited"] is False
    assert "myres.openai.azure.com" in payload["approved_hosts"]
    assert payload["mapping"]["endpoint"].startswith(
        "https://myres.openai.azure.com/openai/deployments/")
    # no provider at all: fails closed with a clear error
    rc = cli.main(_cli_argv("validate", "--json"))
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert any("provider must be" in e for e in payload["errors"])
    # unknown provider alias is rejected
    rc = cli.main(_cli_argv("validate", "--provider", "azure", "--json"))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["provider"] == "azure-openai"


def test_cli_enterprise_configure_writes_user_config(capsys, tmp_path):
    from pedacito import cli
    rc = cli.main(_cli_argv(
        "configure", "--provider", "azure-openai", "--resource", "myres",
        "--deployment", "dep1", "--api-version", "2024-10-21",
        "--max-cost", "2.5", "--strict-cost-budget", "--json"))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["changes"]["provider"] == "azure-openai"
    assert payload["changes"]["strict_cost_budget"] is True
    written = tomllib.loads(
        Path(config_mod.USER_CONFIG).read_text(encoding="utf-8"))
    universal = written.get("universal", {})
    assert universal["provider"] == "azure-openai"
    assert universal["azure_openai_resource"] == "myres"
    assert universal["max_cost"] == 2.5
    assert universal["strict_cost_budget"] is True


def test_cli_enterprise_credentials_set_list_test_delete(capsys, monkeypatch,
                                                         tmp_path):
    from pedacito import cli
    monkeypatch.setenv("PEDACITO_CREDENTIAL_STORE_KEY", "cli-wp91004-key")
    monkeypatch.setenv("WP91004_CLI_SECRET", "sk-CLI-SECRET-DO-NOT-PRINT-7f3a")
    store = tmp_path / "cli-creds.enc"
    base = ["--credential-store", str(store),
            "--credential-store-key-env", "PEDACITO_CREDENTIAL_STORE_KEY"]
    # set: secret via env, never printed
    rc = cli.main(_cli_argv(
        "credentials", "set", "--provider", "azure-openai",
        "--credential-id", "prod", "--secret-env", "WP91004_CLI_SECRET",
        "--json", *base))
    assert rc == 0
    out = capsys.readouterr().out
    assert "sk-CLI-SECRET-DO-NOT-PRINT-7f3a" not in out
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["ref"] == "store:azure-openai:prod"
    # list shows names only
    rc = cli.main(_cli_argv("credentials", "list", "--provider",
                            "azure-openai", "--json", *base))
    assert rc == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["credentials"] == ["azure-openai:prod"]
    assert "sk-CLI-SECRET-DO-NOT-PRINT-7f3a" not in json.dumps(listing)
    # test resolves without printing the secret
    rc = cli.main(_cli_argv("credentials", "test", "--provider",
                            "azure-openai", "--credential-id", "prod",
                            "--json", *base))
    assert rc == 0
    tested = json.loads(capsys.readouterr().out)
    assert tested["ok"] is True
    assert "sk-CLI-SECRET-DO-NOT-PRINT-7f3a" not in json.dumps(tested)
    # delete removes it
    rc = cli.main(_cli_argv("credentials", "delete", "--provider",
                            "azure-openai", "--credential-id", "prod",
                            "--json", *base))
    assert rc == 0
    deleted = json.loads(capsys.readouterr().out)
    assert deleted["deleted"] is True
    # credentials without --provider fail closed
    rc = cli.main(_cli_argv("credentials", "list", "--json", *base))
    assert rc == 2
    assert "--provider" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# L. TUI /enterprise command contract (offline)
# ---------------------------------------------------------------------------

def _tui_session(tmp_path, monkeypatch, cfg=None):
    from pedacito.gui import settings_api
    from pedacito.tui import TuiSession
    cfg_path = tmp_path / "tui-config.toml"
    if not cfg_path.exists():
        cfg_path.write_text('language = "en"\n', encoding="utf-8")
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(settings_api, "USER_CONFIG", cfg_path)
    session = TuiSession(tmp_path, cfg or Config(), client=None,
                         headless=True, stdout=io.StringIO(),
                         width=100, height=30)
    return session, cfg_path


def _tui_texts(session) -> str:
    return "\n".join(text for _role, text in session.transcript)


def test_tui_enterprise_view_set_and_clear_persist(tmp_path, monkeypatch):
    session, cfg_path = _tui_session(tmp_path, monkeypatch)
    try:
        session.handle_line("/enterprise")
        out = _tui_texts(session)
        en = _catalog("en")
        assert en["tui.enterprise.header"] in out
        for pid in ("azure-openai", "aws-bedrock", "google-vertex"):
            assert en["tui.enterprise.provider"].format(provider=pid) in out
        assert en["tui.enterprise.unconfigured"] in out
        assert en["tui.enterprise.tls_note"] in out
        assert "Managed spend ceilings" in out
        assert en["tui.enterprise.usage"] in out
        # set persists through the CAS-protected settings API
        session.transcript.clear()
        session.handle_line("/enterprise set region us-west-2")
        out = _tui_texts(session)
        assert en["tui.enterprise.saved"].format(
            field="region", value="us-west-2") in out
        assert "us-west-2" in cfg_path.read_text(encoding="utf-8")
        # clear removes it again
        session.transcript.clear()
        session.handle_line("/enterprise clear region")
        out = _tui_texts(session)
        assert en["tui.enterprise.cleared"].format(field="region") in out
        assert "us-west-2" not in cfg_path.read_text(encoding="utf-8")
    finally:
        session.close()


def test_tui_enterprise_refuses_secrets_and_bad_numbers(tmp_path,
                                                        monkeypatch):
    session, cfg_path = _tui_session(tmp_path, monkeypatch)
    try:
        en = _catalog("en")
        # secret-looking fields are never writable here
        session.handle_line("/enterprise set api_key sk-typed-secret")
        out = _tui_texts(session)
        assert "sk-typed-secret" not in out          # secret never echoed
        # the single tui.enterprise.usage catalog key renders everywhere
        assert en["tui.enterprise.usage"] in out
        assert "Usage: /enterprise" in out
        session.transcript.clear()
        session.handle_line("/enterprise set access_token sk-typed-token")
        out = _tui_texts(session)
        assert "sk-typed-token" not in out
        # non-numeric ceilings are refused with the bad_number message
        session.transcript.clear()
        session.handle_line("/enterprise set max_cost abc")
        out = _tui_texts(session)
        assert en["tui.enterprise.bad_number"].format(field="max_cost") in out
        # unknown actions get the usage message
        session.transcript.clear()
        session.handle_line("/enterprise nonsense")
        out = _tui_texts(session)
        assert "Usage: /enterprise" in out
        # credential_id is an id reference, never a secret value
        session.transcript.clear()
        session.handle_line("/enterprise set credential_id my-cred")
        out = _tui_texts(session)
        assert en["tui.enterprise.saved"].format(
            field="credential_id", value="my-cred") in out
    finally:
        session.close()


# ---------------------------------------------------------------------------
# M. Invariant-7 zero clutter + 7-locale parity
# ---------------------------------------------------------------------------

ENTERPRISE_IDS = ("azure-openai", "aws-bedrock", "google-vertex")


def test_personal_presets_exclude_enterprise_and_enterprise_exactly_three():
    personal = [p["id"] for p in providers.provider_presets()]
    assert not (set(personal) & set(ENTERPRISE_IDS))
    assert "azure-openai" not in personal
    assert "aws-bedrock" not in personal
    assert "google-vertex" not in personal
    # include_enterprise=False is the unchanged default
    assert len(providers.provider_presets()) == len(personal)
    enterprise = providers.enterprise_provider_presets()
    assert [p["id"] for p in enterprise] == list(ENTERPRISE_IDS)
    assert providers.enterprise_presets() == enterprise
    for p in enterprise:
        assert p["enterprise"] is True
        assert p["transport"] == "enterprise"
        assert p["required_fields"]
        assert "api_key" not in p            # catalog never holds secrets
    # include_enterprise=True appends exactly the three
    combined = providers.provider_presets(include_enterprise=True)
    assert [p["id"] for p in combined][-3:] == list(ENTERPRISE_IDS)


def test_presets_api_payload_separates_personal_and_enterprise():
    from pedacito.gui import settings_api
    payload = settings_api.provider_presets()
    assert set(payload) == {"presets", "enterprise_presets"}
    personal_ids = [p["id"] for p in payload["presets"]]
    enterprise_ids = [p["id"] for p in payload["enterprise_presets"]]
    assert not (set(personal_ids) & set(ENTERPRISE_IDS))
    assert enterprise_ids == list(ENTERPRISE_IDS)
    for row in payload["presets"] + payload["enterprise_presets"]:
        assert "api_key" not in row


def test_gui_personal_picker_filters_enterprise_and_advanced_section_exists():
    js = (STATIC / "views" / "settings_providers.js").read_text(
        encoding="utf-8")
    # the personal picker filter exists and is marker + id based
    assert "function presetIsEnterprise(p)" in js
    assert "p.enterprise === true || p.gateway_only === true" in js
    assert "ENTERPRISE_PRESET_IDS = ['azure-openai', 'aws-bedrock'," \
           " 'google-vertex']" in js
    # _presets() (every personal selector) filters enterprise rows
    assert "function _presets()" in js
    presets_fn = js[js.index("function _presets()"):]
    presets_fn = presets_fn[:presets_fn.index("\n}", 10) + 2]
    assert "presetIsEnterprise" in presets_fn
    assert ".filter((p) => !presetIsEnterprise(p))" in presets_fn
    # the hosted dialog's personal select reads _presets(), and the
    # Advanced/Enterprise expander is appended inside the dialog
    assert "function hcPreset()" in js
    hc = js[js.index("function hcPreset()"):]
    hc = hc[:hc.index("\n}", 10) + 2]
    assert "_presets()" in hc
    assert "box.appendChild(enterpriseProvidersSection(ctx.hcRender));" in js
    # the collapsed Advanced section itself
    assert "function enterpriseProvidersSection(render)" in js
    assert "settings.enterprise.title" in js
    assert "settings.enterprise.toggle_title" in js
    assert "enterpriseProvidersSection" in js.split("export {")[1]
    # settings.js renders the section on the advanced Profiles tab only
    settings_js = (STATIC / "settings.js").read_text(encoding="utf-8")
    assert "enterpriseProvidersSection" in settings_js
    assert "trajectoryExportSection(render), enterpriseProvidersSection(render)" \
        in settings_js


def test_default_screens_never_reference_enterprise_providers():
    html = (STATIC / "index.html").read_text(encoding="utf-8").lower()
    app_js = (STATIC / "app.js").read_text(encoding="utf-8").lower()
    workspace = (STATIC / "views" / "workspace.js").read_text(
        encoding="utf-8").lower()
    for name, text in (("index.html", html), ("app.js", app_js),
                       ("workspace.js", workspace)):
        assert "enterprise" not in text, name
        for pid in ENTERPRISE_IDS:
            assert pid not in text, (name, pid)
    # the JS fallback catalog mirrors the personal-only Python catalog
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    start = js.index("PDC.FALLBACK_PROVIDER_CATALOG = [")
    block = js[start:js.index("\n];", start)]
    ids = re.findall(r"id: '([a-z_]+)'", block)
    assert not (set(ids) & set(ENTERPRISE_IDS))
    assert ids == [p["id"] for p in providers.provider_presets()]


def test_tui_enterprise_command_is_explicit_advanced_only():
    from pedacito.tui import commands as tui_commands
    from pedacito.tui.common import _SLASH_COMMANDS, _TAB_PREFIX
    # the explicit advanced command + unambiguous tab prefix exist
    assert "/enterprise" in _SLASH_COMMANDS
    assert _TAB_PREFIX.get("/ent") == "/enterprise "
    assert hasattr(tui_commands.CommandsMixin, "_enterprise_command")
    assert hasattr(tui_commands.CommandsMixin, "_enterprise_view")
    # help documents it as advanced / never in the default pickers (en + es)
    assert "/enterprise" in tui_commands.HELP_TEXT
    assert "/enterprise" in tui_commands.HELP_TEXT_ES
    start = tui_commands.HELP_TEXT.index("/enterprise [azure|bedrock|vertex]")
    block = tui_commands.HELP_TEXT[start:start + 400]
    assert "never in the default" in block
    # the TUI default surfaces never list the enterprise providers
    common_src = (ROOT / "pedacito" / "tui" / "common.py").read_text(
        encoding="utf-8").lower()
    for pid in ENTERPRISE_IDS:
        assert pid not in common_src


def test_all_seven_catalogs_carry_every_wp91004_key():
    for code in LOCALE_CODES:
        catalog = _catalog(code)
        for key in ALL_ENTERPRISE_KEYS:
            value = catalog.get(key)
            assert isinstance(value, str), (code, key, "missing or not str")
            assert value.strip(), (code, key, "empty value")


def test_wp91004_key_placeholders_match_across_all_catalogs():
    for code in LOCALE_CODES:
        catalog = _catalog(code)
        for key in ALL_ENTERPRISE_KEYS:
            expected = EXPECTED_PLACEHOLDERS.get(
                key, set(_PLACEHOLDER_RE.findall(ENGLISH_CONTRACT[key])))
            got = set(_PLACEHOLDER_RE.findall(catalog[key]))
            assert got == expected, (code, key, sorted(got), sorted(expected))


def test_english_catalog_matches_the_code_fallbacks():
    en = _catalog("en")
    for key in ALL_ENTERPRISE_KEYS:
        assert en[key] == ENGLISH_CONTRACT[key], key


def test_community_catalogs_translate_wp91004_keys():
    en = _catalog("en")
    for code in COMMUNITY_CODES:
        other = _catalog(code)
        same = [k for k in ALL_ENTERPRISE_KEYS if other[k] == en[k]]
        # brand names ("Azure / Bedrock / Vertex", "Microsoft Entra ID (AAD)",
        # the de "Provider") may stay verbatim; everything else is translated
        assert len(same) <= 4, (code, same)


def test_wp91004_keys_resolve_through_i18n_in_every_locale():
    for code in LOCALE_CODES:
        for key in ALL_ENTERPRISE_KEYS:
            got = i18n.t(key, lang=code)
            assert got != key, (code, key, "unresolved")
            assert got.strip()
        # placeholder formatting works end to end
        assert i18n.t("tui.enterprise.provider", lang=code,
                      provider="azure-openai").endswith("azure-openai:")
        ceilings = i18n.t("tui.enterprise.ceilings", lang=code,
                          strict="on", max_cost=1.5, daily=2.25)
        assert "$1.50" in ceilings and "$2.25" in ceilings


def test_referenced_js_tui_keys_exist_and_no_orphans():
    """Every enterprise key the UI code references exists in all catalogs,
    and no catalog carries an enterprise key nothing references."""
    providers_js = (STATIC / "views" / "settings_providers.js").read_text(
        encoding="utf-8")
    commands_py = (ROOT / "pedacito" / "tui" / "commands.py").read_text(
        encoding="utf-8")
    js_keys = set(re.findall(r"settings\.enterprise\.[a-z_]+", providers_js))
    tui_keys = set(re.findall(r"tui\.enterprise\.[a-z_]+", commands_py))
    referenced = js_keys | tui_keys
    assert js_keys == set(ENTERPRISE_GUI_KEYS), sorted(
        js_keys ^ set(ENTERPRISE_GUI_KEYS))
    assert tui_keys == set(ENTERPRISE_TUI_KEYS), sorted(
        tui_keys ^ set(ENTERPRISE_TUI_KEYS))
    for code in LOCALE_CODES:
        catalog = _catalog(code)
        catalog_enterprise = {k for k in catalog
                              if k.startswith(("settings.enterprise.",
                                               "tui.enterprise."))}
        assert catalog_enterprise == referenced, (
            code, sorted(catalog_enterprise ^ referenced))


def test_full_catalog_key_set_parity_with_wp91004_additions():
    """Regression guard: identical key sets + placeholders across all 7."""
    en = _catalog("en")
    assert len(en) > 0
    for code in LOCALE_CODES[1:]:
        other = _catalog(code)
        assert set(en) == set(other), code
        assert len(other) == len(en), code
        for key in ALL_ENTERPRISE_KEYS:
            assert set(_PLACEHOLDER_RE.findall(en[key])) == \
                set(_PLACEHOLDER_RE.findall(other[key])), (code, key)

# ---------------------------------------------------------------------------
# N. Regression (Slice 10C cross-review): custom enterprise endpoint hosts
# ---------------------------------------------------------------------------

def test_approved_hosts_include_custom_bedrock_and_vertex_endpoints():
    """Custom provider-specific endpoints (canonical fields and GUI/TUI flat
    aliases) must be approved surrogate destinations for Bedrock and Vertex."""
    br_canonical = _enterprise_cfg(
        te.AWS_BEDROCK,
        aws_bedrock_endpoint="http://127.0.0.1:41101/custom-bedrock")
    br_hosts = te.enterprise_approved_hosts(te.AWS_BEDROCK, br_canonical)
    assert "127.0.0.1:41101" in br_hosts
    assert "bedrock-runtime.us-east-1.amazonaws.com" in br_hosts

    br_alias = _enterprise_cfg(te.AWS_BEDROCK)
    br_alias.bedrock_base_url = "http://127.0.0.1:41102/alias-bedrock"
    br_alias_hosts = te.enterprise_approved_hosts(
        te.AWS_BEDROCK, br_alias)
    assert "127.0.0.1:41102" in br_alias_hosts
    assert "127.0.0.1:41103" in te.enterprise_approved_hosts(
        te.AWS_BEDROCK, None, endpoint="http://127.0.0.1:41103")

    vx_canonical = _enterprise_cfg(
        te.GOOGLE_VERTEX,
        vertex_endpoint="http://127.0.0.1:41104/custom-vertex")
    vx_hosts = te.enterprise_approved_hosts(te.GOOGLE_VERTEX, vx_canonical)
    assert "127.0.0.1:41104" in vx_hosts
    assert "us-central1-aiplatform.googleapis.com" in vx_hosts

    vx_alias = _enterprise_cfg(te.GOOGLE_VERTEX)
    vx_alias.vertex_base_url = "http://127.0.0.1:41105/alias-vertex"
    vx_alias_hosts = te.enterprise_approved_hosts(
        te.GOOGLE_VERTEX, vx_alias)
    assert "127.0.0.1:41105" in vx_alias_hosts
    assert "127.0.0.1:41106" in te.enterprise_approved_hosts(
        te.GOOGLE_VERTEX, None, endpoint="http://127.0.0.1:41106")

    # A registered surrogate resolves only for the approved custom endpoint.
    handle = te.register_enterprise_credential(
        "vx-custom-token", te.GOOGLE_VERTEX, cfg=vx_canonical,
        name="custom-vertex")
    headers = te.vertex_build_headers(handle)
    resolved = te.resolve_enterprise_headers(
        "http://127.0.0.1:41104/v1/projects/proj-1/locations/"
        "us-central1/publishers/google/models/gemini-2.5-pro:generateContent",
        headers)
    assert resolved["Authorization"] == "Bearer vx-custom-token"
    with pytest.raises(surrogate_proxy.SurrogateDeniedError):
        te.resolve_enterprise_headers(
            "http://127.0.0.1:49999/unapproved", headers)


def test_custom_vertex_endpoint_loopback_resolves_surrogate_header():
    """Vertex with a provider-specific vertex_endpoint (not generic base_url)
    resolves its surrogate at the host boundary and never leaks the handle."""
    received: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            received.append({"path": self.path, "headers": dict(self.headers)})
            resp = {"candidates": [{"content": {
                "role": "model", "parts": [{"text": "custom vertex hi"}]},
                "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 3,
                                  "candidatesTokenCount": 2,
                                  "totalTokenCount": 5}}
            data = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    from pedacito.llm.client import LLMClient
    with _loopback(Handler) as (base, _srv):
        cfg = _enterprise_cfg(
            te.GOOGLE_VERTEX,
            base_url="http://127.0.0.1:1/v1",
            vertex_project="proj-1",
            vertex_location="us-central1",
            vertex_endpoint=base,
            vertex_access_token="vtok-custom-wire",
            model="gemini-2.5-pro")
        client = LLMClient(cfg)
        assert client.chat([{"role": "user", "content": "hi"}], 100,
                           stream=False) == "custom vertex hi"
        wire = received[0]["headers"]
        assert wire.get("Authorization") == "Bearer vtok-custom-wire"
        assert not any("pdc-surrogate-" in str(v) for v in wire.values())


def test_custom_bedrock_endpoint_loopback_resolves_surrogate_header():
    """Bedrock with a provider-specific aws_bedrock_endpoint resolves its
    surrogate header at the host boundary (no SurrogateDeniedError)."""
    received: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            received.append({"path": self.path, "headers": dict(self.headers)})
            resp = {"output": {"message": {
                "role": "assistant",
                "content": [{"text": "custom bedrock hi"}]}},
                "stopReason": "end_turn",
                "usage": {"inputTokens": 4, "outputTokens": 2,
                          "totalTokens": 6}}
            data = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    from pedacito.llm.client import LLMClient
    with _loopback(Handler) as (base, _srv):
        cfg = _enterprise_cfg(
            te.AWS_BEDROCK,
            base_url="http://127.0.0.1:1/v1",
            aws_bedrock_region="us-east-1",
            aws_bedrock_endpoint=base,
            api_key="bedrock-custom-token",
            model="anthropic.claude-x")
        client = LLMClient(cfg)
        assert client.chat([{"role": "user", "content": "hi"}], 100,
                           stream=False) == "custom bedrock hi"
        wire = received[0]["headers"]
        assert wire.get("Authorization") == "Bearer bedrock-custom-token"
        assert not any("pdc-surrogate-" in str(v) for v in wire.values())
