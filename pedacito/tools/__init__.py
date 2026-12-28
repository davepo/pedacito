"""The agent's tool surface: read, grep, callers, outline, usages, sessions, diff, git_diff, write/append, run, screenshot, browser, done.

    step = client.chat_json(messages, STEP_SCHEMA, max_tokens=700)
    observation = dispatch(index, cfg, step)

The set is deliberately small: local models start calling the wrong tool or
inventing arguments beyond roughly half a dozen. Navigation tools (read, grep,
callers, outline, usages, sessions, diff, git_diff, done) are always on unless
dynamic pruning removes a stale optional tool; everything destructive
or machine-visible is gated by config: `write`/`append`/`move`/`delete` need
`allow_write`, `run`/`diagnose` need `allow_shell`, `screenshot` needs
`allow_screenshots`, `browser` needs `allow_browser` (launching a command also
needs `allow_shell`), `mcp` needs `allow_mcp`, `mcp_call` needs `enable_mcp`
plus a named `[mcp_servers.<name>]` server whose tools match the current task
(a server not marked `trusted` asks the human Permission Broker first), and
`diff` is dropped by `allow_diff = false`. `fetch_url`/`web_search` are the
built-in web tools:
they enter the schema when `enable_web` is on OR the task text names a URL or
web-intent words, and every call made while `enable_web` is off goes through
the human Permission Broker first (`setting_key="enable_web"`, so "Always
Allow" flips the setting itself). Standard library only: no extra installs. Mutating actions skip the edit path's syntax validation
and review page, so they are for wholesale replace/grow/move/remove of files a
small model cannot express as a search/replace block.

Every tool returns plain text with line numbers, since the model needs them to
write search/replace edits. Navigation tools are forgiving of argument slips:
`read` accepts a symbol name (continuation parts auto-merge; an oversized
class/module returns a folded AST skeleton), `grep` falls back to literal text
for an invalid regex, retries case-insensitively, accepts a directory or glob
scope, adds context for sparse hits, suggests similar symbols on a miss, and
(with `semantic_search`) runs candidate-first hybrid retrieval: the free
lexical pass short-lists at most K units, only those plus the query are
embedded, and the rankings merge via reciprocal-rank fusion (see semantic.py).

STEP_SCHEMA is the JSON schema used for the model server's grammar-constrained
`response_format`, so the model's tool choice always parses.
"""

# ruff: noqa: F401  (this facade re-exports the old pedacito.tools namespace)
from __future__ import annotations

import ast
import copy
import difflib
import fnmatch
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from html import unescape as _html_unescape
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from .. import (browser, env_resolve, fileio, proc, safety, sandbox, security,
                sessions, vision)
from .. import edits as edits_mod

from ._common import (
    _as_text as _as_text,
    _as_int as _as_int,
    _root_rel as _root_rel,
    _rel_or_abs as _rel_or_abs,
)

