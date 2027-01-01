"""Quiet, offline-safe 24h-cached provider model catalog (models.dev).

Mirrors ``pedacito/update.py``'s zero-startup-cost, silent-fallback contract:

  * Cache path: ``config.user_config_dir() / "model_catalog.json"`` (TTL 24 h),
    respecting test isolation when ``config.USER_CONFIG`` is redirected.
  * Never blocks startup and never runs for local-only installs.
  * Fetches ``https://models.dev/api.json`` (timeout 3.0 s) ONLY when
    ``auto_refresh_model_catalog`` is True and a hosted provider is being
    probed/refreshed or explicitly requested.
  * Every failure mode (offline, timeout, non-200, malformed JSON, read-only
    config directory) is a silent no-op.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import urlopen

from . import config as config_mod
from . import fileio

CATALOG_URL = "https://models.dev/api.json"
FETCH_TIMEOUT = 3.0
CACHE_TTL = 24 * 3600.0
CACHE_NAME = "model_catalog.json"

# WP-9806B: signed schema-v2 model catalog snapshots/bundles.
SCHEMA_VERSION = 2
MAX_BUNDLE_BYTES = 2 * 1024 * 1024
MAX_SIGNATURE_BYTES = 8 * 1024
LKG_NAME = "model_catalog.lkg.json"
PIN_NAME = "model_catalog.pin.json"
BUNDLED_SNAPSHOT_NAME = "model_catalog.v2.json"

# Development/ephemeral Ed25519 signing key pinned in code (only the public
# key is ever embedded). Production rotation: replace PINNED_KEY_ID and
# PINNED_PUBLIC_KEY_B64 together in a release, keep the previous public key
# in _PINNED_PUBLIC_KEYS during a bounded overlap window so a newer signed
# snapshot can still be verified, and sign release bundles with the matching
# private key held outside the repo (HSM / release signing service). Never
# commit the private key or accept an unsigned/unknown-key bundle.
PINNED_KEY_ID = "pedacito-catalog-2026-12-26"
PINNED_PUBLIC_KEY_B64 = "//HuLt2ICg9jTIAEK95TtReQ/itNFDRiETkRMTYx0Gg="
_PINNED_PUBLIC_KEYS: dict[str, str] = {
    PINNED_KEY_ID: PINNED_PUBLIC_KEY_B64,
}
# Test-only pinned keys injected explicitly by a test process. Production
# verification only accepts Ed25519 keys pinned above; HMAC is used solely by
# offline fixtures when a test explicitly installs its own pinned key.
_TEST_HMAC_KEYS: dict[str, bytes] = {}
_TEST_ED25519_KEYS: dict[str, str] = {}
# WP-9806A: provenance date for the bundled offline snapshot. This is the
# effective date of the list prices captured at bundle time; a live
# models.dev refresh records its own fetched_at date instead.
OFFLINE_FALLBACK_DATE = "2026-12-26"
OFFLINE_FALLBACK_PROVENANCE = "builtin_estimate"

# Map URL host patterns -> models.dev provider IDs in priority order.  Patterns
# are exact hostnames, dot-boundary suffixes (".example.com") or "*" labels;
# `providers.host_matches` enforces the boundary, so a look-alike host cannot
# inherit a real provider's catalog rows.
_HOST_TO_PROVIDER_IDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("api.anthropic.com", ("anthropic",)),
    ("api.openai.com", ("openai",)),
    ("generativelanguage.googleapis.com", ("google", "gemini", "google-vertex")),
    ("api.deepseek.com", ("deepseek",)),
    ("dashscope.aliyuncs.com", ("alibaba", "alibaba-cn", "dashscope", "qwen")),
    ("dashscope-intl.aliyuncs.com",
     ("alibaba", "alibaba-cn", "dashscope", "qwen")),
    (".aliyuncs.com", ("alibaba", "alibaba-cn", "dashscope", "qwen")),
    ("openrouter.ai", ("openrouter",)),
    ("api.groq.com", ("groq",)),
    ("api.together.xyz", ("togetherai", "together")),
    ("api.x.ai", ("xai",)),
    ("api.moonshot.cn", ("moonshotai", "moonshot")),
    ("api.moonshot.ai", ("moonshotai", "moonshot")),
    ("api.mistral.ai", ("mistral",)),
    ("api.cerebras.ai", ("cerebras",)),
    ("api.fireworks.ai", ("fireworks-ai",)),
    ("api.minimax.io", ("minimax",)),
    ("api.minimaxi.com", ("minimax",)),
    ("api.z.ai", ("zai", "z-ai", "zhipu")),
    ("integrate.api.nvidia.com", ("nvidia",)),
    ("router.huggingface.co", ("huggingface", "hf")),
    ("api-inference.huggingface.co", ("huggingface", "hf")),
    ("api.deepinfra.com", ("deepinfra",)),
    ("api.tokenfactory.nebius.com", ("nebius",)),
    ("api.studio.nebius.com", ("nebius",)),
    ("api.studio.nebius.ai", ("nebius",)),
    ("api.sambanova.ai", ("sambanova",)),
    ("api.hyperbolic.xyz", ("hyperbolic",)),
    ("api.lambda.ai", ("lambda",)),
    ("api.lambdalabs.com", ("lambda",)),
    ("api.perplexity.ai", ("perplexity",)),
)

_DATE_SUFFIX_RE = re.compile(r"-(?:20\d{6}|\d{4}-\d{2}-\d{2})$")


def _host(base_url: str) -> str:
    try:
        return (urlparse(str(base_url or "")).hostname or "").lower()
    except ValueError:
        return ""


def is_local_base_url(base_url: str) -> bool:
    """True for empty, loopback, mDNS ``.local``, private/LAN, or CGNAT
    (100.64.0.0/10, Tailscale) addresses. Delegates to the one canonical
    predicate in config.py."""
    return config_mod._endpoint_is_local(base_url)


def cache_path() -> Path:
    """Path to ``model_catalog.json`` beside the user config."""
    try:
        cur_dir = Path(config_mod.user_config_dir())
        default_dir = Path(config_mod._user_config_dir())
        if cur_dir != default_dir:
            return cur_dir / CACHE_NAME
        if config_mod.USER_CONFIG.parent != default_dir:
            return config_mod.USER_CONFIG.parent / CACHE_NAME
        return cur_dir / CACHE_NAME
    except Exception:
        return config_mod.USER_CONFIG.parent / CACHE_NAME


def _env_truthy(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    return raw.strip().lower() not in ("0", "false", "no", "off")


def offline_env() -> bool:
    """True when ``PEDACITO_OFFLINE`` explicitly forces offline mode."""
    return _env_truthy("PEDACITO_OFFLINE") is True


def catalog_enabled(cfg=None) -> bool:
    """True unless networking is disabled by ``PEDACITO_OFFLINE``,
    ``PEDACITO_AUTO_REFRESH_MODEL_CATALOG``, a per-call CLI offline flag or
    ``cfg.auto_refresh_model_catalog``. Disabled means ZERO network access for
    catalog check/apply/startup/paid-probe paths."""
    if offline_env():
        return False
    if cfg is not None and bool(getattr(cfg, "_catalog_offline", False)):
        return False
    raw = _env_truthy("PEDACITO_AUTO_REFRESH_MODEL_CATALOG")
    if raw is not None:
        return raw
    if cfg is not None:
        return bool(getattr(cfg, "auto_refresh_model_catalog", True))
    return True


def lkg_path() -> Path:
    """Path to the last-known-good signed snapshot backup."""
    return cache_path().parent / LKG_NAME


def pin_path() -> Path:
    """Path to the signed-catalog revision pin file."""
    return cache_path().parent / PIN_NAME


def bundled_snapshot_path() -> Path:
    """Path to the shipped signed schema-v2 bundled snapshot."""
    return Path(__file__).with_name("data") / BUNDLED_SNAPSHOT_NAME


def normalize_model_id(model: str) -> str:
    """Canonicalize a model identifier for catalog lookup."""
    mid = str(model or "").strip().lower()
    if mid.startswith("models/"):
        mid = mid[len("models/"):].strip()
    return mid


def _candidate_model_ids(norm: str) -> list[str]:
    if not norm:
        return []
    out = [norm]
    no_tag = norm.split(":", 1)[0]
    if no_tag and no_tag not in out:
        out.append(no_tag)
    no_date = _DATE_SUFFIX_RE.sub("", no_tag or norm)
    if no_date and no_date not in out:
        out.append(no_date)
    return out


def provider_ids_for_base_url(base_url: str) -> tuple[str, ...]:
    """Candidate ``models.dev`` provider IDs / host keys for ``base_url``."""
    host = _host(base_url)
    if not host:
        return ()
    from . import providers
    out: list[str] = []
    for pattern, pids in _HOST_TO_PROVIDER_IDS:
        if providers.host_matches(host, pattern):
            for pid in pids:
                if pid not in out:
                    out.append(pid)
    if host not in out:
        out.append(host)
    return tuple(out)


def _num(val, default: float = 0.0) -> float:
    try:
        n = float(val)
    except (TypeError, ValueError):
        return default
    return n if n >= 0 else default


def _int_pos(val) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def _extract_model_record(entry: dict) -> dict | None:
    if not isinstance(entry, dict):
        return None
    limit = entry.get("limit") if isinstance(entry.get("limit"), dict) else {}
    cost = entry.get("cost") if isinstance(entry.get("cost"), dict) else {}
    ctx = _int_pos(limit.get("context") or entry.get("context_length")
                   or entry.get("context_tokens"))
    out_tok = _int_pos(limit.get("output") or entry.get("output_tokens")
                       or entry.get("max_output_tokens"))
    p_in = _num(cost.get("input") if "input" in cost else entry.get("price_input_per_mtok"))
    p_out = _num(cost.get("output") if "output" in cost else entry.get("price_output_per_mtok"))
    p_cached = _num(
        cost.get("cache_read") if "cache_read" in cost
        else entry.get("price_cached_per_mtok")
    )
    p_write = _num(
        cost.get("cache_write") if "cache_write" in cost
        else entry.get("price_cache_write_per_mtok")
    )
    p_reasoning = _num(
        cost.get("reasoning") if "reasoning" in cost
        else entry.get("price_reasoning_per_mtok")
    )
    if not (ctx or out_tok or p_in or p_out or p_cached):
        return None
    rec: dict = {
        "context_tokens": ctx,
        "output_tokens": out_tok,
        "price_input_per_mtok": p_in,
        "price_cached_per_mtok": p_cached,
        "price_output_per_mtok": p_out,
    }
    if p_write > 0:
        rec["price_cache_write_per_mtok"] = p_write
    if p_reasoning > 0:
        rec["price_reasoning_per_mtok"] = p_reasoning
    return rec


def parse_models_dev(payload) -> dict[str, dict]:
    """Parse a ``models.dev/api.json`` payload into a flat
    ``{"<provider_id>|<normalized_model_id>": record}`` index."""
    index: dict[str, dict] = {}
    if not isinstance(payload, dict):
        return index
    for prov_key, prov_body in payload.items():
        if not isinstance(prov_body, dict):
            continue
        pid = str(prov_body.get("id") or prov_key or "").strip().lower()
        if not pid:
            continue
        api_host = _host(str(prov_body.get("api") or ""))
        models = prov_body.get("models")
        if isinstance(models, dict):
            items = list(models.items())
        elif isinstance(models, list):
            items = [
                (str(m.get("id") or m.get("name") or ""), m)
                for m in models if isinstance(m, dict)
            ]
        else:
            continue
        for raw_key, m_entry in items:
            if not isinstance(m_entry, dict):
                continue
            mid = normalize_model_id(str(m_entry.get("id") or raw_key or ""))
            if not mid:
                continue
            rec = _extract_model_record(m_entry)
            if rec is None:
                continue
            index[f"{pid}|{mid}"] = rec
            if api_host and api_host != pid:
                index.setdefault(f"{api_host}|{mid}", rec)
    return index


def _cache_from_v1(data: dict, now: float, allow_stale: bool) -> dict | None:
    fetched_at = data.get("fetched_at")
    index = data.get("index")
    if not isinstance(fetched_at, (int, float)) or not isinstance(index, dict):
        return None
    if not allow_stale:
        if now - float(fetched_at) >= CACHE_TTL or float(fetched_at) > now + 60:
            return None
    source = data.get("source")
    return {"fetched_at": float(fetched_at), "index": index,
            "source": str(source) if isinstance(source, str) and source
            else "models.dev"}


def _read_cache_file_payload(now: float | None = None, *,
                             allow_stale: bool = False) -> dict | None:
    """Read only the on-disk cache file (v1 or signed v2), never the bundled
    fallback. Used by update_catalog's legacy stale-cache branch."""
    now = time.time() if now is None else now
    try:
        cpath = cache_path()
        if cpath.stat().st_size > MAX_BUNDLE_BYTES:
            return None
        raw = _read_text_shared(cpath)
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if _looks_like_v2_envelope(data):
        res = _verify_bundle_obj(data, now=now)
        if res.get("ok"):
            return _cache_payload_from_verified(res, now=now, active_kind="cache")
        pinned, _err = _read_pin_state()
        if pinned is not None:
            known = _known_snapshot_for_revision(pinned, now=now)
            if known is not None:
                return _cache_payload_from_verified(
                    known["verified"], now=now, active_kind="pinned")
        return None
    pinned, _err = _read_pin_state()
    if pinned is not None:
        known = _known_snapshot_for_revision(pinned, now=now)
        if known is not None:
            return _cache_payload_from_verified(
                known["verified"], now=now, active_kind="pinned")
        return None
    return _cache_from_v1(data, now, allow_stale)


