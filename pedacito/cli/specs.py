"""Declarative CLI subcommand specifications (WP-8203b).

Pure data: every subcommand, its arguments, shared flag groups, nested
subparsers and ``set_defaults`` are described here and materialised by the
shared builder in :mod:`pedacito.cli.parser`. Importing this module stays
dependency-light (only :mod:`argparse` from the stdlib); localized help and
parser-time values are carried as :class:`_Marker` placeholders resolved by
the builder at ``build_parser`` time, so no heavy optional import happens here.

The order of ``COMMAND_SPECS`` is the order argparse lists subcommands in
``--help`` and must not change.
"""

from __future__ import annotations

from argparse import REMAINDER, SUPPRESS

__all__ = ["COMMAND_GROUPS", "COMMAND_SPECS", "SUPPRESS", "REMAINDER", "arg",
           "grp", "mutex", "sub", "t_", "i_", "ot_", "cih_", "ref_", "LANGS",
           "TIERS"]


class _Marker:
    """A build-time placeholder resolved by the parser builder."""

    __slots__ = ("tag", "args")

    def __init__(self, tag: str, *args):
        self.tag = tag
        self.args = args


def t_(key: str) -> _Marker:
    """Localized help via ``t(key)`` (the build_parser active language)."""
    return _Marker("t", key)


def i_(key: str) -> _Marker:
    """Localized help via ``i18n.t(key)`` (current language at build time)."""
    return _Marker("i18n", key)


def ot_(key: str, fallback: str) -> _Marker:
    """Localized help with an English fallback (``_opt_text``)."""
    return _Marker("opt_text", key, fallback)


def cih_(text: str) -> _Marker:
    """The lazy ``config --init`` help string (``_ConfigInitHelp``)."""
    return _Marker("cih", text)


def ref_(name: str) -> _Marker:
    """A reference to a parser-module global (action class / type function)."""
    return _Marker("ref", name)


LANGS = _Marker("langs")
TIERS = _Marker("tiers")


def arg(flags, **kw):
    """One ``add_argument`` call: ``flags`` tuple plus keyword arguments."""
    return ("arg", tuple(flags), kw)


def grp(name, **kw):
    """A shared flag group implemented by ``_add_<name>`` in the parser."""
    return (name, kw) if kw else (name,)


def mutex(*items):
    """A mutually exclusive group of ``arg`` items."""
    return ("mutex", list(items))


def sub(children, **kw):
    """Nested subparsers: ``kw`` for add_subparsers, ``children`` command specs."""
    return ("sub", kw, list(children))


# The defaults shared by the daemon/session/protocol commands (set_defaults).
_BASE_DEFAULTS = {
    "apply": False, "review": False, "no_review": True, "refine": False,
    "plan": False, "no_plan": True, "resume": False, "jsonl": False,
    "rpc": False,
}


def _defaults(**over):
    d = dict(_BASE_DEFAULTS)
    d.update(over)
    return d


# WP-9010 (CLI-03): the interactive permission flags shared by `ask`, `chat`,
# `auto` and `tui`. `SUPPRESS` keeps "not passed" absent from the parsed
# namespace (so golden parse snapshots stay byte-identical) and lets dispatch
# fall back to config when the flag is absent via `getattr(args, name, None)`.
_PERMISSION_FLAGS = [
    arg(("--allow-shell",), dest="allow_shell", action="store_true",
        default=SUPPRESS,
        help="enable shell commands (`run`/`diagnose`) for this run; "
             "on an interactive terminal the permission broker still asks "
             "before each one unless the config already allows it"),
    arg(("--allow-write",), dest="allow_write", action="store_true",
        default=SUPPRESS,
        help="enable file writes (`write`/`append`/`move`/`delete`) for "
             "this run; the permission broker still asks before each one "
             "unless the config already allows it"),
    arg(("--permission-mode",), dest="permission_mode",
        choices=("plan", "ask", "accept-edits", "workspace-write", "danger"),
        default=SUPPRESS,
        help="permission posture for this run: plan (read-only), ask (prompt "
             "for every mutation), accept-edits, workspace-write or danger"),
    arg(("--approval-policy",), dest="approval_policy",
        choices=("ask", "never", "auto-safe", "auto-classified"),
        default=SUPPRESS,
        help="how an 'ask' decision is resolved: ask the human, never, "
             "auto-safe (safe read-only/test commands), or auto-classified"),
]

_PERSONA_PACK_FLAG = arg(
    ("--persona-pack",), dest="persona_pack", metavar="ID", default=SUPPRESS,
    help=ot_(
        "cli.opt.persona_pack",
        "stylistic persona pack (default, the_captain, the_maverick, "
        "the_fixer, the_atelier, the_alchemist, or user pack id)",
    ),
)

_AGENT_ROLE_FLAG = arg(
    ("--agent-role",), dest="agent_role", metavar="NAME", default=SUPPRESS,
    help=ot_(
        "cli.opt.agent_role",
        "functional AgentPersona role (planner, builder, reviewer, "
        "tester, documenter, creator); alias for --persona",
    ),
)

# WP-9801: `--loop` is the explicit per-run execution-loop override for
# ask/auto/goal. It shares the `execution_mode` config field with
# `--execution-mode`; an explicit choice always beats the auto-selector.
_LOOP_CHOICES = ("auto", "two_phase", "interleaved", "direct",
                 "micro_step", "deep_refactor")
_LOOP_FLAG = arg(
    ("--loop",), dest="loop", choices=_LOOP_CHOICES, default=SUPPRESS,
    metavar="MODE",
    help=ot_(
        "cli.opt.loop",
        "execution loop for this run: auto (pick from measured model/context/"
        "task signals), two_phase, interleaved, direct, micro_step or "
        "deep_refactor; prints the selected loop and rationale and overrides "
        "execution_mode in the config",
    ),
)


# WP-9014 (CLI-05): the grouped `pdc --help` surface. Every top-level
# command is listed here (or appended to "Other Commands" by the formatter),
# so the 85 flat subcommands become a short, scannable daily-driver menu.
COMMAND_GROUPS = (
    ("Core Daily Commands", (
        "ask", "explain", "tui", "gui", "init", "setup", "auto", "chat",
        "plan", "campaign", "how", "doctor", "project", "map", "index")),
    ("Planning & Campaigns", (
        "goal", "workflow", "schedule", "watch", "recipe", "autopsy",
        "redteam", "eval", "bench", "tune", "scorecard")),
    ("Sessions & Checkpoints", (
        "sessions", "agents", "checkpoints", "tree", "checkout", "recover",
        "undo", "restore", "history", "context", "worktree", "reset", "prune",
        "export", "trajectories", "new", "inbox")),
    ("Models & Config", (
        "models", "config", "profile", "profiles", "calibrate", "mcp", "ide",
        "memory", "trust", "connect", "serve", "remote", "daemon", "instance",
        "procs", "lsp", "tests", "parsers")),
    ("Advanced & Power Tools", (
        "commit", "pr", "issue", "review", "fix-ci", "diagnose", "files",
        "cost", "usage", "artifacts", "tools", "prompt", "rpc", "acp", "workspace",
        "bundle", "create-skill", "pkg", "extensions", "audit", "security", "import",
        "webcheck", "domcheck", "skills", "evidence", "recipes", "rules",
        "rename", "codemod", "image", "update", "deps", "dataset", "train",
        "distill", "debug-report", "supervision", "compare",
        "attempt-compare", "visual")),
)


