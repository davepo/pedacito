"""Debounced file watcher (`pedacito watch`).

    from . import watcher

    rule = watcher.WatchRule(id="py", project=".", patterns=("*.py",),
                             ignore=(), task="run the tests")
    snap = watcher.snapshot(rule.project, patterns=rule.patterns, ignore=rule.ignore)
    watcher.watch_once(rule, cfg)        # --once: fire once when files changed
    watcher.run_watcher(rule, cfg)       # loop until stopped

The snapshotter walks the tree with the standard library's ``os.scandir`` and
records ``(mtime_ns, size)`` per file, so a change is detected by content or
metadata without hashing. It always skips ``.git/``, ``.pedacito/``,
``node_modules/`` and ``.venv/``, sensitive files (``security.is_sensitive_path``),
and symlinks/junctions (never followed, so a link pointing outside the project
root cannot pull the scan elsewhere). A configurable ``debounce_ms`` quiet
period coalesces bursts of saves into one trigger. Like the scheduler, every
triggered run goes through ``run_task_guarded`` (worktree isolation, the D14
sandbox gate, a ``RunBudget`` cap, ``safety.redact``, the project lock and
``notify.dispatch``).
"""

from __future__ import annotations

import errno
import fnmatch
import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import security, supervision
from .scheduler import run_task_guarded

__all__ = [
    "WatchRule",
    "snapshot",
    "changes_between",
    "watch_once",
    "run_watcher",
    "classify_watch_error",
    "watch_error_message",
    "watch_warnings",
]

IGNORED_DIRS = frozenset({".git", ".pedacito", "node_modules", ".venv"})
DEFAULT_PATTERNS = ("*",)


@dataclass(frozen=True)
class WatchRule:
    """One debounced file-triggered task.

    ``patterns`` are fnmatch globs matched against the file's project-relative
    POSIX path (``*.py`` matches at any depth); ``ignore`` is a tuple of
    fnmatch globs for names/paths to skip. ``debounce_ms`` is the quiet period
    before a burst of saves becomes one trigger.
    """

    id: str
    project: str
    patterns: tuple[str, ...]
    ignore: tuple[str, ...]
    task: str
    debounce_ms: int = 1500
    max_cost_usd: float = 0.50
    max_minutes: float = 5.0


def _matches_any(name: str, globs: tuple[str, ...]) -> bool:
    """Case-insensitive on Windows, exactly like the index's glob matching."""
    return any(fnmatch.fnmatch(name, g) for g in globs)


# ---------------------------------------------------------------------------
# Watch-error classification (honest degradation for inotify/fd exhaustion,
# Windows sharing violations and cross-device scan failures).
# ---------------------------------------------------------------------------

_WATCH_WARNINGS: set[str] = set()
_WATCH_WARNINGS_LOCK = threading.Lock()


def classify_watch_error(exc: BaseException) -> str:
    """Map a directory-scan ``OSError`` to an honest category.

    ``"inotify-limit"`` covers Linux ``ENOSPC``/``EMFILE``/``ENFILE`` (what
    ``inotify_add_watch`` and fd exhaustion surface as); ``"sharing-violation"``
    covers Windows ``ERROR_SHARING_VIOLATION`` / ``WinError 32``;
    ``"cross-device"`` covers ``EXDEV``; ``"permission"`` covers
    ``EACCES``/``EPERM``; ``"missing"`` covers ``ENOENT``. Anything else is
    ``"unknown"`` -- never silently swallowed as a normal scan.
    """
    if not isinstance(exc, OSError):
        return "unknown"
    winerror = getattr(exc, "winerror", None)
    if winerror == 32:
        return "sharing-violation"
    err = getattr(exc, "errno", None)
    if err in (errno.ENOSPC, errno.EMFILE, errno.ENFILE):
        return "inotify-limit"
    if err == errno.EXDEV:
        return "cross-device"
    if err in (errno.EACCES, errno.EPERM):
        return "permission"
    if err == errno.ENOENT:
        return "missing"
    return "unknown"


def watch_error_message(category: str) -> str:
    """The one-line, actionable warning for a watch-error category."""
    if category == "inotify-limit":
        return ("file-watch limit exhausted (inotify/fd exhaustion): raise "
                "fs.inotify.max_user_watches / the fd ulimit, or narrow the "
                "watched tree")
    if category == "sharing-violation":
        return ("a watched file was locked by another process "
                "(ERROR_SHARING_VIOLATION); the scan will retry on the next "
                "poll")
    if category == "cross-device":
        return "a watched path crossed a filesystem boundary (EXDEV); it was skipped"
    if category == "permission":
        return "a watched directory could not be read (permission denied); it was skipped"
    if category == "missing":
        return "a watched directory vanished mid-scan; it was skipped"
    return f"a file-watch scan failed ({category}); the next poll retries it"


