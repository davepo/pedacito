"""The Config dataclass, field metadata and structural presets.

Split out of the single-module `pedacito.config` in WP-5001A. Every name is
re-exported from `pedacito.config`, so existing imports keep working.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, fields

from .. import kvcache as kv_cache_mod


@dataclass
class Config:
    """All Pedacito settings with their defaults; see `load()` for assembly."""

    # --- Hardware (mandatory for local model servers) ------------------------
    # Total GPU VRAM in whole gigabytes. auto_fit combines it with the model's
    # file size (queried from the server) to estimate how much context fits,
    # keeping 0.5 GB free. 0 = unset; load() rejects that for local servers.
    vram_gb: int = 0
    # KV-cache quantization the server was loaded with, so the VRAM estimate
    # does not assume a 16-bit cache. Accepted: f16/fp16/bf16, f32/fp32, q8_0,
    # q6_k, q5_1, q5_0, q4_1, q4_0, iq4_nl, iq4_xs (case, dots and hyphens are
    # normalised). Empty = 16-bit.
    k_cache_quant: str = ""
    v_cache_quant: str = ""
    # Measured KV-cache bytes per token; 0 = estimate from the model size.
    # Bypasses both the size proxy and the quantization adjustment.
    kv_cache_bytes_per_token: int = 0

    # --- Server connection ----------------------------------------------------
    base_url: str = "http://localhost:1234/v1"
    api_key: str = "lm-studio"
    # Name of an environment variable holding the API key (hosted APIs only).
    # Storing the variable name instead of the secret keeps the key out of the
    # config file; `llm.py` reads it at request time.
    api_key_env: str = ""
    # Optional OS keychain reference `<service>/<account>` (or `<account>`,
    # defaulting the service to `pedacito`), resolved lazily via the optional
    # `pedacito[keyring]` package. Alternative to `api_key = "keyring:..."`.
    api_key_keyring: str = ""
    # Named credential slot (F-04 / WP-9012): a credential id defined in the
    # USER config's [credentials.<id>] table, e.g. "deepseek:coding_plan",
    # "deepseek:payg", "zai:token_plan" or "gemini:free". load() resolves it
    # into api_key_env / api_key_keyring and billing_mode (only an explicit
    # api_key_env beats it; the inline api_key lint stays active).
    api_key_ref: str = ""
    # Billing mode of the active credential: "payg" (metered, USD spend),
    # "token_plan" / "coding_plan" (flat-rate; $0 marginal spend telemetry),
    # or "free". Feeds cost reporting and the per-credential rate-limit
    # cooldown scope (deepseek:coding_plan vs deepseek:payg).
    billing_mode: str = "payg"
    # Named provider credentials, keyed by credential id -> {provider, label,
    # api_key_env, api_key_keyring, billing_mode}. Strictly USER-level config:
    # the loader strips [credentials] from any project .pedacito.toml, and the
    # GUI refuses to write a credential (or a plaintext api_key) into one.
    credentials: dict = field(default_factory=dict)
    # Local-only speech-to-text selection. Optional backends are loaded on use.
    auto_resume_rate_limits: bool = False
    voice_backend: str = "auto"
    voice_model: str = "base"
    # Explicit local whisper.cpp executable; project values are trust-gated.
    whisper_cpp_bin: str = ""
    # Runtime/provider label for this server: "lemonade", "llama-server",
    # "strata", "avalon", "local-moe", "lmstudio", "ollama", ... It selects
    # the server-control endpoints in servers.py and the execution profile
    # ("local-moe" for tiered MoE servers). Empty = detect from the profile
    # name and endpoint.
    provider: str = ""
    # Route Anthropic's own API (api.anthropic.com, or a provider labelled
    # "anthropic") through the native /v1/messages transport, which is the only
    # surface that supports prompt caching, streaming usage, extended thinking,
    # tools and images. false falls back to the OpenAI-compatible shim.
    anthropic_native: bool = True
    # Route Google Gemini (generativelanguage.googleapis.com without /openai,
    # or provider = "gemini") through the native /v1beta generateContent
    # transport (thought parts, inline images, function declarations, thinking
    # budgets, and cachedContent). false falls back to the OpenAI-compatible shim.
    gemini_native: bool = True
    # Opt-in OpenAI Responses API (/v1/responses) transport for o3/o4/GPT-5
    # reasoning models, preserving encrypted reasoning state across multi-turn
    # tool loops, prompt_cache_key, and reasoning/cached token accounting. Also
    # active when provider = "openai-responses".
    openai_responses: bool = False
    # Optional commands that start/stop a single-model local daemon when the
    # server has no HTTP load/unload endpoint. Run with shlex.split and
    # shell=False; {model} is replaced by the model id. Use them only for a
    # server you control: loading and unloading are deliberate actions.
    load_cmd: str = ""
    unload_cmd: str = ""
    # When a run starts on one configured local server, unload models resident
    # on the other local servers before the request goes out (a tiered MoE
    # server and a dense llama-server cannot share the same VRAM/RAM safely).
    # Servers are probed with a 1.5 s timeout; no other server is touched.
    auto_evict_servers: bool = True
    model: str = "google/gemma-3-27b"
    # Optional local LoRA adapter for compatible local servers (llama.cpp /
    # llama-server, Lemonade, vLLM, or a generic local loopback/LAN server):
    # a server-advertised adapter id or a local .gguf adapter file. Empty =
    # no adapter. Passed only to compatible local endpoints; hosted APIs and
    # native Responses/Anthropic/Gemini transports never receive it.
    lora_adapter: str = ""
    # Local directories scanned for .gguf LoRA adapter files (a TOML list;
    # PEDACITO_LORA_ADAPTER_DIRS overrides). "~" is expanded, missing
    # directories are skipped, and only local files are inspected (no
    # downloads). Used by auto-discovery in the GUI/TUI and `pdc profile`.
    lora_adapter_dirs: tuple[str, ...] = ()
    # Discovery modality of this model/server: "" (auto-detect from the model
    # id and server metadata), "text", "image", "audio" or "embedding". Only
    # "image" opens the local image-generation path; a profile marked "image"
    # is routed to `generate_image` instead of the text tool loop.
    modality: str = ""
    # The profile in [profiles.*] that serves /images/generations (a local
    # Stable Diffusion / Flux backend, or a hosted image endpoint). Empty =
    # auto-detect the first image-model profile.
    image_profile: str = ""
    # Opt-in: expose the `generate_image` agent tool. Even with this off, the
    # GUI permission broker can still approve a single call when an image
    # profile is configured.
    allow_image_gen: bool = False
    # Default `size` sent to /images/generations when the caller passes none.
    image_default_size: str = "1024x1024"
    # Default diffusion steps sent to /images/generations (0 = the server's
    # own default).
    image_default_steps: int = 0
    timeout: float = 600.0
    # Seconds without forward progress (response bytes or streamed tokens)
    # before the client aborts a request as stalled. A stalled/crawling local
    # backend used to keep a long client waiting/retrying for minutes; 0
    # disables the progress watchdog (the hard `timeout` still applies).
    progress_timeout: float = 120.0
    # Concurrent requests this endpoint can serve. Local servers default to
    # one stream; a local-moe server is always pinned to 1 (its prefill and
    # weight residency assume a single queue). 0 = let the runtime decide.
    max_concurrency: int = 0
    # Seconds to wait while the server loads a model (unload + read from disk).
    load_wait_seconds: int = 240
    # Stop a batch after this many failures in a row.
    max_consecutive_failures: int = 3
    # How the tool loop's JSON response is requested:
    #   "schema" -- full json_schema; grammar-constrained on llama.cpp-based
    #     servers. The local default.
    #   "object" -- {"type": "json_object"}, for hosted APIs that reject
    #     json_schema (DeepSeek and most others).
    # Also accepted: "json_object", "json" (-> "object"), "json_schema" (-> "schema").
    json_mode: str = "schema"
    # How lookup steps are produced: "grammar" (a JSON schema constrains the
    # sampler), "native" (the model's own tool-call channel: better for models
    # trained on tool calling), or "plain" (a deterministic plain-word gather
    # format -- `action read / file x.py / lines 10 to 40` or `key: value`
    # lines -- for models that emit words more reliably than JSON). `pedacito
    # calibrate` measures all of them on your model and the card picks; set it
    # here to force one.
    tool_mode: str = "grammar"
    # Which execution engine runs a task:
    #   "auto" -- the default: a deterministic selector picks one of the five
    #     loops below from measured model/context/task signals (constrained
    #     local models -> micro_step, capable bounded tasks -> direct,
    #     high-context complex refactors -> deep_refactor, hosted/local-MoE
    #     or calibrated-native defaults -> interleaved, unclassifiable local
    #     models -> two_phase).
    #   "two_phase" -- the classic gather-then-answer ladder, still the right
    #     engine for tiny/small/medium local models.
    #   "interleaved" -- the agentic loop: one conversation where the model
    #     reads, edits, runs tests and fixes until the task is done.
    #   "direct" -- minimal-overhead read -> edit -> verify loop for capable
    #     large/frontier models on bounded tasks.
    #   "micro_step" -- tightly bounded single-symbol/single-file
    #     plan -> edit -> static-check -> verify ratchet for 4B-9B local
    #     models or tight (<=16K) context windows.
    #   "deep_refactor" -- discovery -> dependency/impact map -> staged
    #     patchset -> full verification for complex multi-file changes on
    #     high-context capable models.
    execution_mode: str = "auto"
    # In `auto` mode, constrained local cases (4B-9B model / <=16K effective
    # context / low edit-fidelity card) choose the tighter micro_step loop when
    # true; false keeps the classic two_phase ladder for those cases.
    edit_ratchet: bool = True
    # Target maximum prompt-prefill latency in seconds for local models (e.g.
    # 10.0 caps map/gather budgets using the card's measured prefill tok/s so
    # interactive turns stay responsive). 0.0 = disabled.
    max_prefill_seconds: float = 0.0
    # Run the automatic 8s Tier-0 micro-calibration the first time an unseen
    # local model is loaded, so prefill/decode speed and native-tool support
    # are measured instead of guessed.
    auto_micro_calibrate: bool = True
    # Engine-level constrained JSON. On (the default), every schema
    # request -- the gather tool loop and plan calls -- is sent as
    # response_format {"type": "json_schema", "strict": true} so OpenAI-compatible
    # servers (llama.cpp, Lemonade `lemond`, LM Studio, Ollama /v1, vLLM, OpenAI,
    # DeepSeek) constrain token sampling to valid tool-call JSON: zero syntax
    # retries. A server that answers HTTP 400 for that mode is downgraded
    # automatically (to json_object, then to plain JSON prompting) with the
    # verdict cached per (base_url, model), so no call ever fails over schema
    # support differences. false skips the engine grammar entirely.
    enforce_json_schema: bool = True
    # Set by load() when the server is recognised as a hosted API (by URL or a
    # "deepseek" model name). Not a config key. Forces json_mode to "object"
    # unless the user set json_mode explicitly.
    _hosted_server: bool = False

    # --- Generation -----------------------------------------------------------
    temperature: float = 0.2
    # Per-phase overrides for the phases that copy text character for character
    # (the answer and the repair re-asks). None = the global `temperature`;
    # 0 is greedy decoding. The answer defaults to 0.3: warm enough to escape
    # degenerate verbatim loops, cool enough to copy SEARCH text exactly (the
    # old greedy 0.0 froze weak local models into repetition). The repair
    # re-asks default to None (the global value). Gather keeps the global
    # value. `best_of` samples its extra candidates at the answer temperature
    # + 0.4. Creative/design tasks raise the answer temperature to >= 0.6.
    temperature_answer: float | None = 0.3
    temperature_repair: float | None = None
    # Hosted APIs (a non-local base_url) tune their own sampling per model:
    # by default pedacito sends them NO temperature/top_p/top_k/min_p/
    # repeat_penalty at all, so the provider's defaults apply. Set true to
    # send the configured temperature anyway; hosted_temperature pins one.
    send_temperature_to_hosted: bool = False
    # A temperature pinned for hosted endpoints (e.g. 1.0 for Claude). Unset
    # = omit temperature unless send_temperature_to_hosted is true. Local
    # servers never read this key.
    hosted_temperature: float | None = None
    # Extra sampler parameters (top_k, min_p, repeat_penalty, seed, stop, ...)
    # merged verbatim into every /chat/completions body; model, messages and
    # stream cannot be overridden. Best placed in a profile, because hosted
    # APIs reject the parameters local runtimes accept:
    #
    #   [profiles.lmstudio.sampler]
    #   top_p = 0.95
    #   top_k = 40
    sampler: dict = field(default_factory=dict)
    max_tokens_summary: int = 220
    # One tool call plus a short note; the schema puts the action first so a
    # truncated reply loses only the explanation. Hosted presets use ~2000+:
    # servers that ignore response_format let the model free-form around the
    # JSON. Keep in sync with PRESETS below (tests assert the hosted value).
    max_tokens_step: int = 700
    max_tokens_answer: int = 3000

    # --- Map tiering ----------------------------------------------------------
    # Use the full flat map when it fits this budget; otherwise fall back to
    # per-file cards and let the model descend with `outline`.
    flat_map_token_budget: int = 4000
    # Attach L<start>-<end> to names on file cards (saves an `outline` call).
    file_card_line_ranges: bool = True

    # --- Indexing -------------------------------------------------------------
    # Classes shorter than this are indexed as one chunk instead of per-method.
    class_split_lines: int = 60
    # A function/method (or module preamble/trailing block) larger than either
    # limit is split at top-level statement boundaries into name#2, name#3, ...
    max_unit_lines: int = 220
    max_unit_chars: int = 12000
    # Token guard (~3.6 chars/token) for small contexts; 0 disables.
    max_unit_tokens: int = 3000
    # Lines repeated between line windows when one giant statement must be
    # windowed. 0 = disjoint; statement-boundary splits never overlap.
    unit_overlap_lines: int = 0
    # Chunks larger than this get their source truncated before summarising.
    max_chunk_chars: int = 6000
    # Skip summarising trivially short chunks; the signature says enough.
    min_lines_to_summarise: int = 4
    # Summarisation rationing: a docstring is already a summary, and a method
    # is covered by its class summary plus its signature.
    summarise_methods: bool = False
    summarise_documented: bool = False

    # --- File selection -------------------------------------------------------
    # Index non-Python files (.md .csv .json .toml .yaml ...) structurally:
    # the map shows a CSV's columns or a config's sections; contents are never
    # pulled into the map.
    include_references: bool = True
    # Extra extensions to treat as reference files, e.g. [".jinja", ".proto"].
    extra_extensions: tuple[str, ...] = ()
    # Above this size a reference file is recorded by name and header only.
    max_reference_bytes: int = 2_000_000
    summarise_references: bool = False
    # Concurrent summary requests while indexing; 0 = auto (hosted APIs 4,
    # local servers 1 -- a single GPU queue gains nothing from more).
    summary_workers: int = 0
    # Short units (<= 25 lines) summarised N per request while indexing; 1 = one
    # per request. Fewer round-trips and prefills for a model that follows
    # "reply with N numbered lines" (calibrate shows whether yours does).
    summary_batch: int = 1
    # After a task, re-summarise up to this many changed/new units so edited
    # files keep their map text (0 = never; `pedacito index` does the rest).
    refresh_summaries: int = 12
    # Debounced incremental AST watcher: when True, the GUI/CLI keeps the
    # SQLite index store in step with file edits between manual rebuilds.
    index_watch: bool = False
    # Quiet period (ms) the index watcher coalesces save bursts into one
    # incremental reindex pass.
    index_watch_debounce_ms: int = 500

    # --- Agent loop -----------------------------------------------------------
    # Include the repository's PEDACITO.md / AGENTS.md / CLAUDE.md in every prompt.
    use_project_instructions: bool = True
    max_instruction_chars: int = 2000
    # Cap on the model's own checklist when injected into a prompt.
    max_todo_chars: int = 1500
    # Hard lookup limit for the gather phase; 0 = none (token budget, the
    # global bounds below, and the model's `done` are the only bounds).
    # `--steps N` sets it for one command.
    max_steps: int = 0
    # Action-independent global safety bounds that still apply when
    # max_steps = 0 removes the lookup cap: a hard ceiling on total LLM
    # invocations per task, and a ceiling on consecutive gather steps that
    # show no progress (add no new unread line span to the read ledger and
    # resolve no new symbol). Either ceiling ends gather cleanly with a
    # harness note and the run moves on to the answer phase. 0 = off.
    max_total_model_calls: int = 600
    max_no_progress_steps: int = 4
    # Task-level budget guard (BUG-218): ceilings on ONE task's total
    # completion tokens and wall-clock seconds, gather + answer + repair
    # together. max_total_model_calls bounds gather only; without these a
    # small model can regenerate rejected drafts until the per-call answer
    # budget is spent many times over (one 4B run: 74k output tokens, 836 s,
    # zero edits). When a ceiling is hit the task stops re-asking and reports
    # what landed. 0 = off. `ask --max-minutes N` sets max_task_seconds.
    max_task_completion_tokens: int = 250000
    max_task_seconds: int = 5400
    # Dynamic tool schema pruning: keep the core navigation actions always
    # available, but omit an enabled optional/specialized action from the
    # prompt schema once the repository's tool-use stats show it has gone
    # unused for `tool_prune_after_tasks` tasks and the current task text has
    # no trigger keyword for it. Disabled actions are already omitted.
    dynamic_tool_pruning: bool = True
    # Consecutive tasks a tool may go unused before pruning considers it.
    tool_prune_after_tasks: int = 10
    # Deterministic repository micro-facts: remember commands that have proved
    # successful here (>=2 runs, or a success after an earlier failure) in
    # .pedacito/micro_facts.json and inject the confirmed ones into the stable
    # session prefix. A later failure retires the stale fact immediately.
    micro_facts: bool = True
    # Token cap for the injected micro-fact block.
    max_micro_fact_tokens: int = 150
    # Step-0 prefetch: read up to this many task-named files / task-named
    # symbols before the first model step (0 = off). Prefetch reads do not
    # count toward max_steps and are capped at a quarter of the observation
    # room. Off by default: only enable it after it measures a win.
    prefetch_targets: int = 0
    # Limit on follow-up answer turns when the model defers remaining work;
    # 0 = no limit (stops on NOTHING MORE or when no blocks are produced).
    max_completion_rounds: int = 0
    # Limit on continuation turns when a reply is cut off mid-block; 0 = no
    # limit (the continuation char budget is the real bound).
    max_continuation_rounds: int = 0
    # Rounds of `NEED path/to/file.py:120-168` exact-span rehydration allowed
    # per answer, repair or verifier generation: the harness fetches ONLY
    # those spans (hash-checked, token-clipped like a `read`), APPENDS them
    # at the conversation tail so the prompt-prefix cache survives, and
    # re-asks. 0 disables the directive (repair auto-rehydration still
    # records evidence but is bounded by its own rounds counter).
    max_rehydration_rounds: int = 2
    # Ceiling on one NON-read observation (grep, run, mcp, ...), in tokens;
    # 0 = auto (a quarter of the usable window, 300-2200).
    max_observation_tokens: int = 0
    # Hard cap on source the gather phase may accumulate.
    max_gathered_chars: int = 24000
    max_read_lines: int = 200
    # Hard per-observation token budget for `read` and `context` during
    # gather, enforced BEFORE the source is shown and before the span
    # ledger sees it; 0 = off. Tokenizer-aware: the server's calibrated
    # chars-per-token when `pedacito calibrate` measured one, ~3.5
    # chars/token otherwise. Truncation is strict at whole-line boundaries
    # and the ledger records only the lines actually displayed, with a
    # next_start hint so the model can continue where the clip landed.
    max_read_tokens: int = 1200
    # Attach the enclosing signature and module imports when a `read` starts
    # mid-file.
    read_context_hint: bool = True
    # When a `read` targets a class/module larger than the read budget,
    # return a deterministic AST skeleton (signatures + docstrings +
    # [lines X-Y] pointers, bodies folded) instead of the first page of the
    # giant unit; continuation parts of a split definition auto-merge into
    # one span either way. Set false for the old truncated-read behaviour.
    read_skeleton: bool = True
    # After each `auto` task (when no --verify command is set), run the
    # project's detected linter/type checker and feed failures into the repair
    # rounds. Off by default: pre-existing lint issues would be blamed on the
    # task. The `diagnose` tool is available whenever allow_shell is on.
    auto_diagnostics: bool = False
    diagnostics_timeout: int = 90
    max_diagnostics_chars: int = 8000
    # Opt-in autofix ladder (§3.4): before the model repair rounds, run the
    # project's own deterministic formatters/linters (`ruff check --fix`,
    # installed Biome or ESLint `--fix`, `gofmt`, `cargo fmt`, then
    # `cargo clippy --fix`) on an independent no-link shadow copy and commit a
    # candidate ONLY when the baseline finding identity set strictly shrinks,
    # no new findings appear, and the impacted tests actually run and stay
    # green relative to a green baseline. Missing tools, no tests, a red
    # baseline, timeouts, out-of-scope mutations or a preimage hash mismatch
    # discard the candidate (verified=false), never "green". Runs commands, so
    # it is an EXEC_FIELDS setting: a project's own `.pedacito.toml` cannot
    # turn it on until `pedacito trust`. Off by default.
    autofix_enabled: bool = False
    # After every applied edit, run the cheap per-file check (one linter run
    # per changed file, else a syntax parse) and feed back only findings that
    # were NOT in the file before the task (baseline diff), in at most
    # repair_rounds fix rounds. On by default: unlike auto_diagnostics the
    # baseline keeps pre-existing issues out of the feedback.
    post_edit_check: bool = True
    # Static analysis gate (TECHNIQUES.md #19): before any test/lint
    # subprocess, check the changed Python files for undefined names, bad
    # `__all__` entries, and import placement with ruff (five rules, no
    # config), falling back to a pure-AST resolver when ruff is missing,
    # fails, or exceeds the timeout. Only errors the task itself introduced
    # (diffed against the project state from before the step) trigger the
    # cheap repair microloop -- zero tokens spent on a missing import that
    # seconds of subprocess time would also have found.
    static_gate: bool = True
    # Seconds to wait for one ruff run before falling back to the AST gate.
    static_gate_timeout: float = 3.0
    # Deterministic import auto-healing (TECHNIQUES.md #19): before a static
    # F821 finding is sent to the model, insert the one import that provably
    # fixes it -- a stdlib top-level module, or a public function/class defined
    # in exactly one project file. Anything ambiguous falls through to the
    # normal repair round untouched.
    auto_heal_imports: bool = True
    # Frontend DOM contract gate (TECHNIQUES.md #23): for projects with
    # HTML/JS/CSS, a deterministic zero-token check before the test
    # subprocess -- every local <script src>/<link href> target must exist,
    # every literal getElementById('#id')/querySelector('#id') must match an
    # id the HTML defines (literal JS-created ids count; dynamic template
    # ids suppress the check), and changed JS files must parse (`node
    # --check` or tree-sitter). Violations feed the same cheap repair loop.
    frontend_contracts: bool = True
    # Non-Python deterministic gates (WP-5105): when non-Python files change,
    # run the project's own installed checkers -- tsc/biome/eslint (TS/JS),
    # cargo check (Rust), go vet (Go) -- and feed only NEW diagnostics (diffed
    # against a pre-edit baseline) into repair. Read-only linters/checkers that
    # reuse the existing toolchain detection and execution boundary; a missing
    # tool is reported unavailable, never a crash or a failed green Python run.
    lang_gates: bool = True
    # Restrict what one task may WRITE: existing files can only be modified,
    # moved or deleted when the task title names them or the lookup phase read
    # them; brand-new files are always allowed. Off by default.
    auto_allowlist: bool = False
    # Optional MCP client: exposes one `mcp` action plus a short tool catalog.
    allow_mcp: bool = False
    # Server definitions, two formats: a list of legacy command strings (each
    # one stdio server, used by the `mcp` action's catalog), or named
    # [mcp_servers.<name>] tables carrying command/args (stdio) or url (HTTP),
    # plus env, enabled (default true) and trusted (default false). The named
    # tables feed the pruned, permission-gated `mcp_call` action.
    mcp_servers: dict = field(default_factory=dict)
    mcp_timeout: int = 30
    # Gate for the named-server `mcp_call` path, independent of allow_mcp.
    enable_mcp: bool = True
    # Opt-in sandboxed Python MCP Codemode (`mcp_code` gather action): lets the
    # model chain and filter multiple MCP tool calls in one turn inside a tiny
    # AST-whitelisted, step-bounded Python subset (zero import/eval/exec/dunder,
    # bounded loops, wall-clock timeout, per-snippet call cap). OFF by default:
    # with it off, `mcp_code` never appears in the gather schema or prompt, so
    # the small-model prompt prefix is byte-for-byte unchanged. It widens the
    # MCP execution surface, so it is an EXEC_FIELDS setting (trust-gated).
    mcp_codemode: bool = False
    # Per-snippet ceiling on `mcp.call(...)` invocations (clamped 1..32).
    mcp_codemode_max_calls: int = 8
    # Wall-clock seconds allowed for one snippet (clamped 1..60).
    mcp_codemode_timeout: int = 20
    # Optional LSP: exact definition/references/hover/diagnostics through a
    # language server on PATH (or `lsp_servers` per extension). Off by default:
    # a server can use significant RAM and is another external process.
    allow_lsp: bool = False
    lsp_servers: dict = field(default_factory=dict)
    lsp_timeout: float = 10.0
    # Opt-in diagnostics gate for symbol edits: compares language-server
    # diagnostics before and after the edit within one 2.9 s budget and feeds
    # only NEW findings on changed lines to repair. Needs allow_lsp too.
    lsp_diagnostics_gate: bool = False
    # Opt-in API-oracle enrichment: after the static `.pyi`/`.py`/`.d.ts` index,
    # allow the resolved toolchain to EXECUTE `go doc`, offline `cargo
    # metadata --offline --no-deps`, or the project interpreter's `inspect`.
    # `allow_shell` and the unified policy engine must also allow it. Static
    # indexing never imports package code, runs a script or touches the
    # network; off by default.
    api_oracle_exec: bool = False
    # Let the gather loop create/overwrite files via `write`, grow them with
    # `append`, and rename/remove them with `move`/`delete`. Built-in default
    # false keeps direct Config()/headless runs fail-closed. In a fresh
    # interactive config this key is left unset: each write is then prompted
    # through the live permission broker (or Diff Review under workspace-write
    # sandboxing) instead of dead-ending. An explicit `allow_write = false`
    # in a config layer disables writes even when a broker is present; `true`
    # grants them without asking. See `capability_prompted_default`.
    allow_write: bool = False
    # Ceiling on one `write` call's contents, in characters.
    max_write_chars: int = 200_000
    # Maximum lines one reply may emit for one file (gather `write` or
    # answer-phase edit block). 120 keeps a step under deepseek-chat's ~8k
    # output-token ceiling; raise it only if the provider allows longer
    # messages, otherwise clean steps become mid-string truncations.
    max_write_lines: int = 120
    # Let the gather loop run ONE command per step and feed its output back.
    # Commands run WITHOUT a shell (argv only), so pipes, redirection and `&&`
    # do not work. Built-in default false keeps headless/direct runs
    # fail-closed. In a fresh interactive config it stays unset so each
    # command is prompted through the live shell/permission broker approval;
    # an explicit `allow_shell = false` disables it even with a broker, while
    # `true` allows it without asking.
    allow_shell: bool = False
    # Background dev servers: start a command, keep it alive, capture its log,
    # and stop it later (`serve` action or `pedacito serve`). This can run
    # arbitrary commands, so it is a separate opt-in from allow_shell.
    allow_serve: bool = False
    serve_wait: float = 3.0
    # Seconds before a `run` command is killed.
    shell_timeout: int = 600
    # Kill a `run` command after this many seconds with NO output (keeps GUI
    # apps and servers from blocking the agent); 0 disables the idle rule.
    shell_idle_seconds: int = 10
    # Optional executable allowlist for `run`, e.g. ["pytest", "python"];
    # empty = any executable once allow_shell is on.
    shell_allowlist: tuple[str, ...] = ()
    # Per-project shell allow-rules: a table mapping absolute project roots
    # to pattern lists, e.g. { "/home/me/proj" = ["pytest *", "cargo test *"] }.
    # A matching `run` command skips the permission prompt in that project
    # only. Rules never cover package installs, shells or commands carrying
    # chaining metacharacters (; && || | backticks $()). The GUI/TUI "allow
    # in this project" answer writes them here. Trust-gated like
    # shell_allowlist: a project config's rules apply only after `pedacito
    # trust`.
    shell_allowlist_by_project: dict = field(default_factory=dict)
    # Cap on command output fed back to the model, in characters.
    max_shell_output_chars: int = 8000
    # Let the gather loop capture the screen as text (pixel statistics, OCR,
    # optional vision-model description). Off by default: it captures the whole
    # desktop; launching an app via `command` also needs allow_shell.
    allow_screenshots: bool = False
    # Seconds to wait after launching before capturing; the action's `start`
    # value overrides it.
    screenshot_wait_seconds: int = 5
    # Let the gather loop open a URL in a headless browser, interact, capture
    # the page and read its text. Can reach any http(s) URL: a trust decision
    # like allow_shell. Needs the optional Playwright install:
    #   pip install "pedacito[browser]"
    #   python -m playwright install chromium
    allow_browser: bool = False
    # Seconds to wait after navigation/interaction before capturing.
    browser_wait_seconds: int = 3
    # Seconds to wait for a launched server to print its localhost URL.
    browser_server_wait_seconds: int = 15
    browser_headless: bool = True
    # Per-navigation/action timeout in seconds.
    browser_timeout_seconds: int = 20
    # Built-in web tools: `fetch_url` (read an external page) and `web_search`
    # (look up online documentation). Standard library only -- no Playwright,
    # no extra install. Off by default: with it off, a web-tool attempt still
    # reaches the GUI Permission Broker, so a human can allow or deny each
    # call (and flip this setting from the modal). A task naming a URL or
    # web-intent words offers the tools even while it stays off. Loopback,
    # link-local/metadata and private-network hosts are refused outright
    # unless named explicitly in fetch_allowed_hosts.
    enable_web: bool = False
    # Multimodal model id (same server) used to describe a captured screenshot;
    # empty = pixel statistics and OCR text only.
    vision_model: str = ""
    vision_max_tokens: int = 400
    # When a `grep` finds nothing, fall back to the server's /v1/embeddings and
    # report the closest indexed units by meaning. Off by default: needs an
    # embedding model and one embedding pass over the index (then cached).
    semantic_search: bool = False
    # Embedding model id; empty = the chat model.
    embedding_model: str = ""
    semantic_top_k: int = 5
    # Cosine similarity below this is not shown; scales differ by model.
    semantic_min_score: float = 0.2
    # Read-only `diff` action: compare the working tree against Pedacito's
    # pre-write snapshots (.pedacito/backups/). Set false for models it confuses.
    allow_diff: bool = True
    # EXPERIMENTAL: require only `action` and `reasoning` in the gather step
    # schema so grammar-constrained decoding may omit unused fields (~20-40
    # output tokens per step). Off by default: all-required keeps the grammar
    # simplest for small models.
    compact_step_schema: bool = False
    # Put `reasoning` FIRST in the gather step schema, so the model states what
    # it needs before it picks the action. On by default. None = the model card
    # decides (`pedacito calibrate` measures both orders); true/false forces it.
    step_reasoning_first: bool | None = True
    # Show three worked steps from this project (grep, read, done) once in the
    # first user turn, between the map and the task, even when a grammar or
    # native tool call guarantees the format. None = the model card decides.
    fewshot_steps: bool | None = None
    # Treat a creation of a new path paired with a block that empties an
    # existing same-extension file as a real move (old file deleted). Set
    # false for strict create+clear semantics that never delete automatically.
    allow_rename: bool = True
    # Anchor a search block that doesn't match exactly to the most similar
    # window of the file. Off by default: edits then either match exactly (up
    # to whitespace) or fail. A window must score at least fuzzy_min_ratio and
    # clearly beat the runner-up; such edits are flagged as approximate.
    fuzzy_match: bool = False
    fuzzy_min_ratio: float = 0.85
    # Repair round-trips per apply when a search/replace block fails to match.
    repair_rounds: int = 2
    # On a successful repair, pop the failed draft and its error-diagnostic
    # turns from the conversation tail back to the snapshot taken before the
    # hunk/repair request. The KV prefix at that earlier position is reused
    # instead of carrying broken code into later hunks. Exhausted repairs keep
    # their final failure state intact for telemetry and failure memory.
    collapse_repair_turns: bool = True
    # Ask the model to open an edit reply with 1-3 lines naming the file, the
    # lines or symbol it will change, and why (and to put no other text between
    # or inside blocks). On by default. Set false to ablate it. A prompt
    # override (`.pedacito/prompts/edit_format.md` or `answer.md`) bypasses it.
    edit_plan_brief: bool = True
    # Symbol-anchored incremental edit-verify microloops. On a multi-hunk or
    # multi-file task the model first emits structured edit intents
    # ([{file, symbol, intended_change}]); the harness then resolves one symbol
    # at a time, appends its exact current body, takes exactly ONE
    # SEARCH/REPLACE hunk at the answer temperature, dry-applies it, runs the
    # deterministic checks plus the in-process AST/tree-sitter syntax gate,
    # and only then writes it. The temporary source is replaced by a one-line
    # `[EDITED file:symbol]` receipt before the next symbol, so a 4B-9B model
    # never has to hold or emit a huge multi-file patch in one reply. The full
    # impacted-test and lint pass still runs once after all hunks land.
    # Model cards make it an explicit choice for weaker edit-format scores;
    # an explicit false here wins and keeps the ordinary single-reply path.
    incremental_edit_loop: bool = True
    # Edit reply mode: "legacy" (search/replace blocks, the default) or
    # "structured" (one strict JSON object with `version`/`intents`/`edits`,
    # locally validated and applied atomically). An explicit user value beats
    # the model card (`pedacito calibrate` measures all three arms).
    edit_mode: str = "legacy"
    # Edit block style: "quote" (SEARCH quoting is the default), "anchor"
    # (SYMBOL anchors with a full new definition are the default; SEARCH only
    # for small edits outside a definition), or None = the model card decides
    # (`pedacito calibrate` measures both). Only used in `edit_mode = "legacy"`.
    edit_style: str | None = None
    # Creative/design mode: a Senior Product Engineer & Visual Designer
    # persona, warmer answer sampling (>= 0.6 on local servers), an >= 8192
    # token answer budget, and whole-file HTML/CSS rewrites instead of the
    # smallest-diff discipline. true forces it for EVERY task; with false,
    # creative_auto still detects design tasks (website/portfolio/hero/
    # redesign prompts, .html/.css/.svg/.jsx/.tsx/.vue/.svelte targets).
    # CLI: --creative. TUI: /creative on|off|auto. GUI: the composer toggle.
    creative_mode: bool = False
    # Auto-detect creative/design tasks when creative_mode is false. Set
    # false (with creative_mode false) to keep the surgical edit discipline
    # for every task (/creative off).
    creative_auto: bool = True
    # Extra temperature added to the answer baseline in Creative/design mode:
    # the sway is RELATIVE to the profile's calibrated baseline, not a static
    # floor. None = automatic by tier (+0.20 for tiny/small, +0.30 otherwise);
    # an explicit float in [0.0, 0.8] overrides it. The sway is capped at 0.95
    # (1.0 for an explicit delta) and never lowers the answer below its
    # baseline, so a calibrated 0.6 Gemma becomes 0.9 while a 0.2 tiny model
    # only nudges to 0.4.
    creative_temperature_delta: float | None = None
    # Per-message OUTPUT ceiling the provider honours (hosted APIs cap one
    # reply far below their context window, e.g. ~8k tokens). When >0 and the
    # run targets a hosted API, auto_fit clamps reply budgets to it. Explicit
    # max_tokens_* values win over an auto-detected ceiling, not over one set
    # here. 0 = trust the declared budgets.
    max_output_tokens: int = 0

    # --- Context window -------------------------------------------------------
    # The server-side context length you configured for the model. Used to
    # sanity-check the budgets below. With auto_detect_context, the server's
    # real configured length replaces it, and auto_fit sizes every other
    # budget from the result.
    context_tokens: int = 8192
    # Tokens held back from context_tokens for the reply itself; auto_fit
    # lowers it when the window is too small.
    reserve_tokens: int = 2048
    # Fit every token budget to the real context window before each run
    # (see auto_fit): shrink oversized budgets, grow them when there is room.
    auto_fit: bool = True
    # Probe the server for its configured context length (LM Studio native
    # API, Lemonade /v1/models, Ollama /api/show). Overrides context_tokens
    # unless you set it explicitly. false = trust your file verbatim.
    auto_detect_context: bool = True
    # CFG-02: an explicit context_tokens pin the local VRAM estimate cannot
    # hold by more than 2x is almost always a stale pin copied from another
    # machine. false keeps the pin and warns; true clamps the EFFECTIVE window
    # to the estimate for this process only -- config.toml is never rewritten,
    # so the pin still wins next run if the hardware really changed.
    auto_clamp_context: bool = False
    # max_tokens sent on generation calls; auto_fit clamps it to the window.
    # 0 omits max_tokens from requests entirely.
    request_max_tokens_cap: int = 32768

    # --- Profiling and auto-tuning --------------------------------------------
    # Opt-in advanced profiling (pedacito/profiler.py): combine the live
    # hardware snapshot (free VRAM/RAM, with a source per number) with a cached
    # speed probe and adjust context_tokens, retrieval budgets and timeout.
    # false keeps every existing value exactly as before. Explicit per-key
    # settings always win; tiered local-moe concurrency never leaves 1.
    auto_tune: bool = False
    # Schedule the automatic prefill/generation speed probe after a successful
    # explicit server load (once per server+model, cached for a week). true
    # preserves the historical behavior; false means no probe thread starts
    # after load (an explicit `pedacito profile --run` still works).
    profile_probe_on_load: bool = True
    # Explicit architecture overrides for the footprint estimate. 0 / "" means
    # discover it from llama.cpp /props + /models, Ollama /api/show, then the
    # model name. Set these when a server reports no metadata. Missing fields
    # lower the estimate's confidence instead of being treated as measured.
    model_params_b: float = 0.0
    model_active_params_b: float = 0.0
    model_layers: int = 0
    model_kv_heads: int = 0
    model_head_dim: int = 0
    # Weight quantization: f16/fp16/bf16, f32/fp32, q8/q6/q5/q4/q2 (a full
    # name such as Q4_K_M is accepted). Empty = infer from the model id, then
    # use a conservative 0.6 bytes/parameter.
    model_quant: str = ""
    # "dense" or "moe"; empty = infer from the model id/metadata. An MoE keeps
    # all experts in RAM and only its active experts VRAM-resident.
    model_arch: str = ""

    # --- Project scaffolding (`pedacito new`) ---------------------------------
    # Cap on files a plan may propose; the excess is reported.
    max_new_files: int = 24
    # Spec documents longer than this are truncated, with a warning.
    max_spec_chars: int = 60_000
    # Budgets for the two scaffold calls with no existing answer budget. Thinking
    # is disabled per call, so the whole budget goes to output.
    max_tokens_plan: int = 2000
    max_tokens_build: int = 8000

    # --- Autonomous loop (`pedacito auto`) ------------------------------------
    # A goal becomes a checklist; each task is implemented in a fresh context
    # with the plan file as the only surviving state.
    # Plan file (relative to the project root) used when --plan is not given.
    auto_plan_file: str = "PLAN.md"
    # Shell command run after every task; a failure feeds its output back for
    # repair. Empty = no verification.
    auto_verify: str = ""
    # True: run the auto_verify command ONCE, after the plan's last unchecked
    # task, instead of after every task. A whole-goal check cannot pass
    # mid-plan, so the per-task gate rolls back valid partial fixes; this
    # opt-in defers it (the cheap syntax/static/contract gates still veto
    # every step). CLI: `auto --verify-final`.
    auto_verify_final: bool = False
    # Cap on tasks per `auto` run; 0 = no cap.
    auto_max_tasks: int = 0
    # Wall-clock cap per `auto` run in minutes; 0 = no cap. Checked between
    # tasks, so a running task finishes.
    auto_max_minutes: int = 0
    # Fix rounds per failing verification before a task is given up on.
    auto_repair_rounds: int = 2
    # Green ratchet (TECHNIQUES.md #20): snapshot the project's source files
    # before every `auto` step; when a step fails its check after all repair
    # rounds, undo exactly that step -- restore the files it modified, delete
    # the files it created -- so the workspace is provably back at the last
    # verified-green state and later steps cannot build on wreckage.
    auto_green_ratchet: bool = True
    # Per-step snapshot bounds: a file larger than this is recorded but not
    # copied (rollback leaves it alone); the walk stops after this many
    # files, so one snapshot cannot fill the disk on a vendored monorepo.
    auto_checkpoint_max_file_bytes: int = 1_000_000
    auto_checkpoint_max_files: int = 1_500
    # Verified-green step snapshots kept per project; older ones are pruned
    # when the loop finishes.
    auto_keep_checkpoints: int = 25
    # `new --complex` / `auto`: a source file whose scaffold stub is longer than
    # this is split into several tasks (one per group of top-level
    # definitions). 0 disables splitting.
    auto_split_lines: int = 120
    # pip-install a missing third-party module into the running interpreter
    # when --verify fails on it, then retry. Off by default because the module
    # name comes from model-generated code; with it off the failure is reported
    # as a missing dependency and the repair loop is skipped.
    auto_install_deps: bool = False
    # At the end of a `--complex` build, run the program once: with no --verify
    # a project with main.py is smoke-run (still running at the timeout counts
    # as started); otherwise the entry module is imported. Failures are fed back
    # to the model.
    auto_smoke: bool = True
    auto_smoke_timeout: int = 20
    # Repair rounds for a failing runtime verification.
    auto_verify_rounds: int = 2
    # Contract-first interface locking (`pedacito/spec.py`): every `auto` /
    # `new --complex` task carries the project's exact public signatures, and
    # a deterministic cross-file gate (local `from x import y` existence +
    # call arity) runs after each edit, feeding violations into the repair
    # round. Off = neither the map nor the gate.
    interface_lock: bool = True

    # --- Reasoning models -----------------------------------------------------
    # Reasoning blocks (Qwen-style tags, Magistral's bracket markers,
    # Seed-OSS tags, harmony channels) are always stripped, but generating
    # them costs tokens.
    #   disable_thinking -> ask the model/server for non-thinking mode. Local
    #     servers get the common template switches (enable_thinking=false and
    #     thinking=false); known hosted providers get their own field
    #     (thinking={"type":"disabled"}, reasoning_effort, enable_thinking).
    #     Unknown hosted models get nothing, so a strict API cannot 400.
    #   thinking_suffix -> append a soft switch such as "/no_think" to the last
    #     message. Empty = auto (/no_think for Qwen3/SmolLM3 only).
    disable_thinking: bool = False
    thinking_suffix: str = ""
    # Reasoning effort for models that expose it (local-moe servers such as
    # Strata/Avalon, and reasoning-capable hosted APIs). "default" sends no
    # field at all; "low", "medium" and "high" are forwarded verbatim as
    # `reasoning_effort`. It never clamps sampling: a local MoE keeps its own
    # temperature. TUI: /effort LEVEL. GUI: the Effort selector.
    reasoning_effort: str = "default"
    # Strict ceiling applied to CLI, inline model and UI effort requests.
    max_effort_level: str = "high"
    # Unified thinking level for models that support reasoning control:
    # "default" (let the model/server decide), "off", "on" (for binary
    # toggles), "low", "medium", "high", or "xhigh". Supersedes
    # disable_thinking and reasoning_effort while preserving backwards
    # compatibility. Clamped by max_thinking_level and the model's ThinkingSpec.
    thinking_level: str = "default"
    # Strict ceiling applied to thinking_level requests across config, CLI
    # (--think / --effort / profile:level), TUI (/think / /effort), GUI, and
    # orchestrator overrides. Valid levels: off, on, low, medium, high, xhigh.
    max_thinking_level: str = "high"
    # Allow auto-routing and the campaign orchestrator to dynamically adjust
    # thinking_level per step or work package (respecting max_thinking_level
    # and each model's ThinkingSpec). Set false to keep the configured static
    # thinking_level everywhere.
    allow_orchestrator_thinking_override: bool = True

    # --- Editing --------------------------------------------------------------
    # Snapshot originals into .pedacito/backups/<timestamp>/ before writing;
    # `pedacito restore` puts them back.
    backup: bool = True
    # Write a readable record of each task to .pedacito/sessions/<timestamp>.md.
    log_sessions: bool = True
    # Opt-in full-prompt trajectory export for SFT/GRPO datasets: one JSON
    # file per task under .pedacito/trajectories/, holding the real ChatML
    # messages (unlike replay's hash + preview). Every string is redacted and
    # scanned for secrets; a residual finding is masked or the write refused.
    # Local only, no network or telemetry. `ask --save-trajectory` forces it
    # for one run without changing this key.
    record_trajectories: bool = False
    # Maximum hosted-teacher spend for `pdc distill`.
    distill_max_cost_usd: float = 5.0
    # Preferred optional backend for `pdc train`; empty means choose explicitly.
    train_backend: str = ""
    # Open a side-by-side review page instead of printing a diff. Served from
    # 127.0.0.1 only, since it can write files.
    review: bool = False
    review_port: int = 0          # 0 lets the OS pick a free port
    open_browser: bool = True
    review_timeout: int = 1800    # seconds before an unanswered review expires

    # --- Workspace ------------------------------------------------------------
    # On first run, add .pedacito/ to the project's .gitignore.
    manage_gitignore: bool = True
    # On first run, create a commented .pedacitoignore.
    create_ignore_file: bool = True
    # Parent folder new projects open into by default (`pdc new NAME`, the
    # TUI's /new and the GUI's folder browser). Empty = the current directory /
    # the open project's parent. `~` is expanded with Path.expanduser().
    default_projects_dir: str = ""

    # --- Multi-repo / monorepo workspace (WP-6002) ---------------------------
    # External repository roots to coordinate with this project, each a path
    # relative to the project (or absolute). In-tree monorepo members are
    # discovered automatically; these are SIBLING/out-of-tree roots and are
    # therefore an EXEC_FIELDS setting: an untrusted .pedacito.toml cannot
    # mount an arbitrary out-of-tree directory without `pedacito trust`.
    workspace_roots: tuple[str, ...] = ()
    # Alternate path to a workspace manifest (a `.pedacito/workspace.toml`-
    # style TOML listing external roots). Relative to the project or absolute.
    # Also an EXEC_FIELDS setting, honoured only when the manifest is trusted.
    workspace_manifest: str = ""

    # Read-only external folders the model may read (files, directory
    # listings, `find` and `grep`) WITHOUT a per-file permission prompt: a
    # TOML list[str] of directories, each relative to the project or absolute.
    # Reads are strictly read-only -- writes, edits, moves, deletes, renames
    # and codemods stay confined to the project root -- and every read still
    # passes the sensitive-file gate and realpath symlink containment. This is
    # an EXEC_FIELDS setting: an untrusted `.pedacito.toml` cannot grant reads
    # of an out-of-tree directory until `pedacito trust`. The "Always Allow"
    # answer in the GUI persists the root to the user state store instead, so
    # it is never written to the project config.
    allowed_read_roots: tuple[str, ...] = ()

    # Folders the model may WRITE to outside the project root (a TOML
    # list[str] of directories), gated by diff-gated approval and the hard
    # host denylist. This is a USER-ONLY setting: it can never be set from a
    # project `.pedacito.toml`, even one trusted via `pedacito trust` -- the
    # "Always Allow Folder" answer persists to the user state store
    # (`external_write_roots.json`) instead, never to the project config.
    allowed_write_roots: tuple[str, ...] = ()

    # Profile applied when --profile is not given (or PEDACITO_PROFILE). May be
    # set at the top level of the file, which `--setup` does; must exist in
    # [profiles.*].
    default_profile: str = ""
    # Declarative agent persona applied to `ask`/`chat` (and to workflow nodes
    # that name no persona) when --persona is not given. A name from
    # .pedacito/agents/NAME.md, the user agents directory, or a bundled persona
    # (planner, builder, reviewer, tester, documenter). Empty = no persona.
    # A persona can only narrow permissions and budgets, never widen them.
    default_persona: str = ""
    # Dual-model scout/architect routing: the name of a profile in
    # [profiles.*] whose (typically smaller, faster) model runs the gather
    # lookup loop -- grep, outline, read, symbol, usages, run_test -- while
    # planning, answer synthesis, and all code edits stay on the active
    # (architect) profile. Built for two GPUs, e.g. a 24 GB card holding the
    # 27B/32B architect and a 16 GB card serving a fast scout. "" = gather
    # runs on the active profile too. An unknown or unreachable scout profile
    # warns once and behaves like "".
    scout_profile: str = ""
    # Split-stage hybrid routing: a strong ARCHITECT model plans each task
    # (Stage 1: root cause, target files, exact signatures/contracts, edge
    # cases -- one focused HYBRID_BLUEPRINT call), then the active fast
    # EDITOR model implements that blueprint (Stage 2: gather + edits).
    # Built for one GPU: the architect is evicted before the editor loads
    # (auto_evict_servers), so a 27B planner and a 9B editor share the card.
    # Off by default; selecting an architect model in the GUI/TUI turns it
    # on for the session.
    hybrid_routing: bool = False
    # Where the Stage-1 architect lives: a profile name from [profiles.*],
    # a profile's `provider` label, or a base URL ("http://127.0.0.1:1234/v1").
    # Empty keeps the active endpoint (a second model on the same server).
    architect_provider: str = ""
    # The architect's model id. Empty = hybrid routing stays off even when
    # hybrid_routing is true; a model equal to the active `model` is a no-op
    # (nothing to split). The GUI Options bar and TUI /hybrid set both keys.
    architect_model: str = ""
    # What this profile's model is good at, e.g. ["coding", "testing_qa"].
    # Canonical tags: general, coding, frontend_ui, 3d_graphics_svg,
    # math_algorithms, testing_qa, sql_data, translation_i18n; custom
    # lowercase slugs ([a-z0-9_-]+) are allowed too. Empty = let the model
    # card detect them (`pedacito calibrate` combines name heuristics with
    # six micro-probes); an explicit list always wins over the card. With
    # auto_route_specialties on, each task goes to the profile whose tags
    # best match it, at task boundaries only.
    specialties: tuple[str, ...] = ()
    # Route each task to the best-matching specialist profile (by the tags
    # above) at task boundaries -- never mid-gather, so the server's KV
    # prefix cache survives. On one local server the outgoing model is
    # unloaded before the specialist loads (clean VRAM handoff); profiles on
    # different servers stay warm together. Off by default; `--auto-route`
    # flips it per run.
    auto_route_specialties: bool = False
    # Allow specialist routing to pick a HOSTED (remote API) profile. Off by
    # default: with a local pool, a hosted model that merely carries a matching
    # specialty tag (e.g. deepseek-flash for coding) is never selected, so an
    # --auto-route run cannot silently start spending money. Set true to opt
    # into routing across every configured profile, local or hosted.
    auto_route_allow_hosted: bool = False
    # Optional CPU semantic router (install `pedacito[router]`). Off by default.
    # When on, unified-chat routing and specialty delegation consult a tiny
    # static-embedding model after the deterministic Tier-1 guards (pins,
    # questions, explicit plans, read-only wording). A missing package, a load
    # failure, or a low-confidence answer falls back to the heuristic router,
    # so routing never breaks. Routing runs on the CPU and never calls a server.
    semantic_router_enabled: bool = False
    # The model2vec weights the router loads. The default is bilingual (English
    # and Spanish). "minishlab/potion-base-8M" and "minishlab/blink-8M" are
    # smaller, English-only models for very low-RAM CPUs. Aliases such as
    # "potion-base-8M" are accepted.
    semantic_router_model: str = "minishlab/potion-multilingual-128M"
    # Minimum confidence, from 0.0 to 1.0, for a semantic verdict to win over the
    # heuristic. Out-of-range values are clamped. Lower values route more prompts
    # semantically and make more mistakes.
    semantic_router_threshold: float = 0.65
    # Preset tier ("tiny", "small", "medium", "large", "hosted") for a run
    # with no profile selected; profiles carry their own `tier` key.
    tier: str = ""

    # --- Transport, cost, and budgets -----------------------------------------
    # Ask the server to report usage on streamed replies too (OpenAI
    # `stream_options.include_usage`); without it the answer phase's token,
    # cost, and cache-hit numbers are unknown. A server that rejects the option
    # is remembered and retried without it.
    stream_usage: bool = True
    # Provider cache-affinity key (hosted APIs that support it). "auto" derives
    # a stable hash of the project root and profile; "" sends nothing.
    prompt_cache_key: str = ""
    # Prompt caching on hosted providers: "auto" (the provider table decides),
    # "implicit" (send nothing extra; the provider caches on its own),
    # "explicit" (add `cache_control` markers on the stable prefix), or "off"
    # (no markers and no cache key).
    prompt_cache: str = "auto"
    # Explicit-mode cache TTL: "5m" or "1h" (the provider must support it;
    # otherwise it is ignored with a one-time notice).
    prompt_cache_ttl: str = "5m"
    # Local inference acceleration: `enable_prompt_cache` adds llama.cpp's
    # `cache_prompt` so the KV prefix of the replayed gather context stays
    # resident between steps; `enable_prompt_lookup` adds
    # `prompt_lookup_num_tokens` to switch on n-gram speculative decoding.
    # Both keys only reach self-hosted endpoints (loopback, private LAN, or a
    # local runtime provider name), and an endpoint that answers 400/422 with
    # one attached is downgraded on the spot and remembered per (base_url,
    # model), the same way engine JSON mode learns response_format support.
    enable_prompt_cache: bool = True
    enable_prompt_lookup: bool = False
    prompt_lookup_num_tokens: int = 10
    # Persistent prefix KV cache (opt-in): save/restore a llama.cpp slot's KV
    # cache across restarts (POST /slots/{id}?action=save|restore, filename
    # <sha256[:16]>.bin) so a project warm-starts by replaying the stable
    # messages[0:2] prefix instead of re-prefilling it. Best-effort and
    # local-only; a server without the slot API is silently skipped. Off by
    # default, so default behavior and cold-import latency are unchanged.
    kv_cache_persist: bool = False
    # WP-8106: `draft_model`, `draft_profile` and `prefix_affinity_routing`
    # were removed -- no runtime path ever read them (the inference_opt
    # helpers take explicit arguments). Old files keep loading: the loader
    # accepts and ignores the retired keys (RETIRED_FIELDS).
    # Circuit breaker for repeated transport/server failures. After
    # `circuit_failures` consecutive failures (timeouts, dropped streams, 5xx;
    # not rate limits, context overflows, or 4xx requests) calls fail fast for
    # `circuit_cooldown` seconds instead of retrying a dead server. A success
    # closes the circuit; after the cooldown one probe is allowed.
    circuit_breaker: bool = True
    circuit_failures: int = 4
    circuit_cooldown: float = 60.0
    # Stop BEFORE the next model call once the session's prompt+completion
    # tokens reach this (0 = no limit). `--max-tokens-budget` sets it per run.
    max_total_tokens: int = 0
    # Stop before the next call once the estimated spend reaches this many
    # dollars (needs the price_* fields). 0 = no limit. `--max-cost` per run.
    max_cost: float = 0.0
    # Daily USD spend cap across today's runs (UTC day; needs the price_*
    # fields). 0 = no limit. Wired into the billing ledger's daily_limit_usd
    # so billable calls are refused once today's committed spend reaches it,
    # independently of the session/task `max_cost` cap.
    daily_max_cost: float = 0.0
    # USD per million tokens, for cost reporting and max_cost.
    price_input_per_mtok: float = 0.0
    price_output_per_mtok: float = 0.0
    price_cached_per_mtok: float = 0.0
    # Cache-write tokens (explicit prompt caching) are billed separately from
    # cache reads on Anthropic/DashScope-style providers.
    price_cache_write_per_mtok: float = 0.0
    # Cache storage billed per million tokens per hour. Explicit 0.0 (e.g.
    # DashScope/Qwen $0 storage) is a real binding quote; unset means unknown.
    price_cache_storage_per_mtok_hour: float = 0.0
    # Optional USD per million reasoning tokens, sourced and verified like the
    # other price_* fields (0.0 = unset unless explicitly configured).
    price_reasoning_per_mtok: float = 0.0
    # Strict (reservation-based) cost cap: when True, `max_cost` is enforced by
    # reserving a conservative maximum from KNOWN pricing/output bound before
    # every billable call and refusing unknown pricing, unknown usage, or
    # unbounded output. Default False keeps the legacy estimate-only `max_cost`.
    strict_cost_budget: bool = False
    # --- Enterprise providers & offline network controls (WP-91004) ---------
    # Opt-in native enterprise transport settings. Provider selection still
    # uses `provider = "azure-openai" | "aws-bedrock" | "google-vertex"`; the
    # fields below configure each provider's endpoint/deployment/auth metadata.
    azure_openai_resource: str = ""
    azure_openai_deployment: str = ""
    azure_openai_api_version: str = "2024-10-21"
    # "api-key" sends the api-key header; "aad" sends Authorization: Bearer.
    azure_openai_auth_mode: str = "api-key"
    azure_openai_endpoint: str = ""
    aws_bedrock_region: str = ""
    aws_bedrock_endpoint: str = ""
    # Optional SigV4-compatible signing hook: "sigv4" (built-in), "boto3"
    # (lazy optional import), callable, or "module:function".
    aws_bedrock_signing_hook: str = ""
    # Provider-side retention metadata note (informational; zero-retention is
    # never assumed unless the deployment explicitly configures it).
    retention: str = ""
    vertex_project: str = ""
    vertex_location: str = ""
    vertex_endpoint: str = ""
    vertex_auth_mode: str = "oauth"
    vertex_token_expires_at: float = 0.0
    # Corporate HTTP(S) proxy and custom CA root bundle. TLS verification is
    # always enforced (there is no opt-out); an invalid ca_bundle_path is a
    # configuration error rather than a silent unverified fallback.
    http_proxy: str = ""
    https_proxy: str = ""
    proxy: str = ""
    ca_bundle_path: str = ""
    # Encrypted headless credential store (0600, authenticated encryption,
    # fail closed with zero plaintext fallback).
    credential_store_path: str = ""
    credential_store_key_env: str = "PEDACITO_CREDENTIAL_STORE_KEY"
    enterprise_credential_id: str = ""
    enterprise_credential_ref: str = ""
    # Explicit enterprise/regional pricing (USD per million tokens). Never
    # copied from direct-provider discount tables; unset stays unknown.
    enterprise_price_input_per_mtok: float = 0.0
    enterprise_price_output_per_mtok: float = 0.0
    enterprise_price_cached_per_mtok: float = 0.0
    enterprise_price_cache_write_per_mtok: float = 0.0
    enterprise_price_reasoning_per_mtok: float = 0.0
    enterprise_pricing_catalog: dict = field(default_factory=dict)
    # Hosted cost optimization (WP-8006): "auto" applies the cache-first
    # routing ladder only when it is safe, "aggressive" also steps reasoning
    # effort down under budget pressure, "off" disables every hosted saving.
    cost_optimization: str = "auto"
    # WP-9618 model policy (one explicit resolver in `model_policy.py`):
    # "" preserves legacy routing. Otherwise one of economy, balanced,
    # performance, fixed_model, hybrid, custom. Every mode still obeys
    # local_only, grants, privacy, deadlines and spend ceilings.
    model_policy_mode: str = ""
    # Fixed-model pin or profile reference (`fixed_model` requires it). Pins
    # model AND endpoint through retries, delegation and compaction.
    model_policy_pin: str = ""
    # Manual override profile/model reference: wins over mode ranking, never
    # over the hard invariants.
    model_policy_override: str = ""
    # Set model_policy_mode = "custom" for ordered rules. To avoid a long-prompt
    # surcharge above 50,000 input tokens OR switch at $10 spent, define an
    # economy profile and put this list above any TOML tables:
    # model_policy_rules = [ { when = { min_input_tokens = 50001 }, profile =
    # "economy" }, { when = { min_cumulative_spend_usd = 10 }, profile = "economy" } ].
    # Minimums are inclusive. Conditions in one rule must all match; the last
    # satisfied rule wins. Other conditions: task_type, route_available,
    # route_unavailable. Routing never grants permission or sets a spending
    # limit. For a separate strict $15 cap set max_cost = 15.0 and
    # strict_cost_budget = true on separate lines. Configure prices and an
    # output bound for each billable profile.
    model_policy_rules: list[dict] = field(default_factory=list)
    # WP-9613 hybrid-assistance consent flags consumed by the policy resolver.
    # Absence/false is NOT consent and hosted rescue is never silent.
    hybrid_consent: bool = False
    hybrid_consent_revoked: bool = False
    hybrid_consent_provider: str = ""
    # WP-9613 explicit one-use scoped rescue workflow settings.
    hybrid_rescue_policy: str = "local_preferred"
    hybrid_rescue_max_cost_usd: float = 2.0
    hybrid_rescue_allowed_providers: tuple[str, ...] = ()
    hybrid_rescue_allowed_categories: tuple[str, ...] = (
        "file_content", "history", "logs", "tool_output", "summary", "public")
    hybrid_rescue_max_sensitivity: str = "internal"
    hybrid_rescue_allowed_endpoints: tuple[str, ...] = ()
    hybrid_rescue_state_path: str = ""
    # Provider service tier preference: "auto" lets the cost router pick
    # flex/batch for latency-tolerant work; an explicit value pins it.
    service_tier: str = "auto"
    # Flat-rate plan marker (e.g. "glm-coding-plan", "flat-rate"): never
    # throttle or downgrade the active session model on these plans.
    provider_plan: str = ""
    # Hosted profiles spill verbose tool/test/grep observations to
    # `.pedacito/scratch/` above this many characters instead of inflating
    # billed input tokens (local profiles keep the larger default).
    hosted_scratch_threshold_chars: int = 6000
    # Optional per-role reply caps, keyed by call site / role, e.g.
    # {"scout": 1024, "summarizer": 512, "subagent": 2048}.
    role_max_tokens: dict[str, int] = field(default_factory=dict)
    # Quietly refresh the local models.dev provider catalog cache
    # (`model_catalog.json`, 24 h TTL) when probing or refreshing hosted
    # providers so context windows and pricing stay current. Never blocks
    # startup and never runs for local-only installs; false = offline only.
    auto_refresh_model_catalog: bool = True

    # --- Context management ---------------------------------------------------
    # Prompt profile: "standard" (the full pack / schema / skill catalog, the
    # default) or "lean" (a ~1.4k-token imperative system prompt and a 4-tool
    # core -- read, write, run, done in two-phase; read, edit, write, run,
    # finish interleaved -- with zero skill catalog, auto-injected skills, or
    # web/browser/MCP/LSP boilerplate). "standard" is byte-identical to the
    # behavior before this setting existed.
    prompt_profile: str = "standard"
    # Wall-clock seconds of idle before an interactive session compacts its
    # stored conversation into a STATE digest (preserving the byte-identical
    # messages[0:2] KV prefix). 0 = disabled.
    idle_compact_seconds: int = 0
    # Prompt pressure at which the unified context manager compacts older
    # turns. Must be in (0, 1]; 0.78 leaves headroom before the hard limit.
    context_compaction_ratio: float = 0.78
    # Maximum worker threads for one contiguous batch of read-only tools.
    # Runtime and config loading clamp this to 1..8.
    max_read_batch_workers: int = 4
    # Prompt wording density: "tiny" | "small" | "full"; "" = chosen from the
    # tier / model card. Tiny lists only the enabled actions and short rules.
    prompt_pack: str = ""
    # How the answer phase gets its context: "rebuild" (a fresh two-message
    # prompt: map + source + task), "continue" (reuse the gather conversation
    # so the server's prefix cache covers map and source), or "auto"
    # (continue, falling back to rebuild on a bad reply). "" = the model card
    # or tier default (hosted: auto, local: rebuild).
    answer_mode: str = ""
    # Recent gather steps kept verbatim when older ones are folded into a
    # STATE digest at window pressure; 0 = chosen from the tier.
    fold_tail_steps: int = 0
    # How folded steps are summarised: "deterministic" (extractive digest,
    # no model call), "model" (one small JSON call), or "off" (legacy
    # per-turn eviction only).
    compaction: str = "deterministic"
    # Default-on End-of-Conversation Compaction (EoCC): off-switch for the
    # proactive tier-tuned handoff compaction. False reverts to legacy
    # `fold_middle` on window overflow only.
    short_context_compaction: bool = True
    # Compaction regime: "eocc" (default, hybrid-deterministic handoff brief),
    # "sac" (opt-in experimental Single-Action Compaction semantic state),
    # "legacy" (fold_middle on overflow only), or "off" (disable compaction).
    compaction_regime: str = "eocc"
    # Active-context ceiling for EoCC. 0 = auto from `tiers.resolve_model_band`.
    eocc_ceiling_tokens: int = 0
    # Proactive EoCC trigger. 0 = auto from `tiers.resolve_model_band`.
    eocc_trigger_tokens: int = 0
    # Context-pressure edit discipline: an effective window at or below this
    # many tokens is "small" -- the answer brief then demands chunked/anchored
    # edits, and a whole-file rewrite of a file larger than
    # max_whole_file_lines is refused before it can land (unless the task
    # explicitly asks to rewrite that very file). 0 = off.
    small_context_tokens: int = 16384
    max_whole_file_lines: int = 120
    # Default composer mode for unified chat (GUI/TUI): "auto-route" lets the
    # size-agnostic intent router choose ask/task/auto/plan; a value pins it.
    unified_chat_default_mode: str = "auto-route"

    # --- Retrieval ------------------------------------------------------------
    # Rank the project map by task relevance, import-graph importance, and
    # proximity instead of listing files alphabetically.
    rank_map: bool = True
    # Prepend a deterministic repo brief (stack, entry points, test command,
    # directory roles) to the map.
    repo_brief: bool = True
    max_brief_tokens: int = 500
    # Use ripgrep for `grep` when installed (same output format).
    use_ripgrep: bool = True

    # --- Safety ---------------------------------------------------------------
    # Runtime-only read-only switch set by `pdc --safe-mode`. It is NOT a
    # config file key and is never read from `.pedacito.toml` or a
    # PEDACITO_SAFE_MODE variable: only the CLI flag or an explicit
    # `config.apply_safe_mode(cfg)` call can set it.
    safe_mode: bool = False
    # Launch commands with a minimal environment (no ambient API keys/tokens).
    scrub_env: bool = True
    # Extra environment variable names (or NAME* prefixes) commands may see.
    env_passthrough: tuple[str, ...] = ()
    # Fence tool output as untrusted data and flag instruction-like text.
    wrap_observations: bool = True
    # Mask secret-looking values in prompts, logs, and session files.
    redact_secrets: bool = True
    # Taint / quarantine policy for untrusted external observations (web_search,
    # fetch, untrusted MCP). "off" never quarantines, "warn" quarantines a turn
    # only when an observation trips injection detection, "strict" quarantines
    # after ANY external observation. A quarantined turn may not auto-approve
    # mutating capabilities (shell/write/network/destructive MCP); they need
    # explicit human approval (or fail closed unattended with a
    # taint_quarantined event). A project config cannot lower this without
    # `pedacito trust` (EXEC_FIELDS).
    taint_mode: str = "warn"
    # Outbound cloud-provider guard: before a request leaves for a hosted
    # endpoint, scan its messages for unacknowledged secrets.
    #   "warn"   -- GUI/TUI ask Acknowledge & send / Redact & send / Cancel
    #               (non-interactive runs auto-redact)
    #   "redact" -- always replace detected secrets with <REDACTED_SECRET>
    #   "allow"  -- send unchanged
    # Loopback and LAN endpoints are never scanned.
    security_outbound_mode: str = "warn"
    # Paths (gitignore-style fnmatch) the model may never write, on top of
    # .git/, .pedacito/, PLAN.md and todo.md.
    protected_paths: tuple[str, ...] = ()
    # Executable+args patterns `run` refuses (fnmatch on the command line),
    # e.g. ["rm -rf *", "git push*", "curl *"]; checked after shell_allowlist.
    shell_deny: tuple[str, ...] = ()
    # All-or-nothing multi-file apply: when any file's edit would fail, write
    # none of them (the model is told to resend every block).
    atomic_edits: bool = False
    # OS sandbox for commands the model (or its edits) cause to run (`run`,
    # post-edit tests): writes limited to the project and a temp dir, `.git/`
    # and `.pedacito/` read-only, credentials hidden. Needs bubblewrap (Linux)
    # or sandbox-exec (macOS); elsewhere commands run unsandboxed with a notice.
    sandbox: bool = True
    # The sandbox strength applied to commands the model runs. Kept separate
    # from `approval_policy` (which only decides HOW a request is approved):
    #   "read-only"           the workspace is read-only; only a private temp
    #                         directory is writable
    #   "workspace-write"     writes limited to the project + a temp directory
    #                         (the historical `sandbox = true` behaviour)
    #   "danger-full-access"  disables the OS sandbox entirely: no filesystem
    #                         restrictions AND no network restrictions
    #   "off"                 equivalent to the legacy `sandbox = false`
    # An untrusted `.pedacito.toml` cannot change this (EXEC_FIELDS): it must
    # pass `pedacito trust` first, exactly like `sandbox` itself.
    sandbox_mode: str = "workspace-write"
    # Let sandboxed commands use the network (off by default: no installs, no
    # exfiltration; tests that need a server on localhost need this).
    sandbox_network: bool = False
    # Extra directories sandboxed commands may write (e.g. a package cache).
    sandbox_writable: tuple[str, ...] = ()
    # Refuse to run a command when no sandbox can be applied, instead of
    # running it unsandboxed with a notice.
    sandbox_strict: bool = False
    # Hosts where the browser `eval` action may run model-authored JavaScript.
    # Navigation anywhere is still allowed; eval elsewhere is refused.
    browser_eval_hosts: tuple[str, ...] = ("localhost", "127.0.0.1", "::1",
                                           "0.0.0.0")

    # --- Unified policy engine (WP-4005, §1.2) -------------------------------
    # Capability-decision mode for the unified policy engine. The normative
    # five-mode matrix, most restrictive first:
    #   "plan"            read-only (read + read-only subagents only)
    #   "ask"             prompt for every mutation/execution (the default)
    #   "accept-edits"    auto-approve workspace writes/edits; still ask to run
    #   "workspace-write" sandboxed run + configured hooks/subagents auto-approved
    #   "danger"          everything the deny rules, safe-path and budget guards allow
    permission_mode: str = "ask"
    # How an "ask" decision from the policy engine is resolved:
    #   "ask"       ask the human (permission broker / legacy prompts)
    #   "never"     refuse every "ask" (unattended-safe: a background or
    #               headless run can never be upgraded to allow)
    #   "auto-safe" auto-approve known safe read-only/test commands (pytest,
    #               ruff, git status, git diff, or a trusted [commands].allow)
    #   "auto-classified" dual-layer auto mode: an input-layer injection probe
    #               plus a deterministic + optional fast-model output safety
    #               classifier; any ambiguity, timeout or error fails closed
    approval_policy: str = "ask"
    # Default max iterations for `pdc goal` / `/goal` (continuous /goal loop).
    goal_max_iterations: int = 10
    # Default wall-clock minute cap for `pdc goal` / `/goal` loops.
    goal_max_minutes: float = 30.0
    # Optional fast model/profile for Layer-2 ambiguous-action classification
    # in `auto-classified` mode (a profile name or a model id). Empty = no
    # model classifier, so ambiguous actions fail closed. An execution switch:
    # a project's own `.pedacito.toml` cannot point classification at a model
    # until `pedacito trust` (see EXEC_FIELDS).
    auto_classifier_model: str = ""
    # Path (relative to the project root) of the trust-gated capability policy
    # file. Its [paths]/[commands]/[network]/[mcp]/[budget] rules only apply
    # after `pedacito trust`; an untrusted file can never widen permissions.
    policy_file: str = ".pedacito/policy.toml"
    # Loopback port for the optional background daemon (WP-4006); 0 = an
    # ephemeral loopback port chosen by the OS. The daemon is never spawned
    # from a project config (see daemon_auto_start in the execution fields).
    daemon_port: int = 0
    # Auto-start the background daemon for this run. An execution switch: a
    # project's own `.pedacito.toml` cannot turn it on until `pedacito trust`.
    daemon_auto_start: bool = False
    # Cap on subagents that may run in parallel (WP-4006); 3 by default.
    subagent_max_parallel: int = 3
    # Cap on concurrent background sessions (`ask`/`auto`/`new --background`)
    # the loopback daemon may run at once (validated 1..16). A submission that
    # would exceed it is refused (HTTP 429 / a clear error) until one finishes
    # or is cancelled. An execution switch, like daemon_auto_start: a project's
    # own `.pedacito.toml` cannot change it until `pedacito trust`.
    max_parallel_sessions: int = 3

    # --- Permission relay (WP-5104) ------------------------------------------
    # Webhook channels (`ntfy`, `pushover`, `slack`, `telegram`, `pwa`) that
    # receive parked permission prompts from background/headless daemon
    # sessions for remote approve/deny. Each entry is a table with `name`,
    # `kind`, `url`, and optional `token_env` / `secret_env` / `timeout_s`.
    # A network/relay switch: a project's own `.pedacito.toml` cannot point
    # permission prompts at a host until `pedacito trust` (see EXEC_FIELDS).
    permission_relay_channels: list[dict] = field(default_factory=list)
    # Max seconds a background session waits for a remote approve/deny before
    # failing closed (deny). Bounds both the relay prompt expiry and the
    # session permission broker's own timeout.
    permission_relay_timeout_s: float = 120.0

    # --- Notifications (WP-4202B) --------------------------------------------
    # Desktop popup (notify-send on Linux, osascript on macOS, PowerShell on
    # Windows) when a run finishes, fails, needs permission or hits a budget.
    # Skipped silently on a headless machine.
    notify_desktop: bool = False
    # Terminal bell (BEL) on the same events, only when the terminal is a TTY.
    notify_bell: bool = False
    # Toast in the browser GUI for the same events.
    notify_gui: bool = True
    # JSON POST per event to this URL; empty turns the webhook off. The address
    # goes through the SSRF guard (private hosts need fetch_allowed_hosts), the
    # body is redacted and the request times out after 5 seconds. An execution
    # switch: a project's own config cannot point notifications at a host.
    notify_webhook_url: str = ""
    # Which events the webhook receives: done, failed, permission, budget.
    notify_webhook_events: list[str] = field(
        default_factory=lambda: ["done", "failed", "permission", "budget"])

    # WP-8106: the `schedules` and `watch_rules` config fields were removed.
    # The scheduler and watcher persist their own stores (`schedules.json`,
    # CLI-built watch rules) and never read these fields; configure them with
    # `pdc schedule add` / `pdc watch`. Old files keep loading: the loader
    # accepts and ignores the retired keys (RETIRED_FIELDS).

    # --- Verification and tests ----------------------------------------------
    # Check an edit reply before/while applying it: "off", "deterministic"
    # (free: dry-apply, placeholder / stale-reference / unread-citation
    # checks), or "full" (adds one adversarial verifier model call).
    verify_answer: str = "deterministic"
    # Candidate edit replies sampled per task (1 = off); the best by the
    # deterministic score wins. Costs (N-1) extra answer calls.
    best_of: int = 1
    # Run the project's tests after applied edits, impacted tests first.
    # Needs allow_shell. `test_command` overrides detection. A task whose
    # text names a test command ("run npm test") enables this for the run
    # (BUG-211); allow_shell stays the user's boundary.
    verify_tests: bool = False
    test_command: str = ""
    test_timeout: int = 300
    # Opt-in isolated shadow tests (§3.7): run the project's test command
    # inside an independent `VirtualWorkspace` copy with a private HOME/TMP,
    # copied (never linked) dependency material, separately allocated loopback
    # ports, a scrubbed environment and the OS sandbox. Port selection is NOT a
    # network namespace, and Windows cannot promise network isolation: where the
    # requested isolation cannot be enforced the run reports `unavailable` and
    # refuses unattended execution instead of running the original tree. Runs
    # commands, so it is an `EXEC_FIELDS` setting (trust-gated like the others).
    shadow_tests: bool = False
    # Headless DOM smoke check after applied web edits (`pedacito domcheck`):
    # load the entry page in headless Chromium, prove the module graph mounts,
    # report page errors and unbound controls, and diff the mounted surface
    # against the pre-edit snapshot (the BUG-216 regression shape). Executes
    # project code, so it needs allow_shell plus the optional Playwright
    # install; `ask --verify-dom` flips it per run, and a task naming
    # "domcheck" enables it for the run (BUG-216). dom_entry overrides the
    # detected entry HTML; dom_timeout caps one page load (seconds).
    verify_dom: bool = False
    dom_entry: str = ""
    dom_timeout: int = 45
    # Gather-phase `run_test` (TECHNIQUES.md #22): let the model run ONE
    # scoped pytest check (a test file or node id, never a shell command
    # line) during investigation and read the live traceback before writing
    # edits. Off = every attempt asks the GUI permission broker (category
    # `test_execution`, "Always Allow" flips this knob); a plain CLI run
    # with no broker reports the tool disabled instead of guessing.
    enable_run_test_in_gather: bool = True

    # --- Memory, skills, sub-agents, git --------------------------------------
    # Push memory: `.pedacito/memory.md` (project) and the user-level
    # memory.md next to the config file are shown to the model.
    use_memory: bool = True
    max_memory_chars: int = 1500
    # Skills: `.pedacito/skills/*/SKILL.md`, `~/.config/pedacito/skills/*`
    # and the bundled starters; a catalog is listed, text loads on demand.
    use_skills: bool = True
    max_skill_catalog_chars: int = 900
    # `task` action: a child agent with a fresh window and read-only tools
    # researches a question and returns a short digest.
    allow_subagents: bool = False
    # Opt-in bounded read-only Independent Critic pass (WP-9901B): after a
    # non-trivial task finishes, one fresh-context read-only reviewer turn
    # audits the diff against the stated requirements and test/lint evidence.
    # Off by default; CLI --critic or the GUI toggle enables it per run.
    critic_pass: bool = False
    # Optional [profiles.*] name for the critic pass; empty reuses the worker
    # model (or roles.critic / roles.reviewer when configured).
    critic_profile: str = ""
    # Read-only fork-subagents (`task` / `explore` children) enabled by default.
    # Unlike `allow_subagents` (which also unlocks writing `general` workers),
    # this only ever spawns READ-ONLY helpers; `safe_mode` forces it False.
    fork_subagents: bool = True
    # Automatically create a git worktree when `/fork` creates a session branch.
    session_worktree_per_branch: bool = False
    subagent_max_steps: int = 8
    # Read-only `git` action and a branch/dirty/recent-commits preamble.
    allow_git: bool = True
    git_context: bool = True
    # Per-role profiles, e.g. roles = { planner = "big", summarizer = "tiny" }.
    # Roles: planner, worker, verifier, summarizer, repair.
    roles: dict = field(default_factory=dict)
    # Automatic profile escalation: a task that ends in a semantic repair
    # failure (TypeError / infinite loop / failing assertions after the repair
    # rounds), two no-progress leases, or repeated zero-edit runs on the active
    # profile is re-run ONCE on the `escalate` role's model when that role is
    # configured. An `escalation_suggested` event carries the reason either
    # way, so an unconfigured role still surfaces the signal.
    auto_escalate: bool = True
    # Zero-edit runs recorded for one profile before escalation is suggested
    # (the per-profile failure statistic). 0 = off.
    escalation_zero_edit_runs: int = 3
    # Proactive two-path escalation routing (arXiv:2611.16414): BEFORE the
    # task runs, a zero-token structural-complexity gate (import fan-out,
    # multi-file touch count, cross-module boundaries, open-ended
    # architectural keywords) escalates the task straight to the `escalate`
    # role, and a boundary-fewshot Scout classifier keeps well-defined
    # single-file execution tasks local. Needs `roles.escalate` configured;
    # off by default so existing reactive-only escalation is unchanged.
    proactive_escalation: bool = False

    # --- v0.9.3 reversible kill-switches -------------------------------------
    # Enable deterministic task-profile adaptive execution strategy selection
    # (WP-9310). False keeps the v0.9.2 fixed strategy.
    adaptive_execution: bool = False
    # Enable dependency-link enrichment during repository retrieval (WP-9311 11A).
    # False keeps the v0.9.2 retrieval ranking.
    retrieval_dep_links: bool = False
    # Enable v2 dynamic context budget allocation (WP-9311 11B). False keeps
    # the v0.9.2 context budgeting.
    context_budget_v2: bool = False
    # Enable v2 structured failure recovery routing (WP-9312). False keeps the
    # v0.9.2 repair and escalation paths.
    failure_recovery_v2: bool = False
    # Enable v2 local inference headroom tuning (WP-9313). False keeps the
    # v0.9.2 inference settings.
    inference_headroom_v2: bool = False

    # Hook commands per event, e.g. hooks = { post_edit = ["ruff format {file}"] }
    # -- run without a shell, JSON event on stdin.
    hooks: dict = field(default_factory=dict)
    hook_timeout: int = 10
    # Packages are metadata/content only by default. Package hooks and codemods
    # require both a trusted manifest and these explicit user-scope gates.
    packages_enabled: bool = True
    allow_package_hooks: bool = False
    allow_package_codemods: bool = False
    # Static package registries (`registry.json` index): local path, Git
    # checkout (`git+https://...`) or https URL. Searched by `pdc pkg search`
    # and `pdc pkg install <name>`; a project file cannot add one without trust.
    package_registries: tuple[str, ...] = ()
    # Opt-in `fetch` action: URL -> readable text, domain-allowlisted.
    allow_fetch: bool = False
    fetch_allowed_hosts: tuple[str, ...] = ()
    max_fetch_chars: int = 6000
    # Pluggable web search (`web_search` action, via pedacito/websearch.py).
    # provider picks the backend; "searxng" (default) needs searxng_url, and
    # any other non-ddg provider needs web_search_api_key_env; without either
    # the search falls back to DuckDuckGo. Every request is SSRF-pinned and
    # results carry numbered citations plus domain allow/deny filtering.
    web_search_provider: str = "searxng"
    # Self-hosted SearXNG JSON endpoint (e.g. "http://127.0.0.1:8888"). Must
    # pass the SSRF guard unless listed in fetch_allowed_hosts. A network
    # sink, so a project config needs `pedacito trust` (EXEC_FIELDS).
    searxng_url: str = ""
    # Environment variable holding the API key for brave/tavily/exa/google/
    # deepseek search. A network/credential sink: trust-gated (EXEC_FIELDS).
    web_search_api_key_env: str = ""
    # Domains search results are restricted to (suffix match; empty = none).
    web_search_allow_domains: tuple[str, ...] = ()
    # Domains search results must never include (suffix match; empty = none).
    web_search_deny_domains: tuple[str, ...] = ()
    # In `chat`, a line typed while the model is working is delivered to it at
    # the next step ("stop reading tests, it's in sync.py").
    allow_steering: bool = True
    # Plan mode: auto-split a task that names this many files or holds this many
    # requirements into steps run in fresh contexts (0 = only with `--plan`;
    # a model card sets it for models that measure weak).
    plan_threshold: int = 0
    # Planner revisions of the remaining steps after a failed one.
    max_replans: int = 1
    # Targeted recovery prompts when the model gets stuck, before gather gives up.
    stuck_recovery: bool = True
    # Use the measured model card (`pedacito calibrate`) to pick defaults.
    use_model_card: bool = True

    # --- Graphical interface --------------------------------------------------
    # Colorscheme of `pedacito gui`. Purely cosmetic: applying it never
    # reloads the project. Unknown names fall back to the built-in default.
    gui_theme: str = "slate"
    # Universal high contrast: the WCAG AAA transform (themes.to_high_contrast)
    # over the active palette, for every theme. The GUI reads it from the user
    # config on each state poll; the TUI reads the same toggle from themes.json.
    gui_high_contrast: bool = False
    # Interface language: en, es, fr, de, pt-br, ja or zh. Menus, messages and
    # the GUI/TUI chrome are localised from pedacito/locales/<code>.json; the
    # CLI flag, PEDACITO_LANG (alias PEDACITO_LANGUAGE) and this key all feed
    # i18n.detect_lang, and saving a choice persists it here.
    language: str = "en"
    # What language the model writes its prose explanations in. "match_ui"
    # follows `language`; "es" forces neutral Latin American Spanish prose
    # (code, identifiers, paths and edit markers stay English); "auto" leaves
    # it to the model; "en" forces English.
    llm_reply_language: str = "match_ui"
    # Parent folder for the built-in model benchmark projects. Empty = a
    # `benchmarks/` folder beside the currently open project (or ./benchmarks
    # when no project is open). Each run gets its own generated subfolder.
    benchmarks_dir: str = ""
    # Stylistic Persona Pack: "default" (standard unstyled UI/prompts), or a
    # built-in pack ("the_captain", "the_maverick", "the_fixer", "the_atelier",
    # "the_alchemist") or user pack id from ~/.config/pedacito/personas/.
    persona_pack: str = "default"
    # Backwards-compatible alias for persona_pack = "the_captain": relabels
    # GUI/TUI primary action buttons and prompts cleanly.
    picard_mode: bool = False
    # Screen-reader TUI: linear plain-text output ([STATUS], [TOOL], [DIFF],
    # [PERMISSION] lines), no cursor movement, box drawing or spinners. Also
    # enabled by ACCESSIBLE=1, PEDACITO_SCREEN_READER=1, `pdc tui
    # --screen-reader`, or toggled with /a11y in the TUI. NO_COLOR is honored.
    screen_reader_mode: bool = False

    # --- Telemetry and retention (local only) --------------------------------
    # One-line telemetry ribbon on stderr after each task (context bar,
    # turn tokens, speed, cache hit). Never shown in --jsonl / rpc modes.
    show_telemetry: bool = True
    # One JSON line per significant action under .pedacito/events/.
    log_events: bool = True
    # Opt-in OTLP/HTTP JSON trace export. Disabled by default; trusted config
    # only because it opens a network sink. Secrets and prompt text are
    # scrubbed, and prompt content is omitted unless explicitly opted in.
    otel_enabled: bool = False
    # Collector endpoint, for example http://127.0.0.1:4318/v1/traces.
    otel_endpoint: str = ""
    # Environment variable containing comma-separated OTLP headers (k=v).
    # Store the variable name here, never the credential value.
    otel_headers_env: str = ""
    # Export prompt/response content only when explicitly enabled. Secret
    # scrubbing remains mandatory.
    otel_include_prompts: bool = False
    # `pedacito prune` defaults (0 = keep everything).
    keep_sessions: int = 0
    keep_backups: int = 0
    keep_events: int = 20
    log_max_bytes: int = 2_000_000
    # `pdc sessions gc`: auto-archive unpinned sessions whose last activity is
    # older than this many days (0 disables auto-archiving).
    session_auto_archive_days: int = 30
    # `pdc sessions gc`: replace bulky `tool` turn output older than this many
    # days with a short receipt; summary/user/assistant turns are never
    # touched (0 disables tool-output compaction).
    session_tool_output_gc_days: int = 14
    # `pdc sessions gc`: remove `.pedacito/scratch/*.log` files older than this
    # many days, skipping symlinks and junctions (0 disables scratch pruning).
    scratch_max_age_days: int = 7
    # Ceiling on the checkpoint/snapshot/ratchet/backup bytes kept under
    # `.pedacito/` (§3.7). 0 = unlimited (legacy). When a quota is set, a
    # maintenance pass plans deletion oldest-eligible-first and never touches
    # the active head, its ancestors, an in-flight WAL/recovery, the green
    # frontier, safety snapshots or authored files. If the quota cannot be met
    # safely, new snapshot-dependent writes stop and the run explains why.
    checkpoint_quota_mb: int = 0

    # --- Updates (opt-out) ------------------------------------------------------
    # Quiet check for newer Pedacito releases on PyPI: one anonymous GET at
    # startup (daemon thread, 2 s timeout, cached 24 h beside the user
    # config), a dismissible GUI banner, `pdc update` and the TUI `/update`.
    # false = zero network calls and zero upgrade subprocesses, everywhere.
    check_for_updates: bool = True
    # Which PyPI releases count as "latest": "stable" ignores pre/dev/rc/
    # alpha/beta tags, "any" also considers them. PEDACITO_UPDATE_CHANNEL
    # overrides it like any other setting.
    update_channel: str = "stable"
    # Active-development update reminder: show a concise 1-line reminder on
    # interactive TUI/chat exit and a subtle dismissible notice in the GUI
    # reminding users to run `pedacito update` regularly. false opts out.
    show_update_reminder: bool = True

    # --- Secure remote workspace & mobile PWA (WP-5204) ------------------------
    # Whether `pdc serve --host <addr>` may bind a non-loopback address at all.
    # Off by default: enabling it (or passing --allow-remote) only takes effect
    # with TLS configured. This is an execution/network field, so a project's
    # own `.pedacito.toml` cannot enable it until `pedacito trust`.
    remote_allow: bool = False
    # Lifetime, in seconds, of the HMAC-signed bearer token a paired remote
    # device receives at POST /api/remote/pair. Default 3600 (1 hour), capped
    # at 86400 (24 hours) regardless of config.
    remote_token_ttl_s: int = 3600
    # Remote/PWA sessions are read-only by default: they may inspect diffs,
    # status, logs and approve/deny `--channels` permission prompts, but cannot
    # write files or run shell commands unless --remote-write is explicitly
    # passed. An execution field: trust-gated like remote_allow.
    remote_read_only: bool = True

    # Bookkeeping for `pedacito config`; not settings.
    sources: dict = None
    profiles: dict = None
    active_profile: str = ""
    active_tier: str = ""   # preset tier applied to the active profile, if any
    # Model weights size in bytes, queried from the server by auto_fit.
    model_size_bytes: int = 0

    def __post_init__(self):
        # dataclasses cannot take mutable defaults directly
        if self.sources is None:
            self.sources = {}
        if self.profiles is None:
            self.profiles = {}

    @property
    def model_class(self) -> str:
        """The execution profile: "local-dense", "local-moe" or "hosted"."""
        from .. import config as _cfg_pkg

        return _cfg_pkg.capability_profile(self)

    @property
    def is_local_moe(self) -> bool:
        """True for a tiered MoE local server (Strata/Avalon)."""
        from .. import config as _cfg_pkg

        return _cfg_pkg.is_local_moe(self)

    # --- Enterprise provider flat-key compatibility aliases (WP-91004) -----
    # The GUI Advanced / Enterprise Providers form and TUI /enterprise command
    # use these concise flat keys; config-file aliases canonicalise to the
    # primary fields, and these properties keep in-memory Config objects and
    # TUI inspection consistent without duplicate storage.
    @property
    def azure_openai_base_url(self) -> str:
        return self.azure_openai_endpoint

    @azure_openai_base_url.setter
    def azure_openai_base_url(self, value) -> None:
        self.azure_openai_endpoint = str(value or "")

    @property
    def bedrock_base_url(self) -> str:
        return self.aws_bedrock_endpoint

    @bedrock_base_url.setter
    def bedrock_base_url(self, value) -> None:
        self.aws_bedrock_endpoint = str(value or "")

    @property
    def vertex_base_url(self) -> str:
        return self.vertex_endpoint

    @vertex_base_url.setter
    def vertex_base_url(self, value) -> None:
        self.vertex_endpoint = str(value or "")

    @property
    def azure_deployment(self) -> str:
        return self.azure_openai_deployment

    @azure_deployment.setter
    def azure_deployment(self, value) -> None:
        self.azure_openai_deployment = str(value or "")

    @property
    def api_version(self) -> str:
        return self.azure_openai_api_version

    @api_version.setter
    def api_version(self, value) -> None:
        self.azure_openai_api_version = str(value or "")

    @property
    def azure_auth_mode(self) -> str:
        return self.azure_openai_auth_mode

    @azure_auth_mode.setter
    def azure_auth_mode(self, value) -> None:
        self.azure_openai_auth_mode = str(value or "")

    @property
    def region(self) -> str:
        return self.aws_bedrock_region

    @region.setter
    def region(self, value) -> None:
        self.aws_bedrock_region = str(value or "")

    @property
    def project_id(self) -> str:
        return self.vertex_project

    @project_id.setter
    def project_id(self, value) -> None:
        self.vertex_project = str(value or "")

    @property
    def location(self) -> str:
        return self.vertex_location

    @location.setter
    def location(self, value) -> None:
        self.vertex_location = str(value or "")

    @property
    def credential_id(self) -> str:
        return (self.enterprise_credential_id
                or str(getattr(self, "api_key_ref", "") or ""))

    @credential_id.setter
    def credential_id(self, value) -> None:
        text = str(value or "")
        self.enterprise_credential_id = text
        if text and not str(getattr(self, "api_key_ref", "") or ""):
            self.api_key_ref = text


# Capabilities that a fresh interactive config leaves at their built-in
# implicit default so the existing approval surface prompts per action rather
# than dead-ending at `allow_* = false`. Explicit `false` in any config layer
# (including an untrusted project config, tracked by the loader before trust
# filtering) keeps its hard fail-closed meaning; explicit `true` grants without
# prompting. Direct Config(...) construction and headless/plan/unattended runs
# keep the historical fail-closed behavior.
PROMPTED_CAPABILITIES = ("allow_write", "allow_shell")


# --- Capability Presets (WP-9900B) -------------------------------------------
# One-click named capability profiles that deterministically synchronize the
# five global capability booleans. Values match the Plan 02 checklist exactly:
#   read-only  hard fail-closed (explicit false for write/shell, not unset)
#   standard   prompted workspace-write coding defaults: write + shell on
#              under the default approval/sandbox path, browser/screenshots/
#              subagents off
#   full-dev   standard + browser + screenshots + subagents
# The real security boundary remains the policy engine/sandbox/approval
# surface; a preset only synchronizes these five user-editable flags.
CAPABILITY_PRESET_FIELDS = (
    "allow_write",
    "allow_shell",
    "allow_browser",
    "allow_screenshots",
    "allow_subagents",
)

CAPABILITY_PRESET_DEFAULT = "standard"

CAPABILITY_PRESETS: dict[str, dict] = {
    "read-only": {
        "id": "read-only",
        "label": "Read-only",
        "label_key": "settings.capability_preset.read-only.label",
        "description": (
            "Read-only: no file writes, shell commands, browser, screenshots "
            "or subagents. Explicit fail-closed defaults."
        ),
        "description_key": "settings.capability_preset.read-only.description",
        "aliases": (
            "readonly", "read_only", "read only", "read-only mode",
            "solo-lectura", "solo_lectura", "solo lectura", "sólo lectura",
            "lectura",
        ),
        "fields": {
            "allow_write": False,
            "allow_shell": False,
            "allow_browser": False,
            "allow_screenshots": False,
            "allow_subagents": False,
        },
    },
    "standard": {
        "id": "standard",
        "label": "Standard Coding",
        "label_key": "settings.capability_preset.standard.label",
        "description": (
            "Standard Coding: workspace-write + shell with approval prompts "
            "by default (allow_write = true, allow_shell = true) while "
            "browser, screenshots and subagents stay off."
        ),
        "description_key": "settings.capability_preset.standard.description",
        "aliases": (
            "standard-coding", "standard_coding", "standard coding",
            "standard code", "coding", "estandar", "estándar",
        ),
        "fields": {
            "allow_write": True,
            "allow_shell": True,
            "allow_browser": False,
            "allow_screenshots": False,
            "allow_subagents": False,
        },
    },
    "full-dev": {
        "id": "full-dev",
        "label": "Full Dev + Browser",
        "label_key": "settings.capability_preset.full-dev.label",
        "description": (
            "Full Dev + Browser: Standard Coding plus browser, screenshots "
            "and subagents."
        ),
        "description_key": "settings.capability_preset.full-dev.description",
        "aliases": (
            "full-dev-browser", "full_dev_browser", "full dev browser",
            "full dev + browser", "full-dev+ browser", "full dev",
            "full_dev", "developer", "desarrollo-completo",
            "desarrollo completo", "full-desarrollo",
        ),
        "fields": {
            "allow_write": True,
            "allow_shell": True,
            "allow_browser": True,
            "allow_screenshots": True,
            "allow_subagents": True,
        },
    },
}

CAPABILITY_PRESET_IDS = tuple(CAPABILITY_PRESETS)


def _normalize_capability_preset_key(value) -> str:
    key = str(value or "").strip().lower()
    if not key:
        return ""
    # Accept the display labels and underscore/space spellings too.
    key = re.sub(r"[\s_]+", "-", key)
    return re.sub(r"-+", "-", key).strip("-")


def _build_capability_preset_aliases() -> dict[str, str]:
    aliases: dict[str, str] = {}
    for pid, preset in CAPABILITY_PRESETS.items():
        aliases[_normalize_capability_preset_key(pid)] = pid
        aliases[_normalize_capability_preset_key(preset["label"])] = pid
        for alias in preset.get("aliases", ()):
            aliases[_normalize_capability_preset_key(alias)] = pid
    return aliases


CAPABILITY_PRESET_ALIASES: dict[str, str] = _build_capability_preset_aliases()


def normalize_capability_preset(value) -> str | None:
    """Return the canonical preset id for an id/alias, or None if unknown."""
    key = _normalize_capability_preset_key(value)
    if not key:
        return None
    if key in CAPABILITY_PRESETS:
        return key
    return CAPABILITY_PRESET_ALIASES.get(key)


def get_capability_preset(value) -> dict | None:
    """Look up a capability preset by id, label or alias (alias accepted)."""
    pid = normalize_capability_preset(value)
    if not pid:
        return None
    preset = CAPABILITY_PRESETS[pid]
    return {**preset, "fields": dict(preset["fields"]), "aliases": list(preset.get("aliases", ()))}


def capability_preset_fields(value) -> dict | None:
    """The five synchronized booleans for a preset id/alias, or None."""
    preset = get_capability_preset(value)
    return dict(preset["fields"]) if preset else None


def detect_capability_preset(values) -> str:
    """Return the matching preset id for a mapping of the five booleans.

    Returns ``"custom"`` when the mapping is missing any of the five fields or
    does not exactly match one of the canonical presets.
    """
    if not isinstance(values, dict):
        try:
            values = dict(values)
        except (TypeError, ValueError):
            return "custom"
    for pid, preset in CAPABILITY_PRESETS.items():
        target = preset["fields"]
        if all(
            key in values
            and values.get(key) is not None
            and bool(values.get(key)) == bool(target[key])
            for key in CAPABILITY_PRESET_FIELDS
        ):
            return pid
    return "custom"


def capability_preset_state(cfg) -> dict:
    """Current capability preset state for an effective config.

    An unset ``allow_write``/``allow_shell`` (built-in ``default`` source, no
    explicit false tracked by the loader) keeps its interactive prompted
    default, so it is treated as enabled when matching a preset; an explicit
    ``false`` hard fail-closed remains disabled. ``resolved_fields`` always
    carries the raw effective booleans from ``cfg`` and ``fields`` carries the
    preset-matching view, so callers can show Custom honestly.
    """
    resolved = {
        key: bool(getattr(cfg, key, False))
        for key in CAPABILITY_PRESET_FIELDS
    }
    matched = dict(resolved)
    for key in PROMPTED_CAPABILITIES:
        if not matched[key] and not capability_explicitly_disabled(cfg, key):
            matched[key] = True
    pid = detect_capability_preset(matched)
    preset = CAPABILITY_PRESETS.get(pid)
    return {
        "id": pid,
        "label": preset["label"] if preset else "Custom",
        "label_key": (preset.get("label_key") if preset
                      else "settings.capability_preset.custom.label"),
        "custom": pid == "custom",
        "fields": matched,
        "resolved_fields": resolved,
        "sources": {
            key: _capability_source(cfg, key)
            for key in CAPABILITY_PRESET_FIELDS
        },
    }


def capability_preset_dicts() -> list[dict]:
    """Serializable catalogue of the three canonical presets (GUI/CLI/TUI)."""
    out: list[dict] = []
    for pid in CAPABILITY_PRESET_IDS:
        preset = CAPABILITY_PRESETS[pid]
        out.append({
            "id": preset["id"],
            "label": preset["label"],
            "label_key": preset["label_key"],
            "description": preset["description"],
            "description_key": preset["description_key"],
            "aliases": list(preset.get("aliases", ())),
            "fields": dict(preset["fields"]),
        })
    return out


def _capability_source(cfg, key: str) -> str:
    """The config source string recorded for `key` ("default" when unset)."""
    sources = getattr(cfg, "sources", None)
    if not isinstance(sources, dict):
        return "default"
    return str(sources.get(key, "default") or "default")


def capability_explicitly_disabled(cfg, key: str) -> bool:
    """True when a config layer explicitly disabled `key`.

    `sources[key]` is non-default whenever the user config, project config,
    profile, env or CLI set the field. A project config's explicit `false`
    is also recorded in `cfg._explicit_disabled_capabilities` by the loader
    before trust filtering, so an untrusted project cannot quietly widen a
    fresh prompted default. Direct `Config(...)` construction has no
    non-default source and keeps the legacy broker-prompt path.
    """
    if key not in PROMPTED_CAPABILITIES:
        return False
    if bool(getattr(cfg, key, False)):
        return False
    tracked = getattr(cfg, "_explicit_disabled_capabilities", None)
    if tracked and key in tracked:
        return True
    return _capability_source(cfg, key) != "default"


def _interactive_gate_for(cfg, key: str) -> bool:
    """True when an interactive approval gate can safely gate `key` now.

    The gates are the existing Permission Broker (GUI/TUI/CLI TTY/ACP hooks)
    and Diff Review/dry-run staging for workspace writes. Everything
    headless, daemon, unattended, safe-mode or read-only/plan fails closed,
    and shell execution is never gated by Diff Review alone (it needs a live
    approval prompt).
    """
    if bool(getattr(cfg, "safe_mode", False)):
        return False
    if bool(getattr(cfg, "_subagent_readonly", False)):
        return False
    if bool(getattr(cfg, "_unattended", False)):
        return False
    if bool(getattr(cfg, "_non_interactive", False)):
        return False
    perm = str(getattr(cfg, "permission_mode", "ask") or "ask").strip().lower()
    if perm in ("plan", "read_only", "readonly"):
        return False
    approval = str(getattr(cfg, "approval_policy", "ask") or "ask") \
        .strip().lower()
    if approval == "never":
        return False
    try:
        from .. import security
    except Exception:
        return False
    try:
        sess = security.session_ctx.current_session()
    except Exception:
        sess = None
    if str(getattr(sess, "mode", "") or "").strip().lower() in (
            "headless", "daemon", "subagent", "unattended"):
        return False
    try:
        if security.is_external_write_unattended(cfg):
            return False
    except Exception:
        pass
    try:
        if security.permission_broker_active():
            return True
    except Exception:
        pass
    if key == "allow_write":
        # Diff Review / dry-run stages without touching disk, so it is itself
        # an interactive safety gate for workspace writes.
        return bool(getattr(cfg, "_review_mode", False)
                    or getattr(cfg, "_dry_run_mode", False))
    return False


def capability_prompted_default(cfg, key: str) -> bool:
    """Whether `key` may be used through an interactive prompt right now.

    Returns True when the raw flag is already on, or when the flag is still
    at its implicit default (or direct Config default) and an interactive
    approval gate is active. An explicit `allow_write/shell = false` in any
    config layer returns False (hard fail-closed), as do safe mode, Plan/
    read-only permission mode, approval_policy=never, unattended/headless/
    daemon sessions and runs with no live approval prompt or review gate.
    """
    if key not in PROMPTED_CAPABILITIES:
        return bool(getattr(cfg, key, False))
    if bool(getattr(cfg, key, False)):
        return True
    if capability_explicitly_disabled(cfg, key):
        return False
    return _interactive_gate_for(cfg, key)


# "server" is the documented section name for connection settings; "lmstudio"
# is kept as an accepted alias so existing config files keep working. Sections
# are optional: a flat top-level `base_url = ...` works too.
_SECTIONS = ("universal", "server", "lmstudio", "hardware", "generation",
             "map", "indexing", "files", "agent", "scaffold", "editing",
             "reasoning", "review", "workspace")


PROFILE_SECTION = "profiles"


# Settings whose value is itself a table (never treated as a [section]), and
# settings that are lists of strings (stored as tuples). `mcp_servers` is a
# table when it uses the named [mcp_servers.<name>] format and a tuple when it
# uses the legacy list-of-command-strings format, so it is coerced specially.
_TABLE_FIELDS = ("sampler", "roles", "hooks", "lsp_servers", "mcp_servers",
                 "shell_allowlist_by_project", "role_max_tokens", "credentials",
                 "enterprise_pricing_catalog")


_TUPLE_FIELDS = ("extra_extensions", "shell_allowlist",
                 "env_passthrough", "protected_paths", "shell_deny",
                 "browser_eval_hosts", "fetch_allowed_hosts",
                 "sandbox_writable", "specialties",
                 "web_search_allow_domains", "web_search_deny_domains",
                 "package_registries", "workspace_roots",
                 "allowed_read_roots", "allowed_write_roots",
                 "hybrid_rescue_allowed_providers",
                 "hybrid_rescue_allowed_categories",
                 "hybrid_rescue_allowed_endpoints",
                 "lora_adapter_dirs")


# Settings that are a bool or a number, or None when the model card (or the
# global value) decides. TOML has no null, so a key that is absent stays None.
_OPTIONAL_TYPES = {
    "step_reasoning_first": bool,
    "fewshot_steps": bool,
    "temperature_answer": float,
    "temperature_repair": float,
    "hosted_temperature": float,
    "creative_temperature_delta": float,
}


_NONE_WORDS = ("", "auto", "none", "default", "card")


_FIELDS = {f.name: f for f in fields(Config)
           if f.name not in ("sources", "profiles", "active_profile",
                             "model_size_bytes", "_hosted_server",
                             "safe_mode")}

# CFG-04: keys a `[profiles.NAME]` body may carry besides the Config fields.
# `model_size_bytes` is bookkeeping auto_fit fills from the server; a scan or
# import persists it so a model id with no `*B*` token still resolves a
# size-based tier before the first calibration. It stays out of the top-level
# settings so `pdc config` never advertises it as a user knob.
# Preserve configured templates as profile metadata for the compatibility
# fingerprint and doctor. They are inspected as text, never rendered here.
PROFILE_EXTRA_FIELDS = {"model_size_bytes": int, "sort_order": int,
                         "labels": list, "recipe": str,
                         "chat_template": str, "template": str,
                         "model_digest": str, "server_build": str,
                         "server_version": str, "runtime_version": str,
                         "hardware_id": str, "capability_overrides": dict,
                         "calibration_overrides": dict,
                         # WP-9306: optional validated economy routing table
                         # (limits/quality/evidence policy). Validated by
                         # model_policy.validate_economy_settings; absent
                         # means legacy WP-9618 economy behavior.
                         "economy": dict}

PROFILE_SORT_MODES = (
    "manual",
    "name",
    "provider_tier",
    "calibration_score",
    "recently_used",
)
PROFILE_GROUPS = ("local", "hosted", "image")


# Runtime-only fields accepted in a file for forward compatibility but never
# applied from it. `safe_mode` belongs here so neither `.pedacito.toml` nor a
# PEDACITO_* variable can turn safe mode on or off; only --safe-mode or an
# explicit apply_safe_mode(cfg) call does that.
_RUNTIME_ONLY_FIELDS = ("safe_mode",)
# Public spelling of the runtime-only list (WP-5001A schema module).
RUNTIME_ONLY_FIELDS = _RUNTIME_ONLY_FIELDS

# WP-8106: settings removed because no runtime path ever read them. The
# loader accepts and ignores them so an existing config file keeps loading;
# they are not Config fields and never reach a runtime reader.
#   schedules / watch_rules  -> `pdc schedule` / `pdc watch` own their stores
#   draft_model / draft_profile / prefix_affinity_routing -> the
#       inference_opt helpers take explicit arguments, never these fields
RETIRED_FIELDS = ("schedules", "watch_rules", "draft_model", "draft_profile",
                  "prefix_affinity_routing")


_ALIASES = {
    "vram": "vram_gb",
    # Common spellings from the runtime UIs / llama.cpp flags.
    "k_cache_type": "k_cache_quant",
    "v_cache_type": "v_cache_quant",
    "k_cache_quantization": "k_cache_quant",
    "v_cache_quantization": "v_cache_quant",
    "kv_cache_k_quant": "k_cache_quant",
    "kv_cache_v_quant": "v_cache_quant",
    # A server's "type" is its runtime/provider label (strata, avalon,
    # lemonade, llama-server, ...): one canonical key feeds routing and the
    # server control plane.
    "type": "provider",
    "server_type": "provider",
    "provider_type": "provider",
    # WP-91004 enterprise transport aliases (accepted in config files).
    "azure_resource": "azure_openai_resource",
    "azure_deployment": "azure_openai_deployment",
    "azure_api_version": "azure_openai_api_version",
    "azure_auth_mode": "azure_openai_auth_mode",
    "bedrock_region": "aws_bedrock_region",
    "bedrock_signing_hook": "aws_bedrock_signing_hook",
    "bedrock_endpoint": "aws_bedrock_endpoint",
    "vertex_project_id": "vertex_project",
    "vertex_region": "vertex_location",
    "ca_bundle": "ca_bundle_path",
    "credential_store": "credential_store_path",
    # GUI Advanced / Enterprise Providers + TUI /enterprise flat key spellings.
    "azure_openai_base_url": "azure_openai_endpoint",
    "azure_base_url": "azure_openai_endpoint",
    "bedrock_base_url": "aws_bedrock_endpoint",
    "aws_bedrock_base_url": "aws_bedrock_endpoint",
    "vertex_base_url": "vertex_endpoint",
    "google_vertex_base_url": "vertex_endpoint",
    "api_version": "azure_openai_api_version",
    "region": "aws_bedrock_region",
    "project_id": "vertex_project",
    "location": "vertex_location",
}


# Effective bits per cache element; the table and spelling normalisation live
# in `pedacito.kvcache` so config and the footprint estimate share one model.
_KV_QUANT_BITS = kv_cache_mod.KV_QUANT_BITS


_KV_QUANT_SHORT = kv_cache_mod.KV_QUANT_SHORT


def _normalise_kv_quant(value) -> str:
    """Canonicalise a cache-quantization spelling, or raise ConfigError."""
    try:
        return kv_cache_mod.normalise_kv_quant(value)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def _canonical(name: str) -> str:
    """Resolve a config key spelling to its canonical Config field name."""
    return _ALIASES.get(name, name)


# Accepted spellings for json_mode; hosted APIs' docs use "json_object".
_JSON_MODE_ALIASES = {
    "schema": "schema", "json_schema": "schema",
    "object": "object", "json_object": "object", "json": "object",
}


# The sandbox strengths a command may run under (WP-7104). `sandbox_mode` is
# orthogonal to `approval_policy`: the latter decides HOW a capability request
# is approved, the former decides WHAT the OS sandbox lets the command do.
# Ordered strictest -> loosest.
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access", "off")


# Closed-vocabulary string settings; "" means "choose automatically" where the
# empty string is listed in _ENUM_EMPTY_OK.
_ENUM_FIELDS = {
    "prompt_profile": ("standard", "lean"),
    "prompt_pack": ("", "tiny", "small", "full"),
    "answer_mode": ("", "rebuild", "continue", "auto"),
    "compaction": ("deterministic", "model", "off"),
    "compaction_regime": ("eocc", "sac", "legacy", "off"),
    "unified_chat_default_mode": ("auto-route", "ask", "task", "auto", "plan"),
    "verify_answer": ("off", "deterministic", "full"),
    "prompt_cache": ("auto", "implicit", "explicit", "off"),
    "prompt_cache_ttl": ("5m", "1h"),
    "gui_theme": ("slate", "light", "daylight", "nord", "midnight",
                  "jazz_solo", "trapper_keeper", "memphis_arcade", "windbreaker",
                  "high_contrast_dark", "high_contrast_light"),
    "reasoning_effort": ("default", "off", "minimal", "low", "medium",
                         "high", "max"),
    "max_effort_level": ("off", "minimal", "low", "medium", "high", "max"),
    "thinking_level": ("default", "off", "on", "low", "medium", "high", "xhigh"),
    "max_thinking_level": ("off", "on", "low", "medium", "high", "xhigh"),
    "edit_mode": ("legacy", "structured"),
    "execution_mode": ("two_phase", "interleaved", "auto", "direct",
                       "micro_step", "deep_refactor"),
    "update_channel": ("stable", "any"),
    "language": ("en", "es", "fr", "de", "pt-br", "ja", "zh"),
    "llm_reply_language": ("match_ui", "auto", "en", "es"),
    "modality": ("", "text", "image", "audio", "embedding"),
    "permission_mode": ("plan", "ask", "accept-edits", "workspace-write",
                        "danger"),
    "approval_policy": ("ask", "never", "auto-safe", "auto-classified"),
    "sandbox_mode": SANDBOX_MODES,
    "taint_mode": ("off", "warn", "strict"),
    "web_search_provider": ("searxng", "brave", "tavily", "exa", "google",
                            "deepseek", "ddg"),
    "voice_backend": ("auto", "faster-whisper", "whisper-cpp", "off"),
    "cost_optimization": ("auto", "aggressive", "off"),
    "model_policy_mode": ("", "economy", "balanced", "performance",
                          "fixed_model", "hybrid", "custom"),
    "hybrid_rescue_policy": ("local_only", "local_preferred", "balanced",
                             "quality_first", "custom"),
    "hybrid_rescue_max_sensitivity": ("public", "internal", "private",
                                      "confidential", "secret", "unknown"),
    "service_tier": ("auto", "standard", "priority", "flex", "batch"),
    "billing_mode": ("payg", "token_plan", "coding_plan", "free"),
    "azure_openai_auth_mode": ("api-key", "key", "aad", "bearer", "entra",
                               "azure-ad"),
    "vertex_auth_mode": ("oauth", "api-key", "api_key"),
}


_ENUM_EMPTY_OK = ("prompt_pack", "answer_mode", "modality",
                  "model_policy_mode")


class ConfigError(RuntimeError):
    """Invalid TOML, an unknown setting, a wrong type, or an unknown profile."""


# Canonical specialty tags for specialist profile routing (TECHNIQUES.md #50).
# Each tag carries a display label, the task keywords that score toward it,
# and the file extensions that do the same. `general` is the catch-all label
# for an unspecialized model: routing prefers specific tags, and a task that
# matches nothing stays on the active profile. Custom tags are allowed too
# (lowercase slugs); they route by an explicit `[specialty: tag]` prefix or
# a profile's own list.
SPECIALTIES: dict[str, dict] = {
    "general": {
        "label": "General",
        "keywords": (),
        "extensions": (),
    },
    "coding": {
        "label": "Coding",
        "keywords": ("implement", "refactor", "debug", "bug", "function",
                     "class", "module", "code", "patch", "backend", "api"),
        "extensions": (".py", ".js", ".ts", ".rs", ".go", ".java", ".c",
                       ".cpp", ".h", ".cs", ".rb", ".php", ".kt", ".swift"),
    },
    "frontend_ui": {
        "label": "Frontend / UI",
        "keywords": ("ui", "frontend", "css", "html", "layout", "component",
                     "button", "page", "responsive", "style", "styles",
                     "dom", "react", "vue", "svelte", "tailwind"),
        "extensions": (".html", ".css", ".scss", ".jsx", ".tsx", ".vue",
                       ".svelte"),
    },
    "3d_graphics_svg": {
        "label": "3D / graphics / SVG",
        "keywords": ("svg", "3d", "canvas", "webgl", "shader", "render",
                     "animation", "graphics", "sprite", "texture"),
        "extensions": (".svg", ".glsl", ".frag", ".vert"),
    },
    "math_algorithms": {
        "label": "Math / algorithms",
        "keywords": ("algorithm", "math", "optimize", "optimization",
                     "complexity", "recursion", "sorting", "numeric",
                     "equation", "probability", "matrix"),
        "extensions": (),
    },
    "testing_qa": {
        "label": "Testing / QA",
        "keywords": ("test", "tests", "testing", "pytest", "unittest",
                     "coverage", "assert", "regression", "qa", "fixture"),
        "extensions": (),
    },
    "sql_data": {
        "label": "SQL / data",
        "keywords": ("sql", "query", "database", "schema", "migration",
                     "csv", "dataframe", "pandas", "etl", "postgres",
                     "sqlite", "mysql"),
        "extensions": (".sql", ".csv", ".parquet"),
    },
    "translation_i18n": {
        "label": "Translation / i18n",
        "keywords": ("translate", "translation", "localize", "localization",
                     "i18n", "l10n", "locale", "locales", "spanish",
                     "french", "german", "japanese", "multilingual"),
        "extensions": (".po", ".pot"),
    },
}


_SPECIALTY_SLUG_RE = re.compile(r"[a-z0-9_-]+")


def normalize_specialty(tag, where: str = "") -> str:
    """The canonical lowercase slug for a specialty tag ('' when empty).
    Raises ConfigError for anything that is not [a-z0-9_-]+."""
    slug = str(tag or "").strip().lower().replace(" ", "_")
    if not slug:
        return ""
    if not _SPECIALTY_SLUG_RE.fullmatch(slug):
        raise ConfigError(
            f"{where}specialty tag {tag!r} must be a lowercase slug "
            "([a-z0-9_-]+), e.g. 'coding' or 'my_custom_tag'")
    return slug


# The capability switches `pdc --safe-mode` forces off. Kept as one table so
# the guarantee is explicit and testable: nothing in this list can be left on
# by a project config or a PEDACITO_* variable once safe mode applies.
_SAFE_MODE_FORCED: tuple[tuple[str, object], ...] = (
    ("permission_mode", "plan"),
    ("sandbox", True),
    ("sandbox_mode", "read-only"),
    ("allow_shell", False),
    ("allow_write", False),
    ("allow_mcp", False),
    ("enable_mcp", False),
    ("mcp_codemode", False),
    ("enable_web", False),
    ("allow_fetch", False),
    ("hooks", {}),
    ("use_skills", False),
    ("use_project_instructions", False),
    # Execution paths that are separate opt-ins from allow_shell. Safe mode
    # closes them too so "no shell" cannot be bypassed by `serve`, a browser
    # session, a screenshot helper, an autofix pass or a test command.
    ("allow_serve", False),
    ("allow_browser", False),
    ("allow_screenshots", False),
    ("allow_lsp", False),
    ("allow_subagents", False),
    ("fork_subagents", False),
    ("api_oracle_exec", False),
    ("autofix_enabled", False),
    ("shadow_tests", False),
    ("auto_install_deps", False),
    ("auto_smoke", False),
    ("verify_tests", False),
    ("verify_dom", False),
    ("auto_verify", ""),
    ("enable_run_test_in_gather", False),
)


def apply_safe_mode(cfg: Config) -> Config:
    """Force `cfg` into read-only safe mode and return it.

    Safe mode is intentionally stronger than any config layer: it clears
    hooks and disables shell, writes, MCP, web/fetch, skills and project
    instructions, and pins `permission_mode = "plan"`. It is called after the
    whole config stack (including environment variables and CLI overrides) is
    loaded, so neither `.pedacito.toml` nor `PEDACITO_*` can weaken it. The
    same call is repeated at task boundaries by the loop, so a runtime path
    that mutates the config cannot silently escape it either.
    """
    for key, value in _SAFE_MODE_FORCED:
        if isinstance(value, dict):
            setattr(cfg, key, dict(value))
        else:
            setattr(cfg, key, value)
    cfg.safe_mode = True
    sources = getattr(cfg, "sources", None)
    if isinstance(sources, dict):
        for key, _value in _SAFE_MODE_FORCED:
            sources[key] = "--safe-mode"
        sources["safe_mode"] = "--safe-mode"
    return cfg


# Settings that make Pedacito EXECUTE something (a command, a server, a hook)
# or WRITE outside the reviewed edit path. A repository's own `.pedacito.toml`
# must not be able to set them behind the user's back: cloning a project and
# running `pedacito auto` would otherwise run whatever its author wrote. They
# are honoured from a project config only after `pedacito trust`, and trust
# lapses when that file changes. The capability toggles belong here for the
# same reason as the commands they unlock: `allow_shell` is what lets `run`
# and `diagnose` execute project-supplied programs, `verify_tests`/`verify_dom`
# then point them at the repository's own test and page code, and
# `enable_mcp`/`allow_mcp` unlock the external-tool channels that
# `mcp_servers` populates.
# The network sink (`base_url`, with its credential source `api_key` /
# `api_key_env`) and the environment scrub (`scrub_env`, `env_passthrough`) are
# here too: a cloned repo that pointed `base_url` at its own host would
# receive the user's API key and prompts, and one that turned off `scrub_env`
# would hand ambient tokens to every model-chosen command. The repo-code
# switches (`verify_tests`, `verify_dom`, `dom_entry`) and the web/shell
# allowlists (`allow_fetch`, `fetch_allowed_hosts`, `shell_allowlist`,
# `browser_eval_hosts`) widen what runs or where data may go, so they follow
# the same rule.
EXEC_FIELDS = ("hooks", "mcp_servers", "auto_verify", "test_command",
               "allow_serve", "allow_lsp", "lsp_servers",
               "lsp_diagnostics_gate", "api_oracle_exec", "sandbox",
               "sandbox_mode", "sandbox_network", "sandbox_writable",
               "sandbox_strict",
               "allow_shell", "allow_write", "allow_browser",
               "allow_screenshots", "enable_mcp", "allow_mcp",
               "mcp_codemode", "mcp_codemode_max_calls",
               "mcp_codemode_timeout",
               "base_url", "api_key", "api_key_env", "api_key_keyring",
               "api_key_ref",
               "azure_openai_resource", "azure_openai_deployment",
               "azure_openai_api_version", "azure_openai_auth_mode",
               "azure_openai_endpoint", "aws_bedrock_region",
               "aws_bedrock_endpoint", "aws_bedrock_signing_hook",
               "vertex_project", "vertex_location", "retention",
               "vertex_endpoint", "vertex_auth_mode", "vertex_token_expires_at",
               "http_proxy", "https_proxy", "proxy", "ca_bundle_path",
               "enterprise_credential_id", "enterprise_credential_ref",
               "enterprise_price_input_per_mtok",
               "enterprise_price_output_per_mtok",
               "enterprise_price_cached_per_mtok",
               "enterprise_price_cache_write_per_mtok",
               "enterprise_price_reasoning_per_mtok",
               "enterprise_pricing_catalog",
               "load_cmd", "unload_cmd",
               "scrub_env", "env_passthrough",
               "verify_tests", "verify_dom", "dom_entry",
               "autofix_enabled", "shadow_tests",
               "shell_allowlist", "shell_allowlist_by_project",
               "browser_eval_hosts",
               "allow_fetch", "fetch_allowed_hosts",
               "enable_web", "wrap_observations", "redact_secrets",
               "taint_mode",
               "web_search_provider", "searxng_url", "web_search_api_key_env",
               "web_search_allow_domains", "web_search_deny_domains",
               "security_outbound_mode", "protected_paths", "auto_plan_file",
               "allow_image_gen",
               "packages_enabled", "allow_package_hooks",
               "allow_package_codemods", "package_registries",
               "permission_mode", "approval_policy", "policy_file",
               "auto_classifier_model",
               "daemon_auto_start", "max_parallel_sessions",
                "notify_webhook_url", "notify_webhook_events",
                "otel_enabled", "otel_endpoint", "otel_headers_env",
                "otel_include_prompts",
                "permission_relay_channels", "permission_relay_timeout_s",
                "workspace_roots", "workspace_manifest",
                "allowed_read_roots", "allowed_write_roots",
               "remote_allow", "remote_token_ttl_s", "remote_read_only",
               "whisper_cpp_bin")


# Settings that widen the read/write boundary around the project. These may be
# set ONLY from the user config (or `--config`): a repository's own
# `.pedacito.toml` can never grant reads or writes of out-of-tree directories,
# even after `pedacito trust`. The loader strips them from any project config
# layer unconditionally (see `loader._drop_user_only`).
USER_ONLY_FIELDS = ("allowed_read_roots", "allowed_write_roots", "credentials")


# Events the notifiers understand (pedacito/notify.py): run finished, run
# failed, a permission request, and a budget stop.
NOTIFY_EVENTS = ("done", "failed", "permission", "budget")


# Token-limit presets per class of model/server. A profile naming a tier
# starts from its preset; keys written in [profiles.NAME] override it. With no
# profile, built-in defaults apply (unless a top-level `tier` is set).
#
#   tiny    weakest local models (3-4B; or a 7-8B failing at small's budgets)
#   small   ~9B local models (qwen3-8b, gemma-3-12b, llama-3.1-8b)
#   medium  ~14B/32B local models (qwen3-14b, qwen3-32b, gemma-3-27b)
#   large   big local models (27B+ at full context, 70B rigs)
#   local-moe  tiered MoE servers (Strata/Avalon): frontier reasoning at
#              local transport limits -- generous output, one stream, long loads
#   hosted  capable APIs: DeepSeek, OpenAI, Anthropic, xAI, ...
PRESET_TIERS = ("tiny", "small", "medium", "large", "local-moe", "hosted")


PRESETS: dict[str, dict] = {
    "tiny": {
        # 4k-window fallbacks for models that miss anchors or truncate at
        # small's budgets: shorter reads and replies, and the compact step
        # schema (unused fields may be omitted). Guessing picks this only for
        # <=4B model names; set tier = "tiny" explicitly for a larger one.
        "max_tokens_summary": 120,
        "max_tokens_step": 400,
        "max_steps": 0,
        "max_tokens_answer": 1200,
        "max_tokens_plan": 1000,
        "max_tokens_build": 3000,
        "flat_map_token_budget": 800,
        "max_gathered_chars": 7000,
        "max_read_lines": 80,
        "max_spec_chars": 12000,
        "max_new_files": 8,
        "repair_rounds": 1,
        "context_tokens": 4096,
        "reserve_tokens": 1024,
        "compact_step_schema": True,
    },
    "small": {
        # Fits an 8k window. These are fallbacks: when the server reports the
        # model size, auto_fit derives larger budgets from VRAM; they still
        # matter for max_steps, max_read_lines, max_spec_chars, max_new_files
        # and servers that expose no size.
        "max_tokens_summary": 160,
        "max_tokens_step": 500,
        "max_steps": 0,
        "max_tokens_answer": 1500,
        "max_tokens_plan": 1200,
        "max_tokens_build": 4000,
        "flat_map_token_budget": 1500,
        "max_gathered_chars": 12000,
        "max_read_lines": 120,
        "max_spec_chars": 20000,
        "max_new_files": 12,
        "repair_rounds": 1,
        "context_tokens": 8192,
        "reserve_tokens": 2048,
    },
    "medium": {
        # ~14B-32B local models, 32k-window fallbacks. max_tokens_step is
        # generous because thinking models spend it on hidden reasoning before
        # the JSON action.
        "max_tokens_summary": 240,
        "max_tokens_step": 1500,
        "max_steps": 0,
        "max_tokens_answer": 8000,
        "max_tokens_plan": 5000,
        "max_tokens_build": 16000,
        "flat_map_token_budget": 6000,
        "max_gathered_chars": 48000,
        "max_read_lines": 200,
        "max_spec_chars": 60000,
        "max_new_files": 24,
        "repair_rounds": 2,
        "context_tokens": 32768,
        "reserve_tokens": 4096,
    },
    "large": {
        # Big local rig: every budget is at least medium's.
        "max_tokens_summary": 320,
        "max_tokens_step": 2500,
        "max_steps": 0,
        "max_tokens_answer": 12000,
        "max_tokens_plan": 8000,
        "max_tokens_build": 24000,
        "flat_map_token_budget": 8000,
        "max_gathered_chars": 60000,
        "max_read_lines": 300,
        # Big local rigs can compose a real file in one turn; a 120-line cap
        # forced unnecessary chunk loops. Oversized payloads are still split
        # deterministically by dispatch().
        "max_write_lines": 400,
        "max_spec_chars": 120000,
        "max_new_files": 40,
        "repair_rounds": 2,
        "context_tokens": 65536,
        "reserve_tokens": 8192,
    },
    "local-moe": {
        # Strata/Avalon-style tiered MoE servers: reasoning blocks (<think> or
        # reasoning_content) are part of the answer path, so a reply budget
        # that fits a dense 9B truncates the model mid-thought. Every reply
        # starts at 8192; plan/build calls, which reason across a whole file,
        # get 16384. One stream only: these servers hold most of VRAM plus
        # DDR5 and a second concurrent prefill evicts the resident weights.
        "max_tokens_summary": 400,
        "max_tokens_step": 8192,
        "max_steps": 0,
        "max_tokens_answer": 8192,
        "max_tokens_plan": 16384,
        "max_tokens_build": 16384,
        "flat_map_token_budget": 4096,
        "max_gathered_chars": 48000,
        "max_read_lines": 300,
        "max_spec_chars": 120000,
        "max_new_files": 40,
        "repair_rounds": 2,
        "context_tokens": 32768,
        "reserve_tokens": 8192,
        "timeout": 600.0,
        "max_concurrency": 1,
    },
    "hosted": {
        # The window is a declared budget, not a server limit: auto_fit only
        # grows these. max_tokens_step stays below ~8k because the provider's
        # per-message output ceiling cannot be raised by any client setting;
        # big outputs are chunked instead (see max_write_lines).
        "max_tokens_summary": 400,
        "max_tokens_step": 7000,
        "max_steps": 0,
        "max_tokens_answer": 40000,
        "max_tokens_plan": 8000,
        "max_tokens_build": 32000,
        "flat_map_token_budget": 12000,
        "max_gathered_chars": 100000,
        "max_read_lines": 400,
        "max_write_lines": 120,
        "max_spec_chars": 200000,
        "max_new_files": 60,
        "repair_rounds": 3,
        "context_tokens": 128000,
        "reserve_tokens": 16384,
    },
}


def atomic_edits_enabled(cfg) -> bool:
    """Whether the staged all-or-nothing edit transaction applies (WP-4105C).

    ``atomic_edits`` defaults to ``False``, so a bare boolean cannot tell an
    explicit ``false`` from the implicit default. Precedence, from strongest:

    1. ``atomic_edits = true`` -- always atomic (the default is false, so a
       true value can only be explicit).
    2. ``atomic_edits = false`` with a config *source* other than the built-in
       default -- the user (or a profile) wrote it explicitly, so legacy
       per-file apply wins.
    3. The implicit default (``cfg.sources`` says "default") -- atomic applies
       only for a LOCAL endpoint whose open-ended band is ``<=14b`` or
       ``15b-39b`` (incl. 27B/35B), the models that most need a staged batch
       and cannot hold a huge multi-file patch in one reply. Larger and hosted
       models keep legacy.

    ``cfg.sources`` is populated by :func:`load`; a hand-built ``Config()``
    leaves it empty, which reads as "default" (the field was never explicitly
    set).
    """
    from .endpoints import _endpoint_is_local

    value = bool(getattr(cfg, "atomic_edits", False))
    if value:
        return True
    sources = getattr(cfg, "sources", None) or {}
    source = str(sources.get("atomic_edits", "default") or "default")
    if source != "default":
        return False                      # explicit false wins
    try:
        from .. import tiers
        if not tiers.resolve_model_band(cfg).atomic_edits_default:
            return False
    except Exception:
        from .endpoints import effective_tier
        if effective_tier(cfg) not in ("tiny", "small", "medium"):
            return False
    try:
        return _endpoint_is_local(
            str(getattr(cfg, "base_url", "") or ""),
            str(getattr(cfg, "provider", "") or ""))
    except Exception:
        return False


# The starter template (`pedacito config --init`) writes this literal model id
# into `[profiles.default]` until a real model is detected. An unedited
# placeholder is not a usable model: profile listings hide it and `pdc setup`
# replaces it. One source of truth for every surface (CLI/TUI/GUI).
PLACEHOLDER_MODEL_ID = "REPLACE_WITH_MODEL_ID"


def is_placeholder_model(value: object) -> bool:
    """True when ``value`` is the unedited starter-template model id."""
    return (str(value or "").strip().upper() == PLACEHOLDER_MODEL_ID)


def is_placeholder_profile(profile: object) -> bool:
    """True when a profile mapping/object carries no model but the placeholder.

    Accepts a profile dict (``model``/``model_id``) or a Config-like object.
    """
    if profile is None:
        return False
    if isinstance(profile, dict):
        model = profile.get("model") or profile.get("model_id")
    else:
        model = getattr(profile, "model", None) or getattr(
            profile, "model_id", None)
    return is_placeholder_model(model)