from .schema import (
    TOOL_HELP as TOOL_HELP,
    STEP_SCHEMA as STEP_SCHEMA,
    WRITE_ACTION as WRITE_ACTION,
    APPEND_ACTION as APPEND_ACTION,
    MOVE_ACTION as MOVE_ACTION,
    DELETE_ACTION as DELETE_ACTION,
    EXTERNAL_MOVE_ACTION as EXTERNAL_MOVE_ACTION,
    EXTERNAL_DELETE_ACTION as EXTERNAL_DELETE_ACTION,
    UNDO_ACTION as UNDO_ACTION,
    RUN_ACTION as RUN_ACTION,
    RUN_TEST_ACTION as RUN_TEST_ACTION,
    SCREENSHOT_ACTION as SCREENSHOT_ACTION,
    BROWSER_ACTION as BROWSER_ACTION,
    DIFF_ACTION as DIFF_ACTION,
    GIT_DIFF_ACTION as GIT_DIFF_ACTION,
    USAGES_ACTION as USAGES_ACTION,
    DIAGNOSE_ACTION as DIAGNOSE_ACTION,
    TODO_ACTION as TODO_ACTION,
    MCP_ACTION as MCP_ACTION,
    MCP_CALL_ACTION as MCP_CALL_ACTION,
    MCP_CODE_ACTION as MCP_CODE_ACTION,
    FETCH_URL_ACTION as FETCH_URL_ACTION,
    WEB_SEARCH_ACTION as WEB_SEARCH_ACTION,
    GENERATE_IMAGE_ACTION as GENERATE_IMAGE_ACTION,
    API_ACTION as API_ACTION,
    CODEMOD_ACTION as CODEMOD_ACTION,
    WRITE_ACTIONS as WRITE_ACTIONS,
    MUTATING_ACTIONS as MUTATING_ACTIONS,
    BINARY_ASSET_EXTS as BINARY_ASSET_EXTS,
    CORE_ACTIONS as CORE_ACTIONS,
    _WEB_PROMPT_RE as _WEB_PROMPT_RE,
    _RUN_TEST_PROMPT_RE as _RUN_TEST_PROMPT_RE,
    _CODEMOD_PROMPT_RE as _CODEMOD_PROMPT_RE,
    _PRUNE_TRIGGERS as _PRUNE_TRIGGERS,
    _RUN_VERIFY_RE as _RUN_VERIFY_RE,
    _prune_optional_actions as _prune_optional_actions,
    _skills_exist as _skills_exist,
    _repo_has_tests as _repo_has_tests,
    _run_test_offered as _run_test_offered,
    _codemod_offered as _codemod_offered,
    _mcp_relevant_tools as _mcp_relevant_tools,
    _mcp_call_offered as _mcp_call_offered,
    _mcp_code_offered as _mcp_code_offered,
    _image_gen_offered as _image_gen_offered,
    _api_offered as _api_offered,
    api_injection as api_injection,
    mcp_injection as mcp_injection,
    reasoning_first as reasoning_first,
    _FIELD_ACTION_FRAGMENTS as _FIELD_ACTION_FRAGMENTS,
    _FIELD_DESCRIPTION_TAILS as _FIELD_DESCRIPTION_TAILS,
    _prune_descriptions as _prune_descriptions,
    build_gather_json_schema as build_gather_json_schema,
    _lean_offer_rows as _lean_offer_rows,
    _tier_gate as _tier_gate,
    _offer_rows as _offer_rows,
    _named_mcp_servers as _named_mcp_servers,
    _has_image_profile as _has_image_profile,
    _session_force as _session_force,
    _apply_persona_tool_filter as _apply_persona_tool_filter,
    _resolve_actions as _resolve_actions,
    schema_for as schema_for,
    ACTION_PERMISSION as ACTION_PERMISSION,
    TOOL_REASONS as TOOL_REASONS,
    ToolAvailability as ToolAvailability,
    inspect_tools as inspect_tools,
    schema_action_names as schema_action_names,
    _PLAIN_FIELD_ALIASES as _PLAIN_FIELD_ALIASES,
    _PLAIN_INT_FIELDS as _PLAIN_INT_FIELDS,
    _PLAIN_KEYS as _PLAIN_KEYS,
    _PLAIN_SEP_RE as _PLAIN_SEP_RE,
    _PLAIN_SHORTHAND_VERBS as _PLAIN_SHORTHAND_VERBS,
    _PLAIN_SHORTHAND_FIELD as _PLAIN_SHORTHAND_FIELD,
    _PLAIN_GLUED_RANGE_RE as _PLAIN_GLUED_RANGE_RE,
    _PLAIN_EDIT_BLOCK_MARKERS as _PLAIN_EDIT_BLOCK_MARKERS,
    _plain_kv as _plain_kv,
    _plain_pair as _plain_pair,
    _plain_lines_value as _plain_lines_value,
    _plain_allowed_actions as _plain_allowed_actions,
    _plain_step_from_fields as _plain_step_from_fields,
    _plain_shorthand as _plain_shorthand,
    _plain_edit_block_done as _plain_edit_block_done,
    parse_plain_step as parse_plain_step,
    plain_step_instructions as plain_step_instructions,
)

