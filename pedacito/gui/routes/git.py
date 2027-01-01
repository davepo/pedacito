"""Git routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

import inspect

from . import get, post
from ._context import *  # noqa: F403

_git_preview_lock = threading.Lock()
_git_preview_index: dict[tuple[str, str, str], str] = {}
_GIT_PREVIEW_MAX = 64


def _git_preview_key(root, branch: str, tree: str) -> tuple[str, str, str]:
    try:
        resolved = str(Path(root).expanduser().resolve())
    except OSError:
        resolved = str(root)
    return (resolved, str(branch), str(tree))


def _remember_git_preview(root, branch: str, tree: str,
                          index_tree: str) -> None:
    if not tree or not index_tree:
        return
    key = _git_preview_key(root, branch, tree)
    with _git_preview_lock:
        _git_preview_index.pop(key, None)
        _git_preview_index[key] = str(index_tree)
        while len(_git_preview_index) > _GIT_PREVIEW_MAX:
            _git_preview_index.pop(next(iter(_git_preview_index)), None)


def _remembered_git_index(root, branch: str, tree: str) -> str | None:
    with _git_preview_lock:
        return _git_preview_index.get(_git_preview_key(root, branch, tree))


def _git_status_payload(root: Path, *, stage_all: bool = False) -> dict:
    resolved = gitops._require_repo(root)
    proc = gitops._git(resolved, "status", "--porcelain=v1", "-b")
    if proc.returncode != 0:
        raise gitops.GitOpsError(gitops._output(proc) or "`git status` failed.")
    parsed = gitops._parse_status(proc.stdout or "")
    dirty = bool(parsed["staged"] or parsed["unstaged"]
                 or parsed["untracked"] or parsed["conflicts"])
    index_tree = ""
    projected_tree = ""
    if not parsed["conflicts"]:
        try:
            index_tree = _git_write_tree(resolved)
        except (gitops.GitOpsError, OSError):
            index_tree = ""
        if stage_all:
            try:
                projected_tree = gitops.projected_stage_all_tree(resolved)
            except (gitops.GitOpsError, OSError):
                projected_tree = ""
    if stage_all and not parsed["conflicts"]:
        try:
            findings = gitops.scan_staged_secrets(resolved, stage_all=True)
        except (gitops.GitOpsError, OSError):
            findings = []
    else:
        findings = gitops.scan_staged_secrets(root)
    staged_tree = projected_tree if stage_all else index_tree
    if stage_all and not projected_tree:
        staged_tree = index_tree
    branch = parsed.get("branch", "")
    if staged_tree:
        _remember_git_preview(resolved, branch, staged_tree, index_tree)
    return {
        "ok": True,
        "is_git": True,
        "root": str(resolved),
        **parsed,
        "dirty": dirty,
        "staged_tree": staged_tree,
        "index_tree": index_tree,
        "projected_tree": projected_tree,
        "findings": [finding.to_dict() for finding in findings],
        "has_secrets": bool(findings),
    }


def _git_draft_client():
    """(client, cfg) for drafting; (None, cfg) when no model is configured."""
    with STATE.lock:
        cfg = STATE.cfg
    if cfg is None or not str(getattr(cfg, "model", "") or ""):
        return None, cfg
    try:
        from ..llm import LLMClient
        return LLMClient(cfg), cfg
    except Exception:
        return None, cfg


# Serialises the staged-tree revalidation + commit so a concurrent stage/commit
# cannot slip a change between the `git write-tree` check and `git commit`.
_git_mutation_lock = threading.Lock()


def _git_write_tree(root: Path) -> str:
    """The exact staged tree hash (`git write-tree`) of the current index."""
    resolved = gitops._require_repo(root)
    proc = gitops._git(resolved, "write-tree")
    if proc.returncode != 0:
        raise gitops.GitOpsError(
            gitops._output(proc) or "`git write-tree` failed.")
    return (proc.stdout or "").strip()


def _git_current_branch(root: Path) -> str:
    """The current branch name, or '' on a detached HEAD.

    ``git symbolic-ref --short HEAD`` also works on an unborn branch (no
    commits yet), where ``git rev-parse --abbrev-ref HEAD`` errors."""
    resolved = gitops._require_repo(root)
    proc = gitops._git(resolved, "symbolic-ref", "--short", "HEAD")
    if proc.returncode == 0:
        return (proc.stdout or "").strip()
    return ""

def _is_not_git_error(exc: Exception) -> bool:
    return "not a git repository" in str(exc).lower()


# --- WP-91102A: lightweight calm-workspace summary -----------------------------
_GIT_SUMMARY_TIMEOUT = 4
_GIT_SUMMARY_TTL = 1.0
_GIT_SUMMARY_CACHE_MAX = 32
_git_summary_cache: dict[str, tuple[float, dict]] = {}
_AB_RE = re.compile(r"\[([^\]]*)\]")
_GIT_SUMMARY_EMPTY = {
    "ok": True,
    "is_git": False,
    "root": "",
    "branch": "",
    "detached": False,
    "ahead": 0,
    "behind": 0,
    "dirty_count": 0,
    "staged_count": 0,
    "unstaged_count": 0,
    "untracked_count": 0,
    "conflict_count": 0,
    "head_sha": "",
    "head_short": "",
    "head_subject": "",
}


def _parse_ahead_behind(header: str) -> tuple[int, int]:
    """(ahead, behind) parsed from a `## branch...remote [ahead 1, behind 2]`."""
    match = _AB_RE.search(str(header or ""))
    if not match:
        return 0, 0
    ahead = behind = 0
    for part in match.group(1).split(","):
        frag = re.match(r"\s*(ahead|behind)\s*(\d+)", part.strip().lower())
        if not frag:
            continue
        if frag.group(1) == "ahead":
            ahead = int(frag.group(2))
        else:
            behind = int(frag.group(2))
    return ahead, behind


def _git_summary_payload(root) -> dict:
    """Branch, ahead/behind, dirty counts and the latest commit.

    Never raises: a non-git folder (or a missing `git`) is a normal calm
    state, so the caller always gets a complete payload."""
    out = dict(_GIT_SUMMARY_EMPTY)
    out["root"] = str(root)
    try:
        resolved = gitops._require_repo(root)
    except (gitops.GitOpsError, OSError):
        return out
    try:
        proc = gitops._git(resolved, "status", "--porcelain=v1", "-b",
                           timeout=_GIT_SUMMARY_TIMEOUT)
    except (gitops.GitOpsError, OSError):
        return out
    if proc.returncode != 0:
        return out
    text = proc.stdout or ""
    header = ""
    for line in text.splitlines():
        if line.startswith("## "):
            header = line[3:]
            break
    parsed = gitops._parse_status(text)
    changed: set[str] = set()
    for key in ("staged", "unstaged", "untracked", "conflicts"):
        changed.update(parsed.get(key) or [])
    ahead, behind = _parse_ahead_behind(header)
    detached = (header == "HEAD" or header.startswith("HEAD ")
                or "(no branch)" in header)
    out.update({
        "is_git": True,
        "root": str(resolved),
        "branch": "" if detached else str(parsed.get("branch") or ""),
        "detached": bool(detached),
        "ahead": ahead,
        "behind": behind,
        "dirty_count": len(changed),
        "staged_count": len(parsed.get("staged") or []),
        "unstaged_count": len(parsed.get("unstaged") or []),
        "untracked_count": len(parsed.get("untracked") or []),
        "conflict_count": len(parsed.get("conflicts") or []),
    })
    try:
        log = gitops._git(resolved, "log", "-1",
                          "--pretty=format:%H%x00%h%x00%s",
                          timeout=_GIT_SUMMARY_TIMEOUT)
    except (gitops.GitOpsError, OSError):
        log = None
    if log is not None and log.returncode == 0 and (log.stdout or "").strip():
        parts = (log.stdout or "").strip().split("\x00")
        if len(parts) >= 3:
            out["head_sha"] = parts[0].strip()
            out["head_short"] = parts[1].strip()
            out["head_subject"] = parts[2].strip()[:120]
    return out


@get("/api/git/summary")
def _git_summary(q, body=None):
    """Calm workspace bar: branch, ahead/behind, dirty count and HEAD.

    Timeout-bounded and TTL-cached so the 20s UI poll never blocks and never
    spawns a git process per request. A non-git folder is HTTP 200 with
    `is_git: false` (no console noise, no error styling)."""
    q = q or {}
    force = str((q.get("refresh") or [""])[0]).lower() in (
        "1", "true", "yes", "on")
    root = _project_root()
    if root is None:
        out = dict(_GIT_SUMMARY_EMPTY)
        out["no_project"] = True
        return 200, out
    key = str(root)
    now = time.monotonic()
    if not force:
        cached = _git_summary_cache.get(key)
        if cached and (now - cached[0]) < _GIT_SUMMARY_TTL:
            return 200, dict(cached[1])
    payload = _git_summary_payload(root)
    _git_summary_cache[key] = (time.monotonic(), payload)
    if len(_git_summary_cache) > _GIT_SUMMARY_CACHE_MAX:
        for stale in list(_git_summary_cache)[:_GIT_SUMMARY_CACHE_MAX // 2]:
            _git_summary_cache.pop(stale, None)
    return 200, dict(payload)


@get("/api/git/status")
def _git_status(q, body=None):
    """Branch, dirty state and the staged secret scan."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    q = q or {}
    stage_all = str((q.get("stage_all") or [""])[0]).lower() in (
        "1", "true", "yes", "on")
    try:
        return 200, _git_status_payload(root, stage_all=stage_all)
    except (gitops.GitOpsError, OSError) as e:
        if _is_not_git_error(e):
            # An expected non-git folder is a normal state, not a failed
            # request: HTTP 200 keeps the browser console free of 400 errors
            # while explicit fields let the Git dialog render its Init state.
            return 200, {
                "ok": True,
                "not_git": True,
                "is_git": False,
                "root": str(root),
                "detail": str(e),
                "branch": "",
                "staged": [],
                "unstaged": [],
                "untracked": [],
                "conflicts": [],
                "dirty": False,
                "staged_tree": "",
                "index_tree": "",
                "projected_tree": "",
                "findings": [],
                "has_secrets": False,
            }
        return 400, {"ok": False, "detail": str(e)}

