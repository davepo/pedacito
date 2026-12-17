"""Runtime internationalisation: language detection, catalog loading, and
message lookup.

Pedacito ships its interface strings as flat, dot-delimited JSON catalogs under
`pedacito/locales/`. The rest of the code talks to this module through three
entry points:

    lang = i18n.detect_lang(cli_lang, cfg)      # which language to show
    i18n.set_current_lang(lang)                 # remember it for the session
    text = i18n.t("errors.not_found")           # look the string up

The current language is a process-global default (the GUI and TUI set it once
per session), but every helper accepts an explicit `lang` so a call site can
stay deterministic. Seven interface catalogs ship in the package (`en`, `es`
and the community locales `fr`, `de`, `pt-br`, `ja`, `zh`). Only `en` and `es`
also carry full Markdown documentation mirrors (`DOC_LANGUAGES`), so the whole
module needs no external dependency beyond the JSON catalogs.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

# ``importlib.resources`` is imported lazily inside ``load_catalog``, and only
# when the plain filesystem ``pedacito/locales/`` directory is not found (a
# zipped egg / importlib-only package). Resolving the sibling directory
# directly keeps the cold import of ``import pedacito.cli`` free of the
# importlib.resources machinery (~6-9 ms on a warm FS cache).
_LOCALES_DIR = Path(__file__).resolve().parent / "locales"

SUPPORTED_LANGUAGES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
# Languages that ship full Markdown documentation mirrors (docs/ and docs/es/).
# Every entry of SUPPORTED_LANGUAGES has a UI catalog; only these have docs.
DOC_LANGUAGES = ("en", "es")
DEFAULT_LANGUAGE = "en"

# Codes, full names and bases of region tags (``es-MX``, ``zh-Hans``,
# ``pt_BR``), keyed by the lower-case tag with "_" folded to "-". A bare
# ``pt`` means Brazilian Portuguese, the only Portuguese catalog shipped.
_LANGUAGE_NAMES = {
    "en": "en", "english": "en",
    "es": "es", "spanish": "es", "espa\u00f1ol": "es", "espanol": "es",
    "fr": "fr", "french": "fr", "fran\u00e7ais": "fr", "francais": "fr",
    "de": "de", "german": "de", "deutsch": "de",
    "pt": "pt-br", "pt-br": "pt-br", "portuguese": "pt-br",
    "portugu\u00eas": "pt-br", "portugues": "pt-br",
    "ja": "ja", "japanese": "ja", "\u65e5\u672c\u8a9e": "ja",
    "zh": "zh", "chinese": "zh", "\u4e2d\u6587": "zh",
}

# Per-session language, read by `t()` when no explicit language is given.
_current_lang: str = DEFAULT_LANGUAGE
_current_lock = threading.Lock()

# Loaded catalogs, keyed by the canonical language code ("en"/"es").
_catalogs: dict[str, dict[str, str]] = {}
_catalog_lock = threading.Lock()


def _resolve_lang(raw: str | None) -> str | None:
    """The supported code `raw` names, or None when it names none."""
    if raw is None:
        return None
    text = str(raw).strip().lower().replace("_", "-")
    if not text:
        return None
    if text in _LANGUAGE_NAMES:
        return _LANGUAGE_NAMES[text]
    return _LANGUAGE_NAMES.get(text.split("-", 1)[0])


def normalize_lang(raw: str | None) -> str:
    """The canonical code for a language `raw` names, else ``"en"``.

    Accepts every supported code with any common separator or region subtag
    (``es-419``, ``es-MX``, ``es_ES``, ``en-US``, ``pt-BR``, ``pt_BR``,
    ``zh-CN``, ``zh-Hans``, ``fr-FR``, ``de-DE``, ``ja-JP``) and their full
    names (``español``, ``spanish``, ``français``, ``deutsch``,
    ``português``, ``日本語``, ``中文``). Anything unrecognised falls back to
    the default, so a bogus value can never crash a run."""
    return _resolve_lang(raw) or DEFAULT_LANGUAGE


def is_valid_lang(raw: str | None) -> bool:
    """True when `raw` names one of `SUPPORTED_LANGUAGES`, in any spelling
    `normalize_lang` accepts."""
    return _resolve_lang(raw) is not None


def load_catalog(lang: str) -> dict[str, str]:
    """The flat catalog for `lang` (normalised), cached for the process.

    Reads the JSON shipped inside the package with ``importlib.resources``, so
    an installed wheel and a plain checkout both work. A missing or unreadable
    catalog yields an empty dict rather than raising."""
    code = normalize_lang(lang)
    with _catalog_lock:
        catalog = _catalogs.get(code)
        if catalog is not None:
            return catalog
    data: dict = {}
    raw = ""
    path = _LOCALES_DIR / f"{code}.json"
    try:
        if path.is_file():
            raw = path.read_text(encoding="utf-8")
    except OSError:
        raw = ""
    if not raw:
        # Fallback for a zipped egg / importlib-only install where the sibling
        # ``locales`` directory is not on disk; import the machinery lazily.
        try:
            from importlib import resources
            res = resources.files("pedacito").joinpath("locales", f"{code}.json")
            raw = res.read_text(encoding="utf-8")
        except (OSError, AttributeError, ModuleNotFoundError):
            raw = ""
    if raw:
        try:
            loaded = json.loads(raw)
        except ValueError:
            loaded = {}
        if isinstance(loaded, dict):
            data = {str(k): str(v) for k, v in loaded.items()}
    with _catalog_lock:
        _catalogs[code] = data
    return data


def all_catalogs() -> dict[str, dict[str, str]]:
    """Every shipped catalog, keyed by its canonical language code."""
    return {code: load_catalog(code) for code in SUPPORTED_LANGUAGES}


def get_current_lang() -> str:
    """The language `t()` uses when no explicit language is given."""
    with _current_lock:
        return _current_lang


def set_current_lang(lang: str) -> str:
    """Set the process-global language; returns the canonical code used."""
    code = normalize_lang(lang)
    global _current_lang
    with _current_lock:
        _current_lang = code
    return code


def _parse_posix_locale(raw: str | None) -> str | None:
    """Resolve a POSIX locale string (e.g. ``es_ES.UTF-8``, ``pt_BR.UTF-8``,
    ``C.UTF-8``) to a supported language code, or ``DEFAULT_LANGUAGE`` for C/POSIX,
    else None."""
    text = str(raw or "").strip()
    if not text:
        return None
    base = text.split("@", 1)[0].split(".", 1)[0].strip()
    if not base:
        return None
    if base.upper() in ("C", "POSIX"):
        return DEFAULT_LANGUAGE
    return _resolve_lang(base)


def detect_lang(cli_lang: str | None = None, cfg=None, env=None) -> str:
    """Which language to show, by precedence:

    ``cli_lang`` > ``PEDACITO_LANG`` > ``PEDACITO_LANGUAGE`` > explicit
    ``cfg.language`` > OS locale (``LC_ALL`` > ``LC_MESSAGES`` > ``LANG``)
    > ``"en"``. `env` is an optional mapping used instead of ``os.environ``
    (handy for tests and for the GUI's in-process environment view)."""
    if cli_lang is not None:
        raw_cli = str(cli_lang).strip()
        if raw_cli and raw_cli.lower() != "auto":
            return normalize_lang(raw_cli)
    environ = os.environ if env is None else env
    for var in ("PEDACITO_LANG", "PEDACITO_LANGUAGE"):
        value = environ.get(var)
        if value and str(value).strip().lower() != "auto":
            return normalize_lang(value)
    if cfg is not None:
        raw_cfg = str(getattr(cfg, "language", "") or "").strip()
        sources = getattr(cfg, "sources", None)
        is_default_src = (
            isinstance(sources, dict) and sources.get("language") == "default"
        )
        if raw_cfg and raw_cfg.lower() != "auto" and not (
            is_default_src and raw_cfg == DEFAULT_LANGUAGE
        ):
            return normalize_lang(raw_cfg)
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        raw_loc = environ.get(var)
        if raw_loc is not None and str(raw_loc).strip():
            resolved = _parse_posix_locale(raw_loc)
            return resolved if resolved is not None else DEFAULT_LANGUAGE
    return DEFAULT_LANGUAGE


class _SafeMap(dict):
    """A ``format_map`` mapping that stands in for missing keys instead of
    raising, so a translation whose placeholder the caller forgot can never
    crash the UI."""

    def __missing__(self, key):
        return "{" + str(key) + "}"


def _safe_format(text: str, kwargs: dict) -> str:
    """``text.format_map`` that never raises ``KeyError``/``ValueError``.

    Missing keys render as their literal placeholder, and a malformed format
    string (unbalanced braces, a bad conversion) falls back to the raw text."""
    try:
        return text.format_map(_SafeMap(kwargs))
    except (KeyError, ValueError, IndexError):
        return text


def t(key: str, lang: str | None = None, **kwargs) -> str:
    """The message for `key` in `lang` (default: the current language).

    Lookup falls back ``lang`` -> ``"en"`` -> the key itself, so a missing
    translation degrades to English, then to the raw key, but never raises."""
    code = normalize_lang(lang if lang is not None else get_current_lang())
    for candidate in (code, DEFAULT_LANGUAGE):
        catalog = load_catalog(candidate)
        if key in catalog:
            text = catalog[key]
            return _safe_format(text, kwargs) if kwargs else text
    return key


def save_user_language(lang: str) -> dict:
    """Persist `lang` as the user's interface language and report what changed.

    Validates the value (raising ``ValueError`` for anything unsupported),
    reads the user config (starting from ``config.TEMPLATE`` when none exists
    yet), patches ``language = "<code>"`` comment-preservingly, and writes the
    result atomically. Returns ``{"language", "persisted", "created"}``; the
    ``created`` flag is True only when the config file itself did not exist."""
    if not is_valid_lang(lang):
        raise ValueError(
            f"unsupported language {lang!r}; choose one of "
            + ", ".join(SUPPORTED_LANGUAGES))
    code = normalize_lang(lang)

    # Imported lazily: `config` pulls in kvcache, and `gui.settings` pulls in
    # the review server; neither belongs on the critical path of every import
    # of this module.
    from . import config as config_mod
    from .gui import settings as gui_settings

    path = config_mod.USER_CONFIG
    created = not path.exists()
    text = (config_mod.TEMPLATE if created
            else path.read_text(encoding="utf-8-sig"))
    new_text = gui_settings.set_values(text, {"language": code})

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        tmp.write_text(new_text, encoding="utf-8")
        # The user config may hold credentials: never leave it looser than
        # 0o600 (W071). `os.replace` keeps the temp file's mode, so chmod
        # before swapping the path onto the final inode.
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return {"language": code, "persisted": True, "created": created}
