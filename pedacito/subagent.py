"""The `task` action: a read-only helper agent with a fresh context window.

    tool_task(index, cfg, client, "who ends up calling retry() from the CLI?")

A long investigation (trace a call chain across six files, triage a test log)
fills a small model's window with material the parent does not need. The
parent hands the question to a CHILD agent instead: a new conversation, a
narrow brief, a step cap, READ-ONLY tools, and only a short digest comes back.
The child shares the index (and the client, so usage is counted once) but not
the transcript, and runs on its own copy of the config, so the parent's
per-task state (write allowlist, read ledger) cannot be disturbed.

Depth is capped (1 for local models, 2 for hosted ones); the deepest child
cannot spawn another. Writes, shell, browser and MCP are always off in a child.
"""

from __future__ import annotations

import copy
import fnmatch
import re
import threading
import time
import uuid
from collections.abc import Mapping
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from . import session_ctx


DIGEST_MAX_CHARS = 1500

SUBAGENT_BASE_NOTE = (
    "You are a HELPER agent. Another agent asked you ONE bounded research "
    "question. You cannot edit anything. Find the answer with as few lookups "
    "as you can, then say `done`.")

DIGEST_SYSTEM = """\
You are a helper agent reporting back to another agent. Answer the question
from the SOURCE YOU REQUESTED only, in at most 12 short lines. Cite every claim
as file:line. If you could not verify something, say 'unverified:' and what.
No code blocks longer than 3 lines, no edit blocks, no preamble."""


_DELEGATION_PLACEHOLDER_RES = (
    re.compile(r"^delegated\s+(?:explore|general|verifier)\s+stage\s+for\s+\S.*$",
               re.IGNORECASE),
    re.compile(r"^independent\s+review\s+by\s+\S.*$", re.IGNORECASE),
    re.compile(r"^(?:explore|general|verifier)\s+task\s+on\s+\S.*$",
               re.IGNORECASE),
)
_DELEGATION_TARGET_FILE_RX = re.compile(
    r"(?<![\w])(?:[\w.-]+/)*[\w.-]+\.[A-Za-z][A-Za-z0-9]{0,7}(?![\w])")


def is_placeholder_delegation_brief(brief: str, role: str = "") -> bool:
    """True for the generic roster labels produced by prompt parsing.

    The approved ``DelegationRunPlan`` parser stores labels like
    ``Delegated general stage for <profile>`` / ``Independent review by
    <profile>``.  Those are roster metadata, NOT a worker brief: executing
    them made the child ask the user for clarification and never edit
    (R4-NEW-09).  Explicit author-written briefs are left byte-identical.
    """
    text = " ".join(str(brief or "").split())
    if not text:
        return True
    return any(rx.match(text) for rx in _DELEGATION_PLACEHOLDER_RES)


def _delegation_target_files(prompt: str, extra=()) -> list[str]:
    out: list[str] = []

    def add(item: Any) -> None:
        text = str(item or "").strip().strip("`\"'()[]{}.,;:")
        if not text or text.lower() in ("e.g", "i.e", "etc"):
            return
        if text not in out:
            out.append(text)

    for item in extra or ():
        add(item)
    for token in _DELEGATION_TARGET_FILE_RX.findall(str(prompt or "")):
        add(token)
    return out


def materialize_worker_brief(cfg: Any, role: str, brief: str = "", *,
                             evidence_scope=(), targets=(),
                             profile: str = "") -> str:
    """Turn a placeholder roster label into a real, bounded worker brief.

    The brief carries the actual user task prompt, concrete target files from
    the prompt/scopes, and the worker's scoped context.  Explicit (non-
    placeholder) briefs are returned unchanged so existing API callers and
    tests keep exact wording.
    """
    original = str(brief or "").strip()
    if original and not is_placeholder_delegation_brief(original, role):
        return original
    plan = getattr(cfg, "_delegation_plan", None) if cfg is not None else None
    prompt = str(
        getattr(plan, "prompt", "")
        or getattr(cfg, "_task_text", "")
        or ""
    ).strip()
    if not prompt:
        return original
    scope = tuple(str(s).strip() for s in (evidence_scope or ())
                  if str(s).strip())
    extra: list[Any] = list(targets or ())
    try:
        extra.extend(getattr(cfg, "_task_allowlist", None) or ())
    except Exception:
        pass
    for worker in list(getattr(plan, "workers", ()) or ()):
        try:
            extra.extend(getattr(worker, "evidence_scope", ()) or ())
        except Exception:
            pass
    target_files = _delegation_target_files(prompt, extra)
    role_norm = str(role or "explore").strip().lower()
    if role_norm == "general":
        header = ("Coding delegation from the parent agent. Implement the "
                  "user's task in your isolated worktree and make the "
                  "required edits.")
    elif role_norm == "verifier":
        header = ("Independent verification from the parent agent. Review the "
                  "work for the user's task; this role is read-only (do not "
                  "edit files).")
    else:
        header = ("Read-only research delegation from the parent agent. "
                  "Investigate the user's task and report concrete findings; "
                  "do not edit files.")
    sections = [header, "", "USER TASK:", prompt]
    if target_files:
        sections += ["", "Target files: " + ", ".join(target_files[:40])]
    if scope:
        sections += [
            "",
            "Scoped context (evidence_scope; stay within these paths): "
            + ", ".join(scope),
        ]
    if role_norm == "general":
        sections += [
            "",
            "Preserve the user's pre-existing edits; your diff is integrated "
            "back by subagent_patchback.",
        ]
    text = "\n".join(sections)
    if len(text) > 4000:
        text = text[:3980].rstrip() + "\n...[brief clipped]"
    return text


def materialize_delegation_step(cfg: Any, step: Any, *,
                                targets=()) -> Any:
    """Rewrite placeholder worker briefs in a `task` step/tool-args dict."""
    if not isinstance(step, dict):
        return step
    out = dict(step)

    def _fix_item(item: Any) -> Any:
        if not isinstance(item, dict):
            return item
        fixed = dict(item)
        role = str(fixed.get("role") or "explore")
        has_content = "content" in fixed
        current = fixed.get("content") if has_content else fixed.get("brief")
        new_brief = materialize_worker_brief(
            cfg, role, str(current or ""),
            evidence_scope=fixed.get("evidence_scope") or (),
            targets=targets,
            profile=str(fixed.get("profile") or ""),
        )
        if has_content or "brief" not in fixed:
            fixed["content"] = new_brief
        else:
            fixed["brief"] = new_brief
        return fixed

    tasks = out.get("tasks")
    if isinstance(tasks, list):
        out["tasks"] = [_fix_item(item) for item in tasks]
    elif any(k in out for k in ("content", "brief", "question")):
        out = _fix_item(out)
    return out


def max_depth(cfg) -> int:
    from .config import is_hosted
    return 2 if is_hosted(cfg) else 1


def _tier(cfg) -> str:
    """Effective tier for the single-slot guard: an applied profile tier wins,
    otherwise the same model/base-url guess config.py uses for profiles."""
    tier = str(getattr(cfg, "active_tier", "")
               or getattr(cfg, "tier", "") or "").strip().lower()
    if tier:
        return tier
    try:
        from .config import _guess_tier
        return str(_guess_tier(
            str(getattr(cfg, "active_profile", "") or ""),
            {"model": getattr(cfg, "model", ""),
             "base_url": getattr(cfg, "base_url", "")}) or "").lower()
    except Exception:
        return ""


def _shared_prefix_eligible(cfg) -> bool:
    """True when a child may fork the parent's prefix on a single-slot local
    server: no separate scout, a local endpoint, and a tiny/small profile."""
    if str(getattr(cfg, "scout_profile", "") or "").strip():
        return False
    try:
        from .llm import _is_local_server
        if not _is_local_server(cfg):
            return False
    except Exception:
        return False
    tier = _tier(cfg)
    if tier:
        return tier in ("tiny", "small")
    try:
        from .prompts import pack_for
        return pack_for(cfg) in ("tiny", "small")
    except Exception:
        return False


def child_config(cfg):
    """A read-only copy of `cfg` for a child agent."""
    child = copy.copy(cfg)
    # WP-9630: the child shares the root's private action recorder (same
    # thread-safe ledger) and is tagged with its own role/child/parent scope.
    try:
        rec = getattr(cfg, "_action_recorder", None)
        if rec is not None:
            child._action_recorder = rec
        child._action_source = "subagent"
        child._action_source_override = ""
        child._action_role = str(getattr(cfg, "_subagent_role", "") or "explore")
        child._action_child_id = f"child_{uuid.uuid4().hex[:8]}"
        child._action_parent_action_id = getattr(
            cfg, "_action_parent_action_id", None)
    except Exception:
        pass
    # ARCH-23: `copy.copy(cfg)` aliases the parent's mutable runtime blackboard
    # (`cfg._*` dict/list/set attrs). Give the child a fresh, isolated
    # `TaskRunContext` so it never mutates the parent's in-flight state.
    try:
        from .loop.types import detach_task_context
        child._task_context = detach_task_context(cfg)
    except Exception:
        pass
    depth = int(getattr(cfg, "_depth", 0) or 0) + 1
    child._depth = depth
    # WP-9306 §3: a descendant inherits the root economy execution state
    # through the usage lineage -- the same root allowances, never a fresh
    # budget (opt-in; inert without cfg._economy_execution_state).
    try:
        from .tools.navigation import inherit_economy_state
        inherit_economy_state(cfg, child)
    except Exception:
        pass
    for flag in ("allow_write", "allow_shell", "allow_browser",
                 "allow_screenshots", "allow_mcp", "enable_mcp",
                 "allow_fetch", "enable_web",
                 "semantic_search", "verify_tests", "auto_allowlist"):
        setattr(child, flag, False)
    child.allow_subagents = depth < max_depth(cfg)
    child.fork_subagents = False          # a child never auto-spawns helpers
    child.max_steps = max(1, int(getattr(cfg, "subagent_max_steps", 8) or 8))
    child.answer_mode = "rebuild"
    child.git_context = False
    child._interactive = False        # a helper never interrupts the user
    child.__dict__.pop("_steer", None)
    child.log_events = getattr(cfg, "log_events", True)
    for scratch in ("_backup_dir", "_task_reads", "_task_allowlist",
                    "_task_mutations", "_task_append_receipts",
                    "_task_preexisting", "_agent"):
        child.__dict__.pop(scratch, None)
    # WP-4005: a subagent can only ever NARROW the parent's capabilities. The
    # parent's policy (cfg.policy or the bound session's) is intersected into a
    # read-only child policy; the `task` action is always the "explore" role.
    try:
        from . import session_ctx
        from . import policy as policy_mod
        parent_policy = getattr(cfg, "policy", None)
        if parent_policy is None:
            sess = session_ctx.current_session()
            if sess is not None:
                parent_policy = getattr(sess, "policy", None)
        if parent_policy is not None and hasattr(parent_policy, "child_policy"):
            child.policy = parent_policy.child_policy(role="explore")
        elif parent_policy is not None:
            child.policy = parent_policy
        else:
            # MEDIUM 8: never skip read-only narrowing -- even with no parent
            # policy, attach a `plan` (read-only) engine so the `task` child
            # can never widen to a write.
            child.policy = policy_mod.PolicyEngine(
                cfg, root=getattr(cfg, "_root", None), _forced_mode="plan")
    except Exception:
        child.policy = getattr(cfg, "policy", None)
    return child


def _thinking_event_fields(cfg: Any) -> dict[str, str]:
    """Requested/effective thinking levels for event/result payloads.

    Never raises: a missing or unresolved config degrades to ``"default"``.
    """
    if cfg is None:
        return {"thinking_level": "default", "thinking_effective": "default"}
    try:
        from .llm import thinking_wire
        summary = thinking_wire.resolve_thinking_summary(cfg)
        level = str(summary.get("thinking_level") or "default")
        effective = str(summary.get("thinking_effective") or level)
        return {"thinking_level": level, "thinking_effective": effective}
    except Exception:
        return {"thinking_level": "default", "thinking_effective": "default"}


def tool_task(index, cfg, client, brief: str, parent=None,
              thinking_level: str = "") -> str:
    """Run a child agent on `brief` and return its digest.

    `parent`, when given, receives the child's best 1-2 content-addressed
    `EvidenceSpan`s (hashed exact source the helper really read) in its own
    evidence store and read ledger, plus matching requirement-state advances.
    The digest observation is extended with the bounded numbered spans so the
    parent can edit them without paying for a second `read`.
    """
    if not getattr(cfg, "allow_subagents", False) \
            and not getattr(cfg, "fork_subagents", True):
        return ("ERROR: `task` is disabled (config fork_subagents = false). "
                "Research the question yourself with `read`/`grep`/`callers`.")
    brief = (brief or "").strip()
    if not brief:
        return "ERROR: task needs a question in `content`."
    if client is None:
        return "ERROR: task needs a model client."
    if int(getattr(cfg, "_depth", 0) or 0) >= max_depth(cfg):
        return "ERROR: sub-agent depth limit reached; do this yourself."
    # WP-9306 §3: child + concurrent fan-out admission against the root
    # economy budget, enforced BEFORE the child is spawned (opt-in: inert
    # without cfg._economy_execution_state; a refusal never consumes budget).
    # WP-9306 Repair 1 (F08): the fan-out slot is acquired FIRST and the
    # child slot second, so a refused spawn (fan-out limit reached) never
    # consumes children_spawned; if the child admission is then refused,
    # the fan-out slot acquired here is released immediately.
    from .tools import navigation as _nav_mod
    _eco_fan, _fan_ok = _nav_mod.economy_fan_out_gate(cfg)
    if not _fan_ok:
        return ("ERROR: economy execution bound reached: the concurrent "
                "fan-out limit for this root task is exhausted. Do the work "
                "yourself with the existing tools.")
    _eco_child, _child_ok = _nav_mod.economy_child_gate(cfg)
    if not _child_ok:
        if _eco_fan is not None:
            try:
                _eco_fan.release_fan_out()
            except Exception:
                pass
        return ("ERROR: economy execution bound reached: the child budget "
                "for this root task is exhausted. Do the work yourself with "
                "the existing tools.")
    _fan_state = _eco_fan
    from .agent import Agent
    from .explain import EXPLAIN_GATHER_BASE

    # Scout routing: when a separate fast profile is configured and reachable,
    # the child's gather (and its small digest) runs there, so the architect's
    # KV cache is not evicted by helper lookups.
    gather_client = client
    scout_active = False
    if str(getattr(cfg, "scout_profile", "") or "").strip():
        try:
            from . import roles
            resolved = roles.scout_client(cfg, client)
            if resolved is not None and resolved is not client:
                gather_client = resolved
                scout_active = True
        except Exception:
            gather_client = client

    try:
        child_cfg = child_config(cfg)
        explicit_thinking = str(thinking_level or "").strip()
        if explicit_thinking:
            try:
                from . import thinking as _thinking_mod
                _norm_level = _thinking_mod.normalize_level(explicit_thinking)
            except Exception:
                _norm_level = ""
            if _norm_level in ("off", "on", "low", "medium", "high", "xhigh"):
                try:
                    from .llm import thinking_wire as _tw
                    _clamped = _tw.resolve_requested_thinking_level(
                        child_cfg, thinking_level=_norm_level)
                    if _clamped and _clamped != "default":
                        _norm_level = _clamped
                except Exception:
                    pass
                try:
                    from .config.profile_alias import (
                        apply_profile_effort_alias,
                    )
                    apply_profile_effort_alias(
                        child_cfg, _norm_level,
                        source=f"task thinking_level={explicit_thinking}")
                except Exception:
                    try:
                        child_cfg.thinking_level = _norm_level
                        child_cfg.reasoning_effort = _norm_level
                        child_cfg.disable_thinking = (_norm_level == "off")
                    except Exception:
                        pass
        # Single-slot shared-prefix forking: with no scout on a local tiny/small
        # profile, reuse the parent's System Prompt + First User Turn byte-for-byte
        # and append the helper brief, instead of wiping the server's cached KV.
        seed: list[dict] = []
        if parent is not None and not scout_active and _shared_prefix_eligible(cfg):
            parent_msgs = getattr(parent, "_messages", None) or []
            if (len(parent_msgs) >= 2
                    and parent_msgs[0].get("role") == "system"
                    and parent_msgs[1].get("role") == "user"):
                seed = [dict(m) for m in parent_msgs[:2]]

        child = Agent(index, gather_client, child_cfg)
        prev_site = getattr(gather_client, "site", "")
        try:
            gather_client.site = "subagent"
            gathered = child.gather(brief, verbose=False,
                                    base=EXPLAIN_GATHER_BASE
                                    + "\n\n" + SUBAGENT_BASE_NOTE,
                                    prefix_messages=seed or None)
            digest = child.answer(brief, gathered, system=DIGEST_SYSTEM,
                                  include_edit_format=False, stream=False,
                                  max_tokens=700)
        except Exception as e:                          # a child never kills the parent
            return f"ERROR: helper agent failed ({type(e).__name__}: {str(e)[:160]})."
        finally:
            gather_client.site = prev_site
            # Drop the child's ephemeral turns: only its digest + evidence cross
            # the boundary back to the parent.
            try:
                del child._messages[len(seed):]
            except (AttributeError, TypeError):
                pass
        digest = (digest or "").strip()
        spans = []
        if parent is not None and hasattr(parent, "absorb_subagent_evidence"):
            try:
                with _PARENT_EVIDENCE_LOCK:
                    spans = parent.absorb_subagent_evidence(child)
            except Exception:
                spans = []
        if not digest:
            steps = "; ".join(getattr(child, "steps_log", [])[:6]) or "no steps"
            return f"HELPER RESULT: the helper produced no answer ({steps})."
        if len(digest) > DIGEST_MAX_CHARS:
            digest = digest[:DIGEST_MAX_CHARS].rsplit("\n", 1)[0] + "\n[digest clipped]"
        if spans and hasattr(parent, "append_subagent_evidence"):
            try:
                with _PARENT_EVIDENCE_LOCK:
                    digest = parent.append_subagent_evidence(digest, spans)
            except Exception:
                pass
        thinking_fields = _thinking_event_fields(child_cfg)
        return ("HELPER RESULT (a read-only helper's digest; verify what you "
                "will rely on; "
                f"thinking_level={thinking_fields['thinking_level']}; "
                f"thinking_effective={thinking_fields['thinking_effective']}"
                "):\n" + digest)
    finally:
        if _fan_state is not None:
            _fan_state.release_fan_out()


# --------------------------------------------------------------------------- #
# Bounded parallel subagents (WP-4006)
# --------------------------------------------------------------------------- #
SUBAGENT_ROLES = ("explore", "general", "verifier")


@dataclass(frozen=True)
class SubagentSpec:
    """One bounded worker in a parallel fan-out."""

    role: str                       # "explore" | "general" | "verifier"
    brief: str
    evidence_scope: tuple[str, ...] = ()   # disjoint path/glob partition
    profile: str = ""               # verifier: prefer a distinct model family
    thinking_level: str = ""        # optional per-worker thinking override
    depends_on: tuple[str, ...] = ()       # child_ids this worker must wait for
    child_id: str = ""              # explicit stable id (defaults to 1-based index)
    # Per-worker execution bounds (0 = inherit scheduler/cfg; 0 everywhere = off)
    max_steps: int = 0
    max_tokens: int = 0
    max_seconds: float = 0.0
    timeout_s: float = 0.0
    # True when evidence_scope was auto-inferred from the goal text (not an
    # explicit disjoint parallel partition); general worktree workers then
    # keep the scope for reporting but do not hard-block other in-workspace
    # repo files.
    evidence_scope_inferred: bool = False


@dataclass(frozen=True)
class SubagentOutcome:
    """What one worker proved, and where it ran."""

    role: str
    session_id: str
    ok: bool
    digest: str
    spans: list[Any]
    worktree_branch: str = ""
    verifier_family: str = ""
    cross_family: bool = False
    error: str = ""
    child_id: str = ""
    thinking_level: str = ""
    thinking_effective: str = ""
    attempt_id: int = 0
    cost_usd: float = 0.0
    files_touched: tuple[str, ...] = ()
    status: str = "done"            # "done" | "review" | "failed" | "cancelled"
    patch_result: Any = None        # subagent_patchback.PatchBackResult for general
    verified: bool = False
    started_at: float = 0.0
    finished_at: float = 0.0
    load_latency_s: float = 0.0
    tokens_used: int = 0
    steps_used: int = 0
    # WP03: worker self-report and parent verification evidence stay distinct.
    worker_report: Any = None       # bounded snapshot of what the worker claimed
    verification: Any = None        # independent parent VerificationReceipt
    parent_verified: bool = False
    timeout_kind: str = ""
    resume_available: bool = False
    resume_hint: str = ""
    resume: dict = field(default_factory=dict)
    conflict_preview: dict = field(default_factory=dict)

    @property
    def self_report(self) -> Any:
        return self.worker_report

    @property
    def verification_evidence(self) -> Any:
        return self.verification


def _is_verified_outcome(outcome: Any) -> bool:
    """True when an outcome is a verified completed step (for throughput)."""
    if outcome is None or not bool(getattr(outcome, "ok", False)):
        return False
    status = str(getattr(outcome, "status", "done") or "done").lower()
    if status in ("failed", "cancelled"):
        return False
    patch = getattr(outcome, "patch_result", None)
    if patch is not None:
        action = str(getattr(patch, "action", "") or "")
        if getattr(patch, "ok", False) or action in ("applied", "review"):
            return True
        return False
    return status in ("done", "review", "")


def _norm_scope_entry(value: str) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _scope_prefix(value: str) -> str:
    """The literal path prefix before the first glob metacharacter."""
    text = _norm_scope_entry(value)
    cut = len(text)
    for token in ("*", "?", "["):
        idx = text.find(token)
        if idx >= 0:
            cut = min(cut, idx)
    prefix = text[:cut]
    return prefix


def _scopes_overlap(left: str, right: str) -> bool:
    """True when two path/glob entries can name the same file."""
    a = _norm_scope_entry(left)
    b = _norm_scope_entry(right)
    if not a or not b:
        return True                      # an empty scope is unpartitioned
    if a == b:
        return True
    pa = _scope_prefix(a).rstrip("/")
    pb = _scope_prefix(b).rstrip("/")
    if not pa or not pb:
        return True                      # a bare "**"/"*" covers everything
    if pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/"):
        return True
    # Globs can still match the other literal path (e.g. src/*.py vs src/a.py).
    if any(ch in a for ch in "*?[") and fnmatch.fnmatch(b, a):
        return True
    if any(ch in b for ch in "*?[") and fnmatch.fnmatch(a, b):
        return True
    return False


