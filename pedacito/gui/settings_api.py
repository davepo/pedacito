"""The GUI's settings endpoints: read, edit, and write Pedacito's config files.

Thin glue over `settings.py` (pure text patching) -- this module owns the file
system: which file is meant, backups, atomic writes, secrets, and the live
server probe used by "test connection".
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from .. import config as config_mod
from .. import config_editor
from .. import fileio
from .. import i18n
from .. import imagegen
from .. import isolation as _isolation
from .. import modelcard
from .. import providers
from .. import themes as themes_mod
from .._lazy import LazyModule
from ..config import USER_CONFIG, ConfigError
from ..config.schema import (
    CAPABILITY_PRESET_FIELDS,
    CAPABILITY_PRESET_DEFAULT,
    PROFILE_GROUPS,
    PROFILE_SORT_MODES,
    capability_preset_dicts,
    capability_preset_fields,
    capability_preset_state,
    normalize_capability_preset,
)
from . import settings
from .core import STATE

# `requests` is deferred to first use so importing this module never loads it.
requests = LazyModule("requests")

SECRET_MASK_KEYS = settings.SECRET_KEYS
_CONFIG_WRITE_LOCK = threading.Lock()
_PROFILE_PREFS_LOCK = threading.Lock()

_TIER_RANK = {
    "hosted": 5,
    "large": 4,
    "medium": 3,
    "small": 2,
    "tiny": 1,
}


def _profile_prefs_path() -> Path:
    return config_mod.USER_CONFIG.parent / "gui_profile_prefs.json"


def _default_profile_prefs() -> dict:
    return {
        "sort": {g: "manual" for g in PROFILE_GROUPS},
        "orders": {g: [] for g in PROFILE_GROUPS},
        "recently_used": {},
    }


def read_profile_prefs() -> dict:
    """Read profile grouping/sort/recent-use preferences from USER_CONFIG.parent."""
    path = _profile_prefs_path()
    out = _default_profile_prefs()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    if not isinstance(raw, dict):
        return out
    raw_sort = raw.get("sort")
    if isinstance(raw_sort, dict):
        for grp in PROFILE_GROUPS:
            val = str(raw_sort.get(grp) or "").strip().lower()
            if val in PROFILE_SORT_MODES:
                out["sort"][grp] = val
    raw_orders = raw.get("orders")
    if isinstance(raw_orders, dict):
        for grp in PROFILE_GROUPS:
            items = raw_orders.get(grp)
            if isinstance(items, list):
                seen: set[str] = set()
                cleaned: list[str] = []
                for item in items:
                    name = str(item or "").strip()
                    if name and name not in seen:
                        seen.add(name)
                        cleaned.append(name)
                out["orders"][grp] = cleaned
    raw_recent = raw.get("recently_used")
    if isinstance(raw_recent, dict):
        recent: dict[str, float] = {}
        for k, v in raw_recent.items():
            name = str(k or "").strip()
            if not name:
                continue
            try:
                ts = float(v)
            except (TypeError, ValueError):
                continue
            if ts > 0:
                recent[name] = ts
        out["recently_used"] = recent
    return out


@_isolation.owner_action
def _write_profile_prefs(prefs: dict) -> None:
    path = _profile_prefs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(prefs, indent=2, sort_keys=True).encode("utf-8")
    fileio.write_bytes(path, data)
    try:
        if os.name == "posix":
            os.chmod(path, 0o600)
    except OSError:
        pass


def record_profile_used(name: str, ts: float | None = None) -> None:
    """Record a profile's most-recent selection/run timestamp for `recently_used` sorting."""
    clean = str(name or "").strip()
    if not clean:
        return
    stamp = float(ts if ts is not None else time.time())
    with _PROFILE_PREFS_LOCK:
        prefs = read_profile_prefs()
        prefs["recently_used"][clean] = stamp
        try:
            _write_profile_prefs(prefs)
        except OSError:
            pass


def profile_provider_key(body: dict | None, base_url: str = "") -> str:
    """Canonical provider label for `provider_tier` sorting."""
    body = body if isinstance(body, dict) else {}
    prov = str(body.get("provider") or body.get("server_type") or "").strip().lower()
    if prov:
        return prov
    url = str(body.get("base_url") or base_url or "").strip()
    if not url:
        return ""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""
    for token in ("anthropic", "openai", "deepseek", "openrouter",
                  "groq", "mistral", "xai", "fireworks", "together"):
        if token in host:
            return token
    if "generativelanguage.googleapis.com" in host or "gemini" in host:
        return "gemini"
    if "dashscope" in host:
        return "qwen"
    if host in ("127.0.0.1", "localhost", "::1"):
        try:
            port = urlparse(url).port
        except ValueError:
            port = None
        if port == 11434:
            return "ollama"
        if port == 1234:
            return "lmstudio"
        if port == 8000:
            return "lemonade"
        return host
    return host


def sort_profile_entries(
    entries: list[dict],
    *,
    sort_mode: str = "manual",
    manual_order: list[str] | None = None,
    recently_used: dict[str, float] | None = None,
) -> list[dict]:
    """Deterministically sort a single group's profile entries."""
    mode = str(sort_mode or "manual").strip().lower()
    if mode not in PROFILE_SORT_MODES:
        mode = "manual"
    order_map = {n: idx for idx, n in enumerate(manual_order or [])}
    recent_map = recently_used or {}

    def _manual_key(item: dict, seq: int):
        so = item.get("sort_order")
        if isinstance(so, int) and not isinstance(so, bool) and so >= 0:
            return (0, so, seq, item["name"].lower(), item["name"])
        if item["name"] in order_map:
            return (1, order_map[item["name"]], seq, item["name"].lower(), item["name"])
        return (2, 0, item["name"].lower(), item["name"])

    def _key_for(pair: tuple[int, dict]):
        seq, item = pair
        name = str(item.get("name") or "")
        low = name.lower()
        if mode == "name":
            return (low, name)
        if mode == "provider_tier":
            pkey = str(item.get("provider_key") or "")
            trank = _TIER_RANK.get(str(item.get("tier") or "").strip().lower(), 0)
            return (0 if pkey else 1, pkey, -trank, low, name)
        if mode == "calibration_score":
            cal = bool(item.get("calibrated"))
            score = float(item.get("card_score") or 0.0)
            stale = 1 if item.get("calibrated_stale") else 0
            return (0 if cal else 1, -score, stale, low, name)
        if mode == "recently_used":
            ts = float(recent_map.get(name, 0.0) or 0.0)
            if ts <= 0.0 and item.get("active"):
                ts = 1.0
            return (-ts, 0 if item.get("active") else 1, low, name)
        return _manual_key(item, seq)

    return [dict(item) for _, item in sorted(enumerate(entries), key=_key_for)]


def organize_profiles(entries: list[dict], prefs: dict | None = None) -> dict:
    """Split entries into `local`, `hosted`, and `image` groups and sort each
    independently according to `prefs`."""
    prefs = prefs if isinstance(prefs, dict) else read_profile_prefs()
    sorts = prefs.get("sort") or {}
    orders = prefs.get("orders") or {}
    recent = prefs.get("recently_used") or {}
    buckets: dict[str, list[dict]] = {g: [] for g in PROFILE_GROUPS}
    for entry in entries or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        if entry.get("is_image_model"):
            buckets["image"].append(entry)
        elif entry.get("is_hosted"):
            buckets["hosted"].append(entry)
        else:
            buckets["local"].append(entry)
    sorted_groups = {
        grp: sort_profile_entries(
            buckets[grp],
            sort_mode=str(sorts.get(grp) or "manual"),
            manual_order=orders.get(grp) or [],
            recently_used=recent,
        )
        for grp in PROFILE_GROUPS
    }
    return {
        "sort": {grp: str(sorts.get(grp) or "manual") for grp in PROFILE_GROUPS},
        "orders": {grp: list(orders.get(grp) or []) for grp in PROFILE_GROUPS},
        "recently_used": dict(recent),
        "groups": sorted_groups,
        "group_names": {
            grp: [e["name"] for e in sorted_groups[grp]]
            for grp in PROFILE_GROUPS
        },
        "ordered_names": [
            e["name"]
            for grp in PROFILE_GROUPS
            for e in sorted_groups[grp]
        ],
    }


class RawConfigConflictError(Exception):
    """Raised when a raw TOML save targets a stale file revision (W091)."""

    def __init__(
        self,
        detail: str,
        *,
        expected_revision: str,
        current_revision: str,
        current_text: str,
        submitted_text: str,
    ) -> None:
        super().__init__(detail)
        self.expected_revision = expected_revision
        self.current_revision = current_revision
        self.current_text = current_text
        self.submitted_text = submitted_text


class ConfigRevisionConflictError(RawConfigConflictError, ConfigError):
    """Raised when a structured TOML edit targets a stale file revision.

    It is both a RawConfigConflictError (so the settings write route answers
    409 with revision comparison fields) and a ConfigError (so callers that
    only handle configuration errors still report the conflict cleanly)."""


def _config_revision(text: str, exists: bool) -> str:
    """Stable revision token over the exact on-disk TOML contents."""
    prefix = "1:" if exists else "0:"
    return hashlib.sha256((prefix + (text or "")).encode("utf-8")).hexdigest()


def config_path(which: str) -> Path:
    """The file an edit targets: the user config or the open project's."""
    if which == "user":
        return USER_CONFIG
    if which == "project":
        root = STATE.root
        if root is None:
            raise ConfigError("Open a project to edit its config.")
        return config_mod.find_project_config(root) or root / ".pedacito.toml"
    raise ConfigError(f"unknown config file {which!r}")


def _read_text(path: Path) -> str:
    try:
        # utf-8-sig drops a leading UTF-8 BOM (Notepad / PowerShell 5.1
        # `Set-Content -Encoding UTF8`), which tomllib rejects at 1:1.
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""


def _file_revision(path: Path) -> str:
    """Revision token of one config file's current on-disk contents."""
    try:
        exists = path.exists()
    except OSError:
        exists = False
    return _config_revision(_read_text(path), exists)


def _harden_user_paths() -> None:
    """Enforce the shared-machine permission floor (W071): ``0o700`` on the
    user config dir and state dir, ``0o600`` on ``config.toml`` and its
    ``.bak``. Never downgrades a more restrictive mode, and is a harmless
    no-op where ``os.chmod`` has no POSIX modes (Windows)."""
    for directory in (USER_CONFIG.parent, config_mod.USER_STATE_DIR):
        try:
            if directory.exists():
                os.chmod(directory, 0o700)
        except OSError:
            pass
    for path in (USER_CONFIG, Path(str(USER_CONFIG) + ".bak")):
        try:
            if path.exists():
                os.chmod(path, 0o600)
        except OSError:
            pass


