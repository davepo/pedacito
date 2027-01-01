"""TOML loading, layering, profile merge and trust filtering for Pedacito.

Split out of the single-module `pedacito.config` in WP-5001A. Every name is
re-exported from `pedacito.config`, so existing imports keep working.
"""

from __future__ import annotations

import difflib
import json
import os
import sys
import tomllib
from pathlib import Path

from . import budgets as _budgets
from . import endpoints as _endpoints
from . import paths as _paths
from .schema import (
    _ENUM_EMPTY_OK,
    _ENUM_FIELDS,
    _FIELDS,
    _JSON_MODE_ALIASES,
    _NONE_WORDS,
    _OPTIONAL_TYPES,
    _RUNTIME_ONLY_FIELDS,
    _SECTIONS,
    _TABLE_FIELDS,
    _TUPLE_FIELDS,
    Config,
    ConfigError,
    EXEC_FIELDS,
    NOTIFY_EVENTS,
    PRESETS,
    PRESET_TIERS,
    PROFILE_EXTRA_FIELDS,
    PROFILE_SECTION,
    RETIRED_FIELDS,
    USER_ONLY_FIELDS,
    _canonical,
    _normalise_kv_quant,
    normalize_specialty,
)


def _live_config():
    """The `pedacito.config` package, resolved lazily for monkeypatch parity."""
    import pedacito.config as _cfg_pkg
    return _cfg_pkg


def _flatten(data: dict, path: Path, *,
             strict_unknown: bool = False) -> tuple[dict, dict]:
    """Accept flat keys and named sections; keep unknown user data intact.

    Returns (settings, profiles), where profiles are named override sets
    (`[profiles.qwen]` tables). Unknown keys are never applied to `Config`,
    but custom/plugin keys in user-authored configs are tolerated (the file is
    read-only here, so they stay preserved on disk through `--upgrade` too).
    Near-miss typos of real settings are still reported with a suggestion, and
    `strict_unknown=True` keeps project-config validation strict.
    """
    from .. import migrations as _migrations
    try:
        data = _migrations.migrate_raw_config_dict(data, path=path)
    except _migrations.MigrationError as exc:
        raise ConfigError(str(exc)) from exc
    flat: dict = {}
    profiles: dict = {}
    unknown: list[str] = []
    profile_unknown: list[tuple[str, list[str]]] = []

    def _is_typo(name: str) -> bool:
        bare = name.strip("[]").split(".")[-1]
        return bool(difflib.get_close_matches(bare, _FIELDS, n=1, cutoff=0.7))

    data = dict(data)
    for name, body in (data.pop(PROFILE_SECTION, None) or {}).items():
        if not isinstance(body, dict):
            raise ConfigError(f"{path}: [profiles.{name}] must be a table")
        body = {k: v for k, v in body.items()
                if _canonical(k) not in _RUNTIME_ONLY_FIELDS
                and _canonical(k) not in RETIRED_FIELDS}
        # `tier` is a preset selector consumed by _apply_preset, not a setting.
        bad = [k for k in body
               if _canonical(k) not in _FIELDS
               and _canonical(k) not in PROFILE_EXTRA_FIELDS
               and k != "tier"]
        if bad:
            if strict_unknown:
                raise ConfigError(f"{path}: [profiles.{name}] unknown setting(s): "
                                  f"{', '.join(bad)}")
            typos = [k for k in bad if _is_typo(k)]
            if typos:
                profile_unknown.append((name, typos))
            # Custom profile keys are tolerated but not applied; the TOML
            # text itself is never rewritten by config loading.
        profiles[name] = {
            _canonical(k): v for k, v in body.items()
            if _canonical(k) in _FIELDS
            or _canonical(k) in PROFILE_EXTRA_FIELDS
            or k == "tier"
        }
    for key, value in data.items():
        if _canonical(key) in _RUNTIME_ONLY_FIELDS:
            # Accepted but never applied: `safe_mode` is CLI/runtime only.
            continue
        if _canonical(key) in RETIRED_FIELDS:
            # WP-8106: removed settings (no runtime reader). Accepted so an
            # existing file keeps loading, but never applied.
            continue
        if isinstance(value, dict) and _canonical(key) not in _TABLE_FIELDS:
            if key not in _SECTIONS:
                unknown.append(f"[{key}]")
                continue
            for k, v in value.items():
                field = _canonical(k)
                if field in _RUNTIME_ONLY_FIELDS or field in RETIRED_FIELDS:
                    continue
                if field in _FIELDS:
                    flat[field] = v
                else:
                    unknown.append(f"{key}.{k}")
        elif _canonical(key) in _FIELDS:
            flat[_canonical(key)] = value
        else:
            unknown.append(key)
    if profile_unknown:
        name, bad = profile_unknown[0]
        raise ConfigError(f"{path}: [profiles.{name}] unknown setting(s): "
                          f"{', '.join(bad)}")
    if unknown:
        if strict_unknown:
            to_report = unknown
        else:
            # Tolerate genuine custom/plugin keys; still catch near-miss
            # typos of known settings so a misspelled option is not silent.
            to_report = [u for u in unknown if _is_typo(u)]
        if to_report:
            lines = [f"{path}: unknown setting(s):"]
            for u in to_report:
                bare = u.strip("[]").split(".")[-1]
                near = difflib.get_close_matches(bare, _FIELDS, n=1, cutoff=0.7)
                lines.append(f"  {u}" + (f"   did you mean '{near[0]}'?" if near else ""))
            lines.append("Run `pedacito config` to see every valid setting.")
            raise ConfigError("\n".join(lines))
    return flat, profiles


