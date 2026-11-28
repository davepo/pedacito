"""Configuration: the Config dataclass, TOML loading, and profile resolution.

    from .config import load

    cfg = load(root=project_root, explicit=None, profile="qwen")

Settings come from TOML files. `[universal]`, `[indexing]` and `[agent]` hold
shared defaults; `[profiles.NAME]` holds server/model-specific keys, and
`[profiles.default]` is the fallback when no profile is named. Precedence,
lowest to highest:

    1. built-in defaults
    2. the user config file
         Linux/macOS: ~/.config/pedacito/config.toml
         Windows:     %APPDATA%\\pedacito\\config.toml
    3. <project>/.pedacito.toml           per-project overrides
    4. --config FILE                      an explicit file
    5. [profiles.NAME] from any of those, selected with --profile NAME
    6. PEDACITO_<KEY> environment variables
    7. command-line flags

Unknown keys are reported rather than ignored.
"""

from __future__ import annotations

import difflib
import inspect
import ipaddress
import json
import os
import re
import sys
import textwrap
import tomllib
from dataclasses import MISSING, dataclass, field, fields
from pathlib import Path
from urllib.parse import urlparse

from . import kvcache as kv_cache_mod


def _is_windows() -> bool:
    """True on Windows, including a Linux test that simulates win32."""
    return os.name == "nt" or sys.platform == "win32"


def _user_config_dir() -> Path:
    """%APPDATA%\\pedacito on Windows, $XDG_CONFIG_HOME/pedacito (or
    ~/.config/pedacito) elsewhere."""
    if _is_windows():
        base = os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")
        return Path(base) / "pedacito"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "pedacito"


def user_config_dir() -> Path:
    """Public spelling of the per-user config directory.

    `themes.py` and the GUI handlers use this instead of copying the XDG /
    APPDATA rules, so `themes.json` always lives beside `config.toml`.
    """
    return _user_config_dir()


def _user_state_dir() -> Path:
    """Per-user state that is not tied to a project (session logs and chat
    threads opened with no folder): $XDG_STATE_HOME/pedacito on Linux/macOS
    (or ~/.local/state/pedacito), %LOCALAPPDATA%\\pedacito on Windows."""
    if _is_windows():
        base = os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
        return Path(base) / "pedacito"
    return Path(os.environ.get("XDG_STATE_HOME")
                or Path.home() / ".local" / "state") / "pedacito"


USER_CONFIG = _user_config_dir() / "config.toml"
# Unified theme store: custom palettes and the globally selected theme.  The
# GUI's Theme Manager and the TUI's `/theme` command both read this file.
USER_THEMES = _user_config_dir() / "themes.json"
# Optional per-project state config.  A theme override lives under
# `{"theme": "name"}`; other projects may keep unrelated keys there.
PROJECT_STATE_CONFIG = Path(".pedacito") / "config.json"
USER_STATE_DIR = _user_state_dir()
PROJECT_CONFIG_NAMES = (".pedacito.toml", "pedacito.toml")


def xdg_shadow_note() -> str:
    """A line naming the user config `XDG_CONFIG_HOME` made pedacito ignore.

    The XDG spec says `$XDG_CONFIG_HOME` REPLACES `~/.config`, so setting it
    moves the whole tree -- and a user who edits `~/.config/pedacito/
    config.toml` after that is editing a file pedacito never opens. `profiles`
    then prints an empty table with no reason, which reads as "my config is
    broken" rather than "the config lives somewhere else now". Empty when
    nothing is shadowed."""
    if os.name == "nt" or not os.environ.get("XDG_CONFIG_HOME"):
        return ""
    home_cfg = Path.home() / ".config" / "pedacito" / "config.toml"
    if home_cfg == USER_CONFIG or not home_cfg.exists():
        return ""
    return (f"  note: {home_cfg} exists but is NOT read -- XDG_CONFIG_HOME is "
            f"set to {os.environ.get('XDG_CONFIG_HOME')!r}, and by the XDG "
            f"spec that replaces ~/.config. Profiles belong in "
            f"{USER_CONFIG}.")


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
    #   "two_phase" -- the classic gather-then-answer ladder. The default,
    #     and the right engine for tiny/small/medium local models.
    #   "interleaved" -- the agentic loop: one conversation where the model
    #     reads, edits, runs tests and fixes until the task is done.
    #   "auto" -- interleaved for hosted APIs, local-MoE servers and
    #     calibrated large local models whose card chose native tool calls;
    #     two_phase for everything else.
    execution_mode: str = "two_phase"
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
    max_total_model_calls: int = 30
    max_no_progress_steps: int = 4
    # Task-level budget guard (BUG-218): ceilings on ONE task's total
    # completion tokens and wall-clock seconds, gather + answer + repair
    # together. max_total_model_calls bounds gather only; without these a
    # small model can regenerate rejected drafts until the per-call answer
    # budget is spent many times over (one 4B run: 74k output tokens, 836 s,
    # zero edits). When a ceiling is hit the task stops re-asking and reports
    # what landed. 0 = off. `ask --max-minutes N` sets max_task_seconds.
    max_task_completion_tokens: int = 60000
    max_task_seconds: int = 900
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
    # `append`, and rename/remove them with `move`/`delete`. Off by default: a
    # mid-gather write skips the edit path's syntax check and review page.
    allow_write: bool = False
    # Ceiling on one `write` call's contents, in characters.
    max_write_chars: int = 200_000
    # Maximum lines one reply may emit for one file (gather `write` or
    # answer-phase edit block). 120 keeps a step under deepseek-chat's ~8k
    # output-token ceiling; raise it only if the provider allows longer
    # messages, otherwise clean steps become mid-string truncations.
    max_write_lines: int = 120
    # Let the gather loop run ONE command per step and feed its output back.
    # Off by default: enabling it is a trust decision. Commands run WITHOUT a
    # shell (argv only), so pipes, redirection and `&&` do not work.
    allow_shell: bool = False
    # Background dev servers: start a command, keep it alive, capture its log,
    # and stop it later (`serve` action or `pedacito serve`). This can run
    # arbitrary commands, so it is a separate opt-in from allow_shell.
    allow_serve: bool = False
    serve_wait: float = 3.0
    # Seconds before a `run` command is killed.
    shell_timeout: int = 120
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

    # Profile applied when --profile is not given (or PEDACITO_PROFILE). May be
    # set at the top level of the file, which `--setup` does; must exist in
    # [profiles.*].
    default_profile: str = ""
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
    # USD per million tokens, for cost reporting and max_cost.
    price_input_per_mtok: float = 0.0
    price_output_per_mtok: float = 0.0
    price_cached_per_mtok: float = 0.0
    # Cache-write tokens (explicit prompt caching) are billed separately from
    # cache reads on Anthropic/DashScope-style providers.
    price_cache_write_per_mtok: float = 0.0
    # Strict (reservation-based) cost cap: when True, `max_cost` is enforced by
    # reserving a conservative maximum from KNOWN pricing/output bound before
    # every billable call and refusing unknown pricing, unknown usage, or
    # unbounded output. Default False keeps the legacy estimate-only `max_cost`.
    strict_cost_budget: bool = False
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
    # Context-pressure edit discipline: an effective window at or below this
    # many tokens is "small" -- the answer brief then demands chunked/anchored
    # edits, and a whole-file rewrite of a file larger than
    # max_whole_file_lines is refused before it can land (unless the task
    # explicitly asks to rewrite that very file). 0 = off.
    small_context_tokens: int = 16384
    max_whole_file_lines: int = 120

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
    approval_policy: str = "ask"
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

    # --- Local scheduler and file watcher (WP-4202C) -------------------------
    # `pdc schedule` local cron tasks. Each entry is a table with id/cron/
    # project/task/mode/max_cost_usd/max_minutes/enabled. Runs `pedacito ask`
    # on your behalf (worktree-isolated, D14 sandbox-gated and budget-capped),
    # so this is an execution setting: a project's own `.pedacito.toml` cannot
    # set it until `pedacito trust`.
    schedules: list[dict] = field(default_factory=list)
    # `pdc watch` debounced file-triggered tasks. Each entry is a table with
    # id/project/patterns/ignore/task/debounce_ms/max_cost_usd/max_minutes.
    # Runs `pedacito ask` when matched files change, under the same worktree
    # isolation, D14 sandbox gate and budget cap, so this is an execution
    # setting: a project's own `.pedacito.toml` cannot set it until trust.
    watch_rules: list[dict] = field(default_factory=list)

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
    # Hook commands per event, e.g. hooks = { post_edit = ["ruff format {file}"] }
    # -- run without a shell, JSON event on stdin.
    hooks: dict = field(default_factory=dict)
    hook_timeout: int = 10
    # Packages are metadata/content only by default. Package hooks and codemods
    # require both a trusted manifest and these explicit user-scope gates.
    packages_enabled: bool = True
    allow_package_hooks: bool = False
    allow_package_codemods: bool = False
    # Opt-in `fetch` action: URL -> readable text, domain-allowlisted.
    allow_fetch: bool = False
    fetch_allowed_hosts: tuple[str, ...] = ()
    max_fetch_chars: int = 6000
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
    # Interface language: "en" or "es". Menus, messages and the GUI/TUI chrome
    # are localised from pedacito/locales/<code>.json; the CLI flag,
    # PEDACITO_LANG (alias PEDACITO_LANGUAGE) and this key all feed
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
    # Cosmetic Captain Picard Mode: relabels GUI/TUI submit, OK, Save, Apply,
    # Run, and Commit buttons to 'Make it so.'
    picard_mode: bool = False

    # --- Telemetry and retention (local only) --------------------------------
    # One-line telemetry ribbon on stderr after each task (context bar,
    # turn tokens, speed, cache hit). Never shown in --jsonl / rpc modes.
    show_telemetry: bool = True
    # One JSON line per significant action under .pedacito/events/.
    log_events: bool = True
    # `pedacito prune` defaults (0 = keep everything).
    keep_sessions: int = 0
    keep_backups: int = 0
    keep_events: int = 20
    log_max_bytes: int = 2_000_000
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
        return capability_profile(self)

    @property
    def is_local_moe(self) -> bool:
        """True for a tiered MoE local server (Strata/Avalon)."""
        return is_local_moe(self)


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
                 "shell_allowlist_by_project")
_TUPLE_FIELDS = ("extra_extensions", "shell_allowlist",
                 "env_passthrough", "protected_paths", "shell_deny",
                 "browser_eval_hosts", "fetch_allowed_hosts",
                 "sandbox_writable", "specialties")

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
# Runtime-only fields accepted in a file for forward compatibility but never
# applied from it. `safe_mode` belongs here so neither `.pedacito.toml` nor a
# PEDACITO_* variable can turn safe mode on or off; only --safe-mode or an
# explicit apply_safe_mode(cfg) call does that.
_RUNTIME_ONLY_FIELDS = ("safe_mode",)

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


def kv_quant_bits(value: str) -> float | None:
    """Effective bits per cache element for a quantization name, or None if unset."""
    try:
        return kv_cache_mod.kv_quant_bits(value)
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


# Closed-vocabulary string settings; "" means "choose automatically" where the
# empty string is listed in _ENUM_EMPTY_OK.
_ENUM_FIELDS = {
    "prompt_profile": ("standard", "lean"),
    "prompt_pack": ("", "tiny", "small", "full"),
    "answer_mode": ("", "rebuild", "continue", "auto"),
    "compaction": ("deterministic", "model", "off"),
    "verify_answer": ("off", "deterministic", "full"),
    "prompt_cache": ("auto", "implicit", "explicit", "off"),
    "prompt_cache_ttl": ("5m", "1h"),
    "gui_theme": ("slate", "light", "daylight", "nord", "midnight",
                  "jazz_solo", "trapper_keeper", "memphis_arcade", "windbreaker"),
    "reasoning_effort": ("default", "low", "medium", "high"),
    "edit_mode": ("legacy", "structured"),
    "execution_mode": ("two_phase", "interleaved", "auto"),
    "update_channel": ("stable", "any"),
    "language": ("en", "es"),
    "llm_reply_language": ("match_ui", "auto", "en", "es"),
    "modality": ("", "text", "image", "audio", "embedding"),
    "permission_mode": ("plan", "ask", "accept-edits", "workspace-write",
                        "danger"),
    "approval_policy": ("ask", "never", "auto-safe"),
}
_ENUM_EMPTY_OK = ("prompt_pack", "answer_mode", "modality")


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


def _flatten(data: dict, path: Path) -> tuple[dict, dict]:
    """Accept flat keys and named sections; reject anything unrecognised.

    Returns (settings, profiles), where profiles are named override sets
    (`[profiles.qwen]` tables).
    """
    flat: dict = {}
    profiles: dict = {}
    unknown: list[str] = []
    data = dict(data)
    for name, body in (data.pop(PROFILE_SECTION, None) or {}).items():
        if not isinstance(body, dict):
            raise ConfigError(f"{path}: [profiles.{name}] must be a table")
        body = {k: v for k, v in body.items()
                if _canonical(k) not in _RUNTIME_ONLY_FIELDS}
        # `tier` is a preset selector consumed by _apply_preset, not a setting.
        bad = [k for k in body
               if _canonical(k) not in _FIELDS and k != "tier"]
        if bad:
            raise ConfigError(f"{path}: [profiles.{name}] unknown setting(s): "
                              f"{', '.join(bad)}")
        profiles[name] = {_canonical(k): v for k, v in body.items()}
    for key, value in data.items():
        if _canonical(key) in _RUNTIME_ONLY_FIELDS:
            # Accepted but never applied: `safe_mode` is CLI/runtime only.
            continue
        if isinstance(value, dict) and _canonical(key) not in _TABLE_FIELDS:
            if key not in _SECTIONS:
                unknown.append(f"[{key}]")
                continue
            for k, v in value.items():
                field = _canonical(k)
                if field in _RUNTIME_ONLY_FIELDS:
                    continue
                if field in _FIELDS:
                    flat[field] = v
                else:
                    unknown.append(f"{key}.{k}")
        elif _canonical(key) in _FIELDS:
            flat[_canonical(key)] = value
        else:
            unknown.append(key)
    if unknown:
        lines = [f"{path}: unknown setting(s):"]
        for u in unknown:
            bare = u.strip("[]").split(".")[-1]
            near = difflib.get_close_matches(bare, _FIELDS, n=1, cutoff=0.7)
            lines.append(f"  {u}" + (f"   did you mean '{near[0]}'?" if near else ""))
        lines.append("Run `pedacito config` to see every valid setting.")
        raise ConfigError("\n".join(lines))
    return flat, profiles


def _coerce(name: str, value, path: Path | None = None):
    """Convert a raw TOML value to its Config field's type; forgives
    int-for-float and list-for-tuple, strict about everything else."""
    target = _FIELDS[name].type
    if isinstance(target, str):  # from __future__ annotations
        target = {"str": str, "float": float, "int": int, "bool": bool}.get(
            target, target)
    where = f"{path}: " if path else ""
    if name == "vram_gb":
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ConfigError(
                f"{where}{name} must be a positive whole number of gigabytes, "
                f"got {value!r}")
        return value
    if name in ("k_cache_quant", "v_cache_quant"):
        return _normalise_kv_quant(value)
    if name == "model_arch":
        norm = str(value or "").strip().lower().replace("-", "_")
        if norm in ("", "auto", "none", "default"):
            return ""
        if norm in ("dense", "moe"):
            return norm
        raise ConfigError(f"{where}{name} must be 'dense', 'moe' or empty, "
                          f"got {value!r}")
    if name == "model_quant":
        return str(value or "").strip().lower()
    if name == "kv_cache_bytes_per_token":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ConfigError(
                f"{where}{name} must be a non-negative whole number of bytes, "
                f"got {value!r}")
        return value
    if name == "idle_compact_seconds":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ConfigError(
                f"{where}{name} must be a non-negative whole number of seconds "
                f"(0 = disabled), got {value!r}")
        return value
    if name == "max_parallel_sessions":
        if isinstance(value, bool) or not isinstance(value, int) \
                or not 1 <= value <= 16:
            raise ConfigError(
                f"{where}{name} must be a whole number from 1 to 16, "
                f"got {value!r}")
        return value
    if name == "notify_webhook_events":
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{where}{name} must be a list of events, e.g. "
                              '["done", "failed"]')
        events = [str(v).strip().lower() for v in value]
        bad = [v for v in events if v not in NOTIFY_EVENTS]
        if bad:
            raise ConfigError(f"{where}{name} has unknown event(s) "
                              f"{', '.join(bad)}; choose from "
                              f"{', '.join(NOTIFY_EVENTS)}")
        return list(dict.fromkeys(events))
    if name == "json_mode":
        norm = _JSON_MODE_ALIASES.get(str(value).strip().lower())
        if norm is None:
            raise ConfigError(
                f"{where}{name} must be 'schema' or 'object', got {value!r}"
                "  ('json_object' / 'json' mean 'object';"
                " 'json_schema' means 'schema')")
        return norm
    if name == "tool_mode":
        norm = str(value).strip().lower()
        if norm not in ("grammar", "native", "plain"):
            raise ConfigError(f"{where}{name} must be 'grammar', 'native' or "
                              f"'plain', got {value!r}")
        return norm
    if name == "edit_style":
        norm = str(value).strip().lower()
        if norm in _NONE_WORDS:
            return None
        if norm not in ("quote", "anchor"):
            raise ConfigError(f"{where}{name} must be 'quote' or 'anchor' "
                              "(leave it out to let the model card decide), "
                              f"got {value!r}")
        return norm
    if name in _OPTIONAL_TYPES:
        want = _OPTIONAL_TYPES[name]
        if want is bool:
            if not isinstance(value, bool):
                raise ConfigError(
                    f"{where}{name} should be true or false (leave it out to "
                    f"let the model card decide), got {value!r}")
            return value
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or value < 0:
            raise ConfigError(
                f"{where}{name} should be a non-negative number (leave it out "
                f"to use the global value), got {value!r}")
        return float(value)
    if name == "mcp_servers":
        # Two accepted formats: the legacy list of stdio command strings (kept
        # as a tuple, so the `mcp` action's catalog path is unchanged), or the
        # named [mcp_servers.<name>] server tables (kept as a dict of dicts).
        if isinstance(value, dict):
            out: dict = {}
            for k, v in value.items():
                if not isinstance(v, dict):
                    raise ConfigError(
                        f"{where}[mcp_servers.{k}] must be a table with "
                        "command/args (stdio) or url (HTTP) keys")
                out[str(k)] = dict(v)
            return out
        if isinstance(value, (list, tuple)):
            return tuple(str(v) for v in value)
        raise ConfigError(f"{where}{name} must be a list of command strings "
                          "or [mcp_servers.<name>] tables")
    if name == "specialties":
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{where}{name} must be a list of tags, e.g. "
                              '["coding", "testing_qa"]')
        out: list[str] = []
        for v in value:
            slug = normalize_specialty(v, where)
            if slug and slug not in out:
                out.append(slug)
        return tuple(out)
    if name == "shell_allowlist_by_project":
        # { project root = [pattern, ...] }; keys stay as written (the
        # consumer normalises them), values become tuples of strings.
        if not isinstance(value, dict):
            raise ConfigError(
                f"{where}{name} must be a table mapping project roots to "
                'allow-rule lists, e.g. { "/path/to/proj" = ["pytest *"] }')
        out: dict = {}
        for k, v in value.items():
            if not isinstance(v, (list, tuple)):
                raise ConfigError(
                    f"{where}{name}[{k!r}] must be a list of patterns, "
                    'e.g. ["pytest *", "cargo test *"]')
            out[str(k)] = tuple(str(p) for p in v)
        return out
    if name in _TUPLE_FIELDS:
        if not isinstance(value, (list, tuple)):
            example = ('["pytest", "python"]' if name == "shell_allowlist"
                       else '[".jinja", ".proto"]' if name == "extra_extensions"
                       else '["a", "b"]')
            raise ConfigError(f"{where}{name} must be a list, e.g. {example}")
        return tuple(str(v) for v in value)
    if name in _TABLE_FIELDS:
        if not isinstance(value, dict):
            raise ConfigError(
                f"{where}{name} must be a table, e.g. "
                f"[profiles.NAME.{name}] with keys underneath")
        return dict(value)
    if name in _ENUM_FIELDS:
        norm = str(value).strip().lower()
        if norm not in _ENUM_FIELDS[name]:
            raise ConfigError(
                f"{where}{name} must be one of "
                f"{', '.join(repr(v) for v in _ENUM_FIELDS[name] if v or name in _ENUM_EMPTY_OK)}"
                f", got {value!r}")
        return norm
    if target is float and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    if target in (str, int, float, bool) and not isinstance(value, target):
        raise ConfigError(
            f"{where}{name} should be {target.__name__}, "
            f"got {type(value).__name__} ({value!r})")
    return value


