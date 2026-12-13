"""Policy-checked coding-delegation patch-back (WP-9109 / Task 9F).

This module is the *patch-back half* of a coding subagent: it turns the exact
pre-delegation state of the parent repository into a hash-verified baseline,
extracts the child's changes against that carried-over baseline, and feeds
them back into the parent workspace through the canonical policy + review +
atomic-apply pipeline -- never a raw ``git merge`` and never clobbering the
user's pre-existing (staged or unstaged) edits.

It is deliberately independent of :mod:`pedacito.subagent` (which wires it in
during 9G): every function here is safe to call from a worker thread, never
stages/commits/stashes on the user's repository, and always cleans up its
ephemeral staging areas while retaining a recoverable ``.diff`` proposal on
conflict or failure.

High-level flow (used by ``subagent.run_parallel_subagents`` in 9G)::

    staging = prepare_staging(root, session_id=..., name=..., dirty_policy="carry_over")
    try:
        ... child runs inside ``staging.path`` ...
        diff = extract_child_diff(staging.path, staging.base_content)
        result = patch_back(root, staging.baseline, diff, evidence_scope=..., ...)
    finally:
        cleanup_staging(staging)   # the proposal artifact survives removal
"""

from __future__ import annotations

import fnmatch
import hashlib
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import fileio
from . import worktree as _worktree

__all__ = [
    "DirtyBaseline",
    "ChildChange",
    "ChildDiff",
    "PatchConflict",
    "PatchBackResult",
    "RollbackResult",
    "StagingArea",
    "capture_dirty_baseline",
    "snapshot_base",
    "extract_child_diff",
    "isolated_staging_copy",
    "prepare_staging",
    "cleanup_staging",
    "patch_back",
    "rollback",
    "write_proposal_artifact",
]

DirtyBaseline = _worktree.DirtyBaseline
capture_dirty_baseline = _worktree.capture_dirty_baseline


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_state_path(rel: str) -> bool:
    return _worktree._is_state_path(rel)


def _norm_scope_entry(value: str) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _in_scope(path: str, scope: tuple[str, ...]) -> bool:
    """Mirror of ``subagent._in_scope``: True when ``path`` is inside the
    worker's disjoint ``evidence_scope`` (an empty scope allows everything)."""
    if not scope:
        return True
    rel = str(path or "").replace("\\", "/").lstrip("./")
    for entry in scope:
        pattern = _norm_scope_entry(entry).rstrip("/")
        if not pattern:
            return True
        if fnmatch.fnmatch(rel, pattern) or rel == pattern:
            return True
        if rel.startswith(pattern + "/"):
            return True
        if pattern.endswith("/**") and rel.startswith(pattern[:-3] + "/"):
            return True
    return False


def _to_text(data: bytes | None) -> str:
    """LF-normalised, BOM-stripped text for ``Edit`` blocks (matches the
    normalisation ``apply_edits`` records in ``Result.sha``)."""
    if not data:
        return ""
    text = data.decode("utf-8", "replace")
    if text.startswith(fileio.BOM):
        text = text[1:]
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


def _safe_id(child_id: str) -> str:
    clean = "".join(c if c.isalnum() or c in "-_." else "-"
                    for c in str(child_id or "child"))
    return clean.strip(".-") or "child"


# ---------------------------------------------------------------------------
# Staging areas
# ---------------------------------------------------------------------------

@dataclass
class StagingArea:
    """One isolated coding area for a ``general`` subagent.

    Either a real git worktree (``kind == "worktree"``) cut with
    ``dirty_policy="carry_over"``, or a temporary directory copy of the
    baseline (``kind == "staging_copy"``) for a non-Git directory or an unborn
    ``git init``. ``base_content`` is the hash-verified carried-over base
    (``rel -> exact bytes``) the child diff is computed against.
    """

    root: Path
    path: Path
    kind: str                                   # "worktree" | "staging_copy"
    branch: str
    baseline: DirtyBaseline
    base_content: dict[str, bytes]
    handle: Any = None                          # WorktreeHandle when worktree
    _temp: bool = False


