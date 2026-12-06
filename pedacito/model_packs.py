"""Portable model profile packs with credential stripping and secret checks."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import fileio, safety, security

SCHEMA_VERSION = 1
MODEL_PACKS_SUBDIR = "model_packs"
MAX_PACK_BYTES = 10_000_000
_PACK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_STRIP_KEYS = frozenset({
    "api_key", "api_key_keyring", "password", "passwd",
    "secret", "token", "authorization", "credential", "credentials",
})


class ModelPackError(ValueError):
    """A model pack is invalid or violates the pack security policy."""


@dataclass(frozen=True)
class ModelPack:
    schema_version: int
    name: str
    description: str
    profiles: dict[str, dict[str, Any]]
    cards: dict[str, dict[str, Any]]


def model_pack_directory() -> Path:
    """The per-user directory used by the ``models pack list`` command."""
    from . import config
    return config.USER_CONFIG.parent / MODEL_PACKS_SUBDIR


def _safe_name(name: str) -> str:
    value = str(name or "").strip()
    if not _PACK_NAME_RE.fullmatch(value) or value in (".", ".."):
        raise ValueError("model pack name must be a simple filename")
    return value


def _clean_tree(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, child in value.items():
            name = str(key)
            if name.casefold() in _STRIP_KEYS:
                continue
            out[name] = _clean_tree(child)
        return out
    if isinstance(value, list):
        return [_clean_tree(item) for item in value[:10_000]]
    if isinstance(value, tuple):
        return [_clean_tree(item) for item in value[:10_000]]
    if isinstance(value, str):
        redacted = safety.redact(value)
        return security.redact_secrets_in_text(redacted,
                                               redact_acknowledged=True)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return safety.redact(str(value))


def _strip_credential_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _strip_credential_keys(child)
                for key, child in value.items()
                if str(key).casefold() not in _STRIP_KEYS}
    if isinstance(value, list):
        return [_strip_credential_keys(item) for item in value]
    return value


def _has_nonempty_secret_fields(value: Any) -> bool:
    """Reject credential fields before stripping them from an imported pack."""
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key).casefold() in {"api_key", "api_key_keyring"}:
                if child is not None and str(child).strip():
                    return True
            if _has_nonempty_secret_fields(child):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_has_nonempty_secret_fields(item) for item in value)
    return False


def _pack_payload(pack: ModelPack) -> dict[str, Any]:
    return _clean_tree(asdict(pack))


def _serialized(payload: dict[str, Any]) -> bytes:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True,
                      allow_nan=False) + "\n"
    if security.scan_text_for_secrets(text):
        raise ValueError("model pack contains a raw secret after redaction")
    data = text.encode("utf-8")
    if len(data) > MAX_PACK_BYTES:
        raise ValueError("model pack exceeds the size limit")
    return data


def export_model_pack(cfg: Any, name: str, profile_names: list[str],
                      out_path: Path) -> Path:
    """Export selected configured profiles and matching calibration cards."""
    pack_name = _safe_name(name)
    all_profiles = getattr(cfg, "profiles", {}) or {}
    if not isinstance(all_profiles, dict):
        raise ValueError("configured profiles are not a mapping")
    selected = [str(item).strip() for item in (profile_names or []) if str(item).strip()]
    if not selected:
        active = str(getattr(cfg, "active_profile", "") or "")
        selected = [active] if active in all_profiles else sorted(all_profiles)
    unknown = [profile for profile in selected if profile not in all_profiles]
    if unknown:
        raise ValueError("unknown profile(s): " + ", ".join(unknown))
    profiles = {}
    card_keys: set[str] = set()
    for profile_name in selected:
        body = all_profiles.get(profile_name)
        if not isinstance(body, dict):
            continue
        portable_body = dict(body)
        base_url = str(body.get("base_url") or getattr(cfg, "base_url", "") or "")
        model = str(body.get("model") or "")
        if base_url:
            portable_body.setdefault("base_url", base_url)
        if not model and profile_name == str(
                getattr(cfg, "active_profile", "") or ""):
            model = str(getattr(cfg, "model", "") or "")
            if model:
                portable_body["model"] = model
        profiles[profile_name] = _clean_tree(portable_body)
        if base_url and model:
            card_keys.add(f"{base_url.rstrip('/')}|{model}")

    cards: dict[str, dict[str, Any]] = {}
    try:
        from . import modelcard
        available_cards = modelcard._load_all()
    except Exception:
        available_cards = {}
    for key in card_keys:
        card = available_cards.get(key)
        if isinstance(card, dict):
            cards[key] = _clean_tree(card)

    pack = ModelPack(
        schema_version=SCHEMA_VERSION,
        name=pack_name,
        description=f"Pedacito model profiles: {pack_name}",
        profiles=profiles,
        cards=cards,
    )
    target = Path(out_path).expanduser()
    if target.suffix.lower() != ".json":
        target = target / f"{pack_name}.json"
    if security.is_sensitive_path(target):
        raise ValueError("model packs cannot be written to sensitive paths")
    target.parent.mkdir(parents=True, exist_ok=True)
    if (target.parent.is_symlink()
            or security.is_junction_or_reparse(target.parent)):
        raise ValueError("model pack output directory cannot be a reparse point")
    allowed, reason = security.check_sensitive_write(
        target.parent, target.name, action="model_pack_export")
    if not allowed:
        raise ValueError(reason or "model pack output path is protected")
    payload = _pack_payload(pack)
    data = _serialized(payload)
    fileio.write_bytes(target, data)
    return target


def _parse_pack(raw: Any) -> ModelPack:
    if not isinstance(raw, dict):
        raise ValueError("model pack root must be a JSON object")
    version = raw.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ValueError(f"unsupported model pack schema version: {version!r}")
    name = _safe_name(str(raw.get("name") or ""))
    description = str(raw.get("description") or "")[:500]
    profiles = raw.get("profiles")
    cards = raw.get("cards", {})
    if not isinstance(profiles, dict) or not isinstance(cards, dict):
        raise ValueError("model pack profiles and cards must be objects")
    if len(profiles) > 500 or len(cards) > 5000:
        raise ValueError("model pack contains too many profiles or cards")
    stripped_profiles = {}
    for profile_name, body in profiles.items():
        pname = str(profile_name).strip()
        if not pname or len(pname) > 100 or not isinstance(body, dict):
            raise ValueError("invalid model profile entry")
        stripped_profiles[pname] = _strip_credential_keys(body)
    stripped_cards = {}
    for card_key, card in cards.items():
        if not isinstance(card_key, str) or not isinstance(card, dict):
            raise ValueError("invalid model card entry")
        stripped_cards[card_key[:500]] = _strip_credential_keys(card)

    # Key-shaped credentials are removed above. Any remaining raw secret is
    # refused rather than silently importing arbitrary credential-bearing
    # profile/card fields.
    stripped_payload = {
        "schema_version": version, "name": name, "description": description,
        "profiles": stripped_profiles, "cards": stripped_cards,
    }
    candidate = json.dumps(stripped_payload, ensure_ascii=False, sort_keys=True)
    if security.scan_text_for_secrets(candidate):
        raise ValueError("model pack contains raw secret material")
    clean_profiles = _clean_tree(stripped_profiles)
    clean_cards = _clean_tree(stripped_cards)
    return ModelPack(
        schema_version=SCHEMA_VERSION, name=name, description=description,
        profiles=clean_profiles, cards=clean_cards)


def import_model_pack(pack_path: Path, *, apply: bool = False) -> ModelPack:
    """Load a pack, optionally applying its profiles and cards to user state."""
    path = Path(pack_path).expanduser().resolve()
    if security.is_sensitive_path(path):
        raise ValueError("sensitive files cannot be imported as model packs")
    if path.stat().st_size > MAX_PACK_BYTES:
        raise ValueError("model pack exceeds the size limit")
    raw_bytes = path.read_bytes()
    if len(raw_bytes) > MAX_PACK_BYTES:
        raise ValueError("model pack exceeds the size limit")
    try:
        raw_text = raw_bytes.decode("utf-8")
        data = json.loads(raw_text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid model pack: {exc}") from exc
    if (security.scan_text_for_secrets(raw_text)
            or _has_nonempty_secret_fields(data)):
        raise ModelPackError("model pack contains raw secret material")
    pack = _parse_pack(data)
    if apply:
        _apply_pack(pack)
    return pack


def _apply_pack(pack: ModelPack) -> None:
    """Merge safe profile identities and calibration cards into user state."""
    from . import config, config_editor, modelcard
    from .config.schema import _FIELDS

    path = config.USER_CONFIG
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        from .config.templates import TEMPLATE
        text = TEMPLATE
    flat, existing_profiles = config_editor.validate_text(text)
    del flat
    existing_identities = {
        (str(body.get("base_url") or ""), str(body.get("model") or ""))
        for body in existing_profiles.values() if isinstance(body, dict)
    }
    blocks: list[str] = []
    used_names = set(existing_profiles)
    for profile_name, original in pack.profiles.items():
        if profile_name in used_names:
            continue
        body = {key: value for key, value in original.items()
                if key in _FIELDS and key.casefold() not in _STRIP_KEYS}
        identity = (str(body.get("base_url") or ""),
                    str(body.get("model") or ""))
        if identity[0] and identity[1] and identity in existing_identities:
            continue
        if not identity[0] or not identity[1]:
            continue
        table = config_editor.table_name("profiles", profile_name)
        lines = [f"# Imported from model pack {pack.name}.", f"[{table}]"]
        lines.extend(f"{key} = {config_editor.literal(value)}"
                     for key, value in body.items())
        blocks.append("\n".join(lines))
        used_names.add(profile_name)
        existing_identities.add(identity)
    if blocks:
        updated = text.rstrip("\r\n") + "\n\n" + "\n\n".join(blocks) + "\n"
        config_editor.validate_text(updated, str(path))
        path.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(path, updated.encode("utf-8"))

    if pack.cards:
        existing_cards = modelcard._load_all()
        for key, card in pack.cards.items():
            existing_cards.setdefault(key, _clean_tree(card))
        serialized = _serialized(_clean_tree(existing_cards))
        target = modelcard._path()
        target.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(target, serialized)


def list_model_packs() -> list[dict[str, str]]:
    """List valid pack files in the user model-pack directory."""
    directory = model_pack_directory()
    if (not directory.is_dir() or directory.is_symlink()
            or security.is_junction_or_reparse(directory)):
        return []
    result: list[dict[str, str]] = []
    for path in sorted(directory.glob("*.json"), key=lambda item: item.name.casefold()):
        if (len(result) >= 500 or path.is_symlink()
                or security.is_junction_or_reparse(path) or not path.is_file()):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            pack = _parse_pack(data)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        result.append({"name": pack.name, "path": str(path)})
    return result


__all__ = [
    "ModelPack", "export_model_pack", "import_model_pack", "list_model_packs",
    "model_pack_directory",
]
