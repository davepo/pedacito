"""WP-9806 (Part A) Slice 4C: parametrized regressions for the DeepSeek
Flash/Pro pricing fix and the visible model-rate surfaces.

Coverage map (Plan 04 checklist):
  1. DeepSeek exact/alias pricing: deepseek-flash / deepseek-v4.1-flash /
     deepseek-v4-flash = $0.15 in / $0.003 cache / $0.60 out; deepseek-v4-pro
     / deepseek-pro = $0.66 / $0.022 / $1.98; deepseek-chat and
     deepseek-reasoner stay distinct; bare family roots never swallow a
     variant suffix (deepseek-v4 vs -pro, deepseek-v4.1 vs -flash), and the
     curated provider/GUI preset lists carry the new ids.
  2. `_HOST_PRICES` is tagged `unverified_host_estimate`, never binding under
     strict cost caps (ledger reserve refuses with `unknown_pricing`), and
     `fill_default_prices` never stamps a host-only guess onto the config.
  3. `billing.resolve_profile_rate_summary` returns exactly the plan's field
     set with the plan's rate_source enum; explicit 0.0 stays 0.0 and is
     distinct from None/unknown; local GPU reads `$0 local` semantics; zero
     network I/O (every test runs behind a network-fail fixture).
  4. `_extract_provider_model_meta` / `_provider_rows` carry
     price_cache_write_per_mtok and optional price_reasoning_per_mtok.
  5. `import_hosted_models` persists verified Tier-1 provider pricing only;
     catalog/built-in/unverified host estimates are never frozen as overrides,
     and the GUI `hcImport()` forwards only provider-marked rows.
  6. `profile_rates` is exposed in GET /api/settings `payload()`,
     `profiles.list_profiles`, `profiler.build_report` and `modelcard.render`,
     and rendered visibly by the CLI (`pdc models show`/`list`,
     `pdc profile --show`) and the TUI helpers.
  7. 7-locale key/placeholders parity for the WP-9806A keys (en, es, fr, de,
     pt-br, ja, zh) with EN/ES present and localized, following the repo
     convention in tests/test_wp9801_loops_surfaces.py.
  8. Follow-up regressions: process-global language isolation (the
     `format_rate_summary`/modelcard/CLI paths honour `i18n.get_current_lang()`,
     so the suite pins English and restores it), loopback tier="hosted"
     profiles resolving metered distinct rates while genuinely local profiles
     stay local_gpu, Tier-2 explicit 0.0 catalog zeros staying verified,
     nested `cache_creation` dict extraction, and the `modelcard.render`
     Unknown/unverified fallback on resolver failure.

Everything is offline and hermetic: the models.dev cache read is stubbed per
test, the GUI state is a stub (no server), the network fixture fails any
socket/urlopen/catalog refresh that slips through, and the language fixture
pins PEDACITO_LANG=en + the i18n global. The file is ASCII-only so it stays
portable under PYTHONIOENCODING=cp1252.
"""
from __future__ import annotations

import dataclasses
import json
import re
import sys
import threading
import time
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, i18n, model_catalog, providers  # noqa: E402
from pedacito.config import Config  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
STATIC = ROOT / "pedacito" / "gui" / "static"
SEVEN = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")

DS_URL = "https://api.deepseek.com/v1"
LOCAL_URL = "http://127.0.0.1:11434/v1"

# The plan's exact rates (input, cached-read, output) USD per Mtok.
FLASH = (0.15, 0.003, 0.60)
PRO = (0.66, 0.022, 1.98)
V4_ROOT = (0.27, 0.07, 1.10)
REASONER = (0.55, 0.14, 2.19)
BUILTIN_DATE = "2026-12-26"

FLASH_IDS = ("deepseek-flash", "deepseek-v4.1-flash", "deepseek-v4-flash",
             "deepseek/deepseek-flash", "deepseek/deepseek-v4-flash",
             "deepseek-v4-flash:free", "deepseek-v4-flash-20260101",
             "models/deepseek-v4-flash")
PRO_IDS = ("deepseek-v4-pro", "deepseek-pro", "deepseek/deepseek-v4-pro",
           "deepseek-v4-pro:free", "deepseek-v4-pro-20260101")
# Models with NO exact built-in row: only the per-host flagship fallback can
# answer for them, and it must stay unverified everywhere.
HOST_ONLY_IDS = ("deepseek-future-xyz", "deepseek-v4-mini",
                 "deepseek-legacy-abc")

# The plan's resolver field set, exactly.
RATE_FIELDS = ("input_per_mtok", "output_per_mtok", "cached_per_mtok",
               "cache_write_per_mtok", "reasoning_per_mtok", "billing_mode",
               "rate_source", "effective_date", "verified", "unknown")

# Locale keys Plan 04 adds (GUI editor + pills + hosted-import tooltips +
# TUI rates lines).
WP9806A_KEYS = (
    "settings.rates.title",
    "settings.rates.hint",
    "settings.rates.pill.in_out",
    "settings.rates.pill.cached",
    "settings.rates.pill.cache_write",
    "settings.rates.pill.reasoning",
    "settings.rates.unknown",
    "settings.rates.unknown_rate",
    "settings.rates.unknown_title",
    "settings.rates.local",
    "settings.rates.local_title",
    "settings.rates.effective",
    "settings.rates.effective_unknown",
    "settings.rates.verified",
    "settings.rates.unverified",
    "settings.rates.billing_mode",
    "settings.rates.src.explicit",
    "settings.rates.src.provider",
    "settings.rates.src.signed_catalog",
    "settings.rates.src.models_dev",
    "settings.rates.src.builtin_estimate",
    "settings.rates.src.unknown",
    "settings.rates.src.flat_rate_quota",
    "settings.rates.field.input",
    "settings.rates.field.output",
    "settings.rates.field.cached_read",
    "settings.rates.field.cache_write",
    "settings.rates.field.reasoning",
    "settings.rates.source_label",
    "settings.rates.reset",
    "settings.rates.reset_title",
    "settings.rates.reset_done",
    "settings.rates.override_hint",
    "settings.rates.invalid",
    "settings.hosted.price_unknown_title",
    "settings.hosted.price_provider_title",
    "settings.hosted.price_catalog_title",
    "settings.hosted.price_estimate_title",
    "tui.rates.line",
    "tui.profile.rates_title",
    "tui.profile.rates_hint",
)


# ============================================================== fixtures
@pytest.fixture(autouse=True)
def _isolate_language(monkeypatch):
    """Pin the process-global i18n language to English for the duration.

    `billing.format_rate_summary`/`format_rate_label`, `modelcard.render`,
    `profiler.format_profile_report` and the CLI preparse all honour
    `i18n.get_current_lang()`, and other suites in a full run can leave the
    global set to a non-English value (or the OS locale can steer
    `detect_lang`). Save/restore the previous language, force `PEDACITO_LANG=en`
    (highest `detect_lang` precedence after an explicit `--lang`), and drop the
    POSIX locale vars so the fallback chain also lands on English even if the
    env scrubbing order ever changes.
    """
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
    """Fail any network attempt: the resolver, import and render paths are
    read-only on the hot path and must never touch the wire."""

    def _fail(*args, **kwargs):
        raise AssertionError("network I/O is forbidden in WP-9806A tests")

    monkeypatch.setattr(model_catalog, "urlopen", _fail)
    monkeypatch.setattr(model_catalog, "refresh_catalog", _fail)
    monkeypatch.setattr(model_catalog, "update_catalog", _fail)
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _fail)
    try:
        import urllib3.connectionpool as cp
        monkeypatch.setattr(cp.HTTPConnectionPool, "urlopen", _fail)
        monkeypatch.setattr(cp.HTTPSConnectionPool, "urlopen", _fail)
    except ImportError:  # pragma: no cover - urllib3 is optional here
        pass


@pytest.fixture
def no_catalog_cache(monkeypatch):
    """Deterministic rate resolution: the bundled/live models.dev cache never
    leaks in (the developer's real cache must not change test outcomes)."""
    monkeypatch.setattr(model_catalog, "read_cache", lambda *a, **k: None)


def _seed_catalog(monkeypatch, index: dict, source: str = "offline-fallback",
                  fetched_at: float | None = None):
    """Serve a synthetic models.dev cache from memory (no disk, no network)."""
    payload = {"fetched_at": fetched_at if fetched_at is not None else time.time(),
               "index": dict(index), "source": source}
    monkeypatch.setattr(model_catalog, "read_cache", lambda *a, **k: dict(payload))


def _hosted_cfg(model: str, *, base_url: str = DS_URL, profile: str = "p",
                tier: str = "hosted", **explicit_prices) -> Config:
    """A hosted config whose active profile `profile` carries optional
    explicit price_* overrides stamped as that profile's own rates."""
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = model
    cfg.provider = "openai"
    cfg.tier = tier
    cfg.active_tier = tier
    cfg.active_profile = profile
    cfg.profiles = {profile: {"base_url": base_url, "model": model,
                              "tier": tier}}
    for key, val in explicit_prices.items():
        setattr(cfg, key, val)
        cfg.sources[key] = f"profile '{profile}' (explicit)"
    return cfg


def _local_cfg(model: str = "llama3") -> Config:
    cfg = Config()
    cfg.base_url = LOCAL_URL
    cfg.model = model
    cfg.provider = "ollama"
    cfg.active_profile = ""
    return cfg


def _rates_in(cfg: Config, model: str, endpoint: str) -> object:
    return billing.resolve_rates(cfg, wire_model=model, endpoint=endpoint)


