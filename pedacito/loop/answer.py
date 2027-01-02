"""Answer phase helpers, incremental edit microloop, preflight, best-of-N, and apply."""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

from .. import config as config_mod
from .. import diagnostics as diagnostics_mod
from .. import fileio
from .. import imagegen as imagegen_mod
from .. import instructions as instructions_mod
from .. import mcp as mcp_mod
from .. import memory as memory_mod
from .. import prompt_inspect as prompt_inspect_mod
from .. import prompts as prompts_mod
from .. import todo as todo_mod
from ..config import atomic_edits_enabled, is_hosted
from ..edits import (
    BLOCK_RE,
    Result,
    _ANCHOR_RE,
    _replace_already_present,
    apply_edits,
    apply_edits_atomic,
    locate,
    malformed_blocks,
    parse_edits,
)
from ..edits.guards import (
    forbidden_target_refusal as _root_forbidden_target_refusal,
    merge_conflict_refusal,
    negative_file_scope,
    negative_scope_refusal,
)
from ..llm import (
    IMAGE_TOKENS_ESTIMATE,
    BudgetExhausted,
    CancelledError,
    LLMError,
    _always_thinks,
    _is_gemma_reasoning,
    _is_glm_reasoning,
    _is_granite_reasoning,
    _is_liquid_reasoning,
    _is_local_server,
    _is_magistral,
    _is_nanbeige,
    _is_qwen_soft,
    _is_seed_oss,
    estimate_messages,
    estimate_tokens,
)
from ..tools import mcp_injection
from . import guards as guards_mod
from .context import _trim_gathered
from .gather import _NEED_HINT
from .types import _clause_names_file, _is_prose_doc, _norm_key, _same_rel, LoopServices


# Structured-mode (WP-4101B) re-asks after a reply fails strict JSON parsing or
# local validation before the run accepts the explicit no-change object.
_MAX_STRUCTURED_REASKS = 2

# BUG-002 (v0.5.2 dogfood): a degenerate local-model reply started 1,965
# incomplete REPLACE blocks; each became its own failed Result and the repair
# prompt echoed every one. Malformed-block reports are deduplicated, and a
# flood (more than this cap in ONE reply) collapses into a single concise
# diagnostic naming the count; the repair loop treats that as one
# malformed-format failure and aborts re-anchoring instead of feeding thousands
# of block errors back to the model. The same cap bounds the failure feedback
# list and the hypothesis ledger on ordinary repair rounds.
MALFORMED_BLOCK_CAP = 20

_MORE_TO_DO_RE = re.compile(
    r"next turn|will follow|following turn|still to do|left to do|"
    r"remaining after|remaining work|remains to|to be done|not yet done",
    re.IGNORECASE,
)

EDIT_FORMAT = """\
If the task requires changing code, output edits as search/replace blocks in
exactly this format, and nothing else around them:

--- FILE: relative/path.py
<<<<<<< SEARCH
(the exact original lines, copied character for character from what you read)
=======
(the replacement lines)
>>>>>>> REPLACE

Rules for edits:
- The SEARCH text must match the file exactly, including indentation. Do not
  include the line-number prefixes ("  42 | ") that you saw when reading.
- Only quote text you saw via `read`. Lines from `grep` are trimmed and may be
  truncated; a SEARCH block copied from grep output will never match.
- If you did not read the code you want to change, say so and propose nothing
  rather than guessing at an edit.
- You are in the FINAL answer phase: no tools are available, and asking to
  read another file cannot be fulfilled here. Emit search/replace blocks
  only, for source you have already seen. If you lack a file you need, work
  with what you have and note what you could not verify.
- Include enough surrounding lines that the SEARCH text appears only once.
- Instead of quoting old text, a block's FILE header may carry an anchor:
  `--- FILE: path.py LINES 40-60` (a 1-based inclusive line range, copied
  from what you read) or `--- FILE: path.py SYMBOL Class.method` (exactly one
  definition of that file). For an anchored block leave SEARCH EMPTY and put
  the FULL replacement text for that range in REPLACE; an empty REPLACE
  deletes the range. Prefer an anchor when quoting the old text exactly is
  risky, and widen a LINES range until it covers whole statements.
- To replace a WHOLE function, method, or class without echoing any old
  text, drop the SEARCH machinery entirely:

      <<<<<<< SYMBOL path/to/file.py :: ClassName.method_name
      def method_name(self, x):
          return x + 1
      >>>>>>> END_SYMBOL

  No FILE header, no SEARCH, no line numbers: the AST locates the current
  definition (decorators included), re-aligns your indentation to the file's,
  and keeps the decorators if your new body does not repeat them. Use
  `<<<<<<< AFTER_SYMBOL path :: symbol` (same closer) to insert your body
  right AFTER that definition instead of replacing it.
- Keep each block small and local. Use several blocks rather than one large one.
- A single reply must stay short enough to finish: emit at most a few blocks
  per reply, never a whole large file in one REPLACE/SEARCH section. If the
  task needs changes to several files, edit ONE file (or a few small blocks)
  this turn and say what remains; the next turn continues where you left off.
  Long replies get cut off mid-block by the output budget and are discarded.
- Do not output the whole file. Do not output a diff or patch format.
- Do not wrap the blocks in triple-backtick fences; emit them as plain text.
- When SEVERAL changes land in ONE HTML section or ONE function, combine them
  into a SINGLE block: SEARCH the whole enclosing `<section>` (or the whole
  function) and REPLACE it with every change applied at once. Do not emit one
  tiny block per clause against the same section -- the first edit shifts the
  text the later blocks quote, and they stop matching.
- If you are adding a new function, anchor the SEARCH on an existing nearby line.
- To CREATE a brand-new file: emit exactly one block for it with an EMPTY
  SEARCH section (nothing between <<<<<<< SEARCH and =======) and the full
  file contents in REPLACE.
- To RENAME or MOVE a file: emit exactly two blocks -- (1) an empty-SEARCH
  creation block for the NEW path whose REPLACE is just a short placeholder
  comment; (2) a block for the OLD path whose SEARCH is its FIRST few lines
  and whose REPLACE is EMPTY. Pedacito recognises the pair, moves the old
  file's REAL contents to the new path itself, and removes the old file.
  NEVER copy the old file's contents into either section -- not into REPLACE
  (that would double them) and not into SEARCH (a whole-file SEARCH runs
  past the output limit and gets cut off mid-block). The clearing block's
  SEARCH text is only used to identify which file to move; three to five
  exact opening lines are enough. Never create the placeholder without its
  clearing block in the same reply: Pedacito refuses lone placeholders so a
  half-finished rename cannot leave a stub file behind.
- To DELETE a whole file: emit `DELETE_FILE: relative/path.html` on its own
  line, or a block for it with `<<<<<<< DELETE` and `>>>>>>> DELETE` marker
  lines under its FILE header (nothing is needed between them). Pedacito
  backs the file up before removing it, so undo brings it back. An EMPTY
  REPLACE is NOT a deletion -- it is refused.

Before the blocks, write a short plain explanation of what you changed and why.
If the task is a question rather than a change, just answer it and output no blocks."""

ANSWER_SYSTEM = """\
You are a code assistant. You have a map of the project and the specific
source you asked to see. Complete the user's task.

""" + EDIT_FORMAT

INCREMENTAL_INTENT_SYSTEM = """\
You plan a code change as a short sequence of symbol-sized edits. Reply with
ONLY a JSON array, no prose and no code fences:
[{"file": "relative/path.py", "symbol": "function_or_class",
  "intended_change": "one sentence describing the change"}]

Rules:
- One item per definition that must change. Use the exact symbol name shown in
  the project map or source, or "" for a whole new file.
- Keep the list in a safe edit order (definitions before their callers when
  the callers must be updated too).
- Do not include files or symbols you do not intend to edit.
- If the task needs no code change, reply exactly []."""

_MAX_EDIT_INTENTS = 8
_INTERNAL_SYMBOLS = {"", "file", "whole file", "*", "(file)", "(whole file)"}

# BUG-008 / WP-8512: symbols that mark whole-file CREATION rather than a
# definition to edit. The planner emits "" for a new file, but small models
# write "new file", "create", or "(file)" -- all of which used to be treated
# as a definition name and failed with "cannot be resolved to a project file".
_CREATE_SYMBOL_MARKERS = frozenset({
    "new file", "newfile", "new_file", "new-file", "new", "create",
    "create file", "createfile", "create_file", "create-file",
    "(new file)", "(create)", "(file)", "n/a", "none", "file",
})


def _create_intent(symbol: str) -> bool:
    """True when an intent's `symbol` marks whole-file creation rather than a
    definition to edit (BUG-008 / WP-8512)."""
    s = (symbol or "").strip()
    if not s:
        return True
    low = s.lower()
    return low in _INTERNAL_SYMBOLS or low in _CREATE_SYMBOL_MARKERS


# `negative_file_scope`, `forbidden_target_refusal` and `negative_scope_refusal`
# are shared with the edits package via `edits.guards` (imported above) so the
# ordinary/incremental/structured/atomic paths enforce one identical negative
# file scope (WP-8512 / ARCH-17).


def forbidden_target_refusal(agent, rel: str, deny_paths: list[str],
                             forbids_existing: bool,
                             created_keys: set[str],
                             exempt_paths: list[str] | tuple = ()) -> str | None:
    """Backward-compatible ``agent``-first wrapper around the shared root-based
    helper in ``edits.guards`` (BUG-007 / WP-8512)."""
    root = getattr(getattr(agent, "index", None), "root", None)
    return _root_forbidden_target_refusal(
        root, rel, deny_paths, forbids_existing, created_keys, exempt_paths)


def parse_edit_intents(text: str) -> list[dict]:
    """Structured `[{file, symbol, intended_change}]` intents from a reply.

    Tolerates prose and code fences around one JSON array (small models add
    both), and the common wrappers `{"edits": [...]}` / `{"intents": [...]}`.
    Returns [] rather than raising: an unparseable plan falls back to the
    ordinary single-reply edit path."""
    raw = (text or "").strip()
    if not raw:
        return []
    if raw.startswith("```"):
        raw = re.sub(r"^\s*```[A-Za-z0-9_-]*\s*", "", raw)
        raw = re.sub(r"\s*```\s*$", "", raw).strip()
    candidates: list[str] = []
    starts = [i for i in (raw.find("["), raw.find("{")) if i >= 0]
    if starts:
        start = min(starts)
        end = max(raw.rfind("]"), raw.rfind("}"))
        if end > start:
            candidates.append(raw[start:end + 1])
    candidates.append(raw)

    data = None
    for cand in candidates:
        try:
            data = json.loads(cand)
            break
        except (ValueError, TypeError):
            continue
    if isinstance(data, dict):
        for key in ("edits", "intents", "plan", "targets"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data] if (data.get("file") or data.get("symbol")) else []
    if not isinstance(data, list):
        return []

    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in data:
        if isinstance(item, str):
            m = re.match(r"\s*([^\s:]+)\s*:\s*([^\s]+)\s*(?:[-:]\s*(.*))?$",
                         item)
            if not m:
                continue
            item = {"file": m.group(1), "symbol": m.group(2),
                    "intended_change": (m.group(3) or "").strip()}
        if not isinstance(item, dict):
            continue
        file = str(item.get("file") or item.get("path") or "").strip()
        symbol = str(item.get("symbol") or item.get("name") or "").strip()
        change = str(item.get("intended_change") or item.get("change")
                     or item.get("why") or "").strip()
        if not file and not symbol:
            continue
        key = (fileio.path_key(file), symbol.strip().lower())
        if key in seen:
            continue
        seen.add(key)
        out.append({"file": file, "symbol": symbol,
                    "intended_change": change[:300]})
        if len(out) >= _MAX_EDIT_INTENTS:
            break
    return out

_TOOLISH_RE = re.compile(
    r"^\s*\{[^}]*['\"]action['\"]\s*:|<tool_call|<function\s*=|<invoke\b",
    re.IGNORECASE)


def _unusable_continuation(reply: str) -> bool:
    """A continued answer that is empty or still shaped like a tool call (the
    model imitating its own earlier JSON actions) must be rebuilt."""
    text = (reply or "").strip()
    return not text or bool(_TOOLISH_RE.match(text))

def run_answer(agent, task: str, gathered: str, stream: bool = True,
           system: str | None = None, max_tokens: int | None = None,
           include_edit_format: bool = True,
           images: list[dict] | None = None) -> str:
    """Ask the model to answer the task, or produce search/replace edits,
    given the project map and whatever source `gather()` collected.

    `system` and `max_tokens` override the defaults for flows that need a
    different brief (e.g. scaffold.py). `include_edit_format=False` drops
    the search/replace format spec even when `system` is given, for
    prose-only flows (`explain`).

    Two ways to build the prompt (`answer_mode`): REBUILD sends a fresh
    two-message conversation (map + source + task); CONTINUE appends one
    instruction to the gather conversation so the server's prompt cache
    covers the map and every lookup. `auto` continues and falls back to a
    rebuild when the continued reply is empty or tool-shaped.

    Samples at `temperature_answer` when set (the reply copies SEARCH text
    character for character from what was read)."""
    agent._creative_task = agent._creative_for(task)
    if agent._creative_task:
        agent._emit_creative_mode()
    token = agent._prompt_resume()
    try:
        with agent._phase_temp("temperature_answer"):
            if (agent._structured_mode() and system is None
                    and include_edit_format):
                return agent._answer_structured(task, gathered, max_tokens)
            return agent._answer(task, gathered, stream, system, max_tokens,
                                include_edit_format, images=images)
    finally:
        agent._prompt_finish()
        if token is not None:
            prompt_inspect_mod.deactivate(token)
        else:
            agent._prompt_rest()

def structured_mode(agent) -> bool:
    """True when the run answers with the strict structured JSON format
    (WP-4101B). Only the default edit flow routes here: a caller-supplied
    brief (scaffold/explain) always keeps the legacy block path."""
    return getattr(agent.cfg, "edit_mode", "legacy") == "structured"

def _record_schema_rejection(agent, reason) -> None:
    """Emit the schema_rejection event AND keep its bounded reason on the
    agent, so the CLI can tell the user WHY no edit landed instead of only
    reporting `[no edit blocks in the reply]`."""
    text = str(reason or "")[:300]
    agent._emit("schema_rejection", reason=text)
    try:
        kept = getattr(agent, "schema_rejections", None)
        if not isinstance(kept, list):
            kept = []
            agent.schema_rejections = kept
        if text:
            kept.append(text)
            del kept[:-8]
    except Exception:  # pragma: no cover - never fail a run over bookkeeping
        pass


def _message_image_count(messages: list[dict]) -> int:
    count = 0
    for msg in messages or ():
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") in (
                        "image_url", "image"):
                    count += 1
    return count


def preflight_context_budget(
    cfg,
    client,
    messages: list[dict],
    max_tokens: int,
    *,
    phase: str = "answer",
    extra_tokens: int = 0,
    images: list[dict] | None = None,
    task: str = "",
    pinned_tokens: int = 0,
    min_reply_tokens: int = 256,
    creative: bool = False,
    allow_shrink_reply: bool = True,
    notices: list[str] | None = None,
) -> int:
    """Universal context-budget preflight before any model call (W057).

    Enforces ``cfg.context_tokens`` across all phases (gather, planning,
    answer, interleaved, repair) and both local and hosted profiles. Clamps
    ``max_tokens`` strictly to available headroom within ``context_tokens``
    (never requesting e.g. 8192 on a 4096-token window) and raises an
    actionable ``LLMError`` before dispatch if the prompt cannot fit.
    Never mutates ``messages`` (preserves byte-identical KV-cache prefixes).
    """
    est = getattr(client, "estimate_tokens", None) or estimate_tokens
    ctx_tokens = int(getattr(cfg, "context_tokens", 0) or 0)
    requested = int(max_tokens or 0)
    if ctx_tokens <= 0:
        return requested
    reserve = max(0, int(getattr(cfg, "reserve_tokens", 0) or 0))
    safety_reserve = reserve // 2
    sys_tokens = 0
    for m in messages or ():
        if isinstance(m, dict) and m.get("role") == "system":
            c = m.get("content")
            if isinstance(c, str):
                sys_tokens += est(c)
            else:
                sys_tokens += estimate_messages([m], est)
    msg_img_count = _message_image_count(messages)
    extra_img_count = len(images or ()) if msg_img_count == 0 else 0
    img_tokens = (msg_img_count + extra_img_count) * IMAGE_TOKENS_ESTIMATE
    total_msg = (estimate_messages(messages, est)
                 + extra_img_count * IMAGE_TOKENS_ESTIMATE)
    extra_tok = max(0, int(extra_tokens or 0))
    total_in = total_msg + extra_tok
    user_tokens = max(0, total_msg - sys_tokens - img_tokens)

    req_cap = int(getattr(cfg, "request_max_tokens_cap", 0) or 0)
    effective_reply = requested
    if req_cap > 0 and effective_reply > req_cap:
        effective_reply = req_cap

    avail_headroom = ctx_tokens - total_in - safety_reserve
    floor_reply = (min(effective_reply, max(1, int(min_reply_tokens)))
                   if effective_reply > 0 else 0)
    if effective_reply > avail_headroom:
        if allow_shrink_reply and avail_headroom >= floor_reply:
            clamped = max(0, avail_headroom) if effective_reply <= 0 else max(1, avail_headroom)
            if notices is not None:
                prefix = "creative reply budget" if creative else f"{phase} reply budget"
                notices.append(f"{prefix} lowered {effective_reply} -> {clamped}")
            effective_reply = clamped
        else:
            usable_user = max(
                0,
                ctx_tokens - effective_reply - safety_reserve
                - sys_tokens - img_tokens - extra_tok)
            over = total_in + effective_reply + safety_reserve - ctx_tokens
            task_tokens = est(task) if task else user_tokens
            img_line = (
                f"\n  * attached images     (~{img_tokens:,} tokens -- "
                "remove or shrink attachments)"
                if img_tokens > 0 else ""
            )
            pin_line = (
                f"\n  * pinned context      (~{pinned_tokens:,} tokens -- "
                "unpin files that are not essential)"
                if pinned_tokens > 0 else ""
            )
            raise LLMError(
                f"The {phase} prompt would be ~{total_in:,} input tokens "
                f"(user ~{user_tokens:,} + system ~{sys_tokens:,}"
                + (f" + images ~{img_tokens:,}" if img_tokens > 0 else "")
                + (f" + tools ~{extra_tok:,}" if extra_tok > 0 else "")
                + f") but this model's {ctx_tokens:,}-token window "
                f"only leaves ~{usable_user:,} tokens for the user prompt after "
                f"the {effective_reply:,}-token reply budget and "
                f"{safety_reserve:,}-token safety reserve.\n"
                "Even after dropping notes, shrinking the map and trimming "
                "source, the prompt does not fit.\n"
                "Reduce ONE OR MORE of these before retrying:\n"
                f"  * task / prompt text  (~{task_tokens:,} tokens -- shorten or "
                "split the request)"
                f"{pin_line}{img_line}\n"
                "  * max_tokens_answer / reserve_tokens (free reply headroom on "
                "tight 4k-8k windows)\n"
                "  * max_gathered_chars   (less source quoted into the answer)\n"
                "  * flat_map_token_budget (smaller project map)\n"
                f"  * context_tokens       (currently {ctx_tokens:,};"
                " raise the server's runtime context length if your GPU allows)"
                f"\n(over-budget by ~{over:,} tokens)"
            )
    return effective_reply


def answer_structured(agent, task: str, gathered: str,
                       max_tokens: int | None) -> str:
    """Structured-mode answer: request ONE strict JSON object, re-asking a
    bounded number of times when the reply fails strict parsing or local
    validation. Returns the raw (already-validated) JSON text for `apply`.

    Each rejection is recorded as a `schema_rejection` event without
    persisting the raw reply; the rung the engine actually used is recorded
    as `schema_enforcement` (strict | json_object | prompt_only), never
    labelled sampler-enforced when it was only prompt-based."""
    from ..edits import (STRUCTURED_SCHEMA, parse_structured_reply,
                        StructuredReplyError)
    from ..verify import validate_structured_reply
    agent._set_site("answer")
    if agent._task_budget_exceeded("answer"):
        return '{"version":1,"intents":[],"edits":[]}'
    system = agent._answer_sys(task)
    repo_map, _tier = agent._map(task)
    src = gathered or "(nothing was looked up)"
    user = (f"PROJECT MAP\n\n{repo_map}\n\nSOURCE YOU REQUESTED\n\n{src}\n\n"
            f"TASK\n{task}")
    est = getattr(agent.client, "estimate_tokens", None) or estimate_tokens
    reply_room = agent._answer_max_tokens(max_tokens)
    ctx_tokens = int(getattr(agent.cfg, "context_tokens", 0) or 0)
    reserve_half = max(0, int(getattr(agent.cfg, "reserve_tokens", 0) or 0)) // 2
    sys_tokens = est(system or "")
    trim_room = min(reply_room, max(256, int(max_tokens or agent.cfg.max_tokens_answer or 256)))
    limit = (ctx_tokens - trim_room - reserve_half - sys_tokens) if ctx_tokens > 0 else 0
    if is_hosted(agent.cfg):
        raw_cap = int(getattr(agent.cfg, "max_prompt_tokens", 0) or 60000) - sys_tokens
        limit = min(limit, raw_cap) if ctx_tokens > 0 else raw_cap
    if ctx_tokens > 0 or is_hosted(agent.cfg):
        if est(user) > limit:
            head = f"PROJECT MAP\n\n{repo_map}\n\nSOURCE YOU REQUESTED\n\n"
            tail_tok = est(f"\n\nTASK\n{task}")
            src, _dropped = _trim_gathered(
                src, lambda text: est(head) + est(text) + tail_tok > limit,
                requirements=getattr(agent, "requirements", None),
                diagnostics=(agent.valid_active_diagnostics()
                             if hasattr(agent, "valid_active_diagnostics")
                             else getattr(agent, "active_diagnostics", None)),
                index=agent.index)
            user = (f"PROJECT MAP\n\n{repo_map}\n\nSOURCE YOU REQUESTED\n\n{src}"
                    f"\n\nTASK\n{task}")
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": user}]
    reasks = _MAX_STRUCTURED_REASKS
    feedback = ""
    for attempt in range(reasks + 1):
        if agent._task_budget_exceeded("structured answer"):
            break
        msgs = list(messages)
        if feedback:
            msgs.append({"role": "user", "content":
                         "Your previous reply was rejected:\n" + feedback
                         + "\n\nReply again with ONE strict JSON object "
                         "only, exactly the {version, intents, edits} shape."})
        effective_reply = preflight_context_budget(
            agent.cfg, agent.client, msgs, reply_room,
            phase="answer", task=task,
            min_reply_tokens=min(reply_room, 256),
            creative=bool(getattr(agent, "_creative_task", False)),
            allow_shrink_reply=True,
        )
        try:
            raw = agent.client.chat(
                msgs, max_tokens=effective_reply,
                json_schema=STRUCTURED_SCHEMA, stream=False,
                **edit_generation_thinking_off(agent))
        except CancelledError:
            raise
        except LLMError as e:
            try:
                from .types import note_timeout_from_error as _note_to
                _note_to(agent.cfg, e)
            except Exception:
                pass
            _record_schema_rejection(
                agent, f"call failed: {str(e)[:120]}")
            feedback = f"the request failed ({str(e).splitlines()[0][:120]})"
            continue
        enforcement = getattr(agent.client, "last_schema_enforcement", "") \
            or "prompt_only"
        agent._emit("answer", mode="structured",
                   schema_enforcement=enforcement,
                   reply_chars=len(raw or ""))
        try:
            intents, edits = parse_structured_reply(raw or "")
        except StructuredReplyError as e:
            _record_schema_rejection(agent, str(e))
            feedback = f"it is not one strict JSON object: {e}"
            continue
        errors = validate_structured_reply(
            agent.index.root, intents, edits,
            allowed_files=agent._write_allowlist(),
            read_spans=agent._read_spans or None, cfg=agent.cfg)
        if errors:
            _record_schema_rejection(agent, "; ".join(errors[:5]))
            feedback = "; ".join(errors[:5])
            continue
        return raw.strip() if raw is not None else \
            '{"version":1,"intents":[],"edits":[]}'
    # Exhausted the re-ask budget: an explicit no-change reply, never a
    # half-validated partial (no salvage / no partial application).
    return '{"version":1,"intents":[],"edits":[]}'

def emit_creative_mode(agent) -> None:
    """Record the effective answer temperature for a Creative/design task
    (and the delta over the calibrated baseline) as a structured event."""
    cfg = agent.cfg
    base = float(getattr(cfg, "temperature_answer", None)
                 if getattr(cfg, "temperature_answer", None) is not None
                 else getattr(cfg, "temperature", 0.3))
    try:
        if _is_local_server(cfg):
            effective = config_mod.effective_creative_temperature(cfg, base)
        else:
            effective = base
        agent._emit(
            "creative_mode",
            effective_temperature=round(float(effective), 3),
            answer_temperature=round(base, 3),
            creative_temperature_delta=round(float(effective) - base, 3))
    except Exception:
        pass

def edit_generation_thinking_off(agent) -> dict:
    """Kwargs for an edit-generation/answer call on a reasoning model.

    Always-thinking models get the switch unconditionally. Local thinking
    models (Qwen3/SmolLM3 soft switch, Gemma 4 reasoning, ...) also get it --
    unless the user explicitly asked to keep thinking -- so the answer/edit
    budget is not burned on hidden reasoning before the block (CLI-06)."""
    try:
        model = str(getattr(agent.cfg, "model", "") or "")
        if _always_thinks(model):
            return {"disable_thinking": True}
        if (_is_local_server(agent.cfg)
                and _local_reasoning_model(model)
                and not _thinking_preserved(agent.cfg)):
            return {"disable_thinking": True}
    except Exception:
        pass
    return {}


def _local_reasoning_model(model: str) -> bool:
    """A local model family with a working thinking-off switch that still
    reasons by default (burns the answer budget on hidden reasoning)."""
    low = str(model or "").lower().replace("_", "-").replace(" ", "-")
    return any(_detect(low) for _detect in (
        _is_qwen_soft, _is_gemma_reasoning, _is_nanbeige,
        _is_liquid_reasoning, _is_glm_reasoning, _is_granite_reasoning,
        _is_magistral, _is_seed_oss))


