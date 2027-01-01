"""Core types, dataclasses, evidence store, and shared low-level helpers."""

from __future__ import annotations

import hashlib
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import checkpoints as checkpoints_mod
from .. import events as events_mod
from .. import fileio
from .. import hooks as hooks_mod
from .. import index as index_mod
from .. import safety, workspace


_MISSING = object()


class LoopServices:
    """Explicit dependency-injection container for loop/agent collaborators.

    Replaces the scattered ``_loop_attr`` / ``_agent_attr`` ``sys.modules``
    reflection lookups (ARCH-24). Each registered attribute resolves at CALL
    time through the canonical monkeypatchable modules -- ``pedacito.loop`` for
    loop-first names, ``pedacito.agent`` then ``pedacito.loop`` for agent-first
    names -- so tests that ``monkeypatch.setattr(loop, "mark_failed", ...)``
    keep working identically, via :meth:`resolve`.

    A module builds one instance, registers its local defaults, and calls
    ``_svc.mark_failed(...)`` directly instead of ``_loop_attr("mark_failed",
    mark_failed)(...)``.
    """

    __slots__ = ("_defaults", "_agent_first")

    def __init__(self) -> None:
        object.__setattr__(self, "_defaults", {})
        object.__setattr__(self, "_agent_first", set())

    def register(self, name: str, default: Any, *, agent: bool = False) -> "LoopServices":
        self._defaults[name] = default
        if agent:
            self._agent_first.add(name)
        return self

    def resolve(self, name: str, default: Any = _MISSING) -> Any:
        """Resolve `name` to the currently-monkeypatched collaborator.

        Loop-first names replicate the original ``_loop_attr`` semantics: any
        attribute on ``pedacito.loop`` wins, unconditionally. Agent-first names
        replicate ``_agent_attr``: ``pedacito.agent`` then ``pedacito.loop``,
        each only when it is a *different* object than `default` (so an agent
        re-export of the default does not mask a loop-side monkeypatch).
        """
        if default is _MISSING:
            default = self._defaults.get(name)
        if name in self._agent_first:
            agent_mod = sys.modules.get("pedacito.agent")
            if agent_mod is not None and name in agent_mod.__dict__:
                val = agent_mod.__dict__[name]
                if val is not default:
                    return val
            loop_mod = sys.modules.get("pedacito.loop")
            if loop_mod is not None and name in loop_mod.__dict__:
                val = loop_mod.__dict__[name]
                if val is not default:
                    return val
            return default
        loop_mod = sys.modules.get("pedacito.loop")
        if loop_mod is not None and name in loop_mod.__dict__:
            return loop_mod.__dict__[name]
        return default

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        defaults = self._defaults
        if name not in defaults:
            raise AttributeError(name)
        default = defaults[name]

        def _invoke(*args, **kwargs):
            fn = self.resolve(name, default)
            if fn is None:
                raise AttributeError(name)
            return fn(*args, **kwargs)

        return _invoke


def _loop_attr(name: str, default: Any) -> Any:
    """Resolve a potentially monkeypatched attribute on pedacito.loop.

    Thin backwards-compatible wrapper over :class:`LoopServices.resolve`."""
    return _DEFAULT_SERVICES.resolve(name, default)


def _agent_attr(name: str, default: Any) -> Any:
    """Resolve a potentially monkeypatched attribute on pedacito.agent or
    pedacito.loop (agent first). Preserves the exact legacy identity-check
    semantics (an agent re-export of `default` must not mask a loop patch)."""
    agent_mod = sys.modules.get("pedacito.agent")
    if agent_mod is not None and name in agent_mod.__dict__:
        val = agent_mod.__dict__[name]
        if val is not default:
            return val
    loop_mod = sys.modules.get("pedacito.loop")
    if loop_mod is not None and name in loop_mod.__dict__:
        val = loop_mod.__dict__[name]
        if val is not default:
            return val
    return default


# A shared services instance used by the legacy `_loop_attr`/`_agent_attr`
# wrappers; modules may build their own instance via `LoopServices()`.
_DEFAULT_SERVICES = LoopServices()


@dataclass(frozen=True)
class WorkspaceRevision:
    """Canonical workspace revision shared across both execution engines (N0-C3).

    The value compares equal both to another :class:`WorkspaceRevision` and to
    its canonical dict projection, so durable JSON records and in-memory
    evidence bindings can be compared directly without losing type safety.
    """

    index_generation: int = 0
    git_head: str = ""
    mutation_seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "index_generation": int(self.index_generation or 0),
            "git_head": str(self.git_head or ""),
            "mutation_seq": int(self.mutation_seq or 0),
        }

    def short(self) -> str:
        head = (self.git_head or "").strip()[:8] or "nogit"
        return f"idx{int(self.index_generation or 0)}:{head}:m{int(self.mutation_seq or 0)}"

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, WorkspaceRevision):
            return (int(self.index_generation or 0) == int(other.index_generation or 0)
                    and str(self.git_head or "") == str(other.git_head or "")
                    and int(self.mutation_seq or 0) == int(other.mutation_seq or 0))
        if isinstance(other, dict):
            try:
                return self.to_dict() == {
                    "index_generation": int(other.get("index_generation") or 0),
                    "git_head": str(other.get("git_head") or ""),
                    "mutation_seq": int(other.get("mutation_seq") or 0),
                }
            except (TypeError, ValueError):
                return False
        if hasattr(other, "to_dict") and callable(other.to_dict):
            try:
                return self.to_dict() == other.to_dict()
            except Exception:
                return False
        return NotImplemented

    def __hash__(self) -> int:
        return hash((int(self.index_generation or 0),
                     str(self.git_head or ""),
                     int(self.mutation_seq or 0)))

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def keys(self):
        return self.to_dict().keys()

    def items(self):
        return self.to_dict().items()

    def __iter__(self):
        return iter(self.to_dict())


def coerce_workspace_revision(value: Any) -> Any:
    """Normalise a revision value to :class:`WorkspaceRevision` when possible."""
    if value is None or value == "":
        return None
    if isinstance(value, WorkspaceRevision):
        return value
    if isinstance(value, dict):
        try:
            return WorkspaceRevision(
                index_generation=int(value.get("index_generation") or 0),
                git_head=str(value.get("git_head") or ""),
                mutation_seq=int(value.get("mutation_seq") or 0),
            )
        except (TypeError, ValueError):
            return value
    if hasattr(value, "to_dict") and callable(value.to_dict):
        try:
            return coerce_workspace_revision(value.to_dict())
        except Exception:
            return value
    if all(hasattr(value, attr) for attr in (
            "index_generation", "git_head", "mutation_seq")):
        return WorkspaceRevision(
            index_generation=int(getattr(value, "index_generation", 0) or 0),
            git_head=str(getattr(value, "git_head", "") or ""),
            mutation_seq=int(getattr(value, "mutation_seq", 0) or 0),
        )
    return value


def _revision_dict(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, WorkspaceRevision):
        return value.to_dict()
    if hasattr(value, "to_dict") and callable(value.to_dict):
        try:
            return value.to_dict()
        except Exception:
            return value
    return value


@dataclass
class TaskRunContext:
    """Explicit per-run runtime blackboard, extracted from the mutable
    ``cfg._*`` attributes (ARCH-23).

    ``Config`` was overloaded as a 64-attribute mutable blackboard aliased
    across shallow ``copy.copy(cfg)`` in subagents and campaigns. This dataclass
    is the explicit per-run runtime state: :func:`task_context` returns the
    context bound to a ``cfg``; :func:`detach_task_context` returns a FRESH,
    isolated one for a child ``copy.copy(cfg)`` so it never aliases the
    parent's mutable dict/list/set state.

    ``extra`` carries the remaining blackboard fields not given a named slot;
    :func:`detach_task_context` gives a child a shallow copy of it.
    """

    cancel_event: Any = None
    steer: Any = None
    ask_user: Any = None
    events: Any = None
    active_step_trace: Any = None
    last_gate_issues: Any = None
    prior_turn_failure: Any = None
    session_id: str = ""
    root_task_id: str = ""
    task_id: str = ""
    attempt_id: int = 1
    workspace_revision: WorkspaceRevision | None = None
    extra: dict = field(default_factory=dict)
    action_recorder: Any = None


