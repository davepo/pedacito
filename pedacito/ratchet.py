"""Green-ratchet step checkpoints for the autonomous loop (TECHNIQUES.md #20).

In Auto mode the loop runs task after task, each building on the previous
work. A failure late in the sequence used to leave the workspace holding the
broken step AND every later step's now-invalid dependencies — the LLM repair
microloop had already burned its rounds against the wrong baseline, and the
next task inherited a poisoned tree.

The green ratchet makes Auto mode monotonic: before step k edits anything,
every source file it might touch is snapshotted into
``.pedacito/checkpoints/step_<k>/``; when step k verifies green its snapshot
is kept as the restore point (the "green frontier"); when step k fails after
all repair rounds are exhausted, the files the step created are deleted and
the files it modified are restored from the snapshot, so the workspace is
provably back at the last verified-green state and the next task builds on
real work instead of wreckage.

Zero LLM tokens — pure file I/O — and every operation is bounded and
best-effort: a step that touched nothing rolls back to nothing, and snapshot
failures never crash the loop.

Snapshots are INDEPENDENT copies (a copy-on-write reflink where the platform
offers one, else `shutil.copy2`), never hard links. External writers —
formatters, hooks, tests, any tool that can mutate a file in place — must not
be able to corrupt history through a shared inode, so every snapshot file is
verified to be a distinct inode from the source before it is accepted. This
costs the bytes of a real copy per step; `auto_keep_checkpoints` /
`checkpoint_quota_mb` bound that history so it cannot grow without limit.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from . import fileio, security


# --- configuration defaults (overridable through Config fields) ------------
DEFAULT_MAX_FILE_BYTES = 1_000_000
DEFAULT_MAX_FILES = 1_500
DEFAULT_KEEP = 25

# Directories never snapshotted or restored: state, caches, and anything a
# build/test step is expected to regenerate (mirrors spec._SKIP_DIRS).
SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".pedacito",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        "venv",
        "env",
        "node_modules",
        ".venvs",
        "site-packages",
        "dist",
        "build",
        ".next",
        ".nuxt",
        ".output",
        ".turbo",
        ".gradle",
        "target",
        "vendor",
        ".bundle",
        ".pod-config",
        "Pods",
        "Carthage",
        ".terragrunt-cache",
        ".terraform",
        ".serverless",
        ".angular",
        ".cache",
        ".turbo-cache",
    }
)

# Project-relative names never snapshotted: user settings that live at the
# project root (state dirs are already skipped wholesale).
_PROTECTED = {"pedacito.json"}

_SUFFIXES = frozenset(
    {
        ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte",
        ".rb", ".rs", ".go", ".java", ".kt", ".kts", ".scala", ".groovy", ".c", ".h",
        ".cc", ".cpp", ".hh", ".hpp", ".cs", ".fs", ".vb", ".php", ".swift", ".m", ".mm",
        ".dart", ".lua", ".pl", ".pm", ".r", ".sh", ".bash", ".zsh", ".ps1", ".html",
        ".css", ".scss", ".sass", ".less", ".sql", ".toml", ".json", ".yaml", ".yml",
        ".md", ".txt", ".cfg", ".ini",
    }
)

_STEP_PREFIX = "step_"


def checkpoint_root(root: Path) -> Path:
    return root / ".pedacito" / "checkpoints"


def step_dir(root: Path, step: int) -> Path:
    return checkpoint_root(root) / f"{_STEP_PREFIX}{max(1, int(step))}"


def _pointer_path(root: Path) -> Path:
    return checkpoint_root(root) / "green_step.txt"


# --- snapshot ---------------------------------------------------------------
def _iter_candidate_files(root: Path, max_files: int):
    """Walk the project tree, skipping state directories and huge files.

    Yields ``(path, truncated)``: exactly one path per candidate, and the
    final item's flag says whether the walk stopped at the cap (so more
    candidates exist that were never seen)."""
    count = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir(), reverse=True)
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink() or security.is_junction_or_reparse(entry):
                    continue
                if entry.is_dir():
                    if entry.name in SKIP_DIRS or entry.name.startswith('.') \
                            or entry.name.startswith('pytest-of-'):
                        continue
                    stack.append(entry)
                    continue
                if not entry.is_file():
                    continue
            except OSError:
                continue
            if entry.name.startswith('.'):
                continue
            try:
                rel = entry.relative_to(root).as_posix()
            except ValueError:
                rel = entry.name
            # Non-dotfile secrets (`credentials.json`, `secrets.yaml`,
            # `*.pem`, `service-account*.json`, ...) must never be snapshotted
            # even though they carry a tracked suffix.
            if security.is_sensitive_path(rel):
                continue
            if entry.suffix.lower() not in _SUFFIXES:
                continue
            count += 1
            if count > max_files:
                yield (entry, True)
                return
            yield (entry, False)


def _file_sha256(path: Path) -> str:
    """The full SHA-256 of a file's bytes (used by rollback integrity checks)."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _reflink(src: Path, dst: Path) -> bool:
    """Copy `src` to `dst` as a copy-on-write reflink, returning success.

    A reflink (Linux `FICLONE`) is a cheap independent copy: the destination is
    a distinct inode, so an in-place writer to the source can never corrupt the
    snapshot, but the filesystem may share extents until a write. Unsupported
    filesystems (or any non-Linux platform) fall back to ``copy2``. Windows has
    no stdlib reflink and is never attempted here.

    ``PermissionError``, ``EXDEV`` (cross-device), ``ENOTSUP``/``EOPNOTSUPP``
    (filesystem without reflink) and any other ``OSError`` are treated as "no
    reflink available" and the partial destination is removed so the caller's
    ``copy2`` fallback starts from a clean slate.
    """
    if os.name == "nt":
        return False
    try:
        import fcntl
    except ImportError:                      # pragma: no cover - non-POSIX
        return False
    _FICLONE = 0x40049409
    ok = False
    try:
        with open(src, "rb") as sf:
            with open(dst, "wb") as df:
                try:
                    fcntl.ioctl(df.fileno(), _FICLONE, sf.fileno())
                    ok = True
                except OSError:
                    ok = False
        if ok:
            ok = dst.stat().st_size == src.stat().st_size
    except OSError:
        ok = False
    if not ok:
        try:
            dst.unlink()
        except OSError:
            pass
    return ok


