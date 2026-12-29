"""WP-9806 (Part B) Slice 5C: hermetic tests for the signed out-of-band
model & provider catalog (WP-9806B).

Coverage map (Plan 05 checklist):

  1. Bundled snapshot: ``pedacito/data/model_catalog.v2.json`` ships
     ``schema_version = 2`` and verifies with the pinned Ed25519 key; every
     entry carries provider/endpoint/upstream/model_id/aliases/revision/
     context_tokens/output_tokens/pricing (input, output, cache_read,
     cache_write, reasoning + long-context breakpoints), deprecated_at,
     source, effective_date and verified_at. Verified ``$0.00`` is preserved
     and distinguished from absent/stale/invalid rates; fuzzy family names
     never bind under strict caps (``model_catalog`` lookup is exact/alias
     only; ``billing.resolve_rates`` + strict ledger refuse unknown pricing).
  2. Lifecycle on an unchanged install (isolated XDG): add a new model family
     via a signed v2 bundle, update a long-context price, retire an alias and
     deprecate an entry; verify lookup/diff fields and activation; roll a bad
     update back to last-known-good and verify revision/content restored.
  3. Lifecycle enforcement: status/check/preview/apply/pin/import/rollback
     with monotonic revision enforcement, pins respected on apply/rollback,
     atomic activation (0o600 temp + fsync + os.replace), LKG/active retained
     on failures (monkeypatched os.replace), concurrent reader threads never
     see partial JSON, and explicit user ``price_*`` overrides plus historical
     BillingLedger receipts are never overwritten.
  4. Adverse security controls: tampered/invalid/missing signature, wrong key
     id, signature length, expired payload, oversized payload (>
     MAX_BUNDLE_BYTES) and oversized detached .sig (> MAX_SIGNATURE_BYTES),
     schema mismatch, unknown-key schema allowlists (catalog/entry/pricing/
     tier), conflicting sources (duplicate entries, alias-vs-alias and
     alias-vs-canonical collisions in both entry orders) fail closed,
     forbidden keys cannot raise spend caps / alter execution policy / install
     code / change credential destinations / base_url credentials, URL scheme
     restriction (https remote, http loopback only, no embedded credentials,
     file/ftp/data refused before urlopen), stale offline cache preserved,
     signed/pinned snapshots never downgraded by unsigned writes
     (write_cache/refresh_catalog/update_catalog), and zero egress on local-only
     operations. Neon-audit regressions: pin atomic ordering restores prior
     pin/LKG/active on failure, pin float/bool/NaN rejected, read_cache serves
     the pinned revision, verified $0.00 resolves EXPLICIT_ZERO with
     signed_catalog source, absent/stale/invalid signed pricing stays unknown,
     signed long-context tiers drive billing.resolve_rates, explicit
     long-context cfg overrides preserved, and fuzzy family roots never bind
     (exact-only builtin matching -> unverified_host_estimate + strict refusal).
  5. CLI ``pdc models update-catalog`` (human + --json, EN/ES localized help,
     --url threading, offline), TUI ``/models catalog status|check|preview
     [FILE]|apply [FILE]|pin REV|import FILE|rollback`` routing to the real
     core API (kwargs cfg, offline guards, pin revision rendering), and the
     GUI ``/api/models/catalog`` settings API + routes (no server needed), all
     offline-safe.
  6. 7-locale parity for ``settings.catalog.*``, ``tui.models.catalog.*`` and
     ``cli.models.catalog.*`` (EN/ES localized; 110 catalog keys per locale).

Everything is offline and hermetic: a network-fail fixture kills any
socket/urlopen that slips through, catalog state lives in a per-test XDG
directory, and test-only pinned signing keys are installed and cleared per
test. The file is ASCII-only so it stays portable under PYTHONIOENCODING=cp1252.
"""
from __future__ import annotations

import base64
import copy
import dataclasses
import hashlib
import hmac
import json
import os
import re
import socket
import stat
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, i18n, model_catalog, providers  # noqa: E402
from pedacito.config import Config  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
SEVEN = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")

DS_URL = "https://api.deepseek.com/v1"
ANTHROPIC_URL = "https://api.anthropic.com/v1"
OPENROUTER_URL = "https://openrouter.ai/api/v1"
GOOGLE_URL = "https://generativelanguage.googleapis.com/v1beta"
LOCAL_URL = "http://127.0.0.1:11434/v1"
TESTPROV_URL = "https://api.testprov.com/v1"
TESTVENDOR_URL = "https://api.testvendor.com/v1"

# Test-only pinned signing key (installed per test by the autouse fixture and
# cleared on teardown; production code never sees it unless injected).
KEY_ID = "wp9806b-test-key"
SECRET = "wp9806b-test-secret"
OTHER_KEY_ID = "wp9806b-other-key"
OTHER_SECRET = "wp9806b-other-secret"


# ============================================================== fixtures
@pytest.fixture(autouse=True)
def _isolate_language(monkeypatch):
    """Pin the process-global i18n language to English (same contract as the
    WP-9806A suite): TUI/GUI/CLI surfaces honour the global language."""
    previous = i18n.get_current_lang()
    monkeypatch.delenv("PEDACITO_LANG", raising=False)
    monkeypatch.delenv("PEDACITO_LANGUAGE", raising=False)
    monkeypatch.setenv("PEDACITO_LANG", "en")
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(var, raising=False)
    i18n.set_current_lang("en")
    yield
    i18n.set_current_lang(previous)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Fail ANY network attempt: catalog lifecycle operations are local-only
    and must never touch the wire unless a test re-installs a fake."""

    def _fail(*args, **kwargs):
        raise AssertionError("network I/O is forbidden in WP-9806B tests")

    monkeypatch.setattr(model_catalog, "urlopen", _fail)
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _fail)
    monkeypatch.setattr(socket, "socket", _fail)
    monkeypatch.setattr(socket, "create_connection", _fail)
    try:
        import urllib3.connectionpool as cp
        monkeypatch.setattr(cp.HTTPConnectionPool, "urlopen", _fail)
        monkeypatch.setattr(cp.HTTPSConnectionPool, "urlopen", _fail)
    except ImportError:  # pragma: no cover - urllib3 is optional here
        pass


@pytest.fixture(autouse=True)
def _test_signing_key():
    """Install the test-only HMAC pinned key; clear every test-injected key
    afterwards so nothing leaks into later tests in the same worker."""
    model_catalog.configure_test_pinned_key(KEY_ID, SECRET)
    yield
    model_catalog.clear_test_pinned_keys()


@pytest.fixture
def iso_xdg(monkeypatch, tmp_path):
    """A throwaway XDG config dir: the active catalog cache, LKG backup and
    pin file all live there, never in the developer's real config."""
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.delenv("PEDACITO_OFFLINE", raising=False)
    return xdg / "pedacito"


