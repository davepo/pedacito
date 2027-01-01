# Changelog

All notable changes to Pedacito (`pdc`) are documented here.

## v0.9.10 — 2026-12-31 (Prerelease)

**v0.9.10** is a **prerelease candidate** landing the mobile companion (one-click pairing, strictly view-only PWA and scoped presets), on-demand visual debugging, defensive Security Mode with automatic ingress token filtering, deterministic extension contracts with local LoRA adapters and trajectory export, IDE/MCP parity, offline-verified enterprise transport contracts, and v0.9.9 AAR onboarding/UX/CI hardening — still 100% pure Python 3.11+ with zero Node.js, under AGPL-3.0-only.

### Highlights
- **WP-91000 (v0.9.9 AAR Hardening, Onboarding Fit Honesty & Default-Composer Polish):** `pdc setup --dry-run` recommends a fitting local model first and warns on oversized recommendations; CLI, PTY TUI and GUI fit labels distinguish RAM-basis fits (`Fits RAM` / `Tight in RAM`) from VRAM-basis fits and never label RAM-only fits as VRAM across all 7 locales; `pdc models scan --yes` skips calibrating or loading `too_large` models; failed 4B edits no longer print `[ok] ... reconciled` or exit `0`, and opaque internal jargon is replaced with plain EN/ES copy, with visible calibration progress, actionable KV-cache spill remediation, and documented `.pedacito/` / `.git/info/exclude` side effects. Coverage follow-up rollback/WAL and symbol-rename handling are hardened; split-process native Desktop under `--protect-config`, JS optional-parameter/Service-Worker contract fixes, Auto-mode subagent delegation, per-task sandbox deadlines, session-scoped grants, the static CLI-behavior gate, aborted-run `sessions.db` persistence, GUI Plan/root-input readiness, provider reasoning replay and cache pricing fixes, and `macos-15` CI / Windows portability guards are included.
- **WP-91001A (Mobile Companion Pairing & View-Only PWA):** one-click **Pair Phone** in the GUI auto-detects reachable local LAN/Tailscale addresses, renders an address-only QR (never tokens, secrets or pairing codes) plus a manual URL and short-lived 6-digit pairing code, and lists/revokes paired devices. Focused mobile **Inbox**, **Session** and **Review** views (one diff hunk at a time) add a compact narrow-screen layout, safe areas, screen-reader labels, Silence-by-Default alerts, zero model calls on open/refresh/reconnect, and honest host-asleep/unreachable/re-pair plus TLS guidance. New companion pairings are strictly view-only by default and return HTTP 403 for permission responses, writes and shell actions even via direct API calls or the desktop view.
- **WP-91001B (Scoped Mobile Controls, Presets & Revocation):** host-side grant presets **View Only**, **Pause & Approve Diffs** and **Follow-up + Approve** map to per-device, per-project/session, time-bounded server checks (granular capabilities under Advanced), and unconditionally refuse blanket approvals, credential changes, policy edits, budget raises and unrestricted shell. Confirmations show the exact request, target, diff, consequences and max new spend; stale revisions, replayed request IDs, expired grants and revoked devices fail closed (`409`/`403`), and lock/suspension/network loss disables controls with zero offline approval queueing.
- **WP-9903 (On-Demand Visual Debugging):** strictly on-demand via `pdc visual capture|replay`, TUI `/visual`, and the GUI Command Palette / Project menu (zero default-screen clutter). Captures a selected element, post-paint PNG screenshot, computed styles, bounding box, real viewport geometry, console/network failures and deterministic reproduction steps under the existing `PolicyEngine` and `browser_eval_hosts` gates; everything is union-redacted, hosted dispatch requires an explicit backend preview plus one-use consent, and `pdc visual replay` compares before/after overflow, clipping, errors and screenshots.
- **WP-9905A + WP-9905B (Security Mode & Ingress Token Filtering):** defensive-only `pdc security scan|diff|export|remediate`, GUI Security Mode and TUI `/security` with explicit scope confirmation for RFC1918/Tailscale targets and public-target refusal; unprivileged local checks for exposed listeners/services, credential/SSH permission hygiene, firewall posture, startup persistence and offline package advisories report elevation needs honestly as `skipped — requires elevation`. Authorized LAN discovery, TLS certificate hygiene, `0o600` baselines with baseline diffing, severity-ranked EN/ES reports, consent-gated remediation and redacted export are included. Automatic ingress filtering strips OTPs, password-reset links and magic-login links from read-only tool/MCP/web/log inputs before model context.
- **WP-91002A + WP-91002B (Extension Contracts, Deterministic Unwind, Local LoRA Adapters & Trajectory Export):** versioned extension capability manifests (`runtime`, `version`, `api_version`, `source`, `permissions`, `service_dependencies`), offline `pdc extensions list|discover|install|upgrade|enable|disable|rollback|remove|test|export`, deterministic reverse-dependency effect unwind with zero residual tools/hooks/listeners/timers, crash isolation, reproducible `extensions.lock.json`, three dependency-free starter examples, sanitized workflow exports, and default-surface invisibility until installed/enabled. Adds an optional profile `lora_adapter` with GET-only auto-discovery of server-advertised and local `.gguf` adapters in GUI/TUI dropdowns, pass-through only to compatible local endpoints (llama.cpp, Lemonade, vLLM), model-card fingerprint invalidation on attach/swap, and `pdc trajectories export` deterministic union-redacted `pedacito.trajectory/1` JSONL with zero training dependencies in core.
- **WP-91003 (IDE & MCP Parity):** `pdc ide status|list|json` auto-detects installed VS Code/Zed editors, local MCP servers and optional Node/TypeScript runtime status (present/missing/incompatible) with EN/ES guidance; `pdc ide enable editor|mcp|runtime ID` records sticky `0o600` opt-in under Settings → Integrations/MCP and TUI `/integrations` with zero background downloads, permission broadening or core dependency. Delivers VS Code streaming, tool cards, cancellation and crash recovery; Zed interpreter selection; and legacy MCP SSE reconnect plus OAuth discovery/refresh with one result per request, zero stale approvals and redacted credentials.
- **WP-91004 (Enterprise Transports — Offline Contracts):** lazy-imported native Azure OpenAI, Amazon Bedrock and Google Vertex AI adapters tucked under **Advanced / Enterprise Providers**, with enterprise proxies, fail-closed custom CA roots, regional/deployment mapping, explicit enterprise pricing/cache/quota/retention metadata, strict managed ceilings, AES-256-GCM encrypted headless credential storage (`0o600`, zero plaintext fallback), WP-9906 surrogate-credential proxy isolation and WP-9208 receipt reconciliation. Verified by offline/mocked contract tests only; live cloud routes remain **unverified / deferred to 1.x**.
- **WP-91000 (Fast Dogfooding Harness v0.9.10 Prep):** Plan 11 harness prep adds §2H v0.9.10 Gate 0 / non-GPU / GPU-visual / SH-Interactive cases, `manifest.json` wheel-hash consistency enforcement (stale pointers fail closed), negative-control tests, and mandatory live driver smokes against a disposable `0.9.10` wheel.

### Qualification Status
- **Prerelease candidate:** Plan 11 release metadata prep and fast dogfooding harness preparation are complete; Plan 12 full qualification (Gate 0, Lanes B1–B3, Stage C GPU/Visual, Stage D SH-Interactive and Stage 1.5 SH-Orchestrated `O01`–`O05`), independent audit, final cross-OS CI and owner approval are pending, and no final-release or publication claims are made.
- The candidate remains 100% pure Python 3.11+ with zero Node.js; no breaking configuration changes are introduced on top of v0.9.9.

### Known Limits & Compatibility
- v0.9.10 adds no breaking configuration changes on top of v0.9.9; existing v0.9.9 SQLite stores, event logs and traces load cleanly. New settings (`lora_adapter`, `lora_adapter_dirs`, and the enterprise transport/pricing/proxy/credential-store fields) are additive and opt-in.
- Mobile companion pairings stay strictly view-only by default; scoped controls require an explicit host-side preset grant and never permit blanket approvals, credential management, policy edits, budget raises or unrestricted shell.
- Enterprise Azure OpenAI, Amazon Bedrock and Google Vertex AI native transports are verified only against offline/mocked contracts; live-credentialed cloud qualification is deferred to 1.x and explicitly labelled unverified.
- Native macOS/Apple Silicon, Windows isolation and optional Linux Landlock/`bwrap` capabilities are reported honestly and marked unverified where the host lacks them.

## v0.9.9 — 2026-12-28 (Prerelease)

**v0.9.9** is a **prerelease candidate** landing effortless daily workflows, Invariant-7 default-surface simplification, hosted multi-model orchestration, live telemetry and event-log path preservation, rationale-preserving project learning, surrogate credentials, 5-second async command backgrounding, brokered external move/delete, and platform/Git/CI depth — still 100% pure Python 3.11+ with zero Node.js, under AGPL-3.0-only.

### Highlights
- **WP-9900A/B (Default Composer, Safe Defaults, Onboarding & Essential vs. Advanced Settings):** Two clear primary intents (`Build / Edit` smart default, `Plan / Ask` strictly read-only) with a collapsible Power Options drawer; safe interactive-prompted coding defaults under `workspace-write` with explicit-false/non-interactive fail-closed controls; zero-config project auto-detection of test runner, local checks, Git status and loopback inference servers; onboarding copy fixes (`Already installed locally`, VRAM/RAM fit badges, live calibration progress, clean `pdc doctor` 401 handling); and four calm Essential Settings sections (`Models & Rates`, `Capability Preset`, `Spend Limit`, `Language & Theme`) plus a `Show Advanced Settings` toggle and Raw TOML preserving every granular key across GUI/Desktop/TUI/CLI and all 7 locales.
- **WP-9901A/B (Hosted Output, Subagent Delegation, Plan Repair, Issue-to-PR & Independent Critic):** Hosted coding output budgets honor catalog output tokens (hosted default ≥ 8192, never the legacy 3,000 clamp) with bounded `finish_reason="length"` recovery; hosted parents can delegate write-capable `general` subagents across distinct configured profiles (`profile`, `provider/model#variant` and thinking aliases) within strict spend caps; strict budget parity in GUI/TUI; `Auto` `plan check` downgrades non-repo runtime/config path mentions to warnings and runs one bounded self-repair pass for fixable plan-structure errors; revision-bound Issue-to-PR workflow (offline brief/patch/checks plus mocked online draft PR, queue-vs-code CI classification, stale-approval rejection, explicit remote authority); and an opt-in bounded read-only Independent Critic pass.
- **WP-9902A/B (Live Telemetry, Event Redaction, Session Bar, Project Inbox, Supervision & Attempt Compare):** Live mid-run token and USD telemetry in GUI/Desktop/TUI with own and inclusive subagent spend plus strict-cap headroom; local `.pedacito/events/*.jsonl` preserves literal workspace/reference paths while scrubbing secrets (shareable `debug-report` redacts both); per-child `BillingLedger` attribution and real `sessions.db` turn tokens/cost; deduplicated `subagent_*` events and populated run identity; scrollable session bar and inline rename; unified Project Inbox inside the workspace hierarchy; Silence-by-Default attention categories, default Observe Mode with zero side effects until owner promotion, and Chain of Recall lazy pointers; and on-demand side-by-side isolated model attempt comparison with combined max-spend preview.
- **WP-9904 (Rationale Memory, Sensor Promotion & Dry-Run Imports):** Versioned project recipes carrying `problem → fix → verification` rationale, model tier/version tags, scope, source SHA and rollback metadata with drift-aware stale/retire handling and WP-9802 tier gating; recurring rules promoted into deterministic fail-closed pytest/ruff/typecheck sensors; and safe dry-run imports of `AGENTS.md`, `CLAUDE.md`, `SKILL.md`, custom prompts and MCP definitions with conflict preview, credential/execution-grant refusal and offline rollback.
- **WP-9906A/B (Protect-Config, Surrogate Credentials, 5s Async, Fast Sensors, Brokered External Move/Delete & Git/CI Depth):** `--protect-config` exports Landlock-allowlisted `TMPDIR`/`TEMP`/`TMP` under bare env and falls back to `--browser` with an explicit diagnostic instead of a native QtWebEngine crash; host-side surrogate credential proxy injects real secrets only on approved destinations so subprocesses never hold raw keys; configurable 5-second auto-backgrounding promotes long foreground commands with live tail and cancel/steer; fast local sensor auto-detection (`ty`, `ruff`, `tsgo`/`tsc`, `mypy`/`pyright`) with zero downloads; two-step Python-brokered `external_move`/`external_delete` with blocked-by-default interstitial, one-shot delete approval, hard denylist with zero override, `external_backups/` `/undo` reversal and locked shell sandboxes; plus Git LFS/W024, submodules, commit signing, DCO sign-off, pinned packages, Apple unified-memory telemetry and fast-tier `dev/*` CI matrix splitting.
- **WP-9900 (Fast-Track Dogfooding Harness v0.9.9 Hardening):** §2G v0.9.9 Gate 0 / non-GPU / GPU-visual / SH-Interactive cases, new Stage 1.5 `SH-Orchestrated` driver (`O01`–`O05`) on three loopback hosted mocks with `$0` spend and bare-env `--protect-config` launch, plus fail-fast negative-control helpers and existing budget/GPU-serialization discipline preserved.

### Qualification Status
- **Prerelease candidate:** this entry records the v0.9.9 candidate before final qualification; Plan 11 full Fast-Track dogfooding qualification (Gate 0, Lanes B1–B3, Stage C GPU/Visual, Stage D SH-Interactive and Stage 1.5 SH-Orchestrated `O01`–`O05`) and owner approval are pending, and no final-release or publication claims are made.

### Known Limits & Compatibility
- v0.9.9 adds no breaking configuration changes on top of v0.9.8; existing v0.9.8 SQLite stores, event logs and traces load cleanly.
- Native macOS/Apple Silicon, Windows isolation and optional Linux Landlock/`bwrap` capabilities are reported honestly and marked unverified where the host lacks them.

## v0.9.8 — 2026-12-27 (Prerelease)

**v0.9.8** is a **prerelease candidate** landing adaptive execution loops and auto-selection, tiered skill gating, honest model rates and signed out-of-band model catalogs, real-world intelligence/speed/cost benchmarks, structured failure diagnosis with redacted bug reports and fresh-install polish, and Fast-Track dogfooding harness hardening — still 100% pure Python 3.11+ with zero Node.js, under AGPL-3.0-only.

### Highlights
- **WP-9801 (Execution Loops & Auto-Selector):** direct, `micro_step` and `deep_refactor` loops; deterministic `execution_mode="auto"` selection with visible rationale; explicit `--loop` / `/loop` / GUI overrides; 4B edit-safety ratchet and dry-run/auto-fit messaging.
- **WP-9802 (Skill Gates & Tiered Availability):** declarative Tier 1/2/3 skill/resource gates, compact variants, zero-token excluded gating, transparent status and session/profile override across CLI/TUI/GUI and all 7 locales.
- **WP-9806A (Honest Model Rates & DeepSeek Pricing):** distinct DeepSeek Flash vs Pro pricing, persisted/resolved rates with provenance on both model cards and model profiles, strict-cap refusal of unverified host estimates, and visible rates across GUI/TUI/CLI EN/ES plus all 7 locales.
- **WP-9806B (Signed Out-of-Band Model Catalog):** signed, schema-versioned catalog updates with status/check/preview/apply/pin/offline-import/rollback commands, atomic activation, last-known-good rollback, and zero local-only egress.
- **WP-9803 (Real-World Intelligence, Speed & Cost Benchmark):** `pdc bench intelligence` and the GUI Benchmarks panel with Ability/Speed/Cost scorecards, an offline suite, strict hosted consent/cap enforcement, and sanitized exports.
- **WP-9804 (Real-World vs Advertised Cost Benchmark):** `pdc bench cost` and the GUI Cost Benchmark view with Decimal `BillingLedger` reconciliation, token breakdown, cache-hit ratio and effective cost multiplier, plus strict over-cap refusal.
- **WP-9805A/B (Structured Failure Diagnosis, Redacted Bug Reports, Fresh-Install Polish):** structured-only failure classification with zero default model calls and long-prose control, secret/private-path redaction with post-edit recheck, fixed `pdc doctor`/`config --init`/`ask` dry-run hints, 780x380 GUI and Desktop polish, and a hermetic local pytest wrapper.
- **WP-9800 (Fast-Track Dogfooding Harness v0.9.8 Hardening):** §2F v0.9.8 deterministic/GPU/SH-Interactive cases, 3-point single-GPU OOM guard (zero auto-resume timers, scratch GPU lock + `/api/v1/health` empty-VRAM checks, Lemonade offline lock, 4B-only blind R13 boundary), first-paint DOM/non-blank PNG guarantees, and `cost_ledger.py`.

### Qualification Status
- **Prerelease candidate:** this entry records the v0.9.8 candidate before final qualification; Plan 11 full Fast-Track dogfooding qualification (Gate 0, Lanes B1–B3, Stage C GPU/Visual + blind R13-098-newuser, Stage D SH-Interactive) and owner approval are pending, and no final-release or publication claims are made.

### Known Limits & Compatibility
- v0.9.8 adds no breaking configuration changes on top of v0.9.7; existing v0.9.7 SQLite stores, event logs and traces load cleanly.

## v0.9.7 — 2026-12-25 (Prerelease)

**v0.9.7** is a **prerelease candidate** landing explicit profile authority and policy binding, image probe and generation recovery, model-named onboarding and provider updates, watchdog/event/transcript hygiene, session organization across CLI/TUI/GUI, license and docs hygiene, and the Fast-Track dogfooding harness — still 100% pure Python 3.11+ with zero Node.js, under AGPL-3.0-only.

### Highlights
- **WP-9701 (Policy Binding & Hosted Dispatch):** explicit profile authority, client binding integrity, provider non-leakage and hosted-tier consistency, with pre-dispatch failure UX and a visible policy indicator so routing and policy decisions are clear before dispatch.
- **WP-9702 (Image Probe & Generation Recovery):** corrected image probe routing and model classification, full error surfacing for image generation failures, and event logging for probe and generation outcomes.
- **WP-9703 (Onboarding, Naming & Providers):** model-named onboarding profiles, keep-default imports, hosted provider rescan with hardened credential reuse, and an updated provider preset set (Mistral in, Anthropic preset out).
- **WP-9704 (Watchdog, Events & Transcript Hygiene):** accurate waiting-on-human watchdog state and honest idle timing, matched run_start/run_finish event pairs with model/profile attribution, and local thread/session/log redaction that keeps user paths while scrubbing secrets.
- **WP-9705A/B (Session Organization):** session folders, tags, pin/archive, search and safe GC across the `pdc sessions` CLI and TUI `/sessions` browser, plus grouped workspace/session sidebar, organization actions, worktree cleanup, additive schema v4→v5 migration and 7-locale UI strings in the GUI.
- **WP-9706 (License & Docs Hygiene):** cleaned prior-license notices from user-facing docs, locale catalogs and UI strings, and added a license hygiene guard pinning consistent AGPL-3.0-only declarations.
- **WP-9707 (Fast Dogfooding Harness):** Fast-Track shared preflight and stage dispatcher with disk/wheel/venv guards, the fail-fast Gate 0 fresh-install usability gate, Stage B parallel non-GPU lanes, Stage C GPU/visual lanes, and the Stage D SH-Interactive self-hosting runner covering isolation and interactive real-surface gauntlets with honest BLOCKED results.

### Qualification Status
- **Prerelease candidate:** Plan 09 fast-track dogfooding qualification (Gate 0, Lanes B1–B3, Stage C GPU/Visual + blind R13, Stage D SH-Interactive) and cross-OS CI are complete; final owner approval remains pending, and no final-release or publication claims are made.
- The candidate remains 100% pure Python 3.11+ with zero Node.js; no breaking configuration changes are introduced on top of v0.9.6.

## v0.9.6 — 2026-12-20 (Prerelease)

