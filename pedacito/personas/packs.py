"""Data-driven stylistic Persona Packs (WP-9017, ARCH-28).

Persona Packs are strictly stylistic and workflow-framing overlays:
they customize UI/TUI/CLI action labels, briefing/debrief headers,
permission cues, and an optional razor-thin (<= 40 token) prompt nudge.

Safety invariants:
* User-authored packs load ONLY from ``<user_config_dir>/personas/`` (e.g.
  ``~/.config/pedacito/personas/``) -- NEVER from untrusted repo ``.pedacito/``
  directories.
* Pack IDs are validated against ``^[a-z0-9_-]{1,48}$``.
* Any field attempting to alter permissions, sandbox, ``allow_shell``,
  ``auto_route_allow_hosted``, or verification rules is stripped/rejected.
* Prompt nudges are strictly bounded to <= 40 tokens and <= 220 characters.
"""

from __future__ import annotations

import json
import re
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import safety, security

__all__ = [
    "BUNDLED_PACK_IDS",
    "DEFAULT_PACK_ID",
    "MAX_NUDGE_CHARS",
    "MAX_NUDGE_TOKENS",
    "PACK_ID_RE",
    "PERSONA_LABEL_SLOTS",
    "PersonaPack",
    "PersonaPackError",
    "bundled_personas_dir",
    "effective_pack_id",
    "list_persona_packs",
    "load_persona_pack",
    "persona_label",
    "persona_labels_map",
    "persona_nudge",
    "resolve_persona_pack",
    "user_personas_dir",
    "validate_persona_pack_id",
]

DEFAULT_PACK_ID = "default"
BUNDLED_PACK_IDS = (
    "the_captain",
    "the_maverick",
    "the_fixer",
    "the_atelier",
    "the_alchemist",
)
PACK_ID_RE = re.compile(r"^[a-z0-9_-]{1,48}$")
MAX_NUDGE_TOKENS = 40
MAX_NUDGE_CHARS = 220
_MAX_LABEL_CHARS = 160
_CHARS_PER_TOKEN = 3.6

PERSONA_LABEL_SLOTS = (
    "name",
    "badge",
    "tagline",
    "approve_plan",
    "confirm",
    "cancel",
    "action",
    "permission_cue",
    "briefing_header",
    "debrief_header",
    "handoff_header",
    "hint_bar",
)

# Fields that a Persona Pack may NEVER set or influence. Any attempt to include
# them in a pack document is stripped immediately (and rejected by strict
# validation).
_FORBIDDEN_PACK_FIELDS = frozenset({
    "permission_mode",
    "approval_policy",
    "sandbox",
    "sandbox_mode",
    "sandbox_network",
    "sandbox_strict",
    "sandbox_writable",
    "allow_shell",
    "allow_write",
    "allow_browser",
    "allow_screenshots",
    "allow_mcp",
    "enable_mcp",
    "allow_fetch",
    "enable_web",
    "allow_image_gen",
    "auto_route_allow_hosted",
    "allowed_tools",
    "denied_tools",
    "read_only",
    "verify_answer",
    "verify_tests",
    "auto_verify",
    "static_gate",
    "lang_gates",
    "safe_mode",
    "trusted",
    "trust",
    "allowed_read_roots",
    "allowed_write_roots",
    "exec_fields",
    "security",
    "policy",
    "permissions",
    "verification",
})


class PersonaPackError(ValueError):
    """A Persona Pack id or document could not be loaded safely."""


def _clean_text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    text = security.redact_secrets_in_text(safety.redact(text))
    return text[:limit].strip()


def _estimate_nudge_tokens(text: str) -> int:
    if not text:
        return 0
    # Match pedacito.llm.tokens.estimate_tokens (~3.6 chars/token + 1) and also
    # ensure whitespace word count never exceeds the ceiling.
    char_est = int(len(text) / _CHARS_PER_TOKEN) + 1
    word_est = len(text.split())
    return max(char_est, word_est)


