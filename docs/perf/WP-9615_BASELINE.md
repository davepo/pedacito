# WP-9615 — Python-first architecture and performance baseline

Work package: WP-9615 (v0.9.6 roadmap, P1) — profile the **unmodified** v0.9.5
baseline before any local behavior changes, per Invariant 3's v0.9.6 rule.
Harness: `scripts/bench_baseline_profile.py` (NEW, this WP). Tests:
`tests/test_wp9615_baseline_profile.py` (NEW). Machine-readable report:
`/mnt/hdd/projects/reference/v096-runs/run-001/bench/wp9615_baseline.{json,md}`.

No file under `pedacito/` was modified. No change to `scripts/ci_preflight.py`,
`scripts/pre_push_check.py`, `scripts/evidence_validator.py`, `.github/` or
`main`.

## 1. SHA / diff summary

| Identity | Value |
|---|---|
| Baseline artifact | `pedacito-0.9.5-py3-none-any.whl` (published) |
| Wheel SHA-256 | `1e799d09838d4056159137e5729d95c77370067885f7a6e924c6abf6c585acb0` — **matches the pinned verified hash** |
| Baseline source revision | `5eb40df` (v0.9.5 release commit; `git describe` → `v0.9.5-7-g…`) |
| Profiling worktree | `wp-9615` @ `1381e3e` (`v0.9.6-dev` lineage; `5eb40df` is an ancestor) |
| Worktree `pedacito/` state | clean (`git status --porcelain -- pedacito/` empty) |
| Delta vs baseline | `pedacito/fileio.py` (+9/−…) and `pedacito/memory.py` differ between `5eb40df` and `1381e3e` |

Because the dev tree already carries committed changes vs `5eb40df`, the
profiled code is the **published wheel itself**, installed into a disposable
venv — the worker asserts `pedacito.__file__` resolves inside the venv's
`site-packages`, never a checkout.

## 2. Hardware & baseline identity

| Property | Value |
|---|---|
| CPU | AMD Ryzen 5 7600X 6-Core (12 logical threads) |
| RAM | 47,268 MiB |
| OS / kernel | Linux x86_64, `7.3.8-1-cachyos` |
| Harness interpreter | Python 3.14.10 (stdlib only) |
| Baseline venv interpreter | Python 3.12.12 (`/tmp/opencode/wp9615-core-venv`) |
| Load average at run | 0.40 / 0.21 / 0.20 |
| Disk | local ext4 (`/tmp/opencode` fixtures) |

## 3. Dependency & asset inventory (criterion 1)

Parsed from `pyproject.toml` and cross-checked against the wheel's
`METADATA`/`entry_points.txt`/file list — core requirements and extras match
after specifier normalization (harness `inventory` stage, exit 0).

* **Core runtime dependencies (5):** `requests>=2.31`,
  `tree-sitter>=0.23,<0.26`, `tree-sitter-language-pack>=1.0,<2.0`,
  `pytest>=8`, `ruff>=0.5`. (`pytest`/`ruff` are runtime deps for the verify
  loop and `pedacito diagnose`, not dev-only.)
* **Build-only tools (1):** `setuptools>=77.0.3` — never needed to install
  the wheel (PEP 517 backend applies to sdist/build only).
* **Optional backends (12 extras, lazy + isolated):** `dev`, `vision`
  (Pillow), `browser` (playwright), `keyring`, `voice` (faster-whisper),
  `router` (model2vec+numpy), `desktop` (PySide6), `full` (bundle), and
  training extras `train-unsloth`, `train-mlx` (macOS), `train-llamafactory`,
  `train-axolotl`. None is imported by the offline core.
* **Bundled assets in the wheel (435 entries, 0 compiled extensions,
  `py3-none-any`):** 304 Python modules, 7 locale catalogues, 29
  starter-pack files, 17 data JSON (`data/how`, `data/personas`,
  `arch_library`, routing benchmark), 39 GUI static files (locally served
  JS/CSS/icons — **not** a Node.js runtime requirement), 32 share docs
  (README/guides under `share/pedacito`), console scripts `pedacito` + `pdc`
  generated at install from entry points.
