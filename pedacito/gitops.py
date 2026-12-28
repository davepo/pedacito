"""Guided, opt-in git and pull-request workflows.

    st = gitops.status_hunks(root)          # branch + staged/unstaged diffs
    gitops.stage_files(root, ["src/app.py"])
    msg = gitops.draft_commit_message(root, client, cfg)
    gitops.create_commit(root, msg)         # scans the staged diff first

Safety rules, by construction:

* every `git` and `gh` call is an argv list with ``shell=False``;
* nothing here ever pushes (no ``git push``, no ``--force``), so a commit is
  local until the user pushes it themselves;
* every path from a caller is validated with
  :func:`pedacito.security.resolve_safe_path` before it reaches `git`;
* the staged diff is scanned with
  :func:`pedacito.security.scan_text_for_secrets` before every commit, and the
  branch diff before a pull request, so a key cannot ride along unnoticed;
* Pedacito runtime artifacts (`.pedacito/` sessions, checkpoints, journals,
  events, traces, `index.db`, `sessions.db`, `*.pedacito-tmp`, `pytest-of-*/`)
  are refused at staging, commit and pull-request time
  (:func:`find_pedacito_artifacts`), so local sessions can never be pushed.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fnmatch
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from . import fileio, security

__all__ = [
    "GitOpsError",
    "CommitStaleError",
    "status_hunks",
    "init_repo",
    "projected_stage_all_tree",
    "stage_all_preview",
    "scan_diff_for_secrets",
    "stage_files",
    "stage_all_files",
    "unstage_files",
    "find_pedacito_artifacts",
    "scan_staged_secrets",
    "draft_commit_message",
    "create_commit",
    "create_branch",
    "draft_pr",
    "create_pr",
    "is_git_lfs_pointer",
    "lfs_pointer_files",
    "lfs_status",
    "lfs_track",
    "lfs_pull",
    "submodule_status",
    "list_submodules",
    "submodule_add",
    "submodule_init",
    "submodule_update",
    "submodule_sync",
    "commit_signing_status",
]

# W024: re-export the canonical Git-LFS pointer detector so git callers share
# one byte-exact definition with fileio/index/edits.
is_git_lfs_pointer = fileio.is_git_lfs_pointer

_TIMEOUT = 60
_MAX_DIFF_CHARS = 12000
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_CONVENTIONAL_RE = re.compile(
    r"^(?:feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)"
    r"(?:\([^)]+\))?: \S")
_DOC_EXTS = {".md", ".rst", ".txt", ".adoc"}


class GitOpsError(RuntimeError):
    """A guided git operation was refused or failed."""


class CommitStaleError(GitOpsError):
    """The approved commit preview drifted from the repository state (W030)."""

    stale = True

    def __init__(self, message: str, *, tree: str = "", branch: str = ""):
        super().__init__(message)
        self.tree = tree
        self.branch = branch


# --- process plumbing ----------------------------------------------------------

def _run(argv: list[str], root: Path, timeout: int = _TIMEOUT,
         extra_env: dict[str, str] | None = None):
    """Run `argv` as a list in `root`; never through a shell."""
    exe = shutil.which(argv[0])
    if not exe:
        raise GitOpsError(
            f"`{argv[0]}` is not installed or not on PATH.")
    env = dict(os.environ)
    env.update({
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "LC_ALL": "C",
        "NO_COLOR": "1",
        "GH_PROMPT_DISABLED": "1",
    })
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    try:
        return subprocess.run(
            [exe, *argv[1:]], cwd=str(root), shell=False,
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, env=env,
            stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitOpsError(f"`{argv[0]}` failed to start: {exc}") from exc


def _git(root: Path, *args: str, timeout: int = _TIMEOUT,
         extra_env: dict[str, str] | None = None):
    return _run(["git", *args], root, timeout=timeout, extra_env=extra_env)


def _gh(root: Path, *args: str, timeout: int = _TIMEOUT):
    return _run(["gh", *args], root, timeout=timeout)


def _output(proc) -> str:
    return ((proc.stdout or "") + (proc.stderr or "")).strip()


def _require_repo(root) -> Path:
    """The resolved root, when it is inside a git work tree."""
    try:
        resolved = Path(root).expanduser().resolve()
    except OSError as exc:
        raise GitOpsError(f"project root could not be resolved: {root} ({exc})")
    if not resolved.is_dir():
        raise GitOpsError(f"project root is not a directory: {resolved}")
    proc = _git(resolved, "rev-parse", "--is-inside-work-tree")
    if proc.returncode != 0 or (proc.stdout or "").strip() != "true":
        raise GitOpsError(f"{resolved} is not a git repository.")
    return resolved


def init_repo(root) -> dict:
    """Initialize a Git repository at `root` (R1-NEW-07).

    Never overwrites an existing repository and never commits anything."""
    try:
        resolved = Path(root).expanduser().resolve()
    except OSError as exc:
        raise GitOpsError(f"project root could not be resolved: {root} ({exc})")
    if not resolved.is_dir():
        raise GitOpsError(f"project root is not a directory: {resolved}")
    check = _git(resolved, "rev-parse", "--is-inside-work-tree")
    if check.returncode == 0 and (check.stdout or "").strip() == "true":
        return {"ok": True, "initialized": False, "root": str(resolved)}
    proc = _git(resolved, "init", "-b", "main")
    if proc.returncode != 0:
        proc = _git(resolved, "init")
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`git init` failed.")
    return {"ok": True, "initialized": True, "root": str(resolved)}


def _current_branch(root: Path) -> str:
    proc = _git(root, "symbolic-ref", "--short", "HEAD")
    if proc.returncode == 0:
        return (proc.stdout or "").strip()
    return ""


def _write_tree(root: Path, *, extra_env: dict[str, str] | None = None) -> str:
    proc = _git(root, "write-tree", extra_env=extra_env)
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`git write-tree` failed.")
    return (proc.stdout or "").strip()


# --- status --------------------------------------------------------------------

def _parse_branch_header(header: str) -> str:
    """Extract the branch name from a `git status -b` header line.

    Returns ``""`` for detached HEAD (`HEAD`, `HEAD (no branch)`), and strips
    `No commits yet on ` / `Initial commit on ` for unborn branches.
    """
    head = str(header or "").strip()
    if not head:
        return ""
    if head.startswith("No commits yet on "):
        return head[len("No commits yet on "):].strip()
    if head.startswith("Initial commit on "):
        return head[len("Initial commit on "):].strip()
    if head == "HEAD" or head.startswith("HEAD "):
        return ""
    return head.split("...")[0].split(" ")[0]


def _parse_status(text: str) -> dict:
    branch = ""
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []
    conflicts: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            branch = _parse_branch_header(line[3:])
            continue
        if len(line) < 3:
            continue
        code, path = line[:2], line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1].strip()
        path = path.strip('"')
        if not path:
            continue
        if code == "??":
            untracked.append(path)
            continue
        if "U" in code or code in ("AA", "DD"):
            conflicts.append(path)
        if code[0] not in " ?":
            staged.append(path)
        if code[1] != " ":
            unstaged.append(path)
    return {
        "branch": branch,
        "staged": sorted(dict.fromkeys(staged)),
        "unstaged": sorted(dict.fromkeys(unstaged)),
        "untracked": sorted(dict.fromkeys(untracked)),
        "conflicts": sorted(dict.fromkeys(conflicts)),
    }


def _diff_path(header_line: str) -> str:
    text = header_line[len("diff --git "):].strip()
    match = re.match(r"^a/(.+?) b/(.+)$", text)
    return match.group(2) if match else text


def _parse_diffs(text: str) -> dict[str, str]:
    """{project-relative path: unified diff block}."""
    out: dict[str, str] = {}
    current = ""
    chunks: list[str] = []
    for line in text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if current:
                out[current] = "".join(chunks)
            current = _diff_path(line.rstrip("\r\n"))
            chunks = [line]
        elif current:
            chunks.append(line)
    if current:
        out[current] = "".join(chunks)
    return out


def status_hunks(root) -> dict:
    """Branch, dirty state and the per-file diffs of the working tree."""
    resolved = _require_repo(root)
    proc = _git(resolved, "status", "--porcelain=v1", "-b")
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`git status` failed.")
    parsed = _parse_status(proc.stdout or "")

    cached = _git(resolved, "diff", "--cached", "--no-color", "--unified=3")
    if cached.returncode != 0:
        raise GitOpsError(_output(cached) or "`git diff --cached` failed.")
    work = _git(resolved, "diff", "--no-color", "--unified=3")
    if work.returncode != 0:
        raise GitOpsError(_output(work) or "`git diff` failed.")

    staged_diffs = _parse_diffs(cached.stdout or "")
    unstaged_diffs = _parse_diffs(work.stdout or "")
    paths = sorted(set(staged_diffs) | set(unstaged_diffs)
                   | set(parsed["staged"]) | set(parsed["unstaged"]))
    hunks = {
        path: {"staged": staged_diffs.get(path, ""),
               "unstaged": unstaged_diffs.get(path, "")}
        for path in paths
    }
    dirty = bool(parsed["staged"] or parsed["unstaged"]
                 or parsed["untracked"] or parsed["conflicts"])
    return {
        "ok": True,
        "root": str(resolved),
        **parsed,
        "dirty": dirty,
        "hunks": hunks,
        "diffs": hunks,
        "staged_diff": cached.stdout or "",
        "unstaged_diff": work.stdout or "",
    }


# --- staging -------------------------------------------------------------------

def _safe_relative(root: Path, raw) -> str:
    """A project-relative POSIX path, or GitOpsError for anything unsafe."""
    try:
        safe = security.resolve_safe_path(root, raw)
        rel = safe.relative_to(root).as_posix()
    except (security.SecurityError, OSError, ValueError) as exc:
        raise GitOpsError(f"refusing unsafe path {raw!r}: {exc}") from exc
    if rel in ("", "."):
        raise GitOpsError(f"refusing the project root as a file path: {raw!r}")
    if rel == ".git" or rel.startswith(".git/"):
        raise GitOpsError("refusing to stage or unstage git internals (.git/).")
    return rel


def _safe_paths(root: Path, paths) -> list[str]:
    if isinstance(paths, (str, Path)):
        paths = [paths]
    rels: list[str] = []
    for raw in paths or []:
        rel = _safe_relative(root, raw)
        if rel not in rels:
            rels.append(rel)
    if not rels:
        raise GitOpsError("no file paths were given.")
    return rels


# --- Pedacito artifact guard (WP-9013 / E-07) ------------------------------------
#
# `.pedacito/` holds local sessions, checkpoints, journals, events, traces and
# the index/session databases. None of it may ever be staged, committed or
# pushed to a remote. The guard runs at every guided mutation point; a path
# already kept out by `.git/info/exclude` never reaches git status in the
# first place, so the normal flow is unaffected.

_ARTIFACT_GLOBS = ("*.pedacito-tmp", "pytest-of-*")


def _is_pedacito_artifact(rel: str) -> bool:
    parts = [p for p in str(rel or "").replace("\\", "/").split("/")
             if p not in ("", ".")]
    for part in parts:
        if part == ".pedacito":
            return True
        if any(fnmatch.fnmatch(part, g) for g in _ARTIFACT_GLOBS):
            return True
    return False


def find_pedacito_artifacts(paths) -> list[str]:
    """The Pedacito runtime-artifact paths among `paths` (deduplicated).

    Accepts project-relative POSIX or Windows-style paths (a string or an
    iterable); matches `.pedacito/` at any depth, `*.pedacito-tmp` scratch
    files and `pytest-of-*/` temp trees. Pure path inspection: no git call.
    """
    if isinstance(paths, (str, Path)):
        paths = [paths]
    out: list[str] = []
    for raw in paths or []:
        rel = str(raw).replace("\\", "/").strip()
        while rel.startswith("./"):
            rel = rel[2:]
        rel = rel.strip("/")
        if rel and _is_pedacito_artifact(rel) and rel not in out:
            out.append(rel)
    return out


def _artifact_refusal(paths: list[str], action: str) -> GitOpsError:
    listed = ", ".join(repr(p) for p in paths[:10])
    more = f" (+{len(paths) - 10} more)" if len(paths) > 10 else ""
    return GitOpsError(
        f"refusing to {action}: Pedacito runtime artifact(s) in the change: "
        f"{listed}{more}.\n"
        "  .pedacito/ holds local sessions, checkpoints, journals and "
        "indexes; it must never be committed or pushed.\n"
        "  Unstage them (`git restore --staged <path>`) and keep them "
        "ignored via .git/info/exclude (workspace.ensure registers them "
        "automatically).")


def _staged_paths(root: Path) -> list[str]:
    proc = _git(root, "diff", "--cached", "--name-only", "-z")
    if proc.returncode != 0:
        raise GitOpsError(
            _output(proc) or "`git diff --cached --name-only` failed.")
    return [p for p in (proc.stdout or "").split("\0") if p]


def stage_files(root, paths) -> dict:
    """Stage validated project-relative paths."""
    resolved = _require_repo(root)
    rels = _safe_paths(resolved, paths)
    artifacts = find_pedacito_artifacts(rels)
    if artifacts:
        raise _artifact_refusal(artifacts, "stage")
    proc = _git(resolved, "add", "--", *rels)
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`git add` failed.")
    return {"ok": True, "staged": rels}


def _is_malformed_windows_path(path: str) -> bool:
    """True for an NTFS-invalid repo-relative name (trailing space/dot, ADS)."""
    if os.name != "nt":
        return False
    rel = str(path).replace("\\", "/")
    for part in rel.split("/"):
        if not part:
            continue
        if part != part.rstrip(" ."):
            return True
        if ":" in part:
            return True
    return False


def _malformed_paths(root: Path) -> list[str]:
    """Dirty/untracked paths git cannot stage on Windows (best effort)."""
    if os.name != "nt":
        return []
    proc = _git(root, "status", "--porcelain=v1", "-z")
    if proc.returncode != 0:
        return []
    entries = (proc.stdout or "").split("\0")
    paths: list[str] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if not entry or len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if code[0] in "RC" or code[1] in "RC":
            i += 1                   # the rename/copy source follows in -z
        if _is_malformed_windows_path(path) and path not in paths:
            paths.append(path)
    return paths


def _paths_from_git_error(text: str) -> list[str]:
    """Malformed paths named by git's own `open("...")` / `stat("...")` error."""
    found: list[str] = []
    for match in re.finditer(r'(?:open|stat|lstat)\("([^"]+)"\)',
                             text or ""):
        path = match.group(1)
        if _is_malformed_windows_path(path) and path not in found:
            found.append(path)
    return found


