"""CI workflows: issue-to-PR, PR review and failing-CI analysis.

These helpers power ``pdc issue``, ``pdc review`` and ``pdc fix-ci`` and the
recipes under ``docs/ci/``. They are deliberately conservative:

* every external call is an argv list through ``subprocess.run(..., shell=False)``
  or :mod:`pedacito.proc`; no shell is ever involved;
* nothing here publishes a branch or force-updates a remote. Work is staged in
  the current checkout or an isolated worktree for a human to publish;
* CI logs and PR diffs are scanned and redacted before they reach a model,
  a saved proposal or a posted comment.

All network/model work is behind injectable callables (``gh_reader``,
``diff_reader``, ``runner``, ``poster``) so tests run fully offline.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import fileio, gitops, safety, security

__all__ = [
    "CiError",
    "redact_obj",
    "run_fix_ci",
    "run_issue_to_pr",
    "run_review_pr",
    "write_proposal",
]

_TIMEOUT = 120
_MAX_CONTEXT = 12000
_FORBIDDEN = ("push", "-f")
# Any argument starting with `--force` (e.g. `--force-with-lease`) also
# rewrites history or force-publishes, so it is refused too.
_FORBIDDEN_PREFIXES = ("--force",)


class CiError(RuntimeError):
    """A CI workflow was refused or an external command failed."""


# --- process plumbing -------------------------------------------------------

def _guard(argv: list[str]) -> list[str]:
    """Refuse argv that could publish or rewrite history autonomously."""
    for item in (str(a).lower() for a in argv):
        if item in _FORBIDDEN or any(
                item.startswith(p) for p in _FORBIDDEN_PREFIXES):
            raise CiError(
                f"refusing to run {item!r}: Pedacito never pushes or "
                "force-pushes on its own")
    return [str(item) for item in argv]


def _which(name: str) -> str:
    exe = shutil.which(name)
    if not exe:
        raise CiError(
            f"`{name}` is not installed or not on PATH; install it to use "
            "this workflow")
    return exe


def _run(argv: list[str], *, cwd: Path, timeout: int = _TIMEOUT,
         stdin_text: str | None = None,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    argv = _guard(argv)
    exe = shutil.which(argv[0]) or argv[0]
    merged = dict(os.environ)
    merged.update({"GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0",
                   "NO_COLOR": "1", "PAGER": "cat", "GIT_PAGER": "cat"})
    if env:
        merged.update(env)
    try:
        return subprocess.run(
            [exe, *argv[1:]], cwd=str(cwd), shell=False,
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, input=stdin_text, env=merged,
            stdin=None if stdin_text is not None else subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CiError(f"`{argv[0]}` failed to start: {exc}") from exc


def _output(proc: subprocess.CompletedProcess) -> str:
    return ((proc.stdout or "") + (proc.stderr or "")).strip()


def _root(project: str | Path) -> Path:
    try:
        root = Path(project).expanduser().resolve()
    except OSError as exc:
        raise CiError(f"could not resolve the project root: {exc}") from exc
    if not root.is_dir():
        raise CiError(f"project root is not a directory: {root}")
    return root


def _clean_ref(value: str) -> str:
    text = str(value or "").strip()
    if not text or text.startswith("-"):
        raise CiError(f"invalid issue/PR reference {value!r}")
    if any(ch in text for ch in ("\n", "\r", "\0")):
        raise CiError("issue/PR references cannot contain newlines")
    return text


# --- redaction / bounded context -------------------------------------------

def _redacted(text: str, root: Path | None = None) -> str:
    body = security.redact_secrets_in_text(
        str(text or ""), root, redact_acknowledged=True)
    return safety.redact(body)


def redact_obj(value: Any, root: Path | None = None) -> Any:
    """Recursively redact every string in a JSON-ready object."""
    if isinstance(value, str):
        return _redacted(value, root)
    if isinstance(value, list):
        return [redact_obj(item, root) for item in value]
    if isinstance(value, dict):
        return {str(key): redact_obj(item, root)
                for key, item in value.items()}
    return value


def _bounded(text: str, limit: int = _MAX_CONTEXT) -> str:
    body = str(text or "")
    if len(body) <= limit:
        return body
    head = limit // 3
    return body[:head] + "\n[... truncated ...]\n" + body[-(limit - head):]


def write_proposal(root: str | Path, group: str, data: dict[str, Any],
                   *, proposal_id: str | None = None) -> Path:
    """Write ``.pedacito/pr_watch/<group>/proposal_<id>.json`` atomically.

    The payload is redacted before it touches disk, and the group/id are
    restricted to safe filename components so a hostile PR number cannot
    traverse out of the state directory.
    """
    base = Path(root).expanduser().resolve()
    safe_group = _safe_component(group, "group")
    identifier = _safe_component(
        proposal_id or f"{int(time.time())}", "proposal id")
    directory = base / ".pedacito" / "pr_watch" / safe_group
    path = directory / f"proposal_{identifier}.json"
    payload = redact_obj(data, base)
    fileio.write(path, json.dumps(payload, indent=2, ensure_ascii=False,
                                  default=str) + "\n")
    return path


def _safe_component(value: str, label: str) -> str:
    text = str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", text or ""):
        raise CiError(f"unsafe {label} {value!r}")
    if text in (".", ".."):
        raise CiError(f"unsafe {label} {value!r}")
    return text


# --- gh readers -------------------------------------------------------------

def _gh_json(root: Path, *args: str) -> Any:
    proc = _run(["gh", *args], cwd=root)
    if proc.returncode != 0:
        raise CiError(_output(proc) or f"`gh {' '.join(args)}` failed")
    try:
        return json.loads(proc.stdout or "null")
    except ValueError as exc:
        raise CiError(f"`gh` returned invalid JSON: {exc}") from exc


def _gh_issue(root: Path, ref: str) -> dict[str, Any]:
    _which("gh")
    data = _gh_json(root, "issue", "view", ref,
                    "--json", "number,title,body,url,labels")
    if not isinstance(data, dict):
        raise CiError(f"`gh issue view {ref}` returned no issue")
    return data


def _gh_pr_diff(root: Path, pr: str | None, base: str) -> str:
    if pr:
        _which("gh")
        proc = _run(["gh", "pr", "diff", pr], cwd=root)
        if proc.returncode != 0:
            raise CiError(_output(proc) or f"`gh pr diff {pr}` failed")
        return proc.stdout or ""
    proc = _run(["git", "diff", "--no-color", f"{base}...HEAD"], cwd=root)
    if proc.returncode != 0:
        raise CiError(_output(proc) or "could not read the branch diff")
    return proc.stdout or ""


def _gh_pr_comment(root: Path, pr: str, body: str) -> dict[str, Any]:
    _which("gh")
    proc = _run(["gh", "pr", "comment", pr, "--body-file", "-"],
                cwd=root, stdin_text=body)
    if proc.returncode != 0:
        raise CiError(_output(proc) or "could not post the PR comment")
    return {"ok": True, "output": _output(proc)}


def _default_agent_runner(root: Path, task: str, *, apply: bool,
                          max_minutes: float = 10.0,
                          max_cost: float = 0.0,
                          timeout: float | None = None) -> dict[str, Any]:
    """Run one bounded task through ``python -m pedacito ask --json``.

    argv-only and ``shell=False``; the child inherits the caller's config and
    model. A failed run returns ``ok: False`` with the error instead of raising
    so a CI step can report it.
    """
    argv = [sys.executable, "-m", "pedacito", "ask", str(root),
            "-t", str(task), "--json", "--no-review",
            "--max-minutes", str(max(1, int(max_minutes)))]
    if max_cost and max_cost > 0:
        argv.extend(["--max-cost", str(float(max_cost))])
    if apply:
        argv.append("--apply")
    proc = _run(argv, cwd=root, timeout=timeout or 3600)
    payload: dict[str, Any] = {}
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if isinstance(candidate, dict):
            payload = candidate
    payload.setdefault("ok", proc.returncode == 0)
    payload["returncode"] = proc.returncode
    if proc.returncode != 0 and not payload.get("error"):
        payload["error"] = _output(proc)[:2000]
    return payload


# --- issue -> PR ------------------------------------------------------------

def run_issue_to_pr(
    project: str | Path,
    ref: str,
    *,
    apply: bool = False,
    branch: str | None = None,
    draft: bool = False,
    dry_run: bool = False,
    json_out: bool = False,
    gh_reader: Callable[[Path, str], dict[str, Any]] | None = None,
    runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fetch an issue, stage a branch and run one bounded implementation task.

    It never pushes and never opens a PR: the branch stays local (or the
    change stays in the working tree) until a human reviews and publishes it.
    ``draft`` prepares a PR title/body from the issue for later use.
    """
    root = _root(project)
    issue_ref = _clean_ref(ref)
    reader = gh_reader or _gh_issue
    issue = reader(root, issue_ref)
    number = issue.get("number")
    title = str(issue.get("title") or f"Issue {issue_ref}")
    body = _redacted(str(issue.get("body") or ""), root)
    task = _bounded(
        f"Implement the GitHub issue below in this project.\n\n"
        f"Issue #{number or issue_ref}: {title}\n\n{body}\n\n"
        "Keep the change focused, add or update tests, and run the project's "
        "verification command. Do not push or open a pull request.")

    result: dict[str, Any] = {
        "ok": True,
        "action": "issue-to-pr",
        "issue": {"number": number, "title": title,
                  "url": issue.get("url") or "",
                  "ref": issue_ref},
        "task": task,
        "apply": bool(apply),
        "branch": None,
        "dry_run": bool(dry_run),
        "pushed": False,
        "notes": ["Pedacito never pushes: review the change and push yourself."],
    }
    if draft:
        result["draft"] = {
            "title": f"Fix #{number}: {title}"[:120],
            "body": f"Closes #{number}.\n\n{_bounded(body, 4000)}",
        }
    if dry_run:
        return result

    if branch:
        branch_name = str(branch).strip()
        try:
            gitops._validate_branch(branch_name)  # type: ignore[attr-defined]
            current = gitops.status_hunks(root)["branch"]
            if current != branch_name:
                listed = _run(["git", "branch", "--list", branch_name],
                              cwd=root)
                if (listed.stdout or "").strip():
                    checkout = _run(["git", "checkout", branch_name], cwd=root)
                    if checkout.returncode != 0:
                        raise CiError(_output(checkout)
                                      or f"could not check out {branch_name}")
                else:
                    gitops.create_branch(root, branch_name)
        except gitops.GitOpsError as exc:
            raise CiError(str(exc)) from exc
        result["branch"] = branch_name

    run = runner or _default_agent_runner
    try:
        outcome = run(root, task, apply=apply, max_minutes=10.0)
    except Exception as exc:  # a CI step reports, it does not crash
        result.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return result
    result["runner"] = redact_obj(outcome, root)
    result["ok"] = bool(outcome.get("ok", True))
    return result


