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
atomically with ``fileio.write_bytes``. Each due occurrence is claimed durably
in ``USER_STATE_DIR / "scheduler" / "occurrences"`` so a restart never fires
the same minute twice, and recoverable work-product patches are kept in
``USER_STATE_DIR / "scheduler" / "artifacts"``. No OS-level
cron/systemd/Task Scheduler registration happens here, and there is no network
call at import or startup.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import fileio, notify, proc as proc_mod, safety, sandbox, supervision, worktree, workspace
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
    "run_command",
    "run_due",
    "run_scheduler",
    "claim_occurrence",
    "record_occurrence",
    "occurrence_store_dir",
    "artifacts_dir",
    "MISSED_POLICY",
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
    from . import instance_paths
    return instance_paths.user_state_dir() / "schedules.json"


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


def _decode(data: bytes | None) -> str:
    """Decode subprocess bytes, never raising on a non-UTF-8 byte sequence."""
    return (data or b"").decode("utf-8", "replace")


def _deadline_seconds(max_minutes: float) -> float:
    """The exact wall-clock deadline in seconds for a minute cap.

    Fractional minutes are preserved: ``0.5`` -> ``30.0`` (never truncated to
    ``0``).
    """
    return max(0.0, float(max_minutes)) * 60.0


def run_command(argv, *, timeout: float | None = None,
                cwd=None, env=None) -> dict[str, Any]:
    """Run ``argv`` (shell=False) with a hard wall-clock deadline.

    Returns ``{returncode, stdout, stderr, timed_out, spawn_error}``. On expiry
    the entire owned process tree is killed (``proc.terminate``) so a stalled
    task leaves no orphaned grandchildren; ``returncode`` is None when the run
    timed out (``timed_out`` True) or could not be started (``spawn_error``
    True, with the error in ``stderr``).
    """
    kwargs: dict[str, Any] = {}
    if os.name != "nt":
        # Its own session/process group lets us signal the whole tree on expiry.
        kwargs["start_new_session"] = True
    from . import instance_paths
    base_env = dict(env) if isinstance(env, dict) else os.environ
    kwargs["env"] = instance_paths.apply_identity_env(base_env)
    try:
        proc = subprocess.Popen(
            list(argv), shell=False, cwd=str(cwd) if cwd is not None else None,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, **kwargs)
    except OSError as exc:
        return {"returncode": None, "stdout": "", "stderr": str(exc),
                "timed_out": False, "spawn_error": True}
    try:
        out, err = proc.communicate(timeout=timeout)
        return {"returncode": proc.returncode,
                "stdout": _decode(out), "stderr": _decode(err),
                "timed_out": False, "spawn_error": False}
    except subprocess.TimeoutExpired:
        proc_mod.terminate(proc)
        out, err = proc.communicate()
        return {"returncode": None,
                "stdout": _decode(out), "stderr": _decode(err),
                "timed_out": True, "spawn_error": False}


# R7V2-NEW-06: a non-git scheduled run executes `pdc ask` in the project root
# while the scheduler parent already holds `<root>/.pedacito/run.lock`. The
# child process therefore conflicted with the parent's own run.lock and exited
# busy before doing any work. When the parent explicitly hands its lock to the
# child, the child disables its redundant re-acquire for this process only
# (the parent keeps the project lock held for the whole run, so unrelated
# concurrent runs remain mutually excluded).
_CHILD_LOCK_HELD_BOOTSTRAP = (
    "import sys\n"
    "from pedacito import workspace\n"
    "workspace.acquire_lock = lambda *a, **k: None\n"
    "workspace.release_lock = lambda *a, **k: None\n"
    "from pedacito.cli import main\n"
    "raise SystemExit(main(sys.argv[1:]))\n"
)