@_isolation.owner_action
def _write_config_locked(path: Path, text: str) -> None:
    """Write one validated config file while the caller holds
    ``_CONFIG_WRITE_LOCK`` (backup + atomic replace + permission floor)."""
    if text.startswith(fileio.BOM):
        text = text[1:]
    settings.validate_text(text, str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            config_editor.write_config_backup(
                Path(str(path) + ".bak"), path.read_bytes())
        except OSError:
            pass
    fileio.write_bytes(path, text.encode("utf-8"))
    if path.resolve() == USER_CONFIG.resolve():
        _harden_user_paths()


def write_config(path: Path, text: str) -> None:
    """Validate, back up the old file as `<name>.bak`, and write atomically."""
    with _CONFIG_WRITE_LOCK:
        _write_config_locked(path, text)


def _check_config_revision(
    path: Path,
    current_text: str,
    expected_revision: str | None,
) -> None:
    """Raise ConfigRevisionConflictError when a supplied revision is stale.

    Must be called while holding ``_CONFIG_WRITE_LOCK`` so the comparison and
    the subsequent read-modify-write are one atomic step."""
    if expected_revision is None:
        return
    current_rev = _config_revision(current_text, path.exists())
    if str(expected_revision) != current_rev:
        raise ConfigRevisionConflictError(
            "The config file changed since you loaded it. Reload before "
            "saving.",
            expected_revision=str(expected_revision),
            current_revision=current_rev,
            current_text=settings.redact_secrets(current_text),
            submitted_text="",
        )


def _mask(body: dict) -> dict:
    out = dict(body)
    for key in SECRET_MASK_KEYS:
        if key in out:
            out[key] = ""
            out.setdefault("_secret_set", [])
            out["_secret_set"] = [*out["_secret_set"], key]
    return out


def file_info(which: str) -> dict:
    """One config file's state for the editor."""
    try:
        path = config_path(which)
    except ConfigError as e:
        return {"which": which, "available": False, "error": str(e)}
    text = _read_text(path)
    exists = path.exists()
    info = {"which": which, "available": True, "path": str(path),
            "exists": exists, "text": settings.redact_secrets(text),
            "revision": _config_revision(text, exists),
            "profiles": {}, "settings": {}, "error": ""}
    if text.strip():
        try:
            flat, profiles = settings.validate_text(text, str(path))
            info["settings"] = {
                k: (config_editor.redact_mcp_servers_dict(v)
                    if k == "mcp_servers" and isinstance(v, dict)
                    else (list(v) if isinstance(v, tuple) else v))
                for k, v in flat.items()
                if k not in SECRET_MASK_KEYS}
            info["settings_secret_set"] = [k for k in flat
                                           if k in SECRET_MASK_KEYS]
            info["profiles"] = {n: _mask(b) for n, b in profiles.items()}
        except ConfigError as e:
            info["error"] = str(e)
    if which == "project" and path.exists():
        info["trusted"] = config_mod.is_trusted(path)
        info["exec_fields"] = list(config_mod.EXEC_FIELDS)
    return info


def _merged_profile_view(cfg, out: dict):
    """The live config with every file-only profile layered in: the file
    bodies (project over user, per key) merged over the live profiles, so a
    profile that only exists in a file is judged by ITS model/base_url, not
    the default one. Shared by the specialty hints, the calibration badges,
    and the hosted-model checks."""
    import copy

    base = cfg if cfg is not None else config_mod.Config()
    file_profiles: dict = {}
    for which in ("user", "project"):      # project layer wins, per key
        for name, b in ((out.get(which) or {}).get("profiles") or {}).items():
            file_profiles.setdefault(name, {}).update(b or {})
    names = set(base.profiles or {}) | set(file_profiles)
    view = copy.copy(base)
    view.profiles = {n: dict((base.profiles or {}).get(n) or {})
                     for n in names}
    for n, b in file_profiles.items():
        view.profiles[n].update(b)
    return view


def _specialty_hints(cfg, out: dict) -> dict:
    """Per-profile specialty tags for the profile form: what the config sets
    explicitly, and what the model card / name heuristics detect."""
    from .. import roles
    view = _merged_profile_view(cfg, out)
    hints: dict = {}
    for name in sorted(view.profiles):
        body = view.profiles.get(name) or {}
        try:
            explicit = list(config_mod._coerce("specialties",
                                               body.get("specialties") or []))
        except ConfigError:
            explicit = []
        try:
            detected = list(roles.detected_specialties(view, name))
        except Exception:
            detected = []
        hints[name] = {"explicit": explicit, "detected": detected}
    return hints


def _calibration_map(cfg, out: dict) -> dict:
    """Per-profile calibration badges for Settings -> Profiles: the raw
    card's stamp (an expired card still reports stale) plus endpoint-based
    hosted-ness, so the row can say `Calibrated on ... (score: ...)` or
    `Not calibrated yet`, and hosted rows show the cloud badge instead."""
    from .. import modelcard
    view = _merged_profile_view(cfg, out)
    # The modelcard cache shares the inner dicts with other consumers.
    cal = {name: dict(meta) for name, meta in modelcard.calibration_map(view).items()}
    for name, meta in cal.items():
        body = view.profiles.get(name) or {}
        meta["specialties"] = [str(t) for t in (body.get("specialties") or [])]
        if meta.get("calibrated_stale") or meta.get("image_invalidated"):
            meta["card_choices"] = {}
            meta["image_ok"] = False
        if meta.get("is_image_model") and not (
            meta.get("calibrated") and meta.get("image_ok") is True
        ):
            meta.update(image_ok=False, image_latency_s=0.0, card_score=0.0)
    try:
        from .. import economy_benchmark as _econ_bench
        evidence = _econ_bench.load_benchmark_evidence(
            view, profiles=list(cal.keys()))
        for name, meta in cal.items():
            ev = evidence.get(name)
            if isinstance(ev, dict):
                ev_copy = dict(ev)
                ev_copy["label"] = _econ_bench.COST_BENCHMARK_LABEL
                meta["benchmark_efficiency"] = ev_copy
                meta["measured_benchmark_evidence"] = dict(ev_copy)
    except Exception:
        pass
    return cal


def _lora_adapters_map(cfg, out: dict) -> dict:
    """Per-profile locally discovered LoRA adapter options for Settings.

    Best-effort and bounded: scans configured local adapter directories and
    short-timeout GET-probes only local endpoints. Never raises and never
    delays the settings payload beyond a small shared deadline."""
    try:
        from .. import discovery as discovery_mod
        view = _merged_profile_view(cfg, out)
        names = sorted((view.profiles or {}).keys())
        active = str(getattr(view, "active_profile", "") or "")
        if active and active not in names:
            names.append(active)
        if not names:
            return {}
        root = getattr(STATE, "root", None)
        deadline = time.monotonic() + 1.5
        result: dict = {}
        for name in names:
            if time.monotonic() >= deadline:
                result[name] = []
                continue
            try:
                result[name] = discovery_mod.discover_lora_adapters_for_profile(
                    view, name, root=root, timeout=0.35, deadline=deadline)
            except Exception:
                result[name] = []
        return result
    except Exception:
        return {}


def hosted_profile_error(name: str) -> str:
    """The exact refusal text when `name` is a hosted provider profile,
    else "". Shared by the calibrate endpoint and the batch job so CLI and
    GUI refuse identically. The merged view covers file-only profiles."""
    from .. import modelcard, roles
    cfg = STATE.cfg
    view = _merged_profile_view(cfg, {"user": file_info("user"),
                                      "project": file_info("project")})
    try:
        hosted = roles.profile_is_hosted(view, name)
    except Exception:
        hosted = False
    if not hosted:
        return ""
    body = view.profiles.get(name) or {}
    model = body.get("model") or view.model or ""
    return modelcard.hosted_calibration_error(name, model)


def _thinking_specs(cfg, out: dict) -> dict:
    """Per-profile resolved ThinkingSpec map for Settings -> Profiles."""
    import copy
    from .. import thinking as thinking_mod
    from ..llm import thinking_wire

    view = _merged_profile_view(cfg, out)
    specs: dict = {}
    for name in sorted(view.profiles):
        body = view.profiles.get(name) or {}
        prof_cfg = copy.copy(view)
        for key in ("model", "base_url", "provider", "server_kind",
                    "thinking_level", "max_thinking_level",
                    "disable_thinking", "reasoning_effort", "thinking_suffix"):
            if key in body and body[key] is not None:
                try:
                    setattr(prof_cfg, key, body[key])
                except (AttributeError, TypeError, ValueError):
                    pass
        try:
            prof_cfg.active_profile = name
        except (AttributeError, TypeError, ValueError):
            pass
        raw_model = str(getattr(prof_cfg, "model", "") or "")
        clean_model, _ = thinking_mod.parse_inline_thinking(raw_model)
        model_id = clean_model or raw_model
        # A copied config can carry the active profile's card. Resolve only
        # this model's current card; an explicit empty mapping also prevents
        # the thinking resolver from falling back to an expired raw card.
        meta = (out.get("calibration") or {}).get(name) or {}
        card = {}
        if meta.get("calibrated") and not (
            meta.get("calibrated_stale") or meta.get("image_invalidated")
        ):
            try:
                loaded = modelcard.load(prof_cfg)
            except (OSError, ValueError, TypeError):
                loaded = None
            if loaded and not (loaded.get("calibrated_stale") or loaded.get("_requires_reprobe")):
                card = loaded
        spec = thinking_mod.resolve_thinking_spec(
            model_id,
            base_url=str(getattr(prof_cfg, "base_url", "") or ""),
            provider=str(getattr(prof_cfg, "provider", "") or ""),
            server_kind=str(getattr(prof_cfg, "server_kind", "") or ""),
            model_card=card,
            cfg=prof_cfg,
        )
        hint_level = spec.levels[0] if spec.levels and not spec.ui_hint else "default"
        wire = thinking_wire.build_thinking_wire_for_cfg(
            prof_cfg, level=hint_level, spec=spec,
        )
        specs[name] = {
            "mode": spec.mode,
            "levels": list(spec.levels),
            "options": list(spec.dropdown_options()),
            "default": spec.default,
            "supports_thinking": bool(spec.supports_thinking),
            "supports_off": bool(spec.supports_off),
            "wire_hint": spec.wire_hint,
            "ui_hint": str(spec.ui_hint or wire.ui_hint or ""),
            "verified": bool(spec.verified),
            "source": spec.source,
        }
    return specs


def _profile_org_entries(
    profiles_map: dict,
    cal_map: dict,
    *,
    active_profile: str = "",
    base_url_default: str = "",
    provider_default: str = "",
) -> list[dict]:
    entries: list[dict] = []
    for name, raw_body in (profiles_map or {}).items():
        body = raw_body if isinstance(raw_body, dict) else {}
        cal = cal_map.get(name) or {}
        base_url = str(body.get("base_url") or base_url_default or "")
        tier = str(body.get("tier") or "")
        if not tier:
            try:
                tier = str(config_mod._guess_tier(name, body) or "")
            except (AttributeError, TypeError, ValueError):
                tier = ""
        raw_so = body.get("sort_order")
        so = raw_so if isinstance(raw_so, int) and not isinstance(raw_so, bool) and raw_so >= 0 else None
        is_img = bool(cal.get("is_image_model") or str(body.get("modality") or "").strip().lower() == "image")
        is_hosted = bool(cal.get("is_hosted"))
        entries.append({
            "name": name,
            "model": str(body.get("model") or ""),
            "base_url": base_url,
            "provider": str(body.get("provider") or body.get("server_type") or provider_default or ""),
            "provider_key": profile_provider_key(body, base_url),
            "tier": tier,
            "is_hosted": is_hosted,
            "is_image_model": is_img,
            "calibrated": bool(cal.get("calibrated")),
            "calibrated_stale": bool(cal.get("calibrated_stale")),
            "card_score": float(cal.get("card_score") or 0.0),
            "benchmark_efficiency": cal.get("benchmark_efficiency"),
            "measured_benchmark_evidence": cal.get(
                "measured_benchmark_evidence"),
            "active": bool(active_profile and name == active_profile),
            "sort_order": so,
        })
    return entries


def _retarget_profile_prefs(old_name: str, new_name: str | None) -> None:
    """Rename or remove `old_name` in gui_profile_prefs.json."""
    with _PROFILE_PREFS_LOCK:
        prefs = read_profile_prefs()
        changed = False
        for grp in PROFILE_GROUPS:
            lst = prefs["orders"].get(grp) or []
            if old_name in lst:
                if new_name:
                    prefs["orders"][grp] = [new_name if x == old_name else x for x in lst]
                else:
                    prefs["orders"][grp] = [x for x in lst if x != old_name]
                changed = True
        recent = prefs["recently_used"]
        if old_name in recent:
            ts = recent.pop(old_name)
            if new_name:
                recent[new_name] = ts
            changed = True
        if changed:
            try:
                _write_profile_prefs(prefs)
            except OSError:
                pass


@_isolation.owner_action
def save_profile_order(
    which: str,
    *,
    group: str = "",
    sort_mode: str | None = None,
    order: list[str] | None = None,
    expected_revision: str | None = None,
) -> dict:
    """Persist per-group sort mode and/or manual profile ordering.

    Manual ordering writes `sort_order = <idx>` into each matching
    `[profiles.<name>]` table in `which` under `_CONFIG_WRITE_LOCK` with
    `expected_revision` CAS protection, and mirrors the preference in
    `gui_profile_prefs.json`."""
    grp = str(group or "").strip().lower()
    if grp and grp not in PROFILE_GROUPS:
        raise ConfigError(f"unknown profile group {group!r}")
    if sort_mode is not None:
        sm = str(sort_mode).strip().lower()
        if sm not in PROFILE_SORT_MODES:
            raise ConfigError(
                f"unknown sort_mode {sort_mode!r}; use one of: "
                + ", ".join(PROFILE_SORT_MODES))
    else:
        sm = None

    clean_order: list[str] | None = None
    if order is not None:
        if not isinstance(order, list):
            raise ConfigError("order must be a list of profile names")
        seen: set[str] = set()
        clean_order = []
        for item in order:
            nm = str(item or "").strip()
            if nm and nm not in seen:
                seen.add(nm)
                clean_order.append(nm)

    path = config_path(which)
    with _CONFIG_WRITE_LOCK:
        text = _read_text(path)
        if clean_order is not None:
            if not text and not path.exists() and which == "user":
                raise ConfigError("No user config file yet. Use \u201cCreate config\u201d first.")
            _check_config_revision(path, text, expected_revision)
            existing_names = set(settings.profile_names(text))
            updated = text
            for idx, nm in enumerate(clean_order):
                if nm in existing_names:
                    updated = settings.set_values(
                        updated, {"sort_order": idx}, profile=nm)
            if updated != text:
                _write_config_locked(path, updated)
        elif expected_revision is not None and path.exists():
            _check_config_revision(path, text, expected_revision)

    with _PROFILE_PREFS_LOCK:
        prefs = read_profile_prefs()
        target_grp = grp or "local"
        if sm is not None:
            prefs["sort"][target_grp] = sm
        if clean_order is not None:
            prefs["orders"][target_grp] = clean_order
            if sm is None:
                prefs["sort"][target_grp] = "manual"
        _write_profile_prefs(prefs)

    with STATE.lock:
        STATE._user_cfg_stamp = None
        STATE._user_raw_prefs = None
        STATE._global_cfg_stamp = None
    return payload()


def _persisted_capability_fields(settings_map) -> dict:
    """The five capability booleans present in one config file (None = unset)."""
    settings_map = settings_map if isinstance(settings_map, dict) else {}
    out: dict = {}
    for key in CAPABILITY_PRESET_FIELDS:
        value = settings_map.get(key)
        out[key] = bool(value) if isinstance(value, bool) else None
    return out


def _capability_preset_payload(eff_cfg, out: dict) -> dict:
    """Current preset + honest resolved/persisted views for GET /api/settings."""
    state = capability_preset_state(eff_cfg)
    user_settings = ((out.get("user") or {}).get("settings") or {})
    project_settings = ((out.get("project") or {}).get("settings") or {})
    persisted_layered: dict = {}
    for key in CAPABILITY_PRESET_FIELDS:
        if key in project_settings:
            value = project_settings.get(key)
        else:
            value = user_settings.get(key)
        persisted_layered[key] = bool(value) if isinstance(value, bool) else None
    state["persisted_fields"] = persisted_layered
    state["user_fields"] = _persisted_capability_fields(user_settings)
    state["project_fields"] = _persisted_capability_fields(project_settings)
    state["presets"] = capability_preset_dicts()
    state["default"] = CAPABILITY_PRESET_DEFAULT
    return state


@_isolation.owner_action
def apply_capability_preset(
    which: str = "user",
    preset: str = "",
    *,
    profile: str | None = None,
    expected_revision: str | None = None,
) -> dict:
    """Atomically apply a capability preset through the CAS-protected path.

    Synchronizes all five capability booleans via :func:`apply_changes` so a
    stale ``expected_revision`` raises the existing conflict error and the
    file is left untouched. Unknown presets raise ``ConfigError``.
    """
    canonical = normalize_capability_preset(preset)
    if not canonical:
        valid = ", ".join(p["id"] for p in capability_preset_dicts())
        raise ConfigError(
            f"Unknown capability preset {preset!r}; choose one of: {valid} "
            "(aliases: standard-coding, full-dev-browser).")
    fields = capability_preset_fields(canonical)
    assert fields is not None
    return apply_changes(
        which, profile or None, fields, [],
        expected_revision=expected_revision,
    )


def payload() -> dict:
    cfg = STATE.cfg
    project_opening = STATE.root is not None and cfg is None
    if cfg is None:
        # A GUI session can start with no project open, or `open_project` may
        # still be loading/indexing. Fall back to global config instead of
        # returning bare Config() defaults.
        try:
            cfg = STATE.global_config()
        except Exception:
            cfg = None
    from .. import personas as personas_mod

    eff_cfg = cfg if cfg is not None else config_mod.Config()
    lang = i18n.detect_lang(None, cfg)
    pack_id = personas_mod.effective_pack_id(eff_cfg)
    persona_packs = personas_mod.list_persona_packs(lang=lang)
    persona_labels = personas_mod.persona_labels_map(eff_cfg, lang=lang)
    out = {
        "ok": True,
        "schema": settings.schema(),
        # Universal settings must always carry a concrete effective value:
        # the open project's resolved one when there is a config, else the
        # built-in `Config()` defaults (a GUI session can start without a
        # project open, and the user file may not exist yet).
        "resolved": settings.resolved(eff_cfg),
        "active_profile": cfg.active_profile if cfg is not None else "",
        "persona_pack": pack_id,
        "persona_packs": persona_packs,
        "persona_labels": persona_labels,
        "picard_mode": bool(getattr(eff_cfg, "picard_mode", False)
                            or pack_id == "the_captain"),
        "show_update_reminder": (bool(getattr(cfg, "show_update_reminder", True))
                                 if cfg is not None else True),
        "tiers": list(config_mod.PRESET_TIERS),
        "user": file_info("user"),
        "project": file_info("project"),
        "user_config_path": str(USER_CONFIG),
        "project_open": STATE.root is not None,
        "project_opening": project_opening,
        "specialty_tags": [{"tag": t, "label": m["label"]}
                           for t, m in config_mod.SPECIALTIES.items()],
        "semantic_router": _semantic_router_status(cfg),
    }
    out["capability_preset"] = _capability_preset_payload(eff_cfg, out)
    out["capability_presets"] = list(out["capability_preset"]["presets"])
    out["specialty_hints"] = _specialty_hints(cfg, out)
    out["calibration"] = _calibration_map(cfg, out)
    out["lora_adapters"] = _lora_adapters_map(cfg, out)
    out["thinking_specs"] = _thinking_specs(cfg, out)
    prefs = read_profile_prefs()
    out["profile_prefs"] = prefs
    cal_map = out["calibration"]
    try:
        from .. import economy_benchmark as _econ_bench
        _bench_view = _merged_profile_view(cfg, out)
        _bench_ev = _econ_bench.load_benchmark_evidence(
            _bench_view, profiles=list(cal_map.keys()) + (
                [out["active_profile"]] if out.get("active_profile") else []))
        _latest = (max(_bench_ev.values(),
                       key=lambda e: str(e.get("measured_at") or ""))
                   if _bench_ev else None)
        _bench_bundle = {
            "label": _econ_bench.COST_BENCHMARK_LABEL,
            "profiles": _bench_ev,
            "latest": _latest,
        }
        if isinstance(_latest, dict):
            for _key in ("effective_multiplier", "measured_at",
                         "workload_suite", "simulated"):
                if _key in _latest:
                    _bench_bundle[_key] = _latest[_key]
        for _pname, _ev in _bench_ev.items():
            _bench_bundle.setdefault(_pname, _ev)
        out["measured_benchmark_evidence"] = _bench_bundle
        out["benchmark_evidence"] = _bench_bundle
    except Exception:
        out["measured_benchmark_evidence"] = {
            "label": "Measured benchmark evidence (not a settled invoice)",
            "profiles": {},
            "latest": None,
        }
        out["benchmark_evidence"] = out["measured_benchmark_evidence"]
    active_prof = out["active_profile"]
    merged_view = _merged_profile_view(cfg, out)
    profile_rates: dict = {}
    try:
        from .. import billing as billing_mod
        for name in sorted((merged_view.profiles or {})):
            try:
                profile_rates[name] = billing_mod.resolve_profile_rate_summary(
                    merged_view, name)
            except Exception:
                profile_rates[name] = None
    except Exception:
        profile_rates = {}
    out["profile_rates"] = profile_rates
    for which in ("user", "project"):
        finfo = out.get(which)
        if not isinstance(finfo, dict):
            continue
        profs = finfo.get("profiles")
        if isinstance(profs, dict):
            for pname, pbody in profs.items():
                if isinstance(pbody, dict) and pname in profile_rates:
                    pbody["profile_rates"] = profile_rates[pname]
        finfo["profile_rates"] = profile_rates

    def _attach_rates(entries: list) -> None:
        for entry in entries:
            if isinstance(entry, dict) and entry.get("name"):
                entry["profile_rates"] = profile_rates.get(entry["name"])

    merged_entries = _profile_org_entries(
        merged_view.profiles or {},
        cal_map,
        active_profile=active_prof,
        base_url_default=str(getattr(eff_cfg, "base_url", "") or ""),
        provider_default=str(getattr(eff_cfg, "provider", "") or ""),
    )
    _attach_rates(merged_entries)
    out["profile_organization"] = organize_profiles(merged_entries, prefs)
    for which in ("user", "project"):
        finfo = out.get(which)
        if isinstance(finfo, dict) and finfo.get("available"):
            f_entries = _profile_org_entries(
                finfo.get("profiles") or {},
                cal_map,
                active_profile=active_prof,
                base_url_default=str((finfo.get("settings") or {}).get("base_url")
                                     or getattr(eff_cfg, "base_url", "") or ""),
                provider_default=str((finfo.get("settings") or {}).get("provider")
                                     or getattr(eff_cfg, "provider", "") or ""),
            )
            _attach_rates(f_entries)
            finfo["profile_organization"] = organize_profiles(f_entries, prefs)
    return out


def _semantic_router_status(cfg) -> dict:
    """The optional CPU semantic router's settings and whether its package
    (`pedacito[router]`: model2vec + numpy) is importable. Never imports it."""
    from .. import semantic_router as semantic_router_mod
    base = config_mod.Config()
    src = cfg if cfg is not None else base
    try:
        threshold = float(getattr(src, "semantic_router_threshold",
                                  base.semantic_router_threshold))
    except (TypeError, ValueError):
        threshold = base.semantic_router_threshold
    return {
        "enabled": bool(getattr(src, "semantic_router_enabled", False)),
        "model": str(getattr(src, "semantic_router_model", "")
                     or semantic_router_mod.DEFAULT_ROUTER_MODEL),
        "threshold": min(1.0, max(0.0, threshold)),
        "backend": "model2vec",
        "router_available": bool(semantic_router_mod.router_available()),
        "models": list(semantic_router_mod.SUPPORTED_ROUTER_MODELS),
        "install_hint": "pip install 'pedacito[router]'",
    }


def _validated_model_id(value: str) -> str:
    model = value.strip() if isinstance(value, str) else ""
    if (not model or model.lower() in {"model-id", "model id", "?"}
            or model.lower().startswith(("http://", "https://"))
            or re.search(r"[\x00-\x1f\x7f]", model)):
        raise ConfigError("Enter the model ID as reported by the server.")
    return model


def _changes_clean(changes: dict) -> dict:
    """Drop an empty secret (the form leaves it blank to mean 'unchanged')."""
    cleaned = {k: v for k, v in changes.items()
               if not (k in SECRET_MASK_KEYS and v in ("", None))}
    if "model" in cleaned:
        cleaned["model"] = _validated_model_id(cleaned["model"])
    return cleaned


@_isolation.owner_action
def apply_changes(which: str, profile: str | None, changes: dict,
                  removes: list[str],
                  expected_revision: str | None = None) -> dict:
    from .. import personas as personas_mod

    path = config_path(which)
    cleaned = _changes_clean(changes)
    if not profile:
        if "persona_pack" in cleaned:
            try:
                pack_val = personas_mod.validate_persona_pack_id(
                    cleaned["persona_pack"], allow_default=True)
                if pack_val != personas_mod.DEFAULT_PACK_ID:
                    personas_mod.load_persona_pack(pack_val)
            except personas_mod.PersonaPackError as exc:
                raise ConfigError(str(exc)) from exc
            cleaned["persona_pack"] = pack_val
            if "picard_mode" not in cleaned:
                cleaned["picard_mode"] = (pack_val == "the_captain")
        elif "picard_mode" in cleaned:
            cleaned["persona_pack"] = (
                "the_captain" if bool(cleaned["picard_mode"]) else "default"
            )
    with _CONFIG_WRITE_LOCK:
        text = _read_text(path)
        if not text and not path.exists() and which == "user":
            raise ConfigError("No user config file yet. Use \u201cCreate config\u201d "
                              "first.")
        _check_config_revision(path, text, expected_revision)
        new = settings.set_values(text, cleaned, removes,
                                  profile=profile or None)
        _write_config_locked(path, new)
    if which == "user" and not profile and "gui_high_contrast" in cleaned:
        themes_mod.set_high_contrast(bool(cleaned["gui_high_contrast"]))
    with STATE.lock:
        STATE._user_cfg_stamp = None
        STATE._user_raw_prefs = None
        STATE._global_cfg_stamp = None
        if STATE.cfg is not None and not profile:
            for k in ("picard_mode", "show_update_reminder", "gui_high_contrast"):
                if k in cleaned:
                    setattr(STATE.cfg, k, bool(cleaned[k]))
                elif k in removes:
                    setattr(STATE.cfg, k, getattr(config_mod.Config(), k))
            cap_changed = False
            for k in CAPABILITY_PRESET_FIELDS:
                if k in cleaned:
                    setattr(STATE.cfg, k, bool(cleaned[k]))
                    cap_changed = True
                elif k in removes:
                    setattr(STATE.cfg, k,
                            getattr(config_mod.Config(), k, False))
                    cap_changed = True
            if cap_changed and not isinstance(
                    getattr(STATE.cfg, "sources", None), dict):
                STATE.cfg.sources = {}
            if cap_changed:
                for k in CAPABILITY_PRESET_FIELDS:
                    if k in cleaned or k in removes:
                        STATE.cfg.sources[k] = f"{which} config"
            if "persona_pack" in cleaned:
                STATE.cfg.persona_pack = str(cleaned["persona_pack"])
                STATE.cfg.sources = dict(getattr(STATE.cfg, "sources", {}) or {})
                STATE.cfg.sources["persona_pack"] = "user config"
                if "picard_mode" not in cleaned:
                    STATE.cfg.picard_mode = (STATE.cfg.persona_pack == "the_captain")
            elif "persona_pack" in removes:
                STATE.cfg.persona_pack = config_mod.Config().persona_pack
                if "picard_mode" not in cleaned:
                    STATE.cfg.picard_mode = False
    return payload()


@_isolation.owner_action
def profile_action(which: str, action: str, name: str, values: dict,
                   source: str = "",
                   expected_revision: str | None = None) -> dict:
    path = config_path(which)
    with _CONFIG_WRITE_LOCK:
        text = _read_text(path)
        _check_config_revision(path, text, expected_revision)
        if action == "create":
            new = settings.add_profile(text, name, _changes_clean(values))
        elif action == "delete":
            new = settings.remove_profile(text, name)
        elif action == "duplicate":
            body = settings.profile_body(text, source)
            if not body and source not in settings.profile_names(text):
                raise ConfigError(f"no profile named '{source}'")
            body.pop("sort_order", None)
            new = settings.add_profile(text, name, body)
        else:
            raise ConfigError(f"unknown profile action {action!r}")
        _write_config_locked(path, new)
    if action == "delete":
        _retarget_profile_prefs(name, None)
        with STATE.lock:
            was_selected = (
                STATE.profile_request == name
                or (STATE.cfg is not None
                    and STATE.cfg.active_profile == name)
            )
            if STATE.profile_request == name:
                STATE.profile_request = ""
            STATE._user_cfg_stamp = None
            STATE._user_raw_prefs = None
            STATE._global_cfg_stamp = None
        if was_selected:
            return reload_state_config(profile=None)
    return payload()


@_isolation.owner_action
def rename_profile(which: str, old_name: str, new_name: str,
                   expected_revision: str | None = None) -> dict:
    """Rename `[profiles.OLD]` to `[profiles.NEW]` in place (comments and
    every other key survive), retarget `default_profile` and `roles`
    references, and reload STATE so the header dropdown and the settings
    payload show the new name at once."""
    old_name = str(old_name or "").strip()
    raw_new = str(new_name or "").strip()
    new_name = _sanitize_profile_name(raw_new)
    # version dots never fail a rename either (`qwen3.8` -> `qwen3_8`), but a
    # truly wrong human name (an org `path/`) is refused, like the import.
    if not new_name or not PROFILE_NAME_RE.fullmatch(new_name):
        raise ConfigError(
            f"profile name {raw_new!r} must use letters, digits, '-' and "
            "'_' (starting with a letter or digit, max "
            f"{_MAX_PROFILE_NAME} characters)")
    path = config_path(which)
    with _CONFIG_WRITE_LOCK:
        text = _read_text(path)
        _check_config_revision(path, text, expected_revision)
        known = config_editor.profile_names(text)
        if old_name not in known:
            raise ConfigError(f"no profile named '{old_name}' in this file")
        if new_name == old_name:
            raise ConfigError(f"the profile is already named '{old_name}'")
        if new_name in known:
            raise ConfigError(f"a profile named '{new_name}' already exists")
        _write_config_locked(
            path, config_editor.rename_profile(text, old_name, new_name))
    _retarget_profile_prefs(old_name, new_name)
    # Keep the selection following the renamed profile: an explicit
    # user-chosen profile (STATE.profile_request) or the active one.
    with STATE.lock:
        requested = STATE.profile_request
        active = STATE.cfg.active_profile if STATE.cfg is not None else ""
    target = new_name if (requested == old_name or active == old_name) else None
    out = reload_state_config(profile=target)
    out["renamed"] = {"from": old_name, "to": new_name}
    out["profiles"] = sorted(set((out["user"].get("profiles") or {}))
                             | set((out["project"].get("profiles") or {})))
    return out


@_isolation.owner_action
def save_raw(
    which: str,
    text: str,
    expected_revision: str | None = None,
    force: bool = False,
) -> dict:
    """Save the raw editor's text. The view ships secrets masked as
    `***REDACTED***`; a save that still carries the sentinel restores the
    stored key (like the profile form's empty secret field), so editing any
    other line never wipes -- or leaks -- the API key.

    When ``expected_revision`` is provided (and ``force`` is False), the
    revision is verified under ``_CONFIG_WRITE_LOCK`` BEFORE restoring
    secrets; a stale write raises :class:`RawConfigConflictError` with a
    redacted comparison and leaves the file untouched (W091)."""
    path = config_path(which)
    if text.startswith(fileio.BOM):
        text = text[1:]
    with _CONFIG_WRITE_LOCK:
        current_raw = _read_text(path)
        current_rev = _config_revision(current_raw, path.exists())
        if expected_revision is not None and not force:
            if str(expected_revision) != current_rev:
                raise RawConfigConflictError(
                    "The config file changed since you loaded it. Review the "
                    "current file vs. your unsaved edits before overwriting.",
                    expected_revision=str(expected_revision),
                    current_revision=current_rev,
                    current_text=settings.redact_secrets(current_raw),
                    submitted_text=settings.redact_secrets(text),
                )
        restored = settings.restore_secrets(text, current_raw)
        settings.validate_text(restored, str(path))
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            try:
                config_editor.write_config_backup(
                    Path(str(path) + ".bak"), path.read_bytes())
            except OSError:
                pass
        fileio.write_bytes(path, restored.encode("utf-8"))
        if path.resolve() == USER_CONFIG.resolve():
            _harden_user_paths()
    with STATE.lock:
        STATE._user_cfg_stamp = None
        STATE._user_raw_prefs = None
        STATE._global_cfg_stamp = None
        STATE._global_cfg = None
        STATE._user_cfg = None
    return payload()


def _finalize_first_run_workspace() -> None:
    """Ensure workspace scaffolding (.git/info/exclude, .pedacitoignore) and
    clear stale first-run `vram_gb` bootstrap errors once config is valid."""
    from .. import workspace as workspace_mod

    def _mentions_vram(value: object) -> bool:
        return "vram_gb" in str(value if value is not None else "").lower()

    def _failure_mentions_vram(failure: object) -> bool:
        if not isinstance(failure, dict):
            return False
        return any(_mentions_vram(failure.get(key))
                   for key in ("error", "detail", "summary"))

    with STATE.lock:
        root = STATE.root
        if _mentions_vram(STATE.error):
            STATE.error = ""
        if isinstance(STATE.last_job_done, dict) and _mentions_vram(
                STATE.last_job_done.get("error")):
            STATE.last_job_done = None
            STATE.last_job_terminal_status = ""
        if isinstance(getattr(STATE, "messages", None), list):
            kept_live = [
                m for m in STATE.messages
                if not (_mentions_vram((m or {}).get("text"))
                        and str((m or {}).get("role") or "") in ("system", "error"))
            ]
            if len(kept_live) != len(STATE.messages):
                STATE.messages[:] = kept_live
        cleared_state_failure = False
        state_failure = getattr(STATE, "last_turn_failure", None)
        if _failure_mentions_vram(state_failure):
            STATE.last_turn_failure = None
            cleared_state_failure = True
        rec = STATE.threads.get(STATE.thread_id) if isinstance(STATE.threads, dict) else None
        thread_dirty = False
        if isinstance(rec, dict) and isinstance(rec.get("messages"), list):
            kept = [
                m for m in rec["messages"]
                if not (_mentions_vram((m or {}).get("text"))
                        and str((m or {}).get("role") or "") in ("system", "error"))
            ]
            if len(kept) != len(rec["messages"]):
                rec["messages"] = kept
                thread_dirty = True
        if isinstance(rec, dict):
            rec_failure = rec.get("last_turn_failure")
            if _failure_mentions_vram(rec_failure) or (
                    cleared_state_failure and rec_failure is not None):
                rec["last_turn_failure"] = None
                thread_dirty = True
            if thread_dirty:
                STATE.save_active_thread(force=True)
    if root is not None:
        try:
            cfg = STATE.global_config()
            workspace_mod.ensure(
                Path(root),
                bool(getattr(cfg, "manage_gitignore", True)),
                bool(getattr(cfg, "create_ignore_file", True)),
            )
        except Exception:
            pass


def create_user_config(base_url: str, model: str, vram_gb) -> dict:
    if USER_CONFIG.exists():
        raise ConfigError(f"{USER_CONFIG} already exists.")
    model = _validated_model_id(model)
    if _url_origin(base_url) is None:
        raise ConfigError("Server URL must use http or https.")
    try:
        vram = int(vram_gb) if vram_gb not in (None, "") else None
    except (TypeError, ValueError):
        raise ConfigError("vram_gb must be a whole number of gigabytes.")
    write_config(USER_CONFIG, settings.new_user_config(base_url, model, vram))
    with STATE.lock:
        STATE._user_cfg_stamp = None
        STATE._user_raw_prefs = None
        STATE._global_cfg_stamp = None
        STATE._global_cfg = None
        STATE._user_cfg = None
    _finalize_first_run_workspace()
    return payload()


def create_hosted_config(
    base_url: str,
    model: str,
    provider: str,
    api_key_env: str = "",
    api_key_ref: str = "",
    *,
    api_key: str = "",
    preset_id: str = "",
    credential_id: str = "",
    verify: bool = False,
) -> dict:
    """GUI first-run Hosted Provider onboarding (GUI-01 / N2): atomically
    verify (when requested), stage a named credential slot in the OS keyring
    if ``api_key`` is supplied, and write ``USER_CONFIG`` with a hosted
    model-named profile WITHOUT ``vram_gb``. A plaintext key is never written
    to ``config.toml``, and any failure rolls back this attempt's staged
    credential and leaves no blocking ``config.toml``."""
    from .. import secrets_store

    if USER_CONFIG.exists():
        raise ConfigError(f"{USER_CONFIG} already exists.")
    base_url = str(base_url or "").strip()
    model = _validated_model_id(model)
    provider = str(provider or "").strip()
    api_key_env = str(api_key_env or "").strip()
    api_key_ref = str(api_key_ref or "").strip()
    api_key = str(api_key or "").strip()
    preset_id = str(preset_id or "").strip().lower()
    if _url_origin(base_url) is None:
        raise ConfigError("Provider base URL must use http or https.")

    cred_id = ""
    if api_key:
        cred_id = str(credential_id or "").strip() or (
            f"{preset_id or provider or 'custom'}:first_run"
        )
        if not _CREDENTIAL_ID_RE.fullmatch(cred_id) \
                or ".." in cred_id or "/" in cred_id or "\\" in cred_id:
            raise ConfigError(
                "credential id must use letters, digits, '.', '_', ':', '+', "
                "'-' (max 128 characters)")
        api_key_ref = cred_id
        api_key_env = ""

    if verify:
        probe = probe_provider({
            "preset_id": preset_id or "custom",
            "base_url": base_url,
            "api_key": api_key,
            "api_key_env": api_key_env,
            "file": "user",
        })
        if not probe.get("ok"):
            raise ConfigError(
                str(probe.get("error") or "the provider rejected the key"))
        offered = {row["id"] for row in probe.get("models", []) if row.get("id")}
        if offered and _clean_model_id(model) not in offered:
            raise ConfigError("The provider did not report that model ID. "
                              "Check the model name before saving.")

    extra: dict = {}
    if provider:
        extra["provider"] = provider
    if api_key_env:
        extra["api_key_env"] = api_key_env
    elif api_key_ref:
        extra["api_key_ref"] = api_key_ref
    text, _profile_name = config_editor.starter_config_text(
        base_url, model, tier="hosted", vram_gb=None, extra=extra,
        template=config_mod.TEMPLATE)

    if api_key:
        spec = {
            "provider": provider or preset_id or "custom",
            "label": "First-run hosted key",
            "billing_mode": "payg",
            "api_key_keyring": secrets_store.credential_keyring_account(cred_id),
        }
        text = config_editor._set_table_values(text, ("credentials", cred_id), spec)
        settings.validate_text(text, str(USER_CONFIG))
        try:
            account = secrets_store.store_named_credential(cred_id, api_key)
        except secrets_store.SecretStoreError as exc:
            raise ConfigError(
                f"Could not store the key in the OS keyring: {exc}. Install "
                "`pedacito[keyring]` or use an environment variable instead."
            ) from exc
        if account != spec["api_key_keyring"]:
            spec["api_key_keyring"] = account
            text = config_editor._set_table_values(
                text, ("credentials", cred_id), spec)
        try:
            write_config(USER_CONFIG, text)
        except Exception:
            try:
                secrets_store.delete_named_credential(cred_id)
            except Exception:
                pass
            try:
                if USER_CONFIG.exists():
                    USER_CONFIG.unlink()
            except OSError:
                pass
            raise
    else:
        write_config(USER_CONFIG, text)

    with STATE.lock:
        STATE._user_cfg_stamp = None
        STATE._user_raw_prefs = None
        STATE._global_cfg_stamp = None
        STATE._global_cfg = None
        STATE._user_cfg = None
    _finalize_first_run_workspace()
    return payload()


@_isolation.owner_action
def trust_project_config() -> dict:
    path = config_path("project")
    if not path.exists():
        raise ConfigError("This project has no config file to trust.")
    config_mod.trust_project(path)
    return payload()


def _url_origin(url: str) -> tuple[str, str, int] | None:
    """Return `(scheme, hostname, port)` for an http(s) URL, else None."""
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, parsed.hostname.lower(), port)


