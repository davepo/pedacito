"""Crash-proof campaign journal, self-hosting guard and post-WP pipeline
(WP-8403).

A *campaign journal* is Pedacito's durable record of one :class:`CampaignPlan`
and its live execution state. It lives at
``<project_root>/.pedacito/campaigns/<campaign_id>.json`` and is written with a
temp-file + :func:`os.replace` swap under a cross-process advisory lock, so a
crash, OS sleep, network blip, provider 429/500 cooldown or local GPU OOM can
never leave a half-written (corrupt) journal behind.

The module is deliberately import-light: :mod:`pedacito.campaign`,
:mod:`pedacito.journal`, :mod:`pedacito.security`, :mod:`pedacito.pr_watch` and
:mod:`pedacito.ci_workflows` are imported lazily inside functions so
``import pedacito`` cold startup is unaffected.

High-level use::

    journal = CampaignJournal(project_root, plan.campaign_id, plan=plan)
    journal.save()

    runner = CampaignRunner(plan, journal_hook=make_journal_hook(journal),
                            event_callback=make_journal_event_callback(journal))
    runner.run()

    # After a crash, restart safely:
    journal = load_campaign_journal(project_root, campaign_id)
    prepare_resume(journal)

Safety invariants:

* Every persisted string is scrubbed through Pedacito's canonical union secret
  scrubber (:func:`pedacito.safety.scrub`) before it reaches disk.
* :func:`prepare_resume` never re-runs an ``applied`` work package; it only
  recovers WPs left ``running`` by a crash (back to ``pending``, keeping the
  last green checkpoint, or rolled back when dirty).
* :func:`check_self_hosting_safety` blocks an editable in-place self-targeting
  campaign by default, so a mid-campaign syntax edit cannot crash the running
  orchestrator.
* :class:`PostCampaignPipeline` **never** pushes or merges to ``main``/
  ``master``: :class:`HandoffReport.auto_merged_to_main` is always ``False``.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:  # pragma: no cover - type checking only
    from .campaign import CampaignPlan

__all__ = [
    "BudgetCheck",
    "CampaignJournal",
    "CampaignJournalError",
    "CampaignRunConflict",
    "campaign_run_lease",
    "HunkRevisionError",
    "RouteRejectedError",
    "StaleApprovalError",
    "diff_criteria_versions",
    "diff_plan_versions",
    "CampaignLedger",
    "HandoffReport",
    "PostCampaignPipeline",
    "ProtectedBranchError",
    "SelfHostingCheckResult",
    "SelfHostingGuardError",
    "check_self_hosting_safety",
    "current_git_branch",
    "demote_running_wps",
    "list_campaigns",
    "load_campaign_journal",
    "make_journal_event_callback",
    "make_journal_hook",
    "prepare_resume",
]

# Journal record schema version written by the current code.
JOURNAL_SCHEMA_VERSION = 1

# The ``.pedacito/campaigns`` directory (relative to a project root).
CAMPAIGNS_DIR = "campaigns"

# Branches a post-WP push / auto-merge must never land on. This is the hard
# invariant: Pedacito never auto-merges to ``main``/``master``.
PROTECTED_BRANCHES = frozenset({"main", "master"})

# Campaign-level lifecycle statuses persisted at the top of the journal.
CAMPAIGN_STATUSES = (
    "pending", "running", "paused", "cooldown", "completed", "failed",
)

# Work-package statuses that are terminal for timestamping purposes (a WP that
# reached one of these is no longer "in flight").
_TERMINAL_WP_STATUSES = frozenset(
    {"applied", "failed", "gated", "blocked", "paused"})

# CI check states/buckets that count as a failure (mirrors ``pr_watch``).
_CI_FAILURE_STATES = frozenset({
    "failure", "failed", "cancelled", "canceled", "timed_out", "timeout",
    "action_required", "startup_failure", "error", "stale",
})
_CI_FAILURE_BUCKETS = frozenset({"fail", "failing", "failed"})


# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #

class CampaignJournalError(RuntimeError):
    """Base class for campaign-journal / self-hosting / post-WP failures."""


class CampaignRunConflict(CampaignJournalError):
    """Another live `campaign run`/`resume` owns the project campaign lease.

    Carries HTTP-style ``status = 409`` semantics so CLI, TUI and GUI surfaces
    can surface an actionable conflict instead of silently queueing behind the
    other run's model lease.
    """

    status = 409
    http_status = 409
    code = "campaign_run_conflict"

    def __init__(self, detail: str, *, holder: dict | None = None):
        super().__init__(detail)
        self.detail = str(detail)
        self.holder = dict(holder or {})


class SelfHostingGuardError(CampaignJournalError):
    """An editable in-place self-targeting campaign was blocked."""


class ProtectedBranchError(CampaignJournalError):
    """A post-WP stage attempted to push or merge to ``main``/``master``."""


class RouteRejectedError(CampaignJournalError, ValueError):
    """An explicit retry named an unavailable or unauthorized route."""


class StaleApprovalError(CampaignJournalError, ValueError):
    """An approval was resolved against a superseded identity/version."""


class HunkRevisionError(CampaignJournalError, ValueError):
    """A hunk revision named a stale/unknown base revision."""


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def _now_iso() -> str:
    from datetime import datetime, timezone

    return (datetime.now(timezone.utc).isoformat(timespec="seconds")
            .replace("+00:00", "Z"))


def _iso_epoch(value: Any) -> float | None:
    """Parse an ISO-8601 UTC timestamp (as written by :func:`_now_iso`) into
    epoch seconds, or ``None`` when it is absent or unparseable.

    Never raises: a malformed timestamp simply contributes no in-flight time.
    """
    from datetime import datetime, timezone

    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def current_git_branch(project_root: Path | str) -> str:
    """The checked-out git branch at ``project_root`` (``git symbolic-ref
    --short HEAD``), or ``""`` when it is not a git repo, the HEAD is detached,
    or git is unavailable. Never raises (CAM-07)."""
    root = Path(project_root).expanduser().resolve()
    if not shutil.which("git"):
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "symbolic-ref", "--short", "HEAD"],
            shell=False, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=10, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def _campaigns_dir(project_root: Path | str) -> Path:
    from . import instance_paths
    root = Path(project_root).expanduser().resolve()
    return instance_paths.project_state_dir(root) / CAMPAIGNS_DIR


def _journal_path(project_root: Path | str, campaign_id: str) -> Path:
    return _campaigns_dir(project_root) / f"{campaign_id}.json"


def _safe_campaign_id(campaign_id: Any) -> str:
    """Validate a campaign id as a plain filename component (no traversal)."""
    import re

    text = str(campaign_id or "").strip()
    if not text:
        raise CampaignJournalError("a campaign journal needs a campaign_id")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", text):
        raise CampaignJournalError(
            f"unsafe campaign_id {campaign_id!r}: use only "
            "[A-Za-z0-9._-] characters")
    if text in (".", ".."):
        raise CampaignJournalError(f"unsafe campaign_id {campaign_id!r}")
    return text


def _coerce_status(value: Any, allowed: tuple[str, ...], default: str) -> str:
    text = str(value or default).strip().lower()
    return text if text in allowed else default


def _coerce_wp_status(value: Any) -> str:
    from .campaign import WP_STATUSES

    return _coerce_status(value, WP_STATUSES, "pending")


def _coerce_root_task(value: Any) -> Any:
    """Lazily normalize a root-task record so campaign_journal stays import-light."""
    from .session_store import RootTaskRecord
    if isinstance(value, RootTaskRecord):
        return value
    return RootTaskRecord.from_dict(value)


def _scrub_obj(value: Any) -> Any:
    """Recursively scrub every string (keys AND values) through the canonical
    union secret scrubber before anything is persisted."""
    from . import safety

    if isinstance(value, str):
        # The journal stores local state (project root, WPs, checkpoints) that
        # must round-trip; only secrets are masked, never absolute paths.
        return safety.scrub(value, redact_paths=False)
    if isinstance(value, dict):
        return {safety.scrub(str(k), redact_paths=False): _scrub_obj(v)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_obj(v) for v in value]
    return value


def _bounded(text: Any, limit: int = 4000) -> str:
    body = str(text or "")
    if len(body) <= limit:
        return body
    head = limit // 3
    return body[:head] + "\n[... truncated ...]\n" + body[-(limit - head):]


def _is_within(path: Path, parent: Path) -> bool:
    """True when `path` is equal to or inside `parent` (no exception)."""
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _normalize_branch_name(side: Any) -> str:
    """Normalize one side of a refspec to a bare branch name (``""`` if blank).

    Strips a leading ``+``, the ``refs/heads/`` prefix, the
    ``refs/remotes/<remote>/`` prefix, and the ``origin/`` prefix so both
    ``main`` and ``origin/main`` / ``refs/heads/main`` compare equal.
    """
    text = str(side or "").strip()
    if not text:
        return ""
    text = text.lstrip("+").strip()
    if text.startswith("refs/heads/"):
        text = text[len("refs/heads/"):]
    elif text.startswith("refs/remotes/"):
        rest = text[len("refs/remotes/"):]
        text = rest.split("/", 1)[1] if "/" in rest else rest
    if text.startswith("origin/"):
        text = text[len("origin/"):]
    return text.strip()


def _assert_not_protected(branch: Any) -> None:
    """Raise :class:`ProtectedBranchError` when a branch/refspec targets a
    protected branch (``main``/``master``), after refspec normalization.

    Rejects empty/whitespace-only names, splits refspecs on ``:`` (so
    ``HEAD:main``, ``main:main`` and ``+feature:refs/heads/main`` are caught on
    either side), and compares each normalized side against ``PROTECTED_BRANCHES``.
    """
    raw = str(branch or "")
    if not raw.strip():
        raise ProtectedBranchError(
            "refusing to push: empty branch/refspec name")
    for side in raw.split(":"):
        name = _normalize_branch_name(side)
        if not name:
            continue
        if name.lower() in PROTECTED_BRANCHES:
            raise ProtectedBranchError(
                f"refusing to push to protected branch {side!r}: Pedacito "
                "never auto-merges to main/master; push to a dev branch and "
                "open a PR for manual review")


def _lock_acquire(fh) -> bool:
    """Acquire an exclusive advisory lock on `fh`; ``False`` when unsupported.

    POSIX uses ``fcntl.flock``; Windows uses ``msvcrt.locking`` (``LK_NBLCK``)
    on the first byte with a bounded retry loop against transient file-lock /
    antivirus races. Returns ``False`` only when neither module is available.
    """
    try:
        import fcntl  # type: ignore[import-not-found]
    except ImportError:
        fcntl = None
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        return True

    try:
        import msvcrt  # type: ignore[import-not-found]
    except ImportError:
        return False
    lock_mode = getattr(msvcrt, "LK_NBLCK", msvcrt.LK_LOCK)
    deadline = time.time() + 5.0
    while True:
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), lock_mode, 1)
            return True
        except OSError:
            if time.time() >= deadline:
                return False
            time.sleep(0.02)


def _lock_release(fh) -> None:
    """Release an advisory lock previously taken by :func:`_lock_acquire`."""
    try:
        import fcntl  # type: ignore[import-not-found]
    except ImportError:
        fcntl = None
    if fcntl is not None:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        return
    try:
        import msvcrt  # type: ignore[import-not-found]
    except ImportError:
        return
    try:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


def _run_lease_path(project_root: Path | str) -> Path:
    """Per-project campaign execution lease (hidden so listings ignore it)."""
    return _campaigns_dir(project_root) / ".run.lease"


def _lease_try_lock(fh) -> bool:
    """Try to take a non-blocking exclusive advisory lock on `fh`.

    Returns ``True`` on success and ``False`` when another holder owns it.
    """
    try:
        import fcntl  # type: ignore[import-not-found]
    except ImportError:
        fcntl = None
    if fcntl is not None:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
    try:
        import msvcrt  # type: ignore[import-not-found]
    except ImportError:
        msvcrt = None
    if msvcrt is not None:
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(),
                           getattr(msvcrt, "LK_NBLCK", msvcrt.LK_LOCK), 1)
            return True
        except OSError:
            return False
    # Last-resort fallback: create an exclusive sibling marker. Released by
    # the context manager below.
    marker = Path(str(getattr(fh, "name", "")) + ".held")
    try:
        fd = os.open(str(marker), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    except OSError:
        return False
    os.close(fd)
    return True


def _lease_unlock(fh) -> None:
    try:
        import fcntl  # type: ignore[import-not-found]
    except ImportError:
        fcntl = None
    if fcntl is not None:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        return
    try:
        import msvcrt  # type: ignore[import-not-found]
    except ImportError:
        msvcrt = None
    if msvcrt is not None:
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    try:
        Path(str(getattr(fh, "name", "")) + ".held").unlink()
    except OSError:
        pass


def _read_lease_holder(fh) -> dict:
    try:
        fh.seek(0)
        raw = fh.read(4096).decode("utf-8", errors="replace").strip()
        data = json.loads(raw) if raw else {}
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


@contextmanager
def campaign_run_lease(project_root: Path | str, campaign_id: str):
    """Exclusive cross-process lease for executing a campaign in `project_root`.

    Serialises *whole campaign runs*: a concurrent run/resume fails fast with
    :class:`CampaignRunConflict` (409 semantics) naming the active holder and
    how to proceed, instead of silently waiting behind the other run's model
    lease. Work-package mutex serialisation inside a run is unchanged.
    """
    cid = _safe_campaign_id(campaign_id)
    path = _run_lease_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+b")
    try:
        # Guarantee at least one byte for msvcrt and for readers.
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()
        if not _lease_try_lock(fh):
            holder = _read_lease_holder(fh)
            who = ""
            if holder.get("pid"):
                who = f" (campaign {holder.get('campaign_id') or '?'}, " \
                      f"pid {holder.get('pid')})"
            detail = (
                "409 conflict: a campaign run is already active for this "
                f"project{who}; wait for it to finish or stop it before "
                "retrying, then re-run `pdc campaign resume`")
            raise CampaignRunConflict(detail, holder=holder)
        payload = {
            "version": 1,
            "pid": os.getpid(),
            "campaign_id": cid,
            "acquired_at": time.time(),
        }
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps(payload).encode("utf-8"))
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        except OSError:
            pass
        try:
            yield payload
        finally:
            _lease_unlock(fh)
    finally:
        try:
            fh.close()
        except OSError:
            pass


@contextmanager
def _journal_file_lock(project_root: Path | str):
    """A cross-process advisory lock for the campaigns directory.

    POSIX locks with ``fcntl.flock``; Windows locks the first byte with
    ``msvcrt.locking`` and a bounded retry. This is a dedicated lock file,
    separate from the project ``run.lock``, so journal writes never contend
    with live campaign execution.
    """
    lock_dir = _campaigns_dir(project_root)
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / ".lock"
    with open(lock_path, "a+b") as fh:
        # Guarantee at least one byte for msvcrt to lock.
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()
        _lock_acquire(fh)
        try:
            yield
        finally:
            _lock_release(fh)


def _os_replace(src: str, dst: Path, attempts: int = 5,
                delay: float = 0.02) -> None:
    """``os.replace`` with a bounded retry on ``PermissionError`` (transient
    Windows file-lock / antivirus races on the destination)."""
    last: BaseException | None = None
    for attempt in range(max(1, int(attempts))):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:  # noqa: PERF203 - retry is intended
            last = exc
            if attempt == max(1, int(attempts)) - 1:
                break
            time.sleep(delay)
    if last is not None:
        raise last


def _atomic_write_json(path: Path, data: Any) -> None:
    """Write `data` as pretty JSON via temp-file + ``os.replace`` + fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                               dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=True, indent=2, default=str)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        _os_replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _empty_wp_record(wp_id: str) -> dict[str, Any]:
    return {
        "wp_id": wp_id,
        "status": "pending",
        "checkpoint_id": None,
        "ratchet_id": None,
        "session_branch_id": None,
        "worktree_path": None,
        "worktree_branch": None,
        "failed_candidate_ref": None,
        "repair_attempts": 0,
        "escalated": False,
        "started_at": None,
        "finished_at": None,
        "error": None,
        "gate_decision": None,
    }


