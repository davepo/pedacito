"""Argument parser; importing this module stays dependency-light."""

from __future__ import annotations

import argparse
import sys

from .. import __version__, i18n
from ..command_aliases import ALIAS_PAIRS, normalize_cli_argv
from .specs import COMMAND_GROUPS, COMMAND_SPECS, _Marker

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
        if token in ("--safe-mode", "--attach-daemon", "--isolated",
                     "--protect-config") \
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


class _OptionalPositionalStore(argparse.Action):
    """Store an optional positional only when it was actually supplied.

    Some commands accept the same destination as both a positional and an
    option (e.g. ``remote grant DEVICE PRESET`` / ``--preset PRESET``). An
    omitted ``nargs='?'`` positional must not clobber a value already parsed
    from the option on newer Python argparse versions, and using a plain
    string sentinel as its default trips choice validation on Python 3.11.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        if values is None:
            return
        setattr(namespace, self.dest, values)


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


def _add_common(p, paths_nargs="+", dest="paths", include_no_think: bool = True):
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
                   help="apply a [profiles.NAME] block from your config "
                        "(NAME:level sets thinking level)")
    p.add_argument("--think", "--effort", dest="effort",
                   choices=("default", "off", "on", "low", "medium",
                            "high", "xhigh", "minimal", "max"), default=None,
                   help="thinking level: default, off, on, low, medium, high, "
                        "or xhigh (also accepts --effort / minimal / max; "
                        "clamped by max_thinking_level)")
    if include_no_think:
        p.add_argument("--no-think", dest="no_think", action="store_true",
                       default=argparse.SUPPRESS,
                       help="alias for --think off (sets disable_thinking)")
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
    p.add_argument("--critic", dest="critic", action="store_true",
                   default=argparse.SUPPRESS,
                   help="opt in to one bounded read-only Independent Critic "
                        "pass after a non-trivial task (off by default)")
    p.add_argument("--critic-profile", dest="critic_profile", metavar="NAME",
                   default=argparse.SUPPRESS,
                   help="optional [profiles.NAME] used for the critic pass")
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
    p.add_argument("--isolated", action="store_true",
                   default=argparse.SUPPRESS,
                   help="run a disposable OS-isolated instance with a fresh "
                        "owner-only home/settings path and denied boundary")
    p.add_argument("--protect-config", action="store_true",
                   default=argparse.SUPPRESS,
                   help="protect the instance configuration from agent, "
                        "helper and child-process writes/reads")
    p.add_argument("--lang", choices=i18n.SUPPORTED_LANGUAGES,
                   default=argparse.SUPPRESS,
                   help=i18n.t("cli.opt.lang"))


def _add_execution_mode(p):
    """--execution-mode: the task engine for this run (ask/auto/new/eval)."""
    p.add_argument("--execution-mode", dest="execution_mode",
                   choices=("two_phase", "interleaved", "auto", "direct",
                            "micro_step", "deep_refactor"),
                   default=None,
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


# --- Declarative spec builder (WP-8203b) ----------------------------------
# The subcommand surface lives in `specs.py` as pure data; the functions
# below materialise it. Shared flag groups keep their historical helper
# functions, looked up in module globals at build time so monkeypatching
# `parser._add_common` (and friends) still takes effect.
_GROUP_FUNCS = {
    "common": "_add_common",
    "execution_mode": "_add_execution_mode",
    "sandbox_mode": "_add_sandbox_mode",
    "background": "_add_background_flags",
    "channels": "_add_channels_flag",
    "allow_tool": "_add_allow_tool",
    "persona": "_add_persona",
}


def _resolve_spec_value(value, t, active_lang):
    """Materialise one spec placeholder at ``build_parser`` time.

    Localized help, lazy objects and parser-module references stay markers
    in the data so importing `specs` never pulls in heavy modules."""
    if not isinstance(value, _Marker):
        return value
    tag = value.tag
    if tag == "t":
        return t(value.args[0])
    if tag == "i18n":
        return i18n.t(value.args[0])
    if tag == "opt_text":
        return _opt_text(value.args[0], value.args[1], active_lang)
    if tag == "cih":
        return _ConfigInitHelp(value.args[0])
    if tag == "ref":
        return globals()[value.args[0]]
    if tag == "langs":
        return i18n.SUPPORTED_LANGUAGES
    if tag == "tiers":
        from .. import tiers as _tiers
        return _tiers.BANDS + ("all",)
    raise ValueError(f"unknown spec marker: {tag!r}")


def _add_spec_items(p, items, t, active_lang):
    """Add one command's arguments, groups and nested subparsers."""
    for item in items:
        kind = item[0]
        if kind == "arg":
            _, flags, kw = item
            p.add_argument(*flags,
                           **{k: _resolve_spec_value(v, t, active_lang)
                              for k, v in kw.items()})
        elif kind == "mutex":
            group = p.add_mutually_exclusive_group()
            for _, flags, kw in item[1]:
                group.add_argument(
                    *flags, **{k: _resolve_spec_value(v, t, active_lang)
                               for k, v in kw.items()})
        elif kind == "sub":
            _, sub_kw, children = item
            sub_kw = dict(sub_kw)
            shadow = bool(sub_kw.pop("shadow", False))
            sub = p.add_subparsers(
                **{k: _resolve_spec_value(v, t, active_lang)
                   for k, v in sub_kw.items()})
            built = {}
            for child in children:
                built[child["name"]] = _build_subcommand(
                    sub, child, t, active_lang)
            if shadow:
                # A shadow subparser is registered in `_actions` (so
                # `--help` and the declarative drift guard see it) but is
                # excluded from positional parsing. `parse_args` dispatches
                # `<command> <subcommand> ...` to it explicitly, so a normal
                # `pdc index .` keeps its historical positional behaviour.
                sub._pedacito_shadow = True
                shadows = getattr(p, "_pedacito_shadow_subs", None)
                if shadows is None:
                    shadows = {}
                    p._pedacito_shadow_subs = shadows
                shadows.update(built)
        else:
            group_kw = item[1] if len(item) > 1 else {}
            globals()[_GROUP_FUNCS[kind]](p, **group_kw)


