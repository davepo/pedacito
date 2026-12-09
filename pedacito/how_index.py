"""Structured reference index behind `pedacito how` and the GUI How tab.

The index has three deterministic sources of truth:

* every CLI subcommand, its flags and copy-pasteable examples;
* a GUI navigation map (exact labels and paths through the page);
* every `Config` setting, its default, help text, GUI location and TOML form.

The static reference entries live in schema-validated JSON files under
``pedacito/data/how/`` (described by ``schema.json`` there) and are loaded
lazily on first access, so importing this module stays cheap.  The attributes
``COMMON_FLAGS``, ``CLI_COMMANDS``, ``GUI_TOPICS`` and ``TOPICS`` keep their
original shapes and are cached in the module globals after the first load.

`search()` ranks those items against a question and `render_answer()` formats
the same items without a model, so help always works offline.  A reachable
model server may optionally rewrite the retrieved facts into a shorter answer
(see `how.answer_structured`), but it never supplies missing facts.
"""

from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from importlib import resources

from . import i18n
from .config import Config

# ------------------------------------------------------------------ tokenising

_WORD_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-/]*")

_STOP = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "could", "do",
    "does", "for", "from", "get", "how", "i", "if", "in", "is", "it", "me",
    "my", "of", "on", "or", "should", "so", "that", "the", "this", "to",
    "use", "using", "what", "when", "where", "which", "who", "why", "will",
    "with", "would", "you", "your", "please", "want", "need", "there",
    "option", "options", "preference", "preferences", "set", "up",
}

# Spanish question filler (accent-folded), so Spanish questions rank offline.
_ES_STOP = {
    "como", "cual", "cuales", "que", "quien", "donde", "cuando", "por",
    "para", "con", "sin", "el", "la", "los", "las", "un", "una", "unos",
    "unas", "de", "del", "al", "en", "es", "se", "mi", "mis", "tu", "tus",
    "su", "puedo", "puedes", "quiero", "necesito", "hacer", "hay", "y", "o",
    "lo", "le", "me", "te", "cambio", "cambiar", "uso", "usar", "esta",
    "este", "eso", "muy", "mas", "ya", "no", "si",
}

_ES_SYNONYMS = {
    "idioma": ("language", "lang", "es", "spanish", "espanol"),
    "lenguaje": ("language", "lang"),
    "espanol": ("language", "lang", "es", "spanish"),
    "configurar": ("configure", "setup", "config", "settings"),
    "configuracion": ("configuration", "config", "settings", "toml"),
    "modelo": ("model", "models", "profile", "server"),
    "modelos": ("model", "models", "profile", "server"),
    "deshacer": ("undo", "restore", "backup", "snapshot"),
    "revertir": ("revert", "restore", "backup", "snapshot"),
    "tema": ("theme", "appearance", "gui"),
    "habilidad": ("skill", "skills"),
    "habilidades": ("skill", "skills"),
    "instalar": ("install", "pip", "setup"),
    "instalacion": ("install", "pip", "setup"),
    "paquete": ("bundle", "package", "packages", "pkg", "offline", "air-gapped"),
    "sinconexion": ("offline", "bundle", "air-gapped"),
    "comando": ("command", "commands", "cli", "usage"),
    "comandos": ("command", "commands", "cli", "usage"),
    "error": ("fail", "failure", "troubleshoot"),
    "ayuda": ("help", "how"),
    "herramienta": ("tool", "tools"),
    "herramientas": ("tool", "tools"),
    "indice": ("index", "indexing"),
    "ignorar": ("ignore", "exclude", "pedacitoignore"),
    "archivo": ("file", "files"),
    "archivos": ("file", "files"),
    "cambios": ("changes", "apply", "review"),
    "seguridad": ("security", "sandbox", "permissions"),
    "memoria": ("memory", "vram", "gpu", "context"),
    "lento": ("slow", "performance", "context"),
    "politica": ("policy", "permission", "permissions", "permission_mode",
                 "approval_policy", "sandbox", "security"),
    "politicas": ("policy", "permission", "permissions", "policy_file"),
    "permisos": ("permission", "permissions", "permission_mode"),
    "permiso": ("permission", "permissions", "permission_mode"),
    "aprobacion": ("approval", "approve", "approval_policy"),
    "doctor": ("environment", "environment resolver", "diagnose", "probe"),
    "entorno": ("environment", "doctor", "interpreter", "virtualenv", "venv"),
    "paquetes": ("package", "packages", "pkg"),
    "inicial": ("starter", "bundle", "bundled"),
    "iniciales": ("starter", "bundle", "bundled"),
    "instruccion": ("instruction", "instructions", "rules", "agents.md"),
    "instrucciones": ("instruction", "instructions", "rules", "agents.md"),
    "anidado": ("nested", "scoped"),
    "anidada": ("nested", "scoped"),
    "anidados": ("nested", "scoped"),
    "anidadas": ("nested", "scoped"),
    "ruta": ("path", "paths"),
}