def _wp_data(wp: Any, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """The full per-WP record fields extracted from a ``WorkPackage`` or dict."""
    existing = existing or {}
    if isinstance(wp, dict):
        micro = wp.get("micro_facts") or {}
        wid = str(wp.get("wp_id") or wp.get("id") or "")
        data = {
            "wp_id": wid,
            "status": _coerce_wp_status(wp.get("status")),
            "checkpoint_id": wp.get("checkpoint_id") or None,
            "ratchet_id": wp.get("ratchet_id") or None,
            "session_branch_id": wp.get("session_branch_id") or None,
            "worktree_path": wp.get("worktree_path") or None,
            "worktree_branch": wp.get("worktree_branch") or None,
            "failed_candidate_ref": (wp.get("failed_candidate_ref")
                                     or micro.get("failed_candidate_ref")
                                     or existing.get("failed_candidate_ref")),
            "repair_attempts": int(wp.get("repair_attempts") or 0),
            "escalated": bool(wp.get("escalated") or False),
            "error": wp.get("error") or None,
            "gate_decision": (micro.get("gate_decision")
                              if isinstance(micro, dict) else None)
            or existing.get("gate_decision"),
        }
        return data
    micro = getattr(wp, "micro_facts", None) or {}
    wid = str(getattr(wp, "wp_id", "") or "")
    return {
        "wp_id": wid,
        "status": _coerce_wp_status(getattr(wp, "status", None)),
        "checkpoint_id": getattr(wp, "checkpoint_id", None) or None,
        "ratchet_id": getattr(wp, "ratchet_id", None) or None,
        "session_branch_id": getattr(wp, "session_branch_id", None) or None,
        "worktree_path": getattr(wp, "worktree_path", None) or None,
        "worktree_branch": getattr(wp, "worktree_branch", None) or None,
        "failed_candidate_ref": (
            getattr(wp, "failed_candidate_ref", None)
            or micro.get("failed_candidate_ref")
            or existing.get("failed_candidate_ref")),
        "repair_attempts": int(getattr(wp, "repair_attempts", 0) or 0),
        "escalated": bool(getattr(wp, "escalated", False) or False),
        "error": getattr(wp, "error", None) or None,
        "gate_decision": (micro.get("gate_decision")
                          if isinstance(micro, dict) else None)
        or existing.get("gate_decision"),
    }


# --------------------------------------------------------------------------- #
# WP-9316 (Slice 16B): versioned state helpers (criteria, plan, hunks)
# --------------------------------------------------------------------------- #

class _VersionList(list):
    """A list that is also callable (``journal.plan_versions()``)."""

    def __call__(self):
        import copy as _copy
        return [_copy.deepcopy(v) for v in self]


class _RevisionResult(dict):
    @property
    def ok(self) -> bool:
        return bool(self.get("ok"))

    def __bool__(self) -> bool:
        return self.ok


def _state_digest(value: Any) -> str:
    import hashlib as _hashlib
    blob = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return _hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _norm_criteria(value: Any) -> list[Any]:
    import copy as _copy
    if value is None:
        return []
    if isinstance(value, (str, dict)):
        value = [value]
    out: list[Any] = []
    for idx, item in enumerate(value, 1):
        if isinstance(item, dict):
            row = _copy.deepcopy(item)
            text = (row.get("text") or row.get("criterion")
                    or row.get("description") or row.get("name")
                    or row.get("requirement") or "")
            row.setdefault("text", str(text or ""))
            row.setdefault("id", row.get("req_id")
                           or row.get("requirement_id") or f"C{idx}")
            out.append(row)
        else:
            text = str(item or "").strip()
            if text:
                out.append(text)
    return out


def _criterion_text(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("text") or item.get("criterion")
                   or item.get("description") or item.get("name")
                   or item.get("requirement") or "").strip()
    return str(item or "").strip()


def _criterion_id(item: Any, idx: int = 0) -> str:
    if isinstance(item, dict):
        for key in ("id", "req_id", "requirement_id", "key", "name"):
            if item.get(key) not in (None, ""):
                return f"{key}:{item.get(key)}"
    text = _criterion_text(item)
    return "text:" + text if text else f"idx:{idx}"


def diff_criteria_versions(old: Any, new: Any) -> dict[str, Any]:
    import copy as _copy
    import difflib
    old_n = _norm_criteria(old)
    new_n = _norm_criteria(new)
    old_map = {_criterion_id(v, i): v for i, v in enumerate(old_n, 1)}
    new_map = {_criterion_id(v, i): v for i, v in enumerate(new_n, 1)}
    added = [new_map[k] for k in new_map if k not in old_map]
    removed = [old_map[k] for k in old_map if k not in new_map]
    changed = []
    unchanged = []
    for key, val in new_map.items():
        if key not in old_map:
            continue
        if old_map[key] != val:
            changed.append({"id": key, "old": _copy.deepcopy(old_map[key]),
                            "new": _copy.deepcopy(val),
                            "old_text": _criterion_text(old_map[key]),
                            "new_text": _criterion_text(val)})
        else:
            unchanged.append(_copy.deepcopy(val))
    diff = "".join(difflib.unified_diff(
        [f"- {_criterion_text(old_map[k])}\n" for k in old_map],
        [f"+ {_criterion_text(new_map[k])}\n" for k in new_map],
        fromfile="criteria-old", tofile="criteria-new"))
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged": unchanged,
        "diff": diff,
        "unified_diff": diff,
        "changed_any": bool(added or removed or changed),
        "old_digest": _state_digest(old_n),
        "new_digest": _state_digest(new_n),
    }


def _plan_payload(plan: Any) -> dict[str, Any]:
    import copy as _copy
    if plan is None:
        return {}
    if hasattr(plan, "to_dict") and callable(plan.to_dict):
        return _copy.deepcopy(plan.to_dict())
    if isinstance(plan, dict):
        return _copy.deepcopy(plan)
    return {}


def diff_plan_versions(old_plan: Any, new_plan: Any) -> dict[str, Any]:
    """Structured + unified diff between two plan versions (dict or plan)."""
    import copy as _copy
    import difflib
    old = _plan_payload(old_plan)
    new = _plan_payload(new_plan)
    old_wps = {str(w.get("wp_id") or w.get("id") or ""): w
               for w in (old.get("work_packages") or [])
               if isinstance(w, dict)}
    new_wps = {str(w.get("wp_id") or w.get("id") or ""): w
               for w in (new.get("work_packages") or [])
               if isinstance(w, dict)}
    added = [new_wps[k] for k in new_wps if k not in old_wps]
    removed = [old_wps[k] for k in old_wps if k not in new_wps]
    changed_wps: dict[str, dict[str, Any]] = {}
    changes: list[dict[str, Any]] = []
    for wid, wp_new in new_wps.items():
        if wid not in old_wps:
            continue
        wp_old = old_wps[wid]
        fields = {}
        for key in sorted(set(wp_old) | set(wp_new)):
            if wp_old.get(key) != wp_new.get(key):
                fields[key] = {"old": _copy.deepcopy(wp_old.get(key)),
                               "new": _copy.deepcopy(wp_new.get(key))}
        if fields:
            changed_wps[wid] = fields
            changes.append({"kind": "wp_changed", "wp_id": wid,
                            "fields": fields})
    for wp in added:
        changes.append({"kind": "wp_added",
                        "wp_id": str(wp.get("wp_id") or wp.get("id") or "")})
    for wp in removed:
        changes.append({"kind": "wp_removed",
                        "wp_id": str(wp.get("wp_id") or wp.get("id") or "")})
    top_changed = {}
    for key in ("goal", "is_git", "use_worktrees", "approved", "max_cost",
                "max_minutes", "mutex_locks", "metadata", "thinking_policy"):
        if old.get(key) != new.get(key):
            top_changed[key] = {"old": _copy.deepcopy(old.get(key)),
                                "new": _copy.deepcopy(new.get(key))}
            changes.append({"kind": "plan_changed", "field": key,
                            "old": _copy.deepcopy(old.get(key)),
                            "new": _copy.deepcopy(new.get(key))})
    old_lines = [ln + "\n" for ln in json.dumps(
        old, sort_keys=True, ensure_ascii=False, indent=2, default=str
    ).splitlines()]
    new_lines = [ln + "\n" for ln in json.dumps(
        new, sort_keys=True, ensure_ascii=False, indent=2, default=str
    ).splitlines()]
    diff = "".join(difflib.unified_diff(
        old_lines, new_lines, fromfile="plan-old", tofile="plan-new"))
    return {
        "added_wps": [str(w.get("wp_id") or w.get("id") or "")
                      for w in added],
        "removed_wps": [str(w.get("wp_id") or w.get("id") or "")
                        for w in removed],
        "changed_wps": changed_wps,
        "added": added,
        "removed": removed,
        "top_level_changes": top_changed,
        "changes": changes,
        "goal_changed": old.get("goal") != new.get("goal"),
        "changed": bool(changes or old != new),
        "changed_any": bool(changes or old != new),
        "diff": diff,
        "unified_diff": diff,
        "old_digest": _state_digest(old),
        "new_digest": _state_digest(new),
    }


# --------------------------------------------------------------------------- #
# ledger + budget
# --------------------------------------------------------------------------- #

@dataclass
class CampaignLedger:
    """Cumulative spend & telemetry for one campaign."""

    tokens_in: int = 0
    tokens_out: int = 0
    cached_tokens: int = 0
    cost_usd: float = 0.0
    elapsed_seconds: float = 0.0
    max_cost: float | None = None
    max_minutes: float | None = None
    cooldown_until: float = 0.0       # epoch seconds for 429/500 backoff
    resume_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tokens_in": int(self.tokens_in),
            "tokens_out": int(self.tokens_out),
            "cached_tokens": int(self.cached_tokens),
            "cost_usd": float(self.cost_usd),
            "elapsed_seconds": float(self.elapsed_seconds),
            "max_cost": self.max_cost,
            "max_minutes": self.max_minutes,
            "cooldown_until": float(self.cooldown_until),
            "resume_reason": str(self.resume_reason),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "CampaignLedger":
        data = data or {}
        if not isinstance(data, dict):
            data = {}
        return cls(
            tokens_in=int(data.get("tokens_in") or 0),
            tokens_out=int(data.get("tokens_out") or 0),
            cached_tokens=int(data.get("cached_tokens") or 0),
            cost_usd=float(data.get("cost_usd") or 0.0),
            elapsed_seconds=float(data.get("elapsed_seconds") or 0.0),
            max_cost=data.get("max_cost"),
            max_minutes=data.get("max_minutes"),
            cooldown_until=float(data.get("cooldown_until") or 0.0),
            resume_reason=str(data.get("resume_reason") or ""),
        )


