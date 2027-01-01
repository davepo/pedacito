"""Declarative agent personas (WP-6003, §3.3).

A persona is a small, inert Markdown document under
``.pedacito/agents/<name>.md`` (project) or ``<user config>/agents/<name>.md``
(user), with an optional YAML-subset frontmatter block::

    ---
    name: reviewer
    description: Read-only code review
    allowed_tools: [read, grep, find, outline, diff]
    denied_tools: [write, append, delete]
    read_only: true
    permission_mode: plan
    max_cost_usd: 0.25
    ---
    You are a careful reviewer. ...

The body is the persona's system prompt. Five personas ship with Pedacito
(`BUNDLED_PERSONAS`); project and user files override a bundled persona with
the same name. Everything is parsed with a pure-stdlib YAML-subset parser --
no PyYAML, no `eval`, no imports from the document.

A persona can only ever NARROW what the workspace already allows:

* ``permission_mode`` / ``approval_policy`` are intersected with the config's
  effective values through `policy.narrow_permission_mode` /
  `policy.narrow_approval_policy` (a persona asking for ``danger`` under an
  ``ask`` workspace stays ``ask``);
* ``read_only`` clears every mutating capability flag and forces plan mode;
* ``allowed_tools`` / ``denied_tools`` narrow the policy engine and the tool
  schema; they can never re-enable a tool the workspace disabled;
* ``max_steps`` / ``max_cost_usd`` only lower an existing cap (a zero cap is
  "unset", so a persona cap may fill it, which is still narrowing).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import policy, safety, security

__all__ = [
    "AGENTS_SUBDIR",
    "USER_AGENTS_SUBDIR",
    "BUNDLED_PERSONAS",
    "AgentPersona",
    "PersonaError",
    "YamlSubsetError",
    "apply_persona_to_config",
    "list_personas",
    "load_persona",
    "parse_yaml_subset",
    "parse_persona_text",
]

AGENTS_SUBDIR = Path(".pedacito") / "agents"
USER_AGENTS_SUBDIR = Path("agents")
BUNDLED_PERSONAS = ("planner", "builder", "reviewer", "tester", "documenter",
                    "creator")

_PERSONA_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_MAX_PROMPT_CHARS = 20000


class PersonaError(ValueError):
    """A persona document or name could not be loaded safely."""


class YamlSubsetError(ValueError):
    """The document is outside the supported YAML subset."""


# --------------------------------------------------------------------------- #
# pure-stdlib YAML subset                                                     #
# --------------------------------------------------------------------------- #

def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_ignorable(line: str) -> bool:
    stripped = line.strip()
    return (not stripped or stripped.startswith("#")
            or stripped in ("---", "..."))


def _strip_comment(text: str) -> str:
    """Drop a trailing ``# comment`` outside single/double quotes."""
    quote = ""
    out: list[str] = []
    for i, ch in enumerate(text):
        if quote:
            out.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            continue
        if ch == "#" and (i == 0 or text[i - 1] in " \t"):
            break
        out.append(ch)
    return "".join(out).rstrip()


def _split_pair(text: str) -> tuple[str, str]:
    """``(key, rest)`` at the first colon outside quotes/brackets."""
    quote = ""
    depth = 0
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth = max(0, depth - 1)
        elif ch == ":" and depth == 0:
            return text[:i].strip(), text[i + 1:].strip()
    raise YamlSubsetError(f"expected 'key: value', got {text!r}")


def _split_inline(text: str, sep: str = ",") -> list[str]:
    """Split an inline list/map body on top-level separators."""
    parts: list[str] = []
    quote = ""
    depth = 0
    start = 0
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in "[{(":
            depth += 1
        elif ch in "]})":
            depth = max(0, depth - 1)
        elif ch == sep and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _scalar(text: str) -> Any:
    s = text.strip()
    if not s:
        return None
    if s[0] == "[" and s.endswith("]"):
        return [_scalar(part) for part in _split_inline(s[1:-1]) if part]
    if s[0] == "{" and s.endswith("}"):
        out: dict[str, Any] = {}
        for part in _split_inline(s[1:-1]):
            key, rest = _split_pair(part)
            out[_unquote(key)] = _scalar(rest)
        return out
    if len(s) >= 2 and s[0] == s[-1] == "'":
        return s[1:-1].replace("''", "'")
    if len(s) >= 2 and s[0] == s[-1] == '"':
        try:
            return json.loads(s)
        except ValueError:
            return s[1:-1]
    low = s.lower()
    if low in ("null", "~", "none"):
        return None
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if re.fullmatch(r"-?\d+", s):
        try:
            return int(s)
        except ValueError:
            return s
    if re.fullmatch(r"-?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", s):
        try:
            return float(s)
        except ValueError:
            return s
    return s