def _transient_copy_error(exc: BaseException) -> bool:
    """True when a snapshot copy failure is transient and worth one retry.

    Windows `ERROR_SHARING_VIOLATION` (`WinError 32`) means another process
    (a formatter, a hook, a test) holds the source open for a moment; a stale
    inode (`ESTALE`), a busy device (`EBUSY`) or a briefly-locked file
    (`EACCES`/`EPERM` on some network filesystems) are the POSIX analogues.
    Permanent failures (`EXDEV`, `ENOTSUP`/`EOPNOTSUPP`, `ENOENT`, a real
    permission denial) are NOT retried here -- they fall straight through to
    the honest "unreadable" report instead of stalling the checkpoint.
    """
    if not isinstance(exc, OSError):
        return False
    winerror = getattr(exc, "winerror", None)
    if winerror == 32:                       # ERROR_SHARING_VIOLATION
        return True
    err = getattr(exc, "errno", None)
    return err in (errno.EBUSY, errno.ESTALE, errno.EAGAIN)


_COPY_RETRIES = 3
_COPY_RETRY_DELAY = 0.01


def _copy2_robust(src: Path, dst: Path) -> None:
    """`shutil.copy2` with a bounded retry on transient sharing violations.

    NTFS/APFS/ext4 lock and permission differences surface as `WinError 32`
    (Windows) or `EBUSY`/`ESTALE`/`EAGAIN` (POSIX). A single in-flight writer
    must not turn the green ratchet's snapshot into a failure, so a transient
    error is retried a few times with a short backoff; a permanent error still
    raises and is reported honestly by the caller.
    """
    last: OSError | None = None
    for attempt in range(_COPY_RETRIES + 1):
        try:
            shutil.copy2(str(src), str(dst))
            return
        except OSError as exc:
            last = exc
            if not _transient_copy_error(exc) or attempt >= _COPY_RETRIES:
                raise
            time.sleep(_COPY_RETRY_DELAY * (attempt + 1))
    assert last is not None  # pragma: no cover - unreachable
    raise last