def validate_disjoint_scopes(specs: list[SubagentSpec]) -> None:
    """Refuse an unpartitioned or overlapping explore/general fan-out.

    Two sibling workers may run in parallel only when each declares an
    evidence partition and no two partitions can name the same path or glob.
    Verifier specs are read-only cross-checks and are not part of the write
    partition.
    """
    relevant = [s for s in specs if s.role in ("explore", "general")]
    if len(relevant) <= 1:
        return
    empty = [s.role for s in relevant if not s.evidence_scope]
    if empty:
        raise ValueError(
            "parallel explore/general subagents need a disjoint evidence_scope "
            f"per worker; {len(empty)} worker(s) declared none")
    for i, left in enumerate(relevant):
        for right in relevant[i + 1:]:
            for a in left.evidence_scope:
                for b in right.evidence_scope:
                    if _scopes_overlap(a, b):
                        raise ValueError(
                            "overlapping subagent evidence scopes: "
                            f"{left.role} {a!r} and {right.role} {b!r}; "
                            "partition the work by disjoint paths or globs")


def model_family(model_name: str) -> str:
    """Bucket a model id into a coarse family (for cross-family verification)."""
    text = str(model_name or "").strip().lower()
    if not text:
        return ""
    # "provider/model" -> the model segment; "org:model" likewise.
    for sep in ("/",):
        if sep in text:
            text = text.rsplit(sep, 1)[-1]
    text = text.strip()
    checks = (
        (("claude",), "claude"),
        (("gemini", "gemma"), "gemini" if text.startswith("gemini") else "gemma"),
        (("deepseek",), "deepseek"),
        (("qwen",), "qwen"),
        (("llama",), "llama"),
        (("mistral", "mixtral", "codestral"), "mistral"),
        (("gpt-", "gpt", "o1", "o3", "o4"), "openai"),
    )
    for prefixes, family in checks:
        if any(text.startswith(prefix) for prefix in prefixes):
            return family
    return text.split("-", 1)[0].split("_", 1)[0] or ""


def _resolve_model(cfg: Any, ref: str) -> str:
    """Resolve a profile reference (or a raw model id) to a model name."""
    ref = str(ref or "").strip()
    if not ref:
        return ""
    profiles = getattr(cfg, "profiles", {}) or {}
    if isinstance(profiles, dict):
        entry = profiles.get(ref)
        if isinstance(entry, dict):
            return str(entry.get("model") or ref)
        if profiles:
            try:
                from . import delegation_plan as _dp_mod
                res, _issues = _dp_mod.resolve_profile_ref(cfg, ref)
                if res is not None and res.model_id:
                    return str(res.model_id)
            except Exception:
                pass
    return ref


def _canonical_spec_profile(cfg: Any, profile: str
                            ) -> tuple[str, str, str]:
    """Resolve a task profile ref/alias to ``(canonical_name, effort, model)``.

    Only consults ``delegation_plan.resolve_profile_ref`` when the config has
    a profile table; otherwise the legacy name pass-through (and test fakes
    monkeypatching ``roles.derive_config``) stays intact.
    """
    raw = str(profile or "").strip()
    if not raw or cfg is None:
        return raw, "", ""
    profiles = getattr(cfg, "profiles", None)
    if not isinstance(profiles, Mapping) or not profiles:
        return raw, "", ""
    try:
        from . import delegation_plan as _dp_mod
        # Resolve aliases/provider-model/thinking spellings purely against the
        # profile table; model_policy substitution is applied separately after
        # this step so an unknown explicit profile is never silently pinned.
        probe_cfg = cfg
        try:
            from . import model_policy as _mp
            if _mp.cfg_policy_mode(cfg):
                probe_cfg = copy.copy(cfg)
                probe_cfg.model_policy_mode = ""
        except Exception:
            probe_cfg = cfg
        res, _issues = _dp_mod.resolve_profile_ref(probe_cfg, raw)
        if res is not None and res.profile_name:
            return (res.profile_name, str(res.thinking_effort or ""),
                    str(res.model_id or ""))
    except Exception:
        pass
    return raw, "", ""


def _parent_policy(ctx: session_ctx.SessionContext) -> Any:
    policy = getattr(ctx, "policy", None)
    if policy is None:
        cfg = getattr(ctx, "cfg", None)
        policy = getattr(cfg, "policy", None)
    return policy


def _narrow_policy(ctx: session_ctx.SessionContext, role: str) -> Any:
    from . import policy as policy_mod
    parent = _parent_policy(ctx)
    if parent is not None and hasattr(parent, "child_policy"):
        return parent.child_policy(role=role)
    cfg = getattr(ctx, "cfg", None)
    root = getattr(ctx, "root", None)
    if role in ("explore", "verifier"):
        return policy_mod.PolicyEngine(cfg, root=root, _forced_mode="plan")
    return policy_mod.PolicyEngine(cfg, root=root)


# File-access capabilities whose `target` is a project-relative path and may be
# confined to a worker's evidence_scope. Pattern/query capabilities (grep,
# find, outline) target text, not a path, and are deliberately left alone.
_SCOPED_CAPABILITIES = frozenset({
    "read", "write", "edit", "delete", "rename", "move", "append",
})


class _ScopedPolicyEngine:
    """A policy engine that also refuses any path outside the worker's
    ``evidence_scope`` (ARCH-18): the disjoint partition is enforced at the
    policy layer, not only by post-hoc evidence-span filtering.

    It is a transparent proxy around the real (narrowed) engine: every
    attribute/call forwards to the base, and only ``evaluate`` first denies a
    scoped file-access capability whose target path falls outside the scope."""

    def __init__(self, base: Any, scope: tuple[str, ...],
                 root: Any = None):
        self._base = base
        self._scope = tuple(scope or ())
        self._root = root if root is not None else (
            getattr(base, "root", None)
            or getattr(getattr(base, "cfg", None), "_root", None))

    def _scope_denial(self, req: Any) -> Any:
        capability = str(getattr(req, "capability", "") or "")
        if capability not in _SCOPED_CAPABILITIES:
            return None
        target = str(getattr(req, "target", "") or "")
        if target and not _in_scope(target, self._scope, root=self._root):
            from . import policy as policy_mod
            return policy_mod.PolicyDecision(
                "deny", "evidence_scope",
                f"path {target!r} is outside this worker's evidence scope")
        return None

    def evaluate(self, req=None, *args, **kwargs):
        denied = self._scope_denial(req)
        if denied is not None:
            return denied
        return self._base.evaluate(req, *args, **kwargs)

    def __getattr__(self, name: str):
        return getattr(self._base, name)


def _event_sink(root: Path | None, cfg: Any) -> Any:
    try:
        from . import events as events_mod
        log = events_mod.get(root, cfg)
        if hasattr(log, "_emit_direct"):
            return log
        return getattr(log, "_log", None)
    except Exception:
        return None


def _child_context(
    parent_ctx: session_ctx.SessionContext,
    spec: SubagentSpec,
    *,
    root: Path | None = None,
    client_override: Any = None,
    base_cfg: Any = None,
) -> session_ctx.SessionContext:
    from . import events as events_mod
    from . import security

    parent_cfg_for_actions = getattr(parent_ctx, "cfg", None)
    cfg = session_ctx.clone_config(
        base_cfg if base_cfg is not None else parent_cfg_for_actions)
    try:
        rec = getattr(parent_cfg_for_actions, "_action_recorder", None)
        if rec is not None:
            cfg._action_recorder = rec
        cfg._action_source = "subagent"
        cfg._action_source_override = ""
        cfg._action_role = str(spec.role or "subagent")
        cfg._action_child_id = str(spec.child_id or "")
        _ctx_parent = None
        try:
            from .tools import execution as _exec_mod
            _ctx_parent = _exec_mod._action_parent_override()
        except Exception:
            _ctx_parent = None
        cfg._action_parent_action_id = (
            _ctx_parent if _ctx_parent is not None
            else getattr(parent_cfg_for_actions, "_action_parent_action_id", None))
    except Exception:
        pass
    # ARCH-18: a child is exactly one level deeper and may never spawn another
    # subagent (recursive allow_subagents / fork_subagents are disabled), so a
    # fan-out can never blow past the depth cap.
    try:
        cfg._depth = int(getattr(cfg, "_depth", 0) or 0) + 1
    except Exception:
        pass
    try:
        cfg.allow_subagents = False
    except Exception:
        pass
    try:
        cfg.fork_subagents = False
    except Exception:
        pass
    approval = str(getattr(cfg, "approval_policy", "ask") or "ask").lower()
    run_root = Path(root) if root is not None else getattr(parent_ctx, "root", None)
    # WP-9306 §3: the child shares the root economy allowances (same root
    # identity and counters); it can never acquire a fresh budget.
    try:
        from .tools.navigation import inherit_economy_state
        inherit_economy_state(getattr(parent_ctx, "cfg", None), cfg)
    except Exception:
        pass

    # ARCH-18: resolve the verifier's REAL model via `roles.client_for` /
    # `spec.profile` (a distinct family where configured) instead of reusing the
    # parent's client, so a cross-family second opinion actually runs on the
    # other model, not merely recording the family name post-hoc.
    client = getattr(parent_ctx, "client", None)
    if client_override is not None:
        # A model-grouped scheduler hands the already-loaded child client in
        # explicitly (so the child runs on the resident model, not the parent).
        client = client_override
    elif spec.role == "verifier":
        # WP-9618 Repair 1: policy denials and derive failures must block the
        # verifier child here -- never swallow them back to cfg/parent.
        from . import roles
        profile = str(getattr(spec, "profile", "") or "").strip()
        verifier_client = client
        if profile:
            canon, effort, _model = _canonical_spec_profile(cfg, profile)
            derived = roles.derive_config(cfg, canon)
            if derived is not None:
                if effort:
                    try:
                        from .config.profile_alias import (
                            apply_profile_effort_alias,
                        )
                        apply_profile_effort_alias(
                            derived, effort,
                            source=f"subagent profile alias '{profile}'")
                    except Exception:
                        try:
                            derived.thinking_level = effort
                            derived.reasoning_effort = effort
                            derived.disable_thinking = (effort == "off")
                        except Exception:
                            pass
                from .llm import LLMClient
                verifier_client = LLMClient(derived)
            else:
                from . import model_policy as mp
                if mp.cfg_policy_mode(cfg):
                    raise mp.ModelPolicyError(f"unknown subagent profile {profile!r}")
                verifier_client = roles.client_for(cfg, "verifier", client)
        else:
            verifier_client = roles.client_for(cfg, "verifier", client)
        if verifier_client is not None:
            client = verifier_client

    child = session_ctx.SessionContext(
        root=run_root,
        cfg=cfg,
        idx=getattr(parent_ctx, "idx", None),
        client=client,
        permission_broker=None,
        policy=None,
        parent_session_id=str(parent_ctx.session_id),
        mode="subagent",
    )
    try:
        parent_cfg = getattr(parent_ctx, "cfg", None)
        parent_ident = session_ctx.usage_lineage_identity(parent_cfg)
        parent_task = str(parent_ident.get("child_id")
                          or parent_ident.get("root_task_id")
                          or parent_ctx.session_id or "")
        session_ctx.apply_usage_lineage(
            cfg,
            root_task_id=str(parent_ident.get("root_task_id")
                             or getattr(cfg, "_root_task_id", "") or ""),
            parent_task_id=parent_task,
            child_id=str(spec.child_id or ""),
            session_id=str(child.session_id),
            campaign_id=str(parent_ident.get("campaign_id")
                            or getattr(cfg, "_campaign_id", "") or ""),
            actor=str(spec.role or "subagent"),
            role=str(spec.role or "subagent"),
            site="subagent",
        )
        try:
            cfg._child_task_id = str(spec.child_id or "")
            cfg._parent_task_id = parent_task
            cfg._session_id = str(child.session_id)
        except Exception:
            pass
        # WP-9621 B: trusted lineage identity propagates to the child, but a
        # subagent never inherits cutover policy-write rights.  The machine
        # surfaces read this fail-closed posture and present a delegated
        # authority, which the frozen core refuses.
        try:
            cfg._cutover_delegated = True
        except Exception:
            pass
    except Exception:
        pass
    sink = _event_sink(run_root, cfg)
    bus = events_mod.SessionEventBus(child.session_id, sink=sink)
    child.event_bus = bus
    child.permission_broker = security.SessionPermissionBroker(
        child.session_id,
        timeout_s=30.0,
        approval_policy=approval,
        cancel_event=child.cancel_event,
        event_bus=bus,
        interactive=False,             # a worker never blocks the parent on a human
    )
    narrowed = _narrow_policy(parent_ctx, spec.role)
    # ARCH-18: enforce `evidence_scope` inside the child's PolicyEngine (not
    # only by post-hoc span filtering), and attach it to the cloned cfg so
    # `policy.enforce` picks the narrowed engine up during gather/answer.
    # An auto-inferred scope on a general worktree worker is advisory only.
    enforced_scope = _effective_evidence_scope(spec, cfg)
    if enforced_scope:
        narrowed = _ScopedPolicyEngine(narrowed, enforced_scope,
                                       root=getattr(parent_ctx, "root", None))
    child.policy = narrowed
    try:
        cfg.policy = narrowed
    except Exception:
        pass
    # A child can only ever narrow the parent: force the read-only flags for
    # explore/verifier and keep the shared index/client (usage counted once).
    if spec.role in ("explore", "verifier"):
        for flag in ("allow_write", "allow_shell", "allow_browser",
                     "allow_screenshots", "allow_mcp", "enable_mcp",
                     "allow_fetch", "enable_web"):
            try:
                setattr(cfg, flag, False)
            except Exception:
                pass
        for attr in ("_subagent_inherited_workspace_write",
                     "_subagent_inherited_workspace_shell"):
            try:
                setattr(cfg, attr, False)
            except Exception:
                pass
    else:
        # A write-capable `general` worker inherits ONLY the parent's safe
        # in-workspace write and sandboxed workspace-shell grants (never
        # out-of-worktree/protected/destructive capabilities), intersected
        # with the narrowed policy.
        inherited_write = False
        inherited_shell = False
        try:
            from . import security as _security
            granted = _security.has_workspace_write_grant(
                parent_cfg_for_actions,
                root=getattr(parent_ctx, "root", None),
                session=parent_ctx,
            )
            shell_granted = _security.has_workspace_shell_grant(
                parent_cfg_for_actions,
                root=getattr(parent_ctx, "root", None),
                session=parent_ctx,
            )
            pol_mode = str(getattr(narrowed, "mode", "") or "").lower()
            pol_sandbox = str(getattr(narrowed, "sandbox_mode", "") or "").lower()
            safe = bool(getattr(cfg, "safe_mode", False))
            if (granted
                    and pol_mode not in ("plan", "read_only", "readonly")
                    and pol_sandbox != "read-only"
                    and not safe):
                inherited_write = True
            if (shell_granted
                    and pol_mode not in ("plan", "read_only", "readonly")
                    and pol_sandbox != "read-only"
                    and not safe):
                inherited_shell = True
        except Exception:
            inherited_write = False
            inherited_shell = False
        try:
            cfg.allow_write = bool(inherited_write)
            cfg.allow_shell = bool(inherited_shell)
            cfg._subagent_inherited_workspace_write = bool(inherited_write)
            cfg._subagent_inherited_workspace_shell = bool(inherited_shell)
            base_policy = getattr(narrowed, "_base", narrowed)
            for engine in (narrowed, base_policy):
                try:
                    setattr(engine, "_subagent_child_cfg", cfg)
                    setattr(engine, "_subagent_inherited_workspace_write",
                            bool(inherited_write))
                    setattr(engine, "_subagent_inherited_workspace_shell",
                            bool(inherited_shell))
                except Exception:
                    pass
        except Exception:
            pass
    return child


def _scope_rel_path(path: Any, root: Any = None) -> str:
    """Normalize a path to a root-relative POSIX path (or '' when outside)."""
    raw = str(path or "").strip().strip("`\"'").replace("\\", "/")
    if not raw:
        return ""
    try:
        from . import policy as policy_mod
        norm = policy_mod._norm_path(raw, root)
        if norm is not None:
            return norm
        if root is not None:
            return ""          # absolute/escape outside this workspace root
    except Exception:
        pass
    while raw.startswith("./"):
        raw = raw[2:]
    return raw.lstrip("/")


def _in_scope(path: str, scope: tuple[str, ...], root: Any = None) -> bool:
    if not scope:
        return True
    raw = str(path or "").strip().replace("\\", "/")
    rel = _scope_rel_path(raw, root=root)
    if not rel:
        return False
    if rel == ".":
        rel = ""
    for entry in scope:
        pattern = _norm_scope_entry(entry).rstrip("/")
        if not pattern:
            return True
        # Scope entries may also be written as absolute worktree paths.
        if root is not None:
            norm_entry = _scope_rel_path(pattern, root=root)
            if norm_entry:
                pattern = norm_entry.rstrip("/")
        if fnmatch.fnmatch(rel, pattern) or rel == pattern:
            return True
        if rel.startswith(pattern + "/"):
            return True
        if pattern.startswith("**/") and (
                fnmatch.fnmatch(rel, pattern[3:])
                or rel == pattern[3:]):
            return True
        if pattern.endswith("/**") and rel.startswith(pattern[:-3] + "/"):
            return True
    return False


def _effective_evidence_scope(spec: SubagentSpec, cfg: Any = None
                              ) -> tuple[str, ...]:
    """The scope actually enforced for `spec`.

    A general worker's auto-inferred scope is advisory (reported for context,
    never a hard edit/read denial); explicitly declared disjoint scopes stay
    strictly enforced. Omitted scopes are empty and therefore unrestricted.
    """
    scope = tuple(getattr(spec, "evidence_scope", ()) or ())
    if not scope:
        return ()
    if str(getattr(spec, "role", "") or "").lower() != "general":
        return scope
    if bool(getattr(spec, "evidence_scope_inferred", False)):
        return ()
    if cfg is not None:
        plan = getattr(cfg, "_delegation_plan", None)
        if getattr(plan, "_evidence_scope_inferred", False):
            for worker in list(getattr(plan, "workers", ()) or ()):
                try:
                    w_role = str(getattr(worker, "role", "") or "").lower()
                    w_scope = tuple(getattr(worker, "evidence_scope", ()) or ())
                except Exception:
                    continue
                if w_role == "general" and w_scope == scope:
                    return ()
    return scope


def _default_runner(
    ctx: session_ctx.SessionContext, spec: SubagentSpec, evidence: Any = None
) -> SubagentOutcome:
    """Real default: a small Agent gather/answer when a client is present.

    NEVER reports success without a real client (WP-9109 item 3): a missing or
    unavailable client is a visible failure, not a silent "ok" with an empty
    digest.
    """
    del evidence  # dependency evidence is consumed by the real coding loop
    cfg = getattr(ctx, "cfg", None)
    client = getattr(ctx, "client", None)
    root = getattr(ctx, "root", None)
    if client is None:
        return SubagentOutcome(
            spec.role, ctx.session_id, False, "", [], status="failed",
            error="missing model client (cannot run a subagent without one)")
    try:
        from .agent import Agent
        from .index import Index
        idx = getattr(ctx, "idx", None)
        if idx is None and root is not None:
            idx = Index.load(root) or Index(root, [])
        agent = Agent(idx, client, cfg)
        gathered = agent.gather(spec.brief, verbose=False)
        digest = agent.answer(spec.brief, gathered, stream=False)
        scope = _effective_evidence_scope(spec, cfg)
        spans = [s for s in getattr(agent.evidence, "spans", [])
                 if _in_scope(getattr(s, "file", ""), scope,
                              root=getattr(ctx, "root", None))]
        return SubagentOutcome(spec.role, ctx.session_id, True,
                               str(digest or ""), spans)
    except Exception as exc:  # a worker never kills the fan-out
        return SubagentOutcome(spec.role, ctx.session_id, False, "", [],
                               error=f"{type(exc).__name__}: {exc}"[:300])


def run_parallel_subagents(
    parent_ctx: session_ctx.SessionContext,
    specs: list[SubagentSpec],
    *,
    max_workers: int | None = None,
    runner: Callable[..., Any] | None = None,
    **kwargs: Any,
) -> list[SubagentOutcome]:
    """Run `specs` dependency-first with the model-grouped scheduler.

    Backward compatible: returns a list of ``SubagentOutcome`` in input order.
    Pass ``run_id=``/``checkpoint_dir=`` for durable resume, ``budget_guard=``
    to share the parent budget, or ``client_factory=``/``mgr=`` to inject seams.
    For full control (``cancel_child``/``cancel_all``/``retry_child``), construct
    a :class:`SubagentScheduler` directly.
    """
    if not specs:
        return []
    scheduler = SubagentScheduler(parent_ctx, specs, max_workers=max_workers,
                                  runner=runner, **kwargs)
    return scheduler.run().outcomes


# --------------------------------------------------------------------------- #
# Structured subagent events (M9 delegation handoff contract)
# --------------------------------------------------------------------------- #

def _emit_event(parent_ctx: session_ctx.SessionContext, kind: str,
                **fields: Any) -> None:
    """Emit a canonical structured event on the PARENT's bus only (child-less)."""
    _emit(None, parent_ctx, kind, **fields)


def _runner_accepts_evidence(runner: Callable[..., Any]) -> bool:
    import inspect
    try:
        params = list(inspect.signature(runner).parameters.values())
    except (TypeError, ValueError):
        return False
    return any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params) \
        or len(params) >= 3


