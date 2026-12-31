"""Gather / answer / tool execution phase (WP-8202a).

Owns the per-task inner loop: ``run_task``, ``_run_ladder``, ``_run_task_once``,
``_run_interleaved_task`` and ``run_investigation_task``, plus the specialist
routing, read-recovery and review helpers they share. The outer ``run_loop``
(coordinator) drives this phase through the monkeypatch-aware ``_loop_attr``
resolver.
"""

from __future__ import annotations

import copy
import json
import re
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from ... import action_log as action_log_mod
from ... import checkpoints as checkpoints_mod
from ... import diagnostics
from ... import events as events_mod
from ... import index as index_mod
from ... import review as review_mod
from ... import safety
from ... import security as security_mod
from ... import todo as todo_mod
from ... import fileio, trajectories, workspace
from ...edits import Result, parse_edits
from ...llm import (BudgetExceeded, CancelledError, LLMError,
                    RunCancelledError, SecretConfirmationRequired)

from ..planner import (
    _REMEDIATION_TITLE,
    _hybrid_evict,
    _hybrid_finish,
    _hybrid_stage1,
    hybrid_active,
)
from ..modes import is_extended_loop
from ..repair import (
    _emit_two_phase_close,
    _external_effect_paths,
    _note_baseline_lesson_run,
    _post_edit_tests,
)
from ..types import (
    TaskResult,
    _cancel_requested,
    _checkpoint_task,
    _emit_run_cancelled,
    _fire,
    _journal_append,
    _journal_close,
    _journal_open,
    _recover_atomic,
    _snapshot_stats,
    _suggest_escalation,
    _task_stats,
    _task_title,
    bind_agent_attempt,
    current_root_task_id,
    ensure_active_effect_root,
    fileio_norm,
    resume_task_lineage,
    safe_text,
    task_context,
    timeout_stop_info,
    timeout_stop_message,
    LoopServices,
)
from ..verify import (
    _capture_contract_baseline,
    _capture_dom_baseline,
    _capture_frontend_baseline,
    _capture_lang_baseline,
    _capture_static_baseline,
    _frontend_enabled,
    _infer_task_checks,
    _lang_gates_enabled,
    _lsp_gate_begin,
    _lsp_gate_settle,
    _post_edit_lint_incremental,
    _restore_task_checks,
    _run_tests,
    _static_enabled,
    _test_run_consent,
)
from .prepare import (
    _bind_task_checkpoints,
    _restore_backups,
    _rollback_attempt,
)
from .verify import (
    _collect_task_test_runs,
    _conditional_repair_miss,
    _decode_literal_escaped_newlines,
    _edit_refusal_head,
    _generated_test_issue,
    _is_conditional_repair_task,
    _is_noop,
    _is_verification_task,
    _live_kinds_of,
    _needs_visual_evidence,
    _normalize_numbered_edit_reply,
    _prose_collapse,
    _structured_files,
    _unusable_report,
    _workspace_fingerprint,
    _workspace_test_files,
    INVESTIGATE_SYSTEM,
    _VERDICT_BRIEF,
)


def _post_edit_tests_recorded(root, cfg, agent, idx, task, results, reply,
                              backup_dir, baseline, edit_files, *args, **kwargs):
    start_e, start_m = time.time(), time.monotonic()
    out = _svc._post_edit_tests(root, cfg, agent, idx, task, results,
                                reply, backup_dir, baseline, edit_files,
                                *args, **kwargs)
    tests_ok = None
    if isinstance(out, tuple) and len(out) >= 3:
        tests_ok = out[2]
    if tests_ok is not None and action_log_mod.recorder_for(cfg) is not None:
        end_e, end_m = time.time(), time.monotonic()
        action_log_mod.record(
            cfg, phase="verify", action="run_test",
            targets=list(edit_files or []),
            ok=(tests_ok is True) or (
                tests_ok is False
                and not bool(getattr(cfg, "_tests_infra_kind", ""))),
            start_epoch=start_e, start_mono=start_m,
            end_epoch=end_e, end_mono=end_m,
            meta={"test_like": True, "tests_ran": True,
                  "tests_ok": bool(tests_ok)})
    return out


def _run_tests_recorded(idx, cfg, files):
    start_e, start_m = time.time(), time.monotonic()
    out = _svc._run_tests(idx, cfg, files)
    if out is None or action_log_mod.recorder_for(cfg) is None:
        return out
    ok = False
    if isinstance(out, tuple) and out:
        ok = bool(out[0])
    elif isinstance(out, bool):
        ok = bool(out)
    end_e, end_m = time.time(), time.monotonic()
    action_log_mod.record(
        cfg, phase="verify", action="run_test", targets=list(files or []),
        ok=bool(ok), start_epoch=start_e, start_mono=start_m,
        end_epoch=end_e, end_mono=end_m,
        meta={"test_like": True, "baseline": True, "tests_ok": bool(ok)})
    return out


def _attach_result_telemetry(tr, cfg, root):
    if tr is None:
        return tr
    rec = action_log_mod.recorder_for(cfg)
    if rec is None:
        return tr
    try:
        rec.mark_task_start()
        changed = list(getattr(tr, "changed", None) or [])
        for r in (getattr(tr, "results", None) or ()):
            if getattr(r, "ok", False) and getattr(r, "file", ""):
                changed.append(r.file)
        fields = action_log_mod.telemetry_fields(
            rec, root=root, changed=changed,
            reply=getattr(tr, "reply", "") or "", mark_finished=True)
        entries = fields["action_log"]
        meta = fields["action_log_meta"]
        tr.action_log = entries
        tr.actions = list(entries)
        tr.action_log_meta = meta
        tr.action_log_truncated = bool(meta.get("truncated", False))
        tr.action_log_dropped = int(meta.get("dropped", 0) or 0)
        tr.first_useful_action = fields["first_useful_action"]
        tr.timestamps = fields["timestamps"]
        tr.replies = fields["replies"]
        tr.reply_sha256 = fields["reply_sha256"]
        tr.reply_chars = fields["reply_chars"]
    except Exception:
        pass
    return tr


def _report(results, dry_run: bool):
    """Print one edit-result line per file to stderr, with the unified
    diff(s) in dry-run mode.

    BUG-006: a batch can carry several Results for the SAME path -- two blocks
    on one file, or a failed draft followed by its repair -- and printing each
    verbatim showed contradictory ``[FAIL] foo.py`` and ``[ok ] foo.py`` lines
    for one file. Group by path and report the honest final status (with
    block counts when a file's blocks mixed). A failed block is never hidden
    behind an ``[ok ]`` line. A single-result file keeps its exact original
    line."""
    if not results:
        print("\n[no edit blocks in the reply]", file=sys.stderr)
        return
    print("", file=sys.stderr)
    groups: dict[str, list] = {}
    order: list[str] = []
    for r in results:
        key = fileio.normalise_rel(r.file or "") or str(r.file or "")
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(r)
    for key in order:
        rs = groups[key]
        if len(rs) == 1:
            r = rs[0]
            mark = "ok " if r.ok else "FAIL"
            print(f"[{mark}] {r.file}: {r.message}", file=sys.stderr)
            if r.ok and dry_run and r.diff:
                print(r.diff)
            continue
        ok_rs = [r for r in rs if r.ok]
        bad_rs = [r for r in rs if not r.ok]
        mark = "FAIL" if bad_rs else "ok "
        if ok_rs and bad_rs:
            last_bad = bad_rs[-1].message
            msg = (f"failed {len(bad_rs)} of {len(rs)} block(s); "
                   f"{len(ok_rs)} applied block(s) remain on disk -- "
                   f"{last_bad}")
        elif ok_rs:
            msg = f"applied {len(ok_rs)} block(s)"
        else:
            msg = bad_rs[-1].message
        print(f"[{mark}] {rs[-1].file}: {msg}", file=sys.stderr)
        if dry_run:
            for r in ok_rs:
                if r.diff:
                    print(r.diff)


# Answer-phase recovery. Small models sometimes emit another agent framework's
# tool-call syntax (Anthropic `<invoke name="read">`, `<tool_call>` /
# `<function=read>`) instead of search/replace blocks, usually because the
# task needs source the gather phase never read. The recovery parses those
# read requests, honours them from disk, and re-asks for the edit blocks.
_READ_INVOKE_RE = re.compile(
    r"<invoke\b[^>]*name\s*=\s*['\"]?read['\"]?[^>]*>(.*?)</invoke>",
    re.DOTALL | re.IGNORECASE)
# A reply can be cut off before the closing tag, so match up to the next
# opening tag or end-of-reply rather than requiring closure.
_READ_TOOLCALL_RE = re.compile(
    r"<tool_call>(.*?)(?=</tool_call>|<tool_call>|\Z)",
    re.DOTALL | re.IGNORECASE)
_TOOLCALL_IS_READ_RE = re.compile(
    r"function\s*=\s*read\b|<read\b|['\"]name['\"]\s*:\s*['\"]read['\"]",
    re.IGNORECASE)
# Qwen-style native tool calls often use a bare <read> wrapper and a
# <file_path> tag rather than Anthropic's <invoke>/<parameter> pair.
_READ_BLOCK_RE = re.compile(
    r"<read\b[^>]*>(.*?)(?=</read>|<read\b|\Z)",
    re.DOTALL | re.IGNORECASE)
_FILEPATH_PARAM_RE = re.compile(
    r"<parameter\b[^>]*name\s*=\s*['\"]file_path['\"][^>]*>\s*(.*?)\s*</parameter>",
    re.DOTALL | re.IGNORECASE)
_FILEPATH_EQ_PARAM_RE = re.compile(
    r"<parameter\s*=\s*file_path>\s*(.*?)\s*</parameter>",
    re.DOTALL | re.IGNORECASE)
_FILEPATH_TAG_RE = re.compile(
    r"<file_path\b[^>]*>\s*(.*?)\s*(?:</file_path>|(?=<)|\Z)",
    re.DOTALL | re.IGNORECASE)


def _file_param(body: str) -> str:
    """First file path in a tool-call body, across the common dialects."""
    for rx in (_FILEPATH_PARAM_RE, _FILEPATH_EQ_PARAM_RE, _FILEPATH_TAG_RE):
        m = rx.search(body or "")
        if m:
            path = m.group(1).strip().strip("`'\" \t\r\n")
            # A degenerate reply can repeat one path for thousands of
            # characters; that is not a real request.
            return path if len(path) <= 1000 else ""
    return ""


_MAX_RECOVERY_ROUNDS = 2
_MAX_RECOVERY_FILES = 4
_MAX_FILE_CHARS = 20000
_MAX_EXTRA_CHARS = 30000


def _read_requests(reply: str) -> list[str]:
    """Extract the file paths a reply asked to `read` via tool-call syntax,
    in reply order and de-duplicated. Empty when the reply has none."""
    found: list[tuple[int, str]] = []
    for m in _READ_INVOKE_RE.finditer(reply):
        path = _file_param(m.group(1))
        if path:
            found.append((m.start(), path))
    for m in _READ_TOOLCALL_RE.finditer(reply):
        body = m.group(1)
        # A body that names another tool is skipped so a requested write is
        # not mistaken for a read.
        if not _TOOLCALL_IS_READ_RE.search(body):
            continue
        path = _file_param(body)
        if path:
            found.append((m.start(), path))
    # A bare <read> block without a <tool_call> wrapper (Qwen's native shape).
    for m in _READ_BLOCK_RE.finditer(reply):
        path = _file_param(m.group(1))
        if path:
            found.append((m.start(), path))
    seen: set[str] = set()
    uniq = []
    for _, path in sorted(found):
        if path not in seen:
            seen.add(path)
            uniq.append(path)
    return uniq


def _honour_reads(root: Path, requests: list[str]) -> str:
    """Read the requested files from disk and return them as one SOURCE block.

    Paths are constrained to the project root: anything outside it (or
    unreadable) is reported as unavailable instead. Per-file and total
    character caps keep the re-ask inside the model's window."""
    try:
        base = root.resolve()
    except OSError:
        base = root.absolute()
    blocks: list[str] = []
    total = 0
    for rel in requests[:_MAX_RECOVERY_FILES]:
        name = str(rel).strip().strip("`'\"")
        if not name:
            continue
        try:
            p = (root / name).resolve()
            inside = p.is_relative_to(base)
        except (OSError, ValueError):
            inside = False
        if not inside or not p.is_file():
            blocks.append(f"### {name}\n[not readable]\n")
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            blocks.append(f"### {name}\n[not readable]\n")
            continue
        if len(text) > _MAX_FILE_CHARS:
            text = text[:_MAX_FILE_CHARS] + "\n[file truncated]\n"
        room = _MAX_EXTRA_CHARS - total
        if room <= 0:
            break
        text = text[:room]
        total += len(text)
        blocks.append(f"### {name}\n{text}\n")
    return "\n\n".join(blocks)


_NO_EDIT_TASK_RE = re.compile(
    r"(?im)\bdo not\s+(?:write|edit|modify|change)"
    r"(?:\s+or\s+(?:write|edit|modify|change))?\s+any\s+(?:file|files|"
    r"anything)(?=\s*(?:$|[.,;:!?\n]))"
    r"|\bwithout\s+(?:editing|writing|changing)\s+(?:any\s+)?"
    r"(?:files?|anything)\b"
    r"|\bno\s+edits?\s+to\s+(?:any\s+)?(?:files?|anything)\b"
    r"|(?:^|[.,;:\n])\s*(?:no\s+edits?|read[- ]only|report\s+only)"
    r"(?=\s*(?:$|[.,;:!?\n]))"
    r"|\band\s+report\s+only(?=\s*(?:$|[.,;:!?\n]))")

_INFORMATIONAL_TASK_RE = re.compile(
    r"(?i)^\s*(?:what|why|how|when|where|who|which|explain|describe|"
    r"summarize|summarise|tell\s+me|show\s+me|can\s+you\s+explain|"
    r"could\s+you\s+explain)\b")
_EDIT_INTENT_RE = re.compile(
    r"(?i)\b(?:add|change|edit|fix|implement|modify|remove|refactor|"
    r"rewrite|update|create|delete|rename|write|replace|move|convert|"
    r"migrate|optimize|optimise|build)\b")


def _recover_no_edit_reply(root: Path, agent, task: str, gathered: str,
                           reply: str, *, dry_run: bool, backup_dir,
                           answer_system: str | None = None):
    """Recover an answer reply that parsed to zero edit blocks (at most two
    rounds): if the model asked to READ files via tool-call syntax, honour
    the reads from disk and re-ask with that source; otherwise re-ask with an
    explicit 'no tools here, emit edit blocks' instruction. Returns
    (results, reply) from the first re-ask that produces blocks or declares
    "No changes", or None when every round came back empty.

    A task that asks for no edits at all ("report only", "do not edit") is
    already answered: one more model call cannot produce blocks it forbade,
    so the recovery is skipped and the prose answer stands."""
    if (_NO_EDIT_TASK_RE.search(task or "")
            or (dry_run and _INFORMATIONAL_TASK_RE.search(task or "")
                and not _EDIT_INTENT_RE.search(task or ""))):
        return None
    asked = _read_requests(reply)
    cfg = getattr(agent, "cfg", None)
    client = getattr(agent, "client", None)
    for _round in range(_MAX_RECOVERY_ROUNDS):
        if _svc._cancel_requested(cfg, client):
            _svc._emit_run_cancelled(root, cfg, "recover_no_edit_reply",
                                     task=(task or "")[:200])
            raise CancelledError("Stopped by user; no further work was done.")
        extra = _honour_reads(root, asked) if asked else ""
        asked = []
        if extra:
            print("\n[reply asked to read more files; read them and "
                  "re-asking]", file=sys.stderr)
        else:
            print("\n[reply had no edit blocks; re-asking with the edit "
                  "protocol]", file=sys.stderr)
        base = answer_system or "You are a Python code assistant."
        system = (base.rstrip()
                  + ("\n\n" if answer_system else " ")
                  + "In this FINAL answer phase no tools are available: you "
                  + "cannot read or write files directly. Complete the task "
                  + "with search/replace edit blocks for the source provided "
                  + "below.")
        task2 = (task + "\n\n"
                 "Your previous reply contained no edit blocks"
                 + (" (it only asked to read more files, which cannot be "
                    "fetched in this phase)" if extra else "")
                 + ". Produce the edit blocks now. If -- and only if -- no "
                   "edit is the correct outcome (the work is already done, "
                   "or editing would violate the goal), reply with ONE line "
                   "starting 'No changes:' and the reason; never emit a "
                   "block whose SEARCH and REPLACE are identical.")
        src = (gathered or "").strip()
        if extra:
            src = src + ("\n\n" if src else "") + \
                "EXTRA SOURCE READ FOR YOU\n\n" + extra
        raw = agent.answer(task2, src, system=system)
        results2, reply2 = agent.apply(raw, dry_run=dry_run, task=task,
                                       gathered=src, backup_dir=backup_dir)
        if results2:
            return results2, reply2
        if _svc._is_noop(reply2):
            # The re-ask took the "No changes: <reason>" escape hatch; hand
            # the declaration back so run_task/run_loop treat it as a
            # decision rather than pressing the model again.
            return [], reply2
        asked = _read_requests(raw)
    return None


def _review(root: Path, results, task: str, cfg, backup_dir, stamp: str,
            clauses=None, clause_texts=None) -> list:
    """Serve the side-by-side review page and return the results as they
    finally stand (the page writes on Apply, so this re-stamps each result).
    `clauses` (file -> clause ids) and `clause_texts` come from the requirement
    tracker so each file shows the task clause it serves (R8)."""
    review_root_id = current_root_task_id(cfg, root, mint=True)
    ensure_active_effect_root(root, review_root_id)
    diffs = review_mod.diffs_from_results(results, root, clauses=clauses,
                                          clause_texts=clause_texts)
    if not diffs:
        print("\n  No review page: no edit block applied cleanly.", file=sys.stderr)
        _svc._report(results, dry_run=True)
        return results
    nonce = review_mod.new_nonce()
    page = review_mod.build_page(diffs, task, cfg.model, cfg.active_profile,
                                 nonce, interactive=True, stamp=stamp,
                                 clause_texts=clause_texts)
    saved = review_mod.save(root, page, stamp)

    def writer():
        return review_mod.write_files(root, diffs, backup_dir)

    print(f"  review page: {saved}", file=sys.stderr)
    outcome, detail = review_mod.run(
        page, nonce, writer, port=cfg.review_port,
        open_browser=cfg.open_browser, timeout=cfg.review_timeout,
        on_url=lambda u: print(f"  waiting for sign-off at {u}", file=sys.stderr),
        diffs=diffs, task=task, clause_texts=clause_texts)

    if outcome == "applied":
        print(f"  {detail}", file=sys.stderr)
        # The sign-off is the Task's write: record its checkpoint now, so the
        # next run branches from exactly what the user accepted.
        checkpoints_mod.record_checkpoint(
            root, f"review: {task[:180]}", mode="task",
            enabled=bool(getattr(cfg, "checkpoints", True)),
            prefix="review checkpoint",
            root_task_id=review_root_id,
            on_error=lambda message: workspace.log_event(
                root, f"review checkpoint skipped: {message}", "WARN"))
        # A reviewer may sign off on only some files (the GUI can), dropping
        # the rest from `diffs`; only those were written.
        written = {
            fileio.path_key(d.rel, root=root)
            for d in diffs
            if not getattr(d, "removed_source", False)
        }
        return [replace(r, message="applied via review")
                if r.ok and fileio.path_key(r.file, root=root) in written
                else replace(r, message="not written (left out of the review)")
                if r.ok else r
                for r in results]
    print(f"  {detail}", file=sys.stderr)
    return [replace(r, message=f"not written ({outcome})") if r.ok else r
            for r in results]


