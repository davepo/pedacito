# Pedacito Black-Box Dogfood Journeys (v0.9.0)

<!--
last_audited_version: 0.9.0
last_updated: 2026-12-10
total_journeys: 15
-->

This playbook replaces the retired 11,762-line pseudo-pytest `PROMPT_LIBRARY.md`.
Internal code contracts belong in `tests/test_*.py` (`python -m pytest`); this
file focuses strictly on **black-box user journeys** across CLI, TUI, GUI/Desktop,
and live local/hosted models.

- **Tier A (`DJ-01`–`DJ-08`)** & **Tier C (`DJ-09`–`DJ-10`)** are executed
  automatically at `$0` LLM spend by **`python scripts/dogfood_smoke.py --all`**.
- **Tier B (`DJ-11`–`DJ-15`)** are run by a human maintainer or an exploratory
  UX-audit agent against **real local (`lemonade` / `llama-server` / `ollama`)
  and hosted models** to hunt real-world UX friction, latency traps, misleading
  copy, and agent dead-ends.

---

## Tier A — Automated Deterministic Black-Box Journeys (`scripts/dogfood_smoke.py --tier a`)

| ID | Journey | What It Proves (Zero Internal Coupling) |
|---|---|---|
| **DJ-01** | Zero-Config Onboarding & Help | Grouped EN/ES `pdc --help`, `pdc init --dry-run`, `pdc setup --dry-run --non-interactive`, `pdc doctor --fix --dry-run` exit cleanly with zero tracebacks. |
| **DJ-02** | Index Scope & Git Deconfliction | `pdc index --no-summaries` leaves tracked `.gitignore` byte-identical, registers `.pedacito/` in `.git/info/exclude`, `pdc index scope list/add/remove` manages `.pedacitoignore`, and `gitops` refuses `.pedacito/` artifacts. |
| **DJ-03** | Auto-Route Honesty | Imperative coding prompts containing `"explain"` or `"never edit"` route to `task`/`auto`; read-only questions route to `ask`. |
| **DJ-04** | Broker Autonomy & Clear Plan | Live permission broker exposes `run`/`write` in `ask` mode while staying fail-closed in `plan` mode; `check_plan()` permits shell binaries; `pdc plan --clear` archives and removes `PLAN.md`. |
| **DJ-05** | Redteam & Credential Hygiene | `pdc redteam --mode deterministic` scores `1.00` (`plan` deny never downgraded by taint); `SEC-02` refuses writing credentials to project `.pedacito.toml`. |
| **DJ-06** | Unified `SessionStore` Continuity | GUI/TUI/CLI share `.pedacito/sessions.db`, secrets are scrubbed before persistence, and FTS5 search retrieves prior turns. |
| **DJ-07** | Headless TUI Daily-Driver Journey | `pdc tui --headless` executes `/help`, `/status`, `/persona`, `/ignore`, `/auth`, `/plan clear`, `/quit` with exit code `0` and zero tracebacks. |
| **DJ-08** | Personas, Grounding & `pdc evolve` | All 5 EN/ES Persona Packs load with `<40`-token nudges; `grounding_gate` blocks fabricated files and false test-pass claims; `pdc evolve run --track retrieval --dry-run` exits `0`. |

---

## Tier C — Automated Live GUI & Chromium Journeys (`scripts/dogfood_smoke.py --tier c`)

| ID | Journey | What It Proves |
|---|---|---|
| **DJ-09** | Loopback GUI HTTP & Security | Real ephemeral loopback server serves `/`, returns `/api/state` with `persona_pack`, sets `X-Frame-Options: DENY`, rejects CSRF-less POSTs with `403`, and refuses `/preview/` traversal. |
| **DJ-10** | Headless Chromium Interaction | Real Chromium boots the GUI, loads all static ES modules and stylesheets with `0` console/page errors, opens/closes Command Palette (`Ctrl+K`), and opens Settings cleanly. |

---

## Tier B — Live Local & Hosted Model UX-Friction Journeys (Human / Agent Exploratory)

Run these inside an isolated scratch copy of a real repo (never the main checkout)
with isolated `XDG_CONFIG_HOME` / `XDG_STATE_HOME` / `APPDATA` / `LOCALAPPDATA`.
Report **UX friction, misleading wording, unnecessary waits, broken layout, or
agent dead-ends** — not just crashes.

### DJ-11: Self-Hosting Multi-File Bugfix in GUI (`Auto-Route`)
- **Setup:** Open a real git repository in `pdc gui` with default `auto-route` mode and `allow_shell = false`, `allow_write = false`.
- **Steps:**
  1. Click **Build Index** (verify instant Quick Index — zero LLM calls, no chat flood).
  2. Ask a real imperative coding prompt mentioning `"never edit unrelated files and explain why after"`.
  3. Approve shell/write via the interactive **Permission Modal** (`Y` / `S` / `Esc`), inspect inline **Reasoning** + **Tool-Call** timeline cards, review diff hunks, and apply or **Request Revision** with an inline hunk comment.
  4. Ask a follow-up question referencing the prior turn (`"Why did that fail?"` if anything failed) and test **Undo**.
