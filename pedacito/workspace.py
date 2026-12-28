"""Project workspace setup: the .pedacito/ directory, ignore files, backups,
session logs, and the run log.

Everything Pedacito writes for a project lives in one place:

    <project>/.pedacito/
        index.db            the map (SQLite WAL + FTS5)
        summaries.json      summary cache, keyed by content hash
        backups/<stamp>/    pre-edit snapshots, mirroring your tree
        checkpoints/        time-travel tree (index.json + snapshots/)
        sessions/<stamp>.md what was asked, looked up, and changed
        log.txt             operational run log

On first run this also creates a `.pedacitoignore` file. In a git checkout,
Pedacito's runtime artifacts are registered in `.git/info/exclude` (local,
never committed) so opening a project never dirties a tracked `.gitignore`
(E-07); the tracked file is only edited on explicit opt-in.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
import weakref
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import fileio, safety, security
from .config.schema import ConfigError
from .index import BACKUP_DIR, SESSION_DIR, state_dir
from .sessions import session_dir

IGNORE_FILE = ".pedacitoignore"

# Paths Pedacito writes into a project that should never be committed: the
# workspace tree, the ignore file, and the two project-config filenames
# find_project_config() looks for.
GITIGNORE_ENTRIES = (
    ".pedacito/",
    ".pedacitoignore",
    ".pedacito.toml",
    "pedacito.toml",
    "pytest-of-*/",
    "__pycache__/",
    "*.pyc",
)

# Runtime artifacts registered in `.git/info/exclude` on passive project open
# (WP-9013 / E-07): local-only, never committed, never dirties `.gitignore`.
GIT_EXCLUDE_ENTRIES = (
    ".pedacito/",
    "*.pedacito-tmp",
    "PLAN.md",
    "PLAN.md.lock",
    "pytest-of-*/",
)

IGNORE_TEMPLATE = """\
# Files and folders Pedacito should not index. Gitignore syntax.
# Your .gitignore is read too, along with built-in defaults for .git,
# __pycache__, .venv, node_modules, build, dist and similar.
#
# Examples:
#   deprecated/              a folder of old script versions
#   *_old.py
#   /scratch                 anchored to the project root only
#   !deprecated/still_used.py    negation; last match wins
#
# Naming a path directly on the command line always overrides these.