def _malformed_stage_error(paths: list[str]) -> GitOpsError:
    listed = ", ".join(repr(p) for p in paths[:10])
    more = f" (+{len(paths) - 10} more)" if len(paths) > 10 else ""
    return GitOpsError(
        f"cannot stage malformed Windows filename(s): {listed}{more}.\n"
        "  A name with a trailing space or dot (or an NTFS stream ':') cannot "
        "be added by git.\n"
        "  Remove the offending file, or add it to .gitignore, then retry.")


def _validate_stage_all(resolved: Path) -> None:
    # `git add -A` would sweep in an unignored .pedacito/ tree; refuse first.
    status = _git(resolved, "status", "--porcelain=v1")
    if status.returncode == 0:
        parsed = _parse_status(status.stdout or "")
        artifacts = find_pedacito_artifacts(
            parsed["staged"] + parsed["unstaged"] + parsed["untracked"])
        if artifacts:
            raise _artifact_refusal(artifacts, "stage every change")
    malformed = _malformed_paths(resolved)
    if malformed:
        raise _malformed_stage_error(malformed)


def _add_all(resolved: Path, *, extra_env: dict[str, str] | None = None) -> None:
    proc = _git(resolved, "add", "-A", "--", ".", extra_env=extra_env)
    if proc.returncode != 0:
        output = _output(proc)
        malformed = _paths_from_git_error(output) or _malformed_paths(resolved)
        if malformed:
            raise _malformed_stage_error(malformed)
        if "adding files failed" in output.lower():
            raise GitOpsError(
                "cannot stage every change: git refused a file (often a "
                "malformed Windows name with a trailing space or dot).\n"
                "  Run `git status` and remove or ignore the offending path, "
                "then retry.")
        raise GitOpsError(output or "`git add -A` failed.")


