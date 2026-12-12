# Pedacito Automated Dogfooding Sweep (Orchestrator Instructions)

You are the **Dogfooding Coordinator**. Your job is to run Pedacito's black-box
dogfooding suite cleanly—using code for deterministic checks (`$0` spend) and
reserving LLM evaluation strictly for real live-model & UX-friction audits—and
compile confirmed findings into `DOGFOOD_REPORT.md`.

## Sweep Execution Order

1. **Pre-Sweep Cleanliness Check:**
   Run `git status --porcelain` before starting. The sweep is strictly for bug
   and UX discovery—never edit `pedacito/` or weaken assertions during a sweep.

2. **Tier A & Tier C — Deterministic Black-Box Runner (`$0` LLM spend, Mandatory):**
   Run the executable black-box smoke suite directly:
   ```bash
   python scripts/dogfood_smoke.py --all --json
   ```
   - Covers `DJ-01`–`DJ-08` (isolated subprocess CLI, headless TUI, index scope,
     `.git/info/exclude`, auto-route, broker schema gate, redteam `1.00`,
     `SessionStore`, Persona Packs, grounding gate, `pdc evolve`) and
     `DJ-09`–`DJ-10` (real loopback GUI HTTP/CSRF + headless Chromium smoke).
   - Every failure here is a high-signal `[Product Defect]`—capture exact output.

3. **Tier B — Live Local / Hosted Model UX-Friction Journeys (`DJ-11`–`DJ-15`, Optional):**
   When explicitly requested before a release tag (and a local `lemonade` /
   `llama-server` / `ollama` server or hosted API key is available), run
   `DJ-11`–`DJ-15` from `tests/dogfood/DOGFOOD_JOURNEYS.md` inside isolated
   temporary directories (`XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `APPDATA`,
   `LOCALAPPDATA` isolated; `PYTHONPATH` preserved on Windows).
   - Focus strictly on **real user friction**: silent stalls, confusing errors,
     unexpected routing, clipped/overlapping UI, slow latency, or broken
     interactive recovery.
   - Clean up all temporary `/tmp/pdc_dj_*` directories afterwards (close
     SQLite and HTTP handles first so Windows cleanup succeeds).

4. **Post-Sweep Cleanliness & Report (`DOGFOOD_REPORT.md`):**
   - Re-run `git status --porcelain` and confirm no repository files were edited.
   - Write or prepend a dated section to `DOGFOOD_REPORT.md` with:
     - Run metadata (date, version, Tier A/C JSON counts, Tier B models tested).
     - Prioritized findings (`High` -> `Medium` -> `Low`) using the **Bug Report
       Entry Template** at the bottom of `tests/dogfood/DOGFOOD_JOURNEYS.md`.
   - Print a concise summary table in chat.