.pedacito/
"""


class _AutoStamp(str):
    """Marker `str` subclass returned by `stamp()` so `write_session()` knows
    when a timestamp came from `stamp()` (eligible for readable `_<slug>.md`
    filenames) vs an explicit literal `when=...` supplied by a caller/test."""


def stamp() -> str:
    """Current time as a sortable filesystem-safe string (backup and session
    names)."""
    return _AutoStamp(datetime.now().strftime("%Y%m%d-%H%M%S"))


RUN_LOG_NAME = "log.txt"


def run_log_path(root: Path) -> Path:
    """Path of the operational run log for a project: `.pedacito/log.txt`."""
    return state_dir(root, RUN_LOG_NAME)


def log_event(root: Path, message: str, kind: str = "INFO") -> None:
    """Append one timestamped line to the run log: commands, phase
    transitions, statuses, and errors, but no model output (that lives in
    `.pedacito/sessions/*.md`). Appended across runs.

    Every line is redacted before it lands on disk: both `safety.redact`
    (provider-shaped tokens, private keys and high-entropy assignments) and
    `security.redact_secrets_in_text` (the audit scanner's own rules) run, so a
    secret that reaches a warning path -- e.g. a coverage warning quoting the
    task text -- can never persist unredacted in `.pedacito/log.txt` (R1-14).
    """
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    p = run_log_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = safety.redact_secrets_only(str(message or ""))
    with p.open("a", encoding="utf-8") as fh:
        fh.write(f"{ts}  {kind:<6} {text}\n")


class WorkspaceReadOnlyError(ConfigError, PermissionError):
    """A checkout/state directory cannot be written (W005).

    Subclasses both :class:`ConfigError` (so CLI/GUI surfaces report it cleanly
    without a raw traceback) and :class:`PermissionError` (so callers that
    expect the original OS failure still match it). The diagnosis and concrete
    writable-copy/worktree guidance are attached for programmatic callers.
    """

    def __init__(self, root: Path, state: Path, message: str,
                 diagnosis: dict[str, Any] | None = None) -> None:
        self.root = Path(root)
        self.state_dir = Path(state)
        self.diagnosis = dict(diagnosis or {})
        self.source_preserved = True
        super().__init__(message)


def _dir_writable(path: Path) -> bool:
    """True when `path` is an existing writable directory.

    Checks the real access call AND the POSIX write bits so a read-only
    checkout still reports unwritable even when the process happens to be
    privileged (e.g. root in a container)."""
    try:
        if not path.is_dir():
            return False
        if not os.access(path, os.W_OK | os.X_OK):
            return False
        if os.name != "nt":
            mode = path.stat().st_mode
            if not (mode & 0o222):
                return False
        return True
    except OSError:
        return False


def _suggest_sibling(root: Path, suffix: str) -> Path:
    base = f"{root.name}{suffix}"
    parent = root.parent
    candidate = parent / base
    n = 2
    while candidate.exists():
        candidate = parent / f"{base}-{n}"
        n += 1
    return candidate


def diagnose_state_dir(root: Path) -> dict[str, Any]:
    """Diagnose whether Pedacito can write its state directory for `root`.

    Read-only (creates nothing). Returns a structured record naming the exact
    state directory and why it is unwritable, plus concrete writable-copy and
    git-worktree paths/commands that leave the source checkout untouched."""
    root_p = Path(root).expanduser().resolve()
    state = state_dir(root_p)
    writable = True
    reason = ""
    if state.exists():
        if not state.is_dir():
            writable = False
            reason = f"state path {state} exists but is not a directory"
        elif not _dir_writable(state):
            writable = False
            reason = f"state directory {state} is not writable"
    elif not root_p.is_dir():
        writable = False
        reason = f"project directory {root_p} does not exist"
    elif not _dir_writable(root_p):
        writable = False
        reason = (f"project checkout {root_p} is read-only; cannot create "
                  f"state directory {state}")
    copy_path = _suggest_sibling(root_p, "-writable")
    worktree_path = _suggest_sibling(root_p, "-worktree")
    guidance = ""
    if not writable:
        guidance = (
            f"Pedacito needs to write its state directory at {state}, but "
            f"{reason}. Source files in {root_p} were left untouched (no "
            "edits, deletes, or checkpoints were written). "
            "Use a writable copy or git worktree instead:\n"
            f"  - writable copy: cp -a {root_p} {copy_path} && "
            f"chmod -R u+w {copy_path}  (or call "
            f"pedacito.workspace.create_writable_copy({root_p!r}))\n"
            f"  - git worktree: git -C {root_p} worktree add "
            f"{worktree_path} -b pedacito-work\n"
            f"  - then open the writable path with --root {copy_path} "
            f"(or `pdc gui {copy_path}`)."
        )
    return {
        "ok": bool(writable),
        "writable": bool(writable),
        "root": str(root_p),
        "state_dir": str(state),
        "reason": reason,
        "source_preserved": True,
        "copy_path": str(copy_path),
        "worktree_path": str(worktree_path),
        "guidance": guidance,
    }


def read_only_guidance(root: Path, error: str = "") -> str:
    """Human-readable diagnosis + actionable writable-copy/worktree guidance."""
    diag = diagnose_state_dir(root)
    detail = f" ({error})" if error else ""
    if diag.get("guidance"):
        return diag["guidance"] + detail
    return (f"Workspace state for {diag['root']} is writable "
            f"({diag['state_dir']})." + detail)


def _read_only_error(root: Path, error: object = "",
                     action: str = "workspace") -> WorkspaceReadOnlyError:
    diag = diagnose_state_dir(root)
    detail = str(error or diag.get("reason") or "permission denied")
    if not diag.get("guidance"):
        # The directory became unwritable between check and write (or a
        # specific child path failed): still provide the full diagnosis.
        diag["writable"] = False
        diag["ok"] = False
        diag["reason"] = detail
        diag["guidance"] = (
            f"Read-only checkout: {action} could not write under "
            f"{diag['state_dir']} ({detail}). Source files in {diag['root']} "
            "were left untouched. Use a writable copy or git worktree:\n"
            f"  - writable copy: cp -a {diag['root']} {diag['copy_path']} && "
            f"chmod -R u+w {diag['copy_path']}\n"
            f"  - git worktree: git -C {diag['root']} worktree add "
            f"{diag['worktree_path']} -b pedacito-work\n"
            f"  - then open {diag['copy_path']} (or pass --root "
            f"{diag['copy_path']})."
        )
    message = diag["guidance"]
    if detail and detail not in message:
        message = f"Read-only checkout: {action} failed at "
        message += f"{diag['state_dir']} ({detail}).\n" + diag["guidance"]
    return WorkspaceReadOnlyError(root, Path(diag["state_dir"]), message, diag)


def create_writable_copy(root: Path, dest: Path | str | None = None, *,
                         include_git: bool = True) -> Path:
    """Copy a read-only checkout to a writable sibling without touching source.

    The `.pedacito/` runtime state and Python caches are intentionally omitted
    so the new copy gets a fresh, writable workspace."""
    import shutil
    src = Path(root).expanduser().resolve()
    if dest is None:
        target = Path(diagnose_state_dir(src)["copy_path"])
    else:
        target = Path(dest).expanduser()
        if not target.is_absolute():
            target = src.parent / target
        target = target.resolve()
    if target == src or src in target.parents or target in src.parents:
        raise ValueError("writable copy destination must be outside the source")
    if target.exists():
        raise FileExistsError(f"destination already exists: {target}")

    def _ignore(_dir: str, names: list[str]) -> set[str]:
        ignored = {".pedacito", "__pycache__", ".pytest_cache"}
        if not include_git:
            ignored.add(".git")
        return {n for n in names if n in ignored}

    shutil.copytree(src, target, symlinks=True, ignore=_ignore)
    for p in [target, *target.rglob("*")]:
        try:
            if p.is_symlink():
                continue
            mode = p.stat().st_mode
            p.chmod(mode | (0o700 if p.is_dir() else 0o600))
        except OSError:
            pass
    return target


def ensure(root: Path, manage_gitignore: bool = True,
           create_ignore: bool = True, *,
           update_gitignore: bool = False) -> Path:
    """Create .pedacito/ under `root` plus the ignore scaffolding. Idempotent.

    With `manage_gitignore` (the legacy default), Pedacito's runtime artifacts
    are registered in `.git/info/exclude` -- local-only, so a passive project
    open never dirties a tracked `.gitignore` (E-07). The tracked `.gitignore`
    is edited only when `update_gitignore=True` is explicitly passed, or when
    no usable gitdir exists (the legacy scaffolding fallback).

    W005: a read-only source checkout is diagnosed before any write is
    attempted, and the error carries concrete writable-copy/worktree guidance.
    """
    root = Path(root).resolve()
    d = state_dir(root)
    diag = diagnose_state_dir(root)
    if not diag.get("writable"):
        raise _read_only_error(root, diag.get("reason") or "permission denied",
                               action="workspace.ensure")
    # A missing .pedacitoignore / .gitignore is a source-tree write; verify the
    # checkout is writable before creating state so a read-only source stays
    # byte-for-byte untouched and no half-initialized workspace is left behind.
    needs_source_write = create_ignore and not (root / IGNORE_FILE).exists()
    if needs_source_write and not _dir_writable(root):
        raise _read_only_error(
            root, f"project checkout {root} is read-only; cannot create "
                  f"{(root / IGNORE_FILE)}", action="workspace.ensure")
    first_run = not d.exists()
    try:
        d.mkdir(parents=True, exist_ok=True)

        if create_ignore:
            ig = root / IGNORE_FILE
            if not ig.exists():
                ig.write_text(IGNORE_TEMPLATE, encoding="utf-8")
                print(f"  created {ig}", file=sys.stderr)
            elif ".pedacito" not in ig.read_text(encoding="utf-8", errors="replace"):
                with ig.open("a", encoding="utf-8") as fh:
                    fh.write("\n.pedacito/\n")

        if manage_gitignore:
            excluded = _add_to_git_exclude(root)
            if update_gitignore or not excluded:
                _add_to_gitignore(root)
    except (PermissionError, OSError) as exc:
        raise _read_only_error(root, exc, action="workspace.ensure") from exc

    if first_run:
        print(f"  state for this project lives in {d}", file=sys.stderr)
    return d


def _resolve_gitdir(root: Path) -> Path | None:
    """The COMMON gitdir for `root`, or None when it is not a git checkout.

    Handles a `.git` directory and a `.git` worktree pointer file (`gitdir:`
    line); for a linked worktree the `commondir` file points back at the main
    `.git`, which is where `info/exclude` is read from. A bare `.git` directory
    without a HEAD file is not a functioning repository: None (the legacy
    `.gitignore` scaffolding then applies)."""
    dot = root / ".git"
    try:
        if dot.is_dir():
            return dot if (dot / "HEAD").exists() else None
        if dot.is_file():
            text = dot.read_text(encoding="utf-8", errors="replace").strip()
            if not text.startswith("gitdir:"):
                return None
            target = Path(text[len("gitdir:"):].strip())
            if not target.is_absolute():
                target = root / target
            target = target.resolve()
            if not target.is_dir():
                return None
            common = target / "commondir"
            if common.is_file():
                rel = common.read_text(encoding="utf-8",
                                       errors="replace").strip()
                if rel:
                    c = Path(rel)
                    if not c.is_absolute():
                        c = target / rel
                    c = c.resolve()
                    if c.is_dir():
                        return c
            return target
    except OSError:
        return None
    return None


def _add_to_git_exclude(root: Path) -> bool:
    """Register `GIT_EXCLUDE_ENTRIES` in the repo's `.git/info/exclude`.

    Local-only and idempotent: existing entries are never duplicated, and the
    file is updated atomically under the cross-process advisory lock. Returns
    True when every entry is registered afterwards (nothing to do counts)."""
    gitdir = _resolve_gitdir(root)
    if gitdir is None:
        return False
    exclude = gitdir / "info" / "exclude"

    def updater(text: str) -> str:
        present = {
            ln.strip().rstrip("/")
            for ln in text.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        }
        to_add = [e for e in GIT_EXCLUDE_ENTRIES
                  if e.rstrip("/") not in present]
        if not to_add:
            return text
        out = text
        if out and not out.endswith("\n"):
            out += "\n"
        if out:
            out += "\n"
        out += ("# Pedacito runtime artifacts (auto-added; local only, "
                "never committed)\n")
        out += "\n".join(to_add) + "\n"
        return out

    try:
        before = exclude.read_text(encoding="utf-8", errors="replace") \
            if exclude.exists() else ""
        after = atomic_update_text(exclude, updater)
    except (OSError, TimeoutError):
        return False
    if after != before:
        print(f"  registered Pedacito artifacts in {exclude} "
              "(local only; .gitignore untouched)", file=sys.stderr)
    return True


def _add_to_gitignore(root: Path) -> None:
    """Add Pedacito's entries to the project's .gitignore: create it in a git
    checkout that has none, else append the missing entries. Never creates one
    outside a repo."""
    gi = root / ".gitignore"
    if not gi.exists():
        if not (root / ".git").exists():
            return          # not a repo; leave the directory alone
        gi.write_text("# Pedacito\n" + "\n".join(GITIGNORE_ENTRIES) + "\n",
                      encoding="utf-8")
        print(f"  created {gi} with Pedacito entries", file=sys.stderr)
        return

    text = gi.read_text(encoding="utf-8", errors="replace")
    # ".pedacito" and ".pedacito/" count as the same entry
    existing = {
        ln.strip().rstrip("/")
        for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    }
    to_add = [e for e in GITIGNORE_ENTRIES if e.rstrip("/") not in existing]
    if not to_add:
        return

    has_header = any(ln.strip() == "# Pedacito" for ln in text.splitlines())
    with gi.open("a", encoding="utf-8") as fh:
        if text and not text.endswith("\n"):
            fh.write("\n")
        if not has_header:
            if text:
                fh.write("\n")           # blank separator
            fh.write("# Pedacito\n")
        for e in to_add:
            fh.write(f"{e}\n")
    n = len(to_add)
    print(f"  updated {gi} ({n} Pedacito entr"
          f"{'y' if n == 1 else 'ies'} added)", file=sys.stderr)


def new_backup_dir(root: Path, when: str | None = None,
                   unique: bool = False) -> Path:
    """Create and return a timestamped directory under .pedacito/backups/.

    With `unique`, a directory that already holds a snapshot (two runs began
    within the same second) is never reused: the new one gets a `-2`, `-3`
    suffix, so one run's originals cannot merge into another's. Without it the
    stamp's directory is shared on purpose -- every write of one run snapshots
    into the same place, first copy wins.

    The unique claim is ATOMIC (``mkdir(exist_ok=False)``) rather than a
    check-then-create: two processes racing for the same stamp can never both
    reuse (or both skip) one directory, closing the TOCTOU at the old
    ``exists()``-then-``mkdir`` pair (WP-9003 / ARCH-02).
    """
    base = when or stamp()
    d = state_dir(root, BACKUP_DIR, base)
    if not unique:
        d.mkdir(parents=True, exist_ok=True)
        return d
    n = 2
    while True:
        try:
            d.mkdir(parents=True, exist_ok=False)
            return d
        except FileExistsError:
            pass
        # Already exists.  Reuse it only when it is a real, empty directory;
        # otherwise advance to the next suffix.  The atomic mkdir above is the
        # sole claim on the name -- never a pre-check that another process can
        # slip past.
        try:
            empty = d.is_dir() and not any(d.iterdir())
        except OSError:
            empty = False
        if empty:
            return d
        d = state_dir(root, BACKUP_DIR, f"{base}-{n}")
        n += 1


def list_backups(root: Path) -> list[Path]:
    """Backup snapshot directories under .pedacito/backups/, newest first."""
    d = state_dir(root, BACKUP_DIR)
    return sorted((p for p in d.iterdir() if p.is_dir()), reverse=True) if d.exists() else []


def created_files(root: Path, snapshot: Path) -> list[str]:
    """Files the snapshot's run created that still exist (relative paths)."""
    from .fileio import created_manifest
    root = Path(root).resolve()
    try:
        names = created_manifest(snapshot).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for rel in names:
        p = (root / rel).resolve()
        if rel and _is_inside(p, root) and p.is_file():
            out.append(rel)
    return out


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _suppress_undo_effect_capture():
    """A backup restore/delete-created is a reversal, not a new accepted edit."""
    try:
        from .checkpoints import _suppress_effect_capture
        return _suppress_effect_capture()
    except Exception:
        return nullcontext()


def delete_created(root: Path, snapshot: Path, dry_run: bool = False) -> list[str]:
    """Remove the files the snapshot's run created (and directories left
    empty by that). Returns the relative paths removed (or that would be)."""
    root = Path(root).resolve()
    gone = created_files(root, snapshot)
    if dry_run:
        return gone
    with _suppress_undo_effect_capture():
        for rel in gone:
            p = root / rel
            try:
                p.unlink()
            except OSError:
                continue
            parent = p.parent
            while parent != root and _is_inside(parent, root):
                try:
                    parent.rmdir()            # only succeeds when empty
                except OSError:
                    break
                parent = parent.parent
    return gone


def _restore_candidates(root: Path, snapshot: Path) -> list[tuple[str, Path, Path]]:
    """Non-mutating list of (rel, source, destination) a backup restore would
    write, applying the same symlink/containment gates as :func:`restore`."""
    root = Path(root).resolve()
    out: list[tuple[str, Path, Path]] = []
    for src in sorted(snapshot.rglob("*")):
        if not src.is_file() or src.is_symlink():
            # A hand-edited snapshot must not smuggle a link to outside data
            # into the tree (backups themselves store plain file bytes).
            continue
        rel = src.relative_to(snapshot).as_posix()
        # Containment BEFORE the write: a directory (or the file itself) on
        # the destination path may be a symlink aiming outside the project,
        # and copy_file_atomic replaces through links. resolve_safe_path
        # follows them first and refuses the escape.
        try:
            security.resolve_safe_path(root, rel)
        except (security.SecurityError, OSError, ValueError, RuntimeError):
            continue
        out.append((rel, src, root / rel))
    return out


def plan_restore(root: Path, snapshot: Path) -> list[str]:
    """The relative paths :func:`restore` would write, without touching disk."""
    return [rel for rel, _src, _dest in _restore_candidates(root, snapshot)]


def restore(root: Path, snapshot: Path, dry_run: bool = False) -> list[str]:
    """Copy every file in a backup snapshot back over the working tree
    byte-for-byte. Returns the relative paths restored (or that would be, if
    `dry_run`). Files created since the snapshot have no copy in it and are
    left in place unless the caller also runs `delete_created`.

    ``dry_run=True`` traverses the same candidate list and refuses unsafe
    paths exactly like the real restore, but writes nothing, creates no
    directory and performs no cleanup mutation.
    """
    candidates = _restore_candidates(root, snapshot)
    restored = [rel for rel, _src, _dest in candidates]
    if dry_run:
        return restored
    with _suppress_undo_effect_capture():
        for rel, src, dest in candidates:
            # Atomic replacement, never a write into the current inode: a
            # project file may be hardlinked to a ratchet checkpoint or an
            # older backup, and an in-place restore would rewrite both.
            fileio.copy_file_atomic(src, dest)
    return restored


def write_session(root: Path | None, task: str, steps: list[str], reply: str,
                  results, backup: Path | None, when: str | None = None,
                  raw_reply: str | None = None, *,
                  slug: bool | str | None = None) -> Path:
    """Write a Markdown record of one task (request, lookups, reply, edits)
    to `.pedacito/sessions/<timestamp>_<slug>.md` (or `<timestamp>.md` when no
    slug applies), or to the per-user `sessions/global/` folder when `root` is
    None. `raw_reply`, when given, is the reply as the model emitted it, before
    trimming or continuation rounds."""
    d = session_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    auto_when = (when is None) or isinstance(when, _AutoStamp)
    when = when or stamp()
    # Every persisted field passes the secret-only scrubber (WP-9704), so a
    # secret in the task text, a lookup line or the reply never lands in a
    # session file unredacted while the user's own filesystem paths stay
    # readable and searchable locally.
    _scrub = safety.redact_secrets_only
    scrubbed_task = _scrub(task)
    lines = [
        f"# {when}", "", f"**Task:** {scrubbed_task}", "", "## Lookups", "",
        *(f"- {_scrub(s)}" for s in (steps or ["(none)"])),
        "", "## Response", "", _scrub(reply).strip() or "(empty)", "", "## Edits", "",
    ]
    if raw_reply is not None and raw_reply != reply:
        lines += ["", "## Raw reply (as emitted, before parsing/trimming)", "",
                  _scrub(raw_reply).strip() or "(empty)"]
    if results:
        for r in results:
            lines.append(f"- {'applied' if r.ok else 'FAILED'} "
                         f"`{_scrub(str(r.file))}`: {_scrub(str(r.message))}")
    else:
        lines.append("- none")
    if backup is not None and root is not None and backup.exists() \
            and any(backup.rglob("*")):
        lines += ["", f"Originals saved to `{backup.relative_to(root)}`.",
                  f"Restore with `pedacito restore {root} --snapshot {backup.name}`."]
    slug_part = ""
    if isinstance(slug, str):
        from . import session_store
        slug_part = session_store.session_slug(_scrub(slug))
    elif slug is True or (slug is None and auto_when):
        from . import session_store
        slug_part = session_store.session_slug(scrubbed_task)
    stem = f"{when}_{slug_part}" if slug_part else str(when)
    p = d / f"{stem}.md"
    n = 2
    while p.exists():             # two tasks in one second must not overwrite
        p = d / f"{stem}-{n}.md"
        n += 1
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


# ---------------------------------------------------------------- retention
def prune(root: Path, keep_sessions: int = 0, keep_backups: int = 0,
          keep_events: int = 0, log_max_bytes: int = 0,
          dry_run: bool = False) -> dict[str, int]:
    """Delete old sessions, backup snapshots and event files, keeping the
    newest N of each (0 = leave that kind alone), and trim `log.txt` to its
    last `log_max_bytes`. Returns how many of each were (or would be) removed.
    Backups are the undo path: only the oldest beyond the limit go."""
    import shutil
    removed = {"sessions": 0, "backups": 0, "events": 0, "scratch": 0,
               "log_bytes": 0}
    # Spilled tool-output logs are transient: `prune` always clears them.
    scratch = state_dir(root, "scratch")
    if scratch.is_dir():
        for p in scratch.glob("*.log"):
            removed["scratch"] += 1
            if not dry_run:
                p.unlink(missing_ok=True)
        if not dry_run:
            try:
                scratch.rmdir()      # remove only when it is now empty
            except OSError:
                pass
    if keep_sessions > 0:
        d = state_dir(root, SESSION_DIR)
        files = sorted(d.glob("*.md"), reverse=True) if d.is_dir() else []
        for p in files[keep_sessions:]:
            removed["sessions"] += 1
            if not dry_run:
                p.unlink(missing_ok=True)
    if keep_backups > 0:
        for snap in list_backups(root)[keep_backups:]:
            removed["backups"] += 1
            if not dry_run:
                shutil.rmtree(snap, ignore_errors=True)
                try:
                    from .fileio import created_manifest
                    created_manifest(snap).unlink()
                except OSError:
                    pass
    if keep_events > 0:
        from . import events
        removed["events"] = events.prune(
            root, keep_events, current=events.active_path(root),
            dry_run=dry_run)
    if log_max_bytes > 0:
        lp = run_log_path(root)
        try:
            size = lp.stat().st_size
        except OSError:
            size = 0
        if size > log_max_bytes:
            removed["log_bytes"] = size - log_max_bytes
            if not dry_run:
                # Bound the tail read: seek to the last `log_max_bytes` instead
                # of reading the whole (possibly huge) log into memory
                # (WP-9102.6).
                with lp.open("rb") as fh:
                    fh.seek(size - log_max_bytes)
                    data = fh.read()
                nl = data.find(b"\n")
                lp.write_bytes(data[nl + 1:] if nl >= 0 else data)
    return removed


# Content under `.pedacito/` that the user authored rather than Pedacito
# generated. `reset` keeps it when `keep_config` is set.
AUTHORED_DIRS = ("rules", "skills", "prompts")
AUTHORED_FILES = ("instructions.md", "PEDACITO.md", "PEDACEITO.md")
MEMORY_FILE = "memory.md"


def _walk_files(path: Path):
    """Every regular file under `path`, without following symlinks or Windows
    junctions/reparse points, and never resolving outside `path`."""
    if path.is_symlink() or security.is_junction_or_reparse(path):
        return
    if path.is_file():
        yield path
        return
    stack = [path]
    while stack:
        directory = stack.pop()
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            try:
                if not security.safe_tree_path(path, entry):
                    continue
                if entry.is_dir():
                    stack.append(entry)
                elif entry.is_file():
                    yield entry
            except OSError:
                continue


def _find_junction(path: Path):
    """The first Windows junction/reparse point under `path` (including `path`
    itself), else None. Walks with `os.scandir` without following symlinks or
    junctions, so a planted link that points outside the project is detected
    and never traversed (WP-8101 F2)."""
    stack = [path]
    while stack:
        directory = stack.pop()
        if security.is_junction_or_reparse(directory):
            return directory
        try:
            with os.scandir(directory) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            try:
                p = Path(entry.path)
                if security.is_junction_or_reparse(p):
                    return p
                if entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                    stack.append(p)
            except OSError:
                continue
    return None


def reset(root: Path, keep_memory: bool = False,
          keep_config: bool = False, dry_run: bool = False) -> dict:
    """Delete the project's `.pedacito/` runtime state.

    Returns ``{path, removed, kept, files, bytes}`` where `removed`/`kept` are
    top-level entry names. Code and the project's scaffolding files
    (`.pedacito.toml`, `.pedacitoignore`, `.gitignore`) are never touched.
    `keep_memory` preserves `memory.md`; `keep_config` preserves authored
    `rules/`, `skills/`, `prompts/` and instruction files. With `dry_run` the
    counts are reported but nothing is deleted.
    """
    d = state_dir(Path(root))
    keep: set[str] = set()
    if keep_memory:
        keep.add(MEMORY_FILE)
    if keep_config:
        keep.update(AUTHORED_DIRS)
        keep.update(AUTHORED_FILES)
    result = {"path": d, "removed": [], "kept": [], "files": 0, "bytes": 0}
    if d.is_symlink():
        raise OSError(f"refusing to reset {d}: it is a symlink")
    if security.is_junction_or_reparse(d):
        raise OSError(f"refusing to reset {d}: it is a Windows junction/reparse point")
    if not d.is_dir():
        return result
    for p in sorted(d.iterdir()):
        if p.name in keep:
            result["kept"].append(p.name)
            continue
        result["removed"].append(p.name)
        for f in _walk_files(p):
            result["files"] += 1
            try:
                result["bytes"] += f.stat().st_size
            except OSError:
                pass
    if dry_run:
        return result
    import shutil
    # WP-8101 F2: `shutil.rmtree` follows Windows junctions/reparse points
    # (they report is_dir()==True and is_symlink()==False), so a junction
    # planted inside `.pedacito/` would pull the deletion outside the project.
    # Refuse the WHOLE reset before deleting anything, matching `d`'s refusal.
    for name in result["removed"]:
        p = d / name
        if p.is_symlink() or not p.is_dir():
            continue              # a symlink is unlinked, a file is unlinked
        unsafe = _find_junction(p)
        if unsafe is not None:
            raise OSError(
                f"refusing to reset {d}: {unsafe} is a Windows junction/"
                "reparse point inside a directory scheduled for removal")
    for name in result["removed"]:
        p = d / name
        try:
            if p.is_symlink() or p.is_file():
                p.unlink(missing_ok=True)
            elif p.is_dir():
                shutil.rmtree(p)
        except FileNotFoundError:
            pass                  # a concurrent prune took it; nothing to do
    d.mkdir(parents=True, exist_ok=True)
    return result


class ProjectBusy(RuntimeError):
    """Another live pedacito process is writing to this project."""


def _pid_alive_windows(pid: int) -> bool:
    """Existence check that works on Windows. `os.kill(pid, 0)` is not a
    probe there: Windows calls TerminateProcess for every signal except the
    console control events, so checking a live lock holder would kill it."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                     wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    ERROR_ACCESS_DENIED = 5
    STILL_ACTIVE = 259
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # A process we may not inspect still exists (another user's run).
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _pid_state(pid: int) -> str:
    """Process state letter (Linux procfs or macOS/BSD ``ps``), e.g. ``"Z"``
    for a zombie.

    Returns ``""`` when the state is unreadable, so callers never mistake
    "unknown" for "dead"."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(
            encoding="ascii", errors="replace")
    except OSError:
        stat = ""
    if stat:
        try:
            # "pid (comm) state ...": the state follows the parenthesized comm.
            return stat[stat.rfind(")") + 2:].split()[0]
        except IndexError:
            return ""
    if sys.platform == "darwin":
        # macOS has no procfs. A killed child whose live parent has not yet
        # reaped it stays as a zombie: kill(pid, 0) still succeeds, so use
        # ps to distinguish it from a genuinely live process.
        try:
            import subprocess as _sp
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                   "LC_ALL": "C", "LANG": "C"}
            out = _sp.run(["ps", "-o", "stat=", "-p", str(pid)],
                          shell=False, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env,
                          timeout=2.0)
            text = (out.stdout or "").strip()
            return text[0] if text else ""
        except Exception:
            return ""
    return ""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    import os
    if os.name == "nt":
        return _pid_alive_windows(pid)
    # A zombie still answers ``os.kill(pid, 0)`` and keeps its original start
    # time, so a run killed by SIGTERM/SIGINT that its parent has not reaped
    # (a container's PID 1, an IDE terminal, a shell job) would pin run.lock
    # forever. It cannot write anything any more: treat it as dead so the
    # next run self-heals the stale lock.
    if _pid_state(pid) in ("Z", "X", "x"):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# ---------------------------------------------------------- process start time