def read_cache(now: float | None = None, *, allow_stale: bool = False) -> dict | None:
    """Read the active model catalog index.

    Signed schema-v2 snapshots are verified (signature, schema, policy
    boundary, expiry) and returned with ``source="signed_catalog"``. On an
    invalid/expired/tampered active file the last-known-good backup and then
    the shipped signed bundle are tried; invalid data is never trusted. Old
    v1 ``model_catalog.json`` caches remain supported for compatibility and
    fresh installs fall back to the bundled signed snapshot.
    """
    now = time.time() if now is None else now
    pinned, _pin_err = _read_pin_state()
    try:
        cpath = cache_path()
        if cpath.stat().st_size > MAX_BUNDLE_BYTES:
            raw = None
        else:
            raw = _read_text_shared(cpath)
    except OSError:
        raw = None
    data = None
    if raw is not None:
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
    if pinned is not None:
        if (isinstance(data, dict) and _looks_like_v2_envelope(data)):
            res = _verify_bundle_obj(data, now=now)
            if res.get("ok") and (
                    res.get("catalog") or {}).get("revision") == pinned:
                return _cache_payload_from_verified(
                    res, now=now, active_kind="cache")
        known = _known_snapshot_for_revision(pinned, now=now)
        if known is not None:
            return _cache_payload_from_verified(
                known["verified"], now=now, active_kind="pinned")
        return None
    if isinstance(data, dict):
        if _looks_like_v2_envelope(data):
            res = _verify_bundle_obj(data, now=now)
            if res.get("ok"):
                return _cache_payload_from_verified(
                    res, now=now, active_kind="cache")
            # Tampered/expired active cache: try the verified LKG, then
            # the shipped signed bundle; never trust the bad bytes.
            lkg = _read_signed_file(lkg_path(), now=now)
            if lkg is not None:
                return _cache_payload_from_verified(
                    lkg, now=now, active_kind="last_known_good")
            return _bundled_cache(now=now)
        return _cache_from_v1(data, now, allow_stale)
    # No active cache file: use a verified LKG if present, else the shipped
    # bundled signed snapshot (so air-gapped installs see bundled models).
    lkg = _read_signed_file(lkg_path(), now=now)
    if lkg is not None:
        return _cache_payload_from_verified(
            lkg, now=now, active_kind="last_known_good")
    return _bundled_cache(now=now)


def write_cache(index: dict, now: float | None = None, *,
                source: str = "models.dev") -> dict:
    """Best-effort atomic write of the legacy v1 index to ``model_catalog.json``.

    Refuses to overwrite a valid signed v2 snapshot or a pinned catalog so an
    unsigned models.dev/fallback refresh can never downgrade signed pricing.
    Returns a small result dict (``ok``/``written``/``detail``/``error``).
    """
    now = time.time() if now is None else now
    blocked = _unsigned_cache_block_reason(now=now)
    if blocked:
        detail, error = blocked
        return {"ok": False, "written": False, "detail": detail,
                "error": error, "path": str(cache_path())}
    payload = {
        "version": 1,
        "fetched_at": float(now),
        "source": str(source or "models.dev"),
        "index": dict(index or {}),
    }
    try:
        fileio.write_bytes(
            cache_path(),
            json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        )
    except OSError as exc:
        return {"ok": False, "written": False, "path": str(cache_path()),
                "error": f"cannot write catalog cache: {exc}"}
    return {"ok": True, "written": True, "path": str(cache_path())}


def _fetch_payload(url: str = CATALOG_URL, timeout: float = FETCH_TIMEOUT):
    with urlopen(url, timeout=timeout) as resp:
        status = getattr(resp, "status", None)
        if status is None:
            status = getattr(resp, "code", 200)
        if status != 200:
            return None
        return json.loads(resp.read())


def refresh_catalog(
    force: bool = True,
    cfg=None,
    *,
    timeout: float = FETCH_TIMEOUT,
    url: str = CATALOG_URL,
) -> dict:
    """Refresh ``model_catalog.json`` from ``models.dev/api.json``.

    When ``force=False``:
      - Returns immediately if the cache is fresh (<24 h TTL).
      - Returns immediately with zero network calls if ``auto_refresh_model_catalog``
        is disabled.
    Every network/parse failure is caught and returned as ``{"ok": False, ...}``.
    """
    if offline_env():
        return {
            "ok": False,
            "refreshed": False,
            "cached": False,
            "detail": "offline",
            "path": str(cache_path()),
        }
    blocked = _unsigned_cache_block_reason(now=time.time())
    if blocked:
        detail, error = blocked
        return {
            "ok": False,
            "refreshed": False,
            "cached": False,
            "detail": detail,
            "error": error,
            "path": str(cache_path()),
        }
    if not force:
        fresh = read_cache(allow_stale=False)
        is_bundled = bool(fresh and (
            fresh.get("bundled")
            or fresh.get("source") == "offline-fallback"))
        if fresh is not None and not is_bundled:
            return {
                "ok": True,
                "refreshed": False,
                "cached": True,
                "count": len(fresh["index"]),
                "fetched_at": fresh["fetched_at"],
                "path": str(cache_path()),
            }
        if not catalog_enabled(cfg):
            return {
                "ok": False,
                "refreshed": False,
                "cached": False,
                "detail": "disabled",
                "path": str(cache_path()),
            }

    try:
        payload = _fetch_payload(url=url, timeout=timeout)
    except Exception as exc:
        return {
            "ok": False,
            "refreshed": False,
            "cached": False,
            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
            "path": str(cache_path()),
        }
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "refreshed": False,
            "cached": False,
            "error": "empty or invalid catalog payload",
            "path": str(cache_path()),
        }

    index = parse_models_dev(payload)
    now = time.time()
    written = write_cache(index, now=now)
    if isinstance(written, dict) and not written.get("ok", True):
        return {
            "ok": False,
            "refreshed": False,
            "cached": False,
            "detail": written.get("detail") or "write_refused",
            "error": written.get("error") or "unsigned catalog write refused",
            "path": str(cache_path()),
        }
    return {
        "ok": True,
        "refreshed": True,
        "cached": False,
        "count": len(index),
        "fetched_at": now,
        "path": str(cache_path()),
    }


# WP-9006 (ARCH-26): bundled offline snapshot of well-known hosted models, in
# the same parsed-index shape as `parse_models_dev` ("<provider>|<model>").
# Approximate public context/output limits and list prices (USD per Mtok) at
# bundle time; a live `models.dev` refresh always supersedes it. This keeps
# hosted context/pricing lookups working on an air-gapped install.
_OFFLINE_FALLBACK_INDEX: dict[str, dict] = {
    "openai|gpt-5": {"context_tokens": 400000, "output_tokens": 128000,
                     "price_input_per_mtok": 1.25, "price_cached_per_mtok": 0.125,
                     "price_output_per_mtok": 10.0},
    "openai|gpt-5-mini": {"context_tokens": 400000, "output_tokens": 128000,
                          "price_input_per_mtok": 0.25, "price_cached_per_mtok": 0.025,
                          "price_output_per_mtok": 2.0},
    "openai|gpt-5-nano": {"context_tokens": 400000, "output_tokens": 128000,
                          "price_input_per_mtok": 0.05, "price_cached_per_mtok": 0.005,
                          "price_output_per_mtok": 0.4},
    "openai|gpt-4.1": {"context_tokens": 1047576, "output_tokens": 32768,
                       "price_input_per_mtok": 2.0, "price_cached_per_mtok": 0.5,
                       "price_output_per_mtok": 8.0},
    "openai|gpt-4o": {"context_tokens": 128000, "output_tokens": 16384,
                      "price_input_per_mtok": 2.5, "price_cached_per_mtok": 1.25,
                      "price_output_per_mtok": 10.0},
    "openai|o3": {"context_tokens": 200000, "output_tokens": 100000,
                  "price_input_per_mtok": 2.0, "price_cached_per_mtok": 0.5,
                  "price_output_per_mtok": 8.0},
    "openai|o4-mini": {"context_tokens": 200000, "output_tokens": 100000,
                       "price_input_per_mtok": 1.1, "price_cached_per_mtok": 0.275,
                       "price_output_per_mtok": 4.4},
    "anthropic|claude-sonnet-4-5": {"context_tokens": 200000, "output_tokens": 64000,
                                    "price_input_per_mtok": 3.0,
                                    "price_cached_per_mtok": 0.3,
                                    "price_output_per_mtok": 15.0},
    "anthropic|claude-opus-4-1": {"context_tokens": 200000, "output_tokens": 32000,
                                  "price_input_per_mtok": 15.0,
                                  "price_cached_per_mtok": 1.5,
                                  "price_output_per_mtok": 75.0},
    "anthropic|claude-haiku-4-5": {"context_tokens": 200000, "output_tokens": 64000,
                                   "price_input_per_mtok": 1.0,
                                   "price_cached_per_mtok": 0.1,
                                   "price_output_per_mtok": 5.0},
    "google|gemini-2.5-pro": {"context_tokens": 1048576, "output_tokens": 65536,
                              "price_input_per_mtok": 1.25,
                              "price_cached_per_mtok": 0.31,
                              "price_output_per_mtok": 10.0},
    "google|gemini-2.5-flash": {"context_tokens": 1048576, "output_tokens": 65536,
                                "price_input_per_mtok": 0.3,
                                "price_cached_per_mtok": 0.075,
                                "price_output_per_mtok": 2.5},
    "google|gemini-2.0-flash": {"context_tokens": 1048576, "output_tokens": 8192,
                                "price_input_per_mtok": 0.1,
                                "price_cached_per_mtok": 0.025,
                                "price_output_per_mtok": 0.4},
    "gemini|gemini-2.5-pro": {"context_tokens": 1048576, "output_tokens": 65536,
                              "price_input_per_mtok": 1.25,
                              "price_cached_per_mtok": 0.31,
                              "price_output_per_mtok": 10.0},
    "deepseek|deepseek-chat": {"context_tokens": 65536, "output_tokens": 8192,
                               "price_input_per_mtok": 0.27,
                               "price_cached_per_mtok": 0.07,
                               "price_output_per_mtok": 1.1},
    "deepseek|deepseek-reasoner": {"context_tokens": 65536, "output_tokens": 8192,
                                   "price_input_per_mtok": 0.55,
                                   "price_cached_per_mtok": 0.14,
                                   "price_output_per_mtok": 2.19},
    # WP-9806A: DeepSeek Flash vs Pro are distinct rates. Keep these rows
    # separate from the bare v4/v4.1 family roots and from each other.
    "deepseek|deepseek-flash": {"context_tokens": 131072, "output_tokens": 16384,
                                "price_input_per_mtok": 0.15,
                                "price_cached_per_mtok": 0.003,
                                "price_output_per_mtok": 0.60},
    "deepseek|deepseek-v4.1-flash": {"context_tokens": 131072,
                                     "output_tokens": 16384,
                                     "price_input_per_mtok": 0.15,
                                     "price_cached_per_mtok": 0.003,
                                     "price_output_per_mtok": 0.60},
    "deepseek|deepseek-v4-flash": {"context_tokens": 131072,
                                   "output_tokens": 16384,
                                   "price_input_per_mtok": 0.15,
                                   "price_cached_per_mtok": 0.003,
                                   "price_output_per_mtok": 0.60},
    "deepseek|deepseek-v4-pro": {"context_tokens": 131072,
                                 "output_tokens": 16384,
                                 "price_input_per_mtok": 0.66,
                                 "price_cached_per_mtok": 0.022,
                                 "price_output_per_mtok": 1.98},
    "deepseek|deepseek-pro": {"context_tokens": 131072, "output_tokens": 16384,
                              "price_input_per_mtok": 0.66,
                              "price_cached_per_mtok": 0.022,
                              "price_output_per_mtok": 1.98},
    "mistral|mistral-large-latest": {"context_tokens": 131072, "output_tokens": 8192,
                                     "price_input_per_mtok": 2.0,
                                     "price_cached_per_mtok": 0.2,
                                     "price_output_per_mtok": 6.0},
    "mistral|mistral-small-latest": {"context_tokens": 131072, "output_tokens": 8192,
                                     "price_input_per_mtok": 0.1,
                                     "price_cached_per_mtok": 0.01,
                                     "price_output_per_mtok": 0.3},
    "mistral|magistral-medium-latest": {"context_tokens": 40960, "output_tokens": 8192,
                                        "price_input_per_mtok": 2.0,
                                        "price_cached_per_mtok": 0.2,
                                        "price_output_per_mtok": 5.0},
    "xai|grok-4": {"context_tokens": 256000, "output_tokens": 32768,
                   "price_input_per_mtok": 3.0, "price_cached_per_mtok": 0.75,
                   "price_output_per_mtok": 15.0},
    "xai|grok-3": {"context_tokens": 131072, "output_tokens": 16384,
                   "price_input_per_mtok": 3.0, "price_cached_per_mtok": 0.75,
                   "price_output_per_mtok": 15.0},
    "moonshotai|kimi-k2": {"context_tokens": 131072, "output_tokens": 16384,
                           "price_input_per_mtok": 0.6, "price_cached_per_mtok": 0.15,
                           "price_output_per_mtok": 2.5},
    "moonshotai|kimi-k2-thinking": {"context_tokens": 262144, "output_tokens": 32768,
                                    "price_input_per_mtok": 0.6,
                                    "price_cached_per_mtok": 0.15,
                                    "price_output_per_mtok": 2.5},
    "zai|glm-4.6": {"context_tokens": 204800, "output_tokens": 131072,
                    "price_input_per_mtok": 0.6, "price_cached_per_mtok": 0.11,
                    "price_output_per_mtok": 2.2},
    "zai|glm-4.5-air": {"context_tokens": 131072, "output_tokens": 65536,
                        "price_input_per_mtok": 0.2, "price_cached_per_mtok": 0.05,
                        "price_output_per_mtok": 1.1},
    "minimax|minimax-m2": {"context_tokens": 204800, "output_tokens": 131072,
                           "price_input_per_mtok": 0.3, "price_cached_per_mtok": 0.03,
                           "price_output_per_mtok": 1.2},
    "groq|llama-3.3-70b-versatile": {"context_tokens": 131072, "output_tokens": 32768,
                                     "price_input_per_mtok": 0.59,
                                     "price_cached_per_mtok": 0.059,
                                     "price_output_per_mtok": 0.79},
    # WP-9806B: live-verified catalog IDs carried into the signed v2 snapshot
    # and the legacy fallback view for air-gapped lookups.
    "openrouter|z-ai/glm-5.3-flash": {"context_tokens": 200000,
                                       "output_tokens": 65536,
                                       "price_input_per_mtok": 0.10,
                                       "price_cached_per_mtok": 0.01,
                                       "price_output_per_mtok": 0.40},
    "openrouter|glm-5.3-flash": {"context_tokens": 200000,
                                 "output_tokens": 65536,
                                 "price_input_per_mtok": 0.10,
                                 "price_cached_per_mtok": 0.01,
                                 "price_output_per_mtok": 0.40},
    "openrouter|deepseek/deepseek-flash": {"context_tokens": 131072,
                                           "output_tokens": 16384,
                                           "price_input_per_mtok": 0.15,
                                           "price_cached_per_mtok": 0.003,
                                           "price_output_per_mtok": 0.60},
    "openrouter|amazon/ergo-1.0": {"context_tokens": 200000,
                                   "output_tokens": 32768,
                                   "price_input_per_mtok": 0.20,
                                   "price_cached_per_mtok": 0.02,
                                   "price_output_per_mtok": 0.80},
    "openrouter|ergo-1.0": {"context_tokens": 200000,
                            "output_tokens": 32768,
                            "price_input_per_mtok": 0.20,
                            "price_cached_per_mtok": 0.02,
                            "price_output_per_mtok": 0.80},
    "alibaba|qwen4-35b-a3b": {"context_tokens": 131072, "output_tokens": 16384,
                              "price_input_per_mtok": 0.15,
                              "price_cached_per_mtok": 0.015,
                              "price_output_per_mtok": 0.60},
    "alibaba|qwen4-max": {"context_tokens": 131072, "output_tokens": 16384,
                          "price_input_per_mtok": 2.40,
                          "price_cached_per_mtok": 0.48,
                          "price_output_per_mtok": 9.60},
    "google|gemini-4-neon": {"context_tokens": 1048576, "output_tokens": 65536,
                             "price_input_per_mtok": 0.15,
                             "price_cached_per_mtok": 0.0375,
                             "price_output_per_mtok": 0.60},
    "deepseek|deepseek-v4": {"context_tokens": 131072, "output_tokens": 16384,
                             "price_input_per_mtok": 0.27,
                             "price_cached_per_mtok": 0.07,
                             "price_output_per_mtok": 1.10},
}

