"""Shared edit guards: negative file scope and git merge-conflict refusal.

These checks are enforced consistently across the three edit entry points
(WP-8512 / ARCH-17):

* ``loop.answer.py`` -- the ordinary/incremental answer path (the historical
  home of the checks),
* ``edits.commit_batch.apply_edits`` / ``apply_edits_atomic`` -- the legacy and
  staged-atomic batch paths,
* ``edits.structured`` -- the strict structured-edit materialization.

Keeping them here (in the ``edits`` package, with no ``loop`` import) lets
every caller share one implementation without a circular import.
"""

from __future__ import annotations

import re
from pathlib import Path

from .. import fileio

# BUG-007 / WP-8512: negative file constraints in the task prompt. These mirror
# verify.py's hard-deny parsing but add the "only create new files" phrasing
# and the "never touch existing files" shape (no any/all/every quantifier),
# because every edit path must honor the same forbiddance at apply time.
_NO_EXISTING_FILES_RE = re.compile(
    r"\b(?:do not|don'?t|never|avoid)\s+"
    r"(?:modify|edit|change|touch|rewrite|alter|delete|remove|rename|move|"
    r"overwrite|update|write to)\s+"
    r"(?:any|all|every|each|no|an|the)?\s*"
    r"(?:existing|current|other|present|pre[- ]existing)\s+files?\b",
    re.IGNORECASE)
_ONLY_CREATE_FILES_RE = re.compile(
    r"\b(?:only|just|merely|solely)\s+(?:create|add|write|make|produce)\s+"
    r"(?:new|fresh|additional)?\s*files?\b",
    re.IGNORECASE)


def negative_file_scope(task: str):
    """``(deny_paths, forbids_existing, exempt_paths)`` parsed from the task.

    `deny_paths` are the explicit "do not modify <path>" hard-deny paths
    (reusing ``verify.deny_paths_from_task``). `forbids_existing` is True when
    the task forbids modifying ANY existing file ("do not modify any existing
    file", "never touch existing files", or "only create new files"), so only
    fresh creations are in scope (BUG-007 / WP-8512). `exempt_paths` are the
    files a blanket rule explicitly leaves in scope -- an exception tail
    ("... other than src/main.js") or a positive edit scope ("Modify only
    src/main.js") -- so a scoped edit request is not misread as a blanket ban
    (R-102 / F-03a)."""
    from ..verify import blanket_exempt_paths, deny_paths_from_task
    deny_paths = deny_paths_from_task(task or "")
    forbids_existing = bool(_NO_EXISTING_FILES_RE.search(task or "")
                            or _ONLY_CREATE_FILES_RE.search(task or ""))
    exempt_paths = blanket_exempt_paths(task or "") if forbids_existing else []
    return deny_paths, forbids_existing, exempt_paths


def forbidden_target_refusal(root, rel: str, deny_paths: list[str],
                             forbids_existing: bool,
                             created_keys: set[str],
                             exempt_paths: list[str] | tuple = ()) -> str | None:
    """The refusal message when editing `rel` is forbidden by the task's
    negative file scope, or None when it is allowed (BUG-007 / WP-8512).

    A file named by "do not modify <path>" (exact path or bare basename) is
    always refused; under a "do not modify any existing file" blanket rule an
    EXISTING file is refused unless this same task created it (`created_keys`)
    or the rule explicitly exempts it (`exempt_paths`, R-102 / F-03a)."""
    rel = fileio.normalise_rel(rel or "")
    if not rel:
        return None
    key = fileio.path_key(rel)
    deny_keys = {fileio.path_key(p) for p in deny_paths}
    deny_bases = {p.rsplit("/", 1)[-1].lower() for p in deny_paths}
    if key in deny_keys or rel.rsplit("/", 1)[-1].lower() in deny_bases:
        return f"refused: task forbids modifying this file ({rel})"
    if forbids_existing and key not in created_keys:
        root_path = Path(root) if root is not None else None
        if root_path is not None and (root_path / rel).is_file():
            exempt_keys = {fileio.path_key(p) for p in exempt_paths}
            exempt_bases = {p.rsplit("/", 1)[-1].lower() for p in exempt_paths}
            if key in exempt_keys or rel.rsplit("/", 1)[-1].lower() in exempt_bases:
                return None
            return f"refused: task forbids modifying existing files ({rel})"
    return None


# M3: refusal messages that mean "a negative file scope / write allowlist said
# no", not "the model wrote a bad hunk". An OPTIONAL coverage follow-up that
# hits one of these must never turn an already-successful primary batch red.
_NEGATIVE_SCOPE_REFUSAL_PREFIXES = (
    "refused: task forbids modifying",
    "blocked by the write allowlist",
)


def negative_scope_refusal(result) -> bool:
    """True when a failed edit result was refused only by a negative file
    scope: the task's "do not modify ..." rule or the auto allowlist."""
    if getattr(result, "ok", False):
        return False
    message = str(getattr(result, "message", "") or "").strip().lower()
    return any(message.startswith(prefix)
               for prefix in _NEGATIVE_SCOPE_REFUSAL_PREFIXES)


def conflicted_files(root) -> set[str]:
    """The project-relative paths with unresolved git merge conflicts, or an
    empty set when `root` is not a repo / git is absent / the status call
    fails. An edit to a conflicted file would bury the user's conflict markers,
    so it is refused before any write (ARCH-17)."""
    if root is None:
        return set()
    try:
        from .. import gitinfo
        if not gitinfo.is_repo(root):
            return set()
        return set(gitinfo.status(root).get("conflicts") or ())
    except Exception:
        return set()


def merge_conflict_refusal(root, rel: str) -> str | None:
    """Why an edit to `rel` must be refused because the file is mid-merge, or
    None when it is not in conflict (ARCH-17)."""
    rel = fileio.normalise_rel(rel or "")
    if not rel:
        return None
    if rel in conflicted_files(root):
        return "refused: this file has unresolved git merge conflicts; " \
               "resolve them first"
    return None