#
# PID reuse is the failure mode the run lock must survive: a lock file left by
# a crashed run names a pid that the OS later hands to an unrelated process.
# ``_pid_alive`` alone would then declare the lock live forever. Comparing the
# recorded process start time against the current one closes the race (Linux
# /proc/<pid>/stat ticks, Windows GetProcessTimes, macOS ps -o lstart=).

_START_TIME_TOLERANCE = 2.0     # seconds; a live pid with a differing start
                                # time beyond this is a different process


def _process_start_time_windows(pid: int) -> float:
    """Creation time as seconds (100 ns intervals since 1601); 0.0 unknown."""
    import ctypes
    from ctypes import wintypes
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                         wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME)]
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION,
                                      False, pid)
        if not handle:
            return 0.0
        try:
            born = wintypes.FILETIME()
            rest = wintypes.FILETIME()
            if not kernel32.GetProcessTimes(handle, ctypes.byref(born),
                                            ctypes.byref(rest),
                                            ctypes.byref(rest),
                                            ctypes.byref(rest)):
                return 0.0
            return ((born.dwHighDateTime << 32) | born.dwLowDateTime) / 1e7
        finally:
            kernel32.CloseHandle(handle)
    except Exception:                       # pragma: no cover - best effort
        return 0.0


def _process_start_time_ps(pid: int) -> float:
    """macOS / BSD fallback via ``ps -o lstart=`` parsed to an epoch second."""
    import subprocess
    import datetime as _dt
    try:
        # Never pass ambient secrets to the helper ps process.
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "LC_ALL": "C", "LANG": "C"}
        if os.environ.get("TZ"):
            env["TZ"] = os.environ["TZ"]
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)],
                             shell=False, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", env=env,
                             timeout=2.0)
        text = (out.stdout or "").strip()
        if not text:
            return 0.0
        dt = _dt.datetime.strptime(text, "%a %b %d %H:%M:%S %Y")
        return dt.timestamp()
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def _process_start_time(pid: int) -> float:
    """OS process creation time as a comparable float; 0.0 when unavailable.

    The unit differs by platform (seconds-since-boot on Linux, seconds-since-
    1601 on Windows, epoch seconds on macOS) but is always the value a LATER
    ``_process_start_time(pid)`` of the same live process returns unchanged."""
    if pid <= 0:
        return 0.0
    if os.name == "nt":
        return _process_start_time_windows(pid)
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(
            encoding="ascii", errors="replace")
    except OSError:
        return _process_start_time_ps(pid)
    try:
        # "pid (comm) state ppid ...": field 22 (starttime) follows the comm.
        fields = stat[stat.rfind(")") + 2:].split()
        starttime = int(fields[19])
        try:
            hz = float(os.sysconf("SC_CLK_TCK"))
        except (AttributeError, ValueError, OSError):
            hz = 100.0
        if hz <= 0:
            hz = 100.0
        return starttime / hz
    except (ValueError, IndexError, OSError):
        return 0.0