def _read_utf8_toml(path: Path) -> dict:
    """Read `path` as a UTF-8 TOML document, raising `ConfigError` on any
    decode or parse problem.

    The bytes are read raw first so a UTF-16 file -- the default
    `Out-File -Encoding Unicode` on Windows PowerShell writes a `\\xff\\xfe`
    BOM and NUL bytes -- is refused with a clear message instead of crashing
    with an unhandled `UnicodeDecodeError` (BUG-04). A UTF-8 BOM is stripped
    cleanly. Shared by `load` and by `pedacito trust`'s pre-trust validation.
    """
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ConfigError(f"{path}: could not be read: {e}") from e
    head = raw[:256]
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in head:
        # No "Config error: " prefix here: `cli.main` already formats a
        # raised `ConfigError` that way, and `pedacito trust` prints this
        # message directly (R2-BUG-07: it used to read "Config error:
        # Config error: ...").
        raise ConfigError(
            f"{path} appears to be UTF-16 (not UTF-8). "
            "On Windows PowerShell, re-save as UTF-8 "
            "(e.g. Set-Content -Encoding utf8).")
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ConfigError(f"{path}: not valid UTF-8: {e}") from e
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: invalid TOML: {e}") from e


def validate_utf8_toml(path: Path) -> str | None:
    """`None` when `path` is valid UTF-8 TOML, else a one-line error message.

    `pedacito trust` calls this BEFORE pinning a `.pedacito.toml` or
    `.pedacito/policy.toml` as trusted, so a UTF-16 or syntactically broken
    file is refused (exit code 2) rather than trusted (BUG-04)."""
    try:
        _read_utf8_toml(path)
    except ConfigError as e:
        return str(e)
    return None


def _read(path: Path) -> tuple[dict, dict]:
    """Parse one TOML config file into (settings, profiles)."""
    return _flatten(_read_utf8_toml(path), path)


def find_project_config(root: Path) -> Path | None:
    """Locate a project-level config file under `root`, if one exists."""
    for name in PROJECT_CONFIG_NAMES:
        p = root / name
        if p.exists():
            return p
    p = root / ".pedacito" / "config.toml"
    return p if p.exists() else None


# The capability switches `pdc --safe-mode` forces off. Kept as one table so
# the guarantee is explicit and testable: nothing in this list can be left on
# by a project config or a PEDACITO_* variable once safe mode applies.
_SAFE_MODE_FORCED: tuple[tuple[str, object], ...] = (
    ("permission_mode", "plan"),
    ("allow_shell", False),
    ("allow_write", False),
    ("allow_mcp", False),
    ("enable_mcp", False),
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




_LOCAL_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "::1", "")


def _hostname(base_url: str) -> str:
    """Lower-cased host of `base_url`, or "" when it cannot be parsed."""
    try:
        return (urlparse(base_url).hostname or "").lower()
    except ValueError:
        return ""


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
               "sandbox_network", "sandbox_writable", "sandbox_strict",
               "allow_shell", "allow_write", "allow_browser",
               "allow_screenshots", "enable_mcp", "allow_mcp",
               "base_url", "api_key", "api_key_env", "api_key_keyring",
               "load_cmd", "unload_cmd",
               "scrub_env", "env_passthrough",
               "verify_tests", "verify_dom", "dom_entry",
               "autofix_enabled", "shadow_tests",
               "shell_allowlist", "shell_allowlist_by_project",
               "browser_eval_hosts",
               "allow_fetch", "fetch_allowed_hosts",
               "enable_web", "wrap_observations", "redact_secrets",
               "security_outbound_mode", "protected_paths", "auto_plan_file",
               "allow_image_gen",
               "packages_enabled", "allow_package_hooks",
               "allow_package_codemods",
               "permission_mode", "approval_policy", "policy_file",
               "daemon_auto_start", "max_parallel_sessions",
               "notify_webhook_url", "notify_webhook_events",
               "schedules", "watch_rules")
TRUST_FILE = "trusted_projects.json"
# Events the notifiers understand (pedacito/notify.py): run finished, run
# failed, a permission request, and a budget stop.
NOTIFY_EVENTS = ("done", "failed", "permission", "budget")


def _trust_path() -> Path:
    return USER_CONFIG.parent / TRUST_FILE


