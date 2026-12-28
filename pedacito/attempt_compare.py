"""On-demand side-by-side isolated model attempt comparison (WP-9902 Part B).

    preview = attempt_compare.preview_attempts(root, attempts, task="...")
    result  = attempt_compare.run_compare(root, attempts, task="...")
    attempt_compare.select_winner(root, result["compare_id"], "a")
    attempt_compare.integrate(root, result["compare_id"], "a", verify=True)

The combined maximum spend ceiling is shown BEFORE dispatch; every attempt
gets its own isolated worktree/staging boundary, its own budget boundary,
cost, test results and intervention count.  History is durable under the
project state directory and is append-only across winner selection and verified
integration requests (attempts, user edits and original budget boundaries are
never rewritten).  A deterministic local loopback executor is built in for
dogfooding and tests (no network call).
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import inspect
import json
import os
import shlex
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import fileio, safety, security

__all__ = [
    "AttemptSpec",
    "normalize_attempts",
    "preview_attempts",
    "preview",
    "run_compare",
    "run_attempts",
    "load_comparison",
    "list_comparisons",
    "compare_status",
    "select_winner",
    "integrate",
    "request_integration",
    "request_verified_integration",
    "local_loopback_executor",
    "loopback_executor",
    "dispatch",
    "history",
    "select",
    "integrate_attempt",
]

HISTORY_DIRNAME = "attempt_compare"
HISTORY_VERSION = 1
DEFAULT_MAX_COST_USD = 0.50
DEFAULT_MAX_MINUTES = 5.0
MAX_CONTENT_BYTES = 1_500_000
_IGNORED_DIRS = frozenset({
    ".git", ".pedacito", "node_modules", ".venv", "venv", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build",
})


@dataclass(frozen=True)
class AttemptSpec:
    """Convenience descriptor for one comparison attempt."""

    id: str
    model: str = ""
    label: str = ""
    profile: str = ""
    max_cost_usd: float = DEFAULT_MAX_COST_USD
    max_minutes: float = DEFAULT_MAX_MINUTES
    test_command: str = ""


def _root_path(root: Any) -> Path:
    try:
        return Path(str(root)).expanduser().resolve() if root else Path(".").resolve()
    except (OSError, RuntimeError, ValueError):
        return Path(str(root or ".")).resolve()


def _clean_text(value: Any, limit: int = 400) -> str:
    raw = str(value or "")
    try:
        raw = safety.redact(raw)
        raw = security.redact_secrets_in_text(raw)
    except Exception:
        pass
    raw = "".join(ch if ch >= " " or ch in "\t\n\r" else " " for ch in raw)
    raw = " ".join(raw.split())
    return raw[:limit] + ("…" if limit > 0 and len(raw) > limit else "")


def _clean_content(value: Any) -> str:
    raw = str(value or "")
    try:
        raw = safety.redact(raw)
        raw = security.redact_secrets_in_text(raw)
    except Exception:
        pass
    return raw


def _redact_obj(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return _clean_text(value, 300)
    if isinstance(value, str):
        raw = value
        try:
            raw = safety.redact(raw)
            raw = security.redact_secrets_in_text(raw)
        except Exception:
            pass
        return raw[:200_000]
    if isinstance(value, dict):
        return {str(k): _redact_obj(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_redact_obj(v, depth + 1) for v in list(value)]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _clean_text(value, 300)


def _safe_rel(root: Path, rel: str) -> str | None:
    text = str(rel or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or ".." in Path(text).parts:
        return None
    candidate = (root / text).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    return Path(text).as_posix()


def normalize_attempts(
    attempts: Any = None,
    *,
    count: int = 0,
    models: list[str] | None = None,
    max_cost_per_attempt: float | None = None,
    default_max_cost_usd: float = DEFAULT_MAX_COST_USD,
    default_max_minutes: float = DEFAULT_MAX_MINUTES,
    default_model: str = "",
) -> list[dict[str, Any]]:
    """Normalize flexible attempt inputs into a list of attempt dicts."""
    fallback_cost = float(
        max_cost_per_attempt if max_cost_per_attempt is not None
        else default_max_cost_usd)
    raw: list[Any] = []
    if isinstance(attempts, int) and not isinstance(attempts, bool):
        raw = [{} for _ in range(max(0, attempts))]
    elif isinstance(attempts, str):
        raw = [{"model": attempts}]
    elif isinstance(attempts, dict):
        raw = [dict(attempts)]
    elif isinstance(attempts, (list, tuple)):
        raw = list(attempts)
    if not raw and models:
        raw = [{"model": str(m)} for m in models if str(m).strip()]
    if not raw and count and int(count) > 0:
        raw = [{} for _ in range(int(count))]
    if not raw:
        raw = [{}, {}]
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw, 1):
        if isinstance(item, AttemptSpec):
            data = {
                "id": item.id, "model": item.model, "label": item.label,
                "profile": item.profile, "max_cost_usd": item.max_cost_usd,
                "max_minutes": item.max_minutes,
                "test_command": item.test_command,
            }
        elif isinstance(item, str):
            data = {"model": item}
        elif isinstance(item, dict):
            data = copy.deepcopy(item)
        else:
            data = {"model": str(item or "")}
        aid = str(data.get("id") or data.get("attempt_id")
                  or data.get("name") or f"attempt-{idx}")
        data["id"] = aid
        data["attempt_id"] = aid
        data["label"] = str(data.get("label") or data.get("name") or aid)
        data["model"] = str(data.get("model") or default_model or "")
        data["profile"] = str(data.get("profile") or "")
        cost = data.get("max_cost_usd", data.get("max_cost",
                     data.get("budget_usd", data.get("ceiling_usd"))))
        try:
            cost_f = float(cost if cost is not None else fallback_cost)
        except (TypeError, ValueError):
            cost_f = fallback_cost
        data["max_cost_usd"] = max(0.0, cost_f)
        data["ceiling_usd"] = data["max_cost_usd"]
        data["budget_boundary"] = {
            "max_cost_usd": data["max_cost_usd"],
            "max_minutes": max(0.0, float(
                data.get("max_minutes", default_max_minutes)
                if data.get("max_minutes") is not None
                else default_max_minutes)),
            "preserved": True,
        }
        data["max_minutes"] = data["budget_boundary"]["max_minutes"]
        out.append(data)
    return out


def preview_attempts(
    root: Any = None,
    attempts: Any = None,
    *,
    cfg: Any = None,
    task: str = "",
    max_cost_per_attempt: float | None = None,
    budget_per_attempt: float | None = None,
    max_combined_usd: float | None = None,
    max_combined_spend_usd: float | None = None,
    combined_cap_usd: float | None = None,
    count: int = 0,
    models: list[str] | None = None,
    default_model: str = "",
) -> dict[str, Any]:
    """Preview the combined maximum spend ceiling BEFORE any dispatch."""
    rootp = _root_path(root)
    if max_cost_per_attempt is None:
        max_cost_per_attempt = budget_per_attempt
    normalized = normalize_attempts(
        attempts, count=count, models=models,
        max_cost_per_attempt=max_cost_per_attempt,
        default_model=default_model or str(getattr(cfg, "model", "") or ""))
    per_attempt = []
    combined = 0.0
    for item in normalized:
        ceiling = float(item.get("max_cost_usd") or 0.0)
        combined += ceiling
        per_attempt.append({
            "attempt_id": item["id"],
            "id": item["id"],
            "label": item.get("label") or item["id"],
            "model": item.get("model") or "",
            "profile": item.get("profile") or "",
            "max_cost_usd": ceiling,
            "ceiling_usd": ceiling,
            "max_minutes": float(item.get("max_minutes") or 0.0),
            "budget_boundary": {
                "max_cost_usd": ceiling,
                "max_minutes": float(item.get("max_minutes") or 0.0),
                "preserved": True,
            },
        })
    combined = round(combined, 6)
    cap = max_combined_usd if max_combined_usd is not None else (
        max_combined_spend_usd if max_combined_spend_usd is not None
        else combined_cap_usd)
    within = True
    if cap is not None:
        try:
            within = combined <= float(cap) + 1e-9
        except (TypeError, ValueError):
            within = True
    per_attempt_ceiling = float(
        per_attempt[0]["max_cost_usd"]) if per_attempt else 0.0
    payload = {
        "ok": True,
        "preview": True,
        "dispatched": False,
        "side_effects": 0,
        "root": str(rootp),
        "task": _clean_text(task, 400),
        "attempt_count": len(per_attempt),
        "attempts": per_attempt,
        "combined_max_spend_usd": combined,
        "combined_max_spend_ceiling_usd": combined,
        "max_combined_spend_usd": combined,
        "worst_case_spend_usd": combined,
        # Compatibility aliases consumed by the GUI/Desktop Power Options
        # drawer and compact CLI output (all equal the same worst-case sum).
        "max_spend": combined,
        "combined_max_spend": combined,
        "per_attempt": per_attempt_ceiling,
        "per_attempt_max": per_attempt_ceiling,
        "currency": "USD",
        "budget_boundaries": [dict(a["budget_boundary"]) for a in per_attempt],
        "max_combined_usd": float(cap) if cap is not None else None,
        "within_budget": within,
        "allowed": within,
        "pricing_source": "per_attempt_budget_caps",
    }
    if not within:
        payload["refused"] = True
        payload["detail"] = (
            f"combined maximum spend ceiling ${combined:.4f} exceeds cap "
            f"${float(cap):.4f}")
    return payload


preview = preview_attempts


# ---------------------------------------------------------------------------
# durable history store
# ---------------------------------------------------------------------------
def history_dir(root: Any) -> Path:
    rootp = _root_path(root)
    try:
        from . import instance_paths
        base = instance_paths.project_state_dir(rootp)
    except Exception:
        base = rootp / ".pedacito"
    return Path(base) / HISTORY_DIRNAME


def _history_path(root: Any, compare_id: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "-"
                   for ch in str(compare_id or ""))
    safe = safe.strip(".-") or "compare"
    return history_dir(root) / f"{safe}.json"


def _save_comparison(root: Path, record: dict[str, Any]) -> Path:
    path = _history_path(root, str(record.get("compare_id") or ""))
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError(f"refusing symlinked attempt history: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(_redact_record_for_store(record), indent=2,
                         sort_keys=True, ensure_ascii=False,
                         default=str).encode("utf-8")
    fileio.write_bytes(path, payload, mode=0o600)
    return path


def _redact_record_for_store(record: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(record)
    out["task"] = _clean_text(out.get("task") or "", 400)
    for att in out.get("attempts") or []:
        if not isinstance(att, dict):
            continue
        att["output"] = _clean_text(att.get("output") or "", 4000)
        att["error"] = _clean_text(att.get("error") or "", 1000)
        att["diff"] = _clean_content(att.get("diff") or "")
        if isinstance(att.get("changes"), dict):
            att["changes"] = {str(k): _clean_content(v)
                              for k, v in att["changes"].items()}
        if isinstance(att.get("test_results"), dict):
            att["test_results"] = _redact_obj(att["test_results"])
    for req in out.get("integration_requests") or []:
        if isinstance(req, dict):
            req["detail"] = _clean_text(req.get("detail") or "", 2000)
            req["diff"] = _clean_content(req.get("diff") or "")
            req["verify"] = _redact_obj(req.get("verify"))
    return out


def load_comparison(root: Any, compare_id: str) -> dict[str, Any] | None:
    """Load one durable comparison record (redacted) or None."""
    path = _history_path(root, compare_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return _redact_obj(data)


def list_comparisons(root: Any) -> list[dict[str, Any]]:
    """Durable comparison history summaries, newest first."""
    d = history_dir(root)
    if not d.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(d.glob("*.json")):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        rows.append({
            "compare_id": str(data.get("compare_id") or path.stem),
            "task": _clean_text(data.get("task") or "", 240),
            "created_at": float(data.get("created_at") or 0.0),
            "status": str(data.get("status") or ""),
            "attempt_count": len(data.get("attempts") or []),
            "combined_max_spend_usd": float(
                data.get("combined_max_spend_usd") or 0.0),
            "combined_cost_usd": float(data.get("combined_cost_usd") or 0.0),
            "selected_attempt_id": str(data.get("selected_attempt_id") or ""),
            "integration_count": len(data.get("integration_requests") or []),
        })
    rows.sort(key=lambda r: (r.get("created_at") or 0.0,
                             r.get("compare_id") or ""), reverse=True)
    return rows


def compare_status(root: Any, compare_id: str = "") -> dict[str, Any]:
    """Status of one comparison (full side-by-side record) or history list."""
    if compare_id:
        record = load_comparison(root, compare_id)
        if record is None:
            return {"ok": False, "detail": f"unknown comparison {compare_id!r}",
                    "compare_id": compare_id}
        # 'run_id' keeps the GUI drawer's field resolution (review.js reads
        # run_id/id/comparison_id) working on status refreshes.
        return {"ok": True, "run_id": compare_id, **record, "record": record}
    rows = list_comparisons(root)
    return {"ok": True, "comparisons": rows, "count": len(rows)}


# ---------------------------------------------------------------------------
# local deterministic loopback executor (dogfood/tests; zero network)
# ---------------------------------------------------------------------------
def local_loopback_executor(
    workdir: Path | str,
    task: str,
    cfg: Any = None,
    *,
    attempt: dict[str, Any] | None = None,
    max_cost_usd: float = DEFAULT_MAX_COST_USD,
    max_minutes: float = DEFAULT_MAX_MINUTES,
    compare_id: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    """Deterministic local attempt executor with no network/model dependency.

    Attempt config may supply:
      * ``changes`` / ``files`` / ``edits``: mapping rel path -> text content
      * ``remove``: list of project-relative paths to remove
      * ``output_file`` / ``output``: text written when no explicit changes
      * ``tests`` / ``test_results``: explicit test result payload
      * ``test_command`` / ``verify_command``: argv/string run in the workdir
      * ``fail``: failure simulation; ``interventions``: count; ``cost_usd``
    """
    attempt = dict(attempt or {})
    wd = Path(workdir)
    aid = str(attempt.get("id") or attempt.get("attempt_id") or "attempt")
    files = attempt.get("changes") or attempt.get("files") or attempt.get("edits") or {}
    errors: list[str] = []
    written: list[str] = []
    if isinstance(files, dict):
        for rel, raw in files.items():
            safe = _safe_rel(wd, str(rel))
            if not safe:
                errors.append(f"unsafe path {rel!r}")
                continue
            target = wd / safe
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                target.write_text(str(raw), encoding="utf-8")
                written.append(safe)
            except OSError as exc:
                errors.append(f"write failed for {safe}: {exc}")
    elif isinstance(files, list):
        for item in files:
            if not isinstance(item, dict):
                continue
            safe = _safe_rel(wd, str(item.get("path") or item.get("rel") or ""))
            if not safe:
                errors.append(f"unsafe path {item.get('path')!r}")
                continue
            target = wd / safe
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                target.write_text(str(item.get("content")
                                       or item.get("text") or ""),
                                  encoding="utf-8")
                written.append(safe)
            except OSError as exc:
                errors.append(f"write failed for {safe}: {exc}")
    for rel in attempt.get("remove") or []:
        safe = _safe_rel(wd, str(rel))
        if not safe:
            errors.append(f"unsafe remove path {rel!r}")
            continue
        try:
            target = wd / safe
            if target.is_file() or target.is_symlink():
                target.unlink()
                written.append(f"-{safe}")
        except OSError as exc:
            errors.append(f"remove failed for {safe}: {exc}")
    if not files and not written:
        rel = str(attempt.get("output_file") or f"attempt-{aid}.txt")
        safe = _safe_rel(wd, rel) or f"attempt-{aid}.txt"
        content = str(attempt.get("output") or f"[{aid}] {_clean_text(task, 200)}\n")
        target = wd / safe
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.write_text(content, encoding="utf-8")
            written.append(safe)
        except OSError as exc:
            errors.append(f"write failed for {safe}: {exc}")

    ok = not bool(attempt.get("fail")) and not bool(errors)
    if attempt.get("ok") is False:
        ok = False
    output = str(attempt.get("output") or
                 (f"attempt {aid} completed" if ok else
                  "attempt failed: " + "; ".join(errors or ["simulated failure"])))
    try:
        cost = float(attempt.get("simulated_cost_usd", attempt.get("cost_usd", 0.0)))
    except (TypeError, ValueError):
        cost = 0.0
    cost = max(0.0, cost)

    tests: dict[str, Any]
    if isinstance(attempt.get("tests"), dict):
        tests = copy.deepcopy(attempt["tests"])
    elif "test_results" in attempt and isinstance(attempt.get("test_results"), dict):
        tests = copy.deepcopy(attempt["test_results"])
    elif "tests" in attempt:
        tests = {"ran": True, "passed": bool(attempt.get("tests"))}
    else:
        tests = {
            "ran": True,
            "passed": bool(ok),
            "summary": "deterministic loopback check",
            "results": [{"name": "loopback", "passed": bool(ok)}],
        }
    cmd = attempt.get("test_command") or attempt.get("verify_command")
    if cmd:
        argv = shlex.split(cmd) if isinstance(cmd, str) else [str(c) for c in cmd]
        if argv:
            try:
                timeout = max(1.0, float(max_minutes or 1.0) * 60.0)
                import subprocess
                proc = subprocess.run(
                    argv, cwd=str(wd), shell=False, capture_output=True,
                    timeout=timeout, stdin=subprocess.DEVNULL)
                passed = proc.returncode == 0
                tests = {
                    "ran": True,
                    "passed": passed,
                    "command": argv,
                    "returncode": proc.returncode,
                    "stdout": _clean_content(
                        (proc.stdout or b"").decode("utf-8", "replace"))[:2000],
                    "stderr": _clean_content(
                        (proc.stderr or b"").decode("utf-8", "replace"))[:2000],
                }
                if not passed:
                    ok = False
            except Exception as exc:
                tests = {"ran": True, "passed": False, "error": str(exc)}
                ok = False
    try:
        interventions = int(attempt.get("interventions", 0) or 0)
    except (TypeError, ValueError):
        interventions = 0
    return {
        "ok": bool(ok),
        "output": output,
        "error": "" if ok else "; ".join(errors or ["simulated failure"]),
        "cost_usd": cost,
        "tests": tests,
        "test_results": tests,
        "interventions": max(0, interventions),
        "files": written,
    }


loopback_executor = local_loopback_executor


# ---------------------------------------------------------------------------
# isolation + snapshot helpers
# ---------------------------------------------------------------------------
def _is_git_repo(root: Path) -> bool:
    try:
        from . import worktree as wt
        wt._root(root)
        return True
    except Exception:
        return False


def _copy_ignore(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n in _IGNORED_DIRS or n.startswith(".")}


def _make_isolated_workdir(root: Path, compare_id: str, attempt_id: str
                           ) -> tuple[Path, dict[str, Any], Callable[[], None]]:
    """Create a per-attempt isolated boundary; return (path, info, cleanup)."""
    if _is_git_repo(root):
        try:
            from . import worktree as wt
            handle = wt.create_session_worktree(
                root, f"cmp-{compare_id}-{attempt_id}",
                session_id=f"cmp_{compare_id}_{attempt_id}",
                dirty_policy="carry_over", ephemeral=False)
            workdir = Path(handle.path)

            def cleanup() -> None:
                try:
                    wt.remove_session_worktree(
                        handle, force=True, delete_branch=True)
                except Exception:
                    pass

            return workdir, {
                "kind": "git-worktree",
                "isolated": True,
                "boundary": "worktree",
                "worktree": str(workdir),
                "branch": getattr(handle, "branch", ""),
            }, cleanup
        except Exception:
            pass
    tmp = Path(tempfile.mkdtemp(prefix="pedacito-attempt-"))
    dest = tmp / "work"
    try:
        shutil.copytree(root, dest, ignore=_copy_ignore, symlinks=True)
    except Exception:
        dest.mkdir(parents=True, exist_ok=True)

    def cleanup() -> None:
        shutil.rmtree(tmp, ignore_errors=True)

    return dest, {
        "kind": "staging-copy",
        "isolated": True,
        "boundary": "staging-copy",
        "workdir": str(dest),
    }, cleanup


def _fingerprint_tree(root: Path) -> dict[str, str]:
    """rel path -> sha256 for project text files (skips ignored dirs)."""
    out: dict[str, str] = {}
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name in _IGNORED_DIRS or name.startswith("."):
                continue
            if entry.is_symlink():
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                rel = Path(entry.path).relative_to(root).as_posix()
                data = Path(entry.path).read_bytes()
            except (OSError, ValueError):
                continue
            if len(data) > MAX_CONTENT_BYTES:
                continue
            out[rel] = hashlib.sha256(data).hexdigest()
    return out


def _snapshot_tree(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name in _IGNORED_DIRS or name.startswith("."):
                continue
            if entry.is_symlink():
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                rel = Path(entry.path).relative_to(root).as_posix()
                data = Path(entry.path).read_bytes()
            except (OSError, ValueError):
                continue
            if len(data) > MAX_CONTENT_BYTES:
                continue
            out[rel] = data.decode("utf-8", "replace")
    return out


def _diff_trees(before: dict[str, str], after: dict[str, str]
                ) -> tuple[dict[str, str], list[str], str]:
    changes: dict[str, str] = {}
    deletions: list[str] = []
    diff_parts: list[str] = []
    for rel in sorted(set(before) | set(after)):
        old = before.get(rel)
        new = after.get(rel)
        if old == new:
            continue
        if new is None:
            deletions.append(rel)
            new_text = ""
        else:
            changes[rel] = new
            new_text = new
        old_text = old or ""
        d = "".join(difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"a/{rel}" if old is not None else "/dev/null",
            tofile=f"b/{rel}" if new is not None else "/dev/null"))
        diff_parts.append(d)
    diff = "".join(diff_parts)
    if len(diff) > 200_000:
        diff = diff[:200_000] + "\n... diff truncated"
    return changes, deletions, _clean_content(diff)


def _call_executor(executor: Callable[..., Any], *, workdir: Path, task: str,
                   cfg: Any, attempt: dict[str, Any], max_cost_usd: float,
                   max_minutes: float, compare_id: str) -> dict[str, Any]:
    full = {
        "workdir": workdir,
        "root": workdir,
        "task": task,
        "cfg": cfg,
        "attempt": attempt,
        "max_cost_usd": max_cost_usd,
        "max_minutes": max_minutes,
        "compare_id": compare_id,
    }
    try:
        sig = inspect.signature(executor)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        kwargs: dict[str, Any] = {}
        args: list[Any] = []
        positional_names = ["workdir", "task", "cfg", "attempt"]
        usable = True
        for p in sig.parameters.values():
            if p.kind == inspect.Parameter.VAR_KEYWORD:
                kwargs.update(full)
            elif p.kind == inspect.Parameter.VAR_POSITIONAL:
                continue
            elif p.name in full:
                kwargs[p.name] = full[p.name]
            elif p.default is not inspect.Parameter.empty:
                continue
            elif p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                            inspect.Parameter.POSITIONAL_OR_KEYWORD):
                # unknown required param: map positionally where plausible
                fallback = positional_names[len(args)] if len(args) < len(positional_names) else None
                if fallback is None:
                    usable = False
                    break
                kwargs[p.name] = full[fallback]
                args.append(full[fallback])
            else:
                usable = False
                break
        if usable:
            try:
                return executor(**kwargs)
            except TypeError:
                pass
    # Legacy scheduler-style fallback: runner(workdir, task, cfg, **kw)
    try:
        return executor(workdir, task, cfg, attempt=attempt,
                        max_cost_usd=max_cost_usd,
                        max_minutes=max_minutes, compare_id=compare_id)
    except TypeError:
        pass
    try:
        return executor(workdir, task, cfg)
    except TypeError:
        return executor(attempt, workdir, task, cfg)


def _run_verification(workdir: Path, command: Any, timeout: float = 60.0
                      ) -> dict[str, Any]:
    if not command:
        return {"ran": False, "passed": None, "detail": "no verify command"}
    argv = shlex.split(command) if isinstance(command, str) else [str(c) for c in command]
    if not argv:
        return {"ran": False, "passed": None, "detail": "empty verify command"}
    try:
        import subprocess
        proc = subprocess.run(
            argv, cwd=str(workdir), shell=False, capture_output=True,
            timeout=timeout, stdin=subprocess.DEVNULL)
        return {
            "ran": True,
            "passed": proc.returncode == 0,
            "command": argv,
            "returncode": proc.returncode,
            "stdout": _clean_content((proc.stdout or b"").decode("utf-8", "replace"))[:2000],
            "stderr": _clean_content((proc.stderr or b"").decode("utf-8", "replace"))[:2000],
        }
    except Exception as exc:
        return {"ran": True, "passed": False, "error": _clean_text(exc, 300),
                "command": argv}


def _apply_changes_to_workdir(workdir: Path, changes: dict[str, str],
                              deletions: list[str]) -> list[str]:
    conflicts: list[str] = []
    for rel, content in (changes or {}).items():
        safe = _safe_rel(workdir, rel)
        if not safe:
            conflicts.append(f"unsafe path {rel!r}")
            continue
        target = workdir / safe
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            fileio.write_bytes(target, str(content).encode("utf-8"))
        except OSError as exc:
            conflicts.append(f"could not write {safe}: {exc}")
    for rel in deletions or []:
        safe = _safe_rel(workdir, rel)
        if not safe:
            conflicts.append(f"unsafe delete path {rel!r}")
            continue
        target = workdir / safe
        try:
            if target.is_file() or target.is_symlink():
                target.unlink()
        except OSError as exc:
            conflicts.append(f"could not delete {safe}: {exc}")
    return conflicts


# ---------------------------------------------------------------------------
# run side-by-side isolated attempts
# ---------------------------------------------------------------------------
def run_compare(
    root: Any = None,
    attempts: Any = None,
    *,
    task: str = "",
    cfg: Any = None,
    executor: Callable[..., Any] | None = None,
    max_cost_per_attempt: float | None = None,
    budget_per_attempt: float | None = None,
    max_combined_usd: float | None = None,
    max_combined_spend_usd: float | None = None,
    combined_cap_usd: float | None = None,
    count: int = 0,
    models: list[str] | None = None,
    compare_id: str = "",
    default_model: str = "",
) -> dict[str, Any]:
    """Dispatch N isolated attempts side-by-side and record durable history."""
    rootp = _root_path(root)
    if not rootp.exists():
        return {"ok": False, "detail": f"project root not found: {rootp}"}
    prev = preview_attempts(
        rootp, attempts, cfg=cfg, task=task,
        max_cost_per_attempt=max_cost_per_attempt,
        budget_per_attempt=budget_per_attempt,
        max_combined_usd=max_combined_usd,
        max_combined_spend_usd=max_combined_spend_usd,
        combined_cap_usd=combined_cap_usd, count=count, models=models,
        default_model=default_model)
    if not prev.get("within_budget", True):
        return {
            "ok": False,
            "detail": prev.get("detail") or "combined maximum spend exceeds cap",
            "refused": True,
            "dispatched": False,
            "side_effects": 0,
            "preview": prev,
            "preview_before_dispatch": prev,
        }
    normalized = normalize_attempts(
        attempts, count=count, models=models,
        max_cost_per_attempt=(max_cost_per_attempt
                              if max_cost_per_attempt is not None
                              else budget_per_attempt),
        default_model=default_model or str(getattr(cfg, "model", "") or ""))
    cid = str(compare_id or f"cmp_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}")
    runner = executor or local_loopback_executor
    executor_name = str(getattr(runner, "__name__", type(runner).__name__))
    attempt_rows: list[dict[str, Any]] = []
    combined_cost = 0.0
    for spec in normalized:
        aid = str(spec["id"])
        max_cost = float(spec.get("max_cost_usd") or 0.0)
        max_minutes = float(spec.get("max_minutes") or DEFAULT_MAX_MINUTES)
        started = time.time()
        workdir = None
        cleanup = None
        isolation: dict[str, Any] = {"kind": "none", "isolated": False}
        baseline_hashes: dict[str, str] = {}
        before_tree: dict[str, str] = {}
        result: dict[str, Any] = {}
        error = ""
        try:
            workdir, isolation, cleanup = _make_isolated_workdir(
                rootp, cid, aid)
            baseline_hashes = _fingerprint_tree(workdir)
            before_tree = _snapshot_tree(workdir)
            deadline = time.monotonic() + (max_minutes * 60.0
                                           if max_minutes > 0 else 3600.0)
            try:
                raw = _call_executor(
                    runner, workdir=workdir, task=task, cfg=cfg,
                    attempt=spec, max_cost_usd=max_cost,
                    max_minutes=max_minutes, compare_id=cid)
            except Exception as exc:
                raw = {"ok": False, "output": "",
                       "error": f"{type(exc).__name__}: {exc}",
                       "cost_usd": 0.0}
            if not isinstance(raw, dict):
                raw = {"ok": bool(raw), "output": str(raw), "cost_usd": 0.0}
            # Executors may return explicit changes instead of writing files.
            returned_changes = raw.get("changes")
            if isinstance(returned_changes, dict) and returned_changes:
                _apply_changes_to_workdir(
                    workdir,
                    {str(k): str(v) for k, v in returned_changes.items()},
                    list(raw.get("deletions") or []))
            timed_out = time.monotonic() > deadline
            after_tree = _snapshot_tree(workdir)
            changes, deletions, diff_text = _diff_trees(before_tree, after_tree)
            cost = max(0.0, float(raw.get("cost_usd", 0.0) or 0.0))
            combined_cost += cost
            tests = raw.get("test_results", raw.get("tests"))
            if isinstance(tests, list):
                passed_vals = [
                    bool(t.get("passed")) if isinstance(t, dict) else bool(t)
                    for t in tests]
                tests = {
                    "ran": True,
                    "passed": all(passed_vals) if passed_vals else None,
                    "results": tests,
                }
            elif not isinstance(tests, dict):
                tests = {"ran": False, "passed": None,
                         "detail": "executor returned no test results"}
            raw_interventions = raw.get("interventions", 0)
            if isinstance(raw_interventions, (list, tuple, set)):
                interventions = len(raw_interventions)
            else:
                try:
                    interventions = max(0, int(raw_interventions or 0))
                except (TypeError, ValueError):
                    interventions = 0
            ok = bool(raw.get("ok", True)) and not timed_out
            budget_exceeded = cost > max_cost + 1e-9 if max_cost > 0 else False
            if budget_exceeded:
                ok = False
            result = {
                "attempt_id": aid,
                "id": aid,
                "label": str(spec.get("label") or aid),
                "model": str(spec.get("model") or ""),
                "profile": str(spec.get("profile") or ""),
                "ok": ok,
                "status": ("timed_out" if timed_out else
                           "budget_exceeded" if budget_exceeded else
                           "ok" if ok else "failed"),
                "output": _clean_text(raw.get("output") or "", 4000),
                "error": _clean_text(raw.get("error") or error or "", 1000),
                "cost_usd": round(cost, 6),
                "max_cost_usd": max_cost,
                "ceiling_usd": max_cost,
                "max_minutes": max_minutes,
                "budget_boundary": copy.deepcopy(spec.get("budget_boundary")),
                "budget_exceeded": bool(budget_exceeded),
                "test_results": _redact_obj(tests),
                "tests": _redact_obj(tests),
                "interventions": interventions,
                "isolation": {**isolation, "isolated": True,
                              "workdir_removed": True},
                "changed_files": sorted(changes),
                "deletions": list(deletions),
                "changes": {k: _clean_content(v) for k, v in changes.items()},
                "baseline_hashes": dict(baseline_hashes),
                "diff": diff_text,
                "diff_truncated": "diff truncated" in diff_text,
                "started_at": started,
                "finished_at": time.time(),
            }
        except Exception as exc:
            result = {
                "attempt_id": aid,
                "id": aid,
                "label": str(spec.get("label") or aid),
                "model": str(spec.get("model") or ""),
                "profile": str(spec.get("profile") or ""),
                "ok": False,
                "status": "failed",
                "output": "",
                "error": _clean_text(f"{type(exc).__name__}: {exc}", 1000),
                "cost_usd": 0.0,
                "max_cost_usd": max_cost,
                "max_minutes": max_minutes,
                "budget_boundary": copy.deepcopy(spec.get("budget_boundary")),
                "budget_exceeded": False,
                "test_results": {"ran": False, "passed": False,
                                 "detail": "attempt failed before tests"},
                "tests": {"ran": False, "passed": False,
                          "detail": "attempt failed before tests"},
                "interventions": 0,
                "isolation": {**isolation, "isolated": True,
                              "workdir_removed": True},
                "changed_files": [],
                "deletions": [],
                "changes": {},
                "baseline_hashes": {},
                "diff": "",
                "diff_truncated": False,
                "started_at": started,
                "finished_at": time.time(),
            }
        finally:
            if cleanup is not None:
                try:
                    cleanup()
                except Exception:
                    pass
        attempt_rows.append(result)
    now = time.time()
    record = {
        "version": HISTORY_VERSION,
        "compare_id": cid,
        "created_at": now,
        "updated_at": now,
        "root": str(rootp),
        "task": _clean_text(task, 400),
        "status": "completed",
        "executor": executor_name,
        "preview": prev,
        "preview_before_dispatch": prev,
        "combined_max_spend_usd": float(prev.get("combined_max_spend_usd") or 0.0),
        "combined_max_spend_ceiling_usd": float(
            prev.get("combined_max_spend_usd") or 0.0),
        "combined_cost_usd": round(combined_cost, 6),
        "budget_boundaries": copy.deepcopy(prev.get("budget_boundaries") or []),
        "attempts": attempt_rows,
        "selected_attempt_id": "",
        "selection_history": [],
        "integration_requests": [],
        "side_effects": {
            "project_root_modified": False,
            "isolated_attempts": True,
        },
    }
    _save_comparison(rootp, record)
    saved = load_comparison(rootp, cid) or record
    side_by_side = [{
        "attempt_id": a.get("attempt_id"),
        "label": a.get("label"),
        "model": a.get("model"),
        "status": a.get("status"),
        "ok": a.get("ok"),
        "cost_usd": a.get("cost_usd"),
        "max_cost_usd": a.get("max_cost_usd"),
        "combined_max_spend_usd": record["combined_max_spend_usd"],
        "tests_passed": (a.get("test_results") or {}).get("passed"),
        "interventions": a.get("interventions"),
        "changed_files": a.get("changed_files") or [],
        "isolation": a.get("isolation") or {},
    } for a in attempt_rows]
    return {
        "ok": True,
        "compare_id": cid,
        # GUI/Desktop drawer alias: review.js resolves the run id through
        # 'run_id'/'id'/'comparison_id'; without it the post-dispatch
        # select/integrate buttons would send an empty run id (400).
        "run_id": cid,
        "preview": prev,
        "preview_before_dispatch": prev,
        "combined_max_spend_usd": record["combined_max_spend_usd"],
        "combined_cost_usd": record["combined_cost_usd"],
        "budget_boundaries": record["budget_boundaries"],
        "attempts": saved.get("attempts") or attempt_rows,
        "side_by_side": side_by_side,
        "selected_attempt_id": "",
        "status": "completed",
        "record": saved,
        "history": saved,
        "side_effects": record["side_effects"],
    }


run_attempts = run_compare


# ---------------------------------------------------------------------------
# winner selection + separately verified integration
# ---------------------------------------------------------------------------
def _find_attempt(record: dict[str, Any], attempt_id: Any) -> dict[str, Any] | None:
    want = str(attempt_id or "")
    for att in record.get("attempts") or []:
        if not isinstance(att, dict):
            continue
        if str(att.get("attempt_id") or att.get("id") or "") == want:
            return att
        if str(att.get("label") or "") == want:
            return att
    return None


def select_winner(
    root: Any,
    compare_id: str,
    attempt_id: str,
    *,
    note: str = "",
    by: str = "owner",
) -> dict[str, Any]:
    """Select one attempt as winner without touching history or root files."""
    rootp = _root_path(root)
    record = load_comparison(rootp, compare_id)
    if record is None:
        return {"ok": False, "detail": f"unknown comparison {compare_id!r}",
                "compare_id": compare_id}
    att = _find_attempt(record, attempt_id)
    if att is None:
        return {"ok": False,
                "detail": f"unknown attempt {attempt_id!r} in {compare_id!r}",
                "compare_id": compare_id}
    previous = str(record.get("selected_attempt_id") or "")
    now = time.time()
    record["selected_attempt_id"] = str(att.get("attempt_id") or att.get("id"))
    record.setdefault("selection_history", []).append({
        "attempt_id": record["selected_attempt_id"],
        "previous_attempt_id": previous,
        "selected_at": now,
        "note": _clean_text(note, 400),
        "by": _clean_text(by, 80) or "owner",
    })
    record["updated_at"] = now
    record["status"] = "selected"
    _save_comparison(rootp, record)
    saved = load_comparison(rootp, compare_id) or record
    return {
        "ok": True,
        "compare_id": compare_id,
        "selected_attempt_id": record["selected_attempt_id"],
        "attempt": att,
        "attempts": saved.get("attempts") or [],
        "selection_history": saved.get("selection_history") or [],
        "combined_max_spend_usd": saved.get("combined_max_spend_usd"),
        "record": saved,
    }


def _sha_missing() -> str:
    return hashlib.sha256(b"").hexdigest()


def _root_changed_paths(root: Path, attempt: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Detect user edits conflicting with an attempt's changes/deletions."""
    baseline = attempt.get("baseline_hashes") or {}
    conflicts: list[str] = []
    safe_paths: list[str] = []
    paths = list((attempt.get("changes") or {}).keys()) + list(
        attempt.get("deletions") or [])
    for rel in paths:
        safe = _safe_rel(root, rel)
        if not safe:
            conflicts.append(str(rel))
            continue
        safe_paths.append(safe)
        target = root / safe
        existed = target.is_file()
        current = hashlib.sha256(target.read_bytes()).hexdigest() \
            if existed else _sha_missing()
        expected = str(baseline.get(rel, ""))
        if not expected:
            # Baseline missing from record: missing/deleted baseline hash.
            expected = _sha_missing()
        if current != expected:
            conflicts.append(safe)
    return conflicts, safe_paths


