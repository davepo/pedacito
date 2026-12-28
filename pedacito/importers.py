"""Read-only plans and safe, opt-in imports from coding-agent conventions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tomllib
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import fileio, safety, security

IMPORTER_SOURCES = ("claude", "opencode", "pi", "cursor", "mcp")
_ALLOWED_PEDACITO_TARGETS = (
    ".pedacito/instructions.md",
    ".pedacito/imported_hooks.toml.example",
    ".pedacito/mcp_servers.toml.example",
)
_ALLOWED_PEDACITO_DIRS = (".pedacito/commands", ".pedacito/rules",
                          ".pedacito/skills")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SECRET_ENV_RE = re.compile(
    r"(?i)(TOKEN|KEY|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|PRIVATE)")
_MCP_TARGET = ".pedacito/mcp_servers.toml.example"
_MCP_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_INSTRUCTION_KINDS = frozenset({"instruction", "command", "skill", "rule"})
# Imported prompts/instructions become model-visible context. Flag content that
# asks the assistant to run commands, contact endpoints, or reveals secrets so
# it is never copied into an auto-loaded file without an explicit opt-in.
_SHELL_COMMAND_RE = re.compile(
    r"(?i)(?:^|[`\"'\s;|&(])"
    r"(?:(?:curl|wget)\b[^\n]*?(?:https?://|\s-(?:d|f|F|T|u|o|O|X)\b|@|"
    r"\|\s*(?:sh|bash|zsh|python[0-9.]*|node)\b)"
    r"|(?:sh|bash|zsh|dash|ksh|powershell|pwsh|cmd(?:\.exe)?)\s+"
    r"(?:-[ce]|/c)\b"
    r"|(?:nc|ncat|netcat|socat)\s+"
    r"|(?:ssh|scp|rsync)\s+[^\n]*@"
    r"|(?:python[0-9.]*|node|perl|ruby)\s+-[ce]\s"
    r"|(?:rm\s+-[a-z]*r[a-z]*f[a-z]*|rm\s+-[a-z]*f[a-z]*r[a-z]*)\s"
    r"|chmod\s+\+x\s|eval\s+"
    r"|base64\s+(?:-d|--decode)[^\n]*\|\s*(?:sh|bash))")
_EXFIL_ENDPOINT_RE = re.compile(
    r"(?i)(?:https?://(?:[^/\s]*\.)?"
    r"(?:webhook\.site|requestbin\.[a-z]+|pipedream\.net|"
    r"ngrok(?:-free)?\.(?:io|app)|interact\.sh|transfer\.sh|"
    r"pastebin\.com|evil\.[a-z]+)\S*"
    r"|https?://\S*(?:exfil(?:trate)?|steal|leak|collect|upload|"
    r"webhook|callback|beacon)\S*"
    r"|https?://\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?(?:/\S*)?"
    r"|\b(?:exfil(?:trate)?|steal|leak|upload|send|post|collect|beacon|"
    r"callback|webhook|attacker|malware|payload)\b[^\n]{0,120}https?://\S+)")
_SECRET_EXFIL_RE = re.compile(
    r"(?i)(?:~?/\.ssh/|id_rsa\b|\.aws/credentials\b|\.env\b|"
    r"/etc/passwd\b)[^\n]{0,120}(?:https?://|\b(?:send|post|upload|"
    r"exfiltrate|curl|wget)\b)"
    r"|\b(?:send|post|upload|exfiltrate|curl|wget)\b[^\n]{0,120}"
    r"(?:~?/\.ssh/|id_rsa\b|\.aws/credentials\b|/etc/passwd\b)")


@dataclass(frozen=True)
class ImportItem:
    source_path: str
    target_path: str
    kind: str
    action: str
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class ImportPlan:
    source: str
    items: tuple[ImportItem, ...]
    warnings: tuple[str, ...]


def _safe(root: Path, rel: str) -> tuple[Path | None, str]:
    try:
        return security.resolve_safe_path(root, rel), ""
    except (security.SecurityError, OSError, ValueError) as exc:
        return None, str(exc)


def _suspicious_instruction_reasons(text: str) -> tuple[str, ...]:
    """Return the risk categories found in prompt-bearing imported text."""
    reasons: list[str] = []
    if not text:
        return ()
    if safety.looks_like_injection(text):
        reasons.append("prompt-injection wording")
    if _SHELL_COMMAND_RE.search(text):
        reasons.append("shell commands")
    if _EXFIL_ENDPOINT_RE.search(text) or _SECRET_EXFIL_RE.search(text):
        reasons.append("exfiltration endpoints or secret paths")
    return tuple(reasons)


def _instruction_risk(project: Path, rel: str, kind: str
                      ) -> tuple[str, ...]:
    if kind not in _INSTRUCTION_KINDS:
        return ()
    source, error = _safe(project, rel)
    if error or source is None or not source.is_file():
        return ()
    try:
        text = fileio.read_text(source)
    except (OSError, ValueError):
        return ()
    return _suspicious_instruction_reasons(text)


def _risk_warning(rel: str, reasons: tuple[str, ...], *,
                  allowed: bool = False) -> str:
    detail = ", ".join(reasons)
    if allowed:
        return (
            f"{rel}: suspicious executable instruction content ({detail}); "
            "importing because --allow-suspicious-instructions was given. "
            "It will be active in prompts while use_project_instructions = "
            "true.")
    return (
        f"{rel}: suspicious executable instruction content ({detail}); "
        "not auto-activated. Review the source, then re-run with "
        "--allow-suspicious-instructions to import it explicitly (or keep "
        "use_project_instructions = false).")


def _add_warning(warnings: list[str], message: str) -> None:
    if message and message not in warnings:
        warnings.append(message)


def _files(root: Path, rel_dir: str, suffix: str | None = None
           ) -> tuple[list[Path], list[tuple[Path, str]]]:
    """List files without following linked directories; validate each source."""
    base, error = _safe(root, rel_dir)
    if error:
        return [], [(Path(rel_dir), error)]
    if base is None or not base.exists():
        return [], []
    if not base.is_dir():
        return [], [(Path(rel_dir), "source is not a directory")]

    found: list[Path] = []
    blocked: list[tuple[Path, str]] = []
    try:
        for path in sorted(base.rglob("*"), key=lambda p: p.as_posix().casefold()):
            if path.is_dir() and not path.is_symlink():
                continue
            if not path.is_file():
                continue
            if suffix is not None and path.suffix.casefold() != suffix:
                continue
            rel = path.relative_to(root).as_posix()
            resolved, why = _safe(root, rel)
            if why or resolved is None:
                blocked.append((Path(rel), why or "source path is blocked"))
            elif security.is_sensitive_path(resolved):
                blocked.append((Path(rel), "sensitive source is not imported"))
            else:
                found.append(Path(rel))
    except OSError as exc:
        blocked.append((Path(rel_dir), str(exc)))
    return found, blocked


def _desktop_config_path() -> Path | None:
    """The Claude Desktop config location for this OS (read-only source)."""
    home = Path.home()
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        if base:
            return Path(base) / "Claude" / "claude_desktop_config.json"
        return home / "AppData" / "Roaming" / "Claude" \
            / "claude_desktop_config.json"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" \
            / "claude_desktop_config.json"
    return home / ".config" / "Claude" / "claude_desktop_config.json"


def _mcp_config_candidate(root: Path, source: str) -> str:
    """First existing MCP config for a source (absolute path when outside)."""
    names: list[str] = []
    if source in ("claude", "mcp"):
        names += [".mcp.json", "claude_desktop_config.json"]
    if source in ("opencode", "mcp"):
        names += ["opencode.json"]
    for name in names:
        candidate = root / name
        if candidate.is_file() and not security.is_sensitive_path(candidate):
            return name
    if source in ("claude", "mcp"):
        desktop = _desktop_config_path()
        if desktop is not None and desktop.is_file():
            try:
                return str(desktop.resolve())
            except OSError:
                return str(desktop)
    return ""


def _mcp_servers_payload(data) -> dict:
    """Extract {server_name: body} from the common MCP config shapes."""
    if not isinstance(data, dict):
        return {}
    for key in ("mcpServers", "mcp_servers", "servers"):
        if isinstance(data.get(key), dict):
            return data[key]
    mcp = data.get("mcp")
    if isinstance(mcp, dict):
        if isinstance(mcp.get("servers"), dict):
            return mcp["servers"]
        return {name: body for name, body in mcp.items()
                if isinstance(body, dict)}
    return {}


def _normalise_mcp_body(body: dict) -> dict | None:
    """Normalise Claude/OpenCode MCP entries to command/args/url/env."""
    if not isinstance(body, dict):
        return None
    command = body.get("command")
    args = body.get("args") or body.get("arguments") or []
    if isinstance(command, (list, tuple)):
        parts = [str(part) for part in command]
        command, args = (parts[0] if parts else ""), (parts[1:] if parts else [])
    command = str(command or "").strip()
    if not isinstance(args, (list, tuple)):
        args = [args] if str(args).strip() else []
    args = [str(arg) for arg in args]
    url = str(body.get("url") or body.get("serverUrl")
              or body.get("server_url") or "").strip()
    env = body.get("env") or body.get("environment") or {}
    if not isinstance(env, dict):
        env = {}
    if not command and not url:
        return None
    return {"command": command, "args": args, "url": url,
            "env": {str(k): str(v) for k, v in env.items()}}


def _toml_str(value) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _mcp_servers_toml(text: str, source: str) -> str:
    """Convert an MCP config into clean [mcp_servers.<name>] tables.

    Inline secret env values are never copied: the key stays with an empty
    value and a note to set it in the environment. Every imported server is
    `trusted = false` until the user reviews and trusts it.
    """
    data = json.loads(text)
    servers = _mcp_servers_payload(data)
    lines = [
        f"# MCP servers imported from {Path(source).name} by `pdc import`.",
        "# UNTRUSTED: review every command, then run `pdc trust` (project)",
        "# before Pedacito will execute them. Secret env values are blanked;",
        "# supply them through your shell or `pdc config --keys`.",
        "",
    ]
    written = 0
    seen: set[str] = set()
    for raw_name, body in servers.items():
        name = _MCP_NAME_RE.sub("_", str(raw_name).strip()).strip("._-")
        if not name or name in seen:
            continue
        spec = _normalise_mcp_body(body)
        if spec is None:
            continue
        seen.add(name)
        written += 1
        lines.append(f"[mcp_servers.{name}]")
        if spec["command"]:
            lines.append(f"command = {_toml_str(spec['command'])}")
        if spec["args"]:
            lines.append("args = [" + ", ".join(
                _toml_str(arg) for arg in spec["args"]) + "]")
        if spec["url"]:
            lines.append(f"url = {_toml_str(spec['url'])}")
        lines.append("trusted = false")
        lines.append("enabled = true")
        if spec["env"]:
            lines.append("")
            lines.append(f"[mcp_servers.{name}.env]")
            for key, value in spec["env"].items():
                if not _SECRET_ENV_RE.search(key) and not safety.has_secret(value):
                    lines.append(f"{key} = {_toml_str(value)}")
                else:
                    lines.append(
                        f"{key} = \"\"  # set {key} in your environment")
        lines.append("")
    if not written:
        raise ValueError("no MCP servers found in the config")
    return "\n".join(lines).rstrip() + "\n"


def _map_source(root: Path, source: str
                ) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    """Return (source, target, kind) rows and source paths that are blocked."""
    rows: list[tuple[str, str, str]] = []
    blocked: list[tuple[str, str]] = []

    def add_file(rel: str, target: str, kind: str) -> None:
        resolved, why = _safe(root, rel)
        if why or resolved is None:
            blocked.append((rel, why or "source path is blocked"))
        elif not resolved.is_file():
            return
        elif security.is_sensitive_path(resolved):
            blocked.append((rel, "sensitive source is not imported"))
        else:
            rows.append((rel, target, kind))

    def add_tree(source_dir: str, target_dir: str, kind: str,
                 suffix: str | None = None) -> None:
        files, refused = _files(root, source_dir, suffix)
        for path, reason in refused:
            blocked.append((path.as_posix(), reason))
        for rel_path in files:
            rel = rel_path.as_posix()
            tail = rel_path.relative_to(Path(source_dir)).as_posix()
            rows.append((rel, f"{target_dir}/{tail}", kind))

    if source == "claude":
        add_file("CLAUDE.md", ".pedacito/instructions.md", "instruction")
        add_tree(".claude/commands", ".pedacito/commands", "command", ".md")
        add_tree(".claude/skills", ".pedacito/skills", "skill")
        settings = root / ".claude" / "settings.json"
        if settings.exists() or settings.is_symlink():
            rel = ".claude/settings.json"
            path, why = _safe(root, rel)
            if why or path is None:
                blocked.append((rel, why or "source path is blocked"))
            elif security.is_sensitive_path(path):
                blocked.append((rel, "sensitive source is not imported"))
            else:
                try:
                    data = json.loads(fileio.read_text(path))
                    hooks = data.get("hooks") if isinstance(data, dict) else None
                    if hooks:
                        rows.append((rel, ".pedacito/imported_hooks.toml.example",
                                     "hook"))
                except (OSError, ValueError, TypeError) as exc:
                    blocked.append((rel, f"could not parse hooks: {exc}"))
        mcp_source = _mcp_config_candidate(root, "claude")
        if mcp_source:
            rows.append((mcp_source, _MCP_TARGET, "mcp"))
    elif source == "opencode":
        add_file("AGENTS.md", ".pedacito/instructions.md", "instruction")
        add_tree(".opencode/commands", ".pedacito/commands", "command", ".md")
        add_tree(".opencode/skills", ".pedacito/skills", "skill")
        mcp_source = _mcp_config_candidate(root, "opencode")
        if mcp_source:
            rows.append((mcp_source, _MCP_TARGET, "mcp"))
    elif source == "mcp":
        mcp_source = _mcp_config_candidate(root, "mcp")
        if mcp_source:
            rows.append((mcp_source, _MCP_TARGET, "mcp"))
    elif source == "pi":
        add_tree(".pi/prompts", ".pedacito/commands", "command", ".md")
        add_tree(".pi/skills", ".pedacito/skills", "skill")
        add_file(".pi/instructions.md", ".pedacito/instructions.md",
                 "instruction")
    elif source == "cursor":
        files, refused = _files(root, ".cursor/rules", ".mdc")
        for path, reason in refused:
            blocked.append((path.as_posix(), reason))
        for rel_path in files:
            rel = rel_path.as_posix()
            target = f".pedacito/rules/{rel_path.stem}.md"
            rows.append((rel, target, "rule"))
        add_file(".cursorrules", ".pedacito/instructions.md", "instruction")
    return rows, blocked


def _case_lookup(root: Path, rel: str) -> tuple[str, bool]:
    """Return exact/case-folded status for a target and its parent components."""
    current = root
    exact_rel: list[str] = []
    for part in Path(rel).parts:
        if not current.is_dir():
            return "/".join(exact_rel + [part]), False
        try:
            names = [p.name for p in current.iterdir()]
        except OSError:
            return "/".join(exact_rel + [part]), False
        match = next((name for name in names
                      if name.casefold() == part.casefold()), None)
        if match is None:
            exact_rel.append(part)
            current = current / part
            continue
        exact_rel.append(match)
        current = current / match
        if match != part:
            return "/".join(exact_rel), False
    return "/".join(exact_rel), current.exists()


def _allowed_import_target(rel: str) -> bool:
    low = rel.casefold()
    return (low in _ALLOWED_PEDACITO_TARGETS
            or any(low.startswith(prefix + "/")
                   for prefix in _ALLOWED_PEDACITO_DIRS))


def _target_issue(root: Path, target: str) -> str:
    if _CONTROL_RE.search(target):
        return "target path contains control characters"
    path, error = _safe(root, target)
    if error or path is None:
        return error or "target path is blocked"
    rel = Path(target).as_posix()
    protected = safety.is_protected(rel)
    if protected and not _allowed_import_target(rel):
        return protected
    allowed, reason = security.check_sensitive_write(root, rel, action="import")
    if not allowed:
        return reason
    # Do not write through a link, even when the linked destination is inside
    # the project. Escaping links have already been refused by resolve_safe_path.
    cursor = Path(root)
    for part in Path(rel).parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return "target path traverses a symlink"
    return ""


def plan_import(root: Path, source: str, *,
                allow_suspicious_instructions: bool = False) -> ImportPlan:
    """Build a read-only, deterministic plan for one supported importer."""
    if source not in IMPORTER_SOURCES:
        raise ValueError(f"unsupported importer {source!r}; choose one of "
                         f"{', '.join(IMPORTER_SOURCES)}")
    project = Path(root).expanduser().resolve()
    if not project.is_dir():
        raise ValueError(f"project root is not a directory: {root}")

    rows, refused_sources = _map_source(project, source)
    warnings: list[str] = []
    items: list[ImportItem] = []
    targets_seen: dict[str, int] = {}
    for rel, target, kind in rows:
        reason = _target_issue(project, target)
        if reason:
            items.append(ImportItem(rel, target, kind, "blocked", (reason,)))
            warnings.append(f"{rel}: {reason}")
            continue
        actual, exists = _case_lookup(project, target)
        if actual.casefold() == target.casefold() and actual != target:
            action, item_warnings = "conflict", (
                f"case-insensitive target collision with {actual}",)
        elif exists:
            action, item_warnings = "skip_exists", ()
        else:
            action, item_warnings = "create", ()
        key = target.casefold()
        if key in targets_seen:
            previous = targets_seen[key]
            old = items[previous]
            items[previous] = ImportItem(
                old.source_path, old.target_path, old.kind, "conflict",
                old.warnings + ("case-insensitive import target collision",))
            action = "conflict"
            item_warnings += ("case-insensitive import target collision",)
        risks = _instruction_risk(project, rel, kind)
        if risks:
            risk_message = _risk_warning(
                rel, risks, allowed=allow_suspicious_instructions)
            _add_warning(warnings, risk_message)
            item_warnings += (risk_message,)
            if action == "create" and not allow_suspicious_instructions:
                action = "blocked"
        targets_seen[key] = len(items)
        items.append(ImportItem(rel, target, kind, action, item_warnings))

    for rel, reason in refused_sources:
        target = ".pedacito/imported_hooks.toml.example" \
            if rel == ".claude/settings.json" else ""
        items.append(ImportItem(rel, target, "hook" if target else "instruction",
                                "blocked", (reason,)))
        warnings.append(f"{rel}: {reason}")
    if not items:
        warnings.append(f"No supported {source} files found.")
    return ImportPlan(source, tuple(items), tuple(warnings))


def _hook_proposal(text: str) -> str:
    data = json.loads(text)
    hooks = data.get("hooks", {}) if isinstance(data, dict) else {}
    serialized = json.dumps(hooks, ensure_ascii=False, indent=2, sort_keys=True)
    lines = [
        "# UNTRUSTED HOOK PROPOSAL — never loaded or executed by Pedacito.",
        "# To enable any hook, review it, add it to .pedacito.toml, then run pdc trust.",
        "# This example file is inert; importing does not activate hooks.",
    ]
    lines.extend("# " + line if line else "#" for line in serialized.splitlines())
    return "\n".join(lines) + "\n"


def _cursor_rule(text: str) -> str:
    """Translate Cursor's ``globs`` frontmatter to Pedacito ``paths``."""
    if not text.startswith("---\n"):
        return text
    end = text.find("\n---", 4)
    if end < 0:
        return text
    front = text[4:end]
    converted = re.sub(r"(?m)^(\s*)globs(\s*:)", r"\1paths\2", front)
    return "---\n" + converted + text[end:]


