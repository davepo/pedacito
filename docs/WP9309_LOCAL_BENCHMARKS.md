🌐 **English** | [Español](es/WP9309_LOCAL_BENCHMARKS.md)

# WP-9309 G6c — Local Benchmark Protocol

Status: **implementation + bounded development-calibration windows run; the full
matrix has NOT run and full G6c is NOT certified.** This document describes the
local benchmark runner, its frozen protocol, and how to read its evidence.
**No complete benchmark measurement is claimed here.** The runner is implemented
and validated offline (preflight, freeze, verify, report and **77** offline
runner unit tests; **211** across the plan §6 nine-file targeted suite = 134
repo + 77 runner). Bounded development-calibration windows were run at
development-calibration commits (§9 Run History); the full 2,208-cell matrix has
**not** been run. Every number a bounded or future run produces must come from
raw receipts, never from this document.

Work package: WP-9309 · Gate: G6c · Runner: `bench/wp9309/run.py` ·
Branch: `wp-9309-int` @ planning commit `74febb6311053b4dbd59a362585cf98a6f7fda5f`.

This is bench-only tooling. It does not modify product code, does not make
hosted or paid calls, and does not download anything.

---

## 1. Scope and corpora

Two frozen corpora are scheduled, both hash-verified before any inference:

| Corpus | Source | Tasks | Identity (SHA-256) |
|---|---|---|---|
| Development | `v094_local_comparison_manifest.json` (WP-9501, schema 1) | 32 | file `8649535635bee3cbeffbe7efa970261431efc6cb081bd9d498e3633b5c6da2a4`, registry `60a3d06fa236bfed4553ea660921e71eeffd9acbd815661514ae77acb1e1eff9` |
| Inherited LH7 | `lh7_frozen_tasks.json` (v0.9.1 run01 baselines) | 30 | corpus `c0623801205a42c08ba3f2a8fd5a4db6801cd7e39b8f9bea477640556b216584` |

The 32 development tasks use `suite:id` keys and comprise **15 eval_fixture,
5 language_rubric, 4 noisy_workspace, 8 benchmark_build**. Two task ids
(`go-store-notfound`, `ts-format-price`) appear in more than one suite, so the
`suite:id` key — not the bare id — is the identity. The runner rejects
omissions, duplicates, mismatched digests and unknown tasks.

The inherited LH7 set is 6 tasks each in navigation, multi-turn changes,
cross-file edits, debugging and interrupted recovery. Its fixture source files
are Python and it supplies external checks, preservation constraints and
human-intent rubrics. All 30 run **unchanged**. The runner records the gap
against the broader v0.9.3 real-repository / language-diverse / migration /
greenfield / ambiguity / UI / scale / long-running requirements; supplementary
fixtures must be requested separately through a trusted custodian. The corpus
is never silently redefined and the **v0.9.8 competitive holdouts are never
accessed**.

### Protected separation (LH7)

Only the task **prompts** and **workspace files** are exposed to the measured
harness. Grader scripts (`holdout_script`), answer assertions, forbidden paths
and human-intent rubrics are kept **outside the repository** in the
hash-verified source corpus, represented in the frozen manifest by digests only,
and read at grading time by the runner's independent grader. The harness view
(`lh7_harness_view`) is asserted by tests to contain none of the protected
material.

---

## 2. Frozen execution manifest

`freeze` builds a versioned **outer** execution manifest covering both corpora,
the actual runs, baselines and environment. It is written **before** inference.
The existing `pedacito.comparison.validate_manifest` (WP-9501 development
fixtures) is preserved unchanged and used to validate the inner development
manifest; the outer manifest is a new schema (`WP-9309`/`G6c`).

The manifest freezes, and marks unavailable fields explicitly:

- corpus/task/grader/fixture digests (per `suite:id` and per `lh7:id`);
- builder wheel identities (candidate, v0.9.2, v0.9.5) and install mode;
- model/GGUF/companion/template/server/backend/args/sampling/reasoning/tools/
  context/endpoint/hardware/driver/OS;