def snapshot_base(staging_path: Path | str) -> dict[str, bytes]:
    """The exact carried-over base of a staging area: ``{rel: bytes}`` for every
    regular file, excluding git and Pedacito bookkeeping (``.git/`` and
    ``.pedacito/``)."""
    staging = Path(staging_path)
    out: dict[str, bytes] = {}
    for p in sorted(staging.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(staging).as_posix()
        if rel == ".git" or rel.startswith(".git/") or _is_state_path(rel):
            continue
        try:
            out[rel] = p.read_bytes()
        except OSError:
            continue
    return out


def isolated_staging_copy(
    root: Path | str,
    *,
    baseline: DirtyBaseline | None = None,
    dest_dir: Path | str | None = None,
) -> tuple[Path, dict[str, bytes]]:
    """Isolated staging copy for a non-Git directory or an unborn ``git init``.

    Copies the captured baseline's working bytes (the full tree for these
    fallback cases) into a fresh temporary directory -- never staging,
    committing or stashing anything in the user's repository. Returns
    ``(staging_path, base_content)`` where ``base_content`` is the exact
    carried-over base for hash-verified diff extraction.
    """
    baseline = baseline or capture_dirty_baseline(root)
    dest = (Path(dest_dir) if dest_dir is not None
            else Path(tempfile.mkdtemp(prefix="pedacito-staging-")))
    dest.mkdir(parents=True, exist_ok=True)
    base_content: dict[str, bytes] = {}
    for rel, data in sorted(baseline.working_bytes.items()):
        if data is None:                   # absent (deleted/renamed-away): nothing to copy
            continue
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        base_content[rel] = data
    return dest, base_content


def prepare_staging(
    root: Path | str,
    *,
    session_id: str,
    name: str,
    dirty_policy: str = "carry_over",
    base: str = "HEAD",
    ephemeral: bool = True,
) -> StagingArea:
    """Create an isolated staging area for one coding subagent.

    With a Git repo and a commit, this cuts a ``carry_over`` worktree (the
    user's staged + unstaged edits, renames, deletions and permitted untracked
    files become its starting base). Without Git or with an unborn HEAD it
    falls back to an isolated temp-directory copy of the baseline. Returns a
    :class:`StagingArea` whose ``base_content`` is the hash-verified base.
    """
    baseline = capture_dirty_baseline(root)
    if baseline.is_git and baseline.has_head:
        handle = _worktree.create_session_worktree(
            baseline.root, name, session_id=session_id, base=base,
            dirty_policy=dirty_policy, ephemeral=ephemeral)
        base_content = snapshot_base(handle.path)
        return StagingArea(baseline.root, handle.path, "worktree",
                           handle.branch, baseline, base_content, handle=handle)
    path, base_content = isolated_staging_copy(baseline.root, baseline=baseline)
    return StagingArea(baseline.root, path, "staging_copy", "", baseline,
                       base_content, handle=None, _temp=True)


def cleanup_staging(staging: StagingArea) -> None:
    """Remove a staging area (idempotent). The recoverable ``.diff`` proposal
    artifact is written by :func:`patch_back` (or :func:`write_proposal_artifact`)
    BEFORE this runs, so removal never loses the child's work."""
    if staging is None:
        return
    if staging.kind == "worktree" and staging.handle is not None:
        try:
            _worktree.remove_session_worktree(staging.handle, force=True)
        except Exception:
            pass
    if staging._temp and staging.path.exists():
        shutil.rmtree(staging.path, ignore_errors=True)


# ---------------------------------------------------------------------------
# Child diff extraction
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ChildChange:
    """One file the child changed relative to the carried-over base."""

    rel: str
    kind: str                    # "modified" | "added" | "deleted"
    before_sha: str              # SHA-256 of the base bytes ("" when added)
    after_sha: str               # SHA-256 of the child bytes ("" when deleted)
    after_bytes: bytes | None    # the child's new content (None when deleted)
    before_bytes: bytes | None   # the base content (None when added)


@dataclass(frozen=True)
class ChildDiff:
    """The child's changes, computed ONLY against the carried-over base."""

    changes: tuple[ChildChange, ...]

    def touched(self) -> tuple[str, ...]:
        return tuple(c.rel for c in self.changes)

    def __bool__(self) -> bool:
        return bool(self.changes)


def extract_child_diff(
    staging_path: Path | str,
    base_content: dict[str, bytes],
) -> ChildDiff:
    """Extract the child's changes against the carried-over base.

    Walks the staging area and compares each file's exact bytes (SHA-256)
    against ``base_content``, so the child's own edits are separated from the
    user's carried-over edits, renames and deletions. Returns a
    :class:`ChildDiff` with exact before/after bytes per change."""
    staging = Path(staging_path)
    current = snapshot_base(staging)
    base_hashes = {rel: _sha256(data) for rel, data in base_content.items()}
    current_hashes = {rel: _sha256(data) for rel, data in current.items()}

    changes: list[ChildChange] = []
    for rel in sorted(set(base_hashes) | set(current_hashes)):
        before = base_hashes.get(rel)
        after = current_hashes.get(rel)
        if before == after:
            continue
        before_bytes = base_content.get(rel)
        after_bytes = current.get(rel)
        if before is None:
            kind = "added"
        elif after is None:
            kind = "deleted"
        else:
            kind = "modified"
        changes.append(ChildChange(rel, kind, before or "", after or "",
                                   after_bytes, before_bytes))
    return ChildDiff(tuple(changes))


# ---------------------------------------------------------------------------
# Proposal artifacts (W081: retain both proposals)
# ---------------------------------------------------------------------------

def _artifact_dir(root: Path, artifact_dir: Path | str | None) -> Path:
    if artifact_dir is not None:
        d = Path(artifact_dir)
    else:
        d = Path(root) / ".pedacito" / "recovery"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _patch_text(rel: str, before_bytes: bytes | None,
                after_bytes: bytes | None) -> str:
    import difflib

    a = _to_text(before_bytes)
    b = _to_text(after_bytes)
    a_lines = a.splitlines(keepends=True) if a else []
    b_lines = b.splitlines(keepends=True) if b else []
    body = "".join(difflib.unified_diff(
        a_lines, b_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}",
        lineterm="\n"))
    if body:
        return body
    # A byte-level change that normalises to identical text (e.g. an EOL-only
    # change): still record the file so nothing is silently dropped.
    return (f"# {rel}: no textual diff (byte-level change)\n"
            f"# before_sha={_sha256(before_bytes or b'')}\n"
            f"# after_sha={_sha256(after_bytes or b'')}\n")


