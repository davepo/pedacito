"""WP-9904: promote recurring rules into deterministic executable sensors.

A sensor turns a recurring review/style/architecture rule into an offline,
fail-closed project check:

``ruff``
    writes ``.pedacito/sensors/ruff.toml`` and records a ruff command sensor.
``typecheck``
    writes ``.pedacito/sensors/mypy.ini`` (+ ``pyrightconfig.json``) and
    records a mypy command sensor.
``pytest``
    writes a deterministic, dependency-free test file under
    ``.pedacito/sensors/test_sensor_<slug>.py`` that enforces the rule over
    the declared scope with AST/text assertions (runnable with
    ``python -m pytest <file>`` completely offline).

The registry lives at ``<root>/.pedacito/sensors/registry.json``.  Every
runner fails closed: a missing tool, missing generated file, pytest error,
timeout or non-zero exit is reported as ``passed=False`` with an explicit
reason -- never as a silent pass.  ``AGENTS.md`` is never rewritten unless the
caller passes ``remove_from_source=True``.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import fileio, safety, security

SENSOR_KINDS = ("ruff", "typecheck", "pytest")
SENSOR_DIR = Path(".pedacito") / "sensors"
SENSOR_REGISTRY_REL = (SENSOR_DIR / "registry.json").as_posix()
SENSOR_RULE_FILES = (".pedacito/rules.md", "AGENTS.md")
SENSOR_MEMORY_FILE = ".pedacito/memory.md"
SENSOR_MAX_FILE_BYTES = 262144
SENSOR_MAX_RULE_CHARS = 4000
SENSOR_MAX_SCOPE_ITEMS = 100
AGENTS_MD_LONG_CHARS = 4000
AGENTS_MD_LONG_LINES = 100
_SENSOR_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SECRET_KEY_RE = re.compile(
    r"(?i)(?:^|[._-])(?:api[_-]?key|apikey|secret|token|password|passwd|"
    r"credential|private[_-]?key|access[_-]?key|auth[_-]?key|authorization|"
    r"client[_-]?secret|_key$)")
_NEGATIVE_RE = re.compile(
    r"(?i)\b(?:no|never|don't|do not|avoid|forbid|forbidden|disallow|"
    r"must not|should not|cannot|can't|without)\b")
_POSITIVE_RE = re.compile(
    r"(?i)\b(?:must|always|require[sd]?|prefer|use|should)\b")


class SensorError(Exception):
    """A sensor promotion/run input was invalid; safe to show."""


def _now_iso() -> str:
    return (datetime.now(timezone.utc).isoformat(timespec="seconds")
            .replace("+00:00", "Z"))


def _root(root) -> Path:
    if root is None or str(root).strip() == "":
        raise SensorError("a project root is required")
    root_p = Path(root).expanduser().resolve()
    if not root_p.is_dir():
        raise SensorError(f"project root is not a directory: {root}")
    return root_p


def _safe_join(root_p: Path, rel: str) -> Path:
    try:
        path = security.resolve_safe_path(root_p, rel)
    except (security.SecurityError, OSError, ValueError) as exc:
        raise SensorError(f"path is unsafe: {rel} ({exc})") from exc
    if security.is_sensitive_path(path):
        raise SensorError(f"path is sensitive: {rel}")
    return path


def _safe_read(root_p: Path, rel: str) -> str:
    try:
        path = _safe_join(root_p, rel)
        if not path.is_file() or path.stat().st_size > SENSOR_MAX_FILE_BYTES:
            return ""
        return fileio.read_text(path, errors="replace")
    except (SensorError, OSError, ValueError):
        return ""


def _safe_write(root_p: Path, rel: str, content: str) -> Path:
    path = _safe_join(root_p, rel)
    fileio.write(path, content)
    return path


def _slugify(text: str, *, max_len: int = 40) -> str:
    raw = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return (raw[:max_len].strip("-") or "rule")


def _rule_id_for(rule_text: str) -> str:
    import hashlib
    digest = hashlib.sha1(rule_text.strip().encode("utf-8")).hexdigest()[:8]
    slug = _slugify(rule_text, max_len=32) or "rule"
    return f"{slug}-{digest}"[:64].rstrip("-")


def _validate_sensor_id(value: object) -> str:
    sid = str(value or "").strip().lower()
    if not sid or not _SENSOR_ID_RE.fullmatch(sid) or ".." in sid:
        raise SensorError(
            f"invalid sensor id {value!r} (use a slug like 'no-shell-true')")
    return sid


def _normalise_scope(scope: object) -> list[str]:
    if scope is None:
        return []
    if isinstance(scope, str):
        scope = [scope]
    if not isinstance(scope, (list, tuple, set)):
        scope = [scope]
    out: list[str] = []
    for entry in scope:
        text = safety.strip_control(str(entry or "")).strip().strip("\"'")
        if not text:
            continue
        if text.startswith(("/", "\\", "~")) or ".." in text.replace(
                "\\", "/").split("/"):
            continue
        if text not in out:
            out.append(text)
        if len(out) >= SENSOR_MAX_SCOPE_ITEMS:
            break
    return out


def _normalise_rule_text(rule: object) -> str:
    if isinstance(rule, dict):
        rule = rule.get("rule") or rule.get("text") or ""
    text = safety.strip_control(str(rule or "")).strip()
    if len(text) > SENSOR_MAX_RULE_CHARS:
        raise SensorError(
            f"rule text is {len(text)} chars; the cap is {SENSOR_MAX_RULE_CHARS}")
    return text


def _suggest_kind(rule_text: str) -> tuple[str, str]:
    low = rule_text.lower()
    if re.search(r"\b(?:type\s*(?:hints?|annotations?)|typed|untyped|typing|"
                 r"mypy|pyright|annotate[sd]?|annotated|typecheck|type-check)",
                 low):
        return ("typecheck",
                "type/style rule is enforced deterministically by a type "
                "checker")
    if re.search(r"\b(ruff|flake8|pylint|lint|linter|linting|format|formatting|"
                 r"style|import order|line length|line-length|whitespace|"
                 r"trailing comma|unused import|noqa)\b", low):
        return ("ruff",
                "lint/style rule maps to a deterministic ruff configuration "
                "sensor")
    return ("pytest",
            "architecture/behaviour rule is enforced by a deterministic "
            "targeted pytest AST/text check")


def _parse_markdown_rules(text: str, source: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    heading = ""
    seen: set[str] = set()
    for raw in str(text or "").splitlines():
        line = safety.strip_control(raw).rstrip()
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            continue
        body = ""
        m = re.match(r"^(?:[-*+]|\d+[.)])\s+(.+)$", stripped)
        if m:
            body = m.group(1).strip()
        elif re.search(r"(?i)\b(?:must|never|always|do not|don't|avoid|"
                       r"require[sd]?|forbid(?:den)?)\b", stripped) \
                and not stripped.startswith(("|", "```")):
            body = stripped
        if len(body) < 4:
            continue
        # A heading-scoped rule reads better when the section is explicit.
        norm = " ".join(body.lower().split())
        if norm in seen:
            continue
        seen.add(norm)
        kind, rationale = _suggest_kind(body)
        rows.append({
            "id": _rule_id_for(body),
            "rule": body,
            "text": body,
            "source": source,
            "section": heading,
            "suggested_kind": kind,
            "rationale": rationale,
        })
    return rows


def _memory_rule_lines(text: str) -> list[str]:
    rows: list[str] = []
    active = False
    for raw in str(text or "").splitlines():
        line = safety.strip_control(raw).rstrip()
        stripped = line.strip()
        if stripped.startswith("#"):
            low = stripped.lstrip("#").strip().lower()
            active = any(word in low for word in (
                "rule", "convention", "style", "architecture", "guideline",
                "standard", "preference"))
            continue
        if not active:
            continue
        m = re.match(r"^(?:[-*+]|\d+[.)])\s+(.+)$", stripped)
        if m and len(m.group(1).strip()) >= 4:
            rows.append(m.group(1).strip())
    return rows


def list_rule_candidates(root) -> list[dict[str, Any]]:
    """Recurring review/style/architecture rules parsed from rules.md,
    AGENTS.md and (when present) memory conventions. Read-only."""
    try:
        root_p = _root(root)
    except SensorError:
        return []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rel in SENSOR_RULE_FILES:
        text = _safe_read(root_p, rel)
        for row in _parse_markdown_rules(text, rel):
            key = " ".join(row["rule"].lower().split())
            if key in seen:
                continue
            seen.add(key)
            rows.append(row)
        if len(rows) >= 200:
            break
    if len(rows) < 200:
        memory_text = _safe_read(root_p, SENSOR_MEMORY_FILE)
        for line in _memory_rule_lines(memory_text):
            key = " ".join(line.lower().split())
            if key in seen:
                continue
            seen.add(key)
            kind, rationale = _suggest_kind(line)
            rows.append({
                "id": _rule_id_for(line),
                "rule": line,
                "text": line,
                "source": SENSOR_MEMORY_FILE,
                "section": "memory",
                "suggested_kind": kind,
                "rationale": rationale,
            })
            if len(rows) >= 200:
                break
    return rows


def _rule_source(root_p: Path, rule_text: str) -> str:
    needle = " ".join(rule_text.lower().split())
    for rel in (*SENSOR_RULE_FILES, SENSOR_MEMORY_FILE):
        text = _safe_read(root_p, rel)
        for line in str(text or "").splitlines():
            cleaned = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", line.strip())
            cleaned = " ".join(cleaned.lower().split())
            if needle and needle in cleaned:
                return rel
    return ""


def _extract_codes(rule_text: str) -> list[str]:
    codes = []
    for match in re.finditer(r"\b([A-Z]{1,4}\d{3,4})\b", rule_text):
        code = match.group(1)
        if code not in codes:
            codes.append(code)
    return codes[:20]


def _ruff_config(rule_text: str) -> str:
    codes = _extract_codes(rule_text)
    line_length = 88
    m = re.search(r"(?i)line[\s-]*length[^0-9]{0,12}(\d{2,4})", rule_text)
    if m:
        try:
            line_length = max(40, min(240, int(m.group(1))))
        except ValueError:
            line_length = 88
    select = codes or ["E", "F", "I", "W"]
    escaped_rule = " ".join(rule_text.split())[:240]
    lines = [
        "# Generated by `pedacito rules promote-sensor` (deterministic).",
        f"# Rule: {escaped_rule}",
        f"line-length = {line_length}",
        "",
        "[lint]",
        "select = [" + ", ".join(json.dumps(c) for c in select) + "]",
        "",
    ]
    return "\n".join(lines)


def _mypy_config(rule_text: str) -> str:
    escaped_rule = " ".join(rule_text.split())[:240]
    lines = [
        "# Generated by `pedacito rules promote-sensor` (deterministic).",
        f"# Rule: {escaped_rule}",
        "[mypy]",
        "strict = True",
        "warn_unused_ignores = True",
        "warn_redundant_casts = True",
        "disallow_untyped_defs = True",
        "",
    ]
    return "\n".join(lines)


def _pyright_config(rule_text: str) -> str:
    data = {
        "typeCheckingMode": "strict",
        "include": [],
        "exclude": [".pedacito", "**/__pycache__"],
    }
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _token_regex(token: str, *, call_ok: bool = True) -> str:
    tok = str(token or "").strip().strip("`\"'")
    if not tok:
        return ""
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*\s*=\s*[A-Za-z0-9_.]+", tok):
        left, right = [p.strip() for p in tok.split("=", 1)]
        return (r"(?<![A-Za-z0-9_])" + re.escape(left)
                + r"\s*=\s*" + re.escape(right) + r"(?![A-Za-z0-9_])")
    if tok.endswith("()") or tok.endswith("("):
        base = tok.rstrip("()")
        return r"(?<![A-Za-z0-9_])" + re.escape(base) + r"\s*\("
    if "(" in tok:
        base = tok.split("(", 1)[0].strip()
        return r"(?<![A-Za-z0-9_])" + re.escape(base) + r"\s*\("
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", tok):
        if call_ok and tok in ("print", "eval", "exec", "open", "input",
                               "compile", "getattr", "setattr", "delattr"):
            return r"(?<![A-Za-z0-9_])" + re.escape(tok) + r"\s*\("
        return r"\b" + re.escape(tok) + r"\b"
    return re.escape(tok)


def _rule_constraints(rule_text: str) -> dict[str, Any]:
    """Derive deterministic AST/text constraints from a rule sentence."""
    text = str(rule_text or "").strip()
    low = text.lower()
    negative = bool(_NEGATIVE_RE.search(text))
    positive = bool(_POSITIVE_RE.search(text)) and not negative
    backticks = re.findall(r"`([^`\n]{1,120})`", text)
    quotes = re.findall(r'"([^"\n]{2,120})"', text) + re.findall(
        r"(?<![A-Za-z])'([^'\n]{2,120})'(?![A-Za-z])", text)
    code_tokens = [t.strip() for t in (backticks + quotes) if t.strip()]

    forbidden_regex: list[str] = []
    forbidden_literals: list[str] = []
    forbidden_imports: list[str] = []
    required_regex: list[str] = []
    forbid_bare_except = False
    require_type_annotations = False

    if "bare except" in low or (
            negative and re.search(r"\bexcept\b", low)
            and not re.search(r"\bexcept\s+(?:exception|baseexception)\b",
                              low)):
        forbid_bare_except = True
    if require_type_annotations is False and (
            re.search(r"\btype\s*(?:hint|annotation)|annotation|annotate|"
                      r"annotated|untyped\b", low)
            or (re.search(r"\btyped\b", low) and "untyped" not in low)):
        if negative and "untyped" not in low and not backticks:
            pass
        else:
            require_type_annotations = True

    # Forbidden imports: "never import requests", "do not import requests".
    if negative or re.search(r"(?i)\bno\s+import", low):
        for m in re.finditer(
                r"(?i)(?:never|do not|don't|avoid|forbid|forbidden|disallow|"
                r"must not|should not|no)\s+(?:(?:use|using)\s+)?"
                r"(?:import|imports|importing)\s+[`'\"]?([A-Za-z_][A-Za-z0-9_.]*)",
                text):
            mod = m.group(1).strip("`'\".")
            if mod and mod not in ("import", "imports", "importing"):
                forbidden_imports.append(mod)
        for m in re.finditer(r"(?i)\b(?:never|do not|don't|avoid|forbid)\s+"
                             r"import\s+([A-Za-z_][A-Za-z0-9_.]*)", text):
            mod = m.group(1).strip("`'\".")
            if mod and mod not in forbidden_imports:
                forbidden_imports.append(mod)

    def _add_forbidden_token(tok: str) -> None:
        tok = str(tok or "").strip().strip("`\"'")
        if not tok:
            return
        if tok.endswith(")") and "(" in tok:
            mod = tok.split("(", 1)[0].strip()
            if mod and mod not in forbidden_imports and "import" in low:
                forbidden_imports.append(mod)
        rx = _token_regex(tok)
        if rx and rx not in forbidden_regex:
            forbidden_regex.append(rx)

    if negative:
        for tok in code_tokens:
            _add_forbidden_token(tok)
        # Code-shaped tokens in the rule itself (shell=True, eval(, TODO...).
        for m in re.finditer(
                r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_.]*\s*=\s*"
                r"(?:True|False|None|[A-Za-z0-9_]+))", text):
            _add_forbidden_token(m.group(1))
        for m in re.finditer(
                r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_.]*)\s*\(", text):
            name = m.group(1)
            if name not in ("no", "never", "avoid", "forbid", "disallow"):
                _add_forbidden_token(name + "(")
        for m in re.finditer(r"\b([A-Z][A-Z0-9_]{2,})\b", text):
            _add_forbidden_token(m.group(1))
        if not forbidden_regex and not forbidden_imports:
            # Phrase fallback: "No <token> ..." / "Avoid <token> ...".
            m = re.search(
                r"(?i)\b(?:no|never|do not|don't|avoid|forbid|forbidden|"
                r"disallow|must not|should not|cannot|can't|without)\s+"
                r"(?:to\s+)?(.{2,120})", text)
            if m:
                phrase = m.group(1).strip()
                phrase = re.split(
                    r"(?i)\s+(?:in|inside|under|anywhere|when|if|because|"
                    r"across)\b|[.;,]", phrase, maxsplit=1)[0].strip()
                phrase = re.sub(
                    r"(?i)^(?:use|using|call|calling|write|writing|have|"
                    r"having|include|including|add|adding|contain|containing|"
                    r"any|a|an|the)\s+", "", phrase).strip()
                if phrase.lower().startswith("bare except"):
                    phrase = ""
                if phrase:
                    words = phrase.split()
                    generic = {
                        "statements", "statement", "comments", "comment",
                        "markers", "marker", "calls", "call", "usage",
                        "strings", "string", "values", "value",
                        "occurrences", "occurrence", "anywhere",
                        "functions", "function", "keywords", "keyword",
                        "tokens", "token", "hardcoded", "direct", "raw",
                        "unnecessary", "new",
                    }
                    token = words[0] if words else phrase
                    if len(words) > 1 and token.lower() in generic \
                            and token.lower() not in ("hardcoded", "direct",
                                                      "raw", "new"):
                        token = words[0]
                    if token.lower() in ("hardcoded", "direct", "raw") \
                            and len(words) > 1:
                        token = words[1]
                    elif token.lower() in ("statements", "comments") \
                            and len(words) > 1:
                        token = words[-1]
                    _add_forbidden_token(token)
    elif positive:
        for tok in code_tokens:
            rx = _token_regex(tok)
            if rx and rx not in required_regex:
                required_regex.append(rx)
        if not required_regex:
            generic_words = {
                "the", "a", "an", "only", "proper", "correct", "clean",
                "small", "simple", "explicit", "consistent", "always",
                "never", "must", "should", "please", "all", "every",
                "safe", "safely", "clear", "clearer", "code", "works",
            }
            for m in re.finditer(
                    r"(?i)\b(?:use|using|prefer|preferring|require[sd]?|"
                    r"always|must)\s+(?:only\s+)?([A-Za-z_][A-Za-z0-9_.]*(?:\(\))?)",
                    text):
                token = m.group(1).strip().rstrip(".")
                if not token or token.lower() in generic_words:
                    continue
                if ( "." in token or "_" in token or token.endswith("()")
                        or token.isupper() or token in (
                            "pathlib", "logging", "dataclasses", "pytest",
                            "ruff", "mypy")):
                    rx = _token_regex(token)
                    if rx and rx not in required_regex:
                        required_regex.append(rx)
    # De-duplicate and bound.
    return {
        "forbidden_regex": forbidden_regex[:20],
        "forbidden_literals": forbidden_literals[:20],
        "forbidden_imports": forbidden_imports[:20],
        "required_regex": required_regex[:20],
        "forbid_bare_except": bool(forbid_bare_except),
        "require_type_annotations": bool(require_type_annotations),
    }


def _pytest_sensor_source(rule_text: str, scope: list[str]) -> str:
    constraints = _rule_constraints(rule_text)
    safe_rule = " ".join(rule_text.split()).replace('"""', '\\"\\"\\"')[:500]
    lines = [
        '"""Deterministic sensor generated by `pdc rules promote-sensor`.',
        "",
        f"Rule: {safe_rule}",
        "Run with: python -m pytest <this file>   (offline, stdlib only)",
        '"""',
        "from __future__ import annotations",
        "",
        "import ast",
        "import re",
        "from pathlib import Path",
        "",
        "ROOT = Path(__file__).resolve().parents[2]",
        "RULE = " + repr(rule_text),
        "SCOPE = " + repr(list(scope)),
        "CONFIG = " + repr(constraints),
        "EXCLUDE_DIRS = {'.git', '.pedacito', '__pycache__', 'node_modules', "
        "'.venv', 'venv', '.tox', '.mypy_cache', '.pytest_cache'}",
        "MAX_BYTES = 512000",
        "",
        "",
        "def _excluded(path: Path) -> bool:",
        "    try:",
        "        rel = path.resolve().relative_to(ROOT.resolve())",
        "    except (OSError, ValueError):",
        "        return True",
        "    if any(part in EXCLUDE_DIRS for part in rel.parts):",
        "        return True",
        "    return False",
        "",
        "",
        "def _targets() -> list[Path]:",
        "    root_resolved = ROOT.resolve()",
        "    entries = SCOPE or ['.']",
        "    found: list[Path] = []",
        "    seen: set[str] = set()",
        "    for entry in entries:",
        "        raw = str(entry or '.').strip()",
        "        if not raw or raw.startswith(('/', '\\\\', '~')) or "
        "'..' in raw.replace('\\\\', '/').split('/'):",
        "            continue",
        "        base = ROOT / raw",
        "        try:",
        "            base.resolve().relative_to(root_resolved)",
        "        except (OSError, ValueError):",
        "            continue",
        "        if base.is_file():",
        "            cand = [base]",
        "        elif base.is_dir():",
        "            cand = sorted(base.rglob('*'))",
        "        else:",
        "            continue",
        "        for path in cand:",
        "            if not path.is_file() or _excluded(path):",
        "                continue",
        "            try:",
        "                rel = path.resolve().relative_to(root_resolved)",
        "            except (OSError, ValueError):",
        "                continue",
        "            key = rel.as_posix()",
        "            if key not in seen:",
        "                seen.add(key)",
        "                found.append(path)",
        "    return sorted(found, key=lambda p: p.as_posix())",
        "",
        "",
        "def _public_function(node: ast.AST) -> bool:",
        "    name = getattr(node, 'name', '') or ''",
        "    return bool(name) and not name.startswith('_')",
        "",
        "",
        "def _missing_annotations(node: ast.AST) -> list[str]:",
        "    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):",
        "        return []",
        "    if not _public_function(node):",
        "        return []",
        "    missing: list[str] = []",
        "    args = list(node.args.posonlyargs) + list(node.args.args) + "
        "list(node.args.kwonlyargs)",
        "    for arg in args:",
        "        if arg.arg in ('self', 'cls'):",
        "            continue",
        "        if arg.annotation is None:",
        "            missing.append(arg.arg)",
        "    if node.args.vararg is not None and node.args.vararg.annotation "
        "is None:",
        "        missing.append('*' + node.args.vararg.arg)",
        "    if node.args.kwarg is not None and node.args.kwarg.annotation "
        "is None:",
        "        missing.append('**' + node.args.kwarg.arg)",
        "    if node.returns is None:",
        "        missing.append('return')",
        "    return missing",
        "",
        "",
        "def test_generated_sensor_rule() -> None:",
        "    files = _targets()",
        "    assert files, (",
        "        'no target files found for scope ' + repr(SCOPE or ['.'])",
        "        + ' (fail-closed: missing target is a failure)')",
        "    violations: list[str] = []",
        "    for path in files:",
        "        rel = path.relative_to(ROOT.resolve()).as_posix()",
        "        try:",
        "            if path.stat().st_size > MAX_BYTES:",
        "                continue",
        "            text = path.read_text(encoding='utf-8', errors='replace')",
        "        except OSError as exc:",
        "            violations.append(f'{rel}: unreadable ({exc})')",
        "            continue",
        "        for rx in CONFIG.get('forbidden_regex') or []:",
        "            if re.search(rx, text):",
        "                violations.append(",
        "                    f'{rel}: forbidden pattern {rx!r} (rule: {RULE})')",
        "        for literal in CONFIG.get('forbidden_literals') or []:",
        "            if literal and literal in text:",
        "                violations.append(",
        "                    f'{rel}: forbidden literal {literal!r}')",
        "        for rx in CONFIG.get('required_regex') or []:",
        "            if not re.search(rx, text):",
        "                violations.append(",
        "                    f'{rel}: required pattern {rx!r} missing')",
        "        if path.suffix == '.py':",
        "            try:",
        "                tree = ast.parse(text, filename=rel)",
        "            except SyntaxError as exc:",
        "                violations.append(f'{rel}: syntax error: {exc}')",
        "                continue",
        "            forbidden_imports = CONFIG.get('forbidden_imports') or []",
        "            for node in ast.walk(tree):",
        "                if isinstance(node, ast.Import):",
        "                    for alias in node.names:",
        "                        top = alias.name.split('.')[0]",
        "                        if top in forbidden_imports or "
        "alias.name in forbidden_imports:",
        "                            violations.append(",
        "                                f'{rel}:{node.lineno}: forbidden "
        "import {alias.name}')",
        "                elif isinstance(node, ast.ImportFrom):",
        "                    mod = (node.module or '').split('.')[0]",
        "                    if mod in forbidden_imports or "
        "(node.module or '') in forbidden_imports:",
        "                        violations.append(",
        "                            f'{rel}:{node.lineno}: forbidden import "
        "{node.module}')",
        "                if CONFIG.get('forbid_bare_except') and isinstance(",
        "                        node, ast.ExceptHandler) and node.type is None:",
        "                    violations.append(",
        "                        f'{rel}:{node.lineno}: bare except')",
        "                if CONFIG.get('require_type_annotations'):",
        "                    missing = _missing_annotations(node)",
        "                    if missing:",
        "                        name = getattr(node, 'name', '?')",
        "                        violations.append(",
        "                            f'{rel}:{getattr(node, \"lineno\", 0)}: "
        "function {name} missing annotations: {missing}')",
        "    assert not violations, (",
        "        'rule violations (' + RULE + '):\\n' + '\\n'.join(",
        "            violations[:40]))",
        "",
    ]
    return "\n".join(lines)