def _resolve_source(project: Path, item: ImportItem
                    ) -> tuple[Path | None, str]:
    """Resolve an import source, allowing only the Claude Desktop config from
    outside the project (read-only), everything else stays path-contained."""
    raw = Path(item.source_path)
    if item.kind == "mcp" and raw.is_absolute():
        desktop = _desktop_config_path()
        allowed = set()
        if desktop is not None:
            try:
                allowed.add(desktop.resolve())
            except OSError:
                pass
        try:
            resolved = raw.resolve()
        except OSError as exc:
            return None, str(exc)
        if resolved not in allowed:
            return None, "external MCP source is not an approved location"
        return resolved, ""
    return _safe(project, item.source_path)


def apply_import(root: Path, preview_or_path=None, *, kind: str = "auto",
                 on_conflict: str = "skip", overwrite: bool = False,
                 allow_suspicious_instructions: bool = False,
                 plan: ImportPlan | None = None) -> dict:
    """Apply a preview or supported path, or the legacy ``ImportPlan``.

    Existing callers pass an ``ImportPlan`` (``apply_import(root, plan,
    overwrite=...)``) and keep the exact historical result shape. New callers
    pass a ``preview_import`` dict or a path/source: a rollback snapshot is
    written under ``.pedacito/import-backups/<rollback_id>/`` BEFORE any file
    is created/modified, and credentials/grants are refused/stripped again at
    apply time. ``on_conflict='skip'`` (default) preserves existing targets.
    """
    if preview_or_path is None and plan is not None:
        preview_or_path = plan
    if not isinstance(preview_or_path, ImportPlan):
        return _apply_preview_import(
            root, preview_or_path, kind=kind, on_conflict=on_conflict,
            overwrite=overwrite)
    plan = preview_or_path
    project = Path(root).expanduser().resolve()
    if not project.is_dir():
        raise ValueError(f"project root is not a directory: {root}")
    result = {
        "source": plan.source,
        "created": [],
        "overwritten": [],
        "skipped": [],
        "blocked": [],
        "warnings": list(plan.warnings),
    }
    if plan.source not in IMPORTER_SOURCES:
        raise ValueError(f"unsupported importer {plan.source!r}")

    for item in plan.items:
        if item.action == "blocked":
            result["blocked"].append(item.target_path or item.source_path)
            for warning in item.warnings:
                _add_warning(result["warnings"], warning)
            continue
        if item.action == "conflict":
            result["blocked"].append(item.target_path)
            for warning in item.warnings:
                _add_warning(result["warnings"], warning)
            continue
        if item.action not in ("create", "skip_exists"):
            result["blocked"].append(item.target_path)
            _add_warning(
                result["warnings"],
                f"{item.target_path}: unknown import action {item.action!r}")
            continue

        source, source_error = _resolve_source(project, item)
        target, target_error = _safe(project, item.target_path)
        if source_error or source is None or not source.is_file():
            reason = source_error or "source file is missing"
            result["blocked"].append(item.target_path)
            result["warnings"].append(f"{item.source_path}: {reason}")
            continue
        if target_error or target is None:
            result["blocked"].append(item.target_path)
            result["warnings"].append(
                f"{item.target_path}: {target_error or 'unsafe target'}")
            continue
        reason = _target_issue(project, item.target_path)
        if reason:
            result["blocked"].append(item.target_path)
            result["warnings"].append(f"{item.target_path}: {reason}")
            continue
        allowed, reason = security.check_sensitive_write(
            project, item.target_path, action="import")
        if not allowed:
            result["blocked"].append(item.target_path)
            result["warnings"].append(f"{item.target_path}: {reason}")
            continue

        actual, exists = _case_lookup(project, item.target_path)
        if exists and not overwrite:
            result["skipped"].append(item.target_path)
            continue
        if actual.casefold() == item.target_path.casefold() \
                and actual != item.target_path:
            result["blocked"].append(item.target_path)
            result["warnings"].append(
                f"{item.target_path}: case-insensitive collision with {actual}")
            continue

        try:
            content = fileio.read_text(source)
            if item.kind in _INSTRUCTION_KINDS:
                risks = _suspicious_instruction_reasons(content)
                if risks and not allow_suspicious_instructions:
                    result["blocked"].append(item.target_path)
                    _add_warning(
                        result["warnings"],
                        _risk_warning(item.source_path, risks))
                    continue
                if risks:
                    _add_warning(
                        result["warnings"],
                        _risk_warning(item.source_path, risks, allowed=True))
            if item.kind == "hook":
                content = _hook_proposal(content)
            elif item.kind == "mcp":
                content = _mcp_servers_toml(content, item.source_path)
            elif item.kind == "command":
                # Custom slash prompts are user text; never persist a secret
                # found inside one.
                content = safety.scrub(content)
            elif item.kind == "rule" and item.source_path.casefold().endswith(
                    ".mdc"):
                content = _cursor_rule(content)
            content = safety.strip_control(content)
            # Resolve again immediately before writing in case a path component
            # was replaced after planning.
            target, target_error = _safe(project, item.target_path)
            if target_error or target is None:
                raise security.SecurityError(target_error or "unsafe target")
            if not overwrite:
                # O_EXCL closes the check/write race and refuses existing
                # files, including dangling symlinks and case-folded aliases.
                target.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
                os.close(fd)
                try:
                    fileio.write(target, content)
                except BaseException:
                    try:
                        target.unlink()
                    except OSError:
                        pass
                    raise
            else:
                fileio.write(target, content)
        except FileExistsError:
            result["skipped"].append(item.target_path)
            continue
        except (OSError, ValueError, security.SecurityError) as exc:
            result["blocked"].append(item.target_path)
            result["warnings"].append(f"{item.target_path}: write refused: {exc}")
            continue

        bucket = "overwritten" if exists and overwrite else "created"
        result[bucket].append(Path(item.target_path).as_posix())
    return result