# Every bundled row carries the same provenance metadata so callers can show
# an effective date and label the source as the built-in estimate.
for _fallback_rec in _OFFLINE_FALLBACK_INDEX.values():
    _fallback_rec.setdefault("effective_date", OFFLINE_FALLBACK_DATE)
    _fallback_rec.setdefault("provenance", OFFLINE_FALLBACK_PROVENANCE)


def offline_fallback_index() -> dict[str, dict]:
    """A fresh copy of the bundled offline hosted-model index (no I/O)."""
    return {key: dict(rec) for key, rec in _OFFLINE_FALLBACK_INDEX.items()}


def update_catalog(cfg=None, *, force: bool = False,
                   timeout: float = FETCH_TIMEOUT,
                   url: str = CATALOG_URL) -> dict:
    """Explicit, offline-safe catalog update -- the library surface behind
    ``pdc models update-catalog``. Never raises and never blocks startup.

    Order of evidence:
      1. a live ``models.dev`` refresh (when catalog networking is enabled, or
         ``force=True``);
      2. any existing disk cache, even stale (marked ``offline=True``);
      3. the bundled offline hosted-model snapshot, written to the cache with
         ``source="offline-fallback"`` so hosted lookups keep working
         air-gapped. A later enabled refresh supersedes the fallback.
    """
    enabled = catalog_enabled(cfg)
    if enabled:
        res = refresh_catalog(force=True, cfg=cfg, timeout=timeout, url=url)
        if res.get("ok"):
            return res
    else:
        res = {"ok": False, "refreshed": False, "cached": False,
               "detail": "offline" if offline_env() else "disabled",
               "path": str(cache_path())}

    stale = _read_cache_file_payload(allow_stale=True)
    if stale is not None and stale.get("index"):
        out = {k: v for k, v in res.items() if k != "error"}
        out.update({"ok": True, "cached": True, "offline": True,
                    "count": len(stale["index"]),
                    "fetched_at": stale["fetched_at"],
                    "source": stale.get("source") or "models.dev",
                    "path": str(cache_path())})
        if stale.get("source") == "signed_catalog":
            out["signed_catalog"] = True
            out.setdefault("revision", stale.get("revision"))
            if res.get("detail"):
                out["detail"] = res.get("detail")
        return out

    now = time.time()
    bundled = _read_bundled_verified(now=now)
    if bundled.get("ok"):
        catalog = bundled.get("catalog") or {}
        index = bundled.get("index") or {}
        out = {k: v for k, v in res.items() if k != "error"}
        out.update({
            "ok": True,
            "cached": False,
            "offline": True,
            "fallback": True,
            "signed_catalog": True,
            "count": len(index),
            "fetched_at": now,
            "source": "signed_catalog",
            "revision": catalog.get("revision"),
            "effective_date": catalog.get("effective_date") or "",
            "path": str(cache_path()),
        })
        if res.get("detail"):
            out["detail"] = res.get("detail")
        return out
    index = offline_fallback_index()
    written = write_cache(index, now=now, source="offline-fallback")
    out = dict(res)
    out.update({"ok": True, "cached": False, "offline": True, "fallback": True,
                "count": len(index), "fetched_at": now,
                "source": "offline-fallback", "path": str(cache_path())})
    if isinstance(written, dict) and not written.get("ok", True):
        out["unsigned_write_refused"] = True
    return out


def _decorate_catalog_hit(rec: dict, cache: dict) -> dict:
    """Attach lookup provenance/effective date without mutating the cache."""
    out = dict(rec)
    cache_source = str(cache.get("source") or "models.dev").strip().lower()
    own_source = str(out.get("source") or "").strip().lower()
    provenance = str(out.get("provenance") or "").strip().lower()
    if own_source.startswith("signed") or cache_source.startswith("signed"):
        source = "signed_catalog"
    elif (cache_source == "offline-fallback"
          or provenance in ("builtin_estimate", "offline-fallback")):
        source = "offline-fallback"
    else:
        source = "models.dev"
    out["source"] = source
    if not str(out.get("effective_date") or "").strip():
        if source == "offline-fallback":
            out["effective_date"] = OFFLINE_FALLBACK_DATE
        else:
            fetched = cache.get("fetched_at")
            try:
                out["effective_date"] = time.strftime(
                    "%Y-%m-%d", time.gmtime(float(fetched)))
            except (TypeError, ValueError, OSError):
                out["effective_date"] = ""
    return out


def lookup_model_meta(
    base_url: str,
    model: str,
    *,
    allow_fetch: bool = False,
    cfg=None,
) -> dict:
    """Look up cached model metadata (context window, output limit, pricing).

    Lookup is exact/alias-normalized (never greedy substring): a variant such
    as ``deepseek-v4-pro`` or ``deepseek-v4.1-flash`` can only match its own
    row, never a bare family root like ``deepseek-v4`` / ``deepseek-v4.1``.

    Never performs network I/O unless ``allow_fetch=True``, ``base_url`` is a
    non-local hosted endpoint, ``auto_refresh_model_catalog`` is enabled, and
    the local cache is missing or stale.
    """
    norm = normalize_model_id(model)
    if not norm:
        return {}
    if is_local_base_url(base_url):
        return {}

    if allow_fetch and catalog_enabled(cfg):
        cached = read_cache(allow_stale=False)
        if cached is None or cached.get("bundled"):
            refresh_catalog(force=False, cfg=cfg)

    cache = read_cache(allow_stale=True)
    if cache is None:
        return {}
    index = cache.get("index") or {}
    if not index:
        return {}

    pids = list(provider_ids_for_base_url(base_url))
    # If model has an org/vendor prefix (e.g. "anthropic/claude-sonnet-4-5" on
    # OpenRouter), check the endpoint provider first, then fall back to the
    # vendor prefix + bare model name. `_candidate_model_ids` strips tags and
    # date suffixes while keeping variant suffixes (-flash/-pro/-mini/...)
    # distinct, so the exact key lookup is already most-specific-first.
    candidates = _candidate_model_ids(norm)
    for pid in pids:
        for cand in candidates:
            hit = index.get(f"{pid}|{cand}")
            if isinstance(hit, dict):
                return _decorate_catalog_hit(hit, cache)

    if "/" in norm:
        vendor, bare = norm.split("/", 1)
        for cand in _candidate_model_ids(bare):
            for pid in pids:
                hit = index.get(f"{pid}|{cand}")
                if isinstance(hit, dict):
                    return _decorate_catalog_hit(hit, cache)
            hit = index.get(f"{vendor}|{cand}")
            if isinstance(hit, dict):
                return _decorate_catalog_hit(hit, cache)

    return {}


def verified_profile_meta(base_url: str, model: str) -> dict:
    """A verified signed-catalog record for ``model`` at ``base_url``.

    Prefers the active catalog cache (already what ``lookup_model_meta``
    resolves); when that cache is an unsigned/stale v1 fallback — provenance
    ``builtin_estimate`` rows are estimates, never binding quotes — the
    shipped signed snapshot's index is matched directly so a verified row is
    never shadowed by older cache bytes. Same exact/alias candidate matching
    as ``lookup_model_meta``; no network I/O."""
    norm = normalize_model_id(model)
    if not norm or is_local_base_url(base_url):
        return {}
    try:
        meta = lookup_model_meta(base_url, model, allow_fetch=False)
    except Exception:
        meta = {}
    status = str((meta or {}).get("pricing_status")
                 or (meta or {}).get("rate_status") or "").strip().lower()
    if status == "verified" or (meta or {}).get("verified") is True:
        return meta or {}
    try:
        active = _choose_signed_active()
    except Exception:
        active = {}
    if not active or active.get("kind") == "none" \
            or not isinstance(active.get("verified"), dict):
        return {}
    index = active["verified"].get("index") or {}
    if not index:
        return {}
    pids = list(provider_ids_for_base_url(base_url))
    candidates = _candidate_model_ids(norm)
    for pid in pids:
        for cand in candidates:
            hit = index.get(f"{pid}|{cand}")
            if isinstance(hit, dict):
                return hit
    if "/" in norm:
        vendor, bare = norm.split("/", 1)
        for cand in candidates:
            for pid in pids:
                hit = index.get(f"{pid}|{cand}")
                if isinstance(hit, dict):
                    return hit
            hit = index.get(f"{vendor}|{cand}")
            if isinstance(hit, dict):
                return hit
    return {}


