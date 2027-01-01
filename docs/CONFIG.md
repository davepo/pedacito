🌐 **English** | [Español](es/CONFIG.md)

# Configuration

Pedacito is configured with TOML files, a small set of project files, and environment
variables. This guide covers where each setting lives, the project rules file, the color
scheme tokens, model profiles, language selection, and the full settings reference.

## Where settings live

| Location | Scope | What it holds |
|---|---|---|
| `~/.config/pedacito/config.toml` (Linux and macOS), or `%APPDATA%\pedacito\config.toml` (Windows) | You, for every project | Servers, profiles, API keys, defaults. `XDG_CONFIG_HOME` replaces `~/.config`. |
| `<project>/.pedacito.toml` | One project | Per-project settings. Execution settings are ignored until you run `pedacito trust`. |
| `<project>/.pedacito/rules.md` | One project | Hard requirements shown in every prompt. See [Project rules](#project-rules-pedacitorulesmd). |
| `<project>/.pedacito/config.json` | One project | Optional theme pin, such as `{"theme": "nord"}`. |
| `themes.json`, beside the user config | You | Custom color schemes and the selected theme. See [Color schemes](#color-schemes). |
| `PEDACITO.md`, `AGENTS.md`, `CLAUDE.md`, `.pedacito/instructions.md` | One project | Conventions read into every prompt. See [Project instructions](#project-instructions). |

Settings resolve in layers. Each layer overrides the one before it: built-in defaults, then the
user config, then the project's `.pedacito.toml`, then `--config FILE`, then `--profile`, then
command-line flags. Environment variables `PEDACITO_<KEY>` (for example `PEDACITO_MODEL`) and
`PEDACITO_PROFILE` are also honoured. Project `.pedacito.toml` files reject all unknown keys with a
suggestion, while user `config.toml` rejects near-miss typos with a suggestion and preserves
custom/plugin keys safely without applying them to `Config`.

To see the value of every setting and where it came from, run `pedacito config`. To print the
annotated template, run `pedacito config --reference`.

## Configure

```bash
pedacito config --setup     # finds local servers, writes a profile per model
pedacito models scan        # re-run later to add models or servers
pedacito profiles           # see scores and role recommendations
pedacito config --init      # or write a commented starter file
pedacito config             # show every resolved setting and where it came from
pedacito config --reference # print the full annotated template
pedacito config --upgrade   # add newly documented options, commented out
pedacito config --upgrade --dry-run  # preview what would be added
```

`config --upgrade` appends options that a newer Pedacito documents but your
file lacks, commented out, keeping every existing setting and comment;
`--dry-run` lists them without writing.

`config --setup` (and `models scan`) finds local model servers, LM Studio,
Ollama, Lemonade, llama.cpp, **on any port**, identifies each by its replies
rather than its port (so two servers can share one machine), lists its models,
and writes one identity-only profile per model, then sets a default. Pass
`--url` to point at a server on another machine or a hosted API; `models scan
--match PATTERN --calibrate quick|full|none` re-runs it. Prefer to edit by
hand? The file is `~/.config/pedacito/config.toml` (Linux/macOS) or
`%APPDATA%\pedacito\config.toml` (Windows); a set `XDG_CONFIG_HOME` replaces
`~/.config`. The minimum:

```toml
[universal]
vram_gb = 8                             # GPU VRAM on the model server, in GB

[profiles.default]
base_url = "http://localhost:1234/v1"
model    = "your-model-id"              # exact id/name the server reports
```

`vram_gb` is required for local servers (with the model's file size it sizes
the context window) and not needed for hosted APIs.

Settings resolve in layers, each overriding the previous: built-in defaults →
user config → the project's `.pedacito.toml` → `--config FILE` → `--profile` →
command-line flags. Environment variables `PEDACITO_<KEY>` (for example
`PEDACITO_MODEL`) and `PEDACITO_PROFILE` are also honored. Project `.pedacito.toml`
files reject all unknown keys with a suggestion; user `config.toml` rejects near-miss
typos with a suggestion and preserves custom/plugin keys safely without applying them
to `Config`. The legacy `[lmstudio]` section is still accepted as
an alias for `[server]`.

## Project rules: `.pedacito/rules.md`

`.pedacito/rules.md` is a short, persistent list of requirements for one project. Pedacito
inserts it into every task as **hard requirements**, so the model sees them whether or not it
reads the affected files. Use it for things that must always hold, such as "all HTTP calls go
through `client.py`" or "never add a dependency without asking".

```markdown
- Use `pytest -q` for tests. Do not change `tests/conftest.py` fixtures.
- Public functions in `src/api/` keep their signatures.
- Do not write to `legacy/`.
```

### How it is used

- The text is added to the prompt as `PROJECT RULES (from .pedacito/rules.md; these are hard
  requirements for every task)`.
- The text is capped at **6,000 characters**. A longer file is cut with a note that points to
  the file.
- It is cached by file modification time, so editing it takes effect on the next task.

### Edit it

- **GUI:** open the project rules editor, which saves the file.
- **TUI:** `/rules` shows the current rules. `/rules set TEXT` replaces them, and `/rules clear`
  empties the file.
- **Any editor:** the file is plain Markdown.

### Share it with your team

Pedacito adds `.pedacito/` to the project's `.gitignore` on first run, so `rules.md` is ignored
by default. To commit it, replace the `.pedacito/` line with these two lines:

```gitignore
.pedacito/*
!.pedacito/rules.md
```

### Rules compared with other instruction files

| File | Shown when | Use it for |
|---|---|---|
| `.pedacito/rules.md` | Every task, as hard requirements | Invariants that must always hold |
| `PEDACITO.md`, `AGENTS.md`, `CLAUDE.md` | Every task, capped at 2,000 characters | Build and test commands, style, directories to avoid |
| `.pedacito/rules/*.md` | Only when the model reads a matching file | Rules for one area, with `paths:` frontmatter |
| `.pedacito/memory.md` | Every task, as hints rather than truth | Facts learned from earlier runs |

## Color schemes

The GUI and the TUI share one theme engine (`pedacito/themes.py`). A theme is exactly **ten
hex color tokens**. Each token is `#rgb` or `#rrggbb`. Every token is required, and an unknown
token is rejected, so a typo cannot silently drop a colour.

| Token | Paints |
|---|---|
| `bg` | The primary background |
| `surface` | Panels and cards |
| `surface_alt` | Inputs, hover states and elevated surfaces |
| `text` | Primary text |
| `muted` | Secondary text |
| `accent` | Brand and primary action colour |
| `border` | Dividers and borders |
| `success` | Passing status |
| `warning` | Caution status |
| `danger` | Errors and failures |

The engine ships nine built-in schemes — the same set the GUI offers: `slate` (the default,
GitHub Dark), `light` (GitHub Light), `daylight` (warm paper), `nord` (modern dark), `midnight`
(high contrast), and four 1990s palettes: `jazz_solo`, `trapper_keeper`, `memphis_arcade` and
`windbreaker`. In the TUI, `/theme` lists them and `/theme NAME` switches and saves the choice.
In the GUI, the palette button in the top bar opens the Theme Manager, which lists the same
schemes and your custom themes.

The `gui_theme` key in `config.toml` holds one of the same eleven names (the nine above plus the WCAG AAA pair `high_contrast_dark` and `high_contrast_light`, at 7:1 or more for all text); the GUI's Settings picker
and the Theme Manager's scheme pills both write it. A browser with no `gui_theme` preference
follows the theme selected in the Theme Manager or the TUI (`themes.json`); custom palettes are
stored there too. A saved preference naming a removed legacy preset falls back to `slate`.

The Active label in the Theme Manager follows `gui_theme` whenever a CSS-native scheme is painted; a `/theme` pick in the TUI cannot relabel it.

**High contrast (any theme).** `gui_high_contrast = true` (or the High Contrast toggle in Settings or the Theme Manager, or `/theme high-contrast on` in the TUI) applies a WCAG AAA transform to the active palette: the surfaces move toward black or white, every text color (`text`, `muted`, `accent`, `success`, `warning`, `danger`) reaches 7:1 against all three surfaces, the border reaches 3:1, and focus rings become a crisp 2px outline. The TUI reads the same toggle from `themes.json`, so both interfaces agree.

### Create a custom scheme

Custom schemes live in `themes.json`, beside your user config. You can create one from the GUI's
Theme Manager, or write the file by hand:

```json
{
  "active_theme": "midnight-ink",
  "custom_themes": {
    "midnight-ink": {
      "bg": "#0f1020",
      "surface": "#171a2e",
      "surface_alt": "#22263f",
      "text": "#e6e8f5",
      "muted": "#9aa0c3",
      "accent": "#8ab4ff",
      "border": "#2c3152",
      "success": "#8fd3a0",
      "warning": "#f0c674",
      "danger": "#ff7b8a"
    }
  }
}
```

A custom theme cannot reuse a built-in name. A hand-edited entry that fails validation is skipped,
so one bad entry does not stop the app from starting.

### Pin a theme to one project

To use a different scheme for one repository, create `<project>/.pedacito/config.json`:

```json
{"theme": "nord"}
```

A valid project pin overrides the globally selected theme in that project only. The global
selection is unchanged for every other project.

## Hosted prompt caching

Pedacito keeps the prompt prefix stable (the system prompt and first user turn
are byte-identical within a gather), so a hosted provider that caches on its own
reuses it across steps automatically. A provider table matches on the host of
`base_url` and decides the cache mode, plus a few compatibility quirks:

| Host | Caching | What Pedacito sets |
|---|---|---|
| `api.deepseek.com` | Automatic (implicit) | nothing extra; reads hit/miss tokens |
| `api.openai.com` | Automatic for prompts ≥ 1024 tokens | `prompt_cache_key` routes to a warm cache |
| Qwen / DashScope | Implicit automatic; explicit opt-in | `cache_control` markers in `explicit` mode |
| `api.anthropic.com` | Explicit opt-in (native) | native `/v1/messages` with `cache_control` markers (up to 4 breakpoints, `5m`/`1h` TTLs), `json_mode = "schema"`; temperature below 1 is omitted (Claude 4.7+). See `anthropic_native` to fall back to the OpenAI-compatible shim |
| Moonshot, Gemini, xAI, Groq | Automatic / implicit | nothing extra; hits are counted when returned |

With `anthropic_native = true` (the default) Anthropic's own API uses the native
`/v1/messages` transport instead of the OpenAI-compatible shim. Pedacito places
explicit `cache_control` breakpoints on the stable prefix (up to 4), honours the
`5m` / `1h` `prompt_cache_ttl`, and reports `cache_read_input_tokens` and
`cache_creation_input_tokens` from the response as cache hits and writes.
Extended thinking, tool calls and image inputs also use the native wire format.
Set `anthropic_native = false` to fall back to the OpenAI-compatible layer.

Set `prompt_cache` to override the table per profile:

```toml
[profiles.qwen]
prompt_cache = "explicit"   # auto (the table decides) | implicit | explicit | off
prompt_cache_ttl = "5m"     # explicit-mode breakpoint TTL: "5m" or "1h"
prompt_cache_key = "auto"   # a stable hash of project + profile + model, sent
                            # only where the provider accepts it; "" = nothing
```

Cache writes are billed separately from reads: set
`price_cache_write_per_mtok` to count them in cost. `pedacito config --doctor`
probes the active provider and reports the cache as *observed*, *not observed*,
or *explicit-only* (DeepSeek-style caches persist asynchronously, so "not
observed" is not "unsupported").

## Provider registry and capability evidence

One registry in `pedacito/providers.py` backs hosted profiles, local runtimes
and the GUI quick-add catalog. The hosted side covers OpenAI, Anthropic, Google
Gemini, DeepSeek, Qwen/DashScope, OpenRouter, Groq, Mistral, Moonshot/Kimi, xAI,
Together, Cerebras, Fireworks, MiniMax, Z.ai/GLM, NVIDIA NIM, Hugging Face,
DeepInfra, Nebius, SambaNova, Hyperbolic, Lambda, Perplexity and LiteLLM. Local
runtimes include LM Studio, Ollama, llama.cpp, vLLM, Lemonade/lemond,
Strata/Avalon, MLX-LM, SGLang, TabbyAPI, KoboldCpp and LocalAI. The GUI's Add
Hosted Provider dialog keeps its stable seven-entry quick-add subset (OpenAI,
DeepSeek, Qwen/DashScope, Google Gemini, Mistral, OpenRouter and Strata).

Host matching is exact: an entry matches its hostname or a dot-boundary suffix
(`.example.com`, `*.example.com`), never a substring. `notapi.openai.com`,
`api.openai.com.attacker.test` and `api.openai.com@evil.test` stay custom
endpoints.

Capabilities are tri-state: `None` means unknown, never supported.
`providers.get_capabilities(base_url, model)` blends built-in catalog evidence,
cached models.dev context/output metadata and refusals observed live by the
JSON-schema and acceleration ladders. It performs no network I/O. A probe runs
only with explicit consent (`allow_probe=True`), sends one minimal bounded
request, follows no redirects (credentials never cross a redirect boundary),
and caches the result for 24 hours in `provider_capabilities.json` beside
`config.toml`. The cache key is the normalized URL plus the exact model plus an
auth-identity hash; it contains no API key, prompt, tool output or credential.
Offline use never probes automatically.

Azure OpenAI, AWS Bedrock and Google Vertex are catalog entries marked
**gateway-only**: their native authentication and endpoint protocols are not
implemented here, so they work only behind a configured OpenAI-compatible
gateway and report `unverified`, not green. They are not counted as supported
native integrations.

Reasoning state is preserved across assistant tool-call turns on every
transport: OpenAI-compatible `reasoning_content`, Anthropic thinking blocks with
their signatures, and Gemini thought parts / `thoughtSignature`. It is replayed
as protocol metadata, never merged into visible content and never written to
logs or the capability cache.

## Hosted APIs keep their own sampling

A hosted provider tunes sampling per model itself, so Pedacito stops dictating
it: any profile whose `base_url` is not a local server (loopback or LAN) gets
**no `temperature`, `top_p`, `top_k`, `min_p` or `repeat_penalty`** by default —
including keys from the `sampler` table. The provider's tuned defaults apply,
which is what its own chat UI uses. Non-sampling keys such as `seed` still pass
through, and `presence_penalty` is never stripped.

Two opt-ins, both sending **only** `temperature` (the other four keys stay
omitted either way):

```toml
send_temperature_to_hosted = true   # send the configured temperature anyway
hosted_temperature = 1.0            # or pin one value for hosted endpoints,
                                    # globally or in a profile; it wins over
                                    # phase overrides (e.g. 1.0 for Claude)
```

Local servers keep every configured value. The answer phase defaults to
`temperature_answer = 0.3` — cool enough to copy SEARCH text exactly, warm
enough to escape the degenerate verbatim loops a greedy `0.0` froze weak local
models into — and creative/design tasks run at ≥ 0.6 (see
[Creative / design mode](USAGE.md#creative--design-mode)). When a local reply still
repeats itself, the retry gets one gentle `presence_penalty = 0.15` nudge
instead of a cold temperature or a heavy repeat penalty.

## Local, LAN and Tailscale endpoints

Every decision that depends on "is this a local server?" goes through one
predicate, so the tier heuristic, the sampling rules, the acceleration keys and
the calibration stale check all agree. An endpoint counts as local when its host
is loopback, a `.local` name, an RFC 1918 address (`10/8`, `172.16/12`,
`192.168/16`), a Tailscale or other RFC 6598 CGNAT address (`100.64.0.0/10`), a
link-local address, an IPv6 unique-local address (`fc00::/7`), or a provider label
that names a local runtime:

```toml
[profiles.homebox]
base_url = "http://100.101.102.103:1234/v1"   # a Tailscale address counts as local
model = "qwen3.5-27b"
```

Local endpoints keep the local sampler, `cache_prompt` and the local-MoE rules.
A local model card that has no calibrated temperature is marked **stale**, so
run `pedacito calibrate --recalibrate` once after upgrading to v0.3.3.

## Local inference acceleration

Hosted caching reuses a provider-side prefix; a self-hosted server can do the
same thing locally, and Pedacito asks it to with two llama.cpp server keys
(understood by LM Studio, llama.cpp server, Lemonade, vLLM, and Ollama's
OpenAI surface):

```toml
[profiles.local]
enable_prompt_cache = true      # send cache_prompt (default: true)
enable_prompt_lookup = false    # send prompt_lookup_num_tokens (default)
prompt_lookup_num_tokens = 10   # draft span length when speculation is on
```

`cache_prompt` keeps the KV prefix warm between gather steps, so the repeated
conversation prefix is not re-prefilled on every lookup call.
`prompt_lookup_num_tokens` turns on n-gram prompt-lookup decoding: the draft
comes from the prompt itself, which pays off on copy-heavy output (SEARCH
blocks quote source lines that are sitting right there in the context).

Three safety properties hold: the keys are attached only to endpoints you
self-host (loopback, a LAN address in RFC1918 / CGNAT / IPv6 unique-local
range, a `.local` name, or a provider entry naming a local runtime), so a
hosted API never sees them; a 400 or 422 that lands while either key is
attached is treated as a refusal, the request is re-sent once without them,
and the denial is remembered per server+model pair so later calls start
stripped (one wasted request, ever, on servers that predate the keys); and a
key you spell yourself in the profile's `[sampler]` table is the user's, not
ours, and is left alone.

## Persistent prefix KV cache and speculative decoding

The opt-in acceleration that builds on the local-inference keys above stays
off until you turn it on (`kv_cache_persist = false` by default), so a default
install behaves exactly as before:

- `kv_cache_persist = true` asks a llama.cpp server to save its slot KV cache
  (`POST /slots/{id}?action=save`) under a filename derived from the SHA-256 of
  the stable `messages[0:2]` prompt prefix (`<sha256[:16]>.bin`), and to restore
  it (`POST /slots/{id}?action=restore`) before the next run. A project then
  warm-starts by replaying the cached map/task prefix instead of re-prefilling
  it. Every call is time-boxed and best-effort: a server without the slot API is
  silently skipped.

> **Retired in v0.8.1 (WP-8106):** the `draft_model`, `draft_profile` and
> `prefix_affinity_routing` config keys were removed because no runtime path
> ever read them. The speculative-decoding and prefix-affinity helpers in
> `pedacito/inference_opt.py` remain available as library functions that take
> explicit arguments. Old config files keep loading: the retired keys are
> accepted and ignored.

`pedacito profile --advise` prints the hardware-aware server flags the active
model should run with — the `-ngl` layer offload, `-ctk`/`-ctv` KV quantization,
`-fa` flash attention, and `--n-cpu-moe` for a tiered MoE — fully offline, and
says so instead of guessing when VRAM is unknown.

## Named MCP servers

Beyond the legacy `mcp_servers = ["command", ...]` list behind the `mcp`
action, Pedacito can reach **named** servers declared as tables, and hands
them to the model through a single `mcp_call` action:

```toml
enable_mcp = true                       # the whole bridge; default true

[mcp_servers.docs]
command = "python"                      # stdio transport: argv, no shell
args = ["-m", "docs_server"]
env = "DOCS_DB=~/docs.db"               # or a JSON object { "K": "V" }
trusted = false                         # true: calls run without asking
enabled = true                          # false: park this server

[mcp_servers.jira]
url = "http://127.0.0.1:8000/mcp"       # Streamable HTTP instead of stdio

# MCP 2.0 extras (all optional, all trust-gated with the server table):
# scopes = ["docs:read"]                 # OAuth scopes for this server
# oauth = { client_id = "...", authorization_url = "...",
#           token_url = "...", keyring_account = "mcp-jira" }
# allow_sampling = false                 # server-initiated sampling, opt-in
# allow_elicitation = false              # server-initiated elicitation, opt-in
```

MCP 2.0 servers may also advertise **tool risk annotations** —
`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint` — which the
bridge folds into a `risk_level` of `low`/`medium`/`high`. A tool annotated
`destructiveHint` or `openWorldHint` (or running on a server not marked
`trusted`) always asks the permission broker before it runs; `auto-safe` can
never auto-approve it.

For Streamable HTTP servers, **OAuth 2.1 + PKCE** (`client_id`,
`authorization_url`, `token_url`) stores the token in your OS keyring (service
`pedacito-mcp-oauth`, via the optional `keyring` extra) and refreshes it
automatically before each request. `pdc mcp login <name>` / `pdc mcp logout
<name>` drive the flow. Server-initiated `sampling/createMessage` and
`elicitation/create` are denied unless that server sets `allow_sampling =
true` / `allow_elicitation = true` *and* the permission broker approves.

When a server exposes more than four tools, the bridge swaps the catalog for
one lightweight `tool_search` action that returns the top-K matches on demand,
preserving the ≤4 active-tool budget for 4B–9B models without ever mutating
the first two messages of the conversation.

```bash
pedacito mcp list        # what the bridge sees for this project, pruned view
pedacito mcp status      # transport, trust, scopes, oauth, sampling per server
pedacito mcp login docs  # OAuth login for a server with an oauth table
pedacito mcp restart docs  # drop a connector's cached session + tool listing
pedacito mcp test docs   # probe one named server's tools (alias: pedacito mcp probe docs)
pedacito mcp remove docs # remove a named server table from the selected config
pedacito mcp serve --root .   # expose Pedacito's read-only tools over stdio
```

Everything is **pruned per task**. Once per session the bridge lists each
enabled server's tools (a 5-second budget per server; a server that is down
simply contributes nothing), scores tool names and descriptions against the
task text, and injects at most four matches as one-line signatures into the
gather prompt. `mcp_call` is offered in the action schema only when at least
one tool matches, and the model may call only what it was shown: irrelevant
tools on a busy server are invisible, and the default schema for people who
configure nothing stays byte-identical.

Everything is **permission-gated per call**. A server marked `trusted = true`
runs silently; on any other server each call asks the permission broker with
the server, tool, and exact arguments in the dialog (**MCP Tool** category),
and a decline returns fixed text telling the model to proceed with local
repository tools only. Returned text is capped at about `max_read_tokens`
tokens with a truncation note. Project `.pedacito.toml` files may not define
servers at all (the same trust gate as `hooks` and shell settings): named
servers come from your user config, or from a project you explicitly trusted.

```bash
pedacito mcp list        # what the bridge sees for this project, pruned view
```

In the GUI, **⚙ Settings → MCP Servers** adds, edits, tests, enables, trusts
and deletes named servers without hand-editing TOML; they are written to your
user config (a project file needs trust first). The same tool listing is
served at `GET /api/mcp/tools`. See
[Techniques §30](../TECHNIQUES.md#30-pruned-permission-gated-mcp-bridges-named-servers--mcp_call)
for why the pruning is shaped this way.

## Pluggable web search (`web_search`)

`web_search` runs through a pluggable provider stack instead of a single hard
coded engine:

| Setting | Default | Meaning |
|---|---|---|
| `web_search_provider` | `searxng` | `searxng`, `brave`, `tavily`, `exa`, `google`, `deepseek`, or `ddg`. |
| `searxng_url` | `""` | Self-hosted SearXNG JSON endpoint (`http://host:8888`). Must pass the SSRF guard unless listed in `fetch_allowed_hosts`. |
| `web_search_api_key_env` | `""` | Environment variable holding the key for brave/tavily/exa/google/deepseek. |
| `web_search_allow_domains` | `[]` | Restrict results to these domains (suffix match). |
| `web_search_deny_domains` | `[]` | Never return results from these domains. |

```toml
web_search_provider = "searxng"
searxng_url = "http://127.0.0.1:8888"   # or a hosted provider + api key env
web_search_allow_domains = ["docs.python.org"]
web_search_deny_domains = ["example.com"]
```

`searxng` is the default when `searxng_url` is set; without it (and without an
API key for another provider) the search falls back to DuckDuckGo. Every
request is SSRF-pinned (`webfetch._PinnedAdapter`, `trust_env=False`,
`allow_redirects=False`), results carry numbered citations `[1]`…`[N]`, and a
turn that reads them is marked tainted for the quarantine policy. All of these
keys are execution/network sinks, so an untrusted project's `.pedacito.toml`
cannot set them until `pedacito trust`.

## Taint / quarantine mode (`taint_mode`)

`taint_mode` (`"off"` | `"warn"` | `"strict"`, default `"warn"`) controls what
happens after a turn observes untrusted external content — a `web_search`, a
`fetch`, or an untrusted MCP server reply:

* `"off"` — never quarantine.
* `"warn"` — quarantine the turn only when the observation trips injection
  detection (instruction-like wording aimed at the assistant).
* `"strict"` — quarantine after *any* external observation.

A quarantined turn may not auto-approve a mutating capability (`shell`,
`write`, network exfiltration, destructive MCP tools): `auto-safe` /
`auto-classified` are skipped and the action must go through explicit human
permission-broker approval, or fail closed unattended with a
`taint_quarantined` event. `taint_mode` is an execution switch, so a project
config needs `pedacito trust` to change it.


## Offline API oracle (`api_oracle_exec`)

When a task names a library that the project's manifests declare exactly, the
gather loop offers a read-only `api` action. It answers with the package
version and exact public signatures from static declarations: Python `.pyi`
and `.py` files plus distribution metadata, and contained
`node_modules/**/*.d.ts` files. It never imports package code, runs a package
script or makes a network request, and a miss is reported as **unknown** — not
as proof that the API does not exist.

`api_oracle_exec = true` (off by default) optionally enriches a static miss by
executing the resolved toolchain: `go doc`, `cargo metadata --offline
--no-deps`, or the project interpreter's `inspect`. That path also requires
`allow_shell` and an allowing policy; the commands are argv-only, bounded by
the task deadline, capped in output and labelled as execution-derived in the
answer. A project config cannot turn it on until you run `pedacito trust`.

```toml
api_oracle_exec = true   # only with allow_shell; static indexing needs neither
```

The index is cached under `.pedacito/cache/api/` by package, environment
identity, version and declaration/lockfile content hashes. Cache records hold
only symbol metadata, are secret-redacted, are capped in size and items, and
are replaced atomically; a version or declaration change invalidates the old
key. The cache is not a substitute for reading the project's own source, and
an execution-derived result is never reused after consent is withdrawn.

## Notifications (`notify_desktop`, `notify_bell`, `notify_gui`, `notify_webhook_url`, `notify_webhook_events`)

Pedacito can tell you when a run finishes, fails, needs a permission decision, or
hits a budget. Four channels, each controlled separately:

| Setting | Default | What it does |
|---|---|---|
| `notify_desktop` | `false` | Desktop popup: `notify-send` on Linux, `osascript` on macOS, PowerShell on Windows. Skipped silently on a headless machine or when the tool is missing. |
| `notify_bell` | `false` | Terminal bell (BEL), only when the terminal is a TTY. |
| `notify_gui` | `true` | Toast in the browser GUI. |
| `notify_webhook_url` | `""` | JSON `POST` to this URL. Empty turns the webhook off. |
| `notify_webhook_events` | `["done", "failed", "permission", "budget"]` | Events the webhook receives. |

Events: `done` (a run finished), `failed` (a run raised an error), `permission`
(a permission request is waiting for you), `budget` (a cost, token or step budget
stopped the run). The desktop, bell and GUI channels notify on all four events; only the webhook
filters by `notify_webhook_events`. The GUI notifies on its own runs, and the
background daemon notifies when a background session finishes.

The webhook has its own rules:

- `notify_webhook_url` is an execution setting. A project's `.pedacito.toml`
  cannot set it, and it is honoured only after `pedacito trust` (or from your user
  config).
- The address goes through the same SSRF guard as `fetch`: loopback, private,
  link-local and metadata addresses are refused unless the host is listed in
  `fetch_allowed_hosts`. The connection is pinned to the address that was checked.
- The request times out after 5 seconds and never blocks the run.
- The body carries `source`, `event`, `title`, `body`, `session_id`, `project`,
  `cost_usd` and `timestamp`. Title and body are redacted for secrets before they
  leave Pedacito, and the body is scanned once more before sending.

```toml
notify_gui = true
notify_desktop = true
notify_webhook_url = "https://hooks.example.com/pedacito"
notify_webhook_events = ["failed", "permission"]
```

## Local scheduler and file watcher (`schedules`, `watch_rules`)

`pedacito schedule` runs local, cron-style tasks and `pedacito watch` runs a
task when files change. Manage them with the CLI (`pdc schedule add`,
`pdc watch`): the scheduler persists its own store (`schedules.json`) and the
watcher builds its rule from the command line.

> **Retired in v0.8.1 (WP-8106):** the `schedules` and `watch_rules` config
> fields were removed because no runtime path read them (the CLI owns the
> stores). Old config files keep loading: the retired keys are accepted and
> ignored.

Every triggered run — a due schedule or a watched-file change — runs
`pedacito ask` under the shared execution guard: a cross-process project lock,
the D14 unattended OS-sandbox gate (refused when no sandbox backend is
active), worktree isolation for git repositories, a `RunBudget` cost/time cap,
`redact` on logs and notifications, and a `notify.dispatch` on done/failed/
budget.

## Hooks

Hooks run your own program at well-defined moments:

```toml
hooks = { post_edit = ["ruff format {file}"], pre_edit = ["./scripts/guard.sh"] }
```

Events: `session_start`, `pre_task`/`post_task`, `pre_tool`/`post_tool`,
`pre_edit`/`post_edit`, `pre_run`/`post_run`, `pre_compact`/`post_compact`,
`notification`.

The protocol is plain JSON, no plugin ABI: the hook receives one JSON object
on stdin (`{"event", "cwd", ...event fields}`) and may answer on stdout with
`{"decision": "allow" | "deny", "message": "...", "context": "..."}`. A
`pre_*` hook denies with a `deny` decision, or with exit status 2 and the
reason on stderr. Text a hook prints (the `context` field, or plain stdout
after a `post_*` event) is fed back to the model.

Hooks run as an argv — never through a shell — in the project root, with the
scrubbed environment plus `PEDACITO_EVENT`, and a timeout (`hook_timeout`,
10 seconds by default). `{file}` / `{files}` placeholders expand from the
event. A hook that fails or times out is a warning, not an error. Hooks from
a project's own `.pedacito.toml` only run after `pedacito trust`.

### Server lifecycle commands

A local profile's `load_cmd` / `unload_cmd` are the fallback when the runtime's
own lifecycle API cannot load or unload the model. They run as an argv — never
through a shell — with the same scrubbed environment as hooks
(`scrub_env` / `env_passthrough`), a 120-second timeout, and the
`{model}` / `{server}` textual substitutions. They also receive:

| Variable | Value |
|---|---|
| `PEDACITO_SERVER_NAME` | the configured server name, or its base URL when unnamed |
| `PEDACITO_MODEL_PATH` | the model id or path passed to the load/unload action |

Neither name is a Pedacito setting, so it cannot shadow a `PEDACITO_<KEY>`
config override. With `scrub_env = false` these commands inherit the ambient
environment; adding a name or `PREFIX*` pattern to `env_passthrough` exposes
just that variable while the allow-list scrub stays on. A project file needs
`pedacito trust` before its `load_cmd` / `unload_cmd` run.

On **Lemonade Server**, a loaded model can be pinned so its LRU eviction skips
it. In the GUI open **Servers**, pick the resident model in a Lemonade row and
click **Pin** or **Unpin**; in the TUI use `/servers pin SERVER [MODEL]` or
`/servers unpin SERVER [MODEL]`. Pedacito calls Lemonade's
`POST /internal/pin` with `{"model_name": "...", "pinned": true|false}` and
tries `/api/v1/internal/pin` when a build only answers that spelling. When
`LEMONADE_ADMIN_API_KEY` is set it is used for this internal endpoint;
otherwise the normal Lemonade key or the profile's `api_key` applies. The
model must already be loaded. Other local runtimes have no pin concept, so the
action is a no-op there.

When `auto_evict_servers` is on (the default), Pedacito unloads residents on
the *other* local servers before a run starts. It first reads each Lemonade
server's `/v1/health`; a pinned resident is never unloaded by that handshake.
Only unpinned residents on the same server are unloaded, and the pinned ids
are reported in the handshake's `skipped` list. Other runtimes expose no pin
state, so they keep the existing unload-everything behavior.

## Memory, skills, and instructions

### Memory, rules, and skills

Pedacito can remember what earlier runs learned, as plain markdown you can
edit or delete:

- **Memory** (`.pedacito/memory.md`, plus a user-level `memory.md` next to your
  config) holds short facts under Commands / Conventions / Landmines / Notes.
  The model adds one with `remember`; you can too:
  `pedacito memory PROJ --add "command: run tests with pytest -x"`.
  `pedacito memory PROJ` lists what is remembered, `--forget TEXT` removes
  matching lines, and `--global` switches either to the user-level file.
  Lines are de-duplicated, capped per category,
  secrets are masked, and anything that reads like an instruction to an
  assistant is refused. It is shown to the model as *hints, not truth*.
- **Rules** (`.pedacito/rules/*.md` with a `paths: src/api/*.py` frontmatter
  line, and nested `AGENTS.md`/`CLAUDE.md`/`GEMINI.md` files) are shown only
  when the model reads a matching file, and the nested files for a task's named
  target paths are also resolved up front, root to leaf. Pedacito also
  auto-manages `auto_*.md` rule files here
  (repair lessons promoted from `micro_facts.json`; see
  [Repair lessons](ARCHITECTURE.md#repair-lessons-and-repo-gotchas)) -- anything without the
  `auto_generated: true` frontmatter flag is never written or deleted by it.
- **Skills** are named procedures (`.pedacito/skills/NAME/SKILL.md` or
  `.pedacito/skills/NAME.md`, and the same two layouts under `skills/` next to
  your config). The model sees a one-line catalog and loads a skill's text only
  when it needs it; additionally, the top-2 trigger matches for a task are
  injected up front, capped at 1,200 chars of checklist text. Nineteen starters
  ship built in: `add-a-test`, `fix-a-failing-test`, `refactor-safely`,
  `review-my-diff`, `find-dead-code`, `surgical-symbol-edit`,
  `frontend-dom-audio-debug`, `safe-multi-file-rename`, `fastapi-rest-endpoint`,
  `canvas-svg-2d-3d`, `sqlite-sql-migrations`, `async-concurrency-safety`,
  `security-ssrf-xss-hardening`, `i18n-localization-catalog`,
  `parser-lexer-state-machine`, `performance-memory-profiling`,
  `modern-web-design-ui`, `desktop-gui-and-games` and `safe-git-commit`.
  `pedacito skills list` shows them all with a scope badge (bundled / user /
  project). Skills are prompt text, nothing in a skill folder is ever executed.
- **Custom skills** are yours to write: `pedacito skills add NAME
  --description "..." --triggers "k1,k2" --body "1. ..."` saves one to the
  project (or `--global` for the user library), `pedacito skills draft "Skill
  for Alpine.js dark-mode components"` lets the active model write the whole
  skill from one sentence, `pedacito skills show NAME` prints its triggers and
  checklist, and `pedacito skills rm NAME` deletes a custom skill (built-ins
  are immutable; a project skill may shadow a built-in of the same name).
  The GUI twin is **Project ▾ → Skills library & creator…** (also linked from
  ⚙ Settings): browse every scope, preview which skills a task would inject,
  and create skills with the **✦ Auto-Draft from Description** button, saving
   to the project or the global library.
- **Packages** are discovered when `packages_enabled` is true (the default).
  Install validated local folders or Git URLs with
  `pdc pkg install SOURCE`. User packages live in the user state directory;
  `--scope project` stores them below `.pedacito/packages/`. The v1 lockfile
  records package versions, sources and SHA-256 tree checksums. `pdc pkg audit`
  reviews declared capabilities; `pdc trust --package NAME_OR_PATH` pins the
  current manifest and declared assets. Package code is never imported on
  installation or reload.
- Package command assets are prompt templates invoked as `/NAME` in the TUI;
  `$ARGUMENTS`, `$1`–`$9` and safe project-relative `@file` arguments are
  supported. `/reload` refreshes package and theme metadata. Package hooks and
  codemods are disabled unless the manifest is trusted and the corresponding
  `allow_package_hooks` / `allow_package_codemods` setting is enabled.

### Project instructions

Pedacito reads one conventions file into every prompt: the first found of
`PEDACITO.md`, `AGENTS.md`, `CLAUDE.md`, `.pedacito/instructions.md`, or
`.pedacito/PEDACITO.md` (the older spelling `PEDACEITO.md` is also accepted).
Put build/test commands, style rules, and off-limits directories there. It is
capped by `max_instruction_chars` (2000) and disabled with
`use_project_instructions = false`.

## Package registries (`package_registries`)

`package_registries` lists static registry indexes that `pdc pkg search` and `pdc pkg install NAME` consult, in order. Each entry is a local path to `registry.json` (or a directory that holds it), a Git repository (`git+https://...`, `git@host:...`, `ssh://`, `git://`), or an `https://` URL. Plain `http://` and credentials inside the URL are refused. The default is `()`, meaning none.

```toml
package_registries = ["~/registries/pedacito/registry.json", "git+https://example.com/pedacito-registry.git"]
```

The field is execution-capable, so a project's `.pedacito.toml` cannot add a registry until you run `pedacito trust`. `pdc pkg registry add` keeps a separate list in your user state directory (`registries.json`) and does not edit this file. Remote indexes are cached under `registry_cache/` in the user state directory and refreshed only by `pdc pkg registry sync`. See [SECURITY.md - Package registries and review artifacts](SECURITY.md#package-registries-and-review-artifacts-v052) for the verification rules.

## Profiles, tiers, and token budgets

`pedacito profiles` lists every profile with its measured harness-fit (mean ±
spread), eval pass rate when a report exists, generation speed, the context
that fits its VRAM, and card status; `--recommend` adds per-role suggestions
and `--json` emits the same as JSON. `pedacito models scan` writes an
identity-only profile per model a server lists.

Define a profile per model instead of editing `model =` each time:

```toml
[profiles.small]
model = "qwen2.5-coder:7b"

[profiles.big]
model = "some-27b-model"
tier  = "large"
```

```bash
pedacito ask PROJ -t "..." --profile big
```

Choose a profile with `default_profile =`, `PEDACITO_PROFILE`, `--profile`, or
`/profile` in `chat` (increasing precedence). A profile can override any
setting, not just the model.

A profile can also attach an optional local LoRA adapter: the `lora_adapter`
key (default `""`, i.e. none) accepts a server-advertised adapter id or a
local `.gguf` adapter file. Pedacito auto-discovers compatible options from
local llama.cpp / llama-server, Lemonade and vLLM endpoints (GET-only probes
of the configured endpoints; nothing is ever downloaded) plus the local
`.gguf` files in `lora_adapter_dirs` (a TOML list, overridable with
`PEDACITO_LORA_ADAPTER_DIRS`; `~` expands, missing directories are skipped,
the scan is bounded). The adapter is passed through only to compatible local
endpoints — hosted APIs and the native Responses/Anthropic/Gemini transports
never receive it — and it is part of the model-card fingerprint, so attaching,
removing or swapping an adapter invalidates that profile's calibration until
you recalibrate. The GUI profile editor (advanced settings), `pdc profile
--lora-adapter NAME` / `--clear-lora-adapter` and the TUI `/profile
lora_adapter ...` all edit the same key, and the raw TOML value is always
preserved.

`tier = "tiny" | "small" | "medium" | "large" | "local-moe" | "hosted"` fills in all token
budgets (`max_tokens_*`, `flat_map_token_budget`, `max_gathered_chars`, ...)
from a preset; `tiny` suits ≤4B models with a ~4k window. When unset, the tier
is guessed from the model name (≤4B → tiny, ≤10B → small, ≤20B → medium, else
large; a hosted keyword wins). You rarely need to tune these: Pedacito detects
the server's real context window and the model's file size and fits every
budget to your VRAM (`auto_fit`, on by default). Explicit values always win,
and `pedacito config` marks every non-default value.

If your runtime uses a quantized KV cache, set `k_cache_quant` and
`v_cache_quant` (e.g. `"q8_0"`, `"q5_1"`) so the VRAM estimate isn't too
pessimistic. If the server reports a stale default window instead of your
configured one, set `context_tokens` explicitly.

Switching models makes the server load the new one; Pedacito waits up to
`load_wait_seconds` (240).

Reasoning models are supported across families: `<think>`/`<thinking>`/
`<reasoning>`, Magistral's `[THINK]`, Seed-OSS's `<seed:think>`, GPT-OSS
harmony `analysis` channels, and Gemma 4's `<|channel>thought` block are
stripped before parsing, while separate `reasoning_content`/`reasoning`/
`thinking` fields are read directly. The
`disable_thinking` switch is family-aware: local templates get the common
`enable_thinking=false` and `thinking=false` kwargs (unknown template variables
are ignored), plus `reasoning_effort=none` for Magistral and
`thinking_budget=0` for Seed-OSS. Recognised hosted providers get their own
spelling (Kimi's `thinking={"type":"disabled"}`, DashScope's
`enable_thinking`, DeepSeek's template kwarg, `reasoning_effort` on
OpenAI/Cerebras/GPT-OSS); an unknown hosted model gets no extra field, so a
strict API cannot reject it. `thinking_suffix` adds a prompt soft switch, and
auto-selects `/no_think` for Qwen3/SmolLM3. The Qwen, Gemma, Nanbeige, and
LiquidAI families all use `enable_thinking` and are covered automatically.
Some families have no off switch (GPT-OSS, Kimi K2.7/K3, LFM2.5-24B-A2B); their
reasoning blocks are still stripped, but the tokens are unavoidable. For an
unrecognised family, add the switch your model expects under the profile's
`sampler` table (user keys survive and merge with the automatic ones).
Mistral-style role alternation and Gemma's missing system role are handled
automatically.

`reasoning_effort` accepts `default`, `off`, `minimal`, `low`, `medium`, `high`
and `max`. `default` is the shipped spelling of the plan's `off` for "send
nothing": it sends no `reasoning_effort` parameter at all. The other levels are
forwarded on local-MoE and reasoning-capable hosted models, never on models that
do not expose the control, and they never change sampling. `max_effort_level`
(default `high`) is a strict ceiling on the effective level: CLI `--effort`, an
inline `model:effort` suffix and the GUI/TUI effort selectors are all clamped to
it. `disable_thinking = true` wins over any effort level.

### Unified thinking capability system (`thinking_level`, `max_thinking_level`, `allow_orchestrator_thinking_override`)

Pedacito v0.8.6 unifies `disable_thinking` and `reasoning_effort` under a canonical
thinking-level system (`default`, `off`, `on`, `low`, `medium`, `high`, `xhigh`;
legacy `minimal` → `low`, `max` → `xhigh`, `none` → `off`):

- **3-layer capability resolution (`ThinkingSpec`).** For every model, Pedacito
  resolves capabilities in order: (1) a verified model card (`pedacito calibrate`),
  (2) live server metadata (e.g. Ollama `/api/show`), (3) the local family and
  hosted provider registry, and (4) a conservative `none` fallback. Each model
  falls into one of four classes:
  - `none` — non-thinking model (controls disabled / `N/A`).
  - `toggle` — binary switch (`default`, `off`, `on`).
  - `always_on_levels` — always reasons, never allows `off` (`gpt-oss`, `Inkling`:
    `default`, `low`, `medium`, `high`).
  - `levels` — full multi-level control (`default`, `off`, `low`, `medium`, `high`,
    `xhigh`).
- **Cross-server & cross-provider wire adapters.** Before sending a request,
  Pedacito translates the effective level to the exact wire payload each runtime
  expects and strips unsupported vendor keys:
  - **Local runtimes:** Lemonade (`enable_thinking` + `chat_template_kwargs` +
    `reasoning_effort`), Ollama native `/api/chat` (`think: false|true|low|medium|high`)
    and `/v1` (`reasoning_effort`), llama.cpp (`chat_template_kwargs.enable_thinking`
    and `reasoning_effort`, with startup `--reasoning on/off` UI hints), LM Studio
    (`reasoning_effort` / `enable_thinking`, or an honest server-side toggle hint),
    and vLLM / MLX-LM (`chat_template_kwargs.enable_thinking`, `reasoning_effort`,
    or `/think` / `/no_think` soft suffix).
  - **Hosted providers:** Gemini (`generationConfig.thinkingConfig.thinkingLevel`
    or `thinkingBudget`), DeepSeek (`deepseek-chat` / `deepseek-reasoner` or
    `thinking`), Qwen / DashScope (`enable_thinking` + `thinking_budget`), Z.ai and
    Kimi / Moonshot (`thinking: {"type": "enabled"|"disabled"}`), OpenAI Chat
    (`reasoning_effort`) and Responses (`reasoning.effort`), and Anthropic
    (`thinking: {"type": "enabled"|"disabled", "budget_tokens": ...}`).
- **User-directed orchestrator policy & strict clamping.** `max_thinking_level`
  (default `high`) caps `thinking_level` across config, CLI (`--think`,
  `profile:level`, `model:level`), TUI (`/think`), the GUI topbar selector, and
  orchestrator/campaign work-package decisions. When
  `allow_orchestrator_thinking_override = true` (default), natural-language user
  directives (e.g. *"use low thinking for routine WPs and high for security
  review"*) and task complexity policy may adjust thinking per task or work
  package, strictly clamped by `max_thinking_level` and `ThinkingSpec`; setting it
  `false` locks runs to your static `thinking_level`.

## Advanced system profiling and auto-tune

`pedacito profile` shows the hardware snapshot, the last cached speed measurement and the
active profile's tuning. `pedacito models` (with no action) prints the same numbers beside
the active model; `pedacito models scan` is unchanged.

```bash
pedacito profile             # snapshot + last probe + active tuning (same as --show)
pedacito profile --show
pedacito profile --run       # force one prefill/generation probe now
pedacito profile --reset     # drop cached measurements, turn off auto_tune = true
pedacito profile --show --json
```

The TUI exposes the same three actions as `/profile show`, `/profile run` and
`/profile reset`. Plain `/profile NAME` still switches profiles. Both `--reset` and
`/profile reset` drop the cache and turn off an explicit `auto_tune = true` in the same
selected config file (the `--config` file when one was passed, otherwise the user config).

### What the telemetry reads

Every number carries its source. A reader that is absent on this platform contributes
nothing; it is never treated as zero free memory. Each reader is time-boxed to two seconds
and every failure is silent (log-level only). The snapshot is memoized for two seconds, so
a burst of callers (config load, role derivation, GUI payload) shares one reader pass.

| Platform | System RAM | GPU VRAM | Source tag |
|---|---|---|---|
| Linux with AMD or Intel (amdgpu, Intel xe, any driver exposing `mem_info_vram_*`) | `/proc/meminfo` | `/sys/class/drm/card*/device/mem_info_vram_total` and `_used` | `drm-sysfs` |
| Linux with NVIDIA | `/proc/meminfo` | `nvidia-smi --query-gpu=index,memory.total,memory.used --format=csv,noheader,nounits` (argv, never a shell string) | `nvidia-smi` |
| macOS | `sysctl -n hw.memsize` total, `vm_stat` free/inactive/speculative pages | none: Apple Silicon unified memory counts as RAM, never as a separate VRAM claim | `vm_stat` |
| Windows | `kernel32.GlobalMemoryStatusEx` through stdlib `ctypes` (same API on x86-64 and ARM64) | NVIDIA through `nvidia-smi`; AMD/Intel have no vendor-neutral reader, so auto-tune abstains there | `winapi` |

The GUI hardware badge shows **totals only**. There is no per-process GPU attribution,
and its labels say so. `servers.get_hardware_memory()` keeps its original shape and values;
the profiler snapshot is a superset, so older GUI/TUI consumers keep working.

### Footprint and confidence

`estimate_model_footprint` estimates two things:

- **Resident weights** = parameters × bytes per parameter. The accepted quantizations are
  f16 = 2, q8 = 1, q6 = 0.75, q5 = 0.625, q4 = 0.5 and q2 = 0.25 bytes per parameter. An
  unknown quantization uses the conservative 0.6.
- **KV cache** uses the same size model as `auto_fit`: an explicit
  `kv_cache_bytes_per_token` is used verbatim; otherwise a known model file
  size gives a 32k-token cache roughly the size of the weights, scaled by
  `k_cache_quant`/`v_cache_quant` (unset = f16). Without a file size the
  architecture formula is 2 (K and V) × layers × KV heads × head dim, using
  the weight quantization when no cache quant is set. The profiler reports
  GB per 1,000 tokens.

A dense model keeps all weights VRAM-resident. A mixture-of-experts model reports both
numbers: all experts in RAM (`resident_gb`) and only the active experts VRAM-resident
(`active_gb`/`vram_resident_gb`), so a tiered Strata/Avalon profile can be reasoned about.

Architecture metadata is read in this order: explicit config overrides
(`model_params_b`, `model_active_params_b`, `model_layers`, `model_kv_heads`,
`model_head_dim`, `model_quant`, `model_arch`), llama.cpp `/props` and `/models`, Ollama
`/api/show`, then model-name heuristics. `confidence` is highest when every field came
from explicit config or server metadata (0.95 / 0.85), and drops for each inferred field
(an unknown quantization, guessed layer count, guessed KV head count or guessed head
dim). A confidence of `0.00` means the estimate is unusable. The report never presents a
guess as measured; `estimated_fields` lists exactly what was inferred.

### `auto_tune` rules

`auto_tune` is **false by default**. Existing users see no change — no hardware reader
or budget adjustment runs until they opt in. The automatic post-load speed probe is a
separate behavior, controlled by `profile_probe_on_load` (default true); set it false to
keep even that from starting after a load.

When enabled for a local profile:

- **context_tokens** is capped by `(free memory − weights − safety reserve) / KV GB per
  1,000 tokens`. A 4,096-token safety floor (or the user's smaller value) always remains.
  When the pool is tight, the window shrinks to that floor. When the pool is roomy, growth
  is *proposed* up to the server-reported window and is never forced. When the model file
  size is known, the proposal is also capped by the same VRAM window `auto_fit` derives,
  so `k_cache_quant` / `v_cache_quant` can never make the tuner suggest a window the
  server cannot hold.
- **Confidence scales the action.** Below a footprint confidence of 0.50 (for example,
  all KV geometry guessed from the model name), the tuner still computes the would-be
  context and retrieval-budget numbers but reports them only as notes: no value is
  written. At 0.50 and above the same calculations apply as before. When a KV-geometry
  field was estimated, the notes say so and point at `model_layers` / `model_kv_heads` /
  `model_head_dim` / `model_quant` or `pdc profile --run`.
- **Retrieval budgets** (`max_gathered_chars`, `flat_map_token_budget`) scale with the
  tuned context; memory-heavy local-MoE profiles get a smaller window than dense profiles
  at the same context.
- **timeout** stays at 600 s for tiered/local-MoE. For local-dense it becomes
  `max(60, context / measured prefill tok/s × 1.5)` when a probe exists. A hosted profile
  gets the 30 s cloud default; its context, retrieval and hardware-derived budgets are
  never touched.
- **max_concurrency** stays 1 for tiered/local-MoE and is never raised. Local-dense and
  hosted profiles keep their value.
- **User-pinned values win.** Any field whose provenance is an explicit config file,
  profile, environment variable or CLI flag is left alone. A model with every tunable
  field pinned is untouched.
- **Multiple cards are not summed for headroom.** VRAM totals remain a summed system
  inventory for the GUI badge and the report header, but when the cards differ in size
  (for example a 0.5 GB iGPU beside a 24 GB discrete card) tuning uses the largest
  card's total and free numbers and names the ignored cards in a note
  (`tuned against card1 (24.0 GB); card0 ignored`). `pdc profile` marks the per-card
  tuning basis. Equally sized cards and single-card systems keep the summed path; a
  card with unknown free memory is never treated as zero.
- **No telemetry means abstain.** With no VRAM reader, auto-tune uses RAM headroom only on
  a unified-memory platform (macOS). Everywhere else it leaves the config untouched; a
  missing reader is never interpreted as zero free memory.

**Who owns a value.** A value you set (config file, profile, environment or CLI) is
explicit to both `auto_fit` and the tuner, and neither overwrites it. A value written by
auto-tune is tagged `auto-tune (...)`; `auto_fit` treats that tag as explicit, so its VRAM
window will not replace the tuned number on a later load, while the tuner treats its own
tag as soft and may refine a previous tuning pass when the hardware snapshot or metadata
changes. That one-way pinning is deliberate: `auto_fit` honors the tuned window, and the
tuner remains able to correct its earlier output. To pin a number against both, set it
explicitly in the config or profile.

The applied per-field origins use the same `sources` provenance convention as the
`local-moe` defaults, for example
`auto-tune (VRAM 19.8 GB free via nvidia-smi; weights 7.0 GB; KV 0.0458 GB/1k tok; confidence 0.85; floor 4096)`.

### Speed probe

`pedacito profile --run` (and, once per server+model, a successful explicit model load)
sends one tiny completion (`max_tokens = 16`, "Reply with just: OK") plus one prefill
measurement: about 2,000 filler tokens when the model's window allows, otherwise 512.
Set `profile_probe_on_load = false` to keep the automatic post-load probe from starting
at all; explicit probes still work. Prefill and generation tok/s come from the server's
SSE timings. The probe drives one public one-shot call (`LLMClient.complete_once()`)
and reads the result through the public timing record
(`LLMClient.timing_record()`): request/first-token anchors, the server timing block
and token counts, never the stream's private bookkeeping. The probe is best-effort
and silent on failure; a cached result lives in `profiler.json` beside the user config for
one week and is keyed by server+model, so changing either one invalidates it. Probes never
run for hosted endpoints: both explicit paths (`pdc profile --run` and `/profile run`)
refuse with a "hosted model — refusing to probe" message before sending a request, and
the automatic post-load probe is skipped for a hosted URL.

## Verification tiers and the `auto_verify` family

Every applied edit passes up to three verification tiers, cheapest first. The
first two are deterministic and need no model call; the third is the command
you choose.

| Tier | What runs | Bounds and defaults |
|---|---|---|
| 1. Syntax / static gate | Changed Python files are checked for syntax (`E999`) and undefined names / bad `__all__` entries / misplaced imports (`F821`, `F822`, `F823`, `F402`, `F404`) with `ruff`; a built-in AST resolver takes over when ruff is missing, fails, or exceeds its ceiling. Pre-existing findings are baselined out, so only errors this edit introduced feed repair. | `static_gate = true`; `static_gate_timeout = 3.0` seconds for one ruff run. |
| 2. Scoped impacted tests | `testsel.run_impacted` selects tests from the import graph (tests named after the changed file, tests of its importers/callers, direct importers) and runs a narrowed `pytest FILE...` / `npm test -- FILE...` / `go test ./dir/...`. | Runs after edits when `verify_tests = true` and the test subprocess is allowed (`allow_shell` or a user-granted test command); one run is bounded by `test_timeout = 300` seconds. |
| 3. Full suite | Your verify command runs after each Auto task (or once at the end with `auto_verify_final`), and its failure output feeds the repair rounds. The full suite is deliberately never selected automatically. | `auto_verify = ""` (off) is a **command string**, never a bool; `auto_repair_rounds = 2`; `auto_verify_rounds = 2` for post-run runtime verification. |

`auto_verify` is the command the GUI's **Post-edit verify** checkbox and the
TUI's `/verify on` turn on (both first try
`testsel.detect_test_command`, and leave the key empty when no runner is
evident). `auto_verify_final = true` defers that command to the plan's last
unchecked task, so a whole-goal check cannot roll back valid partial fixes.
`auto_repair_rounds` caps fix rounds per failing per-task check;
`auto_verify_rounds` caps the runtime verification performed after an
`auto --apply` run.

For one **single-task** run, `pedacito ask --verify-cmd "COMMAND"` overrides
`auto_verify` in memory (the live config's `sources` entry becomes
`--verify-cmd`; no config file is written) and runs the command once after an
applied task. `pedacito ask --json` reports that outcome as `verify_passed`
(`null` when no verification ran) in its one-object summary; see
[USAGE.md — Headless and automation](USAGE.md#headless-and-automation) for the
exact JSON shape.

Trajectory export is a separate, opt-in dataset setting:
`record_trajectories = false` by default. When true, every `loop.run_task`
call writes one redacted ChatML transcript under
`.pedacito/trajectories/` (see
[SECURITY.md — Trajectory export](SECURITY.md#trajectory-export)).
`pedacito ask --save-trajectory` forces it for that run only, with a live
`sources` entry of `--save-trajectory`; like `--verify-cmd`, it never writes
the config file.

`auto_verify` and `test_command` are execution settings: in a project's
`.pedacito.toml` they are honored only after `pedacito trust` (see
[SECURITY.md](SECURITY.md#project-config-is-not-trusted-by-default)).

The tiers connect to two existing guards:

- **Green ratchet** (`auto_green_ratchet = true`): before each Auto step the
  source is snapshotted; a step still failing after its repair rounds is
  rolled back exactly, so later steps build only on the last verified-green
  workspace. `auto_keep_checkpoints = 25` verified-green snapshots are kept.
- **Interface lock** (`interface_lock = true`): the project's public signatures
  are injected into every Auto task, and a deterministic cross-file contract
  check (local import existence and call arity) runs after each edit before
  the test subprocess.

## Language & localization (`language`, `llm_reply_language`)

Pedacito ships seven interface languages: English, Spanish, French, German, Brazilian Portuguese,
Japanese and Simplified Chinese. Full Markdown documentation is provided in English and Spanish;
the other five translate the interface only.

| Setting | Values | Default | Meaning |
|---|---|---|---|
| `language` | `"en"` \| `"es"` \| `"fr"` \| `"de"` \| `"pt-br"` \| `"ja"` \| `"zh"` | `"en"` | Interface language for menus, messages and the GUI/TUI chrome (catalogs in `pedacito/locales/<code>.json`). Region tags such as `pt-BR` or `zh-CN` are accepted. |
| `llm_reply_language` | `"match_ui"` \| `"auto"` \| `"en"` \| `"es"` | `"match_ui"` | Language of the model's prose explanations. `match_ui` follows `language`, `auto` follows the language of your prompt, `en`/`es` force one. Code, identifiers and edit blocks are never translated. |

Ways to choose the language, from highest to lowest precedence:

- **CLI:** `pedacito --lang es ...` (also accepted by `gui`, `config`, `how`, `models`, `profiles`, `update`).
- **Environment:** `PEDACITO_LANG=es` (alias `PEDACITO_LANGUAGE`).
- **Config:** `language = "es"` in your user or project config.
- **GUI:** the `EN | ES` switcher in the top bar; the choice is saved to `language`.
- **TUI:** `F3` toggles EN/ES, or type `/lang` followed by any code above (for example `/lang pt-br`).

## Local image generation (`image_profile`, `allow_image_gen`)

Image generation is an opt-in modality, not a chat model. A profile with
`modality = "image"` (set automatically when `models scan` or the GUI sees a
Lemonade Server `sd-cpp` recipe, a Stable Diffusion / Flux server, or an image
model id) is routed to `/images/generations` instead of the text tool loop.

```toml
[profiles.flux]
base_url = "http://127.0.0.1:8000/api/v1"
model = "SD-Turbo"
modality = "image"
image_default_steps = 4

[universal]
image_profile = "flux"       # empty = first image profile found
allow_image_gen = true       # expose the generate_image agent action
```

- `pedacito image PROMPT`, the TUI `/image` command and the GUI **Project ▾ →
  🎨 Generate image…** dialog all use `image_profile`. Files land in
  `.pedacito/images/` unless you pass `--out`; the path must stay inside the
  workspace.
- `allow_image_gen` only controls the agent's `generate_image` action. With it
  off, the GUI permission broker can still approve one call at a time. It is
  an execution switch, so a project's own `.pedacito.toml` cannot turn it on
  until you run `pedacito trust`.
- `image_default_size` and `image_default_steps` are the fallbacks for any
  request that names neither.
- `pedacito calibrate` on an image profile runs a single 512×512 readiness
  probe instead of the text probes; the GUI's **Probe image** button does the
  same. See the [Model guide](../MODEL_GUIDE.md#image-models-modality--image).

## Unified policy & capability sandbox (`permission_mode`, `approval_policy`, `policy_file`)

Every capability decision — `run`, `write`, `delete`, hooks, MCP, network, and
subagent inheritance — funnels through one policy engine (`pedacito/policy.py`).
Two keys set the default stance, and a per-project policy file can tighten it:

| Setting | Values | Default | Meaning |
|---|---|---|---|
| `permission_mode` | `"plan"` \| `"ask"` \| `"accept-edits"` \| `"workspace-write"` \| `"danger"` | `"ask"` | The five-mode capability matrix. `plan` is read-only (reads + read-only subagents only); `ask` prompts for every mutation/execution; `accept-edits` auto-approves workspace writes/edits but still asks to run; `workspace-write` adds sandboxed `run` and configured hooks/subagents; `danger` allows everything the deny rules, safe-path and budget guards still permit. |
| `approval_policy` | `"ask"` \| `"never"` \| `"auto-safe"` \| `"auto-classified"` | `"ask"` | How an `ask` verdict resolves: ask the human, refuse (unattended-safe), auto-approve known safe read-only/test commands (`pytest`, `ruff`, `git status`, `git diff`, or a trusted `[commands].allow`), or dual-layer auto mode (`auto-classified`): an input-layer injection probe plus a deterministic + optional fast-model output safety classifier. Any classifier ambiguity, timeout or error fails closed (block). |
| `sandbox_mode` | `"read-only"` \| `"workspace-write"` \| `"danger-full-access"` \| `"off"` | `"workspace-write"` | The OS sandbox strength, set independently of `approval_policy`, which only decides how a capability request is approved. A stricter `sandbox_mode` is never widened by an approval setting. Trust-gated. See [SECURITY.md](SECURITY.md#sandbox-mode-and-approval_policy-compose-independently). |
| `goal_max_iterations` | integer | `10` | Default max iterations for the continuous `pdc goal` / `/goal` loop. |
| `goal_max_minutes` | float | `30.0` | Default wall-clock minute cap for the continuous `pdc goal` / `/goal` loop. |
| `auto_classifier_model` | string | `""` | Optional fast model/profile for Layer-2 ambiguous-action classification in `auto-classified` mode (a profile name or a model id). Empty = no model classifier, so ambiguous actions fail closed. Trust-gated (an `EXEC_FIELDS` setting). |
| `policy_file` | a path | `.pedacito/policy.toml` | The trust-gated capability policy file. Its `[policy]`, `[paths]`, `[commands]`, `[network]`, `[mcp]` and `[budget]` rules apply only after `pedacito trust`; an untrusted file can never widen permissions. |
| `daemon_port` | integer | `0` | Loopback port for the optional background daemon; `0` lets the OS choose an ephemeral one. |
| `daemon_auto_start` | bool | false | Auto-start the background daemon for a run. An execution switch: a project config cannot turn it on until `pedacito trust`. |
| `subagent_max_parallel` | integer | `3` | Cap on subagents that may run in parallel. |
| `max_parallel_sessions` | integer | `3` | Cap (validated 1–16) on concurrent background sessions (`--background`) the loopback daemon runs at once; a submission over the cap is refused until one finishes or is cancelled. Trust-gated like `daemon_auto_start`. |
| `permission_relay_channels` | list of tables | `[]` | Webhook channels (`ntfy`, `pushover`, `slack`, `telegram`, `pwa`) that receive parked permission prompts from background/headless daemon sessions for remote approve/deny. Each entry is a table with `name`, `kind`, `url` and optional `token_env` / `secret_env` / `timeout_s`. A network/relay switch: a project config cannot point permission prompts at a host until `pedacito trust` (see the relay rules below). |
| `permission_relay_timeout_s` | float | `120.0` | Max seconds a background session waits for a remote approve/deny before failing closed (deny). Bounds both the relay prompt expiry and the permission broker's own timeout. |
| `remote_allow` | bool | false | Whether `pdc serve --host <addr>` may bind a non-loopback address for the secure remote workspace + mobile PWA. Off by default; enabling it (or passing `--allow-remote`) only takes effect with TLS configured (`--tls-cert`/`--tls-key` or `--tls-self-signed`), or an explicit `--insecure-lan-http`. An execution/network field: a project's own `.pedacito.toml` cannot enable it until `pedacito trust`. |
| `remote_token_ttl_s` | integer | `3600` | Lifetime, in seconds, of the HMAC-signed bearer token a paired remote device receives at `POST /api/remote/pair`. Capped at `86400` (24 h) regardless of config. |
| `remote_read_only` | bool | true | Remote/PWA sessions are read-only by default: they can inspect diffs, status and logs, and approve/deny permission prompts, but cannot write files or run shell commands unless `--remote-write` is passed. Trust-gated like `remote_allow`. |

The five modes are a strict lattice: `plan` ⊂ `ask` ⊂ `accept-edits` ⊂
`workspace-write` ⊂ `danger`, and a subagent can only ever *intersect* (never
widen) its parent's capabilities. `approval_policy = "never"` converts every
`ask` into a `deny`, so a background or headless run can never be upgraded
without a human. On Windows, `workspace-write`/`danger` command execution is a
**hard gate**: it runs under the built-in Job Object + restricted-token
(Low Integrity) sandbox, and `sandbox_strict` (or `approval_policy = "never"`
with `sandbox` on) refuses it outright when no OS sandbox is active.

A `.pedacito/policy.toml` looks like:

```toml
[policy]
permission_mode = "ask"               # plan | ask | accept-edits | workspace-write | danger
approval_policy = "ask"               # ask | never | auto-safe | auto-classified
subagent_inheritance = "narrow_only"  # narrow_only | inherit_readonly

[paths]
allow = ["src/**", "tests/**"]
deny = [".env*", "**/*.pem", "secrets/**"]

[commands]
allow = ["pytest *", "ruff *"]
deny = ["git push*", "rm -rf *", "curl *"]

[network]
allow_domains = ["127.0.0.1", "localhost"]
deny_domains = ["*"]

[mcp]
allow_servers = []
deny_servers = ["*"]

[budget]
max_cost_usd = 0.0
max_tokens = 0
max_steps = 0
```

## Safe mode (`safe_mode`, `--safe-mode`)

`safe_mode` is a runtime switch, not a config-file setting. Pass
`--safe-mode` before any command (`pdc --safe-mode ask ...`,
`pdc --safe-mode doctor --bundle ...`, `pdc --safe-mode recipe run ...`) to
run a read-only session: `permission_mode` is pinned to `"plan"`,
`allow_shell`, `allow_write`, `allow_mcp`, `enable_mcp`, `enable_web` and
`allow_fetch` are false, `hooks` is emptied, and `use_skills` and
`use_project_instructions` are off. The CLI prints a one-line notice and any
JSON it emits carries `"safe_mode": true`.

The value is never read from `<project>/.pedacito.toml` or from a
`PEDACITO_SAFE_MODE` environment variable. A file may mention `safe_mode` for
forward compatibility, but it is ignored; only the flag or an explicit
`config.apply_safe_mode(cfg)` call can set it. Nothing a project config or the
environment does can turn safe mode back off, and the loop re-applies the same
restrictions at every task boundary.

## Environment resolution

Pedacito resolves the project's environment without executing anything.
`resolve_environment` reads local markers (`.venv`, `uv.lock`,
`poetry.lock`, `Pipfile`, `conda-meta`, `tox.ini`/`.tox`,
`noxfile.py`/`.nox`, pnpm/yarn/bun lockfiles, `Cargo.toml`, `go.mod`) and
existing interpreters, then applies a fixed precedence: an existing project
interpreter first, an explicitly active `VIRTUAL_ENV`/`CONDA_PREFIX` next,
then package-manager metadata, then the ambient `PATH`. Ambiguity is reported
in `pedacito doctor`'s evidence line; the choice is still deterministic. On
Windows, `Scripts` is used instead of `bin` and `PATHEXT` executable
extensions are checked.

`test_command` remains authoritative: an explicit command is never rewritten.
Detected commands, `run_test`, `diagnose`, LSP servers and the `run`
launches receive the resolved bin directories prepended to `PATH` and the
usual scrubbed child environment (`scrub_env` / `env_passthrough` still
apply), so project tools win without leaking ambient secrets. An explicit
`test_command` may still say `python`; the child `PATH` keeps the project's
venv directories, but the command text is unchanged. `pedacito doctor` (the
documented alias of `pedacito config --doctor`) prints the resolved kind,
interpreter, `PATH` directories, package manager and evidence.

## Flaky tests and quarantine (`.pedacito/flakes.json`)

After an edit, a red test run goes back to the model only when a failing test is attributable to the change. A failing node such as `tests/test_x.py::test_y` that was not failing in the pre-edit baseline is rerun once, with the same runner and command. If the same assertion fails again, the failure is a real failure and is sent to repair. A passing rerun is recorded as a flake. A timeout, a collection error, a missing dependency or any other infrastructure stop is never rerun and never repaired.

Every outcome other than a real failure leaves the run red and unverified, and it is never reported as green. Each decision is recorded as a `test_category` event.

Only pytest's `path::node` id is rerun. Other runners (npm, `node --test`, cargo, go) have no node rerun in this version, so their new failures stop as unverified instead of being repaired. Pedacito does not invent their syntax.

To tolerate a known flaky test for a while, add an explicit, dated entry yourself:

```json
{
  "quarantine": [
    {"test_id": "tests/test_x.py::test_y", "reason": "tracked in issue 12", "expires": "2027-01-31"}
  ]
}
```

- `reason` and `expires` (`YYYY-MM-DD`) are required. An entry without a valid, unexpired date is ignored, with a warning in the run log.
- A quarantined failure is shown as a finding and as a `test_category` event. It is not rerun and not sent to repair. The run stays red.
- The file is read only from inside the project. A symlink or junction that leads outside is refused.
- The file only changes repair routing. It cannot enable a tool, a command or a permission.

## v0.6.0 settings

Version 0.6.0 adds the settings below. Their defaults keep existing behaviour: telemetry
export is off, screen-reader mode is off, and no external workspace roots are added.

### OpenTelemetry export (`otel_*`)

`otel_enabled`, `otel_endpoint`, `otel_headers_env` and `otel_include_prompts` control an
opt-in trace export over OTLP/HTTP JSON. The export is asynchronous and best-effort, and it
never stalls the agent loop.

- **Off by default.** `otel_enabled = false` until you turn it on. The four `otel_*` keys are
  execution settings: a project's `.pedacito.toml` cannot set them until you run
  `pedacito trust`.
- **No credentials in the URL.** `otel_endpoint` must be an `http://` or `https://` URL. A URL
  that carries a user name or password is refused.
- **Headers by variable name only.** `otel_headers_env` names an environment variable that holds
  comma-separated `key=value` headers. Store the variable name in the config, never the credential.
- **Prompt text off by default.** `otel_include_prompts = false` keeps prompt and response text
  out of the spans. Setting it to `true` includes that text, but every attribute is still
  scrubbed for secrets.

```toml
[universal]
otel_enabled = true
otel_endpoint = "http://127.0.0.1:4318/v1/traces"
otel_headers_env = "MY_OTLP_HEADERS"   # set MY_OTLP_HEADERS in your shell before starting Pedacito
```

### Screen-reader mode (`screen_reader_mode`)

With `screen_reader_mode = true` (default `false`), the TUI prints linear plain text with
`[STATUS]`, `[TOOL]`, `[DIFF]` and `[PERMISSION]` labels, and it draws no cursor movement, box
drawing or spinners. The TUI also enters this mode when either variable below is set to `1`,
`true`, `yes` or `on`:

- `ACCESSIBLE` or `PEDACITO_SCREEN_READER`. The TUI reads these two directly, so they do not
  touch the config.
- `PEDACITO_SCREEN_READER_MODE` sets the config key itself, through the usual `PEDACITO_<KEY>`
  override.

You can also start it with `pdc tui --screen-reader` or switch it with `/a11y`.

### Workspace roots (`workspace_roots`, `workspace_manifest`)

Monorepo members inside a project are discovered automatically. External repositories are added
explicitly, and the trust rule depends on where they are declared:

- **`workspace_roots`** is a list of paths, relative to the project or absolute. Put it in your
  **user config**. It is an execution setting, so a project's `.pedacito.toml` cannot add an
  out-of-tree directory.
- **Manifest roots** come from `.pedacito/workspace.toml`, or from the file named by
  `workspace_manifest`. They are read only when that manifest is trusted. An untrusted manifest
  adds no roots. `workspace_manifest` is an execution setting too.

```toml
# user config
[universal]
workspace_roots = ["/home/me/src/shared-lib"]
```

### Managed team policy

An administrator can install a machine-wide policy file. It is an administrator-controlled
upper bound, and Pedacito reads it but never writes it.

- **Location.** `managed_policy_path()` in `pedacito/team_policy.py` returns
  `%PROGRAMDATA%\pedacito\managed_policy.toml` on Windows and
  `/etc/pedacito/managed_policy.toml` elsewhere.
- **Override.** The `PEDACITO_MANAGED_POLICY` environment variable replaces that path. It is
  not a config key.
- **Limits.** A file over 1,000,000 bytes, a symlink, a reparse point or a malformed file is
  rejected, and mutating capabilities fail closed. A missing file means an empty policy.

### Interface languages (`language`)

`language` accepts `en`, `es`, `fr`, `de`, `pt-br`, `ja` and `zh`. It changes only the
interface (menus, messages and chrome), loaded from `pedacito/locales/<code>.json`. Full Markdown
documentation exists only in English and Spanish, so the other five languages are
interface-only. See [Language & localization](#language--localization-language-llm_reply_language)
for how the value is chosen.

## v0.8.0 settings

Version 0.8.0 adds fourteen settings. The defaults below are the built-in values,
and the allowed values are the only ones the loader accepts. Every key is listed
in the `pedacito config --reference` output and in the Settings GUI. Only
`whisper_cpp_bin` is trust-gated: it names an executable, so an untrusted
`.pedacito.toml` cannot set it until you run `pedacito trust`. The other thirteen
are local preferences.

### Compaction and context bands

| Key | Default | Allowed values | What it does |
|---|---|---|---|
| `short_context_compaction` | `true` | `true`, `false` | Default-on End-of-Conversation Compaction (EoCC). `false` reverts to legacy `fold_middle` compaction on window overflow only. |
| `compaction_regime` | `"eocc"` | `"eocc"`, `"sac"`, `"legacy"`, `"off"` | `eocc` writes a deterministic handoff brief. `sac` is the opt-in experimental Single-Action Compaction semantic state. `legacy` compacts on overflow only, and `off` disables compaction. |
| `eocc_ceiling_tokens` | `0` | `0` or a positive integer | Active-context ceiling for EoCC. `0` derives it from the size band in `pedacito/tiers.py`; an explicit value overrides it. |
| `eocc_trigger_tokens` | `0` | `0` or a positive integer | When EoCC fires. `0` derives it from the size band; an explicit value overrides it. |

The `messages[0:2]` prefix (system prompt and task map) is never rewritten, so the
KV prefix cache survives every EoCC reset. Security state (taint, approval policy,
permission mode and active constraints) is never placed in the handoff brief.

```toml
[universal]
short_context_compaction = true
compaction_regime = "eocc"
eocc_ceiling_tokens = 0      # 0 = automatic from the size band
eocc_trigger_tokens = 0      # 0 = automatic from the size band
```

### Voice and rate limits

| Key | Default | Allowed values | What it does |
|---|---|---|---|
| `voice_backend` | `"auto"` | `"auto"`, `"faster-whisper"`, `"whisper-cpp"`, `"off"` | Local speech-to-text backend. `auto` picks an installed backend. Audio never leaves the machine. Install the `pedacito[voice]` extra for faster-whisper. |
| `voice_model` | `"base"` | `"tiny"`, `"base"`, `"small"`, `"medium"` and other Whisper names | Local Whisper model used by the selected backend. |
| `whisper_cpp_bin` | `""` | path to a whisper.cpp executable, or empty | Explicit whisper.cpp executable. **Trust-gated (`EXEC_FIELDS`):** a project's own `.pedacito.toml` is ignored for this key until `pedacito trust`. Empty means "not configured". |
| `auto_resume_rate_limits` | `false` | `true`, `false` | Opt in to automatic continuation of a task paused by a hosted rate limit once the cooldown expires. Off keeps the task paused until you run it again. |

`whisper_cpp_bin` is the only v0.8.0 key that runs a program. Pedacito starts it
with an argument list and no shell, and it runs with the sanitized child
environment.

### Hosted cost and plans

| Key | Default | Allowed values | What it does |
|---|---|---|---|
| `cost_optimization` | `"auto"` | `"auto"`, `"aggressive"`, `"off"` | `auto` applies the cache-first routing ladder only when it is safe. `aggressive` also steps reasoning effort down under budget pressure. `off` disables every hosted saving. |
| `service_tier` | `"auto"` | `"auto"`, `"standard"`, `"flex"`, `"batch"` | Provider service-tier preference. `auto` lets the cost router choose `flex` or `batch` for latency-tolerant work; an explicit value pins it. |
| `provider_plan` | `""` | `""`, `"glm-coding-plan"`, `"flat-rate"` | Flat-rate plan marker. On a flat-rate plan the active model is never throttled or downgraded. Empty means pay per token. |
| `hosted_scratch_threshold_chars` | `6000` | positive integer | Hosted profiles spill verbose tool, test and grep output to `.pedacito/scratch/` above this many characters, instead of billing it as input tokens. Local profiles keep their larger default. |
| `role_max_tokens` | `{}` (empty) | a table of role name to integer, e.g. `{ scout = 1024, summarizer = 512, subagent = 2048 }` | Optional per-role `max_tokens` caps for call sites such as `scout`, `summarizer` and `subagent`. A cap only lowers a call's reply budget and never raises it. Empty means no extra cap. |

Local servers are never throttled by these settings.

### Unified chat

| Key | Default | Allowed values | What it does |
|---|---|---|---|
| `unified_chat_default_mode` | `"auto-route"` | `"auto-route"`, `"ask"`, `"task"`, `"auto"`, `"plan"` | Starting mode of the unified chat composer. `auto-route` lets the intent router choose per message; any other value pins the mode until you change it. |

## v0.9.0 settings

Version 0.9.0 adds seven settings. All of them are local preferences; none is
trust-gated. The defaults below are the built-in values, and every key appears in
`pedacito config --reference` and the Settings GUI.

### Persona Packs (`persona_pack`, `picard_mode`)

| Key | Default | Allowed values | What it does |
|---|---|---|---|
| `persona_pack` | `"default"` | `"default"`, `"the_captain"`, `"the_maverick"`, `"the_fixer"`, `"the_atelier"`, `"the_alchemist"`, or a user pack id under `~/.config/pedacito/personas/` | Stylistic, data-driven Persona Pack. Customizes GUI/TUI/CLI action labels, briefing/debrief headers, permission cues, and a razor-thin `<40`-token prompt nudge. Strictly stylistic: a pack can never change permissions, sandbox, `allow_shell`, `auto_route_allow_hosted`, or verification rules. |
| `picard_mode` | `false` | `true`, `false` | Backwards-compatible alias: `true` maps to `persona_pack = "the_captain"`. |

Pack ids are validated against `^[a-z0-9_-]{1,48}$`. User-authored packs load only
from `<user config>/personas/` — never from an untrusted repo `.pedacito/`
directory — and any field that tries to alter permissions or sandbox is stripped.
See [Personas](USAGE.md#personas).

### Named credentials (`credentials`, `api_key_ref`, `billing_mode`)

| Key | Default | Allowed values | What it does |
|---|---|---|---|
| `credentials` | `{}` | a user-only table `[credentials.<id>]` | Named provider credential slots. Each entry carries `provider`, `label`, `api_key_env` or `api_key_keyring`, and `billing_mode`. Stripped from project `.pedacito.toml` files, and the keyring value is read at call time (never copied into config). |
| `api_key_ref` | `""` | `""`, or `<provider>:<id>` such as `deepseek:coding_plan` / `deepseek:payg` | Selects which credential slot the active provider uses. Resolved into `api_key_env` / `api_key_keyring` and `billing_mode`, so multi-key PAYG/coding-plan rotation needs no config rewrite. |
| `billing_mode` | `"payg"` | `"payg"`, `"token_plan"`, `"coding_plan"`, `"free"` | Billing mode of the active credential. `payg` is metered USD spend; `coding_plan` is $0 marginal spend (flat-rate coding plan). Feeds the rate-limit scope and cost telemetry. |

### Auto micro-calibration and prefill budget (`auto_micro_calibrate`, `max_prefill_seconds`)

| Key | Default | Allowed values | What it does |
|---|---|---|---|
| `auto_micro_calibrate` | `true` | `true`, `false` | Run the fast Tier-0 micro-calibration probe (~5–10 s) the first time an uncalibrated local model is used, measuring prefill/decode speed, KV-cache geometry and tool/edit compatibility so the speed/prefill footer and budget math start honest. |
| `max_prefill_seconds` | `0.0` | `0.0` or a positive number | Target maximum prompt-prefill latency (seconds) for local models. Caps `flat_map_token_budget` and `max_gathered_chars` using the card's measured prefill tok/s. `0.0` disables the cap. |

### Execution mode (`execution_mode`, `edit_ratchet`)

| Key | Default | Allowed values | What it does |
|---|---|---|---|
| `execution_mode` | `auto` | `auto`, `two_phase`, `interleaved`, `direct`, `micro_step`, `deep_refactor` | Selects the task loop. `auto` uses deterministic offline signals (model tier/family, effective context, calibrated capability card, VRAM/RAM headroom, task complexity): constrained local 4B-9B / <=16K / low-edit-fidelity models choose `micro_step`; capable >=32K models on bounded tasks choose `direct`; capable >=64K models on complex multi-file refactors choose `deep_refactor`; otherwise `interleaved` when native tools are verified and `two_phase` as the safe default. Explicit modes always override `auto`. `direct` is a minimal read/edit/verify loop, `micro_step` a single-symbol/single-file plan/edit/static-check/verify ratchet, and `deep_refactor` a discovery/impact-map/staged-patchset/verification loop; all share the same PolicyEngine, sandbox, review and verification gates. |
| `edit_ratchet` | `true` | `true`, `false` | In `auto` mode, constrained local cases choose `micro_step` when true; false keeps the classic `two_phase` ladder for those cases. Explicit `execution_mode` always wins. |

Per-run overrides: `--loop {auto,two_phase,interleaved,direct,micro_step,deep_refactor}` on `ask`, `auto` and `goal` selects an explicit loop and prints the selected loop and rationale; an explicit `--execution-mode` still wins if both are given. In the TUI, `/loop [MODE]` (alias `/bucle`) shows the active loop and why it was selected, or pins a mode for the session.

## Optional CPU semantic router (`semantic_router_*`)

Unified chat picks a route (`ask`, `task`, `auto` or `plan`) and delegation picks a
specialist tag from deterministic keyword rules, with no model call. The optional
semantic router can sharpen both choices with a small static-embedding model
([model2vec](https://github.com/MinishLab/model2vec)) that runs on the CPU. It is
**off by default**, it never calls a model server, and it needs the optional extra:

```bash
pip install 'pedacito[router]'      # model2vec + numpy, CPU only
```

| Key | Default | Allowed values | What it does |
|---|---|---|---|
| `semantic_router_enabled` | `false` | `true`, `false` | Turns the semantic router on. Off keeps the heuristic routing exactly as it was. |
| `semantic_router_model` | `"minishlab/potion-multilingual-128M"` | `"minishlab/potion-multilingual-128M"` (bilingual EN/ES), `"minishlab/potion-base-8M"`, `"minishlab/blink-8M"` (English only). The short names `potion-base-8M` and `blink-8M` are also accepted. | The model2vec weights to load. The 8M models are smaller, for CPUs with little RAM. |
| `semantic_router_threshold` | `0.65` | a number from `0.0` to `1.0`; out-of-range values are clamped | Minimum confidence for a semantic verdict to win over the heuristic. Lower values route more prompts semantically and make more mistakes. |

```toml
[universal]
semantic_router_enabled = true
semantic_router_model = "minishlab/potion-multilingual-128M"
semantic_router_threshold = 0.65
```

How a prompt is routed:

- **Tier 1, deterministic (0 ms).** Explicit mode pins, empty prompts, questions and
  hypotheticals, explicit planning requests, and explicitly read-only wording always
  win. The semantic router is not consulted for them.
- **Tier 2, semantic (about 2 ms on CPU).** The model scores the prompt. A verdict
  below `semantic_router_threshold` is ignored.
- **Tier 3, heuristic fallback.** The existing heuristic decides when the feature is
  off, the package is missing, the weights are not in the local cache, or the
  answer is unsure.

The router only narrows toward read-only: a semantic `auto` without multi-step or
architecture intent is demoted, and the other safety floors still apply. Specialist
tags are advisory. A semantic verdict can nudge the tag score but never forces a
profile, and `auto_route_allow_hosted` still decides whether a hosted profile may be
picked.

The weights are read from the local Hugging Face cache only (`local_files_only`), so
routing never touches the network. If the weights are not cached yet, the router
falls back to the heuristic. The setup wizard offers to pre-cache them, with your
confirmation.

**Telemetry.** The TUI `/status` shows the router state, backend, model, threshold,
package status, and the last decision: route, specialty, confidence, CPU latency in
milliseconds and the fallback reason. Each prompt report records the same fields, and
the GUI Execution Trace shows them for the run. In the GUI, **Settings → All settings**
has the switch, the model picker and the threshold, and reports whether
`pedacito[router]` is installed.

## v0.9.3 settings

Version 0.9.3 adds five reversible kill-switches (all `false` by default so v0.9.2
behavior is preserved unless opted in). None is trust-gated; every key appears in
`pedacito config --reference` and the Settings GUI.

| Key | Default | Allowed values | What it does |
|---|---|---|---|
| `adaptive_execution` | `false` | `true`, `false` | Enable deterministic task-profile adaptive execution strategy selection (`WP-9310`). `false` keeps the v0.9.2 fixed strategy. |
| `retrieval_dep_links` | `false` | `true`, `false` | Enable dependency-link enrichment during repository retrieval (`WP-9311`). `false` keeps the v0.9.2 retrieval ranking. |
| `context_budget_v2` | `false` | `true`, `false` | Enable v2 dynamic context budget allocation (`WP-9311`). `false` keeps the v0.9.2 context budgeting. |
| `failure_recovery_v2` | `false` | `true`, `false` | Enable v2 structured failure recovery routing (`WP-9312`). `false` keeps the v0.9.2 repair and escalation paths. |
| `inference_headroom_v2` | `false` | `true`, `false` | Enable v2 local inference headroom tuning (`WP-9313`). `false` keeps the v0.9.2 inference settings. |

## Configuration reference

`pedacito config` lists every setting with its value and origin; `pedacito
config --reference` prints the annotated template. Key settings:

| Setting | Default | Meaning |
|---|---|---|
| `base_url` | `http://localhost:1234/v1` | Server address. |
| `model` | `google/gemma-3-27b` | Exact id/name the server reports. |
| `api_key` / `api_key_env` | `"lm-studio"` / `""` | For hosted APIs and secured servers. `api_key_env` stores the *name* of an environment variable holding the key, so the secret never lands in the config file. |
| `vram_gb` | `0` *(required for local)* | GPU VRAM; set in `[universal]`, overridable per profile. |
| `context_tokens` | `8192` | Server-side context window. With `auto_detect_context` on (the default) the server's reported window replaces it; set it explicitly when detection is wrong. |
| `auto_tune` | false | Opt in to hardware/probe-driven tuning of context, retrieval budgets and timeout. Off by default: nothing changes until it is true. See [Advanced system profiling and auto-tune](#advanced-system-profiling-and-auto-tune). |
| `profile_probe_on_load` | true | Schedule the background speed probe once per server+model after a successful explicit load. `false` = no probe thread starts after a load; `pdc profile --run` still works. |
| `load_cmd` / `unload_cmd` | `""` / `""` | Fallback argv for a runtime with no usable lifecycle endpoint. Scrubbed environment plus `PEDACITO_SERVER_NAME` / `PEDACITO_MODEL_PATH`. See [Server lifecycle commands](#server-lifecycle-commands). |
| `model_params_b` / `model_active_params_b` | 0 / 0 | Explicit parameter counts (billions) for the footprint estimate; active is the MoE experts used per token. 0 = discover, then fall back to name heuristics with lower confidence. |
| `model_layers` / `model_kv_heads` / `model_head_dim` | 0 / 0 / 0 | Explicit KV-cache geometry. Missing fields lower the estimate's `confidence` instead of being reported as measured. |
| `model_quant` / `model_arch` | `""` / `""` | Explicit weight quantization (`q4`, `Q4_K_M`, `q8`, `f16`, ...) and `dense`/`moe`. Empty = infer from server metadata, then the model id. |
| `small_context_tokens` / `max_whole_file_lines` | 16384 / 120 | A window at or below `small_context_tokens` counts as "small": the answer brief then demands chunked/anchored edits, and a whole-file rewrite of a file bigger than `max_whole_file_lines` is refused before it lands (unless the task explicitly asks to rewrite that file, is a creative/design task, or targets `.html`/`.htm`/`.css`/`.md` — see [Creative / design mode](USAGE.md#creative--design-mode)). `small_context_tokens = 0` turns the discipline off. |
| `k_cache_quant` / `v_cache_quant` | `""` | KV-cache quantization the runtime uses. |
| `json_mode` | `"schema"` | `"schema"` for local servers, `"object"` for hosted (auto-switched). |
| `enforce_json_schema` | true | Ask the engine to constrain gather steps with `response_format` json_schema (strict); servers that refuse are downgraded to json_object, then plain prompting, per model. |
| `enable_run_test_in_gather` | true | Let the gather loop run one scoped test check (pytest, Node/Vitest, Go, or Cargo, chosen from the target) to see live tracebacks. `false` makes each run ask the permission broker. |
| `frontend_contracts` | true | Before tests run, check local script/stylesheet links, literal DOM id lookups and changed JavaScript syntax. |
| `auto_heal_imports` | true | Before a static-gate finding reaches the model, insert the one import that provably resolves it (stdlib name, or a symbol exactly one local module exports), verified by the AST checker; ambiguous names are never guessed. |
| `collapse_repair_turns` | true | When a repair succeeds, drop the failed drafts from the conversation tail and keep a compact receipt, so the server's prompt-prefix cache is reused instead of re-prefilling the broken trajectory. |
| `micro_facts` / `max_micro_fact_tokens` | true / 150 | Record confirmed commands and repair lessons in `.pedacito/micro_facts.json` and inject them as hints; the token cap applies to the injected block. A lesson confirmed twice for one directory is promoted into an auto-managed path-scoped rule in `.pedacito/rules/auto_*.md` instead of sitting in every prompt. |
| `tier` | `""` | Budget preset: `tiny`/`small`/`medium`/`large`/`local-moe`/`hosted`; guessed from the model name when unset. |
| `max_steps` | 0 | Lookup limit per task; 0 = none. |
| `prefetch_targets` | 0 | Read up to this many task-named files/symbols through the normal tool path before the first lookup step (and once more after gather when a named target is still unread). Prefetch reads don't count toward `max_steps`. |
| `temperature` | 0.2 | Higher values make tool selection worse. A calibrated model card may replace this default; a value set on a profile, a `PEDACITO_*` variable or a CLI flag always wins. Local servers only: hosted APIs get no sampling keys by default (see [Hosted APIs keep their own sampling](#hosted-apis-keep-their-own-sampling)). |
| `temperature_answer` / `temperature_repair` | 0.3 / unset | Sampling temperature for the answer and for the repair re-asks, which copy SEARCH text character for character. The answer defaults to `0.3` — cool enough to copy exactly, warm enough to escape verbatim repetition loops (a greedy `0` froze weak local models); creative/design tasks run at ≥ 0.6. The repair re-asks are unset (they use `temperature`). Gather keeps `temperature`; `best_of` candidates run at the answer temperature + 0.4. |
| `send_temperature_to_hosted` | false | Send the configured `temperature` to hosted APIs anyway. The other sampling keys (`top_p`, `top_k`, `min_p`, `repeat_penalty`) stay omitted either way. |
| `hosted_temperature` | unset | Pin one temperature for hosted endpoints, globally or per profile (e.g. `1.0` for Claude); it wins over phase overrides and is the only sampling key sent. Unset: the provider's own default applies. Local servers ignore it. |
| `anthropic_native` | true | Route Anthropic's own API through the native `/v1/messages` transport (prompt caching, streaming usage, extended thinking, tools and images); `false` uses the OpenAI-compatible shim. |
| `gemini_native` | true | Route Google Gemini (`generativelanguage.googleapis.com` without `/openai`, or `provider = "gemini"`) through the native `/v1beta` `generateContent` transport (thought parts, inline images, function declarations, `thinkingConfig`, and `cachedContent`); `false` uses the OpenAI-compatible shim. |
| `openai_responses` | false | Opt-in OpenAI Responses API (`/v1/responses`) transport for reasoning models (`o3`/`o4`/`GPT-5`), preserving encrypted reasoning items and `previous_response_id` across tool loops; also enabled by `provider = "openai-responses"`. |
| `auto_refresh_model_catalog` | true | Controls quiet catalog refreshes and the offline posture: when true, reads the signed schema-v2 catalog snapshot (falling back to last-known-good and the bundled signed snapshot on invalid/expired data) and may quietly refresh the legacy `models.dev` cache (`model_catalog.json`, 24 h TTL) when probing or refreshing hosted providers, unless a signed v2 snapshot or revision pin protects the catalog; `false` keeps everything strictly offline. Lookups prefer explicit `price_*` overrides, then the provider's own `/models` metadata (tier 1), then the signed catalog / `models.dev` cache (tier 2), then the built-in price table (tier 3). `pedacito models refresh` forces the legacy models.dev refresh; `pedacito models update-catalog --status\|--check\|--preview\|--import FILE\|--pin REV\|--rollback` manages the signed v2 snapshot (`--offline` = zero network). |
| `api_key_keyring` | `""` | Optional OS keychain reference `<service>/<account>` (or `<account>`, defaulting service to `pedacito`) resolved lazily via `pedacito[keyring]`; alternative to `api_key = "keyring:<service>/<account>"`. |
| `backup` | true | Snapshot originals before writing. |
| `log_sessions` | true | Write a session record per task. |
| `record_trajectories` | false | Opt-in full-prompt trajectory export for SFT/GRPO dataset filtering: one JSON file per task under `.pedacito/trajectories/`, holding the real ChatML/OpenAI-shaped messages (system, user, assistant, tool calls and tool results) plus metadata (`verify_passed`, `harness_version`, `edit_format`, `model_id`, `provider`, `task_hash`, `started_at`, `elapsed_s`, token totals). Unlike `replay` it contains full prompts; every string is passed through `safety.redact` and the serialised file is re-scanned with `security.scan_text_for_secrets`, with a residual finding masked or the write refused. Local only, no network or telemetry. `pdc ask --save-trajectory` forces capture for one run in memory (live `sources` entry `--save-trajectory`) without writing the key. See [SECURITY.md — Trajectory export](SECURITY.md#trajectory-export). |
| `distill_max_cost_usd` | 5.0 | Maximum hosted-teacher spend for `pdc distill`; `--max-cost` overrides it for one invocation. |
| `train_backend` | `""` | Preferred optional `pdc train` backend (`unsloth`, `mlx`, `llama_factory` or `axolotl`); empty requires an explicit `--backend`. Optional extras are installed separately and never enter core dependencies. |
| `review` | false | Always use the review page. |
| `fuzzy_match` | false | Anchor near-miss search blocks approximately. |
| `edit_style` | unset | `quote` (default brief) or `anchor` (prefer `SYMBOL` + full definition, SEARCH only for small edits); unset lets the model card decide. Only used when `edit_mode = "legacy"`. |
| `edit_mode` | `"legacy"` | `legacy` (search/replace blocks, the default) or `structured` (one strict JSON object with `version`/`intents`/`edits`, locally validated and applied atomically). Unset (or an absent key) lets the model card decide from `pedacito calibrate`'s three-arm comparison; an explicit value always wins. |
| `creative_mode` | false | Creative/design (Builder) mode for EVERY task: designer persona, answer temperature ≥ 0.6 on local servers, an ≥ 8192-token reply budget, whole-file HTML/CSS rewrites. `--creative`, TUI `/creative on`, or the GUI's ✨ Creative toggle set it per run. See [Creative / design mode](USAGE.md#creative--design-mode). |
| `creative_auto` | true | Auto-detect design tasks (website/portfolio/redesign prompts, `.html`/`.css`/`.svg`/`.jsx`/`.tsx`/`.vue`/`.svelte` targets) when `creative_mode` is off. Both false = surgical edits everywhere (`/creative off`). |
| `critic_pass` | false | Opt-in bounded read-only Independent Critic pass (off by default): after a non-trivial task, one fresh-context reviewer turn audits the proposed diff against the stated requirements and test/lint evidence, attaches `critic_result`, and flags gaps without retrying. `--critic` enables it per run. |
| `critic_profile` | `""` | Optional `[profiles.*]` profile used for the critic pass; empty reuses the worker model (or the configured `roles.critic` / `roles.reviewer` profile). |
| `creative_temperature_delta` | unset | Extra temperature added to the answer baseline in Creative/design mode (relative sway, not a static floor). Unset = automatic by tier (`+0.20` tiny/small, `+0.30` otherwise); an explicit float in `0.0`–`0.8` overrides it. Capped at `0.95` (`1.0` for an explicit delta) and never below the baseline, so a calibrated `0.6` Gemma becomes `0.9` while a `0.2` tiny model nudges to `0.4`. |
| `post_edit_check` | true | After applied edits, feed back only NEW linter/syntax findings on the changed files. |
| `auto_allowlist` | false | Restrict `auto` task writes to files the title names or the lookup read (new files always allowed). |
| `allow_write` | false | Whole-file write/append/move/delete during gathering. From a project's own config: ignored until `pedacito trust`. |
| `allow_shell` | false | `run` and `diagnose`. From a project's own config: ignored until `pedacito trust`. |
| `allow_serve` / `serve_wait` | false / 3.0 | Background dev servers (`serve` action, `pedacito serve`); seconds to wait for a printed URL. A server that prints one later still gets it recorded, on the next `procs`/`logs` look. |
| `allow_lsp` / `lsp_servers` / `lsp_timeout` | false / `{}` / 10 | Exact definition/references/hover/diagnostics via a language server; per-extension commands override PATH detection. |
| `lsp_diagnostics_gate` | false | Opt-in diagnostics gate for symbol edits; needs `allow_lsp` too. Compares the server's diagnostics before and after the edit within one 2.9 s budget and sends only NEW findings on changed lines to repair. A server that cannot prove freshness, a timeout or a missing server is reported as unverified, never as green. In `EXEC_FIELDS`: a project file cannot turn it on without `pedacito trust`. |
| `api_oracle_exec` | false | Opt-in execution enrichment for the read-only `api` gather action: `go doc`, `cargo metadata --offline --no-deps`, or the resolved interpreter's `inspect`. It also requires `allow_shell` and an allowing policy. Static `.pyi`/`.py`/`.d.ts` indexing never imports package code, runs a script or uses the network. From a project's own config: ignored until `pedacito trust`. |
| `allow_screenshots` / `allow_browser` | false | Screen and headless-browser capture. From a project's own config: ignored until `pedacito trust`. |
| `vision_model` | `""` | Multimodal model used to describe captures. |
| `modality` | `""` | What kind of model a profile serves: `""` (auto-detect from the model id and server metadata), `"text"`, `"image"`, `"audio"` or `"embedding"`. Only `"image"` opens the [local image generation](#local-image-generation-image_profile-allow_image_gen) path. |
| `image_profile` | `""` | The `[profiles.*]` entry that serves `/images/generations`. Empty = use the first image-model profile found. |
| `allow_image_gen` | false | Expose the opt-in `generate_image` agent action. From a project's own config: ignored until `pedacito trust`. |
| `image_default_size` | `"1024x1024"` | `size` sent to `/images/generations` when the caller passes none. |
| `image_default_steps` | 0 | Diffusion steps sent when the caller passes none (0 = the server's own default). |
| `semantic_search` | false | Embeddings fallback for `grep`. |
| `circuit_breaker` / `circuit_failures` / `circuit_cooldown` | true / 4 / 60 | Fail fast after repeated transport/server failures; rate limits, context overflows and 4xx errors do not trip it. |
| `allow_diff` | true | Read-only `diff` action. |
| `disable_thinking` | false | Ask for non-thinking mode using the model family's switch; output blocks are stripped regardless. |
| `thinking_level` | `"default"` | Unified thinking control: `default`, `off`, `on`, `low`, `medium`, `high`, or `xhigh` (`minimal` → `low`, `max` → `xhigh`, `none` → `off`). Filtered by the model's `ThinkingSpec` and clamped to `max_thinking_level`. |
| `max_thinking_level` | `"high"` | Strict ceiling (`off`, `on`, `low`, `medium`, `high`, `xhigh`) applied to `thinking_level` across config, CLI (`--think`, `profile:level`), TUI (`/think`), GUI topbar dropdown, and orchestrator overrides. |
| `allow_orchestrator_thinking_override` | true | Allow the orchestrator/router and user natural-language thinking directives to adjust `thinking_level` per task or work package (always clamped to `max_thinking_level`). |
| `default_profile` | `""` | Profile used when `--profile` isn't given. |
| `default_persona` | `""` | Persona applied to `ask`/`chat` (and workflow nodes with no persona) when `--persona` isn't given: a name from `.pedacito/agents/NAME.md`, the user agents directory, or a bundled persona (`planner`, `builder`, `reviewer`, `tester`, `documenter`, `creator`). A persona can only narrow permissions, tools and budgets. |
| `scout_profile` | `""` | Profile whose client runs gather's lookup steps while the active (architect) profile plans and edits; empty = no scout. |
| `specialties` | `()` | What this profile's model is good at, e.g. `["coding", "testing_qa"]`; empty = the model card detects them (name heuristics + architecture library + six micro-probes). An explicit list always beats the card. See [Specialist auto-routing](ARCHITECTURE.md#specialist-auto-routing). |
| `auto_route_specialties` | false | Route each task to the best-matching specialist profile at task boundaries (clean VRAM handoff on one local server); `--auto-delegate` / `--no-auto-delegate` flip it per run (`--auto-route` / `--no-auto-route` are compatibility aliases). Chat-mode routing (`unified_chat_default_mode`) is a separate setting. |
| `prompt_profile` | `"standard"` | `standard` (the full pack / schema / skill catalog) or `lean` (a ~1.4k-token imperative system prompt and a 4-tool core — read/write/run/done in two-phase, read/edit/write/run/finish interleaved — with zero skill catalog, auto-injected skills, or web/browser/MCP/LSP boilerplate). `standard` is byte-identical to the behavior before this setting existed. |
| `prompt_pack` | `""` | `tiny` / `small` / `full` instruction density; empty = model card, then tier. |
| `answer_mode` | `""` | `rebuild` / `continue` / `auto`; empty = model card, then `auto` (hosted) or `rebuild` (local). |
| `compaction` | `"deterministic"` | How folded lookups are summarised: `deterministic`, `model`, or `off` (legacy per-turn clipping). |
| `idle_compact_seconds` | `0` | Wall-clock seconds of idle before an interactive session compacts its stored conversation into a STATE digest (preserving the byte-identical `messages[0:2]` KV prefix). `0` = disabled. |
| `context_compaction_ratio` | `0.78` | Fraction of the context window at which unified conversation compaction is triggered; valid range is greater than 0 and at most 1. |
| `max_read_batch_workers` | `4` | Bounded worker count for contiguous read-only interleaved tool batches; clamped to `1..8`. Mutating tools remain serial. |
| `rank_map` | true | Rank the map for the task when it doesn't all fit. |
| `repo_brief` / `max_brief_tokens` | true / 500 | Deterministic orientation block above the map. |
| `verify_answer` | `"deterministic"` | `off` / `deterministic` / `full`: check edits before writing them. |
| `best_of` | 1 | Sample N candidate edit replies and keep the best-scoring one. |
| `verify_tests` / `test_command` | false / `""` | Run impacted tests after applied edits (needs `allow_shell`); `test_command` is the runner detection override. |
| `shadow_tests` | false | Opt-in isolated shadow tests (§3.7): run the test command inside an independent `VirtualWorkspace` copy with a private HOME/TMP, copied (never linked) dependency material, separately allocated loopback ports, a scrubbed environment and the OS sandbox. Port selection is not a network namespace and Windows cannot promise network isolation; where the requested isolation cannot be enforced the run reports `unavailable` and refuses unattended execution. Runs commands, so it is an `EXEC_FIELDS` setting (trust-gated). |
| `auto_verify` | `""` | Command string run after each Auto task; a failure feeds its output back for repair. Empty = off; never a bool. The TUI `/verify on` and GUI **Post-edit verify** detect and fill it. `pdc ask --verify-cmd "..."` overrides it for one run, in memory (see [USAGE.md](USAGE.md#headless-and-automation)). |
| `auto_verify_final` | false | Run `auto_verify` once after the plan's last unchecked task instead of after every task (useful when the whole suite cannot pass mid-plan). |
| `auto_repair_rounds` / `auto_verify_rounds` | 2 / 2 | Repair rounds per failing per-task check; runtime-verification rounds after an `auto --apply` run. |
| `static_gate` / `static_gate_timeout` | true / 3.0 | Changed Python files get a ruff-or-AST static check (new errors only) before any test subprocess; seconds allowed for one ruff run. |
| `lang_gates` | true | Non-Python deterministic gates (WP-5105): when TS/JS/Rust/Go files change, run the project's own installed checkers — `tsc --noEmit --incremental` plus `biome`/`eslint` (TS/JS), `cargo check --message-format=json` (Rust), package-scoped `go vet` (Go) — and feed only NEW diagnostics (diffed against a pre-edit baseline) into repair. Read-only checkers that reuse the existing toolchain detection; a missing tool is reported unavailable, never a crash or a failed green Python run. |
| `auto_green_ratchet` / `auto_keep_checkpoints` | true / 25 | Snapshot each Auto step and roll a step that still fails after repair back to the last verified-green workspace; verified-green snapshots kept per project. |
| `interface_lock` | true | Inject public signatures into Auto tasks and gate each edit on local import existence and call arity. |
| `verify_dom` / `dom_entry` / `dom_timeout` | false / `""` / 45 | Headless DOM smoke check after applied web edits (needs `allow_shell` and the optional Playwright install): load the entry page in headless Chromium, prove the module graph mounts, and diff the mounted surface against a pre-edit snapshot. `dom_entry` overrides the detected entry HTML; `dom_timeout` caps one page load in seconds. `ask --verify-dom` flips it per run; `pedacito domcheck` runs it on demand. |
| `auto_smoke` / `auto_smoke_timeout` | true / 20 | After an `auto --apply` run, exercise the project once (the `--verify` command and/or a boot of its Python entry points) and feed a failure back for repair. `verify: passed` proves the project BOOTS -- it is not the test suite; end plans with a run-the-tests task or pass `--verify`. |
| `use_memory` / `use_skills` | true | Push memory, rules, and the skills catalog. |
| `allow_git` / `git_context` | true | Read-only `git` action; branch/dirty/recent-commits preamble. |
| `allow_subagents` | false | The `task` action (read-only helper with a fresh window). |
| `fork_subagents` | true | Read-only fork-subagents (`task` / `explore` children) enabled by default; `safe_mode` forces it `false`. |
| `session_worktree_per_branch` | false | Automatically create a git worktree when `/fork` creates a session branch. |
| `allow_fetch` / `fetch_allowed_hosts` | false / `[]` | The `fetch` action and the hosts it may read. |
| `roles` | `{}` | Per-job profiles: `planner`, `verifier`, `summarizer`, `repair`, `escalate`, `fallback`. |
| `proactive_escalation` | false | Opt-in (v0.3.3) two-path router that runs once per task. A zero-token structural gate (import fan-out, files touched, module boundaries, open-ended architecture words) sends a hard task straight to the `escalate` role; a boundary-fewshot Scout classifier keeps well-defined single-file tasks local. Needs `roles.escalate`; `false` leaves reactive escalation unchanged. |
| `auto_escalate` / `escalation_zero_edit_runs` | true / 3 | Widen the `escalate` retry beyond "no edit landed": a semantic repair failure, two no-progress leases, or this many consecutive zero-edit runs on one profile earn one retry even when edits applied. Every reason emits an `escalation_suggested` event even without a configured role; 0 disables the zero-edit statistic. |
| `hooks` / `hook_timeout` | `{}` / 10 | Your commands at events, each capped at this many seconds (see [Hooks](#hooks); project-level hooks need `pedacito trust`). |
| `scrub_env` / `env_passthrough` | true / `[]` | Minimal environment for model-chosen commands. |
| `protected_paths` / `shell_deny` | `[]` | Paths the model may not write; command patterns `run` refuses. |
| `wrap_observations` / `redact_secrets` | true | Fence untrusted output; mask secrets in logs and sessions. |
| `max_total_tokens` / `max_cost` | 0 | Stop before the next call once spent (0 = no limit). |
| `daily_max_cost` | 0 | Daily USD spend cap across today's runs: the billing ledger refuses billable calls once today's committed spend (UTC calendar day) reaches this amount, independently of the task-scoped `max_cost` cap. A positive `daily_max_cost` also switches the budget mode to strict. 0 = no daily limit. |
| `price_input_per_mtok` / `price_output_per_mtok` / `price_cached_per_mtok` / `price_cache_write_per_mtok` / `price_reasoning_per_mtok` / `price_cache_storage_per_mtok_hour` | 0 | USD per million tokens, for cost reporting; the write price covers explicit-cache creation tokens, `price_reasoning_per_mtok` is the optional reasoning-token rate, and `price_cache_storage_per_mtok_hour` is the optional cache-storage hourly rate (explicit 0.0 is a binding $0 storage quote). |
| `strict_cost_budget` | false | Enforce `max_cost` strictly: reserve a conservative maximum from known pricing/output bound before each billable call and refuse unknown pricing, unknown usage after a call, or unbounded output. Default false keeps the legacy estimate-only `max_cost`. Billed-provider corrections beyond reported usage are outside the local guarantee. `max_cost` is **task-scoped**: one durable task root/ledger owns the cap, so a stale-state retry in the same session/root reuses that authoritative ledger and refreshes actual spend instead of getting a fresh budget; a new session/task root gets a new task budget (session totals aggregate those task roots). A hard **$2.00 per-call liability safety ceiling** (`MAX_LIABILITY_RESERVATION_USD`) bounds one call's worst-case reservation and is **not raised by `--max-cost`**; the refusal names the $2 ceiling explicitly so it is never silent. Snapshots, receipts and session metadata expose `effective_limits` (`scope: "task"`, `max_cost_usd`, `per_call_liability_bound_usd`, `hard_liability_ceiling_usd`). |
| `prompt_cache` / `prompt_cache_ttl` / `prompt_cache_key` | `auto` / `5m` / `""` | Hosted prompt caching (see [Hosted prompt caching](#hosted-prompt-caching)): `auto` lets the provider table decide, `implicit`/`explicit`/`off` override it, `prompt_cache_key = "auto"` derives a stable cache-affinity key. |
| `enable_prompt_cache` / `enable_prompt_lookup` / `prompt_lookup_num_tokens` | true / false / 10 | Local server acceleration (see [Local inference acceleration](#local-inference-acceleration)): send `cache_prompt` and/or `prompt_lookup_num_tokens` to self-hosted endpoints only; a 400/422 refusal strips the key and is remembered per server+model. |
| `kv_cache_persist` | false | Opt-in persistent prefix KV cache (see [Persistent prefix KV cache and speculative decoding](#persistent-prefix-kv-cache-and-speculative-decoding)): save/restore a llama.cpp slot cache across restarts. (`draft_model` / `draft_profile` / `prefix_affinity_routing` were retired in v0.8.1.) |
| `enable_mcp` / `mcp_servers` | true / `{}` | The named-server MCP bridge (see [Named MCP servers](#named-mcp-servers)): `[mcp_servers.<name>]` tables with `command`/`args`/`url`/`env`/`enabled`/`trusted`; the legacy `mcp_servers = ["cmd", ...]` list keeps feeding the `mcp` action. Servers defined by an untrusted project's `.pedacito.toml` are ignored. |
| `stuck_recovery` | true | One targeted recovery prompt before gather gives up. |
| `use_model_card` | true | Let `pedacito calibrate`'s card fill unset settings. |
| `show_telemetry` | true | One-line telemetry ribbon on stderr after each task (context bar, turn tokens, speed, cache hit); never shown in `--jsonl` / rpc modes. See [Live telemetry](USAGE.md#live-telemetry). |
| `check_for_updates` | true | Quiet PyPI release check at startup: one anonymous GET (2 s timeout, cached 24 h beside the user config), a dismissible GUI banner with streamed upgrade + Restart, `pedacito update [--run]`, TUI `/update`. `false` = zero network calls and zero upgrade subprocesses everywhere. See [Upgrading](INSTALLATION.md#upgrading). |
| `update_channel` | `"stable"` | Which PyPI releases count as "latest": `"stable"` ignores pre/dev/rc/alpha/beta tags; `"any"` includes them. `PEDACITO_UPDATE_CHANNEL` overrides it like any other setting. See [Upgrading](INSTALLATION.md#upgrading). |
| `show_update_reminder` | true | Show a concise 1-line active-development reminder on interactive TUI/chat exit (never in `--headless`, `--json`, `rpc`, `acp` or non-TTY pipes) and a subtle dismissible notice in the GUI reminding you to run `pedacito update` regularly. `false` opts out. |
| `persona_pack` | `"default"` | Stylistic Persona Pack (`"default"`, `"the_captain"`, `"the_maverick"`, `"the_fixer"`, `"the_atelier"`, `"the_alchemist"`, or a user pack id under `~/.config/pedacito/personas/`). Customizes GUI/TUI action labels, briefings, debriefs, and a concise `<40`-token prompt tone without altering permissions, sandboxing, or verification; TUI `/persona [id\|list\|default]` and `--persona-pack` set it live. |
| `picard_mode` | false | Backwards-compatible alias for `persona_pack = "the_captain"` (TUI `/picard [on\|off]` maps to `/persona the_captain` / `/persona default`). |
| `screen_reader_mode` | false | Screen-reader TUI: linear plain-text output with `[STATUS]`, `[TOOL]`, `[DIFF]` and `[PERMISSION]` lines, no full-screen frame, no cursor movement, box drawing or spinners; `NO_COLOR` is honored. Also enabled by `ACCESSIBLE=1` or `PEDACITO_SCREEN_READER=1`, by `pdc tui --screen-reader`, and toggled in the TUI with `/a11y [on\|off\|status]`. |
| `log_events` / `keep_events` | true / 20 | Local JSONL telemetry under `.pedacito/events/`. |
| `otel_enabled` | false | Opt in to asynchronous, scrubbed OTLP/HTTP trace export. Off by default; a project config can enable this network sink only after `pedacito trust`. |
| `otel_endpoint` | `""` | OTLP/HTTP traces collector URL, for example `http://127.0.0.1:4318/v1/traces`. Only HTTP(S) URLs without embedded credentials are accepted. |
| `otel_headers_env` | `""` | Name of an environment variable containing comma-separated OTLP headers (`key=value`). Store the variable name here, never the credential value. |
| `otel_include_prompts` | false | Include prompt/response content in exported spans only when explicitly enabled. All attributes remain secret-scrubbed; default false never exports prompt text. |
| `summary_workers` / `refresh_summaries` | 0 / 12 | Concurrent summaries (0 = auto: hosted 4, local 1); units re-summarised after a task. |
| `summary_batch` | 1 | Short units summarised N per request while indexing (fewer round-trips; unparsed lines fall back to single requests). |
| `max_observation_tokens` | 0 | Ceiling on one non-read observation, in tokens (0 = auto: a quarter of the window, 300-2200). An observation over the ceiling (run, run_test, grep, diff, fetch, diagnose, serve) is spilled to `.pedacito/scratch/*.log` (v0.3.3) and the model gets a head, a tail and the file name to `read` or `grep` on demand. |
| `plan_threshold` / `max_replans` | 0 / 1 | Auto-plan tasks naming this many files or requirements; tasks naming 5+ files auto-plan even at 0 unless this is set explicitly (`--plan` forces one task, `--no-plan` opts out); planner revisions after a failed step. |
| `allow_steering` | true | Deliver lines typed mid-task to the model in `chat`. |
| `tool_mode` | `grammar` | `native` sends lookup steps through the model's tool-call channel; `plain` (v0.3.3) sends them as short plain words (`read app.py 1 40`), which suits small models that stumble on JSON; `calibrate` A/B-tests the formats and keeps the one that scores better. Valid values: `grammar`, `native`, `plain`. |
| `execution_mode` | `auto` | The task loop: `auto` (the default) deterministically picks `micro_step` (single-file ratchet), `direct` (minimal read/edit/verify), `deep_refactor` (discovery/impact-map/staged patchset), `interleaved` (one agentic read/edit/test conversation) or `two_phase` (gather then answer) from measured model, context and task signals. Pin any loop to override the choice. `--execution-mode` or `--loop` overrides it per run (ask/auto/goal; an explicit `--execution-mode` wins when both are passed); the TUI's `/loop` (alias `/bucle`) shows the selected loop and rationale, `/mode` and GUI `/api/run` switch it live. |
| `step_reasoning_first` | true | `true` puts `reasoning` before the action in each lookup step (the model says what it needs, then picks); unset lets the model card decide. `calibrate` measures both orders with the same adopt-only-if-0.1-better rule as `tool_mode`. |
| `fewshot_steps` | `None` (unset) | `true` shows three worked steps from your project (grep a symbol, read it, done) once in the first user turn, even under grammar or native tool calls; unset lets the model card decide. About 70 extra prompt tokens on every lookup call (the server caches them after the first, but a prompt-token count such as `eval`'s still includes them on each call). `calibrate` adopts it only if it picks the right action 0.1 more often with no loss of well-formed steps. |
| `edit_plan_brief` | true | The edit brief asks for 1-3 plan lines before the blocks (file, lines or symbol, why) and no other text between or inside blocks. A prompt override (`edit_format.md`, `answer.md`) bypasses it. |
| `sandbox_mode` | `"workspace-write"` | Allowed values: `"read-only"`, `"workspace-write"`, `"danger-full-access"`, `"off"`. How far the OS sandbox confines `run` and test commands: read-only (project read-only, private temp writable), workspace-write (project and temp writable), danger-full-access (no filesystem confinement), or off (same as `sandbox = false`). Independent of `approval_policy`. Trust-gated (an `EXEC_FIELDS` setting). Safe mode forces `read-only`. |
| `sandbox` / `sandbox_network` | true / false | OS sandbox for `run` and test commands; allow network inside it. |
| `sandbox_writable` / `sandbox_strict` | `[]` / false | Extra writable dirs; refuse to run when no sandbox can be applied. |
| `atomic_edits` | false (auto for local small tiers) | Staged all-or-nothing multi-file apply: every file is validated and its preimage snapshotted to a durable WAL before the first write; a write failure rolls back the whole batch and a crash mid-commit is recovered on the next run. An explicit `true`/`false` always wins; left unset it turns itself on only for a local endpoint whose tier is tiny/small/medium. |

Every remaining public setting is listed below, grouped by subsystem, with its real default.
`pedacito config --reference` prints the same keys as an annotated template.

<details>
<summary>Complete advanced settings reference (Connection, budgets & profile selectors)</summary>

| Setting | Default | Meaning |
|---|---|---|
| `timeout` | `600.0` | Seconds to wait for one request before failing. |
| `progress_timeout` | `120.0` | Seconds without response or streamed-token progress before the client aborts a stalled request as non-retryable. `0` disables the watchdog; `timeout` still caps one request. |
| `max_concurrency` | `0` | Concurrent requests this endpoint can serve. |
| `max_consecutive_failures` | `3` | Stop a batch after this many failures in a row. |
| `max_tokens_summary` | `220` | Output-token budget for one indexing summary call. |
| `max_tokens_step` | `700` | One tool call plus a short note; the schema puts the action first so a truncated reply loses only the explanation. |
| `max_tokens_answer` | `3000` | Output-token budget for the answer phase. |
| `max_total_model_calls` | `600` | Action-independent global safety bounds that still apply when `max_steps = 0` removes the lookup cap: a hard ceiling on total LLM invocations per task, paired with `max_no_progress_steps` for consecutive gather steps that show no progress (add no new unread line span to the read ledger and resolve no new symbol). Either ceiling ends gather cleanly with a harness note; `0` = off. |
| `max_no_progress_steps` | `4` | Consecutive gather steps that add no new code or symbol before gather ends cleanly. |
| `max_task_completion_tokens` | `250000` | Task-level budget guard (BUG-218): ceilings on ONE task's total completion tokens and wall-clock seconds, gather + answer + repair together. |
| `max_task_seconds` | `5400` | Wall-clock ceiling for one task; 0 disables it. |
| `max_output_tokens` | `0` | Per-message OUTPUT ceiling the provider honours (hosted APIs cap one reply far below their context window, e.g. ~8k tokens). |
| `reserve_tokens` | `2048` | Tokens held back from context_tokens for the reply itself; auto_fit lowers it when the window is too small. |
| `request_max_tokens_cap` | `32768` | max_tokens sent on generation calls; auto_fit clamps it to the window. |
| `max_tokens_plan` | `2000` | Budgets for the two scaffold calls with no existing answer budget. |
| `max_tokens_build` | `8000` | Output-token budget for the scaffold build call. |
| `stream_usage` | `true` | Ask the server to report usage on streamed replies too (OpenAI `stream_options.include_usage`); without it the answer phase's token, cost, and cache-hit numbers are unknown. |
| `language` | `"en"` | Interface language: "en", "es", "fr", "de", "pt-br", "ja" or "zh". |
| `llm_reply_language` | `"match_ui"` | What language the model writes its prose explanations in. |
| `benchmarks_dir` | `""` | Parent folder for the built-in model benchmark projects. |
| `profiles` | `{}` | Named model profiles (`[profiles.NAME]` tables); managed by the Profiles tab and `pedacito models`. |
| `active_profile` | `''` | Name of the profile selected for this run (set by `--profile` / `default_profile`). |
| `active_tier` | `''` | Budget tier resolved for this run (from `tier` or the model name). |
| `model_size_bytes` | `0` | Model weight size reported by the server, used by the footprint estimate; 0 when unknown. |
| `provider` | `""` | Runtime or provider label for this server (`lemonade`, `llama-server`, `strata`, `avalon`, `local-moe`, `lmstudio`, `ollama`, ...). It selects the server-control endpoints and the execution profile. Empty = detect from the profile name and endpoint. |
| `auto_evict_servers` | `true` | Before a run on one local server, unload the models resident on the other local servers. Each server is probed with a 1.5 s timeout. |
| `load_wait_seconds` | `240` | Seconds to wait while a server loads a model (unload and read from disk). |
| `kv_cache_bytes_per_token` | `0` | Measured KV-cache bytes per token. `0` = estimate from the model size. A non-zero value bypasses both the size proxy and the quantization adjustment. |
| `auto_fit` | `true` | Fit every token budget to the real context window before each run: shrink oversized budgets and grow them when there is room. |
| `auto_detect_context` | `true` | Probe the server for its configured context length and use it in place of `context_tokens`, unless you set that key explicitly. `false` trusts your file verbatim. |
| `auto_clamp_context` | `false` | Opt-in: when an explicit `context_tokens` pin exceeds what the local VRAM estimate can hold by more than 2x, lower the effective window for this run only. `config.toml` is never rewritten, so the pin is not lost. |
| `sampler` | `{}` | Extra sampler parameters (`top_k`, `min_p`, `repeat_penalty`, `seed`, `stop`, ...) merged verbatim into every `/chat/completions` body. `model`, `messages` and `stream` cannot be overridden. |
| `thinking_suffix` | `""` | Soft switch appended to the last message, such as `/no_think`. Empty = automatic (`/no_think` for Qwen3 and SmolLM3 only). |
| `reasoning_effort` | `"default"` | `default` sends no field. `off`, `minimal`, `low`, `medium`, `high` and `max` are forwarded as `reasoning_effort` on models that expose it; the effective level never exceeds `max_effort_level`. |
| `max_effort_level` | `"high"` | Strict ceiling (`off`, `minimal`, `low`, `medium`, `high`, `max`) applied to CLI `--effort`, inline `model:effort` and UI effort requests. A higher request is clamped down to it. |
| `gui_theme` | `"slate"` | Colour scheme of `pedacito gui`. Unknown names fall back to the built-in default. See [Color schemes](#color-schemes). |
| `gui_high_contrast` | `false` | WCAG AAA high contrast (text 7:1, borders 3:1) for the active theme in the GUI and the TUI. See [Color schemes](#color-schemes). |

</details>

<details>
<summary>Complete advanced settings reference (Enterprise providers, proxies &amp; headless credentials)</summary>

Native Azure OpenAI, Amazon Bedrock and Google Vertex AI transports stay strictly opt-in under **Advanced / Enterprise Providers** (`provider = "azure-openai" | "aws-bedrock" | "google-vertex"`). Enterprise pricing resolves only from explicit enterprise/regional configuration or an explicitly verified catalog entry; when unset, pricing is unknown and strict managed ceilings (`strict_cost_budget`, `max_cost`, `daily_max_cost`) refuse the call before egress. Direct-provider discounts and model-catalog prices are never copied into an enterprise quote. TLS verification is always fail-closed: `ca_bundle_path` must point to an existing readable PEM bundle, and certificate verification can never be disabled. Credentials are stored host-side and sent to sandboxed tools only as opaque surrogate handles; encrypted headless storage is AES-256-GCM in a `0600` file and fails closed on corruption, unreadable/unwritable paths, or missing key material with zero plaintext fallback.

| Setting | Default | Meaning |
|---|---|---|
| `azure_openai_resource` | `""` | Azure OpenAI resource name (or full endpoint URL); maps to `https://<resource>.openai.azure.com/openai/deployments/<deployment>/...`. |
| `azure_openai_deployment` | `""` | Azure OpenAI deployment name used in the deployment path; falls back to the model id when unset. |
| `azure_openai_api_version` | `"2024-10-21"` | `api-version` query parameter sent with Azure OpenAI requests. |
| `azure_openai_auth_mode` | `"api-key"` | `api-key` / `key` sends the `api-key` header; `aad` / `bearer` / `entra` sends `Authorization: Bearer <token>`. |
| `azure_openai_endpoint` | `""` | Explicit Azure OpenAI endpoint override (custom gateway or offline loopback mock) instead of resource mapping. |
| `aws_bedrock_region` | `""` | AWS region for the regional `bedrock-runtime.<region>.amazonaws.com` endpoint (defaults to `us-east-1` when unset). |
| `aws_bedrock_endpoint` | `""` | Explicit Amazon Bedrock endpoint override (custom gateway or offline loopback mock). |
| `aws_bedrock_signing_hook` | `""` | SigV4-compatible signing hook: `sigv4` (built-in stdlib signer), `boto3` (lazy optional botocore import), a callable, or `module:function`. |
| `vertex_project` | `""` | Google Cloud project id used in Vertex AI resource paths. |
| `vertex_location` | `""` | Vertex AI location/region (defaults to `us-central1` when unset). |
| `vertex_endpoint` | `""` | Explicit Vertex AI endpoint override (custom gateway or offline loopback mock). |
| `vertex_auth_mode` | `"oauth"` | `oauth` sends OAuth Bearer credentials in `Authorization`; `api-key` sends an API key header. |
| `vertex_token_expires_at` | `0.0` | Vertex OAuth token expiry metadata (Unix epoch seconds; `0` = unset). Expired tokens fail closed before egress. |
| `http_proxy` | `""` | Corporate HTTP proxy URL (resolved per request; configured proxy wins over ambient `HTTP_PROXY`/`ALL_PROXY`, respecting `NO_PROXY`). |
| `https_proxy` | `""` | Corporate HTTPS proxy URL (resolved per request; configured proxy wins over ambient `HTTPS_PROXY`/`ALL_PROXY`, respecting `NO_PROXY`). |
| `proxy` | `""` | Shared fallback proxy URL for HTTP and HTTPS when the scheme-specific proxy is unset. Invalid proxy URLs fail closed. |
| `ca_bundle_path` | `""` | Custom PEM CA root bundle path. Must exist and be readable; missing/invalid paths raise a clear error and TLS verification is never disabled. |
| `credential_store_path` | `""` | Encrypted headless credential store file (`0600`, AES-256-GCM authenticated encryption, fail closed with zero plaintext fallback). Empty uses the default beside the user config. |
| `credential_store_key_env` | `"PEDACITO_CREDENTIAL_STORE_KEY"` | Environment variable holding the credential-store encryption key; if unset, an owner-only sidecar `<path>.key` file is used/created (`0600`). |
| `enterprise_credential_id` | `""` | Named enterprise credential id resolved from the encrypted headless credential store. |
| `enterprise_credential_ref` | `""` | Explicit encrypted credential reference (`store:<provider>:<id>` / `credential-store:...`); missing, corrupt or unreadable stores fail closed. |
| `enterprise_price_input_per_mtok` | 0 | Explicit enterprise/regional input price in USD per million tokens. Unset keeps enterprise pricing unknown. |
| `enterprise_price_output_per_mtok` | 0 | Explicit enterprise/regional output price in USD per million tokens. Unset keeps enterprise pricing unknown. |
| `enterprise_price_cached_per_mtok` | 0 | Explicit enterprise/regional cached-input price in USD per million tokens; no direct-provider cache discount is inherited. |
| `enterprise_price_cache_write_per_mtok` | 0 | Explicit enterprise/regional cache-write price in USD per million tokens where the provider reports cache writes. |
| `enterprise_price_reasoning_per_mtok` | 0 | Optional explicit enterprise/regional reasoning-token price in USD per million tokens. |
| `enterprise_pricing_catalog` | `{}` | Explicit regional/enterprise pricing catalog table. Only configured/verified entries yield known pricing; direct-provider prices and discounts are never auto-copied. |
| `retention` | `""` | Informational provider-side data-retention note attached to enterprise receipts/metadata; zero data retention is never assumed unless the deployment configures it. |

</details>

<details>
<summary>Complete advanced settings reference (Indexing & Chunking)</summary>

| Setting | Default | Meaning |
|---|---|---|
| `file_card_line_ranges` | `true` | Attach L<start>-<end> to names on file cards (saves an `outline` call). |
| `class_split_lines` | `60` | Classes shorter than this are indexed as one chunk instead of per-method. |
| `max_unit_lines` | `220` | A function/method (or module preamble/trailing block) larger than either limit is split at top-level statement boundaries into name#2, name#3, ... |
| `max_unit_chars` | `12000` | Split a function, method or preamble larger than this many characters into name#2, name#3, ... |
| `max_unit_tokens` | `3000` | Token guard (~3.6 chars/token) for small contexts; 0 disables. |
| `unit_overlap_lines` | `0` | Lines repeated between line windows when one giant statement must be windowed. |
| `max_chunk_chars` | `6000` | Chunks larger than this get their source truncated before summarising. |
| `min_lines_to_summarise` | `4` | Skip summarising trivially short chunks; the signature says enough. |
| `summarise_methods` | `false` | Summarisation rationing: a docstring is already a summary, and a method is covered by its class summary plus its signature. |
| `summarise_documented` | `false` | Also summarise units that already have a docstring. |
| `include_references` | `true` | Index non-Python files (.md .csv .json .toml .yaml ...) structurally: the map shows a CSV's columns or a config's sections; contents are never pulled into the map. |
| `extra_extensions` | `[]` | Extra extensions to treat as reference files, e.g. [".jinja", ".proto"]. |
| `max_reference_bytes` | `2000000` | Above this size a reference file is recorded by name and header only. |
| `summarise_references` | `false` | Summarise reference files (markdown, JSON, ...) instead of listing only their structure. |
| `index_watch` / `index_watch_debounce_ms` | `false` / `500` | Keep the SQLite index store (`.pedacito/index.db`) in step with file edits between manual rebuilds; the quiet period (ms) that coalesces save bursts into one incremental AST reindex pass. |
| `use_project_instructions` | `true` | Include the repository's PEDACITO.md / AGENTS.md / CLAUDE.md in every prompt. |
| `max_instruction_chars` | `2000` | Cap on the project instruction file injected into each prompt. |
| `manage_gitignore` | `true` | On first run, add .pedacito/ to the project's .gitignore. |
| `create_ignore_file` | `true` | On first run, create a commented .pedacitoignore. |
| `default_projects_dir` | `""` | Parent folder new projects open into by default (`pedacito new NAME`, the TUI `/new` and the GUI folder browser). Empty means the current directory or the open project's parent; `~` is expanded. |
| `workspace_roots` | `[]` | External repository roots (relative to the project, or absolute) to coordinate with this project as a multi-repo workspace. In-tree monorepo members are discovered automatically from `pyproject.toml`, `package.json`, `Cargo.toml` and `go.work`; these are sibling/out-of-tree roots, so it is an `EXEC_FIELDS` setting — an untrusted `.pedacito.toml` cannot mount an external directory without `pedacito trust`. |
| `workspace_manifest` | `""` | Alternate path to a workspace manifest — a `.pedacito/workspace.toml`-style TOML listing external roots (`[[roots]]` with `alias`, `path`, optional `package_name`, `language`, `policy_file`, `read_only`). Relative to the project or absolute; trusted-only (also `EXEC_FIELDS`). |
| `allowed_read_roots` | `[]` | Read-only external folders (relative to the project, or absolute) the model may read — file reads, directory listings, `find` and `grep` — without a per-file prompt. **User-only** (`USER_ONLY_FIELDS`): never honoured from a repository's `.pedacito.toml`, even after `pedacito trust` — set it in your user `config.toml` (or `--config`); the GUI/TUI/RPC "Always Allow" answer persists the root to your user state store (`external_read_roots.json`), never to the project config. Every read still passes the sensitive-file gate and `realpath()` symlink containment. |
| `allowed_write_roots` | `[]` | External folders (relative to the project, or absolute) outside the project root where approved writes/edits may land without a per-edit prompt. **User-only** (`USER_ONLY_FIELDS`): never honoured from a repository's `.pedacito.toml`, even after `pedacito trust` — set it in your user `config.toml` (or `--config`). Hard-blocked host denylist paths (such as `~/.ssh`, shell startup profiles, keychains, or `/etc`) and overly broad roots (`/`, `~`, drive roots) are always refused for pre-approval and Always-Allow persistence, and every external write still captures a preimage backup first for `/undo` and fails closed under taint quarantine. |
| `use_ripgrep` | `true` | Use ripgrep for `grep` when installed (same output format). |

</details>

<details>
<summary>Complete advanced settings reference (Gather & Loop Leases)</summary>

| Setting | Default | Meaning |
|---|---|---|
| `max_todo_chars` | `1500` | Cap on the model's own checklist when injected into a prompt. |
| `dynamic_tool_pruning` | `true` | Dynamic tool schema pruning: keep the core navigation actions always available, but omit an enabled optional/specialized action from the prompt schema once the repository's tool-use stats show it has gone unused for `tool_prune_after_tasks` tasks and the current task text has no trigger keyword for it. Disabled actions are already omitted. |
| `tool_prune_after_tasks` | `10` | Consecutive tasks a tool may go unused before pruning considers it. |
| `max_completion_rounds` | `0` | Limit on follow-up answer turns when the model defers remaining work; 0 = no limit (stops on NOTHING MORE or when no blocks are produced). |
| `max_continuation_rounds` | `0` | Limit on continuation turns when a reply is cut off mid-block; 0 = no limit (the continuation char budget is the real bound). |
| `max_rehydration_rounds` | `2` | Rounds of `NEED path/to/file.py:120-168` exact-span rehydration allowed per answer, repair or verifier generation: the harness fetches ONLY those spans (hash-checked, token-clipped like a `read`), APPENDS them at the conversation tail so the prompt-prefix cache survives, and re-asks. `0` disables the directive. |
| `max_read_lines` | `200` | Maximum lines returned by one `read` call. |
| `read_context_hint` | `true` | Attach the enclosing signature and module imports when a `read` starts mid- file. |
| `read_skeleton` | `true` | When a `read` targets a class/module larger than the read budget, return a deterministic AST skeleton (signatures + docstrings + `[lines X-Y]` pointers, bodies folded) instead of the first page of the giant unit; continuation parts of a split definition auto-merge into one span either way. Set `false` for the old truncated-read behaviour. |
| `compact_step_schema` | `false` | EXPERIMENTAL: require only `action` and `reasoning` in the gather step schema so grammar-constrained decoding may omit unused fields (~20-40 output tokens per step). |
| `fold_tail_steps` | `0` | Recent gather steps kept verbatim when older ones are folded into a STATE digest at window pressure; 0 = chosen from the tier. |
| `max_memory_chars` | `1500` | Cap on project and user memory text included in prompts. |
| `max_skill_catalog_chars` | `900` | Cap on the skills catalog block in prompts. |
| `subagent_max_steps` | `8` | Lookup-step limit for one `task` subagent. |
| `max_fetch_chars` | `6000` | Cap on fetched page text fed back to the model. |
| `flat_map_token_budget` | `4000` | Use the full flat map when it fits this many tokens. Otherwise fall back to per-file cards and let the model descend with `outline`. |
| `max_gathered_chars` | `24000` | Hard cap on source the gather phase may accumulate. |
| `max_read_tokens` | `1200` | Per-observation token budget for `read` and `context` during gather, enforced before the source is shown. |

</details>

<details>
<summary>Complete advanced settings reference (Editing & Repair)</summary>

| Setting | Default | Meaning |
|---|---|---|
| `auto_diagnostics` | `false` | After each `auto` task (when no --verify command is set), run the project's detected linter/type checker and feed failures into the repair rounds. |
| `diagnostics_timeout` | `90` | Seconds allowed for one auto-diagnostics linter/typechecker run. |
| `max_diagnostics_chars` | `8000` | Cap on diagnostics text fed back into repair. |
| `autofix_enabled` | `false` | Opt-in §3.4 autofix ladder: before the model repair rounds, run the project's own deterministic formatters/linters (`ruff check --fix`, installed Biome or ESLint `--fix`, `gofmt`, `cargo fmt`, then `cargo clippy --fix`) on an independent no-link shadow copy, and commit a candidate only when the baseline finding identity set strictly shrinks, no new findings appear, and the impacted tests actually run and stay green relative to a green baseline. Missing tools, no tests, a red baseline, timeouts, out-of-scope modifications or a preimage hash mismatch discard the candidate (`verified=false`), never "green". Runs commands, so it is trust-gated like the other execution settings. |
| `max_write_chars` | `200000` | Ceiling on one `write` call's contents, in characters. |
| `max_write_lines` | `120` | Maximum lines one reply may emit for one file (gather `write` or answer-phase edit block). |
| `allow_rename` | `true` | Treat a creation of a new path paired with a block that empties an existing same-extension file as a real move (old file deleted). |
| `fuzzy_min_ratio` | `0.85` | Minimum similarity for a fuzzy edit anchor; below this the edit fails instead of guessing. |
| `repair_rounds` | `2` | Repair round-trips per apply when a search/replace block fails to match. |
| `incremental_edit_loop` | `true` | Symbol-anchored incremental edit-verify microloops. |
| `max_new_files` | `24` | Cap on files a plan may propose; the excess is reported. |
| `max_spec_chars` | `60000` | Spec documents longer than this are truncated, with a warning. |
| `test_timeout` | `300` | Seconds allowed for one test-command run. |

</details>

<details>
<summary>Complete advanced settings reference (Auto Loop & Checkpoints)</summary>

| Setting | Default | Meaning |
|---|---|---|
| `auto_plan_file` | `"PLAN.md"` | A goal becomes a checklist; each task is implemented in a fresh context with the plan file as the only surviving state. |
| `auto_max_tasks` | `0` | Cap on tasks per `auto` run; 0 = no cap. |
| `auto_max_minutes` | `0` | Wall-clock cap per `auto` run in minutes; 0 = no cap. |
| `auto_checkpoint_max_file_bytes` | `1000000` | Per-step snapshot bounds: a file larger than this is recorded but not copied (rollback leaves it alone); the walk stops after this many files, so one snapshot cannot fill the disk on a vendored monorepo. |
| `auto_checkpoint_max_files` | `1500` | Maximum files recorded in one auto-step snapshot; the walk stops there. |
| `auto_split_lines` | `120` | `new --complex` / `auto`: a source file whose scaffold stub is longer than this is split into several tasks (one per group of top-level definitions). |
| `auto_install_deps` | `false` | pip-install a missing third-party module into the running interpreter when --verify fails on it, then retry. |
| `review_port` | `0` | Port for the review page; 0 lets the OS choose a free one. |
| `open_browser` | `true` | Open the review page in a browser automatically. |
| `review_timeout` | `1800` | Seconds before an unanswered review page expires. |
| `hybrid_routing` | `false` | Run each task in two stages: a strong architect model plans first (root cause, target files, exact signatures, edge cases), then the active editor model implements the blueprint. |
| `architect_provider` | `""` | The profile whose server/model plans in hybrid Stage 1. |
| `architect_model` | `""` | The model id the architect runs on. |
| `auto_route_allow_hosted` | `false` | Allow specialist routing to pick a HOSTED (remote API) profile. User-config only: a project `.pedacito.toml` cannot set this to `true` (even after `pedacito trust`). |

</details>

<details>
<summary>Complete advanced settings reference (Web, Browser, Vision & Semantic)</summary>

| Setting | Default | Meaning |
|---|---|---|
| `allow_mcp` | `false` | Optional MCP client: exposes one `mcp` action plus a short tool catalog. |
| `mcp_timeout` | `30` | Seconds allowed for one MCP server request. |
| `mcp_codemode` | `false` | Opt-in sandboxed Python codemode: the gather phase offers the `mcp_code` action, where one short AST-whitelisted snippet chains and filters MCP tool calls. Off means the module is never loaded. Trust-gated (an `EXEC_FIELDS` setting). |
| `mcp_codemode_max_calls` | `8` | Maximum MCP tool calls one `mcp_code` snippet may make (1–32). Trust-gated. |
| `mcp_codemode_timeout` | `20` | Wall-clock seconds one `mcp_code` snippet may run (1–60). Trust-gated. |
| `screenshot_wait_seconds` | `5` | Seconds to wait after launching before capturing; the action's `start` value overrides it. |
| `browser_wait_seconds` | `3` | Seconds to wait after navigation/interaction before capturing. |
| `browser_server_wait_seconds` | `15` | Seconds to wait for a launched server to print its localhost URL. |
| `browser_headless` | `true` | Run the browser action headless (no visible window). |
| `browser_timeout_seconds` | `20` | Per-navigation/action timeout in seconds. |
| `enable_web` | `false` | Allow the agent to fetch URLs or search documentation online. |
| `vision_max_tokens` | `400` | Output-token cap for the vision model's screenshot description. |
| `embedding_model` | `""` | Embedding model id; empty = the chat model. |
| `semantic_top_k` | `5` | Number of nearest indexed units semantic search reports. |
| `semantic_min_score` | `0.2` | Cosine similarity below this is not shown; scales differ by model. |
| `browser_eval_hosts` | `[localhost, 127.0.0.1, ::1, 0.0.0.0]` | Hosts where the browser `eval` action may run model-authored JavaScript. |

</details>

<details>
<summary>Complete advanced settings reference (Security, Sandbox & Retention)</summary>

| Setting | Default | Meaning |
|---|---|---|
| `shell_timeout` | `600` | Seconds before a `run` command is killed. |
| `shell_idle_seconds` | `10` | Kill a `run` command after this many seconds with NO output (keeps GUI apps and servers from blocking the agent); 0 disables the idle rule. |
| `shell_allowlist` | `[]` | Optional executable allowlist for `run`, e.g. ["pytest", "python"]; empty = any executable once allow_shell is on. |
| `shell_allowlist_by_project` | `{}` | Per-project shell allow-rules for `run`: a table mapping absolute project roots to pattern lists, e.g. { "/home/me/proj" = ["pytest *", "cargo test *"] }. A matching command skips the permission prompt in that project only. Rules never cover package installs, shells, or commands carrying chaining metacharacters (semicolons, ampersands, pipes, backticks, command substitution). The GUI/TUI "allow in this project" answer writes them here. Trust-gated like `shell_allowlist`: a project config's rules apply only after `pedacito trust`. |
| `max_shell_output_chars` | `8000` | Cap on command output fed back to the model, in characters. |
| `security_outbound_mode` | `"warn"` | Outbound cloud-provider guard: before a request leaves for a hosted endpoint, scan its messages for unacknowledged secrets. |
| `keep_sessions` | `0` | `pedacito prune` defaults (0 = keep everything). |
| `keep_backups` | `0` | Backups kept by `pedacito prune`; 0 keeps everything. |
| `checkpoint_quota_mb` | `0` | Ceiling on the checkpoint/snapshot/ratchet/backup bytes kept under `.pedacito/` (§3.7). 0 = unlimited (legacy). When set, a maintenance pass deletes oldest-eligible-first and never touches the active head, its ancestors, an in-flight WAL/recovery, the green frontier, safety snapshots or authored files; if the quota cannot be met safely, new snapshot-dependent writes stop and the run explains why. |
| `log_max_bytes` | `2000000` | Rotate the event log after this many bytes. |
| `session_auto_archive_days` | `30` | `pdc sessions gc` auto-archives unpinned sessions whose last activity is older than this many days. A pinned session is never touched. `0` disables auto-archiving. |
| `session_tool_output_gc_days` | `14` | `pdc sessions gc` replaces bulky `tool` turn output older than this many days with a short receipt. `summary`, `user` and `assistant` turns are never touched. `0` disables tool-output compaction. |
| `scratch_max_age_days` | `7` | `pdc sessions gc` removes `.pedacito/scratch/*.log` files older than this many days. Symlinks and junctions are skipped. `0` disables scratch pruning. |
| `taint_mode` | `"warn"` | Quarantine policy for untrusted external observations: `off`, `warn` or `strict`. See [Taint / quarantine mode](#taint--quarantine-mode-taint_mode). |
| `packages_enabled` | `true` | Discover installed packages. Package hooks and codemods also need a trusted manifest. |
| `allow_package_hooks` | `false` | Allow package hooks. They run only from a trusted manifest, and a project config cannot set this key. |
| `allow_package_codemods` | `false` | Allow package codemods, under the same rules as `allow_package_hooks`. |
| `package_registries` | `[]` | Static registry indexes that `pdc pkg search` and `pdc pkg install` read, in order. See [Package registries](#package-registries-package_registries). |
| `safe_mode` | `false` | Runtime-only read-only switch set by `--safe-mode`. A config file or a `PEDACITO_*` variable cannot set it. See [Safe mode](#safe-mode-safe_mode---safe-mode). |
| `api_key_ref` | `""` | Named credential slot in user-level `[credentials.<id>]` (e.g. `deepseek:coding_plan` or `deepseek:payg`). Resolved into `api_key_env` / `api_key_keyring` and `billing_mode`. |
| `billing_mode` | `"payg"` | Billing mode of the active credential: `payg` (metered USD spend), `token_plan`, `coding_plan` ($0 marginal spend telemetry), or `free`. |
| `credentials` | `{}` | User-only table of named provider credentials (`[credentials.<id>]` with `provider`, `label`, `api_key_env` or `api_key_keyring`, and `billing_mode`). Stripped from project `.pedacito.toml` files. |
| `auto_micro_calibrate` | `true` | Automatically run the fast Tier-0 micro-calibration probe (~5-10s) on first use of an uncalibrated local model to measure prefill/decode speed, KV cache, and tool/edit compatibility. |
| `max_prefill_seconds` | `0.0` | Optional target maximum prompt-prefill latency (in seconds) for local models; caps `flat_map_token_budget` and `max_gathered_chars` using the card's measured prefill tok/s (`0.0` disables). |

</details>

## Model policy and hybrid rescue (WP-9618 / WP-9613)

One explicit route resolver (`pedacito/model_policy.py`) backs the model policy
keys: an empty `model_policy_mode` preserves the legacy routing untouched, and
every other mode still obeys the hard invariants — local-only constraints,
grants, privacy, deadlines and spend ceilings. The settings API reads and
persists the policy and consent keys at `GET`/`POST /api/settings/policy`
(validation only; it never runs inference, calibration or network probes).
Hybrid hosted rescue is a separate, consent-gated workflow: absence or `false`
is NOT consent, and hosted rescue is never silent.

### Model policy keys (`model_policy_*`)

| Key | Type | Default | Allowed values | What it does |
|---|---|---|---|---|
| `model_policy_mode` | string | `""` | `""`, `"economy"`, `"balanced"`, `"performance"`, `"fixed_model"`, `"hybrid"`, `"custom"` | Selects the WP-9618 route policy. `""` preserves the legacy WP-9618 price ranking; any other mode routes through the resolver. `economy` is the opt-in entry point for [economy routing](#economy-routing-and-the-offline-economy-benchmark-wp-9306): an explicit pin always wins over the economy comparison and a conflict fails closed. Every mode still obeys `local_only`, grants, privacy, deadlines and spend ceilings. |
| `model_policy_pin` | string | `""` | a model pin or profile reference | Fixed-model pin or profile reference; `fixed_model` requires it. Pins model AND endpoint through retries, delegation and compaction, and wins over mode ranking. |
| `model_policy_override` | string | `""` | a profile/model reference | Manual override reference: wins over mode ranking, never over the hard invariants. |
| `model_policy_rules` | list of tables | `[]` | ordered rules | Ordered custom-mode rules (the WP-9621 hook): `[{"when": {...}, "profile": "name", "name": "label"}]`; the last satisfied rule wins. Each rule needs a `when` mapping. |

### Hybrid assistance consent (`hybrid_consent*`)

| Key | Type | Default | Allowed values | What it does |
|---|---|---|---|---|
| `hybrid_consent` | bool | `false` | `true`, `false` | Explicit consent flag consumed by the policy resolver. Hosted rescue egress requires it: without it every dispatch stays local. The settings API accepts only real booleans, `0`/`1` and their string spellings — `"false"` never coerces to `true`. |
| `hybrid_consent_revoked` | bool | `false` | `true`, `false` | Revocation switch: once `true`, hosted rescue is refused and runs stay local-only even if `hybrid_consent` is still `true`. |
| `hybrid_consent_provider` | string | `""` | a provider label | Provider bound to the consent: when set, the dispatched rescue provider must match it, or egress fails closed. |

### Scoped rescue workflow (`hybrid_rescue_*`)

A rescue consults a hosted provider about one demonstrated local blocker: it
is previewed with the exact canonical bytes + hash, bound to a single-use
nonce plus destination, max cost and source revision, and always returns to
local application and independent local verification.

| Key | Type | Default | Allowed values | What it does |
|---|---|---|---|---|
| `hybrid_rescue_policy` | string | `"local_preferred"` | `"local_only"`, `"local_preferred"`, `"balanced"`, `"quality_first"`, `"custom"` | Rescue routing policy. `local_only` never permits hosted consultation; `custom` requires an explicit non-empty `hybrid_rescue_allowed_providers` list. |
| `hybrid_rescue_max_cost_usd` | number | `2.0` | a number strictly greater than 0 | Maximum USD cost one scoped rescue may reserve. `RescuePolicy` rejects a bound of 0 or less with `max_cost_bound_must_be_positive`; a configured 0 is coerced to 0.0 and then refused. |
| `hybrid_rescue_allowed_providers` | list of strings | `[]` | explicit provider names | Provider allow-list for rescue egress. Globs and wildcards are refused; when nothing is configured the outbound policy fails closed instead of falling back to `*`. |
| `hybrid_rescue_allowed_categories` | list of strings | `["file_content", "history", "logs", "tool_output", "summary", "public"]` | data categories | Categories of data a rescue preview may carry out. |
| `hybrid_rescue_max_sensitivity` | string | `"internal"` | `"public"` < `"internal"` < `"private"` < `"confidential"` < `"secret"`, or `"unknown"` | Ceiling on the sensitivity of data a rescue may carry: a label is carried only when its rank does not exceed the ceiling (`public`=0 … `secret`=4). `unknown` is accepted and ranked 100, above every named level: as a ceiling it never withholds on sensitivity grounds, and a label whose sensitivity cannot be determined normalizes to `unknown` and is withheld under any lower ceiling. |
| `hybrid_rescue_allowed_endpoints` | list of strings | `[]` | explicit endpoint URLs | Endpoint allow-list for rescue egress; configured profile endpoints join it. Wildcards and globs are refused and the policy fails closed — an open wildcard is never a fallback. |
| `hybrid_rescue_state_path` | string | `""` | a path | Optional relative state-file path inside the fixed `<workspace>/.pedacito/rescue/` directory; `rescue_session_from_cfg()` reads it when no explicit `state_path` argument is supplied. Absolute paths, `..` traversal, NUL bytes and symlinks are silently ignored and fall back to `state.json`. Explicit programmatic `state_path` arguments still go through containment and symlink refusal. |

## Economy routing and the offline economy benchmark (WP-9306)

Pedacito can bound what an economy-optimized run is allowed to spend on
work, and ships an offline benchmark-readiness comparator for evaluating it.
Both are strictly **opt-in**: with the default configuration nothing changes.

### Opting in

Economy hosted routing activates only when the model policy mode is
explicitly set to `economy` (`model_policy_mode = "economy"` in the profile,
or the equivalent programmatic setting). Any other mode keeps the legacy
WP-9618 price ranking untouched. An explicit model pin always wins over the
economy comparison, and a conflict fails closed.

Validated economy settings (an optional `[profiles.NAME.economy]` table, or
the programmatic `cfg.economy_settings`) control the bounds:

| Setting | Meaning |
|---|---|
| `enabled` | Must be true for the economy ranking to run. |
| `max_attempts` | Provider-attempt horizon for the bounded decision tree. |
| `max_escalations` | Permitted escalations per root task. |
| `min_completion_rate` | Quality floor; never lowered by economy routing. |
| `max_liability_usd` | Maximum liability the comparison may reserve. |
| `restriction_ids` | Restriction identifiers that apply to the route. |

`cost_optimization = "off"` explicitly disables the WP-9306 optimization
behavior even in economy mode. Economy never moves, skips, rewinds or
disables a WP-9621 cutover stage, never introduces a hosted hop from a
local-only or privacy-constrained route, and never claims financial savings
from its counters: the exposed counters (provider requests, duplicated read
bytes, tool-output bytes, planner calls, retries, reasoning usage, fan-out)
are objective observations only.

### Execution reductions (what the bounds enforce)

With economy enabled, a root-scoped execution state is enforced before work
is spawned or requests are sent:

- provider attempts (retries, planning and verification included), tool
  calls, repeated identical calls, reasoning/output bounds, permitted
  escalations, child count and concurrent fan-out;
- descendants, scheduled retries and campaign phases inherit the same root
  allowances -- they can never acquire a fresh budget accidentally, and the
  root identity survives reconnect/restart;
- deterministic-first: simple resolvable tasks use the existing
  `find`/`outline`/`diagnose`/symbol-lookup/targeted-test/edit-guard tools
  with no extra paid planner or fan-out;
- shared bounded read dedup between the two read paths (unchanged repeats
  return a compact reference while the source is in context; the actual text
  is restored after compaction or invalidation; authorization is rechecked
  before reuse);
- output bounds that keep failing assertions, test identifiers, statuses and
  source ranges in the compact stub (oversized logs stay in the authorized
  `.pedacito/scratch/` store); a truncated failure is never turned into a
  success;
- escalation only on a concrete failed check, insufficient evidence or
  bounded repeated no-progress, carrying a redacted record of attempted
  changes, failing checks, source ranges, unresolved facts and remaining
  limits.

Approvals, sandboxing, verification, completion-verdict and effect
safeguards are preserved unchanged.

### Offline benchmark readiness: `pdc bench economy`

`pedacito bench economy` runs the offline WP-9306 economy benchmark
comparator. It exits through a model-free path before any normal bench
execution: no model server, no live hosted run, no paid probe. It freezes the
reproducible representative fixture manifest (>=30 distinct representative
tasks across investigation/patch/migration/tests/multi-file/greenfield/
ambiguous/large-repo/interruption/UI work types, short/long lengths and
interactive/background modes), a seeded paired schedule (>=3 repetitions,
cold and warm regimes measured separately), and exercises every condition
arm with deterministic simulated receipts:

1. archived v0.9.2 defaults (explicitly labeled **unavailable historical
   execution** when the exact archived baseline identity is absent),
2. fixed-model baseline (the preregistered adoption baseline),
3. fixed model + universal optimization,
4. fixed model + provider-specific optimization,
5. candidate economy off,
6. candidate economy on,
7. local-assisted/hybrid (separately labeled, never in hosted-only
   comparators).

Unseen competitive fixtures stay reserved for v0.9.8 and are never executed.

The report (`wp9306.report.v1`, readable plus full-precision JSON) covers the
primary metric -- total metered spend across all billable attempts (planning,
coordinators, children, repairs, failed attempts, cancellations, cache
storage, reconstruction and verification) divided by independently verified
successful root trials -- plus first-pass and final verification rates,
manual rescues, safety regressions, p50/p95 elapsed time, requests, component
tokens, cache reads/writes, route changes, retries, actual versus projected
spend, receipt coverage and uncertainty. Zero verified solves is nonviable;
unknown spend, unmatched trials, missing graders, stale calibration or
insufficient evidence makes the ranking inconclusive.

### Adoption and limitations

Adoption is only ever established by **measured matched hosted-only**
results: at least 20% lower metered cost per verified root versus the
preregistered baseline, no lower final or first-pass success, no additional
rescues, no safety regression and at most 10% p95 slowdown. Each comparator
and stratum is reported separately.

Limitations, stated plainly:

- simulated results **always** produce `adoption_eligible = false`, even when
  synthetic values satisfy every threshold, and simulated arm labels can
  never establish historical results;
- counters and projected savings are observations, not financial settlement;
- there is no live-run switch in this package: live hosted comparisons remain
  unrun pending explicit authorization for providers, data, duration and a
  hard cap.

## v0.9.9 settings and guardrails

- **Essential vs. Advanced Settings:** Default Settings shows four Essential sections - **Models & Rates**, **Capability Preset**, **Spend Limit** and **Language & Theme** - behind a single **Show Advanced Settings** toggle and Raw TOML tab. Power-user keys remain unchanged and round-trip without loss. The three capability presets synchronize five booleans: `Read-only` (all off), `Standard Coding` (`allow_write`/`allow_shell` prompted under `workspace-write`) and `Full Dev + Browser` (adds `allow_browser`, `allow_screenshots`, `allow_subagents`). Use `pdc config preset [read-only|standard|full-dev] [--json]` or TUI `/preset`; manual edits report `Custom`.
- **Spend limits:** Positive `daily_max_cost` adds a UTC-day strict ledger ceiling alongside the task-scoped `max_cost` cap. GUI/TUI runs propagate configured strict caps instead of downgrading to advisory mode.
- **Hosted output and delegation:** Hosted profiles default their output budget to the catalog `output_tokens` value (at least 8192 when unknown, bounded by provider limits and explicit `max_output_tokens`), and `finish_reason="length"` write truncation recovers with bounded chunked continuation. An explicitly selected hosted parent may delegate explicit `general` subagents on distinct configured hosted profiles when `local_only` is false and spend remains within the active strict cap.
- **Plan check:** Non-repository, runtime and user-config paths mentioned alongside repo work (for example `~/.config/pedacito/model_catalog.pin.json`) are warnings instead of fatal `missing_file` blocks; genuine fixable plan-structure errors get one bounded self-repair pass while security/path-escape blockers stay fatal.
- **Independent Critic and event/turn accounting:** `critic_pass` defaults to false and `critic_profile` is optional. Local `.pedacito/events/*.jsonl` preserves literal user paths while scrubbing secrets; shareable `debug-report` masks both. Subagent receipts carry `child_id` and worker `role` under `by_child`/`by_role`, and metered `sessions.db` turns persist real `tokens_in`, `tokens_out` and `cost_usd`.
- **Protected launch, credentials and backgrounding:** `--protect-config` sets `TMPDIR`/`TEMP`/`TMP` to the writable instance temp directory under Landlock and falls back to the browser shell with a diagnostic when the native QtWebEngine shell cannot run safely. The surrogate credential proxy replaces raw hosted keys in child environments with opaque `pdc-surrogate-...` handles and injects the real header only for approved destinations. Foreground commands auto-background after 5 seconds by default; override with `PEDACITO_AUTO_BACKGROUND_SECONDS`.

## v0.9.10 settings and guardrails

- **Onboarding fit honesty:** `pdc setup --dry-run` filters/warns against detected VRAM/RAM so the first recommendation fits, and `pdc models scan --yes` skips calibrating or loading models labeled `too_large`. Fit badges render `Fits RAM` / `Tight in RAM` vs. `Fits VRAM` honestly across GUI, TUI and CLI in all 7 locales.
- **Mobile companion settings and grants:** `remote_read_only` remains `true` by default and new pairings are strictly view-only. Host-side grants (`pdc remote grant DEVICE_ID PRESET [--project PATH] [--session ID] [--ttl-seconds N] [--capability CAP]`) map to the `view_only`, `pause_approve` (Pause & Approve Diffs) and `followup_approve` (Follow-up + Approve) presets with server-side per-device, per-project/session and time bounds; fine-grained capabilities stay under Advanced. Blanket approvals, credential changes, policy edits, budget raises and unrestricted shell are forbidden. `remote_allow`, `remote_token_ttl_s` and `remote_read_only` remain `EXEC_FIELDS`.
- **Visual debugging and Security Mode:** both are strictly on-demand surfaces (Command Palette / Project menu / `pdc visual` / `/visual`; `pdc security` / Tools menu / `/security`) with zero default-screen clutter per Invariant 7. Visual captures respect `PolicyEngine`/`browser_eval_hosts` and require preview + one-use consent before hosted dispatch; Security Mode reports are local, unprivileged and offline by default, with `0o600` baselines and consent-gated export/remediation.
- **Extensions and LoRA adapters:** extensions declare versioned capability manifests (`runtime`, `version`, `api_version`, `source`, `permissions`, `service_dependencies`) and live outside the immutable `PolicyEngine`/surrogate-proxy boundaries; installed state and `extensions.lock.json` are managed with `pdc extensions` (Settings → Advanced → Extensions, TUI `/extensions`) and stay hidden until enabled. The optional profile keys `lora_adapter` and `lora_adapter_dirs` (env override `PEDACITO_LORA_ADAPTER_DIRS`) auto-discover server-advertised or local `.gguf` adapters with GET-only probes and no downloads; the adapter is sent only to compatible local endpoints (llama.cpp, Lemonade, vLLM) and participates in the model-card fingerprint so attach/swap invalidates calibration.
- **IDE and MCP opt-in:** `pdc ide enable editor|mcp|runtime ID` records sticky explicit opt-in in `integrations_opt_in.json` (`0o600`); detection is read-only and never downloads, installs or broadens permissions. Optional Node/TypeScript runtimes are reported as present/missing/incompatible and core Python coding stays independent of them.
- **Enterprise providers and credentials:** native Azure OpenAI, Amazon Bedrock and Google Vertex AI adapters stay lazy and opt-in under **Advanced / Enterprise Providers** (`provider = "azure-openai" | "aws-bedrock" | "google-vertex"`). Configure them with the enterprise reference table above (`azure_openai_*`, `aws_bedrock_*`, `vertex_*`, `http_proxy`/`https_proxy`/`proxy`, `ca_bundle_path`, `credential_store_path`/`credential_store_key_env`, `enterprise_credential_*`, `enterprise_price_*_per_mtok`, `enterprise_pricing_catalog`, `retention`). Unset enterprise pricing stays unknown so strict managed ceilings refuse before egress; custom CA paths must exist and be readable, and TLS verification is never disabled. Encrypted headless credentials use AES-256-GCM in a `0o600` file with fail-closed behavior and no plaintext fallback. Offline/mocked contracts are verified; live cloud routes are unverified/deferred to 1.x.
- **Dogfooding and release hygiene:** the v0.9.10 settings surface keeps the v0.9.9 defaults and additive keys only; Plan 11 harness preparation adds `manifest.json` wheel-hash consistency checks and §2H negative controls.
