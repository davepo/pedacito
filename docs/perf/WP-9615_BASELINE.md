# WP-9615 — Python-first architecture and performance baseline

Work package: WP-9615 (v0.9.6 roadmap, P1) — profile the **unmodified** v0.9.5
baseline before any local behavior changes, per Invariant 3's v0.9.6 rule.
Harness: `scripts/bench_baseline_profile.py` (NEW, this WP). Tests:
`tests/test_wp9615_baseline_profile.py` (NEW). Machine-readable report:
`/mnt/hdd/projects/reference/v096-runs/run-001/bench/wp9615_baseline.{json,md}`.

Repair 1 (acceptance gate) applied: offline local edit-engine check added to
the guarded workload, test monkeypatch-leak fixed, measurement accuracy fixed
(no pre-warm before timed ops, full rep counts, venv interpreter recorded,
`--only-binary=:all:`, legacy-path memory measurement, dynamic baseline-diff
file list), and this document re-synced to the regenerated report.

No file under `pedacito/` was modified. No change to `scripts/ci_preflight.py`,
`scripts/pre_push_check.py`, `scripts/evidence_validator.py`, `.github/` or
`main`.

## 1. SHA / diff summary

| Identity | Value |
|---|---|
| Baseline artifact | `pedacito-0.9.5-py3-none-any.whl` (published) |
| Wheel SHA-256 | `1e799d09838d4056159137e5729d95c77370067885f7a6e924c6abf6c585acb0` — **matches the pinned verified hash** |
| Baseline source revision | `5eb40df` (v0.9.5 release commit) |
| Profiling worktree | `wp-9615` (v0.9.6-dev lineage; `5eb40df` is an ancestor; regeneration run recorded HEAD `4b0aaa7`) |
| Worktree `pedacito/` state | clean (`git status --porcelain -- pedacito/` empty) |
| Delta vs baseline | `git diff --name-only 5eb40df..HEAD -- pedacito/` → `pedacito/fileio.py`, `pedacito/memory.py` (derived dynamically by the harness) |

Because the dev tree carries committed changes vs `5eb40df`, the profiled code
is the **published wheel itself**, installed into a disposable venv — the
worker asserts `pedacito.__file__` resolves inside the venv's
`site-packages`, never a checkout.

## 2. Hardware & baseline identity

| Property | Value |
|---|---|
| CPU | AMD Ryzen 5 7600X 6-Core (12 logical threads) |
| RAM | 47,268 MiB |
| OS / kernel | Linux x86_64, `7.3.8-1-cachyos` |
| Harness interpreter | Python 3.14.10 (stdlib only) |
| Baseline venv interpreter | Python **3.12.12** (`/tmp/opencode/wp9615-core-venv`; recorded from the venv interpreter itself) |
| Load average at run | 0.40 / 0.21 / 0.20 (first run) |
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
and installed with
`pip install --no-index --find-links=/tmp/opencode/wp9615-wheelhouse --only-binary=:all:`:

* **Result: rc=0. 14 packages listed in the install record (the 5 declared
  core deps + their transitive closure + pedacito itself: certifi,
  charset_normalizer, idna, iniconfig, packaging, pedacito-0.9.5, pluggy,
  pygments, pytest, requests, ruff, tree-sitter, tree-sitter-language-pack,
  urllib3) plus the pip bundled by `ensurepip` = 15 total in the venv.**
  Fully offline; `--only-binary=:all:` refused any sdist, so there is no
  `Building wheel`/`setup.py` step → **no compiler invoked**. Node.js exists
  on the host but is not required or used by anything in the install or core
  runtime (recorded as `host_tools_present_but_unused`).
* **Network-free boundary (documented):** the only network step of the whole
  harness is a one-time wheelhouse provisioning (`pip download` of the wheel +
  its declared deps, binary-only, from PyPI). The regeneration run below
  reused the completed cache (`method: cache-complete (no network)`,
  `network_used: false`); everything after provisioning is `--no-index`.