def _cap_nudge(value: Any) -> str:
    text = _clean_text(value, MAX_NUDGE_CHARS)
    if not text:
        return ""
    if len(text) <= MAX_NUDGE_CHARS and _estimate_nudge_tokens(text) <= MAX_NUDGE_TOKENS:
        return text
    words = text.split()
    kept: list[str] = []
    for word in words:
        candidate = " ".join([*kept, word])
        if len(candidate) > MAX_NUDGE_CHARS or _estimate_nudge_tokens(candidate) > MAX_NUDGE_TOKENS:
            break
        kept.append(word)
    if kept:
        return " ".join(kept)
    # Single oversized token fallback: hard-slice within char budget.
    max_chars = min(MAX_NUDGE_CHARS, int((MAX_NUDGE_TOKENS - 1) * _CHARS_PER_TOKEN))
    return text[:max(1, max_chars)].strip()


def _lang_bucket(lang: str | None) -> str:
    raw = str(lang or "en").strip().lower()
    if raw == "es" or raw.startswith("es-"):
        return "es"
    return "en"


def _effective_ui_lang(cfg: Any, lang: str | None = None) -> str:
    if lang is not None:
        return _lang_bucket(lang)
    if cfg is not None:
        cfg_lang = getattr(cfg, "language", None)
        if cfg_lang:
            return _lang_bucket(str(cfg_lang))
    try:
        from .. import i18n
        return _lang_bucket(i18n.current_lang())
    except (ImportError, AttributeError):
        return "en"


def _effective_reply_lang(cfg: Any, lang: str | None = None) -> str:
    if lang is not None:
        return _lang_bucket(lang)
    if cfg is not None:
        llm_lang = str(getattr(cfg, "llm_reply_language", "match_ui") or "match_ui").strip().lower()
        if llm_lang == "es":
            return "es"
        if llm_lang == "en":
            return "en"
        if llm_lang == "match_ui":
            return _effective_ui_lang(cfg, None)
    return "en"


def validate_persona_pack_id(pack_id: Any, *, allow_default: bool = True) -> str:
    """Validate and normalize a Persona Pack id."""
    clean = str(pack_id or "").strip()
    if not clean:
        if allow_default:
            return DEFAULT_PACK_ID
        raise PersonaPackError("persona pack id is required")
    if clean == DEFAULT_PACK_ID:
        if allow_default:
            return DEFAULT_PACK_ID
        raise PersonaPackError("'default' is reserved for the standard unstyled mode")
    if not PACK_ID_RE.match(clean):
        raise PersonaPackError(
            f"invalid persona pack id {pack_id!r}; expected ^[a-z0-9_-]{{1,48}}$"
        )
    return clean


def _normalize_i18n_text(value: Any, *, is_nudge: bool = False) -> dict[str, str]:
    cap = _cap_nudge if is_nudge else (lambda v: _clean_text(v, _MAX_LABEL_CHARS))
    out: dict[str, str] = {}
    if isinstance(value, str):
        cleaned = cap(value)
        if cleaned:
            out["en"] = cleaned
        return out
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(v, str):
                continue
            bucket = _lang_bucket(str(k))
            cleaned = cap(v)
            if cleaned:
                out[bucket] = cleaned
    return out


def _normalize_labels(raw: Any) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {"en": {}, "es": {}}
    if not isinstance(raw, dict):
        return out
    # Supports both {"en": {"confirm": ...}, "es": {...}} and flat {"confirm": ...}
    if any(isinstance(v, dict) for v in raw.values()):
        for lang_key, mapping in raw.items():
            if not isinstance(mapping, dict):
                continue
            bucket = _lang_bucket(str(lang_key))
            for slot, val in mapping.items():
                slot_name = str(slot or "").strip()
                if not slot_name or slot_name.lower() in _FORBIDDEN_PACK_FIELDS:
                    continue
                if isinstance(val, (str, int, float)):
                    cleaned = _clean_text(val, _MAX_LABEL_CHARS)
                    if cleaned:
                        out[bucket][slot_name] = cleaned
    else:
        for slot, val in raw.items():
            slot_name = str(slot or "").strip()
            if not slot_name or slot_name.lower() in _FORBIDDEN_PACK_FIELDS:
                continue
            if isinstance(val, str):
                cleaned = _clean_text(val, _MAX_LABEL_CHARS)
                if cleaned:
                    out["en"][slot_name] = cleaned
    return out


