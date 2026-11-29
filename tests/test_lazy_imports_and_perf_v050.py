"""WP-5004: strict lazy-loading and hot-path performance.

Covers:
- fresh-subprocess `import pedacito` / `import pedacito.cli` load no heavy
  optional dependencies (tree_sitter, requests, playwright, PIL, keyring);
- checkpoints single-pass copy+hash, manifest-backed diff, and
  `require_complete=True` integrity;
- `/api/state` stat-keyed cache hits and invalidation (PLAN.md / recent /
  backups);
- the tightened `perf_budget.json` (including `cold_import_cli_ms`).
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import quality_gate  # noqa: E402
from pedacito import checkpoints  # noqa: E402
from pedacito import workspace  # noqa: E402
from pedacito.gui import core, server  # noqa: E402

_HEAVY = (
    "tree_sitter",
    "tree_sitter_language_pack",
    "requests",
    "playwright",
    "PIL",
    "keyring",
)


# ------------------------------------------------------------- lazy imports
def _heavy_imported(import_stmt: str) -> set[str]:
    code = (
        "import sys\n"
        f"{import_stmt}\n"
        "heavy = ['tree_sitter', 'tree_sitter_language_pack', 'requests', "
        "'playwright', 'PIL', 'keyring']\n"
        "print('|'.join(m for m in heavy if m in sys.modules))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr
    return {m for m in proc.stdout.strip().split("|") if m}


@pytest.mark.parametrize("import_stmt", ["import pedacito", "import pedacito.cli"])
def test_cold_imports_load_no_heavy_modules(import_stmt):
    assert _heavy_imported(import_stmt) == set()


def test_import_pedacito_index_and_llm_defer_heavy_modules():
    # The heavy optional deps stay unloaded even for the modules that drive
    # indexing and the LLM client (they only resolve on first real use).
    for stmt in ("import pedacito.index", "import pedacito.llm"):
        assert _heavy_imported(stmt) == set()


# -------------------------------------------------- checkpoint copy + hashing
def test_copy_and_hash_atomic_is_single_pass_and_correct(tmp_path):
    src = tmp_path / "src.bin"
    src.write_bytes(b"\x00payload\xff" * 20_000)
    dest = tmp_path / "sub" / "dest.bin"

    digest = checkpoints._copy_and_hash_atomic(src, dest)

    assert digest == hashlib.sha256(src.read_bytes()).hexdigest()
    assert dest.read_bytes() == src.read_bytes()


def test_checkpoint_single_pass_and_manifest_backed_diff(tmp_path):
    (tmp_path / "a.txt").write_text("alpha\n" * 500, encoding="utf-8")
    (tmp_path / "b.txt").write_text("beta\n", encoding="utf-8")

    first = checkpoints.create_checkpoint(
        tmp_path, "cp1", require_complete=True, wal_id="wal-1")
    assert set(first["files_changed"]) == {"a.txt", "b.txt"}

    # `require_complete=True` wrote a verifiable integrity manifest.
    manifest = checkpoints.snapshot_manifest_path(tmp_path, first["id"])
    assert manifest.is_file()
    ok, reason = checkpoints.verify_recovery_snapshot(
        tmp_path, first["id"], "wal-1")
    assert ok, reason

    # The second checkpoint diffs against the parent manifest: only the file
    # that actually changed (plus the new one) is listed.
    (tmp_path / "b.txt").write_text("beta-two\n", encoding="utf-8")
    (tmp_path / "c.txt").write_text("gamma\n", encoding="utf-8")
    second = checkpoints.create_checkpoint(
        tmp_path, "cp2", require_complete=True, wal_id="wal-2")
    assert second["parent_id"] == first["id"]
    assert set(second["files_changed"]) == {"b.txt", "c.txt"}


def test_changed_paths_fast_skips_legacy_hash_when_manifest_present(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    checkpoints.create_checkpoint(tmp_path, "cp1", require_complete=True, wal_id="w")
    (tmp_path / "a.txt").write_text("two\n", encoding="utf-8")

    # The parent has a manifest, so the fast path must not fall back to the
    # legacy walk-and-hash diff.
    def boom(*_a, **_k):
        raise AssertionError("legacy _changed_paths must not run")

    monkeypatch.setattr(checkpoints, "_changed_paths", boom)
    second = checkpoints.create_checkpoint(tmp_path, "cp2")
    assert set(second["files_changed"]) == {"a.txt"}


def test_changed_paths_fast_falls_back_for_manifestless_parent(tmp_path):
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    first = checkpoints.create_checkpoint(
        tmp_path, "cp1", require_complete=True, wal_id="w")
    # Simulate a legacy snapshot: drop the manifest.
    checkpoints.snapshot_manifest_path(tmp_path, first["id"]).unlink()

    (tmp_path / "a.txt").write_text("two\n", encoding="utf-8")
    second = checkpoints.create_checkpoint(tmp_path, "cp2")
    assert set(second["files_changed"]) == {"a.txt"}


# ------------------------------------------------------- /api/state caching
def test_plan_payload_cache_hit_and_invalidation(tmp_path, monkeypatch):
    plan = tmp_path / "PLAN.md"
    plan.write_text("- [ ] task one\n", encoding="utf-8")
    monkeypatch.setattr(server.STATE, "plan_path", plan)
    monkeypatch.setattr(server.STATE, "root", tmp_path)
    monkeypatch.setattr(server.STATE, "cfg", None)

    calls: list[str] = []
    real_parse = server.jobs.parse_plan

    def counting(text):
        calls.append(text)
        return real_parse(text)

    monkeypatch.setattr(server.jobs, "parse_plan", counting)

    first = server.plan_payload()
    assert first["exists"] is True and first["tasks"]
    second = server.plan_payload()
    assert second == first
    assert len(calls) == 1                  # second call hit the cache

    # Changing the file (mtime and size) invalidates the cache.
    plan.write_text("- [ ] task one (revised, longer)\n", encoding="utf-8")
    third = server.plan_payload()
    assert third["text"] != first["text"]
    assert len(calls) == 2


def test_load_recent_cache_hit_and_invalidation(tmp_path, monkeypatch):
    real = tmp_path / "gui_recent.json"
    real.write_text(json.dumps(["/a", "/b"]), encoding="utf-8")

    class CountingFile:
        reads = 0

        def stat(self):
            return real.stat()

        def read_text(self, encoding="utf-8", **kw):
            CountingFile.reads += 1
            return real.read_text(encoding=encoding, **kw)

        def write_text(self, text, encoding="utf-8", **kw):
            real.write_text(text, encoding=encoding, **kw)

        @property
        def parent(self):
            return real.parent

    monkeypatch.setattr(core, "RECENT_FILE", CountingFile())
    monkeypatch.setattr(core, "_recent_cache", None)

    assert core.load_recent() == ["/a", "/b"]
    assert core.load_recent() == ["/a", "/b"]
    assert CountingFile.reads == 1          # second call hit the cache

    core.remember_recent("/c")
    assert core.load_recent() == ["/c", "/a", "/b"]
    assert CountingFile.reads == 1          # remember_recent refreshed the cache


def test_list_backups_cached_hit_and_invalidation(tmp_path):
    import os

    state = core.State(load_global_threads=False)
    bdir = workspace.state_dir(tmp_path, workspace.BACKUP_DIR)
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / "snap1").mkdir()

    first = state.list_backups_cached(tmp_path)
    assert {p.name for p in first} == {"snap1"}
    assert state.list_backups_cached(tmp_path) == first   # cache hit

    # A new backup changes the dir; bump the mtime deterministically so the
    # stat-keyed cache invalidates even on a coarse-mtime filesystem.
    (bdir / "snap2").mkdir()
    st = bdir.stat()
    os.utime(bdir, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    second = state.list_backups_cached(tmp_path)
    assert {p.name for p in second} == {"snap1", "snap2"}


# --------------------------------------------------------- perf_budget.json
def test_perf_budget_valid_and_tightened():
    data = quality_gate.load_perf_budget(REPO_ROOT / "perf_budget.json")
    assert data["schema_version"] == 1
    budgets = data["budgets"]
    assert budgets["cold_import_pedacito_ms"]["max_ms"] == 250
    assert budgets["cold_import_cli_ms"]["max_ms"] == 300
    assert budgets["cold_import_cli_ms"]["median_of"] == 5
    assert budgets["index_fixture_50_files_ms"]["max_ms"] == 600
    assert budgets["gui_api_state_poll_ms"]["max_ms"] == 40
    assert budgets["lean_prompt_max_tokens"]["max_tokens"] == 1450
    assert budgets["standard_gather_prompt_max_tokens"]["max_tokens"] == 3600
