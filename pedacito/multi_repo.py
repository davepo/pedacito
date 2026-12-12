"""Multi-repo / monorepo workspace roots and cross-repo resolution (WP-6002).

    ws = MultiRepoWorkspace.discover(root, cfg)
    for alias, index in ws.index_all().items():
        ...
    ws.resolve_path("core", "src/app.py")
    ws.policy_for("core")            # narrowed, never widened
    ws.resolve_cross_repo_imports()  # [CrossRepoEdge, ...]
    ws.close()

A workspace coordinates several :class:`WorkspaceRoot` objects, each with its own
:class:`~pedacito.index.Index` / ``IndexStore``, its own path containment, and
a per-package policy that can only ever NARROW the parent policy.

Two discovery sources, strictly separated by trust:

* **in-tree monorepo members** -- subdirectories of ``primary_root`` declared in
  ``pyproject.toml``, ``package.json`` (``workspaces``), ``Cargo.toml``
  (``[workspace].members``) or ``go.work`` -- are always read; each member is
  validated with :func:`security.resolve_safe_path` so a symlink/junction that
  escapes the tree is skipped, never followed.
* **external sibling roots** -- declared in ``.pedacito/workspace.toml`` (or an
  alternate ``cfg.workspace_manifest``) -- are loaded ONLY when that manifest is
  trusted (``config.is_trusted``). Paths named directly in ``cfg.workspace_roots``
  come from the user config (an ``EXEC_FIELDS`` setting), so an untrusted
  project ``.pedacito.toml`` can never mount an out-of-tree directory.

Every path *inside* a root is strictly contained by
:func:`security.resolve_safe_path`; Windows multi-drive roots (``C:\\`` vs
``D:\\``) are kept as independent ``Path`` objects -- no common filesystem
ancestor is ever assumed.
"""

from __future__ import annotations

import json
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TYPE_CHECKING

from . import security

if TYPE_CHECKING:  # pragma: no cover - import cost only
    from .chunker import Chunk
    from .index import Index
    from .policy import PolicyEngine

WORKSPACE_MANIFEST_FILE = ".pedacito/workspace.toml"

# A workspace alias is a URL/shell-safe slug: lowercase letters, digits, `_`,
# `-`. Discovered members and manifest keys are folded into this alphabet.
_ALIAS_RE = re.compile(r"^[a-z0-9_-]+$")

_INIT_TEMPLATE = """\
# Pedacito multi-repo workspace manifest (WP-6002).
#
# This file is INERT data: it is parsed with the Python standard library's
# tomllib and never executed. It mounts EXTERNAL repository roots (siblings or
# anywhere on disk) into this workspace, so it is honoured ONLY after you run
# `pedacito trust` on it. An untrusted manifest is ignored entirely, and each
# root's own policy can only NARROW the workspace policy, never widen it.
#
# In-tree monorepo members (pyproject.toml / package.json workspaces /
# Cargo.toml [workspace] / go.work) are discovered automatically and need no
# entry here.

# [[roots]]
# alias = "core"                # unique slug [a-z0-9_-]+
# path = "../core"              # relative to this project, or absolute
# package_name = "@acme/core"   # import/package name used for cross-repo edges
# language = "ts"               # "python" | "js" | "ts" | "rust" | "go" | ""
# policy_file = "policy.toml"   # optional per-package policy (narrowing only)
# read_only = false             # force plan mode for this root
"""


class MultiRepoError(ValueError):
    """A request the workspace cannot honour (unknown alias, escaping path)."""


# Public alias for the starter manifest template written by `pdc workspace init`.
INIT_TEMPLATE = _INIT_TEMPLATE


def _slugify(name: str) -> str:
    """Fold an arbitrary name into a ``[a-z0-9_-]+`` alias, never empty."""
    slug = re.sub(r"[^a-z0-9_-]+", "-", str(name or "").strip().lower())
    slug = slug.strip("-")
    return slug or "repo"