def _registry_path(root_p: Path) -> Path:
    return _safe_join(root_p, SENSOR_REGISTRY_REL)


def _load_registry(root_p: Path) -> list[dict[str, Any]]:
    try:
        path = _registry_path(root_p)
        if not path.is_file() or path.stat().st_size > SENSOR_MAX_FILE_BYTES:
            return []
        data = json.loads(fileio.read_text(path, errors="replace"))
    except (SensorError, OSError, ValueError, TypeError):
        return []
    if isinstance(data, dict):
        raw = data.get("sensors", data.get("entries", []))
    elif isinstance(data, list):
        raw = data
    else:
        raw = []
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        try:
            sid = _validate_sensor_id(entry.get("id"))
        except SensorError:
            continue
        kind = str(entry.get("kind") or "").strip().lower()
        if kind not in SENSOR_KINDS:
            continue
        scope = _normalise_scope(entry.get("scope"))
        out.append({
            "id": sid,
            "rule": str(entry.get("rule") or ""),
            "kind": kind,
            "command": str(entry.get("command") or ""),
            "test_file": str(entry.get("test_file") or ""),
            "config_file": str(entry.get("config_file") or ""),
            "scope": scope,
            "created_at": str(entry.get("created_at") or ""),
            "updated_at": str(entry.get("updated_at") or ""),
            "status": str(entry.get("status") or "active"),
            "fail_closed": True,
        })
    return out