def _verify_independent_inode(src: Path, dst: Path) -> None:
    """Refuse a snapshot that shares its inode with the source.

    A hard link would let an in-place writer truncate both files at once. This
    check only fires where the platform reports real inode numbers (POSIX);
    `copy2`/`reflink` already guarantee a fresh file everywhere else, and
    reflink is never attempted on Windows.
    """
    try:
        ss, ds = src.stat(), dst.stat()
    except OSError:
        return
    if (ss.st_ino and ds.st_ino and ss.st_dev == ds.st_dev
            and ss.st_ino == ds.st_ino):
        raise OSError(
            f"refusing a shared-inode snapshot of {src} (hard link?)")


def _snapshot_file(src: Path, dst: Path) -> str:
    """Snapshot one file as an independent copy; return its mode.

    ``"reflink"`` when the platform reflinked it, else ``"copy"``. The
    destination is verified to be a distinct inode from the source, so an
    external in-place writer (a formatter, hook or test) can never corrupt the
    checkpoint through a shared inode — the property the old hard-link scheme
    could not guarantee.
    """
    try:
        if dst.exists():
            dst.unlink()
    except OSError:
        pass
    mode = "copy"
    try:
        if _reflink(src, dst):
            mode = "reflink"
    except OSError:
        mode = "copy"
    if mode != "reflink":
        _copy2_robust(src, dst)
    _verify_independent_inode(src, dst)
    return mode


def begin(
    root: Path,
    step: int,
    task: str = "",
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
    skip: Iterable[str] = (),
) -> dict[str, Any]:
    """Snapshot the project before step *step* starts editing.

    *skip* holds project-relative paths never snapshotted (the plan file:
    loop harness state that keeps ticking boxes while steps run). Returns
    ``{"files": [...], "truncated": bool, "error": str|None}``. Every
    recorded path is relative to *root*. Failures are swallowed into the
    returned dict — the loop must keep running even if the ratchet can't.
    """
    step = max(1, int(step))
    skip_set = {str(s) for s in skip} | _PROTECTED
    info: dict[str, Any] = {"files": [], "truncated": False, "error": None}
    directory = step_dir(root, step)
    try:
        # A fresh attempt for this step discards any earlier snapshot of it
        # (e.g. the previous attempt's rollback deleted its files already).
        if directory.is_dir():
            shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        info["error"] = f"cannot create checkpoint directory: {exc}"
        return info

    manifest: dict[str, dict[str, Any]] = {}
    truncated = False
    for path, over_cap in _iter_candidate_files(root, max_files):
        if over_cap:
            truncated = True
            break
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        if rel.as_posix() in skip_set:
            continue
        if any(part in SKIP_DIRS for part in rel.parts[:-1]):
            continue
        try:
            st = path.stat()
            size, mtime_ns = st.st_size, st.st_mtime_ns
        except OSError:
            continue
        if size > max_file_bytes:
            manifest[rel.as_posix()] = {"size": size, "skip": "too-large"}
            continue
        payload = directory / rel
        try:
            payload.parent.mkdir(parents=True, exist_ok=True)
            mode = _snapshot_file(path, payload)
            digest = _file_sha256(payload)
        except OSError:
            manifest[rel.as_posix()] = {"size": size, "skip": "unreadable"}
            continue
        manifest[rel.as_posix()] = {"size": size, "mtime_ns": mtime_ns,
                                    "linked": False, "snapshot": mode,
                                    "sha256": digest}
    try:
        fileio.write_bytes(
            directory / "manifest.json",
            (json.dumps(
                {
                    "step": step,
                    "task": task[:200],
                    "snapshot": datetime.now().isoformat(timespec="seconds"),
                    "skip": sorted(skip_set),
                    "max_files": max_files,
                    "files": manifest,
                },
                indent=2,
            ) + "\n").encode("utf-8"))
    except OSError:
        pass
    info["files"] = sorted(k for k, v in manifest.items() if "skip" not in v)
    info["truncated"] = truncated
    if truncated:
        info["error"] = f"checkpoint truncated at {max_files} files: rollback is partial"
    return info