# --- PR review --------------------------------------------------------------

def _deterministic_review(files: list[str], added: int, removed: int,
                          findings: list, *, diff_truncated: bool = False,
                          full_diff_chars: int = 0,
                          omitted_files: list[str] | None = None) -> str:
    lines = ["## Pedacito review (automated, redacted)", "",
             f"- Files changed: {len(files)}",
             f"- Lines added/removed: +{added} / -{removed}"]
    if diff_truncated:
        omitted = list(omitted_files or [])
        scope_note = (
            "omitted/partial review scope: "
            + ", ".join(f"`{name}`" for name in omitted[:40])
            if omitted else "some diff hunks were omitted from review context"
        )
        lines.append(
            f"- Note: diff truncated to {_MAX_CONTEXT:,} chars "
            f"(full diff {full_diff_chars:,} chars); {scope_note}"
        )
    risky = [name for name in files
             if name.startswith((".github/", "docs/"))]
    if risky:
        lines.append("- Touches CI/docs paths: " + ", ".join(risky[:8]))
    if findings:
        lines.extend(["", "### Secret scan", ""])
        for finding in findings[:8]:
            lines.append(f"- {finding.kind} at {finding.file}:{finding.line} "
                         f"({finding.masked_preview})")
    lines.extend(["", "### Checklist", "",
                  "- [ ] Tests cover the behaviour change",
                  "- [ ] No secrets or credentials in the diff",
                  "- [ ] Public docs/locales updated when the CLI or settings "
                  "changed"])
    if files:
        lines.extend(["", "### Files", ""])
        lines.extend(f"- `{name}`" for name in files[:40])
    return "\n".join(lines)[:20000]


