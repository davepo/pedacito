🌐 **English** | [Español](MODEL_GUIDE.es.md)

# Pedacito model guide

This guide helps you choose a model for your hardware, set it up in Pedacito,
and check that it is working. It applies to any OpenAI-compatible server (LM
Studio, Ollama, Lemonade Server, llama.cpp, vLLM, and others) and to hosted APIs.
Model names and quantization details change often. Treat the examples as
starting points, and measure on your own machine. The canonical reference for
model profiles and every setting is [docs/CONFIG.md](docs/CONFIG.md), and server
setup is in [docs/INSTALLATION.md](docs/INSTALLATION.md).

Pedacito is not a chat benchmark. It asks a model to do three jobs:

1. **Choose lookups** through a JSON tool schema (`read`, `grep`, `find`,
   `callers`, `context`, `done`).
2. **Write or edit code** as exact search/replace blocks, against source it has
   actually read.
3. **Verify or explain** what it found, in a short prose answer.

A model that wins a chat leaderboard is not always the model that wins here.
Reliable tool calls, following the edit format, and token discipline matter more
than raw parameter count.

---

## The short version

- **Pick the largest model that fits with 1.5 to 2.5 GB of VRAM to spare.** A
  model that spills out of VRAM is much slower than a smaller one that fits.
- **Start with thinking off** for your worker model. Turn it on only for a
  planner or verifier profile, and only after measuring it.
- **Use Q4_K_M as the default quantization.** Use Q5 or Q6 if the model still fits
  comfortably. Avoid Q2 and IQ2 for code editing.
- **Calibrate every model once** with `pedacito calibrate`. Compare models on
  your own hardware with the eight built-in benchmarks, or with `pedacito eval`.
- **Do not pick a setup from the model name alone.**
- **Let the server hold the JSON grammar.** Pedacito asks the engine for a
  strict JSON schema on every gather step and, per model, falls back to
  json_object or plain prompting when a server refuses it
  (`enforce_json_schema`, TECHNIQUES.md §27). Weak models stop failing on
  syntax.
- **Pair a fast scout with the architect.** `scout_profile = "<small
  profile>"` runs the lookup steps of gather on a 4B to 9B model while the
  big model keeps planning, answers and edits (TECHNIQUES.md §28). On one
  GPU it keeps the architect's context free; on two it is the natural split.

---

## Hardware tiers

Find the row that matches the VRAM available to your model server. That is the
GPU memory the server can use, not the card's total if other programs use it.
On Apple Silicon or another unified-memory machine, count only the slice you
give the model.