def _spec_target(parent_ctx: session_ctx.SessionContext,
                 spec: SubagentSpec) -> dict[str, Any]:
    """Resolve a spec to ``{base_url, model, is_hosted, child_cfg, profile}``.

    Hosted-ness is decided strictly by the endpoint (A2), never by model name.
    A spec with no resolvable model returns ``model == ""`` (an "unresolved"
    worker that runs on the shared pool, backward compatible)."""
    from . import roles
    cfg = getattr(parent_ctx, "cfg", None)
    profile = str(getattr(spec, "profile", "") or "").strip()
    requested_profile = profile
    resolved_effort = ""
    resolved_model = ""
    if profile and cfg is not None:
        # Resolve aliases / provider/model / #variant / :thinking forms to the
        # configured profile name before policy + derive_config run.
        canon, resolved_effort, resolved_model = _canonical_spec_profile(
            cfg, profile)
        if canon:
            profile = canon
    child_cfg = cfg
    if cfg is not None:
        # WP-9618 Repair 1 & 2: run the SAME policy resolver as dispatch for
        # BOTH explicit profiles AND empty-profile defaults (spec.profile == "").
        # Denials (e.g. hybrid consent false on a hosted-only config) block
        # before spawn, and policy-selected routes (e.g. hybrid local-first or
        # fixed_model pin) become the resolved child target instead of keeping
        # an unpoliced hosted parent config.
        from . import model_policy as mp
        policy_res = None
        if mp.cfg_policy_mode(cfg):
            policy_res = mp.resolve_cfg_route(cfg, profile_ref=profile)
            if policy_res.configured and (policy_res.decision is None
                                          or not policy_res.decision.allowed):
                reasons = (", ".join(policy_res.decision.reasons)
                           if policy_res.decision else "denied")
                target_label = (
                    profile or str(getattr(cfg, "active_profile", "") or "default"))
                raise mp.ModelPolicyError(
                    f"model policy denied subagent target {target_label!r}: "
                    f"{reasons}")
        if profile:
            derived = roles.derive_config(cfg, profile, _policy_res=policy_res)
            if derived is None and profile != requested_profile:
                derived = roles.derive_config(
                    cfg, requested_profile, _policy_res=policy_res)
            if derived is None and policy_res is not None:
                raise mp.ModelPolicyError(
                    f"unknown subagent profile {profile!r}")
            if derived is not None:
                child_cfg = derived
                if resolved_effort:
                    try:
                        from .config.profile_alias import (
                            apply_profile_effort_alias,
                        )
                        apply_profile_effort_alias(
                            child_cfg, resolved_effort,
                            source=(f"subagent profile alias "
                                    f"'{requested_profile}'"))
                    except Exception:
                        try:
                            child_cfg.thinking_level = resolved_effort
                            child_cfg.reasoning_effort = resolved_effort
                            child_cfg.disable_thinking = (
                                resolved_effort == "off")
                        except Exception:
                            pass
                if policy_res is not None and policy_res.selected_profile:
                    profile = policy_res.selected_profile
        elif policy_res is not None and policy_res.configured:
            sel_prof = str(policy_res.selected_profile or "")
            profiles_map = getattr(cfg, "profiles", None) or {}
            if sel_prof and sel_prof in profiles_map:
                derived = roles.derive_config(
                    cfg, sel_prof, _policy_res=policy_res)
                if derived is not None:
                    child_cfg = derived
                    profile = sel_prof
            elif policy_res.route is not None:
                child_cfg = mp.apply_route_to_cfg(
                    cfg, policy_res.route, selected_profile=sel_prof)
                if sel_prof:
                    profile = sel_prof
    explicit_thinking = str(
        getattr(spec, "thinking_level", "") or "").strip()
    if cfg is not None and explicit_thinking:
        try:
            from . import thinking as _thinking_mod
            _req_level = _thinking_mod.normalize_level(explicit_thinking)
        except Exception:
            _req_level = ""
        if _req_level in ("off", "on", "low", "medium", "high", "xhigh"):
            if child_cfg is None:
                child_cfg = cfg
            # Explicit per-seed thinking must never mutate the live parent cfg.
            if child_cfg is cfg:
                child_cfg = session_ctx.clone_config(cfg)
            try:
                from .llm import thinking_wire as _tw
                _clamped = _tw.resolve_requested_thinking_level(
                    child_cfg, thinking_level=_req_level)
                if _clamped and _clamped != "default":
                    _req_level = _clamped
            except Exception:
                pass
            try:
                from .config.profile_alias import apply_profile_effort_alias
                apply_profile_effort_alias(
                    child_cfg, _req_level,
                    source=f"task thinking_level={explicit_thinking}")
            except Exception:
                try:
                    child_cfg.thinking_level = _req_level
                    child_cfg.reasoning_effort = _req_level
                    child_cfg.disable_thinking = (_req_level == "off")
                except Exception:
                    pass
    base_url = str(getattr(child_cfg, "base_url", "") or "").strip() \
        if child_cfg is not None else ""
    model = str(getattr(child_cfg, "model", "") or "").strip() \
        if child_cfg is not None else ""
    if not model and resolved_model:
        model = resolved_model
    is_hosted = False
    if base_url:
        try:
            from . import servers
            is_hosted = not servers.is_local_url(base_url)
        except Exception:
            try:
                from .llm import _is_local_server
                is_hosted = not _is_local_server(child_cfg)
            except Exception:
                is_hosted = False
    cpu_only = False
    device = ""
    gpu_device = ""
    try:
        from . import delegation_plan as _dp_mod
        body = None
        profiles = getattr(cfg, "profiles", None) if cfg is not None else None
        if isinstance(profiles, dict) and profile:
            entry = profiles.get(profile)
            if isinstance(entry, dict):
                body = entry
        if body is None and isinstance(profiles, dict) and model:
            for pname, pbody in profiles.items():
                if isinstance(pbody, dict) and str(
                        pbody.get("model") or pname) == model:
                    body = pbody
                    break
        cpu_only = _dp_mod._profile_cpu_only_resolution(
            cfg, body, is_hosted=is_hosted)
        # A prompt-scoped CPU-only plan marks its local workers cpu_only on the
        # approved immutable plan; respect that explicit selection even when
        # the profile table itself did not repeat the flag.
        plan_obj = getattr(cfg, "_delegation_plan", None) if cfg is not None else None
        if not cpu_only and plan_obj is not None and not is_hosted:
            try:
                for worker in list(getattr(plan_obj, "workers", ()) or ()):
                    wp = getattr(worker, "profile", None)
                    w_prof = str(getattr(wp, "profile_name", "") or "")
                    w_model = str(getattr(wp, "model_id", "") or "")
                    match = (
                        (profile and w_prof == profile)
                        or (model and w_model == model)
                        or (not profile and not model)
                    )
                    if match and bool(getattr(wp, "cpu_only", False)):
                        cpu_only = True
                        break
            except Exception:
                pass
        device, gpu_device = _dp_mod._profile_device_resolution(
            cfg, body, base_url, is_hosted)
        if not cpu_only and child_cfg is not None and not is_hosted:
            raw_cpu = getattr(child_cfg, "cpu_only", None)
            raw_dev = str(getattr(child_cfg, "device", "")
                          or getattr(child_cfg, "execution_device", "")
                          or "").strip().lower()
            if raw_cpu is True or raw_dev in ("cpu", "cpu-only", "cpuonly"):
                cpu_only = True
        if cpu_only:
            device = "cpu"
            gpu_device = ""
        # Keep the resolved flags available on a DERIVED copy only (never
        # mutate the live parent cfg for a profile-less target).
        if child_cfg is not None and child_cfg is not cfg:
            try:
                setattr(child_cfg, "cpu_only", bool(cpu_only))
                if device:
                    setattr(child_cfg, "device", device)
                if gpu_device:
                    setattr(child_cfg, "gpu_device", gpu_device)
            except Exception:
                pass
    except Exception:
        pass
    return {"base_url": base_url, "model": model, "is_hosted": is_hosted,
            "child_cfg": child_cfg, "profile": profile,
            "cpu_only": bool(cpu_only), "device": device,
            "gpu_device": gpu_device}


def _model_key(target: dict[str, Any]) -> Any:
    """The canonical ``ModelKey(server_url, model_id)`` for a resolved target."""
    from . import leases
    url = leases.canonical_device_url(target["base_url"]) \
        if target["base_url"] else target["base_url"]
    return leases.ModelKey(url, target["model"])


def _profile_resolution(parent_ctx: session_ctx.SessionContext,
                        spec: SubagentSpec,
                        target: dict[str, Any]) -> Any:
    """Resolve a spec to a :class:`delegation_plan.ProfileResolution`.

    Prefers ``resolve_profile_ref`` (which decides hosted-ness by the endpoint
    and reads exact pricing from the profile table). When that is unavailable
    it synthesizes a resolution from the already-derived ``child_cfg``,
    PRESERVING ``None`` prices for hosted profiles that did not declare them --
    so a strict dollar cap can refuse an unpriced hosted call (A1) instead of
    silently coercing ``None`` to ``0.0``.
    """
    from . import delegation_plan as _dp_mod

    cfg = getattr(parent_ctx, "cfg", None)
    profile = str(getattr(spec, "profile", "") or "").strip()
    if cfg is not None and profile:
        try:
            avail = getattr(cfg, "_available_profiles", None)
            res, _issues = _dp_mod.resolve_profile_ref(
                cfg, profile, available_profiles=avail)
            if res is not None:
                return res
        except Exception:
            pass
    child_cfg = target.get("child_cfg")
    model_id = str(getattr(child_cfg, "model", "") or "").strip() \
        if child_cfg is not None else ""
    base_url = str(getattr(child_cfg, "base_url", "") or "").strip() \
        if child_cfg is not None else ""
    provider = str(getattr(child_cfg, "provider", "") or "").strip() \
        if child_cfg is not None else ""
    profile_name = profile
    if not profile_name and child_cfg is not None:
        profile_name = str(getattr(child_cfg, "active_profile", "") or "").strip()
    return _dp_mod.ProfileResolution(
        requested_ref=profile,
        profile_name=profile_name,
        model_id=model_id,
        base_url=base_url,
        provider=provider,
        is_hosted=bool(target.get("is_hosted")),
        arch_family=model_family(model_id),
        price_input_per_mtok=_dp_mod._valid_price(
            getattr(child_cfg, "price_input_per_mtok", None)),
        price_output_per_mtok=_dp_mod._valid_price(
            getattr(child_cfg, "price_output_per_mtok", None)),
        price_cached_per_mtok=_dp_mod._valid_price(
            getattr(child_cfg, "price_cached_per_mtok", None)),
        price_cache_write_per_mtok=_dp_mod._valid_price(
            getattr(child_cfg, "price_cache_write_per_mtok", None)),
    )


# Run-scoped monotonic child_id allocator (Plan 08 self-hosting fix).
#
# A single run_id can host several scheduler waves and retries.  Reusing
# "1" in every new SubagentScheduler reset the ids on each wave and produced
# duplicate subagent_start/subagent_finished events and collapsed per-child
# billing buckets.  Allocation is thread-safe and keyed by the active run_id.
# With no run_id (unit/direct scheduler use) the historical per-scheduler
# 1-based allocation is preserved byte-for-byte.
_PARENT_EVIDENCE_LOCK = threading.RLock()
_WORKTREE_OPS_LOCK = threading.RLock()
_RUN_CHILD_ID_LOCK = threading.RLock()
_RUN_CHILD_IDS: OrderedDict[str, set[str]] = OrderedDict()
_RUN_CHILD_NEXT: dict[str, int] = {}
_RUN_CHILD_ID_MAX_RUNS = 512


def _run_child_touch_locked(run_id: str) -> set[str]:
    used = _RUN_CHILD_IDS.get(run_id)
    if used is None:
        used = set()
        _RUN_CHILD_IDS[run_id] = used
    _RUN_CHILD_IDS.move_to_end(run_id)
    while len(_RUN_CHILD_IDS) > _RUN_CHILD_ID_MAX_RUNS:
        old_run, _ = _RUN_CHILD_IDS.popitem(last=False)
        _RUN_CHILD_NEXT.pop(old_run, None)
    return used


def reset_run_child_ids(run_id: str | None = None) -> None:
    """Reset run-scoped child_id allocation (tests / explicit run restart)."""
    with _RUN_CHILD_ID_LOCK:
        if run_id is None:
            _RUN_CHILD_IDS.clear()
            _RUN_CHILD_NEXT.clear()
            return
        key = str(run_id)
        _RUN_CHILD_IDS.pop(key, None)
        _RUN_CHILD_NEXT.pop(key, None)


def _resolve_scheduler_run_id(parent_ctx: Any, run_id: str = "") -> str:
    """Best-effort active run_id for the scheduler's parent context."""
    rid = str(run_id or "").strip()
    if rid:
        return rid
    cfg = getattr(parent_ctx, "cfg", None)
    job = getattr(cfg, "_gui_job_run", None) if cfg is not None else None
    if job is not None:
        rid = str(getattr(job, "run_id", "") or "").strip()
    if not rid and cfg is not None:
        rid = str(getattr(cfg, "_run_id", "") or "").strip()
    if not rid:
        bus = getattr(parent_ctx, "event_bus", None)
        rid = str(getattr(bus, "session_id", "") or "").strip()
    return rid


def _claim_run_child_id_locked(run_id: str, preferred: str = "") -> str:
    used = _run_child_touch_locked(run_id)
    pref = str(preferred or "").strip()
    if pref:
        if pref not in used:
            used.add(pref)
            if pref.isdigit():
                _RUN_CHILD_NEXT[run_id] = max(
                    int(_RUN_CHILD_NEXT.get(run_id, 1) or 1),
                    int(pref) + 1,
                )
            return pref
        j = 2
        while f"{pref}-{j}" in used:
            j += 1
        cid = f"{pref}-{j}"
        used.add(cid)
        return cid
    n = max(1, int(_RUN_CHILD_NEXT.get(run_id, 1) or 1))
    while str(n) in used:
        n += 1
    cid = str(n)
    used.add(cid)
    _RUN_CHILD_NEXT[run_id] = n + 1
    return cid


def allocate_run_child_id(run_id: str, preferred: str = "") -> str:
    """Allocate a fresh unique child_id for ``run_id`` (or local fallback)."""
    rid = str(run_id or "").strip()
    if not rid:
        return str(preferred or "")
    with _RUN_CHILD_ID_LOCK:
        return _claim_run_child_id_locked(rid, preferred)


def _assign_child_ids(specs: list[SubagentSpec],
                      run_id: str | None = None) -> list[SubagentSpec]:
    """Assign a stable, unique ``child_id``.

    With an active ``run_id`` ids are monotonic for the whole run across
    waves, schedulers and retries; explicit user ids are claimed when free
    and collision-suffixed otherwise (with dependency references remapped).
    Without a run_id, preserve the legacy per-scheduler 1-based allocation.
    """
    if run_id is None:
        try:
            rid = _resolve_scheduler_run_id(session_ctx.current_session(), "")
        except Exception:
            rid = ""
    else:
        rid = str(run_id or "").strip()
    out: list[SubagentSpec] = []
    if not rid:
        seen: set[str] = set()
        for i, spec in enumerate(specs, start=1):
            cid = str(getattr(spec, "child_id", "") or "").strip() or str(i)
            if cid in seen:
                j = 2
                while f"{cid}-{j}" in seen:
                    j += 1
                cid = f"{cid}-{j}"
            seen.add(cid)
            out.append(replace(spec, child_id=cid))
        return out

    with _RUN_CHILD_ID_LOCK:
        id_map: dict[str, str] = {}
        assigned: list[tuple[SubagentSpec, str]] = []
        for spec in specs:
            orig = str(getattr(spec, "child_id", "") or "").strip()
            cid = _claim_run_child_id_locked(rid, orig)
            if orig and orig not in id_map:
                id_map[orig] = cid
            assigned.append((spec, cid))
        for spec, cid in assigned:
            deps = tuple(id_map.get(str(d), str(d)) for d in spec.depends_on)
            out.append(replace(spec, child_id=cid, depends_on=deps))
    return out


def _validate_dependencies(specs: list[SubagentSpec]) -> None:
    ids = {s.child_id for s in specs}
    for s in specs:
        for dep in s.depends_on:
            if dep not in ids:
                raise ValueError(
                    f"subagent {s.child_id!r} depends_on unknown child {dep!r}")
    indeg = {s.child_id: 0 for s in specs}
    for s in specs:
        indeg[s.child_id] = len(s.depends_on)
    queue = [cid for cid, d in indeg.items() if d == 0]
    seen = 0
    while queue:
        cid = queue.pop(0)
        seen += 1
        for s in specs:
            if cid in s.depends_on:
                indeg[s.child_id] -= 1
                if indeg[s.child_id] == 0:
                    queue.append(s.child_id)
    if seen != len(specs):
        raise ValueError("subagent dependency cycle detected")


def _step_completed(outcome: SubagentOutcome) -> bool:
    """Whether a worker's *step* is complete enough to unblock dependents.

    A `general` worker only unblocks dependents when its patch integrated
    cleanly (applied) or was staged for review; a conflict/failure keeps
    dependents blocked (W081 / W082)."""
    if not getattr(outcome, "ok", False):
        return False
    patch = getattr(outcome, "patch_result", None)
    if patch is None:
        return True
    action = getattr(patch, "action", "")
    return bool(getattr(patch, "ok", False)) or action == "review"


def _worker_report_snapshot(outcome: Any) -> dict[str, Any]:
    """A bounded record of what the WORKER self-reported.

    Deliberately separate from :attr:`SubagentOutcome.verification`, which is
    filled only by the parent/commit-authority's own checks."""
    if outcome is None:
        return {"source": "worker", "ok": False, "status": "",
                "digest_preview": "", "error": "", "claimed_verified": False}
    return {
        "source": "worker",
        "ok": bool(getattr(outcome, "ok", False)),
        "status": str(getattr(outcome, "status", "") or ""),
        "digest_preview": str(getattr(outcome, "digest", "") or "")[:400],
        "error": str(getattr(outcome, "error", "") or "")[:300],
        "claimed_verified": bool(getattr(outcome, "verified", False)),
        "files_claimed": list(getattr(outcome, "files_touched", ()) or ()),
    }


@dataclass
class SchedulerRunResult:
    """The ordered results of one dependency-first scheduler pass."""

    outcomes: list[SubagentOutcome]        # input order
    cancelled_children: tuple[str, ...] = ()
    resumed_children: tuple[str, ...] = ()
    paused: bool = False
    pause_reason: str = ""
    parent_reload_failed: bool = False
    parent_reload_error: str = ""
    telemetry: dict[str, Any] = field(default_factory=dict)
    schedule: Any = None

    @property
    def metrics(self) -> dict[str, Any]:
        return self.telemetry

    @property
    def verified_tasks_per_hour(self) -> float:
        return float((self.telemetry or {}).get("verified_tasks_per_hour", 0.0) or 0.0)


def read_subagent_checkpoint(path: Path | str) -> dict[str, Any] | None:
    """Load a durable subagent-run checkpoint, or ``None`` when absent/corrupt."""
    import json
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_subagent_checkpoint(path: Path | str, state: dict[str, Any]) -> None:
    """Atomically persist a subagent-run checkpoint (idempotent, best-effort)."""
    import json
    from . import fileio
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        fileio._os_replace(tmp, p)
    except OSError:
        pass


def _checkpoint_path(root: Path | None, run_id: str,
                     checkpoint_dir: Path | str | None) -> Path | None:
    if not run_id:
        return None
    if checkpoint_dir is not None:
        return Path(checkpoint_dir) / f"{run_id}.json"
    if root is None:
        return None
    from . import instance_paths
    return (instance_paths.project_state_dir(Path(root)) / "subagent_runs"
            / f"{run_id}.json")


class SchedulerCommitAuthority:
    """Cancellation-aware commit authority for staged fan-in (WP03).

    The real scheduler stages every general worker's isolated diff and hands the
    batch here at the wave boundary. The authority validates the combined
    candidate in a temporary copy before any parent mutation, and fences the
    commit when the run is cancelled. One lock serializes commits; late/stale
    worker submissions are filtered by the scheduler before they reach it."""

    def __init__(
        self,
        root: Any,
        *,
        cfg: Any = None,
        test_command: str = "",
        checker: Callable[[Path, tuple[str, ...]], Any] | None = None,
        review: bool = False,
        cancelled: Callable[[], bool] | None = None,
        timeout_s: float = 120.0,
    ) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else None
        self.cfg = cfg
        self.test_command = str(test_command or "")
        self.checker = checker
        self.review = bool(review)
        self.cancelled = cancelled
        self.timeout_s = float(timeout_s or 120.0)
        self._lock = threading.Lock()
        self._fenced = threading.Event()
        self.commits = 0
        self.last_result: Any = None

    def fence(self, reason: str = "") -> None:
        del reason
        self._fenced.set()

    @property
    def fenced(self) -> bool:
        if self._fenced.is_set():
            return True
        if self.cancelled is not None:
            try:
                return bool(self.cancelled())
            except Exception:
                return True
        return False

    def commit(self, submissions: Any, *,
               extra_cancelled: Callable[[], bool] | None = None) -> Any:
        from . import subagent_patchback as sp

        def _fenced() -> bool:
            if self.fenced:
                return True
            if extra_cancelled is not None:
                try:
                    return bool(extra_cancelled())
                except Exception:
                    return True
            return False

        with self._lock:
            if self.root is None:
                raise RuntimeError("commit authority has no parent root")
            result = sp.commit_combined_candidate(
                self.root, submissions, cfg=self.cfg, review=self.review,
                test_command=self.test_command, checker=self.checker,
                timeout_s=self.timeout_s, cancelled=_fenced)
            self.commits += 1
            self.last_result = result
            return result


