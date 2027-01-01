"""Gather phase helpers, requirement evidence state machine, prompts, and rehydration."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from pathlib import Path

from .. import action_log as action_log_mod
from .. import autopsy as autopsy_mod
from .. import events as events_mod
from .. import i18n
from .. import fileio
from .. import gitinfo
from .. import imagegen as imagegen_mod
from .. import instructions as instructions_mod
from .. import mcp as mcp_mod
from .. import memory as memory_mod
from .. import prompt_inspect as prompt_inspect_mod
from .. import prompts as prompts_mod
from .. import safety
from .. import security
from .. import select as select_mod
from .. import sessions as sessions_mod
from .. import skills as skills_mod
from .. import steering as steering_mod
from .. import todo as todo_mod
from .. import tools as tools_mod
from ..config import is_hosted
from ..config.schema import (
    capability_explicitly_disabled,
    capability_prompted_default,
)
from ..llm import (
    IMAGE_TOKENS_ESTIMATE,
    CancelledError,
    LLMError,
    _append_message_text,
    estimate_messages,
    estimate_tokens,
)
from ..tools import TOOL_HELP, dispatch, mcp_injection, schema_for
from ..tools.write import trim_to_complete_lines
from ..edits.validate_targets import malformed_write_path_refusal
from .context import (
    _OSCILLATION_WINDOW,
    _TAIL_PRIORITY_ACTIONS,
    _compact,
    _delivered_end,
    _delta_len,
    _detect_oscillation,
    _evict_duplicate_reads,
    _fold_spans,
    _group_cap_grep,
    _oscillation_key,
    _read_has_new_lines,
    _split_read_obs,
    _step_signature,
    sac_step_update,
)
from .types import (
    _FILE_CTX_RX,
    _FILE_EXT_RX,
    _FILE_TOKEN_RX,
    _NUMBERED_LINE_RX,
    _READ_HEAD_RX,
    _READ_STEP_REFETCH,
    EvidenceSpan,
    EvidenceStore,
    _norm_key,
    sha256_text,
    LoopServices,
    _agent_attr,
)


def _localized(key: str, fallback: str, **kwargs) -> str:
    """`i18n.t(key)` with an English fallback when a catalog lacks the key."""
    try:
        text = i18n.t(key, **kwargs)
    except Exception:
        text = key
    if text == key:
        try:
            return fallback.format(**kwargs) if kwargs else fallback
        except (KeyError, ValueError):
            return fallback
    return text


# Actions governed by the prompted-coding defaults (safe interactive
# workspace-write coding) vs explicit `allow_write = false` / `allow_shell =
# false` in any config layer, which must stay hard fail-closed.
_WRITE_CAPABILITY_ACTIONS = frozenset({
    "write", "append", "move", "delete", "rename", "rename_symbol", "undo",
    "codemod",
})
_SHELL_CAPABILITY_ACTIONS = frozenset({"run", "diagnose"})


def _capability_action(stepjson: dict) -> str:
    raw = str((stepjson or {}).get("action") or "").strip().lower()
    return _ACTION_FP_ALIASES.get(raw, raw)


def _explicit_capability_refusal(cfg, action: str) -> str:
    """The preserved refusal when a config layer explicitly turned a
    capability off (even with a live permission broker)."""
    act = _ACTION_FP_ALIASES.get(str(action or "").strip().lower(),
                                 str(action or "").strip().lower())
    if act in _WRITE_CAPABILITY_ACTIONS and capability_explicitly_disabled(
            cfg, "allow_write"):
        return (f"ERROR: `{action}` is disabled (config allow_write = false). "
                "Answer the task with search/replace edit blocks instead -- "
                "`read` the lines you want to change, then emit them in your "
                "final reply.")
    if act in _SHELL_CAPABILITY_ACTIONS and capability_explicitly_disabled(
            cfg, "allow_shell"):
        if act == "diagnose":
            return ("ERROR: `diagnose` is disabled (config allow_shell = false). "
                    "Enable allow_shell to let Pedacito run the project's "
                    "linter/type checker.")
        return ("ERROR: `run` is disabled (config allow_shell = false). Enable "
                "it to run tests or linters from the gather loop, or run the "
                "command yourself.")
    return ""


def _schema_for_cfg(cfg) -> dict:
    """`schema_for(cfg)` with explicit-off capabilities kept out of the
    action enum. Fresh interactive configs (unset) keep the broker-gated
    tools; explicit `allow_*=false` configs fail closed and are not offered."""
    schema = _svc.schema_for(cfg) if "_svc" in globals() else schema_for(cfg)
    try:
        enum = schema.get("properties", {}).get("action", {}).get("enum")
        if isinstance(enum, list):
            disabled: set[str] = set()
            if capability_explicitly_disabled(cfg, "allow_write"):
                disabled |= _WRITE_CAPABILITY_ACTIONS
            if capability_explicitly_disabled(cfg, "allow_shell"):
                disabled |= _SHELL_CAPABILITY_ACTIONS
            if disabled:
                schema = dict(schema)
                schema["properties"] = dict(schema.get("properties") or {})
                schema["properties"]["action"] = {
                    **schema["properties"].get("action", {}),
                    "enum": [a for a in enum if a not in disabled],
                }
    except Exception:
        pass
    return schema


_MAX_GATHER_RECOVERIES = 2

# Structured-mode (WP-4101B) re-asks after a reply fails strict JSON parsing or
# local validation before the run accepts the explicit no-change object.
_MAX_STRUCTURED_REASKS = 2

# Consecutive re-reads that add no new source before gather stops (one duplicate
# only gets a compact "already read" observation).
_MAX_DUPLICATE_READS = 2

# Failed steps (bad path, bad range, disabled action) are charged to the budget;
# a streak of errors or the same exact step repeated ends the gather phase.
_MAX_CONSECUTIVE_ERRORS = 4
_MAX_REPEATED_STEPS = 3

# BUG-012a: an identical FAILED step (bad path, inverted line range) is
# redirected by the failure cache below. BUG-320 pinned two redirect notes
# (a small model gets the exact cause twice); a third repeat with an
# unchanged world stops gather instead of resetting the repeat counter and
# letting the same bad `read` run 6+ times.
_MAX_FAILED_STEP_REPEATS = 3

_ACTION_FP_ALIASES = {
    "read_file": "read",
    "view": "read",
    "cat": "read",
    "edit": "edit_file",
    "edit_files": "edit_file",
    "replace": "edit_file",
    "str_replace": "edit_file",
    "create": "write",
    "create_file": "write",
    "write_file": "write",
    "delete_file": "delete",
    "remove_file": "delete",
    "rm": "delete",
    "mv": "move",
    "rename": "move",
    "move_file": "move",
    "search": "grep",
    "git_diff": "diff",
    "test": "run_test",
    "tests": "run_test",
    "pytest": "run_test",
    "bash": "run",
    "shell": "run",
    "done": "finish",
    "complete": "finish",
}
_VOLATILE_TIMING_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|seconds)\b", re.IGNORECASE)
_VOLATILE_ADDR_RE = re.compile(r"0x[0-9a-fA-F]+")
_VOLATILE_TMP_RE = re.compile(r"(?:/tmp|/private/tmp|C:\\\\Users\\\\[^\\\\]+\\\\AppData\\\\Local\\\\Temp)[^\s:)\"']+")


def normalize_action_fingerprint(step_or_action, args: dict | None = None) -> str:
    """Normalized action fingerprint across tool/step spelling & path aliases."""
    if isinstance(step_or_action, dict):
        raw_action = str(step_or_action.get("action") or step_or_action.get("tool") or "").strip().lower()
        payload = {k: v for k, v in step_or_action.items()
                   if k not in ("action", "tool", "reasoning", "thought", "thinking", "id")}
    else:
        raw_action = str(step_or_action or "").strip().lower()
        payload = dict(args or {})
    action = _ACTION_FP_ALIASES.get(raw_action, raw_action)
    norm: dict[str, object] = {}
    file_val = str(payload.get("file") or payload.get("path") or payload.get("filename") or "").strip()
    if file_val:
        norm["file"] = _norm_key(file_val)
    to_val = str(payload.get("to") or payload.get("target") or "").strip()
    if to_val:
        norm["to"] = _norm_key(to_val) if action in ("move", "delete", "write", "edit_file") else " ".join(to_val.split())
    start_val = payload.get("start") if payload.get("start") is not None else payload.get("start_line")
    end_val = payload.get("end") if payload.get("end") is not None else payload.get("end_line")
    if start_val not in (None, "", 0):
        norm["start"] = _as_step_int(start_val, 0)
    if end_val not in (None, "", 0):
        norm["end"] = _as_step_int(end_val, 0)
    for k in ("symbol", "pattern", "query", "command", "cmd", "filter", "operation", "server", "tool", "subcommand"):
        v = payload.get(k)
        if v not in (None, "", 0):
            norm[k] = " ".join(str(v).split())
    for k in ("search", "replace", "content"):
        v = payload.get(k)
        if isinstance(v, str) and v != "":
            norm[k] = sha256_text(v.replace("\r\n", "\n").replace("\r", "\n"))[:16]
    digest = sha256_text(json.dumps(norm, sort_keys=True, default=str))[:16]
    return f"{action}|{digest}"


def normalize_evidence_fingerprint(evidence_or_spans) -> str:
    """Normalized content-addressed fingerprint of an EvidenceStore or span list."""
    spans = getattr(evidence_or_spans, "spans", evidence_or_spans)
    if isinstance(spans, str):
        norm = " ".join(spans.split())
        return sha256_text(norm)[:24]
    rows: list[str] = []
    for sp in spans or ():
        f = _norm_key(getattr(sp, "file", "") or "")
        s = int(getattr(sp, "start", 0) or 0)
        e = int(getattr(sp, "end", 0) or 0)
        sha = str(getattr(sp, "content_sha", "") or "")
        if f or sha:
            rows.append(f"{f}:{s}-{e}:{sha[:16]}")
    rows = sorted(set(rows))
    return sha256_text("\n".join(rows))[:24]


def normalize_patch_fingerprint(items) -> str:
    """Normalized patch fingerprint for Results, FileDiffs, or (file, diff) pairs."""
    rows: list[str] = []
    for item in items or ():
        if isinstance(item, tuple) and len(item) >= 2:
            rel, text = _norm_key(str(item[0] or "")), str(item[1] or "")
            ok = True
        elif isinstance(item, dict):
            rel = _norm_key(str(item.get("file") or ""))
            text = str(item.get("diff") or item.get("after") or item.get("replace") or "")
            ok = bool(item.get("ok", True))
        else:
            rel = _norm_key(str(getattr(item, "file", "") or ""))
            text = str(getattr(item, "diff", "") or getattr(item, "after", "") or "")
            ok = bool(getattr(item, "ok", True))
        if not ok or not (rel or text):
            continue
        lines = [
            ln for ln in text.replace("\r\n", "\n").splitlines()
            if not ln.startswith("@@ ")
        ]
        rows.append(f"{rel}:{sha256_text(chr(10).join(lines))[:16]}")
    rows.sort()
    return sha256_text("\n".join(rows))[:24] if rows else ""


def normalize_test_outcome_fingerprint(output_or_failures, *, tests_ok: bool | None = None) -> str:
    """Normalized test-outcome fingerprint stripping timestamps/addresses/temp paths."""
    prefix = "pass:" if tests_ok is True else "fail:" if tests_ok is False else "unk:"
    if isinstance(output_or_failures, (list, tuple)):
        rows = sorted(
            f"{_norm_key(str(getattr(f, 'file', '') or ''))}:"
            f"{str(getattr(f, 'test_id', f) or '')}:"
            f"{str(getattr(f, 'signature', '') or '')}"
            for f in output_or_failures
        )
        return prefix + sha256_text("\n".join(rows))[:24]
    text = str(output_or_failures or "")
    text = _VOLATILE_ADDR_RE.sub("0xADDR", text)
    text = _VOLATILE_TMP_RE.sub("/TMP", text)
    text = _VOLATILE_TIMING_RE.sub("T", text)
    text = " ".join(text.split())
    return prefix + sha256_text(text)[:24]


def detect_cycle_period(seq: list[str] | tuple[str, ...]) -> int:
    """Return period (2 or 3) if the tail of `seq` is a repeating cycle, else 0."""
    items = list(seq or ())
    if len(items) >= 4 and items[-4:-2] == items[-2:] and items[-1] != items[-2]:
        return 2
    if len(items) >= 6 and items[-6:-3] == items[-3:] and len(set(items[-3:])) >= 2:
        return 3
    return 0


def _as_step_int(value, default: int) -> int:
    """Coerce a step's start/end value to int, falling back to `default`."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


# `tool_generate_image`'s success summary names the saved project-relative
# path. B8: that path was written by the image tool, so an answer-phase text
# block for it is a no-op confirmation, not a corrupting edit.
_GENERATED_IMAGE_RX = re.compile(
    r"Generated image saved to (.+?) \([^()]*\)")

# A numbered read header ("rel lines A-B:") is what credits the read ledger.
# A skeleton view ("rel [module]  [lines A-B] -- SKELETON view ...") is a
# successful read too, but its header does not match that pattern -- so the
# file used to stay "unread" forever (B9).
_SKELETON_HEAD_RX = re.compile(
    r"^.+? \[[^\]]*\]\s+\[lines (\d+)-(\d+)\] -- SKELETON view")


def note_generated_image(agent, obs: str) -> str:
    """Record one `generate_image` output path in this task's run ledger.

    Returns the normalised path when the observation is a successful image
    save, else "". The set is shared with `cfg._task_generated_images` so the
    answer/commit layers can tell an image this run produced (skip a text
    block as already satisfied) from a foreign binary asset (still refuse)."""
    m = _GENERATED_IMAGE_RX.search(str(obs or ""))
    if not m:
        return ""
    rel = fileio.normalise_rel(m.group(1).strip())
    if not rel:
        return ""
    key = fileio.path_key(rel)
    store = getattr(agent, "_generated_images", None)
    if not isinstance(store, set):
        store = set()
        agent._generated_images = store
    store.add(key)
    cfg_store = getattr(agent.cfg, "_task_generated_images", None)
    if not isinstance(cfg_store, set):
        cfg_store = set()
        agent.cfg._task_generated_images = cfg_store
    cfg_store.add(key)
    return rel


def _step_file_line_count(agent, rel: str) -> int:
    """Lines of `rel` as tool_read will count them, 0 when unreadable."""
    try:
        lines = fileio.read_lines(agent.index.root / rel)
    except OSError:
        return 0
    if lines and lines[-1] == "" and len(lines) > 1:
        lines = lines[:-1]
    return len(lines) if lines and lines != [""] else 0


def clamp_read_step(agent, step: dict) -> tuple[dict, int, bool]:
    """Clamp a plain-file `read` range to the file and to one deliverable page.

    B9: `read src/constants.js L1-100` on a 57-line file must become a clean
    `1-57` read that credits the read ledger. A whole-file range that is
    larger than `max_read_lines` is narrowed to that page too: requesting the
    full span makes `tool_read` return a SKELETON view whose header never
    matched the ledger, so the model kept re-reading the same file and the
    later edit was rejected as `unread`.

    Returns ``(step, total_lines, page_cut)``; the step is the original dict
    when no clamping applies. Only plain file reads are touched -- a symbol
    read keeps its intentional skeleton/definition resolution."""
    step = step if isinstance(step, dict) else {}
    if str(step.get("action") or "").strip().lower() != "read":
        return step, 0, False
    if str(step.get("symbol") or "").strip():
        return step, 0, False
    raw_file = str(step.get("file") or "").strip()
    if not raw_file:
        return step, 0, False
    rel = agent.index.resolve_file(raw_file) or fileio.normalise_rel(raw_file)
    if not rel or not (agent.index.root / rel).is_file():
        return step, 0, False
    total = _step_file_line_count(agent, rel)
    if total <= 0:
        return step, 0, False
    start = max(1, _as_step_int(step.get("start", 1), 1))
    end = _as_step_int(step.get("end", 0), 0) or total
    if start > total:
        return step, total, False   # a genuinely out-of-range start stays an ERROR
    new_end = min(end, total)
    max_lines = max(1, int(getattr(agent.cfg, "max_read_lines", 200) or 200))
    page_cut = new_end - start + 1 > max_lines
    if page_cut:
        new_end = start + max_lines - 1
    if new_end == end and not page_cut:
        return step, total, False
    clamped = dict(step)
    clamped["start"] = start
    clamped["end"] = new_end
    return clamped, total, page_cut


def skeleton_read_range(obs: str) -> tuple[int, int] | None:
    """The delivered range of a successful SKELETON read, or None."""
    if "SKELETON view" not in str(obs or ""):
        return None
    m = _SKELETON_HEAD_RX.match(str(obs or ""))
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    return (start, end) if start <= end else None


def inverted_read_range_error(step: dict) -> str:
    """The corrective observation for a `read` whose range is inverted.

    BUG-012a: `read src/main.js` with start=226, end=223 used to be tolerated
    (or reported only as "has only N lines"), so a small model re-picked it
    until the loop lease died. Returns "" for every other step.
    """
    step = step if isinstance(step, dict) else {}
    if str(step.get("action") or "").strip().lower() != "read":
        return ""
    start = _as_step_int(step.get("start", 1), 1)
    end = _as_step_int(step.get("end", 0), 0)
    if start > 0 and end > 0 and start > end:
        target = str(step.get("file") or step.get("symbol")
                     or "(no file)").strip()
        return (f"ERROR: inverted line range start={start} > end={end} for "
                f"{target}. This is an invalid line range: start must be <= "
                f"end (e.g. start={end}, end={start}).")
    return ""


def _failed_repeat_should_stop(count: int) -> bool:
    """True once an identical FAILED step has repeated enough (BUG-012a)."""
    return count >= _MAX_FAILED_STEP_REPEATS

# Read-only steps whose result cannot change when the previous step is the
# identical call. `read` has its own duplicate-range guard.
_DEDUP_STEP_ACTIONS = {"grep", "find", "outline", "usages", "callers",
                       "sessions", "diff", "git_diff", "diagnose", "api"}

# Read-only steps whose repeat (even many steps later) adds nothing while the
# index, the conversation and the working tree are unchanged.
_CACHEABLE_ACTIONS = {"grep", "find", "outline", "usages", "callers",
                      "context", "git", "git_diff", "diagnose", "sessions",
                      "fetch", "fetch_url", "web_search", "api"}
# Steps that can change what the cacheable ones return.
_MUTATING = {"write", "append", "move", "delete", "undo", "rename",
             "rename_symbol", "run",
             "run_test", "browser", "screenshot", "mcp", "mcp_call", "mcp_code",
             "task"}

# Steps discarded for a cut-off payload before gather gives up.
_MAX_PAYLOAD_CUTS = 2

# Bounded salvage rounds for a whole-file write whose continuations keep
# arriving cut off: beyond this many, gather stops instead of thrashing
# (GUI-01 / TUI-04).
_MAX_WRITE_CONTINUATIONS = 4

# A write-capable gather turn must not be starved below this reply budget when
# the model is emitting a whole-file write/append: the schema caps `content`
# at 8000 chars (~2.2k tokens), and anything less turns every large file into
# a cut-off payload that needs several continuation rounds (CLI-09 / TUI-04).
_WRITE_STEP_TOKEN_FLOOR = 3072

# Tool-call verbs that carry a whole file in `content`. The step schema only
# offers `write`/`append`, but the interleaved/native path and plain-word
# replies also use `create` / `write_file`; every spelling maps to a real
# write verb so a truncated payload is salvaged instead of discarded.
_WRITE_VERB_ALIASES = {"write": "write", "append": "append",
                       "create": "write", "write_file": "write",
                       "create_file": "write"}