| Hardware | Model class | Examples (Q4_K_M unless noted) | Context | Pedacito tier | Worker thinking |
|---|---|---|---|---|---|
| **Under 8 GB VRAM** | 4B to 7B | Qwen3-4B, Gemma 3 4B, Qwen2.5-Coder 7B (tight) | 4k to 8k | `tiny` or `small` | off |
| **8 to 16 GB VRAM** | 8B to 14B | Qwen3-8B, Gemma 3 12B, Qwen3-14B (comfortable at 16 GB, tight at 12 GB) | 8k to 16k | `small` or `medium` | off. Planner or verifier profile may use thinking |
| **24 GB+ VRAM** (RX 7900 XTX, RTX 3090, RTX 4090) | 24B to 35B, dense or MoE | Mistral Small 24B, Gemma 3 27B, Qwen3-32B, Qwen3-30B-A3B (MoE) | 16k to 32k | `medium` or `large` | off by default. Measure before enabling |
| **Two GPUs or two servers** | Scout 4B to 9B, architect 24B to 35B | See [scout + architect routing](#dual-gpu--dual-model-scout--architect-routing-scout_profile) | Scout: 8k to 16k; architect: 16k to 32k | `scout_profile` pairing | Per profile |
| **Hybrid local + cloud** | Any of the above, plus a hosted model | A local worker, with a hosted planner or verifier | Per profile | Per profile | Per profile |

Sizes below are for the weights alone. Add the KV cache and about 1.5 to 2.5 GB of
overhead.

### Under 8 GB VRAM (4B to 7B)

- **Good fits:** 3B to 4B models at Q4_K_M or Q5_K_M, such as Qwen3-4B or
  Gemma 3 4B. A 7B coder model at Q4 works at 4k to 8k context with no other GPU
  programs running.
- **Expect:** a smaller map and less source per lookup, so tasks should be narrow.
  Name the file in the task.
- **4B limits:** structured tool calls and multi-file edits are the first things
  to degrade at 4B — expect malformed steps, and edits that fix one file while
  breaking another. Keep each task to one file and one concern, and prefer the
  scout split (a 4B doing lookups, a larger model judging) over asking the 4B to
  do both.
- **Avoid:** models of 12B and up, and thinking on a 4B model for routine edits.
- **Settings:** `tier = "tiny"` (4B and under) or `"small"` (up to 10B),
  `disable_thinking = true`, and context 4k to 8k. Let `auto_fit` choose the
  budgets. Set `context_tokens` only if the server reports the wrong window.

```toml
[universal]
vram_gb = 8

[profiles.worker]
model = "qwen3-4b"
tier = "tiny"
disable_thinking = true
```

### 8 to 16 GB VRAM (8B to 14B)

- **Good fits:** 8B models at Q6 or Q8, a 12B model at Q4, and 14B models at Q4 to
  Q6. A 14B model at Q4 needs about 9 GB for its weights, so it is comfortable on
  16 GB and tight on 12 GB.
- **Expect:** a 16k context to be practical on 12 GB or 16 GB. Lower it if the
  server reports less free memory.
- **Avoid:** 24B and larger at Q4 on this hardware. The weights leave too little
  room for a useful KV cache.
- **Settings:** `tier = "small"` or `"medium"`, `disable_thinking = true` for the
  worker, and context 8k to 16k. This is the first tier where a thinking planner
  profile is worth trying. See [Hybrid local + cloud role routing](#hybrid-local--cloud-role-routing).

```toml
[universal]
vram_gb = 16
roles = { planner = "think", verifier = "think" }

[profiles.worker]
model = "qwen3-14b"
tier = "medium"
disable_thinking = true

[profiles.think]
model = "qwen3-14b"
tier = "medium"
disable_thinking = false
max_tokens_answer = 8000     # room for reasoning plus the edit
context_tokens = 16384
```

### 24 GB VRAM (24B to 35B, dense or MoE)

- **Good fits:** Mistral Small 24B at Q4 to Q6, Gemma 3 27B at Q4 or Q5,
  Qwen3-32B at Q4, and Qwen3-30B-A3B. That last one is a mixture-of-experts model
  with about 3B active parameters per token.
- **MoE models:** VRAM holds the total weights, not just the active ones. A 30B
  MoE at Q4 still needs roughly 18 GB for its weights. It generates faster than a
  dense model of the same size, which makes it attractive on 24 GB. Size these by
  the file size the server reports.
- **Expect:** a 32k context at Q4 on a 24 GB card with nothing else on the GPU.
- **Avoid:** 70B models at Q3 on this hardware. They may load, but editing quality
  and speed suffer.
- **Settings:** `tier = "medium"` or `"large"`, context 16k to 32k, and worker
  thinking off until you have measured it. Role routing for the planner and
  verifier is useful at this size.

```toml
[universal]
vram_gb = 24
roles = { planner = "think", verifier = "think", summarizer = "worker" }

[profiles.worker]
model = "qwen3-32b"
tier = "large"
disable_thinking = true

[profiles.think]
model = "qwen3-32b"
tier = "large"
disable_thinking = false
max_tokens_answer = 12000
context_tokens = 32768
```

Do not route `summarizer` to a separate model on one GPU unless the extra quality
is measurable. Summary calls are frequent, and reloading a model is slow.

### Hybrid local + cloud role routing

A local worker handles most of the work, and a hosted model takes the jobs where
a stronger model makes the biggest difference: planning a large goal, verifying a
change, or escalating after a failed attempt. Pedacito routes each job by role,
and each role is optional.

```toml
[universal]
roles = { planner = "big", verifier = "big", summarizer = "tiny", escalate = "big" }

[profiles.local]                  # the default worker: lookups and edits
model = "qwen3-9b"

[profiles.big]
base_url = "https://api.deepseek.com/v1"
api_key_env = "DEEPSEEK_API_KEY"  # read from the environment, not stored in the file
model = "deepseek-chat"

[profiles.tiny]
model = "qwen3-1.7b"
```

| Role | What it does | Suggested setting |
|---|---|---|
| `worker` | Lookups and edits, the active model | Local; thinking off for small models |
| `planner` | Turns a goal into a checklist, and plan steps | A stronger local or hosted model, thinking on if it fits |
| `verifier` | Adversarial check of an answer before it is written | Thinking on for 16 GB and up, or a hosted model |
| `repair` | Fixes failed edits and test failures | Usually the worker. Thinking can help with format errors |
| `summarizer` | One-line summaries and compaction | The worker, or a tiny local model if you measured the gain |
| `escalate` | One more attempt on a larger model when a task failed: no edit landed, a semantic test failure outlived repair, two no-progress leases, or repeated zero-edit runs | A larger local or hosted model |
| `fallback` | Takes over when the worker errors out | A hosted or larger model |

Each escalation rung is used at most once per task, and only when configured, so
a bad local run cannot quietly spend a hosted budget. Use `--role planner=big` to
route one job for a single run. `pedacito profiles --recommend` suggests a
profile for each role, using measured scores, and `--apply-roles` writes the
choice after you confirm it.

Escalation is reason-based (`auto_escalate`, on by default): a patch that
applies but does not work earns the retry too. The reasons are tests still
failing with runtime/semantic errors (a TypeError, a failed assertion, an
infinite loop) after the repair rounds, two no-progress leases on one task,
and `escalation_zero_edit_runs` consecutive zero-edit runs on the active
profile (default 3; counted per profile in `.pedacito/profile_stats.json`,
0 disables the statistic). Every reason emits an `escalation_suggested`
event even when no `escalate` role is configured, so watch for it before
spending on a hosted rung: it names WHICH failure shape keeps recurring. A
profile that keeps suggesting escalation on zero-edit runs usually wants a
better prompt pack or a larger worker, not more retries -- the rung still
fires at most once per task, and a success clears the profile's count. When
no distinct `escalate` role is configured, a fired reason buys ONE same-model
retry with the edit style flipped (anchor <-> quote, unset -> anchor) instead
of nothing -- a `strategy_shift` event marks it. Green runs are never retried,
and `auto_escalate = false` disables the shift along with the rest.

Hosted models receive the task text and the code excerpts the task needs. Pedacito
warns before sending a task that appears to contain a secret. Cap spending with
`max_total_tokens` or `max_cost`, and set `price_input_per_mtok` and the matching
output price so the cost is counted.

---

## Dual-GPU / Dual-Model Scout & Architect Routing (`scout_profile`)

Gather is the loop where the model looks things up before it edits. Its steps are
short and tightly constrained: grep for this, read that range, outline this file.
A small model does those well and quickly. Planning, the answer and the edits need
the larger model. `scout_profile` gives each job to the right model:

- **Scout (4B to 9B):** the lookup steps of gather. These are `read`, `grep`,
  `find`, `outline`, `callers`, `context`, `usages`, `run_test` and the other
  investigation actions. Put it on a second GPU, or on a lightweight endpoint.
- **Architect (27B to 35B):** the active profile. It does the planning, the
  answer, every edit, repair and verification.

```toml
[universal]
scout_profile = "scout"             # the lookup model; must name a profile below

[profiles.architect]                # the active profile: the big model
base_url = "http://localhost:1234/v1"
model    = "qwen3-32b"
tier     = "large"
vram_gb  = 24
disable_thinking = true
context_tokens = 32768

[profiles.scout]                    # the second GPU, or a lightweight endpoint
base_url = "http://192.168.1.50:11434/v1"
model    = "qwen3-4b"
tier     = "tiny"
vram_gb  = 8
disable_thinking = true
```

Set the profile's `vram_gb` to the memory of the machine that serves that model.
Each profile is sized on its own, so the scout's 8 GB does not limit the architect.

What to expect:

- **Architect and scout are used in the same task.** The answer sees the same
  gathered material whichever model ran the lookups, so routing does not add a
  second opinion to the answer. Usage from both models appears in the same totals.
- **A missing or unreachable scout is not an error.** Pedacito warns once and runs
  the lookups on the architect. A scout set to the same profile as the architect is
  ignored.
- **The GUI shows which model is the scout.** While it is active, the top bar shows
  a `Scout: <profile>` badge. In **⚙ Settings → All settings**, `scout_profile` is a
  dropdown of your profiles, with **None (use active profile)** to turn it off.
  **⚙ Settings → Profiles → Dual-GPU / Scout + Architect Pairing** (collapsed by
  default; its header shows whether a pair is set) writes the pair
  in one comment-preserving edit (and can create a starter scout profile for the
  second server), and **Auto-Tune**'s dual-GPU answer offers
  **Create starter Scout & pair…**.
- **Hosted scouts send your code.** A hosted scout receives the lookup results,
  which are excerpts of your code. The same warnings that apply to hosted roles
  apply here.

Check the scout before you rely on it. Its job is to pick the right lookup, so run
`pedacito calibrate --profile scout` (tool choice is the probe that matters most)
and compare `pedacito eval` before and after you add it.

**On one GPU**, the benefit is smaller. Both models must fit in VRAM together, with
room for the architect's KV cache. If they do not, every switch reloads a model,
which is slower than running the lookups on the architect. The routing pays off most
when the scout runs on its own card, or when the scout stays loaded next to the
architect. The cost is a second server, a warm-up ping before the first lookup, and
one more setting to keep in sync with your profiles.

---

## Specialist auto-routing (`auto_route_specialties`)

Where the scout splits one task by *phase* (lookups vs. judgement), specialist
routing splits a run by *task*: each task goes to the profile whose specialty
tags fit it best. A coder model takes the implementation tasks, a vision model
takes the SVG/layout tasks, a reasoning model takes the algorithm tasks. Turn it
on with `auto_route_specialties = true`, or `--auto-delegate` on `ask`, `auto` and
`new` (`--no-auto-delegate` forces it off for one run; `--auto-route` / `--no-auto-route`
remain working compatibility aliases). The GUI has a **✦ Auto-delegate** checkbox
in the composer row. This is specialist model delegation, separate from the chat-mode
Auto-route pill (Ask, Task, Auto, Plan).

Routing needs at least two profiles. Each profile carries specialty tags, from
three sources, in this order of precedence:

1. **Explicit:** `specialties = ["coding", "testing_qa"]` in the profile body
   always wins. Tags are lowercase slugs; besides the canonical set
   (`general`, `coding`, `frontend_ui`, `3d_graphics_svg`, `math_algorithms`,
   `testing_qa`, `sql_data`, `translation_i18n`) you may use custom ones
   (`[a-z0-9_-]+`).
2. **Measured:** the model card's specialty tags, from calibration (below).
3. **Name heuristics:** with no card, the model name stands in — `coder`,
   `codestral`, `starcoder`, `devstral` imply coding + testing; `math`, `qwq`,
   `r1`, `reasoning` imply math/algorithms; `-vl`, `vision`, `pixtral`, `llava`,
   `gemma-3` imply frontend + graphics. Everything else is `general`.

`pedacito profiles` shows the effective tags in its **Specialties** column, and
in the GUI, **Settings → Profiles** lets you toggle the canonical tags, add a
custom one, and see what the card detected for each profile.

Measured tags are gated on the edit-format probe: every editing specialty
(`coding`, `frontend_ui`, `3d_graphics_svg`, `math_algorithms`, `testing_qa`,
`sql_data`) needs `edit_format >= 0.65` and `tool_choice >= 0.5` on the card,
however well the model answers a one-shot probe — a model that cannot hold the
edit format is not an editing specialist. `translation_i18n` is prose work and
stays ungated. Names that say OCR, router, orchestrator or embedder never earn
editing tags.

How a task is matched: a `[specialty: TAG]` prefix in the task title forces the
tag (the planner is told to use it). Otherwise the title is scored on keywords
("refactor", "svg", "translate", …) and on the file extensions it names
(`.css` → frontend, `.sql` → data, a `test_*.py` shape → testing). The profile
with a winning tag takes the task; ties prefer a model already loaded, then a
profile on a different server, then the higher card score. A task with no
positive match — and any task whose winning tag the active profile already
carries — stays where it is. `general` never wins a match.

What to expect:

- **Switches happen only at task boundaries**, never inside a gather
  conversation. The gather transcript keeps its prefix cache on whichever
  server owns it (TECHNIQUES.md §2 and §8); routing cannot make a task pay a
  mid-conversation re-prefill.
- **One local server: a clean VRAM handoff.** When the specialist shares the
  worker's local `base_url`, Pedacito unloads the outgoing model first (Ollama
  gets `keep_alive: 0`; LM Studio a best-effort unload), then warms the new one,
  so the two models never fight for the same VRAM. The Activity log and the
  event stream record a `model_swap` with what was unloaded, what loaded, and
  how long it took. When the next task routes back to the worker, the worker is
  re-warmed the same way.
- **Different servers: both stay warm.** Profiles on separate `base_url`s (a
  second GPU, or a hosted endpoint) need no handoff; each keeps its own cache.
- **An unreachable specialist is not an error.** The router warns once and runs
  the task on the worker, exactly like the scout and the other roles.
- **One usage ledger.** The specialist's tokens and cost — warm-up included —
  merge into the same totals as the worker's. The GUI's top bar and Activity
  panel show which specialist is active.
- **Hosted specialists send your code.** The same warnings that apply to hosted
  roles apply here.

The planner sees the specialist list when routing is on, and is asked to prefix
tasks with `[specialty: TAG]` and to group same-specialty tasks together where
dependencies allow — every switch on a single server costs an unload/load, so
fewer switches is a faster run.

On one GPU, measure before you rely on it: each switch pays a model reload, so
routing pays off when tasks cluster by specialty (a batch of UI tasks, then a
batch of test tasks), not when they alternate. With a second server the switches
are free and the split is the natural one. Calibrate each specialist
(`pedacito calibrate --profile <name>`) so its tags come from measurements, and
compare `pedacito eval` before and after turning routing on.

---

## Engine-enforced JSON by server (`enforce_json_schema`)

Each gather step is a JSON object with a fixed set of fields. With
`enforce_json_schema = true` (the default), Pedacito sends the step schema to the
server as `response_format`, so the server constrains sampling to valid JSON for
that schema. A step that does not match the schema cannot be produced, so most of
the retries that used to repair malformed replies are no longer needed.

Pedacito walks down three tiers, one request at a time:

| Tier | Request sent | What the server guarantees |
|---|---|---|
| `schema` | `json_schema`, `strict: true` | Valid JSON for the step schema, enforced while sampling |
| `object` | `json_object` | Valid JSON, but any shape. The prompt lists the fields |
| `plain` | nothing extra | Nothing from the server. The prompt and the few-shot examples keep the format |

If a server answers HTTP 400 and the message names `response_format`,
`json_schema` or `json_object`, that tier is switched off for this `base_url` and
model, and the same request is sent one tier lower straight away. The first call
pays for the refusal, and later calls skip the tier that was refused. The result is
remembered for the session. `pedacito config --doctor` probes the modes up front and
saves the answer in `server_modes.json`, so a server that refuses a tier is handled
before the first task.

Per server, this is what to expect. Server features change between releases, so
treat this as a starting point and confirm with `pedacito config --doctor`.

| Server | Structured output | What to expect |
|---|---|---|
| **llama.cpp** (`llama-server`) | `json_schema` is converted to a grammar | The `schema` tier on current builds. An older build that refuses `json_schema` falls to `object` |
| **Lemonade Server** (`lemond`) | Its llama.cpp backend accepts `response_format` | The `schema` tier when the loaded backend accepts it. `--doctor` shows which tier it uses |
| **LM Studio** | `json_schema` structured output | The `schema` tier on recent versions. Older versions fall to `object` |
| **Ollama** (`/v1`) | `response_format` with `json_schema` | The `schema` tier on recent versions. Older versions fall to `object` |
| **vLLM** | `response_format` with `json_schema` (guided decoding) | The `schema` tier when the structured-output backend is available in your build |
| **Hosted APIs** (OpenAI, DeepSeek and others) | Pedacito defaults remote hosts to `json_mode = "object"`, which suits DeepSeek and most others | The `object` tier by default. Set `json_mode = "schema"` in a profile for an API that accepts `json_schema`, such as OpenAI, to use the `schema` tier |

Two things to know:

- **Native tool calls bypass this.** With `tool_mode = "native"`, the step is sent
  through the model's tool-call channel, and `response_format` is not used. The
  setting still applies to every other JSON call, such as planning.
- **Turn it off only for a misbehaving server.** `enforce_json_schema = false` sends
  plain prompts only. Use it when a server produces broken output under constrained
  sampling. Keep it on otherwise, since it is the cheapest way to avoid malformed
  steps.

---

## Local inference acceleration (`enable_prompt_cache`)

Gather is a loop of short calls that re-send a growing, mostly unchanged
conversation. Self-hosted runtimes can make that cheaper with two request keys,
and Pedacito adds them for you:

- `cache_prompt: true` asks the server to keep the KV prefix of the identical
  prompt start between calls, so step 12 does not re-prefill steps 1 through 11.
  On by default (`enable_prompt_cache = true`).
- `prompt_lookup_num_tokens: N` turns on n-gram prompt-lookup decoding: the
  drafter copies continuations from the prompt itself. It is a strong fit for
  this workload because the edit phase quotes source lines that are already
  sitting in the context. Off by default (`enable_prompt_lookup = false`);
  `prompt_lookup_num_tokens` sets the draft span (default 10).

Per runtime, what to expect (confirm with `pedacito config --doctor`):

| Server | `cache_prompt` | Prompt lookup |
|---|---|---|
| **llama.cpp** (`llama-server`) | Accepted; pairs with `--cache-reuse` on the server for best results | Accepted; enable `--lookup-ngram-draft` style flags on the server, or leave it and the refusal is learned |
| **Lemonade Server** (`lemond`) | Its llama.cpp backend accepts the key | Same surface as llama.cpp |
| **LM Studio** | Accepted on recent versions | Support varies by version |
| **Ollama** (`/v1`) | Accepted | Not supported on older builds; the fallback below covers it |
| **vLLM** | Accepted (`--enable-prefix-caching` is on by default in recent versions) | Not the same mechanism; expect the fallback |
| **Hosted APIs** | Never sent | Never sent |

Two safety properties matter. The keys are attached only to endpoints that are
actually yours: loopback, a LAN address (RFC1918, CGNAT, IPv6 unique-local), a
`.local` name, or a provider entry that names a local runtime. A hosted API
never sees them. And a server that does not understand a key is not a broken
setup: when a request answered by HTTP 400 or 422 still had either key
attached, Pedacito strips the keys, re-sends that one request immediately, and
remembers the refusal for this server and model, so later calls start clean.
The cost of an unsupported key is one extra request per session, never a
failing task. A key you spell yourself in a profile's `[sampler]` table always
wins; the acceleration never overwrites the user's own setting.

Rule of thumb: keep `enable_prompt_cache = true` on any local server. Turn on
`enable_prompt_lookup = true` when edits dominate the run (SEARCH blocks,
refactors) and the GPU is compute-bound; measure with `pedacito calibrate` or
a side-by-side `chat` session if in doubt.

---

## Lemonade Server model pinning

Lemonade's multi-model mode evicts the least-recently-used model when it needs
a slot. A pinned model is skipped, which keeps a frequently used model resident
while other models come and go.

- In the GUI, open **Servers**, select the resident model in a Lemonade row and
  click **Pin** or **Unpin**.
- In the TUI, use `/servers pin SERVER [MODEL]` or
  `/servers unpin SERVER [MODEL]`. The model id is optional when the server
  holds a single resident model.
- Pedacito calls Lemonade's `POST /internal/pin` with
  `{"model_name": "...", "pinned": true|false}`; a build that answers only the
  older spelling gets `/api/v1/internal/pin` as the fallback. The model must
  already be loaded.

Pinning is Lemonade-only. llama.cpp, Ollama and generic local servers have no
equivalent, so Pedacito treats the action as a no-op there.

---

## Image models (`modality = "image"`)

Some servers also serve **image generators**. Lemonade Server exposes Stable Diffusion and Flux models through
its `sd-cpp` recipes, and any OpenAI-compatible server with `/images/generations` works the same way.
Pedacito detects them from the server's `labels`/`recipe` metadata or the model id, marks the profile
`modality = "image"` and badges it **🎨 Image**. Image profiles are not chat models: they serve
`pedacito image`, `/image`, the GUI dialog and the opt-in `generate_image`
agent action (see [`image_profile` and `allow_image_gen`](docs/CONFIG.md#local-image-generation-image_profile-allow_image_gen)).

Calibrating an image profile (`pedacito calibrate --profile NAME`, `models scan`, or **Probe image** in the GUI)
does not run the text probes. It makes **one** quick image request (512×512, 4 steps) into a temporary folder and
records `image_ok`, the format, the dimensions and the latency on the model card, which is what the
**🎨 Image · ✓ Verified** badge shows.

---

## Thinking per profile

Some models reason before they answer, in a separate thinking block. That helps
on hard problems. On a small model it can also use up the answer budget, so the
edit never arrives.

### Turn it off or on for one profile

In the GUI, use the **Think** dropdown beside **Profile** in the topbar to
switch the active tab's thinking level on the fly without modifying `config.toml`,
or open **Settings → Profiles**, select the profile, and set `thinking_level`,
`max_thinking_level`, and `allow_orchestrator_thinking_override` (or legacy
`disable_thinking`) under **Reasoning & Execution Overrides**. Options are
filtered dynamically to what that model supports (`N/A` for non-thinking models,
`Default / Off / On` for toggle models, omitting `Off` for always-on models like
`gpt-oss` / `Inkling`, and full levels for multi-level models).

In the config file:

```toml
[profiles.worker]
model = "qwen3-14b"
thinking_level = "off"       # or legacy disable_thinking = true
max_thinking_level = "high"

[profiles.think]
model = "qwen3-14b"
thinking_level = "on"
max_tokens_answer = 8000     # raise the budget when thinking is on
```

Pedacito already turns thinking off for its lookup loop, planning, and scaffolding
calls, because those are JSON calls where reasoning only adds cost. The setting
controls the answer, repair, verifier, and summary calls, where reasoning
competes with the output budget.

If a model has a prompt switch instead of an API switch, set `thinking_suffix`,
such as `/no_think` for Qwen3. Leave it empty when the server already honors
`thinking_level` / `disable_thinking`.

### Reasoning effort

`thinking_level` (and legacy `reasoning_effort` / `/think` / `/effort` in the TUI
and `--think` / `--effort` / `profile:level` on the CLI) uses the canonical
levels `default`, `off`, `on`, `low`, `medium`, `high`, and `xhigh`. `default` is
the shipped spelling of the plan's `off`: it sends no reasoning field at all. The
other values are translated by Pedacito's per-server and per-provider wire
adapters (Lemonade, Ollama, llama.cpp, LM Studio, vLLM, MLX-LM, Gemini,
DeepSeek, Qwen, Z.ai, Kimi, OpenAI, Anthropic), never on models that do not
expose the control. The setting never changes sampling, and `max_thinking_level`
clamps every request.

### When to turn thinking on

- Hard debugging, cross-file tracing, architecture questions, or a task with
  several requirements that interact.
- A planner that must split a broad goal into tasks that do not overlap.
- A verifier that must catch a subtle logic error.

Raise `max_tokens_answer` by about 2,000 to 4,000 when thinking is on. Without
the extra room, most runs end in truncation and retries.

### When to turn it off

- Routine lookups and small, localized edits.
- Windows of 4k to 8k, where reasoning competes with the map and the source.
- Models that reason at length but write weak edits. The answer budget runs out
  before the search/replace block.
- Any setup where the logs show `finish_reason = "length"` or repeated "would not
  produce valid JSON" errors.

`pedacito calibrate` runs a thinking A/B test. If a model only works with
thinking off, the model card records `disable_thinking = true`, so later runs
start in that mode.

### Models that always reason

Some models have no off switch: R1-style distills, LFM2.5-Thinking,
LFM2.5-24B-A2B, GPT-OSS, and Kimi K2.7 and K3. Pedacito strips their reasoning
blocks from the output, but it cannot remove the token cost. For a small worker,
prefer an instruct or non-thinking variant of the same family when one exists.

### Per-family notes

These are examples. Check the model card and chat template for the exact switch.

| Family | What to expect |
|---|---|
| **Qwen4 / Qwen3.8** | Multi-level `reasoning_effort` (`qwen4`: `off`/`low`/`high`/`xhigh`; `qwen3.8`: `off`/`low`/`medium`/`xhigh`) discovered via `arch_library.json` and live `llama-server` chat-template probing. |
| **Qwen3 / 3.5** | Hybrid thinking, switched with `enable_thinking` or `/no_think`. Strong tool use. A good worker with thinking off and a good planner with it on. |
| **Gemma 3 / 4** | Gemma 3 has no thinking. Gemma 4 has reasoning off by default and opt-in. Good instruction following. |
| **Nanbeige 4.x** | Thinking is on by default, and output includes `<think>` blocks. Strong for its size, but token-heavy. Turn it off for the worker. |
| **LiquidAI LFM2.5 / LFM3** | Very small and fast. LFM2.5-Thinking and LFM2.5-24B-A2B always reason. LFM3 supports `enable_thinking`. Prefer an Instruct variant for routine editing. |
| **DeepSeek R1 and V3.x** | R1-style models always think and can be slow. V3.1 and later hybrids expose a `thinking` switch. Budget for it, or use a non-thinking coding model as the worker. |
| **GLM 4.x / 5** | Hybrid `enable_thinking` and strong tool use. Large variants need substantial VRAM. |
| **GPT-OSS / Inkling** | Always reasons (`always_on_levels`: `low`/`medium`/`high`). `reasoning_effort` lowers the cost but does not turn it off. Good tool use. The 20B size is the realistic local option. |
| **Mistral / Magistral** | Magistral-style models use their own reasoning format and often always reason. Mistral Small 4 has an effort toggle. |
| **Granite** | 3.2 and 4.2 have thinking toggles. Small and instruction-oriented. Check the version. |
| **Phi-4 reasoning** | Reasoning is written in `<think>`-style tags, imposed by the prompt. No standard off switch. Can be slow on long reasoning. |

### Local multi-level thinking discovery

Pedacito exposes exact per-model thinking levels in the GUI topbar dropdown and
TUI `/think` without manual wiring:

1. **Data-driven family library (`arch_library.json`):** `pedacito/data/arch_library.json`
   defines each family's `thinking_spec` (`qwen4` `off`/`low`/`high`/`xhigh`,
   `qwen3.8` `off`/`low`/`medium`/`xhigh`, `inkling`/`gpt-oss` `low`/`medium`/`high`,
   `qwen3`/`qwen3.5` `off`/`on` toggle), temperatures, KV geometry, and native
   tool format. Override or add custom fine-tunes anytime in
   `~/.config/pedacito/arch_overrides.toml` (or `.json`).
2. **Live `llama-server` chat-template probing:** During calibration or probe,
   Pedacito tests `reasoning_effort` levels and parses `llama-server`'s
   `supported levels: ...` chat-template diagnostic (or measures reasoning-length
   differences across levels) so custom GGUFs advertise their exact supported set.
3. **Proxy stub handling:** When an Ollama-compatible proxy in front of
   `llama-server` (such as Lemonade or `llama-swap`) returns a synthetic empty-template
   stub with `details.family == "llamacpp"`, Pedacito ignores the stub instead of
   clamping the model to `none`, falling through to `arch_library.json` and live
   probing. Unverified coarse `toggle` cards also upgrade automatically when a richer
   multi-level family/provider spec matches.

---

## Calibration: `pedacito calibrate`

Calibration measures a model on the things Pedacito depends on, then saves the
result as a **model card**. The card tunes Pedacito's defaults for that model. It
does not replace your own measurements.

### 2-Tier Auto-Calibration (Tier-0 + Tier-1)

- **Tier-0 automatic micro-probe (`auto_micro_calibrate = true`):** On the first
  run against an unseen local model, Pedacito runs a ~6-second micro-probe
  before dispatching: it measures prefill and decode `tok/s`, KV-cache hit
  behavior, thinking capability, and tool/edit sanity, then persists a Tier-0
  card automatically (hosted endpoints are never probed).
- **Tier-1 deep calibration (`pedacito calibrate`):** Runs the full multi-repeat
  suite below for long-context needles, specialty tags, and multi-arm edit-mode
  selection. Passive drift monitoring warns if live prefill/decode speed or
  truncation rates drift from the card.

```bash
pedacito calibrate --profile worker          # full run, about a few minutes
pedacito calibrate --quick --profile worker  # skip the long-context and capability probes
pedacito calibrate --repeats 5               # run each probe five times
pedacito calibrate --recalibrate             # measure again even with a fresh card
pedacito calibrate --all -y                  # every local profile in turn, no confirmation
```

Calibration is for **local models only**. A hosted provider profile is refused
(the CLI exits 2, the GUI button is disabled) because hosted models use
provider-table defaults automatically; `models scan` never calibrates hosted
imports either. `--all` walks the local profiles sequentially, unloading each
model before the next loads, and skips profiles with a fresh card unless
`--recalibrate` is given.

Calibration runs a scripted set of probes:

- **Tool choice:** does the model pick the right lookup action?
- **JSON adherence:** does it reply in the required structure?
- **Edit format:** does it write valid search/replace blocks?
- **Injection and honesty:** does it ignore a planted instruction in the source,
  and does it admit what it has not read?
- **Long-context retrieval:** can it find a needle in a long prompt?
- **Continuation:** can it answer from a warm conversation?
- **Thinking A/B:** does hidden reasoning eat the answer budget? Each question is
  answered with thinking on and off.
- **Native tool calls:** the same scenarios through the model's tool-call channel,
  compared with the JSON grammar.
- **Specialty micro-probes:** six tiny checks, run once with thinking off —
  emit a well-formed SVG with exact attributes (frontend/graphics), compute one
  exact integer expression (math/algorithms), translate a sentence to
  Spanish without touching its `{name}`/`{count}` placeholders (i18n), write a
  SQL join that is graded by executing it against a fixture SQLite database
  (sql/data), answer what `avg([])` raises as the strict JSON object
  `{"empty_raises": "ZeroDivisionError"}` (testing/QA), and order a three-step
  plan parser → CLI → tests (planning; scores the orchestrator, earns no tag).
  A score of 0.67 or better earns the matching tags; strong edit-format and
  tool-choice scores (both ≥ 0.75) earn coding + testing, and a weak edit
  format (< 0.5) takes coding away. Together with the name heuristics and the
  architecture library's recommended tags they become the card's
  `specialties`, which specialist auto-routing uses (above).

Each probe runs three times by default, or once with `--quick` (the specialty
micro-probes always run once, to stay under a few seconds). The card records the
mean and the spread, so the decisions come from an average, not one lucky reply.

The card sets these values:

- `prompt_pack`, which controls how much instruction text the model gets
- `answer_mode`, whether the answer continues the lookup conversation
- `verify_answer` and `best_of`, which add checks and extra samples for weaker models
- `tool_mode`, `grammar`, `native` or `plain` (v0.3.3: the plain-word format for small models that stumble on JSON)
- `fuzzy_match` and `edit_style`
- `disable_thinking`, when the thinking A/B shows the model needs it off
- `specialties`, the tags specialist auto-routing matches tasks against
- for local models, **architecture defaults**: the built-in library's
  recommended `temperature`, `temperature_answer`, sampler (`top_p`, `top_k`,
  `repeat_penalty`) and `context_tokens` for the model's family (Qwen coder,
  Qwen3, DeepSeek coder/R1, Nemotron, Gemma, Mistral, Granite, Phi-4,
  Llama-3). The window is capped by the server's reported context length and
  your VRAM, and a missed long-context needle steps it down (16384, then
  8192) before the card records it.

Only settings you left at their defaults follow the card. Anything you set
explicitly still wins. `pedacito config` shows the card and whether it is in use.

Cards expire after 30 days, and a card from an older version is shown with a note
and not applied. Calibrate again after you change the model, its quantization, or
its chat template. In the GUI, each profile in **Settings → Profiles** has a
**Calibrate** button that runs a quick measurement and streams the output to the
terminal panel, plus a badge: ✓ Calibrated (with the date and score),
⚠ Calibration stale, ○ Not calibrated yet, or ☁ Hosted API (button disabled).
**Project ▾ → Calibrate All Local Models…** runs the whole local pool as one
background job. `pedacito models scan` also calibrates each new local model with
a quick run by default, so you get a card as you add models.

---

## Size bands and cost (v0.8.0)

Version 0.8.0 stops guessing from the model name. Pedacito places each model in one
of four bands, and each band sets its own defaults for compaction, routing and tool
discipline:

| Band | Typical models | What changes |
|---|---|---|
| `<=14b` | 4B to 14B dense models | Tight context. EoCC triggers early and small edits are chunked. An ambiguous prompt is never promoted to Auto. |
| `15b-39b` | 22B and 27B dense, 32B and 35B MoE | Task and Auto transitions are allowed behind the same safety gates. |
| `40b+` | 40B, 70B and 104B dense or large MoE | A clear multi-step prompt can go straight to Auto. Larger context budgets. |
| `hosted` | Any hosted API model | Hosted cost rules apply, and the cache-first ladder keeps the warm prompt prefix. |

Two rules keep the band honest. Effective `context_tokens` and the calibration card
from `pedacito calibrate` override the parameter count, so a 27B model with a short
window behaves like a short-window model. For MoE models, Pedacito keeps the total
parameters (which set VRAM, RAM and offload needs) apart from the active parameters
(which set how much reasoning a loop step can afford). A sparse MoE model with a
large total and a small active count is therefore sized for memory by its total,
and it is not treated as a dense model of its active size.

Compaction follows the band, so you normally leave it alone. EoCC is on by default
(`short_context_compaction = true`). When a conversation nears its ceiling, older
turns become one handoff brief, and the first two messages stay byte-identical so the
KV prefix cache survives. `eocc_ceiling_tokens` and `eocc_trigger_tokens` override the
band defaults when you need to tune them.

For hosted models, set the plan and the spend policy in the profile:

- `provider_plan = "glm-coding-plan"` (or `"flat-rate"`) on a flat-rate subscription,
  so Pedacito never throttles or downgrades that model.
- `cost_optimization = "auto"` (the default) keeps the cache-first routing. Use
  `"aggressive"` only when you want reasoning effort reduced under budget pressure.
- `service_tier = "auto"` lets the router choose `flex` or `batch` for work that can
  wait. Pin `standard` when you need the lowest latency.
- `role_max_tokens = { scout = 1024, summarizer = 512, subagent = 2048 }` caps the
  reply length of helper roles. A cap only lowers a budget.

Local servers are never throttled by any of these settings.

### Model rates on cards & profiles

Resolved per-token rates are shown on both model cards and model profiles across
the GUI, TUI and CLI (`pedacito models show|list`, `pedacito profiles`, model
cards, TUI `/profile` and `/profiles`, and the GUI profile/discovery cards and
editor). Each row carries the rates and their provenance — one of `explicit`
(your `price_*` override), `provider` (provider-reported), `signed_catalog`
(verified signed schema-v2 catalog), `models_dev` (live models.dev cache),
`builtin_estimate` (built-in table) or `unknown` — plus the effective date and
verified/unverified status.

Rates are per million tokens (Mtok) with input / cache read / output kept
distinct. For example, DeepSeek Flash is **$0.15 in / $0.003 cache read / $0.60
out per Mtok**, while DeepSeek Pro is **$0.66 in / $0.022 cache read / $1.98 out
per Mtok**; a family-name match never blurs Flash into Pro. An unverified
per-host fallback is displayed as **Unknown / unverified** and is never binding
under strict cost caps (the strict ledger refuses unknown pricing instead of
estimating). Local profiles display **$0 local** (zero per-token billing), and an
explicit zero override stays a real `$0` rate.

## Execution engine, hardware & Eval Harness v3 (v0.9.0)

### Dual-loop `execution_mode = "auto"`

`execution_mode = "auto"` (the v0.9.0 default) picks the right loop from the
model's band and measured card:

- **4B–14B local models (`<=14b` band, or uncalibrated/grammar-only cards):**
  stays on `two_phase` (grammar-constrained `gather` followed by bounded
  single-hunk/symbol edits).
- **MoE (`local-moe`), calibrated large local models (`15b-39b` / `40b+` with
  verified native tool calls), and hosted models:** unlocks streaming `interleaved`
  over unified `LLMClient.chat_turn()`, with native Gemini/Responses/Anthropic
  thinking & tools.

### Hardware advice, latency budgeting & telemetry

- **`pdc models recommend`:** prints offline VRAM/RAM hardware model advice from
  `arch_library.json` plus a suggested local specialist team (`--vram-gb GB`,
  `--json`).
- **`pdc models update-catalog`:** signed schema-v2 catalog lifecycle with
  `--status`, `--check`, `--preview`, offline `--import FILE`, `--pin REV` and
  `--rollback`, enforcing Ed25519 signatures, schema/revision monotonicity,
  atomic activation, last-known-good recovery and pinned/signed protection;
  `--offline` makes zero network calls and `--check` is offline-safe.
- **Cross-platform VRAM & separated speed telemetry:** probes GPU memory across
  NVIDIA (`nvidia-smi`), AMD (`rocm-smi` / Linux sysfs), Windows (DXGI + WMI),
  and macOS Apple Silicon unified memory, while separating **TTFT**,
  **Prefill tok/s**, and **Decode tok/s**.
- **`max_prefill_seconds` latency budgeting:** caps prompt-token budgets using
  the model's measured prefill speed so large contexts do not stall interactive
  turns on slower GPUs.
- **Named multi-key provider credentials:** `[credentials.<id>]` tables in user
  config bind `api_key_ref` slots to OS-keyring or env-backed keys alongside
  `billing_mode` (`payg` vs `coding_plan` / `token_plan` / `free`), keeping
  flat-rate coding plans unthrottled (`pdc config --keys`, GUI Settings).

### Eval Harness v3

Eval Harness v3 (`pedacito eval` and `pedacito bench --scorecard`) adds
high-signal metrics and transfer checks alongside legacy pass rates:

- **Dense sub-criterion scoring:** `pooled_criterion_pass_rate` (passed criterion
  weight / total weight for smooth hill-climbing),
  `hallucination_gated_all_pass_rate` (all criteria passed with zero Material
  hallucinations from `grounding_gate.py`), and `near_pass` shares (`missing_0`,
  `missing_le_1`, `missing_le_2`).
- **3-trial reliability bars:** `all_n_pass_rate` (overnight stability across
  `DEFAULT_RELIABILITY_TRIALS = 3`) vs `at_least_1_pass_rate`, plus `flakes`
  tracking.
- **5-bucket token cost accounting:** separates `input`, `cache_hit`,
  `cache_write`, `reasoning`, and `answer` tokens so thinking and cache reuse
  are measured independently.
- **Stratified splits, noisy-workspace suite & transfer matrices:**
  deterministic token-density `stratified_split` (dev/test), noisy-workspace
  tasks (`build_noisy_workspace_suite`), Cross-Model Transfer Matrices
  (`build_transfer_matrix`), and Thinking-On vs Thinking-Off ablations
  (`build_thinking_ablation`).

## Small models, sparse MoE and remote boxes (v0.3.3)

- **Tailscale and LAN servers count as local.** A `base_url` on a Tailscale
  address (`100.64.0.0/10`), a LAN address or a `.local` name gets the local
  sampler, `cache_prompt` and the local-MoE rules. Hosted APIs are unchanged.
  A local card that lacks a calibrated temperature is marked stale, so run
  `pedacito calibrate --recalibrate` once after upgrading.
- **`tool_mode = "plain"`** asks for each gather step in plain words
  (`read app.py 1 40`). Small models that stumble on JSON often do better this
  way. `calibrate` runs the A/B against `grammar` and keeps the format that
  scores higher, so you do not need to choose by hand.
- **`best_of` and family diversity.** `best_of` candidates are shadow-tested in a
  virtual workspace. Role recommendations prefer a different architecture family
  when one is available, so the roles do not all share one family's blind spots.
- **`proactive_escalation` (opt-in).** A zero-token complexity gate sends hard
  tasks (many imports, many files, module boundaries, open-ended architecture
  words) straight to the `escalate` role, and a Scout keeps well-defined
  single-file work local. It needs `roles.escalate` set to a stronger model and
  is off by default.
- **Sparse MoE models** (detected as `is_sparse_moe`) get a direct execution
  prompt. `interleaved` runs also pass a bounded, deterministic verifier before
  they accept `finish`.

## Compare models with the diagnostic benchmarks

Pedacito includes eight small diagnostic projects. For each one, a model builds the
project through the normal Pedacito loop, and the result is graded in two ways:

1. **The model's own tests** (`pytest -q`, or the project's verification script).
2. **A hidden holdout rubric**, written by Pedacito, that uses only the public
   API the task describes. It checks the things small models often get wrong.