def _coerce(name: str, value, path: Path | None = None):
    """Convert a raw TOML value to its Config field's type; forgives
    int-for-float and list-for-tuple, strict about everything else."""
    where = f"{path}: " if path else ""
    if name in PROFILE_EXTRA_FIELDS:
        # CFG-04: profile-only bookkeeping fields written by the scan/import
        # (model_size_bytes, sort_order, labels, recipe). Coerce by declared
        # type instead of assuming every extra field is an int.
        expected_type = PROFILE_EXTRA_FIELDS[name]
        if expected_type is int:
            try:
                if isinstance(value, bool):
                    raise ValueError(value)
                return max(0, int(value))
            except (TypeError, ValueError):
                raise ConfigError(
                    f"{where}{name} must be a whole number of bytes, "
                    f"got {value!r}")
        if expected_type is list:
            if isinstance(value, (list, tuple)):
                return [str(x) for x in value]
            raise ConfigError(
                f"{where}{name} must be a list, got {value!r}")
        if expected_type is str:
            if isinstance(value, str):
                return str(value)
            raise ConfigError(
                f"{where}{name} must be a string, got {value!r}")
        if expected_type is dict:
            if isinstance(value, dict):
                return dict(value)
            raise ConfigError(
                f"{where}{name} must be a table, got {value!r}")
        raise ConfigError(
            f"{where}{name} must be a whole number of bytes, "
            f"got {value!r}")
    if name == "ca_bundle_path":
        if not isinstance(value, str):
            raise ConfigError(
                f"{where}{name} must be a path string, got {value!r}")
        try:
            from .. import net as _net
            return _net.validate_ca_bundle(value)
        except Exception as exc:
            raise ConfigError(f"{where}{name}: {exc}") from exc
    if name in ("http_proxy", "https_proxy", "proxy"):
        if not isinstance(value, str):
            raise ConfigError(
                f"{where}{name} must be a proxy URL string, got {value!r}")
        try:
            from .. import net as _net
            return _net.validate_proxy_url(value, label=name)
        except Exception as exc:
            raise ConfigError(f"{where}{name}: {exc}") from exc
    if name in ("max_cost", "daily_max_cost",
                "enterprise_price_input_per_mtok",
                "enterprise_price_output_per_mtok",
                "enterprise_price_cached_per_mtok",
                "enterprise_price_cache_write_per_mtok",
                "enterprise_price_reasoning_per_mtok"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(
                f"{where}{name} must be a non-negative number, got {value!r}")
        if float(value) < 0 or float(value) != float(value) \
                or float(value) in (float("inf"), float("-inf")):
            raise ConfigError(
                f"{where}{name} must be a finite non-negative number, "
                f"got {value!r}")
        return float(value)
    if name == "vertex_token_expires_at":
        if isinstance(value, str):
            try:
                value = float(value.strip())
            except ValueError as exc:
                raise ConfigError(
                    f"{where}{name} must be a Unix timestamp or 0.0, "
                    f"got {value!r}") from exc
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(
                f"{where}{name} must be a Unix timestamp or 0.0, got {value!r}")
        if float(value) < 0:
            raise ConfigError(
                f"{where}{name} must be non-negative, got {value!r}")
        return float(value)
    target = _FIELDS[name].type
    if isinstance(target, str):  # from __future__ annotations
        target = {"str": str, "float": float, "int": int, "bool": bool}.get(
            target, target)
    if name == "vram_gb":
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ConfigError(
                f"{where}{name} must be a positive whole number of gigabytes, "
                f"got {value!r}")
        return value
    if name in ("k_cache_quant", "v_cache_quant"):
        return _normalise_kv_quant(value)
    if name == "model_arch":
        norm = str(value or "").strip().lower().replace("-", "_")
        if norm in ("", "auto", "none", "default"):
            return ""
        if norm in ("dense", "moe"):
            return norm
        raise ConfigError(f"{where}{name} must be 'dense', 'moe' or empty, "
                          f"got {value!r}")
    if name == "model_quant":
        return str(value or "").strip().lower()
    if name == "persona_pack":
        if not isinstance(value, str):
            raise ConfigError(
                f"{where}{name} must be a persona pack id string, got {value!r}")
        from ..personas import PersonaPackError, validate_persona_pack_id
        try:
            return validate_persona_pack_id(value, allow_default=True)
        except PersonaPackError as exc:
            raise ConfigError(f"{where}{name}: {exc}") from exc
    if name == "kv_cache_bytes_per_token":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ConfigError(
                f"{where}{name} must be a non-negative whole number of bytes, "
                f"got {value!r}")
        return value
    if name == "idle_compact_seconds":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ConfigError(
                f"{where}{name} must be a non-negative whole number of seconds "
                f"(0 = disabled), got {value!r}")
        return value
    if name == "max_read_batch_workers":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(
                f"{where}{name} must be a whole number from 1 to 8, "
                f"got {value!r}")
        return max(1, min(8, value))
    if name == "context_compaction_ratio":
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not 0.0 < float(value) <= 1.0:
            raise ConfigError(
                f"{where}{name} must be greater than 0 and at most 1, "
                f"got {value!r}")
        return float(value)
    if name == "semantic_router_threshold":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(
                f"{where}{name} must be a number from 0.0 to 1.0, "
                f"got {value!r}")
        return min(1.0, max(0.0, float(value)))
    if name == "semantic_router_model":
        if not isinstance(value, str):
            raise ConfigError(f"{where}{name} must be a model id string, "
                              f"got {value!r}")
        from .. import semantic_router as semantic_router_mod
        text = value.strip()
        if not text:
            return semantic_router_mod.DEFAULT_ROUTER_MODEL
        return semantic_router_mod.ROUTER_MODEL_ALIASES.get(text, text)
    if name == "max_parallel_sessions":
        if isinstance(value, bool) or not isinstance(value, int) \
                or not 1 <= value <= 16:
            raise ConfigError(
                f"{where}{name} must be a whole number from 1 to 16, "
                f"got {value!r}")
        return value
    if name == "mcp_codemode_max_calls":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(
                f"{where}{name} must be a whole number from 1 to 32, "
                f"got {value!r}")
        return max(1, min(32, value))
    if name == "mcp_codemode_timeout":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(
                f"{where}{name} must be a whole number from 1 to 60, "
                f"got {value!r}")
        return max(1, min(60, value))
    if name == "notify_webhook_events":
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{where}{name} must be a list of events, e.g. "
                              '["done", "failed"]')
        events = [str(v).strip().lower() for v in value]
        bad = [v for v in events if v not in NOTIFY_EVENTS]
        if bad:
            raise ConfigError(f"{where}{name} has unknown event(s) "
                              f"{', '.join(bad)}; choose from "
                              f"{', '.join(NOTIFY_EVENTS)}")
        return list(dict.fromkeys(events))
    if name == "json_mode":
        norm = _JSON_MODE_ALIASES.get(str(value).strip().lower())
        if norm is None:
            raise ConfigError(
                f"{where}{name} must be 'schema' or 'object', got {value!r}"
                "  ('json_object' / 'json' mean 'object';"
                " 'json_schema' means 'schema')")
        return norm
    if name == "tool_mode":
        norm = str(value).strip().lower()
        if norm not in ("grammar", "native", "plain"):
            raise ConfigError(f"{where}{name} must be 'grammar', 'native' or "
                              f"'plain', got {value!r}")
        return norm
    if name == "edit_style":
        norm = str(value).strip().lower()
        if norm in _NONE_WORDS:
            return None
        if norm not in ("quote", "anchor"):
            raise ConfigError(f"{where}{name} must be 'quote' or 'anchor' "
                              "(leave it out to let the model card decide), "
                              f"got {value!r}")
        return norm
    if name in _OPTIONAL_TYPES:
        want = _OPTIONAL_TYPES[name]
        if want is bool:
            if not isinstance(value, bool):
                raise ConfigError(
                    f"{where}{name} should be true or false (leave it out to "
                    f"let the model card decide), got {value!r}")
            return value
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or value < 0:
            raise ConfigError(
                f"{where}{name} should be a non-negative number (leave it out "
                f"to use the global value), got {value!r}")
        return float(value)
    if name == "mcp_servers":
        # Two accepted formats: the legacy list of stdio command strings (kept
        # as a tuple, so the `mcp` action's catalog path is unchanged), or the
        # named [mcp_servers.<name>] server tables (kept as a dict of dicts).
        if isinstance(value, dict):
            out: dict = {}
            for k, v in value.items():
                if not isinstance(v, dict):
                    raise ConfigError(
                        f"{where}[mcp_servers.{k}] must be a table with "
                        "command/args (stdio) or url (HTTP) keys")
                out[str(k)] = dict(v)
            return out
        if isinstance(value, (list, tuple)):
            return tuple(str(v) for v in value)
        raise ConfigError(f"{where}{name} must be a list of command strings "
                          "or [mcp_servers.<name>] tables")
    if name == "specialties":
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{where}{name} must be a list of tags, e.g. "
                              '["coding", "testing_qa"]')
        out: list[str] = []
        for v in value:
            slug = normalize_specialty(v, where)
            if slug and slug not in out:
                out.append(slug)
        return tuple(out)
    if name == "shell_allowlist_by_project":
        # { project root = [pattern, ...] }; keys stay as written (the
        # consumer normalises them), values become tuples of strings.
        if not isinstance(value, dict):
            raise ConfigError(
                f"{where}{name} must be a table mapping project roots to "
                'allow-rule lists, e.g. { "/path/to/proj" = ["pytest *"] }')
        out: dict = {}
        for k, v in value.items():
            if not isinstance(v, (list, tuple)):
                raise ConfigError(
                    f"{where}{name}[{k!r}] must be a list of patterns, "
                    'e.g. ["pytest *", "cargo test *"]')
            out[str(k)] = tuple(str(p) for p in v)
        return out
    if name in _TUPLE_FIELDS:
        if not isinstance(value, (list, tuple)):
            example = ('["pytest", "python"]' if name == "shell_allowlist"
                       else '[".jinja", ".proto"]' if name == "extra_extensions"
                       else '["a", "b"]')
            raise ConfigError(f"{where}{name} must be a list, e.g. {example}")
        return tuple(str(v) for v in value)
    if name == "model_policy_rules":
        # WP-9618 Repair 1: custom policy rules are a list[dict]; validate the
        # shape here (the same shape the GUI settings route enforces) instead
        # of letting arbitrary junk reach the policy resolver.
        if value is None:
            return []
        if not isinstance(value, list):
            raise ConfigError(
                f"{where}{name} must be a list of rule mappings, e.g. "
                '[{ when = { ... }, profile = "name" }]')
        for item in value:
            if not isinstance(item, dict):
                raise ConfigError(
                    f"{where}{name} entries must be mappings")
            if not isinstance(item.get("when"), dict):
                raise ConfigError(
                    f"{where}{name} rules need a 'when' mapping")
        return value
    if name in _TABLE_FIELDS:
        if not isinstance(value, dict):
            raise ConfigError(
                f"{where}{name} must be a table, e.g. "
                f"[profiles.NAME.{name}] with keys underneath")
        return dict(value)
    if name == "language":
        from .. import i18n
        if i18n.is_valid_lang(value):
            return i18n.normalize_lang(value)
    if name in ("thinking_level", "max_thinking_level"):
        if not isinstance(value, str):
            raise ConfigError(
                f"{where}{name} should be str, "
                f"got {type(value).__name__} ({value!r})")
        norm = value.strip().lower()
        norm = {"minimal": "low", "max": "xhigh", "none": "off"}.get(norm, norm)
        if name == "thinking_level" and norm == "auto":
            norm = "default"
        if norm not in _ENUM_FIELDS[name]:
            raise ConfigError(
                f"{where}{name} must be one of "
                f"{', '.join(repr(v) for v in _ENUM_FIELDS[name])}, got {value!r}")
        return norm
    if name in _ENUM_FIELDS:
        norm = str(value).strip().lower()
        if norm not in _ENUM_FIELDS[name]:
            raise ConfigError(
                f"{where}{name} must be one of "
                f"{', '.join(repr(v) for v in _ENUM_FIELDS[name] if v or name in _ENUM_EMPTY_OK)}"
                f", got {value!r}")
        return norm
    if target is float and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    if target in (str, int, float, bool) and not isinstance(value, target):
        raise ConfigError(
            f"{where}{name} should be {target.__name__}, "
            f"got {type(value).__name__} ({value!r})")
    return value