def _mint_task_id() -> str:
    return f"task_{uuid.uuid4().hex[:16]}"


def _mirror_task_ids(cfg: Any, ctx: TaskRunContext) -> None:
    if not str(ctx.root_task_id or "").strip():
        existing_root = str(getattr(cfg, "_root_task_id", "") or "").strip()
        ctx.root_task_id = existing_root or _mint_task_id()
    if not str(ctx.task_id or "").strip():
        existing_task = str(getattr(cfg, "_task_id", "") or "").strip()
        ctx.task_id = existing_task or ctx.root_task_id
    if cfg is not None:
        try:
            cfg._root_task_id = ctx.root_task_id
            cfg._task_id = ctx.task_id
        except Exception:
            pass


def task_context(cfg) -> TaskRunContext:
    """The :class:`TaskRunContext` bound to `cfg`, created lazily and cached on
    ``cfg._task_context`` (materialising from the legacy ``cfg._*`` attrs).

    Backwards compatible: every existing ``cfg._*`` attribute access keeps
    working unchanged; this simply provides an explicit, non-aliased home for
    the runtime blackboard."""
    ctx = getattr(cfg, "_task_context", None)
    if isinstance(ctx, TaskRunContext):
        _mirror_task_ids(cfg, ctx)
        return ctx
    ctx = TaskRunContext()
    _mirror_task_ids(cfg, ctx)
    try:
        rec = getattr(cfg, "_action_recorder", None)
        if rec is not None:
            ctx.action_recorder = rec
    except Exception:
        pass
    try:
        cfg._task_context = ctx
    except Exception:
        pass
    return ctx


def current_root_task_id(cfg: Any, root: Any = None, *, mint: bool = False,
                         include_active: bool = True) -> str:
    """Resolve the active root-task lineage for `cfg` without losing ownership.

    Prefer the bound :class:`TaskRunContext` (then the legacy ``_root_task_id``
    mirror) and optionally the active accepted-effect run for `root`. Only
    mint a fresh id when `mint` is true and no durable/active lineage exists.
    """
    ctx = getattr(cfg, "_task_context", None)
    rid = ""
    if isinstance(ctx, TaskRunContext):
        rid = str(ctx.root_task_id or "").strip()
    if not rid:
        rid = str(getattr(cfg, "_root_task_id", "") or "").strip()
    if not rid and include_active and root is not None:
        try:
            active = checkpoints_mod._peek_active_effect_run(root)
        except Exception:
            active = None
        if isinstance(active, dict):
            rid = str(active.get("root_task_id") or "").strip()
    if not rid and mint:
        try:
            rid = str(task_context(cfg).root_task_id or "").strip()
        except Exception:
            rid = ""
    if rid:
        try:
            if isinstance(ctx, TaskRunContext):
                if not str(ctx.root_task_id or "").strip():
                    ctx.root_task_id = rid
                if not str(ctx.task_id or "").strip():
                    ctx.task_id = (
                        str(getattr(cfg, "_task_id", "") or "").strip()
                        or rid)
                cfg._root_task_id = ctx.root_task_id
                cfg._task_id = ctx.task_id
            else:
                cfg._root_task_id = rid
                if not str(getattr(cfg, "_task_id", "") or "").strip():
                    cfg._task_id = rid
                if mint:
                    ctx2 = task_context(cfg)
                    rid = str(ctx2.root_task_id or rid)
        except Exception:
            pass
    return rid


def resume_task_lineage(root: Any, cfg: Any, task: str = "") -> str:
    """Resume the intended durable root-task lineage for an interrupted run.

    A fresh process/config normally mints a new root_task_id. When the active
    checkpoint head is an interrupted run (a pre-run baseline or a cancelled
    partial checkpoint) with matching task title, adopt its root_task_id so the
    interrupted partial edits and the resumed edits share one ownership lineage
    for root-task undo. An explicit existing lineage and a completed head are
    never overridden.
    """
    existing = current_root_task_id(
        cfg, root, mint=False, include_active=False)
    if existing:
        return current_root_task_id(
            cfg, root, mint=True, include_active=False)
    entries = []
    if root is not None:
        try:
            entries = checkpoints_mod.list_checkpoints(root)
        except Exception:
            entries = []
    head = None
    if entries:
        try:
            head_id = str(getattr(entries, "head_id", "") or "")
            if head_id:
                head = next(
                    (c for c in entries
                     if str(c.get("id") or "") == head_id), None)
            if head is None:
                head = entries[-1]
        except Exception:
            head = None
    if not isinstance(head, dict):
        return current_root_task_id(
            cfg, root, mint=True, include_active=False)
    mode = str(head.get("mode") or "")
    interrupted = mode == "cancelled" or bool(head.get("pre_run"))
    if not interrupted:
        return current_root_task_id(
            cfg, root, mint=True, include_active=False)
    root_id = checkpoints_mod._checkpoint_root_task_id(head)
    labels = [str(head.get("label") or "")]
    parent_id = str(head.get("parent_id") or "")
    if parent_id:
        try:
            parent = next(
                (c for c in entries
                 if str(c.get("id") or "") == parent_id), None)
        except Exception:
            parent = None
        if isinstance(parent, dict):
            labels.append(str(parent.get("label") or ""))
            if not root_id:
                root_id = checkpoints_mod._checkpoint_root_task_id(parent)
    if not root_id:
        return current_root_task_id(
            cfg, root, mint=True, include_active=False)
    if task:
        try:
            title = _task_title(task).strip()
        except Exception:
            title = str(task or "").strip().split("\n", 1)[0]
        if title:
            probe = " ".join(title.split())[:60]
            normalized = [" ".join(label.split()) for label in labels if label]
            if not any(probe and probe in label for label in normalized):
                return current_root_task_id(
                    cfg, root, mint=True, include_active=False)
    # Adopt the interrupted root id before any new checkpoint or task_context
    # call can mint a different ownership identity.
    try:
        ctx = getattr(cfg, "_task_context", None)
        if isinstance(ctx, TaskRunContext):
            if not str(ctx.root_task_id or "").strip():
                ctx.root_task_id = root_id
            if not str(ctx.task_id or "").strip():
                ctx.task_id = (
                    str(getattr(cfg, "_task_id", "") or "").strip()
                    or root_id)
            cfg._root_task_id = ctx.root_task_id
            cfg._task_id = ctx.task_id
        else:
            cfg._root_task_id = root_id
            if not str(getattr(cfg, "_task_id", "") or "").strip():
                cfg._task_id = root_id
    except Exception:
        pass
    return current_root_task_id(
        cfg, root, mint=True, include_active=False)


def ensure_active_effect_root(root: Any, root_task_id: str) -> None:
    """Bind the in-memory accepted-effect run for `root` to root lineage."""
    rid = str(root_task_id or "").strip()
    if not rid or root is None:
        return
    try:
        active = checkpoints_mod._peek_active_effect_run(root)
    except Exception:
        active = None
    if isinstance(active, dict):
        active["root_task_id"] = rid