def _strip_forbidden_fields(raw: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, ...]]:
    stripped: list[str] = []
    cleaned: dict[str, Any] = {}
    for key, val in raw.items():
        k_str = str(key)
        if k_str.strip().lower() in _FORBIDDEN_PACK_FIELDS:
            stripped.append(k_str)
            continue
        if isinstance(val, dict):
            sub_clean: dict[str, Any] = {}
            for sk, sv in val.items():
                sk_str = str(sk)
                if sk_str.strip().lower() in _FORBIDDEN_PACK_FIELDS:
                    stripped.append(f"{k_str}.{sk_str}")
                    continue
                sub_clean[sk_str] = sv
            cleaned[k_str] = sub_clean
        else:
            cleaned[k_str] = val
    return cleaned, tuple(stripped)


@dataclass(frozen=True)
class PersonaPack:
    """One validated, purely stylistic Persona Pack."""

    id: str
    source: str  # "bundled" | "user"
    name: dict[str, str]
    badge: dict[str, str]
    tagline: dict[str, str]
    system_nudge: dict[str, str]
    labels: dict[str, dict[str, str]]
    stripped_fields: tuple[str, ...] = ()

    def localized_name(self, lang: str = "en") -> str:
        bucket = _lang_bucket(lang)
        return self.name.get(bucket) or self.name.get("en") or self.id

    def localized_badge(self, lang: str = "en") -> str:
        bucket = _lang_bucket(lang)
        return (
            self.badge.get(bucket)
            or self.badge.get("en")
            or self.localized_name(lang)
        )

    def localized_tagline(self, lang: str = "en") -> str:
        bucket = _lang_bucket(lang)
        return self.tagline.get(bucket) or self.tagline.get("en") or ""

    def nudge(self, lang: str = "en") -> str:
        bucket = _lang_bucket(lang)
        return self.system_nudge.get(bucket) or self.system_nudge.get("en") or ""

    def label(self, slot: str, default: str = "", *, lang: str = "en") -> str:
        key = str(slot or "").strip()
        if not key:
            return default
        if key == "name":
            return self.localized_name(lang) or default
        if key == "badge":
            return self.localized_badge(lang) or default
        if key == "tagline":
            return self.localized_tagline(lang) or default
        bucket = _lang_bucket(lang)
        val = (self.labels.get(bucket) or {}).get(key)
        if val:
            return val
        val_en = (self.labels.get("en") or {}).get(key)
        return val_en if val_en else default

    def labels_for(self, lang: str = "en") -> dict[str, str]:
        out: dict[str, str] = {
            "name": self.localized_name(lang),
            "badge": self.localized_badge(lang),
            "tagline": self.localized_tagline(lang),
        }
        en_map = self.labels.get("en") or {}
        lang_map = self.labels.get(_lang_bucket(lang)) or {}
        for slot in sorted(set(en_map) | set(lang_map)):
            val = lang_map.get(slot) or en_map.get(slot)
            if val:
                out[slot] = val
        return out

    def to_dict(self, *, lang: str = "en") -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "name": self.localized_name(lang),
            "badge": self.localized_badge(lang),
            "tagline": self.localized_tagline(lang),
            "system_nudge": self.nudge(lang),
            "labels": self.labels_for(lang),
        }