def _resolve_profile_key(body: dict, fallback_flat: dict | None = None) -> str:
    """Resolve an API key from a profile table (and optional universal table),
    honouring ``api_key_env``, ``api_key_keyring``, and ``keyring:...``."""
    from .. import secrets_store
    for src, allow_inline in ((body or {}, True), (fallback_flat or {}, fallback_flat is not None)):
        if not src:
            continue
        env = str(src.get("api_key_env") or "").strip()
        if env:
            val = os.environ.get(env, "")
            if val:
                return val
        kr_ref = str(src.get("api_key_keyring") or "").strip()
        raw_key = str(src.get("api_key") or "")
        if kr_ref or secrets_store.is_keyring_ref(raw_key):
            val = secrets_store.resolve_api_key(
                api_key=raw_key, api_key_env="", api_key_keyring=kr_ref)
            if val:
                return val
        elif allow_inline and raw_key:
            return raw_key
    return ""


def _stored_api_key(which: str, profile: str, probe_url: str = "") -> str:
    probe_origin = _url_origin(probe_url) if probe_url else None
    try:
        text = _read_text(config_path(which))
        body = settings.profile_body(text, profile) if profile else {}
        flat, _ = settings.validate_text(text)
        if body.get("api_key") or body.get("api_key_keyring") or body.get("api_key_env"):
            stored_url = body.get("base_url") or flat.get("base_url") or ""
            if probe_origin is None or _url_origin(stored_url) == probe_origin:
                return _resolve_profile_key(body)
            return ""
        if flat.get("api_key") or flat.get("api_key_keyring") or flat.get("api_key_env"):
            stored_url = ((body.get("base_url") if profile else "")
                          or flat.get("base_url") or "")
            if probe_origin is None or _url_origin(stored_url) == probe_origin:
                return _resolve_profile_key(flat)
        return ""
    except (ConfigError, OSError):
        return ""


def probe_server(base_url: str, api_key: str, which: str = "user",
                 profile: str = "") -> dict:
    """List the models a server reports (the "test connection" button)."""
    base_url = (base_url or "").strip()
    if not base_url:
        return {"ok": False, "error": "Enter the server URL first."}
    probe_origin = _url_origin(base_url)
    if probe_origin is None:
        return {"ok": False, "error": "Server URL must use http or https."}
    if not api_key:
        api_key = _stored_api_key(which, profile, base_url)
        if not api_key and STATE.cfg is not None and STATE.cfg.api_key:
            if _url_origin(getattr(STATE.cfg, "base_url", "")) == probe_origin:
                api_key = STATE.cfg.api_key
    try:
        r = requests.get(base_url.rstrip("/") + "/models",
                         headers=_probe_headers("", base_url, api_key),
                         timeout=8)
        r.raise_for_status()
        payload = r.json()
        raw_items = (payload if isinstance(payload, list) else
                     (payload.get("data") or payload.get("models") or []))
        ids = sorted({
            _clean_model_id(m.get("id") or m.get("name") or "?")
            for m in raw_items if isinstance(m, dict)
        })
    except (ImportError, ModuleNotFoundError) as e:
        return {
            "ok": False,
            "error": (
                f"HTTP client dependency missing ({e}). "
                "Install the required runtime dependencies (`pip install requests`) "
                "and retry."
            ),
        }
    except Exception as e:
        cls = type(e).__name__
        if cls in ("ConnectionError", "ConnectTimeout", "NewConnectionError") \
                or "ConnectionError" in cls or "NewConnectionError" in str(e):
            return {
                "ok": False,
                "error": (
                    f"Could not connect to {base_url}. "
                    "Start your local model server (e.g. LM Studio on :1234, "
                    "Ollama on :11434, Lemonade on :8000, or llama-server on "
                    ":8080), verify the Server URL, or click Find servers."
                ),
                "recovery": [
                    "Start your local model server or verify the Server URL and port.",
                    "Click Find servers (or run `pdc models scan`) to detect running local servers.",
                    "Or switch to Hosted API provider if you want to use a cloud API key.",
                ],
            }
        if cls in ("Timeout", "ReadTimeout") or "Timeout" in cls:
            return {
                "ok": False,
                "error": (
                    f"Timed out connecting to {base_url} after 8s. "
                    "Check that the server is running and responsive, or verify the Server URL."
                ),
                "recovery": [
                    "Check that the server is running and not blocked by a firewall.",
                    "Verify the Server URL and port, or click Find servers.",
                ],
            }
        resp = getattr(e, "response", None)
        status_code = getattr(resp, "status_code", None)
        if status_code in (401, 403):
            return {
                "ok": False,
                "error": (
                    f"Authentication failed (HTTP {status_code}) at {base_url}. "
                    "Check your API key or environment variable."
                ),
            }
        if status_code == 404:
            return {
                "ok": False,
                "error": (
                    f"Endpoint not found (HTTP 404) at {base_url}/models. "
                    "Check that the Server URL includes /v1 if required."
                ),
            }
        if status_code is not None:
            return {
                "ok": False,
                "error": (
                    f"Server at {base_url} returned HTTP {status_code}. "
                    "Check the server status and URL."
                ),
            }
        return {
            "ok": False,
            "error": (
                f"Could not reach {base_url} ({cls}). "
                "Verify the Server URL and that the server is running, or click Find servers."
            ),
        }
    return {"ok": True, "models": ids}


def _endpoint_auth(flat: dict, profiles: dict) -> dict:
    """Per-server Authorization headers for a discovery scan.

    A profile's own `api_key`/`api_key_env` is attached to that profile's
    endpoint only; a profile that points at the universal endpoint may inherit
    `[universal]`'s key. Keys never cross origins, so scanning several local
    servers cannot leak one server's credential to another. Strata/Avalon also
    accept their conventional environment variables when the profile labels
    itself as one of those runtimes. Returns `{normalized_url: headers}` for
    `discovery.discover_servers(auth=...)` and `describe_models(auth=...)`.
    """
    from .. import discovery, secrets_store

    flat_url = str(flat.get("base_url") or "")

    def key_for(body: dict, fallback: bool) -> str:
        raw_key = str(body.get("api_key") or "")
        kr_ref = str(body.get("api_key_keyring") or "")
        env = str(body.get("api_key_env") or "")
        key = os.environ.get(env, "") if env else ""
        if not key and (kr_ref or secrets_store.is_keyring_ref(raw_key)):
            key = secrets_store.resolve_api_key(
                api_key=raw_key, api_key_env="", api_key_keyring=kr_ref)
        if not key:
            key = raw_key
        if not key and str(body.get("provider") or "").lower() in (
                "strata", "avalon", "local-moe", "local_moe", "localmoe"):
            for env in ("STRATA_API_KEY", "AVALON_API_KEY"):
                key = os.environ.get(env, "") or key
        if not key and fallback:
            raw_flat = str(flat.get("api_key") or "")
            kr_flat = str(flat.get("api_key_keyring") or "")
            env = str(flat.get("api_key_env") or "")
            key = os.environ.get(env, "") if env else ""
            if not key and (kr_flat or secrets_store.is_keyring_ref(raw_flat)):
                key = secrets_store.resolve_api_key(
                    api_key=raw_flat, api_key_env="", api_key_keyring=kr_flat)
            if not key:
                key = raw_flat
        return key

    auth: dict[str, dict] = {}
    for body in (profiles or {}).values():
        if not isinstance(body, dict):
            continue
        base = str(body.get("base_url") or flat_url or "")
        if not base:
            continue
        same_origin = bool(flat_url) and _url_origin(base) == _url_origin(flat_url)
        key = key_for(body, same_origin)
        if key:
            auth[discovery.normalize_url(base)] = {
                "Authorization": f"Bearer {key}"}
    if flat_url:
        key = key_for(flat, False)
        if key:
            auth.setdefault(discovery.normalize_url(flat_url),
                            {"Authorization": f"Bearer {key}"})
    return auth


def list_profiles() -> dict:
    """The profiles table (identity + measured scores + recommendations) for
    the settings page, from the same renderer the CLI uses."""
    from .. import profiles as profiles_mod
    cfg = STATE.cfg if STATE.cfg is not None else config_mod.Config()
    rows = profiles_mod.list_profiles(cfg)
    return {"profiles": rows, "recommendations": profiles_mod.recommend(rows)}


def _user_scan_config() -> tuple[dict, dict]:
    """The user config's flat settings and profile bodies for a scan."""
    try:
        return settings.validate_text(_read_text(config_path("user")))
    except ConfigError:
        return {}, {}


def _scan_profile_urls(flat: dict, profiles: dict) -> list[str]:
    """Every server URL the user config already names, deduplicated."""
    urls = [flat.get("base_url")] if flat.get("base_url") else []
    urls += [body.get("base_url") for body in (profiles or {}).values()
             if isinstance(body, dict) and body.get("base_url")]
    return list(dict.fromkeys(str(u) for u in urls if u))


def scan_servers() -> dict:
    """Discover servers and list each one's models with metadata (loaded,
    size, context, embedding/too-big already dropped).

    Existing profiles are probed too, with their own API key: a Strata server
    behind a key is not invisible just because it listens on a custom port or
    its OpenAI listing rejects an unauthenticated probe."""
    from .. import discovery
    flat, profiles = _user_scan_config()
    auth = _endpoint_auth(flat, profiles)
    servers = []
    seen: set[str] = set()
    for label, base_url, _ids in discovery.discover_servers(
            timeout=1.5, profile_urls=_scan_profile_urls(flat, profiles),
            auth=auth):
        key = _norm_url(base_url)
        if key in seen:
            continue          # the same server spelled two ways: probe once
        seen.add(key)
        mem = discovery.detected_hardware_memory()
        rows = discovery.describe_models(
            base_url, auth=auth, vram_gb=int(mem.get("vram_gb") or 0),
            ram_gb=float(mem.get("ram_gb") or 0.0),
            include_install_status=True)
        for row in rows:
            if isinstance(row, dict):
                discovery.annotate_model_record(
                    row, installed=True,
                    vram_gb=mem.get("vram_gb") or 0,
                    ram_gb=mem.get("ram_gb") or 0)
        servers.append({"label": label, "base_url": base_url,
                        "models": rows})
    return {"servers": servers}