* **Prebuilt binary deps:** `tree-sitter` 0.25.2 and
  `tree-sitter-language-pack` resolve to cp312/abi3 manylinux wheels —
  binary acceleration available without a compiler, per Invariant 3's
  "supply prebuilt dependencies" clause.

## 4. Clean offline core install (criterion 2)

Disposable venv `/tmp/opencode/wp9615-core-venv`, created with Python 3.12.12
and installed with `pip install --no-index --find-links=/tmp/opencode/wp9615-wheelhouse`:

* **Result: rc=0, 15 packages installed, fully offline.** No sdist build, no
  `Building wheel`/`setup.py` step → **no compiler invoked**. Node.js exists
  on the host but is not required or used by anything in the install or core
  runtime (recorded as `host_tools_present_but_unused`).
* **Network-free boundary (documented):** the only network step of the whole
  harness is a one-time wheelhouse provisioning (`pip download` of the wheel +
  its declared deps, binary-only, from PyPI). The definitive run below reused
  the completed cache (`method: cache-complete (no network)`,
  `network_used: false`); everything after provisioning is `--no-index`.
* **Cold imports (median of 5 fresh interpreters, neutral cwd):**
  `import pedacito` **0.089 ms** (budget 250 ms ✓), `import pedacito.cli`
  **9.06 ms**, `pedacito --version` cold start **74.7 ms** (budget 300 ms ✓).
  Import resolves to the venv's `site-packages` (the wheel), asserted.
* **Zero external network requests:** a socket-guarded workload
  (`connect`/`connect_ex`/`create_connection`/`getaddrinfo` all trapped) ran
  index build + search + session store against the installed wheel:
  **0 attempts, rc=0**. The profiling worker runs under the same guard for
  its entire run: **0 attempts** recorded in the final report.

## 5. Baseline timings (criterion 3 & 4)

Synthetic deterministic fixtures (harness-generated, reproducible):
**small** = 25 files / 59,870 chars, **large** = 400 files / 963,770 chars.
Conversations: 92-message assembly fixture, 182-message compaction fixture,
300-turn session fixture. Timing pass (7 reps, no tracer) is separate from the
memory pass (tracemalloc, 2 reps) so wall/CPU numbers stay clean. Cold =
first call in a fresh worker; warm = remaining reps. **Inference, network and
model loading are excluded by construction**: a stub client that raises on any
use (0 calls), socket guard (0 attempts), no model ever loaded — the harness
measures CPU/memory/wall time of the Python core only.

| Size | Operation | Cold ms | Warm p50 ms | Warm p95 ms | CPU p95 ms | Peak MiB |
|---|---|---:|---:|---:|---:|---:|
| small | index_build (cold) | 73.6 | 69.3 | 69.3 | 69.1 | 0.78 |
| small | index_load (warm) | 0.47 | 0.40 | 0.42 | 0.42 | 0.02 |
| small | retrieval_bm25 (4-query batch) | 0.36 | 0.26 | 0.27 | 0.27 | 0.04 |
| small | retrieval_fts (4-query batch) | 1.24 | 1.17 | 1.18 | 1.18 | 0.03 |
| small | token_count (59.9 KB corpus) | 0.003 | 0.002 | 0.002 | 0.002 | ~0 |
| small | context_assembly (v2 budget) | 0.86 | 0.70 | 0.72 | 0.72 | 0.05 |
| small | context_assembly (legacy path) | 0.02 | 0.02 | 0.02 | 0.02 | — |
| small | coordinator_wakeup | 0.04 | 0.005 | 0.01 | 0.01 | ~0 |
| small | compaction (fold_middle) | 0.34 | 0.29 | 0.30 | 0.29 | 0.05 |
| small | session_write (300 turns) | 48.9 | 48.2 | 48.2 | 48.1 | 0.03 |
| small | session_recovery (300 turns) | 1.98 | 1.85 | 1.88 | 1.87 | 0.02 |
| large | index_build (cold) | 1196.1 | 1185.7 | 1185.7 | 1182.6 | 10.7 |
| large | index_load (warm) | 1.34 | 1.10 | 1.12 | 1.12 | 0.36 |
| large | retrieval_bm25 (4-query batch) | 5.25 | 5.12 | 17.5 | 17.5 | 1.26 |
| large | retrieval_fts (4-query batch) | 7.46 | 7.16 | 7.32 | 7.29 | 0.03 |
| large | token_count (963.8 KB corpus) | 0.02 | 0.02 | 0.02 | 0.02 | ~0 |
| large | context_assembly (v2 budget) | 0.76 | 0.70 | 0.71 | 0.71 | 0.05 |
| large | context_assembly (legacy path) | 0.02 | 0.02 | 0.02 | 0.02 | — |
| large | coordinator_wakeup | 0.03 | 0.005 | 0.01 | 0.01 | ~0 |
| large | compaction (fold_middle) | 0.30 | 0.28 | 0.29 | 0.29 | 0.05 |
| large | session_write (300 turns) | 49.4 | 49.1 | 49.1 | 48.9 | 0.03 |
| large | session_recovery (300 turns) | 1.90 | 1.83 | 1.85 | 1.84 | 0.02 |