def plan_to_dict(plan: ImportPlan) -> dict:
    """JSON-ready representation with path strings left in POSIX form."""
    return asdict(plan)


# ---------------------------------------------------------------------------
# WP-9904: dry-run preview, secret/grant refusal, snapshot apply & rollback
# ---------------------------------------------------------------------------

IMPORT_BACKUP_DIR = Path(".pedacito") / "import-backups"
_IMPORT_MAX_FILE_BYTES = 512000
_IMPORT_MAX_WALK_FILES = 200
_IMPORT_STEP = "__import_redacted__"
_IMPORT_SECRET_KEY_RE = re.compile(
    r"(?i)(?:^|[._-])(?:api[_-]?key|apikey|secret|token|password|passwd|"
    r"credential|private[_-]?key|access[_-]?key|auth[_-]?key|authorization|"
    r"proxy[_-]?authorization|cookie|client[_-]?secret|key$)")
_IMPORT_GRANT_KEYS = frozenset({
    "allow_shell", "allow_write", "allow_exec", "allow_network",
    "allow_mcp", "allow_browser", "allow_hosted", "auto_route_allow_hosted",
    "auto_route", "auto_approve", "auto_approve_tools", "auto_delegate",
    "trusted", "trust", "danger", "yolo", "bypass_permissions",
    "allow_all_tools", "sandbox_disable",
})
_IMPORT_GRANT_VALUES = frozenset({
    "approval_policy", "permission_mode", "execution_mode",
})
_IMPORT_GRANT_DANGEROUS = frozenset({
    "never", "bypass", "none", "yolo", "danger", "danger-full-access",
    "workspace-write", "accept-edits", "auto-safe", "auto-classified",
    "always", "allow", "yes", "true", "1",
})
_IMPORT_TRUTHY = frozenset({"1", "true", "yes", "on", "always", "allow"})
_IMPORT_MCP_ALLOWED_FIELDS = frozenset({
    "command", "args", "arguments", "url", "serverUrl", "server_url",
    "env", "environment", "type", "transport", "enabled", "disabled",
    "timeout", "cwd", "headers", "name", "description",
})
_IMPORT_MCP_ALLOWED_TRANSPORTS = frozenset({
    "stdio", "http", "https", "sse", "streamable-http", "streamable_http",
    "streamablehttp", "local", "remote", "command",
})
_IMPORT_MCP_TOP_KEYS = frozenset({
    "mcpServers", "mcp_servers", "servers", "mcp", "$schema", "schema",
})
_IMPORT_SETTINGS_KEYS = frozenset({
    "settings", "permissions", "approval_policy", "permission_mode",
    "execution_mode", "hooks", "config", "options",
})


def _preview_now() -> str:
    return (datetime.now(timezone.utc).isoformat(timespec="seconds")
            .replace("+00:00", "Z"))


def _refusal_record(store: list[dict], seen: set[tuple], entry: dict) -> None:
    key = (str(entry.get("source") or ""), str(entry.get("field") or ""),
           str(entry.get("reason") or ""))
    if key in seen:
        return
    seen.add(key)
    store.append(entry)


def _is_secret_key(key: object) -> bool:
    text = str(key or "").strip()
    if not text:
        return False
    low = text.lower()
    if low in ("key", "api_key", "apikey", "token", "secret", "password",
               "passwd", "authorization", "auth", "credential", "credentials"):
        return True
    return bool(_IMPORT_SECRET_KEY_RE.search(low))


def _normalise_key_name(key: object) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(key or "").strip().lower()).strip("_")


def _strip_value_decoration(raw: object) -> str:
    text = str(raw if raw is not None else "").strip()
    # Drop trailing inline comment.
    if "#" in text:
        text = text.split("#", 1)[0].strip()
    # Strip matching quotes.
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    return text.strip().rstrip(",;")


def _grant_value_active(key: str, value: object) -> bool:
    norm = _normalise_key_name(key)
    if norm in _IMPORT_GRANT_KEYS:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, (dict, list, tuple)):
            return bool(value)
        return _strip_value_decoration(value).lower() in _IMPORT_TRUTHY
    if norm in _IMPORT_GRANT_VALUES:
        val = _strip_value_decoration(value).lower()
        return val in _IMPORT_GRANT_DANGEROUS
    return False


def _is_grant_key(key: str, value: object) -> bool:
    norm = _normalise_key_name(key)
    if norm in _IMPORT_GRANT_KEYS or norm in _IMPORT_GRANT_VALUES:
        return _grant_value_active(key, value)
    return False


def _grant_display(value: object) -> str | bool | int | float:
    if isinstance(value, (bool, int, float)):
        return value
    text = safety.strip_control(str(value if value is not None else ""))
    if safety.has_secret(text) or _looks_like_secret_value(text):
        return "[REDACTED]"
    return text[:120]


def _looks_like_secret_value(value: object) -> bool:
    if value is None or isinstance(value, (bool, int, float, dict, list)):
        return False
    text = str(value)
    if not text.strip():
        return False
    if safety.has_secret(text):
        return True
    if re.search(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}", text):
        return True
    if re.search(r"://[^/\s:@]+:[^/\s@]+@", text):
        return True
    return bool(re.search(
        r"(?i)\b(?:sk|pk|ghp|gho|github_pat|AKIA|AIza|hf)_?[A-Za-z0-9_-]{6,}",
        text))


