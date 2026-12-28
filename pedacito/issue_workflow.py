"""Revision-bound Issue-to-PR workflow (WP-9901B).

One durable, data-only JSON task record lives under
``<root>/.pedacito/issue_workflows/<task_id>.json``.  The record binds every
stage to an integer ``revision`` and an exact ``head_sha`` so approvals and
remote mutations can never be applied to a stale change.

Stages
------
``issue_intake -> reproduction -> implementation -> hunk_review -> draft_pr ->
ci_triage -> review_feedback``.  Every state change is saved atomically and
appended to the durable timeline.

Safety
------
* Offline workflows never make a network call and never require ``gh``.
* Draft PRs are local drafts only.
* Remote mutations (push / PR create / PR comment) refuse unless the caller
  explicitly passes ``authority=True``; an authorized mutation is recorded as
  a human intervention.
* CI triage distinguishes runner-capacity delay from a real code failure:
  queued/in-progress/pending/waiting/concurrency/runner-not-acquired evidence
  is ``queued_capacity_delay`` and never increments ``repair_attempts`` or
  triggers a repair.  Only ``code_failure`` increments ``repair_attempts``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

__all__ = [
    "IssueWorkflow",
    "IssueWorkflowError",
    "STAGES",
    "CI_STATES",
    "create_task",
    "load_task",
    "list_tasks",
    "save_task",
    "update_stage",
    "record_repro",
    "record_implementation",
    "implement",
    "record_hunk_review",
    "review_hunk",
    "approve",
    "approve_task",
    "classify_ci_state",
    "triage_ci",
    "draft_pr",
    "submit_review_feedback",
    "resume_task",
    "task_summary",
    "deny_task",
    "interrupt_task",
    "authorize",
    "push_remote",
    "push_branch",
    "create_remote_pr",
    "comment_remote",
    "comment_pr",
    "create_pr",
    "open_pr",
    "remote_push",
    "remote_comment",
    "run_action",
    "run_offline_workflow",
    "run_mocked_online_workflow",
    "start",
    "cli_adapter",
]

STAGES = (
    "issue_intake",
    "reproduction",
    "implementation",
    "hunk_review",
    "draft_pr",
    "ci_triage",
    "review_feedback",
)

CI_STATES = ("queued_capacity_delay", "code_failure", "passed")

_STATE_DIR = Path(".pedacito") / "issue_workflows"
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
_MAX_TEXT = 12000
_TIMEOUT = 120


class IssueWorkflowError(RuntimeError):
    """An issue workflow validation or execution error."""


# ---------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z")


def _now_epoch() -> float:
    return time.time()


def _bounded(text: Any, limit: int = _MAX_TEXT) -> str:
    body = str(text or "")
    if len(body) <= limit:
        return body
    head = limit // 3
    return body[:head] + "\n[... truncated ...]\n" + body[-(limit - head):]


def _resolve_root(root: Any) -> Path:
    if isinstance(root, IssueWorkflow):
        return root.root
    if root is None:
        return Path.cwd().expanduser().resolve()
    return Path(root).expanduser().resolve()


def _safe_id(task_id: Any) -> str:
    text = str(task_id or "").strip()
    if not text or not _SAFE_ID_RE.fullmatch(text) or text in (".", ".."):
        raise IssueWorkflowError(f"invalid issue workflow task id {task_id!r}")
    return text


def _state_dir(root: Path) -> Path:
    return _resolve_root(root) / _STATE_DIR


def _record_path(root: Path, task_id: str) -> Path:
    return _state_dir(root) / f"{_safe_id(task_id)}.json"


def _json_safe(value: Any) -> Any:
    """Return a JSON-only copy; reject callables (records stay data-only)."""
    if callable(value):
        raise IssueWorkflowError("workflow records must be data-only (callable found)")
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, set):
        return sorted(_json_safe(v) for v in value)
    return str(value)


def _atomic_write(path: Path, text: str) -> None:
    from . import fileio
    fileio.write(path, text)


def _git(root: Path, *args: str, timeout: int = 30,
         stdin_text: str | None = None) -> subprocess.CompletedProcess:
    merged = dict(os.environ)
    merged.update({"GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat",
                   "PAGER": "cat", "NO_COLOR": "1"})
    try:
        return subprocess.run(
            ["git", *args], cwd=str(root), shell=False, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout,
            input=stdin_text, env=merged,
            stdin=None if stdin_text is not None else subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise IssueWorkflowError(f"git {args[:1]} failed to start: {exc}") from exc


def _git_head(root: Path) -> str:
    try:
        proc = _git(root, "rev-parse", "HEAD")
    except IssueWorkflowError:
        return ""
    return (proc.stdout or "").strip() if proc.returncode == 0 else ""


def _workspace_tree_sha(root: Path) -> str:
    """Deterministic tree hash for non-git/local directories (state excluded)."""
    root = _resolve_root(root)
    h = hashlib.sha1()
    skip = {".git", ".pedacito", "__pycache__", ".venv", "venv", "node_modules"}
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for name in sorted(filenames):
            if count >= 4000:
                break
            p = Path(dirpath) / name
            try:
                rel = p.relative_to(root).as_posix()
                data = p.read_bytes()
            except OSError:
                continue
            h.update(rel.encode("utf-8", "replace"))
            h.update(hashlib.sha256(data).digest())
            count += 1
    return h.hexdigest()


def _current_head_sha(root: Path) -> str:
    """Exact HEAD when clean, else a deterministic content-bound workspace SHA.

    A local patch applied to the working tree is not committed automatically;
    binding ``head_sha`` to a hash of HEAD + the working-tree diff still makes
    every approval revision-bound and changes whenever the patch drifts.
    """
    root = _resolve_root(root)
    head = _git_head(root)
    diff = ""
    untracked: list[tuple[str, str]] = []
    try:
        p = _git(root, "diff", "--no-color", "HEAD")
        if p.returncode == 0:
            diff = p.stdout or ""
        st = _git(root, "status", "--porcelain=v1", "-uall")
        if st.returncode == 0:
            for line in (st.stdout or "").splitlines():
                if len(line) < 4:
                    continue
                rel = line[3:].strip()
                if " -> " in rel:
                    rel = rel.split(" -> ", 1)[1].strip()
                if rel.startswith(".pedacito/") or rel == ".pedacito":
                    continue
                if line[:2] == "??":
                    try:
                        body = (root / rel).read_text(
                            encoding="utf-8", errors="replace")
                    except OSError:
                        body = ""
                    untracked.append((rel, body))
                elif not diff:
                    diff += f"\n{line}\n"
    except Exception:
        pass
    if not diff.strip() and not untracked:
        return head or _workspace_tree_sha(root)
    h = hashlib.sha1()
    h.update((head or "").encode("utf-8", "replace"))
    h.update(diff.encode("utf-8", "replace"))
    for rel, body in sorted(untracked):
        h.update(rel.encode("utf-8", "replace"))
        h.update(body.encode("utf-8", "replace"))
    return h.hexdigest()


def _local_diff(root: Path) -> str:
    try:
        proc = _git(root, "diff", "--no-color")
        if proc.returncode == 0 and (proc.stdout or "").strip():
            return proc.stdout or ""
    except IssueWorkflowError:
        pass
    return ""


def _read_brief(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    try:
        p = Path(text).expanduser()
        if p.is_file():
            return p.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        pass
    return text


def _first_title(text: str, fallback: str = "") -> str:
    for line in str(text or "").splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line[:160]
    return fallback


def _normalise_decision(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in ("approve", "approved", "accept", "accepted", "ok", "keep",
                "pass", "passed"):
        return "approved"
    if text in ("reject", "rejected", "deny", "denied", "discard", "drop",
                "fail", "failed"):
        return "rejected"
    if text in ("", "pending", "review", "needs_review"):
        return "pending"
    return text


def _parse_hunks(diff: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    current_path = ""
    current_header = ""
    body: list[str] = []
    idx = 0

    def _flush() -> None:
        nonlocal body, current_header, idx
        if not current_header:
            body = []
            return
        text = current_header + "\n" + "\n".join(body)
        entries.append({
            "path": current_path,
            "hunk": current_header,
            "index": idx,
            "hunk_sha": hashlib.sha1(
                text.encode("utf-8", "replace")).hexdigest(),
        })
        idx += 1
        body = []
        current_header = ""

    for line in str(diff or "").splitlines():
        if line.startswith("diff --git "):
            _flush()
            m = re.match(r"^diff --git a/.+? b/(.+)$", line)
            current_path = m.group(1).strip() if m else current_path
            continue
        if line.startswith("+++ b/"):
            _flush()
            current_path = line[len("+++ b/"):].strip()
            continue
        if line.startswith("+++ /dev/null"):
            _flush()
            current_path = current_path
            continue
        if line.startswith("@@"):
            _flush()
            current_header = line
            body = []
            continue
        if current_header:
            body.append(line)
    _flush()
    return entries


def _coerce_epoch(record: dict[str, Any]) -> float:
    try:
        val = record.get("created_at_epoch")
        if val is not None:
            return float(val)
    except (TypeError, ValueError):
        pass
    raw = str(record.get("created_at") or "")
    if raw:
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return _now_epoch()


def _stamp(record: dict[str, Any], action: str, *, stage: str | None = None,
           status: str | None = None, detail: str = "", **extra: Any) -> None:
    now = _now()
    if stage is not None:
        record["stage"] = stage
    if status is not None:
        record["status"] = status
    stages = record.setdefault("stages", [])
    cur = str(record.get("stage") or "")
    if cur and cur not in stages:
        stages.append(cur)
    entry = {
        "at": now,
        "action": action,
        "stage": record.get("stage", ""),
        "status": record.get("status", ""),
        "revision": int(record.get("revision", 0) or 0),
        "head_sha": str(record.get("head_sha", "") or ""),
        "detail": _bounded(detail, 2000),
    }
    for key, value in extra.items():
        if value is not None:
            entry[key] = value
    timeline = record.setdefault("timeline", [])
    timeline.append(entry)
    record["stage_history"] = list(timeline)
    record["updated_at"] = now


def _record_human(record: dict[str, Any], action: str, *,
                  authority: bool = False, detail: str = "") -> dict[str, Any]:
    entry = {
        "action": str(action),
        "authority": bool(authority),
        "revision": int(record.get("revision", 0) or 0),
        "head_sha": str(record.get("head_sha", "") or ""),
        "at": _now(),
        "detail": _bounded(detail, 1000),
    }
    interventions = record.setdefault("human_interventions", [])
    interventions.append(entry)
    record["human_intervention_count"] = len(interventions)
    return entry


def _record_authority(record: dict[str, Any], scope: str, *,
                      authority: bool, detail: str = "") -> None:
    auth = record.setdefault("authority", {})
    if not isinstance(auth, dict):
        auth = {}
        record["authority"] = auth
    scope = str(scope or "remote")
    auth[scope] = bool(authority)
    auth["last"] = {
        "scope": scope,
        "authority": bool(authority),
        "revision": int(record.get("revision", 0) or 0),
        "head_sha": str(record.get("head_sha", "") or ""),
        "at": _now(),
        "detail": _bounded(detail, 500),
    }
    mutations = auth.setdefault("mutations", [])
    if isinstance(mutations, list):
        mutations.append(dict(auth["last"]))


# ---------------------------------------------------------------------------
# root/task-id flexible argument plumbing
# ---------------------------------------------------------------------------

def _looks_like_root(value: Any) -> bool:
    if isinstance(value, (Path, os.PathLike)):
        return True
    if isinstance(value, str):
        if value in (".", "..") or os.sep in value:
            try:
                return Path(value).expanduser().is_dir() or value in (".", "..")
            except OSError:
                return value in (".", "..")
        try:
            return Path(value).expanduser().is_dir()
        except OSError:
            return False
    return False


def _split_root_id(args: tuple, kwargs: dict, *,
                   id_keys: tuple[str, ...] = ("task_id", "id")) -> tuple[Path, str, list]:
    kws = dict(kwargs)
    root = kws.pop("root", None)
    workflow = kws.pop("workflow", None)
    if workflow is not None and root is None:
        root = workflow.root if isinstance(workflow, IssueWorkflow) else workflow
    task_id = None
    for key in id_keys:
        if key in kws and kws[key] is not None and task_id is None:
            task_id = kws.pop(key)
        elif key in kws and kws[key] is None:
            kws.pop(key, None)
    rest = list(args)
    if rest and isinstance(rest[0], IssueWorkflow):
        wf = rest.pop(0)
        if root is None:
            root = wf.root
    if root is None and rest:
        if _looks_like_root(rest[0]):
            root = rest.pop(0)
        elif isinstance(rest[0], str) and rest[0].startswith("wf_"):
            # task id as sole first positional with no explicit root
            pass
        elif isinstance(rest[0], str) and not _looks_like_root(rest[0]):
            # Ambiguous string; a non-path first argument is treated as the id
            # when no root was supplied.
            pass
    if root is None:
        root = Path.cwd()
    resolved_root = _resolve_root(root)
    if task_id is None and rest:
        cand = rest[0]
        # If root came from kwargs and first positional was another root, skip.
        if isinstance(cand, (Path, os.PathLike)):
            if _resolve_root(cand) == resolved_root:
                rest.pop(0)
        if rest:
            task_id = rest.pop(0)
    # put remaining keyword args back into caller-visible dict
    kwargs.clear()
    kwargs.update(kws)
    return resolved_root, str(task_id or ""), rest


def _require_id(task_id: Any) -> str:
    text = str(task_id or "").strip()
    if not text:
        raise IssueWorkflowError("a task_id is required")
    return _safe_id(text)


def _invoke_callable(fn: Callable, attempts: list[Callable[[], Any]]) -> Any:
    last_exc: Exception | None = None
    for attempt in attempts:
        try:
            return attempt()
        except TypeError as exc:
            last_exc = exc
        except Exception:
            raise
    if last_exc is not None:
        raise last_exc
    return fn()


def _normalise_result(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, tuple):
        if len(value) == 2 and isinstance(value[0], bool):
            return {"ok": value[0], "output": str(value[1] or "")}
        return {"ok": True, "output": str(value)}
    if value is None:
        return {"ok": True, "output": ""}
    return {"ok": True, "output": str(value)}


def _split_check_command(text: str) -> list[str]:
    """Split a local check command without a shell, preserving Windows paths."""
    try:
        if os.name == "nt":
            tokens = shlex.split(text, posix=False)
            out: list[str] = []
            for token in tokens:
                if (len(token) >= 2 and token[0] == token[-1]
                        and token[0] in ("'", '"')):
                    token = token[1:-1]
                out.append(token)
            return out
        return shlex.split(text)
    except ValueError as exc:
        raise IssueWorkflowError(f"invalid check command: {exc}") from exc


def _run_local_check(root: Path, command: Any = None, *,
                     runner: Callable | None = None,
                     timeout: int = _TIMEOUT) -> dict[str, Any]:
    """Run one local check command/subprocess or injected runner (no shell)."""
    root = _resolve_root(root)
    if callable(runner):
        attempts = []
        if command is not None:
            attempts.extend([
                lambda: runner(root, command),
                lambda: runner(command, cwd=root),
                lambda: runner(root=root, command=command),
                lambda: runner(command),
            ])
        else:
            attempts.extend([
                lambda: runner(root),
                lambda: runner(root, None),
                lambda: runner(root, ""),
                lambda: runner(root=root),
                lambda: runner(root=root, command=""),
                lambda: runner(),
            ])
        out = _normalise_result(_invoke_callable(runner, attempts))
    elif command is not None and not isinstance(command, str):
        if isinstance(command, (list, tuple)):
            cwd = root
            argv = [str(x) for x in command]
            proc = subprocess.run(
                argv, cwd=str(cwd), shell=False, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
                stdin=subprocess.DEVNULL)
            out = {"ok": proc.returncode == 0,
                   "returncode": proc.returncode,
                   "output": ((proc.stdout or "") + (proc.stderr or "")).strip()}
        else:
            raise IssueWorkflowError("check command must be a string, list or runner")
    elif command is not None and str(command).strip():
        cmd_text = str(command).strip()
        argv = _split_check_command(cmd_text)
        if not argv:
            raise IssueWorkflowError("empty check command")
        try:
            proc = subprocess.run(
                argv, cwd=str(root), shell=False, capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=timeout, stdin=subprocess.DEVNULL)
            out = {"ok": proc.returncode == 0,
                   "returncode": proc.returncode,
                   "output": ((proc.stdout or "") + (proc.stderr or "")).strip()}
        except (OSError, subprocess.SubprocessError) as exc:
            out = {"ok": False, "returncode": 127,
                   "output": f"could not run check: {exc}", "error": str(exc)}
    else:
        out = {"ok": True, "returncode": 0, "output": "", "skipped": True}
    if "command" not in out and command is not None:
        out["command"] = str(command)
    if "output" in out:
        out["output"] = _bounded(out.get("output"), 8000)
    return out


def _check_ok(result: dict[str, Any]) -> bool:
    if "ok" in result:
        return bool(result.get("ok"))
    if "passed" in result:
        return bool(result.get("passed"))
    if "tests_ok" in result:
        return bool(result.get("tests_ok"))
    rc = result.get("returncode", result.get("exit_code"))
    if rc is not None:
        try:
            return int(rc) == 0
        except (TypeError, ValueError):
            return False
    return True


def _apply_patch(root: Path, patch_text: str) -> None:
    text = str(patch_text or "")
    if not text.strip():
        return
    check = _git(root, "apply", "--check", "-", stdin_text=text)
    if check.returncode != 0:
        err = ((check.stderr or "") + (check.stdout or "")).strip()
        raise IssueWorkflowError(f"local patch does not apply: {err[:500]}")
    proc = _git(root, "apply", "--whitespace=nowarn", "-", stdin_text=text)
    if proc.returncode != 0:
        err = ((proc.stderr or "") + (proc.stdout or "")).strip()
        raise IssueWorkflowError(f"local patch failed: {err[:500]}")


# ---------------------------------------------------------------------------
# CI classification
# ---------------------------------------------------------------------------

_QUEUED_PATTERNS = (
    r"\bqueued?\b", r"\bqueue\b", r"\bin[ _-]?progress\b", r"\bwaiting\b",
    r"\bpending\b", r"\bconcurren(?:cy|t)\b", r"\bcapacity\b",
    r"runner\s+not\s+acquired", r"runner.*not.*acquired",
    r"not\s+(?:yet\s+)?acquired", r"waiting\s+for.*runner",
    r"no\s+runner\s+available",
    r"runner\s+(?:is\s+)?(?:busy|unavailable|pending|queued)",
    r"acquiring\s+runner", r"\bwaiting\s+to\s+start\b",
    r"workflow\s+pending", r"check\s+(?:is\s+)?pending",
    r"jobs?\s+pending", r"startup\s+delay", r"throttl(?:ed|ing)",
)
_FAIL_PATTERNS = (
    r"\bfailed\b", r"\bfailure\b", r"\berrors?\b", r"\bfatal\b",
    r"assertionerror", r"\btraceback\b", r"exit\s+code\s+[1-9]\d*",
    r"return(?:ed)?\s+non[- ]?zero", r"\bexception\b", r"\bfailures?\b",
    r"npm\s+err!", r"\bpanic:", r"\bkilled\b", r"\btimed?\s*out\b",
    r"\btests?\s+failed\b", r"\b[1-9]\d*\s+failed\b", r"\bfail\b",
)
_PASS_PATTERNS = (
    r"\bpassed\b", r"\bpass\b", r"\bsuccess(?:ful|fully)?\b", r"\bsucceeded\b",
    r"\bgreen\b", r"\bok\b", r"all\s+checks?\s+passed",
    r"checks?\s+(?:are\s+)?green", r"0\s+failed", r"exit\s+code\s+0",
    r"\bcompleted\s+successfully\b", r"\bno\s+errors?\b",
)
_NEG_FAIL_PATTERNS = (
    r"\b0\s+failed\b", r"\bno\s+failures?\b", r"\bno\s+errors?\b",
    r"\bwithout\s+errors?\b",
)


def _ci_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        parts: list[str] = []
        for key in ("classification", "state", "status", "conclusion",
                    "phase", "message", "detail", "reason", "output",
                    "stdout", "stderr", "text", "log", "raw", "name"):
            if key in value and value[key] is not None:
                parts.append(f"{key}: {value[key]}")
        if not parts:
            for k, v in value.items():
                parts.append(f"{k}: {v}")
        return "\n".join(parts)
    if isinstance(value, (list, tuple)):
        chunks = []
        for item in value:
            if isinstance(item, dict):
                chunks.append(_ci_text(item))
            else:
                chunks.append(str(item))
        return "\n".join(chunks)
    return str(value)


def classify_ci_state(ci: Any = None, *, status: Any = None, ok: bool | None = None,
                      returncode: int | None = None) -> str:
    """Classify CI evidence as one of the three explicit states.

    Returns exactly ``"queued_capacity_delay"``, ``"code_failure"`` or
    ``"passed"``.  Queue/capacity/in-progress/waiting/pending/concurrency/
    runner-not-acquired signals are capacity delay, never a code failure.
    """
    if isinstance(ci, dict):
        # 1. Explicit canonical classification fields win.
        for key in ("classification", "ci_state", "kind"):
            explicit = str(ci.get(key) or "").strip().lower()
            if explicit in CI_STATES:
                return explicit
        # 2. Structured state/status/conclusion fields.
        for key in ("state", "status", "conclusion"):
            explicit = str(ci.get(key) or "").strip().lower()
            if not explicit:
                continue
            if explicit in ("queued", "queue", "in_progress", "in-progress",
                            "pending", "waiting", "capacity",
                            "runner_not_acquired", "queued_capacity_delay"):
                return "queued_capacity_delay"
            if explicit in ("failure", "failed", "error", "failing",
                            "code_failure", "timed_out"):
                return "code_failure"
            if explicit in ("success", "succeeded", "green", "ok", "passed"):
                return "passed"
        # 3. Boolean/exit-code fields fold into the same decision below.
        for key in ("ok", "passed", "tests_ok", "success"):
            if key in ci and ci.get(key) is not None and ok is None:
                try:
                    ok = bool(ci.get(key))
                except Exception:
                    pass
        for key in ("returncode", "exit_code"):
            if key in ci and ci.get(key) is not None and returncode is None:
                try:
                    returncode = int(ci.get(key))
                except (TypeError, ValueError):
                    pass
    if isinstance(ci, str):
        try:
            p = Path(ci).expanduser()
            if p.is_file():
                ci = p.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass
    text = _ci_text(ci if ci is not None else status)
    low = text.lower().strip()
    # Strong failure evidence wins unless it is only a negated count.
    cleaned = low
    for pat in _NEG_FAIL_PATTERNS:
        cleaned = re.sub(pat, " ", cleaned)
    queued = any(re.search(p, low) for p in _QUEUED_PATTERNS)
    failure = any(re.search(p, cleaned) for p in _FAIL_PATTERNS)
    # Explicit structured "ok" / returncode input.
    if ok is False or (returncode is not None and int(returncode) != 0):
        # Still classify queue/capacity messages as capacity delay (e.g. a
        # cancelled/queued workflow step with a non-zero synthetic exit).
        strong_failure = any(
            re.search(p, cleaned) for p in _FAIL_PATTERNS
            if p not in (r"\bfail\b", r"\berrors?\b"))
        if queued and not strong_failure:
            return "queued_capacity_delay"
        return "code_failure"
    # Genuine failure logs.
    passed = (any(re.search(p, cleaned) for p in _PASS_PATTERNS)
              or any(re.search(p, low) for p in _NEG_FAIL_PATTERNS))
    if queued and not failure:
        return "queued_capacity_delay"
    if failure:
        # A queued/pending line alongside a real failure log is a code failure.
        return "code_failure"
    if queued:
        return "queued_capacity_delay"
    if passed or ok is True or (returncode is not None and int(returncode) == 0):
        return "passed"
    if not low:
        # Unknown/empty is conservatively treated as waiting, never a repair.
        return "queued_capacity_delay"
    return "queued_capacity_delay"


# ---------------------------------------------------------------------------
# IssueWorkflow class
# ---------------------------------------------------------------------------

class IssueWorkflow:
    """Durable revision-bound Issue-to-PR workflow rooted at a project."""

    def __init__(self, root: str | Path):
        self.root = _resolve_root(root)

    # -- persistence -------------------------------------------------------
    def path_for(self, task_id: str) -> Path:
        return _record_path(self.root, task_id)

    def save_task(self, record: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(record, dict):
            raise IssueWorkflowError("task record must be a dict")
        task_id = _require_id(record.get("task_id"))
        data = _json_safe(record)
        data["task_id"] = task_id
        data["updated_at"] = _now()
        data.setdefault("created_at", data["updated_at"])
        data.setdefault("revision", 1)
        data.setdefault("head_sha", "")
        data.setdefault("base_sha", data.get("head_sha", ""))
        timeline = data.get("timeline")
        if not isinstance(timeline, list):
            timeline = []
        data["timeline"] = timeline
        data["stage_history"] = list(timeline)
        if not isinstance(data.get("stages"), list):
            stage = str(data.get("stage") or data.get("status") or STAGES[0])
            data["stages"] = [stage]
        data.setdefault("hunk_reviews", [])
        data.setdefault("review_feedback", [])
        data.setdefault("approvals", {"approved_revision": None,
                                      "approved_sha": None})
        data.setdefault("authority", {"push": False, "pr": False,
                                      "comment": False, "approve": False})
        data.setdefault("human_interventions", [])
        data.setdefault("human_intervention_count",
                        len(data["human_interventions"]))
        data.setdefault("repair_attempts", 0)
        data.setdefault("elapsed_to_verified_sec", None)
        path = self.path_for(task_id)
        _atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False,
                                       default=str) + "\n")
        return data

    def load_task(self, task_id: str) -> dict[str, Any]:
        tid = _require_id(task_id)
        path = self.path_for(tid)
        if not path.is_file():
            raise IssueWorkflowError(f"issue workflow task {tid!r} not found")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise IssueWorkflowError(f"could not read task {tid!r}: {exc}") from exc
        if not isinstance(data, dict):
            raise IssueWorkflowError(f"task {tid!r} is not a JSON object")
        data.setdefault("task_id", tid)
        data.setdefault("revision", 1)
        data.setdefault("timeline", [])
        if not isinstance(data.get("timeline"), list):
            data["timeline"] = []
        data["stage_history"] = list(data["timeline"])
        data.setdefault("stages", [str(data.get("stage") or "issue_intake")])
        data.setdefault("hunk_reviews", [])
        data.setdefault("review_feedback", [])
        data.setdefault("approvals", {"approved_revision": None,
                                      "approved_sha": None})
        data.setdefault("authority", {"push": False, "pr": False,
                                      "comment": False, "approve": False})
        data.setdefault("human_interventions", [])
        data.setdefault("human_intervention_count",
                        len(data["human_interventions"]))
        data.setdefault("repair_attempts", 0)
        data.setdefault("elapsed_to_verified_sec", None)
        return data

    def list_tasks(self) -> list[dict[str, Any]]:
        directory = _state_dir(self.root)
        if not directory.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for path in sorted(directory.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("task_id"):
                out.append(data)
        out.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
        return out

    # -- intake ------------------------------------------------------------
    def create_task(self, issue_ref: str = "", *, title: str = "",
                    brief: Any = None, brief_text: str = "",
                    issue: dict[str, Any] | None = None,
                    offline: bool = False, base: str | None = None,
                    base_sha: str | None = None, task_id: str | None = None,
                    issue_reader: Callable[..., Any] | None = None) -> dict[str, Any]:
        issue_data: dict[str, Any] = dict(issue or {})
        if not issue_data and not offline and callable(issue_reader) and issue_ref:
            issue_data = _normalise_result(
                _invoke_callable(issue_reader, [
                    lambda: issue_reader(self.root, issue_ref),
                    lambda: issue_reader(issue_ref),
                ]))
        ref = str(issue_ref or issue_data.get("url")
                  or issue_data.get("number") or "").strip()
        brief_body = ""
        if brief_text:
            brief_body = str(brief_text)
        elif brief is not None:
            brief_body = _read_brief(brief)
            if not ref:
                try:
                    if Path(str(brief)).expanduser().is_file():
                        ref = str(Path(str(brief)).expanduser())
                except (OSError, ValueError):
                    pass
        elif ref:
            candidate = _read_brief(ref)
            if candidate != ref or _looks_like_existing_file(ref):
                brief_body = candidate
        if not brief_body:
            brief_body = _read_brief(issue_data.get("body") or "")
        if not ref:
            if brief is not None:
                ref = str(brief)
            elif brief_body:
                ref = "local-brief"
            else:
                ref = str(issue_data.get("title") or "local-issue")
        resolved_title = (str(title or issue_data.get("title") or "").strip()
                          or _first_title(brief_body, fallback=ref[:120]))
        head = base_sha
        if head is None:
            if base:
                try:
                    p = _git(self.root, "rev-parse", base)
                    head = (p.stdout or "").strip() if p.returncode == 0 else ""
                except IssueWorkflowError:
                    head = ""
            if not head:
                head = _current_head_sha(self.root)
        base_value = base_sha or head
        if base and base_sha is None:
            try:
                p = _git(self.root, "rev-parse", base)
                if p.returncode == 0 and (p.stdout or "").strip():
                    base_value = (p.stdout or "").strip()
            except IssueWorkflowError:
                pass
        if task_id is None:
            task_id = f"wf_{int(time.time())}_{uuid.uuid4().hex[:8]}"
        tid = _safe_id(task_id)
        now = _now()
        epoch = _now_epoch()
        record: dict[str, Any] = {
            "task_id": tid,
            "id": tid,
            "revision": 1,
            "issue_ref": str(ref),
            "title": resolved_title,
            "brief": _bounded(brief_body, 8000),
            "offline": bool(offline),
            "base_sha": str(base_value or ""),
            "base": str(base or ""),
            "head_sha": str(head or ""),
            "repro_evidence": {},
            "repro_history": [],
            "implementation": {},
            "local_diff": "",
            "hunks": [],
            "hunk_reviews": [],
            "pr_draft": {},
            "ci_status": {},
            "ci_classification": "",
            "ci_state": "",
            "review_feedback": [],
            "approvals": {
                "approved_revision": None,
                "approved_sha": None,
                "authority": False,
                "approved_at": "",
            },
            "authority": {
                "push": False,
                "pr": False,
                "comment": False,
                "approve": False,
                "mutations": [],
                "last": {},
            },
            "human_interventions": [],
            "human_intervention_count": 0,
            "timeline": [],
            "stage_history": [],
            "stages": ["issue_intake"],
            "stage": "issue_intake",
            "status": "issue_intake",
            "repair_attempts": 0,
            "elapsed_to_verified_sec": None,
            "created_at": now,
            "updated_at": now,
            "created_at_epoch": epoch,
        }
        if issue_data:
            record["issue"] = {
                "number": issue_data.get("number"),
                "url": issue_data.get("url") or "",
                "title": issue_data.get("title") or resolved_title,
                "labels": issue_data.get("labels") or [],
            }
        _stamp(record, "intake", stage="issue_intake", status="issue_intake",
               detail=f"issue intake: {resolved_title}")
        return self.save_task(record)

    # -- stage mutations ---------------------------------------------------
    def update_stage(self, task_id: str, stage: str | None = None, *,
                     status: str | None = None,
                     interrupt_after_review: bool = False,
                     **updates: Any) -> dict[str, Any]:
        record = self.load_task(task_id)
        record["revision"] = int(record.get("revision", 0) or 0) + 1
        if interrupt_after_review or str(stage or "") == "interrupt_after_review":
            if str(stage or "") == "interrupt_after_review":
                current = "hunk_review"
            else:
                current = str(record.get("stage") or "hunk_review")
                if current not in ("hunk_review",) and stage not in (None,):
                    current = str(stage)
            record["stage"] = current if current else "hunk_review"
            record["interrupted_after"] = record["stage"]
            record["status"] = "interrupted"
            _stamp(record, "interrupt_after_review",
                   detail=str(updates.get("detail") or "interrupted"))
            return self.save_task(record)
        target_stage = str(stage or record.get("stage") or "issue_intake")
        if target_stage not in STAGES and target_stage not in ("interrupted", "verified"):
            target_stage = str(record.get("stage") or "issue_intake")
        record["stage"] = target_stage
        record["status"] = str(status or target_stage)
        for key, value in updates.items():
            if key == "detail":
                continue
            if key == "head_sha":
                record["head_sha"] = str(value or "")
            elif key in ("human_interventions", "authority"):
                if isinstance(value, dict) and key == "authority":
                    record["authority"] = {
                        **dict(record.get("authority") or {}), **value}
                else:
                    record[key] = _json_safe(value)
            elif key in ("timeline", "stage_history"):
                continue
            else:
                record[key] = _json_safe(value)
        _stamp(record, "update_stage", stage=record["stage"],
               status=record["status"],
               detail=str(updates.get("detail") or ""))
        return self.save_task(record)

    def record_repro(self, task_id: str, evidence: Any = None, *,
                     command: Any = None, runner: Callable | None = None,
                     timeout: int = _TIMEOUT, ok: bool | None = None,
                     output: Any = None, summary: str = "",
                     **kwargs: Any) -> dict[str, Any]:
        record = self.load_task(task_id)
        check: dict[str, Any] = {}
        if command is not None or callable(runner):
            check = _run_local_check(self.root, command, runner=runner,
                                     timeout=timeout)
        if isinstance(evidence, dict):
            data = dict(evidence)
        elif evidence is not None:
            data = {"summary": _bounded(str(evidence), 2000)}
        else:
            data = {}
        if check:
            data["check"] = check
            data["ok"] = _check_ok(check)
            data["output"] = check.get("output", "")
            if command is not None:
                data["command"] = str(command)
        if ok is not None:
            data["ok"] = bool(ok)
        if output is not None:
            data["output"] = _bounded(output, 8000)
        if summary:
            data["summary"] = _bounded(summary, 2000)
        data.setdefault("at", _now())
        data.setdefault("offline", bool(record.get("offline")))
        record["revision"] = int(record.get("revision", 0) or 0) + 1
        record["repro_evidence"] = data
        history = record.setdefault("repro_history", [])
        if isinstance(history, list):
            history.append(dict(data))
        _stamp(record, "reproduce", stage="reproduction", status="reproduction",
               detail=str(data.get("summary") or data.get("command") or ""))
        return self.save_task(record)

    def implement(self, task_id: str, *, patch: Any = None,
                  patch_path: Any = None, diff: Any = None,
                  runner: Callable | None = None, apply: bool = True,
                  task_text: str = "", timeout: int = _TIMEOUT,
                  **kwargs: Any) -> dict[str, Any]:
        record = self.load_task(task_id)
        patch_text = ""
        if patch_path is not None:
            patch_text = _read_brief(patch_path)
        elif patch is not None:
            p = _read_brief(patch)
            patch_text = p
        elif diff is not None:
            patch_text = str(diff)
        implementation: dict[str, Any] = dict(record.get("implementation") or {})
        error = ""
        if callable(runner):
            task_desc = str(task_text or record.get("title") or record.get("issue_ref") or "")
            attempts = [
                lambda: runner(self.root, task_desc, apply=apply, max_minutes=10.0),
                lambda: runner(self.root, task_desc, apply=apply),
                lambda: runner(self.root, task_desc),
                lambda: runner(task_desc, apply=apply),
                lambda: runner(root=self.root, task=task_desc, apply=apply),
            ]
            try:
                outcome = _normalise_result(_invoke_callable(runner, attempts))
            except Exception as exc:
                outcome = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            implementation["runner"] = outcome
            if outcome.get("ok") is False:
                error = str(outcome.get("error") or "implementation runner failed")
            if not patch_text:
                patch_text = str(outcome.get("diff") or outcome.get("patch")
                                 or outcome.get("local_diff") or "")
        if patch_text.strip() and apply:
            try:
                _apply_patch(self.root, patch_text)
                implementation["applied"] = True
            except IssueWorkflowError as exc:
                implementation["applied"] = False
                error = str(exc)
        elif patch_text.strip() and not apply:
            implementation["applied"] = False
            implementation["apply_skipped"] = True
        local = patch_text if patch_text.strip() else _local_diff(self.root)
        if not local:
            local = str(record.get("local_diff") or "")
        implementation.update({
            "diff": _bounded(local, 60000),
            "patch": _bounded(patch_text, 60000),
            "error": error,
            "recorded_at": _now(),
        })
        record["implementation"] = implementation
        record["local_diff"] = _bounded(local, 60000)
        record["hunks"] = _parse_hunks(local)
        record["head_sha"] = _current_head_sha(self.root)
        record["revision"] = int(record.get("revision", 0) or 0) + 1
        if error and not patch_text.strip():
            _stamp(record, "implement", stage="implementation",
                   status="failed", detail=error)
            record["status"] = "failed"
            record["error"] = error
        else:
            _stamp(record, "implement", stage="implementation",
                   status="implementation" if not error else "implementation_error",
                   detail=error or f"{len(record['hunks'])} hunk(s)")
        return self.save_task(record)

    def review_hunk(self, task_id: str, path: Any = None,
                    decision: Any = None, *, hunk: Any = None,
                    sha: str | None = None, reviewer: str = "",
                    authority: bool = False,
                    interrupt_after_review: bool = False,
                    note: str = "") -> dict[str, Any]:
        record = self.load_task(task_id)
        if isinstance(path, dict):
            data = dict(path)
            path = data.get("path", data.get("file", ""))
            if decision is None:
                decision = data.get("decision", data.get("status", ""))
            if hunk is None:
                hunk = data.get("hunk")
            if sha is None:
                sha = data.get("sha")
        elif path is not None and decision is None:
            # review_hunk(id, decision) is ambiguous; treat short decision
            # words as a decision for the single hunk when no path was given.
            low = str(path).strip().lower()
            if low in ("approved", "rejected", "pending", "accept", "reject",
                       "approve", "deny", "denied"):
                decision = path
                path = ""
        decision_norm = _normalise_decision(
            decision if decision is not None else "pending")
        if not path:
            hunks = record.get("hunks") or []
            if hunk is not None:
                try:
                    idx = int(hunk)
                    if 0 <= idx < len(hunks):
                        path = hunks[idx].get("path", "")
                        hunk = hunks[idx].get("hunk", hunk)
                except (TypeError, ValueError):
                    path = str(hunk or "")
            elif hunks and len(hunks) == 1:
                path = hunks[0].get("path", "")
                hunk = hunks[0].get("hunk", hunk)
        hunk_key = str(hunk or "")
        entry = {
            "path": str(path or ""),
            "hunk": hunk_key,
            "sha": str(sha or record.get("head_sha") or ""),
            "decision": decision_norm,
            "reviewer": str(reviewer or ""),
            "authority": bool(authority),
            "reviewed_at": _now(),
        }
        if note:
            entry["note"] = _bounded(note, 1000)
        reviews = record.setdefault("hunk_reviews", [])
        replaced = False
        for i, old in enumerate(list(reviews)):
            if (isinstance(old, dict)
                    and str(old.get("path") or "") == entry["path"]
                    and str(old.get("hunk") or "") == entry["hunk"]):
                reviews[i] = entry
                replaced = True
                break
        if not replaced:
            reviews.append(entry)
        record["revision"] = int(record.get("revision", 0) or 0) + 1
        record["stage"] = "hunk_review"
        record["status"] = "interrupted" if interrupt_after_review else "hunk_review"
        if interrupt_after_review:
            record["interrupted_after"] = "hunk_review"
        detail = f"{entry['path']} {entry['decision']}".strip()
        _stamp(record, "review_hunk" if not interrupt_after_review
               else "interrupt_after_review",
               stage="hunk_review", status=record["status"], detail=detail,
               decision=entry["decision"], path=entry["path"])
        return self.save_task(record)

    def draft_pr(self, task_id: str, *, title: str | None = None,
                 body: str | None = None, base: str | None = None,
                 draft: bool = True, **kwargs: Any) -> dict[str, Any]:
        record = self.load_task(task_id)
        title_text = (str(title or "").strip()
                      or f"Fix: {record.get('title') or record.get('issue_ref') or 'issue'}")
        body_text = str(body or "").strip()
        if not body_text:
            ref = str(record.get("issue_ref") or "")
            brief = str(record.get("brief") or "")
            body_text = (f"Addresses {ref}.\n\n{_bounded(brief, 4000)}").strip()
        pr = {
            "title": title_text[:160],
            "body": body_text,
            "base": str(base or record.get("base") or "main"),
            "head_sha": str(record.get("head_sha") or ""),
            "draft": bool(draft),
            "local_only": True,
            "remote_created": False,
            "url": "",
            "created_at": _now(),
        }
        record["pr_draft"] = pr
        record["revision"] = int(record.get("revision", 0) or 0) + 1
        _stamp(record, "draft_pr", stage="draft_pr", status="draft_pr",
               detail=pr["title"])
        return self.save_task(record)

    def triage_ci(self, task_id: str, ci_text: Any = None, *,
                  classification: str | None = None,
                  status: Any = None, ok: bool | None = None,
                  returncode: int | None = None,
                  gh_runner: Callable | None = None,
                  runner: Callable | None = None,
                  command: Any = None,
                  timeout: int = _TIMEOUT,
                  note: str = "") -> dict[str, Any]:
        record = self.load_task(task_id)
        raw_text = ci_text
        if callable(runner) or (command is not None and ci_text is None):
            check = _run_local_check(self.root, command, runner=runner,
                                     timeout=timeout)
            raw_text = check
            if classification is None:
                explicit = check.get("classification") or check.get("ci_state")
                if str(explicit or "") in CI_STATES:
                    classification = str(explicit)
                elif "ok" in check:
                    ok = bool(check.get("ok"))
                    returncode = check.get("returncode",
                                           check.get("exit_code"))
        if callable(gh_runner) and ci_text is None:
            raw_text = _normalise_result(
                _invoke_callable(gh_runner, [
                    lambda: gh_runner(self.root, record.get("pr_draft") or {}),
                    lambda: gh_runner(self.root, record),
                    lambda: gh_runner(),
                ]))
        if raw_text is None and status is not None:
            raw_text = status
        # A file path passed as CI evidence is read locally (never fetched).
        if isinstance(raw_text, str):
            try:
                p = Path(raw_text).expanduser()
                if p.is_file():
                    raw_text = p.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
        if classification is not None and str(classification) not in CI_STATES:
            # Accept friendly aliases without changing the public vocabulary.
            low = str(classification).strip().lower()
            if low in ("queued", "in_progress", "pending", "waiting"):
                classification = "queued_capacity_delay"
            elif low in ("failed", "failure", "error", "failing"):
                classification = "code_failure"
            elif low in ("pass", "success", "green", "ok"):
                classification = "passed"
        if classification in CI_STATES:
            cls = str(classification)
        else:
            cls = classify_ci_state(raw_text, status=status, ok=ok,
                                    returncode=returncode)
        attempts = int(record.get("repair_attempts", 0)
                       or (record.get("ci_status") or {}).get("repair_attempts", 0)
                       or 0)
        repair_triggered = cls == "code_failure"
        if repair_triggered:
            attempts += 1
        record["repair_attempts"] = attempts
        now = _now()
        detail = {
            "classification": cls,
            "state": cls,
            "kind": cls,
            "text": _bounded(_ci_text(raw_text), 8000),
            "repair_attempts": attempts,
            "repair_triggered": repair_triggered,
            "checked_at": now,
            "passed": cls == "passed",
        }
        if note:
            detail["note"] = _bounded(note, 1000)
        record["ci_status"] = detail
        record["ci_classification"] = cls
        record["ci_state"] = cls
        record["revision"] = int(record.get("revision", 0) or 0) + 1
        if cls == "passed":
            elapsed = max(0.0, round(_now_epoch() - _coerce_epoch(record), 3))
            record["elapsed_to_verified_sec"] = elapsed
            record["verified_at"] = now
            _stamp(record, "triage_ci", stage="ci_triage", status="verified",
                   detail=cls)
            record["status"] = "verified"
        elif cls == "code_failure":
            _stamp(record, "triage_ci", stage="ci_triage", status="needs_repair",
                   detail=f"{cls} (repair_attempts={attempts})")
            record["status"] = "needs_repair"
        else:
            _stamp(record, "triage_ci", stage="ci_triage",
                   status="queued_capacity_delay",
                   detail="queued/capacity delay; no code repair triggered")
            record["status"] = "queued_capacity_delay"
        return self.save_task(record)

    def submit_review_feedback(self, task_id: str, feedback: Any = None, *,
                               body: str = "", author: str = "",
                               path: str = "", line: Any = None,
                               note: str = "", **kwargs: Any) -> dict[str, Any]:
        record = self.load_task(task_id)
        items: list[dict[str, Any]] = []
        raw = feedback if feedback is not None else body
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    entry = dict(item)
                else:
                    entry = {"body": _bounded(str(item), 4000)}
                entry.setdefault("body", str(entry.get("comment") or ""))
                entry.setdefault("received_at", _now())
                items.append(entry)
        elif isinstance(raw, dict):
            entry = dict(raw)
            entry.setdefault("body", str(entry.get("comment")
                                          or entry.get("detail") or ""))
            entry.setdefault("received_at", _now())
            items.append(entry)
        elif raw is not None and str(raw).strip():
            items.append({
                "body": _bounded(str(raw), 4000),
                "author": str(author or ""),
                "path": str(path or ""),
                "line": line,
                "note": _bounded(note, 1000),
                "received_at": _now(),
            })
        if items:
            existing = record.setdefault("review_feedback", [])
            if isinstance(existing, list):
                existing.extend(items)
            else:
                record["review_feedback"] = items
        record["revision"] = int(record.get("revision", 0) or 0) + 1
        _stamp(record, "review_feedback", stage="review_feedback",
               status="review_feedback",
               detail=f"{len(items)} feedback item(s)")
        return self.save_task(record)

    # -- approval / human actions -----------------------------------------
    def approve(self, task_id: str, revision: Any, head_sha: Any, *,
                authority: bool = False, note: str = "") -> dict[str, Any]:
        record = self.load_task(task_id)
        try:
            rev_int = int(revision)
        except (TypeError, ValueError):
            rev_int = -1
        current_rev = int(record.get("revision", 0) or 0)
        current_sha = str(record.get("head_sha", "") or "")
        if rev_int != current_rev or str(head_sha or "") != current_sha:
            return {
                "ok": False,
                "stale": True,
                "detail": (
                    f"stale approval: requested revision={revision!r} "
                    f"head_sha={head_sha!r}, current revision={current_rev} "
                    f"head_sha={current_sha!r}"),
                "task": record,
                "record": record,
                "current_revision": current_rev,
                "current_head_sha": current_sha,
            }
        approved_at = _now()
        record["approvals"] = {
            "approved_revision": current_rev,
            "approved_sha": current_sha,
            "authority": bool(authority),
            "approved_at": approved_at,
            "note": _bounded(note, 1000),
        }
        _record_authority(record, "approve", authority=bool(authority),
                          detail=f"approve revision {current_rev}")
        _record_human(record, "approve", authority=bool(authority),
                      detail=f"revision={current_rev} head_sha={current_sha} {note}".strip())
        _stamp(record, "approve", detail=f"revision {current_rev} approved")
        saved = self.save_task(record)
        return {"ok": True, "stale": False, "task": saved, "record": saved,
                "approvals": saved.get("approvals"),
                "task_id": saved["task_id"], "revision": saved["revision"],
                "head_sha": saved["head_sha"]}

    def deny_task(self, task_id: str, *, note: str = "") -> dict[str, Any]:
        record = self.load_task(task_id)
        record["revision"] = int(record.get("revision", 0) or 0) + 1
        record["status"] = "denied"
        record["denial"] = {"note": _bounded(note, 1000), "at": _now()}
        _record_human(record, "deny", authority=True, detail=note)
        _stamp(record, "deny", status="denied", detail=note)
        return self.save_task(record)

    def interrupt_task(self, task_id: str, *, note: str = "") -> dict[str, Any]:
        record = self.load_task(task_id)
        current = str(record.get("stage") or "issue_intake")
        record["revision"] = int(record.get("revision", 0) or 0) + 1
        record["status"] = "interrupted"
        record["interrupted_after"] = current
        _record_human(record, "interrupt", authority=True, detail=note)
        _stamp(record, "interrupt", status="interrupted", detail=note)
        return self.save_task(record)

    def authorize(self, task_id: str, *, scope: str = "remote",
                  authority: bool = True, note: str = "") -> dict[str, Any]:
        record = self.load_task(task_id)
        if not authority:
            raise IssueWorkflowError(
                "authorize requires explicit authority=True")
        record["revision"] = int(record.get("revision", 0) or 0) + 1
        _record_authority(record, scope, authority=True, detail=note)
        _record_human(record, "authorize", authority=True,
                      detail=f"scope={scope} {note}".strip())
        _stamp(record, "authorize", detail=f"scope={scope}")
        return self.save_task(record)

    def resume_task(self, task_id: str | None = None, *,
                    auto_continue: bool = False, **kwargs: Any) -> dict[str, Any]:
        if not task_id:
            tasks = self.list_tasks()
            interrupted = [t for t in tasks if t.get("status") == "interrupted"]
            chosen = (interrupted or tasks)
            if not chosen:
                raise IssueWorkflowError("no issue workflow tasks to resume")
            task_id = chosen[0]["task_id"]
        record = self.load_task(str(task_id))
        resumed_from = ""
        if record.get("status") == "interrupted":
            resumed_from = str(record.get("interrupted_after")
                               or record.get("stage") or "hunk_review")
            record["stage"] = resumed_from
            record["status"] = resumed_from
            record.pop("interrupted_after", None)
            record["revision"] = int(record.get("revision", 0) or 0) + 1
            _record_human(record, "resume", authority=False,
                          detail=f"resume from {resumed_from}")
            _stamp(record, "resume", stage=resumed_from, status=resumed_from,
                   detail=f"resumed from {resumed_from}")
            record = self.save_task(record)
        next_action = _recommend_next_action(record)
        out = dict(record)
        out.update({
            "ok": True,
            "task": record,
            "record": record,
            "next_action": next_action,
            "recommended_action": next_action,
            "resumed_from": resumed_from,
        })
        return out

    # -- remote mutations (authority-gated) --------------------------------
    def _remote_mutation(self, task_id: str, action: str, *,
                         authority: bool = False,
                         remote_runner: Callable | None = None,
                         detail: str = "", **params: Any) -> dict[str, Any]:
        record = self.load_task(task_id)
        if not bool(authority):
            return {
                "ok": False,
                "requires_authority": True,
                "error": "explicit authority=True is required for remote mutation",
                "detail": "explicit authority=True is required for remote mutation",
                "task": record,
                "record": record,
            }
        if record.get("offline"):
            return {
                "ok": False,
                "offline": True,
                "error": "offline workflow: remote mutation is disabled",
                "detail": "offline workflow: remote mutation is disabled",
                "task": record,
                "record": record,
            }
        result: dict[str, Any]
        if callable(remote_runner):
            try:
                result = _normalise_result(_invoke_callable(remote_runner, [
                    lambda: remote_runner(action, record, **params),
                    lambda: remote_runner(action, record),
                    lambda: remote_runner(root=self.root, action=action,
                                          record=record, **params),
                ]))
            except Exception as exc:
                result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            result = _default_remote_mutation(self.root, action, record, params)
        ok = bool(result.get("ok", True))
        scope = "push" if action in ("push", "push_remote", "push_branch") else (
            "comment" if action in ("comment", "comment_remote", "comment_pr")
            else "pr")
        record["revision"] = int(record.get("revision", 0) or 0) + 1
        _record_authority(record, scope, authority=True,
                          detail=detail or action)
        _record_human(record, action, authority=True,
                      detail=detail or f"remote {action} ok={ok}")
        if action in ("push", "push_remote", "push_branch"):
            record.setdefault("remote", {})["push"] = result
        elif action in ("comment", "comment_remote", "comment_pr"):
            record.setdefault("remote", {})["comment"] = result
        else:
            record.setdefault("remote", {})["pr"] = result
            if ok and result.get("url"):
                record.setdefault("pr_draft", {})["url"] = str(result["url"])
                record.setdefault("pr_draft", {})["remote_created"] = True
        _stamp(record, action, detail=str(result.get("detail")
                                           or result.get("error") or detail))
        saved = self.save_task(record)
        out = {"ok": ok, "task": saved, "record": saved,
               "detail": result.get("detail") or result.get("error") or "",
               "result": result}
        if not ok:
            out["error"] = result.get("error") or "remote mutation failed"
        return out

    def push_remote(self, task_id: str, *, authority: bool = False,
                    remote_runner: Callable | None = None,
                    branch: str | None = None, **kwargs: Any) -> dict[str, Any]:
        return self._remote_mutation(task_id, "push", authority=authority,
                                     remote_runner=remote_runner,
                                     branch=branch, **kwargs)

    def create_remote_pr(self, task_id: str, *, authority: bool = False,
                         remote_runner: Callable | None = None,
                         **kwargs: Any) -> dict[str, Any]:
        return self._remote_mutation(task_id, "pr", authority=authority,
                                     remote_runner=remote_runner, **kwargs)

    def comment_remote(self, task_id: str, *, body: str = "",
                       authority: bool = False,
                       remote_runner: Callable | None = None,
                       **kwargs: Any) -> dict[str, Any]:
        return self._remote_mutation(task_id, "comment", authority=authority,
                                     remote_runner=remote_runner,
                                     body=body, **kwargs)

    # compatibility aliases
    push_branch = push_remote
    comment_pr = comment_remote
    open_pr = create_remote_pr

    # -- summary -----------------------------------------------------------
    def task_summary(self, task_id: str | dict[str, Any] | None = None) -> dict[str, Any]:
        if isinstance(task_id, dict):
            record = dict(task_id)
        elif task_id is None:
            tasks = self.list_tasks()
            if not tasks:
                raise IssueWorkflowError("no issue workflow tasks found")
            record = tasks[0]
        else:
            record = self.load_task(str(task_id))
        return _summary_from_record(record)

    # -- workflow runners --------------------------------------------------
    def run_offline_workflow(self, issue_ref: str | None = None, *,
                             brief: Any = None, brief_text: str = "",
                             title: str = "", patch: Any = None,
                             patch_path: Any = None, diff: Any = None,
                             apply_patch: bool = True, base: str | None = None,
                             base_sha: str | None = None,
                             check_cmd: Any = None, verify_cmd: Any = None,
                             check_runner: Callable | None = None,
                             runner: Callable | None = None,
                             repro_cmd: Any = None,
                             repro_runner: Callable | None = None,
                             repro_evidence: Any = None,
                             ci_text: Any = None, ci_state: Any = None,
                             ci_classification: str | None = None,
                             hunk_reviews: Any = None,
                             review_decision: str = "approved",
                             review_feedback: Any = None,
                             interrupt_after_review: bool = False,
                             task_id: str | None = None,
                             implementation_runner: Callable | None = None,
                             timeout: int = _TIMEOUT,
                             **kwargs: Any) -> dict[str, Any]:
        if brief is None and brief_text == "" and issue_ref:
            # Local brief path or text; never network.
            brief = issue_ref
        record = self.create_task(
            str(issue_ref or ""), title=title, brief=brief,
            brief_text=brief_text, offline=True, base=base,
            base_sha=base_sha, task_id=task_id)
        return self._run_workflow_body(
            record, patch=patch, patch_path=patch_path, diff=diff,
            apply_patch=apply_patch, check_cmd=check_cmd or verify_cmd,
            check_runner=check_runner, runner=runner, repro_cmd=repro_cmd,
            repro_runner=repro_runner, repro_evidence=repro_evidence,
            ci_text=ci_text, ci_state=ci_state,
            ci_classification=ci_classification, hunk_reviews=hunk_reviews,
            review_decision=review_decision, review_feedback=review_feedback,
            interrupt_after_review=interrupt_after_review,
            implementation_runner=implementation_runner, timeout=timeout,
            **kwargs)

    def run_mocked_online_workflow(self, issue_ref: str, *,
                                   gh_reader: Callable | None = None,
                                   issue_reader: Callable | None = None,
                                   gh_runner: Callable | None = None,
                                   runner: Callable | None = None,
                                   check_cmd: Any = None,
                                   check_runner: Callable | None = None,
                                   patch: Any = None, patch_path: Any = None,
                                   diff: Any = None, apply_patch: bool = True,
                                   ci_text: Any = None,
                                   ci_classification: str | None = None,
                                   hunk_reviews: Any = None,
                                   review_decision: str = "approved",
                                   review_feedback: Any = None,
                                   interrupt_after_review: bool = False,
                                   base: str | None = None,
                                   title: str = "",
                                   authority: bool = False,
                                   remote_runner: Callable | None = None,
                                   task_id: str | None = None,
                                   timeout: int = _TIMEOUT,
                                   **kwargs: Any) -> dict[str, Any]:
        ref = str(issue_ref or "").strip()
        if not ref or ref.startswith("-"):
            raise IssueWorkflowError(f"invalid issue reference {issue_ref!r}")
        reader = gh_reader or issue_reader or gh_runner
        issue_data: dict[str, Any] = {}
        if callable(reader):
            issue_data = _normalise_result(_invoke_callable(reader, [
                lambda: reader(self.root, ref),
                lambda: reader(ref),
                lambda: reader(root=self.root, ref=ref),
            ]))
            # Some mocked runners wrap the issue payload.
            if isinstance(issue_data.get("issue"), dict):
                issue_data = dict(issue_data["issue"])
        else:
            issue_data = _default_gh_issue_reader(self.root, ref)
        title_text = str(title or issue_data.get("title") or "")
        body_text = str(issue_data.get("body") or "")
        record = self.create_task(
            ref, title=title_text, brief_text=body_text,
            issue=issue_data, offline=False, base=base, task_id=task_id)
        # Draft PR stays local in mocked mode; no remote call is issued here.
        return self._run_workflow_body(
            record, patch=patch, patch_path=patch_path, diff=diff,
            apply_patch=apply_patch, check_cmd=check_cmd,
            check_runner=check_runner, runner=runner,
            ci_text=ci_text, ci_classification=ci_classification,
            hunk_reviews=hunk_reviews, review_decision=review_decision,
            review_feedback=review_feedback,
            interrupt_after_review=interrupt_after_review,
            implementation_runner=runner, timeout=timeout,
            gh_runner=gh_runner if ci_text is None else None,
            **kwargs)

    def _run_workflow_body(self, record: dict[str, Any], *, patch: Any = None,
                           patch_path: Any = None, diff: Any = None,
                           apply_patch: bool = True,
                           check_cmd: Any = None,
                           check_runner: Callable | None = None,
                           runner: Callable | None = None,
                           repro_cmd: Any = None,
                           repro_runner: Callable | None = None,
                           repro_evidence: Any = None,
                           ci_text: Any = None, ci_state: Any = None,
                           ci_classification: str | None = None,
                           hunk_reviews: Any = None,
                           review_decision: str = "approved",
                           review_feedback: Any = None,
                           interrupt_after_review: bool = False,
                           implementation_runner: Callable | None = None,
                           timeout: int = _TIMEOUT,
                           gh_runner: Callable | None = None,
                           **kwargs: Any) -> dict[str, Any]:
        tid = record["task_id"]
        # reproduction
        if repro_evidence is not None or repro_cmd is not None or callable(repro_runner):
            record = self.record_repro(
                tid, repro_evidence, command=repro_cmd, runner=repro_runner,
                timeout=timeout)
        else:
            summary = _first_title(str(record.get("brief") or ""),
                                   fallback=str(record.get("title") or ""))
            record = self.record_repro(
                tid, {"summary": summary, "source": record.get("issue_ref"),
                      "offline": bool(record.get("offline")),
                      "lookup": "local brief"},
                summary=summary)
        # implementation
        if implementation_runner is None and runner is not None and patch is None \
                and patch_path is None and diff is None:
            implementation_runner = runner
        implicit_check_runner = None
        if check_runner is None and runner is not None \
                and implementation_runner is not runner:
            implicit_check_runner = runner
        record = self.implement(
            tid, patch=patch, patch_path=patch_path, diff=diff,
            runner=implementation_runner, apply=bool(apply_patch),
            task_text=str(record.get("brief") or record.get("title") or ""),
            timeout=timeout)
        if record.get("status") == "failed":
            return {**record, "ok": False}
        # hunk review
        hunks = record.get("hunks") or []
        if hunk_reviews is not None:
            entries = hunk_reviews
            if isinstance(entries, dict):
                entries = [{"path": k, "hunk": "", "decision": v}
                           for k, v in entries.items()]
            elif isinstance(entries, str):
                entries = [{"path": "", "hunk": "", "decision": entries}]
            for item in entries:
                if isinstance(item, dict):
                    record = self.review_hunk(
                        tid, path=item.get("path", item.get("file", "")),
                        hunk=item.get("hunk"),
                        decision=item.get("decision", item.get("status",
                                                               review_decision)),
                        sha=item.get("sha"), note=str(item.get("note") or ""),
                        interrupt_after_review=False)
                else:
                    record = self.review_hunk(tid, path="", hunk="",
                                              decision=item)
        elif hunks:
            for h in hunks:
                record = self.review_hunk(
                    tid, path=h.get("path", ""), hunk=h.get("hunk"),
                    sha=h.get("hunk_sha") or record.get("head_sha"),
                    decision=review_decision)
        else:
            record = self.update_stage(tid, "hunk_review",
                                       status="hunk_review")
        if interrupt_after_review:
            record = self.update_stage(tid, interrupt_after_review=True)
            out = dict(record)
            out.update({"ok": True, "next_action": _recommend_next_action(record),
                        "recommended_action": _recommend_next_action(record)})
            return out
        # local draft PR
        record = self.draft_pr(tid)
        # CI triage
        if ci_classification is not None:
            record = self.triage_ci(tid, ci_text, classification=ci_classification)
        elif ci_state is not None and str(ci_state) in CI_STATES:
            record = self.triage_ci(tid, ci_text or ci_state,
                                    classification=str(ci_state))
        elif ci_text is not None:
            record = self.triage_ci(tid, ci_text,
                                    gh_runner=gh_runner)
        elif (check_runner is not None or implicit_check_runner is not None
              or check_cmd is not None):
            record = self.triage_ci(
                tid, None, runner=check_runner or implicit_check_runner,
                command=check_cmd, timeout=timeout)
        else:
            # No CI/local-check evidence supplied: stay in the conservative
            # capacity/waiting state, never triggering a code repair.
            record = self.triage_ci(tid, "", classification="queued_capacity_delay")
        if review_feedback is not None:
            record = self.submit_review_feedback(tid, review_feedback)
        out = dict(record)
        out.update({"ok": record.get("status") != "failed",
                    "next_action": _recommend_next_action(record),
                    "recommended_action": _recommend_next_action(record)})
        return out


def _looks_like_existing_file(value: Any) -> bool:
    try:
        return Path(str(value)).expanduser().is_file()
    except (OSError, ValueError):
        return False


def _recommend_next_action(record: dict[str, Any]) -> str:
    status = str(record.get("status") or "")
    stage = str(record.get("interrupted_after") or record.get("stage") or "")
    if status == "verified":
        return "done" if record.get("review_feedback") else "review_feedback"
    if status in ("denied", "failed"):
        return "inspect_error" if status == "failed" else "done"
    if stage == "issue_intake":
        return "reproduce"
    if stage == "reproduction":
        return "implement"
    if stage == "implementation":
        return "review_hunk"
    if stage == "hunk_review":
        reviews = [r for r in (record.get("hunk_reviews") or [])
                   if isinstance(r, dict)]
        if any(str(r.get("decision")) == "rejected" for r in reviews):
            return "implement"
        if reviews and all(str(r.get("decision")) == "approved" for r in reviews):
            return "draft_pr"
        return "review_hunk"
    if stage == "draft_pr":
        return "triage_ci"
    if stage == "ci_triage":
        cls = str(record.get("ci_classification") or "")
        if cls == "queued_capacity_delay":
            return "triage_ci"
        if cls == "code_failure":
            return "implement"
        if cls == "passed":
            return "review_feedback" if not record.get("review_feedback") else "done"
        return "triage_ci"
    if stage == "review_feedback":
        return "done"
    return "triage_ci"


def _summary_from_record(record: dict[str, Any]) -> dict[str, Any]:
    task_id = str(record.get("task_id") or record.get("id") or "")
    approvals = record.get("approvals") or {}
    if not isinstance(approvals, dict):
        approvals = {}
    current_rev = int(record.get("revision", 0) or 0)
    current_sha = str(record.get("head_sha", "") or "")
    approved_rev = approvals.get("approved_revision")
    approved_sha = approvals.get("approved_sha")
    approved = (
        approved_rev is not None and approved_sha is not None
        and str(approved_rev) == str(current_rev)
        and str(approved_sha) == current_sha
    )
    ci = record.get("ci_status")
    if not isinstance(ci, dict):
        ci = {}
    cls = str(record.get("ci_classification") or record.get("ci_state")
              or ci.get("classification") or ci.get("state") or "")
    interventions = record.get("human_interventions") or []
    if not isinstance(interventions, list):
        interventions = []
    stage = str(record.get("stage") or record.get("status") or "")
    out = {
        "id": task_id,
        "task_id": task_id,
        "revision": current_rev,
        "rev": current_rev,
        "issue_ref": str(record.get("issue_ref") or ""),
        "title": str(record.get("title") or ""),
        "status": str(record.get("status") or ""),
        "stage": stage,
        "base_sha": str(record.get("base_sha") or ""),
        "head_sha": current_sha,
        "head": current_sha,
        "sha": current_sha,
        "stages": list(record.get("stages") or []),
        "timeline": list(record.get("timeline") or []),
        "hunk_reviews": list(record.get("hunk_reviews") or []),
        "hunk_review_count": len(record.get("hunk_reviews") or []),
        "approvals": dict(approvals),
        "approval_state": {
            "approved": approved,
            "approved_revision": approved_rev,
            "approved_sha": approved_sha,
            "authority": bool(approvals.get("authority")),
        },
        "approved": approved,
        "authority": record.get("authority") or {},
        "pr_draft": record.get("pr_draft") or {},
        "ci_status": ci,
        "ci_classification": cls,
        "ci_state": cls,
        "ci": {"state": cls, "classification": cls, "kind": cls},
        "repair_attempts": int(record.get("repair_attempts", 0) or 0),
        "human_interventions": list(interventions),
        "human_intervention_count": int(
            record.get("human_intervention_count", len(interventions)) or len(interventions)),
        "human_interventions_count": int(
            record.get("human_intervention_count", len(interventions)) or len(interventions)),
        "elapsed_to_verified_sec": record.get("elapsed_to_verified_sec"),
        "verified": bool(record.get("elapsed_to_verified_sec") is not None
                         or str(record.get("status")) == "verified"),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
        "next_action": _recommend_next_action(record),
    }
    return out


# ---------------------------------------------------------------------------
# default online helpers (only called by explicit online/mocked paths)
# ---------------------------------------------------------------------------

def _default_gh_issue_reader(root: Path, ref: str) -> dict[str, Any]:
    env = dict(os.environ)
    env.update({"GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"})
    try:
        proc = subprocess.run(
            ["gh", "issue", "view", str(ref), "--json",
             "number,title,body,url,labels"],
            cwd=str(root), shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=_TIMEOUT, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise IssueWorkflowError(f"`gh issue view` failed: {exc}") from exc
    if proc.returncode != 0:
        err = ((proc.stderr or "") + (proc.stdout or "")).strip()
        raise IssueWorkflowError(err or f"`gh issue view {ref}` failed")
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        raise IssueWorkflowError(f"`gh` returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise IssueWorkflowError(f"`gh issue view {ref}` returned no issue")
    return data


def _default_remote_mutation(root: Path, action: str, record: dict[str, Any],
                             params: dict[str, Any]) -> dict[str, Any]:
    env = dict(os.environ)
    env.update({"GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"})
    pr = record.get("pr_draft") or {}
    if action in ("push", "push_remote", "push_branch"):
        branch = str(params.get("branch") or pr.get("branch")
                     or (record.get("pr_draft") or {}).get("base") or "HEAD")
        argv = ["git", "push", "origin", branch]
        stdin_text = None
    elif action in ("comment", "comment_remote", "comment_pr"):
        pr_ref = str(params.get("pr") or pr.get("number")
                     or record.get("issue_ref") or "")
        if not pr_ref:
            return {"ok": False, "error": "no PR reference for comment"}
        argv = ["gh", "pr", "comment", pr_ref, "--body-file", "-"]
        stdin_text = str(params.get("body") or "")
    else:
        argv = ["gh", "pr", "create", "--draft",
                "--title", str(params.get("title") or pr.get("title")
                               or "Pedacito issue change"),
                "--body", str(params.get("body") or pr.get("body") or "")]
        stdin_text = None
    try:
        proc = subprocess.run(
            argv, cwd=str(root), shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=_TIMEOUT,
            input=stdin_text, env=env,
            stdin=None if stdin_text is not None else subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"remote command failed to start: {exc}"}
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return {"ok": proc.returncode == 0, "output": out,
            "url": out.splitlines()[0] if action not in ("push", "push_remote",
                                                         "push_branch",
                                                         "comment",
                                                         "comment_remote",
                                                         "comment_pr")
            and proc.returncode == 0 and out else "",
            "error": "" if proc.returncode == 0 else out}


# ---------------------------------------------------------------------------
# module-level API
# ---------------------------------------------------------------------------

def create_task(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Create and persist a new issue-workflow task record.

    Accepts ``create_task(root, issue_ref, ...)``,
    ``create_task(root, issue_ref=...)`` or ``create_task(issue_ref, root=...)``.
    """
    kws = dict(kwargs)
    root = kws.pop("root", None)
    rest = list(args)
    issue_ref = kws.pop("issue_ref", None)
    if issue_ref is not None:
        kws.setdefault("_issue_ref_kw", issue_ref)
    if rest and (isinstance(rest[0], IssueWorkflow)
                 or _looks_like_root(rest[0])):
        wf_arg = rest.pop(0)
        if isinstance(wf_arg, IssueWorkflow):
            if root is None:
                root = wf_arg.root
        elif root is None:
            root = wf_arg
    # A second positional after root is issue_ref; a sole positional with
    # root kw is also issue_ref.
    ref = kws.pop("_issue_ref_kw", None)
    if rest and ref is None:
        ref = rest.pop(0)
    if ref is None:
        ref = kws.pop("ref", "")
    # Tolerate positional start(issue_ref, offline, brief) after root.
    if rest:
        if isinstance(rest[0], bool) and "offline" not in kws:
            kws["offline"] = rest.pop(0)
        if rest and "brief" not in kws and "brief_text" not in kws:
            kws["brief"] = rest.pop(0)
    return IssueWorkflow(root or Path.cwd()).create_task(str(ref or ""), **kws)