def _write_step_budget(agent, step_schema: dict,
                       messages: list[dict] | None = None) -> int:
    """max_tokens_step for one gather turn, raised for write-capable steps.

    Clamps both `_WRITE_STEP_TOKEN_FLOOR` and the raised write budget to real
    available context headroom (accounting for `reserve_tokens`, any active
    `messages`, and `request_max_tokens_cap`) so tight 4k windows never
    overflow immediately (CLI-09 / TUI-04 / WP-9105)."""
    budget = int(getattr(agent.cfg, "max_tokens_step", 0) or 0)
    enum = ((step_schema or {}).get("properties", {}).get("action", {})
            .get("enum", []) or [])
    ctx = int(getattr(agent.cfg, "context_tokens", 0) or 0)
    reserve = int(getattr(agent.cfg, "reserve_tokens", 0) or 0)
    headroom = 0
    if ctx > 0:
        headroom = (max(128, ctx - reserve) if ctx > reserve
                    else max(128, ctx // 2))
        if messages:
            est = (getattr(getattr(agent, "client", None),
                           "estimate_tokens", None) or estimate_tokens)
            prompt_tok = estimate_messages(messages, est)
            avail = max(128, ctx - prompt_tok - min(256, max(64, reserve // 4)))
            headroom = min(headroom, avail)
        req_cap = int(getattr(agent.cfg, "request_max_tokens_cap", 0) or 0)
        if req_cap > 0:
            headroom = min(headroom, req_cap)
    if "write" in enum or "append" in enum:
        floor = _WRITE_STEP_TOKEN_FLOOR
        if headroom > 0:
            floor = min(floor, headroom)
        budget = max(budget, floor)
        answer = int(getattr(agent.cfg, "max_tokens_answer", 0) or 0)
        if answer > budget and headroom > budget:
            budget = min(answer, headroom)
    if headroom > 0 and budget > headroom:
        budget = headroom
    return budget


def salvage_write_prefix(stepjson: dict) -> dict | None:
    """Salvage the complete-line prefix of a truncated write payload.

    Accepts the step schema's ``write``/``append`` plus the ``create`` /
    ``write_file`` / ``create_file`` spellings the interleaved and plain-word
    paths use, mapping every one onto a real ``write``/``append`` verb.

    Returns {"action", "file", "content", "lines"} where ``content`` is the
    partial body trimmed to its last whole line and ``lines`` is how many
    lines it holds -- or None when the step is not a write or holds no usable
    partial content (CLI-09 / TUI-04 / GUI-01)."""
    if not isinstance(stepjson, dict):
        return None
    action = str(stepjson.get("action") or "").strip()
    verb = _WRITE_VERB_ALIASES.get(action)
    if verb is None:
        return None
    file = str(stepjson.get("file") or "").strip()
    content = stepjson.get("content")
    if not isinstance(content, str):
        return None
    text, lines = trim_to_complete_lines(content)
    if not lines:
        return None
    return {"action": verb, "file": file, "content": text, "lines": lines}


def write_continuation_prompt(prefix: dict) -> str:
    """The instruction that asks the model to continue a cut write via
    `append` from the next line, without repeating the head (CLI-09/TUI-04)."""
    nxt = int(prefix.get("lines", 0)) + 1
    return (
        f"[Your `{prefix['action']}` payload was cut off mid-content and "
        f"NOT applied. The harness kept the first {prefix['lines']} line(s) "
        f"of {prefix['file']}. Continue writing {prefix['file']} from line "
        f"{nxt}: emit ONLY the remaining lines via `append` -- do not repeat "
        f"any line already kept and do not re-send the file header. They "
        "will be joined to the preserved text and applied then.]")


def malformed_write_correction(agent, stepjson: dict, reason: str,
                               task: str = "") -> str:
    """Target-specific correction for a write whose representation is absent.

    Small models sometimes emit a `write`/`append` step without a usable
    `content` payload (missing, null, empty, or prose instead of the file
    body), or with a placeholder label where the path belongs. Give one
    concrete, copyable step for the intended target instead of a bare tool
    error, so the next turn can land the write."""
    step = stepjson if isinstance(stepjson, dict) else {}
    action = str(step.get("action") or "write").strip().lower()
    candidates: list[str] = []
    raw_file = (step.get("file") or step.get("path")
                or step.get("filename") or "")
    try:
        refusal_probe = str(raw_file or "")
        if refusal_probe and not malformed_write_path_refusal(
                refusal_probe, verb=action):
            candidates.append(refusal_probe.strip())
    except Exception:
        pass
    try:
        task_text = task or str(getattr(agent.cfg, "_task_text", "") or "")
        targets = agent._task_file_targets(task_text)
    except Exception:
        targets = set()
    for cand in sorted(t for t in targets if t):
        if cand not in candidates:
            candidates.append(cand)
    try:
        indexed = list(getattr(getattr(agent, "index", None), "files", None)
                       or ())[:3]
    except Exception:
        indexed = []
    for cand in indexed:
        if isinstance(cand, str) and cand not in candidates:
            candidates.append(cand)
    if not candidates:
        candidates = ["path/to/file.py"]
    target = candidates[0]
    example = {"action": "write", "file": target,
               "content": "<complete file text>"}
    found = (" Exact project target(s) from this task: "
             + ", ".join(candidates[:4]) + ".") if len(candidates) > 1 else ""
    if len(candidates) == 1:
        found = f" Target path: {target}."
    return (
        f"ERROR: malformed `{action}` step -- {reason}."
        f"{found} Emit ONE complete step with an exact project-relative "
        "`file` path and the full text in `content` (never a placeholder "
        f"label or prose description), e.g. {json.dumps(example)}.")


def _obs_code_fields(obs: str) -> dict:
    """The typed cause of one observation, for the `step` event (empty when
    the observation carries no known harness marker)."""
    code = autopsy_mod.classify_observation(obs)
    return {"obs_code": code} if code else {}


def _step_preview(obs: str, limit: int = 2000) -> str:
    """Bounded actual observation text persisted on a `step` event.

    R1-NEW-03: error cards used to carry only `obs_chars` (e.g. a silent
    `✗ error` / `(33 chars observed)`) so the GUI/TUI could not show WHY a
    tool failed. Persisting the real observation text makes the expandable
    lookup card honest without unbounded event growth.
    """
    text = str(obs or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n...[observation truncated for event]"


def _execute_approved_delegation(agent, messages, gathered) -> bool:
    """Execute an approved DelegationRunPlan worker roster once (R4-NEW-01).

    On 4B/9B tiers a model often never emits a `task` call even when the user
    approved a preflight roster. The approved roster is authoritative, so the
    harness dispatches each planned worker (role/profile/scope, dependency
    order preserved) through the normal `task` tool and feeds the findings
    into the gather conversation. Returns True when a roster ran.
    """
    cfg = getattr(agent, "cfg", None)
    if cfg is None or getattr(cfg, "_delegation_plan_executed", False):
        return False
    if getattr(cfg, "_subagent_role", None) or \
            getattr(agent, "_subagent_role", None):
        return False
    try:
        from ..tools.schema import (
            approved_delegation_step,
            approved_roster_auto_dispatch,
        )
        # WP-91104: the synthetic Turn-0 roster is a constrained local 4B/9B
        # guard only; hosted/frontier coordinators dispatch their own slices.
        if not approved_roster_auto_dispatch(cfg):
            return False
        step = approved_delegation_step(cfg)
    except Exception:
        step = None
    if not step:
        return False
    try:
        cfg._delegation_plan_executed = True
    except Exception:
        pass
    # R4-NEW-09: approved-plan roster labels ("Delegated general stage for
    # <profile>", "Independent review by <profile>") are placeholders, not
    # worker briefs. Replace them with the real user task prompt, target files
    # and scoped context before dispatch (explicit briefs stay untouched).
    try:
        from ..subagent import materialize_delegation_step
        targets = ()
        try:
            targets = tuple(agent._task_file_targets(
                getattr(agent, "_targets_text", "") or ""))
        except Exception:
            targets = ()
        step = materialize_delegation_step(cfg, step, targets=targets)
    except Exception:
        pass
    action = str(step.get("action") or "task")
    pending = action_log_mod.begin(
        agent.cfg, phase="gather", action="delegate",
        target="approved-roster", targets=["approved-roster"],
        meta={"auto": True, "approved_roster": True})
    old_parent = getattr(agent.cfg, "_action_parent_action_id", None)
    if pending.action_id:
        try:
            agent.cfg._action_parent_action_id = pending.action_id
        except Exception:
            old_parent = None
    try:
        obs = dispatch(agent.index, cfg, step, client=agent.client,
                       agent=agent)
    except Exception as exc:  # a delegation failure is an observation
        obs = (f"ERROR: approved delegation failed "
               f"({type(exc).__name__}: {str(exc)[:200]}).")
    finally:
        if pending.action_id:
            try:
                if old_parent is None:
                    delattr(agent.cfg, "_action_parent_action_id")
                else:
                    agent.cfg._action_parent_action_id = old_parent
            except Exception:
                pass
    pending.finish(ok=not str(obs or "").startswith("ERROR"))
    obs = safety.frame("task", obs, cfg)
    obs = agent._cap_observation("task", obs)
    gathered.append(f"--- task approved-roster\n{obs}")
    agent.steps_log.append("0. task approved-roster (delegation plan)")
    if messages:
        messages.append({"role": "assistant", "content": _compact(step)})
        messages.append({"role": "user",
                         "content": f"RESULT:\n{obs}\n\n[Approved delegation "
                                    "roster executed. Use these worker findings "
                                    "to finish the task.]"})
    agent._emit("step", n=0, action=action,
               detail="approved-delegation-roster",
               obs_chars=len(obs), preview=_step_preview(obs),
               auto=True, delegated=True,
               **_obs_code_fields(obs))
    return True

# Consecutive malformed steps (rejected before dispatch, so they never reach
# the dispatched-error streak) before gather gives up and answers with what
# it has (BUG-209).
_MAX_MALFORMED_STEPS = 3

# Chars-per-token heuristic for the `read`/`context` token budget
# (cfg.max_read_tokens) when the server has no calibrated tokenizer;
# a calibrated `client.chars_per_token` measures instead.
_READ_CHARS_PER_TOKEN = 3.5


_MAX_REHYDRATION_ROUNDS = 2

_MAX_NEEDS_PER_ROUND = 4
# Hard char ceiling on one appended rehydration body.
_MAX_REHYDRATED_CHARS = 8000
# The standing offer the answer, repair and verifier instructions make: ask
# for exact lines instead of guessing them. Lives at the TAIL of a turn the
# harness builds fresh, so it never rewrites cached history bytes.
_NEED_HINT = (
    "\n\nIf a specific line range you need is missing from the source above, "
    "do NOT guess its contents: put `NEED path/to/file.py:START-END` on its "
    "own line (the exact range only, at most two such lines). The harness "
    "will fetch those exact lines and ask you again. If you have everything "
    "you need, answer now and write no NEED line.")

FEWSHOT_HEADER = "EXAMPLE STEPS (this project):"
# A copied `read` example stays in the transcript for every later call, so the
# user0 examples read only a few lines. (The no-grammar fallback keeps 40.)
FEWSHOT_USER0_READ_LINES = 12


def fewshot_enabled(cfg) -> bool:
    """True when `fewshot_steps` asks for worked steps in the first user turn.
    Only an explicit True (the user's, or a model card's) turns it on."""
    return getattr(cfg, "fewshot_steps", None) is True


def fewshot_actions(file: str, symbol: str, start: int, end: int) -> list[dict]:
    """The three worked steps for a definition `symbol` in `file`."""
    return [
        {"action": "grep", "pattern": symbol,
         "reasoning": "find where it is used"},
        {"action": "read", "file": file, "start": start, "end": end,
         "reasoning": "read the definition"},
        {"action": "done", "reasoning": "have what I need"},
    ]


def fewshot_block(shots: list[dict], schema: dict) -> str:
    """The worked-examples text for the first user turn: three lines, one
    step each, in the step schema's field order, unused fields left out (the
    transcript echoes steps the same way). "" when there are no shots."""
    from ..llm import schema_example_with
    lines = []
    for shot in shots[:3]:
        full = json.loads(schema_example_with(schema, **shot))
        lines.append(json.dumps({k: v for k, v in full.items()
                                 if v not in ("", 0, None)}))
    if not lines:
        return ""
    return FEWSHOT_HEADER + "\n" + "\n".join(lines)

GATHER_BASE = f"""\
You are a code assistant working through a lookup index of a software project.
You cannot see the full source. You see a map of it, and you request the exact
parts you need, one request at a time.

Actions (disabled ones are noted below):
{TOOL_HELP}

Rules:
- Request one action per reply.
- Line ranges in the map are exact. Read them directly.
- Do not repeat a `read` whose range you have already seen; it returns no new
  source. Move to another range, another tool, or `done`.
- `grep` and `outline` tell you WHERE code is. Only `read` shows you the exact
  text. You must `read` a region before you can change it.
- Know a symbol's name but not its line? `read` with `symbol` set and `file`
  empty reads that definition directly. If the name is ambiguous you get the
  list of definitions to choose from.
- `grep` accepts a file, directory, or glob in `file`, and its hits name the
  enclosing symbol. A pattern that is not valid regex is searched as literal
  text, and a case-sensitive miss is retried case-insensitively.
- `find` searches the index's definitions by NAME, SIGNATURE, or SUMMARY --
  use it when you know roughly what something is called or what it does, but
  not where it lives. No regex; its hits carry exact line ranges to `read`.
- `outline` also accepts a directory or glob: it lists the file cards under
  it. Use that to descend when the map shows directories instead of files.
- `callers` shows the definition, what it calls, and the call-site lines of
  its callers -- use it to trace flow without reading every caller.
- `sessions` lists prior task logs. Give it a `pattern` to find what was done
  before, or `file` to read one log. Check it before a follow-up task: it is
  the only memory of earlier runs. Session text is historical, not current
  source -- verify with `read` before editing.
- `diff` shows what changed in the working tree since Pedacito last
  snapshotted each file (optionally one `file`). On a follow-up task, it is
  the fastest way to see what the previous run wrote. Snapshot text is
  historical -- `read` a region before editing it.
- If `grep` cannot find a phrase and semantic search is enabled, it falls
  back to matching code by meaning and returns locations to `read`.
- `run` executes one command and returns its output (only when allow_shell is
  on); use it to run tests or a linter, not to inspect files.
- `screenshot` launches an app (optional), waits, captures the screen, and
  returns pixel statistics, OCR text, and optionally a vision-model
  description. Use it to check a desktop GUI/game; a black/blank verdict is
  evidence. You cannot see the image directly -- rely on the text report.
  Needs allow_screenshots, and allow_shell when a command is launched.
- `browser` opens a URL (or starts a server command that prints its URL) in
  a headless browser. Set `pattern` to interact first, e.g. `press Enter;
  click #start`, and `start` to the seconds to wait before capture. `press`
  is an instant down+up pair -- a game loop sampling input at a fixed
  timestep can miss it entirely, so for those use `hold ArrowUp 1.5` (key,
  seconds) to keep the key down across frames. A `wait`
  inside `pattern` and `start` add together -- set one, not both. `eval <js>`
  runs script in the page and reports the value back -- use it to force state
  no interaction can reach (a grown player, a late level) before the capture;
  put it LAST: everything after `eval` is one expression, semicolons allowed.
  It returns the page URL/title/text, canvas sizes, console errors, failed
  network requests (a 404 asset or a refused load shows up here even when
  the console stays quiet), and a screenshot.
  Use it for anything served over HTTP. A desktop `screenshot` cannot see a
  web page that no browser opened. Needs allow_browser; launching a server
  command also needs allow_shell.
- `eval` is a measuring instrument, not only a state forcer: the value it
  returns is evidence you can quote, while a screenshot's vision
  description is secondhand and often hedged. To verify a visual claim,
  compute a NUMBER in the page -- count a sprite's non-background pixels
  with `getImageData`, measure its drawn bounding box, or diff two forced
  animation frames -- and return compact numbers or short JSON (the
  logged value clips at 240 chars). "Frog pixels 84 -> 756 when scale
  went 1 -> 3" is a defensible verdict; "looks larger" is not. The step
  reply has its own token budget and every field a schema length cap: keep
  eval JS minified (short names, no comments or newlines), and if the
  harness reports your payload arrived cut off, send a shorter one or split
  the measurement across two calls.
- The page keeps running between your `eval` and the screenshot: a game
  loop animates frames, moves sprites, and resumes spawning in that gap,
  so the capture can show a later state than the one you forced. Build
  forced states to survive it -- zero velocities, pin animation timers,
  hold elapsed time under any spawn/phase threshold, or set the page's
  paused flag if it has one -- and re-assert the state right before each
  capture. When an eval'd number disagrees with the screenshot, the gap
  explains it: re-force and re-measure rather than trusting either alone.
- Canvas pixels are not game coordinates. Pixel-art sprites are drawn
  zoomed -- each grid cell a block of device pixels, a 4x or 6x zoom is
  common -- and may sit under a live `ctx.scale()`/`ctx.translate()`
  transform (a growth multiplier, a camera). Before sampling pixels or
  bounding boxes with `eval`, derive the mapping from the render source
  or from canvas.width versus the logical world size, and scan a
  generous region around a sprite's position instead of one exact point.
- Do not claim dynamic behavior (spawn rates, animation, timing) from one
  screenshot or from reading code. If the app needs interaction and the
  available tools cannot drive it, say so plainly instead of guessing.
- When the task asks you to LOCATE the code behind a behavior, the first
  matching file is a hypothesis, not an answer: before `done`, confirm the
  program's entry point actually loads it -- the import, the `<script>` tag,
  or the instantiation site. A matching file that nothing loads is dead
  code, and "fixing" it changes nothing.
- Before blaming or editing a CSS/layout rule, confirm the selector actually
  matches the live element: read the markup for its id/classes, and use
  `browser` + `eval` for computed styles or dimensions when available. A rule
  whose selector matches nothing has no effect, however plausible it looks --
  check for a script (canvas.width/height, inline styles) that sets the value
  instead.
- For a web UI, confirm WHICH document is actually served before editing a
  template or stylesheet: read the route that answers `/`, and check the
  browser report's TITLE and PAGE TEXT. A template is not live unless the
  route renders it; a missing static file can silently select an inline
  fallback, and that fallback may never link the stylesheet you are editing.
- `move` and `delete` are available only when allow_write is on. Prefer the
  search/replace answer format for edits; use these for whole-file moves or
  removals the task explicitly asks for.
- Do not guess at code you have not read. If you need it, read it.
- Choose `done` as soon as you have enough to do the task. Do not browse.
- Fill every field. Use "" for unused strings and 0 for unused numbers.
- Keep `reasoning` under 15 words. It is a note to yourself, not a plan."""

# Map tier hints: every unit listed.
FLAT_HINT = """
The map below lists every function and class in the project with its line range.
Go straight to `read` for the ones you need."""

# One card per file.
CARDS_HINT = """
The map below is one card per FILE, not per function. Each card names the file's
top-level definitions with their line ranges, but not their bodies or their
methods.

How to navigate it:
- If a card already shows the symbol and line range you want, `read` it directly.
- If you need to see inside a file (its methods, or definitions the card did not
  list), `outline` that file first. Outline is cheap; guessing is not.
- `grep` when you do not know which file something lives in. Set `file` to
  restrict the search to one file.
- Never invent a line range. If a range is not in the map or an outline you have
  already run, you do not know it yet."""

# The largest projects: likely-relevant file cards over a directory skeleton.
RANKED_HINT = """
The map below is too big to list every file, so it has two parts. First,
LIKELY RELEVANT FILES: the files most related to your task (named in it,
matching its words, or close to those in the import graph), with their
definitions and line ranges -- `read` straight from them. Second, a
DIRECTORY SKELETON of the whole project.

How to navigate it:
- Start with the likely-relevant files; the "why listed" line says why each is
  there. That ranking is a hint: it can be wrong.
- If what you need is not listed, `find` by name or concept, `grep` for text,
  or `outline` a directory from the skeleton to descend.
- Never invent a line range: use one from a card or an outline you have run."""

# One card per directory.
DIRS_HINT = """
The map below is one card per DIRECTORY, not per file: this project is too big
to list its files up front. Each card names some of the directory's files.

How to navigate it:
- `outline` a directory to see its files' cards, with line ranges.
- `outline` a file for its units; `read` for exact text.
- A file already named in a card can be `read` or `outline`d directly.
- `grep` when you do not know where something lives; its hits name the file,
  line, and enclosing symbol.
- Never invent a line range: use one from a card or an outline you have run."""

def gather_client(agent):
    """The client the gather loop runs its steps on (scout routing):
    `cfg.scout_profile`'s client when configured and reachable, else the
    active architect client. Resolution failures fall back softly."""
    if not str(getattr(agent.cfg, "scout_profile", "") or "").strip():
        return agent.client
    from .. import roles as roles_mod
    try:
        return roles_mod.scout_client(agent.cfg, agent.client)
    except Exception:
        return agent.client

def fewshot_shots(agent, read_lines: int = 40) -> list[dict]:
    """Three worked steps from THIS project (a real file, a real symbol):
    grep it, read its definition (at most `read_lines` lines), done. []
    when the project has no code."""
    try:
        for f in agent.index.code_files:
            tops = agent.index.top_level(f)
            if tops:
                unit = tops[0]
                return fewshot_actions(
                    unit.file, unit.qualname.split(".")[0], unit.start,
                    min(unit.scope_end or unit.end,
                        unit.start + read_lines))
    except Exception:
        pass
    return []

def prime_fewshot(agent, client=None) -> None:
    """Worked step examples from THIS project for the client to show when
    the server cannot enforce a JSON grammar: a small model copies a
    concrete example far better than a dummy `{"action": "read", "file":
    ""}`. With `fewshot_steps` on, gather puts the same examples in the
    first user turn instead, so the client falls back to its one dummy
    example rather than repeating them."""
    client = agent.client if client is None else client
    if not hasattr(client, "fewshot"):
        return
    client.fewshot = [] if fewshot_enabled(agent.cfg) \
        else fewshot_shots(agent, )

def lead_notes(agent) -> str:
    """Per-task orientation placed above the map: repo brief and git state."""
    bits: list[str] = []
    if getattr(agent.cfg, "repo_brief", True):
        try:
            from .brief import build_brief
            budget = int(getattr(agent.cfg, "flat_map_token_budget", 4000))
            brief = build_brief(
                agent.index, agent.cfg,
                max_tokens=min(int(getattr(agent.cfg, "max_brief_tokens", 500)),
                               max(80, budget // 5)))
            if brief:
                bits.append(brief)
        except Exception:
            pass
    try:
        from .. import design as design_mod
        design_brief = design_mod.brief(agent.index.root)
        if design_brief:
            bits.append(design_brief)
    except Exception:
        pass
    try:
        git = gitinfo.preamble(agent.index.root, agent.cfg)
    except Exception:
        git = ""
    if git:
        bits.append(git)
    return "\n".join(bits)

def cap_observation(agent, action: str, obs: str) -> str:
    """Per-action ceiling for everything but source reads: one broad grep,
    a chatty command or a big MCP reply must not eat the gather budget or
    the tail of the window.

    - `run`, `diagnose`, `serve`, `git_diff`: preserve 25% head +
      `... [omitted N chars] ...` + 75% tail so tracebacks and exit
      summaries at the bottom survive.
    - `grep`: group-cap at max 5 hits per file first, then fall back to
      the global cap if still over budget.
    - Everything else: cut on a line boundary with a narrowing hint."""
    if isinstance(obs, str) and obs:
        try:
            obs = security.filter_ingress_sensitive_tokens(obs)
        except Exception:
            pass
    if action in ("read", "context", "done", "todo") \
            or obs.startswith("ERROR"):
        return obs
    tokens = int(getattr(agent.cfg, "max_observation_tokens", 0) or 0)
    if tokens <= 0:
        # auto: a quarter of the usable window, between 300 and 2,200 tokens
        tokens = max(300, min(2200, agent._room() // 4))
    cap = int(tokens * 3.6)
    if len(obs) <= cap:
        return obs
    if action in _TAIL_PRIORITY_ACTIONS:
        head_cap = max(1, cap // 4)
        tail_cap = max(1, cap - head_cap)
        head = obs[:head_cap]
        h_nl = head.rfind("\n")
        if h_nl > head_cap // 2:
            head = head[:h_nl]
        tail = obs[-tail_cap:]
        t_nl = tail.find("\n")
        if 0 <= t_nl < tail_cap // 2:
            tail = tail[t_nl + 1:]
        omitted = max(1, len(obs) - len(head) - len(tail))
        return f"{head}\n... [omitted {omitted} chars] ...\n{tail}"
    if action == "grep":
        obs = _group_cap_grep(obs, max_per_file=5)
        if len(obs) <= cap:
            return obs
    cut = obs[:cap]
    nl = cut.rfind("\n")
    if nl > cap // 2:
        cut = cut[:nl]
    left = obs.count("\n") - cut.count("\n")
    return (cut + f"\n[output capped at ~{tokens} tokens; {max(left, 1)} "
            "more line(s) not shown -- narrow the query (a file, a "
            "tighter pattern) to see them]")

def read_budget_chars(agent) -> float:
    """Char room for cfg.max_read_tokens on one read/context observation:
    the server's calibrated tokenizer when one answered, ~3.5
    chars/token otherwise. 0.0 = budget off."""
    cap = int(getattr(agent.cfg, "max_read_tokens", 0) or 0)
    if cap <= 0:
        return 0.0
    cpt = float(getattr(agent.client, "chars_per_token", 0.0) or 0.0)
    if cpt <= 0:
        cpt = _READ_CHARS_PER_TOKEN
    return cap * cpt

def clip_read_to_token_budget(agent, obs: str) -> str:
    """Enforce the read token budget on a `read`/`context` observation
    BEFORE it is displayed and before the span ledger records it.

    Truncates strictly at whole-line boundaries, rewrites the header to
    the range actually delivered, and appends a next_start hint -- so the
    ledger credits (start, actual_end): lines clipped away are never
    falsely recorded as read, and an edit quoting them stays flagged as
    quoting unread source."""
    budget = read_budget_chars(agent)
    if not budget or len(obs) <= budget:
        return obs
    m = _READ_HEAD_RX.match(obs)
    head, body = _split_read_obs(obs)
    start = int(m.group(2)) if m else 0
    body_lines = body.split("\n")
    kept: list[str] = []
    used = len(head) + 1
    shown_end = start - 1        # last numbered line that survived
    for ln in body_lines:
        # Truncate strictly at whole-line boundaries: stop on the first
        # line that no longer fits -- but never leave a numbered read
        # with zero source lines (keep going until the first numbered
        # line is kept).
        if (used + len(ln) + 1 > budget and kept
                and (not m or shown_end >= start)):
            break
        used += len(ln) + 1
        kept.append(ln)
        pm = _NUMBERED_LINE_RX.match(ln)
        if pm:
            shown_end = max(shown_end, int(pm.group(1)))
    if len(kept) == len(body_lines):
        return obs               # odd or short body: nothing was clipped
    if not m or shown_end < start:
        # Not a numbered read (e.g. `context` for a whole file): the
        # ledger never saw this shape, so a line-boundary cut suffices.
        return (head + "\n" + "\n".join(kept) +
                "\n[CLIPPED due to token budget; use a narrower range "
                "to see the rest.]")
    return (f"{m.group(1).strip()} lines {start}-{shown_end}:" +
            head[m.end():] + "\n" + "\n".join(kept) +
            f"\n[CLIPPED at line {shown_end} due to token budget. Use "
            f"next_start={shown_end + 1} to continue reading.]")

# ------------------------------------------- evidence & exact-span rehydration
def record_evidence(agent, obs: str, step: int) -> EvidenceSpan | None:
    """Hash and record the source lines a delivered read/context
    observation actually shows (post clip), into `self.evidence`.
    Observations with no numbered source -- outline cards, ERROR lines,
    duplicate-range notes -- record nothing."""
    span = agent.evidence.record_displayed(obs, step)
    if span is not None:
        agent._emit("evidence", file=span.file, start=span.start,
                   end=span.end, sha=span.content_sha[:12],
                   step=span.read_step)
    return span

def span_matches_requirement(span: EvidenceSpan, req) -> bool:
    """Whether one evidence span names or overlaps a requirement."""
    rel = _norm_key(span.file)
    text = f"{span.file}\n{span.exact_text}".lower()
    for term in getattr(req, "terms", ()) or ():
        term = str(term or "").strip().lower()
        if term and term in text:
            return True
    for a_rel, a, b in (list(getattr(req, "anchors", ()) or ())
                        + list(getattr(req, "read_spans", ()) or ())):
        if _norm_key(a_rel) != rel:
            continue
        if b and not (int(b) < int(span.start)
                      or int(a) > int(span.end)):
            return True
        if not b and int(span.start) <= int(a) <= int(span.end):
            return True
    return False

def span_utility(agent, span: EvidenceSpan, parent_reqs, child_reqs,
                  pinned: set[tuple]) -> float:
    """Deterministic utility rank for a subagent's read span."""
    score = 0.0
    for req in parent_reqs:
        if span_matches_requirement(span, req):
            score += 100.0
            score += 5.0 * min(len(getattr(req, "terms", ()) or ()), 8)
    for req in child_reqs:
        if span_matches_requirement(span, req):
            score += 10.0
    if (_norm_key(span.file), int(span.start), int(span.end)) in pinned:
        score += 25.0
    # A larger exact span carries more reusable source, but never let size
    # outrank a direct requirement match. Newer reads win ties.
    score += min(max(0, int(span.end) - int(span.start) + 1), 120) * 0.1
    score += max(0, int(getattr(span, "read_step", 0) or 0)) * 0.01
    return score

def select_subagent_evidence(agent, child, limit: int = 2
                             ) -> list[EvidenceSpan]:
    """The 1-2 highest-utility spans the child actually read and pinned.

    Requirement-matching spans win, then pinned child evidence, then span
    size and recency. Identical file/range/hash records are de-duplicated
    so the parent tail never repeats the same source twice.
    """
    store = getattr(child, "evidence", None)
    spans = list(getattr(store, "spans", ()) or ())
    if not spans:
        return []
    parent_reqs = list(getattr(getattr(agent, "requirements", None),
                              "items", ()) or ())
    child_tracker = getattr(child, "requirements", None)
    child_reqs = list(getattr(child_tracker, "items", ()) or ())
    pinned = {(_norm_key(rel), int(a), int(b))
              for rel, a, b in (getattr(child_tracker, "pinned_spans",
                                        lambda: [])() or [])}
    ranked: list[tuple[float, int, EvidenceSpan]] = []
    seen: set[tuple] = set()
    for order, span in enumerate(spans):
        if (span is None or not getattr(span, "exact_text", None)
                or not hasattr(span, "file")):
            continue
        key = (_norm_key(span.file), int(span.start), int(span.end),
               getattr(span, "content_sha", ""))
        if key in seen:
            continue
        seen.add(key)
        ranked.append((span_utility(agent, span, parent_reqs, child_reqs,
                                          pinned), order, span))
    ranked.sort(key=lambda row: (-row[0], -row[1]))
    return [span for _score, _order, span in ranked[:max(1, int(limit))]]

def absorb_subagent_evidence(agent, child, limit: int = 2
                             ) -> list[EvidenceSpan]:
    """Copy a child's best spans into this agent's evidence + read ledger.

    This is the read-only handoff that lets a parent edit lines the helper
    displayed without paying for a second `read`: the spans are hashed,
    credited to the same ledger `check_unread` consults, and used to move
    matching requirement clauses to LOCATED/READ.
    """
    selected = select_subagent_evidence(agent, child, limit=limit)
    copied: list[EvidenceSpan] = []
    if not isinstance(getattr(agent, "_read_spans", None), dict):
        agent._read_spans = {}
    # BUG-309: the evidence block is token-bounded -- a span it clips or
    # drops was never shown to the parent, so the ledger and the evidence
    # store must credit only the lines the render actually delivers.
    for span, delivered_end in clip_subagent_spans(agent, selected):
        kept_text = "\n".join(str(span.exact_text or "").split("\n")
                              [:delivered_end - int(span.start) + 1])
        copy = agent.evidence.record(span.file, span.start, delivered_end,
                                    kept_text, span.read_step)
        copied.append(copy)
        key = _norm_key(copy.file)
        ledger = agent._read_spans.setdefault(key, [])
        if (copy.start, copy.end) not in ledger:
            ledger.append((copy.start, copy.end))
        if hasattr(agent, "bind_read_span_meta"):
            agent.bind_read_span_meta(copy.file)
        tracker = getattr(agent, "requirements", None)
        if tracker is not None and getattr(tracker, "task", ""):
            try:
                tracker.observe_search(
                    "read", {"file": copy.file},
                    f"{copy.file}\n{copy.exact_text}", agent.index)
                tracker.observe_read(
                    copy.file, copy.start, copy.end,
                    f"{copy.file}\n{copy.exact_text}", agent.index)
            except Exception:
                pass
        agent._emit("subagent_evidence", file=copy.file,
                   start=copy.start, end=copy.end,
                   sha=copy.content_sha[:12])
    return copied

def clip_subagent_spans(agent, spans: list[EvidenceSpan]
                         ) -> list[tuple[EvidenceSpan, int]]:
    """(span, delivered_end) pairs the token-bounded evidence block will
    actually show: a clipped span credits only its kept lines, and a span
    that does not fit at all is dropped. Shared by the render and the
    ledger credit so the two can never disagree (BUG-309)."""
    budget = read_budget_chars(agent)
    used = 0
    out: list[tuple[EvidenceSpan, int]] = []
    for span in spans:
        lines = str(span.exact_text or "").split("\n")
        if not lines or not lines[0]:
            continue
        width = max(1, len(str(int(span.start) + len(lines) - 1)))
        header = (f"{span.file} lines {int(span.start)}-"
                  f"{int(span.start) + len(lines) - 1}:")
        kept = 0
        body_used = 0
        for offset, line in enumerate(lines):
            rendered = f"{int(span.start) + offset:>{width}} | {line}"
            extra = len(rendered) + 1
            if budget and kept and used + len(header) + 1 + body_used \
                    + extra > budget:
                break
            kept += 1
            body_used += extra
        if not kept:
            break
        if budget and used + len(header) + 1 + body_used > budget \
                and out:
            break
        out.append((span, int(span.start) + kept - 1))
        used += len(header) + 1 + body_used
        if budget and used >= budget:
            break
    return out

def render_subagent_evidence(agent,
                              spans: list[EvidenceSpan]) -> str:
    """Numbered, token-bounded evidence block appended under the digest."""
    if not spans:
        return ""
    chunks: list[str] = []
    for span, end in clip_subagent_spans(agent, spans):
        lines = str(span.exact_text or "").split("\n")
        width = max(1, len(str(int(span.start) + len(lines) - 1)))
        kept = [f"{int(span.start) + offset:>{width}} | {line}"
                for offset, line in enumerate(
                    lines[:end - int(span.start) + 1])]
        header = f"{span.file} lines {int(span.start)}-{end}:"
        chunks.append(header + "\n" + "\n".join(kept))
    if not chunks:
        return ""
    return ("\n\nEXACT EVIDENCE ALREADY READ BY THE HELPER (numbered like "
            "a `read`, hashed into this run's evidence store, and credited "
            "to the read ledger -- use these lines directly; do not pay "
            "for a second `read` of the same span):\n\n"
            + "\n\n".join(chunks))

def append_subagent_evidence(agent, digest: str,
                             spans: list[EvidenceSpan]) -> str:
    """Append the promoted spans beneath a child digest for RESULT:."""
    block = render_subagent_evidence(agent, spans)
    return ((digest or "").rstrip() + block) if block else (digest or "")

def rehydration_rounds_left(agent) -> int:
    """Rounds the explicit NEED rehydration may still run (Guiding
    Constraint #3): cfg.max_rehydration_rounds, default 2; 0 disables."""
    return max(0, int(getattr(agent.cfg, "max_rehydration_rounds",
                              _MAX_REHYDRATION_ROUNDS) or 0))

def fetch_exact_span(agent, name: str, start: int, end: int) -> str:
    """Rehydration's single fetch point: lines `start`-`end` read FRESH
    from disk, rendered exactly like a `read` observation, clipped to the
    same `cfg.max_read_tokens` budget, hashed into the evidence store and
    credited to the read ledger. Returns the rendered text (with a
    hash-compare note when the file moved since a span covered by the
    same range was recorded), or "" when the file/range is not on disk."""
    rel = agent.index.resolve_file(name) or fileio.normalise_rel(name)
    path = agent.index.root / rel
    if not rel or not path.is_file():
        return ""
    try:
        lines = fileio.read_lines(path)
    except OSError:
        return ""
    if lines and lines[-1] == "" and len(lines) > 1:
        lines = lines[:-1]             # same convention as tool_read
    s = max(1, int(start))
    e = min(max(int(end), s), len(lines))
    if not lines or s > len(lines):
        return ""
    width = max(1, len(str(e)))
    body = "\n".join(f"{i:>{width}} | {lines[i - 1]}"
                     for i in range(s, e + 1))
    obs = clip_read_to_token_budget(agent, f"{rel} lines {s}-{e}:\n{body}")
    # The span that LAST showed these lines: an exact-range record
    # compares whole, a wider covering record contributes just the
    # s-e slice of its stored text (else every repair re-fetch would
    # "change" against a superset hash that never matched to begin with).
    covers = agent.evidence.covering(rel, s, e)
    prior = covers[-1] if covers and covers[-1].exact_text else None
    prior_sha = ""
    if prior is not None:
        if (prior.start, prior.end) == (s, e):
            prior_sha = prior.content_sha
        else:
            seg = "\n".join(prior.exact_text.split("\n")
                            [s - prior.start:e - prior.start + 1])
            prior_sha = sha256_text(seg)
    span = record_evidence(agent, obs, _READ_STEP_REFETCH)
    if span is None:
        span = agent.evidence.record(rel, s, e, "", _READ_STEP_REFETCH)
    key = _norm_key(rel)
    if not isinstance(getattr(agent, "_read_spans", None), dict):
        agent._read_spans = {}
    agent._read_spans.setdefault(key, []).append((span.start, span.end))
    if hasattr(agent, "bind_read_span_meta"):
        agent.bind_read_span_meta(rel)
    if prior and prior_sha != span.content_sha:
        obs += (f"\n[content changed since it was last shown at step "
                f"{prior.read_step}: was {prior_sha[:12]}..., "
                f"now {span.content_sha[:12]}...]")
    elif prior:
        obs += f"\n[unchanged since step {prior.read_step}]"
    return obs

def chat_needs(agent, chat, msgs: list[dict]) -> str:
    """Generate with the explicit `NEED path/to/file.py:120-168`
    directive honoured (explicit): one `chat(msgs)` pass, and
    while the reply's prose carries NEED lines and rehydration rounds
    remain, fetch ONLY those exact spans and APPEND them as a fresh
    assistant+user turn pair at the tail -- history is never rewritten,
    so the server's prefix cache still covers every earlier byte -- then
    re-ask. Bounded by cfg.max_rehydration_rounds (default 2, 0 = off).
    `chat` raises LLMError on failure; callers keep their own handling."""
    from .. import verify as verify_mod
    reply = chat(msgs)
    rounds = rehydration_rounds_left(agent)
    while rounds:
        wants = verify_mod.find_needs(reply or "")
        if not wants:
            break
        rounds -= 1
        fetched = []
        for name, a, b in wants[:_MAX_NEEDS_PER_ROUND]:
            obs = fetch_exact_span(agent, name, a, b)
            if obs:
                fetched.append(obs)
        agent.rehydration_rounds += 1
        agent._emit("rehydrate", mode="needs", asked=len(wants),
                   fetched=len(fetched), round=agent.rehydration_rounds)
        msgs.append({"role": "assistant", "content": reply})
        if fetched:
            msgs.append({"role": "user", "content":
                "EXACT SOURCE FETCHED FOR YOUR `NEED` LINES (re-read from "
                "disk just now, numbered like a `read`; copy SEARCH text "
                "from it byte for byte, ignoring the line-number "
                "prefixes). Continue the task now. Do not output a NEED "
                "line for a span shown here.\n\n"
                + "\n\n".join(fetched)})
        else:
            msgs.append({"role": "user", "content":
                "None of those `NEED` ranges could be fetched (the file "
                "or the lines are not on disk). Answer from the source "
                "you have already seen and say what you could not "
                "verify."})
        reply = chat(msgs)
    # Ask mode has no edit loop to satisfy a NEED line. If the model still
    # returned one after the rehydration rounds were spent, force ONE prose
    # reply and never hand an unresolved `NEED path:...` back as the answer.
    wants = verify_mod.find_needs(reply or "")
    if wants and not getattr(agent.cfg, "allow_write", False):
        msgs.append({"role": "assistant", "content": reply})
        msgs.append({"role": "user", "content":
            "Do NOT output another NEED line: no more source can be fetched. "
            "Answer the user's task now in prose using the source shown, and "
            "say plainly what you could not verify."})
        agent._emit("rehydrate", mode="needs_forced", asked=len(wants),
                    fetched=0, round=agent.rehydration_rounds)
        reply = chat(msgs)
        still = verify_mod.find_needs(reply or "")
        if still:
            # Last resort: an unresolved NEED is a protocol leak, not an
            # answer. Strip those lines and state the limitation honestly.
            keep = [ln for ln in str(reply or "").splitlines()
                    if not re.match(
                        r"^\s*(?:[-*]|\d+[.)])?\s*\^?NEED\s+\S+:\d+", ln,
                        re.IGNORECASE)]
            body = "\n".join(keep).strip()
            reply = ((body + "\n\n") if body else "") + (
                "(I could not fetch the exact source needed for "
                f"{len(still)} unresolved NEED request(s); the answer above "
                "is limited to what was already shown.)")
    return reply

def auto_rehydrate(agent, findings) -> str:
    """Implicit repair auto-rehydration: for unread-region
    and fuzzy-match findings that touch recorded evidence, re-fetch the
    flagged spans fresh from disk and return a block to append at the
    TAIL of the repair prompt. The read ledger is credited, so a
    corrected reply quoting the rehydrated text no longer reads as a
    guess. "" when no finding touches evidence."""
    from .. import verify as verify_mod
    targets = verify_mod.evidence_rehydrations(agent, findings)
    chunks = []
    for rel, a, b in targets:
        obs = fetch_exact_span(agent, rel, a, b)
        if obs:
            chunks.append(obs)
    if not chunks:
        return ""
    agent.rehydration_rounds += 1
    agent._emit("rehydrate", mode="auto", spans=len(chunks),
               round=agent.rehydration_rounds)
    return ("\n\nFRESH SOURCE FOR THE FLAGGED REGIONS (re-read from disk "
            "after the check flagged them; numbered like a `read` -- "
            "copy SEARCH text from here, byte for byte, ignoring the "
            "line-number prefixes):\n\n"
            + "\n\n".join(chunks))[:_MAX_REHYDRATED_CHARS]

def ask_user(agent, text: str, asked: int) -> str:
    """The `question` action: relay one question to the user (bounded per
    task); an empty answer tells the model to choose the safest reading."""
    ask = getattr(agent.cfg, "_ask_user", None)
    if ask is None or not text.strip():
        return ("ERROR: no user is available to answer. State the "
                "ambiguity and choose the safest interpretation.")
    if asked >= steering_mod.MAX_QUESTIONS:
        return ("ERROR: you already asked the maximum number of "
                "questions. Decide, and state your assumption.")
    answer = (ask(text.strip()[:600]) or "").strip()
    agent._emit("question", asked=asked + 1, answered=bool(answer))
    if not answer:
        return ("USER ANSWER: (none) -- choose the safest interpretation "
                "and say what you assumed.")
    return f"USER ANSWER: {answer[:500]}"

def path_scoped_targets(agent, task: str) -> list[str]:
    """Project-relative paths the task names, using the index's real case.

    Raw task tokens are kept too: a directory that is not indexed (or a
    file that does not exist yet) still has ancestors whose nested
    instructions apply."""
    wanted = task_file_targets(agent, task)
    if not wanted:
        return []
    matched = set(wanted)
    for rel in agent.index.files:
        key = _norm_key(rel)
        if any(file_token_match(key, w) for w in wanted):
            matched.add(rel)
    return sorted(matched)

def path_scoped_notes(agent, task: str) -> str:
    """Nested AGENTS.md/CLAUDE.md/GEMINI.md instructions for a task's
    target files, or '' when only the root instruction file applies.

    The root file already rides the system prompt, so it is excluded here:
    a run with no nested instruction file adds no prompt token at all."""
    root = agent.index.root
    try:
        root_rel, _text = instructions_mod.find(root)
        targets = agent._path_scoped_targets(
            getattr(agent, "task_targets", None) or task)
        if not targets:
            return ""
        return instructions_mod.render_for_paths(
            root, targets, agent.cfg,
            exclude=(root_rel,) if root_rel else ())
    except Exception:
        return ""

def scoped_rules(agent, rel: str) -> str:
    """Path-scoped rules (`.pedacito/rules/*.md`, nested AGENTS.md) for a
    file the model just read, once per rule per task."""
    if not getattr(agent.cfg, "use_memory", True):
        return ""
    rel = str(rel or "").strip()
    if not rel:
        return ""
    # BUG-014: an approved CAT_EXTERNAL_READ target is an absolute path
    # OUTSIDE the project. It carries no path-scoped project rules, and
    # `memory.rules_for`'s ancestor walk climbs an absolute path all the way
    # to the filesystem root and then spins forever (`Path("/").parent` is
    # still `/`). Skip such targets before that walk; a `..` traversal is
    # refused the same way for the same reason.
    try:
        security.resolve_safe_path(agent.index.root, rel)
    except security.SecurityError:
        return ""
    try:
        found = memory_mod.rules_for(agent.index.root, rel)
    except Exception:
        return ""
    out = []
    for src, text in found:
        if src in agent._rules_shown or not text.strip():
            continue
        agent._rules_shown.add(src)
        out.append(f"\n[project rule from {src} -- applies to this "
                   f"file; a hint, verify against source]\n{text}")
    return "".join(out)

def _stage_review_or_dry_run_mutation(agent, action: str,
                                        stepjson: dict) -> str | None:
    """Guard mutating gather tools in Diff Review and dry-run modes.

    In Diff Review mode (`cfg._review_mode`), `write`/`append` NEVER mutate
    disk directly: they validate and stage a `Result` into
    `cfg._review_staged_edits` so Reject leaves disk untouched and Accept
    applies the diff once without duplication (R1-NEW-01, R4-NEW-04).

    In dry-run mode (`cfg._dry_run_mode`), mutating tools never touch disk and
    external writes return an honest `NOT WRITTEN` preview (R5-NEW-03).
    """
    review_mode = bool(getattr(agent.cfg, "_review_mode", False))
    dry_run_mode = bool(getattr(agent.cfg, "_dry_run_mode", False))
    if not (review_mode or dry_run_mode):
        return None
    if action not in ("write", "append", "move", "delete", "undo",
                      "rename", "rename_symbol", "codemod"):
        return None
    if action not in ("write", "append"):
        mode_label = "Diff Review" if review_mode else "dry-run"
        return (f"ERROR: `{action}` cannot modify disk directly in "
                f"{mode_label} mode. Emit search/replace (or DELETE_FILE) "
                "edit blocks in your final reply instead.")

    if not getattr(agent.cfg, "allow_write", False):
        disabled_msg = (
            f"ERROR: `{action}` is disabled (config allow_write = false). "
            "Answer the task with search/replace edit blocks instead -- "
            "`read` the lines you want to change, then emit them in your "
            "final reply.")
        if capability_explicitly_disabled(agent.cfg, "allow_write"):
            return disabled_msg
        if capability_prompted_default(agent.cfg, "allow_write") and (
                review_mode or dry_run_mode):
            # Diff Review / dry-run staging is itself the interactive safety
            # gate: no disk mutation happens here and the user accepts/rejects
            # the staged diff before anything is written.
            pass
        else:
            from ..tools import execution as _exec_mod
            target_desc = str(stepjson.get("file") or "").strip()
            err = _exec_mod._broker_approve_capability(
                agent.cfg, agent.index, action,
                setting_key="allow_write",
                disabled_msg=disabled_msg,
                detail=target_desc or action,
            )
            if err:
                return err

    raw_file = str(stepjson.get("file") or "").strip()
    if not raw_file:
        return f"ERROR: {action} needs a `file` path."
    raw_content = stepjson.get("content", "")
    if not isinstance(raw_content, str):
        return (f"ERROR: {action} needs `content` to be a string of file "
                f"text, not {type(raw_content).__name__}.")

    from ..tools import write as _write_mod
    from ..tools._common import _root_rel
    from ..edits._common import Result, _unified_diff
    from ..edits.guards import (
        forbidden_target_refusal,
        merge_conflict_refusal,
        negative_file_scope,
    )
    from ..edits.validate_targets import fragment_refusal

    root = Path(agent.index.root).resolve()
    staged_map = getattr(agent.cfg, "_review_staged_edits", None)
    if review_mode and not isinstance(staged_map, dict):
        staged_map = {}
        agent.cfg._review_staged_edits = staged_map

    is_ext = False
    if tools_mod._is_external_write_candidate(raw_file):
        try:
            security.resolve_safe_path(root, raw_file)
        except security.SecurityError:
            is_ext = True

    if is_ext:
        key = fileio.path_key(raw_file, root=root)
        prev = staged_map.get(key) if isinstance(staged_map, dict) else None
        if review_mode and prev is not None and action == "append":
            new_part = raw_content.replace("\r\n", "\n").replace("\r", "\n")
            base = prev.after
            if base and not base.endswith("\n"):
                base += "\n"
            combined = base + new_part
            info = _write_mod._external_write_run(
                agent.index, agent.cfg, raw_file, combined,
                append=False, verb="write", dry_run=True)
            if not info.get("ok"):
                return str(info.get("message")
                           or f"ERROR: external {action} failed")
            before_text = prev.before
            after_text = str(info.get("after") or combined)
            sha = prev.sha
            diff = security.scrub(
                _unified_diff(before_text, after_text,
                              f"a/{raw_file}", f"b/{raw_file}"))
        else:
            info = _write_mod._external_write_run(
                agent.index, agent.cfg, raw_file, raw_content,
                append=(action == "append"), verb=action, dry_run=True)
            if not info.get("ok"):
                return str(info.get("message")
                           or f"ERROR: external {action} failed")
            before_text = str(info.get("before") or "")
            after_text = str(info.get("after") or "")
            sha = str(info.get("sha") or "")
            diff = str(info.get("diff") or "")
        if not review_mode:
            return ("NOT WRITTEN (dry-run preview only — external file on "
                    "disk was NOT modified). The proposed content passed the "
                    "external-write checks; re-run with --apply to actually "
                    "write it.")
        staged_map[key] = Result(
            True, raw_file,
            str(info.get("message") or f"staged via {action} (dry run)"),
            diff, before_text, after_text, sha,
            whole_file=bool(before_text),
        )
        return (f"STAGED for Diff Review (external file {raw_file} NOT "
                "modified on disk yet). Do NOT repeat this edit in your final "
                "reply; choose `done` and the staged change will be presented "
                "for Diff Review approval.")

    rel = _root_rel(agent.index, raw_file)
    if rel is None:
        return f"ERROR: refusing to write outside the project root: {raw_file}"
    content = _write_mod._strip_leading_self_path(rel, raw_content)
    if not content.strip():
        if action == "append":
            return ("ERROR: append needs non-empty `content` (the next lines "
                    "to add to the end of the file).")
        return ("ERROR: write needs non-empty `content` (the complete new "
                "file text). To change part of a file, use search/replace "
                "edit blocks in your answer instead.")
    suffix = Path(rel).suffix.lower()
    if suffix in _write_mod.BINARY_ASSET_EXTS:
        return (f"ERROR: binary asset protected: cannot overwrite {rel} with "
                f"text. It is a binary {suffix} asset, which text "
                "`write`/`append`/`create` cannot produce.")
    path = (root / rel).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return f"ERROR: refusing to write outside the project root: {raw_file}"
    if path.is_dir():
        return f"ERROR: {rel} is a directory, not a file."
    policy_err = _write_mod._policy_denied(
        agent.cfg, "write", rel, root=root)
    if policy_err:
        return policy_err
    allowed, sensitive_error = security.check_sensitive_write(
        root, rel, action=action, policy=getattr(agent.cfg, "policy", None))
    if not allowed:
        _write_mod._note_refusal(agent.cfg, rel)
        return f"ERROR: {sensitive_error}"
    err = (_write_mod._protected_error(agent.cfg, rel, action)
           or _write_mod._task_allowlist_error(
               agent.index, agent.cfg, rel, action)
           or security.unexpected_creation_refusal(
               agent.cfg, root, rel, verb=action, exists=path.is_file()))
    if err:
        if "unexpected creation" in err.lower() or "target substitution" in err.lower():
            _write_mod._note_refusal(agent.cfg, rel)
        return err

    task_text = str(getattr(agent.cfg, "_task_text", "") or "")
    deny_paths, forbids_existing, exempt_paths = negative_file_scope(task_text)
    if deny_paths or forbids_existing:
        created_keys = set(getattr(agent.cfg, "_task_created_keys", None) or ())
        refusal = forbidden_target_refusal(
            root, rel, deny_paths, forbids_existing, created_keys, exempt_paths)
        if refusal:
            return f"ERROR: {refusal}"
    conflict = merge_conflict_refusal(root, rel)
    if conflict:
        return f"ERROR: {conflict}"

    existed = path.is_file()
    original = ""
    if existed:
        if fileio.is_git_lfs_pointer(path):
            return f"ERROR: {fileio.git_lfs_pointer_refusal(rel)}"
        try:
            original, _style = fileio.read(path, errors="strict")
        except UnicodeDecodeError:
            return (f"ERROR: {rel} is not valid UTF-8. Refusing to rewrite it "
                    "as UTF-8; edit it with another tool instead.")
        except OSError as e:
            return f"ERROR: could not read {rel} before writing: {e}"

    if not review_mode:
        return (f"NOT WRITTEN (dry-run preview only — {rel} on disk was NOT "
                "modified). Re-run with --apply or --review to write or stage "
                "changes.")

    key = fileio.path_key(rel, root=root)
    prev = staged_map.get(key)
    if prev is not None:
        baseline_before = prev.before
        baseline_sha = prev.sha
        cur_text = prev.after
        cur_existed = bool(prev.sha) or existed
    else:
        baseline_before = original if existed else ""
        baseline_sha = (hashlib.sha256(original.encode("utf-8")).hexdigest()
                        if existed else "")
        cur_text = original if existed else ""
        cur_existed = existed

    new_text = content.replace("\r\n", "\n").replace("\r", "\n")
    if not new_text.endswith("\n"):
        new_text += "\n"
    if action == "append" and cur_existed:
        base = cur_text
        if base and not base.endswith("\n"):
            base += "\n"
        final = base + new_text
    else:
        final = new_text

    max_chars = max(1, _as_step_int(getattr(agent.cfg, "max_write_chars", 200_000),
                                    200_000))
    if len(final) > max_chars:
        return (f"ERROR: the resulting file is {len(final):,} chars, over the "
                f"{max_chars:,} limit. Write a smaller file, or use edit "
                "blocks.")
    if existed and action != "append" and prev is None:
        refusal = fragment_refusal(rel, original, new_text, task=task_text)
        if refusal:
            return refusal
        if not _write_mod._parse_error(path, original):
            syntax_err = _write_mod._parse_error(path, final)
            if syntax_err:
                return (f"ERROR: refusing to overwrite {rel}: the new content "
                        f"has {syntax_err} while the file parses now. Fix the "
                        "syntax, or use targeted search/replace edit blocks; "
                        "the file was left untouched.")

    diff = _unified_diff(baseline_before, final, f"a/{rel}", f"b/{rel}")
    staged_map[key] = Result(
        True, rel, f"staged via {action} (dry run)",
        diff, baseline_before, final, baseline_sha,
        whole_file=existed,
    )
    n = len(final.splitlines())
    return (f"STAGED for Diff Review ({action} {rel}, {n} lines): disk was NOT "
            "modified yet. Do NOT repeat this edit as a search/replace block "
            "in your final reply; choose `done` and the staged change will be "
            "presented for Diff Review approval.")


def _gather_dep_links(agent, seed_files: list[str] | tuple[str, ...],
                      *, max_per_file: int = 6, max_total: int = 10) -> list[dict]:
    """Query ``agent.index.related_files`` for ``seed_files`` when
    ``cfg.retrieval_dep_links`` is enabled. Returns [] when flag is off."""
    if not bool(getattr(agent.cfg, "retrieval_dep_links", False)):
        return []
    related_fn = getattr(getattr(agent, "index", None), "related_files", None)
    if not callable(related_fn):
        return []
    seen_seeds = {_norm_key(s) for s in seed_files if s}
    merged: dict[str, dict] = {}
    for rel in seed_files:
        if not rel:
            continue
        try:
            items = related_fn(rel, max_results=max_per_file) or ()
        except Exception:
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            target = str(item.get("file") or "").strip()
            if not target or _norm_key(target) in seen_seeds:
                continue
            prev = merged.get(target)
            if prev is None or float(item.get("score") or 0.0) > float(prev.get("score") or 0.0):
                merged[target] = dict(item)
    ranked = sorted(
        merged.values(),
        key=lambda r: (-float(r.get("score") or 0.0), str(r.get("file") or "")),
    )
    return ranked[:max(0, int(max_total))]


def _seed_files_for_dep_links(agent, task: str) -> list[str]:
    """Resolve pinned and task-named files present in the index."""
    seeds: list[str] = []
    seen: set[str] = set()
    for p in getattr(agent, "pinned_items", ()) or ():
        path = str(getattr(p, "path", "") or "").strip()
        if path and _norm_key(path) not in seen:
            seen.add(_norm_key(path))
            seeds.append(path)
    wanted = agent._task_file_targets(task)
    if wanted:
        for rel in getattr(getattr(agent, "index", None), "files", ()) or ():
            r = _norm_key(rel)
            if r not in seen and any(file_token_match(r, w) for w in wanted):
                seen.add(r)
                seeds.append(rel)
    return seeds


def _format_dep_links_section(links: list[dict]) -> str:
    if not links:
        return ""
    lines = ["### Related Files (Dependency Links)"]
    for item in links:
        rel = str(item.get("file") or "")
        relation = str(item.get("relation") or "related")
        reasons = [str(r) for r in (item.get("reasons") or ()) if r]
        detail = f" — {', '.join(reasons[:2])}" if reasons else ""
        lines.append(f"- {rel} [{relation}]{detail}")
    return "\n".join(lines) + "\n\n"


def run_gather(agent, task: str, verbose: bool = True,
           on_step=None, base: str | None = None,
           backup_dir=None,
           prefix_messages: list[dict] | None = None,
           is_repair: bool = False,
           images: list[dict] | None = None) -> str:
    """Run the tool-calling loop until the model says `done`, the
    gathered-source budget is exhausted, or cfg.max_steps (0 = no limit)
    is reached.

    Returns the concatenated text of everything read, ready for `answer()`.
    Also sets `self.read_any` (whether any `read` succeeded) and
    `self.steps_log` (one line per step, used for the session log).

    `on_step`, when given, is called with the step number after every
    completed step (the GUI uses it for live progress).

    `base` replaces `GATHER_BASE` as the system prompt preamble (the map
    tier hints are still appended); `explain` uses it.

    `backup_dir` is where gather-phase write/append/move/delete snapshots
    go; when None the snapshot helper makes its own directory under
    `.pedacito/backups/`.

    `self.task_targets`, when set, replaces `task` as the text mined for
    the forced-read coverage check.

    `is_repair` marks a harness-generated repair prompt (diagnostic text
    plus "fix this"): it is NOT a user requirement, so no requirement
    clauses are mined from it and coverage stays silent (BUG-314).
    """
    # A fresh run: drop any backup directory left by a previous task.
    agent.cfg._backup_dir = backup_dir
    if not is_repair:
        agent._failed_hypotheses = []
    # B8: image paths this task wrote with `generate_image`. A repair reuses
    # the set (the image was produced by the same task); a fresh task resets.
    if (not is_repair
            or not isinstance(getattr(agent.cfg, "_task_generated_images",
                                      None), set)):
        agent.cfg._task_generated_images = set()
    agent._generated_images = agent.cfg._task_generated_images
    root = agent.index.root
    agent.cfg._root = str(root)
    agent.cfg._is_git = gitinfo.is_repo(root)
    # N0-C3: turn-boundary git_head + Index.stale() check before gather
    # when an Index / Agent is reused across turns.
    prev_rev = getattr(agent, "_workspace_revision", None)
    cur_rev = (agent.current_workspace_revision()
               if hasattr(agent, "current_workspace_revision") else None)
    if (prev_rev is not None and cur_rev is not None
            and prev_rev.git_head != cur_rev.git_head):
        if hasattr(agent, "invalidate_all"):
            agent.invalidate_all(reason="git_head_changed")
    stale_fn = getattr(agent.index, "stale", None)
    if callable(stale_fn):
        try:
            stale_changed, stale_missing = stale_fn()
            stale_added = list(getattr(agent.index, "added_files", None) or ())
            if stale_changed or stale_missing or stale_added:
                if hasattr(agent, "invalidate_files"):
                    agent.invalidate_files(*(list(stale_changed) + list(stale_missing)),
                                           reason="index_stale")
                from .. import index as _idx_mod
                if isinstance(agent.index, _idx_mod.Index):
                    for _rel in stale_missing:
                        agent.index.forget(_rel)
                    to_reindex = list(dict.fromkeys(list(stale_changed) + stale_added))
                    if to_reindex:
                        _fresh = _idx_mod.reindex_files(agent.index, to_reindex, agent.cfg)
                        agent.index.__dict__.update(_fresh.__dict__)
        except Exception:
            pass
    # Prompt provenance for this run (hash/length metadata only).
    agent._prompt_begin(root)
    # Dynamic tool pruning reads the task text for trigger words and the
    # repository's per-tool task counters. A task start bumps the counter;
    # dispatch records actual uses while this gather runs.
    agent.cfg._task_text = task
    try:
        memory_mod.begin_tool_task(root, agent.cfg)
    except Exception:
        pass
    # Scout/architect split: gather's per-tool lookup steps run on
    # cfg.scout_profile when it names another reachable profile; dispatch,
    # subagents, and the answer phase stay on the architect client.
    gclient = agent._gather_client()
    # Task-level budget guard (BUG-218): snapshot the wall clock and the
    # cumulative output tokens at task start; gather, answer and every
    # repair loop check the delta before spending another call.
    agent._task_t0 = _agent_attr("time", time).time()
    agent._task_clients = [agent.client] + (
        [gclient] if gclient is not agent.client else [])
    agent._task_tokens0 = sum(
        int((getattr(c, "stats", None) or {}).get("completion_tokens", 0)
            or 0)
        for c in agent._task_clients)
    agent._task_budget_hit = ""
    # Expose the task's wall-clock deadline to the clients so each request
    # timeout is clamped to the remaining budget (BUG: --max-minutes must
    # not let one slow request run far past it).
    cap_t = float(getattr(agent.cfg, "max_task_seconds", 0) or 0)
    agent.cfg._task_deadline = (_agent_attr("time", time).monotonic() + cap_t) if cap_t > 0 else 0.0
    if verbose and gclient is not agent.client:
        print(f"  [scout: gather runs on profile "
              f"'{getattr(agent.cfg, 'scout_profile', '')}']",
              file=sys.stderr)
    # B-05: refresh any framework EventLog / _SessionEventAdapter at the start
    # of a gather and re-attach the client, so a reused GUI `STATE.agent` never
    # logs Turn 2+ events under Turn 1's stale session_id — while preserving
    # custom collector/spy objects injected directly by tests.
    if agent.events is None or isinstance(
            agent.events, (events_mod.EventLog, events_mod._SessionEventAdapter)):
        agent.events = events_mod.get(root, agent.cfg)
    events_mod.attach(agent.client, agent.events)
    if gclient is not agent.client:
        events_mod.attach(gclient, agent.events)
    agent._set_site("gather", gclient)
    agent._prime_fewshot(gclient)
    repo_map, tier = agent._map(task)
    # Explicit context pins are resolved BEFORE automatic retrieval: the
    # task's `@file`/`@symbol` mentions plus any request-level `pinned`
    # list. Their source text is placed ahead of the map in user0 and is
    # never subject to automatic scoring/eviction.
    agent.pinned_items = []
    agent.pinned_context = ""
    agent.pin_issues = []
    agent.pin_unpinned = []
    agent.pin_disclosure = ""
    try:
        refs = [str(ref).strip() for ref in
                (getattr(agent.cfg, "_pinned_refs", ()) or ())
                if str(ref).strip()]
        unpinned_refs = [str(ref).strip() for ref in
                         (getattr(agent.cfg, "_unpinned_refs", ()) or ())
                         if str(ref).strip()]
        inserted_refs = [str(ref).strip() for ref in
                         (getattr(agent.cfg, "_inserted_pin_refs", ()) or ())
                         if str(ref).strip()]
        # `skill:NAME` refs are the manual `/skill NAME` (TUI) and
        # "Use in next task" (GUI) injection. They ride the same
        # pinned-context block as @file/@symbol, resolved here where the
        # Config is available so the shipped project/user/bundled
        # precedence applies.
        skill_refs = [ref for ref in refs
                      if ref.lower().startswith("skill:")]
        recipe_refs = [ref for ref in refs
                       if ref.lower().startswith(
                           ("recipe:", "evidence-recipe:", "evidence_recipe:"))]
        file_refs = [ref for ref in refs
                     if not ref.lower().startswith(
                         ("skill:", "recipe:", "evidence-recipe:",
                          "evidence_recipe:"))]
        resolution = select_mod.resolve_prompt_pins(
            task, agent.index,
            explicit_refs=file_refs,
            unpinned_refs=unpinned_refs,
            inserted_refs=inserted_refs,
        )
        pins = list(resolution.pins)
        agent.pin_issues = list(resolution.issues)
        agent.pin_unpinned = list(resolution.unpinned)
        agent.pin_disclosure = str(resolution.disclosure or "")
        for ref in skill_refs:
            name = ref.split(":", 1)[1].strip()
            if not name:
                continue
            text, info = skills_mod.load(agent.index.root, agent.cfg, name)
            if info is None or info.get("state") == "gated" \
                    or str(text).startswith("ERROR:"):
                # WP-9802: never pin a gated skill's ERROR line as a
                # checklist body (zero-token invariant for gated skills).
                continue
            # `load` returns "SKILL name (source):\n<body>"; keep the
            # full body and let render_pinned_context supply the header.
            body = text.split("\n", 1)[1] if "\n" in text else text
            pins.append(select_mod.PinnedContext(
                raw_token=ref, kind="skill",
                path=str(info.get("source") or ""),
                symbol_name=name.strip().lower(), content=body,
                source="skill"))
        if recipe_refs:
            from .. import evidence_recipes as _er
            for ref in recipe_refs:
                rname = ref.split(":", 1)[1].strip()
                if not rname:
                    continue
                try:
                    rec = _er.get_recipe(rname, agent.index.root)
                except _er.RecipeError:
                    continue
                vars_map = {p: _er.MISSING_PARAM_TEXT for p in rec.params}
                rendered = _er.render_recipe(rec, vars_map, cfg=agent.cfg)
                pins.append(select_mod.PinnedContext(
                    raw_token=ref, kind="skill",
                    path=f"evidence-recipe:{rec.source}",
                    symbol_name=rec.name, content=rendered,
                    source="skill"))
        agent.pinned_items = select_mod._dedupe_pins(pins)
    except Exception:
        agent.pinned_items = []
    if agent.pin_issues:
        issue_note = select_mod.format_pin_issues(agent.pin_issues)
        print(issue_note, file=sys.stderr)
        agent._emit(
            "pinned_issues",
            issues=[{"raw_token": i.raw_token, "token": i.token,
                     "reason": i.reason, "candidates": list(i.candidates),
                     "detail": i.detail}
                    for i in agent.pin_issues])
    if agent.pin_unpinned:
        print(agent.pin_disclosure, file=sys.stderr)
        agent._emit(
            "pinned_unpinned",
            paths=list(agent.pin_unpinned),
            disclosure=agent.pin_disclosure)
    if agent.pinned_items:
        agent.pinned_context = select_mod.render_pinned_context(
            agent.pinned_items)
        summary = select_mod.pinned_summary(agent.pinned_items)
        print(f"Pinned context: {summary}", file=sys.stderr)
        agent._emit(
            "pinned_context", summary=summary,
            items=[{"kind": p.kind, "path": p.path,
                    "symbol": p.symbol_name,
                    "start": p.start_line, "end": p.end_line,
                    "source": getattr(p, "source", "typed")}
                   for p in agent.pinned_items])
    hint = {"flat": FLAT_HINT, "cards": CARDS_HINT,
            "ranked": RANKED_HINT}.get(tier, DIRS_HINT)
    lean = prompts_mod.is_lean_profile(agent.cfg)
    if lean:
        gather_text = prompts_mod.lean_gather_system(agent.cfg)
    else:
        gather_text = prompts_mod.gather_system(
            agent.cfg, base if base is not None else GATHER_BASE, TOOL_HELP)
    try:
        from .. import delegation_plan as _dp_mod
        _deleg_plan = getattr(agent.cfg, "_delegation_plan", None)
        _roster = _dp_mod.build_profile_roster(agent.cfg, plan=_deleg_plan)
        if _roster:
            gather_text += "\n\n" + _roster
            if _deleg_plan is not None:
                try:
                    from ..tools.schema import approved_roster_auto_dispatch
                    _auto_roster = approved_roster_auto_dispatch(agent.cfg)
                except Exception:
                    _auto_roster = False
                if _auto_roster:
                    gather_text += (
                        "\nWhen delegating, call task with role=... and "
                        "profile=... from this roster; the approved worker "
                        "roster is dispatched automatically with the "
                        "configured profile.")
                else:
                    gather_text += (
                        "\nNo Turn-0 roster call is injected automatically. "
                        "Author a tailored per-slice `content` brief and "
                        "dispatch task(role=..., profile=..., content=..., "
                        "evidence_scope=[...]) yourself in parallel for the "
                        "slices you choose.")
    except Exception:
        pass
    pack = prompts_mod.pack_for(agent.cfg)
    override = prompts_mod.override_source(agent.cfg, "gather")
    try:
        rules_block = prompts_mod.project_rules_block(agent.cfg, root)
    except Exception:
        rules_block = ""
    rules_id = "rule:.pedacito/rules.md" if rules_block else ""
    prompt_inspect_mod.note_section(
        "system:gather", gather_text,
        reason=(f"profile={getattr(agent.cfg, 'prompt_profile', 'standard')}; "
                f"pack={pack}; override={override or 'builtin'}; "
                f"rules={rules_id or 'none'}; tool_help={pack}"),
        matched=((rules_id,) if rules_id else ()))
    prompt_inspect_mod.note_section(
        "system:map-hint", hint, reason=f"map_tier={tier}")
    system = gather_text + ("" if lean else hint)
    if getattr(agent.cfg, "tool_mode", "grammar") == "plain":
        # The plain-word step protocol replaces the JSON grammar: tell the
        # model the exact words instead of relying on response_format.
        # R4-BUG-03: do not advertise write/append while gather is
        # read-only; small models otherwise try an edit step and get it
        # rejected. Edits belong to the answer phase after `action done`.
        plain_text = tools_mod.plain_step_instructions(
            allow_write=capability_prompted_default(agent.cfg, "allow_write"))
        system += plain_text
        prompt_inspect_mod.note_section(
            "system:plain-steps", plain_text, reason="tool_mode=plain")
    else:
        prompt_inspect_mod.note_disabled(
            "system:plain-steps", "tool_mode=grammar")
    # Lean drops optional catalogs and ambient memory, not the project's
    # authoritative instructions. Keep the root AGENTS.md (and nested
    # instruction files) in the prompt so lean has the same instruction
    # semantics as the standard profile.
    project_notes = instructions_mod.render(root, agent.cfg)
    if project_notes:
        system += "\n\n" + project_notes
        prompt_inspect_mod.note_section(
            "system:project-instructions", "\n\n" + project_notes,
            reason="project instruction files")
    else:
        prompt_inspect_mod.note_disabled(
            "system:project-instructions", "no project instructions")
    if not lean:
        todo_notes = todo_mod.render(root, agent.cfg,
                                     limit=int(getattr(
                                         agent.cfg, "max_todo_chars", 1500)))
        memory_notes = memory_mod.render(root, agent.cfg)
        if memory_notes:
            system += "\n\n" + memory_notes
            prompt_inspect_mod.note_section(
                "system:memory", "\n\n" + memory_notes,
                reason="project/global memory entries",
                matched=prompt_inspect_mod.memory_ids(memory_notes))
        else:
            prompt_inspect_mod.note_disabled("system:memory", "no memory entries")
        try:
            micro_notes = memory_mod.render_micro_facts(root, agent.cfg)
        except Exception:
            micro_notes = ""
        if micro_notes:
            system += "\n\n" + micro_notes
            prompt_inspect_mod.note_section(
                "system:memory-micro", "\n\n" + micro_notes,
                reason="micro-fact entries",
                matched=prompt_inspect_mod.memory_ids(micro_notes))
        try:
            lesson_notes = memory_mod.render_anti_patterns(root, agent.cfg)
        except Exception:
            lesson_notes = ""
        if lesson_notes:
            system += "\n\n" + lesson_notes
            prompt_inspect_mod.note_section(
                "system:memory-lessons", "\n\n" + lesson_notes,
                reason="anti-pattern lessons",
                matched=prompt_inspect_mod.memory_ids(lesson_notes))
        if "skill" in _schema_for_cfg(agent.cfg)["properties"]["action"]["enum"]:
            skill_notes = skills_mod.catalog(root, agent.cfg, task=task)
            if skill_notes:
                system += "\n\n" + skill_notes
                prompt_inspect_mod.note_section(
                    "system:skills", "\n\n" + skill_notes,
                    reason="skill catalog (task-ranked)",
                    matched=prompt_inspect_mod.skill_ids(skill_notes))
            else:
                prompt_inspect_mod.note_disabled(
                    "system:skills", "no skill catalog entries")
        else:
            prompt_inspect_mod.note_disabled(
                "system:skills", "skill action not offered")
        if todo_notes:
            system += "\n\n" + todo_notes
            prompt_inspect_mod.note_section(
                "system:todo", "\n\n" + todo_notes, reason="todo checklist")
        else:
            prompt_inspect_mod.note_disabled("system:todo", "no todo checklist")
        mcp_notes = (mcp_mod.render(agent.cfg)
                     if getattr(agent.cfg, "allow_mcp", False) else "")
        # Named-server path: only the handful of the servers'
        # tools that match THIS task, each a compact one-line signature.
        named_notes = _svc.mcp_injection(agent.cfg)
        mcp_notes = "\n\n".join(x for x in (mcp_notes, named_notes) if x)
        if mcp_notes:
            system += "\n\n" + mcp_notes
            prompt_inspect_mod.note_section(
                "system:mcp", "\n\n" + mcp_notes, reason="MCP server notes")
        else:
            prompt_inspect_mod.note_disabled("system:mcp", "no MCP notes")
        # Exact task-named libraries only: a bounded static API block. It is
        # empty for tasks that name no declared dependency, so their prompt
        # stays byte-identical; it is never rebuilt mid-gather.
        api_notes = tools_mod.api_injection(agent.cfg)
        if api_notes:
            system += "\n\n" + api_notes
            prompt_inspect_mod.note_section(
                "system:api", "\n\n" + api_notes, reason="API oracle notes")
    else:
        prompt_inspect_mod.note_disabled("system:memory", "lean prompt profile")
        prompt_inspect_mod.note_disabled(
            "system:skills", "lean prompt profile (zero skill catalog)")
        prompt_inspect_mod.note_disabled("system:todo", "lean prompt profile")
        prompt_inspect_mod.note_disabled("system:mcp", "lean prompt profile")
        prompt_inspect_mod.note_disabled("system:api", "lean prompt profile")
    if verbose:
        print(f"  [map: {tier}, ~{_svc.estimate_tokens(repo_map)} tokens, "
              f"{len(agent.index.files)} files]", file=sys.stderr)
    # Orientation that changes per task (git state) or per index (the
    # brief) rides in the first user turn, not the system prompt, so the
    # system prompt stays byte-identical across tasks for the server cache.
    lead = agent._lead_notes()
    if sessions_mod.clean_slate(root):
        slate = ("CLEAN SLATE: this workspace has no source files left. "
                 "Earlier sessions, memory and lessons describe a "
                 "project that was deleted -- archived history, not "
                 "current state. Build only what the current task asks "
                 "for; do not restore old files on your own.")
        lead = (lead + "\n" if lead else "") + slate
    try:
        tried = memory_mod.attempts_note(agent.index.root, task, agent.cfg)
    except Exception:
        tried = ""
    if tried:
        lead = (lead + "\n" if lead else "") + tried
    examples = ""
    if fewshot_enabled(agent.cfg):
        # Once, here, never appended to a later turn: user0 is the cached
        # prefix of every step.
        examples = fewshot_block(
            agent._fewshot_shots(FEWSHOT_USER0_READ_LINES),
            _schema_for_cfg(agent.cfg))
    pinned_section = ""
    if agent.pinned_context:
        pinned_section = ("### Explicitly Pinned Context\n\n"
                          + agent.pinned_context + "\n\n")
    # Path-scoped instructions for the files this task names. Built here,
    # before the messages exist, so messages[0:2] are never rewritten; the
    # block is empty (no token cost) when only the root file applies.
    nested_notes = agent._path_scoped_notes(task)
    nested_section = ""
    if nested_notes:
        nested_section = ("### Path-Scoped Instructions\n\n"
                          + nested_notes + "\n\n")
    # LH1: bounded, active-branch prior conversation context (token-budgeted
    # upstream in conversation_ctx.py; empty on Turn 1 -> 0 tokens).
    conv_ctx = str(getattr(agent.cfg, "_conversation_context", "") or "").strip()
    conv_section = (conv_ctx + "\n\n") if conv_ctx else ""
    dep_links: list[dict] = []
    dep_links_section = ""
    if bool(getattr(agent.cfg, "retrieval_dep_links", False)):
        _seeds = _seed_files_for_dep_links(agent, task)
        if _seeds:
            dep_links = _gather_dep_links(agent, _seeds)
            dep_links_section = _format_dep_links_section(dep_links)
    evidence_section = ""
    if not lean:
        try:
            from .. import evidence_recipes as _er
            ev_block = _er.render_selected(root, task, agent.cfg)
            if ev_block:
                evidence_section = ev_block + "\n\n"
        except Exception:
            evidence_section = ""
    user0 = (lead + "\n\n" if lead else "") \
        + pinned_section \
        + dep_links_section \
        + f"PROJECT MAP\n\n{repo_map}\n\n" \
        + (examples + "\n\n" if examples else "") \
        + nested_section \
        + conv_section \
        + evidence_section \
        + f"TASK\n{task}"
    # E-03: a follow-up turn in the same thread carries the prior turn's
    # failure ledger as a compact `[Prior turn outcome]` note. It is redacted
    # upstream and capped at ~800 chars, so it never bloats small-model
    # prefixes (it only appears on a follow-up after a failed turn).
    prior_failure = str(getattr(agent.cfg, "_prior_turn_failure", "") or "").strip()
    if prior_failure:
        prior_failure = prior_failure[:800]
        user0 += "\n\n[Prior turn outcome]\n" + prior_failure
    if conv_section:
        prompt_inspect_mod.note_section(
            "user0:conversation-context", conv_section,
            reason="bounded active-branch conversation continuity (LH1)")
    else:
        prompt_inspect_mod.note_disabled(
            "user0:conversation-context", "no prior conversation context")
    if lead:
        prompt_inspect_mod.note_section(
            "user0:lead", lead + "\n\n", reason="git/index orientation")
    else:
        prompt_inspect_mod.note_disabled("user0:lead", "no orientation notes")
    if pinned_section:
        prompt_inspect_mod.note_section(
            "user0:pinned", pinned_section, reason="explicit @file/@symbol pins",
            matched=[f"{p.kind}:{p.path or p.symbol_name}"
                     for p in agent.pinned_items])
    else:
        prompt_inspect_mod.note_disabled("user0:pinned", "no explicit pins")
    prompt_inspect_mod.note_section(
        "user0:map", f"PROJECT MAP\n\n{repo_map}\n\n",
        reason=f"map_tier={tier}")
    if dep_links_section:
        prompt_inspect_mod.note_section(
            "user0:dep-links", dep_links_section,
            reason="retrieval_dep_links callers/deps/tests",
            matched=[str(d.get("file") or "") for d in dep_links if d.get("file")])
    if examples:
        prompt_inspect_mod.note_section(
            "user0:fewshot", examples + "\n\n",
            reason="few-shot step examples")
    else:
        prompt_inspect_mod.note_disabled("user0:fewshot", "few-shot disabled")
    if nested_section:
        prompt_inspect_mod.note_section(
            "user0:nested-instructions", nested_section,
            reason="nested instruction files for the task's target paths")
    else:
        prompt_inspect_mod.note_disabled(
            "user0:nested-instructions", "no nested instruction files")
    prompt_inspect_mod.note_section("user0:task", f"TASK\n{task}",
                                     reason="user task text")
    if prior_failure:
        prompt_inspect_mod.note_section(
            "user0:prior-outcome", "[Prior turn outcome]\n" + prior_failure,
            reason="prior turn failure ledger (follow-up context)")
    else:
        prompt_inspect_mod.note_disabled(
            "user0:prior-outcome", "no prior turn failure")
    if safety.has_secret(task) and is_hosted(agent.cfg) \
            and getattr(agent.cfg, "redact_secrets", True):
        print("  [warning: the task text looks like it contains a secret "
              "and goes to a hosted API]", file=sys.stderr)
    active_images = (list(images) if images is not None
                     else list(getattr(agent.cfg, "_task_images", None) or ()))
    agent._task_images = active_images
    if active_images:
        prompt_inspect_mod.note_section(
            "user0:images", None, disposition="kept",
            reason=f"count={len(active_images)}; vision input",
            token_count=len(active_images) * IMAGE_TOKENS_ESTIMATE,
            count_method="estimate:fixed-per-image")
    user0_content = imagegen_mod.make_multimodal_content(user0, active_images)
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user0_content},
    ]
    if prefix_messages:
        # Single-slot local server (TECHNIQUES.md #28): fork the parent's
        # stable cached prefix byte-for-byte instead of sending a fresh
        # system prompt that would evict the architect's KV cache. The
        # helper brief rides at the tail as a normal assistant/user pair.
        messages = [dict(m) for m in prefix_messages]
        messages.append({"role": "assistant", "content":
                         "I will handle this bounded, read-only lookup."})
        messages.append({"role": "user", "content":
                         "HELPER TASK (read-only, bounded research for "
                         "the parent agent)\n" + task +
                         "\n\nRequest only the exact source you need, "
                         "then choose done."})
    agent._messages = messages
    agent._lossy = False          # True once history was folded/evicted
    agent.fold_count = 0
    agent._gather_task = task
    agent._creative_task = agent._creative_for(task)
    agent._rules_shown: set[str] = set()
    # Fresh evidence store and rehydration counters for this run, like
    # the ledger and backup dir below. When adaptive_execution carries valid
    # pre-verified spans across a transition, preserve them instead of wiping.
    if bool(getattr(agent.cfg, "adaptive_execution", False)) and getattr(agent, "_carry_evidence_on_gather", False):
        agent._carry_evidence_on_gather = False
        if hasattr(agent, "validate_read_spans"):
            agent.validate_read_spans()
        spans: dict[str, list[tuple[int, int]]] = dict(getattr(agent, "_read_spans", None) or {})
    else:
        agent.evidence = EvidenceStore()
        spans = {}
        if isinstance(getattr(agent, "_read_span_meta", None), dict):
            agent._read_span_meta.clear()
    agent.rehydration_rounds = 0
    # One requirement tracker for this task. It advances only
    # from tool results and patches, never from an extra model call.
    # A repair prompt is harness diagnostic text, not a user brief:
    # mining it turned 'Your last change failed this check: ...' and
    # 'Fix these first:' into coverage clauses (BUG-314).
    from .. import verify as verify_mod
    agent._is_repair = bool(is_repair)
    agent.requirements = verify_mod.RequirementTracker(
        "" if is_repair else verify_mod.clean_task_for_coverage(task))
    agent.active_diagnostics = {}
    if isinstance(getattr(agent, "_diagnostics_hashes", None), dict):
        agent._diagnostics_hashes.clear()
    agent._diagnostics_revision = None
    # A fresh task never inherits a repair lock from the previous one
    # (chat reuses one agent across tasks).
    agent._repair_lock_task = None
    agent._repair_lock_exempt = set()
    gathered: list[str] = []
    agent.steps_log: list[str] = []
    agent.live_evidence_ok = False
    agent.live_evidence_kinds = set()
    did_read = bool(spans)
    read_nudged = False
    # Successful reads only, per normalised file as (start, end) spans in
    # step order. Coverage counts only real source the model saw, not grep
    # hits or ERROR lines; the eviction pass replays it to find which
    # lines each RESULT turn was first to show.
    agent._read_spans = spans
    step_cap = max(0, int(getattr(agent.cfg, "max_steps", 0) or 0))
    unlimited = step_cap <= 0
    # Files the task text names but no `read` has covered yet, refreshed
    # after every successful read for the `done` nudge.
    agent._targets_text = getattr(agent, "task_targets", None) or task
    # R1-NEW-02: remember the task's concrete target files on the requirement
    # tracker so a successful read of a named target satisfies file-read
    # requirements even when a clause's mined terms are generic.
    try:
        _wanted = agent._task_file_targets(agent._targets_text)
        _target_keys = {
            _norm_key(rel) for rel in agent.index.files
            if any(file_token_match(_norm_key(rel), w) for w in _wanted)
        }
        if _target_keys:
            agent.requirements.task_files = set(_target_keys)
    except Exception:
        pass
    agent._unread_files: list[str] = agent._compute_unread(agent._targets_text)
    # Inputs for the opt-in write allowlist (cfg.auto_allowlist): the live
    # read ledger (same dict object, so it grows as gather reads) and the
    # files the task title names. Reset per task, like _backup_dir above.
    agent.cfg._task_reads = spans
    agent.cfg._task_allowlist = agent._task_file_targets(agent._targets_text)
    try:
        agent.cfg._unexpected_creation_allowed = set()
    except (AttributeError, TypeError):
        pass
    # A hard denial is independent of the opt-in allowlist. Never silently
    # drop the task's protections if parsing fails.
    agent.cfg._task_deny = verify_mod.deny_paths_from_task(agent._targets_text)
    # Charged per NEW byte, so re-reading lines already in context is free.
    # Explicit pins are allocated first: automatic retrieval only gets
    # what remains after their (already-injected) source.
    pinned_chars = (len(agent.pinned_context)
                    + (len("### Explicitly Pinned Context\n\n")
                       if agent.pinned_context else 0))
    budget = max(0, int(agent.cfg.max_gathered_chars) - pinned_chars)
    _budget_note_shown = False

    def _explain_gather_budget_once() -> None:
        """Say plainly why gather stopped reading and how to raise the cap."""
        nonlocal _budget_note_shown
        if _budget_note_shown or not verbose:
            return
        _budget_note_shown = True
        try:
            cap = max(0, int(getattr(agent.cfg, "max_gathered_chars", 0) or 0))
            remaining = max(0, int(budget))
            override = _localized(
                "loop.budget.max_gathered_override_hint",
                "Raise max_gathered_chars in config.toml or .pedacito.toml, "
                "point --config FILE at another config, or set "
                "PEDACITO_MAX_GATHERED_CHARS=<chars>.")
            msg = _localized(
                "loop.gather.budget_cap_hint",
                "[gather stopped early: max_gathered_chars={cap} chars is "
                "the per-task source cap (pinned context uses {pinned}; "
                "{remaining} left), so further source will not fit. "
                "Moving to answer with what was gathered. {override}]",
                cap=f"{cap:,}", pinned=f"{pinned_chars:,}",
                remaining=f"{remaining:,}", override=override)
            print("  " + msg, file=sys.stderr)
        except Exception:
            pass

    def nudge(step: int) -> str:
        """Suffix telling the model how many lookups remain."""
        if unlimited:
            return ("[Next action? No lookup limit -- choose 'done' once "
                    "the task is covered.]")
        remaining = step_cap - step
        return (f"[{remaining} lookups left after this one] Next action?"
                if remaining else
                "This is your LAST lookup. Choose 'done' unless you truly need one more.")

    # Nudges ride with the preceding user message: some chat templates
    # reject two user messages in a row.
    _append_message_text(messages[-1], "\n\n" + nudge(1))

    # W057: universal context-budget preflight before any prefetch/delegation
    # or model call. In-budget prompts stay byte-identical; over-budget initial
    # prompts degrade optional notes/fewshot/map first, then fail clearly with
    # zero wire calls if task/pins/images still overflow context_tokens.
    from .answer import preflight_context_budget as _preflight_ctx_budget

    step_schema = _schema_for_cfg(agent.cfg)
    _plain_mode = getattr(agent.cfg, "tool_mode", "grammar") == "plain"
    _est_fn = getattr(gclient, "estimate_tokens", None) or estimate_tokens
    _schema_tokens = (0 if _plain_mode
                      else _est_fn(json.dumps(step_schema)))
    _pinned_tok = _est_fn(pinned_section) if pinned_section else 0

    def _run_gather_preflight(cur_msgs: list[dict], cur_budget: int) -> int:
        return _preflight_ctx_budget(
            agent.cfg, gclient, cur_msgs, cur_budget,
            phase="gather",
            extra_tokens=_schema_tokens,
            images=active_images,
            task=task,
            pinned_tokens=_pinned_tok,
            min_reply_tokens=min(max(1, cur_budget), 256),
            allow_shrink_reply=True,
        )

    _init_budget = _write_step_budget(agent, step_schema, messages=messages)
    try:
        _run_gather_preflight(messages, _init_budget)
    except LLMError:
        if prefix_messages:
            raise
        # Deterministic degradation before refusing: drop optional system
        # catalogs / fewshot examples, then shrink the project map.
        _base_sys = gather_text + ("" if lean else hint)
        if getattr(agent.cfg, "tool_mode", "grammar") == "plain":
            _base_sys += tools_mod.plain_step_instructions(
                allow_write=capability_prompted_default(agent.cfg, "allow_write"))
        if project_notes:
            _base_sys += "\n\n" + project_notes

        def _rebuild_user0(rmap: str, ex: str) -> str:
            u = (lead + "\n\n" if lead else "") \
                + pinned_section \
                + dep_links_section \
                + f"PROJECT MAP\n\n{rmap}\n\n" \
                + (ex + "\n\n" if ex else "") \
                + nested_section \
                + conv_section \
                + f"TASK\n{task}"
            if prior_failure:
                u += "\n\n[Prior turn outcome]\n" + prior_failure
            return u

        _cur_sys = _base_sys
        _cur_ex = ""
        _cur_map = repo_map
        _cand_u = _rebuild_user0(_cur_map, _cur_ex)
        messages[0] = {"role": "system", "content": _cur_sys}
        messages[1] = {
            "role": "user",
            "content": imagegen_mod.make_multimodal_content(_cand_u, active_images),
        }
        _append_message_text(messages[-1], "\n\n" + nudge(1))
        try:
            _run_gather_preflight(
                messages, _write_step_budget(agent, step_schema, messages=messages))
        except LLMError:
            import copy as _copy
            _small = _copy.copy(agent.cfg)
            for _ in range(2):
                _small.flat_map_token_budget = max(
                    200, int(_small.flat_map_token_budget) // 2)
                try:
                    _cur_map, _ = agent.index.map_for_prompt(_small, task=task)
                except TypeError:
                    break
                _cand_u = _rebuild_user0(_cur_map, _cur_ex)
                messages[1] = {
                    "role": "user",
                    "content": imagegen_mod.make_multimodal_content(
                        _cand_u, active_images),
                }
                _append_message_text(messages[-1], "\n\n" + nudge(1))
                try:
                    _run_gather_preflight(
                        messages,
                        _write_step_budget(agent, step_schema, messages=messages))
                    break
                except LLMError:
                    continue
            else:
                _run_gather_preflight(
                    messages,
                    _write_step_budget(agent, step_schema, messages=messages))

    # Step-0 prefetch (opt-in): read the task-named files/symbols before
    # the first model step. Runs through the normal tool path so the read
    # ledger and SOURCE block are populated; the reads do not count toward
    # max_steps.
    if getattr(agent.cfg, "prefetch_targets", 0):
        budget = agent._prefetch_step0(task, messages, gathered, spans,
                                      budget, nudge, verbose, gclient)

    # R4-NEW-01: an approved preflight worker roster is executable even on
    # 4B/9B tiers; dispatch it once before the model's first lookup turn.
    if not is_repair:
        _execute_approved_delegation(agent, messages, gathered)
    step = 0
    done_confirmed = False   # one-shot "are you really done?" after a truncated reply
    step_recoveries = 0      # re-asks after a step died at the output cap
    duplicate_reads = 0      # consecutive reads that added no new lines
    error_streak = 0         # consecutive failed (ERROR) observations
    last_sig = None          # previous step's action+args, for loops
    repeated = 0
    payload_cuts = 0         # steps discarded for a cut-off payload
    payload_cut_signatures: set[tuple] = set()
    pending_write_suffix: dict = {}   # partial write payload awaiting a suffix
    write_continuations = 0  # salvaged whole-file write continuations so far
    malformed_streak = 0     # consecutive steps rejected before dispatch
    # One targeted recovery prompt per distress signal before gather gives
    # up (cfg.stuck_recovery): a small model often escapes a loop when
    # told, specifically, what it is doing.
    recoveries = {"repeat": 0, "oscillation": 0, "errors": 0, "dup": 0}
    recent_steps: list[tuple[str, str]] = []
    questions = 0            # clarifying questions asked so far
    ran: dict = {}           # step signature -> (step, index gen, folds, mutations)
    # BUG-320: identical FAILING read-only steps used to be exempt from
    # repeat suppression (errors are not cached, and the consecutive-step
    # guard misses non-adjacent repeats), so one bad read ran to the
    # no-progress lease. Remember each failure's signature; a repeat with
    # an unchanged world is redirected, not dispatched again.
    seen_failures: dict = {}
    failed_repeats: dict = {}    # sig -> identical failed-step repeats (BUG-012a)
    mutations = 0            # bumps when something that can change results ran
    recover_on = bool(getattr(agent.cfg, "stuck_recovery", True))
    # Action-independent global leases: they bound gather even when
    # max_steps = 0 has removed the fixed lookup cap. `model_calls` is a
    # hard ceiling on LLM invocations for this task; `no_progress` counts
    # consecutive gather steps that added no new unread line span to the
    # read ledger and resolved no new symbol. 0 on either turns it off.
    call_cap = max(0, int(getattr(agent.cfg, "max_total_model_calls", 0) or 0))
    no_progress_cap = max(0, int(getattr(agent.cfg, "max_no_progress_steps", 0) or 0))
    model_calls = 0
    no_progress = 0
    loop_guard_fired = False    # TokenEconomizer r = 1 pre-lease redirect
    resolved_symbols: set[str] = set()
    adaptive_on = bool(getattr(agent.cfg, "adaptive_execution", False))
    action_fp_history: list[str] = []
    seen_action_fps: dict[str, tuple[int, int, int, int]] = {}
    shown_dep_links: set[str] = set()
    cm_v2 = None
    if bool(getattr(agent.cfg, "context_budget_v2", False)):
        from ..context_manager import ContextManager, build_context_inspector
        cm_v2 = ContextManager(
            agent.cfg, provider_kind=str(getattr(agent.cfg, "provider", "") or "")
        )
        agent._context_manager = cm_v2
        agent._diagnostic_ref_store = cm_v2._diagnostic_store
        try:
            _pins_v2 = [
                {
                    "source": p.path or p.symbol_name or p.raw_token,
                    "bucket": "source",
                    "tokens": max(1, _est_fn(p.content or "")),
                    "reason": f"pinned {p.kind}",
                }
                for p in (getattr(agent, "pinned_items", ()) or ())
            ]
            _cands_v2 = [
                {
                    "source": str(d.get("file") or ""),
                    "bucket": "source",
                    "tokens": 200,
                    "priority": float(d.get("score") or 0.0),
                    "reason": f"dep-link {d.get('relation') or 'related'}",
                }
                for d in dep_links
                if d.get("file")
            ]
            _alloc_v2 = cm_v2.allocate_budget(
                messages, pins=_pins_v2 or None, candidates=_cands_v2 or None
            )
            agent._context_allocation = _alloc_v2
            if _alloc_v2 is not None:
                agent._emit(
                    "context_inspector",
                    context_inspector=build_context_inspector(_alloc_v2, redact=True),
                )
        except Exception:
            pass

    def harness_note(text: str) -> None:
        """Attach a harness verdict to the pending user turn; two bare
        user messages in a row break some chat templates, so it rides
        with the last one (as the nudges do)."""
        if messages and messages[-1]["role"] == "user":
            _append_message_text(messages[-1], "\n\n" + text)
        else:
            messages.append({"role": "user", "content": text})

    def note_progress(made_progress: bool) -> bool:
        """Update the no-progress streak; True return means the lease is
        spent and gather must move on to the next phase.

        One step before the hard lease, inject a single high-salience
        redirect (TokenEconomizer's Loop Guard, r = 1): retrying the same
        strategy is the commonest small-model stall, so name a different
        tool before terminating. It fires at most once per turn."""
        nonlocal no_progress, loop_guard_fired
        no_progress = 0 if made_progress else no_progress + 1
        if no_progress_cap <= 0 or no_progress < no_progress_cap:
            if (no_progress_cap > 1 and no_progress == no_progress_cap - 1
                    and not loop_guard_fired):
                loop_guard_fired = True
                harness_note(
                    f"[LOOP GUARD: You have taken {no_progress} steps "
                    "without adding new source lines or resolving new "
                    "symbols. Do NOT repeat your previous search/lookup "
                    "strategy. Either try a different tool (e.g. "
                    "outline/usages) on an unread requirement target, or "
                    "emit 'done' now.]")
                agent._emit("recovery", signal="loop_guard", step=step)
                if verbose:
                    print("  [loop guard: one redirect before stopping "
                          "repeated lookups; asking for a different "
                          "strategy]", file=sys.stderr)
            return False
        harness_note(f"[Harness: gather stopped after {no_progress} "
                     "consecutive steps that added no unread line span "
                     "to the read ledger and resolved no new symbol. "
                     "Answer from what was already gathered.]")
        agent._emit("recovery", signal="no_progress", step=step)
        agent._note_lease_strike(task)
        if verbose:
            print("  [gather stopped: repeated lookups added no new "
                  "evidence; moving to answer]", file=sys.stderr)
        return True

    # --- deterministic requirement completion gate ---------------------
    # One cheap harness action per unmet requirement (never a model call):
    # read a located anchor, or grep for a specific term. The model sees
    # the appended RESULT and gets the next turn; a stall cleanup variant
    # appends at the tail without re-entering the loop.
    req_assists: set[int] = set()
    agent._requirement_assists = req_assists

    def _requirement_action(plan: dict, req, tail: bool) -> bool:
        nonlocal budget, did_read, read_nudged
        act = plan.get("action")
        if act not in ("read", "grep"):
            return False
        payload = {"action": act,
                   "reasoning": "harness requirement assist"}
        if act == "read":
            payload.update(file=plan.get("file", ""),
                           start=plan.get("start", 1),
                           end=plan.get("end", 0))
            detail = f"{payload['file']} L{payload['start']}-{payload['end']}"
        else:
            payload["pattern"] = plan.get("pattern", "")
            detail = str(payload["pattern"])
        _atgt, _atgts = action_log_mod.step_target(payload)
        _req_pending = action_log_mod.begin(
            agent.cfg, phase="gather", action=act,
            target=_atgt, targets=_atgts, meta={"auto": True})
        try:
            obs = _svc.dispatch(agent.index, agent.cfg, payload,
                           client=agent.client)
        except Exception as e:
            obs = (f"ERROR: {act} failed ({type(e).__name__}): "
                   f"{str(e)[:160]}")
        if not obs.startswith("ERROR"):
            obs = safety.frame(act, obs, agent.cfg)
            obs = agent._cap_observation(act, obs)
        _req_pending.finish(
            ok=not str(obs or "").startswith("ERROR"),
            meta={"auto": True})
        changed = False
        if act == "read":
            if not obs.startswith("ERROR"):
                obs = agent._clip_read_to_token_budget(obs)
            m = _READ_HEAD_RX.match(obs)
            if m:
                key = _norm_key(m.group(1))
                s_, e_ = int(m.group(2)), int(m.group(3))
                prior = list(spans.get(key, []))
                delta = _delta_len(obs, prior)
                if delta > budget:
                    obs = ((obs[:budget] if budget > 0 else "") +
                           "\n[truncated: context budget reached]")
                    budget = 0
                    _explain_gather_budget_once()
                else:
                    budget = max(0, budget - delta)
                # BUG-309: credit only the lines that survived the cut.
                # The old order appended the full requested span BEFORE
                # the budget cut, so lines never shown counted as read
                # and every later read of them became a duplicate note.
                e_ = _delivered_end(obs, s_)
                new_lines = _read_has_new_lines(obs, prior)
                if e_ >= s_:
                    spans.setdefault(key, []).append((s_, e_))
                    if hasattr(agent, "bind_read_span_meta"):
                        agent.bind_read_span_meta(m.group(1).strip())
                    agent.requirements.observe_read(
                        m.group(1).strip(), s_, e_, obs, agent.index)
                agent._unread_files = agent._compute_unread(
                    agent._targets_text)
                if new_lines:
                    did_read = True
                    read_nudged = False
                    agent._record_evidence(obs, step)
                    gathered.append(
                        f"--- read {payload.get('file') or m.group(1).strip()}"
                        f"\n{obs}")
                    changed = True
            else:
                budget = max(0, budget - len(obs))
                agent.requirements.observe_search(
                    act, payload, obs, agent.index)
        else:
            budget = max(0, budget - len(obs))
            agent.requirements.observe_search(act, payload, obs, agent.index)
            gathered.append(f"--- {act} {detail}\n{obs}")
            changed = True
        if obs.startswith("ERROR"):
            gathered.append(f"--- {act} {detail} failed: {obs[:160]}")
        agent.steps_log.append(
            f"{step}. auto-{act} {detail}  (requirement assist)")
        if tail and messages and messages[-1]["role"] == "user":
            _append_message_text(
                messages[-1],
                f"\n\n[HARNESS {act.upper()} for an unmet requirement]\n"
                f"RESULT:\n{obs}",
            )
        else:
            messages.append({"role": "assistant",
                             "content": _compact(payload)})
            messages.append({"role": "user",
                             "content": f"RESULT:\n{obs}\n\n{nudge(step + 1)}"})
        agent._emit("step", n=step, action=act,
                   detail=detail[:120], obs_chars=len(obs),
                   preview=_step_preview(obs), auto=True,
                   **_obs_code_fields(obs))
        return changed or True

    def _requirement_assist(tail: bool = False) -> bool:
        """Run up to two deterministic actions for the oldest unmet
        requirement (grep -> read when the grep located an anchor)."""
        acted = False
        last_idx = None
        last_sig = None
        for _ in range(2):
            if budget <= 0 or not agent.requirements:
                break
            plan, req = agent.requirements.next_action(agent.index)
            if plan is None or req is None:
                break
            idx = agent.requirements.items.index(req)
            if idx in req_assists:
                break
            sig = (plan.get("action"), plan.get("file"), plan.get("start"),
                   plan.get("end"), plan.get("pattern"))
            if sig == last_sig:
                break
            last_sig, last_idx = sig, idx
            _requirement_action(plan, req, tail)
            acted = True
            # A grep that located an anchor earns the immediate read of
            # that exact span; READ/final requirements need no more.
            if (plan.get("action") == "grep"
                    and req.state == verify_mod.REQ_LOCATED
                    and req.anchors):
                continue
            break
        if acted and last_idx is not None:
            req_assists.add(last_idx)
        return acted

    while unlimited or step < step_cap:
        if agent._run_cancelled():
            agent._emit("run_cancelled", stage="gather", step=step)
            raise CancelledError(
                "Stopped by user while gathering; no further work was "
                "done.")
        if hasattr(agent, "_attempt_is_current") and not agent._attempt_is_current():
            agent._emit("run_cancelled", stage="gather_fenced", step=step)
            raise CancelledError(
                "Stale or cancelled attempt stopped while gathering.")
        if call_cap > 0 and model_calls >= call_cap:
            harness_note(f"[Harness: gather stopped -- this task reached "
                         f"its ceiling of {call_cap} model calls. Answer "
                         f"from what was already gathered.]")
            agent._emit("recovery", signal="model_calls", step=step)
            if verbose:
                print(f"  [gather stopped: {model_calls} model calls "
                      f"(cfg.max_total_model_calls); moving to answer]",
                      file=sys.stderr)
            break
        if agent._task_budget_exceeded("gather"):
            harness_note("[Harness: gather stopped -- the task budget "
                         "ran out. Answer from what was already "
                         "gathered.]")
            break
        step += 1
        # Steering: lines the user typed mid-run join the turn that has
        # not been sent yet, so the cached prefix is untouched.
        for note in steering_mod.drain(getattr(agent.cfg, "_steer", None)):
            _append_message_text(
                messages[-1],
                f"\n\n[The USER says, mid-task: {note}  -- follow this "
                "over your earlier plan.]",
            )
            agent._emit("steer", step=step, chars=len(note),
                        note=str(note)[:4000])
            if verbose:
                print(f"  [steering delivered: {note[:70]}]", file=sys.stderr)
        model_calls += 1
        plain = getattr(agent.cfg, "tool_mode", "grammar") == "plain"
        raw = ""
        step_budget = _write_step_budget(agent, step_schema, messages=messages)
        try:
            step_budget = _run_gather_preflight(messages, step_budget)
        except LLMError:
            agent._fit(messages, gclient)
            step_budget = _write_step_budget(agent, step_schema, messages=messages)
            step_budget = _run_gather_preflight(messages, step_budget)
        try:
            if plain:
                raw = gclient.chat(messages,
                                   max_tokens=step_budget,
                                   stream=False, disable_thinking=True)
                stepjson = tools_mod.parse_plain_step(raw, step_schema)
                if stepjson is None:
                    stepjson = {}
            else:
                stepjson = gclient.chat_json(messages, step_schema,
                                             step_budget,
                                             disable_thinking=True)
        except CancelledError:
            raise
        except LLMError as e:
            from .types import note_timeout_from_error
            note_timeout_from_error(agent.cfg, e)
            # A step that cannot produce JSON ends gather, not the run:
            # the answer phase works from whatever was gathered. Re-ask
            # a couple of times first so earlier lookups are not wasted.
            msg = str(e).lower()
            if "token limit" in msg or "valid json" in msg:
                step_recoveries += 1
                if step_recoveries <= _MAX_GATHER_RECOVERIES:
                    harness_note(
                        "[Your last reply hit the output token limit and "
                        "contained no valid action. Choose your next "
                        "action now: put ONE short phrase in 'reasoning' "
                        "(under 10 words) and fill 'action' plus its "
                        "fields. Reply with the JSON object only.]")
                    step -= 1        # the failed turn costs no step
                    continue
                action_log_mod.record(
                    agent.cfg, phase="gather", action="malformed",
                    ok=False, meta={"malformed": True,
                                    "reason": "invalid_json"})
                print(f"  [gather step failed: {str(e)[:120]}...]\n"
                      "  [proceeding to the answer phase with what was "
                      "gathered so far]", file=sys.stderr)
                break
            raise
        if not isinstance(stepjson, dict):
            action_log_mod.record(
                agent.cfg, phase="gather", action="malformed", ok=False,
                meta={"malformed": True, "reason": "not_object"})
            print(f"  [gather step was {type(stepjson).__name__}, not an "
                  f"action object; moving to answer]", file=sys.stderr)
            break
        # BUG-321: the step grammar allows null fields. Drop them so a
        # null `file` is the SAME step as a missing one -- signature,
        # dispatch defaults and the log line agree -- instead of the
        # literal string "None" reaching the tools and the step log.
        stepjson = {k: v for k, v in stepjson.items() if v is not None}
        action = str(stepjson.get("action") or "").strip()
        why = str(stepjson.get("reasoning") or "").strip()
        # R1-NEW-02: a small model sometimes emits a stray `symbol` alongside
        # an explicit file+start/end range (e.g. symbol "END" or the filename
        # itself). The explicit range is the actual request: drop the stray
        # symbol so the ranged read succeeds and credits the file ledger.
        if action == "read":
            raw_file = str(stepjson.get("file") or "").strip()
            raw_symbol = str(stepjson.get("symbol") or "").strip()
            if raw_file and raw_symbol:
                _rs = _as_step_int(stepjson.get("start", 0), 0)
                _re = _as_step_int(stepjson.get("end", 0), 0)
                if _rs > 0 and _re > 0 and _rs <= _re \
                        and (_rs > 1 or _re > 1):
                    stepjson.pop("symbol", None)
        # B9: clamp a plain-file read to the real EOF (and to one deliverable
        # page) before its signature is computed, so `L1-100` on a 57-line
        # file is the same successful `1-57` read every time and its range is
        # credited to the read ledger.
        read_total = 0
        read_page_cut = False
        if action == "read":
            stepjson, read_total, read_page_cut = clamp_read_step(
                agent, stepjson)
        if plain and not action:
            # A plain-word reply with no recognisable action: re-ask once
            # with the exact format, then give up and move to the answer.
            malformed_streak += 1
            agent._emit("step_rejected", n=step, reason="malformed")
            action_log_mod.record(
                agent.cfg, phase="gather", action="malformed", ok=False,
                meta={"malformed": True, "reason": "no_action"})
            agent.steps_log.append(f"{step}. (no action parsed from plain reply)")
            obs = ("[I could not read an action from your reply. Reply in "
                   "plain words, ONE action only, e.g. `action read / file "
                   "src/app.py / lines 10 to 40`, or `action done` when you "
                   "have enough.]")
            messages.append({"role": "assistant",
                             "content": (raw or "(no reply)")})
            messages.append({"role": "user",
                             "content": f"{obs}\n\n{nudge(step + 1)}"})
            budget = max(0, budget - len(obs))
            agent._fit(messages, gclient)
            if malformed_streak >= _MAX_MALFORMED_STEPS:
                break
            if note_progress(False):
                break
            continue
        sig = _step_signature(stepjson)
        is_repeat = sig == last_sig
        if is_repeat:
            repeated += 1
        else:
            last_sig = sig
            repeated = 1

        # A payload that arrived cut off is preserved, not thrown away.
        # Either the reply hit the token limit and the salvage kept half a
        # field (client.truncated_field), or constrained sampling closed a
        # string at its schema maxLength. For file content we ask for ONE
        # bounded continuation suffix and join it on the next step; after an
        # identical cut we stop instead of looping.
        cut = ""
        note = ""
        if getattr(gclient, "step_truncated", False):
            tf = getattr(gclient, "truncated_field", "")
            if tf and tf != "reasoning":
                cut = tf
                note = (f"your `{tf}` value was cut off by the reply's "
                        f"output budget before it finished")
        if not cut:
            props = (step_schema or {}).get("properties", {})
            for tf, val in stepjson.items():
                if tf == "reasoning" or not isinstance(val, str):
                    continue
                cap = int((props.get(tf) or {}).get("maxLength") or 0)
                if cap and len(val) >= cap:
                    cut = tf
                    note = (f"your `{tf}` value arrived at exactly {cap} "
                            f"chars -- the schema length cap closed it "
                            f"mid-payload")
                    break
        if cut:
            payload_cuts += 1
            partial = stepjson.get(cut) if isinstance(stepjson.get(cut), str) \
                else ""
            signature = (str(stepjson.get("action") or ""),
                         str(stepjson.get("file") or ""), cut,
                         len(partial),
                         hashlib.sha256(
                             partial.encode("utf-8", "replace")).hexdigest()[:16])
            identical = signature in payload_cut_signatures
            payload_cut_signatures.add(signature)
            agent._emit("payload_cut", n=step, field=cut,
                        preserved_chars=len(partial), identical=identical)
            # A cut file body is salvaged as a complete-line prefix, not
            # discarded (CLI-09 / TUI-04 / GUI-01): the prefix is trimmed to
            # its last whole line, held, and joined to the model's `append`
            # suffix on the next turn -- so the existing file is never
            # truncated. A `write`/`create`/`write_file` whose `content` was
            # cut is ALWAYS salvageable: `cut == "content"` (the normal
            # truncation signal) OR `step_truncated` with a non-empty
            # `content` and `file` (the truncation landed somewhere the cut
            # detector could not name, but the payload clearly is a file body).
            _truncated_write = cut == "content" or (
                getattr(gclient, "step_truncated", False)
                and isinstance(stepjson.get("content"), str)
                and str(stepjson.get("content") or "").strip()
                and str(stepjson.get("file") or "").strip())
            salvaged = salvage_write_prefix(stepjson) if _truncated_write \
                else None
            if salvaged:
                _file = salvaged["file"]
                _partial = salvaged["content"]
                _action = salvaged["action"]
                prev = pending_write_suffix
                if prev and prev.get("file") == _file:
                    if _partial.startswith(prev["partial"]):
                        # The model re-sent the whole head; keep the longer
                        # new prefix and its verb.
                        _action = salvaged["action"]
                    else:
                        # A continuation suffix that was itself cut: accumulate
                        # it onto the held prefix.
                        _partial = prev["partial"] + _partial
                        _action = prev.get("action") or salvaged["action"]
                pending_write_suffix = {
                    "action": _action, "file": _file, "partial": _partial,
                }
                write_continuations += 1
                _lines = _partial.count("\n")
                agent.steps_log.append(
                    f"{step}. (partial `content` preserved, "
                    f"{_lines} line(s); waiting for the suffix)")
                obs = write_continuation_prompt(
                    {"action": _action, "file": _file, "content": _partial,
                     "lines": _lines})
                agent._emit("write_chunk_salvaged", n=step, file=_file,
                            lines=_lines)
            action_log_mod.record(
                agent.cfg, phase="gather", action=action or "malformed",
                ok=False, meta={"truncated": True,
                                "salvaged": bool(salvaged)})
            if not salvaged:
                agent.steps_log.append(
                    f"{step}. (discarded: `{cut}` payload cut off; NOT "
                    f"executed)")
                obs = (f"[Step NOT executed: {note}, so running it would "
                       "send half a payload. Send ONE smaller step now, or "
                       "split the work across two calls. Never minify code "
                       "to fit.]")
            messages.append({"role": "assistant",
                             "content": _compact(stepjson)})
            messages.append({"role": "user",
                             "content": f"{obs}\n\n{nudge(step + 1)}"})
            budget = max(0, budget - len(obs))
            agent._fit(messages, gclient)
            if verbose:
                print(f"  [step {step} cut: `{cut}` payload incomplete "
                      f"({payload_cuts}/{_MAX_PAYLOAD_CUTS}); "
                      f"{'salvaged' if salvaged else 'not executed'}]",
                      file=sys.stderr)
            # An identical cut re-echoes the same partial payload: stop. A
            # salvaged whole-file write is progress, so it is allowed a few
            # more continuation rounds than a bare cut (GUI-01 / TUI-04);
            # a non-salvageable cut still stops at the ordinary bound.
            exhausted = (
                payload_cuts >= _MAX_PAYLOAD_CUTS
                and (not salvaged
                     or write_continuations >= _MAX_WRITE_CONTINUATIONS))
            if identical or exhausted or budget <= 0:
                if verbose:
                    print("  [gather stopped: payloads keep arriving "
                          "cut off; moving to answer]", file=sys.stderr)
                break
            # A cut payload made no retrieval progress either way.
            if note_progress(False):
                break
            continue
        # The previous reply was a partial file body: this step is its
        # suffix. Join before the cut/schema checks so the assembled payload
        # is what dispatch sees.
        if pending_write_suffix:
            pend = pending_write_suffix
            pending_write_suffix = {}
            if (str(stepjson.get("file") or "") == pend["file"]
                    and str(stepjson.get("action") or "") in _WRITE_VERB_ALIASES):
                suffix = stepjson.get("content")
                if isinstance(suffix, str) and suffix.strip():
                    partial = pend["partial"]
                    stepjson["content"] = (
                        suffix if suffix.startswith(partial)
                        else partial + suffix)
                    # Dispatch with the ORIGINAL verb: a whole-file rewrite
                    # (`write`) must replace the file, not append to it
                    # (CLI-09 / TUI-04).
                    stepjson["action"] = (pend.get("action")
                                          or stepjson.get("action"))
                    agent._emit("payload_continuation",
                                file=pend["file"],
                                joined_chars=len(stepjson["content"]))
                    if verbose:
                        print(f"  [joined the preserved write payload for "
                              f"{pend['file']} "
                              f"({len(stepjson['content'])} chars)]",
                              file=sys.stderr)

        # BUG-209: a `read` with neither a file nor a symbol names nothing
        # to fetch. Dispatching it only produces an ERROR observation the
        # model re-picks ("read (no file) L1-end" three times in a row)
        # until the no-progress lease dies. BUG-012a: the same applies to an
        # inverted range (`start=226, end=223`), which used to be tolerated
        # six times in a row. Reject both before dispatch, as a failed step:
        # the failure cache redirects repeats and the error streak bounds
        # the stall, without spending a live lookup.
        reject = inverted_read_range_error(stepjson)
        if not reject and action == "read" \
                and not str(stepjson.get("file") or "").strip() \
                and not str(stepjson.get("symbol") or "").strip():
            # Name a concrete, copyable example -- a real path from the
            # index when there is one -- instead of only saying what is
            # missing: small models repeat the empty read when the
            # correction stays abstract.
            example = ""
            indexed = getattr(agent.index, "files", None) or []
            if indexed:
                example = (' Example: {"action":"read","file":'
                           + json.dumps(indexed[0])
                           + ',"start":1,"end":100}')
            reject = ("ERROR: `read` needs a `file` (or a `symbol`) to read. "
                      "Pick an exact path from the PROJECT MAP, or use "
                      "`find`/`outline` to locate one first." + example)
        # R1-NEW-D: reject malformed prose/placeholder write paths BEFORE
        # dispatch so a label like "N/A (applies to a.txt, b.txt)" can never
        # be resolved as a nested path and create bogus directories/files.
        _WRITE_PATH_ACTIONS = {
            "write", "append", "move", "delete", "create", "write_file",
            "create_file", "rename",
        }
        malformed_write = ""
        if not reject and action in _WRITE_PATH_ACTIONS:
            malformed_write = malformed_write_path_refusal(
                stepjson.get("file"), verb=action) or ""
            if not malformed_write and action in ("move", "rename"):
                malformed_write = malformed_write_path_refusal(
                    stepjson.get("to"), verb=action) or ""
            if malformed_write:
                malformed_write = malformed_write_correction(
                    agent, stepjson, malformed_write, task)
            elif action not in ("move", "delete", "rename") \
                    and (action in _WRITE_VERB_ALIASES or action == "append"):
                content = stepjson.get("content")
                if not isinstance(content, str) or not content.strip():
                    why = ("its `content` is missing" if content is None
                           else "its `content` is empty"
                           if isinstance(content, str)
                           else f"its `content` is a {type(content).__name__}, "
                                "not file text")
                    malformed_write = malformed_write_correction(
                        agent, stepjson, why, task)
        if malformed_write:
            reject = malformed_write
        if reject:
            obs = reject
            inverted = reject.startswith("ERROR: inverted line")
            missing_file = reject.startswith("ERROR: `read` needs")
            malformed_write_step = bool(malformed_write)
            rejected_why = ("inverted range" if inverted
                            else "no file or symbol given" if missing_file
                            else "malformed write" if malformed_write_step
                            else "malformed path")
            rejected_label = ("(inverted range)" if inverted
                              else "(no file)" if missing_file
                              else "(malformed write)" if malformed_write_step
                              else "(malformed path)")
            seen_failures.setdefault(
                sig, (step, agent.index.generation, agent.fold_count,
                      mutations))
            agent.steps_log.append(
                f"{step}. {action} (rejected: {rejected_why})")
            _rtgt, _rtgts = action_log_mod.step_target(stepjson)
            action_log_mod.record(
                agent.cfg, phase="gather", action=action or "malformed",
                ok=False, target=_rtgt, targets=_rtgts,
                meta={"rejected": True, "reason": rejected_why})
            agent._emit("step", n=step, action=action,
                       detail=rejected_label, obs_chars=len(obs),
                       preview=_step_preview(obs), error=True,
                       **_obs_code_fields(obs))
            messages.append({"role": "assistant",
                             "content": _compact(stepjson)})
            messages.append({"role": "user",
                             "content": f"{obs}\n\n{nudge(step + 1)}"})
            budget = max(0, budget - len(obs))
            agent._fit(messages, gclient)
            malformed_streak += 1
            agent._emit("step_rejected", n=step, reason="malformed")
            if verbose:
                print(f"  [step rejected: `{action}` {rejected_label} -- "
                      f"{rejected_why} ({malformed_streak}/"
                      f"{_MAX_MALFORMED_STEPS})]", file=sys.stderr)
            # This path never dispatches, so the ERROR streak below
            # cannot see it: bound the stall here too.
            if malformed_streak >= _MAX_MALFORMED_STEPS:
                if verbose:
                    print(f"  [gather stopped after {malformed_streak} "
                          "consecutive malformed steps; moving to answer]",
                          file=sys.stderr)
                break
            if note_progress(False):
                break
            continue
        malformed_streak = 0

        detail = (stepjson.get("file") or stepjson.get("pattern")
                  or stepjson.get("symbol") or stepjson.get("command") or "")
        if action == "read":
            detail = (f"{stepjson.get('file') or stepjson.get('symbol') or '(no file)'} "
                      f"L{stepjson.get('start', 1)}-{stepjson.get('end', 'end')}")
        elif action == "move":
            detail = (f"{stepjson.get('file') or '(no file)'} -> "
                      f"{stepjson.get('to') or '(no destination)'}")
        elif action == "run":
            detail = stepjson.get("command", "")
        elif action == "run_test":
            detail = ((stepjson.get("target")
                       or stepjson.get("file") or "(whole suite)")
                      + (f" -k {stepjson.get('filter')}"
                         if stepjson.get("filter") else ""))
        elif action == "browser":
            detail = ((stepjson.get("command") or "")
                      + (f" [{stepjson.get('pattern')}]"
                         if stepjson.get("pattern") else ""))
        elif action == "mcp_call":
            # BUG-1103: the generic file/pattern/symbol fallback is empty
            # for mcp_call; name the server.tool so the step log and the
            # events file can answer "which tool ran at step N".
            detail = (f"{stepjson.get('server') or '(no server)'}."
                      f"{stepjson.get('tool') or '(no tool)'}")
        elif action == "mcp_code":
            snippet = (stepjson.get("code") or "").strip().replace("\n", " ")
            detail = (snippet[:80] + "...") if len(snippet) > 80 else snippet
        elif action == "lsp":
            detail = (f"{stepjson.get('symbol') or 'definition'} "
                      f"{stepjson.get('file') or '(no file)'}")
        agent.steps_log.append(f"{step}. {action} {detail}  ({why})")
        if on_step is not None:
            try:
                on_step(step)
            except Exception:
                pass   # progress reporting must never break the loop
        if verbose:
            print(f"  step {step}: {action} {detail}  ({why[:80]})", file=sys.stderr)

        if action == "done":
            # R1-NEW-02: derive the unread list from the current read ledger
            # at done time (a successful ranged read of a target must satisfy
            # the file-read requirement exactly like a full read).
            agent._unread_files = agent._compute_unread(agent._targets_text)
            missing = list(agent._unread_files)
            at_limit = (not unlimited and step >= step_cap)
            # A `done` salvaged from a reply cut off at the token limit may
            # be a truncation artifact; ask once to confirm.
            if getattr(gclient, "step_truncated", False) \
                    and not done_confirmed and not at_limit:
                done_confirmed = True
                messages.append({"role": "assistant",
                                 "content": _compact(stepjson)})
                messages.append({"role": "user", "content":
                    "[Your previous reply hit the output token limit "
                    "before it finished. If you truly have everything "
                    "you need, say `done` again with 'reasoning' under 5 "
                    "words. Otherwise take ONE more lookup.]"})
                if verbose:
                    print("  (done after a truncated reply; asking once "
                          "to confirm)", file=sys.stderr)
                continue
            if missing and not at_limit and not read_nudged:
                # The task names files never `read`; the answer phase
                # cannot quote unread code. Nudge once per round of
                # progress, then accept `done`.
                listing = "\n".join(f"- {f}" for f in missing[:6])
                read_nudged = True
                messages.append({"role": "assistant", "content": _compact(stepjson)})
                messages.append({"role": "user", "content":
                    "Your task will change these files, but you have not "
                    "`read` them yet:\n" + listing + "\n"
                    "Edits must quote a file's text exactly, so you cannot "
                    "write them blind. `read` each one above (start at line "
                    "1; the reply tells you how many lines it has), then "
                    "say done."})
                if verbose:
                    print("  (files the task needs were never read; asking "
                          "it to read them before answering)", file=sys.stderr)
                continue
            if not did_read and not at_limit and not read_nudged:
                # Grep output is trimmed, so edits cannot anchor on it.
                read_nudged = True
                messages.append({"role": "assistant", "content": _compact(stepjson)})
                messages.append({"role": "user", "content":
                    "You have not read any source yet, only located it. Edits "
                    "must quote the file exactly, and grep output is trimmed. "
                    "`read` the lines you intend to change, then say done."})
                if verbose:
                    print("  (no source read yet; asking it to read before "
                          "answering)", file=sys.stderr)
                continue
            # Before accepting `done`, make sure every
            # requirement has at least LOCATED/READ evidence. The cheapest
            # action is deterministic: read a located anchor, else grep a
            # specific requirement term. One assist per requirement. The
            # gate is for multi-requirement tasks; a single clause already
            # has the read nudge / prefetch path and must not turn an
            # opt-out into a surprise lookup.
            if (not at_limit and budget > 0 and agent.requirements
                    and len(agent.requirements) >= 2):
                req = agent.requirements.next_unmet()
                idx = (agent.requirements.items.index(req)
                       if req is not None else -1)
                if req is not None and idx not in req_assists:
                    messages.append({"role": "assistant",
                                     "content": _compact(stepjson)})
                    messages.append({"role": "user", "content":
                        agent.requirements.prompt(req)
                        + "\n[Harness: taking the cheapest lookup for it "
                          "now.]"})
                    if _requirement_assist():
                        if verbose:
                            print("  " + _localized(
                                "loop.gather.requirement_located_note",
                                "(task requirement was only located, not "
                                "read yet; fetching the matching source "
                                "automatically before answering)"),
                                file=sys.stderr)
                        continue
            break

        if action == "question":
            obs = agent._ask_user(str(stepjson.get("content") or ""),
                                 questions)
            questions += 1
            messages.append({"role": "assistant",
                             "content": _compact(stepjson)})
            messages.append({"role": "user",
                             "content": f"RESULT:\n{obs}\n\n{nudge(step + 1)}"})
            agent.steps_log[-1] += "  [asked the user]"
            if note_progress(False):
                break
            continue

        recent_steps.append(_oscillation_key(stepjson))
        if len(recent_steps) > _OSCILLATION_WINDOW:
            del recent_steps[:-_OSCILLATION_WINDOW]
        osc_period = _detect_oscillation(recent_steps)
        if osc_period and recover_on:
            cycle = " -> ".join(
                f"{a}({t})" if t else a
                for a, t in recent_steps[-osc_period:])
            if recover_on and recoveries["oscillation"] < 1:
                recoveries["oscillation"] += 1
                note = (f"[STUCK: you are oscillating in a period-"
                        f"{osc_period} loop ({cycle}); alternating "
                        "between the same steps cannot add new "
                        "information. Do something DIFFERENT now: a "
                        "different file or symbol, `find`/`grep` for "
                        "what you are missing, or `done` if you already "
                        "have what you need.]")
                messages.append({"role": "assistant",
                                 "content": _compact(stepjson)})
                messages.append({"role": "user",
                                 "content": f"{note}\n\n{nudge(step + 1)}"})
                if agent.requirements and _requirement_assist(tail=True):
                    if verbose:
                        print("  [recovery: harness fetched the cheapest "
                              "lookup for the oldest unmet requirement]",
                              file=sys.stderr)
                recent_steps.clear()
                repeated, last_sig = 0, None
                agent._emit("recovery", signal="oscillation",
                           period=osc_period, step=step)
                if verbose:
                    print(f"  [recovery: period-{osc_period} oscillation "
                          f"({cycle}); asking for a different move]",
                          file=sys.stderr)
                agent._fit(messages, gclient)
                if note_progress(False):
                    break
                continue
            if verbose:
                print(f"  [gather stopped: period-{osc_period} "
                      f"oscillation ({cycle}); moving to answer]",
                      file=sys.stderr)
            break

        if repeated >= _MAX_REPEATED_STEPS:
            if recover_on and recoveries["repeat"] < 1:
                recoveries["repeat"] += 1
                note = (f"[STUCK: you have sent the identical `{action}` "
                        f"step {repeated} times; its result cannot change. "
                        "Do something DIFFERENT now: a different file or "
                        "range, `find`/`grep` for what you are missing, or "
                        "`done` if you already have what you need.]")
                messages.append({"role": "assistant",
                                 "content": _compact(stepjson)})
                messages.append({"role": "user",
                                 "content": f"{note}\n\n{nudge(step + 1)}"})
                # A prompt-only redirect left small models repeating the
                # same step until the lease ran out (BUG-208). Take the
                # deterministic requirement assist NOW: its observation
                # rides with this user turn and moves the oldest unmet
                # clause forward, so the next turn has new evidence to
                # act on instead of the same empty choice.
                if agent.requirements and _requirement_assist(tail=True):
                    if verbose:
                        print("  [recovery: harness fetched the cheapest "
                              "lookup for the oldest unmet requirement]",
                              file=sys.stderr)
                repeated, last_sig = 0, None
                agent._emit("recovery", signal="repeat", step=step)
                if verbose:
                    print(f"  [recovery: the same `{action}` step was "
                          f"repeated; asking for a different move]",
                          file=sys.stderr)
                agent._fit(messages, gclient)
                if note_progress(False):
                    break
                continue
            if verbose:
                print(f"  [gather stopped: the model repeated the same "
                      f"`{action}` step {repeated} times; moving to "
                      f"answer]", file=sys.stderr)
            break

        # Suppress an identical read-only step outright after the first
        # repeat: its result cannot change, and a small model meeting an
        # unchanged action space re-picks it until the lease dies
        # (BUG-208's five identical reads). Mutating steps stay
        # dispatchable -- a re-run after a change is legitimate work.
        dedup_step = (is_repeat and action not in _MUTATING
                      and sig not in seen_failures)
        earlier = ran.get(sig) if action in _CACHEABLE_ACTIONS else None
        if earlier is None and adaptive_on and action not in _MUTATING:
            _afp = normalize_action_fingerprint(stepjson)
            earlier = seen_action_fps.get(_afp)
            action_fp_history.append(_afp)
        elif adaptive_on:
            action_fp_history.append(normalize_action_fingerprint(stepjson))
        if earlier is not None and (earlier[1] != agent.index.generation
                                    or earlier[2] != agent.fold_count
                                    or earlier[3] != mutations):
            earlier = None       # the world or the conversation changed
        failed_earlier = (seen_failures.get(sig)
                          if action not in _MUTATING else None)
        if failed_earlier is not None and (
                failed_earlier[1] != agent.index.generation
                or failed_earlier[2] != agent.fold_count
                or failed_earlier[3] != mutations):
            # A mutation may have created the missing file or fixed the
            # cause: the same step is legitimate work again.
            failed_earlier = None
        if failed_earlier is not None:
            # BUG-012a: the repeat guard below resets its counter after one
            # recovery prompt, so an identical FAILED read could run six
            # times. Bound the failed repeats themselves.
            failed_tries = failed_repeats.get(sig, 0) + 1
            failed_repeats[sig] = failed_tries
            if _failed_repeat_should_stop(failed_tries):
                if verbose:
                    print(f"  [gather stopped: the same `{action}` step "
                          f"already failed and was repeated {failed_tries} "
                          "times; moving to answer]", file=sys.stderr)
                break
        if dedup_step:
            # Identical to the previous (read-only) step: skip the dispatch.
            obs = (f"[This exact `{action}` step already ran and its "
                   "result is above. Repeating it cannot add information "
                   "-- choose a different query/path or say done.]")
        elif earlier is not None:
            # The same read-only query ran earlier (not just one step ago)
            # and nothing changed since: point at it instead of paying for
            # the same observation twice.
            obs = (f"[This exact `{action}` already ran at step "
                   f"{earlier[0]} and nothing changed since; its result is "
                   "earlier in this conversation. Use it, or choose a "
                   "different query.]")
            agent._emit("cached_step", action=action, first=earlier[0])
        elif failed_earlier is not None:
            # BUG-320: the same step already FAILED and nothing changed
            # since -- dispatching it again can only repeat the error.
            obs = (f"[This exact `{action}` step already failed at step "
                   f"{failed_earlier[0]} and nothing changed since. "
                   "Repeating it cannot succeed -- check the path/range "
                   "against the PROJECT MAP, choose a different query, "
                   "or say done.]")
            agent._emit("cached_failure", action=action,
                       first=failed_earlier[0])
        else:
            _dtgt, _dtgts = action_log_mod.step_target(stepjson)
            _log_action = "delegate" if action == "task" else action
            _dispatch_pending = action_log_mod.begin(
                agent.cfg, phase="gather", action=_log_action,
                target=_dtgt, targets=_dtgts,
                meta={"test_like": bool(action in ("run_test", "test", "pytest",
                                                   "repro", "test_repro"))})
            _old_parent = getattr(agent.cfg, "_action_parent_action_id", None)
            _set_parent = bool(action == "task" and _dispatch_pending.action_id)
            if _set_parent:
                try:
                    agent.cfg._action_parent_action_id = _dispatch_pending.action_id
                except Exception:
                    _set_parent = False
            try:
                try:
                    hk = agent._hook("pre_tool", action=action,
                                    args={k: v for k, v in stepjson.items()
                                          if v not in ("", 0, None)
                                          and k != "reasoning"})
                    if not hk.denied and action in ("run", "run_test"):
                        # ARCH-19: `run_test` runs the same pre_run/post_run hooks
                        # as `run` (a test subprocess is a command execution).
                        hk = agent._hook("pre_run", command=str(
                            stepjson.get("command", "")))
                    cap_refusal = _explicit_capability_refusal(
                        agent.cfg, _capability_action(stepjson))
                    if hk.denied:
                        obs = (f"ERROR: `{action}` was blocked by a pre_tool "
                               f"hook: {hk.message}")
                    elif cap_refusal:
                        obs = cap_refusal
                    else:
                        staged_obs = _stage_review_or_dry_run_mutation(
                            agent, action, stepjson)
                        if staged_obs is not None:
                            obs = staged_obs
                        elif (action in _MUTATING
                              and hasattr(agent, "_attempt_is_current")
                              and not agent._attempt_is_current()):
                            obs = (f"ERROR: `{action}` refused -- stale or cancelled "
                                   "attempt fence.")
                        else:
                            obs = _svc.dispatch(agent.index, agent.cfg, stepjson,
                                           client=agent.client)
                        post = agent._hook("post_run"
                                           if action in ("run", "run_test")
                                           else "post_tool", action=action,
                                           ok=not obs.startswith(("ERROR", "NOT WRITTEN")))
                        if post.context and not obs.startswith(("ERROR", "NOT WRITTEN")):
                            obs += f"\n[hook output: {post.context}]"
                    if (action in ("run", "run_test", "screenshot", "browser")
                            and not obs.startswith("ERROR")):
                        agent.live_evidence_ok = True
                        agent.live_evidence_kinds.add(action)
                except Exception as e:
                    # A tool failure becomes an ERROR observation, not a crash.
                    print(f"  [{action} tool failed: "
                          f"{type(e).__name__}: {e}]", file=sys.stderr)
                    obs = (f"ERROR: {action} failed "
                           f"({type(e).__name__}): {str(e)[:200]}")
            finally:
                if _set_parent:
                    try:
                        if _old_parent is None:
                            delattr(agent.cfg, "_action_parent_action_id")
                        else:
                            agent.cfg._action_parent_action_id = _old_parent
                    except Exception:
                        pass
            # Output from outside the project's own text is fenced as
            # data, control characters are stripped, and instruction-like
            # wording is flagged (small models are suggestible).
            obs = safety.frame(action, obs, agent.cfg)
            obs = agent._cap_observation(action, obs)
            _ok_dispatch = not str(obs or "").startswith(("ERROR", "NOT WRITTEN"))
            _dm = {"truncated": bool(getattr(gclient, "step_truncated", False))}
            if str(obs or "").startswith("STAGED for Diff Review") \
                    or bool(getattr(agent.cfg, "_dry_run_mode", False)):
                _dm["dry_run"] = True
            _cmd_low = str(stepjson.get("command") or "").lower()
            if action in ("run_test", "test", "pytest", "repro",
                          "test_repro") or (
                              action == "run" and any(
                                  tok in _cmd_low
                                  for tok in ("pytest", "unittest", "npm test",
                                              "cargo test", "go test", "vitest",
                                              "jest", "test_"))):
                _dm["test_like"] = True
            _dispatch_pending.finish(ok=_ok_dispatch, meta=_dm)
            if action == "generate_image" and not obs.startswith("ERROR"):
                note_generated_image(agent, obs)
            if read_page_cut and read_total and not obs.startswith("ERROR"):
                obs += (f"\n[This file has {read_total} lines total; this "
                        f"read showed lines {stepjson.get('start')}-"
                        f"{stepjson.get('end')}. Use "
                        f"next_start={int(stepjson.get('end') or 0) + 1} "
                        f"for the rest.]")
            if action in _CACHEABLE_ACTIONS and not obs.startswith("ERROR"):
                ran[sig] = (step, agent.index.generation, agent.fold_count,
                            mutations)
                if adaptive_on:
                    seen_action_fps[normalize_action_fingerprint(stepjson)] = (
                        step, agent.index.generation, agent.fold_count, mutations)
            if action not in _MUTATING and obs.startswith("ERROR"):
                seen_failures.setdefault(
                    sig, (step, agent.index.generation, agent.fold_count,
                          mutations))
            if action in _MUTATING and not obs.startswith((
                    "ERROR", "NOT WRITTEN", "STAGED for Diff Review")):
                mutations += 1
                if action in ("move", "rename") and hasattr(agent, "invalidate_files"):
                    agent.invalidate_files(
                        str(stepjson.get("file") or ""),
                        str(stepjson.get("to") or ""),
                        reason=action,
                    )
                    if cm_v2 is not None:
                        cm_v2.invalidate_diagnostics(
                            path=str(stepjson.get("file") or ""), reason=action
                        )
                        cm_v2.invalidate_diagnostics(
                            path=str(stepjson.get("to") or ""), reason=action
                        )
                elif action in ("write", "append", "delete") and hasattr(agent, "invalidate_files"):
                    agent.invalidate_files(str(stepjson.get("file") or ""), reason=action)
                    if cm_v2 is not None:
                        cm_v2.invalidate_diagnostics(
                            path=str(stepjson.get("file") or ""), reason=action
                        )
                elif action in ("run", "run_test"):
                    if hasattr(agent, "validate_read_spans"):
                        agent.validate_read_spans()
                    if hasattr(agent, "valid_active_diagnostics"):
                        agent.valid_active_diagnostics()
                if action in ("write", "append", "move", "rename", "delete",
                              "create", "write_file", "create_file"):
                    try:
                        from .answer import (task_requests_cli_behavior,
                                             cli_target_files,
                                             validate_requested_cli_behavior)
                        if task_requests_cli_behavior(task):
                            changed = [str(stepjson.get(k) or "")
                                       for k in ("file", "to")]
                            changed = [fileio.normalise_rel(x)
                                       for x in changed if str(x).strip()]
                            if cli_target_files(agent.index.root, task,
                                                changed):
                                cli_fail = validate_requested_cli_behavior(
                                    agent.index.root, task, changed,
                                    cfg=agent.cfg)
                                if cli_fail:
                                    obs += (
                                        "\n[HARNESS CLI BEHAVIOR CHECK "
                                        "FAILED -- concrete failure feeds "
                                        "repair:\n"
                                        + "\n".join(f"- {f}: {m}"
                                                    for f, m in cli_fail[:3])
                                        + "\nFix the CLI and re-check it "
                                          "before `done`.]")
                    except Exception:
                        pass
        # The cut almost always lands inside 'reasoning'; tell the model
        # so it stops writing essays.
        if getattr(gclient, "step_truncated", False):
            obs += ("\n[Note: your previous reply hit the output token "
                    "limit before finishing its reasoning. Keep 'reasoning' "
                    "under 10 words -- long ones get cut off and wasted.]")
            # If the cut landed inside `content` of a write step, give the
            # chunk size that fits one message (dispatch() refuses the
            # oversized write).
            if action in ("write", "append") and \
                    len((stepjson.get("content") or "").splitlines()) > \
                    max(1, int(getattr(agent.cfg, "max_write_lines", 0) or 0)):
                _budget = max(1, int(getattr(agent.cfg, "max_write_lines", 0)
                                      or 0))
                obs += (f"\n[Your `{action}` was CUT OFF mid-content by the "
                        "reply's output budget -- it was NOT applied. The "
                        "per-step limit is "
                        f"{_budget} lines / "
                        f"{int(getattr(agent.cfg, 'max_write_chars', 200_000) or 200_000):,} "
                        "chars. The harness can join a continuation suffix; "
                        "never minify the code to fit.]")
        duplicate_read = False
        read_delta = None
        step_progress = False
        if action in ("read", "context") and not obs.startswith("ERROR"):
            # Tokenizer-aware hard budget (cfg.max_read_tokens) applied
            # BEFORE the source is displayed and before the ledger sees
            # it: a clipped read has its header rewritten to the range
            # that was actually delivered, so the span recorded below
            # credits only the lines the model was shown.
            obs = agent._clip_read_to_token_budget(obs)
            # A read is progress only when it shows lines not already in the
            # span ledger; an exact duplicate is replaced by a compact note
            # so the model does not lock onto one range.
            m = _READ_HEAD_RX.match(obs)
            if m:
                header_rel = m.group(1).strip()
                canonical_rel = (agent.index.resolve_file(header_rel)
                                 or header_rel)
                key = _norm_key(canonical_rel)
                s_, e_ = int(m.group(2)), int(m.group(3))
                prior = list(spans.get(key, []))
                new_lines = _read_has_new_lines(obs, prior)
                step_progress = new_lines
                read_delta = _delta_len(obs, prior)
                duplicate_read = (action == "read" and not new_lines)
                spans.setdefault(key, []).append((s_, e_))
                if hasattr(agent, "bind_read_span_meta"):
                    agent.bind_read_span_meta(canonical_rel)
                # Also credit the requested path alias so `_compute_unread`
                # and requirement matching agree on ./ or resolved spellings.
                raw_req = str(stepjson.get("file") or "").strip()
                if raw_req and not str(stepjson.get("symbol") or "").strip():
                    req_rel = (agent.index.resolve_file(raw_req)
                               or fileio.normalise_rel(raw_req))
                    req_key = _norm_key(req_rel) if req_rel else ""
                    if req_key and req_key != key:
                        spans.setdefault(req_key, []).append((s_, e_))
                        if hasattr(agent, "bind_read_span_meta"):
                            agent.bind_read_span_meta(req_rel)
                if agent.requirements:
                    agent.requirements.observe_read(
                        canonical_rel, s_, e_, obs, agent.index)
                if duplicate_read:
                    obs = (f"{header_rel} lines {s_}-{e_}: "
                           "[already read; this range contains no new "
                           "source. Do not repeat it -- choose `done` or "
                           "a different file/range.]")
            elif action == "read" and not str(
                    stepjson.get("symbol") or "").strip():
                # B9 fallback: a whole-file read that still came back as a
                # SKELETON view is a SUCCESSFUL read of that file. Credit its
                # range to the ledger so a later edit is never rejected as
                # "this file was never read", and count it as one progress
                # step instead of re-reading the same file to the lease.
                skel = skeleton_read_range(obs)
                if skel:
                    raw = str(stepjson.get("file") or "").strip()
                    rel = (agent.index.resolve_file(raw)
                           or fileio.normalise_rel(raw))
                    if rel:
                        key = _norm_key(rel)
                        s_, e_ = skel
                        spans.setdefault(key, []).append((s_, e_))
                        if hasattr(agent, "bind_read_span_meta"):
                            agent.bind_read_span_meta(rel)
                        step_progress = True
                        if agent.requirements:
                            agent.requirements.observe_read(
                                rel, s_, e_, obs, agent.index)
            if action == "read" and m is None \
                    and not skeleton_read_range(obs):
                # R1-NEW-02 fallback: a successful ranged read whose
                # observation shape did not match the numbered-header regex
                # (e.g. wrapper/context prefix) still counts as real source
                # evidence for its requested file/range; never leave the
                # target "unread" or force a repeated read loop.
                raw = str(stepjson.get("file") or "").strip()
                if raw and not obs.startswith(("[This exact", "[already read")):
                    rel = (agent.index.resolve_file(raw)
                           or fileio.normalise_rel(raw))
                    if rel:
                        key = _norm_key(rel)
                        s_ = max(1, _as_step_int(stepjson.get("start", 1), 1))
                        e_ = _as_step_int(stepjson.get("end", 0), 0) \
                            or _step_file_line_count(agent, rel) or s_
                        if e_ >= s_:
                            spans.setdefault(key, []).append((s_, e_))
                            if hasattr(agent, "bind_read_span_meta"):
                                agent.bind_read_span_meta(rel)
                            step_progress = True
                            if agent.requirements:
                                agent.requirements.observe_read(
                                    rel, s_, e_, obs, agent.index)
            if not duplicate_read:
                did_read = True
                # Path-scoped rules ride the OBSERVATION TAIL only, never
                # the system prompt: mid-gather prompt edits would break
                # the byte-stable prefix the server cache pins.
                _read_rel_for_links = ""
                if m:
                    obs += agent._scoped_rules(header_rel)
                    _read_rel_for_links = canonical_rel
                elif action == "context":
                    rel = str(stepjson.get("file") or "").strip()
                    if not rel:
                        fm = _FILE_CTX_RX.search(obs)
                        rel = fm.group(1) if fm else ""
                    if rel:
                        obs += agent._scoped_rules(rel)
                        _read_rel_for_links = agent.index.resolve_file(rel) or rel
                if (
                    _read_rel_for_links
                    and bool(getattr(agent.cfg, "retrieval_dep_links", False))
                    and _norm_key(_read_rel_for_links) not in shown_dep_links
                ):
                    shown_dep_links.add(_norm_key(_read_rel_for_links))
                    _dyn_links = _gather_dep_links(
                        agent, [_read_rel_for_links], max_per_file=5, max_total=5
                    )
                    _unread_links = [
                        f"{d['file']} ({d.get('relation') or 'related'})"
                        for d in _dyn_links
                        if d.get("file") and not spans.get(_norm_key(str(d["file"])))
                    ]
                    if _unread_links:
                        obs += (
                            f"\n[related files for {_read_rel_for_links}: "
                            + ", ".join(_unread_links)
                            + "]"
                        )
            _before_unread = set(agent._unread_files or ())
            agent._unread_files = agent._compute_unread(agent._targets_text)
            # Re-arm the one-shot "read your targets" nudge only when this
            # read actually cleared an unread target (not on duplicate /
            # unrelated reads, which caused repeated read loops).
            if _before_unread and len(agent._unread_files) < len(_before_unread):
                read_nudged = False
            elif not _before_unread:
                read_nudged = False
        # Progress also means a lookup step RESOLVED a symbol the ledger
        # has never seen: naming a definition is information the answer
        # phase could not derive from an earlier turn.
        sym = str(stepjson.get("symbol") or "").strip().lower()
        if (sym and action in ("read", "context")
                and not obs.startswith("ERROR")
                and sym not in resolved_symbols):
            resolved_symbols.add(sym)
            step_progress = True
        if action == "api" and not obs.startswith("ERROR"):
            # Exact public signatures are new evidence even though no
            # project file/line range was read.
            step_progress = True
        if obs.startswith("STAGED for Diff Review"):
            step_progress = True
        # An ERROR or unwritten dry-run external write is navigation/dry-run
        # feedback, not source or an applied mutation.
        if obs.startswith("ERROR") or obs.startswith("NOT WRITTEN"):
            is_unwritten_dry = obs.startswith("NOT WRITTEN")
            error_streak += 1
            duplicate_reads = 0      # an error is not a read
            arg = (stepjson.get("file") or stepjson.get("pattern")
                   or stepjson.get("symbol") or stepjson.get("command") or "")
            arg = arg if isinstance(arg, str) else str(arg)
            if not is_unwritten_dry:
                agent._record_failed_hypothesis(
                    f"{action} {arg}".strip(), obs)
                if cm_v2 is not None:
                    try:
                        _ws_rev = (
                            agent.current_workspace_revision()
                            if hasattr(agent, "current_workspace_revision")
                            else None
                        )
                        cm_v2.record_diagnostic(
                            obs,
                            path=str(stepjson.get("file") or stepjson.get("target") or ""),
                            workspace_revision=_ws_rev,
                        )
                    except Exception:
                        pass
            item = f"--- {action} {arg} {'not written' if is_unwritten_dry else 'failed'}: {obs[:160]}"
            gathered.append(item)
            extra_step = {"dry_run": True} if is_unwritten_dry else {}
            agent._emit("step", n=step, action=action,
                       detail=arg[:120], obs_chars=len(obs),
                       preview=_step_preview(obs), error=True, **extra_step,
                       **_obs_code_fields(obs))
            messages.append({"role": "assistant", "content": _compact(stepjson)})
            messages.append({"role": "user",
                             "content": f"{obs}\n\n{nudge(step + 1)}"})
            # Charge errors too, so a model repeating one failing step
            # cannot loop forever at max_steps = 0.
            budget = max(0, budget - len(obs))
            agent._fit(messages, gclient)
            if error_streak >= _MAX_CONSECUTIVE_ERRORS:
                if recover_on and recoveries["errors"] < 1 and budget > 0:
                    recoveries["errors"] += 1
                    _append_message_text(
                        messages[-1],
                        f"\n\n[STUCK: your last {error_streak} actions "
                        "all failed. Re-read the PROJECT MAP for exact "
                        "paths and line ranges; use `find` or `outline` "
                        "to get a valid file name before `read`; never "
                        "invent a range.]",
                    )
                    error_streak = 0
                    agent._emit("recovery", signal="errors", step=step)
                    if verbose:
                        print("  [recovery: several failed steps in a row; "
                              "pointing the model back at the map]",
                              file=sys.stderr)
                    continue
                if verbose:
                    print(f"  [gather stopped after {error_streak} "
                          f"consecutive failed steps; moving to answer]",
                          file=sys.stderr)
                break
            if budget <= 0:
                _explain_gather_budget_once()
                break
            if note_progress(False):      # an ERROR showed no new source
                break
            continue
        error_streak = 0
        if agent.requirements:
            if action in ("write", "append", "move", "delete", "rename",
                          "rename_symbol"):
                target = (stepjson.get("file") or stepjson.get("to") or "")
                agent.requirements.observe_patch(str(target), obs)
            elif action not in ("read", "context"):
                agent.requirements.observe_search(
                    action, stepjson, obs, agent.index)
        # Reads are charged by new lines only (the eviction pass at the
        # end dedups the conversation).
        if read_delta is not None:
            if read_delta > budget:
                obs = ((obs[:budget] if budget > 0 else "") +
                       "\n[truncated: context budget reached]")
                budget = 0
                _explain_gather_budget_once()
                # BUG-309: the span ledger already credited the header's
                # range; the cut just removed lines the model never saw.
                # Shrink the entry to the delivered lines so a later read
                # of them is not a false "already read" duplicate.
                seq = spans.get(key)
                if seq:
                    end_ = _delivered_end(obs, s_)
                    if end_ >= s_:
                        seq[-1] = (s_, end_)
                    else:
                        seq.pop()
            else:
                budget = max(0, budget - read_delta)
        else:
            if len(obs) > budget:
                obs = ((obs[:budget] if budget > 0 else "") +
                       "\n[truncated: context budget reached]")
                budget = 0
                _explain_gather_budget_once()
            else:
                budget = max(0, budget - len(obs))

        if duplicate_read:
            duplicate_reads += 1
            if duplicate_reads >= _MAX_DUPLICATE_READS:
                if recover_on and recoveries["dup"] < 1:
                    recoveries["dup"] += 1
                    duplicate_reads = 0
                    obs += ("\n[STUCK: you keep re-reading lines you "
                            "already have. They are above in this "
                            "conversation. Read a DIFFERENT range or "
                            "file, or say `done`.]")
                    agent._emit("recovery", signal="duplicate_reads",
                               step=step)
                    if verbose:
                        print("  [recovery: repeated reads without new "
                              "source; asking for a new range]",
                              file=sys.stderr)
                else:
                    if verbose:
                        print("  [gather stopped: the model repeated the "
                              "same read without new source; moving to "
                              "answer]", file=sys.stderr)
                    break
        else:
            duplicate_reads = 0

        arg = (stepjson.get("file") or stepjson.get("pattern")
               or stepjson.get("symbol") or stepjson.get("command"))
        arg = arg if isinstance(arg, str) else ("" if arg is None else str(arg))
        if action == "outline":
            # Outlines are navigation only; keep them out of the answer prompt.
            item = (f"--- outline {arg} (used for navigation; "
                    f"{len(agent.index.in_file(agent.index.resolve_file(arg) or ''))} units)")
        else:
            item = f"--- {action} {arg}\n{obs}"
        if not duplicate_read:
            gathered.append(item)

        if action in ("read", "context") and not duplicate_read:
            # Content-address what the model was ACTUALLY shown: the obs
            # here has survived the token clip, the char-budget cut and
            # any scoped-rule note, so the span records the delivered
            # lines, not the requested ones.
            agent._record_evidence(obs, step)
        if cm_v2 is not None and (
            action in ("run", "run_test", "diagnose")
            or re.search(r"\b(?:FAILED|ERROR|Traceback|AssertionError)\b", obs)
        ):
            try:
                _ws_rev = (
                    agent.current_workspace_revision()
                    if hasattr(agent, "current_workspace_revision")
                    else None
                )
                _diag_path = str(stepjson.get("file") or stepjson.get("target") or "")
                cm_v2.record_diagnostic(
                    obs, path=_diag_path, workspace_revision=_ws_rev
                )
            except Exception:
                pass
        step_extra = ({"staged": True, "dry_run": True}
                      if obs.startswith("STAGED for Diff Review") else {})
        agent._emit("step", n=step, action=action,
                   detail=str(detail)[:120], obs_chars=len(obs),
                   preview=_step_preview(obs), duplicate=duplicate_read,
                   **step_extra, **_obs_code_fields(obs))
        messages.append({"role": "assistant", "content": _compact(stepjson)})
        messages.append({"role": "user",
                         "content": f"RESULT:\n{obs}\n\n{nudge(step + 1)}"})
        sac_step_update(agent, stepjson, obs)

        # The live conversation can outgrow the server's window even when
        # the char budget has room (some servers reject the request,
        # others silently drop the middle of the prompt): fold the older
        # band ONCE (see fold.py) instead of trimming turn by turn.
        agent._fit(messages, gclient)

        if budget <= 0:
            _explain_gather_budget_once()
            break

        if note_progress(step_progress):
            break

    # A stall exit on a multi-requirement task still gets one
    # deterministic requirement lookup while budget remains. It is appended
    # at the tail, never rewriting a cached prefix, and costs no model call.
    if (budget > 0 and agent.requirements
            and len(agent.requirements) >= 2):
        req = agent.requirements.next_unmet()
        if req is not None:
            idx = agent.requirements.items.index(req)
            if idx not in req_assists:
                harness_note(agent.requirements.prompt(req)
                             + "\n[Harness: one final deterministic "
                               "lookup for it.]")
                if _requirement_assist(tail=True):
                    if verbose:
                        print("  [gather stalled; the harness fetched "
                              "the oldest unmet requirement]",
                              file=sys.stderr)

    # P6 (A4.2): one bounded post-gather prefetch when named targets are
    # still unread or no ranked top-3 file was read.
    if getattr(agent.cfg, "prefetch_targets", 0):
        did_read = agent._post_gather_prefetch(
            task, messages, gathered, spans, nudge, verbose) or did_read
    if cm_v2 is not None and cm_v2._diagnostic_store.refs:
        try:
            _ws_rev = (
                agent.current_workspace_revision()
                if hasattr(agent, "current_workspace_revision")
                else None
            )
            agent._rehydrated_diagnostics = cm_v2.rehydrate_diagnostics(
                root=root, current_workspace_revision=_ws_rev
            )
        except Exception:
            pass

    agent.read_any = did_read
    # Rewrite the SOURCE items down to the lines each read was first to
    # show, so the answer phase sees every line once. The live
    # conversation is NOT rewritten: it is only needed for answer
    # continuation, which wants the cached prefix untouched.
    new_items = _evict_duplicate_reads([], gathered, spans)
    digest = agent._read_digest(spans)
    if digest:
        new_items = new_items + [digest]
    # Pinned source is part of the SELECTED context, not a lookup result:
    # keep it first so every downstream packer sees it before automatic
    # evidence and can never drop it.
    if agent.pinned_context:
        new_items = [agent.pinned_context] + new_items
    if conv_ctx:
        # Include bounded conversation continuity in `gathered_source` so a
        # rebuilt answer (`answer_rebuild`) sees it too; `answer_continue`
        # ignores `gathered_source` and reuses `agent._messages`, so there is
        # zero duplication.
        new_items = [conv_ctx] + new_items
    agent.gathered_source = "\n\n".join(new_items)
    if adaptive_on:
        agent._last_strategy_signals = {
            "evidence_fp": normalize_evidence_fingerprint(agent.evidence),
            "action_fp_count": len(action_fp_history),
            "action_cycle": detect_cycle_period(action_fp_history),
            "recoveries": dict(recoveries),
            "malformed_streak": malformed_streak,
        }
    agent._emit("gather_done", steps=step, files_read=len(spans),
               folds=agent.fold_count, lossy=agent._lossy,
               gathered_chars=len(agent.gathered_source))
    # The live conversation after user0 (tool steps + results). Hashing it
    # lets the report show whether folding/eviction changed the request
    # without retaining a single line of its content.
    try:
        history = messages[2:] if len(messages) > 2 else []
        if history:
            prompt_inspect_mod.note_section(
                "gather:history",
                json.dumps(history, ensure_ascii=False, default=str),
                disposition=("truncated"
                             if (agent._lossy or agent.fold_count) else "kept"),
                reason=(f"messages={len(history)}; folds={agent.fold_count}; "
                        f"lossy={agent._lossy}"))
        else:
            prompt_inspect_mod.note_disabled(
                "gather:history", "no lookup turns")
    except Exception:
        pass
    agent._prompt_finish()
    agent._prompt_rest()
    return "\n\n".join(new_items)

def read_digest(agent, spans: dict) -> str:
    """One line per file read during gather: the merged line ranges and
    the definitions they cover. A cheap durable record of the lookups,
    appended to the gathered source, so the answer phase keeps the map
    even when eviction has dropped the original RESULT turns."""
    lines = []
    for key in sorted(spans):
        folded = _fold_spans(spans[key])
        ranges = ", ".join(f"{a}-{b}" for a, b in folded[:8])
        if len(folded) > 8:
            ranges += ", ..."
        rel = agent.index.resolve_file(key) or key
        names = []
        for c in agent.index.in_file(rel):
            if c.kind in ("module", "reference") \
                    or c.qualname in ("module", "__trailing__"):
                continue
            if any(c.start <= b and a <= (c.scope_end or c.end)
                   for a, b in folded):
                names.append(c.qualname)
        line = f"- {rel} lines {ranges}"
        if names:
            shown = ", ".join(names[:6])
            if len(names) > 6:
                shown += f", +{len(names) - 6} more"
            line += f" ({shown})"
        lines.append(line)
    if not lines:
        return ""
    return ("--- digest (files read during gather)\n"
            + "\n".join(lines))[:2000]

# ------------------------------------------------------ coverage bookkeeping
def file_token_match(r: str, w: str) -> bool:
    """True when the normalised task token `w` names the normalised index
    path `r`: exactly, or as the path's trailing segment (a bare `app.py`
    naming `web/app.py`). The REVERSE was the reported misread: a task
    naming `web/app.py` also matched a root `app.py`, so an unrelated
    same-named file was forced-read and the "not yet read" nudge never
    cleared after the real target was read in full.
    """
    return r == w or r.endswith("/" + w)

def task_file_targets(agent, task: str) -> set[str]:
    """Normalised paths mentioned in the task text. Only tokens containing
    a slash or a dot-extension count, so prose words are ignored."""
    out = set()
    for t in _FILE_TOKEN_RX.findall(task or ""):
        if "/" in t or _FILE_EXT_RX.search(t):
            out.add(_norm_key(t))
    return out

def compute_unread(agent, task: str) -> list[str]:
    """Files the task names but no successful `read` covered, as entries
    like "prep/sentences.js (not yet read -- it has 222 lines, use start=1
    end=222)". Any successful read of a file counts as coverage; grep hits
    and ERROR lines do not."""
    wanted = agent._task_file_targets(task)
    if not wanted:
        return []
    # Never nudge the model to "read files your task will change" when the task
    # explicitly forbids editing that file (e.g. "Never edit test_calc.py").
    try:
        from ..verify import deny_paths_from_task
        denied = [_norm_key(d) for d in (deny_paths_from_task(task or "") or ())]
    except Exception:
        denied = []
    matched: dict[str, str] = {}          # normalised rel -> canonical rel
    for rel in agent.index.files:
        r = _norm_key(rel)
        for w in wanted:
            if file_token_match(r, w):
                matched[r] = rel
    if not matched:
        return []
    # When the task names at least one editable target alongside explicitly
    # forbidden files ("Fix calc.py; never edit test_calc.py"), drop the
    # forbidden files from unread must-reads so gather doesn't tell the model
    # it "will change" a forbidden file. Preserve legacy fallback when the task
    # only mentions a forbidden file with no other file targets.
    if denied:
        non_denied = {
            r: rel for r, rel in matched.items()
            if not any(file_token_match(r, d) for d in denied)
        }
        if non_denied:
            matched = non_denied
    missing = []
    for low, rel in sorted(matched.items()):
        if agent._read_spans.get(low):
            continue
        try:
            lines = fileio.read_lines(agent.index.root / rel)
            if lines and lines[-1] == "" and len(lines) > 1:
                lines = lines[:-1]   # same convention as tool_read
            if not lines or lines == [""]:
                continue             # an empty file needs no read
            n = max(1, len(lines))
        except OSError:
            n = 0
        hint = f"it has {n} lines, use start=1 end={n}" if n else \
               "it does not exist on disk yet"
        missing.append(f"{rel} (not yet read -- {hint})")
    return missing

def post_gather_prefetch(agent, task, messages, gathered, spans, nudge,
                          verbose) -> bool:
    """P6 (A4.2): after gather, if named targets are still unread or no
    ranked top-3 file was read, do ONE extra read through the normal tool
    path (2.3's mechanism) -- a bounded expansion, never a new loop.
    Returns True when it read something."""
    if int(getattr(agent.cfg, "prefetch_targets", 0) or 0) <= 0:
        return False
    from .. import rank as rank_mod
    max_lines = max(1, int(getattr(agent.cfg, "max_read_lines", 200) or 200))

    def lines_of(rel):
        try:
            lines = fileio.read_lines(agent.index.root / rel)
            if lines and lines[-1] == "" and len(lines) > 1:
                lines = lines[:-1]
            return max(1, len(lines)) if lines and lines != [""] else 0
        except OSError:
            return 0

    target = None
    # Trigger 1: a task-named file no `read` covered yet.
    wanted = agent._task_file_targets(task)
    for rel in sorted(agent.index.files):
        r = _norm_key(rel)
        if any(file_token_match(r, w)
               for w in wanted) and not agent._read_spans.get(r):
            n = lines_of(rel)
            if n:
                target = (rel, 1, min(n, max_lines))
                break
    # Trigger 2: related dep-link file when retrieval_dep_links is enabled.
    if target is None and bool(getattr(agent.cfg, "retrieval_dep_links", False)):
        _seed_rels = [
            rel for rel in sorted(agent.index.files)
            if agent._read_spans.get(_norm_key(rel))
            or any(file_token_match(_norm_key(rel), w) for w in wanted)
        ]
        for item in _gather_dep_links(agent, _seed_rels, max_per_file=4, max_total=6):
            cand = str(item.get("file") or "")
            if cand and not agent._read_spans.get(_norm_key(cand)):
                n = lines_of(cand)
                if n:
                    target = (cand, 1, min(n, max_lines))
                    break
    # Trigger 3: zero reads of any ranked top-3 file.
    if target is None:
        for rk in rank_mod.rank_files(agent.index, task)[:3]:
            if not agent._read_spans.get(_norm_key(rk.file)):
                n = lines_of(rk.file)
                if n:
                    target = (rk.file, 1, min(n, max_lines))
                break
    if target is None:
        return False
    rel, start, end = target
    if end <= 0:
        return False
    stepjson = {"action": "read", "file": rel, "start": start,
                "end": end, "reasoning": "prefetch"}
    _pf_pending = action_log_mod.begin(
        agent.cfg, phase="gather", action="read", target=rel,
        meta={"prefetch": True})
    try:
        obs = _svc.dispatch(agent.index, agent.cfg, stepjson, client=agent.client)
    except Exception:
        _pf_pending.finish(ok=False, meta={"prefetch": True})
        return False
    obs = safety.frame("read", obs, agent.cfg)
    obs = agent._cap_observation("read", obs)
    if obs.startswith("ERROR"):
        _pf_pending.finish(ok=False, meta={"prefetch": True})
        return False
    _pf_pending.finish(ok=True, meta={"prefetch": True})
    # Same token budget as live reads, so the ledger credits exactly the
    # lines the prefetch actually displayed.
    obs = agent._clip_read_to_token_budget(obs)
    m = _READ_HEAD_RX.match(obs)
    if m:
        spans.setdefault(_norm_key(m.group(1)), []).append(
            (int(m.group(2)), int(m.group(3))))
        if hasattr(agent, "bind_read_span_meta"):
            agent.bind_read_span_meta(m.group(1).strip())
    agent._record_evidence(obs, 0)      # prefetch displays = step 0
    gathered.append(f"--- read {rel}\n{obs}")
    agent.steps_log.append(f"post read {rel} L{start}-{end}  (prefetch)")
    messages.append({"role": "assistant", "content": _compact(stepjson)})
    messages.append({"role": "user",
                     "content": f"RESULT:\n{obs}\n\n{nudge(1)}"})
    agent._unread_files = agent._compute_unread(agent._targets_text)
    if verbose:
        print(f"  (post-gather prefetch: read {rel})", file=sys.stderr)
    return True

def prefetch_step0(agent, task: str, messages: list, gathered: list,
                    spans: dict, budget: int, nudge, verbose: bool,
                    client=None) -> int:
    """Read up to `cfg.prefetch_targets` task-named files and symbols
    before the first model step, through the normal tool path so `spans`,
    `gathered` and `steps_log` update. Returns the remaining char budget.
    Prefetch reads do not count toward `max_steps`; the whole step-0 band
    is capped at a quarter of the observation room."""
    limit = max(0, int(getattr(agent.cfg, "prefetch_targets", 0) or 0))
    if limit <= 0 or budget <= 0:
        return budget
    from .. import rank as rank_mod
    max_lines = max(1, int(getattr(agent.cfg, "max_read_lines", 200) or 200))
    est = getattr(agent.client if client is None else client,
                  "estimate_tokens", None) or estimate_tokens
    room = max(1, agent._room()) // 4        # <= 25% of the observation room

    wanted = agent._task_file_targets(task)
    named: dict[str, str] = {}              # normalised key -> canonical rel
    for rel in agent.index.files:
        r = _norm_key(rel)
        for w in wanted:
            if file_token_match(r, w):
                named[r] = rel

    def lines_of(rel: str) -> int:
        try:
            lines = fileio.read_lines(agent.index.root / rel)
            if lines and lines[-1] == "" and len(lines) > 1:
                lines = lines[:-1]
            return max(1, len(lines)) if lines and lines != [""] else 0
        except OSError:
            return 0

    targets: list[tuple[str, int, int]] = []
    seen: set[str] = set()
    # 1) task-named files small enough to read whole.
    for rel in sorted(named.values()):
        n = lines_of(rel)
        if 0 < n <= max_lines:
            seen.add(rel)
            targets.append((rel, 1, n))
    # 2) the files defining task-named symbols, trimmed to max_read_lines.
    for c in rank_mod.task_symbols(agent.index, task):
        if c.file in seen:
            continue
        end = c.scope_end or c.end
        if end - c.start + 1 > max_lines:
            end = c.start + max_lines - 1
        seen.add(c.file)
        targets.append((c.file, c.start, end))
    # 3) dependency-linked callers/deps/tests when retrieval_dep_links is on.
    if bool(getattr(agent.cfg, "retrieval_dep_links", False)) and len(targets) < limit:
        for item in _gather_dep_links(
            agent, sorted(named.values()), max_per_file=4, max_total=limit
        ):
            rel = str(item.get("file") or "")
            if not rel or rel in seen:
                continue
            n = lines_of(rel)
            if n > 0:
                seen.add(rel)
                targets.append((rel, 1, min(n, max_lines)))
                if len(targets) >= limit:
                    break

    spent = 0                                # prefetched tokens so far
    prefetched = 0
    for rel, start, end in targets[:limit]:
        if prefetched >= limit or budget <= 0 or spent >= room:
            break
        stepjson = {"action": "read", "file": rel, "start": start,
                    "end": end, "reasoning": "prefetch"}
        _pf_pending = action_log_mod.begin(
            agent.cfg, phase="gather", action="read", target=rel,
            meta={"prefetch": True})
        try:
            obs = _svc.dispatch(agent.index, agent.cfg, stepjson,
                           client=agent.client)
        except Exception:
            _pf_pending.finish(ok=False, meta={"prefetch": True})
            continue
        obs = safety.frame("read", obs, agent.cfg)
        obs = agent._cap_observation("read", obs)
        if obs.startswith("ERROR"):
            _pf_pending.finish(ok=False, meta={"prefetch": True})
            continue
        _pf_pending.finish(ok=True, meta={"prefetch": True})
        obs = agent._clip_read_to_token_budget(obs)
        m = _READ_HEAD_RX.match(obs)
        if m:
            spans.setdefault(_norm_key(m.group(1)), []).append(
                (int(m.group(2)), int(m.group(3))))
            if hasattr(agent, "bind_read_span_meta"):
                agent.bind_read_span_meta(m.group(1).strip())
            delta = _delta_len(obs, [])
        else:
            delta = len(obs)
        agent._record_evidence(obs, 0)  # prefetch displays = step 0
        budget = max(0, budget - delta)
        gathered.append(f"--- read {rel}\n{obs}")
        agent.steps_log.append(f"0. read {rel} L{start}-{end}  (prefetch)")
        messages.append({"role": "assistant", "content": _compact(stepjson)})
        messages.append({"role": "user",
                         "content": f"RESULT:\n{obs}\n\n{nudge(1)}"})
        spent += est(obs)
        prefetched += 1
    agent._unread_files = agent._compute_unread(agent._targets_text)
    return budget


# ARCH-24: explicit LoopServices DI (replaces the scattered
# _loop_attr/_agent_attr sys.modules lookups).
_svc = LoopServices()
_svc.register("dispatch", dispatch, agent=True)
_svc.register("estimate_tokens", estimate_tokens, agent=True)
_svc.register("mcp_injection", mcp_injection, agent=True)
_svc.register("schema_for", schema_for, agent=True)

