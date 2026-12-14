"""WP-9022a: behavior-preserving structural decomposition & state hygiene.

Covers the three backend deliverables of the structural hygiene pass:

1. `pedacito.verify` package split with a 100% backwards-compatible facade
   (every public AND private symbol re-exported, cross-submodule monkeypatch
   compatibility preserved).
2. `TaskRunContext` isolation (`detach_task_context` never aliases the parent's
   mutable blackboard across `copy.copy(cfg)`) and `LoopServices` DI
   (resolution + monkeypatch compatibility + reduced `_loop_attr`/`_agent_attr`).
3. Bounded global caches (`_FILE_LOCKS`, `_SESSION_ACK`, `_STATUS_CACHE`) and a
   `chunker_ts` that no longer toggles the process-wide GC.
"""

from __future__ import annotations

import copy
import gc
from pathlib import Path

import pytest


# --------------------------------------------------------------------------- #
# 1. verify package split + backwards-compatible facade
# --------------------------------------------------------------------------- #

def test_verify_is_a_package_with_four_domain_submodules():
    import pedacito.verify as verify
    assert verify.__file__.endswith("__init__.py")
    for sub in ("common", "frontend", "desktop", "requirements"):
        mod = __import__(f"pedacito.verify.{sub}", fromlist=[sub])
        assert mod is not None


def test_verify_reexports_public_and_private_symbols():
    """Every symbol the old single-module `verify` exposed (including the
    private helpers and re-exported `edits` collaborators tests reach into)
    must still be reachable on `pedacito.verify`."""
    import pedacito.verify as verify
    # public entry points + checks
    for name in (
        "Finding", "Requirement", "RequirementTracker", "check", "render",
        "score_candidate", "parse_verdict", "validate_structured_reply",
        "VERIFIER_SYSTEM", "check_syntax", "syntax_findings", "check_static",
        "auto_heal_static", "check_static_js", "check_js_undefined",
        "check_js_tdz", "check_empty_js_tests", "check_test_assertions",
        "creation_aware_frontend_errors", "frontend_error_location",
        "format_frontend_violations", "pre_edit_parse_baseline",
        "queued_plan_files", "save_failed_candidates",
        "unrequested_build_creations", "check_python_gui_hazards",
        "check_gui_hazards", "check_doc_grounding", "check_placeholders",
        "check_unread", "check_stale_references", "check_moved_imports",
        "check_lost_wiring", "check_lost_exports", "check_duplicate_css_js",
        "check_oversized_rewrite", "check_citations",
        "check_ungrounded_identifiers", "prose_shadow",
        "strip_meta_instructions", "strip_handoff_context",
        "strip_review_packet_context", "deny_paths_from_task",
        "blanket_exempt_paths", "create_targets", "requirement_ledger",
        "check_coverage", "coverage_seeds", "unmet_requirements",
        "merge_unmet", "dedupe_findings", "gather_edit_evidence",
        "check_fuzzy", "find_needs", "evidence_rehydrations",
        "clean_task_for_coverage",
        # re-exported edits collaborators
        "Result", "parse_edits", "StructuredEdit", "StructuredIntent",
        "locate", "materialize_structured_edits",
        # constants
        "REQ_UNLOCATED", "REQ_LOCATED", "REQ_READ", "REQ_EDITED",
        "REQ_VERIFIED", "REQ_REPORTED", "UNLOCATED", "LOCATED", "READ",
        "EDITED", "VERIFIED", "REPORTED", "BUILD_TOOL_BASENAMES",
        # private helpers tests reach into directly
        "_prose", "_REQ_EDIT_RE", "_REQ_REPORT_RE", "_clip_clause",
        "_CITE_RES", "_WORD_RE", "_file_suffix", "_syntax_problem",
        "_same_file", "_spans_overlap", "_edit_evidence_text",
        "_duplicate_switch_cases", "_duplicate_switch_cases_brace_fallback",
        "_js_function_arity_range", "_optional_arity_false_positive",
        "_forbids_any_existing_file", "_deny_seed_filter",
        "_is_test_author_clause", "_TEST_DECL_RE", "_requirements_from_task",
        "_literal_in", "_specific_terms", "_forbids_any_existing_file",
    ):
        assert hasattr(verify, name), f"pedacito.verify is missing {name!r}"