def verified_profile_prices(base_url: str, model: str, cfg=None) -> dict:
    """WP-91104: verified signed-catalog pricing fields for a hosted import.

    Returns the config ``price_*`` keys the signed v2 catalog marks
    ``verified`` for ``model`` at ``base_url`` — the subset a freshly imported
    hosted profile needs so ``strict_cost_budget = true`` works out of the box
    (no ``unknown_pricing`` stop, no manual TOML pricing edit). Only verified
    entries bind: an offline-fallback / builtin estimate is never persisted,
    so the live rate resolver can still improve on it (or refuse an unverified
    host guess). Explicit verified ``$0.00`` is a real binding quote and is
    kept; ``price_cache_write_per_mtok`` / ``price_reasoning_per_mtok`` only
    land when the catalog reports a positive rate. Returns ``{}`` for local
    endpoints and for models without a verified catalog entry — callers can
    safely merge it under live Tier-1 provider-reported prices.
    """
    meta = verified_profile_meta(base_url, model)
    if not isinstance(meta, dict) or not meta:
        return {}
    status = str(meta.get("pricing_status") or meta.get("rate_status")
                 or "").strip().lower()
    if status != "verified" and meta.get("verified") is not True:
        return {}
    src = str(meta.get("source") or meta.get("provenance") or "").lower()
    if src and not src.startswith("signed") \
            and meta.get("verified") is not True \
            and status != "verified":
        return {}
    out: dict = {}
    for key in ("price_input_per_mtok", "price_output_per_mtok",
                "price_cached_per_mtok"):
        if key not in meta or meta.get(key) is None:
            continue
        val = _num(meta.get(key), default=-1.0)
        if val < 0:
            continue
        out[key] = val
    for key in ("price_cache_write_per_mtok", "price_reasoning_per_mtok"):
        val = _num(meta.get(key), default=0.0)
        if val > 0:
            out[key] = val
    # DashScope/Qwen explicit prompt caching has $0/hour cache storage; persist
    # that binding zero so a freshly imported Qwen profile passes strict
    # storage checks without a manual TOML edit.
    _base_low = str(base_url or "").lower()
    _prov_low = str(meta.get("provider") or "").lower()
    _up_low = str(meta.get("upstream") or "").lower()
    _model_low = str(model or "").lower()
    if ("dashscope" in _base_low or "aliyuncs" in _base_low
            or _prov_low in ("alibaba", "alibaba-cn", "dashscope", "qwen")
            or _up_low == "qwen" or _model_low.startswith("qwen")):
        out["price_cache_storage_per_mtok_hour"] = 0.0
    if not (out.get("price_input_per_mtok") is not None
            or out.get("price_output_per_mtok") is not None):
        # An input AND output pair is the minimum a strict cap can reserve
        # with; a half-verified row stays resolver-driven.
        return {}
    return out


# ============================================================================
# WP-9806B: signed schema-v2 model catalog lifecycle
# ============================================================================

class _CatalogError(ValueError):
    """Validation/signature refusal for a catalog bundle (fail closed)."""


_FORBIDDEN_KEY_EXACT = frozenset({
    "spend_cap", "spend_caps", "max_cost", "max_cost_usd", "max_session_cost",
    "max_session_spend", "strict_cost", "strict_cost_cap", "strict_cap",
    "cost_cap", "budget", "max_budget", "max_spend", "execution_policy",
    "model_policy", "model_policy_mode", "model_policy_pin",
    "model_policy_override", "model_policy_rules", "policy", "policies",
    "tools", "tool", "allowed_tools", "allow_tools", "credentials",
    "credential", "credentials_store", "api_key", "api_key_env",
    "api_key_ref", "api_key_keyring", "secret", "secrets", "base_url",
    "base_url_override", "endpoint_override", "override_base_url",
    "provider_base_url", "install", "installer", "plugin", "plugins",
    "extension", "extensions", "code", "command", "commands", "hook",
    "hooks", "script", "scripts", "shell", "exec", "mcp", "mcp_servers",
    "profile", "profiles", "config", "settings", "env", "environment",
    "system_prompt", "prompt", "permissions", "approval_policy", "sandbox",
    "sandbox_mode", "billing_ledger", "ledger_path", "url", "urls",
    "fetch_url", "download_url", "callback", "webhook", "execution",
})
_FORBIDDEN_KEY_PREFIXES = (
    "allow_", "spend_", "max_cost", "strict_cost", "api_key", "credential",
    "secret", "tool_", "install", "plugin", "hook", "base_url", "sandbox",
    "approval_policy", "model_policy", "execution_policy", "billing_ledger",
)

_CATALOG_ALLOWED_KEYS = frozenset({
    "schema_version", "revision", "effective_date", "verified_at",
    "expires_at", "source", "entries", "notes", "generated_at",
})
_ENTRY_ALLOWED_KEYS = frozenset({
    "provider", "endpoint", "upstream", "model_id", "aliases", "revision",
    "context_tokens", "output_tokens", "pricing", "pricing_status",
    "rate_status", "deprecated_at", "source", "effective_date",
    "verified_at", "display_name", "family", "notes",
})
_PRICING_ALLOWED_KEYS = frozenset({
    "currency", "unit", "status", "verified", "input", "output",
    "cache_read", "cache_write", "reasoning", "long_context", "tiers",
    "source", "effective_date", "verified_at", "notes",
})
_TIER_ALLOWED_KEYS = frozenset({
    "threshold_tokens", "min_tokens", "from_tokens", "context_threshold",
    "input", "output", "cache_read", "cache_write", "reasoning", "label",
    "notes",
})
_ENVELOPE_ALLOWED_KEYS = frozenset({"schema_version", "catalog", "signature"})
_SIGNATURE_ALLOWED_KEYS = frozenset({"algorithm", "key_id", "value"})
_PRICING_STATUSES = frozenset({
    "verified", "absent", "stale", "invalid", "unverified",
})
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_SCAN_DEPTH = 24


def _now_date(now=None) -> date:
    if now is None:
        return datetime.now(timezone.utc).date()
    if isinstance(now, datetime):
        return (now.astimezone(timezone.utc).date() if now.tzinfo
                else now.date())
    if isinstance(now, date):
        return now
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), tz=timezone.utc).date()
    parsed = _parse_iso_date(str(now))
    return parsed or datetime.now(timezone.utc).date()


def _now_timestamp(now=None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, (int, float)):
        return float(now)
    if isinstance(now, datetime):
        return now.timestamp()
    if isinstance(now, date):
        return datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp()
    try:
        return datetime.fromisoformat(str(now)).timestamp()
    except Exception:
        return time.time()


def _parse_iso_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value or "").strip()
    if not _DATE_RE.match(s):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _forbidden_key(key) -> bool:
    k = str(key).strip().lower().replace("-", "_")
    if not k:
        return False
    if k in _FORBIDDEN_KEY_EXACT:
        return True
    if any(k.startswith(prefix) for prefix in _FORBIDDEN_KEY_PREFIXES):
        return True
    compact = re.sub(r"[^a-z0-9]", "", k)
    compact_exact = {re.sub(r"[^a-z0-9]", "", item)
                     for item in _FORBIDDEN_KEY_EXACT}
    if compact in compact_exact:
        return True
    return any(compact.startswith(re.sub(r"[^a-z0-9]", "", prefix))
               for prefix in _FORBIDDEN_KEY_PREFIXES)


def _scan_forbidden_keys(obj, path: str = "$", depth: int = 0) -> None:
    if depth > _MAX_SCAN_DEPTH:
        raise _CatalogError("bundle nesting too deep")
    if isinstance(obj, dict):
        for key, value in obj.items():
            if _forbidden_key(key):
                raise _CatalogError(f"forbidden key in catalog bundle: {path}.{key}")
            _scan_forbidden_keys(value, f"{path}.{key}", depth + 1)
    elif isinstance(obj, list):
        if len(obj) > 20000:
            raise _CatalogError("bundle list too large")
        for idx, item in enumerate(obj):
            _scan_forbidden_keys(item, f"{path}[{idx}]", depth + 1)


def configure_test_pinned_key(key_id: str, secret, *,
                              algorithm: str = "hmac-sha256") -> None:
    """Explicitly install a test-only pinned key (never called in production).

    ``algorithm='hmac-sha256'`` accepts a secret str/bytes; tests may then
    sign fixtures with :func:`sign_catalog_bundle_hmac`. Ed25519 test keys use
    :func:`configure_test_pinned_ed25519_key`.
    """
    kid = str(key_id or "").strip()
    if not kid:
        raise ValueError("key_id is required")
    alg = str(algorithm or "").strip().lower()
    if alg == "hmac-sha256":
        raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        if not raw:
            raise ValueError("test HMAC secret must not be empty")
        _TEST_HMAC_KEYS[kid] = raw
    elif alg == "ed25519":
        pub = secret.decode("ascii") if isinstance(secret, bytes) else str(secret)
        _TEST_ED25519_KEYS[kid] = pub.strip()
    else:
        raise ValueError(f"unsupported test pinned key algorithm: {algorithm}")


def configure_test_pinned_ed25519_key(key_id: str, public_key_b64: str) -> None:
    configure_test_pinned_key(key_id, public_key_b64, algorithm="ed25519")


def clear_test_pinned_keys() -> None:
    """Remove all test-injected pinned keys."""
    _TEST_HMAC_KEYS.clear()
    _TEST_ED25519_KEYS.clear()


