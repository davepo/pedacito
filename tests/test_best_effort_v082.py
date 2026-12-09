"""Behavior-preserving exception hygiene checks for v0.8.2."""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

from pedacito.best_effort import best_effort


def test_best_effort_returns_normal_result() -> None:
    assert best_effort(lambda: "ok", logging.getLogger(__name__), "") == "ok"


def test_best_effort_uses_value_fallback_and_logs_expected_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG, logger="test.best_effort"):
        result = best_effort(
            lambda: (_ for _ in ()).throw(OSError("unavailable")),
            logging.getLogger("test.best_effort"),
            "fallback",
            context="optional read",
        )

    assert result == "fallback"
    assert "optional read failed: unavailable" in caplog.text


def test_best_effort_calls_lazy_fallback() -> None:
    called = False

    def fallback() -> str:
        nonlocal called
        called = True
        return "computed"

    result = best_effort(
        lambda: (_ for _ in ()).throw(ValueError("bad data")),
        logging.getLogger(__name__),
        fallback,
    )
    assert result == "computed"
    assert called


def test_best_effort_propagates_unexpected_and_process_control_errors() -> None:
    with pytest.raises(ValueError, match="bug"):
        best_effort(
            lambda: (_ for _ in ()).throw(ValueError("bug")),
            logging.getLogger(__name__),
            None,
            exc_types=(OSError,),
        )
    with pytest.raises(KeyboardInterrupt):
        best_effort(
            lambda: (_ for _ in ()).throw(KeyboardInterrupt()),
            logging.getLogger(__name__),
            None,
        )
    with pytest.raises(SystemExit):
        best_effort(
            lambda: (_ for _ in ()).throw(SystemExit(2)),
            logging.getLogger(__name__),
            None,
        )


def test_at_least_50_audited_silent_catches_are_narrowed_and_logged() -> None:
    root = Path(__file__).resolve().parents[1]
    target_files = (
        "pedacito/index.py",
        "pedacito/index_watcher.py",
        "pedacito/index_store.py",
        "pedacito/daemon.py",
        "pedacito/session_store.py",
        "pedacito/sessions.py",
        "pedacito/checkpoint.py",
        "pedacito/gui/jobs.py",
        "pedacito/gui/core.py",
    )
    audited = 0
    for relative in target_files:
        source = (root / relative).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=relative)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler) or not node.name:
                continue
            if isinstance(node.type, ast.Name) and node.type.id == "Exception":
                continue
            logs_expected_failure = any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr in {"debug", "warning"}
                and isinstance(child.func.value, ast.Name)
                and child.func.value.id == "logger"
                for statement in node.body
                for child in ast.walk(statement)
            )
            if logs_expected_failure:
                audited += 1

    assert audited >= 50