@dataclass(frozen=True)
class BudgetCheck:
    """The outcome of :meth:`CampaignJournal.check_budget`."""

    ok: bool
    exceeded: bool
    reason: str = ""


# --------------------------------------------------------------------------- #
# CampaignJournal
# --------------------------------------------------------------------------- #

class CampaignJournal:
    """Durable, crash-proof record of one campaign's plan and execution state.

    Persists the full campaign state to
    ``<project_root>/.pedacito/campaigns/<campaign_id>.json`` with atomic
    temp-file + ``os.replace`` writes and cross-process locking.
    """

    def __init__(
        self,
        project_root: Path | str,
        campaign_id: str,
        *,
        plan: "CampaignPlan | None" = None,
        status: str = "pending",
        created_at: str = "",
        updated_at: str = "",
        ledger: CampaignLedger | None = None,
        wp_records: dict[str, dict[str, Any]] | None = None,
        takeover_wp_id: str = "",
        root_task: Any = None,
        control: dict[str, Any] | None = None,
        plan_versions: Any = None,
        criteria: Any = None,
        criteria_versions: Any = None,
        criteria_version: int = 0,
        plan_version: int = 0,
        attempts: Any = None,
        hunks: Any = None,
    ) -> None:
        self.project_root = Path(project_root).expanduser().resolve()
        self.campaign_id = _safe_campaign_id(campaign_id)
        self.plan = plan
        self.status = _coerce_status(status, CAMPAIGN_STATUSES, "pending")
        self.created_at = created_at or _now_iso()
        self.updated_at = updated_at or self.created_at
        self.ledger = ledger or CampaignLedger()
        self.takeover_wp_id = str(takeover_wp_id or "")
        self.wp_records: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in (wp_records or {}).items()}
        self.root_task = _coerce_root_task(root_task)
        if not self.root_task.root_task_id:
            self.root_task.root_task_id = self.campaign_id
        # WP-9316: durable log of serialized control commands (steer/pause/
        # resume/cancel/queue_next) and their outcomes, keyed by command_id so a
        # duplicate ack survives a restart. Stored as plain dicts.
        self.control: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in (control or {}).items()
            if isinstance(v, dict)}
        # WP-9316 (Slice 16B): versioned plan/criteria state, attempts and
        # append-only hunk revisions all live behind the same journal contract.
        self.plan_versions: _VersionList = _VersionList()
        if criteria is None and self.plan is not None:
            meta = getattr(self.plan, "metadata", None) or {}
            criteria = (getattr(self.plan, "criteria", None)
                        or (meta.get("criteria") if isinstance(meta, dict)
                            else None)
                        or (meta.get("acceptance_criteria")
                            if isinstance(meta, dict) else None))
        self.criteria: list[Any] = _norm_criteria(criteria)
        self.criteria_versions: _VersionList = _VersionList()
        self.criteria_version: int = 0
        self.plan_version: int = 0
        self.attempts: list[dict[str, Any]] = []
        self.hunks: dict[str, list[dict[str, Any]]] = {}
        if isinstance(plan_versions, (list, tuple)) and plan_versions:
            for entry in plan_versions:
                if isinstance(entry, dict):
                    self.plan_versions.append(dict(entry))
            if self.plan_versions:
                self.plan_version = max(
                    int(v.get("version") or i + 1)
                    for i, v in enumerate(self.plan_versions))
                last = self.plan_versions[-1]
                if self.plan is None and isinstance(
                        last.get("plan") or last.get("content"), dict):
                    raw_plan = last.get("plan") or last.get("content")
                    if raw_plan.get("campaign_id"):
                        try:
                            from .campaign import CampaignPlan
                            self.plan = CampaignPlan.from_dict(raw_plan)
                        except Exception:  # noqa: BLE001
                            pass
        elif self.plan is not None:
            self._record_plan_version(self.plan, note="initial", version=1)
        if plan_version:
            try:
                self.plan_version = max(self.plan_version, int(plan_version))
            except (TypeError, ValueError):
                pass
        if isinstance(criteria_versions, (list, tuple)) and criteria_versions:
            for entry in criteria_versions:
                if isinstance(entry, dict):
                    self.criteria_versions.append(dict(entry))
            if self.criteria_versions:
                self.criteria_version = max(
                    int(v.get("version") or i + 1)
                    for i, v in enumerate(self.criteria_versions))
                last = self.criteria_versions[-1]
                loaded = last.get("criteria", last.get("content"))
                if loaded is not None and criteria is None:
                    self.criteria = _norm_criteria(loaded)
        elif self.criteria:
            self._record_criteria_version(
                self.criteria, note="initial", version=1)
        if criteria_version:
            try:
                self.criteria_version = max(self.criteria_version,
                                            int(criteria_version))
            except (TypeError, ValueError):
                pass
        if isinstance(attempts, (list, tuple)):
            self.attempts = [dict(a) for a in attempts
                             if isinstance(a, dict)]
        if isinstance(hunks, dict):
            self.hunks = {
                str(k): [dict(r) for r in v if isinstance(r, dict)]
                for k, v in hunks.items() if isinstance(v, list)}
        self._sync_root_task_versions()
        self._sync_ledger_budget()
        self._rebuild_wp_records()

    def _sync_root_task_versions(self) -> None:
        if self.root_task is None:
            return
        self.root_task.criteria = [
            __import__("copy").deepcopy(v) for v in self.criteria]
        self.root_task.criteria_versions = [
            __import__("copy").deepcopy(v) for v in self.criteria_versions]
        self.root_task.plan_versions = [
            __import__("copy").deepcopy(v) for v in self.plan_versions]
        self.root_task.criteria_version = int(self.criteria_version or 0)
        self.root_task.plan_version = int(self.plan_version or 0)

    def _record_plan_version(self, plan: Any, *, note: str = "",
                             actor: str = "", version: int | None = None
                             ) -> dict[str, Any]:
        import copy as _copy
        payload = _plan_payload(plan)
        next_v = (int(version) if version is not None
                  else int(self.plan_version or 0) + 1)
        entry = {
            "version": next_v,
            "parent_version": max(0, next_v - 1),
            "campaign_id": str(payload.get("campaign_id")
                               or self.campaign_id),
            "plan": _copy.deepcopy(payload),
            "content": _copy.deepcopy(payload),
            "digest": _state_digest(payload),
            "note": str(note or ""),
            "actor": str(actor or ""),
            "created_at": _now_iso(),
        }
        for i, existing in enumerate(self.plan_versions):
            if int(existing.get("version") or 0) == next_v:
                self.plan_versions[i] = entry
                break
        else:
            self.plan_versions.append(entry)
        self.plan_version = max(int(self.plan_version or 0), next_v)
        self._sync_root_task_versions()
        return _copy.deepcopy(entry)

    def record_plan_version(self, plan: Any = None, *, note: str = "",
                            actor: str = "") -> dict[str, Any]:
        if plan is None:
            plan = self.plan
        return self._record_plan_version(plan, note=note, actor=actor)

    def update_plan(self, plan: Any, *, note: str = "", actor: str = "",
                    version: int | None = None) -> dict[str, Any]:
        """Adopt a changed plan and append a diffable version (history kept)."""
        self.plan = plan
        if plan is not None and hasattr(plan, "work_packages"):
            for wp in getattr(plan, "work_packages", []) or []:
                self.record_wp(wp)
            self._sync_ledger_budget()
        entry = self._record_plan_version(
            plan, note=note, actor=actor, version=version)
        self._rebuild_wp_records()
        return entry

    set_plan = update_plan
    record_plan_change = update_plan
    change_plan = update_plan

    def list_plan_versions(self) -> list[dict[str, Any]]:
        import copy as _copy
        return [_copy.deepcopy(v) for v in self.plan_versions]

    plan_history = list_plan_versions

    @property
    def current_plan_version(self) -> int:
        return int(self.plan_version or 0)

    latest_plan_version = current_plan_version

    def get_plan_version_entry(self, version: Any = None
                               ) -> dict[str, Any] | None:
        import copy as _copy
        if version is None:
            version = self.plan_version
        try:
            want = int(version)
        except (TypeError, ValueError):
            want = None
        for entry in self.plan_versions:
            if want is not None and int(entry.get("version") or 0) == want:
                return _copy.deepcopy(entry)
        return None

    def get_plan_version(self, version: Any = None) -> dict[str, Any]:
        entry = self.get_plan_version_entry(version)
        if entry is None:
            return {}
        payload = entry.get("plan", entry.get("content"))
        return dict(payload) if isinstance(payload, dict) else {}

    def plan_at_version(self, version: Any = None):
        payload = self.get_plan_version(version)
        if not payload:
            return None
        try:
            from .campaign import CampaignPlan
            return CampaignPlan.from_dict(payload)
        except Exception:  # noqa: BLE001
            return None

    def diff_plan_versions(self, from_version: Any = None,
                           to_version: Any = None, **kwargs: Any
                           ) -> dict[str, Any]:
        if "v1" in kwargs:
            from_version = kwargs["v1"]
        if "v2" in kwargs:
            to_version = kwargs["v2"]
        if from_version is None and to_version is None:
            versions = list(self.plan_versions)
            if len(versions) >= 2:
                from_version = versions[-2].get("version")
                to_version = versions[-1].get("version")
            else:
                from_version = to_version = self.plan_version
        if to_version is None:
            to_version = self.plan_version
        def _resolve(v: Any) -> Any:
            if isinstance(v, dict):
                return v.get("plan", v.get("content", v))
            if hasattr(v, "to_dict"):
                return v
            return self.get_plan_version(v)
        old = _resolve(from_version)
        new = _resolve(to_version)
        out = diff_plan_versions(old, new)
        if not isinstance(from_version, (dict, list))                 and not hasattr(from_version, "to_dict"):
            out["from_version"] = from_version
        if not isinstance(to_version, (dict, list))                 and not hasattr(to_version, "to_dict"):
            out["to_version"] = to_version
        return out

    diff_plans = diff_plan_versions
    plan_diff = diff_plan_versions

    def revert_plan(self, version: Any, *, note: str = "",
                    actor: str = "") -> dict[str, Any]:
        payload = self.get_plan_version(version)
        if not payload:
            raise CampaignJournalError(
                f"no plan version {version!r} in campaign {self.campaign_id}")
        try:
            from .campaign import CampaignPlan
            plan = CampaignPlan.from_dict(payload)
        except Exception as exc:  # noqa: BLE001
            raise CampaignJournalError(
                f"plan version {version!r} cannot be loaded: {exc}") from exc
        return self.update_plan(
            plan, note=note or f"revert to plan version {version}",
            actor=actor)

    # -- versioned criteria ------------------------------------------------
    def _record_criteria_version(self, criteria: Any, *, note: str = "",
                                 actor: str = "",
                                 version: int | None = None
                                 ) -> dict[str, Any]:
        import copy as _copy
        content = _norm_criteria(criteria)
        next_v = (int(version) if version is not None
                  else int(self.criteria_version or 0) + 1)
        entry = {
            "version": next_v,
            "parent_version": max(0, next_v - 1),
            "criteria": _copy.deepcopy(content),
            "content": _copy.deepcopy(content),
            "digest": _state_digest(content),
            "note": str(note or ""),
            "actor": str(actor or ""),
            "created_at": _now_iso(),
        }
        for i, existing in enumerate(self.criteria_versions):
            if int(existing.get("version") or 0) == next_v:
                self.criteria_versions[i] = entry
                break
        else:
            self.criteria_versions.append(entry)
        self.criteria_version = max(int(self.criteria_version or 0), next_v)
        self.criteria = _copy.deepcopy(content)
        self._sync_root_task_versions()
        return _copy.deepcopy(entry)

    def update_criteria(self, criteria: Any, *, note: str = "",
                        actor: str = "", version: int | None = None
                        ) -> dict[str, Any]:
        """Append a new criteria version; earlier versions stay diffable."""
        entry = self._record_criteria_version(
            criteria, note=note, actor=actor, version=version)
        self._sync_root_task_versions()
        return entry

    record_criteria = update_criteria
    set_criteria = update_criteria
    record_criteria_version = update_criteria
    record_criteria_change = update_criteria
    change_criteria = update_criteria

    def list_criteria_versions(self) -> list[dict[str, Any]]:
        import copy as _copy
        return [_copy.deepcopy(v) for v in self.criteria_versions]

    criteria_history = list_criteria_versions

    @property
    def current_criteria_version(self) -> int:
        return int(self.criteria_version or 0)

    latest_criteria_version = current_criteria_version

    def get_criteria_version_entry(self, version: Any = None
                                   ) -> dict[str, Any] | None:
        import copy as _copy
        if version is None:
            version = self.criteria_version
        try:
            want = int(version)
        except (TypeError, ValueError):
            want = None
        for entry in self.criteria_versions:
            if want is not None and int(entry.get("version") or 0) == want:
                return _copy.deepcopy(entry)
        return None

    def get_criteria_version(self, version: Any = None) -> list[Any]:
        import copy as _copy
        entry = self.get_criteria_version_entry(version)
        if entry is None:
            return []
        content = entry.get("criteria", entry.get("content"))
        return _copy.deepcopy(content if isinstance(content, list) else [])

    criteria_at_version = get_criteria_version

    def diff_criteria_versions(self, from_version: Any = None,
                               to_version: Any = None,
                               **kwargs: Any) -> dict[str, Any]:
        if "v1" in kwargs:
            from_version = kwargs["v1"]
        if "v2" in kwargs:
            to_version = kwargs["v2"]
        if from_version is None and to_version is None:
            versions = list(self.criteria_versions)
            if len(versions) >= 2:
                from_version = versions[-2].get("version")
                to_version = versions[-1].get("version")
            else:
                from_version = to_version = self.criteria_version
        if to_version is None:
            to_version = self.criteria_version
        def _resolve(v: Any) -> Any:
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                return v.get("criteria", v.get("content", []))
            return self.get_criteria_version(v)
        old = _resolve(from_version)
        new = _resolve(to_version)
        out = diff_criteria_versions(old, new)
        if not isinstance(from_version, (list, dict)):
            out["from_version"] = from_version
        if not isinstance(to_version, (list, dict)):
            out["to_version"] = to_version
        return out

    diff_criteria = diff_criteria_versions
    criteria_diff = diff_criteria_versions

    def revert_criteria(self, version: Any, *, note: str = "",
                        actor: str = "") -> dict[str, Any]:
        content = self.get_criteria_version(version)
        return self.update_criteria(
            content, note=note or f"revert to criteria version {version}",
            actor=actor)

    # -- explicit retries & attempt comparison -----------------------------
    def record_attempt(self, wp_id: str, *, attempt_id: Any = None,
                       model: str = "", strategy: str = "",
                       checkpoint_id: str = "", revision: Any = None,
                       status: str = "", outcome: str = "", patch: str = "",
                       hunk_revisions: Any = None,
                       metadata: dict | None = None,
                       **extra: Any) -> dict[str, Any]:
        import copy as _copy
        wid = str(wp_id or "")
        existing_numbers = [
            int(a.get("attempt_number") or 0)
            for a in self.attempts if str(a.get("wp_id") or "") == wid]
        next_number = max(existing_numbers or [0]) + 1
        aid = attempt_id if attempt_id not in (None, "") else f"{wid}#{next_number}"
        entry = {
            "attempt_id": str(aid),
            "wp_id": wid,
            "attempt_number": next_number,
            "model": str(model or ""),
            "strategy": str(strategy or ""),
            "checkpoint_id": str(checkpoint_id or ""),
            "revision": _copy.deepcopy(revision),
            "plan_version": int(self.plan_version or 0),
            "criteria_version": int(self.criteria_version or 0),
            "status": str(status or ""),
            "outcome": str(outcome or ""),
            "patch": str(patch or ""),
            "hunk_revisions": _copy.deepcopy(hunk_revisions or []),
            "metadata": dict(metadata or {}),
            "created_at": _now_iso(),
            "history_preserved": True,
        }
        entry.update(_copy.deepcopy(extra))
        self.attempts.append(entry)
        return _copy.deepcopy(entry)

    def list_attempts(self, wp_id: str = "") -> list[dict[str, Any]]:
        import copy as _copy
        wid = str(wp_id or "")
        return [_copy.deepcopy(a) for a in self.attempts
                if not wid or str(a.get("wp_id") or "") == wid]

    def _resolve_attempt(self, attempt: Any) -> dict[str, Any] | None:
        if isinstance(attempt, dict):
            return attempt
        if attempt is None:
            return None
        key = str(attempt)
        for row in self.attempts:
            if str(row.get("attempt_id") or "") == key:
                return row
        try:
            num = int(attempt)
        except (TypeError, ValueError):
            num = None
        if num is not None:
            matches = [r for r in self.attempts
                       if int(r.get("attempt_number") or 0) == num]
            if len(matches) == 1:
                return matches[0]
            if 0 <= num < len(self.attempts):
                return self.attempts[num]
        return None

    def get_attempt(self, attempt: Any) -> dict[str, Any] | None:
        import copy as _copy
        row = self._resolve_attempt(attempt)
        return _copy.deepcopy(row) if row is not None else None

    def compare_attempts(self, attempt_a: Any, attempt_b: Any
                         ) -> dict[str, Any]:
        import copy as _copy
        import difflib
        a = self._resolve_attempt(attempt_a)
        b = self._resolve_attempt(attempt_b)
        if a is None or b is None:
            missing = ("a" if a is None else "b")
            return {"ok": False, "error": f"unknown attempt {missing}",
                    "attempt_a": _copy.deepcopy(a or {}),
                    "attempt_b": _copy.deepcopy(b or {})}
        a = _copy.deepcopy(a)
        b = _copy.deepcopy(b)
        keys = sorted(set(a) | set(b))
        differences: dict[str, Any] = {}
        for key in keys:
            if key in ("created_at",):
                continue
            if a.get(key) != b.get(key):
                differences[key] = {"a": _copy.deepcopy(a.get(key)),
                                    "b": _copy.deepcopy(b.get(key))}
        old_text = str(a.get("patch") or a.get("outcome") or "")
        new_text = str(b.get("patch") or b.get("outcome") or "")
        diff = "".join(difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"attempt-{a.get('attempt_id', 'a')}",
            tofile=f"attempt-{b.get('attempt_id', 'b')}"))
        return {
            "ok": True,
            "attempt_a": a,
            "attempt_b": b,
            "a": a,
            "b": b,
            "same_model": a.get("model") == b.get("model"),
            "same_strategy": a.get("strategy") == b.get("strategy"),
            "same_checkpoint": (
                a.get("checkpoint_id") == b.get("checkpoint_id")),
            "same_outcome": a.get("outcome") == b.get("outcome"),
            "changed": bool(differences),
            "differences": differences,
            "diff": diff,
            "fields": {key: {"a": a.get(key), "b": b.get(key)}
                       for key in keys if key != "created_at"},
        }

    def retry_attempt(self, wp_id: str, *, model: str = "",
                      strategy: str = "", route: Any = None,
                      checkpoint_id: str = "", revision: Any = None,
                      available_routes: Any = None,
                      authorized_routes: Any = None,
                      unauthorized_routes: Any = None,
                      route_available: Any = None,
                      route_authorized: Any = None,
                      metadata: dict | None = None,
                      **extra: Any) -> dict[str, Any]:
        """Explicit model/strategy retry that appends a new attempt only.

        Prior attempt rows are never modified.  An unavailable or unauthorized
        route raises :class:`RouteRejectedError` (also a ``ValueError``).
        """
        from . import steering
        if not model and not strategy and route is None:
            raise RouteRejectedError(
                "explicit retry requires a model or strategy route")
        ok, reason = steering.validate_route(
            route, model=model, strategy=strategy,
            available_routes=available_routes,
            authorized_routes=authorized_routes,
            unauthorized_routes=unauthorized_routes,
            route_available=route_available,
            route_authorized=route_authorized)
        if not ok:
            raise RouteRejectedError(reason)
        wid = str(wp_id or "")
        prior = [a for a in self.attempts
                 if str(a.get("wp_id") or "") == wid]
        parent_id = str(prior[-1].get("attempt_id") or "") if prior else ""
        # build via record_attempt so the new row gets the next number, then
        # add retry provenance without touching the parent row.
        entry = self.record_attempt(
            wid, model=model, strategy=strategy,
            checkpoint_id=checkpoint_id, revision=revision,
            status="queued", metadata=metadata, **extra)
        entry["retry_of"] = parent_id
        entry["explicit"] = True
        entry["route"] = (dict(route) if isinstance(route, dict) else route)
        entry["parent_attempt_id"] = parent_id
        # update the just-appended copy in place (the only mutable entry is
        # this brand-new row; existing history was not touched)
        for i in range(len(self.attempts) - 1, -1, -1):
            if self.attempts[i].get("attempt_id") == entry["attempt_id"]:
                self.attempts[i] = entry
                break
        return entry

    retry = retry_attempt

    # -- hunk revisions ----------------------------------------------------
    def record_hunk(self, hunk_id: str, *, file: str = "",
                    before: str = "", after: str = "",
                    requirement_id: str = "",
                    metadata: dict | None = None) -> _RevisionResult:
        import copy as _copy
        hid = str(hunk_id or "").strip()
        if not hid:
            return _RevisionResult(ok=False, status="rejected",
                                   reason="missing_hunk_id")
        rows = self.hunks.setdefault(hid, [])
        if rows:
            return self.revise_hunk(
                hid, before=before, after=after, file=file,
                base_revision=len(rows), requirement_id=requirement_id,
                metadata=metadata)
        entry = {
            "hunk_id": hid,
            "revision": 1,
            "base_revision": 0,
            "file": str(file or ""),
            "before": str(before or ""),
            "after": str(after or ""),
            "original": str(before or ""),
            "revised": str(after or ""),
            "requirement_id": str(requirement_id or ""),
            "status": "recorded",
            "created_at": _now_iso(),
            "metadata": _copy.deepcopy(metadata or {}),
        }
        rows.append(entry)
        out = _RevisionResult(_copy.deepcopy(entry))
        out.update(ok=True, status="recorded")
        return out

    def revise_hunk(self, hunk_id: str, *, before: str | None = None,
                    after: str | None = None, original: str | None = None,
                    revised: str | None = None, file: str = "",
                    base_revision: int | None = None,
                    reason: str = "", requirement_id: str = "",
                    metadata: dict | None = None,
                    strict: bool = False) -> _RevisionResult:
        import copy as _copy
        hid = str(hunk_id or "").strip()
        rows = self.hunks.setdefault(hid, [])
        current = len(rows)
        if base_revision is None and current:
            base_revision = current
        if base_revision is not None:
            try:
                base = int(base_revision)
            except (TypeError, ValueError):
                out = _RevisionResult(ok=False, status="rejected",
                                      reason="malformed_hunk_revision",
                                      hunk_id=hid, current_revision=current)
                if strict:
                    raise HunkRevisionError(str(out["reason"]))
                return out
            if base != current:
                stale = base < current
                out = _RevisionResult(
                    ok=False, status="rejected",
                    reason=("stale_hunk_revision" if stale
                            else "unknown_hunk_revision"),
                    hunk_id=hid, base_revision=base, revision=current)
                if strict:
                    raise HunkRevisionError(str(out["reason"]))
                return out
        new_before = (before if before is not None
                      else original if original is not None
                      else (rows[-1].get("after", "") if rows else ""))
        new_after = (after if after is not None
                     else revised if revised is not None
                     else (rows[-1].get("after", "") if rows else ""))
        entry = {
            "hunk_id": hid,
            "revision": current + 1,
            "base_revision": current,
            "file": str(file or (rows[-1].get("file", "") if rows else "")),
            "before": str(new_before or ""),
            "after": str(new_after or ""),
            "original": str(new_before or ""),
            "revised": str(new_after or ""),
            "requirement_id": str(
                requirement_id or (rows[-1].get("requirement_id", "")
                                    if rows else "")),
            "reason": str(reason or ""),
            "status": "revised",
            "created_at": _now_iso(),
            "metadata": _copy.deepcopy(metadata or {}),
        }
        rows.append(entry)
        out = _RevisionResult(_copy.deepcopy(entry))
        out.update(ok=True, status="revised")
        return out

    record_hunk_revision = revise_hunk

    def hunk_revisions(self, hunk_id: str = "") -> list[dict[str, Any]]:
        import copy as _copy
        if hunk_id:
            return [_copy.deepcopy(r) for r in self.hunks.get(str(hunk_id), [])]
        out: list[dict[str, Any]] = []
        for rows in self.hunks.values():
            out.extend(_copy.deepcopy(r) for r in rows)
        return out

    def current_hunk_revision(self, hunk_id: str) -> int:
        return len(self.hunks.get(str(hunk_id), []))

    def get_hunk_revision(self, hunk_id: str, revision: Any = None
                          ) -> dict[str, Any] | None:
        import copy as _copy
        rows = self.hunks.get(str(hunk_id), [])
        if not rows:
            return None
        if revision is None:
            return _copy.deepcopy(rows[-1])
        try:
            want = int(revision)
        except (TypeError, ValueError):
            return None
        for row in rows:
            if int(row.get("revision") or 0) == want:
                return _copy.deepcopy(row)
        return None

    def diff_hunk_revisions(self, hunk_id: str, rev_a: Any = None,
                            rev_b: Any = None) -> dict[str, Any]:
        import copy as _copy
        import difflib
        rows = self.hunks.get(str(hunk_id), [])
        a = self.get_hunk_revision(hunk_id, rev_a) if rev_a is not None else (
            _copy.deepcopy(rows[-2]) if len(rows) >= 2 else None)
        b = self.get_hunk_revision(hunk_id, rev_b) if rev_b is not None else (
            _copy.deepcopy(rows[-1]) if rows else None)
        old_text = str((a or {}).get("after") or (a or {}).get("revised") or "")
        new_text = str((b or {}).get("after") or (b or {}).get("revised") or "")
        diff = "".join(difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"{hunk_id}@{(a or {}).get('revision', '?')}",
            tofile=f"{hunk_id}@{(b or {}).get('revision', '?')}"))
        return {
            "hunk_id": str(hunk_id),
            "a": a,
            "b": b,
            "revision_a": (a or {}).get("revision"),
            "revision_b": (b or {}).get("revision"),
            "diff": diff,
            "changed": old_text != new_text,
        }

    # -- approvals bound to current attempt / revision / versions ----------
    def request_approval(self, item: Any) -> bool:
        self._sync_root_task_versions()
        return self.root_task.request_approval(item)

    def resolve_approval(self, item_or_id: Any, decision: Any = None,
                         *, attempt_id: Any = None,
                         workspace_revision: Any = None,
                         plan_version: Any = None,
                         criteria_version: Any = None) -> bool:
        self._sync_root_task_versions()
        return self.root_task.resolve_approval(
            item_or_id, decision, attempt_id=attempt_id,
            workspace_revision=workspace_revision,
            plan_version=plan_version, criteria_version=criteria_version)

    approve = resolve_approval

    # ---------------------------------------------------------------- paths
    @property
    def path(self) -> Path:
        """The journal file path (exists conceptually even before first save)."""
        return _journal_path(self.project_root, self.campaign_id)

    # ------------------------------------------------------------- internal
    def _sync_ledger_budget(self) -> None:
        """Seed the ledger's budget caps from the plan when unset."""
        if self.plan is None:
            return
        if self.ledger.max_cost is None and self.plan.max_cost is not None:
            self.ledger.max_cost = float(self.plan.max_cost)
        if self.ledger.max_minutes is None and self.plan.max_minutes is not None:
            self.ledger.max_minutes = float(self.plan.max_minutes)

    def _rebuild_wp_records(self) -> None:
        """Ensure every plan WP has a record, preserving prior timestamps."""
        if self.plan is None:
            return
        for wp in self.plan.work_packages:
            self.record_wp(wp)

    def _find_wp(self, wp_id: str) -> Any:
        if self.plan is None:
            return None
        for wp in self.plan.work_packages:
            if str(getattr(wp, "wp_id", "") or "") == str(wp_id):
                return wp
        return None

    # ------------------------------------------------------------- records
    def sync_plan(self, plan: "CampaignPlan", *, note: str = "",
                  actor: str = "", record_version: bool = True) -> None:
        """Adopt `plan` as the live plan and refresh the per-WP records."""
        self.plan = plan
        self._sync_ledger_budget()
        self._rebuild_wp_records()
        if record_version and plan is not None:
            payload = _plan_payload(plan)
            last_digest = (self.plan_versions[-1].get("digest")
                           if self.plan_versions else "")
            if not self.plan_versions or last_digest != _state_digest(payload):
                self._record_plan_version(plan, note=note, actor=actor)

    def record_wp(self, wp: Any, *, event: str = "") -> dict[str, Any]:
        """Record one WP's current state (status, ids, timestamps) in place.

        A WP first seen ``running`` gets ``started_at``; a WP in a terminal
        status gets ``finished_at``. Timestamps already recorded are preserved.
        """
        wid = (str(getattr(wp, "wp_id", "") or "")
               if not isinstance(wp, dict)
               else str(wp.get("wp_id") or wp.get("id") or ""))
        if not wid:
            return {}
        rec = self.wp_records.setdefault(wid, _empty_wp_record(wid))
        rec.update(_wp_data(wp, rec))
        status = rec.get("status")
        if status == "running" and not rec.get("started_at"):
            rec["started_at"] = _now_iso()
        if status in _TERMINAL_WP_STATUSES and not rec.get("finished_at"):
            rec["finished_at"] = _now_iso()
        # CLI-11: timestamps are monotonic -- a WP can never finish before it
        # started (clock skew / out-of-order events clamp, never invert).
        started = rec.get("started_at")
        finished = rec.get("finished_at")
        if started and finished and str(finished) < str(started):
            rec["finished_at"] = started
        return rec

    def mark_wp_running(self, wp_id: str) -> dict[str, Any]:
        """Mark a WP ``running`` (and the campaign ``running``) and persist it
        via the journal hook/event path. Returns the record."""
        wid = str(wp_id or "")
        rec = self.wp_records.setdefault(wid, _empty_wp_record(wid))
        rec["status"] = "running"
        if not rec.get("started_at"):
            rec["started_at"] = _now_iso()
        wp = self._find_wp(wid)
        if wp is not None:
            wp.status = "running"
        if self.status == "pending":
            self.status = "running"
        return rec

    def set_failed_candidate(self, wp_id: str, ref: Any) -> None:
        """Record a failed candidate ref (repair bookkeeping) for one WP."""
        wid = str(wp_id or "")
        rec = self.wp_records.setdefault(wid, _empty_wp_record(wid))
        rec["failed_candidate_ref"] = str(ref) if ref else None

    # ------------------------------------------------------------- ledger
    def add_tokens(self, tokens_in: int = 0, tokens_out: int = 0,
                   cached_tokens: int = 0) -> None:
        self.ledger.tokens_in += max(0, int(tokens_in or 0))
        self.ledger.tokens_out += max(0, int(tokens_out or 0))
        self.ledger.cached_tokens += max(0, int(cached_tokens or 0))

    def add_cost(self, cost_usd: float) -> None:
        self.ledger.cost_usd += max(0.0, float(cost_usd or 0.0))

    def add_elapsed(self, seconds: float) -> None:
        self.ledger.elapsed_seconds += max(0.0, float(seconds or 0.0))

    def live_elapsed_seconds(self, now: float | None = None) -> float:
        """Persisted elapsed plus the in-flight wall-clock of a live campaign.

        F-07: ``elapsed_seconds`` is only persisted once a work package (or the
        whole campaign) completes, so a live ``campaign status`` / cockpit
        snapshot during an in-flight WP would otherwise read ``0.0s``. While
        the campaign is ``running``, this adds ``now - started_at`` of the
        earliest-started WP (finished WPs keep their ``started_at``, so a
        serial campaign still counts the packages that already completed). It
        is only added while the campaign is actively ``running``, so the
        completion-time :meth:`add_elapsed` is never double-counted.
        """
        base = float(self.ledger.elapsed_seconds or 0.0)
        if self.status != "running":
            return base
        started: float | None = None
        for rec in self.wp_records.values():
            epoch = _iso_epoch(rec.get("started_at"))
            if epoch is not None and (started is None or epoch < started):
                started = epoch
        if started is None:
            return base
        now = now if now is not None else time.time()
        return max(0.0, base + (now - started))

    def record_cooldown(self, retry_after_s: float, reason: str = "") -> None:
        """Record a 429/500 backoff: set ``cooldown_until`` and ``cooldown``
        status (unless the campaign already finished)."""
        self.ledger.cooldown_until = time.time() + max(0.0, float(retry_after_s or 0.0))
        self.ledger.resume_reason = str(reason or "")
        if self.status not in ("completed", "failed"):
            self.status = "cooldown"

    def clear_cooldown(self, resume_reason: str = "") -> None:
        """Clear an active cooldown and return the campaign to a resumable
        ``pending`` status."""
        self.ledger.cooldown_until = 0.0
        self.ledger.resume_reason = str(resume_reason or "")
        if self.status == "cooldown":
            self.status = "pending"

    def in_cooldown(self) -> bool:
        """True while a 429/500 backoff is still active."""
        return self.ledger.cooldown_until > time.time()

    def check_budget(self) -> BudgetCheck:
        """Enforce the budget guards, pausing cleanly when exceeded.

        Pauses (status ``paused``) when ``cost_usd >= max_cost`` or
        ``elapsed_seconds >= max_minutes * 60``, and persists the pause so a
        later resume reads it back.
        """
        reasons: list[str] = []
        if (self.ledger.max_cost is not None
                and self.ledger.cost_usd >= self.ledger.max_cost):
            reasons.append(
                f"cost ${self.ledger.cost_usd:.4f} >= max_cost "
                f"${self.ledger.max_cost:.4f}")
        if (self.ledger.max_minutes is not None
                and self.ledger.elapsed_seconds >= self.ledger.max_minutes * 60):
            reasons.append(
                f"elapsed {self.ledger.elapsed_seconds:.1f}s >= max_minutes "
                f"{self.ledger.max_minutes:.1f}m")
        if not reasons:
            return BudgetCheck(ok=True, exceeded=False)
        if self.status not in ("paused", "completed", "failed"):
            self.status = "paused"
        self.save()
        return BudgetCheck(ok=False, exceeded=True,
                           reason="; ".join(reasons))

    # ------------------------------------------------------------- root task
    def set_root_task(self, root_task: Any) -> Any:
        self.root_task = _coerce_root_task(root_task)
        if not self.root_task.root_task_id:
            self.root_task.root_task_id = self.campaign_id
        return self.root_task

    def get_root_task(self) -> Any:
        return self.root_task

    def update_root_task(self, patch: Any) -> Any:
        """Merge a root-task snapshot/event idempotently into the journal."""
        if isinstance(patch, dict) and (
                "kind" in patch or "type" in patch) and "event_id" in patch:
            self.root_task.apply_event(patch)
        else:
            self.root_task.merge(patch)
        return self.root_task

    def record_root_task_event(self, event: dict[str, Any]) -> bool:
        return bool(self.root_task.apply_event(event))

    # ------------------------------------------------- control command log
    def record_control_command(self, command: Any, result: Any) -> bool:
        """Persist one control command and its outcome (WP-9316).

        Keyed by ``command_id`` so a repeated command updates the stored
        outcome (e.g. a pending steer that later becomes applied, or a command
        marked superseded) instead of duplicating it. Accepts
        ``ControlCommand``/``ControlResult`` objects or plain dicts. Returns
        ``False`` when the command carries no id (nothing to key on).
        """
        from . import steering as _steering
        cmd = command if isinstance(command, _steering.ControlCommand) \
            else _steering.ControlCommand.from_dict(command)
        res = result if isinstance(result, _steering.ControlResult) \
            else _steering.ControlResult.from_dict(result)
        cid = str(cmd.command_id or "").strip()
        if not cid:
            return False
        self.control[cid] = {
            "command": cmd.to_dict(),
            "result": res.to_dict(),
            "seq": int(res.seq or 0),
        }
        return True

    def control_log(self) -> list[dict[str, Any]]:
        """The durable control commands, oldest-first by sequence number."""
        rows = [dict(v) for v in self.control.values()]
        rows.sort(key=lambda r: int(r.get("seq") or 0))
        return rows

    def get_control_result(self, command_id: str) -> dict[str, Any] | None:
        cid = str(command_id or "").strip()
        entry = self.control.get(cid)
        if not isinstance(entry, dict):
            return None
        res = entry.get("result")
        return dict(res) if isinstance(res, dict) else None

    # ------------------------------------------------------------- (de)serialise
    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": JOURNAL_SCHEMA_VERSION,
            "campaign_id": self.campaign_id,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "plan": self.plan.to_dict() if self.plan is not None else {},
            "wp_records": {k: dict(v) for k, v in self.wp_records.items()},
            "ledger": self.ledger.to_dict(),
            "takeover_wp_id": self.takeover_wp_id,
            "root_task": self.root_task.to_dict(),
            "control": {k: dict(v) for k, v in self.control.items()},
            "plan_versions": [dict(v) for v in self.plan_versions],
            "criteria": list(self.criteria),
            "criteria_versions": [dict(v) for v in self.criteria_versions],
            "criteria_version": int(self.criteria_version),
            "plan_version": int(self.plan_version),
            "attempts": [dict(a) for a in self.attempts],
            "hunks": {k: [dict(r) for r in v] for k, v in self.hunks.items()},
        }

    def save(self) -> None:
        """Persist the journal atomically (scrubbed + locked + fsynced)."""
        self.updated_at = _now_iso()
        payload = _scrub_obj(self.to_dict())
        with _journal_file_lock(self.project_root):
            _atomic_write_json(self.path, payload)