def write_proposal_artifact(
    root: Path | str,
    child_diff: ChildDiff,
    *,
    child_id: str = "",
    artifact_dir: Path | str | None = None,
) -> Path:
    """Persist the child's full proposal as a recoverable ``.diff`` artifact.

    A branch alone does not retain uncommitted changes (W081), so every
    proposal -- accepted or conflicting -- is written here before the ephemeral
    worktree is removed. Returns the artifact path."""
    root = Path(root)
    ad = _artifact_dir(root, artifact_dir)
    parts = [f"# pedacito subagent proposal: {_safe_id(child_id)}\n"]
    for c in child_diff.changes:
        parts.append(_patch_text(c.rel, c.before_bytes, c.after_bytes))
    content = "\n".join(parts)
    path = ad / f"{_safe_id(child_id)}.diff"
    fileio.write_bytes(path, content.encode("utf-8"))
    return path


# ---------------------------------------------------------------------------
# Policy-checked patch-back
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PatchConflict:
    """One structured conflict raised before integration (never a clobber)."""

    kind: str                    # scope_violation | sensitive_path | hash_drift
    rel: str
    detail: str
    recoverable_patch_path: str = ""


@dataclass(frozen=True)
class PatchBackResult:
    """Outcome of feeding a child's changes back into the parent workspace."""

    ok: bool
    action: str                  # "applied" | "review" | "conflict" | "declined"
    applied: tuple[str, ...]     # paths actually written (auto-apply)
    conflicts: tuple[PatchConflict, ...]
    review_id: str = ""
    artifact_dir: str = ""
    proposal_path: str = ""
    detail: str = ""


def _parent_content_hash(root: Path, rel: str) -> str:
    """SHA-256 of the parent's current working-tree bytes for ``rel`` ("" when
    absent), the same digest form ``ChildChange.before_sha`` uses."""
    p = root / rel
    try:
        if p.is_file() and not p.is_symlink():
            return _sha256(p.read_bytes())
    except OSError:
        pass
    return ""


def _to_edits(changes: list[ChildChange]) -> list[Any]:
    from .edits import Edit

    edits: list[Any] = []
    for c in changes:
        if c.kind == "deleted":
            edits.append(Edit(c.rel, "", "", delete=True))
        else:
            after = _to_text(c.after_bytes)
            edits.append(Edit(c.rel, "", after, exact=True))
    return edits


