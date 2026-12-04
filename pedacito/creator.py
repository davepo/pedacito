"""Chat-driven Creator Mode (`pdc create-skill`, `/create-skill`).

Creator Mode turns a structured specification into a validated, inert package:
it never imports or executes generated code, and it never widens a workspace's
permissions. The flow is deliberately narrow:

* validate the artifact kind and name (including Windows device-name and
  trailing dot/space tricks);
* resolve the destination through `security.resolve_safe_path` inside either
  ``<root>/.pedacito/packages/<name>`` or the user package store;
* write ``pedacito-package.toml`` plus the artifact atomically via
  `fileio.write_bytes`;
* immediately run `packages.audit_package` and
  `packages.eval_package(offline=True)`;
* reload prompt-only skills/commands when the offline verdict is clean.

Hooks and codemods are execution-oriented: they always set
``requires_trust=True``, are never auto-trusted, never auto-executed, and are
never reloaded. A human must run ``pdc trust --package <name>`` first.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

from . import fileio, packages, pkg_manifest, safety, security

__all__ = [
    "CREATOR_ARTIFACT_KINDS",
    "CreatedArtifact",
    "CreatorError",
    "creator_persona",
    "scaffold_artifact",
]

CREATOR_ARTIFACT_KINDS = ("skill", "command", "hook", "codemod", "package")

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_EXECUTION_KINDS = frozenset({"hook", "codemod"})
_RISKY_CAPABILITIES = frozenset({
    "write_workspace", "run_commands", "network", "mcp_server", "hooks",
    "codemods",
})
_MAX_DESCRIPTION_CHARS = 400
_MAX_BODY_CHARS = 100_000
_MAX_TRIGGERS = 24


class CreatorError(ValueError):
    """Creator Mode refused a specification or could not write the artifact."""


@dataclass(frozen=True)
class CreatedArtifact:
    kind: str
    name: str
    target_path: Path
    package_dir: Path
    files_written: tuple[str, ...]
    audit_report: dict[str, Any]
    eval_report: dict[str, Any]
    reloaded: bool
    requires_trust: bool
    warnings: tuple[str, ...]


def creator_persona():
    """Return the bundled ``creator`` persona (read-only inspection only)."""
    from . import personas

    return personas.load_persona("creator")


def _validate_name(name: Any) -> str:
    raw = str(name or "")
    if not raw:
        raise CreatorError("artifact name is required")
    if raw != raw.strip():
        raise CreatorError(
            "artifact name may not start or end with whitespace")
    if raw.endswith((".", " ")):
        raise CreatorError("artifact name may not end with a dot or space")
    if ".." in raw:
        raise CreatorError("artifact name may not contain '..'")
    if not _NAME_RE.fullmatch(raw):
        raise CreatorError(
            "invalid artifact name; use 1-64 characters from letters, digits, "
            "'.', '_' or '-', starting with a letter or digit")
    base = raw.split(".", 1)[0].upper()
    if base in _WINDOWS_RESERVED:
        raise CreatorError(
            f"artifact name {raw!r} is a reserved Windows device name")
    return raw


def _validate_kind(kind: Any) -> str:
    clean = str(kind or "").strip().lower()
    if clean not in CREATOR_ARTIFACT_KINDS:
        raise CreatorError(
            "artifact kind must be one of "
            + ", ".join(CREATOR_ARTIFACT_KINDS))
    return clean


def _validate_scope(scope: Any) -> str:
    clean = str(scope or "").strip().lower()
    if clean not in ("project", "user"):
        raise CreatorError("scope must be 'project' or 'user'")
    return clean


def _clean_description(description: Any) -> str:
    for line in str(description or "").splitlines():
        text = " ".join(line.split())
        if text:
            return text[:_MAX_DESCRIPTION_CHARS]
    return ""


def _clean_body(body: Any, description: str) -> str:
    text = str(body or "")
    if len(text) > _MAX_BODY_CHARS:
        raise CreatorError(
            f"artifact body exceeds {_MAX_BODY_CHARS} characters")
    return text if text.strip() else description


def _clean_triggers(triggers: Sequence[str] | str) -> tuple[str, ...]:
    if isinstance(triggers, str):
        values = [triggers]
    else:
        values = list(triggers or ())
    out: list[str] = []
    for value in values:
        for piece in re.split(r"[,\n]", str(value or "")):
            text = " ".join(piece.split())
            if text and text not in out:
                out.append(text)
            if len(out) >= _MAX_TRIGGERS:
                return tuple(out)
    return tuple(out)


def _reject_secret_text(*parts: str) -> None:
    combined = "\n".join(str(part or "") for part in parts)
    if security.scan_text_for_secrets(combined, "<creator-artifact>"):
        raise CreatorError(
            "artifact text contains credential-like material; remove it "
            "before scaffolding")


def _skill_slug(name: str) -> str:
    """A skills.py-compatible name while the package keeps the raw name."""
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")
    if not slug or not slug[0].isalnum():
        slug = "skill-" + slug
    return slug[:41]


def _yaml_string(value: Any) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _skill_markdown(name: str, description: str, body: str,
                    triggers: Sequence[str]) -> str:
    lines = [
        "---",
        f"name: {_yaml_string(_skill_slug(name))}",
        f"description: {_yaml_string(description)}",
    ]
    if triggers:
        # skills._parse_triggers expects bare comma-separated values; a YAML
        # flow list (`["a", "b"]`) would be read as one quoted trigger.
        lines.append("triggers: " + ", ".join(triggers))
    lines.extend(["---", body.rstrip(), ""])
    return "\n".join(lines)


def _command_markdown(description: str, body: str) -> str:
    lines = [
        "---",
        f"description: {_yaml_string(description)}",
        "---",
        body.rstrip(),
        "",
    ]
    return "\n".join(lines)


def _hook_example(name: str, description: str, body: str) -> str:
    return (
        "# Example hook scaffold generated by Creator Mode.\n"
        "# This file is inert: hooks load only after `pdc trust --package "
        f"{name}`\n"
        "# and when allow_package_hooks is enabled.\n"
        "schema_version = 1\n"
        f"name = {_yaml_string(name)}\n"
        f"description = {_yaml_string(description)}\n"
        f"notes = {_yaml_string(body)}\n\n"
        "[hook]\n"
        'event = "pre_tool"\n'
        'command = "echo replace-with-a-reviewed-command"\n'
    )


def _codemod_recipe(name: str, description: str, body: str) -> str:
    recipe_id = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_") or "codemod"
    return (
        "# Declarative codemod scaffold generated by Creator Mode.\n"
        "# It describes the intended transformation but never executes it.\n"
        "schema_version = 1\n"
        f"name = {_yaml_string(name)}\n"
        f"id = {_yaml_string(recipe_id)}\n"
        f"description = {_yaml_string(description)}\n"
        f"specification = {_yaml_string(body)}\n"
    )


def _package_readme(name: str, description: str, body: str) -> str:
    return (
        f"# {name}\n\n"
        f"{description or 'Creator Mode package skeleton.'}\n\n"
        "This is an inert package skeleton. Add reviewed prompt assets under "
        "`skills/` or `commands/`; add hooks/codemods only when you intend to "
        "review and trust them with `pdc trust`.\n\n"
        f"{body.rstrip()}\n"
    )


def _artifact_files(kind: str, name: str, description: str, body: str,
                    triggers: Sequence[str]) -> list[tuple[str, str, bytes]]:
    """``(relative path, TOML asset path, bytes)`` for one artifact package."""
    files: list[tuple[str, str, bytes]] = []
    if kind == "skill":
        rel = f"skills/{name}/SKILL.md"
        files.append((rel, rel, _skill_markdown(
            name, description, body, triggers).encode("utf-8")))
    elif kind == "command":
        rel = f"commands/{name}.md"
        files.append((rel, rel, _command_markdown(
            description, body).encode("utf-8")))
    elif kind == "hook":
        rel = "hooks.toml.example"
        files.append((rel, rel, _hook_example(
            name, description, body).encode("utf-8")))
    elif kind == "codemod":
        rel = f"codemods/{name}.toml"
        files.append((rel, rel, _codemod_recipe(
            name, description, body).encode("utf-8")))
    else:
        rel = "README.md"
        files.append((rel, rel, _package_readme(
            name, description, body).encode("utf-8")))
    return files


def _resolve_packages_root(root: Path, scope: str) -> Path:
    if scope == "project":
        return security.resolve_safe_path(
            root, Path(".pedacito") / "packages")
    return Path(packages._packages_root("user", None)).expanduser().resolve()


def _resolve_target(packages_root: Path, name: str) -> Path:
    """Resolve ``packages_root/name`` even before the store exists.

    `security.resolve_safe_path` requires its root to be an existing
    directory. Walking to the nearest existing ancestor keeps the same
    containment and symlink checks while allowing a first-time dry run that
    creates no directories.
    """
    if packages_root.is_dir():
        return security.resolve_safe_path(packages_root, name)
    anchor = packages_root
    tail: list[str] = []
    while not anchor.exists():
        if anchor.parent == anchor:
            raise CreatorError(f"package store does not exist: {packages_root}")
        tail.append(anchor.name)
        anchor = anchor.parent
    if not anchor.is_dir():
        raise CreatorError(f"package store parent is not a directory: {anchor}")
    relative = Path(*reversed(tail)) / name
    resolved = security.resolve_safe_path(anchor, relative)
    try:
        within_store = resolved.is_relative_to(packages_root.resolve())
    except OSError:
        within_store = False
    if not within_store:
        raise CreatorError("artifact path escapes the package store")
    return resolved


def _reject_link_components(base: Path, parts: Sequence[str]) -> None:
    """Reject an existing symlink/junction in an UNRESOLVED path chain."""
    current = Path(base)
    for part in parts:
        current = current / str(part)
        if current.is_symlink() or security.is_junction_or_reparse(current):
            raise CreatorError(
                "artifact path component is a symlink or reparse point: "
                f"{part}")


def _untrusted_audit_warnings(name: str) -> tuple[str, ...]:
    """The two expected advisory warnings every fresh package carries."""
    return (
        "manifest and assets are not trusted",
        f"Run 'pdc trust --package {name}' to trust it.",
    )


def _redacted_dict(report: Any) -> dict[str, Any]:
    if hasattr(report, "__dataclass_fields__"):
        data = asdict(report)
    elif isinstance(report, dict):
        data = dict(report)
    elif hasattr(report, "__dict__"):
        data = dict(vars(report))
    else:
        data = {"value": report}
    serialized = json.dumps(data, default=str, ensure_ascii=False, sort_keys=True)
    serialized = security.redact_secrets_in_text(safety.redact(serialized))
    return json.loads(serialized)


def _simulated_reports(name: str, kind: str) -> tuple[dict[str, Any], dict[str, Any]]:
    audit = {
        "name": name,
        "version": "0.1.0",
        "capabilities": [],
        "risk_level": "unknown",
        "warnings": ["dry run: audit was not executed"],
        "trusted": False,
        "simulated": True,
    }
    evaluation = {
        "package_name": name,
        "version": "0.1.0",
        "mode": "offline",
        "verdict": "unknown",
        "notes": ["dry run: offline evaluation was not executed"],
        "simulated": True,
        "kind": kind,
    }
    return audit, evaluation


def _register_scaffolded_package(packages_root: Path, package_dir: Path) -> None:
    """Make the package visible to `list_packages`/`reload_packages`.

    The package is recorded as untrusted. Registering it is metadata only: no
    package code is imported and execution remains gated by `pdc trust`.
    """
    manifest = pkg_manifest.load_manifest(package_dir)
    digest = packages._tree_sha256(package_dir)
    lock = packages._read_lock(packages_root)
    lock["packages"][manifest.name] = {
        "version": manifest.version,
        "kind": manifest.kind,
        "path": package_dir.relative_to(packages_root).as_posix(),
        "source": "creator",
        "sha256": digest,
        "trusted": False,
        "capabilities": list(manifest.capabilities),
    }
    packages._write_lock(packages_root, lock)


def _reload_safe_artifact(root: Path, scope: str) -> None:
    if scope == "project":
        packages.reload_packages(root=root, scope="project")
    else:
        packages.reload_packages(scope="user")


def scaffold_artifact(
    root: Path,
    *,
    kind: str,
    name: str,
    description: str,
    body: str,
    triggers: Sequence[str] = (),
    scope: str = "project",
    dry_run: bool = False,
    auto_reload: bool = True,
) -> CreatedArtifact:
    """Validate, write, audit, evaluate and maybe reload one creator artifact."""
    kind = _validate_kind(kind)
    name = _validate_name(name)
    scope = _validate_scope(scope)
    root_path = Path(root).expanduser().resolve()
    if not root_path.is_dir():
        raise CreatorError(f"project root is not a directory: {root_path}")
    description = _clean_description(description) or f"Created {kind} {name}"
    body = _clean_body(body, description)
    trigger_values = _clean_triggers(triggers)
    _reject_secret_text(name, description, body, *trigger_values)

    intended_store = root_path / ".pedacito" / "packages"
    if scope == "project":
        # Check the UNRESOLVED chain before any resolve() follows a link.
        _reject_link_components(root_path, (".pedacito", "packages", name))
    packages_root = _resolve_packages_root(root_path, scope)
    if scope == "user":
        # The user store root itself may be a link; components below it may not.
        _reject_link_components(packages_root, (name,))
    package_dir = _resolve_target(packages_root, name)
    if scope == "project":
        try:
            inside_intended = package_dir.is_relative_to(
                intended_store.resolve())
        except OSError:
            inside_intended = False
        if not inside_intended or not package_dir.is_relative_to(root_path):
            raise CreatorError("artifact path escapes the project package store")
    if package_dir.exists():
        if not package_dir.is_dir():
            raise CreatorError(f"artifact target is not a directory: {package_dir}")
        if security.is_junction_or_reparse(package_dir):
            raise CreatorError("artifact target is a junction or reparse point")
        if any(package_dir.iterdir()):
            raise CreatorError(
                f"package already exists and is not empty: {package_dir}")

    files = _artifact_files(kind, name, description, body, trigger_values)
    manifest_kind = "bundle" if kind == "package" else kind
    capabilities: tuple[str, ...]
    if kind == "hook":
        capabilities = ("hooks",)
    elif kind == "codemod":
        capabilities = ("codemods",)
    elif kind in ("skill", "command"):
        capabilities = ("prompts",)
    else:
        capabilities = ()
    assets = {
        asset_path.split("/", 1)[0]: [asset_path.split("/", 1)[0]]
        for _rel, asset_path, _data in files
        if "/" in asset_path
    }
    if kind == "hook":
        assets = {"hooks": ["hooks.toml.example"]}
    manifest_text = packages.scaffold_package_manifest(
        name,
        kind=manifest_kind,
        description=description,
        capabilities=capabilities,
        assets=assets,
    )
    files.insert(0, ("pedacito-package.toml", "pedacito-package.toml",
                     manifest_text.encode("utf-8")))
    planned = tuple(rel for rel, _asset, _data in files)
    warnings: list[str] = []

    if dry_run:
        audit_report, eval_report = _simulated_reports(name, kind)
        warnings.append("dry run: no files or directories were created")
        if kind in _EXECUTION_KINDS:
            warnings.append(
                f"{kind} artifacts always require `pdc trust --package {name}` "
                "and are never auto-executed")
        return CreatedArtifact(
            kind=kind,
            name=name,
            target_path=package_dir,
            package_dir=package_dir,
            files_written=planned,
            audit_report=audit_report,
            eval_report=eval_report,
            reloaded=False,
            requires_trust=kind in _EXECUTION_KINDS,
            warnings=tuple(warnings),
        )

    package_dir.mkdir(parents=True, exist_ok=True)
    if security.is_junction_or_reparse(package_dir):
        raise CreatorError("artifact target is a junction or reparse point")
    for relative, _asset_path, data in files:
        _reject_link_components(package_dir, Path(relative).parts[:-1])
        target = security.resolve_safe_path(package_dir, relative)
        fileio.write_bytes(target, data)

    _register_scaffolded_package(packages_root, package_dir)
    audit = _redacted_dict(packages.audit_package(package_dir, root=packages_root))
    evaluation = _redacted_dict(packages.eval_package(
        str(package_dir), root=root_path, offline=True))
    capabilities_declared = set(audit.get("capabilities") or ())
    audit_warnings = tuple(str(item) for item in
                          (audit.get("warnings") or ()))
    advisories = _untrusted_audit_warnings(name)
    extra_warnings = [item for item in audit_warnings
                      if item not in advisories]
    medium_with_findings = (
        str(audit.get("risk_level") or "") == "medium"
        and bool(extra_warnings))
    elevated = kind in _EXECUTION_KINDS \
        or bool(capabilities_declared & _RISKY_CAPABILITIES) \
        or str(audit.get("risk_level") or "") == "high" \
        or medium_with_findings
    requires_trust = elevated
    reloaded = False

    if elevated:
        reason = ("execution-oriented" if kind in _EXECUTION_KINDS
                  else "flagged by the security audit")
        warnings.append(
            f"{kind} artifacts are {reason} and were not trusted or "
            f"executed; run `pdc trust --package {name}` before enabling them")
    elif str(evaluation.get("verdict") or "") == "fail":
        warnings.append("offline evaluation failed; the artifact was not reloaded")
    elif kind in ("skill", "command") and auto_reload:
        try:
            _reload_safe_artifact(root_path, scope)
            reloaded = True
            warnings.append(
                "prompt-only artifact reloaded; the manifest remains untrusted")
        except (OSError, ValueError, security.SecurityError) as exc:
            warnings.append(
                "artifact was written but reload failed: "
                + safety.redact(str(exc)))
    return CreatedArtifact(
        kind=kind,
        name=name,
        target_path=package_dir,
        package_dir=package_dir,
        files_written=planned,
        audit_report=audit,
        eval_report=evaluation,
        reloaded=reloaded,
        requires_trust=requires_trust,
        warnings=tuple(warnings),
    )