def start(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Start/intake a task (TUI/GUI alias for :func:`create_task`)."""
    return create_task(*args, **kwargs)


def load_task(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    if not task_id and rest:
        task_id = rest[0]
    return IssueWorkflow(root).load_task(_require_id(task_id))


def list_tasks(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    kws = dict(kwargs)
    root = kws.pop("root", None)
    rest = list(args)
    if rest:
        if isinstance(rest[0], IssueWorkflow):
            root = rest.pop(0).root
        elif root is None and _looks_like_root(rest[0]):
            root = rest.pop(0)
    if root is None:
        # tolerate list_tasks() in a project cwd
        root = Path.cwd()
    return IssueWorkflow(root).list_tasks()


def save_task(*args: Any, **kwargs: Any) -> dict[str, Any]:
    kws = dict(kwargs)
    root = kws.pop("root", None)
    record = kws.pop("record", None)
    rest = list(args)
    if rest and isinstance(rest[0], IssueWorkflow):
        wf = rest.pop(0)
        if root is None:
            root = wf.root
    if root is None and rest and not isinstance(rest[0], dict) \
            and _looks_like_root(rest[0]):
        root = rest.pop(0)
    if record is None and rest and isinstance(rest[0], dict):
        record = rest.pop(0)
    if record is None:
        raise IssueWorkflowError("save_task requires a record dict")
    return IssueWorkflow(root or Path.cwd()).save_task(record)


def update_stage(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    stage = kwargs.pop("stage", None)
    if stage is None and rest:
        stage = rest.pop(0)
    wf = IssueWorkflow(root)
    if not task_id and rest:
        task_id = rest.pop(0)
    return wf.update_stage(_require_id(task_id), stage, **kwargs)


def record_repro(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    evidence = kwargs.pop("evidence", None)
    if evidence is None and rest:
        evidence = rest.pop(0)
    return IssueWorkflow(root).record_repro(_require_id(task_id), evidence,
                                            **kwargs)


def record_implementation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    return IssueWorkflow(root).implement(_require_id(task_id), **kwargs)


def implement(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return record_implementation(*args, **kwargs)


def record_hunk_review(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return review_hunk(*args, **kwargs)


def review_hunk(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    path = kwargs.pop("path", kwargs.pop("file", None))
    decision = kwargs.pop("decision", kwargs.pop("status", None))
    if path is None and rest:
        path = rest.pop(0)
    if decision is None and rest:
        decision = rest.pop(0)
    elif not path and decision is not None and rest:
        path = rest.pop(0)
    return IssueWorkflow(root).review_hunk(
        _require_id(task_id), path, decision, **kwargs)


def approve_task(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return approve(*args, **kwargs)


def approve(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Approve ``(task_id, revision, head_sha)``; stale approvals fail closed."""
    root, task_id, rest = _split_root_id(args, kwargs)
    revision = kwargs.pop("revision", kwargs.pop("rev", None))
    head_sha = kwargs.pop("head_sha", kwargs.pop("head", kwargs.pop("sha", None)))
    if revision is None and rest:
        revision = rest.pop(0)
    if head_sha is None and rest:
        head_sha = rest.pop(0)
    authority = bool(kwargs.pop("authority", kwargs.pop("authorize", False)))
    note = str(kwargs.pop("note", "") or "")
    return IssueWorkflow(root).approve(
        _require_id(task_id), revision, head_sha, authority=authority,
        note=note)


def triage_ci(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    ci_text = kwargs.pop("ci_text", kwargs.pop("ci", kwargs.pop("text", None)))
    if ci_text is None and rest:
        ci_text = rest.pop(0)
    return IssueWorkflow(root).triage_ci(_require_id(task_id), ci_text, **kwargs)


def draft_pr(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    return IssueWorkflow(root).draft_pr(_require_id(task_id), **kwargs)


def submit_review_feedback(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    feedback = kwargs.pop("feedback", kwargs.pop("body", None))
    if feedback is None and rest:
        feedback = rest.pop(0)
    return IssueWorkflow(root).submit_review_feedback(
        _require_id(task_id), feedback, **kwargs)


def resume_task(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    if not task_id and rest:
        task_id = rest.pop(0)
    return IssueWorkflow(root).resume_task(task_id or None, **kwargs)


def task_summary(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Summary for a task: accepts ``(root, id)``, ``(record,)`` or ``(id,)``."""
    if args and isinstance(args[0], dict):
        return _summary_from_record(dict(args[0]))
    kws = dict(kwargs)
    if "record" in kws and isinstance(kws["record"], dict):
        return _summary_from_record(dict(kws.pop("record")))
    task_id = kws.pop("task_id", kws.pop("id", None))
    root = kws.pop("root", None)
    rest = list(args)
    if rest and isinstance(rest[0], IssueWorkflow):
        wf = rest.pop(0)
        root = root if root is not None else wf.root
    if root is None and rest and _looks_like_root(rest[0]) \
            and task_id is None:
        root = rest.pop(0)
    if task_id is None and rest:
        task_id = rest.pop(0)
    if root is None:
        root = Path.cwd()
    return IssueWorkflow(root).task_summary(task_id)


def deny_task(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    return IssueWorkflow(root).deny_task(_require_id(task_id),
                                         note=str(kwargs.get("note") or ""))


def interrupt_task(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    return IssueWorkflow(root).interrupt_task(
        _require_id(task_id), note=str(kwargs.get("note") or ""))


def authorize(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    scope = str(kwargs.pop("scope", kwargs.pop("action", "remote")) or "remote")
    authority = bool(kwargs.pop("authority", kwargs.pop("authorize", True)))
    note = str(kwargs.pop("note", "") or "")
    return IssueWorkflow(root).authorize(_require_id(task_id), scope=scope,
                                         authority=authority, note=note)


def push_remote(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    return IssueWorkflow(root).push_remote(_require_id(task_id), **kwargs)


def create_remote_pr(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    return IssueWorkflow(root).create_remote_pr(_require_id(task_id), **kwargs)


def create_pr(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return create_remote_pr(*args, **kwargs)


def open_pr(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return create_remote_pr(*args, **kwargs)


def push_branch(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return push_remote(*args, **kwargs)


def comment_remote(*args: Any, **kwargs: Any) -> dict[str, Any]:
    root, task_id, rest = _split_root_id(args, kwargs)
    return IssueWorkflow(root).comment_remote(_require_id(task_id), **kwargs)


def comment_pr(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return comment_remote(*args, **kwargs)


def remote_push(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return push_remote(*args, **kwargs)


def remote_comment(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return comment_remote(*args, **kwargs)


def run_offline_workflow(*args: Any, **kwargs: Any) -> dict[str, Any]:
    kws = dict(kwargs)
    root = kws.pop("root", None)
    rest = list(args)
    if rest and (isinstance(rest[0], IssueWorkflow)
                 or _looks_like_root(rest[0])):
        wf_arg = rest.pop(0)
        if isinstance(wf_arg, IssueWorkflow):
            root = root if root is not None else wf_arg.root
        elif root is None:
            root = wf_arg
    issue_ref = kws.pop("issue_ref", None)
    if issue_ref is None and rest:
        issue_ref = rest.pop(0)
    return IssueWorkflow(root or Path.cwd()).run_offline_workflow(
        issue_ref, **kws)


def run_mocked_online_workflow(*args: Any, **kwargs: Any) -> dict[str, Any]:
    kws = dict(kwargs)
    root = kws.pop("root", None)
    rest = list(args)
    if rest and (isinstance(rest[0], IssueWorkflow)
                 or _looks_like_root(rest[0])):
        wf_arg = rest.pop(0)
        if isinstance(wf_arg, IssueWorkflow):
            root = root if root is not None else wf_arg.root
        elif root is None:
            root = wf_arg
    issue_ref = kws.pop("issue_ref", None)
    if issue_ref is None and rest:
        issue_ref = rest.pop(0)
    return IssueWorkflow(root or Path.cwd()).run_mocked_online_workflow(
        str(issue_ref or ""), **kws)


# ---------------------------------------------------------------------------
# shared action dispatch (CLI + GUI)
# ---------------------------------------------------------------------------

def run_action(root: Any, task_id: str, action: str, **payload: Any) -> dict[str, Any]:
    """Dispatch one stage action and return ``{"ok", "task", ...}``."""
    action_name = str(action or "").strip().lower()
    wf = IssueWorkflow(root)
    try:
        if action_name in ("reproduce", "repro", "record_repro"):
            rec = wf.record_repro(
                task_id, payload.get("evidence"),
                command=payload.get("command") or payload.get("cmd"),
                runner=payload.get("runner"),
                summary=str(payload.get("summary") or payload.get("note") or ""),
                output=payload.get("output"), ok=payload.get("ok"))
            return {"ok": True, "task": rec}
        if action_name in ("implement", "apply", "record_patch"):
            rec = wf.implement(
                task_id, patch=payload.get("patch"),
                patch_path=payload.get("patch_path") or payload.get("patch_file"),
                diff=payload.get("diff"),
                apply=bool(payload.get("apply",
                                     payload.get("apply_patch", True))),
                task_text=str(payload.get("note") or ""))
            return {"ok": rec.get("status") != "failed", "task": rec,
                    "error": str(rec.get("error") or "")}
        if action_name in ("review_hunk", "record_hunk_review", "review"):
            rec = wf.review_hunk(
                task_id, path=payload.get("path", payload.get("file", "")),
                hunk=payload.get("hunk"),
                decision=payload.get("decision", payload.get("status",
                                                             "approved")),
                sha=payload.get("sha"), note=str(payload.get("note") or ""),
                interrupt_after_review=bool(
                    payload.get("interrupt_after_review", False)))
            return {"ok": True, "task": rec}
        if action_name in ("draft_pr", "draft_pr_local"):
            rec = wf.draft_pr(
                task_id, title=payload.get("title"), body=payload.get("body"),
                base=payload.get("base"), draft=bool(payload.get("draft", True)))
            return {"ok": True, "task": rec}
        if action_name in ("triage_ci", "ci", "classify_ci"):
            ci_text = payload.get("ci_text")
            if ci_text is None:
                ci_text = payload.get("text", payload.get("log"))
            classification = payload.get("classification",
                                         payload.get("ci_state"))
            if ci_text is None and payload.get("command"):
                rec = wf.triage_ci(task_id, None,
                                   classification=classification,
                                   command=payload.get("command"),
                                   runner=payload.get("runner"))
            else:
                rec = wf.triage_ci(
                    task_id, ci_text,
                    classification=classification,
                    status=payload.get("status"),
                    gh_runner=payload.get("gh_runner"),
                    runner=payload.get("runner"),
                    command=payload.get("command"),
                    note=str(payload.get("note") or ""))
            return {"ok": True, "task": rec,
                    "classification": rec.get("ci_classification"),
                    "ci_state": rec.get("ci_state")}
        if action_name in ("review_feedback", "submit_review_feedback",
                           "feedback"):
            feedback = payload.get("feedback", payload.get("body"))
            if feedback is None and payload.get("note"):
                feedback = payload.get("note")
            rec = wf.submit_review_feedback(
                task_id, feedback,
                author=str(payload.get("author") or ""),
                path=str(payload.get("path") or ""),
                line=payload.get("line"),
                note=str(payload.get("note") or ""))
            return {"ok": True, "task": rec}
        if action_name in ("interrupt", "interrupt_task"):
            rec = wf.interrupt_task(task_id, note=str(payload.get("note") or ""))
            return {"ok": True, "task": rec}
        if action_name in ("interrupt_after_review",):
            rec = wf.update_stage(task_id, interrupt_after_review=True,
                                  detail=str(payload.get("note") or ""))
            return {"ok": True, "task": rec}
        if action_name in ("resume", "resume_task"):
            res = wf.resume_task(task_id)
            return {"ok": True, "task": res.get("task", res),
                    "next_action": res.get("next_action"),
                    "recommended_action": res.get("recommended_action"),
                    "detail": res.get("detail", "")}
        if action_name in ("deny", "deny_task"):
            rec = wf.deny_task(task_id, note=str(payload.get("note") or ""))
            return {"ok": True, "task": rec}
        if action_name in ("authorize", "authorise"):
            scope = str(payload.get("scope") or payload.get("mutation")
                        or "remote")
            authority = bool(payload.get("authority",
                                          payload.get("authorize", True)))
            if not authority:
                return {"ok": False, "task": wf.load_task(task_id),
                        "error": "explicit authority=True is required",
                        "requires_authority": True}
            rec = wf.authorize(task_id, scope=scope, authority=True,
                               note=str(payload.get("note") or ""))
            return {"ok": True, "task": rec}
        if action_name in ("push", "push_remote", "push_branch"):
            return wf.push_remote(
                task_id, authority=bool(payload.get("authority",
                                                    payload.get("authorize", False))),
                remote_runner=payload.get("remote_runner"),
                branch=payload.get("branch"),
                note=str(payload.get("note") or ""))
        if action_name in ("create_pr", "open_pr", "remote_pr", "pr"):
            return wf.create_remote_pr(
                task_id, authority=bool(payload.get("authority",
                                                    payload.get("authorize", False))),
                remote_runner=payload.get("remote_runner"),
                note=str(payload.get("note") or ""))
        if action_name in ("comment", "comment_remote", "comment_pr"):
            return wf.comment_remote(
                task_id, body=str(payload.get("body") or ""),
                authority=bool(payload.get("authority",
                                           payload.get("authorize", False))),
                remote_runner=payload.get("remote_runner"),
                note=str(payload.get("note") or ""))
        if action_name in ("approve", "approve_task"):
            return approve(root, task_id, payload.get("revision"),
                           payload.get("head_sha"),
                           authority=bool(payload.get("authority",
                                                      payload.get("authorize", False))),
                           note=str(payload.get("note") or ""))
        return {"ok": False, "task": wf.load_task(task_id),
                "error": f"unknown issue workflow action {action!r}",
                "detail": f"unknown issue workflow action {action!r}"}
    except IssueWorkflowError as exc:
        try:
            task = wf.load_task(task_id)
        except Exception:
            task = None
        return {"ok": False, "task": task, "error": str(exc),
                "detail": str(exc)}


def cli_adapter(args: Any) -> int:
    """Lazy adapter so ``pedacito issue`` can call the workflow cleanly."""
    from .cli.cmd_issue import _cmd_issue
    return _cmd_issue(args)
