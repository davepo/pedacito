"""Canonical command alias map and boundary resolvers (WP-9507).

The Spanish aliases are intentionally independent of the selected interface
language: English commands keep working in every locale and Spanish aliases
work beside them. ``ALIAS_MAP`` is the single source of truth used by the CLI
argument parser, early language detection, the TUI slash dispatcher, and the
help/completion surface.

Resolvers only rewrite the finite command/option positions they own. Prompts,
paths, option values, forwarded arguments after ``--`` and any other token are
returned byte-for-byte unchanged.
"""

from __future__ import annotations

from functools import lru_cache
from types import MappingProxyType
from typing import Any

__all__ = [
    "ALIAS_MAP",
    "ALIAS_PAIRS",
    "AmbiguousAliasError",
    "CLI_COMMAND_ALIASES",
    "CLI_NESTED_ALIASES",
    "CLI_OPTION_ALIASES",
    "TUI_COMMAND_ALIASES",
    "cli_option_alias",
    "extract_cli_lang",
    "normalize_cli_argv",
    "resolve_tui_command",
]


class AmbiguousAliasError(ValueError):
    """One alias resolves to more than one canonical target."""


# One authoritative table. Grouping keeps CLI commands/options distinct from
# TUI slash commands while the resolver and help/completion code share the
# same entries.
_ALIAS_GROUPS: dict[str, tuple[tuple[str, str], ...]] = {
    "cli.command": (
        ("iniciar", "init"),
        ("preguntar", "ask"),
        ("modelos", "models"),
        ("calibrar", "calibrate"),
    ),
    "cli.nested": (
        ("modelos buscar", "models scan"),
    ),
    "cli.option": (
        ("--ayuda", "--help"),
        ("--idioma", "--lang"),
    ),
    "tui.command": (
        ("/ayuda", "/help"),
        ("/modelos", "/models"),
        ("/idioma", "/lang"),
        ("/salir", "/quit"),
    ),
}


def _build_alias_map(
    groups: dict[str, tuple[tuple[str, str], ...]],
) -> MappingProxyType[str, MappingProxyType[str, str]]:
    built: dict[str, MappingProxyType[str, str]] = {}
    for surface, pairs in groups.items():
        surface_map: dict[str, str] = {}
        for alias, canonical in pairs:
            if not alias or not canonical:
                raise AmbiguousAliasError(
                    f"empty alias pair in {surface}: {alias!r} -> {canonical!r}")
            if alias == canonical:
                raise AmbiguousAliasError(
                    f"alias {alias!r} in {surface} points to itself")
            previous = surface_map.get(alias)
            if previous is not None and previous != canonical:
                raise AmbiguousAliasError(
                    f"ambiguous alias {alias!r} in {surface}: "
                    f"{previous!r} vs {canonical!r}")
            surface_map[alias] = canonical
        built[surface] = MappingProxyType(surface_map)
    return MappingProxyType(built)


ALIAS_MAP = _build_alias_map(_ALIAS_GROUPS)
ALIAS_PAIRS: tuple[tuple[str, str, str], ...] = tuple(
    (surface, alias, canonical)
    for surface, pairs in _ALIAS_GROUPS.items()
    for alias, canonical in pairs
)

CLI_COMMAND_ALIASES = ALIAS_MAP["cli.command"]
CLI_NESTED_ALIASES = ALIAS_MAP["cli.nested"]
CLI_OPTION_ALIASES = ALIAS_MAP["cli.option"]
TUI_COMMAND_ALIASES = ALIAS_MAP["tui.command"]


def _nested_rules() -> MappingProxyType[tuple[str, str], tuple[str, str]]:
    """Map ``(canonical command, alias action)`` to the canonical pair.

    The phrase ``modelos buscar -> models scan`` is scoped to the ``models``
    command, so ``buscar`` is never rewritten as a top-level command or inside
    an unrelated command's arguments.
    """
    rules: dict[tuple[str, str], tuple[str, str]] = {}
    for alias_phrase, canonical_phrase in CLI_NESTED_ALIASES.items():
        alias_parts = alias_phrase.split()
        canonical_parts = canonical_phrase.split()
        if len(alias_parts) != 2 or len(canonical_parts) != 2:
            raise AmbiguousAliasError(
                f"nested alias must name command and action: {alias_phrase!r}")
        alias_cmd, alias_action = alias_parts
        canonical_cmd, canonical_action = canonical_parts
        resolved_alias_cmd = CLI_COMMAND_ALIASES.get(alias_cmd, alias_cmd)
        if resolved_alias_cmd != canonical_cmd:
            raise AmbiguousAliasError(
                f"nested alias command {alias_cmd!r} does not resolve to "
                f"{canonical_cmd!r}")
        key = (canonical_cmd, alias_action)
        target = (canonical_cmd, canonical_action)
        previous = rules.get(key)
        if previous is not None and previous != target:
            raise AmbiguousAliasError(
                f"ambiguous nested alias {key!r}: {previous!r} vs {target!r}")
        rules[key] = target
    return MappingProxyType(rules)