# --------------------------------------------------------------- lockfile v2
#
# `<root>/.pedacito/run.lock` is JSON {"version": 2, pid, start_time,
# owner_token, session_id, mode, created_at}. The reader stays
# backwards-compatible with the v1 single-integer `<pid>\n` format.

# An empty/corrupt lockfile younger than this many seconds is a writer caught
# mid-create (the atomic-link fallback), so it is treated as BUSY, not stale.
_LOCK_GRACE_SECONDS = 2.0
# WP-9004: bounded takeover attempts for the run.lock write loop. The loop
# retries only when the lockfile changes between its two reads; under heavy
# cross-process churn that could spin forever WHILE HOLDING `_cond`, starving
# every in-process acquirer. After this many changed-under-us rounds, fail
# honestly with ProjectBusy instead.
_LOCKFILE_WRITE_ATTEMPTS = 8

# In-process owners, keyed by the canonical identity of the lock's parent
# directory. Every `ProjectLockManager` instance registers here so two
# distinct managers in one process share one view and never evict each other
# through the own-pid stale path.
_IN_PROC_GUARD = threading.Lock()
_IN_PROC_OWNERS: dict[str, set[str]] = {}
# Tokens this process has minted for each root, kept until the root fully
# unlocks so the last owner's release can verify the on-disk lockfile.
_IN_PROC_TOKENS: dict[str, set[str]] = {}

# Per-root serialization for the cross-process ``run.lock`` claim. Writing
# ``run.lock`` fsyncs a temp file and, on contention, probes a foreign pid's
# start time (``/proc`` or ``ps``). None of that may run under
# ``ProjectLockManager._cond`` (which every root's acquire shares), so the
# first-owner claim is serialized per root with its own lock instead
# (WP-9102.6).
_CLAIM_GUARD = threading.Lock()
_CLAIM_LOCKS: dict[str, threading.Lock] = {}


def _claim_lock_for(key: str) -> threading.Lock:
    with _CLAIM_GUARD:
        lock = _CLAIM_LOCKS.get(key)
        if lock is None:
            lock = _CLAIM_LOCKS[key] = threading.Lock()
        return lock


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _norm_path_key(path: Path) -> str:
    """A stable, filesystem-aware normalized identity for a path, safe under
    concurrency (delegates to ``fileio.norm_abs_path_key``)."""
    return fileio.norm_abs_path_key(path)


def _lock_key(path: Path) -> str:
    """Canonical identity of a lock's parent directory, shared across all
    `ProjectLockManager` instances in this process (computed after the parent
    exists; falls back to the normalized resolved path when it cannot).

    WP-9004: some filesystems (Windows shares, certain FUSE mounts) report
    ``st_ino == 0`` for every directory -- a dev:0 key would alias EVERY
    project into one lock. Fall back to the normalized path in that case."""
    try:
        st = path.parent.stat()
        if st.st_ino:
            return f"{st.st_dev}:{st.st_ino}"
    except OSError:
        pass
    return _norm_path_key(path)


def _register_in_process(key: str, token: str) -> None:
    with _IN_PROC_GUARD:
        _IN_PROC_OWNERS.setdefault(key, set()).add(token)
        _IN_PROC_TOKENS.setdefault(key, set()).add(token)


def _unregister_in_process(key: str, token: str) -> None:
    with _IN_PROC_GUARD:
        tokens = _IN_PROC_OWNERS.get(key)
        if tokens is None:
            return
        tokens.discard(token)
        if not tokens:
            del _IN_PROC_OWNERS[key]
        # _IN_PROC_TOKENS[key] is left until _unlink_if_ours clears it, so the
        # release of the last owner can still verify against every minted token.


def _in_process_holds(key: str) -> bool:
    with _IN_PROC_GUARD:
        return bool(_IN_PROC_OWNERS.get(key))


def _lock_path(root) -> Path:
    return state_dir(Path(root)) / "run.lock"


def _read_lockfile(path: Path) -> dict | None:
    """The parsed holder record, or None when missing/unreadable.

    An empty or corrupt lockfile whose mtime is within the grace period is a
    writer caught mid-create, so it is returned as a ``{"version": 0,
    "busy": True}`` marker (BUSY, not stale) to stop a reader from stealing a
    lock that is still being written."""
    try:
        st = path.stat()
    except OSError:
        return None
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and "version" in data:
            return data
    except ValueError:
        pass
    try:
        pid = int(raw.split()[0])
        return {"version": 1, "pid": pid, "start_time": 0.0,
                "owner_token": "", "session_id": "", "mode": "exclusive",
                "created_at": 0.0}
    except (ValueError, IndexError):
        pass
    try:
        age = time.time() - st.st_mtime
    except OSError:
        age = 0.0
    if age < _LOCK_GRACE_SECONDS:
        return {"version": 0, "busy": True, "pid": 0, "start_time": 0.0,
                "owner_token": "", "session_id": "", "mode": "exclusive",
                "created_at": st.st_mtime}
    return None


def _is_stale(holder: dict, my_pid: int, key: str | None = None) -> bool:
    """True when `holder` no longer names a live run and may be taken over.

    A recorded start_time of 0.0 (legacy v1, or an unreadable / mocked pid) is
    tolerated: it never by itself declares the lock stale, so access-denied
    and test doubles cannot be evicted by a false positive. An own-pid holder
    is only stale when NO in-process owner holds that root key -- two
    `ProjectLockManager` instances in one process must not evict each other."""
    if holder.get("version") == 0 or holder.get("busy"):
        return False                     # fresh empty/corrupt: busy, never stale
    pid = _safe_int(holder.get("pid"), 0)
    if pid <= 0:
        return True
    if pid == my_pid:
        return not (key is not None and _in_process_holds(key))
    if not _pid_alive(pid):
        return True
    rec_start = _safe_float(holder.get("start_time"), 0.0)
    if rec_start <= 0.0:
        return False
    cur_start = _process_start_time(pid)
    if cur_start <= 0.0:
        return False
    return abs(rec_start - cur_start) > _START_TIME_TOLERANCE


@dataclass(frozen=True)
class LockOwner:
    """Who holds the run lock: the process, its creation time, and the token
    that must match before ``release`` will unlink the on-disk lockfile."""
    pid: int
    start_time: float
    owner_token: str
    session_id: str
    mode: str                  # "exclusive" | "shared"
    created_at: float


class _InProcOwner:
    __slots__ = ("owner", "thread_id", "refs")

    def __init__(self, owner: LockOwner, thread_id: int):
        self.owner = owner
        self.thread_id = thread_id
        self.refs = 1