* **Cold imports (median of 5 fresh interpreters, neutral cwd):**
  `import pedacito` **0.087 ms** (budget 250 ms ✓), `import pedacito.cli`
  **9.15 ms**, `pedacito --version` cold start **75.7 ms** (budget 300 ms ✓).
  Import resolves to the venv's `site-packages` (the wheel), asserted.
* **Zero external network requests + offline local edit check:** a
  socket-guarded workload (`connect`/`connect_ex`/`create_connection`/
  `getaddrinfo` all trapped) ran, against the installed wheel: index build +
  search, session store create/append/get, **and Pedacito's real edit engine
  (`pedacito.edits.apply_edits`) on a disposable file** — the exact-anchoring
  edit was applied and the post-edit content asserted (`edit_ok: true`,
  `edit_content_ok: true`: replacement present, original gone, unrelated
  function intact). **0 network attempts, rc=0.** The profiling worker runs
  under the same guard for its entire run: **0 attempts** recorded in the
  final report.

## 5. Baseline timings (criterion 3 & 4)

Synthetic deterministic fixtures (harness-generated, reproducible):
**small** = 25 files / 59,870 chars, **large** = 400 files / 963,770 chars.
Conversations: 92-message assembly fixture, 182-message compaction fixture,
300-turn session fixture. **Measurement protocol (repair 1):** every timed op
runs **7 reps with no pre-warm call outside the timing pass** — sample 0 is a
true cold first run (lazy caches unbuilt, first store/schema creation),
samples 1–6 are warm; `wall_p50_ms`/`wall_p95_ms` are computed over the 6
warm samples. Op metadata (compaction reclaim, session id, estimated token
count) is read from captured results of the measured calls, never from a
separate priming call. The memory pass (tracemalloc, 2 reps) is separate so
wall/CPU numbers stay clean. **Inference, network and model loading are
excluded by construction**: a stub client that raises on any use (0 calls),
socket guard (0 attempts), no model ever loaded — the harness measures
CPU/memory/wall time of the Python core only.

| Size | Operation | Cold ms | Warm p50 ms | Warm p95 ms | CPU p95 ms | Peak MiB |
|---|---|---:|---:|---:|---:|---:|
| small | index_build (cold) | 62.591 | 71.635 | 76.037 | 75.788 | 0.78 |
| small | index_load (warm) | 0.577 | 0.395 | 0.426 | 0.426 | 0.02 |
| small | retrieval_bm25 (4-query batch) | 0.393 | 0.264 | 0.279 | 0.275 | 0.04 |
| small | retrieval_fts (4-query batch) | 1.244 | 0.970 | 0.990 | 0.987 | 0.03 |
| small | token_count (59.8 KB corpus) | 0.006 | 0.002 | 0.002 | 0.002 | ~0 |
| small | context_assembly (v2 budget) | 0.879 | 0.710 | 0.729 | 0.727 | 0.05 |
| small | context_assembly (legacy path) | 0.021 | 0.018 | 0.018 | 0.018 | 0.003 |
| small | coordinator_wakeup | 0.036 | 0.006 | 0.010 | 0.010 | 0.002 |
| small | compaction (fold_middle) | 3.007 | 0.291 | 0.317 | 0.317 | 0.047 |
| small | session_write (300 turns) | 48.430 | 49.837 | 51.851 | 51.653 | 0.031 |
| small | session_recovery (300 turns) | 3.008 | 2.632 | 2.693 | 2.681 | 0.025 |
| large | index_build (cold) | 1122.316 | 1230.156 | 1237.022 | 1233.487 | 10.754 |
| large | index_load (warm) | 1.302 | 1.068 | 1.131 | 1.128 | 0.363 |
| large | retrieval_bm25 (4-query batch) | 5.376 | 5.106 | 5.117 | 5.105 | 1.258 |
| large | retrieval_fts (4-query batch) | 4.496 | 4.203 | 4.246 | 4.231 | 0.034 |
| large | token_count (963.8 KB corpus) | 0.025 | 0.022 | 0.022 | 0.022 | ~0 |
| large | context_assembly (v2 budget) | 0.772 | 0.706 | 0.717 | 0.716 | 0.054 |
| large | context_assembly (legacy path) | 0.021 | 0.017 | 0.018 | 0.018 | 0.003 |
| large | coordinator_wakeup | 0.030 | 0.005 | 0.008 | 0.008 | 0.002 |
| large | compaction (fold_middle) | 0.358 | 0.291 | 0.303 | 0.303 | 0.047 |
| large | session_write (300 turns) | 47.940 | 50.320 | 52.694 | 52.504 | 0.031 |
| large | session_recovery (300 turns) | 3.093 | 2.655 | 2.773 | 2.761 | 0.025 |

