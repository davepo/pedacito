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

Slice 15B (WP-9315 P1) adds the fan-in half on top of that pipeline: a
:class:`PatchBackCoordinator` that turns many isolated worker edits into one
policy-checked integration -- bounded briefs, campaign file ownership,
read-only shared evidence, same-file and cross-file semantic conflict
detection, stall-stop that keeps accepted work and reclaims leaked leases,
independent parent verification of the combined patch, and one receipt id
tying the root (parent verification) receipt to every child receipt.
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, replace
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
    "WorkerOwnership",
    "OwnershipViolation",
    "SameFileConflict",
    "SemanticConflict",
    "ChildReceipt",
    "VerificationCheck",
    "VerificationReceipt",
    "CombinedPatchReceipt",
    "PatchBackCoordinator",
    "capture_dirty_baseline",
    "snapshot_base",
    "extract_child_diff",
    "isolated_staging_copy",
    "prepare_staging",
    "cleanup_staging",
    "patch_back",
    "rollback",
    "write_proposal_artifact",
    "clip_brief",
    "ownership_from_work_package",
    "check_ownership",
    "detect_same_file_conflicts",
    "detect_semantic_conflicts",
    "verify_parent_patch",
    "reconcile_stopped_leases",
    "CombinedSubmission",
    "CombinedCommitResult",
    "commit_combined_candidate",
    "validate_combined_candidate",
    "check_duplicate_definitions",
    "check_lost_route_handlers",
    "check_cross_file_coupling",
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


# Conservative generated-cache directory names for non-Git staging copies,
# which have no ignore metadata to consult. Keep this list limited to caches
# and build-environment directories already excluded from the non-Git baseline
# so legitimate source files/additions are never dropped.
_NON_GIT_ARTIFACT_PARTS = frozenset({
    ".git", ".pedacito", ".venv", "venv", "node_modules",
    "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache",
    ".pytype", ".pyre", ".tox", ".nox", ".hypothesis",
})


def _is_non_git_artifact(rel: str) -> bool:
    return any(part in _NON_GIT_ARTIFACT_PARTS
               for part in str(rel or "").replace("\\", "/").split("/"))


def _git_ignored_untracked(staging: Path) -> set[str] | None:
    """Untracked paths ignored by Git in ``staging``, or ``None`` when the
    staging area is not a Git-backed checkout (or Git is unavailable).

    Using ``ls-files --others --ignored --exclude-standard`` delegates all
    ignore semantics (nested ``.gitignore`` files, negations, global and
    repository-local excludes) to Git, and lists only untracked paths -- so
    tracked files are preserved even when their names match an ignore rule.
    """
    if not (staging / ".git").exists() or not shutil.which("git"):
        return None
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "ls-files", "--others",
             "--ignored", "--exclude-standard", "-z"],
            cwd=str(staging), check=False, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = os.fsdecode(proc.stdout or b"")
    return {item for item in raw.split("\0") if item}


def _matches_path_or_parent(rel: str, paths: set[str]) -> bool:
    if rel in paths:
        return True
    parts = rel.split("/")
    prefix = ""
    for part in parts[:-1]:
        prefix = f"{prefix}/{part}" if prefix else part
        if prefix in paths:
            return True
    return False


def _is_sensitive_rel(rel: str) -> bool:
    try:
        from . import security
        return security.is_sensitive_path(rel)
    except Exception:
        return False