# --- reset to baseline defaults ------------------------------------------------

# The sections of the baseline file: (section, blurb, (key, extra-comment)).
# Values always come from the built-in Config() defaults -- the recommended
# pre-configuration for small local models (reasoning-first steps, the brief
# edit plan, the incremental edit loop, tight read/gather budgets).
_BASELINE_SECTIONS = (
    ("universal", "Connection, generation, and shared defaults.", (
        ("base_url", "the model server; import real servers from Settings \u2192 Model Discovery & Profiles"),
        ("model", "the model id exactly as the server reports it"),
        ("json_mode", '"schema" for llama.cpp-based servers, "object" for hosted APIs'),
        ("tool_mode", '"grammar" (schema-constrained steps) or "native" (the model\'s tool calls)'),
        ("temperature", None),
        ("temperature_answer", "cool (not greedy) answers: escape repetition loops, still copy SEARCH text exactly"),
        ("timeout", None),
        ("load_wait_seconds", None),
        ("context_tokens", "fallback window; the server\'s real length wins with auto_detect_context"),
        ("reserve_tokens", None),
        ("auto_fit", None),
        ("auto_detect_context", None),
    )),
    ("agent", "Agent-loop budgets, tuned for small local models.", (
        ("max_steps", "0 = no lookup cap; the budgets below and the model\'s `done` bound it"),
        ("max_total_model_calls", "hard ceiling on model calls per task"),
        ("max_no_progress_steps", "ends gather after this many fruitless steps"),
        ("max_read_tokens", "token budget for one read during gather"),
        ("max_read_lines", None),
        ("max_gathered_chars", None),
        ("read_skeleton", None),
        ("max_rehydration_rounds", None),
        ("step_reasoning_first", "state the reason before picking the action"),
        ("edit_plan_brief", "1-3 lines naming the file, the lines, and why"),
        ("incremental_edit_loop", "one symbol per verified micro-loop"),
        ("repair_rounds", None),
        ("post_edit_check", None),
        ("auto_repair_rounds", None),
        ("auto_smoke", None),
        ("use_model_card", "let `pedacito calibrate` pick the remaining defaults"),
    )),
    ("editing", "Editing and workspace behaviour.", (
        ("backup", None),
        ("log_sessions", None),
        ("allow_git", None),
        ("manage_gitignore", None),
        ("create_ignore_file", None),
    )),
)


def _detected_local_vram_gb(default: int = 8) -> int:
    """Whole GB of VRAM on this machine's largest local GPU, or `default` when
    no GPU is detected (e.g. headless CI / CPU-only box)."""
    try:
        from .. import profiler
        snap = profiler.snapshot()
        vram = snap.get("vram") or {}
        cards = vram.get("cards") or []
        gb = max((float(c.get("total_gb") or 0) for c in cards),
                 default=float(vram.get("total_gb") or 0))
        whole = int(round(gb))
        return whole if whole >= 1 else default
    except Exception:
        return default


def baseline_text() -> str:
    """The clean baseline config.toml text: recommended Config() defaults,
    no model profiles and no per-role assignments."""
    cfg = config_mod.Config()
    lines = [
        "# Pedacito baseline configuration.",
        "#",
        "# \"Reset to Baseline\" restored the recommended defaults for small",
        "# local models and removed every saved profile and per-role model",
        "# assignment. The previous file was kept next to this one as a",
        "# config.toml.reset.<timestamp>.bak copy.",
        "#",
        "# Next step: open Settings \u2192 Model Discovery & Profiles and scan your",
        "# local servers (or run `pedacito models scan`), then import the models",
        "# you use. Every setting is documented in `pedacito config --reference`.",
    ]
    for section, blurb, keys in _BASELINE_SECTIONS:
        lines.append("")
        lines.append(f"[{section}]")
        lines.append(f"# {blurb}")
        if section == "universal":
            vram = _detected_local_vram_gb(8)
            lines.append(f"vram_gb = {vram}   # whole GB of VRAM on the model machine;"
                         " auto_fit sizes the window from it (hosted APIs ignore it)")
        for key, note in keys:
            value = getattr(cfg, key)
            if value is None:
                continue  # TOML has no null: unset lets the card/default decide
            tail = f"   # {note}" if note else ""
            lines.append(f"{key} = {settings.literal(value)}{tail}")
    lines.append("")
    return "\n".join(lines)


@_isolation.owner_action
def reset_to_baseline() -> dict:
    """Back the user config up with a timestamp, wipe all profiles and role
    assignments, and restore the recommended baseline defaults."""
    path = config_path("user")
    backup = ""
    text = baseline_text()
    settings.validate_text(text, str(path))
    with _CONFIG_WRITE_LOCK:
        if path.exists():
            stamp = time.strftime("%Y%m%d-%H%M%S")
            bp = Path(f"{path}.reset.{stamp}.bak")
            config_editor.write_config_backup(bp, path.read_bytes())
            backup = str(bp)
        path.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(path, text.encode("utf-8"))
        if path.resolve() == USER_CONFIG.resolve():
            _harden_user_paths()
    out = reload_state_config()
    out["backup"] = backup
    return out


# --- GUI theme ------------------------------------------------------------------

@_isolation.owner_action
def save_theme(name: str,
               expected_revision: str | None = None) -> dict:
    """Persist `gui_theme` in the user config and reflect it in the live
    theme state only. Purely cosmetic, so nothing is reloaded or restarted and
    live `STATE.client`/`STATE.agent` are never swapped (safe mid-job). When no
    user config exists yet it is created from the starter template first, so
    a project-less GUI session still remembers the choice."""
    name = str(name or "").strip().lower()
    themes = list(config_mod._ENUM_FIELDS["gui_theme"])
    if name not in themes:
        raise ConfigError(f"unknown theme {name!r}. Use one of: "
                          + ", ".join(themes))
    with _CONFIG_WRITE_LOCK:
        created = not USER_CONFIG.exists()
        current_text = _read_text(USER_CONFIG)
        _check_config_revision(USER_CONFIG, current_text, expected_revision)
        text = current_text if not created else config_mod.TEMPLATE
        _write_config_locked(
            USER_CONFIG, settings.set_values(text, {"gui_theme": name}))
        revision = _file_revision(USER_CONFIG)
    with STATE.lock:
        if STATE.cfg is not None:
            STATE.cfg.gui_theme = name
        if STATE._user_cfg is not None:
            STATE._user_cfg.gui_theme = name
        if STATE._global_cfg is not None:
            STATE._global_cfg.gui_theme = name
        STATE._user_cfg_stamp = None
        STATE._user_raw_prefs = None
        STATE._global_cfg_stamp = None
    # gui_theme is the single source for a built-in scheme; themes.json mirrors
    # it so the TUI's `/theme` and the GUI agree on the same palette name.
    try:
        themes_mod.set_active_theme(name)
    except (ValueError, OSError):
        pass
    return {"gui_theme": name, "themes": themes, "persisted": True,
            "created": created, "revision": revision}


@_isolation.owner_action
def save_high_contrast(on: bool) -> dict:
    """Persist `gui_high_contrast` in the user config and the shared
    `themes.json` flag, so the TUI follows the same toggle. Cosmetic: nothing
    is reloaded or restarted."""
    value = bool(on)
    created = not USER_CONFIG.exists()
    text = _read_text(USER_CONFIG) if not created else config_mod.TEMPLATE
    with _CONFIG_WRITE_LOCK:
        _write_config_locked(
            USER_CONFIG,
            settings.set_values(text, {"gui_high_contrast": value}))
        revision = _file_revision(USER_CONFIG)
    with STATE.lock:
        for cfg in (STATE.cfg, STATE._user_cfg, STATE._global_cfg):
            if cfg is not None:
                cfg.gui_high_contrast = value
        STATE._user_cfg_stamp = None
        STATE._user_raw_prefs = None
        STATE._global_cfg_stamp = None
    themes_mod.set_high_contrast(value)
    return {"gui_high_contrast": value, "persisted": True, "created": created,
            "revision": revision}


@_isolation.owner_action
def save_language(lang: str) -> dict:
    """Persist `language` in the user config and reflect it in the live
    language state only. Purely UI/cosmetic, so nothing is reloaded or
    restarted and live `STATE.client`/`STATE.agent` are never swapped
    (safe mid-job). When no user config exists yet it is created from the
    starter template first."""
    raw = str(lang or "").strip().lower()
    langs = list(i18n.SUPPORTED_LANGUAGES)
    if raw not in langs:
        raise ConfigError(
            f"unknown language {raw!r}. Use one of: " + ", ".join(langs))
    with _CONFIG_WRITE_LOCK:
        res = i18n.save_user_language(raw)
        revision = _file_revision(USER_CONFIG)
    code = res["language"]
    i18n.set_current_lang(code)
    with STATE.lock:
        if STATE.cfg is not None:
            STATE.cfg.language = code
        if STATE._user_cfg is not None:
            STATE._user_cfg.language = code
        if STATE._global_cfg is not None:
            STATE._global_cfg.language = code
        STATE._user_cfg_stamp = None
        STATE._user_raw_prefs = None
        STATE._global_cfg_stamp = None
    return {"language": code, "supported": langs,
            "persisted": bool(res.get("persisted", True)),
            "created": bool(res.get("created", False)),
            "revision": revision}


# --- dual-GPU Scout + Architect pairing ---------------------------------------

@_isolation.owner_action
def configure_scout(body: dict) -> dict:
    """Save a Scout + Architect pairing through `configure_scout_architect`.

    `body`: {architect, scout?, architect_spec?, scout_spec?, create_scout?,
    scout_base_url?, scout_model?, scout_vram_gb?, scout_tier?}. With
    `create_scout` and no existing scout profile, a starter table on a
    secondary port is written so the pairing works on a one-GPU machine too.
    """
    body = body or {}
    with STATE.lock:
        cfg = STATE.cfg
    architect = str(body.get("architect")
                    or body.get("architect_profile") or "").strip()
    if not architect and cfg is not None:
        architect = str(cfg.active_profile or cfg.default_profile or "")
    scout = str(body.get("scout") or body.get("scout_profile") or "").strip()
    path = config_path("user")
    text = _read_config_text(path)
    known = config_editor.profile_names(text)

    architect_spec = body.get("architect_spec")
    if not isinstance(architect_spec, dict):
        architect_spec = None
    scout_spec = body.get("scout_spec")
    if not isinstance(scout_spec, dict):
        scout_spec = None
    if body.get("create_scout") and scout and scout not in known \
            and scout_spec is None:
        try:
            vram = int(body.get("scout_vram_gb") or 8)
        except (TypeError, ValueError):
            vram = 8
        scout_spec = {
            "base_url": str(body.get("scout_base_url")
                            or "http://localhost:11434/v1").strip(),
            "model": _validated_model_id(body.get("scout_model", "qwen3:4b")),
            "vram_gb": max(1, vram),
            "tier": str(body.get("scout_tier") or "small").strip(),
        }
    if not architect:
        raise ConfigError("Pick the architect profile (the planner/editor "
                          "model) first.")
    if not scout:
        raise ConfigError("Pick the scout profile (the fast gather model) or "
                          "create a starter one.")
    new = config_editor.configure_scout_architect(
        text, architect_profile=architect, scout_profile=scout,
        architect_spec=architect_spec, scout_spec=scout_spec)
    write_config(path, new)
    reload_state_config(profile=architect)
    out = payload()
    out["scout"] = {"architect": architect, "scout": scout,
                    "path": str(path)}
    out["status"] = STATE.status()
    return out


# --- named MCP servers ---------------------------------------------------------

def _mcp_specs(path: Path) -> dict[str, dict]:
    """The `[mcp_servers.<name>]` tables in one config file (never raises:
    the settings panel must render even while a hand edit is broken)."""
    text = _read_text(path)
    if not text.strip():
        return {}
    try:
        flat, _profiles = settings.validate_text(text, str(path))
    except ConfigError:
        return {}
    raw = flat.get("mcp_servers")
    if not isinstance(raw, dict):
        return {}
    return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}


def _mcp_config():
    """The live config, or the user config when no project is open."""
    with STATE.lock:
        cfg = STATE.cfg
    if cfg is not None:
        return cfg
    try:
        return config_mod.load(root=None, require_hardware=False,
                               warn_budgets=False, upgrade_user_config=False)
    except ConfigError:
        return config_mod.Config()


def _reload_mcp_config_all_tabs() -> None:
    """Refresh ``cfg.mcp_servers`` on every registered GUI tab State.

    MCP edits are global/project config changes, but each GUI tab owns a
    cloned ``State.cfg``. Reloading only the initiating tab left sibling tabs
    with the old server table, so their next listing respawned the edited or
    deleted child process. Update every tab's MCP fields in place (keeping its
    profile/client wiring intact) and invalidate its cached global/user config.
    """
    import copy
    from .core import REGISTRY
    with REGISTRY._lock:
        states = list(REGISTRY._states.values())
    for st in states:
        with st.lock:
            root = st.root
            old_cfg = st.cfg
            requested = str(getattr(st, "profile_request", "") or "").strip()
            st._user_cfg_stamp = None
            st._user_raw_prefs = None
            st._global_cfg_stamp = None
            st._global_cfg = None
        if old_cfg is None:
            if root is None:
                continue
            fresh = None
            for candidate in (requested or None, None):
                try:
                    fresh = config_mod.load(
                        root=root, profile=candidate,
                        require_hardware=False, warn_budgets=False,
                        upgrade_user_config=False)
                    break
                except (ConfigError, OSError):
                    fresh = None
            if fresh is not None:
                with st.lock:
                    if st.cfg is None:
                        st.cfg = fresh
            continue
        profile = requested or str(
            getattr(old_cfg, "active_profile", "") or "").strip()
        fresh = None
        for candidate in (profile or None, None):
            try:
                fresh = config_mod.load(
                    root=root,
                    profile=candidate,
                    require_hardware=False,
                    warn_budgets=False,
                    upgrade_user_config=False,
                )
                break
            except (ConfigError, OSError):
                fresh = None
        if fresh is None:
            continue
        with st.lock:
            if st.cfg is old_cfg:
                try:
                    old_cfg.mcp_servers = copy.deepcopy(
                        getattr(fresh, "mcp_servers", {}) or {})
                    old_cfg.enable_mcp = bool(
                        getattr(fresh, "enable_mcp", True))
                    if hasattr(old_cfg, "allow_mcp"):
                        old_cfg.allow_mcp = bool(
                            getattr(fresh, "allow_mcp",
                                    getattr(old_cfg, "allow_mcp", False)))
                except (AttributeError, TypeError, ValueError):
                    pass


def mcp_servers_payload() -> dict:
    """Every named MCP server plus the tools each enabled one exposes.

    The user config is the primary list. A trusted project file may add
    servers (it layers over the user config), and the live tool listing comes
    from `mcp.list_mcp_tools`: a down server lists nothing but is still shown.
    """
    import copy
    from .. import mcp
    user_path = USER_CONFIG
    specs: dict[str, dict] = {}
    sources: dict[str, str] = {}
    for name, body in _mcp_specs(user_path).items():
        specs[name] = body
        sources[name] = "user"
    project_path = None
    try:
        project_path = config_path("project")
    except ConfigError:
        project_path = None
    if project_path is not None and project_path.exists() \
            and config_mod.is_trusted(project_path):
        for name, body in _mcp_specs(project_path).items():
            specs[name] = body
            sources[name] = "project"
    cfg = copy.copy(_mcp_config())
    # A raw config edit can precede the live config reload. Never pair an
    # old tool catalog with a new command, URL or credentials of the same name.
    live = mcp.named_servers(cfg)
    cfg.mcp_servers = {name: body for name, body in specs.items()
                       if name in live and mcp.normalise_named_spec(body) == live[name]}
    tools = mcp.list_mcp_tools(cfg)
    out = []
    for name in sorted(specs):
        body = specs[name]
        out.append({
            "name": name,
            "source": sources.get(name, "user"),
            "transport": "http" if str(body.get("url") or "").strip()
            else "stdio",
            "command": str(body.get("command") or ""),
            "args": [str(a) for a in (body.get("args") or [])]
            if isinstance(body.get("args"), (list, tuple)) else [],
            "url": str(body.get("url") or ""),
            "env": config_editor.redact_mcp_env(body.get("env"))
            if isinstance(body.get("env"), dict) else {},
            "enabled": bool(body.get("enabled", True)),
            "trusted": bool(body.get("trusted", False)),
            "tools": [{"name": t["name"], "description": t["description"]}
                      for t in tools if t.get("server") == name],
            "live": name in cfg.mcp_servers,
        })
    return {"servers": out, "tools": tools,
            "user_config": str(user_path),
            "project_config": str(project_path) if project_path else "",
            "enabled": bool(getattr(cfg, "enable_mcp", True))}


def _mcp_write_target(body: dict) -> tuple[Path, str]:
    """(path, which) for an MCP edit, enforcing the §21 trust boundary."""
    which = str(body.get("file") or "user").strip().lower()
    if which not in ("user", "project"):
        raise ConfigError(f"unknown config file {which!r}")
    if which == "user":
        return USER_CONFIG, "user"
    if STATE.root is None:
        # No project to host a trusted [mcp_servers.*] table: save globally
        # instead of failing the Add/Save button.
        return USER_CONFIG, "user"
    path = config_path("project")
    if not path.exists():
        raise ConfigError(
            f"{path} does not exist yet; create and trust it before adding "
            "execution-capable MCP servers there")
    if not config_mod.is_trusted(path):
        raise ConfigError(
            f"Refusing to write MCP servers to {path}: the project config is "
            "not trusted. Approve it in Settings, or save the server in the "
            "user config instead (the project file can run commands).")
    return path, "project"


def _mcp_body_from_request(body: dict) -> tuple[str, str, dict]:
    name = str(body.get("name") or "").strip()
    if not name:
        raise ConfigError("Give the MCP server a name.")
    transport = str(body.get("transport") or "").strip().lower()
    if transport not in ("stdio", "http"):
        transport = "http" if str(body.get("url") or "").strip() else "stdio"
    spec: dict = {"enabled": bool(body.get("enabled", True)),
                  "trusted": bool(body.get("trusted", False))}
    if transport == "http":
        url = str(body.get("url") or "").strip()
        if not url:
            raise ConfigError("An HTTP MCP server needs a url.")
        spec.update({"url": url, "command": None, "args": None})
    else:
        command = str(body.get("command") or "").strip()
        if not command:
            raise ConfigError(
                "A stdio MCP server needs a command (the executable to start).")
        args = body.get("args")
        if args is None:
            args = []
        spec.update({"command": command, "args": args, "url": None})
    if "env" in body:
        spec["env"] = body.get("env")
    return name, transport, spec


def _restore_mcp_env(env, stored_env: dict) -> dict | None:
    if env is None:
        return None
    norm = config_editor._normalise_mcp_env(env)
    if norm is None:
        return None
    out: dict[str, str] = {}
    for k, v in norm.items():
        if v == config_editor.REDACTED_SECRET:
            orig = stored_env.get(k) if isinstance(stored_env, dict) else None
            if orig in (None, ""):
                raise ConfigError(
                    f"MCP env `{k}` is masked as {config_editor.REDACTED_SECRET} "
                    "but has no stored value to restore.")
            out[k] = str(orig)
        else:
            out[k] = v
    return out


def save_mcp_server(body: dict) -> dict:
    """Add or update one named server. Writes USER_CONFIG, or a project file
    only when it is trusted; every write is validated and backed up."""
    from .. import mcp
    body = body or {}
    name, _transport, spec = _mcp_body_from_request(body)
    path, which = _mcp_write_target(body)
    text = _read_config_text(path)
    if "env" in spec and spec["env"] is not None:
        stored_env = (_mcp_specs(path).get(name) or {}).get("env") or {}
        spec["env"] = _restore_mcp_env(spec["env"], stored_env)
    new = config_editor.upsert_mcp_server(text, name, spec)
    write_config(path, new)
    if which == "project":
        # The user just approved this exact edit; re-mark it so the server is
        # live immediately instead of lapsed by the write's own hash change.
        config_mod.trust_project(path)
    _reload_mcp_config_all_tabs()
    mcp.forget_server(name)
    out = mcp_servers_payload()
    out["saved"] = name
    out["path"] = str(path)
    return out