Supporting facts:

* **Compaction (criterion 4):** `fold_middle` on the 182-message fixture
  reclaimed **40,834 of 43,682 tokens (93.5%)**, 182 → 12 messages, and the
  stable prefix hash was **preserved** (`prefix_preserved: true`) — the
  KV-prefix invariant holds through compaction. Deterministic digest path
  (no summary model involved).
* **Long-session recovery (criterion 4):** reopen + `get_session` + FTS search
  + turn search on a 300-turn session costs **~1.85 ms p95**; writing 300 turns
  costs ~49 ms (~0.16 ms/turn, SQLite WAL, one transaction per turn).
* **BM25 lazy build** after warm load: 7.3 ms (small) / 170.7 ms (large) —
  one-time per process; FTS5 path avoids it entirely.
* **perf_budget.json cross-checks — all pass:** `cold_import_pedacito_ms`
  0.089 ≤ 250; `cold_import_cli_ms` 74.7 ≤ 300; `index_fts_query_ms` 1.2
  (small) / 7.3 (large) ≤ 50; `session_fts_search_ms` 1.9 ≤ 100;
  `index_fixture_50_files_ms` ≈ 147 (25-file build scaled ×2) ≤ 750.

### Ranked bottlenecks (evidence for WP-9602)

| # | Size | Operation | p95 ms | Share of measured | Peak MiB |
|---:|---|---|---:|---:|---:|
| 1 | large | index_build (cold, one-time) | 1185.7 | 93.8% | 10.7 |
| 2 | small | index_build (cold, one-time) | 69.3 | 59.1% | 0.8 |
| 3 | small | session_write (300 turns) | 48.2 | 37.3% | 0.03 |
| 4 | large | session_write (300 turns) | 49.1 | 3.8% | 0.03 |
| 5 | large | retrieval_bm25 batch | 17.5 | 1.4% | 1.3 |
| 6 | large | retrieval_fts batch | 7.3 | 0.6% | 0.03 |
| 7 | small | session_recovery | 1.9 | 1.4% | 0.02 |
| 8 | large | session_recovery | 1.8 | 0.1% | 0.02 |

**Verdict (roadmap acceptance rule: retain Python absent a measurable
problem).** Every per-step harness path is sub-millisecond to single-digit
milliseconds — coordinator wake-up (~0.01 ms), context assembly (~0.7 ms),
token counting (~0.02 ms on ~1 MB), compaction (~0.3 ms), session recovery
(~1.9 ms). These are orders of magnitude below one local-model inference
(hundreds of ms to seconds), so inference dominates end-to-end time and there
is **no measurable Python-side problem that would justify native
acceleration**. The only size-scaling item is the one-time cold index build
(~3 ms/file, 1.19 s at 400 files, 10.7 MiB peak); it is amortized by
`Index.load` (1.1 ms warm) and incremental refresh, so it is a candidate to
*watch*, not to rewrite. BM25 large-repo p95 shows sampling variance
(p50 5.1 → p95 17.5 ms over 7 reps) — worth re-sampling with more reps before
any conclusion. **Retention of the Python core is the evidence-backed result.**

## 6. Exact commands and exit codes