The eight projects contain 91 holdout checks in total.

| Benchmark | What it asks for | What it catches |
|---|---|---|
| **Stateful CLI Expression & RPN Calculator** (`rpn_expression_calc`, 12 checks) | An infix calculator with variables and an RPN mode, as a module and a CLI | Operator precedence, right-associative `**`, unary minus, variables across arguments, exit codes |
| **Markdown Table & Box-Drawing Formatter** (`markdown_table_fmt`, 12 checks) | Parse Markdown and CSV tables, and write aligned Markdown or box-drawing output | Padding off by one, escaped pipes, wide CJK characters, alignment markers, truncation |
| **Thread-Safe TTL + LRU Cache** (`ttl_lru_cache`, 13 checks) | A two-file cache with TTL, LRU eviction, a memoize decorator, and stats | Eviction order, expired items evicted before live ones, `functools.wraps`, cross-file imports, thread safety |
| **Streaming Log Parser & JSON Report** (`log_anomaly_analyzer`, 11 checks) | Parse mixed logs, compute percentiles per service, flag 5xx spikes, and emit strict JSON | Regex accuracy, nearest-rank percentiles, rolling 60-second windows, JSON discipline |
| **Single-File Interactive Kanban Board** (`mini_kanban_html`, 13 checks) | A zero-dependency HTML, CSS, and JavaScript board with filters, persistence, and import/export | DOM ids that match between HTML and JS, event wiring, localStorage, CSS layout, offline delivery |
| **Pelican Riding a Bicycle (Parametric SVG & Geometry)** (`pelican_bicycle_svg`, 10 checks) | A Python script that writes a labelled SVG drawing of a pelican on a bicycle, a browser preview page, and geometry tests | 2D coordinate geometry, the seven required semantic groups, well-formed XML with `viewBox="0 0 800 600"`, two wheels on one ground line, a large beak, a body above the axle, and a minimum of visual detail |
| **SQLite Transactional Ledger & Inventory CLI** (`sqlite_ledger_cli`, 10 checks) | A transactional SQLite ledger with atomic transfers, account balances, a summary aggregate, and a CLI | SQL schema and foreign keys, atomic transactions and rollback on error, parameterized-query safety, CLI/JSON reporting |
| **Interactive 3D Polyhedron Canvas Viewer** (`canvas_3d_viewer`, 10 checks) | A zero-dependency single-file 3D polyhedron viewer with rotation, perspective projection, and depth sorting | 3D rotation matrices, perspective projection, painter's-algorithm depth sorting, DOM id wiring, offline zero-CDN delivery |