def _record_watch_error(exc: BaseException) -> None:
    """Record one watch error and emit a single honest warning per category.

    A debounced watcher polls constantly; without deduplication an exhausted
    inotify limit would spam the terminal. Each category is printed once.
    """
    category = classify_watch_error(exc)
    if not category:
        return
    with _WATCH_WARNINGS_LOCK:
        if category in _WATCH_WARNINGS:
            return
        _WATCH_WARNINGS.add(category)
    try:
        print(f"[watch] {watch_error_message(category)}", file=sys.stderr)
    except (OSError, ValueError):
        pass


def watch_warnings() -> tuple[str, ...]:
    """The watch-error categories seen so far (deterministic, for tests)."""
    with _WATCH_WARNINGS_LOCK:
        return tuple(sorted(_WATCH_WARNINGS))


def reset_watch_warnings() -> None:
    """Clear the recorded watch warnings (tests)."""
    with _WATCH_WARNINGS_LOCK:
        _WATCH_WARNINGS.clear()


def snapshot(root, *, patterns: tuple[str, ...] = ("*",),
             ignore: tuple[str, ...] = ()) -> dict[str, tuple[int, int]]:
    """``{rel_posix_path: (mtime_ns, size)}`` for files matching ``patterns``.

    A ``os.scandir`` walk that never follows symlinks/junctions, skips the
    fixed ignored dirs and the ``ignore`` globs, and drops sensitive files.
    """
    root = Path(root).resolve()
    patterns = tuple(patterns) or DEFAULT_PATTERNS
    ignore = tuple(ignore) or ()
    out: dict[str, tuple[int, int]] = {}
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            _record_watch_error(exc)
            continue
        for entry in entries:
            name = entry.name
            # Never follow symlinks/junctions: a link pointing outside the
            # project root must not pull the scan elsewhere.
            if entry.is_symlink() or security.is_junction_or_reparse(entry.path):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    child = Path(entry.path)
                    # Resolved root-containment: resolve the child ONCE against
                    # the pre-resolved root (instead of calling
                    # security.safe_tree_path, which re-resolves root per
                    # directory) and refuse a directory that resolves outside
                    # the project before recursing into it.
                    try:
                        resolved = child.resolve()
                    except (OSError, RuntimeError, ValueError):
                        continue
                    if resolved != root and not resolved.is_relative_to(root):
                        continue
                    if name in IGNORED_DIRS or _matches_any(name, ignore):
                        continue
                    stack.append(child)
                    continue
            except OSError:
                continue
            try:
                rel = Path(entry.path).relative_to(root).as_posix()
            except ValueError:
                continue
            if not _matches_any(rel, patterns):
                continue
            if _matches_any(name, ignore):
                continue
            if security.is_sensitive_path(Path(entry.path)):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            out[rel] = (st.st_mtime_ns, st.st_size)
    return out


def changes_between(before: dict[str, tuple[int, int]],
                    after: dict[str, tuple[int, int]]) -> list[str]:
    """The changed/added/removed relative paths, sorted."""
    keys = set(before) | set(after)
    return sorted(rel for rel in keys
                  if before.get(rel) != after.get(rel))


def _git_capture_dirty(repo: Path):
    """Capture tracked diff + untracked files, then stash them out of `repo`.

    Returns ``(stash_created, patch_bytes, tmp_dir, untracked_rel_paths,
    error)``. The stash temporarily cleans the tree so ``run_task_guarded``
    can cut its worktree (``dirty_policy="refuse"``); the captured changes are
    re-applied inside that isolated worktree so the triggered task sees the
    edited files, and the stash is restored afterwards.
    """
    import subprocess
    import tempfile
    from . import worktree

    dirty = worktree.dirty_files(repo)
    if not dirty:
        return False, b"", None, [], ""
    patch_proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "diff", "--binary", "HEAD"],
        cwd=str(repo), capture_output=True)
    patch = patch_proc.stdout if patch_proc.returncode == 0 else b""
    ls_proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "ls-files", "--others",
         "--exclude-standard", "-z"],
        cwd=str(repo), capture_output=True)
    raw_untracked = ls_proc.stdout if ls_proc.returncode == 0 else b""
    untracked = [p for p in raw_untracked.decode("utf-8", "replace").split("\0")
                 if p and not p.startswith(".pedacito/") and p != ".pedacito"]
    tmp_dir = Path(tempfile.mkdtemp(prefix="pedacito-watch-carry-"))
    for rel in untracked:
        src = repo / rel
        try:
            if not src.is_file() or src.is_symlink():
                continue
            dst = tmp_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        except OSError:
            continue
    stash_proc = subprocess.run(
        ["git", "stash", "push", "-u", "-m", "pedacito-watch-carry", "--",
         ".", ":(exclude).pedacito"],
        cwd=str(repo), capture_output=True, text=True, encoding="utf-8",
        errors="replace")
    if stash_proc.returncode != 0:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)
        detail = ((stash_proc.stderr or "") + (stash_proc.stdout or "")).strip()
        return False, b"", None, [], detail or "git stash failed"
    return True, patch, tmp_dir, untracked, ""