def _split_diff_by_file(diff: str) -> dict[str, str]:
    """Map changed file path -> full diff block from unified git diff."""
    blocks: dict[str, str] = {}
    current_lines: list[str] = []
    current_files: list[str] = []

    def _flush():
        if not current_lines:
            return
        text = "".join(current_lines)
        for path in current_files:
            blocks[path] = text

    for line in str(diff or "").splitlines(keepends=True):
        if line.startswith("diff --git "):
            _flush()
            current_lines = [line]
            current_files = []
            m = re.match(r"^diff --git a/.+? b/(.+)$", line.rstrip("\r\n"))
            if m:
                current_files.append(m.group(1).strip())
            continue
        current_lines.append(line)
        if line.startswith("+++ b/"):
            name = line[len("+++ b/"):].strip()
            if name and name != "/dev/null" and name not in current_files:
                current_files.append(name)
        elif line.startswith("rename to "):
            name = line[len("rename to "):].strip()
            if name and name not in current_files:
                current_files.append(name)
    _flush()
    return blocks


def _omitted_scope(redacted_full: str, safe_diff: str,
                   all_files: list[str]) -> list[str]:
    """Files whose diff block was omitted or only partially kept in `safe_diff`."""
    if len(redacted_full) <= _MAX_CONTEXT:
        return []
    blocks = _split_diff_by_file(redacted_full)
    omitted: list[str] = []
    for name in all_files:
        block = blocks.get(name, "")
        if block:
            if block not in safe_diff:
                omitted.append(name)
        elif f"+++ b/{name}" not in safe_diff and f"rename to {name}" not in safe_diff:
            omitted.append(name)
    return omitted


