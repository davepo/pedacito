"""WP-8203b: declarative CLI specs + explicit handler registry.

Guards for the v0.8.2 refactor of `pedacito/cli/parser.py` and
`pedacito/cli/dispatch.py`:

- the specs cover every subcommand the parser accepts (nested commands and
  aliases included), and nothing extra;
- every command has an explicit handler registration; named handlers
  resolve through the synced runtime namespace, so the monkeypatch seams
  on `pedacito.cli` keep working;
- representative parses are identical to the pre-refactor golden capture
  (defaults, dests, aliases, set_defaults, flag-source recording);
- the help surface is unchanged (alias listing, embedded defaults,
  localization, the lazy `config --init` help);
- importing specs/registry/parser and building the parser stays
  dependency-light: no heavy optional imports, no `pedacito.config`.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from pedacito import i18n  # noqa: E402
from pedacito.cli import dispatch, registry  # noqa: E402
from pedacito.cli.parser import (  # noqa: E402
    _ConfigInitHelp, _normalize_package_alias, build_parser)
from pedacito.cli.specs import COMMAND_SPECS  # noqa: E402

# Full vars(namespace) captures taken with the ORIGINAL (pre-WP-8203b)
# parser; the declarative builder must reproduce them exactly.
GOLDEN_PARSES = [{'argv': ['index', '.'],
  'ns': {'attach_daemon': False,
         'auto_route': False,
         'cmd': 'index',
         'config': None,
         'creative': False,
         'effort': None,
         'exclude': [],
         'ext': [],
         'image': [],
         'include': [],
         'jsonl': False,
         'lang': None,
         'max_cost': None,
         'max_tokens_budget': None,
         'model': None,
         'no_auto_route': False,
         'no_gitignore': False,
         'no_refs': False,
         'no_summaries': False,
         'paths': ['.'],
         'profile': None,
         'record': False,
         'replay': None,
         'resummarise': False,
         'role': [],
         'root': None,
         'safe_mode': False,
         'steps': None,
         'strict': False,
         'strict_cost': False,
         'strict_replay': False,
         'url': None}},
 {'argv': ['ask', '.', '-t', 'add retries', '--apply', '--auto-route'],
  'ns': {'allow_tool': None,
         'allow_red': False,
         'apply': True,
         'attach_daemon': False,
         'auto_route': True,
         'auto_route_source': '--auto-route',
         'background': False,
         'channels': None,
         'cmd': 'ask',
         'config': None,
         'continue_': False,
         'creative': False,
         'effort': None,
         'exclude': [],
         'execution_mode': None,
         'ext': [],
         'image': [],
         'include': [],
         'json': False,
         'jsonl': False,
         'lang': None,
         'max_cost': None,
         'max_minutes': None,
         'max_tokens_budget': None,
         'model': None,
         'no_auto_route': False,
         'no_gitignore': False,
         'no_plan': False,
         'no_refs': False,
         'no_review': False,
         'no_worktree': False,
         'paths': ['.'],
         'persona': None,
         'plan': False,
         'profile': None,
         'quiet': False,
         'record': False,
         'refine': False,
         'reindex': False,
         'replay': None,
         'review': False,
         'review_plan': False,
         'role': [],
         'root': None,
         'safe_mode': False,
         'sandbox_mode': None,
         'save_trajectory': False,
         'steps': None,
         'strict': False,
         'strict_cost': False,
         'strict_replay': False,
         'task': 'add retries',
         'task_file': None,
         'url': None,
         'verify_cmd': None,
         'verify_dom': False,
         'worktree_branch': None}},
 {'argv': ['new', 'proj', '--auto-delegate', '--complex'],
  'ns': {'apply': False,
         'attach_daemon': False,
         'auto_install': False,
         'auto_route': True,
         'auto_route_source': '--auto-delegate',
         'background': False,
         'cmd': 'new',
         'complex': True,
         'config': None,
         'creative': False,
         'design': False,
         'execution_mode': None,
         'force': False,
         'image': [],
         'keep_going': False,
         'lang': None,
         'max_minutes': None,
         'max_tasks': None,
         'model': None,
         'no_auto_route': False,
         'no_complex': False,
         'no_git': False,
         'no_review': False,
         'no_worktree': False,
         'plan_only': False,
         'profile': None,
         'project': 'proj',
         'refine': False,
         'repair': None,
         'review': False,
         'safe_mode': False,
         'spec': None,
         'task': None,
         'url': None,
         'verify': None,
         'worktree_branch': None}},
 {'argv': ['rpc'],
  'ns': {'apply': False,
         'attach_daemon': False,
         'auto_route': False,
         'cmd': 'rpc',
         'config': None,
         'creative': False,
         'describe': False,
         'effort': None,
         'events': 'on',
         'exclude': [],
         'ext': [],
         'image': [],
         'include': [],
         'jsonl': False,
         'lang': None,
         'max_cost': None,
         'max_tokens_budget': None,
         'model': None,
         'no_auto_route': False,
         'no_gitignore': False,
         'no_plan': False,
         'no_refs': False,
         'no_review': True,
         'paths': None,
         'permission_timeout': None,
         'plan': False,
         'profile': None,
         'record': False,
         'refine': False,
         'replay': None,
         'resume': False,
         'review': False,
         'role': [],
         'root': None,
         'rpc': True,
         'safe_mode': False,
         'steps': None,
         'strict': False,
         'strict_cost': False,
         'strict_replay': False,
         'url': None}},
 {'argv': ['acp'],
  'ns': {'apply': False,
         'attach_daemon': False,
         'auto_route': False,
         'cmd': 'acp',
         'config': None,
         'creative': False,
         'effort': None,
         'exclude': [],
         'execution_mode': None,
         'ext': [],
         'image': [],
         'include': [],
         'jsonl': False,
         'lang': None,
         'max_cost': None,
         'max_tokens_budget': None,
         'model': None,
         'no_auto_route': False,
         'no_gitignore': False,
         'no_plan': True,
         'no_refs': False,
         'no_review': True,
         'paths': None,
         'permission_timeout': None,
         'plan': False,
         'profile': None,
         'record': False,
         'refine': False,
         'replay': None,
         'resume': False,
         'review': False,
         'role': [],
         'root': None,
         'rpc': False,
         'safe_mode': False,
         'steps': None,
         'strict': False,
         'strict_cost': False,
         'strict_replay': False,
         'url': None}},
 {'argv': ['models', '--all'],
  'ns': {'action': 'show',
         'all': True,
         'api_key_env': None,
         'apply': False,
         'attach_daemon': False,
         'calibrate': None,
         'cmd': 'models',
         'config': None,
         'dry_run': False,
         'json': False,
         'keep_default': False,
         'lang': None,
         'loaded': False,
         'match': None,
         'model': None,
         'out': None,
         'pack_profile': [],
         'pack_target': '',
         'port': None,
         'profile': None,
         'provider': None,
         'root': None,
         'runtime': '',
         'safe_mode': False,
         'target': '',
         'url': [],
         'vram_gb': None,
         'yes': False}},
 {'argv': ['models', '--loaded'],
  'ns': {'action': 'show',
         'all': False,
         'api_key_env': None,
         'apply': False,
         'attach_daemon': False,
         'calibrate': None,
         'cmd': 'models',
         'config': None,
         'dry_run': False,
         'json': False,
         'keep_default': False,
         'lang': None,
         'loaded': True,
         'match': None,
         'model': None,
         'out': None,
         'pack_profile': [],
         'pack_target': '',
         'port': None,
         'profile': None,
         'provider': None,
         'root': None,
         'runtime': '',
         'safe_mode': False,
         'target': '',
         'url': [],
         'vram_gb': None,
         'yes': False}},
 {'argv': ['pkg', 'eval', 'somepkg'],
  'ns': {'action': 'eval',
         'attach_daemon': False,
         'cmd': 'pkg',
         'json': False,
         'lang': None,
         'offline': True,
         'root': None,
         'safe_mode': False,
         'target': 'somepkg',
         'tasks': []}},
 {'argv': ['pkg', 'eval', 'somepkg', '--live'],
  'ns': {'action': 'eval',
         'attach_daemon': False,
         'cmd': 'pkg',
         'json': False,
         'lang': None,
         'offline': False,
         'root': None,
         'safe_mode': False,
         'target': 'somepkg',
         'tasks': []}},
 {'argv': ['diag'],
  'ns': {'attach_daemon': False,
         'cmd': 'diag',
         'file': '',
         'lang': None,
         'path': None,
         'root': None,
         'safe_mode': False}},
 {'argv': ['package', 'list'],
  'ns': {'action': 'list',
         'attach_daemon': False,
         'cmd': 'pkg',
         'dry_run': False,
         'json': False,
         'lang': None,
         'root': None,
         'safe_mode': False,
         'scope': None}},
 {'argv': ['eval', '--tier-band', 'all', '--repeats', '3'],
  'ns': {'attach_daemon': False,
         'baseline': None,
         'cmd': 'eval',
         'compaction_ab': False,
         'config': None,
         'effort': None,
         'execution_mode': None,
         'lang': None,
         'list': False,
         'max_time_growth': 0.5,
         'max_token_growth': 0.2,
         'model': None,
         'out': None,
         'paths': ['.'],
         'profile': None,
         'repeats': 3,
         'root': None,
         'safe_mode': False,
         'scorecard': None,
         'seed': None,
         'task': [],
         'tier_band': 'all',
         'url': None}},
 {'argv': ['bench', '--vram-gb', '8.5'],
  'ns': {'allow_hosted': False,
         'attach_daemon': False,
         'bench_args': [],
         'benchmark': '',
         'benchmark_suite': '',
         'cmd': 'bench',
         'config': None,
         'dry_run': False,
         'export': None,
         'from_run': None,
         'gpu_name': '',
         'harness_version': '',
         'holdout_timeout': 180,
         'import_harness': None,
         'json': False,
         'lang': None,
         'languages': '',
         'list': False,
         'max_cost': None,
         'max_prompt_growth': 0.0,
         'max_time_growth': 0.5,
         'model': None,
         'model_id': '',
         'model_timeout': 180,
         'out': None,
         'out_dir': None,
         'profile': None,
         'quantization': '',
         'recent': False,
         'root': None,
         'safe_mode': False,
         'scorecard': False,
         'strict': False,
         'table': False,
         'tasks': None,
         'tiers': '',
         'tolerance': 1.0,
         'url': None,
         'vram_gb': 8.5}},
 {'argv': ['recover', 'resume', 'task1', '--apply'],
  'ns': {'apply': True,
         'attach_daemon': False,
         'cmd': 'recover',
         'lang': None,
         'project': '.',
         'recover_action': 'resume',
         'root': None,
         'safe_mode': False,
         'task_id': 'task1'}},
 {'argv': ['workflow', 'run', 'x'],
  'ns': {'apply': False,
         'attach_daemon': False,
         'cmd': 'workflow',
         'config': None,
         'json': False,
         'jsonl': False,
         'lang': None,
         'max_cost': None,
         'max_minutes': None,
         'no_plan': True,
         'no_review': True,
         'paths': None,
         'plan': False,
         'profile': None,
         'refine': False,
         'resume': False,
         'review': False,
         'root': None,
         'rpc': False,
         'safe_mode': False,
         'target': 'x',
         'workflow_action': 'run'}},
 {'argv': ['sessions'],
  'ns': {'action': 'list',
         'allow_secrets': False,
         'apply': False,
         'archive_days': None,
         'archived': False,
         'attach_daemon': False,
         'branch': '',
         'cmd': 'sessions',
         'delete_after': False,
         'dry_run': False,
         'force': False,
         'folder': None,
         'from_pr': '',
         'group_by': '',
         'ids': None,
         'json': False,
         'jsonl': False,
         'keep_branch': False,
         'lang': None,
         'limit': 20,
         'model': '',
         'no_plan': True,
         'no_review': True,
         'pinned': False,
         'plan': False,
         'project': None,
         'refine': False,
         'rest': [],
         'resume': False,
         'review': False,
         'rpc': False,
         'safe_mode': False,
         'scope': 'repo',
         'scratch_days': None,
         'search_query': '',
         'state_dir': None,
         'tag': '',
         'target': '',
         'target_branch': '',
         'tool_days': None,
         'value': ''}},
 {'argv': ['tui', '--no-apply'],
  'ns': {'apply': False,
         'attach_daemon': False,
         'auto_route': False,
         'cmd': 'tui',
         'config': None,
         'creative': False,
         'effort': None,
         'exclude': [],
         'ext': [],
         'headless': False,
         'height': None,
         'image': [],
         'include': [],
         'jsonl': False,
         'lang': None,
         'max_cost': None,
         'max_tokens_budget': None,
         'model': None,
         'no_auto_route': False,
         'no_gitignore': False,
         'no_refs': False,
         'no_think': False,
         'profile': None,
         'project': None,
         'record': False,
         'replay': None,
         'role': [],
         'root': None,
         'safe_mode': False,
         'sandbox_mode': None,
         'screen_reader': False,
         'steps': None,
         'strict': False,
         'strict_cost': False,
         'strict_replay': False,
         'task': '',
         'url': None,
         'width': None}},
 {'argv': ['serve', '--', 'npm', 'run', 'dev'],
  'ns': {'allow_remote': False,
         'attach_daemon': False,
         'cmd': 'serve',
         'command': ['--', 'npm', 'run', 'dev'],
         'config': None,
         'host': None,
         'insecure_lan_http': False,
         'lang': None,
         'name': '',
         'port': None,
         'profile': None,
         'remote_write': False,
         'root': None,
         'safe_mode': False,
         'tls_cert': None,
         'tls_key': None,
         'tls_self_signed': False,
         'wait': None}},
 {'argv': ['chat', '.', '--resume'],
  'ns': {'apply': False,
         'attach_daemon': False,
         'auto_route': False,
         'cmd': 'chat',
         'config': None,
         'creative': False,
         'effort': None,
         'exclude': [],
         'ext': [],
         'image': [],
         'include': [],
         'jsonl': False,
         'lang': None,
         'max_cost': None,
         'max_tokens_budget': None,
         'model': None,
         'no_auto_route': False,
         'no_gitignore': False,
         'no_refs': False,
         'no_review': False,
         'paths': ['.'],
         'persona': None,
         'profile': None,
         'record': False,
         'replay': None,
         'resume': 'latest',
         'review': False,
         'role': [],
         'root': None,
         'rpc': False,
         'safe_mode': False,
         'steps': None,
         'strict': False,
         'strict_cost': False,
         'strict_replay': False,
         'url': None}},
 {'argv': ['goal', '-c', 'tests pass'],
  'ns': {'attach_daemon': False,
         'auto_route': False,
         'cmd': 'goal',
         'condition': 'tests pass',
         'config': None,
         'creative': False,
         'effort': None,
         'exclude': [],
         'ext': [],
         'image': [],
         'include': [],
         'json': False,
         'jsonl': False,
         'lang': None,
         'max_cost': None,
         'max_iterations': None,
         'max_minutes': None,
         'max_tokens_budget': None,
         'model': None,
         'no_auto_route': False,
         'no_gitignore': False,
         'no_refs': False,
         'no_verifier': False,
         'paths': None,
         'profile': None,
         'record': False,
         'replay': None,
         'role': [],
         'root': None,
         'safe_mode': False,
         'sandbox_mode': None,
         'steps': None,
         'strict': False,
         'strict_cost': False,
         'strict_replay': False,
         'url': None,
         'verify': None}},
 {'argv': ['recipe', 'run', 'r1', '--var', 'k=v'],
  'ns': {'apply': False,
         'attach_daemon': False,
         'auto_route': False,
         'cmd': 'recipe',
         'config': None,
         'creative': False,
         'dry_run': False,
         'effort': None,
         'exclude': [],
         'ext': [],
         'image': [],
         'include': [],
         'json': False,
         'jsonl': False,
         'lang': None,
         'max_cost': None,
         'max_tokens_budget': None,
         'model': None,
         'name': 'r1',
         'no_auto_route': False,
         'no_gitignore': False,
         'no_plan': False,
         'no_refs': False,
         'paths': None,
         'plan': False,
         'profile': None,
         'recipe_action': 'run',
         'record': False,
         'replay': None,
         'role': [],
         'root': None,
         'safe_mode': False,
         'steps': None,
         'strict': False,
         'strict_cost': False,
         'strict_replay': False,
         'url': None,
         'var': ['k=v']}},
 {'argv': ['codemod', 'apply', 'r', '--file', 'f.py', '--allow-write'],
  'ns': {'allow_write': True,
         'attach_daemon': False,
         'cmd': 'codemod',
         'codemod_action': 'apply',
         'config': None,
         'file': 'f.py',
         'lang': None,
         'option': [],
         'profile': None,
         'project': '.',
         'recipe': 'r',
         'root': None,
         'safe_mode': False,
         'symbol': ''}}]

# Commands implemented by the shared warm-engine block in dispatch._main.
INLINE_ENGINE_COMMANDS = {
    "ask", "chat", "tui", "map", "files", "cost", "restore", "new", "index",
}
# Handlers that live in top-level pedacito modules dispatch imports lazily.
EXTERNAL_HANDLER_MODULES = {"how", "evalrun", "gui"}


def _walk_parsers(parser, prefix=""):
    """Yield (command path, parser) for every subparser, aliases included."""
    yield prefix, parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from _walk_parsers(child, f"{prefix} {name}".strip())


def _spec_paths():
    """Every command path the declarative specs describe (with aliases)."""
    paths = set()

    def walk(specs, prefix):
        for spec in specs:
            for name in [spec["name"], *spec.get("aliases", [])]:
                path = f"{prefix} {name}".strip()
                paths.add(path)
                for item in spec.get("args", []):
                    if item[0] == "sub":
                        walk(item[2], path)

    walk(COMMAND_SPECS, "")
    return paths


# --------------------------------------------------------------- coverage
def test_specs_cover_every_parser_subcommand_exactly():
    parser_paths = {path for path, _ in _walk_parsers(build_parser()) if path}
    assert parser_paths == _spec_paths()


def test_registry_covers_every_command_and_alias():
    top_level = set(build_parser()._actions[-1].choices)
    assert top_level <= set(registry.COMMAND_HANDLERS)
    # every registered command is a real parser command or a known alias
    known = {path.split()[0] for path in _spec_paths()} | {"doctor", "package"}
    assert set(registry.COMMAND_HANDLERS) <= known


def test_phase_sets_are_consistent_with_the_registry():
    for cmd in (*registry.EARLY_COMMANDS, *registry.GUARDED_EARLY_COMMANDS,
                *registry.LIGHT_COMMANDS):
        assert cmd in registry.COMMAND_HANDLERS
    assert registry.COMMAND_HANDLERS["models"][1] == "_cmd_models_show"
    assert set(registry.MODELS_ACTION_HANDLERS) == {
        "scan", "refresh", "pull", "serve", "pack", "show",
        "recommend", "update-catalog"}


def test_every_command_has_an_explicit_handler():
    dispatch._load_runtime()
    for cmd, (module, name) in registry.COMMAND_HANDLERS.items():
        if name is registry.INLINE:
            assert cmd in INLINE_ENGINE_COMMANDS, cmd
            continue
        if module in EXTERNAL_HANDLER_MODULES:
            from importlib import import_module
            mod = import_module(f"pedacito.{module}")
            assert callable(getattr(mod, name)), (cmd, module, name)
            continue
        # named CLI handlers resolve through the synced runtime namespace
        handler = dispatch._resolve_handler(cmd)
        assert callable(handler), cmd
        # the registry's module attribution is truthful
        from importlib import import_module
        mod = import_module(f"pedacito.cli.{module}")
        assert getattr(mod, name).__name__ == handler.__name__


def test_inline_engine_set_is_exact():
    inline = {cmd for cmd, (_m, name) in registry.COMMAND_HANDLERS.items()
              if name is registry.INLINE}
    assert inline == INLINE_ENGINE_COMMANDS


# ------------------------------------------------- golden parse equivalence
@pytest.mark.parametrize("case", GOLDEN_PARSES,
                         ids=lambda c: " ".join(c["argv"]))
def test_representative_parse_matches_golden(case):
    parser = build_parser(lang="en")
    args = parser.parse_args(_normalize_package_alias(list(case["argv"])))
    assert vars(args) == case["ns"]


def test_mutually_exclusive_groups_still_reject(capsys):
    parser = build_parser()
    for argv in (["models", "--all", "--loaded"],
                 ["profile", "--show", "--run"],
                 ["pkg", "eval", "x", "--offline", "--live"]):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(argv)
        assert exc.value.code == 2
    assert "not allowed with" in capsys.readouterr().err


def test_nonfinite_tolerances_still_rejected(capsys):
    parser = build_parser()
    for argv in (["eval", "--max-token-growth", "nan"],
                 ["eval", "--max-time-growth", "inf"],
                 ["bench", "--vram-gb", "-1"]):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(argv)
        assert exc.value.code == 2
    capsys.readouterr()


def test_version_flag_exits_zero(capsys):
    from pedacito import __version__
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"pedacito {__version__}"


# ------------------------------------------------------------- help surface
def test_root_help_lists_every_command_and_alias():
    text = build_parser().format_help()
    for name in {path.split()[0] for path in _spec_paths()}:
        assert name in text
    assert "diag" in text  # diagnose alias stays discoverable


def test_rpc_permission_timeout_help_embeds_default():
    parsers = dict(_walk_parsers(build_parser()))
    assert "(default 120.0)" in parsers["rpc"].format_help()
    assert "(default 120.0)" in parsers["acp"].format_help()


def test_config_init_help_stays_lazy():
    parsers = dict(_walk_parsers(build_parser()))
    init = next(a for a in parsers["config"]._actions
                if a.option_strings == ["--init"])
    assert isinstance(init.help, _ConfigInitHelp)
    rendered = init.help % {}  # rendering is what imports pedacito.config
    assert rendered.startswith("write a starter config to ")


def test_localized_help_still_switches_language():
    before = i18n.get_current_lang()
    try:
        en = build_parser(lang="en").format_help()
        es = build_parser(lang="es").format_help()
        assert en != es
        assert "usage:" in es  # argparse skeleton stays stable
    finally:
        i18n.set_current_lang(before)


# ------------------------------------------------------- monkeypatch seams
def test_light_dispatch_uses_monkeypatched_handler(monkeypatch):
    import pedacito.cli as cli
    dispatch._load_runtime()
    seen = []
    monkeypatch.setattr(cli, "_cmd_prune",
                        lambda args: seen.append(args.cmd) or 7)
    assert dispatch.main(["prune", "--dry-run"]) == 7
    assert seen == ["prune"]


def test_early_dispatch_uses_monkeypatched_handler(monkeypatch):
    import pedacito.cli as cli
    dispatch._load_runtime()
    monkeypatch.setattr(cli, "_cmd_recover", lambda args: 11)
    assert dispatch.main(["recover", "list"]) == 11


def test_models_subdispatch_uses_monkeypatched_handler(monkeypatch):
    import pedacito.cli as cli
    dispatch._load_runtime()
    monkeypatch.setattr(cli, "_cmd_models_scan", lambda args: 13)
    assert dispatch.main(["models", "scan"]) == 13
    # BUG-001: `models list` stays an alias of `show`
    # Restore an absent package attribute as absent. setattr would persist
    # the lazy __getattr__ wrapper and overwrite later module-local patches.
    with monkeypatch.context() as patch:
        patch.setitem(vars(cli), "_cmd_models_show", lambda args: 17)
        assert dispatch.main(["models", "list"]) == 17
    dispatch._sync_runtime_overrides()


def test_guarded_early_config_error_exits_2(monkeypatch, capsys):
    import pedacito.cli as cli
    dispatch._load_runtime()

    def boom(args):
        raise cli.ConfigError("bad config")

    monkeypatch.setattr(cli, "_cmd_workflow", boom)
    assert dispatch.main(["workflow", "list"]) == 2
    assert "bad config" in capsys.readouterr().err


def test_light_config_error_exits_2(monkeypatch, capsys):
    import pedacito.cli as cli
    dispatch._load_runtime()

    def boom(args):
        raise cli.ConfigError("broken toml")

    monkeypatch.setattr(cli, "_cmd_memory", boom)
    assert dispatch.main(["memory"]) == 2
    assert "broken toml" in capsys.readouterr().err


# ----------------------------------------------------------- lazy imports
@pytest.mark.parametrize("stmt", [
    "import pedacito.cli.specs",
    "import pedacito.cli.registry",
    "import pedacito.cli.parser",
    "from pedacito.cli.parser import build_parser; build_parser()",
])
def test_cold_import_and_build_stay_light(stmt):
    code = (
        "import sys\n"
        f"{stmt}\n"
        "forbidden = ['pedacito.config', 'pedacito.loop', 'pedacito.agent', "
        "'pedacito.llm', 'requests', 'tree_sitter', "
        "'tree_sitter_language_pack', 'playwright', 'PIL', 'keyring']\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "assert not loaded, loaded\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(REPO_ROOT),
                          capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