def _read_utf8_toml(path: Path) -> dict:
    """Read `path` as a UTF-8 TOML document, raising `ConfigError` on any
    decode or parse problem.

    The bytes are read raw first so a UTF-16 file -- the default
    `Out-File -Encoding Unicode` on Windows PowerShell writes a `\\xff\\xfe`
    BOM and NUL bytes -- is refused with a clear message instead of crashing
    with an unhandled `UnicodeDecodeError` (BUG-04). A UTF-8 BOM is stripped
    cleanly. Shared by `load` and by `pedacito trust`'s pre-trust validation.
    """
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ConfigError(f"{path}: could not be read: {e}") from e
    head = raw[:256]
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in head:
        # No "Config error: " prefix here: `cli.main` already formats a
        # raised `ConfigError` that way, and `pedacito trust` prints this
        # message directly (R2-BUG-07: it used to read "Config error:
        # Config error: ...").
        raise ConfigError(
            f"{path} appears to be UTF-16 (not UTF-8). "
            "On Windows PowerShell, re-save as UTF-8 "
            "(e.g. Set-Content -Encoding utf8).")
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ConfigError(f"{path}: not valid UTF-8: {e}") from e
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: invalid TOML: {e}") from e


def validate_utf8_toml(path: Path) -> str | None:
    """`None` when `path` is valid UTF-8 TOML, else a one-line error message.

    `pedacito trust` calls this BEFORE pinning a `.pedacito.toml` or
    `.pedacito/policy.toml` as trusted, so a UTF-16 or syntactically broken
    file is refused (exit code 2) rather than trusted (BUG-04)."""
    try:
        _read_utf8_toml(path)
    except ConfigError as e:
        return str(e)
    return None


def _read(path: Path, *, strict_unknown: bool = False) -> tuple[dict, dict]:
    """Parse one TOML config file into (settings, profiles)."""
    return _flatten(_read_utf8_toml(path), path, strict_unknown=strict_unknown)


TRUST_FILE = "trusted_projects.json"


def _trust_path() -> Path:
    return _live_config().USER_CONFIG.parent / TRUST_FILE


def _file_digest(path: Path) -> str:
    import hashlib
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def _trust_path_live() -> Path:
    """Call `_trust_path`, honouring a test monkeypatch on the package."""
    return getattr(_live_config(), "_trust_path", _trust_path)()