def green(root: Path, step: int) -> None:
    """Mark step *step* verified-green: it becomes the rollback target."""
    try:
        checkpoint_root(root).mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(_pointer_path(root),
                           f"{max(1, int(step))}\n".encode("utf-8"))
    except OSError:
        pass


def frontier(root: Path) -> int:
    """The last step known green (0 = none)."""
    try:
        return int(_pointer_path(root).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


# --- rollback ---------------------------------------------------------------
def _load_manifest(root: Path, step: int):
    path = step_dir(root, step) / "manifest.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    files = data.get("files")
    if not isinstance(files, dict):
        return None
    skip = {str(s) for s in (data.get("skip") or [])}
    try:
        max_files = int(data.get("max_files") or DEFAULT_MAX_FILES)
    except (TypeError, ValueError):
        max_files = DEFAULT_MAX_FILES
    return files, skip, max_files


def rollback(root: Path, step: int) -> dict[str, Any]:
    """Undo step *step*: restore its modified files, delete its creations.

    Returns ``{"restored": [...], "deleted": [...], "skipped": [...],
    "error": str|None}`` with project-relative paths. A file the current tree
    holds that is NOT in the snapshot (and not on the snapshot's skip list)
    was created by the step, so it goes away with the rollback. The step's
    snapshot is consumed (deleted) so a later failure can't roll back past
    its own verified-green work.
    """
    result: dict[str, Any] = {"restored": [], "deleted": [], "skipped": [],
                              "error": None}
    step = max(1, int(step))
    loaded = _load_manifest(root, step)
    if loaded is None:
        result["error"] = f"no checkpoint for step {step}: cannot roll back"
        return result
    manifest, skip_set, max_files = loaded
    directory = step_dir(root, step)
    for rel, entry in manifest.items():
        # Containment BEFORE any write or delete: a manifest is hand-editable,
        # and a symlinked parent directory (or a `..` component) on `rel` would
        # aim the restore or the pre-restore unlink outside the project.
        try:
            security.resolve_safe_path(root, rel)
        except (security.SecurityError, OSError, ValueError, RuntimeError):
            result["skipped"].append(rel)
            continue
        target = root / rel
        if isinstance(entry, dict) and entry.get("skip"):
            result["skipped"].append(rel)
            continue
        snapshot_file = directory / rel
        if snapshot_file.is_file():
            try:
                snap_stat = snapshot_file.stat()
                # A snapshot is immutable by contract: it is an independent
                # copy (reflink or copy2) of the pre-step bytes. If its size
                # or SHA-256 changed, someone tampered with the checkpoint, and
                # it no longer holds the pre-step bytes -- refuse to restore
                # garbage and report it instead of silently rolling back to
                # wreckage (WP-9003 verifies SHA-256, not just st_size).
                expected_size = entry.get("size") if isinstance(entry, dict) else None
                expected_sha = entry.get("sha256") if isinstance(entry, dict) else None
                corrupted = (expected_size is not None
                             and snap_stat.st_size != int(expected_size))
                if not corrupted and isinstance(expected_sha, str) \
                        and expected_sha:
                    try:
                        corrupted = _file_sha256(snapshot_file) != expected_sha
                    except OSError:
                        corrupted = True
                if corrupted:
                    result["skipped"].append(rel)
                    result["error"] = (
                        f"checkpoint for {rel} was modified in place; "
                        "refusing to restore corrupted snapshot bytes")
                    continue
                # A snapshot carries the original mtime (copy2/reflink preserve
                # it): a file still matching it byte-size AND timestamp was
                # never touched by the step, so re-restoring it would only
                # inflate the rollback report.
                if (target.is_file() and not target.is_symlink()
                        and target.stat().st_size == snap_stat.st_size
                        and target.stat().st_mtime_ns
                        == snap_stat.st_mtime_ns):
                    continue
            except OSError:
                pass
            try:
                if target.is_symlink():
                    target.unlink()      # never write THROUGH a replaced link
                target.parent.mkdir(parents=True, exist_ok=True)
                # Restore by REPLACE (atomic temp-file + rename), never an
                # in-place copy-into, so a file that shares its inode with
                # anything else is never truncated through that inode.
                fileio.copy_file_atomic(snapshot_file, target)
                result["restored"].append(rel)
            except OSError as exc:
                result["skipped"].append(rel)
                result["error"] = f"could not restore {rel}: {exc}"
    # Delete what the step created: current candidates absent from the
    # snapshot (the same bounded walk begin() used, so the scope agrees).
    for path, _over_cap in _iter_candidate_files(root, max_files):
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            continue
        if rel in manifest or rel in skip_set:
            continue
        try:
            if path.is_symlink() or security.is_junction_or_reparse(path) \
                    or not path.is_file():
                continue
            path.unlink()
            result["deleted"].append(rel)
        except OSError as exc:
            result["error"] = f"could not remove {rel}: {exc}"
    for rel in result["deleted"]:
        _prune_empty_parent(root, rel)
    shutil.rmtree(directory, ignore_errors=True)
    result["restored"].sort()
    result["deleted"].sort()
    result["skipped"].sort()
    return result


def _prune_empty_parent(root: Path, rel: str) -> None:
    """Remove directories the rollback just emptied (a step that created a
    package then failed must not litter the tree). Only walks UP from a
    deleted file, only while the directory is empty, and never past the
    project root or through a dot directory."""
    d = (root / rel).parent
    while d != root and d.is_dir() and not d.name.startswith("."):
        try:
            next(d.iterdir())
            return                 # not empty: stop climbing
        except StopIteration:
            pass
        except OSError:
            return
        try:
            d.rmdir()
        except OSError:
            return
        d = d.parent


# --- test-file integrity (BUG-003, v0.5.2 dogfood) ---------------------------
# A green-ratchet rollback can restore a test file to its one-line skeleton
# stub (or delete the only test file). pytest then collects 0 tests and exits
# 5 -- "no tests ran" -- which must never read as a green verification. These
# helpers let the loop and the scaffold name the empty test files explicitly.
_TEST_DEF_RE = re.compile(r"^\s*(?:def\s+test_|class\s+Test)", re.MULTILINE)


def is_test_file(rel: str) -> bool:
    """True for a Python test file by naming convention (test_*.py /
    *_test.py), regardless of its content -- a stub still counts."""
    name = str(rel).replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.endswith(".py") and (name.startswith("test_")
                                     or name.endswith("_test.py"))


def test_definition_count(text: str) -> int:
    """Executable pytest tests a file defines (`def test_` / `class Test`)."""
    return len(_TEST_DEF_RE.findall(text or ""))


def empty_test_files(root: Path, rels: Iterable[str] | None = None) -> list[str]:
    """Test files that exist but define NO executable tests (a rolled-back
    stub). With *rels*, only those project-relative paths are inspected;
    otherwise a bounded walk of the project (the same scope ``begin()``
    snapshots). Returns sorted project-relative paths; never raises."""
    root = Path(root)
    if rels is None:
        candidates: list[str] = []
        for path, over_cap in _iter_candidate_files(root, DEFAULT_MAX_FILES):
            if over_cap:
                break
            try:
                rel = path.relative_to(root).as_posix()
            except ValueError:
                continue
            if is_test_file(rel):
                candidates.append(rel)
    else:
        candidates = [str(r).replace("\\", "/") for r in rels
                      if is_test_file(str(r))]
    out: list[str] = []
    for rel in candidates:
        path = root / rel
        try:
            if not path.is_file() \
                    or path.stat().st_size > DEFAULT_MAX_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if test_definition_count(text) == 0:
            out.append(rel)
    return sorted(set(out))


def prune(root: Path, keep: int = DEFAULT_KEEP) -> int:
    """Delete green step snapshots older than the last *keep*, return count removed."""
    keep = max(0, int(keep))
    base = checkpoint_root(root)
    try:
        entries = [p for p in base.iterdir() if p.is_dir() and p.name.startswith(_STEP_PREFIX)]
    except OSError:
        return 0
    steps = []
    for p in entries:
        try:
            steps.append((int(p.name[len(_STEP_PREFIX):]), p))
        except ValueError:
            continue
    steps.sort()
    if keep == 0:
        return 0
    removed = 0
    while len(steps) > keep:
        _, oldest = steps.pop(0)
        shutil.rmtree(oldest, ignore_errors=True)
        removed += 1
    return removed
