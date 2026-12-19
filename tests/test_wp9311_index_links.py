"""WP-9311 (11A): additive symbol_edges schema, incremental links, lexical fallback,
git HEAD reconciliation, and 1k+ file scale recall/latency verification.
"""
from __future__ import annotations

import ast
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod
from pedacito import migrations
from pedacito.chunker import Chunk
from pedacito.config import Config
from pedacito.index_store import INDEX_DB_SCHEMA_VERSION, INDEX_DB_USER_VERSION, IndexStore


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def _make_v092_db(root: Path, files: dict[str, str]) -> Path:
    """Create a realistic v0.9.2 ``index.db`` (v1 schema, user_version=2, no ``symbol_edges``)."""
    _write_tree(root, files)
    cfg = Config()
    idx = index_mod.build([str(root)], cfg, client=None, root=root,
                          summarise=False, verbose=False)
    idx.file_summaries[next(iter(files))] = "Preserved v0.9.2 summary."
    idx.save()
    db_path = root / ".pedacito" / "index.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP TABLE IF EXISTS symbol_edges")
        conn.execute("PRAGMA user_version = 2")
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', '1')"
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _git(root: Path, *args: str) -> str:
    exe = shutil.which("git")
    assert exe is not None, "git executable required for branch switch test"
    proc = subprocess.run(
        [exe, *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


# ---------------------------------------------------------------------------
# 1. v0.9.2 index.db compatibility (read-only, read-write, and migrations)
# ---------------------------------------------------------------------------

def test_v092_index_db_opens_cleanly_readonly_and_readwrite(tmp_path):
    db_path = _make_v092_db(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/core.py": "def compute_core(x):\n    return x + 1\n",
        "pkg/app.py": (
            "from pkg.core import compute_core\n\n"
            "def run_app(x):\n"
            "    return compute_core(x)\n"
        ),
        "tests/test_core.py": (
            "from pkg.core import compute_core\n\n"
            "def test_compute():\n"
            "    assert compute_core(1) == 2\n"
        ),
    })
    before_bytes = db_path.read_bytes()

    # 1. Read-only open on v0.9.2 DB must not write or fail on missing symbol_edges.
    with IndexStore(tmp_path, read_only=True) as ro_store:
        assert ro_store.get_edges_for_file("pkg/core.py") == []
        assert ro_store.get_all_edges() == []
        ro_files = ro_store.list_files()
        assert "pkg/core.py" in ro_files
        assert ro_store.search_fts("compute_core")
    assert db_path.read_bytes() == before_bytes

    # 2. Index.load() + related_files() on v0.9.2 DB works read-only via fallbacks.
    loaded = index_mod.Index.load(tmp_path)
    assert loaded is not None
    rel = loaded.related_files("pkg/core.py")
    rel_files = {r["file"] for r in rel}
    assert "pkg/app.py" in rel_files
    assert "tests/test_core.py" in rel_files

    # 3. Read-write open additively creates symbol_edges without wiping existing rows.
    with IndexStore(tmp_path, read_only=False) as rw_store:
        tables = {
            r[0] for r in rw_store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "symbol_edges" in tables
        assert rw_store.stats().file_count == len(ro_files)
        assert rw_store.stats().schema_version == INDEX_DB_SCHEMA_VERSION
        uv = rw_store._conn.execute("PRAGMA user_version").fetchone()[0]
        assert uv == INDEX_DB_USER_VERSION
        meta = rw_store.get_file_meta("pkg/core.py")
        assert meta is not None


def test_v092_to_v093_migration_is_non_destructive_and_idempotent(tmp_path, monkeypatch):
    from pedacito import config as config_mod
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "home" / "config.toml")

    proj = tmp_path / "proj"
    _make_v092_db(proj, {
        "alpha.py": "def alpha_fn():\n    return 42\n",
        "beta.py": "from alpha import alpha_fn\n\ndef beta_fn():\n    return alpha_fn()\n",
    })

    det = migrations.detect_index_format(proj)
    assert det.format == "sqlite_needs_upgrade"
    assert det.needs_migration is True
    assert "symbol_edges" in det.details["db"]["missing_tables"]

    res1 = migrations.detect_and_migrate_workspace(proj, refresh_index=False)
    assert res1.ok is True
    assert res1.changed is True
    assert res1.detection_after is not None
    assert res1.detection_after.index.format == "sqlite"
    assert res1.detection_after.index.needs_migration is False
    assert res1.detection_after.index.details["db"]["missing_tables"] == []

    # Preserved existing data & summaries
    reopened = index_mod.Index.load(proj)
    assert reopened is not None
    assert reopened.file_summaries.get("alpha.py") == "Preserved v0.9.2 summary."
    assert reopened.find_symbol("alpha_fn")

    # Second run is a clean idempotent no-op
    res2 = migrations.detect_and_migrate_workspace(proj, refresh_index=False)
    assert res2.ok is True
    assert res2.changed is False
    assert res2.backups == []


# ---------------------------------------------------------------------------
# 2. related_files(): callers, dependencies, test links, lexical fallback
# ---------------------------------------------------------------------------

def test_related_files_returns_callers_deps_tests_and_lexical_fallback(
    tmp_path, monkeypatch
):
    _write_tree(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/crypto.py": "def digest_payload(data):\n    return len(data)\n",
        "pkg/auth.py": (
            "from pkg.crypto import digest_payload\n\n"
            "def verify_session_token(tok):\n"
            "    return digest_payload(tok) > 0\n"
        ),
        "pkg/api.py": (
            "from pkg.auth import verify_session_token\n\n"
            "def handle_request(tok):\n"
            "    return verify_session_token(tok)\n"
        ),
        "tests/test_auth.py": (
            "from pkg.auth import verify_session_token\n\n"
            "def test_ok():\n"
            "    assert verify_session_token('abc')\n"
        ),
        # No import/call AST edge to pkg/auth.py, but mentions symbol + stem lexically.
        "pkg/auth_audit_notes.py": (
            "def format_audit_line():\n"
            "    # references verify_session_token without importing\n"
            "    return 'verify_session_token'\n"
        ),
    })
    cfg = Config()
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)

    # Eager index query
    related = idx.related_files("pkg/auth.py", max_results=12)
    by_file = {r["file"]: r for r in related}
    assert "tests/test_auth.py" in by_file
    assert by_file["tests/test_auth.py"]["relation"] == "test"
    assert "pkg/api.py" in by_file
    assert by_file["pkg/api.py"]["relation"] in ("caller", "importer")
    assert "pkg/crypto.py" in by_file
    assert by_file["pkg/crypto.py"]["relation"] in ("dependency", "callee")
    assert "pkg/auth_audit_notes.py" in by_file
    assert by_file["pkg/auth_audit_notes.py"]["source"] == "lexical"

    # Lazy Index.load() must use persisted symbol_edges + FTS without get_all_chunks()
    get_all_calls = 0
    orig_get_all = IndexStore.get_all_chunks

    def spy_get_all(self):
        nonlocal get_all_calls
        get_all_calls += 1
        return orig_get_all(self)

    monkeypatch.setattr(IndexStore, "get_all_chunks", spy_get_all)
    lazy = index_mod.Index.load(tmp_path)
    assert lazy is not None
    lazy_related = lazy.related_files("pkg/auth.py", max_results=12)
    assert get_all_calls == 0
    lazy_files = {r["file"] for r in lazy_related}
    assert {"tests/test_auth.py", "pkg/api.py", "pkg/crypto.py", "pkg/auth_audit_notes.py"} <= lazy_files