@get("/api/git/depth")
def _git_depth(q, body=None):
    """WP-9906B: read-only Git depth status for the Git dialog — commit
    signing (GPG/SSH) configuration, submodules and Git LFS availability.
    Never mutates anything; each section degrades independently so a repo
    without submodules/LFS still reports the rest."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    payload: dict = {"ok": True, "root": str(root)}
    try:
        signing = gitops.commit_signing_status(root)
        payload["signing"] = {
            "enabled": bool(signing.get("enabled")),
            "available": bool(signing.get("available")),
            "format": str(signing.get("format") or ""),
            "key": str(signing.get("key") or signing.get("signing_key") or ""),
            "reasons": [str(r) for r in (signing.get("reasons") or ())][:4],
        }
    except (gitops.GitOpsError, OSError):
        pass
    try:
        subs = gitops.submodule_status(root)
        payload["submodules"] = subs.get("submodules") or []
    except (gitops.GitOpsError, OSError):
        payload["submodules"] = []
    try:
        lfs = gitops.lfs_status(root)
        payload["lfs"] = {
            "available": bool(lfs.get("available")),
            "installed": bool(lfs.get("installed")),
            "version": str(lfs.get("version") or ""),
            "pointer_files": len(lfs.get("pointer_files") or []),
            "tracked": list(lfs.get("tracked") or [])[:6],
        }
    except (gitops.GitOpsError, OSError):
        payload["lfs"] = {"available": False, "installed": False}
    return 200, payload

@post("/api/git/init")
@post("/api/git/initialize")
def _git_init(q, body):
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        result = gitops.init_repo(root)
        payload = _git_status_payload(root)
        return 200, {**result, **payload}
    except (gitops.GitOpsError, security.SecurityError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}

@post("/api/git/stage")
def _git_stage(q, body):
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    paths = body.get("paths", body.get("path"))
    stage_all = bool(body.get("stage_all"))
    try:
        result = gitops.stage_files(root, paths)
        return 200, {**result, **_git_status_payload(root, stage_all=stage_all)}
    except (gitops.GitOpsError, security.SecurityError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}

@post("/api/git/unstage")
def _git_unstage(q, body):
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    paths = body.get("paths", body.get("path"))
    stage_all = bool(body.get("stage_all"))
    try:
        result = gitops.unstage_files(root, paths)
        return 200, {**result, **_git_status_payload(root, stage_all=stage_all)}
    except (gitops.GitOpsError, security.SecurityError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}

def _git_commit_stale(root: Path, stage_all: bool, detail: str):
    try:
        resolved = gitops._require_repo(root)
        index_tree = _git_write_tree(resolved)
    except (gitops.GitOpsError, OSError):
        resolved = root
        index_tree = ""
    projected_tree = ""
    effective = index_tree
    findings: list = []
    try:
        if stage_all:
            preview = gitops.stage_all_preview(resolved)
            projected_tree = preview["tree"]
            effective = projected_tree or index_tree
            findings = gitops.scan_diff_for_secrets(preview["diff"])
        else:
            findings = gitops.scan_staged_secrets(resolved)
    except (gitops.GitOpsError, OSError):
        pass
    try:
        branch = _git_current_branch(resolved)
    except (gitops.GitOpsError, OSError):
        branch = ""
    return 409, {
        "ok": False,
        "stale": True,
        "detail": detail,
        "staged_tree": effective,
        "index_tree": index_tree,
        "projected_tree": projected_tree if stage_all else "",
        "branch": branch,
        "findings": [f.to_dict() for f in findings],
        "has_secrets": bool(findings),
    }


@post("/api/git/commit")
def _git_commit(q, body):
    """Draft a message (`draft_only`) or commit the staged change.

    Approval is always bound to the canonical `(branch, staged_tree)` pair,
    for both individual and `stage_all` commits; an unbound or stale request
    is refused with 409 and commits nothing. Under `stage_all`, `staged_tree`
    is the projected post-stage tree; the commit revalidates both the
    working-tree projection and the current index under a lock (W030)."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    stage_all = bool(body.get("stage_all"))
    if body.get("draft_only"):
        client, cfg = _git_draft_client()
        try:
            resolved = gitops._require_repo(root)
            message = gitops.draft_commit_message(
                root, client=client, cfg=cfg, stage_all=stage_all)
            branch = _git_current_branch(root)
            index_tree = _git_write_tree(root)
            if stage_all:
                preview = gitops.stage_all_preview(root)
                staged_tree = preview["tree"]
                findings = gitops.scan_diff_for_secrets(preview["diff"])
                projected_tree = staged_tree
            else:
                staged_tree = index_tree
                projected_tree = ""
                findings = gitops.scan_staged_secrets(root)
            _remember_git_preview(resolved, branch, staged_tree, index_tree)
        except (gitops.GitOpsError, OSError) as e:
            return 400, {"ok": False, "detail": str(e)}
        return 200, {
            "ok": True,
            "message": message,
            "staged_tree": staged_tree,
            "index_tree": index_tree,
            "projected_tree": projected_tree,
            "branch": branch,
            "findings": [finding.to_dict() for finding in findings],
            "has_secrets": bool(findings),
        }
    message = str(body.get("message") or "").strip()
    with _git_mutation_lock:
        try:
            expected_tree = body.get("staged_tree")
            expected_branch = body.get("branch")
            if expected_tree is None or expected_branch is None:
                return _git_commit_stale(
                    root, stage_all,
                    "A fresh commit preview (branch and staged_tree) is "
                    "required; re-review before committing.")
            current_index = _git_write_tree(root)
            current_branch = _git_current_branch(root)
            if stage_all:
                preview = gitops.stage_all_preview(root)
                current_tree = preview["tree"]
            else:
                current_tree = current_index
            drifted = (
                str(expected_tree) != current_tree
                or str(expected_branch) != current_branch)
            if stage_all and not drifted:
                remembered = _remembered_git_index(
                    root, current_branch, current_tree)
                if remembered is not None and remembered != current_index:
                    drifted = True
            if drifted:
                return _git_commit_stale(
                    root, stage_all,
                    "The staged change drifted since the preview; "
                    "re-review before committing.")
            if not message:
                client, cfg = _git_draft_client()
                message = gitops.draft_commit_message(
                    root, client=client, cfg=cfg, stage_all=stage_all)
            # WP-9906B: forward DCO sign-off and commit-signing selection
            # (GPG/SSH) when the backend supports them, so a GUI commit can be
            # signed off/signed without any shell git invocation.
            extra: dict = {}
            signing = str(body.get("signing") or "").strip().lower()
            try:
                params = inspect.signature(gitops.create_commit).parameters
            except (TypeError, ValueError):
                params = {}
            if params:
                if "signoff" in params and body.get("signoff"):
                    extra["signoff"] = True
                if signing in ("gpg", "ssh"):
                    if "signing" in params:
                        extra["signing"] = signing
                    if "gpg_sign" in params and signing == "gpg":
                        extra["gpg_sign"] = True
            result = gitops.create_commit(
                root, message,
                stage_all=stage_all,
                allow_secrets=bool(body.get("allow_secrets")),
                expected_tree=expected_tree,
                expected_branch=expected_branch, **extra)
            status = _git_status_payload(root, stage_all=stage_all)
            return 200, {**status, **result,
                         "findings": status["findings"],
                         "has_secrets": status["has_secrets"]}
        except gitops.CommitStaleError as e:
            return _git_commit_stale(
                root, stage_all,
                str(e) or ("The staged change drifted since the preview; "
                           "re-review before committing."))
        except (gitops.GitOpsError, security.SecurityError, OSError) as e:
            return 400, {"ok": False, "detail": str(e)}