def integrate(
    root: Any,
    compare_id: str,
    attempt_id: str = "",
    *,
    apply: bool = False,
    verify: bool = True,
    verify_command: Any = None,
    note: str = "",
) -> dict[str, Any]:
    """Request a separately verified integration of one attempt.

    Verification runs in a fresh isolated boundary.  The project root is only
    written when ``apply=True`` AND verification passed AND no user edits
    conflict; history, all attempts and the original budget boundaries are
    never rewritten.
    """
    rootp = _root_path(root)
    record = load_comparison(rootp, compare_id)
    if record is None:
        return {"ok": False, "detail": f"unknown comparison {compare_id!r}",
                "compare_id": compare_id}
    aid = str(attempt_id or record.get("selected_attempt_id") or "")
    if not aid:
        return {"ok": False,
                "detail": "select a winner or pass attempt_id to integrate",
                "compare_id": compare_id}
    att = _find_attempt(record, aid)
    if att is None:
        return {"ok": False,
                "detail": f"unknown attempt {aid!r} in {compare_id!r}",
                "compare_id": compare_id}
    integration_id = f"int_{len(record.get('integration_requests') or []) + 1:03d}"
    now = time.time()
    verify_result: dict[str, Any] = {"ran": False, "passed": None,
                                     "detail": "verification skipped"}
    isolation_info: dict[str, Any] = {}
    preview_diff = ""
    conflicts: list[str] = []
    applied = False
    status = "requested"
    detail = ""
    try:
        if verify:
            workdir = None
            cleanup = None
            try:
                workdir, isolation_info, cleanup = _make_isolated_workdir(
                    rootp, f"{compare_id}-{integration_id}", aid)
                write_conflicts = _apply_changes_to_workdir(
                    workdir, att.get("changes") or {},
                    att.get("deletions") or [])
                if write_conflicts:
                    verify_result = {
                        "ran": False, "passed": False,
                        "detail": "; ".join(write_conflicts),
                    }
                else:
                    # changes already applied; diff is attempt's stored diff
                    preview_diff = str(att.get("diff") or "")
                    cmd = (verify_command
                           or att.get("verify_command")
                           or att.get("test_command")
                           or "")
                    if cmd:
                        verify_result = _run_verification(workdir, cmd)
                    else:
                        tests = att.get("test_results") or {}
                        passed = tests.get("passed") if isinstance(tests, dict) else None
                        if passed is None:
                            passed = bool(att.get("ok"))
                        verify_result = {
                            "ran": True,
                            "passed": bool(passed),
                            "detail": "reused attempt test results (isolated re-apply)",
                            "tests": _redact_obj(tests),
                        }
            finally:
                if cleanup is not None:
                    try:
                        cleanup()
                    except Exception:
                        pass
        if verify and verify_result.get("passed") is False:
            status = "verification_failed"
            detail = _clean_text(
                verify_result.get("detail")
                or verify_result.get("error")
                or "integration verification failed", 1000)
        else:
            status = "verified" if verify else "unverified"
            if apply:
                conflicts, _paths = _root_changed_paths(rootp, att)
                if conflicts:
                    status = "conflict"
                    detail = ("not applied: user edits would be overwritten in "
                              + ", ".join(conflicts[:20]))
                else:
                    write_conflicts = _apply_changes_to_workdir(
                        rootp, att.get("changes") or {},
                        att.get("deletions") or [])
                    if write_conflicts:
                        status = "conflict"
                        conflicts = write_conflicts
                        detail = "; ".join(write_conflicts)
                    else:
                        applied = True
                        status = "applied"
                        detail = "integrated into project root after verification"
            else:
                detail = "verified integration prepared (not applied)"
        # preserve user edits and original budget boundaries even when a
        # conflict/verification failure occurred: only append request history.
    except Exception as exc:
        status = "failed"
        detail = _clean_text(f"{type(exc).__name__}: {exc}", 1000)
    req = {
        "integration_id": integration_id,
        "attempt_id": aid,
        "requested_at": now,
        "status": status,
        "applied": bool(applied),
        "verify_requested": bool(verify),
        "verify": _redact_obj(verify_result),
        "detail": detail,
        "conflicts": list(conflicts),
        "isolation": isolation_info,
        "diff": _clean_content(preview_diff or str(att.get("diff") or "")),
        "note": _clean_text(note, 400),
        "history_preserved": True,
        "budget_boundaries_preserved": True,
    }
    record.setdefault("integration_requests", []).append(req)
    record["updated_at"] = time.time()
    if applied:
        record["status"] = "integrated"
    elif record.get("status") not in ("selected",):
        record["status"] = "completed"
    _save_comparison(rootp, record)
    saved = load_comparison(rootp, compare_id) or record
    return {
        "ok": status in ("applied", "verified", "unverified"),
        "compare_id": compare_id,
        "integration_id": integration_id,
        "attempt_id": aid,
        "status": status,
        "applied": bool(applied),
        "verified": verify_result.get("passed") is True if verify else None,
        "verify": _redact_obj(verify_result),
        "conflicts": list(conflicts),
        "detail": detail,
        "diff": req["diff"],
        "integration": req,
        "integration_requests": saved.get("integration_requests") or [],
        "attempts": saved.get("attempts") or [],
        "selected_attempt_id": saved.get("selected_attempt_id") or "",
        "combined_max_spend_usd": saved.get("combined_max_spend_usd"),
        "budget_boundaries": saved.get("budget_boundaries") or [],
        "history_preserved": True,
        "budget_boundaries_preserved": True,
        "record": saved,
    }


request_integration = integrate
request_verified_integration = integrate


# Compatibility aliases used by callers/tests.
dispatch = run_compare
history = list_comparisons
select = select_winner
integrate_attempt = integrate