def _unquote(text: str) -> str:
    value = _scalar(text)
    return value if isinstance(value, str) else str(value)


class _YamlParser:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.i = 0

    def skip(self) -> None:
        while self.i < len(self.lines) and _is_ignorable(self.lines[self.i]):
            self.i += 1

    def parse(self) -> Any:
        self.skip()
        if self.i >= len(self.lines):
            return {}
        indent = _indent(self.lines[self.i])
        value = self.parse_block(indent)
        self.skip()
        if self.i < len(self.lines):
            raise YamlSubsetError(
                f"unexpected content at line {self.i + 1}: "
                f"{self.lines[self.i].strip()!r}")
        return value

    def parse_block(self, indent: int) -> Any:
        self.skip()
        if self.i >= len(self.lines):
            return None
        if _indent(self.lines[self.i]) < indent:
            return None
        if self.lines[self.i].strip().startswith("- "):
            return self.parse_sequence(indent)
        return self.parse_mapping(indent)

    def parse_sequence(self, indent: int) -> list[Any]:
        out: list[Any] = []
        while True:
            self.skip()
            if self.i >= len(self.lines):
                break
            line = self.lines[self.i]
            if _indent(line) != indent:
                break
            text = line.strip()
            if not text.startswith("- "):
                break
            item_text = text[2:].strip()
            self.i += 1
            if not item_text:
                self.skip()
                if (self.i < len(self.lines)
                        and _indent(self.lines[self.i]) > indent):
                    out.append(self.parse_block(_indent(self.lines[self.i])))
                else:
                    out.append(None)
            elif self._looks_like_pair(item_text):
                out.append(self._parse_item_mapping(item_text, indent))
            else:
                out.append(_scalar(_strip_comment(item_text)))
        return out

    @staticmethod
    def _looks_like_pair(text: str) -> bool:
        if text.startswith(("'", '"', "[", "{")):
            return False
        try:
            key, _rest = _split_pair(text)
        except YamlSubsetError:
            return False
        return bool(key)

    def _parse_item_mapping(self, item_text: str, indent: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        key, rest = _split_pair(item_text)
        out[_unquote(key)] = self._value_after(rest, indent)
        self.skip()
        if self.i < len(self.lines) and _indent(self.lines[self.i]) > indent:
            child = self.parse_block(_indent(self.lines[self.i]))
            if isinstance(child, dict):
                out.update(child)
        return out

    def _value_after(self, rest: str, parent_indent: int) -> Any:
        raw = rest.strip()
        if not raw:
            self.skip()
            if (self.i < len(self.lines)
                    and _indent(self.lines[self.i]) > parent_indent):
                return self.parse_block(_indent(self.lines[self.i]))
            return None
        if raw[0] in ("|", ">"):
            return self._block_scalar(parent_indent, raw)
        return _scalar(_strip_comment(raw))

    def _block_scalar(self, parent_indent: int, header: str) -> str:
        folded = header.startswith(">")
        chomp = "-" if "-" in header else ("+" if "+" in header else "")
        raw: list[str] = []
        content_indent: int | None = None
        while self.i < len(self.lines):
            line = self.lines[self.i]
            if not line.strip():
                raw.append("")
                self.i += 1
                continue
            ind = _indent(line)
            if ind <= parent_indent:
                break
            if content_indent is None:
                content_indent = ind
            raw.append(line[content_indent:] if len(line) >= content_indent
                       else line.lstrip(" "))
            self.i += 1
        if chomp != "+":
            while raw and not raw[-1].strip():
                raw.pop()
        if folded:
            pieces: list[str] = []
            for line in raw:
                if not line.strip():
                    pieces.append("\n")
                elif pieces and not pieces[-1].endswith("\n"):
                    pieces.append(" " + line)
                else:
                    pieces.append(line)
            text = "".join(pieces)
        else:
            text = "\n".join(raw)
        if chomp != "-":
            text += "\n"
        return text

    def parse_mapping(self, indent: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        while True:
            self.skip()
            if self.i >= len(self.lines):
                break
            line = self.lines[self.i]
            ind = _indent(line)
            if ind < indent:
                break
            if ind > indent:
                break
            text = line.strip()
            if text.startswith("- ") or text in ("---", "..."):
                break
            key, rest = _split_pair(text)
            self.i += 1
            out[_unquote(key)] = self._value_after(rest, indent)
        return out


def parse_yaml_subset(text: str) -> Any:
    """Parse the small YAML subset used by persona frontmatter and workflow
    specs. Supports nested maps/sequences by indentation, inline ``[...]`` /
    ``{...}`` values, quoted strings, booleans/numbers/null, comments, and
    literal (``|``) / folded (``>``) block scalars. Anything outside the
    subset raises `YamlSubsetError`; evaluation never happens."""
    expanded = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.expandtabs(2).rstrip() for line in expanded.splitlines()]
    return _YamlParser(lines).parse()


# --------------------------------------------------------------------------- #
# persona documents                                                           #
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class AgentPersona:
    """One declarative agent persona (see the module docstring)."""

    name: str
    description: str
    system_prompt: str
    source: str                       # "bundled" | "user" | "project"
    model_profile: str = ""
    prompt_profile: str = ""
    allowed_tools: tuple[str, ...] = ()
    denied_tools: tuple[str, ...] = ()
    permission_mode: str = ""
    approval_policy: str = ""
    read_only: bool = False
    max_steps: int = 0
    max_cost_usd: float = 0.0
    # WP-91104: a persona may turn the strict cost ceiling ON (never off) —
    # reserving before every billable call is strictly narrower than the
    # legacy estimate-only path. The bundled `builder` persona pairs it with
    # `max_cost_usd: 5.0` so delegated builder instances get a hard $5.00 cap.
    strict_cost_budget: bool = False

    def to_dict(self) -> dict[str, Any]:
        """A JSON-safe summary (the prompt is capped and redacted)."""
        return {
            "name": self.name,
            "description": _clean_text(self.description, 300),
            "system_prompt": _clean_text(self.system_prompt,
                                         _MAX_PROMPT_CHARS),
            "source": self.source,
            "model_profile": self.model_profile,
            "prompt_profile": self.prompt_profile,
            "allowed_tools": list(self.allowed_tools),
            "denied_tools": list(self.denied_tools),
            "permission_mode": self.permission_mode,
            "approval_policy": self.approval_policy,
            "read_only": self.read_only,
            "max_steps": self.max_steps,
            "max_cost_usd": self.max_cost_usd,
            "strict_cost_budget": self.strict_cost_budget,
        }


def _clean_text(value: Any, limit: int) -> str:
    text = security.redact_secrets_in_text(safety.redact(str(value or "")))
    return text[:limit]


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return default


def _as_tools(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(part).strip() for part in value]
    else:
        items = [str(value).strip()]
    seen: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.append(item)
    return tuple(seen)


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    body = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = body.split("\n")
    start = 0
    while start < len(lines) and not lines[start].strip():
        start += 1
    if start >= len(lines) or lines[start].strip() != "---":
        return {}, body.strip()
    end = start + 1
    while end < len(lines) and lines[end].strip() != "---":
        end += 1
    if end >= len(lines):
        raise PersonaError("frontmatter is not closed by a second '---'")
    meta_text = "\n".join(lines[start + 1:end])
    meta = parse_yaml_subset(meta_text)
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        raise PersonaError("frontmatter must be a mapping")
    return meta, "\n".join(lines[end + 1:]).strip()


def parse_persona_text(
    text: str, *, name: str, source: str = "project"
) -> AgentPersona:
    """Parse one persona Markdown document (frontmatter + system prompt)."""
    meta, body = _split_frontmatter(text)
    declared = str(meta.get("name") or name or "").strip()
    if not declared:
        raise PersonaError("persona has no name")
    if not _PERSONA_NAME_RE.match(declared):
        raise PersonaError(
            f"invalid persona name {declared!r}; use letters, digits, '_' or '-'")
    mode = str(meta.get("permission_mode") or "").strip().lower()
    if mode and mode not in policy.PERMISSION_MODES:
        raise PersonaError(f"unknown permission_mode {mode!r}")
    approval = str(meta.get("approval_policy") or "").strip().lower()
    if approval and approval not in policy.APPROVAL_POLICIES:
        raise PersonaError(f"unknown approval_policy {approval!r}")
    prompt = body or str(meta.get("system_prompt") or "").strip()
    if not prompt:
        raise PersonaError(f"persona {declared!r} has an empty system prompt")
    return AgentPersona(
        name=declared,
        description=str(meta.get("description") or "").strip(),
        system_prompt=prompt[:_MAX_PROMPT_CHARS],
        source=source,
        model_profile=str(meta.get("model_profile") or "").strip(),
        prompt_profile=str(meta.get("prompt_profile") or "").strip(),
        allowed_tools=_as_tools(
            meta.get("allowed_tools", meta.get("tools"))),
        denied_tools=_as_tools(
            meta.get("denied_tools", meta.get("deny_tools"))),
        permission_mode=mode,
        approval_policy=approval,
        read_only=_as_bool(meta.get("read_only", False)),
        max_steps=_as_int(meta.get("max_steps"), 0),
        max_cost_usd=_as_float(meta.get("max_cost_usd"), 0.0),
        strict_cost_budget=_as_bool(
            meta.get("strict_cost_budget", False)),
    )


_BUNDLED_SPECS: dict[str, dict[str, Any]] = {
    "planner": {
        "description": "Read-only investigation and implementation planning.",
        "read_only": True,
        "permission_mode": "plan",
        "allowed_tools": ("read", "grep", "find", "outline", "callers",
                          "usages", "context", "todo", "done"),
        "denied_tools": ("write", "append", "move", "delete", "run",
                         "browser", "mcp", "fetch"),
        "max_steps": 12,
        "prompt": (
            "You are the Planner. Investigate the repository and produce a "
            "precise, minimal implementation plan: the files to touch, the "
            "interfaces to preserve, the edge cases to cover, and the exact "
            "verification command. Do not edit files. Prefer evidence from "
            "the repository over assumptions, and cite file:line."
        ),
    },
    "builder": {
        "description": "Implements a scoped change and verifies it.",
        "allowed_tools": ("read", "grep", "find", "outline", "callers",
                          "usages", "write", "append", "move", "delete",
                          "run", "run_test", "diff", "done"),
        "max_steps": 30,
        # WP-91104: a builder instance enforces a strict $5.00 cost ceiling.
        # The persona only ever narrows: strict mode turns ON the
        # reservation-based refusal path, and a $5.00 cap fills an unset
        # cap (or lowers a larger one) exactly like max_cost_usd above.
        "max_cost_usd": 5.0,
        "strict_cost_budget": True,
        "prompt": (
            "You are the Builder. Implement the requested change with the "
            "smallest coherent edit set. Read before writing, preserve the "
            "existing public API and style, and run the narrowest verification "
            "that proves the change works. Report exactly what changed and "
            "what remains."
        ),
    },
    "reviewer": {
        "description": "Read-only correctness, security and regression review.",
        "read_only": True,
        "permission_mode": "plan",
        "allowed_tools": ("read", "grep", "find", "outline", "diff",
                          "callers", "usages", "diagnose", "done"),
        "denied_tools": ("write", "append", "move", "delete", "run", "mcp",
                         "browser"),
        "max_steps": 16,
        "prompt": (
            "You are the Reviewer. Review the change as an adversarial senior "
            "engineer. Look for correctness bugs, security regressions, policy "
            "or path-containment violations, broken compatibility, and missing "
            "tests. Do not edit files. Cite concrete file:line evidence and "
            "rank findings by severity."
        ),
    },
    "tester": {
        "description": "Runs and narrows tests without editing source.",
        "allowed_tools": ("read", "grep", "find", "outline", "run_test",
                          "run", "diagnose", "diff", "done"),
        "denied_tools": ("write", "append", "move", "delete", "browser",
                         "mcp", "fetch"),
        "max_steps": 20,
        "prompt": (
            "You are the Tester. Design and run the narrowest deterministic "
            "checks that can falsify the change. Do not edit source files. "
            "Report the exact command, its output summary, and whether the "
            "result is green, red, or inconclusive."
        ),
    },
    "documenter": {
        "description": "Updates documentation and user-facing help.",
        "allowed_tools": ("read", "grep", "find", "outline", "write",
                          "append", "diff", "done"),
        "denied_tools": ("delete", "move", "run", "browser", "mcp", "fetch"),
        "max_steps": 18,
        "prompt": (
            "You are the Documenter. Update the documentation that the change "
            "actually affects, in both English and Spanish when the project "
            "ships paired docs. Keep examples runnable, do not invent features, "
            "and preserve existing anchors and links."
        ),
    },
    "creator": {
        "description": "Designs skills, commands, hooks and codemod recipes "
                       "read-only; the harness writes validated artifacts.",
        "read_only": True,
        "permission_mode": "plan",
        "allowed_tools": ("read", "grep", "find", "outline", "callers",
                          "usages", "context", "diff"),
        "denied_tools": ("write", "append", "move", "delete", "run", "mcp",
                         "fetch", "browser", "screenshot", "shell"),
        "max_steps": 16,
        "prompt": (
            "You are the Creator. Inspect the repository read-only and produce "
            "a complete, structured specification for one reusable artifact: "
            "its kind (skill, command, hook, codemod or package), a valid name, "
            "a one-line description, the trigger phrases, and the full Markdown "
            "or TOML body. Never edit repository files, never run shell "
            "commands, and never claim an artifact was written. The harness "
            "validates names and paths, writes the package atomically, and runs "
            "the package audit and offline evaluation before any reload. Hooks "
            "and codemods stay untrusted until the user runs `pdc trust`."
        ),
    },
}


def _bundled_persona(name: str) -> AgentPersona:
    spec = _BUNDLED_SPECS[name]
    return AgentPersona(
        name=name,
        description=str(spec.get("description") or ""),
        system_prompt=str(spec.get("prompt") or ""),
        source="bundled",
        allowed_tools=_as_tools(spec.get("allowed_tools")),
        denied_tools=_as_tools(spec.get("denied_tools")),
        permission_mode=str(spec.get("permission_mode") or ""),
        read_only=bool(spec.get("read_only", False)),
        max_steps=_as_int(spec.get("max_steps"), 0),
        max_cost_usd=_as_float(spec.get("max_cost_usd"), 0.0),
        strict_cost_budget=_as_bool(spec.get("strict_cost_budget", False)),
    )


def _user_agents_dir() -> Path:
    try:
        from ..config import user_config_dir
        return Path(user_config_dir()) / USER_AGENTS_SUBDIR
    except Exception:
        return Path.home() / ".config" / "pedacito" / USER_AGENTS_SUBDIR


def _contained_file(directory: Path, filename: str) -> Path | None:
    """`directory/filename` resolved inside `directory`, skipping links/junctions
    that escape it. Returns None when the file is absent or unsafe."""
    try:
        if directory.is_symlink() or security.is_junction_or_reparse(directory):
            return None
        candidate = directory / filename
        if candidate.is_symlink() or security.is_junction_or_reparse(candidate):
            return None
        resolved = security.resolve_safe_path(directory, filename)
    except (OSError, ValueError, security.SecurityError):
        return None
    return resolved if resolved.is_file() else None


def _persona_from_dir(directory: Path, name: str, source: str) -> AgentPersona | None:
    path = _contained_file(directory, f"{name}.md")
    if path is None:
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise PersonaError(f"{path.name} appears to be UTF-16; re-save as UTF-8")
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PersonaError(f"{path.name} is not valid UTF-8: {exc}") from exc
    return parse_persona_text(text, name=name, source=source)


def _validate_name(name: str) -> str:
    clean = str(name or "").strip()
    if not clean:
        raise PersonaError("persona name is required")
    if not _PERSONA_NAME_RE.match(clean):
        raise PersonaError(
            f"invalid persona name {clean!r}; use letters, digits, '_' or '-'")
    return clean


def load_persona(name: str, root: Path | None = None) -> AgentPersona:
    """Load one persona by name, project file > user file > bundled.

    A missing name raises `PersonaError` with the available names. Persona
    files are contained by `security.resolve_safe_path`; symlinks or NTFS
    junctions that escape their agents directory are ignored.
    """
    clean = _validate_name(name)
    if root is not None:
        project = _persona_from_dir(Path(root) / AGENTS_SUBDIR, clean, "project")
        if project is not None:
            return project
    user = _persona_from_dir(_user_agents_dir(), clean, "user")
    if user is not None:
        return user
    if clean in BUNDLED_PERSONAS:
        return _bundled_persona(clean)
    available = ", ".join(item.name for item in list_personas(root))
    raise PersonaError(
        f"unknown persona {clean!r}; available: {available or 'none'}")


def list_personas(root: Path | None = None) -> list[AgentPersona]:
    """Every persona visible from `root`, sorted by name.

    Bundled personas come first, then user files, then project files; a later
    source replaces an earlier one with the same name. Unreadable or malformed
    files are skipped so one bad document never hides the rest.
    """
    found: dict[str, AgentPersona] = {
        name: _bundled_persona(name) for name in BUNDLED_PERSONAS
    }
    directories = [(_user_agents_dir(), "user")]
    if root is not None:
        directories.append((Path(root) / AGENTS_SUBDIR, "project"))
    for directory, source in directories:
        try:
            if not directory.is_dir() or directory.is_symlink() \
                    or security.is_junction_or_reparse(directory):
                continue
            entries = sorted(directory.glob("*.md"))
        except OSError:
            continue
        for path in entries:
            try:
                persona = _persona_from_dir(directory, path.stem, source)
            except PersonaError:
                continue
            if persona is not None:
                found[persona.name] = persona
    return [found[name] for name in sorted(found)]


# --------------------------------------------------------------------------- #
# config application (strict narrowing)                                       #
# --------------------------------------------------------------------------- #

_MUTATING_FLAGS = (
    "allow_write", "allow_shell", "allow_browser", "allow_screenshots",
    "allow_mcp", "enable_mcp", "allow_fetch", "enable_web", "allow_image_gen",
)


def _narrow_steps(current: int, requested: int) -> int:
    cur = max(0, int(current or 0))
    want = max(0, int(requested or 0))
    if want <= 0:
        return cur
    if cur <= 0:
        return want
    return min(cur, want)


def _narrow_cost(current: float, requested: float) -> float:
    cur = max(0.0, float(current or 0.0))
    want = max(0.0, float(requested or 0.0))
    if want <= 0.0:
        return cur
    if cur <= 0.0:
        return want
    return min(cur, want)


def apply_persona_to_config(
    cfg: Any, persona: AgentPersona, *, root: Path | None = None
) -> Any:
    """A narrowed copy of `cfg` with `persona` applied.

    Every change is a narrowing: permission/approval modes are intersected,
    mutating flags are only ever cleared, tool lists are intersected, and
    step/cost caps are only ever lowered. The input config is never mutated.
    """
    from .. import session_ctx

    if persona.permission_mode \
            and persona.permission_mode not in policy.PERMISSION_MODES:
        raise PersonaError(f"unknown permission_mode {persona.permission_mode!r}")
    if persona.approval_policy \
            and persona.approval_policy not in policy.APPROVAL_POLICIES:
        raise PersonaError(
            f"unknown approval_policy {persona.approval_policy!r}")

    cfg_out = session_ctx.clone_config(cfg)
    if cfg_out is None:
        return cfg

    current_mode = str(getattr(cfg_out, "permission_mode", "ask") or "ask").lower()
    if current_mode not in policy.PERMISSION_MODES:
        current_mode = "ask"
    current_approval = str(
        getattr(cfg_out, "approval_policy", "ask") or "ask").lower()
    if current_approval not in policy.APPROVAL_POLICIES:
        current_approval = "ask"

    mode = policy.narrow_permission_mode(current_mode,
                                         persona.permission_mode)
    if persona.read_only:
        mode = "plan"
    approval = policy.narrow_approval_policy(current_approval,
                                             persona.approval_policy)
    cfg_out.permission_mode = mode
    cfg_out.approval_policy = approval
    cfg_out.sources = dict(getattr(cfg_out, "sources", {}) or {})
    cfg_out.sources["permission_mode"] = f"persona:{persona.name}"
    cfg_out.sources["approval_policy"] = f"persona:{persona.name}"

    if persona.read_only or mode == "plan":
        for flag in _MUTATING_FLAGS:
            if hasattr(cfg_out, flag):
                setattr(cfg_out, flag, False)
    # A persona never turns a capability back on: no flag is set True here.

    cfg_out.max_steps = _narrow_steps(getattr(cfg_out, "max_steps", 0),
                                      persona.max_steps)
    cfg_out.max_cost = _narrow_cost(getattr(cfg_out, "max_cost", 0.0),
                                    persona.max_cost_usd)
    # WP-91104: a persona may only ever turn the strict cost ceiling ON.
    # Strict mode is the reservation-based refusal path — strictly narrower
    # than the legacy estimate-only budget — so enabling it stays within the
    # "a persona can only narrow" invariant (the bundled builder persona
    # pairs it with the $5.00 cap above). An already-strict config is kept.
    if persona.strict_cost_budget and not bool(
            getattr(cfg_out, "strict_cost_budget", False)):
        cfg_out.strict_cost_budget = True
        cfg_out.sources["strict_cost_budget"] = f"persona:{persona.name}"
    cfg_out.persona = persona.name
    cfg_out.persona_description = persona.description
    cfg_out.persona_system_prompt = persona.system_prompt
    cfg_out.persona_allowed_tools = tuple(persona.allowed_tools)
    cfg_out.persona_denied_tools = tuple(persona.denied_tools)
    cfg_out._persona_allowed_tools = tuple(persona.allowed_tools)
    cfg_out._persona_denied_tools = tuple(persona.denied_tools)
    if persona.model_profile:
        cfg_out.persona_model_profile = persona.model_profile
    if persona.prompt_profile:
        cfg_out.persona_prompt_profile = persona.prompt_profile

    wants_policy = bool(
        persona.allowed_tools or persona.denied_tools or persona.read_only
        or persona.permission_mode or persona.approval_policy
        or persona.max_cost_usd > 0.0 or persona.strict_cost_budget)
    if wants_policy:
        parent = getattr(cfg, "policy", None)
        if parent is None:
            parent = policy.engine_for(cfg, root)
        if parent is not None and hasattr(parent, "child_policy"):
            child = parent.child_policy(
                role="",
                permission_mode=mode if persona.permission_mode or persona.read_only else "",
                approval_policy=approval if persona.approval_policy else "",
                allowed_tools=persona.allowed_tools,
                denied_tools=persona.denied_tools,
                max_cost_usd=persona.max_cost_usd,
            )
        else:
            child = policy.PolicyEngine(
                cfg_out, root,
                _forced_mode=mode if persona.permission_mode or persona.read_only else "",
                _forced_approval=approval if persona.approval_policy else "",
            )
        child.allowed_tools = _intersect_tools(
            getattr(parent, "allowed_tools", ()), persona.allowed_tools)
        child.denied_tools = _union_tools(
            getattr(parent, "denied_tools", ()), persona.denied_tools)
        child.max_cost_usd = _narrow_cost(
            getattr(parent, "max_cost_usd", 0.0), persona.max_cost_usd)
        cfg_out.policy = child
    return cfg_out


def _intersect_tools(parent: Any, requested: Any) -> tuple[str, ...]:
    parent_tools = tuple(str(t) for t in (parent or ()) if str(t))
    requested_tools = tuple(str(t) for t in (requested or ()) if str(t))
    if not parent_tools:
        return requested_tools
    if not requested_tools:
        return parent_tools
    return tuple(t for t in requested_tools if t in parent_tools)


def _union_tools(parent: Any, requested: Any) -> tuple[str, ...]:
    out: list[str] = []
    for item in (*tuple(parent or ()), *tuple(requested or ())):
        text = str(item)
        if text and text not in out:
            out.append(text)
    return tuple(out)