def _stage_daemon_interleaved_preview(root: Path, results, task: str,
                                     cfg, backup_dir, stamp: str):
    """R15-F4: expose staged interleaved dry-run edits as a pending review
    handle on daemon sessions.

    The interleaved engine stages its edits in a VirtualWorkspace overlay for
    dry-run/review runs. On a daemon session a dry-run prompt used to print the
    staged proposal and drop it, so HTTP clients had no `pending_review_ids`
    entry to accept or reject. Staging the proposal into the session's durable
    ReviewQueue (non-blocking here; the review stays pending until an explicit
    /review decision) gives it a scoped review id while keeping the disk
    untouched. Returns the staged review or None when this is not a daemon
    session / there is nothing to stage.
    """
    from ... import session_ctx
    sess = session_ctx.current_session()
    if sess is None or str(getattr(sess, "mode", "")) != "daemon":
        return None
    queue = getattr(sess, "review_queue", None)
    if queue is None:
        return None
    has_listener = getattr(queue, "has_listener", None)
    if not ((callable(has_listener) and has_listener())
            or callable(getattr(queue, "listener", None))):
        return None
    diffs = review_mod.diffs_from_results(results, root)
    if not diffs:
        return None

    def writer():
        bdir = backup_dir
        if bdir is None and bool(getattr(cfg, "backup", False)):
            bdir = workspace.new_backup_dir(root, stamp, unique=True)
        return review_mod.write_files(root, diffs, bdir)

    ttl = float(getattr(cfg, "review_timeout", 1800) or 1800)
    try:
        return queue.stage(task=str(task or ""), diffs=diffs, writer=writer,
                           partial_ok=True, ttl_s=ttl)
    except Exception:
        return None


def _enforce_unified_escalation(root: Path, cfg, task: str, *, idx=None,
                                pinned_mode: str = "task",
                                previous_route: str = "") -> TaskResult | None:
    """Block a silent ask -> task/auto escalation before any mutating turn.

    Unified chat records the last resolved route on the config. When the new
    turn would move from read-only Q&A into edits/shell execution, ask
    :meth:`PolicyEngine.evaluate_escalation` for the verdict: `plan` denies
    hard, `ask` goes through the existing permission broker, and the looser
    modes allow it subject to managed policy/taint/sandbox ceilings.
    """
    previous = str(previous_route or "").strip().lower()
    if previous != "ask":
        return None
    try:
        from ... import intent_router
        decision = intent_router.route_intent(
            task, root, cfg, pinned_mode=pinned_mode,
            previous_route=previous)
    except Exception:
        return TaskResult(
            [], "Unified-chat intent router unavailable; refusing the "
            "mutating turn after read-only Q&A.", False, [], idx)
    if not decision.escalation_required:
        try:
            cfg._last_intent_route = decision.resolved_route
            cfg._last_intent_badge = decision.badge_label
        except Exception:
            pass
        return None
    try:
        from ... import policy as policy_mod
        verdict = policy_mod.PolicyEngine(
            cfg, root=root).evaluate_escalation(
                from_route=previous, to_route=decision.resolved_route,
                prompt_preview=task[:240])
    except Exception:
        return TaskResult(
            [], "Unified-chat escalation guard unavailable; refusing the "
            "mutating turn after read-only Q&A.", False, [], idx)
    if verdict.decision == "deny":
        return TaskResult(
            [], "Permission mode blocked the switch from read-only Q&A to "
            f"edits: {verdict.reason}", False, [], idx)
    if verdict.decision == "ask":
        allowed, message = security_mod.request_permission(
            security_mod.CAT_MODE_ESCALATION,
            "Unified chat: switch from read-only Q&A to edits",
            detail=task[:240], risk_level="medium",
            reason=verdict.reason, key="unified_chat_escalation",
            project_root=str(root or ""))
        if not allowed:
            return TaskResult(
                [], message or "Permission denied for the switch from "
                "read-only Q&A to edits.", False, [], idx)
    # WP-9306 §3: economy escalation admission (opt-in; inert without
    # cfg._economy_execution_state). Requires a concrete failed check,
    # insufficient evidence or bounded repeated no-progress, spends from the
    # root's escalation budget and carries a redacted record. The WP-9613
    # scoped-rescue consent flow above (policy verdict + permission broker)
    # is preserved unchanged.
    try:
        from ...tools import navigation as _nav_mod
        _eco_allowed, _eco_reason, _eco_record = _nav_mod.economy_escalation_gate(
            cfg,
            failed_check=str(getattr(cfg, "_task_escalation_reason", "") or ""),
            evidence=str(getattr(cfg, "_economy_escalation_evidence", "") or ""),
            no_progress=int(getattr(cfg, "_economy_no_progress", 0) or 0),
        )
        if not _eco_allowed:
            _remaining = (_eco_record or {}).get("remaining_limits") or {}
            return TaskResult(
                [], "Economy escalation refused "
                f"({_eco_reason}). Remaining root limits: {_remaining}",
                False, [], idx)
    except Exception:
        pass
    try:
        cfg._last_intent_route = decision.resolved_route
        cfg._last_intent_badge = decision.badge_label
    except Exception:
        pass
    return None


def run_investigation_task(root: Path, cfg, agent, idx, task: str, *,
                           answer_system: str | None = None) -> TaskResult:
    """Run a reproduction/diagnosis task whose deliverable is a report.

    No edits are expected or applied: the gather phase uses the normal tools
    (including `run`), then the answer phase reports findings in prose. If the
    model answers with tool-call syntax or nothing, the answer is retried once
    and then replaced by a stand-in built from the steps log and gathered
    evidence."""
    when = workspace.stamp()
    resume_task_lineage(root, cfg, task)
    bind_agent_attempt(agent, cfg)
    workspace.log_event(root, f"investigate: {safety.redact_secrets_only(task)}")
    todo_mod.clear(root)
    client = getattr(agent, "client", None)
    if _svc._cancel_requested(cfg, client):
        _svc._emit_run_cancelled(root, cfg, "investigate",
                                 task=(task or "")[:200])
        raise CancelledError("Stopped by user; no further work was done.")
    print("\n--- looking things up ---", file=sys.stderr)
    gathered = agent.gather(task)
    if _svc._cancel_requested(cfg, client):
        _svc._emit_run_cancelled(root, cfg, "investigate_answer",
                                 task=(task or "")[:200])
        raise CancelledError("Stopped by user; no further work was done.")
    print("--- reporting ---\n", file=sys.stderr)
    system = answer_system or INVESTIGATE_SYSTEM
    if answer_system is None and _svc._is_verification_task(_svc._task_title(task)):
        # Keyed off the clean title: the goal block quotes the spec, whose
        # verify words would otherwise put the brief on every investigation.
        system += _VERDICT_BRIEF
    reply = agent.answer(task, gathered,
                         system=system,
                         include_edit_format=False, stream=True)
    collapsed = _prose_collapse(reply)
    if collapsed:
        print("  [the answer collapsed into repeating phrases; "
              "regenerating it once]", file=sys.stderr)
        workspace.log_event(root, "answer collapsed into phrase repetition; "
                            "regenerating once", "WARN")
    if _unusable_report(reply) or collapsed:
        if _svc._cancel_requested(cfg, client):
            _svc._emit_run_cancelled(root, cfg, "investigate_retry",
                                     task=(task or "")[:200])
            raise CancelledError("Stopped by user; no further work was done.")
        # One retry absorbs transient empty completions and regenerates a
        # phrase-loop collapse before it reaches the context notes every
        # later task reads.
        if not collapsed:
            print("  [the answer phase returned no usable prose; "
                  "retrying once]", file=sys.stderr)
            workspace.log_event(root, "answer phase produced no prose "
                                "(empty, tool-calls-only, or a promise to "
                                "run the check later); retrying once", "WARN")
        retry = agent.answer(task, gathered,
                             system=system,
                             include_edit_format=False, stream=True)
        if (retry or "").strip() and not _unusable_report(retry):
            reply = retry
    steps_log = list(getattr(agent, "steps_log", []) or [])
    if _unusable_report(reply):
        steps = "\n".join(steps_log or ["(no steps)"])
        reply = ("No prose report was produced; the lookup phase recorded:\n\n"
                 + steps)
        evidence = (gathered or "").strip()
        if evidence:
            reply += "\n\nEVIDENCE\n" + evidence[:8000]
        workspace.log_event(root, "answer phase produced no prose even "
                            "after the retry; synthesized a steps-log "
                            "stand-in", "ERROR")
    session = None
    if cfg.log_sessions:
        session = workspace.write_session(
            root, safety.redact_secrets_only(task),
            steps_log, safety.redact_secrets_only(reply),
            [], None, when)
        print(f"[session: {session.relative_to(root)}]", file=sys.stderr)
    return _attach_result_telemetry(
        TaskResult([], reply, True, [], idx, session, steps_log,
                   live_ok=getattr(agent, "live_evidence_ok", None),
                   live_kinds=_live_kinds_of(agent)), cfg, root)


def _emit_model_swap(root, cfg, swap: dict) -> None:
    try:
        events_mod.get(root, cfg).emit("model_swap", **swap)
    except Exception:
        pass


def _specialist_route(root, cfg, client, agent, idx, task, is_repair=False):
    """Task-boundary specialist routing (TECHNIQUES.md #50): pick the
    profile whose specialty tags fit the task, hand the VRAM over cleanly,
    and return the (possibly new) client and agent. Never raises: routing
    is an optimization, and any failure keeps the worker. `agent` may be
    None (run_loop builds it after routing); a replaced agent keeps its
    forced-read targets."""
    from ... import roles as roles_mod
    try:
        if is_repair or not getattr(cfg, "auto_route_specialties", False):
            return client, agent
        resident = set()
        try:
            state = client.loaded_models() or {}
            resident = {m for m, st in state.items() if st == "loaded"}
        except Exception:
            pass
        resident.add(str(getattr(cfg, "model", "") or ""))
        name, tag = roles_mod.select_specialist_profile(
            task, idx, cfg, resident=resident)
        if not name:
            # No specialist for this task: give the card back to the worker
            # when a previous specialist still holds it.
            swap = roles_mod.restore_worker_client(cfg, client)
            if swap:
                _svc._emit_model_swap(root, cfg, swap)
            return client, agent
        new_client = roles_mod.switch_specialist_client(cfg, client, name)
        if new_client is client:
            return client, agent
        model = str(getattr(new_client.cfg, "model", "") or "")
        role = getattr(new_client, "active_model_role", None)
        if isinstance(role, dict):
            role["specialty"] = str(tag or "")
        print(f"\n[specialist router: switching worker to profile '{name}' "
              f"({model}) for specialty '{tag}']", file=sys.stderr)
        workspace.log_event(root, f"specialist router: profile '{name}' "
                                  f"({model}) for specialty '{tag}'")
        try:
            events_mod.get(root, cfg).emit(
                "specialist_routed", profile=name, model=model, specialty=tag)
        except Exception:
            pass
        swap = getattr(new_client, "_swap_info", None)
        if swap:
            new_client._swap_info = None
            _svc._emit_model_swap(root, cfg, swap)
        if agent is not None:
            import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
            fresh = Agent(idx, new_client, cfg)
            fresh.task_targets = getattr(agent, "task_targets", None)
            agent = fresh
        return new_client, agent
    except Exception as e:
        print(f"  [specialist routing skipped: {str(e)[:100]}]",
              file=sys.stderr)
        return client, agent


def _stamp_attempt(tr, cfg):
    """Stamp the active `TaskRunContext.attempt_id` onto the winning `TaskResult`."""
    if tr is not None:
        try:
            tr._attempt_id = int(getattr(task_context(cfg), "attempt_id", 1) or 1)
        except Exception:
            pass
    return tr


def _specialist_zero_edit_fallback(root, cfg, client, idx, task, tr, kw):
    """Retry a routed specialist's zero-edit task on the top coding specialist.

    BUG_HUNT #14 Finding #5: a specialist card (LFM2.5-24B-A2B for
    ``math_algorithms``) streamed unbounded hidden reasoning on a local server
    and finished Task 2 with 0 applied edits / 0 files written. The task then
    failed even though a strong coding specialist (Devstral-Small-2-24B,
    Qwen3-Coder-30B) was configured and idle. When the run was routed to a
    specialist profile and produced no edit at all, hand the task ONCE to the
    top-scoring local coding specialist that clears the ``edit_format``
    competence gate, then let the caller's normal failure path decide.

    Returns the original ``tr`` when routing did not happen, the task is not
    an edit task, the specialist did land edits, no coding fallback exists, or
    the fallback also produced nothing. Never raises."""
    from ... import roles as roles_mod
    try:
        role = getattr(client, "active_model_role", None)
        if not isinstance(role, dict) or role.get("role") != "specialist":
            return _stamp_attempt(tr, cfg)
        if not (kw.get("apply") and not kw.get("review")
                and not kw.get("is_repair")
                and kw.get("answer_system") is None):
            return _stamp_attempt(tr, cfg)
        if _svc._policy_denied(tr):
            return _stamp_attempt(tr, cfg)
        if getattr(tr, "budget_hit", False):
            return _stamp_attempt(tr, cfg)
        if any(r.ok for r in tr.results) or tr.changed:
            return _stamp_attempt(tr, cfg)
        if _svc._is_noop(tr.reply) or task.strip() == _REMEDIATION_TITLE:
            # A coherent "nothing to change" and a repair's sanctioned
            # conflict report are not stalls: the loop's own no-op paths judge
            # their evidence, and overriding a deliberate refusal would be
            # worse than the fallback.
            return _stamp_attempt(tr, cfg)
        _has_sec = hasattr(cfg, "max_task_seconds")
        _has_tok = hasattr(cfg, "max_task_completion_tokens")
        _has_calls = hasattr(cfg, "max_total_model_calls")
        _orig_sec = float(getattr(cfg, "max_task_seconds", 0) or 0)
        _orig_tok = int(getattr(cfg, "max_task_completion_tokens", 0) or 0)
        _orig_calls = int(getattr(cfg, "max_total_model_calls", 0) or 0)
        tr_stats = getattr(tr, "stats", None) or {}
        spent_sec = float(tr_stats.get("seconds", 0) or 0)
        spent_tok = int(tr_stats.get("completion_tokens", 0) or 0)
        spent_calls = int(tr_stats.get("calls", 0) or 0)
        exhausted = ""
        if _orig_sec > 0 and (_orig_sec - spent_sec) <= 0:
            exhausted = timeout_stop_message("max_task_seconds", _orig_sec)
        elif _orig_tok > 0 and (_orig_tok - spent_tok) <= 0:
            exhausted = (f"{spent_tok:,} output tokens >= "
                         f"max_task_completion_tokens={_orig_tok:,}")
        elif _orig_calls > 0 and (_orig_calls - spent_calls) <= 0:
            exhausted = f"{spent_calls} model calls >= max_total_model_calls={_orig_calls}"
        if exhausted:
            return _stamp_attempt(_mark_budget_exhausted(tr, exhausted), cfg)
        failed = str(role.get("profile") or "")
        fallback = roles_mod.select_coding_fallback(
            cfg, exclude=(failed,) if failed else ())
        if not fallback or fallback == failed:
            return _stamp_attempt(tr, cfg)
        fb = roles_mod.switch_specialist_client(cfg, client, fallback)
        if fb is client:
            return _stamp_attempt(tr, cfg)
        if _svc._cancel_requested(cfg, fb):
            _svc._emit_run_cancelled(root, cfg, "specialist_fallback",
                                     task=(task or "")[:200])
            raise CancelledError("Stopped by user; no further work was done.")
        model = str(getattr(fb.cfg, "model", "") or "")
        print(f"\n[specialist router: profile '{failed}' finished with 0 "
              f"applied edits / 0 files written; retrying the task once on "
              f"the top-scoring coding specialist '{fallback}' ({model})]",
              file=sys.stderr)
        workspace.log_event(
            root, f"specialist zero-edit fallback: '{failed}' -> "
                  f"'{fallback}' ({model})", "WARN")
        try:
            events_mod.get(root, cfg).emit(
                "specialist_fallback", failed_profile=failed,
                profile=fallback, model=model)
        except Exception:
            pass
        swap = getattr(fb, "_swap_info", None)
        if swap:
            fb._swap_info = None
            _svc._emit_model_swap(root, cfg, swap)
        import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
        try:
            if _orig_sec > 0:
                cfg.max_task_seconds = max(0.001, round(_orig_sec - spent_sec, 3))
            if _orig_tok > 0:
                cfg.max_task_completion_tokens = int(_orig_tok - spent_tok)
            if _orig_calls > 0:
                cfg.max_total_model_calls = int(_orig_calls - spent_calls)
            try:
                ctx = task_context(cfg)
                ctx.attempt_id = int(getattr(ctx, "attempt_id", 1) or 1) + 1
                cfg._attempt_id = ctx.attempt_id
            except Exception:
                pass
            tr2 = _svc._run_ladder(root, cfg, fb, Agent(idx, fb, cfg), idx, task, **kw)
            if (_svc._policy_denied(tr2) or any(r.ok for r in tr2.results)
                    or tr2.changed):
                return _stamp_attempt(tr2, cfg)
            print(f"  [coding-specialist fallback '{fallback}' produced no "
                  f"applied edits either]", file=sys.stderr)
        finally:
            if _has_sec:
                cfg.max_task_seconds = _orig_sec
            if _has_tok:
                cfg.max_task_completion_tokens = _orig_tok
            if _has_calls:
                cfg.max_total_model_calls = _orig_calls
    except (CancelledError, RunCancelledError, BudgetExceeded, KeyboardInterrupt):
        raise
    except Exception as e:
        print(f"  [specialist zero-edit fallback skipped: {str(e)[:100]}]",
              file=sys.stderr)
    return _stamp_attempt(tr, cfg)

_INTERLEAVED_CALL_FLOOR = 120

_INTERLEAVED_LIVE_TOOLS = ("run", "run_test", "browser", "screenshot")