def bind_agent_attempt(agent: Any, cfg: Any,
                       attempt_id: int | None = None) -> int:
    """Explicitly bind `agent` to the active attempt at a valid boundary.

    Called only when the orchestrator starts a new task/attempt (fresh
    run_task, coordinator task/repair creation) so a persistent warm-session
    agent follows a same-model retry's advanced attempt id. ``_attempt_is_current``
    itself stays strict, keeping stale-worker fences intact.
    """
    try:
        ctx = task_context(cfg)
        cur = int(attempt_id if attempt_id is not None
                  else getattr(ctx, "attempt_id", 1) or 1)
        cur = max(1, cur)
        if int(getattr(ctx, "attempt_id", 1) or 1) != cur:
            ctx.attempt_id = cur
        try:
            cfg._attempt_id = cur
        except Exception:
            pass
    except Exception:
        cur = max(1, int(attempt_id or 1))
    if agent is not None:
        binder = getattr(agent, "bind_attempt", None)
        if callable(binder):
            try:
                return int(binder(cur))
            except Exception:
                pass
        try:
            if hasattr(agent, "_attempt_id"):
                agent._attempt_id = cur
        except Exception:
            pass
    return cur


def detach_task_context(cfg) -> TaskRunContext:
    """A FRESH, isolated :class:`TaskRunContext` for a child ``copy.copy(cfg)``.

    Scalar/shared coordination values (``cancel_event``, ``steer``,
    ``session_id``) are carried over, but every mutable container gets a fresh
    copy so the child never aliases the parent's blackboard state. Does not
    mutate `cfg` (the child sets ``cfg._task_context`` itself via
    :func:`task_context`)."""
    parent = getattr(cfg, "_task_context", None)
    ctx = TaskRunContext()
    if isinstance(parent, TaskRunContext):
        ctx.cancel_event = parent.cancel_event
        ctx.steer = parent.steer
        ctx.session_id = parent.session_id
        ctx.root_task_id = (
            str(parent.root_task_id or "").strip()
            or str(getattr(cfg, "_root_task_id", "") or "").strip()
        )
        ctx.task_id = _mint_task_id()
        ctx.attempt_id = int(parent.attempt_id or 1)
        ctx.workspace_revision = parent.workspace_revision
        ctx.extra = dict(getattr(parent, "extra", None) or {})
        ctx.action_recorder = parent.action_recorder
    try:
        rec = getattr(cfg, "_action_recorder", None)
        if ctx.action_recorder is None and rec is not None:
            ctx.action_recorder = rec
    except Exception:
        pass
    return ctx


# Lines of slack when a repair finding is matched to a recorded evidence span
# (Guiding Constraint #1: hand back only what is relevant, not the file).
_EVIDENCE_WINDOW = 30
# `read_step` value recorded for spans the harness re-fetched (during NEED
# rehydration or repair auto-rehydration) rather than a gather step showed.
_READ_STEP_REFETCH = -1
# `NEED` lines honoured per round; keeps one reply's tail small (#1).

_MAX_HYPOTHESIS_LEDGER = 5

def _norm_key(path: str) -> str:
    """Normalise a read-ledger path. Models alternate between `pkg/a.py` and
    `./pkg/a.py`; the ledger, eviction pass and coverage must share one key."""
    return fileio.path_key(path)

def fileio_norm(name: str) -> str:
    from .. import fileio
    return fileio.normalise_rel(name)

# First line of a successful tool_read observation: "prep/index.html lines 315-325:".
_READ_HEAD_RX = re.compile(r"^(.+?) lines (\d+)-(\d+):")
# File-mode `context` header (tools.tool_context): "FILE CONTEXT prep/app.js".
_FILE_CTX_RX = re.compile(r"^FILE CONTEXT (\S+)", re.M)
# A numbered source line in a read observation: "  42 | text".
_NUMBERED_LINE_RX = re.compile(r"\s*(\d+) \|")
_FILE_TOKEN_RX = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./\-]*")
_FILE_EXT_RX = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")

@dataclass(frozen=True)
class EvidenceSpan:
    """One piece of exact source the harness actually showed the model.

    `start`/`end` are 1-based inclusive lines as delivered (post token-clip),
    `content_sha` is the SHA-256 of `exact_text`, and `read_step` is the
    gather step that displayed it: 0 for a harness prefetch, a positive step
    number during the lookup loop, or `_READ_STEP_REFETCH` (-1) when the
    harness re-read the range for a NEED rehydration or a repair hint. The
    hash is what makes the span *addressable*: a `NEED` line or a repair
    re-fetch can prove the text now on disk is still the text the model read.

    `revision` binds the span to the :class:`WorkspaceRevision` it was read
    under. When a later revision invalidates it, the span moves out of the
    active store but keeps its original attribution, with `stale=True`,
    `stale_reason`, and `invalidated_revision` recording why/when it stopped
    being valid. This preserves the historical audit trail without ever
    serving stale evidence as current."""

    file: str
    start: int
    end: int
    content_sha: str
    exact_text: str
    read_step: int
    revision: Any = None
    stale: bool = False
    stale_reason: str = ""
    invalidated_revision: Any = None

    @property
    def workspace_revision(self) -> Any:
        return self.revision

    @property
    def origin_revision(self) -> Any:
        return self.revision

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "start": int(self.start),
            "end": int(self.end),
            "content_sha": self.content_sha,
            "exact_text": self.exact_text,
            "read_step": int(self.read_step),
            "revision": _revision_dict(self.revision),
            "workspace_revision": _revision_dict(self.revision),
            "stale": bool(self.stale),
            "stale_reason": str(self.stale_reason or ""),
            "invalidated_revision": _revision_dict(self.invalidated_revision),
        }


def sha256_text(text: str) -> str:
    """Content hash of one evidence span's exact text."""
    return hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()


# Prose documents: a task's own words usually appear in them verbatim (the
# plan, a bug report, notes), so phrase matching cannot tell "this clause is
# about this document" from "this document merely quotes the clause".
_PROSE_DOC_EXTS = {".md", ".rst", ".txt"}


def _is_prose_doc(rel: str) -> bool:
    ext = rel.lower().rpartition(".")[2]
    return f".{ext}" in _PROSE_DOC_EXTS if ext != rel.lower() else False


def _clause_names_file(rel: str, clause: str) -> bool:
    """Whether the clause text names this file (full path or basename with
    its extension): 'update README.md' owes a README.md edit; 'reduced-motion
    behavior' does not owe an edit to whichever note quotes that phrase."""
    low = clause.lower()
    name = rel.rsplit("/", 1)[-1].lower()
    return rel.lower() in low or name in low