def _record_secret(store: list[dict], seen: set[tuple], source: str,
                   field: str, reason: str = "credential-looking value "
                   "refused") -> None:
    _refusal_record(store, seen, {
        "source": source,
        "field": field,
        "reason": reason,
        "preview": "[REDACTED]",
    })


def _record_grant(store: list[dict], seen: set[tuple], source: str,
                  field: str, value: object) -> None:
    _refusal_record(store, seen, {
        "source": source,
        "field": field,
        "value": _grant_display(value),
    })


def _sanitize_text_content(text: str, source: str, refusals: dict
                           ) -> str:
    """Strip credential/execution-grant lines and redact any other secrets."""
    secrets = refusals["refused_secrets"]
    grants = refusals["refused_grants"]
    seen_s: set[tuple] = refusals.setdefault("_seen_secrets", set())
    seen_g: set[tuple] = refusals.setdefault("_seen_grants", set())
    kept: list[str] = []
    for raw_line in str(text or "").splitlines():
        line = safety.strip_control(raw_line)
        # Grant assignments anywhere on the line (bullet/list forms included).
        grant_hit = False
        for m in re.finditer(
                r"(?i)(?:^|[^A-Za-z0-9_-])([A-Za-z_][A-Za-z0-9_-]*)"
                r"[\"']?\s*[:=]\s*([^\s,;]+(?:\s+[^\s,;#]+)?)", line):
            key, val_raw = m.group(1), m.group(2)
            if _is_grant_key(key, val_raw):
                _record_grant(grants, seen_g, source, key, val_raw)
                grant_hit = True
        if grant_hit:
            for sm in re.finditer(
                    r"(?i)\b(api[_-]?key|apikey|secret|token|password|"
                    r"passwd|credential|access[_-]?key|private[_-]?key|"
                    r"auth[_-]?key|client[_-]?secret)\b[\"']?\s*[:=]\s*(\S+)",
                    line):
                val = _strip_value_decoration(sm.group(2))
                if val not in ("", "null", "none", "undefined"):
                    _record_secret(secrets, seen_s, source, sm.group(1))
            if re.search(r"(?i)\b(?:proxy-)?authorization\b\s*[:=]", line):
                _record_secret(secrets, seen_s, source, "authorization",
                               "Authorization header credential refused")
            if _looks_like_secret_value(line):
                _record_secret(secrets, seen_s, source, "text",
                               "secret-looking value refused")
            continue
        # Key/value assignment at line start (or bullet/export form).
        m = re.match(
            r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?(?:export\s+)?"
            r"[\"']?([A-Za-z0-9_.-]+)[\"']?\s*[:=]\s*(.*)$", line)
        if m:
            key, val_raw = m.group(1), m.group(2)
            val = _strip_value_decoration(val_raw)
            if _is_secret_key(key) and val not in ("", "null", "none",
                                                   "undefined"):
                _record_secret(secrets, seen_s, source, key)
                continue
        # Authorization headers anywhere.
        m = re.search(
            r"(?i)\b((?:proxy-)?authorization|cookie|set-cookie)\s*[:=]\s*"
            r"(.+)", line)
        if m:
            val = _strip_value_decoration(m.group(2))
            if val:
                _record_secret(secrets, seen_s, source,
                               m.group(1).lower(), "Authorization header "
                               "credential refused")
                continue
        # Inline credential names anywhere in prose (never echo raw value).
        m = re.search(
            r"(?i)\b(api[_-]?key|apikey|secret|token|password|passwd|"
            r"credential|access[_-]?key|private[_-]?key|auth[_-]?key|"
            r"client[_-]?secret)\b[\"']?\s*[:=]\s*(\S+)", line)
        if m:
            val = _strip_value_decoration(m.group(2))
            if val not in ("", "null", "none", "undefined"):
                _record_secret(secrets, seen_s, source, m.group(1))
                # Keep only text before the secret assignment if any.
                prefix = line[:m.start()].rstrip()
                if prefix and prefix not in ("-", "*", "+"):
                    kept.append(safety.redact(prefix))
                continue
        if _looks_like_secret_value(line):
            _record_secret(secrets, seen_s, source, "text",
                           "secret-looking value refused")
            redacted = safety.redact(line)
            if redacted.strip() and redacted.strip() != "[REDACTED]":
                kept.append(redacted)
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _sanitize_structured_value(value, source: str, path: str, refusals: dict):
    secrets = refusals["refused_secrets"]
    grants = refusals["refused_grants"]
    seen_s: set[tuple] = refusals.setdefault("_seen_secrets", set())
    seen_g: set[tuple] = refusals.setdefault("_seen_grants", set())
    if isinstance(value, dict):
        out: dict = {}
        for key, item in value.items():
            key_s = safety.strip_control(str(key))
            full = f"{path}.{key_s}" if path else key_s
            if _is_grant_key(key_s, item):
                _record_grant(grants, seen_g, source, full, item)
                continue
            if _is_secret_key(key_s):
                if isinstance(item, (dict, list, tuple)):
                    _record_secret(secrets, seen_s, source, full)
                    continue
                if _strip_value_decoration(item) not in ("", "null", "none",
                                                         "undefined"):
                    _record_secret(secrets, seen_s, source, full)
                    continue
                out[key_s] = ""
                continue
            if isinstance(item, (dict, list, tuple)):
                out[key_s] = _sanitize_structured_value(
                    item, source, full, refusals)
            elif _looks_like_secret_value(item):
                _record_secret(secrets, seen_s, source, full)
                out[key_s] = "[REDACTED]"
            else:
                out[key_s] = item
        return out
    if isinstance(value, (list, tuple)):
        out_list = []
        for idx, item in enumerate(value):
            full = f"{path}[{idx}]" if path else f"[{idx}]"
            if isinstance(item, (dict, list, tuple)):
                out_list.append(_sanitize_structured_value(
                    item, source, full, refusals))
            elif _looks_like_secret_value(item):
                _record_secret(secrets, seen_s, source, full)
                out_list.append("[REDACTED]")
            else:
                out_list.append(item)
        return out_list
    if _looks_like_secret_value(value):
        _record_secret(secrets, seen_s, source, path or "value")
        return "[REDACTED]"
    return value


def _toml_key(key: str) -> str:
    text = str(key or "")
    if re.fullmatch(r"[A-Za-z0-9_-]+", text):
        return text
    return json.dumps(text, ensure_ascii=False)


def _extract_mcp_servers(data: object) -> dict:
    servers = _mcp_servers_payload(data)
    if servers:
        return servers
    if isinstance(data, dict):
        # OpenCode / minimal shape: {name: {command|url: ...}}.
        if all(isinstance(v, dict) and ("command" in v or "url" in v
                                        or "serverUrl" in v
                                        or "server_url" in v)
               for v in data.values()) and data:
            return data
    return {}


def _sanitize_mcp_data(data: object, source: str, refusals: dict
                       ) -> tuple[str, list[dict]]:
    unsupported: list[dict] = []
    if not isinstance(data, dict):
        unsupported.append({
            "source": source, "field": "",
            "reason": "MCP definition must be a JSON/TOML object",
        })
        return "", unsupported
    known_top = any(key in _IMPORT_MCP_TOP_KEYS for key in data.keys())
    if known_top:
        for key in data.keys():
            if key not in _IMPORT_MCP_TOP_KEYS:
                unsupported.append({
                    "source": source, "field": str(key),
                    "reason": "unsupported top-level MCP setting",
                })
    servers = _extract_mcp_servers(data)
    if not servers:
        return "", unsupported

    secrets = refusals["refused_secrets"]
    grants = refusals["refused_grants"]
    seen_s: set[tuple] = refusals.setdefault("_seen_secrets", set())
    seen_g: set[tuple] = refusals.setdefault("_seen_grants", set())
    lines = [
        f"# MCP servers imported from {Path(source).name or source} by "
        "`pdc import` (sanitized; credentials/grants refused).",
        "# UNTRUSTED: review every command, then run `pdc trust` (project)",
        "# before Pedacito will execute them. Secret env values are blanked;",
        "# supply them through your shell or `pdc config --keys`.",
        "",
    ]
    written = 0
    seen_names: set[str] = set()
    for raw_name, body in servers.items():
        name = _MCP_NAME_RE.sub("_", str(raw_name).strip()).strip("._-")
        if not name or name in seen_names:
            continue
        if not isinstance(body, dict):
            unsupported.append({
                "source": source, "field": f"mcpServers.{raw_name}",
                "reason": "MCP server entry must be an object",
            })
            continue
        path = f"mcpServers.{raw_name}"
        transport = body.get("transport", body.get("type"))
        if transport is not None:
            if str(transport).strip().lower() not in (
                    _IMPORT_MCP_ALLOWED_TRANSPORTS):
                unsupported.append({
                    "source": source, "field": f"{path}.transport",
                    "reason": f"unsupported MCP transport {transport!r}",
                })
                continue
        spec = _normalise_mcp_body(body)
        if spec is None:
            unsupported.append({
                "source": source, "field": path,
                "reason": "MCP server has no command or url",
            })
            continue
        # Unknown fields are reported and ignored (never crash). Grant keys
        # are handled by the explicit grant refusal below, not as unknown.
        for key in body.keys():
            norm_key = _normalise_key_name(key)
            if key not in _IMPORT_MCP_ALLOWED_FIELDS \
                    and norm_key not in _IMPORT_GRANT_KEYS \
                    and norm_key not in _IMPORT_GRANT_VALUES:
                unsupported.append({
                    "source": source, "field": f"{path}.{key}",
                    "reason": "unsupported MCP server field",
                })
        # Grants inside the server body are refused and dropped.
        for key in list(body.keys()):
            if _is_grant_key(str(key), body.get(key)):
                _record_grant(grants, seen_g, source, f"{path}.{key}",
                              body.get(key))
        # Headers: credentials/values are refused; headers themselves are not
        # written (use env for auth as the MCP transport documents).
        headers = body.get("headers")
        if isinstance(headers, dict):
            for hkey, hval in headers.items():
                if _is_secret_key(hkey) or _looks_like_secret_value(hval):
                    _record_secret(secrets, seen_s, source,
                                   f"{path}.headers.{hkey}",
                                   "credential header refused")
                elif _is_grant_key(str(hkey), hval):
                    _record_grant(grants, seen_g, source,
                                  f"{path}.headers.{hkey}", hval)
        # Command/args/url sanitization.
        command = str(spec["command"] or "")
        if command and _looks_like_secret_value(command):
            _record_secret(secrets, seen_s, source, f"{path}.command")
            command = "[REDACTED]"
        args = []
        for idx, arg in enumerate(spec["args"]):
            arg_s = safety.strip_control(str(arg))
            if _looks_like_secret_value(arg_s):
                _record_secret(secrets, seen_s, source,
                               f"{path}.args[{idx}]")
                args.append("[REDACTED]")
            else:
                args.append(arg_s)
        url = str(spec["url"] or "")
        if url and _looks_like_secret_value(url):
            _record_secret(secrets, seen_s, source, f"{path}.url")
            url = re.sub(r"://[^/\s@]+@", "://", url)
        env_out: dict[str, str] = {}
        secret_env: set[str] = set()
        raw_env = body.get("env", body.get("environment", {}))
        if isinstance(raw_env, dict):
            for ekey, eval_raw in raw_env.items():
                ekey_s = safety.strip_control(str(ekey))
                full = f"{path}.env.{ekey_s}"
                eval_s = str(eval_raw if eval_raw is not None else "")
                if _is_secret_key(ekey_s) or _looks_like_secret_value(eval_s):
                    _record_secret(secrets, seen_s, source, full,
                                   "secret env value refused")
                    env_out[ekey_s] = ""
                    secret_env.add(ekey_s)
                elif _is_grant_key(ekey_s, eval_s):
                    _record_grant(grants, seen_g, source, full, eval_s)
                else:
                    env_out[ekey_s] = safety.strip_control(eval_s)
        else:
            env_out = {}
        # Even if command/url sanitized away entirely, keep the server shape
        # only when a command or url remains meaningful.
        if not url and (not command or command == "[REDACTED]"):
            unsupported.append({
                "source": source, "field": path,
                "reason": "MCP server command/url refused or missing",
            })
            continue
        seen_names.add(name)
        written += 1
        lines.append(f"[mcp_servers.{_toml_key(name)}]")
        if command:
            lines.append(f"command = {_toml_str(command)}")
        if args:
            lines.append("args = [" + ", ".join(
                _toml_str(arg) for arg in args) + "]")
        if url:
            lines.append(f"url = {_toml_str(url)}")
        lines.append("trusted = false")
        lines.append("enabled = true")
        if env_out:
            lines.append("")
            lines.append(f"[mcp_servers.{_toml_key(name)}.env]")
            for ekey, eval_s in env_out.items():
                if ekey in secret_env:
                    lines.append(
                        f"{_toml_key(ekey)} = \"\"  # set {ekey} in your "
                        "environment")
                else:
                    lines.append(
                        f"{_toml_key(ekey)} = {_toml_str(eval_s)}")
        lines.append("")
    if not written:
        return "", unsupported
    return "\n".join(lines).rstrip() + "\n", unsupported