@dataclass(frozen=True)
class WorkspaceRoot:
    """One repository root coordinated by a :class:`MultiRepoWorkspace`."""

    alias: str                       # unique slug [a-z0-9_-]+
    path: Path                       # resolved absolute path
    package_name: str = ""           # e.g. "@acme/core" or "acme_core"
    language: str = ""               # "python" | "js" | "ts" | "rust" | "go" | ""
    policy_file: str = ""            # optional relative policy.toml (narrow only)
    read_only: bool = False


@dataclass(frozen=True)
class CrossRepoEdge:
    """One resolved cross-repository dependency."""

    source_repo: str
    source_file: str
    target_repo: str
    target_file: str
    specifier: str
    kind: str                        # "import" | "symbol"


# ---------------------------------------------------------------- discovery


def _detect_language(root: Path) -> str:
    if (root / "pyproject.toml").is_file() or (root / "setup.py").is_file():
        return "python"
    if (root / "package.json").is_file():
        return "js"
    if (root / "Cargo.toml").is_file():
        return "rust"
    if (root / "go.mod").is_file() or (root / "go.work").is_file():
        return "go"
    return ""


def _package_name(root: Path) -> str:
    """The declared package name from a manifest, or ""."""
    for rel, key in (("pyproject.toml", "py"), ("package.json", "js"),
                     ("Cargo.toml", "rust")):
        path = root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        if key == "py":
            try:
                data = tomllib.loads(text)
            except ValueError:
                continue
            project = data.get("project")
            if isinstance(project, dict):
                name = project.get("name")
                if isinstance(name, str) and name:
                    return name
        elif key == "js":
            try:
                data = json.loads(text)
            except ValueError:
                continue
            name = data.get("name")
            if isinstance(name, str) and name:
                return name
        else:
            try:
                data = tomllib.loads(text)
            except ValueError:
                continue
            pkg = data.get("package")
            if isinstance(pkg, dict):
                name = pkg.get("name")
                if isinstance(name, str) and name:
                    return name
    return ""


def _pyproject_members(path: Path) -> list[str]:
    try:
        data = tomllib.loads(
            path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, ValueError):
        return []
    tool = data.get("tool")
    members: list[str] = []
    if isinstance(tool, dict):
        uv = tool.get("uv")
        if isinstance(uv, dict):
            ws = uv.get("workspace")
            if isinstance(ws, dict) and isinstance(ws.get("members"), list):
                members += [str(x) for x in ws["members"] if isinstance(x, str)]
        poetry = tool.get("poetry")
        if isinstance(poetry, dict) and isinstance(poetry.get("packages"), list):
            for entry in poetry["packages"]:
                if isinstance(entry, str):
                    members.append(entry)
                elif isinstance(entry, dict):
                    inc = entry.get("include")
                    if isinstance(inc, str):
                        members.append(inc)
    return members


def _expand_workspace_glob(base: Path, pattern: str) -> list[Path]:
    pattern = str(pattern or "").replace("\\", "/")
    if not pattern:
        return []
    try:
        return [p for p in base.glob(pattern) if p.is_dir()]
    except (OSError, ValueError):
        return []


def _package_json_members(path: Path) -> list[Path]:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    workspaces = data.get("workspaces")
    out: list[Path] = []
    if isinstance(workspaces, list):
        for pattern in workspaces:
            if isinstance(pattern, str):
                out += _expand_workspace_glob(path.parent, pattern)
    elif isinstance(workspaces, dict):
        for pattern in (workspaces.get("packages") or []):
            if isinstance(pattern, str):
                out += _expand_workspace_glob(path.parent, pattern)
    return out


def _cargo_members(path: Path) -> list[Path]:
    try:
        data = tomllib.loads(
            path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, ValueError):
        return []
    ws = data.get("workspace")
    if not isinstance(ws, dict):
        return []
    members = ws.get("members")
    if isinstance(members, list):
        return [Path(str(x)) for x in members if isinstance(x, str)]
    return []