# Root-level options that take no command and may precede it.
_ROOT_VALUE_OPTS = frozenset({"--lang"})
_ROOT_FLAGS = frozenset({"--safe-mode", "--attach-daemon", "--isolated",
                         "--protect-config"})
_HELP_FLAGS = frozenset({"-h", "--help", "--version"})
_CODEMOD_VALUE_OPTS = frozenset({
    "--file", "--symbol", "--option", "--root",
    "--config", "--profile", "--lang",
})
_CODEMOD_VALUE_EQ = tuple(opt + "=" for opt in _CODEMOD_VALUE_OPTS)


def _command_position(argv: list[str]) -> int:
    """Index of the first non-global token in `argv` (len when none)."""
    i = 0
    while i < len(argv):
        token = argv[i]
        if token in _ROOT_VALUE_OPTS:
            i += 2
            continue
        if token.startswith("--lang=") or token in _ROOT_FLAGS:
            i += 1
            continue
        break
    return i


def _reorder_codemod_argv(argv: list[str]) -> list[str]:
    """Place ``codemod preview|apply`` positionals ahead of known options.

    Python 3.11's argparse eagerly binds an optional positional
    (``project``, ``nargs="?"``) to its default before intermixed options
    (``--file``, ``--option``, ``--allow-write``), rejecting a trailing
    ``PROJECT`` path as an unrecognized argument. Moving known options after
    the positionals makes ``codemod preview|apply RECIPE --file F PROJECT``
    parse identically across Python 3.11–3.14.
    """
    pos = _command_position(argv)
    if pos >= len(argv) or argv[pos] != "codemod":
        return argv
    action_idx = pos + 1
    while action_idx < len(argv):
        tok = argv[action_idx]
        if tok == "--lang":
            action_idx += 2
            continue
        if tok.startswith("--lang="):
            action_idx += 1
            continue
        break
    if action_idx >= len(argv) or argv[action_idx] not in ("preview", "apply"):
        return argv
    tail = argv[action_idx + 1:]
    positionals: list[str] = []
    options: list[str] = []
    j = 0
    while j < len(tail):
        tok = tail[j]
        if tok == "--":
            options.extend(tail[j:])
            break
        if tok in _CODEMOD_VALUE_OPTS and j + 1 < len(tail):
            options.extend(tail[j:j + 2])
            j += 2
            continue
        if tok.startswith(_CODEMOD_VALUE_EQ) or tok.startswith("-"):
            options.append(tok)
            j += 1
            continue
        positionals.append(tok)
        j += 1
    return argv[:action_idx + 1] + positionals + options


