"""Deterministic, model-free verification gates.

This package is the 100% backwards-compatible facade for the former
single-module ``pedacito.verify``. Every public and private symbol is
re-exported here, and entry-point checks (``check``, ``score_candidate``,
``parse_verdict``, ``validate_structured_reply``) live directly on the
package so tests that monkeypatch ``pedacito.verify.<name>`` keep working.
"""

from __future__ import annotations

from .common import (
    Finding,
    _BLOCK_STRIP_RE,
    _MAX_REHYDRATE_SPANS,
    _NEED_RE,
    _SYNTAX_WINDOW_LINES,
    _edit_evidence_text,
    _file_suffix,
    _finding_region,
    _fuzzy_regions,
    _new_static_errors,
    _prose,
    _same_file,
    _spans_overlap,
    _syntax_problem,
    _syntax_window,
    auto_heal_static,
    check_fuzzy,
    check_static,
    check_syntax,
    dedupe_findings,
    evidence_rehydrations,
    find_needs,
    gather_edit_evidence,
    merge_unmet,
    syntax_findings,
)

from .frontend import (
    BUILD_TOOL_BASENAMES,
    _CSS_SELECTOR_RE,
    _FE_EXPORT_TARGET_RE,
    _FE_LOC_RE,
    _FE_MISSING_ASSET_RE,
    _FE_MISSING_IMPORT_RE,
    _FE_MISSING_PYMODULE_RE,
    _JS_ARITY_ERROR_RE,
    _JS_ARROW_GROUP_RE,
    _JS_ASSERT_CALL_RE,
    _JS_ASSERT_METHOD_RE,
    _JS_CASE_RE,
    _JS_DEFAULT_IMPORT_RE,
    _JS_DEFAULT_REQUIRE_RE,
    _JS_EXPORT_NAME_RE,
    _JS_EXTS,
    _JS_FAMILY,
    _JS_FUNC_DEF_RE,
    _JS_IDENT_BOUNDARY,
    _JS_NAMED_IMPORT_RE,
    _JS_NAMED_REQUIRE_RE,
    _JS_NS_IMPORT_RE,
    _JS_RESOLVE_EXTS,
    _JS_SHOULD_RE,
    _JS_TDZ_SKIP_NODES,
    _JS_TEST_CALL_RE,
    _JS_TEST_DECL_RE,
    _JS_TEST_EXTS,
    _JS_UNDEF_CALL_RE,
    _JS_UNDEF_EXTRA_GLOBALS,
    _JS_UNDEF_EXTS,
    _PLAN_FILE_TOKEN_RE,
    _PY_ASSERT_ATTR_RE,
    _PY_ASSERT_FALLBACK_RE,
    _PY_PYTEST_CALL_RE,
    _arrow_param_false_positive,
    _created_and_edited_files,
    _creation_contract_note,
    _dup_counts,
    _duplicate_object_keys,
    _duplicate_switch_cases,
    _duplicate_switch_cases_brace_fallback,
    _is_js_test_file,
    _is_py_test_file,
    _js_arrow_param_bindings,
    _js_assertion_count,
    _js_binding_names,
    _js_declared_bindings,
    _js_free_references,
    _js_function_arity_range,
    _js_imported_names,
    _js_is_strict_module,
    _js_loop_bindings,
    _js_mask_literals_comments,
    _js_matching,
    _js_param_optional_in_body,
    _js_pattern_bindings,
    _js_skip_literal,
    _js_split_params,
    _js_tdz_self_shadows,
    _js_write_targets,
    _norm_rel,
    _optional_arity_false_positive,
    _pending_target,
    _py_assertion_count,
    check_duplicate_css_js,
    check_empty_js_tests,
    check_js_tdz,
    check_js_undefined,
    check_static_js,
    check_test_assertions,
    creation_aware_frontend_errors,
    format_frontend_violations,
    frontend_error_location,
    pre_edit_parse_baseline,
    queued_plan_files,
    save_failed_candidates,
    unrequested_build_creations,
)