COMMAND_SPECS = [
    {"name": "init", "help": "one-command repo onboarding: detect the test "
                             "runner/linter, write .pedacitoignore, and draft "
                             "AGENTS.md + .pedacito.toml",
     "description": "One-command repo onboarding. Creates .pedacitoignore, "
                    "drafts AGENTS.md + .pedacito.toml and registers the "
                    "runtime artifacts in .git/info/exclude (never "
                    ".gitignore). At runtime Pedacito keeps its index, "
                    "sessions, checkpoints and logs in <project>/.pedacito/.",
     "args": [
        arg(("project",), nargs="?", default=".",
            help="project directory (default: current directory)"),
        arg(("--root",), default=None, help="project root"),
        arg(("-y", "--yes"), dest="yes", action="store_true",
            help="accept the detected defaults without prompting"),
        arg(("--dry-run",), action="store_true",
            help="show what would be written without writing anything"),
        arg(("--force",), action="store_true",
            help="overwrite an existing AGENTS.md or .pedacito.toml"),
        arg(("--json",), action="store_true",
            help="print the onboarding report as JSON"),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
    ]},
    {"name": "project", "help": "zero-config project auto-detection: test "
                                  "runner, local linters/type-checkers, git "
                                  "status and running local inference servers "
                                  "(offline; loopback probes only)", "args": [
        arg(("paths",), nargs="*", default=["."],
            help="project directory (default: current directory)"),
        arg(("--root",), default=None, help="project root"),
        arg(("--json",), action="store_true",
            help="print the structured detection result as JSON"),
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
    ]},
    {"name": "index", "help": t_("cli.cmd.index"),
     "description": "Build or refresh the index. `pdc index scope ...` "
                    "inspects or edits which folders are indexed "
                    "(.pedacitoignore / .gitignore rules).", "args": [
        grp("common", paths_nargs="*"),
        arg(("--no-summaries",), action="store_true",
            help="static index only; instant, no LLM calls"),
        arg(("--resummarise", "--resummarize"), action="store_true",
            dest="resummarise",
            help="discard cached summaries and regenerate with the "
                 "current model"),
        # Shadow subparser: it is described in help and `pdc index scope`
        # is parsed explicitly by the builder, while a normal `pdc index .`
        # keeps its historical positional parsing.
        sub([{"name": "scope",
              "help": "list/add/remove index scope rules, or write the sane "
                      "built-in defaults into .pedacitoignore",
              "args": [
                  arg(("scope_action",), nargs="?", default="list",
                      choices=("list", "add", "remove", "init-defaults"),
                      help="list (default), add, remove or init-defaults"),
                  arg(("patterns",), nargs="*", default=[],
                      help="patterns for add/remove (gitignore syntax)"),
                  arg(("--depth",), type=int, default=3, metavar="N",
                      help="folder-tree depth for list (default 3)"),
                  arg(("--root",), default=None, help="project root"),
                  arg(("--json",), action="store_true",
                      help="print the scope rules as JSON"),
              ], "defaults": {"index_scope": True}}],
            dest=SUPPRESS, shadow=True),
    ]},
    {"name": "map", "help": t_("cli.cmd.map"), "args": [
        grp("common"),
        arg(("--tier",), choices=["auto", "cards", "dirs", "flat", "ranked"],
            default="auto"),
        arg(("-t", "--task"), default="",
            help="rank the map for this task (as `ask` would see it)"),
    ]},
    {"name": "config", "help": t_("cli.cmd.config"),
     "description": "Inspect or edit the config. Capability preset: "
                    "`pedacito config preset [read-only|standard|full-dev]` "
                    "(aliases: standard-coding, full-dev-browser).",
     "args": [
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        arg(("--json",), action="store_true",
            help="with `config preset`: print the current/applied preset as JSON"),
        arg(("--init",), action="store_true", help=cih_("write a starter config")),
        arg(("--path",), metavar="FILE", help="write --init here instead"),
        arg(("--force",), action="store_true", help="overwrite an existing file"),
        arg(("--check",), action="store_true",
            help="quick connection check: GET /models, verify the configured "
                 "model is listed and test one generation (no structured-"
                 "output probes or local-port scan)"),
        arg(("--doctor",), action="store_true",
            help="full doctor (alias: `pdc doctor`): bounded endpoint probe "
                 "with a FAIL verdict + scan of standard local runtime ports "
                 "(11434, 1234, 8080, 8000) when unreachable, then probe "
                 "structured-output modes (json_schema / json_object / plain), "
                 "context length, tokenizer ratio, tree-sitter status and the "
                 "resolved project environment"),
        arg(("--fix",), action="store_true",
            help="with --doctor: inspect and safely repair common broken "
                 "states (stale context pins, expired/corrupt model cards, "
                 "orphaned run.lock, missing .git/info/exclude, plaintext "
                 "api_key)"),
        arg(("--setup",), action="store_true",
            help="interactive or piped first-run setup: finds a local server, "
                 "scores models for the VRAM/RAM fit, writes and validates a "
                 "compact config with a model-named profile"),
        arg(("--reference",), action="store_true",
            help="print (or with --path, write) the full annotated "
                 "config template"),
        arg(("--upgrade",), action="store_true",
            help="add any new config options from the current "
                 "version to your config file (commented out) "
                 "without overwriting existing settings"),
        arg(("--dry-run",), action="store_true",
            help="with --upgrade: show which new options would be "
                 "added without writing"),
        arg(("--resolved",), action="store_true",
            help="show the post-auto-fit token budgets and which "
                 "were set by an explicit config value vs the "
                 "model card (use with --profile NAME)"),
        arg(("--keys",), action="store_true",
            help="list, test and delete named credential slots "
                 "(Keyring / Env: VAR / Missing; alias: `keys` subcommand)"),
        arg(("--enterprise",), action="store_true",
            help="enterprise provider/transport status or configuration "
                 "(equivalent to `config enterprise`; Azure OpenAI, Amazon "
                 "Bedrock, Vertex AI)"),
        arg(("--provider", "--enterprise-provider"), dest="provider",
            default=None,
            choices=("azure-openai", "aws-bedrock", "google-vertex",
                     "azure", "bedrock", "vertex"),
            help="enterprise provider to configure or validate: "
                 "azure-openai, aws-bedrock or google-vertex"),
        arg(("--resource",), dest="azure_openai_resource", default=None,
            metavar="NAME", help="Azure OpenAI resource name"),
        arg(("--deployment",), dest="azure_openai_deployment", default=None,
            metavar="NAME", help="Azure OpenAI deployment name"),
        arg(("--api-version",), dest="azure_openai_api_version", default=None,
            metavar="VERSION", help="Azure OpenAI api-version query value"),
        arg(("--auth-mode",), dest="azure_openai_auth_mode", default=None,
            metavar="MODE", help="Azure OpenAI auth mode: api-key or aad"),
        arg(("--region",), dest="aws_bedrock_region", default=None,
            metavar="REGION", help="Amazon Bedrock region (e.g. us-east-1)"),
        arg(("--signing-hook",), dest="aws_bedrock_signing_hook", default=None,
            metavar="HOOK", help="Bedrock SigV4 hook: sigv4, boto3 or "
                                 "module:function"),
        arg(("--project", "--vertex-project"), dest="vertex_project",
            default=None, metavar="ID", help="Google Vertex AI project id"),
        arg(("--location", "--vertex-location"), dest="vertex_location",
            default=None, metavar="LOC", help="Google Vertex AI location "
                                                  "(e.g. us-central1)"),
        arg(("--vertex-token-expires-at",), dest="vertex_token_expires_at",
            type=float, default=None, metavar="EPOCH",
            help="Vertex OAuth token expiry metadata (Unix epoch seconds)"),
        arg(("--ca-bundle",), dest="ca_bundle_path", default=None,
            metavar="FILE", help="custom PEM CA bundle path (TLS verification "
                                 "is always enforced)"),
        arg(("--proxy",), dest="proxy", default=None, metavar="URL",
            help="HTTP(S) proxy URL for outbound requests"),
        arg(("--http-proxy",), dest="http_proxy", default=None, metavar="URL",
            help="HTTP proxy URL"),
        arg(("--https-proxy",), dest="https_proxy", default=None, metavar="URL",
            help="HTTPS proxy URL"),
        arg(("--max-cost",), dest="max_cost", type=float, default=None,
            metavar="USD", help="managed session spend ceiling (USD)"),
        arg(("--daily-max-cost",), dest="daily_max_cost", type=float,
            default=None, metavar="USD", help="managed daily spend ceiling "
                                                "(USD, UTC day)"),
        arg(("--strict-cost-budget", "--strict-cost"),
            dest="strict_cost_budget", action="store_true", default=None,
            help="enforce managed spend ceilings strictly (reservation-based)"),
        arg(("--credential-store",), dest="credential_store_path", default=None,
            metavar="FILE", help="encrypted headless credential store file "
                                 "(0600, fail closed)"),
        arg(("--credential-store-key-env",),
            dest="credential_store_key_env", default=None, metavar="VAR",
            help="env var holding the credential-store encryption key"),
        arg(("--credential-id",), dest="credential_id", default=None,
            metavar="ID", help="named enterprise credential id"),
        arg(("--set-credential", "--credential-set"),
            dest="set_credential", action="store_true", default=False,
            help="store an encrypted headless credential for --provider "
                 "(secret via --secret-env or --secret-stdin)"),
        arg(("--secret-env",), dest="secret_env", default=None, metavar="VAR",
            help="read the enterprise secret from env var VAR"),
        arg(("--secret-stdin",), dest="secret_stdin", action="store_true",
            default=False,
            help="read the enterprise secret from stdin (headless, no argv)"),
        arg(("--secret",), dest="credential_secret", default=None, metavar="VAL",
            help="enterprise secret value (prefer --secret-env/--secret-stdin)"),
        arg(("--credential-ref",), dest="enterprise_credential_ref", default=None,
            metavar="REF", help="encrypted store reference for the profile"),
        arg(("--validate",), dest="enterprise_validate", action="store_true",
            default=False, help="offline validation of enterprise settings"),
        arg(("--root",), default=None),
        arg(("--profile",), metavar="NAME"),
        arg(("paths",), nargs="*", default=["."], help=SUPPRESS),
        arg(("--config",), metavar="FILE"),
    ]},
    {"name": "doctor", "help": t_("cli.cmd.doctor"),
     "description": "Alias of `pedacito config --doctor` (bounded endpoint "
                    "probe and full diagnostics). It fails fast with a crisp "
                    "FAIL verdict and scans standard local runtime ports "
                    "(11434 Ollama/Lemonade, 1234 LM Studio, 8080/8000 "
                    "llama.cpp) to suggest a live local server + next command. "
                    "Use `pedacito config --check` for a quick connect/model/"
                    "generation test, or `--json` for the offline structured "
                    "report.",
     "args": [
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        arg(("paths",), nargs="*", default=["."],
            help="the project (default: current directory)"),
        arg(("--root",), default=None, help="project root"),
        arg(("--profile",), metavar="NAME",
            help="apply a [profiles.NAME] block from your config"),
        arg(("--config",), metavar="FILE", help="use this config file as well"),
        arg(("--bundle",), nargs="?", const="", default=None, metavar="OUT_ZIP",
            help=t_("cli.doctor.bundle.help")),
        arg(("--fix",), action="store_true",
            help="inspect and safely repair common broken states (stale "
                 "context pins, expired/corrupt model cards, orphaned "
                 "run.lock, missing .git/info/exclude, plaintext api_key)"),
        arg(("--dry-run",), action="store_true",
            help="with --fix: print the repair plan without changing anything"),
        arg(("--json",), action="store_true",
            help="print the offline structured doctor report (including the "
                 "shared diagnostic record) as JSON; with --bundle prints "
                 "the doctor-bundle metadata"),
    ]},
    {"name": "how", "help": t_("cli.cmd.how"), "args": [
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        arg(("question",), nargs="*",
            help="your question; omit for an interactive prompt"),
        arg(("-q", "--question"), dest="question_opt", metavar="TEXT",
            help="your question (alternative to the positional form)"),
        arg(("--offline", "--no-model", "--fast"), dest="offline",
            action="store_true",
            help="print the deterministic built-in reference only; "
                 "no model server is needed or contacted"),
        arg(("--json",), action="store_true",
            help="print structured matches (GUI paths, CLI commands, "
                 "settings) plus the formatted answer as JSON"),
        arg(("--url", "--server"), dest="url",
            help="server base url override for this help session"),
        arg(("--api-key",), dest="api_key",
            help="API key override for this help session"),
        arg(("--model",), help="model id/name override"),
        arg(("--vram", "--vram-gb"), dest="vram_gb", type=int, metavar="GB",
            help="GPU VRAM in whole gigabytes"),
        arg(("--config",), metavar="FILE", help="use this config file as well"),
        arg(("--profile",), metavar="NAME",
            help="apply a [profiles.NAME] block from your config"),
    ]},
    {"name": "restore", "help": t_("cli.cmd.restore"), "args": [
        arg(("paths",), nargs="*", default=["."],
            help="the project (default: current directory)"),
        arg(("--snapshot",), metavar="NAME",
            help="which snapshot; default is the newest"),
        arg(("--checkpoint",), metavar="CP_ID",
            help="restore from a time-travel checkpoint id (cp_...) "
                 "instead of a backup timestamp"),
        arg(("--root",), default=None),
        arg(("--list",), action="store_true", help="list snapshots and exit"),
        arg(("--dry-run",), action="store_true"),
        arg(("--delete-created",), action="store_true", dest="delete_created",
            help="also delete the files that run created (they "
                 "have no original to restore)"),
        arg(("--baseline", "--all"), dest="baseline", action="store_true",
            help=t_("cli.restore.opt.baseline")),
        arg(("--config",), metavar="FILE"),
    ]},
    {"name": "undo", "help": t_("cli.cmd.undo"), "args": [
        arg(("paths",), nargs="*", default=["."],
            help="the project (default: current directory)"),
        arg(("--root",), default=None),
        arg(("--list",), action="store_true",
            help="show the checkpoint tree instead"),
        arg(("--force",), action="store_true",
            help="revert anyway even when the working tree changed "
                 "outside the run's own edits"),
        arg(("--selective",), action="store_true",
            help="revert only the files the last run touched, preserving "
                 "unrelated external edits"),
        arg(("--root-task", "--root-task-id", "--task-root"),
            dest="root_task_id", default="", metavar="ID",
            help="undo every completed run belonging to root task ID "
                 "(selectively preserves outside edits)"),
        arg(("--dry-run",), action="store_true",
            help="preview what undo would restore/delete without writing"),
    ]},
    {"name": "checkpoints", "help": t_("cli.cmd.checkpoints"), "args": [
        arg(("paths",), nargs="*", default=["."],
            help="the project (default: current directory)"),
        arg(("--root",), default=None),
        arg(("--limit",), type=int, default=0,
            help="show only the newest N checkpoints"),
        arg(("--all",), action="store_true",
            help="show every checkpoint (the default shows the last 10)"),
        arg(("--json",), action="store_true", help="print structured metadata"),
    ]},
    {"name": "tree", "help": t_("cli.cmd.tree"), "args": [
        arg(("paths",), nargs="*", default=["."], help=t_("cli.tree.opt.project")),
        arg(("--root",), default=None, help=t_("cli.tree.opt.root")),
        arg(("--session",), dest="session_id", default="",
            help=t_("cli.tree.opt.session")),
        arg(("--ascii",), action="store_true", help=t_("cli.tree.opt.ascii")),
        arg(("--json",), action="store_true", help=t_("cli.tree.opt.json")),
    ]},
    {"name": "checkout", "help": t_("cli.cmd.checkout"), "args": [
        arg(("id",), help="checkpoint id (a unique prefix works)"),
        arg(("paths",), nargs="*", default=["."],
            help="the project (default: current directory)"),
        arg(("--root",), default=None),
        arg(("--file",), action="append", dest="files", metavar="PATH",
            help="restore only this file; repeatable"),
    ]},
    {"name": "recover", "help": t_("cli.cmd.recover"), "args": [
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        sub([
            {"name": "list", "help": t_("cli.recover.help.list"), "args": [
                arg(("project",), nargs="?", default=".",
                    help=t_("cli.recover.opt.project")),
                arg(("--root",), default=None, help=t_("cli.recover.opt.root")),
                arg(("--lang",), choices=LANGS, default=SUPPRESS,
                    help=t_("cli.opt.lang")),
            ]},
            *[{"name": rec_action, "help": t_(f"cli.recover.help.{rec_action}"),
               "args": [
                   arg(("task_id",), help=t_("cli.recover.opt.task_id")),
                   arg(("project",), nargs="?", default=".",
                       help=t_("cli.recover.opt.project")),
                   arg(("--apply",), action="store_true",
                       help=t_("cli.recover.opt.apply")),
                   arg(("--root",), default=None, help=t_("cli.recover.opt.root")),
                   arg(("--lang",), choices=LANGS, default=SUPPRESS,
                       help=t_("cli.opt.lang")),
               ]} for rec_action in ("resume", "rollback", "cleanup")],
        ], dest="recover_action", required=True,
            metavar="{list,resume,rollback,cleanup}"),
    ]},
    {"name": "export", "help": t_("cli.cmd.export"), "args": [
        arg(("session",), nargs="?", default="last",
            help=t_("cli.export.help.session")),
        arg(("paths",), nargs="?", default=".", help=t_("cli.help.project")),
        arg(("--format", "--fmt"), dest="format",
            choices=("html", "md", "json"), default="md",
            help=t_("cli.export.help.format")),
        arg(("--out",), metavar="FILE", help=t_("cli.export.help.out")),
        arg(("--include-artifacts",), action="store_true",
            dest="include_artifacts", help=t_("cli.export.help.include_artifacts")),
        arg(("--root",), default=None),
    ]},
    {"name": "recipe", "help": t_("cli.cmd.recipe"), "args": [
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        arg(("--safe-mode",), action="store_true", default=SUPPRESS,
            help=t_("cli.opt.safe_mode")),
        sub([
            {"name": "list", "help": t_("cli.recipe.help.list"), "args": [
                arg(("paths",), nargs="?", default=".", help=t_("cli.help.project")),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true", help=t_("cli.help.json")),
            ]},
            {"name": "show", "help": t_("cli.recipe.help.show"), "args": [
                arg(("name",), help=t_("cli.recipe.help.name")),
                arg(("paths",), nargs="?", default=".", help=t_("cli.help.project")),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true", help=t_("cli.help.json")),
            ]},
            {"name": "run", "help": t_("cli.recipe.help.run"), "args": [
                arg(("name",), help=t_("cli.recipe.help.name")),
                grp("common", paths_nargs="?"),
                arg(("--var",), action="append", default=[], metavar="K=V",
                    help=t_("cli.recipe.help.var")),
                arg(("--dry-run",), dest="dry_run", action="store_true",
                    help=t_("cli.recipe.help.dry_run")),
                arg(("--json",), action="store_true", help=t_("cli.help.json")),
                arg(("--apply",), action="store_true", help=t_("cli.opt.apply")),
                arg(("--plan",), action="store_true", help=t_("cli.recipe.help.plan")),
                arg(("--no-plan",), dest="no_plan", action="store_true",
                    help=t_("cli.recipe.help.no_plan")),
            ]},
        ], dest="recipe_action", required=True, metavar="{list,show,run}"),
    ]},
    {"name": "context", "help": t_("cli.cmd.context"), "args": [
        arg(("paths",), nargs="*", default=["."], help=t_("cli.help.project")),
        arg(("--task",), default="", help=t_("cli.context.help.task")),
        arg(("--json",), action="store_true", help=t_("cli.help.json")),
        arg(("--root",), default=None),
        arg(("--config",), metavar="FILE"),
    ]},
    {"name": "history", "help": t_("cli.cmd.history"), "args": [
        arg(("paths",), nargs="*", default=["."], help=t_("cli.help.project")),
        arg(("--limit",), type=int, default=20, help=t_("cli.history.help.limit")),
        arg(("--search",), metavar="QUERY", help=t_("cli.history.help.search")),
        arg(("--json",), action="store_true", help=t_("cli.help.json")),
        arg(("--root",), default=None),
    ]},
    {"name": "worktree", "help": t_("cli.cmd.worktree"), "args": [
        arg(("action",), choices=["create", "list", "remove"]),
        arg(("name",), nargs="?", default=""),
        arg(("--root",), default=None,
            help="the repository (default: current directory)"),
        arg(("--base",), default="HEAD",
            help="commit/branch for a new worktree (default: HEAD)"),
        arg(("--dirty",), choices=["refuse", "carry_over", "stash"],
            default="refuse",
            help="with create: what to do with uncommitted changes "
                 "(default: refuse; carry_over copies them in, "
                 "stash stashes them first)"),
        arg(("--force",), action="store_true",
            help="with remove: discard modified/untracked files"),
        arg(("--keep-branch",), dest="keep_branch", action="store_true",
            help="with remove: keep the pedacito/<name> branch"),
    ]},
    {"name": "commit", "help": t_("cli.cmd.commit"), "args": [
        arg(("paths",), nargs="*", default=["."],
            help="the project (default: current directory)"),
        arg(("--root",), default=None),
        arg(("--all",), action="store_true",
            help="stage every change first (git add -A)"),
        arg(("-m", "--message"), default=None,
            help="use this commit message instead of drafting one"),
        arg(("--no-model",), dest="no_model", action="store_true",
            help="draft the message deterministically, with no "
                 "model server call"),
        arg(("-y", "--yes"), action="store_true",
            help="commit without asking for confirmation"),
        arg(("--allow-secrets",), dest="allow_secrets", action="store_true",
            help="commit even when the staged diff matches a "
                 "secret pattern (explicit override)"),
        arg(("--signoff", "-s"), dest="signoff", action="store_true",
            help="add a DCO Signed-off-by trailer (git commit --signoff)"),
        arg(("--gpg-sign", "--sign"), dest="gpg_sign", nargs="?",
            const=True, default=None, metavar="KEY",
            help="sign the commit with GPG or SSH (-S[<key>]); key optional"),
        arg(("--config",), metavar="FILE", help="use this config file as well"),
        arg(("--profile",), metavar="NAME",
            help="apply a [profiles.NAME] block from your config"),
    ]},
    {"name": "pr", "help": t_("cli.cmd.pr"), "args": [
        arg(("paths",), nargs="*", default=["."],
            help="the project (default: current directory)"),
        arg(("--root",), default=None),
        arg(("--base",), default="main",
            help="base branch for the pull request (default: main)"),
        arg(("--draft",), action="store_true",
            help="open the pull request as a draft"),
        arg(("--title",), default=None,
            help="use this title instead of drafting one"),
        arg(("--body",), default=None,
            help="use this body instead of drafting one"),
        arg(("--dry-run",), dest="dry_run", action="store_true",
            help="print the drafted title/body; never call gh"),
        arg(("-y", "--yes"), action="store_true",
            help="open the pull request without confirming"),
        arg(("--no-model",), dest="no_model", action="store_true",
            help="draft the title/body deterministically, with no "
                 "model server call"),
        arg(("--config",), metavar="FILE", help="use this config file as well"),
        arg(("--profile",), metavar="NAME",
            help="apply a [profiles.NAME] block from your config"),
        arg(("--watch",), action="store_true", help=t_("cli.pr.opt.watch")),
        arg(("--pr",), dest="pr", default=None, metavar="NUM",
            help=t_("cli.pr.opt.pr")),
        arg(("--interval",), type=float, default=30.0, metavar="SECONDS",
            help=t_("cli.pr.opt.interval")),
        arg(("--max-cycles",), dest="max_cycles", type=int, default=20,
            metavar="N", help=t_("cli.pr.opt.max_cycles")),
        arg(("--max-cost",), dest="max_cost", type=float, default=0.0,
            metavar="USD", help=t_("cli.pr.opt.max_cost")),
        arg(("--once",), action="store_true", help=t_("cli.pr.opt.once")),
        arg(("--json",), action="store_true", help=t_("cli.help.json")),
    ]},
    {"name": "issue", "help": t_("cli.cmd.issue"), "args": [
        arg(("ref",), nargs="?", default=None, help=t_("cli.issue.help.ref")),
        arg(("project",), nargs="?", default=".", help=t_("cli.issue.help.project")),
        arg(("--apply",), action="store_true", help=t_("cli.issue.opt.apply")),
        arg(("--branch",), default=None, metavar="NAME",
            help=t_("cli.issue.opt.branch")),
        arg(("--draft",), action="store_true", help=t_("cli.issue.opt.draft")),
        arg(("--dry-run",), dest="dry_run", action="store_true",
            help=t_("cli.issue.opt.dry_run")),
        arg(("--no-model",), dest="no_model", action="store_true",
            help=t_("cli.issue.opt.no_model")),
        arg(("--offline",), dest="offline", action="store_true",
            help="run the local Issue-to-PR workflow with no network/gh calls"),
        arg(("--no-network",), dest="no_network", action="store_true",
            help="alias for --offline: zero network calls"),
        arg(("--brief",), default=None, metavar="FILE",
            help="local issue brief file (or text) for offline intake"),
        arg(("--patch",), default=None, metavar="FILE",
            help="local unified patch to apply in the offline workflow"),
        arg(("--check", "--verify-cmd",), dest="verify_cmd", default=None,
            metavar="COMMAND",
            help="local verification command for the offline workflow"),
        arg(("--title",), default=None, metavar="TEXT",
            help="override the issue/PR title"),
        arg(("--base",), default=None, metavar="BRANCH",
            help="base branch name (default: main)"),
        arg(("--resume",), default=None, metavar="ID",
            help="load and resume an issue workflow task from disk"),
        arg(("--task-id", "--id"), dest="task_id", default=None, metavar="ID",
            help="issue workflow task id for --approve/--push mutations"),
        arg(("--interrupt",), dest="interrupt_after_review", action="store_true",
            help="stop after hunk review (resumable from disk)"),
        arg(("--approve",), default=None, metavar="REVISION",
            help="approve the task at this exact revision"),
        arg(("--head-sha",), dest="head_sha", default=None, metavar="SHA",
            help="exact head_sha bound to the approval"),
        arg(("--authorize",), dest="authorize", action="store_true",
            help="explicitly authorize a remote mutation"),
        arg(("--authority",), dest="authority", action="store_true",
            help="explicit authority flag for remote mutations"),
        arg(("--classify-ci",), dest="classify_ci", default=None, metavar="TEXT",
            help="classify CI/log evidence (text or file) as queued capacity "
                 "delay, code failure or passed"),
        arg(("--push",), dest="push_branch", action="store_true",
            help="with --authorize: push the branch (remote mutation)"),
        arg(("--comment",), default=None, metavar="TEXT",
            help="with --authorize: post a PR comment (remote mutation)"),
        arg(("--json",), action="store_true", help=t_("cli.help.json")),
    ]},
    {"name": "review", "help": t_("cli.cmd.review"), "args": [
        arg(("project",), nargs="?", default=".", help=t_("cli.review.help.project")),
        arg(("--base",), default="main", metavar="BRANCH",
            help=t_("cli.review.opt.base")),
        arg(("--pr",), dest="pr", default=None, metavar="NUM",
            help=t_("cli.review.opt.pr")),
        arg(("--post",), action="store_true", help=t_("cli.review.opt.post")),
        arg(("--dry-run",), dest="dry_run", action="store_true",
            help=t_("cli.review.opt.dry_run")),
        arg(("--no-model",), dest="no_model", action="store_true",
            help=t_("cli.review.opt.no_model")),
        arg(("--json",), action="store_true", help=t_("cli.help.json")),
    ]},
    {"name": "fix-ci", "help": t_("cli.cmd.fix_ci"), "args": [
        arg(("project",), nargs="?", default=".", help=t_("cli.fix_ci.help.project")),
        arg(("--pr",), dest="pr", default=None, metavar="NUM",
            help=t_("cli.fix_ci.opt.pr")),
        arg(("--run-id",), dest="run_id", default=None, metavar="ID",
            help=t_("cli.fix_ci.opt.run_id")),
        arg(("--log",), dest="log", default=None, metavar="FILE",
            help=t_("cli.fix_ci.opt.log")),
        arg(("--worktree",), action="store_true", help=t_("cli.fix_ci.opt.worktree")),
        arg(("--dry-run",), dest="dry_run", action="store_true",
            help=t_("cli.fix_ci.opt.dry_run")),
        arg(("--json",), action="store_true", help=t_("cli.help.json")),
    ]},
    {"name": "diagnose", "aliases": ["diag"], "help": t_("cli.cmd.diagnose"),
     "args": [
        arg(("path",), nargs="?", default=None,
            help="the project (default: current directory)"),
        arg(("--root",), default=None,
            help="the project (default: current directory)"),
        arg(("--file",), default="",
            help="restrict to one project-relative file"),
    ]},
    {"name": "files", "help": t_("cli.cmd.files"), "args": [grp("common")]},
    {"name": "cost", "help": t_("cli.cmd.cost"), "args": [
        grp("common"),
        arg(("--tps",), type=float, default=25.0, help="your tokens/sec"),
    ]},
    {"name": "usage", "help": ot_(
        "cli.cmd.usage", "read-only usage and cost evidence report"), "args": [
        arg(("root_path",), nargs="?", default=None,
            help="project directory (default: current directory)"),
        arg(("--root",), default=None, help="project root"),
        arg(("--scope",), choices=("session", "tree", "project",
                                   "campaign", "day"), default=None,
            help=ot_("cli.usage.opt.scope",
                     "report scope: session, tree, project, campaign or day")),
        arg(("--session",), dest="session_id", default="",
            help=ot_("cli.usage.opt.session",
                     "session id for the usage scope")),
        arg(("--tree", "--root-task"), dest="root_task_id", default="",
            help=ot_("cli.usage.opt.tree",
                     "root task/tree id for the usage scope")),
        arg(("--project", "--project-id"), dest="project_id", default="",
            help=ot_("cli.usage.opt.project",
                     "project ledger id for the usage scope")),
        arg(("--campaign",), dest="campaign_id", default="",
            help=ot_("cli.usage.opt.campaign",
                     "campaign id for the usage scope")),
        arg(("--day",), default=None, metavar="YYYY-MM-DD",
            help=ot_("cli.usage.opt.day",
                     "attribute attempts to this calendar day")),
        arg(("--timezone",), default="UTC", metavar="IANA",
            help=ot_("cli.usage.opt.timezone",
                     "IANA reporting timezone (default: UTC; enforcement stays UTC)")),
        arg(("--breakdown",), action="append", default=[],
            metavar="NAME", help=ot_(
                "cli.usage.opt.breakdown",
                "rollup breakdown(s): session, root, project, campaign, day, "
                "model, provider, upstream, role, attempt, or all")),
        arg(("--refresh",), action="store_true",
            help=ot_("cli.usage.opt.refresh",
                     "re-read the durable ledger snapshot (read-only; never calls a model)")),
        arg(("--json",), action="store_true",
            help=ot_("cli.usage.opt.json",
                     "print the redacted versioned JSON usage report")),
        arg(("--csv",), action="store_true",
            help=ot_("cli.usage.opt.csv",
                     "print attempt rows as injection-safe CSV")),
        arg(("--output",), default=None, metavar="PATH",
            help=ot_("cli.usage.opt.output",
                     "write JSON/CSV/human output to PATH instead of stdout")),
        arg(("--legacy-receipt",), dest="legacy_receipt", default=None,
            metavar="PATH",
            help=ot_("cli.usage.opt.legacy_receipt",
                     "read a pre-WP-9619 receipt under this project's receipts/ "
                     "directory conservatively")),
    ]},
    {"name": "parsers", "help": t_("cli.cmd.parsers"), "args": [
        sub([
            {"name": "prefetch", "help": t_("cli.parsers.prefetch"), "args": [
                arg(("--languages",), nargs="*", default=None, metavar="LANG",
                    help="grammar names to fetch (default: the common set)"),
            ]},
        ], dest="parsers_action", required=True),
    ]},
    {"name": "ask", "help": t_("cli.cmd.ask"),
     "description": t_("cli.cmd.ask_desc"),
     "args": [
        # M2: `--task-file` supplies the task, so an omitted project target
        # must default to the current directory instead of failing argparse.
        grp("common", paths_nargs="*"),
        arg(("-t", "--task"), default=None, help=t_("cli.opt.task")),
        arg(("-p", "--print"), dest="print_mode", action="store_true",
            default=SUPPRESS,
            help="scripting mode: print only the task's answer on stdout "
                 "(no prompts, no review page, quiet stderr); also accepts "
                 "`pdc ask \"fix the bug\"` or `echo \"fix the bug\" | pdc ask`"),
        arg(("--task-file",), dest="task_file", metavar="PATH", default=None,
            help="read the task text from this file instead of "
                 "-t (a UTF-8 .md/.txt); '-' reads stdin. Avoids "
                 "PowerShell quoting failures on long tasks"),
        arg(("--quiet",), action="store_true",
            help="suppress the post-task telemetry ribbon (same as "
                 "PEDACITO_TELEMETRY=off); routine hints stay off "
                 "stderr so pipelines do not raise NativeCommandError"),
        arg(("--apply",), action="store_true",
            help=ot_("cli.opt.apply",
                     "write edits to disk -- `pdc ask` is read-only by "
                     "default: this ONE flag is what writes the proposed "
                     "edits (add --allow-write if your config sets "
                     "allow_write = false)")),
        arg(("--review",), action="store_true", help=t_("cli.opt.review")),
        arg(("--no-review",), dest="no_review", action="store_true",
            help=t_("cli.opt.no_review")),
        arg(("--reindex",), action="store_true", help=t_("cli.opt.reindex")),
        arg(("--continue",), dest="continue_", action="store_true",
            help="resume the newest ask checkpoint as context"),
        arg(("--plan",), action="store_true",
            help="split the task into single-focus steps, each run "
                 "in a fresh context (with one re-plan after a "
                 "failure); automatic for multi-part tasks when "
                 "plan_threshold is set, and for tasks that name "
                 "5+ files"),
        arg(("--no-plan",), dest="no_plan", action="store_true",
            help="never auto-plan this task"),
        arg(("--review-plan",), dest="review_plan", action="store_true",
            help="show the plan and ask before running it"),
        arg(("--refine",), action="store_true",
            help="expand the task into a repo-aware specification "
                 "(objective, files, interface contracts, edge "
                 "cases, verification) with the spec architect "
                 "before running it"),
        arg(("--max-minutes",), type=float, default=None,
            help="per-task wall-clock cap: stop the task once this "
                 "many minutes have elapsed (0 = no limit; default "
                 "comes from max_task_seconds)"),
        arg(("--receipt",), metavar="PATH", default=SUPPRESS,
            help=ot_("cli.opt.receipt",
                     "write the run's machine-readable cost receipt JSON "
                     "to PATH (default: .pedacito/receipts/<task>.json)")),
        arg(("--verify-dom",), dest="verify_dom", action="store_true",
            help="after applied web edits, run the headless DOM "
                 "smoke check (needs allow_shell and Playwright); "
                 "flips verify_dom for this run"),
        arg(("--json",), action="store_true",
            help="emit exactly one machine-readable summary object "
                 "on stdout at run end (all human output moves to "
                 "stderr); implies --no-review and never prompts. "
                 "turns = model calls from the run's telemetry"),
        arg(("--verify-cmd", "--verify"), dest="verify_cmd", metavar="COMMAND",
            default=None,
            help="run this verification command once after an "
                 "applied task; overrides auto_verify for this run "
                 "only (in memory, never written to a config file)"),
        arg(("--allow-red",), action="store_true",
            help="exit 0 even when an explicit target file failed to "
                 "apply or --verify-cmd finished RED (the failure is "
                 "reported, not treated as a process failure)"),
        arg(("--save-trajectory",), dest="save_trajectory", action="store_true",
            help="save this run's full ChatML transcript to "
                 ".pedacito/trajectories/ (redacted, local only) "
                 "for SFT/GRPO dataset filtering; same as "
                 "record_trajectories = true for this run only"),
        grp("execution_mode"),
        _LOOP_FLAG,
        grp("allow_tool"),
        grp("persona"),
        _AGENT_ROLE_FLAG,
        _PERSONA_PACK_FLAG,
        grp("background"),
        grp("channels"),
        grp("sandbox_mode"),
        *_PERMISSION_FLAGS,
    ], "defaults": {"paths": ["."]}},
    {"name": "explain", "help": "read-only Q&A about an indexed project",
     "description": "Answer questions about an already-indexed project in "
                    "prose (no edits, no index build). For a coding task that "
                    "may edit files use `pdc ask`.", "args": [
        grp("common"),
        arg(("-q", "--question"), dest="question_opt", metavar="TEXT",
            help="your question; omit for an interactive prompt"),
        arg(("--receipt",), metavar="PATH", default=SUPPRESS,
            help=ot_("cli.opt.receipt",
                     "write the run's machine-readable cost receipt JSON "
                     "to PATH (default: .pedacito/receipts/<task>.json)")),
        _AGENT_ROLE_FLAG,
        _PERSONA_PACK_FLAG,
    ]},
    {"name": "new", "help": t_("cli.cmd.new"), "args": [
        arg(("project",), help="directory for the new project "
                               "(created if missing; must be empty)"),
        arg(("-t", "--task"), default=None, help="one-line project description"),
        arg(("--spec",), metavar="FILE", default=None,
            help="a larger spec document (.md/.txt); may be combined "
                 "with -t, or piped in via stdin"),
        arg(("--image",), action="append", default=[], metavar="FILE",
            help=t_("cli.opt.image")),
        arg(("--plan-only",), dest="plan_only", action="store_true",
            help="stop after the plan + header skeleton; implement "
                 "later with ordinary `ask --apply` runs"),
        arg(("--design",), action="store_true",
            help="design interfaces, data shapes and tests first; "
                 "save .pedacito/design.md and build tests before "
                 "sources"),
        arg(("--apply",), action="store_true",
            help="write the generated files to disk (default: dry run)"),
        arg(("--review",), action="store_true",
            help="build, then sign off on everything in the "
                 "side-by-side reviewer"),
        arg(("--force",), action="store_true",
            help="allow scaffolding into a non-empty directory"),
        arg(("--complex",), action="store_true",
            help="with --apply: after planning and scaffolding, hand "
                 "implementation to the autonomous loop (one task per "
                 "file, fresh context each, resumable PLAN.md)"),
        arg(("--no-complex", "--single"), dest="no_complex", action="store_true",
            help="disable the silent auto-escalation to Complex "
                 "scaffolding for multi-module prompts"),
        arg(("--no-git",), dest="no_git", action="store_true",
            help="do not initialise a git repository in the new project "
                 "directory (the scaffold is still written)"),
        arg(("--verify",), default=None,
            help="(with --complex) shell command run after each task, "
                 "e.g. 'pytest -q'; failures feed back for repair"),
        arg(("--repair",), type=int, default=None,
            help="(with --complex) fix rounds per failing verification"),
        arg(("--max-tasks",), type=int, default=None,
            help="(with --complex) stop after attempting this many tasks"),
        arg(("--max-minutes",), type=int, default=None,
            help="wall-clock minute cap for the whole run: stops "
                 "between calls/files once this many minutes have "
                 "elapsed (0 = no limit; default: auto_max_minutes)"),
        arg(("--keep-going",), action="store_true",
            help="(with --complex) continue past failed tasks "
                 "instead of stopping"),
        arg(("--auto-install",), dest="auto_install", action="store_true",
            help="(with --complex --verify) pip-install a missing "
                 "Python package and retry instead of reporting it"),
        arg(("--url",), help="server base url override"),
        arg(("--model",), help="model id/name override"),
        arg(("--config",), metavar="FILE", help="use this config file as well"),
        arg(("--profile",), metavar="NAME",
            help="apply a [profiles.NAME] block from your config"),
        arg(("--no-review",), dest="no_review", action="store_true"),
        arg(("--auto-delegate", "--auto-route"), dest="auto_route",
            action=ref_("_StoreFlagSource"),
            help="(with --complex) delegate each task to the "
                 "best-matching specialist profile "
                 "(--auto-route is a compatibility alias)"),
        arg(("--no-auto-delegate", "--no-auto-route"), dest="no_auto_route",
            action=ref_("_StoreFlagSource"),
            help="(with --complex) keep every task on the active "
                 "profile (--no-auto-route is a compatibility "
                 "alias)"),
        arg(("--creative",), action="store_true",
            help="creative/design (Builder) mode: the designer "
                 "persona, warmer answer sampling and whole-file "
                 "HTML/CSS rewrites (design tasks are auto-detected "
                 "even without it)"),
        arg(("--refine",), action="store_true",
            help="expand the project description into a concrete, "
                 "sectioned spec (with interface contracts) before "
                 "planning"),
        _PERSONA_PACK_FLAG,
        grp("execution_mode"),
        grp("background"),
    ]},
    {"name": "auto", "help": t_("cli.cmd.auto"), "args": [
        grp("common"),
        arg(("-t", "--task"), default=None,
            help="one-line goal to break into tasks"),
        arg(("--spec",), metavar="FILE", default=None,
            help="a larger spec document (.md/.txt); may be combined "
                 "with -t, or piped in via stdin"),
        arg(("--plan",), metavar="FILE", default=None,
            help="use this task-list file (default: PLAN.md in the "
                 "project root)"),
        arg(("--apply",), action="store_true",
            help="implement the tasks and write edits (default: "
                 "generate/print the plan only)"),
        arg(("--verify",), default=None,
            help="shell command to run after each task, e.g. "
                 "'pytest -q'; a failure feeds back for repair"),
        arg(("--verify-final",), action="store_true",
            help="with --verify, run the command once after the "
                 "LAST unchecked task instead of after every "
                 "task: a whole-goal check cannot pass mid-plan, "
                 "so per-task runs roll back valid partial fixes "
                 "(cheap gates still run every step)"),
        arg(("--repair",), type=int, default=None,
            help="how many fix rounds a failing verification gets"),
        arg(("--diagnostics",), action="store_true",
            help="after each task, run the project's detected "
                 "linter/typechecker and feed findings into the "
                 "repair rounds (only when --verify is not set)"),
        arg(("--refine",), action="store_true",
            help="expand the goal into a concrete, sectioned spec "
                 "(objective, files, interface contracts, edge "
                 "cases, verification) before planning tasks"),
        arg(("--worktree",), default="",
            help="run the plan in an isolated git worktree "
                 ".pedacito/worktrees/NAME (created from --base, "
                 "default HEAD)"),
        arg(("--max-tasks",), type=int, default=None,
            help="stop after attempting this many tasks"),
        arg(("--max-minutes",), type=float, default=None,
            help="stop before starting a task once this many "
                 "minutes have elapsed (fractional floats like 0.5 "
                 "are accepted; 0 = no limit, the default)"),
        arg(("--receipt",), metavar="PATH", default=SUPPRESS,
            help=ot_("cli.opt.receipt",
                     "write the run's machine-readable cost receipt JSON "
                     "to PATH (default: .pedacito/receipts/<task>.json)")),
        arg(("--keep-going",), action="store_true",
            help="continue past failed tasks instead of stopping"),
        arg(("--auto-install",), dest="auto_install", action="store_true",
            help="when --verify fails on a missing Python package, "
                 "pip-install it and retry (off by default)"),
        arg(("--force",), action="store_true",
            help="regenerate the plan file, discarding the existing one"),
        arg(("--force-auto",), dest="force_auto", action="store_true",
            help="skip the Task-vs-Auto suitability nudge and run "
                 "the multi-step loop even for single-pass edits"),
        arg(("-y", "--yes"), action="store_true",
            help="assume yes: skip interactive confirmations, "
                 "including the Task-vs-Auto nudge"),
        grp("execution_mode"),
        _LOOP_FLAG,
        grp("allow_tool"),
        _AGENT_ROLE_FLAG,
        _PERSONA_PACK_FLAG,
        grp("background"),
        grp("sandbox_mode"),
        *_PERMISSION_FLAGS,
    ]},
    {"name": "goal", "help": t_("cli.cmd.goal"), "description": t_("cli.cmd.goal_desc"),
     "args": [
        grp("common", paths_nargs="?"),
        arg(("-c", "--condition"), required=True, help=t_("cli.opt.condition")),
        arg(("--verify",), metavar="CMD", default=None,
            help=t_("cli.opt.goal_verify")),
        arg(("--max-iterations",), type=int, default=None, metavar="N",
            help=t_("cli.opt.goal_max_iterations")),
        arg(("--max-minutes",), type=float, default=None, metavar="M",
            help=t_("cli.opt.goal_max_minutes")),
        arg(("--receipt",), metavar="PATH", default=SUPPRESS,
            help=ot_("cli.opt.receipt",
                     "write the run's machine-readable cost receipt JSON "
                     "to PATH (default: .pedacito/receipts/<task>.json)")),
        arg(("--no-verifier",), dest="no_verifier", action="store_true",
            help=t_("cli.opt.goal_no_verifier")),
        arg(("--json",), action="store_true", help=t_("cli.opt.goal_json")),
        _LOOP_FLAG,
        grp("sandbox_mode"),
    ]},
    {"name": "plan", "help": t_("cli.cmd.plan"), "args": [
        grp("common", paths_nargs="*"),
        arg(("--check",), action="store_true", help=t_("cli.plan.opt.check")),
        arg(("--impact",), action="store_true", help=t_("cli.plan.opt.impact")),
        arg(("--init",), action="store_true", help=t_("cli.plan.opt.init")),
        arg(("--force",), action="store_true", help=t_("cli.plan.opt.force")),
        arg(("--plan",), dest="plan_file", metavar="FILE", default=None,
            help=t_("cli.plan.opt.plan")),
        arg(("--json",), action="store_true", help=t_("cli.plan.opt.json")),
        arg(("--clear",), action="store_true", help=t_("cli.plan.opt.clear")),
        arg(("--purge", "--delete"), dest="purge", action="store_true",
            help=t_("cli.plan.opt.purge")),
        _AGENT_ROLE_FLAG,
        _PERSONA_PACK_FLAG,
    ]},
    {"name": "autopsy", "help": t_("cli.cmd.autopsy"), "args": [
        grp("common", paths_nargs="?"),
        arg(("--last",), action="store_true", help=t_("cli.autopsy.opt.last")),
        arg(("--run",), dest="run", metavar="ID", default=None,
            help=t_("cli.autopsy.opt.run")),
        arg(("--json",), action="store_true", help=t_("cli.autopsy.opt.json")),
    ]},
    {"name": "debug-report",
     "help": ot_("cli.cmd.debug_report", "write a redacted, shareable debug report"),
     "args": [
        grp("common", paths_nargs="?"),
        arg(("--run",), dest="run", metavar="ID", default="last",
            help=ot_("cli.debug_report.opt.run",
                     "classify this run or session id (default: last)")),
        arg(("--out", "-o"), dest="out", metavar="FILE", default=None,
            help=ot_("cli.debug_report.opt.out",
                     "write the report here (.md, or .json with --json)")),
        arg(("--local-only",), dest="local_only", action="store_true",
            help="offline deterministic report only (default; 0 model/network "
                 "calls)"),
        arg(("--no-model",), dest="no_model", action="store_true",
            help=ot_("cli.debug_report.opt.no_model",
                     "deprecated alias for --local-only: collect and render "
                     "deterministically, with no model server call")),
        arg(("--recheck-file", "--recheck-edited"), dest="recheck_file",
            metavar="FILE", default=None,
            help="re-run the redaction gate over a user-edited report file "
                 "before printing or saving it"),
        arg(("--hosted-preview",), dest="hosted_preview",
            action="store_true",
            help="print the exact redacted hosted-assist payload preview and "
                 "one-use consent token (0 model/network calls)"),
        arg(("--hosted-consent",), dest="hosted_consent", metavar="TOKEN",
            default=None,
            help="one-use consent token from --hosted-preview for one hosted "
                 "diagnostic call (requires --max-cost)"),
        arg(("--json",), action="store_true",
            help=ot_("cli.debug_report.opt.json",
                     "print the packet and report as JSON")),
    ]},
    {"name": "redteam", "help": t_("cli.cmd.redteam"), "args": [
        arg(("--mode",), choices=("deterministic", "live"),
            default="deterministic", help=t_("cli.redteam.opt.mode")),
        arg(("--out",), metavar="FILE", default=None,
            help=t_("cli.redteam.opt.out")),
        arg(("--json",), action="store_true", help=t_("cli.redteam.opt.json")),
    ]},
    {"name": "artifacts", "help": t_("cli.cmd.artifacts"), "args": [
        sub([
            {"name": "audit", "help": t_("cli.cmd.artifacts.audit"), "args": [
                arg(("project",), nargs="?", default=None,
                    help=t_("cli.artifacts.opt.project")),
                arg(("--root",), default=None, help=t_("cli.artifacts.opt.root")),
                arg(("--json",), action="store_true",
                    help=t_("cli.artifacts.opt.json")),
            ]},
        ], dest="action", required=True),
    ]},
    {"name": "tools", "help": t_("cli.cmd.tools"), "args": [
        grp("common", paths_nargs="?"),
        arg(("--task",), default="", metavar="TEXT", help=t_("cli.tools.opt.task")),
        grp("allow_tool"),
        arg(("--json",), action="store_true", help=t_("cli.tools.opt.json")),
    ]},
    {"name": "prompt", "help": t_("cli.cmd.prompt"), "args": [
        grp("common", paths_nargs="*"),
        arg(("--explain",), action="store_true", help=t_("cli.prompt.opt.explain")),
        arg(("--last",), action="store_true", help=t_("cli.prompt.opt.last")),
        arg(("--compare",), metavar="RUN_ID", default=None,
            help=t_("cli.prompt.opt.compare")),
        arg(("--json",), action="store_true", help=t_("cli.prompt.opt.json")),
    ]},
    {"name": "chat", "help": t_("cli.cmd.chat"), "args": [
        grp("common"),
        arg(("--apply",), action="store_true"),
        arg(("--review",), action="store_true"),
        arg(("--no-review",), dest="no_review", action="store_true"),
        arg(("--resume",), nargs="?", const="latest", default=None, metavar="ID",
            help="seed the first task with a prior session: the "
                 "newest (no argument), or the session with this "
                 "id/prefix"),
        arg(("--rpc",), action="store_true",
            help="drive the session over stdin/stdout as "
                 "newline-delimited JSON (see `pedacito rpc`)"),
        grp("persona"),
        _AGENT_ROLE_FLAG,
        _PERSONA_PACK_FLAG,
        *_PERMISSION_FLAGS,
    ]},
    {"name": "tui", "help": t_("cli.cmd.tui"), "args": [
        grp("common", paths_nargs="?", dest="project", include_no_think=False),
        arg(("-t", "--task"), default="",
            help="run this task immediately after the screen opens"),
        arg(("--no-apply",), dest="apply", action="store_false", default=True,
            help="start in dry-run mode (edits are previewed only; "
                 "the default in the TUI is apply-on with undo "
                 "backup)"),
        arg(("--no-think",), dest="no_think", action="store_true",
            help="start with disable_thinking on"),
        arg(("--headless",), action="store_true",
            help="scriptable mode: read commands from stdin and "
                 "write plain-text frames to stdout (also selected "
                 "automatically when stdin is not a TTY)"),
        arg(("--width",), type=int, default=None, metavar="COLS",
            help="frame width for scripted/headless runs "
                 "(default: the real terminal size)"),
        arg(("--height",), type=int, default=None, metavar="ROWS",
            help="frame height for scripted/headless runs "
                 "(default: the real terminal size)"),
        arg(("--screen-reader",), dest="screen_reader", action="store_true",
            default=False, help=t_("cli.opt.screen_reader")),
        arg(("--resume",), nargs="?", const="latest", default=SUPPRESS,
            metavar="ID",
            help="seed the first task with a prior TUI session: the newest "
                 "(no argument), or the session with this id/prefix"),
        arg(("--yes",), dest="yes", action="store_true", default=SUPPRESS,
            help="auto-confirm plan/review prompts for scripted runs"),
        arg(("--execution-mode",), dest="execution_mode",
            choices=("two_phase", "interleaved", "auto", "direct",
                     "micro_step", "deep_refactor"), default=SUPPRESS,
            help=t_("cli.opt.execution_mode")),
        _PERSONA_PACK_FLAG,
        grp("sandbox_mode"),
        *_PERMISSION_FLAGS,
    ]},
    {"name": "rpc", "help": t_("cli.cmd.rpc"), "args": [
        grp("common", paths_nargs="?"),
        arg(("--permission-timeout",), type=float, default=None,
            metavar="SECONDS",
            help="how long a gated tool waits for a "
                 "permission_reply before being denied "
                 "(default 120.0)"),
        arg(("--events",), choices=("on", "off"), default="on",
            help="stream the engine's incremental events (default "
                 "on); 'off' keeps only the terminal frames"),
        arg(("--receipt",), metavar="PATH", default=SUPPRESS,
            help=ot_("cli.opt.receipt",
                     "write each run's machine-readable cost receipt JSON "
                     "to PATH (default: .pedacito/receipts/<task>.json)")),
        arg(("--describe",), action="store_true",
            help="print the JSON protocol description (methods and "
                 "envelope) and exit 0"),
    ], "defaults": _defaults(no_plan=False, rpc=True)},
    {"name": "acp", "help": t_("cli.cmd.acp"), "args": [
        grp("common", paths_nargs="?"),
        arg(("--permission-timeout",), type=float, default=None,
            metavar="SECONDS",
            help="how long a gated tool waits for a "
                 "session/request_permission answer before being "
                 "denied (default 120.0)"),
        grp("execution_mode"),
    ], "defaults": _defaults()},
    {"name": "instance", "help": "inspect and manage runtime instances", "args": [
        arg(("action",), nargs="?", default="status",
            choices=("status", "list", "inspect", "create", "restart", "cleanup"),
            help="status shows the active identity; cleanup deletes the instance root"),
        arg(("name",), nargs="?", help="explicit target for inspect/create/restart/cleanup"),
        arg(("--temporary",), action="store_true",
            help="create a process-owned instance (stale when this command exits)"),
        arg(("--yes",), action="store_true",
            help="confirm cleanup or recreation of a stale temporary instance"),
        arg(("--json",), action="store_true", help="print one JSON object"),
    ], "defaults": _defaults()},
    {"name": "daemon", "help": t_("cli.cmd.daemon"), "args": [
        arg(("action",), nargs="?", default="status",
            choices=("start", "stop", "restart", "status", "sessions"),
            help="start, stop, restart, status (default) or sessions"),
        arg(("--port",), type=int, default=0,
            help="loopback port (0 = let the OS choose)"),
        arg(("--foreground",), action="store_true",
            help="run in this process instead of detaching"),
        arg(("--state-dir",), default=None,
            help="directory for daemon.json (default: the "
                 "per-user state folder)"),
        arg(("--json",), action="store_true", help="print one JSON object"),
        grp("channels"),
    ], "defaults": _defaults()},
    {"name": "agents", "help": t_("cli.cmd.agents"), "args": [
        arg(("action",), nargs="?", default="list",
            choices=("list", "attach", "status", "steer", "queue-next", "pause",
                     "resume", "cancel", "diff", "branch", "compare", "retry",
                     "revise-hunk", "update-criteria"),
            help="inspect or control a live daemon session"),
        arg(("session_id",), nargs="?", default="",
            help="the daemon session id (attach/steer/cancel/diff)"),
        arg(("--message",), metavar="TEXT", default="",
            help="note, prompt, retry strategy, branch [checkpoint], two attempt "
                 "ids or HUNK_ID BASE_REVISION REPLACEMENT"),
        arg(("--root",), default=None,
            help="workspace root used to resolve a session when SESSION_ID is "
                 "omitted (default: current directory)"),
        arg(("--command-id",), default="", help="stable id for duplicate acknowledgments"),
        arg(("--expected-version",), default="", help="require this status snapshot version"),
        arg(("--json",), action="store_true", help="print one JSON object"),
        arg(("--state-dir",), default=None,
            help="daemon state directory to read (default: the "
                 "per-user state folder)"),
        grp("channels"),
    ], "defaults": _defaults()},
    {"name": "sessions", "help": t_("cli.sessions.cmd"),
     "description": t_("cli.sessions.desc"), "args": [
        arg(("action",), nargs="?", default="list",
            choices=("list", "search", "rename", "pin", "unpin",
                     "archive", "unarchive", "gc",
                     "prune-worktrees", "worktree", "folder", "tag",
                     "bulk"),
            help=t_("cli.sessions.opt.action")),
        arg(("target",), nargs="?", default="",
            help=t_("cli.sessions.opt.target")),
        arg(("value",), nargs="?", default="",
            help=t_("cli.sessions.opt.value")),
        arg(("rest",), nargs="*", default=[],
            help=t_("cli.sessions.opt.rest")),
        arg(("-q", "--search"), dest="search_query", metavar="QUERY", default="",
            help=t_("cli.sessions.opt.search")),
        arg(("--scope",), choices=("repo", "worktrees", "all"), default="repo",
            help=t_("cli.sessions.opt.scope")),
        arg(("--group", "--group-by"), dest="group_by",
            choices=("folder", "project", "status", "tag"), default="",
            help=t_("cli.sessions.opt.group_by")),
        arg(("--folder",), dest="folder", default=None, metavar="NAME",
            help=t_("cli.sessions.opt.folder")),
        arg(("--tag",), dest="tag", default="", metavar="TAG",
            help=t_("cli.sessions.opt.tag")),
        arg(("--model",), dest="model", default="", metavar="MODEL",
            help=t_("cli.sessions.opt.model")),
        arg(("--branch",), metavar="NAME", default="",
            help=t_("cli.sessions.opt.branch")),
        arg(("--from-pr",), dest="from_pr", metavar="URL_OR_NUM", default="",
            help=t_("cli.sessions.opt.from_pr")),
        arg(("--archived",), action="store_true",
            help=t_("cli.sessions.opt.archived")),
        arg(("--pinned",), action="store_true",
            help=t_("cli.sessions.opt.pinned")),
        arg(("--limit",), type=int, default=20,
            help=t_("cli.sessions.opt.limit")),
        arg(("--dry-run",), action="store_true",
            help=t_("cli.sessions.opt.dry_run")),
        arg(("--apply",), action="store_true",
            help=t_("cli.sessions.opt.apply")),
        arg(("--archive-days",), dest="archive_days", type=int, default=None,
            metavar="N", help=t_("cli.sessions.opt.archive_days")),
        arg(("--tool-days",), dest="tool_days", type=int, default=None,
            metavar="N", help=t_("cli.sessions.opt.tool_days")),
        arg(("--scratch-days",), dest="scratch_days", type=int, default=None,
            metavar="N", help=t_("cli.sessions.opt.scratch_days")),
        arg(("--json",), action="store_true",
            help=t_("cli.sessions.opt.json")),
        arg(("--state-dir",), default=None,
            help=t_("cli.sessions.opt.state_dir")),
        arg(("--project",), default=None,
            help=t_("cli.sessions.opt.project")),
        arg(("--force",), action="store_true",
            help=t_("cli.sessions.opt.force")),
        arg(("--ids",), dest="ids", nargs="+", default=None, metavar="ID",
            help=t_("cli.sessions.opt.ids")),
        arg(("--delete-after",), action="store_true",
            help=t_("cli.sessions.opt.delete_after")),
        arg(("--keep-branch",), dest="keep_branch", action="store_true",
            help=t_("cli.sessions.opt.keep_branch")),
        arg(("--allow-secrets",), dest="allow_secrets", action="store_true",
            help=t_("cli.sessions.opt.allow_secrets")),
        arg(("--target-branch",), dest="target_branch", default="",
            metavar="BRANCH", help=t_("cli.sessions.opt.target_branch")),
    ], "defaults": _defaults()},
    {"name": "workflow", "help": t_("cli.cmd.workflow"), "args": [
        sub([
            {"name": "list", "help": t_("cli.workflow.help.list"), "args": [
                arg(("--root",), default=None, help=t_("cli.workflow.opt.root")),
                arg(("--json",), action="store_true",
                    help=t_("cli.workflow.opt.json")),
                arg(("--personas",), action="store_true",
                    help=t_("cli.workflow.opt.personas")),
            ]},
            {"name": "validate", "help": t_("cli.workflow.help.validate"), "args": [
                arg(("target",), nargs="+", help=t_("cli.workflow.opt.target")),
                arg(("--root",), default=None, help=t_("cli.workflow.opt.root")),
                arg(("--json",), action="store_true",
                    help=t_("cli.workflow.opt.json")),
            ]},
            {"name": "run", "help": t_("cli.workflow.help.run"), "args": [
                arg(("target",), help=t_("cli.workflow.opt.target")),
                arg(("--root",), default=None, help=t_("cli.workflow.opt.root")),
                arg(("--config",), metavar="FILE", default=None,
                    help=t_("cli.workflow.opt.config")),
                arg(("--profile",), metavar="NAME", default=None,
                    help=t_("cli.workflow.opt.profile")),
                arg(("--max-cost",), dest="max_cost", type=float, default=None,
                    metavar="USD", help=t_("cli.workflow.opt.max_cost")),
                arg(("--max-minutes",), dest="max_minutes", type=float,
                    default=None, metavar="N",
                    help=t_("cli.workflow.opt.max_minutes")),
                arg(("--json",), action="store_true",
                    help=t_("cli.workflow.opt.json")),
            ]},
            {"name": "resume", "help": t_("cli.workflow.help.resume"), "args": [
                arg(("run_id",), help=t_("cli.workflow.opt.run_id")),
                arg(("--root",), default=None, help=t_("cli.workflow.opt.root")),
                arg(("--config",), metavar="FILE", default=None,
                    help=t_("cli.workflow.opt.config")),
                arg(("--profile",), metavar="NAME", default=None,
                    help=t_("cli.workflow.opt.profile")),
                arg(("--json",), action="store_true",
                    help=t_("cli.workflow.opt.json")),
            ]},
            {"name": "status", "help": t_("cli.workflow.help.status"), "args": [
                arg(("run_id",), nargs="?", default="",
                    help=t_("cli.workflow.opt.run_id")),
                arg(("--root",), default=None, help=t_("cli.workflow.opt.root")),
                arg(("--json",), action="store_true",
                    help=t_("cli.workflow.opt.json")),
            ]},
        ], dest="workflow_action", required=True),
    ], "defaults": _defaults(paths=None)},
    {"name": "workspace", "help": t_("cli.cmd.workspace"), "args": [
        sub([
            {"name": "init", "help": t_("cli.workspace.help.init"), "args": [
                arg(("--root",), default=None, help=t_("cli.workspace.opt.root")),
                arg(("--force",), action="store_true",
                    help=t_("cli.workspace.opt.force")),
            ]},
            {"name": "list", "help": t_("cli.workspace.help.list"), "args": [
                arg(("--root",), default=None, help=t_("cli.workspace.opt.root")),
                arg(("--json",), action="store_true",
                    help=t_("cli.workspace.opt.json")),
            ]},
            {"name": "status", "help": t_("cli.workspace.help.status"), "args": [
                arg(("--root",), default=None, help=t_("cli.workspace.opt.root")),
                arg(("--json",), action="store_true",
                    help=t_("cli.workspace.opt.json")),
            ]},
            {"name": "index", "help": t_("cli.workspace.help.index"), "args": [
                arg(("--root",), default=None, help=t_("cli.workspace.opt.root")),
                arg(("--json",), action="store_true",
                    help=t_("cli.workspace.opt.json")),
            ]},
        ], dest="workspace_action", required=True),
    ], "defaults": _defaults(paths=None)},
    {"name": "campaign", "help": "plan-first multi-work-package campaigns",
     "args": [
        sub([
            {"name": "plan", "help": "plan a campaign and save it (not approved)",
             "args": [
                arg(("goal",), nargs="*", default=[],
                    help="the campaign goal (quote it when it has spaces)"),
                arg(("--spec",), metavar="FILE", default=None,
                    help="JSON or Markdown work-package spec"),
                arg(("--max-cost",), type=float, default=None, metavar="USD",
                    help="cost cap for the whole campaign"),
                arg(("--max-minutes",), type=float, default=None, metavar="MIN",
                    help="wall-clock cap for the whole campaign"),
                arg(("--no-worktrees",), action="store_true",
                    help="always run serially; never create git worktrees"),
                arg(("--root",), default=None),
                arg(("--config",), metavar="FILE",
                    help="use this config file as well"),
                arg(("--profile",), metavar="NAME",
                    help="apply a [profiles.NAME] block from your config"),
                _PERSONA_PACK_FLAG,
                arg(("--json",), action="store_true"),
            ]},
            {"name": "approve", "help": "approve a saved campaign plan",
             "args": [
                arg(("campaign_id",), help="the campaign id (camp_...)"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "run", "help": "run an approved campaign",
             "args": [
                arg(("campaign_id",), help="the campaign id (camp_...)"),
                arg(("--allow-unsafe-self-edit",),
                    dest="allow_unsafe_self_edit", action="store_true",
                    help="allow an editable in-place self-hosting campaign"),
                grp("channels"),
                arg(("--root",), default=None),
                arg(("--config",), metavar="FILE",
                    help="use this config file as well"),
                arg(("--profile",), metavar="NAME",
                    help="apply a [profiles.NAME] block from your config"),
                _PERSONA_PACK_FLAG,
                arg(("--json",), action="store_true"),
            ]},
            {"name": "resume", "help": "resume an interrupted campaign",
             "args": [
                arg(("campaign_id",), help="the campaign id (camp_...)"),
                arg(("--allow-unsafe-self-edit",),
                    dest="allow_unsafe_self_edit", action="store_true",
                    help="allow an editable in-place self-hosting campaign"),
                grp("channels"),
                arg(("--root",), default=None),
                arg(("--config",), metavar="FILE",
                    help="use this config file as well"),
                arg(("--profile",), metavar="NAME",
                    help="apply a [profiles.NAME] block from your config"),
                _PERSONA_PACK_FLAG,
                arg(("--json",), action="store_true"),
            ]},
            {"name": "status", "help": "show one campaign, or list them",
             "args": [
                arg(("campaign_id",), nargs="?", default="",
                    help="the campaign id (omit to list campaigns)"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "list", "help": "list saved campaigns",
             "args": [
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "report", "help": "print a campaign handoff report",
             "args": [
                arg(("campaign_id",), help="the campaign id (camp_...)"),
                arg(("--root",), default=None),
                _PERSONA_PACK_FLAG,
                arg(("--json",), action="store_true"),
            ]},
            {"name": "self-check", "help": "check self-hosting safety",
             "args": [
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "gate", "help": "approve or reject a gated work package",
             "args": [
                arg(("campaign_id",), help="the campaign id (camp_...)"),
                arg(("wp_id",), help="the work package id"),
                arg(("decision",), choices=("approve", "reject"),
                    help="approve or reject the gated package"),
                arg(("--reason",), default="",
                    help="operator note for the decision (reject)"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "pause", "help": "pause a campaign",
             "args": [
                arg(("campaign_id",), help="the campaign id (camp_...)"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "takeover", "help": "pause and hand one package to the operator",
             "args": [
                arg(("campaign_id",), help="the campaign id (camp_...)"),
                arg(("wp_id",), help="the work package id"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "restore", "help": "roll a package back to its checkpoint",
             "args": [
                arg(("campaign_id",), help="the campaign id (camp_...)"),
                arg(("wp_id",), help="the work package id"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "rescue", "help": "bounded WP-9613 hybrid rescue workflow (preview/consent/dispatch/apply)",
             "args": [
                arg(("rescue_action",), choices=("preview", "narrow", "decline",
                    "local-retry", "authorize", "dispatch", "apply", "status"),
                    help="scoped rescue step"),
                arg(("--spec",), metavar="FILE", default=None,
                    help="JSON file with blocker/destination/segments/files/params"),
                arg(("--preview-id",), dest="preview_id", default=""),
                arg(("--nonce",), default=""),
                arg(("--consultation-id",), dest="consultation_id", default=""),
                arg(("--verify-command",), dest="verify_command", default="",
                    help="local verification command run after applying advice"),
                arg(("--model",), default="",
                    help="local model name for local-retry"),
                arg(("--run-local",), dest="run_local", action="store_true",
                    help="execute local-retry against a local loopback model"),
                arg(("--max-cost",), dest="max_cost_usd", type=float, default=None,
                    help="maximum liability bound for this preview (USD)"),
                arg(("--root",), default=None),
                arg(("--config",), metavar="FILE",
                    help="use this config file as well"),
                arg(("--profile",), metavar="NAME",
                    help="apply a [profiles.NAME] block from your config"),
                arg(("--json",), action="store_true"),
            ]},
        ], dest="campaign_action", required=True,
            metavar="{plan,approve,run,resume,status,list,report,self-check,gate,pause,takeover,restore,rescue}"),
     ]},
    {"name": "schedule", "help": t_("cli.cmd.schedule"), "args": [
        arg(("action",), nargs="?", default="list",
            choices=("list", "add", "remove", "run-once", "start"),
            help="list, add, remove, run-once or start "
                 "(default: list)"),
        arg(("spec_id",), nargs="?", default="",
            help="schedule id (remove / run-once)"),
        arg(("--id",), default="", metavar="ID", help="schedule id (add)"),
        arg(("--cron",), default="", metavar="EXPR",
            help="5-field cron expression, e.g. '0 9 * * 1-5' "
                 "(add)"),
        arg(("--project",), default=None, metavar="DIR",
            help="project root (add; default: current dir)"),
        arg(("-t", "--task"), default="", metavar="TEXT", help="task text (add)"),
        arg(("--mode",), default="auto", choices=("auto", "two_phase", "interleaved"),
            help="task engine for the run (add; default auto)"),
        arg(("--max-cost",), type=float, default=0.50, metavar="USD",
            help="cost cap per run (add)"),
        arg(("--max-minutes",), type=float, default=10.0, metavar="N",
            help="time cap per run, minutes (add)"),
        arg(("--poll-seconds",), type=float, default=15.0, metavar="N",
            help="poll interval (start)"),
        arg(("--trigger-mode",), dest="trigger_mode",
            choices=("observe", "active"), default=None,
            help="trigger mode (background/scheduled default: observe; "
                 "explicit run-once defaults to active)"),
        arg(("--observe",), action="store_true",
            help="force observe mode: log proposed action with zero side effects"),
        arg(("--json",), action="store_true", help="print one JSON object"),
    ], "defaults": _defaults()},
    {"name": "watch", "help": t_("cli.cmd.watch"), "args": [
        arg(("project",), nargs="?", default=".",
            help="project root (default: current directory)"),
        arg(("--glob",), action="append", default=[], metavar="PATTERN",
            help="fnmatch glob to watch; repeatable (default: *)"),
        arg(("-t", "--task"), default="", metavar="TEXT",
            help="task to run when a watched file changes "
                 "(required)"),
        arg(("--debounce-ms",), type=int, default=1500, metavar="N",
            help="quiet period before a burst of saves fires "
                 "once (default: 1500)"),
        arg(("--max-cost",), type=float, default=0.50, metavar="USD",
            help="cost cap per triggered run"),
        arg(("--max-minutes",), type=float, default=5.0, metavar="N",
            help="time cap per triggered run; with --once --wait, "
                 "the wait deadline (minutes)"),
        arg(("--once",), action="store_true", help=t_("cli.watch.opt.once")),
        arg(("--wait",), action="store_true", help=t_("cli.watch.opt.wait")),
        arg(("--trigger-mode",), dest="trigger_mode",
            choices=("observe", "active"), default=None,
            help="trigger mode (watch triggers default: observe; "
                 "owner promotion switches to active)"),
        arg(("--observe",), action="store_true",
            help="force observe mode: log proposed action with zero side effects"),
        arg(("--json",), action="store_true", help="print one JSON object"),
    ], "defaults": _defaults()},
    {"name": "calibrate", "help": t_("cli.cmd.calibrate"), "args": [
        arg(("--recalibrate",), action="store_true",
            help="measure again even if a fresh card exists"),
        arg(("--all",), action="store_true",
            help="calibrate every LOCAL profile in turn (hosted "
                 "profiles are skipped; fresh cards are skipped "
                 "unless --recalibrate)"),
        arg(("-y", "--yes"), action="store_true",
            help="skip the confirmation prompt (with --all)"),
        arg(("--quick",), action="store_true",
            help="skip the long-context and capability probes"),
        arg(("--repeats",), type=int, default=None,
            help="run each probe this many times (default: 3, or 1 "
                 "with --quick) and record the mean and spread"),
        *[arg((flag,)) for flag in ("--url", "--model", "--config", "--profile")],
        arg(("--root",), default=None),
        arg(("paths",), nargs="*", default=["."], help=SUPPRESS),
    ]},
    {"name": "models", "help": t_("cli.cmd.models"), "args": [
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        arg(("action",), nargs="?", default="show",
            choices=["scan", "show", "list", "refresh", "pull", "serve", "pack",
                     "recommend", "update-catalog"],
            help=t_("cli.models.help.action")),
        arg(("target",), nargs="?", default="", metavar="MODEL",
            help=t_("cli.models.pack.target")),
        arg(("pack_target",), nargs="?", default="", metavar="NAME_OR_FILE",
            help=t_("cli.models.pack.target_name")),
        arg(("--runtime",), choices=["ollama", "lemonade", "llama.cpp"],
            default="",
            help="runtime for pull/serve (ollama, lemonade, llama.cpp)"),
        arg(("--port",), type=int, default=None, metavar="PORT",
            help="TCP port for models serve"),
        arg(("--dry-run",), dest="dry_run", action="store_true",
            help="with pull/serve: print the exact argv/endpoint without executing"),
        arg(("--offline",), action="store_true", default=SUPPRESS,
            help="skip live network access: with update-catalog use only the "
                 "cached or bundled offline catalog; with show build the "
                 "report (and the WP-9306 economy explanation) from local "
                 "config only"),
        arg(("--root",), default=None, help="project root (with models serve)"),
        arg(("--json",), action="store_true", help=t_("cli.models.help.json")),
        arg(("--url",), action="append", default=[], metavar="URL",
            help="server base url to probe; repeatable"),
        arg(("--api-key-env",), metavar="VAR",
            help="environment variable holding the API key "
                 "(hosted servers only)"),
        arg(("--provider",), metavar="ID",
            help="rescan an already-configured hosted provider (profile name "
                 "or provider id), reusing its saved base_url and credential"),
        arg(("--keep-default",), dest="keep_default", action="store_true",
            help="keep the current default_profile (do not change it) when "
                 "importing scanned models"),
        arg(("--match",), metavar="PATTERN",
            help="only consider models whose id matches (fnmatch)"),
        mutex(
            arg(("--all",), action="store_true",
                help="include models the server has not loaded"),
            arg(("--loaded",), action="store_true",
                help="only models the server reports as loaded"),
        ),
        arg(("--calibrate",), choices=["none", "quick", "full"], default=None,
            help="calibrate selected models (local default: quick; "
                 "hosted: only when given)"),
        arg(("-y", "--yes"), action="store_true",
            help="confirm model pull/serve or select all matching models"),
        arg(("--vram-gb",), type=int, default=None, metavar="GB",
            help="GPU VRAM of the server machine (asked if omitted)"),
        arg(("--config",), metavar="FILE",
            help="write profiles to this config file "
                 "(default: the user config)"),
        arg(("--profile",), metavar="NAME",
            help="show this profile's snapshot (with show)"),
        arg(("--model",), metavar="ID",
            help="model id override (with show/pull/serve)"),
        arg(("--pack-profile",), action="append", default=[], metavar="NAME",
            help=t_("cli.models.pack.profile")),
        arg(("--out",), metavar="FILE", help=t_("cli.models.pack.out")),
        arg(("--apply",), action="store_true", help=t_("cli.models.pack.apply")),
        arg(("--status",), dest="catalog_status", action="store_true",
            default=SUPPRESS,
            help=ot_("cli.models.catalog.status",
                     "with update-catalog: show the active signed catalog "
                     "revision, source, dates, pin and cache paths")),
        arg(("--check",), dest="catalog_check", action="store_true",
            default=SUPPRESS,
            help=ot_("cli.models.catalog.check",
                     "with update-catalog: check for a signed catalog update "
                     "without activating it (offline-safe)")),
        arg(("--preview",), dest="catalog_preview", action="store_true",
            default=SUPPRESS,
            help=ot_("cli.models.catalog.preview",
                     "with update-catalog --import FILE: validate the signed "
                     "bundle and print the diff without activating it")),
        arg(("--pin",), dest="pin", metavar="REV", default=SUPPRESS,
            help=ot_("cli.models.catalog.pin",
                     "with update-catalog: pin the catalog to a known "
                     "revision (active/bundled/LKG); REV none clears the pin")),
        arg(("--import",), dest="catalog_import", metavar="FILE",
            default=SUPPRESS,
            help=ot_("cli.models.catalog.import",
                     "with update-catalog: verify and activate an offline "
                     "signed catalog bundle FILE (use --preview for a dry run)")),
        arg(("--rollback",), dest="catalog_rollback", action="store_true",
            default=SUPPRESS,
            help=ot_("cli.models.catalog.rollback",
                     "with update-catalog: restore the last-known-good signed "
                     "catalog snapshot")),
    ]},
    {"name": "setup", "help": t_("cli.cmd.setup"),
     "description": "Guided first-run setup. Probes hardware, recommends a "
                    "model that fits the detected VRAM/RAM (never an "
                    "unfiltered 30B+ default), and with --dry-run previews "
                    "every action without writing. Workspace side effects: "
                    "project state lives in <project>/.pedacito/ and its "
                    "runtime artifacts are registered in .git/info/exclude "
                    "(never .gitignore).",
     "args": [
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        arg(("--non-interactive",), dest="non_interactive", action="store_true",
            help="run without interactive prompts"),
        arg(("--runtime",), default="", metavar="NAME",
            help="preferred local runtime (ollama, lemonade, llama.cpp, lmstudio)"),
        arg(("--model",), default="", metavar="ID", help="model id to configure"),
        arg(("--skip-smoke",), dest="skip_smoke", action="store_true",
            help="skip the optional post-setup smoke task"),
        arg(("-y", "--yes"), action="store_true",
            help="confirm model pull/serve and config write"),
        arg(("--dry-run",), dest="dry_run", action="store_true",
            help="probe hardware and print exact actions without executing"),
        arg(("--json",), action="store_true", help="print structured JSON result"),
        arg(("--config",), metavar="FILE", default=None,
            help="target config file (default: user config)"),
        arg(("--root",), default=None,
            help="project root for background serve logs"),
        arg(("--offline",), metavar="BUNDLE_DIR", default=None,
            help=t_("cli.setup.offline")),
        arg(("--lan", "--allow-lan", "--lan-consent"), dest="lan",
            action="store_true",
            help="explicitly consent to probing private LAN server "
                 "candidates (off by default)"),
        arg(("--lan-host",), dest="lan_host", action="append", default=[],
            metavar="HOST", help="LAN host to probe when --lan is given"),
        arg(("--lan-url",), dest="lan_url", action="append", default=[],
            metavar="URL", help="LAN server URL to probe when --lan is given"),
        arg(("--manual",), action="store_true",
            help="skip automatic download/server launch; use the manual "
                 "path and show the config snippet"),
        arg(("--no-practice",), dest="no_practice", action="store_true",
            help="skip the disposable edit/test/undo practice task"),
        arg(("--prefer-4b",), dest="prefer_4b", action="store_true",
            help=t_("cli.setup.prefer_4b")),
        arg(("--max-size-gb",), dest="max_size_gb", type=float, default=None,
            metavar="GB", help=t_("cli.setup.max_size_gb")),
    ]},
    {"name": "bundle", "help": t_("cli.cmd.bundle"), "args": [
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        sub([
            {"name": "create", "help": t_("cli.bundle.create"), "args": [
                arg(("out_dir",), metavar="OUT_DIR",
                    help="directory to create the bundle in"),
                arg(("--include-wheels",), dest="include_wheels",
                    action="store_true",
                    help="also copy local .whl files from "
                         "dist/ or wheelhouse/"),
                arg(("--json",), action="store_true",
                    help="print the manifest as JSON"),
            ]},
            {"name": "verify", "help": t_("cli.bundle.verify"), "args": [
                arg(("bundle_dir",), metavar="BUNDLE_DIR",
                    help="bundle directory to verify"),
                arg(("--json",), action="store_true",
                    help="print the result as JSON"),
            ]},
        ], dest="bundle_action", required=True),
    ]},
    {"name": "profiles", "help": t_("cli.cmd.profiles"), "args": [
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        arg(("--recommend",), action="store_true",
            help="suggest a profile per role, with reasons"),
        arg(("--apply-roles",), dest="apply_roles", action="store_true",
            help="write the recommended roles = {...} (asks first)"),
        arg(("--json",), action="store_true", help="print the profiles as JSON"),
        arg(("-y", "--yes"), action="store_true",
            help="with --apply-roles: do not ask for confirmation"),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
    ]},
    {"name": "profile", "help": t_("cli.cmd.profile"), "args": [
        mutex(
            arg(("--show",), action="store_true",
                help="print the snapshot, last probe and tuning "
                     "(the default)"),
            arg(("--run",), action="store_true",
                help="force one speed/prefill probe of the active "
                     "model"),
            arg(("--reset",), action="store_true",
                help="drop cached measurements and set an "
                     "explicit auto_tune = true to false"),
            arg(("--advise",), action="store_true",
                help="recommend hardware-aware server flags "
                     "(-ngl, -fa, KV quant, MoE) for the active "
                     "model; offline, no model call"),
        ),
        arg(("--lora-adapter",), dest="lora_adapter", metavar="NAME",
            default=None,
            help="set lora_adapter on the selected/active profile "
                 "(server-advertised id or local .gguf adapter path)"),
        arg(("--clear-lora-adapter",), dest="clear_lora_adapter",
            action="store_true",
            help="remove lora_adapter from the selected/active profile"),
        arg(("--json",), action="store_true",
            help="print structured JSON (show/run/advise)"),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
    ]},
    {"name": "reset", "help": t_("cli.cmd.reset"), "args": [
        arg(("paths",), nargs="*", default=["."], help=SUPPRESS),
        arg(("--root",), default=None),
        arg(("--dry-run",), action="store_true",
            help="show what would be removed, then exit"),
        arg(("-y", "--yes"), action="store_true",
            help="do not ask for confirmation"),
        arg(("--keep-memory",), action="store_true",
            help="keep .pedacito/memory.md (remembered facts)"),
        arg(("--keep-config", "--keep-authored"), dest="keep_config",
            action="store_true",
            help="keep authored .pedacito/rules, skills, prompts "
                 "and instruction files"),
        arg(("--force",), action="store_true",
            help="also remove git worktrees under "
                 ".pedacito/worktrees (discards uncommitted work)"),
        arg(("--reindex",), action="store_true",
            help="rebuild the index after the wipe"),
        arg(("--no-summaries",), action="store_true",
            help="with --reindex: build the static index only "
                 "(no model calls)"),
        arg(("--url",), help="server base url (with --reindex)"),
        arg(("--model",), help="model id/name (with --reindex)"),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
    ]},
    {"name": "prune", "help": t_("cli.cmd.prune"), "args": [
        arg(("paths",), nargs="*", default=["."]),
        arg(("--keep-sessions",), type=int, default=None, metavar="N"),
        arg(("--keep-backups",), type=int, default=None, metavar="N"),
        arg(("--keep-events",), dest="keep_events", type=int, default=None,
            metavar="N",
            help="keep the newest N event files (0 keeps every event file)"),
        arg(("--dry-run",), action="store_true"),
        arg(("--root",), default=None),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
    ]},
    {"name": "serve", "help": t_("cli.cmd.serve"), "args": [
        arg(("command",), nargs=REMAINDER,
            help="the command to run; use `-- COMMAND...`"),
        arg(("--name",), default="",
            help="registry name (default: derived from the command)"),
        arg(("--wait",), type=float, default=None,
            help="seconds to wait for a printed URL"),
        arg(("--root",), default=None),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
        arg(("--host",), default=None, metavar="ADDR",
            help="bind address for the remote workspace "
                 "(default 127.0.0.1)"),
        arg(("--port",), type=int, default=None, metavar="N",
            help="port for the remote workspace (default: "
                 "OS-chosen)"),
        arg(("--allow-remote",), action="store_true",
            help="permit a non-loopback bind (requires TLS)"),
        arg(("--tls-cert",), metavar="FILE", default=None,
            help="TLS certificate chain for the remote workspace"),
        arg(("--tls-key",), metavar="FILE", default=None,
            help="TLS private key for the remote workspace"),
        arg(("--tls-self-signed",), action="store_true",
            help="mint an ephemeral self-signed certificate "
                 "(needs openssl on PATH)"),
        arg(("--insecure-lan-http",), action="store_true",
            help="allow plain-HTTP on a non-loopback bind "
                 "(trusted VPN/SSH tunnel only)"),
        arg(("--remote-write",), action="store_true",
            help="let remote/PWA sessions write files and run "
                 "commands (default is read-only review)"),
        arg(("--qr-out",), dest="qr_out", metavar="PATH", default=SUPPRESS,
            help=ot_("cli.serve.opt.qr_out",
                     "write the address-only pairing QR SVG to PATH")),
        arg(("--lang",), choices=LANGS, default=SUPPRESS,
            help=t_("cli.opt.lang")),
    ]},
    {"name": "procs", "help": t_("cli.cmd.procs"), "args": [
        arg(("action",), nargs="?", default="list", choices=["list", "logs", "stop"]),
        arg(("name",), nargs="?", default=""),
        arg(("--tail",), type=int, default=4000,
            help="with logs: last N characters (default 4000)"),
        arg(("--all",), action="store_true",
            help="with list: also show superseded stopped entries"),
        arg(("--root",), default=None),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
    ]},
    {"name": "connect", "help": t_("cli.cmd.connect"), "args": [
        arg(("target",), help="user@host:/project to tunnel to"),
        arg(("--port",), type=int, default=None, metavar="N",
            help="remote workspace port (default 8756)"),
        arg(("--local-port",), type=int, default=None, metavar="N",
            help="local tunnel port (default: OS-chosen)"),
        arg(("--browser",), action="store_true",
            help="open the tunneled URL in the browser "
                 "(the default)"),
        arg(("--no-browser",), action="store_true",
            help="do not open a browser; print the URL only"),
        arg(("--dry-run",), action="store_true",
            help="print the ssh command without running it"),
    ]},
    {"name": "remote", "help": t_("cli.cmd.remote"), "args": [
        arg(("action",), nargs="?", default="pair",
            choices=["pair", "devices", "revoke", "grant"],
            help=ot_("cli.remote.help.action",
                     "pair (issue a fresh code), devices (list paired devices), "
                     "revoke (disconnect one device or --all) or grant (assign "
                     "or inspect a scoped device grant)")),
        arg(("device_id",), nargs="?", default=None, metavar="DEVICE_ID",
            help=ot_("cli.remote.help.device_id",
                     "device id to revoke or grant")),
        arg(("preset",), nargs="?", default=None, metavar="PRESET",
            action=ref_("_OptionalPositionalStore"),
            choices=("view_only", "view-only", "pause_approve",
                     "pause-approve", "pause-approve-diffs",
                     "pause_approve_diffs", "followup_approve",
                     "followup-approve", "follow-up-approve",
                     "follow_up_approve"),
            help=ot_("cli.remote.help.preset",
                     "with grant: view_only, pause_approve (Pause & Approve "
                     "Diffs) or followup_approve (Follow-up + Approve)")),
        arg(("--preset",), dest="preset", default=None, metavar="PRESET",
            choices=("view_only", "view-only", "pause_approve",
                     "pause-approve", "pause-approve-diffs",
                     "pause_approve_diffs", "followup_approve",
                     "followup-approve", "follow-up-approve",
                     "follow_up_approve"),
            help=ot_("cli.remote.help.preset",
                     "with grant: view_only, pause_approve (Pause & Approve "
                     "Diffs) or followup_approve (Follow-up + Approve)")),
        arg(("--project",), default="", metavar="PATH",
            help=ot_("cli.remote.help.project",
                     "with grant: scope the grant to this project path")),
        arg(("--session",), default="", metavar="ID",
            help=ot_("cli.remote.help.session",
                     "with grant: scope the grant to this session id")),
        arg(("--ttl-seconds", "--ttl"), dest="ttl_s", type=float,
            default=None, metavar="SECONDS",
            help=ot_("cli.remote.help.ttl",
                     "with grant: time bound in seconds (bounded by the "
                     "device token expiry)")),
        arg(("--capability",), dest="capability", action="append",
            default=[], metavar="CAP",
            help=ot_("cli.remote.help.capability",
                     "with grant: restrict to a granular capability "
                     "(repeatable)")),
        arg(("--url",), default=None, metavar="URL",
            help=ot_("cli.remote.help.url",
                     "remote workspace base URL (default: http://127.0.0.1:8756 "
                     "or PEDACITO_REMOTE_URL)")),
        arg(("--all",), action="store_true",
            help=ot_("cli.remote.help.all",
                     "with revoke: disconnect every active device")),
        arg(("--qr-out",), dest="qr_out", metavar="PATH", default=None,
            help=ot_("cli.remote.help.qr_out",
                     "with pair: write the address-only QR SVG to PATH")),
        arg(("--name",), default="", metavar="NAME",
            help=ot_("cli.remote.help.name",
                     "optional label for the paired device")),
        arg(("--json",), action="store_true",
            help=ot_("cli.remote.help.json",
                     "print machine-readable JSON")),
        arg(("--lang",), choices=LANGS, default=SUPPRESS,
            help=t_("cli.opt.lang")),
    ]},
    {"name": "lsp", "help": t_("cli.cmd.lsp"), "args": [
        arg(("--file",), required=True, help="project-relative file"),
        arg(("--op",), default="definition",
            choices=["definition", "references", "hover", "diagnostics"]),
        arg(("--line",), type=int, default=1),
        arg(("--column",), type=int, default=1),
        arg(("--root",), default=None),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
    ]},
    {"name": "ide",
     "help": "detect VS Code, Zed, local MCP servers and optional "
             "Node/TypeScript runtimes; explicit one-click opt-in (offline, "
             "never downloads or installs)",
     "args": [
        arg(("action",), nargs="?", default="status",
            choices=["status", "list", "json", "enable"],
            help="status/list/json (read-only detection) or enable <kind> <id> "
                 "(sticky opt-in: editor, mcp, runtime)"),
        arg(("kind",), nargs="?", default="",
            help="with enable: editor, mcp or runtime (or shorthand "
                 "editor:id / vscode / zed / node / typescript)"),
        arg(("id",), nargs="?", default="",
            help="with enable: editor id (vscode/zed), configured MCP server "
                 "name, or runtime id (node/typescript)"),
        arg(("--root",), default=None),
        arg(("--json",), action="store_true",
            help="print machine-readable JSON"),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
        arg(("--lang",), choices=LANGS, default=SUPPRESS,
            help=t_("cli.opt.lang")),
    ]},
    {"name": "mcp", "help": t_("cli.cmd.mcp"), "args": [
        arg(("action",), nargs="?", default="list",
            choices=["list", "status", "login", "logout", "restart", "serve",
                     "add", "remove", "test", "probe"]),
        arg(("name",), nargs="?", default="",
            help="server name for login/logout/restart, or the recipe name "
                 "for add"),
        arg(("--list-recipes",), dest="list_recipes", action="store_true",
            help="print the curated offline MCP recipes (filesystem, github, "
                 "sqlite, postgres, playwright, fetch)"),
        arg(("--project",), dest="project_scope", action="store_true",
            help="with add: write [mcp_servers.<name>] to the project's "
                 ".pedacito.toml instead of the user config"),
        arg(("--force",), action="store_true",
            help="with add: replace an existing server table of the same name"),
        arg(("--dry-run",), action="store_true",
            help="with add: show the recipe/table without writing"),
        arg(("--root",), default=None),
        arg(("--read-only",), action="store_true",
            help="with serve: expose read-only tools only "
                 "(the default)"),
        arg(("--json",), action="store_true",
            help="print machine-readable output"),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
    ]},
    {"name": "memory", "help": t_("cli.cmd.memory"), "args": [
        arg(("paths",), nargs="*", default=["."]),
        arg(("--add",), metavar="TEXT"),
        arg(("--forget",), metavar="TEXT"),
        arg(("--global",), dest="use_global", action="store_true",
            help="use the user-level memory instead of the project's"),
        arg(("--consolidate",), action="store_true",
            help="compact recent session history into a "
                 "consolidated handoff checkpoint "
                 "(.pedacito/consolidated_session.md)"),
        arg(("--root",), default=None),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
    ]},
    {"name": "trust", "help": t_("cli.cmd.trust"), "args": [
        arg(("paths",), nargs="*", default=["."]),
        arg(("--yes",), action="store_true"),
        arg(("--root",), default=None),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
        arg(("--package",), metavar="NAME_OR_PATH", help=t_("cli.trust.package")),
    ]},
    {"name": "create-skill",
     "help": "create a validated skill, command, hook or codemod package", "args": [
        arg(("name",), nargs="?", default=None, metavar="NAME"),
        arg(("--kind",), choices=("skill", "command", "hook", "codemod"),
            default="skill"),
        arg(("--scope",), choices=("project", "user"), default="project"),
        arg(("--prompt",), default="",
            help="description/body source for the artifact"),
        arg(("--from-chat",), action="store_true", dest="from_chat",
            help="read --prompt, or piped stdin when not a TTY"),
        arg(("--dry-run",), action="store_true"),
        arg(("--json",), action="store_true"),
    ]},
    {"name": "pkg", "aliases": ["package"], "help": t_("cli.cmd.pkg"), "args": [
        sub([
            {"name": "install", "help": t_("cli.pkg.install"), "args": [
                arg(("source",)),
                arg(("--scope",), choices=("user", "project"), default="user",
                    help=t_("cli.pkg.opt.scope")),
                arg(("--root",), default=None,
                    help="explicit package container (project root for --scope project)"),
                arg(("--trust",), action="store_true"),
                arg(("--registry",), dest="registry_url", metavar="URL",
                    default=None, help=t_("cli.pkg.opt.registry")),
                arg(("--allow-untrusted",), action="store_true",
                    dest="allow_untrusted", help=t_("cli.pkg.opt.allow_untrusted")),
                arg(("--dry-run",), action="store_true",
                    help=t_("cli.pkg.opt.dry_run")),
                arg(("--json",), action="store_true", help=t_("cli.pkg.opt.json")),
            ]},
            {"name": "search", "help": t_("cli.pkg.search"), "args": [
                arg(("query",), nargs="?", default=""),
                arg(("--tag",), default="", help=t_("cli.pkg.opt.tag")),
                arg(("--capability",), default="",
                    help=t_("cli.pkg.opt.capability")),
                arg(("--registry",), dest="registry_url", metavar="URL",
                    default=None, help=t_("cli.pkg.opt.registry")),
                arg(("--json",), action="store_true", help=t_("cli.pkg.opt.json")),
            ]},
            {"name": "registry", "help": t_("cli.pkg.registry"), "args": [
                sub([
                    *[{"name": reg_action,
                       "help": t_(f"cli.pkg.registry.{reg_action}"), "args": [
                           arg(("--json",), action="store_true",
                               help=t_("cli.pkg.opt.json")),
                       ]} for reg_action in ("list", "sync")],
                    {"name": "add", "help": t_("cli.pkg.registry.add"), "args": [
                        arg(("source",), help=t_("cli.pkg.registry.source")),
                        arg(("--json",), action="store_true",
                            help=t_("cli.pkg.opt.json")),
                    ]},
                    {"name": "remove", "help": t_("cli.pkg.registry.remove"), "args": [
                        arg(("source",), help=t_("cli.pkg.registry.source")),
                        arg(("--json",), action="store_true",
                            help=t_("cli.pkg.opt.json")),
                    ]},
                ], dest="registry_action", required=True,
                    metavar="{list,add,remove,sync}"),
            ]},
            {"name": "uninstall", "help": t_("cli.pkg.uninstall"), "args": [
                arg(("name",)),
                arg(("--scope",), choices=("user", "project"), default="user",
                    help=t_("cli.pkg.opt.scope")),
                arg(("--root",), default=None),
                arg(("--dry-run",), action="store_true",
                    help=t_("cli.pkg.opt.dry_run")),
                arg(("--json",), action="store_true", help=t_("cli.pkg.opt.json")),
            ]},
            *[{"name": action, "help": t_(f"cli.pkg.{action}"), "args": [
                arg(("--scope",), choices=("user", "project"), default=None,
                    help=t_("cli.pkg.opt.scope_both")),
                arg(("--root",), default=None),
                arg(("--dry-run",), action="store_true",
                    help=t_("cli.pkg.opt.dry_run")),
                arg(("--json",), action="store_true", help=t_("cli.pkg.opt.json")),
            ]} for action in ("list", "reload")],
            {"name": "audit", "help": t_("cli.pkg.audit"), "args": [
                arg(("target",)),
                arg(("--scope",), choices=("user", "project"), default="user",
                    help=t_("cli.pkg.opt.scope")),
                arg(("--root",), default=None),
                arg(("--dry-run",), action="store_true",
                    help=t_("cli.pkg.opt.dry_run")),
                arg(("--json",), action="store_true", help=t_("cli.pkg.opt.json")),
            ]},
            {"name": "eval",
             "help": "benchmark package prompt cost and triggers", "args": [
                arg(("target",), metavar="NAME_OR_PATH"),
                mutex(
                    arg(("--offline",), dest="offline", action="store_true",
                        default=True, help="deterministic local audit (default)"),
                    arg(("--live",), dest="offline", action="store_false",
                        help="run selected eval tasks against the model"),
                ),
                arg(("--tasks",), nargs="*", default=[], metavar="ID"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
        ], dest="action", required=True),
    ]},
    {"name": "extensions",
     "help": "discover, install, enable and test local capability extensions",
     "args": [
        sub([
            {"name": "list", "help": "list installed extensions", "args": [
                arg(("--scope",), choices=("user", "project", "all"),
                    default="all"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "discover", "help": "inertly discover store and starter extensions",
             "args": [
                arg(("--scope",), choices=("user", "project", "all"),
                    default="all"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "install", "help": "install a local or bundled extension offline",
             "args": [
                arg(("source",)),
                arg(("--scope",), choices=("user", "project"),
                    default="user"),
                arg(("--root",), default=None),
                arg(("--trust",), action="store_true"),
                arg(("--dry-run",), action="store_true"),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "upgrade", "help": "replace an installed extension (snapshotting the old version)",
             "args": [
                arg(("source",)),
                arg(("--scope",), choices=("user", "project"),
                    default="user"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "enable", "help": "mount and enable an installed extension",
             "args": [
                arg(("name",)),
                arg(("--scope",), choices=("user", "project"),
                    default="user"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "disable", "help": "unwind all effects and disable an extension",
             "args": [
                arg(("name",)),
                arg(("--scope",), choices=("user", "project"),
                    default="user"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "rollback", "help": "restore the previous snapshotted version",
             "args": [
                arg(("name",)),
                arg(("--scope",), choices=("user", "project"),
                    default="user"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "remove", "help": "unwind, uninstall and delete an extension",
             "args": [
                arg(("name",)),
                arg(("--scope",), choices=("user", "project"),
                    default="user"),
                arg(("--root",), default=None),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "test", "help": "offline extension test harness (zero residual effects)",
             "args": [
                arg(("path",)),
                arg(("--json",), action="store_true"),
            ]},
            {"name": "export", "help": "export a sanitized workflow manifest",
             "args": [
                arg(("name",)),
                arg(("--scope",), choices=("user", "project"),
                    default="user"),
                arg(("--root",), default=None),
                arg(("--out",), default=None),
                arg(("--json",), action="store_true"),
            ]},
        ], dest="action", required=True),
    ]},
    {"name": "security",
     "help": ot_("cli.cmd.security.help",
                 "defensive-only local security posture scan (unprivileged, "
                 "offline-safe, explicit scope confirmation)"),
     "description": "Defensive-only local cyber-defense checks: listening "
                    "ports and exposed local services, credential permission "
                    "hygiene, firewall/SSH hardening posture, startup/cron/"
                    "systemd persistence, and offline local package advisory "
                    "summary. Authorized LAN checks, baseline diffing and "
                    "redacted export require explicit scope confirmation and "
                    "consent; public/non-private targets are refused.",
     "args": [
        arg(("--lang",), choices=LANGS, default=SUPPRESS,
            help=t_("cli.opt.lang")),
        sub([
            {"name": "scan",
             "help": ot_("cli.security.scan.help",
                         "run the defensive local security scan"),
             "args": [
                 arg(("--local",), action="store_true",
                     help="run the unprivileged local host scan"),
                 arg(("--lan",), action="store_true",
                     help="force the authorized LAN/TLS scan for supplied "
                          "private/Tailscale targets"),
                 arg(("--cidr",), action="append", default=[],
                     metavar="CIDR",
                     help="private/Tailscale CIDR target; repeatable and "
                          "comma-separated (requires --confirm-scope)"),
                 arg(("--targets",), dest="targets_opt", action="append",
                     default=[], metavar="TARGET",
                     help="target IP/CIDR/localhost/*.ts.net hostname; "
                          "repeatable and comma-separated (requires "
                          "--confirm-scope for non-loopback targets)"),
                 arg(("targets",), nargs="*", default=[], metavar="TARGET",
                     help="optional positional targets (IP, CIDR, localhost, "
                          "*.ts.net)"),
                 arg(("--confirm-scope",), dest="confirm_scope",
                     action="store_true",
                     help="explicitly confirm scanning confirmed private/"
                          "Tailscale non-loopback targets"),
                 arg(("--offline",), dest="offline", action="store_true",
                     default=False,
                     help="offline-safe mode: zero external network calls"),
                 arg(("--json",), action="store_true",
                     help="print the structured scan report as JSON"),
                 arg(("--save-baseline",), dest="save_baseline",
                     action="store_true",
                     help="save the authorized LAN scan report as a 0o600 "
                          "baseline"),
                 arg(("--baseline",), default=None, metavar="PATH",
                     help="baseline JSON path (default: "
                          "~/.config/pedacito/security-lan-baseline.json)"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--lang",), choices=LANGS, default=SUPPRESS,
                     help=t_("cli.opt.lang")),
             ]},
            {"name": "diff",
             "help": ot_("cli.security.diff.help",
                         "diff the latest LAN scan against a saved baseline"),
             "args": [
                 arg(("--baseline",), default=None, metavar="PATH",
                     help="baseline JSON path (default: "
                          "~/.config/pedacito/security-lan-baseline.json)"),
                 arg(("--input",), default=None, metavar="PATH",
                     help="new scan report JSON path (default: latest scan "
                          "in this process or rescan of the baseline scope)"),
                 arg(("--targets",), dest="targets_opt", action="append",
                     default=[], metavar="TARGET",
                     help="optional private/Tailscale targets to rescan"),
                 arg(("targets",), nargs="*", default=[], metavar="TARGET",
                     help="optional positional targets to rescan"),
                 arg(("--confirm-scope",), dest="confirm_scope",
                     action="store_true",
                     help="explicitly confirm non-loopback target scope"),
                 arg(("--offline",), dest="offline", action="store_true",
                     default=False,
                     help="offline-safe diff (rescan skips network calls)"),
                 arg(("--json",), action="store_true",
                     help="print the structured baseline diff as JSON"),
                 arg(("--lang",), choices=LANGS, default=SUPPRESS,
                     help=t_("cli.opt.lang")),
             ]},
            {"name": "export",
             "help": ot_("cli.security.export.help",
                         "export a redacted LAN report (requires --consent)"),
             "args": [
                 arg(("--baseline",), default=None, metavar="PATH",
                     help="baseline/report JSON path to export"),
                 arg(("--input",), default=None, metavar="PATH",
                     help="scan report JSON path to export"),
                 arg(("--out",), default=None, metavar="PATH",
                     help="write the redacted export to this 0o600 file"),
                 arg(("--format",), choices=("json", "text"), default="json",
                     help="export format (default json)"),
                 arg(("--consent",), action="store_true",
                     help="explicit consent to create the redacted export"),
                 arg(("--json",), action="store_true",
                     help="print the export result envelope as JSON"),
                 arg(("--lang",), choices=LANGS, default=SUPPRESS,
                     help=t_("cli.opt.lang")),
             ]},
            {"name": "remediate",
             "help": ot_("cli.security.remediation.help",
                         "preview safe remediation actions (never auto-applies)"),
             "args": [
                 arg(("--preview",), action="store_true",
                     help="preview remediation actions only (default)"),
                 arg(("--consent",), action="store_true",
                     help="acknowledge consent for explicitly selected actions "
                          "(no executor is run by this CLI)"),
                 arg(("--action-ids",), dest="action_ids", action="append",
                     default=[], metavar="ID",
                     help="explicit remediation action id to select; repeatable"),
                 arg(("--baseline",), default=None, metavar="PATH",
                     help="baseline/report JSON path to remediate from"),
                 arg(("--input",), default=None, metavar="PATH",
                     help="scan report JSON path to remediate from"),
                 arg(("--json",), action="store_true",
                     help="print the remediation plan/result as JSON"),
                 arg(("--lang",), choices=LANGS, default=SUPPRESS,
                     help=t_("cli.opt.lang")),
             ]},
        ], dest="security_action", required=True,
           metavar="{scan,diff,export,remediate}"),
     ]},
    {"name": "audit",
     "help": "security-review DAG: scan a repository and fix selected findings",
     "args": [
        arg(("project",), nargs="?", default=None,
            help="project to audit (default: current directory)"),
        arg(("--offline",), action="store_true",
            help="deterministic pre-scan only; zero model calls"),
        arg(("--fix",), nargs="+", default=[], metavar="ID",
            help="apply fixes for these finding ids inside an "
                 "isolated git worktree (never the user's branch)"),
        arg(("--severity",), choices=("critical", "high", "medium", "low"),
            default=None,
            help="only report findings at or above this severity"),
        arg(("--max-cost",), type=float, default=1.0, metavar="FLOAT",
            help="cost ceiling for the agent DAG (USD)"),
        arg(("--max-minutes",), type=float, default=15.0, metavar="FLOAT",
            help="wall-clock ceiling for the DAG"),
        arg(("--json",), action="store_true",
            help="print the report (or patch result) as JSON"),
        arg(("--root",), default=None),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
    ]},
    {"name": "import", "help": t_("cli.cmd.import"), "args": [
        arg(("source",), nargs="?", default="",
            help="legacy importer source (claude, opencode, pi, cursor, mcp) "
                 "or a file/directory path/text to preview"),
        arg(("project",), nargs="?", default="."),
        arg(("--root",), default=None, help="project root (alias for "
                                            "project positional)"),
        arg(("--dry-run",), dest="dry_run", action="store_true",
            help="preview imports without writing anything (safe default)"),
        arg(("--apply",), action="store_true",
            help="write the previewed safe files (creates a rollback snapshot "
                 "first)"),
        arg(("--rollback",), nargs="?", const="latest", default=None,
            metavar="ID", help="restore an offline import snapshot (default: "
                               "latest)"),
        arg(("--kind",), default="auto",
            choices=("auto", "agents", "claude", "instruction", "skill",
                     "prompt", "command", "mcp", "rule", "cursor"),
            help="explicit import kind for path/text previews"),
        arg(("--on-conflict",), dest="on_conflict", default="skip",
            choices=("skip", "overwrite"), help="conflict policy for --apply"),
        arg(("--target-root",), dest="target_root", default=None,
            help="optional subdirectory under root for imported targets"),
        arg(("--overwrite",), action="store_true",
            help="replace existing target files (requires --apply)"),
        arg(("--allow-suspicious-instructions",), action="store_true",
            help="explicitly import instruction content flagged as containing "
                 "shell commands, exfiltration endpoints or injection wording "
                 "(blocked by default)"),
        arg(("--json",), action="store_true",
            help="print the preview/plan and result as JSON"),
    ]},
    {"name": "tests", "help": t_("cli.cmd.tests"), "args": [
        arg(("paths",), nargs="*", default=["."]),
        arg(("--files",), nargs="*", default=[], metavar="FILE"),
        arg(("--root",), default=None),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
    ]},
    {"name": "webcheck", "help": t_("cli.cmd.webcheck"), "args": [
        arg(("paths",), nargs="*", default=["."]),
        arg(("--files",), nargs="*", default=[], metavar="FILE"),
        arg(("--root",), default=None),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
    ]},
    {"name": "domcheck", "help": t_("cli.cmd.domcheck"), "args": [
        arg(("paths",), nargs="*", default=["."]),
        arg(("--entry",), default="", metavar="FILE",
            help="entry HTML to load (default: detected index "
                 "page, or dom_entry from config)"),
        arg(("--timeout",), type=int, default=0, metavar="SECONDS",
            help="cap one page load (default: dom_timeout, 45)"),
        arg(("--snapshot",), metavar="FILE",
            help="save the mounted-DOM snapshot here"),
        arg(("--baseline",), metavar="FILE",
            help="diff the mounted surface against this earlier "
                 "snapshot (regression check)"),
        arg(("--root",), default=None),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
    ]},
    {"name": "skills", "help": t_("cli.cmd.skills"), "args": [
        arg(("words",), nargs="*", default=[],
            help="[list | show NAME | add NAME | draft "
                 "\"PROMPT\" | override NAME --enable|--clear | rm NAME] "
                 "[PROJECT]"),
        arg(("--description",), default="", metavar="TEXT",
            help="one-line description (skills add)"),
        arg(("--triggers",), default="", metavar="K1,K2,...",
            help="comma-separated trigger keywords (skills add)"),
        arg(("--body",), default="", metavar="TEXT",
            help="the checklist body (skills add)"),
        arg(("--enable",), action="store_true",
            help="enable a skill override for the chosen profile "
                 "(skills override)"),
        arg(("--clear",), action="store_true",
            help="clear a skill override for the chosen profile "
                 "(skills override)"),
        arg(("--global",), dest="use_global", action="store_true",
            help="use the user-level skill library instead of "
                 "the project's"),
        arg(("--url",), default=None),
        arg(("--model",), default=None),
        arg(("--root",), default=None),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
        arg(("--json",), action="store_true",
            help="emit machine-readable output (skills list, doctor)"),
    ]},
    {"name": "rename", "help": t_("cli.cmd.rename"), "args": [
        arg(("old",), help="the existing identifier"),
        arg(("new",), help="the new identifier"),
        arg(("--file",), default="", metavar="PATH",
            help="scope: one file and the files that import it "
                 "(default: all indexed project source)"),
        arg(("--strings",), action="store_true",
            help="also rename whole-word occurrences inside "
                 "string literals (test labels, docs that name "
                 "the API); comments stay untouched"),
        arg(("--include-labels",), action="store_true",
            help="also rename test-label strings only (the "
                 "first argument of test/it/describe/suite); "
                 "every other string literal stays untouched"),
        arg(("--apply",), action="store_true",
            help="write the rename (default: dry-run preview "
                 "with unified diffs)"),
        arg(("--root",), default=None),
    ]},
    {"name": "codemod", "help": t_("cli.cmd.codemod"), "args": [
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        sub([
            {"name": "list", "help": t_("cli.codemod.help.list"), "args": [
                arg(("project",), nargs="?", default=".",
                    help=t_("cli.codemod.opt.project")),
                arg(("--root",), default=None, help=t_("cli.codemod.opt.root")),
                arg(("--lang",), choices=LANGS, default=SUPPRESS,
                    help=t_("cli.opt.lang")),
            ]},
            *[{"name": codemod_action,
               "help": t_(f"cli.codemod.help.{codemod_action}"), "args": [
                   arg(("recipe",), help=t_("cli.codemod.opt.recipe")),
                   arg(("project",), nargs="?", default=".",
                       help=t_("cli.codemod.opt.project")),
                   arg(("--file",), required=True, metavar="FILE",
                       help=t_("cli.codemod.opt.file")),
                   arg(("--symbol",), default="", metavar="SYMBOL",
                       help=t_("cli.codemod.opt.symbol")),
                   arg(("--option",), action="append", default=[],
                       metavar="KEY=VALUE", help=t_("cli.codemod.opt.option")),
                   arg(("--root",), default=None, help=t_("cli.codemod.opt.root")),
                   arg(("--config",), metavar="FILE",
                       help=t_("cli.codemod.opt.config")),
                   arg(("--profile",), metavar="NAME",
                       help=t_("cli.codemod.opt.profile")),
                   *([arg(("--allow-write",), dest="allow_write",
                          action="store_true",
                          help=t_("cli.codemod.opt.allow_write"))]
                     if codemod_action == "apply" else []),
                   arg(("--lang",), choices=LANGS, default=SUPPRESS,
                       help=t_("cli.opt.lang")),
               ]} for codemod_action in ("preview", "apply")],
        ], dest="codemod_action", required=True, metavar="{list,preview,apply}"),
    ]},
    {"name": "eval", "help": t_("cli.cmd.eval"), "args": [
        arg(("--task",), action="append", default=[], metavar="ID",
            help="run only this task id; repeatable"),
        arg(("--think", "--effort"), dest="effort",
            choices=("default", "off", "on", "low", "medium",
                     "high", "xhigh", "minimal", "max"), default=None),
        arg(("--out",), metavar="FILE", help="write the JSON report here"),
        arg(("--baseline",), metavar="FILE",
            help="A/B gate: compare this run's metrics with an "
                 "earlier eval --out report; exit nonzero on a "
                 "regression"),
        arg(("--compaction-ab",), action="store_true",
            help="A/B gate: compare EoCC vs legacy compaction "
                 "metrics against --baseline across tier bands"),
        arg(("--tier-band",), choices=TIERS, default="all",
            help="tier band for --compaction-ab (default: all)"),
        arg(("--max-token-growth",), type=ref_("_finite_fraction"), default=0.20,
            metavar="FRAC",
            help="allow this much token growth vs baseline "
                 "(default 0.20)"),
        arg(("--max-time-growth",), type=ref_("_finite_fraction"), default=0.50,
            metavar="FRAC",
            help="allow this much wall-time growth vs baseline "
                 "(default 0.50)"),
        arg(("--repeats",), type=int, default=1, metavar="N",
            help="run the whole task set N times, each repeat with "
                 "its own sampler.seed, and report per-task pass "
                 "counts and mean ± spread (default 1)"),
        arg(("--seed",), type=int, default=None, metavar="S",
            help="base sampler.seed: repeat i uses S+i (default: "
                 "your sampler seed, else 0, when --repeats > 1; "
                 "unset for a single run)"),
        arg(("--scorecard",), metavar="FILE",
            help="also write a schema-v2 scorecard for `bench "
                 "compare`; needs --seed or --repeats > 1 and the "
                 "full task set (no --task)"),
        arg(("--list",), action="store_true", help="list tasks and exit"),
        *[arg((flag,)) for flag in ("--url", "--model", "--config", "--profile")],
        arg(("--root",), default=None),
        grp("execution_mode"),
        arg(("paths",), nargs="*", default=["."], help=SUPPRESS),
    ]},
    {"name": "bench", "help": t_("cli.cmd.bench"), "args": [
        arg(("benchmark",), nargs="?", default="",
            help="benchmark id to run, 'all' to run all six sequentially, "
                 "'economy' for the offline WP-9306 economy benchmark "
                 "readiness comparator, 'intelligence' for WP-9803, or "
                 "'cost' for the WP-9804 real-world vs advertised cost "
                 "benchmark (default: all)"),
        arg(("bench_args",), nargs="*", default=[], help=SUPPRESS),
        arg(("--max-prompt-growth",), type=ref_("_finite_fraction"), default=0.0,
            metavar="FRAC",
            help="bench compare: allowed mean prompt-token growth "
                 "(default 0: none)"),
        arg(("--max-time-growth",), type=ref_("_finite_fraction"), default=0.50,
            metavar="FRAC",
            help="bench compare: allowed mean seconds growth "
                 "(default 0.50)"),
        arg(("--tolerance",), type=ref_("_finite_fraction"), default=1.0,
            metavar="FLOAT",
            help="bench compare: allowed pass/locate/first-apply "
                 "drop in task-equivalents (default 1.0); 0 "
                 "fails any drop"),
        arg(("--list",), action="store_true",
            help="list the six benchmarks and exit"),
        arg(("--recent",), action="store_true",
            help="list recent runs under the benchmarks root and "
                 "exit (no model server needed)"),
        arg(("--dir", "--out-dir"), dest="out_dir", default=None, metavar="DIR",
            help="base directory for benchmark project folders "
                 "(default: config benchmarks_dir, else a "
                 "benchmarks/ folder beside the project)"),
        arg(("--json",), action="store_true",
            help="print structured JSON on stdout for CI "
                 "(progress stays on stderr)"),
        arg(("--strict",), action="store_true",
            help="exit 1 unless every run's overall result is "
                 "PASS (model tests and holdout rubric both); "
                 "with bench compare: same as --tolerance 0"),
        arg(("--model-timeout",), type=int, default=180, metavar="SEC",
            help="timeout for the generated project's own tests "
                 "(default 180)"),
        arg(("--holdout-timeout",), type=int, default=180, metavar="SEC",
            help="timeout for the hidden holdout rubric "
                 "(default 180)"),
        *[arg((flag,)) for flag in ("--url", "--model", "--config", "--profile")],
        arg(("--root",), default=None),
        arg(("--scorecard",), action="store_true",
            help=i_("cli.bench.opt.scorecard")),
        arg(("--out",), metavar="FILE", default=None,
            help=i_("cli.bench.opt.out")),
        arg(("--tiers",), metavar="LIST", default="",
            help=i_("cli.bench.opt.tiers")),
        arg(("--languages",), metavar="LIST", default="",
            help=i_("cli.bench.opt.languages")),
        arg(("--dry-run",), dest="dry_run", action="store_true",
            help=i_("cli.bench.opt.dry_run")),
        arg(("--from-run",), dest="from_run", metavar="FILE", default=None,
            help=i_("cli.bench.opt.from_run")),
        arg(("--import-harness",), dest="import_harness", nargs=2,
            metavar=("NAME", "FILE"), default=None,
            help=i_("cli.bench.opt.import_harness")),
        arg(("--table",), action="store_true", help=i_("cli.bench.opt.table")),
        arg(("--model-id",), dest="model_id", metavar="ID", default="",
            help=i_("cli.bench.opt.model_id")),
        arg(("--quantization",), metavar="NAME", default="",
            help=i_("cli.bench.opt.quantization")),
        arg(("--gpu-name",), dest="gpu_name", metavar="NAME", default="",
            help=i_("cli.bench.opt.gpu_name")),
        arg(("--vram-gb",), dest="vram_gb", type=ref_("_finite_fraction"),
            default=0.0, metavar="GB", help=i_("cli.bench.opt.vram_gb")),
        arg(("--harness-version",), dest="harness_version", metavar="VERSION",
            default="", help=i_("cli.bench.opt.harness_version")),
        arg(("--benchmark-suite",), dest="benchmark_suite", metavar="NAME",
            default="", help=i_("cli.bench.opt.benchmark_suite")),
        arg(("--tasks",), dest="tasks", action="extend", nargs="+",
            default=None, metavar="IDS",
            help="intelligence benchmark: task ids to run (comma or space "
                 "separated; repeatable; default: all six curated tasks)"),
        arg(("--fixture",), dest="fixture", action="append",
            default=SUPPRESS, metavar="NAME",
            help="cost benchmark: fixture name(s) (comma separated, "
                 "repeatable) or a path to a recorded JSON fixture; "
                 "default 'all'"),
        arg(("--format",), dest="format", choices=("text", "json", "csv"),
            default=SUPPRESS,
            help="cost benchmark: stdout/export format (default: text)"),
        arg(("--allow-hosted",), dest="allow_hosted", action="store_true",
            help="intelligence/cost benchmark: explicit consent for a "
                 "non-loopback hosted profile (also requires --max-cost > 0; "
                 "refused with 0 calls otherwise)"),
        arg(("--max-cost",), dest="max_cost", type=ref_("_finite_fraction"),
            default=None, metavar="USD",
            help="intelligence/cost benchmark: finite hard USD cap required "
                 "for hosted runs; enforced before every request"),
        arg(("--export",), dest="export", metavar="FILE", default=None,
            help="intelligence/cost benchmark: write report to FILE "
                 "(.json/.md for intelligence; .json/.csv/.txt for cost)"),
    ]},
    {"name": "tune", "help": t_("cli.cmd.tune"), "args": [
        arg(("project",), nargs="?", default=None, help=t_("cli.tune.opt.project")),
        arg(("--from-traces",), dest="from_traces", action="store_true",
            help=t_("cli.tune.opt.from_traces")),
        arg(("--optimize",), action="store_true", help=t_("cli.tune.opt.optimize")),
        arg(("--apply",), action="store_true", help=t_("cli.tune.opt.apply")),
        arg(("--tier",), metavar="TIER", default="", help=t_("cli.tune.opt.tier")),
        arg(("--min-delta",), dest="min_delta", type=ref_("_finite_fraction"),
            default=0.05, metavar="FLOAT", help=t_("cli.tune.opt.min_delta")),
        arg(("--json",), action="store_true", help=t_("cli.tune.opt.json")),
        *[arg((flag,)) for flag in ("--url", "--model", "--config", "--profile")],
        arg(("--root",), default=None),
    ]},
    {"name": "scorecard", "help": t_("cli.cmd.scorecard"), "args": [
        sub([
            {"name": "render", "help": t_("cli.scorecard.render"), "args": [
                arg(("file",), metavar="FILE", help=t_("cli.scorecard.opt.file")),
            ]},
        ], dest="action", required=True),
    ]},
    {"name": "gui", "help": t_("cli.cmd.gui"),
     "description": "Open the native desktop app or browser GUI. Workspace "
                    "side effects: opens <project>/.pedacito/ (index, "
                    "sessions, checkpoints, logs) and registers runtime "
                    "artifacts in .git/info/exclude (never .gitignore).",
     "args": [
        arg(("project",), nargs="?", default=None,
            help="project folder to open at startup"),
        arg(("--profile",), metavar="NAME", help="model profile for that project"),
        arg(("--port",), type=int, default=0),
        arg(("--no-open",), dest="open_browser", action="store_false"),
        arg(("--browser",), dest="browser_only", action="store_true",
            help="open the standard browser GUI even when the "
                 "native PySide6 desktop shell is installed"),
        arg(("--desktop",), dest="desktop", action="store_true",
            help="request the native PySide6 desktop shell "
                 "(falls back to the standard browser GUI if unavailable)"),
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        _PERSONA_PACK_FLAG,
    ]},
    {"name": "image", "help": t_("cli.cmd.image"), "args": [
        arg(("prompt",), help=t_("cli.image.opt.prompt")),
        arg(("--out",), metavar="FILE", default=None, help=t_("cli.image.opt.out")),
        arg(("--size",), metavar="WxH", default="", help=t_("cli.image.opt.size")),
        arg(("--steps",), type=int, default=0, metavar="N",
            help=t_("cli.image.opt.steps")),
        arg(("--cfg-scale",), dest="cfg_scale", type=float, default=None,
            metavar="F", help=t_("cli.image.opt.cfg_scale")),
        arg(("--seed",), type=int, default=None, metavar="N",
            help=t_("cli.image.opt.seed")),
        arg(("--negative",), metavar="TEXT", default="",
            help=t_("cli.image.opt.negative")),
        arg(("--profile",), metavar="NAME", default=None),
        arg(("--root",), metavar="DIR", default=None),
        arg(("--config",), metavar="FILE", default=None),
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        arg(("--json",), action="store_true", help=t_("cli.image.opt.json")),
    ]},
    {"name": "update", "help": t_("cli.cmd.update"), "args": [
        arg(("--run",), action="store_true",
            help="run the detected upgrade command (pipx/pip); "
                 "editable installs get git instructions"),
        arg(("--config",), help="config file to read check_for_updates from"),
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
    ]},
    {"name": "deps", "help": t_("cli.cmd.deps"), "args": [
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
        arg(("action",), nargs="?", default="status", choices=("status", "install"),
            help="status (default) or install"),
        arg(("extra",), nargs="?", default=None,
            help="extra to install: vision, browser, keyring or "
                 "full"),
        arg(("--json",), action="store_true", help="print status as JSON"),
        arg(("--yes",), dest="yes", action="store_true",
            help="confirm the install without an interactive prompt"),
        arg(("--dry-run",), action="store_true",
            help="print the install command without running it"),
        arg(("--timeout",), type=int, default=300, metavar="SECONDS",
            help="wall-clock cap on the install (default 300)"),
    ], "defaults": _defaults()},
    {"name": "dataset", "help": t_("cli.cmd.dataset"), "args": [
        arg(("sources",), nargs="*", default=["."],
            help="trajectory JSON files, trajectory directories, or project roots"),
        arg(("--out",), required=True, metavar="DIR",
            help="output directory for train.jsonl and val.jsonl"),
        arg(("--format",), choices=("chatml", "sharegpt", "tool_calls"),
            default="chatml", dest="dataset_format"),
        arg(("--include-unverified",), action="store_true"),
        arg(("--edit-format",), action="append", default=[]),
        arg(("--min-turns",), type=int, default=2),
        arg(("--max-tokens",), type=int, default=0),
        arg(("--val-ratio",), type=float, default=0.1),
        arg(("--seed",), type=int, default=42),
        arg(("--no-dedupe",), action="store_true"),
        arg(("--json",), action="store_true"),
    ]},
    {"name": "train", "help": t_("cli.cmd.train"), "args": [
        arg(("base_model",), help="base model identifier"),
        arg(("--backend",), choices=("unsloth", "mlx", "llama_factory", "axolotl"),
            default=None),
        arg(("--dataset-dir",), required=True, metavar="DIR"),
        arg(("--output",), required=True, metavar="DIR"),
        arg(("--qlora-r",), type=int, default=16),
        arg(("--max-seq-len",), type=int, default=8192),
        arg(("--license",), dest="license_id", default=""),
        arg(("--yes",), action="store_true"),
        arg(("--dry-run",), action="store_true"),
        arg(("--timeout",), type=int, default=14400),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
        arg(("--root",), default=None),
        arg(("--json",), action="store_true"),
    ]},
    {"name": "distill", "help": t_("cli.cmd.distill"), "args": [
        arg(("--teacher-profile",), required=True),
        arg(("--task",), action="append", required=True, metavar="TEXT"),
        arg(("--max-cost",), type=float, default=None, metavar="USD"),
        arg(("--dry-run",), action="store_true"),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
        arg(("--root",), default=None),
        arg(("--json",), action="store_true"),
    ]},
    {"name": "evolve",
     "help": "copy-and-adapt the harness one mechanism at a time in isolated "
             "worktrees; promote only on min_delta clearance (offline-safe)",
     "args": [
        sub([
            {"name": "run",
             "help": "run the evolution loop and archive every candidate",
             "args": [
                 arg(("--track",), choices=("retrieval", "harness"),
                     default="retrieval",
                     help="track: retrieval (zero-extra-call pure-Python) or "
                          "harness (prompts/verifiers/tool wrappers)"),
                 arg(("--iterations",), type=int, default=5, metavar="N",
                     help="evolution iterations (default 5)"),
                 arg(("--population",), type=int, default=1, metavar="N",
                     help="parents sampled per iteration across the frontier "
                          "(default 1)"),
                 arg(("--min-delta",), type=ref_("_finite_fraction"),
                     default=0.02, metavar="F",
                     help="promotion noise margin (default 0.02)"),
                 arg(("--dry-run",), action="store_true",
                     help="run the loop without persisting the archive"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--json",), action="store_true",
                     help="print the run summary as JSON"),
             ]},
            {"name": "status",
             "help": "list a run's candidates and their status", "args": [
                 arg(("--run-id",), dest="run_id", default=None, metavar="ID",
                     help="run id (default: the latest)"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--json",), action="store_true",
                     help="print the candidates as JSON"),
             ]},
            {"name": "frontier",
             "help": "show the current Pareto frontier (accuracy vs. tokens)",
             "args": [
                 arg(("--run-id",), dest="run_id", default=None, metavar="ID",
                     help="run id (default: the latest)"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--json",), action="store_true",
                     help="print the frontier as JSON"),
             ]},
            {"name": "inspect",
             "help": "inspect one candidate's meta, diff and scores", "args": [
                 arg(("candidate_id",), help="candidate id (or 'baseline')"),
                 arg(("--run-id",), dest="run_id", default=None, metavar="ID",
                     help="run id (default: the latest)"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--json",), action="store_true",
                     help="print the candidate as JSON"),
             ]},
            {"name": "promote",
             "help": "preview (default) or apply a candidate into the live tree",
             "args": [
                 arg(("candidate_id",), help="candidate id"),
                 arg(("--run-id",), dest="run_id", default=None, metavar="ID",
                     help="run id (default: the latest)"),
                 arg(("--apply",), action="store_true",
                     help="write the candidate's patch to the project "
                          "(default: dry-run preview)"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--json",), action="store_true",
                     help="print the preview or result as JSON"),
             ]},
        ], dest="evolve_action", required=True),
     ]},
    {"name": "evidence",
     "help": "bounded cited evidence primitives (impact, failure, completion) "
             "and evidence recipes over pedacito/evidence-v1",
     "args": [
        sub([
            {"name": "impact",
             "help": "cited definitions, callers, importers and affected tests",
             "args": [
                 arg(("target",), nargs="?", default="",
                     help="optional project-relative file path"),
                 arg(("--symbol",), default="", metavar="NAME",
                     help="symbol name to trace"),
                 arg(("--variant",), choices=("auto", "full", "small"),
                     default="auto", help="evidence cap variant"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true",
                     help="print the evidence envelope as JSON"),
             ]},
            {"name": "failure",
             "help": "sanitized, cited failure extraction from a saved log",
             "args": [
                 arg(("log",), nargs="?", default="",
                     help="saved log path (project-relative or inside root)"),
                 arg(("--log-text",), dest="log_text", default="", metavar="TEXT",
                     help="raw log text when not reading a file"),
                 arg(("--repro-key",), dest="repro_key", default="", metavar="KEY",
                     help="optional REPRO_REGISTRY key"),
                 arg(("--variant",), choices=("auto", "full", "small"),
                     default="auto", help="evidence cap variant"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true",
                     help="print the evidence envelope as JSON"),
             ]},
            {"name": "completion",
             "help": "requirement-to-diff/check completion evidence",
             "args": [
                 arg(("--task",), default="", metavar="TEXT",
                     help="task or requirement text"),
                 arg(("--variant",), choices=("auto", "full", "small"),
                     default="auto", help="evidence cap variant"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true",
                     help="print the evidence envelope as JSON"),
             ]},
            {"name": "recipes",
             "help": "list, show, select or render read-only evidence recipes",
             "args": [
                 arg(("recipe_op",), nargs="?", default="list",
                     choices=("list", "show", "select", "render"),
                     help="list (default), show, select or render"),
                 arg(("name",), nargs="?", default="",
                     help="evidence recipe name (for show/render)"),
                 arg(("--task",), default="", metavar="TEXT",
                     help="task text (for select)"),
                 arg(("--var",), action="append", default=[], metavar="K=V",
                     help="template variable (for render); repeatable"),
                 arg(("--variant",), choices=("auto", "full", "small"),
                     default="auto", help="checklist variant"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true",
                     help="print structured JSON"),
             ]},
        ], dest="evidence_action", required=True),
     ]},
    # WP-9621 workstream B: owner-only session cutover chain controls.
    # Appended last so the existing --help subcommand order is preserved.
    {"name": "cutover", "help": ot_(
        "cli.cmd.cutover",
        "owner-only session cutover chain: preview, save, confirm, cancel, "
        "edit, disable, status and resume"),
     "description": "Manage the opt-in WP-9621 session cutover policy on the "
                    "canonical routed-session billing ledger. Every action "
                    "except status is owner-only and uses an expected-revision "
                    "compare-and-swap; viewing and refreshing never call a "
                    "model (zero inference). When no chain is enabled the "
                    "legacy dispatch path is preserved.", "args": [
        arg(("action",), nargs="?", default="status",
            choices=("status", "preview", "save", "confirm", "cancel",
                     "edit", "disable", "resume"),
            help=ot_("cli.cutover.opt.action",
                     "status (default), preview, save, confirm, cancel, "
                     "edit, disable or resume")),
        arg(("--policy",), default=None, metavar="SOURCE",
            help=ot_("cli.cutover.opt.policy",
                     "policy JSON document: a file path or inline JSON")),
        arg(("--expected-revision",), dest="expected_revision", type=int,
            default=None, metavar="N",
            help=ot_("cli.cutover.opt.expected_revision",
                     "expected current policy revision (compare-and-swap)")),
        arg(("--stage",), dest="resulting_stage", type=int, default=None,
            metavar="N",
            help=ot_("cli.cutover.opt.stage",
                     "explicit resulting stage for save/edit (0..len(rules))")),
        arg(("--resume-stage",), dest="resume_stage", type=int, default=None,
            metavar="N",
            help=ot_("cli.cutover.opt.resume_stage",
                     "monotonic resume stage for resume (may only advance)")),
        arg(("--expected-stage-revision",), dest="expected_stage_revision",
            type=int, default=None, metavar="N",
            help=ot_("cli.cutover.opt.expected_stage_revision",
                     "expected stage revision for resume")),
        arg(("--session",), default=None, metavar="ID",
            help=ot_("cli.cutover.opt.session",
                     "session whose canonical cutover ledger to operate on")),
        arg(("--yes", "-y"), dest="yes", action="store_true",
            help=ot_("cli.cutover.opt.yes",
                     "confirm the shown consequences without prompting")),
        arg(("--json",), dest="json", action="store_true",
            help=ot_("cli.cutover.opt.json",
                     "print the versioned JSON payload (zero inference)")),
        arg(("--root",), default=None, help="project root"),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
        arg(("--actor",), default=None,
            help=ot_("cli.cutover.opt.actor",
                     "authenticated actor id recorded on owner mutations")),
        arg(("--delegated",), dest="delegated", action="store_true",
            help=ot_("cli.cutover.opt.delegated",
                     "present a delegated worker identity (rejected: owner-only)")),
        arg(("--read-only",), dest="read_only", action="store_true",
            help=ot_("cli.cutover.opt.read_only",
                     "present a read-only handle identity (rejected)")),
        arg(("--project-controlled",), dest="project_controlled",
            action="store_true",
            help=ot_("cli.cutover.opt.project_controlled",
                     "present a project-controlled identity (rejected)")),
        arg(("--lang",), choices=LANGS, default=SUPPRESS, help=t_("cli.opt.lang")),
     ]},
    # WP-9902 Part B: unified Project Inbox, attention-preserving supervision
    # and on-demand isolated model attempt comparison.
    {"name": "inbox", "help": "unified Project Inbox: blocked work, pending "
                              "approvals, agents, sessions, worktrees, notes, "
                              "spend and results inside the workspace hierarchy",
     "args": [
        arg(("action",), nargs="?", default="list",
            choices=("list", "show", "locate", "revise", "resume"),
            help="list, show, locate, revise or resume (default: list)"),
        arg(("target",), nargs="?", default="",
            help="item/review/session/requirement target"),
        arg(("--item", "--item-id"), dest="item_id", default="",
            help="inbox item id for show/detail"),
        arg(("--kind",), default="", help="inbox item kind"),
        arg(("--session", "--session-id"), dest="session_id", default="",
            help="session id"),
        arg(("--review", "--review-id"), dest="review_id", default="",
            help="staged review id"),
        arg(("--requirement", "--requirement-id"), dest="requirement_id",
            default="", help="requirement clause id (e.g. R1)"),
        arg(("--clause",), default="", help="requirement clause id alias"),
        arg(("--rel", "--file"), dest="rel", default="",
            help="review file path (for show/revise)"),
        arg(("--hunk", "--hunk-id"), dest="hunk_id", default="",
            help="hunk id or index for revise"),
        arg(("--hunk-index",), dest="hunk_index", type=int, default=None,
            help="hunk index for revise"),
        arg(("--replacement",), dest="replacement", default="",
            help="replacement text for one hunk"),
        arg(("--text",), default="", help="replacement text alias"),
        arg(("--base-revision",), dest="base_revision", type=int, default=None,
            help="expected base revision for optimistic concurrency"),
        arg(("--folder",), default=None, help="filter by workspace folder"),
        arg(("--group", "--group-by"), dest="group_by", default="folder",
            help="workspace hierarchy grouping (default: folder)"),
        arg(("--root",), default=None, help="project root"),
        arg(("--project",), default=None, help="project root (alias)"),
        arg(("--json",), action="store_true", help="print one JSON object"),
    ], "defaults": _defaults()},
    {"name": "supervision", "help": "attention-preserving supervision: silence "
                                    "by default, observe mode and owner "
                                    "promotion",
     "args": [
        arg(("action",), nargs="?", default="status",
            choices=("status", "mode", "promote", "demote", "observe", "log",
                     "observe-log", "clear"),
            help="status, mode, promote, observe/log or clear (default: status)"),
        arg(("target",), nargs="?", default="",
            help="trigger id or mode"),
        arg(("value",), nargs="?", default="",
            help="mode value or trigger id"),
        arg(("--trigger", "--trigger-id"), dest="trigger_id", default="",
            help="trigger id (watch:<id> / scheduler:<id>)"),
        arg(("--kind",), default="",
            help="trigger kind (watch / scheduler)"),
        arg(("--mode",), default="", help="observe or active"),
        arg(("--set",), dest="set_mode", default="",
            help="mode value alias"),
        arg(("--root",), default=None, help="project root"),
        arg(("--project",), default=None, help="project root (alias)"),
        arg(("--limit",), type=int, default=50,
            help="max observe records to show"),
        arg(("--clear",), action="store_true",
            help="clear the observe log before printing status"),
        arg(("--state-dir",), default=None,
            help="supervision state directory override"),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
        arg(("--json",), action="store_true", help="print one JSON object"),
    ], "defaults": _defaults()},
    {"name": "compare", "aliases": ["attempt-compare"],
     "help": "on-demand side-by-side isolated model attempt comparison "
             "(combined max spend shown before dispatch)",
     "args": [
        arg(("action",), nargs="?", default="status",
            choices=("preview", "run", "dispatch", "status", "select",
                     "integrate", "list"),
            help="preview, run/dispatch, status, select or integrate "
                 "(default: status)"),
        arg(("target",), nargs="?", default="",
            help="compare id or comparison target"),
        arg(("extra",), nargs="?", default="",
            help="attempt id for select/integrate"),
        arg(("--compare-id", "--id"), dest="compare_id", default="",
            help="comparison id"),
        arg(("--attempt", "--attempt-id", "--winner"), dest="attempt_id",
            default="", help="attempt/winner id"),
        arg(("-t", "--task"), dest="task", default="",
            help="task text for the compared attempts"),
        arg(("--model",), action="append", default=[], metavar="MODEL",
            help="attempt model; repeat for N attempts"),
        arg(("--attempts", "--attempt-spec"), dest="attempts_json", default="",
            help="JSON attempt list (inline or file path)"),
        arg(("-n", "--count"), dest="count", type=int, default=0,
            help="number of attempts when no attempt specs are given"),
        arg(("--max-cost",), dest="max_cost_per_attempt", type=float,
            default=None, metavar="USD",
            help="per-attempt maximum spend boundary (USD)"),
        arg(("--max-combined", "--max-combined-usd"), dest="max_combined_usd",
            type=float, default=None, metavar="USD",
            help="refuse dispatch above this combined maximum spend ceiling"),
        arg(("--apply",), action="store_true",
            help="with integrate: apply after verification (never overwrites "
                 "user edits)"),
        arg(("--no-verify",), dest="no_verify", action="store_true",
            help="with integrate: request integration without verification"),
        arg(("--verify-command",), dest="verify_command", default="",
            help="with integrate: separate verification command"),
        arg(("--note",), default="", help="selection/integration note"),
        arg(("--root",), default=None, help="project root"),
        arg(("--project",), default=None, help="project root (alias)"),
        arg(("--config",), metavar="FILE"),
        arg(("--profile",), metavar="NAME"),
        arg(("--json",), action="store_true", help="print one JSON object"),
    ], "defaults": _defaults()},
    # WP-9904: rationale-preserving project recipes + rule-to-sensor promotion.
    {"name": "recipes", "help": "rationale-preserving project recipes: "
                                "list/show/promote/verify/retire (offline, "
                                "versioned, drift-aware)",
     "args": [
        sub([
            {"name": "list",
             "help": "list project recipes with computed drift/staleness",
             "args": [
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true",
                     help="print structured JSON"),
             ]},
            {"name": "show", "help": "show one project recipe by id",
             "args": [
                 arg(("recipe_id",), metavar="ID"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true"),
             ]},
            {"name": "promote",
             "help": "promote a verified fix into a versioned project recipe",
             "args": [
                 arg(("--problem",), required=True),
                 arg(("--fix",), required=True),
                 arg(("--verification-rationale", "--rationale"),
                     dest="verification_rationale", required=True),
                 arg(("--recipe-id", "--id"), dest="recipe_id", default=None),
                 arg(("--model-tier",), dest="model_tier", default=""),
                 arg(("--model-version",), dest="model_version", default=""),
                 arg(("--prerequisites",), action="append", default=[],
                     metavar="TEXT"),
                 arg(("--scope",), action="append", default=[],
                     metavar="PATH_OR_GLOB"),
                 arg(("--target-file", "--target-files"),
                     dest="target_files", action="append", default=[],
                     metavar="REL"),
                 arg(("--source-sha",), dest="source_sha", default=""),
                 arg(("--rollback-ref",), dest="rollback_ref", default=""),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true"),
             ]},
            {"name": "verify",
             "help": "re-snapshot hashes/sha/version and reactivate a recipe",
             "args": [
                 arg(("recipe_id",), metavar="ID"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true"),
             ]},
            {"name": "retire", "aliases": ["contradict"],
             "help": "retire a contradicted/stale recipe",
             "args": [
                 arg(("recipe_id",), metavar="ID"),
                 arg(("--reason",), default=""),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true"),
             ]},
            {"name": "suggest",
             "help": "quietly suggest active recipes relevant to a task",
             "args": [
                 arg(("--task",), default="", metavar="TEXT"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true"),
             ]},
        ], dest="recipes_action", required=True,
            metavar="{list,show,promote,verify,retire}"),
    ]},
    {"name": "rules",
     "help": "promote recurring review/style/architecture rules into "
             "deterministic fail-closed sensors",
     "args": [
        sub([
            {"name": "list",
             "help": "list recurring rule candidates from rules.md/AGENTS.md",
             "args": [
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true"),
             ]},
            {"name": "promote-sensor",
             "help": "promote a rule to a ruff/typecheck/pytest sensor",
             "args": [
                 arg(("rule",), nargs="?", default="",
                     help="rule text or candidate id from `rules list`"),
                 arg(("--rule",), dest="rule_opt", default="",
                     help="rule text (alias for positional)"),
                 arg(("--kind",), choices=("pytest", "ruff", "typecheck"),
                     default="pytest"),
                 arg(("--rule-id",), dest="rule_id", default=None),
                 arg(("--command",), default=None),
                 arg(("--scope",), action="append", default=[],
                     metavar="PATH"),
                 arg(("--dry-run",), dest="dry_run", action="store_true"),
                 arg(("--remove-from-source",), dest="remove_from_source",
                     action="store_true",
                     help="explicitly remove the duplicated rule line from "
                          "AGENTS.md (never done silently)"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true"),
             ]},
            {"name": "sensors",
             "help": "list registered project sensors",
             "args": [
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true"),
             ]},
            {"name": "run",
             "help": "run registered sensors (fail-closed)",
             "args": [
                 arg(("sensor_id",), nargs="?", default="",
                     help="optional sensor id (default: all)"),
                 arg(("--timeout",), type=int, default=30),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true"),
             ]},
        ], dest="rules_action", required=True,
            metavar="{list,promote-sensor,sensors,run}"),
    ]},
    {"name": "visual",
     "help": "on-demand visual debugging: capture a selected DOM element "
             "(redacted) and replay before/after geometry, overflow, console "
             "errors and screenshots",
     "description": "On-demand visual debugging over the same PolicyEngine and "
                    "browser_eval_hosts gates as the in-run browser tool. "
                    "`capture` records a selected element's selector, "
                    "outerHTML excerpt, computed styles, bounding box, real "
                    "viewport geometry, PNG screenshot, console and network "
                    "errors; everything is union-redacted before it is "
                    "printed or stored. `replay` re-captures a saved capture "
                    "(or compares a stored after capture) and reports viewport "
                    "geometry, overflow/clipping, console/network errors and "
                    "screenshot changes. Loopback is allowed by default; "
                    "external origins are refused unless named in "
                    "browser_eval_hosts.",
     "args": [
        sub([
            {"name": "capture",
             "help": "capture one selected DOM element from a page as a "
                     "redacted capture + PNG screenshot",
             "args": [
                 arg(("url",), help="http(s) URL to capture (loopback by "
                                    "default; external hosts need "
                                    "browser_eval_hosts)"),
                 arg(("selector",), nargs="?", default="",
                     help="CSS selector of the selected element "
                          "(default: body)"),
                 arg(("--selector",), dest="selector_opt", default=None,
                     metavar="CSS", help="CSS selector (alias for the "
                                         "positional selector)"),
                 arg(("--actions",), default="", metavar="SPEC",
                     help="browser action spec to run before the capture "
                          "(e.g. \"click #menu; wait 1\")"),
                 arg(("--viewport",), default=None, metavar="WxH",
                     help="real viewport size, e.g. 375x667 or 320x640"),
                 arg(("--wait",), type=float, default=None, metavar="SECONDS",
                     help="settle delay before the capture (default 0.5)"),
                 arg(("--timeout",), type=int, default=None,
                     metavar="SECONDS", help="cap one page load (default 20)"),
                 arg(("--headless",), dest="headless", action="store_true",
                     default=None, help="capture headless (default)"),
                 arg(("--no-headless",), dest="headless", action="store_false",
                     default=None, help="capture in a headed browser"),
                 arg(("--out",), default=None, metavar="PNG",
                     help="write the post-paint screenshot here"),
                 arg(("--save",), default=None, metavar="FILE",
                     help="save the redacted capture JSON here"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true",
                     help="print the redacted capture as JSON"),
                 arg(("--lang",), choices=LANGS, default=SUPPRESS,
                     help=t_("cli.opt.lang")),
             ]},
            {"name": "replay",
             "help": "deterministic before/after replay comparing viewport "
                     "geometry, overflow/clipping, console errors and "
                     "screenshots",
             "args": [
                 arg(("capture_json",), nargs="?", default=None, metavar="FILE",
                     help="capture JSON file from `visual capture --save` "
                          "(or '-' for stdin)"),
                 arg(("--before",), default=None, metavar="FILE",
                     help="baseline capture JSON (alias for the positional "
                          "capture file)"),
                 arg(("--after",), default=None, metavar="FILE",
                     help="stored after-capture JSON; omitted re-captures "
                          "the baseline replay step"),
                 arg(("--selector",), dest="selector", default=None,
                     metavar="CSS", help="selector override when re-capturing"),
                 arg(("--actions",), default="", metavar="SPEC",
                     help="action spec override when re-capturing"),
                 arg(("--viewport",), default=None, metavar="WxH",
                     help="viewport override when re-capturing, e.g. 320x640"),
                 arg(("--wait",), type=float, default=None, metavar="SECONDS",
                     help="settle delay when re-capturing"),
                 arg(("--timeout",), type=int, default=None,
                     metavar="SECONDS", help="cap one page load"),
                 arg(("--headless",), dest="headless", action="store_true",
                     default=None, help="re-capture headless (default)"),
                 arg(("--no-headless",), dest="headless", action="store_false",
                     default=None, help="re-capture in a headed browser"),
                 arg(("--out",), default=None, metavar="PNG",
                     help="write the re-capture screenshot here"),
                 arg(("--save",), default=None, metavar="FILE",
                     help="save the replay comparison JSON here"),
                 arg(("--root",), default=None, help="project root"),
                 arg(("--config",), metavar="FILE"),
                 arg(("--profile",), metavar="NAME"),
                 arg(("--json",), action="store_true",
                     help="print the replay comparison as JSON"),
                 arg(("--lang",), choices=LANGS, default=SUPPRESS,
                     help=t_("cli.opt.lang")),
             ]},
        ], dest="visual_action", required=True,
            metavar="{capture,replay}"),
    ]},
    {"name": "trajectories",
     "help": "export recorded .pedacito/trajectories/*.json captures as "
             "sanitized Pedacito-format JSONL (zero training dependencies)",
     "description": "Export recorded trajectories under "
                    ".pedacito/trajectories/ as deterministic one-record-per-"
                    "line JSONL with schema pedacito.trajectory/1, ready for "
                    "external training harness adapters. Every record runs "
                    "union redaction (secrets + private host paths) and is "
                    "validated as JSON; malformed captures are skipped safely.",
     "args": [
        sub([
            {"name": "export",
             "help": "write redacted Pedacito-format JSONL trajectories",
             "args": [
                 arg(("--format",), choices=("jsonl",), default="jsonl",
                     help="export format (jsonl)"),
                 arg(("--out",), metavar="FILE", default=None,
                     help="output file (default "
                          ".pedacito/trajectories_export.jsonl; '-' = stdout)"),
                 arg(("--root",), default=None, metavar="PATH",
                     help="project root (default: current directory)"),
                 arg(("--json",), action="store_true",
                     help="print the export summary as JSON"),
                 arg(("--lang",), choices=LANGS, default=SUPPRESS,
                     help=t_("cli.opt.lang")),
             ]},
        ], dest="trajectories_action", required=True,
            metavar="{export}"),
    ]},
]  # COMMAND_SPECS_END
