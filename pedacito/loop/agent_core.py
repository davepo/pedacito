"""Agent class delegating to context, gather, answer, and repair helpers."""

from __future__ import annotations

import contextlib
import sys
import time

from .. import config as config_mod
from .. import events as events_mod
from .. import fold as fold_mod
from .. import hooks as hooks_mod
from .. import prompt_inspect as prompt_inspect_mod
from .. import prompts as prompts_mod
from .. import tools as tools_mod
from ..llm import _always_thinks, _is_local_server
from ..tools import schema_for
from . import answer as _answer_mod
from . import context as _context_mod
from . import gather as _gather_mod
from . import repair as _repair_mod
from .types import EvidenceSpan, EvidenceStore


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
            why = f"{secs:.0f}s wall clock >= max_task_seconds={cap_t:.0f}"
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
        Ctrl-C). Checked between gather steps so no new model call starts."""
        for source in (getattr(self.cfg, "_cancel_event", None),
                       getattr(self.client, "cancel_event", None)):
            if source is None:
                continue
            checker = getattr(source, "is_set", None)
            try:
                if callable(checker) and checker():
                    return True
                if callable(source) and source():
                    return True
            except Exception:
                continue
        return False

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
            reason = (f"{n} consecutive no-progress leases on one task; "
                      "the profile keeps stalling on the same evidence")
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
        return _answer_mod.run_answer(
            self, task, gathered, stream=stream, system=system,
            max_tokens=max_tokens, include_edit_format=include_edit_format,
            images=images)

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

    def apply_edit_intents(self, task: str, gathered: str, intents: list[dict],
                           backup_dir=None, verbose: bool = False,
                           _followup: bool = False):
        return _answer_mod.apply_edit_intents(
            self, task, gathered, intents, backup_dir=backup_dir,
            verbose=verbose, _followup=_followup)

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
        return _answer_mod.apply_structured(
            self, reply, dry_run, task=task, gathered=gathered, backup_dir=backup_dir)

    def apply(self, reply: str, dry_run: bool, repair_rounds: int | None = None,
              task: str = "", gathered: str = "", backup_dir=None) -> tuple[list, str]:
        return _answer_mod.run_apply(
            self, reply, dry_run, repair_rounds=repair_rounds, task=task,
            gathered=gathered, backup_dir=backup_dir)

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
        return _answer_mod.apply_once(self, reply, dry_run, backup_dir=backup_dir,
                                      allow_whole_file=allow_whole_file)

    def _write_allowlist(self):
        return _answer_mod.write_allowlist(self)

    def _resolve_symbol_anchors(self, edits: list) -> tuple[list, list]:
        return _answer_mod.resolve_symbol_anchors(self, edits)