def _policy_denial(policy: Any, capability: str, rel: str) -> str:
    """The denial reason from a policy engine, or "" when allowed/unavailable."""
    if policy is None or not hasattr(policy, "evaluate"):
        return ""
    try:
        decision = policy.evaluate(capability=capability, target=rel)
    except TypeError:
        try:
            from .policy import PolicyRequest
            decision = policy.evaluate(PolicyRequest(capability, rel))
        except Exception:
            return ""
    except Exception:
        return ""
    verdict = getattr(decision, "decision", None)
    if verdict is None and isinstance(decision, dict):
        verdict = decision.get("decision")
    if verdict == "deny":
        return str(getattr(decision, "reason", "") or getattr(decision, "matched_rule", ""))
    return ""


def patch_back(
    root: Path | str,
    baseline: DirtyBaseline,
    child_diff: ChildDiff,
    *,
    evidence_scope: tuple[str, ...] = (),
    policy: Any = None,
    cfg: Any = None,
    review: bool = False,
    child_id: str = "",
    artifact_dir: Path | str | None = None,
) -> PatchBackResult:
    """Feed a child's changes back into the parent workspace, policy-checked.

    Every touched path is validated through the ``evidence_scope`` partition,
    the (narrowed) ``policy`` engine -- 9G passes ``subagent._ScopedPolicyEngine``
    here so scope is enforced at the policy layer too -- and
    ``security.is_sensitive_path`` BEFORE the parent workspace is touched; the parent's current SHA-256 is re-checked
    against the captured baseline (so a concurrent edit, or a second worker
    editing the same file -- W081 -- surfaces a structured ``hash_drift``
    conflict instead of clobbering). Accepted changes go through the parent's
    canonical ``apply_edits_atomic`` (auto-apply, with a pre-run checkpoint) or
    review staging (``review=True``). Nothing is ever staged/committed/stashed
    on the user's repository.
    """
    from . import security

    root = Path(root).expanduser().resolve()
    changes = list(child_diff.changes)
    conflicts: list[PatchConflict] = []
    blocked: set[str] = set()

    # -- 1. validate every path BEFORE touching the parent workspace ---------
    for c in changes:
        rel = c.rel
        if evidence_scope and not _in_scope(rel, evidence_scope):
            conflicts.append(PatchConflict(
                "scope_violation", rel,
                f"path {rel!r} is outside this worker's evidence scope"))
            blocked.add(rel)
            continue
        if security.is_sensitive_path(rel):
            conflicts.append(PatchConflict(
                "sensitive_path", rel,
                f"path {rel!r} is a secret/credential file; refusing to write"))
            blocked.add(rel)
            continue
        capability = "delete" if c.kind == "deleted" else "write"
        why = _policy_denial(policy, capability, rel)
        if why:
            conflicts.append(PatchConflict(
                "scope_violation", rel, f"denied by policy: {why}"))
            blocked.add(rel)

    # -- 2. re-check parent hashes against the captured baseline ------------
    for c in changes:
        if c.rel in blocked:
            continue
        cur = _parent_content_hash(root, c.rel)
        if cur != c.before_sha:
            conflicts.append(PatchConflict(
                "hash_drift", c.rel,
                f"parent file changed since the baseline was captured "
                f"(expected {c.before_sha[:12]}..., found {cur[:12] or 'absent'}...) "
                f"; not clobbering"))
            blocked.add(c.rel)

    # -- 3. persist the proposal BEFORE any cleanup (retain both proposals) --
    ad = _artifact_dir(root, artifact_dir)
    proposal = write_proposal_artifact(root, child_diff, child_id=child_id,
                                       artifact_dir=ad)

    if conflicts:
        detail = "; ".join(f"{c.rel}: {c.detail}" for c in conflicts)
        return PatchBackResult(False, "conflict", (), tuple(conflicts),
                               artifact_dir=str(ad), proposal_path=str(proposal),
                               detail=detail)

    # -- 4. apply through the canonical pipeline ----------------------------
    edits = _to_edits(changes)
    if review:
        from . import review as review_mod
        from .edits import apply_edits
        dry = apply_edits(root, edits, dry_run=True, cfg=cfg)
        diffs = review_mod.diffs_from_results(dry, root=root)
        review_id = _stage_review(root, diffs, cfg=cfg, child_id=child_id)
        return PatchBackResult(True, "review", (), (),
                               review_id=review_id, artifact_dir=str(ad),
                               proposal_path=str(proposal),
                               detail="changes staged for review")
    else:
        from . import checkpoints
        from .edits import apply_edits_atomic
        expected = {c.rel: c.before_sha for c in changes
                    if c.kind in ("modified", "deleted")}
        try:
            checkpoints.create_checkpoint(
                root, f"before subagent patch-back {_safe_id(child_id)}",
                mode="task")
        except Exception:
            pass                          # the WAL + backup still protect apply
        # Backups go under .pedacito/backups/ (excluded from the user's tree),
        # never a `.bak` file beside the source.
        backup_dir = root / ".pedacito" / "backups"
        results = apply_edits_atomic(root, edits, backup=True, cfg=cfg,
                                     backup_dir=backup_dir,
                                     expected_sha256=expected)
        failures = [r for r in results if not r.ok]
        if failures:
            msg = "; ".join(r.message for r in failures if r.message)
            applied = tuple(c.rel for c in changes
                            if c.rel not in {r.file for r in failures})
            return PatchBackResult(False, "conflict", applied, (),
                                   artifact_dir=str(ad),
                                   proposal_path=str(proposal),
                                   detail=f"apply refused: {msg}")
        return PatchBackResult(True, "applied", tuple(c.rel for c in changes),
                               (), artifact_dir=str(ad),
                               proposal_path=str(proposal),
                               detail="applied atomically")