def _go_work_uses(path: Path) -> list[Path]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    found: list[str] = []
    block = re.search(r"\buse\s*\((.*?)\)", text, re.DOTALL)
    if block:
        found += re.findall(r"^\s*([^\s]+)", block.group(1), re.MULTILINE)
    for m in re.finditer(r"^\s*use\s+([^\s]+)", text, re.MULTILINE):
        found.append(m.group(1))
    return [Path(p.strip()) for p in found if p.strip()]


class _AliasAllocator:
    """Yield unique, valid aliases from discovered member names."""

    def __init__(self) -> None:
        self.used: set[str] = set()

    def __call__(self, base: str) -> str:
        alias = _slugify(base)
        if alias not in self.used:
            self.used.add(alias)
            return alias
        n = 2
        while f"{alias}-{n}" in self.used:
            n += 1
        candidate = f"{alias}-{n}"
        self.used.add(candidate)
        return candidate


def _discover_monorepo(primary_root: Path, alloc: _AliasAllocator
                       ) -> list[WorkspaceRoot]:
    """In-tree monorepo members, validated and contained within ``primary_root``.

    Each member is resolved with :func:`security.resolve_safe_path`, so a
    symlink/junction pointing outside the root (or any ``..``) is skipped
    rather than followed. Members that are not directories are skipped too.
    """
    candidate_paths: list[Path] = []
    py = primary_root / "pyproject.toml"
    if py.is_file():
        candidate_paths += [Path(p) for p in _pyproject_members(py)]
    pj = primary_root / "package.json"
    if pj.is_file():
        candidate_paths += _package_json_members(pj)
    cargo = primary_root / "Cargo.toml"
    if cargo.is_file():
        candidate_paths += _cargo_members(cargo)
    gow = primary_root / "go.work"
    if gow.is_file():
        candidate_paths += _go_work_uses(gow)

    seen: set[Path] = set()
    roots: list[WorkspaceRoot] = []

    def _expand(spec: str) -> list[str]:
        """Expand a workspace glob (uv / cargo / npm style) to concrete paths."""
        if any(ch in spec for ch in "*?["):
            try:
                return [str(p) for p in primary_root.glob(spec)]
            except (OSError, ValueError):
                return []
        return [spec]

    for cand in candidate_paths:
        for raw in _expand(str(cand)):
            if not raw or raw in (".", "./"):
                continue
            try:
                resolved = security.resolve_safe_path(primary_root, raw)
            except (security.SecurityError, OSError, ValueError):
                continue                          # escaping symlink/junction/`..`
            if not resolved.is_dir():
                continue
            if resolved in seen or resolved == primary_root:
                continue
            seen.add(resolved)
            roots.append(WorkspaceRoot(
                alias=alloc(resolved.name),
                path=resolved,
                package_name=_package_name(resolved),
                language=_detect_language(resolved),
            ))
    return roots


def _make_external_root(alias: str, path_str: str, primary_root: Path,
                        entry: dict[str, Any]) -> WorkspaceRoot:
    p = Path(path_str).expanduser()
    if not p.is_absolute():
        p = primary_root / p
    try:
        p = p.resolve()
    except OSError:
        pass
    return WorkspaceRoot(
        alias=_slugify(alias),
        path=p,
        package_name=str(entry.get("package_name") or ""),
        language=str(entry.get("language") or ""),
        policy_file=str(entry.get("policy_file") or ""),
        read_only=bool(entry.get("read_only", False)),
    )