def default_runner(root, task: str, cfg, *, max_cost_usd: float = 0.50,
                   max_minutes: float = 10.0, mode: str = "auto",
                   lock_held_by_parent: bool = False,
                   lineage_env: dict[str, str] | None = None) -> dict[str, Any]:
    """Run ``pedacito ask TASK --apply`` in ``root`` (argv-only, shell=False).

    The budget is forwarded as ``--max-cost`` / ``--max-minutes`` so the child
    enforces the same cap. The parent enforces the exact wall-clock deadline
    (fractional minutes preserved, e.g. ``0.5`` -> ``30.0`` seconds) and kills
    the whole process tree on expiry. Returns a JSON-safe dict with a redacted
    ``output``. With ``lock_held_by_parent`` (non-git scheduler runs) the child
    runs under the parent's already-held run.lock instead of re-acquiring it.
    """
    minutes = max(0.0, float(max_minutes or 0.0))
    # Preserve exact fractional minutes (e.g. 0.5m = 30s) so both parent and
    # child enforce the same deadline (0 = no limit).
    child_minutes = f"{minutes:g}" if minutes > 0 else "0"
    child_args = ["ask", str(root), "-t", str(task),
                  "--apply", "--json",
                  "--max-cost", f"{float(max_cost_usd or 0.0):.4f}",
                  "--max-minutes", child_minutes]
    if str(mode or "auto") in ("two_phase", "interleaved"):
        child_args += ["--execution-mode", str(mode)]
    if lock_held_by_parent:
        argv = [sys.executable, "-c", _CHILD_LOCK_HELD_BOOTSTRAP, *child_args]
    else:
        argv = [sys.executable, "-m", "pedacito", *child_args]
    timeout = _deadline_seconds(minutes) if minutes > 0 else None
    env = dict(os.environ)
    if lineage_env:
        env.update({str(k): str(v) for k, v in lineage_env.items()})
    res = run_command(argv, timeout=timeout, env=env)
    if res.get("spawn_error"):
        return {"ok": False, "output": safety.redact(
                    f"subprocess failed: {res['stderr']}"),
                "cost_usd": 0.0}
    if res["timed_out"]:
        return {"ok": False, "output": safety.redact(
                    f"task exceeded its {minutes:g}-minute deadline and was "
                    "terminated"),
                "cost_usd": 0.0}
    output = str((res["stdout"] or "") + (res["stderr"] or ""))
    cost = 0.0
    try:
        payload = json.loads(res["stdout"] or "{}")
        if isinstance(payload, dict):
            cost = float(payload.get("cost_usd", 0.0) or 0.0)
    except ValueError:
        pass
    return {"ok": res["returncode"] == 0, "output": safety.redact(output),
            "cost_usd": max(0.0, cost)}


def _safe_id(spec_id: str) -> str:
    """A filesystem-safe identifier for a schedule id (used in claim/patch
    filenames)."""
    cleaned = "".join(c if c.isalnum() or c in "-_." else "-"
                      for c in str(spec_id or "sched"))
    cleaned = cleaned.strip(".-_") or "sched"
    return cleaned[:64]


def occurrence_store_dir() -> Path:
    """The durable per-user occurrence-claim store (``USER_STATE_DIR``)."""
    from . import instance_paths
    return instance_paths.user_state_dir() / "scheduler" / "occurrences"


def artifacts_dir() -> Path:
    """The scheduler artifacts directory for recoverable work-product patches."""
    from . import instance_paths
    return instance_paths.user_state_dir() / "scheduler" / "artifacts"


def _occurrence_path(spec_id: str, due: datetime) -> Path:
    return occurrence_store_dir() / (
        f"{_safe_id(spec_id)}__{due.strftime('%Y%m%d%H%M')}.json")


def claim_occurrence(spec_id: str, due: datetime) -> bool:
    """Atomically claim one occurrence ``(spec_id, due minute)`` on disk.

    Returns True when this call won the claim (and should dispatch); False when
    the occurrence is already claimed -- by this process or a previous one -- so
    a scheduler restart during the same due minute never launches a second
    billable run. The claim survives a crash (O_EXCL create) and an uncertain
    past run is never blindly replayed.
    """
    path = _occurrence_path(spec_id, due)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({
        "spec_id": str(spec_id),
        "due": due.isoformat(),
        "state": "claimed",
        "event": None,
        "ok": None,
        "cost_usd": 0.0,
        "worktree": None,
        "patch": None,
        "error": "",
        "claimed_at": time.time(),
    }, indent=2, ensure_ascii=False).encode("utf-8")
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except (FileExistsError, OSError):
        return False
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    return True


def record_occurrence(spec_id: str, due: datetime,
                      outcome: dict[str, Any] | None) -> None:
    """Persist the outcome of a claimed occurrence (idempotent, best-effort)."""
    path = _occurrence_path(spec_id, due)
    base: dict[str, Any] = {}
    try:
        base = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        pass
    outcome = outcome or {}
    record = {
        **base,
        "state": str(outcome.get("event") or base.get("state") or "claimed"),
        "event": outcome.get("event", base.get("event")),
        "ok": outcome.get("ok", base.get("ok")),
        "cost_usd": max(0.0, float(outcome.get("cost_usd", 0.0) or 0.0)),
        "worktree": outcome.get("worktree", base.get("worktree")),
        "patch": outcome.get("patch", base.get("patch")),
        "error": str(outcome.get("error", "") or ""),
        "finished_at": time.time(),
    }
    try:
        fileio.write_bytes(
            path, json.dumps(record, indent=2, ensure_ascii=False).encode("utf-8"),
            mode=0o600)
    except OSError:
        pass