def test_related_files_lexical_fallback_when_ast_edges_incomplete(tmp_path):
    # Pure reference / incomplete AST scenario: zero import or call edges.
    _write_tree(tmp_path, {
        "billing_engine.txt": "invoice_reconciler calculate_ledger_balance\n",
        "billing_report.md": "# Billing Report\nUses calculate_ledger_balance.\n",
        "unrelated.md": "# Cooking\nPasta recipe.\n",
    })
    idx = index_mod.build([str(tmp_path)], Config(), client=None, root=tmp_path,
                          summarise=False, verbose=False)
    related = idx.related_files("billing_engine.txt", max_results=5)
    assert related
    assert related[0]["file"] == "billing_report.md"
    assert related[0]["source"] == "lexical"
    assert all(r["file"] != "unrelated.md" for r in related)


# ---------------------------------------------------------------------------
# 3. Incremental edge updates: edit, rename, delete, branch switch, flag gating
# ---------------------------------------------------------------------------

def test_no_eager_full_repo_ast_reparse_when_retrieval_dep_links_false(
    tmp_path, monkeypatch
):
    _write_tree(tmp_path, {
        "a.py": "def fa():\n    return 1\n",
        "b.py": "from a import fa\n\ndef fb():\n    return fa()\n",
        "c.py": "def fc():\n    return 3\n",
    })
    cfg = Config()
    cfg.retrieval_dep_links = False  # type: ignore[attr-defined]

    parse_calls = 0
    orig_parse = ast.parse

    def counting_parse(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse(*args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting_parse)
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)
    # Exactly one AST parse per Python file during build (zero extra passes).
    assert parse_calls == 3

    parse_calls = 0
    (tmp_path / "b.py").write_text(
        "from c import fc\n\ndef fb():\n    return fc()\n",
        encoding="utf-8",
    )
    index_mod.reindex_file(idx, "b.py", cfg, save=True)
    # Incremental reindex parses only the 1 changed file.
    assert parse_calls == 1