def snapshot_base(staging_path: Path | str) -> dict[str, bytes]:
    """The exact carried-over base of a staging area: ``{rel: bytes}`` for every
    regular file, excluding git and Pedacito bookkeeping (``.git/`` and
    ``.pedacito/``) plus generated artifacts.

    In a Git-backed worktree, untracked paths ignored by Git are excluded
    while tracked files (even ignored ones) and non-ignored additions remain.
    In a non-Git staging copy, conservative cache directories are excluded.
    The same filter is applied to the baseline and post-worker snapshots so
    generated caches never appear as child changes."""
    staging = Path(staging_path)
    ignored = _git_ignored_untracked(staging)
    out: dict[str, bytes] = {}
    for p in sorted(staging.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(staging).as_posix()
        if rel == ".git" or rel.startswith(".git/") or _is_state_path(rel):
            continue
        if ignored is not None:
            if _matches_path_or_parent(rel, ignored) \
                    and not _is_sensitive_rel(rel):
                continue
        elif _is_non_git_artifact(rel):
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
        if rel == ".git" or rel.startswith(".git/") or _is_state_path(rel):
            continue
        if _is_non_git_artifact(rel):      # match the post-worker snapshot filter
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


def summarize_child_diff(child_diff: ChildDiff,
                         *, preview_limit: int = 4000) -> dict[str, Any]:
    """Structured diff preview + per-file stats for GUI/TUI review.

    Always deterministic and bounded: files are sorted by path (ChildDiff is
    already sorted), and the unified diff text is capped to ``preview_limit``
    characters so event payloads stay small.
    """
    files: list[dict[str, Any]] = []
    patches: list[str] = []
    for c in child_diff.changes:
        patch = _patch_text(c.rel, c.before_bytes, c.after_bytes)
        added = removed = 0
        for line in patch.splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                added += 1
            elif line.startswith("-") and not line.startswith("---"):
                removed += 1
        files.append({
            "path": c.rel,
            "kind": c.kind,
            "added": added,
            "removed": removed,
            "before_sha": c.before_sha,
            "after_sha": c.after_sha,
        })
        patches.append(patch.rstrip("\n"))
    body = "\n".join(p for p in patches if p).strip()
    limit = max(200, int(preview_limit or 0))
    truncated = len(body) > limit
    preview = body[:limit].rstrip()
    if truncated:
        preview += "\n...[diff preview truncated]"
    return {
        "files": files,
        "files_touched": [f["path"] for f in files],
        "diff": preview,
        "diff_preview": preview,
        "truncated": truncated,
    }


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
    diff_preview: str = ""
    diff_files: tuple[dict[str, Any], ...] = ()
    preview: dict[str, Any] | None = None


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
    preview = summarize_child_diff(child_diff)

    def _preview(conflicts_tuple=()):
        out = dict(preview)
        if conflicts_tuple:
            try:
                from .loop.types import conflict_preview_metadata
                meta = conflict_preview_metadata(
                    conflicts=conflicts_tuple,
                    diff_preview=preview.get("diff_preview", ""),
                    files=preview.get("files_touched", ()))
                out["conflict_preview"] = meta
                out.setdefault("title", meta.get("title", ""))
                out.setdefault("body", meta.get("body", ""))
            except Exception:
                pass
        return out

    def _result(ok, action, applied, conflicts_tuple, **kw):
        pv = _preview(conflicts_tuple)
        return PatchBackResult(
            ok, action, applied, conflicts_tuple,
            diff_preview=str(pv.get("diff_preview") or ""),
            diff_files=tuple(pv.get("files") or ()),
            preview=pv, **kw)

    if conflicts:
        detail = "; ".join(f"{c.rel}: {c.detail}" for c in conflicts)
        return _result(False, "conflict", (), tuple(conflicts),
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
        return _result(True, "review", (), (),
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
            return _result(False, "conflict", applied, (),
                           artifact_dir=str(ad),
                           proposal_path=str(proposal),
                           detail=f"apply refused: {msg}")
        return _result(True, "applied", tuple(c.rel for c in changes), (),
                       artifact_dir=str(ad), proposal_path=str(proposal),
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


# ---------------------------------------------------------------------------
# Slice 15B (WP-9315 P1): fan-in coordination -- bounded briefs, file
# ownership, read-only shared evidence, conflict detection, stall-stop with
# accepted work kept, parent verification and tied root/child receipts.
# ---------------------------------------------------------------------------

BRIEF_LIMIT = 4000        # the bound ``subagent.materialize_worker_brief`` uses
_BRIEF_CLIP_MARK = "\n...[brief clipped]"


def clip_brief(brief: str, limit: int = BRIEF_LIMIT) -> str:
    """Bound one worker brief (Slice 15B).

    Mirrors ``subagent.materialize_worker_brief``'s clip exactly (its 3980-char
    cut at the 4000-char bound, + a clip marker) so an oversized delegation
    brief never travels unbounded into a worker or a receipt."""
    text = str(brief or "").strip()
    if len(text) <= limit:
        return text
    keep = max(0, limit - 20)          # the same 3980 cut the bound uses
    return text[:keep].rstrip() + _BRIEF_CLIP_MARK


@dataclass(frozen=True)
class WorkerOwnership:
    """One worker's bounded delegation contract (Slice 15B fan-in).

    ``owned`` is the worker's file ownership -- a campaign work package's
    ``target_files``: the only paths its patch may write. ``read_only`` names
    shared-evidence paths the worker may consult but never write. ``brief``
    is the bounded worker brief (clipped here, mirroring
    ``subagent.materialize_worker_brief``). An empty ``owned`` means no
    ownership restriction (the scope/policy checks still apply)."""

    child_id: str
    role: str = "general"
    brief: str = ""
    owned: tuple[str, ...] = ()
    read_only: tuple[str, ...] = ()
    evidence_scope: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "brief", clip_brief(self.brief))

    def to_dict(self) -> dict[str, Any]:
        return _json_safe(asdict(self))


def ownership_from_work_package(wp: Any, *, child_id: str = "",
                                read_only: Iterable[str] = (),
                                evidence_scope: Iterable[str] = (
                                )) -> WorkerOwnership:
    """Build a :class:`WorkerOwnership` from a campaign ``WorkPackage``.

    The package's ``target_files`` become the worker's file ownership and its
    handoff brief (bounded by :class:`WorkerOwnership`) travels with the
    delegation contract -- the campaign plan's ownership declaration is what
    the fan-in enforces at patch-back time."""
    owned = tuple(str(f).strip()
                  for f in (getattr(wp, "target_files", ()) or ())
                  if str(f or "").strip())
    brief = str(getattr(wp, "handoff_brief", "") or ""
                or getattr(wp, "description", "") or ""
                or getattr(wp, "title", "") or "")
    return WorkerOwnership(
        child_id=str(child_id or getattr(wp, "wp_id", "") or ""),
        role="general",
        brief=brief,
        owned=owned,
        read_only=tuple(str(p).strip()
                        for p in (read_only or ()) if str(p or "").strip()),
        evidence_scope=tuple(str(p).strip()
                             for p in (evidence_scope or ())
                             if str(p or "").strip()),
    )


@dataclass(frozen=True)
class OwnershipViolation:
    """One refused write against a worker's ownership contract."""

    child_id: str
    rel: str
    kind: str            # "out_of_ownership" | "read_only_evidence"
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return _json_safe(asdict(self))


def check_ownership(ownership: WorkerOwnership,
                    child_diff: ChildDiff) -> tuple[OwnershipViolation, ...]:
    """Enforce one worker's file ownership against its diff (Slice 15B).

    Every touched path must sit inside ``ownership.owned`` (when the ownership
    declares any) and must never be a ``read_only`` shared-evidence path --
    shared evidence is consulted, never written. Read-only wins over
    ownership: a path both owned and shared is still refused for writing."""
    violations: list[OwnershipViolation] = []
    for c in child_diff.changes:
        rel = str(c.rel or "")
        if not rel:
            continue
        if ownership.read_only and _in_scope(rel, ownership.read_only):
            violations.append(OwnershipViolation(
                ownership.child_id, rel, "read_only_evidence",
                f"path {rel!r} is read-only shared evidence; the worker may "
                "read it but never write it"))
            continue
        if ownership.owned and not _in_scope(rel, ownership.owned):
            violations.append(OwnershipViolation(
                ownership.child_id, rel, "out_of_ownership",
                f"path {rel!r} is outside this worker's file ownership "
                f"({', '.join(ownership.owned)})"))
    return tuple(violations)


@dataclass(frozen=True)
class SameFileConflict:
    """One file touched by more than one worker (Slice 15B fan-in)."""

    rel: str
    children: tuple[str, ...]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return _json_safe(asdict(self))


@dataclass(frozen=True)
class SemanticConflict:
    """Cross-file semantic coupling between two workers (Slice 15B).

    ``rel_a`` ``imports``/``calls``-relationship ``rel_b``: the two files are
    edited by different workers yet share an import/call edge, so their
    changes can break each other even though no file is touched twice."""

    child_a: str
    rel_a: str
    child_b: str
    rel_b: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return _json_safe(asdict(self))


def _as_submissions(submissions: Any) -> list[tuple[str, ChildDiff]]:
    """Normalise a mapping or (child_id, diff) sequence to a sorted list."""
    if isinstance(submissions, Mapping):
        items = sorted(submissions.items())
    else:
        items = [(str(cid), diff) for cid, diff in (submissions or ())]
    return [(str(cid),
             diff if isinstance(diff, ChildDiff) else ChildDiff(tuple(diff or ())))
            for cid, diff in items]


def detect_same_file_conflicts(submissions: Any
                               ) -> tuple[SameFileConflict, ...]:
    """Files touched by more than one worker (Slice 15B fan-in).

    Submission order decides the first (owning) worker; every later worker
    touching the same file must serialize behind it -- patch-back's hash
    re-check refuses a clobber (W081)."""
    owners: dict[str, list[str]] = {}
    for cid, diff in _as_submissions(submissions):
        for rel in diff.touched():
            owners.setdefault(str(rel), []).append(cid)
    return tuple(
        SameFileConflict(
            rel, tuple(cids),
            f"{rel} is touched by workers {', '.join(cids)}; the first "
            "submission owns it and the rest must serialize behind it")
        for rel, cids in sorted(owners.items()) if len(cids) > 1)


def _coupled_edges(index: Any, files_x: set[str],
                   files_y: set[str]) -> list[tuple[str, str, str]]:
    """(src, tgt, relation) edges with ``src`` importing/calling ``tgt``, both
    endpoints inside the given resolved file sets. Uses the bounded,
    never-raising campaign index helpers."""
    from . import campaign as _campaign
    edges: list[tuple[str, str, str]] = []
    for f in sorted(files_x):
        importers = set(_campaign._importers(index, f)) & files_y
        callers = set(_campaign._callers_files(index, f)) & files_y
        for g in sorted(importers):
            edges.append((g, f, "imports"))
        for g in sorted(callers - importers):
            edges.append((g, f, "calls"))
    return edges


def detect_semantic_conflicts(submissions: Any, *,
                              index: Any = None
                              ) -> tuple[SemanticConflict, ...]:
    """Cross-file semantic coupling between workers (Slice 15B fan-in).

    Reuses the campaign mutex check (``campaign.compute_mutex_locks``) with
    the project index: two workers whose touched files share an import/call
    edge are semantically coupled even though they edit different files.
    Coupling is RECORDED, never refused on its own -- healthy work routinely
    couples files, so the parent's verification of the combined patch (not
    this detection) is what catches a genuinely broken combination.
    ``index=None`` -> no edges, empty result."""
    if index is None:
        return ()
    from . import campaign as _campaign
    items = _as_submissions(submissions)
    if len(items) < 2:
        return ()
    wps = [_campaign.WorkPackage(cid, target_files=list(diff.touched()))
           for cid, diff in items]
    try:
        locks, _groups = _campaign.compute_mutex_locks(wps, index)
    except Exception:
        return ()
    raw_touched = {cid: {f for f in diff.touched()} for cid, diff in items}
    resolved_touched: dict[str, set[str]] = {}
    resolved_to_raw: dict[tuple[str, str], str] = {}
    for cid, diff in items:
        resolved = set()
        for f in diff.touched():
            rf = _campaign._resolve_target(index, f)
            if rf:
                resolved.add(rf)
                resolved_to_raw[(cid, rf)] = f
        resolved_touched[cid] = resolved
    conflicts: list[SemanticConflict] = []
    inverse = {"imports": "is imported by", "calls": "is called from"}
    for _name, group in sorted(locks.items()):
        if len(group) < 2:
            continue
        for i, ca in enumerate(group):
            for cb in group[i + 1:]:
                ta = resolved_touched.get(ca, set())
                tb = resolved_touched.get(cb, set())
                if ta & tb:
                    continue   # same-file: handled by the same-file check
                                  # and patch-back's hash re-check, not here
                edges = (_coupled_edges(index, ta, tb)
                         + _coupled_edges(index, tb, ta))
                emitted: set[tuple[str, str]] = set()
                for src, tgt, relation in edges:
                    if src in ta and tgt in tb:
                        rel_a, rel_b, text = src, tgt, relation
                    elif src in tb and tgt in ta:
                        rel_a, rel_b = tgt, src
                        text = inverse.get(relation, relation)
                    else:
                        continue
                    key = (rel_a, rel_b)
                    if key in emitted:
                        continue
                    emitted.add(key)
                    raw_a = resolved_to_raw.get((ca, rel_a), rel_a)
                    raw_b = resolved_to_raw.get((cb, rel_b), rel_b)
                    conflicts.append(SemanticConflict(
                        ca, raw_a, cb, raw_b,
                        f"{raw_a} {text} {raw_b} (workers {ca} and {cb} are "
                        "semantically coupled across files)"))
                if not emitted and ta and tb:
                    # Coupled without a resolvable import/call edge (e.g. a
                    # shared GUI/frontend surface): still a mutex pair.
                    a_raw = ", ".join(sorted(raw_touched.get(ca, ())))
                    b_raw = ", ".join(sorted(raw_touched.get(cb, ())))
                    conflicts.append(SemanticConflict(
                        ca, a_raw, cb, b_raw,
                        f"workers {ca} and {cb} are serialized by the "
                        "campaign mutex check (shared impact surface)"))
    return tuple(conflicts)


# ---------------------------------------------------------------------------
# Slice 15B: independent parent verification + tied receipts
# ---------------------------------------------------------------------------

def _json_safe(value: Any) -> Any:
    """JSON-safe plain form of a (possibly dataclass) value: dataclasses to
    dicts, tuples to lists, keys to strings."""
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _dataclass_dict(value: Any) -> dict[str, Any]:
    return _json_safe(asdict(value)) if hasattr(value, "__dataclass_fields__") \
        else _json_safe(value)


@dataclass(frozen=True)
class VerificationCheck:
    """One independent check of the combined patch in the parent tree."""

    name: str            # "hash" | "syntax" | "test_command" | custom
    ok: bool
    rel: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _json_safe(asdict(self))


@dataclass(frozen=True)
class VerificationReceipt:
    """The parent's independent verification of the combined patch (root
    side). ``receipt_id`` digests the whole verification; ``combined_receipt_id``
    is stamped at finalize to tie it to the child receipts."""

    ok: bool
    receipt_id: str = ""
    checked: tuple[str, ...] = ()
    checks: tuple[VerificationCheck, ...] = ()
    detail: str = ""
    combined_receipt_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _json_safe(asdict(self))


def _coerce_check(item: Any) -> VerificationCheck:
    if isinstance(item, VerificationCheck):
        return item
    if isinstance(item, Mapping):
        return VerificationCheck(
            str(item.get("name") or "check"),
            bool(item.get("ok", False)),
            str(item.get("rel") or ""),
            str(item.get("detail") or ""))
    return VerificationCheck("check", bool(item), "", "")


def _run_command(root: Path, command: str, timeout_s: float) -> dict[str, Any]:
    """Run one argv command (shell=False) in ``root``; never raises."""
    argv = shlex.split(str(command or ""))
    if not argv:
        return {"ok": False, "command": str(command or ""),
                "error": "empty command"}
    try:
        proc = subprocess.run(
            argv, cwd=str(root), shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout_s,
            stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "command": str(command),
                "error": f"{type(exc).__name__}: {exc}"}
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return {"ok": proc.returncode == 0, "command": str(command),
            "output": out[:4000], "returncode": proc.returncode}


def verify_parent_patch(
    root: Path | str,
    files: Iterable[str],
    *,
    expected_hashes: Mapping[str, str] | None = None,
    test_command: str = "",
    checker: Callable[[Path, tuple[str, ...]], Any] | None = None,
    timeout_s: float = 600.0,
) -> VerificationReceipt:
    """Independently verify the combined patch in the parent tree (Slice 15B).

    Per file: the parent's working bytes must hash-match the child's
    ``after_sha`` (an accepted patch is really in the tree -- a later clobber
    fails here), and ``.py`` files get an independent ``compile()`` syntax
    check. Then the optional ``test_command`` runs in the parent root
    (shell=False, bounded output) and an injected ``checker(root, files)``
    adds project-specific checks. Never raises; the receipt's ``receipt_id``
    digests the whole verification."""
    root = Path(root).expanduser().resolve()
    rels = sorted({_norm_scope_entry(f)
                   for f in (files or ()) if str(f or "").strip()})
    expected = {_norm_scope_entry(k): str(v or "")
                for k, v in (expected_hashes or {}).items()}
    checks: list[VerificationCheck] = []
    for rel in rels:
        if rel in expected:
            got = _parent_content_hash(root, rel)
            want = expected[rel]
            checks.append(VerificationCheck(
                "hash", got == want, rel,
                "" if got == want else
                f"parent bytes hash {got[:12] or 'absent'}... does not match "
                f"the child's after_sha {want[:12] or 'absent'}..."))
        if rel.endswith(".py"):
            p = root / rel
            try:
                if p.is_file() and not p.is_symlink():
                    source = p.read_bytes().decode("utf-8", "replace")
                    compile(source, rel, "exec")
                    checks.append(VerificationCheck("syntax", True, rel))
                elif not p.exists():
                    pass            # a verified deletion: nothing to compile
                else:
                    checks.append(VerificationCheck(
                        "syntax", False, rel, "not a regular file"))
            except (OSError, SyntaxError, ValueError) as exc:
                checks.append(VerificationCheck(
                    "syntax", False, rel, f"{type(exc).__name__}: {exc}"))
    command = str(test_command or "").strip()
    if command:
        result = _run_command(root, command, timeout_s)
        detail = str(result.get("error") or result.get("output") or "")
        checks.append(VerificationCheck(
            "test_command", bool(result.get("ok")), "",
            f"{command}: {detail[:400]}" if detail else command))
    if checker is not None:
        try:
            extra = checker(root, tuple(rels)) or ()
            for item in extra:
                checks.append(_coerce_check(item))
        except Exception as exc:
            checks.append(VerificationCheck(
                "checker", False, "", f"{type(exc).__name__}: {exc}"))
    ok = all(c.ok for c in checks)
    payload = {"ok": ok, "checked": rels,
               "checks": [_dataclass_dict(c) for c in checks]}
    receipt_id = _sha256(json.dumps(payload, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8"))
    failures = [c for c in checks if not c.ok]
    detail = "; ".join(f"{c.name}:{c.rel}:{c.detail}" for c in failures) \
        if failures else ""
    return VerificationReceipt(ok, receipt_id, tuple(rels), tuple(checks),
                               detail)


def reconcile_stopped_leases(mgr: Any, session_ids: Iterable[str]
                             ) -> dict[str, Any]:
    """Release the model leases held by stopped/finished worker sessions
    (Slice 15B stall-stop) and report what was found.

    A worker that stalled or died can leave its device lease held: the lease
    is a LEAK until reconciled. Returns ``{"released": int, "leaked": [...],
    "residual": [...], "errors": [...]}`` -- ``leaked`` lists the leases found
    before release, ``residual`` any that survived. Never raises."""
    report: dict[str, Any] = {"released": 0, "leaked": [], "residual": [],
                              "errors": []}
    if mgr is None:
        return report
    snapshot = getattr(mgr, "snapshot", None)
    release = getattr(mgr, "release_session", None)

    def _held(sid: str) -> list[dict[str, Any]]:
        try:
            snap = snapshot() if callable(snapshot) else {}
            return [l for l in ((snap or {}).get("active_leases") or [])
                    if str(l.get("session_id")) == sid]
        except Exception:
            return []

    for sid in sorted({str(s).strip() for s in (session_ids or ())
                       if str(s or "").strip()}):
        held = _held(sid)
        if held:
            report["leaked"].extend([{
                "session_id": sid,
                "lease_id": str(l.get("lease_id", "")),
                "model_id": str(l.get("model_id", "")),
                "server_url": str(l.get("server_url", "")),
            } for l in held])
        try:
            report["released"] += int(release(sid)) if callable(release) else 0
        except Exception as exc:
            report["errors"].append(f"{sid}: {type(exc).__name__}: {exc}")
        if _held(sid):
            report["residual"].append(sid)
    return report


@dataclass(frozen=True)
class ChildReceipt:
    """One worker's patch-back receipt (child side, Slice 15B).

    ``action`` is ``applied`` | ``review`` | ``conflict`` | ``declined`` |
    ``stale`` | ``no-op``. ``receipt_id`` is stamped with the combined
    receipt id at finalize, tying the child receipt to the parent's
    verification receipt."""

    child_id: str
    action: str
    ok: bool
    files_touched: tuple[str, ...] = ()
    proposal_path: str = ""
    worktree_branch: str = ""
    attempt_id: int = 1
    stopped: bool = False
    lease_released: bool = False
    ownership_violations: tuple[OwnershipViolation, ...] = ()
    semantic_conflicts: tuple[SemanticConflict, ...] = ()
    conflicts: tuple[PatchConflict, ...] = ()
    detail: str = ""
    receipt_id: str = ""
    diff_preview: str = ""
    diff_files: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return _json_safe(asdict(self))


@dataclass(frozen=True)
class CombinedPatchReceipt:
    """The fan-in receipt (Slice 15B): the parent's verification of the
    combined patch tied to every child receipt under one ``receipt_id``.

    ``ok`` means the combined patch verified in the parent AND every child
    receipt is ok -- a conflict, a declined late result or a failed
    verification makes it False while the accepted work stays in the tree."""

    ok: bool
    receipt_id: str
    root_receipt: VerificationReceipt
    child_receipts: tuple[ChildReceipt, ...] = ()
    stopped: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    persisted_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _json_safe(asdict(self))


class PatchBackCoordinator:
    """Slice 15B fan-in: bounded briefs, file ownership, read-only shared
    evidence, isolated edits, conflict detection, stall-stop with accepted
    work kept, parent verification and tied root/child receipts.

    Workers run in their own isolated staging areas (:func:`prepare_staging`);
    the coordinator never touches a worker's staging -- it only feeds each
    worker's extracted diff into the parent, one submission at a time, through
    the policy-checked :func:`patch_back`. Stopping a stalled worker never
    rolls accepted work back; late results after a stop are declined (W084);
    the combined patch is verified in the parent and the root and child
    receipts are tied under one receipt id."""

    def __init__(
        self,
        root: Path | str,
        *,
        baseline: Any = None,
        index: Any = None,
        cfg: Any = None,
        policy: Any = None,
        review: bool = False,
        lease_manager: Any = None,
        receipt_dir: Path | str | None = None,
        test_command: str = "",
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.baseline = baseline if baseline is not None \
            else capture_dirty_baseline(self.root)
        self.index = index
        self.cfg = cfg
        self.policy = policy
        self.review = bool(review)
        self.lease_manager = lease_manager
        if receipt_dir is not None:
            self.receipt_dir = Path(receipt_dir)
        else:
            from . import instance_paths
            self.receipt_dir = (instance_paths.project_state_dir(self.root)
                                / "receipts")
        self.test_command = str(test_command or "")
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._ownership: dict[str, WorkerOwnership] = {}
        self._attempts: dict[str, int] = {}
        self._stopped: set[str] = set()
        self._receipts: dict[str, ChildReceipt] = {}
        self._sessions: dict[str, str] = {}
        self._integrated: dict[str, ChildDiff] = {}
        self._applied_expected: dict[str, str] = {}   # rel -> after_sha
        self._order: list[str] = []
        self._finalized: CombinedPatchReceipt | None = None

    # ------------------------------------------------------------- registry
    def _note(self, child_id: str) -> None:
        if child_id not in self._order:
            self._order.append(child_id)

    def register(self, ownership: WorkerOwnership) -> WorkerOwnership:
        """Register one worker's bounded delegation contract (idempotent
        replace). The brief is bounded by :class:`WorkerOwnership` itself."""
        child_id = str(ownership.child_id or "")
        with self._lock:
            self._note(child_id)
            self._ownership[child_id] = ownership
        return ownership

    def ownership(self, child_id: str) -> WorkerOwnership | None:
        with self._lock:
            return self._ownership.get(str(child_id))

    def is_stopped(self, child_id: str) -> bool:
        with self._lock:
            return str(child_id) in self._stopped

    def stopped_children(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._stopped))

    def _record(self, receipt: ChildReceipt) -> None:
        with self._lock:
            self._receipts[receipt.child_id] = receipt

    def receipt(self, child_id: str) -> ChildReceipt | None:
        with self._lock:
            return self._receipts.get(str(child_id))

    def receipts(self) -> tuple[ChildReceipt, ...]:
        """Every child receipt in registration/submission order."""
        with self._lock:
            return tuple(self._receipts[cid] for cid in self._order
                         if cid in self._receipts)

    # ---------------------------------------------------------- stall-stop
    def stop(self, child_id: str, *, session_id: str = "") -> ChildReceipt:
        """Stop a stalled worker (Slice 15B requirement 2).

        Marks the worker stopped and bumps its attempt id so a late result is
        stale (W084), releases any model lease its session still holds (a
        stopped worker must never leak its lease), and KEEPS every
        already-accepted patch -- stopping never rolls accepted work back."""
        child_id = str(child_id or "")
        if session_id:
            with self._lock:
                self._sessions[child_id] = str(session_id)
        with self._lock:
            self._note(child_id)
            self._stopped.add(child_id)
            self._attempts[child_id] = self._attempts.get(child_id, 1) + 1
            attempt = self._attempts[child_id]
        lease_released = False
        if self.lease_manager is not None and session_id:
            try:
                lease_released = bool(
                    self.lease_manager.release_session(session_id))
            except Exception:
                lease_released = False
        receipt = ChildReceipt(
            child_id, "declined", False, (), stopped=True,
            lease_released=lease_released, attempt_id=attempt,
            detail="worker stopped before completion; late results are "
                   "declined and accepted work is kept")
        self._record(receipt)
        return receipt

    def retry(self, child_id: str) -> int:
        """Supersede a worker's current attempt (a retry): bump its attempt id
        so a late earlier result is stale (W084). Returns the new attempt id."""
        child_id = str(child_id or "")
        with self._lock:
            self._note(child_id)
            self._attempts[child_id] = self._attempts.get(child_id, 1) + 1
            return self._attempts[child_id]

    def reconcile_leases(self, session_ids: Iterable[str] | None = None
                         ) -> dict[str, Any]:
        """Release model leases held by stopped/finished workers (Slice 15B).

        With no ``session_ids``, every session the coordinator knows about is
        reconciled. A stopped worker whose lease was never released is a
        LEAK; this reclaims it and reports what was found."""
        with self._lock:
            sessions = dict(self._sessions)
        if session_ids is None:
            ids = set(sessions.values())
        else:
            ids = {str(s) for s in (session_ids or ()) if str(s or "").strip()}
        return reconcile_stopped_leases(self.lease_manager, ids)

    # ------------------------------------------------------------ submit
    def submit(self, child_id: str, child_diff: ChildDiff, *,
               attempt_id: int = 1, session_id: str = "",
               worktree_branch: str = "") -> ChildReceipt:
        """Integrate one worker's patch into the parent (Slice 15B fan-in).

        Gate order -- nothing touches the parent before every gate passes:
        1. the stop gate: a stopped worker's late result is never integrated
           and a stale attempt (W084) is declined;
        2. ownership: every touched path is inside the worker's file ownership
           and never read-only shared evidence;
        3. patch-back: scope/policy/sensitive/hash-verified integration -- a
           same-file conflict with an already-integrated sibling surfaces as
           ``hash_drift``, never a clobber (W081);
        4. semantic coupling with siblings is detected (campaign mutex check)
           and RECORDED on the receipt -- healthy work routinely couples
           files, so coupling alone never refuses; the parent's verification
           of the combined patch catches a genuinely broken combination.

        Every submission keeps its recoverable ``.diff`` proposal."""
        child_id = str(child_id or "")
        diff = child_diff if isinstance(child_diff, ChildDiff) \
            else ChildDiff(tuple(child_diff or ()))
        attempt = int(attempt_id or 1)
        if session_id:
            with self._lock:
                self._sessions[child_id] = str(session_id)
        with self._lock:
            self._note(child_id)
            stopped = child_id in self._stopped
            current = self._attempts.get(child_id, 1)
            self._attempts[child_id] = max(current, attempt)

        # -- 1. stop gate: a stopped worker's late result is never integrated
        if stopped:
            proposal = write_proposal_artifact(self.root, diff,
                                               child_id=child_id)
            receipt = ChildReceipt(
                child_id, "declined", False, (),
                proposal_path=str(proposal), worktree_branch=worktree_branch,
                attempt_id=attempt, stopped=True,
                detail="worker stopped before completion; the late result is "
                       "not integrated (W084) and accepted work is kept")
            self._record(receipt)
            return receipt
        if attempt < current:
            proposal = write_proposal_artifact(self.root, diff,
                                               child_id=child_id)
            receipt = ChildReceipt(
                child_id, "stale", False, (),
                proposal_path=str(proposal), worktree_branch=worktree_branch,
                attempt_id=attempt,
                detail=f"attempt {attempt} is stale (current attempt "
                       f"{current}); the late result is not integrated (W084)")
            self._record(receipt)
            return receipt

        # -- 2. ownership gate (bounded briefs travel with the contract)
        ownership = self._ownership.get(child_id)
        if ownership is not None:
            violations = check_ownership(ownership, diff)
            if violations:
                proposal = write_proposal_artifact(self.root, diff,
                                                   child_id=child_id)
                detail = "; ".join(f"{v.rel}: {v.detail}"
                                   for v in violations)
                _pv = summarize_child_diff(diff)
                receipt = ChildReceipt(
                    child_id, "conflict", False, (),
                    proposal_path=str(proposal),
                    worktree_branch=worktree_branch, attempt_id=attempt,
                    ownership_violations=tuple(violations), detail=detail,
                    diff_preview=str(_pv.get("diff_preview") or ""),
                    diff_files=tuple(_pv.get("files") or ()))
                self._record(receipt)
                return receipt

        if not diff:
            receipt = ChildReceipt(child_id, "no-op", True, (),
                                   worktree_branch=worktree_branch,
                                   attempt_id=attempt,
                                   detail="worker produced no changes")
            self._record(receipt)
            return receipt

        # -- 3/4. patch-back + semantic-coupling recording
        with self._lock:
            siblings = dict(self._integrated)
        siblings[child_id] = diff
        semantic = tuple(
            c for c in detect_semantic_conflicts(siblings, index=self.index)
            if c.child_a == child_id or c.child_b == child_id)
        result = patch_back(
            self.root, self.baseline, diff,
            evidence_scope=tuple(ownership.evidence_scope) if ownership
            else (),
            policy=self.policy, cfg=self.cfg, review=self.review,
            child_id=child_id)
        action = str(result.action or "")
        if action in ("applied", "review"):
            with self._lock:
                self._integrated[child_id] = diff
                if action == "applied":
                    for c in diff.changes:
                        self._applied_expected[c.rel] = c.after_sha
        receipt = ChildReceipt(
            child_id, action, bool(result.ok), tuple(result.applied),
            proposal_path=str(result.proposal_path or ""),
            worktree_branch=worktree_branch, attempt_id=attempt,
            conflicts=tuple(result.conflicts),
            semantic_conflicts=semantic,
            detail=str(result.detail or ""),
            diff_preview=str(getattr(result, "diff_preview", "") or ""),
            diff_files=tuple(getattr(result, "diff_files", ()) or ()))
        self._record(receipt)
        return receipt

    # -------------------------------------------------------- verify/finalize
    def combined_files(self) -> tuple[str, ...]:
        """The files actually integrated into the parent (applied patches)."""
        with self._lock:
            return tuple(sorted(self._applied_expected))

    def verify(self, *, checker: Callable[[Path, tuple[str, ...]], Any] | None = None,
               test_command: str | None = None) -> VerificationReceipt:
        """Independently verify the combined patch in the parent (Slice 15B
        requirement 4): hash integrity of every applied file, an independent
        syntax check, the optional test command and any injected checker."""
        with self._lock:
            expected = dict(self._applied_expected)
        files = tuple(sorted(expected))
        command = self.test_command if test_command is None \
            else str(test_command or "")
        return verify_parent_patch(self.root, files,
                                   expected_hashes=expected,
                                   test_command=command, checker=checker)

    def finalize(self, *,
                 checker: Callable[[Path, tuple[str, ...]], Any] | None = None,
                 ) -> CombinedPatchReceipt:
        """Verify the combined patch, tie the root and child receipts together
        under one deterministic receipt id and persist the combined receipt
        (Slice 15B requirement 4).

        ``ok`` means the parent verification passed AND every recorded child
        receipt is ok. Idempotent: the receipt id is deterministic, so a
        second finalize re-verifies and rewrites the same receipt."""
        root_receipt = self.verify(checker=checker)
        children = self.receipts()
        with self._lock:
            stopped = tuple(sorted(self._stopped))
            files = tuple(sorted(self._applied_expected))
        payload = {
            "root_receipt": _dataclass_dict(root_receipt),
            "child_receipts": [_dataclass_dict(cr) for cr in children],
            "files": list(files),
            "stopped": list(stopped),
        }
        combined_id = _sha256(json.dumps(payload, sort_keys=True,
                                         separators=(",", ":"))
                              .encode("utf-8"))
        stamped = tuple(replace(cr, receipt_id=combined_id)
                        for cr in children)
        stamped_root = replace(root_receipt, combined_receipt_id=combined_id)
        ok = bool(root_receipt.ok and all(cr.ok for cr in stamped))
        receipt = CombinedPatchReceipt(ok, combined_id, stamped_root, stamped,
                                       stopped, files)
        path = self._persist(receipt)
        receipt = replace(receipt, persisted_path=str(path))
        with self._lock:
            self._finalized = receipt
        return receipt

    def recover_abandoned_resources(
        self, *, active_session_ids: Iterable[str] = ()
    ) -> dict[str, Any]:
        """Safely reclaim abandoned owned worktrees + their worker leases.

        Startup/recovery helper: only Pedacito-owned worktrees whose owning
        sessions/processes are provably inactive are reclaimed; active sessions
        passed in, live processes, dirty worktrees and unrelated directories are
        preserved. Orphaned session leases are released without touching active
        or unrelated leases."""
        report: dict[str, Any] = {"worktrees": None, "leases": None}
        active = {str(s) for s in (active_session_ids or ()) if str(s or "")}
        try:
            wt = _worktree.recover_abandoned_worktrees(
                self.root, active_session_ids=active)
            report["worktrees"] = {
                "removed": list(wt.removed),
                "skipped_active": list(wt.skipped_active),
                "skipped_dirty": list(wt.skipped_dirty),
                "skipped_unsafe": list(wt.skipped_unsafe),
                "orphaned_sessions": list(wt.orphaned_sessions),
                "removed_branches": list(wt.removed_branches),
            }
            if self.lease_manager is not None and wt.orphaned_sessions:
                from . import leases as leases_mod
                report["leases"] = leases_mod.reclaim_abandoned_leases(
                    self.lease_manager,
                    abandoned_session_ids=wt.orphaned_sessions,
                    active_session_ids=active)
            else:
                report["leases"] = reconcile_stopped_leases(
                    self.lease_manager, ())
        except Exception as exc:
            report["error"] = f"{type(exc).__name__}: {exc}"
        return report

    def _persist(self, receipt: CombinedPatchReceipt) -> Path:
        self.receipt_dir.mkdir(parents=True, exist_ok=True)
        path = self.receipt_dir / f"patchback-{receipt.receipt_id[:16]}.json"
        fileio.write_bytes(path, json.dumps(
            _dataclass_dict(receipt), indent=2, sort_keys=True
        ).encode("utf-8"))
        return path


# ---------------------------------------------------------------------------
# WP03: combined candidate validation + cancellation-aware fan-in commit
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CombinedSubmission:
    """One isolated worker's staged proposal for a combined fan-in commit."""

    child_id: str
    diff: ChildDiff
    evidence_scope: tuple[str, ...] = ()
    ownership: WorkerOwnership | None = None
    policy: Any = None
    worktree_branch: str = ""
    attempt_id: int = 1
    artifact_dir: Path | str | None = None


@dataclass
class CombinedCommitResult:
    """Outcome of validating + committing a combined candidate."""

    ok: bool
    action: str                    # applied | review | conflict | declined
    per_child: dict[str, PatchBackResult]
    conflicts: tuple[PatchConflict, ...] = ()
    verification: VerificationReceipt | None = None
    applied: tuple[str, ...] = ()
    detail: str = ""


_IGNORED_CANDIDATE_PARTS = frozenset({
    ".git", ".pedacito", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", "node_modules", ".venv", "venv",
})

_ROUTE_METHODS = frozenset({
    "get", "post", "put", "patch", "delete", "options", "head", "trace",
    "route", "websocket", "api_route", "add_api_route",
})


def _candidate_rel(rel: str) -> str:
    text = str(rel or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text


def _safe_candidate_rel(rel: str) -> bool:
    text = _candidate_rel(rel)
    if not text or text.startswith("/") or text.startswith("../"):
        return False
    if ":" in text.split("/", 1)[0]:
        return False
    return not any(part == ".." for part in text.split("/"))


def _parse_python(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError, TypeError):
        return None


def _definition_counts(source: str) -> dict[tuple[str, str], int]:
    """Count named definitions (functions/classes/assignments) per scope."""
    tree = _parse_python(source)
    if tree is None:
        return {}
    counts: dict[tuple[str, str], int] = {}

    def _add(scope: str, name: str, kind: str = "") -> None:
        key = (scope, f"{kind}{name}" if kind else name)
        counts[key] = counts.get(key, 0) + 1

    def _targets(node: Any) -> list[str]:
        out: list[str] = []
        if isinstance(node, ast.Name):
            out.append(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for item in node.elts:
                out.extend(_targets(item))
        return out

    def _walk(body: list[ast.stmt], scope: str = "") -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _add(scope, node.name, "def:")
            elif isinstance(node, ast.ClassDef):
                _add(scope, node.name, "class:")
                child_scope = f"{scope}.{node.name}" if scope else node.name
                _walk(node.body, child_scope)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    for name in _targets(target):
                        _add(scope, name, "assign:")
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                _add(scope, node.target.id, "assign:")

    _walk(tree.body)
    return counts


def _routes_in_source(source: str) -> dict[tuple[str, str, str], int]:
    """Route-handler decorators in Python source keyed by (method, path, fn)."""
    tree = _parse_python(source)
    if tree is None:
        return {}
    out: dict[tuple[str, str, str], int] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            call = deco if isinstance(deco, ast.Call) else None
            func = call.func if call is not None else deco
            if isinstance(func, ast.Attribute) and func.attr in _ROUTE_METHODS:
                method = func.attr
                path = ""
                if call is not None and call.args:
                    first = call.args[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        path = first.value
                key = (method, path, node.name)
                out[key] = out.get(key, 0) + 1
            elif isinstance(func, ast.Name) and func.id.lower() in _ROUTE_METHODS:
                method = func.id.lower()
                path = ""
                if call is not None and call.args:
                    first = call.args[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        path = first.value
                key = (method, path, node.name)
                out[key] = out.get(key, 0) + 1
    return out


def _exported_names(source: str) -> set[str]:
    tree = _parse_python(source)
    if tree is None:
        return set()
    names: set[str] = set()

    def _targets(node: Any) -> None:
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for item in node.elts:
                _targets(item)

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                _targets(target)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
    return names


def _module_names_for_rel(rel: str) -> set[str]:
    rel = _candidate_rel(rel)
    if not rel.endswith(".py"):
        return set()
    body = rel[:-3]
    parts = body.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
        return {".".join(parts)} if parts else set()
    return {".".join(parts)} if parts else set()


def _read_text_quiet(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8", "replace")
    except OSError:
        return ""


def check_duplicate_definitions(root: Path | str,
                                files: Iterable[str],
                                *,
                                base_root: Path | str | None = None
                                ) -> list[PatchConflict]:
    """New duplicate function/class/assignment definitions in Python files."""
    root = Path(root)
    base = Path(base_root) if base_root is not None else None
    conflicts: list[PatchConflict] = []
    for rel in sorted({_candidate_rel(f) for f in (files or ())
                       if _candidate_rel(f)}):
        if not rel.endswith(".py"):
            continue
        path = root / rel
        if not path.is_file():
            continue
        cand_counts = _definition_counts(_read_text_quiet(path))
        base_counts = (_definition_counts(_read_text_quiet(base / rel))
                       if base is not None and (base / rel).is_file() else {})
        for (scope, name), count in sorted(cand_counts.items()):
            before = base_counts.get((scope, name), 0)
            if count > 1 and count > before:
                label = name.split(":", 1)[-1]
                where = f" in {scope}" if scope else ""
                conflicts.append(PatchConflict(
                    "duplicate_definition", rel,
                    f"duplicate definition of {label!r}{where} in {rel} "
                    f"({count} definitions; base had {before})"))
    return conflicts


def check_lost_route_handlers(root: Path | str,
                              files: Iterable[str],
                              *,
                              base_root: Path | str | None = None
                              ) -> list[PatchConflict]:
    """Route decorators/handlers present in the base but removed by a patch."""
    root = Path(root)
    if base_root is None:
        return []
    base = Path(base_root)
    conflicts: list[PatchConflict] = []
    for rel in sorted({_candidate_rel(f) for f in (files or ())
                       if _candidate_rel(f)}):
        if not rel.endswith(".py"):
            continue
        base_path = base / rel
        if not base_path.is_file():
            continue
        base_routes = _routes_in_source(_read_text_quiet(base_path))
        if not base_routes:
            continue
        cand_path = root / rel
        cand_routes = (_routes_in_source(_read_text_quiet(cand_path))
                       if cand_path.is_file() else {})
        for key, count in sorted(base_routes.items()):
            missing = max(0, count - cand_routes.get(key, 0))
            if missing <= 0:
                continue
            method, path, fn = key
            label = f"{method.upper()} {path!r} -> {fn}()" if path else \
                f"{method.upper()} -> {fn}()"
            conflicts.append(PatchConflict(
                "lost_route_handler", rel,
                f"route handler {label} present in the base was removed or "
                f"renamed in {rel}"))
    return conflicts


def _resolve_import_module(rel: str, node: ast.ImportFrom,
                           mod_to_rel: dict[str, str]) -> str:
    module = str(node.module or "")
    if not getattr(node, "level", 0):
        direct = mod_to_rel.get(module, "")
        if direct:
            return direct
        # `from pkg.sub import x` where node.module is pkg.sub is handled by
        # mod_to_rel; fall through to relative resolution only when needed.
        return ""
    parts = rel.split("/")[:-1]
    drop = max(0, int(node.level) - 1)
    if drop:
        parts = parts[:-drop] if drop <= len(parts) else []
    prefix = ".".join(parts)
    full = f"{prefix}.{module}" if prefix and module else (prefix or module)
    return mod_to_rel.get(full, "")


def check_cross_file_coupling(root: Path | str,
                              files: Iterable[str],
                              *,
                              base_root: Path | str | None = None
                              ) -> list[PatchConflict]:
    """Detect imports/attribute access broken by another worker's edit.

    For each changed Python module, compare its base and candidate exports. Any
    remaining candidate file that imports a removed export from that module
    (or accesses it through an imported module alias) is a cross-file coupling
    failure even though the touched file sets are disjoint (R04 F05b / SH-2
    P10)."""
    root = Path(root)
    changed = sorted({_candidate_rel(f) for f in (files or ())
                      if _candidate_rel(f)})
    changed_py = [rel for rel in changed if rel.endswith(".py")]
    if not changed_py or base_root is None:
        return []
    base = Path(base_root)
    removed: dict[str, set[str]] = {}
    gone: set[str] = set()
    for rel in changed_py:
        base_path = base / rel
        cand_path = root / rel
        base_names = (_exported_names(_read_text_quiet(base_path))
                      if base_path.is_file() else set())
        if not cand_path.is_file():
            if base_path.is_file():
                gone.add(rel)
                removed[rel] = set(base_names)
            continue
        cand_names = _exported_names(_read_text_quiet(cand_path))
        lost = base_names - cand_names
        if lost:
            removed[rel] = lost
    if not removed and not gone:
        return []

    py_files: list[str] = []
    for p in sorted(root.rglob("*.py")):
        if any(part in _IGNORED_CANDIDATE_PARTS for part in p.relative_to(root).parts):
            continue
        rel = p.relative_to(root).as_posix()
        if rel in changed_py:
            py_files.append(rel)
            continue
        try:
            if p.stat().st_size > 1_000_000:
                continue
        except OSError:
            continue
        py_files.append(rel)

    mod_to_rel: dict[str, str] = {}
    for p in root.rglob("*.py"):
        if any(part in _IGNORED_CANDIDATE_PARTS for part in p.relative_to(root).parts):
            continue
        rel = p.relative_to(root).as_posix()
        for name in _module_names_for_rel(rel):
            mod_to_rel.setdefault(name, rel)

    conflicts: list[PatchConflict] = []
    seen: set[tuple[str, str, str, str]] = set()
    for rel in py_files:
        source = _read_text_quiet(root / rel)
        if "import" not in source:
            continue
        tree = _parse_python(source)
        if tree is None:
            continue
        aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target = mod_to_rel.get(alias.name, "")
                    if target and (target in removed or target in gone):
                        aliases[alias.asname or alias.name.split(".")[0]] = target
            elif isinstance(node, ast.ImportFrom):
                target = _resolve_import_module(rel, node, mod_to_rel)
                if not target or (target not in removed and target not in gone):
                    continue
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    if target in gone or alias.name in removed.get(target, set()):
                        detail = (
                            f"{rel} imports removed symbol {alias.name!r} from "
                            f"{target} (cross-file coupling across worker edits)")
                        key = (rel, target, alias.name, "import")
                        if key not in seen:
                            seen.add(key)
                            conflicts.append(PatchConflict(
                                "cross_file_coupling", rel, detail))
        if not aliases:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            if not isinstance(node.value, ast.Name):
                continue
            target = aliases.get(node.value.id)
            if not target:
                continue
            if target in gone or node.attr in removed.get(target, set()):
                detail = (
                    f"{rel} accesses removed attribute {node.attr!r} on "
                    f"{target} (cross-file coupling across worker edits)")
                key = (rel, target, node.attr, "attribute")
                if key not in seen:
                    seen.add(key)
                    conflicts.append(PatchConflict(
                        "cross_file_coupling", rel, detail))
    return conflicts


def check_syntax_files(root: Path | str,
                       files: Iterable[str]) -> list[PatchConflict]:
    """Compile-check every changed Python file in the candidate tree."""
    root = Path(root)
    conflicts: list[PatchConflict] = []
    for rel in sorted({_candidate_rel(f) for f in (files or ())
                       if _candidate_rel(f)}):
        if not rel.endswith(".py"):
            continue
        path = root / rel
        if not path.is_file():
            continue
        try:
            source = path.read_bytes().decode("utf-8", "replace")
            compile(source, rel, "exec")
        except (SyntaxError, ValueError) as exc:
            conflicts.append(PatchConflict(
                "syntax_error", rel,
                f"syntax error in {rel}: {type(exc).__name__}: {exc}"))
        except OSError as exc:
            conflicts.append(PatchConflict(
                "syntax_error", rel, f"could not read {rel}: {exc}"))
    return conflicts


def _run_acceptance_command(root: Path, command: str, timeout_s: float,
                            *, replace_root: Path | None = None
                            ) -> dict[str, Any]:
    raw_command = str(command or "")
    if replace_root is not None:
        # A fixture-specific acceptance command may embed the parent root path;
        # point it at the isolated candidate copy instead.
        raw_command = raw_command.replace(str(replace_root), str(root))
    argv = shlex.split(raw_command)
    if not argv:
        return {"ok": False, "command": raw_command,
                "error": "empty command"}
    if argv[0] in ("python", "python3", "py"):
        argv[0] = sys.executable
    elif argv[0] in ("pytest",):
        argv = [sys.executable, "-m", "pytest", *argv[1:]]
    env = dict(os.environ)
    old_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(root) + (os.pathsep + old_pp if old_pp else "")
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    try:
        proc = subprocess.run(
            argv, cwd=str(root), shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout_s,
            stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "command": raw_command,
                "error": f"{type(exc).__name__}: {exc}"}
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return {"ok": proc.returncode == 0, "command": raw_command,
            "output": out[:4000], "returncode": proc.returncode}


def _checker_checks(result: Any, root: Path,
                    files: tuple[str, ...]) -> list[VerificationCheck]:
    """Normalise an injected candidate checker's return to VerificationChecks."""
    if result is None:
        return []
    if isinstance(result, VerificationReceipt):
        return list(result.checks)
    if isinstance(result, bool):
        return [VerificationCheck(
            "checker", bool(result), "",
            "" if result else "candidate checker rejected the combined patch")]
    if isinstance(result, str):
        return [VerificationCheck("checker", not result.strip(), "", result)]
    if isinstance(result, Mapping):
        return [_coerce_check(result)]
    if isinstance(result, (tuple, list)):
        if (len(result) == 2 and isinstance(result[0], bool)
                and isinstance(result[1], str)):
            return [VerificationCheck(
                "checker", result[0], "",
                "" if result[0] else result[1])]
        out: list[VerificationCheck] = []
        for item in result:
            out.extend(_checker_checks(item, root, files))
        return out
    return [_coerce_check(result)]


def _combine_checks(checked: tuple[str, ...],
                    checks: Iterable[VerificationCheck]) -> VerificationReceipt:
    items = tuple(checks)
    ok = all(c.ok for c in items)
    payload = {"ok": ok, "checked": list(checked),
               "checks": [_dataclass_dict(c) for c in items]}
    receipt_id = _sha256(json.dumps(payload, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8"))
    failures = [c for c in items if not c.ok]
    detail = "; ".join(f"{c.name}:{c.rel}:{c.detail}" for c in failures) \
        if failures else ""
    return VerificationReceipt(ok, receipt_id, tuple(checked), items, detail)


def _copy_candidate_tree(root: Path) -> Path:
    dest = Path(tempfile.mkdtemp(prefix="pedacito-candidate-"))

    def _ignore(_dir: str, names: list[str]) -> list[str]:
        return [n for n in names if n in _IGNORED_CANDIDATE_PARTS]

    try:
        shutil.copytree(root, dest, symlinks=True, ignore=_ignore,
                        dirs_exist_ok=True)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


def _apply_diff_to_tree(candidate: Path, diff: ChildDiff) -> None:
    for change in diff.changes:
        rel = _candidate_rel(change.rel)
        if not _safe_candidate_rel(rel):
            raise ValueError(f"unsafe candidate path {change.rel!r}")
        dest = candidate / rel
        if change.kind == "deleted":
            try:
                if dest.is_file() or dest.is_symlink():
                    dest.unlink()
            except OSError:
                pass
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(dest, change.after_bytes or b"")


def _validate_submission_paths(
    root: Path,
    submission: CombinedSubmission,
) -> list[PatchConflict]:
    from . import security

    conflicts: list[PatchConflict] = []
    diff = submission.diff
    if submission.ownership is not None:
        for violation in check_ownership(submission.ownership, diff):
            conflicts.append(PatchConflict(
                violation.kind, violation.rel, violation.detail))
    for change in diff.changes:
        rel = _candidate_rel(change.rel)
        if not rel or not _safe_candidate_rel(rel):
            conflicts.append(PatchConflict(
                "scope_violation", str(change.rel),
                f"path {change.rel!r} escapes the project root"))
            continue
        if submission.evidence_scope and not _in_scope(
                rel, submission.evidence_scope):
            conflicts.append(PatchConflict(
                "scope_violation", rel,
                f"path {rel!r} is outside this worker's evidence scope"))
            continue
        if security.is_sensitive_path(rel):
            conflicts.append(PatchConflict(
                "sensitive_path", rel,
                f"path {rel!r} is a secret/credential file; refusing to write"))
            continue
        capability = "delete" if change.kind == "deleted" else "write"
        why = _policy_denial(submission.policy, capability, rel)
        if why:
            conflicts.append(PatchConflict(
                "scope_violation", rel, f"denied by policy: {why}"))
            continue
        cur = _parent_content_hash(root, rel)
        if cur != change.before_sha:
            conflicts.append(PatchConflict(
                "hash_drift", rel,
                f"parent file changed since the baseline was captured "
                f"(expected {change.before_sha[:12]}..., found "
                f"{cur[:12] or 'absent'}...); not clobbering"))
    # Same-file conflict between two submissions in one fan-in.
    return conflicts


def validate_combined_candidate(
    root: Path | str,
    submissions: Iterable[CombinedSubmission],
    *,
    test_command: str = "",
    checker: Callable[[Path, tuple[str, ...]], Any] | None = None,
    timeout_s: float = 120.0,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[list[PatchConflict], VerificationReceipt, tuple[str, ...]]:
    """Build + validate the combined candidate in a temporary copy.

    The parent root is NEVER modified by this function. Returns
    ``(conflicts, receipt, files)`` where ``conflicts`` is empty only when the
    combined candidate passed every independent check."""
    root = Path(root).expanduser().resolve()
    subs = list(submissions)
    files = sorted({_candidate_rel(c.rel) for sub in subs
                    for c in sub.diff.changes if _candidate_rel(c.rel)})
    conflicts: list[PatchConflict] = []
    for sub in subs:
        conflicts.extend(_validate_submission_paths(root, sub))
    # Same file touched by two valid workers is never silently combined.
    owners: dict[str, str] = {}
    for sub in subs:
        for change in sub.diff.changes:
            rel = _candidate_rel(change.rel)
            if rel in owners and owners[rel] != sub.child_id:
                conflicts.append(PatchConflict(
                    "same_file_conflict", rel,
                    f"{rel} is touched by workers {owners[rel]} and "
                    f"{sub.child_id}; refusing to choose a winner silently"))
            else:
                owners[rel] = sub.child_id
    if cancelled is not None:
        try:
            if cancelled():
                return ([PatchConflict("declined", "", "cancelled before commit")],
                        _combine_checks(tuple(files), (
                            VerificationCheck("cancelled", False, "",
                                              "cancelled before validation"),
                        )), tuple(files))
        except Exception:
            pass
    if conflicts:
        checks = tuple(VerificationCheck(
            "preflight", False, c.rel, f"{c.kind}: {c.detail}")
            for c in conflicts)
        return conflicts, _combine_checks(tuple(files), checks), tuple(files)

    candidate = None
    checks: list[VerificationCheck] = []
    try:
        candidate = _copy_candidate_tree(root)
        for sub in subs:
            try:
                _apply_diff_to_tree(candidate, sub.diff)
            except Exception as exc:
                conflicts.append(PatchConflict(
                    "apply_failed", "", f"{type(exc).__name__}: {exc}"))
        if conflicts:
            checks.extend(VerificationCheck("candidate_apply", False, "", c.detail)
                          for c in conflicts)
            return conflicts, _combine_checks(tuple(files), checks), tuple(files)

        syntax = check_syntax_files(candidate, files)
        duplicates = check_duplicate_definitions(candidate, files, base_root=root)
        routes = check_lost_route_handlers(candidate, files, base_root=root)
        coupling = check_cross_file_coupling(candidate, files, base_root=root)
        for check_name, found in (("syntax", syntax),
                                  ("duplicate_definition", duplicates),
                                  ("lost_route_handler", routes),
                                  ("cross_file_coupling", coupling)):
            for conflict in found:
                conflicts.append(conflict)
                checks.append(VerificationCheck(
                    check_name, False, conflict.rel,
                    f"{conflict.kind}: {conflict.detail}"))
            if not found:
                checks.append(VerificationCheck(check_name, True, "",
                                                "no findings"))
        if cancelled is not None:
            try:
                if cancelled():
                    conflicts.append(PatchConflict(
                        "declined", "", "cancelled before commit"))
                    checks.append(VerificationCheck(
                        "cancelled", False, "", "cancelled before commit"))
            except Exception:
                pass
        command = str(test_command or "").strip()
        if command and not conflicts:
            result = _run_acceptance_command(
                candidate, command, timeout_s, replace_root=root)
            detail = str(result.get("error") or result.get("output") or "")
            ok = bool(result.get("ok"))
            checks.append(VerificationCheck(
                "test_command", ok, "",
                f"{command}: {detail[:400]}" if detail else command))
            if not ok:
                conflicts.append(PatchConflict(
                    "acceptance_failure", "",
                    f"combined candidate failed acceptance command "
                    f"{command!r}: {detail[:400]}"))
        if checker is not None and not conflicts:
            try:
                raw = checker(candidate, tuple(files))
                extra = _checker_checks(raw, candidate, tuple(files))
            except Exception as exc:
                extra = [VerificationCheck(
                    "checker", False, "",
                    f"{type(exc).__name__}: {exc}")]
            for item in extra:
                checks.append(item)
                if not item.ok:
                    conflicts.append(PatchConflict(
                        "acceptance_failure", item.rel,
                        f"combined candidate checker failed: "
                        f"{item.name}: {item.detail}"))
        # Hash evidence for the candidate bytes.
        for rel in files:
            p = candidate / rel
            got = _sha256(p.read_bytes()) if p.is_file() and not p.is_symlink() else ""
            checks.append(VerificationCheck("candidate_hash", True, rel, got[:16]))
        return conflicts, _combine_checks(tuple(files), checks), tuple(files)
    finally:
        if candidate is not None:
            shutil.rmtree(candidate, ignore_errors=True)


def commit_combined_candidate(
    root: Path | str,
    submissions: Iterable[CombinedSubmission],
    *,
    cfg: Any = None,
    review: bool = False,
    test_command: str = "",
    checker: Callable[[Path, tuple[str, ...]], Any] | None = None,
    timeout_s: float = 120.0,
    cancelled: Callable[[], bool] | None = None,
) -> CombinedCommitResult:
    """Validate the combined candidate, then apply it atomically if safe.

    Cancellation is checked before validation and again immediately before the
    parent is modified: a cancelled/stale worker can never mutate the parent.
    Per-child scope/ownership/policy/hash conflicts are isolated to that child;
    a combined semantic/acceptance failure rejects the whole candidate before
    touching the parent."""
    from . import checkpoints
    from .edits import Edit, apply_edits_atomic

    root = Path(root).expanduser().resolve()
    subs = list(submissions)
    all_conflicts: list[PatchConflict] = []
    per_child: dict[str, PatchBackResult] = {}

    def _is_cancelled() -> bool:
        if cancelled is None:
            return False
        try:
            return bool(cancelled())
        except Exception:
            return True

    # -- 0. cancellation fence before ANY work/artifact ----------------
    if _is_cancelled():
        for sub in subs:
            proposal = ""
            if sub.diff:
                try:
                    proposal = str(write_proposal_artifact(
                        root, sub.diff, child_id=sub.child_id,
                        artifact_dir=sub.artifact_dir))
                except Exception:
                    proposal = ""
            per_child[sub.child_id] = PatchBackResult(
                False, "declined", (), (), artifact_dir=
                str(_artifact_dir(root, sub.artifact_dir)),
                proposal_path=proposal,
                detail="cancelled before patch-back commit (fenced)")
        return CombinedCommitResult(
            False, "declined", per_child, (),
            _combine_checks((), (VerificationCheck(
                "cancelled", False, "", "fenced before commit"),)),
            (), "cancelled before patch-back commit")

    # -- 1. per-child path/ownership/scope/hash preflight --------------
    valid: list[CombinedSubmission] = []
    owned_files: dict[str, str] = {}
    for sub in subs:
        proposal_path = ""
        if sub.diff:
            proposal_path = str(write_proposal_artifact(
                root, sub.diff, child_id=sub.child_id,
                artifact_dir=sub.artifact_dir))
        conflicts = _validate_submission_paths(root, sub) if sub.diff else []
        if sub.diff:
            for change in sub.diff.changes:
                rel = _candidate_rel(change.rel)
                other = owned_files.get(rel)
                if other is not None and other != sub.child_id:
                    conflicts.append(PatchConflict(
                        "same_file_conflict", rel,
                        f"{rel} is touched by workers {other} and "
                        f"{sub.child_id}; refusing a silent clobber"))
                else:
                    owned_files[rel] = sub.child_id
        if conflicts:
            all_conflicts.extend(conflicts)
            per_child[sub.child_id] = PatchBackResult(
                False, "conflict", (), tuple(conflicts),
                artifact_dir=str(_artifact_dir(root, sub.artifact_dir)),
                proposal_path=proposal_path,
                detail="; ".join(f"{c.rel}: {c.detail}" for c in conflicts))
            continue
        if not sub.diff:
            per_child[sub.child_id] = PatchBackResult(
                True, "no-op", (), (),
                artifact_dir=str(_artifact_dir(root, sub.artifact_dir)),
                detail="worker produced no changes")
            continue
        valid.append(sub)

    if not valid:
        verification = _combine_checks(
            tuple(sorted({_candidate_rel(c.rel) for s in subs
                          for c in s.diff.changes})),
            (VerificationCheck("preflight", False, "",
                               "; ".join(c.detail for c in all_conflicts)),
             ))
        action = "conflict" if any(
            r.action == "conflict" for r in per_child.values()) else "no-op"
        return CombinedCommitResult(
            False if action == "conflict" else True, action, per_child,
            tuple(all_conflicts), verification, (),
            "combined candidate rejected" if action == "conflict"
            else "no changes")

    # -- 2. validate combined candidate in an isolated copy ------------
    combined_conflicts, candidate_receipt, files = validate_combined_candidate(
        root, valid, test_command=test_command, checker=checker,
        timeout_s=timeout_s, cancelled=_is_cancelled)
    if combined_conflicts:
        declined = any(c.kind == "declined" for c in combined_conflicts)
        action = "declined" if declined else "conflict"
        detail = "; ".join(f"{c.rel}: {c.kind}: {c.detail}"
                           for c in combined_conflicts)
        for sub in valid:
            per_child[sub.child_id] = PatchBackResult(
                False, action, (), tuple(combined_conflicts),
                artifact_dir=str(_artifact_dir(root, sub.artifact_dir)),
                proposal_path=str(_artifact_dir(root, sub.artifact_dir)
                                  / f"{_safe_id(sub.child_id)}.diff"),
                detail=detail)
        return CombinedCommitResult(
            False, action, per_child,
            tuple(all_conflicts) + tuple(combined_conflicts),
            candidate_receipt, (), detail)

    # -- 3. final cancellation fence right before parent mutation ------
    if _is_cancelled():
        for sub in valid:
            per_child[sub.child_id] = PatchBackResult(
                False, "declined", (), (),
                artifact_dir=str(_artifact_dir(root, sub.artifact_dir)),
                proposal_path=str(_artifact_dir(root, sub.artifact_dir)
                                  / f"{_safe_id(sub.child_id)}.diff"),
                detail="cancelled before patch-back commit (fenced)")
        return CombinedCommitResult(
            False, "declined", per_child, (),
            _combine_checks(tuple(files), (VerificationCheck(
                "cancelled", False, "", "fenced before parent apply"),)),
            (), "cancelled before patch-back commit")

    changes = [c for sub in valid for c in sub.diff.changes]
    edits: list[Edit] = []
    for c in changes:
        if c.kind == "deleted":
            edits.append(Edit(c.rel, "", "", delete=True))
        else:
            edits.append(Edit(c.rel, "", _to_text(c.after_bytes), exact=True))

    if review:
        from . import review as review_mod
        from .edits import apply_edits
        dry = apply_edits(root, edits, dry_run=True, cfg=cfg)
        diffs = review_mod.diffs_from_results(dry, root=root)
        review_id = _stage_review(root, diffs, cfg=cfg, child_id="fan-in")
        for sub in valid:
            per_child[sub.child_id] = PatchBackResult(
                True, "review", (), (),
                review_id=review_id,
                artifact_dir=str(_artifact_dir(root, sub.artifact_dir)),
                proposal_path=str(_artifact_dir(root, sub.artifact_dir)
                                  / f"{_safe_id(sub.child_id)}.diff"),
                detail="changes staged for review")
        return CombinedCommitResult(
            True, "review", per_child, (), candidate_receipt, tuple(files),
            "changes staged for review")

    expected = {c.rel: c.before_sha for c in changes
                if c.kind in ("modified", "deleted")}
    try:
        checkpoints.create_checkpoint(
            root, "before subagent fan-in commit", mode="task")
    except Exception:
        pass
    backup_dir = root / ".pedacito" / "backups"
    results = apply_edits_atomic(
        root, edits, backup=True, cfg=cfg, backup_dir=backup_dir,
        expected_sha256=expected)
    failures = [r for r in results if not r.ok]
    if failures:
        msg = "; ".join(r.message for r in failures if r.message)
        conflict = PatchConflict(
            "apply_failed", "",
            f"apply refused: {msg or 'atomic combined apply failed'}")
        for sub in valid:
            per_child[sub.child_id] = PatchBackResult(
                False, "conflict", (), (conflict,),
                artifact_dir=str(_artifact_dir(root, sub.artifact_dir)),
                proposal_path=str(_artifact_dir(root, sub.artifact_dir)
                                  / f"{_safe_id(sub.child_id)}.diff"),
                detail=conflict.detail)
        return CombinedCommitResult(
            False, "conflict", per_child, (conflict,),
            _combine_checks(tuple(files), tuple(candidate_receipt.checks) + (
                VerificationCheck("apply", False, "", conflict.detail),)),
            (), conflict.detail)

    # Independent post-apply hash verification (evidence, not self-report).
    after_hashes = {c.rel: c.after_sha for c in changes}
    parent_receipt = verify_parent_patch(
        root, files, expected_hashes=after_hashes)
    final_checks = tuple(candidate_receipt.checks) + tuple(parent_receipt.checks)
    verification = _combine_checks(tuple(files), final_checks)
    # Expected after_sha set only for files with a real after hash; empty
    # after_sha for deleted files is verified against absent content.
    for sub in valid:
        applied = tuple(c.rel for c in sub.diff.changes)
        per_child[sub.child_id] = PatchBackResult(
            True, "applied", applied, (),
            artifact_dir=str(_artifact_dir(root, sub.artifact_dir)),
            proposal_path=str(_artifact_dir(root, sub.artifact_dir)
                              / f"{_safe_id(sub.child_id)}.diff"),
            detail="applied atomically")
    ok = bool(verification.ok)
    return CombinedCommitResult(
        ok, "applied" if ok else "conflict", per_child, (), verification,
        tuple(files), "" if ok else verification.detail)