def _diff_stats(diff: str) -> tuple[list[str], int, int]:
    files: list[str] = []
    added = removed = 0
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            name = line[len("+++ b/"):].strip()
            if name and name != "/dev/null":
                files.append(name)
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    # Prefer rename-aware names when present.
    renamed = re.findall(r"^rename to (.+)$", diff, flags=re.MULTILINE)
    if renamed:
        files.extend(renamed)
    files = sorted(dict.fromkeys(files))
    return files, added, removed


def run_review_pr(
    project: str | Path,
    *,
    base: str = "main",
    pr: str | None = None,
    post: bool = False,
    dry_run: bool = False,
    json_out: bool = False,
    no_model: bool = False,
    diff_reader: Callable[[Path, str | None, str], str] | None = None,
    poster: Callable[[Path, str, str], dict[str, Any]] | None = None,
    runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Review a PR/branch diff, scan for secrets, and optionally post.

    The comment is redacted and never uses GitHub's approve/request-changes
    verbs: a human keeps the merge decision. ``--post`` is a no-op in
    ``dry_run``.
    """
    root = _root(project)
    pr_ref = _clean_ref(pr) if pr else None
    base_ref = _clean_ref(base)
    reader = diff_reader or _gh_pr_diff
    diff = reader(root, pr_ref, base_ref)
    findings = security.scan_text_for_secrets(diff, "<pull request diff>")
    redacted_full = _redacted(diff, root)
    files, added, removed = _diff_stats(redacted_full)
    safe_diff = _bounded(redacted_full)
    diff_truncated = len(redacted_full) > _MAX_CONTEXT
    omitted_files = _omitted_scope(redacted_full, safe_diff, files)
    body = _deterministic_review(
        files, added, removed, findings,
        diff_truncated=diff_truncated,
        full_diff_chars=len(redacted_full),
        omitted_files=omitted_files,
    )
    model_reply = ""
    if not no_model and runner is not None:
        prompt = (
            "Review this pull request diff. Report only concrete defects, "
            "missing tests and risky changes. Do not invent files.\n\n"
            + safe_diff)
        try:
            outcome = runner(root, prompt, apply=False, max_minutes=5.0)
        except Exception as exc:
            outcome = {"ok": False, "error": str(exc)}
        model_reply = _redacted(str(outcome.get("reply") or ""), root)
        if model_reply:
            body = (body + "\n\n### Model review\n\n"
                    + _bounded(model_reply, 8000))
            # WP-9019: source-ground the model review summary. Material flags
            # (fabricated files/symbols, false test-pass claims) are surfaced
            # in the body so a human can see them; a clean review is unchanged.
            try:
                from . import review as review_mod
                report = review_mod.verify_review_summary(model_reply, root)
                if getattr(report, "material_count", 0) > 0:
                    lines = ["\n\n## Grounding Check", str(report.summary)]
                    for finding in getattr(report, "findings", [])[:10]:
                        lines.append(
                            f"- [{finding.severity}] {finding.kind}: "
                            f"{finding.claim}")
                    body = body + "\n".join(lines)
            except Exception:
                pass
    posted: dict[str, Any] | None = None
    if post and not dry_run:
        if not pr_ref:
            raise CiError("`review --post` needs --pr NUMBER")
        poster_fn = poster or _gh_pr_comment
        posted = poster_fn(root, pr_ref, body)
    return {
        "ok": True,
        "action": "review-pr",
        "pr": pr_ref,
        "base": base_ref,
        "files": files,
        "added": added,
        "removed": removed,
        "diff_truncated": diff_truncated,
        "omitted_files": omitted_files,
        "secret_findings": [finding.to_dict() for finding in findings],
        "body": body,
        "posted": bool(posted),
        "dry_run": bool(dry_run),
        "pushed": False,
    }


# --- failing CI -------------------------------------------------------------

def _resolve_log(root: Path, *, pr: str | None, run_id: str | None,
                 log_file: str | Path | None) -> tuple[str, str]:
    if log_file:
        try:
            path = security.resolve_safe_path(root, log_file)
        except (security.SecurityError, OSError, ValueError) as exc:
            raise CiError(f"refusing the CI log path: {exc}") from exc
        return fileio.read_text(path), str(path)
    if run_id:
        _which("gh")
        proc = _run(["gh", "run", "view", _clean_ref(run_id),
                     "--log-failed"], cwd=root)
        if proc.returncode != 0:
            raise CiError(_output(proc) or "could not read the failed CI log")
        return proc.stdout or "", f"run {run_id}"
    if pr:
        _which("gh")
        proc = _run(["gh", "pr", "checks", _clean_ref(pr)], cwd=root)
        if proc.returncode not in (0, 1, 8):  # 8: checks pending/failing
            raise CiError(_output(proc) or "could not read the PR checks")
        return proc.stdout or "", f"pr {pr} checks"
    raise CiError("fix-ci needs --pr, --run-id or --log FILE")


def run_fix_ci(
    project: str | Path,
    *,
    pr: str | None = None,
    run_id: str | None = None,
    log_file: str | Path | None = None,
    worktree: bool = False,
    dry_run: bool = False,
    json_out: bool = False,
    log_reader: Callable[..., tuple[str, str]] | None = None,
    runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Turn a failing-CI log into a bounded fix staged in an isolated worktree.

    Without ``worktree`` this is analysis only: it returns the task and a
    proposal path, and never writes source. With ``worktree`` it cuts a
    ``pedacito/fix-ci-*`` worktree, runs one bounded task there, and writes a
    redacted proposal. It never commits, pushes or force-pushes.
    """
    from . import worktree as worktree_mod

    root = _root(project)
    reader = log_reader or _resolve_log
    log_text, source = reader(root, pr=pr, run_id=run_id, log_file=log_file)
    safe_log = _bounded(_redacted(log_text, root))
    task = (
        "The CI for this change is failing. Diagnose the failure from the "
        "log below, apply the smallest correct fix, and run the relevant "
        "tests. Do not push.\n\n"
        f"CI source: {source}\n\n```\n{safe_log}\n```")
    result: dict[str, Any] = {
        "ok": True,
        "action": "fix-ci",
        "pr": pr,
        "run_id": run_id,
        "log_source": source,
        "task": task,
        "worktree": None,
        "branch": None,
        "dry_run": bool(dry_run),
        "pushed": False,
        "notes": ["nothing is pushed; review and publish the fix yourself"],
    }
    if dry_run:
        proposal = write_proposal(root, pr or run_id or "manual",
                                  {"action": "fix-ci", "task": task,
                                   "log_source": source, "dry_run": True},
                                  proposal_id="dry_run")
        result["proposal"] = str(proposal)
        return result
    if not worktree:
        result["needs_worktree"] = True
        proposal = write_proposal(root, pr or run_id or "manual",
                                  {"action": "fix-ci", "task": task,
                                   "log_source": source,
                                   "needs_worktree": True},
                                  proposal_id="analysis")
        result["proposal"] = str(proposal)
        return result

    name = f"fix-ci-{pr or run_id or 'local'}"
    try:
        dest = worktree_mod.create(root, name, base="HEAD",
                                   dirty_policy="refuse")
    except worktree_mod.WorktreeError as exc:
        raise CiError(str(exc)) from exc
    run = runner or _default_agent_runner
    try:
        outcome = run(dest, task, apply=True, max_minutes=15.0)
    except Exception as exc:
        outcome = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    diff = _worktree_diff(dest)
    proposal = write_proposal(
        root, pr or run_id or "manual",
        {"action": "fix-ci", "pr": pr, "run_id": run_id,
         "log_source": source, "task": task, "runner": outcome,
         "worktree": str(dest), "branch": f"pedacito/{name}",
         "diff": diff, "pushed": False,
         "approval": {
             "required": True,
             "note": "review the worktree, then commit and push yourself",
         }},
        proposal_id="staged")
    result.update({
        "ok": bool(outcome.get("ok", True)),
        "worktree": str(dest),
        "branch": f"pedacito/{name}",
        "proposal": str(proposal),
        "runner": redact_obj(outcome, root),
    })
    return result


def _worktree_diff(root: Path) -> str:
    """A bounded, redacted diff of a worktree's uncommitted change."""
    files = _run(["git", "status", "--porcelain"], cwd=root)
    if files.returncode != 0:
        return ""
    parts: list[str] = []
    for line in (files.stdout or "").splitlines():
        name = line[3:].strip()
        if not name:
            continue
        proc = _run(["git", "diff", "--no-color", "--", name], cwd=root)
        if (proc.stdout or "").strip():
            parts.append(proc.stdout or "")
        else:
            try:
                text = fileio.read_text(
                    security.resolve_safe_path(root, name))
            except (security.SecurityError, OSError, ValueError):
                continue
            parts.append(f"diff --git a/{name} b/{name}\n"
                         f"new file: {name}\n{text}")
    return _bounded(_redacted("\n".join(parts), root))