def test_verify_cross_submodule_monkeypatch_compat(monkeypatch):
    """Monkeypatching a collaborator on `pedacito.verify` must affect internal
    cross-submodule callers exactly as it did in the single-module file."""
    import pedacito.verify as verify

    calls = {"coverage": 0}
    monkeypatch.setattr(verify, "check_citations", lambda agent, reply: [])
    monkeypatch.setattr(verify, "check_ungrounded_identifiers",
                        lambda agent, reply, task: [])

    def _coverage(task, reply, edits):
        calls["coverage"] += 1
        return []

    monkeypatch.setattr(verify, "check_coverage", _coverage)

    class _Agent:
        pass

    agent = _Agent()
    verify.prose_shadow(agent, "explain this", "some reply", read_only=True)
    assert calls["coverage"] == 0
    verify.prose_shadow(agent, "explain this", "some reply", read_only=False)
    assert calls["coverage"] == 1


def test_verify_entry_point_check_runs():
    import pedacito.verify as verify

    class _Agent:
        index = None
        requirements = None

    class _Result:
        ok = True
        file = "a.py"
        after = "x = 1\n"
        before = ""
        diff = ""
        renames_from = ()

    findings = verify.check(_Agent(), "add a value", "", [_Result()])
    assert isinstance(findings, list)


# --------------------------------------------------------------------------- #
# 2. TaskRunContext isolation + LoopServices DI
# --------------------------------------------------------------------------- #

def test_task_context_and_detach_isolate_mutable_blackboard():
    from pedacito.loop.types import (
        TaskRunContext, detach_task_context, task_context,
    )

    class Cfg:
        pass

    cfg = Cfg()
    ctx = task_context(cfg)
    assert isinstance(ctx, TaskRunContext)
    assert task_context(cfg) is ctx  # cached

    ctx.extra["scratch"] = [1, 2, 3]

    child_cfg = copy.copy(cfg)
    child_ctx = detach_task_context(child_cfg)
    assert isinstance(child_ctx, TaskRunContext)
    assert child_ctx is not ctx
    # mutable extra dict is copied, not aliased
    assert child_ctx.extra == {"scratch": [1, 2, 3]}
    assert child_ctx.extra is not ctx.extra
    # shared coordination primitives carry over
    ev = object()
    ctx.cancel_event = ev
    child2 = detach_task_context(cfg)
    assert child2.cancel_event is ev


def test_loop_services_resolution_and_monkeypatch(monkeypatch):
    import pedacito.loop as loop
    from pedacito.loop.types import LoopServices

    svc = LoopServices()

    def original(x):
        return x + 1

    svc.register("_wp9022a_test_helper", original)
    assert svc._wp9022a_test_helper(1) == 2

    # monkeypatch on pedacito.loop is honoured at call time
    monkeypatch.setattr(loop, "_wp9022a_test_helper", lambda x: x + 100,
                        raising=False)
    assert svc._wp9022a_test_helper(1) == 101
    assert svc.resolve("_wp9022a_test_helper", original)(1) == 101


def test_loop_services_agent_first_resolution(monkeypatch):
    import pedacito.agent as agent
    from pedacito.loop.types import LoopServices

    svc = LoopServices()
    svc.register("_wp9022a_agent_helper", lambda r: ["loop-default"],
                 agent=True)

    # agent-first: a monkeypatched pedacito.agent attribute wins over the
    # registered loop default.
    monkeypatch.setattr(agent, "_wp9022a_agent_helper", lambda r: ["agent"],
                        raising=False)
    assert svc._wp9022a_agent_helper("x") == ["agent"]
    assert svc.resolve("_wp9022a_agent_helper")("x") == ["agent"]