# --------------------------------------------------------------------------- #
# load / list / resume
# --------------------------------------------------------------------------- #

def demote_running_wps(journal: "CampaignJournal",
                       *, to: str = "paused") -> list[str]:
    """Demote every work package still ``running`` to a resumable status (B7).

    Called when a campaign is paused (or a paused journal is loaded): a WP that
    was mid-flight when the pause landed must not keep reporting ``running``
    while the campaign status says ``paused``. A WP with partial progress (a
    green ``checkpoint_id``) becomes ``to`` (default ``paused``); one with no
    progress yet becomes ``pending``. The checkpoint id is always preserved so
    a later resume is deterministic. Returns the demoted ``wp_id`` values.
    """
    demoted: list[str] = []
    # Partial progress = a checkpoint id on the plan WP or its journal record.
    progress: dict[str, bool] = {}
    if journal.plan is not None:
        for wp in journal.plan.work_packages:
            wid = str(getattr(wp, "wp_id", "") or "")
            if getattr(wp, "status", None) == "running":
                progress[wid] = bool(getattr(wp, "checkpoint_id", None))
    for wid, rec in journal.wp_records.items():
        if rec.get("status") == "running":
            progress[wid] = bool(progress.get(wid) or rec.get("checkpoint_id"))

    def _target(wid: str) -> str:
        return "pending" if not progress.get(wid) else to

    if journal.plan is not None:
        for wp in journal.plan.work_packages:
            if getattr(wp, "status", None) != "running":
                continue
            wid = str(getattr(wp, "wp_id", "") or "")
            wp.status = _target(wid)
            if wid and wid not in demoted:
                demoted.append(wid)

    for wid, rec in journal.wp_records.items():
        if rec.get("status") != "running":
            continue
        rec["status"] = _target(wid)
        if wid not in demoted:
            demoted.append(wid)
    return demoted