def _fold(text: str) -> str:
    """Strip accents so "cómo" and "como" match (English text is unchanged)."""
    return "".join(c for c in unicodedata.normalize("NFKD", text)
                   if not unicodedata.combining(c))


_SYNONYMS = {
    "setup": ("configure", "configuration", "init", "install", "config"),
    "configure": ("setup", "config", "configuration", "toml", "settings"),
    "config": ("configuration", "configure", "settings", "toml", "init"),
    "configuration": ("config", "settings", "toml"),
    "install": ("pip", "setup", "install"),
    "bundle": ("offline", "air-gapped", "manifest", "verify", "wheels"),
    "offline": ("bundle", "air-gapped", "no network", "check_for_updates",
                "auto_refresh_model_catalog"),
    "command": ("cli", "terminal", "usage"),
    "cli": ("command", "terminal", "shell", "pedacito"),
    "run": ("command", "execute", "start", "usage"),
    "undo": ("restore", "backup", "revert", "rollback", "snapshot"),
    "recover": ("recovery", "interrupted", "crash", "journal", "rollback",
                "resume", "cleanup"),
    "revert": ("restore", "backup", "undo", "rollback"),
    "restore": ("undo", "backup", "revert", "snapshot"),
    "edit": ("apply", "review", "changes", "write"),
    "start": ("new", "scaffold", "create", "gui"),
    "create": ("new", "scaffold", "generate"),
    "error": ("fail", "failure", "troubleshoot", "wrong", "limits"),
    "broke": ("error", "fail", "troubleshoot", "wrong"),
    "slow": ("cost", "tokens", "time", "context", "performance"),
    "memory": ("vram", "gpu", "context"),
    "api": ("key", "hosted", "deepseek", "openai", "token"),
    "key": ("api", "secret", "token", "hosted"),
    "model": ("profile", "models", "server", "llm"),
    "models": ("model", "profile", "profiles", "llm"),
    "profile": ("model", "models", "default"),
    "index": ("indexing", "map", "summaries", "chunks"),
    "ignore": ("exclude", "excluded", "pedacitoignore"),
    "exclude": ("ignore", "pedacitoignore"),
    "thinking": ("reasoning", "think", "disable_thinking", "no_think"),
    "doctor": ("environment", "diagnose", "check", "probe", "config"),
    "environment": ("venv", "virtualenv", "interpreter", "python", "doctor",
                    "package manager", "cargo", "go"),
    "reasoning": ("thinking", "think", "disable_thinking"),
    "think": ("thinking", "reasoning", "disable_thinking"),
    "disable": ("off", "toggle", "turn"),
    "off": ("disable", "toggle", "turn"),
    "switch": ("change", "choose", "select", "active"),
    "change": ("switch",),
    "import": ("scan", "discover", "add", "models"),
    "scan": ("discover", "import", "models"),
    "discover": ("scan", "import", "find"),
    "reset": ("baseline", "defaults", "wipe", "restore", "clear"),
    "baseline": ("reset", "defaults"),
    "defaults": ("default", "reset", "baseline"),
    "setting": ("config", "configuration", "option", "preference"),
    "settings": ("config", "configuration", "options", "preferences"),
    "reference": ("file", "files", "attach", "mention"),
    "chat": ("ask", "question", "conversation", "thread"),
    "ask": ("question", "explain", "chat"),
    "tool": ("tools", "shell", "command", "permission"),
    "backup": ("restore", "undo", "snapshot"),
    "small": ("tiny", "weak", "local", "budget"),
    "tiny": ("small", "weak", "local"),
    "cheat": ("cheatsheet", "comparison", "reference"),
}

_PHRASE_HINTS = {
    "turn off thinking": ("disable_thinking", "thinking"),
    "turn thinking off": ("disable_thinking", "thinking"),
    "disable thinking": ("disable_thinking", "thinking"),
    "disable reasoning": ("disable_thinking", "reasoning"),
    "switch model": ("profile", "switch"),
    "switch models": ("profile", "switch"),
    "change model": ("profile", "switch"),
    "import model": ("models scan", "import"),
    "import models": ("models scan", "import"),
    "reset settings": ("reset", "baseline"),
    "reset config": ("reset", "baseline"),
    "reset my config": ("reset", "baseline"),
    "reset to baseline": ("reset", "baseline"),
    "undo run": ("restore", "backup"),
    "undo auto": ("restore", "backup"),
    "reference file": ("@", "files"),
    "reference a file": ("@", "files"),
    "mention file": ("@", "files"),
    "small model": ("small", "budget"),
    "small models": ("small", "budget"),
    "permission mode": ("permission_mode", "permission"),
    "permission modes": ("permission_mode", "permission"),
    "approval policy": ("approval_policy", "approval"),
    "policy file": ("policy_file", "policy"),
}