def stage_all_files(root) -> dict:
    """Stage every change (including deletions) in the repository."""
    resolved = _require_repo(root)
    _validate_stage_all(resolved)
    _add_all(resolved)
    return {"ok": True}


def _git_index_file(resolved: Path) -> Path:
    proc = _git(resolved, "rev-parse", "--git-path", "index")
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "could not locate the git index.")
    path = Path((proc.stdout or "").strip())
    return path if path.is_absolute() else resolved / path


@contextlib.contextmanager
def _temp_index_env(resolved: Path):
    """A throwaway copy of the current index, never touching the real one."""
    with tempfile.TemporaryDirectory(prefix="pedacito-index-") as tmp:
        target = Path(tmp) / "index"
        source = _git_index_file(resolved)
        try:
            if source.is_file():
                shutil.copyfile(source, target)
        except OSError as exc:
            raise GitOpsError(f"could not copy the git index: {exc}") from exc
        yield {"GIT_INDEX_FILE": str(target)}


def _stage_all_projection(resolved: Path) -> tuple[str, str]:
    """(projected tree hash, projected staged diff) without mutating the index."""
    _validate_stage_all(resolved)
    with _temp_index_env(resolved) as env:
        _add_all(resolved, extra_env=env)
        tree = _write_tree(resolved, extra_env=env)
        diff = _git(resolved, "diff", "--cached", "--no-color", "--unified=0",
                    extra_env=env)
        if diff.returncode != 0:
            raise GitOpsError(_output(diff) or "`git diff --cached` failed.")
        return tree, diff.stdout or ""


def projected_stage_all_tree(root) -> str:
    """The exact tree a `stage_all` commit would produce (W030 preview)."""
    resolved = _require_repo(root)
    tree, _ = _stage_all_projection(resolved)
    return tree


def stage_all_preview(root) -> dict:
    """Projected `stage_all` tree hash and diff without mutating the index."""
    resolved = _require_repo(root)
    tree, diff = _stage_all_projection(resolved)
    return {"tree": tree, "diff": diff}


def unstage_files(root, paths) -> dict:
    """Unstage validated paths, keeping the working-tree changes."""
    resolved = _require_repo(root)
    rels = _safe_paths(resolved, paths)
    proc = _git(resolved, "restore", "--staged", "--", *rels)
    if proc.returncode != 0:
        # `git restore` is newer than the `git reset` fallback; an unborn
        # branch also needs the fallback's different semantics.
        proc = _git(resolved, "reset", "--", *rels)
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`git restore --staged` failed.")
    return {"ok": True, "unstaged": rels}


# --- secret pre-flight ---------------------------------------------------------

_DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _git_diff_path(line: str, prefix: str) -> str:
    raw = line[len(prefix):].rstrip("\r\n").strip()
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        raw = raw[1:-1]
        raw = re.sub(r"\\([0-7]{3})",
                     lambda m: chr(int(m.group(1), 8)), raw)
        raw = (raw.replace('\\"', '"').replace("\\\\", "\\")
               .replace("\\t", "\t").replace("\\n", "\n"))
    if raw == "/dev/null":
        return ""
    if raw.startswith(("a/", "b/")):
        raw = raw[2:]
    return raw


def _scan_diff_for_secrets(diff_text: str) -> list:
    """Scan only added lines, attributed to the real `filename:line` (R1-NEW-09)."""
    findings: list = []
    path = ""
    new_lineno: int | None = None
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            path = ""
            new_lineno = None
            continue
        if line.startswith("+++ "):
            path = _git_diff_path(line, "+++ ")
            new_lineno = None
            continue
        if line.startswith("@@ "):
            match = _DIFF_HUNK_RE.match(line)
            new_lineno = int(match.group(1)) if match else None
            continue
        if new_lineno is None:
            continue
        if line.startswith("+"):
            content = line[1:].rstrip("\r\n")
            if content:
                for finding in security.scan_text_for_secrets(
                        content, path or "<staged diff>"):
                    findings.append(dataclasses.replace(
                        finding, file=path or finding.file,
                        line=new_lineno + finding.line - 1))
            new_lineno += 1
        elif line.startswith("-"):
            continue
        elif line.startswith(" "):
            new_lineno += 1
        elif line.startswith("\\"):
            continue
    return findings


def scan_staged_secrets(root, *, stage_all: bool = False) -> list:
    """Secret findings in the staged (or projected stage-all) diff, keyed to
    the real project-relative `filename:line`."""
    resolved = _require_repo(root)
    if stage_all:
        _, diff_text = _stage_all_projection(resolved)
    else:
        proc = _git(resolved, "diff", "--cached", "--no-color", "--unified=0")
        if proc.returncode != 0:
            raise GitOpsError(_output(proc) or "`git diff --cached` failed.")
        diff_text = proc.stdout or ""
    return _scan_diff_for_secrets(diff_text)


def scan_diff_for_secrets(diff_text: str) -> list:
    """Secret findings in a unified diff, attributed to real filename:line."""
    return _scan_diff_for_secrets(diff_text)


def _describe_findings(findings, limit: int = 8) -> str:
    rows = [
        f"  - {finding.kind} at {finding.file}:{finding.line} "
        f"({finding.masked_preview})"
        for finding in findings[:limit]
    ]
    extra = len(findings) - len(rows)
    if extra > 0:
        rows.append(f"  - and {extra} more finding(s)")
    return "\n".join(rows)


def _secret_refusal(findings, action: str) -> GitOpsError:
    return GitOpsError(
        f"refusing to {action}: the diff contains possible secret material.\n"
        + _describe_findings(findings)
        + "\nRemove the secret from the change, or use the explicit "
          "allow-secrets override when you are sure it is not a real "
          "credential.")


# --- commit drafting -----------------------------------------------------------

def _scope(paths: list[str]) -> str:
    dirs = {str(Path(p).parent.as_posix()) for p in paths}
    dirs.discard(".")
    if len(dirs) == 1:
        return next(iter(dirs))
    return ""


def _offline_commit_message(status: dict) -> str:
    """Deterministic Conventional Commit subject from the staged change."""
    files = list(status.get("staged") or [])
    if not files:
        raise GitOpsError("nothing is staged; stage a file first.")
    diff = "\n".join(
        (block or {}).get("staged", "")
        for block in (status.get("hunks") or {}).values())
    is_new = "new file mode" in diff
    is_deleted = bool(re.search(r"^deleted file mode", diff, re.MULTILINE))
    kind = "docs" if all(Path(p).suffix.lower() in _DOC_EXTS for p in files) \
        else "test" if all("test" in Path(p).name.lower() for p in files) \
        else "feat" if is_new else "chore"
    scope = _scope(files)
    prefix = f"{kind}({scope})" if scope else kind
    if len(files) > 1:
        return f"{prefix}: update {len(files)} files"
    stem = Path(files[0]).stem or files[0]
    verb = "remove" if is_deleted else "add" if is_new else "update"
    return f"{prefix}: {verb} {stem}"


def _pick_conventional(text: str) -> str:
    for raw in str(text or "").replace("\r\n", "\n").splitlines():
        line = raw.strip().strip("`").strip()
        line = re.sub(r"^(?:[-*]|\d+[.)])\s+", "", line)
        if _CONVENTIONAL_RE.match(line):
            return line[:100]
    return ""