Supporting facts:

* **Compaction (criterion 4):** `fold_middle` on the 182-message fixture
  reclaimed **40,834 of 43,682 tokens (93.5%)**, 182 → 12 messages, and the
  stable prefix hash was **preserved** (`prefix_preserved: true`) — the
  KV-prefix invariant holds through compaction. Deterministic digest path
  (no summary model involved). The ~3.0 ms small-fixture cold sample is the
  lazy `pedacito.fold` module import on first compaction; warm is 0.291 ms.
* **Long-session recovery (criterion 4):** reopen + `get_session` + FTS search
  + turn search on a 300-turn session costs **2.693 ms (small) / 2.773 ms
  (large) p95**, cold 3.0 ms. Writing 300 turns costs ~50–53 ms p95
  (~0.17 ms/turn, SQLite WAL, one transaction per turn). Recovery runs after
  the write pass, so the store already holds several 300-turn sessions — a
  realistic (slightly conservative) restart condition.
* **BM25 lazy build** after warm load: 7.5 ms (small) / 164.1 ms (large) —
  one-time per process; the FTS5 path avoids it entirely. With the repair-1
  protocol (no pre-warm, 7 true samples) the earlier large-repo BM25 p95
  variance disappeared (p50 5.106 ≈ p95 5.117 ms): the old 17.5 ms outlier
  was a pre-warm/ordering artifact, not a stable bottleneck.
* **perf_budget.json cross-checks — all 7 pass:** `cold_import_pedacito_ms`
  0.087 ≤ 250; `cold_import_cli_ms` 75.654 ≤ 300; `index_fts_query_ms` 0.99
  (small) / 4.246 (large) ≤ 50; `session_fts_search_ms` 2.693 / 2.773 ≤ 100;
  `index_fixture_50_files_ms` ≈ 125.2 (62.591 ms on 25 files scaled ×2) ≤ 750.

### Ranked bottlenecks (evidence for WP-9602)

Values match `wp9615_baseline.json` `bottlenecks[]` exactly (descending p95).

| # | Size | Operation | p50 ms | p95 ms | Cold ms | Share of measured | Peak MiB |
|---:|---|---|---:|---:|---:|---:|---:|
| 1 | large | index_build | 1230.156 | 1237.022 | 1122.316 | 94.86% | 10.754 |
| 2 | small | index_build | 71.635 | 76.037 | 62.591 | 57.02% | 0.779 |
| 3 | large | session_write | 50.320 | 52.694 | 47.940 | 4.04% | 0.031 |
| 4 | small | session_write | 49.837 | 51.851 | 48.430 | 38.88% | 0.031 |
| 5 | large | retrieval_bm25 | 5.106 | 5.117 | 5.376 | 0.39% | 1.258 |
| 6 | large | retrieval_fts | 4.203 | 4.246 | 4.496 | 0.33% | 0.034 |
| 7 | large | session_recovery | 2.655 | 2.773 | 3.093 | 0.21% | 0.025 |
| 8 | small | session_recovery | 2.632 | 2.693 | 3.008 | 2.02% | 0.025 |

**Verdict (roadmap acceptance rule: retain Python absent a measurable
problem).** Every per-step harness path is sub-millisecond to
single-digit-milliseconds — coordinator wake-up (0.008–0.010 ms p95), context
assembly (~0.72 ms), token counting (0.022 ms on ~1 MB), compaction
(0.30–0.32 ms), session recovery (2.7 ms). These are orders of magnitude
below one local-model inference (hundreds of ms to seconds), so inference
dominates end-to-end time and there is **no measurable Python-side problem
that would justify native acceleration**. The only size-scaling item is the
one-time cold index build (~3 ms/file; 1,237 ms p95 at 400 files, 10.754 MiB
peak); it is amortized by `Index.load` (1.1 ms warm) and incremental refresh,
so it is a candidate to *watch*, not to rewrite. **Retention of the Python
core is the evidence-backed result.**