def _apply_carried_changes(workdir: Path, patch: bytes, tmp_dir: Path | None,
                           untracked: list[str]) -> str:
    """Apply captured dirty changes inside the watcher worktree; "" on ok."""
    import subprocess
    if patch:
        proc = subprocess.run(
            ["git", "-C", str(workdir), "apply", "--binary",
             "--whitespace=nowarn"], input=patch, capture_output=True)
        if proc.returncode != 0:
            detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
            return detail or "git apply of carried changes failed"
    if tmp_dir is not None:
        for rel in untracked:
            src = tmp_dir / rel
            if not src.is_file():
                continue
            dst = Path(workdir) / rel
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(src.read_bytes())
            except OSError as exc:
                return f"could not carry untracked file {rel}: {exc}"
    return ""


def _restore_stash(repo: Path) -> str:
    """Restore the watcher's stash; "" on success else a warning detail."""
    import subprocess
    for args in (["stash", "pop", "--index"], ["stash", "pop"]):
        proc = subprocess.run(["git", *args], cwd=str(repo),
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace")
        if proc.returncode == 0:
            return ""
    return (((proc.stderr or "") + (proc.stdout or "")).strip()
            or "git stash pop failed")


def _run_task_with_dirty_carry(cfg, root: Path, task: str, *,
                               max_cost_usd: float, max_minutes: float,
                               session_id: str, runner=None,
                               trigger_mode: str = "observe",
                               trigger_id: str = "",
                               trigger_kind: str = "watcher") -> dict[str, Any]:
    """Run a watcher-triggered task, carrying a dirty git tree into its worktree.

    The watched edit itself always dirties the git checkout. Temporarily stash
    the user's tracked/untracked changes (never touching ``.pedacito/``), let
    the shared guard create a clean isolated worktree, replay the carried
    changes inside that worktree, then restore the user's stash untouched.
    Non-git projects and clean trees use the guard directly.
    """
    from . import worktree
    mode = str(trigger_mode or "observe").strip().lower()
    tid = str(trigger_id or "").strip()
    # Observe mode is side-effect free: never stash/carry user edits, never
    # cut a worktree, never run the task.  The guard itself logs the proposal.
    if mode in ("observe", "observed"):
        return run_task_guarded(
            cfg, root, task, max_cost_usd=max_cost_usd,
            max_minutes=max_minutes, session_id=session_id, runner=runner,
            trigger_mode=mode, trigger_id=tid, trigger_kind=trigger_kind)
    try:
        repo = worktree._root(root)
    except Exception:
        repo = None
    dirty = bool(repo is not None and worktree.dirty_files(repo))
    if not dirty:
        return run_task_guarded(
            cfg, root, task, max_cost_usd=max_cost_usd,
            max_minutes=max_minutes, session_id=session_id, runner=runner,
            trigger_mode=mode, trigger_id=tid, trigger_kind=trigger_kind)

    import shutil
    stashed, patch, tmp_dir, untracked, _stash_err = _git_capture_dirty(repo)
    if not stashed:
        return run_task_guarded(
            cfg, root, task, max_cost_usd=max_cost_usd,
            max_minutes=max_minutes, session_id=session_id, runner=runner,
            trigger_mode=mode, trigger_id=tid, trigger_kind=trigger_kind)

    def _wrapped(workdir, task_text, task_cfg, **kwargs):
        apply_err = _apply_carried_changes(Path(workdir), patch, tmp_dir,
                                           untracked)
        if apply_err:
            return {"ok": False, "output": apply_err, "cost_usd": 0.0}
        base_runner = runner
        if base_runner is None:
            from .scheduler import default_runner
            base_runner = default_runner
        return base_runner(workdir, task_text, task_cfg, **kwargs)

    outcome: dict[str, Any] = {}
    restore_err = ""
    try:
        outcome = run_task_guarded(
            cfg, root, task, max_cost_usd=max_cost_usd,
            max_minutes=max_minutes, session_id=session_id, runner=_wrapped,
            trigger_mode=mode, trigger_id=tid, trigger_kind=trigger_kind)
    finally:
        restore_err = _restore_stash(repo)
        shutil.rmtree(tmp_dir, ignore_errors=True)
    if restore_err:
        outcome = dict(outcome or {})
        outcome["watch_stash_restore_error"] = restore_err
    return outcome


def watch_once(rule: WatchRule, cfg, *, runner=None, session_id: str = "",
               wait: bool = False,
               mode: str | None = None,
               trigger_mode: str | None = None,
               _snapshot=snapshot, _sleep: Callable[[float], None] = time.sleep,
               _clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """One check (``pdc watch --once``).

    Without ``wait`` this is the instant script/CI check: snapshot, wait one
    ``debounce_ms`` quiet period, snapshot again, fire at most once, and
    return ``"waited": False``. With ``wait`` it keeps polling until the first
    matching change arrives or ``max_minutes`` expires, then fires once (or
    returns ``"timed_out": True``). Returns a JSON-safe summary.
    """
    root = Path(rule.project)
    tid = f"watcher:{rule.id or ''}"
    effective_mode = mode if mode is not None else trigger_mode
    if effective_mode is None:
        effective_mode = supervision.trigger_mode(tid, kind="watch")
    before = _snapshot(root, patterns=rule.patterns, ignore=rule.ignore)
    if not wait:
        _sleep(float(rule.debounce_ms) / 1000.0)
        after = _snapshot(root, patterns=rule.patterns, ignore=rule.ignore)
        changed = changes_between(before, after)
        if not changed:
            return {"fired": False, "changed": [], "waited": False}
        outcome = _run_task_with_dirty_carry(
            cfg, root, rule.task, max_cost_usd=rule.max_cost_usd,
            max_minutes=rule.max_minutes,
            session_id=session_id or rule.id, runner=runner,
            trigger_mode=str(effective_mode), trigger_id=tid,
            trigger_kind="watcher")
        return {"fired": True, "changed": changed, "waited": False,
                "mode": str(effective_mode), "outcome": outcome}

    # --wait: poll until the first change or the overall deadline. The poll
    # interval follows the debounce period, with a small floor so a zero
    # debounce cannot spin the CPU.
    interval = max(0.05, float(rule.debounce_ms) / 1000.0)
    deadline = _clock() + max(0.0, float(rule.max_minutes)) * 60.0
    while True:
        _sleep(interval)
        after = _snapshot(root, patterns=rule.patterns, ignore=rule.ignore)
        changed = changes_between(before, after)
        if changed:
            outcome = _run_task_with_dirty_carry(
                cfg, root, rule.task, max_cost_usd=rule.max_cost_usd,
                max_minutes=rule.max_minutes,
                session_id=session_id or rule.id, runner=runner,
                trigger_mode=str(effective_mode), trigger_id=tid,
                trigger_kind="watcher")
            return {"fired": True, "changed": changed, "waited": True,
                    "mode": str(effective_mode), "outcome": outcome}
        if _clock() >= deadline:
            return {"fired": False, "changed": [], "waited": True,
                    "timed_out": True}
        before = after


def run_watcher(rule: WatchRule, cfg, *, runner=None,
                stop: Callable[[], bool] | None = None,
                mode: str | None = None,
                trigger_mode: str | None = None,
                _snapshot=snapshot, _sleep: Callable[[float], None] = time.sleep) -> dict[str, int]:
    """Debounced watch loop until ``stop()`` is true (``pdc watch``).

    After each quiet period a fresh snapshot is compared against the previous
    one; a difference triggers exactly one guarded run. ``_snapshot`` /
    ``_sleep`` are injectable for deterministic tests.
    """
    root = Path(rule.project)
    tid = f"watcher:{rule.id or ''}"
    effective_mode = mode if mode is not None else trigger_mode
    if effective_mode is None:
        effective_mode = supervision.trigger_mode(tid, kind="watch")
    before = _snapshot(root, patterns=rule.patterns, ignore=rule.ignore)
    fired = 0
    while not (stop is not None and stop()):
        _sleep(float(rule.debounce_ms) / 1000.0)
        after = _snapshot(root, patterns=rule.patterns, ignore=rule.ignore)
        changed = changes_between(before, after)
        if changed:
            _run_task_with_dirty_carry(
                cfg, root, rule.task, max_cost_usd=rule.max_cost_usd,
                max_minutes=rule.max_minutes,
                session_id=rule.id, runner=runner,
                trigger_mode=str(effective_mode), trigger_id=tid,
                trigger_kind="watcher")
            fired += 1
        before = after
    return {"fired": fired}