def _save_registry(root_p: Path, sensors: list[dict[str, Any]]) -> None:
    path = _registry_path(root_p)
    payload = {
        "version": 1,
        "sensors": sorted(sensors, key=lambda e: str(e.get("id") or "")),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2,
                      sort_keys=True) + "\n"
    if len(text.encode("utf-8")) > SENSOR_MAX_FILE_BYTES:
        raise SensorError("sensor registry exceeds the storage cap")
    fileio.write(path, text)


def list_sensors(root) -> list[dict[str, Any]]:
    """Registered project sensors with on-disk artifact existence flags."""
    try:
        root_p = _root(root)
    except SensorError:
        return []
    sensors = _load_registry(root_p)
    for entry in sensors:
        test_file = str(entry.get("test_file") or "")
        config_file = str(entry.get("config_file") or "")
        entry["test_file_exists"] = bool(
            test_file and _safe_exists(root_p, test_file))
        entry["config_file_exists"] = bool(
            config_file and _safe_exists(root_p, config_file))
        entry["fail_closed"] = True
    return sensors


def _safe_exists(root_p: Path, rel: str) -> bool:
    try:
        return _safe_join(root_p, rel).is_file()
    except SensorError:
        return False


def _command_for_kind(kind: str, scope: list[str], *, config_rel: str,
                      custom: str | None) -> str:
    if custom:
        return str(custom).strip()
    scoped = list(scope) or ["."]
    tail = " ".join(shlex.quote(part) for part in scoped)
    if kind == "ruff":
        return ("python -m ruff check --config " + config_rel + " " + tail).strip()
    if kind == "typecheck":
        return ("python -m mypy --config-file " + config_rel + " "
                + tail).strip()
    return ""