def _terms(question: str) -> dict[str, float]:
    """Weighted lowercase terms, with light synonym expansion."""
    raw: list[str] = []
    for word in _WORD_RE.findall(_fold(question.lower())):
        word = word.strip(".-/")
        if len(word) >= 2 and word not in _STOP and word not in _ES_STOP:
            raw.append(word)
    weights: dict[str, float] = {}
    for word in raw:
        weights[word] = 1.6 if ("_" in word or "-" in word) else 1.0
    for word in raw:
        for part in re.split(r"[_\-./]", word):
            if len(part) >= 3 and part not in _STOP:
                weights.setdefault(part, 0.35)
        if word.endswith("es") and len(word) > 4:
            weights.setdefault(word[:-2], 0.6)
        if word.endswith("s") and len(word) > 4:
            weights.setdefault(word[:-1], 0.5)
    for term in list(weights):
        for synonym in _SYNONYMS.get(term, ()) + _ES_SYNONYMS.get(term, ()):
            weights.setdefault(synonym, 0.55)
    return weights


def _norm(text: str) -> str:
    return " ".join(_WORD_RE.findall(str(text or "").lower()))


def _word_set(text: str) -> set[str]:
    """Exact tokens plus the pieces of identifiers (vram_gb -> vram, gb)."""
    words = set(_norm(text).split())
    parts: set[str] = set()
    for word in words:
        parts.update(re.split(r"[_\-./]", word))
    return words | {p for p in parts if p}


# ------------------------------------------------- reference data (JSON files)

# Attribute name -> data file under pedacito/data/how/.  Loaded lazily by
# __getattr__ below and cached in the module globals after the first access.
_DATA_FILES = {
    "COMMON_FLAGS": "common_flags.json",
    "CLI_COMMANDS": "cli_commands.json",
    "GUI_TOPICS": "gui_topics.json",
    "TOPICS": "topics.json",
    "_SETTING_GUI": "setting_gui.json",
    "_SETTING_KEYWORDS": "setting_keywords.json",
    "_ES_SUMMARIES": "es_summaries.json",
    "_ES_CARD_TEXT": "es_card_text.json",
    "_ES_UI_TERMS": "es_ui_terms.json",
}

# JSON arrays that must keep their original tuple types after loading.
_TUPLE_FILES = {"TOPICS", "_ES_UI_TERMS"}


def _data_path(filename: str):
    """Locate a shipped data file (works in a checkout and an installed wheel)."""
    return resources.files("pedacito").joinpath("data", "how", filename)


@lru_cache(maxsize=1)
def _schema() -> dict:
    """The declarative schema for every file in ``pedacito/data/how/``."""
    return json.loads(_data_path("schema.json").read_text(encoding="utf-8"))


def _validate_value(value, rules: dict, at: str) -> None:
    """Check one field value against its schema rules (ValueError on drift)."""
    typ = rules["type"]
    if typ == "str":
        if not isinstance(value, str):
            raise ValueError(f"{at}: expected a string")
        if rules.get("nonempty") and not value.strip():
            raise ValueError(f"{at}: must not be empty")
    elif typ == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{at}: expected a boolean")
    elif typ == "str_list":
        if not isinstance(value, list) or any(
                not isinstance(x, str) for x in value):
            raise ValueError(f"{at}: expected an array of strings")
        if rules.get("nonempty") and not value:
            raise ValueError(f"{at}: must not be an empty array")
        if rules.get("items_nonempty") and any(not x.strip() for x in value):
            raise ValueError(f"{at}: array items must not be empty")
    elif typ == "flag_list":
        if not isinstance(value, list):
            raise ValueError(f"{at}: expected an array")
        for pos, flag in enumerate(value):
            fat = f"{at}[{pos}]"
            if not isinstance(flag, dict) or set(flag) != {"flag", "help"}:
                raise ValueError(
                    f"{fat}: expected an object with 'flag' and 'help'")
            for key in ("flag", "help"):
                if not isinstance(flag[key], str) or not flag[key].strip():
                    raise ValueError(f"{fat}.{key}: expected a non-empty string")
    else:
        raise ValueError(f"{at}: unknown schema type {typ!r}")