def _stage_review(root: Path, diffs: list, *, cfg: Any,
                  child_id: str) -> str:
    """Stage ``diffs`` into the bound session's review queue (best-effort).

    With no session queue (a headless test), returns "" and leaves the diffs in
    the caller's hands; 9G wires the GUI/TUI review surface."""
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
        queue = getattr(sess, "review_queue", None) if sess is not None else None
        if queue is not None and hasattr(queue, "stage"):
            staged = queue.stage(
                task=f"subagent patch-back {_safe_id(child_id)}", diffs=diffs,
                writer=_apply_review_writer(root))
            return str(staged.review_id)
    except Exception:
        pass
    return ""


def _apply_review_writer(root: Path):
    """The writer a review acceptance uses to apply staged FileDiffs."""
    from .edits import Edit, apply_edits_atomic

    def writer(diffs):
        edits: list[Any] = []
        for fd in diffs:
            if getattr(fd, "removed_source", False):
                continue
            rel = getattr(fd, "rel", "")
            after = getattr(fd, "after_text", "") or ""
            if getattr(fd, "deleted", False):
                edits.append(Edit(rel, "", "", delete=True))
            else:
                edits.append(Edit(rel, "", after, exact=True))
        apply_edits_atomic(root, edits, backup=True,
                           backup_dir=root / ".pedacito" / "backups")

    return writer


# ---------------------------------------------------------------------------
# Byte-accurate rollback (Undo)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RollbackResult:
    ok: bool
    restored: tuple[str, ...]
    detail: str


def rollback(root: Path | str, child_diff: ChildDiff) -> RollbackResult:
    """Undo a patch-back byte-for-byte.

    Restores each touched path's working-tree bytes to the exact pre-delegation
    value carried in ``ChildChange.before_bytes`` (removing files the child
    created). The git index is never touched by :func:`patch_back`
    (``apply_edits_atomic`` writes files, never stages), so the user's staged
    state is preserved untouched -- Undo therefore reproduces the starting
    staged AND working states exactly.
    """
    root = Path(root).expanduser().resolve()
    restored: list[str] = []
    errors: list[str] = []
    for c in child_diff.changes:
        rel = c.rel
        dest = root / rel
        try:
            if c.kind == "added":
                if dest.is_file() or dest.is_symlink():
                    dest.unlink()
                restored.append(rel)
            elif c.before_bytes is not None:
                dest.parent.mkdir(parents=True, exist_ok=True)
                fileio.write_bytes(dest, c.before_bytes)
                restored.append(rel)
            else:                            # base had no file: restore absence
                if dest.is_file() or dest.is_symlink():
                    dest.unlink()
                restored.append(rel)
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
    return RollbackResult(not errors, tuple(restored), "; ".join(errors))