class ProjectLockManager:
    """In-process RWLock + cross-process atomic lockfile.

    In-process: multiple `shared` owners coexist; an `exclusive` owner
    conflicts with any other owner. Re-entry is allowed for the same
    `session_id` (when non-empty) or the same thread (when no session is
    given), so a session that nests acquires never deadlocks itself. A
    `shared` owner that re-enters requesting `exclusive` upgrades only when no
    other owner holds the root.

    Cross-process: the first in-process owner writes `<root>/.pedacito/
    run.lock` atomically (hard link, then `O_CREAT | O_EXCL` fallback) and
    every other process fails fast with `ProjectBusy` until it is released or
    detected stale. All `ProjectLockManager` instances in one process share a
    module-level registry, so two managers never evict each other.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._owners: dict[str, list[_InProcOwner]] = {}
        # Roots whose first in-process owner is mid-claim (the cross-process
        # ``run.lock`` write runs OUTSIDE ``_cond``). Reserving the slot under
        # ``_cond`` closes the mutual-exclusion race where two concurrent
        # ``acquire()`` calls both saw ``owners == []`` and both became the
        # first owner (WP-9102.2C).
        self._claiming: set[str] = set()

    # ------------------------------------------------------------- acquire
    def acquire(self, root: Path | str, *, mode: str = "exclusive",
                session_id: str = "", wait_timeout: float = 0.0) -> LockOwner:
        if mode not in ("exclusive", "shared"):
            raise ValueError(f"unknown lock mode {mode!r}")
        path = _lock_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        key = _lock_key(path)
        pid = os.getpid()
        # `_process_start_time` reads /proc or runs `ps`; it must never run
        # under `_cond` (WP-9102.6).
        start = _process_start_time(pid)
        tid = threading.get_ident()
        deadline = (None if wait_timeout <= 0
                    else time.monotonic() + float(wait_timeout))
        first_token: str | None = None
        with self._cond:
            while True:
                owners = self._owners.get(key, [])
                reentry = self._find_reentry(owners, session_id, tid)
                if reentry is not None:
                    if mode == "exclusive" and reentry.owner.mode != "exclusive":
                        # Honor the requested mode on re-entry: upgrade a
                        # shared owner to exclusive only when no OTHER owner
                        # holds this root.
                        if any(o is not reentry for o in owners):
                            reason = self._busy_reason(owners)
                            if deadline is None:
                                raise ProjectBusy(reason)
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise ProjectBusy(reason)
                            self._cond.wait(timeout=min(0.05, remaining))
                            continue
                        reentry.owner = LockOwner(
                            pid, start, reentry.owner.owner_token, session_id,
                            "exclusive", reentry.owner.created_at)
                    reentry.refs += 1
                    return LockOwner(pid, start, reentry.owner.owner_token,
                                     session_id, reentry.owner.mode, time.time())
                if not self._conflicts(owners, mode):
                    token = uuid.uuid4().hex
                    if not owners:
                        if key in self._claiming:
                            # Another thread reserved this root's first-owner
                            # slot but has not registered its owner yet. Wait
                            # for it to finish and re-evaluate: it may conflict
                            # with us, so two racing acquirers can NEVER both
                            # become the first owner (WP-9102.2C).
                            if deadline is None:
                                raise ProjectBusy(
                                    "another pedacito run is claiming this "
                                    "project; wait for it, or delete the "
                                    "run.lock if it is stale")
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise ProjectBusy(
                                    "another pedacito run is claiming this "
                                    "project")
                            self._cond.wait(timeout=min(0.05, remaining))
                            continue
                        # First in-process owner: the cross-process ``run.lock``
                        # write (fsync + a possible stale-takeover ps/proc
                        # probe) must not run under `_cond`. Reserve the claim
                        # so no racing thread takes this same path, record the
                        # token and do the claim below.
                        self._claiming.add(key)
                        first_token = token
                        break
                    owner = LockOwner(pid, start, token, session_id, mode,
                                      time.time())
                    self._owners.setdefault(key, []).append(
                        _InProcOwner(owner, tid))
                    _register_in_process(key, token)
                    return owner
                # A different session/thread holds a conflicting lock.
                reason = self._busy_reason(owners)
                if deadline is None:
                    raise ProjectBusy(reason)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ProjectBusy(reason)
                self._cond.wait(timeout=min(0.05, remaining))

        # First owner: claim the cross-process lockfile OUTSIDE `_cond`,
        # serialized per root so two racing threads cannot both write run.lock.
        token = first_token  # type: ignore[assignment]
        try:
            with _claim_lock_for(key):
                self._write_lockfile(path, pid, start, token, session_id, mode, key)
                with self._cond:
                    owner = LockOwner(pid, start, token, session_id, mode,
                                      time.time())
                    self._owners.setdefault(key, []).append(
                        _InProcOwner(owner, tid))
                    _register_in_process(key, token)
                    return owner
        finally:
            # Always release the reserved claim slot and wake anyone waiting on
            # it, whether the claim succeeded or the lockfile write failed.
            with self._cond:
                self._claiming.discard(key)
                self._cond.notify_all()

    def _find_reentry(self, owners, session_id: str, tid: int):
        for o in owners:
            if session_id and o.owner.session_id == session_id:
                return o
            if not session_id and not o.owner.session_id \
                    and o.thread_id == tid:
                return o
        return None

    @staticmethod
    def _conflicts(owners, mode: str) -> bool:
        if not owners:
            return False
        if mode == "exclusive":
            return True
        return any(o.owner.mode == "exclusive" for o in owners)

    @staticmethod
    def _busy_reason(owners) -> str:
        names = sorted({o.owner.session_id or f"pid {o.owner.pid}"
                        for o in owners})
        return (f"another pedacito run is using this project "
                f"({', '.join(names)}); wait for it, or delete the run.lock "
                f"if it is stale")

    def _write_lockfile(self, path, pid, start, token, session_id, mode, key):
        payload = json.dumps({"version": 2, "pid": pid, "start_time": start,
                              "owner_token": token, "session_id": session_id,
                              "mode": mode, "created_at": time.time()})
        data = payload.encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f"run.lock.{pid}.{token}.tmp"
        attempts = 0
        while True:
            attempts += 1
            if attempts > _LOCKFILE_WRITE_ATTEMPTS:
                raise ProjectBusy(
                    f"run lock {path} keeps changing under concurrent writers; "
                    f"wait for them, or delete it if it is stale")
            try:
                with open(tmp, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError as exc:
                raise RuntimeError(
                    f"could not acquire run lock {path}: {exc}") from exc
            acquired = False
            try:
                try:
                    # Atomic hard link: fails with FileExistsError if run.lock
                    # exists, so a reader NEVER sees an empty run.lock.
                    os.link(tmp, path)
                    acquired = True
                except FileExistsError:
                    acquired = False
                except OSError:
                    # Filesystem without hard links: O_CREAT | O_EXCL with an
                    # immediate write; the reader's grace period covers the
                    # tiny window before the write lands.
                    try:
                        fd = os.open(
                            path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                    except FileExistsError:
                        acquired = False
                    except OSError as exc:
                        raise RuntimeError(
                            f"could not acquire run lock {path}: {exc}") from exc
                    else:
                        try:
                            os.write(fd, data)
                        finally:
                            os.close(fd)
                        acquired = True
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            if acquired:
                return
            # `run.lock` already exists: take it over only when genuinely stale.
            holder = _read_lockfile(path)
            # An own-pid lockfile held by ANOTHER `ProjectLockManager` in this
            # process (the in-process registry is shared across managers, but
            # each manager's `_owners` is not) is a genuine conflict, not
            # "already ours": `_is_stale` reports own-pid holders as non-stale
            # whenever any in-process owner holds the key, so the check below
            # raises `ProjectBusy` instead of silently sharing or stealing it.
            if holder is not None and not _is_stale(holder, pid, key):
                raise ProjectBusy(
                    f"another pedacito run (pid {holder.get('pid')}) is using "
                    f"this project; wait for it, or delete {path} if it is stale")
            # Re-read immediately before unlinking so we never delete a lock
            # another process created in the meantime.
            before = _read_lockfile(path)
            if before != holder:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise RuntimeError(
                    f"could not replace stale run lock {path}: {exc}") from exc

    # -------------------------------------------------------------- release
    def release(self, root: Path | str, owner: LockOwner | None = None) -> None:
        path = _lock_path(root)
        key = _lock_key(path)
        with self._cond:
            owners = self._owners.get(key, [])
            if not owners:
                return
            target = self._find_target(owners, owner)
            if target is None:
                return
            target.refs -= 1
            if target.refs > 0:
                self._cond.notify_all()
                return
            owners.remove(target)
            _unregister_in_process(key, target.owner.owner_token)
            if not owners:
                del self._owners[key]
            self._cond.notify_all()
            if not owners:
                self._unlink_if_ours(path, key)

    def _find_target(self, owners, owner):
        if owner is not None:
            for o in owners:
                if o.owner.owner_token == owner.owner_token:
                    return o
            if owner.session_id:
                for o in owners:
                    if o.owner.session_id == owner.session_id:
                        return o
            return None
        tid = threading.get_ident()
        for o in owners:
            if o.thread_id == tid:
                return o
        return None

    def _unlink_if_ours(self, path, key) -> None:
        """Unlink the lockfile only when no in-process owner still holds this
        root (across every manager) and the on-disk record belongs to one of
        this process's owners (pid match, token match) -- a file another
        process took over is never ours to remove."""
        if _in_process_holds(key):
            return
        holder = _read_lockfile(path)
        try:
            if holder is None:
                return
            version = _safe_int(holder.get("version"), 1) or 1
            do_unlink = False
            if version == 1:
                do_unlink = _safe_int(holder.get("pid"), 0) == os.getpid()
            elif version == 0:
                do_unlink = False                 # busy marker: never ours yet
            else:
                with _IN_PROC_GUARD:
                    minted = set(_IN_PROC_TOKENS.get(key, ()))
                do_unlink = (
                    _safe_int(holder.get("pid"), 0) == os.getpid()
                    and str(holder.get("owner_token", "")) in minted)
            if do_unlink:
                try:
                    path.unlink()
                except OSError:
                    pass
        finally:
            with _IN_PROC_GUARD:
                _IN_PROC_TOKENS.pop(key, None)

    # ------------------------------------------------------------- queries
    def active_owners(self, root: Path | str) -> list[LockOwner]:
        path = _lock_path(root)
        key = _lock_key(path)
        with self._cond:
            owners = [o.owner for o in self._owners.get(key, [])]
        if owners:
            return owners
        holder = _read_lockfile(path)
        if holder is None or holder.get("version") == 0 or holder.get("busy"):
            return []
        return [LockOwner(_safe_int(holder.get("pid"), 0),
                          _safe_float(holder.get("start_time"), 0.0),
                          str(holder.get("owner_token", "")),
                          str(holder.get("session_id", "")),
                          str(holder.get("mode", "exclusive")),
                          _safe_float(holder.get("created_at"), 0.0))]

    def is_locked(self, root: Path | str) -> bool:
        path = _lock_path(root)
        key = _lock_key(path)
        with self._cond:
            if self._owners.get(key):
                return True
        holder = _read_lockfile(path)
        return holder is not None and not _is_stale(holder, os.getpid(), key)


# Process-default manager and the legacy module-level helpers. `acquire_lock`
# keeps its historical Path return value so existing callers keep working;
# the per-thread release bookkeeping lives in a thread-local stack.
_DEFAULT_LOCK_MANAGER = ProjectLockManager()
_LOCK_TLS = threading.local()


def acquire_lock(root, *, mode: str = "exclusive", session_id: str = "",
                 wait_timeout: float = 0.0, return_owner: bool = False):
    """Claim `<root>/.pedacito/run.lock` for this process (see
    `ProjectLockManager`). Two different threads or sessions cannot both hold
    an exclusive lock: the second raises `ProjectBusy` (or waits when
    `wait_timeout > 0`). Returns the lock file path for backwards
    compatibility (the explicit `LockOwner` token instead when `return_owner`
    is set, so a different thread -- e.g. the HTTP handler releasing a worker's
    lock on Force Stop -- can later release this exact owner); a stale lock
    (dead pid, or a live pid whose creation time no longer matches) is taken
    over."""
    path = _lock_path(root)
    try:
        owner = _DEFAULT_LOCK_MANAGER.acquire(
            root, mode=mode, session_id=session_id, wait_timeout=wait_timeout)
    except (OSError, RuntimeError) as exc:
        diag = diagnose_state_dir(Path(root))
        if (not diag.get("writable")
                or isinstance(exc, PermissionError)
                or "Permission denied" in str(exc)
                or "Read-only file system" in str(exc)):
            raise _read_only_error(root, exc, action="workspace.acquire_lock") \
                from exc
        raise
    held = getattr(_LOCK_TLS, "owners", None)
    if held is None:
        held = {}
        _LOCK_TLS.owners = held
    # WP-9004: the same normalized key as the manager -- a raw resolve() can
    # carry the Windows \\?\ prefix (or differ in case) and split one lock
    # into two TLS entries, leaking the release.
    key = _norm_path_key(path)
    held.setdefault(key, []).append(owner)
    return owner if return_owner else path


def release_lock(root, owner: LockOwner | None = None) -> None:
    """Release this thread's most recent `acquire_lock` on `root`, or the
    explicit `owner` token when given (so a different thread can release a
    worker's lock cleanly). With an explicit token, the manager releases that
    exact owner and the thread-local stack is left untouched."""
    if owner is not None:
        _DEFAULT_LOCK_MANAGER.release(root, owner)
        return
    path = _lock_path(root)
    key = _norm_path_key(path)
    held = getattr(_LOCK_TLS, "owners", {})
    owners = held.get(key, [])
    if not owners:
        return
    owner = owners.pop()
    if not owners:
        del held[key]
    _DEFAULT_LOCK_MANAGER.release(root, owner)


@contextmanager
def recovery_lock(root: Path | str):
    """A cross-process project write claim for a destructive maintenance or
    recovery action (SS3.7).

    The project run lock is a *cross-process* claim (``run.lock``), not a
    thread-only lock, so a recovery or GC running in another process is blocked
    for the whole operation. Raises :class:`ProjectBusy` when another live run
    holds the project; the caller maps that to a refusal, never a takeover.
    """
    acquire_lock(root, mode="exclusive")
    try:
        yield
    finally:
        release_lock(root)


# --------------------------------------------------------- atomic state files
#
# Shared project-state files are read-modify-written by concurrent sessions;
# doing that without a per-path lock loses updates (two writers both read the
# old value, each add a different entry, and the later write clobbers the
# earlier). `atomic_update_json` / `atomic_update_text` serialise the whole
# read-modify-write under one lock and commit through `fileio.write_bytes`
# (temp file + rename), so no update is lost and no inode is ever truncated.
#
# WP-9004: the per-path `threading.Lock` only serialises THIS process. Two
# pedacito processes (CLI + GUI daemon, two tabs' jobs) still raced the same
# summaries.json / state file. Each read-modify-write now also holds a
# cross-process advisory lock on `<path>.lock` (fcntl.flock on POSIX,
# msvcrt.locking on Windows) for its whole duration.

_FILE_LOCKS_GUARD = threading.Lock()


class _FileLockObj:
    """A weak-referenceable wrapper around a `threading.Lock`.

    Raw `threading.Lock` (and its `_thread.lock` core) is not weak-referenceable
    in CPython, so `_FILE_LOCKS` cannot be a `WeakValueDictionary` over raw
    locks. This tiny wrapper exposes the same `acquire`/`release`/`__enter__`/
    `__exit__`/`locked` surface the atomic read-modify-write helpers need, while
    remaining weak-referenceable so an unused temp path's lock is garbage
    collected instead of living for the process lifetime (ARCH-23)."""

    __slots__ = ("_lock", "__weakref__")

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def acquire(self, *args, **kwargs):
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        return self._lock.release()

    def __enter__(self):
        self._lock.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._lock.release()
        return False

    @property
    def locked(self) -> bool:
        return self._lock.locked()


# Per-path threading.Lock, weak-valued so locks for paths no longer in use are
# reclaimed. While a lock is held, the holder keeps a strong reference (the
# `with` statement's manager), so the weak entry stays alive and concurrent
# callers still resolve the SAME lock for the SAME path.
_FILE_LOCKS: "weakref.WeakValueDictionary[str, _FileLockObj]" = \
    weakref.WeakValueDictionary()

# Transient PermissionError (Windows sharing violation) retry budget for the
# atomic read-modify-write helpers: retry with bounded backoff rather than
# silently clobbering the file with `default()`.
_ATOMIC_RETRIES = 5
_ATOMIC_RETRY_BASE = 0.02


def _file_lock(path: Path) -> _FileLockObj:
    key = _norm_path_key(path)
    with _FILE_LOCKS_GUARD:
        lock = _FILE_LOCKS.get(key)
        if lock is None:
            lock = _FileLockObj()
            _FILE_LOCKS[key] = lock
        return lock


# Cross-process advisory locking (WP-9004). Pure stdlib, both platforms:
# POSIX flock on an open descriptor; Windows msvcrt.locking on byte 0.
if os.name == "nt":
    import msvcrt

    def _try_advisory_lock(fh) -> None:
        if os.fstat(fh.fileno()).st_size == 0:
            fh.write(b"\0")
            fh.flush()
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)

    def _advisory_unlock(fh) -> None:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_advisory_lock(fh) -> None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _advisory_unlock(fh) -> None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

_ADVISORY_LOCK_TIMEOUT = 5.0
_ADVISORY_LOCK_POLL = 0.02


@contextmanager
def _advisory_file_lock(path: Path):
    """Hold a cross-process advisory lock on ``<path>.lock`` for the block.

    The lock file is created next to the target and deliberately left behind
    (unlinking an advisory lock file races the next locker). Waits up to
    `_ADVISORY_LOCK_TIMEOUT` for a contended lock, then raises TimeoutError
    rather than proceeding into a lost update. When the lock file cannot be
    created/opened at all (exotic filesystem), degrades to the in-process
    lock only -- the write itself would fail on such a filesystem anyway."""
    lock_path = Path(str(path) + ".lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+b")
    except OSError:
        yield
        return
    try:
        deadline = None
        while True:
            try:
                _try_advisory_lock(fh)
                break
            except OSError:
                now = time.monotonic()
                if deadline is None:
                    deadline = now + _ADVISORY_LOCK_TIMEOUT
                elif now >= deadline:
                    raise TimeoutError(
                        f"timed out waiting for the cross-process lock on "
                        f"{path}") from None
                time.sleep(_ADVISORY_LOCK_POLL)
        try:
            yield
        finally:
            try:
                _advisory_unlock(fh)
            except OSError:
                pass
    finally:
        fh.close()


def cleanup_empty_lock_file(target: Path | str) -> bool:
    """Remove a zero-byte ``<target>.lock`` advisory-lock sidecar.

    Called at quiescent points (a finished Auto run, a checkpoint restore or
    a completed memory save) so the empty lock files left behind by
    ``atomic_update_text`` / ``atomic_update_json`` do not linger as stale
    workspace artifacts. Only regular zero-byte files are removed; a lock
    held by another writer is left untouched.
    """
    lock_path = Path(str(target) + ".lock")
    try:
        st = lock_path.lstat()
    except OSError:
        return False
    import stat as _stat
    if not _stat.S_ISREG(st.st_mode) or st.st_size != 0:
        return False
    try:
        lock_path.unlink()
        return True
    except OSError:
        return False


def _read_text_retry(p: Path) -> str:
    """Read `p`, retrying transient `PermissionError` (a Windows sharing
    violation) with bounded backoff. Raises `FileNotFoundError` when the file
    is absent and the last `PermissionError` when it stays locked, so callers
    never overwrite a file that is merely busy with `default()`."""
    delay = _ATOMIC_RETRY_BASE
    last_perm: PermissionError | None = None
    for _ in range(_ATOMIC_RETRIES):
        try:
            return p.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise
        except PermissionError as exc:
            last_perm = exc
            time.sleep(delay)
            delay = min(delay * 2, 0.5)
    assert last_perm is not None
    raise last_perm


def atomic_update_json(
    path: Path,
    updater: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    default: Callable[[], dict[str, Any]] = dict,
    root: Path | None = None,
    compact: bool = False,
) -> dict[str, Any]:
    """Atomically read-modify-write a JSON file, returning the new dict.

    Serialised against sibling threads (per-path lock) AND other processes
    (advisory lock on ``<path>.lock``) for the whole read-modify-write."""
    p = Path(path)
    with _file_lock(p), _advisory_file_lock(p):
        try:
            text = _read_text_retry(p)
        except FileNotFoundError:
            data = default()
        else:
            try:
                data = json.loads(text)
            except ValueError:
                data = default()
        if not isinstance(data, dict):
            data = default()
        data = updater(data)
        if not isinstance(data, dict):
            raise TypeError("atomic_update_json updater must return a dict")
        p.parent.mkdir(parents=True, exist_ok=True)
        if compact:
            payload = json.dumps(data, separators=(",", ":"))
        else:
            payload = json.dumps(data, indent=1, sort_keys=True)
        fileio.write_bytes(p, payload.encode("utf-8"))
        return data


def atomic_update_text(
    path: Path,
    updater: Callable[[str], str],
    *,
    root: Path | None = None,
) -> str:
    """Atomically read-modify-write a text file, returning the new text.

    Serialised against sibling threads (per-path lock) AND other processes
    (advisory lock on ``<path>.lock``) for the whole read-modify-write.

    A no-op fast path (WP-9102.6): when the updater leaves the content
    unchanged, the file is not rewritten, no temp file is created, and the
    ``<path>.lock`` file is not touched, so an idempotent caller (e.g. the
    ``.git/info/exclude`` registration on every ``open_project``) no longer
    rewrites the file or its mtime.
    """
    p = Path(path)
    with _file_lock(p):
        try:
            before = _read_text_retry(p)
        except FileNotFoundError:
            before = ""
        new = updater(before)
        if not isinstance(new, str):
            raise TypeError("atomic_update_text updater must return a str")
        if new == before and p.exists():
            return new
    with _file_lock(p), _advisory_file_lock(p):
        try:
            text = _read_text_retry(p)
        except FileNotFoundError:
            text = ""
        # Reuse the fast-path result when the file did not change in the gap
        # between the two reads; otherwise re-run the updater against the
        # latest content. This keeps impure updaters (a count captured in a
        # closure) from double-counting while preserving the no-op fast path.
        if text == before:
            final = new
        else:
            final = updater(text)
            if not isinstance(final, str):
                raise TypeError("atomic_update_text updater must return a str")
        p.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(p, final.encode("utf-8"))
        return final


# ------------------------------------------------------- maintenance lifecycle
#
# `prune` / `reset` / `update` / `restore` / `undo` / `checkout` are
# destructive enough that they must refuse while another session is actively
# writing the project. The daemon (WP-4006) and the CLI both call
# `check_maintenance_safe`; a daemon that tracks live sessions registers a
# quiesce hook here so maintenance drains before it proceeds.

_QUIESCE_HOOKS: list[Callable[[Path, str], Any]] = []
_QUIESCE_LOCK = threading.Lock()


def register_quiesce_hook(hook) -> None:
    """Register `hook(root, action)` returning active session ids (or any
    truthy "active" description); maintenance waits for it to go idle."""
    with _QUIESCE_LOCK:
        if hook not in _QUIESCE_HOOKS:
            _QUIESCE_HOOKS.append(hook)


def unregister_quiesce_hook(hook) -> None:
    with _QUIESCE_LOCK:
        if hook in _QUIESCE_HOOKS:
            _QUIESCE_HOOKS.remove(hook)


def _hook_active_sessions(result) -> list[str]:
    if result is None or result is False:
        return []
    if isinstance(result, str):
        return [result] if result.strip() else []
    if isinstance(result, (list, tuple, set)):
        return [str(s) for s in result if s]
    if isinstance(result, dict):
        active = result.get("active") or result.get("sessions") or []
        if isinstance(active, (list, tuple, set)):
            return [str(s) for s in active if s]
        if active:
            return [str(active)]
        return []
    return [str(result)] if result else []


def check_maintenance_safe(
    root: Path | str,
    *,
    action: str = "",
    drain_timeout: float = 0.0,
    force: bool = False,
) -> tuple[bool, str]:
    """`(ok, reason)` for whether a destructive maintenance action may run.

    `ok` is False while a registered quiesce hook reports active sessions or
    the project run lock is held by another live run. `drain_timeout > 0`
    polls until the sessions drain or the deadline passes; `force` always
    answers `(True, "")`.
    """
    if force:
        return True, ""
    root = Path(root)
    deadline = (None if drain_timeout <= 0
                else time.monotonic() + float(drain_timeout))
    while True:
        reason = _maintenance_unsafe_reason(root, action)
        if reason == "":
            return True, ""
        if deadline is None or time.monotonic() >= deadline:
            return False, reason
        time.sleep(min(0.1, deadline - time.monotonic()))


def _maintenance_unsafe_reason(root: Path, action: str) -> str:
    verb = action or "maintain"
    with _QUIESCE_LOCK:
        hooks = list(_QUIESCE_HOOKS)
    for hook in hooks:
        try:
            result = hook(root, action)
        except Exception as exc:
            # Fail CLOSED: a safety hook that raises must not be ignored.
            return (f"cannot {verb} now: a safety hook failed "
                    f"({type(exc).__name__}: {exc})")
        active = _hook_active_sessions(result)
        if active:
            return (f"cannot {verb} now: {len(active)} active session(s) "
                    f"({', '.join(active[:4])})")
    if _DEFAULT_LOCK_MANAGER.is_locked(root):
        return f"cannot {verb} now: another pedacito run is using this project"
    # D15: a daemon in a separate process may hold live sessions for this
    # root. Ask it to quiesce over loopback with a short timeout. When no
    # daemon is running (the offline default) this is a cheap missing-file
    # read and the maintenance action proceeds immediately.
    try:
        from . import daemon as daemon_mod
        info = daemon_mod.read_daemon_info()
    except Exception as exc:
        return (f"cannot {verb} now: daemon discovery failed "
                f"({type(exc).__name__}: {exc})")
    if info is None:
        return ""
    try:
        pid = _safe_int(info.get("pid"), 0)
    except (TypeError, ValueError):
        pid = 0
    if pid <= 0 or pid == os.getpid():
        return ""                # our own daemon, or no valid pid: allow
    try:
        status, body = daemon_mod.daemon_request(
            "POST", "/v1/quiesce",
            {"root": str(root), "timeout_s": 0.2}, timeout=1.0)
    except Exception as exc:
        return (f"cannot {verb} now: daemon unreachable "
                f"({type(exc).__name__}: {exc})")
    if status == 0:
        # No daemon running / connection refused (stale discovery): allow.
        return ""
    if status == 200 and body.get("ok") is True:
        return ""
    if status == 200 and body.get("ok") is False:
        reason = str(body.get("reason") or "daemon sessions are active")
        return f"cannot {verb} now: {reason}"
    # A live daemon answered with a non-200 / error: fail closed.
    reason = str(body.get("error") or body.get("reason")
                 or f"daemon returned {status}")
    return f"cannot {verb} now: {reason}"


# ------------------------------------------- static monorepo package discovery
#
# WP-9303: Detect pnpm (`pnpm-workspace.yaml` + `package.json`), nx (`nx.json`
# + `project.json`), and turbo (`turbo.json` + `package.json` workspaces)
# packages purely statically by reading YAML/JSON manifests. Never executes repo
# code, never imports JS/TS config files, and never spawns package managers.

_MONOREPO_SKIP_DIRS = frozenset({
    ".git",
    ".pedacito",
    ".hg",
    ".svn",
    "node_modules",
    ".pnpm-store",
    ".nx",
    ".turbo",
    ".next",
    ".nuxt",
    ".output",
    "dist",
    "build",
    "out",
    "coverage",
    "__pycache__",
    ".pytest_cache",
    ".venv",
    "venv",
})
_MAX_MONOREPO_MANIFEST_BYTES = 1_048_576
_MAX_MONOREPO_SCAN_DIRS = 5000
_YAML_TAG_RE = re.compile(r"^(?:!!|!<|![A-Za-z0-9_.-]+(?:\s|$))")


def _safe_read_manifest_text(root_resolved: Path, target: Path) -> str | None:
    """Read a bounded manifest inside `root_resolved`, refusing symlinks/escapes."""
    try:
        if target.is_symlink() or security.is_junction_or_reparse(target):
            return None
        resolved = security.resolve_safe_path(root_resolved, target)
        if not resolved.is_file():
            return None
        with resolved.open("rb") as fh:
            raw = fh.read(_MAX_MONOREPO_MANIFEST_BYTES + 1)
        if len(raw) > _MAX_MONOREPO_MANIFEST_BYTES or b"\x00" in raw[:4096]:
            return None
        return raw.decode("utf-8-sig", errors="replace")
    except (security.SecurityError, OSError, ValueError, RuntimeError):
        return None


def _safe_load_json_manifest(root_resolved: Path, target: Path) -> dict[str, Any] | None:
    text = _safe_read_manifest_text(root_resolved, target)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _strip_yaml_inline_comment(val: str) -> str:
    """Strip unquoted `# ...` trailing YAML comments and unquote scalar strings."""
    s = val.strip()
    if not s:
        return ""
    if s[0] in ("'", '"'):
        q = s[0]
        buf: list[str] = []
        i = 1
        while i < len(s):
            ch = s[i]
            if q == '"' and ch == "\\" and i + 1 < len(s):
                buf.append(s[i + 1])
                i += 2
                continue
            if ch == q:
                if q == "'" and i + 1 < len(s) and s[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                return "".join(buf)
            buf.append(ch)
            i += 1
        return "".join(buf)
    if _YAML_TAG_RE.match(s):
        return ""
    hash_idx = s.find(" #")
    if hash_idx >= 0:
        s = s[:hash_idx].rstrip()
    elif s.startswith("#"):
        return ""
    return s.strip()


def _parse_pnpm_workspace_yaml(text: str) -> list[str]:
    """Pure-Python static parser for `pnpm-workspace.yaml` `packages:` entries.

    Extracts only plain string patterns from the top-level `packages` sequence
    (block or flow syntax). Rejects YAML tags and never executes code.
    """
    patterns: list[str] = []
    in_packages = False
    packages_indent = -1
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" \t"))
        if not in_packages:
            if indent == 0 and stripped.startswith("packages:"):
                rest = stripped[len("packages:"):].strip()
                if rest.startswith("#") or not rest:
                    in_packages = True
                    packages_indent = indent
                    continue
                if rest.startswith("[") and "]" in rest:
                    inner = rest[1:rest.index("]")]
                    for item in inner.split(","):
                        val = _strip_yaml_inline_comment(item)
                        if val:
                            patterns.append(val)
                    break
            continue
        if indent <= packages_indent and not stripped.startswith("-"):
            break
        if stripped.startswith("-"):
            item_raw = stripped[1:].strip()
            if item_raw.startswith("[") or item_raw.startswith("{"):
                continue
            val = _strip_yaml_inline_comment(item_raw)
            if val:
                patterns.append(val)
    return patterns


def _normalize_workspace_pattern(pattern: str) -> tuple[bool, str] | None:
    """Return `(is_negation, normalized_glob)` or None when invalid/unsafe."""
    s = str(pattern or "").strip().replace("\\", "/")
    if not s:
        return None
    neg = False
    if s.startswith("!"):
        neg = True
        s = s[1:].strip()
    while s.startswith("./"):
        s = s[2:]
    s = s.strip("/")
    if not s or s.startswith("/") or ".." in s.split("/"):
        return None
    return neg, s


def _compile_workspace_glob(pattern: str) -> re.Pattern[str] | None:
    """Compile a relative workspace glob (`*`, `**`, `?`) into an anchored regex."""
    parts: list[str] = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    parts.append("(?:.+/)?")
                    i += 3
                    continue
                if i > 0 and pattern[i - 1] == "/":
                    parts.append(".+")
                else:
                    parts.append(".*")
                i += 2
                continue
            parts.append("[^/]*")
            i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    try:
        return re.compile("".join(parts))
    except re.error:
        return None


def _scan_workspace_subdirs(root_resolved: Path) -> list[str]:
    """Bounded, symlink-safe list of relative POSIX subdirs under `root_resolved`."""
    dirs: list[str] = []
    stack: list[tuple[Path, str]] = [(root_resolved, "")]
    while stack and len(dirs) < _MAX_MONOREPO_SCAN_DIRS:
        cur_dir, cur_rel = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name in _MONOREPO_SKIP_DIRS or name.startswith(".git"):
                continue
            try:
                if entry.is_symlink():
                    continue
                p = Path(entry.path)
                if security.is_junction_or_reparse(p):
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if not security.safe_tree_path(root_resolved, p):
                    continue
            except OSError:
                continue
            rel = f"{cur_rel}/{name}" if cur_rel else name
            dirs.append(rel)
            if len(dirs) >= _MAX_MONOREPO_SCAN_DIRS:
                break
            stack.append((p, rel))
    return dirs


def _match_workspace_patterns(
    all_subdirs: list[str], patterns: list[str]
) -> list[str]:
    """Filter `all_subdirs` by positive and negative workspace glob patterns."""
    positives: list[re.Pattern[str]] = []
    negatives: list[re.Pattern[str]] = []
    for raw in patterns:
        norm = _normalize_workspace_pattern(raw)
        if norm is None:
            continue
        is_neg, pat = norm
        compiled = _compile_workspace_glob(pat)
        if compiled is None:
            continue
        if is_neg:
            negatives.append(compiled)
        else:
            positives.append(compiled)
    if not positives:
        return []
    matched: list[str] = []
    for rel in all_subdirs:
        if any(rx.match(rel) for rx in positives) and not any(
            rx.match(rel) for rx in negatives
        ):
            matched.append(rel)
    return matched


def _package_json_workspaces(pkg_data: dict[str, Any] | None) -> list[str]:
    if not isinstance(pkg_data, dict):
        return []
    ws = pkg_data.get("workspaces")
    if isinstance(ws, list):
        return [x for x in ws if isinstance(x, str) and x.strip()]
    if isinstance(ws, dict):
        pkgs = ws.get("packages")
        if isinstance(pkgs, list):
            return [x for x in pkgs if isinstance(x, str) and x.strip()]
    return []


def discover_monorepo_packages(root: Path | str | None) -> dict[str, Any]:
    """Statically discover monorepo packages for pnpm, nx, and turbo workspaces.

    Detects:
      - ``pnpm``: ``pnpm-workspace.yaml`` (or ``.yml``) + ``package.json``
      - ``nx``: ``nx.json`` + ``project.json``
      - ``turbo``: ``turbo.json`` + ``package.json`` ``workspaces``

    Purely static: parses only YAML/JSON files with path-containment checks
    and never executes repository code or spawns package managers.
    """
    empty = {"tools": [], "packages": [], "workspaces": []}
    if root is None:
        return empty
    try:
        root_resolved = Path(root).expanduser().resolve()
    except OSError:
        return empty
    if not root_resolved.is_dir():
        return empty

    pnpm_yaml: Path | None = None
    for cand_name in ("pnpm-workspace.yaml", "pnpm-workspace.yml"):
        cand = root_resolved / cand_name
        if cand.is_file() and not cand.is_symlink():
            pnpm_yaml = cand
            break
    root_pkg_path = root_resolved / "package.json"
    root_pkg = _safe_load_json_manifest(root_resolved, root_pkg_path)
    nx_cfg_path = root_resolved / "nx.json"
    nx_cfg = _safe_load_json_manifest(root_resolved, nx_cfg_path)
    turbo_cfg_path = root_resolved / "turbo.json"
    turbo_cfg = _safe_load_json_manifest(root_resolved, turbo_cfg_path)

    has_pnpm = pnpm_yaml is not None
    has_nx = nx_cfg is not None
    turbo_patterns = _package_json_workspaces(root_pkg) if turbo_cfg is not None else []
    has_turbo = turbo_cfg is not None and root_pkg is not None and bool(turbo_patterns)

    if not (has_pnpm or has_nx or has_turbo):
        return empty

    all_subdirs = _scan_workspace_subdirs(root_resolved)
    merged: dict[str, dict[str, Any]] = {}
    tools_found: set[str] = set()
    workspaces_seen: list[str] = []

    def _record_package(
        rel_dir: str,
        tool: str,
        manifest_rel: str,
        *,
        name: str = "",
        kind: str = "package",
        private: bool = False,
        version: str = "",
        tags: list[str] | None = None,
    ) -> None:
        existing = merged.get(rel_dir)
        if existing is None:
            merged[rel_dir] = {
                "name": name or Path(rel_dir).name or rel_dir,
                "path": rel_dir,
                "tool": tool,
                "tools": [tool],
                "kind": kind or "package",
                "manifest": manifest_rel,
                "manifests": [manifest_rel],
                "private": bool(private),
                "version": version,
                "tags": list(tags or []),
            }
            return
        if tool not in existing["tools"]:
            existing["tools"].append(tool)
            existing["tools"].sort()
        if manifest_rel not in existing["manifests"]:
            existing["manifests"].append(manifest_rel)
            existing["manifests"].sort()
        if name and existing["name"] == (Path(rel_dir).name or rel_dir):
            existing["name"] = name
        if kind and kind != "package" and existing["kind"] == "package":
            existing["kind"] = kind
        if private:
            existing["private"] = True
        if version and not existing["version"]:
            existing["version"] = version
        if tags:
            seen_tags = set(existing["tags"])
            for t in tags:
                if t not in seen_tags:
                    existing["tags"].append(t)
                    seen_tags.add(t)

    # 1. pnpm (pnpm-workspace.yaml + package.json)
    if has_pnpm and pnpm_yaml is not None:
        yaml_text = _safe_read_manifest_text(root_resolved, pnpm_yaml)
        pnpm_patterns = _parse_pnpm_workspace_yaml(yaml_text) if yaml_text else []
        for pat in pnpm_patterns:
            if pat not in workspaces_seen:
                workspaces_seen.append(pat)
        pnpm_dirs = _match_workspace_patterns(all_subdirs, pnpm_patterns)
        matched_any_pkg = False
        for rel_dir in pnpm_dirs:
            pkg_data = _safe_load_json_manifest(
                root_resolved, root_resolved / rel_dir / "package.json"
            )
            if pkg_data is None:
                continue
            matched_any_pkg = True
            _record_package(
                rel_dir,
                "pnpm",
                f"{rel_dir}/package.json",
                name=str(pkg_data.get("name") or ""),
                private=bool(pkg_data.get("private", False)),
                version=str(pkg_data.get("version") or ""),
            )
        if root_pkg is not None or matched_any_pkg:
            tools_found.add("pnpm")

    # 2. turbo (turbo.json + package.json workspaces)
    if has_turbo:
        tools_found.add("turbo")
        for pat in turbo_patterns:
            if pat not in workspaces_seen:
                workspaces_seen.append(pat)
        for rel_dir in _match_workspace_patterns(all_subdirs, turbo_patterns):
            pkg_data = _safe_load_json_manifest(
                root_resolved, root_resolved / rel_dir / "package.json"
            )
            if pkg_data is None:
                continue
            _record_package(
                rel_dir,
                "turbo",
                f"{rel_dir}/package.json",
                name=str(pkg_data.get("name") or ""),
                private=bool(pkg_data.get("private", False)),
                version=str(pkg_data.get("version") or ""),
            )

    # 3. nx (nx.json + project.json)
    if has_nx:
        tools_found.add("nx")
        for rel_dir in all_subdirs:
            proj_data = _safe_load_json_manifest(
                root_resolved, root_resolved / rel_dir / "project.json"
            )
            if proj_data is None:
                continue
            pkg_data = _safe_load_json_manifest(
                root_resolved, root_resolved / rel_dir / "package.json"
            )
            raw_tags = proj_data.get("tags")
            tags = (
                [str(t) for t in raw_tags if isinstance(t, str)]
                if isinstance(raw_tags, list)
                else []
            )
            _record_package(
                rel_dir,
                "nx",
                f"{rel_dir}/project.json",
                name=str(
                    proj_data.get("name")
                    or (pkg_data.get("name") if pkg_data else "")
                    or ""
                ),
                kind=str(proj_data.get("projectType") or "package"),
                private=bool(pkg_data.get("private", False)) if pkg_data else False,
                version=str(pkg_data.get("version") or "") if pkg_data else "",
                tags=tags,
            )

    packages = sorted(merged.values(), key=lambda p: (p["path"], p["name"]))
    return {
        "tools": sorted(tools_found),
        "packages": packages,
        "workspaces": workspaces_seen,
    }


# ---------------------------------------------------------------------------
# Zero-config project auto-detection on project open
# ---------------------------------------------------------------------------

# Loopback-only inference-server ports probed by project detection. No LAN,
# env-injected external URL, or internet host is ever contacted.
PROJECT_DETECT_INFERENCE_PORTS = (1234, 11434, 8000, 8080)

# Fast, read-only local checks (zero downloads): reported only when the binary
# is actually present locally (project venv / node_modules/.bin / PATH).
# WP-9906 adds pyright and the tsgo tsc alias; tsgo runs from its own local
# binary -- never via npx and never a download.
_FAST_CHECK_SPECS = (
    ("ruff", "linter", "ruff check ."),
    ("mypy", "type_checker", "mypy ."),
    ("pyright", "type_checker", "pyright ."),
    ("ty", "type_checker", "ty check ."),
    ("tsc", "type_checker", "npx --no-install tsc --noEmit"),
    ("tsgo", "type_checker", "tsgo --noEmit"),
    ("eslint", "linter", "npx --no-install eslint ."),
)


def _local_check_binary(root: Path, name: str) -> str:
    """Path string for a locally present checker binary, else "" (no installs)."""
    import shutil
    candidates = []
    if name in ("tsc", "eslint", "tsgo"):
        candidates += [root / "node_modules" / ".bin" / name,
                       root / "node_modules" / ".bin" / f"{name}.cmd"]
    for base in (root / ".venv", root / "venv"):
        candidates += [base / "bin" / name, base / "Scripts" / f"{name}.exe"]
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    found = shutil.which(name)
    return str(found) if found else ""


def _detect_project_checks(root: Path) -> list[dict]:
    """Locally present fast linters/type-checkers (offline, zero downloads)."""
    checks: list[dict] = []
    for name, kind, command in _FAST_CHECK_SPECS:
        binary = _local_check_binary(root, name)
        if not binary:
            continue
        # tsc/eslint via npx --no-install only when the project-local package
        # is present; a bare PATH npx is not enough to avoid surprise
        # resolution/download attempts. tsgo (the native tsc alias) is exempt:
        # it always runs directly from its own local binary, never via npx.
        if name in ("tsc", "eslint") and not (
                root / "node_modules" / ".bin" / name).is_file() and not (
                root / "node_modules" / ".bin" / f"{name}.cmd").is_file():
            continue
        checks.append({
            "name": name,
            "kind": kind,
            "command": command,
            "path": binary,
            "available": True,
            "source": "local",
        })
    return checks


def _detect_test_runner(root: Path) -> dict:
    """Detect the project's test runner (`pytest`/`vitest`/`cargo`/`go test`
    and existing testsel fallbacks) without executing anything."""
    command = ""
    try:
        from . import testsel
        command = str(testsel.detect_test_command(root) or "")
    except Exception:
        command = ""
    low = command.lower()
    runner = ""
    source = ""
    vitest_signal = False
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            import json as _json
            data = _json.loads(pkg.read_text(encoding="utf-8"))
            scripts = data.get("scripts") or {}
            deps = {**(data.get("dependencies") or {}),
                    **(data.get("devDependencies") or {})}
            if "vitest" in str(scripts.get("test") or "").lower() \
                    or "vitest" in deps:
                vitest_signal = True
        except (OSError, ValueError, TypeError):
            pass
    for marker in ("vitest.config.ts", "vitest.config.js", "vitest.config.mjs",
                   "vitest.config.cjs", "vitest.config.mts", "vite.config.ts",
                   "vite.config.js"):
        if (root / marker).is_file():
            vitest_signal = True
            break
    for cand in (root / "node_modules" / ".bin" / "vitest",
                 root / "node_modules" / ".bin" / "vitest.cmd"):
        if cand.is_file():
            vitest_signal = True
            break
    if "pytest" in low:
        runner, source = "pytest", "pytest"
    elif "vitest" in low or vitest_signal:
        runner, source = "vitest", "vitest"
        if "vitest" not in low:
            local_bin = (root / "node_modules" / ".bin" / "vitest")
            if local_bin.is_file():
                command = "npx --no-install vitest run"
            elif command:
                command = command  # keep detected script (e.g. npm test)
            else:
                command = "npx --no-install vitest run"
    elif "cargo" in low and "test" in low:
        runner, source = "cargo", "cargo"
    elif "go test" in low:
        runner, source = "go", "go"
    elif "unittest" in low:
        runner, source = "pytest", "unittest"
    elif low.startswith(("npm test", "pnpm test", "yarn test")):
        runner, source = low.split(" ", 1)[0], "package.json"
    elif command:
        runner, source = command.split()[0], "detected"
    return {
        "name": runner,
        "runner": runner,
        "command": command,
        "detected": bool(command),
        "source": source,
    }


def _detect_git_state(root: Path) -> dict:
    """Cheap local git status (root, branch, dirty/clean, ahead/behind)."""
    out: dict[str, Any] = {
        "is_repo": False,
        "root": "",
        "branch": "",
        "detached": False,
        "head": "",
        "dirty": False,
        "clean": True,
        "dirty_files": [],
        "untracked_files": [],
        "conflicts": [],
        "ahead": None,
        "behind": None,
    }
    try:
        from . import gitinfo
        if not gitinfo.is_repo(root):
            return out
        rc, top = gitinfo._git(root, "rev-parse", "--show-toplevel", timeout=1.5)
        repo_root = top.strip() if rc == 0 and top.strip() else str(root)
        st = gitinfo.status(root)
        dirty_files = list(st.get("dirty") or ())
        untracked = list(st.get("untracked") or ())
        conflicts = list(st.get("conflicts") or ())
        dirty = bool(dirty_files or untracked or conflicts)
        head = ""
        rc_head, head_out = gitinfo._git(root, "rev-parse", "--short", "HEAD",
                                         timeout=1.5)
        if rc_head == 0:
            head = head_out.strip()
        ahead = behind = None
        # Cheap local-only tracking branch delta; None when no upstream/local.
        rc_ab, ab = gitinfo._git(
            root, "rev-list", "--left-right", "--count", "@{u}...HEAD",
            timeout=1.2)
        if rc_ab == 0:
            parts = ab.strip().split()
            if len(parts) == 2 and all(p.isdigit() for p in parts):
                behind, ahead = int(parts[0]), int(parts[1])
        branch = str(st.get("branch") or "")
        out.update({
            "is_repo": True,
            "root": repo_root,
            "branch": branch,
            "detached": not bool(branch) and bool(head),
            "head": head,
            "dirty": dirty,
            "clean": not dirty,
            "dirty_files": dirty_files,
            "untracked_files": untracked,
            "conflicts": conflicts,
            "ahead": ahead,
            "behind": behind,
        })
    except Exception:
        return out
    return out


def _detect_local_inference_servers() -> list[dict]:
    """Loopback-only probe for running local inference servers (short timeout).

    Uses the shared discovery fingerprints but explicitly disables LAN consent,
    profile URLs and PEDACITO_DISCOVERY_URLS so ZERO external network calls
    happen and project open stays fast/graceful offline.
    """
    try:
        from . import discovery
        try:
            found = discovery.discover_servers(
                timeout=0.35,
                urls=(),
                profile_urls=(),
                ports=PROJECT_DETECT_INFERENCE_PORTS,
                budget=1.2,
                lan_consent=False,
                include_env=False,
            )
        except TypeError:
            # Backward-compatible with minimal test doubles that predate the
            # include_env keyword; still loopback-only because urls/profile
            # URLs are empty and ports are the standard loopback list.
            found = discovery.discover_servers(
                timeout=0.35,
                urls=(),
                profile_urls=(),
                ports=PROJECT_DETECT_INFERENCE_PORTS,
                budget=1.2,
                lan_consent=False,
            )
    except Exception:
        return []
    servers = []
    for label, base_url, models in found or ():
        servers.append({
            "label": str(label or "OpenAI-compatible"),
            "base_url": str(base_url or ""),
            "models": [str(m) for m in (models or ()) if str(m).strip()],
        })
    return servers


def detect_project_environment(root: Path | str | None) -> dict:
    """Zero-config, offline project detection for project open.

    Detects the test runner (`pytest`/`vitest`/`cargo`/`go test` or existing
    testsel fallbacks), locally present fast linter/type-checker commands,
    local Git status (repo root, branch, dirty/clean, cheap ahead/behind), and
    running local inference servers (Lemonade, Ollama, LM Studio, llama.cpp)
    using loopback probes only with short timeouts. Zero external network
    calls, zero downloads/installs; always returns a JSON-safe dict and never
    raises. Additive payload shape::

        {
          "root", "test_runner": {name, command, detected, source},
          "linter", "type_checker", "checks", "linters", "type_checkers",
          "sensors": [{name, kind, activation, path, available, source,
                       downloads, network_calls}],
          "git": {is_repo, root, branch, dirty, clean, ahead, behind, ...},
          "servers": [{label, base_url, models}],
          "inference_servers": same as servers,
          "network_calls": 0, "downloads": 0, "duration_ms"
        }
    """
    started = time.monotonic()
    empty = {
        "root": "",
        "test_runner": {"name": "", "runner": "", "command": "",
                        "detected": False, "source": ""},
        "linter": "",
        "type_checker": "",
        "checks": [],
        "linters": [],
        "type_checkers": [],
        "sensors": [],
        "git": {
            "is_repo": False, "root": "", "branch": "", "detached": False,
            "head": "", "dirty": False, "clean": True, "dirty_files": [],
            "untracked_files": [], "conflicts": [], "ahead": None,
            "behind": None,
        },
        "servers": [],
        "inference_servers": [],
        "network_calls": 0,
        "downloads": 0,
        "duration_ms": 0,
    }
    try:
        if root is None:
            return empty
        root_path = Path(root).expanduser().resolve()
        if not root_path.is_dir():
            return empty
        test_runner = _detect_test_runner(root_path)
        checks = _detect_project_checks(root_path)
        linters = [c for c in checks if c["kind"] == "linter"]
        type_checkers = [c for c in checks if c["kind"] == "type_checker"]
        try:
            from . import diagnostics as _diagnostics
            sensors = _diagnostics.detected_sensors(root_path)
        except Exception:
            sensors = []
        git = _detect_git_state(root_path)
        servers = _detect_local_inference_servers()
        return {
            "root": str(root_path),
            "test_runner": test_runner,
            "test_command": test_runner.get("command", ""),
            "linter": (linters[0]["command"] if linters else ""),
            "type_checker": (type_checkers[0]["command"]
                             if type_checkers else ""),
            "checks": checks,
            "linters": linters,
            "type_checkers": type_checkers,
            "sensors": sensors,
            "git": git,
            "servers": servers,
            "inference_servers": list(servers),
            "network_calls": 0,
            "downloads": 0,
            "duration_ms": int(max(0.0, (time.monotonic() - started) * 1000)),
        }
    except Exception:
        empty["duration_ms"] = int(max(0.0, (time.monotonic() - started) * 1000))
        return empty