def test_incremental_edges_on_edit_replace_rename_and_delete(tmp_path):
    _write_tree(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/auth.py": "def check_auth():\n    return True\n",
        "pkg/cache.py": "def read_cache():\n    return None\n",
        "pkg/api.py": (
            "from pkg.auth import check_auth\n\n"
            "def endpoint():\n"
            "    return check_auth()\n"
        ),
    })
    cfg = Config()
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)
    assert any(r["file"] == "pkg/api.py" for r in idx.related_files("pkg/auth.py"))

    # 1. Edit pkg/api.py to call pkg/cache.py instead of pkg/auth.py
    (tmp_path / "pkg/api.py").write_text(
        "from pkg.cache import read_cache\n\n"
        "def endpoint():\n"
        "    return read_cache()\n",
        encoding="utf-8",
    )
    index_mod.reindex_file(idx, "pkg/api.py", cfg, save=True)
    assert not any(r["file"] == "pkg/api.py" for r in idx.related_files("pkg/auth.py"))
    assert any(r["file"] == "pkg/api.py" for r in idx.related_files("pkg/cache.py"))
    with IndexStore(tmp_path, read_only=True) as store:
        edges = store.get_edges_for_file("pkg/api.py")
        assert all(dst != "pkg/auth.py" for _s, dst, _k, _sym in edges)
        assert any(dst == "pkg/cache.py" for _s, dst, _k, _sym in edges)

    # 2. Direct replace_file() updates edges in memory immediately
    idx.replace_file(
        "pkg/api.py",
        [Chunk(file="pkg/api.py", qualname="endpoint", kind="function",
               start=1, end=3, calls=["check_auth"], sha="xyz")],
        imports=["pkg.auth"],
    )
    assert any(r["file"] == "pkg/api.py" for r in idx.related_files("pkg/auth.py"))
    assert not any(r["file"] == "pkg/api.py" for r in idx.related_files("pkg/cache.py"))

    # 3. Rename pkg/api.py -> pkg/gateway.py detected by stale()
    api_text = (tmp_path / "pkg/api.py").read_text(encoding="utf-8")
    (tmp_path / "pkg/api.py").unlink()
    (tmp_path / "pkg/gateway.py").write_text(api_text, encoding="utf-8")
    gen_before = idx.generation
    changed, missing = idx.stale()
    assert "pkg/api.py" in missing
    assert "pkg/gateway.py" in idx.added_files
    assert ("pkg/api.py", "pkg/gateway.py") in idx.renamed_files
    assert idx.generation > gen_before
    # Stale edges from pkg/api.py were retired immediately by stale()
    assert not any(r["file"] == "pkg/api.py" for r in idx.related_files("pkg/auth.py"))

    idx.forget("pkg/api.py")
    index_mod.reindex_file(idx, "pkg/gateway.py", cfg, save=False)
    idx.save_files(["pkg/api.py", "pkg/gateway.py"])
    assert any(r["file"] == "pkg/gateway.py" for r in idx.related_files("pkg/cache.py"))

    # 4. Delete pkg/gateway.py -> stale() detects missing, retires edges, save_files cleans DB
    (tmp_path / "pkg/gateway.py").unlink()
    gen_before_del = idx.generation
    changed, missing = idx.stale()
    assert "pkg/gateway.py" in missing
    assert idx.generation > gen_before_del
    assert not any(r["file"] == "pkg/gateway.py" for r in idx.related_files("pkg/cache.py"))
    idx.forget("pkg/gateway.py")
    idx.save_files(["pkg/gateway.py"])
    with IndexStore(tmp_path, read_only=True) as store:
        assert store.get_edges_for_file("pkg/gateway.py") == []