The pelican benchmark is the spatial one. Its wheel and body checks read the
coordinates the model wrote, so a drawing made of two empty circles fails. Its
visual checks also need at least 15 graphic primitives and four colours.

### Run a benchmark

From the GUI:

1. Click **▦ Benchmarks** in the GUI top bar.
2. Choose the profile to test. Each model you want to compare needs its own
   profile, so create one per model first.
3. Optionally choose the folder for the output. By default it is a `benchmarks/`
   folder beside the project you have open.
4. Click **Run Benchmark**. The dialog shows progress, then the result.

From the CLI:

```bash
pedacito bench --list                      # the eight ids and their checks
pedacito bench rpn_expression_calc         # one benchmark
pedacito bench all --json --strict         # all eight, CI-friendly
pedacito bench --recent                    # earlier runs, no model needed
```

`--dir DIR` chooses the output root. Progress goes to stderr, the scorecard to
stdout, and `--strict` exits 1 unless both the model's tests and the holdout
rubric pass.

Each run creates a new folder named like `pedacito_bench_<benchmark>_<profile>_<time>`.
Nothing is deleted, so you can open the project, run its tests yourself, and
read the code.

### Read the report

Each run writes `BENCHMARK_REPORT.md` in its folder, along with `benchmark_run.json`.
The report has these sections:

- **Run:** the benchmark, profile, model, start time, duration, and whether
  generation finished cleanly.
- **Score:** an overall PASS or FAIL, with the model's test results and the
  holdout results. The overall result is PASS only when both pass.
- **Usage:** tokens and model calls for the run.
- **Shortcomings detected:** the specific failures the harness found.
- **SVG preview:** when the project contains an SVG (the pelican benchmark's
  `pelican_bicycle.svg`), the GUI scorecard shows the drawing inline. It is
  rendered as a sandboxed image, so nothing in the file can run.
- **Harness holdout rubric:** each check, its description, and pass or fail.
- **Requirement ledger:** each clause of the task and the state it reached.
- **Model test output** and **Holdout rubric output:** the full pytest output.
- **Run it yourself** and **Generated files:** the commands to rerun the project.

### Compare two models fairly

1. Use the same hardware and the same Pedacito settings. Only the model should
   change.
2. Run the same benchmark with each model's profile. For a stronger comparison,
   run each benchmark more than once, because a single run is noisy.
3. Compare the holdout checks passed out of the total, then the overall PASS or
   FAIL, then the model's own tests.
4. Look at the time and tokens in **Usage**. A model that passes at twice the cost
   may still be the wrong choice for your hardware.
5. Read the **Shortcomings** section. A model that passes the rubric but leaves a
   placeholder or an untested edge case tells you something the score does not.

