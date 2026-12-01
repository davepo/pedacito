#!/usr/bin/env python3
"""WP-6001 scale benchmark: SQLite FTS5 index build / incremental reindex /
query latency and peak memory.

Pure Python 3.11+ stdlib + existing pedacito dependencies (zero Node.js).

Usage:
    python scripts/bench_index_scale.py --files 1000 --json
    python scripts/bench_index_scale.py --files 100000 --json   # release soak

Generates ``--files`` synthetic Python modules under a temp dir, builds the
index (which writes both ``.pedacito/index.json`` and ``.pedacito/index.db``),
then measures:

* ``cold_build_ms``      -- full cold build (chunk + SQLite FTS5 write).
* ``incremental_file_ms``-- one-file incremental AST reindex (chunk + parse).
* ``fts_query_p50_ms`` / ``fts_query_p95_ms`` -- SQLite FTS5 query latency.
* ``peak_memory_mb``     -- tracemalloc peak during the cold build.

The temp dir is removed on exit; the SQLite connection is always closed before
cleanup so Windows never hits a locked ``index.db`` / ``.db-wal`` / ``.db-shm``.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

# Make the checkout's `pedacito` package importable even when this script is
# run by path from another working directory (an editable install elsewhere
# must not shadow the modules under test).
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


def _module_source(i: int) -> str:
    return (
        f'"""Synthetic module {i} for the index-scale benchmark."""\n\n'
        f"def fn_{i}(x: int) -> int:\n"
        f"    return x + {i}\n\n"
        f"class Worker_{i}:\n"
        f"    def run(self, value: int) -> int:\n"
        f"        return fn_{i}(value)\n\n"
        f"def helper_{i}(y: str) -> str:\n"
        f"    return y.strip() + '_{i}'\n"
    )


def run(n: int) -> dict:
    from pedacito import index as index_mod
    from pedacito.config import Config
    from pedacito.index_store import IndexStore

    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False

    with tempfile.TemporaryDirectory(prefix="pdc-bench-index-") as td:
        root = Path(td)
        t_gen = time.perf_counter()
        for i in range(n):
            (root / f"mod_{i:06d}.py").write_text(
                _module_source(i), encoding="utf-8")
        gen_ms = (time.perf_counter() - t_gen) * 1000.0

        # Cold build (writes index.json + index.db) while tracing peak memory.
        tracemalloc.start()
        t0 = time.perf_counter()
        idx = index_mod.build([str(root)], cfg, root=root, summarise=False,
                              verbose=False)
        cold_ms = (time.perf_counter() - t0) * 1000.0
        _current, peak_bytes = tracemalloc.get_traced_memory()
        peak_mb = peak_bytes / (1024.0 * 1024.0)
        tracemalloc.stop()

        # One-file incremental AST reindex (save=False: measure parse+chunk).
        rel = "mod_000000.py"
        (root / rel).write_text(
            _module_source(0) + "\ndef edited_once() -> None:\n    return None\n",
            encoding="utf-8")
        t0 = time.perf_counter()
        index_mod.reindex_file(idx, rel, cfg, save=False)
        incr_ms = (time.perf_counter() - t0) * 1000.0

        # SQLite FTS5 query latency (p50 / p95).
        queries = ("worker run", "helper strip", "fn value", "module synthetic")
        latencies: list[float] = []
        with IndexStore(root) as store:
            for q in queries:
                store.search_fts(q)
            for i in range(40):
                q = queries[i % len(queries)]
                t0 = time.perf_counter()
                store.search_fts(q)
                latencies.append((time.perf_counter() - t0) * 1000.0)

    return {
        "files": n,
        "fixture_gen_ms": round(gen_ms, 2),
        "cold_build_ms": round(cold_ms, 2),
        "incremental_file_ms": round(incr_ms, 3),
        "fts_query_p50_ms": round(_percentile(latencies, 50.0), 3),
        "fts_query_p95_ms": round(_percentile(latencies, 95.0), 3),
        "peak_memory_mb": round(peak_mb, 2),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=1000,
                        help="synthetic modules to index (default 1000; "
                             "100000 for the release soak)")
    parser.add_argument("--json", action="store_true",
                        help="emit a single JSON object")
    args = parser.parse_args(argv)

    if args.files < 1:
        parser.error("--files must be >= 1")

    result = run(args.files)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"files:                {result['files']}")
        print(f"fixture gen:          {result['fixture_gen_ms']} ms")
        print(f"cold build:           {result['cold_build_ms']} ms")
        print(f"incremental 1-file:   {result['incremental_file_ms']} ms")
        print(f"FTS5 query p50:       {result['fts_query_p50_ms']} ms")
        print(f"FTS5 query p95:       {result['fts_query_p95_ms']} ms")
        print(f"peak memory:          {result['peak_memory_mb']} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