def _bounded_diff(status: dict, *, staged: bool = True) -> str:
    key = "staged" if staged else "unstaged"
    text = "\n".join(
        (block or {}).get(key, "")
        for block in (status.get("hunks") or {}).values())
    if len(text) > _MAX_DIFF_CHARS:
        text = text[:_MAX_DIFF_CHARS] + "\n[diff truncated]"
    return text


def _chat_without_thinking(client, messages, **kwargs):
    """Call `client.chat` with `disable_thinking=True` when it accepts it.

    Minimal client objects may not take the keyword; those get the plain call.
    """
    try:
        return client.chat(messages, disable_thinking=True, **kwargs)
    except TypeError:
        return client.chat(messages, **kwargs)


def draft_commit_message(root, client=None, cfg=None, *,
                         stage_all: bool = False) -> str:
    """A concise Conventional Commit message for the staged change.

    `client` is an LLMClient-like object; when it is None (the `--no-model`
    path) or its call fails, the deterministic offline message is returned, so
    committing never depends on a running model server. With `stage_all=True`
    the draft previews every working-tree change without staging anything.
    """
    resolved = _require_repo(root)
    status = status_hunks(resolved)
    if stage_all:
        staged = sorted(dict.fromkeys(
            list(status["staged"]) + list(status["unstaged"])
            + list(status["untracked"])))
        if not staged:
            raise GitOpsError("nothing is staged; stage a file first.")
        status = dict(status)
        status["staged"] = staged
        hunks = status.get("hunks") or {}
        status["hunks"] = {
            path: {"staged": ((hunks.get(path) or {}).get("staged") or "")
                             + ((hunks.get(path) or {}).get("unstaged") or "")}
            for path in staged
        }
        status["staged_diff"] = ((status.get("staged_diff") or "")
                                 + (status.get("unstaged_diff") or ""))
    elif not status["staged"]:
        raise GitOpsError("nothing is staged; stage a file first.")
    offline = _offline_commit_message(status)
    if client is None:
        return offline
    if cfg is not None:
        try:
            from . import roles
            client = roles.client_for(cfg, "summarizer", client)
        except Exception:
            pass
    if client is None:
        return offline
    files = "\n".join(f"- {path}" for path in status["staged"])
    messages = [
        {"role": "system", "content": (
            "You write one concise Conventional Commit subject line for the "
            "staged change. Reply with exactly one line, no code fence and no "
            "explanation: <type>(<scope>): <summary>. Types: feat, fix, docs, "
            "style, refactor, perf, test, build, ci, chore, revert. Use a "
            "scope only when it is obvious.")},
        {"role": "user", "content": (
            f"Branch: {status['branch'] or '(detached)'}\n"
            f"Staged files:\n{files}\n\n"
            f"Staged diff:\n{_bounded_diff(status)}")},
    ]
    try:
        raw = _chat_without_thinking(client, messages, max_tokens=120)
        if not str(raw or "").strip():
            # A reasoning model that ignores `disable_thinking` can spend the
            # whole budget thinking; retry once with more room for the reply.
            raw = _chat_without_thinking(client, messages, max_tokens=512)
    except Exception:
        return offline
    if isinstance(raw, dict):
        raw = (raw.get("message") or raw.get("subject")
               or raw.get("title") or "")
    return _pick_conventional(raw) or offline


# --- commits and branches ------------------------------------------------------

_CONFLICT_MARKER_RE = re.compile(
    r"^(?:<{7}(?:$|\s+(?!SEARCH\b).*)|>{7}(?:$|\s+(?!REPLACE\b).*))")


def _find_staged_conflict_markers(root: Path) -> list[tuple[str, int, str]]:
    """Return [(path, line_no, marker_line)] for leftover merge conflict markers
    in staged files (ignoring Pedacito's `<<<<<<< SEARCH` / `>>>>>>> REPLACE`
    edit-protocol tokens)."""
    hits: list[tuple[str, int, str]] = []
    for rel in _staged_paths(root):
        proc = _git(root, "show", f":{rel}")
        if proc.returncode != 0:
            continue
        content = proc.stdout or ""
        if "\x00" in content:
            continue
        for lineno, raw_line in enumerate(content.splitlines(), 1):
            line = raw_line.rstrip("\r\n")
            if _CONFLICT_MARKER_RE.match(line):
                hits.append((rel, lineno, line[:80]))
                if len(hits) >= 10:
                    return hits
    return hits


def _restore_git_index(resolved: Path, data: bytes | None) -> None:
    path = _git_index_file(resolved)
    try:
        if data is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(data)
    except OSError:
        pass


def commit_signing_status(root) -> dict:
    """Inspect Git commit-signing configuration (GPG/SSH) for `root`.

    Reads `commit.gpgsign`, `gpg.format` (`openpgp` default, `ssh`, `x509`),
    `user.signingkey`, `gpg.program` / `gpg.ssh.program`, and `user.name` /
    `user.email` through argv-only `git config --get` calls. Reports whether
    signing is enabled/configured and whether the configured program/key can
    plausibly be used (never runs a signing operation itself).
    """
    resolved = _require_repo(root)

    def cfg_get(key: str) -> str:
        proc = _git(resolved, "config", "--get", key)
        if proc.returncode != 0:
            return ""
        return (proc.stdout or "").strip()

    raw_format = cfg_get("gpg.format").lower() or "openpgp"
    if raw_format == "gpg":
        raw_format = "openpgp"
    if raw_format not in ("openpgp", "ssh", "x509"):
        raw_format = raw_format or "openpgp"
    signing_key = cfg_get("user.signingkey")
    gpgsign_raw = cfg_get("commit.gpgsign").lower()
    enabled = gpgsign_raw in ("true", "yes", "on", "1")
    user_name = cfg_get("user.name")
    user_email = cfg_get("user.email")
    reasons: list[str] = []

    if raw_format == "ssh":
        program = cfg_get("gpg.ssh.program") or (shutil.which("ssh-keygen") or "")
        program_available = _program_available(program)
        key = signing_key
        key_exists: bool | None = None
        default_cmd = cfg_get("gpg.ssh.defaultKeyCommand")
        if key and not key.startswith("key::"):
            try:
                p = Path(key).expanduser()
                path_like = (p.is_absolute() or os.sep in key
                             or (os.altsep and os.altsep in key)
                             or key.startswith(("~", "./", "../")))
                if path_like:
                    key_exists = p.is_file()
                    if not key_exists:
                        reasons.append(f"SSH signing key not found: {key}")
            except OSError:
                key_exists = False
                reasons.append(f"SSH signing key not readable: {key}")
        if not program_available:
            reasons.append("ssh-keygen / gpg.ssh.program is not available")
        if not key and not default_cmd:
            reasons.append("SSH signing requires user.signingkey or "
                           "gpg.ssh.defaultKeyCommand")
        available = bool(program_available and (key or default_cmd)
                         and (key_exists is not False))
    elif raw_format == "openpgp":
        configured_prog = cfg_get("gpg.program")
        program = configured_prog or (shutil.which("gpg")
                                      or shutil.which("gpg2") or "")
        program_available = _program_available(program)
        if not program_available:
            if configured_prog:
                reasons.append(f"gpg.program not found: {configured_prog}")
            else:
                reasons.append("gpg executable is not available")
        key = signing_key
        key_exists = None
        available = bool(program_available)
        if available and not key:
            reasons.append("user.signingkey is not set; git will use the "
                           "default GPG key")
    else:  # x509 / smimesign or custom
        configured_prog = cfg_get("gpg.x509.program") or cfg_get("gpg.program")
        program = configured_prog or (shutil.which("gpgsm") or "")
        program_available = _program_available(program)
        key = signing_key
        key_exists = None
        if not program_available:
            reasons.append("x509 signing program is not available")
        available = bool(program_available)

    return {
        "ok": True,
        "root": str(resolved),
        "enabled": enabled,
        "configured": bool(signing_key or enabled),
        "format": raw_format,
        "gpg_format": raw_format,
        "method": raw_format,
        "signing_key": signing_key,
        "user_signingkey": signing_key,
        "key": signing_key,
        "key_exists": key_exists,
        "program": program,
        "gpg_program": program,
        "program_available": bool(program_available),
        "available": bool(available),
        "signing_available": bool(available),
        "gpg_sign": enabled,
        "commit_gpgsign": enabled,
        "user_name": user_name,
        "user_email": user_email,
        "signed_off_by": (f"{user_name} <{user_email}>"
                          if user_name and user_email else ""),
        "reason": "; ".join(reasons),
        "reasons": list(reasons),
    }