from .requirements import (
    EDITED,
    LOCATED,
    READ,
    REPORTED,
    REQ_EDITED,
    REQ_LOCATED,
    REQ_READ,
    REQ_REPORTED,
    REQ_UNLOCATED,
    REQ_VERIFIED,
    Requirement,
    RequirementTracker,
    UNLOCATED,
    VERIFIED,
    _ABSOLUTE_BAN_RE,
    _BLANKET_EXCEPTION_RE,
    _CONSTRAINT_HEAD_RE,
    _CONSTRAINT_KEEP_MARK_RE,
    _CONSTRAINT_KEEP_RE,
    _CONSTRAINT_PHRASE_RE,
    _CONTRACT_BLOCK_RE,
    _COPY_STOPWORDS,
    _CREATE_VERB_RE,
    _DENY_PATH_RE,
    _DENY_PATH_TOKEN,
    _EDIT_FORMAT_META_RE,
    _ELLIPSIS_CODE_RE,
    _FILE_TOKEN_RE,
    _GATE_CONTEXT_RES,
    _GATE_SECTION_HEADINGS,
    _GATE_TELEMETRY_LINE_RE,
    _GENERIC_TERMS,
    _HANDOFF_BLOCK_RE,
    _HARNESS_MARKERS,
    _IDENT_TERM_RE,
    _LEAVE_UNTOUCHED_RE,
    _META_INSTRUCTION_RE,
    _NESTED_BULLET_RE,
    _NESTED_CHECKBOX_RE,
    _NESTED_NUM_RE,
    _NO_EXISTING_FILES_LIST_TAIL_RE,
    _NO_EXISTING_FILES_RE,
    _ORPHAN_MICRO_FACTS_RE,
    _POSITIVE_EDIT_SCOPE_RE,
    _PREAMBLE_BARE_RE,
    _PREAMBLE_HEAD_RE,
    _PREAMBLE_TAIL_RE,
    _PRIOR_WP_HEADING_RE,
    _QUOTED_LITERAL_RES,
    _REFERENCE_DOC_EXTS,
    _RELATIVE_EXCLUSION_RE,
    _REMOVE_LITERAL_RE,
    _REPLACE_GAP_RE,
    _REPLACE_VERB_RE,
    _REQ_ABBREV_RE,
    _REQ_COMMA_SPLIT_RE,
    _REQ_EDIT_RE,
    _REQ_LOCATION_RE,
    _REQ_ORDER,
    _REQ_REPORT_RE,
    _REQ_SPLIT_RE,
    _REVIEW_GATE_PROSE_RE,
    _SLASH_IDENT_RE,
    _TASK_MARKER_RE,
    _TEST_AUTHOR_RE,
    _TEST_DECL_RE,
    _VERBS,
    _WEB_LAYOUT_TEXT_RE,
    _WORD_RE,
    _anchors_from_text,
    _clause_candidate_files,
    _clause_kind,
    _clause_names_file,
    _clip_clause,
    _copy_token_match,
    _copy_tokens,
    _deny_seed_filter,
    _forbids_any_existing_file,
    _gate_line_end,
    _gate_payload_end,
    _insertion_literal_on_disk,
    _is_constraint_clause,
    _is_meta_instruction_clause,
    _is_reference_doc,
    _is_test_author_clause,
    _literal_fuzzy_in,
    _literal_in,
    _literal_is_code_fragment,
    _match_score,
    _nested_markdown_clauses,
    _nested_markdown_task,
    _norm_copy,
    _quoted_literals,
    _replace_pairs,
    _requirements_from_task,
    _resolve_rel,
    _specific_terms,
    _split_clauses,
    _strip_gate_telemetry,
    _strip_lead_preamble,
    _term_in,
    _test_clause_on_disk,
    _unaddressed,
    blanket_exempt_paths,
    check_coverage,
    clean_task_for_coverage,
    coverage_seeds,
    create_targets,
    deny_paths_from_task,
    exclude_denied_seeds,
    requirement_ledger,
    strip_handoff_context,
    strip_meta_instructions,
    strip_review_packet_context,
    tracker_matches_task,
    unmet_requirements,
)