@post("/api/git/pr/draft")
def _git_pr_draft(q, body):
    """Draft a PR title/body from the branch diff; never pushes or creates."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    body = body or {}
    base = str(body.get("base") or "main").strip() or "main"
    draft = bool(body.get("draft", False))
    client, cfg = _git_draft_client()
    try:
        if draft:
            result = gitops.draft_pr(
                root, client=client, cfg=cfg, base=base, draft=True)
        else:
            result = gitops.draft_pr(
                root, client=client, cfg=cfg, base=base, draft=False)
    except (gitops.GitOpsError, security.SecurityError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}
    return 200, result


@post("/api/git/pr/create")
def _git_pr_create(q, body):
    """Open a PR explicitly submitted by the user (optionally --draft).

    The route never pushes the branch and never creates a PR implicitly;
    `draft: true` is passed through to `gh pr create --draft`."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    body = body or {}
    title = str(body.get("title") or "").strip()
    pr_body = str(body.get("body") or "").strip()
    base = str(body.get("base") or "main").strip() or "main"
    draft = bool(body.get("draft", False))
    if not title:
        return 400, {"ok": False, "detail": "A pull-request title is required."}
    try:
        if draft:
            result = gitops.create_pr(
                root, title, pr_body, base=base, draft=True)
        else:
            result = gitops.create_pr(
                root, title, pr_body, base=base, draft=False)
    except (gitops.GitOpsError, security.SecurityError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}
    return 200, result