def _validate_payload(filename: str, payload, spec: dict) -> None:
    """Validate one data file's payload against its schema spec."""
    kind = spec["kind"]
    if kind == "records":
        if not isinstance(payload, list):
            raise ValueError(f"{filename}: expected a JSON array")
        fields = spec["fields"]
        id_field = spec.get("id_field")
        seen: set = set()
        for pos, item in enumerate(payload):
            at = f"{filename}[{pos}]"
            if not isinstance(item, dict):
                raise ValueError(f"{at}: expected an object")
            unknown = set(item) - set(fields)
            if unknown:
                raise ValueError(f"{at}: unknown fields {sorted(unknown)}")
            for field, rules in fields.items():
                if field not in item:
                    if rules.get("required"):
                        raise ValueError(
                            f"{at}: missing required field {field!r}")
                    continue
                _validate_value(item[field], rules, f"{at}.{field}")
            if id_field:
                ident = item[id_field]
                if ident in seen:
                    raise ValueError(f"{at}: duplicate id {ident!r}")
                seen.add(ident)
    elif kind == "pairs":
        if not isinstance(payload, list):
            raise ValueError(f"{filename}: expected a JSON array")
        for pos, pair in enumerate(payload):
            at = f"{filename}[{pos}]"
            if (not isinstance(pair, list) or len(pair) != 2
                    or any(not isinstance(x, str) for x in pair)):
                raise ValueError(f"{at}: expected a pair of strings")
            if spec.get("nonempty") and any(not x.strip() for x in pair):
                raise ValueError(f"{at}: pair strings must not be empty")
    elif kind == "str_map":
        if not isinstance(payload, dict):
            raise ValueError(f"{filename}: expected a JSON object")
        prefixes = spec.get("key_prefixes")
        for key, value in payload.items():
            at = f"{filename}[{key!r}]"
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError(f"{at}: expected string keys and values")
            if spec.get("nonempty") and (not key.strip() or not value.strip()):
                raise ValueError(f"{at}: keys and values must not be empty")
            if prefixes and not any(key.startswith(p) for p in prefixes):
                raise ValueError(
                    f"{at}: key must start with one of {prefixes}")
    elif kind == "str_list_map":
        if not isinstance(payload, dict):
            raise ValueError(f"{filename}: expected a JSON object")
        for key, value in payload.items():
            at = f"{filename}[{key!r}]"
            if not isinstance(key, str):
                raise ValueError(f"{at}: expected string keys")
            if not isinstance(value, list) or any(
                    not isinstance(x, str) for x in value):
                raise ValueError(f"{at}: expected an array of strings")
            if spec.get("nonempty") and (not key.strip() or not value):
                raise ValueError(
                    f"{at}: keys must not be empty and arrays must not be empty")
            if spec.get("items_nonempty") and any(not x.strip() for x in value):
                raise ValueError(f"{at}: array items must not be empty")
    else:
        raise ValueError(f"{filename}: unknown schema kind {kind!r}")


def validate_data_files() -> dict:
    """Load and schema-validate every reference data file; return the raw
    payloads keyed by file name.  Raises ``ValueError`` on the first violation.
    The lazy loader validates each file individually on first access; this
    entry point checks the whole set at once (used by the schema-sync tests).
    """
    specs = _schema()["files"]
    if set(specs) != set(_DATA_FILES.values()):
        raise ValueError(
            "schema.json files do not match the loader's data files")
    payloads = {}
    for filename, spec in specs.items():
        payload = json.loads(_data_path(filename).read_text(encoding="utf-8"))
        _validate_payload(filename, payload, spec)
        payloads[filename] = payload
    return payloads


def _load_data(name: str):
    """Read, validate and shape one reference data file (first access only)."""
    filename = _DATA_FILES[name]
    payload = json.loads(_data_path(filename).read_text(encoding="utf-8"))
    _validate_payload(filename, payload, _schema()["files"][filename])
    if name in _TUPLE_FILES:
        payload = [tuple(pair) for pair in payload]
        if name == "_ES_UI_TERMS":
            payload = tuple(payload)
    return payload


def _data(name: str):
    """Return a reference-data attribute, loading and caching it on first use.

    A bare global-name load inside a function does not trigger the module
    ``__getattr__``, so internal callers use this accessor.  The result is
    cached in the module globals, making every later access (internal or
    external) a plain dict lookup.
    """
    value = globals().get(name)
    if value is None:
        value = _load_data(name)
        globals()[name] = value
    return value