def is_trusted(config_path: Path) -> bool:
    """Whether the project config at `config_path` was approved (and not
    edited since) with `pedacito trust`."""
    try:
        data = json.loads(_trust_path_live().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return data.get(str(Path(config_path).resolve())) == _file_digest(config_path)


def trust_project(config_path: Path) -> Path:
    """Record the current contents of a project config as trusted."""
    tp = _trust_path_live()
    try:
        data = json.loads(tp.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[str(Path(config_path).resolve())] = _file_digest(config_path)
    from .. import isolation as _isolation
    with _isolation.owner_config_change():
        tp.parent.mkdir(parents=True, exist_ok=True)
        _isolation.owner_write_bytes(
            tp, json.dumps(data, indent=1).encode("utf-8"), mode=0o600)
    return tp


def add_project_shell_pattern(project_root, pattern: str) -> bool:
    """Persist one scoped allow-rule into the user config's
    `shell_allowlist_by_project` map, comment-preserving and with a `.bak`.
    Returns True when the file changed; False when the rule was already
    there or the config could not be read/validated/written (the caller's
    live Config update still applies for this session). The user config is
    always trusted, so no `pedacito trust` step is involved."""
    from .. import config_editor, security
    root = security.normalize_project_root(project_root)
    pattern = str(pattern or "").strip()
    if not root or not pattern:
        return False
    path = Path(_live_config().USER_CONFIG)
    try:
        text = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    except OSError:
        return False
    try:
        data = tomllib.loads(text) if text.strip() else {}
    except ValueError:
        return False
    existing: dict = {}
    for scope in (data, data.get("universal") or {}):
        if isinstance(scope, dict) and isinstance(
                scope.get("shell_allowlist_by_project"), dict):
            existing = scope["shell_allowlist_by_project"]
            break
    merged: dict = {}
    for k, v in existing.items():
        nk = security.normalize_project_root(k)
        if not nk:
            continue
        pats = merged.setdefault(nk, [])
        for p in (v if isinstance(v, (list, tuple)) else ()):
            p = str(p).strip()
            if p and p not in pats:
                pats.append(p)
    pats = merged.setdefault(root, [])
    if pattern in pats:
        return False
    pats.append(pattern)
    new_text = config_editor.set_values(
        text, {"shell_allowlist_by_project": merged})
    try:
        config_editor.validate_text(new_text)
    except ConfigError:
        return False
    try:
        from .. import isolation as _isolation
        with _isolation.owner_config_change():
            if path.exists():
                _isolation.owner_write_bytes(
                    path.with_name(path.name + ".bak"),
                    path.read_bytes(), mode=0o600)
            path.parent.mkdir(parents=True, exist_ok=True)
            _isolation.owner_write_bytes(
                path, new_text.encode("utf-8"), mode=0o600)
    except OSError:
        return False
    return True


_warned_untrusted: set[str] = set()


def _drop_untrusted(path: Path, settings: dict, root, quiet: bool = False
                    ) -> dict:
    """`settings` minus the execution-capable keys when the project config is
    not trusted (with one warning per file per process)."""
    bad = [k for k in settings if k in EXEC_FIELDS]
    if not bad or _live_config().is_trusted(path):
        return settings
    key = str(path)
    if not quiet and key not in _live_config()._warned_untrusted:
        _live_config()._warned_untrusted.add(key)
        print(f"[config] ignoring {', '.join(bad)} from {path}: a project "
              "config can only run commands, change the model endpoint or "
              "credentials, or widen network and shell access after you "
              "approve it. Review the file, then run `pedacito trust`.",
              file=sys.stderr)
    return {k: v for k, v in settings.items() if k not in EXEC_FIELDS}


_user_only_warned: set[str] = set()


def _drop_user_only(path: Path, settings: dict, root,
                    quiet: bool = False) -> dict:
    """`settings` minus the USER_ONLY_FIELDS (read/write boundary roots), which
    a project config can NEVER set -- not even one trusted via `pedacito
    trust`. One warning per file per process."""
    bad = [k for k in settings if k in USER_ONLY_FIELDS]
    # A project may narrow delegation to local models. Only the owner can
    # opt into sending work to a hosted provider, including via a profile.
    if settings.get("auto_route_allow_hosted", False) is not False:
        bad.append("auto_route_allow_hosted")
    if not bad:
        return settings
    key = str(path)
    if not quiet and key not in _user_only_warned:
        _user_only_warned.add(key)
        print(
            f"[config] ignoring {', '.join(bad)} from {path}: these are "
            "user-only settings and can never be set by a project config, "
            "even one you have trusted. Set them in your user config "
            "(or --config) instead.",
            file=sys.stderr)
    return {k: v for k, v in settings.items() if k not in bad}


_missing_credential_warned: set[str] = set()


def _resolve_named_credential(cfg) -> None:
    """Resolve ``cfg.api_key_ref`` from the USER-level ``[credentials.<id>]``
    table into ``api_key_env`` / ``api_key_keyring`` / ``billing_mode``.

    Precedence for the effective key (WP-9012 / F-04): an explicit
    ``api_key_env`` (a non-default source) beats everything; otherwise
    ``api_key_ref`` beats a direct ``api_key_keyring`` and the inline
    ``api_key`` (whose plaintext lint stays active -- this never writes a
    literal key). The named credential's ``billing_mode`` labels the slot for
    spend telemetry and the per-credential rate-limit cooldown scope.
    """
    ref = str(getattr(cfg, "api_key_ref", "") or "").strip()
    if not ref:
        return
    credentials = getattr(cfg, "credentials", None) or {}
    spec = credentials.get(ref)
    if not isinstance(spec, dict):
        if ref not in _missing_credential_warned:
            _missing_credential_warned.add(ref)
            print(
                f"[config warning] api_key_ref names credential slot {ref!r}, "
                "but no [credentials." + ref + "] table exists in the user "
                "config; the inline api_key / api_key_keyring still apply.",
                file=sys.stderr)
        return
    # An explicit api_key_env (config, --config, profile, or PEDACITO_API_KEY_ENV)
    # wins over the named slot; otherwise the slot resolves it.
    if cfg.sources.get("api_key_env", "default") == "default":
        env = str(spec.get("api_key_env") or "").strip()
        kr = str(spec.get("api_key_keyring") or "").strip()
        if env:
            cfg.api_key_env = env
            cfg.sources["api_key_env"] = f"credential {ref!r}"
        elif kr:
            # api_key_ref beats a directly-set api_key_keyring too.
            cfg.api_key_keyring = kr
            cfg.sources["api_key_keyring"] = f"credential {ref!r}"
    billing = str(spec.get("billing_mode") or "").strip().lower()
    if billing in ("payg", "token_plan", "coding_plan", "free"):
        cfg.billing_mode = billing
        cfg.sources["billing_mode"] = f"credential {ref!r}"
    try:
        from .. import providers as _providers
        cfg._rate_limit_scope = _providers.rate_limit_scope(cfg)
    except Exception:
        pass


def _resolve_hosted_provider_base_url(cfg) -> None:
    """Fill a canonical HTTPS ``base_url`` when ``provider`` names a known
    hosted API (e.g. ``deepseek``, ``anthropic``, ``openai``, ``gemini``) and
    no explicit endpoint URL was supplied for that scope.

    Never overrides an explicit ``PEDACITO_BASE_URL``, an explicit ``base_url``
    in the same layer/profile, a non-local gateway URL, or a local runtime."""
    prov_name = str(getattr(cfg, "provider", "") or "").strip()
    if not prov_name:
        return
    base_src = str(cfg.sources.get("base_url", "default") or "default")
    if base_src.startswith("env "):
        return
    prov_src = str(cfg.sources.get("provider", "default") or "default")
    inherited_local = (
        prov_src.startswith("profile ")
        and not base_src.startswith("profile ")
        and _endpoints._endpoint_is_local(cfg.base_url)
    )
    if base_src != "default" and not inherited_local:
        return
    try:
        from .. import providers as _providers
        prov = _providers.provider_by_id(prov_name)
    except Exception:
        return
    if prov is None or getattr(prov, "local", False):
        return
    url = str(getattr(prov, "base_url_template", "") or "").strip()
    if not url.startswith("https://") or "{" in url:
        return
    cfg.base_url = url
    cfg.sources["base_url"] = f"provider default ({prov.id})"


def load(root: Path | None = None, explicit: Path | None = None,
         use_env: bool = True, profile: str | None = None,
         require_hardware: bool = True, warn_budgets: bool = True,
         upgrade_user_config: bool = True) -> Config:
    """Build a Config by layering defaults, user config, project config, an
    explicit --config file, the selected profile, then PEDACITO_* environment
    variables. `cfg.sources` records which layer set each field.

    `upgrade_user_config` (default on) appends options a new release documents
    that the installed user config lacks, commented out. The GUI's own
    post-write reloads pass False: they are reflecting a file they just wrote,
    not converging an installed config.

    `vram_gb` is mandatory for local servers (auto-fit needs it); hosted APIs
    never need it. `pedacito config` passes require_hardware=False so it can
    inspect and repair an incomplete file."""
    user_config = _live_config().USER_CONFIG
    from .. import migrations as _migrations
    if (user_config.parent / _migrations.MIGRATION_DIR / _migrations.JOURNAL_FILE).is_file():
        try:
            _migrations.recover_interrupted_user_migrations(user_config.parent)
        except _migrations.MigrationError as exc:
            raise ConfigError(str(exc)) from exc
    if root is not None:
        proj_mig_dir = Path(root) / ".pedacito" / _migrations.MIGRATION_DIR
        if (proj_mig_dir / _migrations.JOURNAL_FILE).is_file():
            try:
                _migrations.recover_interrupted_migrations(Path(root))
            except _migrations.MigrationError as exc:
                raise ConfigError(str(exc)) from exc
    cfg = Config()
    # The file a reset command should edit: the explicit --config layer when
    # one was passed, otherwise the user config. Recorded so the TUI can share
    # the CLI's `profile --reset` write path without re-parsing argv.
    cfg._config_path = (str(Path(explicit)) if explicit is not None
                        else str(user_config))
    # Runtime-only explicitness ledger for the safe interactive-prompted
    # `allow_write` / `allow_shell` defaults: an explicit false from ANY
    # config layer (including an untrusted project config that trust filtering
    # drops) must keep its hard fail-closed meaning.
    cfg._explicit_disabled_capabilities = set()
    for f in _FIELDS:
        cfg.sources[f] = "default"
    profiles: dict = {}

    layers: list[tuple[str, Path]] = []
    if user_config.exists():
        # Additive schema upgrade: a new release may document settings this
        # file has never seen. They are appended COMMENTED OUT, so existing
        # values, profiles and comments survive and the new keys do not
        # become "user"-sourced (which would block auto_fit/model cards).
        # Read-only homes and sandboxes must never break loading.
        if upgrade_user_config:
            try:
                from .. import config_editor
                added = config_editor.upgrade_config_file(user_config)
            except (OSError, ConfigError):
                added = []
            if added and warn_budgets:
                print(f"[config: added {len(added)} new default option(s) to "
                      f"{user_config} (commented out; your settings were "
                      f"untouched): {', '.join(added)}]", file=sys.stderr)
        layers.append(("user config", user_config))
    if root is not None:
        proj = _paths.find_project_config(Path(root))
        if proj is not None:
            layers.append(("project config", proj))
    if explicit is not None:
        p = Path(explicit)
        if not p.exists():
            raise ConfigError(f"--config {p} does not exist")
        layers.append(("--config", p))

    for label, path in layers:
        settings, found = _read(
            path, strict_unknown=(label == "project config"))
        # Record explicit capability denials BEFORE trust/user-only filtering:
        # an untrusted project's `allow_write = false` / `allow_shell = false`
        # is a narrowing intent and must never be relaxed to a prompted default.
        for _cap in ("allow_write", "allow_shell"):
            if settings.get(_cap) is False:
                cfg._explicit_disabled_capabilities.add(_cap)
            for _pbody in found.values():
                if isinstance(_pbody, dict) and _pbody.get(_cap) is False:
                    cfg._explicit_disabled_capabilities.add(_cap)
        if label == "project config":
            settings = _drop_untrusted(path, settings, root)
            found = {n: _drop_untrusted(path, b, root, quiet=True)
                     for n, b in found.items()}
            # WP-8501: the read/write boundary roots are user-only. Strip them
            # from ANY project config layer -- even one trusted via
            # `pedacito trust` -- so a cloned repo can never widen where the
            # model reads from or writes to.
            settings = _drop_user_only(path, settings, root)
            found = {n: _drop_user_only(path, b, root, quiet=True)
                     for n, b in found.items()}
        # BUG-326: merge each profile per key over the earlier layers instead
        # of replacing it wholesale. A partial `[profiles.X]` in --config (say
        # only repair_rounds) used to drop the user profile's base_url/model,
        # silently falling back to [universal] and failing with a generic
        # "cannot reach the server". Later layers still win on the keys they
        # actually set.
        for name, body in found.items():
            profiles[name] = {**profiles.get(name, {}), **body}
        for key, value in settings.items():
            setattr(cfg, key, _coerce(key, value, path))
            cfg.sources[key] = f"{label} ({path})"

    cfg.profiles = profiles

    # Top-level `tier` (no-profile preset); validated here so a typo fails loudly.
    top_tier = cfg.tier
    if top_tier:
        if top_tier not in PRESETS:
            raise ConfigError(
                f"tier must be one of {', '.join(PRESET_TIERS)}, "
                f"got {top_tier!r}"
                + (f" ({cfg.sources.get('tier')})" if cfg.sources.get("tier") else ""))
        for key, value in PRESETS[top_tier].items():
            if cfg.sources.get(key) == "default":
                setattr(cfg, key, _coerce(key, value))
                cfg.sources[key] = f"tier '{top_tier}' preset"
        cfg.active_tier = top_tier

    # Profile choice: --profile, then PEDACITO_PROFILE, then default_profile,
    # then an implicit [profiles.default].
    origin = "--profile"
    if not profile:
        profile = os.environ.get("PEDACITO_PROFILE") or ""
        origin = "env PEDACITO_PROFILE"
    if not profile:
        profile = cfg.default_profile
        origin = "default_profile"
    if not profile and "default" in profiles:
        profile = "default"
        origin = "implicit [profiles.default]"
    if profile:
        inline_profile_thinking = ""
        requested_profile_ref = str(profile or "").strip()
        alias_profile = ""
        alias_effort = ""
        if profile not in profiles:
            from .. import thinking as _thinking_mod
            clean_profile, maybe_level = _thinking_mod.parse_inline_thinking(profile)
            if maybe_level and clean_profile in profiles:
                profile = clean_profile
                inline_profile_thinking = maybe_level
        if profile not in profiles:
            from .profile_alias import split_profile_effort_alias
            clean_profile, maybe_level = split_profile_effort_alias(
                profile, profiles)
            if maybe_level and clean_profile in profiles:
                profile = clean_profile
                alias_profile = requested_profile_ref
                alias_effort = maybe_level
        if profile not in profiles:
            known = ", ".join(sorted(profiles)) or "(none defined)"
            # XDG_CONFIG_HOME can silently redirect the user config, so say
            # which files were actually searched.
            searched = "; ".join(f"{label}: {path}" for label, path in layers) \
                or f"no config file found (expected: {user_config})"
            # And when it shadowed a config that DOES exist under ~/.config,
            # name that file: the reported confusion was editing a config
            # pedacito never reads.
            ignored = _paths.xdg_shadow_note()
            hint = ("Define it in your config, or clear `default_profile`. "
                    "Run `pedacito config --setup` to build both interactively."
                    if origin == "default_profile" and not profiles else "")
            raise ConfigError(
                f"No profile named '{profile}' (from {origin}). "
                f"Defined profiles: {known}\n"
                f"Looked in: {searched}\n"
                + ignored
                + (hint + "\n" if hint else "") +
                "Add one to your config:\n\n"
                f"  [profiles.{profile}]\n  model = \"...\"")
        explicit = set(profiles[profile])
        body, tier = _apply_preset(profile, profiles[profile], origin)
        for key, value in body.items():
            if key not in _FIELDS and key not in PROFILE_EXTRA_FIELDS:
                continue
            # BUG-1001: a tier preset is an adaptive default, not a setting --
            # the same rule as the top-level `tier` preset above and §7's
            # "anything you set explicitly still wins". Keys the user wrote in
            # the profile are explicit limits and always apply; preset-derived
            # keys reach only fields still at their built-in default, so an
            # explicit `max_steps = 15` in a project file is never silently
            # squashed by a tier guessed from the model name.
            if key not in explicit and cfg.sources.get(key, "default") != "default":
                continue
            setattr(cfg, key, _coerce(key, value))
            # Preset-derived values may be replaced by auto_fit; keys the user
            # wrote in the profile are explicit limits.
            how = "explicit" if key in explicit else "tier preset"
            cfg.sources[key] = f"profile '{profile}' (via {origin}; {how})"
        cfg.active_profile = profile
        cfg.active_tier = tier
        # WP-9701: remember an explicit concrete profile selection (CLI
        # --profile or env PEDACITO_PROFILE; GUI switches route through load
        # with profile=...). default_profile and implicit [profiles.default]
        # stay policy-managed, and programmatic Config() has no marker.
        if origin in ("--profile", "env PEDACITO_PROFILE"):
            cfg._explicit_profile = profile
            cfg._explicit_profile_selection = True
            cfg._explicit_profile_origin = origin
        if inline_profile_thinking:
            cfg.thinking_level = _coerce("thinking_level", inline_profile_thinking)
            cfg.sources["thinking_level"] = (
                f"{origin} ({profile}:{inline_profile_thinking})")
            cfg._inline_profile_thinking = cfg.thinking_level
        if alias_effort:
            from .profile_alias import apply_profile_effort_alias
            apply_profile_effort_alias(
                cfg, alias_effort,
                source=(f"{origin} (profile alias "
                        f"'{alias_profile}')"))
            cfg._inline_profile_thinking = cfg.thinking_level

    # WP-9701 (S3): a profile declared with tier="hosted" is a hosted billing
    # class even when its base_url is loopback (hosted mock/forward proxy).
    # Keep active_tier and _hosted_server consistent after load.
    if str(getattr(cfg, "active_tier", "") or "").strip().lower() == "hosted":
        cfg._hosted_server = True

    # default_profile is excluded: profile selection has already happened.
    if use_env:
        for key in _FIELDS:
            if key == "default_profile":
                continue
            raw = os.environ.get("PEDACITO_" + key.upper())
            if raw is None:
                continue
            setattr(cfg, key, _parse_env(key, raw))
            cfg.sources[key] = f"env PEDACITO_{key.upper()}"
        # PEDACITO_LANG is a short alias for PEDACITO_LANGUAGE, and wins when
        # both are set (matching the i18n.detect_lang precedence).
        lang_alias = os.environ.get("PEDACITO_LANG")
        if lang_alias is not None:
            cfg.language = _parse_env("language", lang_alias)
            cfg.sources["language"] = "env PEDACITO_LANG"

    # Keep legacy disable_thinking aligned when thinking_level is explicitly set.
    if cfg.sources.get("thinking_level", "default") != "default":
        if cfg.sources.get("disable_thinking", "default") == "default":
            cfg.disable_thinking = (cfg.thinking_level == "off")

    # WP-9017 (ARCH-28): unify persona_pack and legacy picard_mode alias.
    # Explicit persona_pack wins; otherwise picard_mode = true maps to
    # "the_captain". Keep cfg.picard_mode synchronized cleanly for legacy callers.
    if cfg.sources.get("persona_pack", "default") != "default":
        if cfg.sources.get("picard_mode", "").startswith("env ") and not cfg.sources.get("persona_pack", "").startswith("env "):
            cfg.persona_pack = "the_captain" if cfg.picard_mode else "default"
            cfg.sources["persona_pack"] = cfg.sources["picard_mode"]
        else:
            cfg.picard_mode = (cfg.persona_pack == "the_captain")
    elif bool(getattr(cfg, "picard_mode", False)):
        cfg.persona_pack = "the_captain"
        cfg.sources["persona_pack"] = f"picard_mode ({cfg.sources.get('picard_mode', 'config')})"

    # WP-9012 (F-04): resolve the named credential slot into api_key_env /
    # api_key_keyring / billing_mode. Precedence: an explicit api_key_env wins,
    # then api_key_ref, then api_key_keyring, then inline api_key. Runs after
    # env vars so PEDACITO_API_KEY_ENV still beats a named slot.
    _resolve_named_credential(cfg)

    # Resolve canonical HTTPS base_url when a hosted provider label is set
    # without an explicit base_url (e.g. provider = "deepseek" / "anthropic"),
    # so hosted-only onboarding never falls back to http://localhost:1234/v1.
    _resolve_hosted_provider_base_url(cfg)

    # Tiered local MoE servers (Strata/Avalon) reason before they answer:
    # floor their output budgets and pin one stream. Hosted APIs with a
    # similar model name are untouched (endpoint decides).
    _budgets.apply_local_moe_defaults(cfg)

    # Opt-in advanced profiling sits at the same point as the local-moe
    # defaults. With the default auto_tune = false this is a no-op: no
    # hardware reader, subprocess or network call runs, so an existing
    # config is byte-identical to earlier releases.
    if bool(getattr(cfg, "auto_tune", False)):
        try:
            from .. import profiler
            profiler.apply_auto_tune(cfg)
        except Exception:
            pass

    # Hosted APIs (DeepSeek in particular) reject response_format json_schema,
    # so switch to "object" unless the user spelled json_mode somewhere.
    host = _endpoints._hostname(cfg.base_url)
    remote = not _endpoints._endpoint_is_local(cfg.base_url, cfg.provider)
    deepseek = "deepseek" in cfg.model.lower() or "deepseek" in host

    # Provider compatibility quirks (C4) from the C0 table, applied before the
    # generic hosted switch so a provider's json_mode is not overwritten by it.
    # Claude's OpenAI-compatible endpoint accepts only strict json_schema
    # (json_object 400s) and rejects forced tool_choice; the table records both
    # as json_mode / native_tool_choice. Only defaults are touched, so an
    # explicit value always wins.
    try:
        from .. import providers as providers_mod
        prov = providers_mod.provider_for(cfg.base_url, cfg.model)
    except Exception:
        prov = None
    # Provider-table quirks describe HOSTED APIs only: a local server that
    # happens to serve a claude/deepseek-named GGUF keeps its local defaults
    # (ARCH-09 -- a tunneled self-hosted GPU is not api.anthropic.com).
    if prov is not None and remote:
        if prov.json_mode and cfg.sources.get("json_mode") == "default":
            cfg.json_mode = prov.json_mode
            cfg._hosted_server = True
            cfg.sources["json_mode"] = (
                f"provider table ({host or cfg.model}); "
                "set json_mode explicitly to override")
        if not prov.native_tool_choice and \
                cfg.sources.get("tool_mode") == "default":
            cfg.tool_mode = "grammar"
            cfg.sources["tool_mode"] = (
                f"provider table ({host or cfg.model}); "
                "set tool_mode explicitly to override")

    # Approximate list prices for known hosted endpoints, so cost reporting
    # and --max-cost mean something without manual setup. Only defaults are
    # filled; any explicit price_* wins. Local servers stay at 0.
    _endpoints.fill_default_prices(cfg)

    # The DeepSeek json_mode downgrade is a MODEL quirk (DeepSeek-trained
    # models reject json_schema even when served locally), but the hosted
    # flag is an ENDPOINT property: a local DeepSeek GGUF is not hosted
    # (ARCH-09). Only a non-local endpoint sets _hosted_server here.
    if (remote or deepseek) and cfg.sources.get("json_mode") == "default":
        cfg.json_mode = "object"
        if remote:
            cfg._hosted_server = True
        cfg.sources["json_mode"] = (
            "auto-detected hosted API "
            f"({host or cfg.model}); set json_mode explicitly to override")
    elif deepseek and cfg.json_mode == "schema":
        print("[config warning] Model/server is DeepSeek but json_mode was "
              "'schema' -- switching to \"object\" automatically. DeepSeek "
              "rejects json_schema; without this, runs fail with 'would not "
              "produce valid JSON'. Set json_mode explicitly to override.",
              file=sys.stderr)
        cfg.json_mode = "object"
        if remote:
            cfg._hosted_server = True

    # Hosted thinking models (e.g. dashscope Qwen) cut a single reply off near
    # 8k tokens despite a huge context window; default max_output_tokens to
    # that so auto_fit clamps tier/default reply budgets. Not applied to plain
    # deepseek-chat or generic hosts, whose ceilings are larger; set
    # max_output_tokens explicitly for those.
    qwen_thinking = any(t in cfg.model.lower() for t in
                        ("qwq", "qwen3", "qwen-3", "thinking"))
    if qwen_thinking and remote and cfg.sources.get("max_output_tokens") == "default":
        cfg.max_output_tokens = 8000
        cfg.sources["max_output_tokens"] = (
            f"auto-detected output ceiling for hosted thinking model "
            f"({cfg.model}); set max_output_tokens explicitly to override")

    # WP-91104: hosted reasoning models legitimately think (and stream no
    # bytes) far longer than the 120 s local default, so the stall watchdog
    # used to abort a healthy hosted reasoning call mid-thought. Raise the
    # DEFAULT progress timeout to 300 s for hosted reasoning models only;
    # local defaults are untouched and an explicit progress_timeout (config
    # file, profile, env or CLI flag) always wins.
    if remote and cfg.sources.get("progress_timeout", "default") == "default" \
            and _is_hosted_reasoning_model(cfg.model):
        cfg.progress_timeout = max(300.0, float(cfg.progress_timeout or 0.0))
        cfg.sources["progress_timeout"] = (
            "auto-detected hosted reasoning default (300s; raise it for "
            f"slow providers) ({cfg.model}); set progress_timeout explicitly "
            "to override")

    if require_hardware:
        missing = _budgets.missing_hardware(cfg)
        if missing:
            # A brand-new/default local configuration has no explicit
            # vram_gb; do not block project open/launch on default settings.
            # Try the local hardware probe, and if no GPU VRAM is known,
            # downgrade to a warning and let auto_fit use its safe fallback.
            # An explicit local server/profile config still gets the
            # strict-hardware error below.
            if (_budgets._is_builtin_default_local_config(cfg)
                    and missing == ["vram_gb"]):
                detected_vram = 0
                try:
                    from .. import discovery as _discovery_mod
                    mem = _discovery_mod.detected_hardware_memory() or {}
                    detected_vram = int(round(
                        float(mem.get("vram_gb") or 0.0)))
                except Exception:
                    detected_vram = 0
                if detected_vram > 0:
                    cfg.vram_gb = detected_vram
                    cfg.sources["vram_gb"] = (
                        "auto-detected hardware "
                        "(discovery.detected_hardware_memory)")
                else:
                    cfg.sources["vram_gb"] = (
                        "default (not detected; auto-fit fallback)")
                    if warn_budgets:
                        print(
                            "[config warning] default local model server has "
                            "no vram_gb and no GPU VRAM could be "
                            "auto-detected; continuing with safe fallback "
                            "context budgets. Set vram_gb or run "
                            "`pedacito config --setup` to pin it.",
                            file=sys.stderr)
            else:
                raise ConfigError(
                    "vram_gb is mandatory for local model servers: auto-fit "
                    "uses it (with the model's file size, queried from the "
                    "server) to size the context window.\n"
                    "Add it to your config, in whole gigabytes of VRAM on the "
                    "machine running the model:\n\n"
                    "  vram_gb = 16\n\n"
                    "Missing: " + ", ".join(missing) + "\n"
                    "Run `pedacito config --setup` to have it written for "
                    "you. Hosted APIs (DeepSeek/OpenAI) do not need it.")

    # Non-fatal: budgets that cannot fit the context window cause truncation
    # errors. `pedacito how` opts out: it uses its own excerpt budget.
    if warn_budgets:
        budget_fields = (
            "flat_map_token_budget", "max_gathered_chars",
            "context_tokens", "reserve_tokens", "max_tokens_step",
        )
        has_explicit_budget = any(
            _budgets._is_explicit_limit(
                cfg.sources.get(field, "default"))
            or str(cfg.sources.get(field, "default")).startswith("model card")
            for field in budget_fields)
        if has_explicit_budget:
            for warning in _budgets.budget_warnings(cfg):
                print(f"[config warning] {warning}", file=sys.stderr)
        blind = _endpoints.cost_blind_warning(cfg)
        if blind:
            print(f"[config warning] {blind}", file=sys.stderr)
    _validate_transport_settings(cfg)
    return cfg


_HOSTED_REASONING_MODEL_TOKENS = (
    "reasoner", "thinking", "qwq", "ergo", "glm-5",
    "qwen4-max", "qwen-max", "o3", "o4-mini", "gpt-5",
)


def _is_hosted_reasoning_model(model: str) -> bool:
    """WP-91104: True for hosted model ids whose family reasons before it
    streams (DeepSeek reasoner, GLM-5.x, Qwen max/thinking, OpenAI o3/o4/GPT-5
    and the ERGO escalation row). Only ever consulted for HOSTED endpoints, so
    a locally served model with a matching name keeps the 120 s local
    default."""
    low = str(model or "").strip().lower()
    if not low:
        return False
    return any(tok in low for tok in _HOSTED_REASONING_MODEL_TOKENS)


def _validate_transport_settings(cfg) -> None:
    """Post-load validation for enterprise proxy/CA/TLS settings (fail closed).

    Re-checks values regardless of source layer (config file, env var or
    profile) so an invalid CA path or proxy URL never reaches the network as a
    silent unverified fallback.
    """
    try:
        from .. import net as _net
    except Exception:
        return
    ca = str(getattr(cfg, "ca_bundle_path", "") or "").strip()
    if ca:
        try:
            cfg.ca_bundle_path = _net.validate_ca_bundle(ca)
        except Exception as exc:
            raise ConfigError(f"ca_bundle_path: {exc}") from exc
    for field in ("http_proxy", "https_proxy", "proxy"):
        val = str(getattr(cfg, field, "") or "").strip()
        if val:
            try:
                setattr(cfg, field, _net.validate_proxy_url(val, label=field))
            except Exception as exc:
                raise ConfigError(f"{field}: {exc}") from exc
    if getattr(cfg, "verify_ssl", True) is False:
        raise ConfigError(
            "TLS certificate verification cannot be disabled; remove "
            "verify_ssl = false and configure ca_bundle_path instead")
    for field in ("max_cost", "daily_max_cost"):
        try:
            val = float(getattr(cfg, field, 0.0) or 0.0)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{field} must be a number") from exc
        if val < 0 or val != val or val in (float("inf"), float("-inf")):
            raise ConfigError(
                f"{field} must be a finite non-negative number, got {val!r}")
    if bool(getattr(cfg, "daily_max_cost", 0.0) or 0.0) > 0.0:
        # Managed daily ceilings use the strict-budget enforcement path.
        sources = getattr(cfg, "sources", None)
        if isinstance(sources, dict) and str(
                sources.get("strict_cost_budget", "default")) == "default":
            cfg.strict_cost_budget = True
            sources["strict_cost_budget"] = "daily_max_cost (strict ceiling)"


def _parse_env(name: str, raw: str):
    """Convert a raw PEDACITO_<NAME> environment string to the field's type."""
    target = _FIELDS[name].type
    if isinstance(target, str):
        target = {"str": str, "float": float, "int": int, "bool": bool}.get(target, str)
    if name == "json_mode":
        norm = _JSON_MODE_ALIASES.get(raw.strip().lower())
        if norm is None:
            raise ConfigError(
                f"PEDACITO_JSON_MODE={raw!r} must be 'schema' or 'object'"
                "  ('json_object' / 'json' mean 'object')")
        return norm
    if name == "edit_style":
        text = raw.strip().lower()
        if text in _NONE_WORDS:
            return None
        if text not in ("quote", "anchor"):
            raise ConfigError(f"PEDACITO_EDIT_STYLE={raw!r} must be 'quote' "
                              "or 'anchor' (or 'auto')")
        return text
    if name in _OPTIONAL_TYPES:
        text = raw.strip().lower()
        if text in _NONE_WORDS:
            return None
        if _OPTIONAL_TYPES[name] is bool:
            return text in ("1", "true", "yes", "on")
        try:
            return _coerce(name, float(text))
        except ValueError as e:
            raise ConfigError(f"PEDACITO_{name.upper()}={raw!r} is not a valid "
                              "number (or 'auto')") from e
    if name == "mcp_servers":
        # PEDACITO_MCP_SERVERS: a JSON object of named server tables, or the
        # legacy comma-separated list of stdio command strings.
        text = raw.strip()
        if text.startswith("{"):
            try:
                obj = json.loads(text)
            except ValueError as e:
                raise ConfigError(
                    f"PEDACITO_MCP_SERVERS={raw!r} is not valid JSON: {e}") from e
            if not isinstance(obj, dict):
                raise ConfigError(
                    f"PEDACITO_MCP_SERVERS={raw!r} must be a JSON object of "
                    'named server tables, e.g. \'{"docs": {"command": '
                    '"python", "args": ["server.py"]}}\'')
            return obj
        return tuple(x.strip() for x in raw.split(",") if x.strip())
    if name == "specialties":
        return _coerce(name, raw.split(","))
    if name == "lora_adapter_dirs":
        parts: list[str] = []
        for chunk in raw.split(","):
            for item in chunk.split(os.pathsep):
                item = item.strip()
                if item:
                    parts.append(item)
        return tuple(parts)
    if name in _TUPLE_FIELDS:
        return tuple(x.strip() for x in raw.split(",") if x.strip())
    if name in ("k_cache_quant", "v_cache_quant"):
        return _normalise_kv_quant(raw)
    if name in ("model_arch", "model_quant", "persona_pack"):
        return _coerce(name, raw)
    if name in _ENUM_FIELDS:
        return _coerce(name, raw)
    if name in _TABLE_FIELDS:
        name_ = name
        try:
            obj = json.loads(raw)
        except ValueError as e:
            raise ConfigError(
                f"PEDACITO_{name_.upper()}={raw!r} is not valid JSON: {e}") from e
        if not isinstance(obj, dict):
            raise ConfigError(
                f"PEDACITO_{name_.upper()}={raw!r} must be a JSON object, "
                f'e.g. \'{{"top_k": 40}}\'')
        return obj
    if target is bool:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    try:
        value = target(raw) if target in (int, float) else raw
    except ValueError as e:
        raise ConfigError(f"PEDACITO_{name.upper()}={raw!r} is not a valid {target.__name__}") from e
    if name == "vram_gb" and value <= 0:
        raise ConfigError(
            f"PEDACITO_{name.upper()}={raw!r} must be a positive whole "
            f"number of gigabytes")
    if name == "idle_compact_seconds" and value < 0:
        raise ConfigError(
            f"PEDACITO_{name.upper()}={raw!r} must be a non-negative whole "
            f"number of seconds (0 = disabled)")
    return value


def _apply_preset(name: str, body: dict, origin: str) -> tuple[dict, str]:
    """Return (settings, tier) for a profile, with its tier preset underneath.

    Tier source, first match wins: an explicit `tier` key (consumed here, never
    reaches Config); a heuristic on the profile/model/server name; none.
    Keys written in the profile always beat the preset.
    """
    body = dict(body)
    tier = body.pop("tier", None)
    if tier is not None:
        if tier not in PRESETS:
            raise ConfigError(
                f"profile '{name}' ({origin}): tier must be one of "
                f"{', '.join(PRESET_TIERS)}, got {tier!r}")
    elif name == "default":
        # [profiles.default] is an overlay on [universal]/[indexing]/[agent];
        # guessing a tier would silently replace those budgets.
        tier = ""
    else:
        tier = _endpoints._guess_tier(name, body) or ""
    if not tier:
        return body, ""
    merged = dict(PRESETS[tier])
    merged.update(body)
    return merged, tier