def test_reconcile_git_head_and_stale_detect_branch_switch(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test User")

    _write_tree(tmp_path, {
        "core.py": "def core_fn():\n    return 1\n",
        "main_only.py": "from core import core_fn\n\ndef main_use():\n    return core_fn()\n",
    })
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "main commit")

    _git(tmp_path, "checkout", "-b", "feature")
    (tmp_path / "main_only.py").unlink()
    _write_tree(tmp_path, {
        "core.py": "def core_fn():\n    return 2\n",
        "feature_only.py": "from core import core_fn\n\ndef feat_use():\n    return core_fn()\n",
    })
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "feature commit")

    # Start on main and build index
    _git(tmp_path, "checkout", "main")
    cfg = Config()
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)
    idx.file_summaries["core.py"] = "Main core summary."
    assert any(r["file"] == "main_only.py" for r in idx.related_files("core.py"))

    # Switch branch to feature
    _git(tmp_path, "checkout", "feature")
    gen0 = idx.generation
    info = idx.reconcile_git_head(tmp_path)
    assert info["changed_head"] is True
    assert idx.generation > gen0
    assert "core.py" in info["changed"]
    assert "main_only.py" in info["missing"]
    assert "feature_only.py" in info["added"]
    # Stale summary & stale edges from main_only.py were retired
    assert "core.py" not in idx.file_summaries
    assert not any(r["file"] == "main_only.py" for r in idx.related_files("core.py"))

    # Second reconcile with no further changes is idempotent
    gen1 = idx.generation
    info2 = idx.reconcile_git_head(tmp_path)
    assert info2["changed_head"] is False
    assert idx.generation == gen1

    # Same-SHA branch switch is also detected via branch name
    _git(tmp_path, "checkout", "-b", "feature-copy")
    info3 = idx.reconcile_git_head(tmp_path)
    assert info3["changed_head"] is True
    assert idx.generation > gen1


# ---------------------------------------------------------------------------
# 4. Synthetic 1,000+ file tree (scalable to 10k) recall, startup & edit speed
# ---------------------------------------------------------------------------

def _build_synthetic_repo(root: Path, n_modules: int = 400) -> list[tuple[str, str, str]]:
    """Create a synthetic tree of ``3 * n_modules`` files (module, caller, test)
    returning ground-truth ``(module_rel, caller_rel, test_rel)`` triples."""
    triples: list[tuple[str, str, str]] = []
    for i in range(n_modules):
        pkg = f"pkg_{i // 50:02d}"
        mod_rel = f"{pkg}/mod_{i:04d}.py"
        caller_rel = f"{pkg}/caller_{i:04d}.py"
        test_rel = f"tests/test_mod_{i:04d}.py"
        mod_src = (
            f"def compute_{i}(v: int) -> int:\n"
            f"    return v + {i}\n"
        )
        caller_src = (
            f"from {pkg}.mod_{i:04d} import compute_{i}\n\n"
            f"def use_{i}(v: int) -> int:\n"
            f"    return compute_{i}(v)\n"
        )
        test_src = (
            f"from {pkg}.mod_{i:04d} import compute_{i}\n\n"
            f"def test_compute_{i}():\n"
            f"    assert compute_{i}(1) == {i + 1}\n"
        )
        for rel, src in ((mod_rel, mod_src), (caller_rel, caller_src), (test_rel, test_src)):
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(src, encoding="utf-8")
        triples.append((mod_rel, caller_rel, test_rel))
    return triples


