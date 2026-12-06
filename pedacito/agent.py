"""Backwards-compatible re-export shim for the two-phase Agent and its helpers.

WP-8204b: the documented public contract of this facade is ``__all__`` (at the
bottom of this module). Every name in ``__all__`` is an intentional public
re-export and resolves at import time; ``tests/test_shim_contracts_v082.py``
enforces the contract. Private ``_`` re-exports, stdlib seams (``time`` etc.)
and the sibling-module aliases remain importable for backwards compatibility
(tests and monkeypatching rely on them) but are not part of the public
contract and are intentionally excluded from ``__all__``.
"""

from __future__ import annotations

import contextlib as contextlib
import hashlib as hashlib
import json as json
import re as re
import sys as sys
import time as time
from dataclasses import dataclass as dataclass, field as field
from pathlib import Path as Path

from . import autopsy as autopsy_mod  # noqa: F401
from . import config as config_mod  # noqa: F401
from . import diagnostics as diagnostics_mod  # noqa: F401
from . import events as events_mod  # noqa: F401
from . import fileio as fileio
from . import fold as fold_mod  # noqa: F401
from . import gitinfo as gitinfo
from . import hooks as hooks_mod  # noqa: F401
from . import imagegen as imagegen_mod  # noqa: F401
from . import instructions as instructions_mod  # noqa: F401
from . import mcp as mcp_mod  # noqa: F401
from . import memory as memory_mod  # noqa: F401
from . import prompt_inspect as prompt_inspect_mod  # noqa: F401
from . import prompts as prompts_mod  # noqa: F401
from . import safety as safety
from . import select as select_mod  # noqa: F401
from . import sessions as sessions_mod  # noqa: F401
from . import skills as skills_mod  # noqa: F401
from . import steering as steering_mod  # noqa: F401
from . import todo as todo_mod  # noqa: F401
from . import tools as tools_mod  # noqa: F401
from .config import atomic_edits_enabled as atomic_edits_enabled, is_hosted as is_hosted
from .edits import (
    Result as Result,
    apply_edits as apply_edits,
    apply_edits_atomic as apply_edits_atomic,
    locate as locate,
    malformed_blocks as malformed_blocks,
    parse_edits as parse_edits,
)
from .llm import (
    IMAGE_TOKENS_ESTIMATE as IMAGE_TOKENS_ESTIMATE,
    CancelledError as CancelledError,
    LLMError as LLMError,
    _append_message_text as _append_message_text,
    _is_local_server as _is_local_server,
    estimate_messages as estimate_messages,
    estimate_tokens as estimate_tokens,
)
from .tools import (
    TOOL_HELP as TOOL_HELP,
    dispatch as dispatch,
    mcp_injection as mcp_injection,
    schema_for as schema_for,
)