def canonical_bundle_bytes(envelope: dict) -> bytes:
    """Canonical JSON bytes signed/verified for a bundle envelope."""
    payload = {
        "schema_version": envelope.get("schema_version"),
        "catalog": envelope.get("catalog"),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def _canonical_envelope_bytes(envelope: dict) -> bytes:
    return json.dumps(envelope, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def sign_catalog_bundle(catalog: dict, *, key_id: str,
                        private_key_b64: str,
                        algorithm: str = "ed25519") -> dict:
    """Sign a schema-v2 catalog dict with an Ed25519 private key (base64 raw
    32-byte key) or an HMAC test secret via
    :func:`sign_catalog_bundle_hmac`. Returns the full signed envelope."""
    alg = str(algorithm or "ed25519").strip().lower()
    if alg == "hmac-sha256":
        return sign_catalog_bundle_hmac(catalog, key_id=key_id,
                                        secret=private_key_b64)
    if alg != "ed25519":
        raise ValueError(f"unsupported signing algorithm: {algorithm}")
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("cryptography is required for Ed25519 signing") from exc
    raw = base64.b64decode(str(private_key_b64 or ""), validate=True)
    sk = Ed25519PrivateKey.from_private_bytes(raw)
    envelope = {"schema_version": SCHEMA_VERSION, "catalog": catalog}
    sig = sk.sign(canonical_bundle_bytes(envelope))
    envelope["signature"] = {
        "algorithm": "ed25519",
        "key_id": str(key_id),
        "value": base64.b64encode(sig).decode("ascii"),
    }
    return envelope


def sign_catalog_bundle_hmac(catalog: dict, *, key_id: str,
                             secret) -> dict:
    """Sign a bundle envelope with HMAC-SHA256 for explicit test fixtures."""
    raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    envelope = {"schema_version": SCHEMA_VERSION, "catalog": catalog}
    digest = hmac.new(raw, canonical_bundle_bytes(envelope),
                      hashlib.sha256).digest()
    envelope["signature"] = {
        "algorithm": "hmac-sha256",
        "key_id": str(key_id),
        "value": base64.b64encode(digest).decode("ascii"),
    }
    return envelope


def _verify_signature(envelope: dict) -> tuple[bool, str, dict]:
    sig = envelope.get("signature")
    if not isinstance(sig, dict):
        return False, "missing signature", {}
    if set(sig) - _SIGNATURE_ALLOWED_KEYS:
        return False, "unexpected signature field", {}
    algorithm = str(sig.get("algorithm") or "").strip().lower()
    key_id = str(sig.get("key_id") or "").strip()
    value = sig.get("value")
    if not algorithm or not key_id or not isinstance(value, str) or not value:
        return False, "invalid signature metadata", {}
    try:
        sig_bytes = base64.b64decode(value, validate=True)
    except Exception:
        return False, "invalid signature encoding", {}
    if algorithm == "ed25519" and len(sig_bytes) != 64:
        return False, "invalid signature length", {}
    if algorithm == "hmac-sha256" and len(sig_bytes) != 32:
        return False, "invalid signature length", {}
    if algorithm == "ed25519":
        keys = dict(_PINNED_PUBLIC_KEYS)
        keys.update(_TEST_ED25519_KEYS)
        pub_b64 = keys.get(key_id)
        if not pub_b64:
            return False, "unknown signing key", {}
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PublicKey,
            )
        except ImportError:
            return False, ("signature verification unavailable "
                           "(cryptography not installed)"), {}
        try:
            pub_raw = base64.b64decode(pub_b64, validate=True)
            pub = Ed25519PublicKey.from_public_bytes(pub_raw)
            pub.verify(sig_bytes, canonical_bundle_bytes(envelope))
        except Exception:
            return False, "invalid signature", {}
        return True, "", {"algorithm": "ed25519", "key_id": key_id}
    if algorithm == "hmac-sha256":
        secret = _TEST_HMAC_KEYS.get(key_id)
        if secret is None:
            return False, "unknown signing key", {}
        expected = hmac.new(secret, canonical_bundle_bytes(envelope),
                            hashlib.sha256).digest()
        if not hmac.compare_digest(expected, sig_bytes):
            return False, "invalid signature", {}
        return True, "", {"algorithm": "hmac-sha256", "key_id": key_id}
    return False, f"unsupported signature algorithm: {algorithm}", {}


def _as_int_positive(value, field: str) -> int:
    if isinstance(value, bool):
        raise _CatalogError(f"{field} must be a positive integer")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise _CatalogError(f"{field} must be a positive integer")
    if n <= 0 or (isinstance(value, float) and value != n):
        raise _CatalogError(f"{field} must be a positive integer")
    return n


def _strict_price(value):
    if value is None:
        return None, True
    if isinstance(value, bool):
        return None, False
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None, False
    if not math.isfinite(n) or n < 0:
        return None, False
    return n, True


_PRICE_KEYS = ("input", "output", "cache_read", "cache_write", "reasoning")


def _normalize_tiers(raw_tiers) -> tuple[list[dict], bool]:
    if raw_tiers is None:
        return [], True
    if not isinstance(raw_tiers, list):
        return [], False
    out: list[dict] = []
    for raw in raw_tiers:
        if not isinstance(raw, dict):
            return [], False
        unknown = set(raw) - _TIER_ALLOWED_KEYS
        if unknown:
            raise _CatalogError(
                f"unknown long-context tier key: "
                f"{sorted(str(k) for k in unknown)[0]}")
        threshold = None
        for key in ("threshold_tokens", "min_tokens", "from_tokens",
                    "context_threshold"):
            if key in raw and raw[key] is not None:
                try:
                    threshold = int(raw[key])
                except (TypeError, ValueError):
                    return [], False
                if isinstance(raw[key], bool) or threshold <= 0:
                    return [], False
                break
        if threshold is None:
            return [], False
        tier: dict = {"threshold_tokens": threshold}
        for key in _PRICE_KEYS:
            if key in raw and raw[key] is not None:
                val, ok = _strict_price(raw[key])
                if not ok:
                    return [], False
                if val is not None:
                    tier[key] = val
        out.append(tier)
    out.sort(key=lambda item: item["threshold_tokens"])
    return out, True


def _normalize_pricing(raw_pricing, entry: dict) -> dict:
    status_hint = entry.get("pricing_status") or entry.get("rate_status")
    if raw_pricing is None:
        status = str(status_hint or "absent").strip().lower()
        if status not in _PRICING_STATUSES:
            status = "invalid"
        return {"status": status, "verified": False,
                "currency": "USD", "unit": "per_mtok",
                "long_context_tiers": []}
    if not isinstance(raw_pricing, dict):
        return {"status": "invalid", "verified": False,
                "currency": "USD", "unit": "per_mtok",
                "long_context_tiers": []}
    unknown = set(raw_pricing) - _PRICING_ALLOWED_KEYS
    if unknown:
        raise _CatalogError(
            f"unknown pricing key: {sorted(str(k) for k in unknown)[0]}")
    status = str(raw_pricing.get("status") or status_hint or "absent")
    status = status.strip().lower()
    if status not in _PRICING_STATUSES:
        status = "invalid"
    verified_flag = raw_pricing.get("verified")
    if status == "verified" and verified_flag is False:
        status = "unverified"
    pricing: dict = {
        "status": status,
        "verified": status == "verified",
        "currency": str(raw_pricing.get("currency") or "USD").strip() or "USD",
        "unit": str(raw_pricing.get("unit") or "per_mtok").strip() or "per_mtok",
        "long_context_tiers": [],
    }
    tiers_raw = raw_pricing.get("long_context")
    if tiers_raw is None:
        tiers_raw = raw_pricing.get("tiers")
    tiers, tiers_ok = _normalize_tiers(tiers_raw)
    if not tiers_ok:
        status = "invalid"
    for key in _PRICE_KEYS:
        if key not in raw_pricing:
            continue
        val, ok = _strict_price(raw_pricing.get(key))
        if not ok:
            status = "invalid"
            break
        if val is not None:
            pricing[key] = val
    if status != "verified":
        for key in _PRICE_KEYS:
            pricing.pop(key, None)
        pricing["long_context_tiers"] = []
        pricing["status"] = status
        pricing["verified"] = False
        return pricing
    if not any(key in pricing for key in _PRICE_KEYS):
        pricing["status"] = "absent"
        pricing["verified"] = False
        pricing["long_context_tiers"] = []
        return pricing
    pricing["status"] = "verified"
    pricing["verified"] = True
    pricing["long_context_tiers"] = tiers
    return pricing


def _normalize_entry(raw: dict, *, default_effective: str,
                     default_verified: str) -> dict:
    if not isinstance(raw, dict):
        raise _CatalogError("catalog entry must be an object")
    unknown = set(raw) - _ENTRY_ALLOWED_KEYS
    if unknown:
        raise _CatalogError(
            f"unknown entry key: {sorted(str(k) for k in unknown)[0]}")
    provider = str(raw.get("provider") or "").strip().lower()
    model_id = str(raw.get("model_id") or "").strip()
    if not provider:
        raise _CatalogError("catalog entry missing provider")
    if not model_id:
        raise _CatalogError("catalog entry missing model_id")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in provider + model_id):
        raise _CatalogError("catalog entry contains control characters")
    aliases_raw = raw.get("aliases")
    aliases: list[str] = []
    if aliases_raw is not None:
        if not isinstance(aliases_raw, list):
            raise _CatalogError("entry aliases must be a list")
        for alias in aliases_raw:
            if not isinstance(alias, str):
                raise _CatalogError("entry alias must be a string")
            cleaned = alias.strip()
            if cleaned and cleaned not in aliases and cleaned != model_id:
                aliases.append(cleaned)
    deprecated_at = raw.get("deprecated_at")
    if deprecated_at is not None:
        if _parse_iso_date(deprecated_at) is None:
            raise _CatalogError("invalid deprecated_at date")
        deprecated_at = str(deprecated_at).strip()
    ctx = _int_pos(raw.get("context_tokens"))
    out_tok = _int_pos(raw.get("output_tokens"))
    entry_rev = raw.get("revision", 1)
    try:
        entry_rev_int = int(entry_rev) if not isinstance(entry_rev, bool) else 1
        if entry_rev_int <= 0:
            entry_rev_int = 1
    except (TypeError, ValueError):
        entry_rev_int = 1
    effective = str(raw.get("effective_date") or default_effective or "").strip()
    verified_at = str(raw.get("verified_at") or default_verified or "").strip()
    if effective and _parse_iso_date(effective) is None:
        raise _CatalogError("invalid entry effective_date")
    if verified_at and _parse_iso_date(verified_at) is None:
        raise _CatalogError("invalid entry verified_at")
    pricing = _normalize_pricing(raw.get("pricing"), raw)
    status = pricing["status"]
    return {
        "provider": provider,
        "endpoint": str(raw.get("endpoint") or "").strip(),
        "upstream": str(raw.get("upstream") or "").strip(),
        "model_id": model_id,
        "aliases": aliases,
        "revision": entry_rev_int,
        "context_tokens": ctx,
        "output_tokens": out_tok,
        "pricing": pricing,
        "pricing_status": status,
        "rate_status": status,
        "deprecated_at": deprecated_at,
        "source": str(raw.get("source") or "signed_catalog").strip(),
        "effective_date": effective,
        "verified_at": verified_at,
    }


def _normalize_catalog_or_raise(catalog: dict, *, now=None) -> dict:
    if not isinstance(catalog, dict):
        raise _CatalogError("catalog must be an object")
    unknown = set(catalog) - _CATALOG_ALLOWED_KEYS
    if unknown:
        raise _CatalogError(
            f"unknown catalog key: {sorted(str(k) for k in unknown)[0]}")
    if type(catalog.get("schema_version")) is not int \
            or catalog.get("schema_version") != SCHEMA_VERSION:
        raise _CatalogError("catalog schema_version must be integer 2")
    revision = _as_int_positive(catalog.get("revision"), "catalog revision")
    effective_date = str(catalog.get("effective_date") or "").strip()
    verified_at = str(catalog.get("verified_at") or "").strip()
    expires_raw = catalog.get("expires_at")
    expires_date = _parse_iso_date(expires_raw)
    if not expires_raw or expires_date is None:
        raise _CatalogError("catalog expires_at must be an ISO date")
    if effective_date and _parse_iso_date(effective_date) is None:
        raise _CatalogError("invalid catalog effective_date")
    if verified_at and _parse_iso_date(verified_at) is None:
        raise _CatalogError("invalid catalog verified_at")
    if expires_date < _now_date(now):
        raise _CatalogError("bundle expired")
    source = str(catalog.get("source") or "").strip()
    if not source:
        raise _CatalogError("catalog source is required")
    raw_entries = catalog.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise _CatalogError("catalog entries must be a non-empty list")
    if len(raw_entries) > 20000:
        raise _CatalogError("catalog has too many entries")
    entries: list[dict] = []
    seen_keys: dict[str, str] = {}
    for raw in raw_entries:
        entry = _normalize_entry(raw, default_effective=effective_date,
                                 default_verified=verified_at)
        key = f"{entry['provider']}|{normalize_model_id(entry['model_id'])}"
        if key in seen_keys:
            raise _CatalogError(f"duplicate catalog entry: {key}")
        seen_keys[key] = key
        entries.append(entry)
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": revision,
        "effective_date": effective_date,
        "verified_at": verified_at,
        "expires_at": str(expires_raw).strip(),
        "source": source,
        "entries": entries,
    }


_PROVIDER_INDEX_ALIASES = {
    "google": ("gemini",),
}


def _record_from_entry(entry: dict) -> dict:
    pricing = entry.get("pricing") or {}
    status = str(pricing.get("status") or entry.get("rate_status") or "absent")
    rec: dict = {
        "context_tokens": entry.get("context_tokens") or 0,
        "output_tokens": entry.get("output_tokens") or 0,
        "provider": entry.get("provider") or "",
        "endpoint": entry.get("endpoint") or "",
        "upstream": entry.get("upstream") or "",
        "model_id": entry.get("model_id") or "",
        "aliases": list(entry.get("aliases") or []),
        "revision": entry.get("revision"),
        "deprecated_at": entry.get("deprecated_at"),
        "source": "signed_catalog",
        "provenance": "signed_catalog",
        "effective_date": entry.get("effective_date") or "",
        "verified_at": entry.get("verified_at") or "",
        "pricing_status": status,
        "rate_status": status,
        "verified": status == "verified",
        "pricing": dict(pricing),
        "long_context_tiers": list(pricing.get("long_context_tiers") or []),
    }
    if status == "verified":
        mapping = (
            ("input", "price_input_per_mtok"),
            ("output", "price_output_per_mtok"),
            ("cache_read", "price_cached_per_mtok"),
            ("cache_write", "price_cache_write_per_mtok"),
            ("reasoning", "price_reasoning_per_mtok"),
        )
        for src_key, dst_key in mapping:
            if src_key in pricing and pricing[src_key] is not None:
                rec[dst_key] = pricing[src_key]
    return rec