- **Look for:** False read-only routing, missing broker modals, `"ok"` warmup leaks, clipped diffs, or opaque `"see the Plan tab"` dead-ends.

### DJ-12: Spec-Driven `Auto` Plan Generation & Recovery
- **Setup:** Place a realistic 2-page `.md` spec in the project (or an approved external read root).
- **Steps:**
  1. Run `Auto` referencing the spec path (and a virtualenv binary path such as `/path/to/venv/bin/pytest`).
  2. Verify the planner actually reads the referenced spec before drafting `PLAN.md` and does not raise false `path_escape` on binary paths.
  3. Trigger a deliberate plan blocker (e.g. missing file path), verify exact blocker text appears in both chat and Plan tab, then click **Clear Plan** (`POST /api/plan/clear` / `pdc plan --clear` / `/plan clear`).
- **Look for:** Hallucinated plans that ignored the spec, silent `"Plan check failed (N)"` counts with hidden reasons, or `.gitignore` blamed as a changed file on failure.

### DJ-13: Local Small-Model (4B–9B) Dual-Loop Fidelity
- **Setup:** Point a local profile at `lemonade`, `llama-server`, or `ollama` running a 4B–9B model (`execution_mode = "auto"`, `auto_route_allow_hosted = false`).
- **Steps:**
  1. Verify Tier-0 micro-calibration runs once on first unseen model (~5–10s) and surfaces honest calibration status + VRAM/TTFT/prefill/decode telemetry.
  2. Confirm `execution_mode = "auto"` selects `two_phase` + compact prompt footprint and never silently escalates to any hosted profile.
  3. Inspect `pdc config --doctor` for Server-Flag Doctor hints and `pdc models recommend`.
- **Look for:** Inflated system prompts blowing 8k–16k local windows, misreported `"✓ Calibrated"` before calibration, or slow prefill stalls.

### DJ-14: Frontier Hosted Model (`interleaved`) & Multi-Key Switching
- **Setup:** Configure two named credentials for the same provider via GUI **Providers & API Keys** (or `pdc config --keys`), e.g. `deepseek:coding_plan` (`billing_mode = "coding_plan"`) and `deepseek:payg` (`billing_mode = "payg"`).
- **Steps:**
  1. Confirm hosted onboarding works without touching local VRAM settings and zero plaintext keys land in `.pedacito.toml`.
  2. Run a multi-step task in `interleaved` mode verifying live streaming tokens, reasoning blocks, and tool calls.
  3. Deliberately unset an `api_key_env` var and verify the error names the exact missing env var and `pdc config --keys`.
- **Look for:** Cross-provider key carryover, silent unauthenticated 401s, or `$0` coding-plan runs billed as PAYG.

### DJ-15: Interactive TUI & PySide6 Desktop Daily-Driver Polish
- **Setup:** Launch `pdc tui` in a real POSIX/Windows terminal (and `pdc gui --desktop` when `PySide6` is installed).
- **Steps:**
  1. In TUI: type draft text -> press `Ctrl+C` (clears draft without exiting); start a task -> scroll live, press `Ctrl+O`, resize terminal window, then press `Esc` to cancel cleanly; test `/persona`, `/resume`, `/copy`, `/` command popup, and `Ctrl+P` when idle.
  2. In PySide6 Desktop: verify zero `origin 'null'` ES-module CORS errors, zero Wayland transient-parent popup warnings on right-click context menus, and clean **Reset Project** 4-checkbox layout at narrow and wide window widths.
- **Look for:** Frozen UI during worker execution, alt-screen corruption from stray stdout/stderr, clipped permission banners on 80–100 col terminals, or untranslated ES strings when `/lang es` is active.

---

## Bug Report Entry Template (for `DOGFOOD_REPORT.md`)

```markdown
### [SEVERITY: High|Medium|Low] [TAG: Product Defect|UX / Ergonomics Warning|Live-Model Behavior] DJ-XX — <Short Title>
- **Surface:** CLI | TUI | GUI | Desktop | Core Engine
- **Model / Runtime:** <e.g. deterministic | lemonade qwen3-8b | deepseek-chat>
- **Repro Steps:** <Minimal black-box steps in isolated sandbox>
- **Expected:** <User-visible outcome>
- **Actual:** <Observed behavior, exit code, screenshot/log excerpt>
- **Diagnostic Evidence:** <Redacted `pdc debug-report` or console snippet>
- **Suspected Area:** <File path or subsystem>
```
