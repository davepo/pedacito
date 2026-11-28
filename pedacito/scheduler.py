"""Local cron scheduler (`pedacito schedule`) and the shared execution guard.

    from . import scheduler

    specs = scheduler.load_schedules()          # [ScheduleSpec] from disk
    scheduler.add_schedule(spec)                # persist one schedule
    scheduler.cron_matches("0 9 * * 1-5", dt)   # 5-field cron matcher
    scheduler.next_run("0 9 * * 1-5", dt)       # next matching minute

    outcome = scheduler.run_task_guarded(cfg, root, task, ...)  # WP-4202C guard

`pdc schedule` runs local, cron-style tasks. `pdc watch` (in `watcher.py`) runs
tasks when files change. Both share `run_task_guarded`, the execution guard that
enforces, in order:

    1. a cross-process project lock  (`workspace.acquire_lock`)
    2. the D14 unattended OS-sandbox gate  (`sandbox.enforce_unattended_gate`,
       ``background=True``: raises ``SandboxRefused`` when no backend is active)
    3. worktree isolation  (a fresh session worktree for git repositories)
    4. a ``RunBudget`` cost/time cap
    5. ``safety.redact`` on every logged and dispatched string
    6. ``notify.dispatch``  (done / failed / budget)

Schedules live in ``USER_STATE_DIR / "schedules.json"`` and are written
atomically with ``fileio.write_bytes``. No OS-level cron/systemd/Task Scheduler
registration happens here, and there is no network call at import or startup.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import config as config_mod
from . import fileio, notify, safety, sandbox, worktree, workspace
from .session_ctx import RunBudget, RunBudgetError

__all__ = [
    "ScheduleSpec",
    "cron_matches",
    "next_run",
    "validate_cron",
    "store_path",
    "load_schedules",
    "save_schedules",
    "add_schedule",
    "remove_schedule",
    "spec_to_dict",
    "run_task_guarded",
    "default_runner",
    "run_due",
    "run_scheduler",
]

# 5-field cron bounds (minute, hour, day-of-month, month, day-of-week).
_FIELD_NAMES = ("minute", "hour", "day of month", "month", "day of week")
_FIELD_BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_DOM_INDEX = 2
_DOW_INDEX = 4
# 7 and 0 are both Sunday, as in classic cron.
_DOW_SUNDAY_ALIAS = 7


@dataclass(frozen=True)
class ScheduleSpec:
    """One local cron task.

    ``project`` is a project-root path (POSIX form on disk); ``task`` is the
    one-line task text handed to ``pedacito ask``; ``cron`` is a 5-field
    expression. ``mode`` selects the task engine (auto / two_phase /
    interleaved) and ``max_cost_usd`` / ``max_minutes`` bound the run.
    """

    id: str
    cron: str
    project: str
    task: str
    mode: str = "auto"
    max_cost_usd: float = 0.50
    max_minutes: float = 10.0
    enabled: bool = True


# --------------------------------------------------------------------- cron --
def _parse_field(field: str, lo: int, hi: int, name: str) -> list[tuple[int, int, int]]:
    """Parse one cron field into ``(start, end, step)`` ranges.

    Supports ``*``, ``*/n``, ranges ``a-b``, lists ``a,b`` and step ranges
    ``a-b/n`` (and ``*/n``). Raises ``ValueError`` with a readable message on
    any malformed or out-of-range value.
    """
    out: list[tuple[int, int, int]] = []
    for raw in str(field or "").split(","):
        part = raw.strip()
        if not part:
            raise ValueError(f"empty {name} field in cron expression")
        step = 1
        if "/" in part:
            rng, _, step_s = part.partition("/")
            try:
                step = int(step_s.strip())
            except ValueError:
                raise ValueError(f"bad step in {name} field: {part!r}")
            if step <= 0:
                raise ValueError(f"step must be positive in {name} field: {part!r}")
        else:
            rng = part
        rng = rng.strip()
        if rng == "*" or rng == "":
            a, b = lo, hi
        elif "-" in rng:
            a_s, _, b_s = rng.partition("-")
            try:
                a, b = int(a_s.strip()), int(b_s.strip())
            except ValueError:
                raise ValueError(f"bad range in {name} field: {part!r}")
        else:
            try:
                a = b = int(rng)
            except ValueError:
                raise ValueError(f"bad value in {name} field: {part!r}")
        if a < lo or b > hi or a > b:
            raise ValueError(
                f"{name} value out of range {lo}-{hi}: {part!r}")
        out.append((a, b, step))
    return out


def _parse_cron(expr: str) -> list[list[tuple[int, int, int]]]:
    fields = str(expr or "").split()
    if len(fields) != 5:
        raise ValueError(
            f"cron expression must have 5 fields (minute hour day month "
            f"weekday), got {len(fields)}: {expr!r}")
    return [_parse_field(fields[i], _FIELD_BOUNDS[i][0], _FIELD_BOUNDS[i][1],
                         _FIELD_NAMES[i]) for i in range(5)]


def _matches(parsed: list[tuple[int, int, int]], value: int) -> bool:
    return any(a <= value <= b and (value - a) % step == 0
               for a, b, step in parsed)


def _cron_dow(dt: datetime) -> int:
    """Cron weekday for ``dt`` (0 = Sunday .. 6 = Saturday)."""
    return (dt.weekday() + 1) % 7


def _matches_dow(parsed: list[tuple[int, int, int]], value: int) -> bool:
    candidates = (value, _DOW_SUNDAY_ALIAS) if value == 0 else (value,)
    return any(_matches(parsed, v) for v in candidates)


def _restricted(parsed: list[tuple[int, int, int]], lo: int, hi: int) -> bool:
    """Whether a field is a bare ``*`` (unrestricted) or limits the range."""
    return not any(a == lo and b == hi and step == 1 for a, b, step in parsed)


def _matches_at(fields, dt: datetime) -> bool:
    """The classic cron day rule: when both day-of-month and day-of-week are
    restricted a day matches if EITHER matches; one restricted field must
    match; neither restricted matches every day."""
    if not _matches(fields[0], dt.minute):
        return False
    if not _matches(fields[1], dt.hour):
        return False
    if not _matches(fields[3], dt.month):
        return False
    dom_restricted = _restricted(fields[_DOM_INDEX], 1, 31)
    dow_restricted = _restricted(fields[_DOW_INDEX], 0, 7)
    dom_ok = _matches(fields[_DOM_INDEX], dt.day)
    dow_ok = _matches_dow(fields[_DOW_INDEX], _cron_dow(dt))
    if dom_restricted and dow_restricted:
        return dom_ok or dow_ok
    if dom_restricted:
        return dom_ok
    if dow_restricted:
        return dow_ok
    return True


def cron_matches(expr: str, dt: datetime) -> bool:
    """True when ``dt`` (minute resolution) matches the 5-field ``expr``."""
    fields = _parse_cron(expr)
    return _matches_at(fields, dt)


def next_run(expr: str, after: datetime) -> datetime:
    """The next whole minute, strictly after ``after``, that ``expr`` matches.

    Raises ``ValueError`` when no match exists within five years (an
    impossible expression such as ``0 0 31 2 *``).
    """
    fields = _parse_cron(expr)
    cur = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = cur + timedelta(days=366 * 5)
    while cur <= limit:
        if _matches_at(fields, cur):
            return cur
        cur += timedelta(minutes=1)
    raise ValueError(
        f"no matching time within five years for cron {expr!r} (is the "
        "expression impossible, e.g. '0 0 31 2 *'?)")


def validate_cron(expr: str) -> str | None:
    """``None`` when ``expr`` is a valid 5-field cron, else an error message."""
    try:
        _parse_cron(expr)
    except ValueError as e:
        return str(e)
    return None


# ------------------------------------------------------------------- store --
def store_path() -> Path:
    """The per-user schedules store (``USER_STATE_DIR / "schedules.json"``)."""
    return Path(config_mod.USER_STATE_DIR) / "schedules.json"


def _posix(project: str) -> str:
    if not str(project or ""):
        return ""
    return Path(str(project)).as_posix()


def spec_to_dict(spec: ScheduleSpec) -> dict[str, Any]:
    """A JSON-safe ``ScheduleSpec`` (paths as POSIX strings)."""
    return {
        "id": str(spec.id),
        "cron": str(spec.cron),
        "project": _posix(spec.project),
        "task": str(spec.task),
        "mode": str(spec.mode or "auto"),
        "max_cost_usd": float(spec.max_cost_usd),
        "max_minutes": float(spec.max_minutes),
        "enabled": bool(spec.enabled),
    }


def _spec_from_dict(data: dict[str, Any]) -> ScheduleSpec:
    return ScheduleSpec(
        id=str(data.get("id", "") or ""),
        cron=str(data.get("cron", "") or ""),
        project=str(data.get("project", "") or ""),
        task=str(data.get("task", "") or ""),
        mode=str(data.get("mode", "auto") or "auto"),
        max_cost_usd=float(data.get("max_cost_usd", 0.50) or 0.0),
        max_minutes=float(data.get("max_minutes", 10.0) or 0.0),
        enabled=bool(data.get("enabled", True)),
    )


def load_schedules() -> list[ScheduleSpec]:
    """The persisted schedules, or ``[]`` when the store is missing/corrupt."""
    try:
        raw = store_path().read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out: list[ScheduleSpec] = []
    for item in data:
        if isinstance(item, dict) and item.get("id"):
            try:
                out.append(_spec_from_dict(item))
            except (TypeError, ValueError):
                continue
    return out


def save_schedules(specs: list[ScheduleSpec]) -> None:
    """Atomically replace the schedules store (``fileio.write_bytes``)."""
    payload = json.dumps([spec_to_dict(s) for s in specs], indent=2,
                         ensure_ascii=False)
    fileio.write_bytes(store_path(), payload.encode("utf-8"))


def add_schedule(spec: ScheduleSpec) -> bool:
    """Persist ``spec``; returns False when an id already exists."""
    specs = load_schedules()
    if any(s.id == spec.id for s in specs):
        return False
    specs.append(spec)
    save_schedules(specs)
    return True


def remove_schedule(spec_id: str) -> bool:
    """Remove the schedule named ``spec_id``; returns False when absent."""
    specs = load_schedules()
    keep = [s for s in specs if s.id != spec_id]
    if len(keep) == len(specs):
        return False
    save_schedules(keep)
    return True


# ---------------------------------------------------------- execution guard --
def _is_git_repo(root: Path) -> bool:
    try:
        worktree._root(root)
        return True
    except worktree.WorktreeError:
        return False


def default_runner(root, task: str, cfg, *, max_cost_usd: float = 0.50,
                   max_minutes: float = 10.0, mode: str = "auto") -> dict[str, Any]:
    """Run ``pedacito ask TASK --apply`` in ``root`` (argv-only, shell=False).

    The budget is forwarded as ``--max-cost`` / ``--max-minutes`` so the child
    enforces the same cap. Returns a JSON-safe dict with a redacted ``output``.
    """
    argv = [sys.executable, "-m", "pedacito", "ask", str(root), "-t", str(task),
            "--apply", "--json",
            "--max-cost", f"{float(max_cost_usd or 0.0):.4f}",
            "--max-minutes", str(int(float(max_minutes or 0.0)))]
    if str(mode or "auto") in ("two_phase", "interleaved"):
        argv += ["--execution-mode", str(mode)]
    try:
        res = subprocess.run(argv, shell=False, capture_output=True, text=True,
                             encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"ok": False, "output": safety.redact(f"subprocess failed: {exc}"),
                "cost_usd": 0.0}
    output = str((res.stdout or "") + (res.stderr or ""))
    cost = 0.0
    try:
        payload = json.loads(res.stdout or "{}")
        if isinstance(payload, dict):
            cost = float(payload.get("cost_usd", 0.0) or 0.0)
    except ValueError:
        pass
    return {"ok": res.returncode == 0, "output": safety.redact(output),
            "cost_usd": max(0.0, cost)}


def run_task_guarded(cfg, root, task: str, *, max_cost_usd: float = 0.50,
                     max_minutes: float = 10.0, mode: str = "auto",
                     session_id: str = "",
                     runner: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Enforce the shared WP-4202C execution guard around one triggered run.

    The six guarantees, in order: a cross-process project lock, the D14
    unattended OS-sandbox gate (``SandboxRefused`` propagates fail-closed), a
    fresh session worktree for git repositories, a ``RunBudget`` cost/time cap,
    ``safety.redact`` on every logged/dispatched string, and ``notify.dispatch``.

    ``runner(workdir, task, cfg, max_cost_usd=..., max_minutes=..., mode=...)``
    does the actual work and returns a dict with at least ``ok``, ``output`` and
    ``cost_usd``; the default shells out to ``pedacito ask`` (argv-only).
    """
    root = Path(root).resolve()
    session_id = str(session_id or "") or f"ses_{uuid.uuid4().hex[:12]}"
    runner = runner or default_runner

    workspace.acquire_lock(root, session_id=session_id)
    handle = None
    workdir = root
    budget = RunBudget(
        deadline_monotonic=time.monotonic() + max(0.0, float(max_minutes)) * 60.0,
        max_cost_usd=max(0.0, float(max_cost_usd)),
    )
    outcome: dict[str, Any] = {
        "ok": False, "event": "failed", "cost_usd": 0.0,
        "worktree": None, "error": "",
    }
    try:
        sandbox.enforce_unattended_gate(cfg, background=True)
        if _is_git_repo(root):
            handle = worktree.create_session_worktree(
                root, "task", session_id=session_id, dirty_policy="refuse")
            workdir = handle.path
            outcome["worktree"] = str(workdir)
        budget.check()
        result = runner(workdir, str(task), cfg,
                        max_cost_usd=float(max_cost_usd),
                        max_minutes=float(max_minutes), mode=str(mode))
        if not isinstance(result, dict):
            result = {"ok": bool(result), "output": "", "cost_usd": 0.0}
        outcome["cost_usd"] = max(0.0, float((result or {}).get("cost_usd", 0.0) or 0.0))
        outcome["result"] = result
        budget.check()
        ok = bool((result or {}).get("ok", True))
        outcome["ok"] = ok
        outcome["event"] = "done" if ok else "failed"
        if not ok:
            outcome["error"] = safety.redact(str((result or {}).get("output", "") or ""))
    except RunBudgetError as exc:
        outcome["event"] = "budget"
        outcome["error"] = safety.redact(str(exc))
    except worktree.WorktreeError as exc:
        outcome["event"] = "failed"
        outcome["error"] = safety.redact(str(exc))
    finally:
        if handle is not None:
            try:
                worktree.remove_session_worktree(handle, force=True)
            except Exception:
                pass
        workspace.release_lock(root)

    note = notify.make_notification(outcome["event"], outcome["error"],
                                    session_id=session_id, project=root.name,
                                    cost_usd=outcome["cost_usd"])
    outcome["notify"] = notify.dispatch(cfg, note)
    return outcome