def _build_sensor_artifacts(root_p: Path, kind: str, rule_text: str,
                            sensor_id: str, scope: list[str],
                            custom_command: str | None
                            ) -> dict[str, Any]:
    if kind == "ruff":
        config_rel = (SENSOR_DIR / "ruff.toml").as_posix()
        content = _ruff_config(rule_text)
        command = _command_for_kind(
            kind, scope, config_rel=config_rel, custom=custom_command)
        return {
            "command": command,
            "test_file": "",
            "config_file": config_rel,
            "files": {config_rel: content},
        }
    if kind == "typecheck":
        config_rel = (SENSOR_DIR / "mypy.ini").as_posix()
        pyright_rel = (SENSOR_DIR / "pyrightconfig.json").as_posix()
        command = _command_for_kind(
            kind, scope, config_rel=config_rel, custom=custom_command)
        return {
            "command": command,
            "test_file": "",
            "config_file": config_rel,
            "files": {
                config_rel: _mypy_config(rule_text),
                pyright_rel: _pyright_config(rule_text),
            },
        }
    slug = re.sub(r"[^a-z0-9]+", "_", sensor_id.lower()).strip("_") or "rule"
    test_rel = (SENSOR_DIR / f"test_sensor_{slug[:48]}.py").as_posix()
    content = _pytest_sensor_source(rule_text, scope)
    command = (custom_command.strip() if custom_command else
               f"python -m pytest {test_rel} -q")
    return {
        "command": command,
        "test_file": test_rel,
        "config_file": "",
        "files": {test_rel: content},
    }