def test_synthetic_1000_plus_file_tree_recall_startup_and_incremental_speed(tmp_path):
    # 350 modules * 3 files = 1,050 Python files
    triples = _build_synthetic_repo(tmp_path, n_modules=350)
    assert len(triples) * 3 >= 1000

    cfg = Config()
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)
    assert len(idx.files) == 1050

    # Measure lazy startup (Index.load)
    t_load0 = time.perf_counter()
    loaded = index_mod.Index.load(tmp_path)
    load_ms = (time.perf_counter() - t_load0) * 1000.0
    assert loaded is not None
    assert len(loaded.files) == 1050
    assert load_ms < 2000.0, f"Index.load(1050 files) took {load_ms:.1f} ms"

    # Measure recall across sampled modules on lazy index
    hits = 0
    total_expected = 0
    sample_indices = range(0, len(triples), 15)
    t_rel0 = time.perf_counter()
    for i in sample_indices:
        mod_rel, caller_rel, test_rel = triples[i]
        rel_list = loaded.related_files(mod_rel, max_results=12)
        got_files = {r["file"] for r in rel_list}
        total_expected += 2
        if caller_rel in got_files:
            hits += 1
        if test_rel in got_files:
            hits += 1
    rel_ms = (time.perf_counter() - t_rel0) * 1000.0
    recall = hits / total_expected
    assert recall == 1.0, f"expected 100% recall, got {recall:.3f} ({hits}/{total_expected})"
    assert rel_ms < 2000.0, f"24 related_files queries took {rel_ms:.1f} ms"

    # Measure single-file incremental update speed on the 1,050-file tree
    target_caller = triples[0][1]
    (tmp_path / target_caller).write_text(
        "from pkg_00.mod_0000 import compute_0\n\n"
        "def use_0_v2(v: int) -> int:\n"
        "    return compute_0(v) * 2\n",
        encoding="utf-8",
    )
    t_inc0 = time.perf_counter()
    index_mod.reindex_file(loaded, target_caller, cfg, save=True)
    inc_ms = (time.perf_counter() - t_inc0) * 1000.0
    inc_budget_ms = 2000.0 if sys.platform in ("win32", "darwin") else 500.0
    assert inc_ms < inc_budget_ms, (
        f"incremental reindex_file(1050 files) took {inc_ms:.1f} ms "
        f"(budget {inc_budget_ms:.0f} ms)"
    )
    assert loaded.find_symbol("use_0_v2")