class _StubGuiState:
    """The minimal GUI STATE surface the catalog API touches."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.root = None
        self.lock = threading.Lock()
        self.profile_request = ""

    def global_config(self) -> Config:
        return self.cfg


@pytest.fixture
def gui_api(monkeypatch, iso_xdg):
    from pedacito.gui import settings_api
    monkeypatch.setattr(settings_api, "STATE", _StubGuiState(Config()))
    return settings_api


@pytest.fixture
def tui(monkeypatch, iso_xdg):
    """(commands module, harness factory) for `/models catalog` tests."""
    from pedacito.tui import commands as tui_commands

    class Harness(tui_commands.CommandsMixin):
        def __init__(self, cfg):
            self.cfg = cfg
            self.lang = "en"
            self.lines = []
            self._dirty = False

        def _append(self, text, kind="system"):
            self.lines.append((kind, str(text)))

        def run(self, arg):
            self._models_catalog_command(arg)

        def last(self):
            assert self.lines, "TUI catalog command appended nothing"
            return self.lines[-1]

    return tui_commands, Harness


# ============================================================== helpers
def _today():
    return date.today().isoformat()


def _expires():
    return (date.today() + timedelta(days=365)).isoformat()


def _pricing(input_=1.0, output=2.0, cache_read=0.1, cache_write=None,
             reasoning=None, tiers=None, status="verified"):
    p = {"status": status, "currency": "USD", "unit": "per_mtok",
         "input": input_, "output": output}
    if cache_read is not None:
        p["cache_read"] = cache_read
    if cache_write is not None:
        p["cache_write"] = cache_write
    if reasoning is not None:
        p["reasoning"] = reasoning
    if tiers is not None:
        p["long_context"] = tiers
    return p


def _entry(provider, model_id, *, endpoint="", upstream="", aliases=(),
           pricing=None, context_tokens=131072, output_tokens=16384,
           revision=1, deprecated_at=None, source="wp9806b-test"):
    entry = {
        "provider": provider, "model_id": model_id,
        "endpoint": endpoint, "upstream": upstream,
        "aliases": list(aliases),
        "context_tokens": context_tokens, "output_tokens": output_tokens,
        "revision": revision, "deprecated_at": deprecated_at,
        "source": source,
    }
    if pricing is not None:
        entry["pricing"] = pricing
    return entry


def _catalog(revision, entries, *, source="wp9806b-test",
             effective_date=None, verified_at=None, expires_at=None):
    return {
        "schema_version": model_catalog.SCHEMA_VERSION,
        "revision": revision,
        "effective_date": effective_date or _today(),
        "verified_at": verified_at or _today(),
        "expires_at": expires_at or _expires(),
        "source": source,
        "entries": entries,
    }


def _sign(catalog, *, key_id=KEY_ID, secret=SECRET):
    return model_catalog.sign_catalog_bundle_hmac(catalog, key_id=key_id,
                                                  secret=secret)


def _simple_entry(revision_price=1.0):
    return _entry("testprov", "newmodel-1", endpoint=TESTPROV_URL,
                  upstream="testprov",
                  pricing=_pricing(input_=revision_price,
                                   output=revision_price * 3))


def _bundle(revision, *, price=1.0):
    return _sign(_catalog(revision, [_simple_entry(revision_price=price)]))


def _hosted_cfg(model: str, *, base_url: str = DS_URL, profile: str = "p",
                **explicit_prices) -> Config:
    """A hosted config whose active profile carries optional explicit
    price_* overrides (WP-9806A fixture pattern)."""
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = model
    cfg.provider = "openai"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = profile
    cfg.profiles = {profile: {"base_url": base_url, "model": model,
                              "tier": "hosted"}}
    for key, val in explicit_prices.items():
        setattr(cfg, key, val)
        cfg.sources[key] = f"profile '{profile}' (explicit)"
    return cfg


def _quote(cfg: Config, model: str):
    return billing.quote_attempt(
        cfg,
        payload={"model": model,
                 "messages": [{"role": "user", "content": "hi"}],
                 "max_tokens": 128},
        max_tokens=128)


def _locale(code: str) -> dict:
    return json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))


def _bundled_data() -> dict:
    return json.loads(
        model_catalog.bundled_snapshot_path().read_text(encoding="utf-8"))


# ============================================================== 1. bundled snapshot
def test_pinned_production_key_shape():
    raw = base64.b64decode(model_catalog.PINNED_PUBLIC_KEY_B64, validate=True)
    assert len(raw) == 32  # raw Ed25519 public key
    assert model_catalog.PINNED_KEY_ID == "pedacito-catalog-2026-12-26"
    assert set(model_catalog._PINNED_PUBLIC_KEYS) == {
        model_catalog.PINNED_KEY_ID}


def test_bundled_snapshot_path_is_shipped_data():
    path = model_catalog.bundled_snapshot_path()
    assert path.is_file()
    assert path.parent == Path(model_catalog.__file__).parent / "data"
    assert path.name == "model_catalog.v2.json"
    assert path.stat().st_size <= model_catalog.MAX_BUNDLE_BYTES


def test_bundled_snapshot_schema_v2_and_pinned_signature():
    data = _bundled_data()
    assert data["schema_version"] == 2
    assert data["catalog"]["schema_version"] == 2
    res = model_catalog.verify_catalog_bundle(
        model_catalog.bundled_snapshot_path())
    assert res["ok"], res.get("error")
    assert res["algorithm"] == "ed25519"
    assert res["key_id"] == model_catalog.PINNED_KEY_ID
    # production verification needs no test-injected key
    model_catalog.clear_test_pinned_keys()
    res2 = model_catalog.verify_catalog_bundle(
        model_catalog.bundled_snapshot_path())
    assert res2["ok"], res2.get("error")


def test_bundled_catalog_metadata_fields():
    cat = _bundled_data()["catalog"]
    assert isinstance(cat["revision"], int) and cat["revision"] >= 1
    for key in ("effective_date", "verified_at", "expires_at"):
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(cat[key])), key
    assert cat["source"].strip()
    assert isinstance(cat["entries"], list) and cat["entries"]


def test_bundled_entries_carry_full_schema_fields():
    entries = _bundled_data()["catalog"]["entries"]
    assert len(entries) >= 30
    for e in entries:
        assert set(e) <= set(model_catalog._ENTRY_ALLOWED_KEYS), sorted(e)
        assert str(e["provider"]).strip()
        assert str(e["model_id"]).strip()
        assert str(e["endpoint"]).startswith("https://")
        assert str(e["upstream"]).strip()
        assert isinstance(e["aliases"], list)
        assert isinstance(e["revision"], int) and e["revision"] >= 1
        assert e["context_tokens"] > 0 and e["output_tokens"] > 0
        pricing = e["pricing"]
        assert set(pricing) <= set(model_catalog._PRICING_ALLOWED_KEYS)
        assert pricing["status"] == "verified"
        assert any(k in pricing for k in
                   ("input", "output", "cache_read", "cache_write",
                    "reasoning"))
        for key in ("input", "output", "cache_read", "cache_write",
                    "reasoning"):
            if pricing.get(key) is not None:
                assert pricing[key] >= 0
        dep = e.get("deprecated_at")
        assert dep is None or re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(dep))
        assert str(e["source"]).strip()
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(e["effective_date"]))
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(e["verified_at"]))
        for tier in pricing.get("long_context") or []:
            assert set(tier) <= set(model_catalog._TIER_ALLOWED_KEYS)
            assert tier["threshold_tokens"] > 0


def test_bundled_snapshot_has_long_context_breakpoints_and_cost_kinds():
    entries = _bundled_data()["catalog"]["entries"]
    tiered = [e for e in entries if e["pricing"].get("long_context")]
    assert len(tiered) >= 5
    assert any(e["pricing"].get("cache_write") is not None for e in entries)
    # the lookup record keeps the normalized tiers + cache-write cost
    meta = model_catalog.lookup_model_meta(ANTHROPIC_URL,
                                           "claude-sonnet-4-5")
    assert meta["source"] == "signed_catalog"
    assert meta["pricing_status"] == "verified"
    tiers = meta["long_context_tiers"]
    assert tiers and tiers[0]["threshold_tokens"] == 200000
    assert meta["price_cache_write_per_mtok"] == 3.75


def test_fresh_install_reads_bundled_signed_cache(iso_xdg):
    cache = model_catalog.read_cache()
    assert cache is not None
    assert cache["source"] == "signed_catalog"
    assert cache["bundled"] is True
    assert cache["active_kind"] == "bundled"
    assert cache["signature_verified"] is True
    assert cache["revision"] == 1
    assert cache["index"]
    st = model_catalog.catalog_status()
    assert st["ok"] is True
    assert st["active"]["revision"] == 1
    assert st["active"]["active_kind"] == "bundled"
    assert st["active"]["signature_verified"] is True
    assert st["schema_version"] == 2
    assert st["max_bundle_bytes"] == model_catalog.MAX_BUNDLE_BYTES


def test_pricing_verified_zero_preserved_and_statuses_distinct():
    entries = [
        _entry("p", "zero-row",
               pricing=_pricing(input_=0.0, output=0.0, cache_read=0.0)),
        _entry("p", "absent-row"),
        _entry("p", "stale-row",
               pricing=_pricing(status="stale", input_=1.0,
                                tiers=[{"threshold_tokens": 1000,
                                        "input": 2.0}])),
        _entry("p", "invalid-row",
               pricing=_pricing(input_=-1.0)),
        _entry("p", "garbage-row",
               pricing={"status": "bogus", "input": 1.0}),
    ]
    res = model_catalog.verify_catalog_bundle(_sign(_catalog(2, entries)))
    assert res["ok"], res.get("error")
    idx = res["index"]
    zero = idx["p|zero-row"]
    # verified $0.00 is preserved, not dropped and not conflated with absent
    assert zero["pricing_status"] == "verified"
    assert zero["verified"] is True
    assert zero["price_input_per_mtok"] == 0.0
    assert zero["price_output_per_mtok"] == 0.0
    assert zero["price_cached_per_mtok"] == 0.0
    for key, want in (("absent-row", "absent"), ("stale-row", "stale"),
                      ("invalid-row", "invalid"), ("garbage-row", "invalid")):
        rec = idx[f"p|{key}"]
        assert rec["pricing_status"] == want, key
        assert rec["verified"] is False
        # non-verified rates never bind: no price fields, no tiers
        assert "price_input_per_mtok" not in rec
        assert "price_output_per_mtok" not in rec
        assert rec["long_context_tiers"] == []


def test_signed_lookup_is_exact_or_alias_never_fuzzy():
    # exact variant rows win for their own ids
    pro = model_catalog.lookup_model_meta(DS_URL, "deepseek-v4-pro")
    assert pro["model_id"] == "deepseek-v4-pro"
    assert pro["price_input_per_mtok"] == 0.66
    root = model_catalog.lookup_model_meta(DS_URL, "deepseek-v4")
    assert root["model_id"] == "deepseek-v4"
    assert root["price_input_per_mtok"] == 0.27
    flash = model_catalog.lookup_model_meta(DS_URL, "deepseek-v4.1-flash")
    assert flash["model_id"] == "deepseek-v4.1-flash"
    assert flash["price_input_per_mtok"] == 0.15
    # fuzzy extensions of catalog models never hit (exact key lookup only)
    for fuzzy in ("deepseek-v4-pro-max-xyz", "deepseek-v4x",
                  "deepseek-chat-v9"):
        assert model_catalog.lookup_model_meta(DS_URL, fuzzy) == {}, fuzzy
    assert model_catalog.lookup_model_meta(ANTHROPIC_URL,
                                           "claude-sonnet-4-5-pro") == {}
    # a declared alias resolves to its owner entry
    alias = model_catalog.lookup_model_meta(OPENROUTER_URL, "deepseek-flash")
    assert alias["model_id"] == "deepseek/deepseek-flash"
    assert alias["source"] == "signed_catalog"


def test_strict_cap_binds_signed_catalog_row(iso_xdg, tmp_path):
    rates = billing.resolve_rates(_hosted_cfg("deepseek-v4-pro"),
                                  wire_model="deepseek-v4-pro",
                                  endpoint=DS_URL)
    assert rates.price_status == billing.PRICE_STATUS_KNOWN
    assert rates.rate_source == "signed_catalog"
    assert rates.input_per_mtok == 0.66
    cfg = _hosted_cfg("deepseek-v4-pro")
    quote = _quote(cfg, "deepseek-v4-pro")
    assert quote.price_status == billing.PRICE_STATUS_KNOWN
    assert quote.upper_bound_proven is True
    ledger = billing.create_task_ledger(
        "wp9806b-signed", max_cost_usd=5.0, strict=True,
        ledger_path=tmp_path / "signed.json")
    res_id = ledger.reserve(dataclasses.replace(
        quote, quote_id="qt_signed", attempt_id="att_signed",
        request_id="req_signed"))
    assert res_id.startswith("res_")


def test_strict_cap_refuses_unknown_family(iso_xdg, tmp_path):
    cfg = _hosted_cfg("deepseek-future-xyz")
    quote = _quote(cfg, "deepseek-future-xyz")
    assert quote.price_status == billing.PRICE_STATUS_UNKNOWN
    ledger = billing.create_task_ledger(
        "wp9806b-unknown", max_cost_usd=5.0, strict=True,
        ledger_path=tmp_path / "unknown.json")
    with pytest.raises(billing.StrictBudgetRefusal) as exc:
        ledger.reserve(dataclasses.replace(
            quote, quote_id="qt_unk", attempt_id="att_unk",
            request_id="req_unk"))
    assert exc.value.reason_code == "unknown_pricing"


def test_fuzzy_family_root_does_not_bind_and_strict_refuses(iso_xdg, tmp_path):
    # WP-9806B Neon-audit hardening: providers builtin price matching is
    # exact-normalized only (the fuzzy token-boundary fallback is gone), so a
    # fuzzy family extension inherits no sibling/family row: it falls through
    # to the unverified host estimate and a strict cap refuses it.
    _prices, source, meta = providers.default_prices_with_meta(
        DS_URL, "deepseek-v4-turbo-xyz")
    assert source == "unverified_host_estimate"
    assert meta.get("verified") is False
    assert meta.get("unverified_host_estimate") is True
    rates = billing.resolve_rates(_hosted_cfg("deepseek-v4-turbo-xyz"),
                                  wire_model="deepseek-v4-turbo-xyz",
                                  endpoint=DS_URL)
    assert rates.price_status == billing.PRICE_STATUS_UNKNOWN
    assert rates.rate_source == "unverified_host_estimate"
    cfg = _hosted_cfg("deepseek-v4-turbo-xyz")
    quote = _quote(cfg, "deepseek-v4-turbo-xyz")
    assert quote.price_status == billing.PRICE_STATUS_UNKNOWN
    ledger = billing.create_task_ledger(
        "wp9806b-fuzzy", max_cost_usd=5.0, strict=True,
        ledger_path=tmp_path / "fuzzy.json")
    with pytest.raises(billing.StrictBudgetRefusal) as exc:
        ledger.reserve(dataclasses.replace(
            quote, quote_id="qt_fz", attempt_id="att_fz",
            request_id="req_fz"))
    assert exc.value.reason_code == "unknown_pricing"
    # exact rows still bind and stay distinct (hardening did not break them)
    assert providers.default_prices_with_meta(
        DS_URL, "deepseek-v4")[0]["price_input_per_mtok"] == 0.27
    assert providers.default_prices_with_meta(
        DS_URL, "deepseek-v4-pro")[0]["price_input_per_mtok"] == 0.66


def _hosted_cfg_at(base_url: str, model: str) -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = model
    cfg.provider = "openai"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    return cfg


def test_billing_verified_zero_signed_entry_resolves_explicit_zero(iso_xdg):
    # Neon audit: a verified $0.00 signed rate is a real binding quote
    cat = _catalog(2, [
        _entry("testprov", "free-model", endpoint=TESTPROV_URL,
               pricing=_pricing(input_=0.0, output=0.0, cache_read=0.0)),
    ])
    assert model_catalog.import_catalog_bundle(_sign(cat),
                                               apply=True)["applied"]
    rates = billing.resolve_rates(_hosted_cfg_at(TESTPROV_URL, "free-model"),
                                  wire_model="free-model",
                                  endpoint=TESTPROV_URL)
    assert rates.price_status == billing.PRICE_STATUS_EXPLICIT_ZERO
    assert rates.rate_source == "signed_catalog"
    assert rates.input_per_mtok == 0.0
    assert rates.output_per_mtok == 0.0
    assert rates.cached_per_mtok == 0.0
    # and a strict cap reserves the $0 quote instead of refusing it
    quote = _quote(_hosted_cfg_at(TESTPROV_URL, "free-model"), "free-model")
    assert quote.price_status == billing.PRICE_STATUS_EXPLICIT_ZERO
    ledger = billing.create_task_ledger(
        "wp9806b-zero", max_cost_usd=5.0, strict=True,
        ledger_path=str(iso_xdg / "ledger-zero.json"))
    res_id = ledger.reserve(dataclasses.replace(
        quote, quote_id="qt_zero", attempt_id="att_zero",
        request_id="req_zero"))
    assert res_id.startswith("res_")


def test_billing_absent_stale_invalid_signed_pricing_unknown(iso_xdg):
    cat = _catalog(2, [
        _entry("testprov", "no-pricing-row", endpoint=TESTPROV_URL),
        _entry("testprov", "stale-row", endpoint=TESTPROV_URL,
               pricing=_pricing(status="stale", input_=1.0)),
        _entry("testprov", "invalid-row", endpoint=TESTPROV_URL,
               pricing=_pricing(input_=-1.0)),
    ])
    assert model_catalog.import_catalog_bundle(_sign(cat),
                                               apply=True)["applied"]
    for model in ("no-pricing-row", "stale-row", "invalid-row"):
        rates = billing.resolve_rates(_hosted_cfg_at(TESTPROV_URL, model),
                                      wire_model=model, endpoint=TESTPROV_URL)
        assert rates.price_status == billing.PRICE_STATUS_UNKNOWN, model
        assert rates.input_per_mtok is None, model
        assert rates.output_per_mtok is None, model


def test_billing_signed_long_context_tier_applied(iso_xdg):
    # the bundled signed snapshot carries absolute long-context tiers for
    # deepseek-flash (threshold 65536 -> 0.30 in / 1.20 out / 0.06 cache)
    rates = billing.resolve_rates(_hosted_cfg_at(DS_URL, "deepseek-flash"),
                                  wire_model="deepseek-flash",
                                  endpoint=DS_URL, prompt_tokens=100000)
    assert rates.price_status == billing.PRICE_STATUS_KNOWN
    assert rates.rate_source == "signed_catalog"
    assert rates.input_per_mtok == 0.30
    assert rates.output_per_mtok == 1.20
    assert rates.cached_per_mtok == 0.06
    # below the threshold the base signed rates apply
    base = billing.resolve_rates(_hosted_cfg_at(DS_URL, "deepseek-flash"),
                                 wire_model="deepseek-flash",
                                 endpoint=DS_URL, prompt_tokens=1000)
    assert base.input_per_mtok == 0.15
    assert base.output_per_mtok == 0.60
    assert base.cached_per_mtok == 0.003
    # deepseek-v4-pro tier: threshold 65536 -> 1.32 / 3.96 / 0.088
    pro = billing.resolve_rates(_hosted_cfg_at(DS_URL, "deepseek-v4-pro"),
                                wire_model="deepseek-v4-pro",
                                endpoint=DS_URL, prompt_tokens=100000)
    assert pro.input_per_mtok == 1.32
    assert pro.output_per_mtok == 3.96
    assert pro.cached_per_mtok == 0.088


def test_billing_explicit_long_context_overrides_preserved(iso_xdg):
    # explicit cfg threshold/multipliers keep winning over the catalog tier
    cfg = _hosted_cfg_at(DS_URL, "deepseek-flash")
    cfg.price_long_context_threshold = 1000
    cfg.price_long_context_input_multiplier = 3.0
    cfg.price_long_context_output_multiplier = 3.0
    rates = billing.resolve_rates(cfg, wire_model="deepseek-flash",
                                  endpoint=DS_URL, prompt_tokens=100000)
    # base x 3.0 multipliers (0.45/1.80/0.009), NOT the catalog tier
    assert rates.input_per_mtok == 0.45
    assert rates.output_per_mtok == 1.80
    assert rates.cached_per_mtok == 0.009
    # explicit threshold + multiplier ALSO applies on explicit BASE prices:
    # the multipliers scale the user's own rates (0.9 x 3 = 2.70,
    # 3.0 x 3 = 9.00); neither the catalog tier nor the catalog base leaks in
    cfg2 = _hosted_cfg_at(DS_URL, "deepseek-flash")
    cfg2.price_input_per_mtok = 0.9
    cfg2.price_output_per_mtok = 3.0
    cfg2.sources["price_input_per_mtok"] = "profile 'p' (explicit)"
    cfg2.sources["price_output_per_mtok"] = "profile 'p' (explicit)"
    cfg2.price_long_context_threshold = 1000
    cfg2.price_long_context_input_multiplier = 3.0
    cfg2.price_long_context_output_multiplier = 3.0
    rates2 = billing.resolve_rates(cfg2, wire_model="deepseek-flash",
                                   endpoint=DS_URL, prompt_tokens=100000)
    assert rates2.input_per_mtok == 2.70
    assert rates2.output_per_mtok == 9.00
    assert rates2.rate_source == "profile 'p' (explicit)"


def test_billing_explicit_price_override_wins_over_catalog_tier(iso_xdg):
    # WP-9806B 5A billing fix (497f12f6): catalog-sourced long-context tiers
    # never replace an explicit base price override (price_input/output).
    # The explicit 0.9/3.0 rates survive the 100k-token prompt that crosses
    # the signed deepseek-flash tier (0.30/1.20/0.06); rate_source stays
    # explicit and no catalog cache-read rate leaks in.
    cfg = _hosted_cfg_at(DS_URL, "deepseek-flash")
    cfg.price_input_per_mtok = 0.9
    cfg.price_output_per_mtok = 3.0
    cfg.sources["price_input_per_mtok"] = "profile 'p' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'p' (explicit)"
    rates = billing.resolve_rates(cfg, wire_model="deepseek-flash",
                                  endpoint=DS_URL, prompt_tokens=100000)
    assert rates.price_status == billing.PRICE_STATUS_KNOWN
    assert rates.rate_source == "profile 'p' (explicit)"
    assert rates.input_per_mtok == 0.9
    assert rates.output_per_mtok == 3.0
    # the catalog tier's absolute rates are NOT applied over the override
    assert rates.input_per_mtok != 0.30
    assert rates.output_per_mtok != 1.20
    assert rates.cached_per_mtok is None
    # below the threshold the explicit base persists too
    low = billing.resolve_rates(cfg, wire_model="deepseek-flash",
                                endpoint=DS_URL, prompt_tokens=1000)
    assert low.input_per_mtok == 0.9
    assert low.output_per_mtok == 3.0
    assert low.rate_source == "profile 'p' (explicit)"


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:11434/v1", "http://localhost:8080/v1",
    "http://[::1]:9/v1", "http://box.local/v1", "http://192.168.1.2/v1",
    "http://10.1.2.3/v1", "http://100.64.0.9/v1", "",
])
def test_local_urls_are_local_and_never_fetch(url, iso_xdg, monkeypatch):
    assert model_catalog.is_local_base_url(url) is True
    refreshes = []
    monkeypatch.setattr(model_catalog, "refresh_catalog",
                        lambda *a, **k: refreshes.append(1)
                        or {"ok": False, "refreshed": False})
    monkeypatch.delenv("PEDACITO_AUTO_REFRESH_MODEL_CATALOG",
                       raising=False)
    assert model_catalog.lookup_model_meta(url, "gpt-5",
                                           allow_fetch=True) == {}
    assert refreshes == []


def test_hosted_urls_are_not_local():
    assert model_catalog.is_local_base_url("https://api.openai.com/v1") is False
    assert model_catalog.is_local_base_url("https://models.dev") is False


# ============================================================== 2. lifecycle on unchanged install
def test_lifecycle_add_update_retire_apply_rollback(iso_xdg):
    # unchanged install: the bundled signed snapshot is active at rev 1
    st = model_catalog.catalog_status()
    assert st["ok"] and st["active"]["revision"] == 1

    rev2 = _catalog(2, [
        _entry("testprov", "newmodel-1", endpoint=TESTPROV_URL,
               upstream="testprov", aliases=["newmodel-legacy"],
               pricing=_pricing(input_=0.5, output=1.5, cache_read=0.05,
                                tiers=[{"threshold_tokens": 131072,
                                        "input": 1.0, "output": 3.0}])),
        _entry("deepseek", "deepseek-v4-pro",
               endpoint="https://api.deepseek.com/v1", upstream="deepseek",
               pricing=_pricing(input_=0.66, output=1.98, cache_read=0.022)),
    ])
    r = model_catalog.import_catalog_bundle(_sign(rev2), apply=True)
    assert r["ok"] and r["applied"] is True
    assert r["from_revision"] == 1 and r["to_revision"] == 2
    assert "testprov|newmodel-1" in r["added"]
    assert "testprov|newmodel-1" not in r["removed"]
    # activation: the new family + alias resolve through the signed catalog
    meta = model_catalog.lookup_model_meta(TESTPROV_URL, "newmodel-1")
    assert meta["model_id"] == "newmodel-1"
    assert meta["source"] == "signed_catalog"
    assert meta["pricing_status"] == "verified"
    assert meta["price_input_per_mtok"] == 0.5
    assert meta["long_context_tiers"][0]["threshold_tokens"] == 131072
    assert meta["effective_date"]
    alias = model_catalog.lookup_model_meta(TESTPROV_URL, "newmodel-legacy")
    assert alias["model_id"] == "newmodel-1"

    # rev 3: retire the alias, deprecate the entry, update long-context price
    rev3 = _catalog(3, [
        _entry("testprov", "newmodel-1", endpoint=TESTPROV_URL,
               upstream="testprov", aliases=[], deprecated_at=_today(),
               pricing=_pricing(input_=0.5, output=1.5, cache_read=0.05,
                                tiers=[{"threshold_tokens": 131072,
                                        "input": 1.5, "output": 4.0}])),
    ])
    r3 = model_catalog.import_catalog_bundle(_sign(rev3), apply=True)
    assert r3["ok"] and r3["applied"] is True
    assert "newmodel-legacy" in r3["aliases_retired"]
    assert "testprov|newmodel-1" in r3["changed"]
    change = next(c for c in r3["pricing_changes"]
                  if c["key"] == "testprov|newmodel-1")
    assert change["old"]["long_context_tiers"][0]["input"] == 1.0
    assert change["new"]["long_context_tiers"][0]["input"] == 1.5
    meta = model_catalog.lookup_model_meta(TESTPROV_URL, "newmodel-1")
    assert meta["deprecated_at"]
    assert meta["long_context_tiers"][0]["input"] == 1.5
    assert model_catalog.lookup_model_meta(TESTPROV_URL,
                                           "newmodel-legacy") == {}

    # roll the bad update back to last-known-good (rev 2)
    rb = model_catalog.rollback_catalog()
    assert rb["ok"] and rb["rolled_back"] is True
    assert rb["from_revision"] == 3 and rb["to_revision"] == 2
    st = model_catalog.catalog_status()
    assert st["active"]["revision"] == 2
    assert model_catalog.cache_path().read_bytes() \
        == model_catalog.lkg_path().read_bytes()
    meta = model_catalog.lookup_model_meta(TESTPROV_URL, "newmodel-1")
    assert meta["deprecated_at"] is None
    assert meta["price_input_per_mtok"] == 0.5
    assert meta["long_context_tiers"][0]["input"] == 1.0
    alias = model_catalog.lookup_model_meta(TESTPROV_URL, "newmodel-legacy")
    assert alias["model_id"] == "newmodel-1"


def test_lifecycle_on_bundled_snapshot(iso_xdg):
    # build a rev-2 update ON TOP of the shipped bundled snapshot
    bundled = _bundled_data()
    cat = copy.deepcopy(bundled["catalog"])
    pro_before = model_catalog.lookup_model_meta(DS_URL, "deepseek-v4-pro")
    pro_tiers_before = pro_before.get("long_context_tiers") or []
    cat["revision"] = 2
    cat["source"] = "wp9806b-test"
    cat["entries"].append(
        _entry("testvendor", "family-x-1", endpoint=TESTVENDOR_URL,
               upstream="testvendor", aliases=["family-x-old"],
               pricing=_pricing(input_=0.9, output=2.7, cache_read=0.09)))
    for e in cat["entries"]:
        if e["provider"] == "deepseek" and e["model_id"] == "deepseek-v4-pro":
            e["pricing"]["long_context"] = [
                {"threshold_tokens": 131072, "input": 0.9, "output": 2.7}]
    r = model_catalog.import_catalog_bundle(_sign(cat), apply=True)
    assert r["ok"] and r["applied"] is True
    assert "testvendor|family-x-1" in r["added"]
    assert "deepseek|deepseek-v4-pro" in r["changed"]
    st = model_catalog.catalog_status()
    assert st["active"]["revision"] == 2
    assert st["active"]["source"] == "wp9806b-test"
    meta = model_catalog.lookup_model_meta(DS_URL, "deepseek-v4-pro")
    assert meta["long_context_tiers"][0]["input"] == 0.9
    assert meta["price_input_per_mtok"] == 0.66
    new = model_catalog.lookup_model_meta(TESTVENDOR_URL, "family-x-1")
    assert new["model_id"] == "family-x-1"
    assert model_catalog.lookup_model_meta(TESTVENDOR_URL,
                                           "family-x-old")["model_id"] \
        == "family-x-1"

    rb = model_catalog.rollback_catalog()
    assert rb["ok"] and rb["to_revision"] == 1
    st = model_catalog.catalog_status()
    assert st["active"]["revision"] == 1
    assert st["active"]["source"] == "pedacito-bundled-signed-snapshot"
    meta = model_catalog.lookup_model_meta(DS_URL, "deepseek-v4-pro")
    assert meta["price_input_per_mtok"] == 0.66
    assert (meta.get("long_context_tiers") or []) == pro_tiers_before
    assert model_catalog.lookup_model_meta(TESTVENDOR_URL,
                                           "family-x-1") == {}


def test_preview_does_not_write(iso_xdg):
    pv = model_catalog.preview_catalog_bundle(_bundle(2))
    assert pv["ok"] is True
    assert pv["from_revision"] == 1 and pv["to_revision"] == 2
    assert pv["monotonic"] is True
    assert pv["pinned"] is None and pv["pin_allows"] is True
    assert pv["entry_count"] == 1
    assert "testprov|newmodel-1" in pv["added"]
    # preview never writes: neither the active cache nor the LKG appears
    assert not model_catalog.cache_path().exists()
    assert not model_catalog.lkg_path().exists()


def test_import_preview_and_apply_via_file(iso_xdg, tmp_path):
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(_bundle(2)), encoding="utf-8")
    pv = model_catalog.import_catalog_bundle(bundle_path, preview=True)
    assert pv["ok"] and pv["previewed"] is True and pv["valid"] is True
    assert pv["applied"] is False
    assert not model_catalog.cache_path().exists()
    r = model_catalog.import_catalog_bundle(bundle_path, apply=True)
    assert r["ok"] and r["applied"] is True and r["to_revision"] == 2
    assert model_catalog.cache_path().exists()
    # missing file fails closed
    miss = model_catalog.import_catalog_bundle(tmp_path / "nope.json",
                                               apply=True)
    assert not miss["ok"] and "not found" in miss["error"]
    # raw JSON text input works too
    r2 = model_catalog.import_catalog_bundle(
        json.dumps(_bundle(3, price=2.0)), apply=True)
    assert r2["ok"] and r2["applied"] and r2["to_revision"] == 3


# ============================================================== 3. lifecycle enforcement
def test_monotonic_revision_enforcement(iso_xdg):
    r = model_catalog.apply_catalog_bundle(_bundle(2))
    assert r["ok"] and r["applied"] and r["from_revision"] == 1
    # same revision, same content -> unchanged no-op
    same = model_catalog.apply_catalog_bundle(_bundle(2))
    assert same["ok"] and same["applied"] is False and same["unchanged"] is True
    # same revision, different content -> conflicting content refusal
    clash = model_catalog.apply_catalog_bundle(_bundle(2, price=9.0))
    assert not clash["ok"] and clash["applied"] is False
    assert "conflicting catalog content for revision 2" in clash["error"]
    # higher revision applies
    r3 = model_catalog.apply_catalog_bundle(_bundle(3, price=3.0))
    assert r3["ok"] and r3["applied"] and r3["to_revision"] == 3
    # older revisions are non-monotonic
    old = model_catalog.apply_catalog_bundle(_bundle(2))
    assert not old["ok"] and not old["applied"]
    assert "non-monotonic catalog revision 2 < active revision 3" \
        in old["error"]
    older = model_catalog.apply_catalog_bundle(_bundle(1))
    assert not older["ok"]


def test_pin_respected_on_apply_and_rollback(iso_xdg):
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    assert model_catalog.apply_catalog_bundle(_bundle(3, price=3.0))["ok"]
    # active rev 3, LKG rev 2: pin the ACTIVE revision (no activation needed)
    pinned = model_catalog.pin_catalog_revision(3)
    assert pinned["ok"] and pinned["pinned"] == 3
    assert pinned["activated"] is False
    if os.name != "nt":
        assert stat.S_IMODE(Path(model_catalog.pin_path())
                            .stat().st_mode) == 0o600
    # a different revision is refused on apply ...
    blocked = model_catalog.apply_catalog_bundle(_bundle(4, price=4.0))
    assert not blocked["ok"] and "pinned to revision 3" in blocked["error"]
    # ... while the pinned revision itself stays a valid no-op re-apply
    same = model_catalog.apply_catalog_bundle(_bundle(3, price=3.0))
    assert same["ok"] and same["unchanged"] is True
    # rollback to the (different) LKG revision is refused while pinned
    rb = model_catalog.rollback_catalog()
    assert not rb["ok"] and "pinned to revision 3" in rb["error"]
    # clearing the pin restores the lifecycle
    cleared = model_catalog.pin_catalog_revision("none")
    assert cleared["ok"] and cleared["pinned"] is None
    assert not Path(model_catalog.pin_path()).exists()
    rb2 = model_catalog.rollback_catalog()
    assert rb2["ok"] and rb2["to_revision"] == 2  # LKG restored
    assert model_catalog.cache_path().read_bytes() \
        == model_catalog.lkg_path().read_bytes()
    r4 = model_catalog.apply_catalog_bundle(_bundle(4, price=4.0))
    assert r4["ok"] and r4["applied"] and r4["to_revision"] == 4


def test_pin_activates_known_revision(iso_xdg):
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    # bundled rev 1 is known (bundled + LKG): pinning it activates it
    r = model_catalog.pin_catalog_revision(1)
    assert r["ok"] and r["pinned"] == 1 and r["activated"] is True
    assert json.loads(model_catalog.cache_path().read_text(encoding="utf-8")) \
        ["catalog"]["revision"] == 1
    st = model_catalog.catalog_status()
    assert st["pinned"] == 1 and st["active"]["revision"] == 1
    model_catalog.pin_catalog_revision("none")
    again = model_catalog.apply_catalog_bundle(_bundle(2))
    assert again["ok"] and again["applied"] and again["to_revision"] == 2


@pytest.mark.parametrize("rev", [0, -1, "abc", True, 1.5, "2.5",
                                 float("nan"), float("inf")])
def test_invalid_pin_revisions_rejected(rev, iso_xdg):
    # floats, bools and NaN/inf are refused outright (Neon audit hardening);
    # digit strings only
    r = model_catalog.pin_catalog_revision(rev)
    assert not r["ok"] and "invalid catalog revision" in r["error"]
    assert not Path(model_catalog.pin_path()).exists()


def test_pin_atomic_ordering_failure_restores_state(iso_xdg, monkeypatch):
    # pin writes the pin file first, preserves the displaced active snapshot
    # as LKG, then switches the cache; a failure restores the prior state
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    cache_before = model_catalog.cache_path().read_bytes()
    lkg_before = model_catalog.lkg_path().read_bytes()
    real_replace = os.replace

    def fail_cache_switch(src, dst):
        if str(dst) == str(model_catalog.cache_path()):
            raise OSError("switch failed")
        return real_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", fail_cache_switch)
        r = model_catalog.pin_catalog_revision(1)  # known bundled rev
    assert not r["ok"] and "cannot activate pinned revision" in r["error"]
    # the pin, the LKG and the active cache are all restored
    assert not Path(model_catalog.pin_path()).exists()
    assert model_catalog.cache_path().read_bytes() == cache_before
    assert model_catalog.lkg_path().read_bytes() == lkg_before
    st = model_catalog.catalog_status()
    assert st["pinned"] is None
    assert st["active"]["revision"] == 2


def test_pin_lkg_preservation_failure_restores_pin(iso_xdg, monkeypatch):
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    cache_before = model_catalog.cache_path().read_bytes()
    lkg_before = model_catalog.lkg_path().read_bytes()
    real_replace = os.replace

    def fail_lkg_write(src, dst):
        if str(dst) == str(model_catalog.lkg_path()):
            raise OSError("backup failed")
        return real_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", fail_lkg_write)
        r = model_catalog.pin_catalog_revision(1)
    assert not r["ok"]
    assert "cannot preserve last-known-good before pin switch" in r["error"]
    assert not Path(model_catalog.pin_path()).exists()
    assert model_catalog.cache_path().read_bytes() == cache_before
    assert model_catalog.lkg_path().read_bytes() == lkg_before


def test_read_cache_serves_pinned_revision(iso_xdg):
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    pinned = model_catalog.pin_catalog_revision(1)
    assert pinned["ok"] and pinned["activated"] is True
    # lose the active cache file while pinned: the pinned revision is still
    # served from the bundled snapshot, flagged as the pinned kind
    model_catalog.cache_path().unlink()
    rc = model_catalog.read_cache()
    assert rc is not None
    assert rc["revision"] == 1
    assert rc["active_kind"] == "pinned"
    assert rc["source"] == "signed_catalog"


def test_write_cache_refuses_when_signed_snapshot_active(iso_xdg):
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    before = model_catalog.cache_path().read_bytes()
    res = model_catalog.write_cache(
        {"openai|gpt-5": {"context_tokens": 1, "price_input_per_mtok": 9.9}})
    assert res["ok"] is False and res["written"] is False
    assert res["detail"] == "signed_catalog_protected"
    assert "downgraded" in res["error"]
    assert model_catalog.cache_path().read_bytes() == before


def test_write_cache_refuses_when_pinned(iso_xdg):
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    assert model_catalog.pin_catalog_revision(2)["ok"]
    res = model_catalog.write_cache({"openai|gpt-5": {"context_tokens": 1}})
    assert res["ok"] is False and res["written"] is False
    assert res["detail"] == "signed_catalog_protected"
    assert "revision pin exists" in res["error"]


def test_write_cache_refuses_corrupt_signed_envelope(iso_xdg):
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    data = json.loads(model_catalog.cache_path().read_text(encoding="utf-8"))
    data["catalog"]["entries"][0]["pricing"]["input"] = 99.0
    model_catalog.cache_path().write_text(json.dumps(data),
                                          encoding="utf-8")
    res = model_catalog.write_cache({"openai|gpt-5": {"context_tokens": 1}})
    assert res["ok"] is False and res["written"] is False
    assert res["detail"] == "signed_catalog_protected"
    assert "signed v2 catalog envelope" in res["error"]


def test_write_cache_allowed_without_signed_active(iso_xdg):
    res = model_catalog.write_cache(
        {"openai|gpt-5": {"context_tokens": 400000,
                          "price_input_per_mtok": 1.25}},
        source="models.dev")
    assert res["ok"] is True and res["written"] is True
    data = json.loads(model_catalog.cache_path().read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["source"] == "models.dev"


def test_refresh_catalog_refuses_when_signed_active(iso_xdg, monkeypatch):
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    monkeypatch.delenv("PEDACITO_AUTO_REFRESH_MODEL_CATALOG", raising=False)
    calls = []
    monkeypatch.setattr(model_catalog, "urlopen",
                        lambda *a, **k: calls.append(a))
    res = model_catalog.refresh_catalog(force=True)
    assert res["ok"] is False and res["refreshed"] is False
    assert res["detail"] == "signed_catalog_protected"
    assert calls == []  # refused BEFORE any network I/O


def test_update_catalog_offline_never_downgrades_signed(iso_xdg, monkeypatch):
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    before = model_catalog.cache_path().read_bytes()
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    res = model_catalog.update_catalog()
    assert res["ok"] is True and res["cached"] is True
    assert res["offline"] is True
    assert res.get("signed_catalog") is True
    assert res["source"] == "signed_catalog"
    assert res["revision"] == 2
    assert model_catalog.cache_path().read_bytes() == before


def test_pin_unknown_revision_lists_known(iso_xdg):
    r = model_catalog.pin_catalog_revision(999)
    assert not r["ok"] and "unknown catalog revision: 999" in r["error"]
    assert r["known_revisions"] == [1]  # only the bundled rev is known


def test_corrupt_pin_file_refuses_activation(iso_xdg):
    model_catalog.pin_path().parent.mkdir(parents=True, exist_ok=True)
    model_catalog.pin_path().write_text(
        json.dumps({"pinned_revision": "abc"}), encoding="utf-8")
    r = model_catalog.apply_catalog_bundle(_bundle(2))
    assert not r["ok"] and "invalid pin revision" in r["error"]
    st = model_catalog.catalog_status()
    assert "invalid pin revision" in st["last_error"]
    assert not model_catalog.cache_path().exists()


def test_atomic_activation_writes_0600_temp_with_fsync_and_replace(
        iso_xdg, monkeypatch):
    real_replace = os.replace
    replaced = []
    # Scope the spy to catalog activation targets only. ``os.replace`` is
    # process-global, so unrelated background writes (e.g. lease/config writes
    # from pedacito/isolation.py running in other threads under xdist) must
    # never pollute the recorded list.
    catalog_targets = {
        str(model_catalog.cache_path()),
        str(model_catalog.lkg_path()),
    }

    def spy_replace(src, dst):
        if str(dst) in catalog_targets:
            replaced.append((str(src), str(dst)))
        return real_replace(src, dst)

    real_fsync = os.fsync
    fsyncs = []

    def spy_fsync(fd):
        fsyncs.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(os, "replace", spy_replace)
    monkeypatch.setattr(os, "fsync", spy_fsync)
    r = model_catalog.apply_catalog_bundle(_bundle(2))
    assert r["ok"] and r["applied"]
    assert len(fsyncs) >= 2  # file + directory per atomic write
    targets = {dst for _src, dst in replaced}
    assert str(model_catalog.cache_path()) in targets
    assert str(model_catalog.lkg_path()) in targets
    for src, _dst in replaced:
        assert src.endswith(".pedacito-tmp")
        assert str(Path(src).parent) == str(model_catalog.cache_path().parent)
        assert not Path(src).exists()  # consumed by os.replace
    if os.name != "nt":
        assert stat.S_IMODE(model_catalog.cache_path().stat().st_mode) == 0o600
        assert stat.S_IMODE(model_catalog.lkg_path().stat().st_mode) == 0o600


def test_activation_failure_preserves_active_and_lkg(iso_xdg, monkeypatch):
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    cache_before = model_catalog.cache_path().read_bytes()
    real_replace = os.replace

    def fail_cache_replace(src, dst):
        if str(dst) == str(model_catalog.cache_path()):
            raise OSError("disk full")
        return real_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", fail_cache_replace)
        r = model_catalog.apply_catalog_bundle(_bundle(3, price=3.0))
    assert not r["ok"] and r["applied"] is False
    assert "cannot activate catalog snapshot" in r["error"]
    # active + LKG both retain the previous revision; no temp litter
    assert model_catalog.cache_path().read_bytes() == cache_before
    assert json.loads(model_catalog.cache_path().read_text(encoding="utf-8")) \
        ["catalog"]["revision"] == 2
    assert not [p for p in model_catalog.cache_path().parent.iterdir()
                if p.name.endswith(".pedacito-tmp")]
    # the LKG backup survived the failed activation: rollback restores it
    rb = model_catalog.rollback_catalog()
    assert rb["ok"] and rb["to_revision"] == 2
    assert model_catalog.cache_path().read_bytes() == cache_before


def test_lkg_write_failure_preserves_active(iso_xdg, monkeypatch):
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    lkg_before = model_catalog.lkg_path().read_bytes()
    cache_before = model_catalog.cache_path().read_bytes()
    real_replace = os.replace

    def fail_lkg_replace(src, dst):
        if str(dst) == str(model_catalog.lkg_path()):
            raise OSError("backup failed")
        return real_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", fail_lkg_replace)
        r = model_catalog.apply_catalog_bundle(_bundle(3, price=3.0))
    assert not r["ok"] and r["applied"] is False
    assert "cannot write last-known-good backup" in r["error"]
    assert model_catalog.cache_path().read_bytes() == cache_before
    assert model_catalog.lkg_path().read_bytes() == lkg_before


def test_concurrent_readers_never_see_partial_json(iso_xdg):
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    stop = threading.Event()
    errors = []
    observed = {}

    def reader(idx, use_api):
        seen = []
        try:
            def read_once():
                if use_api:
                    payload = model_catalog.read_cache()
                    assert payload is not None, "reader saw no cache"
                    rev = payload.get("revision")
                    assert payload.get("source") == "signed_catalog"
                else:
                    raw = model_catalog._read_text_shared(
                        model_catalog.cache_path())
                    data = json.loads(raw)  # partial reads would fail here
                    assert isinstance(data, dict)
                    rev = data.get("catalog", {}).get("revision")
                seen.append(rev)

            read_once()
            while not stop.is_set():
                read_once()
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(f"reader {idx}: {type(exc).__name__}: {exc}")
        observed[idx] = seen

    threads = [threading.Thread(target=reader, args=(i, i % 2 == 1),
                                name=f"cat-reader-{i}")
               for i in range(6)]
    for t in threads:
        t.start()
    time.sleep(0.05)
    for rev in (3, 4, 5):
        res = model_catalog.apply_catalog_bundle(_bundle(rev, price=float(rev)))
        assert res["ok"] and res["applied"], res
        time.sleep(0.01)
    stop.set()
    for t in threads:
        t.join(timeout=10)
    assert not errors
    assert len(observed) == len(threads)
    allowed = {2, 3, 4, 5}
    total_reads = 0
    for _idx, seen in observed.items():
        assert seen, "reader observed nothing"
        total_reads += len(seen)
        for rev in seen:
            assert rev in allowed, f"reader saw revision {rev!r}"
        # sequential reads of an atomically-replaced file never go backwards
        assert seen == sorted(seen), f"non-monotonic read sequence: {seen}"
    assert total_reads >= len(threads)


def test_user_overrides_and_ledger_receipts_not_overwritten(
        iso_xdg, tmp_path):
    # explicit user config + a historical BillingLedger receipt on disk
    from pedacito import config as config_mod
    cfg_path = config_mod.USER_CONFIG
    cfg_text = ("price_input_per_mtok = 0.42\n"
                "price_output_per_mtok = 1.25\n"
                "price_cached_per_mtok = 0.10\n")
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(cfg_text, encoding="utf-8")
    cfg_before = cfg_path.read_bytes()
    ledger_path = tmp_path / "ledger.json"
    cfg = _hosted_cfg("deepseek-v4-pro")
    quote = _quote(cfg, "deepseek-v4-pro")
    ledger = billing.create_task_ledger(
        "wp9806b-receipts", max_cost_usd=5.0, strict=True,
        ledger_path=str(ledger_path))
    ledger.reserve(dataclasses.replace(
        quote, quote_id="qt_old", attempt_id="att_old",
        request_id="req_old"))
    ledger_before = ledger_path.read_bytes()
    assert ledger_before

    # apply a signed catalog update
    r = model_catalog.import_catalog_bundle(_bundle(2, price=0.5), apply=True)
    assert r["ok"] and r["applied"]
    # user config and ledger receipts are untouched by catalog activation
    assert cfg_path.read_bytes() == cfg_before
    assert ledger_path.read_bytes() == ledger_before
    # the explicit override still wins over the signed catalog rate
    over = _hosted_cfg("deepseek-v4-pro", price_input_per_mtok=0.42,
                       price_output_per_mtok=1.25)
    rates = billing.resolve_rates(over, wire_model="deepseek-v4-pro",
                                  endpoint=DS_URL)
    assert rates.input_per_mtok == 0.42
    assert rates.rate_source == "profile 'p' (explicit)"


# ============================================================== 4. adverse security controls
def test_missing_or_invalid_signature_rejected():
    env = _bundle(2)
    del env["signature"]
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "missing signature" in res["error"]
    env = _bundle(2)
    env["signature"] = {"algorithm": "hmac-sha256", "key_id": KEY_ID}
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "invalid signature metadata" in res["error"]
    env = _bundle(2)
    env["signature"]["extra_field"] = "x"
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "unexpected signature field" in res["error"]
    env = _bundle(2)
    env["signature"]["algorithm"] = "rsa-sha256"
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "unsupported signature algorithm" in res["error"]


def test_tampered_payload_rejected():
    env = _bundle(2)
    env["catalog"]["entries"][0]["pricing"]["input"] = 99.0
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "invalid signature" in res["error"]
    env = _bundle(2)
    env["catalog"]["revision"] = 3
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "invalid signature" in res["error"]
    env = _bundle(2)
    env["signature"]["value"] = base64.b64encode(b"not-a-signature") \
        .decode("ascii")
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "invalid signature" in res["error"]


def test_wrong_key_id_rejected():
    # signed with an unregistered key id
    signed = model_catalog.sign_catalog_bundle_hmac(
        _catalog(2, [_simple_entry()]), key_id="wp9806b-not-pinned",
        secret=SECRET)
    res = model_catalog.verify_catalog_bundle(signed)
    assert not res["ok"] and "unknown signing key" in res["error"]
    # signature claims a different registered key whose secret differs
    model_catalog.configure_test_pinned_key(OTHER_KEY_ID, OTHER_SECRET)
    env = _bundle(2)
    env["signature"]["key_id"] = OTHER_KEY_ID
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "invalid signature" in res["error"]


def test_hmac_bundle_requires_explicit_test_key_injection():
    # production verification never trusts HMAC unless a test process
    # explicitly injected the pinned key
    model_catalog.clear_test_pinned_keys()
    env = _bundle(2)
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "unknown signing key" in res["error"]
    model_catalog.configure_test_pinned_key(KEY_ID, SECRET)
    assert model_catalog.verify_catalog_bundle(env)["ok"] is True


def test_ed25519_roundtrip_with_test_key(iso_xdg):
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )
    except ImportError:  # pragma: no cover - cryptography is optional
        pytest.skip("cryptography not installed")
    sk = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(sk.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw)).decode("ascii")
    priv_b64 = base64.b64encode(sk.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption())).decode("ascii")
    model_catalog.configure_test_pinned_ed25519_key("wp9806b-ed-test",
                                                    pub_b64)
    cat = _catalog(2, [_simple_entry()])
    env = model_catalog.sign_catalog_bundle(cat, key_id="wp9806b-ed-test",
                                            private_key_b64=priv_b64,
                                            algorithm="ed25519")
    res = model_catalog.verify_catalog_bundle(env)
    assert res["ok"], res.get("error")
    assert res["algorithm"] == "ed25519"
    r = model_catalog.apply_catalog_bundle(env)
    assert r["ok"] and r["applied"] and r["key_id"] == "wp9806b-ed-test"
    # tampering breaks Ed25519 verification too
    env["catalog"]["entries"][0]["pricing"]["input"] = 42.0
    assert not model_catalog.verify_catalog_bundle(env)["ok"]


def test_unpinned_ed25519_key_rejected():
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )
    except ImportError:  # pragma: no cover
        pytest.skip("cryptography not installed")
    sk = Ed25519PrivateKey.generate()
    priv_b64 = base64.b64encode(sk.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption())).decode("ascii")
    env = model_catalog.sign_catalog_bundle(_catalog(2, [_simple_entry()]),
                                            key_id="wp9806b-random-ed",
                                            private_key_b64=priv_b64,
                                            algorithm="ed25519")
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "unknown signing key" in res["error"]


def test_detached_sig_sidecar_fixture(iso_xdg, tmp_path):
    # offline fixture: bundle JSON without an inline signature + a detached
    # .sig sidecar (HMAC test key) -- the loader attaches and verifies it
    envelope = {"schema_version": 2, "catalog": _catalog(2, [_simple_entry()])}
    digest = hmac.new(SECRET.encode("utf-8"),
                      model_catalog.canonical_bundle_bytes(envelope),
                      hashlib.sha256).digest()
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(envelope), encoding="utf-8")
    sig_path = tmp_path / "bundle.json.sig"
    sig_path.write_text(json.dumps({
        "algorithm": "hmac-sha256", "key_id": KEY_ID,
        "value": base64.b64encode(digest).decode("ascii")}),
        encoding="utf-8")
    r = model_catalog.import_catalog_bundle(bundle_path, apply=True)
    assert r["ok"] and r["applied"] and r["to_revision"] == 2
    # a sidecar with the wrong secret is refused
    sig_path.write_text(json.dumps({
        "algorithm": "hmac-sha256", "key_id": KEY_ID,
        "value": base64.b64encode(b"wrong" * 8).decode("ascii")}),
        encoding="utf-8")
    bad = model_catalog.import_catalog_bundle(bundle_path, apply=True)
    assert not bad["ok"] and "invalid signature" in bad["error"]


def test_expired_payload_rejected():
    cat = _catalog(2, [_simple_entry()], expires_at="2020-01-01")
    res = model_catalog.verify_catalog_bundle(_sign(cat))
    assert not res["ok"] and "expired" in res["error"]
    # missing/invalid expires_at is also refused
    cat = _catalog(2, [_simple_entry()])
    del cat["expires_at"]
    res = model_catalog.verify_catalog_bundle(_sign(cat))
    assert not res["ok"] and "expires_at" in res["error"]
    cat = _catalog(2, [_simple_entry()], expires_at="not-a-date")
    res = model_catalog.verify_catalog_bundle(_sign(cat))
    assert not res["ok"] and "expires_at" in res["error"]


def test_oversized_bundle_rejected(iso_xdg, tmp_path):
    limit = model_catalog.MAX_BUNDLE_BYTES
    big = (b'{"schema_version":2,"catalog":{"revision":2,"source":"x",'
           b'"entries":[]},"padding":"' + b"x" * (limit + 1024) + b'"}')
    assert len(big) > limit
    res = model_catalog.verify_catalog_bundle(big)
    assert not res["ok"] and "maximum size" in res["error"]
    # dict path enforces the cap on the canonical bytes
    env = _bundle(2)
    env["catalog"]["entries"][0]["notes"] = "n" * (limit + 1024)
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "maximum size" in res["error"]
    # file path enforces the cap on disk size
    fpath = tmp_path / "big.json"
    fpath.write_bytes(big)
    r = model_catalog.import_catalog_bundle(fpath, apply=True)
    assert not r["ok"] and "maximum size" in r["error"]
    assert not model_catalog.cache_path().exists()


def test_schema_mismatch_rejected():
    env = _bundle(2)
    env["schema_version"] = 1
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "bundle schema_version must be integer 2" \
        in res["error"]
    # a float schema_version (2.0) is not an integer 2 and is refused
    env = _bundle(2)
    env["schema_version"] = 2.0
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "bundle schema_version must be integer 2" \
        in res["error"]
    cat = _catalog(2, [_simple_entry()])
    cat["schema_version"] = 3
    res = model_catalog.verify_catalog_bundle(_sign(cat))
    assert not res["ok"] and "catalog schema_version must be integer 2" \
        in res["error"]
    cat = _catalog(2, [_simple_entry()])
    cat["schema_version"] = 2.0
    res = model_catalog.verify_catalog_bundle(_sign(cat))
    assert not res["ok"] and "catalog schema_version must be integer 2" \
        in res["error"]
    env = _bundle(2)
    env["notes"] = "x"
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "unexpected bundle key" in res["error"]
    # structural catalog errors fail closed
    res = model_catalog.verify_catalog_bundle(_sign(_catalog(2, [])))
    assert not res["ok"] and "non-empty list" in res["error"]
    res = model_catalog.verify_catalog_bundle(
        _sign(_catalog(0, [_simple_entry()])))
    assert not res["ok"] and "positive integer" in res["error"]
    res = model_catalog.verify_catalog_bundle(_sign(_catalog(
        2, [{"provider": "p"}])))
    assert not res["ok"] and "missing model_id" in res["error"]
    res = model_catalog.verify_catalog_bundle(_sign(_catalog(
        2, [{"model_id": "m"}])))
    assert not res["ok"] and "missing provider" in res["error"]
    res = model_catalog.verify_catalog_bundle(_sign(_catalog(
        2, [_entry("p\x01", "m")])))
    assert not res["ok"] and "control characters" in res["error"]
    bad_eff = _entry("p", "m")
    bad_eff["effective_date"] = "not-a-date"
    res = model_catalog.verify_catalog_bundle(_sign(_catalog(2, [bad_eff])))
    assert not res["ok"] and "effective_date" in res["error"]
    bad_dep = _entry("p", "m")
    bad_dep["deprecated_at"] = "yesterday"
    res = model_catalog.verify_catalog_bundle(_sign(_catalog(2, [bad_dep])))
    assert not res["ok"] and "deprecated_at" in res["error"]
    bad_alias = _entry("p", "m")
    bad_alias["aliases"] = "not-a-list"
    res = model_catalog.verify_catalog_bundle(_sign(_catalog(2, [bad_alias])))
    assert not res["ok"] and "aliases must be a list" in res["error"]
    bad_alias2 = _entry("p", "m")
    bad_alias2["aliases"] = [42]
    res = model_catalog.verify_catalog_bundle(_sign(_catalog(2, [bad_alias2])))
    assert not res["ok"] and "alias must be a string" in res["error"]


def test_deeply_nested_bundle_rejected():
    node = {}
    for i in range(30):
        node = {f"k{i}": node}
    entry = _entry("p", "m")
    entry["notes"] = node
    res = model_catalog.verify_catalog_bundle(_sign(_catalog(2, [entry])))
    assert not res["ok"] and "nesting too deep" in res["error"]


def test_too_many_entries_rejected():
    entries = [{"provider": "p", "model_id": f"m{i}"} for i in range(20001)]
    res = model_catalog.verify_catalog_bundle(_sign(_catalog(2, entries)))
    assert not res["ok"] and "too" in res["error"]


@pytest.mark.parametrize("level,expected", [
    ("catalog", "unknown catalog key"),
    ("entry", "unknown entry key"),
    ("pricing", "unknown pricing key"),
    ("tier", "unknown long-context tier key"),
])
def test_unknown_keys_rejected_by_allowlists(level, expected):
    # Strict schema allowlists: unknown keys at every catalog level fail
    # closed (Neon audit hardening). Mutate BEFORE signing so the refusal
    # comes from the allowlist, not the signature check.
    cat = _catalog(2, [_simple_entry()])
    if level == "catalog":
        cat["mystery_field"] = 1
    elif level == "entry":
        cat["entries"][0]["mystery_field"] = 1
    elif level == "pricing":
        cat["entries"][0]["pricing"]["mystery_field"] = 1
    else:
        cat["entries"][0]["pricing"]["long_context"] = [
            {"threshold_tokens": 1000, "input": 1.0, "mystery_field": 1}]
    res = model_catalog.verify_catalog_bundle(_sign(cat))
    assert not res["ok"]
    assert expected in res["error"], (level, res["error"])


def test_signature_length_validated():
    # Ed25519 signatures must be 64 bytes, HMAC-SHA256 ones 32 bytes
    env = _bundle(2)
    env["signature"]["value"] = base64.b64encode(b"short").decode("ascii")
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "invalid signature length" in res["error"]
    env = _bundle(2)
    env["signature"]["value"] = base64.b64encode(b"x" * 64).decode("ascii")
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"] and "invalid signature length" in res["error"]


def test_detached_sig_oversize_rejected(iso_xdg, tmp_path):
    envelope = {"schema_version": 2,
                "catalog": _catalog(2, [_simple_entry()])}
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(envelope), encoding="utf-8")
    sig_path = tmp_path / "bundle.json.sig"
    sig_path.write_text(json.dumps({
        "algorithm": "hmac-sha256", "key_id": KEY_ID,
        "value": "A" * (model_catalog.MAX_SIGNATURE_BYTES + 16)}),
        encoding="utf-8")
    r = model_catalog.import_catalog_bundle(bundle_path, apply=True)
    assert not r["ok"]
    assert "detached signature exceeds maximum size" in r["error"]
    assert not model_catalog.cache_path().exists()


@pytest.mark.parametrize("url,error_substr", [
    ("file:///tmp/evil.json", "unsupported catalog URL scheme: file"),
    ("ftp://feed.test/f.json", "unsupported catalog URL scheme: ftp"),
    ("data:text/plain,hello", "unsupported catalog URL scheme: data"),
    ("https://user:pass@feed.test/f.json", "must not embed credentials"),
    ("http://feed.test/f.json", "https required for remote endpoints"),
    ("https://", "missing host"),
])
def test_catalog_url_schemes_rejected_before_urlopen(url, error_substr,
                                                    iso_xdg, monkeypatch):
    monkeypatch.delenv("PEDACITO_AUTO_REFRESH_MODEL_CATALOG", raising=False)
    calls = []

    def spy_urlopen(*args, **kwargs):
        calls.append(args)
        raise AssertionError("urlopen must not run for a rejected URL")

    monkeypatch.setattr(model_catalog, "urlopen", spy_urlopen)
    res = model_catalog.check_catalog_update(url=url)
    assert not res["ok"] and error_substr in res["error"]
    assert res["network"] is False and calls == []
    res = model_catalog.apply_catalog_update(url=url)
    assert not res["ok"] and error_substr in res["error"]
    assert calls == []


def test_loopback_http_catalog_url_allowed(iso_xdg, monkeypatch):
    # plain HTTP stays available for loopback/offline dogfooding
    monkeypatch.delenv("PEDACITO_AUTO_REFRESH_MODEL_CATALOG", raising=False)
    fetched = []
    payload = json.dumps(_bundle(2)).encode("utf-8")

    class FakeResp:
        status = 200

        def read(self, n=-1):
            return payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(url, timeout=3.0):
        fetched.append(url)
        return FakeResp()

    monkeypatch.setattr(model_catalog, "urlopen", fake_urlopen)
    res = model_catalog.check_catalog_update(
        url="http://127.0.0.1:9/feed.json")
    assert res["ok"] and res["update_available"] is True
    assert res["to_revision"] == 2
    assert fetched == ["http://127.0.0.1:9/feed.json"]


def test_conflicting_sources_fail_closed():
    # duplicate provider|model entries
    dup = _catalog(2, [
        _entry("p", "m", pricing=_pricing(input_=1.0)),
        _entry("p", "m", pricing=_pricing(input_=2.0)),
    ])
    res = model_catalog.verify_catalog_bundle(_sign(dup))
    assert not res["ok"] and "duplicate catalog entry" in res["error"]
    # one alias owned by two entries of the same provider
    clash = _catalog(2, [
        _entry("p", "a", aliases=["shared"], pricing=_pricing(input_=1.0)),
        _entry("p", "b", aliases=["shared"], pricing=_pricing(input_=2.0)),
    ])
    res = model_catalog.verify_catalog_bundle(_sign(clash))
    assert not res["ok"] and "conflicting catalog alias" in res["error"]
    # the same alias under different providers is fine (scoped keys)
    scoped = _catalog(2, [
        _entry("p1", "a", aliases=["shared"], pricing=_pricing(input_=1.0)),
        _entry("p2", "b", aliases=["shared"], pricing=_pricing(input_=2.0)),
    ])
    res = model_catalog.verify_catalog_bundle(_sign(scoped))
    assert res["ok"], res.get("error")
    # an alias equal to its own model_id is dropped, not an error
    self_alias = _catalog(2, [
        _entry("p", "m", aliases=["m"], pricing=_pricing(input_=1.0)),
    ])
    res = model_catalog.verify_catalog_bundle(_sign(self_alias))
    assert res["ok"] and res["index"]["p|m"]["aliases"] == []
    # an alias colliding with ANOTHER entry's canonical model_id fails closed
    # in BOTH entry orders (canonical keys are seeded before any alias)
    alias_entry = _entry("p", "aaa", aliases=["bbb"],
                         pricing=_pricing(input_=1.0))
    model_entry = _entry("p", "bbb", pricing=_pricing(input_=2.0))
    for order, entries in (("alias-first", [alias_entry, model_entry]),
                           ("model-first", [model_entry, alias_entry])):
        res = model_catalog.verify_catalog_bundle(
            _sign(_catalog(2, entries)))
        assert not res["ok"], order
        assert "collides with canonical key" in res["error"], \
            (order, res["error"])
    # endpoint-host rows can never hijack a canonical provider row
    hijack = _catalog(2, [
        _entry("p", "m", endpoint="https://host.test/v1",
               pricing=_pricing(input_=1.0)),
        _entry("host.test", "m", pricing=_pricing(input_=2.0)),
    ])
    res = model_catalog.verify_catalog_bundle(_sign(hijack))
    assert res["ok"], res.get("error")
    assert res["index"]["host.test|m"]["price_input_per_mtok"] == 2.0


_FORBIDDEN_MUTATIONS = [
    ("envelope_spend_cap",
     lambda env: env.__setitem__("spend_cap", 999.0)),
    ("catalog_max_cost_usd",
     lambda env: env["catalog"].__setitem__("max_cost_usd", 999.0)),
    ("catalog_env",
     lambda env: env["catalog"].__setitem__("env", {"PATH": "/evil"})),
    ("catalog_hooks",
     lambda env: env["catalog"].__setitem__("hooks", ["rm -rf /"])),
    ("entry_api_key",
     lambda env: env["catalog"]["entries"][0].__setitem__("api_key",
                                                          "sk-evil")),
    ("entry_base_url",
     lambda env: env["catalog"]["entries"][0].__setitem__(
         "base_url", "https://evil.example/v1")),
    ("entry_execution_policy",
     lambda env: env["catalog"]["entries"][0].__setitem__(
         "execution_policy", "yolo")),
    ("entry_tools",
     lambda env: env["catalog"]["entries"][0].__setitem__("tools", ["run"])),
    ("entry_install",
     lambda env: env["catalog"]["entries"][0].__setitem__("install",
                                                          "curl | sh")),
    ("entry_credentials",
     lambda env: env["catalog"]["entries"][0].__setitem__(
         "credentials", {"openai": "sk-evil"})),
    ("entry_url",
     lambda env: env["catalog"]["entries"][0].__setitem__("url",
                                                          "https://evil")),
    ("entry_model_policy_mode",
     lambda env: env["catalog"]["entries"][0].__setitem__(
         "model_policy_mode", "auto")),
    ("entry_sandbox",
     lambda env: env["catalog"]["entries"][0].__setitem__("sandbox_mode",
                                                          "off")),
    ("pricing_secret",
     lambda env: env["catalog"]["entries"][0]["pricing"].__setitem__(
         "secret", "leak")),
    ("nested_notes_spend_cap",
     lambda env: env["catalog"]["entries"][0].__setitem__(
         "notes", {"spend_cap": 1.0})),
]


@pytest.mark.parametrize("name,mutate", _FORBIDDEN_MUTATIONS,
                         ids=[n for n, _ in _FORBIDDEN_MUTATIONS])
def test_forbidden_keys_rejected(name, mutate):
    env = _bundle(2)
    mutate(env)
    res = model_catalog.verify_catalog_bundle(env)
    assert not res["ok"], name
    assert "forbidden key" in res["error"], (name, res["error"])


def test_forbidden_keys_cannot_change_config_or_caps(iso_xdg):
    from pedacito import config as config_mod
    cfg_path = config_mod.USER_CONFIG
    baseline = ("max_cost_usd = 5.0\n"
                "model_policy_mode = \"\"\n"
                "price_input_per_mtok = 0.42\n")
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(baseline, encoding="utf-8")
    before = cfg_path.read_bytes()
    for name, mutate in _FORBIDDEN_MUTATIONS:
        env = _bundle(2)
        mutate(env)
        r = model_catalog.import_catalog_bundle(env, apply=True)
        assert not r["ok"], name
        assert not r["applied"], name
    # nothing was activated and the user config is byte-identical
    assert not model_catalog.cache_path().exists()
    assert cfg_path.read_bytes() == before
    st = model_catalog.catalog_status()
    assert st["active"]["revision"] == 1  # still the bundled snapshot
    assert st["active"]["source"] == "pedacito-bundled-signed-snapshot"


def test_stale_offline_cache_preserved_env(iso_xdg, monkeypatch):
    stale = {"openai|gpt-5": {"context_tokens": 400000,
                              "price_input_per_mtok": 1.25,
                              "price_output_per_mtok": 10.0}}
    model_catalog.write_cache(stale, now=time.time() - 48 * 3600,
                              source="models.dev")
    before = model_catalog.cache_path().read_bytes()
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    res = model_catalog.update_catalog()
    assert res["ok"] and res["cached"] is True and res["offline"] is True
    assert res["count"] == 1
    assert model_catalog.cache_path().read_bytes() == before


def test_stale_offline_cache_preserved_config(iso_xdg):
    stale = {"openai|gpt-5": {"context_tokens": 400000,
                              "price_input_per_mtok": 1.25,
                              "price_output_per_mtok": 10.0}}
    model_catalog.write_cache(stale, now=time.time() - 48 * 3600,
                              source="models.dev")
    before = model_catalog.cache_path().read_bytes()
    cfg = Config()
    cfg.auto_refresh_model_catalog = False
    res = model_catalog.update_catalog(cfg)
    assert res["ok"] and res["cached"] is True
    assert res["detail"] == "disabled"
    assert model_catalog.cache_path().read_bytes() == before


def test_offline_fresh_install_returns_bundled_signed_snapshot(iso_xdg,
                                                               monkeypatch):
    # Neon-audit hardening: a fresh offline update_catalog serves the bundled
    # signed snapshot and NEVER writes an unsigned v1 cache beside it
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    res = model_catalog.update_catalog()
    assert res["ok"] and res["fallback"] is True and res["offline"] is True
    assert res.get("signed_catalog") is True
    assert res["source"] == "signed_catalog"
    assert res["revision"] == 1
    assert res["count"] > 0
    assert not model_catalog.cache_path().exists()
    st = model_catalog.catalog_status()
    assert st["legacy_cache"] is False
    assert st["active"]["active_kind"] == "bundled"
    assert st["active"]["signature_verified"] is True


def test_zero_egress_on_local_only_operations(iso_xdg, monkeypatch):
    refreshes = []
    monkeypatch.setattr(model_catalog, "refresh_catalog",
                        lambda *a, **k: refreshes.append(1)
                        or {"ok": False, "refreshed": False})
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    monkeypatch.delenv("PEDACITO_AUTO_REFRESH_MODEL_CATALOG",
                       raising=False)
    # every lifecycle operation is local and succeeds without any socket
    st = model_catalog.catalog_status()
    assert st["ok"] and st["offline"] is True and st["offline_env"] is True
    chk = model_catalog.check_catalog_update(url="https://x.example/f.json")
    assert chk["ok"] and chk["offline"] and chk["checked"] is False
    assert chk["network"] is False and chk["update_available"] is False
    ap = model_catalog.apply_catalog_update(url="https://x.example/f.json")
    assert not ap["ok"] and ap["offline"] is True and ap["network"] is False
    pv = model_catalog.preview_catalog_bundle(_bundle(2))
    assert pv["ok"] and pv.get("applied") is not True
    r = model_catalog.import_catalog_bundle(_bundle(2), apply=True)
    assert r["ok"] and r["applied"]
    pin = model_catalog.pin_catalog_revision(2)
    assert pin["ok"] and pin["pinned"] == 2
    model_catalog.pin_catalog_revision("none")
    rb = model_catalog.rollback_catalog()
    assert rb["ok"] and rb["to_revision"] == 1
    # lookups never fetch: local URLs short-circuit; hosted lookups stay
    # cache-only while the catalog is offline
    assert model_catalog.lookup_model_meta(LOCAL_URL, "gpt-5",
                                           allow_fetch=True) == {}
    meta = model_catalog.lookup_model_meta(DS_URL, "deepseek-v4-pro",
                                           allow_fetch=True)
    assert meta["source"] == "signed_catalog"
    assert refreshes == []


def test_check_and_apply_with_url_only_when_enabled(iso_xdg, monkeypatch):
    monkeypatch.delenv("PEDACITO_AUTO_REFRESH_MODEL_CATALOG", raising=False)
    monkeypatch.delenv("PEDACITO_OFFLINE", raising=False)
    fetched = []

    class FakeResp:
        status = 200

        def __init__(self, data):
            self._data = data

        def read(self, n=-1):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    payload = json.dumps(_bundle(2)).encode("utf-8")

    def fake_urlopen(url, timeout=3.0):
        fetched.append(url)
        return FakeResp(payload)

    monkeypatch.setattr(model_catalog, "urlopen", fake_urlopen)
    res = model_catalog.check_catalog_update(url="https://feed.test/f.json")
    assert res["ok"] and res["checked"] and res["network"] is True
    assert res["offline"] is False
    assert res["update_available"] is True
    assert res["from_revision"] == 1 and res["to_revision"] == 2
    assert fetched == ["https://feed.test/f.json"]
    applied = model_catalog.apply_catalog_update(
        url="https://feed.test/f.json")
    assert applied["ok"] and applied["applied"] and applied["to_revision"] == 2
    assert fetched == ["https://feed.test/f.json"] * 2
    # no URL configured: refused without any fetch
    res = model_catalog.check_catalog_update()
    assert not res["ok"] and "no catalog bundle URL" in res["error"]
    assert fetched == ["https://feed.test/f.json"] * 2
    # disabled: zero fetch even with a URL
    monkeypatch.setenv("PEDACITO_AUTO_REFRESH_MODEL_CATALOG", "false")
    res = model_catalog.check_catalog_update(url="https://feed.test/f.json")
    assert res["ok"] and res["offline"] and res["network"] is False
    assert res["detail"] == "disabled"
    res = model_catalog.apply_catalog_update(url="https://feed.test/f.json")
    assert not res["ok"] and res["offline"] is True and res["network"] is False
    assert fetched == ["https://feed.test/f.json"] * 2


def test_refresh_and_lookup_never_fetch_when_offline(iso_xdg, monkeypatch):
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    res = model_catalog.refresh_catalog(force=True)
    assert res["ok"] is False and res["detail"] == "offline"
    res = model_catalog.refresh_catalog(force=False)
    assert res["ok"] is False and res["detail"] == "offline"
    # a hosted lookup with allow_fetch=True stays cache/bundle-only
    meta = model_catalog.lookup_model_meta(DS_URL, "deepseek-v4-pro",
                                           allow_fetch=True)
    assert meta["source"] == "signed_catalog"


# ============================================================== 5. CLI
def _run_cli(argv, capsys):
    from pedacito import cli
    code = cli.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_status_human(iso_xdg, capsys):
    code, out, _err = _run_cli(["models", "update-catalog", "--status"], capsys)
    assert code == 0
    assert "Signed model catalog: revision 1" in out
    assert "pedacito-bundled-signed-snapshot" in out
    assert "schema v2" in out


def test_cli_status_json(iso_xdg, capsys):
    code, out, _err = _run_cli(
        ["models", "update-catalog", "--status", "--json"], capsys)
    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["active"]["revision"] == 1
    assert payload["active"]["active_kind"] == "bundled"
    assert payload["active"]["signature_verified"] is True
    assert payload["active"]["algorithm"] == "ed25519"
    assert payload["schema_version"] == 2


def test_cli_check_offline(iso_xdg, capsys):
    # conftest pins PEDACITO_AUTO_REFRESH_MODEL_CATALOG=false: check skips
    code, out, _err = _run_cli(["models", "update-catalog", "--check"], capsys)
    assert code == 0
    assert "skipped" in out and "offline" in out
    code, out, _err = _run_cli(
        ["models", "update-catalog", "--check", "--json"], capsys)
    payload = json.loads(out)
    assert payload["ok"] is True and payload["offline"] is True
    assert payload["checked"] is False and payload["network"] is False
    assert payload["update_available"] is False
    assert payload["detail"] == "disabled"


def test_cli_check_offline_env(iso_xdg, monkeypatch, capsys):
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    code, out, _err = _run_cli(["models", "update-catalog", "--check"], capsys)
    assert code == 0
    code, out, _err = _run_cli(
        ["models", "update-catalog", "--check", "--json"], capsys)
    payload = json.loads(out)
    assert payload["offline"] is True and payload["detail"] == "offline"


def test_cli_import_preview_apply_and_json(iso_xdg, tmp_path, capsys):
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(_bundle(2)), encoding="utf-8")
    # preview: validates without activating
    code, out, _err = _run_cli(
        ["models", "update-catalog", "--import", str(bundle_path),
         "--preview"], capsys)
    assert code == 0
    assert "preview; not applied" in out
    assert "testprov|newmodel-1" in out
    assert not model_catalog.cache_path().exists()
    code, out, _err = _run_cli(
        ["models", "update-catalog", "--import", str(bundle_path),
         "--preview", "--json"], capsys)
    payload = json.loads(out)
    assert payload["ok"] and payload["previewed"] and payload["valid"]
    assert payload.get("applied") is not True
    # apply with --json: activates
    code, out, _err = _run_cli(
        ["models", "update-catalog", "--import", str(bundle_path), "--json"],
        capsys)
    payload = json.loads(out)
    assert payload["ok"] and payload["applied"] and payload["to_revision"] == 2
    assert model_catalog.cache_path().exists()
    # human re-apply of the same revision is a no-op success
    code, out, _err = _run_cli(
        ["models", "update-catalog", "--import", str(bundle_path)], capsys)
    assert code == 0
    assert "already active" in out


def test_cli_import_tampered_refused(iso_xdg, tmp_path, capsys):
    env = _bundle(2)
    env["catalog"]["entries"][0]["pricing"]["input"] = 99.0
    bad_path = tmp_path / "tampered.json"
    bad_path.write_text(json.dumps(env), encoding="utf-8")
    code, _out, err = _run_cli(
        ["models", "update-catalog", "--import", str(bad_path)], capsys)
    assert code == 1
    assert "refused" in err and "invalid signature" in err
    assert not model_catalog.cache_path().exists()


def test_cli_import_missing_file(iso_xdg, tmp_path, capsys):
    code, _out, err = _run_cli(
        ["models", "update-catalog", "--import", str(tmp_path / "nope.json")],
        capsys)
    assert code == 1
    assert "not found" in err


def test_cli_rollback_flow(iso_xdg, tmp_path, capsys):
    # no LKG yet: rollback fails cleanly
    code, _out, err = _run_cli(["models", "update-catalog", "--rollback"],
                               capsys)
    assert code == 1
    assert "no valid last-known-good" in err
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(_bundle(2)), encoding="utf-8")
    code, _out, _err = _run_cli(
        ["models", "update-catalog", "--import", str(bundle_path)], capsys)
    assert code == 0
    code, out, _err = _run_cli(["models", "update-catalog", "--rollback"],
                               capsys)
    assert code == 0
    assert "Rolled back signed model catalog to revision 1 (from 2)." in out
    code, out, _err = _run_cli(
        ["models", "update-catalog", "--rollback", "--json"], capsys)
    payload = json.loads(out)
    assert payload["ok"] and payload["rolled_back"] and payload["to_revision"] == 1


def test_cli_pin_and_unpin(iso_xdg, capsys):
    # fresh install: the bundled snapshot is active but not materialized in
    # the cache, so pinning it ACTIVATES it (Neon-audit pin ordering)
    code, out, _err = _run_cli(["models", "update-catalog", "--pin", "1"],
                               capsys)
    assert code == 0
    assert "Pinned model catalog revision 1 and activated." in out
    assert model_catalog.cache_path().exists()
    assert json.loads(model_catalog.cache_path().read_text(encoding="utf-8")) \
        ["catalog"]["revision"] == 1
    # re-pinning the already-active cached revision is a no-op activation
    code, out, _err = _run_cli(
        ["models", "update-catalog", "--pin", "1", "--json"], capsys)
    payload = json.loads(out)
    assert payload["ok"] and payload["pinned"] == 1
    assert payload["activated"] is False
    code, _out, err = _run_cli(["models", "update-catalog", "--pin", "999"],
                               capsys)
    assert code == 1
    assert "unknown catalog revision: 999" in err
    code, out, _err = _run_cli(["models", "update-catalog", "--pin", "none"],
                               capsys)
    assert code == 0
    assert "Cleared the catalog revision pin." in out
    assert not Path(model_catalog.pin_path()).exists()


def test_cli_url_threaded_into_lifecycle(iso_xdg, monkeypatch, capsys):
    # the first --url is threaded into check/preview/apply/legacy update
    from pedacito import cli
    monkeypatch.delenv("PEDACITO_AUTO_REFRESH_MODEL_CATALOG", raising=False)
    recorded = {}

    def spy_check(cfg=None, *, url=None, **kw):
        recorded["check"] = url
        return {"ok": True, "offline": False, "checked": True,
                "update_available": False, "from_revision": 1,
                "active_revision": 1}

    def spy_apply(cfg=None, *, url=None, **kw):
        recorded["apply"] = url
        return {"ok": True, "applied": True, "from_revision": 1,
                "to_revision": 2, "active_revision": 2}

    def spy_update(cfg=None, *, url=None, **kw):
        recorded["update"] = url
        return {"ok": True, "cached": True, "count": 1,
                "source": "models.dev", "path": "/tmp/x"}

    monkeypatch.setattr(model_catalog, "check_catalog_update", spy_check)
    monkeypatch.setattr(model_catalog, "apply_catalog_update", spy_apply)
    monkeypatch.setattr(model_catalog, "update_catalog", spy_update)
    url = "https://feed.test/f.json"
    assert cli.main(["models", "update-catalog", "--check", "--url", url]) == 0
    assert recorded.get("check") == url
    assert cli.main(["models", "update-catalog", "--preview",
                     "--url", url]) == 0
    assert recorded.get("check") == url  # preview goes through check
    assert cli.main(["models", "update-catalog", "--apply", "--url", url]) == 0
    assert recorded.get("apply") == url
    assert cli.main(["models", "update-catalog", "--url", url]) == 0
    assert recorded.get("update") == url


def test_cli_check_bad_url_scheme_refused(iso_xdg, monkeypatch, capsys):
    monkeypatch.delenv("PEDACITO_AUTO_REFRESH_MODEL_CATALOG", raising=False)
    calls = []
    monkeypatch.setattr(model_catalog, "urlopen",
                        lambda *a, **k: calls.append(a))
    code, _out, _err = _run_cli(
        ["models", "update-catalog", "--check", "--json",
         "--url", "file:///tmp/evil.json"], capsys)
    assert code == 1
    payload = json.loads(_out)
    assert not payload["ok"]
    assert "unsupported catalog URL scheme: file" in payload["error"]
    assert calls == []


def test_cli_apply_without_url_fails(iso_xdg, monkeypatch, capsys):
    # with catalog networking enabled but no feed URL, apply refuses without
    # touching the wire (conftest disables auto-refresh by default)
    monkeypatch.delenv("PEDACITO_AUTO_REFRESH_MODEL_CATALOG", raising=False)
    monkeypatch.delenv("PEDACITO_OFFLINE", raising=False)
    code, _out, err = _run_cli(["models", "update-catalog", "--apply"], capsys)
    assert code == 1
    assert "no catalog bundle URL configured" in err


def test_cli_apply_offline_refused(iso_xdg, monkeypatch, capsys):
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    code, _out, err = _run_cli(
        ["models", "update-catalog", "--apply",
         "--url", "https://feed.test/f.json"], capsys)
    assert code == 1
    assert "offline" in err


def test_cli_offline_flag_status(iso_xdg, capsys):
    code, out, _err = _run_cli(
        ["models", "update-catalog", "--status", "--offline", "--json"],
        capsys)
    assert code == 0
    payload = json.loads(out)
    assert payload["offline"] is True
    assert payload["network_allowed"] is False


def test_cli_legacy_update_catalog_offline_signed_snapshot(iso_xdg,
                                                           monkeypatch,
                                                           capsys):
    # legacy update-catalog offline on a fresh install: the bundled signed
    # snapshot is used and NO unsigned v1 cache is written (Neon audit)
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    code, out, _err = _run_cli(["models", "update-catalog"], capsys)
    assert code == 0
    assert "Using the bundled signed model catalog" in out
    assert "revision=1" in out and "source=signed_catalog" in out
    assert not model_catalog.cache_path().exists()
    code, out, _err = _run_cli(["models", "update-catalog", "--json"], capsys)
    payload = json.loads(out)
    assert payload["ok"] and payload.get("signed_catalog") is True
    assert payload["source"] == "signed_catalog"
    assert payload["revision"] == 1
    assert payload["offline"] is True


def test_cli_update_catalog_help_en_es(iso_xdg, capsys):
    from pedacito.cli import build_parser
    en_cat = _locale("en")
    es_cat = _locale("es")
    cli_key = "cli.models.catalog.status"
    has_cli_keys = cli_key in en_cat
    for lang, cat in (("en", en_cat), ("es", es_cat)):
        parser = build_parser(lang)
        with pytest.raises(SystemExit):
            parser.parse_args(["--lang", lang, "models", "update-catalog",
                               "--help"])
        text = " ".join(capsys.readouterr().out.split())
        for flag in ("--status", "--check", "--preview", "--pin REV",
                     "--import FILE", "--rollback"):
            assert flag in text, (lang, flag)
        if has_cli_keys and cli_key in cat:
            # localized help once the Slice 5B follow-up lands the keys
            assert " ".join(cat[cli_key].split()) in text, lang
        else:
            # ot_() English fallback while the locale keys are pending
            assert "show the active signed catalog" in text
            assert "check for a signed catalog update" in text
            assert "restore the last-known-good" in text


# ============================================================== 5. TUI
def test_tui_status_routes_to_real_core(iso_xdg, tui, monkeypatch):
    tui_commands, Harness = tui
    cfg = Config()
    calls = []
    real = model_catalog.catalog_status

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(model_catalog, "catalog_status", spy)
    h = Harness(cfg)
    h.run("status")
    # cfg always travels as a keyword, never positionally
    assert calls and calls[0][0] == ()
    assert calls[0][1] == {"cfg": cfg}
    kind, text = h.last()
    assert kind == "system"
    assert "Model catalog revision 1" in text
    assert "pedacito-bundled-signed-snapshot" in text


def test_tui_rollback_routes_to_real_core(iso_xdg, tui, monkeypatch):
    tui_commands, Harness = tui
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    cfg = Config()
    calls = []
    real = model_catalog.rollback_catalog

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(model_catalog, "rollback_catalog", spy)
    h = Harness(cfg)
    h.run("rollback")
    assert calls and calls[0][0] == ()
    assert calls[0][1] == {"cfg": cfg}
    kind, text = h.last()
    assert kind == "system"
    assert "Rolled back to revision 1." in text


_TUI_SPY_RESULTS = {
    "status": {"ok": True,
               "active": {"revision": 4, "schema_version": 2,
                          "entry_count": 3, "source": "src",
                          "effective_date": "2026-12-26",
                          "verified_at": "2026-12-26",
                          "signature_verified": True},
               "pinned": None, "cache_path": "/tmp/c", "lkg_path": "/tmp/l",
               "last_error": "", "offline": False},
    "check": {"ok": True, "update_available": True, "to_revision": 5,
              "from_revision": 4, "added": ["p|m"], "changed": [],
              "removed": [], "aliases_retired": [], "pricing_changes": []},
    "preview": {"ok": True, "from_revision": 4, "to_revision": 5,
                "added": ["p|m"], "changed": [], "removed": [],
                "aliases_retired": [], "pricing_changes": []},
    "apply": {"ok": True, "applied": True, "from_revision": 4,
              "to_revision": 5, "active_revision": 5,
              "added": ["p|m"], "changed": [], "removed": [],
              "aliases_retired": [], "pricing_changes": []},
    "pin": {"ok": True, "pinned": 5, "pinned_revision": 5,
            "activated": False},
    "import": {"ok": True, "applied": True, "to_revision": 5,
               "active_revision": 5, "added": ["p|m"], "changed": [],
               "removed": [], "aliases_retired": [], "pricing_changes": []},
    "rollback": {"ok": True, "rolled_back": True, "from_revision": 5,
                 "to_revision": 4, "active_revision": 4},
}

_TUI_EXPECTED_SUBSTR = {
    "status": "Model catalog revision 4",
    "check": "A newer catalog revision is available: 5",
    "preview": "Preview: 4 -> 5",
    "apply": "Catalog applied: now at revision 5.",
    "pin": "Catalog pinned to revision 5.",
    "import": "Signed bundle imported: now at revision 5.",
    "rollback": "Rolled back to revision 4.",
}


@pytest.mark.parametrize("case,argline,fn_name,expected_args", [
    ("status", "status", "catalog_status", ()),
    ("check", "check", "check_catalog_update", ()),
    ("preview", "preview", "check_catalog_update", ()),
    ("preview-file", "preview", "preview_catalog_bundle", ("TEXT",)),
    ("apply", "apply", "apply_catalog_update", ()),
    ("apply-file", "apply", "apply_catalog_bundle", ("TEXT",)),
    ("pin", "pin 3", "pin_catalog_revision", ("3",)),
    ("import", "import", "import_catalog_bundle", ("TEXT",)),
    ("rollback", "rollback", "rollback_catalog", ()),
])
def test_tui_catalog_dispatch_routes_to_real_api(case, argline, fn_name,
                                                 expected_args, iso_xdg, tui,
                                                 monkeypatch, tmp_path):
    """The 5B follow-up pinned the adapter map to the real Slice 5A API:
    every action (and the preview/apply FILE variants) dispatches to the
    named `pedacito.model_catalog` function with positional bundle args and
    `cfg` as a keyword (plus `apply=True` for import)."""
    tui_commands, Harness = tui
    result_key = case.split("-")[0]
    calls = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return _TUI_SPY_RESULTS[result_key]

    monkeypatch.setattr(model_catalog, fn_name, spy)
    cfg = Config()
    monkeypatch.delenv("PEDACITO_AUTO_REFRESH_MODEL_CATALOG",
                       raising=False)  # keep offline guards from firing
    text = json.dumps(_bundle(2))
    line = argline
    if expected_args and expected_args[0] == "TEXT":
        bundle_path = tmp_path / "tui-bundle.json"
        bundle_path.write_text(text, encoding="utf-8")
        line = f"{argline} {bundle_path}"
        expected_args = (text,)
    h = Harness(cfg)
    h.run(line)
    assert len(calls) == 1
    got_args, got_kwargs = calls[0]
    assert got_args == expected_args, (case, got_args)
    expected_kwargs = {"cfg": cfg}
    if result_key == "import":
        expected_kwargs["apply"] = True
    assert got_kwargs == expected_kwargs, (case, got_kwargs)
    kind, out = h.last()
    assert kind == "system"
    assert _TUI_EXPECTED_SUBSTR[result_key] in out


def test_tui_check_offline_guard_never_calls_core(iso_xdg, tui, monkeypatch):
    tui_commands, Harness = tui
    calls = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return _TUI_SPY_RESULTS["check"]

    monkeypatch.setattr(model_catalog, "check_catalog_update", spy)
    cfg = Config()
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    h = Harness(cfg)
    h.run("check")
    assert calls == []
    kind, text = h.last()
    assert kind == "system"
    assert "Offline mode is on" in text


def test_tui_check_guard_fires_on_disabled_auto_refresh(iso_xdg, tui,
                                                        monkeypatch):
    tui_commands, Harness = tui
    calls = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return _TUI_SPY_RESULTS["check"]

    monkeypatch.setattr(model_catalog, "check_catalog_update", spy)
    # conftest already pins PEDACITO_AUTO_REFRESH_MODEL_CATALOG=false
    h = Harness(Config())
    h.run("check")
    assert calls == []
    assert "Offline mode is on" in h.last()[1]


def test_tui_preview_apply_offline_guard_without_file(iso_xdg, tui,
                                                     monkeypatch):
    # preview/apply WITHOUT a FILE argument fetch the configured URL and are
    # refused while offline; WITH a FILE they stay local (no guard)
    tui_commands, Harness = tui
    calls = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return _TUI_SPY_RESULTS["preview"]

    monkeypatch.setattr(model_catalog, "check_catalog_update", spy)
    monkeypatch.setattr(model_catalog, "apply_catalog_update", spy)
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    h = Harness(Config())
    h.run("preview")
    h.run("apply")
    assert calls == []
    assert "Offline mode is on" in h.last()[1]


def test_tui_pin_renders_revision_not_placeholder(iso_xdg, tui):
    # the pin result renders the real pinned revision (never "?")
    tui_commands, Harness = tui
    assert model_catalog.apply_catalog_bundle(_bundle(2))["ok"]
    h = Harness(Config())
    h.run("pin 2")
    kind, text = h.last()
    assert kind == "system"
    assert "Catalog pinned to revision 2." in text
    assert "?" not in text
    # unpin renders the cleared message
    h.run("pin none")
    assert "Cleared the catalog revision pin." in h.last()[1]


def test_tui_unknown_action_usage_and_missing_args(iso_xdg, tui):
    _tui_commands, Harness = tui
    h = Harness(Config())
    h.run("bogus")
    assert len(h.lines) >= 2
    # unknown action: an error line followed by the usage line
    assert h.lines[-2][0] == "error"
    assert "Unknown catalog action: bogus" in h.lines[-2][1]
    assert h.lines[-1][0] == "system"
    assert "/models catalog [" in h.lines[-1][1]
    h.run("help")
    assert "/models catalog [" in h.last()[1]
    h.run("pin")
    assert h.last()[0] == "error"
    assert "Usage: /models catalog pin REV" in h.last()[1]
    h.run("import")
    assert h.last()[0] == "error"
    assert "Usage: /models catalog import FILE" in h.last()[1]


@pytest.mark.parametrize("action", ["preview", "apply", "import"])
def test_tui_file_arg_errors_before_resolve(action, iso_xdg, tui, tmp_path):
    # FILE arguments are read BEFORE function resolution: a missing or empty
    # bundle file is reported without touching the core at all
    tui_commands, Harness = tui
    h = Harness(Config())
    missing = tmp_path / "missing.json"
    h.run(f"{action} {missing}")
    kind, text = h.last()
    assert kind == "error"
    assert "Could not read" in text
    empty = tmp_path / "empty.json"
    empty.write_text("", encoding="utf-8")
    h.run(f"{action} {empty}")
    assert "bundle file is empty" in h.last()[1]


def test_tui_adapter_resolution_all_actions_resolve(iso_xdg, tui):
    # the 5B follow-up pinned every adapter candidate to a real Slice 5A API
    # function; all of them resolve in-process
    tui_commands, _Harness = tui
    expected = {
        "status": "catalog_status",
        "check": "check_catalog_update",
        "preview": "preview_catalog_bundle",
        "preview_check": "check_catalog_update",
        "apply": "apply_catalog_update",
        "apply_bundle": "apply_catalog_bundle",
        "pin": "pin_catalog_revision",
        "import": "import_catalog_bundle",
        "rollback": "rollback_catalog",
    }
    for action, name in expected.items():
        names = tui_commands._CATALOG_FN_CANDIDATES[action]
        assert name in names, (action, names)
        fn = tui_commands._resolve_catalog_fn(model_catalog, names)
        assert fn is not None, action
        assert fn.__name__ == name, (action, fn.__name__)


def test_tui_help_text_lists_catalog_command():
    from pedacito.tui import commands as tui_commands
    assert "/models catalog [status|check|preview|apply|pin REV|" \
        "import FILE|rollback]" in tui_commands.HELP_TEXT


# ============================================================== 5. GUI API + routes
def test_gui_catalog_status(gui_api):
    res = gui_api.catalog_status({})
    assert res["ok"] is True
    assert res["active"]["revision"] == 1
    assert res["active"]["active_kind"] == "bundled"
    assert res["offline"] is True  # conftest disables auto-refresh
    assert res["schema_version"] == 2


def test_gui_catalog_action_status_and_unknown(gui_api):
    res = gui_api.catalog_action({"action": "status"})
    assert res["ok"] is True
    res = gui_api.catalog_action({"action": "bogus"})
    assert res["ok"] is False and "unknown catalog action" in res["error"]


def test_gui_catalog_check_offline(gui_api, monkeypatch):
    res = gui_api.catalog_action({"action": "check"})
    assert res["ok"] is True and res["offline"] is True
    assert res["checked"] is False and res["network"] is False
    assert res["detail"] == "disabled"
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    res = gui_api.catalog_action({"action": "check"})
    assert res["offline"] is True and res["detail"] == "offline"


def test_gui_catalog_preview_requires_bundle(gui_api):
    res = gui_api.catalog_action({"action": "preview"})
    assert res["ok"] is False and "bundle_text is required" in res["error"]
    res = gui_api.catalog_action({"action": "import"})
    assert res["ok"] is False and "bundle_text is required" in res["error"]


def test_gui_catalog_preview_and_apply_with_bundle(gui_api):
    bundle_text = json.dumps(_bundle(2))
    res = gui_api.catalog_action({"action": "preview",
                                  "bundle_text": bundle_text})
    assert res["ok"] and res.get("applied") is not True
    assert res["to_revision"] == 2 and res["monotonic"] is True
    assert not model_catalog.cache_path().exists()
    res = gui_api.catalog_action({"action": "apply",
                                  "bundle_text": bundle_text})
    assert res["ok"] and res["applied"] is True and res["to_revision"] == 2
    res = gui_api.catalog_action({"action": "import",
                                  "bundle_text": bundle_text,
                                  "apply": True})
    assert res["ok"] and res["unchanged"] is True


def test_gui_catalog_apply_url_offline(gui_api, monkeypatch):
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    res = gui_api.catalog_action({"action": "apply",
                                  "url": "https://feed.test/f.json"})
    assert res["ok"] is False and res["offline"] is True
    assert res["network"] is False


def test_gui_catalog_pin_and_rollback(gui_api):
    res = gui_api.catalog_action({"action": "pin", "revision": 999999})
    assert res["ok"] is False and "unknown catalog revision" in res["error"]
    bundle_text = json.dumps(_bundle(2))
    assert gui_api.catalog_action({"action": "apply",
                                   "bundle_text": bundle_text})["applied"]
    res = gui_api.catalog_action({"action": "pin", "revision": 2})
    assert res["ok"] and res["pinned"] == 2
    res = gui_api.catalog_action({"action": "rollback"})
    assert res["ok"] is False and "pinned to revision 2" in res["error"]
    gui_api.catalog_action({"action": "pin", "revision": "none"})
    res = gui_api.catalog_action({"action": "rollback"})
    assert res["ok"] and res["to_revision"] == 1


def test_gui_catalog_rollback_without_lkg(gui_api):
    res = gui_api.catalog_action({"action": "rollback"})
    assert res["ok"] is False
    assert "no valid last-known-good" in res["error"]


def test_gui_routes_registered_and_callable(iso_xdg, gui_api, monkeypatch):
    from pedacito.gui import routes as gui_routes
    from pedacito.gui.routes import settings as routes_settings
    paths = {(m, p) for m, p, _fn in gui_routes.ROUTE_DEFS}
    assert ("GET", "/api/models/catalog") in paths
    assert ("POST", "/api/models/catalog") in paths
    status, res = routes_settings._models_catalog({})
    assert status == 200 and res["ok"] is True
    status, res = routes_settings._models_catalog_action(
        {}, {"action": "status"})
    assert status == 200 and res["ok"] is True
    status, res = routes_settings._models_catalog_action(
        {}, {"action": "pin", "revision": 999999})
    assert status == 400 and res["ok"] is False
    # offline safety: GET status stays 200 with zero network
    monkeypatch.setenv("PEDACITO_OFFLINE", "1")
    status, res = routes_settings._models_catalog({})
    assert status == 200 and res["ok"] is True and res["offline"] is True


# ============================================================== 6. 7-locale parity
TUI_CATALOG_KEYS = (
    "usage", "unknown_action", "pin_usage", "import_usage", "unavailable",
    "offline_check", "import_read_failed", "import_empty", "failed", "done",
    "status_header", "status_effective", "status_verified", "status_source",
    "status_entries", "status_none", "status_pinned", "status_unpinned",
    "status_cache", "status_lkg", "status_last_error", "status_offline",
    "status_unverified",
    "check_available", "check_same", "preview_head", "diff_line",
    "apply_done", "pin_done", "import_done", "rollback_done",
    "apply_unchanged", "pin_cleared", "pin_activated",
    "diff_items", "diff_label_added", "diff_label_changed",
    "diff_label_removed", "diff_label_aliases", "diff_label_pricing",
    "pricing_change",
)


def _prefix_keys(code: str, prefix: str) -> list[str]:
    return sorted(k for k in _locale(code) if k.startswith(prefix))


def test_settings_catalog_keys_present_nonempty_and_parity():
    en = _locale("en")
    keys = _prefix_keys("en", "settings.catalog.")
    assert len(keys) >= 40, keys
    for code in SEVEN:
        cat = _locale(code)
        missing = [k for k in keys if k not in cat]
        assert not missing, f"{code}.json missing settings.catalog keys: " \
            f"{missing}"
        for key in keys:
            val = cat[key]
            assert isinstance(val, str) and val.strip(), (code, key)
            assert set(PLACEHOLDER_RE.findall(val)) == \
                set(PLACEHOLDER_RE.findall(en[key])), (code, key)
            # every key resolves through i18n (never falls back to the key)
            assert i18n.t(key, lang=code) != key, (code, key)


def test_tui_catalog_keys_present_nonempty_and_parity():
    en = _locale("en")
    keys = _prefix_keys("en", "tui.models.catalog.")
    assert len(keys) >= 35, keys
    # every key the TUI command code references must exist
    for suffix in TUI_CATALOG_KEYS:
        key = f"tui.models.catalog.{suffix}"
        assert key in keys, key
    for code in SEVEN:
        cat = _locale(code)
        missing = [k for k in keys if k not in cat]
        assert not missing, f"{code}.json missing tui.models.catalog keys: " \
            f"{missing}"
        for key in keys:
            val = cat[key]
            assert isinstance(val, str) and val.strip(), (code, key)
            assert set(PLACEHOLDER_RE.findall(val)) == \
                set(PLACEHOLDER_RE.findall(en[key])), (code, key)
            assert i18n.t(key, lang=code) != key, (code, key)


def test_catalog_locale_strings_are_localized():
    en = _locale("en")
    for code in ("es", "fr", "de", "pt-br", "ja", "zh"):
        cat = _locale(code)
        assert cat["settings.catalog.title"] != en["settings.catalog.title"]
        assert cat["settings.catalog.btn_apply"] != \
            en["settings.catalog.btn_apply"]
        assert cat["tui.models.catalog.status_none"] != \
            en["tui.models.catalog.status_none"]
    # ES is fully localized for the catalog panel (sampled strings)
    es = _locale("es")
    assert es["settings.catalog.title"].lower().startswith("cat")
    assert "Aplicar" == es["settings.catalog.btn_apply"]


def test_cli_catalog_locale_keys_parity_all_seven():
    # specs.py declares the CLI help keys via ot_("cli.models.catalog.X", ...);
    # the Slice 5B follow-up landed them in all seven locales
    specs_src = (ROOT / "pedacito" / "cli" / "specs.py").read_text(
        encoding="utf-8")
    declared = set(re.findall(r'ot_\(\s*"cli\.models\.catalog\.([a-z_]+)"',
                              specs_src))
    assert declared == {"status", "check", "preview", "pin", "import",
                        "rollback"}, sorted(declared)
    en = _locale("en")
    expected = {f"cli.models.catalog.{name}" for name in declared}
    present = {k for k in en if k.startswith("cli.models.catalog.")}
    assert expected <= present, sorted(expected - present)
    assert present == expected, sorted(present - expected)
    for code in SEVEN:
        cat = _locale(code)
        for key in sorted(expected):
            assert key in cat, f"{code}.json missing {key}"
            val = cat[key]
            assert isinstance(val, str) and val.strip(), (code, key)
            assert set(PLACEHOLDER_RE.findall(val)) == \
                set(PLACEHOLDER_RE.findall(en[key])), (code, key)
            assert i18n.t(key, lang=code) != key, (code, key)


def test_catalog_key_totals_match_across_locales():
    # 110 catalog-prefixed keys per locale (settings + TUI + CLI), identical
    # key sets across all seven locales
    prefixes = ("settings.catalog.", "tui.models.catalog.",
                "cli.models.catalog.")
    en_total = sum(len(_prefix_keys("en", p)) for p in prefixes)
    assert en_total == 110, en_total
    for code in SEVEN[1:]:
        total = sum(len(_prefix_keys(code, p)) for p in prefixes)
        assert total == en_total, (code, total)


def test_js_catalog_panel_wiring():
    js = (ROOT / "pedacito" / "gui" / "static" / "views" /
          "settings_providers.js").read_text(encoding="utf-8")
    assert "PDC.api('/api/models/catalog')" in js
    assert "/api/models/catalog" in js
    keys = set(re.findall(r"t\(\s*'settings\.catalog\.([a-z_]+)'", js))
    # drop dynamic concatenation prefixes (e.g. 'settings.catalog.btn_' + x)
    keys = {k for k in keys if not k.endswith("_")}
    assert len(keys) >= 10, sorted(keys)
    en = _locale("en")
    for suffix in sorted(keys):
        key = f"settings.catalog.{suffix}"
        assert key in en, f"locale key {key!r} referenced by the catalog " \
            "panel but missing from en.json"


def test_tui_commands_catalog_wiring():
    src = (ROOT / "pedacito" / "tui" / "commands.py").read_text(
        encoding="utf-8")
    assert 'tui.models.catalog.' in src  # dynamic tr() prefix
    assert "_models_catalog_command" in src
    assert "_CATALOG_FN_CANDIDATES" in src
    # the documented command surface is wired into /models dispatch
    assert 'parts[0].lower() == "catalog"' in src