def __getattr__(name: str):
    """Lazy-load the reference data attributes on first access, then cache."""
    if name in _DATA_FILES:
        return _data(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | set(_DATA_FILES))


# ------------------------------------------------------------ settings map ----

# Exact GUI locations (_SETTING_GUI) and extra search keywords
# (_SETTING_KEYWORDS) for the settings users ask about most live in the JSON
# data files above; everything else gets the generic All settings path below.

_REASONING_KEYS = {
    "disable_thinking", "thinking_suffix", "step_reasoning_first",
    "incremental_edit_loop", "edit_plan_brief", "dynamic_tool_pruning",
    "prompt_profile", "prompt_pack", "answer_mode", "edit_style", "edit_mode",
    "tool_mode", "execution_mode",
    "best_of", "fuzzy_match", "temperature", "temperature_answer",
    "max_output_tokens", "context_tokens",
}
_CONNECTION_KEYS = {
    "base_url", "api_key", "model", "tier", "vram_gb", "json_mode", "timeout",
    "allow_write", "allow_shell", "allow_browser", "allow_screenshots",
    "semantic_search", "review",
}
_PROFILE_GROUPS = _REASONING_KEYS | _CONNECTION_KEYS


def _fallback_schema() -> list[dict]:
    """A minimal schema when the GUI package cannot be imported."""
    from dataclasses import MISSING, fields
    from . import config_editor
    help_by = config_editor.reference_setting_help()
    out = []
    base = Config()
    for field in fields(Config):
        if not hasattr(base, field.name) or field.name.startswith("_"):
            continue
        if field.name == "safe_mode":
            # Runtime-only: `settings_dictionary` adds its own card below.
            continue
        if field.default is not MISSING:
            default = field.default
        elif field.default_factory is not MISSING:
            default = field.default_factory()
        else:
            default = getattr(base, field.name, "")
        if isinstance(default, tuple):
            default = list(default)
        out.append({"name": field.name, "type": "str", "default": default,
                    "group": "General", "help": help_by.get(field.name, ""),
                    "choices": None, "secret": False})
    return out


@lru_cache(maxsize=1)
def setting_schema() -> list[dict]:
    """Every editable setting, with the GUI's own help/group extraction."""
    try:
        from .gui import settings as gui_settings
        return list(gui_settings.schema())
    except Exception:
        return _fallback_schema()


def _toml_value(value) -> str:
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        if not value:
            return "{}"
        return "{ " + ", ".join(f"{k} = {_toml_value(v)}"
                                for k, v in value.items()) + " }"
    return str(value)


def _default_text(value) -> str:
    if value is None:
        return "unset (model card / global value decides)"
    if isinstance(value, str):
        return f'"{value}"' if value else '""'
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(str(v) for v in value) + "]" if value else "[]"
    if isinstance(value, dict):
        return "{}" if not value else _toml_value(value)
    return str(value)


@lru_cache(maxsize=1)
def settings_dictionary() -> list[dict]:
    """Every `Config` key, plus the hidden selectors, as searchable records."""
    schema = setting_schema()
    known = {item["name"] for item in schema}
    entries: list[dict] = []
    for item in schema:
        name = item["name"]
        group = item.get("group") or "General"
        default = item.get("default")
        profile = name in _PROFILE_GROUPS
        gui = _data("_SETTING_GUI").get(
            name, f"⚙ Settings → All settings → {group} → {name}")
        if profile:
            section = ("Reasoning & Execution Overrides"
                       if name in _REASONING_KEYS
                       else "Connection & Capabilities")
            profile_gui = (f"⚙ Settings → Profiles → [Select Profile] → "
                           f"{section} → {name}")
        else:
            profile_gui = (f"⚙ Settings → All settings → Apply to: Profile: "
                           f"NAME → {name}")
        example = f"{name} = {_toml_value(default)}" if default is not None \
            else f"# {name} is unset by default; add it only to override"
        if profile:
            example = f"[profiles.NAME]\n{name} = {_toml_value(default)}" \
                if default is not None else \
                f"# [profiles.NAME] {name} is unset by default"
        keywords = [name, *re.split(r"[_\-./]+", name), group,
                    *_data("_SETTING_KEYWORDS").get(name, [])]
        if item.get("choices"):
            keywords += [str(c) for c in item["choices"] if c]
        entries.append({
            "key": name,
            "title": name.replace("_", " "),
            "group": group,
            "type": item.get("type", "str"),
            "default": default,
            "default_text": _default_text(default),
            "help": item.get("help", ""),
            "choices": item.get("choices"),
            "secret": bool(item.get("secret")),
            "gui": gui,
            "profile_gui": profile_gui if profile else "",
            "toml": example,
            "keywords": keywords,
        })
    # The selectors are hidden from the one-by-one editor but users ask for
    # them constantly.
    if "default_profile" not in known:
        entries.append({
            "key": "default_profile", "title": "default profile",
            "group": "Profiles", "type": "str", "default": "",
            "default_text": '""', "help": "Profile used when --profile is not "
            "given. Set it with Make default in the profile editor.",
            "choices": None, "secret": False,
            "gui": _data("_SETTING_GUI")["default_profile"],
            "profile_gui": "",
            "toml": 'default_profile = "my-profile"',
            "keywords": ["default model", "default profile", "startup model",
                         "profile"],
        })
    # Safe mode is runtime-only (never read from config.toml), so it is not
    # in the GUI schema; it still needs a searchable card for `pdc how`.
    if "safe_mode" not in known:
        entries.append({
            "key": "safe_mode", "title": "safe mode",
            "group": "Safety", "type": "bool", "default": False,
            "default_text": "false",
            "help": "Read-only mode set by `pdc --safe-mode`: plan "
                    "permissions, no shell, writes, MCP, web, hooks, skills "
                    "or project instructions. It is never read from "
                    "`.pedacito.toml` or PEDACITO_* environment variables, so "
                    "a project or environment cannot weaken it.",
            "choices": None, "secret": False,
            "gui": "⚙ Settings → Safety → safe_mode (CLI flag --safe-mode)",
            "profile_gui": "",
            "toml": "# safe_mode is a CLI flag: pedacito --safe-mode <command>",
            "keywords": ["safe mode", "read only", "lockdown", "read-only",
                         "no writes", "no shell", "restricted", "plan mode"],
        })
    return entries


