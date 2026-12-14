#!/usr/bin/env python3
"""WP-9101 scale benchmark: SQLite FTS5 index build, full save, populated
incremental ``_refresh()``, FTS5 query latency, negation pruning, and peak memory.

Pure Python 3.11+ stdlib + existing pedacito dependencies (zero Node.js).

Usage:
    python scripts/bench_index_scale.py --json
    python scripts/bench_index_scale.py --files 1000 --json
"""

from __future__ import annotations

import argparse
import json
import os
try:
    import resource
except ImportError:  # Windows has no POSIX resource module
    resource = None  # type: ignore[assignment]
import sqlite3
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _percentile(samples: list[float], p: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    k = (len(ordered) - 1) * (p / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    frac = k - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def _call_heavy_module_source(file_idx: int, num_funcs: int, calls_per_fn: int) -> str:
    lines = [
        f'"""Synthetic call-heavy module {file_idx}."""',
        "",
        "def _base_helper(v: int) -> int:",
        "    return v + 1",
        "",
    ]
    for fn_idx in range(num_funcs):
        lines.append(f"def fn_{file_idx}_{fn_idx}(x: int) -> int:")
        lines.append("    acc = x")
        for c_idx in range(calls_per_fn):
            lines.append(f"    acc = helper_call_{c_idx}(acc)")
        lines.append("    return _base_helper(acc)")
        lines.append("")
    return "\n".join(lines)


def _temp_base_dir() -> str | None:
    opencode_tmp = Path("/tmp/opencode")
    if opencode_tmp.is_dir():
        return str(opencode_tmp)
    return None


def _db_counts(db_path: Path) -> dict[str, int]:
    conn = sqlite3.connect(str(db_path))
    try:
        files = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        chunk_calls = conn.execute("SELECT COUNT(*) FROM chunk_calls").fetchone()[0]
        return {
            "files": int(files),
            "chunks": int(chunks),
            "chunk_calls": int(chunk_calls),
        }
    finally:
        conn.close()


def run_corpus(
    *,
    label: str,
    num_files: int,
    num_funcs: int,
    calls_per_fn: int,
    add_gitignore_negation: bool = True,
) -> dict:
    from pedacito import index as index_mod
    from pedacito.cli import common as cli_mod
    from pedacito.config import Config
    from pedacito.index_store import IndexStore

    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False

    with tempfile.TemporaryDirectory(
        prefix=f"pdc-bench-{label}-",
        dir=_temp_base_dir(),
    ) as td:
        root = Path(td)
        t_gen = time.perf_counter()
        for i in range(num_files):
            (root / f"mod_{i:06d}.py").write_text(
                _call_heavy_module_source(i, num_funcs, calls_per_fn),
                encoding="utf-8",
            )

        if add_gitignore_negation:
            (root / ".gitignore").write_text(
                "node_modules/\n.godot/\n!.env.example\n",
                encoding="utf-8",
            )
            (root / ".env.example").write_text("API_KEY=placeholder\n", encoding="utf-8")
            for ignored_dir in (".git", "node_modules", ".godot"):
                d = root / ignored_dir
                d.mkdir(parents=True, exist_ok=True)
                (d / "should_not_be_indexed.py").write_text(
                    "def ignored_fn():\n    return 42\n",
                    encoding="utf-8",
                )

        gen_ms = (time.perf_counter() - t_gen) * 1000.0

        tracemalloc.start()
        t_build = time.perf_counter()
        idx = index_mod.build([str(root)], cfg, root=root, summarise=False, verbose=False)
        cold_build_ms = (time.perf_counter() - t_build) * 1000.0

        t_save = time.perf_counter()
        idx.save()
        full_save_ms = (time.perf_counter() - t_save) * 1000.0

        _current, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc_peak_mib = peak_bytes / (1024.0 * 1024.0)
        tracemalloc.stop()

        rss_mib = (
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
            if resource is not None
            else 0.0
        )

        counts = _db_counts(root / ".pedacito" / "index.db")

        # Verify ignored directories were NOT traversed despite !.env.example
        indexed_paths = {getattr(f, "path", str(f)) for f in idx.files}
        ignored_traversed = [
            p for p in indexed_paths
            if any(part in p for part in (".git/", "node_modules/", ".godot/", "should_not_be_indexed.py"))
        ]
        ignored_dirs_pruned = len(ignored_traversed) == 0

        # Populated incremental cli_mod._refresh() (1 file modified + 1 file stat-touched)
        mod_file = root / "mod_000000.py"
        mod_file.write_text(
            _call_heavy_module_source(0, num_funcs, calls_per_fn)
            + "\ndef edited_once() -> int:\n    return helper_call_0(1)\n",
            encoding="utf-8",
        )
        touch_file = root / "mod_000001.py"
        st = touch_file.stat()
        os.utime(touch_file, (st.st_atime + 1.0, st.st_mtime + 1.0))

        args = SimpleNamespace(no_index=False, rebuild=False)
        t_refresh = time.perf_counter()
        idx = cli_mod._refresh(idx, args, cfg, root, verbose=False)
        populated_refresh_ms = (time.perf_counter() - t_refresh) * 1000.0

        # FTS5 search latency and non-empty ranked results
        queries = ("helper_call_0", "fn_0_0", "_base_helper", "edited_once")
        latencies: list[float] = []
        fts_result_counts: dict[str, int] = {}
        with IndexStore(root) as store:
            for q in queries:
                res = store.search_fts(q)
                fts_result_counts[q] = len(res)
            for i in range(20):
                q = queries[i % len(queries)]
                t_q = time.perf_counter()
                store.search_fts(q)
                latencies.append((time.perf_counter() - t_q) * 1000.0)

    return {
        "label": label,
        "target_files": num_files,
        "actual_counts": counts,
        "fixture_gen_ms": round(gen_ms, 2),
        "cold_build_ms": round(cold_build_ms, 2),
        "full_save_ms": round(full_save_ms, 2),
        "populated_refresh_ms": round(populated_refresh_ms, 2),
        "fts_query_p50_ms": round(_percentile(latencies, 50.0), 3),
        "fts_query_p95_ms": round(_percentile(latencies, 95.0), 3),
        "fts_result_counts": fts_result_counts,
        "fts_all_non_empty": all(v > 0 for v in fts_result_counts.values()),
        "tracemalloc_peak_mib": round(tracemalloc_peak_mib, 2),
        "rss_peak_mib": round(rss_mib, 2),
        "ignored_dirs_pruned": ignored_dirs_pruned,
        "ignored_traversed": ignored_traversed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--files",
        type=int,
        default=None,
        help="run a single custom corpus with N files (default: run both 500+ and 900-file corpora)",
    )
    parser.add_argument("--json", action="store_true", help="emit JSON")
    args = parser.parse_args(argv)

    if args.files is not None:
        if args.files < 1:
            parser.error("--files must be >= 1")
        result = run_corpus(
            label=f"custom_{args.files}",
            num_files=args.files,
            num_funcs=22,
            calls_per_fn=5,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(json.dumps(result, indent=2))
        return 0

    corpus_500 = run_corpus(
        label="corpus_500_plus",
        num_files=520,
        num_funcs=22,
        calls_per_fn=5,
        add_gitignore_negation=True,
    )
    corpus_900 = run_corpus(
        label="corpus_900",
        num_files=900,
        num_funcs=25,
        calls_per_fn=6,
        add_gitignore_negation=True,
    )
    payload = {
        "schema_version": 1,
        "corpora": {
            "500_plus": corpus_500,
            "900": corpus_900,
        },
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        for key, c in payload["corpora"].items():
            print(f"[{key}] files={c['actual_counts']['files']} chunks={c['actual_counts']['chunks']} "
                  f"chunk_calls={c['actual_counts']['chunk_calls']} "
                  f"full_save_ms={c['full_save_ms']} populated_refresh_ms={c['populated_refresh_ms']} "
                  f"fts_p50_ms={c['fts_query_p50_ms']} rss_mib={c['rss_peak_mib']} "
                  f"pruned={c['ignored_dirs_pruned']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