def load_campaign_journal(project_root: Path | str,
                          campaign_id: str) -> CampaignJournal:
    """Load a persisted campaign journal from disk.

    Raises :class:`CampaignJournalError` when the file is missing or malformed.
    """
    from .campaign import CampaignPlan

    root = Path(project_root).expanduser().resolve()
    cid = _safe_campaign_id(campaign_id)
    path = _journal_path(root, cid)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CampaignJournalError(
            f"no campaign journal for {cid!r} under {root}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CampaignJournalError(
            f"campaign journal {cid!r} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise CampaignJournalError(f"campaign journal {cid!r} is malformed")

    plan_data = data.get("plan")
    plan: CampaignPlan | None = None
    if isinstance(plan_data, dict) and plan_data.get("campaign_id"):
        try:
            plan = CampaignPlan.from_dict(plan_data)
        except Exception as exc:  # noqa: BLE001 - a broken plan must not crash load
            raise CampaignJournalError(
                f"campaign journal {cid!r} has an invalid plan: {exc}") from exc

    journal = CampaignJournal(
        root, cid,
        plan=plan,
        status=str(data.get("status") or "pending"),
        created_at=str(data.get("created_at") or ""),
        updated_at=str(data.get("updated_at") or ""),
        ledger=CampaignLedger.from_dict(data.get("ledger")),
        wp_records={str(k): dict(v) for k, v in (data.get("wp_records")
                                                  or {}).items()},
        takeover_wp_id=str(data.get("takeover_wp_id") or ""),
        root_task=data.get("root_task"),
        control=data.get("control") if isinstance(data.get("control"), dict)
        else None,
        plan_versions=(data.get("plan_versions")
                       if isinstance(data.get("plan_versions"), list) else None),
        criteria=data.get("criteria"),
        criteria_versions=(data.get("criteria_versions")
                           if isinstance(data.get("criteria_versions"), list)
                           else None),
        criteria_version=int(data.get("criteria_version") or 0),
        plan_version=int(data.get("plan_version") or 0),
        attempts=(data.get("attempts")
                  if isinstance(data.get("attempts"), list) else None),
        hunks=(data.get("hunks")
               if isinstance(data.get("hunks"), dict) else None),
    )
    # B7: a paused campaign must never keep showing a WP as ``running``. A WP
    # that was mid-flight when the pause landed (or a hard kill) is demoted to
    # ``paused`` (or ``pending`` with no progress) on load so status/detail are
    # accurate and resume is deterministic. Applied in-memory only; the next
    # save (resume/run) persists it.
    if journal.status == "paused":
        demote_running_wps(journal)
    return journal


def list_campaigns(project_root: Path | str) -> list[dict[str, Any]]:
    """Summaries of every campaign journal under ``<root>/.pedacito/campaigns``."""
    root = Path(project_root).expanduser().resolve()
    d = _campaigns_dir(root)
    out: list[dict[str, Any]] = []
    if not d.is_dir():
        return out
    for path in sorted(d.glob("*.json")):
        if path.name.startswith("."):
            continue
        try:
            data = json.loads(path.read_bytes().decode("utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        out.append({
            "campaign_id": str(data.get("campaign_id") or path.stem),
            "status": str(data.get("status") or ""),
            "created_at": str(data.get("created_at") or ""),
            "updated_at": str(data.get("updated_at") or ""),
            "path": str(path),
        })
    return out


def prepare_resume(journal: CampaignJournal) -> dict[str, Any]:
    """Safely recover a journal left mid-flight by a crash or restart.

    Any WP still ``running`` is transitioned to resumable: ``pending`` with its
    last green ``checkpoint_id`` preserved, or rolled back (checkpoint/worktree
    cleared) when it is dirty (an in-flight worktree, or no green checkpoint).
    A WP left ``paused`` (a clean pause mid-WP, B7) is also made resumable:
    ``pending`` with its checkpoint preserved. ``applied`` WPs are left
    untouched so completed work is never re-run.

    Works whether or not ``journal.plan`` is attached: running/paused entries in
    ``journal.wp_records`` are recovered even when the plan is ``None``.

    Returns ``{"resumed": [...], "rolled_back": [...]}``.
    """
    resumed: list[str] = []
    rolled_back: list[str] = []
    handled: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    cleaned_worktrees: list[str] = []
    cleaned_branches: list[str] = []
    cleanup_errors: list[str] = []

    def _resume(wid: str, *, note: str) -> None:
        rec = journal.wp_records.setdefault(wid, _empty_wp_record(wid))
        rec["status"] = "pending"
        rec["error"] = (f"{note}; resumable from checkpoint "
                        f"{rec.get('checkpoint_id')}")
        resumed.append(wid)

    def _cleanup_orphan(wid: str, worktree_path: Any,
                        worktree_branch: Any) -> None:
        path_text = str(worktree_path or "").strip()
        branch_text = str(worktree_branch or "").strip()
        if not path_text and not branch_text:
            return
        try:
            from . import journal as task_journal
            res = task_journal.cleanup_worktree(
                journal.project_root, path_text, branch=branch_text,
                require_dead_owner=False, dry_run=False)
        except Exception as exc:  # noqa: BLE001 - cleanup is best effort
            res = {"ok": False, "path": path_text, "branch": branch_text,
                   "detail": str(exc), "removed_worktree": False,
                   "removed_branch": False}
        entry = {"wp_id": wid, **dict(res)}
        cleaned.append(entry)
        if res.get("ok"):
            if res.get("removed_worktree") and path_text:
                cleaned_worktrees.append(path_text)
            if res.get("removed_branch") and (res.get("branch") or branch_text):
                cleaned_branches.append(str(res.get("branch") or branch_text))
        else:
            cleanup_errors.append(
                f"{wid}: {res.get('detail') or 'worktree cleanup refused'}")

    orphan_cache: dict[str, list[tuple[str, str]]] = {}

    def _other_active_ownership() -> tuple[set[str], set[str], set[str]]:
        """Active WP ids and their recorded worktree paths/branches."""
        active_ids: set[str] = set()
        active_paths: set[str] = set()
        active_branches: set[str] = set()

        def _consider(
            wid: str, status: Any, path_value: Any, branch_value: Any
        ) -> None:
            if not wid or str(status or "") in (
                    "applied", "failed", "gated", "blocked"):
                return
            active_ids.add(wid)
            path_text = str(path_value or "").strip()
            if path_text:
                try:
                    active_paths.add(str(Path(path_text).resolve()))
                except OSError:
                    active_paths.add(path_text)
            branch_text = str(branch_value or "").strip()
            if branch_text:
                active_branches.add(branch_text)

        if journal.plan is not None:
            for wp in journal.plan.work_packages:
                _consider(
                    str(getattr(wp, "wp_id", "") or ""),
                    getattr(wp, "status", ""),
                    getattr(wp, "worktree_path", None),
                    getattr(wp, "worktree_branch", None),
                )
        for other_wid, rec in journal.wp_records.items():
            if not isinstance(rec, dict):
                continue
            _consider(str(other_wid or ""), rec.get("status"),
                      rec.get("worktree_path"), rec.get("worktree_branch"))
        return active_ids, active_paths, active_branches

    def _discover_orphans(wid: str) -> list[tuple[str, str]]:
        """Scan disk for orphaned worktrees/branches belonging to ``wid``."""
        if wid in orphan_cache:
            return orphan_cache[wid]
        root = Path(journal.project_root)
        active_ids, active_paths, active_branches = _other_active_ownership()
        active_ids.discard(wid)
        dir_prefix = f"campaign-{wid}-"
        branch_prefix = f"pedacito/campaign-{wid}-"

        def _owned_by_other(path_text: str, branch_text: str) -> bool:
            if branch_text and branch_text in active_branches:
                return True
            if branch_text:
                for other_wid in active_ids:
                    if branch_text.startswith(
                            f"pedacito/campaign-{other_wid}-"):
                        return True
            if path_text:
                try:
                    resolved = str(Path(path_text).resolve())
                except OSError:
                    resolved = path_text
                if path_text in active_paths or resolved in active_paths:
                    return True
                pname = Path(path_text).name
                for other_wid in active_ids:
                    if pname.startswith(f"campaign-{other_wid}-"):
                        return True
            return False

        by_path: dict[str, str] = {}
        orig_path: dict[str, str] = {}

        def _add_path(path_text: str, branch_text: str = "") -> None:
            p = str(path_text or "").strip()
            b = str(branch_text or "").strip()
            if not p or _owned_by_other(p, b):
                return
            try:
                key = str(Path(p).resolve())
            except OSError:
                key = p
            if key not in by_path:
                by_path[key] = ""
                orig_path[key] = p
            if b and not by_path[key]:
                by_path[key] = b

        base = root / ".pedacito" / "worktrees"
        if base.is_dir():
            try:
                for entry in sorted(base.iterdir()):
                    if not entry.is_dir():
                        continue
                    if not entry.name.startswith(dir_prefix):
                        continue
                    _add_path(str(entry))
            except OSError:
                pass

        from . import worktree as wt_mod

        try:
            listing = wt_mod._git(
                root, ["worktree", "list", "--porcelain"])
        except Exception:
            listing = ""
        current_path = ""
        for line in listing.splitlines():
            if line.startswith("worktree "):
                current_path = line[len("worktree "):].strip()
                continue
            if not line.startswith("branch ") or not current_path:
                continue
            ref = line[len("branch "):].strip()
            if ref.startswith("refs/heads/"):
                ref = ref[len("refs/heads/"):]
            if ref.startswith(branch_prefix):
                _add_path(current_path, ref)

        try:
            branch_out = wt_mod._git(
                root, ["for-each-ref", "--format=%(refname:short)",
                       "refs/heads"])
        except Exception:
            branch_out = ""
        branch_only: list[str] = []
        for branch_text in branch_out.splitlines():
            b = branch_text.strip()
            if not b.startswith(branch_prefix):
                continue
            if _owned_by_other("", b):
                continue
            tail = b[len("pedacito/"):] if b.startswith("pedacito/") else ""
            matched = False
            for key, path_text in orig_path.items():
                if Path(path_text).name == tail:
                    if not by_path[key]:
                        by_path[key] = b
                    matched = True
                    break
            if matched or any(v == b for v in by_path.values()):
                continue
            if b not in branch_only:
                branch_only.append(b)

        discovered: list[tuple[str, str]] = [
            (orig_path[key], branch_text)
            for key, branch_text in by_path.items()
        ]
        discovered.extend(("", b) for b in branch_only)
        orphan_cache[wid] = discovered
        return discovered

    def _rollback(wid: str, *, worktree_path: Any = "",
                  worktree_branch: Any = "") -> None:
        candidates: list[list[str]] = []
        recorded_path = str(worktree_path or "").strip()
        recorded_branch = str(worktree_branch or "").strip()
        if recorded_path or recorded_branch:
            candidates.append([recorded_path, recorded_branch])
        for found_path, found_branch in _discover_orphans(wid):
            p = str(found_path or "").strip()
            b = str(found_branch or "").strip()
            if p:
                try:
                    pkey = str(Path(p).resolve())
                except OSError:
                    pkey = p
                merged = False
                for cand in candidates:
                    if not cand[0]:
                        continue
                    try:
                        ckey = str(Path(cand[0]).resolve())
                    except OSError:
                        ckey = cand[0]
                    if ckey == pkey:
                        if b and not cand[1]:
                            cand[1] = b
                        merged = True
                        break
                if not merged:
                    candidates.append([p, b])
            elif b:
                matched = False
                for cand in candidates:
                    if cand[1] == b:
                        matched = True
                        break
                if not matched:
                    candidates.append(["", b])
        for path_text, branch_text in candidates:
            _cleanup_orphan(wid, path_text, branch_text)
        rec = journal.wp_records.setdefault(wid, _empty_wp_record(wid))
        rec.update(status="pending", checkpoint_id=None, ratchet_id=None,
                   worktree_path=None, worktree_branch=None,
                   error="interrupted mid-write; rolled back (dirty)")
        rolled_back.append(wid)

    if journal.plan is not None:
        for wp in journal.plan.work_packages:
            wid = str(getattr(wp, "wp_id", "") or "")
            if not wid:
                continue
            handled.add(wid)
            status = getattr(wp, "status", None)
            if status == "paused":
                # B7: a cleanly paused WP is resumable from its checkpoint.
                _resume(wid, note="paused")
                wp.status = "pending"
                wp.error = journal.wp_records[wid]["error"]
                journal.record_wp(wp)
                continue
            if status != "running":
                continue
            has_checkpoint = bool(getattr(wp, "checkpoint_id", None))
            dirty = (
                bool(getattr(wp, "worktree_path", None))
                or bool(getattr(wp, "worktree_branch", None))
                or bool(_discover_orphans(wid))
                or not has_checkpoint
            )
            if dirty:
                _rollback(wid,
                          worktree_path=getattr(wp, "worktree_path", None),
                          worktree_branch=getattr(wp, "worktree_branch", None))
                wp.checkpoint_id = None
                wp.ratchet_id = None
                wp.worktree_path = None
                wp.worktree_branch = None
            else:
                _resume(wid, note="interrupted")
            wp.status = "pending"
            wp.error = journal.wp_records[wid]["error"]
            journal.record_wp(wp)

    # Plan-less recovery: any running/paused wp_record left over (covers plan
    # is None and any record not present in the plan).
    for wid, rec in list(journal.wp_records.items()):
        if wid in handled:
            continue
        status = rec.get("status")
        if status == "paused":
            _resume(wid, note="paused")
            continue
        if status != "running":
            continue
        has_checkpoint = bool(rec.get("checkpoint_id"))
        dirty = (
            bool(rec.get("worktree_path"))
            or bool(rec.get("worktree_branch"))
            or bool(_discover_orphans(wid))
            or not has_checkpoint
        )
        if dirty:
            _rollback(wid, worktree_path=rec.get("worktree_path"),
                      worktree_branch=rec.get("worktree_branch"))
        else:
            _resume(wid, note="interrupted")

    if journal.status == "running":
        journal.status = "pending"
    if journal.ledger.resume_reason == "":
        journal.ledger.resume_reason = "resumed after crash/restart"
    journal.save()
    result: dict[str, Any] = {
        "resumed": resumed,
        "rolled_back": rolled_back,
    }
    if cleaned or cleaned_worktrees or cleaned_branches or cleanup_errors:
        result.update({
            "cleaned": cleaned,
            "cleaned_worktrees": cleaned_worktrees,
            "cleaned_branches": cleaned_branches,
            "cleanup_errors": cleanup_errors,
        })
    return result


# --------------------------------------------------------------------------- #
# runner hooks
# --------------------------------------------------------------------------- #

def _wp_usage(wp: Any) -> dict[str, Any]:
    """Token/cost usage the runner stashed on ``wp.micro_facts['_usage']``."""
    if isinstance(wp, dict):
        micro = wp.get("micro_facts") or {}
    else:
        micro = getattr(wp, "micro_facts", None) or {}
    usage = micro.get("_usage") if isinstance(micro, dict) else None
    return dict(usage) if isinstance(usage, dict) else {}


def control_plane_for_journal(journal: CampaignJournal, **plane_kwargs: Any):
    """Build a :class:`steering.ControlPlane` bound to a campaign journal.

    The plane serialises and answers control commands (steer/pause/resume/
    cancel/queue_next) against the journal's root-task identity, and persists
    every command + outcome durably via ``journal.record_control_command`` so a
    duplicate ack survives a restart. Any commands already in the journal are
    re-seeded (without re-applying) so replays are idempotent.
    """
    from . import steering

    root = journal.root_task
    # G1/F3: the plane inherits the journal's current plan/criteria versions
    # so seeded approvals and version gates stay consistent with the journal
    # identity after a restart; explicit plane_kwargs still win.
    plane_kwargs.setdefault(
        "plan_version", int(getattr(journal, "plan_version", 0) or 1))
    plane_kwargs.setdefault(
        "criteria_version", int(getattr(journal, "criteria_version", 0) or 1))
    plane = steering.ControlPlane(
        root_task_id=str(getattr(root, "root_task_id", "")
                         or journal.campaign_id),
        attempt_id=int(getattr(root, "attempt_id", 1) or 1),
        revision=getattr(root, "workspace_revision", None),
        persist=lambda command, result: journal.record_control_command(
            command, result),
        **plane_kwargs)
    for rec in journal.control_log():
        command = rec.get("command")
        result = rec.get("result")
        if isinstance(command, dict) and isinstance(result, dict):
            plane.seed_history(command, result)
    return plane


def make_journal_hook(journal: CampaignJournal) -> Callable[..., Any]:
    """A ``journal_hook`` for ``CampaignRunner(..., journal_hook=...)``.

    The runner calls ``hook(plan, wp, event)`` with ``event`` ``"applied"`` or
    ``"failed"``. Each call adopts the live plan, records the WP, adds the WP's
    token/cost usage (from ``wp.micro_facts['_usage']``) to the campaign
    ledger, and persists atomically. Never raises back into the runner.
    """
    accounted: set[tuple[str, str]] = set()

    def _hook(plan: Any, wp: Any, event: Any) -> None:
        try:
            journal.sync_plan(plan)
            journal.record_wp(wp, event=str(event or ""))
            if str(event or "") in ("applied", "failed"):
                usage = _wp_usage(wp)
                if usage:
                    wid = str(getattr(wp, "wp_id", "") or
                              (wp.get("wp_id") if isinstance(wp, dict) else "")
                              or "")
                    micro = (wp.get("micro_facts") if isinstance(wp, dict)
                             else getattr(wp, "micro_facts", None))
                    charge = micro.get("_usage_id")
                    marker = micro.get("_usage_accounted")
                    # Older journals persisted a list of amounts, with no
                    # identity. Only a fresh execution issues a new charge ID.
                    if ((charge and ((wid, charge) in accounted or marker == charge))
                            or (not charge and marker)):
                        journal.save()
                        return
                    journal.add_tokens(usage.get("tokens_in") or 0,
                                       usage.get("tokens_out") or 0,
                                       usage.get("cached_tokens") or 0)
                    journal.add_cost(usage.get("cost_usd") or 0.0)
                    if wid:
                        try:
                            rec = journal.wp_records.setdefault(wid, {})
                            rec["usage_evidence"] = {
                                "tokens_in": int(usage.get("tokens_in") or 0),
                                "tokens_out": int(usage.get("tokens_out") or 0),
                                "cached_tokens": int(usage.get("cached_tokens") or 0),
                                "cost_usd": float(usage.get("cost_usd") or 0.0),
                                "cost_micro_usd": usage.get("cost_micro_usd"),
                                "usage_status": str(
                                    usage.get("usage_status") or "missing"),
                                "usage_complete": bool(
                                    usage.get("usage_complete")),
                                "usage_evidence": str(
                                    usage.get("usage_evidence") or "missing"),
                                "source": "executor_report",
                            }
                        except Exception:
                            pass
                        if charge:
                            accounted.add((wid, charge))
                        if isinstance(micro, dict):
                            micro["_usage_accounted"] = charge or True
            journal.save()
        except Exception:  # noqa: BLE001 - journal must never break the run
            pass

    return _hook


class PendingCampaignEnd(dict):
    """An execution-end event whose journal writes await final evaluation."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.journals: list[CampaignJournal] = []

    def budget_reason(self) -> str:
        for journal in self.journals:
            check = journal.check_budget()
            if check.exceeded:
                return check.reason
        return ""

    def publish(self, summary: dict[str, Any]) -> None:
        for journal in self.journals:
            make_journal_event_callback(journal)("campaign_end", None, summary)


def make_journal_event_callback(journal: CampaignJournal) -> Callable[..., Any]:
    """An ``event_callback`` for ``CampaignRunner(..., event_callback=...)``.

    Captures ``wp_start`` (marks the WP and campaign ``running``), ``wp_end``
    (records final status) and ``campaign_end`` (terminal campaign status).
    Never raises back into the runner.
    """
    def _cb(name: str, wp: Any, data: Any) -> None:
        try:
            if name == "wp_start" and wp is not None:
                journal.mark_wp_running(getattr(wp, "wp_id", ""))
                journal.save()
            elif name == "wp_end" and wp is not None:
                journal.record_wp(wp)
                journal.save()
            elif name == "campaign_end":
                if isinstance(data, PendingCampaignEnd):
                    data.journals.append(journal)
                    return
                payload = data if isinstance(data, dict) else {}
                status = str(payload.get("status") or "")
                if payload.get("ok") and status in ("", "done"):
                    journal.status = "completed"
                elif status in ("paused", "budget_exhausted"):
                    journal.status = "paused"
                else:
                    journal.status = "failed"
                journal.save()
        except Exception:  # noqa: BLE001 - journal must never break the run
            pass

    return _cb


# --------------------------------------------------------------------------- #
# self-hosting bootstrap guard
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class SelfHostingCheckResult:
    """Structured outcome of :func:`check_self_hosting_safety`."""

    is_self_target: bool
    is_editable_in_place: bool
    active_package_path: str
    target_root: str
    safe: bool
    warning: str = ""
    recommended_command: str = ""


def _active_package_dir() -> str:
    """The resolved directory of the running ``pedacito`` package, or ""."""
    try:
        import pedacito

        file = getattr(pedacito, "__file__", None)
        if not file:
            return ""
        return str(Path(file).resolve().parent)
    except Exception:  # noqa: BLE001 - best effort
        return ""


def _looks_like_pedacito_source(root: Path) -> bool:
    """True when `root` is Pedacito's own source repository."""
    init = root / "pedacito" / "__init__.py"
    pyproject = root / "pyproject.toml"
    if not (init.is_file() and pyproject.is_file()):
        return False
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        return False
    import re

    return bool(re.search(r"""name\s*=\s*["']pedacito["']""", text))


def check_self_hosting_safety(
    target_root: Path | str,
    *,
    allow_unsafe_self_edit: bool = False,
) -> SelfHostingCheckResult:
    """Detect when Pedacito would edit its own running source tree.

    ``is_self_target`` is True when ``target_root`` looks like Pedacito's own
    repo (``pedacito/__init__.py`` + ``pyproject.toml`` declaring
    ``name = "pedacito"``), or when the running ``pedacito`` package resolves
    inside ``target_root`` (an editable in-place install). ``is_editable_in_place``
    is the narrower, dangerous case: the very code that is running lives in the
    tree being edited, so a mid-campaign syntax edit could crash the orchestrator.

    With ``allow_unsafe_self_edit=False`` (default) an editable in-place
    self-target **raises** :class:`SelfHostingGuardError`. Running from an
    isolated venv / wheel outside ``target_root`` (or a separate builder
    worktree) passes cleanly with ``safe=True``.
    """
    root = Path(target_root).expanduser().resolve()
    active_pkg = _active_package_dir()
    is_editable = bool(active_pkg) and _is_within(Path(active_pkg), root)
    is_self = is_editable or _looks_like_pedacito_source(root)

    result = SelfHostingCheckResult(
        is_self_target=is_self,
        is_editable_in_place=is_editable,
        active_package_path=active_pkg,
        target_root=str(root),
        safe=not (is_editable and not allow_unsafe_self_edit),
    )

    if is_editable:
        result = SelfHostingCheckResult(
            is_self_target=is_self,
            is_editable_in_place=True,
            active_package_path=active_pkg,
            target_root=str(root),
            safe=bool(allow_unsafe_self_edit),
            warning=(
                "the running pedacito package resolves inside the target "
                "tree (editable in-place install); editing it could crash the "
                "running orchestrator mid-campaign"),
            recommended_command=(
                "run the campaign from an isolated builder venv or a separate "
                "git worktree, e.g. `git worktree add ../pedacito-build "
                "-b feature/self-host`, or `python -m venv .venv-builder && "
                ".venv-builder/bin/pip install .` and run from outside "
                "target_root"),
        )
    elif is_self:
        result = SelfHostingCheckResult(
            is_self_target=True,
            is_editable_in_place=False,
            active_package_path=active_pkg,
            target_root=str(root),
            safe=True,
            warning=(
                "target_root looks like Pedacito's own source, but the active "
                "package runs from outside it; proceeding (isolated)"),
            recommended_command="",
        )

    if is_editable and not allow_unsafe_self_edit:
        raise SelfHostingGuardError(
            "refusing to run a self-hosting campaign against an editable "
            "in-place install: the running pedacito package is inside "
            f"target_root {str(root)!r}. Run from an isolated builder venv or "
            "a separate git worktree so a mid-campaign syntax edit cannot "
            "crash the orchestrator. "
            f"Suggestion: {result.recommended_command}")
    return result


# --------------------------------------------------------------------------- #
# post-WP pipeline + handoff report
# --------------------------------------------------------------------------- #

@dataclass
class HandoffReport:
    """Structured post-campaign handoff report.

    ``auto_merged_to_main`` is always ``False``: Pedacito never auto-merges.
    """

    campaign_id: str = ""
    branch: str = ""                 # "" when non-git
    is_git: bool = False
    auto_merged_to_main: bool = False
    checkpoints: list[str] = field(default_factory=list)
    commits: list[str] = field(default_factory=list)
    wp_statuses: dict[str, str] = field(default_factory=dict)
    test_results: list[dict[str, Any]] = field(default_factory=list)
    dogfood_results: list[dict[str, Any]] = field(default_factory=list)
    ci_results: list[dict[str, Any]] = field(default_factory=list)
    ci_links: list[str] = field(default_factory=list)
    ledger: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    caveats: list[str] = field(default_factory=list)
    status: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "branch": self.branch,
            "is_git": bool(self.is_git),
            "auto_merged_to_main": False,
            "status": self.status,
            "checkpoints": list(self.checkpoints),
            "commits": list(self.commits),
            "wp_statuses": dict(self.wp_statuses),
            "test_results": [dict(r) for r in self.test_results],
            "dogfood_results": [dict(r) for r in self.dogfood_results],
            "ci_results": [dict(r) for r in self.ci_results],
            "ci_links": list(self.ci_links),
            "ledger": dict(self.ledger),
            "usage": dict(self.usage),
            "caveats": list(self.caveats),
        }

    def to_markdown(self) -> str:
        """Render the full handoff report as GitHub-flavoured Markdown."""
        lines: list[str] = []
        lines.append(f"# Campaign handoff — {self.campaign_id or '(unknown)'}")
        lines.append("")
        mode = ("git worktree/branch" if self.is_git
                else "non-git (serial overlay)")
        lines.append(f"- **Campaign:** `{self.campaign_id}`")
        lines.append(f"- **Mode:** {mode}")
        lines.append(f"- **Branch:** `{self.branch or '(none / non-git)'}`")
        lines.append("- **Auto-merged to main/master:** NO (always False)")

        if self.checkpoints:
            lines.append("")
            lines.append("## Checkpoints")
            for c in self.checkpoints:
                lines.append(f"- `{c}`")
        if self.commits:
            lines.append("")
            lines.append("## Commits / pushed refs")
            for c in self.commits:
                lines.append(f"- `{c}`")

        if self.wp_statuses:
            lines.append("")
            lines.append("## Work-package status")
            lines.append("")
            lines.append("| Work package | Status |")
            lines.append("|--------------|--------|")
            for wid in sorted(self.wp_statuses):
                lines.append(f"| `{wid}` | {self.wp_statuses[wid]} |")

        if self.test_results:
            lines.append("")
            lines.append("## Test results")
            for r in self.test_results:
                ok = "PASS" if r.get("ok") else "FAIL"
                cmd = r.get("command") or "(test suite)"
                lines.append(f"- **{ok}** `{cmd}`")
                if r.get("error"):
                    lines.append(f"  - error: {r['error']}")
                if r.get("link"):
                    lines.append(f"  - link: {r['link']}")

        if self.dogfood_results:
            lines.append("")
            lines.append("## Dogfood / triage results")
            for r in self.dogfood_results:
                ok = "PASS" if r.get("ok") else "FAIL"
                lines.append(f"- **{ok}** `{r.get('command') or '(dogfood)'}`")
                if r.get("error"):
                    lines.append(f"  - error: {r['error']}")

        if self.ci_results or self.ci_links:
            lines.append("")
            lines.append("## CI results")
            for r in self.ci_results:
                ok = "PASS" if r.get("ok") else "FAIL"
                lines.append(f"- **{ok}** cycle {r.get('cycle', '?')}")
                for f in r.get("failures") or []:
                    lines.append(f"  - failed check: `{f.get('name')}`")
                if r.get("error"):
                    lines.append(f"  - error: {r['error']}")
            for link in self.ci_links:
                lines.append(f"- CI link: {link}")

        if self.ledger:
            lines.append("")
            lines.append("## Token / cost / cache ledger")
            lines.append(f"- tokens_in: {self.ledger.get('tokens_in', 0)}")
            lines.append(f"- tokens_out: {self.ledger.get('tokens_out', 0)}")
            lines.append(f"- cached_tokens: {self.ledger.get('cached_tokens', 0)}")
            lines.append(f"- cost_usd: {self.ledger.get('cost_usd', 0.0)}")
            lines.append(f"- elapsed_seconds: {self.ledger.get('elapsed_seconds', 0.0)}")
        if self.usage:
            u = self.usage
            cov = u.get("coverage") or {}
            lines.append("")
            lines.append("## Usage evidence")
            lines.append(f"- contract: {u.get('contract', '')}")
            lines.append(f"- evidence_source: {u.get('evidence_source', '')}")
            lines.append(f"- complete: {str(bool(u.get('complete'))).lower()}")
            lines.append(f"- ledger_revision: {u.get('ledger_revision')}")
            lines.append(
                f"- coverage: dispatched={cov.get('dispatched_attempts', 0)} "
                f"complete={cov.get('complete', 0)} "
                f"partial={cov.get('partial', 0)} "
                f"missing={cov.get('missing', 0)}")
            own = u.get("own") or {}
            inc = u.get("inclusive") or {}
            lines.append(
                f"- own_attempts: {own.get('attempts', 0)}; "
                f"inclusive_attempts: {inc.get('attempts', 0)}")
            lines.append(f"- unattributed: {len(u.get('unattributed') or [])}")
            lines.append(f"- corrections: {u.get('corrections', 0)}")
            if u.get("legacy_incomplete"):
                lines.append("- legacy fallback: INCOMPLETE (no confirmed "
                             "per-attempt evidence)")
            for warning in u.get("warnings") or ():
                lines.append(f"- warning: {warning}")

        if self.caveats:
            lines.append("")
            lines.append("## Caveats")
            for c in self.caveats:
                lines.append(f"- {c}")

        lines.append("")
        lines.append("## Manual review required")
        lines.append("")
        lines.append(
            "Pedacito **never** auto-merges to `main`/`master`. Review the "
            "changes and open/merge a pull request yourself.")
        return "\n".join(lines)