def _build_index_from_catalog(catalog: dict) -> dict[str, dict]:
    """Build the lookup index with strict canonical/alias collision checks.

    Alias ownership is seeded from every canonical ``provider|model_id`` row
    (including provider aliases such as google/google-vertex/gemini) before
    any alias is inserted. Aliases colliding with a canonical key or another
    alias are refused. Endpoint-host fallback rows use ``setdefault`` so
    endpoint metadata can never hijack a canonical provider row.
    """
    prepared: list[dict] = []
    canonical_keys: set[str] = set()
    canonical_owners: dict[str, str] = {}
    for entry in catalog.get("entries") or []:
        rec = _record_from_entry(entry)
        provider = str(entry.get("provider") or "").lower()
        model_norm = normalize_model_id(entry.get("model_id") or "")
        if not provider or not model_norm:
            continue
        owner_key = f"{provider}|{model_norm}"
        providers_for_entry = [provider]
        for extra in _PROVIDER_INDEX_ALIASES.get(provider, ()):
            if extra not in providers_for_entry:
                providers_for_entry.append(extra)
        for prov in providers_for_entry:
            canonical = f"{prov}|{model_norm}"
            if canonical in canonical_owners and canonical_owners[canonical] != owner_key:
                raise _CatalogError(f"conflicting catalog entry: {canonical}")
            canonical_owners[canonical] = owner_key
            canonical_keys.add(canonical)
        endpoint_host = _host(entry.get("endpoint") or "")
        prepared.append({
            "entry": entry, "rec": rec, "provider": provider,
            "model_norm": model_norm, "owner_key": owner_key,
            "providers": providers_for_entry,
            "endpoint_host": endpoint_host,
        })

    index: dict[str, dict] = {}
    alias_owners: dict[str, str] = {}
    for item in prepared:
        rec = item["rec"]
        for prov in item["providers"]:
            key = f"{prov}|{item['model_norm']}"
            index[key] = dict(rec)

    for item in prepared:
        rec = item["rec"]
        provider = item["provider"]
        owner_key = item["owner_key"]
        providers_for_entry = item["providers"]
        endpoint_host = item["endpoint_host"]
        for alias in item["entry"].get("aliases") or []:
            alias_norm = normalize_model_id(alias)
            if not alias_norm:
                continue
            for prov in providers_for_entry:
                alias_key = f"{prov}|{alias_norm}"
                if alias_key in canonical_keys:
                    raise _CatalogError(
                        f"catalog alias collides with canonical key: {alias_key}")
                prev_owner = alias_owners.get(alias_key)
                if prev_owner is not None and prev_owner != owner_key:
                    raise _CatalogError(
                        f"conflicting catalog alias: {alias_key}")
                alias_owners[alias_key] = owner_key
                index[alias_key] = dict(rec)
            if endpoint_host:
                host_alias_key = f"{endpoint_host}|{alias_norm}"
                if host_alias_key not in canonical_keys:
                    index.setdefault(host_alias_key, dict(rec))
        if endpoint_host:
            host_key = f"{endpoint_host}|{item['model_norm']}"
            if host_key not in canonical_keys:
                index.setdefault(host_key, dict(rec))
    return index

def _catalog_digest(catalog: dict) -> str:
    try:
        raw = json.dumps(catalog, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False).encode("utf-8")
    except Exception:
        raw = repr(catalog).encode("utf-8", "replace")
    return hashlib.sha256(raw).hexdigest()


def _looks_like_v2_envelope(data) -> bool:
    return (isinstance(data, dict)
            and (data.get("schema_version") == SCHEMA_VERSION
                 or "catalog" in data or "signature" in data))


def _unsigned_cache_block_reason(now=None) -> tuple[str, str] | None:
    """Return ``(detail, error)`` when an unsigned v1 cache write must be
    refused because the active catalog is signed/pinned, else ``None``."""
    try:
        if pin_path().is_file():
            return (
                "signed_catalog_protected",
                f"refusing unsigned catalog overwrite: revision pin exists "
                f"at {pin_path()}",
            )
    except OSError:
        pass
    cpath = cache_path()
    try:
        if not cpath.is_file():
            return None
        if cpath.stat().st_size > MAX_BUNDLE_BYTES:
            return None
        data = json.loads(_read_text_shared(cpath))
    except (OSError, ValueError):
        return None
    if not _looks_like_v2_envelope(data):
        return None
    res = _verify_bundle_obj(data, now=now)
    if res.get("ok"):
        return (
            "signed_catalog_protected",
            "refusing unsigned catalog overwrite: active signed v2 "
            "snapshot would be downgraded",
        )
    # Even a corrupt/tampered v2 envelope must not silently become unsigned:
    # LKG/bundled recovery remains signed.
    return (
        "signed_catalog_protected",
        "refusing unsigned catalog overwrite: signed v2 catalog envelope "
        "is present",
    )


def _verify_bundle_obj(data, *, now=None) -> dict:
    try:
        if not isinstance(data, dict):
            raise _CatalogError("bundle must be a JSON object")
        _scan_forbidden_keys(data)
        extra = set(data) - _ENVELOPE_ALLOWED_KEYS
        if extra:
            raise _CatalogError(
                f"unexpected bundle key: {sorted(extra)[0]}")
        if type(data.get("schema_version")) is not int \
                or data.get("schema_version") != SCHEMA_VERSION:
            raise _CatalogError("bundle schema_version must be integer 2")
        catalog_raw = data.get("catalog")
        if not isinstance(catalog_raw, dict):
            raise _CatalogError("bundle catalog must be an object")
        sig_ok, sig_err, sig_meta = _verify_signature(data)
        if not sig_ok:
            raise _CatalogError(sig_err)
        catalog = _normalize_catalog_or_raise(catalog_raw, now=now)
        index = _build_index_from_catalog(catalog)
        return {
            "ok": True,
            "error": "",
            "catalog": catalog,
            "index": index,
            "envelope": data,
            "raw_catalog": catalog_raw,
            "signature": sig_meta,
            "key_id": sig_meta.get("key_id", ""),
            "algorithm": sig_meta.get("algorithm", ""),
            "catalog_digest": _catalog_digest(catalog),
        }
    except _CatalogError as exc:
        return {"ok": False, "error": str(exc), "catalog": {}, "index": {}}
    except Exception as exc:
        return {"ok": False,
                "error": f"invalid catalog bundle: {type(exc).__name__}: {exc}",
                "catalog": {}, "index": {}}


def verify_catalog_bundle(bundle, *, now=None) -> dict:
    """Verify signature/schema/policy boundary/expiry/size of a bundle.

    Accepts bundle JSON text/bytes or an envelope dict. Never raises; always
    returns a dict with ``ok`` and (on failure) ``error``.
    """
    parsed = _read_bundle_source(bundle, allow_file=False)
    if parsed[2]:
        return {"ok": False, "error": parsed[2], "catalog": {}, "index": {}}
    return _verify_bundle_obj(parsed[1], now=now)


def _read_bundle_source(value, *, allow_file: bool):
    """Return ``(raw_bytes, parsed_obj, error)`` for a bundle input."""
    raw = b""
    path = None
    if isinstance(value, dict):
        try:
            raw = _canonical_envelope_bytes(value)
        except (TypeError, ValueError) as exc:
            return b"", None, f"bundle is not JSON serializable: {exc}"
        if len(raw) > MAX_BUNDLE_BYTES:
            return b"", None, "bundle exceeds maximum size"
        return raw, value, ""
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if len(raw) > MAX_BUNDLE_BYTES:
            return b"", None, "bundle exceeds maximum size"
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            return b"", None, f"invalid catalog JSON: {exc}"
        return raw, obj, ""
    if isinstance(value, os.PathLike):
        path = Path(value)
        allow_file = True
    elif isinstance(value, str):
        stripped = value.lstrip()
        looks_like_path = (not stripped.startswith(("{", "["))
                           and "\n" not in value and len(value) < 4096)
        if allow_file and looks_like_path:
            path = Path(value).expanduser()
        else:
            raw = value.encode("utf-8")
            if len(raw) > MAX_BUNDLE_BYTES:
                return b"", None, "bundle exceeds maximum size"
            try:
                obj = json.loads(value)
            except Exception as exc:
                return b"", None, f"invalid catalog JSON: {exc}"
            return raw, obj, ""
    else:
        return b"", None, "unsupported bundle input type"
    if path is not None:
        try:
            if not path.is_file():
                return b"", None, f"bundle file not found: {path}"
            if path.stat().st_size > MAX_BUNDLE_BYTES:
                return b"", None, "bundle exceeds maximum size"
            raw = path.read_bytes()
        except OSError as exc:
            return b"", None, f"cannot read bundle file: {exc}"
        if len(raw) > MAX_BUNDLE_BYTES:
            return b"", None, "bundle exceeds maximum size"
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            return b"", None, f"invalid catalog JSON: {exc}"
        if isinstance(obj, dict) and not isinstance(obj.get("signature"), dict):
            for cand in (Path(str(path) + ".sig"), path.with_suffix(".sig")):
                if not cand.is_file():
                    continue
                try:
                    if cand.stat().st_size > MAX_SIGNATURE_BYTES:
                        return b"", None, "detached signature exceeds maximum size"
                    sig_text = cand.read_text(encoding="utf-8").strip()
                    if sig_text.startswith("{"):
                        sig = json.loads(sig_text)
                    else:
                        sig = {"algorithm": "ed25519",
                               "key_id": PINNED_KEY_ID,
                               "value": sig_text}
                except Exception:
                    break
                if isinstance(sig, dict):
                    obj["signature"] = sig
                break
        return raw, obj, ""
    return b"", None, "unsupported bundle input type"


def _cache_payload_from_verified(res: dict, *, now=None,
                                 active_kind: str = "cache",
                                 bundled: bool = False) -> dict:
    catalog = res.get("catalog") or {}
    ts = _now_timestamp(now)
    return {
        "fetched_at": ts,
        "index": res.get("index") or {},
        "source": "signed_catalog",
        "schema_version": SCHEMA_VERSION,
        "revision": catalog.get("revision"),
        "effective_date": catalog.get("effective_date") or "",
        "verified_at": catalog.get("verified_at") or "",
        "expires_at": catalog.get("expires_at") or "",
        "catalog_source": catalog.get("source") or "",
        "bundled": bool(bundled),
        "active_kind": active_kind,
        "signature_key_id": res.get("key_id") or "",
        "signature_algorithm": res.get("algorithm") or "",
        "signature_verified": True,
        "catalog_digest": res.get("catalog_digest") or "",
    }


def _read_signed_file(path: Path, *, now=None) -> dict | None:
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > MAX_BUNDLE_BYTES:
            return None
        raw = _read_text_shared(path)
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    res = _verify_bundle_obj(data, now=now)
    return res if res.get("ok") else None


def _read_bundled_verified(*, now=None) -> dict:
    path = bundled_snapshot_path()
    try:
        if not path.is_file():
            return {"ok": False, "error": "bundled catalog snapshot missing",
                    "catalog": {}, "index": {}}
        if path.stat().st_size > MAX_BUNDLE_BYTES:
            return {"ok": False, "error": "bundled catalog snapshot oversized",
                    "catalog": {}, "index": {}}
        data = json.loads(_read_text_shared(path))
    except (OSError, ValueError) as exc:
        return {"ok": False,
                "error": f"bundled catalog snapshot unreadable: {exc}",
                "catalog": {}, "index": {}}
    return _verify_bundle_obj(data, now=now)


def _bundled_cache(*, now=None) -> dict | None:
    res = _read_bundled_verified(now=now)
    if not res.get("ok"):
        return None
    return _cache_payload_from_verified(res, now=now, active_kind="bundled",
                                        bundled=True)


def _choose_signed_active(*, now=None) -> dict:
    errors: list[str] = []
    cache_file = cache_path()
    if cache_file.is_file():
        try:
            if cache_file.stat().st_size <= MAX_BUNDLE_BYTES:
                data = json.loads(_read_text_shared(cache_file))
                if _looks_like_v2_envelope(data):
                    res = _verify_bundle_obj(data, now=now)
                    if res.get("ok"):
                        return {"kind": "cache", "verified": res,
                                "path": str(cache_file), "error": ""}
                    errors.append(f"active cache: {res.get('error')}")
            else:
                errors.append("active cache: bundle exceeds maximum size")
        except (OSError, ValueError) as exc:
            errors.append(f"active cache: {exc}")
    lkg_file = lkg_path()
    if lkg_file.is_file():
        try:
            if lkg_file.stat().st_size <= MAX_BUNDLE_BYTES:
                data = json.loads(_read_text_shared(lkg_file))
                if _looks_like_v2_envelope(data):
                    res = _verify_bundle_obj(data, now=now)
                    if res.get("ok"):
                        return {"kind": "last_known_good", "verified": res,
                                "path": str(lkg_file),
                                "error": "; ".join(errors)}
                    errors.append(f"last-known-good: {res.get('error')}")
            else:
                errors.append("last-known-good: bundle exceeds maximum size")
        except (OSError, ValueError) as exc:
            errors.append(f"last-known-good: {exc}")
    res = _read_bundled_verified(now=now)
    if res.get("ok"):
        return {"kind": "bundled", "verified": res,
                "path": str(bundled_snapshot_path()),
                "error": "; ".join(errors)}
    errors.append(f"bundled: {res.get('error')}")
    return {"kind": "none", "verified": None, "path": "",
            "error": "; ".join(errors)}


# Serialize in-process catalog readers and atomic writers so a concurrent
# session read never holds the target file open across os.replace (Windows
# refuses to replace an open target; cross-process readers are covered by the
# bounded sharing-violation retry below).
_CATALOG_IO_LOCK = threading.RLock()


def _read_text_shared(path: Path) -> str:
    """Read a catalog file under the in-process I/O lock (UTF-8)."""
    with _CATALOG_IO_LOCK:
        return Path(path).read_bytes().decode("utf-8")


