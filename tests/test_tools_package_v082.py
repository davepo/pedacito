"""WP-8201a: contract tests for the ``pedacito.tools`` package split.

The monolithic ``pedacito/tools.py`` was decomposed into ``pedacito/tools/``
without changing behaviour.  These tests pin the two things the split can
break on its own: every submodule imports on its own (no cycles), and the
package facade re-exports the exact same objects the old module exposed.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "pedacito" / "tools"
ROOT = PACKAGE.parents[1]
SUBMODULES = ("schema", "navigation", "write", "execution", "web", "mcp")

# A representative slice of every submodule's surface.  The full public API is
# much larger; these are the names imported or monkeypatched across the repo.
EXPECTED = {
    "schema": [
        "TOOL_HELP",
        "STEP_SCHEMA",
        "ACTION_PERMISSION",
        "TOOL_REASONS",
        "ToolAvailability",
        "inspect_tools",
        "schema_for",
        "schema_action_names",
        "build_gather_json_schema",
        "parse_plain_step",
        "plain_step_instructions",
        "api_injection",
        "mcp_injection",
        "BINARY_ASSET_EXTS",
        "WRITE_ACTION",
        "APPEND_ACTION",
        "RUN_ACTION",
        "RUN_TEST_ACTION",
        "MCP_CALL_ACTION",
        "FETCH_URL_ACTION",
        "WEB_SEARCH_ACTION",
    ],
    "navigation": [
        "tool_read",
        "tool_grep",
        "tool_find",
        "tool_callers",
        "tool_context",
        "tool_outline",
        "tool_usages",
        "tool_sessions",
        "tool_diff",
        "tool_todo",
        "tool_diagnose",
        "tool_api",
        "tool_lsp",
        "_scan_grep",
        "_sensitive_read_gate",
        "GREP_MAX_HITS",
        "SCRATCH_SPILL_ACTIONS",
        "spill_observation",
        "is_scratch_log",
        "read_scratch_log",
        "grep_scratch",
        "_numbered",
    ],
    "write": [
        "tool_write",
        "tool_write_chunked",
        "tool_move",
        "tool_delete",
        "tool_undo",
        "tool_codemod",
        "tool_generate_image",
        "chunk_write_content",
        "_snapshot",
        "_note_mutation",
        "_policy_denied",
    ],
    "execution": [
        "tool_run",
        "tool_run_test",
        "tool_screenshot",
        "tool_browser",
        "tool_serve",
        "dispatch",
        "_dispatch_impl",
        "_approve_command",
        "_run_gate",
        "_emit_test_result",
        "_split_command",
        "_detect_file_write_oneliner",
    ],
    "web": [
        "fetch_url",
        "web_search",
        "_web_open",
        "_web_body",
        "_ddg_results",
        "_pin_host_header",
        "_PinnedHTTPHandler",
        "_PinnedHTTPSHandler",
    ],
    "mcp": ["tool_mcp", "tool_mcp_call", "tool_mcp_code"],
}


def test_package_layout_replaces_the_monolith():
    assert not (PACKAGE.parent / "tools.py").exists()
    for name in SUBMODULES + ("__init__",):
        assert (PACKAGE / f"{name}.py").is_file(), name


def test_every_submodule_imports_in_a_fresh_interpreter():
    """A fresh process per submodule catches import cycles the in-process
    test suite would hide behind an already-loaded package."""
    code = "import importlib, sys; importlib.import_module(sys.argv[1])"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    for name in SUBMODULES:
        result = subprocess.run(
            [sys.executable, "-c", code, f"pedacito.tools.{name}"],
            cwd=ROOT, env=env, capture_output=True, text=True,
            encoding="utf-8")
        assert result.returncode == 0, (
            f"pedacito.tools.{name} did not import cleanly:\n"
            f"{result.stderr}")


def test_every_submodule_is_importable_in_process():
    for name in SUBMODULES:
        mod = importlib.import_module(f"pedacito.tools.{name}")
        assert mod.__name__ == f"pedacito.tools.{name}"


def test_schema_objects_are_reexported_identically():
    import pedacito.tools as tools
    from pedacito.tools import schema

    assert tools.STEP_SCHEMA is schema.STEP_SCHEMA
    assert tools.TOOL_HELP is schema.TOOL_HELP
    assert tools.ACTION_PERMISSION is schema.ACTION_PERMISSION


def test_key_symbols_are_reexported_identically():
    import pedacito.tools as tools

    for module_name, names in EXPECTED.items():
        module = importlib.import_module(f"pedacito.tools.{module_name}")
        for name in names:
            assert hasattr(tools, name), f"facade is missing {name}"
            assert getattr(tools, name) is getattr(module, name), (
                f"{name} must be the same object as "
                f"pedacito.tools.{module_name}.{name}")


def test_legacy_module_attributes_survive(monkeypatch):
    """Tests patch ``tools.os``, ``tools.proc``, ``tools.browser`` and friends;
    the facade must keep exposing those exact module objects."""
    import pedacito.browser
    import pedacito.proc
    import pedacito.sandbox
    import pedacito.vision
    import pedacito.tools as tools

    assert tools.os is os
    assert tools.proc is pedacito.proc
    assert tools.browser is pedacito.browser
    assert tools.vision is pedacito.vision
    assert tools.sandbox is pedacito.sandbox

    # The legacy ``tools.proc.run`` monkeypatch still reaches the module.
    monkeypatch.setattr(tools.proc, "run", lambda *a, **k: "patched")
    assert pedacito.proc.run() == "patched"


def test_monkeypatch_seam_resolves_through_the_package(monkeypatch):
    """Internal callers use ``_common._pkg_call`` so a patch on
    ``pedacito.tools`` wins over the submodule's own global, as before."""
    import pedacito.tools as tools
    from pedacito.tools import _common

    monkeypatch.setattr(tools, "_snapshot", lambda *a, **k: "patched")
    assert _common._pkg_call("_snapshot", None, None, "x", None) == "patched"

    monkeypatch.setattr(tools, "_policy_denied", lambda *a, **k: "")
    assert _common._pkg_call("_policy_denied", None, "write", "x") == ""


def test_step_schema_keeps_its_public_shape():
    import pedacito.tools as tools

    schema = tools.STEP_SCHEMA
    assert schema["type"] == "object"
    enum = schema["properties"]["action"]["enum"]
    for action in ("read", "grep", "find", "write", "append", "run",
                   "run_test"):
        assert action in enum
