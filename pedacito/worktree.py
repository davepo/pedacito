"""Isolated git worktrees for risky autonomous runs.

Usage
-----
    from . import worktree

    path = worktree.create(root, "refactor")
    print(worktree.list_paths(root))

    handle = worktree.create_session_worktree(
        root, "refactor", session_id="ses_abc123", ephemeral=True)

Lets `pedacito auto` run on a separate branch and checkout so the diff can be
reviewed in git. A thin wrapper around the git CLI; it never touches the
working tree it is called from.

`create_session_worktree` adds the D8 contract: collision-free per-session
branch names, a per-session state dir, dirty-tree handling (`refuse` /
`carry_over` / `stash`), rollback-on-failure, and session-scoped pruning.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import fileio


class WorktreeError(RuntimeError):
    pass


def _safe_name(name: str) -> str:
    """Filesystem- and branch-safe worktree name.

    `.`, `..` and any dot-only component are rejected (returned as ''), since
    `pedacito/<name>` must never become a path that walks out of the worktree
    directory or a branch ref git itself refuses.
    """
    cleaned = (name or "").strip()
    if cleaned and set(cleaned) <= {"."}:
        return ""                 # ".", "..", "..." -- a dot-only name
    return "".join(c if c.isalnum() or c in "-_." else "-"
                   for c in cleaned)


def _check_branch_ref(branch: str, root: Path) -> None:
    """Refuse a branch ref git itself rejects, validated with
    `git check-ref-format --branch` (best effort: git absent defers to the
    later `worktree add` failure)."""
    if not shutil.which("git"):
        return
    p = subprocess.run(["git", "check-ref-format", "--branch", branch],
                       cwd=str(root), check=False,
                       capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=30)
    if p.returncode != 0:
        detail = ((p.stderr or "") + (p.stdout or "")).strip()
        raise WorktreeError(
            f"invalid worktree branch name '{branch}'"
            + (f": {detail}" if detail else ""))


def _git(root: Path, args: list[str], timeout: int = 60) -> str:
    if not shutil.which("git"):
        raise WorktreeError("git is not installed or not on PATH")
    try:
        p = subprocess.run(["git", "-c", "core.quotepath=false", *args],
                           cwd=str(root), check=False,
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise WorktreeError(f"git failed: {e}") from e
    out = ((p.stdout or "") + (p.stderr or "")).strip()
    if p.returncode != 0:
        raise WorktreeError(out or f"git exited {p.returncode}")
    return out


def _git_raw(root: Path, args: list[str], timeout: int = 60) -> str:
    """`_git` without the trailing-newline strip (needed for exact patches)."""
    if not shutil.which("git"):
        raise WorktreeError("git is not installed or not on PATH")
    try:
        p = subprocess.run(["git", "-c", "core.quotepath=false", *args],
                           cwd=str(root), check=False,
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise WorktreeError(f"git failed: {e}") from e
    if p.returncode != 0:
        raise WorktreeError(
            ((p.stdout or "") + (p.stderr or "")).strip()
            or f"git exited {p.returncode}")
    return p.stdout or ""


def _git_bytes(root: Path, args: list[str], timeout: int = 60) -> bytes:
    """Binary `_git_raw` preserving exact CRLF and non-ASCII patch bytes."""
    if not shutil.which("git"):
        raise WorktreeError("git is not installed or not on PATH")
    try:
        p = subprocess.run(["git", "-c", "core.quotepath=false", *args],
                           cwd=str(root), check=False,
                           capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise WorktreeError(f"git failed: {e}") from e
    if p.returncode != 0:
        out = ((p.stdout or b"").decode("utf-8", "replace")
               + (p.stderr or b"").decode("utf-8", "replace")).strip()
        raise WorktreeError(out or f"git exited {p.returncode}")
    return p.stdout or b""


def _root(root) -> Path:
    root = Path(root).expanduser().resolve()
    try:
        return Path(_git(root, ["rev-parse", "--show-toplevel"]))
    except WorktreeError as e:
        raise WorktreeError(f"{root} is not inside a git repository") from e


def branch_name(name: str) -> str:
    """The branch a worktree create/remove pair uses for `name`."""
    safe = _safe_name(name)
    if not safe:
        raise WorktreeError("worktree name is empty")
    return f"pedacito/{safe}"


def branch_exists(root, name: str) -> bool:
    """True when the `pedacito/<name>` branch exists in this repository."""
    root = _root(root)
    return bool(_git(root, ["branch", "--list",
                            branch_name(name)]).strip())


def create(root, name: str, base: str = "HEAD",
           dirty_policy: str = "ignore") -> Path:
    """Create (or reuse) a worktree at .pedacito/worktrees/<name>.

    ``dirty_policy`` decides what happens to uncommitted user changes before
    the worktree is cut from ``base``: ``ignore`` (the historical behaviour,
    which silently leaves them behind), ``refuse`` (raise with the dirty file
    list), ``carry_over`` (apply the tracked diff and copy untracked files into
    the new worktree, leaving the root untouched), or ``stash`` (stash them
    first, so the root is clean and the worktree starts from committed HEAD).
    """
    root = _root(root)
    safe = _safe_name(name)
    if not safe:
        raise WorktreeError("worktree name is empty")
    policy = str(dirty_policy or "ignore").strip().lower()
    if policy not in ("ignore", "refuse", "carry_over", "stash"):
        raise WorktreeError(
            f"unknown dirty_policy {dirty_policy!r}; choose ignore, refuse, "
            "carry_over, or stash")
    dest = root / ".pedacito" / "worktrees" / safe
    if (dest / ".git").exists():
        return dest

    carried_diff = b""
    carried_untracked: list[str] = []
    if policy != "ignore" and is_dirty(root):
        files = dirty_files(root)
        if policy == "refuse":
            raise WorktreeError(
                "the working tree has uncommitted changes; commit or stash "
                "them first (or pass --dirty carry_over/stash). Dirty files: "
                + ", ".join(files[:20])
                + (f" (+{len(files) - 20} more)" if len(files) > 20 else ""))
        if policy == "carry_over":
            carried_diff = _git_bytes(root, ["diff", "--binary", "HEAD"])
            carried_untracked = _untracked_files(root)
        else:                          # stash
            _git(root, ["stash", "push", "-u", "-m",
                        f"pedacito:worktree:{safe}"])

    dest.parent.mkdir(parents=True, exist_ok=True)
    branch = f"pedacito/{safe}"
    _check_branch_ref(branch, root)
    branches = _git(root, ["branch", "--list", branch])
    created_branch = not branches.strip()
    try:
        if created_branch and not _has_commit(root):
            raise WorktreeError(
                "this repository has no commits yet (unborn HEAD); an isolated "
                "git worktree cannot be cut from HEAD. Use the isolated staging "
                "copy fallback or commit an initial snapshot first (never "
                "auto-commit).")
        if branches.strip():
            _git(root, ["worktree", "add", str(dest), branch])
        else:
            _git(root, ["worktree", "add", "-b", branch, str(dest), base])
        if carried_diff or carried_untracked:
            _apply_patch(dest, carried_diff)
            for rel in carried_untracked:
                src = root / rel
                if not src.is_file():
                    continue
                dst = dest / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                fileio.copy_file_atomic(src, dst)
    except BaseException:
        # Never delete a branch that existed before this call.
        _cleanup_partial(root, dest, branch if created_branch else "")
        raise
    return dest


def list_paths(root) -> list[tuple[str, str]]:
    """Return (path, branch) for every worktree of this repository."""
    root = _root(root)
    out = _git(root, ["worktree", "list", "--porcelain"])
    entries: list[tuple[str, str]] = []
    path = branch = ""
    for line in out.splitlines() + [""]:
        if line.startswith("worktree "):
            path = line[len("worktree "):].strip()
        elif line.startswith("branch "):
            branch = line[len("branch "):].strip()
        elif not line:
            if path:
                entries.append((path, branch or "(detached)"))
            path = branch = ""
    return entries


def _dirty_in_worktree(dest: Path) -> bool:
    """True when a worktree directory still has uncommitted user changes.

    Used only to translate git's refusal into an actionable Pedacito message,
    so any probe failure simply means "not known dirty"."""
    try:
        return dest.is_dir() and bool(dirty_files(dest))
    except (WorktreeError, OSError):
        return False


def remove(root, name: str, force: bool = False,
           delete_branch: bool = True) -> bool:
    """Remove the worktree .pedacito/worktrees/<name>.

    With ``delete_branch`` (the default) the matching ``pedacito/<name>``
    branch is deleted too, so a later ``create`` cannot silently start from a
    stale branch tip. Returns True when that branch was deleted, False when it
    was kept, absent, or could not be removed (best effort)."""
    root = _root(root)
    safe = _safe_name(name)
    if not safe:
        raise WorktreeError("worktree name is empty")
    dest = root / ".pedacito" / "worktrees" / safe
    args = ["worktree", "remove", str(dest)]
    if force:
        args.append("--force")
    try:
        _git(root, args)
    except WorktreeError as e:
        # A `--dirty carry_over` worktree (or any worktree edited in place)
        # has uncommitted work git refuses to discard. Translate the raw
        # `fatal: ... use --force` into an actionable Pedacito message --
        # and never drop the branch, so the work is still recoverable
        # (R2-BUG-03).
        if not force and ("contains modified or untracked files" in str(e)
                          or _dirty_in_worktree(dest)):
            raise WorktreeError(
                f"worktree '{safe}' has uncommitted changes (branch "
                f"'pedacito/{safe}' preserved); commit them there or "
                "pass --force to discard and remove.") from None
        raise
    if not delete_branch:
        return False
    branch = f"pedacito/{safe}"
    if not _git(root, ["branch", "--list", branch]).strip():
        return False
    try:
        _git(root, ["branch", "-D", branch])
        return True
    except WorktreeError:
        return False


# ---------------------------------------------------------------------------
# D8: dirty-tree handling, per-session state, collision-free branches
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WorktreeHandle:
    """Everything needed to later remove one session worktree."""

    repo_root: Path
    path: Path
    branch: str
    name: str
    session_id: str
    state_path: Path
    stash_ref: str = ""
    carried_patch: bool = False


def _is_state_path(name: str) -> bool:
    """True for Pedacito's own bookkeeping (never counts as user work)."""
    n = name.replace("\\", "/")
    while n.startswith("./"):
        n = n[2:]
    n = n.lstrip("/")
    return (n == ".pedacito" or n.startswith(".pedacito/")
            or n == ".pedacitoignore")