def _program_available(program: str) -> bool:
    text = str(program or "").strip()
    if not text:
        return False
    if os.path.isabs(text) or os.sep in text or (os.altsep and os.altsep in text):
        return Path(text).expanduser().is_file()
    return bool(shutil.which(text))


def _resolve_commit_signing(root: Path, signing, gpg_sign,
                            ) -> tuple[bool, str, str, dict]:
    """Return (want_sign, key_arg, method, status) validating config/key.

    `signing`/`gpg_sign` accept bool or string. A string in
    ("gpg", "openpgp", "ssh", "x509") selects an explicit method; any other
    non-empty string is treated as an explicit signing key id/path.
    """
    def _truthy(value) -> bool:
        if value is None or value is False:
            return False
        if isinstance(value, str):
            return value.strip().lower() not in ("", "false", "no", "0", "off",
                                                 "none")
        return bool(value)

    want = _truthy(signing) or _truthy(gpg_sign)
    if not want:
        return False, "", "", {}
    status = commit_signing_status(root)
    methods = ("gpg", "openpgp", "ssh", "x509")
    method = str(status.get("format") or "openpgp")
    key_arg = ""
    for value in (gpg_sign, signing):
        if isinstance(value, str) and value.strip():
            low = value.strip().lower()
            if low in methods:
                method = "openpgp" if low == "gpg" else low
            elif not key_arg:
                key_arg = value.strip()
    configured_method = str(status.get("format") or "openpgp")
    if method != configured_method:
        # `gpg` is an alias for openpgp; otherwise git's gpg.format must match
        # the explicitly requested method so we never silently sign with a
        # different mechanism.
        raise GitOpsError(
            f"commit signing method {method!r} was requested but git "
            f"gpg.format is {configured_method!r}; configure "
            f"`git config gpg.format {method}` first.")
    if method == "ssh":
        program = str(status.get("program") or "")
        if not status.get("program_available"):
            raise GitOpsError(
                "SSH commit signing is unavailable: ssh-keygen/gpg.ssh.program "
                f"not found ({program or 'unset'}).")
        effective_key = key_arg or str(status.get("signing_key") or "")
        if key_arg and not key_arg.startswith("key::"):
            try:
                p = Path(key_arg).expanduser()
                path_like = (p.is_absolute() or os.sep in key_arg
                             or (os.altsep and os.altsep in key_arg)
                             or key_arg.startswith(("~", "./", "../")))
                if path_like and not p.is_file():
                    raise GitOpsError(
                        f"SSH signing key not found: {key_arg}")
            except OSError as exc:
                raise GitOpsError(
                    f"SSH signing key could not be checked: {exc}") from exc
        if not effective_key and not status.get("available"):
            raise GitOpsError(
                "SSH commit signing requires a configured user.signingkey.")
    elif method == "openpgp":
        if not status.get("program_available"):
            raise GitOpsError(
                "GPG commit signing is unavailable: gpg executable not found.")
        if key_arg:
            try:
                p = Path(key_arg).expanduser()
                # Only path-like explicit keys are filesystem-checked; a GPG
                # key id/fingerprint/email is resolved by gpg itself.
                if p.is_absolute() or key_arg.startswith(("~", "./", "../")):
                    if not p.is_file():
                        raise GitOpsError(
                            f"GPG signing key file not found: {key_arg}")
            except OSError as exc:
                raise GitOpsError(
                    f"GPG signing key could not be checked: {exc}") from exc
    elif not status.get("program_available"):
        raise GitOpsError(
            f"{method} commit signing is unavailable: signing program not "
            "found.")
    return True, key_arg, method, status


def create_commit(root, message, *, stage_all: bool = False,
                  allow_secrets: bool = False,
                  expected_tree: str | None = None,
                  expected_branch: str | None = None,
                  signoff: bool = False, signing=None,
                  gpg_sign=None) -> dict:
    """Commit locally after a secret pre-flight; never pushes.

    When an expected preview `(branch, staged_tree)` is supplied (W030),
    revalidate it before touching the index and again after `stage_all`
    staging; drift raises `CommitStaleError` without committing. Under
    `stage_all`, `expected_tree` is the projected post-stage tree.

    `signoff=True` adds Git's DCO `--signoff` trailer (Signed-off-by).
    `signing`/`gpg_sign` (bool or string key/method) sign the commit through
    `--gpg-sign[=<key>]` for GPG or SSH (`gpg.format = ssh`), validating the
    configured program/key where possible before touching the index. Results
    report `signed`/`signoff`/`signing_method`/`signed_off_by` alongside the
    existing keys.
    """
    resolved = _require_repo(root)
    text = str(message or "").strip()
    if not text:
        raise GitOpsError("a commit message is required.")
    want_sign, key_arg, signing_method, signing_status = \
        _resolve_commit_signing(resolved, signing, gpg_sign)
    has_expected = expected_tree is not None or expected_branch is not None
    if has_expected:
        if expected_tree is None or expected_branch is None:
            raise CommitStaleError(
                "a commit preview (branch and staged_tree) is required.")
        if stage_all:
            current_tree = projected_stage_all_tree(resolved)
        else:
            current_tree = _write_tree(resolved)
        current_branch = _current_branch(resolved)
        if (str(expected_tree) != current_tree
                or str(expected_branch) != current_branch):
            raise CommitStaleError(
                "The staged change drifted since the preview; re-review "
                "before committing.", tree=current_tree, branch=current_branch)
    if stage_all:
        index_backup = None
        if has_expected:
            try:
                index_backup = _git_index_file(resolved).read_bytes()
            except FileNotFoundError:
                index_backup = None
        stage_all_files(resolved)
        if has_expected:
            actual_tree = _write_tree(resolved)
            actual_branch = _current_branch(resolved)
            if (str(expected_tree) != actual_tree
                    or str(expected_branch) != actual_branch):
                _restore_git_index(resolved, index_backup)
                raise CommitStaleError(
                    "The workspace changed while committing; re-review "
                    "before committing.", tree=actual_tree,
                    branch=actual_branch)
    staged_artifacts = find_pedacito_artifacts(_staged_paths(resolved))
    if staged_artifacts:
        raise _artifact_refusal(staged_artifacts, "commit")
    conflict_hits = _find_staged_conflict_markers(resolved)
    if conflict_hits:
        listed = ", ".join(f"{rel}:{ln}" for rel, ln, _ in conflict_hits[:5])
        more = f" (+{len(conflict_hits) - 5} more)" if len(conflict_hits) > 5 else ""
        raise GitOpsError(
            f"refusing to commit: staged file(s) contain leftover merge "
            f"conflict markers ({listed}{more}). Resolve all conflicts before "
            f"committing.")
    findings = scan_staged_secrets(resolved)
    if findings and not allow_secrets:
        raise _secret_refusal(findings, "commit")
    if has_expected and not stage_all:
        # Final precommit comparison for an individual commit: an external
        # index mutation during the checks above must not slip into HEAD.
        actual_tree = _write_tree(resolved)
        actual_branch = _current_branch(resolved)
        if (str(expected_tree) != actual_tree
                or str(expected_branch) != actual_branch):
            raise CommitStaleError(
                "The staged change drifted before committing; re-review "
                "before committing.", tree=actual_tree,
                branch=actual_branch)
    commit_args = ["commit"]
    if signoff:
        commit_args.append("--signoff")
    if want_sign:
        commit_args.append(
            f"--gpg-sign={key_arg}" if key_arg else "--gpg-sign")
    commit_args.extend(["-m", text])
    proc = _git(resolved, *commit_args)
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`git commit` failed.")
    sha_proc = _git(resolved, "rev-parse", "HEAD")
    sha = (sha_proc.stdout or "").strip() if sha_proc.returncode == 0 else ""
    if not signing_status:
        try:
            signing_status = commit_signing_status(resolved)
        except Exception:
            signing_status = {}
    return {
        "ok": True,
        "commit": sha,
        "message": text,
        "secrets_allowed": bool(findings and allow_secrets),
        "findings": [finding.to_dict() for finding in findings],
        "signoff": bool(signoff),
        "signed": bool(want_sign),
        "signing": bool(want_sign),
        "signing_method": signing_method if want_sign else "",
        "signing_key": (key_arg or str(signing_status.get("signing_key") or ""))
        if want_sign else "",
        "signing_status": signing_status,
        "signed_off_by": (str(signing_status.get("signed_off_by") or "")
                          if signoff else ""),
    }