- seeds, ordered schedule, permissions, limits and telemetry;
- baseline wheel identities.

Weight hashes are computed only when a local GGUF path is configured; otherwise
each tier is recorded with `weight_hash_status: "unavailable"` (or
`"skipped-at-request"`), never fabricated.

---

## 3. Commands

All commands take a TOML config (see `bench/wp9309/config.example.toml`) and an
output directory **outside the repository**. The runner refuses evidence paths
inside the working tree.

```bash
# Read-only preflight: loopback server/model inventory, wheel hashes,
# comparator probes, bwrap/network/credential isolation, offline adverse
# controls. NEVER runs model inference.
python bench/wp9309/run.py preflight --config "$CONFIG" --out "$OUT"

# Build the frozen outer execution manifest + deterministic schedule.
python bench/wp9309/run.py freeze --config "$CONFIG" --out "$OUT" \
    [--run-id ID] [--phase development-calibration|final-frozen-candidate] \
    [--skip-weight-hashes]

# Run one lane under a hard window cap, with checkpoint/resume.
python bench/wp9309/run.py execute --manifest "$OUT/manifest.json" \
    --lane development --window-seconds 14400 --resume
python bench/wp9309/run.py execute --manifest "$OUT/manifest.json" \
    --lane lh7 --window-seconds 14400 --resume

# Re-verify evidence integrity, receipt hashes and coverage.
python bench/wp9309/run.py verify --manifest "$OUT/manifest.json"

# Aggregate scorecards (per corpus x harness x model x context x cold/warm x rep).
python bench/wp9309/run.py report --manifest "$OUT/manifest.json" \
    [--v095 /path/to/lh7_eval_095.json]
```

`execute` has only been run in **bounded development-calibration windows**
(§9 Run History), never as the full 2,208-cell matrix, and only ever against
the local loopback Lemonade server with zero hosted/paid calls. Offline unit
tests exercise it with fake servers and scripted clients. The full matrix and
full G6c qualification remain unexecuted/unverified.

### Configuration and evidence paths

- Config example: `bench/wp9309/config.example.toml`.
- Default evidence root (config `paths.evidence_root`):
  `$REF/v096-runs/run-001/bench/wp9309/<artifact-sha256>/<run-id>/`, written
  through coordinator-authorized evidence handling. Private fixture/grader
  bodies stay outside the repository.
- Per-run evidence: `manifest.json`, `inventory.json`, `schedule.json`,
  `comparator-probes.json`, `attempts.jsonl`, `events.jsonl`,
  `telemetry.jsonl` (via sampler), `graders/`, `verification.json`,
  `scorecard.{json,md}`, `cleanup.json`, `checkpoint.json`,
  `quarantine.jsonl` (on mismatch) and a `sha256sums.json` inventory.

---

## 4. Execution protocol

### Schedule

Frozen seed **20260903**. One seeded task shuffle per corpus, identical across
arms/tiers/contexts so cells stay paired. Blocks iterate
arm → tier → context → repetition so repetition 0 (cold) keeps the model loaded
across repetitions 1..n (warm).

- **Development:** 32 tasks × 4 primary tiers (Qwen3.5-4B, Qwopus-3.5-9B,
  Qwen3-14B, Qwen3.8-27B) × contexts 8192/16384 × 3 seeded repetitions =
  **768 root observations**, including **192 builds**.
- **LH7:** 30 tasks × tiers × contexts × repetitions for the candidate and the
  v0.9.2 baseline arms = **1,440 observations**; one verified external harness
  would add 720, and the published v0.9.5 baseline a further 720 — **only when
  READY** with a verified isolated local profile. **Arm dispatch guard:** every
  cell dispatches on its `arm`. A non-candidate arm with no configured/verified
  isolated environment or command emits an `attempt-blocked` receipt
  (`<arm>-arm-unconfigured` / `-unverified`) and the **candidate harness is never
  invoked in its place**; a configured arm dispatches to that isolated
  environment/command and stamps the receipt with that arm's **actual** artifact
  identity/wheel SHA (plan §4B).
