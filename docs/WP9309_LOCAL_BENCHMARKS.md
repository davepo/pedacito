🌐 **English** | [Español](es/WP9309_LOCAL_BENCHMARKS.md)

# WP-9309 G6c — Local Benchmark Protocol

Status: **implementation + bounded development-calibration windows run +
WP-9309 REPAIR 2 (readiness findings D01–D16), REPAIR 3 (independent review
findings R2-F01–R2-F07), the post-REPAIR-3 follow-up (R3-F01–R3-F03), the
WP-9309 action-log consumer update for the WP-9630 product action telemetry
and the G6c-prep offline bench repair (comparator `--version` probe +
final-gate residuals + isolated-config provider policy) applied; the full
matrix has NOT run and full G6c
remains explicitly BLOCKED — an offline repair cannot certify qualification.**
This document describes the local benchmark runner, its frozen protocol, and how
to read its evidence. **No complete benchmark measurement is claimed here.** The
runner is implemented and validated offline (preflight, freeze, verify, report
and **173** offline runner unit tests; **307** across the plan §6 nine-file
targeted suite = 134 repo + 173 runner). Bounded development-calibration windows
were run at development-calibration commits (§9 Run History); the full matrix
(core 2,208 cells; final minimum 2,928 with one verified external comparator;
optional 3,648 with the published v0.9.5 baseline) has **not** been run. Every
number a bounded or future run produces must come from raw receipts, never from
this document.

Work package: WP-9309 · Gate: G6c · Runner: `bench/wp9309/run.py` (version
`wp9309-g6c-5`) · Branch: `wp-9309-r2` @ base commit
`02686081` (v0.9.6-dev), carrying the WP-9309 REPAIR 1 (F01–F10), REPAIR 2
(D01–D16), REPAIR 3 (R2-F01–R2-F07) and the post-REPAIR-3 follow-up
(R3-F01–R3-F03) fixes. The accepted pre-repair head was
`4c6973ec`. The current consumer update
(`wp-9309-actionlog` @ base `2b7541c3`, which integrated the WP-9630 product
action telemetry) updates the bench/docs consumers only: no product code is
edited here.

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
- builder wheel identities (candidate, v0.9.2, v0.9.5) and install mode — the
  candidate section records the **wheel path, SHA-256, size, distribution
  metadata version, `direct_url`/editable state, actual import origin,
  `sys.prefix`, Python, runner file SHA-256/version, config hash and source
  commit** (WP9309-D01/D02);
- model/GGUF/companion/template/server/backend/args/sampling/reasoning/tools/
  context/endpoint/hardware/driver/OS;
- seeds, ordered schedule, permissions, limits and telemetry;
- baseline wheel identities;
- a **per-arm expected artifact identity map** (`artifact_identities`:
  candidate wheel SHA; v0.9.2/v0.9.5 wheel SHAs; comparator
  binary/profile/version/config digests) used to validate every receipt
  against its own arm (WP9309-D03);
- the **verified environment/command/profile specs** and the **frozen config
  hash** — execute refuses drift against them (WP9309-D09/D10);
- the exact **runner binary identity** (version + file SHA-256).

Weight hashes are computed only when a local GGUF path is configured; otherwise
each tier is recorded with `weight_hash_status: "unavailable"` (or
`"skipped-at-request"`), never fabricated. The **final phase
(`final-frozen-candidate`) fails closed** on missing/mismatched wheel hashes,
editable/source candidate imports, skipped weight hashes of the **scheduled
primary tiers** (the optional 35B tier is required only when actually
scheduled — it is unexecuted by default), missing
server/model/template/sampling/reasoning/tools/effective-context metadata, and
`--force`/`--skip-weight-hashes` are refused in that phase (WP9309-D02,
WP9309-R2-F07).

The production runner **never inserts the repository root into `sys.path`**
(WP9309-D01): `pedacito` resolves only from the interpreter's installed
site-packages, so a repo-source (editable) tree can never shadow the installed
candidate wheel. Final evidence runs from an immutable runner copy outside the
repo/candidate tree (e.g. `python -I <copy>/run.py` from a neutral cwd); the
configured source-repo roots (`[candidate] source_repo_root`,
`[paths] source_repo_roots`) drive the outside-repo evidence checks and the
source-commit recording. Isolated runner/import identity assertions verify that
the candidate import resolves under site-packages and that no source path is
importable as `pedacito`.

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
    [--v095 /path/to/lh7_eval_095.json] \
    [--human-review /path/to/independent_review.json]