@dataclass
class EvidenceStore:
    """Append-only, content-addressed record of the source spans displayed.

    Lookups are tolerant of the two ways a small model writes a path
    (`pkg/a.py` and `./pkg/a.py`), matching `_norm_key`. A span records what
    *was* shown; it is never a promise about what is on disk now, so every
    rehydration reads afresh and compares hashes instead of serving the
    stored text back. `record_displayed` is how the gather loop feeds this
    store from a post-clip observation.

    Every span is bound to the active :class:`WorkspaceRevision`. Invalidation
    removes stale spans from `spans` (so they can never be served as current
    evidence) while archiving a stale copy in `history` with the original
    revision intact -- keeping historical attribution for audits and repair
    explanations."""

    spans: list[EvidenceSpan] = field(default_factory=list)
    history: list[EvidenceSpan] = field(default_factory=list)
    revision: Any = None

    def bind_revision(self, revision: Any) -> Any:
        """Set the default revision new spans bind to; returns the normalised
        revision. Any still-unbound active spans are bound to it too."""
        rev = coerce_workspace_revision(revision)
        self.revision = rev
        if rev is not None and self.spans:
            self.spans = [
                span if span.revision is not None else EvidenceSpan(
                    span.file, span.start, span.end, span.content_sha,
                    span.exact_text, span.read_step, revision=rev)
                for span in self.spans
            ]
        return self.revision

    set_revision = bind_revision
    set_workspace_revision = bind_revision
    bind_workspace_revision = bind_revision

    @property
    def workspace_revision(self) -> Any:
        return self.revision

    @property
    def stale_spans(self) -> list[EvidenceSpan]:
        return self.history

    @property
    def attribution_history(self) -> list[EvidenceSpan]:
        return self.history

    def _visible_span(self, span: EvidenceSpan) -> EvidenceSpan:
        """A defensive copy with any current staleness flag cleared."""
        if not span.stale:
            return span
        return EvidenceSpan(
            span.file, span.start, span.end, span.content_sha,
            span.exact_text, span.read_step, revision=span.revision,
            stale=False, stale_reason="", invalidated_revision=None)

    def record(self, file: str, start: int, end: int, exact_text: str,
               read_step: int, revision: Any = None,
               workspace_revision: Any = None) -> EvidenceSpan:
        """Append one displayed span bound to `revision`; returns what was
        recorded."""
        selected = revision if revision is not None else workspace_revision
        rev = coerce_workspace_revision(
            selected if selected is not None else self.revision)
        span = EvidenceSpan(fileio.normalise_rel(file), int(start), int(end),
                            sha256_text(exact_text), exact_text,
                            int(read_step), revision=rev)
        self.spans.append(span)
        return span

    def record_displayed(self, obs: str, read_step: int,
                         revision: Any = None,
                         workspace_revision: Any = None) -> EvidenceSpan | None:
        """Record the numbered source lines a delivered `read`/`context`
        observation actually shows, stripping the `NNN | ` prefixes.

        Called after the token clip, so the range and the hashed text are what
        the model saw -- not what was requested. Returns None when the text is
        not a numbered read (an outline, an ERROR line, a compacted
        duplicate-range note): those display no quotable source."""
        m = _READ_HEAD_RX.match(obs or "")
        if not m:
            return None
        head_len = obs.index("\n") + 1 if "\n" in obs else len(obs)
        lines = obs[head_len:].split("\n")
        # The char-budget tail can cut the final numbered line mid-text; a
        # half line is not addressable source, so it is not credited.
        if lines and lines[-1].startswith("[truncated: context budget"):
            while lines and lines[-1].startswith("["):
                lines.pop()
            while lines and not _NUMBERED_LINE_RX.match(lines[-1]):
                lines.pop()
            if lines:
                lines.pop()           # the possibly-cut last line
        lo = int(m.group(2))
        shown: list[str] = []
        n = lo
        for ln in lines:
            pm = _NUMBERED_LINE_RX.match(ln)
            if not pm:
                # A mid-file read shows a `[context: enclosing signature;
                # module imports]` preamble before its first numbered line:
                # navigation, not source -- step over it, stop at real prose.
                if not shown and ln.startswith("["):
                    continue
                break             # notes / trailing text: the display ends
            if int(pm.group(1)) != n:
                break
            rest = ln[pm.end():]      # everything after the `|`
            shown.append(rest[1:] if rest.startswith(" ") else rest)
            n += 1
        if not shown:
            return None
        start, end = lo, lo + len(shown) - 1
        return self.record(m.group(1).strip(), start, end,
                           "\n".join(shown), read_step, revision=revision,
                           workspace_revision=workspace_revision)

    def _match(self, want: str) -> list[EvidenceSpan]:
        key = _norm_key(want)
        return [self._visible_span(s) for s in self.spans
                if not s.stale and (
                    _norm_key(s.file) == key
                    or _norm_key(s.file).endswith("/" + key)
                    or key.endswith("/" + _norm_key(s.file)))]

    def _key_matches(self, file: str, wanted_key: str) -> bool:
        key = _norm_key(file)
        return (key == wanted_key or key.endswith("/" + wanted_key)
                or wanted_key.endswith("/" + key))

    def _archive(self, span: EvidenceSpan, reason: str,
                 revision: Any = None) -> EvidenceSpan:
        inv = coerce_workspace_revision(
            revision if revision is not None else self.revision)
        archived = EvidenceSpan(
            span.file, span.start, span.end, span.content_sha,
            span.exact_text, span.read_step, revision=span.revision,
            stale=True, stale_reason=str(reason or "stale"),
            invalidated_revision=inv)
        self.history.append(archived)
        return archived

    def invalidate_files(self, files, *, reason: str = "mutation",
                         revision: Any = None) -> list[EvidenceSpan]:
        """Move active spans for `files` into history with stale attribution.

        Returns the archived stale spans. Files may be a single path or an
        iterable of paths; matching follows the same tolerant path-key rule as
        `_match`."""
        if isinstance(files, (str, Path)):
            files = [files]
        keys = {_norm_key(str(f)) for f in (files or ()) if str(f or "").strip()}
        if not keys:
            return []
        keep: list[EvidenceSpan] = []
        archived: list[EvidenceSpan] = []
        for span in self.spans:
            if any(self._key_matches(span.file, key) for key in keys):
                archived.append(self._archive(span, reason, revision))
            else:
                keep.append(span)
        self.spans = keep
        return archived

    def invalidate_all(self, *, reason: str = "rollback",
                       revision: Any = None) -> list[EvidenceSpan]:
        """Archive every active span as stale, clearing the active store."""
        archived = [self._archive(span, reason, revision)
                    for span in self.spans]
        self.spans = []
        return archived

    def invalidate_stale(self, revision: Any = None, *,
                         reason: str = "stale_revision",
                         files=None) -> list[EvidenceSpan]:
        """Evict active spans whose bound revision no longer matches
        `revision` (defaults to the store's bound revision), preserving their
        historical attribution in `history`."""
        cur = coerce_workspace_revision(
            revision if revision is not None else self.revision)
        if cur is None:
            return []
        file_keys = None
        if files is not None:
            if isinstance(files, (str, Path)):
                files = [files]
            file_keys = {_norm_key(str(f)) for f in files
                         if str(f or "").strip()}
        keep: list[EvidenceSpan] = []
        archived: list[EvidenceSpan] = []
        for span in self.spans:
            if file_keys is not None and not any(
                    self._key_matches(span.file, k) for k in file_keys):
                keep.append(span)
                continue
            if span.revision is not None and coerce_workspace_revision(
                    span.revision) == cur:
                keep.append(span)
                continue
            archived.append(self._archive(span, reason, cur))
        self.spans = keep
        return archived

    validate_revision = invalidate_stale
    prune_stale = invalidate_stale
    invalidate_for_revision = invalidate_stale
    prune_for_revision = invalidate_stale

    @property
    def archived_spans(self) -> list[EvidenceSpan]:
        return self.history

    def spans_for_revision(self, revision: Any) -> list[EvidenceSpan]:
        cur = coerce_workspace_revision(revision)
        return [self._visible_span(s) for s in self.spans
                if not s.stale and s.revision is not None
                and coerce_workspace_revision(s.revision) == cur]

    def stale_spans_for_revision(self, revision: Any) -> list[EvidenceSpan]:
        cur = coerce_workspace_revision(revision)
        return [s for s in self.history
                if s.revision is not None
                and coerce_workspace_revision(s.revision) == cur]

    def history_for_file(self, file: str) -> list[EvidenceSpan]:
        key = _norm_key(file)
        return [s for s in self.history if self._key_matches(s.file, key)]

    def attribution_by_revision(self) -> dict[str, list[EvidenceSpan]]:
        out: dict[str, list[EvidenceSpan]] = {}
        for span in (*self.spans, *self.history):
            rev = _revision_dict(span.revision)
            if isinstance(rev, dict):
                key = f"idx{rev.get('index_generation', 0)}:" \
                      f"{str(rev.get('git_head', ''))[:12]}:" \
                      f"m{rev.get('mutation_seq', 0)}"
            else:
                key = str(rev or "unbound")
            out.setdefault(key, []).append(span)
        return out

    revision_attribution = attribution_by_revision

    def attribution(self) -> list[dict[str, Any]]:
        """Full attribution view: active spans plus archived stale spans, each
        carrying its bound revision and validity status."""
        out: list[dict[str, Any]] = []
        for span, status in (
                [(s, "valid") for s in self.spans]
                + [(s, "stale") for s in self.history]):
            rec = span.to_dict()
            rec["status"] = "stale" if span.stale else status
            if span.stale:
                rec["reason"] = span.stale_reason
            out.append(rec)
        return out

    def for_file(self, file: str) -> list[EvidenceSpan]:
        return self._match(file)

    def covering(self, file: str, start: int, end: int) -> list[EvidenceSpan]:
        """Spans inside `file` that already show every line of `start`-`end`."""
        lo, hi = int(start), int(end)
        return [s for s in self._match(file) if s.start <= lo and hi <= s.end]

    def nearby(self, file: str, start: int, end: int,
               window: int = _EVIDENCE_WINDOW) -> list[EvidenceSpan]:
        """Spans in `file` overlapping `start`-`end` or within `window` lines
        of it: the proximity rule the repair auto-rehydration is gated on."""
        lo, hi = int(start), int(end)
        return [s for s in self._match(file)
                if not (s.end < lo - window or s.start > hi + window)]

    def exact(self, file: str, start: int, end: int) -> EvidenceSpan | None:
        """The newest span recorded for exactly this range, or None."""
        hits = [s for s in self._match(file)
                if (s.start, s.end) == (int(start), int(end))]
        return hits[-1] if hits else None

    def digest(self, *, include_history: bool = False) -> str:
        """One line per recorded span: `rel a-b sha=…`. A cheap durable
        record of what was displayed, hash-pinned so a later `NEED` or a
        repair can address exactly the text the model saw -- even after the
        conversation itself has been folded or evicted. With
        `include_history=True`, stale spans follow with their reason and
        original revision attribution."""
        lines = [
            f"{s.file} {s.start}-{s.end} sha={s.content_sha[:12]}"
            for s in self.spans]
        if include_history:
            for s in self.history:
                rev = _revision_dict(s.revision)
                rev_txt = (f"{rev.get('git_head', '')[:8]}:"
                           f"m{rev.get('mutation_seq', 0)}"
                           if isinstance(rev, dict) else str(rev or ""))
                lines.append(
                    f"{s.file} {s.start}-{s.end} sha={s.content_sha[:12]} "
                    f"[stale:{s.stale_reason or 'stale'} rev={rev_txt}]")
        return "\n".join(lines)[:2000]