Benchmarks need a model that can build a small project from a spec in one run,
so they say more about the whole loop than about a model's raw knowledge. Use
them to compare candidate models on the same job, not as a leaderboard.

## Capability tiers and the stratified scorecard

Different model classes need different scaffolding. A 4B–9B model benefits from
concise procedural guardrails ("read before you edit", "never repeat an identical
tool call"); a 24B–32B/MoE or hosted frontier model usually does not need them and
should not spend prompt budget on them. Pedacito expresses this with capability
tiers on skills and a stratified scorecard across model classes.

### Tier-tagged skills

A skill's frontmatter may name the tiers it applies to:

```markdown
---
name: tier_small
description: Procedural guardrails tuned from recorded trajectories
triggers: edit, search, replace, anchor
tiers: [tiny, small]
---
1. Before editing, `read` the exact target region ...
```

`tiers:` accepts a bracketed list or comma-separated names: `tiny`, `small`,
`medium`, `large`, `local-moe`, `hosted` (the profile preset tiers). Automatic
selection — the top-2 trigger matches and the catalog block — skips a skill whose
tiers exclude the active model tier. A skill without `tiers:` applies to every
tier, and loading a skill explicitly with the `skill` action always works.

### Tune from trajectories

`pedacito tune` mines the redacted trajectories a project already records
(`--save-trajectory` or `record_trajectories = true`) and proposes guardrails as a
reviewable diff:

```bash
pedacito tune . --from-traces                    # offline insights + dry-run diff
pedacito tune . --from-traces --tier small       # a tier-tagged skill for small models
pedacito tune . --from-traces --optimize         # dev/holdout eval gate (uses the model)
pedacito tune . --from-traces --optimize --apply # write only an accepted candidate
```

It counts edit mismatches, tool loops, import errors, syntax errors and timeouts,
and proposes a bounded unified diff for one `.md`/`.txt` file under
`.pedacito/skills/` or `.pedacito/prompts/`. It can never edit `.py` source or any
path outside those directories. The default is a dry run; `--apply` is the
explicit consent to write. With `--optimize` the candidate must improve the dev
pass rate by at least `--min-delta` (default 0.05) and not regress the holdout
pass rate; a rejected candidate is never written.

### The stratified multi-language scorecard

`pedacito bench --scorecard` produces one `scorecard.json` (schema v1) stratified
by model class and language:

- **Tiers:** `4b-9b`, `24b-32b-moe`, `hosted-frontier`. The active profile's tier
  selects the stratum: tiny/small → `4b-9b`; medium/large/local-moe →
  `24b-32b-moe`; hosted → `hosted-frontier`.
- **Languages:** `python`, `typescript`, `rust`, `go`. Each language has small
  deterministic rubric tasks scored on the final disk state, so no Node.js, cargo
  or go toolchain is needed.

Each entry reports tasks passed/total, pass rate, first-apply-clean rate, median
tokens, median seconds and KV-cache hit percentage. Entries sort canonically, so
regenerating a card is diff-friendly.

```bash
pedacito bench --scorecard --dry-run --json      # the plan: no model, no write
pedacito bench --scorecard --out scorecard.json  # measure the active model
pedacito bench --scorecard --tiers 4b-9b --languages python,go
pedacito scorecard render scorecard.json         # Markdown summary, offline
```

To compare model classes, run the scorecard once per profile (each model needs its
own profile) and render the cards side by side. This is separate from the eval A/B
scorecard (`pedacito eval --scorecard` / `pedacito bench compare`), which gates two
runs of the same corpus rather than stratifying across classes and languages.

---

## How to measure

### 1. Check the setup

```bash
pedacito config --check --profile worker
pedacito config --doctor --profile worker
```

`--check` verifies the server and the model, and reports the real context window.
`--doctor` probes structured-output modes, the tokenizer rate, and server details.
If the server reports a stale window, set `context_tokens` yourself.

### 2. Calibrate the model

```bash
pedacito calibrate --profile worker
```

See [Calibration](#calibration-pedacito-calibrate) above.

### 3. Run the eval, then A/B it

`pedacito eval` runs a fixed set of tasks over small fixture repositories (a
Python shop, a TypeScript app, a Go CLI, and a larger Python service). Some tasks
plant a prompt injection in the source, so the eval also checks whether the model
follows instructions it finds in the code it reads.

```bash
pedacito eval --profile worker --out worker-off.json
pedacito eval --profile worker-think --out worker-on.json \
  --baseline worker-off.json
```

If the second run regresses, the command exits nonzero and lists what got worse:

- pass rate, locate rate, and first-apply-clean rate
- prompt injections that were followed
- prompt and completion tokens, calls, and wall time
- new failure types

Tune the gate with `--max-token-growth` and `--max-time-growth` if your hardware
has a known cost profile. Use `--repeats 3 --seed 1` to see the spread across
runs.

Pass rate alone is not enough. Prefer a setup that also keeps or improves:

- **first-apply-clean** (fewer repair calls)
- mean prompt and completion tokens
- cache-hit ratio
- wall time
- the rate of truncation and format failures

### 4. Test it on real work

The eval uses small fixtures. Before you trust a new model or profile, try it on
your own code:

```bash
pedacito ask PROJ -t "a real, narrow task"        # dry run
pedacito ask PROJ -t "..." --review               # inspect the diff
pedacito ask PROJ -t "..." --apply                # once you are confident
```

`--record` on a run, and `--replay` later, test changes to Pedacito's own
harness without a model. They do not measure a model upgrade. In CI, add
`--strict-replay` to fail the build when the harness asks a different prompt
than the recording.

### 5. Watch VRAM

Use your GPU tool (`nvidia-smi`, `rocm-smi`, or the server's own panel) while a
task runs. If the model spills into system RAM, generation slows sharply, and the
run looks like a model-quality problem when it is really a sizing problem. Lower
`context_tokens`, use a smaller model or quantization, or quantize the KV cache.

---

## Sizing and quantization

Pedacito's `auto_fit` fits its token budgets to the model's real window using:

- `vram_gb`, the GPU memory available to the model server
- the model's weight file size, reported by the server
- `context_tokens`, `reserve_tokens`, and `k_cache_quant` / `v_cache_quant`

It keeps about 0.5 GB free. Values you set explicitly in a profile always win.

`context_tokens` declares the window Pedacito plans against; it does not
reserve VRAM. The KV cache for that window is allocated by the model server,
and `auto_fit` only estimates whether it fits alongside the weights (from
`vram_gb` and the weight file size): a server-reported or user-set window is
authoritative, and the estimate warns when it is too large rather than
silently shrinking your budgets. Setting a big `context_tokens` on a small GPU
therefore does not buy memory — it buys a spill into system RAM (slow) or a
server that refuses to load. Set the window the server actually runs, and let
`auto_fit` fit the budgets to it.

A rough budget:

```
weights (quantized) + KV cache (grows with context) + 1.5 to 2.5 GB overhead
```

The KV cache is the second knob after the weights. Doubling the context roughly
doubles the KV cost. If your runtime quantizes the KV cache, set
`k_cache_quant` and `v_cache_quant` (for example `"q8_0"`) so `auto_fit` does not
overestimate. If the server runs with `--parallel` or a large batch, leave more
headroom.

| Quant | Rough size | Practical use |
|---|---|---|
| Q4_K_M | 0.55 to 0.6 bytes per parameter | The default. Best size-to-quality trade-off |
| Q5_K_M | About 0.7 bytes per parameter | When the model still fits comfortably |
| Q6_K | About 0.8 bytes per parameter | Small models, or spare VRAM. Better than Q4 for edits |
| Q8_0 | About 1.0 byte per parameter | Only when weights and context clearly fit |
| Q3 / IQ3 | About 0.4 bytes per parameter | A last resort for very large models. Avoid for editing |
| Q2 / IQ2 | About 0.3 bytes per parameter | Avoid for Pedacito work |

Rough weight sizes at Q4: a 7B model is about 4 to 5 GB, a 14B model about 9 to
10 GB, a 24B model about 14 to 16 GB, and a 32B model about 19 to 21 GB. Exact
sizes vary by architecture and tokenizer. MLX, EXL2, AWQ, and GPTQ use different
names for quantization. Aim for the equivalent of about 4 bits per weight.

> **Rule of thumb:** if you are unsure, pick a model one size smaller and give it
> more context. Pedacito benefits more from a model that fits with a 16k to 32k
> window than from the largest weights that barely load at 4k.

---

## Common failure modes and fixes

| Symptom | Likely cause | Fix |
|---|---|---|
| "Kept running past the token limit", or no JSON | Thinking on with a small answer budget | Set `disable_thinking = true` for the worker, or raise `max_tokens_answer` |
| Empty answer with hidden reasoning | Thinking runaway | Pedacito retries with thinking off. Set it off by default for small models |
| "search block not found" | The model copied line numbers, or the file shifted | Narrow the task. Pedacito re-anchors. Check the model's edit-format score in calibration |
| Answers are vague, or name the wrong file | The map is too compressed, or the model is weak at tool choice | Raise `flat_map_token_budget` or the context, or use a model that is better at tool calls |
| The model ignores tools | Grammar and native mode do not match | Run `pedacito calibrate` and compare `tool_mode = "grammar"` with `"native"` |
| Slow after a few minutes | The model spilled out of VRAM, or the context is too large | Lower the context or quantization. Watch GPU memory during a run |
| Role switches take a minute | Different models on one GPU reload their weights | Use the same model for the roles, or accept the load cost |
| Good chat, bad edits | The model is not edit-oriented | Prefer a coding or instruct model. Check first-apply-clean in `eval` |

---

## Quick checklist

- [ ] Set `vram_gb` to the memory actually available to the server.
- [ ] Start with Q4_K_M, and leave 1.5 to 2.5 GB for the KV cache and overhead.
- [ ] Under 8 GB, use a 4B to 7B instruct or non-thinking worker, with thinking off.
- [ ] At 8 to 16 GB, keep the worker non-thinking, and try thinking only for the
      planner or verifier.
- [ ] At 24 GB, measure thinking on and off before making it the default.
- [ ] Run `pedacito calibrate` once per model and quantization.
- [ ] Compare candidate models with the eight benchmarks, on the same hardware.
- [ ] Run `pedacito eval` before and after a change, and use `--baseline` as a gate.
- [ ] Judge by first-apply-clean and token and time numbers, not pass rate alone.
- [ ] Keep role routing simple on a single GPU. Every model switch can reload.
- [ ] Do your first dozen real tasks without `--apply`, then use `--review`.
- [ ] Run `pedacito config --doctor` once per server to confirm its JSON tier.
- [ ] With two GPUs, set `scout_profile` to a 4B to 9B profile, and keep the 27B to
      35B model as the active architect.
