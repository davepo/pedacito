"""Agent class delegating to context, gather, answer, and repair helpers."""

from __future__ import annotations

import contextlib
import hashlib
import sys
import time
from pathlib import Path

from .. import action_log as action_log_mod
from .. import config as config_mod
from .. import events as events_mod
from .. import fileio
from .. import fold as fold_mod
from .. import hooks as hooks_mod
from .. import prompt_inspect as prompt_inspect_mod
from .. import prompts as prompts_mod
from .. import tools as tools_mod
from ..edits import Result as _EditResult, parse_edits as _parse_edits
from ..llm import _always_thinks, _is_local_server
from ..tools import schema_for
from . import answer as _answer_mod
from . import context as _context_mod
from . import gather as _gather_mod
from . import repair as _repair_mod
from .types import (
    _MAX_HYPOTHESIS_LEDGER,
    EvidenceSpan,
    EvidenceStore,
    TaskRunContext,
    WorkspaceRevision,
    _cancel_requested,
    _norm_key,
    sha256_text,
    task_context,
)


def _fast_git_head(root) -> str:
    """Best-effort current git HEAD hash without spawning a subprocess."""
    if not root:
        return ""
    try:
        git_dir = Path(root) / ".git"
        if git_dir.is_file():
            raw = git_dir.read_text(encoding="utf-8", errors="replace").strip()
            if raw.lower().startswith("gitdir:"):
                target = Path(raw.split(":", 1)[1].strip())
                git_dir = target if target.is_absolute() else (Path(root) / target)
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return ""
        head_txt = head_file.read_text(encoding="utf-8", errors="replace").strip()
        if head_txt.startswith("ref:"):
            ref_rel = head_txt.split(":", 1)[1].strip()
            ref_file = git_dir / ref_rel
            if ref_file.is_file():
                return ref_file.read_text(encoding="utf-8", errors="replace").strip()[:12]
            packed = git_dir / "packed-refs"
            if packed.is_file():
                for ln in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not ln or ln.startswith("#") or ln.startswith("^"):
                        continue
                    parts = ln.split(" ", 1)
                    if len(parts) == 2 and parts[1].strip() == ref_rel:
                        return parts[0].strip()[:12]
            return ref_rel[:24]
        return head_txt[:12]
    except Exception:
        return ""


def _record_edit_results(agent, results, start_e: float, start_m: float,
                         *, dry_run: bool = False) -> None:
    cfg = getattr(agent, "cfg", None)
    if action_log_mod.recorder_for(cfg) is None:
        return
    end_e, end_m = time.time(), time.monotonic()
    for r in results or ():
        try:
            ok = bool(getattr(r, "ok", False))
            rel = getattr(r, "file", "") or None
            meta = {
                "dry_run": bool(dry_run),
                "fuzzy": bool(getattr(r, "fuzzy", False)),
                "deleted": bool(getattr(r, "deleted", False)),
            }
            if dry_run:
                meta["dry_run"] = True
            action_log_mod.record(
                cfg, phase="apply",
                action="edit", ok=ok, target=rel,
                start_epoch=start_e, start_mono=start_m,
                end_epoch=end_e, end_mono=end_m, meta=meta)
        except Exception:
            continue


