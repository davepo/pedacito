"""Index-backed campaign planner and isolation runner (WP-8401).

A *campaign* turns a multi-part goal into an ordered set of work packages
(``WorkPackage``) that can run in parallel, each isolated from the others, with
a plan-first approval gate, mutual-exclusion locks, dependency ordering and
full rollback on failure. It is the execution substrate the follow-on
work-packages build on: WP-8402 (``campaign_gates.py``), WP-8403
(``campaign_journal.py``) and WP-8404 (GUI/TUI/CLI cockpit) import these data
models and the ``CampaignRunner`` hooks cleanly.

High-level use::

    plan = plan_campaign("add retries everywhere", wps, project_root=root,
                         index=idx, cfg=cfg)
    approve_plan(plan)
    runner = CampaignRunner(plan, cfg=cfg, index=idx, wp_executor=executor)
    result = runner.run()

Design notes
------------

* **Plan-first approval.** ``plan.approved`` is ``False`` until
  :func:`approve_plan` runs. ``CampaignRunner.run`` and
  ``CampaignRunner.execute_wp`` raise :class:`CampaignApprovalRequiredError`
  *before* touching a single file otherwise.

* **Dual isolation.** In a clean git repo with ``use_worktrees=True`` each
  work package runs in its own ``worktree.create_session_worktree``, commits
  on a branch, merges back and cleans up on success, and preserves the
  worktree on failure. Everywhere else (non-git, dirty tree, or worktrees
  off) packages run serially over a native ``checkpoints`` snapshot and a
  ``VirtualWorkspace`` overlay, with full ``restore_checkpoint`` rollback.

* **Safety net for every package.** Whether git or not, each package is
  preceded by a ``checkpoints.create_checkpoint`` snapshot and a
  ``ratchet.begin`` green-ratchet step, and tracked with
  ``ratchet.green``/``ratchet.rollback``.

Heavy modules (index, plan, checkpoints, ratchet, workspace_overlay,
worktree, session_store, blackboard, gitinfo, gitops, edits) are imported
lazily inside functions so ``import pedacito`` cold startup is unaffected.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Iterable, Mapping

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# status vocabulary
# --------------------------------------------------------------------------- #

WPStatus = Literal[
    "pending", "running", "gated", "applied", "failed", "blocked", "paused"
]
WP_STATUSES: tuple[str, ...] = (
    "pending", "running", "gated", "applied", "failed", "blocked", "paused",
)

# Frontend surfaces always serialised through the shared ``gui`` mutex lock.
_FRONTEND_EXTS = frozenset({
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".svelte",
    ".css", ".scss", ".sass", ".less", ".html", ".htm",
})
_GUI_DIR_NAMES = frozenset({"gui"})


# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #

class CampaignError(Exception):
    """Base class for campaign planning/runtime failures."""


class CampaignDAGError(CampaignError, ValueError):
    """The work-package dependency graph is invalid (duplicate id, unknown
    dependency, or a cycle)."""


class CampaignApprovalRequiredError(CampaignError):
    """A campaign plan was run before :func:`approve_plan` approved it."""


def _coerce_status(value: Any) -> WPStatus:
    text = str(value or "pending").strip().lower()
    return text if text in WP_STATUSES else "pending"  # type: ignore[return-value]


# Sentinels a spec author writes for ``deps`` to mean "no dependencies"
# (B6): ``none`` / ``-`` / ``n/a`` / ``null`` / ``[]`` / empty.
_DEP_NONE_SENTINELS = frozenset({"", "none", "-", "n/a", "null", "[]"})


def _normalise_deps(values: Any) -> list[str]:
    """Normalise a ``deps``/``dependencies`` value to a list of real WP ids.

    A spec author writes ``deps: none`` (or ``-``, ``n/a``, ``null``, ``[]``,
    or leaves it empty) to mean "no dependencies"; those sentinels are dropped
    instead of surfacing as an unknown-dependency ``CampaignDAGError`` (B6).
    Order is preserved and duplicates removed.
    """
    if isinstance(values, str):
        values = [p.strip() for p in values.split(",") if p.strip()]
    out: list[str] = []
    for value in (values or []):
        text = str(value).strip()
        if not text or text.lower() in _DEP_NONE_SENTINELS:
            continue
        if text not in out:
            out.append(text)
    return out


def _now_iso() -> str:
    return (datetime.now(timezone.utc).isoformat(timespec="seconds")
            .replace("+00:00", "Z"))


# --------------------------------------------------------------------------- #
# data models
# --------------------------------------------------------------------------- #

@dataclass
class WorkPackage:
    """One unit of a campaign: its files, ordering constraints and runtime
    state. The same model WP-8403 persists and WP-8404 renders."""

    wp_id: str
    title: str = ""
    description: str = ""
    target_files: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    mutex_groups: list[str] = field(default_factory=list)
    profile_tier: str = "worker_fast"
    thinking_level: str = ""
    test_command: str = ""
    status: WPStatus = "pending"
    checkpoint_id: str | None = None
    ratchet_id: str | None = None
    session_branch_id: str | None = None
    worktree_path: str | None = None
    worktree_branch: str | None = None
    handoff_brief: str = ""
    micro_facts: dict[str, Any] = field(default_factory=dict)
    repair_attempts: int = 0
    escalated: bool = False
    error: str | None = None
    changed_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "wp_id": self.wp_id,
            "title": self.title,
            "description": self.description,
            "target_files": list(self.target_files),
            "dependencies": list(self.dependencies),
            "mutex_groups": list(self.mutex_groups),
            "profile_tier": self.profile_tier,
            "thinking_level": self.thinking_level,
            "test_command": self.test_command,
            "status": self.status,
            "checkpoint_id": self.checkpoint_id,
            "ratchet_id": self.ratchet_id,
            "session_branch_id": self.session_branch_id,
            "worktree_path": self.worktree_path,
            "worktree_branch": self.worktree_branch,
            "handoff_brief": self.handoff_brief,
            "micro_facts": dict(self.micro_facts),
            "repair_attempts": int(self.repair_attempts),
            "escalated": bool(self.escalated),
            "error": self.error,
            "changed_files": list(self.changed_files),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorkPackage":
        if not isinstance(data, dict):
            raise CampaignError("a work package must be a mapping")
        wp_id = str(data.get("wp_id") or data.get("id") or "").strip()
        if not wp_id:
            raise CampaignError("a work package needs a wp_id")

        def _list(key: str) -> list[str]:
            raw = data.get(key) or []
            if isinstance(raw, str):
                raw = [p.strip() for p in raw.split(",") if p.strip()]
            return [str(p) for p in raw if str(p)]

        micro = data.get("micro_facts") or {}
        raw_mutex = data.get("mutex_groups")
        if raw_mutex in (None, ""):
            raw_mutex = data.get("mutexes", data.get("mutex"))
        if isinstance(raw_mutex, str):
            raw_mutex = [p.strip() for p in raw_mutex.split(",") if p.strip()]
        mutex_groups = [str(p) for p in (raw_mutex or []) if str(p)]
        return cls(
            wp_id=wp_id,
            title=str(data.get("title") or ""),
            description=str(data.get("description") or ""),
            target_files=_list("target_files"),
            dependencies=_normalise_deps(data.get("dependencies")
                                         or data.get("deps")),
            mutex_groups=mutex_groups,
            profile_tier=str(data.get("profile_tier") or "worker_fast"),
            thinking_level=str(data.get("thinking_level") or ""),
            test_command=str(data.get("test_command") or ""),
            status=_coerce_status(data.get("status")),
            checkpoint_id=data.get("checkpoint_id") or None,
            ratchet_id=data.get("ratchet_id") or None,
            session_branch_id=data.get("session_branch_id") or None,
            worktree_path=data.get("worktree_path") or None,
            worktree_branch=data.get("worktree_branch") or None,
            handoff_brief=str(data.get("handoff_brief") or ""),
            micro_facts=dict(micro) if isinstance(micro, dict) else {},
            repair_attempts=int(data.get("repair_attempts") or 0),
            escalated=bool(data.get("escalated") or False),
            error=data.get("error") or None,
            changed_files=_list("changed_files"),
        )


@dataclass
class CampaignPlan:
    """A validated campaign: goal, work packages, and serialisation locks.

    ``to_dict``/``from_dict`` round-trip the whole plan for WP-8403's JSON
    persistence; the round-trip is lossless for every field including the
    per-package runtime state.
    """

    campaign_id: str
    goal: str
    project_root: str
    is_git: bool = False
    use_worktrees: bool = False
    approved: bool = False
    work_packages: list[WorkPackage] = field(default_factory=list)
    mutex_locks: dict[str, list[str]] = field(default_factory=dict)
    max_cost: float | None = None
    max_minutes: float | None = None
    created_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    thinking_policy: dict[str, Any] = field(default_factory=dict)
    approved_commands: tuple[tuple[str, str], ...] = ()

    def acceptance_commands(self) -> dict[str, str]:
        # Old journals have no separate approval record. Freeze their plan
        # before handing any mutable WP to an executor.
        if self.approved_commands:
            return dict(self.approved_commands)
        return {w.wp_id: (str(w.test_command or "").strip()
                          if (w.micro_facts or {}).get("_test_command_explicit")
                          else "") for w in self.work_packages}

    def approve(self) -> "CampaignPlan":
        """Approve this plan (mirrors :func:`approve_plan`)."""
        self.approved_commands = tuple(self.acceptance_commands().items())
        self.approved = True
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "goal": self.goal,
            "project_root": self.project_root,
            "is_git": bool(self.is_git),
            "use_worktrees": bool(self.use_worktrees),
            "approved": bool(self.approved),
            "approved_commands": dict(self.approved_commands),
            "work_packages": [wp.to_dict() for wp in self.work_packages],
            "mutex_locks": {k: list(v) for k, v in self.mutex_locks.items()},
            "max_cost": self.max_cost,
            "max_minutes": self.max_minutes,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
            "thinking_policy": dict(self.thinking_policy),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CampaignPlan":
        if not isinstance(data, dict):
            raise CampaignError("a campaign plan must be a mapping")
        campaign_id = str(data.get("campaign_id") or "").strip()
        if not campaign_id:
            raise CampaignError("a campaign plan needs a campaign_id")
        wps = data.get("work_packages") or []
        locks = data.get("mutex_locks") or {}
        meta = data.get("metadata") or {}
        tpol = data.get("thinking_policy") or data.get("thinking_directive") or {}
        commands = data.get("approved_commands", {})
        if not isinstance(commands, dict) or any(
                not isinstance(cmd, str) for cmd in commands.values()):
            raise CampaignError("invalid approved acceptance commands")
        return cls(
            campaign_id=campaign_id,
            goal=str(data.get("goal") or ""),
            project_root=str(data.get("project_root") or ""),
            is_git=bool(data.get("is_git") or False),
            use_worktrees=bool(data.get("use_worktrees") or False),
            approved=bool(data.get("approved") or False),
            approved_commands=tuple(commands.items()),
            work_packages=[WorkPackage.from_dict(w) for w in wps],
            mutex_locks={str(k): [str(x) for x in v]
                         for k, v in locks.items()},
            max_cost=data.get("max_cost"),
            max_minutes=data.get("max_minutes"),
            created_at=str(data.get("created_at") or ""),
            metadata=dict(meta) if isinstance(meta, dict) else {},
            thinking_policy=dict(tpol) if isinstance(tpol, dict) else {},
        )


@dataclass
class HandoffContext:
    """A compact end-of-context handoff passed from a completed work package
    to its dependents, keeping KV-cache prefixes warm via ``session_refs``."""

    wp_id: str = ""
    brief: str = ""
    micro_facts: dict[str, Any] = field(default_factory=dict)
    session_refs: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "wp_id": self.wp_id,
            "brief": self.brief,
            "micro_facts": dict(self.micro_facts),
            "session_refs": list(self.session_refs),
            "changed_files": list(self.changed_files),
        }


@dataclass
class WPExecutionContext:
    """Everything one work-package executor call receives."""

    wp: WorkPackage
    root: Path                       # worktree path, or the project root
    ws: Any                          # VirtualWorkspace (apply=True)
    worktree_path: str = ""          # isolated worktree path (CAM-07), else ""
    index: Any = None
    cfg: Any = None
    handoffs: tuple[HandoffContext, ...] = ()
    blackboard: Any = None
    session_store: Any = None
    session_branch_id: str = ""
    campaign_session_id: str = ""
    thinking_decision: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# path / inference helpers
# --------------------------------------------------------------------------- #

def _is_gui_surface(rel: str) -> bool:
    """True for a GUI/frontend surface: ``pedacito/gui/``, a ``gui`` path
    component, or a frontend extension (``*.js``/``*.css``/``*.html``...)."""
    r = str(rel or "").replace("\\", "/").lower()
    if not r:
        return False
    if r.startswith("pedacito/gui/"):
        return True
    if _GUI_DIR_NAMES & set(r.split("/")):
        return True
    return Path(r).suffix.lower() in _FRONTEND_EXTS


def _resolve_target(index: Any, rel: str) -> str:
    """Resolve one target file spelling against the index; the raw spelling
    otherwise. Never raises."""
    text = str(rel or "").replace("\\", "/").strip()
    if not text:
        return ""
    if index is not None:
        resolver = getattr(index, "resolve_file", None)
        if callable(resolver):
            try:
                resolved = resolver(text)
                if resolved:
                    return resolved
            except Exception:
                pass
    return text


def _importers(index: Any, rel: str) -> set[str]:
    if index is None or not rel:
        return set()
    try:
        return set(index.importers_of(rel) or ())
    except Exception:
        return set()


def _callers_files(index: Any, rel: str) -> set[str]:
    """Files that call a symbol defined in `rel` (bounded, never raises)."""
    out: set[str] = set()
    if index is None or not rel:
        return out
    try:
        for chunk in index.top_level(rel):
            try:
                sure, approx = index.callers_ranked(chunk.qualname, rel)
            except Exception:
                continue
            for c in list(sure or ()) + list(approx or ()):
                f = getattr(c, "file", "")
                if f:
                    out.add(f)
    except Exception:
        pass
    return out


def _components(adj: dict[str, set[str]], ids: list[str]) -> list[list[str]]:
    """Connected components of an undirected adjacency dict (deterministic)."""
    seen: set[str] = set()
    components: list[list[str]] = []
    for node in sorted(ids):
        if node in seen:
            continue
        stack = [node]
        comp: list[str] = []
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            comp.append(cur)
            stack.extend(sorted(adj.get(cur, ())))
        components.append(sorted(comp))
    return components


def topological_order(wps: list[WorkPackage]) -> list[str]:
    """A deterministic dependency order of ``wp_id`` values, or
    :class:`CampaignDAGError` for duplicate ids, unknown dependencies or a
    cycle. Never loops infinitely."""
    ids = [wp.wp_id for wp in wps]
    seen: set[str] = set()
    duplicates: list[str] = []
    for wid in ids:
        if wid in seen and wid not in duplicates:
            duplicates.append(wid)
        seen.add(wid)
    if duplicates:
        raise CampaignDAGError("duplicate work-package id(s): "
                               + ", ".join(sorted(duplicates)))

    by_id = {wp.wp_id: wp for wp in wps}
    for wp in wps:
        for dep in wp.dependencies:
            if dep not in by_id:
                raise CampaignDAGError(
                    f"work package {wp.wp_id!r} depends on unknown {dep!r}")

    indegree = {wp.wp_id: 0 for wp in wps}
    children: dict[str, list[str]] = defaultdict(list)
    for wp in wps:
        for dep in wp.dependencies:
            if dep == wp.wp_id:
                continue
            indegree[wp.wp_id] += 1
            children[dep].append(wp.wp_id)
    # A self-dependency is a cycle regardless of the DAG.
    self_cycles = [wp.wp_id for wp in wps if wp.wp_id in wp.dependencies]
    if self_cycles:
        raise CampaignDAGError("work package depends on itself: "
                               + ", ".join(sorted(self_cycles)))

    ready = sorted(wid for wid, n in indegree.items() if n == 0)
    order: list[str] = []
    while ready:
        cur = ready.pop(0)
        order.append(cur)
        for child in children[cur]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
        ready.sort()
    if len(order) != len(wps):
        leftover = sorted(wid for wid, n in indegree.items() if n > 0)
        raise CampaignDAGError(
            "dependency cycle detected among work packages: "
            + ", ".join(leftover))
    return order


# --------------------------------------------------------------------------- #
# default tier / test command
# --------------------------------------------------------------------------- #

def default_profile_tier(wp: WorkPackage) -> str:
    """A sensible ``profile_tier`` for a package whose tier is unset."""
    if any(_is_gui_surface(f) for f in wp.target_files):
        return "worker_ui"
    coreish = any(
        "pedacito/" in str(f).replace("\\", "/").lower()
        for f in wp.target_files)
    return "worker_systems" if coreish else "worker_fast"


_JS_EXTS = frozenset({
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".html", ".htm",
})


def _detect_language(target_files: list[str], project_root: Path | None
                     ) -> str:
    """Best-effort project language from target files and root markers.

    Returns one of ``"js"``, ``"rust"``, ``"go"`` or ``"python"``. Rust/Go
    markers are unambiguous and win outright; JS/TS is signalled by JS-only
    targets; everything else is Python (a ``package.json`` *test script* is
    handled separately in :func:`default_test_command`).
    """
    exts = {Path(f).suffix.lower() for f in target_files if Path(f).suffix}
    if project_root is not None:
        try:
            if (project_root / "Cargo.toml").is_file():
                return "rust"
            if (project_root / "go.mod").is_file():
                return "go"
        except OSError:
            pass
    if exts & {".rs"}:
        return "rust"
    if exts & {".go"}:
        return "go"
    if exts & _JS_EXTS and not exts & {".py"}:
        return "js"
    return "python"


def _package_test_script(project_root: Path | None) -> bool:
    """True when ``project_root/package.json`` declares a ``test`` script."""
    if project_root is None:
        return False
    try:
        pkg_path = project_root / "package.json"
        if not pkg_path.is_file():
            return False
        import json
        data = json.loads(pkg_path.read_text(encoding="utf-8"))
        return bool((data.get("scripts") or {}).get("test"))
    except Exception:
        return False


# Directories and file shapes that mark a file as a test, for the bounded
# ``has_test_files`` probe (WP-8522 / BUG-005): an auto-defaulted test command
# must not be assigned (or claimed in the review packet) when the project has
# no test files on disk yet.
_TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__", "spec", "specs"})
_TEST_FILE_SUFFIXES = (
    ".test.js", ".test.jsx", ".test.ts", ".test.tsx",
    ".test.mjs", ".test.cjs", ".spec.js", ".spec.jsx",
    ".spec.ts", ".spec.tsx", ".spec.mjs", ".spec.cjs",
)
_SKIP_DIR_NAMES = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules",
    "__pycache__", ".pedacito", ".tox", ".nox", ".mypy_cache",
    ".pytest_cache", "dist", "build", "target", ".idea", ".vscode",
})


def has_test_files(root: Path | None, *, max_entries: int = 2000,
                   max_depth: int = 5) -> bool:
    """True when at least one test file exists on disk under `root`.

    Bounded and deterministic (entry + depth caps, vendored/cache dirs
    skipped). Detects pytest-style (``test_*.py`` / ``*_test.py``) and
    JS/TS-style (``*.test.*`` / ``*.spec.*``) test files, plus any source
    file directly inside a ``tests``/``test``/``__tests__``/``spec``
    directory. Returns ``False`` for a missing/None root (nothing to test).
    """
    if root is None:
        return False
    try:
        root = Path(root)
        if not root.is_dir():
            return False
    except OSError:
        return False
    seen = 0
    try:
        for current, dirs, files in os.walk(root):
            rel_parts = Path(current).relative_to(root).parts
            depth = len(rel_parts)
            dirs[:] = sorted(
                d for d in dirs
                if d not in _SKIP_DIR_NAMES and not d.startswith("."))
            if depth >= max_depth:
                dirs[:] = []
            seen += len(dirs) + len(files)
            in_test_dir = bool(set(rel_parts) & _TEST_DIR_NAMES)
            for name in files:
                low = name.lower()
                if low.endswith(_TEST_FILE_SUFFIXES):
                    return True
                if low.endswith(".py") and (low.startswith("test_")
                                            or low.endswith("_test.py")):
                    return True
                if in_test_dir and low.endswith(
                        (".py", ".js", ".jsx", ".ts", ".tsx", ".mjs",
                         ".cjs")):
                    return True
            if seen >= max_entries:
                return False
    except OSError:
        return False
    return False


def _test_path_key(path: Any) -> str:
    """A slash-normalised, ``./``-stripped key for deduplicating test paths.

    M3 / R-501: a WP's test command must never name the same test file twice.
    Two spellings of one file (``tests/test_x.py`` vs ``./tests/test_x.py``)
    collapse to one key so the command renders the file exactly once.
    """
    key = str(path or "").replace("\\", "/").strip()
    while key.startswith("./"):
        key = key[2:].lstrip("/")
    return key.strip("/")


def default_test_command(target_files, project_root=None) -> str:
    """A sensible per-language test command for a package's files.

    JS/TS projects get ``npm test`` (when ``package.json`` declares a ``test``
    script) or ``node --test``; Rust/Go projects get ``cargo test`` /
    ``go test ./...``; everything else gets a targeted pytest command like
    ``python -m pytest tests/test_campaign.py -x -q``.

    WP-8522 / BUG-005: an auto-defaulted JS/TS or pytest command is a guess
    that only makes sense when the project actually has test files on disk;
    with none, this returns ``""`` so a spurious ``npm test`` / ``node --test``
    / pytest run can never fail the WP (and the review packet marks the suite
    as honestly skipped).
    """
    from . import testlinks

    targets = [str(f).replace("\\", "/") for f in (target_files or [])
               if str(f).strip()]
    root = (Path(project_root).expanduser().resolve()
            if project_root is not None else None)
    lang = _detect_language(targets, root)

    if lang == "rust":
        return "cargo test"
    if lang == "go":
        return "go test ./..."
    if not has_test_files(root):
        return ""
    if lang == "js":
        return "npm test" if _package_test_script(root) else "node --test"
    # No Rust/Go/JS signal from the targets themselves: a package.json test
    # script still marks a JS/TS project (CAMPAIGN-02).
    if _package_test_script(root):
        return "npm test"

    test_files: list[str] = []
    for f in targets:
        rel = str(f).replace("\\", "/")
        is_test, stem, fam = testlinks.classify(rel)
        if fam != "py":
            continue
        if is_test and rel.endswith(".py"):
            test_files.append(rel)
        elif stem:
            test_files.append(f"tests/test_{stem}.py")
    # Deduplicate, preserving order and normalising ``./`` spellings so the
    # same file is never appended twice (M3 / R-501).
    seen: set[str] = set()
    uniq = [t for t in test_files
            if not (_test_path_key(t) in seen or seen.add(_test_path_key(t)))]
    if not uniq:
        return "python -m pytest -x -q"
    return "python -m pytest " + " ".join(uniq) + " -x -q"


# --------------------------------------------------------------------------- #
# dependency + mutex inference
# --------------------------------------------------------------------------- #

def infer_dependencies(wps: list[WorkPackage], index: Any
                        ) -> list[tuple[str, str]]:
    """Add index-backed dependencies to ``wps`` in place.

    A package *b* depends on a package *a* when one of *b*'s target files
    imports one of *a*'s target files, or calls a symbol *a* defines. Only
    adds edges; never removes the caller's explicit dependencies.

    Returns the inferred ``(dependent, dependency)`` edges, in declaration
    order, so :func:`plan_campaign` can break inferred cycles deterministically
    (CLI-12) without touching author-declared dependencies.
    """
    inferred: list[tuple[str, str]] = []
    if index is None:
        return inferred
    file_sets = {
        wp.wp_id: {_resolve_target(index, f) for f in wp.target_files} - {""}
        for wp in wps
    }
    for a in wps:
        for fa in sorted(file_sets[a.wp_id]):
            importers = _importers(index, fa)
            callers = _callers_files(index, fa)
            consumers = importers | callers
            for b in wps:
                if b.wp_id == a.wp_id:
                    continue
                if file_sets[b.wp_id] & consumers:
                    if a.wp_id not in b.dependencies:
                        b.dependencies.append(a.wp_id)
                        inferred.append((b.wp_id, a.wp_id))
    return inferred


# --------------------------------------------------------------------------- #
# deterministic file-based dependency inference (B5)
# --------------------------------------------------------------------------- #

# File shapes a numbered-goal item may spell out bare (``src/game.js``,
# ``package.json``, ``README.md``, ``.gitignore``...).
_FILE_TARGET_EXT_RE = re.compile(
    r"\.(?:js|jsx|ts|tsx|mjs|cjs|py|pyi|html?|css|scss|sass|less|json|md|"
    r"markdown|toml|ya?ml|txt|rst|rs|go|c|h|cpp|hpp|cc|hh|sh|sql|ini|cfg|"
    r"lock)$",
    re.IGNORECASE,
)
_KNOWN_BARE_TARGETS = frozenset({
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "tox.ini",
    "makefile", "dockerfile", ".gitignore", ".gitattributes", ".editorconfig",
    ".npmrc", ".prettierrc", "readme", "readme.md", "license", "license.md",
    "changelog.md", "tsconfig.json", "vite.config.js", "webpack.config.js",
})

# Source extensions used for test -> source module matching, in a deterministic
# order (extension-variant resolution prefers these in sequence).
_SOURCE_EXT_ORDER = (".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs", ".py")
_SOURCE_EXTS = frozenset(_SOURCE_EXT_ORDER)


def _norm_rel(path: Any) -> str:
    """Slash-normalise a path and strip leading ``./`` / ``/`` components."""
    r = str(path or "").replace("\\", "/").strip().strip("/")
    while r.startswith("./"):
        r = r[2:].lstrip("/")
    return r


def _looks_like_file_target(text: Any) -> str:
    """The bare file path spelled by ``text``, else ``""`` (B5).

    Turns a numbered-goal item like ``src/game.js`` or ``package.json`` into a
    real ``target_files`` entry so dependency inference has something to work
    with. Never matches free prose (multi-word or non-path text).
    """
    token = str(text or "").strip().strip("`'\"").replace("\\", "/")
    token = token.strip()
    while token.startswith("./"):
        token = token[2:].strip("/")
    if not token or any(c.isspace() for c in token) or token in (".", ".."):
        return ""
    low = token.lower()
    if low in _KNOWN_BARE_TARGETS:
        return token
    if "/" in token:
        name = token.rsplit("/", 1)[-1]
        if _FILE_TARGET_EXT_RE.search(name) or name.lower() in _KNOWN_BARE_TARGETS:
            return token
        return ""
    if _FILE_TARGET_EXT_RE.search(low):
        return token
    return ""


def _populate_file_targets(wps: list[WorkPackage]) -> None:
    """Assign ``target_files`` to file-scoped packages that came from a
    numbered-goal item (B5). A package with no targets whose title (or
    description) is a bare file path gets that path as its single target."""
    for wp in wps:
        if wp.target_files:
            continue
        for source in (wp.title, wp.description):
            target = _looks_like_file_target(source)
            if target:
                wp.target_files = [target]
                break


def _read_project_file(root: Path | None, rel: str, limit: int = 65536) -> str:
    """Bounded, best-effort read of ``root/rel`` (no traversal, never raises)."""
    if root is None:
        return ""
    rel = _norm_rel(rel)
    if not rel:
        return ""
    try:
        p = (root / rel).resolve()
        root_r = root.resolve()
        if p != root_r and root_r not in p.parents:
            return ""
    except OSError:
        return ""
    try:
        return p.read_bytes()[:limit].decode("utf-8", errors="replace")
    except OSError:
        return ""


def _imported_specifiers(content: str) -> list[str]:
    """Import specifier strings a JS/TS file uses (ESM, require, dynamic import)."""
    specs: list[str] = []
    pattern = re.compile(
        r"(?:from\s+|import\s*\(\s*|require\s*\(\s*)['\"]([^'\"]+)['\"]"
        r"|\bimport\s*['\"]([^'\"]+)['\"]")
    for m in pattern.finditer(content):
        spec = next((g for g in m.groups() if g is not None), "").strip()
        if spec and spec not in specs:
            specs.append(spec)
    return specs


def _join_path(base_dir: str, spec: str) -> str:
    """Resolve an import specifier relative to ``base_dir`` (no ``..`` escape)."""
    spec = str(spec or "").replace("\\", "/").strip()
    if spec.startswith("/"):
        return spec.strip("/")
    parts = ([base_dir] if base_dir else []) + spec.split("/")
    out: list[str] = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            if out:
                out.pop()
            continue
        out.append(part)
    return "/".join(out)


def _module_path_variants(path: str) -> list[str]:
    """Candidate owned-file paths for a bare import specifier (extension +
    ``index`` variants), in deterministic order."""
    path = _norm_rel(path)
    if not path:
        return []
    if Path(path).suffix.lower():
        return [path]
    return ([path] + [path + ext for ext in _SOURCE_EXT_ORDER]
            + [path + "/index.js", path + "/index.ts"])


def _imported_paths(rel: str, content: str) -> list[str]:
    """Normalised candidate file paths a JS/TS file imports (variants applied)."""
    base_dir = _norm_rel(rel).rsplit("/", 1)[0] if "/" in _norm_rel(rel) else ""
    out: list[str] = []
    seen: set[str] = set()
    for spec in _imported_specifiers(content):
        if spec.startswith((".", "/")):
            candidates = _module_path_variants(_join_path(base_dir, spec))
        elif "/" in spec:
            candidates = _module_path_variants(spec)
        else:
            continue  # bare package specifier (node_modules) -- skip
        for cand in candidates:
            key = _norm_rel(cand)
            if key and key not in seen:
                seen.add(key)
                out.append(key)
    return out


_SCRIPT_SRC_RE = re.compile(
    r"<script[^>]*\bsrc\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE)


def _html_script_srcs(content: str) -> list[str]:
    return [m.group(1).strip() for m in _SCRIPT_SRC_RE.finditer(content)]


def _test_module(rel: str) -> tuple[str, str] | None:
    """The ``(stem, ext)`` of the source module a test file tests, else None."""
    r = _norm_rel(rel)
    name = r.rsplit("/", 1)[-1]
    low = name.lower()
    m = re.match(r"^(.*?)(?:\.test|\.spec)(\.(?:js|jsx|ts|tsx|mjs|cjs))$", low)
    if m:
        return m.group(1), m.group(2)
    if low.startswith("test_") and low.endswith(".py"):
        return low[len("test_"):-3], ".py"
    if low.endswith("_test.py"):
        return low[:-8], ".py"
    return None


def _is_source_dir(path: str) -> bool:
    p = "/" + _norm_rel(path)
    return any(seg in p for seg in ("/src/", "/lib/", "/app/"))


def _text_references_path(text: str, path: str) -> bool:
    """True when ``text`` names ``path`` (full path, or bare filename token)."""
    t = str(text or "")
    norm = _norm_rel(path)
    if not norm:
        return False
    if norm in t:
        return True
    name = norm.rsplit("/", 1)[-1]
    return re.search(r"(?<![\w./-])" + re.escape(name) + r"(?![\w-])", t) \
        is not None


def infer_file_dependencies(wps: list[WorkPackage],
                            project_root: Path | str | None = None,
                            index: Any = None) -> list[tuple[str, str]]:
    """Add deterministic file-based dependencies to ``wps`` in place (B5).

    A numbered-goal plan (``1. index.html`` / ``2. src/game.js`` ...) has no
    index and no author-declared ``deps``, so :func:`infer_dependencies` cannot
    see its import graph. This infers edges directly from the file list and the
    files on disk:

    * a test file depends on the source module it tests (``tests/game.test.js``
      -> ``src/game.js``);
    * a file that ``import``/``require``s another owned file depends on it
      (``src/main.js`` -> ``src/game.js``);
    * an HTML entry depends on the script it loads (``index.html`` ->
      ``src/main.js``);
    * a package whose description names another package's file depends on it.

    Only adds edges (never removes), deduplicates against existing deps, and
    returns the inferred ``(dependent, dependency)`` edges in declaration order
    so :func:`plan_campaign` can break inferred cycles deterministically.
    """
    inferred: list[tuple[str, str]] = []
    root = Path(project_root).expanduser().resolve() if project_root else None

    owner: dict[str, str] = {}
    for wp in wps:
        for f in wp.target_files:
            key = _norm_rel(_resolve_target(index, f))
            if key and key not in owner:
                owner[key] = wp.wp_id
    if not owner:
        return inferred

    by_id = {wp.wp_id: wp for wp in wps}

    # (stem, ext) -> [(path, wp_id)] for test -> source matching.
    by_module: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for path, wid in owner.items():
        name = path.rsplit("/", 1)[-1]
        ext = Path(name).suffix.lower()
        if ext not in _SOURCE_EXTS:
            continue
        stem = name[:-len(ext)] if ext else name
        by_module[(stem.lower(), ext)].append((path, wid))

    def add(b_id: str, a_id: str) -> None:
        if not b_id or not a_id or b_id == a_id:
            return
        if (b_id, a_id) in inferred:
            return
        if a_id in by_id[b_id].dependencies:
            return
        by_id[b_id].dependencies.append(a_id)
        inferred.append((b_id, a_id))

    for wp in wps:
        for f in sorted(wp.target_files):
            rel = _norm_rel(_resolve_target(index, f))
            if not rel:
                continue
            # 1) test -> source module.
            tm = _test_module(rel)
            if tm:
                matches = by_module.get((tm[0].lower(), tm[1])) or []
                if matches:
                    matches = sorted(
                        matches, key=lambda p: (0 if _is_source_dir(p[0])
                                                else 1, p[0]))
                    add(wp.wp_id, matches[0][1])
            # 2) import relationships from the file's own content.
            content = _read_project_file(root, rel)
            if not content:
                continue
            for cand in _imported_paths(rel, content):
                a_id = owner.get(cand)
                if a_id:
                    add(wp.wp_id, a_id)
            # 3) HTML entry -> script src.
            if rel.lower().endswith((".html", ".htm")):
                base_dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
                for src in _html_script_srcs(content):
                    for cand in _module_path_variants(_join_path(base_dir, src)):
                        a_id = owner.get(_norm_rel(cand))
                        if a_id:
                            add(wp.wp_id, a_id)

    # 4) explicit file references in descriptions.
    for b in wps:
        text = f"{b.title}\n{b.description}"
        for path, a_id in sorted(owner.items(), key=lambda kv: kv[0]):
            if a_id == b.wp_id:
                continue
            if _text_references_path(text, path):
                add(b.wp_id, a_id)

    return inferred


def _break_inferred_cycles(
    wps: list[WorkPackage],
    inferred: list[tuple[str, str]],
    explicit_deps: dict[str, list[str]],
) -> tuple[dict[str, list[str]], list[str]]:
    """Drop index-inferred back-edges that would close a cycle (CLI-12).

    Explicit (author-declared) dependencies are never touched: a cycle among
    them still raises :class:`CampaignDAGError` in :func:`topological_order`.
    Inferred edges are added in declaration order; an edge that is already
    implied transitively, or that merely reverses an explicitly declared
    chain, is skipped silently (B-16: a strictly linear declared chain must
    not emit cycle warnings for redundant shared-file overlaps). Only a
    genuine mutual cycle between *inferred* edges is dropped with a warning.
    The overlapping packages remain serialised through ``mutex_locks``, so
    correctness is preserved without aborting the plan with exit 2.
    """
    deps: dict[str, list[str]] = {
        wp.wp_id: list(explicit_deps.get(wp.wp_id, ())) for wp in wps
    }
    # The declared-only graph, frozen before any inferred edge is added: a
    # back-edge against THIS graph is a redundant reversal of the author's
    # ordering, not a cycle worth warning about (B-16).
    explicit_graph: dict[str, list[str]] = {
        wid: list(edges) for wid, edges in deps.items()
    }
    warnings: list[str] = []

    def reaches(start: str, target: str,
                graph: dict[str, list[str]] | None = None) -> bool:
        """True when `start` already (transitively) depends on `target`."""
        graph = deps if graph is None else graph
        seen: set[str] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            if cur == target:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(graph.get(cur, ()))
        return False

    for b_id, a_id in inferred:
        if b_id not in deps or a_id not in deps:
            continue
        if a_id in deps[b_id]:
            continue
        if reaches(b_id, a_id):
            # Redundant transitive edge: the ordering already holds.
            continue
        if reaches(a_id, b_id):
            if reaches(a_id, b_id, explicit_graph):
                # B-16: the declared chain already serialises these packages;
                # the inferred reverse edge is noise, not a cycle.
                continue
            warnings.append(
                f"dropped index-inferred dependency {b_id} -> {a_id}: it would "
                "close a cycle; the packages remain serialised via "
                "mutex_locks")
            continue
        deps[b_id].append(a_id)
    return deps, warnings


def compute_mutex_locks(wps: list[WorkPackage], index: Any
                        ) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """(mutex_locks, wp_groups) for ``wps``.

    Two packages are serialised together when they share a target file, when
    one package's index impact (importers + callers) overlaps another's target
    files, or when both touch a GUI/frontend surface. Returns the ``mutex_locks``
    map (group name -> ordered wp ids) and the per-package group list.
    """
    ids = [wp.wp_id for wp in wps]
    file_sets: dict[str, set[str]] = {}
    gui_wps: set[str] = set()
    for wp in wps:
        files = {_resolve_target(index, f) for f in wp.target_files} - {""}
        file_sets[wp.wp_id] = files
        if any(_is_gui_surface(f) for f in wp.target_files):
            gui_wps.add(wp.wp_id)

    impact: dict[str, set[str]] = {}
    for wp in wps:
        imp = set(file_sets[wp.wp_id])
        for f in sorted(file_sets[wp.wp_id]):
            imp |= _importers(index, f) | _callers_files(index, f)
        impact[wp.wp_id] = imp

    adj: dict[str, set[str]] = {wid: set() for wid in ids}
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            a, b = ids[i], ids[j]
            conflict = bool(file_sets[a] & file_sets[b])
            conflict = conflict or bool(impact[a] & file_sets[b])
            conflict = conflict or bool(impact[b] & file_sets[a])
            if a in gui_wps and b in gui_wps:
                conflict = True
            if conflict:
                adj[a].add(b)
                adj[b].add(a)

    mutex_locks: dict[str, list[str]] = {}
    wp_groups: dict[str, list[str]] = {wid: [] for wid in ids}
    seq = 0
    for comp in _components(adj, ids):
        if len(comp) < 2:
            continue
        seq += 1
        name = "gui" if any(wid in gui_wps for wid in comp) else f"mutex-{seq}"
        mutex_locks[name] = sorted(comp)
        for wid in comp:
            wp_groups[wid].append(name)
    return mutex_locks, wp_groups


# --------------------------------------------------------------------------- #
# planner
# --------------------------------------------------------------------------- #

def _coerce_wp(raw: Any) -> WorkPackage:
    if isinstance(raw, WorkPackage):
        wp = WorkPackage(**raw.to_dict())
    elif isinstance(raw, dict):
        wp = WorkPackage.from_dict(raw)
    else:
        raise CampaignError(f"cannot interpret work package: {raw!r}")
    # CLI-12: remember when the *spec* explicitly supplied a profile_tier (or a
    # `tier` alias) so ``plan_campaign`` preserves it instead of overwriting it
    # with the auto-default (e.g. "worker_ui" for a GUI package).
    if isinstance(raw, dict) and ("profile_tier" in raw or "tier" in raw):
        if not isinstance(wp.micro_facts, dict):
            wp.micro_facts = {}
        wp.micro_facts["_profile_tier_explicit"] = True
    return wp


# --------------------------------------------------------------------------- #
# Markdown/text campaign spec parsing (BUG-005)
# --------------------------------------------------------------------------- #

_SPEC_TOP_HEADING_RE = re.compile(r"^#\s+(.+?)\s*#*\s*$")
# B-15: a `# goal: Make ...` heading (or a plain `goal: ...` first line) must
# not keep its literal `goal:` prefix -- the report printer adds its own.
_SPEC_GOAL_PREFIX_RE = re.compile(r"^goal\s*:\s*", re.IGNORECASE)
_SPEC_HEADING_RE = re.compile(r"^(#{2,6})\s+(.+?)\s*#*\s*$")
_SPEC_TASK_RE = re.compile(r"^\s*[-*+]\s+\[[ xX]\]\s+(.+?)\s*$")
_SPEC_WP_ID_RE = re.compile(
    r"^((?:WP|wp|Wp|TASK|Task|task|STEP|Step|step)[-_ ]?[A-Za-z0-9]"
    r"[A-Za-z0-9_.-]*)\s*[:\-\u2013\u2014]\s*(.+)$")
_SPEC_KEY_RE = re.compile(
    r"^\s*(files?|targets?|target_files?|deps?|depends(?:\s*on)?|dependencies"
    r"|mutex(?:_?groups?|es)?"
    r"|tier|profile(?:\s*tier)?|thinking(?:_level)?|tests?|test_command|verify)"
    r"\s*[:=]\s*(.*)$",
    re.IGNORECASE)
_SPEC_BULLET_PREFIX_RE = re.compile(r"^\s*[-*+]\s+")


def _spec_split_list(text: str) -> list[str]:
    return [part for part in re.split(r"[,\s]+", str(text or "").strip())
            if part]


def _spec_new_wp(order: int, raw_title: str) -> dict[str, Any]:
    title = " ".join(str(raw_title or "").split())
    wp_id = f"WP-{order}"
    match = _SPEC_WP_ID_RE.match(title)
    if match:
        wp_id = match.group(1).strip()
        title = match.group(2).strip()
    else:
        lead = _strip_leading_wp_id(title)
        if lead is not None:
            wp_id, title = lead
    return {"wp_id": wp_id, "title": title or wp_id, "description": ""}


# A heading that already leads with its own id but uses a bare space separator
# (``WP-1 Fix ...``) -- the canonical ``_SPEC_WP_ID_RE`` requires a colon or
# hyphen, so this covers the space-only spelling (L3 / R-501).
_SPEC_WP_ID_SPACE_RE = re.compile(
    r"^(?P<id>(?:WP|wp|Wp|TASK|Task|task|STEP|Step|step)[-_ ]?"
    r"[A-Za-z0-9][A-Za-z0-9_.-]*)\s+(?P<rest>\S.*)$")


def _strip_leading_wp_id(title: str) -> tuple[str, str] | None:
    """``(wp_id, title)`` when a heading already leads with its own id followed
    by a bare space, else ``None``.

    L3 / R-501: a ``## WP-1 Fix ...`` heading would otherwise keep ``WP-1`` in
    the title and render as ``WP-1 WP-1 Fix ...``. The id must contain a digit
    so free prose like ``WordPress plugin`` is never mistaken for an id.
    """
    text = str(title or "").strip()
    if not text:
        return None
    m = _SPEC_WP_ID_SPACE_RE.match(text)
    if not m:
        return None
    wid = m.group("id").strip()
    rest = m.group("rest").strip()
    if not rest or not any(ch.isdigit() for ch in wid):
        return None
    return wid, rest


def _spec_apply_key(wp: dict[str, Any], key: str, value: str) -> None:
    low = key.lower()
    if low.startswith(("file", "target")):
        wp.setdefault("target_files", []).extend(_spec_split_list(value))
    elif low.startswith("dep"):
        wp.setdefault("dependencies", []).extend(
            _normalise_deps(_spec_split_list(value)))
    elif low.startswith("mutex"):
        wp.setdefault("mutex_groups", []).extend(
            p for p in re.split(r"[,\s]+", str(value or "").strip()) if p)
    elif low == "tier" or low.startswith("profile"):
        wp["profile_tier"] = " ".join(value.split())
    elif low.startswith("thinking"):
        wp["thinking_level"] = value.strip().lower()
    elif low.startswith("test") or low == "verify":
        wp["test_command"] = value.strip()


def _spec_finalize_description(wp: dict[str, Any],
                               lines: list[str]) -> None:
    """Trim blank edges off the accumulated body lines and store them as the
    package's ``description`` -- Markdown specs must carry their requirements,
    not drop them (BUG-005)."""
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return
    description = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if description:
        wp["description"] = description


def parse_spec(spec_text: str) -> tuple[str, list[dict[str, Any]]]:
    """Parse a Markdown/text campaign spec into ``(goal, work_packages)``.

    Accepts an optional ``# goal`` heading, then ``## WP-N: Title`` headings
    (or ``- [ ] task`` items). Under each work-package heading, recognised
    metadata directives (``files:`` / ``deps:`` / ``depends on:`` /
    ``mutex:`` / ``mutexes:`` / ``tier:`` / ``profile:`` / ``tests:`` /
    ``test:`` / ``verify:``) are parsed into their fields, and every
    remaining body line (paragraphs,
    bullet requirements, acceptance criteria) is accumulated into the
    package's ``description``.
    """
    goal = ""
    work_packages: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    description_lines: list[str] = []

    for line in str(spec_text or "").splitlines():
        top = _SPEC_TOP_HEADING_RE.match(line)
        if top and not goal:
            goal = _SPEC_GOAL_PREFIX_RE.sub("", top.group(1).strip()).strip()
            continue
        heading = _SPEC_HEADING_RE.match(line)
        task = _SPEC_TASK_RE.match(line)
        if heading or task:
            if current is not None:
                _spec_finalize_description(current, description_lines)
            title = (heading.group(2) if heading else task.group(1)).strip()
            current = _spec_new_wp(len(work_packages) + 1, title)
            work_packages.append(current)
            description_lines = []
            continue
        if current is None:
            if line.strip() and not goal:
                goal = _SPEC_GOAL_PREFIX_RE.sub("", line.strip()).strip()
            continue
        key = _SPEC_KEY_RE.match(_SPEC_BULLET_PREFIX_RE.sub("", line))
        if key:
            _spec_apply_key(current, key.group(1), key.group(2))
            continue
        # Any other non-directive line is requirement prose.
        description_lines.append(line)

    if current is not None:
        _spec_finalize_description(current, description_lines)
    if not goal and work_packages:
        goal = str(work_packages[0].get("title") or "")
    return goal, work_packages


# --------------------------------------------------------------------------- #
# freeform goal decomposition (WP-8522 / BUG-003)
# --------------------------------------------------------------------------- #

_PHASE_NUM_RE = re.compile(
    r"^\s*(?:\d+|[ivxlcdm]+)\s*[.)]\s+(.+?)\s*$", re.IGNORECASE)
_PHASE_BULLET_RE = re.compile(r"^\s*[-*+]\s+(.+?)\s*$")
_PHASE_WP_RE = re.compile(
    r"^\s*(?:WP|wp|Wp|TASK|Task|task|STEP|Step|step)[-_ ]?\d+"
    r"\s*[:\-\u2013\u2014]\s*(.+?)\s*$")
_TITLE_CAP = 100


def _cap_title(text: str, cap: int = _TITLE_CAP) -> str:
    """A single-line title, collapsed and cleanly capped (never a raw
    multi-paragraph dump)."""
    title = " ".join(str(text or "").split())
    if len(title) <= cap:
        return title
    return title[: max(0, cap - 3)].rstrip() + "..."


def _freeform_phase_title(text: str) -> str:
    """A concise title for one freeform phase: the first sentence of its first
    line, capped. Never a 950-char raw prompt dumped into ``wp.title``."""
    first = next((ln.strip() for ln in str(text or "").splitlines()
                  if ln.strip()), "")
    if not first:
        return ""
    m = re.search(r"(?<=[.!?])\s+(?=\S)", first)
    if m and m.start() > 8:
        first = first[:m.start()]
    return _cap_title(first)


# Freeform deliverable splitting (C4-M6). A spec-less goal that clearly lists
# several deliverables -- semicolon-separated clauses, or one prose sentence
# naming distinct file targets -- becomes one package per deliverable (each
# carrying the file targets it names so ``infer_file_dependencies`` can wire a
# real DAG) instead of collapsing into a single monolithic package. A single
# simple clause is left alone so existing single-WP behaviour is unchanged.

_FREEFORM_FILE_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./\-]*")

_FREEFORM_ACTION_VERBS = frozenset({
    "add", "apply", "build", "create", "define", "disable", "document",
    "draw", "enable", "expose", "extract", "fix", "handle", "implement",
    "include", "introduce", "migrate", "port", "refactor", "remove",
    "rename", "render", "replace", "rewrite", "set", "support", "test",
    "update", "upgrade", "wire", "write",
})

_FREEFORM_LEAD_CONJ_RE = re.compile(
    r"^(?:and|then|also|finally|plus|next)\b\s*", re.IGNORECASE)


def _freeform_file_targets(text: str) -> list[str]:
    """File paths a freeform clause names (deduplicated, order-preserving).

    Only tokens that look like a path or a known bare target (``README.md``,
    ``package.json``, ``src/hud.js`` ...) count, so ordinary prose words are
    ignored. Trailing sentence punctuation is stripped.
    """
    out: list[str] = []
    for token in _FREEFORM_FILE_TOKEN_RE.findall(str(text or "")):
        token = token.rstrip(".,;:!?()")
        low = token.lower()
        if low in _KNOWN_BARE_TARGETS or _FILE_TARGET_EXT_RE.search(low):
            norm = _norm_rel(token)
            if norm and norm not in out:
                out.append(norm)
    return out


def _freeform_looks_like_deliverable(clause: str) -> bool:
    """True when a clause reads as an independent deliverable: it names a file
    target, or leads with a common action verb (after stripping a conjunction)."""
    c = _FREEFORM_LEAD_CONJ_RE.sub("", str(clause or "").strip()).strip()
    if not c:
        return False
    if _freeform_file_targets(c):
        return True
    first = c.split(None, 1)[0].lower()
    return first in _FREEFORM_ACTION_VERBS


def _freeform_semicolon_clauses(text: str) -> list[str] | None:
    """Split a goal into semicolon-separated deliverable clauses, or ``None``
    when it is not clearly a multi-deliverable list (fewer than two
    deliverable-like clauses)."""
    parts = [p.strip() for p in re.split(r"[;\uFF1B]", str(text or ""))
             if p.strip()]
    if len(parts) < 2:
        return None
    if sum(1 for p in parts if _freeform_looks_like_deliverable(p)) < 2:
        return None
    return parts


def _freeform_sentence_clauses(text: str) -> list[str] | None:
    """Split a single prose sentence that names at least two distinct file
    targets into deliverable clauses (split on ``, and`` / `` then`` / bare
    `` and`` / `` also`` ...), or ``None`` when it does not clearly list
    distinct file-scoped deliverables."""
    if len(_freeform_file_targets(text)) < 2:
        return None
    parts = [p.strip() for p in re.split(
        r",\s*(?:and\s+|then\s+|also\s+)?|\s+(?:and|then|also)\s+",
        str(text or "")) if p.strip()]
    if len(parts) < 2:
        return None
    if sum(1 for p in parts if _freeform_looks_like_deliverable(p)) < 2:
        return None
    return parts


def _decompose_freeform_goal(goal: str) -> list[dict[str, Any]]:
    """Turn a freeform multi-step goal (no ``--spec``, no explicit
    ``work_packages``) into structured ``WorkPackage`` dicts.

    Clear numbered (``1. ...`` / ``1) ...`` / roman) or bulleted (``- ...``)
    or ``WP-N: ...`` phases become one package each with a concise title and a
    full description; a single prose paragraph becomes one package whose title
    is the first sentence (capped) and whose description is the full goal.
    """
    text = str(goal or "").strip()
    if not text:
        return []
    lines = [ln.rstrip() for ln in text.splitlines()]
    phases: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    body: list[str] = []

    def flush() -> None:
        nonlocal current, body
        if current is None:
            return
        if body:
            description = re.sub(r"\n{3,}", "\n\n",
                                 "\n".join(body)).strip()
        else:
            description = ""
        current["description"] = description or current["title"]
        phases.append(current)
        current = None
        body = []

    def start(title: str) -> None:
        nonlocal current
        flush()
        current = {
            "wp_id": "",
            "title": _cap_title(title),
            "description": "",
        }

    for line in lines:
        stripped = line.strip()
        if not stripped:
            if current is not None:
                body.append(line)
            continue
        m = (_PHASE_NUM_RE.match(stripped) or _PHASE_BULLET_RE.match(stripped)
             or _PHASE_WP_RE.match(stripped))
        if m:
            start(m.group(1))
            continue
        if current is not None:
            body.append(line)

    flush()

    if not phases:
        # C4-M6: a spec-less goal that clearly lists several deliverables
        # (semicolon-separated clauses, or one sentence naming distinct file
        # targets) becomes one package per deliverable, each carrying the file
        # targets it names so dependency inference can wire a real DAG.
        clauses = (_freeform_semicolon_clauses(text)
                   or _freeform_sentence_clauses(text))
        if clauses:
            out = []
            for i, clause in enumerate(clauses, 1):
                title = _cap_title(clause)
                out.append({
                    "wp_id": f"WP-{i}",
                    "title": title,
                    "description": clause,
                    "target_files": _freeform_file_targets(clause),
                })
            return out
        # A single prose paragraph: one package, first-sentence title, full
        # goal as the description.
        title = _freeform_phase_title(text) or _cap_title(text)
        return [{
            "wp_id": "WP-1",
            "title": title,
            "description": text,
        }]

    # Assign sequential ids (preserving an explicit WP-N when the first phase
    # carries one).
    out: list[dict[str, Any]] = []
    for i, phase in enumerate(phases, 1):
        phase["wp_id"] = phase.get("wp_id") or f"WP-{i}"
        out.append(phase)
    return out


def _is_monolithic_freeform(wps: list[Any], goal: str) -> bool:
    """True when ``wps`` is the single-WP freeform dump the CLI/cockpit
    synthesizes for a spec-less goal: ``{"wp_id": "WP-1", "title": <goal>}``
    with no description, targets, dependencies or test command. Decompose it
    into structured packages instead of carrying the raw goal in the title."""
    g = " ".join(str(goal or "").split())
    if not g or len(wps) != 1:
        return False
    wp = wps[0]
    if isinstance(wp, WorkPackage):
        title = " ".join(str(wp.title or "").split())
        has_body = bool(wp.description or wp.target_files or wp.dependencies
                        or wp.test_command or wp.mutex_groups)
        return title == g and not has_body
    if isinstance(wp, dict):
        title = " ".join(str(wp.get("title") or "").split())
        has_body = bool(wp.get("description") or wp.get("target_files")
                        or wp.get("targets") or wp.get("dependencies")
                        or wp.get("deps") or wp.get("test_command"))
        return title == g and not has_body
    return False


def plan_campaign(
    goal: str,
    work_packages: list[WorkPackage | dict[str, Any]],
    *,
    project_root: Path | str | None = None,
    index: Any = None,
    cfg: Any = None,
    campaign_id: str = "",
    use_worktrees: bool = True,
    max_cost: float | None = None,
    max_minutes: float | None = None,
    metadata: dict[str, Any] | None = None,
    is_git: bool | None = None,
    spec_text: str | None = None,
) -> CampaignPlan:
    """Plan a campaign: coerce packages, infer dependencies and mutex locks
    from the index, validate the DAG, and assign default tiers/test commands.

    ``spec_text`` (optional) is a Markdown/text campaign spec parsed via
    :func:`parse_spec` when no explicit ``goal`` / ``work_packages`` are
    supplied (WP-8515's GUI ``/api/campaign/plan`` ``spec`` parameter). When
    ``goal`` is empty and/or ``work_packages`` is empty, the spec fills them
    in; explicit arguments always win, so existing callers are unaffected.

    The returned plan is **not approved**: ``approved`` is ``False`` and the
    runner refuses to execute it until :func:`approve_plan` is called.
    """
    if spec_text is not None and str(spec_text).strip():
        spec_goal, spec_wps = parse_spec(str(spec_text))
        if not goal:
            goal = spec_goal
        if not work_packages:
            work_packages = spec_wps

    # WP-8522 / BUG-003: a freeform goal with no spec and no explicit work
    # packages is decomposed into structured packages (numbered/bulleted/WP-N
    # phases, or one prose package) instead of being dropped into a single
    # 950-char ``wp.title`` (or an empty plan). This also catches the
    # monolithic ``{"wp_id": "WP-1", "title": goal}`` the CLI/cockpit
    # synthesize for a spec-less goal.
    freeform = False
    if not work_packages and str(goal or "").strip():
        decomposed = _decompose_freeform_goal(str(goal))
        if decomposed:
            work_packages = decomposed
            freeform = True
    elif _is_monolithic_freeform(list(work_packages), str(goal or "")):
        decomposed = _decompose_freeform_goal(str(goal))
        if decomposed:
            work_packages = decomposed
            freeform = True

    root = Path(project_root).expanduser().resolve() if project_root \
        else Path.cwd().resolve()
    wps = [_coerce_wp(w) for w in work_packages]

    # B5: a numbered-goal plan's items are bare file paths; give each such
    # package a real ``target_files`` so dependency inference has something to
    # work with (the deterministic list->WP converter produces no targets).
    _populate_file_targets(wps)

    if is_git is None:
        try:
            from . import gitinfo
            is_git = bool(gitinfo.is_repo(root))
        except Exception:
            is_git = False

    # WP-8522 / BUG-003: never record ``use_worktrees: true`` in a non-git
    # directory (worktree isolation requires git).
    use_worktrees = bool(use_worktrees) and bool(is_git)

    # Snapshot author-declared dependencies BEFORE inference so the cycle
    # breaker (CLI-12) can tell them apart from index-inferred back-edges.
    explicit_deps = {wp.wp_id: list(wp.dependencies) for wp in wps}

    inferred = infer_dependencies(wps, index) or []
    inferred = list(inferred) + list(infer_file_dependencies(
        wps, project_root=root, index=index) or [])
    # R8-NEW-12: remember author-declared mutex_groups from the spec BEFORE
    # inference; the normalisation loop below used to overwrite them with
    # only the inferred groups (silently discarding `["shared"]` to `[]`).
    explicit_groups = {
        wp.wp_id: list(dict.fromkeys(
            str(g).strip() for g in (wp.mutex_groups or ()) if str(g).strip()))
        for wp in wps
    }
    mutex_locks, wp_groups = compute_mutex_locks(wps, index)
    mutex_locks = {k: list(v) for k, v in mutex_locks.items()}
    wp_groups = {k: list(v) for k, v in wp_groups.items()}
    explicit_lock_members: dict[str, list[str]] = {}
    for wp in wps:
        for group in explicit_groups.get(wp.wp_id, ()):  # explicit author groups
            explicit_lock_members.setdefault(group, [])
            if wp.wp_id not in explicit_lock_members[group]:
                explicit_lock_members[group].append(wp.wp_id)
    for group, members in explicit_lock_members.items():
        merged = sorted(set(mutex_locks.get(group, ())) | set(members))
        if merged:
            mutex_locks[group] = merged
        for wid in merged:
            wp_groups.setdefault(wid, [])
            if group not in wp_groups[wid]:
                wp_groups[wid].append(group)

    dag_warnings: list[str] = []
    if inferred:
        deps, dag_warnings = _break_inferred_cycles(wps, inferred,
                                                    explicit_deps)
        for wp in wps:
            wp.dependencies = list(deps.get(wp.wp_id, ()))

    for wp in wps:
        # Record whether the test command was author-declared (CLI-11): only
        # explicit commands are run deterministically by the runner -- the
        # auto-default is a hint, not a mandate.
        explicit_test = bool(wp.test_command)
        # CLI-12: preserve an explicitly supplied profile_tier (e.g. "worker_fast"
        # from a campaign spec) instead of overwriting it with the auto-default
        # ("worker_ui" for a GUI package). Only an unset/auto tier is replaced.
        explicit_tier = bool((wp.micro_facts or {}).get("_profile_tier_explicit"))
        if not explicit_tier and (not wp.profile_tier
                                  or wp.profile_tier == "worker_fast"):
            wp.profile_tier = default_profile_tier(wp)
        if not wp.test_command:
            wp.test_command = default_test_command(wp.target_files,
                                                   project_root=root)
        wp.mutex_groups = list(dict.fromkeys([
            *explicit_groups.get(wp.wp_id, ()),
            *wp_groups.get(wp.wp_id, ()),
        ]))
        if explicit_test:
            if not isinstance(wp.micro_facts, dict):
                wp.micro_facts = {}
            wp.micro_facts["_test_command_explicit"] = True

    # WP-8603a: parse natural-language thinking directives from goal/spec and
    # assign per-WP thinking levels when orchestrator overrides are allowed.
    from . import thinking as thinking_mod
    directive_text = "\n".join(p for p in (goal, spec_text or "") if p)
    directive = thinking_mod.parse_thinking_directive(directive_text)
    thinking_policy_dict = directive.to_dict() if directive.has_overrides else {}
    allow_override = (
        True if cfg is None
        else bool(getattr(cfg, "allow_orchestrator_thinking_override", True))
    )
    thinking_decisions: dict[str, dict[str, Any]] = {}
    if allow_override:
        for wp in wps:
            if wp.thinking_level:
                dec = resolve_wp_thinking_decision(wp, None, cfg)
                wp.thinking_level = dec["effective_level"]
                thinking_decisions[wp.wp_id] = _thinking_decision_dict(dec)
                continue
            worker_cfg = _resolve_wp_worker_cfg(cfg, wp) or cfg
            spec = None
            if worker_cfg is not None:
                raw_m = str(getattr(worker_cfg, "model", "") or "")
                clean_m, _ = thinking_mod.parse_inline_thinking(raw_m)
                spec = thinking_mod.resolve_thinking_spec(
                    clean_m or raw_m,
                    base_url=str(getattr(worker_cfg, "base_url", "") or ""),
                    provider=str(getattr(worker_cfg, "provider", "") or ""),
                    server_kind=str(getattr(worker_cfg, "server_kind", "") or ""),
                    cfg=worker_cfg,
                )
            dec = thinking_mod.resolve_orchestrator_thinking(
                cfg,
                task_text=f"{wp.title}\n{wp.description}".strip(),
                directive=directive,
                spec=spec,
                profile_tier=wp.profile_tier,
                category=_classify_wp_thinking_category(wp),
            )
            thinking_decisions[wp.wp_id] = _thinking_decision_dict(dec)
            if dec.source in ("user_directive", "orchestrator_policy"):
                wp.thinking_level = dec.effective_level

    # Validate the DAG (duplicate ids, unknown deps, cycles) before returning.
    topological_order(wps)

    meta = dict(metadata or {})
    if thinking_decisions:
        meta["thinking_decisions"] = thinking_decisions
    if dag_warnings:
        meta.setdefault("dag_warnings", []).extend(dag_warnings)
    if freeform:
        meta.setdefault(
            "spec_hint",
            "this plan was decomposed from a freeform goal; for a multi-"
            "package campaign with explicit dependencies, pass --spec "
            "<file> (or explicit work_packages) so each package carries its "
            "own target files and ordering.")

    # CAM-06: warn at plan time when the repository is currently checked out on
    # a protected branch, so the operator branches off before running.
    if is_git:
        branch = _git_current_branch(root)
        if branch in ("main", "master"):
            meta.setdefault(
                "branch_warning",
                f"this repository is currently checked out on protected "
                f"branch {branch!r}; run `git checkout -b <feature-branch>` "
                f"before running the campaign")

    plan = CampaignPlan(
        campaign_id=campaign_id or f"camp_{uuid.uuid4().hex[:16]}",
        goal=str(goal or ""),
        project_root=str(root),
        is_git=bool(is_git),
        use_worktrees=bool(use_worktrees),
        approved=False,
        work_packages=wps,
        mutex_locks=mutex_locks,
        max_cost=max_cost,
        max_minutes=max_minutes,
        created_at=_now_iso(),
        metadata=meta,
        thinking_policy=thinking_policy_dict,
    )
    return plan


class _RootStateLock:
    """Reader/writer lock guarding the campaign project working tree.

    Root checkpoints and git merges mutate the project tree and take this lock
    exclusively. Worktree creation only inspects the root (its refuse-dirty
    check) and registers a new worktree, so parallel WPs create worktrees
    concurrently through ``shared()`` -- but never while a checkpoint/merge is
    in flight. Writers are preferred so merges cannot starve behind a steady
    stream of new worktree creations.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer: int | None = None
        self._write_depth = 0
        self._writer_read_depth = 0
        self._waiting_writers = 0

    def _acquire_write(self) -> None:
        tid = threading.get_ident()
        with self._cond:
            if self._writer == tid:
                self._write_depth += 1
                return
            self._waiting_writers += 1
            try:
                while self._writer is not None or self._readers:
                    self._cond.wait()
            finally:
                self._waiting_writers -= 1
            self._writer = tid
            self._write_depth = 1

    def _release_write(self) -> None:
        with self._cond:
            self._write_depth -= 1
            if self._write_depth == 0:
                self._writer = None
                self._cond.notify_all()

    def _acquire_read(self) -> None:
        tid = threading.get_ident()
        with self._cond:
            if self._writer == tid:
                self._writer_read_depth += 1
                return
            while self._writer is not None or self._waiting_writers:
                self._cond.wait()
            self._readers += 1

    def _release_read(self) -> None:
        tid = threading.get_ident()
        with self._cond:
            if self._writer == tid and self._writer_read_depth:
                self._writer_read_depth -= 1
                return
            self._readers -= 1
            if self._readers == 0:
                self._cond.notify_all()

    # Default context-manager use is exclusive, matching the prior RLock
    # semantics for checkpoint/merge callers.
    def __enter__(self) -> _RootStateLock:
        self._acquire_write()
        return self

    def __exit__(self, *exc: object) -> bool:
        self._release_write()
        return False

    def shared(self) -> _RootStateReadGuard:
        return _RootStateReadGuard(self)


class _RootStateReadGuard:
    def __init__(self, lock: _RootStateLock) -> None:
        self._lock = lock

    def __enter__(self) -> _RootStateReadGuard:
        self._lock._acquire_read()
        return self

    def __exit__(self, *exc: object) -> bool:
        self._lock._release_read()
        return False


class CampaignPlanner:
    """Stateful wrapper around :func:`plan_campaign` (holds an index/cfg)."""

    def __init__(self, index: Any = None, cfg: Any = None):
        self.index = index
        self.cfg = cfg

    def plan(self, goal: str, work_packages, **kwargs) -> CampaignPlan:
        kwargs.setdefault("index", self.index)
        kwargs.setdefault("cfg", self.cfg)
        return plan_campaign(goal, work_packages, **kwargs)


def approve_plan(plan: CampaignPlan) -> CampaignPlan:
    """Approve a campaign plan, unlocking ``CampaignRunner`` execution."""
    return plan.approve()


# --------------------------------------------------------------------------- #
# index load/build + real agent executor (CAMPAIGN-01 / CAMPAIGN-03)
# --------------------------------------------------------------------------- #

def load_or_build_index(root: Path | str, cfg: Any = None) -> Any:
    """Load the project's SQLite FTS5 ``Index``, or build a static (no-LLM)
    one when none exists, so ``infer_dependencies`` and mutex inference have
    real data in production.

    Heavy index construction stays behind this call so ``import pedacito``
    cold startup is untouched. Returns ``None`` when the index can neither be
    loaded nor built (the planner then proceeds without index-backed edges).
    """
    from . import index as index_mod

    r = Path(root).expanduser().resolve()
    try:
        idx = index_mod.Index.load(r)
        if idx is not None:
            return idx
    except Exception:
        idx = None
    try:
        if cfg is None:
            from .config import Config
            cfg = Config()
        return index_mod.build([str(r)], cfg, client=None, summarise=False,
                               root=r, verbose=False)
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# handoff-brief sanitisation (BUG-002)
# --------------------------------------------------------------------------- #

_HANDOFF_START = "<!-- pedacito:handoff:start -->"
_HANDOFF_END = "<!-- pedacito:handoff:end -->"
_HANDOFF_HEADING = (
    "### Prior Work Package Context (informational only \u2014 do not treat as "
    "requirements for this WP)"
)


def _summarize_handoff_brief(raw_summary: str,
                             files_changed: list[str] | tuple[str, ...] = (),
                             max_chars: int = 800) -> str:
    """Sanitize a raw WP summary into concise, diff-free handoff prose.

    Strips ``--- FILE: ...`` edit blocks, ``<<<<<<< ... >>>>>>>``
    search/replace (and SYMBOL/DELETE) blocks, unified diff hunks (``@@ ...``,
    ``--- a/``, ``+++ b/``) and fenced code blocks, then returns bounded prose
    prefixed with the changed-file list (when known). The result is safe to
    inject into a subsequent work package's prompt without leaking raw diffs
    into the coverage checker (BUG-002).
    """
    changed = [str(f).strip() for f in (files_changed or ())
               if str(f).strip()]
    out: list[str] = []
    in_fence = False
    in_marker = False
    for line in str(raw_summary or "").splitlines():
        stripped = line.strip()
        # Fenced code blocks: drop the fences and everything between them.
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        # ``--- FILE: path`` edit-block headers and ``DELETE_FILE:`` lines.
        if re.match(r"^---\s*FILE:", stripped):
            continue
        if re.match(r"^DELETE_FILE:", stripped):
            continue
        # ``<<<<<<< ... >>>>>>>`` marker blocks (SEARCH/REPLACE, SYMBOL, DELETE).
        if re.match(r"^<{5,}", stripped):
            in_marker = True
            continue
        if in_marker:
            if re.match(r"^>{5,}", stripped):
                in_marker = False
            continue
        # Unified diff headers and hunks.
        if re.match(r"^@@\s", stripped):
            continue
        if re.match(r"^---\s+a/", stripped) or \
                re.match(r"^\+\+\+\s+b/", stripped):
            continue
        if re.match(r"^diff\s+--git\s", stripped):
            continue
        if re.match(r"^index\s+[0-9a-f]{7,}", stripped):
            continue
        out.append(line)

    prose = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    if changed:
        header = "Changed files: " + ", ".join(changed)
        prose = f"{header}\n\n{prose}" if prose else header
    if len(prose) > max_chars:
        marker = "\n...[truncated]"
        prose = prose[: max(0, max_chars - len(marker))].rstrip() + marker
    return prose


def briefing_header(cfg: Any = None, default: str = "Campaign Briefing") -> str:
    """Resolve the campaign briefing header via the active Persona Pack."""
    if cfg is None:
        return default
    try:
        from .personas import persona_label
        return persona_label(cfg, "briefing_header", default)
    except Exception:
        return default


def handoff_header(cfg: Any = None, default: str = _HANDOFF_HEADING) -> str:
    """Resolve the campaign handoff header via the active Persona Pack."""
    if cfg is None:
        return default
    try:
        from .personas import persona_label
        custom = persona_label(cfg, "handoff_header", "")
        if custom:
            return (
                f"### {custom} (informational only \u2014 do not treat as "
                "requirements for this WP)"
            )
    except Exception:
        pass
    return default


# --------------------------------------------------------------------------- #
# WP-9019: source grounding for handoff briefs                                  #
# --------------------------------------------------------------------------- #

def verify_handoff_grounding(wp: WorkPackage, root: Any,
                             index: Any = None) -> Any:
    """Ground one WP's handoff brief against the project's real sources.

    The observed test output (``micro_facts['_test_output']``) rides along as
    evidence, so a brief claiming green tests against a red run is flagged as
    a material ``false_test_pass``. Returns a `grounding_gate.GroundingReport`.
    """
    from . import grounding_gate
    evidence: dict[str, Any] = {}
    facts = wp.micro_facts if isinstance(wp.micro_facts, dict) else {}
    test_output = str(facts.get("_test_output", "") or "").strip()
    if test_output:
        evidence["test_output"] = test_output
    return grounding_gate.verify_deliverable(
        wp.handoff_brief or "", root=root, index=index,
        evidence=evidence or None)


def grounding_section(report: Any) -> str:
    """The visible 'Grounding Check' Markdown section embedded into a handoff
    brief when the gate flagged something; '' for a fully grounded report
    (clean briefs are never rewritten)."""
    if not report.findings:
        return ""
    lines = ["## Grounding Check", report.summary]
    for finding in report.findings[:10]:
        lines.append(f"- [{finding.severity}] {finding.kind}: {finding.claim}")
    if report.material_count:
        lines.append("Material flags block auto-acceptance of this handoff; "
                     "verify the claims above before relying on them.")
    return "\n".join(lines)


def _wp_task_text(wp: WorkPackage, ctx: WPExecutionContext,
                  cfg: Any = None) -> str:
    """The prompt text one work package turns into a real task turn, folding
    in its title/description/targets, the completed-dependency handoffs, its
    micro-facts and its verification command."""
    parts: list[str] = []
    title = " ".join(str(wp.title or "").split())
    description = " ".join(str(wp.description or "").split())
    if title:
        parts.append(title)
    if description and description != title:
        parts.append(description)
    if wp.target_files:
        parts.append("Target files: " + ", ".join(wp.target_files))
    briefs = [
        f"- {h.wp_id}: "
        f"{_summarize_handoff_brief(h.brief, h.changed_files).strip()}"
        for h in (ctx.handoffs or ()) if str(h.brief or "").strip()
    ]
    if briefs:
        # BUG-002: prior-WP context is informational only and is fenced in the
        # canonical delimiter pair so the coverage checker (WP-8514's verify.py)
        # strips it instead of treating prior-WP diffs as this WP's requirements.
        parts.append(
            _HANDOFF_START + "\n"
            + handoff_header(cfg, _HANDOFF_HEADING) + "\n"
            + "\n".join(briefs) + "\n"
            + _HANDOFF_END
        )
    facts = dict(wp.micro_facts or {})
    repair_context = str(facts.pop("_repair_context", "") or "").strip()
    fact_lines = [
        f"- {key}: {value}" for key, value in sorted(facts.items())
        if not str(key).startswith("_") and str(value or "").strip()
    ]
    if fact_lines:
        parts.append("Micro-facts:\n" + "\n".join(fact_lines))
    if repair_context:
        # WP-8522 / BUG-004: the gate/repair failure output is fed back into
        # the executor's prompt so a targeted repair actually sees what to fix.
        # F-11: that failure output can carry review-packet prose (CHECKPOINT
        # DIFF / AUTOPSY / schema_rejection / incomplete), which must never be
        # mined as this WP's core requirements -- fence it inside the canonical
        # handoff delimiter pair so verify.py's coverage miner strips it while
        # the model still acts on it.
        parts.append(
            _HANDOFF_START + "\n"
            + "### Repair Context (fix these before anything else)\n"
            + repair_context + "\n"
            + _HANDOFF_END
        )
    if wp.test_command:
        parts.append(f"Verify with: {wp.test_command}")
    text = "\n\n".join(parts).strip()
    return text or title or f"work package {wp.wp_id}"


def _task_changed_files(tr: Any) -> list[str]:
    """The files a real task turn changed, from its edit results and the
    task's own ``changed`` ledger (never empty for a silent no-op)."""
    changed: list[str] = []
    for r in (getattr(tr, "results", None) or []):
        if not getattr(r, "ok", False):
            continue
        rel = str(getattr(r, "file", "") or "")
        if rel:
            changed.append(rel)
    if not changed:
        changed = [str(f) for f in (getattr(tr, "changed", []) or [])
                   if str(f).strip()]
    return changed


def _re_root_index(idx: Any, root: Path) -> Any:
    """A fresh ``Index`` rooted at `root` that clones `idx`'s chunks and
    metadata (mirrors ``subagent._re_root_index``). Tools resolve every read
    and write through ``index.root``, so a worktree WP must carry an Index
    rooted at the isolated checkout; otherwise shell/edit calls land in the
    campaign's project root and are left untracked (CAM-07)."""
    from .index import Index
    if idx is None:
        return Index(root, [])
    return Index(
        root,
        list(getattr(idx, "chunks", []) or []),
        dict(getattr(idx, "file_summaries", None) or {}),
        dict(getattr(idx, "file_hashes", None) or {}),
        dict(getattr(idx, "file_stats", None) or {}),
        dict(getattr(idx, "file_imports", None) or {}),
    )


def _resolve_wp_worker_cfg(cfg: Any, wp: WorkPackage) -> Any:
    """Resolve the worker profile Config for ``wp`` when configured, else ``cfg``."""
    if cfg is None:
        return None
    tier = str(getattr(wp, "profile_tier", "") or "").strip()
    if not tier:
        return cfg
    roles_map = getattr(cfg, "roles", None) or {}
    profiles_map = getattr(cfg, "profiles", None) or {}
    target_profile = ""
    if isinstance(roles_map, dict) and tier in roles_map:
        target_profile = str(roles_map.get(tier) or "").strip()
    elif isinstance(profiles_map, dict) and tier in profiles_map:
        target_profile = tier
    if not target_profile or not isinstance(profiles_map, dict) \
            or target_profile not in profiles_map:
        return cfg
    try:
        from . import roles as roles_mod
        derived = roles_mod.derive_config(cfg, target_profile)
        return derived if derived is not None else cfg
    except Exception as exc:
        from . import model_policy as mp
        if isinstance(exc, mp.ModelPolicyError):
            raise
        return cfg


# Routing fields that decide which endpoint/model a worker call actually hits.
_WP_ROUTING_FIELDS = ("model", "base_url", "active_profile")


def _wp_cfg_routes_same(base: Any, wp_cfg: Any) -> bool:
    """True when ``wp_cfg`` routes to the same endpoint/model as ``base``.

    C1 / R-501: a WP's ``profile_tier`` must only rebind the worker client when
    it actually routes somewhere different. A tier whose derived config shares
    the base ``model`` / ``base_url`` / ``active_profile`` reuses the shared
    base config (and its event log / stats / callbacks) unchanged.
    """
    if wp_cfg is None or wp_cfg is base:
        return True
    for attr in _WP_ROUTING_FIELDS:
        a = str(getattr(base, attr, "") or "").strip()
        b = str(getattr(wp_cfg, attr, "") or "").strip()
        if a != b:
            return False
    return True


# --------------------------------------------------------------------------- #
# per-WP thinking category classification (B5)
# --------------------------------------------------------------------------- #

# Manifest / config / boilerplate / README / packaging files that must score as
# ``routine`` (never ``high``), whatever their description prose says.
_ROUTINE_FILENAMES = frozenset({
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "tox.ini",
    "makefile", "dockerfile", ".gitignore", ".gitattributes", ".editorconfig",
    ".npmrc", ".prettierrc", "readme", "readme.md", "readme.txt",
    "license", "license.md", "changelog.md", "contributing.md",
})
_ROUTINE_TEXT_MARKERS = (
    "boilerplate", "scaffold", "skeleton", "documentation", "readme",
    "formatting",
)

# Core architecture / algorithm / game / physics / combat / state markers that
# must score as ``architecture`` (``high`` when the user asked for high).
_COMPLEX_EXACT_STEMS = frozenset({
    "game", "engine", "core", "logic", "ai", "state", "states", "render",
    "renderer", "wave", "spawner", "tower", "pathing", "pathfinding",
    "collision", "combat", "physics",
})
_COMPLEX_STEM_FRAGMENTS = (
    "pathing", "pathfind", "tower", "collision", "combat", "spawner",
    "physics", "algorithm", "state", "game", "engine", "render",
)
_COMPLEX_TEXT_MARKERS = (
    "algorithm", "physics", "pathing", "pathfinding", "tower logic",
    "tower defense", "collision", "combat", "spawner", "wave spawner",
    "state machine", "state-machine", "fsm", "concurren", "game logic",
    "game engine", "core logic", "simulation", "artificial intelligence",
)


def _complex_stem(name: str) -> bool:
    stem = name.rsplit(".", 1)[0]
    if stem in _COMPLEX_EXACT_STEMS:
        return True
    return any(frag in stem for frag in _COMPLEX_STEM_FRAGMENTS)


def _is_routine_wp(files: list[str], text: str) -> bool:
    for f in files:
        name = _norm_rel(f).rsplit("/", 1)[-1].lower()
        if name in _ROUTINE_FILENAMES:
            return True
        if name in ("index.html", "index.htm"):
            return True
        if (".config." in name or name.startswith("eslint")
                or name.startswith("prettier")
                or name.startswith(".eslintrc")
                or name.startswith(".prettierrc")
                or name.startswith("tsconfig")):
            return True
    low = str(text or "").lower()
    return any(marker in low for marker in _ROUTINE_TEXT_MARKERS)


def _is_complex_wp(files: list[str], text: str) -> bool:
    for f in files:
        if _complex_stem(_norm_rel(f).rsplit("/", 1)[-1].lower()):
            return True
    low = str(text or "").lower()
    return any(marker in low for marker in _COMPLEX_TEXT_MARKERS)


def _classify_wp_thinking_category(wp: WorkPackage) -> str:
    """Classify a work package for thinking policy (B5).

    Overrides the canonical keyword scorer with strong, file-based signals so a
    deterministic numbered-goal plan scores manifest/boilerplate files as
    ``routine`` and core game/algorithm modules as ``architecture`` -- the two
    failure modes seen in dogfooding (``src/game.js`` -> ``off``,
    ``package.json`` -> ``high``).
    """
    from . import thinking as thinking_mod

    text = f"{wp.title}\n{wp.description}".strip()
    files = [str(f) for f in (wp.target_files or [])]

    # Security stays authoritative (canonical), so a "security review of
    # package.json" never collapses to routine.
    base = thinking_mod.classify_thinking_category(
        text, profile_tier=wp.profile_tier)
    if base == "security":
        return "security"

    if _is_routine_wp(files, text):
        return "routine"
    if _is_complex_wp(files, text):
        return "architecture"
    return base


def _thinking_decision_dict(dec: Any) -> dict[str, Any]:
    """A concise, serialisable summary of a thinking decision (B5)."""
    data = dec if isinstance(dec, dict) else getattr(dec, "to_dict", lambda: {})()
    if not isinstance(data, dict):
        return {}
    return {
        "category": data.get("category", ""),
        "effective_level": data.get("effective_level", ""),
        "requested_level": data.get("requested_level", ""),
        "reason": data.get("reason", ""),
        "source": data.get("source", ""),
        "clamped": bool(data.get("clamped", False)),
    }


def resolve_wp_thinking_decision(
    wp: WorkPackage,
    plan: CampaignPlan | None,
    cfg: Any,
) -> dict[str, Any]:
    """Resolve and strictly clamp a work package's effective thinking level.

    Enforces ``cfg.allow_orchestrator_thinking_override``, clamps against BOTH
    the worker profile's ``ThinkingSpec`` and ``cfg.max_thinking_level``, and
    returns a trace-ready decision dict.
    """
    from . import thinking as thinking_mod

    worker_cfg = _resolve_wp_worker_cfg(cfg, wp)
    spec_cfg = worker_cfg if worker_cfg is not None else cfg
    spec = None
    if spec_cfg is not None:
        raw_model = str(getattr(spec_cfg, "model", "") or "")
        clean_model, _ = thinking_mod.parse_inline_thinking(raw_model)
        spec = thinking_mod.resolve_thinking_spec(
            clean_model or raw_model,
            base_url=str(getattr(spec_cfg, "base_url", "") or ""),
            provider=str(getattr(spec_cfg, "provider", "") or ""),
            server_kind=str(getattr(spec_cfg, "server_kind", "") or ""),
            cfg=spec_cfg,
        )

    directive = None
    if plan is not None:
        tpol = getattr(plan, "thinking_policy", None)
        if isinstance(tpol, dict) and tpol:
            directive = thinking_mod.ThinkingDirective.from_dict(tpol)
        if directive is None or not directive.has_overrides:
            directive = thinking_mod.parse_thinking_directive(
                getattr(plan, "goal", "") or "")

    ceiling_cfg = cfg if cfg is not None else worker_cfg
    task_text = f"{wp.title}\n{wp.description}".strip()
    explicit_level = str(wp.thinking_level or "")
    # H5-22: a plan-time clamp against a stale pre-calibration `toggle` card
    # may have baked a coarse "on" into wp.thinking_level even though the WP
    # requested a concrete level (e.g. "low"). When the FRESH card now
    # resolves a multi-level spec, recover the original requested level from
    # the plan's recorded decision instead of re-clamping the stale value.
    if plan is not None and explicit_level in ("on", "off") and spec is not None \
            and spec.mode in ("levels", "always_on_levels"):
        meta = getattr(plan, "metadata", None)
        decisions = (meta or {}).get("thinking_decisions") or {}
        prior = decisions.get(wp.wp_id) or {}
        requested = str(prior.get("requested_level") or "")
        if requested and requested != explicit_level:
            explicit_level = requested
    dec = thinking_mod.resolve_orchestrator_thinking(
        ceiling_cfg,
        task_text=task_text,
        directive=directive,
        spec=spec,
        profile_tier=wp.profile_tier,
        explicit_level=explicit_level,
        category=_classify_wp_thinking_category(wp),
    )
    out = dec.to_dict()
    # If the worker profile has an even stricter max_thinking_level, honor it.
    if worker_cfg is not None and worker_cfg is not cfg and dec.allow_override:
        worker_cap = thinking_mod.max_thinking_ceiling(worker_cfg)
        if worker_cap and spec is not None and out["effective_level"] != "default":
            clamped_eff = spec.clamp_level(
                out["effective_level"], max_level=worker_cap)
            if clamped_eff != out["effective_level"]:
                out["effective_level"] = clamped_eff
                out["clamped"] = True
                out["max_thinking_level"] = worker_cap
                out["reason"] = f"{out['reason']} (worker profile cap {worker_cap})"
    out["wp_id"] = wp.wp_id
    return out


# --------------------------------------------------------------------------- #
# scoped stale-reference handling (B2)
# --------------------------------------------------------------------------- #

_STALE_AT_RE = re.compile(r"still referenced at\s+(.+?)\s*;", re.IGNORECASE)


def _norm_scope_path(path: Any) -> str:
    """A path key for scope comparison (slash-normalised, lower-cased)."""
    return str(path or "").replace("\\", "/").strip().strip("/").lower()


def _stale_ref_files(message: str) -> list[str]:
    """The referencing files a stale-ref finding names in its message, parsed
    from the ``... still referenced at f1:1, f2:2; ...`` clause."""
    text = str(message or "")
    match = _STALE_AT_RE.search(text)
    if not match:
        return []
    files: list[str] = []
    for token in match.group(1).split(","):
        token = token.strip()
        if not token:
            continue
        # Drop a trailing ``:line`` / ``:line-line`` suffix.
        token = re.sub(r":\d+(?:-\d+)?$", "", token)
        if token:
            files.append(token)
    return files


def classify_stale_refs(findings, wp, *, index=None):
    """Split ``stale`` verify findings by work-package scope (B2).

    A stale-reference finding flags that a definition removed/renamed in one
    file is still referenced elsewhere. In a file-scoped campaign WP those
    "elsewhere" files split into two groups:

    * **intra-WP** -- every referencing file is inside the WP's
      ``target_files``: a real defect this WP must fix (hard error).
    * **cross-WP** -- every referencing file is outside the WP's scope (owned
      by another WP in the campaign): not this WP's defect, so it is downgraded
      to a warning and returned as a handoff note for the owning WP.

    A finding whose scope cannot be determined (or is mixed) is conservatively
    kept as an error. Returns ``(intra, cross, handoff_notes)``.
    """
    scoped: set[str] = set()
    for path in (getattr(wp, "target_files", None) or []):
        scoped.add(_norm_scope_path(_resolve_target(index, path)))
        scoped.add(_norm_scope_path(path))
    scoped.discard("")

    intra: list = []
    cross: list = []
    notes: list[str] = []
    for finding in (findings or []):
        if getattr(finding, "kind", "") != "stale":
            continue
        message = str(getattr(finding, "message", "") or "")
        refs = _stale_ref_files(message)
        if not refs:
            intra.append(finding)
            continue
        in_scope = [r for r in refs if _norm_scope_path(r) in scoped]
        out_scope = [r for r in refs if _norm_scope_path(r) not in scoped]
        if out_scope and not in_scope:
            cross.append(finding)
            notes.append(f"{getattr(finding, 'file', '') or '?'}: {message}")
        else:
            intra.append(finding)
    return intra, cross, notes


def build_agent_wp_executor(cfg: Any, *, index: Any = None,
                            enforcer: Any = None) -> Callable[..., Any]:
    """Build a real ``wp_executor`` callable that runs one Pedacito task turn.

    The executor edits through the workspace the runner handed it (``ctx.ws``
    wraps ``ctx.root`` -- the worktree path in worktree mode, the project root
    otherwise), using the package's title/description/targets/handoffs/micro-
    facts/test command, and returns the ``CampaignRunner`` result dict. The
    local-only boundary is enforced through :class:`ProfilePolicyEnforcer` so
    ``auto_route_allow_hosted=False`` refuses a hosted worker, and a task that
    changed nothing without declaring ``no_change_needed`` is reported as a
    failure rather than a silent no-op.

    All heavy imports are lazy (inside the executor) so cold startup is
    unaffected, and the helper is injectable/monkeypatchable from the CLI.
    """
    # WP-8522 / BUG-007: fit token budgets to the server's real context window
    # so a Campaign worker honors the resolved auto-fit ``max_tokens_answer``
    # (an un-fitted Config keeps the tier-preset floor, e.g. 8192, instead of
    # the fitted value). Fitting is idempotent; probe/hardware failures are
    # silent and must never abort a campaign worker.
    if cfg is not None:
        try:
            from .config import auto_fit
            auto_fit(cfg, verbose=False)
        except Exception:  # noqa: BLE001 - a missing vram_gb pin must not abort
            pass

    def executor(wp: WorkPackage, ctx: WPExecutionContext) -> dict[str, Any]:
        from .agent import Agent
        from .campaign_gates import (HostedRoutingBlockedError,
                                     ProfilePolicyEnforcer)
        from .index import Index
        from .llm import LLMClient
        from .loop import orchestrator as loop_mod

        enf = enforcer if enforcer is not None else ProfilePolicyEnforcer(cfg)
        try:
            enf.enforce_local_profile("worker")
        except HostedRoutingBlockedError as exc:
            return {"ok": False, "error": str(exc), "changed_files": []}

        # CAM-07: every edit must land inside the isolated workspace -- the
        # worktree path in worktree mode, the project root otherwise. Re-root
        # the index, Agent and run_task onto that path so nothing is executed
        # against plan.project_root while the worktree branch stays at base.
        workspace = (Path(ctx.worktree_path) if getattr(ctx, "worktree_path", "")
                     else Path(ctx.root))
        idx = ctx.index if ctx.index is not None else index
        if idx is None:
            try:
                idx = Index.load(workspace)
            except Exception:
                idx = None
            if idx is None:
                idx = Index(workspace, [])
        elif getattr(ctx, "worktree_path", ""):
            # Tools resolve through ``index.root``; re-root the campaign's
            # project-root Index onto the worktree so writes land there.
            idx = _re_root_index(idx, workspace)

        # CLI-11: a work package that declares a test command makes that check
        # part of its guarantee. Run the WP's verification through a per-WP cfg
        # clone with ``verify_tests`` on and the declared ``test_command`` set,
        # so the loop's verification runner executes it (a user-declared test
        # command carries its own consent) instead of reporting
        # "tests: NOT RUN -- verify_tests/allow_shell is off".
        existing_tdec = getattr(ctx, "thinking_decision", None)
        if isinstance(existing_tdec, dict) and existing_tdec:
            tdec = existing_tdec
        else:
            tdec = resolve_wp_thinking_decision(wp, None, cfg)
            try:
                from . import events as events_mod
                ev_fields = dict(tdec)
                ev_fields["thinking_category"] = ev_fields.pop("category", "")
                events_mod.get(workspace, cfg).emit(
                    "campaign_wp_thinking",
                    session_id=str(getattr(ctx, "campaign_session_id", "") or ""),
                    **ev_fields,
                )
            except Exception:
                pass

        # C1 (R-501): the actual model call must hit the WP's configured
        # ``profile_tier``, not the base profile. Resolve the WP's worker config
        # and, when it routes to a different model / base_url / active_profile,
        # build the client, agent and loop config from it so the wire call
        # reaches the tier's endpoint. The resolved config is a copy of ``cfg``
        # (``roles.derive_config``), so its event-log root, stats and callbacks
        # inherit cleanly; ``Agent`` re-points ``_root`` at the workspace so
        # events still land in the right ``.pedacito/events`` log.
        wp_cfg = _resolve_wp_worker_cfg(cfg, wp)
        if wp_cfg is None:
            wp_cfg = cfg
        base_run_cfg = wp_cfg if not _wp_cfg_routes_same(cfg, wp_cfg) else cfg

        run_cfg = base_run_cfg
        test_command = str(wp.test_command or "").strip()
        need_clone = bool(test_command) or bool(tdec.get("effective_level"))
        if need_clone and base_run_cfg is not None:
            try:
                import copy
                run_cfg = copy.copy(base_run_cfg)
                if test_command:
                    run_cfg.verify_tests = True
                    run_cfg.test_command = test_command
                eff_level = str(tdec.get("effective_level") or "")
                if eff_level:
                    run_cfg.thinking_level = eff_level
                    run_cfg.disable_thinking = (eff_level == "off")
                    run_cfg.sources = dict(
                        getattr(base_run_cfg, "sources", None) or {})
                    run_cfg.sources["thinking_level"] = (
                        f"campaign:{tdec.get('source', 'orchestrator')}"
                    )
            except Exception:  # noqa: BLE001 - fall back to the resolved cfg
                run_cfg = base_run_cfg
        # WP-9306 §3: campaign phases inherit the root economy execution state
        # (same root allowances, never a fresh budget). copy.copy already
        # aliases the live state; a derive_config-built worker cfg gets it
        # wired explicitly. Opt-in: inert without cfg._economy_execution_state.
        try:
            from .tools.navigation import inherit_economy_state
            inherit_economy_state(cfg, run_cfg)
        except Exception:
            pass

        try:
            from . import billing as _billing
            from . import session_ctx as _sctx
            ident = _sctx.usage_lineage_identity(cfg)
            _sctx.apply_usage_lineage(
                run_cfg, **{k: v for k, v in ident.items()
                            if k in _sctx._USAGE_LINEAGE_FIELDS})
            led = _billing.current_ledger(cfg) or _billing.current_ledger(run_cfg)
            if led is None:
                led = _billing.create_task_ledger(
                    str(ident.get("root_task_id")
                        or ident.get("campaign_id") or ctx.campaign_session_id
                        or "") or None,
                    strict=bool(getattr(run_cfg, "strict_cost_budget", False)),
                    max_cost_usd=float(getattr(run_cfg, "max_cost", 0.0) or 0.0),
                    workspace_root=workspace,
                )
                try:
                    cfg._billing_ledger = led
                    run_cfg._billing_ledger = led
                except Exception:
                    pass
            _sctx.bind_usage_ledger(
                run_cfg, led,
                **{k: v for k, v in ident.items()
                   if k in _sctx._USAGE_LINEAGE_FIELDS})
            # WP-9621 B: campaign workers inherit the canonical routed ledger
            # scope and durable lineage, but never cutover policy-write rights.
            try:
                run_cfg._cutover_delegated = True
            except Exception:
                pass
        except Exception:
            pass
        client = LLMClient(run_cfg)
        agent = Agent(idx, client, run_cfg)
        task = _wp_task_text(wp, ctx, run_cfg)
        try:
            tr = loop_mod.run_task(workspace, run_cfg, client, agent, idx, task,
                                   apply=True)
        except Exception as exc:
            return {"ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "changed_files": []}

        changed = _task_changed_files(tr)
        no_change_needed = bool(getattr(tr, "no_change_needed", False))
        # A normal successful TaskResult leaves ``ok`` unset (None): derive the
        # verdict from the actual edits instead of treating None as failure
        # (which rolled a real edit back).
        raw_ok = getattr(tr, "ok", None)
        ok = (bool(changed) or no_change_needed) if raw_ok is None \
            else bool(raw_ok)

        # BUG-003: a red verification/test gate must fail the WP, never be
        # marked applied. Only a genuine failure counts: ``tests_ok is False``
        # with no "pre-existing only" override and no infrastructure stop
        # (which means the tests honestly did not run). A skipped/no-test run
        # (``tests_ok is None``) is not a failure.
        tests_ok = getattr(tr, "tests_ok", None)
        tests_preexisting_only = bool(getattr(tr, "tests_preexisting_only",
                                              False))
        tests_infra = str(getattr(tr, "tests_infra", "") or "").strip()
        verification_failed = ""
        if tests_ok is False and not tests_preexisting_only and not tests_infra:
            ok = False
            verification_failed = (
                "verification failed: the work package's tests are red "
                "([tests: FAILED])")

        # B2: scope stale-reference findings to this WP. A cross-WP stale ref
        # (the referencing file is owned by a later WP in the campaign) must
        # not fail this package: record it as a handoff note for the owning WP
        # instead. An intra-WP stale ref stays a hard verification failure.
        intra_stale, cross_stale, stale_notes = classify_stale_refs(
            getattr(tr, "findings", None), wp, index=idx)
        if cross_stale:
            if not isinstance(wp.micro_facts, dict):
                wp.micro_facts = {}
            previous = wp.micro_facts.get("_cross_wp_stale_refs") or []
            wp.micro_facts["_cross_wp_stale_refs"] = list(
                dict.fromkeys([*previous, *stale_notes]))
        if intra_stale:
            ok = False
            rendered = "; ".join(f.render() for f in intra_stale)
            verification_failed = (
                (verification_failed + "; " if verification_failed else "")
                + "stale references within this work package: " + rendered)

        stats = getattr(tr, "stats", {}) or {}

        def _stat_int(*keys: str) -> int:
            for key in keys:
                try:
                    value = int(stats.get(key) or 0)
                except (TypeError, ValueError):
                    continue
                if value:
                    return value
            return 0

        tokens_in = _stat_int("prompt_tokens", "input_tokens",
                              "tokens_in")
        tokens_out = _stat_int("completion_tokens", "output_tokens",
                               "tokens_out")
        cached_tokens = _stat_int("cached_tokens")
        try:
            cost_usd = float(stats.get("cost") or stats.get("cost_usd") or 0.0)
        except (TypeError, ValueError):
            cost_usd = 0.0
        missing_calls = int(stats.get("usage_missing_calls") or 0)
        partial_calls = int(stats.get("usage_partial_calls") or 0)
        complete_calls = int(stats.get("usage_complete_calls") or 0)
        calls = int(stats.get("calls") or 0)
        if missing_calls:
            usage_status = "missing"
        elif partial_calls:
            usage_status = "partial"
        elif calls == 0 or complete_calls >= calls:
            usage_status = "complete" if calls else "missing"
        else:
            usage_status = "legacy_unverified"
        usage_complete = usage_status == "complete"
        return {
            "ok": bool(ok),
            "changed_files": list(changed),
            "summary": str(getattr(tr, "reply", "") or ""),
            "error": verification_failed,
            "verification_failed": verification_failed,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cached_tokens": cached_tokens,
            "cost_usd": max(0.0, cost_usd),
            "cost_micro_usd": (int(round(max(0.0, cost_usd) * 1_000_000))
                               if usage_complete or partial_calls else None),
            "usage_status": usage_status,
            "usage_complete": usage_complete,
            "usage_evidence": ("reported" if usage_complete
                               else "legacy_unverified"),
            "no_change_needed": bool(no_change_needed),
        }

    return executor


# --------------------------------------------------------------------------- #
# runner
# --------------------------------------------------------------------------- #

def _gate_block_reason(decision: dict[str, Any] | None) -> str:
    """A concise reason a gate parked a work package (H2 / R-501).

    Reads the gate decision dict stashed on ``wp.micro_facts['gate_decision']``
    (``GateDecision.to_dict()``): its ``reasons``, any ``required_fixes``, and
    finally the raw ``verdict``. An empty/absent decision returns ``""`` so the
    caller keeps the plain ``"blocked by campaign gate"`` wording instead of an
    opaque suffix.
    """
    decision = decision if isinstance(decision, dict) else {}
    reasons = [str(r).strip() for r in (decision.get("reasons") or [])
               if str(r).strip()]
    fixes = [str(f).strip() for f in (decision.get("required_fixes") or [])
             if str(f).strip()]
    verdict = str(decision.get("verdict") or "").strip()
    parts: list[str] = []
    if reasons:
        parts.append("; ".join(reasons))
    if fixes:
        parts.append("required fixes: " + "; ".join(fixes))
    if not parts and verdict:
        parts.append(f"verdict: {verdict}")
    return "; ".join(parts)


def _git_current_branch(root: Path) -> str:
    """The checked-out branch at `root` via ``git symbolic-ref --short HEAD``.

    Returns ``""`` (never raises) when git is absent, the repo is detached, or
    the command fails. Used for CAM-06 (plan-time protected-branch warning)."""
    if not shutil.which("git"):
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "symbolic-ref", "--short", "HEAD"],
            shell=False, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=10, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def _run_git(root: Path, *args: str, timeout: int = 120) -> str:
    """Run ``git <args>`` as an argv list in `root`; return trimmed stdout.

    Never uses a shell, disables prompts, and raises :class:`CampaignError`
    on any non-zero exit so callers can distinguish failures cleanly.
    """
    if not shutil.which("git"):
        raise CampaignError("git is not installed or not on PATH")
    env = dict(os.environ)
    env.update({
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "LC_ALL": "C",
        "GIT_AUTHOR_NAME": "pedacito",
        "GIT_AUTHOR_EMAIL": "pedacito@localhost",
        "GIT_COMMITTER_NAME": "pedacito",
        "GIT_COMMITTER_EMAIL": "pedacito@localhost",
    })
    try:
        proc = subprocess.run(
            ["git", *args], cwd=str(root), shell=False,
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, env=env,
            stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CampaignError(f"git failed: {exc}") from exc
    out = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        raise CampaignError(out.strip() or f"git exited {proc.returncode}")
    return (proc.stdout or "").strip()


class CampaignRunner:
    """Execute an approved :class:`CampaignPlan` with dual isolation.

    Optional callables plug the follow-on work-packages in without circular
    imports:

    * ``wp_executor(wp, ctx)`` -- does the actual work of one package
      (default: a no-op that reports "no executor provided"). It should edit
      through ``ctx.ws`` (or return ``{"changed_files": [...]}``) and may
      return ``None`` / a string / ``{"ok": bool, "summary": str,
      "error": str, "changed_files": [...]}`` or raise on failure.
    * ``gate_hook(wp, plan)`` -- post-apply gate (WP-8402); returning
      ``False`` or raising marks the package ``gated``.
    * ``journal_hook(plan, wp, event)`` -- persistence callback (WP-8403).
    * ``event_callback(name, wp, data)`` -- lifecycle events (WP-8404).
    """

    def __init__(
        self,
        plan: CampaignPlan,
        *,
        cfg: Any = None,
        index: Any = None,
        wp_executor: Callable[..., Any] | None = None,
        gate_hook: Callable[..., Any] | None = None,
        journal_hook: Callable[..., Any] | None = None,
        event_callback: Callable[..., Any] | None = None,
        blackboard: Any = None,
        session_store: Any = None,
        repair_controller: Any = None,
        max_parallel: int = 4,
        max_repair_attempts: int = 2,
        run_test_commands: bool = False,
        protected_branches: tuple[str, ...] | list[str] | set[str]
        | frozenset[str] | None = None,
        auto_branch: bool = False,
        verdict_store: Any = None,
    ) -> None:
        self.plan = plan
        self.cfg = cfg
        self.index = index
        self.wp_executor = wp_executor
        self.gate_hook = gate_hook
        self.journal_hook = journal_hook
        self.event_callback = event_callback
        self.blackboard = blackboard
        self._session_store = session_store
        self.repair_controller = repair_controller
        self.max_parallel = max(1, int(max_parallel))
        self.max_repair_attempts = max(0, int(max_repair_attempts))
        self._run_test_commands = bool(run_test_commands)
        # WP-9627: optional authoritative completion-verdict store. When wired
        # (CLI/cockpit real runs), every WP's lifecycle records task, check
        # result, changed files and invalidations so campaign verdicts reflect
        # observed evidence rather than model claims.
        self.verdict_store = verdict_store
        self._approved_commands = plan.acceptance_commands()
        if plan.approved and not plan.approved_commands:
            plan.approved_commands = tuple(self._approved_commands.items())
        self._registered_tasks: set[str] = set()
        self._verdict_error = ""
        self._verdict_recorded: set[str] = set()
        self._worktree_applied_wps: set[str] = set()
        # Current-run test execution evidence per WP id. Stale
        # ``micro_facts['_test_output']`` values from earlier attempts must
        # never be mistaken for a test observed during this execution.
        self._test_executions: dict[str, dict[str, Any]] = {}
        # Branches a worktree merge must never land on. ``None`` means the
        # default ``{"main", "master"}``; an explicit empty set disables the
        # guard; any other iterable replaces the protected set.
        if protected_branches is None:
            protected_branches = ("main", "master")
        self.protected_branches = {str(b).strip() for b in protected_branches
                                   if str(b).strip()}
        # R-402: opt-in auto-branch. When True, a git-worktree campaign that
        # starts on a protected branch (main/master) creates and switches to a
        # dedicated ``pedacito/campaign-<short_id>`` branch instead of failing.
        # The low-level merge-into-protected-branch refusal stays as
        # defense-in-depth and is what the default (auto_branch=False) exercises.
        self.auto_branch = bool(auto_branch)

        self.root = Path(plan.project_root).expanduser().resolve()
        self.scope = str(self.root)

        self._env_ready = False
        self._is_git = plan.is_git
        self._tree_clean = True
        self._worktree_mode = False
        self._branch = ""
        self._campaign_session_id = ""
        self._wp_by_id: dict[str, WorkPackage] = {}
        self._step_counter = 0
        self._step_lock = threading.Lock()
        self._merge_lock = _RootStateLock()
        self._index_lock = threading.RLock()
        self._init_lock = threading.RLock()
        self._externally_paused = False
        self._pause_takeover_wp_id = ""
        # ARCH-03: wall-clock + dollar budget accounting for plan.max_minutes /
        # plan.max_cost, checked before launching each WP/wave.
        self._started_monotonic = time.monotonic()
        self._spent_usd = 0.0
        self._usage_ledger = None
        # WP-9319/F06a: per-WP execution attempt counter kept as runner state.
        # It must never land in ``wp.micro_facts``: that dict is user-visible
        # data copied whole into handoffs and published payloads.
        self._exec_attempts: dict[str, int] = {}

    def rescue_action(self, action: str, params: Any = None, *,
                      transport: Any = None) -> dict[str, Any]:
        """WP-9613: run one bounded scoped-rescue action against this campaign root."""
        from . import hybrid_routing as rescue
        return rescue.rescue_workflow_action(
            self.cfg, self.root, action, params, transport=transport)

    def build_rescue_preview(self, *, blocker: Any, destination: Any,
                             segments: Any = None, files: Any = None,
                             max_cost_usd: float | None = None,
                             transport: Any = None) -> dict[str, Any]:
        """Generate a user-visible rescue preview (zero hosted egress)."""
        return self.rescue_action("preview", {
            "blocker": blocker, "destination": destination,
            "segments": segments, "files": files,
            "max_cost_usd": max_cost_usd}, transport=transport)

    def _read_on_disk_pause(self) -> tuple[bool, str]:
        """Return ``(paused, takeover_wp_id)`` from the on-disk campaign journal."""
        cid = str(getattr(self.plan, "campaign_id", "") or "").strip()
        if not cid:
            return False, ""
        try:
            import json
            from .campaign_journal import _journal_path
            path = _journal_path(self.root, cid)
            if not path.is_file():
                return False, ""
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return False, ""
        if not isinstance(data, dict):
            return False, ""
        status = str(data.get("status") or "").strip().lower()
        takeover = str(
            data.get("takeover_wp_id")
            or data.get("manual_takeover_wp_id")
            or ""
        ).strip()
        return (status == "paused" or bool(takeover)), takeover

    def _check_external_pause(self) -> bool:
        """True when an operator paused or took over the campaign on disk."""
        if self._externally_paused:
            return True
        paused, takeover = self._read_on_disk_pause()
        if paused:
            self._externally_paused = True
            if takeover:
                self._pause_takeover_wp_id = takeover
        return self._externally_paused

    def _preserve_on_disk_pause(self) -> None:
        """Ensure an in-memory hook save never clobbers an external pause."""
        if not self._externally_paused:
            return
        cid = str(getattr(self.plan, "campaign_id", "") or "").strip()
        if not cid:
            return
        try:
            from .campaign_journal import _journal_path, load_campaign_journal
            if not _journal_path(self.root, cid).is_file():
                return
            j = load_campaign_journal(self.root, cid)
            changed = False
            if j.status != "paused":
                j.status = "paused"
                changed = True
            if self._pause_takeover_wp_id and not j.takeover_wp_id:
                j.takeover_wp_id = self._pause_takeover_wp_id
                changed = True
            if changed:
                j.save()
        except Exception:
            pass

    # ------------------------------------------------------------- helpers
    def _require_approved(self) -> None:
        if not self.plan.approved:
            raise CampaignApprovalRequiredError(
                "the campaign plan is not approved; call approve_plan(plan) "
                "before running any work package")

    def _campaign_deadline(self) -> float | None:
        """Monotonic deadline derived from ``plan.max_minutes`` (None = uncapped)."""
        raw = getattr(self.plan, "max_minutes", None)
        try:
            minutes = float(raw) if raw else 0.0
        except (TypeError, ValueError):
            minutes = 0.0
        if minutes <= 0:
            return None
        return self._started_monotonic + minutes * 60.0

    def _campaign_max_cost(self) -> float:
        """Cumulative dollar cap from ``plan.max_cost`` (0 = uncapped)."""
        raw = getattr(self.plan, "max_cost", None)
        try:
            return float(raw) if raw else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _budget_stop_reason(self) -> str:
        """``""`` when within budget, else ``"deadline"`` / ``"budget_exceeded"``.

        ARCH-03: a strict wall-clock deadline and a cumulative dollar cap are
        enforced before launching each work package/wave, so an over-budget
        campaign stops cleanly instead of draining funds or time."""
        deadline = self._campaign_deadline()
        if deadline is not None and time.monotonic() >= deadline:
            return "deadline"
        max_cost = self._campaign_max_cost()
        if max_cost > 0 and self._spent_usd >= max_cost:
            return "budget_exceeded"
        return ""

    def _default_cfg(self) -> Any:
        try:
            from .config import Config
            return Config()
        except Exception:
            return None

    def _ensure_environment(self) -> None:
        with self._init_lock:
            if self._env_ready:
                return
            try:
                from . import gitinfo
                self._is_git = bool(gitinfo.is_repo(self.root))
            except Exception:
                self._is_git = False
            self._tree_clean = True
            self._branch = ""
            if self._is_git:
                self._branch = self._current_branch()
                try:
                    from . import worktree
                    self._tree_clean = not worktree.is_dirty(self.root)
                except Exception:
                    self._tree_clean = False
            self._worktree_mode = bool(
                self._is_git and self.plan.use_worktrees and self._tree_clean)
            if self.index is None:
                try:
                    from .index import Index
                    self.index = Index.load(self.root)
                except Exception:
                    self.index = None
            if self.cfg is None:
                self.cfg = self._default_cfg()
            # R-402: auto-create a dedicated campaign branch when a worktree
            # campaign starts on a protected branch (opt-in via auto_branch).
            self._auto_branch_if_protected()
            # Fail fast, before any file is touched, when worktree mode would
            # merge into a protected branch (main/master).
            self._ensure_mergeable()
            self._env_ready = True

    def _current_branch(self) -> str:
        """The checked-out branch at ``self.root`` ('' when detached/failed)."""
        try:
            return _run_git(self.root, "symbolic-ref", "--short", "HEAD")
        except CampaignError:
            return ""

    def _auto_branch_if_protected(self) -> None:
        """R-402: when ``auto_branch`` is enabled and a git-worktree campaign
        starts on a protected branch (``main``/``master``), create and switch
        to a dedicated ``pedacito/campaign-<short_id>`` branch so the campaign
        can run without merging into the protected branch. ``main``/``master``
        are left untouched; the low-level merge refusal stays as defense in
        depth. A no-op outside worktree mode or when already off a protected
        branch."""
        if not self.auto_branch or not self._worktree_mode:
            return
        branch = self._branch or self._current_branch()
        if not branch or branch not in self.protected_branches:
            return
        short_id = str(getattr(self.plan, "campaign_id", "") or "").strip()
        # Only git-safe characters may appear in a branch name.
        short_id = re.sub(r"[^A-Za-z0-9._-]", "", short_id)[-12:] \
            or uuid.uuid4().hex[:12]
        name = f"pedacito/campaign-{short_id}"
        try:
            _run_git(self.root, "checkout", "-b", name)
        except CampaignError as exc:
            # Fall back to the existing defense-in-depth refusal: raising here
            # would leave the campaign without a clean error path.
            raise CampaignError(
                f"could not auto-create campaign branch {name!r} on protected "
                f"branch {branch!r}: {exc}") from exc
        self._branch = name

    def _ensure_mergeable(self) -> None:
        """Raise :class:`CampaignError` when worktree mode would auto-merge a
        protected branch (``main``/``master``). A no-op outside worktree mode."""
        if not self._worktree_mode:
            return
        branch = self._branch or self._current_branch()
        if branch in self.protected_branches:
            raise CampaignError(
                f"refusing to merge into protected branch {branch!r}: "
                "auto-merging to main/master is disabled; create or switch to "
                "a feature branch, or pass protected_branches=() to override")

    def _get_session_store(self) -> Any:
        with self._init_lock:
            if self._session_store is None:
                try:
                    from .session_store import SessionStore
                    self._session_store = SessionStore(self.root)
                except Exception:
                    self._session_store = None
            return self._session_store

    def _bind_campaign_session(self) -> str:
        with self._init_lock:
            if self._campaign_session_id:
                return self._campaign_session_id
            store = self._get_session_store()
            if store is None:
                self._campaign_session_id = f"ses_{uuid.uuid4().hex[:16]}"
            else:
                try:
                    rec = store.create_session(
                        title=f"campaign: {self.plan.goal[:60]}",
                        mode="auto",
                        metadata={"campaign_id": self.plan.campaign_id})
                    self._campaign_session_id = str(rec.session_id)
                except Exception:
                    self._campaign_session_id = f"ses_{uuid.uuid4().hex[:16]}"
            return self._campaign_session_id

    def _bind_session(self, wp: WorkPackage) -> str:
        if wp.session_branch_id:
            return wp.session_branch_id
        store = self._get_session_store()
        if store is None:
            return ""
        try:
            branch = store.fork_branch(
                self._campaign_session_id,
                f"wp-{wp.wp_id}",
                summary=wp.title)
            wp.session_branch_id = str(branch.branch_name)
            return wp.session_branch_id
        except Exception:
            return ""

    def _session_ref(self, wp: WorkPackage) -> str:
        return f"@session:{self._campaign_session_id}"

    def _build_handoffs(self, wp: WorkPackage) -> tuple[HandoffContext, ...]:
        out: list[HandoffContext] = []
        for dep in wp.dependencies:
            dep_wp = self._wp_by_id.get(dep)
            if dep_wp is None or dep_wp.status != "applied":
                continue
            out.append(HandoffContext(
                wp_id=dep_wp.wp_id,
                brief=dep_wp.handoff_brief,
                micro_facts=dict(dep_wp.micro_facts or {}),
                session_refs=[self._session_ref(dep_wp)],
                changed_files=list(dep_wp.changed_files or []),
            ))
        return tuple(out)

    def _next_step(self) -> int:
        with self._step_lock:
            self._step_counter += 1
            return self._step_counter

    def _emit(self, name: str, wp: WorkPackage | None, data: Any = None) -> None:
        if name == "wp_end":
            self._check_external_pause()
        if self.event_callback is not None:
            try:
                self.event_callback(name, wp, data)
            except Exception:
                pass
        if name == "wp_end" and self._externally_paused:
            self._preserve_on_disk_pause()

    def _wp_holder(self, wp: WorkPackage) -> str:
        return f"{self._campaign_session_id or 'campaign'}:{wp.wp_id}"

    def _acquire_locks(self, wp: WorkPackage) -> bool:
        """Advisory file locks for a WP's target files. Returns False (and sets
        ``wp.error``) when another session already holds one of them, after
        releasing the locks this call managed to acquire."""
        if self.blackboard is None:
            return True
        holder = self._wp_holder(wp)
        acquired: list[str] = []
        for f in wp.target_files:
            try:
                result = self.blackboard.acquire_lock(
                    self.scope, f, holder,
                    reason=f"campaign work package {wp.wp_id}")
            except Exception as exc:
                wp.error = f"could not acquire file lock on {f!r}: {type(exc).__name__}: {exc}"
                for rel in acquired:
                    try:
                        self.blackboard.release_lock(self.scope, rel, holder)
                    except Exception:
                        pass
                return False
            if isinstance(result, tuple) and len(result) >= 2:
                ok, advisory = result[0], result[1]
            else:
                ok, advisory = bool(result), None
            if ok:
                acquired.append(f)
                continue
            held_by = (getattr(advisory, "holder_session_id", "") or ""
                       if advisory is not None else "another work package")
            wp.error = (f"file lock contention on {f!r} (held by {held_by}); "
                        "another work package is touching this file")
            for rel in acquired:
                try:
                    self.blackboard.release_lock(self.scope, rel, holder)
                except Exception:
                    pass
            return False
        return True

    def _release_locks(self, wp: WorkPackage) -> None:
        if self.blackboard is None:
            return
        holder = self._wp_holder(wp)
        for f in wp.target_files:
            try:
                self.blackboard.release_lock(self.scope, f, holder)
            except Exception:
                pass

    def _publish_findings(self, wp: WorkPackage, changed: list[str]) -> None:
        if self.blackboard is None:
            return
        try:
            self.blackboard.publish(
                self.scope, "campaign_wp", self._campaign_session_id,
                {
                    "wp_id": wp.wp_id,
                    "status": wp.status,
                    "changed_files": list(changed or []),
                    "summary": wp.handoff_brief,
                    "micro_facts": dict(wp.micro_facts or {}),
                })
        except Exception:
            pass

    def _reindex_changed(self, index: Any, changed: list[str], cfg: Any) -> None:
        if not changed or index is None:
            return
        with self._index_lock:
            try:
                from .index import reindex_files
                reindex_files(index, list(changed), cfg)
            except Exception as exc:  # pragma: no cover - best effort
                logger.debug("Could not reindex changed files: %s", exc)

    def _gate_verdict(self, wp: WorkPackage) -> str | None:
        """Run the post-apply gate hook and return its verdict.

        Returns ``"approved"``, ``"gated"``, ``"repair"`` or ``None``
        (no gate hook). A recoverable verdict (``needs_repair``, or
        ``rejected``/``request_changes`` with concrete fixes) is returned as
        ``"repair"`` -- NOT turned into ``gated`` here -- so the runner routes
        it through the repair controller (CLI-09 / WP-8522 BUG-004). A
        rejection with no recoverable fixes is a hard ``"gated"`` block."""
        if self.gate_hook is None:
            return None
        try:
            approved = self.gate_hook(wp, self.plan)
        except Exception as exc:
            wp.status = "gated"
            wp.error = f"gate error: {type(exc).__name__}: {exc}"
            return "gated"
        if approved is False:
            decision = (wp.micro_facts or {}).get("gate_decision") or {}
            verdict = str(decision.get("verdict") or "").strip().lower()
            if verdict == "needs_repair":
                return "repair"
            if verdict in ("rejected", "request_changes"):
                fixes = [str(f).strip()
                         for f in (decision.get("required_fixes") or [])
                         if str(f).strip()]
                reasons = [str(r).strip()
                           for r in (decision.get("reasons") or [])
                           if str(r).strip()]
                if fixes or reasons:
                    return "repair"
            wp.status = "gated"
            reason = _gate_block_reason(decision)
            wp.error = wp.error or (
                "blocked by campaign gate" + (f": {reason}" if reason else ""))
            return "gated"
        return "approved"

    def _gate_fix_text(self, wp: WorkPackage) -> str:
        """The concrete ``required_fixes`` / ``reasons`` a rejected gate
        returned, formatted for the repair context (WP-8522 / BUG-004)."""
        decision = (wp.micro_facts or {}).get("gate_decision") or {}
        fixes = [str(f).strip() for f in (decision.get("required_fixes") or [])
                 if str(f).strip()]
        reasons = [str(r).strip() for r in (decision.get("reasons") or [])
                   if str(r).strip()]
        parts: list[str] = []
        if fixes:
            parts.append("Required fixes:\n"
                         + "\n".join(f"- {f}" for f in fixes))
        if reasons:
            parts.append("Gate reasons:\n"
                         + "\n".join(f"- {r}" for r in reasons))
        return "\n\n".join(parts)

    def _resolve_gate(self, wp: WorkPackage, work_root: Path, ws: Any,
                      step: int, changed: list[str], summary: str,
                      error: str,
                      recommit: Callable[[list[str]], None] | None = None
                      ) -> bool:
        """Resolve the post-apply gate with a bounded repair loop (WP-8522 /
        BUG-004).

        A recoverable rejection (``needs_repair`` / ``rejected`` /
        ``request_changes`` with fixes) feeds the gate's ``required_fixes`` /
        ``reasons`` into a targeted repair, re-marks the WP applied, and
        re-runs the gate -- up to ``max_repair_attempts``. Only after the cap
        is exhausted (or a hard block with no recoverable fixes) is the WP
        left ``gated``/``failed``. ``recommit`` (worktree mode) is called with
        the repaired ``changed`` list after each successful repair. Returns
        True when the WP stays applied, False otherwise.
        """
        work_root_path = Path(work_root)
        is_worktree = work_root_path != self.root
        if is_worktree:
            # Gate before merge (ARCH-03): bookkeeping only, no root ratchet/
            # status until the caller merges the branch after the gate passes.
            self._mark_for_gate(wp, step, changed, summary)
        else:
            self._mark_applied(wp, self.root, step, changed, summary)
        while True:
            verdict = self._gate_verdict(wp)
            if verdict in (None, "approved"):
                return True
            if verdict == "gated":
                return False
            # verdict == "repair"
            if self.repair_controller is None or \
                    wp.repair_attempts >= self.max_repair_attempts:
                wp.status = "gated"
                reason = _gate_block_reason(
                    (wp.micro_facts or {}).get("gate_decision") or {})
                wp.error = wp.error or (
                    "blocked by campaign gate: repair attempts exhausted"
                    + (f" ({reason})" if reason else ""))
                return False
            context = (self._gate_fix_text(wp) or error
                       or "gate requested repair")
            repaired, changed, summary = self._repair_failure(
                wp, work_root, ws, context, step)
            if not repaired:
                return False
            if recommit is not None:
                try:
                    recommit(changed)
                except CampaignError as exc:
                    wp.error = f"commit/merge: {exc}"
                    return False
            if is_worktree:
                self._mark_for_gate(wp, step, changed, summary)
            else:
                self._mark_applied(wp, self.root, step, changed, summary)
            # Loop to re-run the gate on the repaired WP.

    def _journal_hook(self, wp: WorkPackage, ok: bool) -> None:
        self._check_external_pause()
        if self.journal_hook is not None:
            try:
                self.journal_hook(self.plan, wp, "applied" if ok else "failed")
            except Exception as exc:
                logger.debug("journal hook failed: %s", exc)
        if self._externally_paused:
            self._preserve_on_disk_pause()

    # ---------------------------------------------------- completion verdict
    _VERDICT_CHECK_ID = "campaign-verify"

    def _verdict_capture_error(self, exc: BaseException,
                               wp: WorkPackage | None = None) -> None:
        detail = f"completion verdict store error: {type(exc).__name__}: {exc}"
        self._verdict_error = detail
        if wp is not None and wp.status == "applied":
            wp.status = "failed"
            wp.error = detail

    @staticmethod
    def _safe_changed_paths(paths: Iterable[str]) -> list[str]:
        out: list[str] = []
        for raw in paths or ():
            text = str(raw or "").replace("\\", "/").strip()
            while text.startswith("./"):
                text = text[2:]
            if not text or text.startswith("/") or (
                    len(text) >= 2 and text[1] == ":"):
                continue
            parts = [p for p in text.split("/") if p not in ("", ".")]
            if not parts or any(p == ".." for p in parts):
                continue
            norm = "/".join(parts)
            if norm not in out:
                out.append(norm)
        return out

    def _verdict_ensure_wp(self, wp: WorkPackage) -> bool:
        """Create the authoritative task/check for one WP when absent."""
        store = self.verdict_store
        if store is None:
            return False
        try:
            from .completion_verdict import InvalidStoreError, validate_campaign_check
            command = self._approved_commands.get(wp.wp_id)
            if command is None:
                raise InvalidStoreError("work package missing from approved plan")
            if wp.wp_id in store.list_tasks():
                validate_campaign_check(store.snapshot_task(wp.wp_id), command)
                self._registered_tasks.add(wp.wp_id)
                return True
            if wp.wp_id in self._registered_tasks:
                raise InvalidStoreError("registered acceptance task disappeared")
            store.create_task(
                wp.wp_id,
                objective=wp.description or wp.title or wp.wp_id,
                requirements=[{
                    "id": "R1",
                    "text": wp.description or wp.title or wp.wp_id,
                    "mandatory": True,
                }],
                checks=[{
                    "id": self._VERDICT_CHECK_ID,
                    "requirement_ids": ["R1"],
                    "command": command,
                    "files": [],
                    "mandatory": True,
                    "protected": True,
                }],
                revision="rev-1",
                changed_files=[],
            )
            self._registered_tasks.add(wp.wp_id)
            return True
        except Exception as exc:  # CompletionVerdictError + IO validation
            from .completion_verdict import CompletionVerdictError
            if isinstance(exc, CompletionVerdictError):
                self._verdict_capture_error(exc, wp)
                return False
            raise

    def _verdict_record_wp(self, wp: WorkPackage, *, ok: bool,
                           changed: Iterable[str] = (),
                           error: str = "",
                           test_observed: bool = False,
                           test_execution: Mapping[str, Any] | None = None
                           ) -> None:
        """Persist one WP outcome (files, check result/blocker, stop reason)."""
        store = self.verdict_store
        if store is None:
            return
        from .completion_verdict import CompletionVerdictError
        try:
            if not self._verdict_ensure_wp(wp):
                return
            task = store.snapshot_task(wp.wp_id)
            rev = str(task.get("current_revision") or "rev-1")
            paths = self._safe_changed_paths(changed)
            if paths:
                store.record_file_change(wp.wp_id, paths, revision=rev)
            checks = list(task.get("checks") or [])
            check_ids = [str(c.get("id")) for c in checks if c.get("id")]
            status = str(wp.status or "").strip()
            explicit = bool(
                wp.test_command
                and isinstance(wp.micro_facts, dict)
                and wp.micro_facts.get("_test_command_explicit"))
            if status == "blocked":
                reason = error or str(wp.error or "") or "work package blocked"
                for cid in check_ids:
                    store.record_blocker(wp.wp_id, cid, reason, revision=rev)
                store.record_stop(wp.wp_id, "blocked", reason, revision=rev)
            elif status in ("failed", "gated") or not ok:
                reason = error or str(wp.error or "") or "work package failed"
                output = reason
                if isinstance(test_execution, Mapping):
                    current = str(test_execution.get("output") or "")
                    if current:
                        output = current
                for cid in check_ids:
                    store.record_check_result(
                        wp.wp_id, cid, revision=rev, exit_code=1,
                        output=output, source="campaign-runner")
            elif explicit and test_observed and isinstance(
                    test_execution, Mapping):
                # Only a real test execution from THIS run can record a pass;
                # stale _test_output or a missing current-run marker cannot.
                output = str(test_execution.get("output") or "")
                exec_command = str(test_execution.get("command") or "")
                snapshot = test_execution.get("snapshot")
                targets = [cid for cid in check_ids
                           if cid == self._VERDICT_CHECK_ID]
                if not targets:
                    targets = [
                        str(c.get("id")) for c in checks
                        if c.get("id") and str(c.get("command") or "")
                        == exec_command
                    ]
                for cid in targets:
                    store.record_check_result(
                        wp.wp_id, cid, revision=rev, exit_code=0,
                        output=output or "test command passed",
                        command=exec_command,
                        source="campaign-runner",
                        execution_snapshot=(
                            snapshot if isinstance(snapshot, Mapping) else None
                        ))
            self._verdict_recorded.add(wp.wp_id)
        except Exception as exc:  # noqa: BLE001 - store errors fail closed
            if isinstance(exc, CompletionVerdictError):
                self._verdict_capture_error(exc, wp)
                return
            raise

    def _verdict_record_budget_exhausted(self, wp: WorkPackage,
                                         detail: str) -> None:
        """Record budget/deadline exhaustion for a WP (never as a blocker)."""
        store = self.verdict_store
        if store is None:
            return
        from .completion_verdict import CompletionVerdictError
        try:
            if wp.wp_id not in store.list_tasks():
                if not self._verdict_ensure_wp(wp):
                    return
            store.record_budget_exhausted(
                wp.wp_id, detail=str(detail or "campaign budget exhausted"))
            self._verdict_recorded.add(wp.wp_id)
        except Exception as exc:  # noqa: BLE001 - store errors fail closed
            if isinstance(exc, CompletionVerdictError):
                self._verdict_capture_error(exc, wp)
                return
            raise

    def record_wp_blocked(self, wp: WorkPackage, reason: str) -> None:
        """Record a WP blocked outside execute_wp (e.g. missing dependency)."""
        if self.verdict_store is None:
            return
        self._verdict_ensure_wp(wp)
        self._verdict_record_wp(wp, ok=False, changed=list(wp.changed_files or []),
                                error=reason)

    def record_wp_budget_exhausted(self, wp: WorkPackage, reason: str) -> None:
        """Record a WP stopped by budget/deadline exhaustion."""
        if self.verdict_store is None:
            return
        self._verdict_record_budget_exhausted(wp, reason)

    def _reverify_invalidated_wps(
        self, items: list[WorkPackage]
    ) -> list[str]:
        """Re-run invalidated declared acceptance checks on the final workspace.

        Multi-WP campaigns execute later WPs after earlier WPs passed, which
        invalidates earlier whole-workspace ``scope_snapshot`` receipts. Rather
        than weakening new-file/modify/delete invalidation, re-run each
        invalidated applied WP's explicit declared ``test_command`` against
        ``self.root`` so every passing receipt is genuinely observed on the
        final workspace (and any cross-WP regression fails closed).
        """
        store = self.verdict_store
        if store is None or self._verdict_error or not self._run_test_commands:
            return []
        from .completion_verdict import CompletionVerdictError
        failed_ids: list[str] = []
        with self._merge_lock:
            multi_worktree = len(self._worktree_applied_wps) > 1
            worktree_ids = set(self._worktree_applied_wps)
        for wp in items:
            if str(wp.status or "") != "applied":
                continue
            explicit = bool(
                wp.test_command
                and isinstance(wp.micro_facts, dict)
                and wp.micro_facts.get("_test_command_explicit"))
            if not explicit:
                continue
            try:
                if wp.wp_id not in store.list_tasks():
                    continue
                verdict = store.evaluate(wp.wp_id)
                checks = list(verdict.get("checks") or [])
                needs_wt_reverify = multi_worktree and wp.wp_id in worktree_ids
                targets = [
                    str(c.get("id")) for c in checks
                    if c.get("id")
                    and (str(c.get("id")) == self._VERDICT_CHECK_ID
                         or str(c.get("command") or "")
                         == str(wp.test_command or ""))
                    and (c.get("status") == "invalidated"
                         or (needs_wt_reverify
                             and c.get("status") == "passed"))
                ]
                if not targets:
                    continue
                self._test_executions.pop(wp.wp_id, None)
                test_ok, test_detail = self._run_wp_test_command(wp, self.root)
                execution = self._test_executions.pop(wp.wp_id, None) or {}
                rev = str(verdict.get("revision") or "rev-1")
                exec_command = str(execution.get("command")
                                   or wp.test_command or "")
                snapshot = execution.get("snapshot")
                if test_ok:
                    for cid in targets:
                        store.record_check_result(
                            wp.wp_id, cid, revision=rev, exit_code=0,
                            output=test_detail or "test command passed",
                            command=exec_command,
                            source="campaign-runner",
                            execution_snapshot=(snapshot
                                                if isinstance(snapshot, Mapping)
                                                else None))
                else:
                    err = (test_detail
                           or f"test command {wp.test_command!r} failed "
                              "during final workspace re-verification")
                    for cid in targets:
                        store.record_check_result(
                            wp.wp_id, cid, revision=rev, exit_code=1,
                            output=err,
                            command=exec_command,
                            source="campaign-runner")
                    wp.status = "failed"
                    wp.error = err
                    self._journal_hook(wp, False)
                    failed_ids.append(wp.wp_id)
                if needs_wt_reverify:
                    with self._merge_lock:
                        self._worktree_applied_wps.discard(wp.wp_id)
            except Exception as exc:  # noqa: BLE001 - store errors fail closed
                if isinstance(exc, CompletionVerdictError):
                    self._verdict_capture_error(exc, wp)
                    return failed_ids
                raise
        return failed_ids

    def sync_verdict_states(
        self,
        wps: Iterable[WorkPackage] | None = None,
        *,
        reverify: bool = True,
    ) -> list[str]:
        """Ensure every WP has a task, record terminal WPs, and re-verify
        invalidated earlier WPs against the final workspace.

        Returns the list of ``wp_id`` values that failed re-verification.
        """
        store = self.verdict_store
        if store is None:
            return []
        items = list(wps) if wps is not None else list(self.plan.work_packages)
        for wp in items:
            if not self._verdict_ensure_wp(wp):
                continue
            if wp.wp_id in self._verdict_recorded:
                continue
            status = str(wp.status or "")
            if status in ("failed", "blocked", "gated"):
                self._verdict_record_wp(
                    wp, ok=False, changed=list(wp.changed_files or []),
                    error=str(wp.error or "") or f"work package {status}")
            # Applied/pending/running WPs get a task but never a fabricated
            # pass: only an observed test command execution can record one.
        if reverify:
            return self._reverify_invalidated_wps(items)
        return []

    def verdict_summary_state(self, *, budget_reason: str = "") -> tuple[str, dict[str, Any] | None]:
        """Aggregate store state across the plan's WPs (fail closed)."""
        store = self.verdict_store
        if store is None:
            return "", None
        if self._verdict_error:
            from .completion_verdict import FAILED
            return FAILED, None
        try:
            report = store.campaign_report(
                [str(w.wp_id) for w in self.plan.work_packages],
                approved_commands=self._approved_commands, budget_reason=budget_reason)
            return str(report.get("state") or ""), report
        except Exception as exc:  # noqa: BLE001
            from .completion_verdict import CompletionVerdictError, FAILED
            if isinstance(exc, CompletionVerdictError):
                self._verdict_capture_error(exc)
                return FAILED, None
            raise

    def _default_executor(self, wp: WorkPackage, ctx: WPExecutionContext) -> Any:
        # CAMPAIGN-03: never silently succeed with "nothing changed". A real
        # executor must be wired in; a campaign that reaches the default is a
        # misconfiguration, so fail the package loudly.
        return {"ok": False,
                "error": "no wp_executor configured; refusing silent no-op",
                "changed_files": []}

    def _normalise_result(self, wp: WorkPackage, result: Any,
                          ws: Any
                          ) -> tuple[bool, str, str, list[str], bool,
                                     dict[str, Any]]:
        changed = list(ws.changed_files())
        usage = self._result_usage(result)
        no_change_needed = False
        if isinstance(result, dict):
            ok = bool(result.get("ok", True))
            summary = str(result.get("summary") or "")
            error = str(result.get("error") or "")
            no_change_needed = bool(result.get("no_change_needed") or False)
            # BUG-003: an executor that reported a red verification gate must
            # fail the WP even if it returned ``ok=True`` (defense in depth).
            verification_failed = result.get("verification_failed")
            if verification_failed:
                ok = False
                error = error or str(verification_failed)
            if "changed_files" in result:
                changed = list(result.get("changed_files") or [])
            return ok, summary, error, changed, no_change_needed, usage
        if isinstance(result, str):
            return True, result, "", changed, False, usage
        if result is None:
            return True, "", "", changed, False, usage
        ok = bool(getattr(result, "ok", True))
        no_change_needed = bool(getattr(result, "no_change_needed", False))
        return (ok, str(getattr(result, "summary", "") or ""),
                str(getattr(result, "error", "") or ""), changed,
                no_change_needed, usage)

    @staticmethod
    def _result_usage(result: Any) -> dict[str, Any]:
        """Token/cost usage reported by a WP executor.

        Missing values are marked ``unknown``/``missing`` evidence rather than
        being presented as confirmed zero; the numeric legacy fields remain
        for existing journal consumers."""
        usage: dict[str, Any] = {
            "tokens_in": 0, "tokens_out": 0, "cached_tokens": 0,
            "cost_usd": 0.0, "cost_micro_usd": None,
            "usage_status": "missing", "usage_complete": False,
            "usage_evidence": "missing", "usage_observed": False,
        }
        if not isinstance(result, dict):
            return usage
        observed = False
        for key in ("tokens_in", "tokens_out", "cached_tokens"):
            if key in result and result.get(key) is not None:
                observed = True
                try:
                    usage[key] = max(0, int(result.get(key) or 0))
                except (TypeError, ValueError):
                    usage[key] = 0
        if "cost_usd" in result and result.get("cost_usd") is not None:
            observed = True
            try:
                usage["cost_usd"] = max(0.0, float(result.get("cost_usd") or 0.0))
            except (TypeError, ValueError):
                usage["cost_usd"] = 0.0
        if "cost_micro_usd" in result and result.get("cost_micro_usd") is not None:
            try:
                usage["cost_micro_usd"] = int(result.get("cost_micro_usd"))
            except (TypeError, ValueError):
                usage["cost_micro_usd"] = None
        if not observed:
            return usage
        usage["usage_observed"] = True
        status = str(result.get("usage_status") or "").strip().lower()
        complete = result.get("usage_complete")
        evidence = str(result.get("usage_evidence") or "").strip().lower()
        if complete is None:
            # Legacy executor reports are not independently evidenced.
            complete = False
            status = status or "legacy_unverified"
            evidence = evidence or "legacy_unverified"
        else:
            complete = bool(complete)
            status = status or ("complete" if complete else "partial")
            evidence = evidence or ("reported" if complete else "partial")
        if status == "complete" and not complete:
            status = "partial"
        usage["usage_status"] = status
        usage["usage_complete"] = complete
        usage["usage_evidence"] = evidence
        if usage.get("cost_micro_usd") is None and observed:
            try:
                usage["cost_micro_usd"] = int(round(
                    float(usage["cost_usd"]) * 1_000_000))
            except (TypeError, ValueError):
                usage["cost_micro_usd"] = None
        return usage

    def _record_usage(self, wp: WorkPackage, usage: dict[str, Any]) -> None:
        """Stash a WP's token/cost usage evidence on ``micro_facts['_usage']``."""
        if not isinstance(usage, dict) or not usage:
            return
        numeric_keys = ("tokens_in", "tokens_out", "cached_tokens",
                        "cost_usd", "cost_micro_usd")
        observed = bool(usage.get("usage_observed"))
        if not observed and not any(usage.get(k) for k in numeric_keys):
            return
        if not isinstance(wp.micro_facts, dict):
            wp.micro_facts = {}
        previous = wp.micro_facts.get("_usage") or {}
        merged: dict[str, Any] = dict(previous)
        for key in numeric_keys:
            prev_val = previous.get(key)
            new_val = usage.get(key)
            if key == "cost_micro_usd":
                if prev_val is None and new_val is None:
                    merged[key] = None
                else:
                    try:
                        merged[key] = int(prev_val or 0) + int(new_val or 0)
                    except (TypeError, ValueError):
                        merged[key] = None
                continue
            if key == "cost_usd":
                try:
                    merged[key] = float(prev_val or 0.0) + float(new_val or 0.0)
                except (TypeError, ValueError):
                    merged[key] = 0.0
            else:
                try:
                    merged[key] = int(prev_val or 0) + int(new_val or 0)
                except (TypeError, ValueError):
                    merged[key] = 0
        # Preserve conservative evidence aggregation across repair attempts.
        statuses = [str(previous.get("usage_status") or ""),
                    str(usage.get("usage_status") or "")]
        statuses = [s for s in statuses if s]
        if any(s in ("missing", "missing_usage") for s in statuses):
            merged["usage_status"] = "missing"
        elif any(s in ("partial", "legacy_unverified") for s in statuses):
            merged["usage_status"] = "partial"
        elif "complete" in statuses:
            merged["usage_status"] = "complete"
        else:
            merged["usage_status"] = statuses[-1] if statuses else "missing"
        complete_vals = [v for v in (previous.get("usage_complete"),
                                     usage.get("usage_complete"))
                         if v is not None]
        merged["usage_complete"] = bool(complete_vals) and all(complete_vals)
        evs = [str(previous.get("usage_evidence") or ""),
               str(usage.get("usage_evidence") or "")]
        evs = [e for e in evs if e]
        merged["usage_evidence"] = (
            "missing" if "missing" in evs else
            "legacy_unverified" if "legacy_unverified" in evs else
            (evs[-1] if evs else "missing"))
        merged["usage_observed"] = True
        wp.micro_facts["_usage"] = merged
        wp.micro_facts["_usage_id"] = uuid.uuid4().hex
        try:
            cost = float(usage.get("cost_usd") or 0.0)
        except (TypeError, ValueError):
            cost = 0.0
        if cost <= 0:
            return
        with self._step_lock:
            self._spent_usd += cost

    @staticmethod
    def _refuse_silent_noop(ok: bool, error: str, changed: list[str],
                            no_change_needed: bool
                            ) -> tuple[bool, str, list[str]]:
        """CAMPAIGN-03: a successful WP that changed nothing and did not
        declare ``no_change_needed`` (a genuinely settled/read-only package)
        is a silent no-op -- refuse to mark it ``applied``."""
        if not ok or changed or no_change_needed:
            return ok, error, changed
        return (False,
                "work package applied with no file changes and did not set "
                "no_change_needed; refusing to mark it applied", [])

    def _run_wp_test_command(self, wp: WorkPackage, work_root: Path,
                             changed: Iterable[str] = ()
                             ) -> tuple[bool, str]:
        """Run a WP's *author-declared* test command in ``work_root`` after its
        edits land (CLI-11), capturing the output into
        ``wp.micro_facts['_test_output']`` so review packets carry real test
        evidence. Returns ``(ok, detail)``.

        Skipped (returns ``(True, "")``) when test running is disabled, when the
        WP has no test command, or when the command was auto-defaulted rather
        than explicitly declared -- the runner must not fire a best-guess pytest
        at a project that has no such suite. A non-zero exit fails the WP and
        rolls the package back via the normal failure path.
        """
        if not self._run_test_commands:
            return True, ""
        command = str(wp.test_command or "").strip()
        if not isinstance(wp.micro_facts, dict):
            wp.micro_facts = {}
        if not wp.micro_facts.get("_test_command_explicit"):
            command = ""
        if self.verdict_store is not None and command != self._approved_commands.get(wp.wp_id):
            return False, "refusing substituted test command"
        if not command:
            return True, ""
        from . import policy, proc, safety, sandbox, security
        cfg = self.cfg
        # Cross-platform command tokenizer (Windows path backslashes survive),
        # never a raw POSIX `shlex.split` + `subprocess.run`.
        try:
            argv = proc.split_command(command)
        except ValueError as exc:
            detail = f"test command {command!r} could not be parsed: {exc}"
            wp.micro_facts["_test_output"] = detail
            return False, detail
        if not argv:
            detail = f"test command {command!r} parsed to no argv"
            wp.micro_facts["_test_output"] = detail
            return False, detail
        # Read-only safe mode never runs a test command (ARCH-04).
        if getattr(cfg, "safe_mode", False):
            detail = ("test command refused: safe mode is on (read-only); no "
                      "shell or test execution")
            wp.micro_facts["_test_output"] = detail
            return False, detail
        # Unified policy gate, fail closed (deny + quarantine "ask" both refuse).
        try:
            decision = policy.enforce(cfg, "run", command, root=work_root)
        except Exception as exc:
            detail = (f"test command {command!r} denied by policy: policy "
                      f"evaluation error: {exc}")
            wp.micro_facts["_test_output"] = detail
            return False, detail
        if decision is not None and getattr(decision, "decision", "") == "deny":
            detail = (f"test command {command!r} denied by policy "
                      f"({getattr(decision, 'matched_rule', '')}): "
                      f"{getattr(decision, 'reason', '')}")
            wp.micro_facts["_test_output"] = detail
            return False, detail
        if decision is not None and getattr(decision, "decision", "") == "ask":
            refusal = security.resolve_quarantine_ask(decision, "run", command)
            if refusal:
                detail = f"test command {command!r} refused: {refusal}"
                wp.micro_facts["_test_output"] = detail
                return False, detail
        # Sanitized child env: never leak raw `os.environ` API keys (ARCH-04).
        env = safety.child_env(cfg)
        # OS sandbox wrap, honouring `sandbox_mode` (and win_restricted, which
        # is applied inside `proc.run`).
        try:
            run_argv, _note = sandbox.wrap(argv, cfg, work_root)
        except sandbox.SandboxRefused as exc:
            detail = f"test command {command!r} sandbox refused: {exc}"
            wp.micro_facts["_test_output"] = detail
            return False, detail
        from .completion_verdict import CompletionVerdictError

        paths = self._safe_changed_paths(changed or wp.changed_files or ())

        def snapshot():
            return self.verdict_store.capture_execution_snapshot(
                wp.wp_id, self._VERDICT_CHECK_ID, extra_paths=paths, work_root=work_root)

        try:
            if self.verdict_store is not None:
                if not self._verdict_ensure_wp(wp):
                    return False, self._verdict_error
                before = snapshot()
            rc, out, stopped, _elapsed = proc.run(
                run_argv, cwd=work_root, timeout=600, max_output=8000, env=env,
                windows_sandbox=sandbox.windows_sandbox_active(cfg, root=work_root),
                sandbox_mode=sandbox.effective_sandbox_mode(cfg, root=work_root))
            if self.verdict_store is not None and rc == 0:
                after = snapshot()
                if any(before[k] != after[k] for k in before if k != "captured_at"):
                    detail = "workspace changed during acceptance command"
                    wp.micro_facts["_test_output"] = detail
                    return False, detail
        except CompletionVerdictError as exc:
            self._verdict_capture_error(exc, wp)
            return False, self._verdict_error
        except (OSError, ValueError) as exc:
            detail = (f"test command {command!r} could not run: "
                      f"{type(exc).__name__}: {exc}")
            wp.micro_facts["_test_output"] = detail
            return False, detail
        if stopped == "error":
            detail = f"test command {command!r} could not run: {out}"
            wp.micro_facts["_test_output"] = detail
            return False, detail
        output = (out or "").strip()
        wp.micro_facts["_test_output"] = output
        execution: dict[str, Any] = {
            "command": command,
            "exit_code": rc,
            "output": output,
            "ok": rc == 0,
            "kind": "executed",
            "observed_at": time.time(),
        }
        if self.verdict_store is not None and rc == 0:
            execution["snapshot"] = before
        self._test_executions[wp.wp_id] = execution
        if rc != 0:
            return False, (f"test command {command!r} failed "
                           f"(exit {rc})")
        return True, output

    # B-17: a campaign WP can run 5-20 minutes per task with zero console
    # output; a periodic heartbeat lets an operator tell a slow prefill from
    # a genuine hang. Class attribute so tests can shorten the interval.
    _HEARTBEAT_INTERVAL_S = 30.0

    def _heartbeat(self, wp: WorkPackage):
        """Context manager printing a liveness line every interval while the
        wrapped WP execution runs (B-17). The thread is a daemon and is
        always stopped on exit; fast WPs never print a single line."""
        import contextlib

        @contextlib.contextmanager
        def _cm():
            stop = threading.Event()
            started = time.monotonic()
            interval = max(0.01, float(self._HEARTBEAT_INTERVAL_S))

            def _beat():
                while not stop.wait(interval):
                    elapsed = int(time.monotonic() - started)
                    try:
                        print(f"  [campaign {wp.wp_id}] still running "
                              f"({elapsed}s elapsed)...", flush=True)
                    except Exception:
                        return

            thread = threading.Thread(
                target=_beat, name=f"campaign-heartbeat-{wp.wp_id}",
                daemon=True)
            thread.start()
            try:
                yield
            finally:
                stop.set()
                thread.join(timeout=1.0)

        return _cm()

    def _ensure_usage_capture(self) -> Any:
        """Bind a durable capture ledger for the campaign (uncapped or capped)."""
        try:
            from . import billing
            from . import session_ctx as _sctx
            if self.cfg is None:
                self.cfg = self._default_cfg()
            if self.cfg is None:
                return None
            led = self._usage_ledger or billing.current_ledger(self.cfg)
            if led is None:
                led = billing.create_task_ledger(
                    str(self.plan.campaign_id),
                    strict=bool(getattr(self.cfg, "strict_cost_budget", False)),
                    max_cost_usd=float(getattr(self.cfg, "max_cost", 0.0) or 0.0),
                    workspace_root=self.root,
                )
                try:
                    self.cfg._billing_ledger = led
                except Exception:
                    pass
            self._usage_ledger = led
            _sctx.bind_usage_ledger(
                self.cfg, led,
                root_task_id=str(self.plan.campaign_id),
                campaign_id=str(self.plan.campaign_id),
                session_id=str(self._campaign_session_id or ""),
                parent_task_id=str(self._campaign_session_id or self.plan.campaign_id),
                actor="campaign",
                role="coordinator",
                site="campaign",
            )
            return led
        except Exception:
            return None

    def _execute(self, wp: WorkPackage, work_root: Path,
                 ws: Any) -> Any:
        self._ensure_usage_capture()
        try:
            from . import session_ctx as _sctx
            if not isinstance(wp.micro_facts, dict):
                wp.micro_facts = {}
            # WP-9319/F06a: the retry counter lives in runner state, not in
            # ``micro_facts`` -- handoffs and publish payloads copy user facts
            # whole, so an internal marker there would leak into them.
            attempt = self._exec_attempts.get(wp.wp_id, 0) + 1
            self._exec_attempts[wp.wp_id] = attempt
            _sctx.apply_usage_lineage(
                self.cfg,
                root_task_id=str(self.plan.campaign_id),
                campaign_id=str(self.plan.campaign_id),
                session_id=str(self._campaign_session_id or ""),
                parent_task_id=str(self._campaign_session_id
                                   or self.plan.campaign_id),
                child_id=str(wp.wp_id),
                actor="campaign",
                role=("verifier" if str(wp.wp_id).lower().startswith(
                    ("verify", "review", "gate")) else "worker"),
                site="campaign",
                retry_of=(str(wp.wp_id) if attempt > 1 else ""),
                attempt_index=attempt,
                model_version=str(getattr(self.cfg, "model_version", "") or ""),
            )
            try:
                self.cfg._child_task_id = str(wp.wp_id)
                self.cfg._parent_task_id = str(self._campaign_session_id
                                               or self.plan.campaign_id)
                self.cfg._session_id = str(self._campaign_session_id or "")
                self.cfg._campaign_id = str(self.plan.campaign_id)
                self.cfg._attempt_id = attempt
            except Exception:
                pass
            # WP-9621 B: campaign work-package workers carry durable lineage
            # and the canonical ledger scope but never cutover policy-write
            # rights; machine surfaces present a delegated authority (refused).
            try:
                self.cfg._cutover_delegated = True
            except Exception:
                pass
        except Exception:
            pass
        tdec = resolve_wp_thinking_decision(wp, self.plan, self.cfg)
        self._emit("wp_thinking_policy", wp, tdec)
        try:
            from . import events as events_mod
            ev_fields = dict(tdec)
            ev_fields["thinking_category"] = ev_fields.pop("category", "")
            events_mod.get(self.root, self.cfg).emit(
                "campaign_wp_thinking",
                session_id=self._campaign_session_id or self.plan.campaign_id,
                campaign_id=self.plan.campaign_id,
                **ev_fields,
            )
        except Exception:
            pass
        ctx = WPExecutionContext(
            wp=wp,
            root=Path(work_root),
            worktree_path=wp.worktree_path or "",
            ws=ws,
            index=self.index,
            cfg=self.cfg,
            handoffs=self._build_handoffs(wp),
            blackboard=self.blackboard,
            session_store=self._session_store,
            session_branch_id=wp.session_branch_id or "",
            campaign_session_id=self._campaign_session_id,
            thinking_decision=tdec,
        )
        executor = self.wp_executor or self._default_executor
        wid = wp.wp_id
        approved = self._approved_commands.get(wid, "")
        try:
            result = executor(wp, ctx)
        finally:
            explicit = isinstance(wp.micro_facts, dict) and bool(
                wp.micro_facts.get("_test_command_explicit"))
            substituted = (wp.wp_id != wid or
                           (str(wp.test_command or "").strip() if explicit else "")
                           != approved)
            if substituted and self.verdict_store is not None:
                wp.wp_id = wid
                wp.test_command = approved
                if not isinstance(wp.micro_facts, dict):
                    wp.micro_facts = {}
                wp.micro_facts["_test_command_explicit"] = bool(approved)
        if substituted and self.verdict_store is not None:
            return {**(result if isinstance(result, dict) else {}),
                    "ok": False, "error": "refusing substituted test command"}
        return result

    def _mark_applied(self, wp: WorkPackage, root: Path, step: int,
                      changed: list[str], summary: str) -> None:
        """Mark a successfully-applied WP green (ratchet, status, reindex,
        publish) without running the gate."""
        from . import ratchet
        try:
            ratchet.green(root, step)
        except Exception as exc:
            logger.debug("ratchet.green failed: %s", exc)
        wp.ratchet_id = str(step)
        wp.handoff_brief = summary
        wp.status = "applied"
        wp.error = None
        wp.changed_files = list(changed or [])
        self._reindex_changed(self.index, changed, self.cfg)
        self._publish_findings(wp, changed)

    def _mark_for_gate(self, wp: WorkPackage, step: int, changed: list[str],
                       summary: str) -> None:
        """Pre-gate bookkeeping only (worktree mode): record the step/summary/
        changed files so the gate hook and review packet see the real work,
        WITHOUT ``ratchet.green``, ``status="applied"``, reindex or publish --
        those land only after the gate passes and (in worktree mode) the branch
        is merged into the campaign root (ARCH-03)."""
        wp.ratchet_id = str(step)
        wp.handoff_brief = summary
        wp.changed_files = list(changed or [])
        wp.error = None

    def _repair_failure(self, wp: WorkPackage, work_root: Path, ws: Any,
                        error: str, step: int
                        ) -> tuple[bool, list[str], str]:
        """Route a failed WP through the ``RepairEscalationController`` (CLI-09).

        Feeds the concrete failure output into each repair attempt (via
        ``wp.micro_facts['_repair_context']``), re-runs the executor and the
        WP's test command on every attempt, and returns
        ``(repaired, changed, summary)``. With no controller wired, returns
        ``(False, [], '')`` so the legacy rollback path stays intact.
        """
        template = self.repair_controller
        if template is None:
            return False, [], ""

        holder: dict[str, Any] = {"changed": [], "summary": ""}

        def _repair(profile: str, w: WorkPackage) -> bool:
            if not isinstance(w.micro_facts, dict):
                w.micro_facts = {}
            w.micro_facts["_repair_context"] = str(error or w.error or "")
            w.profile_tier = profile
            try:
                with self._heartbeat(w):
                    result = self._execute(w, work_root, ws)
            except Exception as exc:
                w.error = f"{type(exc).__name__}: {exc}"
                return False
            ok, summary, err, changed, no_change_needed, usage = \
                self._normalise_result(w, result, ws)
            self._record_usage(w, usage)
            ok, err, changed = self._refuse_silent_noop(
                ok, err, changed, no_change_needed)
            if not ok:
                w.error = err or error
                return False
            test_ok, detail = self._run_wp_test_command(w, work_root, changed)
            if not test_ok:
                w.error = detail or f"test command {w.test_command!r} failed"
                return False
            holder["changed"] = list(changed or [])
            holder["summary"] = summary
            w.changed_files = list(changed or [])
            w.error = None
            return True

        # Build a fresh controller from the shared template so parallel WPs
        # never race on the shared repair/verify callables. The controller runs
        # against the isolated `work_root` (the worktree in worktree mode, the
        # campaign root in serial mode), so Phase-1 autofix/rollback never touch
        # the campaign root from inside a parallel worktree WP (ARCH-03).
        work_root_path = Path(work_root)
        is_worktree = work_root_path != self.root
        if is_worktree:
            # Never roll back the campaign root's ratchet/checkpoint across
            # parallel WPs: a worktree failure is isolated to the worktree
            # (which is preserved for inspection), never wiped via the root.
            def _worktree_rollback(_root: Path, _wp: WorkPackage) -> str:
                return "worktree preserved"
            rollback: Any = _worktree_rollback
        else:
            rollback = getattr(template, "rollback", None)

        from .campaign_gates import RepairEscalationController
        controller = RepairEscalationController(
            work_root_path,
            cfg=getattr(template, "cfg", None),
            max_repair_attempts=getattr(template, "max_repair_attempts", 2),
            worker_profile=getattr(template, "worker_profile", ""),
            escalation_profile=getattr(template, "escalation_profile", ""),
            autofix=getattr(template, "autofix", None),
            codemod=getattr(template, "codemod", None),
            repair=_repair,
            verify=lambda w: True,
            rollback=rollback,
            preserve_candidate=getattr(template, "preserve_candidate", None),
            notify=getattr(template, "notify", None),
            enforcer=getattr(template, "policy_enforcer", None),
        )
        # Give the controller's default rollback the same green-step reference
        # the legacy path rolls back to.
        wp.ratchet_id = str(step)
        try:
            outcome = controller.run(wp)
        except Exception as exc:  # noqa: BLE001 - policy denial must not crash
            wp.error = f"repair: {type(exc).__name__}: {exc}"
            wp.status = "failed"
            return False, holder["changed"], holder["summary"]
        if not outcome.ok:
            return False, holder["changed"], holder["summary"]
        return True, holder["changed"], holder["summary"]

    # ------------------------------------------------------------ execution
    def execute_wp(self, wp: WorkPackage) -> dict[str, Any]:
        """Run one work package (standalone or as part of ``run``).

        Raises :class:`CampaignApprovalRequiredError` unless the plan is
        approved, before any file is created or modified.
        """
        self._require_approved()
        self._ensure_environment()
        self._bind_campaign_session()
        # ARCH-03: refuse to launch a work package once the plan's wall-clock
        # deadline or cumulative dollar budget is exhausted.
        budget_reason = self._budget_stop_reason()
        if budget_reason:
            wp.status = "paused"
            wp.error = f"campaign budget exhausted ({budget_reason})"
            self._journal_hook(wp, False)
            self._emit("wp_end", wp)
            if self.verdict_store is not None:
                self._verdict_record_budget_exhausted(wp, wp.error)
            return {"ok": False, "wp_id": wp.wp_id, "status": "paused",
                    "budget": budget_reason, "changed": []}
        if not self._wp_by_id:
            self._wp_by_id = {w.wp_id: w for w in self.plan.work_packages}
        self._bind_session(wp)
        if isinstance(wp.micro_facts, dict):
            wp.micro_facts.pop("_usage", None)
            wp.micro_facts.pop("_usage_id", None)
        if self.verdict_store is not None and not self._verdict_ensure_wp(wp):
            wp.status, wp.error = "failed", self._verdict_error
            self._journal_hook(wp, False)
            return {"ok": False, "wp_id": wp.wp_id, "status": "failed",
                    "changed": []}
        self._test_executions.pop(wp.wp_id, None)
        if self._worktree_mode:
            result = self._execute_wp_worktree(wp)
        else:
            result = self._execute_wp_serial(wp)
        execution = self._test_executions.pop(wp.wp_id, None)
        if self.verdict_store is not None:
            explicit_test_observed = bool(
                wp.test_command
                and isinstance(wp.micro_facts, dict)
                and wp.micro_facts.get("_test_command_explicit")
                and isinstance(execution, dict)
                and execution.get("kind") == "executed"
                and execution.get("ok") is True
                and result.get("ok"))
            self._verdict_record_wp(
                wp, ok=bool(result.get("ok")),
                changed=list(result.get("changed") or wp.changed_files or []),
                error=str(wp.error or ""),
                test_observed=explicit_test_observed,
                test_execution=execution)
            if self._verdict_error and wp.status == "failed":
                result = dict(result)
                result["ok"] = False
                result["status"] = "failed"
        return result

    def _execute_wp_serial(self, wp: WorkPackage) -> dict[str, Any]:
        from . import checkpoints, ratchet
        from .workspace_overlay import VirtualWorkspace

        root = self.root
        self._emit("wp_start", wp)
        wp.status = "running"
        wp.error = None
        if not self._acquire_locks(wp):
            wp.status = "blocked"
            self._journal_hook(wp, False)
            self._emit("wp_end", wp)
            return {"ok": False, "wp_id": wp.wp_id, "status": "blocked",
                    "changed": []}
        checkpoint = checkpoints.create_checkpoint(
            root, label=f"campaign:{wp.wp_id}", mode="task")
        wp.checkpoint_id = str(checkpoint.get("id") or "")
        step = self._next_step()
        ratchet.begin(root, step, task=wp.title)
        ws = VirtualWorkspace(root, apply=True, cfg=self.cfg)
        ok = False
        summary = ""
        error = ""
        changed: list[str] = []
        try:
            try:
                with self._heartbeat(wp):
                    result = self._execute(wp, root, ws)
                (ok, summary, error, changed, no_change_needed,
                 usage) = self._normalise_result(wp, result, ws)
                self._record_usage(wp, usage)
                ok, error, changed = self._refuse_silent_noop(
                    ok, error, changed, no_change_needed)
            except Exception as exc:
                ok, summary, error, changed = False, "", \
                    f"{type(exc).__name__}: {exc}", list(ws.changed_files())

            if ok:
                test_ok, test_detail = self._run_wp_test_command(wp, root, changed)
                if not test_ok:
                    ok = False
                    error = test_detail or \
                        f"test command {wp.test_command!r} failed"

            # CLI-09: a failed test command / frontend / verification run goes
            # through the repair controller (when wired) before escalating or
            # rolling back.
            if not ok:
                repaired, changed, summary = self._repair_failure(
                    wp, root, ws, error, step)
                if repaired:
                    ok = True

            if ok:
                ok = self._resolve_gate(wp, root, ws, step, changed,
                                        summary, error)
            else:
                if self.repair_controller is None:
                    wp.status = "failed"
                    wp.error = error
                    wp.repair_attempts += 1
                    if wp.repair_attempts > self.max_repair_attempts:
                        wp.escalated = True
                    try:
                        ratchet.rollback(root, step)
                    except Exception:
                        pass
                    try:
                        checkpoints.restore_checkpoint(root, wp.checkpoint_id)
                    except Exception as exc:
                        logger.debug("checkpoint restore failed: %s", exc)
                else:
                    # The repair controller already rolled back and set the
                    # terminal status/error (CLI-09).
                    if wp.status != "failed":
                        wp.status = "failed"
                    if not wp.error:
                        wp.error = error
        finally:
            try:
                ws.close()
            except Exception:
                pass
            self._release_locks(wp)
        self._journal_hook(wp, ok)
        self._emit("wp_end", wp)
        return {"ok": ok, "wp_id": wp.wp_id, "status": wp.status,
                "changed": changed}

    def _commit_worktree(self, handle: Any, changed: list[str],
                         wp: WorkPackage) -> None:
        # Defense in depth: never merge into a protected branch even if the
        # entry-time guard was bypassed or the branch changed mid-run.
        self._ensure_mergeable()
        wt = Path(handle.path)
        book = wt / ".pedacito"
        if book.exists():
            shutil.rmtree(book, ignore_errors=True)
        _run_git(wt, "add", "-A")
        committed = False
        try:
            _run_git(wt, "commit", "-m",
                     f"campaign: {wp.wp_id} {wp.title[:80]}")
            committed = True
        except CampaignError as exc:
            text = str(exc)
            if "nothing to commit" in text or "no changes added" in text:
                committed = False
            else:
                raise
        if committed:
            with self._merge_lock:
                self._ensure_mergeable()
                try:
                    _run_git(self.root, "merge", "--no-ff", handle.branch,
                             "-m", f"campaign: merge {wp.wp_id}")
                except CampaignError:
                    try:
                        _run_git(self.root, "merge", "--abort")
                    except CampaignError:
                        pass
                    raise

    def _execute_wp_worktree(self, wp: WorkPackage) -> dict[str, Any]:
        from . import checkpoints, ratchet, worktree
        from .workspace_overlay import VirtualWorkspace

        root = self.root
        wp.status = "running"
        wp.error = None
        self._emit("wp_start", wp)
        if not self._acquire_locks(wp):
            wp.status = "blocked"
            self._journal_hook(wp, False)
            self._emit("wp_end", wp)
            return {"ok": False, "wp_id": wp.wp_id, "status": "blocked",
                    "changed": []}
        # Snapshot the root under the merge lock so a parallel WP's merge can
        # never interleave with this WP's snapshot hashing.
        with self._merge_lock:
            checkpoint = checkpoints.create_checkpoint(
                root, label=f"campaign:{wp.wp_id}", mode="task")
        wp.checkpoint_id = str(checkpoint.get("id") or "")
        self._journal_hook(wp, False)
        step = self._next_step()
        ratchet.begin(root, step, task=wp.title)
        session_id = wp.session_branch_id or self._campaign_session_id
        try:
            # Exclude root mutations while creating the worktree: a parallel
            # WP's ``git merge`` into the root transiently dirties the working
            # tree (merged files show as staged until the merge commit lands),
            # and the refuse-dirty check inside worktree creation must never
            # observe that mid-merge state -- same rationale as the checkpoint
            # snapshot above. Shared mode lets non-conflicting WPs create
            # worktrees concurrently while still blocking behind any pending
            # checkpoint/merge writer.
            with self._merge_lock.shared():
                handle = worktree.create_session_worktree(
                    root, f"campaign-{wp.wp_id}", session_id=session_id,
                    dirty_policy="refuse")
        except Exception as exc:
            wp.status = "failed"
            wp.error = f"worktree: {type(exc).__name__}: {exc}"
            wp.repair_attempts += 1
            self._release_locks(wp)
            self._journal_hook(wp, False)
            self._emit("wp_end", wp)
            return {"ok": False, "wp_id": wp.wp_id, "status": "failed",
                    "changed": []}

        wp.worktree_path = str(handle.path)
        wp.worktree_branch = handle.branch
        self._journal_hook(wp, False)
        ws = VirtualWorkspace(handle.path, apply=True, cfg=self.cfg)
        ok = False
        summary = ""
        error = ""
        changed: list[str] = []
        try:
            try:
                with self._heartbeat(wp):
                    result = self._execute(wp, handle.path, ws)
                (ok, summary, error, changed, no_change_needed,
                 usage) = self._normalise_result(wp, result, ws)
                self._record_usage(wp, usage)
                ok, error, changed = self._refuse_silent_noop(
                    ok, error, changed, no_change_needed)
            except Exception as exc:
                ok, summary, error, changed = False, "", \
                    f"{type(exc).__name__}: {exc}", list(ws.changed_files())

            # Run the WP's declared test command in the worktree BEFORE commit:
            # a red suite must never be merged back into the root.
            if ok:
                test_ok, test_detail = self._run_wp_test_command(wp, handle.path, changed)
                if not test_ok:
                    ok = False
                    error = test_detail or \
                        f"test command {wp.test_command!r} failed"

            # CLI-09: route a failed test / frontend / verification run through
            # the repair controller before escalating/rolling back.
            if not ok:
                repaired, changed, summary = self._repair_failure(
                    wp, handle.path, ws, error, step)
                if repaired:
                    ok = True

            # ARCH-03: gate + Phase-1 autofix run against the isolated worktree
            # BEFORE committing/merging the branch back into self.root. Only
            # after the gate passes is the branch merged (under _merge_lock).
            if ok:
                ok = self._resolve_gate(wp, handle.path, ws, step, changed,
                                        summary, error)

            if ok:
                try:
                    self._commit_worktree(handle, changed, wp)
                except CampaignError as exc:
                    if "protected branch" in str(exc):
                        raise      # hard safety refusal: propagate to caller
                    ok = False
                    error = f"commit/merge: {exc}"
                    changed = []

            if ok:
                # Gate passed and the branch merged: mark green on the root and
                # clean up the worktree + (safely) the WP branch.
                self._mark_applied(wp, root, step, changed, summary)
                with self._merge_lock:
                    self._worktree_applied_wps.add(wp.wp_id)
                try:
                    worktree.remove_session_worktree(handle, force=True,
                                                     delete_branch=False)
                except Exception:
                    pass
                # C5-L1: after a clean merge into the campaign branch and a
                # removed worktree, drop the temporary WP branch with a SAFE
                # ``git branch -d``. It only deletes a branch that is fully
                # merged, so an absent or still-unmerged branch is left alone
                # and never fails the WP; the checkpoint/ratchet snapshots are
                # untouched, preserving rollback.
                try:
                    _run_git(self.root, "branch", "-d", handle.branch)
                except CampaignError:
                    pass
                wp.worktree_path = None
            else:
                if self.repair_controller is None:
                    wp.status = "failed"
                    wp.error = error
                    wp.repair_attempts += 1
                    if wp.repair_attempts > self.max_repair_attempts:
                        wp.escalated = True
                else:
                    if wp.status not in ("failed", "gated"):
                        wp.status = "failed"
                    if not wp.error:
                        wp.error = error
                # Preserve the worktree + branch on failure for inspection.
        finally:
            try:
                ws.close()
            except Exception:
                pass
            self._release_locks(wp)
        self._journal_hook(wp, ok)
        self._emit("wp_end", wp)
        return {"ok": ok, "wp_id": wp.wp_id, "status": wp.status,
                "changed": changed}

    # ------------------------------------------------------------ scheduling
    def _select_wave(self, remaining: list[str], limit: int) -> list[WorkPackage]:
        wave: list[WorkPackage] = []
        used_groups: set[str] = set()
        for wid in remaining:
            if len(wave) >= limit:
                break
            wp = self._wp_by_id[wid]
            if not all(self._wp_by_id[d].status == "applied"
                       for d in wp.dependencies):
                continue
            groups = set(wp.mutex_groups)
            if groups & used_groups:
                continue
            wave.append(wp)
            used_groups |= groups
        return wave

    def run(self) -> dict[str, Any]:
        """Execute the whole campaign, returning a summary dict.

        Raises :class:`CampaignApprovalRequiredError` unless the plan is
        approved, and :class:`CampaignDAGError` for an invalid dependency
        graph -- both before any file is touched.
        """
        self._require_approved()
        self._ensure_environment()
        self._bind_campaign_session()
        self._wp_by_id = {w.wp_id: w for w in self.plan.work_packages}
        order = topological_order(self.plan.work_packages)

        limit = self.max_parallel if self._worktree_mode else 1
        summary: dict[str, Any] = {
            "ok": True,
            "campaign_id": self.plan.campaign_id,
            "status": "done",
            "statuses": {},
            "applied": [],
            "failed": [],
            "blocked": [],
            "gated": [],
        }
        remaining = list(order)
        paused = False
        while remaining:
            # ARCH-03: stop cleanly when the wall-clock deadline or cumulative
            # dollar budget is exhausted before launching the next wave.
            budget_reason = self._budget_stop_reason()
            if budget_reason:
                summary["budget"] = budget_reason
                detail = f"campaign budget exhausted ({budget_reason})"
                for wid in remaining:
                    wp = self._wp_by_id[wid]
                    if wp.status == "pending":
                        wp.status = "paused"
                        wp.error = detail
                        self._journal_hook(wp, False)
                        summary["statuses"][wid] = wp.status
                    if self.verdict_store is not None:
                        self._verdict_record_budget_exhausted(wp, detail)
                break
            if self._check_external_pause():
                paused = True
                break
            wave = self._select_wave(remaining, limit)
            if not wave:
                for wid in remaining:
                    wp = self._wp_by_id[wid]
                    wp.status = "blocked"
                    wp.error = wp.error or \
                        "a dependency failed or could not be scheduled"
                    summary["statuses"][wid] = "blocked"
                    summary["blocked"].append(wid)
                break
            wave_results: list[Any] = []
            if self._worktree_mode and len(wave) > 1:
                # ContextThreadPoolExecutor copies the SessionContext
                # (contextvars) into each worker, so parallel waves preserve the
                # session-scoped budget/event/policy state (ARCH-03).
                from .session_ctx import ContextThreadPoolExecutor
                with ContextThreadPoolExecutor(
                        max_workers=min(len(wave), self.max_parallel)) as pool:
                    wave_results = list(pool.map(self.execute_wp, wave))
            else:
                for wp in wave:
                    if self._check_external_pause():
                        paused = True
                        break
                    wave_results.append(self.execute_wp(wp))
                    if self._check_external_pause():
                        paused = True
                        break
            for res in wave_results:
                if isinstance(res, dict) and res.get("budget"):
                    summary["budget"] = str(res["budget"])
            for wp in wave:
                if wp.status == "pending":
                    continue
                summary["statuses"][wp.wp_id] = wp.status
                if wp.status == "applied":
                    summary["applied"].append(wp.wp_id)
                elif wp.status == "failed":
                    summary["failed"].append(wp.wp_id)
                elif wp.status == "blocked":
                    summary["blocked"].append(wp.wp_id)
                elif wp.status == "gated":
                    summary["gated"].append(wp.wp_id)
            done_ids = {wp.wp_id for wp in wave if wp.status != "pending"}
            remaining = [wid for wid in remaining if wid not in done_ids]
            if paused or self._check_external_pause():
                paused = True
                break

        # WP-9019: ground every delivered handoff brief. Flags ride along as
        # a visible "Grounding Check" section in the brief itself and as
        # `grounding` metadata on the campaign result; a clean brief is never
        # rewritten, and a grounding failure never sinks the campaign.
        grounding: dict[str, Any] = {}
        for wp in self.plan.work_packages:
            if wp.status not in ("applied", "gated") or not str(
                    wp.handoff_brief or "").strip():
                continue
            try:
                report = verify_handoff_grounding(wp, self.root, self.index)
            except Exception:
                continue
            grounding[wp.wp_id] = report.to_dict()
            section = grounding_section(report)
            if section:
                wp.handoff_brief = (wp.handoff_brief.rstrip() + "\n\n"
                                    + section)
        if grounding:
            summary["grounding"] = grounding

        if paused:
            if self.verdict_store is not None:
                self.sync_verdict_states()
            summary["ok"] = True
            summary["status"] = "paused"
            summary["paused"] = True
            self._preserve_on_disk_pause()
            self._emit("campaign_paused", None, summary)
            return summary

        final_budget = self._budget_stop_reason()
        if final_budget and not summary.get("budget"):
            summary["budget"] = final_budget

        if summary.get("budget"):
            summary["ok"] = False
            summary["status"] = summary["budget"]
        elif summary["blocked"]:
            summary["ok"] = False
            summary["status"] = "blocked"
        elif summary["failed"]:
            summary["ok"] = False
            summary["status"] = "failed"
        elif summary["gated"]:
            # ARCH-03: a campaign with gated leaf work package(s) is a gated
            # campaign, never masked as a clean "done".
            summary["ok"] = False
            summary["status"] = "gated"
        else:
            summary["ok"] = True
            summary["status"] = "done"
        if self.verdict_store is not None:
            reverify_failed = self.sync_verdict_states()
            for wid in reverify_failed:
                if wid in summary["applied"]:
                    summary["applied"].remove(wid)
                if wid not in summary["failed"]:
                    summary["failed"].append(wid)
                summary["statuses"][wid] = "failed"
            # End-of-execution observers can still edit the workspace. Defer
            # terminal journal publication until after those observers return.
            from .campaign_journal import PendingCampaignEnd
            pending = PendingCampaignEnd(summary, ok=False, status="verifying")
            self._emit("campaign_end", None, pending)
            final_budget = self._budget_stop_reason() or pending.budget_reason()
            if final_budget:
                summary["budget"] = final_budget
            vstate, vreport = self.verdict_summary_state(
                budget_reason=summary.get("budget") or "")
            if vstate:
                from .completion_verdict import (BLOCKED, BUDGET_EXHAUSTED,
                                                 FAILED, VERIFIED, exit_code_for)
                summary["verdict_state"] = vstate
                summary["verdict_exit_code"] = exit_code_for(vstate)
                summary["verdict_report"] = vreport or {
                    "store_error": self._verdict_error, "state": FAILED,
                    "exit_code": exit_code_for(FAILED), "verified": False,
                    "completed_success": False, "summary": FAILED}
                summary["ok"] = vstate == VERIFIED and summary.get("ok", False)
                if not summary["ok"]:
                    if vstate == FAILED:
                        if summary.get("status") != "gated":
                            summary["status"] = "failed"
                    elif vstate == BLOCKED:
                        summary["status"] = "blocked"
                    elif vstate == BUDGET_EXHAUSTED:
                        summary["status"] = "budget_exhausted"
                    elif summary.get("status") == "done":
                        summary["status"] = "incomplete"
            pending.publish(summary)
        else:
            self._emit("campaign_end", None, summary)
        return summary


__all__ = [
    "WP_STATUSES",
    "WPStatus",
    "CampaignApprovalRequiredError",
    "CampaignDAGError",
    "CampaignError",
    "CampaignPlan",
    "CampaignPlanner",
    "CampaignRunner",
    "HandoffContext",
    "WorkPackage",
    "WPExecutionContext",
    "approve_plan",
    "build_agent_wp_executor",
    "classify_stale_refs",
    "compute_mutex_locks",
    "default_profile_tier",
    "default_test_command",
    "grounding_section",
    "infer_dependencies",
    "load_or_build_index",
    "parse_spec",
    "plan_campaign",
    "topological_order",
    "verify_handoff_grounding",
]