from .loop.types import (
    EvidenceSpan as EvidenceSpan,
    EvidenceStore as EvidenceStore,
    _EVIDENCE_WINDOW as _EVIDENCE_WINDOW,
    _FILE_CTX_RX as _FILE_CTX_RX,
    _FILE_EXT_RX as _FILE_EXT_RX,
    _FILE_TOKEN_RX as _FILE_TOKEN_RX,
    _MAX_HYPOTHESIS_LEDGER as _MAX_HYPOTHESIS_LEDGER,
    _NUMBERED_LINE_RX as _NUMBERED_LINE_RX,
    _PROSE_DOC_EXTS as _PROSE_DOC_EXTS,
    _PackItem as _PackItem,
    _READ_HEAD_RX as _READ_HEAD_RX,
    _READ_STEP_REFETCH as _READ_STEP_REFETCH,
    _clause_names_file as _clause_names_file,
    _is_prose_doc as _is_prose_doc,
    _norm_key as _norm_key,
    _same_rel as _same_rel,
    sha256_text as sha256_text,
)
from .loop.context import (
    _GREP_HIT_RE as _GREP_HIT_RE,
    _ITEM_SPLIT as _ITEM_SPLIT,
    _OSCILLATION_WINDOW as _OSCILLATION_WINDOW,
    _PACK_BODY_HEAD_RE as _PACK_BODY_HEAD_RE,
    _PACK_HEAD_RE as _PACK_HEAD_RE,
    _PACK_NUMBER_PREFIX_RE as _PACK_NUMBER_PREFIX_RE,
    _PACK_TARGET_RE as _PACK_TARGET_RE,
    _PACK_TOKEN_RE as _PACK_TOKEN_RE,
    _TAIL_PRIORITY_ACTIONS as _TAIL_PRIORITY_ACTIONS,
    _clip_item_to_pins as _clip_item_to_pins,
    _compact as _compact,
    _compact_result_marker as _compact_result_marker,
    _delivered_end as _delivered_end,
    _delta_len as _delta_len,
    _detect_oscillation as _detect_oscillation,
    _diagnostic_pins as _diagnostic_pins,
    _evict_duplicate_reads as _evict_duplicate_reads,
    _evict_overflow_turns as _evict_overflow_turns,
    _first_seen_spans as _first_seen_spans,
    _fold_spans as _fold_spans,
    _group_cap_grep as _group_cap_grep,
    _item_has_pin as _item_has_pin,
    _oscillation_key as _oscillation_key,
    _pack_item as _pack_item,
    _pack_jaccard as _pack_jaccard,
    _pack_overlap as _pack_overlap,
    _pack_same as _pack_same,
    _pack_term_in as _pack_term_in,
    _read_has_new_lines as _read_has_new_lines,
    _slice_numbered as _slice_numbered,
    _split_read_obs as _split_read_obs,
    _step_signature as _step_signature,
    _subtract_spans as _subtract_spans,
    _trim_gathered as _trim_gathered,
    _turn_spans as _turn_spans,
)
from .loop.gather import (
    CARDS_HINT as CARDS_HINT,
    DIRS_HINT as DIRS_HINT,
    FEWSHOT_HEADER as FEWSHOT_HEADER,
    FEWSHOT_USER0_READ_LINES as FEWSHOT_USER0_READ_LINES,
    FLAT_HINT as FLAT_HINT,
    GATHER_BASE as GATHER_BASE,
    RANKED_HINT as RANKED_HINT,
    _CACHEABLE_ACTIONS as _CACHEABLE_ACTIONS,
    _DEDUP_STEP_ACTIONS as _DEDUP_STEP_ACTIONS,
    _MAX_CONSECUTIVE_ERRORS as _MAX_CONSECUTIVE_ERRORS,
    _MAX_DUPLICATE_READS as _MAX_DUPLICATE_READS,
    _MAX_GATHER_RECOVERIES as _MAX_GATHER_RECOVERIES,
    _MAX_MALFORMED_STEPS as _MAX_MALFORMED_STEPS,
    _MAX_NEEDS_PER_ROUND as _MAX_NEEDS_PER_ROUND,
    _MAX_PAYLOAD_CUTS as _MAX_PAYLOAD_CUTS,
    _MAX_REHYDRATED_CHARS as _MAX_REHYDRATED_CHARS,
    _MAX_REHYDRATION_ROUNDS as _MAX_REHYDRATION_ROUNDS,
    _MAX_REPEATED_STEPS as _MAX_REPEATED_STEPS,
    _MAX_STRUCTURED_REASKS as _MAX_STRUCTURED_REASKS,
    _MUTATING as _MUTATING,
    _NEED_HINT as _NEED_HINT,
    _READ_CHARS_PER_TOKEN as _READ_CHARS_PER_TOKEN,
    _obs_code_fields as _obs_code_fields,
    fewshot_actions as fewshot_actions,
    fewshot_block as fewshot_block,
    fewshot_enabled as fewshot_enabled,
)
from .loop.answer import (
    ANSWER_SYSTEM as ANSWER_SYSTEM,
    EDIT_FORMAT as EDIT_FORMAT,
    INCREMENTAL_INTENT_SYSTEM as INCREMENTAL_INTENT_SYSTEM,
    _INTERNAL_SYMBOLS as _INTERNAL_SYMBOLS,
    _MAX_EDIT_INTENTS as _MAX_EDIT_INTENTS,
    _MORE_TO_DO_RE as _MORE_TO_DO_RE,
    _TOOLISH_RE as _TOOLISH_RE,
    _unusable_continuation as _unusable_continuation,
    parse_edit_intents as parse_edit_intents,
)
from .loop.repair import (
    _PATH_LINE_RE as _PATH_LINE_RE,
    _gate_flagged_files as _gate_flagged_files,
)
from .loop.agent_core import (
    Agent as Agent,
)

# WP-8204b: documented public contract. Private compatibility re-exports above
# stay importable but are intentionally excluded from __all__.
__all__ = [
    # agent core
    "Agent",
    # config helpers
    "atomic_edits_enabled",
    "is_hosted",
    # edits API
    "Result",
    "apply_edits",
    "apply_edits_atomic",
    "locate",
    "malformed_blocks",
    "parse_edits",
    # llm compatibility
    "CancelledError",
    "IMAGE_TOKENS_ESTIMATE",
    "LLMError",
    "estimate_messages",
    "estimate_tokens",
    # tool dispatch
    "TOOL_HELP",
    "dispatch",
    "mcp_injection",
    "schema_for",
    # loop evidence helpers
    "EvidenceSpan",
    "EvidenceStore",
    "sha256_text",
    # gather prompt constants and few-shot helpers
    "CARDS_HINT",
    "DIRS_HINT",
    "FEWSHOT_HEADER",
    "FEWSHOT_USER0_READ_LINES",
    "FLAT_HINT",
    "GATHER_BASE",
    "RANKED_HINT",
    "fewshot_actions",
    "fewshot_block",
    "fewshot_enabled",
    # answer prompt constants and edit-intent parsing
    "ANSWER_SYSTEM",
    "EDIT_FORMAT",
    "INCREMENTAL_INTENT_SYSTEM",
    "parse_edit_intents",
]
