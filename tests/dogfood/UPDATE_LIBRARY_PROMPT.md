# Dogfooding Prompt Library Generator & Post-Release Updater

You are maintaining Pedacito's canonical dogfooding test suite in `tests/dogfood/PROMPT_LIBRARY.md`.
Your job is to inspect the current codebase, `docs/`, `docs/es/`, `MODEL_GUIDE.md`, and the release changelog/git diff since the last recorded `last_audited_version` header in `tests/dogfood/PROMPT_LIBRARY.md` (or from `v0.4.0` if the file does not exist yet), and **incrementally create or update** `tests/dogfood/PROMPT_LIBRARY.md`.

## Rules for Idempotent Updates
1. **Preserve Existing Scenario IDs:** Never renumber or delete valid existing scenarios (`DF-001`, `DF-002`, ...). If a release changed a flag, CLI subcommand, or expected behavior, update that scenario in place and append `[Updated in vX.Y.Z]` to its title. Mark genuinely retired features `[Deprecated in vX.Y.Z]` instead of silently dropping them.
2. **Add New Scenarios Only for Net-New Capabilities & Regression Risks:** Read `git log <last_audited_version>..HEAD --stat`, `docs/`, and `MODEL_GUIDE.md`. Add 4–8 new self-contained scenarios per minor/patch release covering:
   - Every new CLI subcommand, flag, TUI slash command, config key, or GUI drawer/modal/pop-out.
   - Cross-feature interactions with Pedacito's core moat (`edit_mode = "structured"`, `prompt_profile = "lean"`, byte-identical KV-cache prefixes, `pdc debug-report`, and zero-Node/zero-CDN offline guarantees).
   - Negative / fault-injection cases (missing runtime binaries, untrusted `.pedacito/policy.toml`, external-read boundary escapes, invalid provider endpoints) verifying clean error reporting rather than infinite repair loops.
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

Write the updated `tests/dogfood/PROMPT_LIBRARY.md` directly and output a brief changelog of added/updated `DF-XXX` IDs.