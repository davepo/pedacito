"""Resumable, budgeted workflow DAGs (WP-6003, §3.3).

A workflow is a small, inert data file under ``.pedacito/workflows/`` in TOML
or a pure-stdlib YAML subset::

    name = "review-loop"
    max_cost_usd = 2.0
    max_minutes = 30
    max_parallel = 2

    [[nodes]]
    id = "plan"
    kind = "persona_task"
    persona = "planner"
    prompt = "Plan the retry change"

    [[nodes]]
    id = "build"
    kind = "persona_task"
    persona = "builder"
    prompt = "Implement the plan"
    depends_on = ["plan"]

Node kinds:

* ``persona_task`` -- one bounded task with a narrowed declarative persona;
* ``goal`` -- delegates to ``goal_loop.run_goal_loop`` with a verifier;
* ``subagent_parallel`` -- bounded parallel read-only helpers (worktree
  isolated when the node asks for it);
* ``blackboard_sync`` -- publishes/reads redacted handoffs on the daemon
  ``BlackboardStore``.

Specs are parsed with ``tomllib`` or the YAML-subset parser in
`pedacito.personas`; nothing is evaluated or imported from the document.
Workflow state is written atomically after every node transition to
``.pedacito/workflows/runs/<run_id>.json`` (redacted, run id validated against
``^[A-Za-z0-9_-]+$``), so ``pdc workflow resume RUN_ID`` skips finished nodes.
Every run shares one `session_ctx.RunBudget` (cost + wall clock) and the D14
unattended OS-sandbox gate applies before a mutating node runs headless.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from . import fileio, personas, safety, security, session_ctx

__all__ = [
    "WORKFLOW_RUNS_SUBDIR",
    "RUN_ID_RE",
    "WorkflowNode",
    "WorkflowSpec",
    "WorkflowSpecError",
    "NodeExecution",
    "WorkflowRun",
    "WorkflowRunContext",
    "bundled_agent_dirs",
    "bundled_persona",
    "find_workflow_spec",
    "list_workflow_runs",
    "list_workflow_specs",
    "load_bundled_workflow",
    "load_workflow_run",
    "load_workflow_spec",
    "run_workflow",
    "save_workflow_run",
    "validate_workflow_dag",
    "workflow_runs_dir",
    "workflow_status",
]

WORKFLOW_RUNS_SUBDIR = Path(".pedacito") / "workflows" / "runs"
WORKFLOW_SPECS_SUBDIR = Path(".pedacito") / "workflows"
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SPEC_SUFFIXES = (".toml", ".yaml", ".yml")
_NODE_KINDS = ("persona_task", "goal", "subagent_parallel", "blackboard_sync")
_NODE_STATUSES = ("pending", "running", "done", "failed", "skipped")
_READ_ONLY_TOOLS = frozenset({
    "read", "grep", "find", "outline", "callers", "usages", "context", "diff",
    "diagnose", "todo", "question", "done", "sessions", "remember",
})
_SUMMARY_MAX = 2000
_ERROR_MAX = 500


class WorkflowSpecError(ValueError):
    """A workflow spec, run id or run state is invalid or unsafe."""


def _clean_text(value: Any, limit: int) -> str:
    text = security.redact_secrets_in_text(safety.redact(str(value or "")))
    return text[:limit]


def _as_str(value: Any) -> str:
    return str(value or "").strip()


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _as_int(value: Any, default: int = 0, *, minimum: int = 0) -> int:
    try:
        return max(minimum, int(value))
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0, *, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(value))
    except (TypeError, ValueError):
        return default


def _as_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(part).strip() for part in value]
    else:
        items = [str(value).strip()]
    out: list[str] = []
    for item in items:
        if item and item not in out:
            out.append(item)
    return tuple(out)


# --------------------------------------------------------------------------- #
# spec model                                                                  #
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class WorkflowNode:
    """One node in a workflow DAG."""

    id: str
    kind: str = "persona_task"       # persona_task | goal | subagent_parallel |
                                     # blackboard_sync
    prompt: str = ""
    persona: str = ""
    depends_on: tuple[str, ...] = ()
    verify_cmd: str = ""             # kind="goal"
    max_iterations: int = 5          # kind="goal"
    max_retries: int = 1
    max_cost_usd: float = 0.0
    max_minutes: float = 0.0
    publish_topic: str = ""
    subscribe_topics: tuple[str, ...] = ()
    worktree_isolated: bool = False
    role: str = "explore"
    profile: str = ""
    evidence_scope: tuple[str, ...] = ()
    subagents: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out = {
            "id": self.id,
            "kind": self.kind,
            "persona": self.persona,
            "depends_on": list(self.depends_on),
            "verify_cmd": _clean_text(self.verify_cmd, 500),
            "max_iterations": self.max_iterations,
            "max_retries": self.max_retries,
            "max_cost_usd": self.max_cost_usd,
            "max_minutes": self.max_minutes,
            "publish_topic": _clean_text(self.publish_topic, 120),
            "subscribe_topics": list(self.subscribe_topics),
            "worktree_isolated": self.worktree_isolated,
        }
        if self.role != "explore" or self.profile or self.evidence_scope or self.subagents:
            out["role"] = self.role
            out["profile"] = _clean_text(self.profile, 120)
            out["evidence_scope"] = list(self.evidence_scope)
            if self.subagents:
                out["subagents"] = [dict(item) for item in self.subagents]
        return out


@dataclass(frozen=True)
class WorkflowSpec:
    """A validated workflow definition (name, nodes and shared limits)."""

    name: str
    description: str
    nodes: tuple[WorkflowNode, ...]
    max_cost_usd: float = 2.0
    max_minutes: float = 30.0
    max_parallel: int = 2

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": _clean_text(self.description, 500),
            "nodes": [node.to_dict() for node in self.nodes],
            "max_cost_usd": self.max_cost_usd,
            "max_minutes": self.max_minutes,
            "max_parallel": self.max_parallel,
        }


def _coerce_node(raw: Any, index: int) -> WorkflowNode:
    if not isinstance(raw, dict):
        raise WorkflowSpecError(f"node {index + 1} must be a table/mapping")
    node_id = _as_str(raw.get("id") or raw.get("name"))
    if not node_id:
        raise WorkflowSpecError(f"node {index + 1} has no id")
    kind = _as_str(raw.get("kind") or "persona_task").lower()
    if kind not in _NODE_KINDS:
        raise WorkflowSpecError(
            f"node {node_id!r} has unknown kind {kind!r}; use one of "
            + ", ".join(_NODE_KINDS))
    persona_name = _as_str(raw.get("persona"))
    if persona_name and not re.fullmatch(r"[A-Za-z0-9_-]+", persona_name):
        raise WorkflowSpecError(
            f"node {node_id!r} has an invalid persona name {persona_name!r}")
    role = _as_str(raw.get("role") or "explore").lower()
    if role not in ("explore", "general", "verifier"):
        raise WorkflowSpecError(
            f"node {node_id!r} has invalid role {role!r}; use explore, general, or verifier")
    raw_subs = raw.get("subagents")
    if raw_subs is None:
        raw_subs = raw.get("tasks")
    subs: list[dict[str, Any]] = []
    if raw_subs is not None:
        if not isinstance(raw_subs, list):
            raise WorkflowSpecError(f"node {node_id!r} subagents must be a list of tables")
        for s_idx, item in enumerate(raw_subs, 1):
            if not isinstance(item, dict):
                raise WorkflowSpecError(
                    f"node {node_id!r} subagent #{s_idx} must be a table/mapping")
            s_role = _as_str(item.get("role") or role).lower()
            if s_role not in ("explore", "general", "verifier"):
                raise WorkflowSpecError(
                    f"node {node_id!r} subagent #{s_idx} has invalid role {s_role!r}")
            subs.append({
                "id": _as_str(item.get("id") or f"s{s_idx}"),
                "role": s_role,
                "profile": _as_str(item.get("profile") or raw.get("profile")),
                "evidence_scope": _as_tuple(item.get("evidence_scope")),
                "brief": _as_str(item.get("brief") or item.get("content") or item.get("prompt")),
                "depends_on": _as_tuple(item.get("depends_on")),
            })
    return WorkflowNode(
        id=node_id,
        kind=kind,
        prompt=_as_str(raw.get("prompt")),
        persona=persona_name,
        depends_on=_as_tuple(raw.get("depends_on")),
        verify_cmd=_as_str(raw.get("verify_cmd")),
        max_iterations=_as_int(raw.get("max_iterations"), 5, minimum=1),
        max_retries=_as_int(raw.get("max_retries"), 1, minimum=0),
        max_cost_usd=_as_float(raw.get("max_cost_usd"), 0.0),
        max_minutes=_as_float(raw.get("max_minutes"), 0.0),
        publish_topic=_as_str(raw.get("publish_topic")),
        subscribe_topics=_as_tuple(raw.get("subscribe_topics")),
        worktree_isolated=_as_bool(raw.get("worktree_isolated", False)),
        role=role,
        profile=_as_str(raw.get("profile")),
        evidence_scope=_as_tuple(raw.get("evidence_scope")),
        subagents=tuple(subs),
    )


def _coerce_spec(data: Any, fallback_name: str) -> WorkflowSpec:
    if not isinstance(data, dict):
        raise WorkflowSpecError("workflow root must be a table/mapping")
    raw_nodes = data.get("nodes")
    if raw_nodes is None:
        raw_nodes = []
    if not isinstance(raw_nodes, list):
        raise WorkflowSpecError("[nodes] must be an array/list of tables")
    nodes = tuple(_coerce_node(raw, index)
                  for index, raw in enumerate(raw_nodes))
    return WorkflowSpec(
        name=_as_str(data.get("name")) or fallback_name,
        description=_as_str(data.get("description")),
        nodes=nodes,
        max_cost_usd=_as_float(data.get("max_cost_usd"), 2.0),
        max_minutes=_as_float(data.get("max_minutes"), 30.0),
        max_parallel=_as_int(data.get("max_parallel"), 2, minimum=1),
    )


def _read_text(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise WorkflowSpecError(f"cannot read {path.name}: {exc}") from exc
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise WorkflowSpecError(
            f"{path.name} appears to be UTF-16; re-save as UTF-8")
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WorkflowSpecError(f"{path.name} is not valid UTF-8: {exc}") from exc


def load_workflow_spec(path: Path, root: Path) -> WorkflowSpec:
    """Load and coerce one TOML/YAML workflow spec contained by `root`."""
    root_path = Path(root).expanduser().resolve()
    try:
        resolved = security.resolve_safe_path(root_path, path)
    except security.SecurityError as exc:
        raise WorkflowSpecError(str(exc)) from exc
    if not resolved.is_file():
        # Accept a stem/name as well as a real path (the CLI resolves names
        # through find_workflow_spec; library callers get the same courtesy).
        alternate = find_workflow_spec(root_path, str(path))
        if alternate is None:
            raise WorkflowSpecError(f"workflow spec not found: {path}")
        resolved = alternate
    if resolved.suffix.lower() not in _SPEC_SUFFIXES:
        raise WorkflowSpecError(
            f"unsupported workflow spec type {resolved.suffix!r}; use "
            + ", ".join(_SPEC_SUFFIXES))
    text = _read_text(resolved)
    try:
        if resolved.suffix.lower() == ".toml":
            import tomllib
            data = tomllib.loads(text)
        else:
            data = personas.parse_yaml_subset(text)
    except (ValueError, personas.YamlSubsetError) as exc:
        raise WorkflowSpecError(
            f"invalid workflow spec {resolved.name}: {exc}") from exc
    return _coerce_spec(data, resolved.stem)


def find_workflow_spec(root: Path, ref: str) -> Path | None:
    """Resolve a spec reference (path, stem or NAME with an extension) inside
    `root`; returns None when no contained candidate exists."""
    root_path = Path(root).expanduser().resolve()
    raw = _as_str(ref)
    if not raw:
        return None
    candidates: list[Path] = []
    direct = Path(raw).expanduser()
    candidates.append(direct if direct.is_absolute() else root_path / direct)
    for suffix in _SPEC_SUFFIXES:
        name = raw if raw.lower().endswith(suffix) else raw + suffix
        candidates.append(root_path / name)
        candidates.append(root_path / WORKFLOW_SPECS_SUBDIR / name)
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        try:
            if not candidate.is_file():
                continue
            return security.resolve_safe_path(root_path, candidate)
        except (OSError, security.SecurityError):
            continue
    return None


def list_workflow_specs(root: Path) -> list[WorkflowSpec]:
    """Every valid workflow spec under ``.pedacito/workflows/``, sorted by name."""
    directory = Path(root) / WORKFLOW_SPECS_SUBDIR
    specs: list[WorkflowSpec] = []
    try:
        entries = sorted(directory.iterdir()) if directory.is_dir() else []
    except OSError:
        entries = []
    for path in entries:
        if not path.is_file() or path.suffix.lower() not in _SPEC_SUFFIXES:
            continue
        try:
            specs.append(load_workflow_spec(path, Path(root)))
        except WorkflowSpecError:
            continue
    specs.sort(key=lambda spec: spec.name)
    return specs


# --------------------------------------------------------------------------- #
# bundled starter-pack workflows                                               #
# --------------------------------------------------------------------------- #

def load_bundled_workflow(
    pack_name: str,
    workflow_name: str,
) -> WorkflowSpec:
    """Load a workflow spec bundled in a starter pack's ``workflows/`` dir.

    ``pack_name`` is resolved through ``packages.starter_pack_path`` and the
    workflow document (``<name>.toml`` / ``.yaml`` / ``.yml``) is contained by
    the pack via ``security.resolve_safe_path``, so a bundled document can
    never read a path outside its own pack. The spec's personas are resolved
    through `bundled_persona` (which never lets a bundled persona shadow a
    user/project override).
    """
    from . import packages

    pack = packages.starter_pack_path(pack_name)
    if pack is None:
        raise WorkflowSpecError(f"bundled starter pack not found: {pack_name}")
    workflows_dir = packages.starter_pack_workflows_dir(pack_name)
    if workflows_dir is None:
        raise WorkflowSpecError(
            f"starter pack {pack_name!r} has no workflows directory")
    name = _as_str(workflow_name)
    if not name:
        raise WorkflowSpecError("workflow name is required")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise WorkflowSpecError(f"invalid workflow name {name!r}")
    for suffix in _SPEC_SUFFIXES:
        try:
            resolved = security.resolve_safe_path(workflows_dir, f"{name}{suffix}")
        except security.SecurityError:
            continue
        if resolved.is_file():
            return load_workflow_spec(resolved, pack)
    raise WorkflowSpecError(
        f"workflow {name!r} not found in starter pack {pack_name!r}")


def bundled_agent_dirs(
    pack_name: str,
    *,
    extra_agent_dirs: Sequence[Path | str] = (),
) -> tuple[Path, ...]:
    """The persona directories for a bundled starter pack, in precedence order:
    the pack's own ``agents/`` dir first, then each ``extra_agent_dirs`` entry
    that resolves to a real directory."""
    from . import packages

    out: list[Path] = []
    agents = packages.starter_pack_agents_dir(pack_name)
    if agents is not None:
        out.append(agents)
    for raw in extra_agent_dirs:
        try:
            directory = Path(raw).expanduser()
        except (TypeError, ValueError):
            continue
        try:
            if directory.is_dir() and not directory.is_symlink() \
                    and not security.is_junction_or_reparse(directory):
                out.append(directory)
        except OSError:
            continue
    seen: list[Path] = []
    for directory in out:
        if directory not in seen:
            seen.append(directory)
    return tuple(seen)


def bundled_persona(
    name: str,
    pack_name: str,
    *,
    root: Path | None = None,
    extra_agent_dirs: Sequence[Path | str] = (),
) -> personas.AgentPersona | None:
    """Resolve a starter-pack persona without shadowing user/project personas.

    A user or project persona with the same name always wins (exactly like
    `personas.load_persona`); otherwise the bundled pack's ``agents/`` dir (and
    any ``extra_agent_dirs``) are searched in order. Returns ``None`` when the
    persona cannot be found, and raises `PersonaError` only for a malformed
    bundled document.
    """
    if root is not None:
        try:
            return personas.load_persona(name, root)
        except personas.PersonaError:
            pass
    clean = _as_str(name)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", clean):
        return None
    for directory in bundled_agent_dirs(pack_name,
                                         extra_agent_dirs=extra_agent_dirs):
        try:
            persona = personas._persona_from_dir(directory, clean,
                                                 "bundled_pack")
        except personas.PersonaError:
            continue
        if persona is not None:
            return persona
    return None


def validate_workflow_dag(spec: WorkflowSpec, root: Path | None = None) -> list[str]:
    """Deterministic DAG errors: empty spec, duplicate ids, unknown deps,
    cycles, and (when `root` is given) persona references that cannot be
    loaded. An empty list means the spec is runnable."""
    errors: list[str] = []
    if not spec.nodes:
        errors.append("workflow has no nodes")
        return errors
    ids = [node.id for node in spec.nodes]
    seen: set[str] = set()
    duplicates: list[str] = []
    for node_id in ids:
        if node_id in seen and node_id not in duplicates:
            duplicates.append(node_id)
        seen.add(node_id)
    for node_id in duplicates:
        errors.append(f"duplicate node id: {node_id}")
    known = set(ids)
    for node in spec.nodes:
        if node.kind not in _NODE_KINDS:
            errors.append(f"node {node.id}: unknown kind {node.kind!r}")
        if node.role not in ("explore", "general", "verifier"):
            errors.append(f"node {node.id}: invalid role {node.role!r}")
        if node.subagents:
            sub_ids = [str(s.get("id") or f"s{i}") for i, s in enumerate(node.subagents, 1)]
            known_subs = set(sub_ids)
            for s in node.subagents:
                s_role = str(s.get("role") or node.role or "explore").lower()
                if s_role not in ("explore", "general", "verifier"):
                    errors.append(f"node {node.id}: invalid subagent role {s_role!r}")
                for dep in (s.get("depends_on") or ()):
                    if dep not in known_subs:
                        errors.append(
                            f"node {node.id} subagent {s.get('id')!r} depends on unknown subagent {dep!r}"
                        )
        for dep in node.depends_on:
            if dep not in known:
                errors.append(
                    f"node {node.id} depends on unknown node {dep!r}")
    if duplicates:
        return errors
    # Kahn's algorithm: any node left over is part of a cycle.
    indegree = {node.id: 0 for node in spec.nodes}
    children: dict[str, list[str]] = {node.id: [] for node in spec.nodes}
    for node in spec.nodes:
        for dep in node.depends_on:
            if dep in indegree:
                indegree[node.id] += 1
                children[dep].append(node.id)
    ready = sorted(node_id for node_id, count in indegree.items() if count == 0)
    visited: list[str] = []
    while ready:
        current = ready.pop(0)
        visited.append(current)
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
        ready.sort()
    leftover = [node_id for node_id, count in indegree.items() if count > 0]
    if leftover:
        errors.append("cycle detected among nodes: " + ", ".join(sorted(leftover)))
    # A node that names a persona must resolve to a loadable persona; a
    # nonexistent or malformed persona is a validation error (R2-06), caught
    # before any run state is persisted.
    if root is not None:
        for node in spec.nodes:
            if not node.persona:
                continue
            try:
                personas.load_persona(node.persona, root)
            except personas.PersonaError as exc:
                errors.append(f"node {node.id}: {exc}")
    return errors


# --------------------------------------------------------------------------- #
# run model & persistence                                                     #
# --------------------------------------------------------------------------- #

@dataclass
class NodeExecution:
    """One node's persisted state."""

    node_id: str
    status: str = "pending"
    attempts: int = 0
    cost_usd: float = 0.0
    elapsed_s: float = 0.0
    summary: str = ""
    error: str = ""
    checkpoint_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "status": self.status,
            "attempts": int(self.attempts),
            "cost_usd": float(self.cost_usd),
            "elapsed_s": float(self.elapsed_s),
            "summary": _clean_text(self.summary, _SUMMARY_MAX),
            "error": _clean_text(self.error, _ERROR_MAX),
            "checkpoint_id": _clean_text(self.checkpoint_id, 200),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NodeExecution":
        node_id = _as_str(data.get("node_id") or data.get("id"))
        status = _as_str(data.get("status") or "pending")
        if status not in _NODE_STATUSES:
            status = "pending"
        return cls(
            node_id=node_id,
            status=status,
            attempts=_as_int(data.get("attempts"), 0),
            cost_usd=_as_float(data.get("cost_usd"), 0.0),
            elapsed_s=_as_float(data.get("elapsed_s"), 0.0),
            summary=_clean_text(data.get("summary"), _SUMMARY_MAX),
            error=_clean_text(data.get("error"), _ERROR_MAX),
            checkpoint_id=_clean_text(data.get("checkpoint_id"), 200),
        )