# ------------------------------------------------------------------- search ---

def _doc_body(doc: dict) -> str:
    parts = [doc.get("title", ""), doc.get("summary", ""),
             doc.get("group", ""), doc.get("help", "")]
    parts += [str(x) for x in doc.get("steps", [])]
    parts += [str(x) for x in doc.get("keywords", [])]
    parts += [str(x) for x in doc.get("notes", [])]
    if doc.get("usage"):
        parts.append(doc["usage"])
    if doc.get("examples"):
        parts.extend(doc["examples"])
    if doc.get("flags"):
        parts.extend(f"{f['flag']} {f['help']}" for f in doc["flags"])
    parts.append(doc.get("key", ""))
    parts.append(doc.get("toml", ""))
    return _norm(" ".join(parts))


def _score(doc: dict, terms: dict[str, float], question_norm: str) -> float:
    title = _norm(doc.get("title") or doc.get("name") or doc.get("key", ""))
    keys = _norm(" ".join(str(k) for k in doc.get("keywords", [])))
    body = _doc_body(doc)
    heading_words = _word_set(title + " " + keys)
    body_words = _word_set(body)
    score = 0.0
    name = _norm(doc.get("name", ""))
    if (name and name not in _STOP
            and f" {name} " in f" {question_norm} "):
        # "models scan options" should outrank a generic model-profile hit.
        score += 15.0
    for term, weight in terms.items():
        if term == doc.get("key"):
            score += 18.0 * weight
        elif term == _norm(doc.get("name", "")):
            score += 14.0 * weight
        if term in heading_words:
            score += 3.4 * weight
        elif term in body_words:
            score += 0.75 * weight
    for phrase, hints in _PHRASE_HINTS.items():
        if phrase not in question_norm:
            continue
        for hint in hints:
            words = _norm(hint).split()
            # A phrase bonus only applies when the hint is part of the
            # item's heading/keywords. Otherwise "import" in a long help
            # paragraph would pull in every setting that mentions imports.
            if words and all(word in heading_words for word in words):
                score += 5.0
                break
    return score * float(doc.get("_boost", 1.0))


def _top(docs, terms, question_norm, limit, minimum=1.0, rel=0.18):
    scored = []
    for order, doc in enumerate(docs):
        score = _score(doc, terms, question_norm)
        if score >= minimum:
            scored.append((score, order, doc))
    scored.sort(key=lambda row: (-row[0], row[1]))
    if not scored:
        return []
    floor = max(minimum, scored[0][0] * rel)
    kept = [row for row in scored if row[0] >= floor]
    return [{"score": round(score, 3), **doc}
            for score, _order, doc in kept[:limit]]