- The optional separate **35B** tier and the **32768**-context observations are
  separately budgeted extensions, **unexecuted by default**, with no
  extrapolation from other contexts.

### Cold/warm and limits

- One active task and one loaded LLM; exclusive GPU/server use.
- Repetition 0 runs **cold**: confirm unload and empty health, load the
  prescribed model, verify health and actual context. Repetitions 1 and 2 run
  **warm** against the same loaded model with fresh workspace, session and
  profile state; observed prefix/cache reuse is recorded. No unrecorded
  corpus warm-up.
- Inherited limits: **180 s** wall-clock per attempt, **180 s** grader ceiling,
  at most **2** repair rounds and **2** retries, **zero** hosted spend. The
  wall-clock cap is **enforced** around each harness attempt (a watchdog raises
  a recorded `timeout`, an eligible infrastructure failure); the window deadline
  is also re-checked **between retries** so a capped window never starts another
  attempt. If the cap prevents a build from completing, that is recorded.
- Final unload and health check after each window.

### Retry / repair separation

Retries apply **only** to declared eligible infrastructure failures
(`timeout`, `server_error`, `sandbox_failure`, `crash`). A graded outcome
(test failure, wrong answer, tampering) is **never** retried. A retry is
recorded as its own receipt (`attempt_kind: "retry"`) and **never substitutes
for a scheduled repetition**; the protocol cold/warm label is not relabeled.
First failures and unsuccessful retries are preserved. Model repairs, retries,
human approvals/corrections and redundant calls are separate observations — the
runner does **not** proxy human corrections from repair calls or search
mismatches (the prior defect).

### Builds

The 8 `benchmark_build` tasks use the **real scaffold generation path**
(`benchmarks.run_benchmark` with `generator=None`, i.e. `pedacito.scaffold.run_new`
with `apply=True`). A synthetic generator is **never** substituted for a scored
row. A build root is verified only when generation succeeded **and** the frozen
model-test and hidden-rubric (holdout) suites pass. The generated project digest
and independent results are retained.

### Resume, quarantine and stop rules

Attempt receipts are appended atomically with a content hash. Resume only after
checking candidate, manifest, fixture, grader, environment and completed receipt
hashes. Mismatched runs are **quarantined** (`quarantine.jsonl`), never scored.
Interrupted observations retain their actual elapsed time. The runner stops
immediately on forbidden traffic, wrong model, grader exposure, protected-file
corruption, unexplained evidence loss or sandbox escape, preserving partial
coverage and marking the remaining obligations **BLOCKED**. A hard window cap
triggers a clean stop, unload and `cleanup.json`.

### Network and isolation

Provider credentials, proxy variables and personal configuration are removed.
External egress, redirects, downloads, automatic fallbacks and telemetry are
denied; only the trusted controller's exact Lemonade loopback destination is
permitted (enforced by `GuardedHTTP`, which refuses any other URL). Generated
tests and graders run without network access in disposable `bwrap` sandboxes
with the workspace as the only writable mount and no host home or source-tree
access. `bwrap` enforcement is proven by preflight before it is relied on.

---

## 5. First useful action (predeclared)

First useful action is **the first observable task-relevant action of the
measured harness**: (a) a read/search step or tool observation whose content
targets a file of the task fixture/workspace, (b) an applied valid edit, or
(c) for question/navigation tasks, the first reply citing at least one task
workspace file. **Response arrival alone is never a useful action** — the prior
runner's defect of treating first response as useful action is not inherited.

Because the current product harness records steps without per-step timestamps,
the observed epoch is reported as a **bound** (lower = previous call return,
upper = the request time of the call whose messages first carried the action's
observation). Unobservable values stay `null` with a missing flag.

---

## 6. Scorecard interpretation

`report` emits `scorecard.json` / `scorecard.md` per
**corpus × harness × actual model × context × cold/warm × repetition**:

- scheduled / attempted / measured / failed / blocked / independently verified
  roots;