def delete_mcp_server(body: dict) -> dict:
    """Remove one named server from the chosen config file."""
    from .. import mcp
    body = body or {}
    name = str(body.get("name") or "").strip()
    if not name:
        raise ConfigError("Name the MCP server to remove.")
    path, which = _mcp_write_target(body)
    text = _read_config_text(path)
    new = config_editor.remove_mcp_server(text, name)
    write_config(path, new)
    if which == "project":
        config_mod.trust_project(path)
    _reload_mcp_config_all_tabs()
    mcp.forget_server(name)
    out = mcp_servers_payload()
    out["deleted"] = name
    out["path"] = str(path)
    return out


def _stored_mcp_spec(name: str) -> dict:
    raw = _mcp_specs(USER_CONFIG).get(name) or {}
    if raw:
        return raw
    try:
        pp = config_path("project")
    except ConfigError:
        pp = None
    if pp is not None and pp.exists() and config_mod.is_trusted(pp):
        return _mcp_specs(pp).get(name) or {}
    return {}


def test_mcp_server(body: dict) -> dict:
    """Probe one server (saved or as edited in the dialog) for 5 seconds."""
    from .. import mcp
    body = body or {}
    name = str(body.get("name") or "").strip() or "test"
    if body.get("file"):
        # Restore masked values from the same source the editor will save to.
        path, _ = _mcp_write_target(body)
        stored = _mcp_specs(path).get(name) or {}
    else:
        stored = _stored_mcp_spec(name)
    if body.get("command") or body.get("url") or body.get("transport"):
        env = body.get("env") or {}
        if isinstance(env, dict) and any(
                v == config_editor.REDACTED_SECRET for v in env.values()):
            stored_env = stored.get("env") or {}
            env = _restore_mcp_env(env, stored_env) or {}
        _, _, raw = _mcp_body_from_request({**body, "name": name, "env": env})
        # W076: an OAuth server's "Test" must authenticate exactly like the
        # real connection. Prefer an explicit `oauth` from the dialog, then
        # inherit the saved server's `oauth` (the GUI payload omits it).
        oauth = body.get("oauth")
        if not isinstance(oauth, dict) or not oauth:
            oauth = stored.get("oauth") if isinstance(stored, dict) else None
        if isinstance(oauth, dict) and oauth:
            raw["oauth"] = oauth
    else:
        raw = stored
        if not raw:
            raise ConfigError(f"no MCP server named '{name}'")
    with STATE.lock:
        cfg = STATE.cfg
    return mcp.probe_named_server(name, raw, budget=5.0, cfg=cfg)


def _curated_mcp_recipes() -> dict[str, dict]:
    """Curated offline MCP recipes shared with `pedacito.cli.cmd_tools`."""
    from ..cli.cmd_tools import MCP_RECIPES
    return MCP_RECIPES


def mcp_recipes_payload() -> dict:
    """List curated offline MCP recipes (never includes secrets)."""
    recipes = _curated_mcp_recipes()
    out = []
    for name, recipe in recipes.items():
        env_keys = list((recipe.get("env") or {}).keys())
        out.append({
            "name": name,
            "label": str(recipe.get("label") or name),
            "command": str(recipe.get("command") or ""),
            "args": [str(a) for a in (recipe.get("args") or ())],
            "env": env_keys,
            "trusted": False,
        })
    return {"recipes": out}


def add_mcp_recipe(body: dict) -> dict:
    """Add one curated offline MCP recipe to user (or trusted project) config.

    Strictly enforces `trusted = false` and blank env placeholders (never
    accepts or writes plaintext secrets).
    """
    from .. import mcp
    body = body or {}
    name = str(body.get("name") or body.get("recipe") or "").strip()
    recipes = _curated_mcp_recipes()
    if not name or name not in recipes:
        raise ConfigError(
            f"Unknown MCP recipe {name!r}. Available: {', '.join(recipes)}")
    recipe = recipes[name]
    path, which = _mcp_write_target(body)
    text = _read_config_text(path)
    existing = _mcp_specs(path)
    if name in existing and not bool(body.get("force")):
        raise ConfigError(
            f"MCP server '{name}' already exists in {path}; remove it first "
            "or pass force=true to replace it.")
    # Always blank env placeholders and trusted = False (never plaintext secrets).
    env_placeholders = {str(k): "" for k in (recipe.get("env") or {}).keys()}
    spec = {
        "command": str(recipe["command"]),
        "args": [str(a) for a in (recipe.get("args") or ())],
        "env": env_placeholders,
        "enabled": True,
        "trusted": False,
    }
    new = config_editor.upsert_mcp_server(text, name, spec)
    write_config(path, new)
    if which == "project":
        config_mod.trust_project(path)
    _reload_mcp_config_all_tabs()
    mcp.forget_server(name)
    out = mcp_servers_payload()
    out["added"] = name
    out["path"] = str(path)
    out["env_keys"] = sorted(env_placeholders)
    out["trusted"] = False
    return out


# --- Auto-Tune Universal Settings -----------------------------------------------

# The wizard answers are closed vocabularies; anything else is refused.
AUTOTUNE_QUESTIONS = {
    "hardware": ("lt8", "8to16", "16to24", "gt24", "hosted"),
    "model": ("small", "medium", "large", "hosted"),
    "codebase": ("small", "medium", "large"),
    "priority": ("token_saver", "balanced", "thorough"),
    # Optional fifth answer for a two-GPU box. A scout handles the gather
    # lookup loop on the second card, so the architect can spend its window
    # on planning and edits. "none" keeps the single-GPU recommendation.
    "dual_gpu": ("none", "dual24_8", "dual24_16"),
}

# Starting budgets per hardware tier: (max_read_tokens, max_gathered_chars,
# max_total_model_calls, max_no_progress_steps). A small VRAM box pays for
# every extra token with evictions and re-prefills, so gather stays lean.
_HW_TIERS = {
    "lt8": (800, 12000, 25, 3),
    "8to16": (1000, 16000, 30, 3),
    "16to24": (1400, 24000, 35, 4),
    "gt24": (2000, 32000, 45, 5),
    "hosted": (2000, 32000, 50, 5),
}


def _autotune_values(answers: dict) -> tuple[dict, dict]:
    """Deterministic (values, reasons) for the wizard answers."""
    hw = answers["hardware"]
    model = answers["model"]
    code = answers["codebase"]
    prio = answers["priority"]
    dual = answers.get("dual_gpu") or "none"
    read, gathered, calls, no_progress = _HW_TIERS[hw]
    if dual != "none":
        # The architect owns the big card; the scout does the reading. These
        # are the architect-side budgets, sized for a 24 GB planner.
        read, gathered, calls, no_progress = (
            (1200, 18000, 40, 4) if dual == "dual24_8"
            else (1600, 24000, 45, 5))
    weak_model = model in ("small", "medium")
    reasons: dict[str, str] = {}

    # Codebase size moves the budgets before the priority trade-off does: a
    # big repo needs bigger reads and more steps to map it, a small one is
    # mostly context already.
    if code == "large":
        calls = int(calls * 1.2 + 0.5)
        gathered = int(gathered * 1.25)
        if hw != "lt8":
            read = int(read * 1.15)
        reason_size = "a large codebase needs more lookup steps"
    elif code == "small":
        gathered = int(gathered * 0.75)
        reason_size = "a small codebase fits in fewer, smaller observations"
    else:
        reason_size = "a medium codebase sits at the tier defaults"

    # The priority answer decides where the remaining headroom goes.
    if prio == "token_saver":
        calls = int(calls * 0.8 + 0.001)
        no_progress = max(2, no_progress - 1)
        gathered = int(gathered * 0.8)
        verify = "off" if hw == "lt8" else "deterministic"
        best_of = 1
        reason_prio = "spending fewest tokens: tighter caps and no extra model rounds"
    elif prio == "thorough":
        calls = int(calls * 1.25 + 0.5)
        no_progress += 1
        verify = "full"
        best_of = 2 if weak_model else 1
        reason_prio = "quality first: more attempts, a verifier call, and two answer candidates on weaker models"
    else:
        verify = "deterministic"
        best_of = 1
        reason_prio = "balanced defaults for this tier"

    values: dict = {
        "max_read_tokens": read,
        "max_gathered_chars": gathered,
        "max_total_model_calls": calls,
        "max_no_progress_steps": no_progress,
        "verify_answer": verify,
        "best_of": best_of,
    }
    # Structured, incremental editing is the single biggest help for weaker
    # local models; big/hosted models hold a whole multi-file patch fine.
    if weak_model:
        values.update({
            "incremental_edit_loop": True,
            "step_reasoning_first": True,
            "edit_plan_brief": True,
            "dynamic_tool_pruning": True,
            "repair_rounds": 3,
            "post_edit_check": True,
        })
        reasons["incremental_edit_loop"] = (
            "one symbol per verified micro-loop keeps a "
            + ("small " if model == "small" else "mid-size ")
            + "model from emitting a broken multi-file patch")
        reasons["step_reasoning_first"] = (
            "state the reason before the action: fewer pointless steps on a "
            "model that does not plan ahead")
        reasons["edit_plan_brief"] = (
            "a 1-3 line plan before each edit block measurably improves block "
            "matching on weaker models")
        reasons["dynamic_tool_pruning"] = (
            "drop tools the task will not use: a small context spends its "
            "window on code, not on schema")
        reasons["repair_rounds"] = (
            "one more SEARCH/REPLACE retry round pays off when the model "
            "copies search text imperfectly")
        reasons["post_edit_check"] = (
            "a cheap per-file syntax/lint gate catches a broken hunk right "
            "after it lands, while the model still remembers the file")
    else:
        values["dynamic_tool_pruning"] = False
        values["step_reasoning_first"] = True
        reasons["dynamic_tool_pruning"] = (
            "a strong model with room to spare: keep every tool visible "
            "rather than pruning the list mid-task")
        reasons["step_reasoning_first"] = (
            "reasoning before the action still costs almost nothing and keeps "
            "the transcript auditable")

    reasons["max_read_tokens"] = (
        (f"Dual-GPU scout/architect: {read} tokens per architect gather read; "
         "the scout's own lookups stay on its card"
         if dual != "none" else
         f"{hw.upper() if hw != 'hosted' else 'hosted'} hardware: "
         + (f"{read} tokens per gather read keeps one observation cheap"
            if hw in ("lt8", "8to16") else
            f"{read} tokens per gather read fits the window comfortably")))
    reasons["max_gathered_chars"] = (
        f"cap on what one task accumulates: {reason_size}"
        + ("; the scout keeps lookup detail out of the architect's window"
           if dual != "none" else ""))
    reasons["max_total_model_calls"] = (
        f"hard ceiling per task: {calls} calls, {reason_prio}"
        + (" (architect-side; scout lookups have their own budget)"
           if dual != "none" else ""))
    reasons["max_no_progress_steps"] = (
        f"end gather after {no_progress} fruitless steps, {reason_prio}")
    reasons["verify_answer"] = (
        "check answers " + ("only with deterministic scans"
                             if verify == "deterministic" else
                             "with one verifier model call"
                             if verify == "full" else
                             "off: every extra round costs tokens"))
    reasons["best_of"] = (
        f"sample {best_of} candidate answer(s) and keep the best-scoring one")
    if prio == "thorough":
        reasons["max_read_tokens"] += "; thorough still caps one read"
    return values, reasons


def autotune(answers: dict, apply: bool = False) -> dict:
    """The \"Auto-Tune Universal Settings\" wizard: deterministic, offline
    recommendations for the universal budgets from four questions. Preview
    (`apply` false) writes nothing; applying stores the changes in the user
    config as `[universal]` values and reloads the live config."""
    clean: dict = {}
    for key, allowed in AUTOTUNE_QUESTIONS.items():
        val = str((answers or {}).get(key) or "").strip().lower()
        if key == "dual_gpu" and not val:
            val = "none"
        if val not in allowed:
            raise ConfigError(
                f"{key} must be one of: {', '.join(allowed)}")
        clean[key] = val
    values, reasons = _autotune_values(clean)
    cfg = STATE.cfg if STATE.cfg is not None else config_mod.Config()
    changes = [{"key": k, "value": v, "current": getattr(cfg, k),
                "reason": reasons.get(k, "")}
               for k, v in values.items()]
    out = {"answers": clean, "changes": changes, "applied": False}
    dual = clean.get("dual_gpu") or "none"
    if dual != "none":
        # The pairing itself is a separate one-click write (the scout profile
        # must exist first), so the preview recommends it without silently
        # creating a profile from a budget calculation.
        scout_gb = 8 if dual == "dual24_8" else 16
        scout_tier = "tiny" if scout_gb <= 8 else "small"
        out["dual_gpu"] = {
            "layout": dual,
            "architect_vram_gb": 24,
            "scout_vram_gb": scout_gb,
            "scout_tier": scout_tier,
            "suggested_scout_name": "scout",
            "scout_spec": {
                "base_url": "http://localhost:11434/v1",
                "model": "qwen3:4b" if scout_gb <= 8 else "qwen3:8b",
                "vram_gb": scout_gb,
                "tier": scout_tier,
            },
            "reason": (
                "Dual-GPU: keep the 24 GB card for planning, answers and "
                f"edits; a {scout_gb} GB scout serves the gather lookup loop "
                "on its own port so its reads never evict the architect's "
                "prefix."),
        }
    if not apply:
        return out
    path = config_path("user")
    text = _read_text(path)
    if not text and not path.exists():
        raise ConfigError("No user config file yet. Use \u201cCreate config\u201d "
                          "first.")
    write_config(path, settings.set_values(text, dict(values)))
    with STATE.lock:
        keep = STATE.profile_request or None
    out["payload"] = reload_state_config(profile=keep)
    out["applied"] = True
    return out


# --- immediate STATE config reload --------------------------------------------

def reload_state_config(profile: str | None = None) -> dict:
    """Re-read the config files into STATE in place so /api/state and
    /api/settings show the change at once (the profile dropdown included),
    without spawning a project job, refreshing the index, or wiping
    STATE.review / STATE.plan_path."""
    from . import jobs
    jobs.reload_config_in_place(profile=profile, preserve_profile_request=False)
    return payload()


# --- selective model discovery and import ---------------------------------------

def _norm_url(url) -> str:
    """The canonical spelling of a server URL (see `discovery.normalize_url`):
    no trailing slash, `localhost` folded to `127.0.0.1`, `/v1` suffix gone."""
    from .. import discovery
    return discovery.normalize_url(url)


# What the profile editor (and the settings page) accept as a profile name.
PROFILE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
_MAX_PROFILE_NAME = 32


def _sanitize_profile_name(raw_name: str) -> str:
    """Harden a profile name so version numbers survive the round trip
    (delegates to `config_editor.sanitize_profile_name`)."""
    return config_editor.sanitize_profile_name(raw_name)


def _suggest_profile_name(model_id: str, taken: set, label: str = "") -> str:
    """The scan's suggested profile name derived from the model id, made
    unique against `taken` with `_2`, `_3`, ... on collisions."""
    name = config_editor.model_profile_name(model_id, taken, label)
    taken.add(name)
    return name


def scan_models(urls=(), vram_gb=0, budget=20.0) -> dict:
    """`pedacito models scan`'s discovery pass WITHOUT the writes: probe the
    well-known local ports, every configured profile's server, and `urls`;
    return one selectable row per model. Nothing is written to the config.

    Candidates arrive spelled many ways (`localhost` vs `127.0.0.1`, a
    trailing `/v1`, a trailing slash), so every server is keyed by its
    normalized URL: one server probes once, and the returned list holds one
    row per (normalized server URL, model id) -- never a duplicate.

    `budget` (seconds) is a wall-clock cap on the WHOLE scan, shared by the
    discovery pass and every per-server description: a config with many slow
    remote profile URLs returns the servers/models found so far instead of
    blocking the GUI request past a reasonable budget."""
    from .. import discovery
    budget = max(0.0, float(budget))
    deadline = time.monotonic() + budget
    # Discovery is the cheap pass; reserve half the budget for describing the
    # servers it finds, so one slow candidate cannot spend the whole allowance
    # probing and starve the useful output (the found servers' model rows).
    discovery_deadline = time.monotonic() + budget * 0.5
    explicit = [str(u).strip() for u in (urls or ()) if str(u).strip()]
    try:
        vram = int(vram_gb or 0)
    except (TypeError, ValueError):
        vram = 0
    mem = discovery.detected_hardware_memory()
    ram_fallback = float(mem.get("ram_gb") or 0.0)
    if vram <= 0 and float(mem.get("vram_gb") or 0) > 0:
        vram = int(round(float(mem.get("vram_gb") or 0)))
    flat, existing = _user_scan_config()
    # Re-find servers on custom ports from the same config the import reads:
    # one source of truth, not the CLI's own config global. The profiles'
    # API keys travel with their URLs, so a key-protected local server
    # (Strata/Avalon) is listed instead of answering 401 and disappearing.
    profile_urls = _scan_profile_urls(flat, existing)
    auth = _endpoint_auth(flat, existing)
    # One discovery call keeps the configured profile URLs/auth together so
    # the GUI scan and the CLI see the same candidate list. Bound each request
    # tightly against the shared discovery deadline so a hanging TCP listener
    # (e.g. localhost:9000) cannot consume the whole budget and starve healthy
    # local servers listed after it.
    discovery_span = max(0.05, discovery_deadline - time.monotonic())
    request_timeout = min(1.5, max(0.15, discovery_span / 20.0))
    found = discovery.discover_servers(
        timeout=request_timeout,
        urls=explicit,
        profile_urls=profile_urls,
        deadline=discovery_deadline,
        auth=auth,
    )
    imported = {(_norm_url(b.get("base_url", flat.get("base_url", ""))),
                 str(b.get("model") or "")) for b in existing.values()}
    taken = set(existing)
    servers_out, models_out = [], []
    seen_servers: set[str] = set()
    seen_models: set[tuple[str, str]] = set()
    for label, base_url, _ids in found:
        if time.monotonic() >= deadline:
            break                       # budget spent: keep the servers so far
        skey = _norm_url(base_url)
        if skey and skey in seen_servers:
            continue        # the same server spelled another way: probe once
        seen_servers.add(skey)
        try:
            recs = discovery.describe_models(
                base_url, vram_gb=vram, deadline=deadline, auth=auth,
                ram_gb=ram_fallback, include_install_status=True)
        except Exception:
            recs = []
        rows = []
        for rec in recs:
            mid = str(rec.get("id") or "")
            if not mid or (skey, mid) in seen_models:
                continue    # one row per (normalized server URL, model id)
            seen_models.add((skey, mid))
            already = (skey, mid) in imported
            name = _suggest_profile_name(mid, taken, label)
            labels = rec.get("labels")
            recipe = rec.get("recipe")
            is_img = imagegen.is_image_model(
                mid, labels=labels, recipe=recipe,
                modality=rec.get("modality"))
            vision = modelcard.vision_from_labels(labels)
            if labels is not None or recipe:
                with _isolation.owner_config_change():
                    modelcard.save_server_metadata(
                        base_url, mid, labels=labels, recipe=recipe,
                        vision=vision)
            row = {"server_url": base_url, "provider": label, "model_id": mid,
                   "base_url": base_url, "loaded": rec.get("loaded"),
                   "context_length": int(rec.get("context_length") or 0),
                   "size_bytes": int(rec.get("size_bytes") or 0),
                   "quant": str(rec.get("quant") or ""),
                   "modality": "image" if is_img else "text",
                   "is_image_model": bool(is_img),
                   "labels": labels,
                   "recipe": recipe,
                   "vision": vision,
                   "requires_api_key": bool(rec.get("requires_api_key")),
                   "suggested_profile_name": name,
                   "already_imported": bool(already)}
            discovery.annotate_model_record(
                row, installed=True, vram_gb=vram, ram_gb=ram_fallback)
            rows.append(row)
            models_out.append(row)
        fit_rank = {"fits": 0, "tight": 1, "unknown": 2, "too_large": 3}
        rows.sort(key=lambda r: fit_rank.get(r.get("fit_class"), 2))
        servers_out.append({"provider": label, "base_url": base_url,
                            "models": rows})
    fit_rank = {"fits": 0, "tight": 1, "unknown": 2, "too_large": 3}
    models_out.sort(key=lambda r: fit_rank.get(r.get("fit_class"), 2))
    default_profile, keep_default = _default_profile_state("user")
    return {"servers": servers_out, "models": models_out,
            "default_profile": default_profile,
            "keep_default": bool(keep_default)}