def _validate_branch(name: str) -> str:
    text = str(name or "").strip()
    if not text:
        raise GitOpsError("a branch name is required.")
    if len(text) > 200:
        raise GitOpsError("the branch name is too long.")
    if (text.startswith("-") or text.startswith("/")
            or text.endswith("/") or text.endswith(".")
            or ".." in text or "//" in text or "@{" in text
            or not _BRANCH_RE.fullmatch(text)):
        raise GitOpsError(
            f"invalid branch name {text!r}; use letters, digits, '.', '_', "
            "'/' or '-', without '..' or a leading '-'.")
    return text


def create_branch(root, name, *, checkout: bool = True) -> dict:
    """Create `name`, switching to it with `checkout=True`."""
    resolved = _require_repo(root)
    branch = _validate_branch(name)
    args = ["checkout", "-b", branch] if checkout else ["branch", branch]
    proc = _git(resolved, *args)
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or f"could not create branch {branch!r}.")
    return {"ok": True, "branch": branch, "checked_out": bool(checkout)}


# --- pull requests -------------------------------------------------------------

def _require_gh() -> None:
    if not shutil.which("gh"):
        raise GitOpsError(
            "the GitHub CLI (`gh`) is not installed or not on PATH; install it "
            "from https://cli.github.com to open a pull request.")


def _branch_context(root: Path, base: str) -> dict:
    base_name = _validate_branch(base)
    status = status_hunks(root)
    branch = status["branch"]
    if not branch:
        raise GitOpsError("this repository has no current branch (detached HEAD).")
    check = _git(root, "rev-parse", "--verify", f"{base_name}^{{commit}}")
    if check.returncode != 0:
        raise GitOpsError(f"base branch {base_name!r} was not found.")
    diff_proc = _git(root, "diff", "--no-color", f"{base_name}...HEAD")
    if diff_proc.returncode != 0:
        raise GitOpsError(_output(diff_proc) or "could not read the branch diff.")
    log_proc = _git(root, "log", "--pretty=format:%h %s",
                    f"{base_name}..HEAD")
    names_proc = _git(root, "diff", "--name-status", f"{base_name}...HEAD")
    commits = [line for line in (log_proc.stdout or "").splitlines()
               if line.strip()]
    files = [line for line in (names_proc.stdout or "").splitlines()
             if line.strip()]
    return {
        "branch": branch,
        "base": base_name,
        "diff": diff_proc.stdout or "",
        "commits": commits,
        "files": files,
    }


def _checkpoint_summaries(root: Path, limit: int = 5) -> list[str]:
    try:
        from . import checkpoints
        items = checkpoints.list_checkpoints(root)[:limit]
    except Exception:
        return []
    out: list[str] = []
    for item in items:
        label = str(item.get("label") or "").strip()
        if label:
            out.append(f"{item.get('id', '')} {label}".strip())
    return out


def _offline_pr_draft(context: dict, checkpoint_labels: list[str]) -> tuple[str, str]:
    commits = context["commits"]
    branch = context["branch"]
    title = commits[0].split(" ", 1)[1] if commits and " " in commits[0] \
        else branch.replace("-", " ").replace("_", " ").strip().capitalize()
    title = (title or "Update branch")[:72]
    lines = ["## Summary", ""]
    if commits:
        lines.extend(f"- {line.split(' ', 1)[1] if ' ' in line else line}"
                     for line in commits[:10])
    else:
        lines.append("- No new commits on this branch against the base.")
    lines.extend(["", "## Changes", ""])
    if context["files"]:
        lines.extend(f"- {line}" for line in context["files"][:20])
    else:
        lines.append("- No file changes were detected.")
    if checkpoint_labels:
        lines.extend(["", "## Checkpoints", ""])
        lines.extend(f"- {label}" for label in checkpoint_labels)
    return title, "\n".join(lines)


def _parse_pr_reply(text: str) -> tuple[str, str]:
    title = ""
    body_lines: list[str] = []
    lines = str(text or "").replace("\r\n", "\n").split("\n")
    for index, raw in enumerate(lines):
        line = raw.strip()
        low = line.lower()
        if low.startswith("title:") and not title:
            title = line.split(":", 1)[1].strip().strip("`\"")
        elif low in ("body:", "description:"):
            body_lines = [part.rstrip() for part in lines[index + 1:]]
            break
    if not title:
        title = next((line.strip().strip("`") for line in lines
                      if line.strip()), "")
    body = "\n".join(body_lines).strip()
    if body.startswith("```"):
        body = body.strip("`").strip()
    return title[:120], body


def draft_pr(root, client=None, cfg=None, *, base: str = "main",
             draft: bool = False) -> dict:
    """A grounded PR title/body for the current branch against `base`."""
    resolved = _require_repo(root)
    _require_gh()
    context = _branch_context(resolved, base)
    findings = security.scan_text_for_secrets(
        context["diff"], f"<branch diff vs {context['base']}>")
    if findings:
        raise _secret_refusal(findings, "draft a pull request")
    checkpoints = _checkpoint_summaries(resolved)
    offline_title, offline_body = _offline_pr_draft(context, checkpoints)
    if client is None:
        return {
            "ok": True,
            "title": offline_title,
            "body": offline_body,
            "base": context["base"],
            "branch": context["branch"],
            "commits": context["commits"],
            "files": context["files"],
            "draft": bool(draft),
        }
    if cfg is not None:
        try:
            from . import roles
            client = roles.client_for(cfg, "summarizer", client)
        except Exception:
            pass
    if client is None:
        title, body = offline_title, offline_body
    else:
        diff = context["diff"]
        if len(diff) > _MAX_DIFF_CHARS:
            diff = diff[:_MAX_DIFF_CHARS] + "\n[diff truncated]"
        messages = [
            {"role": "system", "content": (
                "You write a pull-request title and body from the repository "
                "evidence provided. Do not invent files or behaviour. Reply "
                "exactly as:\nTITLE: <one line, at most 72 characters>\n"
                "BODY:\n<markdown with a short Summary and a Changes list>")},
            {"role": "user", "content": (
                f"Branch: {context['branch']}\nBase: {context['base']}\n"
                f"Commits:\n" + "\n".join(context["commits"][:20])
                + "\n\nChanged files:\n" + "\n".join(context["files"][:40])
                + ("\n\nRecent checkpoints:\n" + "\n".join(checkpoints)
                   if checkpoints else "")
                + f"\n\nBranch diff:\n{diff}")},
        ]
        try:
            raw = _chat_without_thinking(client, messages, max_tokens=500)
        except Exception:
            title, body = offline_title, offline_body
        else:
            title, body = _parse_pr_reply(raw)
            if not title or not body:
                title, body = offline_title, offline_body
    return {
        "ok": True,
        "title": title,
        "body": body,
        "base": context["base"],
        "branch": context["branch"],
        "commits": context["commits"],
        "files": context["files"],
        "draft": bool(draft),
    }


