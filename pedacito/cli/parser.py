"""Argument parser; importing this module stays dependency-light."""

from __future__ import annotations

import argparse

from .. import __version__, i18n

__doc__ = """Command line interface: argument parsing and the pedacito subcommands.

Usage
-----
    pedacito index src/
    pedacito ask src/ -t 'add retries'

Run as `pedacito <command>` or `python -m pedacito <command>`.
"""


class _ConfigInitHelp(str):
    """Keep the configured destination out of parser-time imports."""

    def __mod__(self, params):
        from .. import config

        return f"write a starter config to {config.USER_CONFIG}"


def _normalize_package_alias(argv: list[str]) -> list[str]:
    """Rewrite the command-position ``package`` alias before argparse sees it.

    Keeping the alias out of argparse's registered command choices preserves
    documentation/help discovery while accepting the historical long spelling.
    """
    args = list(argv)
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--lang":
            i += 2
            continue
        if token in ("--safe-mode", "--attach-daemon") \
                or token.startswith("--lang="):
            i += 1
            continue
        if token == "package":
            args[i] = "pkg"
        break
    return args


def _opt_text(key: str, fallback: str, lang: str | None = None) -> str:
    """Localized help when the catalog has the key, otherwise a clear
    English fallback (WP-5306 adds the debug-report keys)."""
    text = i18n.t(key, lang=lang)
    return fallback if text == key else text


class _StoreFlagSource(argparse.Action):
    """Store True and remember the exact option spelling that was used.

    `--auto-delegate` is the primary flag and `--auto-route` is its
    compatibility alias, so both share one destination. Recording
    ``<dest>_source`` keeps ``cfg.sources[...]`` truthful about which
    spelling the user typed instead of hardcoding one of them.
    """

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest, nargs=0, default=False,
                         **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, True)
        setattr(namespace, f"{self.dest}_source", option_string)


def _add_common(p, paths_nargs="+", dest="paths"):
    """Register the flags shared by the project subcommands. `paths_nargs="?"`
    lets a command run from the current directory with no argument (rpc); the
    `tui` command uses `dest="project"` so its positional reads naturally.

    An omitted optional positional stays `None` here and is filled in by
    `_main`, which can tell it apart from an explicit "." -- with `--root A`
    an omitted target means A, never the caller's current directory
    (R2-BUG-02)."""
    p.add_argument(dest, nargs=paths_nargs,
                   default=None,
                   help="files or directories to index")
    p.add_argument("--exclude", action="append", default=[], metavar="PATTERN",
                   help="gitignore-style pattern to skip; repeatable "
                        "(e.g. --exclude 'deprecated/' --exclude '*_old.py')")
    p.add_argument("--include", action="append", default=[], metavar="PATTERN",
                   help="re-include something an ignore rule excluded; repeatable")
    p.add_argument("--ext", action="append", default=[], metavar=".EXT",
                   help="extra file extension to index as a reference file")
    p.add_argument("--no-refs", action="store_true",
                   help="Python only; skip .md/.csv/.json/.toml and friends")
    p.add_argument("--no-gitignore", action="store_true",
                   help="do not read .gitignore (.pedacitoignore is still read)")
    p.add_argument("--url", help="server base url, e.g. http://box.tail1234.ts.net:1234/v1 "
                                 "(LM Studio) or http://box.tail1234.ts.net:11434/v1 (Ollama)")
    p.add_argument("--model", help="model id/name as the server reports it")
    p.add_argument("--root", default=None,
                   help="project root (default: inferred from the paths given)")
    p.add_argument("--attach-daemon", action="store_true",
                   default=argparse.SUPPRESS,
                   help="opt in to a running loopback daemon for this run")
    p.add_argument("--config", metavar="FILE", help="use this config file as well")
    p.add_argument("--profile", metavar="NAME",
                   help="apply a [profiles.NAME] block from your config")
    p.add_argument("--effort", choices=("default", "off", "minimal", "low", "medium",
                                        "high", "max"), default=None,
                   help="reasoning effort (clamped by max_effort_level)")
    p.add_argument("--steps", type=int,
                   help="hard lookup limit for the gather phase; 0 = no limit "
                        "(the default)")
    p.add_argument("--max-tokens-budget", type=int, default=None, metavar="N",
                   help="stop before the next model call once this many "
                        "prompt+completion tokens were used (0 = no limit)")
    p.add_argument("--role", action="append", default=[], metavar="ROLE=PROFILE",
                   help="route one job to another profile for this run, e.g. "
                        "--role planner=big --role summarizer=tiny; repeatable "
                        "(roles: worker planner verifier summarizer repair "
                        "escalate fallback)")
    p.add_argument("--auto-delegate", "--auto-route", dest="auto_route",
                   action=_StoreFlagSource,
                   help="delegate each task to the specialist profile whose "
                        "specialties tags match it best (task boundaries "
                        "only; clean VRAM handoff on one local server); "
                        "--auto-route is a compatibility alias")
    p.add_argument("--no-auto-delegate", "--no-auto-route",
                   dest="no_auto_route", action=_StoreFlagSource,
                   help="keep every task on the active profile, even when "
                        "auto_route_specialties is on in the config; "
                        "--no-auto-route is a compatibility alias")
    p.add_argument("--creative", action="store_true",
                   help="creative/design (Builder) mode for every task: the "
                        "designer persona, warmer answer sampling, an >=8192 "
                        "token reply budget and whole-file HTML/CSS rewrites "
                        "(design tasks are auto-detected even without it)")
    p.add_argument("--record", action="store_true",
                   help="save this run's model responses to "
                        ".pedacito/replay/<stamp>.jsonl")
    p.add_argument("--replay", metavar="FILE",
                   help="run against a recording instead of a model server "
                        "(no model needed; reports where the harness's prompts "
                        "differ from the recording)")
    p.add_argument("--strict-replay", dest="strict_replay", action="store_true",
                   help="with --replay: exit 1 when any prompt differs from "
                        "the recording (CI A/B gate)")
    p.add_argument("--strict", action="store_true",
                   help="exit 1 when a task applied edits but left a failed "
                        "edit block or impacted tests still failing after the "
                        "repair rounds (ask/auto; without it both are "
                        "reported but the run exits 0)")
    p.add_argument("--jsonl", action="store_true",
                   help="machine-readable run: one JSON event per line on "
                        "stdout (steps, calls, the answer and diffs), human "
                        "text moves to stderr")
    p.add_argument("--max-cost", type=float, default=None, metavar="USD",
                   help="stop before the next call once the estimated spend "
                        "reaches this (needs price_*_per_mtok in config)")
    p.add_argument("--strict-cost", dest="strict_cost", action="store_true",
                   help="enforce --max-cost strictly: reserve a conservative "
                        "maximum from known pricing/output bound before each "
                        "billable call and refuse unknown pricing, unknown "
                        "usage, or unbounded output")
    p.add_argument("--image", action="append", default=[], metavar="FILE",
                   help=i18n.t("cli.opt.image"))
    p.add_argument("--safe-mode", action="store_true",
                   default=argparse.SUPPRESS,
                   help=i18n.t("cli.opt.safe_mode"))
    p.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                   default=argparse.SUPPRESS,
                   help=i18n.t("cli.opt.lang"))


def _add_execution_mode(p):
    """--execution-mode: the task engine for this run (ask/auto/new/eval)."""
    p.add_argument("--execution-mode", dest="execution_mode",
                   choices=("two_phase", "interleaved", "auto"), default=None,
                   help=i18n.t("cli.opt.execution_mode"))


def _add_sandbox_mode(p):
    """--sandbox-mode: the OS-sandbox strength for this run (ask/goal/auto/tui).

    Kept separate from --permission/approval so a command can tighten (or
    loosen) the filesystem sandbox without changing how approvals work. `off`
    is the legacy `sandbox = false` opt-out."""
    # Matches config.schema.SANDBOX_MODES; kept local so parser stays import-light.
    p.add_argument("--sandbox-mode", dest="sandbox_mode",
                   choices=("read-only", "workspace-write",
                            "danger-full-access", "off"),
                   default=None,
                   help="OS sandbox strength: read-only, workspace-write "
                        "(default), danger-full-access, or off (sets "
                        "sandbox = false)")


def _add_background_flags(p):
    """--background / --worktree-branch / --no-worktree (ask/auto/new)."""
    p.add_argument("--background", action="store_true",
                   help="run in the background: submit the task to the "
                        "loopback daemon (worktree-isolated by default) and "
                        "print the session id immediately; bounded by "
                        "max_parallel_sessions")
    p.add_argument("--worktree-branch", metavar="NAME", default=None,
                   help="worktree name for a --background run (default: the "
                        "command name)")
    p.add_argument("--no-worktree", action="store_true",
                   help="with --background: run in the project directory "
                        "instead of an isolated git worktree")


def _add_channels_flag(p):
    """--channels NAME[,NAME...]: select configured permission-relay channels
    (ntfy, pushover, slack, telegram, pwa) by name or kind. Only channels that
    are already listed in `permission_relay_channels` (an EXEC_FIELDS setting)
    are enabled; the flag can never point a permission prompt at a host the
    trusted config does not already name."""
    p.add_argument("--channels", metavar="NAME[,NAME...]", default=None,
                   help=i18n.t("cli.opt.channels"))


def _add_allow_tool(p):
    """--allow-tool NAME: restore one action dynamic pruning removed, for this
    task only. Never overrides config, capability, consent or policy."""
    p.add_argument("--allow-tool", dest="allow_tool", action="append",
                   default=None, metavar="NAME",
                   help=i18n.t("cli.opt.allow_tool"))


def _add_persona(p):
    """--persona NAME: apply a declarative persona (ask/chat only)."""
    p.add_argument("--persona", metavar="NAME", default=None,
                   help=i18n.t("cli.opt.persona"))


def _finite_fraction(text: str) -> float:
    """argparse type for a tolerance: a finite number >= 0. NaN or infinity
    would switch a regression check off, so the parser refuses them (exit 2)."""
    import math
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}")
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(
            f"must be a finite number >= 0, got {text!r}")
    return value


def _reject_nonfinite(token: str):
    raise ValueError(f"non-finite number {token} is not allowed")