def test_loop_attr_agent_attr_call_site_reduction():
    """ARCH-24: the scattered `_loop_attr`/`_agent_attr` sys.modules lookups are
    retired in favour of `LoopServices` (target: >75% reduction)."""
    root = Path(__file__).resolve().parents[1] / "pedacito" / "loop"
    files = [p for p in root.rglob("*.py") if "__pycache__" not in str(p)]
    total = 0
    remaining = 0
    for p in files:
        src = p.read_text(encoding="utf-8")
        # count call sites (not the definitions / thin wrappers in types.py)
        for line in src.splitlines():
            s = line.strip()
            if "_loop_attr(" in s or "_agent_attr(" in s:
                total += 1
                if not (s.startswith("def _loop_attr") or
                        s.startswith("def _agent_attr") or
                        "_DEFAULT_SERVICES.resolve" in s or
                        "return _DEFAULT_SERVICES" in s or
                        "``_loop_attr" in s):
                    remaining += 1
    # Baseline was ~383 call sites; a >75% reduction means fewer than ~96.
    assert remaining < 96, f"only {remaining} raw _loop_attr/_agent_attr call sites reduced"


# --------------------------------------------------------------------------- #
# 3. State hygiene: bounded caches + no process-wide GC toggle
# --------------------------------------------------------------------------- #

def test_file_locks_weak_value_dict_gc(tmp_path):
    import pedacito.workspace as workspace

    p = tmp_path / "sub" / "state.json"
    lock = workspace._file_lock(p)
    assert isinstance(lock, workspace._FileLockObj)
    key = workspace._norm_path_key(p)
    assert key in workspace._FILE_LOCKS

    # drop the strong reference: the weak-valued entry must be collected
    del lock
    gc.collect()
    assert key not in workspace._FILE_LOCKS


def test_file_lock_obj_context_manager():
    import pedacito.workspace as workspace

    lock = workspace._FileLockObj()
    with lock:
        assert lock.locked
    assert not lock.locked


def test_session_ack_lru_cap():
    import pedacito.security as security

    with security._ACK_LOCK:
        security._SESSION_ACK.clear()
        for i in range(security._SESSION_ACK_MAX + 100):
            security._SESSION_ACK[f"root-{i}"] = set()
            security._ack_touch(f"root-{i}")
        assert len(security._SESSION_ACK) == security._SESSION_ACK_MAX
        security._SESSION_ACK.clear()


def test_status_cache_lru_cap_and_ttl_prune():
    import time
    import pedacito.security as security

    with security._STATUS_LOCK:
        security._STATUS_CACHE.clear()
        for i in range(security._STATUS_CACHE_MAX + 50):
            security._STATUS_CACHE[f"root-{i}"] = (time.monotonic(), {"i": i})
            security._status_touch(f"root-{i}")
        assert len(security._STATUS_CACHE) == security._STATUS_CACHE_MAX

        # TTL prune drops expired entries
        security._STATUS_CACHE.clear()
        security._STATUS_CACHE["old"] = (
            time.monotonic() - security._STATUS_PRUNE_TTL - 10, {})
        security._STATUS_CACHE["new"] = (time.monotonic(), {})
        security._status_prune()
        assert "old" not in security._STATUS_CACHE
        assert "new" in security._STATUS_CACHE
        security._STATUS_CACHE.clear()


def test_chunker_ts_does_not_toggle_global_gc():
    import pedacito.chunker_ts as chunker_ts

    before = gc.isenabled()
    with chunker_ts.ts_nodes():
        assert gc.isenabled() is before
    assert gc.isenabled() is before
    assert chunker_ts._GC_DEPTH == 0


def test_chunker_ts_parse_still_works():
    import pedacito.chunker_ts as chunker_ts

    if not chunker_ts.TS_AVAILABLE:
        pytest.skip("tree-sitter unavailable")
    src = "export function greet(name) {\n  return `hi ${name}`;\n}\n"
    chunks = chunker_ts.chunk_file_ts("m.js", src, ".js")
    assert any(c.qualname == "greet" for c in chunks)