def _agents_md_info(root_p: Path) -> dict[str, Any]:
    text = _safe_read(root_p, "AGENTS.md")
    if not text:
        return {"present": False, "chars": 0, "lines": 0, "long": False}
    chars = len(text)
    lines = len(text.splitlines())
    return {
        "present": True,
        "chars": chars,
        "lines": lines,
        "long": bool(chars > AGENTS_MD_LONG_CHARS
                     or lines > AGENTS_MD_LONG_LINES),
    }


def agents_brevity(root) -> dict[str, Any]:
    """Read-only AGENTS.md size signal for the sensor-promotion UI.

    Returns ``{present, chars, lines, long}``; an invalid root degrades to an
    empty reading rather than raising (the caller only needs the note count).
    """
    try:
        root_p = _root(root)
    except SensorError:
        return {"present": False, "chars": 0, "lines": 0, "long": False}
    return _agents_md_info(root_p)


def _remove_rule_from_agents_md(root_p: Path, rule_text: str) -> bool:
    try:
        path = _safe_join(root_p, "AGENTS.md")
        if not path.is_file():
            return False
        text = fileio.read_text(path, errors="replace")
    except (SensorError, OSError, ValueError):
        return False
    needle = " ".join(rule_text.lower().split())
    kept: list[str] = []
    removed = False
    for line in text.splitlines():
        cleaned = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", line.strip())
        cleaned = " ".join(cleaned.lower().split())
        if needle and needle in cleaned:
            removed = True
            continue
        kept.append(line)
    if not removed:
        return False
    new_text = "\n".join(kept)
    if text.endswith("\n") and not new_text.endswith("\n"):
        new_text += "\n"
    fileio.write(path, new_text)
    return True


