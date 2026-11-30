"""Runtime capability caches and persisted endpoint mode cache."""
import json
import threading
import time
_MODE_CACHE_TTL = 7 * 24 * 3600

def _mode_cache_key(base_url: str, model: str) -> str:
    return f"{base_url.rstrip('/')}|{model}"

def _load_mode_cache(base_url: str, model: str) -> bool | None:
    """Cached `_schema_supported` verdict, or None when absent/stale/corrupt."""
    try:
        from .. import config
        path = config.USER_CONFIG.parent / "server_modes.json"
        entry = json.loads(path.read_text(encoding="utf-8")).get(
            _mode_cache_key(base_url, model))
        if isinstance(entry, dict) and \
                isinstance(entry.get("schema_supported"), bool) and \
                time.time() - float(entry.get("ts", 0)) < _MODE_CACHE_TTL:
            return entry["schema_supported"]
    except Exception:
        pass
    return None

def _save_mode_cache(base_url: str, model: str, supported: bool) -> None:
    """Persist a probed verdict; an unwritable config dir never kills a run."""
    try:
        from .. import config, fileio
        path = config.USER_CONFIG.parent / "server_modes.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data[_mode_cache_key(base_url, model)] = {
            "schema_supported": supported, "ts": time.time()}
        fileio.write_bytes(path, json.dumps(data, indent=1).encode("utf-8"))
    except OSError:
        pass

_JSON_CAPS: dict[tuple[str, str], dict[str, bool]] = {}

_JSON_CAPS_LOCK = threading.Lock()

def _json_cap_key(base_url: str, model: str) -> tuple[str, str]:
    return (base_url.rstrip("/"), model)

def _json_caps(base_url: str, model: str) -> dict[str, bool]:
    """A copy of the {schema: bool, object: bool} tier table for an endpoint."""
    with _JSON_CAPS_LOCK:
        return dict(_JSON_CAPS.setdefault(
            _json_cap_key(base_url, model), {"schema": True, "object": True}))

def _deny_json_cap(base_url: str, model: str, tier: str) -> None:
    """Remember that this endpoint refused one structured-output tier."""
    with _JSON_CAPS_LOCK:
        _JSON_CAPS.setdefault(
            _json_cap_key(base_url, model),
            {"schema": True, "object": True})[tier] = False

_ACCEL_CAPS: dict[tuple[str, str], dict[str, bool]] = {}

_ACCEL_CAPS_LOCK = threading.Lock()

_ACCEL_CACHE_KEY = "cache_prompt"

_ACCEL_LOOKUP_KEY = "prompt_lookup_num_tokens"

def _accel_cap_key(base_url: str, model: str) -> tuple[str, str]:
    return (base_url.rstrip("/"), model)

def _accel_caps(base_url: str, model: str) -> dict[str, bool]:
    """A copy of the {cache: bool, lookup: bool} capability table for an endpoint."""
    with _ACCEL_CAPS_LOCK:
        return dict(_ACCEL_CAPS.setdefault(
            _accel_cap_key(base_url, model), {"cache": True, "lookup": True}))

def _deny_accel_cap(base_url: str, model: str, cap: str) -> None:
    """Remember that this endpoint refused one acceleration key."""
    with _ACCEL_CAPS_LOCK:
        _ACCEL_CAPS.setdefault(
            _accel_cap_key(base_url, model),
            {"cache": True, "lookup": True})[cap] = False

def runtime_capability_evidence(base_url: str, model: str) -> dict[str, bool]:
    """Read-only bridge from the live refusal tables to `providers`.

    Only *refusals* are evidence.  A missing entry means "not tried", not
    "supported", so the adapter never upgrades an unknown capability to True.
    Both locks are held briefly and copied, keeping the existing discipline.
    """
    with _JSON_CAPS_LOCK:
        json_caps = dict(_JSON_CAPS.get(_json_cap_key(base_url, model)) or {})
    with _ACCEL_CAPS_LOCK:
        accel_caps = dict(_ACCEL_CAPS.get(_accel_cap_key(base_url, model)) or {})
    from ..providers import (capabilities_from_accel_caps,
                            capabilities_from_json_caps)
    evidence: dict[str, bool] = {}
    evidence.update(capabilities_from_json_caps(json_caps))
    evidence.update(capabilities_from_accel_caps(accel_caps))
    return evidence

__all__ = ['_ACCEL_CACHE_KEY', '_ACCEL_CAPS', '_ACCEL_CAPS_LOCK', '_ACCEL_LOOKUP_KEY', '_JSON_CAPS', '_JSON_CAPS_LOCK', '_MODE_CACHE_TTL', '_accel_cap_key', '_accel_caps', '_deny_accel_cap', '_deny_json_cap', '_json_cap_key', '_json_caps', '_load_mode_cache', '_mode_cache_key', '_save_mode_cache', 'runtime_capability_evidence']