from .desktop import (
    _CAMEL_RE,
    _CITE_RES,
    _CJS_EXPORT_DOT_RE,
    _CJS_EXPORT_OBJ_RE,
    _DEF_RE,
    _DEF_RES,
    _GUI_GAME_IMPORTS,
    _HTML_COMMENT_RE,
    _IGNORE_NAMES,
    _JS_IMPORT_FROM_RE,
    _JS_IMPORT_RE,
    _JS_READER_EXTS,
    _JS_RESULT_EXTS,
    _NOOP_FUNC_NAMES,
    _PASS_RE,
    _PLACEHOLDER_RES,
    _PY_IMPORT_RE,
    _REMOVE_STUBS_RE,
    _REQUIRE_RE,
    _REWRITE_RE,
    _RUNNER_WORDS,
    _SNAKE_RE,
    _STUB_OK_RE,
    _TK_VAR_ATTRS,
    _TRY_NODES,
    _WHOLE_FILE_REPLACE_RE,
    _WINDOW_ASSIGN_RE,
    _asks_file_rewrite,
    _cjs_exported_names,
    _count,
    _defs,
    _fmt,
    _geometry_collisions,
    _handles_import_error,
    _imported_names,
    _is_bare_pass_or_ellipsis,
    _is_main_guard,
    _ledger,
    _lost_cjs_names,
    _lost_window_names,
    _merge,
    _missing_gui_imports,
    _norm_name,
    _pass_stub_count,
    _tk_guard_state,
    _tk_none_aliases,
    _tk_none_var_hazards,
    _toplevel_mainloops,
    _waived_lost_exports,
    _walk_scope,
    _window_assigned_names,
    check_citations,
    check_doc_grounding,
    check_gui_hazards,
    check_lost_exports,
    check_lost_wiring,
    check_moved_imports,
    check_oversized_rewrite,
    check_placeholders,
    check_python_gui_hazards,
    check_stale_references,
    check_ungrounded_identifiers,
    check_unread,
    prose_shadow,
)

import re

from .. import fileio
from ..edits import (Result as Result, StructuredEdit, StructuredIntent,
                     locate as locate, materialize_structured_edits,
                     parse_edits)  # noqa: F401

def check(agent, task: str, reply: str, results, gathered: str = ""
          ) -> list[Finding]:
    """All deterministic findings for a proposed reply (never raises)."""
    findings: list[Finding] = []
    try:
        edits = parse_edits(reply)
        findings += check_syntax(results)
        cfg = getattr(agent, "cfg", None)
        root = getattr(getattr(agent, "index", None), "root", None)
        if getattr(cfg, "static_gate", True):
            findings += check_static(results, root=root, cfg=cfg)
            findings += check_static_js(results)
            findings += check_js_undefined(results)
            findings += check_js_tdz(results)
            findings += check_gui_hazards(results, root=root, task=task)
        findings += check_placeholders(task, edits)
        findings += check_unread(agent, edits, results)
        findings += check_stale_references(agent, results)
        findings += check_moved_imports(agent, results)
        findings += check_lost_wiring(agent, results, task)
        findings += check_lost_exports(agent, results, task)
        findings += check_duplicate_css_js(results, root=root)
        findings += check_oversized_rewrite(agent, results, task)
        findings += check_citations(agent, reply)
        findings += check_doc_grounding(agent, results)
        tracker = getattr(agent, "requirements", None)
        clean_task = clean_task_for_coverage(task)
        if tracker is not None and getattr(tracker, "task", "") != clean_task:
            tracker = None
        if not getattr(agent, "_is_repair", False):
            # A repair prompt is harness diagnostic text, not a user brief:
            # its "clauses" are gate output and instructions (BUG-314). The
            # harness-injected evidence hint / contract map / retry notes are
            # stripped too, so backticked tool names never read as clauses.
            findings += check_coverage(clean_task, reply, edits, tracker=tracker)
        findings += check_fuzzy(results)
        findings += check_empty_js_tests(results)
        # CLI-10: the assertion-count gate must also see test files a
        # gather-phase write/append (or any recorded workspace/shell mutation)
        # created or modified -- those produce no answer-phase Result, so a
        # comment-only stub written during lookup used to slip through and
        # `node --test` reported 0 assertions while the task exited green.
        gather_edits: list = []
        if root is not None:
            try:
                gather_edits = gather_edit_evidence(
                    root, getattr(cfg, "_task_mutations", None) or ())
            except Exception:
                gather_edits = []
        findings += check_test_assertions(results, gather_edits=gather_edits)
    except Exception as e:                  # a checker bug must not block a task
        findings.append(Finding("model", "warn", "",
                                f"verification skipped ({type(e).__name__})"))
    return dedupe_findings(findings)