from .navigation import (
    SCRATCH_SPILL_ACTIONS as SCRATCH_SPILL_ACTIONS,
    SCRATCH_REL_PREFIX as SCRATCH_REL_PREFIX,
    DEFAULT_OBSERVATION_CHARS as DEFAULT_OBSERVATION_CHARS,
    hosted_observation_cap as hosted_observation_cap,
    scratch_dir as scratch_dir,
    is_scratch_log as is_scratch_log,
    spill_observation as spill_observation,
    read_scratch_log as read_scratch_log,
    grep_scratch as grep_scratch,
    _numbered as _numbered,
    GREP_WARNING as GREP_WARNING,
    _grep_result as _grep_result,
    _enclosing_chunk as _enclosing_chunk,
    _symbol_matches as _symbol_matches,
    _file_hint as _file_hint,
    _symbol_hint as _symbol_hint,
    _grep_scope as _grep_scope,
    _hit_text as _hit_text,
    SPARSE_CONTEXT_MAX as SPARSE_CONTEXT_MAX,
    GREP_MAX_HITS as GREP_MAX_HITS,
    _context_line as _context_line,
    _with_context as _with_context,
    _REGEX_META_RE as _REGEX_META_RE,
    _literal_of as _literal_of,
    _rg_candidates as _rg_candidates,
    _scan_grep as _scan_grep,
    _symbol_suggestions as _symbol_suggestions,
    _bm25_suggestions as _bm25_suggestions,
    _HYBRID_K as _HYBRID_K,
    _hybrid_candidates as _hybrid_candidates,
    _fresh_index as _fresh_index,
    adopt_if_on_disk as adopt_if_on_disk,
    _definition_list as _definition_list,
    _continuation_end as _continuation_end,
    _SKELETON_MAX_ROWS as _SKELETON_MAX_ROWS,
    _SKELETON_MAX_CHARS as _SKELETON_MAX_CHARS,
    _skeleton_view as _skeleton_view,
    _sensitive_read_gate as _sensitive_read_gate,
    _is_external_read_candidate as _is_external_read_candidate,
    _collect_approved_external_roots as _collect_approved_external_roots,
    _authorize_external_read as _authorize_external_read,
    _external_link_escapes as _external_link_escapes,
    _external_list_dir as _external_list_dir,
    _external_walk_files as _external_walk_files,
    _external_grep as _external_grep,
    _external_read as _external_read,
    _external_grep_read as _external_grep_read,
    _external_find_read as _external_find_read,
    tool_read as tool_read,
    _REF_IMPORT_RES as _REF_IMPORT_RES,
    _file_reference_target as _file_reference_target,
    _file_references as _file_references,
    tool_grep as tool_grep,
    _qual_site as _qual_site,
    _call_sites as _call_sites,
    _indexed_callees as _indexed_callees,
    tool_callers as tool_callers,
    _USAGES_MAX_SITES as _USAGES_MAX_SITES,
    _USAGES_MAX_IMPORTS as _USAGES_MAX_IMPORTS,
    _USAGES_MAX_CANDIDATES as _USAGES_MAX_CANDIDATES,
    _importish as _importish,
    _definition_line as _definition_line,
    tool_usages as tool_usages,
    _impact_lines as _impact_lines,
    tool_context as tool_context,
    FIND_MAX_HITS as FIND_MAX_HITS,
    tool_find as tool_find,
    _bm25_extra as _bm25_extra,
    _find_miss as _find_miss,
    _render_find as _render_find,
    _OUTLINE_MAX_ROWS as _OUTLINE_MAX_ROWS,
    _compact_member_rows as _compact_member_rows,
    _compact_outline as _compact_outline,
    tool_outline as tool_outline,
    _OUTLINE_DIR_MAX_CARDS as _OUTLINE_DIR_MAX_CARDS,
    _OUTLINE_DIR_MAX_CHARS as _OUTLINE_DIR_MAX_CHARS,
    _outline_dir as _outline_dir,
    tool_sessions as tool_sessions,
    DIFF_NOTE as DIFF_NOTE,
    _snapshot_copies as _snapshot_copies,
    _diff_one as _diff_one,
    tool_diff as tool_diff,
    tool_todo as tool_todo,
    tool_diagnose as tool_diagnose,
    tool_api as tool_api,
    tool_lsp as tool_lsp,
)

from .write import (
    _snapshot as _snapshot,
    _note_created as _note_created,
    _note_mutation as _note_mutation,
    _note_refusal as _note_refusal,
    _parse_error as _parse_error,
    _syntax_note as _syntax_note,
    _protected_error as _protected_error,
    _task_allowlist_error as _task_allowlist_error,
    _TAINT_CATEGORY as _TAINT_CATEGORY,
    _policy_denied as _policy_denied,
    _is_external_write_candidate as _is_external_write_candidate,
    _collect_approved_external_write_roots as _collect_approved_external_write_roots,
    _external_write_diff as _external_write_diff,
    _external_write as _external_write,
    _perform_external_write as _perform_external_write,
    _external_move as _external_move,
    _external_move_run as _external_move_run,
    _external_delete as _external_delete,
    _external_delete_run as _external_delete_run,
    chunk_write_content as chunk_write_content,
    tool_write_chunked as tool_write_chunked,
    tool_write as tool_write,
    tool_move as tool_move,
    tool_delete as tool_delete,
    tool_external_move as tool_external_move,
    tool_external_delete as tool_external_delete,
    tool_undo as tool_undo,
    _codemod_catalog_text as _codemod_catalog_text,
    _codemod_observation as _codemod_observation,
    tool_codemod as tool_codemod,
    tool_generate_image as tool_generate_image,
)

