🌐 **English** | [Español](es/CONTRIBUTING.md)

# Contributing

Thanks for helping. Issues and pull requests are welcome; please open an issue before a large
PR. Report security problems privately, as described in
[SECURITY.md](SECURITY.md#reporting-a-vulnerability).

Starting with v0.9.3, contributions must be compatible with
[AGPL-3.0-only](../LICENSE). Preserve third-party copyright and license notices
when adding or updating bundled code.

## Development environment

```bash
git clone https://github.com/davepo/pedacito && cd pedacito
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

```bash
python -m pytest -q                       # the full suite
python -m pytest tests/test_doc_sync.py tests/test_release_hygiene.py -x -q   # docs and release guards
ruff check pedacito tests scripts  # lint
python scripts/quality_gate.py --all  # dead-code, perf budget, prompt-bloat and lazy-import gates
```

Python 3.11 or newer is required. Tests must not need a running model server.

## Continuous quality gates

[`scripts/quality_gate.py`](../scripts/quality_gate.py) enforces four automated CI baselines:

- **Dead-code reachability (`--dead-code`):** runs a stdlib `ast` module, function, and class reachability sweep over `pedacito/` (plus optional `vulture` when installed on `PATH`), consulting [`scripts/dead_code_allowlist.json`](../scripts/dead_code_allowlist.json) for known dynamic entrypoints, public APIs, platform hooks, and legacy items slated for cleanup.
- **Performance budgets (`--perf`):** measures cold import latency (`pedacito` and `pedacito.cli`), indexing a 50-file Python fixture with `index.build`, `/api/state` handler latency, a 100-turn/five-branch SessionStore query/tree workload, and four small reads through the concurrent read-only batch runner (reported beside a serial baseline), against [`perf_budget.json`](../perf_budget.json). The import ceilings are 250/300 ms, the SessionStore ceiling is 150 ms, and the read-batch ceiling is 100 ms. Pass `--multiplier FLOAT` (CI uses `--multiplier 2.0`) to scale timing ceilings on slower runners.
- **Prompt-token bloat (`--prompt-bloat`):** verifies that the `lean` two-phase, `lean` interleaved, and default `standard` gather system prompts + schemas stay within the token ceilings pinned in [`perf_budget.json`](../perf_budget.json).
- **Cold-import lazy loading (`--lazy-imports`):** verifies that optional/heavy modules (`faster_whisper`, `pedacito.voice`, `pedacito.trace_store`) are not eagerly imported when loading `pedacito` or `pedacito.cli`.

Run `python scripts/quality_gate.py --all --json` for a machine-readable report (exit `0` on pass, `1` on regression).

## Codebase map

| Path | Role |
|---|---|
| `pedacito/cli/` | Argument parser and every `pedacito` subcommand (lazy command dispatch) |
| `pedacito/config/` | The `Config` dataclass, defaults, TOML loading, presets, endpoint classification and templates |
| `pedacito/index.py`, `chunker*.py` | Project parsing into units with exact line ranges |
| `pedacito/loop/`, `agent.py`, `tools/` | Gather loop, actions, answer/repair/verify orchestration and `agent.py` compat shim |
| `pedacito/session_store.py`, `context_manager.py`, `goal_loop.py` | Durable branching sessions, unified context management and continuous goal execution |
| `pedacito/auto_classifier.py`, `blackboard.py`, `channels.py`, `lang_gates.py` | Dual-layer auto classification, daemon coordination, permission relay and non-Python gates |
| `pedacito/edits/`, `verify/` | Edit blocks, repair and verification |
| `pedacito/llm/`, `providers.py`, `servers.py` | Model clients, streaming/caching/routing, hosted provider table, server lifecycle |
| `pedacito/security.py`, `safety.py`, `sandbox.py` | Secret scanning, redaction, OS sandbox |
| `pedacito/skills.py`, `mcp.py`, `hooks.py`, `prompts.py` | Skills, MCP bridge, hooks, prompt overrides |
| `pedacito/tui/`, `pedacito/gui/` | Terminal UI package and browser control panel (native ES-module views) |
| `pedacito/i18n.py`, `pedacito/locales/` | Localization engine and catalogs |
| `pedacito/how_index.py`, `how.py` | The searchable `pedacito how` index |
| `tests/` | The test suite, including documentation drift guards |

## Documentation ownership

- `docs/` is the canonical **reference** for settings, commands and guarantees.
- The root guides ([QUICKSTART.md](../QUICKSTART.md), [MODEL_GUIDE.md](../MODEL_GUIDE.md),
  [TECHNIQUES.md](../TECHNIQUES.md)) are the canonical **walkthroughs**.
- [README.md](../README.md) is the index and [CHANGELOG.md](../CHANGELOG.md) is the history.
- Link between sets instead of copying text. The `**Docs ownership.**` paragraph in the README
  and in [ARCHITECTURE.md](ARCHITECTURE.md) must stay identical.
- A new setting goes into [CONFIG.md](CONFIG.md) with its real default, a new subcommand into
  the table in [USAGE.md](USAGE.md#the-cli-at-a-glance) and into `pedacito/how_index.py`.
  `tests/test_doc_sync.py` fails when they drift.

## Adding or maintaining a locale

1. Copy `pedacito/locales/en.json` to `pedacito/locales/<code>.json` and translate the values;
   keep every key and every `{placeholder}`.
2. Register the code in `i18n.SUPPORTED_LANGUAGES`, the `language` enum in `pedacito/config/`
   and, for a `pedacito/locales/` catalog, the language names in `lang.<code>`.
3. A community UI locale (`fr`, `de`, `pt-br`, `ja`, `zh`) stops here. Its catalog must match
   `en.json` key for key with the same `{placeholder}` names; only the languages listed in
   `i18n.DOC_LANGUAGES` (`en`, `es`) carry full Markdown documentation.
4. To add full documentation, translate the docs into `docs/<code>/` (the root guides become
   `README.<code>.md`, `QUICKSTART.<code>.md`, and so on), add the matching language-switcher bar
   to the top of each English page, add the code to `i18n.DOC_LANGUAGES`, and list the new files
   in `[tool.setuptools.data-files]` of `pyproject.toml`.
5. Run `python -m pytest -q`; the locale and documentation guards must stay green.

The Spanish catalog and docs (`pedacito/locales/es.json`, `docs/es/`) are the reference
example.

## Community locales versus full-doc mirrors

Two tuples in `pedacito/i18n.py` set the scope of each language:

- `SUPPORTED_LANGUAGES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")` lists every language with an interface catalog, `pedacito/locales/<code>.json`.
- `DOC_LANGUAGES = ("en", "es")` lists the only languages with full Markdown documentation: `docs/<code>/` and the root guides as `README.<code>.md`, `QUICKSTART.<code>.md`, `MODEL_GUIDE.<code>.md` and `TECHNIQUES.<code>.md`.

A community UI locale (`fr`, `de`, `pt-br`, `ja`, `zh`) adds its catalog and nothing else. It does not need a docs mirror, and `tests/test_i18n_and_docs_integrity.py` fails if one exists. Its catalog must:

- have exactly the English key set, with no missing and no extra keys;
- use the same `{placeholder}` names as English for each key;
- be translated rather than copied. Fewer than 10% of its values may equal the English text. Brand names, commands and bare technical tokens may stay as they are.

Only `en` and `es` carry full mirrors. Each English page has a language-switcher line near the top that links to its Spanish mirror, and the Spanish page links back. Relative links and `#anchors` must resolve in both languages. The tests check switchers, links, anchors and config-field coverage in both languages. They do not compare the wording, so update the Spanish page by hand in the same change as its English page.

These tests enforce the rules:

- `tests/test_i18n_and_docs_integrity.py`: identical key sets and placeholder names across the catalogs, no mirrors for languages outside `DOC_LANGUAGES`, symmetric EN/ES switchers, valid links and anchors, and every public config field documented in both languages.
- `tests/test_a11y_and_locales.py`: every UI locale appears in `SUPPORTED_LANGUAGES` and in the `language` enum in `pedacito/config/`, the exact key set and placeholder names per key, a `lang.<code>` name for every shipped language, and the translated-not-copied check.

Run the targeted checks with `python -m pytest`, not a bare `pytest`:

```bash
python -m pytest tests/test_i18n_and_docs_integrity.py tests/test_a11y_and_locales.py -q
```