def run_due(spec: ScheduleSpec, cfg, now: datetime, *, runner=None,
            session_id: str = "") -> dict[str, Any]:
    """Run one schedule's task now, guarded (``pdc schedule run-once``)."""
    return run_task_guarded(cfg, Path(spec.project), spec.task,
                            max_cost_usd=spec.max_cost_usd,
                            max_minutes=spec.max_minutes, mode=spec.mode,
                            session_id=session_id, runner=runner)


def run_scheduler(cfg, *, runner=None, poll_seconds: float = 15.0,
                  stop: Callable[[], bool] | None = None,
                  _now: Callable[[], datetime] = datetime.now,
                  _sleep: Callable[[float], None] = time.sleep) -> dict[str, int]:
    """Run due schedules until ``stop()`` is true (``pdc schedule start``).

    Polls every ``poll_seconds``; a schedule fires at most once per minute.
    ``_now`` / ``_sleep`` are injectable for deterministic tests.
    """
    fired: dict[str, datetime] = {}
    ran = 0
    while not (stop is not None and stop()):
        now = _now()
        for spec in load_schedules():
            if not spec.enabled:
                continue
            if not cron_matches(spec.cron, now):
                continue
            last = fired.get(spec.id)
            if last is not None and (now - last).total_seconds() < 60:
                continue
            fired[spec.id] = now
            run_due(spec, cfg, now, runner=runner, session_id=spec.id)
            ran += 1
        _sleep(float(poll_seconds))
    return {"ran": ran}