**v0.9.6** is a **prerelease candidate** landing hosted-economics calibration and strict billing, read-only usage evidence and ledgers, owner-only session cutover, scoped hybrid rescue, adaptive local context, edit-integrity anchors, outbound send gating, protected completion budgets, independent completion verdicts, unattended supervision, artifact-integrity manifests and Option 1A exact-byte release promotion — still 100% pure Python 3.11+ with zero Node.js, under AGPL-3.0-only.

### Highlights
- **WP-9610 & WP-9618 (Native vs Compatibility Execution, Hosted Model Policy):** native vs compatibility execution modes with recovery and duplicate-write guards, capability honesty and ledger fail-closed behavior, plus hosted model capability and economic calibration wired into dispatch, delegation and gates, with per-send reauthorization and route isolation.
- **WP-9611, WP-9616 & WP-9617 (Strict Billing, Hosted Optimization & Cache Economics):** strict billing counting with decimal ledger context and v0.9.4 replay, universal hosted token and context optimization, dated cache policy with Tier 1 qualification, cache economics and aggregator route tracking with billing identity and dedup context tiers.
- **WP-9619 & WP-9627 (Usage Evidence & Completion Verdicts):** read-only usage ledger backend with CLI/RPC/daemon/SDK consumers and campaign lineage/evidence, tuple (version, sequence) correction bookkeeping, and an independent completion verdict contract with a fail-closed verdict store rendered in campaign surfaces.
- **WP-9621 (Owner-Only Session Cutover):** opt-in session cutover service with portable handoff and dispatch boundary, machine/CLI/SDK/RPC surfaces, owner-only TUI/GUI locales, fail-closed authority and session-isolated cutover ledgers.
- **WP-9612 & WP-9613 (Supervision & Scoped Rescue):** deterministic unattended supervision with obligation reopening, write-ahead wake checkpoints and workday recovery, plus an explicit one-use scoped rescue contract with canonical payload handling and fail-closed inspection.
- **WP-9623–WP-9626 (Edit Integrity, Context, Outbound & Budgets):** revision-bound anchors with staged commits and selective Undo, adaptive local context with tool reasoning and profile keying, centralized outbound classification with a serialized send gate, and protected completion allowances with trust-classified local handoff.
- **WP-9306 (Economy Routing):** frozen economy routing contract, execution reductions and an offline economy benchmark comparator.
- **WP-9309 (G6c Partial Benchmark Runner):** local benchmark runner, offline controls, protocol docs, telemetry/graders evidence artifacts and crash-safe receipts with harness-result normalization hardening. Full G6c qualification remains deferred (see below).
- **WP-9614, WP-9620 & WP-9622 (Red-Team, Portability & Pre-Push CI):** end-to-end indirect prompt-injection regressions, portability AST checks and stress regressions, and the shared local pre-push check and release-rehearsal engine with isolation-boundary selftest and workflow-drift inventory.
- **WP-9615 (Baseline Profiling):** reproducible baseline profiler and v0.9.5 offline profile as the unmodified baseline for v0.9.6 behavior changes.
- **WP-9628 & WP-9319 (Release Integrity & Prep):** artifact integrity manifest with evidence reconciliation validator, Option 1A exact-byte promotion with owner-supplied expected commit/digests and approval-gated publication, release-prep docs/help parity, prep test reconciliation, usage registry registration (F02) and the campaign `_exec_attempt` leak fix (F06a).
- **WP-9629 (Strict Subprocess Confinement & Fail-Closed Grading):** strict subprocess confinement (`confinement.run_confined`) with symlinked interpreter/venv support, workspace symlink exfiltration blocking, macOS Seatbelt hardening and fail-closed grading.
- **WP-9630 (Bounded Action Telemetry):** bounded `pedacito.actions.v1` action telemetry (`action_log`, `first_useful_action`) with test-like run classification and marker/byte caps, wired into the WP-9309 benchmark runner.
- **Post-Freeze Security & Trust Hardening:** owner-only user-config opt-in for `auto_route_allow_hosted = true`, `pedacito import --allow-suspicious-instructions` opt-in gate, hardlink-alias refusal for OS-enforced `--protect-config` and shell child spawns, Landlock `RESOLVE_UNIX` pathname Unix-socket confinement, private-path redaction across CLI/logs/exports/notify/debug reports, strict taint quarantine under interactive `ask`, unread-file mutation refusal, non-ASCII daemon bearer rejection and serialized strict-budget reservations with `$2` per-call liability ceiling surfacing.
- **Closeout Stability Fixes (R05, I01, R03–R15):** R05 two-phase endurance and fail-closed verification/retry fixes (task-denied path enforcement during gather, fail-closed handling when baseline tests stay red, shared-suite retry settlement and superseding refused terminal attempts), I01 per-instance QtWebEngine profile namespacing and browser-profile cleanup ordering, Settings model-policy preview/save/cancel GUI surface, stalled-backend progress watchdog, daemon session/history and staged-review persistence across restart, MCP child reaping on restart/remove, interleaved write/review permission fixes and JS SDK idle-worker respawn/retry.

### Deferred & Blocked Qualification
- **WP-9309 full G6c:** deferred. Only the partial local benchmark runner, offline controls and evidence artifacts ship here; the full benchmark matrix has not run and no G6c qualification pass is claimed for this candidate.
- **WP-9619 P1 hosted benchmarks:** deferred. Only the P0 read-only usage ledger and evidence surfaces ship here.
- **R13 human cohort & hardware qualification:** pending. The R13 human-cohort benchmark requires independent participants that automated benchmarks cannot supply, and Apple Silicon / genuine multi-GPU hardware qualification is unresolved.
- **Final qualification:** pending. This entry records a prerelease candidate before the G6b freeze; no final-release, publication or qualification claims are made until the release gates, the frozen-bundle qualification and independent review complete.

### Known Limits & Compatibility
- v0.9.6 adds no breaking configuration changes on top of v0.9.5; the new WP-9618 model-policy and WP-9613 hybrid-rescue fields are additive with conservative defaults (`model_policy_mode = ""` preserves legacy routing; hosted rescue is never silent and consent defaults to `false`), and the five v0.9.3 optimization kill-switches remain `false` (opt-in) by default.
- Existing v0.9.5 SQLite stores, event logs and traces load cleanly; WP-9611 billing replay preserves v0.9.4 ledger history.

## v0.9.5 — 2026-12-19 (Prerelease)

**v0.9.5** is a **prerelease** landing onboarding and calibration hardening, bounded skills, recipes and execution controls, Spanish command aliases, and OS-enforced instance isolation across CLI, TUI, GUI and Desktop — still 100% pure Python 3.11+ with zero Node.js, under AGPL-3.0-only.

### Highlights
- **WP-9501 (CI Preflight & Baseline):** Shared fast preflight and shard selection for CI, deterministic historical failure fixtures and triage, plus frozen v0.9.4 development tasks and comparison manifest.
- **WP-9502 (Discovery, Setup & Doctor):** Prioritized setup failure recovery with custom config preservation on retries, recoverable setup failure attribution and truthful partial calibration reporting, and integrated onboarding guidance.
- **WP-9503 (Calibration & Profiles):** Capability calibration evidence, versioned metadata and conservative fallback.
- **WP-9504 (Bounded Skills & Recipes):** Bounded change impact, failure extraction and completion evidence over the frozen schema, with skill recipes.
- **WP-9505 (Bounded Execution & Recovery):** Isolated measured small-model completion controls.
- **WP-9507 (Command Aliases & UX):** Canonical Spanish command alias parser exposed across CLI and TUI help and slash completion.
- **WP-9508 (OS Isolation & Instance Identity):** OS-enforced isolated and protect-config modes, frozen instance identity resolver and lifecycle, identity propagation across runtime surfaces, visible isolation flags and guarded lifecycle UX, plus isolation, keyring namespace and wrapper fixes.
- **G4 Integration (Release Candidate):** Two-file version sync, quality gates, full release-gate pytest and clean wheel/sdist packaging.

### Known Limits & Compatibility
- v0.9.5 adds no breaking configuration changes; existing v0.9.4 SQLite stores, event logs and traces load cleanly.
- Existing v0.9.3 optimization kill-switches remain opt-in (`false` by default).

## v0.9.4 — 2026-12-17 (Prerelease)

**v0.9.4** is a **prerelease** landing root-task continuity, scoped memory records, hardware-aware scheduling and delegation, shared control & steering, versioned criteria with checkpoint-linked hunk revisions, and discovery/doctor/calibration diagnostics services across GUI, Desktop, TUI and CLI — still 100% pure Python 3.11+ with zero Node.js, under AGPL-3.0-only.

### Highlights
- **WP-9314 (Root-Task Continuity & Scoped Memory, 14A–14D):** Root-task continuity across compaction and restart, memory records with scoped-rule metadata plus `inspect_entry` / `verify_record` / `contradict_record` services, revision-bound objective evidence and multi-run root-task undo, and desktop memory wiring.
- **WP-9315 (Hardware-Aware Scheduling & Delegation, 15A–15D):** Hardware-aware scheduling telemetry and dispatch, subagent patch-back fan-in with conflict detection and parent verification, delegation-vs-baseline comparison with a default policy, and scheduling wiring.
- **WP-9316 (Control, Steering & Compact Layouts, 16A–16D):** Control & steering APIs, versioned criteria with checkpoint-linked branches, attempts, append-only hunk revisions and explicit retry, shared live controls with safe-step steering and retry UX across GUI, TUI and CLI, and compact desktop and terminal layouts that prioritize live actions and context.
- **WP-9317 (Diagnostics Services, 17A–17C):** Versioned compatibility fingerprint with data-only diagnostics, discovery / doctor / calibration services with deterministic byte-identical JSON reports, profile `chat_template` / `template` metadata preservation, and model-diagnostics wiring.
- **Desktop & Recovery Wiring (14D/15D/17C):** Desktop memory, selective recovery, scheduling and model diagnostics wired into the GUI/Desktop surfaces with a new diagnostics view, settings API and updated locale catalogs across all seven locales, plus QUICKSTART updates in EN/ES.
- **G1 Gate Fixes (F1–F8):** Control-plane correctness repairs plus root-task inter-run undo drift and spend-receipt dedupe fixes.
- **WP-9319 (Phase 5 Release Integration):** Dead-code allowlist sync retiring two never-wired private helpers, two-file version bump, quality gates, full release-gate pytest and clean wheel/sdist packaging.

### Known Limits & Compatibility
- v0.9.4 adds no new opt-in flags or user-facing config fields; the five v0.9.3 optimization kill-switches stay `false` (opt-in) by default. Profile metadata now preserves `chat_template` / `template` for the compatibility fingerprint and doctor; they are inspected as text and never rendered.
- Existing v0.9.3 SQLite stores, event logs and traces load cleanly; billing `RATE_VERSION` stays `v0.9.3` because the billing rate schema is unchanged.

## v0.9.3 — 2026-12-16 (Prerelease)

**v0.9.3** improves navigation in large workspaces, adds optional local inference and recovery controls, and makes desktop and terminal layouts easier to use in smaller windows.

### License

Pedacito is licensed under **AGPL-3.0-only**. Review [LICENSE](LICENSE), especially section 13 for modified versions offered over a network, and [third-party notices](THIRD_PARTY_NOTICES).