```

`execute` has only been run in **bounded development-calibration windows**
(§9 Run History), never as the full matrix, and only ever against the local
loopback Lemonade server with zero hosted/paid calls. Offline unit tests
exercise it with fake servers and scripted clients. The full matrix and full
G6c qualification remain unexecuted/unverified.

### Configuration and evidence paths

- Config example: `bench/wp9309/config.example.toml` — parsed with `tomllib`
  and schema-asserted by the offline tests. It carries the candidate
  wheel/source-repo section, the model/weights section, the server
  backend/args/template/sampling/reasoning/tools/effective-context metadata,
  full dict-shaped `[environments.<arm>]` examples for baseline/comparator
  arms, and `[comparators.known_paths]` + `[comparators.profiles.<name>]`.
- **Evidence path behavior (honest scope):** `paths.evidence_root` is the
  configured permanent evidence root; the runner enforces that the output path
  lives **outside the repository working tree and outside every configured
  source-repo root** (`_require_outside_repo`). The historical
  `<artifact-sha256>/<run-id>` subpath convention is a coordinator handling
  convention, **not** something the runner enforces or creates.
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
across repetitions 1..n (warm). Each cell's `harness` label is its **actual arm
identity** (`pedacito` candidate; `pedacito-v0.9.2`/`pedacito-v0.9.5` baselines;
`pi`/`opencode`/`aider` comparators) — never a blanket "pedacito"
(WP9309-D10).

- **Development:** 32 tasks × 4 primary tiers (Qwen3.5-4B, Qwopus-3.5-9B,
  Qwen3-14B, Qwen3.8-27B) × contexts 8192/16384 × 3 seeded repetitions =
  **768 root observations**, including **192 builds**.
- **LH7:** 30 tasks × tiers × contexts × repetitions for the candidate and the
  v0.9.2 baseline arms = **1,440 observations**. The `baseline_v092` arm is
  **always scheduled** (720 cells); when its isolated environment is
  unconfigured/unverified its cells are recorded BLOCKED, never faked. One
  verified external harness would add 720, and the published v0.9.5 baseline a
  further 720 — comparator/baseline_v095 arms are scheduled **only when fully
  READY**: product probe READY + bench-side independent profile verification +
  a verified strict-dict environment spec (WP9309-D06/D09/D10).
- **Matrix counts:** the preserved development freeze carries **2,208** cells
  (768 dev + 720 candidate LH7 + 720 `baseline_v092` LH7). The **final minimum
  with one verified external comparator is 2,928** (768 + 1,440 + 720); the
  optional published v0.9.5 baseline adds 720 → **3,648**.
- **Arm dispatch guard:** every cell dispatches on its `arm`. A non-candidate
  arm with no configured/verified isolated environment or command emits an
  `attempt-blocked` receipt (`<arm>-arm-unconfigured` / `-unverified`) and the
  **candidate harness is never invoked in its place**; a configured arm
  dispatches to that isolated environment/command (strict allowlist env,
  sanitized payload, per-attempt HOME/XDG, killable subprocess) and stamps the
  receipt with that arm's **actual** artifact identity/wheel SHA (plan §4B,
  WP9309-D03/D04).
- The optional separate **35B** tier and the **32768**-context observations are
  separately budgeted extensions, **unexecuted by default**, with no
  extrapolation from other contexts.

### Cold/warm and limits

- One active task and one loaded LLM; exclusive GPU/server use; serialized
  execution (max concurrent 1).
- Repetition 0 runs **cold**: confirm unload and empty health, load the
  prescribed model, verify health and actual context. Repetitions 1 and 2 run
  **warm** against the same loaded model with fresh workspace, session and
  per-attempt profile state; observed prefix/cache reuse is recorded. No
  unrecorded corpus warm-up. The receipt's `physical_model_state` is truthful:
  `fresh-load` (cold, load occurred), `loaded` (warm, model already loaded),
  `reloaded` (warm cell after a window resume forced a reload)
  (WP9309-D10).
- Inherited limits: **180 s** wall-clock per attempt, **180 s** grader ceiling,
  at most **2** repair rounds and **2** retries, **zero** hosted spend.
- **Hard window cap (WP9309-D12):** the remaining window budget is computed
  before every attempt/retry and the attempt watchdog timeout is **capped by
  the remaining time**, so one attempt can never overrun the window by the full
  cap; any overrun is recorded explicitly (`window-overrun` flag +
  `window_overrun_s`). Load/unload/warm-reload/workspace-preparation/
  first-inference phase events with epochs and durations are recorded on each
  receipt.
- **Killable watchdog (WP9309-D07):** each harness attempt runs in a forked
  **child process** (own process group); on timeout the group gets SIGTERM then
  SIGKILL and is **reaped before** any retry or the next cell — a hung harness
  cannot continue inference, client calls, workspace writes or GPU/server use
  (the previous implementation's abandoned `ThreadPoolExecutor` thread could
  not be killed; that limitation is fixed). An attempt that cannot be killed
  stops the lane and BLOCKS the remainder rather than retrying. Isolated-arm
  subprocesses use the same process-group kill.
- Final unload and health check after each window; `verify` checks the cleanup
  unload success and empty health, the `sha256sums.json` inventory and
  auxiliary grader evidence (WP9309-D11).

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

Attempt receipts are appended atomically with a content hash. Resume validates
every receipt against its **schedule cell** (arm/corpus/harness/tier/model/
context/repetition/cold-warm/root/cell/task key), its **arm's expected artifact
identity** (the candidate wheel check is never applied to baseline/comparator
receipts), the manifest identity, run id and task fixture/grader digests — with
strict (final-phase) validation rejecting null artifacts/digests on finished
receipts (WP9309-D03/D11). Mismatched, wrong-arm, mixed-arm or corrupt receipts
are **quarantined** (`quarantine.jsonl` with reasons), never scored; blocked
receipts carry their own arm's artifact (never the candidate's). Interrupted
observations retain their actual elapsed time. The runner stops immediately on
forbidden traffic, wrong model, grader exposure, protected-file corruption,
unexplained evidence loss, sandbox escape or an unkillable attempt, preserving
partial coverage and marking the remaining obligations **BLOCKED**. A hard
window cap triggers a clean stop, unload and `cleanup.json`.

`verify` and `report` validate the manifest/schedule themselves (a tampered
manifest can never drive verification or scoring), check cleanup unload/health
content, the sha256 inventory and auxiliary grader evidence, report skipped
malformed lines and unknown/quarantined receipts, and compute resume
compatibility instead of assuming it (WP9309-D11).

### Network and isolation

Provider credentials, proxy variables and **personal comparator configuration
(`OPENCODE_*`/`OPENCHAMBER_*`, WP9309-D13)** are detected by the isolation
check and removed from live execution. `GuardedHTTP` enforces an **exact
normalized endpoint/path allowlist** (the `/api/v1-extra`-style prefix bypass is
closed) and **refuses every redirect** whose target is not exactly allowlisted.
**Honest scope (WP9309-D05/D13):** `GuardedHTTP` is an in-process guard for the
runner's own control-plane calls; the product/client/tests and isolated
comparator arms are **not** OS-egress-enforced by it — outer sandbox/egress
control is required for that, and the final phase fails closed unless bwrap
enforcement is independently proven. Generated LH7 holdout/grader subprocesses
the runner controls run without network access in disposable `bwrap` sandboxes
with the workspace as the only writable mount; **the final phase never falls
back to unsandboxed grading** (a missing/disabled bwrap BLOCKS the cell), and
development-calibration runs without bwrap record the honest
`sandbox_enforced: false` flag. The **product's own** test/holdout/build-
generation subprocesses run inside strict `confinement.run_confined` (WP-9629:
bubblewrap on Linux with a minimal read-only allowlist, failing closed
`confinement-unavailable` without a qualifying backend — never unsandboxed);
the pre-WP-9629 baseline wheels predate this confinement (see §7 product
gaps).
Isolated comparator/baseline arms receive a **strict environment allowlist**
(no personal `OPENCODE_*`/`OPENCHAMBER_*`/proxy/credential variables, forced
per-attempt disposable HOME/XDG) and only the **sanitized harness-view
payload** — protected LH7 `external_checks`/holdout/rubric fields never enter
their workspace (WP9309-D04). Per-attempt HOME/XDG/profile directories are
created under each attempt workspace; the in-process `pedacito` config path is
frozen at import time and bound to the run instance directory (documented
limitation — WP9309-D12).

---

## 5. First useful action (predeclared)

First useful action is **the first observable task-relevant action of the
measured harness**: (a) a read/search step or tool observation whose content
targets a file of the task fixture/workspace, (b) an applied valid edit, or
(c) for question/navigation tasks, the first reply citing at least one task
workspace file. **Response arrival alone is never a useful action** — the prior
runner's defect of treating first response as useful action is not inherited.

Since WP-9630 the candidate product records bounded, redacted per-action
telemetry (schema `pedacito.actions.v1`). Its harness rows/results carry
additive `action_log`/`action_log_meta`/`timestamps`/`replies`/`changed`/
`first_useful_action` fields, and the product `first_useful_action` records
the first useful action with real wall-clock and monotonic timestamps:
`kind`, `observed`, `timestamp_epoch`, `timestamp_mono`, `elapsed_s`,
`epoch_lower`/`epoch_upper`, `precision` (`exact` dispatch point or `bounded`
reply window), `action_seq` and `missing_flags`.

**Product telemetry consumption (preferred).** When a measured harness row
carries an observed product `first_useful_action`, the runner consumes it
verbatim after basic sanity validation: `exact`/`bounded` precision is kept as
recorded, the product timestamp/epoch bounds/elapsed/kind/action_seq ride on
the receipt, and the product `missing_flags` are preserved verbatim. The
sanity check rejects (never silently corrects) claims that are malformed,
unobserved, carry an unknown precision, violate the bound ordering
`lower <= timestamp <= upper`, have negative `elapsed_s`, a non-positive or
out-of-window `epoch_lower`/`epoch_upper`, or a timestamp outside the attempt
window (slack `PRODUCT_TS_SANITY_SLACK_S`); malformed `missing_flags` (not a
list/tuple) are ignored, never crash and never split into characters;
rejections are flagged (`product-telemetry-*` missing flags) and fall back to
the runner tracker. `run_build_task` surfaces the `BenchmarkResult` object's
telemetry (attribute or `to_dict` access) into the harness row — including the
raw `action_log` — so builds are consumed like any other row with their entry
counts intact. The receipt also carries an additive
`action_log_summary` (schema version, truncated/dropped/complete meta, entry
count and a bounded redacted first-useful entry summary — never prompts, raw
replies or secrets); truncated/partial logs keep their flags, since the
recorder preserves the earliest actions.

**Runner tracker fallback (approximate, never exact).** A row only counts as
carrying product telemetry when it actually has some: a non-null
`first_useful_action`, a non-empty `action_log_meta` or a non-empty
`action_log`. A `timestamps` dict alone is **not** a marker, so valid
opencode_adapter comparator rows (whose contract requires `timestamps`) and
default-empty `BenchmarkResult`s (`action_log=[]`/`action_log_meta={}`) are
correctly classified as having **no** product telemetry — `present: false`, no
malformed flag. Rows without product telemetry — old rows, the LH7 bench path,
comparator arms and injected fakes — keep the predeclared request/return bound
(WP9309-D08): lower = the **previous call return**, upper = the **request time
of the first later call whose messages first carried the observation** (or the
final call return when no later call exists). The first call only carries the
task prompt, so observation-carrying calls start at the second call; a
single-exchange attempt has no previous call return (lower stays null with a
flag). Every fallback result is stamped `source: "runner-tracker"` and
`precision: "approximate"` (with `first-useful-bound-approximate` when bounds
exist) — a fallback is never claimed exact. The receipt's `first_useful_action`
distinguishes the three origins explicitly: `source: "product-action-log"` with
`precision "exact"/"bounded"`, `source: "runner-tracker"` with `precision
"approximate"`, or unobserved (`observed: false`, null bounds). Unobservable
values stay `null` with a missing flag — never fabricated; a development row
with an integer `steps` count and no telemetry remains honestly unobservable.
The OpenCode comparator adapter contract requires timestamps in its JSON rows
so comparator first-useful timing is observable when that arm runs.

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
  reuse and memory. First-useful aggregation is **precision-aware**: the exact
  product timestamp is preferred when present, bounded product windows and
  runner-approximate bounds use the upper bound, and each cell carries an
  additive `first_useful_precision_counts` mix (exact / bounded /
  approximate / unobserved) so the scorecard never blurs the three origins;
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
  recorded as pending, not verified. `report --human-review <file>` imports
  **independently validated** human-intent review evidence (signed/annotated
  per task/root with a 64-hex evidence digest, independent reviewer declared,
  unknown cells rejected, conflicting resolutions rejected, **never
  auto-passed**); a pending root becomes verified **only** with such evidence.
  Without it, pending stays pending and the verified LH7 metrics stay blocked
  (WP9309-D16). The final freeze gate carries this as a **non-blocking
  residual** (`gate['residuals']`): the review happens after the measured
  attempts, so it never blocks the final freeze and never earns a
  verification pass by itself (§7).
- receipts are **validated (hash, run id, manifest identity, schedule cell,
  arm artifact, task digests) before scoring**; corrupt/cross-run/wrong-arm/
  mixed-arm receipts are quarantined and excluded, and the exclusion count,
  reasons, malformed-line skips and unknown receipts are surfaced in
  `scorecard.excluded_receipts`;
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

Bounded development-calibration windows were run (§9), but the **full matrix
has not run and full G6c is NOT certified**. The following remain unresolved or
unexecuted and are recorded as such, never faked:

- **Full G6c NOT certified — BLOCKED.** The tooling preflight verdict is
  deliberately **separate from the final qualification gate**
  (WP9309-D16): a passing preflight never certifies qualification. The final
  phase emits BLOCKED/FAIL for a missing candidate wheel/weights, an
  unverified baseline/comparator, bwrap enforcement failure or missing
  mandatory evidence. With those real inputs complete the final gate can
  PASS: the first-useful precision gap and the pending LH7 human-intent
  review are **non-blocking residuals** of the gate (`gate['residuals']`,
  preflight `final_qualification`, freeze inventory `final_gate_residuals`),
  tracked per row/scorecard and by `report --human-review` after the measured
  attempts — a freeze PASS never claims verified LH7 metrics or exact
  full-matrix first-useful precision (WP-9309 G6c-prep repair). Missing/
  insufficient evidence: the candidate is a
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
- **External comparator unproven:** Pi, Aider, Claude and DeepSeek executables
  are absent from PATH. The desktop-bundled OpenCode CLI v2.5.1 exists at
  `/home/dave/.var/app/ai.opencode.opencode/config/ai.opencode.desktop/cli/2.5.1-x64/opencode-cli`
  (not on PATH); without `[comparators.known_paths]` wiring `probe_comparators`
  reports `BLOCKED_UNAVAILABLE`, and with the known path but no verified
  profile it reports `BLOCKED_INCOMPATIBLE`. The bench now wires
  `[comparators.known_paths]`/`[comparators.profiles.<name>]` and validates
  profiles **independently** of the product's declaration-only check: binary
  path/SHA-256/version, isolated dirs, exact loopback provider/model, disabled
  external providers, budgets/timeouts and the wrapper contract
  (`bench/wp9309/opencode_adapter.py`) must all verify before the arm is
  scheduled (WP9309-D04/D06). **G6c-prep repair:** the `--version` probe used
  to force the unwritable `HOME=/nonexistent-wp9309`, so the real OpenCode
  v2.5.1 CLI — which creates `$HOME/.local/share/opencode/log` at startup —
  failed with PermissionDenied and a real profile could never validate; the
  probe now runs against a fresh disposable writable HOME/XDG tree with a
  minimal sanitized env (timeout, no network, cleanup) and still fails closed
  on a missing/non-executable/timed-out binary. **No owner-authorized profile
  has been supplied to this repo's evidence yet**, so the comparator remains
  unproven; a declaration-only profile is rejected, never READY. No hosted
  fallback is used.
- **Development vs final wheel:** measurements at the development-calibration
  commits are labeled **development calibration**. The candidate in the current
  venv is an **editable install from the repository source tree** (flagged in
  `inventory.json` and BLOCKED by the conditional candidate-identity check);
  final G6c requires the exact G6b/WP-9628 frozen distribution in a
  wheel-installed isolated environment, with fresh qualification. Unrelated
  smoke wheels are excluded.
- **Preserved evidence vs Repair 2 validation:** receipts from the
  pre-Repair-2 windows (`devcal-483c81a3` etc., runner `wp9309-g6c-1`) carry
  blanket `harness="pedacito"` labels and `wheel_sha256: null` candidate
  identities; under the Repair 2 schedule-cell/arm-artifact binding they would
  be **quarantined** on resume/verify/report. They are not qualification
  evidence and are not re-scored.
- **Expanded v0.9.3 corpus coverage gap:** the inherited LH7 30-task set does
  not span the full v0.9.3 real-repository/language-diverse/migration/greenfield/
  ambiguity/UI/scale/long-running requirement space; the gap is recorded.
- **Hosted/hybrid lanes:** unexecuted (forbidden). Zero authorized hosted spend.
- **35B tier and 32768 context:** separately budgeted extensions, unexecuted by
  default.
- **First-useful-action target:** the "−25% time to first useful action" target
  is now measurable for candidate development/build rows through the WP-9630
  product action telemetry (exact/bounded `first_useful_action`, §5), but the
  comparator arm still requires adapter timestamps and the LH7 bench path stays
  flagged approximate, so the target is not yet measurable across the full
  matrix. This precision gap is recorded as a **non-blocking residual** of the
  final gate (`gate['residuals']`, preflight `final_qualification`, freeze
  inventory) and tracked per row/scorecard as an exact/bounded/approximate/
  unobserved mix; it never blocks the final freeze and is never claimed away —
  full G6c still requires the matrix to actually run and the mandatory metric
  to be measured before the target can be judged.

### Product-code gaps (reported separately; not edited here)

Per scope, product code was **not** modified. Both former product-code gaps
are now **resolved by their product WPs** and are recorded here as history; the
remaining blockers are the true external inputs, not product code:

1. **Per-step timestamps in the harness steps log — RESOLVED by WP-9630
   (`2b7541c3`).** `evalrun.run_task`/`run_rubric_task` rows and the
   `BenchmarkResult` now carry bounded `pedacito.actions.v1` action telemetry
   (`action_log`/`action_log_meta`/`timestamps`/`replies`/`changed`/
   `first_useful_action`), so first-useful-action time is observed exactly or
   bounded (not merely runner-approximate) for candidate development rows.
   The bench consumes it per §5. Comparator arms and the LH7 bench path still
   lack product telemetry and stay approximate.
2. **In-product test/grading subprocess confinement — RESOLVED by WP-9629
   (`14227d21`).** `evalrun._run_tests_status`, `benchmarks.run_model_tests`,
   `run_holdout` and the rubric-test path now run inside strict
   `confinement.run_confined` (bubblewrap on Linux with a minimal read-only
   runtime allowlist; it **fails closed** `confinement-unavailable` when no
   qualifying backend exists — never unsandboxed). Honest residuals, recorded
   and **not** candidate blockers: the pre-WP-9629 baseline wheels
   (v0.9.2/v0.9.5) predate this confinement and stay unconfined when measured
   as comparators; and the bench's **own** bwrap enforcement for the LH7
   external holdout checks it controls is separate and still fails closed in
   the final phase when unproven (never unsandboxed grading).

With both product-code gaps resolved, the final gate fails closed on the true
external inputs — the frozen final wheel/weights and server metadata, a
verified external comparator arm, verified baseline environments and the
bench's own bwrap enforcement proof — and full G6c stays explicitly
**BLOCKED** until the matrix actually runs with that evidence. The two post-run
items — first-useful precision for rows without product telemetry (comparator
arms, the LH7 bench path) and the LH7 human-intent review — are **non-blocking
residuals** of the final gate (`gate['residuals']`, preflight
`final_qualification`, freeze inventory `final_gate_residuals`): they are
tracked per row/scorecard and resolved after the measured attempts (independent
`report --human-review` evidence), never by weakening those marks, and they
keep verified LH7 metrics and full-matrix precision claims blocked until real
evidence exists (WP-9309 G6c-prep repair — blocking them made the final freeze
circularly impossible). An offline bench repair cannot certify those away, and
this document self-certifies nothing.

---

## 8. Honesty statement

No result in this document is a complete benchmark measurement. The bounded
development-calibration windows (§9) are partial and are labeled as such; the
full matrix has not run. The runner fails closed: missing rows are BLOCKED,
unknown counters are null, zero solves are explicit, pending human review is not
verified (without independently validated review evidence), blocked/unconfigured
baseline arms are never scored as candidate results, isolated comparator/baseline
payloads never contain protected material, unsandboxed grading is refused in the
final phase, and no aggregate hides a small-model regression or an integrity
failure. Full G6c qualification remains BLOCKED wherever required evidence is
missing, and this tooling receives an implementation verdict only — **not**
self-certification of benchmark qualification. The tooling preflight status is
always reported separately from the final qualification gate.

---

## 9. Run history (bounded development-calibration windows)

These were bounded local windows against the loopback Lemonade server only
(zero hosted/paid calls, no downloads). They are **partial** and **not**
qualification evidence. The full matrix (final minimum 2,928 cells with one
verified external comparator) has not run.

| Window (commit) | Outcome | Notes |
|---|---|---|
| `devcal-05b10cb2` | **blocked** | Live execute blocked at model load (pre-fix). |
| `devcal-8d9b195a` | **partial** — 5 measured, 4 pre-fix crashes | eval_fixture cells crashed on an int `steps` row (no receipt); fixed afterward. |
| `devcal-483c81a3` | **partial** — 30 measured (19 pass / 11 fail), 738 unexecuted | Development lane only; LH7 not executed; window stopped before completion. |

> A fourth directory, `devcal-604591eb`, holds freeze/preflight artifacts only
> (no `attempts.jsonl`, no scorecard; `inference_performed: false`): it never
> executed a cell and contributes no measurement.

After `483c81a3` an independent acceptance returned FAIL (5 blocking + 5
recommended defects). Those were fixed in REPAIR 1 (arm dispatch, LH7 git
baseline, pre-scoring receipt validation, scorecard aggregation, redundant-call
proxy removal, live env stripping, hardware PCI identity, wall-clock cap,
tier-band mapping and freeze cross-check), each with offline regression tests.
A subsequent read-only readiness diagnosis (WP-9309-readiness-diag) returned
`NEEDS_REPAIR` with findings D01–D16; **REPAIR 2** implemented all of them
(source-path shadowing removal + wheel provenance, per-arm artifact-bound
receipt validation, OpenCode adapter/profile wiring, isolated payload/env
sanitization, bwrap fail-closed grading, killable child-process watchdog, strict
arm env schema, harness labels/physical state/schedule counts, remaining-window
caps + phase events + periodic VRAM sampling + per-attempt profile dirs, exact
endpoint allowlist + redirect refusal + comparator env denylist, corrected
docs/config, tooling/final gate separation + human-review import) with offline
tests. An independent critical re-verification of Repair 2 returned FAIL with
findings R2-F01–R2-F07; **REPAIR 3** (owner-authorized targeted exception under
the exhausted repair cap) fixed them: the fork watchdog now carries the child's
`client.stats`/`tracker.call_times`/`build_log` back to the parent (live tokens/
calls/first-response/first-useful bounds are no longer discarded), VRAM sampling
is thread-free and parent-side (no multi-threaded fork), the OpenCode arm builds
its attempt env through the adapter contract (OPENCODE_CONFIG reaches the child;
unkillable comparator stops the lane; the sibling adapter loads under
`python -I`), the remaining-window cap refuses an attempt that crosses the
deadline instead of failing open to 180s, source-root/import checks use
path-relative ancestry (no sibling-venv false positives), comparator emergency
receipts carry `binary_sha256`, and final weight hashing is gated on the
scheduled primary tiers. An independent Neon recheck of Repair 3 returned
**ACCEPT** on `991ec4be` with one MEDIUM and two LOW residuals; a targeted
follow-up (R3-F01–R3-F03) fixed them: the shared VRAM sampler is reset per
attempt (no stale peak leaks across cells; isolated/non-forked arms get an
honest single read with a null interval), the incremental state flush is atomic
(`temp` + `os.replace`, kill-safe recovery), and `RUNNER_VERSION` bumped to
`wp9309-g6c-3`. **No live matrix has been run since those fixes**; the
next bounded window must be re-authorized by the coordinator. None of these
windows constitute a G6c qualification pass, and these repairs themselves
certify nothing — a fresh independent recheck of the follow-up diff precedes
integration.

The WP-9630 product action telemetry was integrated at `2b7541c3`. The
`wp-9309-actionlog` consumer update (runner `wp9309-g6c-4`) teaches the bench
to consume it honestly (§5): observed product `first_useful_action` values are
consumed verbatim with exact/bounded precision after sanity validation,
`run_build_task` surfaces the `BenchmarkResult` telemetry, the scorecard counts
the precision mix per cell, and rows without telemetry keep the
runner-approximate fallback with explicit `source`/`precision` flags. This is a
bench/docs consumer change only — no product code is edited, no live matrix has
been run, and full G6c remains **BLOCKED**. An independent critical review
follows; nothing here is self-certification.

An independent Neon Medium review of the consumer update (`42932555`) returned
FAIL with five findings (AL-F01–AL-F05); **REPAIR 1** (owner pre-approved)
fixed them all: valid opencode_adapter comparator rows and default-empty
`BenchmarkResult`s are no longer misclassified as (malformed) product telemetry
(`timestamps` is not a marker key; a carrier with no `first_useful_action`, no
non-empty `action_log_meta` and no non-empty `action_log` degrades to
`present: false`); `run_build_task` surfaces the raw `action_log` (and
`extract_product_telemetry` falls back to the nested result object when the row
omits the log) so build receipts keep their entry counts; the readiness gate and
docs no longer claim the in-product subprocess confinement gap that WP-9629
(`14227d21`) already resolved (honest residuals kept: pre-WP-9629 baseline
wheels, the bench's own bwrap enforcement); `validate_product_first_useful` is
crash-safe on malformed `missing_flags` (list/tuple only — never a crash, never
a character split) and sanity-checks `epoch_lower`/`epoch_upper` for positivity
and the attempt window; and `build_scorecard` only trusts `precision: "exact"`
from `source: "product-action-log"`. Eleven regression tests were added (168
runner / 302 targeted). An independent recheck follows; nothing here is
self-certification.

Two blockers demonstrated during the offline G6c preparation
(`reference/v096-runs/run-001/bench/g6c-prep/`) were fixed by this repair
(runner `wp9309-g6c-5`): **(A)** `opencode_adapter.probe_binary_version()`
forced the unwritable `HOME=/nonexistent-wp9309`, so the real OpenCode v2.5.1
CLI — which creates `$HOME/.local/share/opencode/log` at startup — failed with
PermissionDenied, `validate_profile` rejected the real profile and the
external comparator arm could never be scheduled; the probe now runs against a
fresh disposable writable HOME/XDG tree with a minimal sanitized env (timeout,
no network, cleanup) and still fails closed on a missing/non-executable/
timed-out binary. **(B)** `final_readiness_gate()` unconditionally listed the
first-useful precision gap and the pending LH7 human-intent review as blocking
missing inputs — both are post-run items (per-row/scorecard precision mix;
independent `report --human-review` evidence after the measured attempts), so
blocking on them made the final-frozen-candidate freeze circularly impossible;
they are now returned as explicit non-blocking residuals (`gate['residuals']`,
preflight `final_qualification`, freeze inventory `final_gate_residuals`)
while the gate still fails closed on the real inputs (candidate wheel identity,
hashed weights, server metadata, verified baseline environments, verified
comparator, bwrap proof). A follow-up offline probe with the real CLI against
a deterministic fake loopback server also fixed the generated isolated config:
it emitted BOTH `enabled_providers=[provider]` AND `disabled_providers=["*"]`,
which real OpenCode v2.5.1 rejected with `Model unavailable` /
`provider.no-route`; `disabled_providers` is now omitted — external providers
stay disabled via `enabled_providers` only, which v2.5.1 resolves to deny `*`
then allow the provider — and a real `--standalone` run against the fake
server works (2 turns -> 2 requests, row captured). Five regression tests were
added in total (173 runner / 307 targeted). No live benchmark was run and no
model was loaded; full G6c remains **BLOCKED** until the real evidence exists.
An independent critical review follows; nothing here is self-certification.