@post("/api/git/branch")
def _git_branch(q, body):
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        stage_all = bool(body.get("stage_all"))
        result = gitops.create_branch(
            root, str(body.get("name") or ""),
            checkout=bool(body.get("checkout", True)))
        return 200, {**result, **_git_status_payload(root, stage_all=stage_all)}
    except (gitops.GitOpsError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}

def _reindex_after_restore(restored, deleted) -> None:
    """Keep an open index in step with files a checkpoint restore touched."""
    try:
        from .. import index as index_mod
        with STATE.lock:
            cfg = STATE.cfg
        idx = STATE.idx  # resolve lazy index outside STATE.lock
        if idx is None or cfg is None:
            return
        for rel in restored:
            idx = index_mod.reindex_file(idx, rel, cfg, save=False)
        for rel in deleted:
            idx.forget(rel)
        # WP-9101: batched incremental persistence (never a full rewrite).
        idx.save_files(list(restored) + list(deleted))
        with STATE.lock:
            STATE.idx = idx
            STATE.index_gen += 1
        STATE.apply_index(idx)
    except Exception:
        pass

def _pending_external_backups(root: Path) -> list[dict]:
    """Un-restored external file writes recorded for `root` (unified Undo)."""
    try:
        from .. import external_backups
        entries = external_backups.list_external_backups(root)
    except Exception:
        return []
    out: list[dict] = []
    for e in reversed(entries):
        if e.get("restored"):
            continue
        out.append({
            "backup_id": str(e.get("backup_id") or ""),
            "target_path": str(e.get("target_path") or ""),
            "existed": bool(e.get("existed")),
            "created_at": str(e.get("created_at") or ""),
            "action": "restore" if e.get("existed") else "delete",
        })
    return out