def _expand(matches: dict, terms, question_norm) -> dict:
    """Pull in the items a strong GUI topic explicitly references."""
    by_cli = {c["name"]: c for c in _data("CLI_COMMANDS")}
    by_setting = {s["key"]: s for s in settings_dictionary()}
    gui = list(matches["gui"])
    cli = {item["name"]: item for item in matches["cli"]}
    settings = {item["key"]: item for item in matches["settings"]}
    for topic in gui[:1]:
        base = topic["score"] * 0.55
        for name in topic.get("cli", []):
            doc = by_cli.get(name)
            if doc is None:
                continue
            score = max(base * 0.8, _score(doc, terms, question_norm))
            current = cli.get(name)
            if current is None or current["score"] < score:
                cli[name] = {"score": round(score, 3), **doc}
        for key in topic.get("settings", []):
            doc = by_setting.get(key)
            if doc is None:
                continue
            score = max(base * 1.30, _score(doc, terms, question_norm))
            current = settings.get(key)
            if current is None or current["score"] < score:
                settings[key] = {"score": round(score, 3), **doc}
    return {
        "gui": gui,
        "cli": sorted(cli.values(), key=lambda d: -d["score"]),
        "settings": sorted(settings.values(), key=lambda d: -d["score"]),
    }


def search(question: str, limit_gui: int = 3, limit_cli: int = 3,
           limit_settings: int = 5) -> dict:
    """Rank the structured reference against one question."""
    question = " ".join((question or "").split())
    terms = _terms(question)
    question_norm = _norm(question)
    if not terms:
        return {"gui": [], "cli": [], "settings": []}
    matches = {
        "gui": _top(_data("GUI_TOPICS"), terms, question_norm, limit_gui, 1.4,
                    rel=0.60),
        "cli": _top(_data("CLI_COMMANDS"), terms, question_norm, limit_cli, 1.2,
                    rel=0.40),
        "settings": _top(settings_dictionary(), terms, question_norm,
                         limit_settings, 1.2, rel=0.40),
    }
    return _expand(matches, terms, question_norm)


def topics() -> list[dict]:
    return [{"label": label, "query": query} for label, query in _data("TOPICS")]


# ---------------------------------------------------------------- formatting --

def _first_sentence(text: str, limit: int = 280) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for mark in (". ", "; ", ", "):
        pos = cut.rfind(mark)
        if pos >= limit // 2:
            return cut[:pos + 1].strip()
    return cut.rstrip() + "…"


# The exact-match Spanish card table (_ES_CARD_TEXT) and the navigation-term
# fallbacks (_ES_UI_TERMS) are lazy-loaded from the JSON data files.

def es_card_text(text: str, lang: str = "en") -> str:
    """Spanish text for an English card string (exact match first, then the
    navigation terms); English text is returned unchanged."""
    if i18n.normalize_lang(lang) != "es" or not text:
        return text
    if text in _data("_ES_CARD_TEXT"):
        return _data("_ES_CARD_TEXT")[text]
    out = text
    for english, spanish in _data("_ES_UI_TERMS"):
        out = out.replace(english, spanish)
    return out


def _card_summary(item: dict, lang: str = "en") -> str:
    if i18n.normalize_lang(lang) == "es":
        return str(item.get("summary_es") or item.get("summary") or "")
    return str(item.get("summary") or "")


def setting_help(item: dict, lang: str = "en") -> str:
    if i18n.normalize_lang(lang) == "es":
        return str(item.get("help_es") or item.get("help") or "")
    return str(item.get("help") or "")


def localize_matches(matches: dict, lang: str = "es",
                     setting_help: dict[str, str] | None = None) -> None:
    """Attach Spanish card text to the (copied) items of a `search()` result.

    `setting_help` maps a setting key to its Spanish description from the
    Spanish configuration reference; English text stays as the fallback."""
    if i18n.normalize_lang(lang) != "es":
        return
    for item in matches.get("gui") or []:
        summary = _data("_ES_SUMMARIES").get(f"gui:{item.get('id')}")
        if summary:
            item["summary_es"] = summary
    for item in matches.get("cli") or []:
        summary = _data("_ES_SUMMARIES").get(f"cli:{item.get('name')}")
        if summary:
            item["summary_es"] = summary
    for item in matches.get("settings") or []:
        text = (setting_help or {}).get(item.get("key"))
        if text:
            item["help_es"] = text


def _flag_text(doc: dict, limit: int = 8, lang: str = "en") -> str:
    flags = [f['flag'] for f in doc.get("flags", [])]
    if not flags:
        return ""
    shown = ", ".join(f"`{f}`" for f in flags[:limit])
    if len(flags) > limit:
        shown += i18n.t("how.flags_more", lang=lang,
                        n=len(flags) - limit, name=doc["name"])
    return shown