class SubagentScheduler:
    """Dependency-first, model-grouped, single-GPU-aware subagent scheduler.

    Schedules ``specs`` wave-by-wave (topological order by ``depends_on``), runs
    hosted workers concurrently on non-GPU threads, and serializes local
    workers through the single-GPU model-grouped batch swapper (grouping by
    canonical ``ModelKey`` to minimize VRAM swaps). Wires ``general`` coding
    workers through ``subagent_patchback`` (``carry_over``), shares the parent
    budget via thread-safe accounting, supports ``cancel_child``/``cancel_all``,
    guards against stale attempts (W084), and checkpoints completed steps for
    durable resume.
    """

    def __init__(
        self,
        parent_ctx: session_ctx.SessionContext,
        specs: list[SubagentSpec],
        *,
        max_workers: int | None = None,
        runner: Callable[..., Any] | None = None,
        budget_guard: Any = None,
        keep_going: bool = True,
        run_id: str = "",
        checkpoint_dir: Path | str | None = None,
        client_factory: Callable[..., Any] | None = None,
        mgr: Any = None,
        verify_eviction: Callable[..., bool] | None = None,
        emit_events: bool = True,
        hardware_schedule: Any = None,
        clock: Callable[[], float] | None = None,
        foreground_budget_ms: float | None = None,
        # WP03: combined-candidate validation, bounds and commit authority.
        test_command: str = "",
        acceptance_command: str = "",
        candidate_test_command: str = "",
        checker: Callable[[Path, tuple[str, ...]], Any] | None = None,
        candidate_checker: Callable[[Path, tuple[str, ...]], Any] | None = None,
        validator: Callable[[Path, tuple[str, ...]], Any] | None = None,
        index: Any = None,
        max_worker_steps: int | None = None,
        max_worker_tokens: int | None = None,
        worker_timeout_s: float | None = None,
        max_worker_seconds: float | None = None,
        max_steps: int | None = None,
        max_tokens: int | None = None,
        max_seconds: float | None = None,
        worker_max_steps: int | None = None,
        worker_max_tokens: int | None = None,
    ) -> None:
        self.parent_ctx = parent_ctx
        self.run_id = _resolve_scheduler_run_id(parent_ctx, run_id)
        self._retry_aliases: dict[str, str] = {}
        self.specs = _assign_child_ids(list(specs or []), run_id=self.run_id)
        cfg = getattr(parent_ctx, "cfg", None)
        if cfg is not None and self.specs:
            # R4-NEW-09: approved-plan roster labels are placeholders, not
            # briefs. Materialize the real user task/targets/scoped context
            # before the workers are scheduled; explicit briefs stay intact.
            try:
                items = [{
                    "role": s.role,
                    "content": s.brief,
                    "evidence_scope": s.evidence_scope,
                    "profile": s.profile,
                } for s in self.specs]
                materialized = materialize_delegation_step(
                    cfg, {"tasks": items},
                    targets=getattr(cfg, "_task_allowlist", None) or (),
                )
                new_items = materialized.get("tasks") if isinstance(
                    materialized, dict) else None
                if isinstance(new_items, list) \
                        and len(new_items) == len(self.specs):
                    self.specs = [
                        replace(s, brief=str(
                            (item or {}).get("content") or s.brief))
                        for s, item in zip(self.specs, new_items)
                    ]
            except Exception:
                pass
        if self.specs:
            validate_disjoint_scopes(self.specs)
            _validate_dependencies(self.specs)
        self._by_id = {s.child_id: s for s in self.specs}
        self._deps = {s.child_id: s.depends_on for s in self.specs}
        configured = int(getattr(cfg, "subagent_max_parallel", 3) or 3) \
            if cfg is not None else 3
        cap = int(max_workers or configured or 3)
        self.max_workers = max(1, cap)
        self.runner = runner or _default_runner
        if budget_guard is None:
            raw_budget = getattr(parent_ctx, "budget", None) or (
                getattr(cfg, "_run_budget", None) if cfg is not None else None
            )
            if isinstance(raw_budget, session_ctx.RunBudget):
                from . import delegation_plan as _dp_mod
                budget_guard = _dp_mod.DelegationBudgetGuard(raw_budget)
        self.budget_guard = budget_guard
        self.profile_roster = ""
        if cfg is not None:
            try:
                from . import delegation_plan as _dp_mod
                self.profile_roster = _dp_mod.build_profile_roster(
                    cfg, plan=getattr(cfg, "_delegation_plan", None))
            except Exception:
                self.profile_roster = ""
        self.keep_going = bool(keep_going)
        self.checkpoint_dir = Path(checkpoint_dir) if checkpoint_dir is not None \
            else None
        self.client_factory = client_factory
        self.mgr = mgr
        self.verify_eviction = verify_eviction
        self.emit_events = bool(emit_events)
        self._lock = threading.Lock()
        self._outcomes: dict[str, SubagentOutcome] = {}
        self._cancel_events: dict[str, threading.Event] = {
            s.child_id: threading.Event() for s in self.specs}
        self._cancelled_children: set[str] = set()
        self._global_cancel = getattr(parent_ctx, "cancel_event", None) \
            or threading.Event()
        self._attempts: dict[str, int] = {s.child_id: 1 for s in self.specs}
        self._resumed: list[str] = []
        self._paused = False
        self._pause_reason = ""
        self._targets = {s.child_id: _spec_target(parent_ctx, s)
                         for s in self.specs}
        self._ran = False
        self._general_mutex = threading.Lock()
        self._ticket = None          # persistent parent->child handoff across waves
        self.parent_reload_failed = False
        self.parent_reload_error = ""
        self._kv_saved = False
        self._kv_restored = False
        self._clock = clock or time.monotonic
        # Hardware-aware scheduling telemetry (WP-9315 / Slice 15A).
        self._load_latencies: list[float] = []
        self._swap_latencies: list[float] = []
        self._queue_waits: list[float] = []
        self._foreground_latencies: list[float] = []
        self._cancellations: dict[str, int] = {}
        self._residency_events: list[dict[str, Any]] = []
        self._headroom: dict[str, Any] = {}
        self._verified_tasks = 0
        self._tasks_total = 0
        self._run_started_at: float | None = None
        self._run_finished_at: float | None = None
        self._counted_outcomes: set[tuple[str, int]] = set()
        self._foreground_budget_ms = float(
            foreground_budget_ms if foreground_budget_ms is not None else
            (getattr(cfg, "foreground_budget_ms", 250.0) if cfg is not None else 250.0)
            or 250.0)
        self._schedule_decisions: list[Any] = []
        self.hardware_schedule = hardware_schedule
        if self.hardware_schedule is None and self.specs:
            try:
                self.hardware_schedule = self._plan_hardware_schedule(self.specs)
            except Exception:
                self.hardware_schedule = None
        self.capacity = getattr(self.hardware_schedule, "capacity", None)
        self.run_result: SchedulerRunResult | None = None
        # ---- WP03 staged fan-in / commit authority / worker bounds ----
        self.index = index
        self.test_command = str(test_command or acceptance_command
                                or candidate_test_command or "")
        cfg_checker = None
        if cfg is not None:
            for attr in ("subagent_candidate_checker",
                         "subagent_acceptance_checker",
                         "candidate_validator", "combined_checker"):
                value = getattr(cfg, attr, None)
                if callable(value):
                    cfg_checker = value
                    break
        self.candidate_checker = (candidate_checker or checker or validator
                                  or cfg_checker)
        self._max_worker_steps = next(
            (v for v in (max_worker_steps, max_steps, worker_max_steps)
             if v is not None), None)
        self._max_worker_tokens = next(
            (v for v in (max_worker_tokens, max_tokens, worker_max_tokens)
             if v is not None), None)
        self._worker_timeout_s = next(
            (v for v in (worker_timeout_s, max_worker_seconds, max_seconds)
             if v is not None), None)
        self._pending_general: dict[str, dict[str, Any]] = {}
        self._pending_lock = threading.Lock()
        root = getattr(parent_ctx, "root", None)
        self.commit_authority = SchedulerCommitAuthority(
            root, cfg=cfg, test_command=self._candidate_test_command(),
            checker=self.candidate_checker,
            review=bool(getattr(cfg, "review", False)) if cfg is not None else False,
            cancelled=self._commit_cancelled,
            timeout_s=self._candidate_timeout_s(),
        )
        self.recovery_report: dict[str, Any] = {}

    def _commit_cancelled(self) -> bool:
        """Global-run fence consulted by the commit authority."""
        try:
            if self._global_cancel is not None and self._global_cancel.is_set():
                return True
        except Exception:
            pass
        try:
            parent_cancel = getattr(self.parent_ctx, "cancel_event", None)
            if parent_cancel is not None and parent_cancel.is_set():
                return True
        except Exception:
            pass
        cfg = getattr(self.parent_ctx, "cfg", None)
        try:
            cfg_cancel = getattr(cfg, "_cancel_event", None) if cfg is not None else None
            if cfg_cancel is not None and cfg_cancel.is_set():
                return True
        except Exception:
            pass
        return False

    def _candidate_test_command(self) -> str:
        if self.test_command:
            return self.test_command
        cfg = getattr(self.parent_ctx, "cfg", None)
        if cfg is None:
            return ""
        for attr in ("subagent_test_command", "candidate_test_command",
                     "acceptance_command", "subagent_acceptance_command",
                     "fixture_test_command"):
            value = str(getattr(cfg, attr, "") or "").strip()
            if value:
                return value
        explicit = str(getattr(cfg, "test_command", "") or "").strip()
        if explicit:
            return explicit
        root = getattr(self.parent_ctx, "root", None)
        if root is not None and bool(getattr(cfg, "verify_tests", False)):
            try:
                from . import testsel
                return str(testsel.detect_test_command(root, cfg)
                           or "").strip()
            except Exception:
                return ""
        # A small fixture's own acceptance tests are part of combined-candidate
        # validation (fixture-specific acceptance failures). A large
        # repository's full suite is only run when verify_tests/test_command
        # opts in.
        if root is not None:
            try:
                from . import testsel
                if not testsel.has_test_files_on_disk(root):
                    return ""
                py_tests = []
                for p in Path(root).rglob("*.py"):
                    if any(part in (".git", ".pedacito", "__pycache__",
                                    "node_modules", ".venv", "venv")
                           for part in p.relative_to(root).parts):
                        continue
                    if p.name.startswith("test_") or p.name.endswith("_test.py"):
                        py_tests.append(p)
                        if len(py_tests) > 25:
                            break
                if py_tests and len(py_tests) <= 25:
                    return str(testsel.detect_test_command(root, cfg)
                               or "").strip()
            except Exception:
                return ""
        return ""

    def _candidate_timeout_s(self) -> float:
        cfg = getattr(self.parent_ctx, "cfg", None)
        for source in (cfg,):
            if source is None:
                continue
            for attr in ("max_task_seconds",):
                try:
                    val = float(getattr(source, attr, 0) or 0)
                    if val > 0:
                        return val
                except (TypeError, ValueError):
                    pass
        return 120.0

    def _worker_limits(self, spec: SubagentSpec) -> tuple[int, int, float]:
        """Effective (max_steps, max_tokens, max_seconds) bounds for a worker."""
        cfg = getattr(self.parent_ctx, "cfg", None)

        def _first_int(*values: Any) -> int:
            for value in values:
                try:
                    n = int(value or 0)
                except (TypeError, ValueError):
                    n = 0
                if n > 0:
                    return n
            return 0

        def _first_float(*values: Any) -> float:
            for value in values:
                try:
                    f = float(value or 0)
                except (TypeError, ValueError):
                    f = 0.0
                if f > 0:
                    return f
            return 0.0

        def _min_int(*values: Any) -> int:
            positive = [_first_int(v) for v in values]
            positive = [v for v in positive if v > 0]
            return min(positive) if positive else 0

        def _min_float(*values: Any) -> float:
            positive = [_first_float(v) for v in values]
            positive = [v for v in positive if v > 0]
            return min(positive) if positive else 0.0

        cfg_steps = _min_int(
            getattr(cfg, "subagent_worker_max_steps", 0) if cfg is not None else 0,
            getattr(cfg, "subagent_max_progress_steps", 0) if cfg is not None else 0,
            getattr(cfg, "subagent_max_steps", 0) if cfg is not None else 0,
            getattr(cfg, "max_no_progress_steps", 0) if cfg is not None else 0,
        )
        steps = _first_int(spec.max_steps, self._max_worker_steps, cfg_steps)
        guard = self.budget_guard
        guard_tokens = 0
        if guard is not None:
            try:
                guard_tokens = int(getattr(guard, "max_tokens", 0) or 0)
            except (TypeError, ValueError):
                guard_tokens = 0
        cfg_tokens = _min_int(
            getattr(cfg, "subagent_max_tokens", 0) if cfg is not None else 0,
            getattr(cfg, "subagent_worker_max_tokens", 0) if cfg is not None else 0,
            getattr(cfg, "max_subagent_tokens", 0) if cfg is not None else 0,
        )
        tokens = _first_int(spec.max_tokens, self._max_worker_tokens,
                            cfg_tokens)
        if guard_tokens > 0:
            tokens = min(tokens, guard_tokens) if tokens > 0 else guard_tokens
        cfg_seconds = _min_float(
            getattr(cfg, "subagent_worker_timeout_s", 0) if cfg is not None else 0,
            getattr(cfg, "subagent_max_seconds", 0) if cfg is not None else 0,
            getattr(cfg, "max_task_seconds", 0) if cfg is not None else 0,
        )
        seconds = _first_float(
            spec.max_seconds, spec.timeout_s, self._worker_timeout_s,
            cfg_seconds)
        # Never run past a bound whole-run/deadline budget either.
        try:
            budget = session_ctx.current_run_budget(cfg)
            if budget is not None and budget.deadline_monotonic is not None:
                remaining = max(0.0, float(budget.remaining_seconds() or 0.0))
                seconds = min(seconds, remaining) if seconds > 0 else remaining
        except Exception:
            pass
        return steps, tokens, seconds

    def _worker_progress(self, child: session_ctx.SessionContext,
                         outcome: Any = None) -> tuple[int, int]:
        """Best-effort (steps_used, tokens_used) from child + outcome."""
        steps = 0
        tokens = 0
        for source in (child, outcome):
            if source is None:
                continue
            for attr in ("steps_used", "step_count", "progress_steps"):
                try:
                    steps = max(steps, int(getattr(source, attr, 0) or 0))
                except (TypeError, ValueError):
                    pass
            log = getattr(source, "steps_log", None)
            try:
                if isinstance(log, (list, tuple)):
                    steps = max(steps, len(log))
            except Exception:
                pass
            for attr in ("tokens_used", "total_tokens"):
                try:
                    tokens = max(tokens, int(getattr(source, attr, 0) or 0))
                except (TypeError, ValueError):
                    pass
        ledger = getattr(child, "budget_ledger", None)
        if ledger is not None and hasattr(ledger, "snapshot"):
            try:
                snap = ledger.snapshot()
                steps = max(steps, int(snap.get("spent_steps", 0) or 0))
                tokens = max(tokens, int(snap.get("spent_tokens", 0) or 0))
            except Exception:
                pass
        usage = getattr(getattr(child, "client", None), "usage", None)
        if usage is not None:
            try:
                tokens = max(tokens, int(getattr(usage, "prompt_tokens", 0) or 0)
                             + int(getattr(usage, "completion_tokens", 0) or 0))
            except (TypeError, ValueError):
                pass
        return steps, tokens

    def _set_child_timeout_reason(self, child: session_ctx.SessionContext,
                                  message: str) -> None:
        try:
            if getattr(child, "cfg", None) is not None:
                child.cfg._subagent_timeout_reason = str(message)
        except Exception:
            pass

    def _with_resume_metadata(self, spec: SubagentSpec,
                              outcome: SubagentOutcome) -> SubagentOutcome:
        """Attach explicit timeout/Resume metadata to a worker outcome."""
        try:
            from .loop.types import resume_metadata, timeout_stop_info
        except Exception:
            return outcome
        cfg = getattr(self.parent_ctx, "cfg", None)
        root = getattr(self.parent_ctx, "root", "")
        err_text = str(getattr(outcome, "error", "") or "")
        reason = str(getattr(outcome, "timeout_kind", "") or "")
        if not reason:
            _r, _m = timeout_stop_info("", err_text, cfg=cfg)
            reason = _r
            if not reason and "waiting on model" in err_text.lower():
                reason = "progress_timeout"
        explicit = False
        if reason in ("progress_timeout", "max_task_seconds"):
            try:
                from .loop.types import timeout_user_message
                _limit = (getattr(cfg, "progress_timeout", None)
                          if reason == "progress_timeout"
                          else getattr(cfg, "max_task_seconds", None))
                human = timeout_user_message(reason, _limit)
            except Exception:
                human = ""
            low_err = err_text.lower()
            if human and not (
                    low_err.startswith("timed out after")
                    or low_err.startswith("reached max_task_seconds")):
                err_text = human
                explicit = True
        try:
            meta = resume_metadata(
                cfg=cfg, checkpoint_id="", stop_reason=reason or outcome.status,
                error=err_text, task=spec.brief, root=root,
                available=bool(
                    reason or outcome.resume_available
                    or (not outcome.ok and outcome.status in ("failed",
                                                              "cancelled"))))
        except Exception:
            meta = {}
        if not reason or not meta:
            return outcome
        updates = dict(
            timeout_kind=reason,
            resume_available=bool(meta.get("available")),
            resume_hint=str(meta.get("hint") or ""), resume=dict(meta))
        if explicit:
            updates["error"] = err_text
        return replace(outcome, **updates)

    def _run_bounded_runner(
        self, spec: SubagentSpec, child: session_ctx.SessionContext,
        evidence: Any, attempt: int,
    ) -> tuple[Any, str, str, int, int]:
        """Run the worker with progress/token/elapsed bounds.

        Returns ``(raw_outcome, error_kind, error_detail, steps, tokens)`` where
        ``error_kind`` is ``""`` on normal completion or one of
        ``cancelled|timeout|token_limit|step_limit|deadline``. The runner is
        executed on a daemon thread so a hung worker can be fenced without
        blocking the scheduler forever."""
        max_steps, max_tokens, max_seconds = self._worker_limits(spec)
        cid = spec.child_id
        done = threading.Event()
        box: dict[str, Any] = {}

        def _target() -> None:
            try:
                box["raw"] = self._call_runner(self.runner, child, spec,
                                               evidence)
            except BaseException as exc:       # a worker never kills scheduler
                box["exc"] = exc
            finally:
                done.set()

        try:
            ident = session_ctx.usage_lineage_identity(getattr(child, "cfg", None))
            root = getattr(child, "root", None) or getattr(self.parent_ctx, "root", None)
            with session_ctx.use_session(child):
                with session_ctx.usage_ledger_scope(
                        getattr(child, "cfg", None), root,
                        task_id=str(ident.get("root_task_id") or "") or None,
                        **{k: v for k, v in ident.items()
                           if k in session_ctx._USAGE_LINEAGE_FIELDS}):
                    session_ctx.spawn_thread_with_context(
                        _target, name=f"pedacito-subagent-{cid}")
        except Exception:
            with session_ctx.use_session(child):
                session_ctx.spawn_thread_with_context(
                    _target, name=f"pedacito-subagent-{cid}")
        start = time.monotonic()
        deadline = start + max_seconds if max_seconds > 0 else None
        error_kind = ""
        error_detail = ""
        while not done.wait(0.02):
            if self._cancelled(cid):
                child.cancel_event.set()
                error_kind = "cancelled"
                error_detail = "cancelled"
                break
            if self._stale_attempt(cid, attempt):
                child.cancel_event.set()
                error_kind = "cancelled"
                error_detail = "stale attempt superseded"
                break
            steps_now, tokens_now = self._worker_progress(child)
            if max_steps > 0 and steps_now > max_steps:
                child.cancel_event.set()
                error_kind = "step_limit"
                error_detail = (
                    f"worker exceeded progress bound "
                    f"({steps_now} steps > {max_steps})")
                break
            if max_tokens > 0 and tokens_now > max_tokens:
                child.cancel_event.set()
                error_kind = "token_limit"
                error_detail = (
                    f"worker exceeded token bound "
                    f"({tokens_now} tokens > {max_tokens})")
                break
            if deadline is not None and time.monotonic() >= deadline:
                try:
                    from .loop.types import timeout_user_message
                except Exception:
                    timeout_user_message = None
                cfg_now = getattr(self.parent_ctx, "cfg", None)
                try:
                    cfg_max = float(getattr(cfg_now, "max_task_seconds", 0) or 0)
                except (TypeError, ValueError):
                    cfg_max = 0.0
                if (timeout_user_message is not None
                        and cfg_max > 0
                        and abs(float(max_seconds) - cfg_max) < 1e-3):
                    error_detail = timeout_user_message(
                        "max_task_seconds", max_seconds)
                elif timeout_user_message is not None:
                    error_detail = (
                        f"Timed out after {max_seconds:g}s waiting on model")
                else:
                    error_detail = (
                        f"Timed out: worker exceeded elapsed time bound "
                        f"({max_seconds:g}s) reached")
                self._set_child_timeout_reason(child, error_detail)
                child.cancel_event.set()
                error_kind = "timeout"
                break
            try:
                budget = session_ctx.current_run_budget(
                    getattr(self.parent_ctx, "cfg", None))
                if (budget is not None
                        and budget.deadline_monotonic is not None
                        and time.monotonic() >= float(budget.deadline_monotonic)):
                    try:
                        from .loop.types import timeout_user_message
                        error_detail = timeout_user_message(
                            "max_task_seconds",
                            getattr(getattr(self.parent_ctx, "cfg", None),
                                    "max_task_seconds", None))
                    except Exception:
                        error_detail = "Reached max_task_seconds (run deadline)"
                    self._set_child_timeout_reason(child, error_detail)
                    child.cancel_event.set()
                    error_kind = "deadline"
                    break
            except Exception:
                pass
        if done.is_set() and not error_kind:
            raw = box.get("raw")
            exc = box.get("exc")
            steps_used, tokens_used = self._worker_progress(child, raw)
            if self._cancelled(cid):
                return (None, "cancelled", "cancelled", steps_used, tokens_used)
            if self._stale_attempt(cid, attempt):
                return (None, "cancelled", "stale attempt superseded",
                        steps_used, tokens_used)
            if max_steps > 0 and steps_used > max_steps:
                return (None, "step_limit",
                        f"worker exceeded progress bound "
                        f"({steps_used} steps > {max_steps})",
                        steps_used, tokens_used)
            if max_tokens > 0 and tokens_used > max_tokens:
                return (None, "token_limit",
                        f"worker exceeded token bound "
                        f"({tokens_used} tokens > {max_tokens})",
                        steps_used, tokens_used)
            if exc is not None:
                return (exc, "", "", steps_used, tokens_used)
            return (raw, "", "", steps_used, tokens_used)
        steps_used, tokens_used = self._worker_progress(child)
        return (None, error_kind or "cancelled",
                error_detail or "cancelled", steps_used, tokens_used)

    def _stale_attempt(self, child_id: str, attempt: int) -> bool:
        with self._lock:
            current = self._attempts.get(child_id, 0)
        return bool(attempt and current and attempt < current)

    def _recover_abandoned_resources(self) -> dict[str, Any]:
        """Safely reclaim abandoned owned worktrees + leases on startup.

        Only Pedacito-owned, provably inactive worktrees are removed; live
        sessions/processes and unrelated directories are preserved. Orphaned
        worker session leases are released from the scheduler's lease manager
        (and any existing default manager) without touching active sessions."""
        root = getattr(self.parent_ctx, "root", None)
        report: dict[str, Any] = {"worktrees": None, "leases": None}
        if root is None:
            return report
        orphaned_sessions: list[str] = []
        try:
            from . import worktree as worktree_mod
            parent_sid = str(getattr(self.parent_ctx, "session_id", "") or "")
            active = {parent_sid} if parent_sid else set()
            wt_report = worktree_mod.recover_abandoned_worktrees(
                root, active_session_ids=active)
            report["worktrees"] = {
                "removed": list(wt_report.removed),
                "skipped_active": list(wt_report.skipped_active),
                "skipped_dirty": list(wt_report.skipped_dirty),
                "skipped_unsafe": list(wt_report.skipped_unsafe),
                "orphaned_sessions": list(wt_report.orphaned_sessions),
                "removed_branches": list(wt_report.removed_branches),
            }
            orphaned_sessions = list(wt_report.orphaned_sessions)
        except Exception:
            pass
        try:
            from . import leases as leases_mod
            managers: list[Any] = []
            if self.mgr is not None:
                managers.append(self.mgr)
            elif getattr(self.parent_ctx, "model_lease", None) is not None:
                try:
                    managers.append(self._mgr())
                except Exception:
                    pass
            existing_default = getattr(leases_mod, "_default_manager", None)
            if existing_default is not None and all(
                    existing_default is not m for m in managers):
                managers.append(existing_default)
            parent_sid = str(getattr(self.parent_ctx, "session_id", "") or "")
            active_sids = {parent_sid} if parent_sid else set()
            lease_reports = []
            for mgr in managers:
                try:
                    lease_reports.append(leases_mod.reclaim_abandoned_leases(
                        mgr, abandoned_session_ids=orphaned_sessions,
                        active_session_ids=active_sids))
                except Exception as exc:
                    lease_reports.append({
                        "errors": [f"{type(exc).__name__}: {exc}"]})
            report["leases"] = lease_reports
        except Exception:
            pass
        self.recovery_report = report
        return report

    # ------------------------------------------------------------- helpers
    def _mgr(self) -> Any:
        if self.mgr is not None:
            return self.mgr
        from . import leases
        return leases.default_lease_manager()

    def _safe_manager(self) -> Any:
        if self.mgr is not None:
            return self.mgr
        if getattr(self.parent_ctx, "model_lease", None) is not None:
            try:
                return self._mgr()
            except Exception:
                return None
        return None

    def _schedule_parent_info(self) -> dict[str, Any] | None:
        cfg = getattr(self.parent_ctx, "cfg", None)
        if cfg is None:
            return None
        client = getattr(self.parent_ctx, "client", None)
        client_cfg = getattr(client, "cfg", None) if client is not None else None
        src = client_cfg if client_cfg is not None else cfg
        info = {
            "worker_id": "__parent__",
            "role": "parent",
            "profile": str(getattr(src, "active_profile", "")
                           or getattr(cfg, "active_profile", "") or ""),
            "model_id": str(getattr(src, "model", "")
                            or getattr(cfg, "model", "") or ""),
            "base_url": str(getattr(src, "base_url", "")
                            or getattr(cfg, "base_url", "") or ""),
        }
        if not info["model_id"] or not info["base_url"]:
            return None
        try:
            from . import servers as servers_mod
            info["is_hosted"] = not servers_mod.is_local_url(info["base_url"])
        except Exception:
            info["is_hosted"] = False
        try:
            from . import delegation_plan as _dp_mod
            resolved = _dp_mod._worker_info(cfg, info)
            info.update(resolved)
        except Exception:
            pass
        return info

    def _schedule_worker(self, spec: SubagentSpec) -> dict[str, Any]:
        target = self._targets.get(spec.child_id, {})
        return {
            "worker_id": spec.child_id,
            "role": spec.role,
            "profile": target.get("profile") or "",
            "model_id": target.get("model") or "",
            "base_url": target.get("base_url") or "",
            "is_hosted": bool(target.get("is_hosted")),
            "cpu_only": bool(target.get("cpu_only", False)),
            "device": target.get("device") or "",
            "gpu_device": target.get("gpu_device") or "",
        }

    def _plan_hardware_schedule(self, specs: list[SubagentSpec]) -> Any:
        from . import delegation_plan as dp_mod
        cfg = getattr(self.parent_ctx, "cfg", None)
        workers = [self._schedule_worker(s) for s in specs]
        mgr = self._safe_manager()
        telemetry = None
        if mgr is not None:
            try:
                fn = getattr(mgr, "telemetry", None)
                if callable(fn):
                    telemetry = fn()
            except Exception:
                telemetry = None
        decision = dp_mod.plan_hardware_schedule(
            cfg, workers=workers, parent=self._schedule_parent_info(),
            manager=mgr, telemetry=telemetry,
        )
        mode = getattr(cfg, "_local_schedule_mode", "")
        if mode:
            # Reprice every local wave: capacity may have changed since
            # preflight. Never substitute parallelism for a refused choice.
            from dataclasses import replace
            option = decision.option(mode)
            if not option or not option.allowed:
                option = decision.option("sequential_reuse")
            decision = replace(decision, chosen=option, reason=option.reason)
        try:
            self._schedule_decisions.append(decision)
        except Exception:
            pass
        return decision

    # ------------------------------------------- hardware scheduling metrics
    def _record_latency_list(self, bucket: list[float], seconds: Any) -> float:
        try:
            val = float(seconds)
        except (TypeError, ValueError):
            return 0.0
        if val < 0.0 or val != val:
            return 0.0
        bucket.append(val)
        if len(bucket) > 1024:
            del bucket[:-512]
        return val

    def record_load_latency(self, seconds: float, *, model_id: str = "",
                            server_url: str = "", cold: bool = True,
                            verified: bool = True) -> None:
        del model_id, server_url, cold, verified
        self._record_latency_list(self._load_latencies, seconds)

    record_load = record_load_latency

    def record_swap_latency(self, seconds: float, *, from_model: str = "",
                            to_model: str = "", server_url: str = "",
                            verified: bool = True) -> None:
        del from_model, to_model, server_url, verified
        self._record_latency_list(self._swap_latencies, seconds)

    record_swap = record_swap_latency

    def record_queue_wait(self, seconds: float, *, model_id: str = "",
                          server_url: str = "") -> None:
        del model_id, server_url
        self._record_latency_list(self._queue_waits, seconds)

    def record_cancellation(self, kind: str = "cancelled") -> int:
        key = str(kind or "cancelled").strip().lower() or "cancelled"
        with self._lock:
            self._cancellations[key] = self._cancellations.get(key, 0) + 1
            return sum(self._cancellations.values())

    record_cancel = record_cancellation

    def record_foreground_latency(self, seconds: float, *,
                                  responsive: bool | None = None,
                                  source: str = "") -> None:
        del responsive, source
        self._record_latency_list(self._foreground_latencies, seconds)

    record_foreground_probe = record_foreground_latency

    def record_verified_task(self, verified: bool = True,
                             count: int = 1) -> None:
        n = max(0, int(count or 0))
        if n <= 0:
            return
        with self._lock:
            self._tasks_total += n
            if verified:
                self._verified_tasks += n

    record_task = record_verified_task

    def record_headroom(self, **fields: Any) -> None:
        updates = {k: v for k, v in fields.items() if v is not None}
        if updates:
            self._headroom.update(updates)

    def _note_residency(self, event: str, model_id: str, server_url: str,
                        previous: str = "") -> None:
        self._residency_events.append({
            "event": str(event),
            "model_id": str(model_id or ""),
            "server_url": str(server_url or ""),
            "previous_model": str(previous or ""),
            "ts": self._clock(),
        })
        if len(self._residency_events) > 256:
            del self._residency_events[:-128]

    def _sample_headroom(self) -> None:
        cfg = getattr(self.parent_ctx, "cfg", None)
        if cfg is None:
            return
        try:
            from . import leases as leases_mod
            data = leases_mod.measure_hardware_headroom(cfg)
            self.record_headroom(
                vram_total_gb=data.get("vram_total_gb"),
                vram_free_gb=data.get("vram_free_gb"),
                vram_headroom_gb=data.get("vram_headroom_gb"),
                kv_headroom_tokens=data.get("kv_headroom_tokens"),
                kv_headroom_mb=data.get("kv_headroom_mb"),
                requested_context_tokens=data.get("requested_context_tokens"),
                context_window=data.get("context_window"),
                clamped=data.get("clamped"),
                reason=data.get("reason"),
            )
            mgr = self._safe_manager()
            recorder = getattr(mgr, "record_headroom", None)
            if callable(recorder):
                recorder(
                    vram_total_gb=data.get("vram_total_gb"),
                    vram_free_gb=data.get("vram_free_gb"),
                    vram_headroom_gb=data.get("vram_headroom_gb"),
                    kv_headroom_tokens=data.get("kv_headroom_tokens"),
                    kv_headroom_mb=data.get("kv_headroom_mb"),
                    requested_context_tokens=data.get("requested_context_tokens"),
                    context_window=data.get("context_window"),
                    clamped=data.get("clamped"),
                    reason=str(data.get("reason") or ""),
                )
        except Exception:
            return

    def measure_headroom(self, **kwargs: Any) -> dict[str, Any]:
        cfg = getattr(self.parent_ctx, "cfg", None)
        from . import leases as leases_mod
        data = leases_mod.measure_hardware_headroom(cfg, **kwargs)
        self.record_headroom(
            vram_total_gb=data.get("vram_total_gb"),
            vram_free_gb=data.get("vram_free_gb"),
            vram_headroom_gb=data.get("vram_headroom_gb"),
            kv_headroom_tokens=data.get("kv_headroom_tokens"),
            kv_headroom_mb=data.get("kv_headroom_mb"),
            requested_context_tokens=data.get("requested_context_tokens"),
            context_window=data.get("context_window"),
            clamped=data.get("clamped"),
            reason=data.get("reason"),
        )
        return data

    def reset_metrics(self) -> None:
        with self._lock:
            self._load_latencies.clear()
            self._swap_latencies.clear()
            self._queue_waits.clear()
            self._foreground_latencies.clear()
            self._cancellations.clear()
            self._residency_events.clear()
            self._headroom.clear()
            self._verified_tasks = 0
            self._tasks_total = 0
            self._counted_outcomes.clear()
            self._run_started_at = None
            self._run_finished_at = None
            self._schedule_decisions.clear()

    def telemetry(self) -> dict[str, Any]:
        """JSON-safe hardware-aware scheduling telemetry snapshot."""
        from . import leases as leases_mod
        with self._lock:
            load_vals = list(self._load_latencies)
            swap_vals = list(self._swap_latencies)
            queue_vals = list(self._queue_waits)
            fg_vals = list(self._foreground_latencies)
            cancellations = dict(self._cancellations)
            headroom = dict(self._headroom)
            verified = self._verified_tasks
            tasks_total = self._tasks_total
            res_events = list(self._residency_events)
            started = self._run_started_at
            finished = self._run_finished_at
        mgr = self._safe_manager()
        mgr_tel: dict[str, Any] = {}
        if mgr is not None:
            try:
                fn = getattr(mgr, "telemetry", None)
                if callable(fn):
                    got = fn()
                    if isinstance(got, dict):
                        mgr_tel = got
            except Exception:
                mgr_tel = {}
        if mgr_tel:
            # Ensure manager-recorded high-priority waits and queue/cancel/
            # residency data appear even if the scheduler did not own a swap.
            m_cancel = mgr_tel.get("cancellations")
            if isinstance(m_cancel, dict):
                for k, v in (m_cancel.get("by_kind") or {}).items():
                    cancellations[k] = cancellations.get(k, 0) + int(v or 0)
            if not headroom and isinstance(mgr_tel.get("headroom"), dict):
                headroom.update(mgr_tel["headroom"])
            mres = mgr_tel.get("residency")
            if isinstance(mres, dict) and not res_events:
                res_events = list(mres.get("events") or [])
            if not fg_vals:
                fg = mgr_tel.get("foreground")
                if isinstance(fg, dict) and isinstance(fg.get("latency"), dict):
                    if int(fg["latency"].get("count", 0) or 0) > 0:
                        fg_vals = list((mgr_tel.get("samples") or {}).get(
                            "foreground_latency_s") or [])
            if not queue_vals:
                q = mgr_tel.get("queue")
                if isinstance(q, dict) and isinstance(q.get("wait"), dict):
                    if int(q["wait"].get("count", 0) or 0) > 0:
                        queue_vals = list((mgr_tel.get("samples") or {}).get(
                            "queue_wait_s") or [])
            if not load_vals and isinstance(mgr_tel.get("samples"), dict):
                load_vals = list(mgr_tel["samples"].get("load_latency_s") or [])
            if not swap_vals and isinstance(mgr_tel.get("samples"), dict):
                swap_vals = list(mgr_tel["samples"].get("swap_latency_s") or [])
        load_stats = leases_mod._latency_stats(load_vals)
        swap_stats = leases_mod._latency_stats(swap_vals)
        queue_stats = leases_mod._latency_stats(queue_vals)
        fg_stats = leases_mod._latency_stats(fg_vals)
        end = finished if finished is not None else self._clock()
        elapsed = 0.0
        if started is not None:
            try:
                elapsed = max(0.0, float(end) - float(started))
            except (TypeError, ValueError):
                elapsed = 0.0
        denom = max(elapsed, 1e-9)
        verified_rate = (verified / denom * 3600.0) if verified else 0.0
        tasks_rate = (tasks_total / denom * 3600.0) if tasks_total else 0.0
        cancel_total = sum(cancellations.values())
        budget_ms = float(self._foreground_budget_ms or 250.0)
        responsive = (fg_stats["p95_ms"] <= budget_ms) if fg_stats["count"] else True
        resident_map: dict[tuple[str, str], dict[str, str]] = {}
        if isinstance(mgr_tel.get("residency"), dict):
            for row in (mgr_tel["residency"].get("resident") or []):
                if isinstance(row, dict):
                    r = {
                        "server_url": str(row.get("server_url") or ""),
                        "model_id": str(row.get("model_id") or ""),
                    }
                    if r["model_id"]:
                        resident_map[(r["server_url"], r["model_id"])] = r
        # Replay scheduler residency events so evicted models are not reported
        # as still resident.
        for ev in res_events:
            url = str(ev.get("server_url") or "")
            model = str(ev.get("model_id") or "")
            if not model:
                continue
            event = str(ev.get("event") or "")
            if event in ("resident", "reuse"):
                resident_map[(url, model)] = {
                    "server_url": url, "model_id": model}
            elif event == "evicted":
                resident_map.pop((url, model), None)
        resident_entries = list(resident_map.values())
        headroom_out = {
            "vram_total_gb": float(headroom.get("vram_total_gb", 0.0) or 0.0),
            "vram_free_gb": float(headroom.get("vram_free_gb", 0.0) or 0.0),
            "vram_headroom_gb": float(headroom.get("vram_headroom_gb", 0.0) or 0.0),
            "kv_headroom_tokens": int(headroom.get("kv_headroom_tokens", 0) or 0),
            "kv_headroom_mb": float(headroom.get("kv_headroom_mb", 0.0) or 0.0),
            "requested_context_tokens": int(
                headroom.get("requested_context_tokens", 0) or 0),
            "context_window": int(headroom.get("context_window", 0) or 0),
            "clamped": bool(headroom.get("clamped", False)),
            "reason": str(headroom.get("reason") or ""),
        }
        resident_ids: list[str] = []
        for row in resident_entries:
            if row["model_id"] and row["model_id"] not in resident_ids:
                resident_ids.append(row["model_id"])
        schedule_obj = self.hardware_schedule
        schedule_dict = (
            schedule_obj.to_dict() if hasattr(schedule_obj, "to_dict")
            else schedule_obj)
        return {
            "load_latency": load_stats,
            "load_latency_ms": load_stats["avg_ms"],
            "load_latency_s": load_stats["avg_s"],
            "swap_latency": swap_stats,
            "swap_latency_ms": swap_stats["avg_ms"],
            "swap_latency_s": swap_stats["avg_s"],
            "queue": {
                "current_depth": int(
                    ((mgr_tel.get("queue") or {}).get("current_depth", 0)
                     if isinstance(mgr_tel.get("queue"), dict) else 0) or 0),
                "max_depth": int(
                    ((mgr_tel.get("queue") or {}).get("max_depth", 0)
                     if isinstance(mgr_tel.get("queue"), dict) else 0) or 0),
                "count": queue_stats["count"],
                "wait": queue_stats,
                "wait_ms": queue_stats["avg_ms"],
                "max_wait_ms": queue_stats["max_ms"],
                "p95_wait_ms": queue_stats["p95_ms"],
            },
            "queue_depth": int(
                ((mgr_tel.get("queue") or {}).get("current_depth", 0)
                 if isinstance(mgr_tel.get("queue"), dict) else 0) or 0),
            "queue_wait_ms": queue_stats["avg_ms"],
            "vram": {
                "total_gb": headroom_out["vram_total_gb"],
                "free_gb": headroom_out["vram_free_gb"],
                "headroom_gb": headroom_out["vram_headroom_gb"],
            },
            "vram_headroom_gb": headroom_out["vram_headroom_gb"],
            "kv_headroom": {
                "tokens": headroom_out["kv_headroom_tokens"],
                "mb": headroom_out["kv_headroom_mb"],
                "requested_tokens": headroom_out["requested_context_tokens"],
                "context_window": headroom_out["context_window"],
                "clamped": headroom_out["clamped"],
                "reason": headroom_out["reason"],
            },
            "kv_headroom_tokens": headroom_out["kv_headroom_tokens"],
            "kv_headroom_mb": headroom_out["kv_headroom_mb"],
            "headroom": headroom_out,
            "residency": {
                "resident": resident_entries,
                "resident_models": resident_ids,
                "active_count": len(resident_ids),
                "observed_models": list(dict.fromkeys(
                    [str(e.get("model_id") or "") for e in res_events
                     if e.get("model_id")] + resident_ids)),
                "count": len(dict.fromkeys(
                    [str(e.get("model_id") or "") for e in res_events
                     if e.get("model_id")] + resident_ids)),
                "switches": int(
                    ((mgr_tel.get("residency") or {}).get("switches", 0)
                     if isinstance(mgr_tel.get("residency"), dict) else 0) or 0),
                "events": res_events,
            },
            "resident_models": resident_ids,
            "cancellations": {
                "total": cancel_total,
                "by_kind": cancellations,
            },
            "cancelled": cancel_total,
            "foreground": {
                "count": fg_stats["count"],
                "latency": fg_stats,
                "avg_ms": fg_stats["avg_ms"],
                "p95_ms": fg_stats["p95_ms"],
                "max_ms": fg_stats["max_ms"],
                "responsive": responsive,
                "budget_ms": budget_ms,
            },
            "foreground_responsiveness": fg_stats,
            "foreground_responsiveness_ms": fg_stats["p95_ms"],
            "throughput": {
                "verified_tasks": verified,
                "tasks": tasks_total,
                "elapsed_s": round(elapsed, 6),
                "verified_tasks_per_hour": round(verified_rate, 3),
                "tasks_per_hour": round(tasks_rate, 3),
            },
            "verified_tasks": verified,
            "verified_tasks_per_hour": round(verified_rate, 3),
            "schedule": schedule_dict,
            "samples": {
                "load_latency_s": load_vals[-100:],
                "swap_latency_s": swap_vals[-100:],
                "queue_wait_s": queue_vals[-100:],
                "foreground_latency_s": fg_vals[-100:],
            },
        }

    metrics_snapshot = telemetry
    hardware_metrics = telemetry
    hardware_telemetry = telemetry

    def metrics(self) -> dict[str, Any]:
        return self.telemetry()

    @property
    def hardware_plan(self) -> Any:
        return self.hardware_schedule

    @property
    def schedule(self) -> Any:
        return self.hardware_schedule

    @property
    def schedule_plan(self) -> Any:
        return self.hardware_schedule

    @property
    def verified_tasks_per_hour(self) -> float:
        return float(self.telemetry().get("verified_tasks_per_hour", 0.0) or 0.0)

    def _cancelled(self, child_id: str | None = None) -> bool:
        try:
            if self._global_cancel is not None \
                    and bool(self._global_cancel.is_set()):
                return True
        except Exception:
            pass
        try:
            parent_cancel = getattr(self.parent_ctx, "cancel_event", None)
            if parent_cancel is not None and parent_cancel.is_set():
                return True
        except Exception:
            pass
        try:
            cfg = getattr(self.parent_ctx, "cfg", None)
            cfg_cancel = getattr(cfg, "_cancel_event", None) \
                if cfg is not None else None
            if cfg_cancel is not None and cfg_cancel.is_set():
                return True
        except Exception:
            pass
        if child_id is not None:
            return bool(self._cancel_events.get(child_id, threading.Event()).is_set())
        return False

    def _evidence_for(self, spec: SubagentSpec) -> tuple[SubagentOutcome, ...]:
        return tuple(self._outcomes[d] for d in spec.depends_on
                     if self._outcomes.get(d) is not None)

    # ---------------------------------------------------------- cancellation
    def _resolve_child_id_locked(self, child_id: str) -> str:
        """Follow retry aliases to the current child id (caller holds lock)."""
        cid = str(child_id or "")
        seen: set[str] = set()
        while cid in self._retry_aliases and cid not in seen:
            seen.add(cid)
            cid = self._retry_aliases[cid]
        return cid

    def cancel_child(self, child_id: str) -> None:
        """Cancel one worker (W083): its siblings keep their results, and the
        cancelled child's usage is still accounted. A late result from the
        cancelled attempt can never satisfy a gate (W084)."""
        with self._lock:
            cid = self._resolve_child_id_locked(str(child_id or ""))
            self._cancelled_children.add(cid)
            self._attempts[cid] = self._attempts.get(cid, 1) + 1
            ev = self._cancel_events.setdefault(cid, threading.Event())
        ev.set()
        self.record_cancellation("child_cancel")

    def retry_child(self, child_id: str) -> int:
        """Reassign a child: bump its attempt id so a late earlier attempt is
        stale, cancel the current attempt, and return the new attempt id (W084).

        Inside a real ``run_id`` the retry also claims a fresh monotonic
        ``child_id`` so the new ``subagent_start``/``subagent_finished`` pair
        can never collide with the earlier attempt in the same run.  Dependency
        edges are remapped to the new id so graph semantics are preserved.

        WP-91103A: the superseded attempt is closed out with an honest terminal
        ``subagent_finished`` (``status="interrupted"``) before the new
        ``subagent_start``, so a GUI nested subagent card can never keep a
        stale "running" badge or Cancel action after the Retry click."""
        superseded: tuple[str, Any, dict, int] | None = None
        with self._lock:
            cid = self._resolve_child_id_locked(str(child_id or ""))
            old_attempt = self._attempts.get(cid, 1)
            attempt = old_attempt + 1
            ev = self._cancel_events.setdefault(cid, threading.Event())
            if not self.run_id:
                self._attempts[cid] = attempt
                superseded = (cid, self._by_id.get(cid),
                              dict(self._targets.get(cid) or {}), old_attempt)
            else:
                with _RUN_CHILD_ID_LOCK:
                    new_cid = _claim_run_child_id_locked(self.run_id, "")
                if not new_cid or new_cid == cid:
                    new_cid = f"{cid or 'child'}-r{attempt}"
                old_spec = self._by_id.get(cid)
                superseded = (cid, old_spec,
                              dict(self._targets.get(cid) or {}), old_attempt)
                if old_spec is not None:
                    new_specs = []
                    for spec in self.specs:
                        deps = tuple(new_cid if str(d) == cid else str(d)
                                     for d in spec.depends_on)
                        if spec.child_id == cid:
                            new_specs.append(replace(spec, child_id=new_cid,
                                                     depends_on=deps))
                        else:
                            new_specs.append(replace(spec, depends_on=deps))
                    self.specs = new_specs
                    self._by_id = {sp.child_id: sp for sp in self.specs}
                    self._deps = {sp.child_id: sp.depends_on for sp in self.specs}
                    if cid in self._targets:
                        self._targets[new_cid] = self._targets.pop(cid)
                    self._outcomes.pop(cid, None)
                    self._resumed = [new_cid if str(r) == cid else r
                                     for r in self._resumed]
                    self._retry_aliases[cid] = new_cid
                self._cancel_events.pop(cid, None)
                self._attempts[cid] = attempt
                self._attempts[new_cid] = attempt
                self._cancel_events[new_cid] = threading.Event()
        ev.set()
        if superseded is not None:
            self._emit_superseded(*superseded)
        return attempt

    def _emit_superseded(self, child_id: str, spec: Any, target: Any,
                         attempt: int) -> None:
        """Close out a superseded attempt with an honest terminal event.

        WP-91103A: the GUI's nested card for the retried child must flip off
        "running" (and lose its Cancel action) the instant Retry is clicked,
        never waiting for the replacement attempt to report.
        """
        if not getattr(self, "emit_events", False):
            return
        tgt = target if isinstance(target, dict) else {}
        thinking_fields = _thinking_event_fields(tgt.get("child_cfg"))
        try:
            _emit_event(
                self.parent_ctx, "subagent_finished",
                run_id=self.run_id,
                parent_session_id=self.parent_ctx.session_id,
                child_id=str(child_id or ""),
                role=str(getattr(spec, "role", "") or "subagent"),
                attempt_id=int(attempt or 0),
                profile=str(tgt.get("profile") or ""),
                model=str(tgt.get("model") or ""),
                thinking_level=thinking_fields["thinking_level"],
                thinking_effective=thinking_fields["thinking_effective"],
                is_hosted=bool(tgt.get("is_hosted")),
                ok=False,
                status="interrupted",
                error="interrupted by retry",
                interrupted=True,
            )
        except Exception:
            pass

    def cancel_all(self) -> None:
        """Cancel the whole run (the swap sequence's ``finally:`` unwinds)."""
        try:
            if self._global_cancel is not None:
                self._global_cancel.set()
        except Exception:
            pass
        for ev in self._cancel_events.values():
            ev.set()
        try:
            self.commit_authority.fence("cancel_all")
        except Exception:
            pass
        self.record_cancellation("cancel_all")

    # ---------------------------------------------------------------- budget
    def _reserve(self, spec: SubagentSpec) -> Any:
        """Reserve budget for one worker through the shared guard (A1).

        A real :class:`DelegationBudgetGuard` is called with its EXACT
        signature ``reserve(profile_res, input_tokens, max_output_tokens)``
        after resolving the spec to a :class:`ProfileResolution` that preserves
        ``None`` prices for unpriced hosted profiles. A :class:`RunBudgetError`
        is never swallowed here: it propagates to ``_execute_child``, which
        fails the child closed without running it. A ``TypeError`` (from a
        mismatched guard signature) likewise propagates instead of being
        silently ignored.
        """
        bg = self.budget_guard
        if bg is None:
            return None
        target = self._targets[spec.child_id]
        child_cfg = target.get("child_cfg")
        from . import delegation_plan as _dp_mod
        if isinstance(bg, _dp_mod.DelegationBudgetGuard):
            profile_res = _profile_resolution(self.parent_ctx, spec, target)
            est_in = int(getattr(child_cfg, "max_prompt_tokens", 0) or 0)
            max_out = int(getattr(child_cfg, "max_output_tokens", 0) or 0) \
                or int(getattr(child_cfg, "max_tokens_step", 700) or 700)
            return bg.reserve(profile_res, est_in, max_out)
        # Backward-compatible guards / test doubles.
        if hasattr(bg, "reserve_call"):
            max_out = int(getattr(child_cfg, "max_output_tokens", 0) or 0) \
                or int(getattr(child_cfg, "max_tokens_step", 700) or 700)
            prices = {
                "input": float(getattr(child_cfg, "price_input_per_mtok", 0.0) or 0.0),
                "output": float(getattr(child_cfg, "price_output_per_mtok", 0.0) or 0.0),
                "cached": float(getattr(child_cfg, "price_cached_per_mtok", 0.0) or 0.0),
                "cache_write": float(getattr(child_cfg, "price_cache_write_per_mtok", 0.0) or 0.0),
            }
            return bg.reserve_call(0, max_out, prices)
        if hasattr(bg, "reserve"):
            return bg.reserve(spec, target)
        return None

    def _settle(self, reservation: Any, actual_usd: float) -> None:
        if reservation is None or self.budget_guard is None:
            return
        try:
            if hasattr(self.budget_guard, "settle_call"):
                self.budget_guard.settle_call(reservation, actual_usd)
            elif hasattr(self.budget_guard, "settle"):
                self.budget_guard.settle(reservation, actual_usd)
        except Exception:
            pass

    # ------------------------------------------------------------ checkpoint
    def _checkpoint_file(self) -> Path | None:
        return _checkpoint_path(getattr(self.parent_ctx, "root", None),
                                self.run_id, self.checkpoint_dir)

    def _checkpoint_state(self) -> dict[str, Any]:
        completed: dict[str, Any] = {}
        for cid, out in self._outcomes.items():
            if getattr(out, "status", "done") not in ("cancelled", "failed") \
                    and getattr(out, "ok", False):
                completed[cid] = {
                    "role": out.role, "session_id": out.session_id, "ok": True,
                    "digest": out.digest, "attempt_id": out.attempt_id,
                    "worktree_branch": out.worktree_branch,
                    "files_touched": list(out.files_touched),
                }
        return {"run_id": self.run_id, "attempts": dict(self._attempts),
                "completed": completed}

    def _persist_checkpoint(self) -> None:
        path = self._checkpoint_file()
        if path is None:
            return
        write_subagent_checkpoint(path, self._checkpoint_state())

    def _load_checkpoint(self) -> None:
        if not self.run_id:
            return
        path = self._checkpoint_file()
        if path is None:
            return
        state = read_subagent_checkpoint(path)
        if not state:
            return
        completed = state.get("completed") or {}
        attempts = state.get("attempts") or {}
        in_flight = state.get("in_flight") or []
        for cid, rec in completed.items():
            if not isinstance(rec, dict) or cid not in self._by_id:
                continue
            self._outcomes[cid] = SubagentOutcome(
                rec.get("role", self._by_id[cid].role),
                rec.get("session_id", ""), True, rec.get("digest", ""), [],
                worktree_branch=rec.get("worktree_branch", ""),
                child_id=cid, attempt_id=int(rec.get("attempt_id", 0) or 0),
                files_touched=tuple(rec.get("files_touched") or ()),
                status="done")
            self._resumed.append(cid)
        for cid, attempt in attempts.items():
            if cid in self._by_id:
                self._attempts[cid] = max(self._attempts.get(cid, 1),
                                          int(attempt or 1))
        if in_flight:
            self._paused = True
            self._pause_reason = (
                "an in-flight step is ambiguous on resume: "
                + ", ".join(sorted(in_flight)))

    # -------------------------------------------------------------- recording
    def _record(self, child_id: str, outcome: SubagentOutcome) -> None:
        """Record a child outcome, rejecting a stale attempt (W084)."""
        attempt = int(getattr(outcome, "attempt_id", 0) or 0)
        # Verification is derived from the accepted outcome (never a worker's
        # self-reported ``verified=True`` on a failed/conflicted result).
        verified = _is_verified_outcome(outcome)
        if verified != bool(getattr(outcome, "verified", False)):
            outcome = replace(outcome, verified=verified)
        with self._lock:
            cid = self._resolve_child_id_locked(str(child_id or ""))
            current = self._attempts.get(cid, 0)
            if attempt and current and attempt < current:
                return   # a late earlier attempt can never overwrite progress
            if str(getattr(outcome, "child_id", "") or "") != cid:
                outcome = replace(outcome, child_id=cid)
            self._outcomes[cid] = outcome
            key = (str(cid), int(attempt))
            if key not in self._counted_outcomes:
                self._counted_outcomes.add(key)
                self._tasks_total += 1
                if verified:
                    self._verified_tasks += 1
                if str(getattr(outcome, "status", "")).lower() == "cancelled":
                    self._cancellations["outcome_cancelled"] = (
                        self._cancellations.get("outcome_cancelled", 0) + 1)

    def _blocked_outcome(self, spec: SubagentSpec, reason: str) -> SubagentOutcome:
        return SubagentOutcome(spec.role, "", False, "", [], child_id=spec.child_id,
                               status="failed", error=reason)

    def _cancelled_outcome(self, spec: SubagentSpec) -> SubagentOutcome:
        return SubagentOutcome(spec.role, "", False, "", [], child_id=spec.child_id,
                               status="cancelled", error="cancelled")

    # ---------------------------------------------------------------- events
    def _emit_start(self, spec: SubagentSpec, child: session_ctx.SessionContext,
                    attempt: int) -> None:
        if not self.emit_events:
            return
        target = self._targets[spec.child_id]
        thinking_fields = _thinking_event_fields(target.get("child_cfg"))
        _emit(child, self.parent_ctx, "subagent_start",
              run_id=self.run_id,
              parent_session_id=self.parent_ctx.session_id,
              child_id=spec.child_id, role=spec.role, brief=spec.brief,
              profile=target.get("profile") or "",
              model=target.get("model") or "",
              thinking_level=thinking_fields["thinking_level"],
              thinking_effective=thinking_fields["thinking_effective"],
              is_hosted=bool(target.get("is_hosted")),
              evidence_scope=list(spec.evidence_scope),
              attempt_id=attempt, status="running")

    def _emit_finished(self, spec: SubagentSpec,
                       outcome: SubagentOutcome) -> None:
        if not self.emit_events:
            return
        target = self._targets[spec.child_id]
        verification = outcome.verification
        receipt_id = str(getattr(verification, "receipt_id", "") or "")
        verification_ok = bool(getattr(verification, "ok", False)) \
            if verification is not None and not isinstance(verification, dict) \
            else bool(verification.get("ok", False)) \
            if isinstance(verification, dict) else False
        if isinstance(verification, dict):
            receipt_id = str(verification.get("receipt_id") or "")
        worker_report = outcome.worker_report
        claimed_ok = bool(getattr(outcome, "ok", False))
        if isinstance(worker_report, dict):
            claimed_ok = bool(worker_report.get("ok", claimed_ok))
        cost_usd = float(getattr(outcome, "cost_usd", 0.0) or 0.0)
        if cost_usd <= 0.0:
            # Settled cost may only be visible on the shared billing ledger
            # (e.g. a runner that does not echo usage on its outcome). Use the
            # same canonical child id as subagent_step / ledger.by_child.
            try:
                from . import billing as _billing
                ledger = _billing.current_ledger(
                    getattr(self.parent_ctx, "cfg", None))
                if ledger is not None:
                    ident = session_ctx.usage_lineage_identity(
                        getattr(self.parent_ctx, "cfg", None))
                    led = ledger.usage_for_child(
                        str(outcome.child_id or spec.child_id or ""),
                        root_task_id=str(ident.get("root_task_id") or ""),
                    )
                    if led.get("matched"):
                        cost_usd = float(led.get("cost_usd") or 0.0)
            except Exception:
                pass
        thinking_fields = _thinking_event_fields(target.get("child_cfg"))
        _emit_event(self.parent_ctx, "subagent_finished",
                    run_id=self.run_id,
                    parent_session_id=self.parent_ctx.session_id,
                    child_id=spec.child_id, role=spec.role,
                    attempt_id=int(getattr(outcome, "attempt_id", 0) or 0),
                    profile=target.get("profile") or "",
                    model=target.get("model") or "",
                    thinking_level=thinking_fields["thinking_level"],
                    thinking_effective=thinking_fields["thinking_effective"],
                    is_hosted=bool(target.get("is_hosted")),
                    ok=bool(outcome.ok), status=outcome.status,
                    files_touched=list(outcome.files_touched),
                    cost_usd=cost_usd,
                    worktree_branch=outcome.worktree_branch,
                    cross_family=outcome.cross_family,
                    independent_verification=bool(
                        outcome.cross_family and spec.role == "verifier"),
                    worker_reported_ok=claimed_ok,
                    parent_verified=bool(outcome.parent_verified),
                    verification_ok=verification_ok,
                    verification_receipt_id=receipt_id,
                    error=outcome.error,
                    timeout_kind=str(getattr(outcome, "timeout_kind", "") or ""),
                    resume_available=bool(
                        getattr(outcome, "resume_available", False)),
                    resume_hint=str(getattr(outcome, "resume_hint", "") or ""),
                    resume=dict(getattr(outcome, "resume", {}) or {}),
                    conflict_preview=dict(
                        getattr(outcome, "conflict_preview", {}) or {}),
                    digest_preview=(outcome.digest or "")[:200])

    def _emit_swap(self, from_state: str, to_state: str, *, unloaded_model: str = "",
                   loaded_model: str = "", server_url: str = "", kv_saved: bool = False,
                   kv_restored: bool = False, error: str = "") -> None:
        if not self.emit_events:
            return
        _emit_event(self.parent_ctx, "subagent_swap", run_id=self.run_id,
                    parent_session_id=self.parent_ctx.session_id,
                    from_state=from_state, to_state=to_state,
                    unloaded_model=unloaded_model, loaded_model=loaded_model,
                    server_url=server_url, same_server=True,
                    kv_saved=kv_saved, kv_restored=kv_restored, error=error)

    def _emit_conflict(self, spec: SubagentSpec, conflict: Any, branch: str,
                       proposal_path: str, preview: dict | None = None) -> None:
        if not self.emit_events:
            return
        preview = dict(preview or {})
        meta = dict(preview.get("conflict_preview") or {})
        _emit_event(self.parent_ctx, "subagent_conflict", run_id=self.run_id,
                    parent_session_id=self.parent_ctx.session_id,
                    child_id=spec.child_id,
                    conflict_kind=getattr(conflict, "kind", ""),
                    paths=[getattr(conflict, "rel", "")],
                    recoverable_patch_path=proposal_path,
                    worktree_branch=branch,
                    resolution_hint=getattr(conflict, "detail", ""),
                    diff_preview=str(
                        preview.get("diff_preview")
                        or meta.get("diff_preview") or ""),
                    diff_files=list(preview.get("files") or []),
                    conflict_preview=meta or preview,
                    preview_title=str(meta.get("title") or ""),
                    preview_body=str(meta.get("body") or ""))

    def _emit_patchback(self, spec: SubagentSpec, result: Any, files: tuple,
                        staging: Any) -> None:
        """Emit the structured patch-back receipt for a coding worker."""
        if not self.emit_events:
            return
        conflicts = []
        for conflict in getattr(result, "conflicts", ()) or ():
            conflicts.append({
                "kind": getattr(conflict, "kind", ""),
                "path": getattr(conflict, "rel", ""),
                "detail": getattr(conflict, "detail", ""),
            })
        branch = staging if isinstance(staging, str) else str(
            getattr(staging, "branch", "") or "")
        preview = dict(getattr(result, "preview", None) or {})
        _emit_event(self.parent_ctx, "subagent_patchback",
                    run_id=self.run_id,
                    parent_session_id=self.parent_ctx.session_id,
                    child_id=spec.child_id,
                    role=spec.role,
                    action=str(getattr(result, "action", "") or ""),
                    ok=bool(getattr(result, "ok", False)),
                    files_touched=list(files or ()),
                    worktree_branch=branch,
                    proposal_path=str(getattr(result, "proposal_path", "") or ""),
                    conflicts=conflicts,
                    diff_preview=str(
                        getattr(result, "diff_preview", "")
                        or preview.get("diff_preview") or ""),
                    diff_files=list(
                        getattr(result, "diff_files", ()) or
                        preview.get("files") or ()),
                    preview=preview,
                    detail=str(getattr(result, "detail", "") or "")[:300])

    # ---------------------------------------------------------------- runner
    def _call_runner(self, runner: Callable[..., Any],
                     child: session_ctx.SessionContext, spec: SubagentSpec,
                     evidence: Any) -> Any:
        if _runner_accepts_evidence(runner):
            return runner(child, spec, evidence)
        return runner(child, spec)

    # --------------------------------------------------------- child staging
    def _prepare_general_staging(self, spec: SubagentSpec,
                                 child: session_ctx.SessionContext) -> Any:
        if spec.role != "general":
            return None
        root = getattr(self.parent_ctx, "root", None)
        if root is None:
            return None
        from . import subagent_patchback as sp
        with _WORKTREE_OPS_LOCK:
            staging = sp.prepare_staging(
                root, session_id=child.session_id, name=f"sub-{spec.child_id}",
                dirty_policy="carry_over", ephemeral=True)
        child.root = staging.path
        child.worktree = staging.handle
        child.worktree_branch = staging.branch
        try:
            if getattr(child, "cfg", None) is not None:
                child.cfg._root = str(staging.path)
        except Exception:
            pass
        narrowed = _narrow_policy_for_root(self.parent_ctx, spec, staging.path)
        enforced_scope = _effective_evidence_scope(
            spec, getattr(child, "cfg", None))
        if enforced_scope:
            narrowed = _ScopedPolicyEngine(narrowed, enforced_scope,
                                           root=staging.path)
        inherited_write = bool(getattr(
            getattr(child, "cfg", None),
            "_subagent_inherited_workspace_write", False))
        inherited_shell = bool(getattr(
            getattr(child, "cfg", None),
            "_subagent_inherited_workspace_shell", False))
        for engine in (narrowed, getattr(narrowed, "_base", narrowed)):
            try:
                setattr(engine, "_subagent_child_cfg",
                        getattr(child, "cfg", None))
                setattr(engine, "_subagent_inherited_workspace_write",
                        inherited_write)
                setattr(engine, "_subagent_inherited_workspace_shell",
                        inherited_shell)
            except Exception:
                pass
        child.policy = narrowed
        try:
            child.cfg.policy = narrowed
        except Exception:
            pass
        child.idx = _re_root_index(getattr(child, "idx", None), staging.path)
        return staging

    def _patch_back(self, spec: SubagentSpec,
                    child: session_ctx.SessionContext, staging: Any) -> tuple[Any, tuple]:
        from . import subagent_patchback as sp
        diff = sp.extract_child_diff(staging.path, staging.base_content)
        if not diff:
            return None, ()
        cfg = getattr(self.parent_ctx, "cfg", None)
        result = sp.patch_back(
            getattr(self.parent_ctx, "root", None), staging.baseline, diff,
            evidence_scope=_effective_evidence_scope(
                spec, getattr(self.parent_ctx, "cfg", None)),
            policy=getattr(child, "policy", None),
            cfg=cfg,
            review=bool(getattr(cfg, "review", False)),
            child_id=spec.child_id,
        )
        files = tuple(result.applied) if getattr(result, "applied", ()) else ()
        self._emit_patchback(spec, result, files, staging)
        if getattr(result, "action", "") == "conflict":
            for conflict in getattr(result, "conflicts", ()):
                self._emit_conflict(spec, conflict, getattr(staging, "branch", ""),
                                    getattr(result, "proposal_path", ""),
                                    preview=getattr(result, "preview", None))
        return result, files

    def _apply_patch_outcome(self, spec: SubagentSpec, outcome: SubagentOutcome,
                             patch_result: Any, files: tuple) -> SubagentOutcome:
        if patch_result is None:
            return outcome
        action = getattr(patch_result, "action", "")
        if action == "applied":
            return replace(outcome, files_touched=files,
                           patch_result=patch_result, status="done")
        if action == "review":
            return replace(outcome, files_touched=files,
                           patch_result=patch_result, status="review")
        if action == "no-op":
            return outcome
        # conflict / declined: the child ran, but integration failed; the step
        # must not unblock dependents (W081/W082) and must report ok=False so a
        # downstream caller can never misread it as a successful "done".
        return replace(outcome, ok=False, verified=False, files_touched=files,
                       patch_result=patch_result, status="failed",
                       conflict_preview=dict(
                           getattr(patch_result, "preview", None) or {}),
                       error=getattr(patch_result, "detail", "")
                       or "patch-back refused integration")

    # ------------------------------------------------------------ one child
    def _execute_child(self, spec: SubagentSpec,
                       client_override: Any = None) -> SubagentOutcome:
        cid = spec.child_id
        t0 = self._clock()
        if self._cancelled(cid) or self._commit_cancelled():
            outcome = self._cancelled_outcome(spec)
            outcome = replace(outcome, started_at=t0, finished_at=self._clock(),
                              worker_report=_worker_report_snapshot(outcome))
            self._record(cid, outcome)
            self._emit_finished(spec, outcome)
            return outcome
        with self._lock:
            self._attempts[cid] = self._attempts.get(cid, 1)
            attempt = self._attempts[cid]
        target = self._targets.get(cid) or {}
        child = _child_context(self.parent_ctx, spec,
                               client_override=client_override,
                               base_cfg=target.get("child_cfg"))
        child.child_id = cid
        child.attempt_id = attempt
        try:
            if getattr(child, "cfg", None) is not None:
                ident = session_ctx.usage_lineage_identity(child.cfg)
                session_ctx.apply_usage_lineage(
                    child.cfg,
                    session_id=str(child.session_id),
                    child_id=str(cid),
                    role=str(spec.role or "subagent"),
                    actor=str(spec.role or "subagent"),
                    site="subagent",
                    retry_of=(str(ident.get("parent_task_id") or "")
                              if attempt > 1 else ""),
                    attempt_index=int(attempt or 1),
                    root_task_id=str(ident.get("root_task_id") or ""),
                    parent_task_id=str(ident.get("parent_task_id") or ""),
                    campaign_id=str(ident.get("campaign_id") or ""),
                )
        except Exception:
            pass
        child.cancel_event = self._cancel_events[cid]
        child.dependency_evidence = self._evidence_for(spec)
        self._emit_start(spec, child, attempt)
        try:
            reservation = self._reserve(spec)
        except session_ctx.RunBudgetError as exc:
            # Fail closed (A1): an unpriced hosted call or an over-cap worker
            # never runs. Surface the refusal on the child's outcome and record
            # it so dependents stay blocked -- no runner, no model load.
            outcome = SubagentOutcome(
                spec.role, getattr(child, "session_id", ""), False, "", [],
                child_id=cid, attempt_id=attempt, status="failed",
                error=f"budget refused: {exc}"[:300],
                started_at=t0, finished_at=self._clock())
            outcome = replace(outcome,
                              worker_report=_worker_report_snapshot(outcome))
            self._record(cid, outcome)
            self._emit_finished(spec, outcome)
            return outcome
        staging = None
        patch_result = None
        files_touched: tuple[str, ...] = ()
        cost_usd = 0.0
        general_mutex_held = False
        pending = False
        pending_outcome: SubagentOutcome | None = None
        steps_used = 0
        tokens_used = 0
        try:
            if self._cancelled(cid) or self._commit_cancelled():
                outcome = self._cancelled_outcome(spec)
                outcome = replace(outcome,
                                  worker_report=_worker_report_snapshot(outcome))
            else:
                staging = self._prepare_general_staging(spec, child)
                if spec.role == "general" and staging is None \
                        and getattr(self.parent_ctx, "root", None) is not None:
                    self._general_mutex.acquire()
                    general_mutex_held = True
                try:
                    raw, err_kind, err_detail, steps_used, tokens_used = (
                        self._run_bounded_runner(
                            spec, child, self._evidence_for(spec), attempt))
                finally:
                    if general_mutex_held:
                        self._general_mutex.release()
                        general_mutex_held = False
                if err_kind:
                    if err_kind == "cancelled":
                        outcome = self._cancelled_outcome(spec)
                        if err_detail and err_detail != "cancelled":
                            outcome = replace(outcome, error=err_detail)
                    else:
                        outcome = SubagentOutcome(
                            spec.role, getattr(child, "session_id", ""),
                            False, "", [], child_id=cid, attempt_id=attempt,
                            status="failed", error=err_detail)
                        try:
                            self.record_cancellation(f"worker_{err_kind}")
                        except Exception:
                            pass
                    outcome = replace(
                        outcome, steps_used=steps_used,
                        tokens_used=tokens_used,
                        worker_report=_worker_report_snapshot(outcome))
                elif isinstance(raw, BaseException):
                    raise raw
                else:
                    outcome = self._normalize_outcome(spec, child, raw, attempt)
                    outcome = replace(
                        outcome, steps_used=steps_used,
                        tokens_used=tokens_used,
                        worker_report=_worker_report_snapshot(outcome))
                # Cancellation fence BEFORE extracting/staging a patch-back.
                # A bound violation sets the child's stop event to interrupt
                # the runner; it is a failed bound, not an external cancel.
                bound_failed = bool(
                    err_kind and err_kind != "cancelled")
                if not bound_failed and (
                        self._cancelled(cid)
                        or self._stale_attempt(cid, attempt)
                        or self._commit_cancelled()):
                    if self._cancelled(cid) or self._stale_attempt(cid, attempt):
                        cancelled = self._cancelled_outcome(spec)
                    else:
                        cancelled = replace(
                            self._cancelled_outcome(spec),
                            error="cancelled before patch-back")
                    outcome = replace(
                        cancelled, steps_used=steps_used,
                        tokens_used=tokens_used,
                        worker_report=_worker_report_snapshot(outcome))
                if staging is not None and getattr(outcome, "ok", False):
                    from . import subagent_patchback as sp
                    try:
                        diff = sp.extract_child_diff(
                            staging.path, staging.base_content)
                    except Exception as exc:
                        diff = None
                        outcome = replace(
                            outcome, ok=False, status="failed",
                            error=f"{type(exc).__name__}: {exc}"[:300])
                    if diff:
                        cost_usd = float(
                            getattr(outcome, "cost_usd", 0.0) or 0.0)
                        provisional = replace(
                            outcome, child_id=cid, attempt_id=attempt,
                            cost_usd=cost_usd,
                            started_at=getattr(outcome, "started_at", 0.0)
                            or t0,
                            finished_at=self._clock())
                        with self._pending_lock:
                            self._pending_general[cid] = {
                                "spec": spec,
                                "child": child,
                                "outcome": provisional,
                                "diff": diff,
                                "attempt": attempt,
                                "branch": str(
                                    getattr(child, "worktree_branch", "")
                                    or ""),
                                "policy": getattr(child, "policy", None),
                                "started_at": t0,
                            }
                        pending = True
                        pending_outcome = provisional
            if not pending:
                cost_usd = float(getattr(outcome, "cost_usd", 0.0) or 0.0)
        except Exception as exc:
            outcome = SubagentOutcome(
                spec.role, getattr(child, "session_id", ""), False, "", [],
                child_id=cid, attempt_id=attempt, status="failed",
                error=f"{type(exc).__name__}: {exc}"[:300],
                steps_used=steps_used, tokens_used=tokens_used)
            outcome = replace(outcome,
                              worker_report=_worker_report_snapshot(outcome))
            cost_usd = float(getattr(outcome, "cost_usd", 0.0) or 0.0)
        finally:
            self._settle(reservation, cost_usd)
            if staging is not None:
                try:
                    kind = str(getattr(staging, "kind", "") or "")
                    handle = getattr(staging, "handle", None)
                    if kind == "worktree" and handle is not None:
                        # R4-NEW-09: remove the owned temporary
                        # ``pedacito/sub-*`` worktree AND its branch so
                        # completed/no-op/conflicted workers never leak temp
                        # branches. cleanup_staging only removes the worktree.
                        from . import worktree as worktree_mod
                        with _WORKTREE_OPS_LOCK:
                            worktree_mod.remove_session_worktree(
                                handle, force=True, delete_branch=True)
                    else:
                        from . import subagent_patchback as sp
                        with _WORKTREE_OPS_LOCK:
                            sp.cleanup_staging(staging)
                except Exception:
                    try:
                        from . import subagent_patchback as sp
                        sp.cleanup_staging(staging)
                    except Exception:
                        pass
        if pending:
            return pending_outcome if pending_outcome is not None else outcome
        finished = self._clock()
        outcome = replace(outcome, child_id=cid, attempt_id=attempt,
                          cost_usd=cost_usd,
                          files_touched=tuple(files_touched),
                          patch_result=patch_result,
                          started_at=getattr(outcome, "started_at", 0.0) or t0,
                          finished_at=finished)
        if outcome.worker_report is None:
            outcome = replace(outcome,
                              worker_report=_worker_report_snapshot(outcome))
        outcome = self._with_resume_metadata(spec, outcome)
        self._record(cid, outcome)
        self._emit_finished(spec, outcome)
        return outcome

    def _commit_pending_general(self) -> None:
        """Staged fan-in: validate + commit all general workers of a wave."""
        with self._pending_lock:
            if not self._pending_general:
                return
            entries = list(self._pending_general.values())
            self._pending_general.clear()
        order = {s.child_id: i for i, s in enumerate(self.specs)}
        entries.sort(key=lambda e: order.get(e["spec"].child_id, 0))
        from . import subagent_patchback as sp

        submissions = []
        active: list[dict[str, Any]] = []
        for entry in entries:
            spec: SubagentSpec = entry["spec"]
            cid = spec.child_id
            attempt = int(entry.get("attempt", 1) or 1)
            base_outcome: SubagentOutcome = entry["outcome"]
            if self._cancelled(cid) or self._stale_attempt(cid, attempt) \
                    or self._commit_cancelled():
                cancelled = self._cancelled_outcome(spec)
                outcome = replace(
                    cancelled, cost_usd=base_outcome.cost_usd,
                    files_touched=(), patch_result=None,
                    started_at=base_outcome.started_at,
                    finished_at=self._clock(),
                    steps_used=base_outcome.steps_used,
                    tokens_used=base_outcome.tokens_used,
                    worker_report=base_outcome.worker_report
                    or _worker_report_snapshot(base_outcome),
                    verification=None, parent_verified=False)
                self._record(cid, outcome)
                self._emit_finished(spec, outcome)
                continue
            submissions.append(sp.CombinedSubmission(
                child_id=cid,
                diff=entry["diff"],
                evidence_scope=_effective_evidence_scope(spec),
                policy=entry.get("policy"),
                worktree_branch=str(entry.get("branch", "") or ""),
                attempt_id=attempt,
            ))
            active.append(entry)

        if not submissions:
            return
        attempts = {entry["spec"].child_id: int(entry.get("attempt", 1) or 1)
                    for entry in active}

        def _batch_cancelled() -> bool:
            if self._commit_cancelled():
                return True
            for cid, attempt in attempts.items():
                if self._cancelled(cid) or self._stale_attempt(cid, attempt):
                    return True
            return False

        try:
            with _WORKTREE_OPS_LOCK:
                result = self.commit_authority.commit(
                    submissions, extra_cancelled=_batch_cancelled)
            commit_error = ""
        except Exception as exc:
            result = None
            commit_error = f"{type(exc).__name__}: {exc}"[:300]

        for entry in active:
            spec: SubagentSpec = entry["spec"]
            cid = spec.child_id
            base_outcome: SubagentOutcome = entry["outcome"]
            branch = str(entry.get("branch", "") or "")
            patch_result = None
            if result is not None:
                patch_result = (getattr(result, "per_child", {}) or {}).get(cid)
            if patch_result is None:
                patch_result = sp.PatchBackResult(
                    False, "conflict", (), (),
                    detail=commit_error or "fan-in commit produced no result")
            action = str(getattr(patch_result, "action", "") or "")
            files = tuple(getattr(patch_result, "applied", ()) or ())
            verification = getattr(result, "verification", None) \
                if result is not None else None
            if action == "declined":
                outcome = replace(
                    self._cancelled_outcome(spec),
                    cost_usd=base_outcome.cost_usd,
                    files_touched=(), patch_result=None,
                    started_at=base_outcome.started_at,
                    finished_at=self._clock(),
                    steps_used=base_outcome.steps_used,
                    tokens_used=base_outcome.tokens_used,
                    worker_report=base_outcome.worker_report
                    or _worker_report_snapshot(base_outcome),
                    verification=verification, parent_verified=False)
                self._record(cid, outcome)
                self._emit_finished(spec, outcome)
                continue
            outcome = self._apply_patch_outcome(
                spec, base_outcome, patch_result, files)
            parent_ok = bool(
                action in ("applied", "review")
                and getattr(verification, "ok", False))
            outcome = replace(
                outcome, verification=verification,
                parent_verified=parent_ok,
                worker_report=base_outcome.worker_report
                or _worker_report_snapshot(base_outcome))
            # Cancellation may have raced the just-finished commit: never emit
            # a contradictory happy "done" event after a cancel arrived.
            if (self._cancelled(cid) or self._stale_attempt(
                    cid, int(entry.get("attempt", 1) or 1))) \
                    and action in ("applied", "review"):
                outcome = replace(
                    outcome, ok=False, status="cancelled",
                    error=str(getattr(outcome, "error", "") or "cancelled"))
            self._emit_patchback(spec, patch_result, files, branch)
            if action == "conflict":
                for conflict in getattr(patch_result, "conflicts", ()) or ():
                    self._emit_conflict(
                        spec, conflict, branch,
                        getattr(patch_result, "proposal_path", ""),
                        preview=getattr(patch_result, "preview", None))
            finished = self._clock()
            outcome = replace(
                outcome, child_id=cid,
                attempt_id=int(entry.get("attempt", 1) or 1),
                cost_usd=base_outcome.cost_usd,
                files_touched=tuple(files), patch_result=patch_result,
                started_at=base_outcome.started_at, finished_at=finished)
            self._record(cid, outcome)
            self._emit_finished(spec, outcome)

    def _normalize_outcome(self, spec: SubagentSpec,
                           child: session_ctx.SessionContext, raw: Any,
                           attempt: int) -> SubagentOutcome:
        if raw is None:
            return SubagentOutcome(spec.role, child.session_id, False, "", [],
                                   error="runner returned None")
        if not isinstance(raw, SubagentOutcome):
            return SubagentOutcome(spec.role, child.session_id, True,
                                   str(raw), [])
        outcome = raw
        if spec.role == "verifier":
            outcome = _with_verifier_family(child, self.parent_ctx, spec, outcome)
        branch = getattr(child, "worktree_branch", "") or ""
        return replace(
            outcome,
            role=outcome.role or spec.role,
            session_id=outcome.session_id or child.session_id,
            child_id=spec.child_id,
            attempt_id=attempt,
            worktree_branch=outcome.worktree_branch or branch,
        )

    # ---------------------------------------------------------- local batch
    def _parent_model_key(self) -> Any:
        client = getattr(self.parent_ctx, "client", None)
        client_cfg = getattr(client, "cfg", None)
        if client_cfg is None:
            return None
        url = str(getattr(client_cfg, "base_url", "") or "")
        model = str(getattr(client_cfg, "model", "") or "")
        if not url or not model:
            return None
        try:
            from .llm import _is_local_server
            if not _is_local_server(client_cfg):
                return None
        except Exception:
            return None
        from . import leases
        return leases.ModelKey(leases.canonical_device_url(url), model)

    def _group_local_specs(self, local: list[SubagentSpec]) -> list[list[SubagentSpec]]:
        parent_key = self._parent_model_key()
        order: list[Any] = []
        groups: dict[Any, list[SubagentSpec]] = {}
        for spec in local:
            key = _model_key(self._targets[spec.child_id])
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(spec)
        # 0-swap first: specs matching the orchestrator's already-loaded model.
        if parent_key is not None and parent_key in groups:
            order.remove(parent_key)
            order.insert(0, parent_key)
        return [groups[k] for k in order]

    def _make_child_client(self, spec: SubagentSpec, target: dict[str, Any]) -> Any:
        child_cfg = target.get("child_cfg")
        model_id = str(target.get("model") or "")
        server_url = str(target.get("base_url") or "")
        t0 = self._clock()
        if self.client_factory is not None:
            client = self.client_factory(child_cfg, spec)
        else:
            from .llm import LLMClient
            client = LLMClient(child_cfg)
            check = getattr(client, "check", None)
            if callable(check):
                check(warn=False)
            warmup = getattr(client, "warmup", None)
            if callable(warmup):
                warmup()
        try:
            latency = max(0.0, float(self._clock()) - float(t0))
        except Exception:
            latency = 0.0
        self.record_load_latency(latency, model_id=model_id,
                                 server_url=server_url)
        mgr = self._safe_manager()
        record = getattr(mgr, "record_load_latency", None)
        if callable(record):
            try:
                record(latency, model_id=model_id, server_url=server_url)
            except Exception:
                pass
        try:
            setattr(client, "_pdc_load_latency_s", latency)
        except Exception:
            pass
        return client

    def _unload_model(self, client: Any) -> dict[str, Any]:
        from .llm.diagnostics import verified_unload_model
        t0 = self._clock()
        result = verified_unload_model(
            client, cancel_event=self._global_cancel,
            verify_eviction=self.verify_eviction, reason="model_swap")
        try:
            latency = max(0.0, float(self._clock()) - float(t0))
            if isinstance(result, dict):
                result = dict(result)
                result.setdefault("unload_latency_s", latency)
        except Exception:
            pass
        return result

    def _kv_persist_enabled(self) -> bool:
        cfg = getattr(self.parent_ctx, "cfg", None)
        return bool(getattr(cfg, "kv_cache_persist", False)) if cfg is not None else False

    def _parent_messages(self) -> list[dict] | None:
        """The parent's last active prefix messages (for the real LH3 slot
        save/restore hooks), resolved through the parent agent's back-reference
        on ``cfg._agent`` (set by ``Agent`` at construction). ``None`` when no
        live agent/messages are reachable."""
        cfg = getattr(self.parent_ctx, "cfg", None)
        agent = getattr(cfg, "_agent", None) if cfg is not None else None
        msgs = getattr(agent, "_messages", None)
        return msgs if isinstance(msgs, list) else None

    def _kv_save(self, client: Any) -> bool:
        if not self._kv_persist_enabled():
            return False
        # The REAL LLMClient hook is `_slot_cache_save(messages)`; the public
        # `save_slot_cache()` name exists only on test doubles (E2E rig).
        save = getattr(client, "_slot_cache_save", None)
        if callable(save):
            try:
                ok = bool(save(self._parent_messages()))
                if ok:
                    self._kv_saved = True
                return ok
            except Exception:
                return False
        save = getattr(client, "save_slot_cache", None)
        if not callable(save):
            return False
        try:
            ok = bool(save())
            if ok:
                self._kv_saved = True
            return ok
        except Exception:
            return False

    def _kv_restore(self, client: Any) -> bool:
        if not self._kv_persist_enabled():
            return False
        restore = getattr(client, "_slot_cache_restore", None)
        if callable(restore):
            try:
                ok = bool(restore(self._parent_messages()))
                if ok:
                    self._kv_restored = True
                return ok
            except Exception:
                return False
        restore = getattr(client, "restore_slot_cache", None)
        if not callable(restore):
            return False
        try:
            ok = bool(restore())
            if ok:
                self._kv_restored = True
            return ok
        except Exception:
            return False

    def _run_local_batch(self, local: list[SubagentSpec]) -> None:
        groups = self._group_local_specs(local)
        parent_lease = getattr(self.parent_ctx, "model_lease", None)
        parent_client = getattr(self.parent_ctx, "client", None)
        parent_key = self._parent_model_key()
        child_lease = None
        pending_unload_s = 0.0
        previous_model = ""
        try:
            for g_idx, group in enumerate(groups):
                if self._cancelled():
                    break
                target0 = self._targets[group[0].child_id]
                key = _model_key(target0)
                same_as_parent = (parent_key is not None and key == parent_key
                                  and self._ticket is None)
                if same_as_parent and parent_client is not None:
                    # 0 swaps: reuse the already-loaded parent model.
                    self._note_residency("reuse", key.model_id,
                                         key.server_url,
                                         previous=previous_model)
                    previous_model = key.model_id
                    for spec in group:
                        if self._cancelled(spec.child_id):
                            self._record(spec.child_id, self._cancelled_outcome(spec))
                            continue
                        self._execute_child(spec, client_override=parent_client)
                    continue

                # Suspend the parent ONCE (kept open across waves so the model
                # swaps group-by-group without re-suspending/re-reloading).
                if self._ticket is None and parent_lease is not None:
                    self._emit_swap("ACTIVE", "SUSPENDING_PARENT",
                                    unloaded_model=parent_key.model_id if parent_key else "",
                                    server_url=parent_key.server_url if parent_key else "")
                    self._ticket = self._mgr().suspend_for_handoff(
                        parent_lease, key, cancel_event=self._global_cancel,
                        timeout_s=300.0)
                    if self._cancelled():
                        break
                    kv_saved = self._kv_save(parent_client)
                    if parent_client is not None:
                        unload = self._unload_model(parent_client)
                        if not unload.get("ok"):
                            err = str(unload.get("error") or "parent unload vetoed")[:240]
                            self._emit_swap(
                                "SUSPENDING_PARENT", "ACTIVE",
                                unloaded_model=parent_key.model_id if parent_key else "",
                                server_url=parent_key.server_url if parent_key else "",
                                kv_saved=kv_saved, error=err)
                            for rem_group in groups[g_idx:]:
                                for spec in rem_group:
                                    if self._outcomes.get(spec.child_id) is None:
                                        self._record(spec.child_id, SubagentOutcome(
                                            spec.role, "", False, "", [],
                                            child_id=spec.child_id,
                                            status="failed",
                                            error=f"parent unload refused: {err}"))
                            break
                        unload_s = float(unload.get("unload_latency_s", 0.0) or 0.0)
                        pending_unload_s = max(pending_unload_s, unload_s)
                        self._note_residency(
                            "evicted", parent_key.model_id, parent_key.server_url,
                            previous=previous_model or parent_key.model_id)
                        previous_model = parent_key.model_id
                        self._emit_swap(
                            "SUSPENDING_PARENT", "PARENT_UNLOADED",
                            unloaded_model=str(unload.get("model") or ""),
                            server_url=key.server_url, kv_saved=kv_saved)
                    if self._cancelled():
                        break

                try:
                    child_lease = self._acquire_child_lease(self._ticket, key,
                                                            group[0].child_id)
                    if self._cancelled():
                        break
                    load_t0 = self._clock()
                    if self.client_factory is None:
                        current_child_client = None
                    else:
                        current_child_client = self._make_child_client(
                            group[0], self._targets[group[0].child_id])
                    load_s = max(0.0, float(self._clock()) - float(load_t0))
                except BaseException as exc:
                    # Child model failed to load: surface a recoverable failure
                    # for every child in the group, then reload the parent cleanly
                    # (the caller's ``finally`` reclaims the reserved lease).
                    if child_lease is not None:
                        try:
                            child_lease.release()
                        except Exception:
                            pass
                        child_lease = None
                    err = f"{type(exc).__name__}: {exc}"[:300]
                    for spec in group:
                        if self._outcomes.get(spec.child_id) is None:
                            self._record(spec.child_id, SubagentOutcome(
                                spec.role, "", False, "", [], child_id=spec.child_id,
                                status="failed",
                                error=f"child model load failed: {err}"))
                    break
                swap_s = pending_unload_s + load_s
                if key.model_id != previous_model or pending_unload_s > 0.0:
                    self.record_swap_latency(
                        swap_s, from_model=previous_model,
                        to_model=key.model_id, server_url=key.server_url)
                    mgr = self._safe_manager()
                    rec = getattr(mgr, "record_swap_latency", None)
                    if callable(rec):
                        try:
                            rec(swap_s, from_model=previous_model,
                                to_model=key.model_id,
                                server_url=key.server_url)
                        except Exception:
                            pass
                pending_unload_s = 0.0
                prev_for_note = previous_model
                previous_model = key.model_id
                self._note_residency("resident", key.model_id, key.server_url,
                                     previous=prev_for_note)
                self._emit_swap("PARENT_UNLOADED", "CHILD_BATCH_RUNNING",
                                loaded_model=key.model_id, server_url=key.server_url)
                for spec in group:
                    if self._cancelled(spec.child_id):
                        self._record(spec.child_id, self._cancelled_outcome(spec))
                        continue
                    self._execute_child(spec, client_override=current_child_client)
                self._emit_swap("CHILD_BATCH_RUNNING", "CHILD_UNLOADED",
                                unloaded_model=key.model_id, server_url=key.server_url)
                if current_child_client is not None:
                    try:
                        unload_res = self._unload_model(current_child_client)
                        pending_unload_s = float(
                            (unload_res or {}).get("unload_latency_s", 0.0) or 0.0)
                    except Exception:
                        if not self._cancelled():
                            raise
                self._note_residency("evicted", key.model_id, key.server_url,
                                     previous=previous_model)
                if child_lease is not None:
                    child_lease.release()
                    child_lease = None
        except BaseException:
            if child_lease is not None:
                try:
                    child_lease.release()
                except Exception:
                    pass
                child_lease = None
            raise

    def _finish_local(self) -> None:
        """Reclaim the parent's reserved lease and reload the parent ONCE, after
        every local group across all waves has run (never idle the GPU).

        On parent reload failure, preserves all completed child results, releases
        the lease cleanly, records ``FAILED_RELOAD_RECOVERABLE`` (never falling
        back to hosted), and allows ``retry_parent_reload()`` to retry reload
        alone.
        """
        ticket = self._ticket
        self._ticket = None
        if ticket is None:
            return
        parent_key = self._parent_model_key()
        parent_model = parent_key.model_id if parent_key else ""
        parent_url = parent_key.server_url if parent_key else ""
        resumed = None
        if self._cancelled():
            try:
                ticket.abort()
            except Exception:
                pass
            try:
                setattr(self.parent_ctx, "model_lease", None)
            except Exception:
                pass
            self._emit_swap("CHILD_UNLOADED", "CANCELLED",
                            unloaded_model=parent_model, server_url=parent_url)
            return

        self._emit_swap("CHILD_UNLOADED", "RELOADING_PARENT",
                        loaded_model=parent_model, server_url=parent_url)
        try:
            resumed = ticket.resume_parent(
                cancel_event=self._global_cancel, timeout_s=300.0)
            try:
                setattr(self.parent_ctx, "model_lease", resumed)
            except Exception:
                pass
            self._reload_parent()
            kv_restored = self._kv_restore(getattr(self.parent_ctx, "client", None))
            self.parent_reload_failed = False
            self.parent_reload_error = ""
            self._note_residency("resident", parent_model, parent_url)
            self._emit_swap("RELOADING_PARENT", "ACTIVE",
                            loaded_model=parent_model, server_url=parent_url,
                            kv_restored=kv_restored)
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"[:300]
            self.parent_reload_failed = True
            self.parent_reload_error = err
            if resumed is not None:
                try:
                    resumed.release()
                except Exception:
                    pass
            try:
                setattr(self.parent_ctx, "model_lease", None)
            except Exception:
                pass
            self._emit_swap("RELOADING_PARENT", "FAILED_RELOAD_RECOVERABLE",
                            loaded_model=parent_model, server_url=parent_url,
                            error=err)

    def retry_parent_reload(self) -> bool:
        """Retry ONLY parent reload after ``FAILED_RELOAD_RECOVERABLE``.

        Never re-runs completed children and never falls back to hosted models.
        """
        parent_key = self._parent_model_key()
        parent_model = parent_key.model_id if parent_key else ""
        parent_url = parent_key.server_url if parent_key else ""
        lease = getattr(self.parent_ctx, "model_lease", None)
        acquired_here = False
        try:
            if lease is None and parent_key is not None:
                cfg = getattr(self.parent_ctx, "cfg", None)
                lease = self._mgr().acquire(
                    self.parent_ctx.session_id,
                    parent_key.server_url,
                    parent_key.model_id,
                    cfg=cfg,
                    cancel_event=self._global_cancel,
                    timeout_s=300.0,
                )
                acquired_here = True
                setattr(self.parent_ctx, "model_lease", lease)
            self._reload_parent()
            kv_restored = self._kv_restore(getattr(self.parent_ctx, "client", None))
            self.parent_reload_failed = False
            self.parent_reload_error = ""
            self._note_residency("resident", parent_model, parent_url)
            if self.run_result is not None:
                self.run_result.parent_reload_failed = False
                self.run_result.parent_reload_error = ""
            self._emit_swap("FAILED_RELOAD_RECOVERABLE", "ACTIVE",
                            loaded_model=parent_model, server_url=parent_url,
                            kv_restored=kv_restored)
            return True
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"[:300]
            self.parent_reload_failed = True
            self.parent_reload_error = err
            if acquired_here and lease is not None:
                try:
                    lease.release()
                except Exception:
                    pass
                try:
                    setattr(self.parent_ctx, "model_lease", None)
                except Exception:
                    pass
            self._emit_swap("FAILED_RELOAD_RECOVERABLE", "FAILED_RELOAD_RECOVERABLE",
                            loaded_model=parent_model, server_url=parent_url,
                            error=err)
            return False

    def _acquire_child_lease(self, ticket: Any, key: Any, child_id: str) -> Any:
        target = self._targets.get(child_id, {})
        t0 = self._clock()
        try:
            if ticket is not None:
                handle = ticket.acquire_child(
                    child_id, key, cfg=target.get("child_cfg"),
                    cancel_event=self._global_cancel, timeout_s=300.0)
            else:
                handle = self._mgr().acquire(
                    child_id, key.server_url, key.model_id,
                    cfg=target.get("child_cfg"),
                    cancel_event=self._global_cancel, timeout_s=300.0)
        except RuntimeError:
            self.record_cancellation("lease_cancelled")
            raise
        try:
            wait = max(0.0, float(self._clock()) - float(t0))
        except Exception:
            wait = 0.0
        self.record_queue_wait(wait, model_id=key.model_id,
                               server_url=key.server_url)
        return handle

    def _reload_parent(self) -> None:
        client = getattr(self.parent_ctx, "client", None)
        if client is None:
            return
        t0 = self._clock()
        warmup = getattr(client, "warmup", None)
        if callable(warmup):
            warmup()
        try:
            self.record_swap_latency(
                max(0.0, float(self._clock()) - float(t0)),
                from_model="child", to_model=str(
                    getattr(getattr(client, "cfg", None), "model", "") or ""),
                server_url=str(getattr(getattr(client, "cfg", None),
                                      "base_url", "") or ""))
        except Exception:
            pass

    def _run_independent_lane(self, lane_specs: list[SubagentSpec]) -> None:
        """Execute one worker lane on its own independent GPU/LAN/CPU pool.

        Used only for real parallel inference with verified independent
        capacity; never suspends the parent's lease because the lane's pool is
        disjoint from the parent's pool/device.
        """
        if not lane_specs:
            return
        parent_client = getattr(self.parent_ctx, "client", None)
        parent_key = self._parent_model_key()
        capacity_residents: set[Any] = set()
        cap = getattr(self, "capacity", None)
        if cap is not None:
            try:
                from . import leases as leases_mod
                for url, model in getattr(cap, "resident_models", ()) or ():
                    capacity_residents.add(leases_mod.ModelKey(
                        leases_mod.canonical_device_url(str(url)), str(model)))
            except Exception:
                capacity_residents = set()
        if parent_key is not None:
            capacity_residents.add(parent_key)
        # Group by model within the lane to reduce swaps.
        groups: list[tuple[Any, list[SubagentSpec]]] = []
        for spec in lane_specs:
            key = _model_key(self._targets[spec.child_id])
            for existing_key, items in groups:
                if existing_key == key:
                    items.append(spec)
                    break
            else:
                groups.append((key, [spec]))
        if parent_key is not None:
            for idx, (key, items) in enumerate(groups):
                if key == parent_key and idx > 0:
                    groups.insert(0, groups.pop(idx))
                    break
        for key, group in groups:
            if self._cancelled():
                for spec in group:
                    if self._outcomes.get(spec.child_id) is None:
                        self._record(spec.child_id,
                                     self._cancelled_outcome(spec))
                continue
            same_as_parent = (parent_key is not None and key == parent_key
                              and parent_client is not None)
            if same_as_parent:
                self._note_residency("reuse", key.model_id, key.server_url)
                for spec in group:
                    if self._cancelled(spec.child_id):
                        self._record(spec.child_id,
                                     self._cancelled_outcome(spec))
                        continue
                    self._execute_child(spec, client_override=parent_client)
                continue
            child_lease = None
            current_client = None
            load_t0 = self._clock()
            try:
                child_lease = self._acquire_child_lease(
                    None, key, group[0].child_id)
                if self._cancelled():
                    for spec in group:
                        if self._outcomes.get(spec.child_id) is None:
                            self._record(spec.child_id,
                                         self._cancelled_outcome(spec))
                    continue
                if self.client_factory is None:
                    current_client = None
                else:
                    current_client = self._make_child_client(
                        group[0], self._targets[group[0].child_id])
                load_s = max(0.0, float(self._clock()) - float(load_t0))
                if key not in capacity_residents:
                    self.record_swap_latency(
                        load_s, to_model=key.model_id,
                        server_url=key.server_url)
                self._note_residency("resident", key.model_id, key.server_url)
                for spec in group:
                    if self._cancelled(spec.child_id):
                        self._record(spec.child_id,
                                     self._cancelled_outcome(spec))
                        continue
                    self._execute_child(spec, client_override=current_client)
                if current_client is not None and key not in capacity_residents:
                    try:
                        self._unload_model(current_client)
                    except Exception:
                        if not self._cancelled():
                            raise
                    self._note_residency("evicted", key.model_id,
                                         key.server_url)
            except Exception as exc:
                err = f"{type(exc).__name__}: {exc}"[:300]
                for spec in group:
                    if self._outcomes.get(spec.child_id) is None:
                        self._record(spec.child_id, SubagentOutcome(
                            spec.role, "", False, "", [],
                            child_id=spec.child_id, status="failed",
                            error=f"independent lane failed: {err}"))
            finally:
                if child_lease is not None:
                    try:
                        child_lease.release()
                    except Exception:
                        pass

    def _run_parallel_local(self, local: list[SubagentSpec],
                            decision: Any) -> None:
        """Dispatch independent local lanes concurrently (verified capacity)."""
        by_id = {s.child_id: s for s in local}
        lanes: list[list[SubagentSpec]] = []
        covered: set[str] = set()
        for lane_ids in (getattr(decision, "lanes", ()) or ()):
            lane: list[SubagentSpec] = []
            for cid in lane_ids:
                spec = by_id.get(str(cid))
                if spec is not None and spec.child_id not in covered:
                    lane.append(spec)
                    covered.add(spec.child_id)
            if lane:
                lanes.append(lane)
        leftovers = [s for s in local if s.child_id not in covered]
        if len(lanes) < 2:
            self._run_local_batch(local)
            return
        from .session_ctx import ContextThreadPoolExecutor
        max_w = max(1, min(self.max_workers, len(lanes)))
        executor = ContextThreadPoolExecutor(max_workers=max_w)
        futures = [executor.submit(self._run_independent_lane, lane)
                   for lane in lanes]
        try:
            for f in futures:
                try:
                    f.result()
                except Exception:
                    pass
        finally:
            executor.shutdown(wait=True)
        if leftovers:
            self._run_local_batch(leftovers)

    def _swapping(self) -> bool:
        """Whether the single-GPU swapper is active: only when the parent holds
        a model lease to hand off. Without one, every spec runs on the shared
        pool (backward compatible; no GPU orchestration)."""
        return getattr(self.parent_ctx, "model_lease", None) is not None

    def _local_conflicts_with_parent(self, local: list[SubagentSpec]) -> bool:
        """True when a local worker needs the parent's occupied pool/device.

        Such a worker requires the serialized single-GPU handoff (parent
        suspend/unload/reload); running it beside the parent would deadlock
        the lease manager or thrash the same GPU.
        """
        parent_key = self._parent_model_key()
        if parent_key is None:
            return False
        cfg = getattr(self.parent_ctx, "cfg", None)
        mgr = self._safe_manager()
        parent_pool = ""
        if mgr is not None and hasattr(mgr, "_pool_key"):
            try:
                parent_pool = str(mgr._pool_key(
                    parent_key.server_url, cfg,
                    model_id=parent_key.model_id))
            except Exception:
                parent_pool = ""
        for spec in local:
            target = self._targets[spec.child_id]
            key = _model_key(target)
            if key == parent_key:
                continue
            if mgr is not None and hasattr(mgr, "_pool_key"):
                try:
                    child_pool = str(mgr._pool_key(
                        key.server_url, cfg, model_id=key.model_id))
                    if child_pool and child_pool == parent_pool:
                        return True
                except Exception:
                    pass
            if key.server_url == parent_key.server_url:
                return True
        return False

    # -------------------------------------------------------------- waves
    def _run_wave(self, specs: list[SubagentSpec]) -> None:
        wave_start = self._clock()
        swapping = self._swapping()
        cfg = getattr(self.parent_ctx, "cfg", None)
        try:
            from . import delegation_plan as _dp_mod
            allow_hosted = bool(_dp_mod.hosted_delegation_allowed(cfg))
        except Exception:
            allow_hosted = bool(getattr(cfg, "auto_route_allow_hosted", False)) \
                and not bool(getattr(cfg, "local_only", False))
        hosted = [s for s in specs if self._targets[s.child_id]["is_hosted"]]
        # A2 / WP-9109 item 2: never silently delegate to a hosted API when
        # auto_route_allow_hosted is false or local_only is active.
        refused = [s for s in hosted if not allow_hosted]
        hosted = [s for s in hosted if allow_hosted]
        for s in refused:
            self._record(s.child_id, SubagentOutcome(
                s.role, "", False, "", [], child_id=s.child_id,
                status="failed",
                error="hosted delegation refused "
                      "(auto_route_allow_hosted=false or local_only)"))

        def _uses_local(s: SubagentSpec) -> bool:
            target = self._targets[s.child_id]
            if not target.get("model") or target.get("is_hosted"):
                return False
            if swapping or target.get("cpu_only") or target.get("gpu_device") \
                    or target.get("device") or target.get("profile"):
                return True
            if cfg is not None:
                if getattr(cfg, "gpu_devices", None):
                    return True
                try:
                    from . import delegation_plan as _dp_mod
                    if _dp_mod._cfg_cpu_only_local(cfg):
                        return True
                except Exception:
                    pass
            return False

        local = [s for s in specs if _uses_local(s)]
        handled = set(hosted) | set(local) | set(refused)
        unresolved = [s for s in specs if s not in handled]
        plain = hosted + unresolved
        decision = None
        if local:
            try:
                decision = self._plan_hardware_schedule(local)
                self.hardware_schedule = decision
                self.capacity = getattr(decision, "capacity", self.capacity)
            except Exception:
                decision = None
        # Measure scheduling responsiveness (control-path overhead only, NOT
        # the worker's own inference wall time).
        try:
            self.record_foreground_latency(
                max(0.0, float(self._clock()) - float(wave_start)),
                source="wave_dispatch")
        except Exception:
            pass
        # Hosted + unresolved run concurrently on non-GPU threads while the
        # local batch serializes below; every child in the wave completes
        # before this returns, so the dependency loop can advance.
        from .session_ctx import ContextThreadPoolExecutor
        executor = None
        futures = []
        if plain:
            executor = ContextThreadPoolExecutor(
                max_workers=min(self.max_workers, len(plain)))
            futures = [executor.submit(self._execute_child, s) for s in plain]
        try:
            if local:
                use_parallel = bool(
                    decision is not None
                    and getattr(decision, "parallel", False)
                    and getattr(getattr(decision, "capacity", None),
                                "can_parallel", False)
                    and len(getattr(decision, "lanes", ()) or ()) >= 2
                    and len(getattr(decision, "lanes", ()) or ()) <= self.max_workers
                    and self.max_workers >= 2
                    and not self._local_conflicts_with_parent(local))
                if use_parallel:
                    self._run_parallel_local(local, decision)
                else:
                    self._run_local_batch(local)
        finally:
            for f in futures:
                try:
                    f.result()
                except Exception:
                    pass
            if executor is not None:
                executor.shutdown(wait=True)
        # Staged fan-in: all general workers in this wave are validated and
        # committed together before dependents advance or the wave returns.
        self._commit_pending_general()

    # -------------------------------------------------------------- run
    def run(self) -> SchedulerRunResult:
        if self.run_result is not None:
            return self.run_result
        register_active_scheduler(self)
        try:
            self._run_started_at = self._clock()
            self._run_finished_at = None
            # Reclaim abandoned owned worktrees + orphaned worker leases from
            # a previous crashed run without touching active/unrelated ones.
            self._recover_abandoned_resources()
            self._sample_headroom()
            self._load_checkpoint()
            if self._paused:
                self.run_result = self._finalize()
                return self.run_result

            # Resumed completed steps are already done: seed them into `completed`
            # so they are never re-run and their dependents can proceed.
            completed: set[str] = set(self._outcomes)
            failed: set[str] = set()
            pending = [s.child_id for s in self.specs
                       if s.child_id not in completed]
            try:
                while pending:
                    if not self.keep_going and failed:
                        for cid in pending:
                            self._record(cid, self._blocked_outcome(
                                self._by_id[cid],
                                "aborted: an earlier step failed (keep_going=false)"))
                        break
                    ready = [cid for cid in pending
                             if all(d in completed for d in self._deps[cid])]
                    newly_blocked = [
                        cid for cid in pending if cid not in ready and any(
                            d in failed or d in self._cancelled_children
                            for d in self._deps[cid])]
                    if newly_blocked:
                        for cid in newly_blocked:
                            self._record(cid, self._blocked_outcome(
                                self._by_id[cid], "a dependency did not complete"))
                            pending.remove(cid)
                        continue
                    if ready:
                        wave_specs = [self._by_id[cid] for cid in ready]
                        self._run_wave(wave_specs)
                        for cid in ready:
                            pending.remove(cid)
                            out = self._outcomes.get(cid)
                            if out is None:
                                continue
                            if _step_completed(out):
                                completed.add(cid)
                            else:
                                failed.add(cid)
                        continue
                    # No ready, no newly blocked: global cancel or (unexpected) cycle.
                    if self._cancelled():
                        for cid in pending:
                            self._record(cid, self._cancelled_outcome(self._by_id[cid]))
                    break
            finally:
                # Reload the parent once after all local groups (reclaim the lease),
                # even if a swap or child-load error unwound the loop mid-batch.
                self._finish_local()

            self._persist_checkpoint()
            self.run_result = self._finalize()
            return self.run_result
        finally:
            unregister_active_scheduler(self)

    def _finalize(self) -> SchedulerRunResult:
        if self._run_started_at is not None and self._run_finished_at is None:
            self._run_finished_at = self._clock()
        outcomes = []
        for s in self.specs:
            o = self._outcomes.get(s.child_id)
            if o is None:
                cancelled = self._cancelled(s.child_id) or self._cancelled()
                o = SubagentOutcome(
                    s.role, "", False, "", [], child_id=s.child_id,
                    status="cancelled" if cancelled else "failed",
                    error="cancelled" if cancelled else "not run")
            outcomes.append(o)
        metrics = self.telemetry()
        return SchedulerRunResult(outcomes,
                                  tuple(sorted(self._cancelled_children)),
                                  tuple(self._resumed), self._paused,
                                  self._pause_reason,
                                  self.parent_reload_failed,
                                  self.parent_reload_error,
                                  telemetry=metrics,
                                  schedule=self.hardware_schedule)