def _thinking_preserved(cfg) -> bool:
    """True when the user explicitly asked to keep thinking on this local
    model: ``thinking_level`` set to a thinking-on level, ``disable_thinking
    = false`` set by hand, or ``preserve_thinking`` in the sampler's
    chat-template kwargs (CLI-06)."""
    try:
        tl = str(getattr(cfg, "thinking_level", "default") or "default").strip().lower()
        if tl == "off":
            return False
        if tl in ("on", "low", "medium", "high", "xhigh"):
            return True
        if bool(getattr(cfg, "disable_thinking", False)):
            return False          # already disabled elsewhere
        sources = getattr(cfg, "sources", None) or {}
        src = str(sources.get("disable_thinking", "default") or "default")
        if src != "default":
            return True           # explicitly set to false
        sampler = getattr(cfg, "sampler", None) or {}
        ctk = (sampler or {}).get("chat_template_kwargs") or {}
        if isinstance(ctk, dict) and ctk.get("preserve_thinking"):
            return True
    except Exception:
        pass
    return False


def recover_empty_answer(agent, task: str, gathered: str, stream: bool,
                         brief: str, max_tokens: int | None,
                         images: list[dict] | None, reply: str) -> str:
    """Retry ONE empty visible answer that stopped at the output budget.

    An always-thinking model can spend the whole reply on hidden reasoning
    and return no visible text with `finish_reason=length` (or `max_tokens`).
    Give it a larger budget clamped to real available context headroom and an
    explicit "emit the edit block only" instruction, and record
    `reasoning_only` telemetry so the run report names the cause.
    """
    if str(reply or "").strip():
        return reply
    from ..interleaved import (
        FINISH_OUTPUT_CAP,
        FINISH_REASONING_ONLY,
        normalize_finish_reason,
    )
    raw_finish = str(getattr(agent.client, "last_finish_reason", "") or "")
    reasoning_chars = int(getattr(agent.client, "last_reasoning_chars", 0) or 0)
    terminal = normalize_finish_reason(
        raw_finish, content=reply, reasoning_chars=reasoning_chars)
    if terminal not in (FINISH_OUTPUT_CAP, FINISH_REASONING_ONLY):
        return reply
    try:
        agent._emit("reasoning_only", phase="answer",
                    reasoning_chars=reasoning_chars,
                    finish=raw_finish or terminal)
    except Exception:
        pass
    base = int(max_tokens or getattr(agent.cfg, "max_tokens_answer", 0) or 0)
    retry_tokens = max(base * 2, 2048)
    ctx = int(getattr(agent.cfg, "context_tokens", 0) or 0)
    if ctx > 0:
        reserve = int(getattr(agent.cfg, "reserve_tokens", 0) or 0)
        headroom = (max(256, ctx - reserve) if ctx > reserve
                    else max(256, ctx // 2))
        est = getattr(agent.client, "estimate_tokens", None) or estimate_tokens
        img_tokens = len(images or ()) * IMAGE_TOKENS_ESTIMATE
        non_trimmable = (est(brief or "") + est(task or "")
                         + img_tokens + 256)
        if ctx - non_trimmable < 128:
            # No safe context headroom left on a tight window: do not fire a
            # doomed overflowing retry.
            return reply
        avail = max(256, ctx - non_trimmable)
        headroom = min(headroom, avail)
        req_cap = int(getattr(agent.cfg, "request_max_tokens_cap", 0) or 0)
        if req_cap > 0:
            headroom = min(headroom, req_cap)
        retry_tokens = min(retry_tokens, headroom)
    retry_brief = (brief.rstrip()
                   + "\n\nCRITICAL: emit the edit block now, nothing else. "
                     "Do not plan or explain; the block is the entire reply.")
    print(f"[empty answer (finish '{raw_finish or terminal}', "
          f"{reasoning_chars:,} chars of hidden reasoning); retrying with "
          f"max_tokens={retry_tokens} and an edit-block-only instruction]",
          file=sys.stderr)
    return agent._answer_rebuild(task, gathered, stream, retry_brief,
                                 retry_tokens, images=images)


def _mark_truncated_prose_if_needed(agent, reply: str,
                                    include_edit_format: bool) -> str:
    """LH4: keep visible partial prose marked incomplete when generation cut off."""
    if include_edit_format or not str(reply or "").strip():
        return reply
    if not reply_was_cut(agent.client):
        return reply
    from ..interleaved import _mark_incomplete_prose, normalize_finish_reason
    raw_finish = str(getattr(agent.client, "last_finish_reason", "") or "")
    if not raw_finish and bool(getattr(agent.client, "stream_truncated", False)):
        raw_finish = "incomplete_stream"
    terminal = normalize_finish_reason(raw_finish, content=reply)
    turn_token = getattr(agent, "_answer_turn_token", None)
    if turn_token is None:
        turn_token = 0
    already = (getattr(agent, "_answer_truncated_token", None) == turn_token)
    if not already:
        try:
            agent._answer_truncated_token = turn_token
        except Exception:
            pass
        try:
            agent._emit("answer_truncated", finish=raw_finish, terminal=terminal)
        except Exception:
            pass
    return _mark_incomplete_prose(reply, terminal)


def answer_inner(agent, task: str, gathered: str, stream: bool,
            system: str | None, max_tokens: int | None,
            include_edit_format: bool,
            images: list[dict] | None = None) -> str:
    agent._set_site("answer")
    try:
        agent._answer_turn_token = (
            int(getattr(agent, "_answer_turn_token", 0) or 0) + 1)
        agent._answer_truncated_token = None
    except Exception:
        pass
    if agent._task_budget_exceeded("answer"):
        # A clear no-edit verdict, not another 24k-token draft: the
        # outer loop reads the marker as a refusal to edit.
        return ("[No changes: the task budget ran out before the answer "
                "could be generated; nothing was written.]")
    active_images = (list(images) if images is not None
                     else list(getattr(agent, "_task_images", None)
                               or getattr(agent.cfg, "_task_images", None)
                               or ()))
    brief = agent._answer_brief(system, include_edit_format, task)
    mode = agent._answer_mode()
    if mode in ("continue", "auto") and agent._can_continue(task, brief,
                                                           max_tokens):
        reply = agent._answer_continue(task, brief, stream, max_tokens)
        if reply is not None and (mode == "continue"
                                  or not _unusable_continuation(reply)):
            reply = recover_empty_answer(
                agent, task, gathered, stream, brief, max_tokens,
                active_images, reply)
            if str(reply or "").strip():
                reply = _mark_truncated_prose_if_needed(
                    agent, reply, include_edit_format)
                agent.answer_mode_used = "continue"
                agent._emit("answer", mode="continue",
                           reply_chars=len(reply or ""))
                return reply
        if reply is not None:
            print("  [the continued answer was unusable; rebuilding the "
                  "answer prompt]", file=sys.stderr)
    agent.answer_mode_used = "rebuild"
    reply = agent._answer_rebuild(task, gathered, stream, brief, max_tokens,
                                 images=active_images)
    reply = recover_empty_answer(agent, task, gathered, stream, brief,
                                 max_tokens, active_images, reply)
    reply = _mark_truncated_prose_if_needed(agent, reply, include_edit_format)
    agent._emit("answer", mode="rebuild", reply_chars=len(reply or ""))
    return reply

# ------------------------------------------------- verify before applying
# ----------------------------------------- incremental edit microloop
_CLI_TASK_RE = re.compile(
    r"\b(?:cli|command[- ]line|argv|argparse|subcommand|"
    r"console[- ]?script)\b|"
    r"\bexecutable\s+(?:cli|command|script|program|tool)\b", re.IGNORECASE)
_CLI_ACTION_RE = re.compile(
    r"\b(?:run|invoke|execute|prints?|outputs?|displays?|accepts?|flag|"
    r"option|help|usage|exits?|returns?)\b", re.IGNORECASE)
_CLI_FLAG_RE = re.compile(r"(?<![\w-])--[A-Za-z][A-Za-z0-9_-]*")
_CLI_LITERAL_RE = re.compile(
    r"(?:prints?|outputs?|displays?|writes?|echoes?)\s+"
    r"(?:exactly\s+|the\s+text\s+|the\s+line\s+)?"
    r"[`'\"]([^`'\"\n]{1,120})[`'\"]", re.IGNORECASE)
_CLI_MARKER_RE = re.compile(
    r"if\s+__name__\s*==\s*['\"]__main__['\"]|ArgumentParser|"
    r"\bargparse\b|\bclick\.|\btyper\.|sys\.argv|def\s+main\s*\(",
    re.IGNORECASE)
_CLI_PLACEHOLDER_ARG_RE = re.compile(
    r"^(?:FILE|PATH|DIR|FOLDER|TEXT|KEY|VALUE|ID|IDS|ARG|ARGS|CMD|COMMAND|"
    r"PROMPT|NAME|URL|TARGET|SOURCE|INPUT|OUTPUT|CONFIG|ROOT|PROJECT|ITEM|"
    r"MESSAGE|TITLE)\d*$")


def _cli_has_placeholder_args(args) -> bool:
    """True when an illustrative command uses placeholder arguments such as
    ``python tool.py FILE`` or ``add TEXT``; prose examples must never be
    executed as literal CLI invocations."""
    for raw in args or ():
        tok = str(raw or "").strip().strip("`'\"")
        if not tok:
            continue
        if _CLI_PLACEHOLDER_ARG_RE.match(tok):
            return True
        # SCREAMING_SNAKE placeholders (e.g. FILE_PATH, YOUR_TOKEN) are also
        # prose templates rather than concrete arguments.
        if "_" in tok and re.fullmatch(r"[A-Z0-9_]+", tok):
            return True
    return False


def task_requests_cli_behavior(task: str) -> bool:
    """True when the task explicitly asks for executable CLI behavior."""
    text = str(task or "")
    if not text.strip():
        return False
    if _CLI_TASK_RE.search(text):
        return True
    if _CLI_FLAG_RE.search(text) and _CLI_ACTION_RE.search(text):
        return True
    return bool(re.search(
        r"\b(?:python(?:\d+(?:\.\d+)?)?|node)\s+[\w./\\-]+\.[A-Za-z0-9]+",
        text))


_CLI_SCRIPT_SUFFIXES = (".py", ".pyw", ".js", ".mjs", ".cjs", ".sh")
_JS_ESM_RE = re.compile(r"(?m)^\s*(?:import\s|export\s)")
_PY_MAIN_GUARD_RE = re.compile(
    r"(?m)^\s*if\s+__name__\s*==\s*(['\"])__main__\1\s*:")


def _package_json_bin_scripts(root: Path) -> set[str]:
    """Normalized `bin` entry paths declared in `<root>/package.json`."""
    out: set[str] = set()
    try:
        raw = (Path(root) / "package.json").read_text(
            encoding="utf-8", errors="replace")
        data = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return out
    if not isinstance(data, dict):
        return out
    bin_field = data.get("bin")
    values: list[str] = []
    if isinstance(bin_field, str):
        values.append(bin_field)
    elif isinstance(bin_field, dict):
        values.extend(str(v) for v in bin_field.values() if isinstance(v, str))
    for value in values:
        rel = fileio.normalise_rel(value.strip().lstrip("./"))
        if rel:
            out.add(rel.lower())
    return out


def _is_cli_script_entrypoint(root, rel: str, content=None) -> bool:
    """True only for real executable CLI entrypoints.

    Non-entrypoint library/package modules (`pedacito/remote_server.py`,
    `pedacito/gui/routes/__init__.py`), browser ES modules (`mobile.js`) and
    data assets (`.css`/`.json`) must never be invoked as standalone CLI
    scripts by `python <file>` / `node <file>`.
    """
    rel_s = fileio.normalise_rel(str(rel or ""))
    if not rel_s:
        return False
    suffix = Path(rel_s).suffix.lower()
    if suffix not in _CLI_SCRIPT_SUFFIXES:
        return False
    root_path = Path(root) if root is not None else Path(".")
    path = root_path / rel_s
    text = content
    if text is None:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
    text = str(text or "")
    stripped = text.lstrip("\ufeff")
    if suffix in (".py", ".pyw"):
        if Path(rel_s).name.lower() == "__main__.py":
            return True
        if stripped.startswith("#!"):
            return True
        if _PY_MAIN_GUARD_RE.search(text):
            return True
        return False
    if suffix in (".js", ".mjs", ".cjs"):
        if stripped.startswith("#!"):
            return True
        if _JS_ESM_RE.search(text):
            # Browser ES module without a shebang -- not a standalone CLI.
            return False
        try:
            if path.is_file() and (path.stat().st_mode & 0o111):
                return True
        except OSError:
            pass
        if rel_s.lower() in _package_json_bin_scripts(root_path):
            return True
        return False
    if suffix == ".sh":
        return True
    return False


def _cli_parse_command(raw: str, root=None):
    """(argv, script_token) for one command string, or None."""
    text = str(raw or "").strip().strip("`'\"")
    text = re.sub(r"^\s*(?:\$|>|Command\s*:|Run\s*:)\s*", "", text,
                  flags=re.IGNORECASE)
    text = text.strip().rstrip(".,;:")
    if not text or any(tok in text for tok in ("<", ">", "{", "}", "...",
                                               "…")):
        return None
    try:
        from .. import proc as proc_mod
        argv = proc_mod.split_command(text)
    except Exception:
        return None
    if not argv:
        return None
    # Strip sentence punctuation that clung to the final argument.
    while argv and argv[-1].endswith((".", ",", ";")):
        argv[-1] = argv[-1].rstrip(".,;")
        if not argv[-1]:
            argv.pop()
    if not argv:
        return None
    first = Path(argv[0]).name.lower()
    is_python = bool(re.fullmatch(r"python(?:\d+(?:\.\d+)?)?(?:\.exe)?",
                                  first))
    if is_python:
        if len(argv) < 2 or argv[1].startswith("-"):
            return None
        script = argv[1]
        if not re.search(r"\.(?:py|pyw)$", script, re.IGNORECASE):
            return None
        if _cli_has_placeholder_args(argv[2:]):
            return None
        argv = [sys.executable, *argv[1:]]
    elif first in ("node", "nodejs"):
        if len(argv) < 2 or argv[1].startswith("-"):
            return None
        script = argv[1]
        if not re.search(r"\.(?:js|mjs|cjs)$", script, re.IGNORECASE):
            return None
        if _cli_has_placeholder_args(argv[2:]):
            return None
    elif re.search(r"\.(?:py|pyw|js|mjs|cjs|sh)$", argv[0], re.IGNORECASE):
        script = argv[0]
        if _cli_has_placeholder_args(argv[1:]):
            return None
        if script.lower().endswith((".py", ".pyw")):
            argv = [sys.executable, *argv]
        elif script.lower().endswith((".js", ".mjs", ".cjs")):
            argv = ["node", *argv]
        elif script.lower().endswith(".sh"):
            argv = ["bash", *argv]
    else:
        return None
    if root is not None:
        rel = _cli_script_rel(Path(root), script)
        if rel:
            try:
                exists = (Path(root) / rel).is_file()
            except OSError:
                exists = False
            if exists and not _is_cli_script_entrypoint(Path(root), rel):
                return None
    # A shell metacharacter or a prose word glued into the command means
    # this was an illustrative phrase, not a runnable invocation.
    if any(tok in ("&&", "||", "|", ";", ">", "<") for tok in argv):
        return None
    return argv, script


def _cli_commands_from_task(task: str, root=None) -> list[tuple[list[str], str]]:
    """Explicit CLI invocations named in the task, deduplicated in order."""
    text = str(task or "")
    if not text:
        return []
    raw_candidates: list[str] = []
    for m in re.finditer(r"`([^`\n]{1,240})`", text):
        raw_candidates.append(m.group(1))
    for m in re.finditer(
            r"(?im)^\s*(?:Command|Run|Invoke|Executable)\s*:\s*([^\n]{1,240})$",
            text):
        raw_candidates.append(m.group(1))
    for m in re.finditer(
            r"(?<![\w./-])((?:python(?:\d+(?:\.\d+)?)?|node)\s+"
            r"[^\s`\"']+\.[A-Za-z0-9]+[^\n`'\"]*)", text):
        raw = m.group(1)
        raw = re.split(
            r"\s+(?=(?:prints?|outputs?|displays?|returns?|should|must|so|"
            r"and|with|when|from|to)\b)", raw, maxsplit=1,
            flags=re.IGNORECASE)[0]
        raw_candidates.append(raw)
    out: list[tuple[list[str], str]] = []
    seen: set[tuple[str, ...]] = set()
    for raw in raw_candidates:
        parsed = _cli_parse_command(raw, root=root)
        if parsed is None:
            continue
        argv, script = parsed
        key = tuple(argv)
        if key in seen:
            continue
        seen.add(key)
        out.append((argv, script))
        if len(out) >= 4:
            break
    return out


def _cli_expected_literals(task: str) -> list[str]:
    out: list[str] = []
    for m in _CLI_LITERAL_RE.finditer(str(task or "")):
        lit = m.group(1).strip()
        if not lit or lit in out:
            continue
        if re.search(r"\.(?:py|js|mjs|cjs)\b", lit):
            continue
        out.append(lit)
        if len(out) >= 3:
            break
    return out


def _read_cli_text(root: Path, rel: str, after_by_file: dict | None) -> str:
    if after_by_file:
        for key, text in after_by_file.items():
            if _same_rel(str(key), rel):
                return str(text or "")
    try:
        path = Path(root) / rel
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return ""


def _cli_script_rel(root: Path, script: str) -> str:
    raw = str(script or "").strip().strip("`'\"")
    if not raw:
        return ""
    try:
        p = Path(raw).expanduser()
        if p.is_absolute():
            p = p.resolve()
            try:
                return p.relative_to(Path(root).resolve()).as_posix()
            except ValueError:
                return ""
        return fileio.normalise_rel(raw)
    except (OSError, ValueError):
        return ""


_CLI_VALIDATE_SUFFIXES = (".py", ".pyw", ".sh")

_FULL_TEST_RUNNER_NAMES = frozenset({
    "run_local_full_pytest.sh",
    "run_local_full_pytest.py",
    "run_full_pytest.sh",
    "run_full_pytest.py",
})


def _cli_help_requested(argv) -> bool:
    return any(str(tok) in ("--help", "-h") for tok in (argv or ()))


def _is_full_test_runner_command(argv, rel: str = "") -> bool:
    """True for full test-suite runners the internal CLI probe must not run
    without an explicit --help (run_local_full_pytest.sh, pytest, ...)."""
    toks = [str(t) for t in (argv or ())]
    i = 0
    while i < len(toks) and "=" in toks[i] and not toks[i].startswith("-"):
        i += 1
    candidates = [str(rel or "")] if rel else []
    candidates.extend(toks[i:i + 2])
    names = {Path(tok).name.lower() for tok in candidates if tok}
    if names & _FULL_TEST_RUNNER_NAMES:
        return True
    if i >= len(toks):
        return False
    head = Path(toks[i]).name.lower()
    if head in ("pytest", "pytest.exe", "pytest.cmd",
                "py.test", "py.test.exe", "py.test.cmd"):
        return True
    if re.fullmatch(r"python(?:\d+(?:\.\d+)?)?(?:\.exe)?", head):
        for j in range(i + 1, min(len(toks), i + 4)):
            if toks[j] == "-m" and j + 1 < len(toks):
                mod = Path(toks[j + 1]).name.lower()
                return mod in ("pytest", "py.test")
            if not toks[j].startswith("-"):
                break
    return False


def _is_package_library_script(rel: str) -> bool:
    """True for an installed-package library module, never a CLI entrypoint."""
    text = str(rel or "").replace("\\", "/").strip("/")
    if not text:
        return False
    parts = [p for p in text.split("/") if p]
    if not parts:
        return False
    suffix = Path(text).suffix.lower()
    if suffix not in (".py", ".pyw"):
        return False
    return ("pedacito" in parts[:-1]) and parts[-1].lower() != "__main__.py"


def _read_cli_candidate_text(root: Path, run_base: Path, rel: str,
                             after_by_file: dict | None) -> str:
    text = _read_cli_text(root, rel, after_by_file)
    if text:
        return text
    try:
        path = Path(run_base) / rel
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return ""


def _is_genuine_cli_script(root: Path, rel: str, content: str) -> bool:
    suffix = Path(rel).suffix.lower()
    if suffix not in _CLI_VALIDATE_SUFFIXES:
        return False
    # An installed-package library module (`pedacito/*.py` other than
    # `__main__.py`) is never a standalone CLI entrypoint: `python <file>`
    # cannot run it (its relative imports need the package context), so a
    # worker/main guard inside it must never make the static CLI gate fire
    # (WP-9903: bare `browser.py` prose matched to `pedacito/browser.py`).
    if _is_package_library_script(rel):
        return False
    if _is_cli_script_entrypoint(root, rel, content):
        return True
    if suffix in (".py", ".pyw") and content \
            and _CLI_MARKER_RE.search(content):
        return True
    return False


def _resolve_edited_cli_script(root: Path, rel: str, files_set: set[str],
                               after_by_file: dict | None,
                               run_base: Path) -> str:
    """Resolve a prompt's bare/subpath script token to an edited file.

    Exact match wins; otherwise match by suffix (`rel == bare` or
    `rel.endswith('/' + bare)`), preferring a unique (or all) real CLI-marker
    candidate over package library / static assets.
    """
    if not rel:
        return ""
    want_key = fileio.path_key(rel)
    exact = [f for f in files_set
             if fileio.path_key(str(f or "")) == want_key]
    if exact:
        return sorted(exact)[0]
    bare = str(rel).replace("\\", "/").lstrip("./")
    matches = []
    for raw in files_set:
        norm = str(raw or "").replace("\\", "/").lstrip("./")
        if norm == bare or norm.endswith("/" + bare):
            matches.append(str(raw))
    matches = sorted(set(matches))
    if not matches:
        return ""
    if len(matches) == 1:
        return matches[0]

    def _cli_match(path: str) -> bool:
        content = _read_cli_candidate_text(root, run_base, path, after_by_file)
        if not content:
            return False
        if _is_genuine_cli_script(root, path, content):
            return True
        return bool(Path(path).suffix.lower() in _CLI_VALIDATE_SUFFIXES
                    and _CLI_MARKER_RE.search(content))

    cli_matches = [f for f in matches if _cli_match(f)]
    if len(cli_matches) == 1:
        return cli_matches[0]
    if cli_matches and len(cli_matches) == len(matches):
        return cli_matches[0]
    return cli_matches[0] if cli_matches else matches[0]


def _rewrite_cli_script_arg(argv: list[str], script: str,
                            rel: str) -> list[str]:
    """Replace the parsed script token with the resolved project-relative path."""
    target = str(script or "").strip()
    rel_s = str(rel or "").strip()
    if not target or not rel_s or target == rel_s:
        return list(argv or ())
    out = list(argv or ())
    for i, tok in enumerate(out):
        text = str(tok)
        if text == target or text.strip("./") == target.strip("./"):
            out[i] = rel_s
            break
    return out


def cli_target_files(root: Path, task: str, files,
                     after_by_file: dict | None = None) -> list[str]:
    """Project files that carry the CLI behavior the task requested."""
    if not task_requests_cli_behavior(task):
        return []
    wanted = {fileio.path_key(str(f)) for f in (files or ()) if str(f)}
    explicit = {_cli_script_rel(root, s)
                for _argv, s in _cli_commands_from_task(task, root=root)}
    explicit = {r for r in explicit if r}
    out: list[str] = []
    seen: set[str] = set()
    for raw in list(files or ()) + sorted(explicit):
        rel = fileio.normalise_rel(str(raw or ""))
        if not rel or fileio.path_key(rel) in seen:
            continue
        try:
            if not _same_rel(rel, raw):
                continue
        except Exception:
            pass
        in_files = fileio.path_key(rel) in wanted
        is_explicit = any(_same_rel(rel, e) for e in explicit)
        if is_explicit and not in_files:
            continue
        text = _read_cli_text(root, rel, after_by_file)
        if not text:
            continue
        if not _is_cli_script_entrypoint(root, rel, text):
            continue
        if is_explicit or _CLI_MARKER_RE.search(text):
            out.append(rel)
            seen.add(fileio.path_key(rel))
        if len(out) >= 4:
            break
    return out


def validate_requested_cli_behavior(root, task: str, files,
                                    *, cfg=None,
                                    after_by_file: dict | None = None,
                                    run_root=None) -> list[tuple[str, str]]:
    """Execute the CLI behavior a task explicitly requests; concrete
    failures feed the repair loop. Returns [(file, problem), ...]."""
    if not task_requests_cli_behavior(task):
        return []
    if bool(getattr(cfg, "safe_mode", False)):
        return []
    root = Path(root)
    run_base = Path(run_root or root)
    files_set = {fileio.normalise_rel(str(f or "")) for f in (files or ())
                 if str(f or "")}
    if after_by_file:
        for key in after_by_file:
            rel = fileio.normalise_rel(str(key or ""))
            if rel:
                files_set.add(rel)
    if not files_set:
        return []
    raw_commands = _cli_commands_from_task(task, root=root)
    commands: list[tuple[list[str], str, bool]] = []
    for argv, script in raw_commands:
        rel = _cli_script_rel(root, script)
        if not rel:
            continue
        suffix = Path(rel).suffix.lower()
        # Static assets and browser/data modules are never standalone CLI
        # scripts: skip them entirely in this gate (never false gate_error).
        if suffix not in _CLI_VALIDATE_SUFFIXES:
            continue
        related = any(_same_rel(rel, f) for f in files_set)
        resolved = _resolve_edited_cli_script(
            root, rel, files_set, after_by_file, run_base)
        if resolved:
            rel = resolved
            related = True
        if not related:
            continue
        content = _read_cli_candidate_text(
            root, run_base, rel, after_by_file)
        if content:
            if not _is_genuine_cli_script(root, rel, content):
                continue
        else:
            # A resolved package library/asset is never treated as a CLI
            # script; a genuinely missing standalone .py/.sh keeps the honest
            # missing-script failure below.
            if _is_package_library_script(rel):
                continue
        if not (run_base / rel).is_file():
            return [(rel, f"requested CLI behavior failed: CLI script "
                          f"`{rel}` does not exist after the edit")]
        commands.append((_rewrite_cli_script_arg(argv, script, rel),
                         rel, False))
        if len(commands) >= 2:
            break
    target_files = cli_target_files(root, task, sorted(files_set),
                                    after_by_file=after_by_file)
    fallback_help = False
    if not commands:
        fallback_help = True
        for rel in target_files[:2]:
            if Path(rel).suffix.lower() not in _CLI_VALIDATE_SUFFIXES:
                continue
            content = _read_cli_candidate_text(
                root, run_base, rel, after_by_file)
            if not _is_genuine_cli_script(root, rel, content):
                continue
            if not (run_base / rel).is_file():
                continue
            low = rel.lower()
            if low.endswith((".py", ".pyw")):
                commands.append(([sys.executable, rel, "--help"], rel, True))
            elif low.endswith(".sh"):
                commands.append((["bash", rel, "--help"], rel, True))
    if not commands:
        return []
    literals = _cli_expected_literals(task) if not fallback_help else []
    requested_flags = sorted(set(_CLI_FLAG_RE.findall(str(task or ""))))
    try:
        from .. import runner
        from .. import safety
    except Exception:
        return []
    findings: list[tuple[str, str]] = []
    for argv, rel, is_help in commands:
        # Internal short-timeout probe: never auto-promote to a detached
        # background job (that path is for long-lived model commands, not
        # harness validation), and never launch a full test-suite runner
        # without an explicit --help.
        if _is_full_test_runner_command(argv, rel) \
                and not (is_help or _cli_help_requested(argv)):
            continue
        try:
            res = runner.run_project_command(
                run_base, argv, timeout=8, auto_background_after=0)
        except Exception as exc:
            findings.append((
                rel, f"requested CLI behavior failed for `{rel}`: "
                     f"{type(exc).__name__}: {str(exc)[:240]}"))
            continue
        out = "\n".join(str(res.get(k) or "")
                        for k in ("stdout", "stderr")).strip()
        display = str(res.get("command") or " ".join(argv))
        reasons: list[str] = []
        if not res.get("ok"):
            code = res.get("exit_code", "?")
            reasons.append(f"command `{display}` exited {code}")
            tb = str(res.get("traceback_summary") or "").strip()
            if tb:
                reasons.append(tb[:900])
            concrete: list[str] = []
            for ln in out.splitlines():
                if re.search(
                        r"(?i)\b(?:traceback|nameerror|f821|unreachable|"
                        r"undefined name|attributeerror|typeerror|importerror|"
                        r"modulenotfounderror|error:|failed|invalid choice|"
                        r"unrecognized arguments|usage:)\b", ln):
                    if ln.strip() and ln.strip() not in concrete:
                        concrete.append(ln.strip()[:240])
            tail = [ln for ln in out.splitlines() if ln.strip()][-10:]
            for ln in tail:
                if ln.strip() not in concrete:
                    concrete.append(ln.strip()[:240])
            if concrete:
                reasons.append("concrete output:\n" + "\n".join(
                    concrete[:16]))
        else:
            for lit in literals:
                if lit not in out:
                    reasons.append(
                        f"output did not contain the requested text {lit!r}")
            if is_help and fallback_help and requested_flags:
                missing = [f for f in requested_flags if f not in out]
                if missing:
                    reasons.append(
                        "`--help` output does not mention requested "
                        "option(s): " + ", ".join(missing[:8]))
        if reasons:
            msg = (f"requested CLI behavior failed for `{rel}`: "
                   + "; ".join(reasons))
            msg = safety.redact(msg)[:1800]
            findings.append((rel, msg))
    return findings


def incremental_eligible(agent, task: str) -> bool:
    """True when this task is multi-hunk/multi-file enough to use the
    symbol-anchored microloop. Single-target edits keep the ordinary
    one-reply path: the extra intent call would only add latency."""
    if not bool(getattr(agent.cfg, "incremental_edit_loop", True)):
        return False
    tracker = getattr(agent, "requirements", None)
    edits = [r for r in getattr(tracker, "items", ())
             if getattr(r, "is_edit", False)]
    if len(edits) >= 2:
        return True
    text = getattr(agent, "task_targets", None) or task or ""
    if len(agent._task_file_targets(text)) >= 2:
        return True
    names: set[str] = set()
    for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", text)[:48]:
        if len(tok) < 3 or tok.lower() in {
                "the", "and", "for", "with", "this", "that", "from",
                "into", "file", "files", "code", "test", "tests"}:
            continue
        try:
            if agent.index.find_symbol(tok):
                names.add(tok)
        except Exception:
            pass
    return len(names) >= 2

def intent_source(agent, gathered: str, *, max_source_tokens: int | None = None) -> str:
    """Gathered source trimmed for the intent-planner call (token-budgeted
    by the same utility packer the answer phase uses)."""
    est = getattr(agent.client, "estimate_tokens", None) or estimate_tokens
    if max_source_tokens is not None:
        limit = max(0, int(max_source_tokens))
    else:
        ctx = int(getattr(agent.cfg, "context_tokens", 0) or 0)
        limit = max(256, int((ctx - 1200) * 0.55)) if ctx > 0 else 1500
    src, _dropped = _trim_gathered(
        gathered or "(nothing was looked up)",
        lambda t: est(t) > limit,
        requirements=getattr(agent, "requirements", None),
        diagnostics=(agent.valid_active_diagnostics()
                     if hasattr(agent, "valid_active_diagnostics")
                     else getattr(agent, "active_diagnostics", None)),
        index=agent.index)
    return src

def plan_edit_intents(agent, task: str, gathered: str,
                      verbose: bool = False) -> list[dict]:
    """Ask for the structured `[{file, symbol, intended_change}]` plan.

    One small greedy call. An empty/unparseable reply returns [] so the
    caller can fall back to the ordinary answer path; no failure here can
    block a task."""
    if agent._task_budget_exceeded("edit-intent plan"):
        return []
    try:
        repo_map, _tier = agent._map(task)
    except Exception:
        repo_map = ""
    est = getattr(agent.client, "estimate_tokens", None) or estimate_tokens
    plan_budget = min(int(getattr(agent.cfg, "max_tokens_answer", 3000) or 3000), 1200)
    ctx_tokens = int(getattr(agent.cfg, "context_tokens", 0) or 0)
    reserve_half = max(0, int(getattr(agent.cfg, "reserve_tokens", 0) or 0)) // 2
    tail_prompt = (f"PROJECT MAP\n\n{repo_map}\n\n"
                   f"SOURCE YOU REQUESTED\n\n\n\n"
                   f"TASK\n{task}\n\n"
                   "List the symbol-sized edits this task needs. JSON array only.")
    fixed_tok = est(INCREMENTAL_INTENT_SYSTEM) + est(tail_prompt) + 16
    if ctx_tokens > 0:
        avail_src = max(0, ctx_tokens - fixed_tok - min(plan_budget, 512) - reserve_half)
        try:
            source = agent._intent_source(gathered, max_source_tokens=avail_src)
        except TypeError:
            source = agent._intent_source(gathered)
    else:
        source = agent._intent_source(gathered)
    messages = [
        {"role": "system", "content": INCREMENTAL_INTENT_SYSTEM},
        {"role": "user", "content":
         f"PROJECT MAP\n\n{repo_map}\n\n"
         f"SOURCE YOU REQUESTED\n\n{source}\n\n"
         f"TASK\n{task}\n\n"
         "List the symbol-sized edits this task needs. JSON array only."},
    ]
    plan_budget = preflight_context_budget(
        agent.cfg, agent.client, messages, plan_budget,
        phase="planning", task=task,
        min_reply_tokens=min(plan_budget, 256),
        allow_shrink_reply=True,
    )
    try:
        agent._set_site("answer")
        text = agent._chat_at(
            "temperature_answer", messages,
            max_tokens=plan_budget,
            stream=False, **edit_generation_thinking_off(agent))
    except CancelledError:
        raise
    except LLMError as e:
        try:
            from .types import note_timeout_from_error as _note_to
            _note_to(agent.cfg, e)
        except Exception:
            pass
        if verbose:
            print(f"  [edit-intent plan failed ({type(e).__name__}); "
                  "using the ordinary answer path]", file=sys.stderr)
        return []
    intents = parse_edit_intents(text)
    agent._emit("edit_intents", count=len(intents),
               files=sorted({i["file"] for i in intents if i["file"]}))
    if verbose and intents:
        print(f"  [incremental edit plan: {len(intents)} symbol(s)]",
              file=sys.stderr)
    return intents

def resolve_edit_intent(agent, intent: dict):
    """Resolve one intent to (target, failure). `target` carries the file,
    symbol, exact 1-based line range and the planner's intended change."""
    raw_file = str(intent.get("file") or "").strip()
    symbol = str(intent.get("symbol") or "").strip()
    change = str(intent.get("intended_change") or "").strip()
    rel = agent.index.resolve_file(raw_file) if raw_file else None
    if not rel and raw_file:
        cand = fileio.normalise_rel(raw_file)
        if cand and ((agent.index.root / cand).exists()
                     or _create_intent(symbol)):
            rel = cand
    if not rel and symbol:
        hits = agent.index.find_symbol(symbol)
        files = {c.file for c in hits if c.file}
        if len(files) == 1:
            rel = files.pop()
    if not rel:
        return None, Result(
            False, raw_file or symbol,
            f"edit intent cannot be resolved to a project file "
            f"(file={raw_file!r}, symbol={symbol!r})")

    # B8: a binary asset `generate_image` already wrote in this run is
    # complete. An intent to "edit" it is a no-op confirmation, not a
    # failure and not a text write into the image bytes.
    from ..edits.validate_targets import generated_asset_text_skip
    skip = generated_asset_text_skip(
        rel, getattr(agent.cfg, "_task_generated_images", None) or ())
    if skip:
        return {"file": rel, "symbol": "", "start": 0, "end": 0,
                "intended_change": change, "already_generated": True,
                "skip_note": skip}, None

    # BUG-008: a create intent still must resolve to a safe, project-contained,
    # non-binary path -- an escaping RELATIVE path (``../..``) or a binary
    # asset is refused here, before any hunk is prompted for or applied. A
    # genuine external absolute/`~` path is NOT refused: it is an external edit
    # target that `apply_edits` routes through `_apply_external_group` ->
    # CAT_EXTERNAL_WRITE at apply time (R-502), so only the binary-asset
    # refusal still applies to it.
    if _create_intent(symbol):
        from .. import security as security_mod
        from ..edits import binary_asset_text_refusal as _binary_refusal
        from ..edits.validate_targets import is_external_edit_target
        if not is_external_edit_target(Path(agent.index.root).resolve(), rel):
            try:
                security_mod.resolve_safe_path(agent.index.root, rel)
            except security_mod.SecurityError as exc:
                return None, Result(False, rel, f"refused: {exc}")
        refusal = _binary_refusal(rel)
        if refusal:
            return None, Result(False, rel, refusal)

    path = agent.index.root / rel
    if _create_intent(symbol):
        if path.is_file():
            try:
                lines = fileio.read_lines(path)
            except OSError as e:
                return None, Result(False, rel, f"cannot read file: {e}")
            end = len(lines)
            if lines and lines[-1] == "" and len(lines) > 1:
                end -= 1
            start = 1
        else:
            start, end = 1, 0          # a new file: nothing to quote
        return {"file": rel, "symbol": "", "start": start, "end": end,
                "intended_change": change}, None

    same = [c for c in agent.index.find_symbol(symbol)
            if _same_rel(c.file, rel)]
    want = symbol.strip().lower()
    exact = [c for c in same if c.qualname.strip().lower() == want
             or c.qualname.strip().lower().endswith("." + want)]
    if len(exact) == 1:
        c = exact[0]
    elif len(same) == 1:
        c = same[0]                    # a method inside a whole-class chunk
    else:
        if path.is_file():
            # No index chunk for the symbol (definitions nested inside a
            # function, an IIFE or a closure are deliberately not indexed)
            # or several match in this file. The symbol-anchored hunk
            # cannot be positioned -- but failing the whole intent here
            # would strand work the planner already scoped. Fall back to
            # the WHOLE-FILE target: the model gets the file verbatim and
            # emits a plain quoted SEARCH/REPLACE block for it.
            agent._emit("incremental_edit_fallback", file=rel,
                       symbol=symbol,
                       reason=("no definition by that name in this file"
                               if not same else
                               f"{len(same)} definitions match"))
            try:
                lines = fileio.read_lines(path)
            except OSError as e:
                return None, Result(False, rel, f"cannot read file: {e}")
            end = len(lines)
            if lines and lines[-1] == "" and len(lines) > 1:
                end -= 1
            return {"file": rel, "symbol": "", "start": 1, "end": end,
                    "intended_change": change}, None
        if not same:
            why = "no definition by that name in this file"
        else:
            listing = ", ".join(f"{c.qualname} L{c.start}-{c.end}"
                                for c in same[:5])
            why = f"{len(same)} definitions match ({listing})"
        return None, Result(
            False, rel, f"edit intent symbol {symbol!r}: {why}")
    start = max(1, int(c.start or 1))
    end = int(getattr(c, "scope_end", 0) or c.end or start)
    return {"file": rel, "symbol": symbol, "start": start, "end": end,
            "intended_change": change}, None

def disk_line_count(agent, rel: str) -> int:
    """Lines of `rel` as it sits on disk, 0 when it is not there (a file
    this hunk would create) or unreadable."""
    try:
        path = agent.index.root / rel
        if not path.is_file():
            return 0
        return len(path.read_text(encoding="utf-8",
                                  errors="replace").splitlines())
    except (OSError, ValueError):
        return 0

def shell_satisfied(agent, rel: str, reply: str) -> bool:
    """BUG-207: True when a gather-phase shell mutation already made this
    target's edit and the model CONFIRMS it by emitting only no-op blocks
    (SEARCH == REPLACE) for this file. `tool_run` feeds the mutation ledger
    (cfg._task_mutations) and refreshes the index, so the file on disk is
    already correct; a no-op block is the model saying "it matches". Honor
    that instead of failing the target for "no usable block". A reply with
    any real block is not a confirmation and takes the normal path."""
    muts = getattr(agent.cfg, "_task_mutations", None) or ()
    if not any(_same_rel(m, rel) for m in muts):
        return False
    discards: list = []
    if _svc.parse_edits(reply, discards=discards):
        return False
    return any(_same_rel(d, rel) for d in discards)

def top_level_names(agent, rel: str) -> set:
    """BUG-208: the definition names a file currently exposes (qualified
    and bare). Used to reconcile that a whole-file append survives the
    later hunks that edit the same file -- the per-hunk gate verifies the
    hunk, not the final file contract."""
    try:
        units = agent.index.in_file(rel)
    except Exception:
        return set()
    names: set = set()
    for c in units:
        if c.kind in ("module", "reference"):
            continue
        q = getattr(c, "qualname", "") or ""
        if q:
            names.add(q)
            names.add(q.rsplit(".", 1)[-1])
    return names

def _incremental_reply_problem(agent, reply: str, rel: str,
                               symbol: str) -> tuple[str, str]:
    """Deterministic classification of a missing/malformed edit reply.

    Returns ``("ok", "")`` when the reply carries a block for ``rel``;
    otherwise ``(kind, detail)`` with kind one of ``prose_only``,
    ``malformed``, ``wrong_target`` or ``empty``. Sorting malformed reports
    keeps a replayed transcript's diagnostic identical across runs."""
    check_reply = _without_generated_asset_blocks(agent, reply)
    parsed = _svc.parse_edits(check_reply)
    mine = [b for b in parsed if _same_rel(b.file, rel)]
    others = [b for b in parsed if not _same_rel(b.file, rel)]
    malformed = sorted(
        dict.fromkeys(malformed_blocks(check_reply, len(parsed))))
    if mine:
        if malformed:
            bad = [m for m in malformed if _same_rel(m[0], rel)] or malformed
            return "malformed", f"{bad[0][0]}: {bad[0][1]}"
        return "ok", ""
    if malformed:
        bad = [m for m in malformed if _same_rel(m[0], rel)] or malformed
        return "malformed", f"{bad[0][0]}: {bad[0][1]}"
    if others:
        got = ", ".join(sorted({b.file for b in others}))
        return "wrong_target", got
    if str(reply or "").strip():
        snippet = " ".join(str(reply).split())[:180]
        return "prose_only", snippet
    return "empty", ""


def _incremental_diagnostic_findings(agent, results,
                                     existing=()) -> list:
    """Concrete post-edit diagnostics over dry-applied Python buffers.

    This adds the static findings verify.check does not produce: unreachable
    statements (e.g. a duplicate return left after the fixed return) and,
    when the configured static gate is off or missed it, undefined-name
    (F821 / runtime NameError) lines. Each is a real error finding fed into
    the bounded correction prompt, never a silent accept."""
    from ..verify import Finding
    out: list = []
    existing_low = "\n".join(
        str(getattr(f, "message", "") or f) for f in (existing or ())).lower()
    for r in results or ():
        if not getattr(r, "ok", False) or not getattr(r, "file", ""):
            continue
        rel = str(r.file)
        if not rel.lower().endswith((".py", ".pyw")):
            continue
        after = getattr(r, "after", None)
        if after is None:
            continue
        before = getattr(r, "before", None) or ""
        try:
            tree_after = ast.parse(after)
            tree_before = ast.parse(before)
        except (SyntaxError, ValueError):
            continue
        new_msgs: list[str] = []
        try:
            r_u = diagnostics_mod.unreachable_statements(tree_after, rel)
            b_u = diagnostics_mod.unreachable_statements(tree_before, rel)
            new_msgs.extend(
                diagnostics_mod.new_findings({rel: b_u},
                                              {rel: r_u}).get(rel, []))
        except Exception:
            pass
        undef_fn = getattr(diagnostics_mod, "_undefined_names", None)
        if callable(undef_fn):
            try:
                r_d = undef_fn(tree_after, rel)
                b_d = undef_fn(tree_before, rel)
                undef_new = diagnostics_mod.new_findings(
                    {rel: b_d}, {rel: r_d}).get(rel, [])
                if undef_new and not (
                        "f821" in existing_low
                        or "undefined name" in existing_low):
                    new_msgs.extend(undef_new)
            except Exception:
                pass
        if not new_msgs:
            continue
        uniq: list[str] = []
        for msg in new_msgs:
            if msg not in uniq:
                uniq.append(msg)
        m = re.search(r":(\d+):", uniq[0])
        line = int(m.group(1)) if m else 0
        has_unreachable = any("unreachable" in x.lower() for x in uniq)
        has_undef = any("undefined name" in x.lower() or "f821" in x.lower()
                        for x in uniq)
        intro = []
        if has_undef:
            intro.append(
                "undefined name(s) -- an F821 static error that becomes a "
                "runtime NameError; import or define every name at the "
                "point it is used")
        if has_unreachable:
            intro.append(
                "unreachable statement after return/raise (for example a "
                "leftover duplicate return); remove the unreachable code")
        out.append(Finding(
            "static", "error", rel,
            ("this edit introduces concrete verification failures: "
             + "; ".join(intro) + ":\n"
             + "\n".join(f"- {x}" for x in uniq[:12])),
            line=line))
    return out


def incremental_correction_prompt(rel: str, symbol: str, *, task: str = "",
                                  intended_change: str = "",
                                  problems: str = "",
                                  findings_text: str = "",
                                  source: str = "",
                                  fresh_source: bool = True) -> str:
    """Bounded, target-specific correction prompt for a rejected hunk."""
    name = f"{rel}:{symbol or '(file)'}"
    header = f"--- FILE: {rel}"
    if symbol:
        header += f" SYMBOL {symbol}"
    if symbol:
        example = (
            f"{header}\n<<<<<<< SEARCH\n=======\n"
            f"...the complete new {symbol}...\n>>>>>>> REPLACE")
    else:
        example = (
            f"{header}\n<<<<<<< SEARCH\n"
            f"...exact current lines from {rel}...\n=======\n"
            f"...the replacement lines...\n>>>>>>> REPLACE")
    detail = "\n".join(x for x in (
        str(problems or "").strip(),
        str(findings_text or "").strip()) if x).strip()
    notes: list[str] = []
    low = detail.lower()
    if ("f821" in low or "undefined name" in low
            or "nameerror" in low or "name '{" in low):
        notes.append(
            "Undefined names are runtime NameErrors too: import or define "
            "the missing name at the point it is used.")
    if "unreachable" in low or "duplicate return" in low:
        notes.append(
            "Remove the unreachable duplicate return/statement after the "
            "earlier return.")
    src_block = ""
    if str(source or "").strip():
        label = ("CURRENT TARGET CONTENT (re-read from disk before this "
                 "retry; quote exactly from here):"
                 if fresh_source else
                 "CURRENT TARGET CONTENT (from disk; quote exactly from "
                 "here):")
        src_block = f"\n\n{label}\n{source}"
    missing = detail or ("the reply did not contain a usable edit block "
                         "for this target")
    text = (
        f"THE HUNK FOR {name} WAS REJECTED before writing:\n"
        f"{missing}\n\n"
        f"TARGET: file={rel} symbol={symbol or '(whole file)'}\n"
        f"intended change: {intended_change or task}\n"
        "Expected edit representation: EXACTLY ONE search/replace block for "
        "THIS target only (no prose-only reply and no other file). Emit it "
        f"like this:\n{example}\n"
        + ("\n".join(notes) + "\n" if notes else "")
        + "Copy SEARCH text exactly from the current source below, or use "
          "the SYMBOL anchor with an EMPTY SEARCH and the full new "
          "definition. No other text."
        + src_block)
    return text[:12000]


def _refresh_incremental_target(agent, intent: dict, rel: str, symbol: str,
                                start: int, end: int) -> tuple[str, str, int, int]:
    """Re-resolve and re-read the target from disk before a retry.

    An earlier mutation (a gather write, another target in the batch, or a
    hunk that already landed) can move lines or change the target's bytes.
    Reading the current bytes again keeps the correction prompt grounded in
    the real file instead of the stale first snapshot."""
    try:
        from .. import index as index_mod
        path = agent.index.root / rel
        if path.is_file():
            index_mod.reindex_file(agent.index, rel, agent.cfg, save=False)
    except Exception:
        pass
    try:
        fresh, failure = agent._resolve_edit_intent(intent)
        if fresh is not None and _same_rel(fresh.get("file", ""), rel):
            start = fresh.get("start", start)
            end = fresh.get("end", end)
            symbol = fresh.get("symbol", symbol) or symbol
    except Exception:
        pass
    try:
        source = (agent._fetch_exact_span(rel, start, end)
                  if end >= start else "")
    except Exception:
        source = ""
    if not source:
        source = (f"{rel} lines {start}-{end}: (this file does not "
                  "exist yet; the REPLACE body is its full contents)")
    return source, symbol, start, end


def check_incremental_hunk(agent, task: str, gathered: str, rel: str,
                            symbol: str, reply: str):
    """Dry-apply ONE target's hunks, then run verify.py and the AST gate.

    Several blocks for the SAME file are applied in order (the apply
    path already sequences them against the evolving buffer): appending
    tests is the commonest two-block shape, and rejecting it outright
    stranded the feature half-implemented (BUG-206). Blocks for any
    OTHER file still refuse -- the microloop owns one target at a time."""
    from .. import verify as verify_mod
    # B8: a confirmation block for an image this run already generated is not
    # part of this hunk's edit set (it would otherwise read as another file).
    check_reply = _without_generated_asset_blocks(agent, reply)
    shape, shape_detail = _incremental_reply_problem(
        agent, reply, rel, symbol)
    if shape == "malformed":
        return [Result(
            False, rel,
            f"incremental edit for {rel}:{symbol or '(file)'} contained a "
            f"malformed edit block: {shape_detail}")], []
    parsed = _svc.parse_edits(check_reply)
    mine = [b for b in parsed if _same_rel(b.file, rel)]
    others = [b for b in parsed if not _same_rel(b.file, rel)]
    if not mine:
        if shape == "prose_only":
            return [Result(
                False, rel,
                f"incremental edit for {rel}:{symbol or '(file)'} contained "
                f"no edit block (prose-only reply: {shape_detail!r}); expected "
                "exactly one search/replace block for this target")], []
        got = ", ".join(sorted({b.file for b in parsed})) or "none"
        return [Result(
            False, rel,
            f"incremental edit for {rel}:{symbol or '(file)'} must contain "
            f"at least one search/replace block; got blocks for: {got}")], []
    if others:
        return [Result(
            False, rel,
            f"incremental edit targeted {others[0].file!r}, but the "
            f"current symbol is in {rel}")], []
    for block in mine:
        if symbol and block.symbol:
            bw, tw = block.symbol.strip().lower(), symbol.strip().lower()
            if not (bw == tw or bw.endswith("." + tw) or tw.endswith("." + bw)):
                return [Result(
                    False, rel,
                    f"incremental edit anchored {block.symbol!r}, but the "
                    f"current target is {symbol!r}")], []
        if symbol and not block.symbol and not block.lines \
                and not block.search.strip():
            return [Result(
                False, rel,
                "an empty SEARCH without a SYMBOL/LINES anchor would replace "
                f"the WHOLE file; target {symbol!r} with a SYMBOL header")], []
        if symbol and not block.symbol and block.lines:
            # `LINES 1-171` of a 171-line file is a whole-file rewrite wearing
            # a range anchor: the symbol-sized target this loop asked for is
            # gone, and the answer token cap cuts the copied file mid-definition
            # -- which is how one run lost a class and a factory on a retry.
            first, last = block.lines
            total = agent._disk_line_count(rel)
            if (total >= 40 and first <= 2
                    and (last - first + 1) * 4 >= total * 3):
                return [Result(
                    False, rel,
                    f"this block replaces lines {first}-{last} of a {total}-"
                    f"line file -- that is the WHOLE file, for one definition "
                    f"({symbol!r}). Re-emit it anchored on the symbol, with "
                    f"the full new definition as the body and no SEARCH "
                    f"section at all:\n"
                    f"<<<<<<< SYMBOL {rel} :: {symbol}\n"
                    f"...the complete new {symbol}...\n"
                    f">>>>>>> END_SYMBOL\n"
                    f"Never copy a whole file into a reply: it runs past the "
                    f"output limit and is cut off mid-line.")], []
    results = agent._apply_once(check_reply, dry_run=True,
                                allow_whole_file=not symbol)
    # Run the syntax gate explicitly (verify.check also invokes it; the
    # duplicate is cheap and keeps this microloop's contract self-evident).
    # Coverage is a BATCH verdict: mid-batch, every clause the later
    # targets still owe looks unaddressed, so per-hunk coverage findings
    # are noise (and doubled the ledger, BUG-207). apply_edit_intents
    # checks coverage once, against the whole batch's edit evidence.
    syntax = verify_mod.check_syntax(results)
    findings = syntax + [
        f for f in verify_mod.check(agent, task, check_reply, results, gathered)
        if getattr(f, "kind", "") not in ("syntax", "coverage")]
    findings += _incremental_diagnostic_findings(
        agent, results, existing=findings)
    findings = verify_mod.dedupe_findings(findings)
    return results, findings

def incremental_receipt(rel: str, symbol: str, ok: bool,
                         reason: str = "", repairs: int = 0) -> str:
    name = f"{rel}:{symbol}" if symbol else rel
    if ok:
        tail = f" (repaired {int(repairs)}x)" if repairs else ""
        return f"[EDITED {name}{tail}]"
    tail = f" -- {reason}" if reason else ""
    return f"[FAILED {name}{tail}]"


def _followup_file_key(agent, rel: str) -> str:
    root = getattr(getattr(agent, "index", None), "root", None)
    try:
        return fileio.path_key(fileio.normalise_rel(str(rel or "")), root=root)
    except Exception:
        return str(rel or "").replace("\\", "/").lower()


def _followup_norm_text(text: str) -> str:
    return "\n".join(
        line.rstrip() for line in str(text or "").replace("\r\n", "\n")
        .replace("\r", "\n").splitlines()).strip("\n")


def _followup_identifiers(text: str) -> set[str]:
    return set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", str(text or "")))


def _followup_defined_names(text: str) -> set[str]:
    return set(re.findall(
        r"(?m)^\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)",
        str(text or "")))


def _followup_symbol_source(text: str, name: str) -> str:
    """The definition block text for `name` (def/class) in `text`."""
    lines = str(text or "").splitlines()
    pat = re.compile(
        rf"^(\s*)(?:async\s+)?(?:def|class)\s+{re.escape(name)}\b")
    for index, line in enumerate(lines):
        if not pat.match(line):
            continue
        indent = len(line) - len(line.lstrip())
        body = [line]
        for nxt in lines[index + 1:]:
            if nxt.strip() and (len(nxt) - len(nxt.lstrip())) <= indent:
                break
            body.append(nxt)
        return "\n".join(body)
    return ""


def _followup_symbol_renames(before: str, after: str,
                             new_after: str) -> dict[str, str]:
    """Map primary-added definition names to matching follow-up rename targets.

    Conservative: only treats a change as a rename when the definition body
    is otherwise identical after substituting the symbol name. A deletion
    with an unrelated new definition still returns no mapping and is rejected.
    """
    before_defs = _followup_defined_names(before)
    after_defs = _followup_defined_names(after)
    new_defs = _followup_defined_names(new_after)
    missing = sorted((after_defs - before_defs) - new_defs)
    if not missing:
        return {}
    extras = sorted(new_defs - after_defs)
    if not extras:
        return {}
    mapping: dict[str, str] = {}
    used: set[str] = set()
    for old in missing:
        old_src = _followup_symbol_source(after, old)
        if not old_src:
            continue
        old_norm = re.sub(
            rf"\b{re.escape(old)}\b", "__renamed_symbol__",
            _followup_norm_text(old_src))
        for new in extras:
            if new in used:
                continue
            new_src = _followup_symbol_source(new_after, new)
            if not new_src:
                continue
            new_norm = re.sub(
                rf"\b{re.escape(new)}\b", "__renamed_symbol__",
                _followup_norm_text(new_src))
            if old_norm == new_norm:
                mapping[old] = new
                used.add(new)
                break
    return mapping


def _rollback_followup_write(agent, rel: str, target_path, pre_bytes,
                             *, existed_before: bool | None = None) -> None:
    """Undo a rejected follow-up write: restore prior bytes or unlink a newly
    created file, refresh/forget the index entry, and leave no prepared
    atomic_edits WAL state behind."""
    from .. import index as index_mod
    path = Path(target_path)
    if existed_before is False or (existed_before is None and pre_bytes is None):
        created = True
    else:
        created = False
    try:
        if not created:
            if pre_bytes is not None:
                fileio.write_bytes(path, pre_bytes)
                index_mod.reindex_file(agent.index, rel, agent.cfg,
                                       save=False)
        else:
            try:
                if path.exists() or path.is_symlink():
                    path.unlink()
            except OSError:
                pass
            forgot = False
            try:
                agent.index.forget(rel)
                forgot = True
            except Exception:
                forgot = False
            if not forgot:
                try:
                    index_mod.reindex_file(agent.index, rel, agent.cfg,
                                           save=False)
                except Exception:
                    pass
            created_keys = getattr(agent, "_task_created_keys", None)
            if isinstance(created_keys, set):
                root = getattr(getattr(agent, "index", None), "root", None)
                try:
                    created_keys.discard(fileio.path_key(rel, root=root))
                except Exception:
                    pass
    except Exception:
        pass
    # A committed atomic batch removes its WAL record itself, but a rejected
    # follow-up must also clear any leftover prepared transaction so a later
    # run cannot replay the discarded follow-up bytes over the restored file.
    try:
        from .. import journal as journal_mod
        journal_mod.recover_atomic(agent.index.root)
    except Exception:
        pass


def _build_followup_guard(agent, primary_results) -> dict:
    """Snapshot every successful primary edit so the optional coverage
    follow-up cannot silently revert/regress work that already landed."""
    guard: dict = {}
    for r in primary_results or ():
        if not getattr(r, "ok", False):
            continue
        rel = str(getattr(r, "file", "") or "").strip()
        if not rel:
            continue
        before = str(getattr(r, "before", "") or "")
        after = str(getattr(r, "after", "") or "")
        if not before and not after:
            continue
        key = _followup_file_key(agent, rel)
        guard.setdefault(key, []).append({
            "file": rel, "before": before, "after": after,
            "deleted": bool(getattr(r, "deleted", False)),
        })
    return guard


def _followup_regression_reason(agent, guard: dict, results) -> str:
    """Non-empty reason when a follow-up edit would undo a primary edit.

    Detects a full revert to the pre-primary content, removal of a definition
    a primary hunk introduced, reintroduction of an old definition/line a
    primary hunk removed, or dropping identifiers/content the primary added
    (e.g. changing `def f_renamed()` back to `def f()`)."""
    if not guard:
        return ""
    for r in results or ():
        if not getattr(r, "ok", False):
            continue
        rel = str(getattr(r, "file", "") or "").strip()
        if not rel:
            continue
        protected = guard.get(_followup_file_key(agent, rel))
        if not protected:
            continue
        if getattr(r, "deleted", False):
            return (f"follow-up edit for {rel} would delete a file with "
                    "an already-applied primary edit; keeping the primary "
                    "work")
        new_after = str(getattr(r, "after", "") or "")
        new_norm = _followup_norm_text(new_after)
        new_line_set = {ln.rstrip() for ln in new_after.splitlines()
                        if ln.strip()}
        new_ids = _followup_identifiers(new_after)
        new_defs = _followup_defined_names(new_after)
        for snap in protected:
            if snap.get("deleted"):
                continue
            before = str(snap.get("before") or "")
            after = str(snap.get("after") or "")
            if not after or before == after:
                continue
            if new_norm == _followup_norm_text(before):
                return (f"follow-up edit for {rel} would revert the "
                        "already-applied primary edit; keeping the primary "
                        "work")
            before_lines = {ln.rstrip() for ln in before.splitlines()
                            if ln.strip()}
            after_lines = {ln.rstrip() for ln in after.splitlines()
                           if ln.strip()}
            removed = before_lines - after_lines
            added = after_lines - before_lines
            before_defs = _followup_defined_names(before)
            after_defs = _followup_defined_names(after)
            renamed = _followup_symbol_renames(before, after, new_after)
            for name in sorted(after_defs - before_defs):
                if name not in new_defs and name not in renamed:
                    return (f"follow-up edit for {rel} would remove "
                            f"already-applied definition {name!r}; keeping "
                            "the primary edit")
            for name in sorted(before_defs - after_defs):
                if name in new_defs and name not in after_defs:
                    return (f"follow-up edit for {rel} would reintroduce "
                            f"the old definition {name!r} removed by the "
                            "primary edit; keeping the primary edit")
            for line in sorted(removed):
                if line in new_line_set:
                    return (f"follow-up edit for {rel} would reintroduce "
                            "a line the primary edit removed "
                            f"({line.strip()[:80]!r}); keeping the primary "
                            "edit")
            for line in sorted(added):
                stripped = line.strip()
                if not stripped or stripped.startswith(
                        ("#", "//", "/*", "*")):
                    continue
                ids = _followup_identifiers(line)
                missing_ids = ids - new_ids
                if missing_ids and renamed and missing_ids.issubset(set(renamed)):
                    # A legitimate rename of a primary-added symbol may also
                    # update call sites on lines the primary added. Accept it
                    # only when the new targets are present in the file.
                    if all(renamed[old] in new_ids for old in missing_ids):
                        missing_ids = set()
                if ids and missing_ids:
                    missing = ", ".join(sorted(missing_ids)[:3])
                    return (f"follow-up edit for {rel} would drop "
                            "content the primary edit added "
                            f"({stripped[:80]!r}; missing {missing}); "
                            "keeping the primary edit")
    return ""

def coverage_scope_keys(agent) -> set | None:
    """C4-M5: the file keys an OPTIONAL coverage follow-up may target.

    Only files the task explicitly named or the primary batch already
    touched/created are in scope. A clause that resolves to a foreign file
    (auto-grep found its term in unrelated code -- a docs task quoting
    `src/ui.js`) is dropped, not chased into an out-of-scope edit.

    Returns None when there is no signal at all (no task text and nothing
    touched), which disables the gate so a bare agent (some callers and tests
    construct one without a task) keeps the old behaviour."""
    root = getattr(getattr(agent, "index", None), "root", None)
    touched = {fileio.path_key(r, root=root)
               for r in (getattr(agent, "_coverage_edit_targets", None) or ())
               if r}
    text = (getattr(agent, "_coverage_task", "")
            or getattr(agent, "task_targets", None)
            or getattr(agent, "_targets_text", "")
            or str(getattr(getattr(agent, "cfg", None), "_task_text", "") or ""))
    named: set = set()
    if text:
        try:
            tokens = agent._task_file_targets(text)
        except Exception:
            tokens = set()
        files = list(getattr(getattr(agent, "index", None), "files", None) or ())
        for f in files:
            fk = fileio.path_key(f, root=root)
            for tok in tokens:
                if fk == tok or fk.endswith("/" + tok):
                    named.add(fk)
                    break
        # A task may name a file the batch will create (not yet indexed);
        # keep the bare token as a key so that creation stays in scope.
        named |= {fileio.path_key(t, root=root) for t in tokens}
    scope = touched | named
    if scope:
        # Backwards-compatible lower-case aliases: older callers/tests compare
        # against casefolded keys even on case-sensitive filesystems. The
        # case-aware keys above remain authoritative for coverage_intents.
        scope |= {key.lower() for key in scope}
    return scope or None

def coverage_intents(agent, reqs) -> list[dict]:
    """Deterministic follow-up intents for unaddressed edit clauses: no
    planner call. Each requirement's located anchors, its most specific
    symbol term, then its file terms are resolved against the index --
    first hit wins. A clause that resolves to nothing seeds nothing (its
    coverage warning stays advisory)."""
    intents: list[dict] = []
    seen: set[tuple[str, str]] = set()
    # WP-8103: a coverage follow-up may only target a file the task is allowed
    # to modify (its title, its reads, its own creations) minus hard-deny
    # paths. An out-of-scope follow-up (a clause that resolved to a foreign
    # file) is dropped, not chased.
    root = getattr(getattr(agent, "index", None), "root", None)
    try:
        allowlist = agent._write_allowlist()
    except Exception:
        allowlist = None
    allowed_keys = ({fileio.path_key(p, root=root) for p in allowlist}
                    if allowlist is not None else None)
    # C4-M5: an optional coverage follow-up may only target a file the task
    # named or the primary batch touched/created. A clause that resolves to a
    # foreign file (a docs task quoting src/ui.js) is dropped here, before any
    # hunk is prompted for.
    in_scope = coverage_scope_keys(agent)

    def add(rel: str, symbol: str, change: str, clause: str) -> None:
        # A code clause must not be "fixed" by editing a prose document.
        # A .md/.rst/.txt file that merely QUOTES the task text (a plan,
        # a report, notes) anchors greps and indexes its headings as
        # qualnames, so every resolution step can hand it to the repair
        # prompt -- which then rewrites the user's own prose to look like
        # an implementation (BUG-807, live: a CSS clause edited the
        # session's bug report). Only a clause that names the document
        # itself owes a document edit.
        if _is_prose_doc(rel) and not _clause_names_file(rel, clause):
            return
        if not rel:
            return
        # C4-M5: an out-of-scope file (not named by the task, not touched by
        # the batch) must not be edited by a coverage follow-up.
        rel_key = fileio.path_key(rel, root=root)
        if in_scope is not None and rel_key not in in_scope:
            return
        # Out-of-scope: a file outside the task write allowlist must not be
        # edited by a coverage follow-up (a new file is still allowed: the
        # allowlist only gates existing files).
        if allowed_keys is not None and rel_key not in allowed_keys \
                and (agent.index.root / rel).is_file():
            return
        key = (rel_key, symbol.strip().lower())
        if key in seen:
            # Several clauses can owe edits to the SAME whole page (a
            # remove + two inserts on index.html). Merge them into one
            # follow-up intent instead of asking the same file twice.
            if not symbol:
                for it in intents:
                    same = (fileio.path_key(it["file"], root=root),
                            str(it.get("symbol") or "").strip().lower())
                    if same == key:
                        if change and change not in it["intended_change"]:
                            it["intended_change"] += "; " + change
                        break
            return
        seen.add(key)
        intents.append({"file": rel, "symbol": symbol,
                        "intended_change": change})

    for req in reqs:
        before = len(intents)
        # A clause the answer DESCRIBED but no edit implements gets the
        # gap named in the intent itself, so the hunk prompt says exactly
        # what is owed instead of a generic clause repeat.
        change = (f"you described this in prose but no edit implements "
                  f"it: {req.text}"
                  if getattr(req, "prose_only", False) else req.text)
        # 1. A located anchor or displayed read names an exact span: the
        #    smallest definition covering it is the follow-up target.
        for rel, a, _b in req.anchors + req.read_spans:
            units = [c for c in agent.index.in_file(rel)
                     if c.kind not in ("module", "reference")
                     and c.start <= a <= (c.scope_end or c.end)]
            if units:
                unit = min(units, key=lambda c: c.nlines)
                add(rel, unit.qualname, change, req.text)
            else:
                add(rel, "", change, req.text)
            break
        if len(intents) > before:
            continue
        # 2. The clause's most specific term resolves to one definition.
        term = req.search_term()
        if term:
            hits = agent.index.find_symbol(term)
            files = {c.file for c in hits if c.file}
            if len(files) == 1:
                unit = min(hits, key=lambda c: c.nlines)
                add(unit.file, unit.qualname, change, req.text)
                continue
        # 3. A term names a file (exact reference or unique stem match):
        #    the whole file is the target, so a brand-new symbol can land.
        for t in req.terms:
            rel = agent.index.resolve_file(t)
            if not rel:
                low = t.lower()
                matches = [f for f in agent.index.files
                           if f.rsplit("/", 1)[-1]
                           .rpartition(".")[0].lower() == low]
                rel = matches[0] if len(matches) == 1 else None
            if rel:
                add(rel, "", change, req.text)
                break
        if len(intents) > before:
            continue
        # 4. A literal-copy clause on a page that was just edited has no
        #    symbol/file token to resolve, but its target is unambiguous:
        #    the same small HTML/CSS file this batch already touched. Send
        #    the quoted copy back to that file instead of leaving the
        #    clause as an advisory warning that never reaches the page.
        if req.literals:
            edited = list(getattr(agent, "_coverage_edit_targets", []) or [])
            web = [r for r in edited
                   if str(r).lower().endswith((".html", ".htm", ".css"))]
            for rel in (web or edited):
                add(rel, "", change, req.text)
                if len(intents) > before:
                    break
    return intents

def noop_edit_signature(reply: str, root=None) -> str:
    """C5-H6: a stable signature for a reply whose edit blocks are ALL no-ops.

    A no-op block changes nothing: its SEARCH equals its REPLACE (parse_edits
    drops those), or -- when `root` is given -- its SEARCH already matches a
    region whose text equals its REPLACE (the edit is already applied). A
    reply with any real edit block, or no blocks at all, returns "" so only a
    fully-no-op reply can stall. Two consecutive attempts that share the same
    non-empty signature are a stalled edit, not a re-anchor failure.
    """
    text = (reply or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return ""
    sigs: list[str] = []
    any_real = False
    for m in BLOCK_RE.finditer(text):
        search = m.group("search").removesuffix("\n")
        replace = m.group("replace").removesuffix("\n")
        raw_file = m.group("file").strip()
        fname = fileio.normalise_rel(raw_file)
        anchored = bool(_ANCHOR_RE.match(raw_file))
        if search == replace and search.strip():
            sigs.append(f"{fileio.path_key(fname, root=root)}:{search.strip()!r}")
            continue
        if anchored or not search.strip():
            # An anchored or whole-file block is a real edit shape, not this
            # stall; the loop's other gates judge it.
            any_real = True
            continue
        if root is None:
            any_real = True
            continue
        path = Path(root) / fname
        try:
            current = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            any_real = True
            continue
        span = locate(current, search, None)
        if span is not None and _replace_already_present(current, replace,
                                                         span.start):
            sigs.append(f"{fileio.path_key(fname, root=root)}:{search.strip()!r}")
            continue
        any_real = True
    if any_real or not sigs:
        return ""
    return "|".join(sigs)

def _micro_step_protocol_cap_active(agent) -> bool:
    """True only when the constrained micro_step ratchet is active.

    The legacy two_phase ladder keeps its historical shrinking retry ladder;
    the tighter single-reminder protocol bound is a WP-9801 micro_step
    reliability guard for 4B-9B / constrained loops.
    """
    cfg = getattr(agent, "cfg", None)
    modes = {
        str(getattr(cfg, "execution_mode", "") or "").strip().lower(),
        str(getattr(cfg, "_execution_loop", "") or "").strip().lower(),
    }
    return "micro_step" in modes


def apply_edit_intents(agent, task: str, gathered: str, intents: list[dict],
                       backup_dir=None, verbose: bool = False,
                       _followup: bool = False,
                       _primary_results: list | None = None):  # noqa: C901
    """Apply a planned intent list one symbol at a time.

    Each target is resolved against the CURRENT index/disk, its exact source
    is appended at the prompt tail, and the model emits exactly one hunk.
    The hunk is dry-applied and checked before anything is written; after a
    success the temporary source is gone from the next prompt (only a
    one-line receipt remains). Returns (results, reply, findings).

    After the batch, unaddressed edit clauses from the requirement ledger
    seed ONE bounded follow-up pass (`_followup` marks that pass so it never
    recurses again); each follow-up hunk pays the same dry-apply/verify gate
    and the same per-target retry ceiling, and a spent token budget stops
    it like any other call."""
    from .. import verify as verify_mod
    agent._set_site("answer")
    agent._creative_task = agent._creative_for(task)
    system = agent._answer_sys(task) + (
        "\n\nINCREMENTAL EDIT MODE: you are editing ONE symbol at a time. "
        "Emit exactly ONE search/replace block and nothing else. Prefer "
        "the SYMBOL anchor with EMPTY SEARCH and the FULL new definition "
        "in REPLACE; otherwise quote the exact current source. Do not "
        "repeat earlier hunks or edit any other symbol.")
    history = [
        {"role": "system", "content": system},
        {"role": "user", "content": f"TASK\n{task}"},
    ]
    results_all: list = []
    findings_all: list = []
    receipts: list[str] = []
    primary_guard = (_build_followup_guard(agent, _primary_results)
                     if _followup and _primary_results else {})
    attempts = 1 + max(0, min(int(getattr(agent.cfg, "repair_rounds", 2)
                                       or 0), 3))
    # A rejected hunk already spent its budget once: every re-ask gets a
    # smaller one (the repair-round discipline, BUG-218), so a model
    # re-emitting the same failing draft cannot burn the full cap each
    # attempt. Floor 2048 keeps one real block possible.
    full_answer = max(512, int(getattr(agent.cfg, "max_tokens_answer",
                                       40000) or 40000))
    total = len(intents)
    cli_requested = task_requests_cli_behavior(task)
    # BUG-007 / WP-8512: negative file constraints from the task forbid editing
    # pre-existing files (a blanket rule) or named deny paths. Refused before
    # any hunk is prompted for or written; `created_keys` grows with each file
    # THIS task creates, so a later micro-step in the same task may still edit
    # it under a "do not modify any existing file" rule.
    deny_paths, forbids_existing, exempt_paths = negative_file_scope(task)
    # `created_keys` is shared with `agent._task_created_keys` so the per-hunk
    # `apply_once` gate (which reads `cfg._task_text`, set during gather) also
    # knows which files THIS task created and does not re-refuse them.
    created_keys = getattr(agent, "_task_created_keys", None)
    if created_keys is None:
        created_keys = set()
        agent._task_created_keys = created_keys
    # BUG-304: distinct intents can resolve to the SAME target -- three
    # describe() titles that are not definitions each fall back to the
    # whole file. Re-asking a target an earlier hunk already wrote burns
    # calls, and the empty re-ask failed the whole batch ("3 of 4")
    # although every intended test was green. A resolved target already
    # applied in this batch is covered, not owed again.
    applied_targets: set[tuple[str, str]] = set()
    # BUG-208: definition names a whole-file hunk appended, per file. Every
    # later hunk on that file must keep them; one that drops them is
    # rejected and re-asked, so the batch cannot silently lose the append
    # (the per-hunk gate verifies the hunk, not the final file contract).
    appended: dict[str, set] = {}
    for n, intent in enumerate(intents, 1):
        target, failure = agent._resolve_edit_intent(intent)
        if target is None:
            results_all.append(failure)
            reason = (failure.message.split(":", 1)[-1].strip()
                      if failure and failure.message else "unresolved")
            receipts.append(agent._incremental_receipt(
                getattr(failure, "file", "") or str(intent.get("file")),
                str(intent.get("symbol") or ""), False, reason[:120]))
            agent._emit("incremental_edit", target=n, of=total, ok=False,
                       reason=reason[:160])
            continue
        if target.get("already_generated"):
            rel = target["file"]
            note = target.get("skip_note") or (
                "already generated by generate_image during gather")
            results_all.append(Result(True, rel, note))
            receipts.append(f"[ALREADY DONE {rel} -- {note}]")
            agent._emit("incremental_edit", target=n, of=total, ok=True,
                       skipped=True, reason="generate_image")
            if verbose:
                print(f"  [incremental {n}/{total}: {rel}: already generated "
                      "by generate_image; text edit skipped]", file=sys.stderr)
            continue
        rel = target["file"]
        symbol = target["symbol"]
        # BUG-007 / WP-8512: honor negative file constraints BEFORE prompting
        # or applying anything for this target.
        refusal = forbidden_target_refusal(
            agent, rel, deny_paths, forbids_existing,
            created_keys, exempt_paths)
        if refusal:
            results_all.append(Result(False, rel, refusal))
            receipts.append(agent._incremental_receipt(
                rel, symbol, False, refusal[:120]))
            agent._emit("incremental_edit", target=n, of=total, ok=False,
                        reason=refusal[:160])
            if verbose:
                print(f"  [incremental {n}/{total}: {rel}:"
                      f"{symbol or '(file)'} refused -- {refusal[:120]}]",
                      file=sys.stderr)
            continue
        target_key = (fileio.path_key(rel, root=agent.index.root),
                      symbol.strip().lower())
        if target_key in applied_targets:
            receipt = agent._incremental_receipt(rel, symbol, True)
            receipts.append(receipt)
            agent._emit("incremental_edit", target=n, of=total, ok=True,
                       dedup=True)
            if verbose:
                print(f"  [incremental {n}/{total}: {rel}:"
                      f"{symbol or '(file)'} already covered by an "
                      "earlier hunk in this batch]", file=sys.stderr)
            continue
        start, end = target["start"], target["end"]
        source = agent._fetch_exact_span(rel, start, end) if end >= start \
            else ""
        if not source:
            source = (f"{rel} lines {start}-{end}: (this file does not "
                      "exist yet; the REPLACE body is its full contents)")
        already = ("\n\nEDITS ALREADY VERIFIED (their source was removed "
                   "to save context):\n" + "\n".join(receipts)
                   if receipts else "")
        # Snapshot P immediately before requesting this symbol's hunk: a
        # successful repair collapses back here, so failed drafts and
        # diagnostic turns never poison the next symbol.
        prefix_index = len(history)
        target_msg = (
            already + f"\n\nINCREMENTAL TARGET {n}/{total}\n"
            f"file: {rel}\nsymbol: {symbol or '(whole file)'}\n"
            f"intended change: {target['intended_change'] or task}\n\n"
            "EXACT CURRENT SOURCE (fresh from disk, numbered like a "
            "`read`; ignore the line-number prefixes):\n"
            f"{source}\n\n"
            "Emit EXACTLY ONE search/replace block for THIS target now. "
            "Use `--- FILE: " + rel + (" SYMBOL " + symbol if symbol
                                       else "") +
            "` with an EMPTY SEARCH and the full new definition in "
            "REPLACE, or quote the exact lines in SEARCH. No other text "
            "and no other block.")
        msgs = history + [{"role": "user", "content": target_msg}]
        last_results: list = []
        last_findings: list = []
        last_reason = ""               # why the last draft was rejected
        last_noop_sig = ""             # C5-H6: signature of the last no-op reply
        # WP-9801: bound repetitive edit-protocol reminders per target. Each
        # distinct protocol failure gets at most ONE crisp correction prompt;
        # a model repeating the same prose/malformed shape fails cleanly
        # instead of looping three times.
        protocol_limiters: dict[str, guards_mod.MicroStepRetryLimiter] = {}
        accepted = None
        regression_rejected = False
        shell_done = False             # BUG-207: satisfied by a shell edit
        for attempt in range(attempts):
            if agent._task_budget_exceeded("incremental edit"):
                last_results = [Result(
                    False, rel, "task budget exhausted before this hunk "
                                "was generated")]
                break
            hunk_tokens = full_answer if attempt == 0 else \
                max(2048, full_answer // (2 * attempt))
            if callable(getattr(agent.client, "estimate_tokens", None)):
                hunk_tokens = preflight_context_budget(
                    agent.cfg, agent.client, msgs, hunk_tokens,
                    phase="answer", task=task,
                    min_reply_tokens=min(hunk_tokens, 256),
                    allow_shrink_reply=True,
                )
            try:
                reply = agent._chat_at(
                    "temperature_answer", msgs,
                    max_tokens=hunk_tokens, stream=False,
                    **edit_generation_thinking_off(agent))
            except CancelledError:
                raise
            except LLMError as e:
                try:
                    from .types import note_timeout_from_error as _note_to
                    _note_to(agent.cfg, e)
                except Exception:
                    pass
                last_results = [Result(
                    False, rel, f"edit generation failed: {type(e).__name__}")]
                break
            # BUG-207: a gather-phase shell mutation may already have made
            # this edit; the model's no-op block confirms the file matches.
            # Accept the target without writing anything instead of failing
            # it for "no usable block".
            if agent._shell_satisfied(rel, reply):
                shell_done = True
                accepted = ([Result(
                    True, rel,
                    "already satisfied by a shell mutation during gather; "
                    "the no-op block confirms the file matches")],
                    [], reply, attempt)
                break
            hunk_results, hunk_findings = agent._check_incremental_hunk(
                task, gathered, rel, symbol, reply)
            errors = [f for f in hunk_findings if f.severity == "error"]
            clean = bool(hunk_results) and all(
                getattr(r, "ok", False) for r in hunk_results) and not errors
            if clean and getattr(agent.client, "stream_truncated", False):
                clean = False
                hunk_results = [Result(
                    False, rel, "the incremental hunk was truncated at the "
                                "output limit")]
            if clean and primary_guard:
                regression = _followup_regression_reason(
                    agent, primary_guard, hunk_results)
                if regression:
                    regression_rejected = True
                    clean = False
                    hunk_results = [Result(False, rel, regression)]
                    hunk_findings = []
                    errors = []
            if clean:
                # BUG-208: snapshot the file and its definition names before
                # writing, so a hunk that clobbers an earlier whole-file
                # append is rejected and re-asked instead of silently
                # landing a file that lost the appended symbol.
                from .. import index as index_mod
                rel_key = fileio.path_key(rel, root=agent.index.root)
                pre_names = agent._top_level_names(rel)
                target_path = agent.index.root / rel
                existed_before = target_path.is_file()
                try:
                    pre_bytes = target_path.read_bytes()
                except OSError:
                    pre_bytes = None
                applied = agent._apply_once(reply, False, backup_dir,
                                            allow_whole_file=not symbol)
                if (applied and all(getattr(r, "ok", False) for r in applied)
                        and primary_guard):
                    post_regression = _followup_regression_reason(
                        agent, primary_guard, applied)
                    if post_regression:
                        # The write landed but would undo a successful
                        # primary edit: restore the pre-hunk bytes/index and
                        # reject this follow-up target cleanly.
                        regression_rejected = True
                        _rollback_followup_write(
                            agent, rel, target_path, pre_bytes,
                            existed_before=existed_before)
                        hunk_results = [Result(False, rel,
                                               post_regression)]
                        hunk_findings = []
                        errors = []
                        applied = []
                if applied and all(getattr(r, "ok", False) for r in applied):
                    try:
                        index_mod.reindex_file(agent.index, rel, agent.cfg,
                                               save=False)
                    except Exception:
                        pass
                    post_names = agent._top_level_names(rel)
                    lost = appended.get(rel_key, set()) - post_names
                    cli_failed = False
                    if lost:
                        # This hunk removed definitions an earlier whole-
                        # file hunk appended. Restore the pre-hunk file and
                        # reject so the retry keeps them intact.
                        _rollback_followup_write(
                            agent, rel, target_path, pre_bytes,
                            existed_before=existed_before)
                        hunk_results = [Result(
                            False, rel,
                            "this hunk removed " + ", ".join(sorted(lost))
                            + " that an earlier hunk appended to this "
                            "file; re-emit it keeping those definitions "
                            "intact")]
                        hunk_findings = []
                        errors = []
                    else:
                        if cli_requested:
                            rel_cli = cli_target_files(
                                agent.index.root, task, [rel])
                            should_check = bool(rel_cli) or n == total
                            if should_check:
                                changed = sorted({
                                    r.file for r in (*results_all, *applied)
                                    if getattr(r, "ok", False)
                                    and getattr(r, "file", "")} | {rel})
                                cli_problems = validate_requested_cli_behavior(
                                    agent.index.root, task, changed,
                                    cfg=agent.cfg)
                                if cli_problems:
                                    cli_failed = True
                                    _rollback_followup_write(
                                        agent, rel, target_path, pre_bytes,
                                        existed_before=existed_before)
                                    msg = "\n".join(
                                        f"{f}: {m}"
                                        for f, m in cli_problems)
                                    hunk_results = [Result(False, rel, msg)]
                                    hunk_findings = [
                                        verify_mod.Finding("cli", "error",
                                                           f, m)
                                        for f, m in cli_problems]
                                    errors = hunk_findings
                        if not cli_failed:
                            if not symbol:
                                added = post_names - pre_names
                                if added:
                                    appended[rel_key] = \
                                        appended.get(rel_key, set()) | added
                            accepted = (applied, hunk_findings, reply, attempt)
                            break
                else:
                    hunk_results = applied or hunk_results
                    errors = []
            last_results, last_findings = hunk_results, hunk_findings
            agent._emit("incremental_edit", target=n, of=total, ok=False,
                       attempt=attempt + 1,
                       errors=len(errors),
                       failed=sum(1 for r in hunk_results
                                  if not getattr(r, "ok", False)))
            if regression_rejected:
                # A follow-up hunk that would undo a primary edit is rejected
                # once; re-asking cannot make the already-landed work safer.
                last_results = hunk_results
                last_findings = hunk_findings
                break
            # C5-H6: a repeated identical no-op (SEARCH == REPLACE, or a block
            # whose file already holds its replacement) is a stall, not a
            # re-anchor miss. Re-asking the same null edit again only burns a
            # turn, so treat it as a failed attempt instead.
            noop_sig = noop_edit_signature(reply, agent.index.root)
            if noop_sig and noop_sig == last_noop_sig:
                last_results = [Result(
                    False, rel,
                    "stalled: the model re-emitted the same no-op edit block "
                    "(its SEARCH equals its REPLACE, or the file already "
                    "holds the replacement); treating it as a failed edit "
                    "instead of re-asking again")]
                last_findings = []
                break
            last_noop_sig = noop_sig
            if attempt + 1 >= attempts:
                break
            protocol_shape, _protocol_detail = _incremental_reply_problem(
                agent, reply, rel, symbol)
            if (_micro_step_protocol_cap_active(agent)
                    and protocol_shape in ("prose_only", "malformed", "empty",
                                           "wrong_target")):
                limiter = protocol_limiters.get(protocol_shape)
                if limiter is None:
                    limiter = guards_mod.MicroStepRetryLimiter(
                        max_protocol_reminders=1)
                    protocol_limiters[protocol_shape] = limiter
                if not limiter.allow_protocol_reminder():
                    last_results = [Result(
                        False, rel,
                        f"stopped after a repeated edit-protocol failure "
                        f"({protocol_shape}) for {rel}:{symbol or '(file)'}; "
                        "the single protocol reminder was already spent. "
                        "Emit exactly ONE complete search/replace block for "
                        "this target, or reply 'No changes: <reason>'.")]
                    last_findings = []
                    break
            result_problems = "\n".join(
                f"- {r.file}: {r.message}" for r in hunk_results
                if not getattr(r, "ok", False))
            rendered = verify_mod.render(errors)
            problems = "\n".join(
                x for x in (result_problems, rendered) if x).strip()
            last_reason = (problems or "").strip().split("\n")[0][:180]
            # Re-read the current target before the retry: an earlier
            # mutation may already have landed or shifted the lines the
            # next block must quote.
            source, symbol, start, end = _refresh_incremental_target(
                agent, intent, rel, symbol, start, end)
            correction = incremental_correction_prompt(
                rel, symbol, task=task,
                intended_change=target.get("intended_change") or "",
                problems=problems, source=source, fresh_source=True)
            msgs.append({"role": "assistant", "content": reply})
            msgs.append({"role": "user", "content": correction})
        if accepted:
            applied, hunk_findings, _reply, attempt = accepted
            results_all.extend(applied)
            findings_all.extend(hunk_findings)
            applied_targets.add(target_key)
            if target.get("end", 0) == 0:
                # This hunk CREATED a new file: register it so a later
                # micro-step in the same task may still edit it under a
                # "do not modify any existing file" blanket rule.
                created_keys.add(fileio.path_key(rel, root=agent.index.root))
            try:
                from .. import index as index_mod
                index_mod.reindex_file(agent.index, rel, agent.cfg,
                                       save=False)
            except Exception:
                pass
            receipt = (f"[ALREADY DONE {rel}:{symbol or '(file)'} "
                       "(shell mutation during gather)]" if shell_done
                       else agent._incremental_receipt(
                           rel, symbol, True, repairs=max(0, attempt)))
            receipts.append(receipt)
            # Collapse the target request and any rejected drafts back to
            # P, leaving only the compact verified receipt in the tail.
            agent._collapse_repair_turns(
                msgs, prefix_index, receipt=receipt,
                reason=(f"{rel}:{symbol or '(file)'} after "
                        f"{max(0, attempt)} rejected draft(s): "
                        + (last_reason or "re-anchored"))
                if attempt else "")
            agent._emit("incremental_edit", target=n, of=total, ok=True,
                       attempt=attempt + 1)
            if verbose:
                print(f"  [incremental {n}/{total}: {rel}:{symbol or '(file)'}"
                      + (" already satisfied by a shell mutation]"
                         if shell_done else " applied and verified]"),
                      file=sys.stderr)
        else:
            if not last_results:
                last_results = [Result(
                    False, rel, "no usable incremental hunk was produced")]
            results_all.extend(last_results)
            findings_all.extend(last_findings)
            reason = next((r.message for r in last_results
                           if not getattr(r, "ok", False)), "")
            receipts.append(agent._incremental_receipt(
                rel, symbol, False, (reason or "rejected")[:120]))
            if verbose:
                print(f"  [incremental {n}/{total}: {rel}:{symbol or '(file)'}"
                      f" not applied -- {(reason or 'rejected')[:120]}]",
                      file=sys.stderr)
    from .. import verify as verify_mod
    tracker = getattr(agent, "requirements", None)
    if verify_mod.tracker_matches_task(tracker, task):
        tracker.observe_edit(results_all)
        if results_all and all(getattr(r, "ok", False)
                               for r in results_all):
            tracker.observe_verified(
                {r.file for r in results_all if r.file})
    reply = ("Symbol-anchored incremental edits:\n" + "\n".join(receipts)
             if receipts else "No symbol-anchored edits were applied.")
    if not _followup and not getattr(agent, "_is_repair", False):
        # One coverage verdict for the whole batch, from the SAME edit
        # evidence the seeds below use (results_all, not the receipts
        # reply): check_coverage and coverage_seeds must describe the
        # same edit set (BUG-205). A repair prompt carries no user
        # requirements, so it gets no coverage verdict or follow-up
        # (BUG-314). The ordinary answer path runs the same pass (BUG-213).
        results_all, reply, findings_all = agent._coverage_pass(
            task, gathered, results_all, reply, findings_all,
            backup_dir=backup_dir, verbose=verbose)
    mixed = [r for r in results_all if not getattr(r, "ok", False)]
    if results_all and mixed and len(mixed) < len(results_all):
        # Half a feature is on disk and half is not. Nothing rolls back:
        # every hunk that landed was verified landing, and silently
        # reverting a user's working tree would be the worse surprise.
        # What this batch owed was the honesty of its own shape -- the
        # run that lost `MortarShell` to a rejected block reported the
        # other ten targets as if the feature were complete.
        failed_files = sorted({r.file for r in mixed if r.file})
        names = ", ".join(failed_files[:6])
        extra = (f" (+{len(failed_files) - 6} more)"
                 if len(failed_files) > 6 else "")
        undo = (f" restore the pre-edit backup at {backup_dir}"
                if backup_dir else " undo the applied targets by hand")
        # WP-8522 / BUG-005: a failed block whose file also landed a block in
        # this batch is *reconciled* (the file's final state is whole) -- it
        # must not read as a partial failure to the autopsy.
        ok_files = {fileio.normalise_rel(r.file) for r in results_all
                    if getattr(r, "ok", False) and r.file}
        reconciled = sum(1 for r in mixed
                         if r.file and fileio.normalise_rel(r.file) in ok_files)
        agent._emit("incremental_partial", applied=len(results_all)
                    - len(mixed), failed=len(mixed), files=names,
                    reconciled=reconciled)
        if verbose:
            print(f"\n[INCREMENTAL BATCH PARTIALLY APPLIED: "
                  f"{len(results_all) - len(mixed)} of "
                  f"{len(results_all)} block(s) landed; NOT applied: "
                  f"{names}{extra}]\n"
                  f"  The files already written stay written -- the "
                  f"feature is half-implemented, and a later step reading "
                  f"them sees the mix. To start over:{undo}.",
                  file=sys.stderr)
    return results_all, reply, verify_mod.dedupe_findings(findings_all)

def _last_model_call_seconds(agent) -> float:
    """The longest most-recent model call across the task's clients.

    A follow-up costs about as much as the call that just ran, so this is the
    cheapest honest estimate of what another generation needs. A client that
    has not recorded a call yet contributes 0 and the caller falls back to a
    fraction of the task budget."""
    durations: list[float] = []
    clients = list(getattr(agent, "_task_clients", None) or [])
    if not clients:
        clients = [getattr(agent, "client", None)]
    for client in clients:
        if client is None:
            continue
        try:
            durations.append(float(
                getattr(client, "last_elapsed_s", 0.0) or 0.0))
        except (TypeError, ValueError):
            continue
    return max(durations) if durations else 0.0


def _optional_followup_fits(agent, phase: str) -> tuple[bool, str]:
    """(can_spend, why_not) for an OPTIONAL coverage/verification follow-up.

    ``_task_budget_exceeded`` only refuses a call once the ceiling is already
    spent, which is too late for a 240-260s full-file generation: it starts
    another equally expensive call that then dies on ``BudgetExhausted`` and
    throws away work that already landed. Before scheduling a follow-up,
    require enough wall clock for another call of the size just observed --
    or 15% of ``max_task_seconds`` when no call has been timed yet."""
    if agent._task_budget_exceeded(phase):
        return False, (getattr(agent, "_task_budget_hit", "")
                       or "task budget exhausted")
    cap_t = float(getattr(agent.cfg, "max_task_seconds", 0) or 0)
    if cap_t <= 0:
        return True, ""
    try:
        secs, _toks = agent._task_budget_spent()
    except Exception:
        return True, ""
    remaining = cap_t - secs
    last = _last_model_call_seconds(agent)
    needed = max(last, cap_t * 0.15)
    if remaining < needed:
        return False, (
            f"{remaining:.0f}s left of max_task_seconds={cap_t:.0f} "
            f"(the last call took {last:.0f}s; {needed:.0f}s is needed "
            "for another)")
    return True, ""


def _refresh_followup_gathered(agent, gathered: str, results) -> str:
    """Refresh the coverage follow-up's source/read context from disk.

    The primary batch has already mutated the files by the time the optional
    follow-up runs, so the turn-start `gathered` snapshot can be stale. Append
    the current on-disk text of every file the primary batch changed (and
    reindex it), replacing any previous refreshed block. Best-effort: stub
    agents without an index/root keep `gathered` unchanged."""
    files: list[str] = []
    for r in results or ():
        if not (getattr(r, "ok", False) and getattr(r, "file", "")):
            continue
        rel = fileio.normalise_rel(str(r.file))
        if rel and rel not in files:
            files.append(rel)
    root = getattr(getattr(agent, "index", None), "root", None)
    if not files or root is None:
        return gathered
    try:
        from .. import index as index_mod
    except Exception:
        index_mod = None
    marker = "[CURRENT ON-DISK STATE (refreshed for coverage follow-up)]"
    blocks: list[str] = []
    for rel in files:
        path = Path(root) / rel
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        blocks.append(
            f"--- CURRENT ON-DISK STATE (refreshed after primary edits): "
            f"{rel}\n{text.rstrip()}")
        if index_mod is not None:
            try:
                index_mod.reindex_file(agent.index, rel, agent.cfg,
                                       save=False)
            except Exception:
                pass
    if not blocks:
        return gathered
    base = str(gathered or "").rstrip()
    if marker in base:
        base = base.split(marker, 1)[0].rstrip()
    prefix = (base + "\n\n") if base else ""
    return prefix + marker + "\n" + "\n\n".join(blocks)


def coverage_pass(agent, task: str, gathered: str, results: list,
                   reply: str, findings: list, backup_dir=None,
                   verbose: bool = False):
    """One batch-level coverage verdict plus ONE bounded follow-up pass,
    shared by the incremental microloop and the ordinary answer path
    (BUG-213): a zero-intent answer run used to skip the coverage verdict
    entirely because it never entered apply_edit_intents. check_coverage
    and coverage_seeds see the SAME edit evidence (results plus the
    gather-mutation ledger, not the prose reply): a gather `write`/`append`
    is edit evidence, so a literal it already landed is never judged
    missing or inserted a second time (R2-BUG-01). The follow-up hunks pay
    the same dry-apply/verify gate via apply_edit_intents(_followup=True),
    which never recurses again. Returns (results, reply, findings)."""
    from .. import verify as verify_mod
    tracker = getattr(agent, "requirements", None)
    # Coverage mines the user's brief, not the harness-injected evidence
    # hint / contract map / retry notes the loop appended to `task`.
    clean_task = verify_mod.clean_task_for_coverage(task)
    gather_files = list(getattr(agent.cfg, "_task_mutations", None) or ())
    gather_evidence = verify_mod.gather_edit_evidence(
        agent.index.root, gather_files)
    evidence = list(results) + gather_evidence
    agent._coverage_edit_targets = [
        r.file for r in evidence
        if getattr(r, "ok", False) and getattr(r, "file", "")]
    findings.extend(verify_mod.check_coverage(
        clean_task, reply, results, tracker=tracker,
        gather_edits=gather_evidence, root=agent.index.root))
    # A half-answered multi-clause task used to end with an advisory
    # coverage warning. The requirement state machine seeds one bounded
    # follow-up pass from the clauses no edit addressed.
    seeds = verify_mod.coverage_seeds(
        clean_task, reply, results, tracker=tracker,
        gather_edits=gather_evidence, root=agent.index.root)
    # A removal whose file was never touched leaves its copy on disk even
    # though no after-text carries it: re-check the real files and merge
    # those clauses in, annotated with the exact line still to delete.
    seeds = verify_mod.merge_unmet(seeds, verify_mod.unmet_requirements(
        agent.index.root, clean_task, evidence, tracker=tracker))
    if seeds:
        fits, why_not = _optional_followup_fits(
            agent, "coverage follow-up")
        if not fits:
            # The task is out of budget, or what remains cannot pay for
            # another call of the size just observed. Stop cleanly and keep
            # every edit that already landed instead of starting a call that
            # will die on BudgetExhausted (B6).
            print(f"  [coverage follow-up skipped: {why_not}; keeping the "
                  "edits that landed]", file=sys.stderr)
            try:
                agent._emit("coverage_followup_skipped", reason=why_not,
                            clauses=[r.text for r in seeds])
            except Exception:
                pass
            return results, reply, verify_mod.dedupe_findings(findings)
        agent._coverage_task = clean_task
        followup = agent._coverage_intents(seeds)
        # The receipt fires even when no clause resolves to a target: a
        # silent skip is indistinguishable from "nothing was owed"
        # (BUG-205).
        agent._emit("coverage_followup",
                   clauses=[r.text for r in seeds],
                   targets=len(followup))
        if verbose:
            if followup:
                print(f"  [coverage follow-up: {len(followup)} "
                      f"target(s) for {len(seeds)} unmet "
                      f"requirement(s)]", file=sys.stderr)
            else:
                print(f"  [coverage follow-up: {len(seeds)} "
                      "unmet requirement(s), but none resolved to "
                      "an edit target; the coverage warnings stand]",
                      file=sys.stderr)
        if followup:
            try:
                followup_gathered = _refresh_followup_gathered(
                    agent, gathered, results)
                more_results, more_reply, more_findings = \
                    agent.apply_edit_intents(
                        task, followup_gathered, followup,
                        backup_dir=backup_dir, verbose=verbose,
                        _followup=True, _primary_results=list(results))
            except BudgetExhausted as exc:
                # The remaining-budget clamp fired inside the follow-up. The
                # edits from the main batch are already written and valid;
                # returning them (instead of letting the error bubble to the
                # coordinator, which would undo the step) preserves that work.
                print(f"  [coverage follow-up stopped: {str(exc)[:160]}; "
                      "keeping the edits that landed]", file=sys.stderr)
                try:
                    agent._emit("coverage_followup_stopped",
                                reason=str(exc)[:200])
                except Exception:
                    pass
                return results, reply, verify_mod.dedupe_findings(findings)
            primary_ok = any(getattr(r, "ok", False) for r in results)
            if (primary_ok and more_results
                    and all(negative_scope_refusal(r) for r in more_results)):
                # M3: the coverage follow-up is OPTIONAL. Under a negative
                # file scope ("do not modify any existing file") its plan can
                # only name pre-existing files, so the allowlist refuses the
                # whole follow-up -- that must not fail a run whose primary
                # batch already landed its edits cleanly.
                reason = str(getattr(more_results[0], "message", "") or "")
                print(f"  [coverage follow-up skipped: {reason[:160]}; "
                      "keeping the edits that landed]", file=sys.stderr)
                try:
                    agent._emit("coverage_followup_skipped",
                                reason=reason[:200],
                                clauses=[r.text for r in seeds])
                except Exception:
                    pass
                return results, reply, verify_mod.dedupe_findings(findings)
            results.extend(more_results)
            findings.extend(more_findings)
            reply += ("\n\nCoverage follow-up (unmet task requirements):"
                      "\n" + "\n".join(more_reply.splitlines()[1:]))
            # The follow-up was the LAST chance to land the user's quoted
            # copy. Re-read the final edited text (and the gather files
            # again, in case a follow-up hunk rewrote one): if a required
            # literal is still missing (or a removed one is still present),
            # the turn ends with a concrete finding instead of silent
            # success.
            still_gather = verify_mod.gather_edit_evidence(
                agent.index.root, gather_files)
            still_evidence = list(results) + still_gather
            still = verify_mod.coverage_seeds(
                clean_task, reply, results, tracker=tracker,
                gather_edits=still_gather, root=agent.index.root)
            still = verify_mod.merge_unmet(
                still, verify_mod.unmet_requirements(
                    agent.index.root, clean_task, still_evidence,
                    tracker=tracker))
            for req in still:
                hits = getattr(req, "literal_hits", [])
                where = (" -- still on disk at "
                         + "; ".join(f"{rel}:{ln}: {txt}"
                                     for rel, ln, txt in hits[:2])
                         if hits else "")
                for lit in getattr(req, "missing_literals", []):
                    verb = ("still present" if req.literal_must_go(lit)
                            else "missing")
                    findings.append(verify_mod.Finding(
                        "coverage", "error", hits[0][0] if hits else "",
                        f'quoted literal "{lit}" is {verb} after the '
                        f'coverage follow-up ({req.req_id or "requirement"})'
                        + where))
    return results, reply, findings

def incremental_edit(agent, task: str, gathered: str, backup_dir=None,
                     verbose: bool = False):
    """Plan then apply the incremental microloop, or None when the plan has
    fewer than two targets (the caller should use the ordinary answer)."""
    intents = agent.plan_edit_intents(task, gathered, verbose=verbose)
    if len(intents) < 2:
        return None
    return agent.apply_edit_intents(task, gathered, intents,
                                   backup_dir=backup_dir, verbose=verbose)

def _strip_files_from_reply(reply: str, files) -> str:
    """Remove every edit block (search/replace, symbol splice, DELETE) whose
    file matches one of `files`, returning the remaining reply text.

    Used to hard-reject a 0-assertion test stub BEFORE ``apply_edits`` is ever
    called (WP-8522 / BUG-009): the model's retry still emitted the identical
    empty stub, so the harness strips it instead of writing it to disk.
    """
    if not reply or not files:
        return reply
    from ..edits._common import (
        BLOCK_RE, SYMBOL_BLOCK_RE, DELETE_BLOCK_RE, DELETE_FILE_RE,
        _ANCHOR_RE,
    )
    refused = {fileio.normalise_rel(str(f)) for f in files if str(f)}
    if not refused:
        return reply
    text = reply.replace("\r\n", "\n").replace("\r", "\n")

    def _norm(raw: str) -> str:
        raw = (raw or "").strip()
        am = _ANCHOR_RE.match(raw)
        if am:
            raw = am.group("path").strip()
        return fileio.normalise_rel(raw)

    spans: list[tuple[int, int]] = []
    for regex, group in ((BLOCK_RE, "file"), (SYMBOL_BLOCK_RE, "file"),
                         (DELETE_BLOCK_RE, "file"), (DELETE_FILE_RE, "file")):
        for m in regex.finditer(text):
            if _norm(m.group(group)) in refused:
                spans.append((m.start(), m.end()))
    if not spans:
        return reply
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    out: list[str] = []
    prev = 0
    for start, end in merged:
        out.append(text[prev:start])
        prev = end
    out.append(text[prev:])
    return "".join(out)


def _without_generated_asset_blocks(agent, reply: str) -> str:
    """Drop text edit blocks for binary assets `generate_image` already wrote.

    B8: those blocks confirm an asset the run produced; they are not edits and
    must not be judged as "unread source" by the preflight verifier. DELETE
    blocks are left alone (an explicit removal still takes its normal path).
    """
    if not reply:
        return reply
    from ..edits._common import BLOCK_RE, SYMBOL_BLOCK_RE, _ANCHOR_RE
    from ..edits.validate_targets import generated_asset_text_skip
    generated = getattr(agent.cfg, "_task_generated_images", None) or ()
    if not generated:
        return reply

    def _norm(raw: str) -> str:
        raw = (raw or "").strip()
        am = _ANCHOR_RE.match(raw)
        if am:
            raw = am.group("path").strip()
        return fileio.normalise_rel(raw)

    text = reply.replace("\r\n", "\n").replace("\r", "\n")
    spans: list[tuple[int, int]] = []
    for regex in (BLOCK_RE, SYMBOL_BLOCK_RE):
        for m in regex.finditer(text):
            rel = _norm(m.group("file"))
            if generated_asset_text_skip(rel, generated):
                spans.append((m.start(), m.end()))
    if not spans:
        return reply
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    out: list[str] = []
    prev = 0
    for start, end in merged:
        out.append(text[prev:start])
        prev = end
    out.append(text[prev:])
    return "".join(out)


def preflight(agent, task: str, reply: str, gathered: str = "",
              verbose: bool = True):
    """Check an edit reply BEFORE anything is written: dry-apply every
    block, run the deterministic checks (verify.py), and -- when they find
    errors -- ask the model for one corrected reply. With
    verify_answer = "full" and a clean deterministic pass, one adversarial
    verifier call is made too. Returns (reply, findings)."""
    from .. import verify as verify_mod
    agent._refused_unread_blocks = []
    mode = (getattr(agent.cfg, "verify_answer", "deterministic") or "off")
    if mode == "off" or not _svc.parse_edits(reply):
        return reply, []
    agent._set_site("verify")
    findings: list = []
    for round_ in range(2):          # the check, and at most one repair
        # B8: a text block for an image this run already generated is not an
        # edit -- keep it out of the deterministic checks (it stays in the
        # reply so the apply pass records the informational no-op Result).
        check_reply = _without_generated_asset_blocks(agent, reply)
        if check_reply != reply:
            agent._emit("generated_asset_skip", round=round_)
            if verbose:
                print("  [generated asset: a text edit block for a binary "
                      "image already written by generate_image is skipped as "
                      "already satisfied]", file=sys.stderr)
        results = agent._apply_once(check_reply, dry_run=True)
        findings = verify_mod.check(agent, task, check_reply, results, gathered)
        findings += _incremental_diagnostic_findings(
            agent, results, existing=findings)
        findings = verify_mod.dedupe_findings(findings)
        if mode == "full" and round_ == 0 and not any(
                f.severity == "error" for f in findings):
            findings += agent._model_verify(task, check_reply, gathered)
        errors = [f for f in findings if f.severity == "error"]
        agent._emit("verify", round=round_, errors=len(errors),
                   warnings=len(findings) - len(errors),
                   kinds=sorted({f.kind for f in findings}))
        if not errors or round_ == 1:
            break
        if verbose:
            print(f"\n[preflight: {len(errors)} problem(s) in the "
                  "proposed edits; asking for a corrected reply]",
                  file=sys.stderr)
            for f in errors[:4]:
                print("  " + f.render(), file=sys.stderr)
        fixed = agent._repair_from_findings(task, check_reply, errors, results,
                                           findings=findings,
                                           test_lock=False)
        if not fixed:
            break
        reply = fixed
    # A persistent whole-file `unread` error means the edit's SEARCH text
    # cannot have come from a file this run actually read: refuse those edit
    # blocks before apply_edits instead of warning and writing anyway.
    unread_errors = [f for f in findings
                     if getattr(f, "kind", "") == "unread"
                     and f.severity == "error"
                     and getattr(f, "file", "")]
    if unread_errors:
        refused_unread = sorted({
            fileio.normalise_rel(str(f.file)) for f in unread_errors
            if str(f.file or "").strip()})
        if refused_unread:
            # Preserve the exact refused proposal. A gather write can have
            # already landed it and invalidated the earlier read span.
            duplicates = [
                b for b in parse_edits(reply)
                if fileio.normalise_rel(b.file) in refused_unread]
            gathered_files = getattr(agent.cfg, "_task_mutations", ()) or ()
            if (duplicates and all(b.file in gathered_files for b in duplicates)
                    and _replacements_on_disk(agent.index.root, duplicates)):
                agent._refused_unread_blocks = duplicates
            stripped = _strip_files_from_reply(reply, refused_unread)
            if stripped != reply:
                reply = stripped
                results = agent._apply_once(
                    _without_generated_asset_blocks(agent, reply),
                    dry_run=True)
            agent._refused_unread = list(refused_unread)
            if verbose:
                print(f"\n[preflight: refusing {len(refused_unread)} unread "
                      f"file(s) ({', '.join(refused_unread)}): their edit "
                      "target was never read; the edit will NOT be written]",
                      file=sys.stderr)
    # WP-8522 / BUG-009: a test file that STILL has zero real assertions after
    # the (at most one) repair must be hard-rejected before it reaches
    # apply_edits -- never write a 0-assertion stub to disk, and record the
    # refusal so the task can never report `[verify: passed]` on a stub that
    # verifies nothing. The empty_tests error findings stay in `findings` as
    # the refusal record.
    empty_errors = [f for f in findings
                    if getattr(f, "kind", "") == "empty_tests"
                    and f.severity == "error"]
    if empty_errors:
        refused = sorted({getattr(f, "file", "") for f in empty_errors
                          if getattr(f, "file", "")})
        stripped = _strip_files_from_reply(reply, refused)
        if stripped != reply:
            reply = stripped
            results = agent._apply_once(
                _without_generated_asset_blocks(agent, reply), dry_run=True)
            agent._refused_empty_tests = list(refused)
            if verbose:
                print(f"\n[preflight: refusing {len(refused)} empty test "
                      f"file(s) ({', '.join(refused)}): zero real assertions "
                      "after retry; the stub will NOT be written]",
                      file=sys.stderr)
    tracker = getattr(agent, "requirements", None)
    if verify_mod.tracker_matches_task(tracker, task):
        tracker.observe_edit(results)
    if verbose:
        for f in findings:
            if f.severity == "warn":
                print("  " + f.render(), file=sys.stderr)
    return reply, findings

def model_verify(agent, task: str, reply: str, gathered: str):
    """The optional adversarial verifier call (verify_answer = "full")."""
    from .. import verify as verify_mod
    est = getattr(agent.client, "estimate_tokens", None) or estimate_tokens
    limit = max(1500, int((agent.cfg.context_tokens - 900) * 0.5))
    src, _ = _trim_gathered(
        gathered or "(nothing was looked up)",
        lambda t: est(t) > limit,
        requirements=getattr(agent, "requirements", None),
        diagnostics=(agent.valid_active_diagnostics()
                     if hasattr(agent, "valid_active_diagnostics")
                     else getattr(agent, "active_diagnostics", None)),
        index=agent.index)
    blocks = agent._failed_block_texts(
        reply, [type("F", (), {"file": e.file})() for e in _svc.parse_edits(reply)])
    client = agent._role_client("verifier")
    verify_msgs = [
        {"role": "system", "content": verify_mod.VERIFIER_SYSTEM},
        {"role": "user", "content":
         f"TASK\n{task}\n\nSOURCE\n{src}\n\nPROPOSED EDITS\n{blocks}"
         + (_NEED_HINT if agent._rehydration_rounds_left() else "")},
    ]
    try:
        verify_budget = preflight_context_budget(
            agent.cfg, client, verify_msgs, 350,
            phase="verify", task=task,
            min_reply_tokens=128, allow_shrink_reply=True,
        )
        # The verifier may also ask: a `NEED file:120-168` line gets that
        # exact span appended at the tail and one bounded re-ask, so its
        # verdict judges real source instead of a trimmed summary.
        text = agent._chat_needs(
            lambda m: client.chat(m, max_tokens=verify_budget, stream=False),
            verify_msgs)
    except CancelledError:
        raise
    except LLMError:
        return []
    return verify_mod.parse_verdict(text, agent.index.resolve_file,
                                    agent.index.root)

def best_of(agent, task: str, first_reply: str, gathered: str = "",
            verbose: bool = True) -> str:
    """Best-of-N for weak models: sample N-1 more candidate replies at a
    higher temperature, score every candidate by staging it in a
    `VirtualWorkspace` overlay (real deterministic gates + a narrow test
    pass/fail when verify tests are enabled -- the real working tree is
    never touched), and keep the best. N = cfg.best_of."""
    from .. import verify as verify_mod
    n = int(getattr(agent.cfg, "best_of", 1) or 1)
    if n <= 1 or not _svc.parse_edits(first_reply):
        return first_reply
    candidates = [first_reply]
    base = getattr(agent.cfg, "temperature_answer", None)
    if base is None:
        base = getattr(agent.cfg, "temperature", 0.2)
    temp = min(1.0, float(base) + 0.4)
    for i in range(n - 1):
        try:
            ctx = agent.client.temperature(temp) \
                if hasattr(agent.client, "temperature") else None
            if ctx is not None:
                with ctx:
                    cand = agent.answer(task, gathered, stream=False)
            else:
                cand = agent.answer(task, gathered, stream=False)
        except CancelledError:
            raise
        except LLMError:
            break
        if cand and _svc.parse_edits(cand):
            candidates.append(cand)
    if len(candidates) == 1:
        return first_reply
    best, best_score = first_reply, None
    scores = []
    for cand in candidates:
        shadow = agent._shadow_score(cand, task, gathered)
        if shadow is not None:
            score = shadow
        else:
            # Fall back to the dry-apply score when the overlay cannot run.
            results = agent._apply_once(cand, dry_run=True)
            score, _f = verify_mod.score_candidate(agent, task, cand,
                                                   results, gathered)
        scores.append(round(score, 1))
        if best_score is None or score > best_score:
            best, best_score = cand, score
    if verbose:
        print(f"  [best-of-{len(candidates)}: candidate scores {scores}; "
              f"kept #{candidates.index(best) + 1}]", file=sys.stderr)
    agent._emit("best_of", scores=scores, kept=candidates.index(best))
    return best

def shadow_score(agent, cand: str, task: str, gathered: str) -> float | None:
    """Score `cand` by staging its edits in a `VirtualWorkspace` overlay:
    the deterministic gates (syntax, undefined names, placeholders,
    unread/stale citations, coverage) plus a narrow test pass/fail when
    `verify_tests` is on. The real working tree is never touched. Returns
    None when the overlay cannot run (the caller falls back to dry-apply)."""
    from .. import verify as verify_mod
    from ..workspace_overlay import VirtualWorkspace
    edits = _svc.parse_edits(cand)
    if not edits:
        return 0.0 if cand.strip() else -5.0
    _failed, resolved = agent._resolve_symbol_anchors(edits)
    if not resolved:
        return 0.0 if cand.strip() else -5.0
    try:
        ws = VirtualWorkspace(agent.index.root, apply=False, cfg=agent.cfg)
    except Exception:
        return None
    try:
        for e in resolved:
            try:
                ws.apply_edit(e)
            except Exception:
                pass
        results = ws.to_edit_results()
        findings = verify_mod.check(agent, task, cand, results, gathered)
        ok = sum(1 for r in results if r.ok)
        bad = sum(1 for r in results if not r.ok)
        score = 10.0 + 4.0 * ok - 6.0 * bad
        score -= 8.0 * sum(1 for f in findings if f.severity == "error")
        score -= 2.0 * sum(1 for f in findings
                           if f.severity == "warn" and f.kind != "auto_heal")
        # Narrow test pass/fail: verify_tests runs the project's tests
        # against a temp mirror with the staged edits laid over.
        if getattr(agent.cfg, "verify_tests", False) and results:
            green = agent._shadow_tests(ws)
            if green is True:
                score += 6.0
            elif green is False:
                score -= 10.0
        return score
    finally:
        try:
            ws.close()
        except Exception:
            pass

def shadow_tests(agent, ws) -> bool | None:
    """Run the project's tests against the staged overlay mirror. Returns
    True/False for a definitive pass/fail, None when tests cannot run."""
    from .. import tools as tools_mod

    class _ShadowIndex:
        def __init__(agent, root):
            agent.root = Path(root)
            agent.files = []

    try:
        with ws.exec_root() as root:
            obs = tools_mod.tool_run_test(_ShadowIndex(root), agent.cfg, "",
                                          "")
    except Exception:
        return None
    m = re.search(r"^EXIT: (-?\d+)", obs or "", re.M)
    if not m:
        return None
    rc = int(m.group(1))
    if rc == 5:            # "no tests collected" says nothing about green
        return None
    return rc == 0

# ---- answer helpers
def answer_sys(agent, task: str = "") -> str:
    """The default answer-phase system prompt (pack-aware, overridable;
    a test-shaped `task` adds the value-bound test rules). A small-window
    profile also gets the context-pressure edit discipline, naming the
    task's files already over the whole-file ceiling. A creative/design
    task gets the Builder persona and brief and skips that discipline --
    whole-page rewrites are the point, not a context-pressure accident."""
    creative = getattr(agent, "_creative_task", False)
    text = prompts_mod.answer_system(agent.cfg, EDIT_FORMAT, task,
                                     creative=creative)
    if not creative:
        note = prompts_mod.small_window_note(
            agent.cfg, agent._large_target_files(task))
        if note:
            text += "\n\n" + note
    return text

def large_target_files(agent, task: str) -> list[str]:
    """Task-named files whose on-disk size exceeds the small-window
    whole-file ceiling ([] when the window is not small)."""
    small = int(getattr(agent.cfg, "small_context_tokens", 0) or 0)
    window = int(getattr(agent.cfg, "context_tokens", 0) or 0)
    if small <= 0 or window <= 0 or window > small or not task:
        return []
    cap = max(20, int(getattr(agent.cfg, "max_whole_file_lines", 120)
                      or 120))
    wanted = agent._task_file_targets(task)
    if not wanted:
        return []
    out: list[str] = []
    for rel in sorted(agent.index.files):
        r = _norm_key(rel)
        if not any(agent._file_token_match(r, w) for w in wanted):
            continue
        lines = agent._disk_line_count(rel)
        # A small hand-authored HTML/CSS page is a legitimate whole-file
        # rewrite target for a layout/restyle task; do not list it as a
        # context-pressure file (the deterministic twin in verify.py also
        # exempts these pages from the oversized-rewrite gate).
        if (str(rel).lower().endswith((".html", ".htm", ".css"))
                and lines <= 300):
            continue
        if lines > cap:
            out.append(rel)
    return out

def answer_brief(agent, system: str | None, include_edit_format: bool,
                  task: str = "") -> str:
    """The answer-phase instructions: the default edit brief, or a
    caller's system text (plus the edit format when asked)."""
    creative = getattr(agent, "_creative_task", False)
    if system is None:
        return prompts_mod.answer_system(agent.cfg, EDIT_FORMAT, task,
                                         creative=creative)
    brief = system.rstrip()
    if include_edit_format:
        brief += "\n\n" + prompts_mod.edit_format(agent.cfg, EDIT_FORMAT,
                                                  creative=creative)
    # A caller-supplied brief (scaffold, explain) still obeys the project's
    # persistent rules; answer_system already carries them for the default.
    return prompts_mod.with_project_rules(brief, agent.cfg)

def answer_mode(agent) -> str:
    """rebuild | continue | auto: the setting, else the model card, else
    auto for hosted APIs (cheap, and well-behaved) and rebuild for local
    models (which sometimes imitate their own tool JSON)."""
    mode = (getattr(agent.cfg, "answer_mode", "") or "").strip().lower()
    if mode in ("rebuild", "continue", "auto"):
        return mode
    card = getattr(agent.cfg, "_card", None) or {}
    chosen = (card.get("choices") or {}).get("answer_mode")
    if chosen in ("rebuild", "continue", "auto"):
        return chosen
    return "auto" if is_hosted(agent.cfg) else "rebuild"

def can_continue(agent, task: str, brief: str, max_tokens: int | None
                  ) -> bool:
    """The gather conversation can host the answer: it exists, nothing in
    it was folded away (the answer needs the source), and the final
    instruction still fits the window."""
    msgs = agent._messages
    if len(msgs) < 2 or agent._lossy:
        return False
    ctx_tokens = int(getattr(agent.cfg, "context_tokens", 0) or 0)
    if ctx_tokens <= 0:
        return True
    est = getattr(agent.client, "estimate_tokens", None) or estimate_tokens
    reply_room = min(agent._answer_max_tokens(max_tokens),
                     agent.cfg.request_max_tokens_cap
                     or agent.cfg.max_tokens_answer)
    # `answer_continue` calls preflight_context_budget(allow_shrink_reply=True,
    # min_reply_tokens=256), so the feasibility check only needs the minimum
    # reply floor; the full reply budget may be clamped to the free headroom.
    reply_floor = min(reply_room, 256)
    need = (estimate_messages(msgs, est) + est(brief) + est(task)
            + 120 + reply_floor)
    window = ctx_tokens - max(0, int(getattr(agent.cfg, "reserve_tokens", 0) or 0)) // 2
    return need <= window

def answer_continue(agent, task: str, brief: str, stream: bool,
                     max_tokens: int | None) -> str | None:
    """Append the final instruction to the gather conversation and answer
    with no grammar. The server reuses the whole warm prefix. Returns None
    when the call itself failed in a way a rebuild might survive."""
    msgs = [dict(m) for m in agent._messages]
    digest = agent._read_digest(agent._read_spans) \
        if getattr(agent, "_read_spans", None) else ""
    if msgs[-1]["role"] == "user":
        msgs.append({"role": "assistant", "content":
                     "{'action': 'done', 'reasoning': 'enough'}"})
    final = ("THE LOOKUP PHASE IS OVER. No tools are available now: do "
             "NOT emit JSON actions, tool calls or `done`. Answer the task "
             "below using only the source you read above.\n\n"
             f"TASK\n{task}\n\n"
             + (digest + "\n\n" if digest else "")
             + "ANSWER INSTRUCTIONS\n" + brief
             + (_NEED_HINT if agent._rehydration_rounds_left() else ""))
    try:
        prompt_inspect_mod.note_section(
            "answer:system", brief, reason="continued answer brief",
            matched=("prompt:answer",))
        prompt_inspect_mod.note_section(
            "answer:continue-instruction", final,
            reason="continues the cached gather conversation")
        prompt_inspect_mod.note_section(
            "answer:gather-history",
            json.dumps(msgs, ensure_ascii=False, default=str),
            reason=f"messages={len(msgs)}; prefix reused")
    except Exception:
        pass
    msgs.append({"role": "user", "content": final})
    est = getattr(agent.client, "estimate_tokens", None) or estimate_tokens
    print(f"[answer continues the lookup conversation, "
          f"~{estimate_messages(msgs, est)} tokens, prefix cached]",
          file=sys.stderr)
    try:
        reply_budget = preflight_context_budget(
            agent.cfg, agent.client, msgs,
            agent._answer_max_tokens(max_tokens),
            phase="answer", task=task,
            min_reply_tokens=256,
            creative=bool(getattr(agent, "_creative_task", False)),
            allow_shrink_reply=True,
        )
        # `NEED path:120-168` rehydration (2B): fetched spans append at
        # this conversation's TAIL, so the cached gather prefix is never
        # rewritten and the extra round costs a cache hit, not a miss.
        return agent._chat_needs(
            lambda m: agent.client.chat(
                m, max_tokens=reply_budget,
                stream=stream, **edit_generation_thinking_off(agent)),
            msgs)
    except CancelledError:
        raise
    except LLMError as e:
        try:
            from .types import note_timeout_from_error as _note_to
            _note_to(agent.cfg, e)
        except Exception:
            pass
        detail = " ".join(str(e).split())
        if len(detail) > 360:
            detail = detail[:357].rsplit(" ", 1)[0] + "..."
        print(f"  [continued answer failed ({detail}); rebuilding]",
              file=sys.stderr)
        return None

def answer_rebuild(agent, task: str, gathered: str, stream: bool,
                    brief: str, max_tokens: int | None,
                    images: list[dict] | None = None) -> str:
    """A fresh two-message answer conversation. Over budget it DEGRADES
    (drop project notes, shrink the map, drop the oldest whole source
    items with re-read pointers) before it ever refuses."""
    repo_map, _tier = agent._map(task)
    project_notes = instructions_mod.render(agent.index.root, agent.cfg)
    nested_notes = agent._path_scoped_notes(task)
    todo_notes = todo_mod.render(agent.index.root, agent.cfg,
                                 limit=int(getattr(
                                     agent.cfg, "max_todo_chars", 1500)))
    memory_notes = memory_mod.render(agent.index.root, agent.cfg)
    try:
        micro_notes = memory_mod.render_micro_facts(agent.index.root, agent.cfg)
    except Exception:
        micro_notes = ""
    try:
        lesson_notes = memory_mod.render_anti_patterns(agent.index.root,
                                                       agent.cfg)
    except Exception:
        lesson_notes = ""
    notes_prefix = ""
    if project_notes:
        notes_prefix += project_notes + "\n\n"
    if nested_notes:
        notes_prefix += ("### Path-Scoped Instructions\n\n"
                         + nested_notes + "\n\n")
    if memory_notes:
        notes_prefix += memory_notes + "\n\n"
    if micro_notes:
        notes_prefix += micro_notes + "\n\n"
    if lesson_notes:
        notes_prefix += lesson_notes + "\n\n"
    if todo_notes:
        notes_prefix += todo_notes + "\n\n"
    mcp_notes = (mcp_mod.render(agent.cfg)
                 if getattr(agent.cfg, "allow_mcp", False) else "")
    named_notes = _svc.mcp_injection(agent.cfg)
    mcp_notes = "\n\n".join(x for x in (mcp_notes, named_notes) if x)
    if mcp_notes:
        notes_prefix += mcp_notes + "\n\n"
    src = gathered or "(nothing was looked up)"
    dropped = 0
    need_hint = _NEED_HINT if agent._rehydration_rounds_left() else ""
    # Pinned source is rendered as its own section before the map/source,
    # so automatic packing can trim only the automatic evidence below it.
    pinned = getattr(agent, "pinned_context", "") or ""
    if pinned and pinned in src:
        src = src.replace(pinned, "", 1).strip() \
            or "(nothing was looked up)"
    pin_section = ("### Explicitly Pinned Context\n\n" + pinned + "\n\n"
                   if pinned else "")

    def assemble(notes: str, rmap: str, source: str) -> str:
        return (notes + pin_section + f"PROJECT MAP\n\n{rmap}\n\n"
                f"SOURCE YOU REQUESTED\n\n{source}\n\n"
                f"TASK\n{task}" + need_hint)

    est = getattr(agent.client, "estimate_tokens", None) or estimate_tokens
    sys_tokens = est(brief or "")
    img_tokens = len(images or ()) * IMAGE_TOKENS_ESTIMATE
    reply_room = min(agent._answer_max_tokens(max_tokens),
                     agent.cfg.request_max_tokens_cap or
                     agent.cfg.max_tokens_answer)
    hosted = is_hosted(agent.cfg)
    ctx_tokens = int(getattr(agent.cfg, "context_tokens", 0) or 0)
    reserve_half = max(0, int(getattr(agent.cfg, "reserve_tokens", 0) or 0)) // 2
    creative = bool(getattr(agent, "_creative_task", False))
    base_reply = int(max_tokens or agent.cfg.max_tokens_answer or 256)
    min_reply = (
        min(reply_room, max(2048, base_reply))
        if (creative and ctx_tokens >= 10000)
        else min(reply_room, max(256, min(2048, base_reply) if creative else base_reply))
    )
    window_limit = (
        ctx_tokens - reply_room - reserve_half - sys_tokens - img_tokens
        if ctx_tokens > 0 else 0
    )
    degrade_window_limit = (
        ctx_tokens - min_reply - reserve_half - sys_tokens - img_tokens
        if ctx_tokens > 0 else 0
    )
    effective_window_limit = max(window_limit, degrade_window_limit)
    if hosted:
        raw_cap = int(getattr(agent.cfg, "max_prompt_tokens", 0) or 60000)
        hosted_trim_limit = raw_cap - sys_tokens - img_tokens
        trim_limit = (
            min(hosted_trim_limit, effective_window_limit)
            if ctx_tokens > 0 else hosted_trim_limit
        )
        enforce_trim = (raw_cap > 0) or (ctx_tokens > 0)
    else:
        trim_limit = effective_window_limit
        enforce_trim = ctx_tokens > 0
    user = assemble(notes_prefix, repo_map, src)
    notices: list[str] = []
    if ctx_tokens > 0 and est(user) > effective_window_limit:
        # 1. project notes / memory / checklist are the first to go
        if notes_prefix:
            notes_prefix = ""
            notices.append("project notes omitted")
            user = assemble(notes_prefix, repo_map, src)
    if ctx_tokens > 0 and est(user) > effective_window_limit:
        # 2. a smaller map (the model can `outline`/`find` for the rest)
        import copy as _copy
        small = _copy.copy(agent.cfg)
        for _ in range(2):
            if est(user) <= effective_window_limit:
                break
            small.flat_map_token_budget = max(
                200, int(small.flat_map_token_budget) // 2)
            try:
                repo_map, _t = agent.index.map_for_prompt(small, task=task)
            except TypeError:
                break
            user = assemble(notes_prefix, repo_map, src)
            notices.append(f"map shrunk to ~{small.flat_map_token_budget}"
                           " tokens")
    if enforce_trim and est(user) > trim_limit:
        # 3. pack source by evidence utility (pinned requirement anchors,
        # diagnostics, then keyword/graph/information-per-token score)
        head = assemble(notes_prefix, repo_map, "")
        src, dropped = _trim_gathered(
            src, lambda text: est(head) + est(text) > trim_limit,
            requirements=getattr(agent, "requirements", None),
            diagnostics=(agent.valid_active_diagnostics()
                         if hasattr(agent, "valid_active_diagnostics")
                         else getattr(agent, "active_diagnostics", None)),
            index=agent.index)
        if dropped:
            notices.append(f"{dropped} older source item(s) trimmed")
        user = assemble(notes_prefix, repo_map, src)
    user_content = imagegen_mod.make_multimodal_content(user, images)
    effective_reply = preflight_context_budget(
        agent.cfg,
        agent.client,
        [{"role": "system", "content": brief},
         {"role": "user", "content": user_content}],
        agent._answer_max_tokens(max_tokens),
        phase="answer",
        images=images,
        task=task,
        pinned_tokens=est(pin_section) if pin_section else 0,
        min_reply_tokens=(min(agent._answer_max_tokens(max_tokens), max(2048, base_reply))
                          if (creative and ctx_tokens >= 10000) else 256),
        creative=creative,
        allow_shrink_reply=True,
        notices=notices,
    )
    if notices:
        print("[answer prompt over budget; degraded: "
              + "; ".join(notices) + "]", file=sys.stderr)
        agent._emit("degrade", notices=notices)
    print(f"[answer context ~{est(user) + sys_tokens + img_tokens} tokens]",
          file=sys.stderr)
    # Record the final assembly (not an earlier draft): the section
    # counts/hashes describe exactly the text built above, after any
    # degradation. No section text is retained.
    try:
        brief_override = prompts_mod.override_source(agent.cfg, "answer")
        fmt_override = prompts_mod.override_source(agent.cfg, "edit_format")
        prompt_inspect_mod.note_section(
            "answer:system", brief,
            reason=(f"pack={prompts_mod.pack_for(agent.cfg)}; "
                    f"answer_override={brief_override or 'builtin'}; "
                    f"edit_format_override={fmt_override or 'builtin'}"),
            matched=("prompt:answer",))
        if notes_prefix:
            prompt_inspect_mod.note_section(
                "answer:notes", notes_prefix,
                reason="project instructions, memory, todo, MCP notes",
                matched=(prompt_inspect_mod.memory_ids(notes_prefix)
                         + (("instructions",) if project_notes else ())
                         + (("todo",) if todo_notes else ())
                         + (("mcp",) if mcp_notes else ())))
        else:
            prompt_inspect_mod.note_section(
                "answer:notes", None, disposition="pruned",
                reason="omitted: answer prompt over budget")
            for name in ("answer:notes:project-instructions",
                         "answer:notes:memory", "answer:notes:todo",
                         "answer:notes:mcp"):
                prompt_inspect_mod.note_section(
                    name, None, disposition="pruned",
                    reason="omitted: answer prompt over budget")
        if pin_section:
            prompt_inspect_mod.note_section(
                "answer:pinned", pin_section,
                reason="explicit pins kept ahead of packed source")
        else:
            prompt_inspect_mod.note_disabled(
                "answer:pinned", "no explicit pins")
        prompt_inspect_mod.note_section(
            "answer:map", f"PROJECT MAP\n\n{repo_map}\n\n",
            reason=f"map_tier={_tier}")
        prompt_inspect_mod.note_section(
            "answer:source", f"SOURCE YOU REQUESTED\n\n{src}\n\n",
            disposition=("truncated" if dropped else "kept"),
            reason=(f"items_dropped={dropped}; packer=utility"
                    if dropped else "all gathered items kept"))
        prompt_inspect_mod.note_section(
            "answer:task", f"TASK\n{task}" + need_hint,
            reason="user task text")
        if dropped:
            prompt_inspect_mod.current_capture().set_pruned(
                "answer:source", f"{dropped} older source item(s) trimmed")
        for notice in notices:
            if "omitted" in notice:
                prompt_inspect_mod.current_capture().set_pruned(
                    "answer:notes", notice)
            elif "map shrunk" in notice:
                prompt_inspect_mod.current_capture().set_pruned(
                    "answer:map", notice)
            elif "reply budget" in notice:
                prompt_inspect_mod.current_capture().set_pruned(
                    "answer:reply-budget", notice)
    except Exception:
        pass
    return agent._chat_needs(
        lambda m: agent.client.chat(
            m, max_tokens=effective_reply,
            stream=stream, **edit_generation_thinking_off(agent)),
        [{"role": "system", "content": brief},
         {"role": "user", "content": user_content}])

# ------------------------------------------------------------------- edits
def apply_structured(agent, reply: str, dry_run: bool, task: str = "",
                      gathered: str = "", backup_dir=None) -> tuple[list, str]:
    """Apply a structured-mode reply: strict parse, local guard, materialize
    to legacy whole-file edits, then the atomic transaction (or per-file
    apply when atomic_edits is off). No salvage and no partial application;
    a rejected reply yields failed results, never a half-written batch."""
    from ..edits import (StructuredReplyError, materialize_structured_edits,
                        parse_structured_reply)
    from ..verify import validate_structured_reply
    agent._set_site("repair")
    try:
        intents, edits = parse_structured_reply(reply or "")
    except StructuredReplyError as e:
        _record_schema_rejection(agent, str(e))
        return [Result(False, "*",
                       f"structured reply rejected: {e}")], reply
    if not intents and not edits:
        return [], reply          # the explicit no-change object
    allowlist = agent._write_allowlist()
    read_spans = agent._read_spans or None
    errors = validate_structured_reply(
        agent.index.root, intents, edits, allowed_files=allowlist,
        read_spans=read_spans, cfg=agent.cfg)
    if errors:
        _record_schema_rejection(agent, "; ".join(errors[:5]))
        return [Result(False, "*", "structured reply rejected: "
                       + "; ".join(errors[:5]))], reply
    mat = materialize_structured_edits(
        agent.index.root, intents, edits, allowed_files=allowlist,
        read_spans=read_spans, cfg=agent.cfg)
    if not mat.ok:
        _record_schema_rejection(agent, "; ".join(mat.errors[:5]))
        return [Result(False, "*", "structured reply rejected: "
                       + "; ".join(mat.errors[:5]))], reply
    if dry_run:
        return list(mat.results), reply
    edits_legacy = list(mat.edits)
    if atomic_edits_enabled(agent.cfg):
        results = _svc.apply_edits_atomic(
            agent.index.root, edits_legacy, backup=agent.cfg.backup,
            backup_dir=backup_dir, cfg=agent.cfg, allowlist=allowlist)
    else:
        results = _svc.apply_edits(
            agent.index.root, edits_legacy, backup=agent.cfg.backup,
            dry_run=False, backup_dir=backup_dir, cfg=agent.cfg,
            allowlist=allowlist)
    return results, reply

def _replacements_on_disk(root, blocks) -> bool:
    """Require surviving, unambiguous replacement lines for a verified close."""
    from .. import security
    if not blocks:
        return False
    for block in blocks:
        try:
            path = security.resolve_safe_path(root, block.file)
            if not path.is_file():
                return False
            current = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, security.SecurityError):
            return False
        if (not block.search or block.search in current
                or not _replace_already_present(current, block.replace)):
            return False
    return True


def block_already_applied(agent, block) -> bool:
    """True when the target file already holds this block's intended result.

    A repair round that re-emits an edit whose effect is already on disk (a
    gather-phase shell mutation, an earlier partial apply, or a retry after a
    successful write) must be treated as success, not looped forever."""
    rel = fileio.normalise_rel(getattr(block, "file", "") or "")
    if not rel:
        return False
    path = Path(agent.index.root) / rel
    if getattr(block, "delete", False):
        return not path.exists()
    try:
        current = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    replace = str(getattr(block, "replace", "") or "")
    search = str(getattr(block, "search", "") or "")
    if not search.strip():
        return bool(replace.strip()) and \
            current.rstrip() == replace.rstrip()
    # Anchored blocks cannot be compared without re-running the locator; an
    # exact SEARCH miss + present REPLACE is still strong evidence.
    if search and search not in current:
        return bool(replace.strip()) and replace.rstrip() in current
    return False


def failure_already_applied(agent, reply: str, failure) -> bool:
    if getattr(failure, "ok", False):
        return False
    for block in parse_edits(reply):
        if _same_rel(block.file, failure.file) \
                and block_already_applied(agent, block):
            return True
    return False


def reply_was_cut(client) -> bool:
    """True when the last reply stopped abnormally before completion (stream
    truncation, output cap, incomplete stream, repeated-token abort, or
    reasoning-only exhaustion)."""
    if bool(getattr(client, "stream_truncated", False)):
        return True
    from ..interleaved import (
        FINISH_INCOMPLETE_STREAM,
        FINISH_OUTPUT_CAP,
        FINISH_REASONING_ONLY,
        FINISH_REPEATED_TOKEN,
        normalize_finish_reason,
    )
    raw = str(getattr(client, "last_finish_reason", "") or "")
    terminal = normalize_finish_reason(raw)
    return terminal in (
        FINISH_OUTPUT_CAP,
        FINISH_INCOMPLETE_STREAM,
        FINISH_REPEATED_TOKEN,
        FINISH_REASONING_ONLY,
    )


def task_names_file(task: str, rel: str) -> bool:
    """Whether the user's task names `rel` (so its failure is not optional)."""
    name = fileio.normalise_rel(rel)
    if not name:
        return False
    low = str(task or "").lower()
    return name.lower() in low or Path(name).name.lower() in low


def run_apply(agent, reply: str, dry_run: bool, repair_rounds: int | None = None,
          task: str = "", gathered: str = "",
          backup_dir=None) -> tuple[list, str]:
    """Parse and apply the edits in `reply`, feeding any failures back to
    the model (up to `repair_rounds` times) so it can re-anchor its
    search text. Returns (results, final_reply_text).

    A brand-new file is created from its block as soon as the block parses;
    only a block that must match existing text needs the repair loop."""
    if agent._structured_mode():
        return agent._apply_structured(reply, dry_run, task=task,
                                      gathered=gathered,
                                      backup_dir=backup_dir)
    if repair_rounds is None:
        repair_rounds = agent.cfg.repair_rounds
    # WP-9801: remember the task text for the per-apply test-tampering guard
    # (apply_once also sees cfg._task_text set by gather).
    try:
        agent._last_apply_task = str(task or "")
    except Exception:
        pass
    agent._set_site("repair")
    # Files whose blocks in this reply were no-ops (SEARCH == REPLACE) and
    # dropped by parse_edits; loop.run_task reads this to treat fabricated
    # null edits as a refusal. Reset on every call.
    agent.noop_discards: list[str] = []
    _svc.parse_edits(reply, discards=agent.noop_discards)
    # Truncation continuation: when the streamed reply was cut off at the
    # output cap (`stream_truncated`; `last_finish_reason` is not set for
    # streams), keep the complete blocks, name the files still to do, and
    # ask for just those. Bounded by a char budget and a round cap.
    cont_budget = 0 if dry_run else \
        max(1, int(getattr(agent.cfg, "max_tokens_answer", 40000))) * 4
    cont_rounds = 0
    empty_rounds = 0
    chunk_mode = False
    chunk_rounds = 0
    chunk_cap = 6       # WP-8522 / BUG-007: bound the single-chunk continuation
    last_cut_key: tuple = ()
    cont_cap = max(0, int(getattr(agent.cfg, "max_continuation_rounds", 0)
                          or 0))
    # Each continuation is a fresh conversation, so the source already seen
    # rides along (most recent slice if over budget); otherwise the model
    # asks to `read` again instead of writing blocks.
    cont_source = (gathered or getattr(agent, "gathered_source", "") or "").strip()
    if cont_source:
        limit = max(4000, int(getattr(agent.cfg, "max_gathered_chars",
                                       24000) or 24000))
        if len(cont_source) > limit:
            cont_source = ("[earlier gathered source trimmed]\n"
                           + cont_source[-limit:])
        cont_source = f"SOURCE YOU REQUESTED\n\n{cont_source}\n\n"
    while (reply_was_cut(agent.client) or chunk_mode) \
            and cont_budget > 0 \
            and not agent._task_budget_exceeded("continuation"):
        cont_rounds += 1
        if cont_cap and cont_rounds > cont_cap:
            print(f"\n[continuation loop reached its {cont_cap}"
                  "-round cap; stopping]", file=sys.stderr)
            break
        parsed = _svc.parse_edits(reply)
        done_files = {_norm_key(b.file) for b in parsed}
        # Drop the unfinished block at the cut-off point; the model is
        # about to re-emit it, and it would poison later repair rounds.
        if reply_was_cut(agent.client):
            trimmed = agent._trim_dangling_block(reply)
            if trimmed != reply:
                print("[dropped the unfinished block at the cut-off "
                      "point; asking for it again]", file=sys.stderr)
                reply = trimmed
        cont_budget -= len(reply)
        if chunk_mode and not reply_was_cut(agent.client):
            # WP-8522 / BUG-007: the previous single-small-chunk reply landed
            # cleanly (finish == stop). Ask for the NEXT chunk so the rest of
            # the file is not silently dropped after the first chunk.
            chunk_rounds += 1
            if chunk_rounds > chunk_cap:
                print(f"\n[chunk continuation reached its {chunk_cap}"
                      "-chunk cap; stopping]", file=sys.stderr)
                break
            print(f"\n[continuing with the next chunk ({chunk_rounds}/"
                  f"{chunk_cap}); {len(done_files)} file(s) in progress]",
                  file=sys.stderr)
            prompt = (
                f"TASK\n{task}\n\n{cont_source}"
                "FILES IN PROGRESS (you delivered the first chunk of these):\n"
                + "\n".join(f"- {f}" for f in sorted(done_files)) +
                "\n\nEmit the NEXT chunk of the remaining edits for the "
                "files above: a few small search/replace blocks covering "
                "the next portion. Never re-emit a chunk you already sent, "
                "and never emit a whole large file in one block. If "
                "everything is now covered, reply with a single line: "
                "NOTHING MORE.")
        elif done_files:
            empty_rounds = 0
            print(f"\n[reply hit the output limit mid-way; continuing with "
                  f"{len(done_files)} file(s) done so far]", file=sys.stderr)
            prompt = (
                f"TASK\n{task}\n\n{cont_source}"
                f"EDITS ALREADY DELIVERED (do NOT repeat these):\n"
                + "\n".join(f"- {f}" for f in sorted(done_files)) +
                "\n\nYour previous reply was CUT OFF by the output "
                "token limit. Emit ONLY the remaining search/replace "
                "blocks for files not listed above -- at most two or "
                "three files per reply, never a whole large file in "
                "one REPLACE. If everything is already covered, reply "
                "with a single line: NOTHING MORE.")
        elif empty_rounds:
            # The generic re-ask was also cut off: escalate once to a
            # single-small-chunk demand.
            chunk_mode = True
            print("\n[reply was cut off before any complete block again; "
                  "asking for a single small chunk]", file=sys.stderr)
            prompt = (
                f"TASK\n{task}\n\n{cont_source}"
                "Your replies keep getting CUT OFF by the output token "
                "limit because they are far too long. STOP emitting the "
                "whole file. Emit exactly ONE search/replace block that "
                "covers only the FIRST ~30 lines of the file -- nothing "
                "else. The remaining content is requested in later turns.")
        else:
            # Cut off before one block finished: re-ask, teaching the chunk
            # protocol for files too large for one message.
            print("\n[reply was cut off before any complete block; "
                  "re-asking for the file]", file=sys.stderr)
            prompt = (
                f"TASK\n{task}\n\n{cont_source}"
                "Your previous reply was CUT OFF by the output token "
                "limit before it finished even one block, so nothing was "
                "saved. Emit the search/replace blocks again now. If a "
                "file is large, split it into chunks of at most ~80 lines "
                "across successive blocks. Emit blocks only, no "
                "explanation.")
        cont_msgs = [{"role": "system", "content": agent._answer_sys()},
                     {"role": "user", "content": prompt}]
        cont_tokens = preflight_context_budget(
            agent.cfg, agent.client, cont_msgs,
            agent._answer_max_tokens(None),
            phase="answer", task=task, min_reply_tokens=256,
            creative=bool(getattr(agent, "_creative_task", False)),
            allow_shrink_reply=True,
        )
        more = agent._chat_at(
            "temperature_answer",
            cont_msgs,
            max_tokens=cont_tokens,
            stream=True,
            **edit_generation_thinking_off(agent),
        )
        more_has_edits = bool(_svc.parse_edits(more))
        if "NOTHING MORE" in more and not more_has_edits:
            break
        if not more_has_edits:
            if reply_was_cut(agent.client):
                # The re-ask was also cut off: one escalated attempt, then stop.
                empty_rounds += 1
                if empty_rounds >= 2:
                    print("\n[repeatedly cut off before any complete "
                          "block; stopping the continuation loop]",
                          file=sys.stderr)
                    break
                print("[re-ask was truncated too; trying once more]",
                      file=sys.stderr)
                continue
            # No blocks at all (NOTHING MORE / DONE / prose): stop.
            break
        empty_rounds = 0
        reply = (reply.rstrip() + "\n\n" + more) if reply.strip() else more
        # Stop after the SAME cut twice: re-asking an identical truncated
        # suffix cannot produce a different result.
        cut_key = (len(reply), reply[-160:]) if reply_was_cut(agent.client) \
            else ()
        if cut_key and cut_key == last_cut_key:
            print("\n[the same continuation suffix was cut twice; stopping "
                  "the continuation loop]", file=sys.stderr)
            break
        last_cut_key = cut_key
    # Trim a dangling tail the loop above did not (a truncated first
    # reply, or the last round when the budget ran out), so repair prompts
    # never echo half a block.
    if reply_was_cut(agent.client):
        reply = agent._trim_dangling_block(reply)
    # Post-edit check baseline: the findings these files ALREADY had
    # before this call touches them, so only new problems get fed back.
    post_check = not dry_run and bool(getattr(agent.cfg, "post_edit_check",
                                              True))
    baseline: dict[str, list[str]] = {}
    if post_check:
        agent._baseline_findings(baseline, _svc.parse_edits(reply))
    # A first reply cut off before any block completed is re-asked for a whole
    # file; the re-emitted empty-SEARCH whole-file form is deliberate.
    results = agent._apply_counted(reply, dry_run, backup_dir,
                                   allow_whole_file=cont_rounds > 0)
    # Captured before the repair loop reassigns `reply`; used by the
    # completion loop below.
    delivered = {_norm_key(b.file) for b in _svc.parse_edits(reply)}
    deferred = bool(_MORE_TO_DO_RE.search(reply))

    # A rejected draft already spent the full answer budget once; each
    # repair re-ask gets a smaller one (BUG-218), so a model that keeps
    # re-emitting the same failing whole-file draft cannot burn the full
    # cap every round. Floor 2048 keeps one real block possible.
    full_answer = max(512, int(getattr(agent.cfg, "max_tokens_answer",
                                       40000) or 40000))
    # A repair reply that was cut off and re-asked with the explicit
    # "empty-SEARCH whole-file" instruction is a deliberate whole-file rewrite:
    # its empty SEARCH is the point, not an accident (BUG-008's guard is for
    # the un-asked empty-SEARCH the model invents on its own).
    allow_whole = False
    # WP-9801: bound repeated edit-protocol re-anchor prompts to ONE crisp
    # reminder per apply loop; repeated malformed-format replies stop cleanly.
    protocol_limiter = guards_mod.MicroStepRetryLimiter(
        max_protocol_reminders=1)
    for _round in range(repair_rounds):
        failures = [r for r in results if not r.ok]
        if not failures:
            break
        # A repair whose intended final state is ALREADY on disk is a
        # success. This stops the "already applied" loop after an earlier
        # partial apply or a gather-phase write.
        if not dry_run:
            fixed = []
            for r in results:
                if not r.ok and failure_already_applied(agent, reply, r):
                    fixed.append(Result(
                        True, r.file,
                        "already applied: the file already matches the "
                        "intended final state", fuzzy=getattr(r, "fuzzy",
                                                             False)))
                else:
                    fixed.append(r)
            if any(not r.ok for r in results) and all(r.ok for r in fixed):
                results = fixed
                print("[repair skipped: the target already matches the "
                      "intended final state]", file=sys.stderr)
                break
            results = fixed
            failures = [r for r in results if not r.ok]
            if not failures:
                break
        # After ONE failure, a file the user did not ask about is optional:
        # do not keep spending repair rounds on it. Only narrow when at least
        # one requested file still needs work (a generic "implement the
        # project" task names none, so it keeps the normal path).
        if _round >= 1:
            named = [r for r in failures if task_names_file(task, r.file)]
            if named and len(named) < len(failures):
                skipped = sorted({r.file for r in failures
                                  if not task_names_file(task, r.file)})
                print(f"[repair skipping optional non-requested file(s) "
                      f"after one failure: {', '.join(skipped)}]",
                      file=sys.stderr)
                failures = named
        if all(any(marker in str(r.message or "").lower()
                   for marker in ("denied by policy",
                                  "permission denied by user"))
               for r in failures):
            ev_log = getattr(agent, "events", None)
            if ev_log is not None:
                for r in failures:
                    ev_log.emit("gate_error", gate="policy",
                                obs_code="permission_denial",
                                file=r.file, failed=len(failures))
            break
        flood = next((r for r in failures
                      if str(r.message or "").startswith("malformed edit blocks:")),
                     None)
        if flood is not None:
            # BUG-002: a degenerate reply is ONE malformed-format failure.
            # Re-anchoring cannot fix thousands of incomplete blocks; abort
            # the repair loop with the concise diagnostic instead of echoing
            # every block error into the next prompt.
            print(f"\n[{flood.message}]", file=sys.stderr)
            print("[malformed-format failure: aborting re-anchor repair for "
                  "this reply]", file=sys.stderr)
            break
        protocol_markers = (
            "malformed edit block", "no `--- file:", "no edit block",
            "did not contain a usable edit block", "no usable block",
            "expected edit representation")
        is_protocol_failure = any(
            any(marker in str(getattr(r, "message", "") or "").lower()
                for marker in protocol_markers)
            for r in failures)
        if (is_protocol_failure and _micro_step_protocol_cap_active(agent)
                and not protocol_limiter.allow_protocol_reminder()):
            print("  [edit protocol reminder already spent; stopping the "
                  "re-anchor loop with a concise failure instead of looping]",
                  file=sys.stderr)
            break
        if agent._task_budget_exceeded("repair"):
            break
        repair_tokens = max(2048, full_answer // (2 * (_round + 1)))
        print(f"\n[{len(failures)} block(s) failed; asking the model to re-anchor]", file=sys.stderr)
        # BUG-002: the repair prompt stays tiny even when many blocks fail:
        # dedupe identical (file, message) reports and cap the list.
        fb_pairs = list(dict.fromkeys(
            (r.file, str(r.message or "")) for r in failures))
        fb = "\n".join(f"- {f}: {m}"
                       for f, m in fb_pairs[:MALFORMED_BLOCK_CAP])
        if len(fb) > 4000:
            fb = fb[:4000].rsplit("\n", 1)[0]   # cap on whole lines
        if len(fb_pairs) > MALFORMED_BLOCK_CAP:
            fb += (f"\n- ... (+{len(fb_pairs) - MALFORMED_BLOCK_CAP} "
                   "more failure(s) omitted)")
        # Ground the repair prompt in the files on disk (the region around
        # the fuzzy-matched anchor), not the gathered buffer.
        prev_blocks = agent._failed_block_texts(reply, failures)
        src_slice = agent._repair_source(failures[:MALFORMED_BLOCK_CAP],
                                         prev_blocks)
        # A placeholder-creation refusal is a rename-protocol problem, not
        # an anchor problem; the generic "copy the SEARCH text" wording
        # would invite doomed full-content re-typing.
        rename_refusals = [r for r in failures
                           if "placeholder comment" in r.message]
        extras: list[str] = []
        if rename_refusals:
            names = ", ".join(sorted({r.file for r in rename_refusals}))
            extras.append(
                f"RENAME PROTOCOL FOR {names}: these creations were "
                "refused because they are placeholders with no matching "
                "clearing block. Do NOT copy any file contents into your "
                "reply -- a whole-file SEARCH would be cut off by the "
                "output limit and is wasted effort. Instead emit ONLY:\n"
                "(1) one block for each NEW path: empty SEARCH section "
                "(nothing between <<<<<<< SEARCH and =======), REPLACE "
                "is a single short comment line;\n"
                "(2) one block for each OLD path being renamed away: its "
                "SEARCH may be just the FIRST 3-5 lines of the old file "
                "and its REPLACE must be EMPTY -- Pedacito recognises the "
                "pair and moves the entire real file itself.\n"
                "Keep this reply tiny: four blocks total, nothing else.")
        if any("no `--- FILE:" in str(r.message or "") for r in failures):
            extras.append(
                "MALFORMED FILE HEADER: every edit block must start with the "
                "exact line `--- FILE: relative/path.py` (the word FILE, a "
                "colon, then the existing relative path shown in SOURCE "
                "above). Do NOT create a new file to work around a bad "
                "header: re-emit the edit for the existing file you read.")
        if any("search block not found" in r.message for r in failures):
            # An anchor miss is often a botched whole-file rewrite; offer
            # the empty-SEARCH form, which needs no quote of the old text.
            extras.append(
                "WHOLE-FILE REWRITE: if one of these edits was meant to "
                "replace an entire file (typically implementing a stub), "
                "do NOT re-quote its old contents -- that is what just "
                "failed. Emit exactly one block for that file with an "
                "EMPTY SEARCH section (nothing between <<<<<<< SEARCH "
                "and =======) and the complete new content in REPLACE.")
            # ... and the form that cannot miss: a line range, quoted
            # from the numbers SOURCE already shows. Mojibake, a tab and
            # a CRLF all break a SEARCH match while the same two lines
            # addressed by number apply exactly.
            extras.append(
                "SMALL FIXES (LINES ANCHOR): when the change touches a "
                "few lines, stop quoting them -- put the range in the "
                "header and it replaces exactly those lines, with the "
                "SEARCH section ignored:\n"
                "--- FILE: path/to/file.ext LINES 40-46\n"
                "<<<<<<< SEARCH\n=======\n"
                "the new lines here\n"
                ">>>>>>> REPLACE\n"
                "The SOURCE above is numbered (`  40| text` -- those are "
                "the real line numbers, and each header says how many "
                "lines the file has). Use it when the SEARCH text looks "
                "identical to the source yet will not match: something "
                "in those bytes (a mangled character, a tab, a CR) is "
                "not what it shows. Never re-emit a SEARCH that already "
                "failed unchanged.")
        for r in failures[:MALFORMED_BLOCK_CAP]:
            agent._record_failed_hypothesis(r.file or "(edit)", r.message)
        ledger = agent._format_hypothesis_ledger()
        extra = ("\n\n" + "\n\n".join(extras)) if extras else ""
        if ledger:
            extra += "\n\n" + ledger
        repair_msgs = [
            {"role": "system", "content": agent._answer_sys()},
            {"role": "user", "content":
                f"SOURCE (current contents of the files that failed)\n\n{src_slice}\n\n"
                f"TASK\n{task}\n\n"
                f"YOUR PREVIOUS EDIT BLOCKS THAT FAILED:\n{prev_blocks}\n\n"
                f"These edits could not be applied:\n{fb}{extra}\n\n"
                "Output ONLY the corrected search/replace blocks for the "
                "failed edits -- do not repeat edits that already worked. "
                "Except where a note above says otherwise, copy the "
                "SEARCH text exactly from the SOURCE above, byte for "
                "byte, keeping its real indentation (ignore the "
                "line-number prefixes), and keep every block small. Do "
                "not ask for more context -- the source you need is "
                "provided."},
        ]
        eff_repair_tokens = preflight_context_budget(
            agent.cfg, agent.client, repair_msgs, repair_tokens,
            phase="repair", task=task,
            min_reply_tokens=min(repair_tokens, 256),
            allow_shrink_reply=True,
        )
        reply = agent._chat_at(
            "temperature_repair",
            repair_msgs,
            max_tokens=eff_repair_tokens,
            stream=True,
            **edit_generation_thinking_off(agent),
        )
        if getattr(agent.client, "stream_truncated", False):
            reply = agent._trim_dangling_block(reply)
        if not _svc.parse_edits(reply) \
                and getattr(agent.client, "stream_truncated", False):
            # Cut off before the first block closed: one smaller re-ask
            # (empty-SEARCH whole-file form) can fit under the cap.
            print("[repair reply was cut off mid-block; re-asking for "
                  "one small block]", file=sys.stderr)
            allow_whole = True
            cut_repair_msgs = [
                {"role": "system", "content": agent._answer_sys()},
                {"role": "user", "content":
                    f"SOURCE (current contents of the files that failed)\n\n{src_slice}\n\n"
                    f"TASK\n{task}\n\n"
                    "Your previous reply was CUT OFF by the output "
                    "token limit before it finished one edit block, "
                    "so nothing was saved. Emit exactly ONE "
                    "corrected block now -- nothing else. For a "
                    "whole-file rewrite, use an EMPTY SEARCH section "
                    "(nothing between <<<<<<< SEARCH and =======) "
                    "and put the new content in REPLACE; never "
                    "re-type the old content. Blocks only, no "
                    "explanation."},
            ]
            eff_cut_tokens = preflight_context_budget(
                agent.cfg, agent.client, cut_repair_msgs, repair_tokens,
                phase="repair", task=task,
                min_reply_tokens=min(repair_tokens, 256),
                allow_shrink_reply=True,
            )
            reply = agent._chat_at(
                "temperature_repair",
                cut_repair_msgs,
                max_tokens=eff_cut_tokens,
                stream=True,
                **edit_generation_thinking_off(agent),
            )
            if getattr(agent.client, "stream_truncated", False):
                reply = agent._trim_dangling_block(reply)
        if not _svc.parse_edits(reply):
            # Prose instead of blocks (e.g. "I need a read first"): the
            # same prompt will not end differently, so stop repairing.
            print("[repair produced no edit blocks; stopping]",
                  file=sys.stderr)
            break
        good = [r for r in results if r.ok]
        if post_check:
            agent._baseline_findings(baseline, _svc.parse_edits(reply))
        results = good + agent._apply_counted(reply, dry_run, backup_dir,
                                              allow_whole_file=allow_whole)

    # Completion loop: the answer prompt lets the model split a multi-file
    # task across turns. When a cleanly finished reply defers the rest, run
    # the next turn until it reports NOTHING MORE or emits no blocks.
    completion_cap = max(0, int(getattr(agent.cfg, "max_completion_rounds", 0)
                                or 0))
    # Token-derived budget so an endlessly deferring model stops on tokens.
    completion_budget = 0 if dry_run else \
        max(1, int(getattr(agent.cfg, "max_tokens_answer", 40000))) * 4
    if not dry_run and deferred:
        rounds_done = 0
        while (completion_cap <= 0 or rounds_done < completion_cap) \
                and completion_budget > 0 \
                and not agent._task_budget_exceeded("completion"):
            rounds_done += 1
            src = (gathered or "").strip()
            comp_msgs = [
                {"role": "system", "content": agent._answer_sys()},
                {"role": "user", "content":
                    f"TASK\n{task}\n\n"
                    + (f"SOURCE YOU REQUESTED\n\n{gathered}\n\n"
                       if src else "")
                    + "EDITS ALREADY DELIVERED (do NOT repeat these):\n"
                    + "\n".join(f"- {f}" for f in sorted(delivered))
                    + "\n\nYou indicated there is still work to do. "
                    "Emit ONLY the remaining search/replace blocks "
                    "now -- a few files at most, never a whole large "
                    "file in one block. If the task is actually "
                    "complete, reply with a single line: NOTHING "
                    "MORE."},
            ]
            comp_tokens = preflight_context_budget(
                agent.cfg, agent.client, comp_msgs,
                agent.cfg.max_tokens_answer,
                phase="answer", task=task, min_reply_tokens=256,
                allow_shrink_reply=True,
            )
            more = agent._chat_at(
                "temperature_answer",
                comp_msgs,
                max_tokens=comp_tokens,
                stream=True,
                **edit_generation_thinking_off(agent),
            )
            more_edits = _svc.parse_edits(more)
            if not more_edits:
                break                      # NOTHING MORE, or no blocks
            completion_budget -= len(more)
            reply = (reply.rstrip() + "\n\n" + more) if reply.strip() else more
            if post_check:
                agent._baseline_findings(baseline, more_edits)
            results += agent._apply_counted(more, dry_run, backup_dir)
            delivered |= {_norm_key(b.file) for b in more_edits}
            if not _MORE_TO_DO_RE.search(more):
                break
        if completion_budget <= 0:
            print("\n[completion loop token budget exhausted; stopping]",
                  file=sys.stderr)

    # Post-edit check: cheap lint of the files this call changed, diffed
    # against their pre-edit baseline, so only problems the edits
    # introduced are fed back. Runs last: the loops above are about
    # applying blocks at all, this one is about what they did.
    cli_requested = task_requests_cli_behavior(task)
    if post_check or (cli_requested and not dry_run):
        for _round in range(max(0, int(repair_rounds or 0))):
            if agent._task_budget_exceeded("post-edit check"):
                break
            changed = sorted({fileio.normalise_rel(r.file)
                              for r in results if r.ok and r.file})
            if not changed:
                break
            found: dict[str, list[str]] = {}
            if post_check:
                try:
                    current = diagnostics_mod.quick_findings(
                        agent.index.root, changed)
                except Exception:
                    current = {}
                found = diagnostics_mod.new_findings(baseline, current)
            if cli_requested and not dry_run:
                for rel_f, msg_f in validate_requested_cli_behavior(
                        agent.index.root, task, changed, cfg=agent.cfg):
                    rel_f = fileio.normalise_rel(rel_f) or changed[0]
                    bucket = found.setdefault(rel_f, [])
                    if msg_f not in bucket:
                        bucket.append(msg_f)
            if hasattr(agent, "bind_active_diagnostics"):
                agent.bind_active_diagnostics(found or {})
            else:
                agent.active_diagnostics = found or {}
            if not found:
                break
            for rel_f, msgs_f in sorted(found.items()):
                for msg_f in msgs_f:
                    agent._record_failed_hypothesis(rel_f, msg_f)
            ledger = agent._format_hypothesis_ledger()
            n = sum(len(v) for v in found.values())
            print(f"\n[post-edit check: {n} new finding(s) in the changed "
                  "files; asking for a fix]", file=sys.stderr)
            fix_msgs = [
                {"role": "system", "content": agent._answer_sys()},
                {"role": "user", "content":
                    f"TASK\n{task}\n\n"
                    "Your edits applied, but a quick lint / executable "
                    "behavior check of the changed files reports NEW "
                    "problems they introduced:\n"
                    f"{diagnostics_mod.render_findings(found)}\n\n"
                    + (f"{ledger}\n\n" if ledger else "")
                    + "SOURCE (current contents around each finding)\n\n"
                    f"{agent._diagnostics_source(found)}\n\n"
                    "Fix ONLY these problems with minimal search/"
                    "replace blocks -- copy the SEARCH text exactly "
                    "from the SOURCE above, byte for byte, keeping "
                    "its real indentation (ignore the line-number "
                    "prefixes). Do not repeat edits that already "
                    "worked and do not refactor anything else. If a "
                    "finding is a false positive or needs no code "
                    "change, reply with a single line: NOTHING MORE."},
            ]
            fix_tokens = preflight_context_budget(
                agent.cfg, agent.client, fix_msgs,
                agent.cfg.max_tokens_answer,
                phase="repair", task=task, min_reply_tokens=256,
                allow_shrink_reply=True,
            )
            fix = agent._chat_at(
                "temperature_repair",
                fix_msgs,
                max_tokens=fix_tokens,
                stream=True,
                **edit_generation_thinking_off(agent),
            )
            if getattr(agent.client, "stream_truncated", False):
                fix = agent._trim_dangling_block(fix)
            if not _svc.parse_edits(fix):
                break                      # NOTHING MORE, or no blocks
            # A file the fix touches for the first time gets its current
            # findings as baseline; files already baselined keep the
            # findings captured before this apply() call touched them.
            agent._baseline_findings(baseline, _svc.parse_edits(fix))
            reply = (reply.rstrip() + "\n\n" + fix) if reply.strip() else fix
            results += agent._apply_counted(fix, dry_run, backup_dir)
    if not dry_run and getattr(agent.cfg, "auto_heal_imports", True):
        # Deterministic import auto-healing (TECHNIQUES.md #19): once the
        # edits are on disk, an unambiguous missing import is a fact, not
        # a model decision. Fix the buffer and the file here, before any
        # test/lint subprocess or repair round can spend a call on it.
        from .. import verify as verify_mod
        receipts = verify_mod.auto_heal_static(
            results, root=agent.index.root, cfg=agent.cfg, persist=True)
        for receipt in receipts:
            print(f"  {receipt}", file=sys.stderr)
        if receipts:
            # The inserted import shifts every line below it: refresh the
            # index now so later ranges, receipts and checks name the
            # bytes actually on disk, not the pre-heal offsets.
            from .. import index as index_mod
            from ..edits.validate_targets import is_external_edit_target
            root_resolved = Path(agent.index.root).resolve()
            for rel in sorted({
                    r.file for r in results
                    if getattr(r, "ok", False) and r.file
                    and not str(getattr(r, "message", "") or "").startswith("not written")
                    and not is_external_edit_target(root_resolved, r.file)}):
                try:
                    index_mod.reindex_file(agent.index, rel, agent.cfg,
                                           save=False)
                except Exception:
                    pass
    from .. import verify as verify_mod
    tracker = getattr(agent, "requirements", None)
    if task and verify_mod.tracker_matches_task(tracker, task):
        tracker.observe_edit(results)
        if not dry_run and not any(not r.ok for r in results):
            tracker.observe_verified(
                {r.file for r in results if r.ok and r.file})
    return results, reply

# ------------------------------------------------------------- repair help
def trim_dangling_block(reply: str) -> str:
    """Drop a truncated reply's unfinished tail: everything from the last
    `--- FILE:` header (or a bare `<<<<<<< SEARCH`) that has no closing
    `>>>>>>> REPLACE`. Complete blocks are untouched."""
    if not reply:
        return reply
    heads = [m.start() for m in re.finditer(r"(?m)^---\s*FILE:", reply)]
    if not heads:
        return reply
    last = heads[-1]
    tail = reply[last:]
    if re.search(r"(?m)^>{5,}\s*REPLACE", tail):
        return reply               # final block is complete -- keep all
    cut = last
    # A bare SEARCH marker without a header can also be cut mid-block.
    m = re.search(r"(?m)^<{5,}\s*SEARCH", tail)
    if m and not re.search(r"(?m)^>{5,}\s*REPLACE", tail[m.end():]):
        cut = min(cut, last + m.start())
    trimmed = reply[:cut].rstrip()
    return trimmed + "\n" if trimmed else ""

def failed_block_texts(reply: str, failures) -> str:
    """Echo back the blocks the model wrote for the failed files, so it can
    see which search text missed. Anchored headers keep their suffix."""
    wanted = {_norm_key(r.file) for r in failures}
    out = []
    for e in _svc.parse_edits(reply):
        low = _norm_key(e.file)
        if any(low == w or low.endswith("/" + w) or
               (w and low.endswith(w)) for w in wanted if w):
            head = f"--- FILE: {e.file}"
            if e.lines:
                head += f" LINES {e.lines[0]}-{e.lines[1]}"
            elif e.symbol:
                head += f" SYMBOL {e.symbol}"
            out.append(f"{head}\n<<<<<<< SEARCH\n{e.search}\n"
                       f"=======\n{e.replace}\n>>>>>>> REPLACE")
    return "\n\n".join(out)[:6000] or "(previous blocks unavailable)"

def baseline_findings(agent, baseline: dict, edits) -> None:
    """Capture the lint findings each not-yet-seen file in `edits` has on
    disk right now, BEFORE any block touches it. First capture wins: a
    later round never re-baselines a file, so problems this apply() call
    introduces cannot launder themselves into the baseline."""
    fresh: list[str] = []
    for e in edits or []:
        rel = fileio.normalise_rel(e.file or "")
        if rel and rel not in baseline:
            baseline[rel] = []
            fresh.append(rel)
    if not fresh:
        return
    try:
        found = diagnostics_mod.quick_findings(agent.index.root, fresh)
    except Exception:
        found = {}
    for rel in fresh:
        baseline[rel] = found.get(rel, [])

def apply_counted(agent, reply: str, dry_run: bool, backup_dir=None,
                  allow_whole_file: bool = False) -> list:
    """`_apply_once` for apply()'s rounds, counting SEARCH blocks that
    matched nowhere (the eval's `search_mismatches`)."""
    results = agent._apply_once(reply, dry_run, backup_dir,
                                allow_whole_file=allow_whole_file)
    agent.search_mismatches += sum(
        1 for r in results
        if not r.ok and "search block not found" in r.message)
    return results

def apply_once(agent, reply: str, dry_run: bool, backup_dir=None,
               allow_whole_file: bool = False) -> list:
    """One parse-and-apply pass, with no repair round-trip. Duplicate FILE
    headers are not merged: apply_edits groups blocks by path and needs
    them separate to detect renames. SYMBOL anchors are resolved to line
    ranges here from the index when possible; anything the index misses is
    resolved from the AST at apply time (`apply_edits` owns the fallback),
    and zero-anchor SYMBOL/AFTER_SYMBOL blocks skip SEARCH quoting
    entirely."""
    discards: list = []
    parsed = _svc.parse_edits(reply, discards=discards)
    failed, edits = agent._resolve_symbol_anchors(parsed)
    guard_root = getattr(getattr(agent, "index", None), "root", None)
    guard_task = str(getattr(agent, "_last_apply_task", "") or "") \
        or str(getattr(agent.cfg, "_task_text", "") or "")
    guard_lock_exempt = set(getattr(agent, "_repair_lock_exempt", set()) or ())
    guard_preexisting = getattr(agent.cfg, "_task_preexisting", None)
    if guard_preexisting is None:
        guard_preexisting = {fileio.path_key(f, root=guard_root)
                             for f in getattr(agent.index, "files", ())}
    # Repair test-lock (TECHNIQUES.md #46): a gate-repair reply may not
    # rewrite pre-existing test files unless the task asks for test
    # changes. One-shot: armed by the repair re-ask, consumed by the
    # first REAL apply. Dry runs filter too (so a preflight dry-apply
    # sees exactly what the write will do) but keep the lock armed.
    if agent._repair_lock_task is not None:
        if not dry_run:
            lock_task = agent._repair_lock_task
            guard_task = lock_task or guard_task
            edits, locked = agent._filter_repair_test_edits(edits, lock_task)
            agent._repair_lock_task = None
            agent._repair_lock_exempt = set()
            failed.extend(locked)
        else:
            guard_task = agent._repair_lock_task or guard_task
            edits, locked = agent._filter_repair_test_edits(
                edits, agent._repair_lock_task)
            failed.extend(locked)
    # WP-9801 4B edit-safety: refuse unrequested edits to pre-existing test
    # files in the micro_step ratchet (the constrained loop). The task's own
    # created files and deterministic-gate exemptions stay allowed, as do
    # tasks that explicitly ask for test changes. Other loops keep their
    # historical test-lock/anti-tamper behavior (eval protected-file tests).
    cfg_mode = str(getattr(agent.cfg, "execution_mode", "") or "").strip().lower()
    active_mode = str(getattr(agent.cfg, "_execution_loop", "") or "").strip().lower()
    guard_loop_active = ("micro_step" in (cfg_mode, active_mode))
    if edits and guard_task and guard_loop_active:
        try:
            from .. import verify as verify_mod
            tracker = getattr(agent, "requirements", None)
            wants_tests = prompts_mod.wants_test_changes(guard_task)
            if not wants_tests and verify_mod.tracker_matches_task(
                    tracker, guard_task):
                wants_tests = any(
                    getattr(r, "is_edit", False)
                    and prompts_mod.wants_test_changes(getattr(r, "text", ""))
                    for r in tracker)
        except Exception:
            wants_tests = prompts_mod.wants_test_changes(guard_task)
        if not wants_tests:
            kept_guard: list = []
            guard_refused: list[tuple[str, str]] = []
            allowed_files = getattr(agent.cfg, "_task_allowed_files", None)
            for e in edits:
                key = fileio.path_key(e.file, root=guard_root)
                if key not in guard_preexisting or key in guard_lock_exempt:
                    kept_guard.append(e)
                    continue
                reason = guards_mod.test_tampering_guard(
                    guard_root, e.file, guard_task,
                    allowed_files=allowed_files)
                if reason:
                    failed.append(Result(False, e.file, reason))
                    guard_refused.append((e.file, reason))
                else:
                    kept_guard.append(e)
            edits = kept_guard
            if guard_refused:
                names = ", ".join(dict.fromkeys(
                    str(f) for f, _r in guard_refused))
                print(f"  [refused unrequested test-file edit(s): {names}; "
                      "the task does not ask to change tests]",
                      file=sys.stderr)
                emit = getattr(agent, "_emit", None)
                if callable(emit):
                    try:
                        emit("test_tamper_refused", files=names,
                             reason=guard_refused[0][1])
                    except Exception:
                        pass
    # Static-site build-hijack guard: a workspace that had no
    # package.json before the task may not gain one (nor a Tailwind /
    # PostCSS build config) unless the task asks for Node tooling.
    # Dry runs filter too, so a preflight sees exactly what will write.
    if edits:
        from .. import verify as verify_mod
        root = getattr(getattr(agent, "index", None), "root", None)
        preexisting = getattr(agent.cfg, "_task_preexisting", None)
        if preexisting is None:
            preexisting = {fileio.path_key(f, root=root) for f in agent.index.files}
        refused = verify_mod.unrequested_build_creations(
            preexisting, str(getattr(agent.cfg, "_task_text", "") or ""),
            [e.file for e in edits])
        if refused:
            bad_files = {fileio.path_key(f, root=root) for f in refused}
            edits = [e for e in edits
                     if fileio.path_key(e.file, root=root) not in bad_files]
            for f in refused:
                failed.append(Result(
                    False, f,
                    "refused: unrequested build-tool file -- this "
                    "workspace had no package.json before the task and "
                    "the task does not ask for npm/Node/Tailwind "
                    "tooling. A static site needs no build: write "
                    "standard semantic CSS in the linked stylesheet, "
                    "or load the Tailwind CDN script "
                    "(https://cdn.tailwindcss.com) in <head>."))
            print(f"  [refused {len(refused)} unrequested build-tool "
                   f"creation(s) ({', '.join(refused)}); the workspace "
                   "has no package.json and the task does not ask for "
                   "Node tooling]", file=sys.stderr)
    # A block the model started but never finished is not silently
    # ignored: it becomes a failed result the repair loop reports back.
    # BUG-002: identical (file, hint) reports are deduplicated, and a
    # degenerate reply that starts more than MALFORMED_BLOCK_CAP blocks
    # collapses into ONE diagnostic naming the count -- never thousands of
    # separate failures exploding the repair prompt.
    if not getattr(agent.client, "stream_truncated", False):
        bad_blocks = _svc.malformed_blocks(
            reply, len(parsed) + len(discards))
        if len(bad_blocks) > MALFORMED_BLOCK_CAP:
            names = sorted({f for f, _hint in bad_blocks})
            shown = ", ".join(names[:5])
            if len(names) > 5:
                shown += f" (+{len(names) - 5} more file(s))"
            failed.append(Result(
                False, names[0] if names else "(unknown file)",
                f"malformed edit blocks: {len(bad_blocks)} incomplete "
                f"block(s) in one reply (files: {shown}). This is a single "
                "malformed-format failure, not an anchor problem -- re-emit "
                "a few small, complete search/replace blocks."))
        else:
            for f, hint in dict.fromkeys(bad_blocks):
                failed.append(Result(False, f, f"malformed edit block: {hint}"))
    if edits and not dry_run:
        # never edit a file that is mid-merge: the conflict markers are
        # the user's to resolve, and an edit would bury them (shared helper).
        blocked: dict[str, str] = {}
        for e in edits:
            refusal = merge_conflict_refusal(agent.index.root, e.file)
            if refusal and e.file not in blocked:
                blocked[e.file] = refusal
        if blocked:
            for f, refusal in blocked.items():
                failed.append(Result(False, f, refusal))
            edits = [e for e in edits if e.file not in blocked]
    # BUG-007 / WP-8512: negative file constraints ("do not modify any existing
    # file" / "do not modify <path>") gate the ordinary answer path too, before
    # `apply_edits`/`apply_edits_atomic` is ever called. A dry run filters the
    # same way, so a preflight sees exactly what the write would refuse.
    deny_paths, forbids_existing, exempt_paths = negative_file_scope(
        str(getattr(agent.cfg, "_task_text", "") or ""))
    if deny_paths or forbids_existing:
        created = getattr(agent, "_task_created_keys", None) or set()
        kept_edits: list = []
        for e in edits:
            refusal = forbidden_target_refusal(
                agent, e.file, deny_paths, forbids_existing,
                created, exempt_paths)
            if refusal:
                failed.append(Result(False, e.file, refusal))
            else:
                kept_edits.append(e)
        edits = kept_edits
    # Final read-evidence guard: even if a caller bypasses preflight, an
    # edit to an existing file this run never read may not be written.
    if edits and not dry_run:
        spans = getattr(agent, "_read_spans", None) or {}
        if spans or getattr(agent, "read_any", False):
            created: set[str] = set()
            bdir = getattr(agent.cfg, "_backup_dir", None)
            if bdir:
                try:
                    created = {
                        fileio.path_key(x) for x in
                        fileio.created_manifest(bdir).read_text(
                            encoding="utf-8").splitlines() if x.strip()}
                except OSError:
                    created = set()
            written = getattr(agent, "_task_written_keys", None) or set()
            root = agent.index.root
            unread: list[str] = []
            kept_edits = []
            for e in edits:
                rel = fileio.normalise_rel(e.file)
                key = fileio.path_key(rel)
                path = root / rel
                if not path.is_file() or key in created or key in written:
                    kept_edits.append(e)
                    continue
                read = spans.get(key) or next(
                    (v for k, v in spans.items()
                     if k.endswith("/" + key) or key.endswith("/" + k)), None)
                if read:
                    kept_edits.append(e)
                elif rel not in unread:
                    unread.append(rel)
                    failed.append(Result(
                        False, rel,
                        "refused: unread edit -- this file was never `read` "
                        "in the lookup phase, so the edit's SEARCH text "
                        "cannot have come from the file. Read it first."))
            edits = kept_edits
    if edits and not dry_run and atomic_edits_enabled(agent.cfg):
        # Staged all-or-nothing transaction (WP-4105C): every candidate is
        # validated and snapshotted to a durable WAL before the first
        # write; a write failure rolls back the whole batch; a crash
        # mid-commit is recovered on the next run.
        if failed:
            # Some edits were already refused above (merge conflicts, the
            # repair test lock, unrequested build files): hold everything.
            held = [Result(False, e.file,
                           "not written: atomic_edits is on and another "
                           "file's edit was refused; fix that one and "
                           "resend ALL the blocks")
                    for e in edits]
            return failed + held
        return failed + _svc.apply_edits_atomic(
            agent.index.root, edits, backup=agent.cfg.backup,
            backup_dir=backup_dir, cfg=agent.cfg,
            allowlist=agent._write_allowlist(),
            allow_whole_file=allow_whole_file)
    if edits:
        failed += _svc.apply_edits(agent.index.root, edits,
                              backup=agent.cfg.backup, dry_run=dry_run,
                              backup_dir=backup_dir, cfg=agent.cfg,
                              allowlist=None if dry_run
                              else agent._write_allowlist(),
                              allow_whole_file=allow_whole_file)
    return failed

def write_allowlist(agent):
    """Normalised paths this task may modify when cfg.auto_allowlist is
    on: the files its title names, the files gather actually read, and the
    files gather already created (write/append/move/delete), MINUS the
    hard-deny paths the task forbids ("do not modify <path>", WP-8103).
    New creations stay allowed (apply_edits only gates existing files).
    None disables the gate."""
    if not getattr(agent.cfg, "auto_allowlist", False):
        return None
    reads = getattr(agent.cfg, "_task_reads", None)
    if reads is None:
        return None          # no gather ever armed the ledger
    allowed = set(getattr(agent.cfg, "_task_allowlist", None) or ())
    allowed |= set(reads)
    # Task-created paths: a file this task itself wrote during gather is by
    # definition in scope, even if no later read re-armed the ledger.
    allowed |= {fileio.normalise_rel(m)
                for m in (getattr(agent.cfg, "_task_mutations", None) or ())
                if m}
    # Hard-deny paths outrank everything: a task that says "do not modify X"
    # must never write X, even if it read X.
    root = getattr(getattr(agent, "index", None), "root", None)
    deny = {fileio.path_key(p, root=root)
            for p in (getattr(agent.cfg, "_task_deny", None) or ())}
    if deny:
        allowed = {p for p in allowed if fileio.path_key(p, root=root) not in deny}
    return allowed

def resolve_symbol_anchors(agent, edits: list) -> tuple[list, list]:
    """Resolve `SYMBOL` / `AFTER_SYMBOL` anchors, preferring the live AST
    span (`chunker.locate_symbol_span` on current file bytes) over a
    potentially stale index, and respecting `insert_after` (never
    overwriting `e.lines` on `insert_after` edits so `apply_edits`
    splices after the symbol instead of replacing it).

    When an earlier edit in the same batch already modifies `e.file`,
    later symbol anchors on that file stay unresolved here so
    `apply_edits` locates them against the evolving in-memory buffer.
    Returns `(failure Results, edits left to apply)`."""
    from ..chunker import locate_symbol_span
    results: list = []
    bad: set[str] = set()
    seen_files: set[str] = set()
    root = getattr(getattr(agent, "index", None), "root", None)
    for e in edits:
        fkey = fileio.path_key(e.file, root=root)
        prior_edit = fkey in seen_files
        seen_files.add(fkey)
        sym = e.symbol or e.insert_after
        if not sym or e.lines:
            continue
        if prior_edit:
            # An earlier block in this reply already mutates this file;
            # leave the anchor for `apply_edits` to locate against the
            # evolving in-memory text so sequential splices compose.
            continue
        # Prefer live AST / tree-sitter span on current disk bytes over a
        # potentially stale index.
        disk = locate_symbol_span(agent.index.root / e.file, sym)
        if disk is not None:
            if e.symbol and not e.insert_after:
                e.lines = (disk[0], disk[1])
            continue
        want = sym.strip().lower()
        same = [c for c in agent.index.find_symbol(sym)
                if fileio.path_key(c.file, root=root) == fkey]
        # find_symbol also matches via class members; only a name that
        # really ends with the symbol may be replaced.
        exact = [c for c in same
                 if str(c.qualname or "").strip().lower() == want
                 or str(c.qualname or "").strip().lower().endswith("." + want)]
        if len(exact) == 1:
            c = exact[0]
            if e.symbol and not e.insert_after:
                # A classheader chunk stands for the whole class.
                e.lines = (c.start, c.scope_end or c.end)
            continue
        bad.add(fkey)
        if not same:
            why = ("no definition by that name in this file; check the "
                   "spelling against an `outline`")
        elif not exact:
            why = ("no definition NAMED that in this file (it only "
                   "appears inside another unit); anchor with LINES "
                   "<start>-<end> from a `read`")
        else:
            listing = ", ".join(f"{c.qualname} L{c.start}-{c.end}"
                                for c in exact[:5])
            why = (f"{len(exact)} definitions match ({listing}); name "
                   "one exactly or anchor with LINES <start>-<end>")
        label = "AFTER_SYMBOL" if e.insert_after else "SYMBOL"
        results.append(Result(
            False, e.file,
            f"{label} anchor '{sym}': {why}"))
    if bad:
        edits = [e for e in edits if fileio.path_key(e.file, root=root) not in bad]
    return results, edits


# ARCH-24: explicit LoopServices DI (replaces the scattered
# _loop_attr/_agent_attr sys.modules lookups).
_svc = LoopServices()
_svc.register("apply_edits", apply_edits, agent=True)
_svc.register("apply_edits_atomic", apply_edits_atomic, agent=True)
_svc.register("malformed_blocks", malformed_blocks, agent=True)
_svc.register("mcp_injection", mcp_injection, agent=True)
_svc.register("parse_edits", parse_edits, agent=True)