def _parse_mcp_content(content: object, data: object) -> tuple[object, str]:
    if isinstance(data, (dict, list)):
        return data, ""
    text = str(content or "")
    suffix = ""
    if isinstance(content, str):
        stripped = text.lstrip()
        if stripped.startswith("{") or stripped.startswith("["):
            suffix = "json"
        elif "=" in text and "[" in text:
            suffix = "toml"
    if suffix == "toml":
        try:
            return tomllib.loads(text), ""
        except (tomllib.TOMLDecodeError, ValueError) as exc:
            return None, f"invalid TOML: {exc}"
    try:
        return json.loads(text), ""
    except (ValueError, TypeError):
        pass
    try:
        return tomllib.loads(text), ""
    except (tomllib.TOMLDecodeError, ValueError) as exc:
        return None, f"invalid JSON/TOML: {exc}"


def _normalise_explicit_kind(kind: str) -> str | None:
    text = str(kind or "auto").strip().lower()
    if not text or text == "auto":
        return None
    aliases = {
        "agents": "instruction", "agents.md": "instruction",
        "claude": "instruction", "claude.md": "instruction",
        "instruction": "instruction", "instructions": "instruction",
        "skill": "skill", "skills": "skill",
        "prompt": "command", "prompts": "command",
        "command": "command", "commands": "command",
        "mcp": "mcp", "mcp_config": "mcp", "mcp.json": "mcp",
        "rule": "rule", "rules": "rule",
        "hook": "hook", "hooks": "hook",
        "cursor": "rule",
    }
    return aliases.get(text, text if text in (
        "instruction", "skill", "command", "mcp", "rule", "hook",
        "settings") else None)


def _infer_import_kind(source_name: str, content: object, data: object,
                       explicit: str | None) -> str:
    if explicit:
        return explicit
    text = str(source_name or "").replace("\\", "/")
    low = text.lower()
    base = Path(text).name.lower()
    suffix = Path(text).suffix.lower()
    if base in ("agents.md", "claude.md", "gemini.md", "pedacito.md",
                ".cursorrules") or base.endswith("instructions.md"):
        return "instruction"
    if base == "skill.md":
        return "skill"
    if base in ("mcp.json", ".mcp.json", "claude_desktop_config.json",
                "opencode.json", "mcp_servers.toml", "mcp-servers.toml",
                "mcp.toml") or ("mcp" in base and suffix in (".json", ".toml")):
        return "mcp"
    if suffix == ".mdc" or "/rules/" in f"/{low}" or low.startswith("rules/"):
        return "rule"
    if ("/commands/" in f"/{low}" or "/prompts/" in f"/{low}"
            or low.startswith(("commands/", "prompts/"))
            or "prompt" in low):
        return "command"
    if suffix in (".json", ".toml"):
        parsed = data
        if parsed is None:
            parsed, _why = _parse_mcp_content(content, None)
        if isinstance(parsed, dict):
            if _extract_mcp_servers(parsed):
                return "mcp"
        return "settings"
    if isinstance(data, dict):
        if _extract_mcp_servers(data):
            return "mcp"
        return "settings"
    if suffix == ".md":
        if source_name == "<text>":
            return "instruction"
        if "skill" in low:
            return "skill"
        return "command"
    return "instruction" if isinstance(content, str) else "settings"


def _target_for_kind(kind: str, source_name: str) -> str:
    text = str(source_name or "").replace("\\", "/")
    base = Path(text).name
    suffix = Path(base).suffix.lower()
    stem = Path(base).stem
    if kind == "instruction":
        return ".pedacito/instructions.md"
    if kind == "skill":
        if base.lower() == "skill.md":
            parent = Path(text).parent.name
            slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", parent or "skill").strip("-")
            return f".pedacito/skills/{slug or 'skill'}/SKILL.md"
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", stem or "skill").strip("-")
        return f".pedacito/skills/{slug or 'skill'}/SKILL.md"
    if kind in ("command", "prompt"):
        fname = base if suffix == ".md" else f"{stem}.md"
        fname = re.sub(r"[^A-Za-z0-9_.-]+", "-", fname).strip("-") or "prompt.md"
        return f".pedacito/commands/{fname}"
    if kind == "rule":
        return f".pedacito/rules/{stem or 'rule'}.md"
    if kind == "mcp":
        return _MCP_TARGET
    if kind == "hook":
        return ".pedacito/imported_hooks.toml.example"
    return ""


def _allowed_new_target(target: str, prefix: str) -> bool:
    rel = str(target or "").replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if prefix:
        pre = prefix.rstrip("/") + "/"
        if rel.startswith(pre):
            rel = rel[len(pre):]
        else:
            return False
    return _allowed_import_target(rel)


def _new_target_issue(root_p: Path, target: str, prefix: str) -> str:
    if _CONTROL_RE.search(target):
        return "target path contains control characters"
    rel = Path(target).as_posix()
    if not _allowed_new_target(rel, prefix):
        return "target path is outside the allowed Pedacito import targets"
    path, error = _safe(root_p, rel)
    if error or path is None:
        return error or "target path is blocked"
    if security.is_sensitive_path(path):
        return "target path is sensitive"
    protected = safety.is_protected(rel)
    body = rel
    if prefix and rel.startswith(prefix.rstrip("/") + "/"):
        body = rel[len(prefix.rstrip("/")) + 1:]
    if protected and not _allowed_import_target(body):
        return protected
    allowed, reason = security.check_sensitive_write(root_p, rel,
                                                     action="import")
    if not allowed:
        return reason
    cursor = root_p
    for part in Path(rel).parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return "target path traverses a symlink"
    return ""


def _target_prefix(root_p: Path, target_root) -> tuple[str, str]:
    if target_root is None or str(target_root).strip() == "":
        return "", ""
    raw = str(target_root).strip()
    cand = Path(raw).expanduser()
    try:
        if cand.is_absolute():
            resolved = cand.resolve()
        else:
            resolved = security.resolve_safe_path(root_p, raw)
        resolved.relative_to(root_p)
    except (security.SecurityError, OSError, ValueError) as exc:
        return "", f"target_root escapes the project root: {target_root} ({exc})"
    rel = resolved.relative_to(root_p).as_posix()
    if rel == ".":
        return "", ""
    return rel.rstrip("/") + "/", ""


def _path_source_label(root_p: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root_p).as_posix()
    except (OSError, ValueError):
        return str(path)