@dataclass
class WorkflowRun:
    """A persisted workflow execution (resumable after interruption)."""

    run_id: str
    spec_name: str
    status: str = "running"      # running | done | failed | budget_exceeded |
                                 # cancelled
    started_at: float = 0.0
    updated_at: float = 0.0
    total_cost_usd: float = 0.0
    nodes: dict[str, NodeExecution] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "spec_name": _clean_text(self.spec_name, 200),
            "status": self.status,
            "started_at": float(self.started_at),
            "updated_at": float(self.updated_at),
            "total_cost_usd": float(self.total_cost_usd),
            "nodes": {key: value.to_dict() for key, value in self.nodes.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorkflowRun":
        nodes: dict[str, NodeExecution] = {}
        raw_nodes = data.get("nodes")
        if isinstance(raw_nodes, dict):
            for key, value in raw_nodes.items():
                if isinstance(value, dict):
                    execution = NodeExecution.from_dict(value)
                    execution.node_id = execution.node_id or str(key)
                    nodes[execution.node_id] = execution
        status = _as_str(data.get("status") or "running")
        if status not in ("running", "done", "failed", "budget_exceeded",
                          "cancelled"):
            status = "failed"
        return cls(
            run_id=_as_str(data.get("run_id")),
            spec_name=_as_str(data.get("spec_name")),
            status=status,
            started_at=_as_float(data.get("started_at"), 0.0),
            updated_at=_as_float(data.get("updated_at"), 0.0),
            total_cost_usd=_as_float(data.get("total_cost_usd"), 0.0),
            nodes=nodes,
        )


def workflow_runs_dir(root: Path) -> Path:
    return Path(root) / WORKFLOW_RUNS_SUBDIR


def _run_path(root: Path, run_id: str) -> Path:
    clean = _as_str(run_id)
    if not RUN_ID_RE.fullmatch(clean):
        raise WorkflowSpecError(
            f"invalid run id {clean!r}; use letters, digits, '_' or '-'")
    directory = workflow_runs_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        return security.resolve_safe_path(directory, f"{clean}.json")
    except security.SecurityError as exc:
        raise WorkflowSpecError(str(exc)) from exc


def save_workflow_run(root: Path, run: WorkflowRun) -> Path:
    """Atomically persist a redacted run snapshot; returns the file path."""
    run.updated_at = time.time()
    path = _run_path(root, run.run_id)
    payload = json.dumps(run.to_dict(), indent=2, sort_keys=True) + "\n"
    fileio.write(path, payload)
    return path


def load_workflow_run(root: Path, run_id: str) -> WorkflowRun | None:
    """Load one persisted run, or None when it does not exist."""
    path = _run_path(root, run_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(_read_text(path))
    except (ValueError, WorkflowSpecError) as exc:
        raise WorkflowSpecError(f"invalid run state {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise WorkflowSpecError(f"invalid run state {path.name}: not an object")
    run = WorkflowRun.from_dict(data)
    if not run.run_id:
        run.run_id = _as_str(run_id)
    if run.run_id != _as_str(run_id):
        raise WorkflowSpecError(
            f"run state {path.name} names a different run id")
    return run


def list_workflow_runs(root: Path) -> list[WorkflowRun]:
    """Every readable run, newest first."""
    directory = workflow_runs_dir(root)
    if not directory.is_dir():
        return []
    runs: list[WorkflowRun] = []
    try:
        entries = sorted(directory.glob("*.json"))
    except OSError:
        return []
    for path in entries:
        if not RUN_ID_RE.fullmatch(path.stem):
            continue
        try:
            run = load_workflow_run(root, path.stem)
        except WorkflowSpecError:
            continue
        if run is not None:
            runs.append(run)
    runs.sort(key=lambda item: item.updated_at, reverse=True)
    return runs


def workflow_status(root: Path, run_id: str = "") -> WorkflowRun | None:
    """One run by id, or the newest run when `run_id` is empty."""
    if _as_str(run_id):
        return load_workflow_run(root, run_id)
    runs = list_workflow_runs(root)
    return runs[0] if runs else None


# --------------------------------------------------------------------------- #
# execution                                                                   #
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class WorkflowRunContext:
    """Everything one runner call receives (persona already narrowed)."""

    root: Path
    cfg: Any
    spec: WorkflowSpec
    run: WorkflowRun
    node: WorkflowNode
    blackboard: Any = None
    persona: personas.AgentPersona | None = None
    handoffs: tuple[dict[str, Any], ...] = ()
    cancel_event: threading.Event | None = None


def _new_run_id() -> str:
    return f"wf_{uuid.uuid4().hex[:16]}"


def _persona_for(cfg: Any, node: WorkflowNode, root: Path) -> personas.AgentPersona | None:
    name = node.persona or str(getattr(cfg, "default_persona", "") or "").strip()
    if not name:
        return None
    return personas.load_persona(name, root)


def _node_is_mutating(cfg: Any, node: WorkflowNode, root: Path) -> bool:
    if node.kind in ("goal", "subagent_parallel"):
        return True
    if node.kind == "blackboard_sync":
        return False
    try:
        persona = _persona_for(cfg, node, root)
    except personas.PersonaError:
        return True                       # malformed persona: fail closed
    if persona is None:
        return True                       # an undeclared task may edit
    if persona.read_only or persona.permission_mode == "plan":
        return False
    if persona.allowed_tools and set(persona.allowed_tools) <= _READ_ONLY_TOOLS:
        return False
    return True


def _make_budget(spec: WorkflowSpec, cfg: Any, prior_cost: float) -> session_ctx.RunBudget:
    max_cost = float(spec.max_cost_usd or 0.0)
    cfg_cost = 0.0
    try:
        cfg_cost = float(getattr(cfg, "max_cost", 0.0) or 0.0)
    except (TypeError, ValueError):
        cfg_cost = 0.0
    if cfg_cost > 0.0:
        max_cost = min(max_cost, cfg_cost) if max_cost > 0.0 else cfg_cost
    minutes = max(0.0, float(spec.max_minutes or 0.0))
    try:
        task_seconds = float(getattr(cfg, "max_task_seconds", 0) or 0)
    except (TypeError, ValueError):
        task_seconds = 0.0
    if task_seconds > 0.0:
        minutes = min(minutes, task_seconds / 60.0) if minutes > 0.0 \
            else task_seconds / 60.0
    deadline = (time.monotonic() + minutes * 60.0) if minutes > 0.0 else None
    budget = session_ctx.RunBudget(deadline_monotonic=deadline,
                                   max_cost_usd=max_cost)
    budget.spent_usd = max(0.0, float(prior_cost or 0.0))
    return budget


def _collect_handoffs(
    blackboard: Any, scope: str, topics: tuple[str, ...]
) -> tuple[dict[str, Any], ...]:
    if blackboard is None or not topics:
        return ()
    out: list[dict[str, Any]] = []
    for topic in topics:
        try:
            messages = blackboard.query(scope, topic=topic, limit=20)
        except Exception:
            continue
        for message in messages:
            try:
                out.append(message.to_dict())
            except Exception:
                continue
    return tuple(out[:_SUMMARY_MAX // 100])


def _publish(
    blackboard: Any, scope: str, run: WorkflowRun, node: WorkflowNode,
    execution: NodeExecution,
) -> None:
    if blackboard is None or not node.publish_topic:
        return
    try:
        blackboard.publish(
            scope,
            node.publish_topic,
            run.run_id,
            {
                "run_id": run.run_id,
                "node_id": node.id,
                "status": execution.status,
                "summary": _clean_text(execution.summary, 800),
                "cost_usd": float(execution.cost_usd),
            },
        )
    except Exception:
        pass


def _normalise_result(
    value: Any, node: WorkflowNode, attempts: int, elapsed_s: float
) -> NodeExecution:
    status = "done"
    cost = 0.0
    summary = ""
    error = ""
    checkpoint_id = ""
    if isinstance(value, NodeExecution):
        status = value.status
        cost = value.cost_usd
        summary = value.summary
        error = value.error
        checkpoint_id = value.checkpoint_id
    elif isinstance(value, dict):
        status = _as_str(value.get("status")
                         or ("done" if value.get("ok", True) else "failed"))
        cost = _as_float(value.get("cost_usd"), 0.0)
        summary = _as_str(value.get("summary"))
        error = _as_str(value.get("error"))
        checkpoint_id = _as_str(value.get("checkpoint_id"))
    elif value is None:
        status = "done"
    elif isinstance(value, bool):
        status = "done" if value else "failed"
        if not value:
            error = "runner reported failure"
    elif isinstance(value, str):
        summary = value
    else:
        status = _as_str(getattr(value, "status", "")
                         or ("done" if getattr(value, "ok", True) else "failed"))
        cost = _as_float(getattr(value, "cost_usd", 0.0), 0.0)
        summary = _as_str(getattr(value, "summary", ""))
        error = _as_str(getattr(value, "error", ""))
        checkpoint_id = _as_str(getattr(value, "checkpoint_id", ""))
    if status not in _NODE_STATUSES:
        status = "failed" if error else "done"
    if not summary and status == "done" and not isinstance(value, (dict, NodeExecution)):
        summary = _as_str(value)
    return NodeExecution(
        node_id=node.id,
        status=status,
        attempts=attempts,
        cost_usd=max(0.0, cost),
        elapsed_s=max(0.0, elapsed_s),
        summary=_clean_text(summary, _SUMMARY_MAX),
        error=_clean_text(error, _ERROR_MAX),
        checkpoint_id=_clean_text(checkpoint_id, 200),
    )


def _client_and_index(ctx: WorkflowRunContext) -> tuple[Any, Any]:
    cfg = ctx.cfg
    cfg_dict = getattr(cfg, "__dict__", {})
    if "_workflow_client" in cfg_dict:
        client = cfg_dict["_workflow_client"]
    else:
        client = getattr(cfg, "_workflow_client", None)
        if client is None:
            from .llm import LLMClient
            client = LLMClient(cfg)
    index = getattr(cfg, "_workflow_index", None)
    if index is None:
        from .index import Index
        index = Index.load(ctx.root) or Index(ctx.root, [])
    return client, index


def _parallel_briefs(prompt: str) -> list[str]:
    text = str(prompt or "").strip()
    if not text:
        return [""]
    if "\n---\n" in text:
        return [part.strip() for part in text.split("\n---\n") if part.strip()]
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    bulleted = [line for line in lines if line.startswith(("- ", "* "))]
    if bulleted and len(bulleted) == len(lines):
        return [line[2:].strip() for line in bulleted if line[2:].strip()]
    return [text]


def _default_node_runner(node: WorkflowNode, ctx: WorkflowRunContext) -> Any:
    """The production runner: personas, goals, parallel helpers, handoffs."""
    cfg = ctx.cfg
    if node.kind == "persona_task":
        client, index = _client_and_index(ctx)
        from .agent import Agent
        from . import loop
        agent = Agent(index, client, cfg)
        tr = loop.run_task(ctx.root, cfg, client, agent, index, node.prompt,
                           apply=True)
        reply = _as_str(getattr(tr, "reply", ""))
        cost = 0.0
        stats = getattr(tr, "stats", None)
        if isinstance(stats, dict):
            try:
                cost = max(0.0, float(stats.get("cost") or 0.0))
            except (TypeError, ValueError):
                cost = 0.0
        if getattr(tr, "ok", None) is False:
            # A policy, sensitive or protected-path guard refused a write: a
            # mutating node whose writes never landed must not read "done"
            # (R1-11) -- otherwise resumers and dashboards skip real work.
            return {"status": "failed",
                    "cost_usd": cost,
                    "error": "writes denied by policy or guard; "
                             "nothing was written",
                    "summary": reply}
        if _node_is_mutating(cfg, node, ctx.root) and not (
                getattr(tr, "applied", False)
                or getattr(tr, "changed", None)):
            return {"status": "failed",
                    "cost_usd": cost,
                    "error": "task proposed no applied edits",
                    "summary": reply}
        return {"status": "done", "cost_usd": cost, "summary": reply}
    if node.kind == "goal":
        from .goal_loop import GoalSpec, run_goal_loop
        client, index = _client_and_index(ctx)
        result = run_goal_loop(
            ctx.root, cfg, client, index,
            GoalSpec(
                condition=node.prompt,
                verify_cmd=node.verify_cmd,
                max_iterations=node.max_iterations,
                max_cost_usd=node.max_cost_usd,
                max_minutes=node.max_minutes,
            ),
        )
        return {
            "status": "done" if result.met else "failed",
            "cost_usd": result.total_cost_usd,
            "summary": (f"goal met={result.met} stop={result.stop_reason} "
                        f"iterations={len(result.iterations)}"),
            "error": "" if result.met else f"goal stopped: {result.stop_reason}",
            "checkpoint_id": result.final_checkpoint_id,
        }
    if node.kind == "subagent_parallel":
        from . import subagent
        from .tools import execution as exec_tools

        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
            return {"status": "failed", "error": "cancelled", "summary": ""}

        client, index = _client_and_index(ctx)
        if client is None:
            return {"status": "failed", "error": "missing model client", "summary": ""}

        run_root = ctx.root
        branch = ""
        if node.worktree_isolated:
            try:
                from . import worktree
                handle = worktree.create_session_worktree(
                    ctx.root, f"wf-{node.id}",
                    session_id=ctx.run.run_id, dirty_policy="refuse",
                    ephemeral=False)
                run_root = handle.path
                branch = handle.branch
            except Exception as exc:
                return {"status": "failed",
                        "error": f"worktree: {type(exc).__name__}: {exc}"}

        work_index = index
        work_cfg = cfg
        if run_root != ctx.root:
            from .index import Index
            work_index = Index.load(run_root) or Index(run_root, [])
            work_cfg = session_ctx.clone_config(cfg)
            work_cfg._root = str(run_root)

        # Build structured worker entries with role, profile, evidence_scope, depends_on
        entries: list[dict[str, Any]] = []
        if node.subagents:
            for s_idx, item in enumerate(node.subagents, 1):
                entries.append({
                    "id": str(item.get("id") or f"s{s_idx}"),
                    "role": str(item.get("role") or node.role or "explore").strip().lower(),
                    "profile": str(item.get("profile") or node.profile or "").strip(),
                    "evidence_scope": tuple(item.get("evidence_scope") or ()),
                    "brief": str(item.get("brief") or item.get("content") or item.get("prompt") or "").strip(),
                    "depends_on": tuple(item.get("depends_on") or ()),
                })
        else:
            briefs = _parallel_briefs(node.prompt)
            node_role = str(node.role or "explore").strip().lower()
            node_profile = str(node.profile or "").strip()
            node_scope = tuple(node.evidence_scope or ())
            for b_idx, brief in enumerate(briefs):
                if len(briefs) > 1 and len(node_scope) == len(briefs):
                    item_scope = (node_scope[b_idx],)
                else:
                    item_scope = node_scope
                entries.append({
                    "id": f"s{b_idx + 1}",
                    "role": node_role,
                    "profile": node_profile,
                    "evidence_scope": item_scope,
                    "brief": brief,
                    "depends_on": (),
                })

        parent_policy = getattr(work_cfg, "policy", None)
        if parent_policy is None:
            cur = session_ctx.current_session()
            if cur is not None:
                parent_policy = getattr(cur, "policy", None)

        prepared_by_id: dict[str, dict[str, Any]] = {}
        for entry in entries:
            prep, prep_err = exec_tools._prepare_child_plan_item(
                work_index,
                work_cfg,
                client,
                {
                    "role": entry["role"],
                    "content": entry["brief"],
                    "profile": entry["profile"],
                    "evidence_scope": entry["evidence_scope"],
                    "session_id": "",
                },
                parent_policy=parent_policy,
                root=run_root,
            )
            if prep is None or prep_err:
                return {
                    "status": "failed",
                    "error": prep_err or f"subagent {entry['id']} preparation failed",
                    "summary": "",
                }
            prepared_by_id[entry["id"]] = prep

        parent_ctx = session_ctx.SessionContext(
            root=run_root,
            cfg=work_cfg,
            idx=work_index,
            client=client,
            policy=parent_policy,
            parent_session_id=ctx.run.run_id,
            mode="daemon",
        )
        if ctx.cancel_event is not None:
            parent_ctx.cancel_event = ctx.cancel_event

        max_par = max(1, int(ctx.spec.max_parallel or 1))
        has_deps = any(entry["depends_on"] for entry in entries)
        legacy_unpartitioned = (
            not node.subagents
            and not node.evidence_scope
            and len(entries) > 1
            and entries[0]["role"] == "explore"
        )

        statuses: dict[str, str] = {e["id"]: "pending" for e in entries}
        ordered_outcomes: list[tuple[dict[str, Any], Any]] = []
        outcomes_meta: dict[str, dict[str, Any]] = {}
        cancelled = False

        def _dispatch_wave(wave_entries: list[dict[str, Any]]) -> None:
            specs = [
                subagent.SubagentSpec(
                    role=e["role"],
                    brief=e["brief"],
                    evidence_scope=e["evidence_scope"],
                    profile=e["profile"],
                )
                for e in wave_entries
            ]
            wave_preps = [prepared_by_id[e["id"]] for e in wave_entries]
            runner = exec_tools.make_subagent_runner(
                wave_preps,
                parent_cfg=work_cfg,
                parent_client=client,
                parent_root=ctx.root,
                cancel_event=ctx.cancel_event,
                run_id=ctx.run.run_id,
                outcomes_meta=outcomes_meta,
            )
            workers = max(1, min(len(specs), max_par))
            outs = subagent.run_parallel_subagents(
                parent_ctx, specs, max_workers=workers, runner=runner,
            )
            for e, out in zip(wave_entries, outs):
                statuses[e["id"]] = "done" if out.ok else "failed"
                ordered_outcomes.append((e, out))

        if has_deps:
            while any(st == "pending" for st in statuses.values()):
                if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                    cancelled = True
                    break
                progressed = False
                ready_wave: list[dict[str, Any]] = []
                for e in entries:
                    if statuses[e["id"]] != "pending":
                        continue
                    deps = e["depends_on"]
                    if any(statuses.get(d) in ("failed", "skipped") for d in deps):
                        statuses[e["id"]] = "skipped"
                        ordered_outcomes.append((
                            e,
                            subagent.SubagentOutcome(
                                e["role"], "", False, "", [],
                                error="a dependency did not complete",
                            ),
                        ))
                        progressed = True
                        continue
                    if all(statuses.get(d) == "done" for d in deps):
                        ready_wave.append(e)
                if ready_wave:
                    _dispatch_wave(ready_wave)
                    progressed = True
                if not progressed:
                    for e in entries:
                        if statuses[e["id"]] == "pending":
                            statuses[e["id"]] = "failed"
                            ordered_outcomes.append((
                                e,
                                subagent.SubagentOutcome(
                                    e["role"], "", False, "", [],
                                    error="unresolved subagent dependency",
                                ),
                            ))
                    break
        elif legacy_unpartitioned:
            for e in entries:
                if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                    cancelled = True
                    break
                _dispatch_wave([e])
        else:
            if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                cancelled = True
            else:
                _dispatch_wave(entries)

        if cancelled:
            return {
                "status": "failed",
                "error": "cancelled",
                "summary": "\n\n".join(
                    o.digest for _, o in ordered_outcomes if o.ok and o.digest
                ),
            }

        lines: list[str] = []
        any_failed = False
        all_failed = bool(ordered_outcomes)
        for e, out in ordered_outcomes:
            if out.ok:
                all_failed = False
                lines.append(out.digest or f"[{e['id']}] done")
            else:
                any_failed = True
                lines.append(f"ERROR [{e['id']}]: {out.error or 'failed'}")
        summary = "\n\n".join(lines)
        if branch:
            summary += f"\n[worktree branch: {branch}]"
        failed = all_failed or (has_deps and any_failed)
        return {
            "status": "failed" if failed else "done",
            "summary": summary,
            "error": (
                "" if not failed else
                ("all helpers failed" if all_failed else "one or more subagents failed")
            ),
        }
    # blackboard_sync: the result summary is published by the caller, after
    # `_publish`, so the board never receives a duplicate handoff.
    if ctx.blackboard is None:
        return {"status": "done", "summary": "blackboard unavailable"}
    handoff_text = "\n".join(
        str(item.get("payload", {}).get("summary", ""))
        for item in ctx.handoffs)
    summary = _as_str(node.prompt) or f"sync {node.id}"
    if handoff_text:
        summary += "\n" + handoff_text
    return {"status": "done", "summary": summary}


def _execute_node(
    node: WorkflowNode,
    ctx: WorkflowRunContext,
    runner: Callable[[WorkflowNode, WorkflowRunContext], Any],
    persist: Callable[[], None],
) -> NodeExecution:
    prior = ctx.run.nodes.get(node.id, NodeExecution(node.id))
    base_attempts = int(prior.attempts)
    total_cost = max(0.0, float(prior.cost_usd or 0.0))
    execution = NodeExecution(node.id, status="running", attempts=base_attempts)
    for attempt in range(1, max(0, node.max_retries) + 2):
        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
            return NodeExecution(
                node.id,
                status=("pending" if attempt == 1 else "skipped"),
                attempts=base_attempts + attempt - 1,
                cost_usd=total_cost,
                error=("" if attempt == 1 else "cancelled"),
            )
        started = time.monotonic()
        execution = NodeExecution(
            node.id, status="running", attempts=base_attempts + attempt)
        ctx.run.nodes[node.id] = execution
        persist()
        try:
            value = runner(node, ctx)
            result = _normalise_result(value, node, execution.attempts,
                                       time.monotonic() - started)
        except Exception as exc:
            result = NodeExecution(
                node.id, status="failed", attempts=execution.attempts,
                elapsed_s=time.monotonic() - started,
                error=_clean_text(f"{type(exc).__name__}: {exc}", _ERROR_MAX))
        result.cost_usd += total_cost
        total_cost = result.cost_usd
        ctx.run.nodes[node.id] = result
        persist()
        if result.status != "failed" or attempt > max(0, node.max_retries):
            _publish(ctx.blackboard, str(ctx.root), ctx.run, node, result)
            return result
    return execution


def run_workflow(
    spec: WorkflowSpec,
    root: Path,
    cfg: Any,
    *,
    resume_run_id: str = "",
    blackboard: Any = None,
    runner: Callable[[WorkflowNode, WorkflowRunContext], Any] | None = None,
    cancel_event: threading.Event | None = None,
) -> WorkflowRun:
    """Run (or resume) `spec` with one shared budget and persisted state.

    Raises `WorkflowSpecError` for an invalid DAG or mismatched resume state,
    and `sandbox.SandboxRefused` before a mutating node when the D14 gate is
    not satisfied (unless the config explicitly opts out with
    ``sandbox = false``).
    """
    root = Path(root).expanduser().resolve()
    if blackboard is None:
        # Default to a run-scoped board so `publish_topic`, `subscribe_topics`
        # and `kind = "blackboard_sync"` work out of the box from the CLI,
        # instead of silently degrading to "blackboard unavailable" (R2-02).
        from . import blackboard as blackboard_mod
        blackboard = blackboard_mod.BlackboardStore()
    errors = validate_workflow_dag(spec, root=root)
    if errors:
        raise WorkflowSpecError("; ".join(errors))

    if _as_str(resume_run_id):
        run = load_workflow_run(root, resume_run_id)
        if run is None:
            raise WorkflowSpecError(f"workflow run not found: {resume_run_id}")
        if run.spec_name and run.spec_name != spec.name:
            raise WorkflowSpecError(
                f"run {run.run_id} belongs to workflow {run.spec_name!r}, "
                f"not {spec.name!r}")
        run.status = "running"
        for node in spec.nodes:
            execution = run.nodes.get(node.id) or NodeExecution(node.id)
            if execution.status != "done":
                execution.status = "pending"
                execution.error = ""
            run.nodes[node.id] = execution
        # Keep every attempt's known cost: a strict budget must count money
        # already spent even when a node is retried after a resume.
        run.total_cost_usd = sum(
            execution.cost_usd for execution in run.nodes.values())
    else:
        now = time.time()
        run = WorkflowRun(run_id=_new_run_id(), spec_name=spec.name,
                          status="running", started_at=now, updated_at=now)
        run.nodes = {node.id: NodeExecution(node.id) for node in spec.nodes}

    state_lock = threading.RLock()

    def _persist() -> None:
        with state_lock:
            save_workflow_run(root, run)

    _persist()
    budget = _make_budget(spec, cfg, run.total_cost_usd)
    session_ctx.set_run_budget(budget, cfg)
    from . import sandbox

    by_id = {node.id: node for node in spec.nodes}
    order = [node.id for node in spec.nodes]
    max_parallel = max(1, min(int(spec.max_parallel or 1), len(spec.nodes) or 1))
    run_runner = runner or _default_node_runner
    final_status = "running"

    while True:
        if cancel_event is not None and cancel_event.is_set():
            final_status = "cancelled"
            break
        try:
            budget.check()
        except session_ctx.RunBudgetError:
            final_status = "budget_exceeded"
            break
        pending = [node_id for node_id in order
                   if run.nodes[node_id].status == "pending"]
        if not pending:
            break
        ready: list[WorkflowNode] = []
        for node_id in pending:
            deps = by_id[node_id].depends_on
            if all(run.nodes[dep].status == "done" for dep in deps):
                ready.append(by_id[node_id])
        if not ready:
            changed = False
            for node_id in pending:
                if any(run.nodes[dep].status in ("failed", "skipped")
                       for dep in by_id[node_id].depends_on):
                    execution = run.nodes[node_id]
                    execution.status = "skipped"
                    execution.error = "a dependency did not complete"
                    changed = True
            if changed:
                _persist()
                continue
            for node_id in pending:
                execution = run.nodes[node_id]
                execution.status = "failed"
                execution.error = "unresolved dependency graph"
            final_status = "failed"
            _persist()
            break

        batch = ready[:max_parallel]
        # D14: refuse to run a mutating node unattended without an OS sandbox.
        # Mirrors goal_loop: `workspace-write`/`danger` (and approval `never`)
        # are the unattended modes that require a backend; an explicit
        # `sandbox = false` remains the documented opt-out for the ask path.
        if any(_node_is_mutating(cfg, node, root) for node in batch):
            mode = str(getattr(cfg, "permission_mode", "ask") or "ask").lower()
            approval = str(getattr(cfg, "approval_policy", "ask")
                           or "ask").lower()
            try:
                sandbox.enforce_unattended_gate(
                    cfg, permission_mode=mode, approval_policy=approval,
                    requires_sandbox=mode in ("workspace-write", "danger"))
            except sandbox.SandboxRefused as exc:
                # Persist the refusal before surfacing it: a later resume
                # retries the refused nodes once the environment is fixed.
                for node in batch:
                    execution = run.nodes[node.id]
                    execution.status = "failed"
                    execution.error = _clean_text(
                        f"unattended sandbox gate: {exc}", _ERROR_MAX)
                run.status = "failed"
                _persist()
                raise

        def _run_one(node: WorkflowNode) -> NodeExecution:
            try:
                persona = _persona_for(cfg, node, root)
            except personas.PersonaError as exc:
                # A persona that fails to load mid-run (e.g. deleted between
                # validation and execution) must not crash the runner or leave
                # a zombie "running" state: mark the node (and thus the run)
                # failed and persist it (R2-06).
                execution = NodeExecution(
                    node.id, status="failed",
                    error=_clean_text(f"persona error: {exc}", _ERROR_MAX))
                _publish(blackboard, str(root), run, node, execution)
                return execution
            node_cfg = (personas.apply_persona_to_config(cfg, persona, root=root)
                        if persona is not None else cfg)
            scope = str(root)
            handoffs = _collect_handoffs(blackboard, scope,
                                         node.subscribe_topics)
            ctx = WorkflowRunContext(
                root=root, cfg=node_cfg, spec=spec, run=run, node=node,
                blackboard=blackboard, persona=persona, handoffs=handoffs,
                cancel_event=cancel_event)
            return _execute_node(node, ctx, run_runner, _persist)

        if len(batch) > 1:
            from .session_ctx import ContextThreadPoolExecutor
            with ContextThreadPoolExecutor(
                    max_workers=min(len(batch), max_parallel)) as pool:
                results = list(pool.map(_run_one, batch))
        else:
            results = [_run_one(batch[0])]

        for result in results:
            run.nodes[result.node_id] = result
        run.total_cost_usd = sum(
            max(0.0, float(execution.cost_usd))
            for execution in run.nodes.values())
        _persist()

        if float(budget.max_cost_usd or 0.0) > 0.0 \
                and run.total_cost_usd >= float(budget.max_cost_usd):
            final_status = "budget_exceeded"
            break

    if final_status == "running":
        states = {execution.status for execution in run.nodes.values()}
        if "failed" in states:
            final_status = "failed"
        elif states - {"done", "skipped"}:
            final_status = "failed"
        else:
            final_status = "done"
    run.status = final_status
    _persist()
    return run