class _StubGuiState:
    """The minimal GUI STATE surface `payload()`/`import_hosted_models()`
    touch: no server, no threads, no project."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.root = None
        self.lock = threading.Lock()
        self.profile_request = ""

    def global_config(self) -> Config:
        return self.cfg


@pytest.fixture
def gui_api(monkeypatch, no_catalog_cache):
    """settings_api with a stubbed GUI STATE bound to a caller-supplied cfg."""
    from pedacito.gui import settings_api
    monkeypatch.setattr(settings_api, "USER_CONFIG",
                        settings_api.config_mod.USER_CONFIG)

    def _install(cfg: Config):
        monkeypatch.setattr(settings_api, "STATE", _StubGuiState(cfg))
        return settings_api

    return _install


@pytest.fixture
def import_api(monkeypatch, tmp_path, no_catalog_cache):
    """settings_api.import_hosted_models against a throwaway user config."""
    from pedacito.gui import settings_api
    path = tmp_path / "imported.toml"
    monkeypatch.setattr(settings_api, "STATE", _StubGuiState(Config()))
    monkeypatch.setattr(settings_api, "config_path", lambda which: path)
    monkeypatch.setattr(
        settings_api, "reload_state_config",
        lambda profile=None: {"active_profile": profile or "",
                              "profiles": {}})
    return settings_api, path


def _catalog(code: str) -> dict:
    return json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))


# ============================================================== 1. DeepSeek pricing
@pytest.mark.parametrize("model_id", FLASH_IDS)
def test_builtin_flash_ids_price_exactly(no_catalog_cache, model_id):
    prices, source, meta = providers.default_prices_with_meta(DS_URL, model_id)
    assert source == "builtin"
    assert prices["price_input_per_mtok"] == FLASH[0]
    assert prices["price_cached_per_mtok"] == FLASH[1]
    assert prices["price_output_per_mtok"] == FLASH[2]
    assert meta.get("effective_date") == BUILTIN_DATE
    assert not meta.get("unverified_host_estimate")


@pytest.mark.parametrize("model_id", PRO_IDS)
def test_builtin_pro_ids_price_exactly(no_catalog_cache, model_id):
    prices, source, meta = providers.default_prices_with_meta(DS_URL, model_id)
    assert source == "builtin"
    assert prices["price_input_per_mtok"] == PRO[0]
    assert prices["price_cached_per_mtok"] == PRO[1]
    assert prices["price_output_per_mtok"] == PRO[2]
    assert meta.get("effective_date") == BUILTIN_DATE
    assert not meta.get("unverified_host_estimate")


def test_flash_and_pro_are_distinct_rates():
    flash = providers.default_prices_with_meta(DS_URL, "deepseek-flash")[0]
    pro = providers.default_prices_with_meta(DS_URL, "deepseek-v4-pro")[0]
    assert (flash["price_input_per_mtok"], flash["price_output_per_mtok"]) \
        != (pro["price_input_per_mtok"], pro["price_output_per_mtok"])
    assert FLASH != PRO


@pytest.mark.parametrize("model_id,expected", [
    ("deepseek-v4", V4_ROOT),
    ("deepseek-v4.1", V4_ROOT),
    ("deepseek-chat", V4_ROOT),
    ("deepseek-reasoner", REASONER),
])
def test_bare_roots_and_chat_reasoner_keep_their_own_rows(
        no_catalog_cache, model_id, expected):
    prices, source, _meta = providers.default_prices_with_meta(DS_URL, model_id)
    assert source == "builtin"
    assert (prices["price_input_per_mtok"],
            prices["price_cached_per_mtok"],
            prices["price_output_per_mtok"]) == expected


def test_bare_v4_root_never_swallows_pro_variant(no_catalog_cache):
    # The old greedy substring matcher let `deepseek-v4` consume
    # `deepseek-v4-pro`; the pro row must win for its own id.
    prices, _source, _meta = providers.default_prices_with_meta(
        DS_URL, "deepseek-v4-pro")
    assert prices["price_input_per_mtok"] == PRO[0]
    assert prices["price_output_per_mtok"] == PRO[2]


def test_v41_root_never_swallows_flash_variant(no_catalog_cache):
    # `deepseek-v4.1-flash` must not fall into the `deepseek-v4.1` root row.
    prices, _source, _meta = providers.default_prices_with_meta(
        DS_URL, "deepseek-v4.1-flash")
    assert prices["price_input_per_mtok"] == FLASH[0]
    assert prices["price_cached_per_mtok"] == FLASH[1]
    assert prices["price_output_per_mtok"] == FLASH[2]


@pytest.mark.parametrize("model_id", HOST_ONLY_IDS)
def test_host_only_models_are_tagged_unverified(no_catalog_cache, model_id):
    prices, source, meta = providers.default_prices_with_meta(DS_URL, model_id)
    assert source == "unverified_host_estimate"
    assert meta.get("unverified_host_estimate") is True
    assert meta.get("verified") is False
    assert meta.get("effective_date") == ""
    # The compatibility two-tuple shim keeps the new tag too.
    _prices, shim_source = providers.default_prices_with_source(
        DS_URL, model_id)
    assert shim_source == "unverified_host_estimate"


def test_unknown_variant_suffix_is_never_swallowed(no_catalog_cache):
    # `deepseek-v4-mini`: the bare `deepseek-v4` root must NOT consume a
    # model whose tail carries a distinct variant suffix token.
    _prices, source, _meta = providers.default_prices_with_meta(
        DS_URL, "deepseek-v4-mini")
    assert source == "unverified_host_estimate"


def test_deepseek_preset_lists_flash_and_pro():
    models = providers._PRESET_META["deepseek"]["models"]
    assert "deepseek-flash" in models
    assert "deepseek-v4-pro" in models
    # chat/reasoner stay in the curated list, distinct from the variants.
    assert "deepseek-chat" in models
    assert "deepseek-reasoner" in models


def test_gui_fallback_catalog_lists_flash_and_pro():
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    m = re.search(r"\{ id: 'deepseek'.*?\}", app_js, re.DOTALL)
    assert m, "deepseek entry missing from FALLBACK_PROVIDER_CATALOG"
    entry = m.group(0)
    assert "'deepseek-flash'" in entry
    assert "'deepseek-v4-pro'" in entry
    assert "'deepseek-chat'" in entry
    assert "'deepseek-reasoner'" in entry


# ============================================================== 2. resolver + strict caps
@pytest.mark.parametrize("model_id", HOST_ONLY_IDS)
def test_resolve_rates_host_only_fallback_is_unknown(
        no_catalog_cache, model_id):
    cfg = _hosted_cfg(model_id)
    rates = _rates_in(cfg, model_id, DS_URL)
    assert rates.price_status == billing.PRICE_STATUS_UNKNOWN
    assert rates.input_per_mtok is None
    assert rates.output_per_mtok is None
    assert rates.rate_source == "unverified_host_estimate"


def test_resolve_rates_builtin_flash_is_a_bound_estimate(no_catalog_cache):
    cfg = _hosted_cfg("deepseek-flash")
    rates = _rates_in(cfg, "deepseek-flash", DS_URL)
    assert rates.price_status == billing.PRICE_STATUS_KNOWN
    assert rates.input_per_mtok == FLASH[0]
    assert rates.output_per_mtok == FLASH[2]
    assert rates.cached_per_mtok == FLASH[1]
    assert rates.rate_source == "builtin_estimate"


def test_resolve_rates_explicit_zero_is_bound_not_unknown(no_catalog_cache):
    cfg = _hosted_cfg("deepseek-flash",
                      price_input_per_mtok=0.0, price_output_per_mtok=0.0)
    rates = _rates_in(cfg, "deepseek-flash", DS_URL)
    assert rates.price_status == billing.PRICE_STATUS_EXPLICIT_ZERO
    assert rates.input_per_mtok == 0.0
    assert rates.output_per_mtok == 0.0
    # explicit 0.0 stays explicit; it is never conflated with None/unknown.
    assert rates.rate_source == "profile 'p' (explicit)"


def test_resolve_rates_local_gpu_reads_zero_local(no_catalog_cache):
    cfg = _local_cfg()
    rates = _rates_in(cfg, cfg.model, LOCAL_URL)
    assert rates.billing_mode == billing.BILLING_LOCAL_GPU
    assert rates.input_per_mtok == 0.0
    assert rates.output_per_mtok == 0.0
    assert rates.rate_source == "local_gpu"


def test_resolve_rates_flat_rate_quota_reads_zero(no_catalog_cache):
    cfg = _hosted_cfg("deepseek-flash")
    cfg.billing_mode = "flat_rate_quota"
    rates = _rates_in(cfg, "deepseek-flash", DS_URL)
    assert rates.billing_mode == billing.BILLING_FLAT_RATE_QUOTA
    assert rates.input_per_mtok == 0.0
    assert rates.rate_source == "flat_rate_quota"


def test_strict_cap_refuses_host_only_fallback(no_catalog_cache, tmp_path):
    # Negative control: an unverified per-host guess can never bind under a
    # strict cost cap -- the ledger refuses before any dispatch.
    cfg = _hosted_cfg("deepseek-future-xyz")
    quote = billing.quote_attempt(
        cfg,
        payload={"model": "deepseek-future-xyz",
                 "messages": [{"role": "user", "content": "hi"}],
                 "max_tokens": 128},
        max_tokens=128)
    assert quote.price_status == billing.PRICE_STATUS_UNKNOWN
    assert quote.upper_bound_proven is False
    ledger = billing.create_task_ledger(
        "wp9806a-hostonly", max_cost_usd=5.0, strict=True,
        ledger_path=tmp_path / "hostonly.json")
    with pytest.raises(billing.StrictBudgetRefusal) as exc:
        ledger.reserve(dataclasses.replace(
            quote, quote_id="qt_host", attempt_id="att_host",
            request_id="req_host"))
    assert exc.value.reason_code == "unknown_pricing"
    assert "unknown" in str(exc.value).lower()


def test_strict_cap_refuses_unlisted_variant_suffix(no_catalog_cache, tmp_path):
    # `deepseek-v4-mini` has no exact row: the bare-root price must not be
    # smuggled in as a verified quote.
    cfg = _hosted_cfg("deepseek-v4-mini")
    quote = billing.quote_attempt(
        cfg,
        payload={"model": "deepseek-v4-mini",
                 "messages": [{"role": "user", "content": "hi"}],
                 "max_tokens": 128},
        max_tokens=128)
    ledger = billing.create_task_ledger(
        "wp9806a-mini", max_cost_usd=5.0, strict=True,
        ledger_path=tmp_path / "mini.json")
    with pytest.raises(billing.StrictBudgetRefusal) as exc:
        ledger.reserve(dataclasses.replace(
            quote, quote_id="qt_mini", attempt_id="att_mini",
            request_id="req_mini"))
    assert exc.value.reason_code == "unknown_pricing"


def test_strict_cap_binds_builtin_flash_rate(no_catalog_cache, tmp_path):
    cfg = _hosted_cfg("deepseek-flash")
    quote = billing.quote_attempt(
        cfg,
        payload={"model": "deepseek-flash",
                 "messages": [{"role": "user", "content": "hi"}],
                 "max_tokens": 128},
        max_tokens=128)
    assert quote.price_status == billing.PRICE_STATUS_KNOWN
    assert quote.upper_bound_usd is not None
    assert quote.upper_bound_proven is True
    ledger = billing.create_task_ledger(
        "wp9806a-flash", max_cost_usd=5.0, strict=True,
        ledger_path=tmp_path / "flash.json")
    res_id = ledger.reserve(dataclasses.replace(
        quote, quote_id="qt_flash", attempt_id="att_flash",
        request_id="req_flash"))
    assert res_id.startswith("res_")


def test_strict_cap_binds_explicit_zero(no_catalog_cache, tmp_path):
    # explicit 0.0 is a real rate: strict mode reserves $0, it does not
    # refuse pricing as unknown.
    cfg = _hosted_cfg("deepseek-flash",
                      price_input_per_mtok=0.0, price_output_per_mtok=0.0)
    quote = billing.quote_attempt(
        cfg,
        payload={"model": "deepseek-flash",
                 "messages": [{"role": "user", "content": "hi"}],
                 "max_tokens": 128},
        max_tokens=128)
    assert quote.price_status == billing.PRICE_STATUS_EXPLICIT_ZERO
    ledger = billing.create_task_ledger(
        "wp9806a-zero", max_cost_usd=5.0, strict=True,
        ledger_path=tmp_path / "zero.json")
    res_id = ledger.reserve(dataclasses.replace(
        quote, quote_id="qt_zero", attempt_id="att_zero",
        request_id="req_zero"))
    assert res_id.startswith("res_")


def test_fill_default_prices_never_stamps_host_estimate(no_catalog_cache):
    from pedacito.config.endpoints import fill_default_prices
    cfg = _hosted_cfg("deepseek-future-xyz")
    fill_default_prices(cfg)
    assert cfg.price_input_per_mtok == 0.0
    assert cfg.price_output_per_mtok == 0.0
    assert "provider price table" not in str(cfg.sources.get(
        "price_input_per_mtok", ""))


def test_fill_default_prices_stamps_known_builtin_row(no_catalog_cache):
    from pedacito.config.endpoints import fill_default_prices
    cfg = _hosted_cfg("deepseek-flash")
    fill_default_prices(cfg)
    assert cfg.price_input_per_mtok == FLASH[0]
    assert cfg.price_output_per_mtok == FLASH[2]
    assert str(cfg.sources.get("price_input_per_mtok", "")).startswith(
        "provider price table (api.deepseek.com")


def test_fill_default_prices_skips_unknown_host(no_catalog_cache):
    from pedacito.config.endpoints import fill_default_prices
    cfg = _hosted_cfg("mystery-model", base_url="https://example.invalid/v1")
    fill_default_prices(cfg)
    assert cfg.price_input_per_mtok == 0.0
    assert cfg.price_output_per_mtok == 0.0


def test_fill_default_prices_stamps_reasoning_rate_from_catalog(monkeypatch):
    # Schema follow-up: price_reasoning_per_mtok is a real Config field and
    # the autofill may stamp it when the catalog row carries one.
    from pedacito.config.endpoints import fill_default_prices
    assert hasattr(Config(), "price_reasoning_per_mtok")
    _seed_catalog(monkeypatch, {"deepseek|deepseek-flash": {
        "context_tokens": 131072,
        "price_input_per_mtok": FLASH[0],
        "price_cached_per_mtok": FLASH[1],
        "price_output_per_mtok": FLASH[2],
        "price_reasoning_per_mtok": 3.0,
    }})
    cfg = _hosted_cfg("deepseek-flash")
    fill_default_prices(cfg)
    assert cfg.price_reasoning_per_mtok == 3.0


# ============================================================== 3. catalog lookup
def test_catalog_offline_rows_are_decorated_with_provenance(monkeypatch):
    _seed_catalog(monkeypatch, model_catalog.offline_fallback_index())
    meta = model_catalog.lookup_model_meta(DS_URL, "deepseek-v4-pro")
    assert meta["price_input_per_mtok"] == PRO[0]
    assert meta["price_output_per_mtok"] == PRO[2]
    assert meta["source"] == "offline-fallback"
    assert meta["effective_date"] == model_catalog.OFFLINE_FALLBACK_DATE
    assert meta["provenance"] == "builtin_estimate"


def test_catalog_lookup_never_lets_bare_root_swallow_variant(monkeypatch):
    # Both rows seeded: the pro id resolves to the PRO row, the bare id to the
    # root row -- exact key lookup, never substring.
    _seed_catalog(monkeypatch, {
        "deepseek|deepseek-v4": {"price_input_per_mtok": V4_ROOT[0],
                                 "price_output_per_mtok": V4_ROOT[2]},
        "deepseek|deepseek-v4-pro": {"price_input_per_mtok": PRO[0],
                                     "price_output_per_mtok": PRO[2]},
    })
    pro = model_catalog.lookup_model_meta(DS_URL, "deepseek-v4-pro")
    root = model_catalog.lookup_model_meta(DS_URL, "deepseek-v4")
    assert pro["price_input_per_mtok"] == PRO[0]
    assert root["price_input_per_mtok"] == V4_ROOT[0]


def test_catalog_root_absent_means_no_variant_hit(monkeypatch):
    # Only the `deepseek-v4.1` root row exists: `deepseek-v4.1-flash` must
    # NOT match it (the old greedy matcher would have).
    _seed_catalog(monkeypatch, {
        "deepseek|deepseek-v4.1": {"price_input_per_mtok": V4_ROOT[0],
                                   "price_output_per_mtok": V4_ROOT[2]},
    })
    assert model_catalog.lookup_model_meta(DS_URL, "deepseek-v4.1-flash") == {}
    # and the rate resolver then falls to the built-in FLASH row, not the root.
    cfg = _hosted_cfg("deepseek-v4.1-flash")
    rates = _rates_in(cfg, "deepseek-v4.1-flash", DS_URL)
    assert rates.input_per_mtok == FLASH[0]


def test_catalog_signed_cache_is_signed_catalog_source(monkeypatch):
    _seed_catalog(monkeypatch, {"deepseek|deepseek-flash": {
        "price_input_per_mtok": FLASH[0],
        "price_output_per_mtok": FLASH[2],
    }}, source="signed")
    meta = model_catalog.lookup_model_meta(DS_URL, "deepseek-flash")
    assert meta["source"] == "signed_catalog"
    cfg = _hosted_cfg("deepseek-flash")
    rates = _rates_in(cfg, "deepseek-flash", DS_URL)
    assert rates.rate_source == "signed_catalog"


def test_catalog_live_cache_carries_fetched_date(monkeypatch):
    fetched = time.mktime(time.strptime("2026-12-01", "%Y-%m-%d"))
    _seed_catalog(monkeypatch, {"deepseek|deepseek-flash": {
        "price_input_per_mtok": FLASH[0],
        "price_output_per_mtok": FLASH[2],
    }}, source="models.dev", fetched_at=fetched)
    meta = model_catalog.lookup_model_meta(DS_URL, "deepseek-flash")
    assert meta["source"] == "models.dev"
    assert meta["effective_date"] == time.strftime(
        "%Y-%m-%d", time.gmtime(fetched))
    cfg = _hosted_cfg("deepseek-flash")
    rates = _rates_in(cfg, "deepseek-flash", DS_URL)
    assert rates.rate_source == "models_dev"


def test_catalog_decoration_does_not_mutate_cache_record(monkeypatch):
    record = {"price_input_per_mtok": FLASH[0],
              "price_output_per_mtok": FLASH[2]}
    index = {"deepseek|deepseek-flash": record}
    _seed_catalog(monkeypatch, index, source="models.dev",
                  fetched_at=time.time())
    model_catalog.lookup_model_meta(DS_URL, "deepseek-flash")
    assert "source" not in record
    assert "effective_date" not in record


# ============================================================== 4. profile-rate summary
@pytest.mark.parametrize("scenario", ["host_only", "flash", "explicit_zero",
                                      "local", "flat_rate"])
def test_summary_field_set_and_source_enum(no_catalog_cache, scenario):
    if scenario == "host_only":
        cfg = _hosted_cfg("deepseek-future-xyz")
        summary = billing.resolve_profile_rate_summary(cfg, "p")
    elif scenario == "flash":
        cfg = _hosted_cfg("deepseek-flash")
        summary = billing.resolve_profile_rate_summary(cfg, "p")
    elif scenario == "explicit_zero":
        cfg = _hosted_cfg("deepseek-flash",
                          price_input_per_mtok=0.0,
                          price_output_per_mtok=0.0)
        summary = billing.resolve_profile_rate_summary(cfg, "p")
    elif scenario == "local":
        cfg = _local_cfg()
        summary = billing.resolve_profile_rate_summary(cfg, "")
    else:
        cfg = _hosted_cfg("deepseek-flash")
        cfg.billing_mode = "flat_rate_quota"
        summary = billing.resolve_profile_rate_summary(cfg, "p")
    assert tuple(sorted(summary)) == tuple(sorted(RATE_FIELDS))
    assert summary["rate_source"] in billing.RATE_SOURCE_VALUES


@pytest.mark.parametrize("model_id", HOST_ONLY_IDS)
def test_summary_host_only_is_unknown_with_none_fields(
        no_catalog_cache, model_id):
    cfg = _hosted_cfg(model_id)
    summary = billing.resolve_profile_rate_summary(cfg, "p")
    assert summary["unknown"] is True
    assert summary["verified"] is False
    assert summary["rate_source"] == "unknown"
    assert summary["input_per_mtok"] is None
    assert summary["output_per_mtok"] is None
    assert summary["cached_per_mtok"] is None
    assert summary["cache_write_per_mtok"] is None
    assert summary["reasoning_per_mtok"] is None


def test_summary_builtin_flash_carries_rate_and_date(no_catalog_cache):
    cfg = _hosted_cfg("deepseek-flash")
    summary = billing.resolve_profile_rate_summary(cfg, "p")
    assert summary["input_per_mtok"] == FLASH[0]
    assert summary["output_per_mtok"] == FLASH[2]
    assert summary["cached_per_mtok"] == FLASH[1]
    assert summary["rate_source"] == "builtin_estimate"
    assert summary["effective_date"] == BUILTIN_DATE
    assert summary["verified"] is False
    assert summary["unknown"] is False


def test_summary_explicit_zero_stays_distinct_from_none(no_catalog_cache):
    cfg = _hosted_cfg("deepseek-flash",
                      price_input_per_mtok=0.0, price_output_per_mtok=0.0)
    summary = billing.resolve_profile_rate_summary(cfg, "p")
    assert summary["input_per_mtok"] == 0.0
    assert summary["output_per_mtok"] == 0.0
    assert summary["rate_source"] == "explicit"
    assert summary["verified"] is True
    assert summary["unknown"] is False
    # the unknown path, by contrast, keeps None fields.
    unknown = billing.resolve_profile_rate_summary(
        _hosted_cfg("deepseek-future-xyz"), "p")
    assert unknown["input_per_mtok"] is None
    assert unknown["unknown"] is True


def test_summary_local_gpu_reads_zero_local_semantics(no_catalog_cache):
    cfg = _local_cfg()
    summary = billing.resolve_profile_rate_summary(cfg, "")
    assert summary["billing_mode"] == "local_gpu"
    assert summary["rate_source"] == "explicit"
    assert summary["verified"] is True
    assert summary["unknown"] is False
    assert summary["input_per_mtok"] == 0.0
    assert summary["output_per_mtok"] == 0.0
    assert billing.format_rate_summary(summary).startswith("$0 local")


def test_summary_unknown_profile_is_unknown(no_catalog_cache):
    cfg = _hosted_cfg("deepseek-flash")
    summary = billing.resolve_profile_rate_summary(cfg, "no-such-profile")
    assert summary["unknown"] is True
    assert summary["rate_source"] == "unknown"
    assert summary["input_per_mtok"] is None


def test_summary_does_not_leak_active_profile_prices(no_catalog_cache):
    # The active profile carries explicit 0.15/0.60; a different hosted
    # profile with an unlisted model must resolve to unknown, not inherit
    # the active profile's overrides.
    cfg = _hosted_cfg("deepseek-flash",
                      price_input_per_mtok=FLASH[0],
                      price_output_per_mtok=FLASH[2])
    cfg.profiles["future"] = {"base_url": DS_URL,
                              "model": "deepseek-future-xyz",
                              "tier": "hosted"}
    own = billing.resolve_profile_rate_summary(cfg, "p")
    other = billing.resolve_profile_rate_summary(cfg, "future")
    assert own["rate_source"] == "explicit"
    assert own["input_per_mtok"] == FLASH[0]
    assert other["unknown"] is True
    assert other["input_per_mtok"] is None


def test_summary_provider_source_is_verified(monkeypatch):
    # A live models.dev cache is a verified quote (rate_source models_dev).
    _seed_catalog(monkeypatch, {"deepseek|deepseek-flash": {
        "price_input_per_mtok": FLASH[0],
        "price_output_per_mtok": FLASH[2],
        "price_cached_per_mtok": FLASH[1],
    }}, source="models.dev", fetched_at=time.time())
    cfg = _hosted_cfg("deepseek-flash")
    summary = billing.resolve_profile_rate_summary(cfg, "p")
    assert summary["rate_source"] == "models_dev"
    assert summary["verified"] is True
    assert summary["unknown"] is False


@pytest.mark.parametrize("rates,expected", [
    (None, "Unknown / unverified"),
    ("not-a-dict", "Unknown / unverified"),
    ({"unknown": True, "rate_source": "unknown"}, "Unknown / unverified"),
    ({"rate_source": "explicit", "verified": True, "unknown": False,
      "billing_mode": "local_gpu"}, "$0 local"),
])
def test_format_rate_summary_placeholders(rates, expected):
    text = billing.format_rate_summary(rates)
    assert text.startswith(expected)


def test_format_rate_summary_rates_and_provenance(no_catalog_cache):
    cfg = _hosted_cfg("deepseek-flash")
    text = billing.format_rate_summary(
        billing.resolve_profile_rate_summary(cfg, "p"))
    assert "$0.15 in / $0.60 out per Mtok" in text
    assert "cached $0.003" in text
    assert "builtin_estimate" in text
    assert "effective 2026-12-26" in text
    assert "unverified" in text


def test_format_rate_summary_explicit_zero_reads_dollar_zero(no_catalog_cache):
    cfg = _hosted_cfg("deepseek-flash",
                      price_input_per_mtok=0.0, price_output_per_mtok=0.0)
    text = billing.format_rate_summary(
        billing.resolve_profile_rate_summary(cfg, "p"))
    assert "$0 in / $0 out per Mtok" in text
    assert "explicit" in text
    assert "verified" in text


def test_billing_exports_the_new_api():
    for name in ("RATE_SOURCE_EXPLICIT", "RATE_SOURCE_PROVIDER",
                 "RATE_SOURCE_SIGNED_CATALOG", "RATE_SOURCE_MODELS_DEV",
                 "RATE_SOURCE_BUILTIN_ESTIMATE", "RATE_SOURCE_UNKNOWN",
                 "RATE_SOURCE_VALUES", "resolve_profile_rate_summary",
                 "format_rate_summary", "format_rate_label"):
        assert name in billing.__all__
        assert hasattr(billing, name)
    assert set(billing.RATE_SOURCE_VALUES) == {
        "explicit", "provider", "signed_catalog", "models_dev",
        "builtin_estimate", "unknown"}


def test_format_rate_label_is_localized():
    assert billing.format_rate_label("en") == "rates:"
    assert billing.format_rate_label("es") == "tarifas:"
    # an unusable language still degrades to the EN prefix, never raises.
    assert billing.format_rate_label("qq") == "rates:"


# ============================================================== 5. provider meta + rows
@pytest.mark.parametrize("pricing,expected", [
    ({"prompt": 1.5e-7, "completion": 6e-7},
     {"price_input_per_mtok": 0.15, "price_output_per_mtok": 0.6}),
    ({"input": 1.5e-7, "output": 6e-7},
     {"price_input_per_mtok": 0.15, "price_output_per_mtok": 0.6}),
    ({"prompt": 1.5e-7, "input_cache_read": 3e-8},
     {"price_input_per_mtok": 0.15, "price_cached_per_mtok": 0.03}),
    ({"prompt": 1.5e-7, "cache_read": 3e-8},
     {"price_input_per_mtok": 0.15, "price_cached_per_mtok": 0.03}),
    ({"prompt": 1.5e-7, "cache_read_input": 3e-8},
     {"price_input_per_mtok": 0.15, "price_cached_per_mtok": 0.03}),
    ({"prompt": 1.5e-7, "input_cache_write": 3.75e-6},
     {"price_input_per_mtok": 0.15, "price_cache_write_per_mtok": 3.75}),
    ({"prompt": 1.5e-7, "cache_write": 3.75e-6},
     {"price_input_per_mtok": 0.15, "price_cache_write_per_mtok": 3.75}),
    ({"prompt": 1.5e-7, "cache_creation": 3.75e-6},
     {"price_input_per_mtok": 0.15, "price_cache_write_per_mtok": 3.75}),
    ({"prompt": 1.5e-7, "input_cache_creation": 3.75e-6},
     {"price_input_per_mtok": 0.15, "price_cache_write_per_mtok": 3.75}),
    ({"prompt": 1.5e-7, "output_reasoning": 9e-6},
     {"price_input_per_mtok": 0.15, "price_reasoning_per_mtok": 9.0}),
    ({"prompt": 1.5e-7, "reasoning": 9e-6},
     {"price_input_per_mtok": 0.15, "price_reasoning_per_mtok": 9.0}),
    ({"prompt": 1.5e-7, "reasoning_output": 9e-6},
     {"price_input_per_mtok": 0.15, "price_reasoning_per_mtok": 9.0}),
    ({"prompt": 1.5e-7, "completion_reasoning": 9e-6},
     {"price_input_per_mtok": 0.15, "price_reasoning_per_mtok": 9.0}),
    # explicit zeros are real quotes and survive the extraction.
    ({"prompt": 0.0, "completion": 0.0},
     {"price_input_per_mtok": 0.0, "price_output_per_mtok": 0.0}),
    # negatives are refused, not clamped into a price.
    ({"prompt": -1.5e-7}, {}),
])
def test_extract_provider_model_meta_pricing_aliases(pricing, expected):
    from pedacito.gui import settings_api
    meta = settings_api._extract_provider_model_meta(
        {"id": "some-model", "pricing": pricing})
    for key, val in expected.items():
        assert meta.get(key) == val, key
    if not expected:
        assert not any(k.startswith("price_") for k in meta)


def test_extract_provider_model_meta_direct_per_mtok_fields():
    from pedacito.gui import settings_api
    meta = settings_api._extract_provider_model_meta({
        "id": "some-model",
        "price_input_per_mtok": 0.25,
        "price_reasoning_per_mtok": 0.0,
    })
    assert meta["price_input_per_mtok"] == 0.25
    # explicit 0.0 direct fields are preserved, not dropped as falsy.
    assert meta["price_reasoning_per_mtok"] == 0.0
    neg = settings_api._extract_provider_model_meta({
        "id": "m", "price_input_per_mtok": -5.0})
    assert "price_input_per_mtok" not in neg


def _rows_for(items, base_url=DS_URL):
    from pedacito.gui import settings_api
    return settings_api._provider_rows(items, base_url, set(), set())


def test_provider_rows_mark_tier1_provider_prices_verified(no_catalog_cache):
    rows = _rows_for([{
        "id": "deepseek-flash",
        "pricing": {"prompt": 1.5e-7, "completion": 6e-7,
                    "input_cache_read": 3e-8,
                    "input_cache_write": 3.75e-6,
                    "output_reasoning": 9e-6},
    }])
    assert len(rows) == 1
    row = rows[0]
    assert row["rate_source"] == "provider"
    assert row["meta_source"] == "provider"
    assert row["verified"] is True
    assert row["unknown"] is False
    assert row["unverified_host_estimate"] is False
    assert row["price_input_per_mtok"] == 0.15
    assert row["price_cached_per_mtok"] == 0.03
    assert row["price_cache_write_per_mtok"] == 3.75
    assert row["price_reasoning_per_mtok"] == 9.0


def test_provider_rows_builtin_chat_is_an_unverified_estimate(
        no_catalog_cache):
    rows = _rows_for(["deepseek-chat"])
    row = rows[0]
    assert row["rate_source"] == "builtin_estimate"
    assert row["meta_source"] == "builtin"
    assert row["verified"] is False
    assert row["unknown"] is False
    assert row["price_input_per_mtok"] == V4_ROOT[0]
    assert row["effective_date"] == BUILTIN_DATE


def test_provider_rows_unknown_model_is_unverified_host(no_catalog_cache):
    rows = _rows_for([{"id": "deepseek-future-xyz"}])
    row = rows[0]
    assert row["unverified_host_estimate"] is True
    assert row["source_marker"] == "unverified_host_estimate"
    assert row["rate_source"] == "unknown"
    assert row["verified"] is False
    assert row["unknown"] is True
    assert row["price_input_per_mtok"] is None
    assert row["price_output_per_mtok"] is None


def test_provider_rows_catalog_sources_map_to_provenance(monkeypatch):
    _seed_catalog(monkeypatch, {"deepseek|deepseek-flash": {
        "price_input_per_mtok": FLASH[0],
        "price_output_per_mtok": FLASH[2],
    }}, source="models.dev", fetched_at=time.time())
    row = _rows_for(["deepseek-flash"])[0]
    assert row["rate_source"] == "models_dev"
    assert row["verified"] is True
    assert row["unknown"] is False

    _seed_catalog(monkeypatch, {"deepseek|deepseek-flash": {
        "price_input_per_mtok": FLASH[0],
        "price_output_per_mtok": FLASH[2],
    }}, source="signed")
    row = _rows_for(["deepseek-flash"])[0]
    assert row["rate_source"] == "signed_catalog"
    assert row["verified"] is True


def test_provider_rows_offline_catalog_reads_builtin_estimate(monkeypatch):
    _seed_catalog(monkeypatch, model_catalog.offline_fallback_index())
    row = _rows_for(["deepseek-v4-pro"])[0]
    assert row["rate_source"] == "builtin_estimate"
    assert row["meta_source"] == "catalog"
    assert row["verified"] is False
    assert row["unknown"] is False
    assert row["effective_date"] == BUILTIN_DATE
    assert row["price_input_per_mtok"] == PRO[0]


@pytest.mark.parametrize("sel,should_persist", [
    # verified Tier-1 provider row -> persisted
    ({"rate_source": "provider", "meta_source": "provider",
      "price_input_per_mtok": 0.15, "price_output_per_mtok": 0.6}, True),
    # numeric fields without any source marker -> explicit provider quote
    ({"price_input_per_mtok": 0.15, "price_output_per_mtok": 0.6}, True),
    ({"price_verified": True, "price_input_per_mtok": 0.15,
      "price_output_per_mtok": 0.6}, True),
    # catalog / built-in / unknown / unverified markers -> never persisted
    ({"rate_source": "models_dev", "price_input_per_mtok": 0.15,
      "price_output_per_mtok": 0.6}, False),
    ({"rate_source": "signed_catalog", "price_input_per_mtok": 0.15,
      "price_output_per_mtok": 0.6}, False),
    ({"rate_source": "builtin_estimate", "price_input_per_mtok": 0.15,
      "price_output_per_mtok": 0.6}, False),
    ({"rate_source": "unknown", "price_input_per_mtok": 0.15,
      "price_output_per_mtok": 0.6}, False),
    ({"meta_source": "catalog", "price_input_per_mtok": 0.15,
      "price_output_per_mtok": 0.6}, False),
    ({"meta_source": "builtin", "price_input_per_mtok": 0.15,
      "price_output_per_mtok": 0.6}, False),
    ({"unverified_host_estimate": True, "price_input_per_mtok": 0.27,
      "price_output_per_mtok": 1.1}, False),
    ({"unknown": True, "price_input_per_mtok": 0.27,
      "price_output_per_mtok": 1.1}, False),
    # a cache-write-only quote without input/output is not a rate pair
    ({"rate_source": "provider", "price_cache_write_per_mtok": 3.75}, False),
])
def test_verified_provider_import_prices_gate(sel, should_persist):
    from pedacito.gui import settings_api
    out = settings_api._verified_provider_import_prices(sel)
    assert bool(out) is should_persist


def test_verified_provider_import_prices_drops_bad_numbers():
    from pedacito.gui import settings_api
    out = settings_api._verified_provider_import_prices({
        "rate_source": "provider",
        "price_input_per_mtok": 0.15,
        "price_output_per_mtok": -1.0,          # negative: dropped
        "price_cached_per_mtok": float("nan"),  # NaN: dropped
        "price_cache_write_per_mtok": 0.003,
    })
    assert out == {"price_input_per_mtok": 0.15,
                   "price_cache_write_per_mtok": 0.003}
    # no input/output pair at all -> nothing persists
    assert settings_api._verified_provider_import_prices(
        {"rate_source": "provider", "price_cached_per_mtok": 0.003}) == {}
    assert settings_api._verified_provider_import_prices("nope") == {}


def test_import_persists_only_verified_provider_prices(import_api):
    settings_api, path = import_api
    body = {"preset_id": "deepseek", "base_url": DS_URL,
            "api_key": "sk-deepseek-test",
            "models": [
                {"model": "deepseek-flash", "profile_name": "ds_flash",
                 "rate_source": "provider", "price_verified": True,
                 "price_input_per_mtok": 0.15,
                 "price_output_per_mtok": 0.6,
                 "price_cached_per_mtok": 0.003},
                {"model": "deepseek-future-xyz", "profile_name": "ds_future"},
                {"model": "deepseek-chat", "profile_name": "ds_chat",
                 "rate_source": "models_dev", "meta_source": "catalog",
                 "price_input_per_mtok": 0.27,
                 "price_output_per_mtok": 1.1},
            ]}
    out = settings_api.import_hosted_models(body)
    assert sorted(out["imported"]) == ["ds_chat", "ds_flash", "ds_future"]
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    flash = data["profiles"]["ds_flash"]
    assert flash["price_input_per_mtok"] == 0.15
    assert flash["price_output_per_mtok"] == 0.6
    assert flash["price_cached_per_mtok"] == 0.003
    # the unverified host-only model and the catalog-marked row never freeze
    # estimates as user overrides.
    future = data["profiles"]["ds_future"]
    assert not any(k.startswith("price_") for k in future)
    chat = data["profiles"]["ds_chat"]
    assert not any(k.startswith("price_") for k in chat)


# ============================================================== 6. exposed surfaces
def test_settings_payload_exposes_profile_rates(gui_api, no_catalog_cache):
    cfg = _hosted_cfg("deepseek-flash",
                      price_input_per_mtok=0.0, price_output_per_mtok=0.0)
    cfg.profiles["future"] = {"base_url": DS_URL,
                              "model": "deepseek-future-xyz",
                              "tier": "hosted"}
    api = gui_api(cfg)
    out = api.payload()
    rates = out["profile_rates"]
    assert set(rates) >= {"p", "future"}
    assert rates["p"]["rate_source"] == "explicit"
    assert rates["p"]["input_per_mtok"] == 0.0
    assert rates["p"]["unknown"] is False
    assert rates["future"]["unknown"] is True
    assert rates["future"]["input_per_mtok"] is None
    # file info carries the same map for the GUI editor.
    assert out["user"]["profile_rates"]["p"]["rate_source"] == "explicit"


def test_list_profiles_exposes_profile_rates(no_catalog_cache):
    from pedacito import profiles
    cfg = _hosted_cfg("deepseek-flash")
    cfg.profiles["future"] = {"base_url": DS_URL,
                              "model": "deepseek-future-xyz",
                              "tier": "hosted"}
    recs = {rec["name"]: rec for rec in profiles.list_profiles(cfg)}
    assert set(recs) >= {"p", "future"}
    assert recs["p"]["profile_rates"]["rate_source"] == "builtin_estimate"
    assert recs["p"]["profile_rates"]["input_per_mtok"] == FLASH[0]
    assert recs["future"]["profile_rates"]["unknown"] is True


def test_build_report_exposes_profile_rates(no_catalog_cache):
    from pedacito import profiler
    cfg = _hosted_cfg("deepseek-flash")
    report = profiler.build_report(cfg, fetch_metadata=False)
    rates = report["profile_rates"]
    assert rates["rate_source"] == "builtin_estimate"
    assert rates["input_per_mtok"] == FLASH[0]
    text = profiler.format_profile_report(report)
    assert "rates: $0.15 in / $0.60 out per Mtok, cached $0.003" in text


def test_build_report_unknown_rates_read_explicitly(no_catalog_cache):
    from pedacito import profiler
    cfg = _hosted_cfg("deepseek-future-xyz", profile="future",
                      )
    cfg.profiles["future"] = {"base_url": DS_URL,
                              "model": "deepseek-future-xyz",
                              "tier": "hosted"}
    report = profiler.build_report(cfg, fetch_metadata=False)
    assert report["profile_rates"]["unknown"] is True
    text = profiler.format_profile_report(report)
    assert "rates: Unknown / unverified" in text


def _card(model="deepseek-v4-pro", **extra):
    card = {"model": model, "ts": time.time(), "url": DS_URL,
            "measured": {"overall": 8.0},
            "choices": {"temperature": 0.2}}
    card.update(extra)
    return card


def test_modelcard_render_uses_passed_profile_rates(no_catalog_cache):
    from pedacito import modelcard
    rates = {"input_per_mtok": FLASH[0], "output_per_mtok": FLASH[2],
             "cached_per_mtok": FLASH[1], "cache_write_per_mtok": None,
             "reasoning_per_mtok": None, "billing_mode": "metered_api",
             "rate_source": "builtin_estimate", "effective_date": BUILTIN_DATE,
             "verified": False, "unknown": False}
    text = modelcard.render(_card("deepseek-flash"), profile_rates=rates)
    assert "rates: $0.15 in / $0.60 out per Mtok, cached $0.003" in text


def test_modelcard_render_resolves_rates_from_card(no_catalog_cache):
    from pedacito import modelcard
    # no cfg, no profile_rates: the card's hosted model resolves through the
    # built-in table with provenance.
    text = modelcard.render(_card("deepseek-v4-pro"))
    assert "rates: $0.66 in / $1.98 out per Mtok, cached $0.022" in text
    assert "builtin_estimate" in text
    assert "unverified" in text
    # an unknown hosted model reads the explicit placeholder.
    text = modelcard.render(_card("deepseek-future-xyz"))
    assert "rates: Unknown / unverified" in text


def test_modelcard_render_card_explicit_prices_win(no_catalog_cache):
    from pedacito import modelcard
    text = modelcard.render(_card(
        "deepseek-flash",
        price_input_per_mtok=0.15, price_output_per_mtok=0.6,
        price_cached_per_mtok=0.003))
    assert "rates: $0.15 in / $0.60 out per Mtok, cached $0.003" in text
    assert "explicit" in text


def test_modelcard_render_uses_cfg_when_model_matches(no_catalog_cache):
    from pedacito import modelcard
    cfg = _hosted_cfg("deepseek-flash",
                      price_input_per_mtok=FLASH[0],
                      price_output_per_mtok=FLASH[2])
    text = modelcard.render(_card("deepseek-flash"), cfg=cfg)
    assert "rates: $0.15 in / $0.60 out per Mtok" in text
    assert "explicit" in text


def test_modelcard_render_backward_compatible_single_arg():
    from pedacito import modelcard
    text = modelcard.render({"model": "legacy-model", "ts": time.time()})
    assert isinstance(text, str)
    assert "model card for legacy-model" in text


CLI_CONFIG = '''\
default_profile = "flash"

[profiles.flash]
base_url = "https://api.deepseek.com/v1"
model = "deepseek-flash"
tier = "hosted"

[profiles.future]
base_url = "https://api.deepseek.com/v1"
model = "deepseek-future-xyz"
tier = "hosted"
'''


def _cli_config(tmp_path) -> Path:
    path = tmp_path / "cli.toml"
    path.write_text(CLI_CONFIG, encoding="utf-8")
    return path


def test_cli_models_show_renders_rates_and_unknown(no_catalog_cache, tmp_path,
                                                   capsys):
    from pedacito import cli
    cfg_path = _cli_config(tmp_path)
    rc = cli.main(["models", "show", "--config", str(cfg_path), "--offline"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "rates: $0.15 in / $0.60 out per Mtok, cached $0.003" in out
    # the per-profile section lists every profile with its own rate line.
    assert "Profiles" in out
    assert out.count("rates: ") >= 3  # active report + flash + future
    assert "rates: Unknown / unverified" in out


def test_cli_models_list_is_show_with_rates(no_catalog_cache, tmp_path,
                                            capsys):
    from pedacito import cli
    cfg_path = _cli_config(tmp_path)
    rc = cli.main(["models", "list", "--config", str(cfg_path), "--offline"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "rates: $0.15 in / $0.60 out per Mtok" in out


def test_cli_models_show_json_carries_profile_rates(no_catalog_cache, tmp_path,
                                                    capsys):
    from pedacito import cli
    cfg_path = _cli_config(tmp_path)
    rc = cli.main(["models", "show", "--config", str(cfg_path),
                   "--offline", "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    report = json.loads(out)
    rates = report["profile_rates"]
    assert tuple(sorted(rates)) == tuple(sorted(RATE_FIELDS))
    assert rates["rate_source"] == "builtin_estimate"
    assert rates["input_per_mtok"] == FLASH[0]
    assert rates["effective_date"] == BUILTIN_DATE


def test_cli_profile_show_json_carries_profile_rates(no_catalog_cache,
                                                     tmp_path, capsys):
    from pedacito import cli
    cfg_path = _cli_config(tmp_path)
    rc = cli.main(["profile", "--show", "--config", str(cfg_path), "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    report = json.loads(out)
    assert report["profile_rates"]["rate_source"] == "builtin_estimate"
    assert report["profile_rates"]["input_per_mtok"] == FLASH[0]


def test_cli_cmd_models_wires_the_resolver():
    src = (ROOT / "pedacito" / "cli" / "cmd_models.py").read_text(
        encoding="utf-8")
    assert "resolve_profile_rate_summary(cfg, name)" in src
    assert "billing.format_rate_summary(rates)" in src
    assert "billing.format_rate_label()" in src
    # the failure path still renders the explicit unknown placeholder.
    assert "billing.format_rate_summary(None)" in src


# ============================================================== 7. TUI surfaces
def _tui_rates(lang: str = "en"):
    tr = lambda key, **kw: i18n.t(key, lang=lang, **kw)  # noqa: E731
    return tr


def test_tui_fmt_rate_zero_is_dollar_zero_not_dash():
    from pedacito.tui import commands
    assert commands._fmt_rate(0) == "$0"
    assert commands._fmt_rate(0.0) == "$0"
    assert commands._fmt_rate(None) == "\u2014"
    assert commands._fmt_rate("") == "\u2014"
    assert commands._rate_num(True) is None  # bools are never rates
    assert commands._rate_num("0.5") is None
    assert commands._fmt_rate(1.98) == "$1.98"
    assert commands._fmt_rate(0.15).startswith("$0.15")
    assert commands._fmt_rate(0.003).startswith("$0.003")


@pytest.mark.parametrize("rates,local,expected_kind", [
    ({"rate_source": "explicit", "billing_mode": "metered_api",
      "input_per_mtok": 0.15, "output_per_mtok": 0.6,
      "cached_per_mtok": 0.003, "unknown": False}, False, "pill"),
    ({"rate_source": "unknown", "unknown": True}, False, "unknown"),
    ({"rate_source": "unverified_host_estimate"}, False, "unknown"),
    ({"rate_source": "explicit", "billing_mode": "local_gpu",
      "input_per_mtok": 0.0, "output_per_mtok": 0.0,
      "unknown": False}, False, "local"),
    ({"rate_source": "explicit", "billing_mode": "metered_api",
      "input_per_mtok": 0.0, "output_per_mtok": 0.0,
      "unknown": False}, False, "zero_pill"),
    (None, True, "local"),
    (None, False, "unknown_rate"),
])
def test_tui_rates_summary_text(rates, local, expected_kind):
    from pedacito.tui import commands
    tr = _tui_rates()
    text = commands._rates_summary_text(rates, local, tr)
    if expected_kind == "pill":
        assert "$0.15" in text and "0.6" in text and "cached" in text
    elif expected_kind == "unknown":
        assert text == tr("settings.rates.unknown")
    elif expected_kind == "local":
        assert text == "$0 local"
    elif expected_kind == "zero_pill":
        assert "$0" in text and "Unknown" not in text
    else:
        assert text == tr("settings.rates.unknown_rate")


def test_tui_rates_summary_from_live_resolver(no_catalog_cache):
    from pedacito.tui import commands
    tr = _tui_rates()
    flash = billing.resolve_profile_rate_summary(
        _hosted_cfg("deepseek-flash"), "p")
    future = billing.resolve_profile_rate_summary(
        _hosted_cfg("deepseek-future-xyz"), "p")
    local = billing.resolve_profile_rate_summary(_local_cfg(), "")
    assert "$0.15" in commands._rates_summary_text(flash, False, tr)
    assert commands._rates_summary_text(future, False, tr) == \
        tr("settings.rates.unknown")
    assert commands._rates_summary_text(local, True, tr) == "$0 local"


def test_tui_rates_provenance_text():
    from pedacito.tui import commands
    tr = _tui_rates()
    text = commands._rates_provenance_text({
        "rate_source": "builtin_estimate", "effective_date": BUILTIN_DATE,
        "verified": False, "billing_mode": "metered_api"}, tr)
    assert tr("settings.rates.src.builtin_estimate") in text
    assert BUILTIN_DATE in text
    assert tr("settings.rates.unverified") in text
    unknown = commands._rates_provenance_text(
        {"rate_source": "unknown", "unknown": True}, tr)
    assert tr("settings.rates.src.unknown") in unknown
    assert tr("settings.rates.effective_unknown") in unknown
    local = commands._rates_provenance_text(
        {"rate_source": "local_gpu"}, tr)
    assert local == "$0 local"


def test_tui_rates_verified_flag():
    from pedacito.tui import commands
    assert commands._rates_verified({"verified": True}) is True
    assert commands._rates_verified({"verified": False}) is False
    assert commands._rates_verified({"price_status": "known"}) is True
    assert commands._rates_verified({"price_status": "unknown"}) is False
    assert commands._rates_verified({}) is False


def _fake_tui(cfg: Config, lang: str = "en"):
    """A CommandsMixin instance carrying only the state the rates lines read."""
    from pedacito.tui import commands
    tui = commands.CommandsMixin()
    tui.cfg = cfg
    tui.lang = lang
    return tui


def test_tui_profile_rates_line_and_block(no_catalog_cache):
    tr = _tui_rates()
    tui = _fake_tui(_hosted_cfg("deepseek-flash"))
    flash = billing.resolve_profile_rate_summary(
        _hosted_cfg("deepseek-flash"), "p")
    line = tui._profile_rates_line(flash, hosted=True, tier="hosted")
    assert line.startswith("rates: ")
    assert "$0.15" in line
    assert tr("settings.rates.src.builtin_estimate") in line
    local_line = tui._profile_rates_line(None, hosted=False, tier="local")
    assert "$0 local" in local_line
    block = tui._profile_rates_block(flash)
    assert tr("tui.profile.rates_title") in block
    assert "$0.15" in block
    assert tr("tui.profile.rates_hint") in block


def test_tui_source_wires_profiles_and_profile_show():
    src = (ROOT / "pedacito" / "tui" / "commands.py").read_text(
        encoding="utf-8")
    # /profiles rows read the resolver output and render the rates line.
    assert 'p.get("profile_rates")' in src
    assert "self._profile_rates_line(" in src
    # /profile show appends the Pricing & Rates block on both the heavy and
    # the synchronous path.
    assert src.count("self._profile_rates_block(rates)") >= 2
    assert "def _profile_rates_line(" in src
    assert "def _profile_rates_block(" in src
    # the local-GPU pill keys on billing_mode == "local_gpu" (4B follow-up).
    assert 'mode == "local_gpu"' in src


# ============================================================== 8. GUI JS surfaces
def _read(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8")


def test_gui_rate_helpers_are_exported():
    js = _read("views/settings_providers.js")
    for name in ("isRateNum", "rateSummary", "hostedRateSummary",
                 "verifiedImportPrices", "fmtRate", "rateSourceLabel",
                 "rateProvenanceTitle"):
        assert f"function {name}(" in js or f"const {name} " in js, name
    export_block = js[js.index("export {"):]
    for name in ("isRateNum", "rateSummary", "hostedRateSummary",
                 "verifiedImportPrices", "fmtRate", "rateSourceLabel",
                 "rateProvenanceTitle"):
        assert name in export_block, name


def test_gui_rate_number_guards_reject_non_numbers():
    js = _read("views/settings_providers.js")
    # null/undefined/''/boolean never read as a rate; explicit 0 is a rate.
    assert "v === null || v === undefined || v === '' || typeof v === 'boolean'" \
        in js
    assert "if (n === 0) return '$0';" in js


def test_gui_rate_summary_local_gpu_and_unknown_branches():
    js = _read("views/settings_providers.js")
    # local GPU keyed on billing_mode == "local_gpu" (4B follow-up contract).
    assert "mode === 'local_gpu' || source === 'local_gpu'" in js
    assert "source === 'unverified_host_estimate'" in js
    # unknown rates render the explicit placeholder, never $0.
    assert "unknownText" in js and "localText" in js


def test_gui_verified_import_prices_requires_provider_marker():
    js = _read("views/settings_providers.js")
    # Slice 4D P1 contract: only rate_source === "provider" AND verified
    # === true qualify; meta_source alone (rows whose pricing fell back to
    # the built-in estimate) must never qualify.
    assert "function hostedVerifiedProvider(m)" in js
    assert "String(m.rate_source || '').trim() === 'provider'" in js
    assert "m.verified === true" in js
    assert "m.unverified_host_estimate === true || m.unknown === true" in js
    assert "if (!hostedVerifiedProvider(m)) return null;" in js
    # all five price fields travel when verified (backend re-gates them).
    assert "'price_reasoning_per_mtok'" in js


def test_gui_hc_import_forwards_only_verified_prices():
    settings_js = _read("settings.js")
    providers_js = _read("views/settings_providers.js")
    # hcImport stamps each picked row through hcImportStamp (the strict 4D
    # contract lives inside verifiedImportPrices) and validates via
    # hcImportList; both helpers travel from the shared view module.
    imp = settings_js[settings_js.index("function hcImport()"):
                      settings_js.index("function hcRenderRows()")]
    assert "hcImportStamp(" in imp
    assert "hcImportList(" in imp
    assert "hcImportList, hcImportStamp" in settings_js
    stamp = providers_js[providers_js.index("function hcImportStamp(item, m)"):
                         providers_js.index("function hcImportList(list)")]
    assert "verifiedImportPrices(m)" in stamp
    assert "rate_source: 'provider'" in stamp
    assert "price_verified: true" in stamp


def test_gui_pricing_rates_section_wired_into_profile_form():
    settings_js = _read("settings.js")
    providers_js = _read("views/settings_providers.js")
    # The Pricing & Rates group lives in the shared view module and is
    # rendered at the top of the profile form with the editor context.
    assert "function pricingRatesSection(ctx, name, body)" in providers_js
    assert "pricingRatesSection({" in settings_js
    assert "which: X.which }, name, body)" in settings_js
    # the five editable override keys incl. reasoning: PRICE_KEYS derives
    # the price_* names from the shared PRICE_FIELDS spec.
    fields = providers_js[providers_js.index("const PRICE_FIELDS"):
                          providers_js.index("const PRICE_KEYS")]
    for field in ("input_per_mtok", "output_per_mtok", "cached_per_mtok",
                  "cache_write_per_mtok", "reasoning_per_mtok"):
        assert f"'{field}'" in fields
    assert "return 'price_' + f[0]" in providers_js
    # Reset to catalog removes the overrides again.
    assert "removes: PRICE_KEYS.slice()" in providers_js
    # body price_* overrides read as explicit + verified.
    body_fn = providers_js[providers_js.index("function ratesFromBody"):
                           providers_js.index("function profileBody")]
    assert "out.rate_source = 'explicit'" in body_fn
    assert "out.verified = true" in body_fn
    # profileForm keeps price_* keys out of the generic extras list.
    assert "PRICE_KEYS.indexOf(k) < 0" in settings_js
    assert "PRICE_KEYS" in settings_js  # imported from the shared module


def test_gui_rate_pill_on_discovery_and_profile_rows():
    js = _read("settings.js") + "\n" + _read("views/settings_essential.js")
    assert js.count("ratePill(n)") >= 2
    discovery = js[js.index("function discoveryTab()"):]
    assert "ratePill(n)" in discovery
    # the pill CSS classes exist (unknown warning / local success).
    css = (STATIC / "styles" / "components.css").read_text(encoding="utf-8")
    assert ".rate-pill" in css
    assert ".rate-pill.unknown" in css
    assert ".rate-pill.local" in css


def test_gui_get_profile_rates_reads_payload_map():
    js = _read("views/settings_providers.js")
    fn = js[js.index("function getProfileRates"):
            js.index("function ratePillCtx")]
    assert "d.profile_rates" in fn
    assert "cal.profile_rates" in fn
    assert "body.profile_rates" in fn
    assert "ratesFromBody(body)" in fn


# ============================================================== 9. locales
def test_wp9806a_keys_present_in_all_seven_locales():
    for code in SEVEN:
        catalog = _catalog(code)
        missing = sorted(set(WP9806A_KEYS) - set(catalog))
        assert not missing, f"{code}.json is missing WP-9806A keys: {missing}"


def test_seven_locale_key_set_and_placeholder_parity():
    # Same convention as tests/test_i18n_and_docs_integrity.py and the
    # WP-9801 surface tests: every UI locale ships the exact EN key set and
    # the same per-key placeholders.
    en = _catalog("en")
    for code in SEVEN[1:]:
        other = _catalog(code)
        missing = sorted(set(en) - set(other))
        extra = sorted(set(other) - set(en))
        assert not missing, f"{code}.json is missing keys: {missing}"
        assert not extra, f"{code}.json has keys absent from en.json: {extra}"
        assert len(other) == len(en), code
        for key in sorted(set(en) & set(other)):
            en_names = set(PLACEHOLDER_RE.findall(en[key]))
            other_names = set(PLACEHOLDER_RE.findall(other[key]))
            assert en_names == other_names, \
                f"{code}.json placeholder mismatch for {key!r}"


def test_en_rate_strings_match_the_plan():
    en = _catalog("en")
    assert en["settings.rates.pill.in_out"] == "{inp} / {out} /Mtok"
    assert en["settings.rates.local"] == "$0 local"
    assert en["settings.rates.unknown"] == "Unknown / unverified"
    assert en["settings.rates.title"] == "Pricing & Rates"
    assert en["settings.rates.reset"] == "Reset to catalog"
    assert "{val}" in en["settings.rates.pill.cached"]
    assert "{date}" in en["settings.rates.effective"]
    assert "{mode}" in en["settings.rates.billing_mode"]
    assert "{value}" in en["settings.rates.invalid"]
    assert "{rates}" in en["tui.rates.line"]
    assert "{source}" in en["tui.rates.line"]


def test_es_rate_strings_are_localized():
    en = _catalog("en")
    es = _catalog("es")
    assert es["settings.rates.title"] != en["settings.rates.title"]
    assert "recios" in es["settings.rates.title"]  # Precios y tarifas
    assert es["settings.rates.unknown"] != en["settings.rates.unknown"]
    assert "sin verificar" in es["settings.rates.unknown"]
    assert es["settings.rates.reset"] != en["settings.rates.reset"]
    # the $0 local pill is a fixed technical string in both languages.
    assert es["settings.rates.local"] == "$0 local"
    assert es["tui.rates.line"] != en["tui.rates.line"]


def test_rate_source_locale_keys_cover_the_enum():
    en = _catalog("en")
    for value in list(billing.RATE_SOURCE_VALUES) + ["flat_rate_quota"]:
        key = f"settings.rates.src.{value}"
        assert key in en, key
        for code in SEVEN[1:]:
            assert key in _catalog(code), f"{code}.json missing {key}"


def test_js_and_tui_literal_rate_keys_exist_in_en():
    # Every literal i18n key the GUI/TUI rate code references must exist in
    # the EN catalog (dynamic 'settings.rates.src.' + src concatenations end
    # in '.' and are skipped; the enum coverage test above pins those).
    en = _catalog("en")
    key_re = re.compile(
        r"""t\(\s*['"]((?:settings\.rates|settings\.hosted\.price|"""
        r"""tui\.rates|tui\.profile\.rates)[A-Za-z0-9_.]*)['"]""")
    sources = [_read("views/settings_providers.js"), _read("settings.js"),
               (ROOT / "pedacito" / "tui" / "commands.py").read_text(
                   encoding="utf-8")]
    seen = 0
    for src in sources:
        for key in key_re.findall(src):
            if key.endswith("."):
                continue  # dynamic concatenation prefix
            seen += 1
            assert key in en, f"locale key {key!r} referenced but missing"
    assert seen >= 30, f"only {seen} literal rate keys found -- check regex"


# ============================================================== 10. follow-up regressions
# (language isolation + the Slice 4D/repair-round fixes: loopback hosted
# tiers, Tier-2 explicit zeros, nested cache_creation dicts, and the
# modelcard.render unknown fallback.)

def test_format_rate_summary_follows_current_lang_and_restores(no_catalog_cache):
    # The autouse fixture pins English; a test that flips the global to ES
    # must hand it back (the fixture restores the pre-test language too).
    rates = billing.resolve_profile_rate_summary(
        _hosted_cfg("deepseek-flash"), "p")
    en_text = billing.format_rate_summary(rates)
    assert "$0.15 in / $0.60 out per Mtok" in en_text
    i18n.set_current_lang("es")
    try:
        es_text = billing.format_rate_summary(rates)
        assert es_text != en_text
        assert "$0.15" in es_text
        assert billing.format_rate_summary(None) == \
            "Desconocido / sin verificar"
        assert billing.format_rate_label() == "tarifas:"
    finally:
        i18n.set_current_lang("en")
    assert billing.format_rate_summary(rates) == en_text
    assert i18n.get_current_lang() == "en"


def test_format_rate_summary_explicit_lang_parameter_beats_global(
        no_catalog_cache):
    # An explicit `lang=` wins over the process-global without mutating it.
    assert billing.format_rate_summary(None, lang="es") == \
        "Desconocido / sin verificar"
    assert billing.format_rate_summary(None, lang="en") == \
        "Unknown / unverified"
    assert i18n.get_current_lang() == "en"


LOOPBACK_CONFIG = '''\
default_profile = "flash"

[profiles.flash]
base_url = "http://127.0.0.1:11434/v1"
model = "deepseek-flash"
tier = "hosted"

[profiles.pro]
base_url = "http://127.0.0.1:11434/v1"
model = "deepseek-v4-pro"
tier = "hosted"

[profiles.future]
base_url = "http://127.0.0.1:11434/v1"
model = "deepseek-future-xyz"
tier = "hosted"

[profiles.localgpu]
base_url = "http://127.0.0.1:11434/v1"
model = "llama3"
'''


def test_loopback_hosted_profiles_metered_local_stays_local(
        no_catalog_cache, tmp_path):
    # A loopback endpoint explicitly marked tier="hosted" (local forward
    # proxy / hosted test server) resolves metered per-model rates -- flash
    # and pro stay distinct -- an unlisted model stays unknown/None, and a
    # genuinely local profile (no hosted tier) keeps $0 local_gpu semantics.
    from pedacito.config.loader import load as _load_config
    cfg_path = tmp_path / "loopback.toml"
    cfg_path.write_text(LOOPBACK_CONFIG, encoding="utf-8")
    cfg = _load_config(root=tmp_path, explicit=cfg_path,
                       require_hardware=False, warn_budgets=False)
    flash = billing.resolve_profile_rate_summary(cfg, "flash")
    pro = billing.resolve_profile_rate_summary(cfg, "pro")
    future = billing.resolve_profile_rate_summary(cfg, "future")
    local = billing.resolve_profile_rate_summary(cfg, "localgpu")
    assert flash["billing_mode"] == "metered_api"
    assert pro["billing_mode"] == "metered_api"
    assert flash["rate_source"] == "builtin_estimate"
    assert flash["input_per_mtok"] == FLASH[0]
    assert flash["output_per_mtok"] == FLASH[2]
    assert pro["input_per_mtok"] == PRO[0]
    assert pro["output_per_mtok"] == PRO[2]
    assert (flash["input_per_mtok"], flash["output_per_mtok"]) != \
        (pro["input_per_mtok"], pro["output_per_mtok"])
    assert future["unknown"] is True
    assert future["input_per_mtok"] is None
    assert future["output_per_mtok"] is None
    assert local["billing_mode"] == "local_gpu"
    assert local["rate_source"] == "explicit"
    assert local["input_per_mtok"] == 0.0
    assert local["unknown"] is False
    assert billing.format_rate_summary(local).startswith("$0 local")


def test_provider_rows_tier2_explicit_zero_stays_verified_zero(monkeypatch):
    # A models.dev/signed catalog row reporting explicit 0.0 input+output is
    # a verified zero price, not "no price": it must not fall through to the
    # unverified per-host estimate (the old truthy check dropped it).
    from pedacito.gui import settings_api
    zero_row = {"price_input_per_mtok": 0.0, "price_output_per_mtok": 0.0}
    _seed_catalog(monkeypatch, {"deepseek|mystery-model": dict(zero_row)},
                  source="models.dev")
    row = settings_api._provider_rows(
        ["mystery-model"], DS_URL, set(), set())[0]
    assert row["rate_source"] == "models_dev"
    assert row["verified"] is True
    assert row["unknown"] is False
    assert row["price_input_per_mtok"] == 0.0
    assert row["price_output_per_mtok"] == 0.0

    _seed_catalog(monkeypatch, {"deepseek|mystery-model": dict(zero_row)},
                  source="signed")
    row = settings_api._provider_rows(
        ["mystery-model"], DS_URL, set(), set())[0]
    assert row["rate_source"] == "signed_catalog"
    assert row["verified"] is True
    assert row["price_input_per_mtok"] == 0.0

    # Contrast: without the catalog zero, the same unknown model on the
    # DeepSeek host reads the unverified fallback with None prices.
    monkeypatch.setattr(model_catalog, "read_cache", lambda *a, **k: None)
    row = settings_api._provider_rows(
        ["mystery-model"], DS_URL, set(), set())[0]
    assert row["unverified_host_estimate"] is True
    assert row["price_input_per_mtok"] is None


def test_extract_provider_model_meta_nested_cache_creation_dict():
    # Anthropic-style nested cache_creation payloads reduce to the minimum
    # non-negative numeric leaf (follow-up fix), so cache-write pricing is
    # extracted instead of silently dropped.
    from pedacito.gui import settings_api
    meta = settings_api._extract_provider_model_meta({
        "id": "claude-x",
        "pricing": {"prompt": 3e-6, "completion": 1.5e-5,
                    "cache_creation": {"input_5m_tokens": 3.75e-6,
                                       "input_1h_tokens": 6.0e-6}}})
    assert meta["price_cache_write_per_mtok"] == 3.75
    # deeper nesting and list leaves reduce the same way.
    deep = settings_api._extract_provider_model_meta({
        "id": "m", "pricing": {"prompt": 1e-6,
                               "cache_creation": {"input_5m_tokens":
                                                  {"per_token": 3.75e-6}}}})
    assert deep["price_cache_write_per_mtok"] == 3.75
    listed = settings_api._extract_provider_model_meta({
        "id": "m", "pricing": {"prompt": 1e-6,
                               "cache_creation": {"tiers": [7.5e-6, 2.5e-6]}}})
    assert listed["price_cache_write_per_mtok"] == 2.5
    # scalars keep working unchanged.
    scalar = settings_api._extract_provider_model_meta(
        {"id": "m", "pricing": {"prompt": 1e-6, "cache_creation": 3.75e-6}})
    assert scalar["price_cache_write_per_mtok"] == 3.75
    # unusable payloads (negatives, bools) yield no key at all.
    bad = settings_api._extract_provider_model_meta(
        {"id": "m", "pricing": {"prompt": 1e-6,
                                "cache_creation": {"a": -1e-6, "b": True}}})
    assert "price_cache_write_per_mtok" not in bad


def test_modelcard_render_fallback_emits_unknown_on_resolver_failure(
        no_catalog_cache, monkeypatch):
    # The rates line must never vanish silently: a resolver failure degrades
    # to the explicit "Unknown / unverified" placeholder, and even a failing
    # formatter keeps the literal placeholder.
    from pedacito import modelcard

    def _boom(*args, **kwargs):
        raise RuntimeError("resolver unavailable")

    monkeypatch.setattr(billing, "resolve_profile_rate_summary", _boom)
    text = modelcard.render(_card("deepseek-flash"))
    assert "rates: Unknown / unverified" in text

    def _boom_fmt(*args, **kwargs):
        raise RuntimeError("formatter unavailable")

    monkeypatch.setattr(billing, "format_rate_summary", _boom_fmt)
    text = modelcard.render(_card("deepseek-flash"))
    assert "Unknown / unverified" in text