def _parse_pack_mapping(
    raw: Any,
    *,
    fallback_id: str,
    source: str,
    reject_forbidden: bool = False,
) -> PersonaPack:
    if not isinstance(raw, dict):
        raise PersonaPackError("persona pack must be a mapping")
    cleaned, stripped = _strip_forbidden_fields(raw)
    if reject_forbidden and stripped:
        raise PersonaPackError(
            f"persona pack cannot define security/policy fields: {', '.join(stripped)}"
        )
    pack_id = validate_persona_pack_id(
        cleaned.get("id") or fallback_id, allow_default=False
    )
    name = _normalize_i18n_text(cleaned.get("name"))
    if not name:
        name = {"en": pack_id}
    badge = _normalize_i18n_text(cleaned.get("badge"))
    tagline = _normalize_i18n_text(cleaned.get("tagline"))
    nudge = _normalize_i18n_text(
        cleaned.get("system_nudge", cleaned.get("nudge")), is_nudge=True
    )
    labels = _normalize_labels(cleaned.get("labels"))
    return PersonaPack(
        id=pack_id,
        source=source,
        name=name,
        badge=badge,
        tagline=tagline,
        system_nudge=nudge,
        labels=labels,
        stripped_fields=stripped,
    )


def bundled_personas_dir() -> Path:
    """Path to the built-in Persona Pack JSON files."""
    return Path(__file__).resolve().parent.parent / "data" / "personas"


def user_personas_dir() -> Path:
    """Path to user-authored Persona Packs (never inside a project repo)."""
    try:
        from ..config import user_config_dir
        return Path(user_config_dir()) / "personas"
    except (ImportError, OSError, KeyError):
        return Path.home() / ".config" / "pedacito" / "personas"


def _safe_contained_file(directory: Path, filename: str) -> Path | None:
    try:
        if (
            not directory.is_dir()
            or directory.is_symlink()
            or security.is_junction_or_reparse(directory)
        ):
            return None
        candidate = directory / filename
        if candidate.is_symlink() or security.is_junction_or_reparse(candidate):
            return None
        resolved = security.resolve_safe_path(directory, filename)
    except (OSError, ValueError, security.SecurityError):
        return None
    return resolved if resolved.is_file() else None


def _load_pack_file(path: Path, *, source: str) -> PersonaPack | None:
    try:
        raw_bytes = path.read_bytes()
    except OSError:
        return None
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return None
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raw_bytes = raw_bytes[3:]
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    suffix = path.suffix.lower()
    try:
        if suffix == ".json":
            data = json.loads(text)
        elif suffix == ".toml":
            data = tomllib.loads(text)
        else:
            return None
    except (ValueError, tomllib.TOMLDecodeError):
        return None
    try:
        return _parse_pack_mapping(data, fallback_id=path.stem, source=source)
    except PersonaPackError:
        return None


_BUNDLED_LOCK = threading.Lock()
_BUNDLED_CACHE: dict[str, PersonaPack] | None = None


def _bundled_packs() -> dict[str, PersonaPack]:
    global _BUNDLED_CACHE
    with _BUNDLED_LOCK:
        if _BUNDLED_CACHE is not None:
            return dict(_BUNDLED_CACHE)
        found: dict[str, PersonaPack] = {}
        directory = bundled_personas_dir()
        for pack_id in BUNDLED_PACK_IDS:
            path = directory / f"{pack_id}.json"
            if path.is_file():
                pack = _load_pack_file(path, source="bundled")
                if pack is not None:
                    found[pack.id] = pack
        _BUNDLED_CACHE = found
        return dict(found)


def _user_packs() -> dict[str, PersonaPack]:
    found: dict[str, PersonaPack] = {}
    directory = user_personas_dir()
    try:
        if (
            not directory.is_dir()
            or directory.is_symlink()
            or security.is_junction_or_reparse(directory)
        ):
            return found
        entries = sorted(
            p
            for p in directory.iterdir()
            if p.is_file() and p.suffix.lower() in (".json", ".toml")
        )
    except OSError:
        return found
    for entry in entries:
        safe = _safe_contained_file(directory, entry.name)
        if safe is None:
            continue
        pack = _load_pack_file(safe, source="user")
        if pack is not None:
            found[pack.id] = pack
    return found