NESTED_RULES = _nested_rules()


# Options that consume the next argv token as a value. Kept here so the
# boundary resolver can preserve alias-like values without importing the
# parser. Derived lazily from the declarative CLI specs plus the shared parser
# flag groups (which are not in COMMAND_SPECS).
_GROUP_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "common": frozenset({
        "--exclude", "--include", "--ext", "--url", "--model", "--root",
        "--config", "--profile", "--think", "--effort", "--steps",
        "--max-tokens-budget", "--role", "--replay", "--max-cost", "--image",
        "--lang",
    }),
    "execution_mode": frozenset({"--execution-mode"}),
    "sandbox_mode": frozenset({"--sandbox-mode"}),
    "background": frozenset({"--worktree-branch"}),
    "channels": frozenset({"--channels"}),
    "allow_tool": frozenset({"--allow-tool"}),
    "persona": frozenset({"--persona"}),
}
_FLAG_ACTIONS = frozenset({
    "store_true", "store_false", "store_const", "append_const", "count",
    "help", "version",
})


def _collect_value_options(
    items: list[Any],
    value_options: set[str],
    remainder_sentinel: Any,
) -> bool:
    has_remainder = False
    for item in items:
        if not isinstance(item, tuple) or not item:
            continue
        kind = item[0]
        if kind == "arg":
            flags, kw = item[1], item[2]
            action = kw.get("action", "store")
            nargs = kw.get("nargs")
            if nargs == remainder_sentinel:
                has_remainder = True
            # Positional arguments are never options; only option flags can
            # consume a following alias-like token.
            takes_value = (
                action not in _FLAG_ACTIONS
                and nargs != 0
                and str(flags[0]).startswith("-")
            )
            if takes_value:
                for flag in flags:
                    if str(flag).startswith("-"):
                        value_options.add(str(flag))
        elif kind == "mutex":
            for child in item[1]:
                if _collect_value_options(
                        [child], value_options, remainder_sentinel):
                    has_remainder = True
        elif kind == "sub":
            for child in item[2]:
                if _collect_value_options(
                        child.get("args", []), value_options,
                        remainder_sentinel):
                    has_remainder = True
        elif isinstance(kind, str) and kind in _GROUP_VALUE_OPTIONS:
            value_options.update(_GROUP_VALUE_OPTIONS[kind])
    return has_remainder


@lru_cache(maxsize=1)
def _cli_schema() -> MappingProxyType[str, Any]:
    from .cli import specs as cli_specs

    all_values: set[str] = {"--lang"}
    command_values: dict[str, frozenset[str]] = {}
    remainder_commands: set[str] = set()
    for spec in cli_specs.COMMAND_SPECS:
        values: set[str] = set()
        has_remainder = _collect_value_options(
            list(spec.get("args", [])), values, cli_specs.REMAINDER)
        for name in (spec.get("name"), *spec.get("aliases", ())):
            if name:
                command_values[str(name)] = frozenset(values)
        all_values.update(values)
        if has_remainder:
            remainder_commands.add(str(spec.get("name")))
            for alias in spec.get("aliases", ()):
                remainder_commands.add(str(alias))
    return MappingProxyType({
        "all_value_options": frozenset(all_values),
        "command_value_options": MappingProxyType(command_values),
        "remainder_commands": frozenset(remainder_commands),
    })


def cli_option_alias(token: str) -> str:
    """Return the canonical spelling of one CLI option token.

    Handles ``--ayuda`` -> ``--help``, ``--idioma`` -> ``--lang`` and the
    ``--idioma=VALUE`` form. Anything else is returned unchanged.
    """
    if not isinstance(token, str):
        return token
    direct = CLI_OPTION_ALIASES.get(token)
    if direct is not None:
        return direct
    if token.startswith("--"):
        head, sep, value = token.partition("=")
        canonical = CLI_OPTION_ALIASES.get(head)
        if sep and canonical is not None:
            root_values = _cli_schema()["all_value_options"]
            if canonical in root_values:
                return f"{canonical}={value}"
    return token