@dataclass
class _PackItem:
    """One gathered SOURCE item plus the metadata the packer scores."""
    text: str
    order: int
    kind: str = ""
    file: str = ""
    start: int = 0
    end: int = 0
    tokens: set = field(default_factory=set)
    lower: str = ""

@dataclass
class FailureIdentity:
    """One failing test, stable across runs by node id + assertion signature."""
    test_id: str
    signature: str = ""
    kind: str = "failed"          # "failed" | "error"
    file: str = ""                # location line from the traceback block
    line: int = 0
    block: str = ""
    frames: list[tuple[str, int, str]] = field(default_factory=list)


@dataclass
class FailureDiff:
    """Identity-level comparison of a pre-edit and post-edit test run.

    `new` drives repair. `fixed`, `still_failing` and `pre_existing` are kept
    for the packet and the run log: `pre_existing` is every failure the suite
    already had before the edit, and `still_failing` is the subset still red.
    """
    new: list[FailureIdentity] = field(default_factory=list)
    fixed: list[FailureIdentity] = field(default_factory=list)
    pre_existing: list[FailureIdentity] = field(default_factory=list)
    still_failing: list[FailureIdentity] = field(default_factory=list)

    @property
    def has_new(self) -> bool:
        return bool(self.new)

def _project_rel(root: Path, name: str) -> str:
    """Project-relative path for a traceback frame, or "" for a path outside
    the project or inside an environment directory (`.venv`, site-packages,
    node_modules...). Those frames are never sent to repair."""
    if not name:
        return ""
    path = Path(name)
    if not path.is_absolute():
        path = Path(root) / path
    try:
        rel = path.resolve().relative_to(Path(root).resolve())
    except (OSError, RuntimeError, ValueError):
        return ""
    parts = [part.lower() for part in rel.parts]
    if any(part in {".venv", "venv", ".tox", "node_modules", "site-packages",
                    "dist-packages"} for part in parts):
        return ""
    if any("site-packages" in part or "dist-packages" in part
           for part in parts):
        return ""
    return rel.as_posix()


def _same_rel(a: str, b: str) -> bool:
    ka, kb = fileio.path_key(a or ""), fileio.path_key(b or "")
    return bool(ka and kb and (ka == kb or ka.endswith("/" + kb)
                               or kb.endswith("/" + ka)))

@dataclass
class TaskResult:
    """What one task run produced: the edit results, the reply, whether any
    writes landed, the files re-indexed, and the (possibly refreshed) index.
    `steps` is the lookup phase's action log ("4. browser ..."), which lets
    the outer loop tell objectively whether a verification task drove the app."""
    results: list
    reply: str
    applied: bool
    changed: list[str]
    idx: index_mod.Index
    session: Path | None = None
    steps: list[str] = field(default_factory=list)
    # True when the reply's only edit blocks were null edits (SEARCH ==
    # REPLACE) and the reply did not itself declare the work complete; the
    # outer loop treats that as a failed attempt, not "already done".
    fabricated: bool = False
    # The run's backup snapshot dir (when cfg.backup is on): what the
    # rollback-if-worse guard restores to undo a repair that made the check
    # worse.
    backup_dir: Path | None = None
    # Whether a run/browser/screenshot action actually executed and produced
    # a non-error observation. None means the caller predates the flag; the
    # steps log is then used as the fallback. A merely ATTEMPTED live step
    # (bad URL, missing server) is not evidence.
    live_ok: bool | None = None
    # WHICH live actions produced an observation ("run", "run_test",
    # "browser", "screenshot"). A title that asks what the page/canvas showed
    # is not satisfied by a `run` that only started the process, so the gate
    # reads the kinds, not just the flag. None means the caller predates the
    # field; the steps log is then used as the fallback.
    live_kinds: tuple[str, ...] | None = None
    # Deterministic/verifier findings on the proposed edits (verify.Finding).
    findings: list = field(default_factory=list)
    # R8 provenance (BUG-215): file -> clause ids each result's patch serves,
    # the clause id -> text legend, and the edit clauses no patch evidenced
    # ("unaccepted"). The JSONL result frame and the RPC summary carry these
    # so machine clients can show what the review page shows.
    clauses: dict = field(default_factory=dict)
    clause_texts: dict = field(default_factory=dict)
    unaccepted: list = field(default_factory=list)
    # Exit-code verdict overriding a clean finish: False when a protected,
    # sensitive or policy guard refused a gather-phase write (BUG-03). None means
    # no objection was recorded.
    ok: bool | None = None
    # Per-task usage: tokens, cache-hit ratio, seconds, cost (see _task_stats).
    stats: dict = field(default_factory=dict)
    # True when the task stopped early because it hit max_task_seconds or
    # max_task_completion_tokens (partial/aborted work).
    budget_hit: bool = False
    # The specific task budget that caused the stop, for an honest CLI verdict.
    budget_reason: str = ""
    # Canonical terminal stop reason (e.g. "max_task_seconds",
    # "progress_timeout", "finish"), propagated to GUI/CLI/RPC surfaces.
    stop_reason: str = ""
    # Bounded reasons the structured-edit validator refused a reply (the
    # `schema_rejection` events). The CLI explains them when no edit landed.
    schema_rejections: list = field(default_factory=list)
    # The post-edit impacted-tests verdict: None when the tests did not run
    # (verification off / no test command), else True/False from the last
    # verification round. `ask --strict` exits nonzero on False.
    tests_ok: bool | None = None
    # True when the impacted suite is red but EVERY remaining failure predates
    # this task (R2): no new identity and no worse count. `ask --strict` then
    # treats the run as clean -- a recorded pre-existing failure is not a task
    # failure (BUG-220). False whenever a gate or a new test failure is red.
    tests_preexisting_only: bool = False
    # WP-8104: the infrastructure kind ('timeout', 'missing_dependency',
    # 'collection_error', 'infra') when the test run stopped BEFORE any test
    # verdict -- a not_run outcome, not a failed test. '' when real test
    # evidence exists (or no run happened). The CLI reports 'not_run' and
    # the plan marks the task unverified instead of ticking it done.
    tests_infra: str = ""
    # Green-ratchet bookkeeping (`auto` only): True when this task's step
    # failed its check after all repair rounds and was UNDONE -- files
    # restored from the step's snapshot, step-created files removed -- and
    # `rollback_info` holds that rollback's report (restored/deleted/skipped).
    rolled_back: bool = False
    rollback_info: dict = field(default_factory=dict)
    # BUG-5107: the checkpoint recorded after this task's writes and the
    # pre-run baseline it started from. The CLI mirrors both onto the
    # SessionStore turns so `/rewind` restores files in lockstep.
    checkpoint_id: str = ""
    pre_checkpoint_id: str = ""
    # WP-8103: `applied` is strictly "at least one edit Result.ok"; `settled`
    # means ANY work landed (edit results OR gather-phase write/move/delete
    # mutations); `no_change_needed` means the task correctly concluded that
    # no change was required (an honest no-op, not a silent skip). `settled`
    # is None by default and falls back to `applied` in `__post_init__`, so a
    # caller that constructs a TaskResult with only the legacy `applied` flag
    # (mocks, out-of-tree consumers) keeps the old "work landed" reading.
    settled: bool | None = None
    no_change_needed: bool = False
    # WP-9630 additive action telemetry (all defaulted at the end so existing
    # positional/dataclass consumers keep working; `steps` stays a string list).
    action_log: list = field(default_factory=list)
    actions: list = field(default_factory=list)
    action_log_meta: dict = field(default_factory=dict)
    action_log_truncated: bool = False
    action_log_dropped: int = 0
    first_useful_action: dict | None = None
    timestamps: dict = field(default_factory=dict)
    replies: list = field(default_factory=list)
    reply_sha256: str = ""
    reply_chars: int = 0

    def __post_init__(self):
        if self.settled is None:
            self.settled = bool(self.applied)