# --------------------------------------------------------------------------- #
# Active-scheduler registry (9H: GUI/TUI cancel of LIVE scheduler children)
# --------------------------------------------------------------------------- #

_active_schedulers: dict[int, "SubagentScheduler"] = {}
_active_schedulers_lock = threading.Lock()


def register_active_scheduler(scheduler: "SubagentScheduler") -> None:
    """Register a LIVE scheduler so a GUI/TUI cancel endpoint can cancel its
    actually-running children by id -- never publishing a cosmetic "cancelled"
    while the worker keeps running on the GPU."""
    if scheduler is None:
        return
    with _active_schedulers_lock:
        _active_schedulers[id(scheduler)] = scheduler


def unregister_active_scheduler(scheduler: "SubagentScheduler") -> None:
    """Remove a scheduler from the live registry (idempotent)."""
    with _active_schedulers_lock:
        _active_schedulers.pop(id(scheduler), None)


def cancel_active_child(child_id: str) -> bool:
    """Cancel one LIVE child across every registered scheduler.

    Returns True when at least one registered scheduler knew the child id.
    """
    child_id = str(child_id or "")
    cancelled = False
    with _active_schedulers_lock:
        scheds = list(_active_schedulers.values())
    for sched in scheds:
        if child_id in getattr(sched, "_by_id", {}):
            try:
                sched.cancel_child(child_id)
                cancelled = True
            except Exception:
                pass
    return cancelled


