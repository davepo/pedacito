# Dogfooding Suite Maintainer Prompt

You are maintaining Pedacito's black-box dogfooding suite:
- `scripts/dogfood_smoke.py` (Tier A deterministic CLI/TUI/Core + Tier C live GUI/Chromium)
- `tests/dogfood/DOGFOOD_JOURNEYS.md` (canonical 15-journey catalog, including Tier B live-model UX journeys)
- `tests/dogfood/RUN_DOGFOOD_PROMPT.md` (coordinator workflow)

## Maintenance Principles
1. **No Pseudo-Pytest Bloat:** Never paste unit-test assertions, internal symbol
   names, or regex checks over source code into `DOGFOOD_JOURNEYS.md`. Those
   belong in `tests/test_*.py`. Keep `DOGFOOD_JOURNEYS.md` concise (< 450 lines).
2. **Automate Deterministic Checks in `scripts/dogfood_smoke.py`:** Any new
   release capability that can be verified deterministically without an LLM
   belongs in `scripts/dogfood_smoke.py` as a fast black-box subprocess/HTTP/Browser
   journey (with explicit `encoding="utf-8"` for Windows portability and full
   temp-dir isolation).
3. **Reserve Tier B for Real UX & Live-Model Signal:** Add or update Tier B
   journeys (`DJ-11`+) only for workflows where a live model, real terminal PTY,
   or native desktop interaction reveals friction that unit tests cannot see.
4. **Update Header Metadata & Verify:** Update `last_audited_version` and
   `last_updated` in `DOGFOOD_JOURNEYS.md`, then verify:
   - `python scripts/dogfood_smoke.py --all` exits `0`
   - `python -m ruff check scripts/dogfood_smoke.py` passes
   - `python -m pytest tests/test_windows_portability.py -q` passes
