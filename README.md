🌐 **English** | [Español](README.es.md)

# <img src="pedacito/gui/static/icons/pedacito.png" alt="" width="32" height="32" align="absmiddle" /> Pedacito

[![PyPI](https://img.shields.io/pypi/v/pedacito)](https://pypi.org/project/pedacito/)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB)
[![AGPL-3.0-only](https://img.shields.io/badge/License-AGPL--3.0--only-green)](LICENSE)
![Local-First](https://img.shields.io/badge/Local--First-yes-brightgreen)
![EN / ES](https://img.shields.io/badge/Docs-EN%20%2F%20ES-orange)

**Pedacito** (`pdc`) is a **local-first AI coding harness and multi-model orchestrator** engineered from the ground up for local GPUs (4B dense models through 35B+ sparse MoE models), LAN/Tailscale inference servers, and optional frontier hosted models — all in **pure Python 3.11+ with zero Node.js**.

Unlike cloud-first coding agents that bolt on local models as an afterthought, Pedacito cuts your codebase into precisely bounded AST pieces, auto-calibrates your server's KV cache and thinking controls, and lets you combine local GPUs with optional frontier models under explicit cost caps — with **zero silent cloud routing**.

### Why Pedacito

- **Built for local GPUs first, frontier-ready when you want it:** Dual-loop `execution_mode = "auto"` keeps small 4B–14B local models reliable with `two_phase` edits while unlocking streaming `interleaved` tool use + native thinking for 27B–35B+ local MoE and hosted providers (OpenAI, Gemini, DeepSeek, Mistral, Qwen, OpenRouter). Validated end-to-end across full multi-file builds — **$0.00** 100% locally on consumer GPU, and **$1.44** total in a hybrid 35B-local + frontier campaign.
- **One install, every interface (zero Node.js):** Bare `pdc` launch (`setup` wizard on first run, split-screen non-blocking `tui` once configured), one-command `pdc init`, self-healing `pdc doctor --fix`, standalone **PySide6 desktop app** (`pedacito[desktop]`) or zero-build browser GUI (`Ctrl+K` Command Palette, live Reasoning & Tool cards, streaming Command Runner, File Tree/viewer, staged hunk comments + **Request Revision**, Campaign Cockpit), one-shot CLI, daemon, and `rpc`/`acp` editor bridges.
- **On-demand visual debugging (WP-9903):** `pedacito visual capture URL --selector CSS --viewport WxH` (also TUI `/visual` and the GUI Command Palette / Project menu) captures a selected DOM element's computed styles, bounding box, viewport geometry, PNG screenshot and console/network failures under the existing PolicyEngine/`browser_eval_hosts` gates; everything is union-redacted, hosted dispatch requires an explicit one-use consent preview, and `pedacito visual replay` compares before/after overflow, geometry and screenshots.
- **Safe, grounded & offline by default:** Broker-backed 4-tier interactive permissions (`run`/`write`/`browser`/`screenshot`), OS sandboxes on Linux, macOS, and Windows (`win_restricted`), outbound secret scanning, Source-Grounded Material Hallucination Gate, non-dirtying `.git/info/exclude` defaults, named OS-keyring credentials, **5 EN/ES Persona Packs**, optional offline voice (`pedacito[voice]`), and 7 UI languages (EN, ES, FR, DE, PT-BR, JA, ZH) with full EN/ES docs.

![Pedacito v0.9.0 GUI workspace: unified header with Frameless Ocean & Mint mark, Command Palette (Ctrl+K), Thinking selector, staged side-by-side diff review with hunk comments, Activity/Plan/Files panes, and live telemetry bar](docs/assets/gui-workspace.png)

![Pedacito v0.9.0 split-screen terminal UI: live transcript with inline diffs beside the Activity & Plan sidebar, thinking level, context meter, and EN|ES language switcher](docs/assets/tui-split.png)

## 30-second quickstart

```bash
pip install pedacito                 # core CLI, TUI & browser GUI (Windows: py -m pip install pedacito)
pip install "pedacito[desktop]"      # optional standalone native desktop app (PySide6)
pdc                                  # bare launch: unified setup wizard if new, or TUI when configured
pdc init                             # one-command repo onboarding (.pedacitoignore, AGENTS.md, .git/info/exclude)
pdc gui ~/code/your-project          # native desktop app (or browser control panel)
pdc ask "where is login handled?"    # one-shot CLI, from the project folder
pdc setup --prefer-4b                  # wizard: prefer a small 4B-class model recommendation
pdc setup --max-size-gb 4              # wizard: cap recommendations to models at or below 4 GB
pdc restore --baseline                 # restore the pristine baseline (undoes every run checkpoint)
```

Start a model server first (LM Studio, Ollama, Lemonade or llama.cpp) — or add a hosted API key during `pdc` setup. In the GUI open **Settings → Model discovery → Scan local servers**, or run `pdc models scan` / `pdc doctor --fix`.

**Workspace side effects.** In a project, Pedacito stores its index, sessions, checkpoints, backups and logs under `.pedacito/` (not committed). On project open it registers its runtime artifacts (`.pedacito/`, `*.pedacito-tmp`, `PLAN.md`, `PLAN.md.lock`, `pytest-of-*/`) in the local `.git/info/exclude` — it never edits your tracked `.gitignore` unless you opt in. User configuration and model cards live outside the repo (for named instances under the instance `config/` directory); `pdc setup --dry-run` previews a configuration without writing anything.

> [!TIP]
> Prefer Spanish? Choose `ES` in the GUI language menu, press `F3` in the TUI, or run
> `pdc --lang es gui`. See [Language & localization](docs/CONFIG.md#language--localization-language-llm_reply_language).

## Documentation

| Guide | What it covers |
|---|---|
| [Installation](docs/INSTALLATION.md) | pip, pipx, extras, model servers, GPU inference servers, upgrading |
| [Usage](docs/USAGE.md) | GUI, CLI, TUI, autonomous runs, `@` pinning, language switching |
| [Configuration](docs/CONFIG.md) | Config files, rules, themes, profiles, language, every setting |
| [Architecture](docs/ARCHITECTURE.md) | Engine, server lifecycle manager, `local-moe`, hybrid routing, limits |
| [Skills and tools](docs/SKILLS_AND_TOOLS.md) | 19 bundled skills, custom skills, MCP servers, hooks, prompt overrides |
| [Campaigns](docs/CAMPAIGNS.md) | Plan-first work-package DAGs, worktree isolation, live Cockpit, alerts |
| [Security](docs/SECURITY.md) | Credential scanning, sandboxing, checkpoints, reporting |
| [Contributing](docs/CONTRIBUTING.md) | Dev setup, tests, module map, docs and locale rules |
| [QUICKSTART.md](QUICKSTART.md) | Step-by-step first runs with expected output |
| [MODEL_GUIDE.md](MODEL_GUIDE.md) | Choosing, pairing and tuning models |
| [TECHNIQUES.md](TECHNIQUES.md) | How Pedacito gets small models to work well |

**Docs ownership.** `docs/` (INSTALLATION, ARCHITECTURE, USAGE, CONFIG, SKILLS_AND_TOOLS, SECURITY and CONTRIBUTING) is the canonical reference for settings, commands and guarantees. The three root guides, [QUICKSTART.md](QUICKSTART.md), [MODEL_GUIDE.md](MODEL_GUIDE.md) and [TECHNIQUES.md](TECHNIQUES.md), remain the canonical task-oriented guides: first runs, model pairing and tuning, and small-model techniques. The README is the index, and [CHANGELOG.md](CHANGELOG.md) is the history. New reference prose goes to `docs/`, new walkthroughs go to the root guides, and each set links to the other instead of copying text.

Run `pdc --help` for every command, or `pdc how "your question"` for built-in help.
Manage OS-isolated runtime instances with `pedacito instance` and the
`--isolated` / `--protect-config` run flags.
Machine clients can drive one warm session over stdio: `pedacito rpc` speaks
newline-delimited JSONL-RPC, and `pedacito acp` speaks JSON-RPC 2.0 Agent
Client Protocol for editors and agent hosts.
Read-only usage and cost evidence lives in `pedacito usage`, and the
owner-only WP-9621 session cutover chain is managed with `pedacito cutover`.

## What's new in 0.9.10

- **Onboarding fit honesty, default-composer polish & AAR hardening (WP-91000):** `pdc setup --dry-run` recommends a fitting local model first and warns on oversized models; CLI/TUI/GUI fit labels now distinguish RAM-basis (`Fits RAM` / `Tight in RAM`) from VRAM-basis fits across all 7 locales; `pdc models scan --yes` skips `too_large` models; failed 4B edits no longer report `[ok] ... reconciled` or exit `0`, internal jargon is replaced with plain EN/ES copy, and calibration progress, KV-cache spill remediation plus `.pedacito/` and `.git/info/exclude` side effects are clearly surfaced. Includes split-process native Desktop under `--protect-config`, JS contract and Auto-mode delegation fixes, session-scoped grants, static CLI-behavior gating, aborted-run persistence and `macos-15` CI portability guards.
- **Mobile companion: pairing, view-only PWA & scoped presets (WP-91001A/B):** one-click **Pair Phone** auto-detects LAN/Tailscale addresses, shows an address-only QR plus a short-lived 6-digit code, and lists/revokes devices. Focused mobile **Inbox**, **Session** and **Review** views add a compact PWA layout, Silence-by-Default alerts and zero model calls on open/refresh/reconnect. New pairings are strictly view-only (HTTP 403 for permission responses, writes and shell even via direct API calls); host-side presets **View Only**, **Pause & Approve Diffs** and **Follow-up + Approve** add per-device, per-project/session, time-bounded checks, pre-confirmation summaries, stale/replay rejection and immediate revocation.
- **On-demand visual debugging (WP-9903):** `pdc visual capture URL --selector CSS --viewport WxH` (also TUI `/visual` and the GUI Command Palette / Project menu) captures a selected DOM element's computed styles, bounding box, viewport geometry, PNG screenshot and console/network failures under the existing `PolicyEngine`/`browser_eval_hosts` gates; everything is union-redacted, hosted dispatch requires an explicit one-use consent preview, and `pdc visual replay` compares before/after overflow, geometry and screenshots.
- **Security Mode & automatic ingress token filtering (WP-9905A/B):** defensive-only `pdc security scan|diff|export|remediate` (also GUI Security Mode and TUI `/security`) performs unprivileged local checks for exposed listeners/services, credential and SSH permission hygiene, firewall posture, startup persistence and offline package advisories, with honest `skipped — requires elevation` reporting. Authorized RFC1918/Tailscale LAN checks add TLS/banner hygiene, `0o600` baselines and baseline diffing, severity-ranked EN/ES reports, consent-gated remediation and redacted exports. Automatic ingress filtering strips OTPs, password-reset links and magic-login links from tool/MCP/web/log inputs before model context.
- **Extensions, local LoRA adapters & trajectory export (WP-91002A/B):** offline `pdc extensions list|discover|install|upgrade|enable|disable|rollback|remove|test|export` uses versioned capability contracts with deterministic reverse-dependency effect unwind (zero residual tools/hooks/listeners/timers), crash isolation, `extensions.lock.json`, three dependency-free starter examples and sanitized workflow exports; extensions stay hidden until installed/enabled. Profiles gain optional `lora_adapter` with GET-only auto-discovery of server-advertised/local `.gguf` adapters, pass-through only to compatible local servers (llama.cpp, Lemonade, vLLM) and calibration-fingerprint invalidation on swap; `pdc trajectories export` writes deterministic redacted `pedacito.trajectory/1` JSONL.
- **IDE & MCP parity (WP-91003):** `pdc ide status|list|json` auto-detects VS Code, Zed, local MCP servers and optional Node/TypeScript runtime status with EN/ES guidance; `pdc ide enable editor|mcp|runtime ID` stores sticky `0o600` opt-in under Settings → Integrations/MCP and TUI `/integrations` with no downloads or permission broadening. Adds VS Code streaming, tool cards, cancellation and crash recovery; Zed interpreter selection; and legacy MCP SSE reconnect plus OAuth discovery/refresh with one result per request, zero stale approvals and redacted credentials.
- **Enterprise transports — offline contracts (WP-91004):** lazy-imported native Azure OpenAI, Amazon Bedrock and Google Vertex AI adapters live under **Advanced / Enterprise Providers**, with enterprise proxies, fail-closed custom CA roots, regional/deployment mapping, explicit enterprise pricing/retention, strict managed ceilings, AES-256-GCM encrypted `0o600` headless credentials, surrogate-credential isolation and receipt reconciliation. Only offline/mocked contracts are verified; live cloud routes remain **unverified / deferred to 1.x**.
- **Fast dogfooding harness v0.9.10 prep (WP-91000):** Plan 11 adds §2H Gate 0 / non-GPU / GPU-visual / SH-Interactive cases, `manifest.json` wheel-hash consistency enforcement (stale pointers fail closed) and disposable-wheel live driver smokes.
- **Prerelease status:** This is a prerelease candidate; Plan 11 release metadata and harness preparation are complete, while Plan 12 full dogfooding qualification (Gate 0, Lanes B1–B3, Stage C GPU/Visual, Stage D SH-Interactive and Stage 1.5 SH-Orchestrated) and owner approval are pending. See the changelog for complete notes and known limits.

See the [changelog](CHANGELOG.md) for the full list of work packages and compatibility notes.

<details>
<summary>Previous releases (v0.3.0 – v0.9.9)</summary>

## What's new in 0.9.9

- **Effortless default workflows (WP-9900A/B):** The default composer now offers two clear intents — **Build / Edit** (smart default) and **Plan / Ask** (strictly read-only) — with specialized modes tucked into a collapsible **Power Options** drawer. Fresh interactive setups use safe prompted `workspace-write` defaults instead of silent dead-ends, auto-detect the project's test runner, fast local checks, Git status and loopback inference servers, and ship onboarding fixes (`Already installed locally`, VRAM/RAM fit badges, live calibration progress, clean `pdc doctor` handling of a `401` on `:1234`). Settings presents four calm **Essential** sections (**Models & Rates**, **Capability Preset**, **Spend Limit**, **Language & Theme**) plus a single **Show Advanced Settings** toggle and Raw TOML that preserve every granular key.
- **Hosted orchestration, plan repair & issue-to-PR (WP-9901A/B):** Hosted output budgets honor real catalog output tokens (default ≥ 8192, never the legacy 3,000 clamp) and recover cleanly from `finish_reason="length"` truncation. Hosted parents can delegate write-capable `general` subagents across distinct configured profiles (`profile`, `provider/model#variant` alias) under strict spend caps, while `Auto` `plan check` warns instead of blocking on non-repo runtime paths like `~/.config/pedacito/model_catalog.pin.json` and runs one bounded self-repair pass for fixable plan errors. Adds the revision-bound Issue-to-PR workflow (offline brief/patch/checks plus mocked online draft PR, queue-vs-code CI triage, stale-approval rejection, explicit remote authority) and an opt-in bounded read-only **Independent Critic** pass.
- **Live telemetry, event hygiene & project supervision (WP-9902A/B):** Live mid-run token and USD telemetry shows own plus inclusive subagent spend and strict-cap headroom in GUI/Desktop/TUI; local `.pedacito/events/*.jsonl` preserves literal workspace/reference paths while scrubbing secrets; per-child `BillingLedger` receipts and `sessions.db` turns carry real attribution, tokens and cost; session-bar scrolling and inline rename work across browser and Desktop; and the unified **Project Inbox** adds **Silence-by-Default** notifications, default **Observe Mode** with zero side effects until promotion, **Chain of Recall** lazy pointers and side-by-side isolated model attempt comparison with combined max-spend preview.
- **Rationale memory, sensors & safe imports (WP-9904):** Versioned project recipes record `problem → fix → verification` rationale, model tier/version tags, scope, source revision and rollback metadata, quietly suggest only relevant active recipes, and flag stale guidance after repo drift or model upgrades. Recurring rules can be promoted into deterministic fail-closed pytest/ruff/typecheck sensors, and `pdc import` previews `AGENTS.md`, `CLAUDE.md`, `SKILL.md`, custom prompts and MCP definitions with conflict previews, credential/grant refusal and offline rollback.
- **Platform confidence & brokered external operations (WP-9906A/B):** `--protect-config` exports a Landlock-allowlisted `TMPDIR`/`TEMP`/`TMP` under a bare environment and falls back to `--browser` with a clear diagnostic instead of crashing QtWebEngine; the surrogate credential proxy keeps raw API keys out of subprocesses while injecting them only for approved destinations; long foreground commands auto-background after 5 seconds with live tail and cancel/steer; fast local sensors (`ty`, `ruff`, `tsgo`/`tsc`, `mypy`/`pyright`) are auto-detected with zero downloads; and two-step Python-brokered `external_move`/`external_delete` adds a blocked-by-default interstitial, one-shot delete approval, a hard denylist with zero override, `external_backups/` `/undo` reversal and untouched shell sandboxes. Also includes W024 Git LFS handling, submodules, commit signing, DCO sign-off, pinned packages, Apple unified-memory telemetry and fast-tier `dev/*` CI splitting.
- **Fast-Track dogfooding harness hardening (WP-9900):** §2G v0.9.9 Gate 0, non-GPU, GPU/visual and SH-Interactive cases plus the new Stage 1.5 **SH-Orchestrated** runner (`O01`–`O05`) on three loopback hosted mocks with `$0` spend, bare-env `--protect-config` launch and strict spend caps.
- **Prerelease status:** This is a prerelease candidate; Plan 11 full dogfooding qualification (Gate 0, Lanes B1–B3, Stage C GPU/Visual, Stage D SH-Interactive and Stage 1.5 SH-Orchestrated) and owner approval are pending. See the changelog for complete notes and known limits.

See the [changelog](CHANGELOG.md) for the full list of work packages and compatibility notes.

## What's new in 0.9.8

- **Execution loops & auto-selector (WP-9801):** `direct`, `micro_step` and `deep_refactor` loops, deterministic `execution_mode="auto"` selection with visible rationale, explicit `--loop` / `/loop` / GUI overrides, and a 4B edit-safety ratchet with dry-run/auto-fit messaging.
- **Skill gates & tiered availability (WP-9802):** Declarative Tier 1/2/3 skill/resource gates, compact variants, zero-token excluded gating, transparent status, and session/profile overrides across CLI/TUI/GUI and all 7 locales.
- **Honest model rates & DeepSeek pricing (WP-9806A):** Distinct DeepSeek Flash vs Pro pricing, persisted/resolved rates with provenance on model cards and model profiles, strict-cap refusal of unverified host estimates, and visible rates across GUI/TUI/CLI EN/ES plus 7 locales.
- **Signed out-of-band model catalog (WP-9806B):** Signed, schema-versioned catalog updates with status/check/preview/apply/pin/offline-import/rollback, atomic activation, last-known-good rollback, and zero local-only egress.
- **Real-world intelligence, speed & cost benchmark (WP-9803):** `pdc bench intelligence` and the GUI Benchmarks panel with Ability/Speed/Cost scorecards, an offline suite, strict hosted consent/cap, and sanitized exports.
- **Real-world vs advertised cost benchmark (WP-9804):** `pdc bench cost` and the GUI Cost Benchmark view with Decimal `BillingLedger` reconciliation, token breakdown, cache-hit ratio, effective cost multiplier, and strict over-cap refusal.
- **Structured failure diagnosis, redacted bug reports & fresh-install polish (WP-9805A/B):** Structured-only failure classification with zero default model calls and long-prose control, secret/private-path redaction with post-edit recheck, fixed `pdc doctor`/`config --init`/`ask` dry-run hints, 780x380 GUI and Desktop polish, and a hermetic local pytest wrapper.
- **Fast-Track dogfooding harness hardening (WP-9800):** §2F v0.9.8 deterministic/GPU/SH-Interactive cases, 3-point single-GPU OOM guard (zero auto-resume timers, scratch GPU lock + `/api/v1/health` empty-VRAM checks, Lemonade offline lock, 4B-only blind R13 boundary), first-paint DOM/non-blank PNG guarantees, and `cost_ledger.py`.
- **Prerelease status:** This is a prerelease candidate; Plan 11 dogfooding qualification and owner approval are pending. See the changelog for complete notes and known limits.

See the [changelog](CHANGELOG.md) for the full list of work packages and compatibility notes.

## What's new in 0.9.7

- **Policy binding & hosted dispatch (WP-9701):** Explicit profile authority, client binding integrity, provider non-leakage, and hosted-tier consistency, with pre-dispatch failure UX and a visible policy indicator.
- **Image probe & generation recovery (WP-9702):** Corrected image probe routing and model classification, full image-generation error surfacing, and event logging for probe and generation outcomes.
- **Onboarding, naming & providers (WP-9703):** Model-named onboarding profiles, keep-default imports, hosted provider rescan with hardened credential reuse, and updated provider presets (Mistral in, Anthropic preset out).
- **Watchdog, events & transcript hygiene (WP-9704):** Accurate waiting-on-human watchdog state, honest idle timing, matched `run_start`/`run_finish` event pairs with model/profile attribution, and local transcript redaction that preserves user paths while scrubbing secrets.
- **Session organization (WP-9705A/B):** Session folders, tags, pin/archive, search, and safe GC in the `pdc sessions` CLI and TUI `/sessions` browser, plus a grouped workspace/session sidebar, organization actions, worktree cleanup, additive schema v4→v5 migration, and 7-locale UI in the GUI.
- **License & docs hygiene (WP-9706):** Cleaned prior-license notices from user-facing docs, catalogs, and UI strings, with a hygiene guard pinning consistent AGPL-3.0-only declarations.
- **Fast dogfooding harness (WP-9707):** Fast-Track shared preflight and stage dispatcher, fail-fast Gate 0 fresh-install usability gate, parallel non-GPU and GPU/visual lanes, and the SH-Interactive Stage 1 self-hosting runner with honest BLOCKED results.
- **Prerelease status:** This is a prerelease candidate; final Plan 09 dogfooding qualification and owner approval are pending. See the changelog for complete notes and known limits.

See the [changelog](CHANGELOG.md) for the full list of work packages and compatibility notes.

## What's new in 0.9.6

- **Hosted economics & strict billing:** Hosted model capability and economic calibration wired into dispatch, delegation and gates, dated cache policy with Tier 1 qualification, universal hosted token and context optimization, and strict billing counting with decimal ledger and v0.9.4 replay — with per-send provider reauthorization and route isolation.
- **Usage evidence & completion verdicts:** Read-only usage and cost evidence with CLI/RPC/daemon/SDK consumers and campaign lineage, plus independent completion verdicts with a fail-closed verdict store rendered in campaign surfaces.
- **Owner-only session cutover:** The opt-in `pedacito cutover` chain lands with portable handoff, fail-closed authority and session-isolated ledgers across the machine, CLI, SDK, RPC, TUI and GUI surfaces.
- **Edits, context, outbound & budgets:** Revision-bound anchors with staged commits and selective Undo, adaptive local context with tool reasoning, centralized outbound classification with a serialized send gate, and protected completion allowances with trust-classified local handoff.
- **Supervision, rescue & red-team hardening:** Deterministic unattended supervision with workday recovery, an explicit one-use scoped rescue contract for hybrid runs, and end-to-end indirect prompt-injection regressions across every boundary.
- **Release integrity & CI:** Artifact integrity manifest with an evidence reconciliation validator, shared pre-push checks and release rehearsal, portability checks, and Option 1A exact-byte promotion with owner-approved digests.
- **Prerelease status:** This prerelease ships a partial G6c benchmark runner only; hosted P1 benchmarks, R13/hardware and final qualification remain pending. See the changelog for complete notes and known limits.

See the [changelog](CHANGELOG.md) for the full list of work packages and compatibility notes.

## What's new in 0.9.5

- **OS-enforced instance isolation & config protection:** Run isolated test or builder instances side by side with `pdc instance` (`create`, `list`, `inspect`, `restart`, `cleanup`) and the `--isolated` / `--protect-config` flags, with visible runtime identity badges across the CLI, TUI, GUI, and Desktop app.
- **Guided onboarding & recovery:** `pdc setup`, discovery, and `pdc doctor` provide explained local-model recommendations, recoverable failure guidance that preserves custom config files on retries, and truthful partial calibration reporting.
- **Versioned capability calibration:** Bounded initial checks stay fast and offline by default while opt-in deep probes measure usable context, tool/JSON fidelity, edits, and latency with conservative fallback when metadata changes.
- **Bounded skills, recipes & small-model execution:** Bounded change-impact, failure-extraction, and completion-evidence tools back four built-in skill recipes, paired with measured small-model execution and recovery controls.
- **Spanish command aliases:** Canonical Spanish command aliases work consistently across CLI help, TUI help, and slash-command completion.
- **Compatibility:** No breaking configuration changes; existing v0.9.4 SQLite stores, logs, and traces load cleanly, and the five v0.9.3 optimization switches remain `false` by default.

See the [changelog](CHANGELOG.md) for the full list of work packages and compatibility notes.

## What's new in 0.9.4

- **Root-task continuity & scoped memory:** Long tasks keep their root objective across compaction and restart, with scoped memory records (`inspect_entry`, `verify_record`, `contradict_record`), revision-bound evidence, and multi-run root-task undo wired into the desktop workspace.
- **Hardware-aware scheduling & delegation:** Scheduling telemetry and dispatch adapt to local hardware, subagent patch-back fan-in detects conflicts with parent verification, and delegation-vs-baseline tracking runs under a default policy.
- **Shared control, steering & compact layouts:** Versioned criteria with checkpoint-linked branches, append-only hunk revisions, and explicit retry work across GUI, TUI, and CLI, paired with compact desktop and terminal layouts that prioritize live actions and context.
- **Diagnostics services:** Versioned compatibility fingerprints, profile `chat_template` metadata preservation (inspected as text, never rendered), and deterministic JSON reports for discovery, doctor, and calibration — wired into a new GUI diagnostics view across all 7 UI locales.
- **Compatibility:** No new opt-in flags or user-facing config fields; the five v0.9.3 optimization switches stay `false` by default, and existing v0.9.3 SQLite stores, logs, and traces load cleanly.

See the [changelog](CHANGELOG.md) for the full list of work packages and compatibility notes.

## What's new in 0.9.3

- **Large workspaces:** The file tree and viewer render only the visible portion of large lists and files. Pedacito can discover pnpm, Nx and Turborepo workspaces without running project scripts.
- **Desktop and terminal:** Profiles are grouped by local, hosted and image models. Long profile names have more room, toolbar controls wrap at smaller window sizes, and the TUI reflows wide characters on resize. Use `/models` to list profiles and `/clear` to reset the conversation.
- **Review and recovery:** Reorder queued prompts, open Agents and Trace in separate windows, and choose whether to create a draft PR. `pdc autopsy` now distinguishes runs that made no edits.
- **Optional tuning:** Adaptive execution, dependency retrieval, context budgeting, failure recovery and inference headroom are **off by default**. See the [five configuration switches](docs/CONFIG.md#v093-settings) before enabling them.
- **License:** Pedacito is licensed under [AGPL-3.0-only](#license).

See the [changelog](CHANGELOG.md) for compatibility notes and benchmark changes.

## What's new in 0.9.2

**v0.9.2** is a **stabilization, real-surface reliability, and strict hosted-budget release** — fixing daily-driver GUI, PySide6 Desktop, TUI, CLI, security, and local-GPU edge cases while remaining 100% pure Python 3.11+ with zero Node.js:

| Feature | Summary | Docs link |
|---|---|---|
| **GUI, Desktop, ImageGen, Settings & Exit** | Authoritative server-metadata image classification and vision gating, deterministic ImageGen errors with cancellable cold loads, responsive project-open state, paginated large checkpoint diffs, leak-free SSE tab switching and popouts, mobile portrait/landscape and native layout fixes, locked CAS Settings saves with Retry UI, unambiguous Exit and destructive confirmations across all 7 locales, and a centralized modal stack. | [USAGE.md](docs/USAGE.md) |
| **Edit Integrity, Recovery, Git & TUI** | Honest Diff Review staging and atomic external-target edit safety, fail-closed pre-run checkpoints with branch-checkpoint GC retention, filesystem-aware path identity and Git-LFS pointer protection, durable crash-resume and detached Linux `bwrap` servers, cooperative Stop with cross-surface rate-limit pause/resume, lazy SQLite indexing with retry-safe watching, `stage_all` Git preview binding, per-workspace Runner state, private notifications, and clean 2D TUI transcripts, streaming, and `Ctrl-C` handling. | [ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| **Security, Policy, Remote PWA, MCP & SDKs** | MCP `Authorization` bearer redaction, fail-closed mid-session managed policy and grant revalidation across all surfaces, `0o600` config backups, rate-limit-safe Remote PWA precaching with reload-persistent CSRF, ACP session-targeted cancel, cross-tab MCP invalidation, Python/JS SDK protocol parity, `pdc daemon restart`, and safe post-upgrade GUI restart. | [SECURITY.md](docs/SECURITY.md) |
| **Strict Cost Accounting & Durable Receipts** | Immutable post-routing per-attempt quotes, hard strict cost ceilings enforced atomically across retries and concurrent processes, crash-durable liability reconciliation, machine-readable per-task receipts (`--receipt`), explicit-zero vs. unknown-price refusal, and strict hosted-tier isolation. | [CONFIG.md](docs/CONFIG.md) |
| **Local-GPU Loop, CLI & Cross-OS Polish** | Multi-role 4B/9B delegation with real task briefs and clean patchback, ranged read-evidence tracking, interleaved prose-loop guards, universal context-budget preflight, suspend/resume-safe GPU leases with monotonic deadlines, offline-fast TS/JS checks, unified `SessionStore` `history`/`export`, unknown TOML key preservation, custom `.pedacito/commands/*.md` + `$ARGUMENTS`, and Node.js 24 GitHub Actions CI. | [MODEL_GUIDE.md](MODEL_GUIDE.md) |

## What's new in 0.9.1

**v0.9.1** is a deep **hardening, single-GPU multi-model orchestration, and daily-driver polish release** across storage, reliability, desktop/TUI parity, and real-world unattended dogfooding — still 100% pure Python 3.11+ with zero Node.js:

| Feature | Summary | Docs link |
|---|---|---|
| **First-Class Multi-Role Delegation & Single-GPU Swapping** | `SubagentScheduler` multi-role `task` delegation (`explore`, `general`, `verifier` with `profile` and disjoint `evidence_scope`), policy-checked `subagent_patchback` preserving pre-existing dirty user edits, cross-process device-aware GPU leases (`ModelLeaseManager`), quant-exact HuggingFace/GGUF model-ID matching (handling shard paths and filename infixes like `-Exp-`), and a dedicated **Subagents** toggle beside **✦ Auto-delegate** in the GUI composer. | [ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| **Endurance, Hosted Retries & Tool Resilience** | Per-task `RunBudget` deadline refresh between Auto-loop tasks (preventing 15-minute subprocess timeouts on multi-hour unattended runs), unified hosted retries & provider cooldowns (with mid-countdown daemon/GUI opt-out parity), automatic `pytest` missing-plugin recovery (`-o addopts=`) in `run_test`/`run`, Qwen4 `<tool_call>` glitch recovery, and XML tool-call prose scrubbing. | [USAGE.md](docs/USAGE.md) |
| **Session Naming, Nesting, Status & Daily-Driver GUI Polish** | Auto-cleaned session titles, slugged `.pedacito/sessions/*.md` logs, serialized `[sub-01 · role · model]` subagent labels nested behind a collapsible toggle under their parent session, live + persisted status glyphs (`●` / `⇄` / `⏸` / `✓` / `■` / `✕` / `○`) on both sidebar rows and session tabs, zero-friction on-demand Ask indexing, fresh empty `+ New Tab`, reactive `#sendBtn` preflight state, consistent persona Stop/Confirm/Approve labels across all 5 packs, and crisp elevated light/dark button styling. | [USAGE.md](docs/USAGE.md) |
| **SQLite Hardening, PySide6 Desktop, TUI & Full Extras** | All-tag SQLite migrations, FTS5/BM25 query safety, Windows 8.3 incremental refresh fix, PySide6 desktop parity, zero-deadlock TUI event loop with safe Ctrl+C/signals/clipboard, `pedacito[full]` expanded to include all 6 user-facing extras (`vision`, `browser`, `keyring`, `voice`, `router`, `desktop`), and automated JS ES-module static integrity checks across Linux, macOS, and Windows CI. | [INSTALLATION.md](docs/INSTALLATION.md) |

## What's new in 0.9.0

**v0.9.0** brings a **"Just Works" daily-driver experience**, **dual-loop local-first + hosted parity**, **5 built-in EN/ES Persona Packs**, the **Source-Grounded Material Hallucination Gate**, **Eval Harness v3**, **Bounded RLM Composition**, and **`pdc evolve`** automated code-level harness evolution — all while keeping core installs pure Python 3.11+ with zero Node.js:

| Feature | Summary | Docs link |
|---|---|---|
| **"Just Works" Daily-Driver UX (GUI, TUI & CLI)** | Bare `pdc` launch (`tui`/`setup`), one-command `pdc init`, self-healing `pdc doctor --fix`, broker-backed 4-tier interactive permissions (exposing `run`/`write`/`browser`/`screenshot` so real approval modals fire), **Command Palette (`Ctrl+K`)**, inline live-streaming **Reasoning & Tool-Call timeline cards**, streaming **Command Runner / Terminal drawer**, **Workspace File Tree & line-numbered viewer**, full GFM Markdown + offline syntax highlighting, diff hunk comments + **Request Revision**, **Clear Plan** (`pdc plan --clear`, GUI, TUI `/plan clear`), **Index Scope Picker** & non-dirtying `.git/info/exclude` mutual deconfliction, and non-blocking TUI overhaul (`Esc` cancel, safe `Ctrl+C`, `SIGWINCH` resize, `/resume`, `/copy`, `/auth`, `/ignore`, `/persona`). | [USAGE.md](docs/USAGE.md) |
| **Dual-Loop Local + Hosted Parity & 2-Tier Auto-Calibration** | `execution_mode = "auto"` (keeps `two_phase` for 4B–14B local models, unlocks streaming `interleaved` with native Gemini/Responses/Anthropic thinking & tools for capable/hosted models) over unified `LLMClient.chat_turn()`. Adds **2-tier Auto-Calibration** (automatic ~6s Tier-0 micro-probe + Tier-1 `pdc calibrate`), data-driven `arch_library.json` + local multi-level thinking discovery (`Qwen4` `off/low/high/xhigh`, `Qwen3.8` `off/low/medium/xhigh`, live `llama-server` `supported levels:` chat-template probing), cross-platform GPU VRAM & separated TTFT/prefill/decode telemetry, and **Named Multi-Key Provider Credentials** (`api_key_ref`, `billing_mode`, OS keyring UI). | [MODEL_GUIDE.md](MODEL_GUIDE.md) |
| **5 Built-in EN/ES Persona Packs** | Trademark-free stylistic & workflow overlays (**The Captain / El Capitán**, **The Maverick / El Audaz**, **The Fixer / La Estratega**, **The Atelier / El Taller**, **The Alchemist / El Alquimista**) with `<40`-token prompt nudges and user-only packs in `~/.config/pedacito/personas/`, separated from capability-narrowing `AgentPersona` roles (`pedacito/personas/{roles,packs}`). | [TECHNIQUES.md](TECHNIQUES.md) |
| **Source-Grounded Material Hallucination Gate** | Two-stage verification (`pedacito/grounding_gate.py`) combining millisecond-fast deterministic path/symbol/line/test-pass/metric grounding with an optional Stage-2 judge. Distinguishes **Material** vs **Minor** hallucinations, blocks unattended auto-acceptance on Material flags, and integrates into `ask`, `audit`, `review`, Campaign Handoff Reports, and `scorecard.json`. | [TECHNIQUES.md](TECHNIQUES.md) |
| **Eval Harness v3, Bounded RLM Composition & `pdc evolve`** | **Eval Harness v3** adds dense Pooled Criterion Pass Rate, Hallucination-Gated All-Pass Rate, Near-Pass (`0`/`<=1`/`<=2`), 3-trial reliability bars, 5-bucket token cost accounting, stratified splits, and Cross-Model + Thinking-Off transfer matrices. **Bounded RLM Composition** (`pedacito/rlm_exec.py`) enables read-only `sub_query`/`map_chunks`/`chunk_text` inside `mcp_codemode`'s AST sandbox plus 3-stage decomposition-curriculum trajectories. **`pdc evolve`** automates code-level harness evolution with a filesystem archive (`.pedacito/evolve/`), Pareto accuracy-vs-context frontier, `min_delta` promotion gate, and non-overridable security lockouts. | [TECHNIQUES.md](TECHNIQUES.md) |

## What's new in 0.8.6

**v0.8.6** consolidates **v0.8.1–v0.8.6** into a unified release: unified thinking and reasoning controls across local and hosted providers, diff-gated external writes and dynamic local-service sandboxing, Plan-First Campaign Mode with a live GUI Cockpit, CPU-only semantic routing, and modular architecture and edit-trust polish:

| Feature | Summary | Docs link |
|---|---|---|
| **Unified Thinking & Reasoning Controls (v0.8.6)** | 3-layer capability registry (verified card → live server probe → family/provider DB), cross-server/provider wire adapters (Lemonade, Ollama, llama.cpp, LM Studio, vLLM, MLX-LM, Gemini, DeepSeek, Qwen, Anthropic, OpenAI) with 0 HTTP 400s, dynamic per-tab GUI dropdown with ceiling-clamp visibility, TUI `/think`, CLI `--think`/`--effort`/`profile:level`, and user-directed orchestrator policy. | [CONFIG.md](docs/CONFIG.md) |
| **Diff-Gated External Writes, Local Services & 2-Tier GUI (v0.8.5)** | `CAT_EXTERNAL_WRITE` diff-gated approval broker, Hard-Blocked Host Denylist, user-only `allowed_write_roots`, external `/undo` backups, `CAT_LOCAL_SERVICE` dynamic OS sandbox bind-mounts/loopback ports, and clean 2-tier GUI launch (`PySide6` desktop or default browser; `pywebview` & `--app` retired). | [SECURITY.md](docs/SECURITY.md#diff-gated-external-writes--host-denylist) |
| **Plan-First Campaign Mode & Live Cockpit (v0.8.4)** | Index-backed WP DAGs, git worktree & non-git checkpoint/VirtualWorkspace isolation, per-WP hybrid model routing, zero-tool-loop review packets, crash-proof `CampaignJournal`, GUI Campaign Cockpit with Pause/Take Over/Resume, and `--channels` alerts. | [CAMPAIGNS.md](docs/CAMPAIGNS.md) |
| **CPU-Only Semantic Routing (`pedacito[router]`, v0.8.3)** | Lazy-loaded `model2vec` EN/ES static-embedding router (zero GPU VRAM) with 3-tier advisory safety boundary and 260-prompt EN/ES routing benchmark. | [ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| **Architecture, Edit Trust & High-Contrast Polish (v0.8.1–v0.8.2)** | Modular package decomposition (`tools/`, `edits/`, `llm/transports/`, `gui/routes/`, `loop/phases/`), `SessionStore` consolidation, atomic review WAL, creation-aware & arrow-param-safe verification gates, Lemonade VRAM handoff for image generation, and universal WCAG AAA High-Contrast toggle across all 7 UI locales. | [CONTRIBUTING.md](docs/CONTRIBUTING.md) |

## What's new in 0.8.0

**v0.8.0** adds an Execution Trace Inspector, Creator Mode and a security-audit DAG, optional local voice and rate-limit auto-continue, End-of-Conversation Compaction with size-aware model bands, hosted cost minimization, a unified chat composer, and documentation and locale parity across all seven UI languages. Core installs stay pure Python 3.11+:

| Feature | Summary | Docs link |
|---|---|---|
| **Execution Trace Inspector (v0.8.0)** | The GUI Trace panel draws one run as a live span tree (turns, prompts, LLM calls, tools, gates, compactions, autopsy), with KV-prefix markers and redacted payloads. It reads local logs only. | [USAGE.md](docs/USAGE.md#execution-trace-inspector) |
| **Creator Mode & `pdc audit` (v0.8.0)** | `pedacito create-skill` writes a validated skill, command, hook or codemod, audited and evaluated before reload. `pedacito audit` runs a deterministic pre-scan, then the security-review DAG; `--fix` applies only selected findings inside an isolated worktree. `pedacito package eval` is an alias of `pedacito pkg eval`. | [USAGE.md](docs/USAGE.md#creator-mode-and-create-skill) |
| **Local voice & rate-limit auto-continue (v0.8.0)** | Optional `pedacito[voice]` dictation and `/voice` run fully offline; `whisper_cpp_bin` is trust-gated. `auto_resume_rate_limits` resumes a rate-limited hosted task when its cooldown ends. | [USAGE.md](docs/USAGE.md#local-voice) |
| **EoCC, SAC & size bands (v0.8.0)** | EoCC folds older turns into a deterministic handoff brief with a byte-identical `messages[0:2]` prefix. `tiers.py` sets the `<=14b`, `15b-39b`, `40b+` and `hosted` bands, keeping MoE total and active parameters apart. | [ARCHITECTURE.md](docs/ARCHITECTURE.md#eocc-and-sac-compaction) |
| **Hosted cost minimization (v0.8.0)** | `cost_optimization`, `service_tier`, `provider_plan` and `hosted_scratch_threshold_chars` keep the warm cache, spill verbose output, and never throttle a flat-rate plan. | [ARCHITECTURE.md](docs/ARCHITECTURE.md#hosted-cost-minimization-ladder) |
| **Unified chat composer (v0.8.0)** | One composer routes each message to Ask, Task, Auto or Plan, with mode pills, `/chat-mode`, and the **? Help** drawer. Read-only questions never edit files silently. | [USAGE.md](docs/USAGE.md#unified-chat-composer) |
| **Docs, locales & version hygiene (v0.8.0)** | All 14 new settings are documented and mirrored in EN and ES. The seven UI catalogs share one key set. The version is `0.8.0`. | [CONFIG.md](docs/CONFIG.md#v080-settings) |
| **Calibration, benchmark & desktop parity (v0.8.0)** | Automated calibration sync, stratified benchmark scorecards, Tailscale/LAN endpoint parity, and native desktop app polish across Windows, macOS, and Linux. | [USAGE.md](docs/USAGE.md#v080-features) |

## What's new in 0.7.0

**v0.7.0** adds trajectory curation and opt-in fine-tuning/distillation, open small-model leaderboard tooling, persistent prefix KV caching and speculative-decoding optimizations, Linux desktop hardening, live Settings calibration sync, How/Help hosted-model fixes, and permission-gated read-only external path access — while keeping core installs pure Python with zero ML or WebView bloat:

| Feature | Summary | Docs link |
|---|---|---|
| **Trajectory dataset, train & distill (v0.7.0)** | `pedacito dataset` filters, deduplicates, redacts and splits verified trajectories (`chatml`, `sharegpt`, `tool_calls`). `pedacito train` plans/runs optional-extra QLoRA fine-tuning (`unsloth`, `mlx`, `llama_factory`, `axolotl`) with license, VRAM and eval gates. `pedacito distill` runs cost-capped (`distill_max_cost_usd`) hosted-teacher distillation into verified local trajectories. | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Open small-model leaderboard (v0.7.0)** | `pedacito bench submit` packages redacted leaderboard entries (`pass@1`, first-apply-clean, tokens/solved, wall clock, KV-cache hit %, peak VRAM, `provenance_sha256`), imports `aider`/`opencode`/`claude-code`/`generic` JSON via `--import-harness`, renders `--table` comparisons offline, and ships `bench_container/` for clean-machine runs. | [USAGE.md](docs/USAGE.md#open-leaderboard-submissions) |
| **✦ Auto-delegate (specialist routing)** | Opt-in `auto_route_specialties` sends each task to the model profile whose `specialties` fit it best, switching at task boundaries. Toggle it with `--auto-delegate` / `--no-auto-delegate` (`--auto-route` / `--no-auto-route` remain working aliases) or the `/auto-delegate` TUI command (`/auto-route` alias). Separate from the chat-mode Auto-route pill. | [ARCHITECTURE.md](docs/ARCHITECTURE.md#specialist-auto-routing) |
| **Persistent prefix KV cache & inference opt (v0.7.0)** | Opt-in `kv_cache_persist` saves/restores llama.cpp slot KV caches (`<sha256[:16]>.bin` over `messages[0:2]`). Opt-in `draft_model`/`draft_profile` and `prefix_affinity_routing` add VRAM-checked speculative decoding with acceptance telemetry and prefix-affinity server routing; `pedacito profile --advise` recommends `-ngl`, `-ctk`/`-ctv`, `-fa` and `--n-cpu-moe` offline. | [ARCHITECTURE.md](docs/ARCHITECTURE.md#persistent-prefix-kv-cache-and-inference-optimization-v070) |
| **Linux desktop hardening (v0.7.0)** | `pedacito[desktop]` bundles the QtWebEngine backend on Linux, with a WebView preflight probe with clear diagnostics, Qt context-menu hardening, and automatic browser fallback. | [INSTALLATION.md](docs/INSTALLATION.md#install) |
| **Live calibration sync & `inkling` defaults (v0.7.0)** | GUI Settings streams live calibration status, adds a **Calibrate Multiple** profile picker across all 7 UI locales, and adds `inkling` model family/GGUF defaults. | [CONFIG.md](docs/CONFIG.md#persistent-prefix-kv-cache-and-speculative-decoding) |
| **How/Help hosted synthesis & layout (v0.7.0)** | `pedacito how` skips local `/models` preflight for hosted/native providers, normalizes `models/` prefixes, and fixes `#howPane` / `#composer` flex sizing. | [USAGE.md](docs/USAGE.md#built-in-help-pedacito-how) |
| **Read-only external path access (v0.7.0)** | `CAT_EXTERNAL_READ` gates explicit out-of-tree `read`/`find`/`grep` behind user-only `allowed_read_roots` (`USER_ONLY_FIELDS`) or the GUI/TUI/RPC Permission Broker, enforcing sensitive-file and symlink guards. | [SECURITY.md](docs/SECURITY.md#read-only-external-folders) |
| **External host-config editing & local services (v0.8.5)** | `CAT_EXTERNAL_WRITE` gates out-of-tree writes (such as host-app configs) behind diff-gated GUI/TUI/RPC approval, a hard-blocked Host Denylist, user-only `allowed_write_roots`, and preimage backups for `/undo`; `CAT_LOCAL_SERVICE` scopes local admin CLIs and `localhost:<port>` bridging dynamically inside the OS sandbox, alongside a clean 2-tier GUI launch (`PySide6` desktop or default browser). | [SECURITY.md](docs/SECURITY.md#diff-gated-external-writes--host-denylist) |

## What's new in 0.6.0

**v0.6.0** is a platform release. It moves the project index to SQLite with FTS5 search, adds multi-repo workspaces, declarative agent personas and resumable workflows, editor extensions over ACP, opt-in telemetry, managed team policy, shared model packs, more UI languages, high-contrast themes and a screen-reader mode:

| Feature | Summary | Docs link |
|---|---|---|
| **SQLite FTS5 index (v0.6.0)** | The project index lives in `.pedacito/index.db`, a SQLite WAL store with FTS5 full-text search over chunks. It is benchmarked at 100k files, and an incremental AST watcher re-indexes only the files that changed. A legacy `.pedacito/index.json` is detected and rebuilt into `index.db`. | [ARCHITECTURE.md](docs/ARCHITECTURE.md#v060-architecture) |
| **Multi-repo & monorepo workspaces (v0.6.0)** | `pedacito workspace init\|list\|status\|index` indexes in-tree members (pyproject.toml, package.json workspaces, Cargo.toml, go.work) and external sibling roots from `.pedacito/workspace.toml` (trusted with `pedacito trust`) or the `workspace_roots` setting. Symbols and imports resolve across repositories. | [USAGE.md](docs/USAGE.md#v060-features) |
| **Personas & workflow DAGs (v0.6.0)** | `--persona NAME` on `ask` and `chat` loads a Markdown persona, which can only narrow permissions, tools and budgets. `pedacito workflow list\|validate\|run\|resume\|status` runs specs from `.pedacito/workflows/` with atomic per-node checkpoints, one shared budget and resume. Mutating nodes need an active OS sandbox. | [USAGE.md](docs/USAGE.md#v060-features) |
| **Campaigns (v0.8.4)** | `pedacito campaign plan\|approve\|run\|resume\|gate\|pause\|takeover\|restore\|rescue\|status\|list\|report\|self-check` turns a multi-part goal into an approved work-package DAG with per-package checkpoints, mutex locks, budgets and crash-safe journals under `.pedacito/campaigns/`. `run --channels NAME` relays gate, failure and completion alerts to configured channels; editable in-place self-hosting campaigns need `--allow-unsafe-self-edit`. | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Editor extensions over ACP (v0.6.0)** | Thin VS Code and Zed extensions wrap `pedacito acp` (JSON-RPC 2.0). `extensions/acp-registry/pedacito.json` is the ACP registry entry. None of the TypeScript ships in the Python wheel. | [ARCHITECTURE.md](docs/ARCHITECTURE.md#v060-architecture) |
| **Opt-in OpenTelemetry (v0.6.0)** | Off by default. With `otel_enabled`, Pedacito exports scrubbed OTLP/HTTP JSON traces asynchronously and best effort. The endpoint cannot carry credentials, headers come from the environment variable named in `otel_headers_env`, and prompt text is sent only with `otel_include_prompts`, still scrubbed for secrets. | [CONFIG.md](docs/CONFIG.md#v060-settings) |
| **Managed team policy (v0.6.0)** | An administrator's policy file sets an immutable upper bound that project, workspace and persona policy cannot exceed. Pedacito never writes it. It is read from `PEDACITO_MANAGED_POLICY` or the system path (`%PROGRAMDATA%\pedacito\managed_policy.toml` on Windows), and capped at 1,000,000 bytes. | [SECURITY.md](docs/SECURITY.md#v060-trust-boundaries) |
| **Shared model packs (v0.6.0)** | `pedacito models pack export\|import\|list` moves model profiles and calibration cards between machines. Use `--pack-profile NAME` (repeatable), `--out FILE` on export and `--apply` on import. Credentials and secret keys are stripped on export. | [USAGE.md](docs/USAGE.md#v060-features) |
| **Community UI locales (v0.6.0)** | The interface adds **FR, DE, PT-BR, JA and ZH** catalogs. They cover UI strings only; full docs stay in EN and ES. Choose a language with `--lang`, `/lang`, `PEDACITO_LANG` or the `language` setting. | [CONTRIBUTING.md](docs/CONTRIBUTING.md#community-locales-versus-full-doc-mirrors) |
| **High-contrast themes (v0.6.0)** | The `high_contrast_dark` and `high_contrast_light` GUI themes (`gui_theme`) meet WCAG AAA text contrast of 7:1 or higher. | [CONFIG.md](docs/CONFIG.md#v060-settings) |
| **Screen-reader TUI (v0.6.0)** | `pdc tui --screen-reader`, `ACCESSIBLE=1`, `PEDACITO_SCREEN_READER=1` or `screen_reader_mode` gives linear output: no frame, no box art, no ANSI color, cp1252-safe, with `[STATUS]`, `[TOOL]`, `[DIFF]`, `[PERMISSION]`, `[ERROR]` and `[ANSWER]` tags. `/a11y on\|off\|status` toggles it in a running TUI. | [USAGE.md](docs/USAGE.md#v060-features) |

## What's new in 0.5.4

**v0.5.3** and **v0.5.4** ship together in one release, **0.5.4**. It adds session search and retention, worktree merge-back, GPU lease wait telemetry, a busy-session prompt queue, multi-session GUI tabs, the TUI `Ctrl+K` switcher, Auto-loop verification fixes, and shareable Debug Reports:

| Area | What changed | Reference |
|---|---|---|
| **Session search & management (v0.5.4)** | `pdc sessions` gains `search` (`-q`/`--search`, `--scope`, `--branch`, `--from-pr`), `rename`, `pin`/`unpin`, `archive`/`unarchive`, and `--archived`/`--pinned`. The SQLite FTS5 SessionStore v2 indexes redacted turns and titles. | [USAGE.md](docs/USAGE.md#sessions-find-pin-archive-and-clean-up) |
| **Session retention (v0.5.4)** | `pdc sessions gc` auto-archives stale unpinned sessions (`session_auto_archive_days`, default `30`), compacts bulky old tool output (`session_tool_output_gc_days`, default `14`) and prunes old scratch logs (`scratch_max_age_days`, default `7`). `0` disables each rule. | [CONFIG.md](docs/CONFIG.md) |
| **`@session:<id>` and `/context import` (v0.5.4)** | Import a closed session's redacted summary and decisions, not its raw turns, so the prompt stays small and the KV-cache prefix is kept. | [ARCHITECTURE.md](docs/ARCHITECTURE.md#v054-session-search-worktree-lifecycle-and-multi-session-gui) |
| **Worktree merge-back & pruning (v0.5.4)** | `pdc sessions worktree diff\|merge\|cherry-pick\|delete` and `pdc sessions prune-worktrees`, `/worktree` in the TUI, and GUI Worktrees controls. Merges refuse a dirty checkout or secrets in the diff. Pruning removes only worktrees whose owning PID is dead. | [SECURITY.md](docs/SECURITY.md#session-store-worktree-lifecycle-and-prompt-queue-v054) |
| **GPU lease wait banner (v0.5.4)** | `ModelLeaseManager` reports wait state and `lease_waiting` events, shown as a banner in the GUI and TUI until the lease is granted. | [ARCHITECTURE.md](docs/ARCHITECTURE.md#v054-session-search-worktree-lifecycle-and-multi-session-gui) |
| **Multi-session GUI & prompt queue (v0.5.4)** | Persistent session tabs and a sidebar with attention badges, one-click per-session model or profile overrides, and a busy-session prompt queue (GUI drawer, TUI `/queue`). | [USAGE.md](docs/USAGE.md#session-tabs-switcher-queue-and-worktrees-v054) |
| **TUI `Ctrl+K` switcher (v0.5.4)** | `Ctrl+K` opens a fuzzy session switcher (it replaces the old kill-to-end-of-line binding). `Ctrl+L` still repaints. | [USAGE.md](docs/USAGE.md#session-tabs-switcher-queue-and-worktrees-v054) |
| **Windows sandbox diagnostics (v0.5.3)** | `_run_windows_sandboxed()` now propagates spawn errors (`_err`) and names the missing binary or shell builtin on `CreateProcessAsUserW` `winerror 2`, while clamping run deadlines before dispatch. | [SECURITY.md](docs/SECURITY.md#the-os-sandbox) |
| **Auto-loop verification reliability** | `_infer_task_checks()` ignores carried-over investigation/failure prose and restores inferred `verify_tests`/`verify_dom` flags after each task; `_evidence_hint()` and `planner.generate_tasks()` gate visual/browser tasks when `allow_browser`/`allow_screenshots` are off; post-edit evidence misses route through `procedural_rerun()` and retire environment blockers cleanly as unverified. | [ARCHITECTURE.md](docs/ARCHITECTURE.md#engine-overview) |
| **Shareable Debug Report (`pdc debug-report` & GUI)** | Collects bounded `.pedacito/` state + offline toolchain probe, redacts secrets, auth headers, usernames and home paths, runs an optional 4B-safe 4-category diagnosis rubric, and exports a standardized 5-section Markdown report via CLI or the GUI **Debug Report** modal (**Copy Markdown** / **Save .md** — strictly manual share, zero auto-send). | [USAGE.md](docs/USAGE.md#debug-report-a-shareable-redacted-report) |

## What's new in v0.5.2

Consolidated release combining **v0.5.0** (modular architecture & startup performance), **v0.5.1** (persistent sessions, Plan Mode, goal loop, blackboard & multi-language gates), and **v0.5.2** (SDKs, CI workflows, MCP 2.0, web search, taint mode, registries, review artifacts, desktop shell, remote PWA, model adaptation & stratified scorecard):

| Feature | What you get | Read more |
|---|---|---|
| **Modular core & faster startup (v0.5.0)** | `config`, `llm`, `loop`, `cli`, and `tui` split into focused internal subpackages behind 100% compatible shims, plus native ES module GUI views (`chat`, `plan`, `review`, `agents`) with zero build step and zero Node.js. Strict lazy-loading (`tree-sitter`, `requests`, `playwright`, `Pillow`, `keyring`, `PySide6`), hot-path caching, single-pass checkpoints, quality gates, and `perf_budget.json` startup/prompt ceilings. | [CONTRIBUTING.md](docs/CONTRIBUTING.md#codebase-map) |
| **SessionStore, Plan Mode & goal loop (v0.5.1)** | Persistent SQLite `SessionStore` with branching/tree rendering, interactive Plan Mode (`pdc plan`, `/plan`, GUI Plan pane), `context_manager` folding, concurrent read batching, continuous `goal_loop` (`pdc goal`), `auto-classified` approvals, daemon blackboard messages/locks, `--channels` permission relay, and deterministic multi-language gates (Python, TS/JS, Rust, Go). | [USAGE.md](docs/USAGE.md#sessionstore-branching-and-resume) |
| **Python & JS SDKs + conformance (v0.5.2)** | `pedacito.sdk` ships synchronous `PedacitoClient` and asyncio `AsyncPedacitoClient` over `pedacito rpc`; `sdks/js/` is a zero-dependency external ESM client for Node 18+. Protocol `0.5.2` keeps every 0.4.0 frame and adds `sdk_conformance`, verified by a shared versioned fixture. | [USAGE.md](docs/USAGE.md#ci-helpers-pr-watching-and-the-sdks) |
| **CI helpers & post-PR watcher (v0.5.2)** | `pdc issue`, `pdc review`, `pdc fix-ci`, and `pdc pr --watch` plus GitHub Actions / GitLab CI recipes. `pr --watch` polls checks and review comments, stages bounded fixes in an isolated worktree, and writes `.pedacito/pr_watch/<pr>/proposal_<id>.json` without ever running `git push`. | [USAGE.md](docs/USAGE.md#ci-helpers-pr-watching-and-the-sdks) |
| **MCP 2.0, web search & taint mode (v0.5.2)** | MCP `2025-03-26` with OAuth 2.1 + PKCE keyring refresh, `tool_search` deferred loading (≤4 active tools), risk annotations, opt-in sampling/elicitation, and `pdc mcp serve`. Pluggable `web_search` (`searxng`, `brave`, `tavily`, `exa`, `google`, `deepseek`, `ddg`) with SSRF pinning + citations, paired with `taint_mode` quarantine for untrusted observations. | [SECURITY.md](docs/SECURITY.md#mcp-20-pluggable-web-search-and-taint-quarantine-v052) |
| **Static registries & review artifacts (v0.5.2)** | `pdc pkg search` and `pdc pkg registry list\|add\|remove\|sync` verify tree SHA-256 and capability audits before installing. Interactive HTML/SVG review artifacts (`diff_heatmap`, `coverage`, `diagram`) render in an opaque-origin sandboxed iframe in the GUI and embed via `pdc export --include-artifacts`. | [USAGE.md](docs/USAGE.md#package-registries) |
| **Standalone desktop app (v0.5.2)** | `pip install "pedacito[desktop]"` and `pdc gui` open a native PySide6 (QtWebEngine) shell on Windows, macOS and Linux with native file/folder pickers, drag-and-drop paths, and pop-out windows; `pdc gui --browser` forces the browser GUI, and the desktop shell falls back automatically when unavailable. | [INSTALLATION.md](docs/INSTALLATION.md#install) |
| **Secure remote workspace & mobile PWA (v0.5.2 / WP-91001)** | `pdc serve --host ADDR --allow-remote --tls-self-signed` serves the web GUI/PWA over TLS with one-click Pair Phone (auto-detected LAN/Tailscale address-only QR + short-lived 6-digit single-use code, no secrets in URLs), short-lived HMAC tokens, CSRF, per-IP rate limiting, paired-device listing/revocation (`pedacito remote pair\|devices\|revoke`), and strict view-only companion sessions by default (permission responses, writes and shell actions return 403); `pdc connect user@host:/project` opens an argv-only SSH tunnel. | [SECURITY.md](docs/SECURITY.md#secure-remote-workspace--mobile-pwa) |
| **Model adaptation & stratified scorecard (v0.5.2)** | `pdc tune --from-traces` analyzes redacted trajectories to propose `.md`/`.txt` skill/prompt diffs (never mutating `.py` code) gated by a statistical holdout guard; `pdc bench --scorecard` and `pdc scorecard render` produce stratified `scorecard.json` metrics across `4b-9b`, `24b-32b-moe`, and `hosted-frontier` on Python, TS/JS, Rust, and Go. | [USAGE.md](docs/USAGE.md#model-adaptation-and-the-stratified-scorecard) |

Full notes: [CHANGELOG.md](CHANGELOG.md#v052--2026-11-29).

## What's new in v0.4.2

| Feature | What you get | Read more |
|---|---|---|
| **Optional extras provisioner** | `pedacito deps` shows each optional extra's installed/version state and installs one (`pedacito deps install vision --yes`), via `pipx inject` or `pip install`, always after confirmation and never through a shell. The GUI Settings dialog lists the same extras with a preview. | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Default projects folder** | `default_projects_dir` makes `pedacito new NAME`, the TUI `/new` and the GUI folder browser open new projects in one place. | [CONFIG.md](docs/CONFIG.md) |
| **Stale-only recalibration** | A **Re-calibrate Stale Only** button and compact profile-card chips (Fresh/Stale/Uncalibrated, tok/s, edit-clean%) re-measure only the local models whose card is missing or stale. | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Local cron scheduler** | `pedacito schedule` runs local, cron-style tasks (`list`, `add`, `remove`, `run-once`, `start`) from a per-user `schedules.json`. Every run is worktree-isolated, D14 sandbox-gated and budget-capped. | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Debounced file watcher** | `pedacito watch` runs a task when matching files change, with a configurable debounce. The `os.scandir` snapshotter skips `.git/`, `.pedacito/`, `node_modules/`, `.venv/`, sensitive files and symlinks, and each triggered run goes through the same worktree + sandbox + budget guard. | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Agent personas & workflow DAGs** | `pedacito workflow list\|validate\|run\|resume\|status` runs inert TOML/YAML DAGs from `.pedacito/workflows/` with declarative `.pedacito/agents/*.md` personas, bounded parallel helpers and blackboard handoffs. `--persona NAME` applies a persona to `ask`/`chat`; a persona can only narrow permissions, tools and budgets. State is redacted and resumable per node under one shared cost/time budget. | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Multi-repo & monorepo workspaces** | `pedacito workspace init\|list\|status\|index` discovers in-tree monorepo members (`pyproject.toml`, `package.json`, `Cargo.toml`, `go.work`) and trusted external roots from `.pedacito/workspace.toml`, indexes each root separately, and resolves cross-repo imports/symbols through repo-qualified `alias::rel` keys. Per-package policies can only narrow the workspace policy. | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Desktop & webhook notifications** | `notify_desktop`, `notify_bell`, `notify_gui` and `notify_webhook_url` fire on done/failed/permission/budget events (redacted, desktop tools only). | [CONFIG.md](docs/CONFIG.md) |
| **Prompt recipes** | `pedacito recipe list\|show\|run` runs bundled `review-pr`, `add-tests`, `fix-lint` and `explain-arch` prompts, or your own `.pedacito/recipes/*.toml`; `--var K=V` fills placeholders and `--dry-run` prints offline. | [USAGE.md](docs/USAGE.md#prompt-recipes) |
| **Bounded evidence & recipes** | `pedacito evidence impact\|failure\|completion\|recipes` produces cited, read-only evidence over `pedacito/evidence-v1`: change impact, sanitized failure extraction, completion checks, and selectable evidence recipes. The agent gets the same primitives as gated actions. | [USAGE.md](docs/USAGE.md) |
| **Redacted doctor bundle** | `pedacito doctor --bundle [OUT_ZIP]` writes a deterministic diagnostic ZIP with the environment, sandbox, extras, profiler snapshot and last five events, all redacted; no source, `.env` or raw secret is included. | [SECURITY.md](docs/SECURITY.md#prompt-recipes-doctor-bundles-and-safe-mode-v042) |
| **Safe mode** | `pdc --safe-mode <command>` forces plan permissions and disables shell, writes, MCP, web, hooks, skills and project instructions; config files and `PEDACITO_*` cannot weaken it. | [CONFIG.md](docs/CONFIG.md#safe-mode-safe_mode---safe-mode) |
| **Lean prompts & idle compaction** | `prompt_profile = "lean"` keeps the system prompt and tool schema small (about 490 to 830 tokens against a 1,450-token budget in the quality gate); `idle_compact_seconds` compacts an idle session's context. | [CONFIG.md](docs/CONFIG.md) |
| **Guided setup & offline bundles** | `pdc setup` runs a guided first-run wizard; `pdc models pull` and `pdc models serve` need explicit consent. `pdc bundle` builds an air-gapped bundle, and `pdc setup --offline` installs from it. | [INSTALLATION.md](docs/INSTALLATION.md#offline-bundle-air-gapped) |
| **Agent View & background runs** | `pdc agents` and `pdc sessions`, plus the GUI Agent View, list live sessions. `--background` runs a task in its own worktree, capped by `max_parallel_sessions`. | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Package System v1** | `pdc pkg` manages packages with a lockfile and a capability audit. `pdc trust --package` pins a manifest. Custom commands take `$ARGUMENTS` and `@file`, `/reload` reloads them, and four starter packs ship with Pedacito. | [USAGE.md](docs/USAGE.md#local-packages-and-custom-commands) |
| **Importers & nested instructions** | `pdc import` dry-runs Claude, OpenCode, Pi and Cursor configuration, plus `AGENTS.md`, `CLAUDE.md`, `SKILL.md`, custom prompts and MCP definitions with conflict preview, credential/grant refusal and offline rollback. Path-scoped `AGENTS.md`, `CLAUDE.md` and `GEMINI.md` apply to the files beneath them. | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Rationale project recipes** | `pedacito recipes` promotes a verified fix into an inspectable, versioned project recipe carrying `problem -> fix -> verification rationale`, model tier/version, prerequisites, scope, `source_sha` and rollback metadata. Relevant active recipes are suggested quietly; repo changes or model upgrades flag stale recipes. | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Rules to deterministic sensors** | `pedacito rules promote-sensor` turns recurring review/style/architecture rules into deterministic fail-closed pytest/ruff/typecheck sensors that run offline, keeping `AGENTS.md` concise. | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Export, context & history** | `pdc export --format html\|md\|json` writes redacted exports; `pdc context` and `pdc history` are new commands. | [SECURITY.md](docs/SECURITY.md#trajectory-export) |
| **Quality gates & supply chain** | `python scripts/quality_gate.py --all` checks dead code, startup time and prompt budgets in CI. `pdc redteam` runs a deterministic red-team suite. Releases ship a CycloneDX SBOM through a Sigstore/SLSA workflow. | [CONTRIBUTING.md](docs/CONTRIBUTING.md#continuous-quality-gates) |

## What's new in v0.4.0

| Feature | What you get | Read more |
|---|---|---|
| **Isolated sessions** | Concurrent sessions in one process share no config, index, events, permissions or budgets | [ARCHITECTURE.md](docs/ARCHITECTURE.md#v040-session-isolation-daemon-and-parallel-subagents) |
| **Permission modes & approvals** | `permission_mode` (plan, ask, accept-edits, workspace-write, danger) and `approval_policy`; a project's `.pedacito/policy.toml` only narrows, and only when trusted | [SECURITY.md](docs/SECURITY.md#sensitive-artifacts-policy-trust-and-approvals-v040) |
| **Windows sandbox** | Commands run in a Job Object with a restricted token (`win_restricted`); unattended runs without a sandbox are refused | [SECURITY.md](docs/SECURITY.md#pillar-3-least-privilege-execution) |
| **Session daemon** | `pedacito daemon` is a token-protected loopback service with per-session event replay | [USAGE.md](docs/USAGE.md#the-cli-at-a-glance) |
| **Parallel subagents** | `subagent_max_parallel` bounds concurrent subagents; read-only roles stay read-only | [CONFIG.md](docs/CONFIG.md) |
| **Package manifest** | `pedacito-package.toml` declares what an extension or skill package needs | [SKILLS_AND_TOOLS.md](docs/SKILLS_AND_TOOLS.md#package-manifests-pedacito-packagetoml) |
| **Prompt budget inspector** | `pedacito prompt --explain --last` and the GUI **Prompt** tab show each request section's order, token count, counting method, hash and kept/pruned state. Reports store hashes/counts, never prompt text; `--compare RUN_ID` diffs ids/hashes/counts | [USAGE.md](docs/USAGE.md#inspecting-the-prompt-budget) |
| **Shareable debug report** | `pedacito debug-report` (and `pdc debug-report`) writes one standardized, redacted Markdown report: environment, failure timeline, classified findings, a suspected harness-vs-environment cause and redacted evidence. Secrets, auth headers, usernames and home paths are masked locally. The GUI **Project ▾ → Debug Report…** modal offers Copy Markdown and Save .md. Nothing is sent automatically; you share it yourself | [USAGE.md](docs/USAGE.md#debug-report-a-shareable-redacted-report) |

Full notes: [CHANGELOG.md](CHANGELOG.md#v040--2026-11-26).

## What's new in v0.3.3

| Feature | What you get | Read more |
|---|---|---|
| **Agent Client Protocol bridge** | `pedacito acp` speaks JSON-RPC 2.0 over stdio for editors and agent hosts: `session/new`, `session/prompt` with text, `@file` and image blocks, streamed `session/update` events and `session/request_permission`. It wraps the same warm engine as `rpc`, which gains `--events` and `--describe`. | [ACP bridge](docs/USAGE.md#acp-agent-client-protocol-bridge) |
| **Headless session daemon** | `pedacito daemon` keeps one warm index and the model leases in a loopback-only HTTP/SSE server with isolated workspace sessions, bearer-token auth, attach/detach, permission and review routing, and clean quiesce/shutdown. `pedacito daemon status` exits 0 offline. | [CLI at a glance](docs/USAGE.md#the-cli-at-a-glance) |
| **Background supervision** | `ask`/`auto`/`new --background` submits the task to the daemon (worktree-isolated by default, bounded by `max_parallel_sessions`) and prints the session id immediately; `pedacito agents` and `pedacito sessions` supervise the live sessions with list/attach/steer/cancel/diff. | [CLI at a glance](docs/USAGE.md#the-cli-at-a-glance) |
| **Rich zero-dependency TUI** | Inline syntax-highlighted diffs, collapsible tool-call cards (`Ctrl+O`, `/expand`, `/collapse`), an `@` fuzzy picker for files, symbols and images, and clickable SGR mouse zones for the language switch, sidebar tabs and scrollbar. | [`tui`](docs/USAGE.md#tui-split-screen-terminal-session) |
| **Local, LAN & Tailscale endpoints** | One locality rule covers loopback, `.local`, RFC 1918, Tailscale/CGNAT (`100.64.0.0/10`), link-local and IPv6 ULA. Local cards without a calibrated temperature are marked stale for recalibration. | [Local endpoints](docs/CONFIG.md#local-lan-and-tailscale-endpoints) |
| **Small-model & sparse-MoE upgrades** | `tool_mode = "plain"` (plain-word gather steps, A/B-tested by `calibrate`), an opt-in `proactive_escalation` router, shadow-tested `best_of`, and an interleaved pre-stop verifier. Oversized tool output spills to `.pedacito/scratch/`, which the model can read but never write. | [Configuration](docs/CONFIG.md#configuration-reference) |
| **Guided git, hardened** | `pedacito commit` and `pedacito pr` run a secret pre-flight scan before every commit and PR, never push or force-push, and are shared by the TUI `/git` and the GUI Git drawer. `undo` refuses to rewind past a moved git HEAD without `--force`. | [Git and pull requests](docs/USAGE.md#git-commit-and-pull-requests) |
| **Reliable runs & CLI polish** | Pre-run checkpoints for divergent trees, `restore --checkpoint`, offline tree-sitter fallback with `parsers prefetch`, `pedacito diag`, `models --profile/--model`, `new --no-complex`, honest partial-batch semantics and a hard `--max-minutes` clamp. | [Offline parsers and diag](docs/USAGE.md#offline-parsers-parsers-prefetch-and-diag) |
| **Deterministic codemods** | `pedacito codemod list/preview/apply` runs one of 13 AST/tokenizer recipes (imports, print→logger, constant, annotation, parameter, try/context, move symbol/file, deprecated, re-export) with no model call. Preview is the default and writes nothing; apply needs `allow_write` and lands one atomic, snapshotted transaction. The agent gets the same catalogue as a gated `codemod` action. | [Deterministic codemods](docs/USAGE.md#deterministic-codemods) |
| **GUI hardening** | Partial-hunk review sign-off with per-hunk provenance, persistent thread cards, deterministic `/compact` handoffs, a responsive narrow layout, and quiet client disconnects. | [Review page](docs/USAGE.md#review-page) |
| **Windows PowerShell 5.1 note** | On PowerShell 5.1, `2>&1` wraps stderr lines as error records; use `2>$null` for clean JSON output. | [Windows stderr](docs/USAGE.md#windows-powershell-51-capturing-stderr-21) |

## What's new in v0.3.2

| Feature | What you get | Read more |
|---|---|---|
| **Interleaved execution** | `execution_mode` picks `two_phase`, `interleaved` or `auto`. Interleaved runs keep one native tool-calling conversation (OpenAI `tool_calls`, Anthropic `tool_use`, JSON fallback, and Qwen3.5/3.8 / Strata XML `<tool_call>`), with dry runs staged in a shadow workspace. Set it per run with `--execution-mode`, or live with the TUI `/mode`. | [Configuration](docs/CONFIG.md) |
| **Native Gemini & OpenAI Responses** | `gemini_native` (on by default) uses Google's `generateContent`; `openai_responses` uses `/v1/responses` for o3, o4 and GPT-5 reasoning models. | [Configuration](docs/CONFIG.md) |
| **Three-tier model catalog & keychain** | Provider metadata, a 24 h `models.dev` cache and a built-in table supply context windows and prices. `pedacito models refresh` forces an update. `api_key_keyring` reads your OS keychain once `pedacito[keyring]` is installed. | [Configuration](docs/CONFIG.md) |
| **Strata / Avalon onboarding & coexistence** | A one-step preset at port 8080, an API key field in the scan, `STRATA_API_KEY` fallback, an **API key required** badge, and synchronous Lemonade ↔ Strata auto-evict across GUI, TUI and CLI. | [Model server setup](docs/INSTALLATION.md#model-server-setup) |
| **Live RAM/VRAM badge & pairing panel** | The GUI hardware badge refreshes every 3 seconds and is pushed live. Local GPU VRAM is auto-detected on baseline reset/loopback scans while LAN profiles stay client-independent. The Dual-GPU / Scout + Architect Pairing panel starts collapsed. | [GUI workspace](docs/USAGE.md) |
| **Hunk review & project shell rules** | Accept individual hunks in the Changes pane. **Allow in this project** saves a narrow shell rule (`shell_allowlist_by_project`) for the current project only. | [Review page](docs/USAGE.md#review-page) |
| **Guided git & pull requests** | `pedacito commit` scans the staged diff for secrets and commits locally, and `pedacito pr` drafts a grounded title/body and opens it with `gh`. Both never push. The TUI `/git` and the GUI **Git** drawer use the same pre-flight. | [Git and pull requests](docs/USAGE.md#git-commit-and-pull-requests) |
| **GGUF calibration, temperatures & creative sway** | Calibration infers base families for custom fine-tunes from runtime/GGUF headers (or cached HF metadata over LAN), adds a Quick/Full GUI mode picker, surfaces calibrated temperatures in Settings/`config --check`, and adds relative `creative_temperature_delta` sway. | [Configuration](docs/CONFIG.md) |

## What's new in v0.3.1

| Feature | What you get | Read more |
|---|---|---|
| **Bilingual EN / ES UI, TUI & docs** | Switch the GUI with the EN/ES top-bar toggle, the TUI with `F3` or `/lang`, the CLI with `--lang es` or `PEDACITO_LANG`. `llm_reply_language` controls the language of the model's explanations. Every guide has a Spanish edition. | [Language & localization](docs/CONFIG.md#language--localization-language-llm_reply_language) |
| **Local packages & custom commands** | Manage local packages with `pdc pkg install PATH`, `pdc pkg audit NAME`, `pdc pkg list`, and `pdc pkg uninstall NAME`. Package code is not imported; reviewed manifests can be pinned with `pdc trust --package NAME_OR_PATH`. The TUI supports package command templates as `/NAME` and refreshes metadata with `/reload`. | [Local packages](docs/USAGE.md#local-packages-and-custom-commands) |
| **Advanced system profiling & auto-tune** | `pedacito profile` shows a vendor-neutral RAM/VRAM snapshot with a source per number (Linux sysfs, NVIDIA `nvidia-smi`, macOS `vm_stat`, Windows `winapi`), a cached prefill/generation probe and the active profile's tuning. `auto_tune = true` (opt-in) fits context, retrieval budgets and timeout to free memory; missing telemetry makes it abstain, and existing configs do not change. | [System profiling and auto-tune](docs/CONFIG.md#advanced-system-profiling-and-auto-tune) |
| **Context-aware auto-update** | A quiet, opt-out release check: one anonymous PyPI GET at startup (2 s timeout, cached 24 h), a dismissible GUI banner with a streamed upgrade and Restart, `pdc update --run`, and the TUI `/update`. The command matches your install method (pipx, venv, pip --user, or git for editable checkouts). `check_for_updates = false` keeps Pedacito fully offline. | [Upgrading](docs/INSTALLATION.md#upgrading) |
| **Local image generation** | `pedacito image` and the GUI/TUI `/image` generate images on a local Lemonade Server, with calibration for image models. | [Local image generation](docs/USAGE.md#local-image-generation) |
| **Multimodal image input** | Send PNG/JPEG/WebP/GIF to a vision model: `--image PATH`, GUI paste/drag-drop/`📎 Attach`, TUI `/attach` (4 images, 10 MB each). | [Multimodal chat input](docs/USAGE.md#multimodal-chat-input) |
| **Native Anthropic prompt caching** | `anthropic_native = true` (default) uses `/v1/messages` with explicit `cache_control` breakpoints, `5m`/`1h` TTLs, native thinking, tools and images. | [Hosted prompt caching](docs/CONFIG.md#hosted-prompt-caching) |
| **TUI multi-line composer** | `Shift+Enter`, `Alt+Enter`, `Ctrl+J` or a trailing `\` add newlines; bracketed paste keeps pasted blocks intact. | [`tui`](docs/USAGE.md#tui-split-screen-terminal-session) |

## What's new in v0.3.0

| Feature | What you get | Read more |
|---|---|---|
| **Cross-server VRAM manager** | Treats all your local model servers as one pool. It shows which models are resident, loads and unloads them through each runtime's API, and evicts other servers before a run. | [Server lifecycle manager](docs/ARCHITECTURE.md#server-lifecycle-manager) |
| **Strata local-moe** | Tiered mixture-of-experts servers (Strata, Avalon) get their own execution profile: larger reply budgets, a 10-minute timeout and one stream at a time. | [local-moe tier](docs/ARCHITECTURE.md#execution-profiles-and-the-local-moe-tier) |
| **SSE streaming** | Tokens stream live over server-sent events, with a live reasoning drawer, a per-call heartbeat and a near-instant Stop. | [Live telemetry](docs/USAGE.md#live-telemetry) |
| **Security Guard** | Scans for secrets before any hosted request (`sk-`, `pypi-`, `ghp_`, AWS and Google keys, PEM private keys), keeps sensitive files out of the model's reach, asks before risky actions, and runs commands in an OS sandbox. | [Security guide](docs/SECURITY.md) |
| **Custom themes** | Ten-token color schemes shared by the GUI and the TUI. Eleven presets (including `high_contrast_dark` and `high_contrast_light`), your own saved schemes, and a per-project pin. | [Color schemes](docs/CONFIG.md#color-schemes) |
| **`@` pinning** | Write `@file.py` or `@Class.method` in a prompt to pin that exact code into every phase of the run. | [Pinning context](docs/USAGE.md#pinning-context-with-) |
| **Checkpoint tree** | Every run is checkpointed. Inspect each change as a unified diff, then roll back with `pdc undo` or `pdc checkout`. `pedacito tree` renders the branching session tree. | [Checkpoints and rollback](docs/SECURITY.md#pillar-4-immutable-audit-trail-and-time-travel) |
| **Hybrid routing** | A strong architect model plans a task and a fast local editor implements it. On one GPU, the architect's server is evicted between the two stages. | [Hybrid routing](docs/ARCHITECTURE.md#hybrid-routing-an-architect-plans-an-editor-implements) |

</details>

## Contributing

Issues and pull requests are welcome; please open an issue before a large PR. See
[docs/CONTRIBUTING.md](docs/CONTRIBUTING.md). The project website is
[pedacito.dev](https://www.pedacito.dev), and the maintainer can be reached at
contact@pedacito.dev. Report security issues privately, as described in
[docs/SECURITY.md](docs/SECURITY.md#reporting-a-vulnerability).

## License

Copyright © 2026 Dave Posocco. Pedacito is licensed under the
[GNU Affero General Public License, version 3 only](LICENSE) (`AGPL-3.0-only`).
If you modify Pedacito and let users interact with your modified version over a
network, you must prominently offer those users its corresponding source at no
charge. See section 13 of the license. See [third-party notices](THIRD_PARTY_NOTICES) for bundled libraries.