def cancel_all_active_children(root: Path | str | None = None) -> int:
    """Cancel every LIVE child of every registered scheduler.

    With ``root`` given, only schedulers whose parent project root matches are
    signalled. Returns the number of schedulers signalled.
    """
    n = 0
    with _active_schedulers_lock:
        scheds = list(_active_schedulers.values())
    resolved_root = None
    if root is not None:
        try:
            resolved_root = Path(root).expanduser().resolve()
        except Exception:
            resolved_root = None
    for sched in scheds:
        if resolved_root is not None:
            try:
                sched_root = getattr(sched.parent_ctx, "root", None)
                if sched_root is None:
                    continue
                if Path(sched_root).expanduser().resolve() != resolved_root:
                    continue
            except Exception:
                continue
        try:
            sched.cancel_all()
            n += 1
        except Exception:
            pass
    return n


def _re_root_index(idx: Any, root: Path) -> Any:
    """A fresh `Index` rooted at `root` cloning the parent index's chunks and
    metadata (mirrors `daemon.Daemon._re_root_index`) so a parallel `general`
    worktree subagent reads/writes the isolated checkout's `.pedacito/index.db`,
    never the parent project's."""
    from .index import Index
    if idx is None:
        return Index(root, [])
    return Index(
        root,
        list(getattr(idx, "chunks", []) or []),
        dict(getattr(idx, "file_summaries", None) or {}),
        dict(getattr(idx, "file_hashes", None) or {}),
        dict(getattr(idx, "file_stats", None) or {}),
        dict(getattr(idx, "file_imports", None) or {}),
    )