def _snapshot_stats(client) -> dict:
    """Copy of a client's cumulative usage counters (test doubles may have
    none)."""
    st = getattr(client, "stats", None)
    if not isinstance(st, dict):
        return {}
    return {k: v for k, v in st.items() if isinstance(v, (int, float))}


def _task_stats(client, before: dict, started: float) -> dict:
    """Usage consumed since `before`: calls, tokens, cached share, dollars."""
    now = _snapshot_stats(client)
    d = {k: now.get(k, 0) - before.get(k, 0) for k in now}
    pt = d.get("prompt_tokens", 0)
    return {"calls": d.get("calls", 0), "prompt_tokens": pt,
            "completion_tokens": d.get("completion_tokens", 0),
            "cached_tokens": d.get("cached_tokens", 0),
            "cache_write_tokens": d.get("cache_write_tokens", 0),
            "cache_hit": round(d.get("cached_tokens", 0) / pt, 3) if pt else 0.0,
            "cost": round(d.get("cost", 0.0), 6),
            "seconds": round(time.time() - started, 2)}


def safe_text(text: str, cfg=None) -> str:
    """`text` with secret-looking values and private filesystem paths
    masked when redaction is on (log lines and session files must not become
    a secret store)."""
    if cfg is not None and not getattr(cfg, "redact_secrets", True):
        return text
    return safety.scrub(text)


def _fire(cfg, root, event: str, **fields):
    """Fire a user hook; a HookResult that allows when none is configured."""
    if not hooks_mod.has_hooks(cfg, event, root):
        return hooks_mod.HookResult()
    return hooks_mod.fire(cfg, root, event, **fields)

@dataclass(frozen=True)
class _RedRun:
    """Routing verdict for one red test run (WP-4105D). `real` is what repair
    may see; `unverified` means the run stays red and is not repaired."""
    real: tuple[FailureIdentity, ...]
    unverified: bool
    category: str
    summary: str

_LSP_GATE_MAX_BYTES = 1_048_576


@dataclass(frozen=True)
class _LSPGate:
    """Baseline state of the opt-in LSP diagnostics gate for one symbol batch.
    `texts` holds each file's pre-edit text ("" for a file the edit creates,
    None when it could not be read or is too large to compare)."""
    rels: tuple[str, ...]
    env: Any
    texts: dict
    before_status: str
    before: tuple
    remaining: float

# ---------------------------------------------------------------- task journal
def _journal_root(journal) -> Path | None:
    """The project root a journal lives under (``<root>/.pedacito/journal/``),
    or None when it cannot be derived."""
    try:
        p = Path(journal.path)
        if not p.is_absolute():
            return None
        # <root>/.pedacito/journal/<stem>.jsonl  ->  up three levels
        parent = p
        for _ in range(3):
            parent = parent.parent
        return parent
    except Exception:
        return None


def _journal_surface_error(root, message: str) -> None:
    """Surface a journal disk error to the run log and stderr; never raise."""
    try:
        if root is not None:
            workspace.log_event(Path(root), message, "ERROR")
    except Exception:
        pass
    try:
        print(f"  [task journal] {message}", file=sys.stderr)
    except Exception:
        pass


def _journal_open(root, cfg, task: str):
    """Best-effort `TaskJournal` for this task, stored on ``cfg._task_journal``
    (and on the bound session, so subprocess helpers can append too). Returns
    the journal or None when the root is absent / read-only. A lost durability
    guarantee is surfaced, never swallowed."""
    try:
        from .. import journal as journal_mod
        sid = ""
        try:
            from .. import session_ctx
            sess = session_ctx.current_session()
            if sess is not None:
                sid = str(sess.session_id)
        except Exception:
            pass
        journal = journal_mod.TaskJournal(root, task, session_id=sid)
        journal.append("task_start", task=(task or "")[:400])
        if getattr(journal, "durable", True) is False:
            _journal_surface_error(root, journal.error)
        try:
            from .. import session_ctx
            sess = session_ctx.current_session()
            if sess is not None:
                sess._task_journal = journal
        except Exception:
            pass
        return journal
    except Exception as exc:
        _journal_surface_error(root, f"could not open task journal: {exc}")
        return None


def _journal_append(cfg, kind: str, **data) -> None:
    """Append one journal record, surfacing (not swallowing) durability loss."""
    journal = getattr(cfg, "_task_journal", None)
    if journal is None:
        return
    try:
        journal.append(kind, **data)
    except Exception as exc:
        _journal_surface_error(_journal_root(journal),
                               f"journal append failed: {exc}")
        return
    if getattr(journal, "durable", True) is False:
        _journal_surface_error(
            _journal_root(journal),
            f"task journal lost its durability guarantee: {journal.error}")


def _journal_close(cfg, status: str = "completed") -> None:
    """Close (append task_end with `status`) and detach the task journal, best
    effort. A non-durable journal is surfaced, never silently claimed as a
    durable terminal outcome."""
    journal = getattr(cfg, "_task_journal", None)
    if journal is not None:
        try:
            journal.close(status=status)
            if getattr(journal, "durable", True) is False:
                _journal_surface_error(
                    _journal_root(journal),
                    f"task journal is not durable; terminal outcome "
                    f"'{status}' is unrecoverable: {journal.error}")
        except Exception as exc:
            _journal_surface_error(_journal_root(journal),
                                   f"could not close task journal: {exc}")
    try:
        cfg._task_journal = None
    except Exception:
        pass
    try:
        from .. import session_ctx
        sess = session_ctx.current_session()
        if sess is not None:
            sess._task_journal = None
    except Exception:
        pass