def _source_rule_present(root_p: Path, rel: str, rule_text: str) -> bool:
    if not rel:
        return False
    text = _safe_read(root_p, rel)
    needle = " ".join(rule_text.lower().split())
    for line in str(text or "").splitlines():
        cleaned = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", line.strip())
        cleaned = " ".join(cleaned.lower().split())
        if needle and needle in cleaned:
            return True
    return False


def promote_rule_to_sensor(root, rule, *, kind: str = "pytest",
                           rule_id: str | None = None, command: str | None = None,
                           scope=None, dry_run: bool = False,
                           remove_from_source: bool = False) -> dict[str, Any]:
    """Promote one recurring rule into a deterministic, fail-closed sensor.

    Deterministic and offline: no model call, no network and no tool install.
    ``dry_run=True`` previews every artifact and never writes files or the
    registry. Promoting from ``AGENTS.md`` reports duplication and offers
    optional removal (never rewrites without ``remove_from_source=True``);
    a long ``AGENTS.md`` adds a brevity warning.
    """
    try:
        root_p = _root(root)
    except SensorError as exc:
        return {"ok": False, "error": str(exc)}
    try:
        rule_text = _normalise_rule_text(rule)
        kind = str(kind or "pytest").strip().lower()
        if kind not in SENSOR_KINDS:
            return {
                "ok": False,
                "error": (f"unsupported sensor kind {kind!r}; choose one of "
                          f"{', '.join(SENSOR_KINDS)}"),
            }
        if not rule_text:
            return {"ok": False, "error": "rule text is required"}
        sensor_id = (_validate_sensor_id(rule_id) if rule_id
                     else _rule_id_for(rule_text))
        scope_list = _normalise_scope(scope)
    except SensorError as exc:
        return {"ok": False, "error": str(exc)}

    artifacts = _build_sensor_artifacts(
        root_p, kind, rule_text, sensor_id, scope_list, command)
    source = _rule_source(root_p, rule_text)
    agents_info = agents_brevity(root_p)
    warnings: list[str] = []
    if agents_info.get("long"):
        warnings.append(
            "AGENTS.md is long "
            f"({agents_info['chars']} chars / {agents_info['lines']} lines); "
            "promote recurring rules to deterministic sensors to keep it "
            "concise.")
    rule_in_agents = _source_rule_present(root_p, "AGENTS.md", rule_text)
    if (source == "AGENTS.md" or rule_in_agents) and not remove_from_source:
        warnings.append(
            "this rule is duplicated in AGENTS.md; re-promote with "
            "remove_from_source=True (CLI: --remove-from-source) to remove "
            "the line from AGENTS.md and keep it concise.")
    now = _now_iso()
    sensors = _load_registry(root_p)
    existing = next((e for e in sensors if e.get("id") == sensor_id), None)
    entry = {
        "id": sensor_id,
        "rule": rule_text,
        "kind": kind,
        "command": artifacts["command"],
        "test_file": artifacts["test_file"],
        "config_file": artifacts["config_file"],
        "scope": scope_list,
        "created_at": (existing.get("created_at") if existing else "") or now,
        "updated_at": now,
        "status": "active",
        "fail_closed": True,
    }
    removed_from_source = False
    if not dry_run:
        try:
            for rel, content in artifacts["files"].items():
                _safe_write(root_p, rel, content)
            if existing is None:
                sensors.append(entry)
            else:
                sensors = [entry if e.get("id") == sensor_id else e
                           for e in sensors]
            _save_registry(root_p, sensors)
            if remove_from_source:
                removed_from_source = _remove_rule_from_agents_md(
                    root_p, rule_text)
        except (SensorError, OSError, ValueError) as exc:
            return {"ok": False, "error": f"could not write sensor: {exc}"}
    payload: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(dry_run),
        "id": sensor_id,
        "rule": rule_text,
        "kind": kind,
        "command": artifacts["command"],
        "test_file": artifacts["test_file"],
        "config_file": artifacts["config_file"],
        "scope": scope_list,
        "source": source,
        "registry": SENSOR_REGISTRY_REL,
        "sensor": entry,
        "files": dict(artifacts["files"]),
        "warnings": warnings,
        "agents_md": agents_info,
        "agents_md_removal_offered": bool(
            (source == "AGENTS.md" or rule_in_agents)
            and not remove_from_source),
        "removed_from_source": bool(removed_from_source),
        "fail_closed": True,
    }
    return payload