def _default_subcommand() -> str:
    """`tui` when the user has a config, else the guided `setup` wizard."""
    try:
        from pathlib import Path
        from .. import config
        return "tui" if Path(config.USER_CONFIG).exists() else "setup"
    except Exception:
        return "setup"


class _GroupedHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Render `pdc --help` subcommands as titled sections (CLI-05)."""

    def _format_action(self, action):
        groups = getattr(action, "_pedacito_groups", None)
        if not (isinstance(action, argparse._SubParsersAction) and groups):
            return super()._format_action(action)
        by_name = {choice.dest: choice for choice in action._choices_actions}
        used: set[str] = set()
        out: list[str] = []
        for title, names in groups:
            members = [by_name[name] for name in names if name in by_name]
            if not members:
                continue
            out.append(f"\n{title}:\n")
            for choice in members:
                used.add(choice.dest)
                out.append(self._format_action(choice))
        rest = [choice for choice in action._choices_actions
                if choice.dest not in used]
        if rest:
            out.append("\nOther Commands:\n")
            out.extend(self._format_action(choice) for choice in rest)
        return "".join(out)


class _PedacitoArgumentParser(argparse.ArgumentParser):
    """Top-level parser with the daily-driver launch and shadow subcommands."""

    _pedacito_inject_default = False

    def _get_positional_actions(self):
        return [action for action in self._actions
                if not action.option_strings
                and not getattr(action, "_pedacito_shadow", False)]

    def _subparsers_action(self):
        for action in self._actions:
            if isinstance(action, argparse._SubParsersAction):
                return action
        return None

    def _subcommand_names(self) -> set[str]:
        sub = self._subparsers_action()
        return set(getattr(sub, "_name_parser_map", {}) or {})

    def _shadow_invocation(self, argv: list[str]):
        """Split `<command> <subcommand> ...` for a registered shadow parser."""
        pos = _command_position(argv)
        if pos + 1 >= len(argv):
            return None
        sub = self._subparsers_action()
        parser = getattr(sub, "_name_parser_map", {}).get(argv[pos])
        child = getattr(parser, "_pedacito_shadow_subs", None) or {}
        target = child.get(argv[pos + 1])
        if target is None:
            return None
        return argv[:pos + 1], target, argv[pos + 2:]

    def _detach_shadows(self):
        saved = [a for a in self._actions
                 if getattr(a, "_pedacito_shadow", False)]
        if saved:
            self._actions[:] = [a for a in self._actions
                                if not getattr(a, "_pedacito_shadow", False)]
            for group in self._action_groups:
                group._group_actions[:] = [
                    a for a in group._group_actions
                    if not getattr(a, "_pedacito_shadow", False)]
        return saved

    def _reattach_shadows(self, saved) -> None:
        if saved:
            self._actions.extend(saved)
            self._positionals._group_actions.extend(saved)

    def format_help(self):
        saved = self._detach_shadows()
        try:
            return super().format_help()
        finally:
            self._reattach_shadows(saved)

    def format_usage(self):
        saved = self._detach_shadows()
        try:
            return super().format_usage()
        finally:
            self._reattach_shadows(saved)

    def parse_args(self, args=None, namespace=None):
        argv = normalize_cli_argv(
            list(sys.argv[1:] if args is None else args))
        shadow = self._shadow_invocation(argv)
        if shadow is not None:
            head, child, tail = shadow
            # The head command keeps its own required positional (index needs
            # a target); a harmless "." satisfies it and the scope handler
            # ignores `paths`.
            parsed = super().parse_args(head + ["."], namespace)
            child_args = child.parse_args(tail)
            vars(parsed).update(vars(child_args))
            parsed.index_scope = True
            return parsed
        if (self._pedacito_inject_default
                and not any(token in _HELP_FLAGS for token in argv)):
            pos = _command_position(argv)
            names = self._subcommand_names()
            if pos >= len(argv):
                # Bare `pdc` (or globals only): launch tui/setup instead of
                # argparse's exit 2 + 85-command dump.
                argv = argv + [_default_subcommand()]
            elif argv[pos] not in names and not argv[pos].startswith("-"):
                pass                 # argparse reports the invalid choice
            else:
                argv = _reorder_codemod_argv(argv)
        parsed = super().parse_args(argv, namespace)
        if (getattr(parsed, "cmd", None) == "visual"
                and getattr(parsed, "visual_action", None) == "capture"
                and getattr(parsed, "selector_opt", None) is not None):
            parsed.selector = parsed.selector_opt
        return parsed


def _alias_help(parser, lang, command=None):
    """Show only aliases available at this command, without adding choices."""
    lines = []
    for surface, alias, target in ALIAS_PAIRS:
        if surface == "cli.option":
            if target not in parser._option_string_actions:
                continue
        elif surface in ("cli.command", "cli.nested"):
            if command and target.split()[0] != command:
                continue
        else:
            continue
        lines.append(f"{alias} = {target}")
    if not lines:
        return None
    title = "Alias en español" if lang == "es" else "Spanish aliases"
    if command:  # Subcommand formatters reflow the epilog as one paragraph.
        return title + ": " + "; ".join(lines)
    return title + ":\n  " + "\n  ".join(lines)


def _build_subcommand(sub, spec, t, active_lang):
    """Materialise one subcommand spec into an argparse subparser."""
    kw = {}
    for key in ("help", "description"):
        if key in spec:
            kw[key] = _resolve_spec_value(spec[key], t, active_lang)
    if "aliases" in spec:
        kw["aliases"] = spec["aliases"]
    p = sub.add_parser(spec["name"], **kw)
    p._pedacito_inject_default = False
    _add_spec_items(p, spec.get("args", []), t, active_lang)
    if "defaults" in spec:
        p.set_defaults(**spec["defaults"])
    return p


def build_parser(lang: str | None = None) -> argparse.ArgumentParser:
    """The full CLI parser, split out from dispatch so tests can enumerate
    the real subcommand set (the `how` index drift guard)."""
    active_lang = i18n.normalize_lang(
        lang if lang is not None else i18n.get_current_lang())
    i18n.set_current_lang(active_lang)
    t = lambda key, **kw: i18n.t(key, lang=active_lang, **kw)  # noqa: E731
    desc = t("cli.description") if active_lang == "es" else __doc__
    ap = _PedacitoArgumentParser(
        prog="pedacito", description=desc,
        formatter_class=_GroupedHelpFormatter)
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
    ap.add_argument("--isolated", action="store_true",
                    default=argparse.SUPPRESS,
                    help="run a disposable OS-isolated instance with a fresh "
                         "owner-only home/settings path, sanitized environment "
                         "and a default-denied boundary (fails closed if the "
                         "native backend is unavailable)")
    ap.add_argument("--protect-config", action="store_true",
                    default=argparse.SUPPRESS,
                    help="protect the active instance configuration from "
                         "agent tools, helpers, path aliases and child "
                         "processes; owner settings still persist")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND",
                            title="Commands")
    sub._pedacito_groups = COMMAND_GROUPS

    for spec in COMMAND_SPECS:
        parser = _build_subcommand(sub, spec, t, active_lang)
        parser.epilog = _alias_help(parser, active_lang, spec["name"])

    ap.epilog = _alias_help(ap, active_lang)
    ap._pedacito_inject_default = True
    return ap


__all__ = ["_add_common", "_add_execution_mode", "_add_background_flags",
           "_add_allow_tool", "_add_channels_flag", "_finite_fraction",
           "_reject_nonfinite", "_normalize_package_alias", "build_parser"]