def _recover_atomic(root, cfg) -> None:
    """Roll back any atomic edit transaction a previous run left mid-commit.

    Runs before this run snapshots or writes anything, so the pre-run
    checkpoint captures the rolled-back state. Best effort and surfaced: a
    leftover transaction that cannot be recovered must not stop the run, but
    it is reported."""
    try:
        from .. import journal as journal_mod
        restored = journal_mod.recover_atomic(root)
        if restored:
            print(f"  [recovered {len(restored)} file(s) from an interrupted "
                  f"atomic edit transaction]", file=sys.stderr)
    except Exception as exc:
        try:
            print(f"  [could not recover a leftover atomic edit transaction: "
                  f"{exc}]", file=sys.stderr)
        except Exception:
            pass

def _cancel_requested(cfg, client=None) -> bool:
    """True when the GUI/TUI cancellation token for this run is set.

    Accepts a threading.Event, any object with `is_set()`, or a callable
    predicate. Checked between tasks so a Stop never starts another worker
    session, even when the abort landed between LLM calls.
    """
    sources = [getattr(cfg, "_cancel_event", None)]
    ctx = getattr(cfg, "_task_context", None)
    if isinstance(ctx, TaskRunContext) and ctx.cancel_event is not None:
        sources.append(ctx.cancel_event)
    if client is not None:
        sources.append(getattr(client, "cancel_event", None))
    try:
        from .. import session_ctx
        sess = session_ctx.current_session()
        if sess is not None:
            sources.append(getattr(sess, "cancel_event", None))
    except Exception:
        pass
    for source in sources:
        if source is None:
            continue
        checker = getattr(source, "is_set", None)
        try:
            if callable(checker):
                if checker():
                    return True
            elif callable(source):
                if source():
                    return True
            elif source:
                return True
        except Exception:
            continue
    return False


def _format_timeout_seconds(value: Any) -> str:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return ""
    if num <= 0 or num != num:
        return ""
    if abs(num - round(num)) < 1e-6:
        return str(int(round(num)))
    return f"{num:g}"


def timeout_stop_message(reason: str, limit: Any = None) -> str:
    """Honest, machine- and human-readable timeout abort text.

    Examples: ``"Timed out: max_task_seconds (900s) reached"`` and
    ``"Timed out: progress_timeout (120s) reached"``.
    """
    name = str(reason or "").strip().lower()
    if name in ("progress_timeout", "server_stall"):
        name = "progress_timeout"
    secs = _format_timeout_seconds(limit)
    if name in ("max_task_seconds", "progress_timeout"):
        if secs:
            return f"Timed out: {name} ({secs}s) reached"
        return f"Timed out: {name} reached"
    label = name or "timeout"
    if secs:
        return f"Timed out: {label} ({secs}s) reached"
    return f"Timed out: {label} reached"


_TIMEOUT_LIMIT_RE_CACHE: dict[str, re.Pattern[str]] = {}


def _extract_timeout_limit(text: str, reason: str, cfg: Any = None) -> float | None:
    key = str(reason or "")
    pat = _TIMEOUT_LIMIT_RE_CACHE.get(key)
    if pat is None:
        pat = re.compile(
            re.escape(key) + r"\s*(?:=|\()\s*([0-9]+(?:\.[0-9]+)?)",
            re.IGNORECASE)
        _TIMEOUT_LIMIT_RE_CACHE[key] = pat
    m = pat.search(str(text or ""))
    if m:
        try:
            return float(m.group(1))
        except (TypeError, ValueError):
            pass
    if cfg is not None:
        attr = "progress_timeout" if key == "progress_timeout" else key
        try:
            val = float(getattr(cfg, attr, 0) or 0)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    return None


def timeout_reason_from_text(text: str, *, cfg: Any = None) -> tuple[str, str]:
    """Return ``(canonical_reason, explicit_message)`` for timeout abort text.

    Recognizes ``progress_timeout`` / server-stall aborts and
    ``max_task_seconds`` / wall-clock budget stops. Returns ``("", "")`` for
    ordinary errors and real user cancellations.
    """
    low = " ".join(str(text or "").split()).lower()
    if not low:
        return "", ""
    if ("progress_timeout" in low
            or "server_stall" in low
            or "no response or token progress" in low
            or "waiting on model" in low
            or "server at " in low and "stalled" in low):
        limit = _extract_timeout_limit(str(text or ""), "progress_timeout", cfg)
        return "progress_timeout", timeout_stop_message(
            "progress_timeout", limit)
    if ("max_task_seconds" in low or "wall clock >=" in low):
        # `max_task_seconds=900` in wall-clock strings uses `=`, and the
        # explicit message form uses `(...)`; both are handled above.
        if "wall clock >=" in low and "max_task_seconds" not in low:
            limit = None
        else:
            limit = _extract_timeout_limit(str(text or ""), "max_task_seconds", cfg)
        return "max_task_seconds", timeout_stop_message(
            "max_task_seconds", limit)
    return "", ""


def timeout_stop_info(stop_reason: str = "", error: str = "", *,
                      cfg: Any = None, extra: str = "",
                      preferred: str = "") -> tuple[str, str]:
    """Normalize timeout stop fields to ``(canonical_reason, explicit_text)``."""
    sr = str(stop_reason or "").strip()
    sr_low = sr.lower()
    if sr_low in ("progress_timeout", "server_stall"):
        limit = None
        if cfg is not None:
            try:
                limit = float(getattr(cfg, "progress_timeout", 0) or 0) or None
            except (TypeError, ValueError):
                limit = None
        return "progress_timeout", (
            sr if sr.lower().startswith("timed out:")
            else timeout_stop_message("progress_timeout", limit))
    if sr_low == "max_task_seconds":
        limit = None
        if cfg is not None:
            try:
                limit = float(getattr(cfg, "max_task_seconds", 0) or 0) or None
            except (TypeError, ValueError):
                limit = None
        return "max_task_seconds", (
            sr if sr.lower().startswith("timed out:")
            else timeout_stop_message("max_task_seconds", limit))
    for text in (preferred, extra, error, sr):
        reason, msg = timeout_reason_from_text(text, cfg=cfg)
        if reason:
            return reason, msg
    if str(preferred or "").strip().lower().startswith("timed out:"):
        pref = str(preferred).strip()
        low = pref.lower()
        if "progress_timeout" in low:
            return "progress_timeout", pref
        if "max_task_seconds" in low:
            return "max_task_seconds", pref
        return "timeout", pref
    return "", ""


def _localized_text(key: str, default: str, *, lang: str | None = None,
                    **kwargs: Any) -> str:
    """Look up a WP-91104 locale key with an English fallback when missing."""
    text = ""
    try:
        from .. import i18n
        text = i18n.t(key, lang, **kwargs) if kwargs else i18n.t(key, lang)
    except Exception:
        text = ""
    if not text or text == key:
        text = default
    if kwargs:
        try:
            class _Safe(dict):
                def __missing__(self, name):
                    return "{" + str(name) + "}"
            text = text.format_map(_Safe(kwargs))
        except Exception:
            pass
    return text


def timeout_user_message(reason: str, limit: Any = None, *,
                         lang: str | None = None) -> str:
    """Explicit human-facing timeout copy (never opaque ``"cancelled"``).

    Uses locale keys ``timeout.progress`` / ``timeout.max_task_seconds`` when
    present, falling back to the built-in English strings.
    """
    name = str(reason or "").strip().lower()
    if name in ("progress_timeout", "server_stall", "progress"):
        secs = _format_timeout_seconds(limit)
        if secs:
            default = f"Timed out after {secs}s waiting on model"
            return _localized_text(
                "timeout.progress", default, lang=lang, seconds=secs)
        # Without a known limit, avoid formatting a locale template with a
        # dangling unit such as "Timed out after s waiting on model".
        return "Timed out waiting on model"
    secs = _format_timeout_seconds(limit)
    if secs:
        return _localized_text(
            "timeout.max_task_seconds",
            f"Reached max_task_seconds ({secs}s)", lang=lang, seconds=secs)
    return "Reached max_task_seconds"