def _git_worktree_diff(workdir: Path) -> bytes | None:
    """The binary patch of a worktree's uncommitted changes against HEAD.

    Untracked files are staged first (the worktree is about to be removed, so
    mutating its index is harmless) and Pedacito's own ``.pedacito/``
    bookkeeping is excluded. Returns None when there is nothing to recover or
    git is unavailable.
    """
    try:
        stage = subprocess.run(
            ["git", "-C", str(workdir), "add", "-A", "--",
             ":(exclude).pedacito", ":(exclude).pedacitoignore"],
            check=False, capture_output=True, timeout=60)
        if stage.returncode != 0:
            return None
        proc = subprocess.run(
            ["git", "-C", str(workdir), "diff", "--binary", "--cached", "HEAD"],
            check=False, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    data = proc.stdout or b""
    return data if data.strip() else None


def _save_worktree_patch(handle, session_id: str) -> Path | None:
    """Retain a recoverable ``.diff`` of a worktree's useful uncommitted work.

    Called in the guard's ``finally`` before the worktree is removed. Returns
    the exact patch path (under the scheduler artifacts dir), or None when the
    worktree held nothing useful to keep.
    """
    try:
        workdir = Path(handle.path)
        if not (workdir / ".git").exists():
            return None
        diff = _git_worktree_diff(workdir)
        if not diff:
            return None
        dest = artifacts_dir() / (
            f"{_safe_id(session_id)}-{uuid.uuid4().hex[:8]}.diff")
        dest.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(dest, diff, mode=0o600)
        return dest
    except Exception:
        return None


def _finalize(cfg, root: Path, outcome: dict[str, Any], session_id: str) -> dict[str, Any]:
    """Dispatch the run's notification and return the outcome."""
    note = notify.make_notification(outcome["event"], outcome["error"],
                                    session_id=session_id, project=root.name,
                                    cost_usd=outcome["cost_usd"])
    outcome["notify"] = notify.dispatch(cfg, note)
    return outcome


def _observed_trigger_outcome(root, task: str, *, session_id: str = "",
                              scheduled_task_id: str = "",
                              trigger_id: str = "",
                              trigger_kind: str = "scheduler",
                              mode: str = "auto",
                              max_cost_usd: float = 0.50,
                              max_minutes: float = 10.0) -> dict[str, Any]:
    """Durable observe-mode record with zero lock/sandbox/worktree side effects."""
    root = Path(root).resolve()
    tid = str(trigger_id or "").strip() or (
        f"scheduler:{scheduled_task_id or session_id}")
    record = supervision.record_observe(
        tid,
        trigger_kind=str(trigger_kind or "scheduler"),
        project=root,
        task=task,
        proposed_action=(
            f"run {trigger_kind or 'scheduled'} trigger "
            f"{scheduled_task_id or session_id}: {task}"),
        payload={
            "session_id": session_id,
            "scheduled_task_id": scheduled_task_id,
            "max_cost_usd": float(max_cost_usd or 0.0),
            "max_minutes": float(max_minutes or 0.0),
            "engine_mode": str(mode or "auto"),
            "root": str(root),
        },
    )
    return {
        "ok": True,
        "event": "observed",
        "observed": True,
        "mode": supervision.OBSERVE_MODE,
        "trigger_id": tid,
        "trigger_kind": str(trigger_kind or "scheduler"),
        "cost_usd": 0.0,
        "worktree": None,
        "patch": None,
        "error": "",
        "notify": {},
        "observe": record,
        "side_effects": 0,
    }


def run_task_guarded(cfg, root, task: str, *, max_cost_usd: float = 0.50,
                     max_minutes: float = 10.0, mode: str = "auto",
                     session_id: str = "",
                     scheduled_task_id: str = "",
                     runner: Callable[..., dict[str, Any]] | None = None,
                     trigger_mode: str | None = None,
                     trigger_id: str = "",
                     trigger_kind: str = "scheduler") -> dict[str, Any]:
    """Enforce the shared WP-4202C execution guard around one triggered run.

    The guarantees, in order: a cross-process project lock (a busy project
    returns a structured ``busy`` outcome instead of raising), the D14
    unattended OS-sandbox gate (``SandboxRefused`` propagates fail-closed), a
    fresh session worktree for git repositories, a ``RunBudget`` cost/time cap,
    ``safety.redact`` on every logged/dispatched string, and ``notify.dispatch``.

    Before a session worktree is removed, any useful uncommitted work is saved
    as a recoverable ``.diff`` artifact and linked in the result under
    ``patch``. ``runner(workdir, task, cfg, max_cost_usd=..., max_minutes=...,
    mode=...)`` does the actual work and returns a dict with at least ``ok``,
    ``output`` and ``cost_usd``; the default shells out to ``pedacito ask``.
    """
    root = Path(root).resolve()
    session_id = str(session_id or "") or f"ses_{uuid.uuid4().hex[:12]}"
    runner = runner or default_runner

    # WP-9902 Part B: Observe mode before autonomy.  Background/watch/scheduled
    # triggers default to observe: the proposed action is durably logged with
    # ZERO lock, sandbox, worktree, command or file side effects until the
    # owner explicitly promotes the trigger to active execution.
    inferred_mode = trigger_mode
    if inferred_mode is None:
        inferred_mode = ("observe"
                         if str(mode or "").strip().lower()
                         in ("observe", "observed") else "active")
    effective_trigger_mode = str(inferred_mode or "active").strip().lower()
    if effective_trigger_mode in ("observe", "observed"):
        return _observed_trigger_outcome(
            root, task, session_id=session_id,
            scheduled_task_id=scheduled_task_id, trigger_id=trigger_id,
            trigger_kind=trigger_kind, mode=mode,
            max_cost_usd=max_cost_usd, max_minutes=max_minutes)

    try:
        workspace.acquire_lock(root, session_id=session_id)
    except workspace.ProjectBusy as exc:
        # W040: a busy/locked project is a structured outcome, never an
        # exception that stalls or crashes the scheduler poller.
        return {"ok": False, "event": "busy", "cost_usd": 0.0,
                "worktree": None, "patch": None,
                "error": safety.redact(str(exc)), "notify": {}}

    handle = None
    workdir = root
    minutes = max(0.0, float(max_minutes or 0.0))
    budget = RunBudget(
        # W039: max_minutes=0 means "no time limit" consistently with
        # default_runner (which passes --max-minutes 0 and no parent timeout).
        deadline_monotonic=(time.monotonic() + minutes * 60.0
                            if minutes > 0 else None),
        max_cost_usd=max(0.0, float(max_cost_usd or 0.0)),
    )
    outcome: dict[str, Any] = {
        "ok": False, "event": "failed", "cost_usd": 0.0,
        "worktree": None, "patch": None, "error": "",
    }
    from . import session_ctx as _sctx0
    # WP-9306 §3: scheduled retries inherit the root economy execution state
    # (same root allowances; never a fresh budget). Across a restart the
    # durable to_dict/from_dict snapshot restores the same root identity and
    # counters. Opt-in: inert without cfg._economy_execution_state.
    try:
        from .tools.navigation import inherit_economy_state
        inherit_economy_state(cfg, cfg)
    except Exception:
        pass
    session_ctx_obj = _sctx0.SessionContext(
        session_id=str(session_id), root=root, cfg=cfg, mode="subagent")
    existing_root = str(getattr(cfg, "_root_task_id", "") or "").strip()
    root_task_id = existing_root or f"sched_{_safe_id(scheduled_task_id or session_id)}"
    lineage_env = {
        "PEDACITO_USAGE_ROOT_TASK_ID": root_task_id,
        "PEDACITO_USAGE_SESSION_ID": str(session_id),
        "PEDACITO_USAGE_SCHEDULED_TASK_ID": str(scheduled_task_id or ""),
        "PEDACITO_USAGE_ACTOR": "scheduler",
        "PEDACITO_USAGE_ROLE": "scheduled",
        "PEDACITO_USAGE_CAMPAIGN_ID": str(getattr(cfg, "_campaign_id", "") or ""),
    }
    # WP-9621 B: scheduled workers inherit the durable lineage identity but
    # never cutover policy-write rights.  The machine surfaces read this
    # fail-closed posture (and the lineage env above) and present a delegated
    # authority, which the frozen core refuses.
    try:
        cfg._cutover_delegated = True
    except Exception:
        pass
    try:
        sandbox.enforce_unattended_gate(cfg, background=True)
        is_git = _is_git_repo(root)
        if is_git:
            handle = worktree.create_session_worktree(
                root, "task", session_id=session_id, dirty_policy="refuse")
            workdir = handle.path
            outcome["worktree"] = str(workdir)
        budget.check()
        runner_kwargs = dict(
            max_cost_usd=float(max_cost_usd),
            max_minutes=float(max_minutes), mode=str(mode))
        if not is_git and runner is default_runner:
            # Parent holds the project run.lock for the whole run; hand that
            # ownership to the child so it never self-conflicts on run.lock.
            runner_kwargs["lock_held_by_parent"] = True
        if runner is default_runner:
            runner_kwargs["lineage_env"] = lineage_env
        from . import session_ctx as _sctx
        with _sctx.use_session(session_ctx_obj), _sctx.usage_ledger_scope(
                cfg, workdir,
                task_id=str(root_task_id or session_id or "") or None,
                session_id=str(session_id),
                parent_task_id="",
                campaign_id=str(getattr(cfg, "_campaign_id", "") or ""),
                actor="scheduler",
                role="scheduled",
                scheduled_task_id=str(scheduled_task_id or ""),
                attempt_index=1,
                **{k: v for k, v in lineage_env.items()
                   if k in ("root_task_id", "campaign_id")}):
            result = runner(workdir, str(task), cfg, **runner_kwargs)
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
            # W038: retain recoverable uncommitted work BEFORE removing the
            # worktree, and link its exact path in the run result record.
            patch = _save_worktree_patch(handle, session_id)
            if patch is not None:
                outcome["patch"] = str(patch)
            try:
                worktree.remove_session_worktree(handle, force=True)
            except Exception:
                pass
        workspace.release_lock(root)

    return _finalize(cfg, root, outcome, session_id)


def run_due(spec: ScheduleSpec, cfg, now: datetime, *, runner=None,
            session_id: str = "",
            trigger_mode: str | None = None,
            mode: str | None = None,
            observe: bool = False) -> dict[str, Any]:
    """Run one schedule's task now, guarded (``pdc schedule run-once``).

    Background/scheduled triggers default to Observe mode (durable log only,
    zero side effects).  An explicit on-demand ``run-once`` caller passes
    ``trigger_mode="active"``; the owner's durable promotion overrides the
    observe default too.
    """
    tid = f"scheduler:{spec.id or ''}"
    effective_mode = trigger_mode
    if effective_mode is None and mode in ("observe", "active"):
        effective_mode = mode
    if observe:
        effective_mode = "observe"
    if effective_mode is None:
        effective_mode = supervision.trigger_mode(tid, kind="scheduler")
    effective = str(effective_mode or supervision.OBSERVE_MODE).strip().lower()
    if effective in ("observe", "observed"):
        return _observed_trigger_outcome(
            Path(spec.project), spec.task, session_id=session_id,
            scheduled_task_id=str(spec.id or ""), trigger_id=tid,
            trigger_kind="scheduler", mode=spec.mode,
            max_cost_usd=spec.max_cost_usd, max_minutes=spec.max_minutes)
    return run_task_guarded(cfg, Path(spec.project), spec.task,
                            max_cost_usd=spec.max_cost_usd,
                            max_minutes=spec.max_minutes, mode=spec.mode,
                            session_id=session_id,
                            scheduled_task_id=str(spec.id or ""),
                            runner=runner,
                            trigger_mode=effective,
                            trigger_id=tid,
                            trigger_kind="scheduler")


def _dispatch_occurrence(spec: ScheduleSpec, cfg, now: datetime,
                         runner, due: datetime,
                         trigger_mode: str | None = None) -> None:
    """Run one claimed occurrence on its worker thread and persist the outcome.

    The session id is unique per (schedule, due minute) so two overlapping
    occurrences of the SAME project do not re-enter one lock: the later one
    surfaces as a structured ``busy`` outcome.
    """
    session_id = f"{spec.id}__{due.strftime('%Y%m%d%H%M')}"
    try:
        if trigger_mode is None:
            outcome = run_due(spec, cfg, now, runner=runner,
                              session_id=session_id)
        else:
            outcome = run_due(spec, cfg, now, runner=runner,
                              session_id=session_id,
                              trigger_mode=trigger_mode)
    except Exception as exc:  # noqa: BLE001 - never let a worker crash the poller
        outcome = {"event": "failed", "ok": False, "cost_usd": 0.0,
                   "error": safety.redact(str(exc))}
    record_occurrence(spec.id, due, outcome or {})


# W036: policy for due minutes skipped while the poller was paused/suspended.
# Each omitted due minute is recorded durably as a structured `missed`
# occurrence (never blindly replayed as a billable run); the backfill is
# bounded to the most recent 24 hours per pause so a long host suspend cannot
# flood the occurrence store.
MISSED_POLICY = "record"
_MAX_MISSED_BACKFILL_MINUTES = 24 * 60


def _record_missed_due_occurrences(spec: ScheduleSpec, after_due: datetime,
                                   before_due: datetime) -> int:
    """Record every cron-matching minute in ``(after_due, before_due)`` that
    was skipped across a poller pause as a durable `missed` occurrence.

    Existing claims/outcomes are never overwritten (`claim_occurrence` is
    atomic), and missed minutes are NOT dispatched late."""
    if before_due <= after_due:
        return 0
    start = after_due + timedelta(minutes=1)
    end = before_due - timedelta(minutes=1)
    if start > end:
        return 0
    if (end - start).total_seconds() // 60 + 1 > _MAX_MISSED_BACKFILL_MINUTES:
        start = end - timedelta(minutes=_MAX_MISSED_BACKFILL_MINUTES - 1)
    missed = 0
    cur = start
    while cur <= end:
        try:
            matches = cron_matches(spec.cron, cur)
        except ValueError:
            break
        if matches and claim_occurrence(spec.id, cur):
            record_occurrence(spec.id, cur, {
                "event": "missed", "ok": False, "cost_usd": 0.0,
                "worktree": None, "patch": None,
                "error": ("missed due minute while the scheduler poller was "
                          "paused/suspended; not replayed (MISSED_POLICY=record)"),
            })
            missed += 1
        cur += timedelta(minutes=1)
    return missed


def run_scheduler(cfg, *, runner=None, poll_seconds: float = 15.0,
                  stop: Callable[[], bool] | None = None,
                  _now: Callable[[], datetime] = datetime.now,
                  _sleep: Callable[[float], None] = time.sleep,
                  trigger_mode: str | None = None,
                  mode: str | None = None) -> dict[str, int]:
    """Run due schedules until ``stop()`` is true (``pdc schedule start``).

    Each due occurrence is claimed durably on disk (so a restart during the
    same due minute never fires it twice) and dispatched on a worker thread so
    a long job never blocks the poller or drops a later occurrence. A busy
    project yields a structured ``busy`` occurrence record and the poller keeps
    processing unrelated schedules. ``_now`` / ``_sleep`` are injectable for
    deterministic tests.
    """
    if trigger_mode is None and mode in ("observe", "active"):
        trigger_mode = mode
    dispatched = 0
    missed = 0
    last_due: datetime | None = None
    workers: list[threading.Thread] = []
    while not (stop is not None and stop()):
        now = _now()
        due = now.replace(second=0, microsecond=0)
        specs = load_schedules()
        # W036: if the poller slept/suspended across one or more due minutes,
        # durably record those skipped occurrences per MISSED_POLICY instead
        # of silently forgetting them (no blind late replay).
        if last_due is not None and due > last_due:
            for spec in specs:
                if spec.enabled:
                    missed += _record_missed_due_occurrences(
                        spec, last_due, due)
        if last_due is None or due > last_due:
            last_due = due
        for spec in specs:
            if not spec.enabled:
                continue
            if not cron_matches(spec.cron, now):
                continue
            if not claim_occurrence(spec.id, due):
                continue
            effective_trigger_mode = trigger_mode
            if effective_trigger_mode is None:
                # An explicitly injected runner is the explicit dispatch path
                # (legacy callers/tests); background schedulers default to
                # observe through run_due/supervision promotion.
                effective_trigger_mode = (
                    "active" if runner is not None else "observe")
            worker = threading.Thread(
                target=_dispatch_occurrence,
                args=(spec, cfg, now, runner, due, effective_trigger_mode),
                name=f"scheduler-{_safe_id(spec.id)}", daemon=True)
            worker.start()
            workers.append(worker)
            dispatched += 1
        workers = [w for w in workers if w.is_alive()]
        _sleep(float(poll_seconds))
    # Let in-flight runs finish recording their outcomes before returning.
    for worker in workers:
        worker.join()
    result = {"ran": dispatched}
    if missed:
        result["missed"] = missed
    return result
