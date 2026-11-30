"""WP-5002A: Fresh-subprocess import, acyclic DAG, and monkeypatch compatibility tests
for the decomposed pedacito.loop package and pedacito.agent re-export shim.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

SUBMODULES = (
    "pedacito.loop.types",
    "pedacito.loop.context",
    "pedacito.loop.verify",
    "pedacito.loop.gather",
    "pedacito.loop.answer",
    "pedacito.loop.repair",
    "pedacito.loop.agent_core",
    "pedacito.loop.planner",
    "pedacito.loop.orchestrator",
)


@pytest.mark.parametrize(
    "module_name",
    ("pedacito.loop", "pedacito.agent", *SUBMODULES),
)
def test_fresh_subprocess_import_without_cycles(module_name: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", f"import {module_name}"],
        cwd=str(REPO_ROOT),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"Failed to import {module_name} in fresh subprocess:\n"
        f"STDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    )


def test_loop_package_internal_imports_are_acyclic() -> None:
    pkg_dir = REPO_ROOT / "pedacito" / "loop"
    mod_names = {p.stem for p in pkg_dir.glob("*.py") if p.stem != "__init__"}
    graph: dict[str, set[str]] = {m: set() for m in mod_names}

    for p in sorted(pkg_dir.glob("*.py")):
        if p.stem == "__init__":
            continue
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                if node.module and node.module in mod_names:
                    graph[p.stem].add(node.module)
                elif node.module is None:
                    for alias in node.names:
                        if alias.name in mod_names:
                            graph[p.stem].add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "pedacito.agent", (
                    f"{p.name} must not import pedacito.agent at module level"
                )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "pedacito.agent", (
                        f"{p.name} must not import pedacito.agent at module level"
                    )

    # Topological cycle check (DFS 3-color)
    state: dict[str, int] = {}  # 0/absent=unvisited, 1=visiting, 2=done

    def dfs(u: str, stack: list[str]) -> None:
        state[u] = 1
        for v in sorted(graph[u]):
            if state.get(v) == 1:
                cycle = " -> ".join(stack[stack.index(v) :] + [v])
                raise AssertionError(f"Cycle detected in pedacito.loop: {cycle}")
            if state.get(v, 0) == 0:
                dfs(v, stack + [v])
        state[u] = 2

    for m in sorted(mod_names):
        if state.get(m, 0) == 0:
            dfs(m, [m])


def test_backwards_compatible_reexports() -> None:
    from pedacito import agent as agent_mod
    from pedacito import loop as loop_mod

    expected_loop_symbols = (
        "FailureIdentity",
        "FailureDiff",
        "TaskResult",
        "_RedRun",
        "_LSPGate",
        "run_verify",
        "_run_tests",
        "generate_tasks",
        "write_plan",
        "emit_plan_updated",
        "run_task",
        "_run_task_once",
        "_run_ladder",
        "_run_interleaved_task",
        "run_investigation_task",
        "run_loop",
        "install_modules",
        "failure_identities",
        "classify_failures",
        "traceback_repair_packet",
        "distill_repair_lesson",
        "evaluate_mode_suitability",
        "detect_complex_scaffold",
        "hybrid_active",
        "ensure_run_budget",
    )
    for sym in expected_loop_symbols:
        assert hasattr(loop_mod, sym), f"pedacito.loop missing {sym}"

    expected_agent_symbols = (
        "Agent",
        "EvidenceSpan",
        "EvidenceStore",
        "_PackItem",
        "sha256_text",
        "GATHER_BASE",
        "RANKED_HINT",
        "TOOL_HELP",
        "ANSWER_SYSTEM",
        "EDIT_FORMAT",
        "parse_edit_intents",
        "_unusable_continuation",
        "_subtract_spans",
        "_first_seen_spans",
        "_fold_spans",
        "_delivered_end",
        "_evict_duplicate_reads",
        "_evict_overflow_turns",
        "_trim_gathered",
        "_compact",
        "_compact_result_marker",
        "_detect_oscillation",
        "_oscillation_key",
        "_gate_flagged_files",
        "dispatch",
        "time",
    )
    for sym in expected_agent_symbols:
        assert hasattr(agent_mod, sym), f"pedacito.agent missing {sym}"


def test_live_monkeypatch_dispatch_through_loop_and_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pedacito import agent as agent_mod
    from pedacito import loop as loop_mod
    from pedacito.config import Config

    calls: list[str] = []
    monkeypatch.setattr(
        loop_mod, "_new_static_errors", lambda *a, **k: calls.append("static") or []
    )
    monkeypatch.setattr(
        loop_mod, "_new_frontend_errors", lambda *a, **k: calls.append("frontend") or []
    )
    monkeypatch.setattr(
        loop_mod, "_new_contract_errors", lambda *a, **k: calls.append("contract") or []
    )
    monkeypatch.setattr(
        loop_mod, "_new_dom_errors", lambda *a, **k: calls.append("dom") or []
    )
    monkeypatch.setattr(
        loop_mod,
        "_run_tests",
        lambda *a, **k: calls.append("tests") or (True, "1 passed", "pytest -q"),
    )

    cfg = Config()
    cfg.verify_tests = True
    cfg.allow_shell = True
    cfg.repair_rounds = 0
    cfg.log_events = False
    cfg.backup = False

    class _Idx:
        root = tmp_path
        files: list[str] = []

    a = agent_mod.Agent(_Idx(), None, cfg)
    _res, _rep, tests_ok, _pre = loop_mod._post_edit_tests(
        tmp_path, cfg, a, _Idx(), "fix x", [], "reply", None, None, ["a.py"]
    )
    assert tests_ok is True
    assert calls == ["static", "frontend", "contract", "dom", "tests"]