def _read_config_text(path: Path) -> str:
    """The text to add profiles to: the existing file, else the starter
    template (so a first import produces a valid config)."""
    text = _read_text(path)
    return text if text.strip() else config_mod.TEMPLATE


# The scan labels whose runtime a profile should name explicitly. A Strata
# import must become provider="strata" (and thus tier="local-moe"), not a
# bare "custom" profile the lifecycle router cannot reach.
_LOCAL_PROVIDER_LABELS = ("strata", "avalon", "lemonade")


def _normalize_provider_label(label: str) -> str:
    """The profile `provider` value for a scan's label: the three local-MoE /
    Lemonade runtimes map to their canonical spelling; any other label yields
    "" so the name/model heuristic classifies the profile instead."""
    low = str(label or "").strip().lower()
    return low if low in _LOCAL_PROVIDER_LABELS else ""


def portable_profiles(payload, *, apply=False) -> dict:
    """Preview and add sanitized profiles without altering existing routes."""
    from .. import profiles

    result = profiles.import_profiles(payload)
    path = config_path("user")
    with _CONFIG_WRITE_LOCK:
        text = _read_config_text(path)
        existing = set(config_editor.profile_names(text))
        result["skipped"] = sorted(existing.intersection(result["profiles"]))
        for name in result["skipped"]:
            del result["profiles"][name]
        for name in list(result["profiles"]):
            if not PROFILE_NAME_RE.fullmatch(name) or not result["profiles"][name]:
                result["rejected"].append(name)
                del result["profiles"][name]
        if apply and result["profiles"] and not result["errors"]:
            _write_config_locked(path, profiles.merge_profiles(text, result))
            result["added"] = sorted(result["profiles"])
    if result.get("added"):
        reload_state_config()
    return result


def import_models(models) -> dict:
    """Write ONLY the user-selected profiles into the user config (with a
    .bak backup), then reload STATE so they appear in the header dropdown.

    `models` is a list of {profile_name, base_url, model, context_length,
    vram_gb, tier, set_default}. A name that already exists is skipped, not
    duplicated."""
    if not isinstance(models, list) or not models:
        raise ConfigError("Pick at least one model to import.")
    path = config_path("user")
    text = _read_config_text(path)
    imported: list[str] = []
    skipped: list[str] = []
    default = ""
    default_is_image = False
    imported_text = False
    for sel in models:
        if not isinstance(sel, dict):
            continue
        name = str(sel.get("profile_name") or sel.get("name") or "").strip()
        mid = str(sel.get("model") or sel.get("model_id") or "").strip()
        base = str(sel.get("base_url") or sel.get("server_url") or "").strip()
        if not name or not mid or not base:
            raise ConfigError("Each imported model needs a profile name, a "
                              "model id, and a server URL.")
        # version numbers never fail an import: `qwen3.8` is auto-fixed to
        # `qwen3_8`. A name a human typed truly wrong (an org `path/`, say)
        # stays invalid and is refused rather than silently rewritten.
        fixed = _sanitize_profile_name(name)
        if not fixed or not PROFILE_NAME_RE.fullmatch(fixed):
            raise ConfigError(
                f"profile name {name!r} must use letters, digits, '-' and "
                "'_' (starting with a letter or digit, max "
                f"{_MAX_PROFILE_NAME} characters)")
        name = fixed
        labels = sel.get("labels")
        recipe = sel.get("recipe")
        if labels is not None or recipe:
            with _isolation.owner_config_change():
                modelcard.save_server_metadata(
                    base, mid, labels=labels, recipe=recipe,
                    vision=(sel.get("vision")
                            if isinstance(sel.get("vision"), bool)
                            else modelcard.vision_from_labels(labels)))
        sel_modality = str(sel.get("modality") or "").strip().lower()
        if labels or recipe or sel_modality:
            effective_modality = imagegen.profile_modality(
                mid, labels=labels, recipe=recipe,
                modality=sel_modality or None)
            is_img = effective_modality == "image"
        else:
            is_img = bool(sel.get("is_image_model"))
            effective_modality = "image" if is_img else None
        if name in config_editor.profile_names(text):
            skipped.append(name)
            if sel.get("set_default"):
                default = default or name
            continue
        values: dict = {"base_url": base, "model": mid}
        if is_img:
            values["modality"] = "image"
        else:
            imported_text = True
            if effective_modality == "text":
                values["modality"] = "text"
        if labels:
            values["labels"] = labels
        if recipe:
            values["recipe"] = recipe
        # The scan's provider label (Strata/Avalon/Lemonade) becomes the
        # profile's provider, normalized BEFORE the tier guess so a Strata
        # import lands on provider="strata" and tier="local-moe".
        provider = _normalize_provider_label(sel.get("provider") or "")
        if provider:
            values["provider"] = provider
        # A per-model key (or its env var) rides the import so a key-protected
        # Strata/Avalon is usable the moment it is selected.
        api_key = str(sel.get("api_key") or "").strip()
        api_key_env = str(sel.get("api_key_env") or "").strip()
        if api_key:
            values["api_key"] = api_key
        elif api_key_env:
            values["api_key_env"] = api_key_env
        size_bytes = sel.get("model_size_bytes", sel.get("size_bytes"))
        try:
            size_n = int(size_bytes or 0)
        except (TypeError, ValueError):
            size_n = 0
        if size_n > 0:
            values["model_size_bytes"] = size_n
        # WP-9702: image-generation profiles have no text token budgets or
        # text tier/VRAM defaults; importing one must not write misleading
        # tier/vram_gb/context_tokens values.
        if not is_img:
            tier = str(sel.get("tier") or "").strip()
            if not tier:
                tier = config_mod._guess_tier(name, values) or ""
            if tier:
                values["tier"] = tier
            # WP-8106: do not pin a local server's probed context window into
            # the profile. A scan/import reads the server's CURRENT n_ctx
            # (e.g. 4096), which is stale the moment the user raises it; as an
            # explicit pin it blocks auto-fit and the calibrated card. Let
            # auto-fit/calibrate size the window for local endpoints. Hosted
            # catalog windows are static facts and are handled by
            # import_hosted_models.
            is_local_endpoint = config_mod._endpoint_is_local(base, provider)
            for key, raw in (("vram_gb", sel.get("vram_gb")),
                             ("context_tokens", sel.get("context_length"))):
                if key == "context_tokens" and is_local_endpoint:
                    continue
                try:
                    n = int(raw or 0)
                except (TypeError, ValueError):
                    n = 0
                if n > 0:
                    values[key] = n
        text = config_editor.add_profile(text, name, values)
        imported.append(name)
        if sel.get("set_default"):
            default = name
            default_is_image = is_img
    if not imported and not skipped:
        raise ConfigError("Nothing to import: the selection was empty.")
    # An image generator can never run the chat agent, so when a text model is
    # imported in the same batch an image model must not become the default.
    if default and default_is_image and imported_text:
        default = ""
    if default:
        if default not in config_editor.profile_names(text):
            raise ConfigError(f"default profile '{default}' was not imported")
        text = settings.set_values(text, {"default_profile": default})
    write_config(path, text)
    out = reload_state_config()
    out["imported"] = imported
    out["skipped"] = skipped
    out["default_profile"] = default or out["active_profile"]
    return out


def known_profiles() -> list[str]:
    """Profile names the calibration picker may offer: the live config's, or
    the user file's when no project (and no loaded config) is open.

    Unedited starter-template profiles whose model is still the
    `REPLACE_WITH_MODEL_ID` placeholder are excluded -- they cannot run."""
    from ..config.schema import is_placeholder_profile
    with STATE.lock:
        cfg = STATE.cfg
    if cfg is not None and cfg.profiles:
        return sorted(name for name, prof in cfg.profiles.items()
                      if not is_placeholder_profile(prof))
    try:
        text = _read_text(config_path("user"))
    except (ConfigError, OSError):
        return []
    names = config_editor.profile_names(text)
    kept = []
    for name in names:
        try:
            body = config_editor.profile_body(text, name) or {}
        except Exception:
            body = {}
        if is_placeholder_profile(body):
            continue
        kept.append(name)
    return sorted(kept)


# --- pre-configured hosted provider profiles -------------------------------------

# One source of truth: the provider registry owns ids, labels, base URLs,
# caching quirks and capability evidence; this module only exposes the
# long-standing quick-add subset the GUI has always shipped.  A preset carries
# public facts only -- base URL, the env var that holds the key, curated model
# ids, and a generous context budget.  Nothing secret.
CLOUD_PROVIDERS: tuple[dict, ...] = providers.provider_presets()

# Generous gather reads for cloud windows (the `hosted` tier's own budgets are
# the floor; a pasted key should never have to fight tiny local-model caps).
_CLOUD_READ_TOKENS = 3000


def _preset_by_id(preset_id: str) -> dict:
    pid = str(preset_id or "").strip().lower()
    for p in CLOUD_PROVIDERS:
        if p["id"] == pid:
            return p
    raise ConfigError(f"unknown provider preset {preset_id!r}. Use one of: "
                      + ", ".join(p["id"] for p in CLOUD_PROVIDERS))


def provider_presets() -> dict:
    """`GET /api/providers/presets`: the quick-add catalog for the UI. The
    route wraps this in `{"ok": True, ...}`. Every key here must exist on the
    JS mirror `PDC.FALLBACK_PROVIDER_CATALOG` in static/app.js (and vice
    versa): the UI seeds from the fallback and replaces it with this answer."""
    return {"presets": [dict(p) for p in CLOUD_PROVIDERS],
            "enterprise_presets": [
                dict(p) for p in providers.enterprise_provider_presets()]}


# Tokens that add nothing to an auto-suggested profile name: the vendor's own
# words (the preset's family prefix already says it) and pure version numbers.
# Keep style words (sonnet, mini, reasoner...) -- `claude-sonnet-4-5` should
# suggest `claude_sonnet`, not bare `claude`.
_FAMILY_WORDS = {"claude", "anthropic", "gpt", "chatgpt", "openai",
                 "deepseek", "qwen", "gemini", "google", "dashscope",
                 "openrouter", "o3", "o4"}


def _preset_profile_suggestion(preset: dict, model: str) -> str:
    """`claude_sonnet`, `deepseek_chat`, `gemini_flash`...: the preset's short
    family word plus up to two meaningful tokens of the model id (org paths
    like `qwen/qwen3-coder` lose the path, version dots lose the numbers)."""
    family = str(preset.get("suggest") or preset["id"])
    tail: list[str] = []
    for tok in re.split(r"[^A-Za-z0-9]+", model):
        low = tok.lower()
        if not tok or low in _FAMILY_WORDS or low == family or low.isdigit() \
                or (low != family and low.startswith(family)):
            continue
        tail.append(low)
        if len(tail) == 2:
            break
    if not tail:
        tail = [re.sub(r"[^A-Za-z0-9]+", "_", model).lower()]
    return _sanitize_profile_name("_".join([family] + tail)) or family


def add_provider_preset(body: dict) -> dict:
    """One-click hosted provider profile: the preset supplies the
    base URL, tier, context budgets and provider quirks; the user supplies an
    API key or the name of an environment variable that holds one. Writes the
    profile into the config file, reloads STATE, and returns the fresh
    settings payload so the topbar Profile dropdown can offer it immediately.

    `body`: {preset_id, model?, profile_name?, api_key?, api_key_env?,
             set_default?, file?}. A pasted key wins over the env var name
    (`api_key_env` beats `api_key` at request time, so only one is stored).

    The default profile name is derived from the MODEL (`_preset_profile_
    suggestion`), never from the vendor alone; the hosted-provider dialog
    passes an explicit model-id-based `profile_name` (step B of the probe
    flow), so every profile the UI creates reads as `claude_sonnet_4_5`,
    `deepseek_chat`, `gemini_2_5_flash`..."""
    body = body or {}
    preset = _preset_by_id(body.get("preset_id"))
    model = str(body.get("model") or "").strip()
    if not model and preset.get("models"):
        model = preset["models"][0]
    if not model:
        raise ConfigError(
            "This preset needs an explicit model id; connect once to read "
            "the server's live catalog.")
    raw_name = str(body.get("profile_name") or "").strip()
    name = _sanitize_profile_name(
        raw_name or _preset_profile_suggestion(preset, model))
    if not name or not PROFILE_NAME_RE.fullmatch(name):
        raise ConfigError(
            f"profile name {raw_name!r} must use letters, digits, '-' and "
            "'_' (starting with a letter or digit, max "
            f"{_MAX_PROFILE_NAME} characters)")
    api_key = str(body.get("api_key") or "").strip()
    api_key_env = str(body.get("api_key_env") or "").strip()
    if not api_key:
        api_key_env = api_key_env or preset["api_key_env"]
    values: dict = {"base_url": preset["base_url"], "model": model,
                    "tier": "hosted", "json_mode": "object",
                    "context_tokens": int(preset.get("context_tokens") or 0),
                    "max_read_tokens": _CLOUD_READ_TOKENS}
    # The provider table wins for the endpoints whose compatibility differs
    # from the generic hosted default (Anthropic's OpenAI-compatible surface
    # rejects json_object and cannot cache).
    from .. import providers
    values.update(providers.profile_overrides(preset["base_url"], model))
    # WP-91104: verified signed-catalog pricing so a one-click hosted add is
    # strict_cost_budget-ready (no unknown_pricing stop, no manual TOML edit).
    # An explicit preset/model row carries no contrary provenance marker, so
    # the signed snapshot's verified prices land when the catalog has them.
    from .. import model_catalog as _model_catalog
    values.update(_model_catalog.verified_profile_prices(
        preset["base_url"], model))
    preset_pid = str(preset.get("id") or "").strip().lower()
    if preset_pid and providers.provider_by_id(preset_pid) is not None:
        values["provider"] = preset_pid
    if api_key:
        values["api_key"] = api_key
    elif api_key_env:
        values["api_key_env"] = api_key_env
    which = "project" if str(body.get("file") or "user") == "project" else "user"
    # SEC-02: a plaintext API key (or a named credential) must never be written
    # into a repository's .pedacito.toml. Refuse the project target outright.
    if api_key and which == "project":
        raise ConfigError(
            "API keys are stored in your USER config only, never in a "
            "project's .pedacito.toml. Add the hosted provider while editing "
            "the user config, or store the key in the OS keyring / an "
            "environment variable.")
    path = config_path(which)
    text = _read_config_text(path)
    if name in config_editor.profile_names(text):
        raise ConfigError(f"a profile named '{name}' already exists in {path}")
    text = config_editor.add_profile(text, name, values)
    set_default = bool(body.get("set_default"))
    if set_default:
        text = settings.set_values(text, {"default_profile": name})
    write_config(path, text)
    with STATE.lock:
        requested = STATE.profile_request
    # Selecting the new profile is the point of a one-click add only when it
    # is made the default; otherwise keep the profile the user was running.
    out = reload_state_config(profile=name if set_default
                              else (requested or None))
    out["added"] = name
    out["preset"] = preset["id"]
    out["model"] = model
    out["uses_env"] = bool(api_key_env and not api_key)
    return out


# --- live provider probe and model-named multi-import --------------------------
#
# Pedacito stays local-first: the hosted-provider dialog never trusts a key it
# has not used. `probe_provider` authenticates against the provider's own
# `/models` endpoint from this machine (one GET, 8s timeout), and every model
# the provider reports comes back with a profile name derived from the MODEL
# id (`deepseek_chat`, `gemini_2_5_flash`), uniquified against the profiles
# already in the config. On an auth or network failure the curated preset ids
# stay importable, so the dialog works even while the key needs fixing.

# Obvious non-chat model families: embeddings, speech, images, moderation.
# Dropping them keeps a coding agent's model picker honest about its size.
_NON_CHAT_HINTS = ("embedding", "whisper", "tts", "dall-e", "moderation",
                   "audio", "speech", "transcribe", "imagen", "image")
_EMBED_TOKEN_RE = re.compile(r"(?:^|[-_./:])embed(?:$|[-_./:])")


def _is_non_chat_model_id(mid: str) -> bool:
    low = str(mid or "").lower()
    if any(tok in low for tok in _NON_CHAT_HINTS):
        return True
    return bool(_EMBED_TOKEN_RE.search(low))

def _clean_model_id(raw) -> str:
    """`models/gemini-2.5-flash` (how Google's OpenAI endpoint spells its ids)
    becomes `gemini-2.5-flash`; everything else just trims."""
    mid = str(raw or "").strip()
    if mid.startswith("models/"):
        mid = mid[len("models/"):].strip()
    return mid


def _probe_headers(preset_id: str, base_url: str, key: str) -> dict:
    return providers.probe_headers(preset_id, base_url, key)


def _pos_int(val) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def _per_tok_scalar(val) -> float | None:
    if isinstance(val, bool):
        return None
    try:
        n = float(val)
    except (TypeError, ValueError):
        return None
    if n != n or n in (float("inf"), float("-inf")) or n < 0:
        return None
    return n


def _per_tok_dict_values(val: dict) -> list[float]:
    out: list[float] = []
    for item in val.values():
        if isinstance(item, dict):
            out.extend(_per_tok_dict_values(item))
        elif isinstance(item, (list, tuple)):
            for sub in item:
                if isinstance(sub, dict):
                    out.extend(_per_tok_dict_values(sub))
                else:
                    n = _per_tok_scalar(sub)
                    if n is not None:
                        out.append(n)
        else:
            n = _per_tok_scalar(item)
            if n is not None:
                out.append(n)
    return out


def _per_tok_to_mtok(val) -> float | None:
    """Convert a provider per-token price to USD per million tokens.

    Nested dict forms (e.g. Anthropic-style
    ``cache_creation = {"input_5m_tokens": ...}``) are reduced to the
    minimum non-negative numeric leaf, giving deterministic safe handling for
    multi-tier dicts without changing scalar behavior.
    """
    if isinstance(val, dict):
        nums = _per_tok_dict_values(val)
        if not nums:
            return None
        n = min(nums)
    else:
        n = _per_tok_scalar(val)
        if n is None:
            return None
    return round(n * 1_000_000, 6)


def _extract_provider_model_meta(item: dict) -> dict:
    """Extract Tier 1 context window, output limit, and pricing directly from a
    provider's ``/models`` item payload (OpenRouter, Gemini, Groq, Together, ...)."""
    if not isinstance(item, dict):
        return {}
    top = item.get("top_provider") if isinstance(item.get("top_provider"), dict) else {}
    ctx = _pos_int(
        item.get("inputTokenLimit")
        or item.get("context_length")
        or top.get("context_length")
        or item.get("context_window")
        or item.get("max_model_len")
    )
    out_tok = _pos_int(
        item.get("outputTokenLimit")
        or top.get("max_completion_tokens")
        or item.get("max_output_tokens")
        or item.get("max_completion_tokens")
        or item.get("max_tokens")
    )
    meta: dict = {}
    if ctx > 0:
        meta["context_tokens"] = ctx
    if out_tok > 0:
        meta["output_tokens"] = out_tok

    pricing = item.get("pricing")
    if isinstance(pricing, dict):
        p_in = _per_tok_to_mtok(
            pricing.get("prompt") if "prompt" in pricing
            else pricing.get("input")
        )
        p_out = _per_tok_to_mtok(
            pricing.get("completion") if "completion" in pricing
            else pricing.get("output")
        )
        p_cached = _per_tok_to_mtok(
            pricing.get("input_cache_read")
            if pricing.get("input_cache_read") is not None
            else (pricing.get("cache_read")
                  if pricing.get("cache_read") is not None
                  else pricing.get("cache_read_input"))
        )
        p_write = _per_tok_to_mtok(
            pricing.get("input_cache_write")
            if pricing.get("input_cache_write") is not None
            else (pricing.get("cache_write")
                  if pricing.get("cache_write") is not None
                  else (pricing.get("cache_creation")
                        if pricing.get("cache_creation") is not None
                        else pricing.get("input_cache_creation")))
        )
        p_reason = _per_tok_to_mtok(
            pricing.get("output_reasoning")
            if pricing.get("output_reasoning") is not None
            else (pricing.get("reasoning")
                  if pricing.get("reasoning") is not None
                  else (pricing.get("reasoning_output")
                        if pricing.get("reasoning_output") is not None
                        else pricing.get("completion_reasoning")))
        )
        if p_in is not None:
            meta["price_input_per_mtok"] = p_in
        if p_out is not None:
            meta["price_output_per_mtok"] = p_out
        if p_cached is not None:
            meta["price_cached_per_mtok"] = p_cached
        if p_write is not None:
            meta["price_cache_write_per_mtok"] = p_write
        if p_reason is not None:
            meta["price_reasoning_per_mtok"] = p_reason
    # Some compatible servers report already-per-Mtok fields directly.
    for src_key, dst_key in (
        ("price_input_per_mtok", "price_input_per_mtok"),
        ("price_output_per_mtok", "price_output_per_mtok"),
        ("price_cached_per_mtok", "price_cached_per_mtok"),
        ("price_cache_write_per_mtok", "price_cache_write_per_mtok"),
        ("price_reasoning_per_mtok", "price_reasoning_per_mtok"),
    ):
        if dst_key in meta or item.get(src_key) is None:
            continue
        # Direct fields are already per-Mtok; preserve explicit zero too.
        try:
            raw_val = float(item.get(src_key))
        except (TypeError, ValueError):
            raw_val = None
        if raw_val is not None and raw_val >= 0 and raw_val == raw_val:
            meta[dst_key] = round(raw_val, 6)
    return meta