def render(findings, severity: str | None = None) -> str:
    return "\n".join(f.render() for f in findings
                     if severity is None or f.severity == severity)


def score_candidate(agent, task: str, reply: str, results, gathered: str = ""
                    ) -> tuple[float, list[Finding]]:
    """A comparable quality score for one candidate edit reply (higher is
    better): blocks that parse and dry-apply cleanly count for it; failed
    blocks, placeholder/unread/stale errors and unaddressed requirements
    count against it."""
    edits = parse_edits(reply)
    findings = check(agent, task, reply, results, gathered)
    if not edits:
        return (0.0 if reply.strip() else -5.0), findings
    ok = sum(1 for r in results if r.ok)
    bad = sum(1 for r in results if not r.ok)
    score = 10.0 + 4.0 * ok - 6.0 * bad
    score -= 8.0 * sum(1 for f in findings if f.severity == "error")
    score -= 2.0 * sum(1 for f in findings
                       if f.severity == "warn" and f.kind != "auto_heal")
    return score, findings


VERIFIER_SYSTEM = """\
You are a strict code reviewer. You are given a TASK, the SOURCE the author
read, and the author's proposed search/replace edits. Judge the edits ONLY
against that source.

Check: (1) every SEARCH region really appears in the SOURCE; (2) the edit
does what the TASK says -- including its LAST requirement; (3) nothing the
edit removes or renames is still used elsewhere in the SOURCE; (4) no claim
about code that is not in the SOURCE.

Reply with either the single word PASS, or one line per concrete defect in
exactly this form (at most 5 lines, no preamble):
DEFECT: <file>:<line> -- <what is wrong and what it should be>

If the SOURCE is missing a region you must inspect to judge it, you may put
`NEED <file>:<start>-<end>` lines (at most two) before your verdict: the
harness fetches those exact lines and asks you again."""

_DEFECT_RE = re.compile(r"(?im)^\s*DEFECT\s*:\s*(?P<where>[^\s]+)\s*(?:--|-|:)\s*(?P<what>.+)$")


def parse_verdict(text: str, resolve=None, root=None) -> list[Finding]:
    """Defects from a verifier reply ([] for PASS or anything unparseable).

    `resolve` is a file-name -> indexed-path resolver (``index.resolve_file``);
    `root` is the project directory. With both, a DEFECT is kept as an `error`
    only when the file resolves and the cited line is inside it; otherwise it
    is a `warn` -- a verifier hallucinating a path or a line number must not
    feed the repair re-ask. Without `resolve`, every defect is an error (the
    caller has no index to check against)."""
    out = []
    for m in _DEFECT_RE.finditer(text or ""):
        where = m.group("where")
        f, _, line = where.partition(":")
        name = f.strip("`")
        line_no = int(line) if line.isdigit() else 0
        severity = "error"
        file = name
        if resolve is not None:
            rel = resolve(name)
            if rel is None or line_no <= 0:
                severity = "warn"
            else:
                file = rel
                if root is not None:
                    try:
                        if line_no > len(fileio.read_lines_cached(root / rel)):
                            severity = "warn"
                    except OSError:
                        severity = "warn"
        out.append(Finding("model", severity, file,
                           m.group("what").strip()[:240], line_no))
    return out[:5]


# --------------------------------------------------- structured-edit guard
# `validate_structured_reply` is the deterministic preflight a structured-mode
# reply must clear before anything is written: strict schema parse, exact
# intent matching, containment/sensitive/protected/policy, symbol/search
# resolution, no-op/overlap/scope, the syntax gate, and the existing
# undefined-name static gate over the dry-applied buffers. WP-4101B feeds it
# before the atomic transaction.
def _structured_static_errors(mat, cfg) -> list[str]:
    """New undefined-name (F821/`__all__`) errors in the dry-applied buffers,
    the structured twin of `check_static` for materialized Results."""
    out: list[str] = []
    for r in mat.results:
        rel = str(getattr(r, "file", "") or "")
        if not rel.lower().endswith(".py"):
            continue
        if not getattr(cfg, "static_gate", True):
            continue
        before = getattr(r, "before", "") or ""
        after = getattr(r, "after", "") or ""
        new = _new_static_errors(rel, after, before)
        if new:
            out.append(
                f"{rel}: this edit introduces names that do not exist at the "
                "point they are used (a missing import or a typo): "
                + "; ".join(new[:5]))
    return out


