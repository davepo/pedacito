🌐 **English** | [Español](es/USAGE.md)

# Usage

This guide covers day-to-day use of Pedacito: a first run, the browser GUI, the command line, the
interactive and autonomous modes, and how to pin context into a task. For installing, see
[INSTALLATION.md](INSTALLATION.md). For settings, see [CONFIG.md](CONFIG.md). For the security
model and how to undo an autonomous run, see [SECURITY.md](SECURITY.md).

To extend Pedacito with skills, MCP servers, hooks and prompt overrides, see
[SKILLS_AND_TOOLS.md](SKILLS_AND_TOOLS.md). To work on Pedacito itself, see
[CONTRIBUTING.md](CONTRIBUTING.md).

Step-by-step walkthroughs with the output you should expect are in
[../QUICKSTART.md](../QUICKSTART.md). Choosing and tuning models is in
[../MODEL_GUIDE.md](../MODEL_GUIDE.md).

## Quickstart in 60 seconds

1. **Start a model server.** Load a model in LM Studio, Ollama, Lemonade, or
   llama.cpp. A hosted API works too, if you have a key.
2. **Install** from PyPI (requires Python 3.11+). Add the browser and vision extras
   if you want them, or see [Install](INSTALLATION.md#install) for pipx and source installs:

   ```bash
   pip install pedacito                     # Windows: py -m pip install pedacito
   ```

3. **Pick your way in.**

   **In the browser:**

   ```bash
   pedacito gui ~/code/your-project
   ```

   Open **Settings → Model discovery**, click **Scan local servers**, tick the
   models you want, and import them. Then ask for a change in **Task/Edit**.

   **In the terminal:**

   ```bash
   pedacito models scan                       # find servers, write a profile per model, measure each one
   pedacito ask ~/code/app -t "make the retry count configurable"   # dry run: shows a diff, writes nothing
   pedacito ask ~/code/app -t "make the retry count configurable" --review   # side-by-side page, you sign off
   ```

Step-by-step versions, with what you should see at each point, are in
[../QUICKSTART.md](../QUICKSTART.md).

## Switching language (EN | ES)

Pedacito's interface is available in English and Spanish, and in community translations for French, German, Brazilian Portuguese, Japanese and Chinese ([details](#interface-languages)). Switch it where you work:

| Surface | How |
|---|---|
| GUI | The **EN \| ES** switcher in the top bar; the choice is saved to `language`. |
| TUI | `F3` toggles EN/ES, or `/lang CODE` picks any interface language (`en`, `es`, `fr`, `de`, `pt-br`, `ja`, `zh`). |
| CLI | `pedacito --lang es ...`, or `PEDACITO_LANG=es` (alias `PEDACITO_LANGUAGE`). |
| Config | `language = "es"` and `llm_reply_language = "match_ui"` (see [CONFIG.md](CONFIG.md#language--localization-language-llm_reply_language)). |

`llm_reply_language` only changes the language of the model's prose explanations. In the TUI,
`/profiles` lists every configured profile, and `/profile NAME` switches to one.

## What you get

| Area | What it does | Read more |
|---|---|---|
| **Small-model techniques** | A harness-run retrieval loop, a requirement state machine (`UNLOCATED → LOCATED → READ → EDITED → VERIFIED`), symbol-anchored edit microloops, an AST syntax gate before any test runs, traceback repair packets, KV prompt-cache-friendly conversations, and exact-span rehydration | [../TECHNIQUES.md](../TECHNIQUES.md) |
| **Engine V2 telemetry** | The GUI shows the live phase, the requirement ledger, and recent lookups as a task runs | [../QUICKSTART.md](../QUICKSTART.md#part-a-the-gui) |
| **Repository memory** | Confirmed commands in `.pedacito/micro_facts.json`, with contradicted facts retired automatically. Unused tool schemas are pruned to save tokens | [../TECHNIQUES.md](../TECHNIQUES.md) §14 and §15 |
| **Local server scanner** | Finds LM Studio, Ollama, Lemonade, llama.cpp, and Strata / Avalon (preset at port 8080, `STRATA_API_KEY` fallback) on any port, then imports only the models you tick. See [Strata / Avalon onboarding](INSTALLATION.md#model-server-setup) | [Model server setup](INSTALLATION.md#model-server-setup) |
| **Hosted provider presets** | One-click setup for Claude, ChatGPT, DeepSeek, Qwen, Gemini, and OpenRouter. Keys can come from an environment variable instead of the config file | [Configure](CONFIG.md#configure) |
| **Role routing** | Send planner, verifier, or escalation work to a different profile, per job or per project | [../MODEL_GUIDE.md](../MODEL_GUIDE.md#hybrid-local--cloud-role-routing) |
| **Auto-Tune wizard** | Answer four questions about your hardware and codebase, preview the budgets, then apply them | [../QUICKSTART.md](../QUICKSTART.md#part-a-the-gui) |
| **Per-profile thinking** | Control reasoning per profile in **Settings → Profiles**, per session tab in the GUI topbar **Think** selector, or per run with `--think` / `profile:level` / `/think` | [../MODEL_GUIDE.md](../MODEL_GUIDE.md#thinking-per-profile) |
| **Model benchmarks** | Eight small projects with a hidden holdout rubric, scored per profile — including `sqlite_ledger_cli`, `canvas_3d_viewer`, and a parametric SVG drawing test whose result is shown inline — so you can compare models on your own hardware | [../MODEL_GUIDE.md](../MODEL_GUIDE.md#compare-models-with-the-diagnostic-benchmarks) |
| **Prompt architect** | `✦ Refine Prompt` turns a one-line idea into a repo-aware spec with locked file targets and interface signatures. `↶ Undo Refine` restores your text | [../TECHNIQUES.md](../TECHNIQUES.md#17-the-promptspec-architect) |
| **Interface contracts** | Auto locks the project's public signatures into every step, and checks cross-file imports and call arity before the tests run | [../TECHNIQUES.md](../TECHNIQUES.md#18-contract-first-interface-locking--cross-file-verification) |
| **Static gate** | A fast undefined-name and syntax check (`ruff` F821 and E999, with a pure-Python fallback) runs before any test subprocess | [../TECHNIQUES.md](../TECHNIQUES.md#19-the-static-analysis-gate-a-linter-shaped-repair-trigger-for-free) |
| **Green ratchet** | Auto snapshots the project before each step and rolls a step that still fails back to the last passing state | [../TECHNIQUES.md](../TECHNIQUES.md#20-green-ratchet-step-checkpoints-for-the-autonomous-loop) |
| **Permission broker** | Web access, package installs, unapproved shell commands and sensitive file reads pause the run for an Allow Once, Allow for This Run, Always Allow, or Deny & Redirect decision | [Safety and trust](SECURITY.md) |
| **Safe writes** | Dry run by default, side-by-side review, backups before every write, `pedacito restore` to undo | [Review page](#review-page) |
| **Live test introspection** | During investigation the model can run one scoped test check (pytest, Node/Vitest, Go, or Cargo) and read the live traceback before it writes a fix. On by default (`enable_run_test_in_gather`) | [Scoped test runs](ARCHITECTURE.md#scoped-test-runs-during-investigation) |
| **Offline API oracle** | When a task names a library declared in the project, the read-only `api` action reads exact public signatures from static `.pyi`/`.py`/`.d.ts` declarations. Static by default; `api_oracle_exec` opts into `go doc`, offline `cargo metadata --no-deps`, or Python `inspect`. A miss is unknown, not proof the API is missing | [Offline API oracle](ARCHITECTURE.md#offline-api-oracle) |
| **Frontend contract checks** | Before tests run, local `<script src>` and `<link href>` files must exist, and literal `getElementById` and `querySelector('#id')` lookups must match the HTML ids | [Frontend contract checks](ARCHITECTURE.md#frontend-contract-checks) |
| **Creative / design mode** | Design tasks (websites, restyles, `.html`/`.css`/UI-component work) run as a Senior Product Engineer & Visual Designer: warmer sampling, an ≥8192-token reply budget and whole-file HTML/CSS rewrites. `--creative`, `/creative` in the TUI, or the GUI's ✨ Creative toggle force it for every task | [Creative / design mode](#creative--design-mode) |
| **Live Preview** | A project with `.html` pages grows a 🌐 Preview tab in the GUI: a read-only live view of the page that reloads when a run finishes — or while it writes | [Live Preview](#live-preview) |
| **Hosted sampling respect** | Hosted APIs receive no `temperature`/`top_p`/`top_k`/`min_p`/`repeat_penalty` by default, so the provider's tuned defaults apply; opt back in with `send_temperature_to_hosted` or pin `hosted_temperature` | [Hosted APIs keep their own sampling](CONFIG.md#hosted-apis-keep-their-own-sampling) |
| **Repair lessons** | A repair that fixes a failed check leaves a deduplicated, repo-specific lesson in `.pedacito/micro_facts.json`; a lesson a directory proves twice is promoted into an auto-managed path-scoped rule (`.pedacito/rules/auto_*.md`) that only shows up when the model reads that directory | [Repair lessons](ARCHITECTURE.md#repair-lessons-and-repo-gotchas) |
| **Symbol-level edits and rename** | Replace a whole function by name without echoing its old text, or rename a symbol across the project with no model call (`pedacito rename`) | [Editing](ARCHITECTURE.md#editing-searchreplace-not-diffs) |
| **Engine-enforced JSON and scout routing** | Lookup steps are constrained by the server's JSON schema support, and `scout_profile` sends the lookups to a fast model while the big model plans and edits | [Model guide](../MODEL_GUIDE.md#dual-gpu--dual-model-scout--architect-routing-scout_profile) |
| **✦ Auto-delegate** (specialist routing) | `auto_route_specialties` sends each task to the profile whose specialty tags fit it best (coder, UI/SVG, math, ...), at task boundaries only, with a clean VRAM handoff on one local server; `pedacito calibrate` detects the tags | [Specialist routing](ARCHITECTURE.md#specialist-auto-routing) |
| **Calibration badges & live telemetry** | Profiles show ✓ Calibrated / ⚠ stale / ○ Not calibrated / ☁ Hosted badges; `calibrate --all` measures every local model in turn; a GUI footer and a CLI ribbon track context use, tokens, speed and cache hits live | [Measurement and upkeep](#measurement-and-upkeep) |

### The GUI workspace

`pedacito gui` serves a local page on `127.0.0.1` with no CDN and no extra
dependencies, so it works offline. It runs the same engine as the commands.

- A two-row toolbar with the project path, a live **profile and model** picker,
  the server's status light, a calibration badge for the active profile
  (✓ Calibrated, ⚠ stale, ○ Not calibrated, or ☁ Hosted API), and session totals
  for tokens, cache hits, and cost.
- A **telemetry footer** under the workspace: the context window in use with a
  green / amber / red bar, turn and session tokens, generation speed, KV cache
  hits and folds, and which model holds the card. Click it to expand the full
  drawer.
- **Color schemes** from the Theme Manager (the palette button in the top bar). The eleven built-in
  schemes (including the two [high-contrast](#high-contrast-themes) ones) and any custom themes come from the shared theme engine — the same set the TUI's
  `/theme` offers. See [Color schemes](CONFIG.md#color-schemes).
- **Five modes** next to the chat box: **Task/Edit** for changes, **Ask** for
  read-only questions, **Auto** for goal-to-checklist runs, **New** for starting
  a project, and **How ?** for the built-in reference.
- **✦ Refine Prompt** above the composer turns a one-line idea into a full spec
  in place: objective, files to create or modify, interface contracts,
  requirements and edge cases, and verification. **↶ Undo Refine** puts your
  original text back. Drag the composer's top edge to make it taller while you
  read the spec.
- **✨ Creative** above the composer forces the Builder persona for the next
  Task/Auto/New run: a designer's eye, warmer sampling and whole-file HTML/CSS
  rewrites. With it off, design tasks are still auto-detected (`creative_auto`).
  See [Creative / design mode](#creative--design-mode).
- The **✦ Auto-delegate** (specialist model delegation; separate from the chat-mode Auto-route pill) and **Post-edit verify** (runs `auto_verify` after each Auto task) toggles now sit beside **✨ Creative**, under the text box, instead of in the top bar, which stays uncrowded next to the `EN | ES` switcher.
- **Project ▾ → 🎨 Generate image…** opens a dialog that draws an image with your image profile (see [Local image generation](#local-image-generation)).
- **Changes** show proposed edits as old and new code side by side, with
  per-file accept, reject, or hand edits.
- **Permission requested** dialogs pause a run when the model asks for web
  access, a package install, an unapproved shell command, a sensitive file, an
  external file write (diff-gated, with target path, before/after diff, and
  preimage backup for `/undo`), or local service access (scoped CLI and exact
  `localhost:<port>` loopback bridging). See [Safety and trust](SECURITY.md).
- **Settings** edits your profiles, every setting, the Auto-Tune wizard, named
  MCP servers, and the raw config file, without deleting your comments.
- **Benchmarks** opens the Model Benchmark Runner with three panels: the
  eight-project diagnostic suite (including `sqlite_ledger_cli` and
  `canvas_3d_viewer`, with the pelican SVG drawn inline), the
  **Intelligence · Speed · Cost** panel (offline curated suite, hosted consent +
  hard cost cap, sanitized JSON/Markdown exports), and the **Cost Benchmark**
  panel (real-world vs. advertised cost, hidden drivers, cache-hit ratio and
  JSON/CSV exports).
- **Project ▾** holds project actions: **Rename symbol…** renames an identifier
  across the project with no model call, and shows the per-file diffs before it
  writes. **Calibrate All Local Models…** measures every local profile in turn
  (hosted profiles are excluded; fresh cards are skipped unless you tick
  re-calibrate). **Restore from a backup…**, **Check model (loads it)** and
  **Clear terminal** are also here, plus the upkeep dialogs: **Memory & repo lessons…**,
  **Skills library & creator…** (browse the built-in, user and project skills,
  preview a task's trigger matches, write or ✦ auto-draft custom skills),
  **Consolidate session…** (compact the transcript into a handoff checkpoint),
  **Background servers…**, **Run project checks…**, **Prune old
  sessions/backups…** and **Reset project state…** (prune and reset preview
  before they write). A `Scout: <profile>` badge appears beside the model chip
  when a scout profile is active.

#### Profile availability in the picker

The profile picker validates local profiles against the `/api/servers` poll, which runs every
15 seconds. The hardware badge has its own faster poll of `/api/hardware`, every
3 seconds and also pushed live over SSE, so RAM and VRAM stay current on their own. A local profile whose server answers but
whose model is not in the server's model list is marked **· unavailable** and
cannot be selected; the switch API also refuses it with a 409. The tooltip
names the model and server. A profile whose server is not reachable is marked
**· server offline** and becomes selectable again on a later poll once the
server starts. Hosted profiles are never probed and stay selectable, as does a
profile whose server state is not known yet. If the active profile becomes
unavailable it stays shown with its state; the GUI never switches away from it
on its own.

Chat threads are saved with timestamps and can be renamed. With no project
open they are kept in `~/.local/state/pedacito/threads/global/` (see the
`.pedacito/` layout below); once a project is open they live inside that
project. The **Files** panel lists the indexed project files, and **Backups**
lists snapshots you can restore. When the project has `.html` pages, a
**🌐 Preview** tab joins them: a read-only live view of the selected page that
reloads when a run finishes, so a website task shows its result immediately
(see [Live Preview](#live-preview)).

### The CLI at a glance

The package installs `pedacito` and a shorter alias, `pdc`. Both accept the same
commands. Run `pedacito <command> --help` for every flag. Bare `pdc` (with no
subcommand) opens the `tui` when you already have a config, otherwise it starts the
guided `setup` wizard; `pdc --help` prints the grouped, scannable command menu.
Common flags include `--allow-shell`, `--allow-write`, `--permission-mode`,
`--approval-policy`, `--persona-pack` and `--agent-role`.

| Command | What it does |
|---|---|
| `pedacito init [PROJECT] [--yes] [--dry-run] [--force] [--json]` | One-command repo onboarding: detect the test runner and linter, write a starter `.pedacitoignore`, and draft `AGENTS.md` + `.pedacito.toml`. `--yes` accepts the detected defaults; `--dry-run` shows what would be written without writing; `--force` overwrites existing files |
| `pedacito project [PROJECT] [--json] [--root DIR]` | Zero-config offline project auto-detection: identifies the test runner, locally present linters and type-checkers, git branch/status, and running local inference servers (Lemonade, Ollama, LM Studio, llama.cpp) using loopback probes only — no downloads, installs or external network calls. `--json` prints the structured detection result |
| `pedacito audit [PROJECT] [--offline] [--fix ID ...] [--severity LEVEL] [--max-cost USD] [--max-minutes M] [--json]` | Security review: a deterministic pre-scan (`--offline` makes zero model calls), then the multi-agent security-review DAG. `--fix` applies only the selected findings, inside an isolated git worktree. See [Security audit with pdc audit](#security-audit-with-pdc-audit) |
| `pedacito security scan [--local] [--cidr CIDR\|--targets TARGET ...] [--confirm-scope] [--offline] [--json]` | Defensive-only local security posture scan: exposed listeners and local services, credential/SSH permission hygiene, firewall posture, startup persistence and offline package advisories. Read-only, unprivileged and offline by default (zero external network calls); only loopback, RFC1918 private networks and confirmed Tailscale targets are in scope (`--confirm-scope` for non-loopback targets), public targets are refused, and checks needing elevation are reported as skipped — never escalated. Also available on demand from the GUI (Security Mode) and the TUI (`/security scan`) |
| `pedacito create-skill NAME [--kind skill\|command\|hook\|codemod] [--scope project\|user] [--prompt TEXT \| --from-chat] [--dry-run] [--json]` | Creator Mode: write a validated skill, command, hook or codemod package, then audit and evaluate it before reload. See [Creator Mode and create-skill](#creator-mode-and-create-skill) |
| `pedacito package eval NAME_OR_PATH [--offline \| --live] [--tasks ID ...] [--json]` | Alias of `pedacito pkg`: benchmark a package's prompt cost and trigger behaviour (see [Skill doctor and package eval](SKILLS_AND_TOOLS.md#skill-doctor-and-package-eval)) |
| `pedacito gui [PROJECT]` | 2-tier launch: open the native PySide6 desktop shell when `pedacito[desktop]` is installed (Tier 1), or fall back to the default browser control panel (Tier 2; `--browser` forces the browser, `--desktop` requests the shell, `--no-open` prints the URL only) |
| `pedacito setup [--offline BUNDLE_DIR] [--non-interactive] [--runtime NAME] [--model ID] [--skip-smoke] [--yes] [--dry-run] [--json]` | Guided first-run wizard: probe hardware (labeling unknown VRAM `"unknown"`), recommend offline `tiny`/`small`/`medium` models, run consent-gated `models pull`/`serve`, write config, auto-calibrate, and run an optional smoke task. `--offline` verifies a bundle first, uses no server discovery, skips pull/serve/calibration, and pins `check_for_updates = false` plus `auto_refresh_model_catalog = false` for zero network calls |
| `pedacito bundle create OUT_DIR [--include-wheels] [--json]` | Build an air-gapped bundle: docs, EN/ES locales, parser grammar metadata, prompt/model pack metadata and optional local wheels, with a SHA-256 `bundle-manifest.json` |
| `pedacito bundle verify BUNDLE_DIR [--json]` | Verify a bundle's schema, path containment, symlink/junction refusal, file set and every SHA-256 digest. Exit 0 valid, 1 invalid |
| `pedacito models scan` | Find local servers, pick models, write profiles, and measure them |
| `pedacito models pull MODEL [--runtime ollama\|lemonade\|llama.cpp] [--yes] [--dry-run] [--json]` | Consent-gated, argv-only model download (`--dry-run` prints the exact argv/endpoint; refuses without `--yes` in non-interactive mode) |
| `pedacito models serve MODEL [--runtime ollama\|lemonade\|llama.cpp] [--port PORT] [--yes] [--dry-run] [--json]` | Consent-gated, argv-only model server launch via `processes.start` or native runtime load (`--dry-run` prints the exact argv/endpoint; refuses without `--yes` in non-interactive mode) |
| `pedacito models [list\|show] [--profile NAME] [--model ID] [--json]` | Print the active (or a named) profile's tuned numbers; `list` is an alias for the default `show`; `--model` names the model id for that view |
| `pedacito models pack export\|import\|list [NAME_OR_FILE] [--pack-profile NAME] [--out FILE] [--apply] [--json]` | Portable model profile packs: `export` writes chosen profiles (and their calibration cards) with credentials stripped; `import` previews a pack and writes only with `--apply`; `list` shows the packs in your user model-pack folder. See [Model pack export and import](#model-pack-export-and-import) |
| `pedacito models refresh` | Refresh the cached models.dev catalog (hosted context windows and prices) now; a failed fetch keeps the old cache |
| `pedacito models recommend [--json]` | Recommend a model/runtime for the detected hardware (VRAM, RAM, disk) with reasons, then offer to configure it; offline, no model call |
| `pedacito models update-catalog [--status \| --check \| --preview \| --import FILE \| --pin REV \| --rollback] [--offline] [--url URL] [--json]` | Manage the signed schema-v2 model catalog: `--status` shows the active revision/source/dates/pin/cache paths, `--check` checks for a signed update without activating it, `--preview` prints a diff, `--import FILE` verifies and atomically activates an offline signed bundle (with `--preview`, validates without activating), `--pin REV` pins a known active/bundled/LKG revision (`--pin none` clears it), and `--rollback` restores the last-known-good snapshot. Ed25519 signature, schema, monotonic revision and expiry checks apply; pinned/LKG and signed snapshots are protected from unsigned overwrites. `--offline` (and `--check` when offline/disabled) makes zero network calls; see [Signed model catalog lifecycle](#signed-model-catalog-lifecycle) |
| `pedacito config [--check \| --doctor \| --setup \| --init [--path FILE] [--force] \| --reference [--path FILE] \| --resolved [--profile NAME] \| --upgrade [--dry-run] \| --keys]` | Show resolved settings and origins. `--check` tests the connection and generation; `--doctor` also probes structured output and reports the resolved project environment; `--setup` runs first-time setup; `--init` writes a starter config (`--path FILE` chooses the target, `--force` overwrites an existing file); `--reference` prints or (with `--path`) writes the full annotated config template; `--resolved` shows post-auto-fit budgets and which values came from explicit config vs the model card (use with `--profile NAME`); `--upgrade [--dry-run]` adds newly documented options to your file; `--keys` lists, tests and deletes named credential slots |
| `pedacito doctor [PROJECT] [--bundle [OUT_ZIP]] [--fix [--dry-run]]` | Alias of `pedacito config --doctor`: model/structured-output probes plus the sandbox, detected test command and offline-resolved environment (interpreter, PATH, package manager, evidence). Detection never runs an environment manager. `--bundle` writes a deterministic, redacted diagnostic ZIP and exits without connecting; no source, `.env` or raw secret is included. `--fix` inspects and safely repairs common broken states (stale context pins, corrupt model cards, orphaned `run.lock`, missing `.git/info/exclude`, plaintext `api_key`); `--dry-run` prints the repair plan without changing anything |
| `pedacito calibrate` | Measure the active model (or `--all` local profiles) across specialty probes (`coding_logic`, `frontend_ui`, `3d_graphics_svg`, `general_use`, plus SQL, math, translation, testing and planning), emit small-context warnings when needed, and save a model card that tunes defaults. Hosted models are refused |
| `pedacito profiles [--recommend]` | List profiles with their scores, and suggest role routing |
| `pedacito profile [--show\|--run\|--reset]` | Show the hardware snapshot, last speed probe and active auto-tune; `--run` forces one probe, `--reset` drops cached measurements |
| `pedacito ask PROJ -t "..."` | Run one task. Dry run by default. Add `--review`, `--apply`, `--plan`, `--refine`, `--continue` (resume the newest ask session), `--jsonl`, `--json`, `--persona NAME` ([personas](#personas)), or `--loop {auto,two_phase,interleaved,direct,micro_step,deep_refactor}` to run an explicit execution loop and print its selection rationale. `pdc ask "fix the bug"` (positional prompt) and `echo "fix the bug" \| pdc ask` (piped stdin) work too; `-p`/`--print` prints only the answer on stdout for scripting |
| `pedacito explain PROJ -q "..."` | Answer a question about the code. Never edits |
| `pedacito auto PROJ -t "..."` | Turn a goal into a checklist, then implement it task by task. `--loop {auto,two_phase,interleaved,direct,micro_step,deep_refactor}` overrides the execution loop for this run and prints the selected loop and rationale |
| `pedacito goal [PROJ] -c "..."` | Continuous `/goal` loop: iterate until the condition holds, with deterministic gates and an optional scout/verifier check, bounded by `--max-iterations` (default 10), `--max-cost` and `--max-minutes` (default 30). `--verify CMD` runs after each iteration; `--no-verifier` skips the model check; `--loop {auto,two_phase,interleaved,direct,micro_step,deep_refactor}` overrides the execution loop for this run; `--json` prints one summary object |
| `pedacito plan --check [PLAN] [PROJECT]` | Validate a checklist against the index before an Auto or Complex run; `--impact` previews callers and tests. Exit 0 clean/warnings, 1 definite errors, 2 invalid. `pedacito plan --init [PROJECT]` writes a starter `PLAN.md` (refuses to overwrite without `--force`), and a missing checklist hints at both `--plan FILE` and `--init`. `--clear` archives and removes the active `PLAN.md`; `--purge`/`--delete` removes it without archiving |
| `pedacito autopsy --last [PROJECT]` | Classify why the last run failed, from its recorded typed events; read-only, no model call. Exit 0 always |
| `pedacito debug-report [PROJECT] [--run ID] [--out FILE] [--local-only] [--no-model] [--recheck-file FILE] [--hosted-preview] [--hosted-consent TOKEN] [--max-cost USD] [--json]` | Write a standardized, redacted Debug Report for sharing by hand. Local-only by default with 0 model/network calls; `--no-model` is a deprecated alias for `--local-only`. `--recheck-file FILE` (alias `--recheck-edited`) re-runs the redaction gate on a user-edited report without modifying the source; `--hosted-preview` prints the exact redacted hosted payload and a one-use consent token (0 calls), and `--hosted-consent TOKEN` with a finite `--max-cost > 0` makes one consent-gated hosted diagnostic call. Nothing is uploaded; see [`debug-report`](#debug-report-a-shareable-redacted-report) |
| `pedacito tools [PROJECT] [--task TEXT]` | Show which tools the model is offered for a task, the reason each is on or off, and its permission; read-only. `--allow-tool NAME` on `ask`/`auto` restores one pruned tool for that task only |
| `pedacito evidence impact\|failure\|completion\|recipes [TARGET] [--json]` | Offline, model-free bounded cited evidence primitives: `impact` traces definitions, callers and affected tests; `failure` extracts sanitized failure classes from a log; `completion` checks requirements against the diff; `recipes` lists, shows, selects or renders read-only evidence recipes |
| `pedacito prompt --explain [--last] [--compare RUN_ID] [PROJECT]` | Show a run's prompt budget and provenance: section order, token counts, counting method, hashes and dispositions. `--compare` diffs ids/hashes/counts against an earlier run; never prompt text |
| `pedacito new DIR -t "..."` | Start a project from scratch |
| `pedacito chat PROJ [--resume [ID]] [--persona NAME]` | Interactive session that keeps the index warm; resume the newest or a matching SessionStore session. (`--rpc` turns the session into a machine protocol; `--persona` applies a [persona](#personas)) |
| `pedacito tui PROJ` | Split-screen terminal UI: transcript, live activity/plan sidebar, and a Context Meter / token burn / tok/s telemetry footer. `Shift+Tab` toggles Plan Mode; `/tree`, `/fork`, `/branch` (alias `/switch`), `/clone`, `/rewind`, `/plan`, `/goal`, and `/loop` (shows or pins the execution loop) are available; `--headless` is scriptable; `--screen-reader` gives linear output for screen readers ([details](#screen-reader-mode)) |
| `pedacito rpc [PROJ]` | JSONL-RPC over stdin/stdout for editors and other agents: one request per line, streamed events, steering, permission prompts, cancel -- index, profiles and session warm the whole time. `--events off` keeps only terminal frames; `--describe` prints the protocol and exits |
| `pedacito acp [PROJ]` | Agent Client Protocol (JSON-RPC 2.0) over stdin/stdout: `initialize` (advertising protocol `0.5.2` and its capabilities), `session/new`, `session/prompt` with text/`@file`/image blocks, streamed `session/update` notifications and `session/request_permission` round-trips; the same warm engine as `rpc` |
| `pedacito daemon [start\|stop\|restart\|status\|sessions] [--channels NAME[,NAME...]]` | Headless loopback-only daemon: a warm index and model leases shared by isolated workspace sessions, with HTTP/SSE control, Blackboard and optional Permission Relay endpoints. Bearer-token authenticated; `--channels` selects configured relay channels |
| `pedacito instance [status\|list\|inspect\|create\|restart\|cleanup] [NAME] [--temporary] [--yes] [--json]` | Show the active runtime identity and manage stored OS-isolated instances. `restart` preserves named state but recreates stale temporary instances; `cleanup` removes the instance root and protects the active instance and live resources. `--isolated` and `--protect-config` select the isolation mode for a run |
| `pedacito agents ACTION [SESSION_ID] [--message TEXT] [--json]` | Supervise live daemon/background sessions. `list` exits 0 with an empty list when no daemon runs. See [Session controls](#session-controls) for steering and retry. |
| `pedacito sessions [list\|search\|rename\|pin\|unpin\|archive\|unarchive\|gc\|prune-worktrees\|worktree] [TARGET] [VALUE] [--json]` | Find and manage SessionStore sessions: list (default), full-text search, rename, pin, archive, retention `gc`, and worktree merge-back. Bare `pedacito sessions` with no action still lists the live daemon/background sessions, as `pedacito agents list`. See [`sessions`](#sessions-find-pin-archive-and-clean-up) |
| `pedacito cutover [status\|preview\|save\|confirm\|cancel\|edit\|disable\|resume] [--policy SOURCE] [--expected-revision N] [--stage N] [--resume-stage N] [--expected-stage-revision N] [--session ID] [--yes] [--json] [--actor ID]` | Manage the opt-in WP-9621 session cutover policy on the canonical routed-session billing ledger. Every action except `status` is owner-only and uses an expected-revision compare-and-swap; viewing and refreshing never call a model (zero inference). When no chain is enabled the legacy dispatch path is preserved, and delegated, read-only or project-controlled identities are rejected |
| `pedacito workflow list\|validate\|run\|resume\|status [TARGET\|RUN_ID] [--root DIR] [--json]` | Resumable agent workflow DAGs from `.pedacito/workflows/` (inert TOML or stdlib YAML subset): declarative personas, goal loops, bounded parallel helpers and blackboard handoffs, with one shared cost/time budget and atomic redacted state per node. `run` also takes `--config`, `--profile`, `--max-cost USD` and `--max-minutes N`; `list --personas` adds the personas. See [Agent workflows](#agent-workflows) |
| `pedacito workspace init [--force]\|list\|status\|index [--root DIR] [--json]` | Multi-repo/monorepo workspace: `list` discovers in-tree members (`pyproject.toml`, `package.json` workspaces, `Cargo.toml`, `go.work`) and trusted external roots from `.pedacito/workspace.toml` or `workspace_roots`; `index` builds each root's index without summaries and prints the counts; `init` writes a starter manifest (`--force` overwrites it). External roots and per-package policies are trust-gated and can only narrow the workspace policy. See [Multi-repo workspaces](#multi-repo-workspaces) |
| `pedacito campaign plan\|approve\|run\|resume\|gate\|pause\|takeover\|restore\|rescue\|status\|list\|report\|self-check [GOAL\|CAMPAIGN_ID]` | Plan-first multi-work-package campaigns. `plan` builds the WP DAG (dependencies, mutex locks, tiers, test commands) and saves an unapproved journal under `.pedacito/campaigns/`; `approve` unlocks it; `run` executes through `CampaignRunner` (never reruns applied WPs on `resume`); `gate`/`pause`/`takeover`/`restore`/`rescue` control live checkpoints and recovery; `status`/`report` show per-WP checkpoints, spend/elapsed ledger and the handoff report. `--channels NAME` relays gate, WP-failure and completion alerts; `--allow-unsafe-self-edit` is required for an editable in-place self-hosting campaign. The full guide, with the live cockpit and manual takeover, is [CAMPAIGNS.md](CAMPAIGNS.md) |
| `pedacito schedule list\|add\|remove\|run-once\|start [--json]` | Local cron tasks (no OS registration). `add --id NAME --cron '0 3 * * *' --project . -t '...'`; every triggered run is worktree-isolated, D14 sandbox-gated and budget-capped (`--max-cost`, `--max-minutes`) |
| `pedacito watch [PROJECT] --glob '*.py' -t "..." [--debounce-ms 1500] [--max-cost 0.50] [--max-minutes 5] [--once [--wait]] [--json]` | Debounced file-triggered tasks. The `os.scandir` snapshotter skips `.git/`, `.pedacito/`, `node_modules/`, `.venv/`, sensitive files and symlinks; each run uses the same worktree + sandbox + budget guard. Watch defaults to observe mode (zero side effects) until explicitly promoted. `--once` is an instant script/CI check (`"waited": false` in JSON); `--once --wait` polls until the first matching change or `--max-minutes`, then fires once and exits |
| `pedacito inbox [list\|show\|locate\|revise\|resume] [TARGET] [--root DIR] [--json]` | Unified Project Inbox inside the existing workspace hierarchy: aggregates blocked work, pending approvals, active agents/sessions, worktrees, notes, spend and results as compact Chain-of-Recall summaries; groups diffs by requirement, verification evidence, unresolved claims and reversible hunks; locate a failed requirement from a second client, revise one hunk durably, or get a zero-side-effect resume descriptor. Full diffs/logs/events load only on demand |
| `pedacito supervision [status\|mode\|promote\|demote\|observe\|log\|observe-log\|clear] [TRIGGER] [VALUE] [--json]` | Attention-preserving supervision: silence by default (only actionable results, blocking judgment calls and hard stops notify), observe mode for background/watch/scheduled triggers (proposed actions logged with zero side effects), explicit owner promotion, and durable observe-log inspection |
| `pedacito compare [preview\|run\|dispatch\|status\|select\|integrate\|list] [COMPARE_ID] [ATTEMPT_ID] [--json]` | On-demand side-by-side isolated model attempt comparison: preview the combined maximum spend ceiling before dispatch, run isolated attempts with separate costs/tests/interventions, select a winner or request separately verified integration without losing history, user edits or budget boundaries |
| `pedacito attempt-compare [preview\|run\|dispatch\|status\|select\|integrate\|list] [--json]` | Alias of `pedacito compare` for the isolated side-by-side attempt comparison workflow |
| `pedacito how "..."` | Built-in help for the CLI, the GUI, and settings |
| `pedacito undo PROJ` | Restore the workspace to the state immediately before the last run; `--list` shows the checkpoint tree |
| `pedacito checkpoints` | List time-travel checkpoints and the active head; `--limit` and `--json` shape the output |
| `pedacito tree [PROJ] [--session ID] [--ascii] [--json]` | Render the branching session tree (SessionStore): every session, its branches, turn ids and checkpoint links. `--session` shows one session; `--ascii` uses cp1252-safe connectors; `--json` prints the tree and sessions as JSON. Before the first `ask`/`chat` run (no `sessions.db` yet) it lists the legacy `.pedacito/sessions/*.md` logs and the checkpoint count instead of claiming no history |
| `pedacito export [SESSION\|last] [PROJ] [--format\|--fmt html\|md\|json] [--out FILE] [--include-artifacts]` | Export one session log with secrets masked, as Markdown, JSON or a self-contained HTML page (no scripts or external resources). `--fmt` is an alias for `--format`. `--out` writes inside the project only. TUI: `/export [html\|md\|json] [FILE]` |
| `pedacito trajectories export [--format jsonl] [--out FILE] [--root PATH] [--json]` | Export `.pedacito/trajectories/*.json` captures as deterministic, union-redacted Pedacito-format JSONL (`pedacito.trajectory/1`, ready for external training harness adapters with zero training dependencies in core). Default output `.pedacito/trajectories_export.jsonl`; `--out -` writes stdout. Malformed captures are skipped safely and counted |
| `pedacito context [PROJ] [--task TEXT] [--json]` | Show what the next task would load: repo brief, map tier, instructions, path-scoped nested instructions, rules, matched skills, memory, token estimates and the active `prompt_profile`. With `--task`, paths it names contribute their nested `AGENTS.md`/`CLAUDE.md`/`GEMINI.md` files as `nested_instructions`. Offline; no model call |
| `pedacito history [PROJ] [--limit N] [--search QUERY] [--json]` | One timeline of session logs and checkpoints, newest first, with redacted token and cost totals |
| `pedacito usage [PROJECT] [--scope session\|tree\|project\|campaign\|day] [--session ID] [--tree ID] [--project ID] [--campaign ID] [--day YYYY-MM-DD] [--timezone IANA] [--breakdown NAME ...] [--refresh] [--json] [--csv] [--output PATH] [--legacy-receipt PATH]` | Read-only usage and cost evidence report over the durable billing ledger: scope it to one session, task tree, project, campaign or calendar day, roll up by session, root, project, campaign, day, model, provider, upstream, role or attempt, and print a human summary, redacted versioned JSON (`--json`) or injection-safe CSV (`--csv`). `--refresh` re-reads the ledger snapshot; nothing in this command ever calls a model |
| `pedacito checkout ID` | Restore the whole workspace or one `--file` from a checkpoint id (a unique prefix works) |
| `pedacito recover ACTION ...` | `list [PROJECT]` shows unfinished journals by UUID; `rollback TASK_ID [PROJECT] [--apply]` previews the bound pre-run checkpoint and writes only with `--apply`. `resume` and `cleanup` refuse when safety cannot be proved |
| `pedacito import {claude,opencode,pi,cursor,mcp} [PROJECT] [--dry-run\|--apply\|--rollback [ID]] [--json]` | Preview imported `AGENTS.md`, `CLAUDE.md`, `SKILL.md`, custom prompts and MCP definitions with conflicts and unsupported settings shown explicitly; never imports credentials, API keys or execution grants (`allow_shell`, `allow_write`, `auto_route_allow_hosted`); `--apply` writes only safe targets after creating an offline rollback snapshot and `--rollback` restores it |
| `pedacito recipes list\|show\|promote\|verify\|retire\|suggest [ID] [--json]` | Rationale-preserving project recipes: promote a verified fix with `problem -> fix -> verification rationale`, model tier/version, prerequisites, scope, `source_sha` and rollback metadata; stale recipes are flagged after repo changes or model upgrades and active recipes are suggested quietly only when relevant |
| `pedacito rules list\|promote-sensor RULE\|sensors\|run [--kind pytest\|ruff\|typecheck] [--json]` | Rule-to-sensor promotion: turn recurring review/style/architecture rules into deterministic fail-closed offline sensors (targeted pytest check, ruff rule or typecheck config), keeping `AGENTS.md` concise |
| `pedacito update [--run]` | Check PyPI for a newer Pedacito and optionally upgrade this install |
| `pedacito deps [status\|install EXTRA]` | Show the optional extras' installed/version state and install one (`vision`, `browser`, `keyring`, `voice`, `router`, `desktop`, `full`) via `pipx inject` or `pip install`, always after `--yes` confirmation or a `--dry-run` preview; never through a shell |
| `pedacito connect user@host:/project [--port N] [--local-port N] [--browser] [--dry-run]` | Open an argv-only SSH tunnel (`ssh -N -L 127.0.0.1:<local>:127.0.0.1:<remote> user@host`) to a remote workspace and (by default) the local browser at the tunneled loopback port, with clean teardown on exit. The target is strictly validated: leading `-` is refused, so SSH option injection is impossible |
| `pedacito remote pair\|devices\|revoke\|grant [DEVICE_ID] [PRESET] [--preset PRESET] [--project PATH] [--session ID] [--ttl-seconds SECONDS] [--capability CAP] [--all] [--url URL] [--qr-out FILE] [--name NAME] [--json]` | Manage a running remote workspace over its loopback-only admin endpoints: `pair` issues a fresh 6-digit single-use pairing code plus the auto-detected LAN/Tailscale address-only QR SVG and manual URL, `devices` lists paired devices with active/revoked state and preset grant status, `revoke` disconnects one device or all active devices immediately, and `grant` assigns a scoped preset grant (`view_only`, `pause_approve` or `followup_approve`) with granular capabilities, optional project/session scope and a time bound. Pairing codes never appear in QR payloads or URLs; new companion pairings are strictly view-only by default, and blanket approvals, credentials, policy edits, budget raises and unrestricted shell are forbidden for every mobile grant |
| `pedacito restore PROJ` | Undo the last write |
| `pedacito pkg install\|uninstall\|list\|audit\|reload` | Manage offline-first local packages, their SHA-256 lockfile, and package audits. `list` and `reload` inspect BOTH the user store and the current project's `.pedacito/packages/` unless `--scope user\|project` narrows them; every row is tagged with its scope. An untrusted audit prints the `pdc trust --package NAME` hint |
| `pedacito extensions list\|discover\|install\|upgrade\|enable\|disable\|rollback\|remove\|test\|export` | Offline extension lifecycle over versioned capability manifests (`runtime`, `version`, `api_version`, `source`, `permissions`, `service_dependencies`): install from a local path or bundled starter name, upgrade with rollback snapshots, enable/disable/unload with deterministic effect unwind (0 residual tools/hooks/listeners/timers), reproducible `extensions.lock.json`, sanitized workflow export and the offline `pdc extensions test PATH` harness. Incompatible `api_version`/`min_pedacito_version` is rejected clearly. Extensions run outside the immutable `PolicyEngine`/surrogate-proxy boundaries and stay invisible on the default fresh-install coding screen until installed/enabled; manage them in Settings → Advanced → Extensions or TUI `/extensions` |
| `pedacito commit [--all] [-m MSG] [-y]` | Scan the staged diff for secrets, then create a local commit. Never pushes; `--no-model` drafts the message offline and `--allow-secrets` is the explicit override |
| `pedacito pr [--base main] [--draft] [--dry-run] [-y]` | Draft a grounded title/body from the branch diff, commit log and recent checkpoints, then open the pull request with `gh`. Never pushes the branch |
| `pedacito pr --watch [--pr NUM] [--interval 30] [--max-cycles 20] [--max-cost USD] [--once] [--json]` | Poll a PR's CI checks and review comments. On a failure it stages one bounded fix in an isolated worktree and writes a redacted proposal under `.pedacito/pr_watch/<pr>/`. Never pushes or force-pushes |
| `pedacito issue REF [PROJECT] [--apply] [--branch NAME] [--draft] [--dry-run] [--json]` | Read a GitHub issue with `gh`, turn it into a bounded task, optionally create a local branch, and run one implementation task. `--draft` prepares a PR title/body; it never opens or pushes one |
| `pedacito review [PROJECT] [--base main] [--pr NUM] [--post] [--dry-run] [--json]` | Review a PR or branch diff: file/line counts, a secret scan and a checklist. `--post` adds a redacted PR comment; it never approves, requests changes or merges |
| `pedacito fix-ci [PROJECT] [--pr NUM] [--run-id ID] [--log FILE] [--worktree] [--dry-run] [--json]` | Read a failing CI log, diagnose it, and with `--worktree` stage one bounded fix in an isolated worktree plus a redacted proposal. Never commits or pushes |
| `pedacito rename OLD NEW` | Multi-file symbol rename through the AST and the tokenizer, no model call. `--file` scopes it, `--strings` also renames whole-word string literals, `--include-labels` only test-label strings, `--apply` writes (default: diff preview) |
| `pedacito codemod list` / `[preview] RECIPE` / `apply RECIPE` | List, preview or apply one deterministic codemod recipe (13 ids: imports, print→logger, extract constant, annotation, parameter, wrap try/context, move symbol/file, deprecated, re-export). `--file`, `--symbol` and repeatable `--option KEY=VALUE`; preview is the default; apply needs `allow_write` (or the explicit `--allow-write` opt-in, like `ask --apply`) and lands one atomic, snapshotted transaction. The agent's `codemod` action exposes the same catalog through `operation=list\|preview\|apply` |
| `pedacito recipe list\|show\|run NAME` | List bundled, user (config-dir `recipes/*.toml`) and project (`.pedacito/recipes/*.toml`) prompt recipes; `show` prints one prompt, and `run NAME [PROJECT] --var K=V ...` renders it and runs the ordinary `ask` engine. `--dry-run` prints the rendered prompt offline; `--json` is machine-readable. Bundled: `review-pr`, `add-tests`, `fix-lint`, `explain-arch` |
| `pedacito image PROMPT` | Generate one image with a configured image-model profile (`--out`, `--size WxH`, `--steps`, `--seed`, `--negative`, `--json`). Saved under `.pedacito/images/` |
| `pedacito visual capture URL [--selector CSS] [--viewport WxH] [--out PNG] [--save FILE] [--json]` / `pedacito visual replay [CAPTURE_JSON] [--viewport WxH] [--out PNG]` | On-demand visual debugging: capture a selected element's redacted DOM/styles/geometry/PNG/console/network failures at a real viewport, preview a redacted outbound payload with one-use consent, and replay before/after overflow, clipping, errors and screenshots. Also available via TUI `/visual` and the GUI Command Palette / Project menu |
| `pedacito index`, `map`, `files`, `cost` | Build and inspect the index. These need no model call, except `index` summaries. `pedacito index scope [list\|add\|remove\|init-defaults] [PATTERNS...]` inspects or edits the indexed folders (`.pedacitoignore`/`.gitignore` rules), and `init-defaults` writes the sane built-in exclusions |
| `pedacito diag [PATH]` | Alias of `pedacito diagnose`: run the project's detected linter or typechecker |
| `pedacito parsers prefetch [--languages ...]` | Pre-warm the tree-sitter grammars for offline or air-gapped use and report ok or failed per language |
| `pedacito eval` | Score the harness on fixture repositories. Use `--baseline` as a regression gate |
| `pedacito bench [BENCHMARK\|all]` | Run the eight-project diagnostic benchmark suite (including `sqlite_ledger_cli` and `canvas_3d_viewer`) and hidden holdout rubric. `--list` and `--recent` need no model; `--json` and `--strict` fit CI; `--scorecard [--out FILE] [--tiers LIST] [--languages LIST] [--dry-run]` measures the stratified multi-language scorecard |
| `pedacito bench intelligence [--tasks ID ...] [--max-cost USD] [--allow-hosted] [--export FILE] [--json] [--profile NAME] [--list]` | Real-world Intelligence, Speed & Cost benchmark: six curated tasks through the real tool loop with Ability/Speed/Cost scorecards. Local/loopback profiles run fully offline and deterministically; `--tasks` selects ids (comma or space separated, repeatable; default all six) and `--export FILE` writes a sanitized `.json` or `.md` report. Hosted profiles require explicit `--allow-hosted` plus a finite `--max-cost > 0`; without both the run is refused cleanly (exit 2, zero calls) |
| `pedacito bench cost [--fixture NAME ...] [--format text\|json\|csv] [--export FILE] [--max-cost USD] [--allow-hosted] [--profile NAME]` | Real-world vs advertised cost benchmark: replays deterministic recorded/loopback fixtures (`clean_control`, `cache_read_dominance`, `reasoning_inflation`, or a recorded JSON fixture path; default `all`) with zero provider sends by default. Reports Decimal `BillingLedger` reconciliation, token breakdown, cache-hit ratio, effective cost multiplier and hidden drivers; `--format` selects text/json/csv and `--export FILE` writes a sanitized report. Hosted profiles require explicit `--allow-hosted` plus finite `--max-cost > 0` and refuse over-cap runs with zero sends |
| `pedacito bench compare BASELINE CURRENT` | Gate two eval scorecards written by `pedacito eval --scorecard`: exit 0 pass, 1 regression, 2 invalid or incomparable. Needs no model; `--max-prompt-growth` defaults to 0, and `--strict` (or `--tolerance 0`) gates any pass-rate drop |
| `pedacito bench submit (--from-run FILE \| --import-harness NAME FILE) [--out FILE] [--table] [--json]` | Build, validate, redact and write an open leaderboard submission (`pass@1`, first-apply-clean, tokens per solved task, wall clock, KV-cache hit and peak VRAM) with its model, quantization, GPU and harness provenance. `--import-harness` adapts `aider`, `opencode`, `claude-code` or `generic` JSON; `--table` renders a cross-harness comparison without writing. Fully offline |
| `pedacito tune [PROJECT] --from-traces [--optimize] [--apply] [--tier TIER] [--min-delta FLOAT] [--json]` | Offline trajectory insights plus an eval-gated skill/prompt diff: dry-run by default, `--apply` writes, only `.md`/`.txt` under `.pedacito/skills/` or `.pedacito/prompts/` (never `.py`) |
| `pedacito dataset [SOURCE...] --out DIR [--format chatml\|sharegpt\|tool_calls]` | Filter, deduplicate, redact and split verified trajectories into `train.jsonl` and `val.jsonl`; offline by default |
| `pedacito train MODEL --backend NAME --dataset-dir DIR --output DIR [--dry-run\|--yes]` | Plan or run optional QLoRA training (Unsloth, MLX-LM, LLaMA-Factory or Axolotl); checks license/provenance and VRAM, uses argv-only execution, and requires confirmation |
| `pedacito distill --teacher-profile NAME --task TEXT [--max-cost USD]` | Ask a hosted teacher under `distill_max_cost_usd`; save only verified, redacted trajectories locally |
| `pedacito evolve run [--track retrieval\|harness] [--iterations N] [--population N] [--min-delta F] [--dry-run] [--json]` / `status` / `frontier` / `inspect ID` / `promote ID [--apply]` | Automated harness evolution: copy-and-adapt one mechanism at a time in isolated worktrees, archive every candidate to `.pedacito/evolve/<run_id>/`, and promote only on a `min_delta` clearance. Offline-safe; security/sandbox/policy/secret files are hard-locked |
| `pedacito scorecard render FILE` | Print the Markdown summary table of a stratified multi-language `scorecard.json` (offline) |
| `pedacito redteam [--mode deterministic\|live] [--out FILE] [--json]` | Run the deterministic prompt-injection redteam corpus against Pedacito's own guards (observation framing, injection flagging, path containment, sensitive-write refusal, the policy engine and secret scanning). Fully offline in deterministic mode and scores 1.0 in CI; `--mode live` runs it against a configured model. Exit 0 pass, 1 failure |
| `pedacito artifacts audit [PROJECT] [--json]` | Scan the `.pedacito/` state directory (sessions, events, checkpoints, backups, scratch, trajectories, cache, prompt_reports, procs) for unredacted secrets and sensitive filenames. Findings carry masked previews only, and symlinks/junctions are never followed outside `.pedacito/`. Exit 0 clean, 1 findings |
| `pedacito ide [status\|list\|json]` / `pedacito ide enable editor\|mcp\|runtime ID` | Auto-detect installed VS Code/Zed editors, local MCP servers and optional Node/TypeScript runtime status (present/missing/incompatible) with plain-language EN/ES guidance; `enable` records explicit sticky opt-in (0o600). Never downloads, installs or broadens permissions; Settings → Integrations/MCP and TUI `/integrations` expose the same one-click opt-in while the offline Python core stays intact without Node/TypeScript |
| `pedacito memory`, `skills`, `prune`, `reset`, `trust`, `worktree`, `serve`, `procs`, `lsp`, `mcp`, `diagnose`, `tests`, `webcheck`, `domcheck` | Upkeep and specialist tools. `trust --package NAME_OR_PATH` pins reviewed package content; `mcp list\|status\|login\|logout\|restart\|remove\|test\|probe` manages named MCP servers (`remove NAME` deletes a table, `test`/`probe NAME` probes tools), `mcp add <recipe> [--project] [--force] [--dry-run]` writes a curated offline recipe (`filesystem`, `github`, `sqlite`, `postgres`, `playwright`, `fetch`) as a `trusted = false` server table, and `mcp serve --root .` exposes Pedacito's read-only tools over stdio. `serve -- COMMAND...` runs a background dev server; `serve --host ADDR --allow-remote` serves the secure remote workspace + mobile PWA |

Benchmarks also run from the GUI through the **Benchmarks** button, whose tabs
expose the diagnostic suite, the **Intelligence · Speed · Cost** panel and the
**Cost Benchmark** panel; the CLI commands build the same projects and write the
same reports, with hosted runs gated by explicit consent and a cost cap.

### Signed model catalog lifecycle

`pedacito models update-catalog` manages the signed schema-v2 model catalog
snapshot with a pinned Ed25519 key. Lifecycle flags select one operation (the
legacy no-flag run refreshes when allowed and falls back to the bundled signed
snapshot without downgrading a verified active snapshot):

- `--status` — read-only: active revision, schema, entry count, source,
  effective/verified/expiry dates, pin, cache/LKG paths and offline posture.
- `--check [--url URL]` — fetch and verify a signed update without activating
  it; with `--offline`, `PEDACITO_OFFLINE=1` or `auto_refresh_model_catalog =
  false`, it reports offline and makes zero network calls.
- `--preview [--import FILE]` — print the validated diff without writing.
- `--import FILE [--preview]` — verify and atomically activate an offline signed
  bundle (owner-only temp file, fsync and atomic replace); `--preview` only
  validates and prints the diff.
- `--pin REV` — pin a known active/bundled/last-known-good revision (or
  `--pin none` to clear); pins are enforced on activation and rollback.
- `--rollback` — restore the last-known-good signed snapshot, respecting any pin.

Every bundle is checked for a valid Ed25519 signature with the pinned key,
schema v2, a monotonic conflict-free revision, expiry, allowlisted fields and
size limits; failures leave the active and last-known-good snapshots untouched.
An invalid or expired active snapshot falls back to last-known-good and then the
bundled signed snapshot. `--offline` guarantees zero network egress for every
operation; `--json` emits structured results.

### Air-gapped offline bundles

A bundle is a folder you can carry across an air gap. Build it where Pedacito
is installed, verify it where you need it, then provision with `setup --offline`:

```bash
# connected machine
pedacito bundle create ./pedacito-offline --include-wheels
pedacito bundle verify ./pedacito-offline

# air-gapped machine (carry the folder over first)
pedacito bundle verify ./pedacito-offline
pedacito setup --offline ./pedacito-offline --non-interactive --json
```

`bundle create` writes the root documentation, `docs/` (including the Spanish
mirrors), `locales/en.json` and `locales/es.json`, `parsers/grammars.json`,
`packs/prompt-packs.json` and, with `--include-wheels`, any `.whl` files found
in `dist/` or `wheelhouse/`. `bundle-manifest.json` records the POSIX relative
path and SHA-256 of every file. Model weights are deliberately excluded.

`setup --offline BUNDLE_DIR` verifies the manifest before it touches the user
config. It runs with `discover=False` (no server probing), does not pull,
serve, calibrate or run a smoke task, and writes `check_for_updates = false`
and `auto_refresh_model_catalog = false`. A tampered, incomplete, traversal or
symlinked bundle exits `1` and changes nothing. Both `bundle` actions and the
offline setup path are local-only: zero network calls.

### Deterministic codemods

`pedacito codemod` runs one catalogued source recipe without a model call. It
uses the real Python AST and tokenizer, so comments, string literals and
unrelated formatting are never touched by accident; an ambiguous symbol,
unsupported language or syntax-breaking result refuses instead of guessing.

```bash
pedacito codemod list .
pedacito codemod preview add_import --file app.py \
  --option module=typing --option name=Any
pedacito codemod add_import --file app.py --option module=os   # preview is the default
pedacito codemod apply print_to_logger --file app.py --allow-write  # explicit opt-in
```

The 13 recipe ids are `add_param`, `remove_param`, `add_import`,
`remove_import`, `wrap_try`, `wrap_context`, `print_to_logger`,
`extract_constant`, `add_annotation`, `move_symbol`, `move_file`,
`replace_deprecated` and `add_reexport`. `pedacito codemod list` prints each
recipe's status (`implemented` or `unverified`), required symbol role and exact
option names. `--option` is repeatable and parsed as data: it is never a shell
command. A recipe id with a path separator, a `--file` that escapes the project
through `..` or a symlink/junction, a protected path, or a secrets file is
refused before anything is read or written.

`preview` and `list` are side-effect free: no index build, backup, checkpoint or
source write happens. `apply` requires `allow_write` — pass `--allow-write` for
this one command, or set `allow_write = true` in the user config (safe mode
still refuses) — plus an allowing write policy, and the same snapshots as any
other mutation; every touched file must
still parse before the single atomic transaction commits, so a partially
written tree never survives. An existing index is refreshed in place after a
successful apply (no model call). The gather loop offers the same catalog as
the `codemod` action (`operation=list|preview|apply`, with `recipe`, `file`,
`symbol` and a JSON `options` object); `apply` there goes through the mutation
ledger and the same policy, protected-path and sensitive-file gates.

### Prompt recipes

A prompt recipe is a parameterised task saved as TOML. Pedacito ships four:
`review-pr` (needs `--var base=main`), `add-tests` (`--var target=...`),
`fix-lint` and `explain-arch` (`--var scope=...`). `list` and `show` are
offline; `run --dry-run` renders the prompt and never calls a model.

```bash
pedacito recipe list
pedacito recipe show review-pr
pedacito recipe run review-pr --var base=main --dry-run
pedacito recipe run add-tests --var target=src/sync.py --apply
pedacito recipe run fix-lint . --var unused=ignored   # fails: fix-lint declares no vars
```

A real `run` sends the rendered text through the ordinary `ask` pipeline, so
indexing, permissions, budgets, policy, verification and JSON output behave
exactly as they do for a typed task. The recipe's `mode` selects the default:
`ask` is read-only, `plan` starts with the planner, and `apply` permits edits;
`--apply` and `--plan` override it for one run.

Add your own recipes as TOML files under `.pedacito/recipes/` (project) or the
user config directory's `recipes/` folder. A project recipe wins over a user
recipe with the same name, and both win over a bundled one:

```toml
name = "triage-issue"
description = "Triage a GitHub issue"
mode = "ask"
params = ["number"]
prompt = """
Read issue #{number}, reproduce it if the report is specific, and return
the likely root cause, the files involved and the missing information.
Do not modify files.
"""
```

Project recipe files are opened through `resolve_safe_path`, so a symlinked
recipe that points outside the project is skipped. In a recipe prompt,
`{name}` placeholders are replaced from repeatable `--var name=value` flags;
every declared param must be supplied, and an undeclared variable is refused
instead of silently dropped.

### Safe mode

`pdc --safe-mode <command>` runs any command read-only. `safe_mode` pins
`permission_mode = "plan"` and disables shell, writes, MCP, web/fetch, hooks,
skills and project instructions for that run; the CLI prints a one-line notice
and every JSON summary carries `"safe_mode": true`. The switch is runtime-only:
a `.pedacito.toml` or `PEDACITO_*` variable cannot turn it on or off, and the
loop re-applies the restrictions at each task boundary. Use it for reviewing an
unfamiliar repository or for a demo where nothing may be written.

### Recovering an interrupted task

Each run appends a journal under `.pedacito/journal/`.
`pedacito recover list [PROJECT]` shows every unfinished or uncertain journal
by UUID, with its title, session, status and recorded checkpoint. Pre-v0.4.1
title-named journals stay visible for inspection, but they are read-only:
recovery never guesses ownership from a title.

Every action previews first and writes nothing unless `--apply` is present.
`pedacito recover rollback TASK_ID PROJECT` previews restoring the journal's
durable pre-run checkpoint; `--apply` takes the project write lock, rechecks
maintenance safety, revalidates the journal and the checkpoint's WAL binding
under that lock, and captures dirty files in a safety checkpoint before the
restore. The safety checkpoint must be complete, and recovery verifies a
versioned manifest that records the exact snapshot paths and SHA-256 hashes:
an absent, incomplete or altered manifest, a missing or damaged snapshot file,
or a symlink/junction escape is refused before any source file is touched.
`resume` and `cleanup` refuse with an explanation in this release, because no
validated durable resume boundary or authoritative cross-process
ownership/liveness proof exists. A refusal exits 1 and leaves the journal and
your files untouched.

### Inspecting the prompt budget

Every Task or Auto run writes a prompt provenance report under
`.pedacito/prompt_reports/`. It describes the actual assembly boundaries:
section order, token count, the counting method, a content hash and the
section's disposition (`kept`, `truncated`, `pruned`, `dropped`, `disabled` or
`sent`), plus matched rule, skill and memory IDs. The report does **not** store
the prompt, source files, tool output or credentials.

```bash
pedacito prompt --explain --last .                 # newest report
pedacito prompt --explain --last . --json          # machine-readable
pedacito prompt --explain --compare pr-20260101-120000-ab12cd34 .
```

`--compare RUN_ID` prints a diff built from section IDs, hashes and counts; it
never prints source text. A count is labelled `estimate:<name>` when it comes
from a character heuristic (`estimate:chars-div-3.6` is the default) and
`exact:<name>` only when the provider reported the usage (`exact:provider-usage`
for the serialized request total). The command is local-only: it reads the
report files and never contacts a model server.

The GUI exposes the same read-only view in the Workspace panel's **🧪 Prompt**
tab (`GET /api/prompt/report`), scoped to the current session. Pick a run (and
optionally a comparison run) to see the section table, the pruned entries and
the metadata-only diff.

## v0.8.0 features

Version 0.8.0 adds an execution trace view, Creator Mode, a security-audit DAG,
optional local dictation, rate-limit auto-continue, the unified chat composer, and
EoCC compaction with size-aware defaults. Every setting named below is listed in
[CONFIG.md](CONFIG.md#v080-settings).

### Execution Trace Inspector

The **Trace** panel in the GUI workspace shows one run as a live, searchable span
tree: turns, prompts, LLM calls, tool calls, gates, compactions and the autopsy
verdict. Pick a run in the Run selector (Last run is the default), filter by kind
(LLM, Tools, Gates, Compaction, Errors), or search spans, payloads and hashes.

Each span shows its timing, token counts and the KV prefix boundary, which marks
where the cached prompt prefix ends. When orchestrator or user-directed thinking
policy ran, the Trace header also shows the **Thinking policy** card (`thinking_policy`
and per-work-package `thinking_decisions`, including requested vs. effective level,
`max_thinking_level` clamping, override status, and `gate:thinking_policy` spans).
The payload is redacted before display. The view reads local logs only and makes no
model call. **Debug Report** saves a redacted report that you copy or share yourself;
nothing is sent.

### Creator Mode and create-skill

`pedacito create-skill NAME` turns a description into a validated package. Pass
the description with `--prompt TEXT`, or pipe it in with `--from-chat`.

```bash
pedacito create-skill review-helper --prompt "Review diffs for missing tests"
pedacito create-skill rename-helper --kind codemod --prompt "rename foo to bar" --dry-run
pedacito create-skill notes --scope user --from-chat --json
```

- The package is written only inside `.pedacito/packages/NAME` (or the user store
  with `--scope user`), through the same containment checks as every other write.
- Every artifact passes the package audit and an offline evaluation before reload.
  Prompt-only skills and commands reload when the verdict is clean.
- Generated code is never imported or run. A hook or codemod sets
  `requires_trust`, so it stays inert until you run `pedacito trust`.
- `--dry-run` validates and previews without writing.
- In the TUI, `/create-skill NAME [--kind K] [--scope S]` runs the same flow.

### Security audit with pdc audit

`pedacito audit` (short form `pdc audit`) reviews a repository in two stages.

```bash
pdc audit . --offline          # deterministic pre-scan, zero model calls
pdc audit .                    # adds the security-review DAG, bounded by --max-cost and --max-minutes
pdc audit . --severity high --json
pdc audit . --fix F-001        # apply one selected finding in an isolated worktree
```

The read-only pre-scan always runs first. The DAG comes from the
`pedacito-security-audit` starter pack. It runs only when the unattended D14 gate
passes. `--fix` applies only the ids you name, inside a separate git worktree. Your
branch is never edited. Review that worktree diff, then merge it yourself. Every
error, evidence string and diff is redacted before output.

### Local voice

Dictation is local. Install the optional extra, or point at a whisper.cpp binary:

```bash
pip install "pedacito[voice]"          # faster-whisper backend
```

- `voice_backend` chooses `auto`, `faster-whisper`, `whisper-cpp` or `off`.
  `voice_model` chooses the Whisper size (`tiny`, `base`, `small` or `medium`).
- `whisper_cpp_bin` names a whisper.cpp executable. It is trust-gated, so a
  project's own `.pedacito.toml` cannot set it without `pedacito trust`.
- In the chat composer, **🎤 Dictate** starts recording on the first press and
  stops on the second. The transcript is added to the draft and never sent on its own.
- `/voice WAV` in the TUI transcribes a local WAV file.

Audio is never sent off the machine, and the optional packages load only when you
use voice.

### Rate-limit auto-continue

When a hosted provider rate-limits a run, the chat shows a **Rate limited** notice
with a reset countdown. Short cooldowns are waited out inline. Longer ones park the
task. Tick **Auto-continue when limits reset** to resume the task automatically when
the cooldown expires. The setting is `auto_resume_rate_limits`, and it is off by
default. A paused task keeps its journal entry, so a restart can still resume it.

### Unified chat composer

One composer handles every message. In **auto-route** it chooses Ask, Task, Auto or
Plan from the wording and from the model band. Click a mode pill to pin the mode.
In the TUI, `/chat-mode [auto-route|ask|task|auto|plan]` shows or changes the pill.
`unified_chat_default_mode` sets the starting mode.

- A read-only question never edits files or runs commands. Moving to edits or shell
  execution goes through `PolicyEngine` and `permission_mode`, so the agent asks first.
- Press **? Help** (or `/how QUESTION` in the TUI) for an answer that stays out of
  the chat thread.

### Compaction, size bands and hosted cost

- **EoCC** is on by default. Older turns fold into one handoff brief when the context
  nears its ceiling. `compaction_regime = "sac"` opts into the experimental semantic
  state, and `"legacy"` restores overflow-only folding.
- **Size bands** are chosen by `pedacito/tiers.py`: `<=14b`, `15b-39b`, `40b+` and
  `hosted`. Context and calibration results outrank the parameter count.
- **Hosted cost**: `cost_optimization`, `service_tier`, `provider_plan` and
  `hosted_scratch_threshold_chars` control spend. Local servers are never throttled,
  and a flat-rate `provider_plan` is never downgraded.

## v0.9.0 features

### CLI polish and unified onboarding

Bare `pdc` now opens the `tui` when a config exists and the guided `setup` wizard
otherwise, and `pdc --help` prints a grouped command menu instead of one long flat
list. `pdc init` onboards a fresh repo in one command (test-runner/linter detection,
`.pedacitoignore`, starter `AGENTS.md` + `.pedacito.toml`), `pdc doctor --fix` repairs
broken state, `pdc plan --clear`/`--purge` manage the active plan, `pdc config --keys`
manages named credentials, and `pdc index scope` manages the index exclusions. The
`setup` wizard now covers hosted providers too (no VRAM prompt), and
`pdc models recommend` / `pdc models update-catalog` cover the model-catalog path.
`pdc ask "prompt"`, piped stdin and `-p`/`--print` make one-shot scripting clean.

### TUI overhaul (v0.9.0)

The TUI now runs each task on a non-blocking worker thread while the main loop keeps
painting: the transcript live-scrolls, `Esc` cancels the running task, `Ctrl+O`
expands/collapses tool cards, `/btw` asks a side question, `Ctrl+K` switches to the
quick prompt, and `/queue` manages the busy queue. Mid-run **steering** and
**clarifying questions** are collected by the main loop, so the worker never reads
stdin. `Ctrl+C` is safe on POSIX: at an idle prompt it clears the unsent draft, and a
second press during a run exits; `SIGWINCH` resizes the layout live. `Ctrl+P` cycles
the profile, and `Ctrl+L` cycles the model. Permission prompts render as wrapped
single-key banners, and the `/` popup filters built-in slash commands plus your
`.pedacito/commands/*.md` templates. New slash commands include `/resume`, `/copy`,
`/auth`, `/ignore`, `/persona` (with `/picard` alias), `/plan clear`, `/bell` and
`/think-view`. The calibration badge is honest (it checks the saved card rather than
assuming), and the footer reports VRAM plus TTFT/prefill/decode/cache-write telemetry.

### GUI & Desktop (v0.9.0)

The browser GUI and PySide6 desktop shell gained: a **Command Palette**
(`Ctrl/Cmd+K`), inline live-streaming **Reasoning & Tool-Call timeline cards**, a
streaming **Command Runner / Terminal drawer**, a **Workspace File Tree** with a
line-numbered viewer ("Ask about selection"), full GFM Markdown with offline syntax
highlighting and code Copy, diff hunk comments plus **Request Revision**, an **Index
Scope Picker**, Quick Index defaults (`Shift+Click` for AI summaries), **Providers &
API Keys** (OS keyring, multi-key PAYG/coding-plan), curated MCP recipes, custom
`.pedacito/commands/*.md` `/` templates, **External Roots & Grants Manager**, **Clear
Plan**, a Persona dropdown, attention alerts, and PySide6 desktop CORS/Wayland fixes.

## v0.7.1 features

### Ephemeral `/btw` side questions

`/btw QUESTION` asks one tool-free side question. In the GUI, use the **/btw**
button in the composer (or type `/btw QUESTION` there); the answer appears in an
overlay. In the TUI, `/btw` reopens the last answer and `/btw clear` discards it.
The answer is never written to the transcript, the SessionStore or the coding
prompt, so the main conversation's KV cache is not disturbed. A dot on the button
marks an answer that arrived while the overlay was closed. `Esc` closes the
overlay in the TUI.

### Live diff pane and message undo (TUI)

`/diff pane` (alias `/diff live`) opens a fullscreen working-tree diff beside the
transcript. It needs at least 100 columns; `/diff off` closes it, and a plain
`/diff` prints the diff as text. On an empty prompt, `Esc` restores your last sent
message into the editor for correction.

### Thinking level & reasoning effort: `--think`, `profile:level`, `/think`, and GUI controls

Pedacito unifies thinking across the CLI, TUI, and GUI using the canonical scale
`default`, `off`, `on`, `low`, `medium`, `high`, and `xhigh` (`--effort` and
`/effort` remain compatible aliases accepting `minimal`/`max`):

- **GUI topbar Think selector.** A compact **Think** dropdown sits directly beside
  the topbar **Profile** selector. It populates **only** the levels valid for the
  active tab's model (`N/A` disabled for `none` models, `Default / Off / On` for
  toggle models, omitting `Off` for always-on models such as `gpt-oss` / `Inkling`,
  and full levels for multi-level models) and surfaces honest server hints (such as
  LM Studio server-side toggles or llama-server `--reasoning on/off`) in its tooltip.
  Changing it calls `POST /api/thinking` for **only the active tab** without mutating
  `config.toml` or sibling tabs.
- **GUI Settings → Profiles.** Under **Reasoning & Execution Overrides**, configure
  each profile's `thinking_level` (filtered to that profile's model capabilities),
  `max_thinking_level`, and `allow_orchestrator_thinking_override`.
- **CLI & inline suffixes.** Pass `--think LEVEL` (or `--no-think` / `--effort LEVEL`),
  or append `:level` to `--profile NAME:LEVEL` or `--model MODEL:LEVEL` (for
  example `--profile deepseek:high` or `qwen3:32b:off`; version/quant tags such as
  `qwen3:32b` are preserved).
- **TUI.** Use `/think [default|off|on|low|medium|high|xhigh]` (or `/effort LEVEL`).
- **Ceiling & orchestrator policy.** `max_thinking_level` (default `high`) caps every
  request. When `allow_orchestrator_thinking_override = true`, user directives
  (e.g. *"use low thinking for routine WPs and high for security review"*) and task
  complexity policy adjust thinking within that ceiling. See
  [CONFIG.md](CONFIG.md#unified-thinking-capability-system-thinking_level-max_thinking_level-allow_orchestrator_thinking_override).

### Model cycling: `Ctrl+P` and `Ctrl+L`

In the TUI, `Ctrl+P` moves to the next configured profile (and its model) and
`Ctrl+L` moves to the previous one. Each switch happens at a safe turn boundary;
while a turn is running, the switch is refused with a message to wait for the
turn to finish.

### Sandbox mode: `--sandbox-mode` and `sandbox_mode`

`sandbox_mode` sets how far the OS sandbox confines the commands a run executes:

| Value | Effect |
|---|---|
| `read-only` | the project is read-only; only a private temp directory is writable |
| `workspace-write` (default) | the project and a private temp directory are writable |
| `danger-full-access` | no filesystem confinement |
| `off` | same as `sandbox = false`, the legacy opt-out |

Set it per run with `--sandbox-mode MODE` on `ask`, `auto`, `goal` and `tui`, or
in the config. It is independent of `approval_policy`, which decides how each
capability request is approved, so a run can be `never` (no prompts) and still be
sandboxed. Details, including the Linux Landlock fallback, are in
[SECURITY.md](SECURITY.md#sandbox-mode-and-approval_policy-compose-independently).

```bash
pedacito ask . "fix the failing test" --sandbox-mode read-only
```

### Skill doctor and package eval

`/skill-doctor` in the TUI, or `pdc skills doctor`, audits each skill's prompt
token cost, trigger count, last trigger time and bloat warnings. Add `--json` for
machine output.

`pdc pkg eval NAME_OR_PATH` (also `pdc package eval`) measures a package's prompt
cost and trigger behaviour. The default `--offline` mode is a deterministic local
audit. `--live` runs the task ids you pass with `--tasks ID ...` against the model.
Add `--json` for machine-readable output.

```bash
pdc skills doctor --json
pdc pkg eval ./my-package --json
pdc package eval my-package --live --tasks task-1 task-2
```

### MCP Codemode (`mcp_code`)

Codemode is opt-in (`mcp_codemode = true`) and lets the model chain several MCP
tool calls in one short Python snippet. It is described in
[SKILLS_AND_TOOLS.md](SKILLS_AND_TOOLS.md#mcp-codemode-mcp_code).

## v0.6.0 features

v0.6.0 adds multi-repo workspaces, resumable agent workflows, declarative personas,
portable model packs, a screen-reader mode, more interface languages, high-contrast
themes and an opt-in telemetry export. Each one is described below with the commands
that drive it.

### Multi-repo workspaces

A workspace groups several repositories, such as the packages of a monorepo or sibling
repositories on disk, under one set of indexes.

```bash
pedacito workspace init                     # write a starter .pedacito/workspace.toml
pedacito workspace list --root ~/code/platform --json
pedacito workspace status                   # which roots have an index
pedacito workspace index                    # build each root's index: no summaries, no model call
pedacito workspace init --force             # overwrite an existing manifest
```

A workspace manifest is `.pedacito/workspace.toml`. It is inert TOML, read with
Python's `tomllib` and never run. Its `[[roots]]` tables mount repositories that live
outside the project. Each root has an `alias` and a `path`, and may set `package_name`,
`language` (`python`, `js`, `ts`, `rust`, `go`), `policy_file` and `read_only`:

```toml
[[roots]]
alias = "core"
path = "../core"
package_name = "@acme/core"
language = "ts"
```

Monorepo members declared in `pyproject.toml`, `package.json` workspaces, `Cargo.toml`
or `go.work` are found without a manifest. External roots are used only after you run
`pedacito trust` on the project, and a root's own policy can only narrow the workspace
policy. `workspace index` prints the file and chunk counts for each root. Cross-repo
import resolution is available to library callers (`MultiRepoWorkspace.resolve_cross_repo_imports`);
the CLI does not print it yet.

### Strict cost budget scope and the $2 per-call ceiling

With `strict_cost_budget = true`, `max_cost` is enforced as a task-scoped
reservation ledger: every billable call reserves its known-pricing worst-case
cost before dispatch. The task scope is one durable ledger/root (`root_task_id`).
A daemon session owns one such ledger, so a stale-state retry (or another client
prompting the same session after the boundary fired) reloads the authoritative
spend and cannot reset the boundary; a fresh session/task root starts a fresh
task budget, and session-level totals aggregate task roots. CLI invocations bind
to an existing task root with `PEDACITO_USAGE_ROOT_TASK_ID` (or a reused
`root_task_id`).

Independently of `max_cost`, a single call cannot reserve more than the hard
**$2.00 per-call liability safety ceiling** (`MAX_LIABILITY_RESERVATION_USD`).
`--max-cost` and `--strict-cost` never raise that per-call ceiling; a refusal
names the $2 ceiling and its hard-bound source explicitly instead of failing
silently. Snapshots, receipts, CLI JSON `budget` and daemon session metadata
expose `effective_limits` with the effective task cap, per-call bound and
scope.

### Agent workflows

A workflow is a graph of nodes in `.pedacito/workflows/NAME.toml`, or in `.yaml` or
`.yml` using a small YAML subset. Each node has an `id`, a `kind`, and optionally a
`persona`, a `prompt` and `depends_on`, which lists the nodes that must finish first:

```toml
name = "review-loop"
max_cost_usd = 2.0
max_minutes = 30
max_parallel = 2

[[nodes]]
id = "plan"
kind = "persona_task"
persona = "planner"
prompt = "Plan the retry change"

[[nodes]]
id = "review"
kind = "persona_task"
persona = "reviewer"
prompt = "Review the plan for missing edge cases"
depends_on = ["plan"]
```

The node kinds are `persona_task` (one bounded task run with a persona), `goal` (a goal
loop with a verifier), `subagent_parallel` (bounded parallel helpers) and
`blackboard_sync` (publishes or reads handoffs on the daemon blackboard).

```bash
pedacito workflow list --personas              # workflows, then the personas they can use
pedacito workflow validate review-loop         # check the graph; no model call; exit 1 when invalid
pedacito workflow run review-loop --max-cost 1.00 --max-minutes 20 --json
pedacito workflow status                       # newest run; pass a run id for one run
pedacito workflow resume wf_0123456789abcdef   # continue an interrupted run
```

`--max-cost` and `--max-minutes` override the spec's limits for that run. One budget
covers the whole run, not each node, and a `max_cost` set in your config also applies.
`run` stops before starting when the graph is invalid. A node that can edit files runs
unattended only after the sandbox gate passes (see [Safety and trust](SECURITY.md)).

Each run is saved to `.pedacito/workflows/runs/<run_id>.json` after every change to a node,
with secrets redacted. `resume RUN_ID` keeps the nodes that are `done`, re-runs the rest
(`pending`, `failed` or `skipped`), and counts the cost already spent against the budget.
The spec is found again by the name the run recorded, so keep the spec file in place.
A run ends as `done`, `failed`, `budget_exceeded` or `cancelled`, and `run` and `resume`
exit `0` only for `done`.

### Personas

A persona is a Markdown file. The body is the system prompt, and the optional frontmatter
sets what the persona may do:

```markdown
---
name: security-reviewer
description: Read-only security review
allowed_tools: [read, grep, find, outline, diff]
read_only: true
max_cost_usd: 0.25
---
You are a careful security reviewer. Report each finding with its file and line.
```

Personas live in `.pedacito/agents/NAME.md` in the project, or in `agents/NAME.md` in your
user config directory. Five personas ship with Pedacito: `planner`, `builder`, `reviewer`,
`tester` and `documenter`. A project or user file with the same name overrides the bundled one.

```bash
pedacito ask ~/code/app -t "review the retry change" --persona reviewer
pedacito chat ~/code/app --persona tester
```

`--persona` is accepted by `ask` and `chat`. The config key `default_persona` applies one
to them when `--persona` is not given.

A persona can only narrow what your workspace already allows:

- `permission_mode` and `approval_policy` are intersected with your own settings. A
  persona that asks for `danger` under `ask` stays at `ask`.
- `read_only: true` removes every write capability and forces plan mode.
- `allowed_tools` and `denied_tools` narrow the tool list. They cannot re-enable a tool
  your workspace has disabled.
- `max_steps` and `max_cost_usd` only lower caps that already exist.

### Model pack export and import

A model pack moves model profiles between machines without their API keys:

```bash
pedacito models pack export my-rig --pack-profile fast --pack-profile big --out ./packs
pedacito models pack import ./packs/my-rig.json            # preview only: nothing is written
pedacito models pack import ./packs/my-rig.json --apply    # add its profiles and cards to your config
pedacito models pack list                                  # packs in your user model-pack folder
```

- Without `--pack-profile`, `export` uses the active profile. `--out` takes a `.json` file
  or a folder, in which case the file is named `NAME.json`. Without `--out`, the pack goes
  to the user model-pack folder.
- Packs strip credential keys such as `api_key`, `token` and `password`, and export refuses
  any raw secret left after redaction. Calibration cards for the exported models are included.
- `import` without `--apply` validates the file and changes nothing. With `--apply`, profiles
  that do not exist yet are added to your user config, skipping any whose server and model
  already match a profile. The cards are merged into your model cards file.

### Screen-reader mode

The TUI can drop its full-screen layout for linear text that a screen reader can follow
line by line:

```bash
pedacito tui ~/code/app --screen-reader
```

You can also set `ACCESSIBLE=1` or `PEDACITO_SCREEN_READER=1` (PowerShell:
`$env:ACCESSIBLE = "1"`; the values `1`, `true`, `yes` and `on` count), set
`screen_reader_mode = true` in your config, or toggle it in a session with `/a11y on`,
`/a11y off` or `/a11y status`. A bare `/a11y` flips the current state. Turning it on
announces only the output produced from then on.

In this mode the TUI writes one plain line per event, with no cursor movement, box drawing,
spinners or colour (`NO_COLOR` is honoured). Each line starts with a tag:

| Tag | What it marks |
|---|---|
| `[STATUS]` | progress and notices |
| `[TOOL]` | a tool call |
| `[DIFF]` | a proposed or applied edit |
| `[PERMISSION]` | a permission request waiting for your answer |
| `[ERROR]` | a failure |
| `[ANSWER]` | the model's reply |

### Interface languages

The interface ships in seven languages: `en`, `es`, `fr`, `de`, `pt-br`, `ja` and `zh`.
English and Spanish also have full documentation. The other five translate the interface
only, so these guides stay in English and Spanish.

```bash
pedacito --lang fr tui ~/code/app       # for this run only
```

Set `PEDACITO_LANG` (for example `PEDACITO_LANG=de`) to choose the language in your environment.

In the TUI, `/lang pt-br` switches the interface and saves the choice. `F3` toggles only
between English and Spanish. Region tags such as `zh-CN` also work for `--lang` and `/lang`.

### High-contrast themes

The GUI theme setting includes two WCAG AAA schemes, which meet a 7:1 contrast ratio for
text: `high_contrast_dark` (black background, light text) and `high_contrast_light`
(white background, dark text). Choose one from the theme picker in Settings, or set it in
your config:

```toml
gui_theme = "high_contrast_dark"
```

### Opt-in telemetry export

Pedacito can export traces through OpenTelemetry to a collector that you run. It is off
by default and has no command-line switch. Turn it on in Settings (search `otel_`) or in
your config:

```toml
otel_enabled = true
otel_endpoint = "http://127.0.0.1:4318/v1/traces"
otel_headers_env = "PEDACITO_OTLP_HEADERS"   # name of an environment variable holding key=value pairs
otel_include_prompts = false                 # default: prompt and response text stays out of spans
```

Export runs asynchronously, and every attribute is scrubbed for secrets. Endpoints with
embedded credentials are refused. A project's own config can enable export only after
`pedacito trust`. The keys are described in the [configuration reference](CONFIG.md#configuration-reference).

## Built-in help: `pedacito how`

For model selection, VRAM sizing, thinking settings, and role routing, see the
[model guide](../MODEL_GUIDE.md). It has concrete starting points for under 8 GB,
8 to 16 GB, and 24 GB of VRAM, plus hybrid local and cloud role routing.

`pedacito how` answers questions about using Pedacito from a built-in
**structured reference index**: every CLI command and flag, the exact GUI
navigation path for each feature (including ✦ Refine Prompt, the permission
dialog, web access, green ratchet rollbacks and the benchmarks), and every
config setting with its default, GUI location and `config.toml` form. It needs no project and no index. A model
connection is optional: when a fast model server is reachable it rewrites the
retrieved facts into a short answer; otherwise the deterministic GUI/CLI/setting
cards print immediately.

```bash
pedacito how "how do I disable thinking?"       # model synthesis if available
pedacito how --offline "how do I import models?" # instant, no model needed
pedacito how --json "how do I reset my config?"  # structured matches + answer
pedacito how                                      # interactive
```

It accepts `--url`/`--server`, `--model`, `--api-key`, `--vram`/`--vram-gb`,
`--config`, and `--profile`, plus `--offline`/`--fast` and `--json`. The GUI's
**How ?** composer tab exposes the same reference with topic chips, copyable CLI
commands and **Open in Settings** buttons.

## Everyday workflow

The project path is the first argument; state lands in `<project>/.pedacito/`.

```bash
pedacito index   ~/code/anki                       # build the index (cached)
pedacito ask     ~/code/anki -t "make the leech threshold configurable"
pedacito explain ~/code/anki -q "how does the scheduler pick the next card?"
```

### `index`

Parses the project into files, symbols, and line ranges, and adds one-line LLM
summaries. `--no-summaries` builds the static index only (no model calls);
`--resummarise` regenerates cached summaries. Summaries are cached by content
hash, so re-indexing costs only what changed. `ask` and `chat` refresh the index
automatically; edits you make in your editor are detected on the next run.

Free inspection commands (no model needed):

- `pedacito files PROJ`, every candidate file and why it was kept or skipped.
- `pedacito cost PROJ`, estimated LLM calls and time for a first index
  (`--tps` sets your tokens/second).
- `pedacito map PROJ`, print the index (`--tier auto|flat|cards|dirs|ranked`).

### Multimodal chat input

Send images with a task to a vision-capable model: up to **4 images, 10 MB
each**, as PNG, JPEG, WebP or GIF.

- **CLI**: `--image PATH` (repeatable), e.g. `pedacito ask . -t "match this mockup" --image mock.png`; `new` accepts it too.
- **GUI**: paste with `Ctrl+V` / `Cmd+V`, drag and drop onto the composer, or click `📎 Attach`.
- **TUI**: `/attach [PATH | list | clear]` or `@image.png`.

### `ask`

Gathers the source the task needs, then proposes edits. **It is a dry run by
default**: you see a diff and nothing is written.

```bash
pedacito ask PROJ -t "..." --apply      # write immediately
pedacito ask PROJ -t "..." --review     # side-by-side sign-off page
pedacito ask PROJ -t "..." --reindex    # force a fresh index first
pedacito ask PROJ -t "..." --plan       # split a multi-part task into steps
pedacito ask PROJ -t "..." --jsonl      # one JSON event per line on stdout
```

`--refine` runs one Prompt/Spec Architect pass first: a one-line idea becomes a
five-section spec (objective, files, interface contracts, requirements, and
verification) grounded in the real file tree, and the run uses that spec. If no
model answers, a deterministic fallback writes the same sections, so the flag
never stops the run. See [../TECHNIQUES.md §17](../TECHNIQUES.md#17-the-promptspec-architect).

Other useful flags: `--steps N` (lookup limit), `--strict` (exit 1 when a task
applied edits but left a failed edit block or impacted tests still failing
after the repair rounds), `--model`, `--url`, `--profile`,
`--role planner=big` (route one job to another profile for this run),
`--auto-delegate` / `--no-auto-delegate` (specialist delegation per run; `--auto-route` / `--no-auto-route` remain compatibility aliases; see
[Specialist auto-routing](ARCHITECTURE.md#specialist-auto-routing)),
`--creative` (creative/design Builder mode for this run; see
[Creative / design mode](#creative--design-mode)),
`--config`, `--root`, `--exclude`, `--include`, `--ext`.

**Plan mode.** A task that changes three things in one context window usually
gets the first done, the second half done and the third forgotten. `--plan`
(or `plan_threshold`, which a model card sets for weaker models) gives each
change its own window, lookups, evidence checks and rollback. A task that
names five or more files is planned even when `plan_threshold` is 0, the
default, and what a strong model's card picks, because width is a
window-capacity problem, not a skill problem; an explicit `plan_threshold` in
your config still governs, and `--no-plan` opts one task out. A task written as
bullets or several clear requirements is split deterministically, with no model
call; anything else goes to the `planner` role (which may declare
`depends_on`). The plan is a markdown checklist in `.pedacito/plans/` you can
read and edit (`--review-plan` pauses for that). After a failed step the planner
is asked once to revise the remaining steps (`max_replans`).

**Machine-readable runs.** `--jsonl` prints every event (steps, model calls with
token usage, the final answer and the diffs) as one JSON object per line on
stdout and moves the human text to stderr, so an editor plugin or script can
drive Pedacito. For one closing verdict object instead of an event stream, use
`--json` (see [Headless and automation](#headless-and-automation)). Writing
runs (`--apply`) take a per-project lock
(`.pedacito/run.lock`); a second writer is refused while the first is alive.

**Steering and questions.** In `chat`, anything you type while the model is
working is delivered at its next step ("stop reading tests, it's in
`sync.py`") without disturbing the cached prompt prefix (`allow_steering`). In
an interactive `ask`/`chat` the model also gets a `question` action for genuine
ambiguity, at most twice per task; in `auto`, `--jsonl` and `--json` it never
asks and states its assumption instead.

Every write snapshots the originals first; `pedacito restore PROJ` undoes the
last one.

### `explain`

Answers questions about the indexed project in prose, with no edits. It never
builds an index; run `pedacito index` first.

```bash
pedacito explain PROJ -q "trace the flow from answer to schedule"
pedacito explain PROJ                   # interactive
```

### Seeing a GUI or web page

A text model can't see a window. `screenshot` and `browser` turn it into
evidence it can act on:

```toml
allow_screenshots = true
allow_browser = true
allow_shell = true                  # only needed to launch the app or server
vision_model = "your-vl-model-id"   # optional: multimodal model on the same server
```

`browser` takes a URL or a server command that prints one, plus optional
actions:

```text
browser  command="python main.py"  pattern="press Enter; wait 3"  start=4
```

The `pattern` grammar also covers `hold ArrowUp 1.5` (a key kept DOWN for N
seconds, an instant `press` can fall between two samples of a fixed-timestep
game loop), `click #start`, `fill #name Ada`, `type hello`, and `eval` (JS in
the page). This reliably catches black screens, blank pages, missing text, and
console errors; it does not judge visual quality. PNGs are saved under
`.pedacito/screenshots/`. For your own eyes, the GUI's 🌐 Preview tab renders
the project's HTML live as a run writes it (see [Live Preview](#live-preview)).

### Session consolidation

Long sessions fill the context window. Consolidation distils the recent
history into one structured handoff of under 400 tokens — **Goal & Context**,
**Files Modified & Key Decisions**, **Verified Test Status**, **Open Next
Steps** — built from harness facts (tasks, applied/failed edits, test results,
decisions), never invented prose. It saves `.pedacito/consolidated_session.md`,
pins durable decisions to `memory.md`, and resets the live buffer so the next
turn starts from the handoff alone:

- **GUI**: the **Consolidate Session** button in the telemetry footer (or
  **Project ▾ → Consolidate session…**). The transcript restarts from the
  handoff card and the Context Meter updates immediately.
- **CLI chat**: `/consolidate` (alias `/compact`); the next task is seeded
  with the handoff. `pedacito memory PROJ --consolidate` runs the same
  distillation over the newest session transcripts and prints the checkpoint.
- **RPC**: `{"id": 1, "op": "consolidate"}` (or `"method": "consolidate"`,
  alias `compact`) answers with `before_tokens`, `after_tokens` and the
  handoff; refused while a task runs.

## Headless and automation

`pdc ask` is already the non-interactive one-task entry point: it needs no TTY,
takes the task on the command line, and leaves state under `.pedacito/`.
`--json` turns the run into one machine-readable verdict for CI and eval
harnesses; `--jsonl` remains the streaming alternative (one event per line).
`--json` and `--jsonl` are mutually exclusive and are rejected together with a
clear error.

```bash
# One summary object on stdout; every human line goes to stderr.
pdc ask . -t "add retries to the sync client" --apply --json

# Same, with a one-run verification command; verify_passed reports its result.
pdc ask . -t "fix the failing parser tests" --apply --json --verify-cmd "pytest -q"
```

The stdout shape is exactly this object (no extra keys, no prose, one object at
run end):

```json
{
  "ok": true,
  "model": "qwen2.5-coder-14b",
  "provider": "LM Studio",
  "turns": 7,
  "elapsed_sec": 12.345,
  "tokens": {"prompt": 8123, "completion": 1456, "tok_per_sec": 23.4},
  "files_changed": ["src/sync.py"],
  "verify_passed": null,
  "diff": "--- a/src/sync.py\n+++ b/src/sync.py\n@@ -1,3 +1,4 @@\n...",
  "diff_truncated": false
}
```

| Key | Type | Meaning |
|---|---|---|
| `ok` | bool | Task success. Not the exit code: a run without `--strict` can exit 0 while a red verification or a failed edit block makes `ok` false. The process exit code keeps its existing semantics. |
| `model`, `provider` | string | The model and endpoint label that answered, from the run telemetry. |
| `turns` | int | **Model calls** in this run, exactly `events.RunTelemetry.summary()["calls"]`: every gather step, answer, planning and repair request counts once. |
| `elapsed_sec` | float | Model-call time accumulated by the run telemetry (`elapsed_s`), not wall-clock time. |
| `tokens.prompt` / `tokens.completion` | int | Prompt and completion tokens across those calls. |
| `tokens.tok_per_sec` | float | Completion tokens per second of model time. |
| `files_changed` | list[string] | Project-relative paths whose bytes the applied run changed (empty on a dry run). |
| `verify_passed` | bool or null | The run's verification outcome. `null` means no verification ran. With `--verify-cmd` (or a configured `auto_verify`) it is that command's result; otherwise it is the post-edit impacted-test verdict when those tests ran. |
| `diff` | string | Combined unified diff of the applied changes, capped at 200,000 characters. |
| `diff_truncated` | bool | `true` when the diff was cut at that cap. |

`--json` implies `--no-review`: it never opens the review page or a pager and
never prompts for a plan, a question or a permission decision. The task text
itself is never echoed into the object, and `diff`/string fields pass the same
`redact_secrets` masking as logs, so a secret planted in the task cannot come
back out on stdout (set `redact_secrets = false` only if you deliberately want
unmasked output).

`--verify-cmd "COMMAND"` overrides `auto_verify` for this single run **in
memory only**: the live config gets the command plus a `sources` entry of
`--verify-cmd`, and no config file is written or rewritten. It runs once after
an applied task; a skipped dry run therefore leaves `verify_passed` null.

### Saving trajectories for SFT/GRPO

`--save-trajectory` writes one full-prompt JSON transcript per task run to
`.pedacito/trajectories/`, for dataset filtering and fine-tuning. It is the
opt-in counterpart to `replay` (which stores only a hash and a short redacted
preview), so it contains the real prompts; every string is redacted and the
file is re-scanned for secrets before it is written. The same capture is
available everywhere through `record_trajectories = true`; the flag turns it
on for this `ask` run only without touching the config file.

```bash
pdc ask . -t "fix the retry loop" --apply --save-trajectory
```

Each file is `{"metadata": {...}, "messages": [...]}`, where `messages` is the
ChatML/OpenAI-shaped transcript actually exchanged (system/user/assistant
turns, tool calls and tool results). Keep only the runs whose verification
passed before building a dataset:

```python
import json
from pathlib import Path

kept = []
for path in Path(".pedacito/trajectories").glob("*.json"):
    record = json.loads(path.read_text(encoding="utf-8"))
    meta = record["metadata"]
    if meta["verify_passed"] is True:          # null = no check ran
        kept.append({"messages": record["messages"], **{
            key: meta[key] for key in (
                "task_hash", "model_id", "provider", "edit_format",
                "harness_version", "started_at", "elapsed_s", "tokens")
        }})
Path("dataset.jsonl").write_text(
    "\n".join(json.dumps(row, ensure_ascii=False) for row in kept),
    encoding="utf-8")
```

`verify_passed` is the task's own post-edit impacted-test verdict
(`true`/`false`/`null`); `null` means no in-task check ran, so `is True`
deliberately excludes unverified runs. A `--verify-cmd` runs once after the
task, so its result is reported by `--json`; the trajectory records the
in-loop verification that existed when the task finished. The full metadata
contract and the privacy trade are in
[SECURITY.md — Trajectory export](SECURITY.md#trajectory-export).

## Local packages and custom commands

`pdc pkg install PATH` installs a validated `pedacito-package.toml` package into
the user store; add `--scope project` to use `.pedacito/packages/` instead.
Git URLs are cloned with Git and package code is not imported or run. Use
`pdc pkg list` and `pdc pkg reload` to see BOTH stores (each row is tagged
`(user)` or `(project)`); pass `--scope user|project` to filter. Use
`pdc pkg audit NAME` and `pdc pkg uninstall NAME` to inspect and manage the
lockfile; an untrusted audit prints the exact
`pdc trust --package NAME_OR_PATH` command to review and pin it.

Package-defined command templates are invoked in the TUI as `/command-name`.
They accept `$ARGUMENTS`, `$1` through `$9`, and safe project-relative `@file`
arguments. `/reload` refreshes package metadata and themes without executing
package code. Hooks and codemods need both a trusted package manifest and the
explicit `allow_package_hooks` or `allow_package_codemods` setting.

Four starter packs ship inside the package and install offline by name:
`pedacito-small-model-pack` (short loops and exact edits),
`pedacito-python` (test-first changes and typing), `pedacito-web`
(accessibility and responsive layout) and `pedacito-git` (safe commits and
pull requests). `pdc pkg list` prints their names:

```sh
pdc pkg install pedacito-python --scope project
pdc pkg audit pedacito-python
```

Installing a starter pack is the same reviewed install as any other package:
its skills join the catalog and its command files become `/command-name` in
the TUI. No network call runs, and package code is never imported.

### Path-scoped instructions

Pedacito reads the first instruction file at the project root (`PEDACITO.md`,
`AGENTS.md`, `CLAUDE.md` or `GEMINI.md`) into the system prompt. When a task
names a file, Pedacito also reads nested `AGENTS.md`, `CLAUDE.md` or
`GEMINI.md` files from each ancestor directory, root to leaf, and places them
just before the task. A `web/AGENTS.md` therefore governs edits under `web/`
without entering every prompt.

The root file is not repeated, nested files are deduplicated, and a task that
names no scoped path adds no instruction token. `use_project_instructions =
false` disables both forms, and `max_instruction_chars` caps the injected text.
Sensitive files, `..` traversal and symlinks that escape the project are
refused.

## Pinning context with `@`

Mention a file or a symbol with `@` in your prompt, and Pedacito pins its exact source into the
run. The pinned context is carried into every phase of the task (lookup, answer and edit), so the
model cannot miss it or quietly work from a different version.

```text
Make @src/app.py retry on timeout, and keep the signature that @Store.save uses.
```

### What `@` accepts

| Form | Resolves to |
|---|---|
| `@path/to/file.py` | An exact relative path |
| `@file.py` | A unique basename, when only one file has that name |
| `@app` | An unambiguous case-insensitive prefix or fuzzy match on a file name |
| `@Class.method` | An exact qualified name |
| `@file.py:symbol` | A symbol in a specific file |
| `@symbol` | A unique indexed member name |

Two things are ignored on purpose: email addresses (`name@domain.com`), and decorator lines in
fenced Python blocks. A mention that matches no unique file or symbol is not pinned.

### Manage pins in the TUI

`/pin` shows the pins for this session. `/pin add REF` adds one explicitly, `/pin remove REF`
removes one, and `/pin clear` removes them all.

### Skills: catalog on demand, and manual injection

Skills are markdown checklists with YAML frontmatter (`name`, `description`, optional
`triggers`). Pedacito keeps the catalog in the prompt (names and one-line descriptions) and
loads a full body only when the model asks for it with the `skill` action. Up to two trigger
matches are selected automatically for a task. Project skills override user skills, which
override the bundled library; `pedacito skills list|show|add|draft|rm` manages the files.

To force one into the next task yourself, without waiting for a trigger match:

```text
/skill add-a-test          # TUI: load the full body into the next task
```

The body is validated now, then carried through the same **Explicitly Pinned Context** block
as `@file`/`@symbol` pins, above the map, and it is never evicted by token pruning.
`/skills` lists names, `/pin remove skill:add-a-test` unpins one, and `/pin clear` unpins
everything. In the GUI open **Skills library & creator**, use **Use in next task** on any
skill; the pinned list in the dialog (and the 📌 Pinned row above the composer) shows what
will be injected, with Remove and Clear skills actions. A skill pin is a normal
session pin (`skill:add-a-test`), so it rides every task until you remove it.

## More commands

### `chat`: interactive session

```bash
pedacito chat ~/code/anki [--apply | --review]
```

Keeps the index warm between tasks. Slash commands: `/profile NAME`,
`/model ID`, `/apply on|off`, `/steps N`, `/status` (pack, answer mode,
verifier, window, model card), `/cost` (tokens, cache hits and spend by call
site), `/memory`, `/skills`, `/consolidate` (alias `/compact`: compact the
session into a handoff; see [Session consolidation](#session-consolidation)),
`/profiles`, `/help`, `/quit`. **Ctrl-C cancels the
running task but keeps the session open.** Switching profile mid-session is the
cheapest way to compare two models on one task; a failed switch leaves the
session on the previous model.

With `--rpc` the same warm session speaks a machine protocol instead of prose:
stdin takes one JSON request per line and stdout answers with JSONL events --
see `pedacito rpc` below.

### `tui`: split-screen terminal session

```bash
pedacito tui ~/code/anki                 # apply-on by default, with undo backup
pedacito tui . --no-apply                # preview edits only
pedacito tui . -t "add retries to the sync client"
pedacito tui . --headless < commands.txt  # scriptable CI mode, no PTY
```

The TUI keeps the index warm like `chat`, but paints four zones instead of a
scrolling REPL: a header (project, profile/model, calibration badge,
Auto-Route, Scout, git branch/dirty state), a main transcript pane beside a
collapsible **Activity & Plan** sidebar, a two-row telemetry footer, and the
`pdc tui (profile) >` prompt bar. The telemetry footer repaints live: a 150 ms
watcher tails the project's event log while each task runs on a worker thread.
Text from repo files, logs and tool results is stripped of terminal escape
sequences before it is painted, so a file cannot retitle your terminal or write
to your clipboard. The sidebar appears at 100+ columns and
toggles with `/sidebar`; it shows `PLAN.md` checkboxes, live `read`/`grep`/
`mcp_call`/`task` steps, specialist `model_swap` routing, and the files this
session changed.

Interactive input is a cbreak/`msvcrt` raw reader, so navigation keys edit the
prompt instead of echoing `^[[5~`: `PgUp`/`PgDn` scroll the transcript half a
page, `Shift+Up`/`Shift+Down` scroll three lines, `Alt+PgUp`/`Alt+PgDn` scroll
the Activity/Plan sidebar, and the mouse wheel scrolls three lines. The wheel
uses xterm Alternate Scroll (`?1007h`) by default, so left-click-drag selection
and the OS copy/paste keep working; `/mouse on` (or `F2`) enables optional SGR
wheel capture and `/mouse off` restores native selection. `Up`/`Down` recall
command history, `Left`/`Right`/`Home`/`End` edit the prompt, `Tab` completes
slash commands and profile names, and `Esc`/`End` jump back to the live bottom.
A scrolled-back transcript ([ ↑ Scrolled back N lines ... ]) stays stationary
while background log lines arrive. Repaints use DEC synchronized output and
place the hardware cursor inside `pdc tui (profile) > ...`.

**Multi-line input.** `Shift+Enter`, `Alt+Enter` and `Ctrl+J` insert a newline in
the prompt; a trailing `\` followed by `Enter` does the same on terminals that
cannot tell `Shift+Enter` apart. Pasted text arrives through bracketed paste
(`?2004h`), so a multi-line paste stays in the prompt as one block and is not
run line by line. Plain `Enter` submits.

**Image attachments.** `/attach [PATH | list | clear]` (or `@image.png` in the
prompt) stages PNG/JPEG/WebP/GIF images for the next task; `list` shows what is
staged and `clear` drops it. See [Multimodal input](#multimodal-chat-input).

**Rich view (v0.3.3).** Still zero-dependency. Edits render as inline
syntax-highlighted unified diffs, and every tool call is a collapsible one-line
card: `Ctrl+O` toggles the latest card, and `/expand [N|all]` and
`/collapse [N|all]` work on any card. Type `@` in the prompt to open an
interactive six-row fuzzy picker over project files, symbols and images: Up and
Down move through it, Tab or Enter inserts the path, and Esc dismisses it. SGR
mouse zones are clickable too: `[EN|es]` switches language, the sidebar tabs
switch panels, a tool card expands or collapses, and the scrollbar jumps. Mouse
capture stays opt-in (`/mouse on`, or `F2`).

The footer updates after every model call and event: a green/amber/red
**Context Meter** (`Ctx: [████████░░░░░░░░] 6,420 / 32,768 (19.6%)`), turn and
session **Burn Rate** (token burn rate), `Speed: 44.2 tok/s (avg 41.8 tok/s)`,
KV cache hit rate, fold count, and `Active: <profile> [<role>/<specialty>]` with `$cost`
when priced. `pedacito tui` registers the live permission broker, so an untrusted
MCP tool, sensitive file read, external file write, local service command or shell
command asks in the prompt bar: `y` allows once, `s` (or `a`) allows for the session,
`w` always allows an eligible external folder, and `n` denies.

#### External host-app edits, `/undo` and local services

When an interactive task needs to update a host-app config file outside the project
(or talk to a local daemon like Lemonade or Ollama):

- **Diff-gated external writes (`CAT_EXTERNAL_WRITE`).** The GUI, TUI and RPC
  prompt shows the exact resolved target path and a scrubbed before/after unified
  diff. Choose **Allow This Edit** (`allow_once`), **Allow Folder for Session**
  (`allow_session`), **Always Allow Folder** (`allow_always` — saved per-project
  to user state, never to `.pedacito.toml`), or **Deny & Redirect**. Both
  `allowed_read_roots` and `allowed_write_roots` are **user-only**
  (`USER_ONLY_FIELDS`) and are ignored from repository `.pedacito.toml` files.
- **Host Denylist.** Sensitive credential stores (`~/.ssh`, `~/.aws`, `~/.gnupg`,
  OS keychains, `~/.config/pedacito`), shell/PowerShell startup profiles, system
  directories (`/etc/sudoers`, `/usr`, `C:/Windows`), and overly broad roots
  (`/`, `~`, drive roots) are hard-blocked from `Always Allow`, session-folder
  caching, and pre-approval.
- **External `/undo` backups.** Every approved external write records a preimage
  backup under `USER_STATE_DIR/external_backups/` first (failing closed if backup
  fails). `/undo` (CLI, TUI and GUI Restore) reverts the latest external edit
  alongside the project checkpoint.
- **Local service bridging (`CAT_LOCAL_SERVICE`).** Commands targeting local
  admin CLIs (`lemonade`, `ollama`, `docker`, etc.) or `localhost:<port>` prompt
  with the exact CLI and port(s), bridging only the approved loopback ports and
  command-referenced external-write folders inside the OS sandbox. See
  [Safety and trust](SECURITY.md).

Slash commands: `/help`, `/keys`, `/status` (`/telemetry`), `/new`, `/auto GOAL`,
`/auto! GOAL`, `/plan [GOAL]`, `/loop [MODE]` (alias `/bucle`; shows the active loop
and rationale, or pins `auto|two_phase|interleaved|direct|micro_step|deep_refactor`
for the session), `/consolidate` (`/compact`), `/profile [NAME]`,
`/profiles`, `/model ID`, `/models [ID]`, `/auto-delegate [on|off]` (alias `/auto-route`), `/think [default|off|on|low|medium|high|xhigh]`,
`/effort [default|off|minimal|low|medium|high|max]`, `/creative [on|off|auto]`, `/servers`,
`/unload [NAME]`, `/apply [on|off]`, `/verify on|off|status`, `/skills`,
`/skill NAME`, `/skill-doctor`, `/btw QUESTION` (`/btw` reopens, `/btw clear`), `/memory`, `/procs`, `/security`, `/theme` (`/theme high-contrast [on|off]`), `/pin`, `/rules`,
`/hybrid`, `/arena`, `/diff [pane|live|off]`, `/expand [N|all]`, `/collapse [N|all]`, `/git [status|stage PATH|unstage PATH|commit
[MSG]|branch NAME]`, `/checkpoints`, `/undo`, `/checkout ID`, `/run`,
`/fix`, `/image PROMPT`, `/update`, `/reset`, `/sidebar`, `/scroll up|down|top|bottom|N`,
`/mouse [on|off]`, `/a11y [on|off|status]`, `/lang CODE`, `/clear`, `/quit` (`/exit`). A plain line is a
task and runs through the normal gather/edit/verify loop. `/creative on` forces
the Builder persona for every task, `auto` (the default) detects design tasks,
`off` keeps surgical edits everywhere; `/verify` controls the post-edit
verification command (see [the three tiers](#the-three-verification-tiers-as-shipped));
`/status` shows the current state, including the semantic router (on or off,
backend, model, threshold, package status) and the last routing decision.

### SessionStore, branching and resume

Task transcripts and branches are stored in the local SQLite database
`.pedacito/sessions.db` (WAL mode); turns are redacted before they are stored.
The CLI `pdc tree [PROJECT] [--session ID] [--ascii] [--json]` and TUI `/tree` show
branches, turn ids and checkpoint links. Until the first `ask`/`chat` run creates
`.pedacito/sessions.db`, `pdc tree` lists the legacy `.pedacito/sessions/*.md`
logs (and the checkpoint count) and says when branching history starts. In the
TUI, `/fork NAME [TURN_ID]`
starts a branch at the current or named turn and switches to it. `/branch`
lists the latest session's branches (the active one is marked `*`), and
`/branch NAME` (alias `/switch NAME`) switches to an existing branch and prints
`switched to branch NAME`. `/clone [TURN_ID]` copies a
lineage into a new session, and `/rewind TURN_ID` restores the matching
checkpoint and transcript head together. Use `pdc chat PROJECT --resume [ID]`
to resume the newest or a matching chat session, or `pdc ask PROJECT -t "..."
--continue` to use the newest ask session as context. Legacy checkpoint JSON
remains a fallback when no SessionStore record is available. The GUI also
offers **Send to Task** / **Send to Auto** handoff from Ask and Scratchpad.

### Interactive Plan Mode, context and read batching

`Shift+Tab` toggles the TUI between its current code permission mode and
read-only Plan Mode. Use `/plan` to create or review a plan and `/plan execute`
to leave Plan Mode and run the approved steps. The GUI exposes the equivalent
Plan Mode control in its Plan panel. During interleaved runs, adjacent
read-only calls (`read`, `grep`, `find`, `outline`, `callers`, `context`,
`usages`, `lsp`, `api`, `diff`, and `git`) can run concurrently; a write,
shell command or other mutating call is a serialization barrier.
`max_read_batch_workers = 4` controls the bounded pool (clamped to 1..8).
The shared `ContextManager` compacts older turns at
`context_compaction_ratio = 0.78` while preserving the cacheable prompt
prefix and provider-specific cache controls.

### Continuous goal loop

`pdc goal [PROJECT] -c "CONDITION"` and TUI `/goal CONDITION` keep running
task/verify iterations until the stated condition is met or a bound is reached.
Each iteration is snapshotted and checked by deterministic gates (explicit
`--verify`, impacted tests and diagnostics); an optional scout/verifier can
confirm completion. `goal_max_iterations = 10` and `goal_max_minutes = 30.0`
are the default limits. Repeated identical failures, time, iteration or cost
limits stop the loop rather than letting it run indefinitely.

### `rpc`: drive pedacito from an editor or another agent

```bash
pedacito rpc ~/code/anki          # or: pedacito chat ~/code/anki --rpc
echo '{"id":1,"method":"status"}' | pedacito rpc ~/code/anki
```

Bidirectional JSONL-RPC over stdio, the same engine as `ask` and `chat`: each
stdin line is `{"id": ..., "method": ..., "params": {...}}`; every stdout line
is one JSON frame, so a client never parses prose. `ask` streams the task's
events tagged with its `req_id` and ends with a `result` frame (`applied`,
`changed`, `ok`, cost, and `blockers`: the gate findings the run ended on --
`applied: true` beside non-empty `blockers` means the code landed and was not
verified clean, which is the difference a calling agent needs); `steer` pushes
a note into the running task's queue; `permission_request` events arrive when
a gated tool wants to act and are answered by `permission_reply` (`allow_once`,
`allow_run`, `allow_always`, `deny`); `cancel` stops the task and keeps the
process warm; `consolidate` (alias `compact`, also accepted as `"op"`)
compacts the session into a handoff checkpoint and resets the resume buffer,
so the next `ask` starts from the handoff alone; `switch_profile` and `status`
work mid-session too. The index,
the profiles and the session ledger stay warm across requests -- that is the
whole point. Human-facing diagnostics go to stderr; stdout stays pure JSONL.
Protocol details in `pedacito/rpc.py`, rationale in
[Techniques §31](../TECHNIQUES.md#31-bidirectional-stdio-jsonl-rpc-a-warm-engine-an-editor-can-drive).

### `acp`: Agent Client Protocol bridge

```bash
pedacito acp ~/code/anki                                  # editor or agent host over stdio
pedacito acp ~/code/anki --profile fast --execution-mode interleaved
```

`pedacito acp` speaks the Agent Client Protocol (JSON-RPC 2.0) on stdin and
stdout, for editors and agent hosts such as Zed. It wraps the same warm engine
as `rpc`, so nothing about the harness is duplicated. `initialize` advertises
the capabilities, and `session/new` binds a project (a foreign working
directory is refused rather than read) with an optional profile and execution
mode. `session/prompt` accepts text, `@file` resource and image blocks; `@file`
paths go through the same containment check as every other read, so traversal
and symlink escapes are refused. Tasks stream `session/update` notifications
(`agent_message_chunk`, `agent_thought_chunk`, `tool_call`, `tool_call_update`,
`plan`), and gated tools round-trip through `session/request_permission`.
`session/cancel` maps to the rpc cancel and keeps the process alive. stdout is
pure JSON-RPC; every human line goes to stderr, and stdin EOF drains the active
task and exits 0.

### Daemon Blackboard and Permission Relay

The loopback daemon exposes scoped coordination at `/v1/blackboard/publish`,
`/v1/blackboard/messages`, and `/v1/blackboard/locks`. Every request still
requires the daemon bearer token. Background sessions can relay parked
permission prompts through `ntfy`, `pushover`, `slack`, `telegram`, or `pwa`
channels configured in `permission_relay_channels`; select them at startup
with `--channels`. A remote decision must include the one-time request id and a
valid HMAC-SHA256 signature. Relay URLs are SSRF-checked and IP-pinned,
redirects are disabled, secrets are scanned/redacted, and timeout or invalid
callbacks fail closed. See [Security](SECURITY.md#v051-automation-and-relay-boundaries).

### `plan`: check a checklist before it runs

Auto and `new --complex` validate the checklist at their execution boundary.
The same inspection is available on its own, without a model call and without
changing project source files (it may refresh the static index cache under
`.pedacito/`):

```bash
pedacito plan --init .                      # create a starter PLAN.md checklist
pedacito plan --init . --force              # overwrite an existing checklist
pedacito plan --check PLAN.md .             # validate the checklist
pedacito plan --check PLAN.md . --impact    # preview callers and tests too
pedacito plan --check PLAN.md . --json      # machine-readable report for CI
```

`--init` writes the starter only when the file is missing; an existing plan is
left untouched unless `--force` is explicit. When `--check` finds no checklist,
it names both remedies: `--plan FILE` to point at another file, and
`pedacito plan --init` to create the default one.

The check is index-backed and deliberately conservative. It contains the plan
path and every file mention with `security.resolve_safe_path`; a traversal, an
absolute path outside the project, a symlink/junction escape, a sensitive file
(`.env`, keys, credentials) or a protected path (`.pedacito/`, `.git/`, the
Pedacito config names) is a definite error. Explicit `path: symbol` references
are resolved against the static index; a missing symbol in an existing Python
file is an error unless the task marks it as a creation. Dependency
annotations such as `(depends on 1, 2)` or `depends_on: 1, 2` are checked for
cycles, missing task numbers and later-task order.

A file that does not exist yet is valid when the task deliberately marks it as
a creation ("Create `src/new.py`", "Implement `main.py`", "Add tests in
`tests/test_new.py`"): its parent must stay inside the project. On Windows a
case-only collision with an existing file is an error because the filesystem
compares names without case; on a case-sensitive filesystem the two names can
coexist and the near-collision is only a warning. Callers and tests come from
static import/call edges and file-naming links, so dynamic imports, reflection
and tests with unrelated names are reported under `unknowns` rather than
treated as failures.

Exit codes: `0` clean or warnings only, `1` definite errors, `2` an invalid
plan (unreadable, too large, without checklist tasks, or escaping its project).
Auto and Complex stop only on `1` or `2`; warnings do not block a run.

### `debug-report`: a shareable, redacted report

```bash
pedacito debug-report .                                  # local-only Markdown on stdout (0 calls)
pedacito debug-report . --local-only --out .pedacito/debug-report.md
pedacito debug-report . --run SESSION_ID --json          # packet and report as JSON
pedacito debug-report . --recheck-file edited.md --out .pedacito/report.md
pedacito debug-report . --hosted-preview --max-cost 0.50 # exact payload + one-use token (0 calls)
pedacito debug-report . --hosted-consent TOKEN --max-cost 0.50  # one consent-gated call
pdc debug-report .                                       # the same command, short name
```

`debug-report` writes one fixed Markdown report, ready to paste into an issue,
chat or email. It has five sections: **Environment & Config** (OS, Python,
toolchain, model and provider, capability flags), **Failure Timeline** (the
autopsy category, the plan counts and the redacted log tail), **Classified
Findings** (each with its citation and evidence), **Suspected Harness vs.
Environment Causes** (a suspected bucket and next actions), and **Redacted
Evidence Excerpts** (the typed autopsy evidence plus redaction counts). The
`model_status` field is `skipped` for the default local report, `ok` or
`fallback` for a consumed hosted diagnostic call, and `refused` when an
explicit model-assist request is rejected; `--no-model` remains a deprecated
alias for `--local-only`.

The default is local-only: **0 model calls and 0 network calls**. The
deterministic packet and report are built offline; no model client is created.
Hosted assistance is opt-in only: `--hosted-preview --max-cost USD` prints the
exact redacted payload and issues a one-use consent token bound to the payload
hash and finite cap (still 0 calls). `--hosted-consent TOKEN --max-cost USD`
consumes that token for one hosted diagnostic call; a missing, mismatched,
expired, reused or wrong-cap token is refused with zero calls.

Redaction runs locally before anything is written. It masks API keys and
tokens, HTTP `Authorization`, `Cookie` and `x-api-key` header values, OS
usernames (`<USER>`), home directories (`<HOME>`) and project paths
(`<PROJECT>`). Keep the report readable with `--out`: a relative path must
stay inside the project, `.md` is expected (`.json` with `--json`), and the
write passes the sensitive-file gate. After you hand-edit a report,
`--recheck-file FILE` (alias `--recheck-edited`) runs the same redaction gate
over that file before printing or saving the cleaned output, without modifying
the source file. The command exits `0` on success, `2` when `--out` is refused
or has the wrong suffix, and `1` when the write fails.

**Sharing is always manual.** The report never contacts GitHub or any other
service, and no telemetry is sent. Review the file before you share it.

In the GUI, the **Project ▾ → Debug Report…** item (also reachable from the
"Why did this fail?" dialog and the Run Report finish card) opens the same
local-first report in a modal: it builds the offline report (0 model/network
calls) with the privacy banner, rechecks the current (possibly edited) text
before every copy/save/export, and hides hosted assistance in a separate
explicit-consent section with a payload preview, max-cost cap, consent
checkbox and one-use send button. Use **Copy** to copy it, or **Save** to
download it. The modal writes the text with `textContent` only.

### `sessions`: find, pin, archive and clean up

```bash
pedacito sessions --json                                  # live daemon/background sessions (as agents list)
pedacito sessions list [--archived] [--pinned] [--limit 20]
pedacito sessions search "flaky test" [--scope repo|worktrees|all]
pedacito sessions search -q "retry budget" --branch main
pedacito sessions list --from-pr 123                      # sessions opened for one pull request
pedacito sessions rename SESSION_ID "Auth refactor"
pedacito sessions pin SESSION_ID / unpin SESSION_ID
pedacito sessions archive SESSION_ID / unarchive SESSION_ID
pedacito sessions gc [--dry-run] [--archive-days N] [--tool-days N] [--scratch-days N]
pedacito sessions prune-worktrees [--dry-run] [--force]
pedacito sessions worktree diff NAME
pedacito sessions worktree merge NAME [--target-branch BRANCH] [--delete-after]
pedacito sessions worktree cherry-pick NAME [--target-branch BRANCH] [--delete-after]
pedacito sessions worktree delete NAME [--force] [--keep-branch]
```

`pedacito sessions` searches the SessionStore (`.pedacito/sessions.db`). Its
full-text index (SQLite FTS5) covers turn content and titles. `search` and
`-q`/`--search` are the same query. Each result shows the id, title, branch,
pin and archive state, and last activity. Use `--json` for one object.

- `--scope` chooses the stores to query: `repo` (default), `worktrees`, or `all`
  (the project plus its Pedacito worktrees).
- `--branch NAME` keeps sessions recorded on one git branch. `--from-pr URL_OR_NUM`
  keeps sessions linked to one pull request.
- `--archived` includes archived sessions. `--pinned` keeps only pinned ones.
  Archived sessions are hidden by default.
- `pin` and `unpin` mark a session as kept. A pinned session is never archived or
  compacted by `gc`.
- `archive` and `unarchive` hide a session from the default list without deleting
  it. `rename` changes its title.

**Retention (`gc`).** `pedacito sessions gc` applies three retention rules from
the config keys [`session_auto_archive_days`, `session_tool_output_gc_days` and
`scratch_max_age_days`](CONFIG.md):

| Rule | Default | What it does |
|---|---|---|
| `session_auto_archive_days` | `30` | Archives unpinned sessions whose last activity is older than N days. |
| `session_tool_output_gc_days` | `14` | Replaces bulky old `tool` output with a short receipt. `summary`, `user` and `assistant` turns are never touched. |
| `scratch_max_age_days` | `7` | Removes `.pedacito/scratch/*.log` files older than N days, skipping symlinks and junctions. |

Set a rule to `0` to disable it. `--archive-days`, `--tool-days` and
`--scratch-days` override the config for one run. `--dry-run` reports what
would change and mutates nothing. Run `gc --dry-run` first.

**Worktrees.** Background and `--worktree` sessions leave a worktree under
`.pedacito/worktrees/`. The worktree commands work on it:

- `worktree diff NAME` shows what the worktree changed against the main checkout.
- `worktree merge NAME` and `worktree cherry-pick NAME` bring its commits back.
  Both refuse when the main checkout has uncommitted changes, and when the diff
  holds secrets. Pass `--allow-secrets` only after you have reviewed the diff.
  `--target-branch` names the branch to land on. A conflict is aborted, and the
  main checkout is restored. `--delete-after` removes the worktree and its
  branch after a successful merge.
- `worktree delete NAME` removes a worktree. A dirty worktree needs `--force`,
  and `--keep-branch` keeps its git branch.
- `prune-worktrees` removes orphaned worktrees whose owning session has ended and
  that have no uncommitted changes. Ownership is checked across processes, using
  the owner PID recorded in the worktree. `--dry-run` lists them without removing
  anything.

The same actions are in the TUI (`/worktree`) and the GUI (see the next section).

### Session tabs, switcher, queue and worktrees (v0.5.4)

- **GUI session tabs and sidebar.** Each GUI tab is its own session with its own
  routes, so a long run in one tab does not block another. Tabs survive a reload.
  The **Sessions** sidebar lists saved sessions with a search box. Clicking one
  opens it in a tab. **+ New Tab** opens another session on the same project, and
  tabs can be renamed and closed.
- **Attention badges.** A tab shows a badge when a background session finishes or
  needs a decision, so you can find it without switching tabs.
- **GPU lease wait banner.** When a session is queued behind another session's
  GPU model lease, its tab shows a banner with the wait. The banner clears when
  the lease is granted. This is only a status display. It does not change the
  lease.
- **Per-session model and profile override.** One click on a tab's profile button
  runs that tab on a different model or profile. Your saved config and the other
  tabs are not changed.
- **Busy-session prompt queue.** If you send a prompt while a session is busy, it
  joins the **Prompt queue** drawer and runs in order when the current job
  finishes. Edit or cancel a queued prompt there.
- **TUI `Ctrl+K` fuzzy session switcher.** `Ctrl+K` opens a fuzzy finder over the
  saved sessions. Type to filter, arrow keys to move, Enter to switch. `Ctrl+K`
  used to kill to the end of the line. It now opens the switcher. Use `Ctrl+L`
  to force a full repaint.
- **`/context import <id>`.** Brings a closed session into the current one. It
  imports a bounded, redacted summary and decision block, not its raw turns, so
  the current prompt stays small. Use `@session:<id>` to pin the same summary
  into one prompt.
- **`/queue` (TUI).** `/queue` lists the prompts waiting behind a busy session.
  `/queue add TEXT`, `/queue edit N TEXT`, `/queue cancel N` and `/queue clear`
  change them.
- **`/worktree` (TUI and GUI).** `/worktree list`, `diff NAME`, `merge NAME`,
  `cherry-pick NAME`, `delete NAME` and `prune`, with the same safety checks as
  the CLI. In the GUI, **Worktrees** lists each worktree with a dirty flag, **Diff**
  shows its changes, **Merge / Cherry-Pick** brings them back, **Delete** removes
  it, and **Prune orphaned** runs the prune.

### Session controls

In desktop or browser, expand the status above the composer for the local
job, or open **Agents → Session controls** for a daemon session. In the TUI,
`/control attach ID` selects that same daemon session for supervision;
`/control local` returns to local controls. `/control status` shows the
current boundary, pending commands, approvals, context and attempt history.
The CLI uses `pedacito agents status ID` (`--json` includes `control.version`).

Use `/control ACTION TEXT` or `pedacito agents ACTION ID --message "TEXT"`.
Omit the message for **pause**, **resume** and **cancel**.

- **steer** adds a note at the next safe step. **queue-next** waits for a
  clean finish. **pause** waits for an atomic edit to settle; **resume**
  continues the parked worker. Stop/Cancel holds queued prompts for editing
  or removal rather than starting them on a later turn.
- **revise-hunk** takes `HUNK_ID BASE_REVISION REPLACEMENT` (base `0` for
  the first revision). The next model step receives the targeted revision.
  **branch** takes `NAME CHECKPOINT`. **update-criteria** takes the new criteria.
- **retry** takes an explicit strategy and starts a new attempt on the
  selected model. **compare** takes two attempt numbers; check status for
  the differences. For scripted commands, pass `--expected-version VERSION`
  to require the observed state and `--command-id ID` for idempotency.
  On `superseded`, inspect the current status before issuing a new command.

### `autopsy` and `tools`: why a run failed, and which tools were offered

```bash
pedacito autopsy --last .                      # classify the most recent run
pedacito autopsy --run SESSION_ID . --json     # one run or session, as JSON
pedacito tools . --task "fix the failing test" # tools offered for a task
pedacito tools . --allow-tool write --json     # preview one pruned tool
```

`autopsy` reads the typed events a run already wrote under
`.pedacito/events/` and reports the most severe typed cause: `unread_edit`,
`format_error`, `truncation`, `schema_rejection`, `test_regression`, `flake`,
`api_hallucination`, `context_overflow`, `permission_denial`, `timeout`,
`budget_stop`, `partial_batch`, `edit_failed` or `cancelled`. Ties go to the
earliest event. Each cause
lists its redacted evidence (event id, sequence number, relative clock and a
few short scalar fields) and next steps. It never calls a model, never re-runs
anything and never guesses what the model intended. With no typed evidence, or
with a missing or old log, the answer is `unknown`; `incomplete` marks a run
with no closing event or with gaps in its sequence. `flake` and
`api_hallucination` have no emitter in this build, so they are unverified and
report `unknown`. The GUI Project menu item "Why did this fail?" shows the same
result through the read-only `GET /api/autopsy` route. `autopsy` exits `0` in
every case: it reports, it does not judge.

`tools` lists every action the model would be offered for a task. Each row is
`active`, or names its reason (`config_disabled`, `policy_denied`,
`missing_dependency`, `not_relevant`, `pruned`, `forced`) and the permission
it needs. The list comes from the same table as the real schema, and nothing
runs. `--allow-tool NAME` is repeatable on `ask` and `auto`, and it overrides
only dynamic pruning. A tool that config, capability, consent or policy
disables stays off. The override resets when the task ends. In the TUI,
`/tools [TASK]` shows the same view.

`pedacito tools` reads the configured tier without probing the model server,
so a tier that only the live server reveals can differ from a running task.

### `new`: start a project from scratch

```bash
pedacito new my-app -t "a CLI todo manager with a sqlite backend" --apply
pedacito new my-api --spec docs/spec.md --review
pedacito new my-app -t "..." --plan-only --apply     # skeleton only
pedacito new my-app -t "..." --apply --no-complex    # one pass, no Complex escalation
```

`--no-complex` (alias `--single`) turns off the automatic escalation to Complex
scaffolding for prompts that name several modules. `--complex` now defaults
`verify_final` on, and a scaffold whose pytest run collects no tests (exit 5)
is treated as a valid scaffold rather than a failure. The starter
`pyproject.toml` includes `[tool.pytest.ini_options] pythonpath = ["."]`, so
`pytest` finds the package from the project root.

The model plans a file tree, the skeleton is written, then each file is filled
in. Dry run by default. The target directory must be empty or new, or hold
nothing but Pedacito's own files (`.git`, `.gitignore`, `.pedacito/`,
`.pedacito.toml`, `.pedacitoignore`), unless `--force`. `--complex` hands
implementation to the `auto` loop, one task per planned file: test files are
implemented after the sources, so each is written against the real API.

Each file is written by its own call, so the finished tree is checked as a
whole before the build reports success: a browser scaffold whose scripts cannot
link, or whose `getElementById` names an id no template renders, gets repair
rounds and then prints `BUILD INCOMPLETE` and exits 1. A web project's generated
`README` also says how to actually start it -- ES modules are refused over
`file://`, so it names `python -m http.server 8000` and the URL to open instead
of a `python main.py` line for a file the project does not contain. For a
website or UI-heavy scaffold, `--creative` runs every task in creative/design
mode (see [Creative / design mode](#creative--design-mode)).

### `auto`: autonomous loop over a task list

Breaks a goal into an ordered checklist and implements each task in a fresh
context, with optional verification and repair:

```bash
pedacito auto . -t "add retry logic to the sync client"      # plan only
pedacito auto . -t "..." --apply                             # plan, then implement
pedacito auto . --apply --verify "pytest -q"                 # verify and repair each task
pedacito auto . --apply --verify "pytest -q" --verify-final  # one whole-goal check at the end
pedacito auto . --apply --diagnostics                        # lint/typecheck each task
pedacito auto . --apply --worktree refactor                  # run in an isolated git worktree
pedacito auto . --apply --plan TODO.md                       # use an existing checklist
pedacito auto . -t "restyle the buttons in index.html" --force-auto  # skip the Task-mode nudge
```

**Task-vs-Auto suitability nudge.** Before spinning up a multi-step `PLAN.md`,
`auto -t "..."` runs a fast, deterministic check (`evaluate_mode_suitability`,
zero model calls): a prompt that targets 1–2 existing files, uses localized
edit verbs (`fix`, `restyle`, `rename`, `remove`, `add a link`, …), or tweaks
content/styling in a tiny project (≤5 non-ignored source files) looks like
single-pass **Task** work. On a terminal, Pedacito prints the recommendation
and asks `Run as a single-pass Task instead? [Y/n]` — Enter or `y` runs the
whole prompt as one `ask` pass (~20s, no checklist); `n` keeps the Auto loop.
A non-TTY stdin (CI pipe) is never blocked: it logs a one-line note and
proceeds with Auto. `--force-auto` (or `-y`/`--yes`) bypasses the check, and
prompts that say "multi-step plan", "create a plan", "from scratch", or name
≥4 distinct new files/modules always keep Auto. The TUI mirrors this on
`/auto GOAL` (`/auto! GOAL` forces the loop), and the GUI shows a live
"💡 Looks like a single-pass edit" banner above the composer plus a
"Run as a single-pass Task instead?" choice on Run, with **Run as Task
(Recommended)** and **Run Auto Anyway** buttons.

The plan is a markdown checklist (`PLAN.md` by default), so a run is resumable
and editable; the file also keeps the full goal (a `Goal:` line with `> `
continuation lines), which a resumed run hands back to each task. There is
no default cap on tasks, steps, or time; add one with `--max-tasks N`,
`--max-minutes N`, or `--steps N`. `--max-minutes` bounds the loop's own clock:
planning, scaffolding and per-step gate subprocesses run outside it, so a
caller that needs a wall-clock ceiling should keep its own margin.
`--repair N` sets repair
rounds per failed verification, `--keep-going` continues past failed tasks, and
`--auto-install` installs a missing Python package instead of reporting it.
`--verify-final` runs the `--verify` command once, after the last unchecked
task, instead of after every task: a whole-goal check cannot pass mid-plan, so
the per-task runs would roll back valid partial fixes (`auto_verify_final`,
off by default). After the last task, `--apply` also exercises the project
once (`auto_smoke`, on by default): the Python entry points are exec'd and
the receipt says `verify: smoke passed` -- that proves the project BOOTS, not
that the suite is green, so a plan should end with a run-the-tests task or
you should pass `--verify "pytest -q"`. With no `--verify` and no `main.py`
to smoke-run, the receipt says `verify: not run` instead of claiming a pass. `--strict` exits 1 when a task applied edits but left a
failed edit block or impacted tests still failing after the repair rounds,
for CI and unattended pipelines (without it both are reported and the run
exits 0 -- "reported" means the red verdict is named where you read the
result: an `ask` closes with a `[verification: RED ...]` note listing the
blockers the repair did not clear, and the `auto` finish line counts the
tasks that ticked done while the last gate round was red, the way it
counts partial applications; ../TECHNIQUES.md §33).

Guards for unattended runs: a repair round that makes the check *worse* (more
test failures, more findings) is rolled back from that round's own snapshot
and the task is marked failed, instead of compounding the damage. Plan titles
are linted at startup, one title should be one change, and a title bundling
several edits gets a warning. `auto_allowlist = true` restricts each task's
writes: existing files can only be modified, moved, or deleted when the task
title names them or the lookup phase read them; creating new files is always
allowed.

Three more guards run without a model call:

- **Interface lock** (`interface_lock`, on by default). Before each task, the
  project's public signatures (`def parse_line(text, sep=',')`, class
  constructors, JS/TS functions) are injected into the prompt under a
  "do not break signatures" heading, together with a `conftest.py` fixtures
  subsection (exact fixture signatures and scopes) whenever the repository
  has fixtures or the task touches tests. After each applied task, every
  local import and call -- Python and JS/TS ES-module exports alike -- is
  checked against those signatures. A mismatch fails the task
  before any test runs, and the exact message goes into the repair prompt.
- **Static gate** (`static_gate`, on by default). Changed Python files get a
  fast check for undefined names and syntax errors (`ruff` rules F821, F822,
  F823, F402, F404, with E999 for syntax). Ruff gets a 3-second ceiling
  (`static_gate_timeout`), and a built-in checker takes over if ruff is missing or
  slow. Only errors the project did not already have count. And when a new
  undefined name provably has exactly one import -- a standard-library module,
  or a symbol only one local file exports -- Pedacito inserts that import
  itself before the model is ever asked (`auto_heal_imports`, on by default).
- **Green ratchet** (`auto_green_ratchet`, on by default). Before each step,
  Pedacito snapshots the source files into `.pedacito/checkpoints/`. A step that
  still fails after its repair rounds is rolled back to that snapshot, and the
  files it created are removed. The next step starts from the last passing state,
  and the Activity log says `ROLLED BACK`. See
  [../TECHNIQUES.md §18–§20](../TECHNIQUES.md#18-contract-first-interface-locking--cross-file-verification).

#### The three verification tiers, as shipped

Edits move through three tiers, cheapest first:

1. **Syntax and static gate (in-process, no model call).** The edited Python
   files are parsed, then checked with `ruff` rules `F821`, `F822`, `F823`,
   `F402`, `F404` and `E999`; a built-in AST resolver takes over when ruff is
   missing, fails, or exceeds its ceiling. The ceiling is
   **`static_gate_timeout = 3.0` seconds** for one ruff run. Only findings the
   edit introduced are reported: the project's pre-edit state is the baseline,
   so old breakage never vetoes a new task. `auto_heal_imports = true` inserts
   the one import that provably fixes a new undefined name before the model is
   asked.
2. **Scoped impacted tests.** When `verify_tests = true` and the test
   subprocess is allowed (`allow_shell`, or a user-granted test command such as
   `auto_verify`/`test_command`), the import graph selects the tests a change
   can break — tests named after the file, tests of its importers/callers, and
   direct importers — and runs a narrowed `pytest FILE...`, `npm test --
   FILE...` or `go test ./dir/...`. One run is bounded by **`test_timeout =
   300` seconds**. The full suite is deliberately not run here.
3. **The full suite is your verify command.** `auto_verify` (or `--verify` on
   one run) is the user-chosen command run after each Auto task; with
   `auto_verify_final = true` it runs once after the last unchecked task
   instead. A failure feeds its output into **`auto_repair_rounds = 2`** fix
   rounds. After an `auto --apply` run, **`auto_verify_rounds = 2`** bounds the
   runtime verification. The key is a command string: empty means off.

The TUI's `/verify on|off|status` and the GUI's **Post-edit verify** checkbox
(plus the Auto Options → verify command field) control tier 3. `on` leaves an
existing command alone; with an empty `auto_verify` it first asks
`testsel.detect_test_command` for the project's runner and reports what it
found. When nothing is detectable the command stays empty, while tiers 1 and 2
and the interface lock still run. The green ratchet
(`auto_green_ratchet = true`) rolls a failed Auto step back to the last
verified-green snapshot, and `interface_lock = true` checks cross-file imports
and call arity after every edit.

`--worktree NAME` runs in `.pedacito/worktrees/NAME` on a `pedacito/NAME`
branch, leaving your checkout untouched. Manage worktrees directly with
`pedacito worktree create|list|remove NAME`.

### git: commit and pull requests

`pedacito commit` is opt-in: it never stages or commits without you asking, and
it refuses when `security.scan_text_for_secrets` finds a credential in the
staged diff. Review the message, then confirm (or pass `-y`). `--all` stages
every change first; `--no-model` drafts the Conventional Commit message
deterministically, with no server call; `--allow-secrets` is the explicit
override for a confirmed false positive. The commit is local — Pedacito never
runs `git push`.

```bash
pedacito commit --all                       # draft a message from the staged diff
pedacito commit -m "feat: add login" -y     # commit; still scans first
```

`pedacito pr` uses the same secret scan on the branch diff, gathers the commit
log and recent checkpoint labels, and drafts a grounded title and body.
`--dry-run` prints them without calling `gh`; `--draft` opens a draft PR.
It requires the GitHub CLI (`gh`) and never pushes the branch itself.

```bash
pedacito pr --base main --dry-run
pedacito pr --base main --draft -y
```

The TUI exposes the local half as `/git [status|stage PATH|unstage PATH|commit
[MSG]|branch NAME]`, and the GUI's **Git** button (or **Project → Git: commit &
pull request…**) offers stage/unstage rows, a message box with **Draft message**
and **Commit**, and a secret-scan warning banner. Both call the same `gitops`
functions and refuse on findings. The GUI Git drawer and `/git` never push, and
`commit` and `pr` refuse to proceed on a secret-scan match.

### CI helpers, PR watching and the SDKs

Four commands cover the CI loop. Every one is argv-only (`gh`, `glab` and `git`
run with `shell=False`), scans and redacts CI text before it reaches a model or
disk, and **never** runs `git push` or `git push --force`. Work is staged in an
isolated git worktree for a human to review and publish.

```bash
pedacito issue 42 . --branch fix-42 --apply   # issue -> local branch + task
pedacito issue 42 . --dry-run                 # print the task, write nothing
pedacito review . --pr 17 --post              # redacted PR comment (no approve)
pedacito review . --base main --dry-run       # review the local branch offline
pedacito fix-ci . --run-id 123456 --worktree  # stage a bounded fix
pedacito pr --watch --pr 17 --once            # one poll, stage if needed
```

`pedacito pr --watch` polls `gh pr checks` and `gh pr view --json
reviews,comments`. When a check fails or a review asks for a change it cuts a
`pedacito/pr-watch-<pr>` worktree, runs one bounded task inside it, and writes
`proposal_<id>.json` plus the redacted diff under
`.pedacito/pr_watch/<pr>/`. The summary lists the exact `git` commands you can
run yourself. The watcher stops after the first healthy poll, `--once`, or the
`--max-cycles` / `--max-cost` bounds.

Machine clients can drive one warm session from Python or Node:

```python
from pedacito.sdk import PedacitoClient

with PedacitoClient(".", on_permission=lambda req: "allow_once") as client:
    result = client.ask("where is login handled?")
    print(result.reply, result.changed)
```

`pedacito.sdk` ships a synchronous `PedacitoClient` and an asyncio
`AsyncPedacitoClient` (`ask`, `ask_stream`, `explain`, `steer`,
`permission_reply`, `cancel`, `consolidate`, `switch_profile`). The external,
zero-dependency ESM client lives in `sdks/js/` and works with Node 18+; it is
never required by the Python package or its tests. The wire version is
`0.5.2` (unchanged 0.4.0 frames and methods, plus the `sdk_conformance`
capability). `tests/fixtures/rpc_conformance_v052.json` is the shared
versioned conformance fixture, run by `tests/test_sdk_conformance.py` and,
optionally, by `sdks/js/test/conformance.test.mjs`.

### Offline parsers: `parsers prefetch` and `diag`

```bash
pedacito parsers prefetch                          # the common grammar set, while online
pedacito parsers prefetch --languages python go    # just these grammars
pedacito diag .                                    # alias of `pedacito diagnose`
```

Tree-sitter grammars load on first use. `parsers prefetch` warms them ahead of
time and prints `ok` or `failed` for each language. A grammar that cannot be
fetched is retried and then falls back to the built-in parser, so an air-gapped
machine keeps working. `diag` is the short name for `diagnose`, the project's
detected linter or typechecker, and it takes the same `--file` scope.

### Windows PowerShell 5.1: capturing stderr (`2>&1`)

Pedacito writes its human text to stderr, and under `--jsonl`, `rpc` and `acp`
stdout must stay pure JSON. On Windows PowerShell 5.1, `2>&1` wraps every
stderr line as an error record, so a successful run can print red
`NativeCommandError` text and a piped JSON stream can be corrupted. For clean
machine output, discard stderr (`pedacito ask . -t "..." --json 2>$null`), or
run the command under PowerShell 7 or `cmd.exe`, which merge stderr as plain
text.

### Agents panel and notifications

With background sessions running (`--background`, or `pedacito daemon start`), the
top bar's **Agents** button opens a live list of every daemon session: status
(`running`, `waiting for permission`, `done`, `failed`, `idle`), task, progress, token
count, cost and changed files. The list refreshes every few seconds while it is open.

- **Attach** registers the GUI as a client of the session.
- **Steer** queues a note; the session reads it between its steps.
- **Cancel** stops the session's current run. Files it already wrote stay on disk.
- **Diff** opens the session's changes against `HEAD`, redacted for secrets.
  Nothing is applied from this view.

Notifications tell you when a run finishes, fails, waits for a permission decision,
or hits a budget. The GUI shows a toast by default. Desktop popups, the terminal bell
and a webhook are off until you turn them on. Settings → All settings → search
`notify_`, or see [Notifications in CONFIG](CONFIG.md#notifications-notify_desktop-notify_bell-notify_gui-notify_webhook_url-notify_webhook_events).

### `gui`: browser control panel

```bash
pedacito gui [PROJECT] [--profile NAME] [--port N] [--no-open]
```

A local page (bound to `127.0.0.1`, no CDN or extra dependencies, so it works
offline) that runs the same engine as the commands (`ask`, `explain`, `auto`,
`new`), so planning, preflight checks, escalation and post-edit tests behave
identically.

| Area | What it does |
|---|---|
| **Header** | Open a project (type a path, **Browse…** the machine's folders, or pick a recent one), choose its model profile, see the model server's status light and the session's token/cache/cost totals. |
| **Chat** (left) | Five modes next to the box: **Task/Edit** (edit code; *review* or *write directly*, planning auto/always/never, max lookups), **Ask** (read-only questions, answer streams in), **Auto** (goal → plan → implement; plan-only or implement, verify command, repair rounds, task/minute caps, worktree, keep-going, pip-install; applying Auto accepts the tool trust boundary and enables write/run tools for the run), **New** (start a project from scratch in a folder: preview, build, build-then-review, skeleton only, and *complex* for the autonomous loop), and **How ?** (the built-in CLI/GUI/setting reference with topic chips, copyable commands and *Open in Settings* links; answers stay out of the saved coding thread). **Attach** (or drag in) a text file as the task, question, or spec. **✨ Creative** above the composer forces the Builder persona for Task/Auto/New runs; with it off, design tasks are still auto-detected. While a task runs, type to **steer** the model, answer its clarifying questions inline, or **Stop** it. |
| **Changes** (middle) | The proposed edits as *Old code \| Updated code* side by side with word-level highlights. Accept or reject the whole set, untick files or single hunks to accept only some, or **Edit updated** to hand-edit a file before accepting. Files carry clause badges (`R1`, `R2`, ...) showing which part of the task they serve; a partial accept flags clauses left unaccepted. Backups are made first and a file that changed on disk since the preview is refused. |
| **Activity** and **Plan** (right, top) | Live phase and activity for the running task. The `auto`/plan checklist with progress; click **Edit** to change it, then **Run** to implement it. |
| **Files**, **Backups**, **Logs** (right, bottom tabs) | Files: a filterable tree of the indexed files, with files in the pending review highlighted. Backups: restorable snapshots. Logs: the terminal, everything pedacito prints, live, with ANSI colours. |
| **🌐 Preview** (right, bottom tab) | Appears when the project has `.html` pages: a read-only iframe of the selected page (default `index.html`), served from inside the project root. ⟳ Refresh reloads it, ↗ New tab opens it in a full browser tab, and it reloads automatically when a run finishes or changes files. See [Live Preview](#live-preview). |
| **File preview** | Clicking a file in the Files tab opens a read-only preview modal. |
| **Settings** | See below. |

Panels resize (drag the dividers), the layout and colour scheme are
remembered, and on a narrow window the panels become tabs.

**Settings** edits the user config or the open project's `.pedacito.toml`
without touching the rest of the file, comments survive, every edit is checked
with the same rules the loader uses before it is written, and the previous file
is kept as `config.toml.bak`. Tabs: **Profiles** (create, duplicate, delete,
make default; server URL, key, model with a *Test connection* that lists the
server's models, tier, VRAM, JSON mode, and the common switches; a **Dual-GPU /
Scout + Architect Pairing** form writes `default_profile` + `scout_profile` in
one comment-preserving edit and can create a starter scout profile for the
second GPU), **Model discovery**, **Auto-Tune** (hardware, model class,
codebase size, priority and a dual-GPU question; a dual-GPU answer recommends
a scout and offers *Create starter Scout & pair…*), **All settings** (every
setting, searchable, with its help text and where its value comes from,
applied globally or to one profile), **MCP Servers** (add, edit, test, enable,
trust and delete named `[mcp_servers.<name>]` servers), and **Raw file /
reset**. With no config at all, a first-run form (with *Find servers* for LM
Studio/Ollama) builds one. A project config's execution settings stay ignored
until you trust it (*Review & trust…*, the same as `pedacito trust`). The
**Semantic router (CPU, optional)** card at the top of **All settings** turns the
CPU semantic router on, picks its model and sets its threshold, and shows whether
`pedacito[router]` is installed; see [the CPU semantic router](CONFIG.md#optional-cpu-semantic-router-semantic_router_).

How it stays safe: it refuses requests with a foreign `Host`/`Origin`, accepts
only JSON `POST`s, sends a strict Content-Security-Policy, and serves a project's
files only from inside that project. API keys are never shown in the profile
forms (leave the box blank to keep one), and the **Raw file** tab masks every
stored secret as `***REDACTED***`: saving the mask unchanged restores the
stored value, while a mask for a key the file does not have is refused.
Sensitive files (`.env*`, keys, credentials) are refused in the file preview
too. Only one job runs at a time, and jobs that write directly take the
same project lock as the command line.

### Live Preview

When the open project has at least one `.html` file, the workspace panel grows
a **🌐 Preview** tab beside Files / Backups / Logs: the page itself, rendered
in a read-only iframe (`#live-preview-frame`) while you work on it.

- Pick the page in the dropdown (`index.html` is the default). Relative CSS,
  JS and image links resolve through the same read-only route, so the page
  looks the way it will when served.
- **⟳ Refresh** reloads the page; **↗ New tab** opens it in a full browser tab.
- The preview iframe is sandboxed (`allow-scripts`, no same-origin access): scripts
  run, but the page cannot read the GUI's storage or drive the agent API. Use
  **↗ New tab** when you want the page to behave as a normal same-origin document.
- The preview reloads automatically when an Ask/Auto/New/Apply run finishes —
  and while a run is writing, when the preview tab is open — so a website task
  shows its result immediately.

The route is `GET /preview/<path>` and never leaves the project root: `..`
segments and symlinks that escape are refused, sensitive files are refused the
same way as the file preview, and only the app's own origin may frame the page
(`X-Frame-Options: SAMEORIGIN` plus a `frame-ancestors 'self'` CSP). It is
read-only: nothing the page does can write back through it.

### Measurement and upkeep

```bash
pedacito calibrate [--quick] [--repeats N]   # measure the model; save a model card
pedacito calibrate --all [-y] [--recalibrate]  # every local profile, one after another
pedacito eval [--task ID] [--out report.json]   # score the harness on fixtures
pedacito map PROJ -t "fix X"       # see the map a task would get (ranked)
pedacito tests PROJ --files src/a.py   # detected test command + impacted tests
pedacito webcheck PROJ             # static contract checks for web files
pedacito domcheck PROJ             # headless DOM smoke check (needs Playwright)
pedacito memory PROJ [--add T | --forget T | --consolidate]
pedacito skills [list | show NAME | add NAME | draft "PROMPT" | rm NAME] [PROJ] [--global]
pedacito import {claude,opencode,pi,cursor,mcp} [PROJECT] [--apply] [--overwrite] [--allow-suspicious-instructions] [--json]
pedacito prune PROJ --keep-sessions 50 --keep-backups 20 [--dry-run]
pedacito reset PROJ [--dry-run] [--keep-memory] [--keep-config] [--reindex]
pedacito trust PROJ                # approve a project's .pedacito.toml
pedacito ask PROJ -t "..." --record          # save the model's responses
pedacito ask PROJ -t "..." --replay FILE     # re-run the harness, no model needed
pedacito ask PROJ -t "..." --replay FILE --strict-replay  # fail on prompt drift
pedacito ask PROJ -t "..." --continue        # seed the task from the newest ask checkpoint
pedacito eval --out new.json --baseline base.json         # CI A/B regression gate
pedacito eval --seed 1 --scorecard card-before.json       # schema-v2 scorecard (full task set, explicit seed)
pedacito bench compare card-before.json card-after.json   # scorecard gate: 0 pass, 1 regression, 2 invalid/incomparable
pedacito eval --repeats 3 --seed 1 --out new.json   # 3 seeded runs: pass counts, mean ± spread
pedacito tune . --from-traces [--optimize] [--apply] [--tier TIER]  # trajectory insights + eval-gated skill diff
pedacito bench --scorecard [--out scorecard.json] [--dry-run]       # stratified multi-language scorecard
pedacito scorecard render scorecard.json                            # Markdown summary, offline
pedacito new app -t "..." --design           # interfaces/data/tests before code
pedacito serve --root PROJ --name web -- npm run dev
pedacito procs --root PROJ [logs|stop NAME] [--all]
pedacito lsp --root PROJ --file src/a.py --line 12 --op definition
```

`pedacito import` previews project instructions, commands, skills, Cursor rules
and MCP server definitions from Claude Code, OpenCode, Pi, Cursor or `mcp` without
writing anything. Review the preview, then pass `--apply` to create the files;
existing targets are skipped unless `--overwrite` is explicit, and flagged
instruction files are refused unless `--allow-suspicious-instructions` is passed.
Claude hook settings become a commented,
untrusted `.pedacito/imported_hooks.toml.example` proposal and are never
activated or executed. `--json` prints the plan (and, with `--apply`, the result).

Optional diagnostics gate (off by default; needs `allow_lsp = true` and
`lsp_diagnostics_gate = true`, which a project file must have trusted): for a
symbol-batch edit, Pedacito asks the language server for diagnostics on the
files before and after the edit, within one 2.9 s budget, and sends only new
findings on changed lines to repair. If the server is missing, slow, silent, or
cannot prove its diagnostics match the current file, the gate reports
*unverified* and repairs nothing. It is an event (`lsp_gate`), not a pass.

`webcheck` runs static cross-file contract checks on a web project, no browser
needed: DOM ids that exist in no HTML file, ESM syntax loaded through a classic
`<script src>` (a silent SyntaxError), duplicate globals across classic
scripts, `<script src>` files that do not exist, bare imports package.json
never declared, inline handlers calling members nothing defines, a module-level
name bound twice (`Identifier 'X' has already been declared`, which kills the
whole module graph), and a call whose callee no module in the graph binds. It is
regex-level on purpose, so its findings are warnings (printed by `auto` after
tasks that touched web files, and in the `new` scaffold summary), never hard
failures. Those last two shapes are also enforced by the vetting frontend gate,
which reads the same names through the tree-sitter grammar instead of regexes.

`domcheck` is the runtime half `webcheck` cannot be: it serves the project on a
loopback HTTP server and loads the entry page in headless Chromium (Playwright),
proving the module graph actually MOUNTS. It reports uncaught page errors,
failed same-origin loads, and unbound controls (conservatively -- any delegated
or inline handler suppresses the finding), and it can diff the mounted surface
against an earlier snapshot (`--snapshot before.json`, then `--baseline
before.json`) to catch the BUG-216 shape where a replaced entry module silently
stops rendering. It also catches SILENT Web Audio failures: it instruments the
API (contexts, resume calls, the connect graph, source starts, gain envelopes,
invalid AudioParam automation), then enables a step if the grid is empty, clicks
Play, and sweeps the sliders -- flagging a graph that never reaches
`ctx.destination`, a context never resumed inside a user gesture, a Play button
that starts zero sources, gains pinned at zero, and NaN/non-positive automation.
Pages that never touch Web Audio get zero audio findings. It needs `pip install
playwright && playwright install chromium`; when that is missing it says so
instead of pretending the page is fine. Running project code is an execution
decision, so the in-run gate needs `verify_dom = true` AND `allow_shell = true`
(or `ask --verify-dom`); an explicit `pedacito domcheck` invocation is itself the
consent. See ../TECHNIQUES.md #45.

`calibrate` also measures **native tool calls** against the JSON grammar on your
model (same eight scenarios, both modes) and the card switches `tool_mode` to
`native` only when it picks the right action at least 0.1 more often with no
loss of well-formed steps. Native mode sends the step schema as one forced
function and reads the model's tool-call arguments, which suits models trained
on tool calling; a server that rejects `tools` falls back to the grammar once
and remembers. Its short probes (instruction following, long-context needle)
get a generous token budget and retry once with thinking off, so a reasoning
model that spends a tiny budget on `<think>` is not scored as failing the skill.
The thinking A/B then asks the same short edit question at the real answer
budget, once with thinking on and once off: a model that is only usable with
thinking off gets `disable_thinking = true` persisted on the card, so later
runs start in the winning mode instead of rediscovering it one empty reply
(one wasted round-trip) at a time. `calibrate` also runs expanded specialty
probes (`coding_logic`, `frontend_ui`, `3d_graphics_svg`, `general_use`, plus
math, translation, SQL, testing and planning) to assign profile specialty tags
for `✦ Auto-delegate`, and emits small-context warnings when a local model's
effective window falls in the tight-context range.

### Live telemetry

While a task runs, the GUI's **telemetry footer** shows the context window in
use — `Context: 6,420 / 32,768 (19.6%)` with a bar that is green under 70%,
amber from 70–85%, red above — plus turn and session tokens, generation speed
(`Speed: 44.2 tok/s (avg 41.8 tok/s)`), KV cache hit rate and fold count, and
the active model with its specialty (`Active: deepseek-coder (coding)`) and
the orchestrator profile. Click the footer to expand a drawer with the full
per-call numbers. While a specialist holds the card, the last-call numbers
are the specialist's; session totals stay the shared ledger's. The footer
also carries the **Consolidate Session** button: one click distils the
transcript into a handoff checkpoint and restarts the chat from it, and the
context bar drops to the handoff's size right away (see
[Session consolidation](#session-consolidation)).

The CLI prints the same picture as a one-line ribbon on stderr after each
task:

```
[telemetry | ctx: ████░░░░░░ 38% (6,210/16,384) | turn: 6,210 in / 185 out | 43.5 tok/s | cache: 82%]
```

`show_telemetry = false` hides it; `--jsonl` and rpc modes never print it, so
machine consumers see clean streams. In `chat`, `/status` and `/cost` include
the context bar and speeds, and the rpc `status` reply carries
`context_utilization_pct`, `last_tok_per_s` and `avg_tok_per_s`.

`--record` writes the ordered model responses to `.pedacito/replay/<stamp>.jsonl`
(prompts as a hash and a short redacted preview, never in full); `--replay`
feeds them back with no server, running the whole harness (gather loop, folding,
preflight, edit parsing, repair) deterministically and free. It reports which
calls were asked a *different* prompt than when recorded: that is how you test a
change to the harness rather than to the model.

`pedacito eval` runs 15 tasks over four fixture repositories, a small Python
shop, a TypeScript app, a Go CLI, and a medium multi-file Python service with
decoy modules, each with a gold file set, a substring check, a real test for
Python, and planted prompt injections, and prints locate rate, first-apply
success, repair calls, tokens, cache-hit ratio, wall time and a failure
taxonomy, for edits: wrong file, unread edit, format error, truncation,
refusal, hallucination, test regression, injection followed; for questions:
retrieval miss (never read the gold file), ungrounded citation (a file or line
the project does not have), invented behaviour (read it and still got it
wrong), over-refusal (read it and declined). The summary also reports each
kind (edit, question) separately, and the gate checks them separately. Use it to A/B any setting:
run it, change `prompt_pack` or `answer_mode`, run it again. With
`--baseline base.json`, the new report is compared with the old one and the
command exits nonzero on a quality regression, more followed injections, or
token/time growth beyond the configured tolerances, a CI gate over a replay
or a live run. Rates are compared per task over the tasks both reports ran: a
drop of up to one task-equivalent (one task, even across every repeat) is noise
and only noted, a larger drop fails, and a failure label the baseline's taxonomy could not emit is reported
as information rather than a regression. `--repeats N` runs the task set N times, repeat *i*
with `sampler.seed = S + i` (`--seed S`; default your own sampler seed, else 0),
and the report gains per-task pass counts and the mean ± standard deviation of
calls, tokens, seconds and cache-hit across repeats; the gate widens its margin
to twice the standard error when the repeats themselves are noisy. Repeats
reuse the server's warm prompt cache, so `cache_hit` reads a little higher than
for a single run. Two reports that ran with different `disable_thinking` settings
are flagged instead of compared on growth: thinking on/off moves tokens more
than any harness change, and the gate must not blame (or bless) the harness
for the config. `ask --replay FILE --strict-replay` does the same for prompt
drift: it exits 1 when the harness asks a different prompt than the recording.

### Model adaptation and the stratified scorecard

`pedacito tune` turns recorded experience into reviewed guardrails, fully
offline by default:

```bash
pedacito tune . --from-traces                    # insights + dry-run skill diff
pedacito tune . --from-traces --tier small       # tag the skill for small models
pedacito tune . --from-traces --optimize         # dev/holdout eval gate (needs the model)
pedacito tune . --from-traces --optimize --apply # write only an accepted candidate
pedacito tune . --from-traces --json             # machine-readable output
```

It reads the redacted trajectories under `.pedacito/trajectories/` (written by
`--save-trajectory` or `record_trajectories = true`), counts recurring failure
signals — edit mismatches, tool loops, import errors, syntax errors, timeouts —
and proposes a bounded unified diff for ONE Markdown/text file under
`.pedacito/skills/` or `.pedacito/prompts/`. It can never edit `.py` source or
any path outside those directories: zero runtime code mutation. The default is
a dry-run diff; `--apply` is the explicit consent to write. With `--optimize`,
the candidate must also pass a statistical gate: the dev pass rate improves by
at least `--min-delta` (default 0.05) AND the holdout pass rate does not regress
(a paired exact sign-test margin is reported when per-task results are
available). A rejected candidate exits 1 and is never written, even with
`--apply`.

Skills support optional capability-tier frontmatter:

```markdown
---
name: tier_small
description: Procedural guardrails tuned from recorded trajectories
triggers: edit, search, replace, anchor
tiers: [tiny, small]
---
```

`tiers:` accepts a bracketed list or comma-separated names (`tiny`, `small`,
`medium`, `large`, `local-moe`, `hosted`). Automatic selection (`select_skills`
and the catalog block) skips a skill whose tiers exclude the active model tier,
so 4B–9B models receive concise procedural guardrails while larger or hosted
models skip redundant scaffolding. A skill without `tiers:` applies to every
tier; an explicit `skill` load always works.

`pedacito bench --scorecard` measures the stratified multi-language scorecard:
one `scorecard.json` (schema v1) across the model classes `4b-9b`,
`24b-32b-moe` and `hosted-frontier`, and the languages `python`, `typescript`,
`rust` and `go`. The active profile's tier selects the stratum (tiny/small →
4b-9b; medium/large/local-moe → 24b-32b-moe; hosted → hosted-frontier). Each
entry aggregates pass rate, first-apply-clean rate, median tokens/seconds and
KV-cache hit percentage; entries sort canonically so regenerated cards are
diff-friendly. The rubrics are scored offline on the final disk state — no
Node.js, cargo or go toolchain is required.

```bash
pedacito bench --scorecard --dry-run --json      # the stratified plan: no model, no write
pedacito bench --scorecard --out scorecard.json  # measure the active model
pedacito bench --scorecard --tiers 4b-9b --languages python,go
pedacito scorecard render scorecard.json         # Markdown summary table, offline
```

This is a different artifact from the eval A/B scorecard (`pedacito eval
--scorecard` / `pedacito bench compare`): that one gates two runs of the same
corpus; this one stratifies results across model classes and languages.

### Open leaderboard submissions

`pedacito bench submit` packages a completed run in the small-model
leaderboard format. One entry records the model, quantization, GPU, harness and
harness version together with `pass@1`, `first_apply_clean`,
`tokens_per_solved`, `wall_clock_s`, `kv_cache_hit_pct` and `peak_vram_gb`.
The document also carries a deterministic `provenance_sha256` so the same
metrics and environment reproduce the same fingerprint.

```bash
pedacito bench submit --from-run benchmarks/run.json --out submission.json
pedacito bench submit --from-run run.json --model-id qwen2.5-coder:7b \
  --quantization q4_k_m --gpu-name "RTX 3060" --vram-gb 12
pedacito bench submit --import-harness aider .aider.results.json --out entry.json
pedacito bench submit --import-harness generic run.json --table
```

`--import-harness` accepts `aider`, `opencode`, `claude-code` or `generic`
JSON. `--table` prints a Markdown comparison table instead of writing. Every
exported field is passed through `safety.redact()` and
`security.scan_text_for_secrets()` both per field and after serialisation; if a
secret survives, the write is refused. Nothing is uploaded: the JSON bundle
stays on disk for you to share. `bench_container/` holds an optional,
reproducible Docker definition for running the same suite on a clean machine.

### GUI Run tab and Fix This Crash

The GUI's **Run** tab previews `index.html` / `public/index.html` /
`dist/index.html` in a live iframe and runs detected entrypoints (`python
main.py`, `pytest -q`, a shell launcher or a custom `run_cmd` in
`.pedacito/config.json`) without a shell. A non-zero exit or a Python traceback
shows a **Fix This Crash** button that puts the exact command, exit code and
traceback into the Task composer. In the TUI, `/run [cmd]` runs the same
targets and `/fix` sends the last failure into a repair task.

## Creative / design mode

The surgical-edit discipline — smallest possible diff, cool sampling, a tight
reply budget — is right for a bug fix and wrong for a landing page. Design
tasks therefore run in a different mode: the model answers as a **Senior
Product Engineer & Visual Designer**, with

- **warmer sampling** on local servers: the answer temperature is at least
  `0.6` (`max(temperature_answer, 0.6)`), so the model explores layouts and
  copy instead of repeating the first safe idea;
- **room to finish**: the answer budget floors at **8192 tokens** (your
  `request_max_tokens_cap` still caps it), so a whole page is not cut off
  mid-`<div>`;
- **whole-file rewrites**: a full `.html`/`.htm`/`.css`/`.md` replacement is
  allowed, and the small-window oversized-rewrite brake and the fragment veto
  stand down for creative tasks and restructure prompts (redesign, restyle,
  reorganize, ...). The wipe refusal and the JS export guard still apply — a
  rewrite may replace a page, never silently delete its substance.

**Detection is automatic.** With `creative_auto = true` (the default), a task
is creative when it targets UI files (`.html`, `.htm`, `.css`, `.svg`, `.jsx`,
`.tsx`, `.vue`, `.svelte`) or reads like design work — website, portfolio,
landing page, hero, dashboard, redesign, restyle, typography, color scheme —
or asks to build/create a web or design artifact. A plain backend task keeps
the surgical discipline even with detection on.

**Force it, or turn it off:**

| Where | Control |
|---|---|
| GUI | the **✨ Creative** button above the composer (Task/Auto/New runs); off = auto-detect |
| TUI | `/creative on` (every task), `/creative auto` (detect, the default), `/creative off` (surgical everywhere); `/status` shows the state |
| CLI | `--creative` on `ask`, `auto`, `new`, `chat`, `tui` |
| Config | `creative_mode = true` forces every task; `creative_mode = false` + `creative_auto = false` disables detection |

On a hosted API the persona and the reply budget still apply, but sampling
stays with the provider — no temperature key is sent (see
[Hosted APIs keep their own sampling](CONFIG.md#hosted-apis-keep-their-own-sampling)).
Pair the mode with the GUI's [Live Preview](#live-preview) to watch the page
change as the run writes it.

## Local image generation

With a local image server (Lemonade Server's `sd-cpp` recipe, Stable Diffusion, Flux), `pedacito models scan`
tags it `modality = "image"` and lists it as **🎨 Image**. Set `image_profile` (or leave it empty to use the
first one) and generate from wherever you work:

```bash
pedacito image "a lighthouse at dusk, watercolor" --size 1024x1024 --out assets/lighthouse.png
```

In the TUI use `/image PROMPT [--out FILE] [--size WxH] [--steps N] [--seed N] [--profile NAME]`; in the GUI,
**Project ▾ → 🎨 Generate image…**. Without `--out` the file is written to `.pedacito/images/`. To let the agent
call the `generate_image` action itself, turn on `allow_image_gen`
([details](CONFIG.md#local-image-generation-image_profile-allow_image_gen)).

## Package registries

A registry is a static `registry.json` index (`schema_version: 1`) that lists installable packages with their source and `sha256`. Point Pedacito at one with a local path, a Git repository (`git+https://...`) or an `https://` URL:

```bash
pdc pkg registry add ./registry/registry.json
pdc pkg registry add git+https://example.com/pedacito-registry.git
pdc pkg registry list
pdc pkg registry sync                  # refresh remote indexes now
pdc pkg search python --tag python
pdc pkg search --capability skills --json
pdc pkg install pedacito-python --scope project
pdc pkg install some-pack --registry https://example.com/registry.json --allow-untrusted
```

`pkg install NAME` looks in this order: bundled starter packs, then the configured registries (`package_registries` in config first, then the ones you added), then a path or Git source. A registry install stages the package, refuses it when the staged tree's SHA-256 differs from the listed `sha256`, checks the manifest's name and version, and runs the capability audit. A package with high-risk capabilities (`write_workspace`, `run_commands`, `network`, `mcp_server`, `hooks`, `codemods`) or an execution-oriented kind needs `--allow-untrusted`. Installed packages stay untrusted unless you pass `--trust` or run `pdc trust --package NAME`. Remote indexes are cached under your user state directory and refreshed only by `pdc pkg registry sync`. Credentials inside a registry URL are refused.

## Review artifacts

Review artifacts are self-contained SVG or HTML panels: a diff heatmap of added and removed lines per file and hunk, and coverage bars per module. They are built deterministically with no model call and no network, then redacted, capped at 512 KB and stored under `.pedacito/artifacts/` (the newest 30 are kept). Open the Review pane and switch from **Diff** to **Artifacts** to view them; each panel renders in a sandboxed frame. `pdc export last . --format html --include-artifacts` embeds them in an export: SVG as `data:` images, HTML as escaped source.

## Review page

`--review` (or `review = true`) opens an offline, side-by-side page: current file
left, proposed version right, changed words highlighted. To write, tick the
attestation box, click **Sign off & write**, then confirm. Enter never writes.

The page records each file's SHA-256 when built, and applying re-checks it: if
you edit a file in the meantime, the write is refused instead of overwriting
your change. The server binds to `127.0.0.1` only and rejects foreign `Host`
and `Origin` headers.

When the run tracked requirement clauses, each file carries a badge (`R1`,
`R2`, ...) naming the clauses its edits served; the badge's title is the clause
text. If you accept only some files, any clause whose files were all rejected
is flagged as unaccepted in the sign-off detail, so a partial accept cannot
silently drop half the task.

**Hunk-level sign-off.** In the GUI Changes pane, each change block in a file
is listed as **Hunk N** with an *accept this hunk only* checkbox. Accepting some
hunks writes only those; the rest of the file keeps its current text. The
SHA-256 check still covers the whole file before anything is written.

## v0.9.9 daily workflows

- **Two-intent composer:** The default composer offers **Build / Edit** (smart default that answers questions read-only and applies/verifies edits when asked) and **Plan / Ask** (strictly read-only). Specialized modes (**Batch Auto / PLAN.md**, **Creative**, **Critic Pass**, **Subagents**, **Loop Override**, **Post-edit verify**) live in the collapsible **Power Options** drawer, while every CLI flag, TUI command and shortcut remains available.
- **Zero-config first run:** On a fresh XDG, project open auto-detects the test runner, fast local checks, Git status and loopback inference servers. Installed models show **Already installed locally** with VRAM/RAM fit badges, calibration shows live progress, and safe prompted `workspace-write` defaults let a first edit, test, Diff Review and Undo complete without manual TOML editing.
- **Issue-to-PR (`pdc issue`):** `pdc issue --offline --brief FILE --patch FILE --check CMD --json` runs the local revision-bound workflow; add `--interrupt` and `--resume ID` to continue from another client. `pdc issue --classify-ci TEXT` separates queued runner capacity from a code failure. Remote push/comment mutations require explicit `--authorize` and never accept stale approvals.
- **Independent Critic:** Enable one bounded read-only review turn with `--critic` (optionally `--critic-profile NAME`) or the Power Options **Critic Pass** toggle. The critic uses fresh context, exposes zero mutating tools, and reports `critic_result` with gaps and cost/token deltas.
- **Project Inbox and supervision:** `pdc inbox list|show|locate|revise|resume` aggregates blocked work, approvals, agents, sessions, worktrees, notes, spend and results inside the workspace hierarchy with lazy detail pointers. `pdc supervision status|mode|promote|observe|log` keeps routine progress silent, defaults background/watch/scheduled triggers to **observe** with zero side effects until promoted, and exposes compact **Chain of Recall** summaries.
- **Attempt comparison:** `pdc compare preview|run|status|select|integrate` previews combined maximum spend before dispatch, runs isolated attempts with separate costs/tests/interventions, and selects or requests verified integration without overwriting user edits.
- **Recipes, sensors and imports:** `pdc recipes promote|list|show|suggest|retire|verify` stores rationale-tagged project recipes with drift detection; `pdc rules list|promote-sensor|sensors|run` promotes recurring rules into deterministic fail-closed pytest/ruff/typecheck sensors; `pdc import --dry-run|--apply|--rollback` previews `AGENTS.md`, `CLAUDE.md`, `SKILL.md`, prompts and MCP definitions while refusing credentials and execution grants.
- **External move/delete:** Structured `external_move` and `external_delete` are Python-brokered behind a blocked-by-default two-step gate (`Keep Blocked` vs. `Review External Move/Delete...`), one-shot delete approval, hard denylist with zero override, `/undo` reversal for moves and reversible deletes, and a `Permanent delete - cannot be undone with /undo` warning for large recursive deletes. Shell sandboxes remain locked.
- **Protected launch and async runner:** `env -u TMPDIR -u TEMP -u TMP pdc --protect-config gui` sets writable instance temp env and falls back to `--browser` with a diagnostic instead of crashing native QtWebEngine. Foreground shell commands auto-background after 5 seconds (`PEDACITO_AUTO_BACKGROUND_SECONDS`) with live tail and cancel/steer.

## v0.9.10 daily workflows

- **Honest onboarding fit and first-edit checks:** `pdc setup --dry-run` recommends a fitting local model first, and CLI/GUI/TUI fit labels distinguish `Fits RAM` / `Tight in RAM` from `Fits VRAM` in all 7 locales. `pdc models scan --yes` skips `too_large` models instead of calibrating or loading them. A failed 4B edit never prints `[ok] ... reconciled` or exits `0`; progress and KV-cache spill warnings give concrete remediation, and `.pedacito/` plus `.git/info/exclude` side effects are documented in onboarding.
- **Mobile companion:** start a remote workspace with `pdc serve --host ADDR --allow-remote --tls-self-signed`, then use **Tools → Pair Phone** in the GUI or `pdc remote pair [--qr-out FILE] [--name NAME]`. The QR encodes only the auto-detected LAN/Tailscale address plus a short-lived 6-digit code entered on the phone; `pdc remote devices`, `pdc remote revoke [DEVICE_ID] [--all]` and `pdc remote grant DEVICE_ID PRESET [--project PATH] [--session ID] [--ttl-seconds N] [--capability CAP]` manage devices and scoped presets (`view_only`, `pause_approve`, `followup_approve`). The mobile PWA offers focused **Inbox**, **Session** and **Review** views (one diff hunk at a time), stays strictly view-only without an explicit host grant, and rejects stale/replayed requests or revoked devices with `409`/`403`.
- **Visual debugging:** `pdc visual capture URL --selector CSS --viewport WxH --out before.png --save cap.json` (also TUI `/visual capture|replay` and GUI Command Palette / Project menu) captures one element's redacted styles, geometry, screenshot, console/network failures and reproduction steps. Hosted dispatch requires an explicit redacted preview plus one-use consent, and `pdc visual replay cap.json --out after.png` compares before/after overflow, clipping, errors and screenshots.
- **Security Mode:** `pdc security scan --local` runs unprivileged offline host checks; `pdc security scan --cidr 192.168.1.0/24 --confirm-scope [--save-baseline]` scans authorized RFC1918/Tailscale targets, with `pdc security diff`, `export` (redacted after consent) and `remediate --apply` (preview by default until explicitly confirmed). The same flows live in the GUI **Security Mode** and TUI `/security`. Automatic ingress filtering strips OTPs, password-reset links and magic-login links from tool/MCP/web/log inputs before model context.
- **Extensions, LoRA adapters and trajectories:** `pdc extensions discover|install|upgrade|enable|disable|rollback|remove|test|export` manages offline capability-contract extensions; bundled starters are `hello-command`, `word-count-tool` and `status-panel`. Manage them in Settings → Advanced → Extensions or TUI `/extensions`. Attach a local adapter with `lora_adapter = "..."`/`lora_adapter_dirs` in a profile, `pdc profile --lora-adapter NAME` / `--clear-lora-adapter`, or TUI `/profile lora_adapter ...`; export training data with `pdc trajectories export [--format jsonl] [--out FILE]`.
- **IDE and MCP parity:** `pdc ide status|list|json` reports VS Code, Zed, local MCP servers and optional Node/TypeScript runtime status (present/missing/incompatible); `pdc ide enable editor|mcp|runtime ID` opts in explicitly (`0o600`) without downloading or broadening permissions. Settings → Integrations/MCP and TUI `/integrations` mirror the same opt-in. Legacy MCP SSE transport reconnects and OAuth discovery/refresh work through `pdc mcp login|logout|restart`.
- **Enterprise transports:** native Azure OpenAI, Amazon Bedrock and Google Vertex AI are opt-in under **Advanced / Enterprise Providers** using the configuration fields in [CONFIG.md](CONFIG.md#v0910-settings-and-guardrails). Offline/mocked contracts cover streaming, cancellation, proxies, custom CAs, identity expiry and credential-store failure; live cloud routes remain unverified and deferred to 1.x.
