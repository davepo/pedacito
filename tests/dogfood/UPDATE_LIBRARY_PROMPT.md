# Dogfooding Prompt Library Generator & Post-Release Updater

You are maintaining Pedacito's canonical dogfooding test suite in `tests/dogfood/PROMPT_LIBRARY.md`.
Your job is to inspect the current codebase, `docs/`, `docs/es/`, `MODEL_GUIDE.md`, and the release changelog/git diff since the last recorded `last_audited_version` header in `tests/dogfood/PROMPT_LIBRARY.md` (or from `v0.4.0` if the file does not exist yet), and **incrementally create or update** `tests/dogfood/PROMPT_LIBRARY.md`.

## Rules for Idempotent Updates
1. **Preserve Existing Scenario IDs:** Never renumber or delete valid existing scenarios (`DF-001`, `DF-002`, ...). If a release changed a flag, CLI subcommand, or expected behavior, update that scenario in place and append `[Updated in vX.Y.Z]` to its title. Mark genuinely retired features `[Deprecated in vX.Y.Z]` instead of silently dropping them.
2. **Audit Against the 10-Dimension Coverage Matrix (Not Just Net-New Flags):** Read `git log <last_audited_version>..HEAD --stat`, `docs/`, and `MODEL_GUIDE.md`, and audit `PROMPT_LIBRARY.md` against every row of the **10-Dimension Solo-Maintainer Coverage Matrix** below so coverage gaps are caught alongside net-new features:
   - Every new CLI subcommand, flag, TUI slash command, config key, or GUI drawer/modal/pop-out.
   - Cross-feature interactions with Pedacito's core moat (`edit_mode = "structured"`, `prompt_profile = "lean"`, byte-identical KV-cache prefixes, `pdc debug-report`, and zero-Node/zero-CDN offline guarantees).
   - Negative / fault-injection cases (missing runtime binaries, untrusted `.pedacito/policy.toml`, external-read boundary escapes, invalid provider endpoints, corrupt JSON/TOML state) verifying clean error reporting rather than infinite repair loops or raw tracebacks.
3. **Self-Contained Subagent Format:** Every scenario in `tests/dogfood/PROMPT_LIBRARY.md` must be independently executable by a fast worker model (`DeepSeek-V4.1-Flash`) in a fresh `/tmp` directory without needing external context. Each scenario block must strictly follow this schema:

```markdown
### DF-XXX: <Concise Scenario Title>
- **Category:** <Core Loop | SessionStore & Trees | Worktrees | CLI | GUI & pywebview | Multi-Repo & Agents | Security & Guardrails | Fault Injection>
- **Introduced / Updated:** vX.Y.Z
- **Sandbox Setup:** Exact shell commands to create an isolated project in `/tmp/pdc_df_XXX` (never touch the main repo).
- **Execution Steps:** Exact `pdc` CLI / TUI / headless GUI / RPC commands or inputs to run.
- **Pass Assertions:** Concrete exit codes, file state, redacted log checks, or JSON/UI invariants that must hold.
- **Cleanup:** `rm -rf /tmp/pdc_df_XXX`
```

4. **Update Header Metadata:** At the top of `tests/dogfood/PROMPT_LIBRARY.md`, update:
   - `last_audited_version: <current git tag or pyproject.toml version>`
   - `last_updated: <YYYY-MM-DD>`
   - `total_scenarios: <count>`
   - Include a copy-pasteable **Bug Report Entry Template** at the bottom of the file for runner subagents.

## 10-Dimension Solo-Maintainer Coverage Matrix
Before finalizing any library update, verify that `PROMPT_LIBRARY.md` has active, non-stale coverage across all 10 dimensions:

| # | Dimension | What Must Be Covered |
|---|---|---|
| 1 | **Onboarding/Config** | `pdc setup --dry-run`, `pdc config --init/--check`, `pdc doctor`, broken TOML & invalid enum recovery with zero tracebacks |
| 2 | **Core Edit/Auto/New** | `pdc ask` structured/lean edits, unified diff trailing-newline markers, `pdc auto` `PLAN.md` + green-ratchet rollback, `pdc new` dry-run/non-empty refusal/apply |
| 3 | **Polyglot/Frontend Gates** | `tree-sitter` chunking (Python, JS/TS, Go, Rust), `pdc webcheck`, `apicheck`, `lang_gates` diagnostic parsing |
| 4 | **Daily-Driver CLI** | `pdc index`, `map`, `files`, `rename --apply`, `undo`, `export`, `context`, `history`, `cost`, `how --offline` |
| 5 | **Headless TUI Journey** | `pdc tui --headless` full slash-command session (`/status`, `/help`, `/keys`, `/tools`, `/profiles`, `/mode`, `/effort`, `/chat-mode`, `/auto-delegate`, `/voice`, `/checkpoints`, `/security`, `/telemetry`, `/quit`), `/btw`, `/diff pane` |
| 6 | **Live GUI HTTP/JS/Browser** | Real loopback `create_server(0)`, CSP/CORS/Host/Origin/CSRF checks, `/preview/` traversal & sensitive-file refusal, `/static/*.js` & `.css` integrity, Trace Inspector, Unified Chat vs `✦ Auto-delegate`, optional Playwright error check |
| 7 | **Security/Sandbox/CSRF/Secrets** | `EXEC_FIELDS` trust gate, `--safe-mode`, `sandbox_mode` x `approval_policy`, `bwrap` sibling-`HOME` secret hiding, Landlock/Seatbelt parity, outbound secret guard (`warn`/`redact`/`allow`), `pdc debug-report` & `trace_store` redaction |
| 8 | **Sessions/Worktrees/Fault Resilience** | `SessionStore` branching & FTS5 search, worktree lifecycle, rate-limit pause/auto-resume, corrupt `micro_facts.json` / `skill_stats.json` / `themes.json` degradation, `/compact` & `/consolidate` |
| 9 | **Packages/Creator/Audit DAG/Voice/Hosted Cost** | `pdc pkg`, `pdc create-skill`, `pdc audit --offline` DAG + worktree fix, `/voice` & `whisper_cpp_bin` trust gate, `cost_router` / `max_cost` / scratch spill / EoCC bands |
| 10 | **Wheel Packaging & Windows Edge Cases** | `pip wheel` manifest (`starter_packs`, `views/trace.js`, 7 `locales/*.json`, `share/pedacito/docs/`), spaces in paths, Unicode filenames, CRLF preservation, no-trailing-newline files, 0-file repo, binary skip |

## Fixture Self-Consistency Checklist
Every new or updated scenario MUST satisfy all five rules before you finish:
1. **Sibling Fake `HOME`:** Never place fake `HOME`/`USERPROFILE` inside the project root when testing sandbox secret-hiding; always use a sibling directory such as `/tmp/pdc_df_XXX_home` and delete both directories in `Cleanup`.
2. **External Log Capture:** Always write command stdout/stderr capture files OUTSIDE the project root (e.g. `/tmp/pdc_df_XXX_logs`) whenever a scenario asserts `files_changed`.
3. **Full User-Dir Isolation:** Always isolate `APPDATA` and `LOCALAPPDATA` alongside `XDG_CONFIG_HOME` and `XDG_STATE_HOME` (while preserving `PYTHONPATH` for user-site packages on Windows).
4. **Explicit SQLite Handle Closure:** Always close `SessionStore`, `IndexStore`, and `LocalHTTPServer` handles explicitly (`try ... finally`) before `rm -rf` cleanup so Windows does not fail with file-in-use locks.
5. **Live Signature Verification:** Verify every Python import, class/function signature, CLI flag, HTTP route, and status code against the live codebase before writing or updating a scenario.

Write the updated `tests/dogfood/PROMPT_LIBRARY.md` directly and output a brief changelog of added/updated `DF-XXX` IDs.