def effective_pack_id(cfg: Any) -> str:
    """Return the effective Persona Pack id for `cfg` ('default' when inactive)."""
    if cfg is None:
        return DEFAULT_PACK_ID
    raw = str(getattr(cfg, "persona_pack", "") or "").strip().lower()
    if raw and raw != DEFAULT_PACK_ID:
        if PACK_ID_RE.match(raw):
            return raw
        return DEFAULT_PACK_ID
    # Backwards-compat alias: picard_mode = True maps to the_captain when
    # persona_pack is unset / default (unless persona_pack was explicitly pinned).
    sources = getattr(cfg, "sources", None) or {}
    if bool(getattr(cfg, "picard_mode", False)) and sources.get("persona_pack", "default") == "default":
        return "the_captain"
    return DEFAULT_PACK_ID


def load_persona_pack(pack_id: str, *, include_user: bool = True) -> PersonaPack | None:
    """Load one Persona Pack by id, or None for 'default'. Raises PersonaPackError if unknown."""
    clean = validate_persona_pack_id(pack_id, allow_default=True)
    if clean == DEFAULT_PACK_ID:
        return None
    packs = _bundled_packs()
    if include_user:
        packs.update(_user_packs())
    pack = packs.get(clean)
    if pack is None:
        available = ", ".join(sorted(packs)) or "none"
        raise PersonaPackError(f"unknown persona pack {clean!r}; available: {available}")
    return pack


def resolve_persona_pack(cfg: Any, *, lang: str | None = None) -> PersonaPack | None:
    """Resolve the active PersonaPack for `cfg`, or None when 'default'."""
    _ = lang
    pack_id = effective_pack_id(cfg)
    if pack_id == DEFAULT_PACK_ID:
        return None
    packs = _bundled_packs()
    pack = packs.get(pack_id)
    if pack is not None:
        # Allow user overrides in user_personas_dir() if present.
        user_map = _user_packs()
        return user_map.get(pack_id, pack)
    return _user_packs().get(pack_id)


def persona_label(
    cfg: Any,
    slot: str,
    default: str = "",
    *,
    lang: str | None = None,
) -> str:
    """Look up a localized label slot for `cfg`'s active Persona Pack."""
    pack = resolve_persona_pack(cfg, lang=lang)
    if pack is None:
        return default
    return pack.label(slot, default, lang=_effective_ui_lang(cfg, lang))


def persona_labels_map(cfg: Any, *, lang: str | None = None) -> dict[str, str]:
    """Return all resolved UI/TUI/CLI labels for `cfg`'s active Persona Pack."""
    pack = resolve_persona_pack(cfg, lang=lang)
    if pack is None:
        return {}
    return pack.labels_for(_effective_ui_lang(cfg, lang))


def persona_nudge(cfg: Any, *, lang: str | None = None) -> str:
    """Return the <=40-token stylistic system-prompt nudge for `cfg`, or '' for 'default'."""
    pack = resolve_persona_pack(cfg, lang=lang)
    if pack is None:
        return ""
    return pack.nudge(_effective_reply_lang(cfg, lang))


def list_persona_packs(
    *,
    lang: str = "en",
    include_user: bool = True,
) -> list[dict[str, Any]]:
    """Return all available Persona Packs (5 bundled + optional user packs)."""
    packs = _bundled_packs()
    if include_user:
        packs.update(_user_packs())
    ordered: list[PersonaPack] = []
    for bid in BUNDLED_PACK_IDS:
        if bid in packs:
            ordered.append(packs.pop(bid))
    for uid in sorted(packs):
        ordered.append(packs[uid])
    eff_lang = _lang_bucket(lang)
    return [pack.to_dict(lang=eff_lang) for pack in ordered]
