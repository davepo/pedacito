"""WP-9620: explicit CI wall-clock budgets shared by the portability tests.

The performance gates live in their own serial-only modules (``-n 0``) and
run once per OS configuration, outside xdist shards:

* ``tests/test_wp9101_scale_bench.py`` -- 500-file save/refresh (WP-9101)
* ``tests/test_wp9102_state_polling.py`` -- 1,000-file /api/state p95
* ``tests/test_wp9311_index_links.py`` -- 1,050-file load/relations/incremental

Budgets are keyed by an explicit runner class (never an implicit "non-Linux"
fallback): Linux CI, Windows CI and Intel macOS CI.  The larger Windows/macOS
values are justified by slower GitHub-hosted filesystems (cold NTFS/APFS
metadata + antivirus/Spotlight scans) and, for Intel macOS, older 4-core CPU
with shared 14 GB memory; local budgets stay tight so regressions surface on a
developer machine as well.
"""

from __future__ import annotations

# Measured during WP-9620 local calibration on Linux (SSD, Python 3.12,
# serial -n 0): wp9101 505-file full_save=1464ms, refresh=101ms (headroom
# ~6.8x / ~10x against Linux CI budgets, ~3.4x / ~2.5x against local ones);
# all three serial perf gates passed in 19.3s wall time. CI runners are
# slower; the explicit budgets below keep the gates real (no blanket
# timeouts) while avoiding flaky failures on loaded hosted VMs.
BUDGETS: dict[str, dict[str, dict[str, float]]] = {
    "wp9101_scale_bench": {
        "full_save_ms": {
            "linux": 10000.0,
            "windows": 20000.0,
            "macos-intel": 20000.0,
            "linux_local": 5000.0,
        },
        "populated_refresh_ms": {
            "linux": 1000.0,
            "windows": 2500.0,
            "macos-intel": 2500.0,
            "linux_local": 250.0,
        },
    },
    "wp9102_state_p95": {
        "api_state_p95_ms": {
            "linux": 40.0,
            "windows": 100.0,
            "macos-intel": 100.0,
            "linux_local": 40.0,
        },
    },
    "wp9311_index_links": {
        "load_ms": {
            "linux": 2000.0,
            "windows": 2000.0,
            "macos-intel": 2000.0,
            "linux_local": 2000.0,
        },
        "related_files_ms": {
            "linux": 2000.0,
            "windows": 2000.0,
            "macos-intel": 2000.0,
            "linux_local": 2000.0,
        },
        "incremental_reindex_ms": {
            "linux": 500.0,
            "windows": 2000.0,
            "macos-intel": 2000.0,
            "linux_local": 500.0,
        },
    },
    "wp9101_migrations_edit": {
        "open_and_one_edit_ms": {
            "linux": 1500.0,
            "windows": 4000.0,
            "macos-intel": 4000.0,
            "linux_local": 500.0,
        },
    },
}

SERIAL_PERF_MODULES: tuple[str, ...] = (
    "tests/test_wp9101_scale_bench.py",
    "tests/test_wp9311_index_links.py",
)
SERIAL_PERF_NODES: tuple[str, ...] = (
    "tests/test_wp9102_state_polling.py::"
    "test_api_state_p95_under_40ms_on_1000_file_repo",
)

JUSTIFICATION = {
    "windows": "NTFS cold metadata, Defender/indexer active scanning and "
               "slower SQLite/sqlite3 commits on hosted Windows runners.",
    "macos-intel": "Intel 4-core macos-15-intel runner has older single-core "
                   "throughput and APFS/Spotlight overhead under xdist.",
    "linux": "Hosted Ubuntu SSD baseline; tight budgets catch real "
             "regressions while leaving measured headroom.",
}


def budget_ms(gate: str, metric: str, runner: str) -> float:
    """Return the explicit budget for (gate, metric, runner)."""
    try:
        return float(BUDGETS[gate][metric][runner])
    except KeyError as exc:
        raise KeyError(
            f"unknown WP-9620 budget {gate}/{metric}/{runner}") from exc


def all_budget_values() -> list[float]:
    return [
        value
        for gate in BUDGETS.values()
        for metric in gate.values()
        for value in metric.values()
    ]