def build_parser(lang: str | None = None) -> argparse.ArgumentParser:
    """The full CLI parser, split out from dispatch so tests can enumerate
    the real subcommand set (the `how` index drift guard)."""
    active_lang = i18n.normalize_lang(
        lang if lang is not None else i18n.get_current_lang())
    i18n.set_current_lang(active_lang)
    t = lambda key, **kw: i18n.t(key, lang=active_lang, **kw)  # noqa: E731
    desc = t("cli.description") if active_lang == "es" else __doc__
    ap = argparse.ArgumentParser(prog="pedacito", description=desc,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version",
                    version=f"%(prog)s {__version__}",
                    help=t("cli.opt.version"))
    ap.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES, default=None,
                    help=t("cli.opt.lang"))
    ap.add_argument("--attach-daemon", action="store_true",
                    help="opt in to the loopback daemon for warm, shared "
                         "workspace sessions (off by default)")
    ap.add_argument("--safe-mode", action="store_true",
                    help=t("cli.opt.safe_mode"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_index = sub.add_parser("index", help=t("cli.cmd.index"))
    _add_common(p_index)
    p_index.add_argument("--no-summaries", action="store_true",
                         help="static index only; instant, no LLM calls")
    p_index.add_argument("--resummarise", "--resummarize", action="store_true",
                         dest="resummarise",
                         help="discard cached summaries and regenerate with the "
                              "current model")

    p_map = sub.add_parser("map", help=t("cli.cmd.map"))
    _add_common(p_map)
    p_map.add_argument("--tier", choices=["auto", "cards", "dirs", "flat", "ranked"],
                       default="auto")
    p_map.add_argument("-t", "--task", default="",
                       help="rank the map for this task (as `ask` would see it)")

    p_conf = sub.add_parser("config", help=t("cli.cmd.config"))
    p_conf.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                        default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    p_conf.add_argument("--init", action="store_true",
                        help=_ConfigInitHelp("write a starter config"))
    p_conf.add_argument("--path", metavar="FILE", help="write --init here instead")
    p_conf.add_argument("--force", action="store_true", help="overwrite an existing file")
    p_conf.add_argument("--check", action="store_true",
                        help="connect to the model server and verify the model is loaded")
    p_conf.add_argument("--doctor", action="store_true",
                        help="like --check, plus probe which structured-output "
                             "mode (json_schema / json_object / plain prompting) "
                             "this server+model actually supports, and report "
                             "its context length, tokenizer ratio, the "
                             "tree-sitter syntax-check status and the resolved "
                             "project environment")
    p_conf.add_argument("--setup", action="store_true",
                        help="interactive first-run setup: finds a local server, "
                             "writes and validates a minimal config")
    p_conf.add_argument("--reference", action="store_true",
                        help="print (or with --path, write) the full annotated "
                             "config template")
    p_conf.add_argument("--upgrade", action="store_true",
                        help="add any new config options from the current "
                             "version to your config file (commented out) "
                             "without overwriting existing settings")
    p_conf.add_argument("--dry-run", action="store_true",
                        help="with --upgrade: show which new options would be "
                             "added without writing")
    p_conf.add_argument("--resolved", action="store_true",
                        help="show the post-auto-fit token budgets and which "
                             "were set by an explicit config value vs the "
                             "model card (use with --profile NAME)")
    p_conf.add_argument("--root", default=None)
    p_conf.add_argument("--profile", metavar="NAME")
    p_conf.add_argument("paths", nargs="*", default=["."], help=argparse.SUPPRESS)
    p_conf.add_argument("--config", metavar="FILE")

    p_doctor = sub.add_parser("doctor", help=t("cli.cmd.doctor"))
    p_doctor.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                          default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    p_doctor.add_argument("paths", nargs="*", default=["."],
                          help="the project (default: current directory)")
    p_doctor.add_argument("--root", default=None, help="project root")
    p_doctor.add_argument("--profile", metavar="NAME",
                          help="apply a [profiles.NAME] block from your config")
    p_doctor.add_argument("--config", metavar="FILE",
                          help="use this config file as well")
    p_doctor.add_argument("--bundle", nargs="?", const="", default=None,
                          metavar="OUT_ZIP",
                          help=t("cli.doctor.bundle.help"))
    p_doctor.add_argument("--json", action="store_true",
                          help="print the doctor-bundle metadata as JSON")

    p_how = sub.add_parser(
        "how", help=t("cli.cmd.how"))
    p_how.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                       default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    p_how.add_argument("question", nargs="*",
                       help="your question; omit for an interactive prompt")
    p_how.add_argument("-q", "--question", dest="question_opt", metavar="TEXT",
                       help="your question (alternative to the positional form)")
    p_how.add_argument("--offline", "--no-model", "--fast", dest="offline",
                       action="store_true",
                       help="print the deterministic built-in reference only; "
                            "no model server is needed or contacted")
    p_how.add_argument("--json", action="store_true",
                       help="print structured matches (GUI paths, CLI commands, "
                            "settings) plus the formatted answer as JSON")
    p_how.add_argument("--url", "--server", dest="url",
                       help="server base url override for this help session")
    p_how.add_argument("--api-key", dest="api_key",
                       help="API key override for this help session")
    p_how.add_argument("--model", help="model id/name override")
    p_how.add_argument("--vram", "--vram-gb", dest="vram_gb", type=int,
                       metavar="GB", help="GPU VRAM in whole gigabytes")
    p_how.add_argument("--config", metavar="FILE",
                       help="use this config file as well")
    p_how.add_argument("--profile", metavar="NAME",
                       help="apply a [profiles.NAME] block from your config")

    p_rest = sub.add_parser("restore", help=t("cli.cmd.restore"))
    p_rest.add_argument("paths", nargs="*", default=["."],
                        help="the project (default: current directory)")
    p_rest.add_argument("--snapshot", metavar="NAME",
                        help="which snapshot; default is the newest")
    p_rest.add_argument("--checkpoint", metavar="CP_ID",
                        help="restore from a time-travel checkpoint id (cp_...) "
                             "instead of a backup timestamp")
    p_rest.add_argument("--root", default=None)
    p_rest.add_argument("--list", action="store_true", help="list snapshots and exit")
    p_rest.add_argument("--dry-run", action="store_true")
    p_rest.add_argument("--delete-created", action="store_true",
                        dest="delete_created",
                        help="also delete the files that run created (they "
                             "have no original to restore)")
    p_rest.add_argument("--config", metavar="FILE")

    p_undo = sub.add_parser("undo", help=t("cli.cmd.undo"))
    p_undo.add_argument("paths", nargs="*", default=["."],
                        help="the project (default: current directory)")
    p_undo.add_argument("--root", default=None)
    p_undo.add_argument("--list", action="store_true",
                        help="show the checkpoint tree instead")
    p_undo.add_argument("--force", action="store_true",
                        help="revert anyway even when the working tree changed "
                             "outside the run's own edits")

    p_cps = sub.add_parser("checkpoints", help=t("cli.cmd.checkpoints"))
    p_cps.add_argument("paths", nargs="*", default=["."],
                       help="the project (default: current directory)")
    p_cps.add_argument("--root", default=None)
    p_cps.add_argument("--limit", type=int, default=0,
                       help="show only the newest N checkpoints")
    p_cps.add_argument("--json", action="store_true",
                       help="print structured metadata")

    p_tree = sub.add_parser("tree", help=t("cli.cmd.tree"))
    p_tree.add_argument("paths", nargs="*", default=["."],
                        help=t("cli.tree.opt.project"))
    p_tree.add_argument("--root", default=None, help=t("cli.tree.opt.root"))
    p_tree.add_argument("--session", dest="session_id", default="",
                        help=t("cli.tree.opt.session"))
    p_tree.add_argument("--ascii", action="store_true",
                        help=t("cli.tree.opt.ascii"))
    p_tree.add_argument("--json", action="store_true",
                        help=t("cli.tree.opt.json"))

    p_checkout = sub.add_parser("checkout", help=t("cli.cmd.checkout"))
    p_checkout.add_argument("id", help="checkpoint id (a unique prefix works)")
    p_checkout.add_argument("paths", nargs="*", default=["."],
                            help="the project (default: current directory)")
    p_checkout.add_argument("--root", default=None)
    p_checkout.add_argument("--file", action="append", dest="files",
                            metavar="PATH",
                            help="restore only this file; repeatable")

    p_recover = sub.add_parser("recover", help=t("cli.cmd.recover"))
    p_recover.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                           default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    rec_sub = p_recover.add_subparsers(
        dest="recover_action", required=True,
        metavar="{list,resume,rollback,cleanup}")
    p_rec_list = rec_sub.add_parser("list", help=t("cli.recover.help.list"))
    p_rec_list.add_argument("project", nargs="?", default=".",
                            help=t("cli.recover.opt.project"))
    p_rec_list.add_argument("--root", default=None,
                            help=t("cli.recover.opt.root"))
    p_rec_list.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                            default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    for rec_action in ("resume", "rollback", "cleanup"):
        p_rec_action = rec_sub.add_parser(
            rec_action, help=t(f"cli.recover.help.{rec_action}"))
        p_rec_action.add_argument("task_id",
                                  help=t("cli.recover.opt.task_id"))
        p_rec_action.add_argument("project", nargs="?", default=".",
                                  help=t("cli.recover.opt.project"))
        p_rec_action.add_argument(
            "--apply", action="store_true",
            help=t("cli.recover.opt.apply"))
        p_rec_action.add_argument("--root", default=None,
                                  help=t("cli.recover.opt.root"))
        p_rec_action.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                                  default=argparse.SUPPRESS,
                                  help=t("cli.opt.lang"))

    p_export = sub.add_parser("export", help=t("cli.cmd.export"))
    p_export.add_argument("session", nargs="?", default="last",
                          help=t("cli.export.help.session"))
    p_export.add_argument("paths", nargs="?", default=".",
                          help=t("cli.help.project"))
    # `--fmt` is a documented short alias kept from the dogfood CLI surface
    # (BUG-015); both spellings land in `args.format`.
    p_export.add_argument("--format", "--fmt", dest="format",
                          choices=("html", "md", "json"), default="md",
                          help=t("cli.export.help.format"))
    p_export.add_argument("--out", metavar="FILE",
                          help=t("cli.export.help.out"))
    p_export.add_argument("--include-artifacts", action="store_true",
                          dest="include_artifacts",
                          help=t("cli.export.help.include_artifacts"))
    p_export.add_argument("--root", default=None)

    p_recipe = sub.add_parser("recipe", help=t("cli.cmd.recipe"))
    p_recipe.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                          default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    p_recipe.add_argument("--safe-mode", action="store_true",
                          default=argparse.SUPPRESS,
                          help=t("cli.opt.safe_mode"))
    recipe_sub = p_recipe.add_subparsers(
        dest="recipe_action", required=True, metavar="{list,show,run}")
    p_recipe_list = recipe_sub.add_parser("list", help=t("cli.recipe.help.list"))
    p_recipe_list.add_argument("paths", nargs="?", default=".",
                               help=t("cli.help.project"))
    p_recipe_list.add_argument("--root", default=None)
    p_recipe_list.add_argument("--json", action="store_true",
                               help=t("cli.help.json"))
    p_recipe_show = recipe_sub.add_parser("show", help=t("cli.recipe.help.show"))
    p_recipe_show.add_argument("name", help=t("cli.recipe.help.name"))
    p_recipe_show.add_argument("paths", nargs="?", default=".",
                               help=t("cli.help.project"))
    p_recipe_show.add_argument("--root", default=None)
    p_recipe_show.add_argument("--json", action="store_true",
                               help=t("cli.help.json"))
    p_recipe_run = recipe_sub.add_parser("run", help=t("cli.recipe.help.run"))
    p_recipe_run.add_argument("name", help=t("cli.recipe.help.name"))
    _add_common(p_recipe_run, paths_nargs="?")
    p_recipe_run.add_argument("--var", action="append", default=[],
                              metavar="K=V",
                              help=t("cli.recipe.help.var"))
    p_recipe_run.add_argument("--dry-run", dest="dry_run", action="store_true",
                              help=t("cli.recipe.help.dry_run"))
    p_recipe_run.add_argument("--json", action="store_true",
                              help=t("cli.help.json"))
    p_recipe_run.add_argument("--apply", action="store_true",
                              help=t("cli.opt.apply"))
    p_recipe_run.add_argument("--plan", action="store_true",
                              help=t("cli.recipe.help.plan"))
    p_recipe_run.add_argument("--no-plan", dest="no_plan", action="store_true",
                              help=t("cli.recipe.help.no_plan"))

    p_context = sub.add_parser("context", help=t("cli.cmd.context"))
    p_context.add_argument("paths", nargs="*", default=["."],
                           help=t("cli.help.project"))
    p_context.add_argument("--task", default="", help=t("cli.context.help.task"))
    p_context.add_argument("--json", action="store_true", help=t("cli.help.json"))
    p_context.add_argument("--root", default=None)
    p_context.add_argument("--config", metavar="FILE")

    p_history = sub.add_parser("history", help=t("cli.cmd.history"))
    p_history.add_argument("paths", nargs="*", default=["."],
                           help=t("cli.help.project"))
    p_history.add_argument("--limit", type=int, default=20,
                           help=t("cli.history.help.limit"))
    p_history.add_argument("--search", metavar="QUERY",
                           help=t("cli.history.help.search"))
    p_history.add_argument("--json", action="store_true", help=t("cli.help.json"))
    p_history.add_argument("--root", default=None)

    p_wt = sub.add_parser(
        "worktree",
        help=t("cli.cmd.worktree"))
    p_wt.add_argument("action", choices=["create", "list", "remove"])
    p_wt.add_argument("name", nargs="?", default="")
    p_wt.add_argument("--root", default=None,
                      help="the repository (default: current directory)")
    p_wt.add_argument("--base", default="HEAD",
                      help="commit/branch for a new worktree (default: HEAD)")
    p_wt.add_argument("--dirty", choices=["refuse", "carry_over", "stash"],
                      default="refuse",
                      help="with create: what to do with uncommitted changes "
                           "(default: refuse; carry_over copies them in, "
                           "stash stashes them first)")
    p_wt.add_argument("--force", action="store_true",
                      help="with remove: discard modified/untracked files")
    p_wt.add_argument("--keep-branch", dest="keep_branch",
                      action="store_true",
                      help="with remove: keep the pedacito/<name> branch")

    p_commit = sub.add_parser(
        "commit", help=t("cli.cmd.commit"))
    p_commit.add_argument("paths", nargs="*", default=["."],
                          help="the project (default: current directory)")
    p_commit.add_argument("--root", default=None)
    p_commit.add_argument("--all", action="store_true",
                          help="stage every change first (git add -A)")
    p_commit.add_argument("-m", "--message", default=None,
                          help="use this commit message instead of drafting one")
    p_commit.add_argument("--no-model", dest="no_model", action="store_true",
                          help="draft the message deterministically, with no "
                               "model server call")
    p_commit.add_argument("-y", "--yes", action="store_true",
                          help="commit without asking for confirmation")
    p_commit.add_argument("--allow-secrets", dest="allow_secrets",
                          action="store_true",
                          help="commit even when the staged diff matches a "
                               "secret pattern (explicit override)")
    p_commit.add_argument("--config", metavar="FILE",
                          help="use this config file as well")
    p_commit.add_argument("--profile", metavar="NAME",
                          help="apply a [profiles.NAME] block from your config")

    p_pr = sub.add_parser(
        "pr", help=t("cli.cmd.pr"))
    p_pr.add_argument("paths", nargs="*", default=["."],
                      help="the project (default: current directory)")
    p_pr.add_argument("--root", default=None)
    p_pr.add_argument("--base", default="main",
                      help="base branch for the pull request (default: main)")
    p_pr.add_argument("--draft", action="store_true",
                      help="open the pull request as a draft")
    p_pr.add_argument("--title", default=None,
                      help="use this title instead of drafting one")
    p_pr.add_argument("--body", default=None,
                      help="use this body instead of drafting one")
    p_pr.add_argument("--dry-run", dest="dry_run", action="store_true",
                      help="print the drafted title/body; never call gh")
    p_pr.add_argument("-y", "--yes", action="store_true",
                      help="open the pull request without confirming")
    p_pr.add_argument("--no-model", dest="no_model", action="store_true",
                      help="draft the title/body deterministically, with no "
                           "model server call")
    p_pr.add_argument("--config", metavar="FILE",
                      help="use this config file as well")
    p_pr.add_argument("--profile", metavar="NAME",
                      help="apply a [profiles.NAME] block from your config")
    p_pr.add_argument("--watch", action="store_true",
                      help=t("cli.pr.opt.watch"))
    p_pr.add_argument("--pr", dest="pr", default=None, metavar="NUM",
                      help=t("cli.pr.opt.pr"))
    p_pr.add_argument("--interval", type=float, default=30.0, metavar="SECONDS",
                      help=t("cli.pr.opt.interval"))
    p_pr.add_argument("--max-cycles", dest="max_cycles", type=int, default=20,
                      metavar="N", help=t("cli.pr.opt.max_cycles"))
    p_pr.add_argument("--max-cost", dest="max_cost", type=float, default=0.0,
                      metavar="USD", help=t("cli.pr.opt.max_cost"))
    p_pr.add_argument("--once", action="store_true",
                      help=t("cli.pr.opt.once"))
    p_pr.add_argument("--json", action="store_true", help=t("cli.help.json"))

    p_issue = sub.add_parser("issue", help=t("cli.cmd.issue"))
    p_issue.add_argument("ref", help=t("cli.issue.help.ref"))
    p_issue.add_argument("project", nargs="?", default=".",
                         help=t("cli.issue.help.project"))
    p_issue.add_argument("--apply", action="store_true",
                         help=t("cli.issue.opt.apply"))
    p_issue.add_argument("--branch", default=None, metavar="NAME",
                         help=t("cli.issue.opt.branch"))
    p_issue.add_argument("--draft", action="store_true",
                         help=t("cli.issue.opt.draft"))
    p_issue.add_argument("--dry-run", dest="dry_run", action="store_true",
                         help=t("cli.issue.opt.dry_run"))
    p_issue.add_argument("--no-model", dest="no_model", action="store_true",
                         help=t("cli.issue.opt.no_model"))
    p_issue.add_argument("--json", action="store_true", help=t("cli.help.json"))

    p_review = sub.add_parser("review", help=t("cli.cmd.review"))
    p_review.add_argument("project", nargs="?", default=".",
                          help=t("cli.review.help.project"))
    p_review.add_argument("--base", default="main", metavar="BRANCH",
                          help=t("cli.review.opt.base"))
    p_review.add_argument("--pr", dest="pr", default=None, metavar="NUM",
                          help=t("cli.review.opt.pr"))
    p_review.add_argument("--post", action="store_true",
                          help=t("cli.review.opt.post"))
    p_review.add_argument("--dry-run", dest="dry_run", action="store_true",
                          help=t("cli.review.opt.dry_run"))
    p_review.add_argument("--no-model", dest="no_model", action="store_true",
                          help=t("cli.review.opt.no_model"))
    p_review.add_argument("--json", action="store_true", help=t("cli.help.json"))

    p_fix_ci = sub.add_parser("fix-ci", help=t("cli.cmd.fix_ci"))
    p_fix_ci.add_argument("project", nargs="?", default=".",
                          help=t("cli.fix_ci.help.project"))
    p_fix_ci.add_argument("--pr", dest="pr", default=None, metavar="NUM",
                          help=t("cli.fix_ci.opt.pr"))
    p_fix_ci.add_argument("--run-id", dest="run_id", default=None,
                          metavar="ID", help=t("cli.fix_ci.opt.run_id"))
    p_fix_ci.add_argument("--log", dest="log", default=None, metavar="FILE",
                          help=t("cli.fix_ci.opt.log"))
    p_fix_ci.add_argument("--worktree", action="store_true",
                          help=t("cli.fix_ci.opt.worktree"))
    p_fix_ci.add_argument("--dry-run", dest="dry_run", action="store_true",
                          help=t("cli.fix_ci.opt.dry_run"))
    p_fix_ci.add_argument("--json", action="store_true", help=t("cli.help.json"))

    p_diag = sub.add_parser(
        "diagnose", aliases=["diag"],
        help=t("cli.cmd.diagnose"))
    p_diag.add_argument("path", nargs="?", default=None,
                        help="the project (default: current directory)")
    p_diag.add_argument("--root", default=None,
                        help="the project (default: current directory)")
    p_diag.add_argument("--file", default="",
                        help="restrict to one project-relative file")

    p_files = sub.add_parser("files", help=t("cli.cmd.files"))
    _add_common(p_files)

    p_cost = sub.add_parser("cost", help=t("cli.cmd.cost"))
    _add_common(p_cost)
    p_cost.add_argument("--tps", type=float, default=25.0, help="your tokens/sec")

    p_parsers = sub.add_parser(
        "parsers", help=t("cli.cmd.parsers"))
    p_parsers_sub = p_parsers.add_subparsers(dest="parsers_action",
                                             required=True)
    p_prefetch = p_parsers_sub.add_parser(
        "prefetch", help=t("cli.parsers.prefetch"))
    p_prefetch.add_argument("--languages", nargs="*", default=None,
                            metavar="LANG",
                            help="grammar names to fetch (default: the common "
                                 "set)")

    p_ask = sub.add_parser("ask", help=t("cli.cmd.ask"),
                           description=t("cli.cmd.ask_desc"))
    _add_common(p_ask)
    p_ask.add_argument("-t", "--task", default=None, help=t("cli.opt.task"))
    p_ask.add_argument("--task-file", dest="task_file", metavar="PATH",
                       default=None,
                       help="read the task text from this file instead of "
                            "-t (a UTF-8 .md/.txt); '-' reads stdin. Avoids "
                            "PowerShell quoting failures on long tasks")
    p_ask.add_argument("--quiet", action="store_true",
                       help="suppress the post-task telemetry ribbon (same as "
                            "PEDACITO_TELEMETRY=off); routine hints stay off "
                            "stderr so pipelines do not raise NativeCommandError")
    p_ask.add_argument("--apply", action="store_true", help=t("cli.opt.apply"))
    p_ask.add_argument("--review", action="store_true",
                       help=t("cli.opt.review"))
    p_ask.add_argument("--no-review", dest="no_review", action="store_true",
                       help=t("cli.opt.no_review"))
    p_ask.add_argument("--reindex", action="store_true", help=t("cli.opt.reindex"))
    p_ask.add_argument("--continue", dest="continue_", action="store_true",
                       help="resume the newest ask checkpoint as context")
    p_ask.add_argument("--plan", action="store_true",
                       help="split the task into single-focus steps, each run "
                            "in a fresh context (with one re-plan after a "
                            "failure); automatic for multi-part tasks when "
                            "plan_threshold is set, and for tasks that name "
                            "5+ files")
    p_ask.add_argument("--no-plan", dest="no_plan", action="store_true",
                       help="never auto-plan this task")
    p_ask.add_argument("--review-plan", dest="review_plan", action="store_true",
                       help="show the plan and ask before running it")
    p_ask.add_argument("--refine", action="store_true",
                       help="expand the task into a repo-aware specification "
                            "(objective, files, interface contracts, edge "
                            "cases, verification) with the spec architect "
                            "before running it")
    p_ask.add_argument("--max-minutes", type=int, default=None,
                       help="per-task wall-clock cap: stop the task once this "
                            "many minutes have elapsed (0 = no limit; default "
                            "comes from max_task_seconds)")
    p_ask.add_argument("--verify-dom", dest="verify_dom", action="store_true",
                       help="after applied web edits, run the headless DOM "
                            "smoke check (needs allow_shell and Playwright); "
                            "flips verify_dom for this run")
    p_ask.add_argument("--json", action="store_true",
                       help="emit exactly one machine-readable summary object "
                            "on stdout at run end (all human output moves to "
                            "stderr); implies --no-review and never prompts. "
                            "turns = model calls from the run's telemetry")
    p_ask.add_argument("--verify-cmd", "--verify", dest="verify_cmd",
                       metavar="COMMAND", default=None,
                       help="run this verification command once after an "
                            "applied task; overrides auto_verify for this run "
                            "only (in memory, never written to a config file)")
    p_ask.add_argument("--save-trajectory", dest="save_trajectory",
                       action="store_true",
                       help="save this run's full ChatML transcript to "
                            ".pedacito/trajectories/ (redacted, local only) "
                            "for SFT/GRPO dataset filtering; same as "
                            "record_trajectories = true for this run only")
    _add_execution_mode(p_ask)
    _add_allow_tool(p_ask)
    _add_persona(p_ask)
    _add_background_flags(p_ask)
    _add_channels_flag(p_ask)
    _add_sandbox_mode(p_ask)

    p_explain = sub.add_parser(
        "explain", help=t("cli.cmd.explain"))
    _add_common(p_explain)
    p_explain.add_argument("-q", "--question", dest="question_opt", metavar="TEXT",
                           help="your question; omit for an interactive prompt")

    p_new = sub.add_parser("new", help=t("cli.cmd.new"))
    p_new.add_argument("project", help="directory for the new project "
                                       "(created if missing; must be empty)")
    p_new.add_argument("-t", "--task", default=None,
                       help="one-line project description")
    p_new.add_argument("--spec", metavar="FILE", default=None,
                       help="a larger spec document (.md/.txt); may be combined "
                            "with -t, or piped in via stdin")
    p_new.add_argument("--image", action="append", default=[], metavar="FILE",
                       help=t("cli.opt.image"))
    p_new.add_argument("--plan-only", dest="plan_only", action="store_true",
                       help="stop after the plan + header skeleton; implement "
                           "later with ordinary `ask --apply` runs")
    p_new.add_argument("--design", action="store_true",
                       help="design interfaces, data shapes and tests first; "
                            "save .pedacito/design.md and build tests before "
                            "sources")
    p_new.add_argument("--apply", action="store_true",
                       help="write the generated files to disk (default: dry run)")
    p_new.add_argument("--review", action="store_true",
                       help="build, then sign off on everything in the "
                            "side-by-side reviewer")
    p_new.add_argument("--force", action="store_true",
                       help="allow scaffolding into a non-empty directory")
    p_new.add_argument("--complex", action="store_true",
                       help="with --apply: after planning and scaffolding, hand "
                            "implementation to the autonomous loop (one task per "
                            "file, fresh context each, resumable PLAN.md)")
    p_new.add_argument("--no-complex", "--single", dest="no_complex",
                       action="store_true",
                       help="disable the silent auto-escalation to Complex "
                            "scaffolding for multi-module prompts")
    p_new.add_argument("--verify", default=None,
                       help="(with --complex) shell command run after each task, "
                            "e.g. 'pytest -q'; failures feed back for repair")
    p_new.add_argument("--repair", type=int, default=None,
                       help="(with --complex) fix rounds per failing verification")
    p_new.add_argument("--max-tasks", type=int, default=None,
                       help="(with --complex) stop after attempting this many tasks")
    p_new.add_argument("--max-minutes", type=int, default=None,
                       help="wall-clock minute cap for the whole run: stops "
                            "between calls/files once this many minutes have "
                            "elapsed (0 = no limit; default: auto_max_minutes)")
    p_new.add_argument("--keep-going", action="store_true",
                       help="(with --complex) continue past failed tasks "
                            "instead of stopping")
    p_new.add_argument("--auto-install", dest="auto_install",
                       action="store_true",
                       help="(with --complex --verify) pip-install a missing "
                            "Python package and retry instead of reporting it")
    p_new.add_argument("--url", help="server base url override")
    p_new.add_argument("--model", help="model id/name override")
    p_new.add_argument("--config", metavar="FILE", help="use this config file as well")
    p_new.add_argument("--profile", metavar="NAME",
                       help="apply a [profiles.NAME] block from your config")
    p_new.add_argument("--no-review", dest="no_review", action="store_true")
    p_new.add_argument("--auto-delegate", "--auto-route", dest="auto_route",
                       action=_StoreFlagSource,
                       help="(with --complex) delegate each task to the "
                            "best-matching specialist profile "
                            "(--auto-route is a compatibility alias)")
    p_new.add_argument("--no-auto-delegate", "--no-auto-route",
                       dest="no_auto_route", action=_StoreFlagSource,
                       help="(with --complex) keep every task on the active "
                            "profile (--no-auto-route is a compatibility "
                            "alias)")
    p_new.add_argument("--creative", action="store_true",
                       help="creative/design (Builder) mode: the designer "
                            "persona, warmer answer sampling and whole-file "
                            "HTML/CSS rewrites (design tasks are auto-detected "
                            "even without it)")
    p_new.add_argument("--refine", action="store_true",
                       help="expand the project description into a concrete, "
                            "sectioned spec (with interface contracts) before "
                            "planning")
    _add_execution_mode(p_new)
    _add_background_flags(p_new)

    p_auto = sub.add_parser("auto", help=t("cli.cmd.auto"))
    _add_common(p_auto)
    p_auto.add_argument("-t", "--task", default=None,
                        help="one-line goal to break into tasks")
    p_auto.add_argument("--spec", metavar="FILE", default=None,
                        help="a larger spec document (.md/.txt); may be combined "
                             "with -t, or piped in via stdin")
    p_auto.add_argument("--plan", metavar="FILE", default=None,
                        help="use this task-list file (default: PLAN.md in the "
                             "project root)")
    p_auto.add_argument("--apply", action="store_true",
                        help="implement the tasks and write edits (default: "
                             "generate/print the plan only)")
    p_auto.add_argument("--verify", default=None,
                        help="shell command to run after each task, e.g. "
                             "'pytest -q'; a failure feeds back for repair")
    p_auto.add_argument("--verify-final", action="store_true",
                        help="with --verify, run the command once after the "
                             "LAST unchecked task instead of after every "
                             "task: a whole-goal check cannot pass mid-plan, "
                             "so per-task runs roll back valid partial fixes "
                             "(cheap gates still run every step)")
    p_auto.add_argument("--repair", type=int, default=None,
                        help="how many fix rounds a failing verification gets")
    p_auto.add_argument("--diagnostics", action="store_true",
                        help="after each task, run the project's detected "
                             "linter/typechecker and feed findings into the "
                             "repair rounds (only when --verify is not set)")
    p_auto.add_argument("--refine", action="store_true",
                        help="expand the goal into a concrete, sectioned spec "
                             "(objective, files, interface contracts, edge "
                             "cases, verification) before planning tasks")
    p_auto.add_argument("--worktree", default="",
                        help="run the plan in an isolated git worktree "
                             ".pedacito/worktrees/NAME (created from --base, "
                             "default HEAD)")
    p_auto.add_argument("--max-tasks", type=int, default=None,
                        help="stop after attempting this many tasks")
    p_auto.add_argument("--max-minutes", type=int, default=None,
                        help="stop before starting a task once this many "
                             "minutes have elapsed (0 = no limit, the default)")
    p_auto.add_argument("--keep-going", action="store_true",
                        help="continue past failed tasks instead of stopping")
    p_auto.add_argument("--auto-install", dest="auto_install",
                        action="store_true",
                        help="when --verify fails on a missing Python package, "
                             "pip-install it and retry (off by default)")
    p_auto.add_argument("--force", action="store_true",
                        help="regenerate the plan file, discarding the existing one")
    p_auto.add_argument("--force-auto", dest="force_auto", action="store_true",
                        help="skip the Task-vs-Auto suitability nudge and run "
                             "the multi-step loop even for single-pass edits")
    p_auto.add_argument("-y", "--yes", action="store_true",
                        help="assume yes: skip interactive confirmations, "
                             "including the Task-vs-Auto nudge")
    _add_execution_mode(p_auto)
    _add_allow_tool(p_auto)
    _add_background_flags(p_auto)
    _add_sandbox_mode(p_auto)

    p_goal = sub.add_parser(
        "goal", help=t("cli.cmd.goal"),
        description=t("cli.cmd.goal_desc"))
    _add_common(p_goal, paths_nargs="?")
    p_goal.add_argument("-c", "--condition", required=True,
                        help=t("cli.opt.condition"))
    p_goal.add_argument("--verify", metavar="CMD", default=None,
                        help=t("cli.opt.goal_verify"))
    p_goal.add_argument("--max-iterations", type=int, default=None,
                        metavar="N", help=t("cli.opt.goal_max_iterations"))
    p_goal.add_argument("--max-minutes", type=float, default=None,
                        metavar="M", help=t("cli.opt.goal_max_minutes"))
    p_goal.add_argument("--no-verifier", dest="no_verifier",
                        action="store_true",
                        help=t("cli.opt.goal_no_verifier"))
    p_goal.add_argument("--json", action="store_true",
                        help=t("cli.opt.goal_json"))
    _add_sandbox_mode(p_goal)

    p_plan = sub.add_parser("plan", help=t("cli.cmd.plan"))
    _add_common(p_plan, paths_nargs="*")
    p_plan.add_argument("--check", action="store_true",
                        help=t("cli.plan.opt.check"))
    p_plan.add_argument("--impact", action="store_true",
                        help=t("cli.plan.opt.impact"))
    p_plan.add_argument("--init", action="store_true",
                        help=t("cli.plan.opt.init"))
    p_plan.add_argument("--force", action="store_true",
                        help=t("cli.plan.opt.force"))
    p_plan.add_argument("--plan", dest="plan_file", metavar="FILE",
                        default=None, help=t("cli.plan.opt.plan"))
    p_plan.add_argument("--json", action="store_true",
                        help=t("cli.plan.opt.json"))

    p_autopsy = sub.add_parser("autopsy", help=t("cli.cmd.autopsy"))
    _add_common(p_autopsy, paths_nargs="?")
    p_autopsy.add_argument("--last", action="store_true",
                           help=t("cli.autopsy.opt.last"))
    p_autopsy.add_argument("--run", dest="run", metavar="ID", default=None,
                           help=t("cli.autopsy.opt.run"))
    p_autopsy.add_argument("--json", action="store_true",
                           help=t("cli.autopsy.opt.json"))

    p_debug = sub.add_parser(
        "debug-report",
        help=_opt_text("cli.cmd.debug_report",
                       "write a redacted, shareable debug report",
                       active_lang))
    _add_common(p_debug, paths_nargs="?")
    p_debug.add_argument(
        "--run", dest="run", metavar="ID", default="last",
        help=_opt_text("cli.debug_report.opt.run",
                       "classify this run or session id (default: last)",
                       active_lang))
    p_debug.add_argument(
        "--out", "-o", dest="out", metavar="FILE", default=None,
        help=_opt_text("cli.debug_report.opt.out",
                       "write the report here (.md, or .json with --json)",
                       active_lang))
    p_debug.add_argument(
        "--no-model", dest="no_model", action="store_true",
        help=_opt_text("cli.debug_report.opt.no_model",
                       "offline: collect and render deterministically, with "
                       "no model server call",
                       active_lang))
    p_debug.add_argument(
        "--json", action="store_true",
        help=_opt_text("cli.debug_report.opt.json",
                       "print the packet and report as JSON",
                       active_lang))

    p_redteam = sub.add_parser("redteam", help=t("cli.cmd.redteam"))
    p_redteam.add_argument("--mode", choices=("deterministic", "live"),
                           default="deterministic",
                           help=t("cli.redteam.opt.mode"))
    p_redteam.add_argument("--out", metavar="FILE", default=None,
                           help=t("cli.redteam.opt.out"))
    p_redteam.add_argument("--json", action="store_true",
                           help=t("cli.redteam.opt.json"))

    p_artifacts = sub.add_parser("artifacts", help=t("cli.cmd.artifacts"))
    p_artifacts_sub = p_artifacts.add_subparsers(dest="action", required=True)
    p_artifacts_audit = p_artifacts_sub.add_parser(
        "audit", help=t("cli.cmd.artifacts.audit"))
    p_artifacts_audit.add_argument("project", nargs="?", default=None,
                                   help=t("cli.artifacts.opt.project"))
    p_artifacts_audit.add_argument("--root", default=None,
                                   help=t("cli.artifacts.opt.root"))
    p_artifacts_audit.add_argument("--json", action="store_true",
                                   help=t("cli.artifacts.opt.json"))

    p_tools = sub.add_parser("tools", help=t("cli.cmd.tools"))
    _add_common(p_tools, paths_nargs="?")
    p_tools.add_argument("--task", default="", metavar="TEXT",
                         help=t("cli.tools.opt.task"))
    _add_allow_tool(p_tools)
    p_tools.add_argument("--json", action="store_true",
                         help=t("cli.tools.opt.json"))

    p_prompt = sub.add_parser("prompt", help=t("cli.cmd.prompt"))
    _add_common(p_prompt, paths_nargs="*")
    p_prompt.add_argument("--explain", action="store_true",
                          help=t("cli.prompt.opt.explain"))
    p_prompt.add_argument("--last", action="store_true",
                          help=t("cli.prompt.opt.last"))
    p_prompt.add_argument("--compare", metavar="RUN_ID", default=None,
                          help=t("cli.prompt.opt.compare"))
    p_prompt.add_argument("--json", action="store_true",
                          help=t("cli.prompt.opt.json"))

    p_chat = sub.add_parser("chat", help=t("cli.cmd.chat"))
    _add_common(p_chat)
    p_chat.add_argument("--apply", action="store_true")
    p_chat.add_argument("--review", action="store_true")
    p_chat.add_argument("--no-review", dest="no_review", action="store_true")
    p_chat.add_argument("--resume", nargs="?", const="latest", default=None,
                        metavar="ID",
                        help="seed the first task with a prior session: the "
                             "newest (no argument), or the session with this "
                             "id/prefix")
    p_chat.add_argument("--rpc", action="store_true",
                        help="drive the session over stdin/stdout as "
                             "newline-delimited JSON (see `pedacito rpc`)")
    _add_persona(p_chat)

    p_tui = sub.add_parser(
        "tui", help=t("cli.cmd.tui"))
    _add_common(p_tui, paths_nargs="?", dest="project")
    p_tui.add_argument("-t", "--task", default="",
                       help="run this task immediately after the screen opens")
    p_tui.add_argument("--no-apply", dest="apply", action="store_false",
                       default=True,
                       help="start in dry-run mode (edits are previewed only; "
                            "the default in the TUI is apply-on with undo "
                            "backup)")
    p_tui.add_argument("--no-think", dest="no_think", action="store_true",
                       help="start with disable_thinking on")
    p_tui.add_argument("--headless", action="store_true",
                       help="scriptable mode: read commands from stdin and "
                            "write plain-text frames to stdout (also selected "
                            "automatically when stdin is not a TTY)")
    p_tui.add_argument("--width", type=int, default=None, metavar="COLS",
                       help="frame width for scripted/headless runs "
                            "(default: the real terminal size)")
    p_tui.add_argument("--height", type=int, default=None, metavar="ROWS",
                       help="frame height for scripted/headless runs "
                            "(default: the real terminal size)")
    p_tui.add_argument("--screen-reader", dest="screen_reader",
                       action="store_true", default=False,
                       help=t("cli.opt.screen_reader"))
    _add_sandbox_mode(p_tui)

    p_rpc = sub.add_parser("rpc", help=t("cli.cmd.rpc"))
    _add_common(p_rpc, paths_nargs="?")
    _PT = 120.0
    p_rpc.add_argument("--permission-timeout", type=float, default=None,
                       metavar="SECONDS",
                       help="how long a gated tool waits for a "
                            "permission_reply before being denied "
                            f"(default {_PT})")
    p_rpc.add_argument("--events", choices=("on", "off"), default="on",
                       help="stream the engine's incremental events (default "
                            "on); 'off' keeps only the terminal frames")
    p_rpc.add_argument("--describe", action="store_true",
                       help="print the JSON protocol description (methods and "
                            "envelope) and exit 0")
    # The RPC protocol carries these per-request; the defaults below only
    # mirror `chat`: never write, never review, no terminal steering.
    p_rpc.set_defaults(apply=False, review=False, no_review=True,
                       refine=False, plan=False, no_plan=False,
                       resume=False, jsonl=False, rpc=True)

    p_acp = sub.add_parser("acp", help=t("cli.cmd.acp"))
    _add_common(p_acp, paths_nargs="?")
    _PT_ACP = 120.0
    p_acp.add_argument("--permission-timeout", type=float, default=None,
                       metavar="SECONDS",
                       help="how long a gated tool waits for a "
                            "session/request_permission answer before being "
                            f"denied (default {_PT_ACP})")
    _add_execution_mode(p_acp)
    p_acp.set_defaults(apply=False, review=False, no_review=True,
                       refine=False, plan=False, no_plan=True,
                       resume=False, jsonl=False, rpc=False)

    p_daemon = sub.add_parser(
        "daemon", help=t("cli.cmd.daemon"))
    p_daemon.add_argument("action", nargs="?", default="status",
                          choices=("start", "stop", "status", "sessions"),
                          help="start, stop, status (default) or sessions")
    p_daemon.add_argument("--port", type=int, default=0,
                          help="loopback port (0 = let the OS choose)")
    p_daemon.add_argument("--foreground", action="store_true",
                          help="run in this process instead of detaching")
    p_daemon.add_argument("--state-dir", default=None,
                          help="directory for daemon.json (default: the "
                               "per-user state folder)")
    p_daemon.add_argument("--json", action="store_true",
                          help="print one JSON object")
    _add_channels_flag(p_daemon)
    p_daemon.set_defaults(apply=False, review=False, no_review=True,
                          refine=False, plan=False, no_plan=True,
                          resume=False, jsonl=False, rpc=False)

    p_agents = sub.add_parser("agents", help=t("cli.cmd.agents"))
    p_agents.add_argument("action", nargs="?", default="list",
                          choices=("list", "attach", "steer", "cancel", "diff"),
                          help="list (default), attach, steer, cancel or diff")
    p_agents.add_argument("session_id", nargs="?", default="",
                          help="the daemon session id (attach/steer/cancel/diff)")
    p_agents.add_argument("--message", metavar="TEXT", default="",
                          help="steering message (with steer)")
    p_agents.add_argument("--json", action="store_true",
                          help="print one JSON object")
    p_agents.add_argument("--state-dir", default=None,
                          help="daemon state directory to read (default: the "
                               "per-user state folder)")
    _add_channels_flag(p_agents)
    p_agents.set_defaults(apply=False, review=False, no_review=True,
                           refine=False, plan=False, no_plan=True,
                           resume=False, jsonl=False, rpc=False)

    p_sessions = sub.add_parser("sessions", help=t("cli.cmd.sessions"))
    p_sessions.add_argument("action", nargs="?", default="list",
                            choices=("list", "search", "rename", "pin", "unpin",
                                     "archive", "unarchive", "gc",
                                     "prune-worktrees", "worktree"),
                            help="list (default), search, rename, pin, unpin, "
                                 "archive, unarchive, gc, prune-worktrees or "
                                 "worktree")
    p_sessions.add_argument("target", nargs="?", default="",
                            help="search query (search), session id "
                                 "(rename/pin/unpin/archive/unarchive) or "
                                 "worktree subcommand "
                                 "(diff/merge/cherry-pick/delete)")
    p_sessions.add_argument("value", nargs="?", default="",
                            help="new title (rename) or worktree name "
                                 "(worktree)")
    p_sessions.add_argument("-q", "--search", dest="search_query",
                            metavar="QUERY", default="",
                            help="search session content and titles (implies "
                                 "the search action)")
    p_sessions.add_argument("--scope", choices=("repo", "worktrees", "all"),
                            default="repo",
                            help="which stores to query (default: repo)")
    p_sessions.add_argument("--branch", metavar="NAME", default="",
                            help="only sessions on this git branch")
    p_sessions.add_argument("--from-pr", dest="from_pr",
                            metavar="URL_OR_NUM", default="",
                            help="only sessions for this pull request (url or "
                                 "number)")
    p_sessions.add_argument("--archived", action="store_true",
                            help="include archived sessions")
    p_sessions.add_argument("--pinned", action="store_true",
                            help="only pinned sessions")
    p_sessions.add_argument("--limit", type=int, default=20,
                            help="max sessions to show (default 20)")
    p_sessions.add_argument("--dry-run", action="store_true",
                            help="gc: report what would change, mutate nothing")
    p_sessions.add_argument("--archive-days", dest="archive_days",
                            type=int, default=None, metavar="N",
                            help="gc: auto-archive unpinned sessions older "
                                 "than N days (0 disables)")
    p_sessions.add_argument("--tool-days", dest="tool_days",
                            type=int, default=None, metavar="N",
                            help="gc: compact bulky tool turns older than N "
                                 "days (0 disables)")
    p_sessions.add_argument("--scratch-days", dest="scratch_days",
                            type=int, default=None, metavar="N",
                            help="gc: prune .pedacito/scratch/*.log older "
                                 "than N days (0 disables)")
    p_sessions.add_argument("--json", action="store_true",
                            help="print one JSON object")
    p_sessions.add_argument("--state-dir", default=None,
                            help="daemon state directory to read (default: "
                                 "the per-user state folder)")
    p_sessions.add_argument("--project", default=None,
                            help="project root (default: current directory)")
    p_sessions.add_argument("--force", action="store_true",
                            help="force removal of dirty worktrees")
    p_sessions.add_argument("--delete-after", action="store_true",
                            help="delete worktree and branch after successful "
                                 "merge/cherry-pick")
    p_sessions.add_argument("--keep-branch", dest="keep_branch",
                            action="store_true",
                            help="keep git branch when deleting a worktree")
    p_sessions.add_argument("--allow-secrets", dest="allow_secrets",
                            action="store_true",
                            help="override secret pre-flight refusal during "
                                 "worktree merge/cherry-pick")
    p_sessions.add_argument("--target-branch", dest="target_branch",
                            default="", metavar="BRANCH",
                            help="target branch for worktree "
                                 "merge/cherry-pick")
    p_sessions.set_defaults(apply=False, review=False, no_review=True,
                            refine=False, plan=False, no_plan=True,
                            resume=False, jsonl=False, rpc=False)

    p_workflow = sub.add_parser("workflow", help=t("cli.cmd.workflow"))
    wf_sub = p_workflow.add_subparsers(dest="workflow_action", required=True)
    p_wf_list = wf_sub.add_parser("list", help=t("cli.workflow.help.list"))
    p_wf_list.add_argument("--root", default=None, help=t("cli.workflow.opt.root"))
    p_wf_list.add_argument("--json", action="store_true",
                           help=t("cli.workflow.opt.json"))
    p_wf_list.add_argument("--personas", action="store_true",
                           help=t("cli.workflow.opt.personas"))
    p_wf_validate = wf_sub.add_parser(
        "validate", help=t("cli.workflow.help.validate"))
    p_wf_validate.add_argument("target", nargs="+",
                               help=t("cli.workflow.opt.target"))
    p_wf_validate.add_argument("--root", default=None,
                               help=t("cli.workflow.opt.root"))
    p_wf_validate.add_argument("--json", action="store_true",
                               help=t("cli.workflow.opt.json"))
    p_wf_run = wf_sub.add_parser("run", help=t("cli.workflow.help.run"))
    p_wf_run.add_argument("target", help=t("cli.workflow.opt.target"))
    p_wf_run.add_argument("--root", default=None, help=t("cli.workflow.opt.root"))
    p_wf_run.add_argument("--config", metavar="FILE", default=None,
                          help=t("cli.workflow.opt.config"))
    p_wf_run.add_argument("--profile", metavar="NAME", default=None,
                          help=t("cli.workflow.opt.profile"))
    p_wf_run.add_argument("--max-cost", dest="max_cost", type=float,
                          default=None, metavar="USD",
                          help=t("cli.workflow.opt.max_cost"))
    p_wf_run.add_argument("--max-minutes", dest="max_minutes", type=float,
                          default=None, metavar="N",
                          help=t("cli.workflow.opt.max_minutes"))
    p_wf_run.add_argument("--json", action="store_true",
                          help=t("cli.workflow.opt.json"))
    p_wf_resume = wf_sub.add_parser("resume", help=t("cli.workflow.help.resume"))
    p_wf_resume.add_argument("run_id", help=t("cli.workflow.opt.run_id"))
    p_wf_resume.add_argument("--root", default=None,
                             help=t("cli.workflow.opt.root"))
    p_wf_resume.add_argument("--config", metavar="FILE", default=None,
                             help=t("cli.workflow.opt.config"))
    p_wf_resume.add_argument("--profile", metavar="NAME", default=None,
                             help=t("cli.workflow.opt.profile"))
    p_wf_resume.add_argument("--json", action="store_true",
                             help=t("cli.workflow.opt.json"))
    p_wf_status = wf_sub.add_parser("status", help=t("cli.workflow.help.status"))
    p_wf_status.add_argument("run_id", nargs="?", default="",
                             help=t("cli.workflow.opt.run_id"))
    p_wf_status.add_argument("--root", default=None,
                             help=t("cli.workflow.opt.root"))
    p_wf_status.add_argument("--json", action="store_true",
                             help=t("cli.workflow.opt.json"))
    p_workflow.set_defaults(apply=False, review=False, no_review=True,
                            refine=False, plan=False, no_plan=True,
                            resume=False, jsonl=False, rpc=False,
                            paths=None)

    p_workspace = sub.add_parser("workspace", help=t("cli.cmd.workspace"))
    ws_sub = p_workspace.add_subparsers(dest="workspace_action", required=True)
    p_ws_init = ws_sub.add_parser("init", help=t("cli.workspace.help.init"))
    p_ws_init.add_argument("--root", default=None,
                           help=t("cli.workspace.opt.root"))
    p_ws_init.add_argument("--force", action="store_true",
                           help=t("cli.workspace.opt.force"))
    p_ws_list = ws_sub.add_parser("list", help=t("cli.workspace.help.list"))
    p_ws_list.add_argument("--root", default=None,
                           help=t("cli.workspace.opt.root"))
    p_ws_list.add_argument("--json", action="store_true",
                           help=t("cli.workspace.opt.json"))
    p_ws_status = ws_sub.add_parser("status", help=t("cli.workspace.help.status"))
    p_ws_status.add_argument("--root", default=None,
                             help=t("cli.workspace.opt.root"))
    p_ws_status.add_argument("--json", action="store_true",
                             help=t("cli.workspace.opt.json"))
    p_ws_index = ws_sub.add_parser("index", help=t("cli.workspace.help.index"))
    p_ws_index.add_argument("--root", default=None,
                            help=t("cli.workspace.opt.root"))
    p_ws_index.add_argument("--json", action="store_true",
                            help=t("cli.workspace.opt.json"))
    p_workspace.set_defaults(apply=False, review=False, no_review=True,
                             refine=False, plan=False, no_plan=True,
                             resume=False, jsonl=False, rpc=False,
                             paths=None)

    p_schedule = sub.add_parser(
        "schedule", help=t("cli.cmd.schedule"))
    p_schedule.add_argument("action", nargs="?", default="list",
                            choices=("list", "add", "remove", "run-once",
                                     "start"),
                            help="list, add, remove, run-once or start "
                                 "(default: list)")
    p_schedule.add_argument("spec_id", nargs="?", default="",
                            help="schedule id (remove / run-once)")
    p_schedule.add_argument("--id", default="", metavar="ID",
                            help="schedule id (add)")
    p_schedule.add_argument("--cron", default="", metavar="EXPR",
                            help="5-field cron expression, e.g. '0 9 * * 1-5' "
                                 "(add)")
    p_schedule.add_argument("--project", default=None, metavar="DIR",
                            help="project root (add; default: current dir)")
    p_schedule.add_argument("-t", "--task", default="", metavar="TEXT",
                            help="task text (add)")
    p_schedule.add_argument("--mode", default="auto",
                            choices=("auto", "two_phase", "interleaved"),
                            help="task engine for the run (add; default auto)")
    p_schedule.add_argument("--max-cost", type=float, default=0.50,
                            metavar="USD", help="cost cap per run (add)")
    p_schedule.add_argument("--max-minutes", type=float, default=10.0,
                            metavar="N", help="time cap per run, minutes (add)")
    p_schedule.add_argument("--poll-seconds", type=float, default=15.0,
                            metavar="N", help="poll interval (start)")
    p_schedule.add_argument("--json", action="store_true",
                            help="print one JSON object")
    p_schedule.set_defaults(apply=False, review=False, no_review=True,
                            refine=False, plan=False, no_plan=True,
                            resume=False, jsonl=False, rpc=False)

    p_watch = sub.add_parser(
        "watch", help=t("cli.cmd.watch"))
    p_watch.add_argument("project", nargs="?", default=".",
                         help="project root (default: current directory)")
    p_watch.add_argument("--glob", action="append", default=[], metavar="PATTERN",
                         help="fnmatch glob to watch; repeatable (default: *)")
    p_watch.add_argument("-t", "--task", default="", metavar="TEXT",
                         help="task to run when a watched file changes "
                              "(required)")
    p_watch.add_argument("--debounce-ms", type=int, default=1500, metavar="N",
                         help="quiet period before a burst of saves fires "
                              "once (default: 1500)")
    p_watch.add_argument("--max-cost", type=float, default=0.50,
                         metavar="USD", help="cost cap per triggered run")
    p_watch.add_argument("--max-minutes", type=float, default=5.0,
                         metavar="N",
                         help="time cap per triggered run; with --once --wait, "
                              "the wait deadline (minutes)")
    p_watch.add_argument("--once", action="store_true",
                         help=t("cli.watch.opt.once"))
    p_watch.add_argument("--wait", action="store_true",
                         help=t("cli.watch.opt.wait"))
    p_watch.add_argument("--json", action="store_true",
                         help="print one JSON object")
    p_watch.set_defaults(apply=False, review=False, no_review=True,
                         refine=False, plan=False, no_plan=True,
                         resume=False, jsonl=False, rpc=False)

    p_cal = sub.add_parser("calibrate", help=t("cli.cmd.calibrate"))
    p_cal.add_argument("--recalibrate", action="store_true",
                       help="measure again even if a fresh card exists")
    p_cal.add_argument("--all", action="store_true",
                       help="calibrate every LOCAL profile in turn (hosted "
                            "profiles are skipped; fresh cards are skipped "
                            "unless --recalibrate)")
    p_cal.add_argument("-y", "--yes", action="store_true",
                       help="skip the confirmation prompt (with --all)")
    p_cal.add_argument("--quick", action="store_true",
                       help="skip the long-context and capability probes")
    p_cal.add_argument("--repeats", type=int, default=None,
                       help="run each probe this many times (default: 3, or 1 "
                            "with --quick) and record the mean and spread")
    for flag in ("--url", "--model", "--config", "--profile"):
        p_cal.add_argument(flag)
    p_cal.add_argument("--root", default=None)
    p_cal.add_argument("paths", nargs="*", default=["."], help=argparse.SUPPRESS)

    p_models = sub.add_parser(
        "models", help=t("cli.cmd.models"))
    p_models.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                          default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    p_models.add_argument("action", nargs="?", default="show",
                          choices=["scan", "show", "list", "refresh", "pull",
                                   "serve", "pack"],
                          help=t("cli.models.help.action"))
    p_models.add_argument("target", nargs="?", default="", metavar="MODEL",
                          help=t("cli.models.pack.target"))
    p_models.add_argument("pack_target", nargs="?", default="", metavar="NAME_OR_FILE",
                          help=t("cli.models.pack.target_name"))
    p_models.add_argument("--runtime", choices=["ollama", "lemonade", "llama.cpp"],
                          default="",
                          help="runtime for pull/serve (ollama, lemonade, llama.cpp)")
    p_models.add_argument("--port", type=int, default=None, metavar="PORT",
                          help="TCP port for models serve")
    p_models.add_argument("--dry-run", dest="dry_run", action="store_true",
                          help="with pull/serve: print the exact argv/endpoint without executing")
    p_models.add_argument("--root", default=None,
                          help="project root (with models serve)")
    p_models.add_argument("--json", action="store_true",
                          help=t("cli.models.help.json"))
    p_models.add_argument("--url", action="append", default=[], metavar="URL",
                          help="server base url to probe; repeatable")
    p_models.add_argument("--api-key-env", metavar="VAR",
                          help="environment variable holding the API key "
                               "(hosted servers only)")
    p_models.add_argument("--match", metavar="PATTERN",
                          help="only consider models whose id matches (fnmatch)")
    grp = p_models.add_mutually_exclusive_group()
    grp.add_argument("--all", action="store_true",
                     help="include models the server has not loaded")
    grp.add_argument("--loaded", action="store_true",
                     help="only models the server reports as loaded")
    p_models.add_argument("--calibrate", choices=["none", "quick", "full"],
                          default=None,
                          help="calibrate selected models (local default: quick; "
                               "hosted: only when given)")
    p_models.add_argument("-y", "--yes", action="store_true",
                          help="confirm model pull/serve or select all matching models")
    p_models.add_argument("--vram-gb", type=int, default=None, metavar="GB",
                          help="GPU VRAM of the server machine (asked if omitted)")
    p_models.add_argument("--config", metavar="FILE",
                          help="write profiles to this config file "
                               "(default: the user config)")
    p_models.add_argument("--profile", metavar="NAME",
                          help="show this profile's snapshot (with show)")
    p_models.add_argument("--model", metavar="ID",
                          help="model id override (with show/pull/serve)")
    p_models.add_argument("--pack-profile", action="append", default=[],
                          metavar="NAME",
                          help=t("cli.models.pack.profile"))
    p_models.add_argument("--out", metavar="FILE",
                          help=t("cli.models.pack.out"))
    p_models.add_argument("--apply", action="store_true",
                          help=t("cli.models.pack.apply"))

    p_setup = sub.add_parser(
        "setup", help=t("cli.cmd.setup"))
    p_setup.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                         default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    p_setup.add_argument("--non-interactive", dest="non_interactive",
                         action="store_true",
                         help="run without interactive prompts")
    p_setup.add_argument("--runtime", default="", metavar="NAME",
                         help="preferred local runtime (ollama, lemonade, llama.cpp, lmstudio)")
    p_setup.add_argument("--model", default="", metavar="ID",
                         help="model id to configure")
    p_setup.add_argument("--skip-smoke", dest="skip_smoke",
                         action="store_true",
                         help="skip the optional post-setup smoke task")
    p_setup.add_argument("-y", "--yes", action="store_true",
                         help="confirm model pull/serve and config write")
    p_setup.add_argument("--dry-run", dest="dry_run", action="store_true",
                         help="probe hardware and print exact actions without executing")
    p_setup.add_argument("--json", action="store_true",
                         help="print structured JSON result")
    p_setup.add_argument("--config", metavar="FILE", default=None,
                         help="target config file (default: user config)")
    p_setup.add_argument("--root", default=None,
                         help="project root for background serve logs")
    p_setup.add_argument("--offline", metavar="BUNDLE_DIR", default=None,
                         help=t("cli.setup.offline"))

    p_bundle = sub.add_parser("bundle", help=t("cli.cmd.bundle"))
    p_bundle.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                          default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    bundle_sub = p_bundle.add_subparsers(dest="bundle_action", required=True)
    p_bundle_create = bundle_sub.add_parser(
        "create", help=t("cli.bundle.create"))
    p_bundle_create.add_argument("out_dir", metavar="OUT_DIR",
                                 help="directory to create the bundle in")
    p_bundle_create.add_argument("--include-wheels", dest="include_wheels",
                                 action="store_true",
                                 help="also copy local .whl files from "
                                      "dist/ or wheelhouse/")
    p_bundle_create.add_argument("--json", action="store_true",
                                 help="print the manifest as JSON")
    p_bundle_verify = bundle_sub.add_parser(
        "verify", help=t("cli.bundle.verify"))
    p_bundle_verify.add_argument("bundle_dir", metavar="BUNDLE_DIR",
                                 help="bundle directory to verify")
    p_bundle_verify.add_argument("--json", action="store_true",
                                 help="print the result as JSON")

    p_profiles = sub.add_parser(
        "profiles", help=t("cli.cmd.profiles"))
    p_profiles.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                            default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    p_profiles.add_argument("--recommend", action="store_true",
                            help="suggest a profile per role, with reasons")
    p_profiles.add_argument("--apply-roles", dest="apply_roles",
                            action="store_true",
                            help="write the recommended roles = {...} (asks first)")
    p_profiles.add_argument("--json", action="store_true",
                            help="print the profiles as JSON")
    p_profiles.add_argument("-y", "--yes", action="store_true",
                            help="with --apply-roles: do not ask for confirmation")
    p_profiles.add_argument("--config", metavar="FILE")
    p_profiles.add_argument("--profile", metavar="NAME")

    p_profile = sub.add_parser(
        "profile", help=t("cli.cmd.profile"))
    prof_action = p_profile.add_mutually_exclusive_group()
    prof_action.add_argument("--show", action="store_true",
                             help="print the snapshot, last probe and tuning "
                                  "(the default)")
    prof_action.add_argument("--run", action="store_true",
                             help="force one speed/prefill probe of the active "
                                  "model")
    prof_action.add_argument("--reset", action="store_true",
                             help="drop cached measurements and set an "
                                  "explicit auto_tune = true to false")
    prof_action.add_argument("--advise", action="store_true",
                             help="recommend hardware-aware server flags "
                                  "(-ngl, -fa, KV quant, MoE) for the active "
                                  "model; offline, no model call")
    p_profile.add_argument("--json", action="store_true",
                           help="print structured JSON (show/run/advise)")
    p_profile.add_argument("--config", metavar="FILE")
    p_profile.add_argument("--profile", metavar="NAME")

    p_reset = sub.add_parser("reset", help=t("cli.cmd.reset"))
    p_reset.add_argument("paths", nargs="*", default=["."],
                         help=argparse.SUPPRESS)
    p_reset.add_argument("--root", default=None)
    p_reset.add_argument("--dry-run", action="store_true",
                         help="show what would be removed, then exit")
    p_reset.add_argument("-y", "--yes", action="store_true",
                         help="do not ask for confirmation")
    p_reset.add_argument("--keep-memory", action="store_true",
                         help="keep .pedacito/memory.md (remembered facts)")
    p_reset.add_argument("--keep-config", "--keep-authored",
                         dest="keep_config", action="store_true",
                         help="keep authored .pedacito/rules, skills, prompts "
                              "and instruction files")
    p_reset.add_argument("--force", action="store_true",
                         help="also remove git worktrees under "
                              ".pedacito/worktrees (discards uncommitted work)")
    p_reset.add_argument("--reindex", action="store_true",
                         help="rebuild the index after the wipe")
    p_reset.add_argument("--no-summaries", action="store_true",
                         help="with --reindex: build the static index only "
                              "(no model calls)")
    p_reset.add_argument("--url", help="server base url (with --reindex)")
    p_reset.add_argument("--model", help="model id/name (with --reindex)")
    p_reset.add_argument("--config", metavar="FILE")
    p_reset.add_argument("--profile", metavar="NAME")

    p_prune = sub.add_parser("prune", help=t("cli.cmd.prune"))
    p_prune.add_argument("paths", nargs="*", default=["."])
    p_prune.add_argument("--keep-sessions", type=int, default=None, metavar="N")
    p_prune.add_argument("--keep-backups", type=int, default=None, metavar="N")
    p_prune.add_argument("--dry-run", action="store_true")
    p_prune.add_argument("--root", default=None)
    p_prune.add_argument("--config", metavar="FILE")
    p_prune.add_argument("--profile", metavar="NAME")

    p_serve = sub.add_parser("serve", help=t("cli.cmd.serve"))
    p_serve.add_argument("command", nargs=argparse.REMAINDER,
                         help="the command to run; use `-- COMMAND...`")
    p_serve.add_argument("--name", default="",
                         help="registry name (default: derived from the command)")
    p_serve.add_argument("--wait", type=float, default=None,
                         help="seconds to wait for a printed URL")
    p_serve.add_argument("--root", default=None)
    p_serve.add_argument("--config", metavar="FILE")
    p_serve.add_argument("--profile", metavar="NAME")
    # Secure remote workspace mode: these flags (or a missing positional
    # command) dispatch `pdc serve` to remote_server.run_remote instead of the
    # background dev-server launcher.
    p_serve.add_argument("--host", default=None, metavar="ADDR",
                         help="bind address for the remote workspace "
                              "(default 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=None, metavar="N",
                         help="port for the remote workspace (default: "
                              "OS-chosen)")
    p_serve.add_argument("--allow-remote", action="store_true",
                         help="permit a non-loopback bind (requires TLS)")
    p_serve.add_argument("--tls-cert", metavar="FILE", default=None,
                         help="TLS certificate chain for the remote workspace")
    p_serve.add_argument("--tls-key", metavar="FILE", default=None,
                         help="TLS private key for the remote workspace")
    p_serve.add_argument("--tls-self-signed", action="store_true",
                         help="mint an ephemeral self-signed certificate "
                              "(needs openssl on PATH)")
    p_serve.add_argument("--insecure-lan-http", action="store_true",
                         help="allow plain-HTTP on a non-loopback bind "
                              "(trusted VPN/SSH tunnel only)")
    p_serve.add_argument("--remote-write", action="store_true",
                         help="let remote/PWA sessions write files and run "
                              "commands (default is read-only review)")

    p_procs = sub.add_parser("procs", help=t("cli.cmd.procs"))
    p_procs.add_argument("action", nargs="?", default="list",
                         choices=["list", "logs", "stop"])
    p_procs.add_argument("name", nargs="?", default="")
    p_procs.add_argument("--tail", type=int, default=4000,
                         help="with logs: last N characters (default 4000)")
    p_procs.add_argument("--all", action="store_true",
                         help="with list: also show superseded stopped entries")
    p_procs.add_argument("--root", default=None)
    p_procs.add_argument("--config", metavar="FILE")
    p_procs.add_argument("--profile", metavar="NAME")

    p_connect = sub.add_parser("connect", help=t("cli.cmd.connect"))
    p_connect.add_argument("target", help="user@host:/project to tunnel to")
    p_connect.add_argument("--port", type=int, default=None, metavar="N",
                           help="remote workspace port (default 8756)")
    p_connect.add_argument("--local-port", type=int, default=None, metavar="N",
                           help="local tunnel port (default: OS-chosen)")
    p_connect.add_argument("--browser", action="store_true",
                           help="open the tunneled URL in the browser "
                                "(the default)")
    p_connect.add_argument("--no-browser", action="store_true",
                           help="do not open a browser; print the URL only")
    p_connect.add_argument("--dry-run", action="store_true",
                           help="print the ssh command without running it")

    p_lsp = sub.add_parser("lsp", help=t("cli.cmd.lsp"))
    p_lsp.add_argument("--file", required=True, help="project-relative file")
    p_lsp.add_argument("--op", default="definition",
                       choices=["definition", "references", "hover",
                                "diagnostics"])
    p_lsp.add_argument("--line", type=int, default=1)
    p_lsp.add_argument("--column", type=int, default=1)
    p_lsp.add_argument("--root", default=None)
    p_lsp.add_argument("--config", metavar="FILE")
    p_lsp.add_argument("--profile", metavar="NAME")

    p_mcp = sub.add_parser("mcp", help=t("cli.cmd.mcp"))
    p_mcp.add_argument("action", nargs="?", default="list",
                       choices=["list", "status", "login", "logout",
                                "restart", "serve"])
    p_mcp.add_argument("name", nargs="?", default="",
                       help="server name for login/logout/restart")
    p_mcp.add_argument("--root", default=None)
    p_mcp.add_argument("--read-only", action="store_true",
                       help="with serve: expose read-only tools only "
                            "(the default)")
    p_mcp.add_argument("--json", action="store_true",
                       help="print machine-readable output")
    p_mcp.add_argument("--config", metavar="FILE")
    p_mcp.add_argument("--profile", metavar="NAME")

    p_mem = sub.add_parser("memory", help=t("cli.cmd.memory"))
    p_mem.add_argument("paths", nargs="*", default=["."])
    p_mem.add_argument("--add", metavar="TEXT")
    p_mem.add_argument("--forget", metavar="TEXT")
    p_mem.add_argument("--global", dest="use_global", action="store_true",
                       help="use the user-level memory instead of the project's")
    p_mem.add_argument("--consolidate", action="store_true",
                       help="compact recent session history into a "
                            "consolidated handoff checkpoint "
                            "(.pedacito/consolidated_session.md)")
    p_mem.add_argument("--root", default=None)
    p_mem.add_argument("--config", metavar="FILE")
    p_mem.add_argument("--profile", metavar="NAME")

    p_trust = sub.add_parser("trust", help=t("cli.cmd.trust"))
    p_trust.add_argument("paths", nargs="*", default=["."])
    p_trust.add_argument("--yes", action="store_true")
    p_trust.add_argument("--root", default=None)
    p_trust.add_argument("--config", metavar="FILE")
    p_trust.add_argument("--profile", metavar="NAME")
    p_trust.add_argument("--package", metavar="NAME_OR_PATH",
                         help=t("cli.trust.package"))

    p_create_skill = sub.add_parser(
        "create-skill",
        help="create a validated skill, command, hook or codemod package")
    p_create_skill.add_argument("name", nargs="?", default=None,
                                metavar="NAME")
    p_create_skill.add_argument(
        "--kind", choices=("skill", "command", "hook", "codemod"),
        default="skill")
    p_create_skill.add_argument("--scope", choices=("project", "user"),
                                default="project")
    p_create_skill.add_argument("--prompt", default="",
                                help="description/body source for the artifact")
    p_create_skill.add_argument("--from-chat", action="store_true",
                                dest="from_chat",
                                help="read --prompt, or piped stdin when not a TTY")
    p_create_skill.add_argument("--dry-run", action="store_true")
    p_create_skill.add_argument("--json", action="store_true")

    p_pkg = sub.add_parser("pkg", aliases=["package"], help=t("cli.cmd.pkg"))
    pkg_sub = p_pkg.add_subparsers(dest="action", required=True)
    p_pkg_install = pkg_sub.add_parser("install", help=t("cli.pkg.install"))
    p_pkg_install.add_argument("source")
    p_pkg_install.add_argument("--scope", choices=("user", "project"), default="user",
                               help=t("cli.pkg.opt.scope"))
    p_pkg_install.add_argument("--root", default=None,
                               help="explicit package container (project root for --scope project)")
    p_pkg_install.add_argument("--trust", action="store_true")
    p_pkg_install.add_argument("--registry", dest="registry_url", metavar="URL",
                               default=None, help=t("cli.pkg.opt.registry"))
    p_pkg_install.add_argument("--allow-untrusted", action="store_true",
                               dest="allow_untrusted",
                               help=t("cli.pkg.opt.allow_untrusted"))
    p_pkg_install.add_argument("--dry-run", action="store_true",
                               help=t("cli.pkg.opt.dry_run"))
    p_pkg_install.add_argument("--json", action="store_true",
                               help=t("cli.pkg.opt.json"))
    p_pkg_search = pkg_sub.add_parser("search", help=t("cli.pkg.search"))
    p_pkg_search.add_argument("query", nargs="?", default="")
    p_pkg_search.add_argument("--tag", default="", help=t("cli.pkg.opt.tag"))
    p_pkg_search.add_argument("--capability", default="",
                              help=t("cli.pkg.opt.capability"))
    p_pkg_search.add_argument("--registry", dest="registry_url", metavar="URL",
                              default=None, help=t("cli.pkg.opt.registry"))
    p_pkg_search.add_argument("--json", action="store_true",
                              help=t("cli.pkg.opt.json"))
    p_pkg_registry = pkg_sub.add_parser("registry", help=t("cli.pkg.registry"))
    registry_sub = p_pkg_registry.add_subparsers(
        dest="registry_action", required=True,
        metavar="{list,add,remove,sync}")
    for reg_action in ("list", "sync"):
        p_reg = registry_sub.add_parser(reg_action,
                                        help=t(f"cli.pkg.registry.{reg_action}"))
        p_reg.add_argument("--json", action="store_true",
                           help=t("cli.pkg.opt.json"))
    p_reg_add = registry_sub.add_parser("add", help=t("cli.pkg.registry.add"))
    p_reg_add.add_argument("source", help=t("cli.pkg.registry.source"))
    p_reg_add.add_argument("--json", action="store_true",
                           help=t("cli.pkg.opt.json"))
    p_reg_remove = registry_sub.add_parser("remove",
                                           help=t("cli.pkg.registry.remove"))
    p_reg_remove.add_argument("source", help=t("cli.pkg.registry.source"))
    p_reg_remove.add_argument("--json", action="store_true",
                              help=t("cli.pkg.opt.json"))
    p_pkg_uninstall = pkg_sub.add_parser("uninstall", help=t("cli.pkg.uninstall"))
    p_pkg_uninstall.add_argument("name")
    p_pkg_uninstall.add_argument("--scope", choices=("user", "project"), default="user",
                                 help=t("cli.pkg.opt.scope"))
    p_pkg_uninstall.add_argument("--root", default=None)
    p_pkg_uninstall.add_argument("--dry-run", action="store_true",
                                 help=t("cli.pkg.opt.dry_run"))
    p_pkg_uninstall.add_argument("--json", action="store_true",
                                 help=t("cli.pkg.opt.json"))
    for action in ("list", "reload"):
        parser = pkg_sub.add_parser(action, help=t(f"cli.pkg.{action}"))
        # Omitted --scope means BOTH stores: the user store and the current
        # project's .pedacito/packages/. An explicit value filters.
        parser.add_argument("--scope", choices=("user", "project"), default=None,
                            help=t("cli.pkg.opt.scope_both"))
        parser.add_argument("--root", default=None)
        parser.add_argument("--dry-run", action="store_true",
                            help=t("cli.pkg.opt.dry_run"))
        parser.add_argument("--json", action="store_true",
                            help=t("cli.pkg.opt.json"))
    p_pkg_audit = pkg_sub.add_parser("audit", help=t("cli.pkg.audit"))
    p_pkg_audit.add_argument("target")
    p_pkg_audit.add_argument("--scope", choices=("user", "project"), default="user",
                             help=t("cli.pkg.opt.scope"))
    p_pkg_audit.add_argument("--root", default=None)
    p_pkg_audit.add_argument("--dry-run", action="store_true",
                             help=t("cli.pkg.opt.dry_run"))
    p_pkg_audit.add_argument("--json", action="store_true",
                             help=t("cli.pkg.opt.json"))
    p_pkg_eval = pkg_sub.add_parser("eval", help="benchmark package prompt cost and triggers")
    p_pkg_eval.add_argument("target", metavar="NAME_OR_PATH")
    mode_group = p_pkg_eval.add_mutually_exclusive_group()
    mode_group.add_argument("--offline", dest="offline", action="store_true",
                            default=True, help="deterministic local audit (default)")
    mode_group.add_argument("--live", dest="offline", action="store_false",
                            help="run selected eval tasks against the model")
    p_pkg_eval.add_argument("--tasks", nargs="*", default=[], metavar="ID")
    p_pkg_eval.add_argument("--root", default=None)
    p_pkg_eval.add_argument("--json", action="store_true")

    p_audit = sub.add_parser(
        "audit",
        help="security-review DAG: scan a repository and fix selected findings")
    p_audit.add_argument("project", nargs="?", default=None,
                         help="project to audit (default: current directory)")
    p_audit.add_argument("--offline", action="store_true",
                         help="deterministic pre-scan only; zero model calls")
    p_audit.add_argument("--fix", nargs="+", default=[], metavar="ID",
                         help="apply fixes for these finding ids inside an "
                              "isolated git worktree (never the user's branch)")
    p_audit.add_argument("--severity",
                         choices=("critical", "high", "medium", "low"),
                         default=None,
                         help="only report findings at or above this severity")
    p_audit.add_argument("--max-cost", type=float, default=1.0, metavar="FLOAT",
                         help="cost ceiling for the agent DAG (USD)")
    p_audit.add_argument("--max-minutes", type=float, default=15.0,
                         metavar="FLOAT", help="wall-clock ceiling for the DAG")
    p_audit.add_argument("--json", action="store_true",
                         help="print the report (or patch result) as JSON")
    p_audit.add_argument("--root", default=None)
    p_audit.add_argument("--config", metavar="FILE")
    p_audit.add_argument("--profile", metavar="NAME")

    p_import = sub.add_parser("import", help=t("cli.cmd.import"))
    p_import.add_argument("source", choices=("claude", "opencode", "pi", "cursor"))
    p_import.add_argument("project", nargs="?", default=".")
    p_import.add_argument("--apply", action="store_true",
                          help="write the previewed files (default: dry run)")
    p_import.add_argument("--overwrite", action="store_true",
                          help="replace existing target files (requires --apply)")
    p_import.add_argument("--json", action="store_true",
                          help="print the plan and result as JSON")

    p_tests = sub.add_parser("tests", help=t("cli.cmd.tests"))
    p_tests.add_argument("paths", nargs="*", default=["."])
    p_tests.add_argument("--files", nargs="*", default=[], metavar="FILE")
    p_tests.add_argument("--root", default=None)
    p_tests.add_argument("--config", metavar="FILE")
    p_tests.add_argument("--profile", metavar="NAME")

    p_web = sub.add_parser("webcheck", help=t("cli.cmd.webcheck"))
    p_web.add_argument("paths", nargs="*", default=["."])
    p_web.add_argument("--files", nargs="*", default=[], metavar="FILE")
    p_web.add_argument("--root", default=None)
    p_web.add_argument("--config", metavar="FILE")
    p_web.add_argument("--profile", metavar="NAME")

    p_dom = sub.add_parser("domcheck", help=t("cli.cmd.domcheck"))
    p_dom.add_argument("paths", nargs="*", default=["."])
    p_dom.add_argument("--entry", default="", metavar="FILE",
                       help="entry HTML to load (default: detected index "
                            "page, or dom_entry from config)")
    p_dom.add_argument("--timeout", type=int, default=0, metavar="SECONDS",
                       help="cap one page load (default: dom_timeout, 45)")
    p_dom.add_argument("--snapshot", metavar="FILE",
                       help="save the mounted-DOM snapshot here")
    p_dom.add_argument("--baseline", metavar="FILE",
                       help="diff the mounted surface against this earlier "
                            "snapshot (regression check)")
    p_dom.add_argument("--root", default=None)
    p_dom.add_argument("--config", metavar="FILE")
    p_dom.add_argument("--profile", metavar="NAME")

    p_skills = sub.add_parser("skills", help=t("cli.cmd.skills"))
    p_skills.add_argument("words", nargs="*", default=[],
                          help="[list | show NAME | add NAME | draft "
                               "\"PROMPT\" | rm NAME] [PROJECT]")
    p_skills.add_argument("--description", default="", metavar="TEXT",
                          help="one-line description (skills add)")
    p_skills.add_argument("--triggers", default="", metavar="K1,K2,...",
                          help="comma-separated trigger keywords (skills add)")
    p_skills.add_argument("--body", default="", metavar="TEXT",
                          help="the checklist body (skills add)")
    p_skills.add_argument("--global", dest="use_global", action="store_true",
                          help="use the user-level skill library instead of "
                               "the project's")
    p_skills.add_argument("--url", default=None)
    p_skills.add_argument("--model", default=None)
    p_skills.add_argument("--root", default=None)
    p_skills.add_argument("--config", metavar="FILE")
    p_skills.add_argument("--profile", metavar="NAME")
    p_skills.add_argument("--json", action="store_true",
                          help="emit machine-readable output (skills doctor)")

    p_rename = sub.add_parser("rename", help=t("cli.cmd.rename"))
    p_rename.add_argument("old", help="the existing identifier")
    p_rename.add_argument("new", help="the new identifier")
    p_rename.add_argument("--file", default="", metavar="PATH",
                          help="scope: one file and the files that import it "
                               "(default: all indexed project source)")
    p_rename.add_argument("--strings", action="store_true",
                          help="also rename whole-word occurrences inside "
                               "string literals (test labels, docs that name "
                               "the API); comments stay untouched")
    p_rename.add_argument("--include-labels", action="store_true",
                          help="also rename test-label strings only (the "
                               "first argument of test/it/describe/suite); "
                               "every other string literal stays untouched")
    p_rename.add_argument("--apply", action="store_true",
                          help="write the rename (default: dry-run preview "
                               "with unified diffs)")
    p_rename.add_argument("--root", default=None)

    p_codemod = sub.add_parser("codemod", help=t("cli.cmd.codemod"))
    p_codemod.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                           default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    codemod_sub = p_codemod.add_subparsers(
        dest="codemod_action", required=True, metavar="{list,preview,apply}")
    p_cm_list = codemod_sub.add_parser(
        "list", help=t("cli.codemod.help.list"))
    p_cm_list.add_argument("project", nargs="?", default=".",
                           help=t("cli.codemod.opt.project"))
    p_cm_list.add_argument("--root", default=None,
                           help=t("cli.codemod.opt.root"))
    p_cm_list.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                           default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    for codemod_action in ("preview", "apply"):
        p_cm_action = codemod_sub.add_parser(
            codemod_action, help=t(f"cli.codemod.help.{codemod_action}"))
        p_cm_action.add_argument("recipe", help=t("cli.codemod.opt.recipe"))
        p_cm_action.add_argument("project", nargs="?", default=".",
                                 help=t("cli.codemod.opt.project"))
        p_cm_action.add_argument("--file", required=True, metavar="FILE",
                                 help=t("cli.codemod.opt.file"))
        p_cm_action.add_argument("--symbol", default="", metavar="SYMBOL",
                                 help=t("cli.codemod.opt.symbol"))
        p_cm_action.add_argument(
            "--option", action="append", default=[], metavar="KEY=VALUE",
            help=t("cli.codemod.opt.option"))
        p_cm_action.add_argument("--root", default=None,
                                 help=t("cli.codemod.opt.root"))
        p_cm_action.add_argument("--config", metavar="FILE",
                                 help=t("cli.codemod.opt.config"))
        p_cm_action.add_argument("--profile", metavar="NAME",
                                 help=t("cli.codemod.opt.profile"))
        if codemod_action == "apply":
            p_cm_action.add_argument(
                "--allow-write", dest="allow_write", action="store_true",
                help=t("cli.codemod.opt.allow_write"))
        p_cm_action.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                                 default=argparse.SUPPRESS,
                                 help=t("cli.opt.lang"))

    p_eval = sub.add_parser("eval", help=t("cli.cmd.eval"))
    p_eval.add_argument("--task", action="append", default=[], metavar="ID",
                        help="run only this task id; repeatable")
    p_eval.add_argument("--effort", choices=("default", "off", "minimal", "low", "medium",
                                             "high", "max"), default=None)
    p_eval.add_argument("--out", metavar="FILE", help="write the JSON report here")
    p_eval.add_argument("--baseline", metavar="FILE",
                        help="A/B gate: compare this run's metrics with an "
                             "earlier eval --out report; exit nonzero on a "
                             "regression")
    from .. import tiers as _tiers
    p_eval.add_argument("--compaction-ab", action="store_true",
                        help="A/B gate: compare EoCC vs legacy compaction "
                             "metrics against --baseline across tier bands")
    p_eval.add_argument("--tier-band", choices=_tiers.BANDS + ("all",),
                        default="all",
                        help="tier band for --compaction-ab (default: all)")
    p_eval.add_argument("--max-token-growth", type=_finite_fraction, default=0.20,
                        metavar="FRAC",
                        help="allow this much token growth vs baseline "
                             "(default 0.20)")
    p_eval.add_argument("--max-time-growth", type=_finite_fraction, default=0.50,
                        metavar="FRAC",
                        help="allow this much wall-time growth vs baseline "
                             "(default 0.50)")
    p_eval.add_argument("--repeats", type=int, default=1, metavar="N",
                        help="run the whole task set N times, each repeat with "
                             "its own sampler.seed, and report per-task pass "
                             "counts and mean ± spread (default 1)")
    p_eval.add_argument("--seed", type=int, default=None, metavar="S",
                        help="base sampler.seed: repeat i uses S+i (default: "
                             "your sampler seed, else 0, when --repeats > 1; "
                             "unset for a single run)")
    p_eval.add_argument("--scorecard", metavar="FILE",
                        help="also write a schema-v2 scorecard for `bench "
                             "compare`; needs --seed or --repeats > 1 and the "
                             "full task set (no --task)")
    p_eval.add_argument("--list", action="store_true", help="list tasks and exit")
    for flag in ("--url", "--model", "--config", "--profile"):
        p_eval.add_argument(flag)
    p_eval.add_argument("--root", default=None)
    _add_execution_mode(p_eval)
    p_eval.add_argument("paths", nargs="*", default=["."], help=argparse.SUPPRESS)

    p_bench = sub.add_parser("bench", help=t("cli.cmd.bench"))
    p_bench.add_argument(
        "benchmark", nargs="?", default="",
        help="benchmark id to run, or 'all' to run all six sequentially "
             "(default: all)")
    p_bench.add_argument("bench_args", nargs="*", default=[],
                         help=argparse.SUPPRESS)
    p_bench.add_argument("--max-prompt-growth", type=_finite_fraction, default=0.0,
                         metavar="FRAC",
                         help="bench compare: allowed mean prompt-token growth "
                              "(default 0: none)")
    p_bench.add_argument("--max-time-growth", type=_finite_fraction, default=0.50,
                         metavar="FRAC",
                         help="bench compare: allowed mean seconds growth "
                              "(default 0.50)")
    p_bench.add_argument("--tolerance", type=_finite_fraction, default=1.0,
                         metavar="FLOAT",
                         help="bench compare: allowed pass/locate/first-apply "
                              "drop in task-equivalents (default 1.0); 0 "
                              "fails any drop")
    p_bench.add_argument("--list", action="store_true",
                         help="list the six benchmarks and exit")
    p_bench.add_argument("--recent", action="store_true",
                         help="list recent runs under the benchmarks root and "
                              "exit (no model server needed)")
    p_bench.add_argument("--dir", "--out-dir", dest="out_dir", default=None,
                         metavar="DIR",
                         help="base directory for benchmark project folders "
                              "(default: config benchmarks_dir, else a "
                              "benchmarks/ folder beside the project)")
    p_bench.add_argument("--json", action="store_true",
                         help="print structured JSON on stdout for CI "
                              "(progress stays on stderr)")
    p_bench.add_argument("--strict", action="store_true",
                         help="exit 1 unless every run's overall result is "
                              "PASS (model tests and holdout rubric both); "
                              "with bench compare: same as --tolerance 0")
    p_bench.add_argument("--model-timeout", type=int, default=180,
                         metavar="SEC",
                         help="timeout for the generated project's own tests "
                              "(default 180)")
    p_bench.add_argument("--holdout-timeout", type=int, default=180,
                         metavar="SEC",
                         help="timeout for the hidden holdout rubric "
                              "(default 180)")
    for flag in ("--url", "--model", "--config", "--profile"):
        p_bench.add_argument(flag)
    p_bench.add_argument("--root", default=None)
    # WP-5205: the stratified multi-language scorecard mode.
    p_bench.add_argument("--scorecard", action="store_true",
                         help=i18n.t("cli.bench.opt.scorecard"))
    p_bench.add_argument("--out", metavar="FILE", default=None,
                         help=i18n.t("cli.bench.opt.out"))
    p_bench.add_argument("--tiers", metavar="LIST", default="",
                         help=i18n.t("cli.bench.opt.tiers"))
    p_bench.add_argument("--languages", metavar="LIST", default="",
                         help=i18n.t("cli.bench.opt.languages"))
    p_bench.add_argument("--dry-run", dest="dry_run", action="store_true",
                         help=i18n.t("cli.bench.opt.dry_run"))
    # WP-7002: build, validate, redact and write an open leaderboard entry.
    p_bench.add_argument("--from-run", dest="from_run", metavar="FILE",
                         default=None,
                         help=i18n.t("cli.bench.opt.from_run"))
    p_bench.add_argument("--import-harness", dest="import_harness",
                         nargs=2, metavar=("NAME", "FILE"), default=None,
                         help=i18n.t("cli.bench.opt.import_harness"))
    p_bench.add_argument("--table", action="store_true",
                         help=i18n.t("cli.bench.opt.table"))
    p_bench.add_argument("--model-id", dest="model_id", metavar="ID",
                         default="",
                         help=i18n.t("cli.bench.opt.model_id"))
    p_bench.add_argument("--quantization", metavar="NAME", default="",
                         help=i18n.t("cli.bench.opt.quantization"))
    p_bench.add_argument("--gpu-name", dest="gpu_name", metavar="NAME",
                         default="",
                         help=i18n.t("cli.bench.opt.gpu_name"))
    p_bench.add_argument("--vram-gb", dest="vram_gb", type=_finite_fraction,
                         default=0.0, metavar="GB",
                         help=i18n.t("cli.bench.opt.vram_gb"))
    p_bench.add_argument("--harness-version", dest="harness_version",
                         metavar="VERSION", default="",
                         help=i18n.t("cli.bench.opt.harness_version"))
    p_bench.add_argument("--benchmark-suite", dest="benchmark_suite",
                         metavar="NAME", default="",
                         help=i18n.t("cli.bench.opt.benchmark_suite"))

    p_tune = sub.add_parser("tune", help=t("cli.cmd.tune"))
    p_tune.add_argument("project", nargs="?", default=None,
                        help=t("cli.tune.opt.project"))
    p_tune.add_argument("--from-traces", dest="from_traces",
                        action="store_true", help=t("cli.tune.opt.from_traces"))
    p_tune.add_argument("--optimize", action="store_true",
                        help=t("cli.tune.opt.optimize"))
    p_tune.add_argument("--apply", action="store_true",
                        help=t("cli.tune.opt.apply"))
    p_tune.add_argument("--tier", metavar="TIER", default="",
                        help=t("cli.tune.opt.tier"))
    p_tune.add_argument("--min-delta", dest="min_delta",
                        type=_finite_fraction, default=0.05, metavar="FLOAT",
                        help=t("cli.tune.opt.min_delta"))
    p_tune.add_argument("--json", action="store_true",
                        help=t("cli.tune.opt.json"))
    for flag in ("--url", "--model", "--config", "--profile"):
        p_tune.add_argument(flag)
    p_tune.add_argument("--root", default=None)

    p_scorecard = sub.add_parser("scorecard", help=t("cli.cmd.scorecard"))
    scorecard_sub = p_scorecard.add_subparsers(dest="action", required=True)
    p_sc_render = scorecard_sub.add_parser(
        "render", help=t("cli.scorecard.render"))
    p_sc_render.add_argument("file", metavar="FILE",
                             help=t("cli.scorecard.opt.file"))

    p_gui = sub.add_parser("gui", help=t("cli.cmd.gui"))
    p_gui.add_argument("project", nargs="?", default=None,
                       help="project folder to open at startup")
    p_gui.add_argument("--profile", metavar="NAME",
                       help="model profile for that project")
    p_gui.add_argument("--port", type=int, default=0)
    p_gui.add_argument("--no-open", dest="open_browser", action="store_false")
    p_gui.add_argument("--browser", dest="browser_only", action="store_true",
                       help="open the legacy browser GUI even when the "
                            "pywebview desktop shell is installed")
    p_gui.add_argument("--desktop", dest="desktop", action="store_true",
                       help="request the native pywebview desktop shell "
                            "(falls back to the browser GUI if unavailable)")
    p_gui.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                       default=argparse.SUPPRESS, help=t("cli.opt.lang"))

    p_image = sub.add_parser(
        "image", help=t("cli.cmd.image"))
    p_image.add_argument("prompt", help=t("cli.image.opt.prompt"))
    p_image.add_argument("--out", metavar="FILE", default=None,
                         help=t("cli.image.opt.out"))
    p_image.add_argument("--size", metavar="WxH", default="",
                         help=t("cli.image.opt.size"))
    p_image.add_argument("--steps", type=int, default=0, metavar="N",
                         help=t("cli.image.opt.steps"))
    p_image.add_argument("--cfg-scale", dest="cfg_scale", type=float,
                         default=None, metavar="F",
                         help=t("cli.image.opt.cfg_scale"))
    p_image.add_argument("--seed", type=int, default=None, metavar="N",
                         help=t("cli.image.opt.seed"))
    p_image.add_argument("--negative", metavar="TEXT", default="",
                         help=t("cli.image.opt.negative"))
    p_image.add_argument("--profile", metavar="NAME", default=None)
    p_image.add_argument("--root", metavar="DIR", default=None)
    p_image.add_argument("--config", metavar="FILE", default=None)
    p_image.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                         default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    p_image.add_argument("--json", action="store_true",
                         help=t("cli.image.opt.json"))

    p_update = sub.add_parser("update", help=t("cli.cmd.update"))
    p_update.add_argument("--run", action="store_true",
                          help="run the detected upgrade command (pipx/pip); "
                               "editable installs get git instructions")
    p_update.add_argument("--config",
                          help="config file to read check_for_updates from")
    p_update.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                          default=argparse.SUPPRESS, help=t("cli.opt.lang"))

    p_deps = sub.add_parser("deps", help=t("cli.cmd.deps"))
    p_deps.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                        default=argparse.SUPPRESS, help=t("cli.opt.lang"))
    p_deps.add_argument("action", nargs="?", default="status",
                        choices=("status", "install"),
                        help="status (default) or install")
    p_deps.add_argument("extra", nargs="?", default=None,
                        help="extra to install: vision, browser, keyring or "
                             "full")
    p_deps.add_argument("--json", action="store_true",
                        help="print status as JSON")
    p_deps.add_argument("--yes", dest="yes", action="store_true",
                        help="confirm the install without an interactive prompt")
    p_deps.add_argument("--dry-run", action="store_true",
                        help="print the install command without running it")
    p_deps.add_argument("--timeout", type=int, default=300, metavar="SECONDS",
                        help="wall-clock cap on the install (default 300)")
    p_deps.set_defaults(apply=False, review=False, no_review=True,
                        refine=False, plan=False, no_plan=True,
                        resume=False, jsonl=False, rpc=False)

    p_dataset = sub.add_parser("dataset", help=t("cli.cmd.dataset"))
    p_dataset.add_argument("sources", nargs="*", default=["."],
                           help="trajectory JSON files, trajectory directories, or project roots")
    p_dataset.add_argument("--out", required=True, metavar="DIR",
                           help="output directory for train.jsonl and val.jsonl")
    p_dataset.add_argument("--format", choices=("chatml", "sharegpt", "tool_calls"),
                           default="chatml", dest="dataset_format")
    p_dataset.add_argument("--include-unverified", action="store_true")
    p_dataset.add_argument("--edit-format", action="append", default=[])
    p_dataset.add_argument("--min-turns", type=int, default=2)
    p_dataset.add_argument("--max-tokens", type=int, default=0)
    p_dataset.add_argument("--val-ratio", type=float, default=0.1)
    p_dataset.add_argument("--seed", type=int, default=42)
    p_dataset.add_argument("--no-dedupe", action="store_true")
    p_dataset.add_argument("--json", action="store_true")

    p_train = sub.add_parser("train", help=t("cli.cmd.train"))
    p_train.add_argument("base_model", help="base model identifier")
    p_train.add_argument("--backend", choices=("unsloth", "mlx", "llama_factory", "axolotl"),
                         default=None)
    p_train.add_argument("--dataset-dir", required=True, metavar="DIR")
    p_train.add_argument("--output", required=True, metavar="DIR")
    p_train.add_argument("--qlora-r", type=int, default=16)
    p_train.add_argument("--max-seq-len", type=int, default=8192)
    p_train.add_argument("--license", dest="license_id", default="")
    p_train.add_argument("--yes", action="store_true")
    p_train.add_argument("--dry-run", action="store_true")
    p_train.add_argument("--timeout", type=int, default=14400)
    p_train.add_argument("--config", metavar="FILE")
    p_train.add_argument("--profile", metavar="NAME")
    p_train.add_argument("--root", default=None)
    p_train.add_argument("--json", action="store_true")

    p_distill = sub.add_parser("distill", help=t("cli.cmd.distill"))
    p_distill.add_argument("--teacher-profile", required=True)
    p_distill.add_argument("--task", action="append", required=True, metavar="TEXT")
    p_distill.add_argument("--max-cost", type=float, default=None, metavar="USD")
    p_distill.add_argument("--dry-run", action="store_true")
    p_distill.add_argument("--config", metavar="FILE")
    p_distill.add_argument("--profile", metavar="NAME")
    p_distill.add_argument("--root", default=None)
    p_distill.add_argument("--json", action="store_true")

    return ap


__all__ = ["_add_common", "_add_execution_mode", "_add_background_flags",
           "_add_allow_tool", "_add_channels_flag", "_finite_fraction",
           "_reject_nonfinite", "_normalize_package_alias", "build_parser"]