def _resolve_command(root_p: Path, command_text: str) -> tuple[list[str] | None,
                                                                str]:
    try:
        parts = shlex.split(command_text or "")
    except ValueError as exc:
        return None, f"invalid sensor command: {exc}"
    if not parts:
        return None, "sensor command is empty"
    first = str(parts[0])
    if first in ("python", "python3", "py"):
        if len(parts) >= 3 and parts[1] == "-m":
            module = parts[2]
            if importlib.util.find_spec(module) is None:
                return None, (f"{module} tool is not installed "
                              "(fail-closed offline)")
            return [sys.executable, *parts[1:]], ""
        if shutil.which(first) is None:
            return None, f"command not found: {first} (fail-closed offline)"
        return [first, *parts[1:]], ""
    exe = shutil.which(first)
    if exe is None:
        if first in ("ruff", "mypy", "pytest"):
            if importlib.util.find_spec(first) is None:
                return None, (f"{first} tool is not installed "
                              "(fail-closed offline)")
            return [sys.executable, "-m", first, *parts[1:]], ""
        return None, f"command not found: {first} (fail-closed offline)"
    return [exe, *parts[1:]], ""


def _tail(text: str, limit: int = 1500) -> str:
    clean = safety.strip_control(str(text or "")).strip()
    if len(clean) <= limit:
        return clean
    return "..." + clean[-limit:]


