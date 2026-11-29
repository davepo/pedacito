"""Regression coverage for the lazy CLI package split."""

from __future__ import annotations

import subprocess
import sys


def test_import_cli_is_lightweight_and_acyclic():
    code = (
        "import sys; import pedacito.cli; "
        "assert 'pedacito.loop' not in sys.modules; "
        "assert 'pedacito.agent' not in sys.modules; "
        "assert 'pedacito.llm' not in sys.modules; "
        "assert 'requests' not in sys.modules; "
        "assert 'tree_sitter' not in sys.modules; "
        "assert 'tree_sitter_language_pack' not in sys.modules; "
        "assert callable(pedacito.cli.main); "
        "assert callable(pedacito.cli.build_parser)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        shell=False,
    )
    assert result.returncode == 0, result.stderr


def test_cli_command_modules_import_without_cycles():
    modules = (
        "formatters",
        "cmd_run",
        "cmd_models",
        "cmd_state",
        "cmd_ops",
        "cmd_tools",
        "dispatch",
    )
    code = (
        "import importlib; "
        + "; ".join(
            f"importlib.import_module('pedacito.cli.{name}')"
            for name in modules
        )
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        shell=False,
    )
    assert result.returncode == 0, result.stderr


def test_cli_parser_import_does_not_load_command_runtime():
    code = (
        "import sys; from pedacito.cli.parser import build_parser; "
        "parser = build_parser(); "
        "assert parser.prog == 'pedacito'; "
        "assert 'pedacito.loop' not in sys.modules; "
        "assert 'pedacito.agent' not in sys.modules; "
        "assert 'pedacito.llm' not in sys.modules; "
        "assert 'pedacito.config' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        shell=False,
    )
    assert result.returncode == 0, result.stderr