def validate_structured_reply(root, intents: list[StructuredIntent],
                              edits: list[StructuredEdit], *,
                              allowed_files: set[str] | None = None,
                              read_spans: dict | None = None,
                              cfg=None) -> list[str]:
    """Preflight a structured reply; ``[]`` means every edit is valid to apply.

    Runs the strict mechanical guard (:func:`edits.materialize_structured_edits`:
    intent matching, containment, sensitive/protected/policy, symbol/search
    resolution, no-op/overlap/scope, and the syntax gate), the existing
    verifier gate (undefined-name static check) and the test assertion gate
    (B4: a zero-assertion test stub is refused here too) over the dry-applied
    buffers. Nothing is written; each returned string is one refusal.
    """
    mat = materialize_structured_edits(root, intents, edits,
                                       allowed_files=allowed_files,
                                       read_spans=read_spans, cfg=cfg)
    errors = list(mat.errors)
    if errors:
        return errors
    errors.extend(_structured_static_errors(mat, cfg))
    # B4: the structured preflight used to run only the mechanical guard and
    # the Python undefined-name check, so a comment-only / zero-assertion
    # test file created through structured edits bypassed the assertion gate
    # entirely: `node --test` reported 0 tests / exit 0 and the task went
    # green on a stub that verifies nothing. Run the SAME gate the text-reply
    # path runs, over the dry-applied buffers plus gather-phase mutations.
    try:
        gather = gather_edit_evidence(
            root, getattr(cfg, "_task_mutations", None) or ())
    except Exception:
        gather = []
    for f in check_test_assertions(mat.results, gather_edits=gather):
        errors.append(f"{f.file}: {f.message}")
    return errors