def run_sensor(root, sensor_id, *, timeout: int = 30) -> dict[str, Any]:
    """Run one registered sensor; every failure path returns ``passed=False``.

    Missing tools, missing generated test/config files, pytest errors/no
    tests, non-zero exits and timeouts are explicit failures -- never skipped
    passes.
    """
    try:
        root_p = _root(root)
        sid = _validate_sensor_id(sensor_id)
    except SensorError as exc:
        return {"ok": False, "passed": False, "sensor_id": str(sensor_id),
                "status": "error", "reason": str(exc), "returncode": None,
                "output": ""}
    sensors = {entry["id"]: entry for entry in _load_registry(root_p)}
    entry = sensors.get(sid)
    if entry is None:
        return {"ok": False, "passed": False, "sensor_id": sid,
                "status": "missing", "reason": f"unknown sensor: {sid}",
                "returncode": None, "output": ""}
    kind = entry.get("kind", "")
    test_rel = str(entry.get("test_file") or "")
    config_rel = str(entry.get("config_file") or "")
    try:
        timeout_i = max(1, int(timeout))
    except (TypeError, ValueError):
        timeout_i = 30

    if kind == "pytest":
        if not test_rel:
            return {"ok": False, "passed": False, "sensor_id": sid,
                    "kind": kind, "status": "failed", "returncode": None,
                    "reason": "sensor has no generated test file",
                    "output": ""}
        try:
            test_path = _safe_join(root_p, test_rel)
        except SensorError as exc:
            return {"ok": False, "passed": False, "sensor_id": sid,
                    "kind": kind, "status": "failed", "returncode": None,
                    "reason": str(exc), "output": ""}
        if not test_path.is_file():
            return {"ok": False, "passed": False, "sensor_id": sid,
                    "kind": kind, "status": "failed", "returncode": None,
                    "reason": (f"generated test file is missing: {test_rel} "
                               "(fail-closed)"), "output": ""}
        if importlib.util.find_spec("pytest") is None:
            return {"ok": False, "passed": False, "sensor_id": sid,
                    "kind": kind, "status": "failed", "returncode": None,
                    "reason": "pytest is not installed (fail-closed offline)",
                    "output": ""}
        cmd = [sys.executable, "-m", "pytest", str(test_path), "-q",
               "-p", "no:cacheprovider"]
    else:
        if kind not in ("ruff", "typecheck"):
            return {"ok": False, "passed": False, "sensor_id": sid,
                    "kind": kind, "status": "failed", "returncode": None,
                    "reason": f"unsupported sensor kind: {kind!r}",
                    "output": ""}
        if config_rel:
            try:
                config_path = _safe_join(root_p, config_rel)
            except SensorError as exc:
                return {"ok": False, "passed": False, "sensor_id": sid,
                        "kind": kind, "status": "failed", "returncode": None,
                        "reason": str(exc), "output": ""}
            if not config_path.is_file():
                return {"ok": False, "passed": False, "sensor_id": sid,
                        "kind": kind, "status": "failed", "returncode": None,
                        "reason": (f"sensor config file is missing: "
                                   f"{config_rel} (fail-closed)"),
                        "output": ""}
        cmd, why = _resolve_command(root_p, str(entry.get("command") or ""))
        if cmd is None:
            return {"ok": False, "passed": False, "sensor_id": sid,
                    "kind": kind, "status": "failed", "returncode": None,
                    "reason": why, "output": ""}

    try:
        proc = subprocess.run(
            cmd, cwd=str(root_p), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout_i,
            stdin=subprocess.DEVNULL, shell=False)
    except subprocess.TimeoutExpired:
        return {
            "ok": False, "passed": False, "sensor_id": sid, "kind": kind,
            "status": "failed", "returncode": None,
            "reason": f"sensor timed out after {timeout_i}s (fail-closed)",
            "output": "",
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False, "passed": False, "sensor_id": sid, "kind": kind,
            "status": "failed", "returncode": None,
            "reason": f"could not run sensor: {exc} (fail-closed)",
            "output": "",
        }
    output = _tail((proc.stdout or "") + "\n" + (proc.stderr or ""))
    passed = proc.returncode == 0
    if passed:
        reason = "passed"
        status = "passed"
    else:
        status = "failed"
        reason = (f"sensor failed with exit code {proc.returncode}"
                  + (f": {output}" if output else ""))
    return {
        "ok": passed,
        "passed": passed,
        "sensor_id": sid,
        "id": sid,
        "kind": kind,
        "status": status,
        "returncode": proc.returncode,
        "reason": reason,
        "output": output,
        "command": " ".join(cmd),
    }


def run_sensors(root, *, only=None) -> dict[str, Any]:
    """Run registered sensors (all, or ``only`` ids) and return a summary."""
    try:
        root_p = _root(root)
    except SensorError as exc:
        return {"ok": False, "passed": False, "total": 0, "passed_count": 0,
                "failed_count": 0, "results": [], "sensors": [],
                "error": str(exc)}
    sensors = _load_registry(root_p)
    if only is None:
        wanted: list[str] | None = None
    elif isinstance(only, str):
        wanted = [only]
    elif isinstance(only, (list, tuple, set)):
        wanted = [str(x) for x in only]
    else:
        wanted = [str(only)]
    selected: list[dict[str, Any]] = []
    if wanted is None:
        selected = sensors
    else:
        wanted_set = set(wanted)
        selected = [s for s in sensors if s.get("id") in wanted_set]
        known = {s.get("id") for s in selected}
        for sid in wanted:
            if sid not in known:
                selected.append({"id": sid, "kind": "", "unknown": True})
    results: list[dict[str, Any]] = []
    for entry in selected:
        if entry.get("unknown"):
            results.append({
                "ok": False, "passed": False,
                "sensor_id": entry.get("id"), "status": "missing",
                "reason": f"unknown sensor: {entry.get('id')}",
                "returncode": None, "output": "",
            })
        else:
            results.append(run_sensor(root_p, str(entry.get("id") or "")))
    passed_count = sum(1 for r in results if r.get("passed"))
    failed_count = len(results) - passed_count
    all_passed = failed_count == 0 and len(results) == len(selected)
    if not results and wanted is None:
        all_passed = True
    return {
        "ok": all_passed,
        "passed": all_passed,
        "total": len(results),
        "passed_count": passed_count,
        "failed_count": failed_count,
        "results": results,
        "sensors": results,
    }


__all__ = [
    "SENSOR_KINDS",
    "SENSOR_DIR",
    "SENSOR_REGISTRY_REL",
    "SensorError",
    "list_rule_candidates",
    "promote_rule_to_sensor",
    "list_sensors",
    "run_sensor",
    "run_sensors",
]