from .web import (
    WEB_DENIED_MESSAGE as WEB_DENIED_MESSAGE,
    _WEB_USER_AGENT as _WEB_USER_AGENT,
    _WEB_TIMEOUT_SECONDS as _WEB_TIMEOUT_SECONDS,
    _WEB_MAX_BYTES as _WEB_MAX_BYTES,
    _WEB_CHARS_PER_TOKEN as _WEB_CHARS_PER_TOKEN,
    _WEB_SEARCH_ENGINE as _WEB_SEARCH_ENGINE,
    _WebText as _WebText,
    _web_page_to_text as _web_page_to_text,
    _NoAutoRedirect as _NoAutoRedirect,
    _pin_port as _pin_port,
    _pin_host_header as _pin_host_header,
    _PinHostHeader as _PinHostHeader,
    _PinnedHTTPConnection as _PinnedHTTPConnection,
    _PinnedHTTPSConnection as _PinnedHTTPSConnection,
    _PinnedHTTPHandler as _PinnedHTTPHandler,
    _PinnedHTTPSHandler as _PinnedHTTPSHandler,
    _web_open as _web_open,
    _web_body as _web_body,
    _web_ask_broker as _web_ask_broker,
    _web_budget_chars as _web_budget_chars,
    fetch_url as fetch_url,
    _web_real_url as _web_real_url,
    _ddg_results as _ddg_results,
    web_search as web_search,
)

from .mcp import (
    tool_mcp as tool_mcp,
    tool_mcp_call as tool_mcp_call,
    tool_mcp_code as tool_mcp_code,
)

from .execution import (
    tool_serve as tool_serve,
    _split_command as _split_command,
    _deny_error as _deny_error,
    _allowlist_error as _allowlist_error,
    _project_shell_patterns as _project_shell_patterns,
    _ADHOC_BG_HEADS as _ADHOC_BG_HEADS,
    _call_unattended_gate as _call_unattended_gate,
    _run_gate as _run_gate,
    _approve_command as _approve_command,
    _PY_WRITE_CODE_RE as _PY_WRITE_CODE_RE,
    _NODE_WRITE_CODE_RE as _NODE_WRITE_CODE_RE,
    _SHELL_ONELINER_EXES as _SHELL_ONELINER_EXES,
    _REDIRECT_RE as _REDIRECT_RE,
    _detect_file_write_oneliner as _detect_file_write_oneliner,
    _windows_unsandboxed_notice as _windows_unsandboxed_notice,
    _run_file_write_event as _run_file_write_event,
    _unsandboxed_run_event as _unsandboxed_run_event,
    _render_async_job as _render_async_job,
    tool_run as tool_run,
    _child_env as _child_env,
    _resolved_execution_env as _resolved_execution_env,
    _RUN_TEST_NODE_RE as _RUN_TEST_NODE_RE,
    _RUN_TEST_TIMEOUT_CAP as _RUN_TEST_TIMEOUT_CAP,
    _RUN_TEST_CHARS_PER_TOKEN as _RUN_TEST_CHARS_PER_TOKEN,
    _PYTEST_TALLY_RE as _PYTEST_TALLY_RE,
    _PYTEST_COLLECT_RE as _PYTEST_COLLECT_RE,
    _PYTEST_EXIT_LABELS as _PYTEST_EXIT_LABELS,
    _RUN_TEST_RUNNER_CACHE as _RUN_TEST_RUNNER_CACHE,
    _test_runner_cache as _test_runner_cache,
    _pytest_runner_ok as _pytest_runner_ok,
    _has_pytest_tests as _has_pytest_tests,
    _run_test_runner as _run_test_runner,
    _pytest_tally as _pytest_tally,
    _NODE_TALLY_RE as _NODE_TALLY_RE,
    _node_tally as _node_tally,
    _maybe_run_test_node as _maybe_run_test_node,
    _JS_TEST_FILE_RE as _JS_TEST_FILE_RE,
    _js_uses_vitest as _js_uses_vitest,
    _polyglot_test_argv as _polyglot_test_argv,
    _emit_test_result as _emit_test_result,
    _run_polyglot_test as _run_polyglot_test,
    _condense_failures as _condense_failures,
    tool_run_test as tool_run_test,
    _stop_process as _stop_process,
    _vision_text as _vision_text,
    _resolve_screenshot as _resolve_screenshot,
    tool_screenshot as tool_screenshot,
    tool_browser as tool_browser,
    _spill_hosted_observation as _spill_hosted_observation,
    dispatch as dispatch,
    _dispatch_impl as _dispatch_impl,
)