- first-pass and final solved counts/rates;
- verified solves/hour using **total elapsed time including failed attempts,
  retries, loads, swaps and grading**;
- root completion p50/p95 (computed independently of `lh7_scorecard`, whose
  latency percentiles use attempt durations and whose tier bands can pool
  4B/9B/14B), first-useful-action latency, attempts, human interventions, model
  repairs, redundant calls, prompt/output tokens, prompt tokens per solve, cache
  reuse and memory;
- confidence intervals and paired differences using **task-cluster bootstrap**
  (seeded, deterministic), plus repeat-level spread and sample counts. The
  **solves/hour CI** is a task-cluster bootstrap over per-root
  `(verified, total elapsed seconds)` pairs, recomputing `verified·3600/elapsed`
  per resample, so its units match `verified_solves_per_hour` (it is **not** a
  pass-rate CI); the method is recorded in each cell's
  `solves_per_hour_ci_method`.

Rules enforced by the runner and asserted by tests:

- attempts are **deduplicated per repetition**; a repeated success never counts
  as an additional unique root;
- **all** receipts for a root (primary, retries, and blocked/unfinished
  attempts) contribute to `elapsed_seconds`; tokens, model repairs and memory
  aggregate across every finished attempt;
- a root is **verified** only when its final outcome passed **and** no passing
  attempt (including a retry) carries `pending_human_review` — a retry that
  passes pending stays pending, never verified;
- **unknown counters remain `null`** with coverage — never a fabricated zero;
  `redundant_calls` is **never proxied from `search_mismatches`** (plan §2
  forbids repair/search proxies) and stays `null` with a
  `redundant-calls-unobservable` flag unless a real redundant-call metric
  exists; build `model_repairs` is read from the build result's `repair_rounds`;
- **zero solves are explicit** (`zero_solves: true`); undefined per-solve ratios
  are `null`;
- **no missing row, unavailable comparator, unfinished human review or
  development-only wheel earns a qualification pass**; blocked roots are never
  passes;
- LH7 roots with automated passes but **pending human-intent review** are
  recorded as pending, not verified;
- receipts are **validated (hash, run id, manifest identity, task digests)
  before scoring**; corrupt/cross-run receipts are quarantined and excluded, and
  the exclusion count is surfaced in `scorecard.excluded_receipts`;
- the measurement phase is labeled (**development-calibration** vs
  **final-frozen-candidate**); hosted/hybrid lanes are **unexecuted**.

### Targets and comparisons

Targets against matched v0.9.2: **+25%** verified solves/hour, **+10 pp**
first-pass, **−30%** corrective interventions, **−40%** redundant calls,
**−25%** prompt tokens per solve, **−25%** time to first useful action. Misses,
causes, uncertainty and individual small-tier regressions are published.
Historical v0.9.5 comparisons use **only the comparable intersection** and
disclose the changed server, wheel and protocol; deltas stay `null` until a full
current observation of the same intersection exists under this protocol.

---

## 7. Limitations and unavailable items

Bounded development-calibration windows were run (§9), but the **full 2,208-cell
matrix has not run and full G6c is NOT certified**. The following remain
unresolved or unexecuted and are recorded as such, never faked:

- **Full G6c NOT certified.** Missing/insufficient evidence: the candidate is a
  **development-calibration editable repo-source install** (not the exact
  G6b/WP-9628 frozen wheel distribution); **0 LH7 held-out observations** were
  executed; the **final frozen candidate**, **R13 human cohort**, **larger
  hardware (Apple Silicon / genuine multi-GPU)**, **a compatible external
  comparator**, and the **expanded protected corpus** are all absent. No
  qualification pass is claimed.
- **R13 human cohort:** ≥10 independent new users, target ≥9/10 completing
  within 300 s warm (cold and LAN separate). Automated benchmarks cannot supply
  participant evidence. Tracked separately.
- **Apple Silicon and genuine multi-GPU:** unresolved. The tested host is Linux
  x86_64 with one discrete RX 7900 XTX 24 GB plus an integrated GPU; integrated
  graphics do not establish multi-discrete-GPU qualification.