@get("/api/checkpoints")
def _checkpoints_list(q, body=None):
    """The checkpoint tree for the active workspace."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        items = checkpoints_mod.list_checkpoints(root)
        head = checkpoints_mod.head_id(root)
    except OSError as e:
        return 400, {"ok": False, "detail": str(e)}
    ext_pending = _pending_external_backups(root)
    return 200, {
        "ok": True,
        "root": str(root),
        "head_id": head,
        "checkpoints": [dict(cp, root_task_id=checkpoints_mod._checkpoint_root_task_id(cp))
                        for cp in items],
        "count": len(items),
        "external_pending": ext_pending,
    }

@post("/api/checkpoints/create")
def _checkpoints_create(q, body):
    """Record a manual named checkpoint (the header's pin button)."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    label = str(body.get("label") or body.get("name")
                or "manual checkpoint")
    try:
        cp = checkpoints_mod.create_checkpoint(root, label, mode="manual")
    except (checkpoints_mod.CheckpointError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}
    STATE.add_message("system", f"Checkpoint {cp['id']} recorded.",
                      kind="checkpoint")
    return 200, {"ok": True, "checkpoint": cp}

def _revert_pending_externals(root: Path, cp_timestamp: str = "") -> tuple[list[str], str]:
    """Revert pending external writes created at/after `cp_timestamp` (or the
    most recent un-restored external write when no timestamp filter applies)."""
    from .. import external_backups
    restored: list[str] = []
    pending = _pending_external_backups(root)
    if not pending:
        return restored, ""
    if cp_timestamp:
        count = sum(1 for e in pending if str(e.get("created_at") or "") >= cp_timestamp)
        limit = count if count > 0 else 1
    else:
        limit = 1
    for _ in range(limit):
        res = external_backups.undo_last_external_write(root)
        if not res.get("ok"):
            return restored, str(res.get("detail") or "")
        restored.extend(str(p) for p in (res.get("external_restored") or []))
    return restored, ""