def test_runtime_gather_surfaces_dep_links_only_when_flag_enabled(tmp_path, monkeypatch):
    from pedacito.agent import Agent

    _write_tree(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/crypto.py": "def digest_payload(data):\n    return len(data)\n",
        "pkg/auth.py": (
            "from pkg.crypto import digest_payload\n\n"
            "def verify_session_token(tok):\n"
            "    return digest_payload(tok) > 0\n"
        ),
        "pkg/api.py": (
            "from pkg.auth import verify_session_token\n\n"
            "def handle_request(tok):\n"
            "    return verify_session_token(tok)\n"
        ),
        "tests/test_auth.py": (
            "from pkg.auth import verify_session_token\n\n"
            "def test_ok():\n"
            "    assert verify_session_token('abc')\n"
        ),
    })

    class ScriptedReadClient:
        def __init__(self):
            self.calls = 0
            self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
            self.step_truncated = False
            self.stream_truncated = False
            self.chars_per_token = 3.5

        def estimate_tokens(self, text: str) -> int:
            return max(1, len(str(text or "")) // 4)

        def chat_json(self, messages, schema, max_tokens, **kw):
            self.calls += 1
            if self.calls == 1:
                return {"action": "read", "file": "pkg/auth.py", "start": 1, "end": 10, "reasoning": "read target"}
            return {"action": "done", "reasoning": "done"}

    # 1. Flag off -> related_files is NEVER queried and user0 has no Dependency Links block
    cfg_off = Config()
    cfg_off.retrieval_dep_links = False
    cfg_off.log_events = False
    cfg_off.use_memory = False
    cfg_off.sources = {}
    idx_off = index_mod.build([str(tmp_path)], cfg_off, client=None, root=tmp_path, summarise=False, verbose=False)
    rel_calls_off = 0
    orig_rel = idx_off.related_files

    def spy_rel_off(*a, **kw):
        nonlocal rel_calls_off
        rel_calls_off += 1
        return orig_rel(*a, **kw)

    monkeypatch.setattr(idx_off, "related_files", spy_rel_off)
    agent_off = Agent(idx_off, ScriptedReadClient(), cfg_off)
    agent_off.gather("Inspect pkg/auth.py", verbose=False)
    assert rel_calls_off == 0
    assert "Related Files (Dependency Links)" not in agent_off._messages[1]["content"]
    assert "[related files for pkg/auth.py:" not in agent_off._messages[3]["content"]

    # 2. Flag on -> related_files surfaces callers/deps/tests in user0 and read observation
    cfg_on = Config()
    cfg_on.retrieval_dep_links = True
    cfg_on.log_events = False
    cfg_on.use_memory = False
    cfg_on.sources = {}
    idx_on = index_mod.build([str(tmp_path)], cfg_on, client=None, root=tmp_path, summarise=False, verbose=False)
    rel_calls_on = 0
    orig_rel_on = idx_on.related_files

    def spy_rel_on(*a, **kw):
        nonlocal rel_calls_on
        rel_calls_on += 1
        return orig_rel_on(*a, **kw)

    monkeypatch.setattr(idx_on, "related_files", spy_rel_on)
    agent_on = Agent(idx_on, ScriptedReadClient(), cfg_on)
    agent_on.gather("Inspect pkg/auth.py", verbose=False)
    assert rel_calls_on >= 1
    user0_text = agent_on._messages[1]["content"]
    assert "Related Files (Dependency Links)" in user0_text
    assert "tests/test_auth.py" in user0_text
    assert "pkg/api.py" in user0_text
    assert "pkg/crypto.py" in user0_text
    read_obs_text = agent_on._messages[3]["content"]
    assert "[related files for pkg/auth.py:" in read_obs_text


def test_update_edges_skips_unchanged_def_callers(tmp_path, monkeypatch):
    """Editing a file must only re-extract caller edges for newly added defs,
    not every caller of unchanged defs already defined in that file."""
    _write_tree(tmp_path, {
        "a.py": "def shared_helper(x):\n    return x + 1\n",
        "b.py": "def use_b(x):\n    return shared_helper(x)\n",
        "c.py": "def use_c(x):\n    return shared_helper(x)\n",
        "d.py": "def use_d(x):\n    return brand_new_fn(x)\n",
    })
    cfg = Config()
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)

    extracted: list[str] = []
    orig_extract = idx._extract_edges_for_file

    def spy_extract(rel, **kw):
        extracted.append(rel)
        return orig_extract(rel, **kw)

    monkeypatch.setattr(idx, "_extract_edges_for_file", spy_extract)

    (tmp_path / "a.py").write_text(
        "def shared_helper(x):\n    return x + 2\n\n"
        "def brand_new_fn(x):\n    return x * 3\n",
        encoding="utf-8",
    )
    index_mod.reindex_file(idx, "a.py", cfg, save=False)

    assert "a.py" in extracted
    assert "d.py" in extracted
    assert "b.py" not in extracted
    assert "c.py" not in extracted
    assert any(r["file"] == "d.py" for r in idx.related_files("a.py"))