- **External comparator unproven:** Pi, Aider, OpenCode, Claude and DeepSeek
  executables are absent from PATH; the desktop-bundled OpenCode CLI has no
  verified isolated local profile. `probe_comparators` reports
  `BLOCKED_UNAVAILABLE`/`BLOCKED_INCOMPATIBLE` honestly. No hosted fallback is
  used. A compatible external comparison is **unproven**.
- **Development vs final wheel:** measurements at commit `74febb63` are labeled
  **development calibration**. The candidate in the current venv is an
  **editable install from the repository source tree** (flagged in
  `inventory.json`); final G6c requires the exact G6b/WP-9628 frozen
  distribution in a wheel-installed isolated environment, with fresh
  qualification. Unrelated smoke wheels are excluded.
- **Expanded v0.9.3 corpus coverage gap:** the inherited LH7 30-task set does
  not span the full v0.9.3 real-repository/language-diverse/migration/greenfield/
  ambiguity/UI/scale/long-running requirement space; the gap is recorded.
- **Hosted/hybrid lanes:** unexecuted (forbidden). Zero authorized hosted spend.
- **35B tier and 32768 context:** separately budgeted extensions, unexecuted by
  default.

### Product-code gaps (reported separately; not edited here)

Per scope, product code was **not** modified. Two gaps were observed and are
reported for separate scoping:

1. **No per-step timestamps in the harness steps log.** First-useful-action
   time can only be bounded, not measured exactly (see §5). This is a
   WP-9319-class instrumentation gap.
2. **In-product test/grading subprocesses are not bwrap-sandboxed.**
   `evalrun`/`benchmarks` run their pytest/holdout subprocesses in-process under
   the harness environment (no network env, isolated HOME) but not inside a
   disposable sandbox. The runner sandboxes the LH7 external holdout checks it
   controls; sandboxing the product's own test subprocesses would require
   product support.

---

## 8. Honesty statement

No result in this document is a complete benchmark measurement. The bounded
development-calibration windows (§9) are partial and are labeled as such; the
full matrix has not run. The runner fails closed: missing rows are BLOCKED,
unknown counters are null, zero solves are explicit, pending human review is not
verified, blocked/unconfigured baseline arms are never scored as candidate
results, and no aggregate hides a small-model regression or an integrity
failure. Full G6c qualification remains BLOCKED wherever required evidence is
missing, and this tooling receives an implementation verdict only — **not**
self-certification of benchmark qualification.

---

## 9. Run history (bounded development-calibration windows)

These were bounded local windows against the loopback Lemonade server only
(zero hosted/paid calls, no downloads). They are **partial** and **not**
qualification evidence. The full 2,208-cell matrix has not run.

| Window (commit) | Outcome | Notes |
|---|---|---|
| `devcal-05b10cb2` | **blocked** | Live execute blocked at model load (pre-fix). |
| `devcal-8d9b195a` | **partial** — 5 measured, 4 pre-fix crashes | eval_fixture cells crashed on an int `steps` row (no receipt); fixed afterward. |
| `devcal-483c81a3` | **partial** — 30 measured (19 pass / 11 fail), 738 unexecuted | Development lane only; LH7 not executed; window stopped before completion. |

> A fourth directory, `devcal-604591eb`, holds freeze/preflight artifacts only
> (no `attempts.jsonl`, no scorecard; `inference_performed: false`): it never
> executed a cell and contributes no measurement.

After `483c81a3` an independent acceptance returned FAIL (5 blocking + 5
recommended defects). Those were fixed in the current repair pass (arm dispatch,
LH7 git baseline, pre-scoring receipt validation, scorecard aggregation,
redundant-call proxy removal, live env stripping, hardware PCI identity,
wall-clock cap, tier-band mapping and freeze cross-check), each with offline
regression tests. **No live matrix has been run since those fixes**; the next
bounded window must be re-authorized by the coordinator. None of these windows
constitute a G6c qualification pass.