def _replace_with_windows_sharing_retry(
        tmp: str, dest: Path, *, attempts: int = 200,
        delay: float = 0.005) -> None:
    """Atomically replace ``dest``, retrying brief Windows sharing violations.

    POSIX ``rename`` succeeds even while another thread/process has the target
    open. Windows refuses the replace with WinError 5/32/33 while a concurrent
    session reader holds the catalog open; the reader closes it microseconds
    later, so bounded retries keep activation atomic without weakening the
    fail-closed write path.
    """
    for attempt in range(attempts):
        try:
            os.replace(tmp, dest)
            return
        except OSError as exc:
            winerr = getattr(exc, "winerror", None)
            if winerr in (5, 32, 33) and attempt + 1 < attempts:
                time.sleep(delay)
                continue
            raise


def _atomic_write_bytes(path: Path, data: bytes, *,
                        mode: int = 0o600) -> None:
    with _CATALOG_IO_LOCK:
        _atomic_write_bytes_unlocked(path, data, mode=mode)


def _atomic_write_bytes_unlocked(path: Path, data: bytes, *,
                                 mode: int = 0o600) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".",
                               suffix=".pedacito-tmp", dir=str(p.parent))
    try:
        try:
            os.fchmod(fd, mode)
        except (AttributeError, OSError):
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_windows_sharing_retry(tmp, p)
        try:
            dfd = os.open(str(p.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_pin_state() -> tuple[int | None, str]:
    path = pin_path()
    try:
        if not path.is_file():
            return None, ""
        raw = json.loads(_read_text_shared(path))
    except (OSError, ValueError) as exc:
        return None, f"pin file unreadable: {exc}"
    rev = None
    if isinstance(raw, dict):
        for key in ("pinned_revision", "pinned", "pin", "revision"):
            if key in raw and raw[key] is not None:
                rev = raw[key]
                break
    elif isinstance(raw, (int, str)):
        rev = raw
    if rev is None or rev == "":
        return None, ""
    try:
        n = int(rev)
        if n <= 0 or isinstance(rev, bool):
            raise ValueError
    except (TypeError, ValueError):
        return None, f"invalid pin revision: {rev!r}"
    return n, ""


def _known_snapshot_for_revision(rev: int, *, now=None) -> dict | None:
    active = _choose_signed_active(now=now)
    current = active.get("verified")
    if current and current.get("catalog", {}).get("revision") == rev:
        return {"source": active.get("kind"), "verified": current,
                "bytes": _canonical_envelope_bytes(current["envelope"])}
    lkg = _read_signed_file(lkg_path(), now=now)
    if lkg and lkg.get("catalog", {}).get("revision") == rev:
        return {"source": "last_known_good", "verified": lkg,
                "bytes": _canonical_envelope_bytes(lkg["envelope"])}
    bundled = _read_bundled_verified(now=now)
    if bundled.get("ok") and bundled.get("catalog", {}).get("revision") == rev:
        return {"source": "bundled", "verified": bundled,
                "bytes": _canonical_envelope_bytes(bundled["envelope"])}
    return None


def _activate_verified(res: dict, *, cfg=None, now=None,
                       update_lkg: bool = True) -> dict:
    try:
        envelope = res.get("envelope")
        if not isinstance(envelope, dict):
            return {"ok": False, "applied": False, "error": "invalid bundle"}
        catalog = res.get("catalog") or {}
        new_rev = int(catalog.get("revision") or 0)
        if new_rev <= 0:
            return {"ok": False, "applied": False,
                    "error": "invalid catalog revision"}
        pinned, pin_err = _read_pin_state()
        if pin_err:
            return {"ok": False, "applied": False, "error": pin_err,
                    "pinned": None}
        if pinned is not None and new_rev != pinned:
            return {
                "ok": False,
                "applied": False,
                "error": (f"catalog is pinned to revision {pinned}; "
                          f"refusing revision {new_rev}"),
                "pinned": pinned,
                "active_revision": pinned,
            }
        current = _choose_signed_active(now=now)
        current_ok = current.get("verified")
        base_rev = None
        if current_ok:
            base_rev = int(current_ok.get("catalog", {}).get("revision") or 0)
        if base_rev is not None:
            if new_rev < base_rev:
                return {
                    "ok": False,
                    "applied": False,
                    "error": (f"non-monotonic catalog revision {new_rev} "
                              f"< active revision {base_rev}"),
                    "from_revision": base_rev,
                    "to_revision": new_rev,
                }
            if new_rev == base_rev:
                old_digest = _catalog_digest(current_ok.get("catalog") or {})
                if old_digest != res.get("catalog_digest"):
                    return {
                        "ok": False,
                        "applied": False,
                        "error": (f"conflicting catalog content for "
                                  f"revision {new_rev}"),
                        "from_revision": base_rev,
                        "to_revision": new_rev,
                    }
                return {
                    "ok": True,
                    "applied": False,
                    "unchanged": True,
                    "from_revision": base_rev,
                    "to_revision": new_rev,
                    "active_revision": new_rev,
                    "pinned": pinned,
                    "path": str(cache_path()),
                    "lkg_path": str(lkg_path()),
                }
        new_bytes = _canonical_envelope_bytes(envelope)
        if update_lkg:
            try:
                if current_ok:
                    if current.get("kind") == "cache":
                        backup_bytes = cache_path().read_bytes()
                    else:
                        backup_bytes = _canonical_envelope_bytes(
                            current_ok["envelope"])
                else:
                    backup_bytes = _read_bundled_verified(
                        now=now).get("envelope")
                    if isinstance(backup_bytes, dict):
                        backup_bytes = _canonical_envelope_bytes(backup_bytes)
                    else:
                        backup_bytes = None
                if backup_bytes:
                    _atomic_write_bytes(lkg_path(), backup_bytes, mode=0o600)
            except OSError as exc:
                return {
                    "ok": False,
                    "applied": False,
                    "error": f"cannot write last-known-good backup: {exc}",
                    "from_revision": base_rev,
                    "to_revision": new_rev,
                }
        try:
            _atomic_write_bytes(cache_path(), new_bytes, mode=0o600)
        except OSError as exc:
            return {
                "ok": False,
                "applied": False,
                "error": f"cannot activate catalog snapshot: {exc}",
                "from_revision": base_rev,
                "to_revision": new_rev,
            }
        return {
            "ok": True,
            "applied": True,
            "unchanged": False,
            "from_revision": base_rev if base_rev is not None else 0,
            "to_revision": new_rev,
            "active_revision": new_rev,
            "pinned": pinned,
            "path": str(cache_path()),
            "lkg_path": str(lkg_path()),
            "key_id": res.get("key_id") or "",
            "algorithm": res.get("algorithm") or "",
        }
    except Exception as exc:
        return {"ok": False, "applied": False,
                "error": f"{type(exc).__name__}: {exc}"}


def _entry_key(entry: dict) -> str:
    return (f"{str(entry.get('provider') or '').lower()}|"
            f"{normalize_model_id(entry.get('model_id') or '')}")


def _pricing_brief(entry: dict) -> dict:
    pricing = entry.get("pricing") or {}
    out = {
        "status": pricing.get("status") or entry.get("rate_status") or "absent",
        "verified": bool(pricing.get("verified")),
    }
    for key in _PRICE_KEYS:
        if key in pricing:
            out[key] = pricing[key]
    tiers = pricing.get("long_context_tiers") or []
    if tiers:
        out["long_context_tiers"] = tiers
    return out


def _preview_diff(old_catalog: dict, new_catalog: dict) -> dict:
    old_entries = {_entry_key(e): e for e in (old_catalog.get("entries") or [])}
    new_entries = {_entry_key(e): e for e in (new_catalog.get("entries") or [])}
    old_keys = set(old_entries)
    new_keys = set(new_entries)
    added = sorted(new_keys - old_keys)
    removed = sorted(old_keys - new_keys)
    changed: list[str] = []
    pricing_changes: list[dict] = []
    for key in sorted(old_keys & new_keys):
        old_e = old_entries[key]
        new_e = new_entries[key]
        if (_catalog_digest(old_e) != _catalog_digest(new_e)):
            changed.append(key)
        old_p = _pricing_brief(old_e)
        new_p = _pricing_brief(new_e)
        if old_p != new_p:
            pricing_changes.append({
                "key": key,
                "provider": new_e.get("provider"),
                "model_id": new_e.get("model_id"),
                "old": old_p,
                "new": new_p,
            })
    new_aliases: set[str] = set()
    for e in new_entries.values():
        for alias in e.get("aliases") or []:
            new_aliases.add(normalize_model_id(alias))
    old_aliases: set[str] = set()
    for key, e in old_entries.items():
        for alias in e.get("aliases") or []:
            alias_norm = normalize_model_id(alias)
            if alias_norm:
                old_aliases.add(alias_norm)
    aliases_retired = sorted(old_aliases - new_aliases)
    aliases_added = sorted(new_aliases - old_aliases)
    return {
        "added": added,
        "changed": changed,
        "removed": removed,
        "aliases_retired": aliases_retired,
        "aliases_added": aliases_added,
        "pricing_changes": pricing_changes,
        "added_count": len(added),
        "changed_count": len(changed),
        "removed_count": len(removed),
    }


def _preview_verified(res: dict, *, cfg=None, now=None) -> dict:
    new_catalog = res.get("catalog") or {}
    active = _choose_signed_active(now=now)
    old_catalog = (active.get("verified") or {}).get("catalog") or {}
    from_rev = old_catalog.get("revision")
    to_rev = new_catalog.get("revision")
    pinned, _pin_err = _read_pin_state()
    monotonic = (from_rev is None or to_rev is None
                 or int(to_rev) > int(from_rev))
    pin_ok = pinned is None or int(to_rev) == int(pinned)
    diff = _preview_diff(old_catalog, new_catalog)
    out = {
        "ok": True,
        "from_revision": from_rev,
        "to_revision": to_rev,
        "active_revision": from_rev,
        "monotonic": monotonic,
        "pinned": pinned,
        "pin_allows": pin_ok,
        "schema_version": new_catalog.get("schema_version"),
        "source": new_catalog.get("source"),
        "effective_date": new_catalog.get("effective_date"),
        "verified_at": new_catalog.get("verified_at"),
        "expires_at": new_catalog.get("expires_at"),
        "entry_count": len(new_catalog.get("entries") or []),
        "key_id": res.get("key_id") or "",
        "algorithm": res.get("algorithm") or "",
        "catalog_digest": res.get("catalog_digest") or "",
        **diff,
    }
    return out


def preview_catalog_bundle(bundle_text_or_dict, cfg=None, *, now=None) -> dict:
    """Preview a signed bundle against the active snapshot without writing."""
    res = verify_catalog_bundle(bundle_text_or_dict, now=now)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error") or "invalid bundle",
                "applied": False}
    return _preview_verified(res, cfg=cfg, now=now)


def import_catalog_bundle(file_path_or_text, cfg=None, *, apply: bool = False,
                          preview: bool = False, now=None) -> dict:
    """Verify an offline bundle file/text; optionally preview or activate it
    atomically. Local-only (never network); never raises."""
    parsed = _read_bundle_source(file_path_or_text, allow_file=True)
    if parsed[2]:
        return {"ok": False, "applied": False,
                "error": parsed[2]}
    res = _verify_bundle_obj(parsed[1], now=now)
    if not res.get("ok"):
        return {"ok": False, "applied": False,
                "error": res.get("error") or "invalid bundle"}
    diff = _preview_verified(res, cfg=cfg, now=now)
    if preview or not apply:
        out = dict(diff)
        out["applied"] = False
        out["valid"] = True
        out["previewed"] = True
        return out
    act = _activate_verified(res, cfg=cfg, now=now)
    out = dict(diff)
    out.update(act)
    out["preview"] = diff
    out["valid"] = True
    if not act.get("ok"):
        out["applied"] = False
    return out


def apply_catalog_bundle(bundle_text_or_dict, cfg=None, *, now=None) -> dict:
    """Verify and atomically activate a signed catalog bundle."""
    return import_catalog_bundle(bundle_text_or_dict, cfg=cfg, apply=True,
                                 now=now)


def _validate_catalog_url(url: str) -> str:
    """Return an error string unless ``url`` is an allowed catalog URL.

    Remote endpoints must be HTTPS; plain HTTP is accepted only for local /
    loopback endpoints (using the existing local-endpoint predicate) so
    offline dogfooding against a loopback server works. Non-http(s) schemes
    such as file://, ftp:// and data:// are always refused before urlopen.
    """
    raw = str(url or "").strip()
    if not raw:
        return "no catalog bundle URL configured"
    try:
        parsed = urlparse(raw)
    except ValueError:
        return "invalid catalog URL"
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return f"unsupported catalog URL scheme: {scheme or '(none)'}"
    host = (parsed.hostname or "").lower()
    if not host:
        return "catalog URL missing host"
    if parsed.username is not None or parsed.password is not None:
        return "catalog URL must not embed credentials"
    if scheme == "http" and not is_local_base_url(raw):
        return "insecure catalog URL: https required for remote endpoints"
    return ""


def _fetch_bundle_text(url: str, timeout: float) -> tuple[str | None, str]:
    url_error = _validate_catalog_url(url)
    if url_error:
        return None, url_error
    try:
        with urlopen(url, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = getattr(resp, "code", 200)
            if status != 200:
                return None, f"HTTP {status}"
            data = resp.read(MAX_BUNDLE_BYTES + 1)
    except Exception as exc:
        return None, f"{type(exc).__name__}: {str(exc)[:200]}"
    if isinstance(data, str):
        data = data.encode("utf-8")
    if len(data) > MAX_BUNDLE_BYTES:
        return None, "bundle exceeds maximum size"
    try:
        return bytes(data).decode("utf-8"), ""
    except UnicodeDecodeError as exc:
        return None, f"bundle is not UTF-8: {exc}"


def check_catalog_update(cfg=None, *, url: str | None = None,
                         timeout: float = FETCH_TIMEOUT) -> dict:
    """Check a signed catalog bundle URL without activating it.

    Offline-safe: ``PEDACITO_OFFLINE`` or a disabled
    ``auto_refresh_model_catalog`` guarantees zero network I/O and returns
    ``{"ok": True, "offline": True, "checked": False, ...}``.
    """
    if not catalog_enabled(cfg):
        return {
            "ok": True,
            "offline": True,
            "checked": False,
            "skipped": True,
            "network": False,
            "update_available": False,
            "detail": "offline" if offline_env() else "disabled",
            "path": str(cache_path()),
        }
    target = str(url or "").strip()
    target_error = _validate_catalog_url(target)
    if target_error:
        return {
            "ok": False,
            "offline": False,
            "checked": False,
            "network": False,
            "update_available": False,
            "error": target_error,
            "path": str(cache_path()),
        }
    text, err = _fetch_bundle_text(target, timeout)
    if err:
        return {
            "ok": False,
            "offline": False,
            "checked": True,
            "network": True,
            "update_available": False,
            "error": err,
            "url": target,
            "path": str(cache_path()),
        }
    diff = preview_catalog_bundle(text, cfg=cfg)
    diff.update({
        "checked": True,
        "network": True,
        "offline": False,
        "url": target,
        "update_available": bool(
            diff.get("ok")
            and diff.get("monotonic")
            and diff.get("pin_allows")
            and (diff.get("from_revision") != diff.get("to_revision"))),
    })
    return diff


def apply_catalog_update(cfg=None, *, url: str | None = None,
                         timeout: float = FETCH_TIMEOUT, now=None) -> dict:
    """Fetch, verify and atomically activate a signed catalog update bundle."""
    if not catalog_enabled(cfg):
        return {
            "ok": False,
            "applied": False,
            "offline": True,
            "network": False,
            "detail": "offline" if offline_env() else "disabled",
            "path": str(cache_path()),
        }
    target = str(url or "").strip()
    target_error = _validate_catalog_url(target)
    if target_error:
        return {
            "ok": False,
            "applied": False,
            "offline": False,
            "network": False,
            "error": target_error,
            "path": str(cache_path()),
        }
    text, err = _fetch_bundle_text(target, timeout)
    if err:
        return {
            "ok": False,
            "applied": False,
            "offline": False,
            "network": True,
            "error": err,
            "url": target,
            "path": str(cache_path()),
        }
    result = import_catalog_bundle(text, cfg=cfg, apply=True, now=now)
    result.setdefault("url", target)
    result.setdefault("network", True)
    return result


def rollback_catalog(cfg=None, *, now=None) -> dict:
    """Roll the active signed snapshot back to the last-known-good backup."""
    lkg = _read_signed_file(lkg_path(), now=now)
    if lkg is None:
        return {"ok": False, "rolled_back": False,
                "error": "no valid last-known-good catalog snapshot",
                "lkg_path": str(lkg_path())}
    pinned, pin_err = _read_pin_state()
    if pin_err:
        return {"ok": False, "rolled_back": False, "error": pin_err}
    lkg_rev = int((lkg.get("catalog") or {}).get("revision") or 0)
    if pinned is not None and lkg_rev != pinned:
        return {
            "ok": False,
            "rolled_back": False,
            "error": (f"catalog is pinned to revision {pinned}; "
                      f"refusing rollback to {lkg_rev}"),
            "pinned": pinned,
        }
    active = _choose_signed_active(now=now)
    from_rev = (active.get("verified") or {}).get("catalog", {}).get("revision")
    data = _canonical_envelope_bytes(lkg["envelope"])
    try:
        _atomic_write_bytes(cache_path(), data, mode=0o600)
    except OSError as exc:
        return {"ok": False, "rolled_back": False,
                "error": f"cannot activate last-known-good snapshot: {exc}",
                "lkg_path": str(lkg_path())}
    return {
        "ok": True,
        "rolled_back": True,
        "from_revision": from_rev,
        "to_revision": lkg_rev,
        "active_revision": lkg_rev,
        "path": str(cache_path()),
        "lkg_path": str(lkg_path()),
        "pinned": pinned,
    }


def _restore_optional_file(path: Path, data: bytes | None) -> None:
    try:
        if data is None:
            if path.is_file():
                path.unlink()
        else:
            _atomic_write_bytes(path, data, mode=0o600)
    except OSError:
        pass


def pin_catalog_revision(rev, cfg=None, *, now=None) -> dict:
    """Pin the active signed catalog to a known revision (active/bundled/LKG).

    ``rev`` of None/""/"none"/"unpin" clears the pin. A pinned revision is
    respected by apply/rollback (different revisions are refused). When the
    pin selects a different known revision, the pin file is written before
    the active cache switches; the displaced valid active snapshot is saved
    as LKG, and any write failure restores the previous pin/LKG/active state.
    """
    if rev is None or (isinstance(rev, str)
                       and rev.strip().lower() in ("", "none", "unpin", "clear")):
        try:
            p = pin_path()
            if p.is_file():
                p.unlink()
        except OSError as exc:
            return {"ok": False, "error": f"cannot clear catalog pin: {exc}"}
        return {"ok": True, "pinned": None, "pinned_revision": None,
                "pin_path": str(pin_path())}
    try:
        if isinstance(rev, bool) or isinstance(rev, float):
            raise ValueError
        if isinstance(rev, int):
            rev_int = rev
        elif isinstance(rev, str):
            stripped = rev.strip()
            if not re.fullmatch(r"[0-9]+", stripped):
                raise ValueError
            rev_int = int(stripped)
        else:
            raise ValueError
        if rev_int <= 0:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        return {
            "ok": False,
            "error": (f"invalid catalog revision: {rev!r} "
                      "(expected a positive integer or digit string)"),
        }
    known = _known_snapshot_for_revision(rev_int, now=now)
    active = _choose_signed_active(now=now)
    active_res = active.get("verified")
    active_rev = (active_res or {}).get("catalog", {}).get(
        "revision")
    if known is None:
        known_revs = []
        if active_rev:
            known_revs.append(active_rev)
        lkg = _read_signed_file(lkg_path(), now=now)
        if lkg:
            lr = lkg.get("catalog", {}).get("revision")
            if lr and lr not in known_revs:
                known_revs.append(lr)
        bundled = _read_bundled_verified(now=now)
        if bundled.get("ok"):
            br = bundled.get("catalog", {}).get("revision")
            if br and br not in known_revs:
                known_revs.append(br)
        return {
            "ok": False,
            "error": f"unknown catalog revision: {rev_int}",
            "known_revisions": sorted(known_revs),
        }
    payload = {
        "schema_version": SCHEMA_VERSION,
        "pin": rev_int,
        "pinned_revision": rev_int,
        "revision": rev_int,
        "pinned_at": datetime.now(timezone.utc).replace(
            microsecond=0).isoformat(),
    }
    pin_bytes = json.dumps(payload, sort_keys=True,
                           separators=(",", ":")).encode("utf-8")
    try:
        prev_pin = pin_path().read_bytes() if pin_path().is_file() else None
    except OSError:
        prev_pin = None
    # 1) Write and validate the pin file BEFORE switching the active cache.
    try:
        _atomic_write_bytes(pin_path(), pin_bytes, mode=0o600)
    except OSError as exc:
        return {"ok": False, "error": f"cannot write catalog pin: {exc}"}
    activated = False
    active_kind = active.get("kind")
    if active_rev != rev_int or active_kind != "cache":
        # 2) Preserve the displaced valid active snapshot as LKG.
        try:
            prev_lkg = lkg_path().read_bytes() if lkg_path().is_file() else None
        except OSError:
            prev_lkg = None
        displaced: bytes | None = None
        if active_res:
            if active.get("kind") == "cache":
                try:
                    displaced = cache_path().read_bytes()
                except OSError:
                    displaced = _canonical_envelope_bytes(
                        active_res["envelope"])
            else:
                displaced = _canonical_envelope_bytes(
                    active_res["envelope"])
        if displaced and displaced != known["bytes"]:
            try:
                _atomic_write_bytes(lkg_path(), displaced, mode=0o600)
            except OSError as exc:
                _restore_optional_file(pin_path(), prev_pin)
                return {"ok": False,
                        "error": f"cannot preserve last-known-good before "
                                 f"pin switch: {exc}"}
        # 3) Switch the active cache to the verified pinned snapshot; on any
        # failure restore the previous pin, LKG and active cache state.
        try:
            _atomic_write_bytes(cache_path(), known["bytes"], mode=0o600)
            activated = True
        except OSError as exc:
            _restore_optional_file(lkg_path(), prev_lkg)
            _restore_optional_file(pin_path(), prev_pin)
            return {"ok": False,
                    "error": f"cannot activate pinned revision: {exc}"}
    return {
        "ok": True,
        "pinned": rev_int,
        "pinned_revision": rev_int,
        "active_revision": rev_int,
        "activated": activated,
        "pin_path": str(pin_path()),
        "path": str(cache_path()),
        "lkg_path": str(lkg_path()),
    }

def catalog_status(cfg=None, now=None) -> dict:
    """Read-only signed catalog status: active revision/source/dates, pin,
    cache/LKG paths, offline posture and any last validation error."""
    now_ts = _now_timestamp(now)
    active_state = _choose_signed_active(now=now_ts)
    active_res = active_state.get("verified") or {}
    cat = active_res.get("catalog") or {}
    active = {
        "revision": cat.get("revision"),
        "schema_version": cat.get("schema_version"),
        "effective_date": cat.get("effective_date") or "",
        "verified_at": cat.get("verified_at") or "",
        "expires_at": cat.get("expires_at") or "",
        "source": cat.get("source") or "",
        "entry_count": len(cat.get("entries") or []),
        "active_kind": active_state.get("kind") or "none",
        "path": active_state.get("path") or "",
        "key_id": active_res.get("key_id") or "",
        "algorithm": active_res.get("algorithm") or "",
        "signature_verified": bool(active_res.get("ok")),
        "catalog_digest": active_res.get("catalog_digest") or "",
    }
    pinned, pin_err = _read_pin_state()
    lkg = _read_signed_file(lkg_path(), now=now_ts)
    lkg_info = None
    if lkg:
        lcat = lkg.get("catalog") or {}
        lkg_info = {
            "revision": lcat.get("revision"),
            "schema_version": lcat.get("schema_version"),
            "effective_date": lcat.get("effective_date") or "",
            "verified_at": lcat.get("verified_at") or "",
            "source": lcat.get("source") or "",
            "entry_count": len(lcat.get("entries") or []),
            "key_id": lkg.get("key_id") or "",
        }
    legacy_cache = False
    try:
        cache_file = cache_path()
        if cache_file.is_file() and cache_file.stat().st_size <= MAX_BUNDLE_BYTES:
            raw_obj = json.loads(_read_text_shared(cache_file))
            if isinstance(raw_obj, dict) and not _looks_like_v2_envelope(raw_obj):
                legacy_cache = True
    except (OSError, ValueError):
        pass
    last_error = active_state.get("error") or pin_err
    return {
        "ok": bool(active_res.get("ok")),
        "active": active,
        "pinned": pinned,
        "pinned_revision": pinned,
        "pin_path": str(pin_path()),
        "cache_path": str(cache_path()),
        "lkg_path": str(lkg_path()),
        "bundled_path": str(bundled_snapshot_path()),
        "lkg": lkg_info,
        "legacy_cache": legacy_cache,
        "legacy_cache_path": str(cache_path()) if legacy_cache else "",
        "last_error": last_error,
        "offline": not catalog_enabled(cfg),
        "offline_env": offline_env(),
        "network_allowed": catalog_enabled(cfg),
        "max_bundle_bytes": MAX_BUNDLE_BYTES,
        "schema_version": SCHEMA_VERSION,
    }