def _is_git_meta_path(name: str) -> bool:
    """True for the repository's own ``.git/`` directory (never user work)."""
    n = name.replace("\\", "/")
    while n.startswith("./"):
        n = n[2:]
    n = n.lstrip("/")
    return n == ".git" or n.startswith(".git/")


def is_dirty(root: Path | str) -> bool:
    """True when the working tree has any tracked or untracked user changes."""
    return bool(dirty_files(root))


def _parse_status_line(line: str) -> str:
    """One porcelain status line -> the (possibly renamed) affected path."""
    body = line[3:].strip()
    if " -> " in body:
        # `R  old -> new`: report the NEW path (the one a worktree should carry).
        body = body.rsplit(" -> ", 1)[-1]
    # git quotes non-ASCII paths (core.quotepath); unquote the common form.
    if len(body) >= 2 and body[0] == body[-1] == '"':
        body = body[1:-1].replace('\\"', '"')
    return body


def dirty_files(root: Path | str) -> list[str]:
    """The project-relative paths the working tree has modified or added,
    excluding Pedacito's own `.pedacito/` state directory."""
    root = _root(root)
    # `_git_raw` (not `_git`): porcelain status lines carry a leading space
    # for unstaged changes, which `_git`'s strip would eat and misalign.
    out = _git_raw(root, ["status", "--porcelain"])
    files: list[str] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        name = _parse_status_line(line)
        if name and not _is_state_path(name):
            files.append(name)
    return files


def _session_short(session_id: str) -> str:
    sid = _safe_name(session_id or "nosession")
    return sid[-8:] if len(sid) > 8 else (sid or "s")


_seq_lock = threading.Lock()
_seq_counter = [0]


def _next_seq() -> int:
    with _seq_lock:
        _seq_counter[0] += 1
        return _seq_counter[0]


def _untracked_files(root: Path) -> list[str]:
    """Untracked files ``carry_over`` copies into a new worktree.

    Pedacito's own bookkeeping never counts as user work (same rule as
    :func:`dirty_files` / :func:`capture_dirty_baseline`): a previous
    session's ``.pedacito/worktrees/`` checkout must never be carried into a
    new staging area -- in the parallel fan-in that is another worker's
    isolated area, not the user's tree."""
    out = _git(root, ["ls-files", "--others", "--exclude-standard"])
    return [ln for ln in out.splitlines()
            if ln.strip() and not _is_state_path(ln.strip())]


# ---------------------------------------------------------------------------
# WP-9109 (Task 9F): exact dirty-baseline capture for coding delegation
# ---------------------------------------------------------------------------