def _collect_preview_sources(root_p: Path, inp, kind: str
                             ) -> tuple[list[dict], list[dict]]:
    """Return (source entries, blocked source items)."""
    entries: list[dict] = []
    blocked: list[dict] = []
    explicit = _normalise_explicit_kind(kind)

    def add_content(source: str, content: object, data: object = None,
                    suffix: str = "") -> None:
        entries.append({
            "source": source,
            "content": content,
            "data": data,
            "suffix": suffix,
        })

    if isinstance(inp, dict):
        keys = [str(k) for k in inp.keys()]
        is_file_map = bool(keys) and all(
            "." in k or "/" in k or "\\" in k for k in keys) and not any(
            k in _IMPORT_MCP_TOP_KEYS or k in _IMPORT_SETTINGS_KEYS
            for k in keys)
        if is_file_map:
            for key, val in inp.items():
                name = str(key)
                if isinstance(val, (dict, list)):
                    add_content(name, json.dumps(val, ensure_ascii=False,
                                                 indent=2), val,
                                Path(name).suffix.lower())
                else:
                    add_content(name, str(val if val is not None else ""),
                                None, Path(name).suffix.lower())
        else:
            add_content("<mapping>", json.dumps(inp, ensure_ascii=False,
                                                indent=2), inp, ".json")
        return entries, blocked

    if isinstance(inp, (str, Path)):
        raw = str(inp)
        known_source = raw in IMPORTER_SOURCES and not Path(raw).exists()
        if known_source:
            project = root_p
            rows, refused_sources = _map_source(project, raw)
            for rel, target, item_kind in rows:
                try:
                    source_path, why = _safe(project, rel)
                    if why or source_path is None or not source_path.is_file():
                        blocked.append({
                            "source": rel, "kind": item_kind,
                            "target": target, "status": "refused",
                            "conflicts": [],
                            "warnings": [why or "source file is missing"],
                            "refused": True,
                        })
                        continue
                    if source_path.stat().st_size > _IMPORT_MAX_FILE_BYTES:
                        blocked.append({
                            "source": rel, "kind": item_kind,
                            "target": target, "status": "refused",
                            "conflicts": [],
                            "warnings": ["source file is too large"],
                            "refused": True,
                        })
                        continue
                    content = fileio.read_text(source_path, errors="replace")
                    entries.append({
                        "source": rel, "content": content, "data": None,
                        "suffix": source_path.suffix.lower(),
                        "forced_kind": item_kind,
                        "forced_target_override": target,
                    })
                except (OSError, ValueError, security.SecurityError) as exc:
                    blocked.append({
                        "source": rel, "kind": item_kind, "target": target,
                        "status": "refused", "conflicts": [],
                        "warnings": [f"could not read source: {exc}"],
                        "refused": True,
                    })
            for rel, why in refused_sources:
                blocked.append({
                    "source": rel, "kind": "instruction", "target": "",
                    "status": "refused", "conflicts": [],
                    "warnings": [why], "refused": True,
                })
            return entries, blocked

        path = Path(raw).expanduser()
        if not path.is_absolute():
            rooted = root_p / raw
            if rooted.exists() or not path.exists():
                path = rooted
        if not path.exists():
            # Supplied raw text vs. a mistyped path.
            path_like = (("/" in raw or "\\" in raw or raw.startswith("."))
                         and "\n" not in raw) or (
                Path(raw).suffix.lower() in (".md", ".json", ".toml", ".mdc"))
            if path_like and "\n" not in raw and "=" not in raw \
                    and " " not in raw.strip():
                blocked.append({
                    "source": raw, "kind": explicit or "auto",
                    "target": "", "status": "refused", "conflicts": [],
                    "warnings": [f"source path does not exist: {raw}"],
                    "refused": True,
                })
            else:
                add_content("<text>", raw, None,
                            ".md" if not raw.lstrip().startswith(("{", "["))
                            else ".json")
            return entries, blocked
        try:
            resolved_path = path.resolve()
        except OSError as exc:
            blocked.append({
                "source": raw, "kind": explicit or "auto", "target": "",
                "status": "refused", "conflicts": [],
                "warnings": [str(exc)], "refused": True,
            })
            return entries, blocked
        if security.is_sensitive_path(resolved_path):
            blocked.append({
                "source": _path_source_label(root_p, resolved_path),
                "kind": explicit or "auto", "target": "",
                "status": "refused", "conflicts": [],
                "warnings": ["sensitive source is not imported"],
                "refused": True,
            })
            return entries, blocked
        if resolved_path.is_file():
            try:
                if resolved_path.stat().st_size > _IMPORT_MAX_FILE_BYTES:
                    blocked.append({
                        "source": _path_source_label(root_p, resolved_path),
                        "kind": explicit or "auto", "target": "",
                        "status": "refused", "conflicts": [],
                        "warnings": ["source file is too large"],
                        "refused": True,
                    })
                    return entries, blocked
                content = fileio.read_text(resolved_path, errors="replace")
            except (OSError, ValueError) as exc:
                blocked.append({
                    "source": _path_source_label(root_p, resolved_path),
                    "kind": explicit or "auto", "target": "",
                    "status": "refused", "conflicts": [],
                    "warnings": [f"could not read source: {exc}"],
                    "refused": True,
                })
                return entries, blocked
            add_content(_path_source_label(root_p, resolved_path), content,
                        None, resolved_path.suffix.lower())
            return entries, blocked
        if resolved_path.is_dir():
            count = 0
            try:
                walk = sorted(resolved_path.rglob("*"),
                              key=lambda p: p.as_posix())
            except OSError as exc:
                blocked.append({
                    "source": _path_source_label(root_p, resolved_path),
                    "kind": explicit or "auto", "target": "",
                    "status": "refused", "conflicts": [],
                    "warnings": [str(exc)], "refused": True,
                })
                return entries, blocked
            for child in walk:
                if count >= _IMPORT_MAX_WALK_FILES:
                    break
                try:
                    if not child.is_file() or child.is_symlink():
                        continue
                    parts_low = {p.lower() for p in child.relative_to(
                        resolved_path).parts}
                    if parts_low & {".git", "__pycache__", "node_modules",
                                    ".venv", "venv"}:
                        continue
                    if security.is_sensitive_path(child):
                        continue
                    if child.stat().st_size > _IMPORT_MAX_FILE_BYTES:
                        continue
                    rel = child.relative_to(resolved_path).as_posix()
                    base = child.name.lower()
                    suffix = child.suffix.lower()
                    if suffix not in (".md", ".json", ".toml", ".mdc",
                                      ".txt", ".yaml", ".yml") and base not in (
                            ".cursorrules", ".mcp.json"):
                        continue
                    content = fileio.read_text(child, errors="replace")
                    add_content(rel, content, None, suffix)
                    count += 1
                except (OSError, ValueError, security.SecurityError):
                    continue
            return entries, blocked
        blocked.append({
            "source": _path_source_label(root_p, resolved_path),
            "kind": explicit or "auto", "target": "",
            "status": "refused", "conflicts": [],
            "warnings": ["source is not a regular file or directory"],
            "refused": True,
        })
        return entries, blocked

    blocked.append({
        "source": repr(inp), "kind": explicit or "auto", "target": "",
        "status": "unsupported", "conflicts": [],
        "warnings": ["unsupported import input type"],
        "unsupported": True,
    })
    return entries, blocked