def _ci_failures(payload: Any) -> list[dict[str, Any]]:
    """Failed checks from a ``pr_watch.poll_pr``-shaped payload."""
    checks = (payload or {}).get("checks") or []
    out: list[dict[str, Any]] = []
    for c in checks:
        if not isinstance(c, dict):
            continue
        state = str(c.get("state") or "").strip().lower()
        bucket = str(c.get("bucket") or "").strip().lower()
        if state in _CI_FAILURE_STATES or bucket in _CI_FAILURE_BUCKETS:
            out.append({
                "name": c.get("name") or "",
                "state": c.get("state") or "",
                "link": c.get("link") or "",
            })
    return out


def _default_ci_poller(root: Path, ref: str) -> dict[str, Any]:
    """Reuse ``pr_watch.poll_pr`` when no poller is injected (offline-safe)."""
    try:
        from . import pr_watch

        return pr_watch.poll_pr(root, ref)
    except Exception as exc:  # noqa: BLE001 - no CI configured is not fatal
        return {"checks": [], "url": "", "error": f"{type(exc).__name__}: {exc}"}


def _run_subprocess(command: str, root: Path) -> dict[str, Any]:
    """Run an argv command (shell=False); never raises, always returns a dict."""
    argv = shlex.split(str(command or ""))
    if not argv:
        return {"ok": False, "command": "", "error": "empty command"}
    try:
        proc = subprocess.run(
            argv, cwd=str(root), shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=600,
            stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "command": str(command),
                "error": f"{type(exc).__name__}: {exc}"}
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return {"ok": proc.returncode == 0, "command": str(command),
            "output": _bounded(out, 4000), "returncode": proc.returncode}


