"""R06 regression: graceful SQLite contention handling for `pdc index`.

With an exclusive lock held on `.pedacito/index.db` by an independent SQLite
connection, `pdc index --no-summaries .` must:

* fail closed with a nonzero exit code and one clean stderr error line --
  never a raw ``sqlite3.OperationalError`` traceback;
* leave the previously committed index untouched; and
* retry a transient lock a bounded number of times and recover once the lock
  is released, so a short-lived writer does not abort indexing.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito import sqlite_store  # noqa: E402
from pedacito.cli import common as cli_common  # noqa: E402
from pedacito.index_store import IndexStore  # noqa: E402


def _cfg_file(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    user_cfg = tmp_path / "user.toml"
    user_cfg.write_text(
        "vram_gb = 8\nrefresh_summaries = 0\nlog_sessions = false\n"
        "show_telemetry = false\nauto_micro_calibrate = false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_mod, "USER_CONFIG", user_cfg)
    monkeypatch.setattr(cli_common, "USER_CONFIG", user_cfg)
    return user_cfg


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text(
        "def old_symbol():\n    return 1\n", encoding="utf-8")
    return root


def _index_argv(root: Path, cfg_file: Path) -> list[str]:
    return ["index", str(root), "--no-summaries", "--config", str(cfg_file)]


def _short_busy_waits(monkeypatch, *, attempts: int = 2,
                      backoff: float = 0.0) -> None:
    """Keep the regression test fast while exercising the real lock path."""
    monkeypatch.setattr(sqlite_store, "BUSY_TIMEOUT_MS", 25)
    monkeypatch.setattr(sqlite_store, "BUSY_RETRY_ATTEMPTS", attempts)
    monkeypatch.setattr(sqlite_store, "BUSY_RETRY_BACKOFF_S", backoff)
    monkeypatch.setattr(sqlite_store, "BUSY_RETRY_BACKOFF_MAX_S", backoff)


def test_pdc_index_clean_error_on_exclusive_db_lock_and_recovers(
        tmp_path, monkeypatch, capsys):
    root = _project(tmp_path)
    cfg_file = _cfg_file(tmp_path, monkeypatch)
    argv = _index_argv(root, cfg_file)
    assert cli.main(argv) == 0
    capsys.readouterr()

    db = root / ".pedacito" / "index.db"
    assert db.is_file()

    # Change the source so a successful write would alter the persisted chunks.
    (root / "app.py").write_text(
        "def new_symbol():\n    return 2\n", encoding="utf-8")

    _short_busy_waits(monkeypatch, attempts=3, backoff=0.0)
    retry_waits = {"n": 0}

    def count_retry_wait(delay: float) -> None:
        retry_waits["n"] += 1

    monkeypatch.setattr(sqlite_store, "_busy_backoff_sleep", count_retry_wait)
    holder = sqlite3.connect(str(db), timeout=1)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        rc = cli.main(argv)
        captured = capsys.readouterr()
    finally:
        holder.rollback()
        holder.close()

    assert rc != 0
    # Bounded contention is proven by the exact retry budget, not a
    # load-sensitive wall-clock cutoff: 3 attempts -> 2 backoff waits, then
    # fail closed without looping or waiting on the default 5s busy timeout.
    assert retry_waits["n"] == 2, (
        f"expected bounded retries (2 waits), got {retry_waits['n']}")
    assert "Traceback" not in captured.err
    assert "sqlite3.OperationalError" not in captured.err
    lines = [ln for ln in captured.err.splitlines() if ln.strip()]
    assert len(lines) == 1, captured.err
    assert lines[0].startswith("ERROR:")
    assert "locked" in lines[0].lower()
    assert "Indexed " not in captured.err

    # Fail-closed: the previously committed index is intact, not half-written.
    with IndexStore(root, read_only=True) as store:
        names = {c.qualname for c in store.get_chunks_for_file("app.py")}
    assert "old_symbol" in names
    assert "new_symbol" not in names

    # Recovery: once the exclusive lock is gone, indexing succeeds again.
    rc2 = cli.main(argv)
    captured2 = capsys.readouterr()
    assert rc2 == 0, captured2.err
    assert "Indexed " in captured2.err
    assert "Traceback" not in captured2.err
    with IndexStore(root, read_only=True) as store:
        names = {c.qualname for c in store.get_chunks_for_file("app.py")}
    assert "new_symbol" in names


def test_pdc_index_retries_transient_lock_then_succeeds(
        tmp_path, monkeypatch, capsys):
    root = _project(tmp_path)
    cfg_file = _cfg_file(tmp_path, monkeypatch)
    argv = _index_argv(root, cfg_file)
    assert cli.main(argv) == 0
    capsys.readouterr()

    db = root / ".pedacito" / "index.db"
    (root / "app.py").write_text(
        "def recovered_symbol():\n    return 3\n", encoding="utf-8")

    _short_busy_waits(monkeypatch, attempts=3, backoff=0.01)
    holder = sqlite3.connect(str(db), timeout=1)
    holder.execute("BEGIN EXCLUSIVE")
    retries = {"n": 0}
    real_sleep = sqlite_store._busy_backoff_sleep

    def release_lock_on_retry(delay: float) -> None:
        retries["n"] += 1
        if holder.in_transaction:
            holder.rollback()
        real_sleep(delay)

    monkeypatch.setattr(sqlite_store, "_busy_backoff_sleep",
                        release_lock_on_retry)
    try:
        rc = cli.main(argv)
        captured = capsys.readouterr()
    finally:
        if holder.in_transaction:
            holder.rollback()
        holder.close()

    assert rc == 0, captured.err
    assert retries["n"] >= 1, "the transient lock should have been retried"
    assert "Traceback" not in captured.err
    assert "Indexed " in captured.err
    with IndexStore(root, read_only=True) as store:
        names = {c.qualname for c in store.get_chunks_for_file("app.py")}
    assert "recovered_symbol" in names


def test_get_index_commands_report_clean_lock_error_and_recover(
        tmp_path, monkeypatch, capsys):
    """The shared `_get_index` surfaces (map/engine and context/light) must
    also fail cleanly under the same lock contention, not traceback."""
    cfg_file = _cfg_file(tmp_path, monkeypatch)
    for command in ("map", "context"):
        root = tmp_path / command / "project"
        root.mkdir(parents=True)
        (root / "app.py").write_text(
            "def old_symbol():\n    return 1\n", encoding="utf-8")
        assert cli.main(_index_argv(root, cfg_file)) == 0
        capsys.readouterr()

        db = root / ".pedacito" / "index.db"
        (root / "app.py").write_text(
            "def refreshed_symbol():\n    return 2\n", encoding="utf-8")
        _short_busy_waits(monkeypatch, attempts=2, backoff=0.0)
        holder = sqlite3.connect(str(db), timeout=1)
        try:
            holder.execute("BEGIN EXCLUSIVE")
            rc = cli.main([command, str(root), "--config", str(cfg_file)])
            captured = capsys.readouterr()
        finally:
            holder.rollback()
            holder.close()

        assert rc != 0, (command, captured.err)
        assert "Traceback" not in captured.err
        assert "sqlite3.OperationalError" not in captured.err
        error_lines = [ln for ln in captured.err.splitlines()
                       if ln.strip().startswith("ERROR:")]
        assert error_lines, (command, captured.err)
        assert "locked" in error_lines[-1].lower()

        rc2 = cli.main([command, str(root), "--config", str(cfg_file)])
        captured2 = capsys.readouterr()
        assert rc2 == 0, (command, captured2.err)
        assert "Traceback" not in captured2.err
        with IndexStore(root, read_only=True) as store:
            names = {c.qualname for c in store.get_chunks_for_file("app.py")}
        assert "refreshed_symbol" in names