class Agent:
    """Runs one task against an Index and a model client: gather source,
    generate an answer or edits, and apply those edits."""



    def __init__(self, index, client, cfg):
        """Bind the agent to a project Index, an LLMClient, and a Config."""
        self.index = index
        self.client = client
        self.cfg = cfg
        # Keep the prompt layer's project-root pointer valid before gather():
        # persistent rules and prompt overrides resolve from it, and callers
        # (tests, scaffold, explain) may ask for an answer without a lookup.
        try:
            if getattr(index, "root", None) is not None:
                self.cfg._root = str(index.root)
        except Exception:
            pass
        # The tool dispatcher resolves a `task` subagent's parent through this
        # back-reference (kept out of dispatch()'s call signature so existing
        # monkeypatched dispatchers remain compatible).
        try:
            self.cfg._agent = self
        except Exception:
            pass
        # Set by gather(); _repair_source() falls back to it for files no
        # longer on disk.
        self.gathered_source = ""
        # Explicitly pinned context resolved from the task's @mentions and
        # the request's `pinned` list. `pinned_context` is already-rendered
        # source placed ahead of every automatically retrieved item.
        self.pinned_items: list = []
        self.pinned_context = ""
        # When set, gather() mines "files the task will change" from this text
        # (the clean plan title) instead of the full prompt, so goal prose and
        # prior reports do not become forced must-reads.
        self.task_targets: str | None = None
        # True once a run/browser/screenshot step executed successfully. The
        # outer loop's evidence gate reads this: an attempted-but-failed
        # browser launch is not live evidence.
        self.live_evidence_ok = False
        # WHICH live actions succeeded ("run", "run_test", "browser",
        # "screenshot"). A title asking what the page/canvas SHOWED is not
        # satisfied by a `run` that only started the process, so the gate
        # reads the kinds, not just the flag.
        self.live_evidence_kinds: set[str] = set()
        # Telemetry sink (events.EventLog); bound on first gather.
        self.events = None
        # Prompt budget provenance for the last gather/answer (PromptReport):
        # hashes and counts only, never section text. `_prompt_capture` is
        # reactivated across the two phases so answer sections append to the
        # same run report.
        self.prompt_report = None
        self._prompt_capture = None
        self._prompt_prev = None
        # Gather conversation kept for answer continuation (see answer()).
        self._messages: list[dict] = []
        # Content-addressed evidence store and the read ledger:
        # every displayed span is hashed here; the ledger maps normalised
        # file -> (start, end) spans in display order. Both reset per run.
        self.evidence = EvidenceStore()
        self._read_spans: dict[str, list[tuple[int, int]]] = {}
        # Explicit NEED / implicit repair rehydration rounds used this run
        # (telemetry; reset in gather).
        self.rehydration_rounds = 0
        # Requirement evidence state machine and the diagnostics whose
        # exact spans the answer packer must pin. Both reset per task.
        self.requirements = None
        self.active_diagnostics: dict = {}
        # One-shot repair test-lock (TECHNIQUES.md #46): armed by a gate
        # repair re-ask, consumed by the next REAL apply. None = no lock.
        self._repair_lock_task: str | None = None
        self._repair_lock_exempt: set = set()
        # Task-level budget guard (BUG-218): wall-clock and output-token
        # snapshot taken at gather start; every later phase checks the delta
        # before spending another model call. 0 means no task is running
        # (scaffold builds never gather, so they are not budgeted here).
        self._task_t0 = 0.0
        self._task_tokens0 = 0
        self._task_clients: list = []
        self._task_budget_hit = ""
        self._lossy = False
        self.fold_count = 0
        self.answer_mode_used = "rebuild"
        self._gather_task = ""
        # Creative/design (Builder) mode for the current task: warmer answer
        # sampling, a >= 8192-token reply floor, the designer persona, and the
        # whole-rewrite bypass. Set per task by gather/answer/apply_edit_intents.
        self._creative_task = False
        self._rules_shown: set[str] = set()
        # SEARCH blocks that matched nowhere in the file, over every apply()
        # round of this agent (the eval row reports it next to repair calls).
        self.search_mismatches = 0
        # Harness-owned TRIED & FAILED hypothesis ledger: up to 5 compact
        # `(target, concise_error)` entries carried into repair prompts and
        # STATE folds so small models stop repeating broken patches.
        self._failed_hypotheses: list[tuple[str, str]] = []
        # N0-C2 / N0-C3: monotonic attempt fencing & workspace-revision-bound caches.
        try:
            ctx = task_context(cfg)
            self._attempt_id: int = max(1, int(getattr(ctx, "attempt_id", 1) or 1))
        except Exception:
            self._attempt_id = 1
        self._mutation_seq: int = 0
        self._read_span_meta: dict[str, dict] = {}
        self._diagnostics_revision: WorkspaceRevision | None = None
        self._diagnostics_hashes: dict[str, str] = {}
        self._workspace_revision: WorkspaceRevision = self.current_workspace_revision()
        self._carry_evidence_on_gather: bool = False
        self._last_strategy_signals: dict = {}

    def _record_failed_hypothesis(self, target: str, error: str) -> None:
        return _context_mod.record_failed_hypothesis(self, target, error)

    def _format_hypothesis_ledger(self) -> str:
        return _context_mod.format_hypothesis_ledger(self)

    def _creative_for(self, task: str) -> bool:
        """Whether creative/design (Builder) mode applies to this task: forced
        by `creative_mode`, else auto-detected from the task and its file
        targets when `creative_auto` is on."""
        if getattr(self.cfg, "creative_mode", False):
            return True
        if not getattr(self.cfg, "creative_auto", True):
            return False
        try:
            targets = sorted(self._task_file_targets(task)) if task else []
        except Exception:
            targets = []
        return prompts_mod.is_creative_or_design_task(task, targets)

    def _answer_max_tokens(self, budget: int | None) -> int:
        """The answer reply budget. Creative/design tasks get a >= 8192-token
        floor so a whole page is not cut off mid-file; request_max_tokens_cap
        and chat()'s window-fit still bound it. Non-creative tasks keep the
        configured budget unchanged."""
        base = int(budget or self.cfg.max_tokens_answer)
        if not getattr(self, "_creative_task", False):
            return base
        base = max(base, 8192)
        cap = int(getattr(self.cfg, "request_max_tokens_cap", 0) or 0)
        return min(base, cap) if cap else base

    def _phase_temp(self, setting: str, client=None):
        """Context manager that samples at `cfg.<setting>`
        (temperature_answer / temperature_repair) for the calls inside it.
        A no-op when the setting is None (the global temperature applies),
        when the client cannot override (replay), or when an outer override is
        already active (best_of's higher temperature for its extra candidates
        must not be reset to the answer value). A creative/design answer sways
        RELATIVE to its calibrated baseline (see
        config.effective_creative_temperature) on local servers; hosted
        endpoints tune their own sampling and receive no temperature key at
        all (see llm.py)."""
        client = self.client if client is None else client
        cfg = getattr(client, "cfg", None) or self.cfg
        value = getattr(cfg, setting, None)
        if setting == "temperature_answer" \
                and getattr(self, "_creative_task", False) \
                and _is_local_server(cfg):
            base = float(value) if value is not None \
                else float(getattr(cfg, "temperature", 0.3))
            value = config_mod.effective_creative_temperature(cfg, base)
        if value is None or not hasattr(client, "temperature") \
                or getattr(client, "_temp_override", None) is not None:
            return contextlib.nullcontext()
        return client.temperature(float(value))

    def _chat_at(self, setting: str, messages, client=None, **kw):
        """`client.chat(messages, **kw)` at the phase temperature `setting`.

        Edit generation and repair calls ask for non-thinking mode for models
        that always reason. Such families mostly ignore the switch, but the
        request is harmless and the servers that honour it stop burning the
        whole reply budget on hidden reasoning before the edit block."""
        client = self.client if client is None else client
        if setting in ("temperature_answer", "temperature_repair") \
                and "disable_thinking" not in kw:
            try:
                model = str(getattr(getattr(client, "cfg", None), "model",
                                    "") or "")
                if _always_thinks(model):
                    kw["disable_thinking"] = True
            except Exception:
                pass
        with self._phase_temp(setting, client):
            return client.chat(messages, **kw)

    def _set_site(self, site: str, client=None) -> None:
        """Label the client's current call site for usage accounting."""
        try:
            (self.client if client is None else client).site = site
        except Exception:
            pass

    def _task_budget_spent(self) -> tuple[float, int]:
        """(seconds, completion tokens) this task has spent since gather
        started, across every client the task uses (scout included)."""
        secs = time.time() - self._task_t0 if self._task_t0 else 0.0
        toks = 0
        for c in self._task_clients or [self.client]:
            st = getattr(c, "stats", None) or {}
            try:
                toks += int(st.get("completion_tokens", 0) or 0)
            except (TypeError, ValueError):
                pass
        return secs, max(0, toks - self._task_tokens0)

    def _task_budget_exceeded(self, phase: str) -> bool:
        """True when this task spent its wall-clock or output-token ceiling
        (cfg.max_task_seconds / max_task_completion_tokens, BUG-218). The
        caller stops re-asking and reports what landed; the verdict is
        printed and emitted exactly once per task."""
        if not self._task_t0:
            return False            # no task snapshot (e.g. scaffold builds)
        if self._task_budget_hit:
            return True
        cap_t = float(getattr(self.cfg, "max_task_seconds", 0) or 0)
        cap_k = int(getattr(self.cfg, "max_task_completion_tokens", 0) or 0)
        if cap_t <= 0 and cap_k <= 0:
            return False
        secs, toks = self._task_budget_spent()
        why = ""
        if cap_t > 0 and secs >= cap_t:
            from .types import timeout_stop_message
            why = timeout_stop_message("max_task_seconds", cap_t)
        elif cap_k > 0 and toks >= cap_k:
            why = (f"{toks:,} output tokens >= "
                   f"max_task_completion_tokens={cap_k:,}")
        if not why:
            return False
        self._task_budget_hit = why
        print(f"\n[task budget exhausted ({why}); stopping the {phase} "
              "phase -- no more model calls for this task]", file=sys.stderr)
        try:
            self._emit("task_budget", phase=phase, reason=why,
                       seconds=round(secs, 1), completion_tokens=toks)
        except Exception:
            pass
        return True

    def _gather_client(self):
        return _gather_mod.gather_client(self)

    def _map(self, task: str) -> tuple[str, str]:
        """(map text, tier) for `task`; index doubles that predate the
        ranked map (`map_for_prompt(cfg)`) still work."""
        try:
            return self.index.map_for_prompt(self.cfg, task=task)
        except TypeError:
            return self.index.map_for_prompt(self.cfg)

    def _fewshot_shots(self, read_lines: int = 40) -> list[dict]:
        return _gather_mod.fewshot_shots(self, read_lines=read_lines)

    def _prime_fewshot(self, client=None) -> None:
        return _gather_mod.prime_fewshot(self, client=client)

    def _lead_notes(self) -> str:
        return _gather_mod.lead_notes(self)

    def _emit(self, kind: str, **fields) -> None:
        if self.events is not None:
            self.events.emit(kind, **fields)

    def _take_steering(self, **fields) -> list[str]:
        """Drain mid-run steering notes at a model-call safe step and emit one
        ``steer`` event per delivered note (carrying the note text so the
        surface can publish it in the transcript)."""
        from .. import steering as steering_mod
        notes = steering_mod.drain(getattr(self.cfg, "_steer", None))
        for note in notes:
            self._emit("steer", chars=len(note), note=str(note)[:4000],
                       **fields)
        return notes

    # ------------------------------------------------- prompt provenance
    def _prompt_begin(self, root) -> None:
        """Start (or restart) this run's prompt capture.

        The capture stores hashes, lengths, dispositions and rule/skill/
        memory IDs only; section text is hashed and discarded immediately.
        It never changes a message, a prompt prefix or a request body.
        """
        session_id = ""
        try:
            from .. import session_ctx
            sess = session_ctx.current_session()
            if sess is not None:
                session_id = sess.session_id
        except Exception:
            session_id = ""
        actions: tuple[str, ...] = ()
        try:
            actions = tools_mod.schema_action_names(schema_for(self.cfg))
        except Exception:
            actions = ()
        router: dict = {}
        try:
            from .. import hybrid_routing
            router = hybrid_routing.last_routing(self.cfg)
        except Exception:
            router = {}
        self._prompt_prev = prompt_inspect_mod.current_capture()
        self._prompt_capture = prompt_inspect_mod.begin_capture(
            model=str(getattr(self.cfg, "model", "") or ""),
            root=root,
            session_id=session_id,
            schema_actions=actions,
            router=router,
        )

    def _prompt_rest(self) -> None:
        """Restore whatever capture was active before this agent's phase."""
        prompt_inspect_mod.activate(self._prompt_prev)

    def _prompt_finish(self) -> None:
        """Persist + emit the current report; never fail the task."""
        capture = self._prompt_capture
        if capture is None:
            return
        try:
            self.prompt_report = capture.report()
            capture.save(force=True)
            events_mod.emit_prompt_report(self.events, self.prompt_report)
        except Exception:
            pass

    def _prompt_resume(self):
        """Reactivate this run's capture for the answer phase."""
        capture = self._prompt_capture
        if capture is None:
            try:
                root = getattr(self.index, "root", None)
            except Exception:
                root = None
            self._prompt_begin(root)
            capture = self._prompt_capture
        if capture is None:
            return None
        return prompt_inspect_mod.activate(capture)

    def _run_cancelled(self) -> bool:
        """True when the active run's cancel token was set (GUI Stop/TUI
        Ctrl-C). Delegates to loop.types._cancel_requested so all engines
        share one cancellation truth."""
        return _cancel_requested(self.cfg, self.client)

    def bind_attempt(self, attempt_id: int | None = None) -> int:
        """Explicitly bind this agent to the active attempt boundary (N0-C2).

        Only valid task/attempt boundaries call this (a new ``run_task`` for a
        persistent warm RPC/ACP agent, or a fresh coordinator attempt). The
        stale-worker fence in :meth:`_attempt_is_current` remains an exact
        equality check; an old attempt's agent is never implicitly rebound.
        """
        if attempt_id is None:
            try:
                ctx = task_context(self.cfg)
                attempt_id = int(getattr(ctx, "attempt_id", 1) or 1)
            except Exception:
                attempt_id = int(getattr(self, "_attempt_id", 1) or 1)
        cur = max(1, int(attempt_id or 1))
        ctx = getattr(self.cfg, "_task_context", None)
        if isinstance(ctx, TaskRunContext):
            try:
                ctx.attempt_id = cur
            except Exception:
                pass
        try:
            self.cfg._attempt_id = cur
        except Exception:
            pass
        self._attempt_id = cur
        return cur

    rebind_attempt = bind_attempt

    def _attempt_is_current(self) -> bool:
        """True when this agent's bound attempt_id matches TaskRunContext and
        the run is not cancelled (N0-C2)."""
        if self._run_cancelled():
            return False
        ctx = getattr(self.cfg, "_task_context", None)
        if isinstance(ctx, TaskRunContext):
            cur = int(getattr(ctx, "attempt_id", 1) or 1)
            bound = int(getattr(self, "_attempt_id", cur) or cur)
            if cur != bound:
                return False
        cfg_att = getattr(self.cfg, "_attempt_id", None)
        if cfg_att is not None:
            try:
                if int(cfg_att) != int(getattr(self, "_attempt_id", int(cfg_att))):
                    return False
            except (TypeError, ValueError):
                pass
        return True

    def current_workspace_revision(self, mutation_seq: int | None = None) -> WorkspaceRevision:
        """Canonical WorkspaceRevision(index_generation, git_head, mutation_seq)
        synced onto TaskRunContext (N0-C3)."""
        root = getattr(getattr(self, "index", None), "root", None)
        idx_gen = int(getattr(getattr(self, "index", None), "generation", 0) or 0)
        git_head = _fast_git_head(root)
        ctx = getattr(self.cfg, "_task_context", None)
        ctx_seq = int(getattr(getattr(ctx, "workspace_revision", None), "mutation_seq", 0) or 0)
        cur_seq = max(int(getattr(self, "_mutation_seq", 0) or 0), ctx_seq)
        if mutation_seq is not None:
            cur_seq = max(cur_seq, int(mutation_seq))
        self._mutation_seq = cur_seq
        rev = WorkspaceRevision(
            index_generation=idx_gen,
            git_head=git_head,
            mutation_seq=cur_seq,
        )
        self._workspace_revision = rev
        if isinstance(ctx, TaskRunContext):
            ctx.workspace_revision = rev
        ev_store = getattr(self, "evidence", None)
        binder = getattr(ev_store, "bind_revision", None)
        if callable(binder):
            binder(rev)
        return rev

    def _file_content_hash(self, rel: str) -> str:
        """SHA-256 of `rel` on disk, or '' if missing/unreadable."""
        root = getattr(getattr(self, "index", None), "root", None)
        norm = fileio.normalise_rel(str(rel or ""))
        if not root or not norm:
            return ""
        p = Path(root) / norm
        try:
            if not p.is_file():
                return ""
            return hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            return ""

    def bind_read_span_meta(self, file: str, *, file_hash: str | None = None) -> None:
        """Bind read-span key metadata to the current WorkspaceRevision and file hash."""
        norm = fileio.normalise_rel(str(file or ""))
        key = _norm_key(norm)
        if not key:
            return
        if not isinstance(getattr(self, "_read_span_meta", None), dict):
            self._read_span_meta = {}
        self._read_span_meta[key] = {
            "file": norm,
            "hash": file_hash if file_hash is not None else self._file_content_hash(norm),
            "revision": self.current_workspace_revision(),
        }

    def record_read_span(self, file: str, start: int, end: int, *,
                         file_hash: str | None = None) -> None:
        """Record a read span and bind it to current WorkspaceRevision/file hash."""
        norm = fileio.normalise_rel(str(file or ""))
        key = _norm_key(norm)
        if not key:
            return
        if not isinstance(getattr(self, "_read_spans", None), dict):
            self._read_spans = {}
        span = (int(start), int(end))
        ledger = self._read_spans.setdefault(key, [])
        if span not in ledger:
            ledger.append(span)
        self.bind_read_span_meta(norm, file_hash=file_hash)

    def validate_read_spans(self, *, files: list[str] | tuple[str, ...] | None = None) -> list[str]:
        """Evict any _read_spans / active_diagnostics whose file hash or git_head
        went stale on disk (N0-C3). Returns evicted keys."""
        if not isinstance(getattr(self, "_read_spans", None), dict):
            return []
        meta_map = getattr(self, "_read_span_meta", None)
        if not isinstance(meta_map, dict):
            meta_map = {}
            self._read_span_meta = meta_map
        cur_rev = self.current_workspace_revision()
        for m in meta_map.values():
            rev = m.get("revision")
            if isinstance(rev, WorkspaceRevision) and rev.git_head != cur_rev.git_head:
                evicted = list(self._read_spans.keys())
                self.invalidate_all(reason="git_head_changed")
                return evicted
        filter_keys = {_norm_key(f) for f in files if f} if files is not None else None
        evicted: list[str] = []
        evicted_files: list[str] = []
        for key in list(self._read_spans.keys()):
            if filter_keys is not None and key not in filter_keys:
                continue
            m = meta_map.get(key)
            if not isinstance(m, dict):
                continue
            rel = str(m.get("file") or key)
            recorded_hash = str(m.get("hash") or "")
            cur_hash = self._file_content_hash(rel)
            if not cur_hash or (recorded_hash and cur_hash != recorded_hash):
                evicted.append(key)
                self._read_spans.pop(key, None)
                meta_map.pop(key, None)
                self._evict_diagnostics_key(key)
                evicted_files.append(rel)
        if evicted:
            ev_store = getattr(self, "evidence", None)
            invalidate = getattr(ev_store, "invalidate_files", None)
            if callable(invalidate):
                invalidate(evicted_files or evicted, reason="stale_file",
                           revision=cur_rev)
            else:
                ev_spans = getattr(ev_store, "spans", None)
                if isinstance(ev_spans, list) and ev_spans:
                    evicted_set = set(evicted)
                    ev_store.spans = [
                        sp for sp in ev_spans
                        if _norm_key(getattr(sp, "file", "") or "") not in evicted_set
                    ]
        return evicted

    def _evict_diagnostics_key(self, key: str) -> None:
        if isinstance(getattr(self, "active_diagnostics", None), dict):
            for dk in list(self.active_diagnostics.keys()):
                if _norm_key(dk) == key:
                    self.active_diagnostics.pop(dk, None)
        if isinstance(getattr(self, "_diagnostics_hashes", None), dict):
            self._diagnostics_hashes.pop(key, None)

    def invalidate_files(self, *paths: str, reason: str = "mutation") -> list[str]:
        """Targeted invalidation of _read_spans and active_diagnostics for modified,
        moved/renamed, or deleted files (N0-C3)."""
        keys = {_norm_key(p) for p in paths if str(p or "").strip()}
        if not keys:
            return []
        evicted: list[str] = []
        if isinstance(getattr(self, "_read_spans", None), dict):
            for k in list(self._read_spans.keys()):
                if k in keys:
                    self._read_spans.pop(k, None)
                    evicted.append(k)
        if isinstance(getattr(self, "_read_span_meta", None), dict):
            for k in keys:
                self._read_span_meta.pop(k, None)
        for k in keys:
            self._evict_diagnostics_key(k)
        self._mutation_seq = int(getattr(self, "_mutation_seq", 0) or 0) + 1
        new_rev = self.current_workspace_revision()
        if reason != "edit_applied":
            ev_store = getattr(self, "evidence", None)
            invalidate = getattr(ev_store, "invalidate_files", None)
            if callable(invalidate):
                invalidate(list(paths), reason=reason, revision=new_rev)
            else:
                ev_spans = getattr(ev_store, "spans", None)
                if isinstance(ev_spans, list) and ev_spans:
                    ev_store.spans = [
                        sp for sp in ev_spans
                        if _norm_key(getattr(sp, "file", "") or "") not in keys
                    ]
            req_inv = getattr(getattr(self, "requirements", None), "invalidate_files", None)
            if callable(req_inv):
                try:
                    req_inv(list(paths))
                except Exception:
                    pass
        return evicted

    def invalidate_all(self, *, reason: str = "rollback") -> None:
        """Full invalidation of _read_spans and active_diagnostics on rollback or
        branch switch (N0-C3)."""
        if isinstance(getattr(self, "_read_spans", None), dict):
            self._read_spans.clear()
        if isinstance(getattr(self, "_read_span_meta", None), dict):
            self._read_span_meta.clear()
        if isinstance(getattr(self, "active_diagnostics", None), dict):
            self.active_diagnostics.clear()
        if isinstance(getattr(self, "_diagnostics_hashes", None), dict):
            self._diagnostics_hashes.clear()
        self._diagnostics_revision = None
        self._mutation_seq = int(getattr(self, "_mutation_seq", 0) or 0) + 1
        new_rev = self.current_workspace_revision()
        ev_store = getattr(self, "evidence", None)
        invalidate = getattr(ev_store, "invalidate_all", None)
        if callable(invalidate):
            invalidate(reason=reason, revision=new_rev)
        else:
            ev_spans = getattr(ev_store, "spans", None)
            if isinstance(ev_spans, list):
                ev_spans.clear()
        req_rb = getattr(getattr(self, "requirements", None), "on_rollback", None)
        if callable(req_rb):
            try:
                req_rb()
            except Exception:
                pass

    def bind_active_diagnostics(self, found: dict | None) -> dict:
        """Bind `active_diagnostics` to the current WorkspaceRevision and file hashes."""
        self.active_diagnostics = dict(found or {})
        self._diagnostics_revision = self.current_workspace_revision()
        self._diagnostics_hashes = {
            _norm_key(rel): self._file_content_hash(rel)
            for rel in self.active_diagnostics
        }
        return self.active_diagnostics

    def valid_active_diagnostics(self) -> dict:
        """Return still-valid active_diagnostics, evicting entries whose file hash
        or git_head changed since capture."""
        if not isinstance(getattr(self, "active_diagnostics", None), dict) or not self.active_diagnostics:
            return {}
        cur_rev = self.current_workspace_revision()
        diag_rev = getattr(self, "_diagnostics_revision", None)
        if isinstance(diag_rev, WorkspaceRevision) and diag_rev.git_head != cur_rev.git_head:
            self.invalidate_all(reason="git_head_changed")
            return {}
        hashes = getattr(self, "_diagnostics_hashes", None) or {}
        for dk in list(self.active_diagnostics.keys()):
            key = _norm_key(dk)
            recorded = hashes.get(key)
            if recorded is None:
                continue
            cur_hash = self._file_content_hash(dk)
            if not cur_hash or (recorded and cur_hash != recorded):
                self._evict_diagnostics_key(key)
        return self.active_diagnostics

    def carry_evidence_from(self, prev_agent) -> int:
        """Re-verify and carry valid EvidenceStore spans and _failed_hypotheses from
        a prior attempt's Agent across a strategy/repair transition."""
        if prev_agent is None:
            return 0
        root = getattr(getattr(self, "index", None), "root", None)
        carried = 0
        prev_store = getattr(prev_agent, "evidence", None)
        for span in list(getattr(prev_store, "spans", ()) or ()):
            if not isinstance(span, EvidenceSpan) or not span.file:
                continue
            if not root:
                continue
            p = Path(root) / fileio.normalise_rel(span.file)
            if not p.is_file():
                continue
            try:
                lines = fileio.read_lines(p)
            except OSError:
                continue
            if lines and lines[-1] == "" and len(lines) > 1:
                lines = lines[:-1]
            s = max(1, int(span.start))
            e = min(int(span.end), len(lines))
            if not lines or s > len(lines) or e < s:
                continue
            disk_text = "\n".join(lines[s - 1:e])
            if sha256_text(disk_text) != span.content_sha:
                continue
            self.evidence.record(span.file, s, e, disk_text, span.read_step,
                                 revision=self.current_workspace_revision())
            self.record_read_span(span.file, s, e)
            carried += 1
        seen_hyp = {(t, e) for t, e in getattr(self, "_failed_hypotheses", ())}
        for target, err in list(getattr(prev_agent, "_failed_hypotheses", ()) or ()):
            pair = (target, err)
            if pair not in seen_hyp:
                seen_hyp.add(pair)
                self._failed_hypotheses.append(pair)
        if len(self._failed_hypotheses) > _MAX_HYPOTHESIS_LEDGER:
            del self._failed_hypotheses[:-_MAX_HYPOTHESIS_LEDGER]
        if carried:
            self._carry_evidence_on_gather = True
        return carried

    def _note_lease_strike(self, task: str) -> None:
        """A no-progress lease spent on this task. TWO leases on one task
        (across its attempts) are an escalation signal: the profile is not
        going to unstick itself, so suggest the `escalate` rung instead of
        spending a third lease on the same profile. A success clears the
        task's strikes (loop.run_task)."""
        strikes = self.cfg.__dict__.setdefault("_lease_strikes", {})
        key = " ".join((task or "").split())[:200]
        n = int(strikes.get(key, 0)) + 1
        strikes[key] = n
        if len(strikes) > 64:                      # bound the ledger
            for k in list(strikes)[:len(strikes) - 64]:
                strikes.pop(k, None)
        if n >= 2 and not getattr(self.cfg, "_task_escalation_reason", ""):
            reason = (f"{n} consecutive stalled attempts on one task; "
                      "the model keeps repeating lookups without new "
                      "evidence")
            self.cfg._task_escalation_reason = reason
            self._emit("escalation_suggested", reason=reason,
                       profile=getattr(self.cfg, "active_profile", "") or "")
            print(f"  [escalation suggested: {reason}]", file=sys.stderr)

    def _hook(self, event: str, **fields):
        """Fire a user hook (hooks.py) when one is configured for `event`."""
        root = getattr(self.index, "root", None)
        if root is None or not hooks_mod.has_hooks(self.cfg, event, root):
            return hooks_mod.HookResult()
        return hooks_mod.fire(self.cfg, root, event, **fields)

    def _cap_observation(self, action: str, obs: str) -> str:
        return _gather_mod.cap_observation(self, action, obs)

    def _read_budget_chars(self) -> float:
        return _gather_mod.read_budget_chars(self)

    def _clip_read_to_token_budget(self, obs: str) -> str:
        return _gather_mod.clip_read_to_token_budget(self, obs)

    def _record_evidence(self, obs: str, step: int) -> EvidenceSpan | None:
        return _gather_mod.record_evidence(self, obs, step)

    def _collapse_repair_turns(self, messages: list[dict], prefix_index: int,
                               *, receipt: str = "", clean_reply: str = "",
                               reason: str = "") -> int:
        return _repair_mod.collapse_repair_turns(
            self, messages, prefix_index, receipt=receipt,
            clean_reply=clean_reply, reason=reason)

    @staticmethod
    def _span_matches_requirement(span: EvidenceSpan, req) -> bool:
        return _gather_mod.span_matches_requirement(span, req)

    def _span_utility(self, span: EvidenceSpan, parent_reqs, child_reqs,
                      pinned: set[tuple]) -> float:
        return _gather_mod.span_utility(self, span, parent_reqs, child_reqs, pinned)

    def select_subagent_evidence(self, child, limit: int = 2) -> list[EvidenceSpan]:
        return _gather_mod.select_subagent_evidence(self, child, limit=limit)

    def absorb_subagent_evidence(self, child, limit: int = 2) -> list[EvidenceSpan]:
        return _gather_mod.absorb_subagent_evidence(self, child, limit=limit)

    def _clip_subagent_spans(self, spans: list[EvidenceSpan]) -> list[tuple[EvidenceSpan, int]]:
        return _gather_mod.clip_subagent_spans(self, spans)

    def _render_subagent_evidence(self, spans: list[EvidenceSpan]) -> str:
        return _gather_mod.render_subagent_evidence(self, spans)

    def append_subagent_evidence(self, digest: str, spans: list[EvidenceSpan]) -> str:
        return _gather_mod.append_subagent_evidence(self, digest, spans)

    def _rehydration_rounds_left(self) -> int:
        return _gather_mod.rehydration_rounds_left(self)

    def _fetch_exact_span(self, name: str, start: int, end: int) -> str:
        return _gather_mod.fetch_exact_span(self, name, start, end)

    def _chat_needs(self, chat, msgs: list[dict]) -> str:
        return _gather_mod.chat_needs(self, chat, msgs)

    def _auto_rehydrate(self, findings) -> str:
        return _gather_mod.auto_rehydrate(self, findings)

    def _ask_user(self, text: str, asked: int) -> str:
        return _gather_mod.ask_user(self, text, asked)

    def _path_scoped_targets(self, task: str) -> list[str]:
        return _gather_mod.path_scoped_targets(self, task)

    def _path_scoped_notes(self, task: str) -> str:
        return _gather_mod.path_scoped_notes(self, task)

    def _scoped_rules(self, rel: str) -> str:
        return _gather_mod.scoped_rules(self, rel)

    def _room(self) -> int:
        return _context_mod.context_room(self)

    def _fit(self, messages: list[dict], client=None) -> bool:
        return _context_mod.fit_messages(self, messages, client=client)

    def _after_fold(self, messages: list[dict], est, before: int, client=None) -> None:
        return _context_mod.after_fold(self, messages, est, before, client=client)

    def mark_activity(self, now=None) -> None:
        return _context_mod.mark_activity(self, now=now)

    def idle_compact_if_due(self, now=None) -> fold_mod.IdleCompactResult | None:
        return _context_mod.idle_compact_if_due(self, now=now)

    def _model_state(self, state_msg: str, client=None) -> str:
        return _context_mod.model_state(self, state_msg, client=client)

    def gather(self, task: str, verbose: bool = True, on_step=None,
               base: str | None = None, backup_dir=None,
               prefix_messages: list[dict] | None = None,
               is_repair: bool = False, images: list[dict] | None = None) -> str:
        return _gather_mod.run_gather(
            self, task, verbose=verbose, on_step=on_step, base=base,
            backup_dir=backup_dir, prefix_messages=prefix_messages,
            is_repair=is_repair, images=images)

    def _read_digest(self, spans: dict) -> str:
        return _gather_mod.read_digest(self, spans)

    @staticmethod
    def _file_token_match(r: str, w: str) -> bool:
        return _gather_mod.file_token_match(r, w)

    def _task_file_targets(self, task: str) -> set[str]:
        return _gather_mod.task_file_targets(self, task)

    def _compute_unread(self, task: str) -> list[str]:
        return _gather_mod.compute_unread(self, task)

    def _post_gather_prefetch(self, task, messages, gathered, spans, nudge, verbose) -> bool:
        return _gather_mod.post_gather_prefetch(
            self, task, messages, gathered, spans, nudge, verbose)

    def _prefetch_step0(self, task: str, messages: list, gathered: list,
                        spans: dict, budget: int, nudge, verbose: bool,
                        client=None) -> int:
        return _gather_mod.prefetch_step0(
            self, task, messages, gathered, spans, budget, nudge, verbose,
            client=client)

    def answer(self, task: str, gathered: str, stream: bool = True,
               system: str | None = None, max_tokens: int | None = None,
               include_edit_format: bool = True,
               images: list[dict] | None = None) -> str:
        # R03: steering queued during the final gather step or during an edit
        # commit must reach the next model call, not be silently consumed by a
        # non-model boundary. Append delivered notes to the task text so both
        # rebuild and continue answer prompts carry them.
        notes = self._take_steering(phase="answer")
        if notes:
            block = "\n\n".join(
                f"[The USER says, mid-task: {note}  -- follow this over your "
                "earlier plan.]" for note in notes)
            task = f"{task or ''}\n\n{block}"
        rec = action_log_mod.recorder_for(self.cfg)
        pending = None
        if rec is not None:
            rec.mark_task_start()
            pending = action_log_mod.begin(
                self.cfg, phase="answer", action="reply",
                meta={"streamed": bool(stream)})
        try:
            reply = _answer_mod.run_answer(
                self, task, gathered, stream=stream, system=system,
                max_tokens=max_tokens, include_edit_format=include_edit_format,
                images=images)
        except BaseException:
            if pending is not None:
                pending.finish(
                    ok=False, end_epoch=time.time(), end_mono=time.monotonic(),
                    meta={"streamed": bool(stream)})
            raise
        if rec is not None and pending is not None:
            end_e, end_m = time.time(), time.monotonic()
            rec.note_reply(reply)
            scope = action_log_mod._scope_for(self.cfg, rec)
            kind = scope.get("task_kind") or ""
            source = scope.get("source") or ""
            if kind == "question" or source == "explain":
                citation = bool(str(reply or "").strip())
            else:
                citation = action_log_mod.reply_has_citation(reply)
            trunc = bool(getattr(self.client, "stream_truncated", False))
            retries = 0
            for _attr in ("last_attempts", "last_attempt_count",
                          "attempt_count"):
                _val = getattr(self.client, _attr, None)
                if isinstance(_val, int) and not isinstance(_val, bool) \
                        and _val > 1:
                    retries = max(retries, _val - 1)
            pending.finish(
                ok=True, citation=citation,
                end_epoch=end_e, end_mono=end_m,
                meta={"streamed": bool(stream), "truncated": trunc,
                      "retries": retries})
        return reply

    def _structured_mode(self) -> bool:
        return _answer_mod.structured_mode(self)

    def _answer_structured(self, task: str, gathered: str, max_tokens: int | None) -> str:
        return _answer_mod.answer_structured(self, task, gathered, max_tokens)

    def _emit_creative_mode(self) -> None:
        return _answer_mod.emit_creative_mode(self)

    def _answer(self, task: str, gathered: str, stream: bool,
                system: str | None, max_tokens: int | None,
                include_edit_format: bool, images: list[dict] | None = None) -> str:
        return _answer_mod.answer_inner(
            self, task, gathered, stream, system, max_tokens,
            include_edit_format, images=images)

    def incremental_eligible(self, task: str) -> bool:
        return _answer_mod.incremental_eligible(self, task)

    def _intent_source(self, gathered: str) -> str:
        return _answer_mod.intent_source(self, gathered)

    def plan_edit_intents(self, task: str, gathered: str, verbose: bool = False) -> list[dict]:
        return _answer_mod.plan_edit_intents(self, task, gathered, verbose=verbose)

    def _resolve_edit_intent(self, intent: dict):
        return _answer_mod.resolve_edit_intent(self, intent)

    def _disk_line_count(self, rel: str) -> int:
        return _answer_mod.disk_line_count(self, rel)

    def _shell_satisfied(self, rel: str, reply: str) -> bool:
        return _answer_mod.shell_satisfied(self, rel, reply)

    def _top_level_names(self, rel: str) -> list[str]:
        return _answer_mod.top_level_names(self, rel)

    def _check_incremental_hunk(self, task: str, gathered: str, rel: str,
                                symbol: str, reply: str):
        return _answer_mod.check_incremental_hunk(
            self, task, gathered, rel, symbol, reply)

    @staticmethod
    def _incremental_receipt(rel: str, symbol: str, ok: bool,
                             reason: str = "", repairs: int = 0) -> str:
        return _answer_mod.incremental_receipt(
            rel, symbol, ok, reason=reason, repairs=repairs)

    def _coverage_intents(self, reqs) -> list[dict]:
        return _answer_mod.coverage_intents(self, reqs)

    def _stale_preimage_files(self, files) -> list[str]:
        """Return target files whose disk hash changed since they were read."""
        meta_map = getattr(self, "_read_span_meta", None)
        if not isinstance(meta_map, dict) or not meta_map:
            return []
        stale: list[str] = []
        seen: set[str] = set()
        for f in files or ():
            rel = fileio.normalise_rel(str(f or ""))
            key = _norm_key(rel)
            if not key or key in seen:
                continue
            seen.add(key)
            meta = meta_map.get(key)
            if not isinstance(meta, dict):
                continue
            recorded = str(meta.get("hash") or "")
            if recorded and self._file_content_hash(rel) != recorded:
                stale.append(rel)
        return stale

    def apply_edit_intents(self, task: str, gathered: str, intents: list[dict],
                           backup_dir=None, verbose: bool = False,
                           _followup: bool = False,
                           _primary_results: list | None = None):
        if not self._attempt_is_current():
            return ([_EditResult(False, "", "blocked by stale or cancelled attempt fence")],
                    "", [])
        depth = int(getattr(self.cfg, "_action_apply_depth", 0) or 0)
        if depth == 0:
            start_e, start_m = time.time(), time.monotonic()
        try:
            self.cfg._action_apply_depth = depth + 1
        except Exception:
            pass
        try:
            intent_files = [str(i.get("file") or "") for i in (intents or ()) if isinstance(i, dict)]
            stale = self._stale_preimage_files(intent_files)
            if stale:
                self.invalidate_files(*stale, reason="stale_preimage")
                return ([_EditResult(False, f, f"stale preimage: {f} changed on disk since it was read; re-read before editing")
                         for f in stale], "", [])
            results, reply, findings = _answer_mod.apply_edit_intents(
                self, task, gathered, intents, backup_dir=backup_dir,
                verbose=verbose, _followup=_followup,
                _primary_results=_primary_results)
            for r in results or ():
                if getattr(r, "ok", False) and getattr(r, "file", ""):
                    self.invalidate_files(r.file, reason="edit_applied")
            if depth == 0:
                _record_edit_results(self, results, start_e, start_m,
                                     dry_run=False)
            return results, reply, findings
        finally:
            try:
                self.cfg._action_apply_depth = depth
            except Exception:
                pass

    def _coverage_pass(self, task: str, gathered: str, results: list,
                       reply: str, findings: list, backup_dir=None,
                       verbose: bool = False):
        return _answer_mod.coverage_pass(
            self, task, gathered, results, reply, findings,
            backup_dir=backup_dir, verbose=verbose)

    def incremental_edit(self, task: str, gathered: str, backup_dir=None,
                         verbose: bool = False):
        return _answer_mod.incremental_edit(
            self, task, gathered, backup_dir=backup_dir, verbose=verbose)

    def preflight(self, task: str, reply: str, gathered: str = "", verbose: bool = True):
        return _answer_mod.preflight(self, task, reply, gathered=gathered, verbose=verbose)

    def _repair_from_findings(self, task: str, reply: str, errors, results,
                              findings=None, *, test_lock=True) -> str:
        return _repair_mod.repair_from_findings(
            self, task, reply, errors, results, findings=findings,
            test_lock=test_lock)

    def _arm_repair_test_lock(self, task: str, exempt=()) -> None:
        return _repair_mod.arm_repair_test_lock(self, task, exempt=exempt)

    def _filter_repair_test_edits(self, edits: list, task: str):
        return _repair_mod.filter_repair_test_edits(self, edits, task)

    def _model_verify(self, task: str, reply: str, gathered: str):
        return _answer_mod.model_verify(self, task, reply, gathered)

    def _role_client(self, role: str):
        """The client a role resolves to (falls back to the worker)."""
        from .. import roles as roles_mod
        try:
            return roles_mod.client_for(self.cfg, role, self.client)
        except Exception:
            return self.client

    def best_of(self, task: str, first_reply: str, gathered: str = "", verbose: bool = True) -> str:
        return _answer_mod.best_of(self, task, first_reply, gathered=gathered, verbose=verbose)

    def _shadow_score(self, cand: str, task: str, gathered: str) -> float | None:
        return _answer_mod.shadow_score(self, cand, task, gathered)

    def _shadow_tests(self, ws) -> bool | None:
        return _answer_mod.shadow_tests(self, ws)

    def _answer_sys(self, task: str = "") -> str:
        return _answer_mod.answer_sys(self, task=task)

    def _large_target_files(self, task: str) -> list[str]:
        return _answer_mod.large_target_files(self, task)

    def _answer_brief(self, system: str | None, include_edit_format: bool, task: str = "") -> str:
        return _answer_mod.answer_brief(self, system, include_edit_format, task=task)

    def _answer_mode(self) -> str:
        return _answer_mod.answer_mode(self)

    def _can_continue(self, task: str, brief: str, max_tokens: int | None) -> bool:
        return _answer_mod.can_continue(self, task, brief, max_tokens)

    def _answer_continue(self, task: str, brief: str, stream: bool, max_tokens: int | None) -> str | None:
        return _answer_mod.answer_continue(self, task, brief, stream, max_tokens)

    def _answer_rebuild(self, task: str, gathered: str, stream: bool, brief: str,
                        max_tokens: int | None, images: list[dict] | None = None) -> str:
        return _answer_mod.answer_rebuild(
            self, task, gathered, stream, brief, max_tokens, images=images)

    def _apply_structured(self, reply: str, dry_run: bool, task: str = "",
                          gathered: str = "", backup_dir=None) -> tuple[list, str]:
        if not dry_run and not self._attempt_is_current():
            return ([_EditResult(False, "", "blocked by stale or cancelled attempt fence")],
                    reply)
        self.validate_read_spans()
        results, out_reply = _answer_mod.apply_structured(
            self, reply, dry_run, task=task, gathered=gathered, backup_dir=backup_dir)
        if not dry_run:
            for r in results or ():
                if getattr(r, "ok", False) and getattr(r, "file", ""):
                    self.invalidate_files(r.file, reason="edit_applied")
        return results, out_reply

    def apply(self, reply: str, dry_run: bool, repair_rounds: int | None = None,
              task: str = "", gathered: str = "", backup_dir=None) -> tuple[list, str]:
        if not dry_run and not self._attempt_is_current():
            return ([_EditResult(False, "", "blocked by stale or cancelled attempt fence")],
                    reply)
        depth = int(getattr(self.cfg, "_action_apply_depth", 0) or 0)
        if depth == 0:
            start_e, start_m = time.time(), time.monotonic()
        try:
            self.cfg._action_apply_depth = depth + 1
        except Exception:
            pass
        try:
            results, out = _answer_mod.run_apply(
                self, reply, dry_run, repair_rounds=repair_rounds, task=task,
                gathered=gathered, backup_dir=backup_dir)
            if depth == 0:
                _record_edit_results(self, results, start_e, start_m,
                                     dry_run=dry_run)
            return results, out
        finally:
            try:
                self.cfg._action_apply_depth = depth
            except Exception:
                pass

    @staticmethod
    def _trim_dangling_block(reply: str) -> str:
        return _answer_mod.trim_dangling_block(reply)

    @staticmethod
    def _failed_block_texts(reply: str, failures) -> str:
        return _answer_mod.failed_block_texts(reply, failures)

    def _baseline_findings(self, baseline: dict, edits) -> None:
        return _answer_mod.baseline_findings(self, baseline, edits)

    def _diagnostics_source(self, found: dict) -> str:
        return _repair_mod.diagnostics_source(self, found)

    def _repair_source(self, failures, prev_blocks: str = "") -> str:
        return _repair_mod.repair_source(self, failures, prev_blocks=prev_blocks)

    def _apply_counted(self, reply: str, dry_run: bool, backup_dir=None,
                       allow_whole_file: bool = False) -> list:
        return _answer_mod.apply_counted(self, reply, dry_run, backup_dir=backup_dir,
                                         allow_whole_file=allow_whole_file)

    def _apply_once(self, reply: str, dry_run: bool, backup_dir=None,
                    allow_whole_file: bool = False) -> list:
        if not dry_run:
            if not self._attempt_is_current():
                return [_EditResult(False, "", "blocked by stale or cancelled attempt fence")]
            try:
                parsed = _parse_edits(reply)
            except Exception:
                parsed = []
            stale = self._stale_preimage_files([e.file for e in parsed if getattr(e, "file", "")])
            if stale:
                self.invalidate_files(*stale, reason="stale_preimage")
                stale_keys = {_norm_key(s) for s in stale}
                return [
                    _EditResult(False, e.file, f"stale preimage: {e.file} changed on disk since it was read; re-read before editing")
                    for e in parsed
                    if _norm_key(getattr(e, "file", "")) in stale_keys
                ] or [_EditResult(False, stale[0], f"stale preimage: {stale[0]} changed on disk since it was read")]
        results = _answer_mod.apply_once(self, reply, dry_run, backup_dir=backup_dir,
                                         allow_whole_file=allow_whole_file)
        if not dry_run:
            written = getattr(self, "_task_written_keys", None)
            if not isinstance(written, set):
                written = set()
                self._task_written_keys = written
            for r in results or ():
                if getattr(r, "ok", False) and getattr(r, "file", ""):
                    written.add(fileio.path_key(r.file))
                    self.invalidate_files(r.file, reason="edit_applied")
        return results

    def _write_allowlist(self):
        return _answer_mod.write_allowlist(self)

    def _resolve_symbol_anchors(self, edits: list) -> tuple[list, list]:
        return _answer_mod.resolve_symbol_anchors(self, edits)