def _parse_manifest(manifest_path: Path, primary_root: Path) -> list[WorkspaceRoot]:
    try:
        data = tomllib.loads(manifest_path.read_text(encoding="utf-8-sig",
                                                     errors="replace"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    roots_raw = data.get("roots")
    out: list[WorkspaceRoot] = []
    if isinstance(roots_raw, list):
        for entry in roots_raw:
            if not isinstance(entry, dict):
                continue
            alias = str(entry.get("alias") or "").strip()
            path = entry.get("path")
            if not alias or not isinstance(path, str):
                continue
            out.append(_make_external_root(alias, path, primary_root, entry))
    elif isinstance(roots_raw, dict):
        for alias, entry in roots_raw.items():
            if not isinstance(entry, dict):
                continue
            path = entry.get("path")
            if not isinstance(path, str):
                continue
            out.append(_make_external_root(str(alias), path, primary_root, entry))
    return out


def _config_roots(primary_root: Path, cfg: Any) -> list[WorkspaceRoot]:
    out: list[WorkspaceRoot] = []
    for raw in getattr(cfg, "workspace_roots", ()) or ():
        s = str(raw or "").strip()
        if not s:
            continue
        p = Path(s).expanduser()
        if not p.is_absolute():
            p = primary_root / p
        try:
            p = p.resolve()
        except OSError:
            pass
        out.append(WorkspaceRoot(
            alias=_slugify(p.name),
            path=p,
            package_name=_package_name(p),
            language=_detect_language(p),
        ))
    return out


def resolve_workspace_policy_path(
    primary_root: Path,
    ws_root: WorkspaceRoot,
) -> Path:
    """Resolve `ws_root.policy_file` with strict containment.

    1. Try `security.resolve_safe_path(ws_root.path, ws_root.policy_file)`
       (canonical root-relative form, e.g. `core_policy.toml` or
       `.pedacito/policy.toml`). For a RELATIVE value with no `..` component
       this step is authoritative: any `SecurityError` is a hard escape (an
       escaping symlink/junction under `ws_root`) and is never masked by a
       non-existent same-relative path under `primary_root`.
    2. For a `..`-relative value (e.g. the manifest author wrote
       `policy_file = '../sibling_repo/core_policy.toml'` relative to
       `primary_root`) or an absolute value, resolve the raw value against
       BOTH `primary_root` and `ws_root.path`:
       - Reject any symlink/junction along the resolved target that escapes
         containment.
       - Accept ONLY if the resolved real path is strictly inside
         `ws_root.path.resolve()` or `primary_root.resolve()`.
       - Otherwise raise `MultiRepoError`.
    """
    raw = str(ws_root.policy_file or "").strip().strip("`\"'")
    if not raw:
        raise MultiRepoError(
            f"workspace policy_file for {ws_root.alias!r} is empty")
    if "\x00" in raw:
        raise MultiRepoError(
            f"workspace policy_file {raw!r} for {ws_root.alias!r} "
            f"escapes workspace roots")

    has_parent = any(part == ".."
                     for part in raw.replace("\\", "/").split("/"))
    try:
        candidate = Path(raw).expanduser()
        is_absolute = candidate.is_absolute()
    except (OSError, ValueError, RuntimeError):
        candidate = None
        is_absolute = False

    # 1. canonical root-relative form (authoritative for a relative, no-`..`
    #    value: an escaping symlink/junction under ws_root fails closed).
    try:
        return security.resolve_safe_path(ws_root.path, raw)
    except (security.SecurityError, OSError, ValueError, RuntimeError):
        if not has_parent and not is_absolute:
            raise MultiRepoError(
                f"workspace policy_file {raw!r} for {ws_root.alias!r} "
                f"escapes workspace roots")

    # 2. `..`-relative and absolute forms: dual-base resolution.
    try:
        primary_real = Path(primary_root).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        primary_real = Path(primary_root).expanduser()
    try:
        ws_real = Path(ws_root.path).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        ws_real = Path(ws_root.path).expanduser()

    if candidate is not None:
        bases = [candidate] if is_absolute else [
            primary_root / candidate, ws_root.path / candidate]
        for base in bases:
            try:
                resolved = base.resolve()
            except (OSError, ValueError, RuntimeError):
                continue
            # `resolve()` already follows symlinks/junctions, so the
            # containment test below is the real gate; this also refuses a
            # bare junction/reparse point `resolve()` may leave in place.
            try:
                if resolved.is_symlink() or \
                        security.is_junction_or_reparse(resolved):
                    continue
            except (OSError, ValueError):
                pass
            try:
                contained = (resolved.is_relative_to(ws_real)
                             or resolved.is_relative_to(primary_real))
            except (OSError, ValueError):
                contained = False
            if contained:
                return resolved

    raise MultiRepoError(
        f"workspace policy_file {raw!r} for {ws_root.alias!r} "
        f"escapes workspace roots")


class MultiRepoWorkspace:
    """Coordinates multiple :class:`WorkspaceRoot` objects with isolated containment,
    per-package narrowing policies, and cross-repo import/symbol resolution."""

    def __init__(
        self,
        primary_root: Path,
        roots: list[WorkspaceRoot],
        cfg: Any,
        *,
        parent_policy: "PolicyEngine | None" = None,
    ) -> None:
        self.primary_root = Path(primary_root).expanduser().resolve()
        self.cfg = cfg
        self._parent_policy = parent_policy
        self._closed = False
        self._roots: dict[str, WorkspaceRoot] = {}
        self._indexes: dict[str, "Index"] = {}
        for root in roots:
            if _ALIAS_RE.fullmatch(root.alias or ""):
                self._roots[root.alias] = root
        # The primary root is always present, even if discovery produced no
        # members and no external roots were trusted.
        if not any(r.path == self.primary_root for r in self._roots.values()):
            alias = _slugify(self.primary_root.name)
            if alias in self._roots:
                n = 2
                while f"{alias}-{n}" in self._roots:
                    n += 1
                alias = f"{alias}-{n}"
            self._roots[alias] = WorkspaceRoot(
                alias=alias,
                path=self.primary_root,
                package_name=_package_name(self.primary_root),
                language=_detect_language(self.primary_root),
            )
        self._primary_alias = next(
            a for a, r in self._roots.items() if r.path == self.primary_root)

    # ------------------------------------------------------------ discovery
    @classmethod
    def discover(cls, root: Path, cfg: Any) -> "MultiRepoWorkspace":
        """Auto-discover monorepo members and (trusted) external roots.

        In-tree members come from ``pyproject.toml`` / ``package.json`` /
        ``Cargo.toml`` / ``go.work`` and are always read. External roots come
        from ``.pedacito/workspace.toml`` (or ``cfg.workspace_manifest``) only
        when ``config.is_trusted(manifest)`` is True, and from the user config's
        ``cfg.workspace_roots`` (an ``EXEC_FIELDS`` setting, so it can only
        reach ``cfg`` from a trusted source).
        """
        primary_root = Path(root).expanduser().resolve()
        alloc = _AliasAllocator()
        roots: list[WorkspaceRoot] = [
            WorkspaceRoot(alias=alloc(primary_root.name), path=primary_root,
                          package_name=_package_name(primary_root),
                          language=_detect_language(primary_root)),
        ]
        roots += _discover_monorepo(primary_root, alloc)

        # External roots from a trusted manifest.
        manifest_path: Path | None = None
        if getattr(cfg, "workspace_manifest", ""):
            mp = Path(str(cfg.workspace_manifest)).expanduser()
            manifest_path = mp if mp.is_absolute() else primary_root / mp
        else:
            default_manifest = primary_root / WORKSPACE_MANIFEST_FILE
            manifest_path = default_manifest if default_manifest.is_file() else None
        if manifest_path is not None and manifest_path.is_file():
            try:
                from . import config as config_mod
                trusted = config_mod.is_trusted(manifest_path)
                if trusted:
                    roots += _parse_manifest(manifest_path, primary_root)
                else:
                    print("[workspace] untrusted workspace manifest ignored; "
                          "run `pedacito trust` to enable external roots.",
                          file=sys.stderr)
            except Exception:
                print("[workspace] untrusted workspace manifest ignored; "
                      "run `pedacito trust` to enable external roots.",
                      file=sys.stderr)

        # External roots from the (trusted) user config.
        roots += _config_roots(primary_root, cfg)

        # De-duplicate by resolved path, merging trusted-manifest restrictions
        # into an earlier auto-discovered in-tree member (a child can only
        # NARROW): read_only is unioned, and the trusted manifest's policy_file
        # and alias win (BUG-R2-07).
        merged: dict[Path, WorkspaceRoot] = {}
        for root in roots:
            existing = merged.get(root.path)
            if existing is None:
                merged[root.path] = root
                continue
            merged[root.path] = WorkspaceRoot(
                alias=root.alias or existing.alias,
                path=existing.path,
                package_name=root.package_name or existing.package_name,
                language=root.language or existing.language,
                policy_file=root.policy_file or existing.policy_file,
                read_only=existing.read_only or root.read_only,
            )
        return cls(primary_root, list(merged.values()), cfg)

    # ------------------------------------------------------------ lookups
    @property
    def roots(self) -> dict[str, WorkspaceRoot]:
        """Alias -> WorkspaceRoot (the primary root included)."""
        return dict(self._roots)

    def _require_root(self, repo_alias: str) -> WorkspaceRoot:
        alias = str(repo_alias or "").strip()
        if not alias:
            alias = self._primary_alias
        root = self._roots.get(alias)
        if root is None:
            raise MultiRepoError(f"unknown workspace alias: {repo_alias!r}")
        return root

    def resolve_path(self, repo_alias: str, rel_or_path: str
                     ) -> tuple[WorkspaceRoot, Path]:
        """``(root, absolute_path)`` for ``rel_or_path`` inside ``repo_alias``.

        The path is strictly contained by :func:`security.resolve_safe_path`; a
        traversal or symlink/junction escape raises :class:`MultiRepoError`. An
        empty ``rel_or_path`` returns the root itself. ``repo_alias`` may be
        empty to mean the primary root.
        """
        root = self._require_root(repo_alias)
        target = str(rel_or_path or "").strip().strip("`\"'")
        if not target:
            return root, root.path
        try:
            resolved = security.resolve_safe_path(root.path, target)
        except (security.SecurityError, OSError, ValueError) as exc:
            raise MultiRepoError(
                f"path escapes root {root.alias!r}: {rel_or_path}") from exc
        return root, resolved

    def policy_for(self, repo_alias: str) -> "PolicyEngine":
        """The narrowed policy for one root.

        Always returns ``parent_policy.child_policy(...)`` (or a base engine
        built from ``cfg`` when no parent is given), intersected with the
        package's trusted ``policy_file`` -- and forced to ``plan`` mode when
        ``read_only=True``. A package can therefore only NARROW the workspace
        policy, never widen it.
        """
        from . import policy as policy_mod

        root = self._require_root(repo_alias)
        base = self._parent_policy
        if base is None:
            base = policy_mod.engine_for(self.cfg, root.path)
        if base is None:
            base = policy_mod.PolicyEngine(self.cfg, root.path)

        package_doc: dict[str, Any] = {}
        doc_mode = ""
        doc_approval = ""
        if root.policy_file:
            try:
                p_path = resolve_workspace_policy_path(self.primary_root, root)
            except MultiRepoError as exc:
                # A policy_file that escapes both workspace roots is a hard
                # schema error -- NEVER the "run 'pedacito trust'" untrusted
                # hint, since trusting it would not make it contained.
                package_doc = {"_schema_error": str(exc)}
            else:
                proxy = SimpleNamespace(policy_file=str(p_path))
                doc = policy_mod.load_policy_file(root.path, proxy)
                if not doc and p_path.is_file():
                    try:
                        from . import config as config_mod
                        trusted_pf = config_mod.is_trusted(p_path)
                    except Exception:
                        trusted_pf = False
                    if not trusted_pf:
                        package_doc = {
                            "_schema_error": (
                                f"workspace policy file {root.policy_file!r} for "
                                f"{root.alias!r} is untrusted; run 'pedacito trust'"
                            )
                        }
                elif isinstance(doc, dict):
                    package_doc = doc
            table = package_doc.get("policy")
            table = table if isinstance(table, dict) else {}
            dm = str(table.get("permission_mode") or "").strip().lower()
            da = str(table.get("approval_policy") or "").strip().lower()
            if dm in policy_mod.PERMISSION_MODES:
                doc_mode = dm
            if da in policy_mod.APPROVAL_POLICIES:
                doc_approval = da

        # A child policy can only ever NARROW its parent: mode/approval are
        # intersected below, deny rules are unioned and allow rules intersected
        # by the parent linkage in `evaluate()`.
        child = base.child_policy(role="", permission_mode=doc_mode,
                                  approval_policy=doc_approval)
        # The package policy must match paths against THIS root, not the
        # parent's (or primary) root.
        child.root = Path(root.path)
        if package_doc:
            # Apply the FULL trusted policy document -- including `[paths]`,
            # `[commands]`, `[network]`, `[mcp]`, `[capabilities]`, `[budget]`
            # and a `_schema_error` fail-closed state -- instead of only the
            # `[policy]` mode/approval (BUG-R2-07).
            child.attach_policy_doc(package_doc)
        if root.read_only:
            child = child.child_policy(role="", permission_mode="plan")
        return child

    # ------------------------------------------------------------ indexing
    def _package_map(self) -> dict[str, str]:
        package_map: dict[str, str] = {}
        for alias, root in self._roots.items():
            package_map[alias] = alias
            if root.package_name:
                package_map[root.package_name] = alias
        return package_map

    def index_all(self, *, summarise: bool = False) -> dict[str, "Index"]:
        """Load (or build and refresh) an :class:`Index` per root.

        Existing indexes are reconciled against the selected working-tree
        files: changed and added files are re-chunked, removed files are
        forgotten, and refreshed metadata is persisted. A missing index is
        built statically (``client=None``); ``summarise`` is passed through
        for callers that supply their own client upstream.
        """
        from . import index as index_mod

        out: dict[str, "Index"] = {}
        for alias, root in sorted(self._roots.items()):
            idx = self._indexes.get(alias)
            newly_built = False
            if idx is None:
                idx = index_mod.Index.load(root.path)
                if idx is None:
                    idx = index_mod.build([str(root.path)], self.cfg,
                                          client=None, root=root.path,
                                          summarise=summarise, verbose=False)
                    newly_built = True
                self._indexes[alias] = idx
            if not newly_built:
                changed, missing = idx.stale()
                refreshed = list(idx.refreshed_stat_files)
                for rel in missing:
                    idx.forget(rel)
                for rel in changed:
                    index_mod.reindex_file(idx, rel, self.cfg, save=False)

                matcher = index_mod.Matcher.from_files(root.path)
                selected = index_mod.select(
                    [str(root.path)], root.path, matcher,
                    index_mod.indexable_exts(self.cfg))
                current_files = set()
                for path in selected:
                    try:
                        current_files.add(
                            path.resolve().relative_to(root.path).as_posix())
                    except (OSError, ValueError):
                        continue
                added = sorted(current_files - set(idx.files))
                for rel in added:
                    index_mod.reindex_file(idx, rel, self.cfg, save=False)
                # WP-9101: persist removals, content updates, and stat-only
                # refreshes incrementally -- never a full rewrite.
                if changed or missing or added or refreshed:
                    idx.save_files(changed + missing + added + refreshed)
            out[alias] = idx
        return out

    def find_symbol(self, symbol: str, *, repo: str = ""
                    ) -> list[tuple[str, "Chunk"]]:
        """Find ``symbol`` across the workspace (or one ``repo``).

        Returns ``[(repo_qualified_key, chunk), ...]`` where the key is
        ``alias::rel/path`` -- the repo-qualified identifier used throughout
        cross-repo resolution.
        """
        from .imports import qualify_key

        # WP-9101: answer from the already-loaded indexes; never trigger a full
        # index_all() (re-stat + re-chunk + save every repo) just to look a
        # symbol up. index_all() runs only when nothing has been loaded yet.
        indexes = self._indexes
        if not indexes:
            indexes = self.index_all()
        aliases = [repo] if repo else sorted(indexes)
        out: list[tuple[str, "Chunk"]] = []
        for alias in aliases:
            idx = indexes.get(alias)
            if idx is None:
                continue
            for chunk in idx.find_symbol(symbol):
                out.append((qualify_key(alias, chunk.file), chunk))
        return out

    def resolve_cross_repo_imports(self) -> list[CrossRepoEdge]:
        """Resolve every cross-repo import (and unambiguous cross-repo symbol
        reference) using repo-qualified keys ``alias::rel/path``.

        A single combined :class:`~pedacito.imports.FileSet` holds every file
        qualified by its repo alias, so a specifier that resolves to a file in a
        DIFFERENT repo yields a :class:`CrossRepoEdge`. ``package_map`` (built
        from each root's ``package_name`` and alias) lets ``@acme/core`` or
        ``acme_core`` specifiers reach the right repo.
        """
        from .imports import FileSet, qualify_key, resolve, split_repo_key

        indexes = self.index_all()
        if not indexes:
            return []
        package_map = self._package_map()
        aliases = sorted(indexes)
        combined: list[str] = []
        for alias in aliases:
            for rel in indexes[alias].files:
                combined.append(qualify_key(alias, rel))
        fs = FileSet(combined, package_map=package_map)

        edges: list[CrossRepoEdge] = []
        seen: set[tuple[str, str, str, str, str, str]] = set()

        # 1. import edges.
        for src_alias in aliases:
            idx = indexes[src_alias]
            for rel in idx.files:
                src_key = qualify_key(src_alias, rel)
                for spec in idx.imports_of(rel):
                    for target_key in resolve(src_key, spec, fs,
                                              package_map=package_map):
                        tgt_alias, tgt_rel = split_repo_key(target_key)
                        if not tgt_alias or tgt_alias == src_alias:
                            continue
                        key = (src_alias, rel, tgt_alias, tgt_rel, spec, "import")
                        if key in seen:
                            continue
                        seen.add(key)
                        edges.append(CrossRepoEdge(
                            src_alias, rel, tgt_alias, tgt_rel, spec, "import"))

        # 2. symbol edges: a call name defined in exactly one OTHER repo.
        for src_alias in aliases:
            idx = indexes[src_alias]
            for chunk in idx.chunks:
                if chunk.kind == "reference":
                    continue
                for call_name in chunk.calls:
                    base = call_name.split(".")[-1]
                    if len(base) <= 2:
                        continue
                    owners: list[tuple[str, str]] = []
                    for tgt_alias in aliases:
                        if tgt_alias == src_alias:
                            continue
                        files = {h.file
                                 for h in indexes[tgt_alias].find_symbol(base)}
                        owners += [(tgt_alias, f) for f in sorted(files)]
                    if len(owners) == 1:
                        tgt_alias, tgt_file = owners[0]
                        key = (src_alias, chunk.file, tgt_alias, tgt_file,
                               base, "symbol")
                        if key in seen:
                            continue
                        seen.add(key)
                        edges.append(CrossRepoEdge(
                            src_alias, chunk.file, tgt_alias, tgt_file, base,
                            "symbol"))
        return edges

    # ------------------------------------------------------------ lifecycle
    def close(self) -> None:
        """Release every cached :class:`Index` (and its SQLite store). Idempotent."""
        for idx in self._indexes.values():
            try:
                idx.close()
            except Exception:
                pass
        self._indexes.clear()
        self._closed = True

    def __enter__(self) -> "MultiRepoWorkspace":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
