🌐 **English** | [Español](es/SKILLS_AND_TOOLS.md)

# Skills and tools

This guide covers the ways you extend what Pedacito knows and can do: the 19 bundled skills,
custom skills, named MCP servers, JSON hooks, and prompt overrides. Settings live in
[CONFIG.md](CONFIG.md); the trust model behind them is in [SECURITY.md](SECURITY.md).

## Contents

- [Bundled skills](#bundled-skills)
- [Custom skills](#custom-skills)
- [Tier and resource gating](#tier-and-resource-gating)
- [Named MCP servers](#named-mcp-servers)
- [Drop-in importers (`pdc import`)](#drop-in-importers-pdc-import)
- [Curated MCP recipes (`pdc mcp add`)](#curated-mcp-recipes-pdc-mcp-add)
- [Slash prompt templates (`.pedacito/commands/*.md`)](#slash-prompt-templates-pedacitocommandsmd)
- [Broker-backed tool exposure](#broker-backed-tool-exposure)
- [MCP Codemode (`mcp_code`)](#mcp-codemode-mcp_code)
- [Pluggable web search](#pluggable-web-search)
- [JSON hooks](#json-hooks)
- [Image generation action](#image-generation-action)
- [Gather formats and oversized observations (v0.3.3)](#gather-formats-and-oversized-observations-v033)
- [Package manifests (`pedacito-package.toml`)](#package-manifests-pedacito-packagetoml)
- [Skill doctor and package eval](#skill-doctor-and-package-eval)
- [Creator Mode and the security-audit pack](#creator-mode-and-the-security-audit-pack)
- [Prompt overrides](#prompt-overrides)

## Bundled skills

Skills are short markdown checklists. The model sees a one-line catalog and loads a body only
when it needs it; the two best trigger matches for a task are also injected up front. Skills
are prompt text: nothing in a skill is ever executed. `pedacito skills list` shows every skill
with a scope badge (bundled, user or project).

| Skill | What it is for | Example triggers |
|---|---|---|
| `add-a-test` | Add a focused test for a function that has none | test, tests, coverage, untested, pytest |
| `fix-a-failing-test` | Diagnose and fix a failing test | failing test, failed test, test failure, broken test, assertionerror |
| `refactor-safely` | Rename or restructure code without breaking callers | refactor, restructure, signature, callers, extract |
| `review-my-diff` | Review the current uncommitted changes for defects | review, diff, uncommitted, defect, audit |
| `find-dead-code` | Check whether a file or function is unused | dead code, unused, unreferenced, orphan |
| `surgical-symbol-edit` | Replace or insert functions and methods in large files using zero-anchor SYMBOL splices or LINES ranges without echoing old code. | symbol, splice, large file, outline, lines range |
| `frontend-dom-audio-debug` | Verify and fix web UIs, HTML/JS module contracts, canvas rendering, and silent Web Audio failures. | dom, getelementbyid, web audio, audiocontext, es module |
| `safe-multi-file-rename` | Rename a function, class, method, or variable across the project deterministically without manual multi-file edits. | rename, multi-file, usages, identifier |
| `fastapi-rest-endpoint` | Add or fix a FastAPI REST endpoint with Pydantic validation and tests | fastapi, pydantic, apireouter, testclient, endpoint |
| `canvas-svg-2d-3d` | Debug and build canvas/SVG/WebGL rendering and animation loops | canvas, svg, viewbox, webgl, three.js |
| `sqlite-sql-migrations` | Write safe SQLite schema migrations and correct SQL queries | sqlite, sqlite3, sql, schema, migration |
| `async-concurrency-safety` | Fix asyncio/threading races, deadlocks and subprocess handling | asyncio, async, await, threading, lock |
| `security-ssrf-xss-hardening` | Harden code against SSRF, XSS, CSRF, injection and path traversal | ssrf, xss, csrf, sanitize, path traversal |
| `i18n-localization-catalog` | Externalize UI strings and keep translation catalogs in sync | i18n, locale, translate, translation, spanish |
| `parser-lexer-state-machine` | Build lexers, parsers, ASTs and state machines that cannot loop | lexer, tokenizer, parser, ast, rpn |
| `performance-memory-profiling` | Find and fix bottlenecks, unbounded caches and memory leaks | lru, ttl, cache, evict, complexity |
| `modern-web-design-ui` | Design modern websites, landing pages and bio/portfolio pages with high-craft CSS | website, webpage, landing page, personal site, bio |
| `desktop-gui-and-games` | Build desktop GUIs and 2D games that install nothing and never hang headless tests | calculator, tkinter, pyqt, pyside, gui |
| `safe-git-commit` | Inspect changes and prepare a safe commit the user can run | commit, git, stage, push, message |

Project skills override user skills, which override the bundled library.

## Custom skills

Create one from the command line:

```bash
pedacito skills add NAME --description "..." --triggers "k1,k2" --body "1. ..."   # this project
pedacito skills add NAME --global ...                                              # your user library
pedacito skills draft "Skill idea in plain words"    # the model drafts it for you to review
pedacito skills list | show NAME | rm NAME
```

Files are saved as `.pedacito/skills/NAME.md` (project) or in the `skills/` folder next to your
config (user), with YAML frontmatter (`name`, `description`, optional `triggers`).

Optional `tiers:` frontmatter restricts a skill to certain model capability tiers
(`tiny`, `small`, `medium`, `large`, `local-moe`, `hosted`), as a bracketed list
(`tiers: [tiny, small]`) or comma-separated names. Automatic selection skips a skill
whose tiers exclude the active model tier, so 4B–9B models get concise procedural
guardrails while larger/hosted models skip redundant scaffolding; a skill without
`tiers:` applies to every tier, and an explicit `skill` load works unless the
separate tier/resource gates below mark it `gated`.
`pedacito tune --from-traces --tier TIER` generates such a tier-tagged skill from
recorded trajectories (dry-run diff by default; `--apply` writes). See
[USAGE.md](USAGE.md#model-adaptation-and-the-stratified-scorecard).

In the GUI open **Project ▾ → Skills library & creator…**, fill the form or press
**✦ Auto-Draft from Description**. To force a skill into the next task without waiting for a
trigger match, use **Use in next task** in that dialog or, in the TUI, `/skill NAME`. A pinned
skill rides every task as `skill:NAME` until you run `/pin remove skill:NAME` or `/pin clear`.
Details: [USAGE.md](USAGE.md#skills-catalog-on-demand-and-manual-injection).

## Tier and resource gating

Skills can declare deterministic tier/resource gates in frontmatter:
`min_tier` (`tier1`, `tier2`, `tier3`), `min_context_tokens`, `min_vram_gb`,
`min_tool_accuracy`, `min_edit_fidelity` and an optional `gate_reason`. The three
coarse bands are Tier 1 (4B–9B / ≤16K context, compact procedural guardrails),
Tier 2 (14B–35B / 32K–64K, multi-file/migration/review skills) and Tier 3
(large/frontier / >64K, campaign orchestration and architecture audits). A
compact variant can be supplied with `compact_body` or an in-body
`<!-- compact -->` / `<!-- /compact -->` block.

Each skill resolves to one gate state: `active` (full body), `compact` (the
compact variant on Tier 1 or when compact skills are requested, unless disabled)
or `gated` (excluded from the catalog and selection with **zero prompt tokens**;
its body is never injected and pinning/loading it is refused until overridden).
The state and its deterministic reason (for example `requires Tier 2 / >=32K
ctx`) are shown everywhere: `pedacito skills list` prints `Active`, `Compact
variant`, `Gated (reason)` or `Active (override)`; the TUI `/skills` list (alias
`/habilidades`) shows the same status plus an indented reason and override hint;
the GUI **Skills library & creator** browser shows matching badges and its filter
also matches the reason text; `--json` exposes `state`, `variant`, `reason`,
`required`, `observed` and `tokens: 0` for gated rows.

To override a gate for one profile, persist it inside `[profiles.<name>]`
without touching sibling profiles:

```bash
pedacito skills override NAME --enable [--profile NAME] [PROJECT]
pedacito skills override NAME --clear  [--profile NAME] [PROJECT]
```

`--enable` records the skill in that profile's `skill_overrides` list and
`--clear` removes it (the key is deleted when the list becomes empty); the
active profile is used when `--profile` is omitted. Exactly one of `--enable` or
`--clear` is required, and an unknown skill or profile exits `2`. In the TUI,
`/skills override NAME` (or `/skills override NAME clear`; alias `/habilidades`)
is a session-only override that never writes config; the GUI also offers
session-only and per-profile override buttons.

## Named MCP servers

Declare servers as `[mcp_servers.<name>]` tables and the model reaches them through one
`mcp_call` action:

```toml
enable_mcp = true

[mcp_servers.docs]
command = "python"
args = ["-m", "docs_server"]
trusted = false          # true: calls run without asking

[mcp_servers.jira]
url = "http://127.0.0.1:8000/mcp"
```

Tools are pruned per task (at most four matching signatures reach the prompt) and every call
is permission-gated unless the server is `trusted`. Project `.pedacito.toml` files cannot
define servers until you run `pedacito trust`. Manage them in **⚙ Settings → MCP Servers** or
check the pruned view with `pedacito mcp list`. Full reference:
[CONFIG.md](CONFIG.md#named-mcp-servers).

MCP 2.0 servers may also carry `scopes`, an `oauth` table (`client_id`,
`authorization_url`, `token_url`) for OAuth 2.1 + PKCE with keyring-stored tokens, and
`allow_sampling` / `allow_elicitation` (both off by default). Tool `annotations`
(`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) become a `risk_level`;
destructive or open-world tools always ask first. When a server exposes more than four tools,
the catalog is replaced by a single `tool_search` action that fetches the top-K matches on
demand. Manage the lifecycle with `pedacito mcp status|login|logout|restart`, and serve
Pedacito's own read-only tools (`find`, `outline`, `callers`, `context`, `read`) with
`pedacito mcp serve --root .`.

## Drop-in importers (`pdc import`)

`pedacito import` converts coding-agent conventions into inert `.pedacito/` files. It is
read-only by default and writes only with `--apply`, skips existing files unless `--overwrite`,
and never activates hooks.

```bash
pedacito import claude        # CLAUDE.md, .claude/commands, .claude/skills, settings.json hooks, MCP
pedacito import opencode      # AGENTS.md, .opencode/commands, .opencode/skills, opencode.json MCP
pedacito import mcp           # .mcp.json or claude_desktop_config.json MCP servers only
pedacito import pi            # .pi/prompts, .pi/skills, .pi/instructions.md
pedacito import cursor        # .cursor/rules/*.mdc
```

Two safety rules apply to every source. **Secret blanking:** inline MCP env values whose
name looks like a token/key/secret (or whose value already looks like a secret) are written
as an empty string with a comment telling you to set them in your environment, so an import
never copies a raw credential. **Trust:** every imported MCP server table is written with
`trusted = false`, and imported commands, skills and hooks stay inert until you review them
and (for project servers) run `pedacito trust`. Imported command files land under
`.pedacito/commands/` and imported skills under `.pedacito/skills/`. See
[USAGE.md](USAGE.md) for the full command surface.

## Curated MCP recipes (`pdc mcp add`)

`pdc mcp add <recipe>` writes a ready-to-review `[mcp_servers.<name>]` table from a curated
offline recipe — no network, no token written:

```bash
pdc mcp add filesystem    # npx @modelcontextprotocol/server-filesystem .
pdc mcp add github        # npx @modelcontextprotocol/server-github (needs GITHUB_PERSONAL_ACCESS_TOKEN)
pdc mcp add sqlite        # npx @modelcontextprotocol/server-sqlite --db-path ./data.db
pdc mcp add postgres      # npx @modelcontextprotocol/server-postgres (needs DATABASE_URL)
pdc mcp add playwright    # npx @playwright/mcp@latest
pdc mcp add fetch         # uvx mcp-server-fetch
```

`--project` writes to the project `.pedacito.toml` instead of the user config; `--force`
replaces an existing server table; `--dry-run` shows the recipe without writing; and
`--list-recipes` prints the six recipes. Every added server is `trusted = false`. The same
six recipes are offered by the **Settings → MCP Servers** recipe picker in the GUI.
Use `pdc mcp test <name>` (or `pdc mcp probe <name>`) to probe one configured server's
tools, and `pdc mcp remove <name> [--project] [--dry-run]` to delete a named server table.

## Slash prompt templates (`.pedacito/commands/*.md`)

Custom slash prompts live in `.pedacito/commands/*.md` (or in a package's `commands/`
assets). Each file's stem becomes a slash command discoverable through the `/` popup in the
TUI and the `/` template picker in the GUI composer — for example `.pedacito/commands/review.md`
surfaces as `/review`. A template is plain Markdown, injected into the prompt when you invoke
it; it is inert data, never executed. `pdc import` populates this folder from `.claude/commands`
and `.opencode/commands`, and Creator Mode (`pdc create-skill --kind command`) can author a
new one.

## Broker-backed tool exposure

In an interactive session (GUI, TUI or RPC) the live permission broker may expose tools the
config left off — `run`, `write`/`append`/`move`/`delete`, `browser` and `screenshot` — so you
can approve one ad hoc. The offers are broker-only: headless, `safe_mode` and `plan` runs
stay fail-closed, and a tool offered this way still goes through the same target check,
scrubbed diff and taint quarantine as a configured one. See
[SECURITY.md](SECURITY.md#broker-backed-capability-escalation-stays-fail-closed).

## MCP Codemode (`mcp_code`)

Codemode is an opt-in gather action (`mcp_codemode = false` by default). It lets
the model chain and filter several MCP tool calls in a single turn by sending one
short Python snippet instead of one `mcp_call` per step. Enable it only after your
named servers are working ([Named MCP servers](#named-mcp-servers)):

```toml
enable_mcp = true
mcp_codemode = true            # the gather phase now offers the mcp_code action
mcp_codemode_max_calls = 8     # tool calls one snippet may make (1..32)
mcp_codemode_timeout = 20      # seconds one snippet may run (1..60)
```

Inside a snippet, `mcp.call(server, tool, args=None)` calls a configured tool and
`mcp.search(query, limit=4)` finds matching tools. Both return plain data, so a
snippet can loop, filter and combine results:

```python
docs = mcp.search("issue tracker", 2)
issues = mcp.call("tracker", "list_open", {"label": "bug"})
result = [i["title"] for i in issues if "crash" in i["title"]]
```

The snippet is parsed with `ast` and checked against an allowlist of node types.
It is then walked by a small interpreter in `pedacito/mcp_codemode.py`, which never
calls `exec`, `eval` or `compile`. Imports, class definitions, `with`, `try`,
`async`, `yield`, lambdas, decorators, and attribute names that start with `_` are
refused. The filesystem, network and subprocess are not reachable from a snippet.
Only `mcp.search` and `mcp.call` are callable on the MCP object, and the builtin
functions and methods the snippet may use are an explicit list.

Every `mcp.call` goes through the same path as `mcp_call`: the permission broker
(an untrusted server asks first), the taint check, redaction of the result, and the
`enable_mcp` and configured-server checks. The per-snippet call cap and the
wall-clock deadline apply to each call too. A snippet that exceeds a budget is
stopped and reported. Because the feature is opt-in, a default install never loads
the module and the gather prompt is unchanged. `mcp_codemode`,
`mcp_codemode_max_calls` and `mcp_codemode_timeout` are trust-gated: a project's
own `.pedacito.toml` cannot turn them on until you run `pedacito trust`. The
security boundary is described in [SECURITY.md](SECURITY.md#mcp-codemode-ast-sandbox-boundary).

## Pluggable web search

`web_search` runs a pluggable provider stack (`searxng` by default when `searxng_url` is set,
plus `brave`, `tavily`, `exa`, `google`, `deepseek`, and a DuckDuckGo fallback). Every request
is SSRF-pinned, results are filtered by `web_search_allow_domains` / `web_search_deny_domains`
and carry numbered citations `[1]`…`[N]`. See [CONFIG.md](CONFIG.md#pluggable-web-search-web_search).

## JSON hooks

Hooks run your own argv (never a shell) at events such as `pre_task`, `post_edit`, `pre_run`
or `post_compact`. A hook gets one JSON object on stdin and may answer with
`{"decision": "allow" | "deny", "message": "...", "context": "..."}`; a `pre_*` hook can also
deny with exit status 2. Project-level hooks only run after `pedacito trust`.

```toml
hooks = { post_edit = ["ruff format {file}"], pre_edit = ["./scripts/guard.sh"] }
hook_timeout = 10
```

See [CONFIG.md](CONFIG.md#hooks) for the full event list and protocol.

## Image generation action

`generate_image` is an opt-in agent action: `prompt` (what to draw), optional `size` (such as `1024x1024`) and `file`
(a workspace-relative target; the default is `.pedacito/images/`). It appears in the model's tool list only when an
image profile is configured (`image_profile`, or an auto-detected `modality = "image"` profile) **and** either
`allow_image_gen = true` or a live permission broker (GUI/TUI) can approve each call. With no image profile the tool
schema is unchanged. The write uses the same workspace containment and atomic write as every other file write.
See [Local image generation](CONFIG.md#local-image-generation-image_profile-allow_image_gen).

## Gather formats and oversized observations (v0.3.3)

The gather loop can ask for each lookup step in one of three formats, set by
`tool_mode`:

- `grammar` (default): a JSON step, constrained by the server when `enforce_json_schema` is on.
- `native`: the model's own tool-call channel.
- `plain`: short plain words, for example `read app.py 1 40` or `grep parse_args`. It suits small
  models that stumble on JSON. `calibrate` A/B-tests it against `grammar` and keeps the format that
  scores better.

Any observation over `max_observation_tokens` from `run`, `run_test`, `grep`, `diff`, `git_diff`,
`fetch`, `web_search`, `diagnose` or `serve` is spilled to `.pedacito/scratch/<id>.log`. The model
gets the head, the tail, the line count and the file name. It can then `read` or `grep` exact lines
from that file, and only from direct `*.log` files under `.pedacito/scratch/`. The model can never
write to that directory. See [Security](SECURITY.md#git-commits-pull-requests-undo-and-scratch-files-v033).

## Package manifests (`pedacito-package.toml`)

Every distributable extension, skill, command set or model pack declares itself in a
`pedacito-package.toml` file at the package root:

```toml
schema_version = 1
name = "acme-lint"
version = "1.2.0"
kind = "extension"          # extension | skill | command | model-pack
description = "Acme lint rules for Pedacito"
capabilities = ["read_workspace", "run_commands"]
min_pedacito_version = "0.4.0"

[entry_points]
main = "acme_lint/plugin.py"
```

`schema_version` must be `1`. `name` accepts letters, digits, `.`, `_` and `-`.
`capabilities` may only use `read_workspace`, `write_workspace`, `run_commands`,
`network`, `mcp_server`, `hooks`, `prompts` and `model_profiles`. Every
`entry_points` value must be a relative path inside the package: absolute paths
and `..` traversal are rejected before anything is loaded.

The manifest is declarative; it never executes code by itself. `load_manifest`
validates it and computes the SHA-256 of the raw bytes. `trust_manifest` pins
that hash in `trusted_packages.json` under the per-user state folder, and
`is_manifest_trusted` returns `False` as soon as the file changes by even one
byte. An untrusted or malformed package is refused before any entry point could
run.

## Skill doctor and package eval

Two read-only tools show what your skills and packages cost before they slow
down a run.

**`/skill-doctor` and `pdc skills doctor`** audit the skill library. Each row shows
the skill's scope (built-in, user or project), its prompt token cost, how often it
has triggered, when it last triggered, and warnings such as `high_token_cost
(>600)`. The TUI prints the table in the transcript. The CLI prints it as text, or
as JSON with `--json`:

```bash
pedacito skills doctor --root . --json
```

Trigger counts are kept in `.pedacito/` and capped, so the stats file cannot grow
without limit.

**`pdc pkg eval` (also `pdc package eval`)** measures a package's prompt cost and
its trigger behaviour before you install or publish it. The default `--offline`
mode is a deterministic local audit that needs no model. `--live` runs the task ids
given with `--tasks` against the configured model:

```bash
pdc pkg eval ./my-package --json
pdc package eval my-package --live --tasks task-1 task-2
```

## Creator Mode and the security-audit pack

Creator Mode writes new skills, commands, hooks and codemods from a description,
with `pedacito create-skill NAME` on the command line or `/create-skill` in the TUI.
The output is a validated package. Prompt-only skills and commands are audited,
evaluated and reloaded. Hooks and codemods stay inert until you run `pedacito trust`.

```bash
pedacito create-skill api-review --prompt "Check REST handlers for missing auth"
pedacito create-skill lint-helper --kind command --prompt "Run the linter on changed files" --dry-run
```

`--scope project` (the default) writes to `.pedacito/packages/NAME`. `--scope user`
writes to the user package store. `--dry-run` validates and previews without
writing. Creator Mode never widens the workspace's permissions. See
[SECURITY.md](SECURITY.md#v080-trust-boundaries) for the boundaries.

The `pedacito-security-audit` starter pack is the review DAG that `pedacito audit`
uses. It bundles four agents and a workflow:

- `sec-recon`: read-only attack-surface and sink reconnaissance.
- `sec-sast`: read-only static analysis for injection and unsafe execution.
- `sec-secrets-deps`: read-only hardcoded-secret and dependency hygiene scan.
- `sec-remediator`: applies the fixes you select, inside an isolated worktree.

Install it with `pedacito pkg install pedacito-security-audit --scope project`, or run
`pedacito audit` (see [USAGE.md](USAGE.md#security-audit-with-pdc-audit)). The pack
is declarative and read-only until you choose a finding to fix.

## Prompt overrides

Any built-in prompt section can be replaced wholesale by a markdown file named after it:
`.pedacito/prompts/*.md` in the project, then `prompts/*.md` next to your user config
(for example `gather.md`, `edit_format.md`, `answer.md`). An override bypasses the section's
built-in guidance, so keep the format instructions the engine relies on. See
[ARCHITECTURE.md](ARCHITECTURE.md) for how the prompt is assembled.

`pedacito tune --from-traces` may also propose guardrail text files (`.md`/`.txt`)
under `.pedacito/skills/` or `.pedacito/prompts/` from recorded trajectories. It
only ever proposes prompt text — never `.py` or any runtime code — and writes
nothing without an explicit `--apply`.

## v0.9.9 project recipes, sensors and imports

- **Rationale-preserving project recipes:** `pdc recipes promote --problem ... --fix ... --verification-rationale ...` stores an inspectable, versioned recipe carrying model tier/version tags, scope, prerequisites, source revision, rollback reference and target-file hashes under `.pedacito/project-recipes/`. `select`/`suggest` surface only active recipes relevant to the task (zero tokens when gated or stale), and repo drift or model upgrades mark recipes stale until `pdc recipes verify ID` re-snapshots them. `pdc recipes retire ID --reason ...` retires contradicted guidance permanently.
- **Rule-to-sensor promotion:** `pdc rules list` reads recurring rules from `.pedacito/rules.md`, `AGENTS.md` and project memory. `pdc rules promote-sensor "RULE" --kind pytest|ruff|typecheck` writes a deterministic fail-closed sensor under `.pedacito/sensors/` (never silently rewriting `AGENTS.md`), and `pdc rules run [ID]` executes it. Missing test files, configs or tools fail closed instead of passing.
- **Dry-run imports with offline rollback:** `pdc import PATH --dry-run` previews `AGENTS.md`, `CLAUDE.md`, `SKILL.md`, custom prompts, commands and MCP definitions, showing conflicts and unsupported settings without writing. `--apply` creates an offline snapshot first; `pdc import --rollback` restores it. Embedded credentials and execution grants (`allow_shell`, `allow_write`, `auto_route_allow_hosted`) are refused or stripped and never imported silently.
- **Surrogate credential proxy for MCP/tools:** Approved hosted/tool/MCP egress receives real credentials only inside the host-side loopback proxy; sandboxed children see opaque surrogate handles instead of raw secrets, and unapproved hosts, redirects or unknown handles fail closed.

## v0.9.10 extensions, LoRA adapters and IDE/MCP parity

- **Versioned extension capability contracts:** extensions are `pedacito-package.toml` folders declaring `runtime`, `version`, `api_version`, `source`, `permissions` and `service_dependencies`; incompatible API or minimum Pedacito versions are rejected clearly. Discovery reads manifests only (inert, zero code execution). Manage the offline lifecycle with `pdc extensions list|discover|install|upgrade|enable|disable|rollback|remove|test|export`, Settings → Advanced → Extensions, or TUI `/extensions`. Installs come from a local path or bundled starter (`hello-command`, `word-count-tool`, `status-panel`); upgrades keep rollback snapshots, `extensions.lock.json` is reproducible, `pdc extensions test PATH` is the offline harness, and `export` writes sanitized workflow bundles. Extensions remain invisible on the default fresh-install coding screen until installed/enabled.
- **Deterministic effect unwind:** every managed tool, hook, listener, timer, panel and cleanup registers through an `ExtensionContext` and unwinds in reverse dependency order on unload, disable, rollback, crash or test with zero residual registrations. A crashing or malformed extension cannot block core startup or broaden permissions; the `PolicyEngine` and surrogate-credential proxy boundaries stay immutable.
- **Local LoRA "device driver" adapters:** add `lora_adapter = "..."` (and optional `lora_adapter_dirs = [...]` / `PEDACITO_LORA_ADAPTER_DIRS`) to a profile. GUI/TUI profile pickers auto-discover compatible server-advertised or local `.gguf` adapters with GET-only probes and never download anything; `pdc profile --lora-adapter NAME` / `--clear-lora-adapter` and TUI `/profile lora_adapter ...` edit the same key while raw TOML overrides stay preserved. The adapter passes through only to compatible local servers (llama.cpp/llama-server, Lemonade, vLLM), never hosted APIs or native Responses/Anthropic/Gemini transports, and is part of the model-card fingerprint so attach/swap invalidates calibration until recalibrated.
- **Sanitized trajectory export:** `pdc trajectories export [--format jsonl] [--out FILE] [--root PATH] [--json]` converts `.pedacito/trajectories/*.json` captures into deterministic, union-redacted Pedacito-format JSONL (`pedacito.trajectory/1`) ready for external or 1.x harness-adapter training. Default output is `.pedacito/trajectories_export.jsonl`, `--out -` writes stdout, malformed captures are skipped and counted, and core keeps zero training dependencies.
- **IDE and MCP parity (`W077/W078`):** `pdc ide status|list|json` auto-detects installed VS Code and Zed editors, local MCP servers and optional Node/TypeScript runtime status (present/missing/incompatible) with plain EN/ES guidance; `pdc ide enable editor|mcp|runtime ID` records explicit sticky opt-in (`0o600`) mirrored in Settings → Integrations/MCP and TUI `/integrations`. Detection never downloads, installs, starts background processes or broadens permissions, and disabling/removing everything leaves the offline Python core intact. VS Code gets streaming, tool cards, cancellation and crash recovery; Zed gets interpreter selection; legacy MCP SSE transport reconnects and OAuth discovery/refresh (`pdc mcp login|logout|restart`) keep one result per request, zero stale approvals and redacted credentials.