def resume_metadata(*, cfg: Any = None, checkpoint_id: str = "",
                    stop_reason: str = "", error: str = "",
                    task: str = "", root: Any = "", lang: str | None = None,
                    available: bool | None = None) -> dict:
    """Resume/checkpoint metadata for CLI/TUI/GUI one-click Resume.

    Explicit-only by contract: consumers must require a user action before
    replaying. Never reports a timeout stop as opaque ``"cancelled"``.
    """
    reason, timeout_msg = timeout_stop_info(
        str(stop_reason or ""), str(error or ""), cfg=cfg)
    sr = str(stop_reason or "").strip()
    sr_low = sr.lower()
    if available is None:
        available = bool(
            timeout_msg or checkpoint_id
            or sr_low in ("max_task_seconds", "progress_timeout",
                          "server_stall", "cancelled", "interrupted"))
    action = _localized_text("resume.action", "Resume", lang=lang)
    hint = _localized_text(
        "resume.hint",
        "Click Resume to continue from the last checkpoint.", lang=lang)
    return {
        "available": bool(available),
        "requires_explicit_action": True,
        "action": action,
        "label": action,
        "hint": hint,
        "checkpoint_id": str(checkpoint_id or ""),
        "stop_reason": reason or sr,
        "timeout_kind": reason,
        "timeout_message": timeout_msg,
        "error": str(timeout_msg or error or ""),
        "task": str(task or "")[:4000],
        "root": str(root or ""),
    }


def conflict_preview_metadata(*, conflicts: Any = None, diff_preview: str = "",
                              files: Any = None, lang: str | None = None) -> dict:
    """Structured conflict/diff preview payload shared by GUI/TUI surfaces."""
    files_list = [str(f) for f in (files or ())]
    if not files_list and conflicts:
        files_list = sorted({
            str(getattr(c, "rel", "") or
                (c.get("path", "") if isinstance(c, dict) else "") or "")
            for c in conflicts
            if (getattr(c, "rel", "") or
                (c.get("path", "") if isinstance(c, dict) else ""))
        })
    title = _localized_text(
        "conflict.preview_title", "Conflict preview", lang=lang)
    body = _localized_text(
        "conflict.preview_body",
        "Conflicting changes were detected. Review the diff preview before "
        "merging.", lang=lang, files=str(len(files_list)))
    return {
        "title": title,
        "body": body,
        "conflicts": [
            (c.to_dict() if hasattr(c, "to_dict") else
             {"kind": getattr(c, "kind", ""),
              "path": getattr(c, "rel", ""),
              "detail": getattr(c, "detail", "")})
            for c in (conflicts or ())
        ],
        "files": files_list,
        "diff_preview": str(diff_preview or ""),
    }


def note_timeout_from_error(cfg: Any, exc: BaseException | str) -> str:
    """Record a timeout abort on ``cfg`` when the error text names one."""
    if cfg is None:
        return ""
    try:
        reason, msg = timeout_reason_from_text(str(exc), cfg=cfg)
        if reason:
            cfg._last_timeout_reason = reason
            cfg._last_timeout_message = msg
        return msg
    except Exception:
        return ""


def _emit_run_cancelled(root, cfg, stage: str, **fields) -> None:
    """Record a user Stop in the event log (GUI activity + TUI status)."""
    try:
        events_mod.get(root, cfg).emit("run_cancelled", stage=stage, **fields)
    except Exception:
        pass

def _task_title(task: str) -> str:
    """The title line out of a possibly-assembled worker prompt (ORIGINAL USER
    GOAL block + CURRENT TASK + notes). Title-keyed decisions must not read
    the goal block: its spec prose can contain words that change the verdict.
    With no goal block the title is the first line."""
    body = task or ""
    marker = "\nCURRENT TASK\n"
    if marker in body:
        body = body.split(marker, 1)[1]
    return body.split("\n", 1)[0]


def checkpoint_mode(cfg) -> str:
    """`auto` for a step owned by the outer loop, else `task`."""
    return "auto" if getattr(cfg, "_auto_step", 0) else "task"


def _transport_outage(e: Exception) -> bool:
    """True when an LLMError is a model-server reachability problem (a dropped
    connection, a timeout, a refused connection) rather than a code or content
    defect. Such failures must never roll back valid applied edits."""
    low = str(e or "").lower()
    return any(p in low for p in (
        "could not connect", "connection", "did not answer", "timed out",
        "unreachable", "connection refused", "connect", "failed to connect",
    ))


def _checkpoint_task(root: Path, cfg, task: str, phase: str, *,
                     required: bool = True) -> dict | None:
    """Record the pre-run baseline or the post-run checkpoint for one task.

    Fail-closed on the pre-run baseline (W059): when checkpoints are enabled
    and this is a mutating run, a snapshot failure raises
    `CheckpointRequiredError` through the central helper so no edit can land
    without a recovery point. Dry runs/review pass `required=False`; post-run
    checkpoints stay best-effort but still go through the shared helper, which
    cleans up any staged manifest on failure and never leaks orphans. The
    checkpoint is bound to the task's WAL UUID so recovery can verify the
    exact association before restoring.
    """
    mode = _loop_attr("checkpoint_mode", checkpoint_mode)(cfg)
    title = _loop_attr("_task_title", _task_title)(task).strip()[:200] or "task"
    wal_id = ""
    journal = getattr(cfg, "_task_journal", None)
    if journal is not None:
        wal_id = str(getattr(journal, "wal_id", "") or "")
    enabled = bool(getattr(cfg, "checkpoints", True))
    try:
        root_task_id = current_root_task_id(cfg, root, mint=True)
    except Exception:
        root_task_id = str(getattr(cfg, "_root_task_id", "") or "")
    ensure_active_effect_root(root, root_task_id)

    def _on_error(message: str) -> None:
        try:
            workspace.log_event(root, f"checkpoint skipped: {message}", "WARN")
        except Exception:
            pass

    if phase == "pre":
        entry = checkpoints_mod.acquire_pre_run_checkpoint(
            root, f"baseline before {title}", mode=mode, wal_id=wal_id,
            enabled=enabled, require=required, on_error=_on_error,
            root_task_id=root_task_id)
    else:
        entry = checkpoints_mod.record_checkpoint(
            root, title, mode=mode, wal_id=wal_id, enabled=enabled,
            prefix="checkpoint", on_error=_on_error,
            root_task_id=root_task_id)
    if isinstance(entry, dict) and entry.get("id"):
        _loop_attr("_journal_append", _journal_append)(
            cfg, "checkpoint", checkpoint_id=str(entry["id"]),
            phase=phase, mode=mode)
    return entry

def _suggest_escalation(root, cfg, reason: str, *, pending: bool = False) -> None:
    """Record ONE escalation reason (the first wins) and surface it as an
    `escalation_suggested` event even when no `escalate` role is configured --
    the signal is useful to a human or an outer orchestrator either way.
    `pending` stores the reason for the NEXT task (the per-profile zero-edit
    statistic is only known after this task's ladder has finished)."""
    slot = "_pending_escalation_reason" if pending else "_task_escalation_reason"
    if getattr(cfg, slot, ""):
        return
    setattr(cfg, slot, reason)
    try:
        events_mod.get(root, cfg).emit(
            "escalation_suggested", reason=reason,
            profile=getattr(cfg, "active_profile", "") or "")
    except Exception:
        pass
    print(f"  [escalation suggested: {reason}]", file=sys.stderr)


# Runtime/semantic failure shapes in test output: the patch PARSES but does
# not WORK (wrong types, missing names, failed assertions, a loop that never
# ends). SyntaxError is deliberately absent -- that is the syntax gate's job,
# and a parse failure is a different repair skill, not a stronger-model case.
_SEMANTIC_FAILURE_RE = re.compile(
    r"\bTypeError\b|\bReferenceError\b|\bRangeError\b|\bRecursionError\b"
    r"|\bAssertionError\b|\bassertion failed\b|\binfinite loop\b"
    r"|\bmaximum call stack\b|\bstack overflow\b", re.IGNORECASE)
