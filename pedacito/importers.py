"""Read-only plans and safe, opt-in imports from coding-agent conventions."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import asdict, dataclass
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


def plan_import(root: Path, source: str) -> ImportPlan:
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


def apply_import(root: Path, plan: ImportPlan, *, overwrite: bool = False) -> dict:
    """Write safe plan items; existing files are preserved unless opted in."""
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
            continue
        if item.action == "conflict":
            result["blocked"].append(item.target_path)
            result["warnings"].extend(item.warnings)
            continue
        if item.action not in ("create", "skip_exists"):
            result["blocked"].append(item.target_path)
            result["warnings"].append(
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