def create_pr(root, title, body, *, base: str = "main",
              draft: bool = False) -> dict:
    """Open a pull request with `gh`; it never pushes the branch itself."""
    resolved = _require_repo(root)
    _require_gh()
    clean_title = str(title or "").strip()
    clean_body = str(body or "").strip()
    if not clean_title:
        raise GitOpsError("a pull-request title is required.")
    base_name = _validate_branch(base)
    context = _branch_context(resolved, base_name)
    if context["branch"] == base_name:
        raise GitOpsError(
            "the current branch is the base branch; create a feature branch "
            "before opening a pull request.")
    # Pre-push guard: a PR publishes every commit on the branch, so a
    # force-added .pedacito/ artifact must stop here even if it slipped past
    # the staging/commit guards (e.g. a manual `git add -f`).
    branch_paths: list[str] = []
    for line in context["files"]:
        parts = line.split("\t")
        branch_paths.extend(p.strip().strip('"') for p in parts[1:]
                            if p.strip())
    artifacts = find_pedacito_artifacts(branch_paths)
    if artifacts:
        raise _artifact_refusal(artifacts, "open a pull request")
    findings = security.scan_text_for_secrets(
        context["diff"], f"<branch diff vs {base_name}>")
    if findings:
        raise _secret_refusal(findings, "open a pull request")
    args = ["pr", "create", "--base", base_name,
            "--title", clean_title, "--body", clean_body]
    if draft:
        args.append("--draft")
    proc = _gh(resolved, *args)
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`gh pr create` failed.")
    output = _output(proc)
    url = next((word for word in output.split() if word.startswith("http")), "")
    return {
        "ok": True,
        "url": url,
        "output": output,
        "title": clean_title,
        "base": base_name,
        "draft": bool(draft),
    }


# --- Git-LFS pointer preservation / status / track / pull (W024) ---------------

def lfs_pointer_files(root, paths=None) -> list[str]:
    """Project-relative paths of Git-LFS pointer files (W024).

    With `paths=None`, walks the repo tree (no symlink following, skipping
    `.git/`) and returns every pointer file sorted. With `paths` given, every
    path is validated through `security.resolve_safe_path` and only the
    pointer files among them are returned. Can also be called with just an
    iterable of existing files as `root=(...)`.
    """
    if paths is None and not isinstance(root, (str, Path)):
        out: list[str] = []
        try:
            for raw in root:
                p = Path(raw)
                if fileio.is_git_lfs_pointer(p):
                    out.append(str(p))
        except (OSError, TypeError, ValueError):
            return []
        return sorted(dict.fromkeys(out))
    resolved = _require_repo(root)
    if paths is not None:
        rels = _safe_paths(resolved, paths)
        return sorted(
            rel for rel in rels
            if (resolved / rel).is_file()
            and fileio.is_git_lfs_pointer(resolved / rel))
    found: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(
                resolved, topdown=True, followlinks=False):
            base = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if d != ".git")
            for name in sorted(filenames):
                child = base / name
                rel = child.relative_to(resolved).as_posix()
                try:
                    if child.is_symlink() or security.is_junction_or_reparse(
                            child):
                        continue
                    if fileio.is_git_lfs_pointer(child):
                        found.append(rel)
                except OSError:
                    continue
    except OSError:
        return []
    return sorted(dict.fromkeys(found))


def lfs_status(root) -> dict:
    """Honest Git-LFS availability/tracking status for a repository.

    Never guesses: `available` is True only when `git lfs version` succeeds.
    Reports pointer files (read-only, bytes untouched) for W024 visibility.
    """
    resolved = _require_repo(root)
    proc = _git(resolved, "lfs", "version")
    if proc.returncode != 0:
        output = _output(proc)
        return {
            "ok": True,
            "root": str(resolved),
            "available": False,
            "installed": False,
            "version": "",
            "pointer_files": lfs_pointer_files(resolved),
            "reason": ("git-lfs is not installed or not available"
                       + (f": {output}" if output else "")),
        }
    output = _output(proc)
    version = ""
    first = output.splitlines()[0] if output else ""
    if first:
        token = first.split()[0]
        version = token.split("/")[-1] if "/" in token else token
    tracked: list[str] = []
    attrs = resolved / ".gitattributes"
    if attrs.is_file():
        try:
            for line in attrs.read_text(encoding="utf-8",
                                        errors="replace").splitlines():
                if "filter=lfs" in line.replace(" ", ""):
                    tracked.append(line.split("filter=lfs", 1)[0].strip())
        except OSError:
            tracked = []
    return {
        "ok": True,
        "root": str(resolved),
        "available": True,
        "installed": True,
        "version": version,
        "output": output,
        "tracked_patterns": tracked,
        "pointer_files": lfs_pointer_files(resolved),
        "reason": "",
    }


def _lfs_patterns(patterns) -> list[str]:
    if isinstance(patterns, (str, Path)):
        patterns = [patterns]
    out: list[str] = []
    for raw in patterns or ():
        text = str(raw or "").strip()
        if not text:
            continue
        if (text.startswith("-") or "\x00" in text or "\n" in text
                or "\r" in text or text.startswith(("/", "\\"))
                or re.match(r"^[A-Za-z]:", text)
                or ".." in re.split(r"[\\/]+", text)):
            raise GitOpsError(f"refusing unsafe Git-LFS pattern: {raw!r}")
        if text not in out:
            out.append(text)
    if not out:
        raise GitOpsError("at least one Git-LFS pattern is required.")
    return out


def lfs_track(root, patterns) -> dict:
    """Run `git lfs track` for validated patterns (never rewrites pointer
    file content; never pushes). Requires `git lfs` to be installed."""
    resolved = _require_repo(root)
    status = lfs_status(resolved)
    if not status.get("available"):
        raise GitOpsError(status.get("reason") or "git-lfs is not installed.")
    pats = _lfs_patterns(patterns)
    proc = _git(resolved, "lfs", "track", *pats)
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`git lfs track` failed.")
    return {
        "ok": True,
        "patterns": pats,
        "tracked_patterns": lfs_status(resolved).get("tracked_patterns", []),
        "pointer_files": lfs_pointer_files(resolved),
        "output": _output(proc),
    }


def _lfs_opt_arg(raw, flag: str) -> str:
    text = str(raw or "").strip()
    if not text:
        raise GitOpsError(f"{flag} needs a non-empty value.")
    if (text.startswith("-") or "\x00" in text or "\n" in text
            or "\r" in text):
        raise GitOpsError(f"refusing unsafe Git-LFS option value: {raw!r}")
    return text


def lfs_pull(root, *, include=None, exclude=None) -> dict:
    """Run `git lfs pull` (argv-only, never pushes) when `git lfs` exists.

    Pointer files are preserved exactly; the real objects are fetched into the
    working tree by git-lfs itself. Honest error when git-lfs is unavailable.
    """
    resolved = _require_repo(root)
    status = lfs_status(resolved)
    if not status.get("available"):
        raise GitOpsError(status.get("reason") or "git-lfs is not installed.")
    args = ["lfs", "pull"]
    if include:
        args.extend(["--include", _lfs_opt_arg(include, "include")])
    if exclude:
        args.extend(["--exclude", _lfs_opt_arg(exclude, "exclude")])
    proc = _git(resolved, *args, timeout=300)
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`git lfs pull` failed.")
    return {
        "ok": True,
        "output": _output(proc),
        "pointer_files": lfs_pointer_files(resolved),
    }


# --- Git submodules ------------------------------------------------------------