def normalize_cli_argv(argv: list[str] | tuple[str, ...]) -> list[str]:
    """Rewrite only WP-9507 CLI alias positions in ``argv``.

    Rewrites the command-position alias, the first action positional after the
    canonical ``models`` command (``buscar`` -> ``scan``), and the option
    aliases ``--ayuda``/``--idioma``. Stops rewriting at ``--`` and after the
    first positional command for a ``REMAINDER`` command such as ``serve``.
    The input sequence is never mutated.
    """
    args = list(argv)
    out = list(args)
    schema = _cli_schema()
    all_value_options = schema["all_value_options"]
    command_value_options = schema["command_value_options"]
    remainder_commands = schema["remainder_commands"]
    value_options = frozenset({"--lang"})

    frozen = False
    expect_value = False
    command_seen = False
    resolved_command = ""
    pending_models_action = False
    pending_remainder_positional = False

    for index, original in enumerate(args):
        token = original
        if frozen:
            continue
        if token == "--":
            frozen = True
            pending_models_action = False
            continue
        if expect_value:
            expect_value = False
            continue
        if isinstance(token, str) and token.startswith("-") and token != "-":
            mapped = cli_option_alias(token)
            if mapped != token:
                out[index] = mapped
                if mapped == "--lang":
                    expect_value = True
                continue
            if token in value_options:
                expect_value = True
            continue
        if not command_seen:
            command_seen = True
            mapped = CLI_COMMAND_ALIASES.get(token, token)
            if mapped != token:
                out[index] = mapped
            resolved_command = mapped
            value_options = command_value_options.get(
                resolved_command, all_value_options)
            if resolved_command in remainder_commands:
                # The first following positional starts the forwarded command;
                # everything after it is preserved exactly like a `--` boundary.
                pending_remainder_positional = True
            elif resolved_command == "models":
                pending_models_action = True
            continue
        if pending_remainder_positional:
            pending_remainder_positional = False
            frozen = True
            continue
        if pending_models_action:
            pending_models_action = False
            key = (resolved_command, token)
            canonical = NESTED_RULES.get(key)
            if canonical is not None and canonical[1] != token:
                out[index] = canonical[1]
    return out


def extract_cli_lang(argv: list[str] | tuple[str, ...]) -> str | None:
    """Return the last explicit ``--lang``/``--idioma`` value before ``--``.

    Uses the same option-value and forwarded-command boundaries as
    :func:`normalize_cli_argv`, so alias-like data in values or a ``serve``
    command is never mistaken for the language flag.
    """
    tokens = normalize_cli_argv(argv)
    schema = _cli_schema()
    all_value_options = schema["all_value_options"]
    command_value_options = schema["command_value_options"]
    remainder_commands = schema["remainder_commands"]
    value_options = frozenset({"--lang"})
    lang: str | None = None
    expect_value = False
    command_seen = False
    pending_remainder_positional = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            break
        if expect_value:
            expect_value = False
            index += 1
            continue
        if isinstance(token, str) and token.startswith("-") and token != "-":
            if token == "--lang" and index + 1 < len(tokens):
                lang = str(tokens[index + 1])
                expect_value = True
                index += 1
                continue
            if isinstance(token, str) and token.startswith("--lang="):
                lang = token.split("=", 1)[1]
                index += 1
                continue
            if token in value_options:
                expect_value = True
            index += 1
            continue
        if not command_seen:
            command_seen = True
            value_options = command_value_options.get(
                token, all_value_options)
            if token in remainder_commands:
                pending_remainder_positional = True
            index += 1
            continue
        if pending_remainder_positional:
            break
        index += 1
    return lang


def resolve_tui_command(token: str) -> str:
    """Canonical slash-command token for ``token`` (case-insensitive).

    Accepts ``/ayuda`` or ``ayuda`` and returns the canonical leading-slash
    spelling (``/help``). Unknown commands return their normalised slash form
    unchanged so the TUI's own unknown-command path can report them.
    """
    text = str(token or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    slash = lowered if lowered.startswith("/") else "/" + lowered
    return TUI_COMMAND_ALIASES.get(slash, slash)
