"""Deterministic execution-loop profiles and system overlays.

Five execution loops share the same engines and safety boundaries:

* ``two_phase`` / ``interleaved`` keep their historical defaults (empty
  overlay, so their static system/tool prefixes stay byte-identical).
* ``direct`` is the minimal-overhead bounded-task loop.
* ``micro_step`` is the tightly bounded single-file ratchet for constrained
  local models / tight contexts, with static checks, test-tampering guard,
  capped protocol reminders and deterministic completion verdicts.
* ``deep_refactor`` adds an explicit discovery -> impact-map -> staged
  patchset -> full-verification workflow for complex multi-file changes.

Nothing in this module executes tools, edits files or calls a model. The
overlays are static strings: identical for the same mode on every call/turn.
"""

from __future__ import annotations

EXTENDED_LOOP_MODES = ("direct", "micro_step", "deep_refactor")
ALL_LOOP_MODES = ("auto", "two_phase", "interleaved", "direct",
                  "micro_step", "deep_refactor")


def normalize_loop_mode(value) -> str:
    """Normalize one explicit loop mode spelling (case/hyphens)."""
    if value is None:
        return ""
    return str(value).strip().lower().replace("-", "_")


def resolve_loop_override(*, execution_mode=None,
                          loop=None) -> tuple[str, str]:
    """Unified precedence + validation for loop overrides across surfaces.

    The canonical ``execution_mode`` field wins whenever it is explicitly
    supplied (non-empty). The ``loop`` compatibility alias is used only when
    ``execution_mode`` is absent or empty. Returns ``(mode, error)``:

    * ``("", "")`` when neither field supplied a value;
    * ``(normalized_mode, "")`` when the winning value is valid;
    * ``("", message)`` when the winning value is invalid. The message names
      the offending value and lists every valid mode.
    """
    def _present(value) -> bool:
        if value is None:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        return True

    canonical_present = _present(execution_mode)
    if not canonical_present and not _present(loop):
        return "", ""
    if canonical_present:
        raw, field = execution_mode, "execution_mode"
    else:
        raw, field = loop, "loop"
    mode = normalize_loop_mode(raw)
    if mode not in ALL_LOOP_MODES:
        label = ("execution_mode" if field == "execution_mode"
                 else "execution_mode/loop")
        return "", (f"invalid {label} {raw!r}: valid modes are "
                    + ", ".join(ALL_LOOP_MODES))
    return mode, ""

_DIRECT_OVERLAY = (
    "\n\nLOOP MODE: direct\n"
    "- Work directly on the bounded task: read the target, apply the smallest "
    "correct edit, then verify with `run_test` (or the relevant check).\n"
    "- Skip multi-step planning and avoid unrelated refactors.\n"
    "- Call `finish` only after the change is verified (or explain why no "
    "change is needed)."
)

_MICRO_STEP_OVERLAY = (
    "\n\nLOOP MODE: micro_step\n"
    "- Work in one tight ratchet: choose ONE target file/symbol, state a "
    "concise single-symbol plan, apply one small edit at a time, let the "
    "harness static-check each edit, then verify with `run_test`.\n"
    "- Stay in the target file/symbol. Do not edit unrelated files or test "
    "files the task did not ask you to change.\n"
    "- If a guard refuses an edit (for example an unrelated test-file edit or "
    "a single-file ratchet violation), do not retry the same edit: continue "
    "with the requested target or call `finish` with the reason."
)

_DEEP_REFACTOR_OVERLAY = (
    "\n\nLOOP MODE: deep_refactor\n"
    "- First discover every affected caller/dependency and build an explicit "
    "dependency/impact map before changing code.\n"
    "- Stage the patchset in small logical edits across the affected files, "
    "keeping each change minimal and consistent with the impact map.\n"
    "- Run verification covering all affected tests/checks after the edits, "
    "then call `finish` with a short summary of the impact map and changes."
)

_OVERLAYS = {
    "two_phase": "",
    "interleaved": "",
    "direct": _DIRECT_OVERLAY,
    "micro_step": _MICRO_STEP_OVERLAY,
    "deep_refactor": _DEEP_REFACTOR_OVERLAY,
}

_PROFILES = {
    "two_phase": {
        "max_plan_turns": 1,
        "allow_multi_file": True,
        "require_impact_map": False,
        "require_single_file_ratchet": False,
        "static_check_after_edit": False,
        "test_tampering_guard": False,
        "max_protocol_reminders": 2,
        "deterministic_verdict": False,
    },
    "interleaved": {
        "max_plan_turns": 1,
        "allow_multi_file": True,
        "require_impact_map": False,
        "require_single_file_ratchet": False,
        "static_check_after_edit": False,
        "test_tampering_guard": False,
        "max_protocol_reminders": 2,
        "deterministic_verdict": False,
    },
    "direct": {
        "max_plan_turns": 0,
        "allow_multi_file": False,
        "require_impact_map": False,
        "require_single_file_ratchet": False,
        "static_check_after_edit": True,
        "test_tampering_guard": False,
        "max_protocol_reminders": 2,
        "deterministic_verdict": False,
    },
    "micro_step": {
        "max_plan_turns": 1,
        "allow_multi_file": False,
        "require_impact_map": False,
        "require_single_file_ratchet": True,
        "static_check_after_edit": True,
        "test_tampering_guard": True,
        "max_protocol_reminders": 1,
        "deterministic_verdict": True,
    },
    "deep_refactor": {
        "max_plan_turns": 3,
        "allow_multi_file": True,
        "require_impact_map": True,
        "require_single_file_ratchet": False,
        "static_check_after_edit": True,
        "test_tampering_guard": False,
        "max_protocol_reminders": 2,
        "deterministic_verdict": False,
    },
}


def loop_system_overlay(mode: str) -> str:
    """Byte-identical static system-prompt overlay for ``mode`` ("" default)."""
    key = str(mode or "").strip().lower()
    return _OVERLAYS.get(key, "")


def loop_profile(mode: str, cfg=None, task: str = "") -> dict:
    """Return a fresh deterministic profile dict for ``mode``.

    ``cfg`` and ``task`` are accepted for adapter compatibility; the profiles
    are intentionally static so the system prompt prefix never depends on
    timestamps, task text or per-turn state.
    """
    key = str(mode or "").strip().lower()
    if key not in _PROFILES:
        base = dict(_PROFILES["two_phase"])
        base["mode"] = key
        base["system_overlay"] = ""
        return base
    base = dict(_PROFILES[key])
    base["mode"] = key
    base["system_overlay"] = loop_system_overlay(key)
    return base


def is_extended_loop(mode: str) -> bool:
    """True for the three WP-9801 loops dispatched over the shared engine."""
    return str(mode or "").strip().lower() in EXTENDED_LOOP_MODES