### Highlights
- **Desktop and TUI layouts:** Long default profile names have more space, toolbar labels stay inside their buttons, and the collapsed toolbar can be reopened at the minimum window size. Long security notices scroll without overlapping their actions. Narrow terminal headers preserve more of the profile name.
- **WP-9309 & WP-9319 (Benchmarks, Telemetry & Autopsy):** Anti-tampering protected-test SHA-256 verification and external `grader_dir` isolation in `evalrun.py`, 6 automated negative controls, `lh7_scorecard` with root-task deduplication, `comparator_availability` probing, canonical `WorkspaceRevision` & `TaskRunContext` identity, `first_useful_action` & measured vs unknown cache metrics, `EventLog` key/listener redaction, and `pdc autopsy` zero-edit / clean-trace fixes (`R5-NEW-07`, `R7V2-NEW-05`).
- **WP-9310–9313 (Opt-In Local Execution, Retrieval, Recovery & Inference):** Five reversible opt-in kill-switches (all `False` by default to preserve v0.9.2 parity on small 4B models): `adaptive_execution` (deterministic task classifier, oscillation/loop fingerprints, unified cancel & monotonic `attempt_id` fencing), `retrieval_dep_links` (incremental `symbol_edges` SQLite v2 migration & lexical fallback), `context_budget_v2` (8K/16K allocation, byte-identical prefix verification, `DiagnosticRefStore`, scrubbed `context_inspector`), `failure_recovery_v2` (7-class failure taxonomy, self-certification guard, `RequirementTracker` invalidation/rollback, `RecoveryStore.selective_rollback`), and `inference_headroom_v2` (8-field telemetry, 8-runtime capability probes, headroom context clamping & OOM/lost-response lease/billing reconciliation).
- **WP-9303 & WP-9308 (10k+ Virtualization, W008 A11y & GUI/TUI Visual Polish):** Independent 10k+ file tree & file viewer virtualization, static zero-exec `pnpm`/`nx`/`turbo` monorepo discovery, W008 skip-link/landmarks/roving-tabs/`role="log"` non-duplicate streaming, OS `LANG` detection, Local/Hosted/Image profile grouping with independent sort & manual order, all 11 theme presets audited to WCAG AA/AAA (`nord` Polar Night alignment, 4 distinct '90s motifs, live preview & draft rollback), protected responsive diff/chat/right-pane widths, and TUI semantic color roles / unified layout / CJK-aware resize reflow.
- **WP-9307 (Dogfooding Carry-Over Polish):** TUI `/clear` full reset, `/models` alias, troubleshooting & screen-reader dedupe; GUI prompt-queue reordering, explicit Draft/Create PR control, background server name reset, Agent & Trace popout buttons, Force Stop copy cleanup, pre-pairing 401 suppression, Campaign `Take Over Manually` target files, `pdc mcp remove|test|probe`, daemon `draining` reporting, `pdc auto --verify-final` & `pdc goal --json` rolled-back reporting, `pdc campaign self-check --json` fields, and `pdc codemod` dedupe.

### Known Limits & Compatibility
- All five `WP-9310`–`WP-9313` optimization flags (`adaptive_execution`, `retrieval_dep_links`, `context_budget_v2`, `failure_recovery_v2`, `inference_headroom_v2`) default to `false` (opt-in) in v0.9.3; enabling all five on 9B improved call/token efficiency in Phase 5 ablation while 4B showed sensitivity on one task, so defaults remain conservative.
- Existing v0.9.2 SQLite `index.db` files migrate additively (`symbol_edges`) and remain readable in read-only mode; legacy pre-v0.9.3 event logs and traces load cleanly.
- External CLI comparators (`opencode`, `pi`, `claude-code`, `deepseek`) are marked `BLOCKED_UNAVAILABLE` when not installed locally.

## v0.9.2 — 2026-12-15

**v0.9.2** is a focused stabilization and reliability release hardening everyday coding across the Web GUI, PySide6 Desktop app, interactive TUI, CLI, hosted budgets, and local GPU workflows — still 100% pure Python 3.11+ with zero Node.js.

### Highlights
- **GUI, Desktop & Modal Reliability:** Centralized modal stack (`inert` background chrome, topmost-only `Escape`, focus trap/restore), unambiguous literal `Cancel` / `Stop server` buttons on destructive dialogs across all 7 locales, structured Settings write locking with revision conflict (`409`) detection and Retry UI, paginated large checkpoint diffs, leak-free SSE tab switching and popouts, and fixed mobile portrait/landscape and native Desktop layouts.
- **ImageGen & Local Vision:** Server metadata (`labels` / `recipe`) is now authoritative over model-name heuristics (persisted cleanly so chat/vision models aren't misclassified as image generators), deterministic backend errors surface without bogus VRAM retries, cold loads show elapsed progress with cancellation, and GUI/TUI vision attachments work reliably on local vision models.
- **Edit, Checkpoint, Recovery & Git Integrity:** Honest Diff Review staging (preventing unrolled-back writes or double-apply duplicates), atomic external-target edit safety, fail-closed pre-run checkpoints with branch-checkpoint GC retention, filesystem-aware case-sensitive path identity, Git-LFS pointer protection, lazy SQLite index loading with retry-safe watching, cooperative Stop with cross-surface rate-limit pause/resume, detached Linux `bwrap` background servers, `stage_all` Git commit preview binding, and per-workspace Runner state.
- **Security, Remote PWA, MCP & SDKs:** MCP `Authorization` bearer-token redaction, fail-closed mid-session managed policy and grant revalidation across CLI/TUI/GUI/Daemon/ACP, `0o600` config backups, rate-limit-safe Remote PWA precaching with reload-persistent CSRF, ACP session-targeted cancel, cross-tab MCP invalidation, Python/JS SDK protocol parity, `pdc daemon restart`, and safe post-upgrade GUI restart.
- **Strict Hosted Cost Accounting & Receipts:** Immutable post-routing per-attempt quotes, atomic cross-process strict ceilings surviving crashes, explicit-zero vs. unknown-price refusal, per-task machine-readable receipts (`--receipt`), and clean handling of truncated SSE streams and malformed JSON responses.
- **Local-GPU Agent Loop, TUI & CLI Polish:** Multi-role 4B/9B delegation with real task briefs and clean patchback, universal context-budget preflight, suspend/resume-safe GPU leases with monotonic deadlines, clean 2D TUI transcript formatting and non-blocking `Ctrl-C` cancellation, unified `SessionStore` `history`/`export`, custom `.pedacito/commands/*.md` + `$ARGUMENTS`, unknown TOML key preservation, offline-fast TS/JS checks, and Node.js 24 GitHub Actions CI.

## v0.9.1 — 2026-12-13

Release delivering **v0.9.1** across three hardening, parity, and delegation waves.

### Wave 1 — Storage, State, Security & Control
- **SQLite, Indexing & Migrations**: all-tag migrations, FTS5/BM25 query safety, and WAL/cross-process lock hardening.
- **`/api/state` & Platform Fixes**: security/remote/checkpoint/platform fixes across Linux, macOS, and Windows.
- **Stop, Force Stop, Undo, Review & Atomic Queue**: deterministic cancellation, atomic review batches, and queued turn handling.

### Wave 2 — Onboarding, Hosted Reliability, Desktop & TUI
- **Onboarding, Settings, WASM & MCP (LH1, LH5)**: streamlined setup, settings persistence, WASM sandbox, and MCP client/server polish.
- **Unified Hosted Retries & Cooldowns (LH4, LH6)**: consistent exponential backoff, provider cooldowns, and rate-limit handling.
- **PySide6 Desktop & TUI Parity**: PySide6 desktop shell parity, zero-deadlock TUI event loop, safe Ctrl+C/signals, and clipboard support.

### Wave 3 — CLI, Scheduler, Delegation & Packaging
- **CLI, Router, Deps, Scheduler (W036–W040) & Runner Heartbeat**: improved routing, dependency checks, scheduler stability, and live runner heartbeats.
- **First-Class Multi-Role Delegation & Single-GPU Model Swapping**: `SubagentScheduler` multi-role delegation (`explore`, `general`, `verifier`), policy-checked `subagent_patchback` preserving pre-existing dirty edits, `root`-scoped cancellation, and cross-process single-GPU model lease swapping.
- **Static JS Integrity & Release Hygiene**: automated ES-module import/export static verification across `pedacito/gui/static/**/*.js`.

### Wave 4 — Dogfood Hardening, Endurance & Daily-Driver UX Polish
- **Endurance & Interleaved Loop Resilience**: per-task `RunBudget` deadline refresh between Auto-loop tasks when uncapped (`max_minutes == 0`), automatic `pytest` missing-plugin fallback (`-o addopts=`) in `run_test`/`run`, Qwen4 `<tool_call>` glitch recovery with streak-reset schema nudges, write-tool gating for `_code_shaped_prose`, flexible `task.tasks` aliases, and XML tool-call prose scrubbing.
- **Local Model Identity & Daemon Parity**: quantization-exact HuggingFace/GGUF model-ID matching (handling shard paths and filename infixes like `-Exp-`), plus mid-countdown opt-out race guard in `DaemonServer._cooldown_watch`.
- **Sessions, Personas & GUI Polish**: auto-cleaned session titles, slugged `.pedacito/sessions/*.md` logs, serialized `[sub-01 · role · model]` subagent labels nested behind a collapsible parent toggle, live + persisted status glyphs (`●` / `⇄` / `⏸` / `✓` / `■` / `✕` / `○`) on sidebar rows and session tabs, dedicated **Subagents** composer toggle, zero-friction on-demand Ask indexing, fresh empty `+ New Tab`, lazy preview iframe boot guard (eliminating opaque-origin CORS spam), reactive `#sendBtn` preflight rendering, consistent persona Stop/Confirm/Approve labels across all 5 packs, crisp elevated light/dark button styling, `pedacito[full]` expanded to all 6 user-facing extras (`vision`, `browser`, `keyring`, `voice`, `router`, `desktop`), and cross-OS CI portability across Linux, macOS, and Windows (Python 3.11–3.14).

## v0.9.0 — 2026-12-11

Release delivering **v0.9.0**, the largest capability and hardening pass since the modular rewrite. Four waves land together: security, sandboxes, recovery and SQLite; the dual-loop runtime, calibration and local multi-level thinking; broker-backed permissions, named credentials, index scope and the CLI/TUI/GUI/PySide6 overhaul; and the agent-quality wave with Persona Packs, Eval Harness v3, the grounding gate, bounded RLM composition, `pdc evolve` and structural decomposition. Core installs remain pure Python 3.11+, and every optional backend (keyring, desktop shell, voice, trace) stays strictly lazy-loaded.

### Security, Sandboxes, Recovery & SQLite (Wave 1, WP-9001–WP-9004, WP-9009)

- **Policy and taint hardening (`pedacito/policy.py`, `pedacito/taint.py`)**: deny precedence is authoritative, `TaintTracker` is unified across GUI/TUI/CLI, broker quarantine is explicit, and the TUI Ctrl+C race is closed.
- **Cross-platform sandboxes (`pedacito/sandbox_linux.py`, `pedacito/sandbox_win.py`)**: Linux `bwrap` plus Landlock ABI v4 and Windows `win_restricted` are hardened; campaign, process, ACP and LSP subprocesses are checked by one command gate.
- **SSRF and secret scoping**: outbound fetches are IP-pinned, secrets are checked before ACP/LSP calls, and keyring reads are scoped to the requesting provider.
- **Content-addressed `RecoveryStore` (`pedacito/recovery.py`)**: checkpoint GC no longer wipes live state, edits take atomic locks, and review batches are journaled atomically.
- **Shared `SQLiteStore` (`pedacito/sqlite_store.py`)**: FTS5 `bm25` ranking, tree-sitter lexing, incremental reindexing and cross-process locks are fixed; GUI Quick Index uses the same store.

### Dual-Loop Runtime, Calibration & Local Thinking (Wave 2, WP-9005–WP-9009)

- **Unified `LLMClient.chat_turn()` and interleaved parity (`pedacito/llm/`, `pedacito/interleaved.py`)**: one streaming turn path serves Ask, Task, Auto and orchestrated roles, with a thread-safe `RunBudget` and accurate speed/spend telemetry.
- **Two-tier auto-calibration and `arch_library.json` (`pedacito/profiler.py`, `pedacito/arch_defaults.py`)**: a bundled, data-driven architecture library drives VRAM/offload math, quick and full calibration tiers, and a canonical `prefix_hash` for warm KV reuse.
- **Local multi-level thinking (`pedacito/thinking.py`, `pedacito/llm/thinking_wire.py`)**: Qwen4, Qwen3.8 and GGUF models expose real `off`→`xhigh` levels; a live `llama-server` probe verifies effort support, and proxy stubs are handled honestly instead of guessed.
- **VRAM telemetry and routers**: cross-platform GPU VRAM telemetry, model leases/eviction, and the semantic/cost/intent routers now share one accounting source.
- **Orchestrators and protocols**: campaign worktrees, `goal_loop`, subagents and `VirtualWorkspace` isolation are hardened; daemon, ACP, RPC, MCP and LSP transports gain async timeouts, cross-tab scope and a durable trace store.

### Broker Permissions, Credentials, Index Scope & Interface Overhaul (Wave 3, WP-9010–WP-9016)

- **Broker-backed permissions and Clear Plan (`pedacito/permissions.py`, `pedacito/plan.py`)**: external and binary targets pass a diff-gated broker; plan diagnostics cover read-before-plan and Clear Plan archives to `.pedacito/plans/archive/` (with `--purge`).
- **Unified redacted `SessionStore` (`pedacito/session_store.py`)**: GUI, TUI and CLI share one redacted history with an interactive Sessions view, branch tree and turn-failure ledger.
- **Named multi-key provider credentials (`pedacito/secrets_store.py`)**: labeled slots per provider (for example `deepseek:coding_plan` and `deepseek:payg`) live in the OS keyring or an environment variable, never in `config.toml`; `[credentials.<id>]` is a `USER_ONLY_FIELDS` table.
- **Index scope and `.git/info/exclude` (`pedacito/select.py`)**: a folder-tree picker with per-folder counts, ignored reasons and token weight writes `.pedacitoignore`; `pdc index scope list|add|remove|init-defaults` and a gitops artifact guard keep Pedacito artifacts out of `.gitignore`.
- **CLI, TUI, GUI and PySide6 overhaul**: bare `pdc` launch, grouped help, `pdc init`, `doctor --fix`, curated MCP importers/recipes, a non-blocking TUI with safe Ctrl+C, live streaming/reasoning and honest telemetry, the Command Palette (`Ctrl/Cmd+K`), inline Reasoning and Tool-call cards, the streaming Runner drawer, the Workspace file tree and viewer, Markdown with syntax highlighting, diff hunk comments and Request Revision, External Roots & Grants, custom `/` slash templates, CORS/Wayland/desktop fixes, network-first PWA shell (`pedacito-shell-v3`), and the unified **Frameless Ocean & Mint** vector/desktop icon pack (`pedacito.svg`/`png`/`ico`/`icns`).
- **Cross-OS & hosted-only onboarding polish**: hosted profiles specifying a known `provider` without an explicit `base_url` automatically resolve their canonical HTTPS endpoint; Windows drive-letter paths work across plan checks and spec discovery; macOS Seatbelt permits `localhost` bind/accept for opt-in `serve` dev servers while keeping outbound network denied.

### Agent Quality, Evaluation & Evolution (Wave 4, WP-9017–WP-9023)

- **Persona Packs (`pedacito/personas/packs.py`)**: five built-in EN/ES archetypes (The Captain, The Maverick, The Fixer, The Atelier, The Alchemist) relabel actions, cues, briefings and debriefs with a bounded ≤40-token nudge; permissions, sandbox, tools and verification can never be widened.
- **Eval Harness v3 (`pedacito/evalrun.py`)**: dense criterion scoring, reliability bars, five-bucket cost, stratified splits, noisy-suite handling and transfer/ablation matrices.
- **Source-Grounded Material Hallucination Gate (`pedacito/grounding_gate.py`)**: deterministic Stage 1 checks file, line, symbol, test, metric, severity and conclusion claims against the index, disk and supplied evidence; opt-in Stage 2 is strict-JSON and additive only, and any material finding blocks auto-acceptance.
- **Bounded read-only RLM composition (`pedacito/rlm_exec.py`)**: recursive programmatic composition runs through the codemode sandbox with a hard depth ceiling, shared budget, local-only sub-queries and decomposition-curriculum trajectories.
- **`pdc evolve` (`pedacito/evolve.py`)**: copy-and-adapt harness evolution in isolated git worktrees, a Pareto frontier, a full candidate archive under `.pedacito/evolve/<run_id>/` and a `min_delta` promotion gate; security, sandbox, policy, secret, taint, recovery and auth files are hard-locked.
- **Structural decomposition and optimization (WP-9022)**: the `verify/` package, `TaskRunContext`, `LoopServices` DI, bounded caches, a thread-safe `chunker_ts`, split GUI static ES/CSS, dead-code/bloat removal and a 38% faster cold i18n start.
- **Black-box dogfood runner**: `DOGFOOD_JOURNEYS.md` plus the executable `scripts/dogfood_smoke.py` replace the legacy prompt library with reproducible end-to-end journeys.

### Verification

- Full security audit, dead-code sweep, `perf_budget.json`, prompt-bloat and lazy-import gates, documentation and i18n parity (`en`, `es`, `fr`, `de`, `pt-br`, `ja`, `zh`), wheel packaging and the complete pytest suite all pass. The `how` reference covers every new CLI flag and GUI surface in English and Spanish.

## v0.8.6 — 2026-12-09

Release delivering **v0.8.6**. **v0.8.1, v0.8.2, v0.8.3, v0.8.4 and v0.8.5 were not published separately**; all five are consolidated into this release, with their highlights retained below. This entry adds a 3-layer thinking capability registry and calibration probe, cross-server and cross-provider thinking wire adapters with a mocked contract matrix, unified thinking configuration with a dynamic GUI dropdown and user-directed orchestrator policy, alongside the retained external-write/local-service/2-tier GUI, campaign, routing, desktop, decomposition, reliability and security work. Core installs remain pure Python 3.11+, and every optional backend (semantic router, desktop shell, voice, trace) stays strictly lazy-loaded.

### 3-Layer Thinking Capability Registry & Calibration Probe (WP-8601)

- **3-layer capability registry (`pedacito/thinking.py`, `pedacito/arch_defaults.py`, `pedacito/providers.py`, `pedacito/servers.py`)**: resolves structured `ThinkingSpec` capabilities with priority **verified model card → live server metadata (such as Ollama `POST /api/show`) → family & provider DB → conservative fallback**, classifying models accurately into `none`, `toggle`, `always_on_levels` (e.g., `gpt-oss`, `Inkling`), and multi-level `levels` (`off` through `xhigh`).
- **Calibration probe (`pedacito/profiler.py`, `pedacito/modelcard.py`)**: verifies during `pdc calibrate` whether disabling or lowering thinking suppresses reasoning output on each `(server, model)` pair and persists verified `supported_thinking_levels`, `thinking_mode`, and working wire mechanism onto the model card.

### Cross-Server & Cross-Provider Thinking Wire Adapters & Contract Matrix (WP-8602)

- **Thinking wire adapters (`pedacito/llm/thinking_wire.py`)**: translates canonical thinking levels (`default`, `off`, `on`, `low`, `medium`, `high`, `xhigh`) across **Lemonade Server** (`enable_thinking` precedence + `chat_template_kwargs` + `reasoning_effort`), **Ollama** (native `think` on `/api/chat` & `/api/generate`, `reasoning_effort` on `/v1/chat/completions`), **llama.cpp** (`reasoning_effort`, `chat_template_kwargs`, and `--reasoning on/off` advisor hint), **LM Studio** (`reasoning_effort`, `chat_template_kwargs`/`preserve_thinking`, and honest server-toggle UI hint), **vLLM & MLX-LM** (`chat_template_kwargs`, `reasoning_effort`, and Qwen `/no_think`/`/think` suffix fallback), and hosted providers (**Gemini** `thinkingConfig`, **DeepSeek**, **Qwen / DashScope**, **Z.ai / GLM**, **Kimi**, **OpenAI**, **Anthropic**, plus generic OpenAI-compatible gateways), stripping unsupported vendor keys before dispatch.
- **Mocked contract matrix (`tests/test_thinking_wire_matrix.py`)**: 679 contract tests across all 16 server/provider endpoints, all 4 model classes, and all 7 canonical levels verify **0 HTTP 400 errors** and **0 leaked unsupported parameters**.

### Unified Thinking Config, Dynamic GUI Dropdown, TUI/CLI & User-Directed Orchestrator Policy (WP-8603)

- **Unified config & dynamic GUI dropdown**: `thinking_level` (`default`, `off`, `on`, `low`, `medium`, `high`, `xhigh`), `max_thinking_level`, and `allow_orchestrator_thinking_override` supersede scattered `disable_thinking`/`effort` settings while keeping backwards-compatible aliases. A compact topbar thinking dropdown beside the GUI model/profile selector (and in **Settings → Profiles**) populates only levels valid for the active model/server (disabled `N/A` for non-thinking, `Off`/`On` for toggle-only, omitting `Off` for always-thinking models) and applies immediately per session tab without mutating the saved profile on disk.
- **TUI `/think`, CLI `--think` & inline `profile:level`**: `/think [off|on|low|medium|high|xhigh|default]` prints supported options when called with no args; CLI adds `--think <level>` (aliased with `--effort`) and inline `profile:level` syntax without breaking Ollama `model:tag` names.
- **User-directed orchestrator policy & trace logging**: auto-routing (`pedacito/intent_router.py`) and Campaign orchestration (`pedacito/campaign.py`) parse EN/ES natural-language thinking directives, strictly clamp per-WP thinking to the model's supported levels and `max_thinking_level`, respect `allow_orchestrator_thinking_override` and `auto_route_allow_hosted = false`, and log every decision in the Execution Trace Inspector with full EN/ES docs and 7-locale parity.

### Consolidated Release Gate & 5-Cycle Dogfooding Hardening (WP-8604)

- **Version**: the consolidated `0.8.6` version is consistent across `pyproject.toml`, `pedacito/__init__.py`, `pdc --version` and this changelog.
- **5-cycle overnight dogfooding & hardening**: validated end-to-end across 3 local-only, 1 hosted-only, and 1 hybrid local+hosted game builds (85 defects and polish items resolved across thinking controls, external-write diff/undo broker, hybrid per-WP campaign routing, GUI multi-tab/trace/spend telemetry, scaffold/loop gates, and 7-locale i18n parity).
- **Verification**: full security audit, dead-code sweep, `perf_budget.json`, prompt-bloat and lazy-import gates, doc/i18n parity, wheel packaging verification and the full pytest suite (11,132 passed across Linux, macOS, and Windows) all pass.

### External-Write Broker, Host Denylist & External `/undo` Backups (WP-8501)

- **`CAT_EXTERNAL_WRITE`**: an out-of-tree write (for example a host application's config) is classified and requires diff-gated approval through the GUI/TUI/RPC Permission Broker. The prompt shows the exact target and diff with **Allow This Edit** (`allow_once`), **Allow Folder for Session** (`allow_session`) and **Always Allow Folder** (`allow_always`, persisted per project).
- **`USER_ONLY_FIELDS`**: `allowed_read_roots` and `allowed_write_roots` are never honored from a repository `.pedacito/` config, even after `pedacito trust`; only the user config or an interactive grant can add them.
- **Hard-Blocked Host Denylist**: sensitive host locations (shell startup files, credential stores, system services and similar) are refused outright, with the same containment guards for `realpath()` and Windows junctions/reparse points and the union secret scanner applied to diffs and preimages.
- **Never auto-approved**: external writes are never auto-approved under `auto-safe`, `auto-classified`, unattended, campaign or tainted sessions; they always fall back to an explicit human decision.
- **External `/undo`**: `pedacito/external_backups.py` records timestamped preimages under `external_backups/`, so `/undo` can roll an approved out-of-tree edit back to its exact prior bytes.

### Dynamic OS Sandbox Bind-Mounts & `CAT_LOCAL_SERVICE` (WP-8502)

- **`CAT_LOCAL_SERVICE`**: a Permission Broker category for local admin CLIs and loopback services, including recursive detection through shell and environment wrappers, so a wrapped command cannot slip past the classifier.
- **Tight per-command sandbox mounts**: approved local services pass only the needed `extra_rw_paths` and `allowed_loopback_ports` to the OS sandbox, instead of widening the whole run.
- **Cross-platform parity**: dynamic bind-mounts and loopback port scoping land on Linux (`bwrap` plus Landlock ABI v4 `LANDLOCK_RULE_NET_PORT`), macOS (`seatbelt`) and Windows (`win_restricted`, with an honest fallback when the host cannot enforce the scope).

### 2-Tier GUI Simplification & External-Access UI/Docs (WP-8503)

- **Clean 2-tier launch**: the interim Chromium/Edge/Brave `--app=` intermediary mode is retired from `pedacito/gui/desktop.py` and `pedacito/gui/server.py`. The ladder is now an optional, lazy-loaded `PySide6` desktop extra or the default system browser (`--browser` forces the browser tier).
- **Wired approval prompts**: the pure-DOM diff-approval prompt reaches the GUI, TUI and RPC clients, and a session grant bridges the approved folder into the OS sandbox.
- **Docs and locales**: the English and Spanish guides, the `how` index and all seven UI locales are updated for external-write, local-service and 2-tier launch behaviour.

### Index-Backed Campaign Planner, WP DAG & Git/Non-Git Snapshot/Worktree Isolation (WP-8401)

- **Plan-first campaign engine**: campaigns build a validated WP dependency DAG from the code index, infer mutex locks for overlapping file ownership, and require explicit approval before execution. Git clean-tree campaigns isolate packages in worktrees; non-git, dirty-tree and no-worktree runs use serialized checkpoint-backed virtual workspaces.

### Zero-Tool-Loop Review Packets, Tiered Gates & Escalation Caps (WP-8402)

- **Bounded review gates**: scrubbed review packets let tiered gates inspect diffs and test evidence without sending secrets to a model. Gate decisions are explicit and journaled; repair/escalation attempts are capped and unresolved work waits for operator action.

### Crash-Proof `CampaignJournal`, Self-Hosting Bootstrap Guard & Optional CI-Watch (WP-8403)

- **Durable orchestration**: atomic, locked `CampaignJournal` writes and resume recovery preserve completed work across crashes. The self-hosting bootstrap guard refuses unsafe in-place editable self-campaigns; optional CI-watch reports status without granting merge authority.

### Live Campaign Cockpit (GUI/TUI), Manual Takeover, `--channels` Alerts & EN/ES Parity (WP-8404)

- **Operator control**: the GUI cockpit and TUI expose campaign state, budgets, gates, pause/resume and one-click manual takeover. Configured `--channels` relay campaign events, with English and Spanish campaign guidance kept in parity.

### Self-Hosting Cutover Checklist & Consolidated Release Gate (WP-8405)

- **v0.9.0+ operator cutover**: bilingual `docs/SELF_HOSTING_CUTOVER.md` guides isolated native building inside Pedacito, profile and budget policy, campaign execution, pre-merge verification and human Go/No-Go sign-off. Release verification keeps manual merge to `main` mandatory; zero auto-merge.

### Optional CPU-Only Semantic Routing (WP-8301)

- **`pedacito[router]`**: an opt-in CPU-only semantic routing backend (`pedacito/semantic_router.py`) built on `model2vec` static embeddings and `numpy`, with **zero GPU VRAM** and no server process. Ships `minishlab/potion-multilingual-128M` (EN/ES) plus `potion-base-8M` and `blink-8M` presets; weights are cached on demand for offline use.
- **Strict lazy-loading**: importing `pedacito`, `pedacito.cli` or `pedacito.routing_benchmark` never imports `model2vec` or `numpy`; availability uses `find_spec` only, the backend loads on first scored turn, and a missing extra degrades cleanly to the deterministic heuristic router.

### Three-Tier Hybrid Intent & Specialty Delegation Routing (WP-8302)

- **Three-tier router**: Tier 1 deterministic safety/intent gates (`intent_router.py`), Tier 2 advisory semantic routing, and Tier 3 specialty/cost delegation (`hybrid_routing.py`, `roles.py`, `cost_router.py`, `llm/routing.py`). The semantic tier never overrides a safety gate.
- **Strict advisory boundary**: semantic advice is ignored when `auto_route_allow_hosted = false` would select a hosted band, and read-only prompts and `mode_escalation` decisions keep their deterministic floor, so a model can never silently turn a question into edits or a hosted call.

### Config, GUI Settings, Trace Inspector & TUI Routing Telemetry (WP-8303)

- **Config and GUI Settings**: semantic router model, threshold and enablement are documented settings (EN/ES) in `docs/CONFIG.md`, the generated reference and the GUI Settings pane.
- **Telemetry parity**: the same bounded routing record (`route`, `specialty`, `backend`, `model`, `confidence`, `latency_ms`, `fallback_reason`) reaches the Trace Inspector, `prompt_inspect` reports and the TUI `/status` line, with EN/ES labels at parity.

### Native Desktop Shell Migration (WP-8304)

- **Direct `PySide6` (`QWebEngineView`) shell**: `pedacito/gui/desktop.py` replaces `pywebview` with a thin, lazy-loaded Qt shell (native context menus, DevTools suppressed outside debug, native clipboard, file pickers, drag-and-drop paths and pop-outs), and `launch_app_mode` refuses any non-loopback or non-HTTP(S) URL.
- **3-tier launch ladder**: native `PySide6` window → frameless `--app` Chromium-family browser → default browser tab (`--browser` forces the fallback). `pywebview` is fully retired from extras, `pedacito/deps.py` and the EN/ES docs. **WP-8503 later simplified this to a 2-tier ladder, retiring the `--app=` intermediary mode.**

### EN/ES Routing A/B Benchmark & Release Gate (WP-8305)

- **Curated 260-prompt EN/ES corpus** (`pedacito/data/routing_benchmark_en_es.json`) and `pedacito/routing_benchmark.py`: a deterministic A/B runner compares the heuristic baseline with the hybrid semantic arm on route, specialty and complexity, reporting overall/EN/ES accuracy, median/p95 CPU latency and the `read_only_violations` / `hosted_guard_violations` safety counters (both must be zero).
- **Release gate**: `pedacito.evalrun.run_routing_benchmark(...)` exposes the runner lazily, the corpus ships in the wheel, and the consolidated version is `0.8.5` in `pyproject.toml`, `pedacito/__init__.py`, `pdc --version` and this changelog.

### Behavior-Preserving Monolith Decomposition (WP-8201–WP-8203)

- **`pedacito/tools` and `pedacito/edits` (WP-8201)**: the former single modules are split by concern (navigation, execution, write, MCP, web; anchor resolution, target validation, structured edits, batch commit). Importing the old module paths still works through compatibility shims.
- **Loop and LLM (WP-8202)**: `RunCoordinator` delegates to the `pedacito/loop/phases/` package (prepare, execute-step, verify, repair, finalize), and `pedacito/llm/client.py` keeps a small public surface over `pedacito/llm/transports/` and `pedacito/llm/diagnostics.py`.
- **GUI, CLI and `how` (WP-8203)**: `pedacito/gui/server.py` is split into `pedacito/gui/routes/`, the browser app's scripts into `pedacito/gui/static/views/`, the CLI parser into declarative specs with an explicit handler registry, and the `how` index entries into schema-validated JSON data. Routes, flags and help output are unchanged.

### Store Consolidation, Facades & Exception Hygiene (WP-8204)

- **`SessionStore` (WP-8204a)**: `checkpoint.py` and `sessions.py` consolidate under `SessionStore`, so checkpoints, turns and branch queries share one store and one cross-process lock.
- **Facade contracts (WP-8204b)**: every compatibility shim declares an explicit `__all__`, and the dead-code allowlist is categorized (public API, dynamic CLI entry point, test helper) instead of accepting unnamed exceptions.
- **`pedacito/best_effort.py` (WP-8204c)**: a narrow helper replaces 96 silent `except Exception: pass` sites, so an expected non-critical failure is explicit and still never breaks the turn.

### Command Security & Redaction (WP-8101)

- **One command gate** in `pedacito/security.py` covers the runner, hooks, processes, MCP, LSP, review and shell tools, so a new caller cannot bypass the allow/deny policy. Delete handling gains the same policy checks, and Windows junction/reparse-point traversal is refused.
- **Union scrubber**: the canonical scrubber also removes scanner-only token shapes (for example a `pypi-...` token that only the history scanner saw), so debug reports cannot leak them.

### Concurrency, Index & Sessions (WP-8102)

- **Isolated `Index` and `LLMClient` instances**: per-instance locking replaces process-wide state, and a cross-process lock protects checkpoint metadata, so concurrent runs and GUI jobs no longer corrupt each other.
- **Session FTS5 backfill**: a database without its `turns_fts` table is backfilled on reopen, and reindexing batches writes instead of holding the SQLite writer per file.

### Edit Honesty & Atomic Review (WP-8103)

- **Review write-ahead log**: a batch review is journaled atomically, so an interrupted batch leaves no half-applied edit set.
- **Shrink guard and applied honesty**: a targeted rewrite that would drop most of a file is refused, `/goal` and the loop report an edit as applied only when it really reached disk, and a coverage allowlist keeps generated tests from masking missing coverage.

### Verification Gates & Test Runner (WP-8104)

- **Creation-aware contract gate**: a task that asks for new files is verified against the files it was asked to create instead of failing on a missing pre-existing target.
- **Test runner and stub gate**: the runner resolves executables through `PATHEXT` on Windows, stub tests are rejected as proof of work, and `domcheck` covers audio elements.

### Loop Resilience (WP-8105)

- **Write chunking and truncation continuation**: oversized writes are chunked, a truncated model reply continues instead of losing the tail, and the thinking budget is capped per turn.
- **Vertical-slice scaffold and events**: complex tasks scaffold an end-to-end vertical slice first, and new loop events expose the decisions to the trace inspector.

### Config, Calibration & Size Tiers (WP-8106)

- **Calibration precedence**: model-card calibration, size bands and explicit settings resolve in a documented order, and `size_bytes` tiers select the prompt pack for each window.
- **Dead config cleanup**: `draft_model`, `draft_profile`, `prefix_affinity_routing`, `schedules` and `watch_rules` are retired; old files still load, but no runtime path reads them.
- **Benchmark and CLI fixes**: `pdc bench`, checkpoint GC and state commands work without a running model server.

### Image Generation & Server Residency (WP-8107)

- **Lemonade VRAM handoff**: image generation asks Lemonade to evict or load the right model instead of racing the text model for VRAM, `all_models_loaded` reports residency honestly, and the 2x2 tile preview is seamless.

### UI, High Contrast & TUI Polish (WP-8108)

- **Preview shim**: the live-preview iframe gets a CORS/localStorage shim so a generated page runs without a console error.
- **Universal High-Contrast WCAG AAA toggle**: the shared theme transform reaches 7:1 text and 3:1 border contrast against every surface, is idempotent, and applies to every built-in palette.
- **TUI polish**: receipts, status lines and theme commands stay consistent across the seven UI locales.

### Cross-Platform Parity (WP-8109)

- **Sandbox honesty**: `sandbox.status()` names the backend actually in use (bwrap, Landlock, seatbelt, `win_restricted`) instead of claiming a stronger confinement than the host provides.
- **Desktop and remote parity**: WebView2 and WKWebView context menus and icons, ratchet/inotify fallbacks, and SSH, voice, training and ACP paths behave the same on Windows, macOS and Linux.

### Provider Compatibility (WP-8110)

- **Cross-server and provider adapters** normalize OpenAI-compatible, Anthropic, Gemini and Responses endpoints, and wire-parameter sanitization drops fields a server rejects. A mocked contract matrix pins each provider's request shape.

### Config Robustness & Release Hygiene (WP-8111)

- **UTF-8 BOM tolerance**: configuration readers accept a BOM-prefixed TOML file and save without one.
- **Test isolation**: tests no longer write to the real user config, theme or session files, and the full suite is green on Linux, Windows and macOS.

### Release Gate (WP-8205)

- **Version**: the consolidated `0.8.5` version is consistent in `pyproject.toml`, `pedacito/__init__.py`, and `pdc --version`.
- **Packaging**: the decomposed subpackages (`pedacito.tools`, `pedacito.edits`, `pedacito.loop.phases`, `pedacito.llm.transports`, `pedacito.gui.routes`) and the `pedacito/data/how/*.json` index ship in the wheel.
- **Quality gate**: the AST dead-code reachability sweep understands packages and shims, so every decomposed module stays checked, and the static-gate fallback understands `bind_routes` namespace injection and PEP 562 `__getattr__` lazy exports instead of reporting false positives on them.

## v0.8.0 — 2026-12-05

Release delivering **v0.8.0** an Execution Trace Inspector, Creator Mode and a security-audit DAG, optional local voice and rate-limit auto-continue, End-of-Conversation Compaction (EoCC) with size-agnostic model bands, hosted cost minimization, a unified chat composer with intent routing, context-aware model calibration with Tailscale/LAN parity, native cross-platform desktop icons and right-click restoration, and documentation, locale and version hygiene across all seven UI languages. Core installs remain pure Python 3.11+, and `faster_whisper`, `pedacito.voice` and `pedacito.trace_store` load only on use.

### Execution Trace Inspector (WP-8001)

- **Trace view (GUI) and `pedacito/trace_store.py`**: one run as a live, searchable span tree (turn, prompt, LLM call, tool, gate, compaction, autopsy). The inspector reads the local event logs and prompt reports, makes no model call, and redacts every payload before display. Spans show timing, token counts, and the KV prefix boundary.
- **Debug Report from the trace**: saves a redacted report that you copy or share yourself; nothing is sent.

### Creator Mode & Security Audit (WP-8002, WP-8003)

- **`pdc create-skill NAME` (also `/create-skill` in the TUI)**: writes a validated skill, command, hook or codemod inside `.pedacito/packages/` or the user package store, then runs the package audit and an offline evaluation before reload. Generated code is never imported or run. Hooks and codemods stay untrusted until `pedacito trust`.
- **`pdc audit` (`pedacito/security_audit.py`)**: a deterministic pre-scan (`--offline`, zero model calls), then the multi-agent security-review DAG from the `pedacito-security-audit` starter pack. `--fix ID` applies only the selected findings, inside an isolated git worktree, with the D14 unattended gate. Your branch is never edited.
- **`pdc package eval` alias**: `pdc package` is an alias of `pdc pkg`, so `package eval` benchmarks prompt cost and triggers under either name.

### Local Voice & Rate-Limit Auto-Continue (WP-8004)

- **Local dictation (`pedacito[voice]`)**: `voice_backend` (`auto`, `faster-whisper`, `whisper-cpp`, `off`) and `voice_model` select an offline Whisper backend. Audio is transcribed on this machine and never leaves it. `/voice WAV` transcribes a local file in the TUI, and the composer's Dictate button is push-to-talk.
- **`whisper_cpp_bin`**: an explicit whisper.cpp executable path. It is an `EXEC_FIELDS` setting, so an untrusted `.pedacito.toml` cannot set it without `pedacito trust`.
- **`auto_resume_rate_limits`**: opt-in automatic continuation when a hosted rate-limit cooldown expires. The default is off, and the task stays paused until you run it again.

### End-of-Conversation Compaction, SAC & Size-Agnostic Tiers (WP-8005)

- **EoCC on by default**: `short_context_compaction` (default `true`) folds older turns into one deterministic handoff brief when the context nears its ceiling. The `messages[0:2]` prefix is byte-identical, so the KV prefix cache survives each reset. Security state (taint, approval policy, permission mode) stays out of the brief.
- **`compaction_regime`** (`eocc`, `sac`, `legacy`, `off`): `sac` is the opt-in experimental semantic state. `eocc_ceiling_tokens` and `eocc_trigger_tokens` default to `0`, which derives both from the size band.
- **Size-agnostic bands (`pedacito/tiers.py`)**: `<=14b`, `15b-39b`, `40b+` and `hosted`. Effective context and model-card calibration override parameter-count heuristics, and MoE total parameters (VRAM and offload) are kept separate from active parameters (loop behaviour).

### Hosted Cost Minimization (WP-8006)

- **`cost_optimization`** (`auto`, `aggressive`, `off`): a cache-first routing ladder. `aggressive` also steps reasoning effort down under budget pressure. Local servers are never throttled.
- **`service_tier`** (`auto`, `standard`, `flex`, `batch`) and **`provider_plan`** (for example `glm-coding-plan`): a flat-rate plan is never throttled or downgraded.
- **`hosted_scratch_threshold_chars`** (default `6000`) and **`role_max_tokens`**: spill verbose hosted tool output to `.pedacito/scratch/` and cap per-role reply length.

### Unified Chat Composer & Intent Router (WP-8007)

- **One composer for every message**: auto-route picks Ask, Task, Auto or Plan. `unified_chat_default_mode` sets the default, and the mode pills, `/chat-mode`, and the `? Help` drawer (`/how`) pin or inspect it.
- **Escalation guard**: a read-only question never edits files or runs shell commands silently. Any move to edits goes through `PolicyEngine` and `permission_mode`.

### Documentation, Locale & Version Hygiene (WP-8008)

- **Config reference**: all 14 new `Config` fields are documented in `docs/CONFIG.md` and `docs/es/CONFIG.md`, in the generated `--reference` template, and in the `how` settings dictionary. `whisper_cpp_bin` is marked trust-gated.
- **`how` index**: new CLI cards for `create-skill`, `audit` and `package`, plus GUI topics for the trace inspector, rate-limit auto-continue, Creator Mode, `pdc audit`, EoCC, size-agnostic tiers, hosted cost minimization, the unified composer and local voice.
- **Seven UI locales**: the v0.8 GUI labels (trace inspector, voice, rate-limit notice, chat mode pills, route badges, `? Help`) ship in `en`, `es`, `fr`, `de`, `pt-br`, `ja` and `zh` with identical key sets and placeholders.
- **Version**: `pyproject.toml` and `pedacito/__init__.py` are both `0.8.0`.

### Polish, Calibration, Desktop & Dogfood Fixes (WP-8009–WP-8022)

- **`✦ Auto-delegate` disambiguation**: specialist model routing is labeled `✦ Auto-delegate` (`--auto-delegate`, `/auto-delegate`) to distinguish it clearly from the Unified Chat Composer's `Auto-route` intent pill; `auto_route_specialties`, `--auto-route`, and `/auto-route` remain backwards-compatible aliases.
- **EoCC safety floor & accurate reasoning diagnostics**: EoCC refuses to compact when `len(messages) <= 4` or compaction would not reduce tokens, clamps `effective_trigger >= prefix_tokens + 1024` to stop 4K-window thrashing, classifies `qwen4-*-a*b` MoE models cleanly as `local-moe`, and distinguishes context-window exhaustion from reply-budget exhaustion.
- **Context-aware calibration, specialty probes & Tailscale/LAN parity**: caps `prompt_pack` on small local windows (`<=6144` → `tiny`, `<=12288` → `small`), warns on small-window thinking models, makes `_specialty_probe` thinking-safe, splits `frontend_ui` vs `3d_graphics_svg`, adds AST-sandboxed `coding_logic` and `general_use` probes, adds `Inkling-2` native-tool + reasoning-effort defaults, and replaces all remaining loopback-only `_is_remote` checks with `_is_local_server` for full Tailscale/LAN (`100.64.0.0/10`, RFC 1918) parity.
- **Complex scaffolding & 2 new benchmarks**: preserves full user specifications in complex `PLAN.md` and spec-named test deliverables, and adds `sqlite_ledger_cli` and `canvas_3d_viewer` (8 benchmarks total).
- **Native desktop shell (Windows, Linux & macOS)**: enables text selection and zoom (`text_select=True`, `zoomable=True`), restores right-click Cut/Copy/Paste/Select All before `NavigationStarting` on Windows WebView2 and via `before_show` + real GTK/Qt widget lookup on Linux while keeping DevTools suppressed, bundles cross-platform cake logo icons (`.ico`, `.icns`, `.png`), and forces the OS taskbar/dock icon on Windows (`AppUserModelID` + `WM_SETICON`/`SetClassLongPtrW`), macOS (`NSApplication` + `dockTile`), and Linux (XDG `.desktop` + Wayland/X11 Qt & GTK identity).
- **Debug report & docs**: `pdc debug-report` scrubs `<PROJECT>` before `<HOME>` so projects inside the home directory never expose subpaths; `README.md` / `README.es.md` and GUI/TUI screenshots are refreshed for v0.8.0.

## v0.7.1 — 2026-12-03

Release delivering **v0.7.1** sandboxed Python MCP Codemode, ephemeral `/btw` side questions, a live `/diff` pane, unified reasoning-effort caps, skill and package evaluation tools, kernel sandbox parity on Linux and macOS, and dogfood bug fixes across three validation rounds. Core installs remain pure Python 3.11+.

### Sandboxed Python MCP Codemode (WP-7101)

- **`mcp_code` gather action (`pedacito/mcp_codemode.py`)**: opt-in (`mcp_codemode = false` by default) short Python snippets that chain and filter several MCP tool calls in one turn. The interpreter walks an AST whitelist and never calls `exec`, `eval` or `compile`. Dunder attributes, imports and filesystem, network and subprocess access are refused, and every snippet runs under a call cap (`mcp_codemode_max_calls`, default 8) and a wall-clock limit (`mcp_codemode_timeout`, default 20 seconds). Each `mcp.call` goes through the same policy, permission, taint and redaction path as `mcp_call`.
- **Trust-gated**: `mcp_codemode`, `mcp_codemode_max_calls` and `mcp_codemode_timeout` are `EXEC_FIELDS`, so a project's own `.pedacito.toml` cannot enable them without `pedacito trust`.

### Ephemeral `/btw`, Live `/diff` Pane & Message Undo (WP-7102)

- **`/btw QUESTION` (TUI and GUI)**: asks one tool-free side question. The answer stays in an overlay and is never written to the transcript, `SessionStore` or the coding prompt, so the main conversation's KV cache is untouched. `/btw` reopens the last answer, `/btw clear` discards it, and a composer dot marks an answer that arrived while the overlay was closed.
- **`/diff pane` (alias `/diff live`)**: a live fullscreen working-tree diff beside the transcript at width 100 or more. `/diff off` closes it.
- **`Esc` message undo (TUI)**: on an empty editor, `Esc` restores the last sent message for correction.

### Skill Doctor, Package Eval, Unified Effort & Model Cycling (WP-7103)

- **`/skill-doctor` and `pdc skills doctor`**: audit each skill's token cost, trigger count, last trigger time and bloat warnings (`--json` for machine output).
- **`pdc pkg eval` (also `pdc package eval`)**: benchmark a package's prompt cost and trigger behaviour. The default `--offline` mode is a deterministic local audit; `--live` runs selected `--tasks` against the model. `--json` prints the report.
- **Unified reasoning effort**: `--effort` on every run command, the inline `model:effort` syntax, `/effort`, and the GUI Effort selector all accept `default|off|minimal|low|medium|high|max`. The new `max_effort_level` setting (default `high`) caps every request. `reasoning_effort` now accepts the same seven levels.
- **Mid-session cycling**: `Ctrl+P` and `Ctrl+L` move to the next and previous configured profile (model) at a safe turn boundary, and are refused while a turn is running.

### Kernel Sandbox Parity & Independent `sandbox_mode` (WP-7104)

- **Linux**: `bwrap` remains the primary backend. When bubblewrap is missing or cannot start, a pure-Python Landlock fallback (`pedacito/sandbox_linux.py`, stdlib `ctypes`) confines writes to the project and a private temp directory. Landlock rules are additive, so the `.git`/`.pedacito` read-only overlay and secret-directory hiding that `bwrap` provides are not enforced there, and TCP restriction needs Landlock ABI v4 or newer. `sandbox.status()` reports the backend honestly.
- **macOS**: the `seatbelt` (`sandbox-exec`) backend follows the same `sandbox_mode` levels as Linux.
- **`sandbox_mode` (`read-only`, `workspace-write`, `danger-full-access`, `off`)**: sets how strongly commands are confined and is independent of `approval_policy`, which still decides how capability requests are approved. `--sandbox-mode` sets it per run, and `sandbox = false` remains the legacy opt-out.

### Dogfood Bug Fixes (WP-7100, WP-7106–WP-7108)

- `pdc pkg registry` now imports `config.load` (replacing removed `load_config`) and handles `RegistryError` cleanly with exit `2` instead of a raw traceback.
- `pkg audit` gives installed-store packages precedence over the bundled starter copy.
- `/fork` preserves the active branch's head turn instead of creating an empty branch.
- `pdc undo` records each checkpoint's `git_head` SHA and refuses to rewind past a newer commit without `--force`.
- Offline commands (`pdc index --no-summaries`, `pdc map`, `pdc files`, `pdc cost`) and `pdc acp` startup no longer require `vram_gb` or a running model server.
- Stock default configs and non-model commands no longer emit spurious `[config warning]` lines before `auto_fit`.
- Read-only `SessionStore` opens and `pdc sessions gc --dry-run` no longer rewrite `.pedacito/sessions.db` bytes when the schema version is already current.
- Numbered Markdown checklists (`1. [ ] ...`) in `plan.py` parse and validate cycles/path escapes identically to bullet checklists.
- `pdc goal` recognizes already-satisfied goals as `goal_met` and includes `gate_report` in `--json` output.
- `inference_opt` falls back to configured `vram_gb` when no local GPU probe is available or when targeting a remote server.
- CLI `schema_rejection` events are surfaced to stderr when no edit blocks apply.
- `WinError 2` is recognised as an environment blocker, and worktree secret refusals name `--allow-secrets`.
- `pdc tree --json` includes structured `branches` and `turns` (plus per-session `branches` across clones).
- `pdc tune --from-traces` matches `SEARCH/REPLACE mismatch` and scans structured `events` arrays.
- `/theme` TUI receipts are localized across all seven UI locales.
- `pdc mcp serve` reports its live `pedacito.__version__`, SQLite index connections enable `PRAGMA secure_delete=ON`, and `leaderboard` separates `vram_gb` capacity from measured `peak_vram_gb` while summing `elapsed_s`.

### Release Gate (WP-7105)

- **Version**: `pyproject.toml` and `pedacito/__init__.py` bumped to `0.7.1`.
- **Docs and catalogs**: `CONFIG`, `USAGE`, `SECURITY` and `SKILLS_AND_TOOLS` (EN and ES) document the new settings and commands. The `how` index covers them, and the new GUI effort labels exist in all seven UI locales.
- **Windows portability**: the skill-doctor tests read UTF-8 explicitly.

## v0.7.0 — 2026-12-02

Release delivering **v0.7.0** trajectory curation & optional fine-tuning/distillation, open small-model leaderboard tooling, persistent prefix KV-cache & inference optimizations, Linux desktop hardening, live Settings calibration sync, How/Help synthesis fixes, and permission-gated read-only external path access. Core installs remain pure Python 3.11+ with zero ML or WebView dependency bloat.

### Trajectory Dataset Curation, Optional Fine-Tuning & Teacher Distillation (WP-7001)

- **`pedacito dataset` (`pedacito/dataset.py`)**: filters, deduplicates, secret-redacts (`safety.redact` + `security.scan_text_for_secrets`), and splits verified `.pedacito/trajectories/` runs into deterministic `train.jsonl` and `val.jsonl` exports in `chatml`, `sharegpt`, or `tool_calls` format, fully offline by default.
- **`pedacito train` (`pedacito/foundry.py`)**: plans (`--dry-run`) or runs (`--yes`) optional-extra QLoRA fine-tuning via `train-unsloth`, `train-mlx`, `train-llama_factory`/`train-llamafactory`, or `train-axolotl` (`pyproject.toml` optional extras only — never imported by core). Enforces base-model license/provenance checks, VRAM fit checks, argv-only subprocess execution, and eval-gated model promotion (`train_backend` config setting).
- **`pedacito distill` (`pedacito/foundry.py`)**: runs cost-capped (`distill_max_cost_usd`, `--max-cost`) hosted-teacher distillation whose outputs are verified through Pedacito's deterministic gates and stored locally as redacted trajectories.

### Open Small-Model Leaderboard & Cross-Harness Benchmark Suite (WP-7002)

- **`pedacito bench submit` (`pedacito/leaderboard.py`, `pedacito/cli/cmd_tools.py`)**: builds, validates, redacts, and writes local small-model leaderboard entries (`pass@1`, `first_apply_clean`, `tokens_per_solved`, `wall_clock_s`, `kv_cache_hit_pct`, `peak_vram_gb`, and deterministic `provenance_sha256`).
- **Cross-harness adapters & container (`pedacito/leaderboard.py`, `bench_container/`)**: `--import-harness` adapts `aider`, `opencode`, `claude-code`, and `generic` JSON runs; `--table` renders a cross-harness Markdown comparison table offline; `bench_container/` provides an optional reproducible Docker runner.

### Persistent Prefix KV Cache, Speculative Decoding & Flag Advisor (WP-7003)

- **Persistent prefix KV cache (`pedacito/kv_persist.py`, `pedacito/llm/client.py`)**: opt-in (`kv_cache_persist = false` by default) save/restore over llama.cpp's slot API (`POST /slots/{id}?action=save|restore`) keyed by the SHA-256 of the stable `messages[0:2]` prefix (`<sha256[:16]>.bin`, pure hex, zero path traversal), time-boxed (≤ 5 s) and best-effort.
- **Speculative decoding, prefix-affinity routing & server flag advisor (`pedacito/inference_opt.py`)**: opt-in `draft_model` / `draft_profile` and `prefix_affinity_routing` settings; `check_speculative_fit` validates target + draft + KV VRAM fit; `record_speculative_acceptance` emits `speculative_telemetry` events from llama.cpp `draft_n` / `draft_n_accepted` timings; `select_prefix_affinity_server` prefers warm servers holding a matching prefix; `advise_server_flags` (`pedacito profile --advise`) recommends `-ngl`, `-ctk`/`-ctv`, `-fa`, and `--n-cpu-moe` offline, abstaining when VRAM is unknown.

### Linux Desktop Packaging & Qt/GTK Hardening (WP-7004)

- **Linux `pedacito[desktop]` extras (`pyproject.toml`, `pedacito/deps.py`, `pedacito/gui/desktop.py`)**: adds `pywebview[qt]>=5.0` on Linux for `desktop`, plus explicit `desktop-qt` and `desktop-gtk` extras, a Linux WebView preflight probe with actionable install/system-site-packages diagnostics, and Qt/GTK context-menu hardening with automatic fallback to the browser GUI.

### Live Settings Calibration Sync, Calibrate Multiple & `inkling` Defaults (WP-7005)

- **Live GUI calibration sync & multi-profile picker (`pedacito/gui/jobs.py`, `pedacito/gui/server.py`, `pedacito/gui/static/settings.js`)**: live status/progress updates while calibrating in Settings and a **Calibrate Multiple** picker for selecting specific local profiles, with full 7-locale UI parity.
- **`inkling` model family defaults (`pedacito/arch_defaults.py`)**: adds `inkling` (`inkling`, `inklingmoe`, `inkling2`) sampling/context presets and GGUF architecture mappings.

### How/Help Hosted Model Synthesis & Layout Fixes (WP-7006)

- **Hosted `pedacito how` synthesis & GUI layout (`pedacito/how.py`, `pedacito/gui/static/app.css`, `app.js`)**: skips local `/models` HTTP preflight for hosted/native-transport providers (preventing spurious failures with Gemini/Anthropic/OpenAI Responses), normalizes `models/` prefixes, fixes `#howPane` / `#composer` flex sizing, and adds a `clearHow()` thread guard.

### Permission-Gated Read-Only External Path Access (WP-7007)

- **`CAT_EXTERNAL_READ` & `allowed_read_roots` (`pedacito/security.py`, `pedacito/tools.py`, `pedacito/config/schema.py`)**: supports explicit read-only `read`, `find`, and `grep` access outside the project root when authorized via trusted `allowed_read_roots` (`EXEC_FIELDS`) or the GUI/TUI/RPC Permission Broker (`Allow for This Run` or per-project user-state `Always Allow` in `external_read_roots.json`), while keeping writes/edits/codemods strictly project-confined, refusing broad roots (`/`, drive/UNC roots, home dir), and enforcing `is_sensitive_path` and `realpath()` symlink containment.

### Final Release Gate, Optimization & Hygiene (WP-7008)

- **Zero core bloat & release verification (`tests/test_v070_release_gate.py`, `pedacito/llm/client.py`)**: verified `pyproject.toml` core dependencies remain strictly the 5 base packages with zero ML/WebView cold-import leakage, aligned `_no_system_role` folding before `_slot_cache_restore`, added deterministic warm-start KV-cache TTFT and speculative-acceptance gate tests, and verified `quality_gate.py --all`, `ruff`, i18n/a11y/docs integrity, and the full test suite.
- **Version**: `pyproject.toml` and `pedacito/__init__.py` bumped to `0.7.0`.

## v0.6.0 — 2026-12-01

Release shipping the **v0.6.0** index, workspace, agent-orchestration, editor, telemetry, team-policy, localization and accessibility work together. Each part is opt-in or additive, and existing commands and config keys keep their behaviour.

### SQLite FTS5 Index Store & Incremental Watcher (WP-6001)

- **SQLite WAL + FTS5 index (`pedacito/index_store.py`, `pedacito/index.py`)**: the project index is written to `.pedacito/index.db` (SQLite WAL with an FTS5 full-text index over chunks), which is the store for full-text queries.
- **Incremental AST watcher (`pedacito/watcher.py`, `pedacito/index_watcher.py`)**: changed files are re-indexed one at a time, so an edit to one file no longer triggers a full rebuild.
- **Scale benchmark (`scripts/bench_index_scale.py`)**: `--files N --json` measures the cold build, incremental single-file reindex, FTS5 query p50/p95 and peak RSS for large projects.

### Multi-Repo & Monorepo Workspaces (WP-6002)

- **`pedacito workspace init|list|status|index` (`pedacito/workspace.py`, `pedacito/workspace_overlay.py`)**: in-tree members are auto-discovered from `pyproject.toml`, `package.json` workspaces, `Cargo.toml` `[workspace]` and `go.work`. Each root is indexed separately, and `--root`, `--json` and `--force` are supported.
- **External roots (`.pedacito/workspace.toml`, `workspace_roots`)**: sibling repositories are mounted only from a trusted manifest (`pedacito trust`) or the user config. Untrusted manifests cannot mount out-of-tree directories.
- **Cross-repo symbols and imports**: resolved through repo-qualified `alias::rel` keys. Per-package policies can only narrow the workspace policy.

### Declarative Personas & Resumable Workflow DAGs (WP-6003)

- **Agent personas (`pedacito/personas.py`)**: Markdown personas in `.pedacito/agents/NAME.md`, the user agents directory, or bundled (`planner`, `builder`, `reviewer`, `tester`, `documenter`). `--persona NAME` applies one to `ask` and `chat`. A persona can only narrow `permission_mode`, `approval_policy`, tools and budgets.
- **Workflow DAG engine (`pedacito/workflow_dag.py`)**: `pedacito workflow list [--personas]|validate|run|resume|status`. Specs in `.pedacito/workflows/*.toml` or a pure-stdlib YAML subset are inert and are never evaluated or imported. Each node is checkpointed atomically, so `resume` skips finished nodes. One cost and time budget covers the run. Mutating nodes in workspace-write or danger mode, with `approval_policy = "never"` or `sandbox_strict`, are refused unless an OS sandbox is active (D14).

### Thin Editor Extensions, ACP Registry & Scrubbed OpenTelemetry (WP-6004a)

- **ACP tree and diff extensions (`pedacito/acp.py`)**: `pedacito acp` JSON-RPC 2.0 gains tree and diff extensions for editor clients.
- **Thin VS Code and Zed wrappers (`extensions/vscode`, `extensions/zed`)**: TypeScript wrappers over `pedacito acp`. The extensions are not part of the Python wheel, and `pip install pedacito` remains pure Python with no Node.js dependency.
- **ACP registry entry (`extensions/acp-registry/pedacito.json`)**.
- **Opt-in scrubbed OpenTelemetry (`pedacito/otel.py`)**: asynchronous OTLP/HTTP JSON traces through a bounded queue, best effort and never blocking the agent loop. Off by default. New settings: `otel_enabled`, `otel_endpoint` (credentials in the URL are refused), `otel_headers_env` (the name of an environment variable, never a stored token) and `otel_include_prompts` (off by default; prompt text is still scrubbed). These settings are trust-gated in project configs.
- **Managed team policy (`pedacito/team_policy.py`)**: an administrator-controlled file (`PEDACITO_MANAGED_POLICY` override, `%PROGRAMDATA%\pedacito\managed_policy.toml` on Windows, `/etc/pedacito/managed_policy.toml` elsewhere) is an immutable upper bound. Project, workspace and persona policy can only narrow it. Pedacito never writes it, and it is capped at 1 MB.
- **Shared model packs (`pedacito/model_packs.py`)**: `pedacito models pack export|import|list` with `--pack-profile`, `--out`, `--apply` and `--json`. Exports strip credentials and secret-like keys. Imports are a dry run unless `--apply` is given, and raw secret material is refused.

### Community UI Locales, High-Contrast Themes & Screen-Reader TUI (WP-6004b)

- **Community interface locales**: FR, DE, PT-BR, JA and ZH catalogs in `pedacito/locales/`, alongside EN and ES. Every catalog has the same key set and `{placeholder}` names as English. Region tags such as `pt_BR` and `zh-CN` normalise. Full Markdown docs remain EN and ES only (`i18n.DOC_LANGUAGES`).
- **High-contrast themes (`pedacito/themes.py`)**: `high_contrast_dark` and `high_contrast_light` meet WCAG AAA (7:1) text contrast on every surface, with matching GUI CSS.
- **Screen-reader TUI**: `pedacito tui --screen-reader`, `ACCESSIBLE=1` or `PEDACITO_SCREEN_READER=1`, or the `screen_reader_mode` setting. Output is linear and frame-free, with no ANSI colour, cp1252-safe, and tagged `[STATUS]`, `[TOOL]`, `[DIFF]`, `[PERMISSION]`, `[ERROR]` and `[ANSWER]`. `/a11y on|off|status` toggles it inside a running session.

### Documentation, How-Index & Release

- **EN/ES documentation parity**: `README`, `QUICKSTART`, `docs/ARCHITECTURE.md`, `docs/CONFIG.md`, `docs/USAGE.md`, `docs/SECURITY.md` and `docs/CONTRIBUTING.md` (and their `docs/es/` mirrors) cover every v0.6.0 command, setting and trust boundary.
- **Built-in `how` cards and topics**: `pedacito/how_index.py` covers `models pack`, `--screen-reader` and `/a11y`, `workspace`, `workflow`, `--persona`, OpenTelemetry, the managed team policy, model packs, high-contrast themes and community locales.
- **Version**: `pyproject.toml` and `pedacito/__init__.py` are bumped to `0.6.0`.

## v0.5.4 — 2026-11-30

Consolidated release shipping the **v0.5.3** Auto-loop verification reliability, Windows sandbox diagnostics and shareable Debug Report work together with all **v0.5.4** session search & retention, worktree lifecycle, GPU lease telemetry, prompt queue and multi-session GUI/TUI features. v0.5.3 and v0.5.4 were released together on the same day as v0.5.4.

### v0.5.3: Auto-Loop Verification Reliability & Windows Sandbox Fixes

- **Windows sandbox spawn error propagation & deadline clamping (`pedacito/proc.py`, `pedacito/sandbox_win.py`)**: `_run_windows_sandboxed()` now preserves and returns `_err` from `sandbox_win._run_nt()` when `_spawn_child()` fails (`stopped == "error"`), and `CreateProcessAsUserW` `winerror 2` failures name the missing executable or Windows shell builtin (`echo`/`dir`) instead of returning empty output. `proc.run()` now clamps run deadlines before Windows sandbox dispatch.
- **Task-scoped verification inference (`pedacito/loop/verify.py`, `pedacito/loop/orchestrator.py`)**: `_infer_task_checks()` strips carried-over `CONTEXT FROM PRIOR INVESTIGATION`, `### FAILED LIVE TEST:`, `### RETRY --`, `EVIDENCE:`, and `[INTERFACE CONTRACTS]` blocks before matching test/DOM triggers, and `_run_ladder()` restores inferred `verify_tests` / `verify_dom` flags in a `finally` block after every task.
- **Capability-aware evidence hints & planner visual-tool gating (`pedacito/loop/orchestrator.py`, `pedacito/loop/planner.py`)**: `_evidence_hint(task, cfg)` references only tools enabled in `tools.schema_action_names(tools.schema_for(cfg))` (never promising `browser` or `screenshot` when disabled). `planner.generate_tasks()` instructs the planner not to emit visual/browser-observation tasks when `allow_browser` and `allow_screenshots` are both `False`, even when `allow_shell=True`.
- **Post-edit evidence gate & environment-blocker retirement (`pedacito/loop/orchestrator.py`)**: Post-edit verification evidence misses now route through `procedural_rerun()` before `offer_remediation()`, retry notes name only enabled tools, and environment/tooling blockers (disabled visual/live tools, missing runtime binaries such as `winerror 2` or `command not found`) retire cleanly as unverified with a redacted `verification_retired` event instead of burning repair rounds or aborting downstream auto tasks.
- **Long-run GUI & PyWebView anti-lockup fixes (`pedacito/gui/static/app.js`, `views/chat.js`, `core.py`, `server.py`)**: Coalesced `emit()` and `LiveStreamDrawer` auto-scroll to `requestAnimationFrame`, capped displayed `live_reasoning`/`live_content` to `32 KB`, added single-flight deduplication and `?lite=1` polling on `refreshState()` / `GET /api/state` (preventing HTTP/1.1 connection-pool saturation during high-throughput Auto runs), batched `Term.write()` with `DocumentFragment` + `64 KB` `reset()` cap, memoized `FoldMsg` line counts, and added a 5-second TTL cache for disk-backed status extras.

### v0.5.3: Standardized Shareable Debug Report (`pdc debug-report` & GUI Modal)

- **Deterministic diagnostic collector & multi-layer redactor (`pedacito/autopsy.py`)**: Collects bounded `.pedacito/` state (`log.txt`, `PLAN.md`, sessions, `prompt_reports`, `tool_stats.json`, `micro_facts.json`, typed autopsy, active capability flags, and an offline argv-only toolchain probe) through `security.resolve_safe_path()` and scrubs API keys/tokens (`safety.redact`), HTTP auth headers (`Authorization`, `x-api-key`, `Cookie`), local usernames/home paths (`<HOME>`, `<USER>`), and residual findings (`security.scan_text_for_secrets`).
- **4B-model-safe standardized rubric & CLI (`pdc debug-report`)**: Single schema-constrained diagnosis pass (`DEBUG_DIAGNOSIS_SCHEMA`) classifying findings into four fixed categories (`Environment Blocker`, `Capability/Config Mismatch`, `Harness Bug`, `Project Code Defect`) with exact packet citations (`unverified` when absent), rendering a fixed 5-section GitHub/email-ready Markdown report with clean offline fallback (`--no-model` or when no model is loaded).
- **GUI Debug Report modal — strictly manual share (`pedacito/gui/server.py`, `app.js`, `views/plan.js`)**: Added `POST /api/debug-report`, **Project ▾ → Debug Report…**, **Why did this fail?** shortcut, and Run Report finish-card button with XSS-safe `textContent` preview, **Copy Markdown**, and local Blob **Save .md** download (zero auto-send, zero telemetry, zero GitHub API calls), with full EN/ES i18n and documentation parity.

### v0.5.4: Session Search, Retention & `@session:<id>` Reuse

- **SQLite FTS5 SessionStore v2 (`pedacito/session_store.py`)**: `SessionStore` moves to schema version 2 with metadata columns (title, git branch, PR reference, pinned and archived flags, last activity) and a `turns_fts` FTS5 index over redacted turn content and titles (WP-5401).
- **`pdc sessions` search and management**: `list` (default), `search` (also `-q`/`--search`), `rename`, `pin`, `unpin`, `archive`, `unarchive`, with `--scope repo|worktrees|all`, `--branch`, `--from-pr`, `--archived`, `--pinned`, `--limit` and `--json`. The rich session picker is shared by the CLI and the API (WP-5401, WP-5405a).
- **Session retention (`pdc sessions gc`)**: `SessionStore.gc()` archives stale unpinned sessions, compacts bulky old `tool` output to a receipt, and prunes `.pedacito/scratch/*.log`. Pinned sessions and `summary`, `user` and `assistant` turns are never touched. It is controlled by the new `session_auto_archive_days` (default `30`), `session_tool_output_gc_days` (default `14`) and `scratch_max_age_days` (default `7`) keys, with `0` disabling each rule, and supports `--dry-run`, `--archive-days`, `--tool-days` and `--scratch-days` (WP-5405a).
- **`@session:<id>` summaries and `/context import <id>` (KV-cache-safe)**: `SessionStore.distill_summary()` returns a bounded, redacted summary and decision block for a closed session. It reads no `tool` turns, so imports cannot blow the prompt budget or the KV-cache prefix. Available in the TUI as `/context import <id>` and in prompts as `@session:<id>` (WP-5405a, WP-5404b-gui, WP-5404b-tui).
- **Worktree lifecycle (`pedacito/worktree.py`)**: `diff`, `merge`, `cherry-pick` and safe `delete` for session worktrees. Merge and cherry-pick refuse a dirty main checkout and a diff that holds secrets (`--allow-secrets` overrides after review), abort and restore the main checkout on conflict, and support `--target-branch`, `--delete-after`, `--keep-branch` and `--force` (WP-5404a).
- **Cross-process orphan pruning (`pdc sessions prune-worktrees`)**: Worktrees record their owning PID in `owner.pid` atomically. Pruning removes a worktree only when its owner is provably dead (`is_pid_alive`), it is contained under `.pedacito/worktrees/`, and it has no uncommitted changes. `--dry-run` and `--force` are supported (WP-5404a, WP-5404b-cli).
- **Worktree commands in every surface**: `pdc sessions worktree diff|merge|cherry-pick|delete NAME`, the TUI `/worktree list|diff|merge|cherry-pick|delete|prune`, and GUI worktree routes with a **Worktrees** list in the Agents view (**Diff**, **Merge / Cherry-Pick**, **Delete**, **Prune orphaned**) (WP-5404b-cli, WP-5404b-tui, WP-5404b-gui).
- **GPU lease wait telemetry (`pedacito/leases.py`)**: `ModelLeaseManager` records wait state (`wait_state()` / `LeaseWaitInfo`) and emits `lease_waiting` events. The GUI and TUI show a lease wait banner while a session is queued, and it clears when the lease is granted. The telemetry changes no lease decision (WP-5403a, WP-5403c).
- **Per-session model and profile override**: A GUI tab can run on its own model or profile with one click, without changing the saved config or other tabs (WP-5403c).
- **Busy-session prompt queue (`pedacito/daemon.py`)**: `GET`/`POST /v1/sessions/<id>/queue` enqueue, edit, cancel and clear follow-up prompts (bounded at 20 per session), and they drain in order when the session settles. The GUI **Prompt queue** drawer and the TUI `/queue add|list|edit|cancel|clear` use the same routes. Queue events are redacted (WP-5403b, WP-5403c).
- **Persistent GUI session tabs & sidebar (`pedacito/gui/core.py`, `server.py`, `app.js`)**: Each tab routes to its own session over per-session HTTP/SSE routes, so a long run in one tab does not block another. Tabs and a **Sessions** sidebar with search persist across reloads, and tabs show attention badges when a background session finishes or needs a decision (WP-5402).
- **TUI `Ctrl+K` fuzzy session switcher (`pedacito/tui/session.py`)**: `Ctrl+K` opens a fuzzy session switcher. It replaces the old kill-to-end-of-line binding. `Ctrl+L` still forces a full repaint (WP-5402).
- **Documentation and i18n parity**: `docs/USAGE.md`, `docs/CONFIG.md`, `docs/ARCHITECTURE.md` and `docs/SECURITY.md` (and their `docs/es/` mirrors), `README.md`, `README.es.md`, `pedacito/how_index.py` cards and topics, and the EN/ES locale catalogs cover every v0.5.4 command, key and GUI string.

## v0.5.2 — 2026-11-29

Consolidated release shipping the **v0.5.0** modular core & performance pass, the **v0.5.1** session/planning/blackboard/reliability foundation, and all **v0.5.2** SDK, CI workflow, MCP 2.0, web search, taint, registry, artifact, desktop, remote PWA, adaptation, and scorecard features together.

### Core Modularity, Lazy-Loading & Runtime Performance (v0.5.0)

- **Core module decomposition behind 100% compatible shims**:
  - `pedacito/config/` (`paths`, `schema`, `endpoints`, `budgets`, `loader`, `templates`)
  - `pedacito/llm/` (`errors`, `tokens`, `streaming`, `caching`, `routing`, `client`)
  - `pedacito/loop/` (`types`, `context`, `gather`, `answer`, `repair`, `verify`, `planner`, `agent_core`, `orchestrator`) + thin `pedacito/agent.py` shim
  - `pedacito/cli/` (`common`, `formatters`, `parser`, `cmd_run`, `cmd_models`, `cmd_state`, `cmd_ops`, `cmd_tools`, `dispatch`)
  - `pedacito/tui/` (`common`, `input`, `diff`, `render`, `commands`, `session`) and native ES module GUI views (`pedacito/gui/static/views/{chat,plan,review,agents}.js`) with zero build step and zero Node.js.
- **Strict lazy-loading & hot-path optimization**: Deferred `tree_sitter`, `requests`, `playwright`, `Pillow`, `keyring`, and `pywebview` imports; single-pass streaming hash+copy checkpoints; single-read code indexing; stat-keyed caching for `/api/state`; dead-code and allowlist sweeps (`scripts/quality_gate.py`, `perf_budget.json`).

### SessionStore, Plan Mode, Goal Loop, Blackboard & Multi-Language Gates (v0.5.1)

- **Persistent `SessionStore` (`pedacito/session_store.py`)**: SQLite-backed session history, turn lineages, branch forking, resume, and tree rendering.
- **Structured Plan Mode & `context_manager`**: Interactive `pdc plan`, `/plan`, and GUI Plan pane; `context_manager` folding and token budgeting; concurrent read batching in the interleaved loop; continuous `goal_loop` (`pdc goal --json`).
- **Auto-classified approvals & daemon blackboard**: `auto-classified` accepts `python -m <runner>` (`pytest`, `unittest`, `ruff`, `mypy`, `pyflakes`, `flake8`); daemon blackboard pub/sub messages and advisory file locks (`pedacito/blackboard.py`); `--channels` signed permission relay (`pedacito/channels.py`); multi-language deterministic verification gates (`pedacito/lang_gates.py` for Python, TS/JS, Rust, Go); Windows sandbox `--basetemp` isolation and `new` post-build `diagnose` gate.

### Python/JS SDKs, Conformance, CI Workflows & Post-PR Watcher (v0.5.2)

- **Python & external JS/TS SDKs**: `pedacito.sdk` provides `PedacitoClient` (sync) and `AsyncPedacitoClient` (asyncio) over `pedacito rpc` (`shell=False`, argv-only); external `sdks/js/` provides a zero-dependency ESM client for Node 18+. Unified `PROTOCOL_VERSION = "0.5.2"` across `rpc.py` and `daemon.py` with additive `sdk_conformance` capability and shared `tests/fixtures/rpc_conformance_v052.json`.
- **CI workflows & `pdc pr --watch`**: `pdc issue`, `pdc review`, `pdc fix-ci`, `pdc pr --watch`, and pinned GitHub Actions / GitLab CI templates (`docs/ci/`). `pr --watch` stages fixes in isolated git worktrees inside the OS sandbox and writes redacted proposals to `.pedacito/pr_watch/` — never running `git push` or `git push --force`.

### MCP 2.0, Pluggable Web Search & Taint Quarantine (v0.5.2)

- **MCP 2.0 (`pedacito/mcp.py`, `pedacito/mcp_oauth.py`, `pedacito/mcp_server.py`)**: Bumped MCP protocol to `"2025-03-26"` (backward-compatible with `"2024-11-05"`), added OAuth 2.1 + PKCE with keyring refresh (`pdc mcp login|logout|status|restart`), deferred `tool_search` preserving the `<=4` active-tool budget, tool risk annotations (`low`/`medium`/`high`), opt-in sampling/elicitation handlers (denied by default), unified legacy/named cleanup helpers, and `pdc mcp serve` read-only stdio server.
- **Pluggable web search (`pedacito/websearch.py`) & taint quarantine (`pedacito/taint.py`)**: SSRF-pinned providers (`searxng`, `brave`, `tavily`, `exa`, `google`, `deepseek`, `ddg` fallback) with domain allow/deny filters and numbered citations; `taint_mode` (`off`/`warn`/`strict`) quarantines mutating capabilities after untrusted external content or prompt-injection detection.

### Static Plugin Registry & Interactive Review Artifacts (v0.5.2)

- **Static plugin registry (`pedacito/registry.py`)**: `pdc pkg search` and `pdc pkg registry list|add|remove|sync` over local, git, or SSRF-pinned HTTPS indexes with mandatory tree SHA-256 verification and `audit_package` capability checks (`package_registries` in `EXEC_FIELDS`).
- **Interactive review artifacts (`pedacito/artifacts.py`)**: Deterministic SVG/HTML generators (`build_diff_heatmap`, `build_coverage_visual`), sanitization (`sanitize_artifact`), opaque-origin sandboxed iframe rendering (`PREVIEW_CSP` without `allow-same-origin`) in the GUI Review pane, and `pdc export --include-artifacts`.

### Standalone Desktop Shell, Secure Remote Workspace & Mobile PWA (v0.5.2)

- **Optional `pywebview` desktop shell (`pedacito/gui/desktop.py`)**: Added `desktop = ["pywebview>=5.0"]` extra with strictly lazy `webview` import (zero core startup overhead), native file/folder pickers, drag-and-drop path validation, pop-out windows, `--browser` / `--desktop` CLI flags, and automatic fallback to browser GUI.
- **Secure remote workspace (`pedacito/remote_server.py`, `pedacito/remote_connect.py`, `manifest.webmanifest`, `sw.js`)**: `pdc serve --host <addr> --allow-remote` enforces TLS (or explicit `--insecure-lan-http`), single-use 8-char device pairing, short-lived HMAC-signed bearer tokens with bounded revocation pruning, `X-Pedacito-CSRF`, bounded per-IP token-bucket rate limiting, read-only review default, and `--channels` permission approval; `pdc connect user@host:/project` establishes an argv-only SSH tunnel; mobile PWA caches only static shell assets (never API responses, previews, or tokens).

### Model Adaptation & Stratified Multi-Language Scorecard (v0.5.2)

- **Model adaptation & eval-gated optimizer (`pedacito/adaptation.py`)**: `pdc tune --from-traces` analyzes redacted `.pedacito/trajectories/` logs and proposes human-readable unified diffs strictly for `.md`/`.txt` skill or prompt files (never mutating `.py` code), gated by a dev + statistical holdout guard (`--min-delta`) and explicit `--apply`; `pedacito/skills.py` adds capability-tier `tiers:` filtering.
- **Stratified multi-language scorecard (`pedacito/scorecard.py`)**: `pdc bench --scorecard` and `pdc scorecard render` emit and format deterministic `scorecard.json` reports across `4b-9b`, `24b-32b-moe`, and `hosted-frontier` tiers on Python, TypeScript/JS, Rust, and Go.

## v0.4.2 — 2026-11-28

v0.4.1 was never released. Its engine, reliability, tooling and eval work ships in
v0.4.2 together with the operator UX, package system and continuous quality gates below.

### Engine, Reliability, Tooling & Eval Foundation (originally developed for v0.4.1)

- **Structured edit mode.** `edit_mode = "structured"` applies structured edits.
  The default stays `legacy`.
- **Deterministic codemods (`pdc codemod`).** Thirteen recipes with a `list`,
  `preview` and all-or-nothing atomic `apply`. Package codemods stay inert unless
  `allow_package_codemods` is set and the package manifest is trusted.
- **Autofix ladder (`autofix_enabled`).** Opt-in deterministic fixes, such as
  `ruff check --fix`, run before the model is asked to repair a finding.
- **Offline environment resolver (`env_resolve`).** Finds the project's Python
  environment, tool executables and dependency roots without network access.
- **Offline API oracle (`api` action).** Checks calls against installed package
  surfaces offline. Execution-based checks stay behind `api_oracle_exec`.
- **Opt-in LSP diagnostics gate (`lsp_diagnostics_gate`).** Compares language-server
  diagnostics before and after an edit. It needs `allow_lsp`.
- **Prompt budget inspector.** `pdc prompt --explain` and `--compare` report section
  order, token counts, hashes and kept/pruned state. Reports never store prompt text.
- **Deterministic autopsy (`pdc autopsy`).** Classifies a finished run from its typed
  events. Pedacito never guesses from free text.
- **Tool inspector.** `pdc tools`, `/tools`, and `--allow-tool NAME`, which restores
  one action that dynamic pruning removed, for a single task.
- **Plan validation and impact.** `pdc plan --check --impact` validates a plan and
  reports the files it would touch.
- **Flaky-test classifier and quarantine.** Failing tests are classified, and flaky
  ones can be quarantined in `.pedacito/flakes.json`.
- **End-to-end `RunBudget`.** Deadline and cost reservations span the whole run, with
  retry and stream-safety guards.
- **Shadow test isolation and checkpoint GC.** Shadow tests run in isolation, and
  `checkpoint_quota_mb` caps the bytes held by the three checkpoint stores.
- **Provider registry and capability probing.** More than 20 hosted and 5 local
  providers. Capability probing is opt-in.
- **Eval v2 scorecards.** `pdc bench compare` checks scorecards, with `--tolerance`
  and `--strict` for CI.
- **QA fixes.**
  - Version metadata: the package, `pyproject.toml` and `pdc --version` report the
    current release.
  - Plan dependency cycles: a cycle finding names every task in the cycle, including
    all members of a strongly connected component.
  - Scorecard tolerance: `pedacito bench compare` accepts `--tolerance` and `--strict`.
  - API oracle: a dotted attribute such as `requests.get` resolves to its root
    package, `requests`.

### Operator UX, Lean Prompting, Packages & Continuous Quality Gates (v0.4.2)

- **Lean prompting.** `prompt_profile = "lean"` (default `standard`) sends a smaller
  system prompt and tool schema. `idle_compact_seconds` compacts an idle session's
  context.
- **Continuous quality gate.** `python scripts/quality_gate.py --all` runs the
  dead-code reachability sweep, the performance budgets in `perf_budget.json` and the
  prompt-bloat guards. CI runs it on every change.
- **Agent View.** `pdc agents` and `pdc sessions` list live sessions, and the GUI
  Agent View shows the same list.
- **Background runs.** `--background` runs a task in its own worktree.
  `max_parallel_sessions` (1 to 16, default 3) caps how many run at once.
- **Task-scoped async command jobs.** Long shell commands run as jobs owned by one
  task and report back when they finish.
- **Notifications.** `notify.py` sends desktop, bell, GUI and webhook notifications.
  Every message is redacted.
- **Local cron scheduler (`pdc schedule`).** `list`, `add`, `remove`, `run-once` and
  `start` manage a per-user `schedules.json` (atomic writes) with a pure-Python
  5-field cron matcher. There is no OS-level cron, systemd or Task Scheduler
  registration.
- **Debounced file watcher (`pdc watch`).** An `os.scandir` mtime and size snapshotter
  skips `.git/`, `.pedacito/`, `node_modules/`, `.venv/`, sensitive files and symlinks
  or junctions. The debounce is configurable and `--once` is deterministic.
- **Shared execution guard.** Every scheduled or watched run enforces a cross-process
  project lock, the D14 unattended sandbox gate (`SandboxRefused` when no backend is
  active), worktree isolation in git repositories, a `RunBudget` cost and time cap,
  `safety.redact` on logs and notifications, and `notify.dispatch`.
- **Scheduler and watch settings.** `schedules` and `watch_rules` are execution
  settings, gated by trust. A project's own `.pedacito.toml` cannot set them until
  `pedacito trust` is run.
- **Guided setup (`pdc setup`).** A guided wizard. `pdc models pull` and
  `pdc models serve` need explicit consent. `pdc deps` (`deps.py`) shows and installs
  optional extras after confirmation.
- **Default projects folder.** `default_projects_dir` sets where `pdc new NAME`, the
  TUI `/new` and the GUI folder browser create projects.
- **GUI calibration.** A **Re-calibrate Stale Only** button and compact profile-card
  chips (fresh, stale, uncalibrated, tok/s, edit-clean %).
- **Air-gapped bundle.** `pdc bundle` writes an offline bundle, and `pdc setup --offline`
  installs from it.
- **Package System v1.** `pdc pkg` installs and manages packages with a lockfile and a
  capability audit. `pdc trust --package` pins a manifest. Custom commands accept
  `$ARGUMENTS` and `@file`, `/reload` reloads them, and four starter packs ship in the
  box.
- **Importers.** `pdc import` is a dry-run importer for Claude, OpenCode, Pi and Cursor
  configuration.
- **Nested instructions.** Path-scoped `AGENTS.md`, `CLAUDE.md` and `GEMINI.md` apply
  to the files beneath them.
- **Export, context, history and recipes.** `pdc export --format html|md|json` writes a
  redacted export. `pdc context`, `pdc history` and `pdc recipe` are new.
- **Diagnostics and safe mode.** `pdc doctor --bundle` writes a redacted diagnostic ZIP.
  The global `pdc --safe-mode` forces plan permissions and disables shell, writes, MCP,
  web, hooks, skills and project instructions.
- **Red-team and artifact audit.** `pdc redteam` runs a deterministic CI suite.
  `pdc artifacts audit` checks the release artifacts.
- **Supply chain.** A CycloneDX SBOM, a Sigstore and SLSA release workflow, SPDX
  packaging metadata, and full local Windows test hygiene.
- **Maintenance.** Unreferenced legacy helpers are removed and the dead-code allowlist
  is trimmed to entries that still need it. Cold import stays well inside its budget.

## v0.4.0 — 2026-11-26

### Session Foundation, Isolation Contract, Sandbox, Daemon and Parallel Subagents

- **Session isolation (D1–D15).** Every session owns a `SessionContext` with its own
  config clone, index, client, event bus, permission broker, budget ledger, policy,
  review queue, resource registry, run telemetry and tool caches. Context propagates
  through `use_session`, `spawn_thread_with_context` and `ContextThreadPoolExecutor`,
  so concurrent sessions in one process share no runtime state. The v0.4.0 acceptance
  gates (`tests/test_v040_acceptance_gates.py`) prove it end to end: sessions never see
  each other's events, prompts or decisions.
- **Model leases.** `ModelLeaseManager` queues a second local model behind an active
  lease rather than evicting it. `exclusive` leases (calibration) drain active work
  first and never preempt it. Hosted endpoints bypass the pool.
- **Project state safety.** `ProjectLockManager` refuses a second writer with
  `ProjectBusy`. `atomic_update_json` loses no concurrent updates. `reset` and `prune`
  refuse while a session or daemon session is active.
- **Write-ahead task journal.** `TaskJournal` records every task step durably. After a
  crash, `find_incomplete_tasks` and `rollback_incomplete_task` recover the work, and a
  stale `run.lock` is taken over.
- **Worktree safety.** A dirty tree is refused by default, or carried over or stashed
  with `dirty_policy`. A failed creation or a cancelled session leaves no stale worktree.
- **Policy engine.** `PolicyEngine` resolves each capability against `permission_mode`
  (`plan`, `ask`, `accept-edits`, `workspace-write`, `danger`) and `approval_policy`
  (`ask`, `never`, `auto-safe`). A project's `.pedacito/policy.toml` applies only when
  the project is trusted, and it can only narrow. A subagent's `child_policy()` only
  intersects with its parent.
- **Windows OS sandbox (`win_restricted`).** Commands run inside a Job Object with a
  restricted Low-integrity token. Backend probing reports `unavailable` honestly. The
  unattended hard gate (D14) refuses unattended `workspace-write`, `danger`, background
  and `never`-approval runs that have no active sandbox, with `SandboxRefused`.
- **Sensitive-artifact hygiene (D10).** `.env`, keys, certificates and credential files
  never reach checkpoints, ratchet snapshots, backups, dry-run mirrors or review pages.
  The two-phase and interleaved engines refuse the same writes. Embedded tokens are
  redacted in review HTML and rows.
- **Cancellation cascade (D13).** Cancelling a session stops its child processes, denies
  its prompts, releases its lease and tears down its own resources only.
- **Loopback daemon.** `pedacito daemon` runs a token-authenticated, loopback-only HTTP
  and SSE service. Each route is scoped to one session, with `/v1/sessions/<id>/events`
  replay, prompt, cancel, permission and review endpoints.
- **Bounded parallel subagents.** `subagent_max_parallel` (default 3) caps concurrent
  subagents. Each runs in its own context, and read-only roles are forced into `plan`.
- **Package manifest.** `pedacito-package.toml` declares an extension, skill, command set
  or model pack, with its kind, requested capabilities and minimum Pedacito version.
- **Protocol 0.4.0.** `rpc` and the daemon report protocol version `0.4.0`.
- **How index.** `pedacito how "permission mode"` and `pedacito how --lang es "política"`
  resolve to the permission and approval settings.

## v0.3.3 — 2026-11-25

### Guided Git, ACP Bridge, Rich TUI, and Hardened Local Networking

- **Guided git and pull requests** — `pedacito commit [--all] [-m MSG]` reviews
  the staged diff, drafts the message (or `--no-model` deterministically) and
  commits locally. `pedacito pr [--base] [--draft]` drafts the title and body and
  opens the pull request with `gh`. Both live in `pedacito/gitops.py`, use
  argv-only git calls, never push and never force-push. Every commit runs a
  secret pre-flight scan on the staged diff and refuses a match unless
  `--allow-secrets` is given. The TUI gets `/git`, and the GUI gets a Git drawer.
- **Agent Client Protocol bridge** — `pedacito acp [PROJECT]` is a JSON-RPC 2.0
  stdio bridge over the same warm engine as `pedacito rpc`. `initialize`,
  `session/new` (binds the project, optional profile and execution mode),
  `session/prompt` (text, `@file` and image blocks), `session/update` streaming,
  `session/request_permission` and `session/cancel` are supported. `@file`
  mentions go through the same path-containment check as every other read.
- **RPC hardening** — `pedacito rpc` accepts `params.question` on `explain`,
  keeps the caller's `id` next to `req_id` on streamed events, and adds
  `--events on|off` and `--describe`.
- **Core reliability** — pre-run divergent-tree checkpoints
  (`ensure_pre_run_checkpoint`), an `undo --force` guard, checkpoints for
  `rename --apply`, local-time checkpoint timestamps, and
  `restore --checkpoint` / `--snapshot cp_...`. Tree-sitter loads retry and fall
  back offline, and `pedacito parsers prefetch` warms the grammars for
  air-gapped work. CSS `/* ... */` stubs are valid.
- **`new` scaffolding** — `STARTER_PYPROJECT` ships `[tool.pytest.ini_options]
  pythonpath = ["."]`; `new --complex` defaults `verify_final`, and pytest exit 5
  (no tests collected) is handled as a scaffold result. `new --no-complex` (alias
  `--single`) turns off the automatic escalation to Complex scaffolding. The
  planner accepts fenced JSON and retries once.
- **Honest run semantics** — `--max-minutes` is a hard per-call timeout clamp;
  a partial batch is reported as partial; `--apply` with zero edits reports a
  failure; summary refresh has its own circuit breaker, so one failing summary
  cannot halt the rest.
- **CLI polish** — `pedacito diag` (alias of `diagnose`), `pedacito models
  --profile/--model`, absolute `pedacito image --out`, a Markdown-doc advisory
  after `rename`, and `"sandbox_effective"` in `ask --json`. `doctor` prompt-cache
  wording is corrected, and `profiles` reads LAN context with a fallback.
  `webcheck` flags empty files, CSS-comment problems and unlinked assets, and
  `map` includes `.css`.
- **Local, LAN and Tailscale endpoints** — one predicate, `_endpoint_is_local`,
  now serves config, llm, modelcard, servers, model_catalog and cli. It treats
  loopback, `.local`, RFC 1918, RFC 6598 CGNAT / Tailscale (`100.64.0.0/10`),
  link-local, IPv6 ULA (`fc00::/7`) and explicit local provider labels as local.
  A local model card without a calibrated temperature is marked stale for
  recalibration.
- **Small-model and sparse-MoE upgrades** (opt-in where noted):
  - `tool_mode = "plain"` is a plain-word gather format that calibrate A/B-tests
    against the grammar format.
  - `best_of` candidates are shadow-tested through `VirtualWorkspace`, and
    `profiles.recommend()` and `roles.py` prefer a cross-family `arch_family`.
  - `proactive_escalation = false` (opt-in) adds a two-path router: a zero-token
    structural complexity gate escalates hard tasks, and a boundary-fewshot Scout
    keeps well-defined single-file tasks local.
  - Sparse-MoE models get execution-direct prompting (`is_sparse_moe`).
  - The `interleaved` engine runs a bounded, deterministic verifier before it
    accepts `finish`.
  - Oversized tool observations are offloaded to `.pedacito/scratch/`. The model
    can read and grep those `*.log` files but cannot write to them.
- **GUI hardening** — the `Term.newLine()` null dereference on reload is fixed.
  Partial-hunk review (`accepted_hunks`) records hunk-level
  `added`/`removed`/`unaccepted` provenance. Thread cards keep their metadata,
  and `ReviewCard` is defensive. `/compact` produces a deterministic handoff.
  The layout is responsive on narrow viewports, client disconnects are quiet in
  `gui/server.py`, the Settings → Profiles rows truncate with an ellipsis and show
  score chips, and `domcheck` reports `ok (unchanged vs baseline)`.
- **Rich zero-dependency TUI** — edits render as inline syntax-highlighted
  unified diffs. Tool calls are collapsible one-line cards (`Ctrl+O`, `/expand`,
  `/collapse`). `@` opens a six-row fuzzy picker popup. SGR mouse zones cover
  `[EN|es]`, the sidebar tabs, tool cards and the scrollbar. `/status` is localized
  under `/lang es`, and a skipped test run reads
  `tests: skipped (needs allow_shell)`.
- **Localization** — `pedacito profiles` headers and the recommendations title are
  translated through `i18n` (`profiles.col.*`), and `en.json` and `es.json` keep
  identical key sets.
- **Captain Picard Mode & Active-Development Update Reminder** — `picard_mode`
  (default `false`, TUI `/picard [on|off]`, GUI Settings toggle) relabels primary
  submit, OK, Save, Apply, Run and Commit buttons to `"Make it so."` while keeping
  the semantic label in tooltips. `show_update_reminder` (default `true`) shows a
  concise 1-line active-development reminder on interactive TUI/chat exit (never in
  `--headless`, `--json`, `rpc`, `acp`, or non-TTY pipes) and a subtle dismissible
  notice in the GUI.
- **Telemetry** — a `creative_mode` telemetry event records creative runs.
- **`pedacito how` covers v0.3.3** — cards for `commit`, `pr`, `diag` and
  `parsers`, and topics for guided git, ACP, `parsers prefetch`, `tool_mode =
  "plain"`, `proactive_escalation`, the `.pedacito/scratch/` offload, the rich TUI
  (`Ctrl+O`, `/expand`, the `@` picker), Tailscale/CGNAT endpoints, and the
  PowerShell 5.1 `2>&1` stderr note.
- Version is `0.3.3` in `pyproject.toml` and `pedacito/__init__.py`.

## v0.3.2 — 2026-11-23

### Interleaved Execution, Native Providers, and Strata Onboarding

- **Execution engine (`execution_mode`)** — `two_phase` (the existing
  gather-then-answer loop, still the default), `interleaved` (one native
  tool-calling conversation: read, edit, run a scoped test, read the traceback,
  edit, verify; supports OpenAI `tool_calls`, Anthropic `tool_use`, JSON
  fallback, and Qwen3.5/3.8 / Strata XML `<tool_call><function=...>` blocks)
  and `auto` (interleaved for hosted APIs, local-MoE servers and calibrated
  large local models with native tool calls; two-phase for tiny, small and
  medium local models and for uncalibrated ones). Set it in config, per run
  with `--execution-mode {two_phase,interleaved,auto}` on `ask`, `new`, `auto`
  and `eval`, or live in the TUI with `/mode` (alias `/exec-mode`). The GUI
  shows it under Profiles → Reasoning & Execution Overrides.
- **Shadow workspace for interleaved runs** — `pedacito/workspace_overlay.py`
  (`VirtualWorkspace`) stages every edit in memory for dry runs and `--review`.
  Tests and linters run against a temporary mirror with the overlay applied, so
  the repository on disk is untouched until you apply. Applied writes are atomic
  and journalled, so a rollback restores the exact bytes. The loop itself is in
  `pedacito/interleaved.py`.
- **Native Gemini and OpenAI Responses transports** — `gemini_native` (default
  `true`) sends Google Gemini through the native `generateContent` API: thought
  parts, inline images, `thinkingConfig` and `cachedContent`. `openai_responses`
  (default `false`, or `provider = "openai-responses"`) uses `/v1/responses` for
  o3, o4 and GPT-5 reasoning models, keeping encrypted reasoning items and
  `previous_response_id` across tool loops.
- **Three-tier provider model list and pricing** — context windows and $/Mtok
  come from the provider's own `/models` metadata (tier 1), a 24-hour
  `models.dev` cache (tier 2, `pedacito/model_catalog.py`) and a built-in price
  table (tier 3). `auto_refresh_model_catalog` (default `true`) refreshes the
  cache quietly. `pedacito models refresh`, Add Hosted Provider → Refresh catalog
  and `POST /api/providers/refresh` force a refresh. Hosted rows show context and
  price columns.
- **Optional OS keychain** — `api_key = "keyring:<service>/<account>"` or
  `api_key_keyring = "<service>/<account>"` read the key from the system
  keychain once `pip install "pedacito[keyring]"` is installed
  (`pedacito/secrets_store.py`). Core installs have no keychain dependency.
- **Strata / Avalon onboarding** — the server list has a Strata / Avalon (Local
  MoE) preset at `http://127.0.0.1:8080/v1`. The scan has an API key field and
  reads `STRATA_API_KEY` (or `AVALON_API_KEY`) when it is left empty. A server
  that requires a key shows an **API key required** badge. Model listing works
  through the public `/health` endpoint when `/v1/models` answers 401. Lemonade
  and Strata can share one machine across GUI, TUI, and CLI: `auto_evict_servers`
  (default `true`) synchronously unloads the other server's unpinned model
  (`POST /v1/unload?wait=15` `{}` for Strata) and re-runs `auto_fit` on the freed
  VRAM before loading the target profile.
- **VRAM auto-detection & LAN-safe `auto_fit`** — Reset to Baseline and loopback
  Model Scanner imports auto-detect this machine's local GPU VRAM instead of
  hardcoding `8 GB`; `auto_fit` warns if loopback `vram_gb` is below the real
  local GPU, while LAN server profiles (`192.168.x.x` / `*.local`) ignore the
  client's `[universal] vram_gb` and trust the remote server's reported context
  unless the profile explicitly sets its own `vram_gb`.
- **Live GUI RAM/VRAM telemetry** — a new `/api/hardware` endpoint, a 3-second
  poll and an SSE `hardware` push keep the top-bar memory badge current. Server
  probes run in parallel, so one slow server cannot stall the badge. The badge
  shows totals only, with no per-process GPU attribution.
- **Collapsible Dual-GPU / Scout + Architect Pairing** — the pairing panel in
  Profiles is collapsed by default and its header shows Paired or Not
  configured. Saving writes `default_profile` and `scout_profile` in one
  comment-preserving edit, and a starter Scout profile can be created from it.

### Calibrated Temperatures, GGUF Architecture Detection, and Creative Mode

- **GGUF & runtime base-family detection** — calibration infers the underlying
  model family of custom fine-tunes (such as `DaisyRose-27B` → `qwen3.5`) from
  Ollama/LM Studio/llama-server metadata, local GGUF v2/v3 headers
  (`general.architecture` / `general.base_model.0.name`), or a 30-day cached
  anonymous HuggingFace Hub metadata fallback for LAN servers. LiquidAI
  (`lfm2.5-24b-a2b`, `lfm3`, `lfm`) and `starcoder` families are included,
  always-thinking warmup gets 512 tokens, `Calibrate All` skips individual
  failing profiles cleanly, and the GUI adds a Quick/Full calibration mode
  picker while preserving Strata's full `max_context`.
- **Architecture temperature override** — a calibrated local model card's
  architecture-library temperature replaces only default-level values, is shown
  directly in `pedacito config --check` and GUI Settings (Profiles & All
  settings), and still yields to an explicit per-profile, env, or CLI override.
- **`creative_temperature_delta` & moderate-window fit** — the Creative/design
  sway is relative to each answer baseline (+0.20 for tiny/small, +0.30
  otherwise, capped at 0.95 / 1.0 explicit). On moderate-context local models
  (e.g. 13k), `--creative` reclaims headroom from its 8,192-token reply boost
  before failing over-budget.
- **CLI & verification hardening** — `pedacito diagnose` accepts a positional
  project path, `models scan` normalizes localhost/127.0.0.1 URLs to prevent
  duplicate profiles, `ask --apply` exits non-zero when budget exhausts with
  failed edit blocks, and the placeholder gate catches single unfinished
  top-level `pass` / `...` stubs.

### Hunk-Level Review and Scoped Shell Allow-Rules

- **Hunk-level sign-off** — the Changes pane lists each change block in a file as
  **Hunk N** with an *accept this hunk only* checkbox. Accepting some hunks
  writes only those, and the SHA-256 stale-file check still covers the whole file.
- **`shell_allowlist_by_project`** — per-project shell allow-rules for `run`,
  keyed by absolute project root. **Allow '<pattern>' in this project** (GUI) and
  `p` (TUI) save one narrow rule for the current project only. Package installs,
  shells, never-allow executables (`rm`, `sudo`, `curl` and similar) and chained
  commands are never covered. Like `shell_allowlist`, a project file's rules
  apply only after `pedacito trust`.
- **Discovery auth** — per-origin auth is passed during discovery, idle status is
  parsed, and a 401 is surfaced when a model list loads instead of an empty list.

### Bilingual Parity and Documentation

- **EN / ES parity for every new surface** — each new string (CLI help, TUI `/mode`
  and `p`, GUI labels and tooltips, the hunk and pairing panels, the hosted
  catalog columns and the Strata auth hints) ships in `en.json` and `es.json`.
- **`pedacito how` covers v0.3.2** — a `models refresh` card, and topics for the
  hunk sign-off, project shell rules, Strata onboarding, the model catalog
  refresh, the hardware badge and the creative sway setting. The calibrated
  temperature rule and the native transports are in the existing topics.
- **Docs mirrors** — `docs/CONFIG.md`, `docs/USAGE.md`, `docs/INSTALLATION.md`,
  `docs/SECURITY.md`, `MODEL_GUIDE.md`, `QUICKSTART.md` and their Spanish mirrors
  describe the same behaviour, and each is covered by the link and config-field
  guards.

### Release Hygiene

- Version is `0.3.2` in `pyproject.toml` and `pedacito/__init__.py`.
- `RELEASE.md` describes the current procedure: release gates, the wheel bundle
  check, and the verification steps for the release.

## v0.3.1 — 2026-11-18

### Bilingual EN / ES, Multimodal Input, Native Anthropic Caching

- **Bilingual EN/ES** — GUI top-bar toggle, TUI `F3` / `/lang`, CLI `--lang es`
  / `PEDACITO_LANG`; `llm_reply_language` sets the model's reply language.
  Every guide, `how` card and locale has a Spanish edition (`docs/es/`,
  `*.es.md`), guarded by a locale/link/anchor integrity suite.
- **Local image generation** — `pedacito image`, TUI `/image` and a GUI
  generator dialog drive a local Lemonade Server (`sd-cpp`); model scanning
  detects image models (`modality = "image"`) and calibration covers them.
- **TUI fixes and multi-line composer** — the cursor is restored on exit;
  `Shift+Enter`, `Alt+Enter`, `Ctrl+J` and a trailing `\` + `Enter` insert
  newlines, and bracketed paste (`?2004h`) keeps pasted blocks intact.
- **GUI polish** — uncrowded top bar and a collapsible, closable model-scan
  list.
- **Multimodal image input** — `--image PATH` (CLI, `new`), GUI paste
  (`Ctrl+V` / `Cmd+V`), drag-and-drop and `📎 Attach`, and TUI
  `/attach [PATH | list | clear]` / `@image.png`; PNG/JPEG/WebP/GIF, max 4
  images of 10 MB each.
- **Native Anthropic `/v1/messages`** — `anthropic_native` (default `true`)
  uses the native transport with explicit `cache_control` breakpoints,
  `5m`/`1h` TTL, `cache_read_input_tokens` / `cache_creation_input_tokens`
  accounting, native extended thinking, tool calls and images; `false` falls
  back to the OpenAI-compatible layer.

### Unified GUI + TUI Color Schemes

- **One shared set of nine built-in schemes** — the theme engine
  (`themes.py`) now ships exactly the GUI's crafted `gui_theme` schemes:
  `slate` (the default, GitHub Dark), `light`, `daylight`, `nord`,
  `midnight`, `jazz_solo`, `trapper_keeper`, `memphis_arcade` and
  `windbreaker`. The TUI's `/theme` and the GUI Theme Manager offer the
  same names and the same palettes; the Theme Manager shows one pill per
  scheme and paints built-ins from their full crafted CSS blocks, not the
  flattened ten-token derivation.
- **Legacy presets removed** — `pedacito-dark`, `catppuccin-mocha`,
  `tokyo-night`, `gruvbox-dark` and `solarized-dark` are gone; a saved
  preference naming one of them falls back to `slate`. `nord` keeps its
  name but now uses the crafted modern-dark palette.
- Docs: CONFIG's Color schemes section, USAGE, QUICKSTART, README and the
  built-in `how` change-theme card name the new set.

### Docs Ownership Split

- **Ownership decision** — `docs/` (INSTALLATION, ARCHITECTURE, USAGE, CONFIG,
  SECURITY) is the canonical reference. QUICKSTART, MODEL_GUIDE and TECHNIQUES
  remain the canonical task-oriented guides, README is the index, and this
  CHANGELOG is the history. The decision is written once in README's
  Documentation section and echoed in `docs/ARCHITECTURE.md`. New reference
  prose goes to `docs/`, new walkthroughs go to the root guides, and each set
  links to the other instead of copying text.
- **Cross-links** — each root guide now points into `docs/` (MODEL_GUIDE and
  TECHNIQUES previously did not), with no guide content moved or rewritten.
- **Test guard** — `tests/test_doc_sync.py` pins the root-guide-to-docs links,
  README's links to all three guides and `docs/`, the echoed paragraph, and
  this entry.

### Manual Skill Injection and Repo-Map Regression Pins

- **TUI `/skill NAME`** — loads the full checklist through
  `skills.load(root, cfg, NAME)` and pins it as a normal session pin
  (`skill:NAME`), so it reaches the next task through the existing
  **Explicitly Pinned Context** block, above the map, not through a parallel
  injection channel. A receipt names the source and body size; an unknown name
  prints the loader's error plus every available skill, and no argument prints
  usage. Registered in the slash-command list and `/help`.
- **GUI “Use in next task”** — the existing Skills library & creator dialog
  gains a per-skill action plus a pinned-for-the-next-task box showing each
  selected skill, its scope, description and body size, with Remove and Clear
  skills actions. It writes `skill:NAME` into the composer's existing `pinned`
  request list, so it uses the same pinned-context path as @file/@symbol; no
  new slash-command parser was added.
- **Regression pins** — tests cover byte-identical map text for the same
  index + task (including a cleared cache and a fresh index), byte-identical
  system + user0 across gather steps, the flat map's
  `flat_map_token_budget` estimate, `.venv`/`node_modules`/`.pedacito` and
  ignore-file exclusions, project > user > bundled skill precedence, the
  `skill` tool returning the full body, and `/skill` landing in pinned context
  and surviving `_trim_gathered` pruning.
- Docs: USAGE's skills/injection section and TUI command list, and
  ARCHITECTURE's repo-map/KV-prefix note (map in user0, deterministic ranking,
  the absolute budget key). Version unchanged.

### Headless Task Summary (`pdc ask --json`)

- **`pdc ask --json`** — one machine-readable summary object on stdout at run
  end, with every human/log line moved to stderr. Shape: `{ok, model,
  provider, turns, elapsed_sec, tokens{prompt, completion, tok_per_sec},
  files_changed, verify_passed, diff, diff_truncated}`. `turns` is the run's
  model-call count (`events.RunTelemetry.summary()["calls"]`), tokens and
  timing come from the same run telemetry, `files_changed`/`diff` come from
  the applied changes (capped at 200,000 characters), and `verify_passed` is
  `null` when no verification ran. `ok` reports task success while the
  process exit code keeps its current semantics. `--json` implies
  `--no-review` (no browser, pager or prompts) and is mutually exclusive with
  `--jsonl`.
- **`pdc ask --verify-cmd "COMMAND"`** — overrides `auto_verify` for that one
  run in memory, with a `sources` entry of `--verify-cmd`; it is never written
  to a config file. The command runs once after an applied task and its
  outcome is the JSON summary's `verify_passed`.
- Docs: USAGE's Headless and automation section with the exact shape and two
  runnable examples, a CONFIG verification cross-reference, and the built-in
  `how` ask card. Tests cover the one-object stdout contract, the
  `--verify-cmd` override (config bytes untouched), `verify_passed: null`, the
  diff cap, `--json` + `--jsonl` rejection, and secret redaction. Also keeps
  `safety.redact` linear on very long unbroken lines (a multi-hundred-kilobyte
  diff no longer stalls on the assignment regex).

### Trajectory Export (`pdc ask --save-trajectory`)

- **`pedacito/trajectories.py`** — opt-in full-prompt ChatML/OpenAI
  transcripts for SFT/GRPO dataset filtering, written one JSON file per task
  run to `.pedacito/trajectories/<UTC timestamp>_<short id>.json` as
  `{"metadata": {...}, "messages": [...]}`. The messages are the real turns
  sent and received (system, user, assistant, model tool calls and tool
  results), not a reconstruction. Metadata carries `verify_passed` (bool or
  null), `harness_version` (`pedacito.__version__`), `edit_format`,
  `model_id`, `provider`, a SHA-256 `task_hash` (never the task text),
  `started_at`, `elapsed_s` and token totals from the run telemetry.
- **`record_trajectories = false`** config knob, plus
  **`pdc ask --save-trajectory`** as a one-run override in memory (live
  `sources` entry `--save-trajectory`; the config key and file are untouched).
  Capture hooks `loop.run_task`, so the knob covers `ask`, `chat`, `auto`,
  `rpc` and `eval`; every capture path is exception-safe and a write failure
  leaves the task unaffected.
- **Mandatory scrubbing** — every string value passes `safety.redact`; the
  serialised transcript is then scanned with
  `security.scan_text_for_secrets`, and a residual finding is masked or the
  write is refused with a warning. A detected secret is never persisted.
  Local files only: no network and no telemetry, under the already-gitignored
  `.pedacito/`.
- Docs: SECURITY's "Trajectory export" section (opt-in, full prompts unlike
  replay's hash + preview, same redaction pipeline, local-only, user-owned
  files), USAGE's metadata filtering example, and a CONFIG reference row.
  Tests cover the default-off no-write path, the flag and config-knob
  captures, metadata/ChatML shape, a planted API key in a tool result, and a
  capture failure that does not fail the task.

### Post-Edit Verification Controls

- **TUI `/verify on|off|status`** — `on` detects the project's test runner
  (`testsel.detect_test_command`) and fills an empty `auto_verify` command
  string, `off` clears it, and `status` reports the command, static gate,
  repair rounds, scoped-test behavior, green ratchet and interface lock.
  Session-only, like the existing `/think` and `/apply` toggles, with a
  `cfg.sources` entry. Registered in the slash-command list and `/help`.
- **GUI “Post-edit verify” checkbox** — sits beside the ✦ Auto-route toggle
  and writes `auto_verify` through the existing `/api/settings/set` plumbing,
  using the same detect-assist on enable. Its tooltip shows the detected test
  command, and `/api/state` now exposes `auto_verify` (the command string) and
  `detected_test_command` so the checkbox reflects the live config.
- **Unchanged gates** — `static_gate`/`static_gate_timeout`, `test_timeout`,
  `auto_repair_rounds`, `auto_verify_rounds`, `auto_green_ratchet` and
  `interface_lock` keep their existing defaults and behavior; no boolean
  `auto_verify` key was added.
- Docs: CONFIG's verification-tier section and reference rows, USAGE's
  three-tier description with the real 3 s/`test_timeout`/verify-command
  boundaries, and tests for both surfaces plus byte-identical untouched
  configs.

### Advanced System Profiling & Model Auto-Tuning

- **`pedacito/profiler.py`** — a vendor-neutral snapshot layered over the
  unchanged `servers.get_hardware_memory()` shape: Linux DRM sysfs (AMD,
  Intel xe, any `mem_info_vram_*` driver), NVIDIA `nvidia-smi` via argv,
  macOS `sysctl` + `vm_stat` (Apple Silicon unified memory as RAM), and
  Windows `kernel32.GlobalMemoryStatusEx` through stdlib `ctypes`. Every
  reader is guarded, time-boxed to 2 s and silent when absent; every number
  carries its source.
- **Footprint estimation** — dense and MoE weight residency, active-expert
  VRAM, KV GB per 1k tokens from layers × KV heads × head dim × quant bytes,
  architecture metadata from explicit config, llama.cpp `/props` + `/models`,
  Ollama `/api/show`, then model-name heuristics. Missing fields lower
  `confidence`; they are never presented as measured.
- **Speed/prefill probe** — one 16-token completion plus a ~2k-token filler
  (512 when the window is smaller), timed from SSE. Explicit (`pdc profile
  --run`, TUI `/profile run`) or once per server+model on a daemon thread
  after a successful load; cached for a week in `profiler.json`.
- **`auto_tune`** (default **false**) — opts into context/retrieval/timeout
  tuning from free VRAM or unified RAM. Tight pools shrink to a 4,096-token
  floor, spare headroom is proposed but never forced, explicit values win,
  tiered local-MoE keeps concurrency 1 and its 600 s timeout, and missing
  telemetry abstains instead of assuming zero free memory.
- **Surfaces** — `pdc profile --show|--run|--reset`, `pdc models` tuned
  numbers, TUI `/profile show|run|reset`, and the GUI live telemetry bar now
  populated on NVIDIA/macOS/Windows (totals only, no per-process GPU claim).
- Docs: CONFIG profiling section and reference rows, ARCHITECTURE memory
  manager, README/QUICKSTART, and a how-card.

### Context-Aware Auto-Update (opt-out, local-first)

- **`pedacito/update.py`** — one anonymous GET of the public PyPI metadata at
  GUI/TUI/agent startup, on a daemon thread (2 s timeout, never blocks
  startup), cached 24 h beside the user config (`update_check.json`).
  Offline, timeout, non-200 or malformed JSON is a silent no-op. Semver-aware
  comparison (pre-releases sort before their final release), yanked releases
  ignored, never nags when installed >= latest.
- **Install-method detection** — pipx / editable / venv / user-pip / unknown,
  from local heuristics (package path, `__editable__` finders, egg-links,
  `pyvenv.cfg`, guarded `pipx list --json`). The upgrade is always an argv
  list run with `shell=False`; editable checkouts get `git pull && pip
  install -e .` instructions instead of a command, and PEP 668
  externally-managed Pythons get a pipx/venv note.
- **GUI** — slim dismissible banner (*Pedacito vX.Y.Z is available*), Update
  streams the upgrade into an output drawer, exit 0 offers Restart Pedacito
  (re-exec on the same port); failure or editable shows the manual command.
  In-flow, never covers controls, no modals.
- **CLI** — `pedacito update [--run]`; **TUI** — `/update [run]`.
- **`check_for_updates`** (default true) — the single opt-out: false means
  zero network calls and zero upgrade subprocesses everywhere; the app
  behaves exactly as before. Also `PEDACITO_CHECK_FOR_UPDATES=false`.
- Docs: INSTALLATION "Upgrading", CONFIG reference row, README feature row,
  QUICKSTART B1, SECURITY network-boundary note, ARCHITECTURE phone-home
  clarification; how-cards for the CLI command, the GUI topic and the setting.

### README Modularization into `docs/`

- **README split** — the detailed reference moved out of `README.md` into
  `docs/INSTALLATION.md`, `docs/ARCHITECTURE.md`, `docs/SECURITY.md`,
  `docs/CONFIG.md` and `docs/USAGE.md`. The README is now the summary, the
  30-second install, the release tables and the doc index.
- **Doc audit fixes** — Strata/Avalon rows in the INSTALLATION server table and
  the `local-moe` tier note; SECURITY filler-detection wording matches
  `safety.redact`; the trusted-project-config list now names `load_cmd`,
  `unload_cmd`, `enable_mcp`, `allow_mcp`, the sandbox and scrub keys and
  `verify_tests`, `verify_dom`, `dom_entry`; the checkpoint section covers
  `⑂ Branch Prompt From Here`, `pedacito restore --snapshot` and empty-directory
  cleanup on `--delete-created`; the permission dialog button is named
  **Deny & Redirect**; the INSTALLATION `config --init` starter is documented.
- **Test guard** — `tests/test_doc_sync.py` checks the modular corpus
  (README plus `docs/*.md`) for every CLI subcommand and feature needle, and
  the how-cards against the same features.

### Profile Availability in the GUI Picker

- **`/api/servers`** now includes `profile_availability`
  (`available` / `unavailable` / `offline` / `unknown`) computed from the
  server states that poll already fetched; the latest map is cached on
  `STATE`. No new interval and no new network call, and hosted endpoints are
  never probed.
- **`POST /api/profile`** refuses a profile whose model is no longer listed by
  its server with a 409 and an actionable detail. Unknown, offline and
  not-yet-polled states fail open; TUI and CLI switching are unchanged.
- **GUI profile picker** — unavailable options are disabled and suffixed
  **· unavailable** with a model-not-found tooltip; offline options are
  disabled and suffixed **· server offline** until a later poll. The
  **(default)** option stays selectable; an active profile that becomes
  unavailable remains shown with its state, and the GUI never auto-switches
  away from it.
- Docs: USAGE explains the states and their refresh via the existing 15 s
  telemetry poll.

### Project Website and Contact

- **`https://www.pedacito.dev`** and **`contact@pedacito.dev`** now appear in
  the GUI Settings dialog footer, the TUI `/help` output, the README and the
  SECURITY vulnerability-reporting path, and as `[project.urls]` entries for
  PyPI. Interface furniture and docs only; task prompts, agent output and
  telemetry are unchanged.

### Agent Security Guide (`docs/SECURITY.md`)

- A new guide for running coding agents safely, organized around four pillars:
  **credential isolation and pre-flight scanning**, **strict workspace
  sandboxing**, **least-privilege execution** (OS sandbox, timeouts, command
  policy, permission broker) and an **immutable audit trail with time travel**
  (checkpoints, inspect-before-undo, roll back, retention).
- It also carries the threat model, a summary checklist, known limits and the
  vulnerability reporting path.

### Run-tab Environment Credential Scrub

- **`pedacito/runner.py`** — Run-tab child processes no longer inherit
  credential variables from the exported shell. Names matching `*_API_KEY`,
  `*SECRET*`, `*TOKEN*`, `*PASSWORD*`, `*ACCESS_KEY*` or `*CREDENTIAL*`
  (case-insensitive), plus `GITHUB_TOKEN` and `PYPI_API_KEY`, are dropped from
  the child environment before the process starts.

### Bundled Safe Commit Skill

- **`safe-git-commit`** — a nineteenth bundled skill for commit requests:
  inspect the uncommitted diff with `git_diff`, match the repo's message style
  with read-only `git log`, stage only the files the task touched, and hand the
  user the exact `git add` / `git commit` / `git push` commands because the
  sandbox keeps `.git` read-only. It forbids destructive git commands in favour
  of `pdc undo` and checkpoints, and says so plainly when git is missing or the
  project is not a repository — git remains optional.

## v0.3.0 — 2026-11-18

The release built around **time travel, live feedback and two-model
workflows**: every run is checkpointed and undoable, secrets are guarded
before they leave, tokens stream live, and a strong architect can plan for a
fast editor — or two models can compete in isolated sandboxes.

### Split-Stage Hybrid Routing (Architect + Editor)

- **`hybrid_routing` + `architect_provider` / `architect_model`** — Stage 1
  asks a strong architect model for a `HYBRID_BLUEPRINT` (root cause, target
  files, exact signatures and contracts, edge cases); Stage 2 injects the
  blueprint ahead of the fast editor's gathered context.
- **Native VRAM handoff between stages** — when both models live on different
  local servers, the outgoing server is evicted at the Stage 1 → 2 transition
  (`auto_evict_servers`); hosted endpoints coexist.
- **Combined + per-stage telemetry** — architect and editor tokens fold into
  one run aggregate with a per-stage breakdown; an unreachable architect
  degrades to a plain editor run with one warning.
- **GUI Options bar** — Hybrid Architect toggle + provider/model selector;
  **TUI** — `/hybrid [off | <provider> <model>]`.

### 2-Model Sandbox Arena

- **`pedacito/arena.py`** — one prompt, two contestants, each in an isolated
  sandbox copy of the workspace (no `.git`, `.venv`, `node_modules`,
  checkpoints, `dist` or `build`). The real project is never touched.
- **Side-by-side scorecard** — per contestant: ok, files changed, unified
  diff, elapsed time, tok/s, total tokens and a summary; stored in
  `.pedacito/arena_last.json`.
- **Checkpointed apply** — `apply_arena_winner` snapshots before and after
  adopting the winner (`Arena winner: <model>`), so every arena result is
  undoable.
- **GUI** — Arena (A/B) button and modal with Apply buttons
  (`/api/arena/run|last|apply`); **TUI** — `/arena <a> <b> <prompt>` and
  `/arena apply a|b`.

### Time-Travel Checkpoints & Live Preview (Phase 3A)

- Interactive checkpoint tree in the GUI and TUI (`/checkpoints`,
  `/checkout`, `/undo`), with per-run baselines and manual pins.
- Live app preview runner: detected entrypoints and web targets run from the
  GUI with output streaming.

### Context Pinning & Project Rules (Phase 2B)

- `@file` and `@symbol` context pins in the composer and TUI (`/pin`),
  carried into every phase of a run.
- Persistent project rules editor (`.pedacito/rules.md`) in both surfaces.

### Custom Color Schemes (Phase 2A)

- Unified GUI + TUI theme engine with shared custom color schemes
  (`/theme`, GUI Theme Manager).

### Live Streaming & Instant Cancel (Phase 1C)

- SSE token streaming with a live reasoning drawer, per-call heartbeat and
  millisecond-scale Stop.

### Secret & Credential Guard (Phase 1B)

- Non-blocking outbound secret scanning with acknowledge/redact choices,
  post-run workspace notices and `.env` gitignore helpers.

### Cross-Server Memory & Strata (Phase 1A)

- Cross-server memory manager for local model servers and local-moe Strata
  support.

## v0.2.0 — 2026-11-15

The first release built around **specialist routing and skill-driven workflows**:
models are matched to the work they actually measure well at, sessions survive
across turns, and the CLI, TUI and GUI now expose the same telemetry and
controls.

### Specialist Auto-Routing (`--auto-route`) & Dual-GPU Scout/Architect Pairing

- **Composite specialist scoring** — each task is scored against the
  `SPECIALTIES` vocabulary (keywords plus file extensions) and each profile
  against its measured model card: `0.40 × domain probe + 0.35 × edit_format +
  0.25 × overall`, with a small tier tie-break.
- **`edit_format >= 0.65` competence gate** — a one-shot probe answer is not
  enough to route editing work. Every editing specialty (coding, frontend/UI,
  3D/SVG, math, testing, SQL) additionally requires a measured edit format and
  tool-choice score.
- **Orchestrator tie-breaking** — an active router/orchestrator profile never
  hoards specialist work it cannot do itself; a candidate that leads the
  active profile by a composite margin takes the task. Ties prefer a resident
  model, then a profile on a separate server.
- **Zero-edit coding fallback** — when a routed specialist finishes with
  0 applied edits / 0 files written (hidden-reasoning runaway, empty answer),
  the task is retried once on the top-scoring local coding specialist that
  clears the edit-format gate, instead of being marked failed.
- **Native VRAM handoff** — on a shared local server the outgoing model is
  unloaded before the specialist loads, using the native Lemonade, LM Studio,
  or Ollama unload API; profiles on different GPUs stay warm together.
- **Dual-GPU scout/architect pairing** — `scout_profile` runs the gather-phase
  lookups on a fast model while the architect keeps planning, synthesis and
  edits.

### Base Architecture Library (`arch_defaults.py`) & Calibration Upgrades

- **Empirical micro-probes** for `sql_data`, `testing_qa`, `svg_ui`,
  `math_algo`, `translation` and `orchestrator_plan`, recorded on every model
  card with plain-language notes.
- **`pedacito calibrate --all`** — calibrate every discovered local profile in
  one pass, persisting per-profile windows and specialty tags.
- **Architecture-aware defaults** — context-window and capability hints are
  derived from the model architecture family when the server does not report
  them, so a stale card cannot silently cap a large model.
- **Hosted model calibration lockout** — hosted APIs are protected from
  accidental calibration spend; hosted cards are marked, not probed.
- **GUI calibration status badges** — model discovery shows measured,
  stale, hosted and uncalibrated state at a glance.

### 16 Built-In Skills & Custom Skill Creator

- **Expanded playbook library** — 16 built-in skills covering common
  engineering workflows, loaded automatically when a task matches.
- **`pedacito skills add/draft/show/rm`** — create a skill from a draft, add
  it to the library, inspect its playbook, or remove it.
- **GUI Skills Manager** — browse, edit and delete skills without leaving the
  browser UI.

### Session Consolidation (`/consolidate`)

- Compacts a multi-turn session into `.pedacito/consolidated_session.md`,
  preserving goals, decisions, findings and open work while dropping
  redundant tool churn.
- Available from the CLI, TUI (`/consolidate`), GUI and RPC, so long-running
  sessions can continue with a small, durable context.

### Interactive Split-Screen TUI (`pedacito tui`)

- Zero-dependency, cross-platform ANSI/VT100 interface with a transcript pane
  and live telemetry pane.
- Native-selection mouse-wheel scrolling using `?1007h`, plus `PgUp`/`PgDn`
  keyboard paging and a scrollback buffer.
- `Tab` completion for slash commands, paths and task prompts.
- Live 150 ms telemetry tailing of the background server, token burn and model
  handoffs.

### Live Telemetry & Full GUI–CLI Parity

- **Visual Context Meter**, **Token Burn Rate**, **`tok/s` speed metrics** and
  **KV Cache Hit %** in the GUI footer, CLI ribbon and `/status`.
- **GUI MCP Server Editor** — add, edit and test MCP server definitions.
- **Project Reset** — restore a project to its baseline state from the GUI.
- **Memory & Repo Lessons modal** — inspect and clear failure memory and
  repository lessons.
- **Background Server (`procs`) manager** — start, stop and inspect background
  model servers and jobs from the GUI.
- GUI actions now map to the same underlying CLI/RPC operations, so both
  surfaces report identical state.

### Security & Reliability Hardening

- **Bug Hunts #1 through #14** fixes across the edit loop, routing, retrieval,
  TUI, GUI, RPC and model-server integrations.
- **2,840+ deterministic tests** — unit, property/fuzz, security and
  cross-platform portability suites, plus the encoding-warning gate.

### Upgrading

```bash
pip install -e ".[dev]"
pedacito config --upgrade
pedacito calibrate --all   # optional: refresh model cards and specialty tags
```

No configuration migration is required for `v0.1.0` users; `pedacito config
--upgrade` adds the new defaults.