def _narrow_policy_for_root(
    parent_ctx: session_ctx.SessionContext, spec: SubagentSpec, root: Path
) -> Any:
    from . import policy as policy_mod
    parent = _parent_policy(parent_ctx)
    if parent is not None and hasattr(parent, "child_policy"):
        child = parent.child_policy(role=spec.role)
        child.root = Path(root)
        return child
    cfg = getattr(parent_ctx, "cfg", None)
    forced = "plan" if spec.role in ("explore", "verifier") else ""
    # MEDIUM 8: load the trusted `.pedacito/policy.toml` from the PARENT repo
    # root, not the (empty) worktree, so deny lists and budgets are preserved.
    parent_root = getattr(parent_ctx, "root", None)
    doc = None
    if parent_root is not None:
        try:
            doc = policy_mod.load_policy_file(parent_root, cfg)
        except Exception:
            doc = None
    return policy_mod.PolicyEngine(cfg, root=root, policy_doc=doc,
                                   _forced_mode=forced)


def _with_verifier_family(
    child: session_ctx.SessionContext,
    parent_ctx: session_ctx.SessionContext,
    spec: SubagentSpec,
    outcome: SubagentOutcome,
) -> SubagentOutcome:
    cfg = getattr(parent_ctx, "cfg", None)
    worker_model = str(getattr(cfg, "model", "") or "")
    worker_family = model_family(worker_model)
    verifier_model = _resolve_model(cfg, spec.profile)
    if not verifier_model:
        roles = getattr(cfg, "roles", {}) or {}
        verifier_model = _resolve_model(
            cfg, str(roles.get("verifier") or "") if isinstance(roles, dict) else "")
    if not verifier_model:
        verifier_model = worker_model
    verifier_family = model_family(verifier_model)
    cross = bool(verifier_family and worker_family
                 and verifier_family != worker_family)
    if not cross:
        payload = {
            "role": spec.role,
            "session_id": child.session_id,
            "worker_family": worker_family,
            "verifier_family": verifier_family,
            "reason": "verifier must use a distinct model family",
        }
        _emit(child, parent_ctx, "verifier_same_family", **payload)
    return replace(outcome, verifier_family=verifier_family,
                   cross_family=cross)


def _emit(child: session_ctx.SessionContext,
          parent_ctx: session_ctx.SessionContext, kind: str,
          **fields: Any) -> None:
    for bus in (getattr(child, "event_bus", None),
                getattr(parent_ctx, "event_bus", None)):
        emit = getattr(bus, "emit", None)
        if not callable(emit):
            continue
        try:
            emit(kind, **fields)
        except Exception:
            pass