def _probe_gemini_native_models(base_url: str, key: str) -> dict[str, dict]:
    """Best-effort GET to Gemini's native ``/v1beta/models`` to read per-model
    ``inputTokenLimit`` and ``outputTokenLimit``."""
    from .. import transport_gemini
    url = transport_gemini.models_endpoint(base_url)
    if not url:
        return {}
    try:
        r = requests.get(
            url,
            headers={"x-goog-api-key": key, "Accept": "application/json"},
            timeout=8,
        )
        r.raise_for_status()
        payload = r.json()
    except Exception:
        return {}
    items = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return {}
    out: dict[str, dict] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        mid = _clean_model_id(it.get("name") or it.get("id") or "")
        if not mid:
            continue
        meta = _extract_provider_model_meta(it)
        if meta:
            out[mid] = meta
    return out


def _existing_profile_index(which: str) -> tuple[set, set]:
    """(profile names taken, imported (normalized URL, model) pairs) for one
    config file -- the uniqueness and 'already imported' bookkeeping."""
    try:
        flat, profiles = settings.validate_text(_read_text(config_path(which)))
    except (ConfigError, OSError):
        return set(), set()
    imported = {(_norm_url(b.get("base_url", flat.get("base_url", ""))),
                 str(b.get("model") or "")) for b in profiles.values()}
    return set(profiles), imported


def _default_profile_state(which: str = "user") -> tuple[str, bool]:
    """The currently valid default profile name (if any) for keep-default UI."""
    try:
        flat, profiles = settings.validate_text(_read_text(config_path(which)))
    except (ConfigError, OSError):
        return "", False
    dp = str(flat.get("default_profile") or "").strip()
    if dp and dp in profiles:
        return dp, True
    if not dp and "default" in profiles:
        return "default", True
    return "", False


def _provider_rows(items, base_url: str, taken: set, imported: set,
                   *, preset: dict | None = None,
                   native_meta: dict[str, dict] | None = None) -> list:
    """Probe payloads -> dialog rows: cleaned ids, obvious non-chat models
    dropped, one row per id, each carrying a unique model-derived profile
    name, whether this (server, model) pair is already configured, and
    3-tier enriched context window / pricing metadata."""
    from .. import model_catalog, providers

    skey = _norm_url(base_url)
    preset_ctx = int((preset or {}).get("context_tokens") or 0)
    rows: list = []
    seen: set = set()
    for it in items or []:
        if isinstance(it, str):
            raw = it
            item_dict: dict = {}
        elif isinstance(it, dict):
            raw = it.get("id") or it.get("name") or ""
            item_dict = it
            methods = it.get("supportedGenerationMethods")
            if isinstance(methods, list) and methods \
                    and "generateContent" not in methods:
                continue
        else:
            raw = ""
            item_dict = {}
        mid = _clean_model_id(raw)
        if not mid or mid in seen:
            continue
        if _is_non_chat_model_id(mid):
            continue        # embeddings/audio/moderation never lead a picker
        seen.add(mid)

        tier1 = _extract_provider_model_meta(item_dict)
        if native_meta and mid in native_meta:
            for k, v in native_meta[mid].items():
                tier1.setdefault(k, v)
        tier2 = model_catalog.lookup_model_meta(base_url, mid, allow_fetch=False)
        if hasattr(providers, "default_prices_with_meta"):
            tier3_prices, tier3_src, tier3_meta = \
                providers.default_prices_with_meta(base_url, mid)
        else:
            tier3_prices, tier3_src = providers.default_prices_with_source(
                base_url, mid)
            tier3_meta = {}

        ctx = (tier1.get("context_tokens")
               or tier2.get("context_tokens")
               or preset_ctx)
        out_tok = (tier1.get("output_tokens")
                   or tier2.get("output_tokens")
                   or 0)

        price_fields = (
            "price_input_per_mtok", "price_output_per_mtok",
            "price_cached_per_mtok", "price_cache_write_per_mtok",
            "price_reasoning_per_mtok",
        )
        t1_prices = {k: tier1[k] for k in price_fields if k in tier1}
        t2_prices = {k: tier2[k] for k in price_fields
                     if k in tier2 and tier2[k] is not None}
        has_t1_price = bool(
            t1_prices.get("price_input_per_mtok") is not None
            or t1_prices.get("price_output_per_mtok") is not None
            or t1_prices.get("price_cached_per_mtok") is not None
            or t1_prices.get("price_cache_write_per_mtok") is not None
            or t1_prices.get("price_reasoning_per_mtok") is not None)
        has_t2_price = bool(
            tier2 and (
                tier2.get("price_input_per_mtok") is not None
                or tier2.get("price_output_per_mtok") is not None
                or tier2.get("price_cached_per_mtok") is not None
                or tier2.get("price_cache_write_per_mtok") is not None
                or tier2.get("price_reasoning_per_mtok") is not None))

        rate_source = "unknown"
        verified = False
        unknown = True
        effective_date = ""
        unverified_host = False
        prices: dict = {k: None for k in price_fields}
        if has_t1_price:
            prices.update(t1_prices)
            if prices.get("price_cached_per_mtok") is None \
                    and tier2.get("price_cached_per_mtok") is not None:
                prices["price_cached_per_mtok"] = tier2.get(
                    "price_cached_per_mtok")
            if prices.get("price_cache_write_per_mtok") is None \
                    and tier2.get("price_cache_write_per_mtok") is not None:
                prices["price_cache_write_per_mtok"] = tier2.get(
                    "price_cache_write_per_mtok")
            rate_source = "provider"
            verified = True
            unknown = False
        elif has_t2_price:
            prices.update({k: t2_prices.get(k) for k in price_fields})
            catalog_src = str(tier2.get("source") or "").strip().lower()
            if catalog_src.startswith("signed"):
                rate_source = "signed_catalog"
                verified = True
            elif catalog_src in ("offline-fallback", "offline",
                                 "builtin_estimate", "builtin"):
                rate_source = "builtin_estimate"
                verified = False
            else:
                rate_source = "models_dev"
                verified = True
            unknown = False
            effective_date = str(tier2.get("effective_date") or "")
        else:
            if tier3_src == "unverified_host_estimate":
                unverified_host = True
                rate_source = "unknown"
                verified = False
                unknown = True
            elif tier3_src == "builtin" or tier3_src == "builtin_estimate":
                prices.update({k: tier3_prices.get(k) for k in price_fields})
                rate_source = "builtin_estimate"
                verified = False
                unknown = False
                effective_date = str(tier3_meta.get("effective_date") or "")
            elif tier3_src == "catalog":
                prices.update({k: tier3_prices.get(k) for k in price_fields})
                catalog_src = str(
                    tier3_meta.get("catalog_source") or "").strip().lower()
                if catalog_src.startswith("signed"):
                    rate_source = "signed_catalog"
                    verified = True
                elif catalog_src in ("offline-fallback", "offline",
                                     "builtin_estimate", "builtin"):
                    rate_source = "builtin_estimate"
                    verified = False
                else:
                    rate_source = "models_dev"
                    verified = True
                unknown = False
                effective_date = str(tier3_meta.get("effective_date") or "")

        if has_t1_price:
            meta_source = "provider"
        elif has_t2_price:
            meta_source = "catalog"
        elif tier1:
            meta_source = "provider"
        elif tier2:
            meta_source = "catalog"
        else:
            meta_source = "builtin"

        row = {
            "id": mid,
            "suggested_profile_name": _suggest_profile_name(mid, taken),
            "already_imported": (skey, mid) in imported,
            "context_tokens": int(ctx or 0),
            "output_tokens": int(out_tok or 0),
            "price_input_per_mtok": prices.get("price_input_per_mtok"),
            "price_cached_per_mtok": prices.get("price_cached_per_mtok"),
            "price_output_per_mtok": prices.get("price_output_per_mtok"),
            "price_cache_write_per_mtok": prices.get(
                "price_cache_write_per_mtok"),
            "meta_source": meta_source,
            "rate_source": rate_source,
            "source_marker": ("unverified_host_estimate" if unverified_host
                              else rate_source),
            "verified": bool(verified),
            "unknown": bool(unknown),
            "unverified_host_estimate": bool(unverified_host),
            "effective_date": effective_date,
        }
        if prices.get("price_reasoning_per_mtok") is not None:
            row["price_reasoning_per_mtok"] = prices.get(
                "price_reasoning_per_mtok")
        rows.append(row)
    return rows


_IMPORT_PRICE_KEYS = (
    "price_input_per_mtok",
    "price_output_per_mtok",
    "price_cached_per_mtok",
    "price_cache_write_per_mtok",
    "price_reasoning_per_mtok",
)


def _verified_catalog_import_prices(base_url: str, mid: str,
                                    sel: dict) -> dict:
    """WP-91104: verified signed-catalog pricing to persist at import.

    The signed snapshot's verified row is authoritative enough to freeze into
    a freshly imported profile so ``strict_cost_budget = true`` works out of
    the box — but only when the caller's own provenance marker agrees: an
    explicit non-signed marker (``models_dev`` / ``builtin_estimate`` /
    ``unknown`` / unverified host estimate) means the caller resolved the row
    from a NON-signed source and WP-9806A keeps it resolver-driven, and a
    provider-reported row already owns persistence. A ``signed_catalog``
    marker or an unmarked row (the CLI scan path) lets the verified snapshot
    prices land. Returns ``{}`` for local endpoints and unverified models."""
    if not isinstance(sel, dict):
        return {}
    if sel.get("unverified_host_estimate") is True or sel.get("unknown") is True:
        return {}
    rs = str(sel.get("rate_source") or "").strip().lower()
    ms = str(sel.get("meta_source") or "").strip().lower()
    if rs in ("models_dev", "builtin_estimate", "builtin",
              "unverified_host_estimate", "unknown"):
        return {}
    if ms in ("builtin", "models_dev", "unverified_host_estimate"):
        return {}
    if ms == "catalog" and rs != "signed_catalog":
        # A catalog row the caller resolved from a non-signed cache stays
        # resolver-driven (WP-9806A); only the signed snapshot persists.
        return {}
    if rs == "provider" or ms == "provider" \
            or sel.get("price_verified") is True or sel.get("verified") is True:
        return {}
    from .. import model_catalog
    return model_catalog.verified_profile_prices(base_url, mid)


def _verified_provider_import_prices(sel: dict) -> dict:
    """Verified Tier-1 provider-reported prices to persist on import.

    Only explicit provider ``/models`` pricing is persisted as profile
    overrides. Catalog/built-in estimates (especially the unverified per-host
    fallback) are recomputed live by the rate resolver and must never be
    frozen into the config. The GUI marks rows with ``meta_source="provider"``
    / ``rate_source="provider"`` / ``price_verified=True``; callers that pass
    numeric ``price_*`` fields directly without a source marker are treated
    as an explicit provider quote, while any unknown/builtin/catalog marker is
    rejected.
    """
    if not isinstance(sel, dict):
        return {}
    if sel.get("unverified_host_estimate") is True or sel.get("unknown") is True:
        return {}
    if sel.get("verified") is False or sel.get("price_verified") is False:
        return {}
    rs = str(sel.get("rate_source") or "").strip().lower()
    ms = str(sel.get("meta_source") or "").strip().lower()
    if rs in ("unknown", "builtin_estimate", "models_dev", "signed_catalog",
              "unverified_host_estimate", "catalog", "builtin"):
        return {}
    if ms in ("builtin", "catalog", "models_dev", "signed_catalog",
              "unverified_host_estimate"):
        return {}
    provider_marked = (
        rs == "provider" or ms == "provider"
        or sel.get("price_verified") is True or sel.get("verified") is True)
    if not provider_marked and (rs or ms):
        return {}
    out: dict = {}
    for key in _IMPORT_PRICE_KEYS:
        if key not in sel or sel.get(key) is None:
            continue
        try:
            n = float(sel.get(key))
        except (TypeError, ValueError):
            continue
        if n != n or n in (float("inf"), float("-inf")) or n < 0:
            continue
        out[key] = n
    if not out:
        return {}
    if not (out.get("price_input_per_mtok") is not None
            or out.get("price_output_per_mtok") is not None):
        return {}
    return out


_KNOWN_PROVIDER_ENV_VARS = frozenset(
    p["api_key_env"] for p in CLOUD_PROVIDERS if p.get("api_key_env"))
_PROVIDER_ENV_KEY_RE = re.compile(r"^[A-Z0-9_]+_(?:API_KEY|KEY|TOKEN)$")


def _allowed_provider_env_var(name: str) -> bool:
    return bool(name and (name in _KNOWN_PROVIDER_ENV_VARS
                          or _PROVIDER_ENV_KEY_RE.fullmatch(name)))


def probe_provider(body: dict) -> dict:
    """`POST /api/providers/probe`: verify a hosted provider key live against
    `<base_url>/models` and return the model list the dialog imports from.

    `body`: {preset_id?, base_url?, api_key?, api_key_env?, file?}. The
    effective key is the pasted `api_key` when non-empty, else
    `os.environ[api_key_env]` (the preset's own env var when none was named).
    An unknown `preset_id` is refused; `custom` (or none) means "any
    OpenAI-compatible URL". Success: {"ok": True, "verified": True, "models":
    [{"id", "suggested_profile_name", "already_imported", ...}]}. Failure:
    {"ok": False, "error": "...", "models": <curated preset ids>} so the user
    can still pick a model and fix the key later."""
    from .. import model_catalog, secrets_store

    body = body or {}
    pid = str(body.get("preset_id") or "").strip().lower()
    preset = _preset_by_id(pid) if pid and pid != "custom" else None
    base_url = str(body.get("base_url")
                   or (preset or {}).get("base_url") or "").strip()
    if not base_url:
        raise ConfigError("Give the provider base URL first.")
    if _url_origin(base_url) is None:
        raise ConfigError("Provider base URL must use http or https.")
    api_key = str(body.get("api_key") or "").strip()
    kr_ref = str(body.get("api_key_keyring") or "").strip()
    env = str(body.get("api_key_env") or "").strip() \
        or str((preset or {}).get("api_key_env") or "")
    key = ""
    if api_key:
        key = (secrets_store.resolve_api_key(api_key=api_key)
               if secrets_store.is_keyring_ref(api_key) else api_key)
    elif kr_ref:
        key = secrets_store.resolve_api_key(api_key_keyring=kr_ref)
    elif _allowed_provider_env_var(env):
        key = os.environ.get(env, "")
    which = "project" if str(body.get("file") or "user") == "project" else "user"
    taken, imported = _existing_profile_index(which)
    error = ""
    items: list = []
    try:
        r = requests.get(base_url.rstrip("/") + "/models",
                         headers=_probe_headers(pid, base_url, key), timeout=8)
        r.raise_for_status()
        payload = r.json()
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            items = payload.get("data") or payload.get("models") or []
        if not isinstance(items, list):
            items = []
    except Exception as e:
        error = f"{type(e).__name__}: {str(e)[:200]}"

    native_meta: dict[str, dict] = {}
    is_gemini = pid == "gemini" or "generativelanguage.googleapis.com" in base_url.lower()
    if not error and is_gemini and "/openai" in base_url.lower():
        native_meta = _probe_gemini_native_models(base_url, key)

    with STATE.lock:
        cfg = STATE.cfg
    if not model_catalog.is_local_base_url(base_url) \
            and model_catalog.catalog_enabled(cfg):
        _cached = model_catalog.read_cache(allow_stale=False)
        if _cached is None or _cached.get("bundled"):
            model_catalog.refresh_catalog(force=False, cfg=cfg)

    if error:
        default_profile, keep_default = _default_profile_state(which)
        return {
            "ok": False,
            "verified": False,
            "error": error,
            "base_url": base_url,
            "preset": pid,
            "default_profile": default_profile,
            "keep_default": bool(keep_default),
            "models": _provider_rows(
                [{"id": m} for m in (preset or {}).get("models", [])],
                base_url, taken, imported, preset=preset,
            ),
        }
    default_profile, keep_default = _default_profile_state(which)
    return {
        "ok": True,
        "verified": True,
        "base_url": base_url,
        "preset": pid,
        "default_profile": default_profile,
        "keep_default": bool(keep_default),
        "models": _provider_rows(
            items, base_url, taken, imported,
            preset=preset, native_meta=native_meta,
        ),
    }


def rescan_provider(body: dict | None = None) -> dict:
    """``POST /api/providers/rescan``: probe an already-configured hosted
    provider by reusing its saved ``base_url`` and credential (env, keyring,
    named slot or inline), never echoing the secret. Returns live model rows
    with ``already_imported`` flags and the keep-default state."""
    from .. import model_catalog

    body = body or {}
    which = "project" if str(body.get("file") or "user") == "project" else "user"
    path = config_path(which)
    try:
        flat, profiles = settings.validate_text(_read_text(path))
    except (ConfigError, OSError) as exc:
        raise ConfigError(f"Cannot read {path}: {exc}") from exc
    query = str(body.get("profile") or body.get("provider")
                or body.get("provider_id") or "").strip()
    found = providers.find_configured_profile(flat, profiles, query)
    if found is None:
        if query:
            raise ConfigError(f"no configured hosted provider matches {query!r}")
        raise ConfigError("No configured hosted provider to rescan.")
    profile_name, profile_body, pid = found
    saved_base = str(profile_body.get("base_url")
                     or flat.get("base_url") or "").strip()
    req_base = str(body.get("base_url") or "").strip()
    if req_base and saved_base and _norm_url(req_base) != _norm_url(saved_base):
        raise ConfigError(
            "Rescan uses the saved profile base_url; remove base_url or "
            "match the configured endpoint.")
    base_url = saved_base or req_base
    if not base_url:
        raise ConfigError("That profile has no base_url to probe.")
    if _url_origin(base_url) is None:
        raise ConfigError("Provider base URL must use http or https.")
    preset = None
    for p in CLOUD_PROVIDERS:
        if p["id"] == pid or p["base_url"].rstrip("/") == base_url.rstrip("/"):
            preset = p
            break
    key = providers.resolve_profile_api_key(profile_body, flat)
    if not key:
        key = providers.resolve_profile_api_key(flat, flat)
    if not key and preset and not any(
            profile_body.get(k) for k in
            ("api_key", "api_key_env", "api_key_ref", "api_key_keyring")):
        key = os.environ.get(str(preset.get("api_key_env") or ""), "")
    credential_source = "none"
    if key:
        if str(profile_body.get("api_key_ref") or "").strip():
            credential_source = "named_credential"
        elif str(profile_body.get("api_key_env") or "").strip():
            credential_source = "env"
        elif str(profile_body.get("api_key_keyring") or "").strip() \
                or secrets_store_ref_is_keyring(str(profile_body.get("api_key") or "")):
            credential_source = "keyring"
        else:
            credential_source = "inline"
    taken, imported = _existing_profile_index(which)
    error = ""
    items: list = []
    try:
        r = requests.get(
            base_url.rstrip("/") + "/models",
            headers=_probe_headers(pid, base_url, key), timeout=8)
        r.raise_for_status()
        payload = r.json()
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            items = payload.get("data") or payload.get("models") or []
        if not isinstance(items, list):
            items = []
    except Exception as e:
        error = f"{type(e).__name__}: {str(e)[:200]}"
    native_meta: dict[str, dict] = {}
    is_gemini = pid == "gemini" or "generativelanguage.googleapis.com" in base_url.lower()
    if not error and is_gemini and "/openai" in base_url.lower():
        native_meta = _probe_gemini_native_models(base_url, key)
    with STATE.lock:
        cfg = STATE.cfg
    if not model_catalog.is_local_base_url(base_url) \
            and model_catalog.catalog_enabled(cfg):
        _cached = model_catalog.read_cache(allow_stale=False)
        if _cached is None or _cached.get("bundled"):
            model_catalog.refresh_catalog(force=False, cfg=cfg)
    default_profile, keep_default = _default_profile_state(which)
    rows = _provider_rows(
        items if not error else
        [{"id": m} for m in (preset or {}).get("models", [])],
        base_url, taken, imported, preset=preset, native_meta=native_meta,
    )
    out = {
        "ok": not error,
        "verified": not error,
        "error": error,
        "base_url": base_url,
        "preset": pid,
        "provider": pid,
        "profile": profile_name,
        "default_profile": default_profile,
        "keep_default": bool(keep_default),
        "credential_source": credential_source,
        "models": rows,
    }
    return out