def _file_digest(path: Path) -> str:
    import hashlib
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def is_trusted(config_path: Path) -> bool:
    """Whether the project config at `config_path` was approved (and not
    edited since) with `pedacito trust`."""
    try:
        data = json.loads(_trust_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return data.get(str(Path(config_path).resolve())) == _file_digest(config_path)


def trust_project(config_path: Path) -> Path:
    """Record the current contents of a project config as trusted."""
    tp = _trust_path()
    try:
        data = json.loads(tp.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[str(Path(config_path).resolve())] = _file_digest(config_path)
    tp.parent.mkdir(parents=True, exist_ok=True)
    tp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return tp


def add_project_shell_pattern(project_root, pattern: str) -> bool:
    """Persist one scoped allow-rule into the user config's
    `shell_allowlist_by_project` map, comment-preserving and with a `.bak`.
    Returns True when the file changed; False when the rule was already
    there or the config could not be read/validated/written (the caller's
    live Config update still applies for this session). The user config is
    always trusted, so no `pedacito trust` step is involved."""
    from . import config_editor, fileio, security
    root = security.normalize_project_root(project_root)
    pattern = str(pattern or "").strip()
    if not root or not pattern:
        return False
    path = Path(USER_CONFIG)
    try:
        text = path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError:
        return False
    try:
        data = tomllib.loads(text) if text.strip() else {}
    except ValueError:
        return False
    existing: dict = {}
    for scope in (data, data.get("universal") or {}):
        if isinstance(scope, dict) and isinstance(
                scope.get("shell_allowlist_by_project"), dict):
            existing = scope["shell_allowlist_by_project"]
            break
    merged: dict = {}
    for k, v in existing.items():
        nk = security.normalize_project_root(k)
        if not nk:
            continue
        pats = merged.setdefault(nk, [])
        for p in (v if isinstance(v, (list, tuple)) else ()):
            p = str(p).strip()
            if p and p not in pats:
                pats.append(p)
    pats = merged.setdefault(root, [])
    if pattern in pats:
        return False
    pats.append(pattern)
    new_text = config_editor.set_values(
        text, {"shell_allowlist_by_project": merged})
    try:
        config_editor.validate_text(new_text)
    except ConfigError:
        return False
    try:
        if path.exists():
            fileio.write_bytes(path.with_name(path.name + ".bak"),
                               path.read_bytes())
        path.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(path, new_text.encode("utf-8"))
    except OSError:
        return False
    return True


_warned_untrusted: set[str] = set()


def _drop_untrusted(path: Path, settings: dict, root, quiet: bool = False
                    ) -> dict:
    """`settings` minus the execution-capable keys when the project config is
    not trusted (with one warning per file per process)."""
    bad = [k for k in settings if k in EXEC_FIELDS]
    if not bad or is_trusted(path):
        return settings
    key = str(path)
    if not quiet and key not in _warned_untrusted:
        _warned_untrusted.add(key)
        print(f"[config] ignoring {', '.join(bad)} from {path}: a project "
              "config can only run commands, change the model endpoint or "
              "credentials, or widen network and shell access after you "
              "approve it. Review the file, then run `pedacito trust`.",
              file=sys.stderr)
    return {k: v for k, v in settings.items() if k not in EXEC_FIELDS}


def load(root: Path | None = None, explicit: Path | None = None,
         use_env: bool = True, profile: str | None = None,
         require_hardware: bool = True, warn_budgets: bool = True,
         upgrade_user_config: bool = True) -> Config:
    """Build a Config by layering defaults, user config, project config, an
    explicit --config file, the selected profile, then PEDACITO_* environment
    variables. `cfg.sources` records which layer set each field.

    `upgrade_user_config` (default on) appends options a new release documents
    that the installed user config lacks, commented out. The GUI's own
    post-write reloads pass False: they are reflecting a file they just wrote,
    not converging an installed config.

    `vram_gb` is mandatory for local servers (auto-fit needs it); hosted APIs
    never need it. `pedacito config` passes require_hardware=False so it can
    inspect and repair an incomplete file."""
    cfg = Config()
    # The file a reset command should edit: the explicit --config layer when
    # one was passed, otherwise the user config. Recorded so the TUI can share
    # the CLI's `profile --reset` write path without re-parsing argv.
    cfg._config_path = (str(Path(explicit)) if explicit is not None
                        else str(USER_CONFIG))
    for f in _FIELDS:
        cfg.sources[f] = "default"
    profiles: dict = {}

    layers: list[tuple[str, Path]] = []
    if USER_CONFIG.exists():
        # Additive schema upgrade: a new release may document settings this
        # file has never seen. They are appended COMMENTED OUT, so existing
        # values, profiles and comments survive and the new keys do not
        # become "user"-sourced (which would block auto_fit/model cards).
        # Read-only homes and sandboxes must never break loading.
        if upgrade_user_config:
            try:
                from . import config_editor
                added = config_editor.upgrade_config_file(USER_CONFIG)
            except (OSError, ConfigError):
                added = []
            if added and warn_budgets:
                print(f"[config: added {len(added)} new default option(s) to "
                      f"{USER_CONFIG} (commented out; your settings were "
                      f"untouched): {', '.join(added)}]", file=sys.stderr)
        layers.append(("user config", USER_CONFIG))
    if root is not None:
        proj = find_project_config(Path(root))
        if proj is not None:
            layers.append(("project config", proj))
    if explicit is not None:
        p = Path(explicit)
        if not p.exists():
            raise ConfigError(f"--config {p} does not exist")
        layers.append(("--config", p))

    for label, path in layers:
        settings, found = _read(path)
        if label == "project config":
            settings = _drop_untrusted(path, settings, root)
            found = {n: _drop_untrusted(path, b, root, quiet=True)
                     for n, b in found.items()}
        # BUG-326: merge each profile per key over the earlier layers instead
        # of replacing it wholesale. A partial `[profiles.X]` in --config (say
        # only repair_rounds) used to drop the user profile's base_url/model,
        # silently falling back to [universal] and failing with a generic
        # "cannot reach the server". Later layers still win on the keys they
        # actually set.
        for name, body in found.items():
            profiles[name] = {**profiles.get(name, {}), **body}
        for key, value in settings.items():
            setattr(cfg, key, _coerce(key, value, path))
            cfg.sources[key] = f"{label} ({path})"

    cfg.profiles = profiles

    # Top-level `tier` (no-profile preset); validated here so a typo fails loudly.
    top_tier = cfg.tier
    if top_tier:
        if top_tier not in PRESETS:
            raise ConfigError(
                f"tier must be one of {', '.join(PRESET_TIERS)}, "
                f"got {top_tier!r}"
                + (f" ({cfg.sources.get('tier')})" if cfg.sources.get("tier") else ""))
        for key, value in PRESETS[top_tier].items():
            if cfg.sources.get(key) == "default":
                setattr(cfg, key, _coerce(key, value))
                cfg.sources[key] = f"tier '{top_tier}' preset"
        cfg.active_tier = top_tier

    # Profile choice: --profile, then PEDACITO_PROFILE, then default_profile,
    # then an implicit [profiles.default].
    origin = "--profile"
    if not profile:
        profile = os.environ.get("PEDACITO_PROFILE") or ""
        origin = "env PEDACITO_PROFILE"
    if not profile:
        profile = cfg.default_profile
        origin = "default_profile"
    if not profile and "default" in profiles:
        profile = "default"
        origin = "implicit [profiles.default]"
    if profile:
        if profile not in profiles:
            known = ", ".join(sorted(profiles)) or "(none defined)"
            # XDG_CONFIG_HOME can silently redirect the user config, so say
            # which files were actually searched.
            searched = "; ".join(f"{label}: {path}" for label, path in layers) \
                or f"no config file found (expected: {USER_CONFIG})"
            # And when it shadowed a config that DOES exist under ~/.config,
            # name that file: the reported confusion was editing a config
            # pedacito never reads.
            ignored = xdg_shadow_note()
            hint = ("Define it in your config, or clear `default_profile`. "
                    "Run `pedacito config --setup` to build both interactively."
                    if origin == "default_profile" and not profiles else "")
            raise ConfigError(
                f"No profile named '{profile}' (from {origin}). "
                f"Defined profiles: {known}\n"
                f"Looked in: {searched}\n"
                + ignored
                + (hint + "\n" if hint else "") +
                "Add one to your config:\n\n"
                f"  [profiles.{profile}]\n  model = \"...\"")
        explicit = set(profiles[profile])
        body, tier = _apply_preset(profile, profiles[profile], origin)
        for key, value in body.items():
            # BUG-1001: a tier preset is an adaptive default, not a setting --
            # the same rule as the top-level `tier` preset above and §7's
            # "anything you set explicitly still wins". Keys the user wrote in
            # the profile are explicit limits and always apply; preset-derived
            # keys reach only fields still at their built-in default, so an
            # explicit `max_steps = 15` in a project file is never silently
            # squashed by a tier guessed from the model name.
            if key not in explicit and cfg.sources.get(key, "default") != "default":
                continue
            setattr(cfg, key, _coerce(key, value))
            # Preset-derived values may be replaced by auto_fit; keys the user
            # wrote in the profile are explicit limits.
            how = "explicit" if key in explicit else "tier preset"
            cfg.sources[key] = f"profile '{profile}' (via {origin}; {how})"
        cfg.active_profile = profile
        cfg.active_tier = tier

    # default_profile is excluded: profile selection has already happened.
    if use_env:
        for key in _FIELDS:
            if key == "default_profile":
                continue
            raw = os.environ.get("PEDACITO_" + key.upper())
            if raw is None:
                continue
            setattr(cfg, key, _parse_env(key, raw))
            cfg.sources[key] = f"env PEDACITO_{key.upper()}"
        # PEDACITO_LANG is a short alias for PEDACITO_LANGUAGE, and wins when
        # both are set (matching the i18n.detect_lang precedence).
        lang_alias = os.environ.get("PEDACITO_LANG")
        if lang_alias is not None:
            cfg.language = _parse_env("language", lang_alias)
            cfg.sources["language"] = "env PEDACITO_LANG"

    # Tiered local MoE servers (Strata/Avalon) reason before they answer:
    # floor their output budgets and pin one stream. Hosted APIs with a
    # similar model name are untouched (endpoint decides).
    apply_local_moe_defaults(cfg)

    # Opt-in advanced profiling sits at the same point as the local-moe
    # defaults. With the default auto_tune = false this is a no-op: no
    # hardware reader, subprocess or network call runs, so an existing
    # config is byte-identical to earlier releases.
    if bool(getattr(cfg, "auto_tune", False)):
        try:
            from . import profiler
            profiler.apply_auto_tune(cfg)
        except Exception:
            pass

    # Hosted APIs (DeepSeek in particular) reject response_format json_schema,
    # so switch to "object" unless the user spelled json_mode somewhere.
    host = _hostname(cfg.base_url)
    remote = not _endpoint_is_local(cfg.base_url, cfg.provider)
    deepseek = "deepseek" in cfg.model.lower() or "deepseek" in host

    # Provider compatibility quirks (C4) from the C0 table, applied before the
    # generic hosted switch so a provider's json_mode is not overwritten by it.
    # Claude's OpenAI-compatible endpoint accepts only strict json_schema
    # (json_object 400s) and rejects forced tool_choice; the table records both
    # as json_mode / native_tool_choice. Only defaults are touched, so an
    # explicit value always wins.
    try:
        from . import providers as providers_mod
        prov = providers_mod.provider_for(cfg.base_url, cfg.model)
    except Exception:
        prov = None
    if prov is not None:
        if prov.json_mode and cfg.sources.get("json_mode") == "default":
            cfg.json_mode = prov.json_mode
            cfg._hosted_server = True
            cfg.sources["json_mode"] = (
                f"provider table ({host or cfg.model}); "
                "set json_mode explicitly to override")
        if not prov.native_tool_choice and \
                cfg.sources.get("tool_mode") == "default":
            cfg.tool_mode = "grammar"
            cfg.sources["tool_mode"] = (
                f"provider table ({host or cfg.model}); "
                "set tool_mode explicitly to override")

    # Approximate list prices for known hosted endpoints, so cost reporting
    # and --max-cost mean something without manual setup. Only defaults are
    # filled; any explicit price_* wins. Local servers stay at 0.
    fill_default_prices(cfg)

    if (remote or deepseek) and cfg.sources.get("json_mode") == "default":
        cfg.json_mode = "object"
        cfg._hosted_server = True
        cfg.sources["json_mode"] = (
            "auto-detected hosted API "
            f"({host or cfg.model}); set json_mode explicitly to override")
    elif deepseek and cfg.json_mode == "schema":
        print("[config warning] Model/server is DeepSeek but json_mode was "
              "'schema' -- switching to \"object\" automatically. DeepSeek "
              "rejects json_schema; without this, runs fail with 'would not "
              "produce valid JSON'. Set json_mode explicitly to override.",
              file=sys.stderr)
        cfg.json_mode = "object"
        cfg._hosted_server = True

    # Hosted thinking models (e.g. dashscope Qwen) cut a single reply off near
    # 8k tokens despite a huge context window; default max_output_tokens to
    # that so auto_fit clamps tier/default reply budgets. Not applied to plain
    # deepseek-chat or generic hosts, whose ceilings are larger; set
    # max_output_tokens explicitly for those.
    qwen_thinking = any(t in cfg.model.lower() for t in
                        ("qwq", "qwen3", "qwen-3", "thinking"))
    if qwen_thinking and remote and cfg.sources.get("max_output_tokens") == "default":
        cfg.max_output_tokens = 8000
        cfg.sources["max_output_tokens"] = (
            f"auto-detected output ceiling for hosted thinking model "
            f"({cfg.model}); set max_output_tokens explicitly to override")

    if require_hardware:
        missing = missing_hardware(cfg)
        if missing:
            raise ConfigError(
                "vram_gb is mandatory for local model servers: auto-fit uses "
                "it (with the model's file size, queried from the server) to "
                "size the context window.\n"
                "Add it to your config, in whole gigabytes of VRAM on the "
                "machine running the model:\n\n"
                "  vram_gb = 16\n\n"
                "Missing: " + ", ".join(missing) + "\n"
                "Run `pedacito config --setup` to have it written for you. "
                "Hosted APIs (DeepSeek/OpenAI) do not need it.")

    # Non-fatal: budgets that cannot fit the context window cause truncation
    # errors. `pedacito how` opts out: it uses its own excerpt budget.
    if warn_budgets:
        for warning in budget_warnings(cfg):
            print(f"[config warning] {warning}", file=sys.stderr)
        blind = cost_blind_warning(cfg)
        if blind:
            print(f"[config warning] {blind}", file=sys.stderr)
    return cfg


_PRICE_FIELDS = ("price_input_per_mtok", "price_output_per_mtok",
                 "price_cached_per_mtok", "price_cache_write_per_mtok")


def fill_default_prices(cfg: Config) -> None:
    """Fill the price_* fields from the provider price table for known hosted
    endpoints (approximate USD list prices per million tokens). Only touched
    when every price field is still at its built-in default and the endpoint
    is remote; any explicit price wins, and local servers stay at 0."""
    if any(cfg.sources.get(k, "default") != "default" for k in _PRICE_FIELDS):
        return
    if _endpoint_is_local(cfg.base_url, getattr(cfg, "provider", "")):
        return
    try:
        from . import providers as providers_mod
        prices = providers_mod.default_prices(cfg.base_url, cfg.model)
    except Exception:
        return
    host = _hostname(cfg.base_url)
    for key, value in prices.items():
        setattr(cfg, key, float(value))
        cfg.sources[key] = (
            f"provider price table ({host or cfg.model}); "
            "set price_* explicitly to override")


def cost_blind_warning(cfg: Config) -> str:
    """A max_cost budget with no prices can never trigger: every call
    estimates $0. Name it instead of silently ignoring the budget. (Kept out
    of budget_warnings, which early-returns for hosted APIs -- exactly where
    cost budgets matter.)"""
    if float(getattr(cfg, "max_cost", 0) or 0) <= 0:
        return ""
    if (float(getattr(cfg, "price_input_per_mtok", 0) or 0)
            or float(getattr(cfg, "price_output_per_mtok", 0) or 0)):
        return ""
    return ("max_cost is set but price_input_per_mtok and "
            "price_output_per_mtok are both 0: spend estimates stay $0 and "
            "the budget can never trigger. Set the price_* fields (USD per "
            "million tokens) for this model, or drop --max-cost.")


def budget_warnings(cfg: Config) -> list[str]:
    """Check token/character budgets against `context_tokens`. Returns
    warnings (empty = fits); never raises."""
    w: list[str] = []
    # Hosted APIs have no local window: context_tokens is a budget there, so
    # the "cannot fit" warnings would only be noise.
    if is_hosted(cfg):
        return w
    usable = cfg.context_tokens - cfg.reserve_tokens
    if usable <= 0:
        w.append(f"reserve_tokens ({cfg.reserve_tokens}) leaves nothing of "
                 f"context_tokens ({cfg.context_tokens}) for prompts; lower "
                 f"reserve_tokens or raise context_tokens")
        return w
    if cfg.max_tokens_answer > cfg.context_tokens:
        w.append(f"max_tokens_answer ({cfg.max_tokens_answer}) exceeds "
                 f"context_tokens ({cfg.context_tokens}); the answer will be "
                 f"cut off by the server no matter what pedacito asks for")
    if cfg.max_tokens_step > usable:
        w.append(f"max_tokens_step ({cfg.max_tokens_step}) exceeds the usable "
                 f"window (context_tokens - reserve_tokens = {usable}); a "
                 f"gather step can never finish before the window runs out")
    # ~4 chars/token is the BUDGETING ratio the tier presets and auto_fit are
    # tuned with; fit checks on live prompts use the client's calibrated ratio
    # (llm.CHARS_PER_TOKEN = 3.6 until `--doctor` measures the real one).
    gathered_tok = cfg.max_gathered_chars // 4
    map_tok = cfg.flat_map_token_budget
    step_headroom = max(cfg.max_tokens_step, cfg.max_tokens_summary)
    if map_tok + gathered_tok + step_headroom > usable:
        w.append(f"flat_map_token_budget ({map_tok}) + gathered source "
                 f"(~{gathered_tok} tok from max_gathered_chars="
                 f"{cfg.max_gathered_chars}) + one step (~{step_headroom} tok) "
                 f"overflows the usable window ({usable} tok). Lower "
                 f"max_gathered_chars or flat_map_token_budget, or raise "
                 f"context_tokens if your server really has more room.")
    return w


def is_hosted(cfg: Config) -> bool:
    """True when the config targets a remote API rather than a local server.

    Signals: `tier = "hosted"`, a detected hosted server, `json_mode =
    "object"` (set only for hosted APIs), or a non-localhost base_url. auto_fit
    and llm.py leave hosted budgets unclamped because there is no hardware
    window to fit them to.
    """
    if cfg.active_tier == "hosted" or cfg._hosted_server:
        return True
    if cfg.json_mode == "object":
        return True
    return not _endpoint_is_local(cfg.base_url, getattr(cfg, "provider", ""))


_GIB = 1024 ** 3


def missing_hardware(cfg: Config) -> list[str]:
    """Mandatory hardware settings still unset; always empty for hosted APIs.

    A non-loopback LAN/Tailscale server runs on another machine, so the
    client's `vram_gb` does not describe the GPU serving the model: auto_fit
    already ignores it for those endpoints, and requiring it here would block
    every command on a profile that legitimately has none. An explicitly
    configured `context_tokens` likewise supplies the window auto_fit would
    otherwise derive from VRAM, so VRAM is not mandatory then either.
    """
    if is_hosted(cfg):
        return []
    host = _hostname(cfg.base_url)
    is_loopback = host in _LOCAL_HOSTS
    is_lan = (not is_loopback) and _endpoint_is_local(
        cfg.base_url, getattr(cfg, "provider", ""))
    if is_lan:
        return []
    if _is_explicit_limit(cfg.sources.get("context_tokens", "default")):
        return []
    return ["vram_gb"] if int(cfg.vram_gb or 0) <= 0 else []


def hardware_context_tokens(vram_gb: int, model_size_bytes: int,
                            k_cache_quant: str = "",
                            v_cache_quant: str = "",
                            kv_cache_bytes_per_token: int = 0) -> int:
    """Estimate how many context tokens fit in VRAM beside the model weights.

    System RAM is not counted (spilling is slow); 0.5 GB is kept for the
    driver/desktop. Cache bytes per token come from the shared
    `pedacito.kvcache` helper: an explicit `kv_cache_bytes_per_token`
    bypasses every heuristic, otherwise the model file size (see
    `KV_REFERENCE_TOKENS`) is scaled by the K/V quantization bits. Returns 0
    when the model does not fit; callers then keep the fallback budgets.
    """
    if model_size_bytes <= 0:
        return 0
    vram = max(0, int(vram_gb)) * _GIB
    free = vram - int(model_size_bytes) - (_GIB // 2)
    if free <= 0:
        return 0
    try:
        kv_per_token = kv_cache_mod.kv_bytes_per_token(
            kv_cache_bytes_per_token=kv_cache_bytes_per_token,
            model_size_bytes=model_size_bytes,
            k_cache_quant=k_cache_quant,
            v_cache_quant=v_cache_quant)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    if kv_per_token <= 0:
        return 0
    return int(free // kv_per_token)


def _is_explicit_limit(source: str) -> bool:
    """True when a budget came from a user choice (file/profile/env/CLI).

    Presets, defaults and earlier auto_fit/auto-detected values are fallbacks
    that hardware-derived budgets may replace.
    """
    if not source or source == "default" or "preset" in source:
        return False
    return not source.startswith(("auto-fit", "auto-detected"))


def auto_fit(cfg: Config, verbose: bool = True) -> list[str]:
    """Fit every token budget to the server's real context window.

    Built-in budgets assume a roomy window, while servers often default to a
    small one (LM Studio 8192, Ollama 4096). This shrinks budgets that do not
    fit and grows them when there is room:

      * reserve_tokens shrinks first so tiny windows keep usable space;
      * max_tokens_answer / build are clamped to what the window can hold;
      * max_gathered_chars and flat_map_token_budget split the rest so map +
        source + one step fit in (context - reserve);
      * request_max_tokens_cap clamps every max_tokens we send.

    With cfg.auto_detect_context on and no explicit context_tokens, the live
    server is probed (LM Studio native API, Lemonade /v1/models, Ollama
    /api/show) and its configured length is used; probe failures are silent.

    For local servers, `vram_gb` and the model file size feed a KV-cache
    estimate. A server-reported or user-set context length is authoritative
    (the estimate only warns when it is lower); otherwise the estimate caps the
    fallback window. Tier/default budgets are kept when the whole set fits,
    else VRAM-derived ones are used; explicit user values override both.

    Returns notes about what changed (empty = nothing). Raises ConfigError if
    `vram_gb` is missing for a local server.
    """
    notes: list[str] = []

    # max_output_tokens is a hard provider cap, honoured even with auto_fit
    # off. An auto-detected cap (a guess) must not rewrite explicit user
    # budgets; one the user set themselves does.
    mot0 = int(cfg.max_output_tokens or 0)
    mot_explicit = _is_explicit_limit(
        cfg.sources.get("max_output_tokens", "default"))
    if mot0 > 0:
        for key in ("max_tokens_answer", "max_tokens_build",
                    "max_tokens_plan", "max_tokens_step"):
            v = getattr(cfg, key)
            if v <= mot0:
                continue
            if _is_explicit_limit(cfg.sources.get(key, "default")) \
                    and not mot_explicit:
                continue
            setattr(cfg, key, mot0)
            cfg.sources[key] = f"max_output_tokens ({mot0:,})"
            notes.append(f"{key}: {v:,} -> {mot0:,}")

    if not cfg.auto_fit:
        if mot0 > 0 and verbose and notes:
            print("[config] clamped to max_output_tokens: "
                  + "; ".join(notes), file=sys.stderr)
        return notes

    # Hosted APIs have no local window: context_tokens is a declared budget,
    # so hosted runs only ever grow budgets; shrinking is reserved for
    # servers we can probe.
    hosted = is_hosted(cfg)

    ctx = cfg.context_tokens
    origin = cfg.sources.get("context_tokens", "default")
    if not hosted:
        missing = missing_hardware(cfg)
        if missing:
            raise ConfigError(
                "auto-fit needs vram_gb for local model servers; missing: "
                + ", ".join(missing) + ".\n"
                "Set it in whole gigabytes of VRAM on the machine running "
                "the model, or run `pedacito config --setup`.")
        info: dict = {}
        # A pre-set size saves a round trip and works without a live server.
        preset_size = int(cfg.model_size_bytes or 0)
        need_probe = preset_size <= 0 or (
            cfg.auto_detect_context and origin == "default")
        if need_probe:
            try:
                from .llm import LLMClient
                info = LLMClient(cfg).model_info() or {}
            except Exception:
                info = {}
        try:
            model_bytes = int(info.get("size_bytes") or 0)
        except (TypeError, ValueError):
            model_bytes = 0
        if model_bytes <= 0:
            model_bytes = preset_size
        cfg.model_size_bytes = model_bytes
        if model_bytes > 0:
            cfg.sources.setdefault("model_size_bytes",
                                   "auto-detected from server")
        # Only the configured/loaded length is safe to fit to, not the
        # model's advertised maximum (max_context_length).
        detected = info.get("context_length")
        host = _hostname(cfg.base_url)
        is_loopback = host in _LOCAL_HOSTS
        is_lan = (not is_loopback) and _endpoint_is_local(
            cfg.base_url, cfg.provider)
        vram_src = cfg.sources.get("vram_gb", "default")
        vram_on_profile = (
            ("profile " in vram_src and "explicit" in vram_src)
            or vram_src.startswith(("--", "env ")))
        # When talking to a LAN server (e.g. an 8 GB laptop targeting a 24 GB
        # homelab box), `[universal] vram_gb` describes the CLIENT, not the
        # server. Unless the profile itself pinned `vram_gb`, trust the LAN
        # server's own reported context window instead of clamping with the
        # client's VRAM.
        use_vram_estimate = not (is_lan and not vram_on_profile)
        hw_ctx = (hardware_context_tokens(
                      cfg.vram_gb, model_bytes,
                      cfg.k_cache_quant, cfg.v_cache_quant,
                      int(cfg.kv_cache_bytes_per_token or 0))
                  if (model_bytes > 0 and use_vram_estimate) else 0)
        user_ctx = _is_explicit_limit(origin)
        server_ctx = None
        if detected and cfg.auto_detect_context and not user_ctx:
            server_ctx = detected
            if detected != ctx:
                notes.append(f"context: server reports {detected:,} tokens "
                             f"(config fallback was {ctx:,}); using it")
                ctx = detected
                cfg.context_tokens = ctx
                cfg.sources["context_tokens"] = "auto-detected from server"

        # The VRAM estimate caps the window only when neither the server nor
        # the user supplied a length: it is a heuristic that can be off 2-4x
        # (GQA, cache quantization), so a configured length below it only
        # produces a speed warning.
        if model_bytes > 0 and use_vram_estimate:
            size_gb = model_bytes / _GIB
            mem = f"{cfg.vram_gb} GB VRAM"
            kv_hint = ""
            if cfg.kv_cache_bytes_per_token:
                kv_hint = (f"; KV cache assumed "
                           f"{int(cfg.kv_cache_bytes_per_token) / 1024:.0f} "
                           f"KiB/token")
            elif cfg.k_cache_quant or cfg.v_cache_quant:
                kv_hint = (f"; KV cache K={cfg.k_cache_quant or 'f16'}, "
                           f"V={cfg.v_cache_quant or 'f16'}")
            if hw_ctx <= 0:
                if is_loopback and not vram_on_profile:
                    try:
                        from . import servers as servers_mod
                        hw_mem = servers_mod.get_hardware_memory()
                        cards = (hw_mem.get("vram") or {}).get("cards") or []
                        gpu_gb = max(
                            (float(c.get("total_gb") or 0) for c in cards),
                            default=float((hw_mem.get("vram") or {}).get(
                                "total_gb") or 0))
                        gpu_whole = int(round(gpu_gb))
                        if gpu_whole > int(cfg.vram_gb or 0):
                            print(
                                f"[config warning] vram_gb is {cfg.vram_gb}, "
                                f"but this machine's GPU reports {gpu_whole} "
                                f"GB VRAM -- set vram_gb = {gpu_whole} in "
                                "config.toml so auto-fit does not under-size "
                                "context and reply budgets.",
                                file=sys.stderr)
                    except Exception:
                        pass
                # No VRAM headroom: the fallback window is a guess, not a
                # measurement. When the server reports a real window, clamp
                # to it (BUG-209) -- deriving 200k-char source budgets from a
                # 262k fallback the hardware cannot hold produces oversized
                # prompts. Budgets below are derived from the clamped value.
                try:
                    det = int(detected) if detected else 0
                except (TypeError, ValueError):
                    det = 0
                if 0 < det < ctx:
                    notes.append(
                        f"memory: model is {size_gb:.1f} GB and {mem} leaves "
                        f"no room after the 0.5 GB system reserve; clamping "
                        f"the fallback window {ctx:,} -> {det:,} (server-"
                        f"reported) so the budgets stay honest{kv_hint}")
                    ctx = det
                    cfg.context_tokens = ctx
                    cfg.sources["context_tokens"] = (
                        "auto-fit (no VRAM headroom; server window)")
                else:
                    notes.append(
                        f"memory: model is {size_gb:.1f} GB and {mem} leaves no "
                        f"room after the 0.5 GB system reserve; keeping the "
                        f"configured/fallback window ({ctx:,} tokens){kv_hint}")
            else:
                notes.append(
                    f"memory: model {size_gb:.1f} GB on {mem} leaves about "
                    f"{hw_ctx:,} context tokens (0.5 GB kept for the "
                    f"system{kv_hint})")
                if user_ctx:
                    new_ctx = ctx
                    if hw_ctx < ctx:
                        notes.append(
                            f"warning: configured context is {ctx:,} tokens "
                            f"but the VRAM estimate only fits about "
                            f"{hw_ctx:,} -- the KV cache will spill to system "
                            f"RAM and tokens/sec will drop; lower the "
                            f"configured context or set k_cache_quant/"
                            f"v_cache_quant to match the server")
                    else:
                        notes.append(
                            f"context: keeping configured {ctx:,} (fits the "
                            f"VRAM estimate)")
                elif server_ctx:
                    new_ctx = server_ctx
                    if hw_ctx < server_ctx:
                        notes.append(
                            f"warning: server is configured for {server_ctx:,} "
                            f"tokens but the VRAM estimate only fits about "
                            f"{hw_ctx:,} -- the KV cache will spill to system "
                            f"RAM and tokens/sec will drop; lower the server's "
                            f"context length (LM Studio 'Context length' / "
                            f"Ollama num_ctx / Lemonade model settings), or "
                            f"set k_cache_quant/v_cache_quant to match the "
                            f"server")
                    else:
                        notes.append(
                            f"context: keeping {ctx:,} (fits the VRAM estimate)")
                else:
                    new_ctx = hw_ctx
                    if new_ctx < ctx:
                        notes.append(
                            f"context: VRAM estimate {new_ctx:,} < fallback "
                            f"{ctx:,}; using {new_ctx:,} so the KV cache stays in "
                            f"VRAM")
                    elif new_ctx > ctx:
                        notes.append(
                            f"context: VRAM estimate {new_ctx:,} > fallback "
                            f"{ctx:,}; using {new_ctx:,}")
                    else:
                        notes.append(
                            f"context: keeping {ctx:,} (fits the VRAM estimate)")
                if new_ctx != ctx:
                    ctx = new_ctx
                    cfg.context_tokens = ctx
                    cfg.sources["context_tokens"] = (
                        f"auto-fit (VRAM: {mem}, model {size_gb:.1f} GB)")
        elif model_bytes <= 0:
            notes.append(
                "memory: server did not report the model file size; using "
                "the server/fallback window without a VRAM estimate")

    def setv(key: str, value):
        cur = getattr(cfg, key)
        if cur == value:
            return
        src = cfg.sources.get(key, "default")
        # Explicit user values are only clamped when bigger than the window.
        if _is_explicit_limit(src) and value < cur:
            hard_max = max(1, ctx - 1)
            if cur <= hard_max:
                return          # user set it and it still fits -- leave it
        # Hosted runs are grow-only.
        if hosted and value < cur:
            return
        setattr(cfg, key, value)
        cfg.sources[key] = f"auto-fit (window {ctx:,} tok)"
        notes.append(f"{key}: {cur:,} -> {value:,}")

    # Reserve: needs at least ~512 tokens of reply room; ideally >= answer.
    reserve = min(cfg.reserve_tokens, max(512, ctx // 4))
    setv("reserve_tokens", reserve)
    usable = max(ctx - cfg.reserve_tokens, ctx // 2)

    # Per-request output caps must fit inside the window itself.
    cap = max(256, min(cfg.request_max_tokens_cap, usable))
    setv("request_max_tokens_cap", cap)

    mot = int(cfg.max_output_tokens or 0)

    # Hardware-derived budgets: tier/default values are floors while the whole
    # set fits the window, else the calculated allocation wins. Explicit user
    # values override both, subject to the window's physical cap.
    if not hosted and model_bytes > 0:
        # The VRAM estimate only caps the window when neither the server nor
        # the user supplied one.
        if server_ctx or user_ctx:
            calc_ctx = ctx
        else:
            calc_ctx = min(hw_ctx, ctx) if hw_ctx > 0 else 0
        calc_reserve = min(cfg.reserve_tokens, max(512, calc_ctx // 4))
        calc_usable = max(calc_ctx - calc_reserve, calc_ctx // 2)
        calc_step = max(512, min(4096, calc_usable // 8))
        calc_summary = max(160, min(400, calc_step // 4))
        calc_answer = max(1500, min(24000, calc_usable * 7 // 20))
        calc_build = max(4000, min(32000, calc_usable * 6 // 10))
        calc_plan = max(1200, min(8000, calc_usable // 6))
        if mot > 0:
            calc_step = min(calc_step, mot)
            calc_answer = min(calc_answer, mot)
            calc_build = min(calc_build, mot)
            calc_plan = min(calc_plan, mot)

        def want(key: str, calculated: int) -> int:
            """max(tier/default, calculated); explicit user values win."""
            cur = getattr(cfg, key)
            if _is_explicit_limit(cfg.sources.get(key, "default")):
                return cur
            return max(cur, calculated)

        # Calculated map/source budgets for the VRAM window.
        calc_prompt_room = max(calc_usable - calc_answer, 256)
        calc_map = max(1500, min(12000, calc_prompt_room // 3))
        calc_map = min(calc_map, max(256, calc_prompt_room - 256))
        calc_gathered = max(calc_prompt_room - calc_map, 256) * 4

        want_step = want("max_tokens_step", calc_step)
        want_summary = want("max_tokens_summary", calc_summary)
        want_answer = want("max_tokens_answer", calc_answer)
        want_build = want("max_tokens_build", calc_build)
        want_plan = want("max_tokens_plan", calc_plan)
        want_map = want("flat_map_token_budget", calc_map)
        want_gathered = want("max_gathered_chars", calc_gathered)

        # Tier/default floors are only safe if the answer prompt fits.
        floors_fit = (want_answer + want_map + want_gathered // 4 <= usable
                      and want_step <= max(128, usable // 2))
        if not floors_fit:
            def or_calculated(key: str, calculated: int) -> int:
                cur = getattr(cfg, key)
                if _is_explicit_limit(cfg.sources.get(key, "default")):
                    return cur
                return calculated
            want_answer = or_calculated("max_tokens_answer", calc_answer)
            want_build = or_calculated("max_tokens_build", calc_build)
            want_plan = or_calculated("max_tokens_plan", calc_plan)
            want_map = or_calculated("flat_map_token_budget", calc_map)
            want_gathered = or_calculated("max_gathered_chars", calc_gathered)
            notes.append(
                "budgets: tier/default floors do not all fit the VRAM "
                "window; using the calculated allocation")

        step_v = min(want_step, max(128, usable // 2))
        summary_v = min(want_summary, max(64, step_v // 3))
        answer_v = min(want_answer, cap, max(256, usable - 256))
        build_v = min(want_build, cap, max(256, usable - 256))
        plan_v = min(want_plan, cap, max(256, usable - 256))

        # Leave room for map + gathered source in the answer prompt.
        prompt_room = max(usable - answer_v, 256)
        map_v = min(want_map, max(256, prompt_room - 256))
        gathered_cap = max(1024, (prompt_room - map_v) * 4)
        gathered_v = min(want_gathered, gathered_cap, 200000)

        targets = (
            ("max_tokens_step", step_v),
            ("max_tokens_summary", summary_v),
            ("max_tokens_answer", answer_v),
            ("max_tokens_build", build_v),
            ("max_tokens_plan", plan_v),
            ("flat_map_token_budget", map_v),
            ("max_gathered_chars", gathered_v),
        )
        changed = False
        for key, value in targets:
            cur = getattr(cfg, key)
            if cur == value:
                continue
            setattr(cfg, key, value)
            cfg.sources[key] = (
                f"auto-fit (hardware budget, window {ctx:,} tok)")
            notes.append(f"{key}: {cur:,} -> {value:,} (hardware)")
            changed = True
        if changed and floors_fit:
            notes.append(
                "tier/default budgets were used as floors; hardware raised "
                "them where it had room, and explicit user values won")
    else:
        # No model size or a hosted API: keep tier/default values and only
        # clamp what cannot fit (setv never shrinks hosted budgets).
        step_ceiling = max(128, usable // 2)
        if cfg.max_tokens_step > step_ceiling:
            setv("max_tokens_step", step_ceiling)
        summary_ceiling = max(64, min(cfg.max_tokens_summary,
                                      step_ceiling // 3))
        if cfg.max_tokens_summary != summary_ceiling:
            setv("max_tokens_summary", summary_ceiling)

        # Answer/build budgets: never ask for more than fits after the prompt.
        setv("max_tokens_answer", min(cfg.max_tokens_answer, cap,
                                      usable - 256))
        setv("max_tokens_build", min(cfg.max_tokens_build, cap, usable - 256))
        setv("max_tokens_plan", min(cfg.max_tokens_plan, cap, usable - 256))

        # Provider per-message output ceiling: clamp reply budgets to it
        # (setv leaves explicit budgets alone unless the cap is user-set).
        if mot > 0:
            for key in ("max_tokens_answer", "max_tokens_build",
                        "max_tokens_plan", "max_tokens_step"):
                v = getattr(cfg, key)
                if v > mot:
                    before = v
                    setv(key, mot)
                    if getattr(cfg, key) != before:
                        cfg.sources[key] = (
                            f"auto-fit (max_output_tokens {mot:,})")

        # Map + gathered source share the rest of the window. 4 chars/token.
        left = max(usable - max(cfg.max_tokens_step, cfg.max_tokens_summary),
                   512)
        map_tok = min(cfg.flat_map_token_budget, max(400, left // 3))
        setv("flat_map_token_budget", map_tok)
        gathered_tok = max(left - map_tok, 256)
        setv("max_gathered_chars", min(cfg.max_gathered_chars,
                                       gathered_tok * 4))

    if not hosted:
        # Final pass: every reply budget must leave room for the prompt
        # (llama.cpp 400s when prompt + max_tokens > n_ctx; Ollama truncates).
        hard_cap = max(128, ctx - 512)
        for key in ("max_tokens_step", "max_tokens_summary", "max_tokens_answer",
                    "max_tokens_build", "max_tokens_plan"):
            v = getattr(cfg, key)
            if v > hard_cap:
                setv(key, hard_cap)

    if notes and verbose:
        print("[auto-fit] " + "; ".join(notes), file=sys.stderr)
    return notes


def _parse_env(name: str, raw: str):
    """Convert a raw PEDACITO_<NAME> environment string to the field's type."""
    target = _FIELDS[name].type
    if isinstance(target, str):
        target = {"str": str, "float": float, "int": int, "bool": bool}.get(target, str)
    if name == "json_mode":
        norm = _JSON_MODE_ALIASES.get(raw.strip().lower())
        if norm is None:
            raise ConfigError(
                f"PEDACITO_JSON_MODE={raw!r} must be 'schema' or 'object'"
                "  ('json_object' / 'json' mean 'object')")
        return norm
    if name == "edit_style":
        text = raw.strip().lower()
        if text in _NONE_WORDS:
            return None
        if text not in ("quote", "anchor"):
            raise ConfigError(f"PEDACITO_EDIT_STYLE={raw!r} must be 'quote' "
                              "or 'anchor' (or 'auto')")
        return text
    if name in _OPTIONAL_TYPES:
        text = raw.strip().lower()
        if text in _NONE_WORDS:
            return None
        if _OPTIONAL_TYPES[name] is bool:
            return text in ("1", "true", "yes", "on")
        try:
            return _coerce(name, float(text))
        except ValueError as e:
            raise ConfigError(f"PEDACITO_{name.upper()}={raw!r} is not a valid "
                              "number (or 'auto')") from e
    if name == "mcp_servers":
        # PEDACITO_MCP_SERVERS: a JSON object of named server tables, or the
        # legacy comma-separated list of stdio command strings.
        text = raw.strip()
        if text.startswith("{"):
            try:
                obj = json.loads(text)
            except ValueError as e:
                raise ConfigError(
                    f"PEDACITO_MCP_SERVERS={raw!r} is not valid JSON: {e}") from e
            if not isinstance(obj, dict):
                raise ConfigError(
                    f"PEDACITO_MCP_SERVERS={raw!r} must be a JSON object of "
                    'named server tables, e.g. \'{"docs": {"command": '
                    '"python", "args": ["server.py"]}}\'')
            return obj
        return tuple(x.strip() for x in raw.split(",") if x.strip())
    if name == "specialties":
        return _coerce(name, raw.split(","))
    if name in _TUPLE_FIELDS:
        return tuple(x.strip() for x in raw.split(",") if x.strip())
    if name in ("k_cache_quant", "v_cache_quant"):
        return _normalise_kv_quant(raw)
    if name in ("model_arch", "model_quant"):
        return _coerce(name, raw)
    if name in _ENUM_FIELDS:
        return _coerce(name, raw)
    if name in _TABLE_FIELDS:
        name_ = name
        try:
            obj = json.loads(raw)
        except ValueError as e:
            raise ConfigError(
                f"PEDACITO_{name_.upper()}={raw!r} is not valid JSON: {e}") from e
        if not isinstance(obj, dict):
            raise ConfigError(
                f"PEDACITO_{name_.upper()}={raw!r} must be a JSON object, "
                f'e.g. \'{{"top_k": 40}}\'')
        return obj
    if target is bool:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    try:
        value = target(raw) if target in (int, float) else raw
    except ValueError as e:
        raise ConfigError(f"PEDACITO_{name.upper()}={raw!r} is not a valid {target.__name__}") from e
    if name == "vram_gb" and value <= 0:
        raise ConfigError(
            f"PEDACITO_{name.upper()}={raw!r} must be a positive whole "
            f"number of gigabytes")
    if name == "idle_compact_seconds" and value < 0:
        raise ConfigError(
            f"PEDACITO_{name.upper()}={raw!r} must be a non-negative whole "
            f"number of seconds (0 = disabled)")
    return value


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


def _guess_tier(name: str, body: dict) -> str | None:
    """Infer which PRESETS tier a profile is for, from its model/base_url."""
    hay = " ".join([name.lower(),
                    str(body.get("model", "")).lower(),
                    str(body.get("base_url", "")).lower()])
    # A hosted tier only applies to a REMOTE endpoint. Matching the model or
    # profile name alone mislabels local GGUFs (e.g. a DeepSeek-Coder build
    # served from 127.0.0.1) as hosted, which then drops them from every
    # local-only pool. An explicit local base_url decides; with no base_url
    # the name heuristic still stands (the config's fallback may be remote).
    base = str(body.get("base_url", "") or "")
    remote = not base or not _endpoint_is_local(base)
    if is_local_moe(model=body.get("model"), provider=body.get("provider"),
                    profile=name, base_url=base):
        return "local-moe"
    if remote and any(h in hay for h in ("deepseek", "openai", "anthropic",
                                         "api.", "moonshot", "x.ai", "groq",
                                         "together", "mistral.ai", "hosted")):
        return "hosted"
    m = re.search(r"(?<![\d.])(\d{1,3})\s*b(?![\d.])", hay)
    if m:
        size = int(m.group(1))
        if size <= 4:
            return "tiny"
        if size <= 10:
            return "small"
        if size <= 20:
            return "medium"
        return "large"
    return None


# Real self-host ranges: RFC 1918 plus RFC 6598 carrier-grade NAT (a homelab
# behind a CGNAT gateway -- or a Tailscale 100.x address -- is still the user's
# box), and IPv6 unique-local addresses. Deliberately NOT `addr.is_private`:
# Python 3.11.4+ reports `is_private == False` for 100.64.0.0/10, yet still
# flags the IANA documentation carve-outs (192.0.2.0/24, 198.51.100.0/24,
# 203.0.113.0/24) that route nowhere a user self-hosts.
_LAN_V4_NETS = tuple(ipaddress.ip_network(n) for n in
                     ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                      "100.64.0.0/10"))
_LAN_V6_NETS = (ipaddress.ip_network("fc00::/7"),)

# Runtime/provider labels that name a self-hosted server, whatever the URL says
# (a tunneled box still runs on the user's hardware). Matched case-insensitively
# as exact spellings (after normalising separators), so "my-ollama-proxy" does
# not become local merely because it resembles a runtime name.
_LOCAL_PROVIDER_LABELS = ("local", "llamacpp", "llama.cpp", "lemonade",
                          "lemond", "vllm", "lmstudio", "ollama",
                          "strata", "avalon")
_LOCAL_PROVIDER_COMPACT = frozenset(
    re.sub(r"[\s_.-]+", "", label.lower())
    for label in _LOCAL_PROVIDER_LABELS + ("local-moe", "mlx-lm", "sglang",
                                           "tabbyapi", "koboldcpp", "localai"))


def _endpoint_is_local(base_url: str, provider: str = "") -> bool:
    """True for a loopback/private-LAN/CGNAT/mDNS endpoint (the places a user
    self-hosts a model server), or for an explicit local provider label. The
    ONE canonical predicate every call site delegates to, so the tier
    heuristic, the acceleration/sampling keys, and hosted detection all agree.

    IPv4 recognises loopback, link-local, RFC 1918 (10/8, 172.16/12,
    192.168/16) and RFC 6598 CGNAT/Tailscale (100.64.0.0/10). It does NOT rely
    on `addr.is_private`, which in Python 3.11.4+ drops 100.64.0.0/10
    (`is_private == False`) yet still flags the IANA documentation carve-outs.
    IPv6 recognises loopback, link-local and ULA (fc00::/7).
    """
    host = _hostname(base_url)
    if host in _LOCAL_HOSTS or host.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None:
        if addr.is_loopback or addr.is_link_local:
            return True
        nets = _LAN_V4_NETS if addr.version == 4 else _LAN_V6_NETS
        if any(addr in net for net in nets):
            return True
    name = str(provider or "").strip().lower()
    if not name:
        return False
    try:
        from . import providers as providers_mod
        if providers_mod.is_local_runtime_label(name):
            return True
    except Exception:
        pass
    # Exact legacy spellings only: a label that merely contains a runtime name
    # ("my-ollama-proxy") must not make an arbitrary remote endpoint local.
    compact = re.sub(r"[\s_.-]+", "", name)
    return compact in _LOCAL_PROVIDER_COMPACT


# --- model capability profiles ------------------------------------------------
# Three execution classes, each with its own transport and budget rules:
#
#   local-dense  a conventional local model (<35B): one GPU queue, modest
#                output budgets, a short timeout.
#   local-moe    a tiered MoE server (Strata, Avalon, or a model whose id says
#                so): frontier reasoning on local hardware. It gets a generous
#                output budget (reasoning must not be cut mid-thought), native
#                sampling, reasoning_effort when configured, exactly one
#                concurrent stream, and a long timeout for weight loading and
#                a slow 30k-token prefill.
#   hosted       a remote API: the provider's own sampling, budgets and
#                reasoning controls.
EXECUTION_PROFILES = ("local-dense", "local-moe", "hosted")
LOCAL_MOE_PROVIDERS = ("strata", "avalon", "local-moe", "local_moe",
                       "localmoe", "tiered-moe")
LOCAL_MOE_TIMEOUT = 600.0
LOCAL_MOE_MAX_TOKENS = 8192
LOCAL_MOE_MAX_TOKENS_COMPLEX = 16384

# Model-id patterns for MoE servers whose runtime label is not configured.
# Spelled loosely so separators and vendor prefixes do not matter:
# qwen3.8-flash, Qwen3_8_Flash, deepseek-v4.1-flash, qwen3-35b-a3b, *moe*.
_LOCAL_MOE_PATTERNS = (
    re.compile(r"qwen[\s._-]*3[\s._-]*8[\s._-]*flash", re.IGNORECASE),
    re.compile(r"deepseek[\s._-]*v?[\s._-]*4(?:[\s._-]*1)?[\s._-]*flash",
               re.IGNORECASE),
    re.compile(r"qwen[\s._-]*(?:3[\s._-]*)?35[\s._-]*b[\s._-]*a[\s._-]*3"
               r"[\s._-]*b", re.IGNORECASE),
    re.compile(r"(?:^|[\s/_.-])moe(?:$|[\s/_.-])", re.IGNORECASE),
)


def _cfg_get(cfg, key: str, default=""):
    """Read one value from a Config, a profile body, or a SimpleNamespace."""
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        return cfg.get(key, default)
    return getattr(cfg, key, default)


def _local_moe_texts(cfg=None, model=None, provider=None, base_url=None,
                     profile=None) -> tuple[str, str, str, str]:
    """The four haystacks the classifier uses, from keyword args first, then
    from the config object (a Config, a profile body, or a namespace)."""
    if cfg is not None:
        model = model if model is not None else _cfg_get(cfg, "model", "")
        provider = (provider if provider is not None
                    else _cfg_get(cfg, "provider", "")
                    or _cfg_get(cfg, "server_type", ""))
        base_url = (base_url if base_url is not None
                    else _cfg_get(cfg, "base_url", ""))
        profile = (profile if profile is not None
                   else _cfg_get(cfg, "active_profile", "")
                   or _cfg_get(cfg, "profile", ""))
        # A hand-built Config may carry only [profiles.NAME] values; read the
        # active profile's body when the top-level fields are still defaults.
        profiles = _cfg_get(cfg, "profiles", {}) or {}
        body = profiles.get(profile) if isinstance(profiles, dict) else None
        if isinstance(body, dict):
            model = model or body.get("model", "")
            provider = provider or body.get("provider", "") \
                or body.get("server_type", "")
            base_url = base_url or body.get("base_url", "")
    elif isinstance(model, str) and model.lower().startswith(("http://",
                                                             "https://")):
        # is_local_moe("http://127.0.0.1:8000/v1") from a one-string call.
        base_url, model = model, ""
    return (str(model or ""), str(provider or ""), str(base_url or ""),
            str(profile or ""))


def is_local_moe(cfg=None, model=None, provider=None, base_url=None,
                 profile=None) -> bool:
    """True when this model/provider belongs to the `local-moe` class.

    Auto-detection, either signal is enough:
      * the runtime/provider label (or profile name) is strata, avalon or
        local-moe; or
      * a LOCAL endpoint's model id matches a tiered-MoE pattern
        (qwen3.8-flash, deepseek-v4.1-flash, qwen35b-a3b, *moe*).

    A remote endpoint is only local-moe when its provider explicitly says so;
    otherwise it stays hosted even if the model id looks like a MoE."""
    model_s, provider_s, base_s, profile_s = _local_moe_texts(
        cfg, model, provider, base_url, profile)
    label = " ".join((provider_s, profile_s)).strip().lower()
    label = re.sub(r"[\s_]+", "-", label)
    if any(word in label for word in LOCAL_MOE_PROVIDERS):
        return True
    local = True
    if base_s:
        local = _endpoint_is_local(base_s)
    if not local:
        return False
    return any(p.search(model_s) for p in _LOCAL_MOE_PATTERNS)


# Sparse-MoE model-id markers beyond the tiered local-moe server patterns:
# the A3B/A4B/A2B "active params" spellings (qwen3-30b-a3b), Mixtral's
# `mixtral`/`8x7b`, and the generic `moe` token. Used by the execution-direct
# prompting helper (`is_sparse_moe`) so a sparse expert model gets strictly
# direct, execution-focused prompts instead of verbose planning boilerplate.
_SPARSE_MOE_PATTERNS = (
    re.compile(r"a\d+b", re.IGNORECASE),           # a3b, a4b, a2b
    re.compile(r"\bmixtral\b", re.IGNORECASE),
    re.compile(r"\d+x\d+b", re.IGNORECASE),        # 8x7b, 8x22b
    re.compile(r"(?:^|[\s/_.-])moe(?:$|[\s/_.-])", re.IGNORECASE),
)


def is_sparse_moe(cfg=None, model=None, provider=None, base_url=None,
                  profile=None) -> bool:
    """True for a sparse Mixture-of-Experts model: a tiered local-moe server
    (`is_local_moe`), or a model id that names sparse experts (a3b/a4b/a2b,
    mixtral, NxMb, moe). Sparse-MoE profiles keep prompts strictly direct and
    execution-focused and skip `plan_threshold` pre-splits unless a task is
    truly multi-module."""
    if is_local_moe(cfg, model, provider, base_url, profile):
        return True
    model_s, _provider_s, _base_s, _profile_s = _local_moe_texts(
        cfg, model, provider, base_url, profile)
    return any(p.search(model_s) for p in _SPARSE_MOE_PATTERNS)


def capability_profile(cfg=None, model=None, provider=None, base_url=None,
                       profile=None) -> str:
    """Classify a model/provider as "local-moe", "local-dense" or "hosted".

    Hosted-ness is decided by the endpoint (the same rule as `is_hosted`),
    except an explicit strata/avalon/local-moe provider, which is always a
    local-MoE runtime."""
    if is_local_moe(cfg, model, provider, base_url, profile):
        return "local-moe"
    from types import SimpleNamespace
    probe = cfg if cfg is not None else SimpleNamespace(
        model=model or "", provider=provider or "", base_url=base_url or "",
        active_profile=profile or "", active_tier="", _hosted_server=False,
        json_mode="schema")
    try:
        return "hosted" if is_hosted(probe) else "local-dense"
    except Exception:
        return "local-moe" if is_local_moe(probe) else "local-dense"


# Readable aliases: callers name the same idea a capability profile, an
# execution profile, or a model class.
model_profile = capability_profile
execution_profile = capability_profile
classify_model = capability_profile
detect_local_moe = is_local_moe
local_moe = is_local_moe


def resolve_execution_mode(cfg) -> str:
    """The execution engine a config actually runs: "two_phase" or
    "interleaved". Explicit modes pass through unchanged; "auto" picks
    interleaved for hosted APIs, local-MoE servers and calibrated large
    local models whose card chose native tool calls, and two_phase for
    tiny/small/medium local models and anything uncalibrated or
    unclassifiable (the safe default)."""
    mode = str(getattr(cfg, "execution_mode", "two_phase")
               or "two_phase").strip().lower()
    if mode in ("two_phase", "interleaved"):
        return mode
    if mode != "auto":
        return "two_phase"
    try:
        if is_hosted(cfg) or is_local_moe(cfg):
            return "interleaved"
    except Exception:
        return "two_phase"
    tier = str(getattr(cfg, "active_tier", "") or "")
    if not tier:
        name = str(getattr(cfg, "active_profile", "") or "")
        profiles = getattr(cfg, "profiles", None) or {}
        body = dict(profiles.get(name) or {}) if isinstance(profiles, dict) else {}
        body.setdefault("model", getattr(cfg, "model", "") or "")
        body.setdefault("base_url", getattr(cfg, "base_url", "") or "")
        body.setdefault("provider", getattr(cfg, "provider", "") or "")
        tier = _guess_tier(name, body) or ""
    if tier != "large":
        return "two_phase"
    # A large local model only interleaves when calibration says its native
    # tool-call channel works; an uncalibrated one stays on two_phase.
    card = getattr(cfg, "_card", None)
    if not isinstance(card, dict):
        try:
            from . import modelcard
            card = modelcard.load(cfg)
        except Exception:
            card = None
    if not isinstance(card, dict) or card.get("_needs_recalibrate"):
        return "two_phase"
    choices = card.get("choices") or {}
    if choices.get("tool_mode") != "native":
        return "two_phase"
    measured = card.get("measured") or {}
    native = measured.get("tool_choice_native")
    try:
        if native is not None and float(native) < 0.85:
            return "two_phase"
    except (TypeError, ValueError):
        return "two_phase"
    return "interleaved"


def local_moe_output_budget(complex_plan: bool = False) -> int:
    """The default output budget for a local-MoE reply: 8192 tokens so a
    reasoning block is never cut mid-thought, 16384 for a complex/auto plan."""
    return LOCAL_MOE_MAX_TOKENS_COMPLEX if complex_plan else LOCAL_MOE_MAX_TOKENS


def apply_local_moe_defaults(cfg) -> bool:
    """Apply the `local-moe` execution defaults to `cfg` in place.

    Only raises budgets, never lowers one the user (or a tier preset) set:
      * max_tokens_step/answer >= 8192; plan/build >= 16384;
      * timeout >= 600 s (weight loading + a slow 30k-token prefill);
      * max_concurrency pinned to 1.

    Idempotent for one model/server pair, and re-applied when a role profile
    switches to a different model. Returns True when the config is local-moe.
    """
    if not is_local_moe(cfg):
        return False
    key = (_cfg_get(cfg, "model", ""), _cfg_get(cfg, "provider", ""),
           _cfg_get(cfg, "base_url", ""))
    if _cfg_get(cfg, "_local_moe_applied", None) == key:
        # A role/client reuses this object: still enforce the hardware rule.
        try:
            cfg.max_concurrency = 1
        except Exception:
            pass
        return True
    sources = getattr(cfg, "sources", None)
    if not isinstance(sources, dict):
        sources = {}
        try:
            cfg.sources = sources
        except Exception:
            sources = None

    def raise_to(name: str, value):
        current = getattr(cfg, name, 0) or 0
        if current < value:
            setattr(cfg, name, value)
            if sources is not None:
                sources[name] = "local-moe default"

    raise_to("max_tokens_step", LOCAL_MOE_MAX_TOKENS)
    raise_to("max_tokens_answer", LOCAL_MOE_MAX_TOKENS)
    raise_to("max_tokens_plan", LOCAL_MOE_MAX_TOKENS_COMPLEX)
    raise_to("max_tokens_build", LOCAL_MOE_MAX_TOKENS_COMPLEX)
    try:
        if float(getattr(cfg, "timeout", 0) or 0) < LOCAL_MOE_TIMEOUT:
            cfg.timeout = LOCAL_MOE_TIMEOUT
            if sources is not None:
                sources["timeout"] = "local-moe default"
    except (TypeError, ValueError):
        pass
    try:
        cfg.max_concurrency = 1
        if sources is not None:
            sources["max_concurrency"] = "local-moe (single stream)"
    except Exception:
        pass
    try:
        cfg._local_moe_applied = key
    except Exception:
        pass
    return True


def effective_tier(cfg) -> str:
    """The tier a run actually uses: the active profile's preset tier (or a
    top-level `tier`), falling back to the raw `tier` field. Empty when none."""
    return str(getattr(cfg, "active_tier", "") or getattr(cfg, "tier", "") or "")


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
       only for a LOCAL endpoint whose effective tier is tiny/small/medium,
       the models that most need a staged batch and cannot hold a huge
       multi-file patch in one reply. Larger and hosted models keep legacy.

    ``cfg.sources`` is populated by :func:`load`; a hand-built ``Config()``
    leaves it empty, which reads as "default" (the field was never explicitly
    set).
    """
    value = bool(getattr(cfg, "atomic_edits", False))
    if value:
        return True
    sources = getattr(cfg, "sources", None) or {}
    source = str(sources.get("atomic_edits", "default") or "default")
    if source != "default":
        return False                      # explicit false wins
    if effective_tier(cfg) not in ("tiny", "small", "medium"):
        return False
    try:
        return _endpoint_is_local(
            str(getattr(cfg, "base_url", "") or ""),
            str(getattr(cfg, "provider", "") or ""))
    except Exception:
        return False


def effective_creative_temperature(cfg, base_temp: float) -> float:
    """The answer temperature for a Creative/design task on a LOCAL server.

    Sways RELATIVE to the profile's calibrated baseline (`base_temp`) instead
    of a static 0.6 floor: a calibrated 0.6 Gemma becomes 0.9, while a 0.2
    tiny model only nudges to 0.4. The delta is `creative_temperature_delta`
    when set, else automatic by tier (+0.20 for tiny/small, +0.30 otherwise).
    The sway is capped at 0.95 (1.0 for an explicit delta) and never lowers
    the answer below its baseline."""
    base = float(base_temp)
    explicit = getattr(cfg, "creative_temperature_delta", None) \
        if cfg is not None else None
    if explicit is not None:
        delta = float(explicit)
    else:
        delta = 0.2 if effective_tier(cfg) in ("tiny", "small") else 0.3
    delta = min(max(delta, 0.0), 0.8)
    value = round(base + delta, 2)
    cap = 1.0 if explicit is not None else 0.95
    value = min(value, cap, 1.0)
    return max(value, base)


def _apply_preset(name: str, body: dict, origin: str) -> tuple[dict, str]:
    """Return (settings, tier) for a profile, with its tier preset underneath.

    Tier source, first match wins: an explicit `tier` key (consumed here, never
    reaches Config); a heuristic on the profile/model/server name; none.
    Keys written in the profile always beat the preset.
    """
    body = dict(body)
    tier = body.pop("tier", None)
    if tier is not None:
        if tier not in PRESETS:
            raise ConfigError(
                f"profile '{name}' ({origin}): tier must be one of "
                f"{', '.join(PRESET_TIERS)}, got {tier!r}")
    elif name == "default":
        # [profiles.default] is an overlay on [universal]/[indexing]/[agent];
        # guessing a tier would silently replace those budgets.
        tier = ""
    else:
        tier = _guess_tier(name, body) or ""
    if not tier:
        return body, ""
    merged = dict(PRESETS[tier])
    merged.update(body)
    return merged, tier


def _toml_literal(value) -> str:
    """Render a Config default as a TOML literal."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (tuple, list)):
        return "[" + ", ".join(_toml_literal(v) for v in value) + "]"
    if isinstance(value, dict):
        def _key(k) -> str:
            k = str(k)
            # TOML bare keys are [A-Za-z0-9_-]+; project roots need quoting.
            return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k)
        return "{" + ", ".join(f"{_key(k)} = {_toml_literal(v)}"
                               for k, v in value.items()) + "}"
    return json.dumps(str(value))


# Help for fields whose `Config` declaration has no comment block of its own
# (adjacent fields share a paragraph, or the comment sits on the group header).
# The per-setting reference section, the GUI's All settings tab, and the `how`
# index all read the merged text from REFERENCE_TEMPLATE, so one entry here
# documents the key everywhere.
_EXTRA_FIELD_HELP = {
    "base_url": "Base URL of the OpenAI-compatible model server (or hosted "
                "API), including the /v1 suffix.",
    "api_key": "API key sent to the server. Local servers ignore it, so any "
               "string works; prefer api_key_env for hosted APIs.",
    "model": "Model id exactly as the server reports it.",
    "timeout": "Seconds to wait for one request before failing.",
    "temperature": "Sampling temperature for gather steps; keep it low for "
                   "reliable tool calls. The answer phase uses "
                   "temperature_answer.",
    "temperature_repair": "Temperature for repair re-asks; unset uses the "
                          "global temperature.",
    "max_tokens_summary": "Output-token budget for one indexing summary call.",
    "max_tokens_answer": "Output-token budget for the answer phase.",
    "max_tokens_build": "Output-token budget for the scaffold build call.",
    "max_unit_chars": "Split a function, method or preamble larger than this "
                      "many characters into name#2, name#3, ... parts.",
    "summarise_documented": "Also summarise units that already have a "
                            "docstring.",
    "summarise_references": "Summarise reference files (markdown, JSON, ...) "
                            "instead of listing only their structure.",
    "max_instruction_chars": "Cap on project instruction text included in "
                             "every prompt, including nested path-scoped files.",
    "max_no_progress_steps": "Consecutive gather steps that add no new code "
                             "or symbol before gather ends cleanly.",
    "max_task_seconds": "Wall-clock ceiling for one task; 0 disables it.",
    "max_read_lines": "Maximum lines returned by one `read` call.",
    "diagnostics_timeout": "Seconds allowed for one auto-diagnostics "
                            "linter/typechecker run.",
    "max_diagnostics_chars": "Cap on diagnostics text fed back into repair.",
    "mcp_timeout": "Seconds allowed for one MCP server request.",
    "lsp_servers": "Map file extensions to language-server commands, e.g. "
                   '{ ".py" = "pyright-langserver --stdio" }.',
    "lsp_timeout": "Seconds allowed for one language-server request.",
    "lsp_diagnostics_gate": "Compare language-server diagnostics before and "
                            "after a symbol edit (needs allow_lsp); only new "
                            "findings on changed lines reach repair. Off by "
                            "default; 'unverified' when the server cannot prove "
                            "freshness.",
    "serve_wait": "Seconds to wait for a background server to print its "
                  "localhost URL.",
    "browser_headless": "Run the browser action headless (no visible window).",
    "vision_max_tokens": "Output-token cap for the vision model's screenshot "
                         "description.",
    "semantic_top_k": "Number of nearest indexed units semantic search reports.",
    "fuzzy_min_ratio": "Minimum similarity for a fuzzy edit anchor; below "
                       "this the edit fails instead of guessing.",
    "auto_checkpoint_max_files": "Maximum files recorded in one auto-step "
                                 "snapshot; the walk stops there.",
    "auto_smoke_timeout": "Seconds allowed for the post-build smoke run.",
    "thinking_suffix": "Soft no-thinking suffix appended to the last message "
                       "(e.g. /no_think); empty picks one for Qwen3/SmolLM3.",
    "review_port": "Port for the review page; 0 lets the OS choose a free "
                   "one.",
    "open_browser": "Open the review page in a browser automatically.",
    "review_timeout": "Seconds before an unanswered review page expires.",
    "enable_prompt_lookup": "Add prompt_lookup_num_tokens to self-hosted "
                            "endpoints to enable n-gram speculative decoding.",
    "prompt_lookup_num_tokens": "Draft tokens requested per step for n-gram "
                                "prompt lookup.",
    "circuit_failures": "Consecutive transport/server failures before the "
                        "circuit opens.",
    "circuit_cooldown": "Seconds the circuit stays open before one probe is "
                        "allowed.",
    "security_outbound_mode": "Outbound secret guard for hosted providers: "
                              "warn, redact, or allow. Loopback/LAN endpoints "
                              "are never scanned.",
    "price_output_per_mtok": "USD per million output tokens, used for cost "
                             "reporting and max_cost.",
    "price_cached_per_mtok": "USD per million cache-read tokens, used for "
                             "cost reporting.",
    "strict_cost_budget": "Enforce max_cost strictly: reserve a conservative "
                          "maximum from known pricing/output bound before each "
                          "billable call and refuse unknown pricing, unknown "
                          "usage, or unbounded output (default off, estimate-only).",
    "max_whole_file_lines": "Refuse a whole-file rewrite larger than this many "
                            "lines in a small context.",
    "max_brief_tokens": "Token cap for the deterministic repository brief.",
    "test_command": "Shell command used to run tests; empty auto-detects "
                    "pytest, npm test and similar.",
    "test_timeout": "Seconds allowed for one test-command run.",
    "dom_entry": "Entry HTML page for the DOM smoke check; empty auto-detects "
                 "it.",
    "dom_timeout": "Seconds allowed for one DOM page load.",
    "max_memory_chars": "Cap on project and user memory text included in "
                        "prompts.",
    "max_skill_catalog_chars": "Cap on the skills catalog block in prompts.",
    "subagent_max_steps": "Lookup-step limit for one `task` subagent.",
    "git_context": "Include branch, dirty state and recent commits in the "
                   "prompt.",
    "hook_timeout": "Seconds allowed for one hook command.",
    "fetch_allowed_hosts": "Hosts the `fetch` action may contact; empty means "
                           "none.",
    "max_fetch_chars": "Cap on fetched page text fed back to the model.",
    "keep_backups": "Backups kept by `pedacito prune`; 0 keeps everything.",
    "keep_events": "Event files kept by `pedacito prune`; 0 keeps everything.",
    "log_max_bytes": "Rotate the event log after this many bytes.",
    "v_cache_quant": "V-cache quantization the server was loaded with (f16, "
                     "bf16, q8_0, q5_1, q5_0, q4_1, q4_0, iq4_nl, iq4_xs); "
                     "empty means 16-bit.",
}


def _config_field_help() -> dict[str, str]:
    """{field: help text} from the `Config` dataclass's own comment blocks,
    with `_EXTRA_FIELD_HELP` filling fields that share a paragraph."""
    help_by: dict[str, str] = {}
    try:
        source = inspect.getsource(Config)
    except (OSError, TypeError):
        return dict(_EXTRA_FIELD_HELP)
    comment: list[str] = []
    group_re = re.compile(r"^\s{4}#\s*---+\s*(.*?)\s*-+\s*$")
    comment_re = re.compile(r"^\s{4}#\s?(.*)$")
    field_re = re.compile(r"^\s{4}([A-Za-z_]\w*)\s*:\s*[^=]+?(?:=.*)?$")
    for line in source.splitlines():
        if not line.strip():
            comment = []
            continue
        if group_re.match(line):
            comment = []
            continue
        c = comment_re.match(line)
        if c:
            comment.append(c.group(1).rstrip())
            continue
        f = field_re.match(line)
        if f:
            if comment:
                text = " ".join(t for t in comment if t).strip()
                if text:
                    help_by[f.group(1)] = text
            comment = []
            continue
        comment = []
    for name, text in _EXTRA_FIELD_HELP.items():
        help_by.setdefault(name, text)
    return help_by


# Marks the generated, per-setting annotation section at the end of
# REFERENCE_TEMPLATE. config_editor parses this section for GUI help and for
# the drift guard's default-value comparison.
REFERENCE_ANNOTATION_HEADER = "# --- Per-setting defaults and help ---"


def _reference_setting_annotations() -> str:
    """A comment block for every user-facing setting: its help text and its
    exact built-in default (or an 'unset by default' sample when TOML has no
    null). Generated from `Config` so `--reference`, the GUI and the upgrader
    all carry the same documentation."""
    help_by = _config_field_help()
    base = Config()
    out = ["", "", REFERENCE_ANNOTATION_HEADER,
           "#",
           "# Every user-facing setting with its built-in default and a",
           "# description. A line marked \"unset by default\" has no TOML",
           "# representation (null); the sample shows the shape the key accepts."]
    for name in _FIELDS:
        if name == "active_tier":       # bookkeeping, not a user setting
            continue
        out.append("")
        text = help_by.get(name, "").strip() or f"The `{name}` setting."
        for chunk in textwrap.wrap(text, width=78):
            out.append("# " + chunk)
        value = getattr(base, name)
        if value is None:
            if _OPTIONAL_TYPES.get(name) is bool:
                sample = "true"
            elif name == "edit_style":
                sample = '""'
            elif name == "hosted_temperature":
                out.append(f"# {name} = 1.0   # unset by default: the hosted "
                           "API samples at its own default")
                continue
            else:
                sample = "0.0"
            out.append(f"# {name} = {sample}   # unset by default: the model "
                       "card or the global value decides")
        else:
            out.append(f"# {name} = {_toml_literal(value)}")
    return "\n".join(out)



_PROFILE_FIELD_EXCLUDE = {
    "base_url", "model", "vram_gb", "default_profile", "tier", "active_tier",
}


def _profile_override_comments() -> str:
    """Every profile-overridable setting, commented at its built-in default."""
    out: list[str] = []
    for name, f in _FIELDS.items():
        if name in _PROFILE_FIELD_EXCLUDE:
            continue
        if f.default is not MISSING:
            value = f.default
        elif f.default_factory is not MISSING:
            value = f.default_factory()
        else:
            continue
        if value is None and name in _OPTIONAL_TYPES:
            # TOML has no null: show an example value, and what unset means.
            if name == "hosted_temperature":
                sample, unset = "1.0", "the hosted API's own default applies"
            else:
                sample, unset = (("true", "the model card decides")
                                 if _OPTIONAL_TYPES[name] is bool
                                 else ("0.0", "the global value applies"))
            out.append(f"# {name} = {sample}   # unset: {unset}")
            continue
        if name == "edit_style":
            out.append('# edit_style = ""   # unset: the model card decides')
            continue
        out.append(f"# {name} = {_toml_literal(value)}")
    return "\n".join(out)


TEMPLATE = '''\
# Pedacito configuration.
#
# Run `pedacito config --setup` to generate this file interactively, or edit
# the values below. The file is profile-based:
#
#   [universal]  optional defaults that apply to every profile
#   [indexing]   chunking, retrieval, and semantic-search defaults
#   [agent]      tool opt-ins, budgets, and autonomous-loop settings
#   [profiles.X] server/model-specific settings
#
# `[profiles.default]` is the fallback when no profile is named. Every key
# there and in the sections above can be overridden by a profile. Select one
# with --profile NAME, PEDACITO_PROFILE, or default_profile below.
#
# MANDATORY for a local setup: base_url and model in [profiles.default].
# vram_gb is a shared hardware setting below; override it inside a profile only
# when that model runs on a different GPU. Hosted APIs do not need vram_gb.
#
# Precedence: built-ins < this file < project .pedacito.toml < --config FILE
#             < --profile NAME < CLI flags.

# default_profile = ""

# Dual-model scout/architect routing: name a [profiles.*] profile whose faster
# model runs the gather lookup loop (grep/read/outline/symbol/usages) while
# planning, answers, and edits stay on the active profile. A classic two-GPU
# setup: a 27B architect on a 24 GB card, a fast 9B scout on a 16 GB card.
# scout_profile = ""    # e.g. scout_profile = "scout"

# Specialist routing: tag each profile with `specialties = ["coding", ...]`
# (or let `pedacito calibrate` detect them), then set auto_route_specialties
# or pass --auto-route: every task goes to the best-matching specialist at
# task boundaries, with a clean VRAM handoff on a single local server.
# auto_route_specialties = false
# Hosted profiles are excluded from that routing by default: an --auto-route
# run stays on your local models even when a cloud profile carries the matching
# tag. Set auto_route_allow_hosted = true to include them (and their cost).
# auto_route_allow_hosted = false

[universal]
# Connection, generation, and shared hardware/workspace defaults. A profile
# overrides any of these. See `pedacito config --reference` for the full list.
vram_gb = 8
timeout = 600.0
load_wait_seconds = 240
max_consecutive_failures = 3
json_mode = "schema"
# Image generation (opt-in discovery modality). Point image_profile at a
# [profiles.*] table whose server serves /images/generations (a local
# Stable Diffusion / Flux backend, or a hosted image endpoint) and mark that
# profile `modality = "image"`. allow_image_gen exposes the generate_image
# agent tool; image_default_size/steps are the fallback request size and
# diffusion steps when the caller passes none.
# image_profile = ""
# allow_image_gen = false
# image_default_size = "1024x1024"
# image_default_steps = 0
# Engine-level constrained JSON: schema requests (gather and plan) are sent as
# response_format json_schema so the server constrains sampling to valid
# tool-call JSON; a 400 downgrades that endpoint automatically.
enforce_json_schema = true
# tool_mode = "grammar"     # "native" = the model's tool-call channel;
#                           # "plain" = plain-word gather format (action read /
#                           # file x.py / lines 10 to 40, or key: value lines)
# execution_mode = "two_phase"  # "interleaved" = agentic read/edit/test loop;
#                               # "auto" picks by model class: hosted, local-MoE
#                               # and calibrated large -> interleaved, else two_phase
# temperature = 0.2
# temperature_answer = 0.3  # answer phase; 0 = greedy, unset = temperature
# Hosted APIs (non-local base_url) get NO sampling keys by default -- the
# provider applies the defaults it tuned for the model. Opt back in with
# send_temperature_to_hosted, or pin one temperature for hosted endpoints:
# send_temperature_to_hosted = false
# hosted_temperature = 1.0  # unset: omit; local servers ignore this key
# sampler = {}              # e.g. { top_p = 0.95, top_k = 40, min_p = 0.05 }
#                           # (sampling keys are stripped for hosted APIs)
disable_thinking = false
thinking_suffix = ""
# Local inference acceleration (self-hosted endpoints only; hosted servers
# never see these keys). cache_prompt keeps the KV prefix of the replayed
# gather context warm between steps; the lookup pair switches on n-gram
# speculative decoding. An endpoint that answers 400/422 with either key
# attached is downgraded on the spot and remembered per endpoint.
enable_prompt_cache = true
enable_prompt_lookup = false
prompt_lookup_num_tokens = 10
circuit_breaker = true
circuit_failures = 4
circuit_cooldown = 60.0
k_cache_quant = ""
v_cache_quant = ""
kv_cache_bytes_per_token = 0
max_tokens_summary = 220
max_tokens_step = 700
max_tokens_answer = 3000
max_output_tokens = 0
context_tokens = 8192
reserve_tokens = 2048
auto_fit = true
auto_detect_context = true
request_max_tokens_cap = 32768
flat_map_token_budget = 4000
file_card_line_ranges = true
repair_rounds = 2
collapse_repair_turns = true
# Static analysis gate: undefined names, bad __all__ entries and import
# placement are checked in-process before any test/lint subprocess. Only
# errors the task introduced are fed back.
static_gate = true
static_gate_timeout = 3.0
# Insert the one unambiguous missing import (stdlib name, or a symbol exactly
# one local module exports) before an F821 finding reaches the model.
auto_heal_imports = true
backup = true
log_sessions = true
# record_trajectories: opt-in full-prompt ChatML export for SFT/GRPO under
# .pedacito/trajectories/ (redacted, local only). Off by default; `pdc ask
# --save-trajectory` turns it on for one run.
record_trajectories = false
review = false
review_port = 0
open_browser = true
review_timeout = 1800
manage_gitignore = true
create_ignore_file = true
# gui_theme: colorscheme of `pedacito gui` (slate, light, daylight, nord,
# midnight, jazz_solo, trapper_keeper, memphis_arcade, windbreaker). The GUI's
# topbar picker writes this key; cosmetic only, never reloads the project.
gui_theme = "slate"
# check_for_updates: quiet PyPI release check at startup (one anonymous GET,
# cached 24 h; GUI banner, `pdc update`, TUI `/update`). false = fully offline.
check_for_updates = true
# update_channel: "stable" ignores pre/dev/rc/alpha/beta PyPI releases; "any"
# includes them (PEDACITO_UPDATE_CHANNEL overrides).
update_channel = "stable"
# show_update_reminder: show a 1-line active-development reminder on interactive
# exit and a subtle dismissible notice in the GUI. false opts out.
# show_update_reminder = true
# picard_mode: Cosmetic Captain Picard Mode: relabels GUI/TUI submit, OK, Save,
# Apply, Run, and Commit buttons to 'Make it so.'
# picard_mode = false
# Hosted native transports and provider catalog sync:
# gemini_native = true
# openai_responses = false
# auto_refresh_model_catalog = true
# api_key_keyring = ""          # e.g. "pedacito/openai" (requires pedacito[keyring])
# language: interface language, "en" or "es". Menus, messages and the GUI/TUI
# chrome localise from pedacito/locales/<code>.json; the CLI flag, PEDACITO_LANG
# (alias PEDACITO_LANGUAGE) and this key feed i18n.detect_lang.
# language = "en"
# llm_reply_language: what language the model writes its prose in. "match_ui"
# follows `language`; "es" forces neutral Latin American Spanish prose (code,
# identifiers, paths and edit markers stay English); "auto" leaves it to the
# model; "en" forces English.
# llm_reply_language = "match_ui"

[indexing]
# Chunking and retrieval. Oversized units split at statement boundaries.
class_split_lines = 60
max_unit_lines = 220
max_unit_chars = 12000
max_unit_tokens = 3000
unit_overlap_lines = 0
max_chunk_chars = 6000
min_lines_to_summarise = 4
summarise_methods = false
summarise_documented = false
include_references = true
extra_extensions = []
max_reference_bytes = 2000000
summarise_references = false
# Semantic search is opt-in. It needs an embeddings-capable server.
semantic_search = false
embedding_model = ""
semantic_top_k = 5
semantic_min_score = 0.2

[agent]
# Project context and the model's own checklist.
# Package metadata and prompt assets are enabled by default. Package hooks and
# codemods stay inert unless explicitly enabled AND their manifest is trusted.
# packages_enabled = true
# allow_package_hooks = false
# allow_package_codemods = false
use_project_instructions = true
max_instruction_chars = 2000
max_todo_chars = 1500
max_steps = 0
max_completion_rounds = 0
max_continuation_rounds = 0
# `NEED file.py:120-168` exact-span rehydration rounds per generation.
max_rehydration_rounds = 2
max_gathered_chars = 24000
max_read_lines = 200
read_context_hint = true
# Oversized class/module reads return a folded AST skeleton (signatures,
# docstrings, [lines X-Y] pointers) instead of a truncated first page.
read_skeleton = true

# Opt-in tool capabilities. Flip these only when the model should use them.
# In a project's own .pedacito.toml these four are ignored until `pedacito
# trust PROJ`, because they unlock commands, writes and capture of code that
# file came with. Your user config and --config FILE need no approval.
allow_write = false
max_write_chars = 200000
max_write_lines = 120
allow_shell = false
allow_serve = false
serve_wait = 3.0
shell_timeout = 120
shell_idle_seconds = 10
shell_allowlist = []
shell_allowlist_by_project = {}
max_shell_output_chars = 8000
# Gather-phase `run_test`: scoped pytest runs for live tracebacks. Off = the
# GUI permission broker is asked per call (category test_execution).
enable_run_test_in_gather = true
allow_screenshots = false
screenshot_wait_seconds = 5
allow_browser = false
browser_wait_seconds = 3
browser_server_wait_seconds = 15
browser_headless = true
browser_timeout_seconds = 20
# Built-in web tools (`fetch_url` / `web_search`): off = every attempt asks
# the GUI permission broker instead of fetching directly.
enable_web = false
vision_model = ""
vision_max_tokens = 400
allow_diff = true
compact_step_schema = false
allow_rename = true
fuzzy_match = false
fuzzy_min_ratio = 0.85
# Creative/design mode: designer persona, warmer answer sampling, whole-file
# HTML/CSS rewrites. true = every task; false + creative_auto = detect design
# tasks (website/portfolio/redesign prompts, UI file targets). CLI --creative,
# TUI /creative on|off|auto, GUI composer toggle.
creative_mode = false
creative_auto = true

# Diagnostics and MCP are opt-in. MCP also needs mcp_servers configured.
auto_diagnostics = false
post_edit_check = true
# Opt-in autofix ladder: before model repair, run the project's own
# formatters/linters (ruff check --fix, Biome/ESLint --fix, gofmt, cargo fmt,
# cargo clippy --fix) on an independent no-link shadow copy and keep a
# candidate only when it is a proven net-positive fix (fewer findings, no new
# ones, impacted tests still green). Runs commands, so it needs trust in a
# project config. Off by default.
autofix_enabled = false
# Deterministic HTML/JS DOM contract gate (missing <script src>/<link href>
# targets, getElementById/querySelector('#id') names with no matching HTML id,
# unparseable JS). Set false to disable the gate.
frontend_contracts = true
auto_allowlist = false
diagnostics_timeout = 90
max_diagnostics_chars = 8000
allow_mcp = false
# Legacy format: an empty table here means "none defined"; the catalog action
# also accepts a list of stdio command strings, e.g. ["python server.py"].
mcp_servers = {}
mcp_timeout = 30
# Named MCP servers (`mcp_call`, gated by enable_mcp): [mcp_servers.<name>]
# tables with command + args (stdio) or url (HTTP), optional env, enabled
# (default true) and trusted (default false; untrusted calls ask first).
# enable_mcp = true
# [mcp_servers.docs]
# command = "python"
# args = ["/path/to/server.py"]
# env = {}
# trusted = false
allow_lsp = false
# lsp_servers = {}          # e.g. { ".py" = "pyright-langserver --stdio" }
lsp_timeout = 10.0
# Opt-in: report only NEW diagnostics on changed lines after a symbol edit
# (needs allow_lsp; unverified when the server cannot prove freshness).
lsp_diagnostics_gate = false
# Opt-in: let the API oracle execute `go doc`, cargo metadata --offline
# --no-deps, or the resolved interpreter's inspect after static declarations
# produced nothing. Also needs allow_shell and an allowing policy.
api_oracle_exec = false
# Opt-in isolated shadow tests: run the test command in an independent copy
# with a private HOME/TMP, copied (never linked) dependencies, loopback ports
# and a scrubbed env under the OS sandbox. Runs commands, so a project config
# needs `pedacito trust`. Windows cannot promise network isolation here.
shadow_tests = false

# Autonomous loop (`pedacito auto`).
auto_plan_file = "PLAN.md"
auto_verify = ""
# true = run auto_verify once after the LAST unchecked task (whole-goal
# mode) instead of after every task, so mid-plan partial fixes are not
# rolled back by a check that cannot pass yet. CLI: auto --verify-final.
auto_verify_final = false
auto_max_tasks = 0
auto_max_minutes = 0
auto_repair_rounds = 2
auto_split_lines = 120
auto_install_deps = false
auto_smoke = true
auto_smoke_timeout = 20
auto_verify_rounds = 2
# Green ratchet: snapshot each step and undo a step that fails its check after
# every repair round, so later steps never build on a broken workspace.
auto_green_ratchet = true
auto_checkpoint_max_file_bytes = 1000000
auto_checkpoint_max_files = 1500
auto_keep_checkpoints = 25
# Ceiling (MB) on checkpoint/snapshot/ratchet/backup bytes under .pedacito/.
# 0 = unlimited (legacy). When set, oldest-eligible history is GC'd and the
# head/ancestors/in-flight WAL/green frontier/safety snapshots are never
# deleted; if the quota cannot be met safely, new snapshot writes stop.
# checkpoint_quota_mb = 0
interface_lock = true

# Notifications: desktop popup, terminal bell, GUI toast and an optional
# webhook for done, failed, permission and budget events.
# notify_desktop = false
# notify_bell = false
# notify_gui = true
# notify_webhook_url = ""               # execution setting: user config only
# notify_webhook_events = ["done", "failed", "permission", "budget"]

# Local scheduler (`pedacito schedule`) and file watcher (`pedacito watch`).
# Both RUN `pedacito ask` for you (worktree-isolated, D14 sandbox-gated and
# budget-capped), so they are execution settings: a project config cannot set
# them until `pedacito trust`. Configure them with the CLI (`pdc schedule add`,
# `pdc watch`) rather than by hand.
# schedules = []
# watch_rules = []

# Project scaffolding (`pedacito new`).
max_new_files = 24
max_spec_chars = 60000
max_tokens_plan = 2000
max_tokens_build = 8000

[profiles.default]
# The fallback profile. Replace these with your server and model.
base_url = "http://localhost:1234/v1"
model    = "google/gemma-3-27b"
# modality = ""                 # text | image | audio | embedding (auto = "")

# Every profile-overridable setting, commented at its built-in default.
# Uncomment only the keys this profile needs; a profile beats [universal],
# [indexing], and [agent].
# vram_gb = 8                   # optional per-model hardware override
# tier = ""                     # tiny | small | medium | large | hosted
''' + _profile_override_comments() + '''

# --- Local model example (Qwen) --------------------------------------------
# [profiles.example_qwen]
# base_url = "http://127.0.0.1:11434/v1"
# model    = "Qwen3.8-27B-GSQ-RCO-GGUF"
# vram_gb  = 24
# tier     = "medium"
# json_mode = "schema"
# semantic_search = true
# k_cache_quant = "q8_0"
# v_cache_quant = "q5_1"
# allow_shell = true
# allow_screenshots = true
# allow_browser = true
# max_gathered_chars = 48000
# max_read_lines = 200

# --- Hosted API example (DeepSeek) -----------------------------------------
# [profiles.example_deepseek]
# base_url = "https://api.deepseek.com/v1"
# api_key  = "sk-..."
# model    = "deepseek-chat"
# tier     = "hosted"
# json_mode = "object"          # hosted APIs usually reject json_schema
# timeout  = 120.0
# max_tokens_answer = 40000
# context_tokens = 128000
# max_gathered_chars = 100000
# max_read_lines = 400

# --- Local image generation example (Flux via Lemonade) ----------------------
# [profiles.example_image]
# base_url = "http://localhost:8001/v1"
# model    = "flux-schnell"
# modality = "image"             # routes this profile to /images/generations
# image_default_size = "1024x1024"
# image_default_steps = 4
# Then set image_profile = "example_image" in [universal], or run with
# --profile example_image, and set allow_image_gen = true to give the agent
# the generate_image tool.
'''


# `--init` writes TEMPLATE; `--reference` appends these longer notes.
REFERENCE_TEMPLATE = TEMPLATE + '''

# --- Detailed notes ----------------------------------------------------------
#
# The value on each commented line is the built-in default. Uncomment what you
# need. Section names are organizational; any valid field is accepted under any
# section, and a profile may override any universal/indexing/agent field.
#
# --- Connection and generation ---------------------------------------------
# base_url / model are mandatory in the default local profile.
# vram_gb is a shared hardware setting in [universal]; override it in a
# profile when that model runs on a different GPU.
# api_key is ignored by local servers; any string works.
# json_mode: "schema" for llama.cpp/LM Studio, "object" for hosted APIs.
# enforce_json_schema: on by default. With a "schema" request (the gather
# tool loop and plan calls) pedacito sends response_format {"type":
# "json_schema", "strict": true} so the inference engine itself constrains
# token sampling to valid tool-call JSON -- zero syntax retries. llama.cpp,
# Lemonade Server (lemond), LM Studio, Ollama /v1, vLLM, OpenAI and DeepSeek
# all speak this; an endpoint that answers HTTP 400 is remembered per
# (base_url, model) and immediately retried one tier down (json_object, then
# plain JSON prompting), so a server that cannot do schemas never fails a
# call for it. false turns engine schemas off everywhere.
# timeout: seconds per request. load_wait_seconds: model load wait.
# max_consecutive_failures: abort an indexing batch after N failures.
# Image generation (opt-in discovery modality): `modality = "image"` marks a
# profile as an image generator; `image_profile` names the [profiles.*] table
# whose server serves /images/generations (Lemonade sd-cpp/Flux, or a hosted
# image endpoint). `allow_image_gen = true` exposes the generate_image agent
# tool; with it off, the GUI permission broker can still approve one call when
# an image profile is configured. `image_default_size` is the fallback `size`
# sent when the caller passes none; `image_default_steps` the fallback
# diffusion steps (0 = the server's own default). The image profile is written
# into `.pedacito/images/` (or the tool's `file` target) via the same
# workspace containment and atomic write every other file write uses.
# temperature: keep low for tool calls. temperature_answer / temperature_repair
# override it for the answer and the repair re-asks, which copy SEARCH text
# character for character (0 = greedy; unset = temperature). temperature_answer
# defaults to 0.3 (greedy 0.0 froze weak local models into verbatim loops);
# temperature_repair defaults to unset. Gather keeps `temperature`; best_of
# candidates run at the answer temperature + 0.4. Creative/design tasks run
# the answer at >= 0.6 on local servers.
# sampler: per-server sampler keys, usually placed inside a profile.
# Hosted APIs (a non-local base_url) receive NO sampling keys by default:
# temperature, top_p, top_k, min_p and repeat_penalty are stripped from the
# request (including the sampler table) so the provider applies its own
# tuned defaults. send_temperature_to_hosted = true sends the configured
# temperature anyway; hosted_temperature pins one (e.g. 1.0 for Claude).
# A local server that falls into a verbatim repetition loop gets one gentle
# presence_penalty = 0.15 nudge on the retry -- never a cold temperature.
# creative_mode / creative_auto: creative_mode = true forces the designer
# persona, warmer sampling, an >= 8192-token answer budget and whole-file
# HTML/CSS rewrites for every task. With creative_mode = false,
# creative_auto = true (the default) still detects design tasks; set both
# false for the surgical smallest-diff discipline everywhere.
#
# --- Reasoning models -------------------------------------------------------
# disable_thinking is family-aware. Local servers get enable_thinking=false and
# thinking=false (a template ignores the variable it does not use); Magistral
# also gets reasoning_effort=none and Seed-OSS thinking_budget=0. Recognised
# hosted providers get their own spelling; an unknown hosted model gets no
# field, so a strict API cannot reject it. thinking_suffix appends a prompt
# soft switch and defaults to /no_think for Qwen3/SmolLM3. Output markers
# (Qwen-style reasoning tags, bracket [THINK] markers, Seed-OSS tags, harmony
# analysis, Gemma 4 thought) are stripped regardless.
#
# --- Reliability -------------------------------------------------------------
# circuit_breaker fails fast after repeated transport/server failures instead
# of retrying a dead server; circuit_failures and circuit_cooldown tune it.
# Rate limits, context overflows and 4xx request errors do not trip it.
#
# --- Context and token budgets ---------------------------------------------
# context_tokens is the server-side window. reserve_tokens is held back for
# replies. Pedacito auto-fits budgets from the server's reported context and
# VRAM; explicit profile values always win.
# k_cache_quant / v_cache_quant let the VRAM estimate match the runtime's
# KV-cache quantization (f16, bf16, q8_0, q5_1, q5_0, q4_1, q4_0, ...).
# kv_cache_bytes_per_token is a measured escape hatch.
#
# --- Indexing ---------------------------------------------------------------
# max_unit_lines / max_unit_chars / max_unit_tokens split oversized functions,
# methods, classes, and preambles into name#2, name#3, ... parts.
# unit_overlap_lines adds context to giant-statement line windows.
# max_chunk_chars caps source sent to the summariser.
# min_lines_to_summarise avoids spending a call on tiny units.
# summarise_methods / summarise_documented re-enable summaries the defaults
# skip to save time.
# include_references indexes .md/.json/.toml/.yaml/.sql/.sh and similar files
# structurally; extra_extensions adds more.
# semantic_search is opt-in and needs an embeddings-capable server.
# embedding_model empty means "use the chat model".
#
# --- Agent loop and tool opt-ins --------------------------------------------
# max_steps 0 means no lookup limit; token budgets are the intended bound.
# max_gathered_chars caps accumulated source per task.
# max_read_lines caps one `read` call.
# read_context_hint adds the enclosing signature and module imports to a
# mid-file read.
# use_project_instructions includes PEDACITO.md / AGENTS.md / CLAUDE.md /
# GEMINI.md, plus nested instruction files for the paths a task names.
# allow_write enables write/append/move/delete during gather.
# allow_shell enables run/diagnose; commands execute without a shell.
# allow_serve enables the background server registry (`serve` action and
# `pedacito serve`); serve_wait is how long to wait for a printed URL.
# allow_screenshots enables desktop capture; allow_browser enables headless
# page capture. Both are privacy/trust decisions and are off by default.
# allow_diff keeps the read-only `diff` action.
# allow_rename treats create-new + clear-old blocks as a real move.
# fuzzy_match anchors near-miss search blocks to the most similar text.
# compact_step_schema is experimental: drops unused fields from step replies.
# step_reasoning_first puts `reasoning` before the action in each step; it is
# on by default (set false to disable, or leave it unset for the card to decide
# via `pedacito calibrate`).
# fewshot_steps shows three worked steps from this project once in the first
# user turn (unset = the model card decides).
# edit_plan_brief asks for 1-3 plan lines before the edit blocks (on by
# default; set false to ablate it).
# incremental_edit_loop keeps multi-hunk/multi-file edits to one verified
# symbol hunk at a time (on by default; the model card turns it on for weaker
# edit-format scores, and an explicit false disables it).
# auto_diagnostics runs the detected linter/typechecker after each auto task.
# post_edit_check runs a cheap per-file lint/syntax check after every applied
# edit and feeds back only NEW findings (diffed against a pre-task baseline);
# it is on by default and bounded by repair_rounds.
# auto_allowlist restricts writes per task: an EXISTING file may only be
# edited/moved/deleted if the task title names it or the lookup phase read it;
# new files are always allowed. Off by default.
# allow_mcp exposes one `mcp` action and a short tool catalog; mcp_servers is
# a list of command strings such as ["python server.py"]. Named
# [mcp_servers.<name>] tables (command/args for stdio, url for HTTP, plus env,
# enabled, trusted) instead feed the pruned `mcp_call` action: only the tools
# that match the current task are listed to the model, and a server not marked
# trusted goes through the permission broker before anything runs. enable_mcp
# gates that path independently of allow_mcp.
# allow_lsp exposes exact definition/references/hover/diagnostics through a
# language server; lsp_servers maps extensions to commands, and PATH detection
# covers pyright/pylsp/typescript-language-server/rust-analyzer/gopls.
# api_oracle_exec lets the API oracle enrich its read-only static index with
# `go doc`, offline `cargo metadata --no-deps`, or the project interpreter's
# inspect; it also needs allow_shell and an allowing policy. Off by default:
# static `.pyi`/`.py`/`.d.ts` indexing never imports or executes package code.
# auto_plan_file / auto_verify / auto_* configure `pedacito auto`.
#
# --- Context management and measurement ------------------------------------
# prompt_pack (tiny/small/full) sets how dense the instructions are; empty
# picks from the model card (`pedacito calibrate`), then the tier. Only enabled
# actions are described either way.
# answer_mode: "rebuild" sends the answer phase a fresh prompt; "continue"
# appends to the lookup conversation so the server's prompt cache covers the map
# and the source; "auto" continues and falls back to rebuild on a bad reply.
# Empty = model card, then auto (hosted) / rebuild (local).
# compaction: when the window fills, older lookups fold into ONE STATE digest
# ("deterministic", or "model" for a model-written one); "off" keeps the old
# turn-by-turn clipping. fold_tail_steps keeps the last N steps verbatim.
# small_context_tokens: an effective window at or below this many tokens is
# "small" -- the answer brief then demands chunked/anchored edits, and a
# whole-file rewrite of a file bigger than max_whole_file_lines is refused
# before it can land (unless the task explicitly asks to rewrite that file).
# 0 = off. This is the context-pressure edit discipline (TECHNIQUES.md #41).
# rank_map orders the big-project map by relevance to the task; repo_brief adds
# a deterministic stack/entry-point/commands block above the map.
# stream_usage asks servers to report usage on streamed replies;
# enable_prompt_cache adds llama.cpp's `cache_prompt` to requests sent to
# self-hosted endpoints (the KV prefix of the replayed gather context stays
# warm between steps) and enable_prompt_lookup adds
# `prompt_lookup_num_tokens` for n-gram speculative decoding; a server that
# answers 400/422 with either key attached is downgraded on the spot and
# remembered per endpoint. max_total_tokens / max_cost stop before the next
# call once spent, and
# price_*_per_mtok (USD per million tokens) enable cost reporting.
# summary_workers sets concurrent index summaries (0 = hosted 4, local 1);
# refresh_summaries re-summarises that many changed units after each task;
# summary_batch > 1 sends short units N per request (fewer round-trips).
# max_observation_tokens caps one non-read observation (0 = auto).
# plan_threshold > 0 auto-splits tasks that name that many files/requirements
# into single-focus steps (`ask --plan` forces it, `--no-plan` opts one task
# out; a task naming 5+ files is auto-split even at 0 unless plan_threshold
# is set here explicitly); max_replans bounds the
# planner's revisions after a failed step; allow_steering delivers lines typed
# mid-task in `chat`. roles also accept `escalate` (one retry on a stronger
# model) and `fallback` (when the worker errors out). auto_escalate (on by
# default) widens that retry beyond "no edit landed": a task that ends in a
# semantic repair failure (TypeError / failed assertion / infinite loop after
# the repair rounds), two no-progress leases, or repeated zero-edit runs is
# re-run ONCE on the escalate model even if edits applied. An
# `escalation_suggested` event carries the reason either way, so an
# unconfigured role still surfaces the signal. escalation_zero_edit_runs is
# how many zero-edit runs one profile accumulates before that suggestion
# (the per-profile failure statistic, .pedacito/profile_stats.json); 0 = off.
#
# --- Verification, memory, helpers ------------------------------------------
# verify_answer: "deterministic" checks edits before they are written (unread
# code, placeholders, stale references, unaddressed requirements); "full" adds
# one verifier model call; "off" disables. best_of > 1 samples candidates and
# keeps the best-scoring one. verify_tests runs the tests an edit can break
# (needs allow_shell; test_command overrides detection). verify_dom is the
# headless DOM smoke check (TECHNIQUES.md #45): after applied web edits it
# loads the entry page in headless Chromium, proves the module graph mounts,
# and diffs the mounted surface against a pre-edit snapshot (the BUG-216
# regression shape). It runs project code, so it needs allow_shell AND the
# optional Playwright install; `ask --verify-dom` flips it per run, and
# `pedacito domcheck` runs it on demand. dom_entry overrides the detected
# entry HTML; dom_timeout caps one page load (seconds). Off by default.
# use_memory / use_skills push .pedacito/memory.md, rules and the skills
# catalog. allow_git adds a read-only `git` action; git_context adds a
# branch/dirty/recent-commits line. allow_subagents adds the `task` action
# (read-only helper; subagent_max_steps bounds it). allow_fetch +
# fetch_allowed_hosts add `fetch`. enable_web adds the built-in
# `fetch_url`/`web_search` tools; with it off, a web-tool attempt asks the
# GUI permission broker (Always Allow flips enable_web itself).
# roles = { planner = "big", verifier = "big", summarizer = "tiny" } routes
# those jobs to other profiles. scout_profile = "scout" runs the gather lookup
# loop on a faster profile (dual-GPU scout/architect routing) while planning,
# answers, and edits stay on the active one.
# specialties = ["coding", "testing_qa"] tags a profile's model with what it
# is good at. Canonical tags: general, coding, frontend_ui, 3d_graphics_svg,
# math_algorithms, testing_qa, sql_data, translation_i18n; custom lowercase
# slugs ([a-z0-9_-]+) work too. Empty = the model card detects them:
# `pedacito calibrate` combines model-name heuristics with six micro-probes
# (SVG/UI, math, translation, SQL, testing, planning) and saves the tags on
# the card. An explicit
# list always wins over the card. auto_route_specialties = true (or
# --auto-route) sends each task to the best-matching specialist profile at
# task boundaries only -- never mid-gather, so the KV prefix cache survives
# (TECHNIQUES.md #50). A task may force a tag with a "[specialty: TAG]"
# prefix. On one local server the outgoing model is unloaded before the
# specialist loads (clean VRAM handoff); profiles on different servers stay
# warm together, and an unreachable specialist falls back to the worker.
# auto_route_allow_hosted = false keeps hosted (remote API) profiles out of
# that routing even when their tags match, so a local run never silently
# switches to a paid cloud model.
# hooks = { post_edit = ["ruff format {file}"] }
# runs your commands at events (see the README); in a PROJECT config, hooks,
# mcp_servers, auto_verify and test_command only apply after `pedacito trust`.
# stuck_recovery gives a stuck model one targeted nudge; use_model_card lets a
# calibrated card fill settings you left at their defaults.
#
# --- Safety -----------------------------------------------------------------
# scrub_env launches model-chosen commands with a minimal environment;
# env_passthrough names variables (or PREFIX*) they may still see.
# wrap_observations fences untrusted tool output; redact_secrets masks secrets
# in session files, logs and events. security_outbound_mode ("warn", "redact"
# or "allow") controls the guard that scans requests to hosted cloud providers
# for secrets before they leave the machine; loopback/LAN endpoints are exempt.
# protected_paths lists files the model may
# never write (on top of .git/, .pedacito/, the plan file); shell_deny lists
# command patterns `run` refuses; browser_eval_hosts limits where the browser
# `eval` action may run JavaScript.
# atomic_edits = true stages a multi-file reply all-or-nothing (validate and
# snapshot a durable WAL before the first write); left unset it auto-enables
# for a local tiny/small/medium endpoint.
# sandbox (on) runs `run` and post-edit test commands under bubblewrap (Linux)
# or sandbox-exec (macOS): writes only to the project and a temp dir, .git/ and
# .pedacito/ read-only, credentials hidden, network off. sandbox_network = true
# allows the network; sandbox_writable lists extra writable directories;
# sandbox_strict refuses to run when no sandbox can be applied (the default is
# one notice, then unsandboxed -- Windows has no backend). A project's own
# config cannot change these until `pedacito trust`.
# log_events writes .pedacito/events/*.jsonl (local only); keep_events,
# keep_sessions, keep_backups and log_max_bytes feed `pedacito prune`.
#
# --- Review, workspace, and backups ----------------------------------------
# backup snapshots originals before writes; `pedacito restore` restores them.
# log_sessions writes .pedacito/sessions/*.md.
# record_trajectories (off) writes full-prompt ChatML transcripts under
# .pedacito/trajectories/ for SFT/GRPO datasets; unlike replay they contain the
# real prompts, so they are opt-in, redacted and local only.
# review/review_port/open_browser/review_timeout control the side-by-side page.
# manage_gitignore/create_ignore_file control first-run workspace scaffolding.
#
# --- Profiles ---------------------------------------------------------------
# A profile overrides any setting in [universal], [indexing], or [agent].
# `tier` is a shortcut that applies a preset (tiny, small, medium, large,
# hosted) underneath the keys you write explicitly. Without `tier`, Pedacito
# guesses from the model name; set tier = "" to disable guessing.
''' + _reference_setting_annotations()


# Server discovery lives in `discovery.py`, which labels servers by fingerprint
# (their replies) rather than a fixed port -> name table. Re-exported here so
# existing callers keep working.
from .discovery import discover_servers  # noqa: F401


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        raw = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        raw = ""
    return raw or default


def interactive_setup(path: Path | None = None, force: bool = False,
                      stdin=input, stdout=None) -> Path:
    """Ask for server, model, hosted-or-local and VRAM, then write the starter
    template with those values in [profiles.default].

    An existing file is backed up to <path>.bak. The result is load()-checked
    before being written; raises ConfigError on bad answers."""
    out = stdout or sys.stdout
    def say(s=""):
        print(s, file=out)

    p = path or USER_CONFIG
    if p.exists() and not force:
        ans = _ask(f"{p} already exists. Overwrite it? [y/N]")
        if ans.lower() not in ("y", "yes"):
            raise ConfigError("setup cancelled; existing config left untouched")

    say("Pedacito setup -- three settings are mandatory: where your model")
    say("lives (base_url), its exact name (model), and the VRAM on the machine")
    say("running the server (vram_gb). Everything else has a working default.")
    say("Press Enter to accept any suggestion in [brackets].")
    say()

    servers = discover_servers()
    base_url = model = ""
    hosted = False
    api_key_env = ""
    scan = False
    scan_label = scan_url = ""
    scan_ids: list[str] = []
    if servers:
        say("Found running model servers on this machine:")
        for i, (label, url, ids) in enumerate(servers, 1):
            say(f"  {i}) {label}  {url}  ({len(ids)} model(s) listed)")
        say("  0) none of these -- use a hosted API (DeepSeek, OpenAI, ...)")
        choice = _ask("Choose a server", str(len(servers)) if len(servers) == 1 else "1")
        if choice == "0":
            hosted = True
        else:
            try:
                label, base_url, ids = servers[int(choice) - 1]
            except (ValueError, IndexError):
                raise ConfigError(f"not a valid server choice: {choice!r}")
            if ids:
                say("Models that server reports:")
                for i, m in enumerate(ids, 1):
                    say(f"  {i}) {m}")
                if len(ids) > 1:
                    ans = _ask("Add a profile for every model listed "
                               "(recommended)? [Y/n]", "y")
                    if ans.lower() != "n":
                        scan = True
                        scan_label, scan_url, scan_ids = label, base_url, ids
                        model = ids[0]   # placeholder; the scan writes all
                if not scan:
                    pick = _ask("Which model should Pedacito use?", ids[0])
                    try:
                        model = ids[int(pick) - 1]
                    except (ValueError, IndexError):
                        model = pick          # allow typing an id not currently listed
            else:
                model = _ask("Model name (exactly as the server reports it)")
    else:
        say("No local model server (LM Studio, Ollama, Lemonade, llama.cpp) "
            "answered on localhost.")
        hosted = _ask("Is this a hosted API (DeepSeek/OpenAI-style)? [Y/n]"
                      ).lower() != "n"

    if hosted:
        base_url = _ask("API base URL", "https://api.deepseek.com/v1")
        api_key_env = _ask("Env var holding the API key (e.g. DEEPSEEK_API_KEY); "
                           "the key itself is never written to this file")
        model = _ask("Model name", "deepseek-chat")

    if not base_url or not model:
        raise ConfigError("base_url and model are mandatory -- setup needs both")

    def _gb(prompt: str, default: str) -> int:
        raw = _ask(prompt, default)
        try:
            value = int(raw)
        except ValueError:
            raise ConfigError(f"{prompt}: expected a whole number of GB, "
                              f"got {raw!r}")
        if value <= 0:
            raise ConfigError(f"{prompt}: must be greater than zero")
        return value

    vram_gb = _gb("GPU VRAM on the model server, in GB", "8")

    if scan:
        # The first listed model becomes the default profile; the rest are
        # appended below as their own profiles.
        model = scan_ids[0]
        base_url = scan_url
        tier = _guess_tier(model, {"model": model,
                                   "base_url": base_url}) or "medium"
        scan_extra = scan_ids[1:]
    else:
        tier = "hosted" if hosted else _ask(
            "Model size tier -- tiny (3-4B), small (~9B), medium (~14-27B), "
            "large (35B+)",
            "medium")
        if tier not in PRESETS:
            raise ConfigError(f"tier must be one of {', '.join(PRESET_TIERS)}, got {tier!r}")
        scan_extra = []

    lines = [
        'default_profile = "default"',
        "",
        "[profiles.default]",
        f"base_url = {_toml_literal(base_url)}",
        f"model    = {_toml_literal(model)}",
        f"tier     = {_toml_literal(tier)}",
    ]
    if api_key_env:
        lines.append(f"api_key_env = {_toml_literal(api_key_env)}")
    if hosted:
        lines.append('json_mode = "object"   # hosted APIs lack llama.cpp schemas')
    body = TEMPLATE.replace(
        '''[profiles.default]
# The fallback profile. Replace these with your server and model.
base_url = "http://localhost:1234/v1"
model    = "google/gemma-3-27b"
''',
        "[profiles.default]\n" + "\n".join(lines[3:]) + "\n")
    body = body.replace("vram_gb = 8\n", f"vram_gb = {vram_gb}\n", 1)
    # The starter selects the generated default profile explicitly; the
    # reference template documents "" (the built-in default) instead.
    body = body.replace('# default_profile = ""',
                        'default_profile = "default"', 1)
    # Fallback if the template shape changes: still write a valid file.
    if body == TEMPLATE:
        body = "\n".join(lines) + f"\n\n[universal]\nvram_gb = {vram_gb}\n"

    if scan_extra:
        from . import config_editor
        entries = [{"model": mid, "base_url": scan_url,
                    "server_label": scan_label,
                    "tier": _guess_tier(mid, {"model": mid,
                                               "base_url": scan_url}) or "medium",
                    "vram_gb": vram_gb} for mid in scan_extra]
        body = config_editor.upsert_profiles(body, entries)

    # Validate before touching the user's file.
    probe = p.with_suffix(".toml.setup-probe") if p.parent.exists() else \
        Path("pedacito-setup-probe.toml")
    try:
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text(body, encoding="utf-8")
        load(explicit=probe)
    finally:
        try:
            probe.unlink()
        except OSError:
            pass

    if p.exists():
        backup = p.with_name(p.name + ".bak")
        backup.write_bytes(p.read_bytes())
        say(f"(previous config saved to {backup})")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    say()
    say(f"Wrote {p}")
    if scan:
        say(f"  server   = {scan_label}  ({scan_url})")
        say(f"  profiles = {len(scan_ids)} model(s); default = {scan_ids[0]}")
        say(f"  vram_gb  = {vram_gb}")
    else:
        say(f"  base_url = {base_url}")
        say(f"  model    = {model}")
        say(f"  vram_gb  = {vram_gb}")
        say(f"  tier     = {tier}"
            + ("  (api_key_env set, json_mode=object)" if api_key_env else ""))
    say("Test it any time with:  pedacito config --check")
    return p


# Keys that belong to the USER's machine: which model server to reach, which
# model to send it, how much VRAM it has, and which profile answers for every
# project. They are mandatory in the user starter, and wrong in a project file.
_USER_SCOPE_KEYS = ('base_url = "http://localhost:1234/v1"',
                    'model    = "google/gemma-3-27b"',
                    "vram_gb = 8")

_PROJECT_HEADER = """\
# Pedacito project configuration.
#
# This file layers OVER the user config, so it only needs the settings that
# differ for this repository. The server, model, vram_gb and default_profile
# lines below are commented out on purpose: a project file that names them
# silently replaces the model the user picked, and its placeholder profile
# points at a server that does not exist here.
#
# Settings that run something are ignored until you read this file and run
# `pedacito trust`: hooks, mcp_servers, auto_verify, test_command, allow_serve,
# allow_lsp, lsp_servers, lsp_diagnostics_gate, api_oracle_exec, shadow_tests,
# the sandbox settings, and the capability toggles allow_shell, allow_write,
# allow_browser, allow_screenshots, enable_mcp and allow_mcp. They are shown
# commented out here: active defaults would warn on every load, and once trusted
# they would overrule the capabilities you granted at user scope.
# Uncomment only the ones this repository genuinely needs. Everything else in
# this file applies immediately.
#
"""


def is_project_config_path(path: Path) -> bool:
    """Whether `path` is where `load` would read a PROJECT config: one of the
    PROJECT_CONFIG_NAMES, or a `<proj>/.pedacito/config.toml` state-dir file.
    The user's own config.toml is compared against (not excluded by) the
    state-dir shape, so it keeps the user starter even if the user config
    dir were ever named `.pedacito`."""
    p = Path(path)
    if p.name in PROJECT_CONFIG_NAMES:
        return True
    if p.parent.name == ".pedacito":
        return p.resolve() != (_user_config_dir() / "config.toml").resolve()
    return False


def _is_exec_line(line: str) -> bool:
    """Whether a starter line assigns an EXEC_FIELDS setting."""
    if "=" not in line:
        return False
    return line.split("=", 1)[0].strip() in EXEC_FIELDS


def project_template() -> str:
    """`TEMPLATE` with the user-scope and execution-capable keys commented out
    and a project header, for writing a per-project starter. An active
    execution field at its default would warn on every load while untrusted,
    and would revoke a user-granted capability once the file is trusted."""
    out: list[str] = []
    for line in TEMPLATE.splitlines():
        if line.strip() in _USER_SCOPE_KEYS or _is_exec_line(line):
            out.append("# " + line)
        else:
            out.append(line)
    return _PROJECT_HEADER + "\n".join(out) + "\n"


def write_template(path: Path | None = None, force: bool = False) -> Path:
    """Write the starter template to `path` (default: USER_CONFIG); refuses to
    overwrite an existing file unless `force`. A project-scoped path gets the
    overrides-only form, never the user starter's server and profile."""
    p = path or USER_CONFIG
    if p.exists() and not force:
        raise ConfigError(f"{p} already exists; pass --force to overwrite")
    text = TEMPLATE
    if is_project_config_path(p):
        text = project_template()
        if USER_CONFIG.exists():
            print(f"[config] {p} is a project config: it overrides "
                  f"{USER_CONFIG}, so the server, model and profile lines are "
                  "left commented. Uncomment them only when this repository "
                  "truly needs its own model.", file=sys.stderr)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p