## 6. Exact commands and exit codes

```bash
# Definitive run (this report's numbers, repair-1 regeneration): inventory +
# offline install check (incl. offline edit-engine check) + profile + report.
# Exit code 0.
python3 scripts/bench_baseline_profile.py all
#   -> /tmp/opencode/wp9615-out/wp9615_baseline.{json,md}
#   -> /mnt/hdd/projects/reference/v096-runs/run-001/bench/wp9615_baseline.{json,md}

# One-time wheelhouse provisioning (the only network step; the runs above used
# the completed cache and made zero network requests):
python3 -m pip download "pedacito @ file:///tmp/opencode/v095-published/pedacito-0.9.5-py3-none-any.whl" \
    --dest /tmp/opencode/wp9615-wheelhouse --only-binary=:all: \
    --python-version 3.12 --implementation cp

# Targeted tests (AGENTS.md: python -m pytest, targeted only): 15 passed, exit 0.
/mnt/hdd/projects/pedacito/.venv/bin/python -m pytest tests/test_wp9615_baseline_profile.py -x -q

# Lint contract: exit 0.
/mnt/hdd/projects/pedacito/.venv/bin/python -m ruff check scripts/bench_baseline_profile.py tests/test_wp9615_baseline_profile.py

# Smoke-scale rerun (fast): exit 0.
python3 scripts/bench_baseline_profile.py profile --quick
```

Worker provenance in the final report: `pedacito.__file__` =
`/tmp/opencode/wp9615-core-venv/lib/python3.12/site-packages/pedacito/__init__.py`,
Python 3.12.12, `network_attempts: []`, `inference_calls: 0`,
`model_loads: 0`, worker bootstrap 0.171 ms, full profile wall 22.8 s,
offline edit check `edit_ok: true` / `edit_content_ok: true`.

## 7. Method notes & residual risks

* **Cold vs warm semantics:** "cold" = first invocation of the op's timing
  pass (no pre-warm calls anywhere; lazy caches unbuilt, first store/schema
  creation included for session ops). OS page-cache state was not dropped (no
  root), so file-cache warmth is a shared constant across cold/warm samples.
  Cold-import numbers use fresh subprocesses (median of 5), matching
  `perf_budget.json` semantics.
* **Recovery/search ordering:** session recovery and retrieval run after the
  write/build passes, so SQLite stores already contain multiple sessions / a
  written index — realistic restart conditions, slightly conservative vs a
  virgin store.
* **Fixtures are Python-only and AST-heavy.** Mixed-language repos exercise
  the tree-sitter chunker path (`chunker_ts`), which is lazy and outside these
  measurements; a follow-up with a polyglot fixture would close that gap.
* **Memory:** tracemalloc captures Python-level allocations; C-level buffers
  (SQLite pages) are only partially reflected — process RSS high-water is
  recorded alongside (`rss_highwater_mib`).
* **Session numbers are host-disk-bound** (SQLite WAL fsync behavior on this
  machine); treat ~0.17 ms/turn as this-host evidence, not a universal bound.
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
| `pip install pedacito` on Python 3.11+, no Node/toolchains/CDN/cloud | Offline `--no-index --only-binary=:all:` install rc=0 on 3.12.12; binary wheels only; no compiler step (§4) |
| Runtime assets bundled | 435-entry wheel: locales, starter packs, data JSON, GUI static, share docs (§3) |
| Optional components isolated + lazy | 12 extras never imported by core; core import 0.087 ms (§3–4) |
| Cold startup recorded | 0.087 ms package / 9.15 ms cli / 75.7 ms CLI cold start (§4) |
| Zero external requests / offline operation | Socket-guarded install workload (index + search + session + **real edit engine**) + full profile run: 0 attempts (§4–5) |
| Prebuilt deps for core installs | tree-sitter + language-pack cp312/abi3 manylinux wheels (§3) |