```bash
# Definitive run (this report's numbers): inventory + offline install check +
# profile + report. Exit code 0.
python3 scripts/bench_baseline_profile.py all
#   -> /tmp/opencode/wp9615-out/wp9615_baseline.{json,md}
#   -> /mnt/hdd/projects/reference/v096-runs/run-001/bench/wp9615_baseline.{json,md}

# One-time wheelhouse provisioning (the only network step; the definitive run
# above used the completed cache and made zero network requests):
python3 -m pip download "pedacito @ file:///tmp/opencode/v095-published/pedacito-0.9.5-py3-none-any.whl" \
    --dest /tmp/opencode/wp9615-wheelhouse --only-binary=:all: \
    --python-version 3.12 --implementation cp

# Targeted tests (AGENTS.md: python -m pytest, targeted only): 14 passed, exit 0.
/mnt/hdd/projects/pedacito/.venv/bin/python -m pytest tests/test_wp9615_baseline_profile.py -q

# Smoke-scale rerun (fast): exit 0.
python3 scripts/bench_baseline_profile.py profile --quick
```

Worker provenance in the final report: `pedacito.__file__` =
`/tmp/opencode/wp9615-core-venv/lib/python3.12/site-packages/pedacito/__init__.py`,
Python 3.12.12, `network_attempts: []`, `inference_calls: 0`,
`model_loads: 0`, worker bootstrap 0.17 ms, full profile wall 17.3 s.

## 7. Method notes & residual risks

* **Cold vs warm semantics:** "cold" = first invocation in a fresh interpreter
  (lazy caches unbuilt); OS page-cache state was not dropped (no root), so
  file-cache warmth is a shared constant across cold/warm samples. Cold-import
  numbers use fresh subprocesses (median of 5), matching `perf_budget.json`
  semantics.
* **Fixtures are Python-only and AST-heavy.** Mixed-language repos exercise
  the tree-sitter chunker path (`chunker_ts`), which is lazy and outside these
  measurements; a follow-up with a polyglot fixture would close that gap.
* **Memory:** tracemalloc captures Python-level allocations; C-level buffers
  (SQLite pages) are only partially reflected — process RSS high-water is
  recorded alongside (`rss_highwater_mib`).
* **Session numbers are host-disk-bound** (SQLite WAL fsync behavior on this
  machine); treat ~0.16 ms/turn as this-host evidence, not a universal bound.
* **Coordinator wake-up** measures the non-inference scaffold (construct +
  `prepare` budget binding + phase gates + finalize tally). The full `run()`
  loop includes inference by design and is out of scope for this baseline.
* **Pre-existing API quirk (documented, not changed):**
  `RunCoordinator.__init__` stores the verify command string as `self.verify`,
  shadowing the same-named phase method; the harness reaches the phase gate
  via the class (`RunCoordinator.verify(coord, None)`). WP-9615 makes no
  runtime changes, so this is recorded for WP-9602/WP-9623 rather than fixed.
* **Wheelhouse lives in `/tmp`** (volatile). For long-term reproducibility,
  archive `/tmp/opencode/wp9615-wheelhouse` + the pinned wheel next to the
  v096-runs evidence before `/tmp` cleanup.
* **Compaction coverage:** `fold_middle` (deterministic digest) only; `eocc`/
  `sac` regimes involve model-written summaries and belong to the inference
  profile, not this harness.

## 8. Invariant 3 (v0.9.6 rule) evidence map

| Requirement | Evidence |
|---|---|
| `pip install pedacito` on Python 3.11+, no Node/toolchains/CDN/cloud | Offline `--no-index` install rc=0 on 3.12.12; binary wheels only; no compiler step (§4) |
| Runtime assets bundled | 435-entry wheel: locales, starter packs, data JSON, GUI static, share docs (§3) |
| Optional components isolated + lazy | 12 extras never imported by core; core import 0.089 ms (§3–4) |
| Cold startup recorded | 0.089 ms package / 9.1 ms cli / 74.7 ms CLI cold start (§4) |
| Zero external requests / offline operation | Socket-guarded install workload + full profile run: 0 attempts (§4–5) |
| Prebuilt deps for core installs | tree-sitter + language-pack cp312/abi3 manylinux wheels (§3) |