@post("/api/checkpoints/restore")
def _checkpoints_restore(q, body):
    """Restore the whole workspace, or named files, from one checkpoint,
    and revert pending external writes consistently (Unified Undo)."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    with STATE.lock:
        busy = STATE.job is not None and STATE.job.active
    if busy:
        return 409, {"ok": False,
                     "detail": "A job is running. Wait for it or press Stop."}
    checkpoint_id = str(body.get("id") or body.get("checkpoint") or "")
    if not checkpoint_id:
        return 400, {"ok": False, "detail": "A checkpoint id is required."}
    files = body.get("files")
    if files is None and body.get("file"):
        files = [body.get("file")]
    if isinstance(files, str):
        files = [files]
    include_external = bool(body.get("include_external", files is None))
    ok, reason = workspace.check_maintenance_safe(
        root, action="restore", force=bool(body.get("force")))
    if not ok:
        return 409, {"ok": False, "detail": reason}
    try:
        workspace.acquire_lock(root)
    except workspace.ProjectBusy as e:
        return 409, {"ok": False, "detail": str(e)}
    ext_restored: list[str] = []
    ext_err = ""
    cp_ts = ""
    out: dict = {"ok": True, "checkpoint": checkpoint_id, "files": 0,
                 "restored": [], "deleted": []}
    try:
        if checkpoint_id != "__external__":
            try:
                for cp in checkpoints_mod.list_checkpoints(root):
                    if cp.get("id") == checkpoint_id:
                        cp_ts = str(cp.get("timestamp") or "")
                        break
            except OSError:
                cp_ts = ""
            try:
                out = checkpoints_mod.restore_checkpoint(root, checkpoint_id,
                                                         files=files)
            except checkpoints_mod.CheckpointError as e:
                return 404, {"ok": False, "detail": str(e)}
            except OSError as e:
                return 400, {"ok": False, "detail": str(e)}
            _reindex_after_restore(out.get("restored") or [],
                                   out.get("deleted") or [])
        if include_external or checkpoint_id == "__external__":
            ext_restored, ext_err = _revert_pending_externals(root, cp_ts)
    finally:
        workspace.release_lock(root)
    if checkpoint_id == "__external__" and not ext_restored:
        return 400, {"ok": False,
                     "detail": ext_err or "No pending external writes to revert."}
    parts: list[str] = []
    if checkpoint_id != "__external__":
        parts.append(f"Restored {out['files']} file(s) from {out['checkpoint']}.")
        if out.get("deleted"):
            parts.append(f"Removed {len(out['deleted'])} created file(s).")
    if ext_restored:
        parts.append(
            f"Reverted {len(ext_restored)} external file(s): "
            + ", ".join(ext_restored) + "."
        )
    elif ext_err:
        parts.append(f"External revert warning: {ext_err}")
    detail = " ".join(parts)
    STATE.add_message("system", detail, kind="restored")
    out["detail"] = detail
    out["external_restored"] = ext_restored
    if ext_err:
        out["external_error"] = ext_err
    return 200, out


# ---------------------------------------------------------------------------
# Revision-bound Issue-to-PR workflow routes (WP-9901B)
# ---------------------------------------------------------------------------

def _issue_task_payload(root, task):
    """Enrich a durable issue-workflow record with the stable summary fields."""
    if not isinstance(task, dict):
        return task
    try:
        from pedacito import issue_workflow as iw
        summary = iw.task_summary(task)
    except Exception:
        summary = {}
    out = dict(task)
    for key, value in summary.items():
        out.setdefault(key, value)
    # Canonical compatibility fields (revision, head_sha, status, stages,
    # ci_status/classification, approval state) are always present.
    out["id"] = out.get("task_id") or out.get("id") or ""
    out["revision"] = out.get("revision", summary.get("revision", 0))
    out["head_sha"] = out.get("head_sha", summary.get("head_sha", ""))
    out["status"] = out.get("status", summary.get("status", ""))
    out["stage"] = out.get("stage", summary.get("stage", ""))
    out["stages"] = out.get("stages") or summary.get("stages") or []
    out["ci_status"] = out.get("ci_status") or summary.get("ci_status") or {}
    cls = (out.get("ci_classification")
           or summary.get("ci_classification") or "")
    out["ci_classification"] = cls
    out["ci_state"] = cls
    out["classification"] = cls
    out["approvals"] = out.get("approvals") or summary.get("approvals") or {}
    out["approval_state"] = summary.get("approval_state") or {}
    out["approval"] = out["approval_state"]
    out["summary"] = summary
    return out


@get("/api/issue/workflows")
def _issue_workflows(q, body=None):
    """List durable issue-workflow tasks for the open project."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        from pedacito import issue_workflow as iw
        tasks = iw.list_tasks(root)
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc)}
    return 200, {"ok": True,
                 "tasks": [_issue_task_payload(root, t) for t in tasks]}