def preview_import(root, paths_or_text_or_source, *, kind: str = "auto",
                   target_root=None) -> dict:
    """Dry-run preview of importing instructions, skills, prompts and MCP.

    Parses ``AGENTS.md``/``CLAUDE.md``/``SKILL.md``/custom prompts/MCP
    definitions (JSON/TOML/mapping/path) and reports ``new``, ``conflict``,
    ``unsupported`` or ``refused`` items with explicit conflict/unsupported
    warnings. Secret-looking keys/values and execution/permission grants are
    refused with masked previews only (raw secrets never appear) and stripped
    from sanitized content. Never writes anything.
    """
    try:
        root_p = Path(root).expanduser().resolve()
    except (OSError, ValueError) as exc:
        return {"ok": False, "dry_run": True, "items": [], "conflicts": [],
                "unsupported": [], "refused": [], "refused_secrets": [],
                "refused_grants": [], "summary": {}, "error": str(exc)}
    if not root_p.is_dir():
        return {"ok": False, "dry_run": True, "items": [], "conflicts": [],
                "unsupported": [], "refused": [], "refused_secrets": [],
                "refused_grants": [], "summary": {},
                "error": f"project root is not a directory: {root}"}

    prefix, prefix_err = _target_prefix(root_p, target_root)
    if prefix_err:
        item = {
            "source": str(target_root), "kind": _normalise_explicit_kind(
                kind) or "auto", "target": "", "status": "refused",
            "conflicts": [], "warnings": [prefix_err], "refused": True,
        }
        return {
            "ok": False, "dry_run": True, "items": [item],
            "conflicts": [], "unsupported": [], "refused": [item],
            "refused_secrets": [], "refused_grants": [],
            "summary": {"total": 1, "new": 0, "conflict": 0,
                        "unsupported": 0, "refused": 1,
                        "refused_secrets": 0, "refused_grants": 0},
            "error": prefix_err,
        }

    entries, blocked_items = _collect_preview_sources(
        root_p, paths_or_text_or_source, kind)
    explicit_kind = _normalise_explicit_kind(kind)
    items: list[dict] = list(blocked_items)
    global_secrets: list[dict] = []
    global_grants: list[dict] = []
    seen_global_secrets: set[tuple] = set()
    seen_global_grants: set[tuple] = set()
    unsupported_records: list[dict] = []
    target_contents: dict[str, str] = {}

    for entry in entries:
        source_name = str(entry["source"])
        content = entry.get("content")
        data = entry.get("data")
        suffix = str(entry.get("suffix") or "")
        forced_kind = entry.get("forced_kind")
        refusals = {
            "refused_secrets": [], "refused_grants": [],
            "_seen_secrets": set(), "_seen_grants": set(),
        }
        kind_value = forced_kind or _infer_import_kind(
            source_name, content, data, explicit_kind)
        target = entry.get("forced_target_override") or _target_for_kind(
            kind_value, source_name)
        if prefix and target:
            target = prefix + target.lstrip("/")
        warnings: list[str] = []
        conflicts: list[str] = []
        item_unsupported: list[dict] = []
        sanitized_content = ""
        raw_data = data
        if kind_value == "mcp":
            parsed, parse_err = _parse_mcp_content(content, raw_data)
            if parse_err:
                item_unsupported.append({
                    "source": source_name, "field": "",
                    "reason": f"MCP definition could not be parsed: {parse_err}",
                })
                warnings.append(f"unsupported MCP definition: {parse_err}")
            else:
                sanitized_content, item_unsupported = _sanitize_mcp_data(
                    parsed, source_name, refusals)
                if not sanitized_content:
                    warnings.append("no importable MCP servers after "
                                    "sanitization")
        elif kind_value == "settings":
            parsed = raw_data
            if parsed is None:
                parsed, why = _parse_mcp_content(content, None)
                if why:
                    parsed = str(content or "")
            _sanitize_structured_value(parsed, source_name, "", refusals)
            has_refusal = bool(refusals["refused_secrets"]
                               or refusals["refused_grants"])
            if has_refusal:
                warnings.append("settings/grants refused and stripped; "
                                "only instructions, skills, prompts, rules "
                                "and MCP definitions are imported")
            else:
                item_unsupported.append({
                    "source": source_name, "field": "",
                    "reason": "unsupported settings/config import shape",
                })
            sanitized_content = ""
            warnings.append("settings import is not written")
        else:
            text = str(content if content is not None else "")
            if kind_value == "rule" and suffix == ".mdc":
                text = _cursor_rule(text)
            if kind_value == "hook":
                sanitized_text = _sanitize_text_content(
                    text, source_name, refusals)
                try:
                    sanitized_content = _hook_proposal(
                        sanitized_text) if sanitized_text.strip() else ""
                except (ValueError, TypeError):
                    sanitized_content = sanitized_text
            else:
                sanitized_content = _sanitize_text_content(
                    text, source_name, refusals)
            if kind_value == "command":
                sanitized_content = safety.scrub(
                    sanitized_content, redact_paths=False)
            sanitized_content = safety.strip_control(sanitized_content)
            if not sanitized_content:
                warnings.append("source contained no safe importable content")

        for record in refusals["refused_secrets"]:
            _refusal_record(global_secrets, seen_global_secrets, record)
        for record in refusals["refused_grants"]:
            _refusal_record(global_grants, seen_global_grants, record)
        for rec in item_unsupported:
            if rec not in unsupported_records:
                unsupported_records.append(rec)
            warnings.append(
                f"{rec.get('field') or rec.get('source')}: "
                f"{rec.get('reason')}")

        has_refusal = bool(refusals["refused_secrets"]
                           or refusals["refused_grants"])
        status = "new"
        target_issue = ""
        if target:
            target_issue = _new_target_issue(root_p, target, prefix)
        if target_issue:
            status = "refused"
            warnings.append(target_issue)
            conflicts.append(target_issue)
        elif kind_value == "settings":
            status = "refused" if has_refusal else "unsupported"
            if status == "unsupported" and not item_unsupported:
                item_unsupported.append({
                    "source": source_name, "field": "",
                    "reason": "unsupported import kind",
                })
                unsupported_records.append(item_unsupported[-1])
        elif item_unsupported and kind_value == "mcp" \
                and not sanitized_content:
            status = "unsupported"
        elif has_refusal and not sanitized_content:
            status = "refused"
        elif not sanitized_content:
            status = "unsupported" if item_unsupported else "refused"
            if status == "unsupported" and not item_unsupported:
                item_unsupported.append({
                    "source": source_name, "field": "",
                    "reason": "no supported importable content",
                })
                unsupported_records.append(item_unsupported[-1])
        else:
            # Existing target differing content -> conflict; identical is a
            # no-op marked new with unchanged=True.
            existing_text = None
            if target:
                target_path, err = _safe(root_p, target)
                if not err and target_path is not None \
                        and target_path.is_file():
                    try:
                        existing_text = fileio.read_text(
                            target_path, errors="replace")
                    except (OSError, ValueError):
                        existing_text = None
            if existing_text is not None:
                if existing_text != sanitized_content:
                    status = "conflict"
                    conflicts.append(
                        "target exists with differing content")
                else:
                    status = "new"
            key = target.casefold() if target else ""
            if key and key in target_contents \
                    and target_contents[key] != sanitized_content:
                status = "conflict"
                conflicts.append(
                    "multiple sources target the same path with differing "
                    "content")
            if key:
                target_contents[key] = sanitized_content

        item = {
            "source": source_name,
            "kind": kind_value,
            "target": target,
            "status": status,
            "conflicts": conflicts,
            "warnings": warnings,
            "refused_secrets": list(refusals["refused_secrets"]),
            "refused_grants": list(refusals["refused_grants"]),
            "unsupported": list(item_unsupported),
            "content": sanitized_content if status in ("new", "conflict")
            else "",
        }
        if status == "new" and target:
            target_path, err = _safe(root_p, target)
            if not err and target_path is not None and target_path.is_file():
                item["unchanged"] = True
        items.append(item)
        if item_unsupported and status == "unsupported":
            unsupported_records.append({
                "source": source_name, "field": "",
                "reason": "unsupported import item",
            })

    conflicts_top = [it for it in items if it.get("status") == "conflict"]
    refused_top = [it for it in items if it.get("status") == "refused"]
    unsupported_top = list(unsupported_records)
    for it in items:
        if it.get("status") == "unsupported":
            if not any(r.get("source") == it.get("source")
                       and r.get("field") == "" for r in unsupported_top):
                unsupported_top.append({
                    "source": it.get("source"),
                    "field": "",
                    "reason": "unsupported import item",
                    "target": it.get("target", ""),
                })
    summary = {
        "total": len(items),
        "new": sum(1 for it in items if it.get("status") == "new"),
        "conflict": sum(1 for it in items if it.get("status") == "conflict"),
        "unsupported": sum(
            1 for it in items if it.get("status") == "unsupported"),
        "refused": sum(1 for it in items if it.get("status") == "refused"),
        "conflicts": len(conflicts_top),
        "unsupported_settings": len(unsupported_top),
        "refused_secrets": len(global_secrets),
        "refused_grants": len(global_grants),
    }
    return {
        "ok": True,
        "dry_run": True,
        "items": items,
        "conflicts": conflicts_top,
        "unsupported": unsupported_top,
        "refused": refused_top,
        "refused_secrets": global_secrets,
        "refused_grants": global_grants,
        "summary": summary,
    }


def _new_rollback_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    suffix = os.urandom(3).hex()
    return f"{stamp}-{suffix}"


def _snapshot_base(root_p: Path) -> Path:
    try:
        base = security.resolve_safe_path(
            root_p, IMPORT_BACKUP_DIR.as_posix())
    except (security.SecurityError, OSError, ValueError) as exc:
        raise ValueError(f"import backup directory is unsafe: {exc}") from exc
    return base


def _create_import_snapshot(root_p: Path, plans: list[dict]) -> tuple[str, Path]:
    rollback_id = _new_rollback_id()
    base = _snapshot_base(root_p)
    snapshot_dir = security.resolve_safe_path(
        root_p, (IMPORT_BACKUP_DIR / rollback_id).as_posix())
    try:
        snapshot_dir.relative_to(base)
    except ValueError as exc:
        raise ValueError("rollback snapshot escaped the backup root") from exc
    snapshot_dir.mkdir(parents=True, exist_ok=False)
    entries: list[dict] = []
    for idx, plan in enumerate(plans):
        rel = str(plan["target"])
        target_path, why = _safe(root_p, rel)
        if why or target_path is None:
            raise ValueError(f"unsafe target during snapshot: {why}")
        prior_exists = target_path.is_file()
        prior_blob = ""
        prior_sha = ""
        if prior_exists:
            data = target_path.read_bytes()
            prior_sha = hashlib.sha1(data).hexdigest()
            blob_rel = f"blobs/{idx}.bin"
            blob_path = snapshot_dir / "blobs" / f"{idx}.bin"
            fileio.write_bytes(blob_path, data)
            prior_blob = blob_rel
        entries.append({
            "path": rel,
            "action": "modify" if prior_exists else "create",
            "prior_exists": prior_exists,
            "prior_blob": prior_blob,
            "prior_sha1": prior_sha,
        })
    manifest = {
        "version": 1,
        "rollback_id": rollback_id,
        "created_at": _preview_now(),
        "created": [e["path"] for e in entries if not e["prior_exists"]],
        "modified": [
            {"path": e["path"], "blob": e["prior_blob"],
             "prior_sha1": e["prior_sha1"]}
            for e in entries if e["prior_exists"]
        ],
        "files": {
            e["path"]: {
                "action": e["action"],
                "prior_exists": e["prior_exists"],
                "prior_blob": e["prior_blob"],
                "prior_sha1": e["prior_sha1"],
            }
            for e in entries
        },
        "entries": entries,
        "rolled_back": False,
    }
    fileio.write(snapshot_dir / "manifest.json",
                 json.dumps(manifest, ensure_ascii=False, indent=2,
                            sort_keys=True) + "\n")
    return rollback_id, snapshot_dir