__all__ = [
    'BUILD_TOOL_BASENAMES',
    'EDITED',
    'Finding',
    'LOCATED',
    'READ',
    'REPORTED',
    'REQ_EDITED',
    'REQ_LOCATED',
    'REQ_READ',
    'REQ_REPORTED',
    'REQ_UNLOCATED',
    'REQ_VERIFIED',
    'Requirement',
    'RequirementTracker',
    'UNLOCATED',
    'VERIFIED',
    'VERIFIER_SYSTEM',
    '_ABSOLUTE_BAN_RE',
    '_BLANKET_EXCEPTION_RE',
    '_BLOCK_STRIP_RE',
    '_CAMEL_RE',
    '_CITE_RES',
    '_CJS_EXPORT_DOT_RE',
    '_CJS_EXPORT_OBJ_RE',
    '_CONSTRAINT_HEAD_RE',
    '_CONSTRAINT_KEEP_MARK_RE',
    '_CONSTRAINT_KEEP_RE',
    '_CONSTRAINT_PHRASE_RE',
    '_CONTRACT_BLOCK_RE',
    '_COPY_STOPWORDS',
    '_CREATE_VERB_RE',
    '_CSS_SELECTOR_RE',
    '_DEFECT_RE',
    '_DEF_RE',
    '_DEF_RES',
    '_DENY_PATH_RE',
    '_DENY_PATH_TOKEN',
    '_EDIT_FORMAT_META_RE',
    '_ELLIPSIS_CODE_RE',
    '_FE_EXPORT_TARGET_RE',
    '_FE_LOC_RE',
    '_FE_MISSING_ASSET_RE',
    '_FE_MISSING_IMPORT_RE',
    '_FE_MISSING_PYMODULE_RE',
    '_FILE_TOKEN_RE',
    '_GATE_CONTEXT_RES',
    '_GATE_SECTION_HEADINGS',
    '_GATE_TELEMETRY_LINE_RE',
    '_GENERIC_TERMS',
    '_GUI_GAME_IMPORTS',
    '_HANDOFF_BLOCK_RE',
    '_HARNESS_MARKERS',
    '_HTML_COMMENT_RE',
    '_IDENT_TERM_RE',
    '_IGNORE_NAMES',
    '_JS_ARITY_ERROR_RE',
    '_JS_ARROW_GROUP_RE',
    '_JS_ASSERT_CALL_RE',
    '_JS_ASSERT_METHOD_RE',
    '_JS_CASE_RE',
    '_JS_DEFAULT_IMPORT_RE',
    '_JS_DEFAULT_REQUIRE_RE',
    '_JS_EXPORT_NAME_RE',
    '_JS_EXTS',
    '_JS_FAMILY',
    '_JS_FUNC_DEF_RE',
    '_JS_IDENT_BOUNDARY',
    '_JS_IMPORT_FROM_RE',
    '_JS_IMPORT_RE',
    '_JS_NAMED_IMPORT_RE',
    '_JS_NAMED_REQUIRE_RE',
    '_JS_NS_IMPORT_RE',
    '_JS_READER_EXTS',
    '_JS_RESOLVE_EXTS',
    '_JS_RESULT_EXTS',
    '_JS_SHOULD_RE',
    '_JS_TDZ_SKIP_NODES',
    '_JS_TEST_CALL_RE',
    '_JS_TEST_DECL_RE',
    '_JS_TEST_EXTS',
    '_JS_UNDEF_CALL_RE',
    '_JS_UNDEF_EXTRA_GLOBALS',
    '_JS_UNDEF_EXTS',
    '_LEAVE_UNTOUCHED_RE',
    '_MAX_REHYDRATE_SPANS',
    '_META_INSTRUCTION_RE',
    '_NEED_RE',
    '_NESTED_BULLET_RE',
    '_NESTED_CHECKBOX_RE',
    '_NESTED_NUM_RE',
    '_NOOP_FUNC_NAMES',
    '_NO_EXISTING_FILES_LIST_TAIL_RE',
    '_NO_EXISTING_FILES_RE',
    '_ORPHAN_MICRO_FACTS_RE',
    '_PASS_RE',
    '_PLACEHOLDER_RES',
    '_PLAN_FILE_TOKEN_RE',
    '_POSITIVE_EDIT_SCOPE_RE',
    '_PREAMBLE_BARE_RE',
    '_PREAMBLE_HEAD_RE',
    '_PREAMBLE_TAIL_RE',
    '_PRIOR_WP_HEADING_RE',
    '_PY_ASSERT_ATTR_RE',
    '_PY_ASSERT_FALLBACK_RE',
    '_PY_IMPORT_RE',
    '_PY_PYTEST_CALL_RE',
    '_QUOTED_LITERAL_RES',
    '_REFERENCE_DOC_EXTS',
    '_RELATIVE_EXCLUSION_RE',
    '_REMOVE_LITERAL_RE',
    '_REMOVE_STUBS_RE',
    '_REPLACE_GAP_RE',
    '_REPLACE_VERB_RE',
    '_REQUIRE_RE',
    '_REQ_ABBREV_RE',
    '_REQ_COMMA_SPLIT_RE',
    '_REQ_EDIT_RE',
    '_REQ_LOCATION_RE',
    '_REQ_ORDER',
    '_REQ_REPORT_RE',
    '_REQ_SPLIT_RE',
    '_REVIEW_GATE_PROSE_RE',
    '_REWRITE_RE',
    '_RUNNER_WORDS',
    '_SLASH_IDENT_RE',
    '_SNAKE_RE',
    '_STUB_OK_RE',
    '_SYNTAX_WINDOW_LINES',
    '_TASK_MARKER_RE',
    '_TEST_AUTHOR_RE',
    '_TEST_DECL_RE',
    '_TK_VAR_ATTRS',
    '_TRY_NODES',
    '_VERBS',
    '_WEB_LAYOUT_TEXT_RE',
    '_WHOLE_FILE_REPLACE_RE',
    '_WINDOW_ASSIGN_RE',
    '_WORD_RE',
    '_anchors_from_text',
    '_arrow_param_false_positive',
    '_asks_file_rewrite',
    '_cjs_exported_names',
    '_clause_candidate_files',
    '_clause_kind',
    '_clause_names_file',
    '_clip_clause',
    '_copy_token_match',
    '_copy_tokens',
    '_count',
    '_created_and_edited_files',
    '_creation_contract_note',
    '_defs',
    '_deny_seed_filter',
    '_dup_counts',
    '_duplicate_object_keys',
    '_duplicate_switch_cases',
    '_duplicate_switch_cases_brace_fallback',
    '_edit_evidence_text',
    '_file_suffix',
    '_finding_region',
    '_fmt',
    '_forbids_any_existing_file',
    '_fuzzy_regions',
    '_gate_line_end',
    '_gate_payload_end',
    '_geometry_collisions',
    '_handles_import_error',
    '_imported_names',
    '_insertion_literal_on_disk',
    '_is_bare_pass_or_ellipsis',
    '_is_constraint_clause',
    '_is_js_test_file',
    '_is_main_guard',
    '_is_meta_instruction_clause',
    '_is_py_test_file',
    '_is_reference_doc',
    '_is_test_author_clause',
    '_js_arrow_param_bindings',
    '_js_assertion_count',
    '_js_binding_names',
    '_js_declared_bindings',
    '_js_free_references',
    '_js_function_arity_range',
    '_js_imported_names',
    '_js_is_strict_module',
    '_js_loop_bindings',
    '_js_mask_literals_comments',
    '_js_matching',
    '_js_param_optional_in_body',
    '_js_pattern_bindings',
    '_js_skip_literal',
    '_js_split_params',
    '_js_tdz_self_shadows',
    '_js_write_targets',
    '_ledger',
    '_literal_fuzzy_in',
    '_literal_in',
    '_literal_is_code_fragment',
    '_lost_cjs_names',
    '_lost_window_names',
    '_match_score',
    '_merge',
    '_missing_gui_imports',
    '_nested_markdown_clauses',
    '_nested_markdown_task',
    '_new_static_errors',
    '_norm_copy',
    '_norm_name',
    '_norm_rel',
    '_optional_arity_false_positive',
    '_pass_stub_count',
    '_pending_target',
    '_prose',
    '_py_assertion_count',
    '_quoted_literals',
    '_replace_pairs',
    '_requirements_from_task',
    '_resolve_rel',
    '_same_file',
    '_spans_overlap',
    '_specific_terms',
    '_split_clauses',
    '_strip_gate_telemetry',
    '_strip_lead_preamble',
    '_structured_static_errors',
    '_syntax_problem',
    '_syntax_window',
    '_term_in',
    '_test_clause_on_disk',
    '_tk_guard_state',
    '_tk_none_aliases',
    '_tk_none_var_hazards',
    '_toplevel_mainloops',
    '_unaddressed',
    '_waived_lost_exports',
    '_walk_scope',
    '_window_assigned_names',
    'auto_heal_static',
    'blanket_exempt_paths',
    'check',
    'check_citations',
    'check_coverage',
    'check_doc_grounding',
    'check_duplicate_css_js',
    'check_empty_js_tests',
    'check_fuzzy',
    'check_gui_hazards',
    'check_js_tdz',
    'check_js_undefined',
    'check_lost_exports',
    'check_lost_wiring',
    'check_moved_imports',
    'check_oversized_rewrite',
    'check_placeholders',
    'check_python_gui_hazards',
    'check_stale_references',
    'check_static',
    'check_static_js',
    'check_syntax',
    'check_test_assertions',
    'check_ungrounded_identifiers',
    'check_unread',
    'clean_task_for_coverage',
    'coverage_seeds',
    'create_targets',
    'creation_aware_frontend_errors',
    'dedupe_findings',
    'deny_paths_from_task',
    'evidence_rehydrations',
    'exclude_denied_seeds',
    'find_needs',
    'format_frontend_violations',
    'frontend_error_location',
    'gather_edit_evidence',
    'merge_unmet',
    'parse_verdict',
    'pre_edit_parse_baseline',
    'prose_shadow',
    'queued_plan_files',
    'render',
    'requirement_ledger',
    'save_failed_candidates',
    'score_candidate',
    'strip_handoff_context',
    'strip_meta_instructions',
    'strip_review_packet_context',
    'syntax_findings',
    'tracker_matches_task',
    'unmet_requirements',
    'unrequested_build_creations',
    'validate_structured_reply',
]