@get("/api/issue/workflow")
def _issue_workflow_get(q, body=None):
    """Read one durable issue-workflow task by id."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    q = q or {}
    raw_id = q.get("id") if q.get("id") is not None else q.get("task_id")
    if isinstance(raw_id, (list, tuple)):
        raw_id = raw_id[0] if raw_id else ""
    task_id = str(raw_id or "").strip()
    if not task_id:
        return 400, {"ok": False, "detail": "An issue workflow id is required."}
    try:
        from pedacito import issue_workflow as iw
        task = iw.load_task(root, task_id)
    except Exception as exc:
        return 404, {"ok": False, "detail": str(exc)}
    return 200, {"ok": True, "task": _issue_task_payload(root, task)}


@post("/api/issue/workflow/start")
def _issue_workflow_start(q, body):
    """Start a durable issue-workflow task (offline/local or online intake)."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    body = body if isinstance(body, dict) else {}
    issue_ref = str(body.get("issue_ref") or body.get("ref") or "").strip()
    brief = body.get("brief")
    if not issue_ref and not brief:
        return 400, {"ok": False,
                     "detail": "issue_ref or brief is required."}
    offline = bool(body.get("offline", False))
    if offline and not issue_ref:
        issue_ref = str(brief or "")
    try:
        from pedacito import issue_workflow as iw
        task = iw.create_task(
            root, issue_ref,
            offline=offline,
            brief=brief,
            title=str(body.get("title") or ""),
            base=body.get("base") or body.get("base_sha"),
        )
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc)}
    return 200, {"ok": True, "task": _issue_task_payload(root, task)}


