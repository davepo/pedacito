"""Tool schemas and step validation.

``TOOL_HELP``, ``STEP_SCHEMA``, the action constants, the JSON-schema builder
used for grammar-constrained decoding, and the plain-text step parser.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from pathlib import Path

from .. import security

from ._common import _as_int as _as_int, _pkg_call as _pkg_call


TOOL_HELP = """\
read     - read exact lines of a file.       args: file, start, end
           (or set symbol and leave file empty: read that definition; a
            split definition's parts auto-merge; a class/module too big for
            the read budget comes back as a folded SKELETON: signatures +
            docstrings + [lines X-Y] pointers, then read one range)
grep     - regex or literal search. args: pattern, and optional file/dir/glob
           (pattern = an existing filename returns its references/imports;
            with semantic_search on, a no-hit grep falls back to hybrid
            BM25+embedding search over its top-50 candidates, RRF-merged)
find     - search indexed definitions by name, signature, or summary.
           args: pattern (a fragment like 'retry' or 'Server.start'). Hits
           carry exact line ranges; no regex, no source-text guessing
callers  - who calls a symbol, with the call sites, plus the files and tests
            a change to it can affect. args: symbol
context  - one reply with a definition's source, its class header, the
            signatures it calls, its callers and its tests. args: symbol
            (or file, for a file's card, importers and tests)
outline  - compact table of contents: every class, method and function in one
           file with its exact start-end line numbers, bodies omitted. A
           directory/glob lists file cards instead. args: file (a path, a
           symbol, or a directory/glob)
usages   - exact call sites and imports of a symbol across the repository,
           deduplicated to file:line, in one step. args: symbol
sessions - list/search what prior runs did.  args: pattern, optional file
diff     - what changed since Pedacito's last snapshot. args: optional file
git_diff - read-only `git status --short` plus a bounded working-tree diff
           (staged + unstaged) capped by max_read_tokens. args: optional file
diagnose - run the project's detected linter/typechecker. args: optional file
todo     - replace the task checklist shown in later prompts. args: content
           (one "- [ ]" / "- [x]" line per step; keep it short)
question - ask the USER one short clarifying question (interactive sessions
           only; use when the task is genuinely ambiguous). args: content
           (the question, with 2-3 numbered options if possible)
git      - read-only git: status, diff [path], log [-n N] [path], show REV,
           blame PATH. args: pattern (e.g. "log -n 5 src/app.py")
remember - save ONE durable fact about this project for future runs.
           args: content (a build command, a convention, a trap)
skill    - load a named procedure from the skills list. args: symbol
task     - hand a bounded read-only research question to a helper agent
           with a fresh window; returns a short digest. args: content
fetch    - URL to readable text (external, untrusted). args: pattern (URL)
fetch_url - Fetch and read the text content of an external http/https web
            page (harness tool; requires user permission when enable_web is
            off). args: url
web_search - Search the web for external documentation or information
            (harness tool; requires user permission when enable_web is off).
            args: query
mcp      - call an external MCP tool, prompt, or resource (opt-in). args:
           symbol (server/tool, prompt:server/name, or resource:server/uri),
           content (JSON arguments object)
serve    - manage background servers (opt-in). args: symbol (start, list,
           logs, stop), command (start) or file (name for logs/stop)
lsp      - exact language-server symbols/diagnostics (opt-in). args: symbol
           (definition, references, hover, diagnostics), file, start=line,
           end=column
api      - exact public signatures from a library the task names, read from
           static .pyi/.py/.d.ts declarations (never imports it). args:
           symbol (library name), pattern (optional symbol fragment)
rename   - mechanically rename ONE definition and its references in the
           files that import it (refuses ambiguous names). args: symbol (old
           name), to (new name)
rename_symbol - deterministic multi-file rename: every exact identifier
           token `old -> new` across project source (or the `file` and its
           importers); strings and comments are never touched, every changed
           file must still parse, nothing lands if one would break. args:
           symbol (old name), to (new name), optional file (scope)
codemod  - run one deterministic source recipe from the `codemod` catalog
           (list/preview/apply): add/remove import, print->logger, extract a
           constant, add annotation, add/remove parameter, wrap try/context,
           move symbol/file, replace deprecated, add re-export. args:
           operation (list|preview|apply), recipe (id from list), file
           (project-relative target), symbol (recipe target), options
           (JSON object of string values); list/preview never write, apply
           needs allow_write and the same policy/snapshot rules as a write.
write    - overwrite a whole file with text. args: file, content
append   - add text to the END of a file.    args: file, content
move     - rename/move one file.             args: file (old), to (new)
delete   - delete one file.                  args: file
undo     - revert what THIS task's write/append/move/delete actions did so
           far (or just one of their files): pre-task snapshots come back,
           files the task created go away. args: optional file
           (needs allow_write and backup)
run      - run one command, no shell pipes.  args: command
           (a quiet GUI/server is stopped after shell_idle_seconds)
run_test - run ONE scoped pytest check (argv only, no shell; sandboxed where
           a backend exists; tight timeout; compact, token-bounded output).
           args: target (a test file like tests/test_app.py, a node id like
           tests/test_app.py::test_save, or empty for the whole suite),
           filter (optional pytest -k expression selecting test names)
           (use it during investigation to read the LIVE traceback before
            writing an edit; needs enable_run_test_in_gather, or the user's
            permission through the broker when that setting is off)
screenshot - launch app, wait, capture screen; returns text analysis.
           args: command, start (seconds to wait), optional file (old shot)
           (needs allow_screenshots; launching a command also needs allow_shell)
browser  - open a web page in headless Chromium, interact, wait, capture it.
           args: command (URL, or a command that prints a localhost URL),
           pattern (optional "press Enter; hold Space 1.5; click #start;
           wait 2; eval <js>"; `hold <key> <sec>` keeps a key DOWN -- an
           instant press is invisible to fixed-timestep game loops;
           `eval` goes last and consumes the rest of the pattern; its result
           comes back clipped at 2000 chars -- resolve compact JSON),
           start (seconds to wait), optional file (old shot to compare)
           (needs allow_browser; launching a command also needs allow_shell)
           (a desktop screenshot cannot see a page that was never opened)
           (write/append/move/delete need allow_write; run and diagnose need
            allow_shell; mcp needs allow_mcp)
generate_image - draw one image and save it into the project. args: prompt
             (what to draw), file (optional output path), size (optional,
             e.g. "1024x1024"). Opt-in: needs an image profile and
             allow_image_gen (or the user's permission through the broker).
change_impact - bounded, cited blast radius for a symbol or file: definitions,
             callers, importers, and affected tests. args: symbol (and/or file)
failure_extraction - sanitized, cited failure classes, assertions, and registry
             repro commands from a saved log path or text. args: file (path) or
             pattern (log text), optional symbol (repro_key)
completion_evidence - requirement-to-diff/check completion verdict and remaining
             obligations. args: optional pattern (task/requirements)
recipe   - load a read-only evidence recipe checklist by name. args: symbol
done     - stop gathering; you have enough.  args: none"""

THINKING_LEVEL_OPTIONS = (
    "default", "off", "on", "low", "medium", "high", "xhigh")

_TASK_THINKING_DESCRIPTION = (
    "Optional thinking level override (default/off/on/low/medium/high/xhigh); "
    "overrides and works with <profile>-high/-medium/-low aliases."
)

# Field order is load-bearing: grammar-constrained decoding emits keys in
# schema order. By default `reasoning` is last, so a reply cut off by the token
# limit loses only the trailing note, not the action. With step_reasoning_first
# (schema_for) it is first: a cut inside it leaves no action (llm.chat_json
# re-asks), and a cut after it lands in an argument, which llm._cut_field names
# so agent.gather refuses the step.
STEP_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["read", "grep", "find", "callers", "context", "outline",
                     "usages", "sessions", "diff", "git", "git_diff",
                     "diagnose", "write", "append",
                     "move", "delete", "external_move", "external_delete",
                     "rename", "rename_symbol", "run",
                     "run_test",
                     "screenshot", "browser",
                     "todo",
                     "remember", "skill", "recipe", "change_impact",
                     "failure_extraction", "completion_evidence", "task",
                     "fetch", "fetch_url",
                     "web_search", "question", "mcp", "mcp_call", "lsp", "api",
                     "codemod", "done"],
        },
        "file": {"type": "string",
                 "description": "For read/write/append/move/delete/undo. For "
                                "outline, a file OR a directory/glob. For "
                                "grep, optionally a file, directory, or glob. "
                                "For diff or git_diff, optionally one file. For "
                                "screenshot/browser, an older screenshot to "
                                "compare. Empty otherwise.",
                 "maxLength": 200},
        "start": {"type": "integer",
                  "description": "For read, or screenshot/browser wait seconds. "
                                 "0 otherwise."},
        "end": {"type": "integer", "description": "For read. 0 otherwise."},
        "pattern": {"type": "string",
                    "description": "For grep: regex, or plain text if it is not "
                                   "valid regex. For find: a name/signature/"
                                   "summary fragment. For git: the git "
                                   "arguments. For fetch: the URL. For browser: optional "
                                   "actions like 'press Enter; hold Space 1.5; "
                                   "click #start; wait 2; eval <js>' -- hold "
                                   "keeps a key DOWN for N seconds (an instant "
                                   "press is invisible to fixed-timestep game "
                                   "loops); eval goes LAST and consumes "
                                   "the rest (semicolons allowed inside); its "
                                   "RESULT is reported clipped at 2000 chars, "
                                   "so resolve compact or aggregated JSON. "
                                   "Empty otherwise.",
                    # Constrained sampling force-closes a string AT maxLength
                    # (valid JSON, no truncation flag), so a cap shorter than
                    # a real eval silently runs a fragment. agent.gather
                    # refuses to dispatch a payload arriving at exactly its cap.
                    "maxLength": 2000},
        "symbol": {"type": "string",
                   "description": "For callers/context/usages/rename/"
                                  "rename_symbol (old "
                                  "name); or for read when file "
                                  "is empty (reads that definition). For "
                                  "skill: the skill name. For mcp: "
                                  "server/tool, or server to list its tools. "
                                  "Empty otherwise.",
                   "maxLength": 200},
        "recipe": {"type": "string",
                   "description": "For codemod: the catalog recipe id from "
                                  "operation=list (for example add_import). "
                                  "Empty otherwise.",
                   "maxLength": 80},
        "operation": {"type": "string",
                      "description": "For codemod: list, preview or apply. "
                                     "Preview and list never write; apply "
                                     "needs allow_write. Empty otherwise.",
                      "maxLength": 20},
        "options": {"type": "string",
                    "description": "For codemod: a JSON object of string "
                                   "option values, e.g. {\"module\": "
                                   "\"os\"}; use operation=list for each "
                                   "recipe's option names. Empty otherwise.",
                    "maxLength": 4000},
        "url": {"type": "string",
                "description": "For fetch_url: the exact http(s) URL to read. "
                               "Empty otherwise.",
                "maxLength": 500},
        "query": {"type": "string",
                  "description": "For web_search: the search query. Empty "
                                 "otherwise.",
                  "maxLength": 300},
        "server": {"type": "string",
                   "description": "For mcp_call: the configured MCP server "
                                  "name, exactly as listed in MCP TOOLS. "
                                  "Empty otherwise.",
                   "maxLength": 100},
        "tool": {"type": "string",
                 "description": "For mcp_call: the tool name from the MCP "
                                "TOOLS block. Empty otherwise.",
                 "maxLength": 120},
        "arguments": {"type": "string",
                      "description": "For mcp_call: a JSON object of the "
                                     "tool's arguments. Empty otherwise.",
                      "maxLength": 4000},
        "code": {"type": "string",
                 "description": "For mcp_code: a small sandboxed Python "
                                "snippet (AST-whitelisted) that chains and "
                                "filters MCP tool calls via mcp.search(query, "
                                "limit=4) and mcp.call(server, tool, "
                                "args=None), plus json_loads/json_dumps and "
                                "pure builtins; print(...) lines or a final "
                                "`result` variable become the observation. "
                                "Empty otherwise.",
                 "maxLength": 8000},
        "target": {"type": "string",
                   "description": "For run_test: the pytest file (e.g. "
                                  "tests/test_app.py) or node id (e.g. "
                                  "tests/test_app.py::test_save) to run; "
                                  "empty runs the whole suite. Empty "
                                  "otherwise.",
                   "maxLength": 200},
        "filter": {"type": "string",
                   "description": "For run_test: an optional pytest -k "
                                  "expression (e.g. 'save or retry'). Empty "
                                  "otherwise.",
                   "maxLength": 120},
        "to": {"type": "string",
               "description": "For move/external_move: new path. For "
                                "rename/rename_symbol: new name. Empty "
                                "otherwise.",
               "maxLength": 200},
        "command": {"type": "string",
                    "description": "For run/screenshot: executable and "
                                   "arguments, e.g. 'pytest -q'; <= 300 chars, "
                                   "single argv command, no shell pipes/&&. "
                                   "For browser: URL or command that prints "
                                   "one. Empty otherwise.",
                    "maxLength": 300},
        "background": {"type": "boolean",
                       "description": "For run: start the command as a "
                                      "task-scoped background job instead of "
                                      "waiting for it. False otherwise."},
        "job_id": {"type": "string",
                   "description": "For run: the id of a previously started "
                                  "background job (with job_action=status or "
                                  "stop). Empty otherwise.",
                   "maxLength": 64},
        "job_action": {"type": "string",
                       "description": "For run: 'start', 'status' or 'stop' "
                                      "to drive a background command job. "
                                      "Empty for a normal foreground run.",
                       "maxLength": 16},
        "content": {"type": "string",
                    "description": "For write/append: file text. The harness "
                                   "splits an oversized payload into chunked "
                                   "write/append calls itself; never minify or "
                                   "compress code to fit. For todo: the full "
                                   "checklist, one '- [ ]'/'- [x]' line per "
                                   "step. For remember: the fact. For task: "
                                   "the question. For mcp: a JSON object of "
                                   "tool arguments. Empty otherwise.",
                    # 8000 is the largest value that keeps STEP_SCHEMA a
                    # "step-style" schema in LLMClient._schema_has_big_fields
                    # (it used to force-close at 6000, turning a long write
                    # into a silent partial payload). A longer payload is now
                    # chunked by dispatch() or continued as a suffix.
                    "maxLength": 8000},
        "prompt": {"type": "string",
                   "description": "For generate_image: what to draw. Empty "
                                  "otherwise.",
                   "maxLength": 2000},
        "size": {"type": "string",
                 "description": "For generate_image: optional size, e.g. "
                                "\"1024x1024\". Empty otherwise.",
                 "maxLength": 40},
        "role": {"type": "string",
                 "enum": ["", "explore", "general", "verifier"],
                 "description": "For task: optional subagent role "
                                "(explore, general, verifier). Empty defaults "
                                "to explore."},
        "profile": {"type": "string",
                    "description": "For task: optional exact profile name "
                                   "from PROFILES (or <profile>-high/"
                                   "-medium/-low alias). Empty uses default.",
                    "maxLength": 120},
        "model": {"type": "string",
                  "description": "For task: optional model ID or profile "
                                 "reference alias for `profile`.",
                  "maxLength": 160},
        "thinking_level": {"type": "string",
                           "description": "For task: " + _TASK_THINKING_DESCRIPTION,
                           "maxLength": 20},
        "evidence_scope": {
            "type": "array",
            "items": {"type": "string", "maxLength": 200},
            "description": "For task: optional disjoint path/glob partition "
                           "enforced on the child.",
        },
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "role": {"type": "string",
                             "enum": ["explore", "general", "verifier"]},
                    "content": {"type": "string", "maxLength": 4000},
                    "brief": {"type": "string", "maxLength": 4000},
                    "profile": {"type": "string", "maxLength": 120},
                    "model": {"type": "string", "maxLength": 160},
                    "thinking_level": {"type": "string", "maxLength": 20},
                    "evidence_scope": {
                        "type": "array",
                        "items": {"type": "string", "maxLength": 200},
                    },
                    "session_id": {"type": "string", "maxLength": 120},
                },
                "additionalProperties": False,
            },
            "description": "For task: optional batched fan-out list of "
                           "subagent specs.",
        },
        "session_id": {"type": "string",
                       "description": "For task: optional child session ID "
                                      "to continue.",
                       "maxLength": 120},
        "reasoning": {
            "type": "string",
            "description": "Under 15 words: what you still need. Not a plan.",
            "maxLength": 160,
        },
    },
    # Flat + all-required keeps the grammar simple for small models.
    # `content`'s maxLength MUST stay below llm._BIG_FIELD_MIN (8000): that
    # threshold marks a schema "step-style" (a salvaged action is accepted)
    # rather than "answer-style" (cut mid-content => partial). llm.chat_json
    # records which field a cut landed in (`truncated_field`) and agent.gather
    # refuses to dispatch a step whose payload was cut. File-size limits are
    # enforced by max_write_lines in dispatch(), not here.
    "required": ["action", "file", "start", "end", "pattern", "symbol",
                 "to", "command", "content", "reasoning"],
    "additionalProperties": False,
}

WRITE_ACTION = "write"
APPEND_ACTION = "append"
MOVE_ACTION = "move"
DELETE_ACTION = "delete"
EXTERNAL_MOVE_ACTION = "external_move"
EXTERNAL_DELETE_ACTION = "external_delete"
UNDO_ACTION = "undo"
RUN_ACTION = "run"
RUN_TEST_ACTION = "run_test"
SCREENSHOT_ACTION = "screenshot"
BROWSER_ACTION = "browser"
DIFF_ACTION = "diff"
GIT_DIFF_ACTION = "git_diff"
USAGES_ACTION = "usages"
DIAGNOSE_ACTION = "diagnose"
TODO_ACTION = "todo"
MCP_ACTION = "mcp"
MCP_CALL_ACTION = "mcp_call"
MCP_CODE_ACTION = "mcp_code"
FETCH_URL_ACTION = "fetch_url"
WEB_SEARCH_ACTION = "web_search"
GENERATE_IMAGE_ACTION = "generate_image"
API_ACTION = "api"
CODEMOD_ACTION = "codemod"
WRITE_ACTIONS = (WRITE_ACTION, APPEND_ACTION)
MUTATING_ACTIONS = WRITE_ACTIONS + (
    MOVE_ACTION, DELETE_ACTION, EXTERNAL_MOVE_ACTION,
    EXTERNAL_DELETE_ACTION, UNDO_ACTION)

# Binary asset extensions a text `write`/`append` can never legitimately
# produce (WP-8103): a model writing "placeholder text" into a .png/.wasm/.pdf
# corrupts a binary asset the task asked for. Text writes to these are refused;
# use the binary-producing tool (e.g. `generate_image`) instead.
BINARY_ASSET_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".ico", ".gif", ".bmp",
    ".wav", ".mp3", ".ogg", ".flac", ".pdf", ".zip", ".wasm",
    ".ttf", ".otf", ".woff", ".woff2",
})

# Always-on navigation actions. Dynamic tool pruning never removes these:
# a small model must always be able to read, locate, outline and check usages.
CORE_ACTIONS = frozenset({
    "read", "grep", "find", "callers", "context", "outline", "usages",
    "sessions", "todo", "done",
})

# The built-in web tools enter the schema when `enable_web` is on OR the task
# text itself reaches for the web (a URL, or a web-intent word). While
# `enable_web` is off every call still goes through the human permission
# broker, so offering the actions on an intent match costs nothing.
_WEB_PROMPT_RE = re.compile(r"(?:https?://|www\.)|\b(?:fetch|website|web|url|"
                            r"online|search|docs|documentation|summarize)\b",
                            re.I)

# The scoped `run_test` action: offered whenever the repository has tests or
# the task text reaches for one. The offer costs nothing; the safety lives in
# the tool itself (no shell, workspace-validated target, tight timeout).
_RUN_TEST_PROMPT_RE = re.compile(
    r"\b(?:test|tests|testing|pytest|fail|fails|failed|failure|bug|bugs|"
    r"fix|fixes|fixing|error|errors|traceback|tracebacks|reproduce|"
    r"reproduction|broken|assert|assertion|regression|repro)\b", re.I)

# The deterministic codemod action is offered only on paths that ask for a
# mechanical source transformation: adding a tool to every schema would grow
# the gather prompt (and change its prefix) for tasks that never touch one.
# Matching is case-insensitive and deliberately broad enough to catch the
# recipe vocabulary a user actually writes.
_CODEMOD_PROMPT_RE = re.compile(
    r"\b(?:codemod|recipe|refactor|mechanical(?:ly)?|ast|"
    r"imports?|from[- ]import|annotation|annotate|type hints?|"
    r"constants?|extract|deprecat(?:e|ed|ion)|re-?exports?|"
    r"parameters?|arguments?|signature|"
    r"print|prints|logging|logger|"
    r"try[/ ]except|exception handling|context manager|"
    r"move (?:a )?(?:symbol|function|method|class|file)|"
    r"wrap (?:a |the )?(?:function|method|body))\b", re.I)

# Optional/specialized actions and the prompt words that justify keeping
# them even when the repository's stats call them unused. Matching is
# case-insensitive. An action absent here is never auto-pruned.
_PRUNE_TRIGGERS = {
    "diff": re.compile(r"\b(diff|snapshot|uncommitted|working tree|"
                       r"recent change|what changed|review)\b", re.I),
    "git": re.compile(r"\b(git|commit|branch|history|blame|log|checkout|"
                      r"merge|rebase)\b", re.I),
    GIT_DIFF_ACTION: re.compile(r"\b(git|uncommitted|diff|working tree|"
                                 r"staged|commit|review|recent change|"
                                 r"what changed)\b", re.I),
    "diagnose": re.compile(r"\b(lint|linter|typecheck|type check|diagnose|"
                           r"diagnostic|ruff|mypy|pyflakes|flake8)\b", re.I),
    "run": re.compile(r"\b(run|test|tests|pytest|build|execute|command|"
                      r"make|npm|cargo|go test)\b", re.I),
    RUN_TEST_ACTION: _RUN_TEST_PROMPT_RE,
    "serve": re.compile(r"\b(serve|server|port|localhost|dev server|"
                        r"background process)\b", re.I),
    "remember": re.compile(r"\b(remember|memory|convention|landmine|note)\b",
                           re.I),
    "skill": re.compile(r"\b(skill|procedure|playbook|workflow)\b", re.I),
    "task": re.compile(r"\b(subagent|sub-agent|delegate|research|"
                       r"helper agent)\b", re.I),
    "fetch": re.compile(r"(https?://|www\.|\b(url|web|website|fetch|"
                        r"download|http|endpoint)\b)", re.I),
    FETCH_URL_ACTION: _WEB_PROMPT_RE,
    WEB_SEARCH_ACTION: _WEB_PROMPT_RE,
    "question": re.compile(r"\b(question|clarify|ambiguous|ask the user)\b",
                           re.I),
    "mcp": re.compile(r"\b(mcp|external tool|model context protocol)\b", re.I),
    MCP_CALL_ACTION: re.compile(r"\b(mcp|external tool|model context "
                                r"protocol|plugin|connector)\b", re.I),
    MCP_CODE_ACTION: re.compile(r"\b(mcp|codemode|chain|filter|external "
                                r"tool|model context protocol)\b", re.I),
    "lsp": re.compile(r"\b(lsp|language server|go to definition|references|"
                      r"hover|diagnostics)\b", re.I),
    "screenshot": re.compile(r"\b(screenshot|screen capture|capture the "
                             r"screen|desktop)\b", re.I),
    "browser": re.compile(r"\b(browser|web page|website|url|http|localhost|"
                          r"headless|chromium)\b", re.I),
    CODEMOD_ACTION: _CODEMOD_PROMPT_RE,
}

# BUG-015: words that name verification/command execution beyond the `run`
# trigger's own vocabulary ("verify the build", "check it compiles"). A Complex
# sub-task that names these keeps `run` exposed when allow_shell is on.
_RUN_VERIFY_RE = re.compile(
    r"\b(verify|verification|validate|check|smoke|compile|build|test|tests|"
    r"pytest|execute|command|run)\b", re.I)


def _prune_optional_actions(cfg, actions: list[str], *,
                            force: tuple[str, ...] = (),
                            pruned: list[str] | None = None,
                            forced: list[str] | None = None) -> list[str]:
    """Drop enabled-but-stale optional actions from the prompt schema.

    A tool is pruned only when dynamic_tool_pruning is on, the repository has
    reached the task threshold, the tool has gone unused that long, and the
    current task text contains none of its trigger words. Core actions are
    never candidates; config-disabled actions are already absent.

    `force` (the task's `--allow-tool` names) keeps a pruned action; it never
    touches anything else. `pruned` and `forced` collect what was removed and
    what was kept only because of `force`, for the inspector.
    """
    if not getattr(cfg, "dynamic_tool_pruning", True):
        return actions
    root = getattr(cfg, "_root", None)
    if not root:
        return actions
    threshold = max(1, int(getattr(cfg, "tool_prune_after_tasks", 10) or 10))
    prompt = str(getattr(cfg, "_task_text", "") or "")
    from .. import memory
    kept: list[str] = []
    for action in actions:
        if action in CORE_ACTIONS or action not in _PRUNE_TRIGGERS:
            kept.append(action)
            continue
        if action == RUN_TEST_ACTION and _repo_has_tests(cfg):
            # The repository HAS tests: a stale usage counter must not hide
            # the one tool that turns a guess about a failure into evidence.
            kept.append(action)
            continue
        if action == "task" and (
                bool(getattr(cfg, "allow_subagents", False))
                or getattr(cfg, "_delegation_plan", None) is not None) \
                and security.permission_broker_active():
            # WP-91001B: in a live GUI/Desktop broker run an explicit
            # allow_subagents delegation grant must stay visible across
            # stale-usage pruning. Bare headless/two-phase configs keep the
            # historical pruning behavior (test_dynamic_tool_pruning_*).
            kept.append(action)
            continue
        if action == "run" and getattr(cfg, "allow_shell", False) and (
                getattr(cfg, "_auto_step", 0)
                or _RUN_VERIFY_RE.search(prompt)):
            # BUG-015: a Complex/Auto sub-task (`new --complex`) with
            # allow_shell on must keep `run` exposed -- the autonomous loop
            # needs it to execute the project's verification commands, and a
            # stale usage counter (or a sub-task whose text names verification
            # rather than "run"/"test") must not silently drop it. Policy still
            # gates execution; this only keeps the schema honest.
            kept.append(action)
            continue
        if action == MCP_CALL_ACTION and _mcp_call_offered(cfg):
            # The offer IS a per-task relevance match against the servers'
            # real tool listings: a stale usage counter must not hide it.
            kept.append(action)
            continue
        if action == MCP_CODE_ACTION and _mcp_code_offered(cfg):
            # Codemode is an explicit user opt-in; a stale usage counter must
            # not silently hide it once it is configured.
            kept.append(action)
            continue
        if memory.tool_unused_tasks(root, action) < threshold:
            kept.append(action)
            continue
        if _PRUNE_TRIGGERS[action].search(prompt):
            kept.append(action)
            continue
        # stale and untriggered: omit its schema and its help entry, unless
        # the task explicitly allows it (--allow-tool)
        if action in force:
            kept.append(action)
            if forced is not None:
                forced.append(action)
            continue
        if pruned is not None:
            pruned.append(action)
    return kept


def _skills_exist(cfg) -> bool:
    if not getattr(cfg, "use_skills", True):
        return False
    root = getattr(cfg, "_root", None)
    if not root:
        return True            # bundled starters are always there
    from .. import skills
    return bool(skills.names(root, cfg))


def _repo_has_tests(cfg) -> bool:
    """True when the project visibly has tests: a `tests/` or `test/`
    directory, or a top-level `test_*.py` / `*_test.py` / `*.test.js` /
    `*.spec.js` file. Cheap and bounded (no full walk); it only answers the
    question "does run_test have anything to run?"."""
    root = getattr(cfg, "_root", None)
    if not root:
        return False
    try:
        p = Path(str(root))
        if (p / "tests").is_dir() or (p / "test").is_dir():
            return True
        for pat in ("test_*.py", "*_test.py", "*.test.js", "*.spec.js",
                    "*.test.mjs", "tests/test_*.py"):
            if next(p.glob(pat), None) is not None:
                return True
    except OSError:
        return False
    return False


def _run_test_offered(cfg) -> bool:
    """`run_test` enters the schema when the repo has tests OR the task text
    reaches for one (a bug/fix/fail/error/traceback/reproduce/broken task).
    Offering is not permission: at runtime the tool validates the target,
    execs pytest with no shell, and routes through the permission broker
    when enable_run_test_in_gather is off."""
    if _repo_has_tests(cfg):
        return True
    return bool(_RUN_TEST_PROMPT_RE.search(
        str(getattr(cfg, "_task_text", "") or "")))


def _codemod_offered(cfg) -> bool:
    """`codemod` enters the schema only when the task asks for a mechanical
    source transformation. Offering is not permission: `list`/`preview` are
    read-only, and `apply` still needs allow_write plus the write policy
    (and its snapshots) at call time. Tasks that never mention a recipe keep
    the previous schema and prompt byte-for-byte."""
    return bool(_CODEMOD_PROMPT_RE.search(
        str(getattr(cfg, "_task_text", "") or "")))


def _mcp_relevant_tools(cfg) -> list[dict]:
    """The named-server MCP tools that match the current task, capped by
    the tier-aware active-tool budget (``mcp.active_tool_cap(cfg)``: 4 for
    <=14b, 6 for 15b-39b, 8 for 40b+/hosted). The full listing is cached for
    the session inside mcp.py; this only filters it against the task text.
    Servers that are down contribute nothing (5s listing budget each, first
    time only)."""
    if not getattr(cfg, "enable_mcp", True):
        return []
    from .. import mcp
    try:
        if not mcp.named_servers(cfg):
            return []
        descriptors = mcp.list_mcp_tools(cfg)
    except Exception:
        return []
    return mcp.relevant_tools(descriptors,
                              str(getattr(cfg, "_task_text", "") or ""),
                              limit=mcp.active_tool_cap(cfg))


def _mcp_call_offered(cfg) -> bool:
    """`mcp_call` enters the schema only when the run has named MCP servers
    AND at least one of their listed tools matches the current task: the
    model never sees an external-tool channel the task cannot need. The
    per-server listing is cached for the session, so a task change costs only
    cheap text matching."""
    if not getattr(cfg, "dynamic_tool_pruning", True):
        # Pruning off: offer whenever named servers are configured.
        if not getattr(cfg, "enable_mcp", True):
            return False
        from .. import mcp
        try:
            return bool(mcp.named_servers(cfg))
        except Exception:
            return False
    return bool(_mcp_relevant_tools(cfg))


def _mcp_code_offered(cfg) -> bool:
    """`mcp_code` enters the schema only when the sandboxed codemode is opted
    in (`mcp_codemode`), MCP is enabled, and at least one named server is
    configured. OFF by default: the schema and prompt stay byte-identical."""
    if not getattr(cfg, "enable_mcp", True):
        return False
    if not getattr(cfg, "mcp_codemode", False):
        return False
    from .. import mcp
    try:
        return bool(mcp.named_servers(cfg))
    except Exception:
        return False


def _image_gen_offered(cfg) -> bool:
    """`generate_image` enters the schema only when an image profile is
    configured AND the tool is opted in (`allow_image_gen`) or a live
    permission broker can approve each call. With no image profile the schema
    stays byte-identical to before image support existed."""
    try:
        from .. import imagegen
        if not imagegen.has_image_profile(cfg):
            return False
    except Exception:
        return False
    if getattr(cfg, "allow_image_gen", False):
        return True
    return security.permission_broker_active()


def _api_offered(cfg) -> bool:
    """`api` enters the schema only when the task text names a library that
    the project's own manifests declare exactly. That keeps the default
    schema and prompt byte-identical on every path that does not ask for an
    external API. Reading manifests is static; it never executes a manager."""
    root = getattr(cfg, "_root", None) or getattr(cfg, "root", None)
    task = str(getattr(cfg, "_task_text", "") or "")
    if not root or not task.strip():
        return False
    try:
        from .. import api_oracle
        return bool(api_oracle.named_libraries(Path(root), task))
    except Exception:
        return False


def api_injection(cfg) -> str:
    """A bounded named-library API block for the gather prompt, or ''.

    The block is built only from exact task-named libraries, and only from the
    static index (`.pyi`/`.py`/`.d.ts`), so prompt assembly never executes a
    package or a toolchain. Tasks that name no declared dependency are
    untouched."""
    root = getattr(cfg, "_root", None) or getattr(cfg, "root", None)
    task = str(getattr(cfg, "_task_text", "") or "")
    if not root or not task.strip():
        return ""
    try:
        from .. import api_oracle
        return api_oracle.injection(Path(root), task, cfg)
    except Exception:
        return ""


def mcp_injection(cfg) -> str:
    """The compact MCP TOOLS block for the gather prompt: the relevant named
    tools' one-line signatures (server.name(args) -- summary), or '' when
    `mcp_call` is not offered. The model may only call what it is shown, so
    this list IS the pruning: everything else on the server is invisible."""
    descs = _mcp_relevant_tools(cfg)
    if not descs:
        return ""
    from .. import mcp
    lines = ["MCP TOOLS (call with action=mcp_call, server=<server name>, "
             "tool=<tool name>, arguments=<JSON object>):"]
    lines += [mcp.compact_line(d) for d in descs]
    return "\n".join(lines)


def reasoning_first(cfg) -> bool:
    """True when the step schema puts `reasoning` before the action. Only an
    explicit True (the user's, or a model card's) turns it on."""
    return getattr(cfg, "step_reasoning_first", None) is True


# Per-field description fragments, keyed by the action(s) they describe, plus a
# tail that always applies. schema_for rebuilds each field's description from
# only the fragments whose actions are in the final enum: under native tool
# mode the whole description is sent as a tool definition, so a disabled tool's
# argument advice (browser, fetch, MCP, ...) is pure distraction that can steer
# a small model toward actions it is not allowed to use.
_FIELD_ACTION_FRAGMENTS = {
    "file": [
        (("read",), "For read."),
        (("write", "append", "move", "delete", "undo",
          "external_move", "external_delete"),
         "For write/append/move/delete/undo/external_move/external_delete."),
        (("rename_symbol",),
         "For rename_symbol, optionally scope to that file and importers."),
        (("outline",), "For outline, a file OR a directory/glob."),
        (("grep",), "For grep, optionally a file, directory, or glob."),
        (("diff",), "For diff, optionally one file."),
        (("git_diff",), "For git_diff, optionally one file."),
        (("screenshot", "browser"),
         "For screenshot/browser, an older screenshot to compare."),
        (("generate_image",),
         "For generate_image, the output image path (defaults to "
         ".pedacito/images/)."),
        (("codemod",),
         "For codemod, the project-relative source file the recipe targets."),
    ],
    "start": [
        (("read",), "For read."),
        (("screenshot", "browser"), "For screenshot/browser, wait seconds."),
    ],
    "pattern": [
        (("grep",), "For grep: regex, or plain text if it is not valid regex."),
        (("find",), "For find: a name/signature/summary fragment."),
        (("git",), "For git: the git arguments."),
        (("fetch",), "For fetch: the URL."),
        (("api",),
         "For api: an optional public symbol or fragment to look up."),
        (("browser",),
         "For browser: optional actions like 'press Enter; hold Space 1.5; "
         "click #start; wait 2; eval <js>' -- hold keeps a key DOWN for N "
         "seconds (an instant press is invisible to fixed-timestep game "
         "loops); eval goes LAST and consumes the rest (semicolons allowed "
         "inside); its RESULT is reported clipped at 2000 chars, so resolve "
         "compact or aggregated JSON."),
    ],
    "symbol": [
        (("callers", "context", "usages", "rename", "rename_symbol"),
         "For callers/context/usages/rename/rename_symbol (old name);"),
        (("read",), "or for read when file is empty (reads that definition)."),
        (("skill",), "For skill: the skill name."),
        (("mcp",), "For mcp: server/tool, or server to list its tools."),
        (("api",),
         "For api: the exact library name from the task (or the library "
         "whose API you need)."),
        (("codemod",),
         "For codemod: the recipe's target symbol (empty when the recipe "
         "ignores it)."),
    ],
    "command": [
        (("run", "screenshot"),
         "For run/screenshot: executable and arguments, e.g. 'pytest -q'; "
         "<= 300 chars, single argv command, no shell pipes/&&."),
        (("browser",),
         "For browser: URL or command that prints one; <= 300 chars, single "
         "argv command, no shell pipes/&&."),
    ],
    "content": [
        (("write", "append"),
         "For write/append: file text; oversized payloads are chunked."),
        (("todo",), "For todo: the full checklist, one '- [ ]'/'- [x]' line "
                    "per step."),
        (("remember",), "For remember: the fact."),
        (("task",), "For task: the question."),
        (("mcp",), "For mcp: a JSON object of tool arguments."),
    ],
    "target": [
        ((RUN_TEST_ACTION,),
         "For run_test: the pytest file (tests/test_app.py) or node id "
         "(tests/test_app.py::test_save) to run; empty runs the suite."),
    ],
    "filter": [
        ((RUN_TEST_ACTION,),
         "For run_test: an optional pytest -k expression selecting test "
         "names (e.g. 'save or retry')."),
    ],
}
_FIELD_DESCRIPTION_TAILS = {
    "file": "Empty otherwise.",
    "start": "0 otherwise.",
    "pattern": "Empty otherwise.",
    "symbol": "Empty otherwise.",
    "command": "Empty otherwise.",
    "content": "Empty otherwise.",
    "target": "Empty otherwise.",
    "filter": "Empty otherwise.",
}


def _prune_descriptions(schema: dict, actions: list[str]) -> None:
    """Rebuild each prunable field's description from the fragments whose
    actions are enabled, plus the field's tail. Fields not listed keep the
    base STEP_SCHEMA wording (they only describe always-on actions)."""
    enabled = set(actions)
    for field, fragments in _FIELD_ACTION_FRAGMENTS.items():
        prop = schema.get("properties", {}).get(field)
        if not prop:
            continue
        kept = [frag for acts, frag in fragments if enabled & set(acts)]
        desc = " ".join(kept)
        tail = _FIELD_DESCRIPTION_TAILS.get(field, "")
        if tail:
            desc = (desc + " " + tail) if desc else tail
        prop["description"] = desc


def build_gather_json_schema(allowed_actions: list[str],
                             step_reasoning_first: bool, *,
                             compact: bool = False,
                             drop: set | None = None,
                             extended_task: bool = False) -> dict:
    """A strict, compact JSON Schema for the gather tool loop (and plan
    calls): the `action` enum lists EXACTLY the active tools -- the pruned
    set schema_for computes per task -- so an engine-level grammar (llm.py's
    response_format json_schema, strict) can only ever sample a well-formed
    step whose action is currently allowed. Zero syntax retries.

    Field order is load-bearing: grammar-constrained decoding emits keys in
    schema order. The step's thought field (`reasoning`) is LAST by default,
    so a reply cut off by the token limit loses only the trailing note. With
    `step_reasoning_first` it moves FIRST: the model states what it needs
    before committing to an action; a cut inside it leaves no action
    (llm.chat_json re-asks) and a cut after it lands in an argument, which
    llm._cut_field names so agent.gather refuses the step.

    Flat + all-required keeps the grammar simple for small models; the
    maxLength caps are load-bearing for agent.gather's cut-off refusal and
    must stay below llm._BIG_FIELD_MIN for `content` (see STEP_SCHEMA).

    `drop` overrides which argument fields are removed (schema_for passes the
    set derived from the tool opt-ins, keeping default schemas byte-identical
    for the server prompt cache). None derives it from `allowed_actions`:
    no move/rename action drops `to`, and no command-taking action drops
    `command`.
    """
    actions = list(allowed_actions or [])
    enabled = set(actions)
    schema = copy.deepcopy(STEP_SCHEMA)
    schema["properties"]["action"]["enum"] = actions
    if drop is None:
        drop = set()
        if not enabled & {"move", "rename", "rename_symbol",
                          "external_move"}:
            drop.add("to")
        if not enabled & {"run", "diagnose", "serve", "screenshot",
                          "browser"}:
            drop.add("command")
    required = ["action", "file", "start", "end", "pattern", "symbol",
                "reasoning"]
    for key in drop:
        schema["properties"].pop(key, None)
    _prune_descriptions(schema, actions)
    for key in ("content", "to", "command"):
        if key not in drop:
            required.append(key)
    if compact:
        # Experimental: only `action` and `reasoning` stay required, so empty
        # unused fields may be omitted (saves ~20-40 output tokens per step).
        required = ["action", "reasoning"]
    ordered = ["action", "file", "start", "end", "pattern", "symbol",
               "to", "command", "content", "reasoning"]
    if FETCH_URL_ACTION in actions or WEB_SEARCH_ACTION in actions:
        # `url`/`query` join the flat all-required field set only while a web
        # action is actually in this schema; otherwise the properties filter
        # below drops them and default schemas stay byte-identical.
        ordered = ordered[:ordered.index("symbol") + 1] \
            + ["url", "query"] + ordered[ordered.index("symbol") + 1:]
        if not compact:
            required += ["url", "query"]
    if RUN_TEST_ACTION in actions:
        # `target`/`filter` join the flat field set only while run_test is in
        # this schema (same byte-identical-default rule as url/query).
        ordered = ordered[:ordered.index("symbol") + 1] \
            + ["target", "filter"] + ordered[ordered.index("symbol") + 1:]
        if not compact:
            required += ["target", "filter"]
    if MCP_CALL_ACTION in actions:
        # `server`/`tool`/`arguments` join the flat field set only while the
        # named-server `mcp_call` action is in this schema (same byte-
        # identical-default rule as url/query and target/filter).
        ordered = ordered[:ordered.index("symbol") + 1] \
            + ["server", "tool", "arguments"] \
            + ordered[ordered.index("symbol") + 1:]
        if not compact:
            required += ["server", "tool", "arguments"]
    if MCP_CODE_ACTION in actions:
        # `code` joins the flat field set only while the sandboxed codemode
        # action is opted in (same byte-identical-default rule).
        ordered = ordered[:ordered.index("symbol") + 1] \
            + ["code"] + ordered[ordered.index("symbol") + 1:]
        if not compact:
            required += ["code"]
    if GENERATE_IMAGE_ACTION in actions:
        # `prompt`/`size` join the flat field set only while the opt-in
        # `generate_image` action is in this schema (same byte-identical-
        # default rule as the other conditional fields).
        ordered = ordered[:ordered.index("symbol") + 1] \
            + ["prompt", "size"] \
            + ordered[ordered.index("symbol") + 1:]
        if not compact:
            required += ["prompt", "size"]
    if CODEMOD_ACTION in actions:
        # `recipe`/`operation`/`options` join the flat field set only while
        # the task asks for a codemod; the default schema stays byte-identical.
        ordered = ordered[:ordered.index("symbol") + 1] \
            + ["recipe", "operation", "options"] \
            + ordered[ordered.index("symbol") + 1:]
        if not compact:
            required += ["recipe", "operation", "options"]
    if extended_task and "task" in actions:
        # Extended multi-role `task` fields enter ONLY when multi-role
        # delegation is active on non-compact tiers, and stay OPTIONAL so
        # legacy single-string `content` calls remain 100% valid while
        # tiny/small/default schemas stay byte-identical (Gate 4).
        ordered = ordered[:ordered.index("reasoning")] \
            + ["role", "profile", "model", "thinking_level", "evidence_scope",
               "tasks", "session_id"] \
            + ordered[ordered.index("reasoning"):]
    if step_reasoning_first:
        ordered = ["reasoning"] + [k for k in ordered if k != "reasoning"]
        schema["properties"]["reasoning"]["description"] = (
            "Under 20 words: what you need next and why this action.")
    schema["properties"] = {k: schema["properties"][k] for k in ordered
                            if k in schema["properties"]}
    schema["required"] = [k for k in ordered if k in required]
    return schema


def _lean_offer_rows(cfg, core) -> list[tuple[str, str | None]]:
    """The lean profile's 4-tool core: `read` and `done` always present,
    `write` gated by allow_write, `run` gated by allow_shell. The schema and
    the inspector read this same table, so neither can offer a tool the lean
    core excludes. `task` joins the core when delegation is enabled."""
    allow_write = bool(getattr(cfg, "allow_write", False))
    allow_shell = bool(getattr(cfg, "allow_shell", False))
    rows: list[tuple[str, str | None]] = []
    for action in core:
        if action == "write" and not allow_write:
            rows.append((action, "config_disabled"))
        elif action == "run" and not allow_shell:
            rows.append((action, "config_disabled"))
        else:
            rows.append((action, None))
    if "task" not in core and (
            bool(getattr(cfg, "allow_subagents", False))
            or getattr(cfg, "_delegation_plan", None) is not None):
        rows.append(("task", None))
    return rows


def _tier_gate(cfg, pack: str) -> tuple[bool, bool]:
    """``(tiny, compact_tier)`` with open-ended band + calibration awareness.

    ``tiny`` stays tied to the prompt pack (prompt *density* is the model's
    own choice); ``compact_tier`` (which hides ``git_diff``/``rename`` and
    defers ``fetch``/``mcp``) is never applied to a 15b-39b or 40b+/hosted
    model, and a well-calibrated ``<=14b`` model is promoted out of it.
    """
    tiny = pack == "tiny"
    compact_tier = pack in ("tiny", "small")
    explicit_compact = (
        str(getattr(cfg, "prompt_pack", "") or "").strip().lower()
        in ("tiny", "small")
    )
    if not explicit_compact:
        try:
            from .. import tiers
            band = tiers.resolve_model_band(cfg)
            if band.band in ("15b-39b", "40b+", "hosted"):
                compact_tier = False
            elif band.band == "<=14b" and band.calibration_score is not None \
                    and band.calibration_score >= 0.85:
                compact_tier = False
        except Exception:
            pass
    return tiny, compact_tier


def _broker_gated(cfg) -> bool:
    """True when the interactive Permission Broker is live and this run may ask
    it to approve gated capabilities (U-02).

    A GUI/TUI/ACP session with a broker can prompt for shell, write, browser
    and screenshot even when the static config flags are off -- otherwise the
    model never sees the tools and silently gives up. Fail-closed everywhere
    else: `safe_mode`, read-only `permission_mode == "plan"`, and a headless
    CLI (no broker installed) never expose them.
    """
    if not security.permission_broker_active():
        return False
    if bool(getattr(cfg, "safe_mode", False)):
        return False
    perm_mode = str(getattr(cfg, "permission_mode", "ask") or "ask").strip().lower()
    return perm_mode != "plan"


def _offer_rows(cfg) -> list[tuple[str, str | None]]:
    """Every action this run could offer, in schema order, each paired with
    None when its gate passes or with the reason it is absent. `schema_for`
    and `inspect_tools` both read this table, so the schema the model sees and
    the inspector's view cannot disagree.

    On compact tiers `git` already covers `git diff`/`git status`, so the
    overlapping `git_diff` alias is omitted; a tiny profile keeps the small
    core, and `rename`/`remember`/`task`/`fetch` wait for the larger tiers.
    The compact-tier gate is band-aware (see `_tier_gate`): a 27B/35B or 40B+
    model is never cramped to the 4B-9B core even when its prompt pack is
    small.
    """
    from ..prompts import pack_for, is_lean_profile, LEAN_CORE_ACTIONS_TWOPHASE
    if is_lean_profile(cfg):
        return _lean_offer_rows(cfg, LEAN_CORE_ACTIONS_TWOPHASE)
    pack = pack_for(cfg)
    tiny, compact_tier = _tier_gate(cfg, pack)
    rows: list[tuple[str, str | None]] = []

    def gate(action: str, ok: bool, reason: str = "config_disabled") -> None:
        rows.append((action, None if ok else reason))

    for action in ("read", "grep", "find", "callers", "context", "outline",
                   "usages", "sessions", "todo"):
        gate(action, True)
    gate("diff", bool(getattr(cfg, "allow_diff", True)))
    allow_git = bool(getattr(cfg, "allow_git", True))
    git_ok = allow_git and not tiny and bool(getattr(cfg, "_is_git", True))
    git_reason = ("config_disabled" if not allow_git
                  else "policy_denied" if tiny else "missing_dependency")
    gate("git", git_ok, git_reason)
    gate(GIT_DIFF_ACTION, git_ok and not compact_tier,
         git_reason if not git_ok else "policy_denied")
    # U-02: when an interactive Permission Broker is live (and not safe_mode /
    # plan mode), expose the broker-gated capabilities even with the config
    # flags off, so the model requests them and triggers real approval modals.
    broker = _broker_gated(cfg)
    allow_shell = bool(getattr(cfg, "allow_shell", False)) or broker
    gate("run", allow_shell)
    gate("diagnose", allow_shell)
    # Scoped, sandboxed pytest runner for the gather phase: offered when the
    # repo has tests or the task text names a failure. Runtime gates (path
    # validation, no shell, broker when the setting is off) live in
    # tool_run_test itself.
    gate(RUN_TEST_ACTION, _run_test_offered(cfg), "not_relevant")
    gate("serve", bool(getattr(cfg, "allow_serve", False)))
    allow_write = bool(getattr(cfg, "allow_write", False)) or broker
    for action in ("write", "append", "move", "delete",
                   EXTERNAL_MOVE_ACTION, EXTERNAL_DELETE_ACTION):
        gate(action, allow_write)
    # On tiny/small tiers keep the deterministic AST-gated `rename_symbol`
    # and drop the overlapping legacy `rename` alias.
    gate("rename", allow_write and not compact_tier,
         "config_disabled" if not allow_write else "policy_denied")
    gate("rename_symbol", allow_write)
    # `undo` can only work from the task's snapshot dir; offering it with
    # backups off would promise a recovery that cannot happen.
    gate("undo", allow_write and bool(getattr(cfg, "backup", False)),
         "config_disabled" if not allow_write else "missing_dependency")
    gate("screenshot", bool(getattr(cfg, "allow_screenshots", False)) or broker)
    gate("browser", bool(getattr(cfg, "allow_browser", False)) or broker)
    use_memory = bool(getattr(cfg, "use_memory", True))
    gate("remember", use_memory and not tiny,
         "config_disabled" if not use_memory else "policy_denied")
    use_skills = bool(getattr(cfg, "use_skills", True))
    skills_ok = pack == "full" and _skills_exist(cfg)
    gate("skill", skills_ok,
         "config_disabled" if not use_skills
         else "policy_denied" if pack != "full" else "missing_dependency")
    has_root = bool(getattr(cfg, "_root", ""))
    gate("recipe", has_root and use_skills and not tiny,
         "config_disabled" if not use_skills
         else "policy_denied" if tiny else "missing_dependency")
    for ev_action in ("change_impact", "failure_extraction", "completion_evidence"):
        gate(ev_action, has_root and not tiny,
             "policy_denied" if tiny else "missing_dependency")
    allow_subagents = bool(getattr(cfg, "allow_subagents", False))
    # `fork_subagents` (default on) enables the READ-ONLY `task` helper even
    # when `allow_subagents` (which also unlocks writing `general` workers) is
    # off. `safe_mode` forces both False.
    fork_subagents = bool(getattr(cfg, "fork_subagents", True))
    subagents_on = allow_subagents or fork_subagents
    # R4-NEW-01: an explicit `allow_subagents` or an approved DelegationRunPlan
    # is a user grant to delegate even on tiny/small local tiers (4B/9B).
    # Without either, the compact default remains byte-identical. A legacy
    # active_tier="tiny" config keeps compact task pruning unless the task asks
    # for it, a scout is active, or an explicit compact prompt pack was chosen.
    explicit_pack = str(getattr(cfg, "prompt_pack", "") or "").strip().lower()
    explicit_delegation = bool(
        getattr(cfg, "_delegation_plan", None) is not None
        or (allow_subagents and (
            not tiny or explicit_pack in ("tiny", "small"))))
    task_ok = subagents_on and (
        not tiny
        or explicit_delegation
        or bool(str(getattr(cfg, "scout_profile", "") or "").strip())
        or bool(_PRUNE_TRIGGERS["task"].search(
            str(getattr(cfg, "_task_text", "") or ""))))
    # A tiny profile gets `task` only when the task text asks for a
    # subagent/delegate/research, unless a scout profile is available to
    # absorb the child's lookups without touching the architect's slot.
    gate("task", task_ok,
         "config_disabled" if not subagents_on else "not_relevant")
    web_offered = bool(getattr(cfg, "enable_web", False)) or bool(
        _WEB_PROMPT_RE.search(str(getattr(cfg, "_task_text", "") or "")))
    allow_fetch = bool(getattr(cfg, "allow_fetch", False))
    gate("fetch", allow_fetch and not tiny and not (compact_tier and web_offered),
         "config_disabled" if not allow_fetch else "policy_denied")
    # The built-in web tools: offered when enabled or when the task text
    # names a URL / web intent; each call still asks the broker while
    # enable_web is off (see fetch_url / web_search).
    gate(FETCH_URL_ACTION, web_offered, "not_relevant")
    gate(WEB_SEARCH_ACTION, web_offered, "not_relevant")
    gate("question", bool(getattr(cfg, "_interactive", False)),
         "missing_dependency")
    mcp_call_on = _mcp_call_offered(cfg)
    allow_mcp = bool(getattr(cfg, "allow_mcp", False))
    gate("mcp", allow_mcp and not (compact_tier and mcp_call_on),
         "config_disabled" if not allow_mcp else "policy_denied")
    # The named-server path: offered only when at least one listed tool
    # matches the task (see _mcp_relevant_tools). Calls on servers not
    # marked `trusted` ask the permission broker first (tool_mcp_call).
    gate(MCP_CALL_ACTION, mcp_call_on,
         "config_disabled" if not getattr(cfg, "enable_mcp", True)
         else "missing_dependency" if not _named_mcp_servers(cfg)
         else "not_relevant")
    # Sandboxed Python codemode: offered only when opted in (mcp_codemode) and
    # a named server is configured. OFF by default, so the default schema and
    # prompt stay byte-identical.
    gate(MCP_CODE_ACTION, _mcp_code_offered(cfg),
         "config_disabled" if not getattr(cfg, "mcp_codemode", False)
         else "config_disabled" if not getattr(cfg, "enable_mcp", True)
         else "missing_dependency")
    gate("lsp", bool(getattr(cfg, "allow_lsp", False)))
    # Read-only static API lookup for a library the task names exactly.
    # Offered only when the project's manifests declare that library, so
    # unaffected tasks keep the existing schema byte-for-byte.
    gate(API_ACTION, _api_offered(cfg), "not_relevant")
    # Deterministic codemods (list/preview/apply). Offered only when the task
    # names a mechanical transformation; apply is still gated by allow_write
    # and the write policy inside the tool.
    gate(CODEMOD_ACTION, _codemod_offered(cfg), "not_relevant")
    # Opt-in local/hosted image generation: offered only when an image
    # profile is configured and either allow_image_gen is on or the
    # permission broker is live (each call is then approved individually).
    image_ok = _pkg_call("_image_gen_offered", cfg)
    gate(GENERATE_IMAGE_ACTION, image_ok,
         "config_disabled" if _has_image_profile(cfg) else "missing_dependency")
    gate("done", True)
    return rows


def _named_mcp_servers(cfg) -> list:
    try:
        from .. import mcp
        return list(mcp.named_servers(cfg) or [])
    except Exception:
        return []


def _has_image_profile(cfg) -> bool:
    try:
        from .. import imagegen
        return bool(imagegen.has_image_profile(cfg))
    except Exception:
        return False


def _session_force(cfg) -> tuple[str, ...]:
    """The task-local `--allow-tool` names currently set on this config."""
    return tuple(str(name) for name in (getattr(cfg, "_force_tools", ()) or ()))


def _apply_persona_tool_filter(cfg, actions: list[str]) -> list[str]:
    """Narrow the offered actions with a persona's allow/deny lists (WP-6003).

    An empty allowlist inherits the workspace tools; a non-empty one may only
    remove actions. `done` is always kept so a persona can never trap the loop
    without a way to finish. Denylists always win.
    """
    denied = {str(name) for name in
              (getattr(cfg, "_persona_denied_tools", ()) or ())}
    allowed = {str(name) for name in
               (getattr(cfg, "_persona_allowed_tools", ()) or ())}
    out = [name for name in actions if name == "done" or name not in denied]
    if allowed:
        out = [name for name in out if name == "done" or name in allowed]
    return out


def _resolve_actions(cfg, task: str | None, force: tuple[str, ...] = ()):
    """(rows, active, pruned, forced) for one run. `task` None reads the
    config's own task text; a string evaluates that task without leaving it
    on the config."""
    had_task = hasattr(cfg, "_task_text")
    prev = getattr(cfg, "_task_text", None)
    from ..prompts import is_lean_profile
    if task is not None:
        cfg._task_text = task
    try:
        rows = _offer_rows(cfg)
        offered = [name for name, absent in rows if absent is None]
        pruned: list[str] = []
        forced: list[str] = []
        if is_lean_profile(cfg):
            # The lean 4-tool core is never pruned and never forced wider,
            # but an explicit persona allow/deny list still narrows it.
            return rows, _apply_persona_tool_filter(cfg, offered), pruned, forced
        active = _prune_optional_actions(cfg, offered, force=tuple(force),
                                         pruned=pruned, forced=forced)
        active = _apply_persona_tool_filter(cfg, active)
    finally:
        if task is not None:
            if had_task:
                cfg._task_text = prev
            else:
                try:
                    delattr(cfg, "_task_text")
                except AttributeError:
                    pass
    return rows, active, pruned, forced


def _extended_task_enabled(cfg) -> bool:
    """True when the extended multi-role `task` fields should be exposed.

    R4-NEW-01: an explicit ``allow_subagents`` grant or an approved
    ``_delegation_plan`` unlocks the delegation controls on EVERY non-lean
    tier, including the tiny/small 4B-9B defaults. Default configs (no grant,
    no plan) still return False so Gate 4 prompt-token caps stay byte-identical
    to v0.9.0.
    """
    if cfg is None:
        return False
    if getattr(cfg, "_delegation_plan", None) is not None:
        return True
    if bool(getattr(cfg, "allow_subagents", False)):
        return True
    from ..prompts import is_lean_profile
    if is_lean_profile(cfg):
        return False
    from ..prompts import pack_for
    pack = pack_for(cfg)
    tiny, compact_tier = _tier_gate(cfg, pack)
    if tiny or compact_tier:
        return False
    return False


def _coordinator_is_hosted(cfg) -> bool:
    """True when the parent/coordinator targets a hosted or frontier endpoint."""
    if cfg is None:
        return False
    try:
        from .. import delegation_plan as _dp
        if _dp.parent_profile_is_hosted(cfg):
            return True
    except Exception:
        pass
    try:
        from ..config import is_hosted as _cfg_is_hosted
        return bool(_cfg_is_hosted(cfg))
    except Exception:
        return False


def approved_roster_auto_dispatch(cfg) -> bool:
    """Whether the harness may auto-dispatch a synthetic approved roster.

    WP-91104: this rigid Turn-0 injection is ONLY a constrained local 4B/9B
    guard (R4-NEW-01 / R4-NEW-09). Hosted/frontier coordinators must author
    tailored per-slice ``task(role=..., profile=...)`` calls themselves instead
    of receiving a duplicate ``approved_roster_1`` turn built from scraped
    profile names.
    """
    if cfg is None:
        return False
    if getattr(cfg, "_subagent_role", None) or \
            int(getattr(cfg, "_depth", 0) or 0) >= 1:
        return False
    if _coordinator_is_hosted(cfg):
        return False
    try:
        from .. import tiers
        band = str(tiers.resolve_model_band(cfg).band or "").strip()
    except Exception:
        band = ""
    if band in ("15b-39b", "40b+", "hosted"):
        return False
    if band == "<=14b":
        return True
    try:
        from .. import prompts
        pack = prompts.pack_for(cfg)
    except Exception:
        pack = ""
    return pack in ("tiny", "small")


def approved_delegation_roster(cfg) -> list[dict]:
    """The immutable approved ``DelegationRunPlan`` workers as task specs.

    Returns an ordered list of ``{role, content, profile, evidence_scope}``
    dicts for the `task` tool. Empty when no plan (or no workers) is attached.
    The order preserves the plan's dependency order so executing the list
    sequentially satisfies every ``depends_on`` edge.
    """
    plan = getattr(cfg, "_delegation_plan", None) if cfg is not None else None
    if plan is None:
        return []
    if getattr(plan, "valid", True) is False:
        return []
    workers = list(getattr(plan, "workers", ()) or ())
    out: list[dict] = []
    for worker in workers:
        brief = str(getattr(worker, "brief", "") or "").strip()
        if not brief:
            continue
        profile_obj = getattr(worker, "profile", None)
        profile = str(getattr(profile_obj, "profile_name", "") or
                      (profile_obj if isinstance(profile_obj, str) else "") or "")
        effort = str(getattr(profile_obj, "thinking_effort", "") or "").strip()
        profile_ref = (f"{profile}:{effort}"
                       if profile and effort else profile)
        out.append({
            "role": str(getattr(worker, "role", "explore") or "explore"),
            "content": brief,
            "profile": profile_ref,
            "model": str(getattr(profile_obj, "model_id", "") or ""),
            "evidence_scope": tuple(getattr(worker, "evidence_scope", ()) or ()),
        })
    return out


def approved_delegation_step(cfg) -> dict | None:
    """A ready-to-dispatch `task` step for the approved worker roster, or None.

    Gated to explicit local small-tier roster approvals (WP-91104): hosted /
    frontier coordinators receive None and author their own per-slice briefs.
    """
    if not approved_roster_auto_dispatch(cfg):
        return None
    roster = approved_delegation_roster(cfg)
    if not roster:
        return None
    if len(roster) == 1:
        item = roster[0]
        return {"action": "task", **item}
    return {"action": "task", "tasks": roster}


TASK_ROLES = ("explore", "general", "verifier")


def configured_profile_names(cfg) -> list[str]:
    """Sorted configured profile names for task-tool discovery, or [].

    An unedited starter-template profile (`model = "REPLACE_WITH_MODEL_ID"`) is
    never offered: dispatching work to it can only fail."""
    if cfg is None:
        return []
    profiles = getattr(cfg, "profiles", None)
    if not isinstance(profiles, dict) or not profiles:
        return []
    from ..config.schema import is_placeholder_profile
    return sorted(str(name) for name, prof in profiles.items()
                  if str(name).strip() and not is_placeholder_profile(prof))


def _configured_profiles_sentence(cfg) -> str:
    names = configured_profile_names(cfg)
    if not names:
        return ""
    # Keep the tool description token-efficient even on unusually large tables.
    shown = names[:32]
    suffix = f" (+{len(names) - len(shown)} more)" if len(names) > len(shown) else ""
    return f" Configured profiles: {', '.join(shown)}{suffix}."


def task_tool_schema(cfg=None, *, extended: bool | None = None) -> dict:
    """Return the OpenAI-style function tool schema for `task`.

    When ``extended`` is False (default on 4B-14B / lean / non-delegating runs),
    returns the compact single-``content`` schema (0 extra tokens). When True,
    adds optional ``role``, ``profile``, ``evidence_scope``, ``tasks``, and
    ``session_id`` while remaining 100% backwards-compatible with single-string
    ``content`` calls.
    """
    use_ext = _extended_task_enabled(cfg) if extended is None else bool(extended)
    profile_note = _configured_profiles_sentence(cfg)
    if not use_ext:
        return {
            "type": "function",
            "function": {
                "name": "task",
                "description": (
                    "Delegate a self-contained sub-question to a read-only "
                    "subagent and return its findings." + profile_note
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "The question for the subagent.",
                        },
                    },
                    "required": ["content"],
                },
            },
        }
    roster = approved_delegation_roster(cfg) if cfg is not None else []
    description = (
        "Delegate a bounded task (or batched tasks) to a subagent "
        "with optional role, profile, evidence_scope, and session_id. "
        "Author a tailored `content` brief per slice and use disjoint "
        "`evidence_scope` paths for parallel isolated worktrees."
        + profile_note
    )
    if roster:
        roster_rows = "; ".join(
            f"{i + 1}. {w['role']}"
            + (f" ({w['profile']})" if w.get("profile") else "")
            + f": {w['content'][:120]}"
            for i, w in enumerate(roster))
        if approved_roster_auto_dispatch(cfg):
            description += (
                " Approved worker roster (all workers are authorized and will "
                "be executed): " + roster_rows)
        else:
            description += (
                " Approved worker roster (authorized profile references; no "
                "call is injected automatically — YOU must dispatch tailored "
                "per-slice task(role=..., profile=..., content=...) calls "
                "yourself): " + roster_rows)
    return {
        "type": "function",
        "function": {
            "name": "task",
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "Single-task brief or question.",
                    },
                    "role": {
                        "type": "string",
                        "enum": list(TASK_ROLES),
                        "description": "Subagent role: explore (default), general, or verifier.",
                    },
                    "profile": {
                        "type": "string",
                        "description": (
                            "Optional exact target profile name (or "
                            "<profile>-high/-medium/-low alias)." + profile_note
                        ),
                    },
                    "model": {
                        "type": "string",
                        "description": (
                            "Optional model ID or profile reference alias "
                            "for `profile` (e.g. provider/model)."
                        ),
                    },
                    "thinking_level": {
                        "type": "string",
                        "description": _TASK_THINKING_DESCRIPTION,
                    },
                    "evidence_scope": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional disjoint path/glob partition.",
                    },
                    "tasks": {
                        "type": "array",
                        "description": "Optional batched fan-out list of subagent specs.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "role": {"type": "string", "enum": list(TASK_ROLES)},
                                "content": {"type": "string"},
                                "brief": {"type": "string"},
                                "profile": {"type": "string"},
                                "model": {"type": "string"},
                                "thinking_level": {
                                    "type": "string",
                                    "description": _TASK_THINKING_DESCRIPTION,
                                },
                                "evidence_scope": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "session_id": {"type": "string"},
                            },
                        },
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Optional child session ID to continue.",
                    },
                },
                "required": [],
            },
        },
    }


_TASK_CONTENT_KEYS = ("content", "brief", "goal", "prompt", "task", "description")


def _extract_task_content(mapping: dict) -> str:
    """Return the first non-empty task description across canonical and
    fallback alias keys (`content`, `brief`, `goal`, `prompt`, `task`,
    `description`)."""
    for key in _TASK_CONTENT_KEYS:
        val = mapping.get(key)
        if val is not None:
            text = str(val).strip()
            if text:
                return text
    return ""


def normalize_task_step_args(step: dict) -> dict:
    """Normalize a legacy or extended `task` step dict into a canonical shape.

    Backwards-compatible with single-string ``{"content": "..."}`` calls from
    4B-14B ``two_phase`` models (defaults ``role`` to ``"explore"``).
    """
    if not isinstance(step, dict):
        raise ValueError("task step must be a dict")
    role = str(step.get("role") or step.get("agent") or "explore").strip().lower()
    if role not in TASK_ROLES:
        raise ValueError(f"invalid task role {role!r}; expected one of {TASK_ROLES}")
    top_profile = str(step.get("profile") or "").strip() or str(
        step.get("model") or "").strip()
    top_thinking = str(step.get("thinking_level") or "").strip().lower()
    raw_scope = step.get("evidence_scope")
    if isinstance(raw_scope, str):
        scope = tuple(s.strip() for s in raw_scope.split(",") if s.strip())
    elif isinstance(raw_scope, (list, tuple)):
        scope = tuple(str(s).strip() for s in raw_scope if str(s).strip())
    else:
        scope = ()
    raw_tasks = step.get("tasks")
    norm_tasks: list[dict] = []
    if isinstance(raw_tasks, (list, tuple)):
        single_item = len(raw_tasks) == 1
        for item in raw_tasks:
            if isinstance(item, str):
                text = item.strip()
                if not text:
                    raise ValueError(
                        "each entry in `tasks` must be an object or non-empty string"
                    )
                item_scope = scope if single_item else ()
                norm_tasks.append({
                    "role": role,
                    "content": text,
                    "profile": top_profile,
                    "thinking_level": top_thinking,
                    "evidence_scope": item_scope,
                    "session_id": "",
                })
                continue
            if not isinstance(item, dict):
                raise ValueError(
                    "each entry in `tasks` must be an object or non-empty string"
                )
            item_role = str(
                item.get("role") or item.get("agent") or role or "explore"
            ).strip().lower()
            if item_role not in TASK_ROLES:
                raise ValueError(
                    f"invalid task role {item_role!r}; expected one of {TASK_ROLES}"
                )
            item_scope_raw = item.get("evidence_scope")
            if isinstance(item_scope_raw, str):
                item_scope = tuple(
                    s.strip() for s in item_scope_raw.split(",") if s.strip()
                )
            elif isinstance(item_scope_raw, (list, tuple)):
                item_scope = tuple(
                    str(s).strip() for s in item_scope_raw if str(s).strip()
                )
            else:
                item_scope = scope if single_item else ()
            item_profile = str(item.get("profile") or "").strip() or str(
                item.get("model") or "").strip()
            if not item_profile and item_role == role:
                item_profile = top_profile
            item_thinking = str(
                item.get("thinking_level") or "").strip().lower()
            if not item_thinking:
                item_thinking = top_thinking
            norm_tasks.append({
                "role": item_role,
                "content": _extract_task_content(item),
                "profile": item_profile,
                "thinking_level": item_thinking,
                "evidence_scope": item_scope,
                "session_id": str(item.get("session_id") or "").strip(),
            })
    return {
        "content": _extract_task_content(step),
        "role": role,
        "profile": top_profile,
        "model": str(step.get("model") or "").strip(),
        "thinking_level": top_thinking,
        "evidence_scope": scope,
        "tasks": tuple(norm_tasks),
        "session_id": str(step.get("session_id") or "").strip(),
    }


def schema_for(cfg) -> dict:
    """Return STEP_SCHEMA narrowed to the actions this run allows, so the
    model cannot pick a disabled action. Fields only a disabled action uses
    (`to`, `command`) are dropped too. A tiny pack keeps the small core plus
    `context`: a 4B model never sees two dozen tools. `step_reasoning_first`
    moves `reasoning` to the front. The action set comes from `_offer_rows`,
    the same table `inspect_tools` reads."""
    _rows, actions, _pruned, _forced = _resolve_actions(
        cfg, None, _session_force(cfg))
    from ..prompts import is_lean_profile

    # Which fields no enabled action can use (computed from the tool opt-ins,
    # exactly as before, so default schemas stay byte-identical for the warm
    # prompt cache). `content` stays on the standard profile: the always-available
    # todo action uses it. `to` is only ever used by move.
    drop = set()
    if is_lean_profile(cfg):
        # The 4-tool core never carries `to` (move/rename are out); `content`
        # and `command` ride only when `write` / `run` are actually offered.
        drop.add("to")
        if "write" not in actions:
            drop.add("content")
        if "run" not in actions:
            drop.add("command")
    else:
        # U-02: when the broker exposes run/write even with the flags off, the
        # `command`/`to` fields must stay so the model can actually use them.
        broker = _broker_gated(cfg)
        if not (getattr(cfg, "allow_write", False) or broker):
            drop.add("to")
        if not (getattr(cfg, "allow_shell", False)
                or getattr(cfg, "allow_serve", False)
                or getattr(cfg, "allow_screenshots", False)
                or getattr(cfg, "allow_browser", False)
                or broker):
            drop.add("command")
    schema = build_gather_json_schema(
        actions, reasoning_first(cfg),
        compact=bool(getattr(cfg, "compact_step_schema", False)),
        drop=drop,
        extended_task=_extended_task_enabled(cfg))
    # Advertise configured profile names on the task `profile` argument when
    # available; no profiles configured keeps the schema byte-identical.
    profile_note = _configured_profiles_sentence(cfg)
    if profile_note and "profile" in schema.get("properties", {}):
        prop = schema["properties"]["profile"]
        prop["description"] = (
            str(prop.get("description") or "Optional target profile name.")
            + profile_note)
    return schema


ACTION_PERMISSION = {
    "read": "none", "grep": "none", "find": "none", "callers": "none",
    "context": "none", "outline": "none", "usages": "none",
    "sessions": "none", "todo": "none", "done": "none",
    "diff": "allow_diff", "git": "allow_git", "git_diff": "allow_git",
    "run": "allow_shell", "diagnose": "allow_shell",
    "run_test": "enable_run_test_in_gather or broker",
    "serve": "allow_serve",
    "write": "allow_write", "append": "allow_write", "move": "allow_write",
    "delete": "allow_write", "external_move": "allow_write",
    "external_delete": "allow_write", "rename": "allow_write",
    "rename_symbol": "allow_write", "undo": "allow_write",
    "screenshot": "allow_screenshots", "browser": "allow_browser",
    "remember": "use_memory", "skill": "use_skills", "recipe": "use_skills",
    "change_impact": "none", "failure_extraction": "none",
    "completion_evidence": "none",
    "task": "allow_subagents or fork_subagents", "fetch": "allow_fetch",
    "fetch_url": "enable_web or broker", "web_search": "enable_web or broker",
    "question": "interactive session", "mcp": "allow_mcp",
    "mcp_call": "enable_mcp and trusted server or broker",
    "mcp_code": "enable_mcp and mcp_codemode",
    "lsp": "allow_lsp", "api": "none", "generate_image": "allow_image_gen or broker",
    "codemod": "allow_write",
}

TOOL_REASONS = ("active", "config_disabled", "policy_denied",
                "missing_dependency", "not_relevant", "pruned", "forced")


@dataclass(frozen=True)
class ToolAvailability:
    """One action's status for a task: whether the model is offered it, why
    not, and the permission it would need. Built from the same table as
    `schema_for`."""

    name: str
    active: bool
    reason: str
    permission: str


def inspect_tools(cfg, index, task: str, *,
                  force: tuple[str, ...] = ()) -> tuple[ToolAvailability, ...]:
    """Availability of every action for `task`, read-only: nothing is run.

    The result is exactly the action set `schema_for` would send for the same
    task and `force`. `force` (the `--allow-tool` names) restores only actions
    that dynamic pruning removed; config, capability, consent and policy gates
    are unchanged. `index` is accepted for the planner's signature; the
    availability does not read it.
    """
    rows, active, _pruned, forced = _resolve_actions(
        cfg, str(task or ""), tuple(force or ()))
    live = set(active)
    out: list[ToolAvailability] = []
    for name, absent in rows:
        if absent is not None:
            reason, ok = absent, False
        elif name in forced:
            reason, ok = "forced", True
        elif name in live:
            reason, ok = "active", True
        else:
            reason, ok = "pruned", False
        out.append(ToolAvailability(
            name=name, active=ok, reason=reason,
            permission=ACTION_PERMISSION.get(name, "none")))
    return tuple(out)


def schema_action_names(schema: dict | None) -> tuple[str, ...]:
    """Enabled action IDs in a step schema, in schema order.

    The prompt inspector reads the SAME schema the request sends, so a
    report cannot claim an action the model could not choose. Any shape
    without the action enum yields an empty tuple rather than inventing
    names.
    """
    if not isinstance(schema, dict):
        return ()
    props = schema.get("properties")
    if not isinstance(props, dict):
        return ()
    action = props.get("action")
    if not isinstance(action, dict):
        return ()
    enum = action.get("enum")
    if not isinstance(enum, (list, tuple)):
        return ()
    return tuple(str(name) for name in enum
                 if isinstance(name, str) and name.strip())


# ---------------------------------------------------------------- plain steps
# `tool_mode = "plain"` (arXiv:2611.17169): a deterministic plain-word gather
# format for local models that emit words more reliably than JSON. Two shapes
# are accepted and return the SAME internal step dict the JSON/grammar path
# produces (action, file, start, end, pattern, symbol, to, command, content,
# reasoning, ...):
#
#   slash-delimited:  action read / file src/main.py / lines 10 to 40
#   key: value lines: action: read
#                     file: src/main.py
#                     start: 10
#                     end: 40
#                     reasoning: need the dispatch loop
#
_PLAIN_FIELD_ALIASES = {
    "action": "action",
    "file": "file", "path": "file", "filename": "file",
    "start": "start", "start_line": "start", "line": "start",
    "end": "end", "end_line": "end",
    "pattern": "pattern", "query": "pattern", "search": "pattern",
    "symbol": "symbol",
    "to": "to",
    "command": "command", "cmd": "command",
    "content": "content",
    "reasoning": "reasoning", "reason": "reasoning", "why": "reasoning",
    "target": "target",
    "filter": "filter",
    "url": "url",
    "code": "code",
    "role": "role",
    "agent": "role",
    "profile": "profile",
    "model": "model",
    "evidence_scope": "evidence_scope",
    "session_id": "session_id",
}

_PLAIN_INT_FIELDS = ("start", "end")

_PLAIN_KEYS = ("file", "path", "filename", "lines", "start", "start_line",
               "end", "end_line", "pattern", "query", "symbol", "to",
               "command", "cmd", "content", "reasoning", "reason", "why",
               "target", "filter", "url", "code", "action")

_PLAIN_SEP_RE = re.compile(
    r"\s*/\s*(?=(?:file|path|filename|lines|start|start_line|end|end_line|"
    r"pattern|query|symbol|to|command|cmd|content|reasoning|reason|why|"
    r"target|filter|url)\b)", re.I)

# R4-BUG-03: small models often answer with a bare verb line (`done`,
# `outline calcbox/ops.py`) instead of the taught `action ...` prefix. These
# are the gather verbs a shorthand line may start with; when a schema is
# supplied its action enum narrows the set.
_PLAIN_SHORTHAND_VERBS = frozenset({
    "read", "grep", "find", "symbol", "callers", "context", "outline",
    "usages", "sessions", "diff", "git", "git_diff", "diagnose",
    "write", "append",
    "move", "delete", "external_move", "external_delete", "undo", "rename",
    "rename_symbol", "run", "run_test",
    "screenshot", "browser", "todo", "remember", "skill", "task", "fetch",
    "fetch_url", "web_search", "question", "mcp", "mcp_call", "mcp_code",
    "serve",
    "generate_image", "lsp", "api", "done",
})

# The field a shorthand's first bare value fills (`read a.py` -> file).
_PLAIN_SHORTHAND_FIELD = {
    "read": "file", "outline": "file", "diff": "file", "git_diff": "file",
    "find": "pattern", "grep": "pattern", "git": "pattern",
    "symbol": "symbol", "callers": "symbol", "context": "symbol",
    "usages": "symbol",
    "rename": "symbol", "rename_symbol": "symbol", "skill": "symbol",
    "lsp": "symbol", "mcp": "symbol", "mcp_call": "server", "mcp_code": "code",
    "api": "symbol",
    "run": "command", "diagnose": "command", "serve": "command",
    "screenshot": "command", "browser": "command",
    "run_test": "target", "todo": "content", "remember": "content",
    "task": "content", "question": "content",
    "fetch": "pattern", "fetch_url": "url", "web_search": "query",
    "write": "file", "append": "file", "move": "file", "delete": "file",
    "external_move": "file", "external_delete": "file",
    "undo": "file", "generate_image": "prompt",
}

# `read calcbox/ops.py lines 1 to 23`: a range glued to the bare value.
_PLAIN_GLUED_RANGE_RE = re.compile(
    r"^(?P<head>.*\S)\s+(?:lines?|l)\s*(?P<a>\d+)"
    r"(?:\s*(?:to|-|through|\.\.)\s*(?P<b>\d+))?\s*$", re.I)

_PLAIN_EDIT_BLOCK_MARKERS = (
    "<<<<<<< SEARCH", "<<<<<<< SYMBOL", "<<<<<<< AFTER_SYMBOL", "--- FILE:",
)


def _plain_kv(text: str) -> bool:
    """True when the text looks like `key: value` lines rather than the
    slash-delimited shape."""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"(?P<k>[A-Za-z_][\w]*)\s*:\s*(?P<v>.*)$", line)
        if m and m.group("k").lower() in _PLAIN_FIELD_ALIASES:
            return True
    return False


def _plain_pair(seg: str) -> tuple[str, str]:
    """One `<key>: <value>` or `<key> <value>` segment -> (key, value)."""
    seg = seg.strip()
    m = re.match(r"(?P<k>[A-Za-z_][\w]*)\s*[:=]\s*(?P<v>.*)$", seg, re.DOTALL)
    if m:
        return m.group("k").lower(), m.group("v").strip()
    parts = seg.split(None, 1)
    if not parts:
        return "", ""
    return parts[0].lower(), (parts[1].strip() if len(parts) > 1 else "")


def _plain_lines_value(value: str) -> tuple[int, int]:
    """`lines 10 to 40`, `lines 10-40`, `lines 10` -> (start, end)."""
    m = re.search(
        r"(?P<a>\d+)\s*(?:to|-|through|\.\.)\s*(?P<b>\d+)", value, re.I)
    if m:
        return int(m.group("a")), int(m.group("b"))
    m = re.search(r"\d+", value)
    if m:
        n = int(m.group())
        return n, n
    return 0, 0


def _plain_allowed_actions(schema) -> frozenset[str]:
    """Action verbs a shorthand line may start with: the schema's action enum
    when it carries one, otherwise every gather verb."""
    if isinstance(schema, dict):
        props = schema.get("properties")
        if isinstance(props, dict):
            action = props.get("action")
            if isinstance(action, dict):
                enum = action.get("enum")
                if isinstance(enum, (list, tuple, set, frozenset)):
                    allowed = frozenset(
                        str(v).strip().lower() for v in enum
                        if str(v).strip())
                    if allowed:
                        return allowed
    return _PLAIN_SHORTHAND_VERBS


def _plain_step_from_fields(fields: dict[str, str]) -> dict | None:
    """Assemble the step dict both plain shapes feed (`action` required)."""
    # `action` may sit in any segment; `lines` folds into start/end.
    if "lines" in fields and "start" not in fields and "end" not in fields:
        start, end = _plain_lines_value(fields["lines"])
        if start:
            fields["start"], fields["end"] = str(start), str(end)
    action = fields.pop("action", "").strip().lower() if "action" in fields \
        else ""
    if not action:
        return None
    step: dict = {"action": action}
    for raw_key, value in fields.items():
        key = _PLAIN_FIELD_ALIASES.get(raw_key)
        if not key or key == "action" or key == "lines":
            continue
        if key in _PLAIN_INT_FIELDS:
            step[key] = _as_int(value, 0)
        else:
            step[key] = value
    if "start" in step or "end" in step:
        step.setdefault("start", 1)
        step.setdefault("end", 0)
    return step


def _plain_shorthand(raw: str, schema=None) -> dict | None:
    """Parse a verb-leading line that omits the literal `action` word.

    Only the first non-empty line is considered, so prose or an edit block's
    body cannot be mistaken for a step. Never called before the canonical
    `action ...` / `key: value` shapes have been tried."""
    lines = [ln.strip() for ln in raw.splitlines()
             if ln.strip() and not ln.strip().startswith("#")]
    if not lines:
        return None
    m = re.match(r"(?P<verb>[A-Za-z_]\w*)\s*:?\s*(?P<rest>.*)$", lines[0],
                 re.DOTALL)
    if not m:
        return None
    verb = m.group("verb").lower()
    if verb not in _plain_allowed_actions(schema):
        return None
    rest = m.group("rest").strip()
    if verb == "done":
        step = {"action": "done"}
        tail = rest.lstrip(" /|:-").strip()
        if tail:
            step["reasoning"] = tail
        return step
    fields: dict[str, str] = {}
    primary = _PLAIN_SHORTHAND_FIELD.get(verb, "")
    for seg in (s.strip() for s in re.split(r"\s+[/|]\s+", rest)):
        if not seg:
            continue
        # A range glued to the bare value: `read a.py lines 1 to 23`.
        glued = _PLAIN_GLUED_RANGE_RE.match(seg)
        if glued:
            seg = glued.group("head").strip()
            fields["start"] = glued.group("a")
            fields["end"] = glued.group("b") or glued.group("a")
        if not seg:
            continue
        head = seg.split(None, 1)[0].rstrip(":=").lower()
        if head in _PLAIN_FIELD_ALIASES or head == "lines":
            key, val = _plain_pair(seg)
            fields[key] = val
            continue
        if re.fullmatch(r"\d+\s*(?:to|-|through|\.\.)\s*\d+", seg, re.I):
            start, end = _plain_lines_value(seg)
            fields["start"], fields["end"] = str(start), str(end)
            continue
        if primary and primary not in fields:
            fields[primary] = seg
        elif primary != "file" and "file" not in fields:
            # `grep MAX_RETRIES src/sync.py`: the second bare value is a file.
            fields["file"] = seg
    fields["action"] = verb
    return _plain_step_from_fields(fields)


def _plain_edit_block_done(raw: str) -> dict | None:
    """R4-BUG-03: a reply already carrying edit blocks is a gather `done` in
    disguise -- advance to the answer phase instead of burning recoveries."""
    upper = (raw or "").upper()
    if any(marker in upper for marker in _PLAIN_EDIT_BLOCK_MARKERS):
        return {"action": "done",
                "reasoning": "model emitted edit blocks; advancing to answer "
                             "phase"}
    return None


def parse_plain_step(text: str, schema=None) -> dict | None:
    """Parse a plain-word gather step into the same dict `chat_json` returns.

    Accepts the taught `action ...` / `key: value` shapes plus R4-BUG-03
    shorthand (`done`, `read a.py lines 1 to 23`, `outline a.py`). A reply
    that already contains edit blocks becomes `done` so `two_phase` gather
    transitions on the first try. Returns None when no action was found.
    Unknown keys are ignored; start/end are coerced to ints; `lines X to Y`
    sets both."""
    raw = (text or "").strip()
    if not raw:
        return None
    # Strip one surrounding code fence if present.
    if raw.startswith("```"):
        raw = raw.strip("`").strip()
        if "\n" in raw:
            head = raw.split("\n", 1)[0].strip()
            if head and not _PLAIN_FIELD_ALIASES.get(head.split(":")[0].lower()):
                raw = raw.split("\n", 1)[1]
    fields: dict[str, str] = {}
    if _plain_kv(raw):
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r"(?P<k>[A-Za-z_][\w]*)\s*:\s*(?P<v>.*)$", line, re.DOTALL)
            if m and m.group("k").lower() in _PLAIN_FIELD_ALIASES:
                fields[m.group("k").lower()] = m.group("v").strip()
    else:
        segs = [s.strip() for s in _PLAIN_SEP_RE.split(raw) if s.strip()]
        for seg in segs:
            key, val = _plain_pair(seg)
            if key:
                fields[key] = val
    if not fields:
        return (_plain_shorthand(raw, schema)
                or _plain_edit_block_done(raw))
    step = _plain_step_from_fields(fields)
    if step is not None:
        return step
    # No explicit `action` field: a shorthand verb may lead the line, and an
    # edit-block reply means the model is ready for the answer phase.
    return _plain_shorthand(raw, schema) or _plain_edit_block_done(raw)


def plain_step_instructions(allow_write: bool = False) -> str:
    """The plain-word step protocol the gather system prompt appends when
    `tool_mode = "plain"`.

    `allow_write=False` (the default, and always the case in a read-only
    `two_phase` gather) keeps the prompt from advertising `write`/`append`,
    which small models otherwise attempt and then get rejected for."""
    content_hint = ("`content` for write/append/todo" if allow_write
                    else "`content` for todo")
    edits_hint = ("" if allow_write else
                  " File edits are not part of gather: they happen after "
                  "`action done`.")
    return ("\n\nReply in PLAIN WORDS, not JSON. One action per reply, in "
            "exactly one of these two forms:\n"
            "  action read / file src/main.py / lines 10 to 40\n"
            "  action: read\n  file: src/main.py\n  start: 10\n  end: 40\n"
            "The action comes first. Use `lines 10 to 40` (or start/end) for "
            "ranges, `pattern` for grep/find, `symbol` for callers/context/"
            f"rename, `command` for run, {content_hint}.{edits_hint} "
            "A shorthand line without the word `action` also works: `read "
            "src/main.py / lines 10 to 40`, `outline src/main.py`, or just "
            "`done`. Reply with `action done` when you have enough. No JSON, "
            "no prose around the step.")