def render_answer(question: str, matches: dict, lang: str = "en") -> str:
    """Format retrieved facts without a model. Always returns useful text."""
    lang = i18n.normalize_lang(lang)

    def t(key: str, **kw) -> str:
        return i18n.t(f"how.{key}", lang=lang, **kw)

    gui = matches.get("gui") or []
    cli = matches.get("cli") or []
    settings = matches.get("settings") or []
    lines: list[str] = []
    lines.append(t("banner"))
    lines.append("")
    best = (_card_summary(gui[0], lang) if gui else
            _card_summary(cli[0], lang) if cli else
            t("cant_match"))
    if best:
        lines.append(best)
        lines.append("")
    if gui:
        lines.append(t("gui_heading"))
        for item in gui[:2]:
            lines.append(f"1. **{es_card_text(item['title'], lang)}**")
            for step in item.get("steps", [])[:6]:
                lines.append(f"   - {es_card_text(step, lang)}")
            if item.get("notes"):
                for note in item["notes"][:3]:
                    lines.append(f"   - {es_card_text(note, lang)}")
        lines.append("")
    else:
        lines.append(t("gui_heading"))
        lines.append(t("gui_none"))
        lines.append("")
    lines.append(t("cli_heading"))
    if cli:
        for item in cli[:2]:
            lines.append(f"- **`pedacito {item['name']}`**: "
                         f"{_first_sentence(_card_summary(item, lang), 220)}")
            lines.append(f"  - {t('usage_label')}: `{item['usage']}`")
            examples = item.get("examples") or []
            if examples:
                lines.append("")
                lines.append("  ```sh")
                for example in examples[:3]:
                    lines.append(f"  {example}")
                lines.append("  ```")
            flags = _flag_text(item, lang=lang)
            if flags:
                lines.append(f"  - {t('flags_label')}: {flags}")
            if item.get("common"):
                lines.append(f"  - {t('common_flags')}")
            if item.get("notes"):
                for note in item["notes"][:4]:
                    lines.append(f"  - {es_card_text(note, lang)}")
            lines.append("")
    else:
        lines.append(t("cli_none"))
        lines.append("")
    lines.append(t("settings_heading"))
    if settings:
        for item in settings[:4]:
            default = item.get("default_text", "")
            lines.append(f"- **`{item['key']}`** ({t('default_label')}: "
                         f"`{default}`): "
                         f"{_first_sentence(setting_help(item, lang), 240)}")
            if item.get("gui"):
                lines.append(f"  - {t('where_label')}: {item['gui']}")
            if item.get("toml"):
                lines.append("")
                lines.append("    ```toml")
                for row in item["toml"].splitlines():
                    lines.append(f"    {row}")
                lines.append("    ```")
            lines.append("")
    else:
        lines.append(t("settings_none"))
    lines.append("")
    lines.append(t("footer"))
    return "\n".join(lines).rstrip() + "\n"


def model_context(matches: dict) -> str:
    """The retrieved items, verbatim, for an optional model synthesis."""
    lines: list[str] = []
    gui = matches.get("gui") or []
    if gui:
        lines.append("GUI REFERENCE (exact labels; do not invent others):")
        for item in gui[:3]:
            lines.append(f"- {item['title']}: {item['summary']}")
            for step in item.get("steps", []):
                lines.append(f"  path step: {step}")
            if item.get("cli"):
                lines.append("  related CLI: " + ", ".join(item["cli"]))
            if item.get("settings"):
                lines.append("  settings: " + ", ".join(item["settings"]))
    cli = matches.get("cli") or []
    if cli:
        lines.append("CLI REFERENCE (exact command names/flags only):")
        for item in cli[:4]:
            lines.append(f"- pedacito {item['name']}: {item['summary']}")
            lines.append(f"  usage: {item['usage']}")
            for example in (item.get("examples") or [])[:4]:
                lines.append(f"  example: {example}")
            for flag in (item.get("flags") or [])[:20]:
                lines.append(f"  flag: {flag['flag']}: {flag['help']}")
            if item.get("common"):
                lines.append("  also supports the common project flags: "
                             + ", ".join(f["flag"] for f in _data("COMMON_FLAGS")))
    settings = matches.get("settings") or []
    if settings:
        lines.append("SETTING REFERENCE (key, default, exact GUI location):")
        for item in settings[:6]:
            lines.append(
                f"- {item['key']} (default {item['default_text']}): "
                f"{_first_sentence(item.get('help', ''), 300)}")
            lines.append(f"  GUI: {item.get('gui', '')}")
            lines.append(f"  TOML: {item.get('toml', '')}")
    return "\n".join(lines)