def _interleaved_steps(res) -> list[str]:
    """A lookup-style action log synthesized from the interleaved transcript,
    so session files, the failure-memory tail and the GUI keep their familiar
    numbered step lines ("1. read pedacito/loop.py"). Handles both the native
    tool-call channel and the JSON text protocol."""
    steps: list[str] = []
    for m in getattr(res, "transcript", None) or []:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        calls: list[tuple[str, dict]] = []
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") if isinstance(tc, dict) else None
            fn = fn if isinstance(fn, dict) else {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            calls.append((str(fn.get("name") or ""),
                          args if isinstance(args, dict) else {}))
        if not calls and isinstance(m.get("content"), str):
            try:
                body = json.loads(m["content"])
            except Exception:
                body = None
            if isinstance(body, dict):
                if isinstance(body.get("tool"), str):
                    args = body.get("arguments")
                    calls.append((body["tool"],
                                  args if isinstance(args, dict) else {}))
                for tc in body.get("tool_calls") or []:
                    if isinstance(tc, dict) and isinstance(tc.get("tool"), str):
                        args = tc.get("arguments")
                        calls.append((tc["tool"],
                                      args if isinstance(args, dict) else {}))
        for name, args in calls:
            if not name:
                continue
            target = str(args.get("file") or args.get("path")
                         or args.get("pattern") or args.get("command")
                         or args.get("query") or "")
            steps.append(f"{len(steps) + 1}. {name}"
                         + (f" {target[:120]}" if target else ""))
    return steps


def _attach_post_edit_context(reply: str, post) -> str:
    """Append a ``post_edit`` hook's non-empty ``context`` to the reply so the
    hook's feedback reaches the follow-up/repair notes instead of being
    discarded (ARCH-19)."""
    ctx = str(getattr(post, "context", "") or "").strip()
    if not ctx:
        return reply
    note = "[post_edit hook output:\n" + ctx + "]"
    return (reply.rstrip() + "\n\n" + note) if reply else note


def _emit_loop_selected(root: Path, cfg, task: str, decision) -> None:
    """Record the one canonical loop_selected trace event for this task."""
    try:
        events_mod.get(root, cfg).emit(
            "loop_selected",
            mode=decision.mode,
            selected_loop=decision.mode,
            rationale=decision.rationale,
            signals=dict(decision.signals or {}),
            override_applied=bool(decision.override_applied),
            fallback_from=str(decision.fallback_from or ""),
            task=(task or "")[:200],
        )
    except Exception:
        pass


def _run_interleaved_task(root: Path, cfg, client, agent, idx, task: str, *,
                          apply: bool = True, review: bool = False,
                          capture=None,
                          loop_mode: str | None = None) -> TaskResult:
    """Run ONE task through the interleaved engine and adapt its result to
    the TaskResult contract run_loop, the CLI and the GUI already consume.

    run_task took the pre-run checkpoint already (checkpoint=None here);
    review/dry-run hand the staged edits to the SAME `_review` page the
    two_phase ladder uses, so sign-off, the GUI Review pane and the undo
    baseline behave identically. Events flow through `agent.events` (the
    JSONL log and the GUI feed both listen there); `on_event` stays None so
    nothing is emitted twice."""
    from ... import config as config_mod
    from ... import interleaved as interleaved_mod
    when = workspace.stamp()
    wants_write = apply or review
    backup_dir = (workspace.new_backup_dir(root, when, unique=True)
                  if wants_write and cfg.backup else None)
    t_started = time.time()
    usage0 = _snapshot_stats(client)
    workspace.log_event(
        root, f"task (interleaved): {safety.redact_secrets_only(task)}")
    todo_mod.clear(root)          # a fresh checklist per task, like two_phase
    pre = _svc._fire(cfg, root, "pre_task", task=task[:500])
    if pre.denied:
        # ARCH-19: a denied pre_task hook must abort the task, never be
        # discarded -- otherwise an interleaved run silently proceeds.
        print(f"  [task blocked by a pre_task hook: {pre.message}]",
              file=sys.stderr)
        workspace.log_event(
            root, f"task blocked by a pre_task hook: {pre.message}", "ERROR")
        return _stamp_attempt(
            TaskResult([], "", False, [], idx, None, [], ok=False,
                       settled=False, no_change_needed=False),
            cfg)
    try:
        if getattr(agent, "events", None) is None:
            agent.events = events_mod.get(root, cfg)
    except Exception:
        pass
    # Live evidence (run/run_test/browser/screenshot observations) comes from
    # the tool_result events; a temporary listener keeps the verdict without
    # parsing result text.
    live_kinds: list[str] = []

    def _live_note(kind, fields):
        if (kind == "tool_result" and fields.get("ok")
                and fields.get("name") in _INTERLEAVED_LIVE_TOOLS
                and fields["name"] not in live_kinds):
            live_kinds.append(fields["name"])

    elog = getattr(agent, "events", None)
    if elog is not None:
        elog.listeners.append(_live_note)
    # A generous call floor for fallback-valued caps; explicit caps stand.
    saved_calls = int(getattr(cfg, "max_total_model_calls", 0) or 0)
    sources = getattr(cfg, "sources", None)
    source = str(sources.get("max_total_model_calls", "default")) \
        if isinstance(sources, dict) else "default"
    raised = (not config_mod._is_explicit_limit(source)
              and saved_calls < _INTERLEAVED_CALL_FLOOR)
    if raised:
        cfg.max_total_model_calls = _INTERLEAVED_CALL_FLOOR
        if isinstance(sources, dict):
            sources["max_total_model_calls"] = "interleaved default"
    cancel_event = (getattr(cfg, "_cancel_event", None)
                    or getattr(client, "cancel_event", None))
    print("\n--- interleaved run ---", file=sys.stderr)
    try:
        _ikw = {}
        if loop_mode:
            _ikw["loop_mode"] = loop_mode
        res = interleaved_mod.run_interleaved(
            agent, task, apply=apply, review=review, checkpoint=None,
            cancel_event=cancel_event, on_event=None, backup_dir=backup_dir,
            **_ikw)
    finally:
        if elog is not None:
            try:
                elog.listeners.remove(_live_note)
            except ValueError:
                pass
        if raised:
            cfg.max_total_model_calls = saved_calls
            if isinstance(sources, dict):
                sources["max_total_model_calls"] = source
    # Honest timeout attribution: interleaved reports max_task_seconds as its
    # stop reason, and a progress_timeout surface error arrives as an LLMError.
    # A worker bound that set the child cancel_event may surface as generic
    # "cancelled"; the scheduler marks cfg._subagent_timeout_reason so that
    # timeout is distinguishable from a real user Stop.
    _res_stop = str(getattr(res, "stop_reason", "") or "")
    _res_err = str(getattr(res, "error", "") or "")
    _timeout_src = getattr(cfg, "_subagent_timeout_source", None)
    _preferred_timeout = str(
        getattr(cfg, "_subagent_timeout_reason", "") or ""
        or getattr(_timeout_src, "_subagent_timeout_reason", "") or ""
        or getattr(cfg, "_last_timeout_message", "") or "")
    _t_reason, _t_msg = timeout_stop_info(
        _res_stop, _res_err, cfg=cfg,
        preferred=_preferred_timeout,
        extra=str(getattr(res, "reply", "") or ""))
    if _t_reason:
        try:
            res.stop_reason = _t_reason
            res.error = _t_msg
        except Exception:
            pass
        _res_stop = _t_reason
        _res_err = _t_msg
    if capture is not None:
        # _ClientProxy intercepts chat/chat_stream, not chat_tools: record the
        # whole conversation as one trajectory entry instead.
        try:
            capture.note("interleaved", res.transcript, res.summary)
        except Exception:
            pass
    results = list(res.edit_results or [])
    applied = False
    previewed = None
    if review:
        results = _svc._review(root, results, task, cfg, backup_dir, when)
        applied = any(r.ok and "applied" in r.message for r in results)
    else:
        _svc._report(results, dry_run=not apply)
        applied = bool(apply and any(r.ok for r in results))
        if not apply and results:
            # R15-F4: keep an actionable scoped review handle for staged
            # interleaved dry-run proposals on daemon sessions.
            previewed = _stage_daemon_interleaved_preview(
                root, results, task, cfg, backup_dir, when)
        if apply and results and not applied:
            print(f"\n[NOTHING APPLIED: all {len(results)} edit target(s) "
                  "failed; zero files were changed]", file=sys.stderr)
            workspace.log_event(
                root, f"NOTHING APPLIED: all {len(results)} edit target(s) "
                      "failed", "ERROR")
    reply = (res.summary or "").strip()
    preview_rid = str(getattr(previewed, "review_id", "") or "")
    if preview_rid:
        note = f"[pending review: {preview_rid}]"
        reply = (reply + "\n\n" + note) if reply else note
    if res.error:
        reply = (reply + "\n\n" if reply else "") + f"[{res.error}]"
    external_effects = _surviving_task_external_effects(root, cfg, results)
    changed: list[str] = []
    if applied:
        reindex: list[str] = []
        for r in results:
            if not r.ok or str(r.message).startswith("not written"):
                continue
            if getattr(r, "deleted", False):
                try:
                    idx.forget(r.file)
                except Exception:
                    pass
                continue
            if _is_external_target(root, r.file):
                continue
            reindex.append(r.file)
            changed.append(r.file)
        # WP-8102: batch the reindex and save once (O(total files), not O(N)
        # full-index rewrites per edited file).
        try:
            idx = index_mod.reindex_files(idx, reindex, cfg)
        except Exception:
            pass               # a moved file re-indexes on next refresh
        agent.index = idx
    steps_log = _interleaved_steps(res)
    session = None
    if cfg.log_sessions:
        session = workspace.write_session(
            root, safety.redact_secrets_only(task),
            steps_log, safety.redact_secrets_only(reply),
            results, backup_dir, when)
        print(f"[session: {session.relative_to(root)}]", file=sys.stderr)
    stats = _task_stats(client, usage0, t_started)
    ok_n = sum(1 for r in results if r.ok)
    external_paths = _external_effect_paths(external_effects)
    external_receipts = [
        {key: effect.get(key) for key in (
            "target", "path", "operation", "sha256", "after_sha",
            "existed", "verified", "backup_id")
         if key in effect}
        for effect in external_effects
    ]
    # Only an actually applied write (or a surviving external effect) is
    # settled: a staged/rejected review or dry-run overlay is NOT a disk
    # change even though the interleaved engine reports `changed_files`.
    settled_now = bool(applied or external_effects)
    events_mod.get(root, cfg).emit(
        "task", task=task[:200], steps=len(steps_log), applied=applied,
        edits_ok=ok_n, edits_failed=len(results) - ok_n, changed=changed,
        settled=settled_now, external_effects=external_paths,
        external_effect_receipts=external_receipts,
        findings=[], answer_mode="interleaved", folds=res.folds, **stats)
    events_mod.get(root, cfg).emit(
        "result", _full=True, task=task[:200], reply=reply, applied=applied,
        settled=settled_now, external_effects=external_paths,
        external_effect_receipts=external_receipts,
        edits=[{"file": r.file, "ok": r.ok, "message": r.message,
                "diff": r.diff, "clauses": []} for r in results],
        clause_texts={}, unaccepted=[])
    try:
        security_mod.emit_post_run_notice(root, cfg, files=changed)
    except Exception:
        pass
    if stats.get("calls"):
        print(f"[task: {stats['calls']} calls, {stats['prompt_tokens']:,} "
              f"in / {stats['completion_tokens']:,} out tokens, cache hit "
              f"{stats['cache_hit']:.0%}"
              + (f", {stats['cache_write_tokens']:,} written to cache"
                 if stats.get("cache_write_tokens") else "")
              + (f", ${stats['cost']:.4f}" if stats.get("cost") else "")
              + f", {stats['seconds']:.0f}s]", file=sys.stderr)
    _svc._fire(cfg, root, "post_task", task=task[:300], applied=applied,
          files=changed, ok=ok_n, failed=len(results) - ok_n)
    # ARCH-17: propagate the interleaved engine's own verdict so a failed run
    # (gate errors, budget stop, no-progress) is NEVER re-read as succeeded by
    # campaign.py / goal_loop.py. `settled` = real changes landed;
    # `no_change_needed` = a clean finish that honestly concluded no change.
    res_ok = bool(getattr(res, "ok", False))
    settled = bool(applied or external_effects)
    no_change_needed = bool(
        res_ok and not settled
        and not getattr(res, "changed_files", None))
    _final_stop = str(getattr(res, "stop_reason", "") or "")
    tr = TaskResult(results, reply, applied, changed, idx, session,
                    steps_log, backup_dir=backup_dir,
                    live_ok=bool(live_kinds) if live_kinds else None,
                    live_kinds=tuple(live_kinds) if live_kinds else None,
                    stats=stats, tests_ok=res.tests_green,
                    budget_hit=bool(_final_stop in (
                        "max_task_seconds", "progress_timeout",
                        "max_task_completion_tokens",
                        "max_total_model_calls")),
                    budget_reason=_final_stop,
                    stop_reason=_final_stop,
                    schema_rejections=list(
                        getattr(agent, "schema_rejections", None) or []),
                    ok=res_ok, settled=settled,
                    no_change_needed=no_change_needed,
                    findings=[])
    for attr, value in (
            ("external_effects", external_paths),
            ("accepted_external_effects", external_paths),
            ("external_effect_receipts", external_receipts)):
        try:
            setattr(tr, attr, value)
        except Exception:
            pass
    if not res_ok and str(getattr(res, "error", "") or "").strip():
        try:
            setattr(tr, "terminal_error", str(res.error).strip())
        except Exception:
            pass
    if _t_reason:
        try:
            tr.terminal_error = _t_msg
        except Exception:
            pass
    return _attach_result_telemetry(
        _stamp_attempt(tr, cfg), cfg, root)


def _baseline_index(idx, root: Path):
    """BUG-010: the pre-edit baseline test subprocess must run in the SAME
    directory as the post-edit verification -- the task's `root` (--root) --
    never in whatever `idx.root` happens to carry. An embedded caller (GUI
    job, ACP session, library use) can hand over an index whose root is
    relative or stale; a relative cwd resolves against the PROCESS CWD, so
    the baseline would test the wrong tree while the post-edit check tests
    the right one. Anchor the index to the resolved task root (a shallow
    copy shares the caches, exactly like the shadow-copy path); when the
    roots already agree, the index rides along untouched."""
    anchored = Path(root).expanduser().resolve()
    try:
        if Path(idx.root).expanduser().resolve() == anchored:
            return idx
    except (AttributeError, TypeError, ValueError, OSError):
        pass
    out = copy.copy(idx)
    out.root = anchored
    return out


def _run_task_impl(root: Path, cfg, client, agent, idx, task: str, *,
                   apply: bool = True, review: bool = False,
                   answer_system: str | None = None,
                   is_repair: bool = False,
                   pinned: list | None = None,
                   images: list[dict] | None = None) -> TaskResult:
    """`_run_ladder`, plus failure memory: a task that ends without a usable
    edit is remembered (files looked at, why) so a similar later task is warned
    off the same dead end; a success clears the warning. Zero-edit runs are
    also counted per profile: once `escalation_zero_edit_runs` accumulate, the
    next task carries an escalation suggestion into its ladder.

    `pinned` is an optional explicit context list (`@file`, `Class.method`);
    the prompt's own @mentions are always parsed by Agent.gather.
    `images` is an optional list of normalized image attachment dicts.
    """
    # Explicit multi-model delegation in a direct task prompt (GUI Task,
    # TUI/CLI task, or one coordinator step): attach the deterministic
    # approved roster so gather dispatches task(role=..., profile=...) child
    # workers instead of running a single-model pass. No-op when the prompt
    # did not ask for delegation, allow_subagents is off, or a plan exists.
    if not is_repair:
        try:
            from ..planner import maybe_attach_delegation_plan
            maybe_attach_delegation_plan(
                task, cfg, auto=bool(getattr(cfg, "_auto_delegation", False)))
        except Exception:
            pass
    # Refresh the per-task child-launch / model-call deadline at every task
    # or repair-step entry. Multi-task Auto runs (and repairs after a task
    # that reached its per-task wall clock) otherwise inherit an exhausted
    # deadline and refuse trivial subprocesses with "run deadline passed
    # before the child launched". Whole-run caps are still never extended
    # (refresh_task_run_budget clamps to whole_run_deadline_monotonic).
    try:
        from ... import session_ctx
        if session_ctx.current_run_budget(cfg) is not None:
            from .prepare import refresh_task_run_budget
            refresh_task_run_budget(cfg, 0)
    except Exception:
        pass
    if getattr(cfg, "safe_mode", False):
        # Re-apply at the task boundary: a caller that flipped a capability
        # on after config load still cannot escape --safe-mode.
        from ... import config as config_mod
        config_mod.apply_safe_mode(cfg)
        apply = False
        review = False
    if (apply or review):
        from ...config.schema import capability_explicitly_disabled
        if capability_explicitly_disabled(cfg, "allow_write"):
            # WP-9900B: an explicit `allow_write = false` (Read-only preset)
            # must also fail closed for the two-phase answer path and review
            # staging, not only for live broker/gather tool calls.
            print("  [writes refused: config allow_write = false]",
                  file=sys.stderr)
            apply = False
            review = False
    blocked = _enforce_unified_escalation(
        root, cfg, task, idx=idx, pinned_mode="task",
        previous_route=str(getattr(cfg, "_last_intent_route", "") or ""))
    if blocked is not None:
        return _attach_result_telemetry(blocked, cfg, root)
    _rec = action_log_mod.recorder_for(cfg)
    if _rec is not None:
        _rec.mark_task_start()
    # Resume an interrupted root lineage before any checkpoint/context can
    # mint a fresh ownership id, and explicitly bind the worker agent to the
    # active attempt at this valid task boundary (warm RPC/ACP reuse).
    resume_task_lineage(root, cfg, task)
    bind_agent_attempt(agent, cfg)
    from ... import memory as memory_mod
    has_saved_pinned = hasattr(cfg, "_pinned_refs")
    saved_pinned = getattr(cfg, "_pinned_refs", None)
    if pinned is not None:
        cfg._pinned_refs = [str(p).lstrip("@").strip()
                            for p in pinned if str(p).strip()]
    has_saved_images = hasattr(cfg, "_task_images")
    saved_images = getattr(cfg, "_task_images", None)
    if images is not None:
        cfg._task_images = list(images)
    pre_entry = None
    try:
        journal = None
        if bool(apply) and not review:
            # A dry run / review leaves the tree byte-identical, so it must not
            # create `.pedacito/journal/...` either.
            journal = _svc._journal_open(root, cfg, task)
            if journal is not None:
                try:
                    cfg._task_journal = journal
                except Exception:
                    pass
        if _svc._cancel_requested(cfg, client):
            _svc._emit_run_cancelled(root, cfg, "task", task=(task or "")[:200])
            raise CancelledError("Stopped by user; no further work was done.")
        writes = bool(apply) and not review
        if apply or review:
            # A review task writes only after a human sign-off, but the state
            # before the proposal is exactly what an undo must restore, so the
            # baseline is recorded here and the accepted review adds its child.
            if writes:
                _svc._recover_atomic(root, cfg)
            try:
                pre_entry = _svc._checkpoint_task(
                    root, cfg, task, "pre", required=writes)
            except checkpoints_mod.CheckpointRequiredError as exc:
                msg = str(exc)
                print(f"\nERROR: {msg}", file=sys.stderr)
                try:
                    workspace.log_event(root, f"ERROR: {msg}", "ERROR")
                except Exception:
                    pass
                _svc._journal_close(cfg, status="failed")
                return _attach_result_telemetry(
                    TaskResult([], msg, False, [], idx, None, [],
                               ok=False, settled=False,
                               no_change_needed=False), cfg, root)
        if not getattr(cfg, "_auto_step", 0):
            # Standalone task (ask/chat/eval): no outer loop owns the static or
            # contract baseline, so drop any leftover one and let _run_task_once
            # record a fresh snapshot for this task.
            cfg._static_baseline = None
            cfg._contract_baseline = None
            cfg._dom_baseline = None
            cfg._frontend_baseline = None
            # Standalone tasks route here; run_loop routes before it builds the
            # agent (its _auto_step marker is set), so there is no double switch.
            client, agent = _svc._specialist_route(root, cfg, client, agent, idx,
                                              task, is_repair)
        # Opt-in trajectory export: wrap the client the task will actually use
        # (and the agent that owns it) so every gather/answer/repair call is the
        # real transcript. Capture is diagnostics: any failure here is ignored.
        capture = None
        try:
            capture = trajectories.begin(root, cfg, task, client)
            if capture is not None:
                client, agent = capture.install(client, agent)
        except Exception:
            capture = None

        def _finish_capture(result):
            """Write the trajectory; every failure is the capture's, not the
            task's. Kept here so a broken hook can never skip the task's return."""
            try:
                trajectories.finish(capture, root, cfg, result)
            except Exception:
                pass
        # Split-stage hybrid: the architect plans before the editor runs. Repair
        # rounds and scaffold/answer_system tasks keep their single-model path.
        # The interleaved engine plans and edits in one conversation, so it
        # skips the hybrid handoff entirely.
        from ... import config as config_mod
        ctx = task_context(cfg)
        loop_dec = None
        try:
            cfg._current_task = task
            loop_dec = config_mod.select_execution_loop(cfg, task=task)
            cfg._last_loop_decision = loop_dec
            cfg._execution_loop = (
                loop_dec.mode if is_extended_loop(loop_dec.mode) else "")
            _emit_loop_selected(root, cfg, task, loop_dec)
            cfg._loop_selected_task = (task or "")[:200]
        except Exception:
            loop_dec = None
        strategy_dec = None
        if bool(getattr(cfg, "adaptive_execution", False)):
            try:
                from ... import intent_router as _intent_router
                _profile = _intent_router.classify_task_profile(task, cfg=cfg)
                strategy_dec = _intent_router.select_execution_strategy(
                    _profile, cfg=cfg)
                _reason_clean = safety.scrub(
                    str(strategy_dec.strategy_reason or ""))[:200]
                _root_id_clean = safety.scrub(
                    str(getattr(ctx, "root_task_id", "") or ""))[:120]
                _task_id_clean = safety.scrub(
                    str(getattr(ctx, "task_id", "") or ""))[:120]
                try:
                    events_mod.get(root, cfg).emit(
                        "strategy_selected",
                        strategy=strategy_dec.strategy,
                        execution_mode=strategy_dec.execution_mode,
                        strategy_reason=_reason_clean,
                        root_task_id=_root_id_clean,
                        task_id=_task_id_clean,
                        attempt_id=int(getattr(ctx, "attempt_id", 1) or 1),
                        scope=_profile.scope,
                        risk=_profile.risk,
                        mechanical=_profile.mechanical,
                        ambiguous=_profile.ambiguous,
                        acceptance_kind=_profile.acceptance_kind,
                    )
                except Exception:
                    pass
                try:
                    ctx.extra["strategy_decision"] = strategy_dec.to_dict()
                    cfg._last_strategy_decision = strategy_dec
                except Exception:
                    pass
            except Exception:
                strategy_dec = None
        loop_mode = None
        if answer_system is not None:
            interleaved = False
        elif strategy_dec is not None:
            _smode = str(getattr(strategy_dec, "execution_mode", "") or "")
            if is_extended_loop(_smode):
                interleaved = True
                loop_mode = _smode
                cfg._execution_loop = _smode
            else:
                interleaved = _smode == "interleaved"
        else:
            _selected = (loop_dec.mode if loop_dec is not None
                         else config_mod.resolve_execution_mode(cfg))
            if is_extended_loop(_selected):
                try:
                    from ...config.budgets import _grammar_only_card
                except Exception:
                    def _grammar_only_card(_cfg):
                        return False
                if (_selected == "micro_step"
                        and _grammar_only_card(cfg)):
                    # Grammar-only local models keep the two_phase ladder;
                    # cfg._execution_loop still activates its micro ratchet
                    # guards and deterministic verdict path.
                    interleaved = False
                    cfg._execution_loop = _selected
                else:
                    interleaved = True
                    loop_mode = _selected
            else:
                interleaved = _selected == "interleaved"
        hybrid = None
        if ((apply or review) and not is_repair and answer_system is None
                and not interleaved and _svc.hybrid_active(cfg)):
            # W057: preflight the architect planning prompt before model swap
            # or warmup so an oversized prompt never dispatches to the architect.
            _arch_ok = True
            try:
                from ... import roles as _roles_mod
                from ..answer import preflight_context_budget as _preflight_ctx
                from ..planner import _HYBRID_SYSTEM as _ARCH_SYS
                _arch_cfg = _roles_mod.resolve_model_config(
                    cfg,
                    str(getattr(cfg, "architect_provider", "") or "").strip(),
                    str(getattr(cfg, "architect_model", "") or "").strip(),
                ) or cfg
                try:
                    _arch_map, _ = (agent._map(task) if agent is not None
                                    else idx.map_for_prompt(_arch_cfg, task=task))
                except Exception:
                    _arch_map = ""
                _arch_msgs = [
                    {"role": "system", "content": _ARCH_SYS},
                    {"role": "user", "content":
                     f"TASK:\n{task}\n\nPROJECT MAP:\n{_arch_map}\n\n"
                     "Write the HYBRID_BLUEPRINT for this task now."},
                ]
                _preflight_ctx(
                    _arch_cfg, None, _arch_msgs,
                    int(getattr(_arch_cfg, "max_tokens_plan", 2000) or 2000),
                    phase="planning", task=task,
                    min_reply_tokens=256, allow_shrink_reply=True,
                )
            except LLMError as _arch_exc:
                _arch_ok = False
                print(f"[hybrid] architect preflight refused "
                      f"({str(_arch_exc).splitlines()[0][:120]}); the editor runs alone",
                      file=sys.stderr)
            except Exception:
                _arch_ok = True
            if _arch_ok:
                hybrid = _svc._hybrid_stage1(root, cfg, client, agent, idx, task)
        saved_mode = getattr(cfg, "answer_mode", "")
        if hybrid is not None:
            # Stage 1 -> 2 handoff: give the editor's server the VRAM, then
            # inject the blueprint. Continue mode reuses only the gather
            # conversation, so Stage 2 must rebuild its context to see the plan.
            _svc._hybrid_evict(cfg, str(getattr(hybrid["client"].cfg, "base_url", "") or ""),
                          str(getattr(cfg, "base_url", "") or ""))
            label = f"Hybrid Stage 2 (Editor): {cfg.model}"
            print(f"\n[{label}]", file=sys.stderr)
            workspace.log_event(root, label)
            try:
                events_mod.get(root, cfg).emit(
                    "hybrid_stage", stage=2, role="editor",
                    model=str(getattr(cfg, "model", "") or ""),
                    provider=str(getattr(cfg, "active_profile", "") or ""),
                    label=label)
            except Exception:
                pass
            cfg._hybrid_blueprint = hybrid["blueprint"]
            cfg.answer_mode = "rebuild"
        try:
            if interleaved:
                _ikw = {}
                if loop_mode:
                    _ikw["loop_mode"] = loop_mode
                tr = _svc._run_interleaved_task(root, cfg, client, agent, idx, task,
                                           apply=apply, review=review,
                                           capture=capture, **_ikw)
            else:
                tr = _svc._run_ladder(root, cfg, client, agent, idx, task, apply=apply,
                                 review=review, answer_system=answer_system,
                                 is_repair=is_repair)
        except BaseException:
            # A cancelled or failed run still leaves the exchanged messages that
            # did happen; write them before propagating the original exception.
            _finish_capture(None)
            raise
        finally:
            if hybrid is not None:
                cfg.answer_mode = saved_mode
                cfg._hybrid_blueprint = ""
        if hybrid is not None:
            _svc._hybrid_finish(root, cfg, client, hybrid, tr)
        if not interleaved:
            # The zero-edit fallback re-runs _run_ladder on another model; the
            # interleaved engine already owns its own retries and escalation.
            tr = _svc._specialist_zero_edit_fallback(
                root, cfg, client, idx, task, tr,
                dict(apply=apply, review=review, answer_system=answer_system,
                     is_repair=is_repair))
        if answer_system is not None or review or not getattr(cfg, "use_memory", True):
            if writes:
                post_entry = _svc._checkpoint_task(
                    root, cfg, task, "post")
                _bind_task_checkpoints(tr, pre_entry, post_entry)
            bind_agent_attempt(agent, cfg)
            _finish_capture(tr)
            return _attach_result_telemetry(tr, cfg, root)
        try:
            if any(r.ok for r in tr.results) or tr.changed \
                    or _svc._is_noop(tr.reply) \
                    or getattr(tr, "no_change_needed", False):
                # B-22: a clean no-change finish (a read-only question that
                # honestly concluded no edit) is NOT a zero-edit failure --
                # it must not increment the consecutive zero-edit escalation
                # counter, nor poison the attempt/lesson ledger.
                memory_mod.clear_attempts(root, task)
                memory_mod.clear_zero_edit(root, cfg)
                # The profile un-stuck itself: drop this task's lease strikes and
                # any escalation suggestion its earlier failures queued up.
                strikes = getattr(cfg, "_lease_strikes", None)
                if strikes:
                    strikes.pop(" ".join((task or "").split())[:200], None)
                if getattr(cfg, "_pending_escalation_reason", ""):
                    cfg._pending_escalation_reason = ""
            else:
                looked = [ln.split(None, 2)[-1][:60] for ln in tr.steps
                          if " read " in f" {ln} "][:4]
                why = ("fabricated edits" if tr.fabricated
                       else "no valid edit was produced")
                memory_mod.note_attempt(root, task, why, looked)
                threshold = int(getattr(cfg, "escalation_zero_edit_runs", 3) or 0)
                if threshold > 0:
                    n = memory_mod.note_zero_edit(root, cfg)
                    if n >= threshold:
                        profile = getattr(cfg, "active_profile", "") or "(default)"
                        _svc._suggest_escalation(
                            root, cfg,
                            f"{n} consecutive zero-edit runs on profile "
                            f"'{profile}'; a stronger model may succeed where "
                            "this one keeps producing no usable edit",
                            pending=True)
        except Exception:
            pass
        if writes:
            post_entry = _svc._checkpoint_task(
                root, cfg, task, "post")
            _bind_task_checkpoints(tr, pre_entry, post_entry)
        bind_agent_attempt(agent, cfg)
        _finish_capture(tr)
        return _attach_result_telemetry(tr, cfg, root)
    finally:
        # Record the terminal journal entry before the deadline is cleared, so
        # a task that ends (or crashes into this finally) is never left as an
        # incomplete task for crash recovery. The outcome reflects HOW the task
        # ended: a propagating cancellation is "cancelled", any other exception
        # "failed", and a clean return "completed".
        exc_type = sys.exc_info()[0]
        if exc_type is None:
            status = "completed"
        elif issubclass(exc_type, (CancelledError, KeyboardInterrupt)):
            # CancelledError/RunCancelledError and a KeyboardInterrupt from the
            # Stop thread are both user cancellations, not failures.
            status = "cancelled"
            if pre_entry is not None and getattr(cfg, "checkpoints", True):
                try:
                    from ... import checkpoints as _ckpts
                    cancel_root_id = ""
                    if isinstance(pre_entry, dict):
                        cancel_root_id = str(
                            pre_entry.get("root_task_id") or "").strip()
                    if not cancel_root_id:
                        cancel_root_id = current_root_task_id(
                            cfg, root, mint=True)
                    ensure_active_effect_root(root, cancel_root_id)
                    cancel_wal_id = ""
                    cancel_journal = getattr(cfg, "_task_journal", None)
                    if cancel_journal is not None:
                        cancel_wal_id = str(
                            getattr(cancel_journal, "wal_id", "") or "")
                    _ckpts.record_cancelled_checkpoint(
                        root, f"cancelled: {task[:60]}", mode="cancelled",
                        wal_id=cancel_wal_id,
                        root_task_id=cancel_root_id,
                    )
                except Exception:
                    pass
        else:
            status = "failed"
        _svc._journal_close(cfg, status=status)
        # The task's wall-clock budget is over: clear the deadline so the next
        # task's (or a post-task summary refresh's) requests are not clamped
        # by a stale deadline.
        try:
            cfg._task_deadline = 0.0
        except Exception:
            pass
        if pinned is not None:
            if has_saved_pinned:
                cfg._pinned_refs = saved_pinned
            elif hasattr(cfg, "_pinned_refs"):
                delattr(cfg, "_pinned_refs")
        if images is not None:
            if has_saved_images:
                cfg._task_images = saved_images
            elif hasattr(cfg, "_task_images"):
                delattr(cfg, "_task_images")


def run_task(root: Path, cfg, client, agent, idx, task: str, *,
             apply: bool = True, review: bool = False,
             answer_system: str | None = None,
             is_repair: bool = False,
             pinned: list | None = None,
             images: list[dict] | None = None) -> TaskResult:
    """Run one task; opt-in critic hook runs once before final completion.

    ``cfg.critic_pass`` is off by default, so the hook is a single truthy
    branch with zero imports, events or output.  When enabled, one bounded
    read-only critic turn runs on the final TaskResult (after the task
    ladder, so retries never multiply critic turns), attaches
    ``tr.critic_result`` and flags gaps without starting a retry loop.
    """
    tr = None
    try:
        cfg._last_timeout_reason = ""
        cfg._last_timeout_message = ""
    except Exception:
        pass
    for _secret_try in range(2):
        try:
            tr = _run_task_impl(
                root, cfg, client, agent, idx, task, apply=apply, review=review,
                answer_system=answer_system, is_repair=is_repair, pinned=pinned,
                images=images)
            break
        except SecretConfirmationRequired as _sec_exc:
            _action = security_mod.resolve_outbound_secret_confirmation(
                _sec_exc.findings, getattr(_sec_exc, "host", ""), cfg,
                root=root)
            if _action == security_mod.SECRET_DECISION_CANCEL:
                raise CancelledError(
                    "Cancelled: outbound secrets were not approved for "
                    "sending.") from _sec_exc
            if _secret_try:
                raise
    if bool(getattr(cfg, "critic_pass", False)):
        try:
            from .finalize import maybe_run_critic
            maybe_run_critic(cfg, root, tr, task=task, client=client)
        except Exception:
            pass
    return tr


def _policy_denied(tr) -> bool:
    """True when a result explicitly says the requested action was policy-blocked
    or denied by the user (R13-F3: an explicit denial is terminal too)."""
    if any(getattr(f, "kind", "") == "gather_refusal"
           for f in (getattr(tr, "findings", None) or ())):
        return True
    for result in (getattr(tr, "results", None) or ()):
        msg = str(getattr(result, "message", "") or "").lower()
        if "denied by policy" in msg or "permission denied by user" in msg:
            return True
    return False


def _run_ladder(root: Path, cfg, client, agent, idx, task: str, *,
                apply: bool = True, review: bool = False,
                answer_system: str | None = None,
                is_repair: bool = False) -> TaskResult:
    """Run a task ladder while keeping inferred verification flags task-local."""
    saved_checks: dict[str, bool] | None = None
    try:
        if apply and not review and not is_repair:
            saved_checks = _svc._infer_task_checks(root, cfg, task)
        return _run_ladder_inner(
            root, cfg, client, agent, idx, task, apply=apply, review=review,
            answer_system=answer_system, is_repair=is_repair)
    finally:
        _svc._restore_task_checks(cfg, saved_checks)


def _mark_budget_exhausted(tr, reason: str):
    """Safely annotate `tr` with `budget_hit=True` and `budget_reason`."""
    if tr is None:
        return tr
    if getattr(tr, "budget_hit", False):
        return tr
    try:
        return replace(tr, budget_hit=True,
                       budget_reason=str(reason or "task_budget"))
    except TypeError:
        try:
            tr.budget_hit = True
            tr.budget_reason = str(reason or "task_budget")
        except Exception:
            pass
        return tr


def _run_ladder_inner(root: Path, cfg, client, agent, idx, task: str, *,
                apply: bool = True, review: bool = False,
                answer_system: str | None = None,
                is_repair: bool = False) -> TaskResult:
    """`_run_task_once`, plus the bounded recovery ladder: an unreachable or
    failing worker falls over to the `fallback` role's model, and a task that
    ends with NO edit applied gets one more attempt on the `escalate` role's
    (stronger) model. A recorded escalation reason (two no-progress leases, a
    semantic test failure that outlived the repair rounds, or the per-profile
    zero-edit statistic) earns the same retry even when edits DID land -- a
    patch that applies but does not work is still a failed task. Each rung is
    used at most once per task, and only when that role is configured, so a
    local model's bad day cannot silently burn a hosted budget. When no
    distinct `escalate` role exists, a fired reason earns ONE same-model
    retry with the edit style flipped (#49) instead of nothing."""
    from ... import roles as roles_mod
    ctx = task_context(cfg)
    try:
        ctx.attempt_id = max(1, int(getattr(ctx, "attempt_id", 1) or 1))
        cfg._attempt_id = ctx.attempt_id
    except Exception:
        pass
    bind_agent_attempt(agent, cfg, int(getattr(ctx, "attempt_id", 1) or 1))

    _has_sec = hasattr(cfg, "max_task_seconds")
    _has_tok = hasattr(cfg, "max_task_completion_tokens")
    _has_calls = hasattr(cfg, "max_total_model_calls")
    _orig_sec = float(getattr(cfg, "max_task_seconds", 0) or 0)
    _orig_tok = int(getattr(cfg, "max_task_completion_tokens", 0) or 0)
    _orig_calls = int(getattr(cfg, "max_total_model_calls", 0) or 0)
    _ladder_t0 = time.monotonic()
    _stats0_by_client: dict[int, dict] = {}
    _cum_tok = 0
    _cum_calls = 0

    def _snap(c) -> dict:
        if c is None:
            return {}
        cid = id(c)
        if cid not in _stats0_by_client:
            _stats0_by_client[cid] = _snapshot_stats(c)
        return _stats0_by_client[cid]

    def _prepare_next_attempt(prev_client, next_client, tr=None) -> str:
        """Carry remaining budgets across a ladder transition and advance attempt_id.

        Returns an exhaustion reason string if the task's budget is already spent;
        otherwise updates `cfg` with remaining caps, checks cancellation, and
        monotonically increments `ctx.attempt_id`."""
        nonlocal _cum_tok, _cum_calls
        st_now = _snapshot_stats(prev_client)
        st_0 = _stats0_by_client.get(id(prev_client), {})
        c_tok = max(0, int(st_now.get("completion_tokens", 0) or 0)
                    - int(st_0.get("completion_tokens", 0) or 0))
        c_calls = max(0, int(st_now.get("calls", 0) or 0)
                      - int(st_0.get("calls", 0) or 0))
        if prev_client is not None:
            _stats0_by_client[id(prev_client)] = st_now
        tr_stats = (getattr(tr, "stats", None) or {}) if tr is not None else {}
        t_tok = int(tr_stats.get("completion_tokens", 0) or 0)
        t_calls = int(tr_stats.get("calls", 0) or 0)
        t_sec = float(tr_stats.get("seconds", 0) or 0)
        _cum_tok += max(c_tok, t_tok)
        _cum_calls += max(c_calls, t_calls)
        spent_sec = max(max(0.0, time.monotonic() - _ladder_t0), t_sec)

        if _orig_sec > 0:
            rem_sec = _orig_sec - spent_sec
            if rem_sec <= 0:
                return timeout_stop_message("max_task_seconds", _orig_sec)
            cfg.max_task_seconds = max(0.001, round(rem_sec, 3))
        if _orig_tok > 0:
            rem_tok = _orig_tok - _cum_tok
            if rem_tok <= 0:
                return (f"{_cum_tok:,} output tokens >= "
                        f"max_task_completion_tokens={_orig_tok:,}")
            cfg.max_task_completion_tokens = int(rem_tok)
        if _orig_calls > 0:
            rem_calls = _orig_calls - _cum_calls
            if rem_calls <= 0:
                return f"{_cum_calls} model calls >= max_total_model_calls={_orig_calls}"
            cfg.max_total_model_calls = int(rem_calls)

        if _svc._cancel_requested(cfg, next_client):
            _svc._emit_run_cancelled(root, cfg, "ladder_transition",
                                     task=(task or "")[:200])
            raise CancelledError("Stopped by user; no further work was done.")

        _snap(next_client)
        try:
            ctx.attempt_id = int(getattr(ctx, "attempt_id", 1) or 1) + 1
            cfg._attempt_id = ctx.attempt_id
        except Exception:
            pass
        return ""

    _snap(client)
    try:
        _reset_task_evidence(cfg)     # a fresh task mutation/effect ledger
        # R13-F3: an explicit denial is terminal for the current task, but
        # must not leak into the next independent task/attempt ladder.
        try:
            cfg._task_permission_denials = {}
        except Exception:
            pass
        # Files that exist BEFORE this task's gather: the repair test-lock (#46)
        # protects exactly these test files, never ones the task itself creates.
        _files = getattr(idx, "files", None)
        cfg._task_preexisting = ({fileio.path_key(f) for f in _files}
                                 if _files is not None else None)
        # A reason queued by the previous task's failure memory (the zero-edit
        # statistic) carries into this task; reasons recorded DURING this task
        # (lease strikes, semantic failures) join it, first reason wins.
        cfg._task_escalation_reason = getattr(cfg, "_pending_escalation_reason", "")
        cfg._pending_escalation_reason = ""
        kw = dict(apply=apply, review=review, answer_system=answer_system,
                  is_repair=is_repair)
        # Proactive two-path escalation (arXiv:2611.16414): a structurally complex
        # task goes straight to the `escalate` role, skipping the worker attempt.
        # Off by default (cfg.proactive_escalation), so reactive-only escalation
        # is byte-for-byte unchanged.
        if getattr(cfg, "proactive_escalation", False):
            esc = roles_mod.client_for(cfg, "escalate", client)
            reason = roles_mod.proactive_escalation_reason(cfg, task, idx)
            if reason and esc is not client and apply and not review:
                print(f"\n[proactive escalation: {reason}; running on the "
                      "`escalate` role's model]", file=sys.stderr)
                workspace.log_event(root, f"proactive escalation to the escalate "
                                          f"role: {reason}", "WARN")
                import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
                _reset_task_evidence(cfg)
                _snap(esc)
                try:
                    return _stamp_attempt(
                        _svc._run_task_once(root, cfg, esc, Agent(idx, esc, cfg), idx,
                                            task, **kw),
                        cfg)
                except (CancelledError, RunCancelledError, KeyboardInterrupt):
                    # A Stop must never silently fall back to a worker run.
                    raise
                except LLMError as e:
                    # The escalate model is unreachable mid-run: fall back to the
                    # ordinary worker ladder rather than dropping the task.
                    exhausted = _prepare_next_attempt(esc, client)
                    if exhausted:
                        raise BudgetExceeded(f"budget_exhausted: {exhausted}") from e
                    print(f"[proactive escalation failed ({str(e).splitlines()[0][:100]})"
                          f"; running on the worker]", file=sys.stderr)
            if reason and esc is not client:
                # A dry run / review still records the suggestion for telemetry.
                cfg._task_escalation_reason = reason
        try:
            tr = _svc._run_task_once(root, cfg, client, agent, idx, task, **kw)
        except (BudgetExceeded, CancelledError, RunCancelledError, KeyboardInterrupt):
            raise
        except LLMError as e:
            fb = roles_mod.client_for(cfg, "fallback", client)
            if fb is client:
                raise
            exhausted = _prepare_next_attempt(client, fb)
            if exhausted:
                raise BudgetExceeded(f"budget_exhausted: {exhausted}") from e
            print(f"\n[worker failed ({str(e).splitlines()[0][:100]}); falling "
                  f"back to the `fallback` role's model]", file=sys.stderr)
            workspace.log_event(root, f"fallback to role model after: {e}", "WARN")
            import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
            return _stamp_attempt(
                _svc._run_task_once(root, cfg, fb, Agent(idx, fb, cfg), idx, task,
                                    **kw),
                cfg)
        if _svc._policy_denied(tr):
            # Policy refusals are terminal; another model or edit style cannot
            # legitimately turn a denied operation into an allowed one.
            return _stamp_attempt(tr, cfg)
        if answer_system is not None or review:
            return _stamp_attempt(tr, cfg)
        if getattr(tr, "budget_hit", False):
            return _stamp_attempt(tr, cfg)
        if not getattr(cfg, "auto_escalate", True):
            return _stamp_attempt(tr, cfg)
        esc = roles_mod.client_for(cfg, "escalate", client)
        reason = getattr(cfg, "_task_escalation_reason", "")
        if reason and apply and esc is not client:
            exhausted = _prepare_next_attempt(client, esc, tr)
            if exhausted:
                return _stamp_attempt(_mark_budget_exhausted(tr, exhausted), cfg)
            print(f"\n[escalation suggested ({reason}); one more attempt on the "
                  "`escalate` role's model]", file=sys.stderr)
            workspace.log_event(root, f"escalating task to the escalate role: "
                                      f"{reason}", "WARN")
            import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
            wrote1 = (tr.applied or bool(getattr(tr, "changed", None))
                      or any(r.ok for r in tr.results)
                      or bool(getattr(cfg, "_task_mutations", None)))
            base_idx = tr.idx
            if apply and wrote1 and getattr(tr, "tests_ok", None) is not True:
                base_idx = _svc._rollback_attempt(root, cfg, tr, base_idx)
            _reset_task_evidence(cfg)
            tr2 = _svc._run_task_once(root, cfg, esc, Agent(base_idx, esc, cfg),
                                 base_idx, task, **kw)
            if _svc._policy_denied(tr2):
                return _stamp_attempt(tr2, cfg)
            landed2 = any(r.ok for r in tr2.results) or bool(getattr(tr2, "changed", None))
            if not landed2:
                _svc._rollback_attempt(root, cfg, tr2)
                return _stamp_attempt(tr, cfg)
            landed1 = getattr(tr, "settled", tr.applied) and (any(r.ok for r in tr.results) or bool(getattr(tr, "changed", None)))
            # Keep the first attempt only when it landed a GREEN result and the
            # escalated one came back red; otherwise the stronger model's work
            # wins (it was asked precisely because the first verdict was broken).
            if landed1 and getattr(tr, "tests_ok", None) is True \
                    and getattr(tr2, "tests_ok", None) is False:
                _svc._rollback_attempt(root, cfg, tr2)
                return _stamp_attempt(tr, cfg)
            return _stamp_attempt(tr2, cfg)
        if reason and apply and esc is client:
            # #49: a reason fired but there is no distinct escalate profile.
            # Instead of dropping the reason, give the task ONE more attempt on
            # the SAME client and budgets with the edit style flipped: a model
            # stuck on exact-quote SEARCH blocks often lands SYMBOL splices, and
            # vice versa. Green runs never reach this branch.
            landed1 = getattr(tr, "settled", tr.applied) and (any(r.ok for r in tr.results) or bool(getattr(tr, "changed", None)))
            if getattr(tr, "tests_ok", None) is True:
                return _stamp_attempt(tr, cfg)                     # green: nothing to recover
            if landed1 and getattr(tr, "tests_ok", None) is not False:
                return _stamp_attempt(tr, cfg)                     # landed, no red verdict: leave it
            if not landed1 and _svc._is_noop(tr.reply):
                return _stamp_attempt(tr, cfg)                     # a coherent "nothing to change"
            exhausted = _prepare_next_attempt(client, client, tr)
            if exhausted:
                return _stamp_attempt(_mark_budget_exhausted(tr, exhausted), cfg)
            style = getattr(cfg, "edit_style", None)
            flipped = "quote" if style == "anchor" else "anchor"
            print(f"\n[escalation suggested ({reason}); no `escalate` role -- one "
                  f"retry with the {flipped} edit style on the same model]",
                  file=sys.stderr)
            workspace.log_event(root, f"strategy_shift: edit_style {style} -> "
                                      f"{flipped}: {reason}", "WARN")
            import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
            wrote1 = (tr.applied or bool(getattr(tr, "changed", None))
                      or any(r.ok for r in tr.results)
                      or bool(getattr(cfg, "_task_mutations", None)))
            base_idx = tr.idx
            if apply and wrote1:
                base_idx = _svc._rollback_attempt(root, cfg, tr, base_idx)
            _reset_task_evidence(cfg)
            cfg.edit_style = flipped
            try:
                tr2 = _svc._run_task_once(root, cfg, client, Agent(base_idx, client, cfg),
                                     base_idx, task, **kw)
            finally:
                cfg.edit_style = style
            # A refused retry may have landed nothing. Falling back to the
            # first result would lose its terminal denial before the plan gate.
            if _svc._policy_denied(tr2):
                return _stamp_attempt(tr2, cfg)
            landed2 = getattr(tr2, "settled", tr2.applied) and (any(r.ok for r in tr2.results) or bool(getattr(tr2, "changed", None)))
            if not landed2:
                _svc._rollback_attempt(root, cfg, tr2)
                return _stamp_attempt(tr, cfg)                     # the retry landed nothing: keep first
            if getattr(tr, "tests_ok", None) is False \
                    and getattr(tr2, "tests_ok", None) is False:
                _svc._rollback_attempt(root, cfg, tr2)
                return _stamp_attempt(tr, cfg)                     # both proven red: keep the first
            return _stamp_attempt(tr2, cfg)
        if esc is client or bool(getattr(tr, "settled", False)
                                 or (getattr(tr, "applied", False)
                                     and (any(r.ok for r in tr.results)
                                          or bool(getattr(tr, "changed", None))))):
            return _stamp_attempt(tr, cfg)
        if any(r.ok for r in tr.results) and not apply:
            return _stamp_attempt(tr, cfg)                      # a dry run that produced a valid diff
        if _svc._is_noop(tr.reply):
            return _stamp_attempt(tr, cfg)                      # a coherent "nothing to change"
        exhausted = _prepare_next_attempt(client, esc, tr)
        if exhausted:
            return _stamp_attempt(_mark_budget_exhausted(tr, exhausted), cfg)
        print("\n[no edit landed; one more attempt on the `escalate` role's "
              "model]", file=sys.stderr)
        workspace.log_event(root, "escalating a failed task to the escalate role",
                            "WARN")
        import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
        wrote1 = (tr.applied or bool(getattr(tr, "changed", None))
                  or any(r.ok for r in tr.results)
                  or bool(getattr(cfg, "_task_mutations", None)))
        base_idx = tr.idx
        if apply and wrote1:
            base_idx = _svc._rollback_attempt(root, cfg, tr, base_idx)
        _reset_task_evidence(cfg)
        tr2 = _svc._run_task_once(root, cfg, esc, Agent(base_idx, esc, cfg), base_idx,
                             task, **kw)
        if _svc._policy_denied(tr2):
            return _stamp_attempt(tr2, cfg)
        landed2 = any(r.ok for r in tr2.results) or (
            not tr2.results and bool(getattr(tr2, "changed", None)))
        if not landed2:
            _svc._rollback_attempt(root, cfg, tr2)
            return _stamp_attempt(tr, cfg)
        return _stamp_attempt(tr2, cfg)
    finally:
        if _has_sec:
            cfg.max_task_seconds = _orig_sec
        if _has_tok:
            cfg.max_task_completion_tokens = _orig_tok
        if _has_calls:
            cfg.max_total_model_calls = _orig_calls


def _run_task_once(root: Path, cfg, client, agent, idx, task: str, *,
                   apply: bool = True, review: bool = False,
                   answer_system: str | None = None,
                   is_repair: bool = False) -> TaskResult:
    """Run ONE task through the inner loop: gather source, answer (or edit),
    apply or review, re-index the touched files, and write a session log.

    `agent` and `idx` are passed in so the caller controls freshness (`auto`
    hands each task a brand-new Agent; `ask`/`chat` reuse one). `answer_system`,
    when given, replaces the default edit brief (used to implement scaffold
    stubs rather than edit existing code)."""
    when = workspace.stamp()
    # Keep the hidden-reasoning fallback through retries/rebuilds within this
    # task, but don't carry it into the user's next independent task.
    if hasattr(client, "_disable_thinking_after_empty"):
        client._disable_thinking_after_empty = False
    wants_write = apply or review
    if (_svc._static_enabled(cfg) and not getattr(cfg, "_auto_step", 0)
            and getattr(cfg, "_static_baseline", None) is None):
        # Standalone ask/chat/eval run: diff the gate against the project as
        # it stands, so pre-existing undefined names are not blamed on this
        # task (the `auto` loop records this per step instead).
        _svc._capture_static_baseline(root, cfg)
    if (_svc._frontend_enabled(cfg) and not getattr(cfg, "_auto_step", 0)
            and getattr(cfg, "_frontend_baseline", None) is None):
        _svc._capture_frontend_baseline(root, cfg)
    if (getattr(cfg, "interface_lock", True)
            and not getattr(cfg, "_auto_step", 0)
            and getattr(cfg, "_contract_baseline", None) is None):
        _svc._capture_contract_baseline(root, cfg)
    if (_svc._lang_gates_enabled(cfg)
            and not getattr(cfg, "_auto_step", 0)
            and getattr(cfg, "_lang_baseline", None) is None):
        _svc._capture_lang_baseline(root, cfg)
    backup_dir = (workspace.new_backup_dir(root, when, unique=True)
                  if wants_write and cfg.backup else None)
    t_started = time.time()
    usage0 = _snapshot_stats(client)
    workspace.log_event(root, f"task: {safety.redact_secrets_only(task)}")
    todo_mod.clear(root)          # a fresh checklist per task; auto has PLAN.md
    pre = _svc._fire(cfg, root, "pre_task", task=task[:500])
    if pre.denied:
        # ARCH-19: honor a denied pre_task hook by aborting the task instead of
        # discarding the HookResult and running it anyway.
        print(f"  [task blocked by a pre_task hook: {pre.message}]",
              file=sys.stderr)
        workspace.log_event(
            root, f"task blocked by a pre_task hook: {pre.message}", "ERROR")
        return _stamp_attempt(
            TaskResult([], "", False, [], idx, None, [], ok=False,
                       settled=False, no_change_needed=False),
            cfg)
    print("\n--- looking things up ---", file=sys.stderr)
    cfg._task_refusals = []       # guard refusals of THIS attempt (BUG-03)
    cfg._task_external_effects = []
    _prev_review_mode = getattr(cfg, "_review_mode", False)
    _prev_dry_run_mode = getattr(cfg, "_dry_run_mode", False)
    _prev_review_staged = getattr(cfg, "_review_staged_edits", None)
    cfg._review_mode = bool(review)
    cfg._dry_run_mode = bool(not apply and not review)
    cfg._review_staged_edits = {} if review else None
    try:
        return _attach_result_telemetry(
            _stamp_attempt(
                _run_task_once_body(
                    root, cfg, client, agent, idx, task, apply=apply, review=review,
                    answer_system=answer_system, is_repair=is_repair, when=when,
                    wants_write=wants_write, backup_dir=backup_dir,
                    t_started=t_started, usage0=usage0),
                cfg), cfg, root)
    finally:
        cfg._review_mode = _prev_review_mode
        cfg._dry_run_mode = _prev_dry_run_mode
        cfg._review_staged_edits = _prev_review_staged


_GATHER_SNAP_FIELDS = (
    "state", "anchors", "read_spans", "edit_spans", "verified_files",
    "tested", "check_cmd", "evidence_sha", "blocked_reason",
    "workspace_revision", "prose_only", "missing_literals", "literal_hits",
)


def _snapshot_requirement(req):
    return {f: copy.deepcopy(getattr(req, f, None))
            for f in _GATHER_SNAP_FIELDS}


def _restore_requirement(req, snap) -> None:
    for f, val in snap.items():
        try:
            setattr(req, f, val)
        except Exception:
            pass


def _is_gather_verification_clause(req, verify_mod) -> bool:
    """A pure test-run/verification clause (no file target): satisfied by a
    green impacted-test run, not by editing an unrelated file."""
    text = str(getattr(req, "text", "") or "")
    if verify_mod._FILE_TOKEN_RE.search(text):
        return False
    if verify_mod._is_test_author_clause(text):
        return False
    low = text.lower()
    if not re.search(
            r"\b(?:test|tests|pytest|unittest|suite|verify|verification|"
            r"check|checks|checking|green)\b", low):
        return False
    if re.search(r"\b(?:pytest|unittest)\b", low):
        return True
    return bool(re.search(
        r"\b(?:run|execute|pass|passes|passing|green|verify|confirm|"
        r"ensure|check|make\s+sure)\b", low))


def _reset_task_evidence(cfg) -> None:
    """Start a fresh task/attempt with empty mutation/refusal/effect ledgers."""
    try:
        cfg._task_mutations = []
    except Exception:
        pass
    try:
        cfg._task_refusals = []
    except Exception:
        pass
    try:
        cfg._task_external_effects = []
    except Exception:
        pass
    try:
        cfg._task_append_receipts = []
    except Exception:
        pass
    try:
        cfg._unexpected_creation_allowed = set()
    except Exception:
        pass


def _is_external_target(root: Path, rel: str) -> bool:
    try:
        from ...edits.validate_targets import is_external_edit_target
        return bool(is_external_edit_target(Path(root).resolve(), rel))
    except Exception:
        return False


def _workspace_task_files(root: Path, files) -> list[str]:
    """Workspace-relative names from `files`, excluding external targets."""
    out: list[str] = []
    for name in files or ():
        text = str(name or "").strip()
        if not text or _is_external_target(root, text):
            continue
        if text not in out:
            out.append(text)
    return out


def _surviving_task_external_effects(root: Path, cfg, results=()) -> list[dict]:
    """Surviving external-effect receipts for this task.

    The approved-commit receipt ledger is authoritative.  A successful
    external Result without a receipt (e.g. a programmatic caller) is only
    accepted when its target still matches the Result's resulting content;
    a path with a stale receipt is never resurrected from the Result."""
    from ...tools import write as write_mod
    root_resolved = Path(root).resolve()
    effects = list(write_mod._surviving_external_effects(cfg,
                                                         root=root_resolved))
    seen = {
        str(effect.get("path") or effect.get("resolved")
            or effect.get("target") or "")
        for effect in effects if isinstance(effect, dict)
    }
    recorded_paths = set()
    for effect in (getattr(cfg, "_task_external_effects", None) or ()):
        if not isinstance(effect, dict):
            continue
        path = str(effect.get("path") or effect.get("resolved")
                   or effect.get("target") or "")
        if path:
            recorded_paths.add(path)
    for r in results or ():
        if not getattr(r, "ok", False):
            continue
        rel = str(getattr(r, "file", "") or "")
        if not rel or not _is_external_target(root_resolved, rel):
            continue
        try:
            resolved = str(Path(rel).expanduser().resolve())
        except (OSError, ValueError):
            resolved = rel
        if resolved in seen or resolved in recorded_paths:
            continue
        try:
            path = Path(resolved)
            if not path.is_file():
                continue
            data = path.read_bytes()
        except OSError:
            continue
        after = getattr(r, "after", None)
        if isinstance(after, str) and after:
            if data != after.encode("utf-8"):
                continue
        import hashlib
        sha = hashlib.sha256(data).hexdigest()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = ""
        effects.append({
            "ok": True,
            "status": "accepted",
            "kind": "external_write",
            "target": rel,
            "path": resolved,
            "resolved": resolved,
            "operation": "write",
            "content": text,
            "after": text,
            "sha256": sha,
            "after_sha": sha,
            "verified": True,
        })
        seen.add(resolved)
    return effects


def _is_workspace_test_path(rel: str) -> bool:
    """True for a Python/JS test file path by conventional naming."""
    from ... import ratchet as ratchet_mod
    name = str(rel or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    if ratchet_mod.is_test_file(rel):
        return True
    return name.endswith((
        ".test.js", ".test.jsx", ".test.mjs", ".test.cjs",
        ".test.ts", ".test.tsx", ".test.mts", ".test.cts",
        ".spec.js", ".spec.jsx", ".spec.mjs", ".spec.cjs",
        ".spec.ts", ".spec.tsx", ".spec.mts", ".spec.cts",
    ))


def _heal_generated_module_imports(root: Path, rel: str) -> list[str]:
    """Insert unambiguous `import <module>` for a test that calls a sibling
    module's symbols as attributes (e.g. `cfgcheck.valid`) without importing
    it. The auto-heal helper handles bare symbols; this closes the module
    form an incomplete generated test commonly misses."""
    import ast
    from ... import spec as spec_mod
    if not str(rel).lower().endswith(".py"):
        return []
    path = Path(root) / rel
    try:
        text, style = fileio.read(path, errors="strict")
    except (OSError, UnicodeDecodeError):
        return []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    try:
        bound = spec_mod._bound_names(tree)
    except Exception:
        bound = set()
    import builtins
    builtin_names = set(dir(builtins))
    used = {
        node.id for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        and node.id not in bound and node.id not in builtin_names
        and node.id.isidentifier() and not node.id.startswith("_")
    }
    stem = Path(rel).stem
    inserts: list[str] = []
    for name in sorted(used):
        if name == stem:
            continue
        exists = (Path(root) / f"{name}.py").is_file() \
            or (Path(root) / name / "__init__.py").is_file()
        if not exists or name in bound:
            continue
        stmt = f"import {name}"
        if stmt in text:
            continue
        inserts.append(stmt)
    if not inserts:
        return []
    try:
        index = spec_mod._insert_after_headers(text, tree)
    except Exception:
        index = 0
    lines = text.split("\n")
    for offset, stmt in enumerate(inserts):
        lines.insert(min(index + offset, len(lines)), stmt)
    candidate = "\n".join(lines)
    try:
        ast.parse(candidate)
    except (SyntaxError, ValueError):
        return []
    try:
        fileio.write(path, candidate, style)
    except OSError:
        return []
    return [f"[recovered: added '{stmt}' in {rel}]" for stmt in inserts]


def _recover_test_file_deterministic(root: Path, cfg, agent, idx,
                                     rel: str) -> tuple[Any, list[str]]:
    """Deterministically recover literal-escaped newlines and missing imports
    in a generated test file. Returns (idx, receipts)."""
    if not _is_workspace_test_path(rel):
        return idx, []
    path = Path(root) / rel
    if not path.is_file():
        return idx, []
    receipts: list[str] = []
    changed = False
    try:
        text, style = fileio.read(path, errors="replace")
    except OSError:
        return idx, []
    if str(rel).lower().endswith(".py"):
        decoded = _decode_literal_escaped_newlines(text)
        if decoded != text:
            try:
                fileio.write(path, decoded, style)
                changed = True
                receipts.append(
                    f"[recovered: decoded literal escaped newlines in {rel}]")
                text = decoded
            except OSError:
                pass
        try:
            from ... import spec as spec_mod
            healed = spec_mod.auto_heal_file(root, rel, cfg)
            if healed:
                changed = True
                receipts.extend(healed)
                try:
                    text, style = fileio.read(path, errors="replace")
                except OSError:
                    pass
        except Exception:
            pass
        try:
            mod_healed = _heal_generated_module_imports(root, rel)
            if mod_healed:
                changed = True
                receipts.extend(mod_healed)
        except Exception:
            pass
    if changed:
        try:
            idx = index_mod.reindex_file(idx, rel, cfg, save=False)
            agent.index = idx
        except Exception:
            pass
    return idx, receipts


def _merge_recovery_results(results: list, new_results: list) -> list:
    """Merge repaired edit Results, replacing stale entries for same files."""
    new_ok = {
        fileio.path_key(getattr(r, "file", ""))
        for r in new_results if getattr(r, "ok", False) and getattr(r, "file", "")
    }
    kept = [
        r for r in (results or ())
        if fileio.path_key(getattr(r, "file", "")) not in new_ok
    ]
    return kept + list(new_results or ())


def _recover_generated_test_files(root: Path, cfg, agent, idx, task: str,
                                  gather_mut, results, reply: str, *,
                                  backup_dir=None, findings=None):
    """Bounded recovery for malformed/incomplete generated test files.

    Deterministic repair runs first (literal escaped newlines, missing
    imports); then at most `repair_rounds` (capped at 2) targeted model
    repair rounds are spent on any remaining syntax/incomplete-test issue.
    Returns (results, reply, idx, receipts)."""
    if findings is None:
        findings = []
    candidates: list[str] = []
    for rel in list(gather_mut or ()):
        name = fileio.normalise_rel(str(rel or ""))
        if name and _is_workspace_test_path(name) and name not in candidates:
            candidates.append(name)
    for r in results or ():
        if not getattr(r, "ok", False):
            continue
        name = fileio.normalise_rel(getattr(r, "file", "") or "")
        if name and _is_workspace_test_path(name) and name not in candidates:
            candidates.append(name)
    if not candidates:
        return results, reply, idx, []

    receipts: list[str] = []
    for rel in candidates:
        idx, got = _recover_test_file_deterministic(
            root, cfg, agent, idx, rel)
        if got:
            receipts.extend(got)
            path = Path(root) / rel
            try:
                text, _style = fileio.read(path, errors="replace")
            except OSError:
                text = ""
            for r in results or ():
                if fileio.path_key(getattr(r, "file", "")) == \
                        fileio.path_key(rel) and getattr(r, "ok", False):
                    r.after = text
                    r.message = (str(getattr(r, "message", "") or "").rstrip()
                                 + " " + " ".join(got))[:500]

    issues: dict[str, str] = {}
    for rel in candidates:
        if not _is_workspace_test_path(rel):
            continue
        issue = _generated_test_issue(root, rel)
        if issue:
            issues[rel] = issue
    if not issues:
        return results, reply, idx, receipts

    from ... import verify as verify_mod
    max_rounds = max(1, min(2, int(getattr(cfg, "repair_rounds", 2) or 2)))
    for _round in range(max_rounds):
        if not issues:
            break
        finding_list = [
            verify_mod.Finding(
                "tests", "error", rel,
                f"generated test file {rel} is malformed or incomplete: "
                f"{issue}. Rewrite {rel} completely with valid syntax, all "
                "required test cases and real assertions; use one complete "
                "edit block for the file (an empty SEARCH creates/overwrites "
                "when the file is new, or LINES 1-EOF for the whole file).")
            for rel, issue in sorted(issues.items())
        ]
        try:
            fixed = agent._repair_from_findings(
                task, reply or "", finding_list, results,
                findings=finding_list, test_lock=False)
        except Exception:
            fixed = ""
        if not fixed:
            break
        fixed = _normalize_numbered_edit_reply(fixed)
        try:
            new_results = agent._apply_once(
                fixed, False, backup_dir, allow_whole_file=True)
        except Exception:
            new_results = []
        if not any(getattr(r, "ok", False) for r in new_results):
            break
        results = _merge_recovery_results(results, new_results)
        reply = (reply.rstrip() + "\n\n" + fixed) if (reply or "").strip() \
            else fixed
        receipts.append(
            f"[recovered: regenerated {', '.join(sorted(issues))}]")
        changed_rels = [
            fileio.normalise_rel(getattr(r, "file", "") or "")
            for r in new_results if getattr(r, "ok", False)
        ]
        for rel in changed_rels:
            if not rel:
                continue
            idx, got = _recover_test_file_deterministic(
                root, cfg, agent, idx, rel)
            receipts.extend(got)
        try:
            idx = index_mod.reindex_files(
                idx, [r for r in changed_rels if r], cfg)
            agent.index = idx
        except Exception:
            pass
        issues = {}
        for rel in candidates:
            issue = _generated_test_issue(root, rel)
            if issue:
                issues[rel] = issue
    for rel, issue in sorted(issues.items()):
        findings.append(verify_mod.Finding(
            "tests", "error", rel,
            f"generated test file {rel} remains malformed/incomplete: {issue}"))
    return results, reply, idx, receipts


def _fresh_green_test_run(root: Path | str | None, test_runs) -> dict | None:
    """Latest usable gather test run when it is fresh, green and relevant.

    A later filtered/irrelevant green run does not invalidate an earlier
    full-scope green run on the same workspace, so skip it. A later non-stale
    RED run is authoritative and ends the search: stale green evidence must
    never outvote a newer failing verdict."""
    if not isinstance(test_runs, list) or not test_runs:
        return None
    for run in reversed(test_runs):
        if not isinstance(run, dict) or run.get("stale_after"):
            continue
        # A run_test action can be answered by a harness redirect (loop
        # guard / no-progress) instead of a test verdict. That is not red
        # evidence and must not invalidate an earlier real green run.
        output = str(run.get("output") or "")
        if not (run.get("command") or run.get("returncode") is not None
                or "RUN TEST:" in output or "EXIT" in output):
            continue
        if not run.get("ok"):
            return None
        if not run.get("relevant"):
            continue
        recorded_fp = str(run.get("workspace_fingerprint") or "")
        if root is not None and recorded_fp:
            try:
                if _workspace_fingerprint(root) != recorded_fp:
                    return None
            except Exception:
                return None
        return run
    return None


def _credit_conditional_repair_clauses(root: Path, tracker, task: str,
                                       test_runs) -> bool:
    """Mark a conditional repair task's requirements accepted + verified when
    fresh green test evidence exists on the current workspace. Only clauses
    whose file targets (if any) are not contradicted are credited; other
    requirement states are restored unchanged."""
    from ... import verify as verify_mod
    if not verify_mod.tracker_matches_task(tracker, task):
        return False
    if not test_runs or not isinstance(test_runs, list):
        return False
    run = test_runs[-1]
    if not isinstance(run, dict) or not run.get("ok"):
        return False
    tests = _workspace_test_files(Path(root))
    run_target = str(run.get("target") or "")
    default_target = ""
    if run_target:
        token = run_target.split("::", 1)[0].replace("\\", "/").lstrip("./")
        if token in tests:
            default_target = token
    if not default_target:
        default_target = tests[0] if tests else "tests"
    for req in list(tracker.items):
        if not req.is_edit or req.final:
            continue
        target = default_target
        tokens = [fileio.normalise_rel(m.group(0))
                  for m in verify_mod._FILE_TOKEN_RE.finditer(req.text or "")]
        if tokens and not all((Path(root) / tok).exists() for tok in tokens):
            continue
        for tok in tokens:
            if (Path(root) / tok).exists():
                target = tok
                break
        snaps = [(other, _snapshot_requirement(other))
                 for other in tracker.items if other is not req]
        try:
            tracker.observe_edit(file=target, search="",
                                 replace=req.text, ok=True)
            if (req.state not in (verify_mod.REQ_EDITED,
                                  verify_mod.REQ_VERIFIED)
                    and not verify_mod._specific_terms(req.terms)):
                req.add_edit(target)
                tracker._advance(req, verify_mod.REQ_EDITED)
            tracker.observe_verified(
                {target}, tests_ok=True,
                runner_output=str(run.get("output") or ""),
                check_cmd=str(run.get("command") or ""))
        except Exception:
            pass
        for other, snap in snaps:
            _restore_requirement(other, snap)
    return all(not r.is_edit or r.final for r in tracker.items
               if r.kind != "constraint")


def _credit_gather_mutation_clauses(root: Path, tracker, gather_mut,
                                    tests_ok, external_effects=(),
                                    test_runs=(), task: str = "") -> bool:
    """Credit a gather/materialized task's requirement clauses from disk/test
    evidence. Only clauses whose named files ALL survived in the accepted
    workspace mutations or external effects (or file-less clauses matching the
    written body) are credited; a clause targeting a different, unedited file
    is never auto-accepted.

    Files named only by a "do not modify" prohibition are constraints, not
    edit targets: they must not make an otherwise-satisfied edit clause look
    like it targets an unedited file. Test-run/verification clauses are
    credited separately from fresh, relevant green test evidence."""
    from ... import verify as verify_mod
    root_path = Path(root)
    task_text = str(task or getattr(tracker, "task", "") or "")
    try:
        denied = {
            fileio.normalise_rel(p)
            for p in verify_mod.deny_paths_from_task(task_text)
            if p
        }
    except Exception:
        denied = set()
    targets: list[tuple[str, str, bool]] = []
    for rel in gather_mut or ():
        if (root_path / rel).exists():
            try:
                text, _sty = fileio.read(root_path / rel, errors="replace")
            except OSError:
                text = ""
            targets.append((str(rel), text or "", False))
    for effect in external_effects or ():
        if not isinstance(effect, dict):
            continue
        target = str(effect.get("path") or effect.get("resolved")
                     or effect.get("target") or "")
        if not target:
            continue
        content = str(effect.get("content") or effect.get("after") or "")
        targets.append((target, content, True))
    if not targets:
        return False

    green_run = _fresh_green_test_run(root_path, test_runs)
    verified_tests = bool(tests_ok is True or green_run is not None)
    runner_output = str(green_run.get("output") or "") if green_run else ""
    check_cmd = str(green_run.get("command") or "") if green_run else ""
    verified_any = False

    def _tokens(text: str) -> list[str]:
        return [fileio.normalise_rel(m.group(0))
                for m in verify_mod._FILE_TOKEN_RE.finditer(text or "")]

    def _is_denied(tok: str) -> bool:
        return any(verify_mod._same_file(tok, d) for d in denied)

    def _all_targets_gathered(tokens: list[str]) -> bool:
        return all(any(verify_mod._same_file(tok, target)
                       for target, _content, _ext in targets)
                   for tok in tokens)

    for target, content, is_external in targets:
        allowed: list = []
        for req in tracker.items:
            if not req.is_edit or req.final:
                continue
            if _is_gather_verification_clause(req, verify_mod):
                continue
            tokens = [t for t in _tokens(req.text) if not _is_denied(t)]
            if tokens:
                if not _all_targets_gathered(tokens):
                    continue
                if not any(verify_mod._same_file(tok, target)
                           for tok in tokens):
                    continue
            allowed.append(req)
        allowed_ids = {id(r) for r in allowed}
        snaps = [(req, _snapshot_requirement(req))
                 for req in tracker.items if id(req) not in allowed_ids]
        tracker.observe_edit(file=target, search="",
                             replace=content, ok=True)
        if is_external:
            if tracker.observe_verified({target}):
                verified_any = True
        elif verified_tests:
            if tracker.observe_verified(
                {target}, tests_ok=True,
                runner_output=runner_output,
                check_cmd=check_cmd,
            ):
                verified_any = True
        for req, snap in snaps:
            _restore_requirement(req, snap)

    if verified_tests:
        target = targets[0][0]
        for req in list(tracker.items):
            if not req.is_edit or req.final:
                continue
            if not _is_gather_verification_clause(req, verify_mod):
                continue
            snaps = [(other, _snapshot_requirement(other))
                     for other in tracker.items if other is not req]
            tracker.observe_edit(file=target, search="",
                                 replace=req.text, ok=True)
            if (req.state not in (verify_mod.REQ_EDITED,
                                  verify_mod.REQ_VERIFIED)
                    and not verify_mod._specific_terms(req.terms)):
                req.add_edit(target)
                tracker._advance(req, verify_mod.REQ_EDITED)
            if tracker.observe_verified(
                {target}, tests_ok=True,
                runner_output=runner_output,
                check_cmd=check_cmd,
            ):
                verified_any = True
            for other, snap in snaps:
                _restore_requirement(other, snap)
    if verified_tests and task_text:
        # Test-run clauses that name a test file (e.g. "Use run_test to run
        # test_mathops.py and confirm it passes") are verification clauses,
        # not edit targets. Credit them from the same fresh green run, but
        # only when that run actually covers the named test file(s).
        try:
            from .verify import _credit_verification_clauses
            credited = _credit_verification_clauses(
                root_path, task_text, tracker, tests_ok=True,
                check_cmd=check_cmd, runner_output=runner_output)
            if credited:
                verified_any = True
        except Exception:
            pass
    return verified_any


def _run_task_once_body(root: Path, cfg, client, agent, idx, task: str, *,
                        apply: bool, review: bool,
                        answer_system: str | None, is_repair: bool,
                        when: str, wants_write: bool, backup_dir,
                        t_started: float, usage0) -> TaskResult:
    # Record loop selection/decision once per task even when the ladder is
    # entered directly (run_task normally already emitted it before dispatch).
    try:
        from ... import config as config_mod
        _token = (task or "")[:200]
        if getattr(cfg, "_loop_selected_task", None) != _token:
            _loop_dec = config_mod.select_execution_loop(cfg, task=task)
            cfg._last_loop_decision = _loop_dec
            cfg._execution_loop = (
                _loop_dec.mode if is_extended_loop(_loop_dec.mode) else "")
            _emit_loop_selected(root, cfg, task, _loop_dec)
            cfg._loop_selected_task = _token
    except Exception:
        pass
    gathered = agent.gather(task, backup_dir=backup_dir, is_repair=is_repair)
    try:
        _gather_fingerprint = _workspace_fingerprint(root)
    except Exception:
        _gather_fingerprint = ""
    blueprint = str(getattr(cfg, "_hybrid_blueprint", "") or "")
    if blueprint:
        # Hybrid Stage 2: the architect's plan rides ahead of everything the
        # editor gathered, so the cheap model implements instead of guessing.
        gathered = ("HYBRID_BLUEPRINT (from the architect model -- implement "
                    "this plan; it already names the root cause, target "
                    "files, exact signatures and edge cases):\n"
                    + blueprint + "\n\n" + (gathered or ""))
    # Files a gather-phase action wrote/moved/deleted (write/append/move/
    # delete/rename). A worker that finishes the job with gather actions --
    # the deepclitest pattern -- produces no answer-phase edit blocks, and
    # its mutations used to bypass post-edit verification entirely.
    gather_mut = list(getattr(cfg, "_task_mutations", None) or ())
    if review and gather_mut:
        # Defense-in-depth rollback guard (R1-NEW-01, R4-NEW-04): if anything
        # mutated disk during gather in Diff Review mode, capture its diff into
        # `_review_staged_edits` and revert disk to the pre-gather baseline so
        # Reject leaves disk untouched and Accept never double-applies.
        import hashlib as _hashlib
        from ...edits._common import _unified_diff
        staged_map = getattr(cfg, "_review_staged_edits", None)
        if not isinstance(staged_map, dict):
            staged_map = {}
            cfg._review_staged_edits = staged_map
        root_resolved = Path(root).resolve()
        for rel in gather_mut:
            key = fileio.path_key(rel, root=root_resolved)
            if key in staged_map:
                continue
            target_p = root_resolved / rel
            bak_p = (Path(backup_dir) / rel) if backup_dir is not None else None
            before_txt = ""
            sha = ""
            if bak_p is not None and bak_p.is_file():
                try:
                    before_txt, _ = fileio.read(bak_p, errors="replace")
                    sha = _hashlib.sha256(before_txt.encode("utf-8")).hexdigest()
                except OSError:
                    before_txt, sha = "", ""
            if target_p.is_file():
                try:
                    after_txt, _ = fileio.read(target_p, errors="replace")
                except OSError:
                    continue
                diff = _unified_diff(before_txt, after_txt, f"a/{rel}", f"b/{rel}")
                staged_map[key] = Result(
                    True, rel, "staged from pre-review write (dry run)",
                    diff, before_txt, after_txt, sha,
                    whole_file=bool(before_txt))
        if backup_dir is not None:
            idx = _svc._restore_backups(root, cfg, backup_dir, idx)
            backup_dir = workspace.new_backup_dir(root, when, unique=True)
            cfg._backup_dir = backup_dir
        gather_mut = []
        cfg._task_mutations = []
        cfg._task_append_receipts = []
    if apply and not review and gather_mut:
        # Deterministic recovery for generated test files before the answer
        # phase: a one-line literal-escaped blob or a missing sibling import
        # is repaired in place (bounded, no model call).
        for _rel in list(dict.fromkeys(gather_mut)):
            if not _is_workspace_test_path(_rel):
                continue
            idx, _got = _recover_test_file_deterministic(
                root, cfg, agent, idx, _rel)
            for _line in _got:
                print("  " + _line, file=sys.stderr)
                workspace.log_event(root, _line)
        agent.index = idx
    gather_refused = list(getattr(cfg, "_task_refusals", None) or ())
    gather_gate = (_svc._lsp_gate_begin(root, cfg, gather_mut, written=True)
                   if gather_mut else None)
    tests_ok = None
    tests_preexisting_only = False
    try:
        cfg._tests_infra_kind = ""   # WP-8104: infra not_run vs failed
    except Exception:
        pass
    print("--- answering ---\n", file=sys.stderr)
    from ... import verify as verify_mod
    findings: list = []
    truncated = False
    refusal = ""
    contradicted = False
    fabricated = False       # reply's only blocks were no-ops
    fabricated_only = False  # ...and the reply did not declare "no changes"
    intents: list = []
    structured = (answer_system is None
                  and getattr(cfg, "edit_mode", "legacy") == "structured")
    if (answer_system is None and apply and not review
            and not structured
            and hasattr(agent, "incremental_eligible")
            and agent.incremental_eligible(task)):
        # WP-9306 §3: the paid planner shares the root provider-attempt bound.
        # A refused admission means deterministic-first: the ordinary reply
        # path continues with the existing tools (tool_find/outline/diagnose/
        # symbol lookup/targeted tests/edit guards) and the
        # avoided_planner_calls observation counter rises. Opt-in: inert
        # without cfg._economy_execution_state.
        from ...tools import navigation as _nav_mod
        _eco_planner, _planner_ok = _nav_mod.economy_planner_gate(cfg)
        if _planner_ok:
            intents = agent.plan_edit_intents(task, gathered)
            if len(intents) < 2:
                intents = []          # single target: the ordinary reply is cheaper
    incremental = bool(intents) and not structured

    def _mark_fabricated(text: str) -> str:
        """Record null-only blocks; add the "No changes" marker only when the
        reply itself was not already an honest "no changes" declaration."""
        nonlocal fabricated, fabricated_only
        fabricated = True
        if _svc._is_noop(text):
            return text
        fabricated_only = True
        return (text.rstrip() + "\n\n[No changes: every edit block in the "
                "reply was a no-op (SEARCH == REPLACE) and was discarded; "
                "nothing was written.]")

    if structured:
        # Structured mode (WP-4101B): one strict JSON reply, generated and
        # re-asked (bounded) inside agent.answer, then parsed, locally guarded
        # and applied atomically inside agent.apply. No legacy block parsing
        # and no salvage; a rejected reply lands as failed results, never a
        # half-written batch.
        raw_reply = agent.answer(task, gathered, system=answer_system)
        edit_files = _structured_files(raw_reply)
        pre = _svc._fire(cfg, root, "pre_edit", files=edit_files, task=task[:300])
        baseline_tests = None
        if apply and not review and edit_files and getattr(
                cfg, "verify_tests", False) \
                and (getattr(cfg, "allow_shell", False)
                     or _svc._test_run_consent(cfg)):
            baseline_tests = _run_tests_recorded(_baseline_index(idx, root), cfg, edit_files)
            _svc._note_baseline_lesson_run(root, cfg, baseline_tests)
        if apply and not review:
            _svc._capture_dom_baseline(root, cfg, edit_files)
        if pre.denied:
            print(f"  [edits blocked by a pre_edit hook: {pre.message}]",
                  file=sys.stderr)
            results = [Result(False, f, f"blocked by a pre_edit hook: "
                                        f"{pre.message}") for f in edit_files]
            reply = raw_reply
        else:
            lsp_gate = (_svc._lsp_gate_begin(root, cfg, edit_files)
                        if apply and not review and edit_files else None)
            results, reply = agent.apply(
                raw_reply, dry_run=review or not apply, task=task,
                gathered=gathered, backup_dir=None if review else backup_dir)
            if apply and not review and (
                    any(r.ok for r in results) or gather_mut):
                results, reply, idx, _rec = _recover_generated_test_files(
                    root, cfg, agent, idx, task, gather_mut, results, reply,
                    backup_dir=backup_dir, findings=findings)
                for _line in _rec:
                    print("  " + _line, file=sys.stderr)
                    workspace.log_event(root, _line)
                agent.index = idx
                _post = _svc._fire(cfg, root, "post_edit",
                      files=sorted({r.file for r in results if r.ok}
                                   | set(gather_mut)))
                results, reply, tests_ok, tests_preexisting_only = \
                    _post_edit_tests_recorded(
                        root, cfg, agent, idx, task, results, reply,
                        backup_dir, baseline_tests,
                        sorted(set(_workspace_task_files(root, edit_files))
                               | set(gather_mut)),
                        collect=findings,
                        lsp=_svc._lsp_gate_settle(
                            root, cfg,
                            lsp_gate if any(r.ok for r in results) else None,
                            gather_gate))
                reply = _attach_post_edit_context(reply, _post)
    elif incremental:
        # One symbol hunk at a time, each dry-applied and verified
        # before it is written. The full impacted-test/lint pass runs once,
        # after the last hunk, exactly like the ordinary apply path.
        edit_files = sorted({
            fileio_norm(i.get("file", "")) for i in intents if i.get("file")})
        pre = _svc._fire(cfg, root, "pre_edit", files=edit_files, task=task[:300])
        baseline_tests = None
        if edit_files and getattr(cfg, "verify_tests", False) \
                and (getattr(cfg, "allow_shell", False)
                     or _svc._test_run_consent(cfg)):
            baseline_tests = _run_tests_recorded(_baseline_index(idx, root), cfg, edit_files)
            _svc._note_baseline_lesson_run(root, cfg, baseline_tests)
        _svc._capture_dom_baseline(root, cfg, edit_files)
        lint_baseline: dict = {}
        if getattr(cfg, "post_edit_check", True):
            try:
                lint_baseline = diagnostics.quick_findings(
                    root, _workspace_task_files(root, edit_files))
            except Exception:
                lint_baseline = {}
        lsp_gate = None
        if pre.denied:
            print(f"  [edits blocked by a pre_edit hook: {pre.message}]",
                  file=sys.stderr)
            results = [Result(False, f, f"blocked by a pre_edit hook: "
                                        f"{pre.message}") for f in edit_files]
            reply = raw_reply = ""
        else:
            lsp_gate = _svc._lsp_gate_begin(root, cfg, edit_files)
            results, reply, findings = agent.apply_edit_intents(
                task, gathered, intents, backup_dir=backup_dir,
                verbose=True)
            raw_reply = reply
            landed = sum(1 for r in results if r.ok)
            if results and landed and landed < len(results):
                # The same mixed state the model was told about, in the
                # session log: a later reader of this run must not take
                # "11 of 12 applied" for a finished feature.
                missing = ", ".join(sorted({r.file for r in results
                                            if not r.ok})[:8])
                workspace.log_event(
                    root, f"incremental batch PARTIALLY applied: {landed} of "
                          f"{len(results)} block(s) landed; not applied: "
                          f"{missing}", "WARN")
            lsp_items = _svc._lsp_gate_settle(
                root, cfg, lsp_gate if any(r.ok for r in results) else None,
                gather_gate)
            findings = verify_mod.dedupe_findings(list(findings))
            for f in findings:
                workspace.log_event(root, f"verify: {f.render()}",
                                    "WARN" if f.severity == "warn" else "ERROR")
            if any(r.ok for r in results) or gather_mut:
                results, reply, idx, _rec = _recover_generated_test_files(
                    root, cfg, agent, idx, task, gather_mut, results, reply,
                    backup_dir=backup_dir, findings=findings)
                for _line in _rec:
                    print("  " + _line, file=sys.stderr)
                    workspace.log_event(root, _line)
                agent.index = idx
                _post = _svc._fire(cfg, root, "post_edit",
                      files=sorted({r.file for r in results if r.ok}
                                   | set(gather_mut)))
                results, reply, tests_ok, tests_preexisting_only = _post_edit_tests_recorded(
                    root, cfg, agent, idx, task, results, reply,
                    backup_dir, baseline_tests,
                    sorted(set(_workspace_task_files(root, edit_files))
                           | set(gather_mut)),
                    collect=findings, lsp=lsp_items)
                ws_results = [
                    r for r in results
                    if not _is_external_target(root, getattr(r, "file", ""))
                ]
                ext_results = [
                    r for r in results
                    if _is_external_target(root, getattr(r, "file", ""))
                ]
                results, reply = _svc._post_edit_lint_incremental(
                    root, cfg, agent, task, ws_results, reply, backup_dir,
                    lint_baseline)
                if ext_results:
                    results = list(results) + ext_results
                reply = _attach_post_edit_context(reply, _post)
    else:
        raw_reply = agent.answer(task, gathered, system=answer_system)
        raw_reply = _normalize_numbered_edit_reply(raw_reply)
        if answer_system is None and parse_edits(raw_reply) \
                and not _edit_refusal_head(raw_reply):
            # Several candidates, scored by the free deterministic checks (opt-in).
            if int(getattr(cfg, "best_of", 1) or 1) > 1 \
                    and hasattr(agent, "best_of"):
                raw_reply = agent.best_of(task, raw_reply, gathered)
            # Check the proposed edits BEFORE anything is written: unread code,
            # placeholders, stale references, unaddressed requirements.
            if hasattr(agent, "preflight"):
                raw_reply, findings = agent.preflight(task, raw_reply, gathered)
                findings = verify_mod.dedupe_findings(findings)
                for f in findings:
                    workspace.log_event(root, f"verify: {f.render()}",
                                        "WARN" if f.severity == "warn"
                                        else "ERROR")
        elif answer_system is None and not parse_edits(raw_reply):
            # P1a shadow mode: a no-edit reply gets the grounded-prose checks
            # logged (citations, ungrounded identifiers, unaddressed
            # requirements), never acted on. A repair prompt is harness
            # diagnostic text, not user requirements: mining it produced
            # coverage clauses like 'Fix these first:' (BUG-314).
            if not is_repair:
                try:
                    from ... import verify as verify_mod
                    for f in verify_mod.prose_shadow(agent, task, raw_reply):
                        workspace.log_event(root, f"prose: {f.render()}", "WARN")
                except Exception:
                    pass
        truncated = bool(getattr(client, "stream_truncated", False))
        if truncated:
            workspace.log_event(root, "answer reply truncated at the output "
                                      "limit", "WARN")
        refusal = _edit_refusal_head(raw_reply)
        contradicted = bool(refusal) and bool(parse_edits(raw_reply))

        if contradicted:
            # A reply that OPENS by refusing yet contains blocks is a small-
            # model coherence failure, not intent: honor the refusal, discard
            # the blocks.
            print(f"  [reply opens by refusing edits (\"{refusal}\") but "
                  f"contains edit blocks; honoring the refusal and discarding "
                  f"them]", file=sys.stderr)
            workspace.log_event(root, f"reply refused edits ('{refusal}') but "
                                      f"contained edit blocks; blocks "
                                      f"discarded", "WARN")
            results, reply = [], raw_reply
        else:
            edit_files = sorted({e.file for e in parse_edits(raw_reply)})
            pre = _svc._fire(cfg, root, "pre_edit", files=edit_files, task=task[:300])
            baseline_tests = None
            if apply and not review and edit_files and getattr(
                    cfg, "verify_tests", False) \
                    and (getattr(cfg, "allow_shell", False)
                         or _svc._test_run_consent(cfg)):
                baseline_tests = _run_tests_recorded(_baseline_index(idx, root), cfg, edit_files)
                _svc._note_baseline_lesson_run(root, cfg, baseline_tests)
            if apply and not review:
                _svc._capture_dom_baseline(root, cfg, edit_files)
            if pre.denied:
                print(f"  [edits blocked by a pre_edit hook: {pre.message}]",
                      file=sys.stderr)
                results = [Result(False, f, f"blocked by a pre_edit hook: "
                                            f"{pre.message}")
                           for f in edit_files]
                reply = raw_reply
            else:
                lsp_gate = (_svc._lsp_gate_begin(root, cfg, edit_files)
                            if apply and not review and edit_files else None)
                results, reply = agent.apply(
                    raw_reply, dry_run=review or not apply, task=task,
                    gathered=gathered,
                    backup_dir=None if review else backup_dir)
                if apply and not review and answer_system is None \
                        and not is_repair and hasattr(agent, "_coverage_pass"):
                    # BUG-213: the ordinary answer path owes the same
                    # batch-level coverage verdict and ONE bounded follow-up
                    # the incremental microloop runs; a zero-intent answer
                    # run used to skip both because it never entered
                    # apply_edit_intents. The guard must NOT require results:
                    # a zero-edit answer is exactly the case that owes the
                    # coverage verdict. Preflight findings were already
                    # logged above: only the new ones reach the log here.
                    logged = {(f.kind, f.file, f.message) for f in findings}
                    results, reply, findings = agent._coverage_pass(
                        task, gathered, results, reply, findings,
                        backup_dir=backup_dir, verbose=True)
                    findings = verify_mod.dedupe_findings(findings)
                    for f in findings:
                        key = (f.kind, f.file, f.message)
                        if key in logged:
                            continue
                        logged.add(key)
                        workspace.log_event(
                            root, f"verify: {f.render()}",
                            "WARN" if f.severity == "warn" else "ERROR")
                    edit_files = sorted(
                        set(edit_files) | {r.file for r in results if r.file})
                if apply and not review and (
                        any(r.ok for r in results) or gather_mut):
                    results, reply, idx, _rec = _recover_generated_test_files(
                        root, cfg, agent, idx, task, gather_mut, results,
                        reply, backup_dir=backup_dir, findings=findings)
                    for _line in _rec:
                        print("  " + _line, file=sys.stderr)
                        workspace.log_event(root, _line)
                    agent.index = idx
                    _post = _svc._fire(cfg, root, "post_edit",
                          files=sorted({r.file for r in results if r.ok}
                                       | set(gather_mut)))
                    results, reply, tests_ok, tests_preexisting_only = _post_edit_tests_recorded(
                        root, cfg, agent, idx, task, results, reply,
                        backup_dir, baseline_tests,
                        sorted(set(_workspace_task_files(root, edit_files))
                               | set(gather_mut)),
                        collect=findings,
                        lsp=_svc._lsp_gate_settle(
                            root, cfg,
                            lsp_gate if any(r.ok for r in results) else None,
                            gather_gate))
                    reply = _attach_post_edit_context(reply, _post)
            if not results and getattr(agent, "noop_discards", None):
                # The reply's only blocks were null edits (SEARCH == REPLACE)
                # dropped by parse_edits: the model had concluded no edit was
                # needed. Honor that instead of re-asking for "real" blocks
                # (the marker matches _is_noop, so the re-ask below is skipped).
                files = ", ".join(dict.fromkeys(agent.noop_discards))
                workspace.log_event(root, f"reply emitted only no-op edit "
                                          f"block(s) ({files}); treated as a "
                                          f"refusal to edit", "WARN")
                reply = _mark_fabricated(reply)
    staged_map = getattr(cfg, "_review_staged_edits", None) or {}
    external_effects = _surviving_task_external_effects(root, cfg, results)
    if not incremental and not structured and not results \
            and not _svc._is_noop(reply) \
            and not contradicted and not gather_mut and not staged_map \
            and not external_effects:
        # Zero edit blocks: one bounded recovery (honour read tool-calls or
        # re-ask with the edit protocol). Skipped for no-op replies ("already
        # complete") and refusals, which are coherent about doing nothing,
        # and for gather-only runs: the mutation ledger proves the work
        # landed during the lookup phase, so pressing the reply for "real"
        # blocks would only invite fabricated no-ops.
        rec = _svc._recover_no_edit_reply(
            root, agent, task, gathered, reply,
            dry_run=review or not apply,
            backup_dir=None if review else backup_dir,
            answer_system=answer_system)
        if rec is not None:
            results, reply = rec
            if results:
                workspace.log_event(
                    root, "answer re-asked; recovered edit blocks", "INFO")
                if apply and not review:
                    # The recovered reply applied edits on its own path; run
                    # the same post-edit test evidence the main apply gets.
                    results, reply, idx, _rec = _recover_generated_test_files(
                        root, cfg, agent, idx, task, gather_mut, results,
                        reply, backup_dir=backup_dir, findings=findings)
                    for _line in _rec:
                        print("  " + _line, file=sys.stderr)
                        workspace.log_event(root, _line)
                    agent.index = idx
                    _post = _svc._fire(cfg, root, "post_edit",
                          files=sorted({r.file for r in results if r.ok}))
                    results, reply, tests_ok, tests_preexisting_only = _post_edit_tests_recorded(
                        root, cfg, agent, idx, task, results, reply,
                        backup_dir, None,
                        _workspace_task_files(
                            root, {e.file for e in parse_edits(reply)}),
                        collect=findings)
                    reply = _attach_post_edit_context(reply, _post)
            else:
                # The "No changes:" declaration is now the reply (run_loop
                # keys its refusal path off _is_noop(tr.reply)).
                workspace.log_event(root, "re-ask declared no changes; "
                                          "honored as a refusal to edit",
                                    "WARN")
        elif not contradicted and getattr(agent, "noop_discards", None):
            # The re-ask itself produced only null edits: same treatment.
            files = ", ".join(dict.fromkeys(agent.noop_discards))
            workspace.log_event(root, f"re-ask produced only no-op edit "
                                      f"block(s) ({files}); treated as a "
                                      f"refusal to edit", "WARN")
            reply = _mark_fabricated(reply)
    if (apply and not review and results
            and not any(r.ok for r in results) and reply):
        # A failed answer reply can be a formatting slip (line-numbered
        # SEARCH/REPLACE bodies copied from the numbered SOURCE). Normalize
        # and re-apply once, bounded to this single attempt, before calling
        # the task failed.
        _norm_reply = _normalize_numbered_edit_reply(reply)
        if _norm_reply != reply and parse_edits(_norm_reply):
            _rec_results = agent._apply_once(
                _norm_reply, False, backup_dir)
            if any(r.ok for r in _rec_results):
                results = _merge_recovery_results(results, _rec_results)
                reply = _norm_reply
                print("  [recovered: stripped line-number prefixes from the "
                      "failed edit reply and re-applied it]", file=sys.stderr)
                workspace.log_event(
                    root, "recovered failed edit reply after stripping "
                          "line-number prefixes", "INFO")
                results, reply, idx, _rec = _recover_generated_test_files(
                    root, cfg, agent, idx, task, gather_mut, results, reply,
                    backup_dir=backup_dir, findings=findings)
                for _line in _rec:
                    print("  " + _line, file=sys.stderr)
                    workspace.log_event(root, _line)
                agent.index = idx
                _post = _svc._fire(cfg, root, "post_edit",
                      files=sorted({r.file for r in results if r.ok}))
                results, reply, tests_ok, tests_preexisting_only = _post_edit_tests_recorded(
                    root, cfg, agent, idx, task, results, reply,
                    backup_dir, None,
                    _workspace_task_files(
                        root, {r.file for r in results if r.ok}),
                    collect=findings)
                reply = _attach_post_edit_context(reply, _post)
    external_effects = _surviving_task_external_effects(root, cfg, results)
    if (not incremental and not structured and not results
            and not contradicted and not fabricated
            and not _svc._is_noop(reply) and not gather_mut
            and not staged_map and not external_effects):
        # A "no changes" declaration is a decision, not a parse failure, and
        # a gather-only run wrote its changes with tool actions instead of
        # blocks -- neither belongs in the log as an ERROR.
        workspace.log_event(root, "no edit blocks parsed from the reply", "ERROR")
    elif results:
        for r in results:
            workspace.log_event(
                root, f"{'applied' if r.ok else 'FAILED'} {r.file}: {r.message}",
                "ERROR" if not r.ok else "INFO")
    try:
        _task_test_runs = _collect_task_test_runs(
            root, agent, task, results=results,
            gather_fingerprint=_gather_fingerprint)
    except Exception:
        _task_test_runs = []
    # R8 provenance for the result frame (BUG-215): the tracker's clause map
    # used to reach only the review page; JSONL/RPC clients got bare edits.
    tracker = getattr(agent, "requirements", None)
    clauses: dict = {}
    clause_texts: dict = {}
    unaccepted: list = []
    can_credit = apply and not review and not gather_refused
    if can_credit and _is_conditional_repair_task(task):
        _cond_probe = type("_CondProbe", (), {})()
        _cond_probe.test_runs = _task_test_runs
        _cond_probe.tests_ok = tests_ok
        _cond_probe.tests_infra = str(
            getattr(cfg, "_tests_infra_kind", "") or "")
        _cond_probe.tests_preexisting_only = tests_preexisting_only
        if not _conditional_repair_miss(root, task, _cond_probe):
            if verify_mod.tracker_matches_task(tracker, task):
                _credit_conditional_repair_clauses(
                    root, tracker, task, _task_test_runs)
            if tests_ok is None:
                tests_ok = True
            _emit_two_phase_close(root, cfg, agent, results, True, findings)
    # A verification-style task that legitimately concludes no edit is needed
    # (an earlier task already landed the fix) is accepted only on fresh,
    # relevant, genuinely green test evidence on the current workspace. Credit
    # its clauses from that evidence so the terminal truth and plan agree
    # with the verified state instead of failing on an unaccepted clause.
    if (can_credit and not results and not gather_mut
            and not external_effects
            and verify_mod.tracker_matches_task(tracker, task)
            and _svc._is_noop(reply)
            and _svc._is_verification_task(task)
            and not _is_conditional_repair_task(task)
            and tests_ok is not False
            and not str(getattr(cfg, "_tests_infra_kind", "") or "")):
        _green_run = _fresh_green_test_run(root, _task_test_runs)
        if _green_run is not None:
            _credit_conditional_repair_clauses(
                root, tracker, task, [_green_run])
            if tests_ok is None:
                tests_ok = True
            # A no-op verification answer has no edit to cite or read; its
            # citation/unread findings describe the reply, not the verified
            # workspace. Keep every product/evidence finding, but do not let
            # those answer-shape errors override fresh green test evidence.
            close_findings = [
                f for f in findings
                if getattr(f, "kind", "") not in ("citation", "unread")
            ]
            _emit_two_phase_close(
                root, cfg, agent, results, True, close_findings)
    _gather_verified = False
    if (can_credit and (gather_mut or external_effects)
            and verify_mod.tracker_matches_task(tracker, task)):
        _gather_verified = bool(_credit_gather_mutation_clauses(
            root, tracker, gather_mut, tests_ok,
            external_effects=external_effects,
            test_runs=_task_test_runs, task=task))
        if tests_ok is None and _gather_verified:
            tests_ok = True
    if can_credit and (external_effects or _gather_verified):
        # The earlier post-edit close (if any) ran before external-effect or
        # gather-mutation credit; emit the settled status now so the terminal
        # event is truthful.
        close_findings = findings
        refused = getattr(agent, "_refused_unread_blocks", ())
        if (_gather_verified and tests_ok is True and refused
                and not _needs_visual_evidence(tracker.task)
                and not tracker.outstanding_obligations()):
            # The discarded answer block was never applied. If gather already
            # landed its exact replacement and it survived the green repair,
            # its obsolete read-span error cannot veto the settled workspace.
            from ..answer import _replacements_on_disk
            if _replacements_on_disk(root, refused):
                duplicates = {b.file for b in refused}
                close_findings = [
                    f for f in findings if not (
                        f.kind == "unread" and f.file in duplicates)]
        _emit_two_phase_close(root, cfg, agent, results, tests_ok, close_findings)
    if verify_mod.tracker_matches_task(tracker, task):
        clauses = tracker.clause_map()
        clause_texts = tracker.clause_texts()
        unaccepted = [req.req_id or req.text for req in tracker
                      if req.is_edit and req.state in (
                          verify_mod.REQ_UNLOCATED, verify_mod.REQ_LOCATED,
                          verify_mod.REQ_READ)]
    # One finding per clause, not per gate that re-checked it (BUG-207).
    findings = verify_mod.dedupe_findings(findings)
    task_ok = False if gather_refused else None
    if gather_refused and apply and not review:
        from ...config import atomic_edits_enabled
        print(f"  [refused by a protected/sensitive/policy guard: "
              f"{', '.join(gather_refused[:8])}]", file=sys.stderr)
        workspace.log_event(
            root, "gather-phase write refused by a protected/sensitive/policy "
                  f"guard: {', '.join(gather_refused[:8])}", "ERROR")
        if atomic_edits_enabled(cfg):
            if backup_dir is not None:
                idx = _svc._restore_backups(root, cfg, backup_dir, idx)
                results = [Result(False, r.file, "rolled back: a write in this "
                                  "task was refused (atomic_edits)")
                           for r in results]
                gather_mut = []
                print("  [atomic_edits: a refused write rolled back every "
                      "change this task made]", file=sys.stderr)
                workspace.log_event(root, "atomic_edits: rolled back the "
                                          "task's changes after a refused write",
                                    "ERROR")
            else:
                print("  [atomic_edits: backups are off, so the partial "
                      "changes could not be rolled back]", file=sys.stderr)
        # Record the policy failure independently of the test verdict, even
        # for a no-edit retry or when another permitted mutation was green.
        findings.extend(verify_mod.Finding(
            "gather_refusal", "error", rel, "Gather write refused by policy")
            for rel in gather_refused)
        _emit_two_phase_close(root, cfg, agent, results, tests_ok, findings)
    applied = False
    settled = False
    no_change_needed = False
    if review:
        if staged_map:
            ans_ok_keys = {
                fileio.path_key(r.file, root=root)
                for r in results
                if getattr(r, "ok", False) and r.file
            }
            extra = [
                sr for k, sr in staged_map.items()
                if k not in ans_ok_keys
            ]
            if extra:
                extra_keys = {
                    fileio.path_key(sr.file, root=root) for sr in extra
                }
                results = [
                    r for r in results
                    if getattr(r, "ok", False)
                    or fileio.path_key(r.file, root=root) not in extra_keys
                ] + extra
        if not parse_edits(reply) and not staged_map:
            print("\n  The model proposed no edits.", file=sys.stderr)
        results = _svc._review(root, results, task, cfg, backup_dir, when,
                          clauses=clauses, clause_texts=clause_texts)
        applied = any(r.ok and "applied" in r.message for r in results)
        settled = applied
    else:
        _svc._report(results, dry_run=not apply)
        # WP-8103: `applied` is strictly "at least one edit Result.ok" --
        # NOT "apply mode was on" and NOT "a gather-phase write landed". A
        # run whose every block failed wrote nothing (BUG-212); a run whose
        # work all landed through gather write/append/move/delete tools is
        # `settled` but not `applied`. Gather-phase mutations are counted
        # into `settled` (and `changed`, below) so they are not lost from
        # task accounting.
        applied = bool(apply and any(r.ok for r in results))
        settled = bool(apply and (any(r.ok for r in results)
                                  or gather_mut or external_effects))
        no_change_needed = bool(
            apply and not gather_refused and not settled
            and not any(not r.ok for r in results)
            and _svc._is_noop(reply))
        if apply and results and not settled:
            print(f"\n[NOTHING APPLIED: all {len(results)} edit target(s) "
                  "failed; zero files were changed]", file=sys.stderr)
            workspace.log_event(
                root, f"NOTHING APPLIED: all {len(results)} edit target(s) "
                      "failed", "ERROR")

    changed: list[str] = []
    if settled:
        from ...edits.validate_targets import is_external_edit_target
        root_resolved = Path(root).resolve()
        reindex: list[str] = []
        for r in results:
            if not r.ok or str(getattr(r, "message", "") or "").startswith("not written"):
                continue
            if getattr(r, "deleted", False):
                # A deleted file leaves the index for good; it must not join
                # `changed` either, or lint/diagnostics receive a dead path.
                try:
                    idx.forget(r.file)
                except Exception:
                    pass
                continue
            if is_external_edit_target(root_resolved, r.file):
                # External effects stay in their own receipt ledger: never
                # workspace-relative `changed`, linting or repo diff inputs.
                continue
            reindex.append(r.file)
            changed.append(r.file)
        # WP-8102: batched reindex, single save.
        try:
            idx = index_mod.reindex_files(idx, reindex, cfg)
        except Exception:
            pass               # a moved file re-indexes on next refresh
        for rel in gather_mut:
            # Gather-phase writes are re-indexed by the tools themselves;
            # only files that still exist join `changed` so lint and the
            # diagnostics check never receive a deleted path.
            if rel not in changed and (root / rel).exists():
                changed.append(rel)
        agent.index = idx

    if settled and changed and int(getattr(cfg, "refresh_summaries", 0) or 0):
        try:
            from ... import roles as roles_mod
            index_mod.refresh_summaries(
                idx, roles_mod.client_for(cfg, "summarizer", client), cfg,
                limit=int(cfg.refresh_summaries), verbose=True)
        except Exception as e:                 # never fail a task over a summary
            print(f"  [summary refresh skipped: {e}]", file=sys.stderr)

    steps_log = list(getattr(agent, "steps_log", []) or [])
    session = None
    if cfg.log_sessions:
        session = workspace.write_session(
            root, safety.redact_secrets_only(task),
            steps_log, safety.redact_secrets_only(reply), results,
            backup_dir, when,
            raw_reply=(safety.redact_secrets_only(raw_reply)
                       if truncated else None))
        print(f"[session: {session.relative_to(root)}]", file=sys.stderr)
    stats = _task_stats(client, usage0, t_started)
    ok_n = sum(1 for r in results if r.ok)
    external_paths = _external_effect_paths(external_effects)
    external_receipts = [
        {key: effect.get(key) for key in (
            "target", "path", "operation", "sha256", "after_sha",
            "existed", "verified", "backup_id")
         if key in effect}
        for effect in external_effects
    ]
    events_mod.get(root, cfg).emit(
        "task", task=task[:200], steps=len(steps_log), applied=applied,
        edits_ok=ok_n, edits_failed=len(results) - ok_n, changed=changed,
        settled=settled, external_effects=external_paths,
        external_effect_receipts=external_receipts,
        findings=[f.kind for f in findings],
        answer_mode=getattr(agent, "answer_mode_used", ""),
        folds=getattr(agent, "fold_count", 0), **stats)
    events_mod.get(root, cfg).emit(
        "result", _full=True, task=task[:200], reply=reply, applied=applied,
        settled=settled, external_effects=external_paths,
        external_effect_receipts=external_receipts,
        edits=[{"file": r.file, "ok": r.ok, "message": r.message,
                "diff": r.diff,
                "clauses": list(clauses.get(fileio_norm(r.file), ()))}
               for r in results],
        clause_texts=clause_texts, unaccepted=unaccepted)
    # Post-run hygiene, non-blocking: scan the files this task touched plus
    # the workspace's sensitive-file ignore state, then emit a masked notice
    # for the GUI banner / TUI transcript. A scan failure never fails a run.
    try:
        security_mod.emit_post_run_notice(root, cfg, files=changed)
    except Exception:
        pass
    if stats.get("calls"):
        print(f"[task: {stats['calls']} calls, {stats['prompt_tokens']:,} "
              f"in / {stats['completion_tokens']:,} out tokens, cache hit "
              f"{stats['cache_hit']:.0%}"
              + (f", {stats['cache_write_tokens']:,} written to cache"
                 if stats.get("cache_write_tokens") else "")
              + (f", ${stats['cost']:.4f}" if stats.get("cost") else "")
              + f", {stats['seconds']:.0f}s]", file=sys.stderr)
    _svc._fire(cfg, root, "post_task", task=task[:300], applied=applied,
          files=changed, ok=ok_n, failed=len(results) - ok_n)
    _svc._journal_append(cfg, "step", steps=len(steps_log),
                    title=_svc._task_title(task)[:200])
    if changed:
        _svc._journal_append(cfg, "edit", files=changed[:200])
    _svc._journal_append(cfg, "model_call", calls=int(stats.get("calls") or 0))
    if (apply and not review and external_effects
            and getattr(cfg, "_auto_step", 0)
            and not any(r.ok for r in results) and not gather_mut):
        # The outer loop's plan tick/done gate asks for an ok edit Result or a
        # workspace-relative change; keep `changed` workspace-only and expose
        # the accepted external effect as an ok Result for that accounting.
        for effect in external_effects:
            path = str(effect.get("path") or effect.get("resolved")
                       or effect.get("target") or "")
            if not path:
                continue
            results.append(Result(
                True, path,
                "approved external write committed and verified",
                after=str(effect.get("content")
                          or effect.get("after") or ""),
                sha=str(effect.get("sha256")
                        or effect.get("after_sha") or "")))
    tr = TaskResult(results, reply, applied, changed, idx, session,
                    steps_log, fabricated=fabricated_only,
                    backup_dir=backup_dir,
                    live_ok=getattr(agent, "live_evidence_ok", None),
                    live_kinds=_live_kinds_of(agent),
                    findings=findings, stats=stats, tests_ok=tests_ok,
                    tests_preexisting_only=tests_preexisting_only,
                    tests_infra=str(getattr(cfg, "_tests_infra_kind", "")
                                    or ""),
                    budget_hit=bool(getattr(agent, "_task_budget_hit", False)),
                    budget_reason=str(getattr(agent, "_task_budget_hit", "")
                                      or ""),
                    stop_reason=(
                        "max_task_seconds"
                        if "max_task_seconds" in str(
                            getattr(agent, "_task_budget_hit", "") or "")
                        else ""),
                    clauses=clauses, clause_texts=clause_texts,
                    unaccepted=unaccepted, ok=task_ok,
                    settled=settled, no_change_needed=no_change_needed,
                    schema_rejections=list(
                        getattr(agent, "schema_rejections", None) or []))
    try:
        tr.test_runs = _task_test_runs
    except Exception:
        tr.test_runs = _collect_task_test_runs(
            root, agent, task, results=results,
            gather_fingerprint=_gather_fingerprint)
    for attr, value in (
            ("external_effects", external_paths),
            ("accepted_external_effects", external_paths),
            ("external_effect_receipts", external_receipts)):
        try:
            setattr(tr, attr, value)
        except Exception:
            pass
    _tp_timeout_msg = str(
        getattr(cfg, "_last_timeout_message", "") or "").strip()
    _bud_txt = str(getattr(tr, "budget_reason", "") or "").strip()
    if not _tp_timeout_msg and _bud_txt.startswith("Timed out:"):
        _tp_timeout_msg = _bud_txt
    if _tp_timeout_msg:
        try:
            tr.stop_reason = str(
                getattr(cfg, "_last_timeout_reason", "") or tr.stop_reason
                or ("max_task_seconds" if "max_task_seconds" in _tp_timeout_msg
                    else "progress_timeout"))
            tr.budget_hit = True
            if not str(getattr(tr, "budget_reason", "") or "").startswith(
                    "Timed out:"):
                tr.budget_reason = tr.stop_reason or tr.budget_reason
            if not getattr(tr, "terminal_error", ""):
                tr.terminal_error = _tp_timeout_msg
        except Exception:
            pass
    return tr


__all__ = [
    "_report", "_structured_files", "_file_param", "_read_requests",
    "_honour_reads", "_recover_no_edit_reply", "_review",
    "_enforce_unified_escalation", "run_investigation_task", "_emit_model_swap",
    "_specialist_route", "_specialist_zero_edit_fallback", "_interleaved_steps",
    "_run_interleaved_task", "run_task", "_policy_denied", "_run_ladder",
    "_run_ladder_inner", "_run_task_once",
    "_READ_INVOKE_RE", "_READ_TOOLCALL_RE", "_TOOLCALL_IS_READ_RE",
    "_READ_BLOCK_RE", "_FILEPATH_PARAM_RE", "_FILEPATH_EQ_PARAM_RE",
    "_FILEPATH_TAG_RE", "_MAX_RECOVERY_ROUNDS", "_MAX_RECOVERY_FILES",
    "_MAX_FILE_CHARS", "_MAX_EXTRA_CHARS", "_NO_EDIT_TASK_RE",
    "_INFORMATIONAL_TASK_RE", "_EDIT_INTENT_RE", "_INTERLEAVED_CALL_FLOOR",
    "_INTERLEAVED_LIVE_TOOLS",
]


# ARCH-24: explicit LoopServices DI (replaces the scattered
# _loop_attr/_agent_attr sys.modules lookups).
_svc = LoopServices()
_svc.register("_cancel_requested", _cancel_requested)
_svc.register("_capture_contract_baseline", _capture_contract_baseline)
_svc.register("_capture_dom_baseline", _capture_dom_baseline)
_svc.register("_capture_frontend_baseline", _capture_frontend_baseline)
_svc.register("_capture_lang_baseline", _capture_lang_baseline)
_svc.register("_capture_static_baseline", _capture_static_baseline)
_svc.register("_checkpoint_task", _checkpoint_task)
_svc.register("_emit_model_swap", _emit_model_swap)
_svc.register("_emit_run_cancelled", _emit_run_cancelled)
_svc.register("_fire", _fire)
_svc.register("_frontend_enabled", _frontend_enabled)
_svc.register("_hybrid_evict", _hybrid_evict)
_svc.register("_hybrid_finish", _hybrid_finish)
_svc.register("_hybrid_stage1", _hybrid_stage1)
_svc.register("_infer_task_checks", _infer_task_checks)
_svc.register("_is_noop", _is_noop)
_svc.register("_is_verification_task", _is_verification_task)
_svc.register("_journal_append", _journal_append)
_svc.register("_journal_close", _journal_close)
_svc.register("_journal_open", _journal_open)
_svc.register("_lang_gates_enabled", _lang_gates_enabled)
_svc.register("_lsp_gate_begin", _lsp_gate_begin)
_svc.register("_lsp_gate_settle", _lsp_gate_settle)
_svc.register("_note_baseline_lesson_run", _note_baseline_lesson_run)
_svc.register("_policy_denied", _policy_denied)
_svc.register("_post_edit_lint_incremental", _post_edit_lint_incremental)
_svc.register("_post_edit_tests", _post_edit_tests)
_svc.register("_recover_atomic", _recover_atomic)
_svc.register("_recover_no_edit_reply", _recover_no_edit_reply)
_svc.register("_report", _report)
_svc.register("_restore_backups", _restore_backups)
_svc.register("_restore_task_checks", _restore_task_checks)
_svc.register("_review", _review)
_svc.register("_rollback_attempt", _rollback_attempt)
_svc.register("_run_interleaved_task", _run_interleaved_task)
_svc.register("_run_ladder", _run_ladder)
_svc.register("_run_task_once", _run_task_once)
_svc.register("_run_tests", _run_tests)
_svc.register("_specialist_route", _specialist_route)
_svc.register("_specialist_zero_edit_fallback", _specialist_zero_edit_fallback)
_svc.register("_static_enabled", _static_enabled)
_svc.register("_suggest_escalation", _suggest_escalation)
_svc.register("_task_title", _task_title)
_svc.register("_test_run_consent", _test_run_consent)
_svc.register("hybrid_active", hybrid_active)
_svc.register("safe_text", safe_text)