def _git_run(argv: list[str], cwd: Path) -> str:
    exe = shutil.which("git")
    if not exe:
        raise CampaignJournalError("git is not installed or not on PATH")
    env = dict(os.environ)
    env.update({
        "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "PAGER": "cat",
        "LC_ALL": "C",
    })
    try:
        proc = subprocess.run(
            [exe, *argv[1:]], cwd=str(cwd), shell=False, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=600,
            env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CampaignJournalError(f"git failed: {exc}") from exc
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        raise CampaignJournalError(out or f"git exited {proc.returncode}")
    return (proc.stdout or "").strip()


def _run_git_push(root: Path, branch: str) -> str:
    _assert_not_protected(branch)
    return _git_run(["git", "push", "origin", branch], root)


class PostCampaignPipeline:
    """Optional, configurable post-WP campaign stages (all injectable).

    Stages run in order:
      1. full test suite (``test_command`` / ``test_runner``),
      2. dogfood script + bounded triage/fix cycle (``dogfood_command`` /
         ``dogfood_runner`` / ``fixer`` / ``max_fix_retries``),
      3. optional git push to a dev branch + bounded CI polling with bounded
         auto-fix retries (``push`` / ``dev_branch`` / ``git_push`` /
         ``poller`` / ``fixer`` / ``max_ci_cycles``).

    Hard invariant: never pushes or merges to ``main``/``master``. A protected
    branch raises :class:`ProtectedBranchError`; ``auto_merged_to_main`` stays
    ``False``.
    """

    def __init__(
        self,
        *,
        test_command: str = "python -m pytest -n auto --dist worksteal",
        dogfood_command: str = "",
        push: bool = False,
        dev_branch: str = "",
        test_runner: Callable[..., dict[str, Any]] | None = None,
        dogfood_runner: Callable[..., dict[str, Any]] | None = None,
        fixer: Callable[..., dict[str, Any]] | None = None,
        poller: Callable[..., dict[str, Any]] | None = None,
        git_push: Callable[..., Any] | None = None,
        max_fix_retries: int = 2,
        max_ci_cycles: int = 3,
    ) -> None:
        self.test_command = str(test_command or "")
        self.dogfood_command = str(dogfood_command or "")
        self.push = bool(push)
        self.dev_branch = str(dev_branch or "").strip()
        self.test_runner = test_runner
        self.dogfood_runner = dogfood_runner
        self.fixer = fixer
        self.poller = poller
        self.git_push = git_push
        self.max_fix_retries = max(0, int(max_fix_retries))
        self.max_ci_cycles = max(1, int(max_ci_cycles))

    # ------------------------------------------------------------- guards
    @staticmethod
    def _assert_not_protected(branch: str) -> None:
        _assert_not_protected(branch)

    def _push_branch(self, root: Path, branch: str) -> Any:
        self._assert_not_protected(branch)
        if self.git_push is not None:
            return self.git_push(branch, root)
        return _run_git_push(root, branch)

    # ------------------------------------------------------------- stages
    def _run_tests(self, root: Path) -> dict[str, Any]:
        if self.test_runner is not None:
            return dict(self.test_runner(self.test_command, root))
        return _run_subprocess(self.test_command, root)

    def _run_dogfood(self, root: Path) -> list[dict[str, Any]]:
        if not self.dogfood_command:
            return []
        results: list[dict[str, Any]] = []
        if self.dogfood_runner is not None:
            first = dict(self.dogfood_runner(self.dogfood_command, root))
        else:
            first = _run_subprocess(self.dogfood_command, root)
        results.append(first)
        if not first.get("ok") and self.fixer is not None:
            for attempt in range(1, self.max_fix_retries + 1):
                try:
                    fix = dict(self.fixer(root, attempt, first))
                except Exception as exc:  # noqa: BLE001 - bounded triage
                    results.append({"ok": False, "attempt": attempt,
                                    "error": f"{type(exc).__name__}: {exc}"})
                    break
                results.append(fix)
                if fix.get("ok"):
                    break
        return results

    def _run_ci(self, root: Path, report: HandoffReport) -> None:
        report.auto_merged_to_main = False
        if not self.push:
            report.caveats.append("post-WP CI stage skipped (push disabled)")
            return
        branch = self.dev_branch
        self._assert_not_protected(branch)
        self._push_branch(root, branch)
        report.commits.append(branch)
        poll = self.poller or _default_ci_poller
        for cycle in range(1, self.max_ci_cycles + 1):
            try:
                payload = poll(root, branch)
            except Exception as exc:  # noqa: BLE001
                report.ci_results.append(
                    {"ok": False, "cycle": cycle,
                     "error": f"{type(exc).__name__}: {exc}"})
                break
            failures = _ci_failures(payload)
            if not failures:
                report.ci_results.append({"ok": True, "cycle": cycle,
                                          "checks": []})
                url = str((payload or {}).get("url")
                          or (payload or {}).get("link") or "")
                if url:
                    report.ci_links.append(url)
                break
            fixed = False
            attempts = 0
            if self.fixer is not None:
                for attempt in range(1, self.max_fix_retries + 1):
                    attempts = attempt
                    try:
                        result = self.fixer(root, branch, failures)
                    except Exception as exc:  # noqa: BLE001
                        report.ci_results.append(
                            {"ok": False, "cycle": cycle, "attempt": attempt,
                             "error": f"{type(exc).__name__}: {exc}"})
                        break
                    if result.get("ok", True):
                        fixed = True
                        break
            if not fixed:
                report.ci_results.append(
                    {"ok": False, "cycle": cycle, "failures": failures,
                     "attempts": attempts})
                break
            report.ci_results.append(
                {"ok": True, "cycle": cycle, "failures": failures,
                 "attempts": attempts})
        report.auto_merged_to_main = False

    # ------------------------------------------------------------- run
    def run(self, journal: CampaignJournal, *,
            project_root: Path | str | None = None) -> HandoffReport:
        """Run every configured stage and return a :class:`HandoffReport`."""
        root = Path(project_root or journal.project_root).expanduser().resolve()
        report = HandoffReport(campaign_id=journal.campaign_id,
                               status=str(journal.status or ""))
        if journal.plan is not None:
            report.is_git = bool(journal.plan.is_git)
        # CAM-07: report the actual checked-out branch for a git repo (never
        # "(none / non-git)" when the repo is real), preferring an explicit
        # dev_branch when one is configured.
        report.branch = self.dev_branch
        if report.is_git and not report.branch:
            report.branch = current_git_branch(root)
        for wid in sorted(journal.wp_records):
            report.wp_statuses[wid] = str(
                journal.wp_records[wid].get("status") or "pending")
        if journal.plan is not None:
            for wp in journal.plan.work_packages:
                if getattr(wp, "checkpoint_id", None):
                    report.checkpoints.append(str(wp.checkpoint_id))
        report.ledger = journal.ledger.to_dict()
        try:
            from . import campaign_cockpit as _cockpit
            report.usage = _cockpit.campaign_usage_summary(
                root, journal.campaign_id, journal=journal)
        except Exception:
            report.usage = {}

        report.test_results.append(self._run_tests(root))
        report.dogfood_results = self._run_dogfood(root)
        self._run_ci(root, report)
        return report


def __getattr__(name):
    if name in (
        "RootTaskRecord", "RootTaskState", "RootTask",
        "root_task_from_dict", "root_task_to_dict", "objective_met",
        "evaluate_objective_evidence",
    ):
        from . import session_store
        return getattr(session_store, name)
    raise AttributeError(name)