def _git_try(root: Path, args: list[str], timeout: int = 30) -> tuple[bool, str]:
    """Run git, returning ``(ok, stdout)`` without raising on a non-zero exit."""
    if not shutil.which("git"):
        return False, ""
    try:
        p = subprocess.run(["git", "-c", "core.quotepath=false", *args],
                           cwd=str(root), check=False, capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return False, ""
    if p.returncode != 0:
        return False, ""
    return True, p.stdout or ""


def _unquote(body: str) -> str:
    body = body.strip()
    if len(body) >= 2 and body[0] == body[-1] == '"':
        body = body[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return body


def _sha256_hex(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _git_status_entries(root: Path) -> list[tuple[str, str, str, str]]:
    """Parse ``git status --porcelain -uall`` into ``(x, y, old, new)`` tuples.

    ``-uall`` expands every file inside an untracked directory (``src/app.py``,
    ``notes/todo.txt``) into its own entry, so no individual file is ever
    dropped from the dirty baseline -- on an unborn ``git init`` and on a
    committed repository alike. ``x``/``y`` are the staged/unstaged short
    codes; ``old``/``new`` are the (possibly renamed) project-relative paths,
    unquoted. A rename line ``R  old -> new`` yields the two distinct paths;
    everything else repeats the one path for both. ``.git/`` and Pedacito's
    ``.pedacito/`` bookkeeping are filtered out."""
    out = _git_raw(root, ["status", "--porcelain", "-uall"])
    entries: list[tuple[str, str, str, str]] = []
    for line in out.splitlines():
        if len(line) < 4 or not line.strip():
            continue
        x, y = line[0], line[1]
        body = line[3:]
        old = new = ""
        if " -> " in body:
            left, right = body.rsplit(" -> ", 1)
            old, new = _unquote(left), _unquote(right)
        else:
            old = new = _unquote(body)
        if _is_state_path(new) or _is_state_path(old):
            continue
        if _is_git_meta_path(new) or _is_git_meta_path(old):
            continue
        entries.append((x, y, old, new))
    return entries


def _git_ls_files_stage(root: Path) -> dict[str, tuple[str, str]]:
    """The current index (staged) listing: ``{rel: (mode, blob_sha)}``."""
    out = _git_raw(root, ["ls-files", "--stage"])
    index: dict[str, tuple[str, str]] = {}
    for line in out.splitlines():
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if len(parts) >= 2:
            index[_unquote(path)] = (parts[0], parts[1])
    return index


def _index_blob_bytes(root: Path, index: dict[str, tuple[str, str]],
                      rel: str) -> bytes | None:
    entry = index.get(rel)
    if entry is None:
        return None
    return _git_bytes(root, ["cat-file", "blob", entry[1]])


def _disk_bytes(root: Path, rel: str) -> bytes | None:
    """The exact working-tree bytes of a project-relative path, or ``None``
    when absent (not a regular file). A real 0-byte file yields ``b""``."""
    p = root / rel
    try:
        if p.is_file() and not p.is_symlink():
            return p.read_bytes()
    except OSError:
        pass
    return None


@dataclass(frozen=True)
class DirtyBaseline:
    """The exact pre-delegation state of a repository, for patch-back.

    Captures the *working-tree* bytes (staged and unstaged edits alike, plus
    permitted untracked files, renames and deletions) and the *staged* (index)
    bytes, each keyed by project-relative path with exact SHA-256 hashes. The
    bytes are bounded to the dirty paths only, never the whole tree. A value of
    ``None`` means "absent" (deleted from the working tree or removed from the
    index); a real 0-byte file is recorded as ``b""``. For a non-Git directory
    (or an unborn ``git init``) ``is_git`` /
    ``has_head`` / ``head_sha`` describe the fallback case.
    """

    root: Path
    is_git: bool
    has_head: bool
    head_sha: str                       # "" when unborn or non-git
    staged: dict[str, str]              # rel -> SHA-256 of the index content
    working: dict[str, str]             # rel -> SHA-256 of the working bytes
    untracked: tuple[str, ...]          # permitted untracked rel paths
    dirty: tuple[str, ...]              # every dirty rel path, in stable order
    staged_bytes: dict[str, bytes | None]      # rel -> exact staged bytes (None = absent)
    working_bytes: dict[str, bytes | None]     # rel -> exact working bytes (None = absent)


def _capture_non_git_baseline(root: Path) -> DirtyBaseline:
    _IGNORED_PARTS = frozenset({
        "__pycache__", "node_modules", ".venv", "venv", ".git",
    })
    working_bytes: dict[str, bytes] = {}
    order: list[str] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(root).as_posix()
        if _is_state_path(rel) or rel.startswith(".git/"):
            continue
        if any(part in _IGNORED_PARTS for part in rel.split("/")):
            continue
        try:
            working_bytes[rel] = p.read_bytes()
        except OSError:
            continue
        order.append(rel)
    working = {rel: _sha256_hex(data) for rel, data in working_bytes.items()}
    return DirtyBaseline(root, False, False, "", {}, working, (), tuple(order),
                         {}, working_bytes)


def capture_dirty_baseline(root: Path | str) -> DirtyBaseline:
    """Capture the exact pre-delegation baseline of ``root``.

    In a Git repo with a commit this records, for every dirty path, the exact
    working-tree bytes (staged + unstaged edits to the same file, renames,
    deletions) and the staged (index) bytes, each with an exact SHA-256. In a
    non-Git directory or an unborn ``git init`` (no first commit) it falls back
    to a full working-tree manifest (``is_git=False`` / ``has_head=False``), so
    patch-back can still hash-verify and roll back byte-for-byte. Never stages,
    commits, stashes or otherwise mutates ``root``.
    """
    root = Path(root).expanduser().resolve()
    ok, top = _git_try(root, ["rev-parse", "--show-toplevel"])
    if not ok or not top.strip():
        return _capture_non_git_baseline(root)
    repo = Path(top.strip())

    _, head_sha = _git_try(repo, ["rev-parse", "--verify", "HEAD"])
    head_sha = head_sha.strip()
    has_head = bool(head_sha)

    entries = _git_status_entries(repo)
    index_map = _git_ls_files_stage(repo)
    staged_bytes: dict[str, bytes] = {}
    working_bytes: dict[str, bytes] = {}
    untracked: list[str] = []
    order: list[str] = []

    def add_staged(rel: str, data: bytes | None) -> None:
        if rel and not _is_state_path(rel):
            staged_bytes[rel] = data

    def add_working(rel: str, data: bytes | None) -> None:
        if rel and not _is_state_path(rel):
            working_bytes[rel] = data
            if rel not in order:
                order.append(rel)

    for x, y, old, new in entries:
        if x == "?" and y == "?":
            if not _is_state_path(new):
                untracked.append(new)
            data = _disk_bytes(repo, new)
            if data is not None:
                add_working(new, data)
            continue
        # Staged side: a rename/move or copy also removes `old` from the index.
        if x == "D":
            add_staged(old, None)
        elif x in "MARC":
            add_staged(new, _index_blob_bytes(repo, index_map, new))
            if x in "RC":
                add_staged(old, None)
        # Working side: the working tree always reflects both paths of a rename
        # (the old path is gone) and any staged/unstaged edit to the new one.
        if old and old != new:
            add_working(old, None)
        add_working(new, _disk_bytes(repo, new))

    staged = {rel: _sha256_hex(data or b"") for rel, data in staged_bytes.items()}
    working = {rel: _sha256_hex(data or b"") for rel, data in working_bytes.items()}
    return DirtyBaseline(repo, True, has_head, head_sha, staged, working,
                         tuple(untracked), tuple(order), staged_bytes,
                         working_bytes)


def _has_commit(root: Path) -> bool:
    ok, _ = _git_try(root, ["rev-parse", "--verify", "HEAD"])
    return ok


def _apply_patch(dest: Path, diff: str | bytes) -> None:
    """Apply a tracked diff (via stdin in binary mode, preserving CRLF and
    non-ASCII paths) in `dest`."""
    raw = diff if isinstance(diff, bytes) else (diff or "").encode("utf-8")
    if not raw.strip():
        return
    p = subprocess.run(
        ["git", "-c", "core.quotepath=false", "apply", "--whitespace=nowarn"],
        cwd=str(dest), input=raw, capture_output=True, timeout=60)
    if p.returncode != 0:
        err = ((p.stdout or b"").decode("utf-8", "replace")
               + (p.stderr or b"").decode("utf-8", "replace")).strip()
        raise WorktreeError(err or f"git apply exited {p.returncode}")


def _cleanup_partial(root: Path, dest: Path, branch: str) -> None:
    """Remove every trace of a half-created worktree and branch."""
    for args in (["worktree", "remove", "--force", str(dest)],
                 ["worktree", "prune"]):
        try:
            _git(root, args)
        except WorktreeError:
            pass
    if branch:
        try:
            _git(root, ["branch", "-D", branch])
        except WorktreeError:
            pass
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)


def _register_worktree(handle: WorktreeHandle, ephemeral: bool) -> None:
    """Register an ephemeral worktree with the bound session's registry."""
    if not ephemeral:
        return
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
    except Exception:
        return
    if sess is None or sess.resource_registry is None:
        return
    if str(sess.session_id) != str(handle.session_id):
        return
    try:
        sess.resource_registry.register(
            "worktree", str(handle.path),
            lambda: _remove_handle_quiet(handle))
    except Exception:
        pass


def _remove_handle_quiet(handle: WorktreeHandle) -> None:
    try:
        remove_session_worktree(handle, force=True)
    except Exception:
        pass


def create_session_worktree(
    root: Path | str,
    name: str,
    *,
    session_id: str,
    base: str = "HEAD",
    dirty_policy: str = "refuse",     # "refuse" | "carry_over" | "stash"
    ephemeral: bool = False,
) -> WorktreeHandle:
    """Create an isolated worktree for one session, handling a dirty tree.

    Branch format: ``pedacito/<safe_name>-<session_short>-<seq>``, unique even
    when two threads create worktrees with the same ``name`` at once. A dirty
    tree is refused (default), carried over (tracked diff + untracked files), or
    stashed (recorded in ``stash_ref``) per ``dirty_policy``. Any failure during
    creation cleans up the partial worktree, branch, and directory so zero stale
    artifacts remain.
    """
    repo = _root(root)
    safe = _safe_name(name)
    if not safe:
        raise WorktreeError("worktree name is empty")
    policy = str(dirty_policy or "refuse").strip().lower()
    if not _has_commit(repo):
        raise WorktreeError(
            "this repository has no commits yet (unborn HEAD); an isolated git "
            "worktree cannot be cut. Use the isolated staging copy fallback "
            "(subagent_patchback) or commit an initial snapshot first (never "
            "auto-commit).")

    carried_diff = b""
    carried_untracked: list[str] = []
    stash_ref = ""
    carried = False
    if is_dirty(repo):
        if policy == "refuse":
            files = dirty_files(repo)
            raise WorktreeError(
                "the working tree has uncommitted changes; commit or stash "
                "them first (or use --worktree with carry_over/stash). Dirty "
                "files: " + ", ".join(files[:20])
                + (f" (+{len(files) - 20} more)" if len(files) > 20 else ""))
        if policy == "carry_over":
            carried = True
            carried_diff = _git_bytes(repo, ["diff", "--binary", "HEAD"])
            carried_untracked = _untracked_files(repo)
        elif policy == "stash":
            stash_ref = _git(
                repo, ["stash", "push", "-u", "-m",
                       f"pedacito:{session_id}:{name}"])
        else:
            raise WorktreeError(
                f"unknown dirty_policy {dirty_policy!r}; choose refuse, "
                "carry_over, or stash")

    short = _session_short(session_id)
    seq = _next_seq()
    branch = f"pedacito/{safe}-{short}-{seq}"
    # Collision-free across concurrent sessions: bump until the branch is free.
    while _git(repo, ["branch", "--list", branch]).strip():
        seq = _next_seq()
        branch = f"pedacito/{safe}-{short}-{seq}"

    dest = repo / ".pedacito" / "worktrees" / f"{safe}-{short}-{seq}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    _check_branch_ref(branch, repo)
    try:
        _git(repo, ["worktree", "add", "-b", branch, str(dest), base])
        if carried:
            _apply_patch(dest, carried_diff)
            for rel in carried_untracked:
                src = repo / rel
                if not src.is_file():
                    # A collapsed nested-repo boundary (git lists it as one
                    # directory entry): never carryable as a single file, and
                    # never Pedacito bookkeeping -- skip it, never crash.
                    continue
                dst = dest / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                fileio.copy_file_atomic(src, dst)
        state_path = dest / ".pedacito" / "sessions_state" / str(session_id)
        state_path.mkdir(parents=True, exist_ok=True)
        record_owner_pid(state_path, session_id=str(session_id))
    except BaseException:
        _cleanup_partial(repo, dest, branch)
        raise

    handle = WorktreeHandle(
        repo_root=repo,
        path=dest,
        branch=branch,
        name=safe,
        session_id=str(session_id),
        state_path=state_path,
        stash_ref=stash_ref,
        carried_patch=carried,
    )
    _register_worktree(handle, ephemeral)
    # Record the worktree path in the bound session's task journal (if any) so
    # a crash rollback can clean it up.
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
        if sess is not None:
            journal = getattr(sess, "_task_journal", None)
            if journal is not None:
                journal.append("checkpoint", worktree=str(dest))
    except Exception:
        pass
    return handle


def remove_session_worktree(
    handle: WorktreeHandle,
    *,
    force: bool = True,
    delete_branch: bool = False,
) -> None:
    """Remove one session worktree (idempotent; a missing dir is a no-op)."""
    repo = handle.repo_root
    dest = handle.path
    if dest.exists() or (dest / ".git").exists():
        args = ["worktree", "remove", str(dest)]
        if force:
            args.append("--force")
        try:
            _git(repo, args)
        except WorktreeError:
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
    try:
        _git(repo, ["worktree", "prune"])
    except WorktreeError:
        pass
    if delete_branch and handle.branch:
        try:
            _git(repo, ["branch", "-D", handle.branch])
        except WorktreeError:
            pass


def _session_ids_of(worktree_dir: Path) -> list[str]:
    ss = worktree_dir / ".pedacito" / "sessions_state"
    if not ss.is_dir():
        return []
    return sorted(p.name for p in ss.iterdir() if p.is_dir())


def prune_stale(
    root: Path | str,
    *,
    active_session_ids: set[str] | None = None,
) -> list[str]:
    """Remove pedacito-managed worktrees whose session is no longer active.

    A worktree is "session-managed" when it has a per-session state dir under
    ``.pedacito/sessions_state/``. It is pruned when NONE of its session ids is
    in ``active_session_ids`` (an empty/None set means "nothing is active", so
    every session-managed worktree is pruned). Returns the removed paths.
    """
    repo = _root(root)
    active = set(active_session_ids or ())
    base = repo / ".pedacito" / "worktrees"
    pruned: list[str] = []
    if not base.is_dir():
        return pruned
    for wt_dir in sorted(base.iterdir()):
        if not wt_dir.is_dir():
            continue
        sids = _session_ids_of(wt_dir)
        if not sids:
            continue                      # not session-managed: leave it alone
        if any(s in active for s in sids):
            continue                      # still owned by a live session
        try:
            _git(repo, ["worktree", "remove", "--force", str(wt_dir)])
            pruned.append(str(wt_dir))
        except WorktreeError:
            if wt_dir.exists():
                shutil.rmtree(wt_dir, ignore_errors=True)
                pruned.append(str(wt_dir))
    try:
        _git(repo, ["worktree", "prune"])
    except WorktreeError:
        pass
    return pruned


def remove_recorded_worktree(
    root: Path | str,
    worktree_path: Path | str,
    *,
    force: bool = False,
    active_session_ids: set[str] | None = None,
    state_dir: Path | str | None = None,
) -> tuple[bool, str]:
    """Safely reclaim a recorded Pedacito-owned worktree when provably orphaned.

    Performs the containment and ownership checks any removal MUST satisfy:

    * the ``.pedacito/worktrees`` base must be a real directory (no symlink /
      junction escape), and the path must resolve inside it;
    * the worktree must carry Pedacito's ownership marker
      (``.pedacito/sessions_state/<session_id>/``).

    Removal requires an authoritative liveness proof for every owning session:
    a readable ``owner.pid`` record whose process is no longer alive, and a
    session id that is not in ``active_session_ids``/live daemon/live GUI
    registries. A worktree with no owner record, a live owner, or a dirty tree
    (unless ``force=True``) is refused. Never calls a global
    ``git worktree prune`` for unrelated registrations."""
    from . import security
    try:
        repo = _root(root)
    except WorktreeError:
        repo = Path(root).expanduser().resolve()

    # The base directory itself must be a real directory, not a link escape.
    base = repo / ".pedacito" / "worktrees"
    if base.is_symlink() or security.is_junction_or_reparse(base):
        return False, "the .pedacito/worktrees base is a link; refusing to touch it"
    try:
        resolved_repo = repo.resolve()
        resolved_base = base.resolve()
    except OSError as exc:
        return False, f"could not resolve the worktrees base: {exc}"
    if not resolved_base.is_relative_to(resolved_repo):
        return False, "the .pedacito/worktrees base escapes the repository; refusing"

    wt = Path(worktree_path)
    if wt.is_symlink() or security.is_junction_or_reparse(wt):
        return False, "worktree path is a link/reparse point; refusing to touch it"
    try:
        resolved = wt.resolve()
    except OSError as exc:
        return False, f"could not resolve worktree path: {exc}"
    if not resolved.is_relative_to(resolved_base):
        return False, ("worktree path is outside .pedacito/worktrees/; "
                       "refusing to touch it")

    # Ownership proof: a Pedacito-owned worktree carries a sessions_state dir.
    sids = _session_ids_of(resolved)
    if not sids:
        return False, "worktree has no Pedacito ownership marker; refusing"
    if resolved.parent != resolved_base:
        return False, ("worktree path is not a direct child of "
                       ".pedacito/worktrees/; refusing to touch it")

    active = set(str(s) for s in (active_session_ids or ()))
    active |= _daemon_live_session_ids(state_dir)
    active |= _gui_live_session_ids()
    if any(s in active for s in sids):
        return False, ("authoritative liveness check: session is active; "
                       "refusing cleanup")

    for sid in sids:
        owner_file = (resolved / ".pedacito" / "sessions_state" / sid
                      / "owner.pid")
        try:
            payload = json.loads(owner_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False, (
                "no authoritative cross-process ownership/liveness proof is "
                "available for this worktree/session (missing owner.pid); "
                "refusing cleanup")
        if not isinstance(payload, dict):
            return False, (
                "no authoritative cross-process ownership/liveness proof is "
                "available for this worktree/session (invalid owner.pid); "
                "refusing cleanup")
        try:
            pid = int(payload.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid <= 0:
            return False, (
                "no authoritative cross-process ownership/liveness proof is "
                "available for this worktree/session (invalid pid); "
                "refusing cleanup")
        if is_pid_alive(pid):
            return False, (
                f"authoritative liveness check: owner process {pid} for "
                f"{sid} is still alive; refusing cleanup")

    if not force and _dirty_in_worktree(resolved):
        return False, (f"worktree '{resolved.name}' has uncommitted changes; "
                       "pass force=True to discard and remove")
    try:
        name = resolved.relative_to(resolved_base).as_posix()
        ok, detail = delete_worktree_safe(repo, name, force=force,
                                          delete_branch=True)
        return bool(ok), str(detail)
    except Exception as exc:
        return False, f"could not remove worktree: {type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# WP-5404: merge-back, cherry-pick, safe delete & cross-process orphan pruning
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WorktreeMergeResult:
    """Outcome of a merge/cherry-pick from a worktree back into the main repo."""

    ok: bool
    strategy: str          # "merge" | "cherry-pick"
    worktree_name: str
    branch: str
    target_branch: str
    commits_applied: int
    deleted_worktree: bool
    conflict_files: tuple[str, ...] = ()
    detail: str = ""


@dataclass(frozen=True)
class OrphanPruneResult:
    """Cross-process-safe orphan worktree pruning report."""

    dry_run: bool
    removed: tuple[str, ...]
    skipped_active: tuple[str, ...]
    skipped_dirty: tuple[str, ...]
    skipped_unsafe: tuple[str, ...]


def record_owner_pid(state_path: Path, pid: int | None = None, *,
                     session_id: str = "") -> Path:
    """Atomically write ``state_path / "owner.pid"`` with ownership metadata.

    The file records ``{"pid", "session_id", "started_at"}`` so a later
    cross-process prune can prove (via ``is_pid_alive``) whether the session
    that created the worktree is still running. Written atomically through
    ``fileio.write``.
    """
    state_path = Path(state_path)
    payload = {
        "pid": int(pid or os.getpid()),
        "session_id": str(session_id or ""),
        "started_at": time.time(),
    }
    owner_file = state_path / "owner.pid"
    fileio.write(owner_file, json.dumps(payload, sort_keys=True))
    return owner_file


def _is_pid_alive_windows(pid: int) -> bool:
    """Windows PID liveness probe via ``kernel32`` (never ``os.kill``)."""
    process_query_limited_information = 0x1000
    still_active = 259
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int,
                                     ctypes.c_uint32)
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.GetExitCodeProcess.argtypes = (ctypes.c_void_p,
                                            ctypes.POINTER(ctypes.c_ulong))
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel32.OpenProcess(process_query_limited_information, False,
                                  int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_ulong(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def is_pid_alive(pid: int) -> bool:
    """Cross-platform PID liveness probe.

    Returns ``False`` for ``pid <= 0``. On Windows it opens the process with
    ``PROCESS_QUERY_LIMITED_INFORMATION`` and checks ``GetExitCodeProcess``
    against ``STILL_ACTIVE`` (259); on POSIX it uses ``os.kill(pid, 0)``,
    treating ``ProcessLookupError`` as dead and ``PermissionError`` as alive.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            return _is_pid_alive_windows(pid)
        except (OSError, AttributeError):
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


def _check_worktree_dir(repo: Path, dest: Path) -> str:
    """Containment/ownership safety check for one worktree path.

    Mirrors ``remove_recorded_worktree``'s guards: the ``.pedacito/worktrees``
    base must be a real directory (no symlink/junction escape) and ``dest``
    must resolve inside it without being a link itself. Returns ``""`` when
    safe, otherwise a refusal reason.
    """
    from . import security

    base = repo / ".pedacito" / "worktrees"
    if base.is_symlink() or security.is_junction_or_reparse(base):
        return "the .pedacito/worktrees base is a link; refusing to touch it"
    try:
        resolved_repo = repo.resolve()
        resolved_base = base.resolve()
    except OSError as exc:
        return f"could not resolve the worktrees base: {exc}"
    if not resolved_base.is_relative_to(resolved_repo):
        return "the .pedacito/worktrees base escapes the repository; refusing"

    if dest.is_symlink() or security.is_junction_or_reparse(dest):
        return "worktree path is a link/reparse point; refusing to touch it"
    try:
        resolved = dest.resolve()
    except OSError as exc:
        return f"could not resolve worktree path: {exc}"
    if not resolved.is_relative_to(resolved_base):
        return ("worktree path is outside .pedacito/worktrees/; "
                "refusing to touch it")
    return ""


def _worktree_branch(dest: Path) -> str:
    """The branch checked out in a worktree ("" when unknown/detached)."""
    try:
        branch = _git(dest, ["rev-parse", "--abbrev-ref", "HEAD"]).strip()
    except WorktreeError:
        return ""
    return "" if branch == "HEAD" else branch


def diff_worktree(root: Path | str, name: str, *,
                  max_chars: int = 120_000) -> dict[str, Any]:
    """Return a redacted diff of a worktree against the main repo's HEAD.

    The result is ``{ok, name, branch, base_branch, files_changed, commits,
    diff, truncated, dirty}``. ``diff`` is bounded to ``max_chars`` and
    redacted via ``safety.redact`` + ``security.redact_secrets_in_text`` so a
    preview can never leak a secret into a UI.
    """
    from . import safety, security

    repo = _root(root)
    safe = _safe_name(name)
    if not safe:
        return {"ok": False, "name": name, "detail": "worktree name is empty"}

    dest = repo / ".pedacito" / "worktrees" / safe
    reason = _check_worktree_dir(repo, dest)
    if reason:
        return {"ok": False, "name": safe, "detail": reason}
    if not (dest / ".git").exists():
        return {"ok": False, "name": safe,
                "detail": f"worktree '{safe}' does not exist"}

    branch = _worktree_branch(dest)
    base_branch = _git(repo, ["rev-parse", "--abbrev-ref", "HEAD"]).strip()
    if base_branch == "HEAD":
        base_branch = "HEAD"

    files_changed: list[str] = []
    commits: list[str] = []
    try:
        files_changed = _git(
            repo, ["diff", "--name-only", f"{base_branch}..{branch}"]
        ).splitlines() if branch else []
        commits = _git(
            repo, ["log", "--oneline", f"{base_branch}..{branch}"]
        ).splitlines() if branch else []
    except WorktreeError as exc:
        return {"ok": False, "name": safe, "branch": branch,
                "base_branch": base_branch, "files_changed": [],
                "commits": [], "diff": "", "truncated": False, "dirty": False,
                "detail": str(exc)}

    try:
        diff = _git_raw(repo, ["diff", f"{base_branch}..{branch}"]) \
            if branch else ""
    except WorktreeError as exc:
        return {"ok": False, "name": safe, "branch": branch,
                "base_branch": base_branch, "files_changed": files_changed,
                "commits": commits, "diff": "", "truncated": False,
                "dirty": False, "detail": str(exc)}

    truncated = len(diff) > max_chars
    if truncated:
        diff = diff[:max_chars]
    diff = security.redact_secrets_in_text(safety.redact(diff))

    dirty = _dirty_in_worktree(dest)
    return {"ok": True, "name": safe, "branch": branch,
            "base_branch": base_branch, "files_changed": files_changed,
            "commits": commits, "diff": diff, "truncated": truncated,
            "dirty": dirty}


def merge_worktree(
    root: Path | str,
    name: str,
    *,
    strategy: str = "merge",     # "merge" | "cherry-pick"
    target_branch: str = "",     # default: current HEAD branch of main repo
    delete_after: bool = False,
    allow_secrets: bool = False,
) -> WorktreeMergeResult:
    """Merge or cherry-pick a worktree branch back into the main repo.

    Refuses when the main repo is dirty, refuses on secret findings unless
    ``allow_secrets=True``, runs argv-only ``git merge --no-ff`` or
    ``git cherry-pick``, aborts cleanly on conflict (leaving the main repo
    clean), and optionally removes the worktree + branch on success.
    """
    from . import security

    repo = _root(root)
    safe = _safe_name(name)
    if not safe:
        return WorktreeMergeResult(False, strategy, name, "", "", 0, False,
                                   (), "worktree name is empty")
    if strategy not in ("merge", "cherry-pick"):
        return WorktreeMergeResult(False, strategy, safe, "", "", 0, False,
                                   (),
                                   f"unknown strategy {strategy!r}; choose "
                                   "'merge' or 'cherry-pick'")

    dest = repo / ".pedacito" / "worktrees" / safe
    reason = _check_worktree_dir(repo, dest)
    if reason:
        return WorktreeMergeResult(False, strategy, safe, "", "", 0, False,
                                   (), reason)
    if not (dest / ".git").exists():
        return WorktreeMergeResult(False, strategy, safe, "", "", 0, False,
                                   (), f"worktree '{safe}' does not exist")

    if is_dirty(repo):
        return WorktreeMergeResult(
            False, strategy, safe, "", "", 0, False, (),
            "the main repository has uncommitted changes; commit or stash "
            "them first")

    branch = _worktree_branch(dest)
    if not branch:
        return WorktreeMergeResult(
            False, strategy, safe, "", "", 0, False, (),
            f"worktree '{safe}' is on a detached HEAD; cannot {strategy}")

    target = str(target_branch or "").strip()
    if not target:
        target = _git(repo, ["rev-parse", "--abbrev-ref", "HEAD"]).strip()
        if target == "HEAD":
            target = "HEAD"

    try:
        commits = _git(
            repo, ["rev-list", "--reverse", f"{target}..{branch}"]
        ).split()
    except WorktreeError as exc:
        return WorktreeMergeResult(False, strategy, safe, branch, target, 0,
                                   False, (), f"could not list commits: {exc}")
    if not commits:
        return WorktreeMergeResult(
            False, strategy, safe, branch, target, 0, False, (),
            f"worktree branch '{branch}' has no commits ahead of '{target}'")

    try:
        diff = _git_raw(repo, ["diff", f"{target}..{branch}"])
    except WorktreeError as exc:
        return WorktreeMergeResult(False, strategy, safe, branch, target, 0,
                                   False, (), f"could not compute diff: {exc}")
    findings = security.scan_text_for_secrets(diff, source_label=f"{branch} diff")
    if findings and not allow_secrets:
        return WorktreeMergeResult(
            False, strategy, safe, branch, target, 0, False, (),
            "refusing to merge: the diff contains secrets (re-run with "
            "--allow-secrets to override)")

    try:
        if strategy == "merge":
            _git(repo, ["merge", "--no-ff", branch, "-m",
                        f"Merge worktree '{safe}' into {target}"])
        else:
            _git(repo, ["cherry-pick", *commits])
    except WorktreeError as exc:
        conflict_files: list[str] = []
        try:
            conflict_files = _git(
                repo, ["diff", "--name-only", "--diff-filter=U"]
            ).splitlines()
        except WorktreeError:
            conflict_files = []
        abort_cmd = (["merge", "--abort"] if strategy == "merge"
                     else ["cherry-pick", "--abort"])
        try:
            _git(repo, abort_cmd)
        except WorktreeError:
            pass
        return WorktreeMergeResult(
            False, strategy, safe, branch, target, 0, False,
            tuple(conflict_files),
            f"{strategy} aborted cleanly (working tree restored): {exc}")

    deleted = False
    if delete_after:
        deleted, _ = delete_worktree_safe(repo, safe, force=False,
                                          delete_branch=True)
    return WorktreeMergeResult(True, strategy, safe, branch, target,
                               len(commits), deleted, (), "")


def delete_worktree_safe(
    root: Path | str,
    name: str,
    *,
    force: bool = False,
    delete_branch: bool = True,
) -> tuple[bool, str]:
    """Containment-checked removal of ``.pedacito/worktrees/<name>``.

    Rejects symlink/junction escapes, refuses dirty worktrees unless
    ``force=True``, removes the worktree registration and directory, and
    optionally deletes its branch. Returns ``(ok, detail)``.
    """
    repo = _root(root)
    safe = _safe_name(name)
    if not safe:
        return False, "worktree name is empty"

    dest = repo / ".pedacito" / "worktrees" / safe
    reason = _check_worktree_dir(repo, dest)
    if reason:
        return False, reason
    if not (dest / ".git").exists():
        return False, f"worktree '{safe}' does not exist"

    if not force and _dirty_in_worktree(dest):
        return False, (f"worktree '{safe}' has uncommitted changes (branch "
                       f"'pedacito/{safe}' preserved); pass force=True to "
                       "discard and remove")

    branch = _worktree_branch(dest)

    # Pedacito's own `.pedacito/` bookkeeping (sessions_state/owner.pid) is not
    # user work, but `git worktree remove` refuses untracked files -- clear it
    # first so a clean (non-force) removal can succeed.
    bookkeeping = dest / ".pedacito"
    if bookkeeping.exists():
        shutil.rmtree(bookkeeping, ignore_errors=True)

    args = ["worktree", "remove", str(dest)]
    if force:
        args.append("--force")
    try:
        _git(repo, args)
    except WorktreeError as exc:
        if dest.exists():
            return False, f"failed to remove worktree '{safe}': {exc}"
    try:
        _git(repo, ["worktree", "prune"])
    except WorktreeError:
        pass

    if delete_branch and branch:
        try:
            _git(repo, ["branch", "-D", branch])
        except WorktreeError:
            pass

    return True, f"removed worktree '{safe}'"


def _owner_pid_alive(worktree_dir: Path, sid: str) -> bool:
    """True when a session's recorded ``owner.pid`` names a live process."""
    owner_file = (worktree_dir / ".pedacito" / "sessions_state" / sid
                  / "owner.pid")
    try:
        data = json.loads(owner_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    return is_pid_alive(pid)


def _daemon_live_session_ids(state_dir: Path | str | None) -> set[str]:
    """Live session ids from a running daemon (best-effort, never raises)."""
    live: set[str] = set()
    try:
        from . import daemon
        if daemon.read_daemon_info(state_dir) is None:
            return live
        code, body = daemon.daemon_request(
            "GET", "/v1/sessions", state_dir=state_dir, timeout=2.0)
        if code != 200:
            return live
        for ws in body.get("sessions") or []:
            sid = ws.get("session_id") if isinstance(ws, dict) else None
            if sid:
                live.add(str(sid))
    except Exception:
        pass
    return live


def _gui_live_session_ids() -> set[str]:
    """In-process GUI ``REGISTRY`` session ids (best-effort, never raises).

    Only meaningful when the GUI server runs in this process; uses
    ``sys.modules`` so a headless CLI call never imports the whole GUI stack.
    """
    import sys

    live: set[str] = set()
    core_mod = sys.modules.get("pedacito.gui.core")
    if core_mod is None:
        return live
    reg = getattr(core_mod, "REGISTRY", None)
    if reg is None:
        return live
    try:
        for sid in reg.list_ids():
            live.add(str(sid))
    except Exception:
        pass
    return live


def prune_orphaned_worktrees(
    root: Path | str,
    *,
    active_session_ids: set[str] | None = None,
    dry_run: bool = False,
    force: bool = False,
    state_dir: Path | str | None = None,
) -> OrphanPruneResult:
    """Cross-process-safe orphan worktree pruning.

    Only Pedacito-owned worktrees (carrying a
    ``.pedacito/sessions_state/<sid>/`` marker) are considered. A worktree is
    skipped when any of its session ids is live (explicit set, live daemon, or
    in-process GUI registry) or when its recorded ``owner.pid`` is still
    alive; dirty worktrees are skipped unless ``force=True``.
    """
    from . import security

    repo = _root(root)
    base = repo / ".pedacito" / "worktrees"

    empty = OrphanPruneResult(dry_run, (), (), (), ())

    if base.is_symlink() or security.is_junction_or_reparse(base):
        return OrphanPruneResult(dry_run, (), (), (), (str(base),))
    try:
        resolved_repo = repo.resolve()
        resolved_base = base.resolve()
    except OSError:
        return OrphanPruneResult(dry_run, (), (), (), (str(base),))
    if not resolved_base.is_relative_to(resolved_repo):
        return OrphanPruneResult(dry_run, (), (), (), (str(base),))
    if not base.is_dir():
        return empty

    live = set(str(s) for s in (active_session_ids or ()))
    live |= _daemon_live_session_ids(state_dir)
    live |= _gui_live_session_ids()

    removed: list[str] = []
    skipped_active: list[str] = []
    skipped_dirty: list[str] = []
    skipped_unsafe: list[str] = []

    for wt_dir in sorted(base.iterdir()):
        name = wt_dir.name
        if not wt_dir.is_dir():
            continue
        if wt_dir.is_symlink() or security.is_junction_or_reparse(wt_dir):
            skipped_unsafe.append(name)
            continue
        try:
            resolved = wt_dir.resolve()
        except OSError:
            skipped_unsafe.append(name)
            continue
        if not resolved.is_relative_to(resolved_base):
            skipped_unsafe.append(name)
            continue

        sids = _session_ids_of(wt_dir)
        if not sids:
            skipped_unsafe.append(name)
            continue

        active = any(s in live for s in sids) or any(
            _owner_pid_alive(wt_dir, s) for s in sids)
        if active:
            skipped_active.append(name)
            continue

        if not force and _dirty_in_worktree(wt_dir):
            skipped_dirty.append(name)
            continue

        if dry_run:
            removed.append(name)
            continue
        ok, _ = delete_worktree_safe(repo, name, force=force,
                                     delete_branch=True)
        if ok:
            removed.append(name)
        else:
            skipped_dirty.append(name)

    return OrphanPruneResult(dry_run, tuple(removed), tuple(skipped_active),
                             tuple(skipped_dirty), tuple(skipped_unsafe))


@dataclass(frozen=True)
class WorktreeRecoveryReport:
    """Safe startup/recovery reclamation of abandoned Pedacito resources."""

    removed: tuple[str, ...] = ()
    skipped_active: tuple[str, ...] = ()
    skipped_dirty: tuple[str, ...] = ()
    skipped_unsafe: tuple[str, ...] = ()
    orphaned_sessions: tuple[str, ...] = ()
    removed_branches: tuple[str, ...] = ()


def recover_abandoned_worktrees(
    root: Path | str,
    *,
    active_session_ids: set[str] | None = None,
    state_dir: Path | str | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> WorktreeRecoveryReport:
    """Reclaim abandoned Pedacito-owned worktrees on startup/recovery.

    Only worktrees carrying Pedacito's ownership marker are considered. Live
    sessions (explicit set, live daemon, live in-process GUI), live ``owner.pid``
    processes, and dirty worktrees (unless ``force``) are preserved. Worktrees
    without the marker (unrelated/manual worktrees) are never touched. The
    report also names the orphaned session ids so the caller can reconcile
    their abandoned model leases."""
    from . import security

    repo = _root(root)
    base = repo / ".pedacito" / "worktrees"

    def _empty() -> WorktreeRecoveryReport:
        return WorktreeRecoveryReport()

    if base.is_symlink() or security.is_junction_or_reparse(base):
        return WorktreeRecoveryReport(skipped_unsafe=(str(base),))
    try:
        resolved_repo = repo.resolve()
        resolved_base = base.resolve()
    except OSError:
        return WorktreeRecoveryReport(skipped_unsafe=(str(base),))
    if not resolved_base.is_relative_to(resolved_repo):
        return WorktreeRecoveryReport(skipped_unsafe=(str(base),))
    if not base.is_dir():
        return _empty()

    live = set(str(s) for s in (active_session_ids or ()))
    live |= _daemon_live_session_ids(state_dir)
    live |= _gui_live_session_ids()

    removed: list[str] = []
    skipped_active: list[str] = []
    skipped_dirty: list[str] = []
    skipped_unsafe: list[str] = []
    orphaned_sessions: list[str] = []
    removed_branches: list[str] = []

    for wt_dir in sorted(base.iterdir()):
        name = wt_dir.name
        if not wt_dir.is_dir():
            continue
        if wt_dir.is_symlink() or security.is_junction_or_reparse(wt_dir):
            skipped_unsafe.append(name)
            continue
        try:
            resolved = wt_dir.resolve()
        except OSError:
            skipped_unsafe.append(name)
            continue
        if not resolved.is_relative_to(resolved_base):
            skipped_unsafe.append(name)
            continue
        sids = _session_ids_of(wt_dir)
        if not sids:
            skipped_unsafe.append(name)
            continue
        active = any(s in live for s in sids) or any(
            _owner_pid_alive(wt_dir, s) for s in sids)
        if active:
            skipped_active.append(name)
            continue
        # Safety proof: every owning session needs a readable owner.pid naming
        # a provably dead process. Missing/corrupt owner metadata is not proof
        # of abandonment and is left untouched.
        proven_dead = True
        for sid in sids:
            owner_file = (wt_dir / ".pedacito" / "sessions_state" / sid
                          / "owner.pid")
            try:
                payload = json.loads(owner_file.read_text(encoding="utf-8"))
                pid = int(payload.get("pid") or 0)
            except (OSError, ValueError, TypeError, AttributeError):
                proven_dead = False
                break
            if pid <= 0 or is_pid_alive(pid):
                proven_dead = False
                break
        if not proven_dead:
            skipped_unsafe.append(name)
            continue
        # All owning sessions are provably inactive. Record them for lease
        # reconciliation even when a dirty worktree itself is preserved.
        for sid in sids:
            if sid not in orphaned_sessions:
                orphaned_sessions.append(sid)
        if not force and _dirty_in_worktree(wt_dir):
            skipped_dirty.append(name)
            continue
        if dry_run:
            removed.append(name)
            continue
        branch = _worktree_branch(wt_dir)
        ok, _ = delete_worktree_safe(repo, name, force=force,
                                     delete_branch=True)
        if ok:
            removed.append(name)
            if branch:
                removed_branches.append(branch)
        else:
            skipped_dirty.append(name)

    return WorktreeRecoveryReport(
        tuple(removed), tuple(skipped_active), tuple(skipped_dirty),
        tuple(skipped_unsafe), tuple(orphaned_sessions),
        tuple(removed_branches))


reclaim_abandoned_worktrees = recover_abandoned_worktrees
recover_orphaned_worktrees = recover_abandoned_worktrees