def secrets_store_ref_is_keyring(value: str) -> bool:
    try:
        from .. import secrets_store
        return secrets_store.is_keyring_ref(value)
    except Exception:
        return False


rescan_hosted_provider = rescan_provider


def refresh_provider_catalog(body: dict | None = None) -> dict:
    """``POST /api/providers/refresh``: force-refresh ``model_catalog.json``
    from ``models.dev/api.json`` (respects ``PEDACITO_OFFLINE``)."""
    from .. import model_catalog
    with STATE.lock:
        cfg = STATE.cfg
    return model_catalog.refresh_catalog(force=True, cfg=cfg)


def _catalog_cfg():
    """The live GUI config (or None) for read-only catalog status calls."""
    try:
        with STATE.lock:
            return STATE.cfg
    except Exception:
        return None


def catalog_status(body: dict | None = None) -> dict:
    """``GET /api/models/catalog``: signed catalog status payload."""
    from .. import model_catalog
    return model_catalog.catalog_status(_catalog_cfg())


model_catalog_status = catalog_status


def catalog_action(body: dict | None = None) -> dict:
    """``POST /api/models/catalog`` action dispatcher for the GUI catalog
    panel. Local-only actions (status/preview/import/rollback/pin) never
    perform network I/O; check/apply respect offline mode through
    ``model_catalog``."""
    from .. import model_catalog
    body = body if isinstance(body, dict) else {}
    action = str(body.get("action") or "status").strip().lower()
    cfg = _catalog_cfg()
    if action == "status":
        return model_catalog.catalog_status(cfg)
    if action == "check":
        return model_catalog.check_catalog_update(
            cfg, url=str(body.get("url") or "").strip() or None)
    if action == "preview":
        bundle = body.get("bundle_text")
        if bundle is None:
            bundle = body.get("bundle")
        if bundle is None:
            return {"ok": False, "error": "bundle_text is required"}
        return model_catalog.preview_catalog_bundle(bundle, cfg=cfg)
    if action == "apply":
        bundle = body.get("bundle_text")
        if bundle is None:
            bundle = body.get("bundle")
        if bundle is not None:
            return model_catalog.import_catalog_bundle(
                bundle, cfg=cfg, apply=True)
        return model_catalog.apply_catalog_update(
            cfg, url=str(body.get("url") or "").strip() or None)
    if action == "pin":
        rev = body.get("revision", body.get("pin", body.get("rev")))
        return model_catalog.pin_catalog_revision(rev, cfg=cfg)
    if action == "import":
        bundle = body.get("bundle_text")
        if bundle is None:
            bundle = body.get("bundle")
        if bundle is None:
            return {"ok": False, "error": "bundle_text is required"}
        return model_catalog.import_catalog_bundle(
            bundle, cfg=cfg,
            apply=bool(body.get("apply", False)),
            preview=bool(body.get("preview", False)))
    if action == "rollback":
        return model_catalog.rollback_catalog(cfg)
    return {"ok": False, "error": f"unknown catalog action: {action}"}


model_catalog_action = catalog_action


# --- named credential slots (F-04 / WP-9012) ---------------------------------
# A credential id may carry a provider + plan label (deepseek:coding_plan) and
# is stored in the user config's [credentials.<id>] table. The secret itself
# lives in the OS keyring (service "pedacito", account "credential:<id>") or in
# an environment variable named by api_key_env -- never in a config file.

_CREDENTIAL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:+\-]{0,127}")
_BILLING_MODES = ("payg", "token_plan", "coding_plan", "free")


def _credentials_from_text(text: str) -> dict:
    """The ``[credentials.<id>]`` tables currently in the config text."""
    try:
        flat, _profiles = settings.validate_text(text)
    except ConfigError:
        return {}
    creds = flat.get("credentials")
    return creds if isinstance(creds, dict) else {}


def _remove_credentials_table(text: str, cred_id: str) -> str:
    """Delete a whole ``[credentials.<id>]`` table (and any sub-table)."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    target = "credentials" + config_editor.SEP + cred_id
    drop = []
    for r in config_editor._regions(lines):
        if r["name"] == target or r["name"].startswith(target + config_editor.SEP):
            drop.append((r["line"], r["end"]))
    if not drop:
        return text
    for a, b in sorted(drop, reverse=True):
        del lines[a:b]
    while lines and not lines[-1].strip():
        lines.pop()
    return nl.join(lines) + nl


def credentials_payload() -> dict:
    """``GET /api/settings/credentials``: every named credential slot with its
    resolution status (Keyring / Env / Missing) and billing mode. Secrets are
    never included."""
    from .. import secrets_store
    text = _read_config_text(USER_CONFIG)
    creds = _credentials_from_text(text)
    rows = secrets_store.list_named_credentials(creds)
    return {"ok": True, "credentials": rows, "billing_modes": list(_BILLING_MODES)}


def save_credential(body: dict) -> dict:
    """``POST /api/settings/credentials``: store or rotate a named credential.

    ``store == "keyring"`` puts the secret in the OS keyring (``pedacito``
    service, ``credential:<id>`` account); ``store == "env"`` records an
    ``api_key_env`` name. A plaintext ``api_key`` is NEVER written to
    config.toml, and the project config target is refused outright (SEC-02)."""
    from .. import secrets_store
    body = body or {}
    cred_id = str(body.get("id") or "").strip()
    if not cred_id or not _CREDENTIAL_ID_RE.fullmatch(cred_id) \
            or ".." in cred_id or "/" in cred_id or "\\" in cred_id:
        raise ConfigError(
            "credential id must use letters, digits, '.', '_', ':', '+', '-' "
            "(max 128 characters)")
    if str(body.get("file") or "user") == "project":
        raise ConfigError(
            "Named credentials are USER-level only and can never be stored in "
            "a project's .pedacito.toml.")
    provider = str(body.get("provider") or "").strip()
    label = str(body.get("label") or "").strip()
    billing = str(body.get("billing_mode") or "payg").strip().lower()
    if billing not in _BILLING_MODES:
        raise ConfigError(
            "billing_mode must be one of: " + ", ".join(_BILLING_MODES))
    store = str(body.get("store") or "keyring").strip().lower()
    spec: dict = {"provider": provider, "label": label, "billing_mode": billing}
    if store == "env":
        env = str(body.get("api_key_env") or "").strip()
        if not env:
            raise ConfigError("Give the environment variable name (api_key_env).")
        spec["api_key_env"] = env
    else:
        secret = str(body.get("secret") or "").strip()
        if not secret:
            # Rotate with a blank secret means "keep the stored key".
            try:
                secret = secrets_store.resolve_named_credential(cred_id)
            except secrets_store.SecretStoreError:
                secret = ""
        if not secret:
            raise ConfigError(
                "Give a key to store, or set api_key_env. If the `keyring` "
                "package is not installed, install `pedacito[keyring]` or use "
                "an environment variable instead.")
        try:
            account = secrets_store.store_named_credential(cred_id, secret)
        except secrets_store.SecretStoreError as exc:
            raise ConfigError(
                f"Could not store the key in the OS keyring: {exc}. Install "
                "`pedacito[keyring]` or use api_key_env instead.") from exc
        spec["api_key_keyring"] = account

    text = _read_config_text(USER_CONFIG)
    text = config_editor._set_table_values(text, ("credentials", cred_id), spec)
    write_config(USER_CONFIG, text)
    with STATE.lock:
        STATE._user_cfg_stamp = None
        STATE._user_raw_prefs = None
        STATE._global_cfg_stamp = None
    return credentials_payload()


def delete_credential(body: dict) -> dict:
    """``POST /api/settings/credentials/delete``: remove a named credential's
    keyring secret (when keyring-backed) AND its ``[credentials.<id>]`` table."""
    from .. import secrets_store
    cred_id = str((body or {}).get("id") or "").strip()
    if not cred_id:
        raise ConfigError("credential id is required")
    text = _read_config_text(USER_CONFIG)
    creds = _credentials_from_text(text)
    spec = creds.get(cred_id) if isinstance(creds, dict) else None
    uses_keyring = not isinstance(spec, dict) or bool(spec.get("api_key_keyring"))
    if uses_keyring:
        try:
            secrets_store.delete_named_credential(cred_id)
        except secrets_store.SecretStoreError as exc:
            # An env-only credential or absent keyring still drops the table.
            if isinstance(spec, dict) and spec.get("api_key_keyring"):
                raise ConfigError(str(exc)) from exc
    if cred_id in creds:
        write_config(USER_CONFIG, _remove_credentials_table(text, cred_id))
    with STATE.lock:
        STATE._user_cfg_stamp = None
        STATE._user_raw_prefs = None
        STATE._global_cfg_stamp = None
    return credentials_payload()


def test_credential(body: dict) -> dict:
    """``POST /api/settings/credentials/test``: resolve the credential and,
    when a ``base_url`` is supplied, verify it live against the provider (one
    bounded GET). The secret value is never returned."""
    from .. import secrets_store
    cred_id = str((body or {}).get("id") or "").strip()
    if not cred_id:
        raise ConfigError("credential id is required")
    text = _read_config_text(USER_CONFIG)
    creds = _credentials_from_text(text)
    spec = creds.get(cred_id)
    if not isinstance(spec, dict):
        raise ConfigError(f"no credential named {cred_id!r}")
    try:
        key = secrets_store.resolve_named_credential(cred_id, spec)
    except secrets_store.SecretStoreError as exc:
        return {"ok": False, "id": cred_id, "resolved": False, "detail": str(exc)}
    if not key:
        return {"ok": False, "id": cred_id, "resolved": False,
                "detail": "the credential is not set (no keyring value and no "
                          "environment variable)."}
    out = {"ok": True, "id": cred_id, "resolved": True,
           "provider": str(spec.get("provider") or ""),
           "billing_mode": str(spec.get("billing_mode") or "payg")}
    base_url = str((body or {}).get("base_url") or "").strip()
    if base_url:
        probe = probe_server(base_url, key, "user", "")
        out["verified"] = bool(probe.get("ok"))
        out["error"] = probe.get("error", "")
        out["models"] = [str(m) for m in (probe.get("models") or [])]
    return out


def import_hosted_models(body: dict) -> dict:
    """`POST /api/providers/import`: the hosted-provider dialog's "import N
    models in one click". Every selected model becomes its own profile, named
    after the MODEL (sanitized and uniquified against the file's profiles --
    never after the vendor), all sharing the dialog's base URL and key (or
    env var) and the preset's hosted budgets.

    `body`: {preset_id?, base_url?, api_key?, api_key_env?, file?,
             models: [{model, profile_name?, context_tokens?, set_default?}]}.
    Names that already exist are skipped, not duplicated."""
    from .. import model_catalog, providers

    body = body or {}
    pid = str(body.get("preset_id") or "").strip().lower()
    preset = _preset_by_id(pid) if pid and pid != "custom" else None
    base_url = str(body.get("base_url")
                   or (preset or {}).get("base_url") or "").strip()
    if not base_url and not (body.get("reuse_profile") or body.get("profile")):
        raise ConfigError("Give the provider base URL first.")
    sels = body.get("models")
    if not isinstance(sels, list) or not sels:
        raise ConfigError("Pick at least one model to import.")
    api_key = str(body.get("api_key") or "").strip()
    api_key_env = "" if api_key else (
        str(body.get("api_key_env") or "").strip()
        or str((preset or {}).get("api_key_env") or ""))
    api_key_ref = str(body.get("api_key_ref") or "").strip()
    api_key_keyring = str(body.get("api_key_keyring") or "").strip()
    reuse_profile = str(body.get("reuse_profile") or body.get("profile")
                        or "").strip()
    reuse_provider = ""
    ctx = int((preset or {}).get("context_tokens") or 0)
    which = "project" if str(body.get("file") or "user") == "project" else "user"
    # SEC-02: refuse a plaintext API key aimed at the project config.
    if api_key and which == "project":
        raise ConfigError(
            "API keys are stored in your USER config only, never in a "
            "project's .pedacito.toml. Import the hosted provider while "
            "editing the user config, or store the key in the OS keyring / an "
            "environment variable.")
    path = config_path(which)
    text = _read_config_text(path)
    if reuse_profile:
        existing_flat, existing_profiles = settings.validate_text(text)
        src = existing_profiles.get(reuse_profile)
        if not isinstance(src, dict):
            raise ConfigError(f"no profile named {reuse_profile!r} to reuse")
        reuse_provider = str(src.get("provider") or "").strip().lower()
        saved_base = str(src.get("base_url")
                         or existing_flat.get("base_url") or "").strip()
        req_base = str(body.get("base_url") or "").strip()
        if req_base and saved_base \
                and _norm_url(req_base) != _norm_url(saved_base):
            raise ConfigError(
                "Credential reuse uses the saved profile base_url; remove "
                "base_url or match the configured endpoint.")
        if saved_base:
            base_url = saved_base
        elif not base_url:
            base_url = req_base
        if not api_key and not api_key_env:
            api_key = str(src.get("api_key") or "").strip()
            api_key_env = str(src.get("api_key_env") or "").strip()
            api_key_ref = str(src.get("api_key_ref") or "").strip()
            api_key_keyring = str(src.get("api_key_keyring") or "").strip()
        if not pid:
            src_provider = str(src.get("provider") or "").strip().lower()
            found_p = providers.find_configured_profile(
                existing_flat, existing_profiles, reuse_profile)
            pid = found_p[2] if found_p else src_provider
            preset = next((p for p in CLOUD_PROVIDERS if p["id"] == pid),
                          None)
            if not base_url:
                base_url = str((preset or {}).get("base_url") or "").strip()
        if api_key and which == "project":
            raise ConfigError(
                "API keys are stored in your USER config only, never in a "
                "project's .pedacito.toml. Rescan the provider in the user "
                "config, or store the key in the OS keyring / environment.")
    if not base_url:
        raise ConfigError("Give the provider base URL first.")
    known = set(config_editor.profile_names(text))
    imported: list[str] = []
    skipped: list[str] = []
    default = ""
    # The "hosted provider" dialog can also be aimed at a local server. Strata/
    # Avalon answer a public /health naming their service and context window;
    # use it so a local-MoE server is not forced into tier="hosted".
    from .. import servers as servers_mod
    # A loopback override of a named hosted preset (e.g. a local Mistral/
    # Gemini mock or forward proxy) stays hosted; a custom loopback target
    # keeps the local-runtime detection so Strata/Lemonade still classify.
    preset_is_hosted = bool(
        preset and preset.get("id") != "strata"
        and preset.get("provider") != "strata")
    is_local = servers_mod.is_local_url(base_url) and not preset_is_hosted
    local_provider = ""
    if is_local:
        root = servers_mod._root(base_url)
        try:
            r = requests.get(root + "/health", timeout=1.5)
            data = r.json() if getattr(r, "status_code", 0) == 200 else None
        except Exception:
            data = None
        if isinstance(data, dict) and \
                str(data.get("service") or "").lower() in ("strata", "avalon"):
            local_provider = str(data["service"]).lower()
    for sel in sels:
        if not isinstance(sel, dict):
            continue
        mid = _clean_model_id(sel.get("model") or sel.get("model_id") or "")
        if not mid:
            raise ConfigError("Each imported model needs its exact model id.")
        raw_name = str(sel.get("profile_name") or "").strip()
        # The profile name defaults to the sanitized MODEL id; a name typed
        # in the dialog's slug column wins, and collisions get `_2`, `_3`...
        # (`_suggest_profile_name` consumes its `taken` set, so it gets a
        # copy: the suggestion must not look "already taken" on the next
        # line — `known` itself grows only through real imports below.)
        name = _sanitize_profile_name(raw_name) if raw_name \
            else _suggest_profile_name(mid, set(known))
        if not name or not PROFILE_NAME_RE.fullmatch(name):
            raise ConfigError(
                f"profile name {raw_name!r} must use letters, digits, '-' and "
                f"'_' (starting with a letter or digit, max "
                f"{_MAX_PROFILE_NAME} characters)")
        if name in known:
            skipped.append(name)
            if sel.get("set_default"):
                default = default or name
            continue
        if local_provider:
            # A local Strata/Avalon reached through this dialog: a local-MoE
            # runtime, not a cloud API. WP-8106: do NOT pin the /health-probed
            # window (local_ctx) -- it is the server's current setting, stale
            # as an explicit pin; auto-fit/calibrate size the window instead.
            values: dict = {"base_url": base_url, "model": mid,
                            "provider": local_provider, "tier": "local-moe"}
        elif is_local:
            # Any other local server (Lemonade/LM Studio/llama.cpp): classify
            # it like the scan would, not as a hosted tier.
            values = {"base_url": base_url, "model": mid}
            tier = config_mod._guess_tier(name, values) or ""
            if tier:
                values["tier"] = tier
        else:
            values = {"base_url": base_url, "model": mid, "tier": "hosted",
                      "json_mode": "object",
                      "max_read_tokens": _CLOUD_READ_TOKENS}
            try:
                sel_ctx = int(sel.get("context_tokens")
                              or sel.get("context_length") or 0)
            except (TypeError, ValueError):
                sel_ctx = 0
            if sel_ctx <= 0:
                meta = model_catalog.lookup_model_meta(
                    base_url, mid, allow_fetch=False)
                sel_ctx = int(meta.get("context_tokens") or 0)
            if sel_ctx <= 0:
                sel_ctx = ctx
            if sel_ctx > 0:
                values["context_tokens"] = sel_ctx
            preset_pid = str((preset or {}).get("id") or "").strip().lower()
            if preset_pid and providers.provider_by_id(preset_pid) is not None:
                values["provider"] = preset_pid
            elif (preset or {}).get("provider") == "gemini":
                values["provider"] = "gemini"
            elif reuse_provider and providers.provider_by_id(
                    reuse_provider) is not None:
                values["provider"] = reuse_provider
            # The provider table wins where a surface deviates from the generic
            # hosted default (Anthropic rejects json_object and cannot cache).
            values.update(providers.profile_overrides(base_url, mid))
            # WP-91104: verified signed-catalog pricing lands on the profile so
            # strict_cost_budget works out of the box (no unknown_pricing stop
            # and no manual TOML pricing edit). Only a signed-verified entry
            # binds, and only when the row's own provenance marker agrees;
            # WP-9806A estimates stay resolver-driven.
            values.update(_verified_catalog_import_prices(base_url, mid, sel))
            # WP-9806A: persist only verified Tier-1 provider-reported prices;
            # catalog/built-in/unverified host estimates stay resolver-driven.
            # Provider-reported (live) quotes win over the signed snapshot.
            values.update(_verified_provider_import_prices(sel))
        if api_key:
            values["api_key"] = api_key
        elif api_key_env:
            values["api_key_env"] = api_key_env
        elif api_key_ref:
            values["api_key_ref"] = api_key_ref
        elif api_key_keyring:
            values["api_key_keyring"] = api_key_keyring
        text = config_editor.add_profile(text, name, values)
        known.add(name)
        imported.append(name)
        if sel.get("set_default"):
            default = name
    if not imported and not skipped:
        raise ConfigError("Nothing to import: the selection was empty.")
    if default:
        if default not in config_editor.profile_names(text):
            raise ConfigError(f"default profile '{default}' was not imported")
        text = settings.set_values(text, {"default_profile": default})
    write_config(path, text)
    with STATE.lock:
        requested = STATE.profile_request
    # As with a one-click add: the dialog's chosen default wins, otherwise
    # the profile the user was running stays selected.
    out = reload_state_config(profile=default or requested or None)
    out["imported"] = imported
    out["skipped"] = skipped
    out["default_profile"] = default or out["active_profile"]
    out["preset"] = pid
    out["base_url"] = base_url
    out["uses_env"] = bool(api_key_env and not api_key)
    if api_key_ref:
        out["api_key_ref"] = api_key_ref
    return out