_SUBMODULE_LINE_RE = re.compile(
    r"^(?P<status>[ +\-U])(?P<sha>[0-9a-fA-F]{7,64})\s+(?P<path>.+?)"
    r"(?:\s+\((?P<describe>.+)\))?$")


def _parse_submodule_status(text: str) -> list[dict]:
    out: list[dict] = []
    for line in str(text or "").splitlines():
        if not line.strip():
            continue
        m = _SUBMODULE_LINE_RE.match(line)
        if not m:
            continue
        code = m.group("status")
        label = {" ": "clean", "-": "uninitialized", "+": "modified",
                 "U": "conflict"}.get(code, "unknown")
        out.append({
            "path": m.group("path").strip(),
            "sha": m.group("sha"),
            "commit": m.group("sha"),
            "status": label,
            "initialized": code != "-",
            "describe": (m.group("describe") or "").strip(),
        })
    return out


def _local_submodule_protocol_args(root: Path) -> list[str]:
    """Allow local file-protocol clones only when `.gitmodules` explicitly
    points at a local path/file URL (used by disposable local tests)."""
    gitmodules = root / ".gitmodules"
    if not gitmodules.is_file():
        return []
    try:
        text = gitmodules.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.lower().startswith("url"):
            continue
        if "=" not in stripped:
            continue
        url = stripped.split("=", 1)[1].strip()
        low = url.lower()
        if low.startswith("file:") or low.startswith(("/", "./", "../")) \
                or re.match(r"^[A-Za-z]:[\\/]", url):
            return ["-c", "protocol.file.allow=always"]
    return []


def submodule_status(root, *, recursive: bool = False) -> dict:
    """`git submodule status` parsed into structured rows (safe argv)."""
    resolved = _require_repo(root)
    args = ["submodule", "status"]
    if recursive:
        args.append("--recursive")
    proc = _git(resolved, *args)
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`git submodule status` failed.")
    rows = _parse_submodule_status(proc.stdout or "")
    return {
        "ok": True,
        "root": str(resolved),
        "recursive": bool(recursive),
        "submodules": rows,
        "output": proc.stdout or "",
    }


def list_submodules(root, *, recursive: bool = False) -> list[dict]:
    """Structured list of submodules (same rows as `submodule_status`)."""
    return list(submodule_status(root, recursive=recursive)["submodules"])


def _is_windows_drive_path(text: str) -> bool:
    """True for a Windows drive-letter absolute path (``D:\\...`` / ``D:/...``)."""
    return bool(re.match(r"^[A-Za-z]:[\\/]", str(text or "")))


def _validate_submodule_url(url) -> str:
    text = str(url or "").strip()
    if not text:
        raise GitOpsError("a submodule URL is required.")
    if (text.startswith("-") or any(ch in text for ch in ("\x00", "\n", "\r",
                                                         "\t"))):
        raise GitOpsError(f"refusing unsafe submodule URL: {url!r}")
    if any(ch.isspace() for ch in text):
        raise GitOpsError(f"refusing submodule URL with whitespace: {url!r}")
    if _is_windows_drive_path(text):
        # urlparse("D:\\src") reports scheme "d"; treat a drive-letter path as
        # the local directory it is before scheme validation.
        candidate = Path(text).expanduser()
        if not candidate.is_dir():
            raise GitOpsError(
                f"submodule source is not a URL or existing directory: {url}")
    else:
        parsed = urlparse(text)
        if parsed.scheme:
            if parsed.scheme.lower() not in ("https", "http", "ssh", "git",
                                             "file"):
                raise GitOpsError(
                    f"refusing unsupported submodule URL scheme: "
                    f"{parsed.scheme!r}")
            if parsed.username or parsed.password:
                raise GitOpsError(
                    "refusing submodule URL with embedded credentials; use a "
                    "credential helper or SSH agent instead.")
        elif text.startswith("git@"):
            pass
        else:
            # Plain local path: only an existing directory is accepted.
            candidate = Path(text).expanduser()
            if not candidate.is_dir():
                raise GitOpsError(
                    f"submodule source is not a URL or existing directory: "
                    f"{url}")
    try:
        findings = security.scan_text_for_secrets(text, "<submodule url>")
    except Exception:
        findings = []
    if findings:
        raise GitOpsError(
            "refusing submodule URL containing possible secret material.")
    return text


def _validate_submodule_name(name: str) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", text):
        raise GitOpsError(f"invalid submodule name: {name!r}")
    return text


def submodule_add(root, url, path, *, branch: str = "",
                  name: str = "") -> dict:
    """Add a submodule safely (`git submodule add`, argv-only, no push).

    Validates the destination path via `security.resolve_safe_path`, refuses
    Pedacito runtime artifacts, rejects option-like/credential-bearing URLs,
    validates any branch/name, and reports the updated submodule status.
    """
    resolved = _require_repo(root)
    clean_url = _validate_submodule_url(url)
    rel = _safe_relative(resolved, path)
    artifacts = find_pedacito_artifacts([rel])
    if artifacts:
        raise _artifact_refusal(artifacts, "add a submodule at")
    clean_branch = _validate_branch(branch) if str(branch or "").strip() else ""
    clean_name = _validate_submodule_name(name)
    args: list[str] = []
    windows_local = _is_windows_drive_path(clean_url)
    if (clean_url.startswith("file:") or windows_local
            or (not urlparse(clean_url).scheme
                and not clean_url.startswith("git@"))):
        args.extend(["-c", "protocol.file.allow=always"])
    args.extend(["submodule", "add"])
    if clean_branch:
        args.extend(["-b", clean_branch])
    if clean_name:
        args.extend(["--name", clean_name])
    args.extend(["--", clean_url, rel])
    proc = _git(resolved, *args, timeout=300)
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`git submodule add` failed.")
    return {
        "ok": True,
        "path": rel,
        "url": clean_url,
        "branch": clean_branch,
        "name": clean_name,
        "submodules": list_submodules(resolved, recursive=True),
    }


def _submodule_update(root, paths=None, *, recursive: bool = False,
                      init: bool = False, remote: bool = False) -> dict:
    resolved = _require_repo(root)
    rels = _safe_paths(resolved, paths) if paths else []
    args = _local_submodule_protocol_args(resolved)
    args.extend(["submodule", "update"])
    if init:
        args.append("--init")
    if recursive:
        args.append("--recursive")
    if remote:
        args.append("--remote")
    if rels:
        args.extend(["--", *rels])
    proc = _git(resolved, *args, timeout=300)
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`git submodule update` failed.")
    return {
        "ok": True,
        "initialized": bool(init),
        "updated": rels or ["."],
        "recursive": bool(recursive),
        "remote": bool(remote),
        "submodules": list_submodules(resolved, recursive=recursive),
    }


def submodule_init(root, paths=None, *, recursive: bool = False,
                   update: bool = False) -> dict:
    """Initialize submodules (`git submodule update --init [--recursive]`)."""
    result = _submodule_update(root, paths, recursive=recursive, init=True)
    result["init"] = True
    result["update_requested"] = bool(update)
    return result


def submodule_update(root, paths=None, *, recursive: bool = False,
                     init: bool = False, remote: bool = False) -> dict:
    """Update submodules safely (never pushes; optional `init`/`remote`)."""
    return _submodule_update(root, paths, recursive=recursive, init=init,
                             remote=remote)


def submodule_sync(root, paths=None, *, recursive: bool = False) -> dict:
    """Run `git submodule sync` for validated optional paths."""
    resolved = _require_repo(root)
    rels = _safe_paths(resolved, paths) if paths else []
    args = ["submodule", "sync"]
    if recursive:
        args.append("--recursive")
    if rels:
        args.extend(["--", *rels])
    proc = _git(resolved, *args)
    if proc.returncode != 0:
        raise GitOpsError(_output(proc) or "`git submodule sync` failed.")
    return {"ok": True, "synced": rels or ["."], "recursive": bool(recursive)}