@post("/api/issue/workflow/action")
def _issue_workflow_action(q, body):
    """Advance one issue-workflow stage (mutable stage API over HTTP)."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    body = body if isinstance(body, dict) else {}
    task_id = str(body.get("id") or body.get("task_id") or "").strip()
    action = str(body.get("action") or "").strip().lower()
    if not task_id or not action:
        return 400, {"ok": False,
                     "detail": "id and action are required."}
    payload = {k: v for k, v in body.items()
               if k not in ("id", "task_id", "action")}
    try:
        from pedacito import issue_workflow as iw
        result = iw.run_action(root, task_id, action, **payload)
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc), "error": str(exc)}
    task = result.get("task")
    if isinstance(task, dict):
        task = _issue_task_payload(root, task)
    out = dict(result)
    out["task"] = task
    if not out.get("ok"):
        if out.get("stale"):
            return 409, out
        if out.get("detail") is None and out.get("error") is not None:
            out["detail"] = out.get("error")
        return 400, out
    return 200, out


@post("/api/issue/workflow/approve")
def _issue_workflow_approve(q, body):
    """Revision+head_sha-bound approval; stale approvals fail closed (409)."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    body = body if isinstance(body, dict) else {}
    task_id = str(body.get("id") or body.get("task_id") or "").strip()
    if not task_id:
        return 400, {"ok": False, "detail": "id is required."}
    if "revision" not in body or body.get("revision") in (None, ""):
        return 400, {"ok": False, "detail": "revision is required."}
    if "head_sha" not in body or body.get("head_sha") in (None, ""):
        return 400, {"ok": False, "detail": "head_sha is required."}
    authority = bool(body.get("authority"))
    try:
        from pedacito import issue_workflow as iw
        result = iw.approve(
            root, task_id, body.get("revision"), body.get("head_sha"),
            authority=authority, note=str(body.get("note") or ""))
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc)}
    task = result.get("task")
    if isinstance(task, dict):
        task = _issue_task_payload(root, task)
    if not result.get("ok"):
        if result.get("stale"):
            return 409, {"ok": False, "stale": True,
                         "detail": result.get("detail") or "stale approval",
                         "task": task}
        return 400, {"ok": False, "detail": result.get("detail")
                     or "approval failed", "task": task}
    return 200, {"ok": True, "stale": False, "task": task,
                 "approval": (task or {}).get("approvals") if isinstance(task, dict) else {}}