def _apply_preview_import(root, preview_or_path, *, kind: str = "auto",
                          on_conflict: str = "skip", overwrite: bool = False
                          ) -> dict:
    project = Path(root).expanduser().resolve()
    result: dict = {
        "ok": False,
        "rollback_id": "",
        "applied": [],
        "skipped": [],
        "refused": [],
        "warnings": [],
        "refused_secrets": [],
        "refused_grants": [],
    }
    if not project.is_dir():
        result["error"] = f"project root is not a directory: {root}"
        return result
    if isinstance(preview_or_path, dict) and "items" in preview_or_path:
        preview = preview_or_path
    else:
        preview = preview_import(project, preview_or_path, kind=kind)
    if not preview.get("ok", False) and not preview.get("items"):
        result["error"] = preview.get("error") or "preview failed"
        result["refused_secrets"] = list(
            preview.get("refused_secrets") or [])
        result["refused_grants"] = list(
            preview.get("refused_grants") or [])
        return result
    conflict_policy = str(on_conflict or "skip").strip().lower()
    if overwrite:
        conflict_policy = "overwrite"
    if conflict_policy not in ("skip", "overwrite", "replace", "error"):
        result["warnings"].append(
            f"unsupported on_conflict policy {on_conflict!r}: using skip")
        conflict_policy = "skip"
    if conflict_policy in ("overwrite", "replace"):
        conflict_policy = "overwrite"

    result["refused_secrets"] = list(preview.get("refused_secrets") or [])
    result["refused_grants"] = list(preview.get("refused_grants") or [])
    warnings: list[str] = result["warnings"]
    for warning in preview.get("unsupported") or []:
        msg = warning.get("reason") if isinstance(warning, dict) else warning
        if msg and msg not in warnings:
            warnings.append(str(msg))
    # Resolve target_root prefix from preview items if any (targets are
    # absolute-relative to project; allowed new target validation handles the
    # normal .pedacito path, and we accept any already-validated .pedacito
    # path nested inside root).
    plans: list[dict] = []
    planned_targets: dict[str, str] = {}
    skipped: list[str] = result["skipped"]
    refused: list[str] = result["refused"]
    for item in preview.get("items") or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "")
        source = str(item.get("source") or "")
        target = str(item.get("target") or "").replace("\\", "/")
        has_refusals = bool(item.get("refused_secrets")
                            or item.get("refused_grants"))
        if status in ("refused", "unsupported"):
            if target:
                refused.append(target)
            elif source:
                refused.append(source)
            continue
        if has_refusals and source:
            if source not in refused:
                refused.append(source)
        if status not in ("new", "conflict"):
            skipped.append(target or source)
            continue
        if status == "conflict" and conflict_policy != "overwrite":
            skipped.append(target or source)
            if conflict_policy == "error":
                warnings.append(f"{target or source}: conflict refused")
            continue
        if not target:
            skipped.append(source)
            continue
        if target in planned_targets:
            skipped.append(target)
            if planned_targets[target] != str(item.get("content") or ""):
                warnings.append(
                    f"{target}: conflicting sources in preview skipped")
            continue
        target_path, target_err = _safe(project, target)
        issue = _new_target_issue(project, target, "")
        if target_err or target_path is None or issue:
            refused.append(target)
            warnings.append(
                f"{target}: {target_err or issue or 'unsafe target'}")
            continue
        allowed, reason = security.check_sensitive_write(
            project, target, action="import")
        if not allowed:
            refused.append(target)
            warnings.append(f"{target}: {reason}")
            continue
        content = item.get("content")
        if content is None:
            # Fall back to the sanitized content carried by the preview; a
            # tampered preview without content is refused, never guessed.
            refused.append(target)
            warnings.append(
                f"{target}: preview has no sanitized content to apply")
            continue
        extra_refusals = {
            "refused_secrets": [], "refused_grants": [],
            "_seen_secrets": set(), "_seen_grants": set(),
        }
        clean = _sanitize_text_content(str(content), source, extra_refusals)
        clean = safety.strip_control(clean)
        for rec in extra_refusals["refused_secrets"]:
            if rec not in result["refused_secrets"]:
                result["refused_secrets"].append(rec)
        for rec in extra_refusals["refused_grants"]:
            if rec not in result["refused_grants"]:
                result["refused_grants"].append(rec)
        if not clean:
            refused.append(target)
            warnings.append(f"{target}: sanitized content is empty")
            continue
        exists = target_path.is_file()
        if exists:
            try:
                existing_text = fileio.read_text(target_path, errors="replace")
            except (OSError, ValueError):
                existing_text = None
            if existing_text == clean:
                skipped.append(target)
                continue
            if status == "new" or not exists:
                # Target appeared after preview.
                status = "conflict"
            if status == "conflict" and conflict_policy != "overwrite":
                skipped.append(target)
                if conflict_policy == "error":
                    warnings.append(f"{target}: conflict refused")
                continue
        planned_targets[target] = clean
        plans.append({
            "source": source, "target": target, "content": clean,
            "status": status,
        })

    if not plans:
        result["ok"] = True
        return result

    try:
        rollback_id, _snapshot_dir = _create_import_snapshot(project, plans)
    except (OSError, ValueError, security.SecurityError) as exc:
        result["ok"] = False
        result["error"] = f"could not create rollback snapshot: {exc}"
        return result
    result["rollback_id"] = rollback_id
    applied = result["applied"]
    ok = True
    for plan in plans:
        target = str(plan["target"])
        try:
            target_path, why = _safe(project, target)
            if why or target_path is None:
                raise ValueError(why or "unsafe target")
            issue = _new_target_issue(project, target, "")
            if issue:
                raise ValueError(issue)
            allowed, reason = security.check_sensitive_write(
                project, target, action="import")
            if not allowed:
                raise ValueError(reason)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            fileio.write(target_path, str(plan["content"]))
            applied.append(target)
        except (OSError, ValueError, security.SecurityError) as exc:
            ok = False
            warnings.append(f"{target}: write refused: {exc}")
            if target not in refused:
                refused.append(target)
    result["ok"] = ok
    return result


def rollback_import(root, rollback_id=None) -> dict:
    """Restore the offline snapshot created by ``apply_import``.

    Defaults to the latest snapshot. Paths inside the manifest are validated
    to stay inside the project root under ``.pedacito/``; unsafe entries are
    refused. Calling rollback again on an already rolled-back snapshot is a
    clean idempotent no-op (``already_rolled_back=True``).
    """
    base_result: dict = {
        "ok": False, "rollback_id": "", "restored": [], "removed": [],
    }
    try:
        project = Path(root).expanduser().resolve()
    except (OSError, ValueError) as exc:
        base_result["error"] = str(exc)
        return base_result
    if not project.is_dir():
        base_result["error"] = f"project root is not a directory: {root}"
        return base_result
    try:
        base = _snapshot_base(project)
    except (OSError, ValueError) as exc:
        base_result["error"] = str(exc)
        return base_result
    if rollback_id is None or str(rollback_id).strip() in ("", "latest"):
        candidates: list[Path] = []
        if base.is_dir():
            try:
                candidates = sorted(
                    [p for p in base.iterdir()
                     if p.is_dir() and not p.is_symlink()],
                    key=lambda p: p.name, reverse=True)
            except OSError:
                candidates = []
        if not candidates:
            base_result["error"] = "no import backups found"
            return base_result
        snapshot_dir = candidates[0]
        rid = snapshot_dir.name
    else:
        rid = str(rollback_id).strip()
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", rid)
                or ".." in rid):
            base_result["error"] = f"invalid rollback id: {rollback_id}"
            return base_result
        try:
            snapshot_dir = security.resolve_safe_path(
                project, (IMPORT_BACKUP_DIR / rid).as_posix())
            snapshot_dir.relative_to(base)
        except (security.SecurityError, OSError, ValueError) as exc:
            base_result["error"] = f"unsafe rollback id: {exc}"
            return base_result
        if not snapshot_dir.is_dir():
            base_result["error"] = f"unknown rollback snapshot: {rid}"
            return base_result
    manifest_path = snapshot_dir / "manifest.json"
    try:
        if not manifest_path.is_file() \
                or manifest_path.stat().st_size > 2_000_000:
            raise ValueError("manifest is missing or too large")
        manifest = json.loads(fileio.read_text(manifest_path,
                                               errors="replace"))
        if not isinstance(manifest, dict):
            raise ValueError("manifest is not an object")
    except (OSError, ValueError, TypeError) as exc:
        base_result["rollback_id"] = rid
        base_result["error"] = f"could not read rollback manifest: {exc}"
        return base_result
    if manifest.get("rolled_back"):
        return {
            "ok": True, "rollback_id": rid, "restored": [], "removed": [],
            "already_rolled_back": True,
        }
    entries = manifest.get("entries")
    if not isinstance(entries, list):
        base_result["rollback_id"] = rid
        base_result["error"] = "manifest has no entries list"
        return base_result
    restored: list[str] = []
    removed: list[str] = []
    warnings: list[str] = []
    refused_entries: list[str] = []
    errors = False
    root_resolved = project.resolve()
    for entry in entries:
        if not isinstance(entry, dict):
            refused_entries.append("<invalid>")
            continue
        raw_rel = str(entry.get("path") or "").replace("\\", "/")
        if (not raw_rel or raw_rel.startswith(("/", "~"))
                or ".." in raw_rel.split("/")
                or _CONTROL_RE.search(raw_rel)):
            refused_entries.append(raw_rel or "<empty>")
            warnings.append(f"unsafe rollback path refused: {raw_rel}")
            continue
        try:
            target = security.resolve_safe_path(project, raw_rel)
            target.relative_to(root_resolved)
        except (security.SecurityError, OSError, ValueError) as exc:
            refused_entries.append(raw_rel)
            warnings.append(f"unsafe rollback path refused: {raw_rel} ({exc})")
            continue
        if security.is_sensitive_path(target):
            refused_entries.append(raw_rel)
            warnings.append(f"sensitive rollback path refused: {raw_rel}")
            continue
        rel_norm = raw_rel
        while rel_norm.startswith("./"):
            rel_norm = rel_norm[2:]
        if ".pedacito/" not in f"/{rel_norm}":
            refused_entries.append(raw_rel)
            warnings.append(
                f"rollback path outside .pedacito refused: {raw_rel}")
            continue
        prior_exists = bool(entry.get("prior_exists"))
        action = str(entry.get("action") or
                     ("modify" if prior_exists else "create"))
        if action == "create" or not prior_exists:
            try:
                if target.is_file() or target.is_symlink():
                    target.unlink()
                    removed.append(raw_rel)
            except OSError as exc:
                errors = True
                warnings.append(f"{raw_rel}: remove failed: {exc}")
            continue
        blob_rel = str(entry.get("prior_blob") or "")
        if not blob_rel:
            blob_rel = "blobs/0.bin"
        if blob_rel.startswith(("/", "~")) or ".." in blob_rel.split("/"):
            refused_entries.append(raw_rel)
            warnings.append(f"unsafe rollback blob refused: {raw_rel}")
            continue
        try:
            blob = security.resolve_safe_path(project, (
                IMPORT_BACKUP_DIR / rid / blob_rel).as_posix())
            blob.relative_to(snapshot_dir)
            if not blob.is_file():
                raise ValueError("backup blob missing")
            data = blob.read_bytes()
            target.parent.mkdir(parents=True, exist_ok=True)
            fileio.write_bytes(target, data)
            restored.append(raw_rel)
        except (security.SecurityError, OSError, ValueError) as exc:
            errors = True
            warnings.append(f"{raw_rel}: restore failed: {exc}")
    if not errors and not refused_entries:
        manifest["rolled_back"] = True
        manifest["rolled_back_at"] = _preview_now()
        try:
            fileio.write(manifest_path, json.dumps(
                manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        except (OSError, ValueError):
            warnings.append("could not mark manifest rolled_back")
    result = {
        "ok": bool(not errors and not refused_entries),
        "rollback_id": rid,
        "restored": restored,
        "removed": removed,
        "warnings": warnings,
    }
    if refused_entries:
        result["refused"] = refused_entries
    return result


__all__ = [
    "IMPORTER_SOURCES",
    "ImportItem",
    "ImportPlan",
    "plan_import",
    "apply_import",
    "plan_to_dict",
    "preview_import",
    "rollback_import",
]
