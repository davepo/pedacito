"""Continuous `/goal` loop (WP-5103, §3.3A).

``run_goal_loop`` drives a goal to completion in bounded iterations: each
iteration snapshots via ``checkpoints.create_checkpoint``, runs
``loop.run_task`` with the goal plus the prior iteration's failure digest,
executes deterministic gates (the explicit ``verify_cmd`` / impacted tests /
diagnostics), and only then optionally consults a fast scout/verifier model
when the deterministic gates are green and ``spec.use_scout_verifier`` is set.

Every iteration is bounded by ``max_iterations``, a strict ``max_cost_usd``
(``RunBudget``), a ``max_minutes`` deadline, a stall-fingerprint cap
(``stop_on_stall``) and the caller's ``cancel_event``. The D14 unattended
OS-sandbox gate is enforced before the first iteration.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import fileio
from . import session_ctx

__all__ = [
    "GoalSpec",
    "GoalIteration",
    "GoalResult",
    "extract_goal_paths",
    "run_goal_loop",
    "verify_goal_paths",
]


@dataclass(frozen=True)
class GoalSpec:
    condition: str                       # e.g. "all auth tests pass and ruff is clean"
    verify_cmd: str = ""                 # optional explicit deterministic command
    max_iterations: int = 10
    max_cost_usd: float = 0.0            # 0 = inherit cfg.max_cost
    max_minutes: float = 30.0
    use_scout_verifier: bool = True      # optional fast scout/verifier check
    stop_on_stall: int = 2               # stop after N consecutive identical fingerprints


@dataclass(frozen=True)
class GoalIteration:
    iteration: int
    task_ok: bool
    deterministic_green: bool
    verifier_met: bool | None            # None if skipped or gate was red
    verifier_reason: str
    changed_files: tuple[str, ...]
    cost_usd: float
    elapsed_s: float
    failure_fingerprint: str = ""
    # Bounded, redacted deterministic-gate output so `--json` can explain why
    # an iteration was red (empty when the gates passed).
    gate_report: str = ""

    def __post_init__(self) -> None:
        if not hasattr(self, "_rolled_back"):
            object.__setattr__(self, "_rolled_back", False)
        if not hasattr(self, "_rolled_back_files"):
            object.__setattr__(self, "_rolled_back_files", ())

    @property
    def rolled_back(self) -> bool:
        return bool(getattr(self, "_rolled_back", False))

    @property
    def rolled_back_files(self) -> tuple[str, ...]:
        return tuple(getattr(self, "_rolled_back_files", ()) or ())


@dataclass(frozen=True)
class GoalResult:
    met: bool
    stop_reason: str  # goal_met | max_iterations | budget_exceeded | deadline |
                      # stalled | cancelled | sandbox_refused
    iterations: tuple[GoalIteration, ...] = field(default_factory=tuple)
    total_cost_usd: float = 0.0
    total_elapsed_s: float = 0.0
    final_checkpoint_id: str = ""

    @property
    def rolled_back(self) -> bool:
        return any(bool(getattr(it, "rolled_back", False)) for it in self.iterations)

    @property
    def rolled_back_files(self) -> tuple[str, ...]:
        out: list[str] = []
        seen: set[str] = set()
        for it in self.iterations:
            for f in (getattr(it, "rolled_back_files", ()) or ()):
                norm = fileio.normalise_rel(str(f))
                key = fileio.path_key(norm)
                if norm and key not in seen:
                    seen.add(key)
                    out.append(norm)
        return tuple(out)


def _fingerprint(material: str) -> str:
    """A short stable digest for stall detection (never the raw output)."""
    return hashlib.sha256(str(material or "").encode("utf-8",
                                                     errors="replace")).hexdigest()[:16]


def _task_ok(tr) -> bool:
    """Did the task land work without an explicit refusal? A clean finish is
    ``ok`` not False and (edits applied or no objection recorded)."""
    if tr is None:
        return False
    if getattr(tr, "ok", None) is False:
        return False
    return bool(getattr(tr, "applied", False) or getattr(tr, "changed", None))


def _gate_report_text(report: str, limit: int = 1200) -> str:
    """Bounded, redacted gate output for the JSON iteration record."""
    text = str(report or "")
    if not text:
        return ""
    try:
        from . import safety
        text = safety.redact(text)
    except Exception:  # pragma: no cover - redaction is best-effort
        pass
    return text[:limit]


def _goal_met(green: bool, task_ok: bool, verifier_met: bool | None, tr) -> bool:
    """The goal holds when every deterministic gate is green and nothing
    objected: an already-satisfied condition needs no edits to land. A task
    that left edit clauses unaccepted is never a met goal (WP-8103): the work
    is provably incomplete even when the gates are green.

    Verifier honesty (ARCH-10): an explicit ``verifier_met is False`` vetoes
    completion even when edits landed and ``task_ok`` is True, and a missing
    verdict (``None``) never declares the goal met on its own -- it only lets a
    clean, landed ``task_ok`` stand."""
    if not green:
        return False
    if tr is not None and getattr(tr, "unaccepted", None):
        return False
    if verifier_met is False:
        return False
    if verifier_met is True:
        return True
    # verifier_met is None: skipped or timed out. A timed-out verifier must not
    # declare the goal met; only a landed task stands on its own here.
    return bool(task_ok)


# ---------------------------------------------------------------------------
# Exact-path verification (WP-8103)
# ---------------------------------------------------------------------------
# A token that names a real file. Absolute paths are common in
# `file <path> exists` goals and must be checked verbatim, not treated as
# "no path named" (F-10). Both POSIX (`/tmp/x.txt`) and Windows drive paths
# (`C:\Users\me\x.txt`, `C:/Users/me/x.txt`) are absolute; a bare relative
# token (`src/x.js`, `src\x.js`) is resolved under the project root.
#
# The lookbehind keeps the token from starting mid-word, mid-path, or at the
# tail of a URL (`https://host/x.txt`), and the trailing guard stops a token
# from being truncated inside a longer path.
_GOAL_PATH_TOKEN_RE = re.compile(
    r"(?<![\w./\\:-])"
    r"(?:[A-Za-z]:[\\/]|/|\./|\.\\)?"
    r"[\w.\-]+(?:[\\/][\w.\-]+)*"
    r"\.\w{1,8}"
    r"(?![\w/\\])")

# `C:\...` / `C:/...`: absolute on Windows, never joined under the root even
# when the extractor runs on POSIX (the check then honestly fails closed).
_WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")

# Harness/plan files that must never satisfy (or fail) a path condition: a
# `grep` hit in PLAN.md is the task's own prose, not the product.
_GOAL_HARNESS_BASENAMES = {"plan.md", "todo.md"}

# Hard cap on a single file read during exact-path verification (ARCH-10): a
# goal that names a huge log/dump is checked for existence + readability, never
# slurped wholesale into the gate.
_GOAL_PATH_MAX_BYTES = 4 * 1024 * 1024


def _is_goal_harness_path(rel: str) -> bool:
    key = fileio.path_key(rel)
    return key.startswith(".pedacito/") or key in _GOAL_HARNESS_BASENAMES


def extract_goal_paths(condition: str) -> list[str]:
    """Every file-path token named in a `/goal` condition, verbatim.

    Supports POSIX absolute paths (`/tmp/foo/bar.txt`), Windows drive paths
    with either separator (`C:\\Users\\foo\\bar.txt`, `C:/Users/foo/bar.txt`)
    and project-relative paths (`src/foo.js`, `src\\foo.js`). URLs are not
    paths and are never returned."""
    return [m.group(0) for m in _GOAL_PATH_TOKEN_RE.finditer(condition or "")]


def _is_absolute_goal_path(token: str) -> bool:
    return token.startswith("/") or bool(_WIN_DRIVE_PATH_RE.match(token))


def _goal_target(root, token: str) -> Path:
    """Resolve a matched token. Absolute tokens are used verbatim (a drive
    path is never joined under the project root); relative ones are joined
    under ``root``."""
    if _is_absolute_goal_path(token):
        return Path(token)
    return Path(root) / fileio.normalise_rel(token)


def verify_goal_paths(root, condition: str) -> tuple[bool, str]:
    """Deterministic exact-path verification for file-existence/content goals.

    A `/goal` condition that names a file path is checked against THAT exact
    path with a ``stat``/``read`` -- never by a broad ``grep`` that could
    match PLAN.md or an unrelated file. A named path that is missing, or that
    cannot be read, fails the check (honest, fail-closed). PLAN.md, todo.md
    and ``.pedacito/`` files are harness state and are never treated as the
    target of a path condition.

    Returns ``(met, reason)``; ``met`` is True when every named path exists
    and is readable, or when the condition names no path."""
    import stat as stat_mod
    from . import security

    reasons: list[str] = []
    seen: set[str] = set()
    for token in extract_goal_paths(condition):
        rel = fileio.normalise_rel(token)
        key = fileio.path_key(rel)
        if not rel or key in seen:
            continue
        seen.add(key)
        if _is_goal_harness_path(rel):
            continue
        # Report absolute tokens in the form the condition named them (a
        # Windows path keeps its drive and backslashes); relative ones in
        # their normalised project form.
        shown = token if _is_absolute_goal_path(token) else rel
        p = _goal_target(root, token)
        # Only a regular file can satisfy a file-existence/content goal: refuse
        # directories, devices, FIFOs and sockets (ARCH-10).
        try:
            st = p.stat()
        except OSError:
            reasons.append(f"{shown}: does not exist")
            continue
        if not stat_mod.S_ISREG(st.st_mode):
            reasons.append(f"{shown}: not a regular file")
            continue
        # Never read a secret/credential file while verifying a path goal.
        try:
            if security.is_sensitive_path(rel):
                reasons.append(f"{shown}: is a sensitive file and is never read")
                continue
        except Exception:  # pragma: no cover - sensitivity probe is best-effort
            pass
        # Bound the read so a huge file cannot be slurped into the gate.
        if st.st_size > _GOAL_PATH_MAX_BYTES:
            reasons.append(f"{shown}: too large to verify ({st.st_size} bytes)")
            continue
        try:
            p.read_bytes()
        except OSError as exc:
            reasons.append(f"{shown}: could not be read ({exc})")
    return (not reasons, "; ".join(reasons))


_PATH_GOAL_STOPWORDS = frozenset({
    "a", "an", "and", "are", "at", "be", "been", "created", "do", "does",
    "exist", "exists", "file", "files", "for", "found", "has", "have", "in",
    "is", "must", "no", "not", "of", "on", "or", "present", "should",
    "that", "the", "there", "to", "with", "written",
})


def _is_pure_path_goal(condition: str) -> bool:
    """True when a `/goal` condition is decided entirely by its named paths
    (e.g. ``README.md exists``): after removing every extracted path token,
    only trivial connective/filler words remain, so a green deterministic
    filesystem check conclusively decides the goal with no scout verifier."""
    paths = extract_goal_paths(condition)
    if not paths:
        return False
    text = str(condition or "")
    for tok in paths:
        text = text.replace(tok, " ")
    words = re.findall(r"[A-Za-z]+", text)
    return all(w.lower() in _PATH_GOAL_STOPWORDS for w in words)


def _deterministic_precheck(root, cfg, spec: GoalSpec) -> tuple[bool, str]:
    """B-40 / H5-38: the deterministic-only pre-iteration check for a goal
    whose condition carries a deterministic predicate (an explicit
    ``verify_cmd`` or named file paths). Runs ONLY that predicate -- never the
    impacted-test suite, which needs changed files and would otherwise pay a
    full test run before the first model turn. Returns ``(green, report)``."""
    from . import testsel

    reasons: list[str] = []
    if spec.verify_cmd:
        try:
            ok, out = testsel.run_command(root, cfg, spec.verify_cmd)
        except Exception as exc:  # pragma: no cover - defensive
            ok, out = False, f"verify command error: {exc}"
        if not ok:
            reasons.append(f"verify (`{spec.verify_cmd}`):\n{out[:800]}")
    if extract_goal_paths(spec.condition):
        path_ok, path_reason = verify_goal_paths(root, spec.condition)
        if not path_ok:
            reasons.append(f"path: {path_reason}")
    return (not reasons, "\n\n".join(reasons))


def _iteration_cost(tr, client) -> float:
    """Per-iteration cost from the task stats, else the client's cumulative
    cost delta is unavailable — the RunBudget still enforces the strict cap."""
    stats = getattr(tr, "stats", None) if tr is not None else None
    if isinstance(stats, dict):
        try:
            return max(0.0, float(stats.get("cost") or 0.0))
        except (TypeError, ValueError):
            pass
    return 0.0


def _run_deterministic_gates(root, cfg, idx, spec: GoalSpec,
                             changed: list[str]) -> tuple[bool, str]:
    """Deterministic gates: explicit verify command, then impacted tests /
    diagnostics. Returns ``(green, digest)``."""
    from . import diagnostics
    from . import testsel

    reasons: list[str] = []

    # AST/syntax + static + diagnostics on the changed files.
    try:
        diag_ok, diag_report = diagnostics.run_changed(root, cfg, changed)
    except Exception as exc:  # pragma: no cover - defensive
        diag_ok, diag_report = False, f"diagnostics error: {exc}"
    if not diag_ok:
        reasons.append(f"diagnostics:\n{diag_report[:800]}")

    if spec.verify_cmd:
        try:
            ok, out = testsel.run_command(root, cfg, spec.verify_cmd)
        except Exception as exc:  # pragma: no cover - defensive
            ok, out = False, f"verify command error: {exc}"
        if not ok:
            reasons.append(f"verify (`{spec.verify_cmd}`):\n{out[:800]}")
    else:
        # No explicit command: fall back to impacted tests.
        try:
            ok, out, desc = testsel.run_impacted(idx, cfg, changed)
        except Exception as exc:  # pragma: no cover - defensive
            ok, out, desc = False, f"impacted tests error: {exc}", ""
        if not ok:
            if desc and desc != "no test command detected":
                reasons.append(f"tests: {desc[:800]}")
            reasons.append(f"tests:\n{out[:800]}")

    # WP-8103: exact-path verification for file-existence/content goals.
    path_ok, path_reason = verify_goal_paths(root, spec.condition)
    if not path_ok:
        reasons.append(f"path: {path_reason}")

    green = not reasons
    digest = "" if green else _fingerprint("\n".join(reasons))
    report = "\n\n".join(reasons)
    return green, ("" if green else report), digest


def _verifier_evidence(root: Path, changed: list[str], tr) -> str:
    """Bounded workspace evidence for the scout/verifier: the changed files,
    the task's reply (summary), and a concise diff snippet of the landed edits.
    Returns '' when nothing is available; the whole block is capped."""
    parts: list[str] = []
    files = [str(f) for f in (changed or [])][:50]
    if files:
        parts.append("Changed files:\n  " + "\n  ".join(files))
    reply = str(getattr(tr, "reply", "") or "").strip()
    if reply:
        parts.append("Task summary:\n" + reply[:1200])
    try:
        from . import review
        diffs = review.diffs_from_results(
            getattr(tr, "results", None) or [], root=root)
        if diffs:
            lines: list[str] = []
            for diff in diffs[:20]:
                lines.append(f"--- {diff.rel} (+{diff.added}/-{diff.removed})")
                for row in diff.rows[:200]:
                    prefix = {"equal": " ", "insert": "+", "delete": "-",
                              "replace": "+", "skip": " "}.get(row.kind, " ")
                    text = row.b if row.kind in ("insert", "equal",
                                                 "replace") else row.a
                    lines.append(f"{prefix}{text}")
            if lines:
                parts.append("Diff snippet:\n" + "\n".join(lines))
    except Exception:
        pass
    return "\n\n".join(parts)[:4000]


def _run_verifier(client, condition: str, *, timeout_s: float = 5.0,
                  evidence: str = "", max_tokens: int = 256):
    """Optional fast scout/verifier check that ``condition`` holds.

    Only called when deterministic gates are green. Returns ``(met, reason)``;
    any timeout/error reports not-met but never marks the loop failed (the
    deterministic gates already passed). `evidence` carries the changed files,
    task summary and a diff snippet so the verifier sees the workspace state;
    `max_tokens` is raised (and thinking disabled) so reasoning models do not
    truncate mid-thought before emitting the YES/NO verdict.
    """
    if client is None:
        return None, "no verifier configured"
    prompt = (f"Condition: {condition}\n"
              "Did the workspace now satisfy this condition?")
    if evidence:
        prompt += f"\n\nWorkspace evidence:\n{evidence}"
    messages = [
        {"role": "system",
         "content": "You are a verifier. Reply YES if the condition is met, "
                    "NO otherwise, then one short reason."},
        {"role": "user", "content": prompt},
    ]
    chat = getattr(client, "chat", None)
    if not callable(chat):
        return None, "verifier client exposes no chat()"
    import threading as _threading
    result: list[str] = []

    def _call():
        try:
            kwargs = {"max_tokens": max_tokens, "stream": False}
            kwargs["disable_thinking"] = True
            result.append(str(chat(messages, **kwargs) or ""))
        except TypeError:
            # Older/mock clients without the thinking kwarg.
            result.append(str(chat(messages, max_tokens=max_tokens,
                                   stream=False) or ""))
        except Exception as exc:
            result.append(f"__error__:{exc}")

    t = _threading.Thread(target=_call, daemon=True)
    t.start()
    t.join(timeout_s)
    if t.is_alive():
        return None, "verifier timed out"
    reply = result[0] if result else "__error__:no reply"
    if reply.startswith("__error__:"):
        return None, reply
    lowered = reply.strip().lower()
    met = lowered.startswith("yes") or lowered.startswith("sí")
    return met, reply[:200]


def run_goal_loop(
    root: Path, cfg: Any, client: Any, idx: Any, spec: GoalSpec, *,
    session_store: Any = None, session_id: str = "",
    cancel_event: threading.Event | None = None,
    on_iteration: Callable[[GoalIteration], None] | None = None,
) -> GoalResult:
    """Run the continuous `/goal` loop and return a bounded :class:`GoalResult`.

    Raises ``sandbox.SandboxRefused`` when unattended execution has no active
    OS sandbox (D14). Budget, deadline, stall and cancellation caps are strict.
    """
    from . import sandbox

    root = Path(root)

    # D14: unattended execution requires an active OS sandbox.
    sandbox.enforce_unattended_gate(
        cfg,
        background=bool(getattr(cfg, "_goal_background", False)),
        requires_sandbox=(str(getattr(cfg, "permission_mode", "ask") or "ask")
                          in ("workspace-write", "danger")),
    )

    max_iterations = max(1, int(spec.max_iterations or 1))
    max_minutes = max(0.0, float(spec.max_minutes or 0.0))
    max_cost = float(spec.max_cost_usd or 0.0)
    if max_cost <= 0.0:
        try:
            max_cost = float(getattr(cfg, "max_cost", 0.0) or 0.0)
        except (TypeError, ValueError):
            max_cost = 0.0
    stop_on_stall = max(1, int(spec.stop_on_stall or 1))

    if max_minutes > 0:
        deadline = time.monotonic() + max_minutes * 60.0
        perf_deadline = time.perf_counter() + max_minutes * 60.0
    else:
        # max_minutes <= 0 means "no time limit" (the documented default for a
        # workflow goal node): leave the deadline uncapped instead of setting
        # it to `now`, which would expire before the first iteration (R1-10).
        deadline = None
        perf_deadline = 0.0
    budget = session_ctx.RunBudget(deadline_monotonic=deadline,
                                   max_cost_usd=max_cost)
    session_ctx.set_run_budget(budget, cfg)

    started = time.monotonic()
    iterations: list[GoalIteration] = []
    total_cost = 0.0
    final_checkpoint_id = ""
    failure_digest = ""
    last_fingerprint = ""
    stall_count = 0
    stop_reason = "goal_met"

    from . import checkpoints
    from . import loop
    from .agent import Agent

    if idx is None:
        from . import index as index_mod
        idx = index_mod.Index.load(root)

    # R-401 (C1): the /goal loop is autonomous -- there is no per-write human
    # review -- so it marks the config unattended for CAT_EXTERNAL_WRITE. The
    # write tools read this mark and refuse every external write fail-closed,
    # even when `allowed_write_roots` would otherwise match. Restored in
    # `finally` so a later interactive turn in the same session is unaffected.
    _prev_unattended = getattr(cfg, "_unattended", None)
    try:
        cfg._unattended = True
    except Exception:
        pass
    # Forward the caller's cancel_event into the task/config so `run_task` and
    # the underlying client stop promptly between steps (ARCH-10). Restored in
    # `finally`.
    _prev_cfg_cancel = getattr(cfg, "_cancel_event", None)
    _prev_client_cancel = getattr(client, "cancel_event", None)
    if cancel_event is not None:
        try:
            cfg._cancel_event = cancel_event
        except Exception:
            pass
        try:
            client.cancel_event = cancel_event
        except Exception:
            pass
    try:
        # B-40 / H5-38: evaluate the deterministic gates BEFORE the first LLM
        # turn. A condition with a deterministic predicate (an explicit
        # `verify_cmd`, or a named file path) that is ALREADY green short-
        # circuits with zero model calls -- there is nothing for the model to
        # do, and a scout verifier cannot overturn a filesystem/command verdict.
        has_predicate = bool(spec.verify_cmd) or bool(
            extract_goal_paths(spec.condition))
        if has_predicate:
            pre_green, _pre_report = _deterministic_precheck(root, cfg, spec)
            if pre_green and (not spec.use_scout_verifier
                              or bool(spec.verify_cmd)
                              or _is_pure_path_goal(spec.condition)):
                return GoalResult(
                    met=True, stop_reason="goal_met", iterations=(),
                    total_elapsed_s=time.monotonic() - started,
                    final_checkpoint_id="")
        for it in range(1, max_iterations + 1):
            if cancel_event is not None and cancel_event.is_set():
                stop_reason = "cancelled"
                break
            if max_minutes > 0 and (
                    time.monotonic() >= deadline
                    or time.perf_counter() >= perf_deadline):
                stop_reason = "deadline"
                break
            try:
                budget.check()
            except session_ctx.RunBudgetError:
                stop_reason = "budget_exceeded"
                break

            # Ratchet snapshot before each attempt.
            pre_checkpoint_id = ""
            try:
                cp = checkpoints.create_checkpoint(root, f"goal-iteration-{it}",
                                                   mode="auto")
                pre_checkpoint_id = cp.get("id") or cp.get("checkpoint_id") or ""
                final_checkpoint_id = pre_checkpoint_id
            except Exception:
                final_checkpoint_id = ""

            task = spec.condition
            if failure_digest:
                task = (f"{spec.condition}\n\n[Prior iteration failed with: "
                        f"{failure_digest[:600]} — fix it and re-run the gates.]")

            agent = Agent(idx, client, cfg)
            try:
                tr = loop.run_task(root, cfg, client, agent, idx, task,
                                   apply=True)
            except (KeyboardInterrupt, SystemExit):
                stop_reason = "cancelled"
                break
            except Exception as exc:
                tr = None
                failure_digest = f"task error: {exc}"

            # The task may have refreshed/re-rooted the index: carry it forward
            # so iterations 2..N never run on a stale index (ARCH-10).
            if tr is not None:
                try:
                    new_idx = getattr(tr, "idx", None)
                    if new_idx is not None:
                        idx = new_idx
                except Exception:
                    pass

            changed = list(getattr(tr, "changed", None) or []) if tr is not None else []
            task_ok = _task_ok(tr)
            green, gate_report, gate_fingerprint = _run_deterministic_gates(
                root, cfg, idx, spec, changed)

            verifier_met: bool | None = None
            verifier_reason = ""
            if green and spec.use_scout_verifier:
                from . import roles
                verifier_client = roles.client_for(cfg, "verifier", client)
                verifier_met, verifier_reason = _run_verifier(
                    verifier_client, spec.condition,
                    evidence=_verifier_evidence(root, changed, tr))

            goal_met = _goal_met(green, task_ok, verifier_met, tr)
            cost = _iteration_cost(tr, client)
            total_cost += cost
            elapsed = time.monotonic() - started

            # Stall detection: consecutive identical failure fingerprints.
            if not goal_met:
                fingerprint = gate_fingerprint or _fingerprint(failure_digest or gate_report)
                if fingerprint and fingerprint == last_fingerprint:
                    stall_count += 1
                else:
                    stall_count = 1
                last_fingerprint = fingerprint
            else:
                stall_count = 0
                last_fingerprint = ""

            iteration = GoalIteration(
                iteration=it, task_ok=task_ok, deterministic_green=green,
                verifier_met=verifier_met, verifier_reason=verifier_reason,
                changed_files=tuple(changed), cost_usd=cost, elapsed_s=elapsed,
                failure_fingerprint=last_fingerprint if not green else "",
                gate_report=_gate_report_text(gate_report) if not green else "",
            )

            # ARCH-10 / R8-NEW-13: roll the workspace back to the pre-iteration
            # checkpoint when the goal is NOT met, so a failed iteration's
            # broken partial edits never poison the next attempt, and mark
            # rolled-back files cleanly (distinct from surviving changed_files).
            if not goal_met and pre_checkpoint_id:
                try:
                    rb_res = checkpoints.restore_checkpoint(root, pre_checkpoint_id)
                    final_checkpoint_id = pre_checkpoint_id
                    if isinstance(rb_res, dict) and any(
                            k in rb_res for k in (
                                "restored", "deleted",
                                "restored_files", "deleted_files")):
                        rb_raw = (
                            list(rb_res.get("restored")
                                 or rb_res.get("restored_files") or [])
                            + list(rb_res.get("deleted")
                                   or rb_res.get("deleted_files") or [])
                        )
                    else:
                        rb_raw = list(changed)
                    rb_files = tuple(dict.fromkeys(
                        fileio.normalise_rel(str(p))
                        for p in rb_raw if str(p or "").strip()
                    ))
                    rb_ok = (isinstance(rb_res, dict)
                             and bool(rb_res.get("ok", True))) or (rb_res is None)
                    if rb_ok and (rb_files or changed):
                        if not rb_files and changed:
                            rb_files = tuple(dict.fromkeys(
                                fileio.normalise_rel(str(p))
                                for p in changed if str(p or "").strip()
                            ))
                        reverted_keys = {fileio.path_key(p) for p in rb_files}
                        kept_changed = tuple(
                            p for p in iteration.changed_files
                            if fileio.path_key(str(p)) not in reverted_keys
                        )
                        object.__setattr__(iteration, "changed_files", kept_changed)
                        object.__setattr__(iteration, "_rolled_back", True)
                        object.__setattr__(iteration, "_rolled_back_files", rb_files)
                except Exception:
                    pass

            iterations.append(iteration)
            if on_iteration is not None:
                try:
                    on_iteration(iteration)
                except Exception:
                    pass

            if session_store is not None and session_id:
                try:
                    store_id = session_id
                    if hasattr(session_store, "get_session"):
                        rec = session_store.get_session(session_id)
                        if rec is not None:
                            store_id = rec.session_id
                    session_store.append_turn(
                        store_id, "summary",
                        (f"goal iteration {it}: "
                         f"{'green' if green else 'red'} "
                         f"(verifier {verifier_met})"),
                        checkpoint_id=final_checkpoint_id,
                        model=str(getattr(cfg, "model", "") or ""),
                        profile=str(getattr(cfg, "active_profile", "") or ""),
                        cost_usd=cost,
                        metadata={"goal_iteration": it, "deterministic_green": green,
                                  "verifier_met": verifier_met,
                                  "changed_files": list(iteration.changed_files),
                                  "rolled_back": iteration.rolled_back,
                                  "rolled_back_files": list(iteration.rolled_back_files)})
                except Exception:
                    pass

            if goal_met:
                stop_reason = "goal_met"
                break
            if green and not task_ok:
                failure_digest = "deterministic gates passed but no work landed"
            elif not green:
                failure_digest = gate_report
            else:
                failure_digest = ""

            if stall_count >= stop_on_stall:
                stop_reason = "stalled"
                break
        else:
            # The loop exhausted every iteration without meeting the goal.
            stop_reason = "max_iterations"
    finally:
        try:
            cfg._unattended = _prev_unattended
        except Exception:
            pass
        if cancel_event is not None:
            try:
                cfg._cancel_event = _prev_cfg_cancel
            except Exception:
                pass
            try:
                client.cancel_event = _prev_client_cancel
            except Exception:
                pass

    total_elapsed = time.monotonic() - started
    return GoalResult(
        met=(stop_reason == "goal_met"),
        stop_reason=stop_reason,
        iterations=tuple(iterations),
        total_cost_usd=total_cost,
        total_elapsed_s=total_elapsed,
        final_checkpoint_id=final_checkpoint_id,
    )
