"""WP-9101 scale/perf & historical direct-upgrade smoke harness tests."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path


from pedacito import migrations
from scripts.bench_index_scale import run_corpus


def test_populated_500_file_scale_perf_and_negation_pruning():
    """Verify 500+ call-heavy corpus meets save (<5000ms), refresh (<250ms), FTS, and pruning."""
    res = run_corpus(
        label="pytest_500",
        num_files=505,
        num_funcs=21,
        calls_per_fn=5,
        add_gitignore_negation=True,
    )
    assert res["actual_counts"]["files"] >= 500
    assert res["actual_counts"]["chunks"] >= 10000
    assert res["actual_counts"]["chunk_calls"] >= 50000
    in_ci = bool(os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"))
    save_budget_ms = (
        20000.0 if (in_ci and sys.platform in ("win32", "darwin"))
        else (10000.0 if in_ci else 5000.0)
    )
    refresh_budget_ms = (
        2500.0 if (in_ci and sys.platform in ("win32", "darwin"))
        else (1000.0 if in_ci else 250.0)
    )
    assert res["full_save_ms"] < save_budget_ms
    assert res["populated_refresh_ms"] < refresh_budget_ms
    assert res["fts_all_non_empty"] is True
    assert res["ignored_dirs_pruned"] is True
    assert res["ignored_traversed"] == []


def test_historical_json_era_direct_upgrade(tmp_path: Path):
    """JSON-era (v0.2.0-v0.5.4) direct migration: index.json + legacy TOML -> SQLite + idempotent reopen."""
    root = tmp_path / "json_era_repo"
    root.mkdir()
    (root / "app.py").write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")
    (root / ".pedacito.toml").write_text(
        'disable_thinking = true\npicard_mode = "concise"\n',
        encoding="utf-8",
    )
    pdc_dir = root / ".pedacito"
    pdc_dir.mkdir()
    (pdc_dir / "index.json").write_text(
        json.dumps({"version": 1, "files": {"app.py": {"summary": "Greeting helper"}}}),
        encoding="utf-8",
    )

    user_dir = tmp_path / "user_home"
    user_dir.mkdir()

    res1 = migrations.detect_and_migrate_workspace(root, user_config=user_dir / "config.toml")
    assert res1.ok is True
    db_path = pdc_dir / "index.db"
    assert db_path.exists()

    conn = sqlite3.connect(str(db_path))
    try:
        idx_names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_chunk_calls_chunk_id" in idx_names
        files_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        assert files_count >= 1
    finally:
        conn.close()

    # Idempotent second reopen
    res2 = migrations.detect_and_migrate_workspace(root, user_config=user_dir / "config.toml")
    assert res2.ok is True


def test_historical_sqlite_era_and_v081_missing_fk_index_upgrade(tmp_path: Path):
    """SQLite-era (v0.6.0-v0.9.0) & v0.8.1 missing-FK-index fixture direct upgrade + idempotent reopen."""
    from pedacito import index as index_mod
    from pedacito.config import Config

    root = tmp_path / "v081_repo"
    root.mkdir()
    (root / "mod.py").write_text("def calc(x: int) -> int:\n    return x * 2\n", encoding="utf-8")

    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    idx = index_mod.build([str(root)], cfg, root=root, summarise=False, verbose=False)
    idx.save()

    db_path = root / ".pedacito" / "index.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP INDEX IF EXISTS idx_chunk_calls_chunk_id")
        conn.commit()
    finally:
        conn.close()

    user_dir = tmp_path / "user_home_v081"
    user_dir.mkdir()

    res1 = migrations.detect_and_migrate_workspace(root, user_config=user_dir / "config.toml")
    assert res1.ok is True

    conn = sqlite3.connect(str(db_path))
    try:
        idx_names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_chunk_calls_chunk_id" in idx_names
        row = conn.execute("SELECT rel FROM files WHERE rel='mod.py'").fetchone()
        assert row is not None and row[0] == "mod.py"
    finally:
        conn.close()

    # Idempotent second reopen
    res2 = migrations.detect_and_migrate_workspace(root, user_config=user_dir / "config.toml")
    assert res2.ok is True
