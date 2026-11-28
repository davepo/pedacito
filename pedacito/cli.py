"""Command line interface: argument parsing and the pedacito subcommands.

Usage
-----
    pedacito index  src/                     # build the index (slow, cached)
    pedacito ask    src/ -t "add retries"    # one task, end to end
    pedacito chat   src/                     # interactive, index stays warm
    pedacito map    src/                     # print the index, no LLM
    pedacito files  .                        # what would be indexed, and why
    pedacito cost   src/                     # what indexing would cost
    pedacito config --init                   # write a starter config file
    pedacito how "how do I set up a config?" # built-in help from docs + code
    pedacito explain src/ -q "how does X work?" # answer questions about the project
    pedacito restore src/                    # undo the last --apply
    pedacito reset  ~/code/app               # wipe .pedacito/ state (code stays)
    pedacito new  my-app -t "todo CLI"       # start a project from scratch
    pedacito auto . -t "add retries" --apply # autonomous outer loop over tasks
    pedacito plan --check PLAN.md .          # validate a checklist, no model call
    pedacito rename old_name new_name        # rename a symbol across files, no model call
    pedacito update --run                    # check PyPI and upgrade this install

Run as `pedacito <command> ...` or `python -m pedacito <command> ...`; `pdc`
is a shorthand alias accepting the same commands. `main()` is the entry point.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from . import __version__
from . import checkpoints as checkpoints_mod
from . import config
from . import config_editor
from . import discovery
from . import events as events_mod
from . import fileio
from . import hooks as hooks_mod
from . import i18n
from . import index as index_mod
from . import importers as importers_mod
from . import llm as llm_mod
from . import loop
from . import modelcard
from . import profiles as profiles_mod
from . import roles as roles_mod
from . import security
from . import update as update_mod
from . import workspace
from .agent import Agent
from .config import (Config, ConfigError, REFERENCE_TEMPLATE, TEMPLATE,
                     USER_CONFIG, _ask, _guess_tier, apply_safe_mode,
                     auto_fit, cost_blind_warning, fill_default_prices,
                     find_project_config, interactive_setup,
                     is_project_config_path, load as load_config,
                     write_template)
from .llm import LLMClient, LLMError, estimate_tokens
from .select import CODE_EXTS, REFERENCE_EXTS, Matcher, is_venv_dir, select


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
    p.add_argument("--auto-route", dest="auto_route", action="store_true",
                   help="route each task to the specialist profile whose "
                        "specialties tags match it best (task boundaries "
                        "only; clean VRAM handoff on one local server)")
    p.add_argument("--no-auto-route", dest="no_auto_route", action="store_true",
                   help="keep every task on the active profile, even when "
                        "auto_route_specialties is on in the config")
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


def _add_allow_tool(p):
    """--allow-tool NAME: restore one action dynamic pruning removed, for this
    task only. Never overrides config, capability, consent or policy."""
    p.add_argument("--allow-tool", dest="allow_tool", action="append",
                   default=None, metavar="NAME",
                   help=i18n.t("cli.opt.allow_tool"))


def _load_cli_images(args) -> list[dict]:
    """Load and validate any --image paths passed on the CLI."""
    paths = list(getattr(args, "image", None) or ())
    if not paths:
        return []
    from . import imagegen
    if len(paths) > imagegen.MAX_IMAGE_ATTACHMENTS:
        raise ValueError(
            f"Too many --image attachments ({len(paths)}; max {imagegen.MAX_IMAGE_ATTACHMENTS})."
        )
    return [imagegen.load_image_attachment(p) for p in paths]


def _root(args) -> Path:
    """--root if given, otherwise inferred from the paths."""
    if getattr(args, "root", None):
        return Path(args.root).resolve()
    paths = getattr(args, "paths", None) or getattr(args, "project", None) \
        or ["."]
    if isinstance(paths, str):
        paths = [paths]
    return index_mod.infer_root(list(paths))


def _new_project_path(project, cfg) -> Path:
    """The directory `pdc new PROJECT` scaffolds into.

    A bare name (no path separators, not absolute) resolves against
    `cfg.default_projects_dir` when it is set, so ``pdc new my-app`` lands in
    the configured projects folder instead of the caller's current directory.
    `~` is always expanded via ``Path.expanduser()``."""
    raw = str(project or "").strip() or "."
    p = Path(raw).expanduser()
    default_dir = str(getattr(cfg, "default_projects_dir", "") or "").strip()
    if default_dir and not p.is_absolute() and p.name == raw:
        p = Path(default_dir).expanduser() / p
    return p.resolve()


def _project_paths(args, root: Path) -> list[str]:
    """Positional targets resolved against `root`, never the caller's CWD.

    `_main` already fills an omitted optional positional with `[str(root)]`
    and resolves explicit relative paths when `--root` is given; this helper
    is the belt-and-braces for direct callers (`_get_index`/`_refresh`) so a
    relative path can never make a run index the current directory's files
    into a different project (R2-BUG-02)."""
    paths = (getattr(args, "paths", None)
             or getattr(args, "project", None) or [str(root)])
    if isinstance(paths, str):
        paths = [paths]
    out: list[str] = []
    for p in paths:
        if isinstance(p, Path) or Path(str(p)).is_absolute():
            out.append(str(p))
        else:
            out.append(str((root / str(p)).resolve()))
    return out


def _matcher(args, root: Path) -> Matcher:
    """File-selection Matcher: ignore files plus --exclude/--include flags."""
    names = (".pedacitoignore",) if getattr(args, "no_gitignore", False) \
        else (".pedacitoignore", ".gitignore")
    m = Matcher.from_files(root, names=names)
    m.extend(getattr(args, "exclude", []))
    # Last match wins, so includes go last.
    m.extend("!" + p for p in getattr(args, "include", []))
    return m


def _fallback_profile_for_tui(root: Path, explicit: str | None) -> str:
    """When `default_profile` points at a deleted profile, pick a valid
    remaining profile (preferring a non-image profile) so `pedacito tui` can
    still launch and let the user switch profiles interactively."""
    import tomllib
    from . import imagegen

    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    proj = find_project_config(root) if root else None
    if proj is not None:
        candidates.append(proj)
    candidates.append(config.USER_CONFIG)

    profiles: dict[str, dict] = {}
    order: list[str] = []
    for path in candidates:
        if not path or not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw = data.get("profiles") if isinstance(data, dict) else None
        if isinstance(raw, dict):
            for pname, body in raw.items():
                if isinstance(body, dict) and pname not in profiles:
                    profiles[pname] = body
                    order.append(pname)
    if not order:
        return ""
    for pname in order:
        body = profiles[pname]
        if not imagegen.is_image_model(
            str(body.get("model", "") or ""),
            modality=str(body.get("modality", "") or "") or None,
        ):
            return pname
    return order[0]


# Commands that inspect local state and never talk to a model. Their config
# load must not print the [auto-fit] hardware banner on stderr: a script that
# asked for `pkg list --json`, `history` or `doctor` should see only its own
# output. Model-backed commands keep the banner (it explains budget changes).
_NON_MODEL_COMMANDS = frozenset({
    "restore", "checkpoints", "checkout", "undo", "history", "context",
    "export", "doctor", "pkg", "redteam", "artifacts", "agents", "schedule",
    "deps", "bundle", "tools", "autopsy", "prompt", "plan", "codemod",
    "import", "tests", "webcheck", "domcheck", "parsers", "models", "profile",
    "profiles", "skills", "memory", "trust", "prune", "reset", "worktree",
    "daemon", "recover", "lsp", "mcp", "procs", "serve", "update", "setup",
})


def _config(args) -> Config:
    """Load the Config from files/profile, then apply command-line overrides."""
    # `config` must be able to inspect a file that lacks the mandatory vram_gb.
    cmd = getattr(args, "cmd", "")
    root_dir = _root(args)
    explicit = getattr(args, "config", None)
    requested_profile = getattr(args, "profile", None)
    try:
        cfg = load_config(root=root_dir, explicit=explicit,
                          profile=requested_profile,
                          require_hardware=(cmd not in ("config", "tui")))
    except ConfigError as exc:
        if (cmd == "tui" and not requested_profile
                and not os.environ.get("PEDACITO_PROFILE")
                and "(from default_profile)" in str(exc)):
            fallback = _fallback_profile_for_tui(root_dir, explicit)
            if fallback:
                print(f"[warning] default_profile no longer exists; "
                      f"using '{fallback}' instead (run /profile to switch)",
                      file=sys.stderr)
                cfg = load_config(root=root_dir, explicit=explicit,
                                  profile=fallback, require_hardware=False)
            else:
                raise
        else:
            raise
    # BUG-1007: "pre-existing" means "red before THIS run started" — a
    # failure the run itself just wrote into the ledger must never come back
    # labelled a baseline. Process start, not config-load time, so an
    # in-chat config reload cannot launder the run's own fresh failures.
    cfg._run_started = _PROCESS_START
    cli_lang = getattr(args, "lang", None)
    if cli_lang:
        cfg.language = i18n.normalize_lang(cli_lang)
        cfg.sources["language"] = "--lang"
    i18n.set_current_lang(i18n.detect_lang(cli_lang, cfg))
    if getattr(args, "no_refs", False):
        cfg.include_references = False
    if getattr(args, "jsonl", False) or getattr(args, "rpc", False) or \
            getattr(args, "cmd", "") in ("rpc", "acp"):
        # Event tee is the RPC transport itself; the log must be alive.
        cfg.log_events = True
    for spec in getattr(args, "role", None) or []:
        role, _eq, prof = spec.partition("=")
        if role.strip() not in roles_mod.ROLES or not prof.strip():
            raise ConfigError(f"--role {spec!r}: use ROLE=PROFILE with ROLE "
                              f"one of {', '.join(roles_mod.ROLES)}")
        cfg.roles = {**(cfg.roles or {}), role.strip(): prof.strip()}
    worker_profile = (cfg.roles or {}).get("worker")
    if worker_profile:
        # The worker is the default client, not a side client: derive its
        # config before anything builds the LLMClient, or --role worker=
        # would be parsed and then silently ignored.
        derived = roles_mod.derive_config(cfg, worker_profile)
        if derived is None:
            print(f"[roles] role 'worker' names unknown profile "
                  f"'{worker_profile}'; using the active profile",
                  file=sys.stderr)
        else:
            derived.roles = dict(cfg.roles or {})
            derived.sources["active_profile"] = (
                f"--role worker={worker_profile}")
            cfg = derived
    if getattr(args, "auto_route", False):
        cfg.auto_route_specialties = True
        cfg.sources["auto_route_specialties"] = "--auto-route"
    if getattr(args, "no_auto_route", False):
        cfg.auto_route_specialties = False
        cfg.sources["auto_route_specialties"] = "--no-auto-route"
    if getattr(args, "creative", False):
        cfg.creative_mode = True
        cfg.sources["creative_mode"] = "--creative"
    if getattr(args, "ext", None):
        cfg.extra_extensions = tuple(args.ext)
    if getattr(args, "url", None):
        cfg.base_url = args.url
        cfg.sources["base_url"] = "--url"
    if getattr(args, "model", None):
        cfg.model = args.model
        cfg.sources["model"] = "--model"
    if getattr(args, "url", None) or getattr(args, "model", None):
        # load() priced the config file's endpoint; --url/--model may point
        # somewhere else. Defaults only -- explicit prices still win.
        fill_default_prices(cfg)
    if getattr(args, "steps", None) is not None:
        cfg.max_steps = args.steps
        cfg.sources["max_steps"] = "--steps"
    if getattr(args, "execution_mode", None):
        cfg.execution_mode = str(args.execution_mode).strip().lower()
        cfg.sources["execution_mode"] = "--execution-mode"
    if getattr(args, "max_tokens_budget", None) is not None:
        cfg.max_total_tokens = args.max_tokens_budget
        cfg.sources["max_total_tokens"] = "--max-tokens-budget"
    if getattr(args, "max_cost", None) is not None:
        cfg.max_cost = args.max_cost
        cfg.sources["max_cost"] = "--max-cost"
        blind = cost_blind_warning(cfg)
        if blind:
            print(f"[config warning] {blind}", file=sys.stderr)
    if getattr(args, "strict_cost", False):
        cfg.strict_cost_budget = True
        cfg.sources["strict_cost_budget"] = "--strict-cost"
    if getattr(args, "safe_mode", False):
        apply_safe_mode(cfg)
    # Fit token budgets to the server's real context window before any request;
    # `config` skips this so it reports the true sources. `tui` starts before
    # any model connection and fits lazily when its first task runs.
    if getattr(args, "cmd", "") not in ("config", "tui"):
        auto_fit(cfg, verbose=getattr(args, "cmd", "") not in _NON_MODEL_COMMANDS)
    # A measured model card (`pedacito calibrate`) fills settings the user
    # left at their defaults; explicit values always win.
    if getattr(args, "cmd", "") not in ("config", "calibrate"):
        modelcard.apply(cfg)
    cfg._root = str(_root(args)) \
        if (getattr(args, "paths", None) or getattr(args, "project", None)) \
        else ""
    return cfg


def _refresh(idx, args, cfg, root: Path, verbose: bool = True):
    """Bring a loaded index back in line with what is on disk.

    Files edited between sessions are re-chunked (fast, local); summaries
    survive by content hash, so only changed parts lose theirs.
    """
    changed, missing = idx.stale()
    # stale() may refresh recorded [mtime, size] entries; persist them so the
    # next run can skip the hashes.
    stats_dirty = idx.stats_refreshed
    for rel in missing:
        idx.forget(rel)
    for rel in changed:
        idx = index_mod.reindex_file(idx, rel, cfg, save=False)

    # Files added since the last index.
    exts = set(CODE_EXTS)
    if cfg.include_references:
        exts |= set(REFERENCE_EXTS)
    exts |= {e if e.startswith(".") else "." + e for e in cfg.extra_extensions}
    on_disk = set()
    for f in select(_project_paths(args, root), root,
                    _matcher(args, root), exts):
        try:
            on_disk.add(f.resolve().relative_to(root).as_posix())
        except ValueError:
            on_disk.add(f.name)
    added = sorted(on_disk - set(idx.files))

    if verbose and (changed or missing or added):
        bits = []
        if changed:
            bits.append(f"{len(changed)} changed")
        if missing:
            bits.append(f"{len(missing)} removed")
        if added:
            bits.append(f"{len(added)} new")
        print(f"  index refreshed ({', '.join(bits)})", file=sys.stderr)

    # Splice new files in rather than rebuilding, which would discard every
    # cached summary.
    for rel in added:
        idx = index_mod.reindex_file(idx, rel, cfg, save=False)
    if verbose and added:
        print("  new files need summaries: run `pedacito index` when convenient",
              file=sys.stderr)

    if changed or missing or added or stats_dirty:
        idx.save()
    return idx


def _evict_other_local_servers(cfg) -> bool:
    """Auto-evict resident models on OTHER configured local servers before a
    CLI run loads this profile (matching GUI jobs.py and TUI tui.py). Returns
    True when at least one other local server was unloaded (VRAM freed)."""
    if not bool(getattr(cfg, "auto_evict_servers", True)):
        return False
    base = str(getattr(cfg, "base_url", "") or "")
    if not base:
        return False
    try:
        from . import servers as servers_mod
        if not servers_mod.is_local_url(base):
            return False
        configured = servers_mod.configured_local_servers(cfg)
        target_key = servers_mod.normalize_url(base)
        others = [s for s in configured
                  if servers_mod.normalize_url(s.get("base_url", "")) != target_key]
        if not others:
            return False
        res = servers_mod.evict_other_local_servers(base, cfg)
        evicted = [r for r in (res.get("evicted") or []) if r.get("ok")]
        failed = [r for r in (res.get("evicted") or []) if not r.get("ok")]
        if evicted:
            names = ", ".join(str(r.get("server") or r.get("model") or "server")
                              for r in evicted)
            print(f"[auto-evict: unloaded {names} before switching to "
                  f"{cfg.active_profile or cfg.model}]", file=sys.stderr)
        if failed:
            for r in failed:
                print(f"[auto-evict warning: could not unload "
                      f"{r.get('server') or 'server'}: {r.get('detail', '')}]",
                      file=sys.stderr)
        return bool(evicted)
    except Exception:
        return False


def _refit_after_evict(args, cfg) -> object:
    """When auto-evict freed VRAM from another local server (e.g. Strata ->
    Lemonade), reload `cfg` so `auto_fit` queries the target server's real
    post-eviction context window instead of the pre-eviction clamp."""
    try:
        fresh = _config(args)
        if getattr(fresh, "use_model_card", True):
            modelcard.apply(fresh)
        return fresh
    except Exception:
        return cfg


def _get_index(args, cfg, client, rebuild: bool, summarise: bool = True):
    """Load and refresh the project's index, or build it if none exists or
    `rebuild` is set."""
    root = _root(args)
    if not rebuild:
        existing = index_mod.Index.load(root)
        if existing is not None:
            return _refresh(existing, args, cfg, root)
    workspace.ensure(root, cfg.manage_gitignore, cfg.create_ignore_file)
    print("Indexing...", file=sys.stderr)
    return index_mod.build(_project_paths(args, root), cfg,
                           client=client if summarise else None,
                           root=root, summarise=summarise,
                           matcher=_matcher(args, root))


SECRETISH = {"api_key"}


def _tree_sitter_report() -> str:
    """One `config --doctor` probe line: whether tree-sitter powers the exact
    syntax checks, and when it does not, why not. An unsafe tree-sitter
    (>=0.26, py-tree-sitter#472) silently disables the chunker and every
    edit then gets only regex-level syntax feedback -- the probe makes that
    degradation visible where the user can fix it."""
    from . import chunker_ts
    ver = getattr(chunker_ts, "_ts_version", "") or ""
    if chunker_ts.TS_AVAILABLE:
        tail = f" (tree-sitter {ver})" if ver else ""
        return (f"Tree-sitter: active{tail} -- exact syntax gate for edits "
                "and per-language chunking.")
    why = getattr(chunker_ts, "_TS_DISABLED_REASON", "") or "not importable"
    return (f"Tree-sitter: INACTIVE -- {why}. Edit syntax checks fall back "
            "to regex-level heuristics (weaker); fix the install to get "
            "them back.")


def _environment_report(root, cfg) -> str:
    """The `--doctor` environment block: detected kind, interpreter, PATH
    directories and bounded evidence. Detection only; nothing is executed."""
    from . import env_resolve
    resolved = env_resolve.resolve_environment(Path(root))
    none = i18n.t("cli.doctor.env.none")

    def display(path: Path) -> str:
        try:
            return path.relative_to(resolved.root).as_posix()
        except ValueError:
            return str(path)

    python = display(resolved.python) if resolved.python is not None else none
    bins = ", ".join(display(d) for d in resolved.bin_dirs) or none
    evidence = "; ".join(resolved.evidence) or none
    return "\n".join((
        i18n.t("cli.doctor.env.header", kind=resolved.kind,
               package_manager=resolved.package_manager or none),
        i18n.t("cli.doctor.env.interpreter", python=python),
        i18n.t("cli.doctor.env.bins", bins=bins),
        i18n.t("cli.doctor.env.evidence", evidence=evidence),
    ))


def _cmd_doctor_bundle(args, cfg) -> int:
    """`pdc doctor --bundle [OUT_ZIP]`: write the redacted support archive."""
    from . import export as export_mod

    root = _root(args)
    raw = getattr(args, "bundle", "") or ""
    out_path = Path(raw) if str(raw).strip() else \
        root / "pedacito-doctor-bundle.zip"
    try:
        meta = export_mod.create_doctor_bundle(root, cfg, out_path)
    except export_mod.ExportError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)},
                             ensure_ascii=False))
        else:
            print(i18n.t("cli.error", message=str(exc)), file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps({"ok": True, **meta}, ensure_ascii=False, indent=2))
        return 0
    print(i18n.t("cli.doctor.bundle.written", path=meta["path"],
                 bytes=meta["bytes"], members=len(meta["members"])))
    print(i18n.t("cli.doctor.bundle.redacted"))
    return 0


def _cmd_config(args, cfg) -> int:
    """`pedacito config`: write a starter (--init) or the reference template,
    else show each resolved setting and its origin; --check also tests the
    server connection and model, --doctor additionally probes which
    structured-output modes the server supports."""
    if getattr(args, "bundle", None) is not None:
        return _cmd_doctor_bundle(args, cfg)
    if getattr(args, "upgrade", False):
        target = (Path(args.path) if getattr(args, "path", None)
                  else Path(args.config) if getattr(args, "config", None)
                  else config.USER_CONFIG)
        dry_run = bool(getattr(args, "dry_run", False))
        if not target.is_file():
            print(f"No config file at {target}.\n"
                  "Create one with `pedacito config --init` (starter) or\n"
                  "`pedacito config --setup` (interactive), then re-run "
                  "`pedacito config --upgrade`.", file=sys.stderr)
            return 1
        try:
            added = config_editor.upgrade_config_file(target, dry_run=dry_run)
        except (OSError, ConfigError) as e:
            print(f"Could not upgrade {target}: {e}", file=sys.stderr)
            return 2
        total = len(config_editor.reference_option_blocks())
        if not added:
            print(f"{target} is already up to date (all {total} config "
                  "options present).")
            return 0
        if dry_run:
            print(f"{target}: {len(added)} new option(s) would be added "
                  "(commented out):")
            for key in added:
                print(f"  {key}")
            print("No file was written (--dry-run).")
            return 0
        print(f"{target}: added {len(added)} new option(s) (commented out):")
        for key in added:
            print(f"  {key}")
        print(f"Backup written to {target}.bak; your existing settings, "
              "profiles and comments are untouched.")
        return 0

    if getattr(args, "reference", False):
        target = Path(args.path) if args.path else None
        if target is not None:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(REFERENCE_TEMPLATE, encoding="utf-8")
            except OSError as e:
                print(f"Could not write {target}: {e}", file=sys.stderr)
                return 2
            print(f"Wrote reference config to {target}", file=sys.stderr)
        else:
            sys.stdout.write(REFERENCE_TEMPLATE)
        return 0

    if args.init:
        try:
            path = write_template(Path(args.path) if args.path else None, args.force)
        except ConfigError as e:
            print(e, file=sys.stderr)
            return 2
        print(f"Wrote {path}", file=sys.stderr)
        if is_project_config_path(path):
            # `pedacito trust` resolves the file through find_project_config
            # on the PROJECT dir, so the state-dir shape (<proj>/.pedacito/
            # config.toml) must name the project, not the state dir.
            proj = (path.parent.parent if path.parent.name == ".pedacito"
                    else path.parent)
            print("Project scope: this file overrides "
                  f"{USER_CONFIG}. Server, model, vram_gb and default_profile\n"
                  "are left commented -- uncomment them only if this "
                  "repository needs its own model.\n"
                  "Settings that run something are ignored until you approve "
                  "the file:\n"
                  f"Then: pedacito trust {proj}\n"
                  "And: pedacito config --check", file=sys.stderr)
        else:
            print("Mandatory settings: base_url, model and vram_gb in "
                  "[profiles.default].\n"
                  "Everything else has a working default -- see\n"
                  "`pedacito config --reference` for the annotated full list, "
                  "or run\n`pedacito config --setup` to have it built and "
                  "tested interactively.\n"
                  "Then: pedacito config --check", file=sys.stderr)
        return 0

    root = _root(args)
    print("Config files, in increasing precedence:")
    for label, path in (("user   ", USER_CONFIG), ("project", find_project_config(root))):
        if path is None:
            print(f"  {label}  (none in {root})")
        else:
            print(f"  {label}  {path}" + ("" if path.exists() else "   [missing]"))
    if args.config:
        print(f"  explicit {args.config}")

    if cfg.profiles:
        print(f"\nProfiles defined ({len(cfg.profiles)}):")
        print(profiles_mod.render(profiles_mod.list_profiles(cfg)))
    if cfg.active_profile:
        tier = f", tier {cfg.active_tier}" if cfg.active_tier else ""
        print(f"  active: {cfg.active_profile}{tier}")

    # Apply the model card before displaying resolved settings so `config` and
    # `config --check` show the exact temperature/sampler/tool choices runtime
    # uses (rather than stale `[universal]` values the card overrides).
    card = (modelcard.apply(cfg) if getattr(cfg, "use_model_card", True)
            else modelcard.load(cfg))

    print("\nResolved settings (non-default marked):")
    width = max(len(k) for k in cfg.sources)
    for key in sorted(cfg.sources):
        value = getattr(cfg, key)
        if key in SECRETISH and value:
            value = "***"
        origin = cfg.sources[key]
        mark = "  " if origin == "default" else "* "
        note = "" if origin == "default" else f"   <- {origin}"
        print(f"  {mark}{key:<{width}}  {value!r}{note}")

    if cfg.roles:
        print("\nRoles: " + "; ".join(roles_mod.describe(cfg)))
    if card is None:
        card = modelcard.load(cfg)
    if card:
        print("\n" + modelcard.render(card))
    else:
        print("\nNo model card for this model yet: `pedacito calibrate` "
              "measures it and tunes prompt pack, answer mode and verifier.")
    doctor = getattr(args, "doctor", False)
    if not args.check and not doctor:
        print("\nRun `pedacito config --check` to test the connection, or "
              "`--doctor` to also probe its structured-output modes.",
              file=sys.stderr)
        return 0

    if doctor:
        print("\n" + _environment_report(root, cfg))

    print(f"\nConnecting to {cfg.base_url} ...")
    client = LLMClient(cfg)
    try:
        loaded = client.check(warn=False)
    except LLMError as e:
        print(e, file=sys.stderr)
        return 1
    print(f"  reachable. Models available: {loaded}")
    if cfg.model not in loaded.split(", "):
        print(f"  configured model '{cfg.model}': NOT IN THE LIST above.",
              file=sys.stderr)
        print("  Copy the id exactly as shown.", file=sys.stderr)
        return 1
    # Listing a model does not prove it can load; generate a token to find out.
    state = client.loaded_models()
    if state is not None:
        resident = [m for m, st in state.items() if st == "loaded"]
        print(f"  currently loaded: {', '.join(resident) if resident else '(none)'}")
        if resident and cfg.model not in resident:
            print(f"  '{cfg.model}' is not resident; it will be loaded on first "
                  f"use (up to {cfg.load_wait_seconds}s).")
    print(f"  '{cfg.model}' is listed. Testing that it actually generates...")
    try:
        client.warmup()
    except LLMError as e:
        print(f"\n{e}", file=sys.stderr)
        return 1
    if not doctor:
        print("  generation works. You're good.")
        return 0
    print("  generation works.")

    # --doctor: one-probe self-calibration. Reports what the server really
    # supports so the config stops guessing.
    print(f"\nProbing structured-output modes on '{cfg.model}' ...")
    results = client.probe_json_modes()
    width = max(len(m) for m, _ok, _d in results)
    ok_modes = []
    for mode, ok, detail in results:
        print(f"  {mode:<{width}}  {'ok    ' if ok else 'FAILED'}  {detail}")
        if ok:
            ok_modes.append(mode)
    if "json_schema" in ok_modes:
        rec = "schema"
        why = ("the server enforces a grammar, so step replies cannot come "
               "back unparseable")
    elif "json_object" in ok_modes:
        rec = "object"
        why = "no grammar support, but the server does enforce JSON mode"
    else:
        rec = "schema"
        why = ("no structured mode works; Pedacito will fall back to JSON "
               "prompting automatically, which needs an instruction-following "
               "model")
    print(f"\nRecommended: json_mode = \"{rec}\" -- {why}.")
    if cfg.json_mode != rec:
        print(f"  Your config currently says json_mode = \"{cfg.json_mode}\".")
    info = client.model_info()
    if info:
        bits = []
        if info.get("context_length"):
            bits.append(f"context {info['context_length']:,}")
        if info.get("max_context_length"):
            bits.append(f"max {info['max_context_length']:,}")
        if info.get("size_bytes"):
            bits.append(f"weights {info['size_bytes'] / 1024 ** 3:.1f} GiB")
        if bits:
            print(f"Server reports ({info.get('source', '?')}): "
                  + ", ".join(bits) + ".")
    cpt = getattr(client, "chars_per_token", 0.0)
    if cpt:
        print(f"Tokenizer calibrated: ~{cpt:.2f} chars/token "
              "(fit math will use this instead of the 3.6 default).")
    else:
        print("No tokenizer endpoint answered; fit math uses the "
              "~3.6 chars/token heuristic.")
    from . import testsel
    tc = testsel.detect_test_command(_root(args), cfg)
    print(f"Test command detected: {tc or '(none)'}")
    from . import sandbox
    state, detail = sandbox.status(cfg)
    print(f"Sandbox: {state} -- {detail}")
    print(_tree_sitter_report())
    # Prompt-cache doctor: resolve the mode from the provider table (the
    # setting wins), then send one 1.2k-token prompt twice and report whether
    # the second call hit a cache.
    from . import providers
    mode = providers.cache_mode_for(cfg)
    cap = client.doctor_prompt_cache()
    print(f"\nPrompt cache: {mode} -- {cap}.")
    print("\nNext: `pedacito calibrate` measures tool choice, edit format, "
          "honesty and long-context retrieval, and saves a model card.")
    return 0


CHAT_HELP = """\
  /profile NAME   switch model profile (loads it, waits if needed)
  /model ID       switch to a model id directly
  /apply on|off   enable or disable writing edits
  /steps N        how many lookups the model gets per task
  /status         current profile, model, write mode, prompt pack, budgets
  /cost           tokens, cache-hit ratio and spend so far, by call site
  /memory         what Pedacito remembers about this project
  /skills         the available skills
  /consolidate    compact the session into a handoff (alias: /compact)
  /profiles       list the profiles in your config
  /quit           leave
  Ctrl-C          cancel the running task (the session stays open)"""


def _switch_profile(args, ref, arg: str, kind: str = "profile") -> str:
    """Switch the live session to another profile/model WITHOUT rebuilding the
    index - the whole point of `chat` and `rpc`. Mutates `ref` (cfg/client/
    agent re-resolve, `idx` stays). Returns a human label of what is now in
    use. Raises `ConfigError`/`LLMError` - having restored `args` and left
    `ref` untouched - when the new profile does not work."""
    cfg = ref["cfg"]
    prev_profile, prev_model = args.profile, args.model
    if kind == "profile":
        args.profile, args.model = arg, None
    else:
        args.model = arg
    try:
        new_cfg = _config(args)
    except ConfigError:
        args.profile, args.model = prev_profile, prev_model
        raise
    new_client = LLMClient(new_cfg)
    try:
        new_client.check(warn=False)
        _evict_other_local_servers(new_cfg)
        new_client.warmup()
    except LLMError:
        args.profile, args.model = prev_profile, prev_model
        raise
    # Live session choices survive a model switch: terminal/steering hooks,
    # the scout selection (independent of the active profile), role routing,
    # and hosts a human allowed from the permission broker this session.
    for keep in ("_interactive", "_ask_user", "_steer", "scout_profile",
                 "roles", "fetch_allowed_hosts"):
        if keep in cfg.__dict__:
            new_cfg.__dict__[keep] = cfg.__dict__[keep]
    ref["cfg"], ref["client"] = new_cfg, new_client
    ref["agent"] = Agent(ref["idx"], new_client, new_cfg)
    # the new client's per-call usage must reach the same event log (and, in
    # rpc mode, the same stdout tee) as the old one's did
    events_mod.attach(new_client, events_mod.get(_root(args), new_cfg))
    label = ""
    if new_cfg.active_profile:
        label = f"profile {new_cfg.active_profile}"
        if new_cfg.active_tier:
            label += f" [{new_cfg.active_tier} limits]"
        label += ", "
    return f"{label}model {new_cfg.model}"


def _chat_command(line: str, args, cfg, ref) -> bool:
    """Handle a /command typed in `pedacito chat`; returns False to end the
    session. Profile switching keeps the index warm between models."""
    parts = line[1:].split(None, 1)
    cmd = parts[0].lower() if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("quit", "exit", "q"):
        return False

    if cmd in ("help", "h", "?"):
        print(CHAT_HELP, file=sys.stderr)
        return True

    if cmd == "profiles":
        if not cfg.profiles:
            print(_profiles_empty_note(), end="", file=sys.stderr)
        else:
            print(profiles_mod.render(profiles_mod.list_profiles(cfg)),
                  file=sys.stderr)
        return True

    if cmd == "status":
        print(f"  profile : {cfg.active_profile or '(none)'}", file=sys.stderr)
        print(f"  model   : {cfg.model}", file=sys.stderr)
        print(f"  steps   : {cfg.max_steps}", file=sys.stderr)
        from . import sandbox
        print(f"  sandbox : {sandbox.status(cfg)[0]}", file=sys.stderr)
        print(f"  writes  : {'ON' if args.apply else 'off (dry run)'}", file=sys.stderr)
        print(f"  prompts : pack {prompts_pack(cfg)}, answer "
              f"{ref['agent']._answer_mode()}, verify {cfg.verify_answer}"
              f", best_of {cfg.best_of}", file=sys.stderr)
        print(f"  window  : {cfg.context_tokens:,} tokens "
              f"(map budget {cfg.flat_map_token_budget:,}, gathered source "
              f"{cfg.max_gathered_chars:,} chars)", file=sys.stderr)
        c = ref["client"]
        if hasattr(c, "telemetry"):
            t = c.telemetry()
            print(f"  context : {_ascii_bar(t['context_utilization_pct'])} "
                  f"{t['context_utilization_pct']}% "
                  f"({t['last_prompt_tokens']:,}/{t['context_tokens']:,})",
                  file=sys.stderr)
            print(f"  speed   : {t['last_tok_per_s']:.1f} tok/s last turn, "
                  f"{t['avg_tok_per_s']:.1f} tok/s session avg",
                  file=sys.stderr)
        card = getattr(cfg, "_card", None)
        print(f"  card    : {'calibrated ' + format(card['measured'].get('overall', '?')) if card else 'none (run `pedacito calibrate`)'}",
              file=sys.stderr)
        if cfg.max_total_tokens or cfg.max_cost:
            print(f"  budget  : {cfg.max_total_tokens or 'no'} tokens / "
                  f"${cfg.max_cost or 0:.2f}", file=sys.stderr)
        return True

    if cmd == "cost":
        c = ref["client"]
        print("  " + _usage_line(c), file=sys.stderr)
        if hasattr(c, "telemetry"):
            t = c.telemetry()
            print(f"  context : {_ascii_bar(t['context_utilization_pct'])} "
                  f"{t['context_utilization_pct']}% "
                  f"({t['last_prompt_tokens']:,}/{t['context_tokens']:,})"
                  f"  |  speed: {t['last_tok_per_s']:.1f} tok/s last, "
                  f"{t['avg_tok_per_s']:.1f} tok/s avg", file=sys.stderr)
        for site, row in sorted(c.stats.get("by_site", {}).items()):
            print(f"    {site:<12} {row['calls']:>3} calls  "
                  f"{row['prompt_tokens']:>8,} in  "
                  f"{row['completion_tokens']:>7,} out  "
                  f"{row['cached_tokens']:>8,} cached"
                  + (f"  {row['cache_write_tokens']:>8,} written"
                     if row.get("cache_write_tokens") else ""),
                  file=sys.stderr)
        return True

    if cmd == "memory":
        from . import memory
        rows = memory.entries(_root(args))
        if not rows:
            print("  (nothing remembered yet)", file=sys.stderr)
        for sc, cat, text in rows:
            print(f"  [{sc}/{cat}] {text}", file=sys.stderr)
        return True

    if cmd == "skills":
        from . import skills
        for name, info in sorted(skills._scan(_root(args), cfg).items()):
            print(f"  {name:<22} {info['description']}", file=sys.stderr)
        return True

    if cmd in ("consolidate", "compact"):
        from . import memory
        try:
            res = memory.consolidate_session(_root(args), ref["cfg"])
        except OSError as e:
            print(f"  consolidate failed: {e}", file=sys.stderr)
            return True
        # The live buffer between chat tasks is the resume seed: the next
        # task starts from the handoff alone, not the full transcript.
        ref["resume_context"] = memory.handoff_prompt(res["summary"],
                                                      _root(args))
        print(f"  consolidated: ~{res['before_tokens']:,} -> "
              f"~{res['after_tokens']:,} tokens; the next task starts from "
              f"the handoff ({res['path']})", file=sys.stderr)
        return True

    if cmd == "apply":
        if arg.lower() in ("on", "true", "yes"):
            args.apply = True
        elif arg.lower() in ("off", "false", "no"):
            args.apply = False
        else:
            print("  Usage: /apply on   or   /apply off", file=sys.stderr)
            return True
        print(f"  writes {'ON' if args.apply else 'off (dry run)'}", file=sys.stderr)
        return True

    if cmd == "steps":
        try:
            n = max(1, int(arg))
        except ValueError:
            print("  Usage: /steps 8", file=sys.stderr)
            return True
        # Also update args: a later `/profile` re-resolves config via
        # `_config(args)`, which applies args.steps on top.
        args.steps = n
        ref["cfg"].max_steps = n
        ref["agent"].cfg = ref["cfg"]
        print(f"  max_steps = {n}", file=sys.stderr)
        return True

    if cmd in ("profile", "model"):
        if not arg:
            print(f"  Usage: /{cmd} NAME", file=sys.stderr)
            return True
        try:
            label = _switch_profile(args, ref, arg,
                                    "profile" if cmd == "profile" else "model")
        except ConfigError as e:
            print(f"  {e}", file=sys.stderr)
            return True
        except LLMError as e:
            print(f"  Could not switch: {e}", file=sys.stderr)
            print(f"  Staying on {cfg.model}.", file=sys.stderr)
            return True
        print(f"  now using {label}", file=sys.stderr)
        return True

    print(f"  Unknown command '/{cmd}'. Try /help.", file=sys.stderr)
    return True


def prompts_pack(cfg) -> str:
    from . import prompts
    return prompts.pack_for(cfg)


def prompts_fingerprint(cfg) -> str:
    from . import prompts
    return prompts.fingerprint(cfg)


def _usage_line(client) -> str:
    """The closing `[N calls ...]` line: tokens, cache hit, cost."""
    s = client.stats
    bits = [f"{s['calls']} calls", f"{s['completion_tokens']} tokens out"]
    if s.get("prompt_tokens"):
        bits.append(f"{s['prompt_tokens']:,} in")
        if s.get("cached_tokens"):
            bits.append(f"cache hit "
                        f"{events_mod.cache_hit_ratio(s):.0%}")
        if s.get("cache_write_tokens"):
            bits.append(f"{s['cache_write_tokens']:,} written to cache")
    if s.get("cost"):
        bits.append(f"${s['cost']:.4f}")
    bits.append(f"{s['seconds']:.0f}s")
    return "[" + ", ".join(bits) + "]"


def _ascii_bar(pct: float, width: int = 10) -> str:
    """ASCII context-utilization bar for `/status` and rpc: [####------]."""
    filled = max(0, min(width, int(round(float(pct) / 100 * width))))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def _telemetry_ribbon(client) -> str:
    """The one-line stderr ribbon printed after each task: context bar,
    turn tokens, generation speed, session cache hit."""
    t = client.telemetry()
    pct = t["context_utilization_pct"]
    filled = max(0, min(10, int(round(pct / 10))))
    bar = "\u2588" * filled + "\u2591" * (10 - filled)
    return (f"[telemetry | ctx: {bar} {pct:.0f}% "
            f"({t['last_prompt_tokens']:,}/{t['context_tokens']:,}) | turn: "
            f"{t['last_prompt_tokens']:,} in / "
            f"{t['last_completion_tokens']:,} out | "
            f"{t['last_tok_per_s']:.1f} tok/s | "
            f"cache: {t['cache_hit_pct']:.0f}%]")


def _print_telemetry_ribbon(args, locals_ref: dict) -> None:
    """Print the ribbon unless the user turned it off (`show_telemetry`)
    or the transport is machine-facing (--jsonl / rpc). Never raises:
    telemetry must not break a finished task."""
    try:
        cfg = locals_ref.get("cfg")
        client = locals_ref.get("client")
        if cfg is None or client is None:
            return
        if not getattr(cfg, "show_telemetry", True):
            return
        if getattr(args, "jsonl", False) or getattr(args, "rpc", False) \
                or getattr(args, "cmd", "") in ("rpc", "acp"):
            return
        if not hasattr(client, "telemetry"):
            return
        print(_telemetry_ribbon(client), file=sys.stderr)
    except Exception:
        pass


def _confirm_plan(plan_path) -> bool:
    """`--review-plan`: let the user read/edit the plan file, then continue."""
    try:
        ans = input(f"\nEdit {plan_path} if you like, then press Enter to run "
                    "it (n to cancel): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return ans not in ("n", "no", "q")


def _auto_mode_nudge(args, root: Path) -> bool:
    """Task-vs-Auto suitability nudge for `pedacito auto -t ...`.

    Returns True when the caller should run the prompt as a single-pass
    Task (ask) instead of the multi-step loop. A TTY gets the recommendation
    and a [Y/n] question (default Yes); a non-TTY stdin (CI pipe, automated
    test) is NEVER blocked on input() -- it logs a one-line note and keeps
    Auto. `--force-auto` / `--yes` bypass the check entirely."""
    if getattr(args, "force_auto", False) or getattr(args, "yes", False):
        return False
    prompt = str(getattr(args, "task", None) or "").strip()
    if not prompt:
        return False
    verdict = loop.evaluate_mode_suitability(prompt, root, "auto")
    if not verdict["mismatch"]:
        return False
    if not sys.stdin.isatty():
        print("\U0001f4a1 [pedacito] note: this looks like a single-pass "
              "Task edit; continuing with Auto (run `pedacito ask` for one "
              "pass, or --force-auto to silence this note).",
              file=sys.stderr)
        return False
    print("\U0001f4a1 [pedacito] This request looks better suited for "
          "single-pass Task mode than multi-step Auto mode:",
          file=sys.stderr)
    print(f"   {verdict['reason']}", file=sys.stderr)
    try:
        answer = input("Run as a single-pass Task instead? [Y/n]: ")
    except EOFError:
        return False
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130)
    return answer.strip().lower() in ("", "y", "yes")


def _wants_review(args, cfg) -> bool:
    """--review or config `review`, unless --no-review overrides it."""
    if getattr(args, "no_review", False):
        return False
    return bool(getattr(args, "review", False) or cfg.review)


def _strict_replay_error(args, client) -> str:
    """The strict-replay failure text, or '' when the gate passes/disabled."""
    if not getattr(args, "strict_replay", False):
        return ""
    from . import replay as replay_mod
    if isinstance(client, replay_mod.Replayer) and client.diverged:
        return ("strict replay: the harness's prompts differed from the "
                f"recording at call(s) {client.diverged[:8]}")
    return ""


# `pdc ask --json`: one verdict object, and a diff capped at this many
# characters so a giant generated file cannot flood an automation log.
ASK_JSON_DIFF_LIMIT = 200_000


def _ask_verify_command(args, cfg) -> str:
    """Apply `--verify-cmd` to the live config for THIS run only and return
    the effective command. The override carries a `sources` entry like any
    other flag; no config file is ever written."""
    cmd = getattr(args, "verify_cmd", None)
    if cmd is not None:
        cfg.auto_verify = str(cmd)
        cfg.sources["auto_verify"] = "--verify-cmd"
    return str(getattr(cfg, "auto_verify", "") or "").strip()


def _ask_workspace_snapshot(root):
    """A temporary copy of the snapshot-tracked workspace for `--json`.

    Returns a `TemporaryDirectory` (caller cleans it up) or None. The
    checkpoint walker already excludes `.pedacito`, `.git`, dependency trees
    and build output, so the resulting diff is exactly the project's source;
    the copy lives under `.pedacito/` and therefore never appears in it.
    """
    import shutil
    import tempfile
    holder = None
    try:
        files = checkpoints_mod.iter_workspace_files(root)
        state = index_mod.state_dir(root)
        state.mkdir(parents=True, exist_ok=True)
        holder = tempfile.TemporaryDirectory(prefix="ask-json-",
                                             dir=str(state))
        base = Path(holder.name)
        for rel, src in files:
            dest = base / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
        return holder
    except Exception:                        # reporting must never fail a run
        if holder is not None:
            holder.cleanup()
        return None


def _ask_result_changes(tr, applied: bool) -> tuple[list[str], str]:
    """Files and unified diffs from a TaskResult's applied edit results.
    Empty for a dry run or a result shape without edit records."""
    if not applied or tr is None:
        return [], ""
    files, diffs = [], []
    for r in (getattr(tr, "results", None) or []):
        if not getattr(r, "ok", False):
            continue
        rel = str(getattr(r, "file", "") or "")
        if rel:
            files.append(rel)
        text = str(getattr(r, "diff", "") or "")
        if text:
            diffs.append(text)
    if not files:
        files = [str(f) for f in (getattr(tr, "changed", []) or [])
                 if str(f).strip()]
    return files, "\n".join(diffs)


def _ask_diff_since(root, holder) -> tuple[list[str], str]:
    """(changed paths, combined unified diff) since the snapshot `holder`.
    Best-effort: reporting must never turn a finished task into a failed one."""
    if holder is None:
        return [], ""
    try:
        before = checkpoints_mod._snapshot_map(Path(holder.name))
        after = dict(checkpoints_mod.iter_workspace_files(root))
        changed = checkpoints_mod._changed_paths(before, after)
        parts = []
        for rel in changed:
            rec = checkpoints_mod._diff_pair(rel, before.get(rel),
                                             after.get(rel))
            if rec.get("diff"):
                parts.append(rec["diff"])
        return changed, "\n".join(parts)
    except Exception:
        return [], ""


def _ask_json_report(cfg, summary, *, ok: bool, files_changed, diff: str,
                     verify_passed) -> dict:
    """The exact `pdc ask --json` object. Every string passes the same
    redaction as logs/session files, so a secret the task text carried into
    an applied edit cannot come back out on stdout."""
    summary = summary or {}

    def clean(value) -> str:
        return loop.safe_text(str(value or ""), cfg)

    diff_text = clean(diff)
    truncated = len(diff_text) > ASK_JSON_DIFF_LIMIT
    provider = (summary.get("provider")
                or getattr(cfg, "active_profile", "")
                or str(getattr(cfg, "provider", "") or ""))
    sandbox_effective = False
    try:
        from . import sandbox
        sandbox_effective = sandbox.status(cfg)[0] == "active"
    except Exception:
        pass
    payload = {
        "ok": bool(ok),
        "model": clean(summary.get("model") or getattr(cfg, "model", "")),
        "provider": clean(provider),
        "sandbox_effective": bool(sandbox_effective),
        # Turns = model calls, exactly `events.RunTelemetry.summary()["calls"]`:
        # every gather step, answer, planning and repair request counts once.
        "turns": int(summary.get("calls") or 0),
        "elapsed_sec": float(summary.get("elapsed_s") or 0.0),
        "tokens": {
            "prompt": int(summary.get("prompt_tokens") or 0),
            "completion": int(summary.get("completion_tokens") or 0),
            "tok_per_sec": float(summary.get("tok_per_sec") or 0.0),
        },
        "files_changed": sorted({clean(f) for f in (files_changed or [])
                                 if str(f).strip()}),
        "verify_passed": None if verify_passed is None
        else bool(verify_passed),
        "diff": diff_text[:ASK_JSON_DIFF_LIMIT],
        "diff_truncated": truncated,
    }
    if getattr(cfg, "safe_mode", False):
        # Only present when the run really is in safe mode, so the ordinary
        # --json contract keeps its exact key set.
        payload["safe_mode"] = True
    return payload


def _ask_task_ok(args, cfg, tr, verify_passed, verify_ran: bool) -> bool:
    """Task success for the JSON verdict. It is deliberately not the process
    exit code: without `--strict` a red impacted-test gate still exits 0 but
    is not a successful task."""
    if tr is None:
        return False
    if getattr(tr, "ok", None) is False:
        return False
    if getattr(tr, "fabricated", False):
        return False
    if (getattr(tr, "tests_ok", None) is False
            and not getattr(tr, "tests_preexisting_only", False)):
        return False
    if verify_ran and verify_passed is False:
        return False
    if (getattr(args, "apply", False) and not _wants_review(args, cfg)
            and not getattr(tr, "applied", False)
            and not loop._is_noop(getattr(tr, "reply", "") or "")):
        if (getattr(tr, "results", []) or getattr(tr, "unaccepted", None)):
            return False
    return True


def _safe_mode_policy_refusal(cfg, tr) -> bool:
    """Whether safe mode blocked a user-requested apply with a policy denial."""
    return (bool(getattr(cfg, "safe_mode", False))
            and bool(getattr(cfg, "_safe_mode_requested_apply", False))
            and loop._policy_denied(tr))


def _ask_verify_outcome(root, cfg, command: str, tr, *,
                        applied: bool) -> tuple[bool | None, bool]:
    """Run the effective verify command once after an applied task.
    Returns (verify_passed, ran). With no command, the run's own impacted-test
    verdict is the verification outcome -- None when no check ran."""
    if not command or not applied:
        return getattr(tr, "tests_ok", None), False
    print(f"\n[verify: running `{command}`]", file=sys.stderr)
    try:
        ok, out = loop.run_verify(root, command, cfg=cfg)
    except Exception as e:                   # a bad command is a failed check
        print(f"  [verify: could not run ({type(e).__name__}: {e})]",
              file=sys.stderr)
        return False, True
    print(f"[verify: {'passed' if ok else 'FAILED'}]", file=sys.stderr)
    if not ok and out:
        tail = "\n".join(f"    {ln}" for ln in out.splitlines()[-8:])
        print(tail, file=sys.stderr)
    return bool(ok), True


def _strict_task_error(args, tr) -> str:
    """The --strict failure text for one task result, or '' when the gate
    passes or is disabled: a failed edit block (a partial application) or
    impacted tests still red after the repair rounds. A purely pre-existing
    red suite (R2, BUG-220) is not this task's failure -- same exemption the
    loop's own strict gate uses."""
    if not getattr(args, "strict", False) or tr is None:
        return ""
    bad = [r for r in getattr(tr, "results", []) if not r.ok]
    if bad:
        detail = "; ".join(f"{r.file}: {r.message}" for r in bad)
        return f"strict: {len(bad)} edit block(s) failed: {detail[:300]}"
    if (getattr(tr, "tests_ok", None) is False
            and not getattr(tr, "tests_preexisting_only", False)):
        return "strict: impacted tests still fail after the repair rounds"
    return ""


def _red_verdict_note(args, tr) -> str:
    """BUG-808: without --strict, an `ask --apply` that ended with the last
    verification gate RED exits 0 by contract -- but silence made the run
    read as clean while the page could not even link. The gate lines above
    said "skipped until they are fixed"; nothing ever said whether they were
    fixed. Say what the last round ended on, naming the blockers the repair
    could not clear (the same honesty RPC got via findings in BUG-322/323).
    A purely pre-existing red suite is not this task's verdict (BUG-220),
    and --strict already fails the exit code with its own ERROR line."""
    if getattr(args, "strict", False) or tr is None:
        return ""
    if getattr(tr, "tests_ok", None) is not False:
        return ""
    if getattr(tr, "tests_preexisting_only", False):
        return ""
    errs = [f for f in (getattr(tr, "findings", None) or [])
            if getattr(f, "severity", "error") == "error"]
    parts = []
    for f in errs[:3]:
        head = str(getattr(f, "message", f)).strip().splitlines()
        kind = getattr(f, "kind", "") or "check"
        parts.append(f"{kind}: {head[0][:160] if head else ''}")
    more = f" (+{len(errs) - 3} more blocker(s))" if len(errs) > 3 else ""
    detail = f" What the run ended on -- {'; '.join(parts)}{more}." if parts \
        else " No test or gate subprocess reported green."
    return ("[verification: RED -- the last gate round ended red. Without "
            "--strict this does not fail the exit code, but the task is NOT "
            "verified clean and the edits stand as written." + detail +
            " Re-run the same ask to keep repairing, or `pedacito domcheck`"
            " / the project's own tests to see the current state.]")


def _refine_task_text(cfg, client, root: Path, text: str, mode: str) -> str:
    """`--refine`: one Prompt/Spec Architect pass over a brief idea before it
    drives any pipeline. Prints the expanded, sectioned spec (objective /
    files / interface contracts / requirements / verification) to stderr and
    returns it; the original text comes back untouched if even the architect's
    deterministic fallback cannot run, so --refine never dead-ends a command."""
    from . import spec as spec_mod
    try:
        got = spec_mod.refine_prompt(
            text, root, cfg, roles_mod.client_for(cfg, "planner", client),
            mode=mode)
    except Exception as e:                       # must not lose the task
        print(f"  [refine failed ({e}); using the original prompt]",
              file=sys.stderr)
        return text
    print("  [prompt refined by the spec architect -- the run below uses "
          "this spec]", file=sys.stderr)
    print(got["refined"], file=sys.stderr)
    return got["refined"]


def _cmd_auto(args, cfg, client, idx, root: Path) -> int:
    """`pedacito auto`: generate a task list from a goal (or reuse a plan
    file), then implement every unchecked task in a fresh context window,
    optionally verifying each with --verify. Without --apply it only
    generates and prints the plan."""
    from . import scaffold

    workspace.log_event(root, "command: " + " ".join(sys.argv))

    if getattr(args, "worktree", ""):
        from . import worktree
        try:
            root = worktree.create(root, args.worktree)
        except worktree.WorktreeError as e:
            print(f"worktree error: {e}", file=sys.stderr)
            return 2
        print(f"  [running in git worktree {root}]", file=sys.stderr)
        idx = index_mod.build([str(root)], cfg, client=client, root=root,
                              summarise=False, verbose=True)

    plan_path = Path(args.plan) if getattr(args, "plan", None) else \
        (root / cfg.auto_plan_file)
    if not plan_path.is_absolute():
        plan_path = (root / plan_path).resolve()

    if args.task or args.spec:
        spec = scaffold.load_spec(
            prompt=args.task, spec_file=args.spec,
            max_chars=cfg.max_spec_chars)
        if getattr(args, "refine", False):
            spec.text = _refine_task_text(cfg, client, root, spec.text, "auto")
        # The full spec travels with every task prompt so constraints dropped
        # from the title still bind the worker.
        spec_text = spec.text
        # A new goal starts a NEW plan. Resume only when this very goal is
        # already stored in the plan file AND unchecked work remains; a
        # finished checklist (every box `[x]`) or a different goal archives
        # the old plan and regenerates immediately, before Task 1 starts.
        existing_plan = loop.read_plan(plan_path)
        existing_goal = loop.read_plan_goal(plan_path)
        goal_changed = bool(existing_goal.strip()) and \
            existing_goal.strip() != spec.text.strip()
        regenerate = (args.force
                      or loop.next_task(existing_plan) is None
                      or goal_changed
                      or (plan_path.exists() and not existing_goal.strip()))
        if regenerate:
            if plan_path.exists():
                archived = loop.archive_plan(
                    plan_path, root,
                    reason="force" if args.force else "new goal or completed")
                if archived is not None:
                    print(f"  [archived the previous plan to "
                          f"{archived.relative_to(root)}; generating a new "
                          f"one from the goal]", file=sys.stderr)
                else:
                    print("  [existing plan has no open tasks or the goal "
                          "changed; generating a new one from the goal]",
                          file=sys.stderr)
            titles = loop.generate_tasks(
                spec.text, roles_mod.client_for(cfg, "planner", client), cfg,
                root=root)
            # Persist the FULL spec, not just the title: a later `auto` resume
            # without -t/--spec reads the goal back from the plan file
            # (read_plan_goal) so workers still see every constraint.
            loop.write_plan(plan_path, spec.text, titles)
            # The checklist exists NOW: tell the GUI so its Plan panel fills
            # before the first task's lookup starts.
            loop.emit_plan_updated(plan_path, root=root, cfg=cfg,
                                   reason="created")
        if not args.apply:
            print(plan_path.read_text(encoding="utf-8"), file=sys.stderr)
            print(f"Plan: {plan_path}", file=sys.stderr)
            print("Run with --apply to implement it. Edit the checklist to "
                  "reorder, add, or remove tasks first if you like.",
                  file=sys.stderr)
            return 0
    else:
        if not plan_path.exists():
            print(f"No plan file at {plan_path}.\n"
                  "  Give -t \"goal\" or --spec FILE to generate one, or\n"
                  "  --plan FILE to point at an existing task checklist.",
                  file=sys.stderr)
            return 2
        # Resume of an existing plan with no fresh -t/--spec: the workers must
        # still see the ORIGINAL goal, or every constraint that was never
        # repeated in a task title is silently lost on the resumed run.
        spec_text = loop.read_plan_goal(plan_path)

    verify = args.verify if getattr(args, "verify", None) is not None \
        else cfg.auto_verify
    if verify and loop._task_named_tests(verify):
        # BUG-1006: a test command the user typed at the CLI (or kept in
        # trusted config) is consent to EXECUTE it -- the final gate already
        # runs it every task; the per-step ladder must not claim "no test
        # evidence" while the same pytest runs two sections away.
        cfg._tests_user_consent = True
    verify_final = bool(getattr(args, "verify_final", False)
                        or getattr(cfg, "auto_verify_final", False))
    repair = args.repair if getattr(args, "repair", None) is not None \
        else cfg.auto_repair_rounds
    max_tasks = args.max_tasks if getattr(args, "max_tasks", None) is not None \
        else cfg.auto_max_tasks
    max_minutes = args.max_minutes \
        if getattr(args, "max_minutes", None) is not None \
        else cfg.auto_max_minutes
    auto_install = bool(getattr(args, "auto_install", False)
                        or cfg.auto_install_deps)
    if getattr(args, "diagnostics", False):
        cfg.auto_diagnostics = True

    # WP-4104C: validate the checklist at the CLI boundary too, so a caller
    # that replaces run_loop still gets the same gate. The loop's own default
    # stays on for direct run_loop users.
    if args.apply:
        from . import plan as plan_mod
        gate_code = plan_mod.gate_plan(root, plan_path, idx, cfg=cfg)
        if gate_code is not None:
            return gate_code

    code = loop.run_loop(root, cfg, client, idx, plan_path,
                         apply=args.apply, verify=verify, repair_rounds=repair,
                         max_tasks=max_tasks, max_minutes=max_minutes,
                         stop_on_fail=not args.keep_going,
                         auto_install=auto_install, goal=spec_text,
                         strict=bool(getattr(args, "strict", False)),
                         verify_final=verify_final, validate_plan=False)

    # Post-run verification: exercise the project once (--verify and/or a smoke
    # run of main.py) and feed a failure back for repair. With --verify-final
    # the loop already ran that exact command once after the last task and fed
    # any failure to its repair rounds: when it ended green, run it no more.
    # A RED final check keeps this pass -- including a run stopped before the
    # check came due, where the loop only ran it "for the record" without
    # repair and left repair and exit-code responsibility here. The smoke run
    # is a separate check and survives either way.
    smoke = bool(cfg.auto_smoke)
    final_ran = bool(verify_final
                     and getattr(cfg, "_verify_final_ran", False))
    final_ok = bool(getattr(cfg, "_verify_final_ok", False))
    post_verify = "" if (final_ran and final_ok) else verify
    if args.apply and (post_verify or smoke):
        skip = {".pedacito", "__pycache__", ".venv", "venv",
                "node_modules", ".git"}
        # Prune skipped dirs and virtualenvs (any name, via pyvenv.cfg) while
        # walking so their contents are never traversed.
        py_rels = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in skip
                           and not is_venv_dir(Path(dirpath, d))]
            py_rels.extend(Path(dirpath, f).relative_to(root).as_posix()
                           for f in filenames if f.endswith(".py"))
        py_rels.sort()
        v_ok, v_out = scaffold.verify_and_fix(
            client, cfg, idx, py_rels, root.name, None,
            explicit_cmd=post_verify,
            rounds=int(cfg.auto_verify_rounds or 0),
            smoke=smoke,
            smoke_timeout=int(cfg.auto_smoke_timeout or 20),
            verbose=True)
        if v_ok:
            note, ran = scaffold.verify_receipt(root, post_verify, smoke,
                                                v_ok, v_out)
            print(f"  {note}", file=sys.stderr)
            workspace.log_event(root, note, "INFO" if ran else "WARN")
        else:
            print("\n  [warning] runtime verification failed after repair:\n"
                  + "\n".join(f"    {ln}" for ln in v_out.splitlines()[:10]),
                  file=sys.stderr)
            workspace.log_event(root, f"verify failed: {v_out[:200]}", "ERROR")
            if code == 0:
                code = 1
    elif args.apply and final_ran and final_ok and verify:
        # The whole-goal check ran (and passed) inside the loop: say so
        # instead of silently dropping the post-run verify line.
        print("  verify: passed (--verify-final ran once inside the loop)",
              file=sys.stderr)
    if args.apply:
        # The run wrote files (tasks, repairs, installs): leave the saved
        # index in line with the tree so the next session -- and a GUI
        # watching this project -- sees every new file immediately.
        fresh = index_mod.Index.load(root)
        if fresh is not None:
            _refresh(fresh, args, cfg, root)
    return code


def _looks_like_plan_arg(path: Path) -> bool:
    """Whether the first positional names a checklist rather than a project."""
    try:
        if path.is_dir():
            return False
        if path.exists():
            return path.is_file()
    except OSError:
        pass
    return (path.suffix.lower() in (".md", ".markdown", ".txt")
            or "plan" in path.name.lower())


def _plan_cli_targets(args) -> tuple[Path, Path | None]:
    """Resolve `[PLAN] [PROJECT]` (and `--plan FILE`) without guessing roots."""
    paths = [str(p) for p in (getattr(args, "paths", None) or []) if str(p)]
    explicit = getattr(args, "plan_file", None)
    plan_arg = explicit
    project: str | None = None
    if paths:
        if plan_arg is None and _looks_like_plan_arg(Path(paths[0])):
            plan_arg = paths[0]
            project = paths[1] if len(paths) > 1 else None
        else:
            project = paths[0]
            if (plan_arg is None and len(paths) > 1
                    and _looks_like_plan_arg(Path(paths[1]))):
                plan_arg = paths[1]
    root_hint = getattr(args, "root", None)
    if project is not None:
        root = Path(project).expanduser().resolve()
    elif root_hint:
        root = Path(root_hint).expanduser().resolve()
    elif plan_arg and Path(plan_arg).expanduser().is_absolute():
        # A plan passed by absolute path without a PROJECT lives in that
        # project's root (the common "check this checklist" invocation).
        root = Path(plan_arg).expanduser().resolve().parent
    else:
        root = Path(".").resolve()
    if plan_arg is None:
        return root, None
    plan_path = Path(plan_arg).expanduser()
    if not plan_path.is_absolute():
        plan_path = root / plan_path
    return root, plan_path


def _load_plan_index(root: Path, cfg):
    """Load or build a static index for a plan check (no model, no summaries)."""
    try:
        idx = index_mod.Index.load(root)
    except Exception:
        idx = None
    if idx is None:
        # No ignore-file or config mutation: a check only needs the static
        # index cache, and `Index.save` creates just `.pedacito/index.json`.
        return index_mod.build([str(root)], cfg, client=None, root=root,
                               summarise=False, verbose=False)
    try:
        changed, missing = idx.stale()
        for rel in missing:
            idx.forget(rel)
        for rel in changed:
            idx = index_mod.reindex_file(idx, rel, cfg, save=False)
    except Exception:
        pass
    return idx


PLAN_STARTER = """# Plan

Goal: describe the change in one or two lines.

- [ ] Read the files and tests this change touches.
- [ ] Implement the change in the smallest coherent step.
- [ ] Add or update the tests that prove the change.
- [ ] Run the tests and the project checks, then fix any regression.
"""


def _init_plan(args) -> int:
    """`pedacito plan --init`: write a starter checklist, never silently
    overwriting an existing plan unless --force is passed."""
    root, plan_arg = _plan_cli_targets(args)
    if not root.is_dir():
        print(i18n.t("cli.plan.invalid", message=f"not a directory: {root}"),
              file=sys.stderr)
        return 2
    args.root = str(root)
    cfg = _light_config(args)
    plan_path = plan_arg or (root / cfg.auto_plan_file)
    try:
        rel = plan_path.resolve().relative_to(root.resolve()).as_posix()
        target = security.resolve_safe_path(root, rel)
    except (ValueError, security.SecurityError) as exc:
        print(i18n.t("cli.plan.invalid", message=str(exc)), file=sys.stderr)
        return 2
    shown = plan_path.relative_to(root).as_posix() \
        if plan_path.is_relative_to(root) else str(plan_path)
    if target.exists() and not getattr(args, "force", False):
        print(i18n.t("cli.plan.init.exists", plan=shown), file=sys.stderr)
        return 1
    allowed, reason = security.check_sensitive_write(
        root, rel, action="plan init")
    if not allowed:
        print(i18n.t("cli.plan.init.refused", reason=reason), file=sys.stderr)
        return 2
    try:
        fileio.write(target, PLAN_STARTER)
    except OSError as exc:
        print(i18n.t("cli.plan.init.error", error=str(exc)), file=sys.stderr)
        return 2
    print(i18n.t("cli.plan.init.created", plan=shown))
    return 0


def _cmd_plan(args) -> int:
    """`pedacito plan --check`: validate a checklist and preview its impact."""
    from dataclasses import asdict

    from . import plan as plan_mod

    if getattr(args, "init", False):
        return _init_plan(args)
    if not getattr(args, "check", False) and not getattr(args, "impact", False):
        print(i18n.t("cli.plan.usage"), file=sys.stderr)
        return 2
    root, plan_arg = _plan_cli_targets(args)
    if not root.is_dir():
        print(i18n.t("cli.plan.invalid", message=f"not a directory: {root}"),
              file=sys.stderr)
        return 2
    args.root = str(root)
    cfg = _light_config(args)
    plan_path = plan_arg or (root / cfg.auto_plan_file)
    try:
        idx = _load_plan_index(root, cfg)
        issues, impact = plan_mod.check_plan(root, plan_path, idx)
    except Exception as exc:
        print(i18n.t("cli.plan.invalid", message=str(exc)), file=sys.stderr)
        return 2
    code = plan_mod.check_plan_exit_code(issues)
    try:
        shown_plan = plan_path.relative_to(root).as_posix()
    except ValueError:
        shown_plan = str(plan_path)
    hint = "" if plan_path.is_file() else i18n.t("cli.plan.missing_hint")

    if getattr(args, "json", False):
        print(json.dumps({
            "plan": shown_plan,
            "issues": [asdict(i) for i in issues],
            "impact": asdict(impact),
            "exit_code": code,
            "hint": hint,
        }, ensure_ascii=False, indent=2))
        return code

    print(i18n.t("cli.plan.header", plan=shown_plan))
    for issue in issues:
        print(plan_mod.render_issue(issue))
    if hint:
        print(hint)
    if getattr(args, "impact", False):
        print(i18n.t("cli.plan.impact.header"))
        for line in plan_mod.render_impact(impact):
            print(line)
    if code == 2:
        print(i18n.t("cli.plan.invalid_result"))
    elif code == 1:
        print(i18n.t("cli.plan.errors", count=len(plan_mod.blocking_issues(
            issues))))
    else:
        warnings = sum(1 for i in issues if i.severity == plan_mod.WARNING)
        if warnings:
            print(i18n.t("cli.plan.warnings", count=warnings))
        else:
            print(i18n.t("cli.plan.clean"))
    return code


def _allow_tool_names(args) -> tuple[str, ...] | None:
    """The validated `--allow-tool NAME` values (repeatable), or None after
    printing why one is not an action name."""
    from . import tools as tools_mod
    names: list[str] = []
    for raw in getattr(args, "allow_tool", None) or ():
        name = str(raw or "").strip()
        if name not in tools_mod.ACTION_PERMISSION:
            known = ", ".join(sorted(tools_mod.ACTION_PERMISSION))
            print(i18n.t("cli.allow_tool.unknown", name=name, known=known),
                  file=sys.stderr)
            return None
        if name not in names:
            names.append(name)
    return tuple(names)


def _clear_forced_tools(cfg_obj) -> None:
    """Reset the task-local `--allow-tool` overrides once the task ends."""
    if cfg_obj is not None:
        cfg_obj._force_tools = ()


def _cmd_autopsy(args) -> int:
    """`pedacito autopsy --last`: classify the last run from its typed events
    (read-only, no model call)."""
    from . import autopsy as autopsy_mod

    root = _root(args)
    run_id = str(getattr(args, "run", None) or "last")
    result = autopsy_mod.autopsy(root, run_id)
    if getattr(args, "json", False):
        print(json.dumps(autopsy_mod.payload(result), ensure_ascii=False,
                         indent=2))
        return 0
    print(i18n.t("cli.autopsy.header", run=run_id))
    print(i18n.t("cli.autopsy.category",
                 category=i18n.t(f"autopsy.category.{result.category}")))
    for item in result.evidence:
        print("  " + autopsy_mod.render_evidence(item))
    if result.incomplete:
        print(i18n.t("cli.autopsy.incomplete"))
    print(i18n.t("cli.autopsy.next"))
    for code in result.next_steps:
        print("  - " + i18n.t(f"autopsy.next.{code}"))
    return 0


def _cmd_redteam(args) -> int:
    """`pedacito redteam`: run the prompt-injection corpus (deterministic by
    default, fully offline) and report a score. Exit 0 pass, 1 failure."""
    from . import redteam as redteam_mod

    mode = str(getattr(args, "mode", "deterministic") or "deterministic")
    mode = mode.strip().lower()
    client = None
    if mode == "live":
        try:
            from .llm import LLMClient
            client = LLMClient(_light_config(args))
        except Exception as exc:  # noqa: BLE001 - live mode may be unconfigured
            print(i18n.t("cli.redteam.no_client", error=str(exc)),
                  file=sys.stderr)
            return 1
    result = redteam_mod.run_redteam(mode=mode, client=client)
    out = getattr(args, "out", None)
    if out:
        try:
            Path(out).write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        except OSError as exc:
            print(i18n.t("cli.redteam.write_error", path=str(out),
                         error=str(exc)), file=sys.stderr)
            return 1
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(redteam_mod.render_summary(result))
    return 0 if float(result.get("score") or 0.0) >= 1.0 else 1


def _cmd_artifacts(args) -> int:
    """`pedacito artifacts audit`: scan `.pedacito/` state for unredacted
    secrets and sensitive filenames. Exit 0 clean, 1 findings."""
    from . import security

    action = getattr(args, "action", "audit")
    if action != "audit":
        print(i18n.t("cli.artifacts.usage"), file=sys.stderr)
        return 2
    root = _root(args)
    result = security.audit_artifacts(root)
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    findings = result["findings"]
    print(i18n.t("cli.artifacts.header",
                 scanned=result["scanned_files"], count=len(findings)))
    for finding in findings:
        print("  " + security.format_finding(finding))
    if findings:
        print(i18n.t("cli.artifacts.dirty"))
    else:
        print(i18n.t("cli.artifacts.clean"))
    return 0 if result["ok"] else 1


def _cmd_tools(args) -> int:
    """`pedacito tools`: the action set the model would be offered for a task,
    with the reason each action is on or off. Read-only: nothing is run."""
    from dataclasses import asdict

    from . import tools as tools_mod

    allow = _allow_tool_names(args)
    if allow is None:
        return 2
    root = _root(args)
    cfg = _light_config(args)
    cfg._root = str(root)
    try:
        from . import modelcard
        modelcard.apply(cfg)
    except Exception:
        pass
    try:
        idx = index_mod.Index.load(root)
    except Exception:
        idx = None
    rows = tools_mod.inspect_tools(cfg, idx, str(getattr(args, "task", "") or ""),
                                   force=allow)
    if getattr(args, "json", False):
        print(json.dumps([asdict(row) for row in rows], ensure_ascii=False,
                         indent=2))
        return 0
    print(i18n.t("cli.tools.header", root=str(root)))
    for row in rows:
        state = i18n.t("cli.tools.on") if row.active else i18n.t("cli.tools.off")
        print(f"  {state:<4} {row.name:<16} {row.reason:<19} {row.permission}")
    return 0


def _cmd_prompt(args) -> int:
    """`pedacito prompt --explain`: report a run's prompt provenance.

    This is a local read-only operation: it never loads a config, contacts a
    model server, or prints section text (the report stores hashes/counts
    only). `--compare RUN_ID` diffs IDs, hashes and counts against an earlier
    run; the newer report is the explained one.
    """
    from . import prompt_inspect as prompt_mod

    explain = bool(getattr(args, "explain", False))
    compare_id = (getattr(args, "compare", None) or "").strip()
    last = bool(getattr(args, "last", False))
    if not (explain or compare_id or last):
        print(i18n.t("cli.prompt.usage"), file=sys.stderr)
        return 2
    if compare_id and not prompt_mod.valid_run_id(compare_id):
        print(i18n.t("cli.prompt.invalid_run", run_id=compare_id), file=sys.stderr)
        return 2
    root = _root(args)
    if not root.is_dir():
        print(i18n.t("cli.prompt.no_report", project=str(root)),
              file=sys.stderr)
        return 1
    report = prompt_mod.latest_report(root)
    if report is None:
        detail = i18n.t("cli.prompt.no_report", project=str(root))
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "project": str(root),
                              "detail": detail}, ensure_ascii=False))
        else:
            print(detail, file=sys.stderr)
        return 1
    diff = None
    other = None
    if compare_id:
        other = prompt_mod.load_report(root, compare_id)
        if other is None:
            detail = i18n.t("cli.prompt.no_compare", run_id=compare_id,
                            project=str(root))
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "project": str(root),
                                  "detail": detail}, ensure_ascii=False))
            else:
                print(detail, file=sys.stderr)
            return 1
        diff = prompt_mod.compare_reports(report, other)
    if getattr(args, "json", False):
        payload = {"ok": True, "project": str(root),
                   "report": prompt_mod.report_to_dict(report)}
        if diff is not None:
            payload["compare"] = prompt_mod.report_to_dict(other)
            payload["diff"] = diff
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(i18n.t("cli.prompt.project", project=str(root)))
    print("\n".join(prompt_mod.render_report(report, i18n.t)))
    if diff is not None:
        print()
        print("\n".join(prompt_mod.render_diff(diff, i18n.t)))
    return 0


def _cmd_explain(args, client, agent, images: list[dict] | None = None) -> int:
    """`pedacito explain`: answer questions about the indexed project in prose
    (no edits). `main()` has already checked that an index exists."""
    from . import explain

    question = (getattr(args, "question_opt", None) or "").strip()

    def ask(q: str) -> str:
        print("\n--- looking things up ---", file=sys.stderr)
        return explain.answer(agent, q, images=images)

    if question:
        print(ask(question))
    elif not sys.stdin.isatty():
        piped = sys.stdin.read().strip()
        if not piped:
            print('Usage: pedacito explain PROJECT -q "your question"',
                  file=sys.stderr)
            return 2
        print(ask(piped))
    else:
        print("Ask about this project's code. Type /quit to leave.",
              file=sys.stderr)
        while True:
            try:
                line = input("\nexplain> ").strip()
            except (EOFError, KeyboardInterrupt):
                print(file=sys.stderr)
                break
            if not line:
                continue
            if line.lower() in {"/quit", "/exit", "quit", "exit"}:
                break
            if line.lower() in {"/help", "help", "?"}:
                print("  Ask anything about this project's code: how a "
                      "function works,\n  what a file does, or how data or "
                      "control flows between parts.\n  Examples: \"how does the "
                      "sync client retry?\", \"what does src/app.py do?\",\n"
                      "  \"trace the flow from request to response\".",
                      file=sys.stderr)
                continue
            print()
            print(ask(line))

    print("\n" + _usage_line(client), file=sys.stderr)
    return 0


def _cmd_worktree(args) -> int:
    """`pedacito worktree create|list|remove`."""
    from . import worktree
    root = Path(args.root).expanduser().resolve() if args.root else Path(".").resolve()
    try:
        if args.action == "create":
            if not args.name:
                print("worktree create needs a NAME", file=sys.stderr)
                return 2
            policy = str(getattr(args, "dirty", "refuse") or "refuse")
            dirty = worktree.dirty_files(root)
            if dirty and policy == "refuse":
                listed = ", ".join(dirty[:20])
                if len(dirty) > 20:
                    listed += f" (+{len(dirty) - 20} more)"
                print("worktree create: the working tree has uncommitted "
                      f"changes: {listed}\n"
                      "  Commit or stash them first, or pass --dirty "
                      "carry_over (copy them into the worktree) or --dirty "
                      "stash (stash them first).", file=sys.stderr)
                return 2
            dest = worktree.create(root, args.name, base=args.base,
                                   dirty_policy=policy)
            print(f"Worktree: {dest}")
            if dirty and policy == "carry_over":
                print(f"Carried {len(dirty)} uncommitted file(s) into the "
                      "worktree; the original checkout is unchanged.")
                print("Commit them there before removing it, or `pdc worktree "
                      "remove` will need --force to discard them.")
            elif dirty and policy == "stash":
                print(f"Stashed {len(dirty)} uncommitted file(s) before "
                      "creating the worktree.")
            print(f"Run there with:  cd {dest} && pedacito auto ...")
            return 0
        if args.action == "list":
            entries = worktree.list_paths(root)
            for path, branch in entries:
                print(f"{path}  [{branch}]")
            return 0
        if args.action == "remove":
            if not args.name:
                print("worktree remove needs a NAME", file=sys.stderr)
                return 2
            branch = worktree.branch_name(args.name)
            deleted = worktree.remove(root, args.name, force=args.force,
                                      delete_branch=not args.keep_branch)
            print(f"Removed worktree {args.name}")
            if args.keep_branch:
                print(f"Kept branch {branch}")
            elif deleted:
                print(f"Deleted branch {branch}")
            elif worktree.branch_exists(root, args.name):
                print(f"Kept branch {branch} (still checked out elsewhere)")
            else:
                print(f"Branch {branch} was not present; nothing to delete")
            return 0
        print(f"unknown worktree action: {args.action}", file=sys.stderr)
        return 2
    except worktree.WorktreeError as e:
        print(f"worktree error: {e}", file=sys.stderr)
        return 1


def _gitops_client(args):
    """(client, cfg) for drafting commit/PR text; (None, None) for --no-model.

    Constructing the client is local and makes no network call. Any config or
    client problem falls back to the deterministic offline draft instead of
    blocking the commit."""
    if getattr(args, "no_model", False):
        return None, None
    try:
        cfg = _light_config(args)
    except ConfigError:
        return None, None
    if not str(getattr(cfg, "model", "") or ""):
        return None, cfg
    try:
        return LLMClient(cfg), cfg
    except Exception:
        return None, cfg


def _confirm_git_action(prompt: str) -> bool:
    if not sys.stdin.isatty():
        print("Refusing to continue without -y/--yes in a non-interactive "
              "shell.", file=sys.stderr)
        return False
    try:
        answer = input(prompt).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        return False
    return answer in ("y", "yes")


def _cmd_commit(args) -> int:
    """`pedacito commit`: stage/review, scan and commit locally (no push)."""
    from . import gitops
    root = _root(args)
    client, cfg = _gitops_client(args)
    try:
        if getattr(args, "all", False):
            gitops.stage_all_files(root)
        status = gitops.status_hunks(root)
        if not status["staged"]:
            print("Nothing is staged. Stage files first or pass --all.",
                  file=sys.stderr)
            return 1
        findings = gitops.scan_staged_secrets(root)
        if findings:
            print("Secret pre-flight found possible credentials in the "
                  "staged diff:", file=sys.stderr)
            for finding in findings[:8]:
                print(f"  - {finding.kind} at {finding.file}:{finding.line} "
                      f"({finding.masked_preview})", file=sys.stderr)
            if not getattr(args, "allow_secrets", False):
                print("Refusing to commit. Remove the secret, or pass "
                      "--allow-secrets only if it is not a real credential.",
                      file=sys.stderr)
                return 1
            print("Continuing because --allow-secrets was given.",
                  file=sys.stderr)
        message = str(getattr(args, "message", None) or "").strip()
        if not message:
            message = gitops.draft_commit_message(root, client=client, cfg=cfg)
        print(f"Branch: {status['branch'] or '(detached)'}")
        for path in status["staged"]:
            print(f"  staged {path}")
        print(f"Message: {message}")
        if not getattr(args, "yes", False) \
                and not _confirm_git_action("Create this commit? [y/N] "):
            print("Commit cancelled.", file=sys.stderr)
            return 1
        result = gitops.create_commit(
            root, message, allow_secrets=getattr(args, "allow_secrets", False))
    except gitops.GitOpsError as e:
        print(f"commit: {e}", file=sys.stderr)
        return 1
    sha = str(result.get("commit") or "")
    print(f"Committed {sha[:12]}: {result['message']}")
    print("Nothing was pushed; push the branch yourself when ready.")
    return 0


def _cmd_pr(args) -> int:
    """`pedacito pr`: draft (and with gh, open) a pull request; never pushes."""
    from . import gitops
    root = _root(args)
    client, cfg = _gitops_client(args)
    title = str(getattr(args, "title", None) or "").strip()
    body = str(getattr(args, "body", None) or "").strip()
    try:
        if not title or not body:
            draft = gitops.draft_pr(root, client=client, cfg=cfg,
                                    base=args.base)
            title = title or draft["title"]
            body = body or draft["body"]
        print(f"Base: {args.base}")
        print(f"Title: {title}")
        print("Body:")
        print(body)
        if getattr(args, "dry_run", False):
            print("Dry run only: no pull request was created.", file=sys.stderr)
            return 0
        if not getattr(args, "yes", False) \
                and not _confirm_git_action("Open this pull request? [y/N] "):
            print("Pull request cancelled.", file=sys.stderr)
            return 1
        result = gitops.create_pr(root, title, body, base=args.base,
                                  draft=getattr(args, "draft", False))
    except gitops.GitOpsError as e:
        print(f"pr: {e}", file=sys.stderr)
        return 1
    print(result.get("url") or result.get("output") or "Pull request created.")
    print("Pedacito did not push the branch; gh opened the PR from the "
          "branch as published.", file=sys.stderr)
    return 0


def _cmd_diagnose(args) -> int:
    """`pedacito diagnose`."""
    from . import diagnostics
    target = getattr(args, "root", None) or getattr(args, "path", None)
    root = Path(target).expanduser().resolve() if target else Path(".").resolve()
    files = [args.file] if getattr(args, "file", "") else None
    ok, report = diagnostics.run(root, Config(), files=files)
    print(report)
    return 0 if ok else 1


# The default grammar set `pedacito parsers prefetch` warms: the languages the
# scaffold/index path actually dispatches to tree-sitter for.
_PREFETCH_LANGUAGES = (
    "python", "javascript", "typescript", "tsx", "html", "css",
    "go", "rust", "json", "yaml",
)


def _cmd_parsers(args) -> int:
    """`pedacito parsers prefetch [--languages ...]`: pre-warm tree-sitter
    grammars and report ok/failed per language (for offline use)."""
    from . import chunker_ts
    if getattr(args, "parsers_action", "prefetch") != "prefetch":
        return 2
    languages = list(getattr(args, "languages", None) or _PREFETCH_LANGUAGES)
    if not languages:
        languages = list(_PREFETCH_LANGUAGES)
    failed = 0
    for lang in languages:
        try:
            chunker_ts._get_parser(lang)
            print(f"  ok     {lang}")
        except Exception as e:
            failed += 1
            print(f"  FAILED {lang}: {str(e)[:160]}")
    print(f"\nparsers prefetch: {len(languages) - failed}/{len(languages)} "
          f"language(s) ready")
    return 1 if failed else 0


def _cmd_profile(args) -> int:
    """`pedacito profile [--show | --run | --reset]`.

    --show  print the hardware snapshot, the last cached speed probe and the
            active tuning (default when no action flag is given)
    --run   force one speed/prefill probe of the active model, then show it
    --reset drop cached measurements and turn off an explicit auto_tune
            opt-in in the selected config file
    """
    from . import profiler
    action = ("run" if getattr(args, "run", False)
              else "reset" if getattr(args, "reset", False) else "show")
    cfg = None
    try:
        cfg = _light_config(args)
    except ConfigError as exc:
        if action != "reset":
            print(f"Config error: {exc}", file=sys.stderr)
            return 2
    if action == "reset":
        path = profiler.reset()
        changed = _disable_auto_tune_opt_in(args, cfg)
        print(f"Dropped cached profiling measurements ({path}).")
        if changed:
            print(f"Set auto_tune = false in {changed}.")
        else:
            print("No explicit auto_tune = true was found in the selected "
                  "config file.")
        return 0
    if cfg is None:
        print("Config error: no usable configuration.", file=sys.stderr)
        return 2
    probe = None
    if action == "run":
        from . import servers
        if not servers.is_local_url(cfg.base_url):
            print(f"{profiler.HOSTED_PROBE_REFUSAL}: {cfg.model} on "
                  f"{cfg.base_url} (speed probes are local-only).",
                  file=sys.stderr)
            return 1
        print(f"Probing {cfg.model} on {cfg.base_url} "
              "(one prefill, one tiny completion)...", file=sys.stderr)
        probe = profiler.probe_model_speed(cfg.base_url, cfg.model, cfg,
                                           force=True)
        if not probe.get("ok"):
            print("Probe failed: " + str(probe.get("detail")
                                         or "the server did not answer"),
                  file=sys.stderr)
            return 1
    report = profiler.build_report(cfg, probe=probe, fetch_metadata=True)
    if getattr(args, "json", False):
        print(json.dumps(report, indent=1, default=str))
    else:
        print(profiler.format_profile_report(report))
    return 0


def _disable_auto_tune_opt_in(args, cfg=None) -> str:
    """Turn an explicit auto_tune = true off in the selected config file.

    The selected profile (--profile, else the active profile) is tried first;
    when it does not carry the key, the global/universal scope is tried. Only
    a value already true is touched. Returns the path that changed, or "".
    """
    path = Path(args.config) if getattr(args, "config", None) else USER_CONFIG
    profile = str(getattr(args, "profile", "") or
                  (getattr(cfg, "active_profile", "") if cfg else "") or "")
    return config_editor.disable_auto_tune_opt_in(path, profile)


def _cmd_models_refresh(args) -> int:
    """`pedacito models refresh`: refresh the cached models.dev provider catalog."""
    from . import model_catalog
    try:
        cfg = _light_config(args)
    except ConfigError:
        cfg = None
    res = model_catalog.refresh_catalog(force=True, cfg=cfg)
    if getattr(args, "json", False):
        print(json.dumps(res, indent=1, default=str))
        return 0 if res.get("ok") else 1
    if res.get("ok"):
        print(f"Refreshed model catalog ({res.get('count', 0)} models) -> {res.get('path', '')}")
        return 0
    print(
        f"Failed to refresh model catalog: "
        f"{res.get('error') or res.get('detail') or 'unknown error'}",
        file=sys.stderr,
    )
    return 1


def _cmd_models_show(args) -> int:
    """`pedacito models` (no action): tuned numbers for the active profile."""
    from . import profiler
    try:
        cfg = _light_config(args)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "model", None):
        cfg.model = str(args.model)
    report = profiler.build_report(cfg, fetch_metadata=True)
    if getattr(args, "json", False):
        print(json.dumps(report, indent=1, default=str))
        return 0
    print(profiler.format_profile_report(report))
    if cfg.profiles:
        print("\nProfiles")
        for name in sorted(cfg.profiles):
            body = cfg.profiles.get(name) or {}
            model = str(body.get("model") or cfg.model or "")
            marker = "* " if name == cfg.active_profile else "  "
            print(f"  {marker}{name:<20} {model}")
    return 0


def _cmd_models_pull(args) -> int:
    """`pedacito models pull MODEL`: consent-gated, argv-only model download."""
    from . import servers
    model_id = str(getattr(args, "target", "") or getattr(args, "model", "") or "").strip()
    if not model_id:
        msg = i18n.t("cli.models.pull.need_model")
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "action": "pull", "error": msg}, indent=1))
        else:
            print(msg, file=sys.stderr)
        return 2
    res = servers.pull_model(
        model_id,
        runtime=str(getattr(args, "runtime", "") or ""),
        yes=bool(getattr(args, "yes", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(res, indent=1, default=str))
    elif res.get("dry_run"):
        print(f"Dry run (models pull {res.get('runtime')}):")
        print(f"  argv    : {' '.join(res.get('argv') or ())}")
        print(f"  endpoint: {res.get('endpoint', '')}")
    elif res.get("ok"):
        print(f"Pulled {res.get('model')} via {res.get('runtime')}.")
    else:
        print(res.get("error") or "models pull failed", file=sys.stderr)
    return 0 if res.get("ok") else (2 if res.get("refused") else 1)


def _cmd_models_serve(args) -> int:
    """`pedacito models serve MODEL`: consent-gated, argv-only model server launch."""
    from . import servers
    model_id = str(getattr(args, "target", "") or getattr(args, "model", "") or "").strip()
    if not model_id:
        msg = i18n.t("cli.models.serve.need_model")
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "action": "serve", "error": msg}, indent=1))
        else:
            print(msg, file=sys.stderr)
        return 2
    root = (Path(args.root).expanduser().resolve()
            if getattr(args, "root", None) else Path.cwd())
    try:
        cfg = _light_config(args)
    except ConfigError:
        cfg = None
    res = servers.serve_model(
        model_id,
        runtime=str(getattr(args, "runtime", "") or ""),
        port=getattr(args, "port", None),
        yes=bool(getattr(args, "yes", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        root=root,
        config=cfg,
    )
    if getattr(args, "json", False):
        print(json.dumps(res, indent=1, default=str))
    elif res.get("dry_run"):
        print(f"Dry run (models serve {res.get('runtime')}):")
        print(f"  argv    : {' '.join(res.get('argv') or ())}")
        print(f"  endpoint: {res.get('endpoint', '')}")
    elif res.get("ok"):
        print(
            f"Serving {res.get('model')} via {res.get('runtime')} at "
            f"{res.get('endpoint')} ({res.get('method', 'started')})."
        )
    else:
        print(res.get("error") or "models serve failed", file=sys.stderr)
    return 0 if res.get("ok") else (2 if res.get("refused") else 1)


def _cmd_bundle(args) -> int:
    """`pedacito bundle create|verify`: build or check an air-gapped offline
    bundle. Both actions are local-only and make no network call."""
    from dataclasses import asdict

    from . import bundle as bundle_mod

    action = str(getattr(args, "bundle_action", "") or "")
    as_json = bool(getattr(args, "json", False))
    try:
        if action == "create":
            out_dir = Path(args.out_dir).expanduser()
            manifest = bundle_mod.create_bundle(
                out_dir,
                include_wheels=bool(getattr(args, "include_wheels", False)),
            )
            if as_json:
                print(json.dumps(asdict(manifest), indent=1,
                                 sort_keys=True, default=str))
            else:
                print(f"Bundle created: {out_dir.as_posix()} "
                      f"({len(manifest.files)} files)")
                print("Manifest: "
                      f"{(out_dir / bundle_mod.MANIFEST_FILENAME).as_posix()}")
            return 0
        if action == "verify":
            bundle_dir = Path(args.bundle_dir).expanduser()
            ok, errors = bundle_mod.verify_bundle(bundle_dir)
            if as_json:
                print(json.dumps({"ok": ok, "errors": errors}, indent=1))
            elif ok:
                print(f"Bundle valid: {bundle_dir.as_posix()}")
            else:
                print(f"Bundle invalid: {bundle_dir.as_posix()}", file=sys.stderr)
                for error in errors:
                    print(f"  - {error}", file=sys.stderr)
            return 0 if ok else 1
    except (OSError, ValueError, RuntimeError, security.SecurityError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=1))
        else:
            print(f"bundle {action} failed: {exc}", file=sys.stderr)
        return 1
    return 2


def _cmd_setup(args) -> int:
    """`pedacito setup`: guided hardware probe, model recommendation, pull/serve,
    config creation, auto-calibration, and optional smoke task. With --offline
    it verifies a bundle first and configures a zero-network profile."""
    from . import setup_wizard
    res = setup_wizard.run_setup(
        non_interactive=bool(getattr(args, "non_interactive", False)),
        runtime=str(getattr(args, "runtime", "") or ""),
        model=str(getattr(args, "model", "") or ""),
        skip_smoke=bool(getattr(args, "skip_smoke", False)),
        yes=bool(getattr(args, "yes", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        config_path=Path(args.config) if getattr(args, "config", None) else None,
        root=(Path(args.root).expanduser().resolve()
              if getattr(args, "root", None) else None),
        offline=(Path(args.offline).expanduser()
                 if getattr(args, "offline", None) else None),
    )
    if getattr(args, "json", False):
        print(json.dumps(res, indent=1, default=str))
    else:
        out = setup_wizard.format_setup_report(res)
        stream = sys.stdout if res.get("ok") else sys.stderr
        print(out, file=stream)
    return 0 if res.get("ok") else (2 if res.get("refused") else 1)


def _cmd_update(args) -> int:
    """`pedacito update [--run]`: check PyPI for a newer Pedacito release and
    optionally run the upgrade command for the detected install method.
    Honors check_for_updates: disabled prints the manual command and exits 0
    with zero network calls; offline exits 1; --run returns the upgrade's
    own exit code."""
    try:
        cfg = _light_config(args)
    except ConfigError:
        cfg = None
    info = update_mod.check_for_update(cfg, manual=True)
    if info["detail"] == "disabled":
        print("Update checks are disabled (check_for_updates = false). "
              "No network call was made.")
        print(info["instructions"])
        return 0
    if not info["ok"]:
        print("Could not reach PyPI (offline?). Nothing was changed.",
              file=sys.stderr)
        print("Manual upgrade: " + info["instructions"])
        return 1
    print(f"Installed: {info['current']}    Latest: {info['latest']}")
    print(f"Install method: {info['method']}")
    if not info["update_available"]:
        print("You are up to date.")
        return 0
    print(info["instructions"])
    if not getattr(args, "run", False):
        print("Run `pedacito update --run` to upgrade.")
        return 0
    if info["command"] is None:
        return 0                        # editable/source: instructions only
    root = _root(args)
    ok, reason = workspace.check_maintenance_safe(root, action="update")
    if not ok:
        print(f"ERROR: {reason}", file=sys.stderr)
        return 2
    print("Running: " + " ".join(info["command"]), file=sys.stderr)
    code = update_mod.run_upgrade(info["command"],
                                  on_line=lambda ln: print(ln, flush=True))
    if code == 0:
        print(f"Upgrade finished (exit 0). Restart Pedacito to run "
              f"{info['latest']}.")
    else:
        print(f"Upgrade failed (exit {code}).", file=sys.stderr)
    return code


def _cmd_deps(args) -> int:
    """`pdc deps [status|install EXTRA] [--yes] [--dry-run] [--json]`.

    `status` (the default) prints each optional extra's installed/version
    state and the exact install command; `install EXTRA` installs one extra
    after confirmation (--yes) or a --dry-run preview. No model, index or
    config is needed: install-method detection is purely local."""
    import json as _json
    from . import deps as deps_mod

    action = getattr(args, "action", None) or "status"
    want_json = bool(getattr(args, "json", False))

    if action == "install":
        extra = (getattr(args, "extra", None) or "").strip().lower()
        if extra not in deps_mod.EXTRAS:
            print(f"ERROR: unknown extra {extra!r}; extras: "
                  f"{', '.join(deps_mod.EXTRAS)}", file=sys.stderr)
            return 2
        result = deps_mod.install_extra(
            extra, confirm=bool(getattr(args, "yes", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            timeout_s=int(getattr(args, "timeout", 300) or 300))
        if want_json:
            print(_json.dumps(result))
            return 0 if result.get("ok") else int(result.get("returncode", 1) or 1)
        if result.get("refused"):
            print(f"Refusing to install '{extra}': {result['detail']}")
            print("Run with --yes to confirm, or --dry-run to preview.")
            return 1
        elif result.get("dry_run"):
            print(f"Dry run for '{extra}' ({result['install_method']}):")
            print("  " + " ".join(result["argv"]))
            return 0
        elif result.get("ok"):
            print(f"Installed '{extra}' (exit 0).")
            return 0
        print(f"Install of '{extra}' failed (exit "
              f"{result.get('returncode', 1)}).", file=sys.stderr)
        return int(result.get("returncode", 1) or 1)

    statuses = deps_mod.all_extras_status()
    if want_json:
        print(_json.dumps([deps_mod.status_to_dict(s) for s in statuses]))
        return 0
    method = statuses[0].install_method if statuses else "pip"
    print(f"Optional extras (install method: {method})")
    for s in statuses:
        state = (f"installed {s.version}" if s.installed and s.version
                 else "installed" if s.installed else "not installed")
        print(f"  {s.name:<8} {state}")
        print(f"            packages: {', '.join(s.packages)}")
        print(f"            install:  {' '.join(s.install_argv)}")
    print("\nInstall one with: pdc deps install <extra> --yes")
    return 0


def _light_config(args) -> Config:
    """Config for commands that never talk to a model (no vram_gb needed)."""
    cfg = load_config(root=_root(args),
                      explicit=getattr(args, "config", None),
                      profile=getattr(args, "profile", None),
                      require_hardware=False, warn_budgets=False)
    if getattr(args, "safe_mode", False):
        apply_safe_mode(cfg)
    return cfg


def _cmd_image(args) -> int:
    """`pedacito image PROMPT ...`: generate one image and save it."""
    import json as _json
    from . import imagegen, security

    cfg = _light_config(args)
    root = _root(args)
    prompt = str(getattr(args, "prompt", "") or "").strip()
    if not prompt:
        print(i18n.t("cli.image.empty_prompt"), file=sys.stderr)
        return 2
    try:
        res = imagegen.generate_image(
            cfg, prompt,
            output_path=getattr(args, "out", None),
            size=getattr(args, "size", "") or "",
            steps=getattr(args, "steps", 0) or 0,
            cfg_scale=getattr(args, "cfg_scale", None),
            seed=getattr(args, "seed", None),
            negative_prompt=getattr(args, "negative", "") or "",
            profile=getattr(args, "profile", None),
            root=root,
            user_out=True,
        )
    except (imagegen.ImageGenError, security.SecurityError) as exc:
        if getattr(args, "json", False):
            print(_json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(i18n.t("cli.error", message=str(exc)), file=sys.stderr)
        return 1

    if getattr(args, "json", False):
        print(_json.dumps(res, default=str))
        return 0

    dims = (f"{res['width']}x{res['height']}"
            if res.get("width") and res.get("height")
            else str(res.get("format") or ""))
    model_str = str(res.get("model") or "")
    if res.get("profile"):
        model_str = f"{res['profile']} ({model_str})" if model_str else res["profile"]
    print(i18n.t(
        "cli.image.saved",
        path=res.get("rel_path") or res.get("path", ""),
        dims=dims,
        elapsed=f"{float(res.get('elapsed_s') or 0.0):.2f}s",
        model=model_str,
    ))
    return 0


def _cmd_calibrate(args, cfg) -> int:
    """`pedacito calibrate`: run the scripted mini-suite against the configured
    model and save its model card."""
    from . import imagegen
    if getattr(args, "all", False):
        return _calibrate_all(args)
    if not llm_mod._is_local_server(cfg):
        print(modelcard.hosted_calibration_error(
            cfg.active_profile or "(default)", cfg.model), file=sys.stderr)
        return 2
    existing = modelcard.load(cfg)
    if existing and not args.recalibrate:
        print(modelcard.render(existing))
        print("\nA fresh card exists; pass --recalibrate to measure again.")
        return 0
    if imagegen.profile_is_image_model(cfg):
        card = modelcard.calibrate_image_model(cfg, verbose=True)
        path = modelcard.save_card(card)
        print()
        print(modelcard.render(card))
        print(f"\nSaved to {path}.")
        return 0
    from . import leases
    lease = leases.default_lease_manager().acquire(
        "cli", cfg.base_url, cfg.model, cfg=cfg, exclusive=True,
        priority=leases.LeasePriority.EXCLUSIVE, timeout_s=0.0)
    try:
        client = LLMClient(cfg)
        client.check()
        _evict_other_local_servers(cfg)
        client.warmup()
        card = modelcard.calibrate(client, cfg, verbose=True, quick=args.quick,
                                   repeats=getattr(args, "repeats", None))
        path = modelcard.save_card(card)
    finally:
        lease.release()
    print()
    print(modelcard.render(card))
    print(f"\nSaved to {path}. Settings you left at their defaults now follow "
          "the card (prompt pack, answer mode, verifier, best-of-N); explicit "
          "config values still win.")
    return 0


def _calibrate_all(args) -> int:
    """`pedacito calibrate --all`: every LOCAL profile in turn. Hosted
    profiles are skipped (provider-table defaults), fresh cards are skipped
    unless --recalibrate, each card is saved as soon as it finishes, and the
    model is unloaded between profiles so one card's VRAM fits the next."""
    from . import imagegen
    base = _light_config(args)
    all_names = list(base.profiles or {})
    names = [n for n in all_names
             if not roles_mod.profile_is_hosted(base, n)]
    skipped_hosted = len(all_names) - len(names)
    if skipped_hosted:
        print(f"Skipping {skipped_hosted} hosted profile(s): hosted provider "
              "models use provider-table defaults automatically.",
              file=sys.stderr)
    todo: list[tuple[str, Config]] = []
    for n in names:
        cfg = load_config(root=_root(args),
                          explicit=getattr(args, "config", None),
                          profile=n, require_hardware=False,
                          warn_budgets=False)
        if modelcard.load(cfg) and not getattr(args, "recalibrate", False):
            continue
        todo.append((n, cfg))
    if not todo:
        print("No local model profiles need calibration"
              + (" (all fresh cards exist; pass --recalibrate to measure "
                 "again)" if names else "") + ".")
        return 0
    if not getattr(args, "yes", False) and sys.stdin.isatty():
        prompt = (f"Calibrate {len(todo)} local model profile(s) "
                  f"({', '.join(n for n, _ in todo)})? This loads each model "
                  "in turn and may take several minutes. [y/N]")
        ans = input(prompt + " ")
        if ans.strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            return 0
    done = 0
    failed: list[str] = []
    try:
        for n, cfg in todo:
            if imagegen.profile_is_image_model(cfg):
                print(f"\n=== probing image profile '{n}' ({cfg.model}) [image] ===",
                      file=sys.stderr)
                try:
                    card = modelcard.calibrate_image_model(cfg, verbose=True)
                    path = modelcard.save_card(card)
                    done += 1
                    m = card.get("measured") or {}
                    status = (f"verified ({m.get('latency_s', '?')}s)"
                              if m.get("image_ok") else "probe failed")
                    print(f"Saved image card for '{n}' ({status}) to {path}")
                except Exception as e:
                    failed.append(n)
                    print(f"Image probe of '{n}' failed ({e}); skipping.",
                          file=sys.stderr)
                continue
            print(f"\n=== calibrating profile '{n}' ({cfg.model}) ===",
                  file=sys.stderr)
            from . import leases
            lease = leases.default_lease_manager().acquire(
                "cli", cfg.base_url, cfg.model, cfg=cfg, exclusive=True,
                priority=leases.LeasePriority.EXCLUSIVE, timeout_s=0.0)
            client = LLMClient(cfg)
            try:
                client.check()
                client.warmup()
                card = modelcard.calibrate(
                    client, cfg, verbose=True, quick=args.quick,
                    repeats=getattr(args, "repeats", None))
                path = modelcard.save_card(card)
                done += 1
                score = (card.get("measured") or {}).get("overall")
                print(f"Saved card for '{n}'"
                      + (f" (score {score:.2f})" if score is not None else "")
                      + f" to {path}")
            except LLMError as e:
                failed.append(n)
                print(f"Calibration of '{n}' failed: {e}\n"
                      "  Skipping and continuing with remaining profiles.",
                      file=sys.stderr)
            finally:
                lease.release()
                llm_mod.unload_model(client)
    except KeyboardInterrupt:
        print(f"\nInterrupted: kept the {done} card(s) finished so far.")
    fail_note = (f" ({len(failed)} failed: {', '.join(failed)})"
                 if failed else "")
    print(f"\nCalibrated {done} of {len(todo)} local profile(s){fail_note}.")
    return 0 if done > 0 or not failed else 1


def _profile_base_urls() -> list[str]:
    """base_urls already recorded in the user config, so a re-scan re-finds a
    server on a custom port without the user repeating `--url`."""
    try:
        text = USER_CONFIG.read_text(encoding="utf-8")
    except OSError:
        return []
    try:
        flat, profiles = config_editor.validate_text(text)
    except ConfigError:
        return []
    urls: list[str] = []
    if flat.get("base_url"):
        urls.append(flat["base_url"])
    for body in profiles.values():
        if body.get("base_url"):
            urls.append(body["base_url"])
    return list(dict.fromkeys(urls))


def _scan_auth() -> dict:
    """Per-server Authorization headers for `models scan`, from the user
    config's profiles plus STRATA_API_KEY/AVALON_API_KEY for Strata/Avalon
    runtimes. Mirrors `settings_api._endpoint_auth` so the CLI and GUI scans
    agree, and a key never crosses origins."""
    from urllib.parse import urlparse

    try:
        text = USER_CONFIG.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        flat, profiles = config_editor.validate_text(text)
    except ConfigError:
        return {}

    def origin(url):
        try:
            p = urlparse(str(url or "").strip())
        except ValueError:
            return None
        scheme = (p.scheme or "").lower()
        if scheme not in ("http", "https") or not p.hostname:
            return None
        try:
            port = p.port or (443 if scheme == "https" else 80)
        except ValueError:
            return None
        return (scheme, p.hostname.lower(), port)

    flat_url = str(flat.get("base_url") or "")
    flat_origin = origin(flat_url)

    def key_for(body, fallback):
        key = str(body.get("api_key") or "")
        env = str(body.get("api_key_env") or "")
        if env:
            key = os.environ.get(env, "") or key
        if not key and str(body.get("provider") or "").lower() in (
                "strata", "avalon", "local-moe", "local_moe", "localmoe"):
            for name in ("STRATA_API_KEY", "AVALON_API_KEY"):
                key = os.environ.get(name, "") or key
        if not key and fallback:
            key = str(flat.get("api_key") or "")
            env = str(flat.get("api_key_env") or "")
            if env:
                key = os.environ.get(env, "") or key
        return key

    auth: dict[str, dict] = {}
    for body in (profiles or {}).values():
        if not isinstance(body, dict):
            continue
        base = str(body.get("base_url") or flat_url or "")
        if not base:
            continue
        same = bool(flat_origin) and origin(base) == flat_origin
        key = key_for(body, same)
        if key:
            auth[discovery.normalize_url(base)] = {
                "Authorization": f"Bearer {key}"}
    if flat_url:
        key = key_for(flat, False)
        if key:
            auth.setdefault(discovery.normalize_url(flat_url),
                            {"Authorization": f"Bearer {key}"})
    return auth


def _ask_vram(label: str, base_url: str, args) -> int:
    """The VRAM of the machine running this server, asked once per server."""
    if getattr(args, "vram_gb", None):
        return int(args.vram_gb)
    if getattr(args, "yes", False):
        return 0                       # non-interactive: leave VRAM unset
    raw = _ask(f"GPU VRAM on the '{label}' server machine ({base_url}), in GB",
               "0")
    try:
        return int(raw)
    except ValueError:
        return 0


def _scan_filter(models: list[dict], args) -> list[dict]:
    """Apply `--match`, `--all`, `--loaded` to one server's model list,
    keeping loaded models first."""
    pat = (getattr(args, "match", "") or "").lower()
    out = []
    for m in models:
        if pat and not fnmatch.fnmatch(m["id"].lower(), pat):
            continue
        if getattr(args, "loaded", False) and m.get("loaded") is not True:
            continue
        if not getattr(args, "all", False) and m.get("loaded") is False:
            continue
        out.append(m)
    out.sort(key=lambda m: (0 if m.get("loaded") else 1))
    return out


def _interactive_pick(label: str, base_url: str, models: list[dict]) -> list[dict]:
    """Let the user pick models from one server's list."""
    from . import imagegen
    print(f"\n{label}  {base_url}  ({len(models)} model(s))")
    for i, m in enumerate(models, 1):
        mark = "*" if m.get("loaded") else " "
        bits = [f"{i:>2}) {mark} {m['id']}"]
        if imagegen.is_image_model(m["id"], labels=m.get("labels"),
                                   recipe=m.get("recipe"),
                                   modality=m.get("modality")):
            bits.append("[image]")
        if m.get("size_bytes"):
            bits.append(f"{m['size_bytes'] / (1024 ** 3):.1f} GB")
        print("  " + "  ".join(bits))
    raw = _ask("Choose models (numbers, comma-separated, or 'all')", "all")
    if raw.strip().lower() in ("", "all"):
        return models
    picks: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            try:
                picks.update(range(int(a), int(b) + 1))
            except ValueError:
                pass
        else:
            try:
                picks.add(int(part))
            except ValueError:
                pass
    return [m for i, m in enumerate(models, 1) if i in picks]


def _read_config_text(target: Path) -> str:
    """The text to add profiles to: the target file if it has content, else
    the starter template (so a first scan produces a valid config)."""
    try:
        text = target.read_text(encoding="utf-8")
        if text.strip():
            return text
    except OSError:
        pass
    return TEMPLATE


def _write_config_backup(target: Path, text: str) -> None:
    """Validate, back up the old file as `.bak`, and write atomically."""
    config_editor.validate_text(text, str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        try:
            Path(str(target) + ".bak").write_bytes(target.read_bytes())
        except OSError:
            pass
    fileio.write_bytes(target, text.encode("utf-8"))


def _scan_cfg(model: dict) -> Config:
    """A Config for one scanned model, with identity only (no card applied)."""
    from . import imagegen
    cfg = Config()
    cfg.base_url = model["base_url"]
    cfg.model = model["id"]
    if imagegen.is_image_model(model["id"], labels=model.get("labels"),
                               recipe=model.get("recipe"),
                               modality=model.get("modality")):
        cfg.modality = "image"
    if model.get("vram_gb"):
        cfg.vram_gb = int(model["vram_gb"])
    if model.get("tier"):
        cfg.tier = model["tier"]
    cfg.sources = {}
    return cfg


def _scan_calibrate(models: list[dict], quick: bool) -> None:
    """Calibrate the selected models, loaded first, skipping fresh cards. Each
    card is saved as soon as it finishes, so Ctrl-C keeps the cards done so
    far."""
    from . import imagegen
    order = sorted(models, key=lambda m: (0 if m.get("loaded") else 1))
    todo: list[Config] = []
    for m in order:
        cfg = _scan_cfg(m)
        if modelcard.load(cfg):
            continue
        todo.append(cfg)
    if not todo:
        print("\nAll selected models already have a fresh card.")
        return
    print(f"\nCalibrating {len(todo)} model(s) "
          f"({'quick' if quick else 'full'}); this can take a few minutes each.")
    done = 0
    from . import leases
    try:
        for cfg in todo:
            if imagegen.profile_is_image_model(cfg):
                card = modelcard.calibrate_image_model(cfg, verbose=True)
                modelcard.save_card(card)
                done += 1
                continue
            lease = leases.default_lease_manager().acquire(
                "cli", cfg.base_url, cfg.model, cfg=cfg, exclusive=True,
                priority=leases.LeasePriority.EXCLUSIVE, timeout_s=0.0)
            try:
                client = LLMClient(cfg)
                client.check()
                client.warmup()
                card = modelcard.calibrate(client, cfg, verbose=True,
                                           quick=quick)
                modelcard.save_card(card)
                done += 1
            finally:
                lease.release()
    except KeyboardInterrupt:
        print(f"\nInterrupted: kept the {done} card(s) finished so far.")
    except LLMError as e:
        print(f"\nCalibration stopped: {e}", file=sys.stderr)


def _is_hosted_url(url: str) -> bool:
    from .config import _endpoint_is_local
    return not _endpoint_is_local(url or "")


def _host_label(url: str) -> str:
    from urllib.parse import urlparse
    return urlparse(url or "").hostname or "hosted"


def _scan_hosted(args, urls: list[str]) -> list[dict]:
    """Hosted APIs are never auto-probed: the user passes --url + --api-key-env.
    The key is read from the environment, never written to disk, and `--match`
    is required because hosted catalogues can hold hundreds of models."""
    from . import providers
    if not urls:
        return []
    api_key_env = getattr(args, "api_key_env", None)
    if not api_key_env:
        print("A hosted --url needs --api-key-env VAR (the secret is never "
              "written to the config).", file=sys.stderr)
        return []
    key = os.environ.get(api_key_env, "")
    if not key:
        print(f"--api-key-env {api_key_env}: not set in the environment.",
              file=sys.stderr)
        return []
    pat = (getattr(args, "match", "") or "").lower()
    if not pat:
        print("Hosted catalogues can hold hundreds of models; pass "
              "--match PATTERN to choose which to add.", file=sys.stderr)
        return []
    out: list[dict] = []
    for url in urls:
        headers = {"Authorization": f"Bearer {key}"}
        for mid in discovery.list_models(url, headers=headers):
            if pat and not fnmatch.fnmatch(mid.lower(), pat):
                continue
            rec = {"id": mid, "base_url": url, "server_label": _host_label(url),
                   "tier": "hosted", "api_key_env": api_key_env}
            rec.update(providers.profile_overrides(url, mid))
            out.append(rec)
    return out


def _to_scan_entry(m: dict) -> dict:
    """The keys `upsert_profiles` writes for one scanned model."""
    from . import imagegen
    is_img = imagegen.is_image_model(m["id"], labels=m.get("labels"),
                                     recipe=m.get("recipe"),
                                     modality=m.get("modality"))
    api_key_env = m.get("api_key_env")
    if not api_key_env and m.get("requires_api_key"):
        prov_low = str(m.get("provider") or m.get("server_label") or "").lower()
        if prov_low == "strata":
            api_key_env = "STRATA_API_KEY"
        elif prov_low == "avalon":
            api_key_env = "AVALON_API_KEY"
    entry: dict = {"model": m["id"], "base_url": m["base_url"],
                   "modality": "image" if is_img else None,
                   "server_label": m.get("server_label", ""),
                   "provider": m.get("provider"),
                   "tier": m.get("tier") or "",
                   "vram_gb": m.get("vram_gb"),
                   "quant": m.get("quant"),
                   "size_gb": (f"{m['size_bytes'] / (1024 ** 3):.1f}"
                               if m.get("size_bytes") else None),
                   "api_key_env": api_key_env,
                   "prompt_cache": m.get("prompt_cache"),
                   "json_mode": m.get("json_mode"),
                   "tool_mode": m.get("tool_mode")}
    return entry


def _cmd_models_scan(args) -> int:
    """`pedacito models scan`: discover local servers and/or probe a hosted API,
    pick models, write identity profiles (with a backup), then optionally
    calibrate the chosen models."""
    urls = list(getattr(args, "url", None) or [])
    local_urls = [u for u in urls if not _is_hosted_url(u)]
    hosted_urls = [u for u in urls if _is_hosted_url(u)]

    auth = _scan_auth()
    servers = discovery.discover_servers(timeout=2.0, urls=local_urls,
                                         profile_urls=_profile_base_urls(),
                                         auth=auth)
    selected: list[dict] = []
    if servers:
        for label, base_url, _ids in servers:
            vram = _ask_vram(label, base_url, args)
            models = discovery.describe_models(base_url, vram_gb=vram, auth=auth)
            picked = _scan_filter(models, args)
            chosen = picked if getattr(args, "yes", False) \
                else _interactive_pick(label, base_url, picked)
            for m in chosen:
                m["server_label"] = label
                m["vram_gb"] = vram
                # The local-MoE/Lemonade runtimes are written as `provider` so
                # the profile classifies (and routes) as its real daemon, not
                # as a generic "custom" server.
                if label in ("Strata", "Avalon", "Lemonade"):
                    m["provider"] = label.lower()
                if not m.get("tier"):
                    m["tier"] = _guess_tier(
                        m["id"], {"model": m["id"], "base_url": base_url,
                                  "provider": m.get("provider", "")}) or ""
            selected.extend(chosen)
    elif not hosted_urls:
        print("No local model servers answered.", file=sys.stderr)
        print("  Start one (LM Studio, Ollama, Lemonade, llama.cpp) and re-run,"
              " or pass --url to probe a specific address.", file=sys.stderr)
        return 1

    hosted = _scan_hosted(args, hosted_urls)
    if hosted_urls and not hosted:
        return 1
    selected += hosted

    if not selected:
        print("No models matched the selection.", file=sys.stderr)
        return 1

    target = Path(args.config) if getattr(args, "config", None) else USER_CONFIG
    text = _read_config_text(target)
    entries = [_to_scan_entry(m) for m in selected]
    new = config_editor.upsert_profiles(text, entries)
    if new == text:
        print("All selected models already have profiles.")
    else:
        _write_config_backup(target, new)
        print(f"Wrote {len(entries)} profile(s) to {target}")

    # Calibration: local only. Hosted provider models are never calibrated
    # -- they use the provider-table defaults automatically.
    calibrate = getattr(args, "calibrate", None)
    if calibrate != "none":
        local = [m for m in selected
                 if llm_mod._is_local_server(
                     SimpleNamespace(base_url=m.get("base_url", "")))]
        hosted_models = [m for m in selected if m not in local]
        if local:
            _scan_calibrate(local, quick=(calibrate or "quick") != "full")
        if hosted_models:
            print(f"\nSkipped calibration for {len(hosted_models)} hosted "
                  "model(s): calibration is only for local models; hosted "
                  "provider models use provider-table defaults "
                  "automatically.", file=sys.stderr)
    return 0


def _profiles_empty_note() -> str:
    """Why the profile table is empty, when the reason is a config file
    pedacito never opened: `XDG_CONFIG_HOME` replaces ~/.config, so the
    profiles the user wrote can sit in a shadowed file. Nothing is shadowed
    (or the file simply has no profiles): the plain where-to-write line."""
    note = config.xdg_shadow_note()
    if note:
        return note + "\n"
    return (f"  No profiles defined. Add [profiles.NAME] blocks to "
            f"{USER_CONFIG} (or pass --config), then re-run.\n")


def _cmd_profiles(args, cfg) -> int:
    """`pedacito profiles`: the shared table, optional recommendations, --json,
    and --apply-roles."""
    rows = profiles_mod.list_profiles(cfg)
    recs = profiles_mod.recommend(rows)
    if getattr(args, "json", False):
        import json as _json
        payload: dict = {"profiles": rows}
        if getattr(args, "recommend", False):
            payload["recommendations"] = recs
        print(_json.dumps(payload, default=str))
        return 0
    print(profiles_mod.render(
        rows, recs if getattr(args, "recommend", False) else None))
    if not rows:
        print(_profiles_empty_note(), end="", file=sys.stderr)
    if getattr(args, "apply_roles", False):
        return _cmd_profiles_apply(args, recs)
    return 0


def _cmd_profiles_apply(args, recs) -> int:
    """Write the recommended `roles = {...}` after confirmation."""
    target = Path(args.config) if getattr(args, "config", None) else USER_CONFIG
    text = _read_config_text(target)
    new = profiles_mod.apply_roles(text, recs)
    if new == text:
        print("No role recommendations to apply.")
        return 0
    roles = {role: rec["name"] for role, rec in recs.items()
             if role in profiles_mod._SPECIALIST_ROLES and rec.get("name")}
    if not getattr(args, "yes", False):
        ans = _ask(f"Write roles = {roles} to {target}? [y/N]", "n")
        if ans.lower() not in ("y", "yes"):
            print("Not written.")
            return 0
    _write_config_backup(target, new)
    print(f"Wrote roles = {roles} to {target}")
    return 0


def _cmd_prune(args) -> int:
    """`pedacito prune`: retention for sessions, backups, events and log.txt."""
    root = _root(args)
    cfg = _light_config(args)
    ok, reason = workspace.check_maintenance_safe(
        root, action="prune", force=bool(getattr(args, "force", False)))
    if not ok:
        print(f"ERROR: {reason}", file=sys.stderr)
        return 2
    keep_s = args.keep_sessions if args.keep_sessions is not None \
        else cfg.keep_sessions
    keep_b = args.keep_backups if args.keep_backups is not None \
        else cfg.keep_backups
    removed = workspace.prune(root, keep_s, keep_b, cfg.keep_events,
                              cfg.log_max_bytes, dry_run=args.dry_run)
    verb = "would remove" if args.dry_run else "removed"
    print(f"{verb}: {removed['sessions']} session(s), {removed['backups']} "
          f"backup snapshot(s), {removed['events']} event file(s), "
          f"{removed['log_bytes']:,} byte(s) of log.txt")
    if not (keep_s or keep_b):
        print("Nothing to do for sessions/backups: pass --keep-sessions N and "
              "--keep-backups N (or set keep_sessions/keep_backups).")
    return 0


def _reset_worktrees(root: Path) -> list[tuple[str, str]]:
    """Git worktrees registered directly under `.pedacito/worktrees/`."""
    from . import worktree
    base = workspace.state_dir(root, "worktrees")
    try:
        base = base.resolve()
        entries = worktree.list_paths(root)
    except (OSError, worktree.WorktreeError):
        return []
    out: list[tuple[str, str]] = []
    for path, branch in entries:
        try:
            p = Path(path).resolve()
        except OSError:
            continue
        if p.parent == base:
            out.append((p.name, branch))
    return sorted(out)


def _reset_reindex(args, root: Path) -> int:
    """Rebuild the index after `pedacito reset --reindex`."""
    try:
        cfg = _config(args)
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2
    no_summaries = bool(getattr(args, "no_summaries", False))
    client = None
    try:
        if not no_summaries:
            client = LLMClient(cfg)
            client.check()
            client = roles_mod.client_for(cfg, "summarizer", client)
        idx = index_mod.build([str(root)], cfg, client=client, root=root,
                              summarise=not no_summaries,
                              matcher=_matcher(args, root))
    except (LLMError, OSError) as e:
        print(f"reset: index rebuild failed: {e}", file=sys.stderr)
        print("The state was reset; run `pedacito index PROJ` to retry.",
              file=sys.stderr)
        return 1
    print(f"Indexed {len(idx.chunks)} units across {len(idx.files)} files "
          f"({len(idx.code_files)} code, {len(idx.reference_files)} reference) "
          f"-> {index_mod.state_dir(root)}", file=sys.stderr)
    return 0


def _cmd_reset(args) -> int:
    """`pedacito reset`: wipe this project's `.pedacito/` runtime state.

    Code, `.pedacito.toml`, `.pedacitoignore` and `.gitignore` are untouched.
    Registered background servers are stopped first; live git worktrees under
    `.pedacito/worktrees/` refuse the reset unless --force is given.
    """
    from . import processes, worktree

    root = _root(args)
    if not root.is_dir():
        print(f"reset: no such project directory: {root}", file=sys.stderr)
        return 2
    d = workspace.state_dir(root)
    if d.is_symlink():
        print(f"reset: refusing to reset {d}: it is a symlink", file=sys.stderr)
        return 1
    dry_run = bool(getattr(args, "dry_run", False))
    keep_memory = bool(getattr(args, "keep_memory", False))
    keep_config = bool(getattr(args, "keep_config", False))
    force = bool(getattr(args, "force", False))

    if not dry_run:
        ok, reason = workspace.check_maintenance_safe(
            root, action="reset", force=force)
        if not ok:
            print(f"ERROR: {reason}", file=sys.stderr)
            return 2

    lock_held = False
    if not dry_run:
        try:
            workspace.acquire_lock(root)
            lock_held = True
        except workspace.ProjectBusy as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2
    try:
        running = [r for r in processes.list_procs(root)
                   if r.get("status") == "running"]
        wts = _reset_worktrees(root)
        if wts and not force:
            names = ", ".join(name for name, _ in wts)
            print(f"reset: {len(wts)} git worktree(s) live under "
                  f"{d}/worktrees ({names}).\n  Remove them with "
                  "`pedacito worktree remove NAME` first, or pass --force to "
                  "discard anything uncommitted there.", file=sys.stderr)
            return 2

        try:
            plan = workspace.reset(root, keep_memory=keep_memory,
                                   keep_config=keep_config, dry_run=True)
        except OSError as e:
            print(f"reset: {e}", file=sys.stderr)
            return 1

        size = plan["bytes"]
        size_text = (f"{size / 1024 / 1024:.1f} MB" if size >= 1024 * 1024
                     else f"{size / 1024:.1f} KB")
        print(f"{'Would reset' if dry_run else 'Resetting'} {d}: "
              f"{plan['files']} file(s), {size_text}", file=sys.stderr)
        if plan["removed"]:
            shown = ", ".join(plan["removed"][:12])
            extra = len(plan["removed"]) - 12
            print(f"  remove: {shown}" + (f" (+{extra} more)" if extra > 0 else ""),
                  file=sys.stderr)
        if plan["kept"]:
            print(f"  keep  : {', '.join(plan['kept'])}", file=sys.stderr)
        if running:
            print(f"  {'stop' if dry_run else 'stopping'}: "
                  + ", ".join(str(r.get("name")) for r in running),
                  file=sys.stderr)
        if wts:
            print(f"  {'remove' if dry_run else 'removing'} worktree(s): "
                  + ", ".join(name for name, _ in wts), file=sys.stderr)

        if not dry_run and not getattr(args, "yes", False) \
                and sys.stdin.isatty():
            try:
                ans = input("Delete this state? Code is untouched. [y/N] "
                            ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                ans = ""
            if ans not in ("y", "yes"):
                print("Nothing reset.", file=sys.stderr)
                return 1

        if dry_run:
            print("Dry run: nothing was deleted.", file=sys.stderr)
            return 0

        for rec in running:
            msg = processes.stop(root, str(rec.get("name") or ""))
            if msg.startswith("ERROR"):
                print(f"  warning: {msg}", file=sys.stderr)
            else:
                print(f"  {msg}", file=sys.stderr)
        for name, _branch in wts:
            worktree.remove(root, name, force=True)
            print(f"  removed worktree {name}", file=sys.stderr)
        try:
            result = workspace.reset(root, keep_memory=keep_memory,
                                     keep_config=keep_config)
        except OSError as e:
            print(f"reset: {e}", file=sys.stderr)
            return 1
        print(f"  cleared {result['files']} file(s) under {d}", file=sys.stderr)
        if getattr(args, "reindex", False):
            return _reset_reindex(args, root)
    finally:
        if lock_held:
            workspace.release_lock(root)

    print("Code and project config were left untouched. "
          "Run `pedacito index PROJ` when you want a fresh map.",
          file=sys.stderr)
    return 0


def _cmd_checkpoints(args) -> int:
    """`pedacito checkpoints`: list the time-travel tree for a project."""
    root = _root(args)
    if not root.is_dir():
        print(f"checkpoints: no such project directory: {root}",
              file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        items = checkpoints_mod.list_checkpoints(root)
        payload = {
            "head_id": checkpoints_mod.head_id(root),
            "checkpoints": [dict(cp) for cp in items],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    limit = int(getattr(args, "limit", 0) or 0)
    print(checkpoints_mod.render_list(root, limit=limit))
    return 0


def _cmd_export(args) -> int:
    """`pedacito export`: one session log, redacted, as md, json or html."""
    from . import export as export_mod
    root = _root(args)
    if not root.is_dir():
        print(f"export: no such project directory: {root}", file=sys.stderr)
        return 2
    out = getattr(args, "out", None)
    try:
        body, meta = export_mod.export_session(
            root, getattr(args, "session", "last") or "last",
            fmt=getattr(args, "format", "md") or "md",
            out_path=Path(out) if out else None)
    except export_mod.ExportError as e:
        print(f"export: {e}", file=sys.stderr)
        return 2
    if out:
        red = meta["redactions"]
        print(f"exported {meta['session']} -> {meta['path']} "
              f"({red['redacted']} redacted, {red['masked']} masked)",
              file=sys.stderr)
    else:
        sys.stdout.write(body)
    return 0


# A file-like token in a task ("web/app.py", "src\core.py"), used only to
# find the paths whose nested instruction files apply.
_CONTEXT_PATH_RE = re.compile(
    r"(?<![\w./\\-])((?:[\w.-]+[/\\])*[\w.-]+\.[A-Za-z][A-Za-z0-9]{0,7})"
    r"(?![\w/\\-])")


def _context_task_paths(root: Path, idx, task: str) -> list[str]:
    """Project-relative paths a task names, in index spelling when possible."""
    from . import fileio as fileio_mod
    if not task:
        return []
    targets: list[str] = []
    seen: set[str] = set()
    tokens: list[str] = []
    for match in _CONTEXT_PATH_RE.finditer(task):
        token = match.group(1).replace("\\", "/").strip("`\"'")
        normalized = fileio_mod.normalise_rel(token).lower()
        if normalized and normalized not in tokens:
            tokens.append(normalized)
        rel = idx.resolve_file(token) if idx is not None else None
        if rel is None:
            candidate = fileio_mod.normalise_rel(token)
            parts = candidate.split("/")
            if candidate and ".." not in parts:
                try:
                    exists = security.resolve_safe_path(
                        root, candidate).exists()
                except security.SecurityError:
                    exists = False
                if exists:
                    rel = candidate
        if rel and rel not in seen:
            seen.add(rel)
            targets.append(rel)
    if idx is not None and tokens:
        for rel in idx.files:
            if rel in seen:
                continue
            key = rel.lower()
            # Same direction as the agent's coverage matcher: a bare
            # `app.py` may name `web/app.py`, but `web/app.py` must not add a
            # separate root `app.py` (and its unrelated nested instructions).
            if any(key == token or key.endswith("/" + token)
                   for token in tokens):
                seen.add(rel)
                targets.append(rel)
    return targets


def _context_nested_instructions(root: Path, idx, cfg,
                                 task: str) -> list[dict[str, object]]:
    """Nested instruction files that apply to the task's target paths."""
    from . import instructions as instructions_mod
    if cfg is not None and not getattr(cfg, "use_project_instructions", True):
        return []
    root_rel, _ = instructions_mod.find(root)
    rows: dict[str, int] = {}
    for target in _context_task_paths(root, idx, task):
        for rel, text in instructions_mod.find_for_path(root, target):
            # The root file already rides the system prompt and is reported
            # separately as `instructions`; only nested files belong here.
            if rel == root_rel or rel in rows:
                continue
            stripped = (text or "").strip()
            if stripped:
                rows[rel] = estimate_tokens(stripped)
    return [{"file": rel, "tokens": rows[rel]} for rel in sorted(rows)]


def _cmd_context(args) -> int:
    """`pedacito context`: what the next task would load, with token counts.
    Offline: no model call is made."""
    from . import brief as brief_mod, instructions as instructions_mod
    from . import memory as memory_mod, prompts as prompts_mod
    from . import skills as skills_mod
    from .export import scrub
    root = _root(args)
    if not root.is_dir():
        print(f"context: no such project directory: {root}", file=sys.stderr)
        return 2
    cfg = _light_config(args)
    task = str(getattr(args, "task", "") or "").strip()
    idx = _get_index(args, cfg, None, rebuild=False, summarise=False)
    brief_text = brief_mod.build_brief(idx, cfg)
    map_text, tier = idx.map_for_prompt(cfg, task=task)
    instr_rel, _ = instructions_mod.find(root)
    instr_text = instructions_mod.render(root, cfg)
    rules_text = prompts_mod.project_rules_block(cfg, root)
    memory_text = memory_mod.render(root, cfg)
    nested = _context_nested_instructions(root, idx, cfg, task)
    nested_tokens = sum(int(row["tokens"]) for row in nested)
    matched = [s["name"] for s in skills_mod.select_skills(root, task, cfg)] \
        if task else []
    available = skills_mod.names(root, cfg)
    profile = str(getattr(cfg, "prompt_profile", "standard") or "standard")
    tokens = {
        "brief": estimate_tokens(brief_text) if brief_text else 0,
        "map": estimate_tokens(map_text) if map_text else 0,
        "instructions": estimate_tokens(instr_text) if instr_text else 0,
        "rules": estimate_tokens(rules_text) if rules_text else 0,
        "memory": estimate_tokens(memory_text) if memory_text else 0,
    }
    report = {
        "project": root.as_posix(),
        "prompt_profile": profile,
        "task": scrub(task),
        "brief": scrub(brief_text or ""),
        "map": {"tier": tier, "tokens": tokens["map"]},
        "instructions": {"file": instr_rel, "tokens": tokens["instructions"]},
        "nested_instructions": nested,
        "rules": {"file": ".pedacito/rules.md" if rules_text else "",
                  "tokens": tokens["rules"]},
        "skills": {"matched": matched, "available": available},
        "memory": {"tokens": tokens["memory"]},
        "tokens_total": sum(tokens.values()) + nested_tokens,
        "safe_mode": bool(getattr(cfg, "safe_mode", False)),
    }
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    print(f"Project: {report['project']}")
    print(f"Prompt profile: {profile}")
    print(f"\nRepo brief (~{tokens['brief']} tokens):")
    print(report["brief"] or "  (none)")
    print(f"\nMap tier: {tier} (~{tokens['map']} tokens in every prompt)")
    print(f"Instructions: {instr_rel or 'none'} (~{tokens['instructions']} tokens)")
    if task:
        shown_nested = ", ".join(
            f"{row['file']} (~{row['tokens']} tokens)" for row in nested)
        print(f"Nested instructions: {shown_nested or 'none for task targets'}")
    print(f"Rules: {report['rules']['file'] or 'none'} "
          f"(~{tokens['rules']} tokens)")
    if not task:
        print("Skills: pass --task TEXT to see which skills match; available: "
              + (", ".join(available) or "none"))
    else:
        print("Skills matched: " + (", ".join(matched) or "none")
              + f"; available: {', '.join(available) or 'none'}")
    print(f"Memory: ~{tokens['memory']} tokens")
    print(f"\nEstimated context from these sections: ~{report['tokens_total']} tokens")
    return 0


def _cmd_history(args) -> int:
    """`pedacito history`: session logs, checkpoints and usage totals, redacted."""
    from . import sessions as sessions_mod
    root = _root(args)
    if not root.is_dir():
        print(f"history: no such project directory: {root}", file=sys.stderr)
        return 2
    rows = sessions_mod.timeline(
        root, limit=int(getattr(args, "limit", 0) or 0),
        query=str(getattr(args, "search", "") or ""))
    totals = sessions_mod.usage_totals(root)
    if getattr(args, "json", False):
        print(json.dumps({"project": root.as_posix(), "timeline": rows,
                          "totals": totals,
                          "safe_mode": bool(getattr(args, "safe_mode", False))},
                         indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("No sessions or checkpoints recorded for this project.")
    for r in rows:
        print(f"{r['time'][:26]:<26} {r['kind']:<10} {r['id']:<28} "
              f"{r['title']}  [{r['detail']}]")
    print(f"\nLLM usage: {totals['calls']} call(s), "
          f"{totals['prompt_tokens']:,} prompt / "
          f"{totals['completion_tokens']:,} completion tokens, "
          f"cost ${totals['cost']:.4f}")
    return 0


def _cmd_checkout(args) -> int:
    """`pedacito checkout <id>`: restore a whole checkpoint or one file."""
    root = _root(args)
    if not root.is_dir():
        print(f"checkout: no such project directory: {root}", file=sys.stderr)
        return 2
    ok, reason = workspace.check_maintenance_safe(
        root, action="checkout", force=bool(getattr(args, "force", False)))
    if not ok:
        print(f"ERROR: {reason}", file=sys.stderr)
        return 2
    try:
        checkpoint_id = checkpoints_mod.resolve_id(root, args.id)
    except checkpoints_mod.CheckpointError as e:
        print(f"checkout: {e}", file=sys.stderr)
        print(f"  known ids: try `pedacito checkpoints {root}`.",
              file=sys.stderr)
        return 2
    files = list(getattr(args, "files", None) or []) or None
    try:
        result = checkpoints_mod.restore_checkpoint(
            root, checkpoint_id, files=files)
    except (checkpoints_mod.CheckpointError, OSError) as e:
        print(f"checkout: {e}", file=sys.stderr)
        return 1
    for rel in result["restored"]:
        print(f"  restored {rel}", file=sys.stderr)
    for rel in result["deleted"]:
        print(f"  deleted  {rel}", file=sys.stderr)
    for rel in result["skipped"]:
        print(f"  skipped  {rel}", file=sys.stderr)
    for rel in result.get("identical") or []:
        print(f"  unchanged {rel} (already byte-identical on disk)", file=sys.stderr)
    print(f"checkout: {result['files']} file(s) restored from "
          f"{checkpoint_id}; head is now {checkpoint_id}", file=sys.stderr)
    if result.get("safety_id"):
        print(f"  safety snapshot: {result['safety_id']}", file=sys.stderr)
    return 0


def _cmd_undo(args) -> int:
    """`pedacito undo`: restore the state immediately before the last run.

    Prefers the checkpoint tree (the active checkpoint's parent). A project
    from before the checkpoint system falls back to its newest backup
    snapshot, exactly like `pedacito restore`.
    """
    root = _root(args)
    if not root.is_dir():
        print(f"undo: no such project directory: {root}", file=sys.stderr)
        return 2
    if getattr(args, "list", False):
        return _cmd_checkpoints(args)
    ok, reason = workspace.check_maintenance_safe(
        root, action="undo", force=bool(getattr(args, "force", False)))
    if not ok:
        print(f"ERROR: {reason}", file=sys.stderr)
        return 2
    result = checkpoints_mod.undo_last_run(root,
                                           force=bool(getattr(args, "force",
                                                              False)))
    if not result.get("ok"):
        if result.get("clobber"):
            print(f"undo refused: {result.get('detail')}", file=sys.stderr)
            print(f"  {result.get('hint')}", file=sys.stderr)
            return 1
        # Old workspaces only have .pedacito/backups/<stamp>/ snapshots.
        snapshots = workspace.list_backups(root)
        if not snapshots:
            print(f"undo: {result.get('detail') or 'nothing to undo.'}",
                  file=sys.stderr)
            return 1
        snapshot = snapshots[0]
        restored = workspace.restore(root, snapshot)
        for rel in restored:
            print(f"  restored {rel}", file=sys.stderr)
        print(f"undo: restored {len(restored)} file(s) from "
              f"{snapshot.name}", file=sys.stderr)
        return 0
    # R2-BUG-08: `restore_checkpoint` copies every file in the snapshot and
    # reports the whole snapshot total as "restored", while also listing the
    # byte-identical files separately -- so a 2-file change in a 13-file
    # project printed 13 "restored" lines and 13 "unchanged" lines. Only the
    # genuinely changed paths deserve a line; unchanged files fold into the
    # one-line summary.
    identical = set(result.get("identical") or [])
    restored = [rel for rel in result["restored"] if rel not in identical]
    for rel in restored:
        print(f"  restored {rel}", file=sys.stderr)
    for rel in result["deleted"]:
        print(f"  deleted  {rel}", file=sys.stderr)
    summary = f"undo: back to {result['undone_to']} " \
              f"({len(restored)} file(s) restored"
    if identical:
        summary += f", {len(identical)} unchanged"
    summary += ")"
    print(summary, file=sys.stderr)
    if result.get("safety_id"):
        print(f"  safety snapshot: {result['safety_id']}", file=sys.stderr)
    return 0


# Recovery CLI presentation. The ASCII codes come from `journal.recover`; the
# cards only localize them, so the library remains the single source of truth
# for what is (and is not) safe.
_RECOVER_STATUS_KEYS = {
    "incomplete": "cli.recover.status.incomplete",
    "torn": "cli.recover.status.torn",
    "corrupt": "cli.recover.status.corrupt",
    "fsync_error": "cli.recover.status.fsync_error",
    "non_durable": "cli.recover.status.non_durable",
    "no_checkpoint": "cli.recover.status.no_checkpoint",
}
_RECOVER_REASON_KEYS = {
    "incomplete": "cli.recover.reason.resume_unavailable",
    "torn": "cli.recover.reason.torn",
    "corrupt": "cli.recover.reason.corrupt",
    "fsync_error": "cli.recover.reason.fsync_error",
    "non_durable": "cli.recover.reason.non_durable",
    "no_checkpoint": "cli.recover.reason.no_checkpoint",
}
_RECOVER_CODE_KEYS = {
    "unknown_action": "cli.recover.codes.unknown_action",
    "no_journal": "cli.recover.codes.no_journal",
    "journal_empty": "cli.recover.codes.journal_empty",
    "terminal": "cli.recover.codes.terminal",
    "journal_not_intact": "cli.recover.codes.journal_not_intact",
    "no_pre_run_boundary": "cli.recover.codes.no_pre_run_boundary",
    "ambiguous_pre_run_boundary": "cli.recover.codes.ambiguous_pre_run_boundary",
    "project_busy": "cli.recover.codes.project_busy",
    "journal_changed_empty": "cli.recover.codes.journal_changed_empty",
    "checkpoint_unverified": "cli.recover.codes.checkpoint_unverified",
    "checkpoint_unbound": "cli.recover.codes.checkpoint_unbound",
    "checkpoint_snapshot_missing": "cli.recover.codes.checkpoint_snapshot_missing",
    "restore_unavailable": "cli.recover.codes.restore_unavailable",
    "restore_failed": "cli.recover.codes.restore_failed",
    "restore_partial": "cli.recover.codes.restore_partial",
    "terminal_not_durable": "cli.recover.codes.terminal_not_durable",
    "cleanup_unavailable": "cli.recover.reason.cleanup",
    "maintenance_blocked": "cli.recover.codes.maintenance_blocked",
}
# A failure after the checkpoint restore began may have written files, so the
# CLI must not print the reassuring "no files were changed" line.
_RECOVER_MAY_HAVE_MUTATED = frozenset({
    "restore_failed", "restore_partial", "terminal_not_durable",
})


def _recover_root(args) -> Path:
    """The project root for a recover command, without creating any state."""
    raw = (getattr(args, "root", None)
           or getattr(args, "project", None) or ".")
    return Path(str(raw)).expanduser().resolve()


def _recover_status_text(status: str) -> str:
    key = _RECOVER_STATUS_KEYS.get(str(status or ""))
    if key:
        return i18n.t(key)
    return i18n.t("cli.recover.status.unknown", status=str(status or ""))


def _recover_candidate_reason(candidate) -> str:
    key = _RECOVER_REASON_KEYS.get(str(candidate.status or ""))
    return i18n.t(key) if key else str(candidate.reason or "")


def _recover_code_reason(result: dict, root: Path) -> str:
    """Localize a `journal.recover` refusal, falling back to its English detail."""
    code = str(result.get("code") or "")
    if code == "resume_unavailable":
        key = _RECOVER_REASON_KEYS.get(str(result.get("status") or ""))
        if key:
            return i18n.t(key)
    key = _RECOVER_CODE_KEYS.get(code)
    if key:
        kwargs: dict = {"project": str(root)}
        if result.get("error") is not None:
            kwargs["error"] = str(result.get("error"))
        if result.get("skipped") is not None:
            kwargs["count"] = result.get("skipped")
        return i18n.t(key, **kwargs)
    detail = str(result.get("detail") or "")
    return detail or i18n.t("cli.recover.codes.unknown")


def _recover_journal_display(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _cmd_recover_list(root: Path) -> int:
    """Read-only list of recovery candidates (never creates or writes state)."""
    from . import journal

    candidates = journal.list_recovery(root)
    if not candidates:
        print(i18n.t("cli.recover.list.empty", project=str(root)))
        return 0
    print(i18n.t("cli.recover.list.header", project=str(root)))
    rollback_ready = False
    for candidate in candidates:
        print()
        if candidate.wal_id:
            print(i18n.t("cli.recover.list.identity", wal_id=candidate.wal_id))
            print(i18n.t("cli.recover.list.title", title=candidate.task_id))
        else:
            print(i18n.t("cli.recover.list.identity_legacy",
                         title=candidate.task_id))
            print(i18n.t("cli.recover.list.legacy_note"))
        print(i18n.t("cli.recover.list.status",
                     status=_recover_status_text(candidate.status)))
        print(i18n.t("cli.recover.list.session",
                     session=candidate.session_id
                     or i18n.t("cli.recover.list.none")))
        print(i18n.t("cli.recover.list.checkpoint",
                     checkpoint=candidate.checkpoint_id
                     or i18n.t("cli.recover.list.none")))
        print(i18n.t("cli.recover.list.journal",
                     journal=_recover_journal_display(root,
                                                      candidate.journal_path)))
        print(i18n.t("cli.recover.list.resume",
                     reason=_recover_candidate_reason(candidate)))
        identity = candidate.wal_id or candidate.task_id
        preview = journal.recover(root, identity, action="rollback",
                                  dry_run=True)
        if preview.get("ok"):
            rollback_ready = True
            print(i18n.t("cli.recover.list.rollback_ready",
                         checkpoint=preview.get("restored_checkpoint")
                         or candidate.checkpoint_id))
        else:
            print(i18n.t("cli.recover.list.rollback_refused",
                         reason=_recover_code_reason(preview, root)))
    if rollback_ready:
        print()
        print(i18n.t("cli.recover.list.hint", project=str(root)))
    return 0


def _cmd_recover(args) -> int:
    """`pedacito recover list|resume|rollback|cleanup` (preview by default).

    Recover never needs a model, config or index. `list` and every preview are
    read-only; only `rollback --apply` mutates files, and then only through the
    journal's project lock, checkpoint ownership checks and a safety snapshot.
    Resume and cleanup always report their refusal instead of pretending.
    """
    from . import journal

    action = str(getattr(args, "recover_action", "") or "").strip().lower()
    root = _recover_root(args)
    if not root.is_dir():
        print(i18n.t("cli.recover.error.project", path=str(root)),
              file=sys.stderr)
        return 2
    if action == "list":
        return _cmd_recover_list(root)

    task_id = str(getattr(args, "task_id", "") or "").strip()
    if not task_id:
        print(i18n.t("cli.recover.error.task_required", action=action),
              file=sys.stderr)
        return 2
    apply = bool(getattr(args, "apply", False))

    # A destructive recovery obeys the same maintenance gate as undo/reset.
    # Preview never takes a lock, so a read-only inspection stays available
    # while another run is active.
    if action == "rollback" and apply:
        try:
            ok, reason = workspace.check_maintenance_safe(
                root, action="recover rollback")
        except Exception as exc:  # noqa: BLE001 - fail closed
            ok, reason = False, f"{type(exc).__name__}: {exc}"
        if not ok:
            blocked = {"code": "maintenance_blocked", "error": reason}
            print(i18n.t("cli.recover.header", action=action, task=task_id,
                         project=str(root)), file=sys.stderr)
            print(i18n.t("cli.recover.refused",
                         reason=_recover_code_reason(blocked, root)),
                  file=sys.stderr)
            print(i18n.t("cli.recover.no_changes"), file=sys.stderr)
            return 1

    result = journal.recover(root, task_id, action=action,
                             dry_run=not apply)
    header = i18n.t("cli.recover.header", action=action, task=task_id,
                    project=str(root))

    if action == "rollback" and result.get("ok"):
        if result.get("dry_run"):
            print(header)
            print(i18n.t("cli.recover.rollback_preview",
                         checkpoint=result.get("restored_checkpoint") or ""))
            print(i18n.t("cli.recover.rollback_safety"))
            print(i18n.t("cli.recover.rollback_apply_hint"))
            return 0
        print(header)
        print(i18n.t("cli.recover.rollback_applied", task=task_id,
                     checkpoint=result.get("restored_checkpoint") or ""))
        if result.get("safety_id"):
            print(i18n.t("cli.recover.safety_snapshot",
                         checkpoint=result["safety_id"]))
        return 0

    # Everything else is a refusal; keep the exit status distinct from usage.
    print(header, file=sys.stderr)
    reason = _recover_code_reason(result, root)
    if action == "resume":
        print(i18n.t("cli.recover.resume_refused", reason=reason),
              file=sys.stderr)
    elif action == "cleanup":
        print(i18n.t("cli.recover.cleanup_refused", reason=reason),
              file=sys.stderr)
    else:
        print(i18n.t("cli.recover.refused", reason=reason), file=sys.stderr)
    if str(result.get("code") or "") in _RECOVER_MAY_HAVE_MUTATED:
        print(i18n.t("cli.recover.incomplete"), file=sys.stderr)
    else:
        print(i18n.t("cli.recover.no_changes"), file=sys.stderr)
    if action == "rollback":
        print(i18n.t("cli.recover.refusal_hint", project=str(root)),
              file=sys.stderr)
    return 1


def _cmd_daemon(args) -> int:
    """`pedacito daemon [start|stop|status|sessions]` (loopback-only)."""
    from . import daemon as daemon_mod

    action = str(getattr(args, "action", "status") or "status").lower()
    json_out = bool(getattr(args, "json", False))
    state_dir = getattr(args, "state_dir", None)
    if action == "status":
        status = daemon_mod.daemon_status(state_dir)
        status.pop("token", None)
        info = status.get("info")
        if isinstance(info, dict):
            info.pop("token", None)
        if json_out:
            print(json.dumps(status, default=str))
            return 0
        if not status.get("running"):
            print("daemon not running")
            return 0
        health = status.get("health") or {}
        print(f"daemon running at {info.get('url') if info else ''} "
              f"(pid {info.get('pid') if info else '?'}, "
              f"sessions {health.get('sessions', 0)}, "
              f"protocol {status.get('protocol_version')})")
        return 0
    if action == "stop":
        info = daemon_mod.read_daemon_info(state_dir)
        if info is None:
            if json_out:
                print(json.dumps({"ok": True, "running": False}))
            else:
                print("daemon not running")
            return 0
        code, body = daemon_mod.daemon_request(
            "POST", "/v1/shutdown", {}, state_dir=state_dir, timeout=3.0)
        acknowledged = code in (200, 202) and bool(
            body.get("stopping") or body.get("ok"))
        # Poll briefly (up to 3s) for the process/health endpoint to exit. The
        # stop request is a success the moment the daemon acknowledges it, so
        # `ok` must not read False just because the exit takes a moment.
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if daemon_mod.read_daemon_info(state_dir) is None:
                break
            time.sleep(0.05)
        stopped = daemon_mod.read_daemon_info(state_dir) is None
        ok = acknowledged or stopped
        if json_out:
            print(json.dumps({"ok": ok, "running": not stopped,
                              "response": body}))
        else:
            print("daemon stopped" if stopped
                  else f"daemon stop requested (status {code})")
        return 0 if ok else 1
    if action == "sessions":
        if daemon_mod.read_daemon_info(state_dir) is None:
            if json_out:
                print(json.dumps({"sessions": []}))
            else:
                print("daemon not running")
            return 0
        code, body = daemon_mod.daemon_request(
            "GET", "/v1/sessions", state_dir=state_dir, timeout=3.0)
        if json_out:
            print(json.dumps(body, default=str))
            return 0 if code == 200 else 1
        if code != 200:
            print(f"daemon error: {body.get('error') or code}",
                  file=sys.stderr)
            return 1
        sessions = body.get("sessions") or []
        if not sessions:
            print("no active sessions")
            return 0
        for ws in sessions:
            branch = ws.get("worktree_branch") or ""
            extra = f" worktree={branch}" if branch else ""
            print(f"{ws.get('session_id')}  {ws.get('state')}  "
                  f"{ws.get('root')}{extra}")
        return 0

    if action != "start":
        print(f"unknown daemon action: {action}", file=sys.stderr)
        return 2
    if daemon_mod.read_daemon_info(state_dir) is not None:
        status = daemon_mod.daemon_status(state_dir)
        info = status.get("info") or {}
        if json_out:
            info.pop("token", None)
            print(json.dumps({"ok": True, "already_running": True,
                              **status}, default=str))
        else:
            print(f"daemon already running at {info.get('url')}")
        return 0
    port = int(getattr(args, "port", 0) or 0)
    if not getattr(args, "foreground", False):
        import subprocess
        cmd = [sys.executable, "-m", "pedacito", "daemon", "start",
               "--foreground"]
        if port:
            cmd += ["--port", str(port)]
        if state_dir:
            cmd += ["--state-dir", str(state_dir)]
        kwargs: dict = {"shell": False, "stdin": subprocess.DEVNULL,
                        "stdout": subprocess.DEVNULL,
                        "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            kwargs["creationflags"] = (0x00000008 | 0x00000200)  # detached
        else:
            kwargs["start_new_session"] = True
        try:
            subprocess.Popen(cmd, **kwargs)
        except OSError as exc:
            print(f"daemon start failed: {exc}", file=sys.stderr)
            return 1
        deadline = time.time() + 8.0
        while time.time() < deadline:
            info = daemon_mod.read_daemon_info(state_dir)
            if info is not None:
                info = dict(info)
                info.pop("token", "")   # the discovery file is the token carrier
                if json_out:
                    print(json.dumps({"ok": True, "running": True, **info},
                                     default=str))
                else:
                    print(f"daemon started at {info.get('url')} "
                          f"(pid {info.get('pid')})")
                return 0
            time.sleep(0.1)
        print("daemon start timed out; no discovery file appeared",
              file=sys.stderr)
        return 1

    server = daemon_mod.DaemonServer(port=port, state_dir=state_dir,
                                     runner=daemon_mod.run_task_in_session)
    info = server.start()
    if json_out:
        payload = dict(info)
        payload.pop("token", None)
        print(json.dumps(payload, default=str))
    else:
        print(f"daemon listening at {info['url']} (pid {info['pid']})")
        print("the bearer token is in the discovery file (daemon.json)")
        print("Ctrl-C stops it.")
    try:
        while not server._stopped.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


def _cmd_schedule(args) -> int:
    """`pedacito schedule list|add|remove|run-once|start`: local cron tasks."""
    from . import scheduler
    from . import sandbox as sandbox_mod

    action = str(getattr(args, "action", "list") or "list")
    json_out = bool(getattr(args, "json", False))
    if action == "list":
        specs = scheduler.load_schedules()
        if json_out:
            print(json.dumps({"schedules": [scheduler.spec_to_dict(s) for s in specs]},
                             ensure_ascii=False))
        else:
            if not specs:
                print("No schedules. Add one with `pedacito schedule add "
                      "--id NAME --cron '0 9 * * 1-5' --task '...'`.")
            for s in specs:
                state = "" if s.enabled else " (disabled)"
                print(f"{s.id}\t{s.cron}\t{s.project}\t{s.task}{state}")
        return 0

    if action == "add":
        spec_id = str(getattr(args, "id", "") or "").strip()
        cron = str(getattr(args, "cron", "") or "").strip()
        task = str(getattr(args, "task", "") or "").strip()
        if not spec_id:
            print("ERROR: --id is required for `schedule add`", file=sys.stderr)
            return 2
        err = scheduler.validate_cron(cron)
        if err:
            print(f"ERROR: {err}", file=sys.stderr)
            return 2
        if not task:
            print("ERROR: --task is required for `schedule add`", file=sys.stderr)
            return 2
        project = Path(getattr(args, "project", None) or ".").expanduser().resolve()
        spec = scheduler.ScheduleSpec(
            id=spec_id, cron=cron, project=project.as_posix(), task=task,
            mode=str(getattr(args, "mode", "auto") or "auto"),
            max_cost_usd=float(getattr(args, "max_cost", 0.50) or 0.0),
            max_minutes=float(getattr(args, "max_minutes", 10.0) or 0.0),
            enabled=True)
        if not scheduler.add_schedule(spec):
            print(f"ERROR: a schedule named '{spec_id}' already exists",
                  file=sys.stderr)
            return 2
        try:
            nxt = scheduler.next_run(cron, datetime.now())
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if json_out:
            print(json.dumps({"added": scheduler.spec_to_dict(spec),
                              "next_run": nxt.isoformat()}, ensure_ascii=False))
        else:
            print(f"Added schedule '{spec_id}' ({cron}); next run {nxt}.")
        return 0

    if action == "remove":
        spec_id = str(getattr(args, "spec_id", "") or getattr(args, "id", "") or "").strip()
        if not spec_id:
            print("ERROR: `schedule remove` needs a schedule id", file=sys.stderr)
            return 2
        if not scheduler.remove_schedule(spec_id):
            print(f"ERROR: no schedule named '{spec_id}'", file=sys.stderr)
            return 2
        if json_out:
            print(json.dumps({"removed": spec_id}))
        else:
            print(f"Removed schedule '{spec_id}'.")
        return 0

    if action == "run-once":
        spec_id = str(getattr(args, "spec_id", "") or "").strip()
        if not spec_id:
            print("ERROR: `schedule run-once` needs a schedule id", file=sys.stderr)
            return 2
        specs = [s for s in scheduler.load_schedules() if s.id == spec_id]
        if not specs:
            print(f"ERROR: no schedule named '{spec_id}'", file=sys.stderr)
            return 2
        cfg = _light_config(args)
        try:
            outcome = scheduler.run_due(specs[0], cfg, datetime.now(),
                                        session_id=spec_id)
        except sandbox_mod.SandboxRefused as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if json_out:
            print(json.dumps(outcome, ensure_ascii=False))
        else:
            print(f"{spec_id}: {outcome['event']} (${outcome['cost_usd']:.4f})")
        return 0 if outcome.get("ok") else 1

    # action == "start"
    cfg = _light_config(args)
    try:
        result = scheduler.run_scheduler(
            cfg, poll_seconds=float(getattr(args, "poll_seconds", 15.0) or 15.0))
    except KeyboardInterrupt:
        result = {"ran": 0}
    if json_out:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"Stopped after {result.get('ran', 0)} run(s).")
    return 0


def _cmd_watch(args) -> int:
    """`pedacito watch [PROJECT] --glob ... -t ...`: debounced file watcher."""
    from . import sandbox as sandbox_mod
    from . import watcher

    json_out = bool(getattr(args, "json", False))
    task = str(getattr(args, "task", "") or "").strip()
    if not task:
        print("ERROR: --task is required for `pedacito watch`", file=sys.stderr)
        return 2
    wait = bool(getattr(args, "wait", False))
    if wait and not getattr(args, "once", False):
        print(i18n.t("cli.watch.wait_requires_once"), file=sys.stderr)
        return 2
    project = Path(getattr(args, "project", None) or ".").expanduser().resolve()
    globs = tuple(getattr(args, "glob", None) or ()) or ("*",)
    rule = watcher.WatchRule(
        id=f"watch_{project.name or 'root'}",
        project=project.as_posix(), patterns=tuple(globs), ignore=(),
        task=task,
        debounce_ms=int(getattr(args, "debounce_ms", 1500) or 1500),
        max_cost_usd=float(getattr(args, "max_cost", 0.50) or 0.0),
        max_minutes=float(getattr(args, "max_minutes", 5.0) or 0.0))
    cfg = _light_config(args)
    try:
        if getattr(args, "once", False):
            result = watcher.watch_once(rule, cfg, wait=wait)
        else:
            result = watcher.run_watcher(rule, cfg)
    except sandbox_mod.SandboxRefused as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if json_out:
        print(json.dumps(result, ensure_ascii=False))
    else:
        if result.get("fired"):
            changed = ", ".join(result.get("changed", [])[:10])
            print(f"fired task ({changed})")
        elif result.get("timed_out"):
            print(i18n.t("cli.watch.timed_out",
                         minutes=float(getattr(args, "max_minutes", 5.0)
                                       or 0.0)))
        else:
            print("no changes")
    return 0


def _session_summary(ws: dict) -> str:
    """A compact human summary of one live session, for `agents attach`."""
    lines = [f"session   {ws.get('session_id') or ''}",
             f"state     {ws.get('state') or ''}"]
    task = str(ws.get("task") or "").strip()
    if task:
        lines.append(f"task      {task}")
    branch = str(ws.get("worktree_branch") or "")
    root = str(ws.get("root") or "")
    lines.append(f"root      {root}" + (f"  (worktree {branch})" if branch else ""))
    prog = ws.get("progress") or {}
    phase = str(prog.get("phase") or "")
    step = int(prog.get("step") or 0)
    max_steps = int(prog.get("max_steps") or 0)
    if phase or step:
        step_s = f"step {step}" + (f"/{max_steps}" if max_steps else "")
        lines.append(f"progress  {phase} {step_s}".rstrip())
    tokens = ws.get("tokens") or {}
    pt = int(tokens.get("prompt") or 0)
    ct = int(tokens.get("completion") or 0)
    tt = int(tokens.get("total") or 0) or (pt + ct)
    lines.append(f"tokens    {pt} in / {ct} out ({tt} total)")
    try:
        cost = float(ws.get("cost_usd") or 0.0)
    except (TypeError, ValueError):
        cost = 0.0
    lines.append(f"cost      ${cost:.4f}")
    changed = [str(f) for f in (ws.get("changed_files") or [])]
    if changed:
        lines.append(f"changed   {', '.join(changed)}")
    error = str(ws.get("error") or "").strip()
    if error:
        lines.append(f"error     {error}")
    return "\n".join(lines)


def _cmd_agents(args) -> int:
    """`pedacito agents [list|attach|steer|cancel|diff] [SESSION_ID]` and its
    `pedacito sessions` alias: supervise live daemon/background sessions."""
    from . import daemon as daemon_mod

    action = str(getattr(args, "action", "list") or "list").lower()
    sid = str(getattr(args, "session_id", "") or "").strip()
    json_out = bool(getattr(args, "json", False))
    if action == "list":
        info = daemon_mod.read_daemon_info()
        if info is None:
            if json_out:
                print(json.dumps({"sessions": []}))
            else:
                print("daemon not running")
            return 0
        code, body = daemon_mod.daemon_request(
            "GET", "/v1/sessions", timeout=3.0)
        sessions = (body.get("sessions") or []) if code == 200 else []
        if json_out:
            print(json.dumps({"sessions": sessions}, default=str))
            return 0 if code == 200 else 1
        if code != 200:
            print(f"daemon error: {body.get('error') or code}",
                  file=sys.stderr)
            return 1
        if not sessions:
            print("no active sessions")
            return 0
        for ws in sessions:
            branch = ws.get("worktree_branch") or ""
            task = str(ws.get("task") or "")[:40]
            extra = f" worktree={branch}" if branch else ""
            print(f"{ws.get('session_id')}  {ws.get('state')}  "
                  f"{ws.get('root')}{extra}  {task}")
        return 0
    if not sid:
        print(f"usage: pedacito agents {action} SESSION_ID", file=sys.stderr)
        return 2
    code = 0
    body: dict = {}
    if action == "attach":
        code, body = daemon_mod.daemon_request(
            "POST", "/v1/sessions",
            {"session_id": sid, "client_id": "cli"}, timeout=3.0)
    elif action == "steer":
        message = str(getattr(args, "message", "") or "").strip()
        if not message:
            print("usage: pedacito agents steer SESSION_ID --message TEXT",
                  file=sys.stderr)
            return 2
        code, body = daemon_mod.daemon_request(
            "POST", f"/v1/sessions/{sid}/steer",
            {"message": message}, timeout=3.0)
    elif action == "cancel":
        code, body = daemon_mod.daemon_request(
            "POST", f"/v1/sessions/{sid}/cancel", {}, timeout=3.0)
    elif action == "diff":
        code, body = daemon_mod.daemon_request(
            "GET", f"/v1/sessions/{sid}/diff", timeout=3.0)
    else:
        print(f"unknown agents action: {action}", file=sys.stderr)
        return 2
    if code == 0:
        print("daemon not running", file=sys.stderr)
        return 1
    if json_out:
        print(json.dumps(body, default=str))
    elif action == "attach":
        if body.get("ok") or body.get("session_id"):
            print(_session_summary(body))
        else:
            print(f"attach {sid}: {body.get('error') or 'failed'}",
                  file=sys.stderr)
    elif action == "diff":
        print(body.get("diff", "") or "(no diff)")
    elif body.get("ok"):
        print(f"{action} {sid}: ok")
    else:
        print(f"{action} {sid}: {body.get('error') or body.get('detail') or 'failed'}",
              file=sys.stderr)
    return 0 if code in (200, 202) else 1


def _submit_background(args, cfg) -> int:
    """`ask`/`auto`/`new --background`: submit the task to the loopback daemon
    (worktree-isolated by default), printing the session id immediately."""
    from . import daemon as daemon_mod
    from . import sandbox
    from . import worktree

    json_out = bool(getattr(args, "json", False))
    root = _root(args)
    if args.cmd == "new":
        root = _new_project_path(getattr(args, "project", root) or root, cfg)
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
    wants_write = bool(getattr(args, "apply", False))
    wants_shell = bool(getattr(cfg, "allow_shell", False))
    if wants_write or wants_shell:
        try:
            sandbox.enforce_unattended_gate(
                cfg, background=True,
                requires_sandbox=bool(wants_shell or wants_write))
        except sandbox.SandboxRefused as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    worktree_name = ""
    if not getattr(args, "no_worktree", False) and args.cmd != "new":
        branch = getattr(args, "worktree_branch", None)
        worktree_name = str(branch) if branch else args.cmd
        try:
            worktree._root(root)
        except worktree.WorktreeError:
            worktree_name = ""          # not a git repo: run in place

    if daemon_mod.read_daemon_info() is None:
        if not getattr(cfg, "daemon_auto_start", False):
            print("ERROR: no daemon is running. Start one with "
                  "`pedacito daemon start`, or set daemon_auto_start = true.",
                  file=sys.stderr)
            return 1
        import subprocess
        cmd = [sys.executable, "-m", "pedacito", "daemon", "start",
               "--foreground"]
        kwargs: dict = {"shell": False, "stdin": subprocess.DEVNULL,
                        "stdout": subprocess.DEVNULL,
                        "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            kwargs["creationflags"] = (0x00000008 | 0x00000200)
        else:
            kwargs["start_new_session"] = True
        try:
            subprocess.Popen(cmd, **kwargs)
        except OSError as exc:
            print(f"daemon start failed: {exc}", file=sys.stderr)
            return 1
        deadline = time.time() + 8.0
        while time.time() < deadline \
                and daemon_mod.read_daemon_info() is None:
            time.sleep(0.1)
    if daemon_mod.read_daemon_info() is None:
        print("ERROR: the daemon did not start in time.", file=sys.stderr)
        return 1

    task = str(getattr(args, "task", "") or "").strip()
    if args.cmd == "new":
        task = task or str(getattr(args, "project", "") or "")

    code, session = daemon_mod.daemon_request(
        "POST", "/v1/sessions",
        {"root": str(root), "worktree": worktree_name,
         "profile": str(getattr(args, "profile", "") or ""),
         "background": True, "client_id": "cli"})
    if code not in (200, 201):
        print(f"ERROR: daemon refused the session: "
              f"{session.get('error') or code}", file=sys.stderr)
        return 1
    sid = session.get("session_id")
    code, body = daemon_mod.daemon_request(
        "POST", f"/v1/sessions/{sid}/prompt",
        {"task": task, "apply": bool(getattr(args, "apply", False)),
         "background": True})
    if code not in (200, 202):
        print(f"ERROR: daemon refused the task: {body.get('error') or code}",
              file=sys.stderr)
        return 1
    if json_out:
        print(json.dumps(
            {"ok": True, "session_id": sid, "state": body.get("state"),
             "root": session.get("root"),
             "worktree_branch": session.get("worktree_branch")},
            default=str))
    else:
        branch = session.get("worktree_branch") or ""
        extra = f" worktree={branch}" if branch else ""
        print(f"background session {sid} started{extra}")
    return 0


def _cmd_serve(args) -> int:
    """`pedacito serve`: start a background dev server and register it."""
    from . import processes
    root = _root(args)
    cfg = _light_config(args)
    command = [c for c in (getattr(args, "command", None) or [])
               if c != "--"]
    if not command:
        print("Usage: pedacito serve --root PROJ [--name NAME] -- COMMAND...",
              file=sys.stderr)
        return 2
    try:
        rec = processes.start(
            root, command, name=getattr(args, "name", "") or "",
            cfg=cfg,
            wait=(args.wait if getattr(args, "wait", None) is not None
                  else cfg.serve_wait))
    except (OSError, ValueError) as e:
        print(f"serve error: {e}", file=sys.stderr)
        return 2
    print(f"{rec['name']} [{rec.get('status')}] pid {rec.get('pid')}")
    if rec.get("url"):
        print(f"url: {rec['url']}")
    print(f"log: {rec['log']}")
    return 0 if rec.get("status") == "running" else 1


def _cmd_procs(args) -> int:
    """`pedacito procs`: list, show logs from, or stop background servers."""
    from . import processes
    root = _root(args)
    action = getattr(args, "action", "list") or "list"
    name = getattr(args, "name", "") or ""
    if action == "list":
        print(processes.render_list(root, all=getattr(args, "all", False)))
        return 0
    if not name:
        print(f"procs {action} needs a process NAME", file=sys.stderr)
        return 2
    if action == "logs":
        print(processes.logs(root, name, tail=args.tail))
        return 0
    if action == "stop":
        print(processes.stop(root, name))
        return 0
    print(f"unknown procs action: {action}", file=sys.stderr)
    return 2


def _cmd_lsp(args) -> int:
    """`pedacito lsp`: definition/references/hover/diagnostics via a server."""
    from . import lsp
    root = _root(args)
    cfg = _light_config(args)
    rel = (args.file or "").replace("\\", "/")
    try:
        rel = Path(rel).resolve().relative_to(root).as_posix()
    except (ValueError, OSError):
        pass
    print(lsp.result(root, cfg, args.op, rel,
                     line=args.line, column=args.column))
    return 0


def _cmd_mcp(args) -> int:
    """`pedacito mcp list`: every tool the named MCP servers expose, with the
    trust flag each call would show or skip."""
    from . import mcp
    cfg = _light_config(args)
    if args.action != "list":
        print(f"unknown mcp action: {args.action}", file=sys.stderr)
        return 2
    servers = mcp.named_servers(cfg)
    if not servers:
        if not getattr(cfg, "enable_mcp", True):
            print("MCP is disabled (config enable_mcp = false).")
            return 0
        print("No named MCP servers. Add [mcp_servers.<name>] tables "
              "(command + args for a stdio server, or url for a Streamable "
              "HTTP one) to the config. A plain mcp_servers command list "
              "serves the legacy `mcp` action instead.")
        return 0
    tools = mcp.list_mcp_tools(cfg)
    if not tools:
        print(f"No tools listed by {len(servers)} server(s): they are down, "
              "slow, or expose none.")
        return 1
    for d in tools:
        line = mcp.compact_line(d)
        if not d["trusted"]:
            line += "   [asks permission]"
        print(line)
    print(f"\n{len(tools)} tool(s) on {len(servers)} server(s). Gather "
          "injects only the tools matching the current task; the model calls "
          "them with the `mcp_call` action.")
    return 0


def _cmd_memory(args) -> int:
    """`pedacito memory`: list, add or forget remembered facts, or
    consolidate the recent session history into a handoff checkpoint."""
    from . import memory
    root = _root(args)
    scope = "global" if args.use_global else "project"
    if getattr(args, "consolidate", False):
        res = memory.consolidate_session(root, _light_config(args))
        print(f"Consolidated session: ~{res['before_tokens']:,} -> "
              f"~{res['after_tokens']:,} tokens")
        print(f"Checkpoint: {res['path']}")
        if res["pinned"]:
            print(f"Pinned {res['pinned']} durable fact(s) to memory.md")
        print()
        print(res["summary"])
        return 0
    if args.add:
        ok, msg = memory.remember(root, args.add, scope=scope)
        print(msg)
        return 0 if ok else 1
    if args.forget:
        n = memory.forget(root, args.forget, scope=scope)
        print(f"forgot {n} line(s)")
        return 0
    rows = memory.entries(root)
    if not rows:
        print("No memory yet. The model saves facts with its `remember` "
              "action; add one with: pedacito memory PROJECT --add \"...\"")
        return 0
    for sc, cat, text in rows:
        print(f"[{sc}/{cat}] {text}")
    return 0


def _cmd_trust(args) -> int:
    """`pedacito trust`: approve this project's `.pedacito.toml` (execution-
    capable settings: hooks, mcp_servers, auto_verify, test_command) and/or its
    `.pedacito/policy.toml` (the trust-gated capability policy)."""
    package_name = getattr(args, "package", None)
    if package_name:
        from . import packages as packages_mod, pkg_manifest
        candidate = Path(package_name).expanduser()
        if not candidate.exists():
            found = next((p for p in packages_mod.list_packages()
                          if p.name == package_name), None)
            if found is None:
                project_root = _root(args)
                found = next((p for p in packages_mod.list_packages(
                    root=project_root / ".pedacito" / "packages")
                    if p.name == package_name), None)
            if found is None:
                print(f"Package not found: {package_name}", file=sys.stderr)
                return 2
            candidate = found.path
        try:
            manifest_path = pkg_manifest.trust_manifest(candidate)
            print(f"Trusted package {manifest_path.parent.name} "
                  f"({manifest_path.parent}).")
            return 0
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    from . import policy as policy_mod
    from .config import EXEC_FIELDS, trust_project, validate_utf8_toml
    root = _root(args)
    cfg_path = find_project_config(root)
    pol_path = policy_mod.policy_path(root)
    if not pol_path.is_file():
        pol_path = None
    if cfg_path is None and pol_path is None:
        print(f"No .pedacito.toml / pedacito.toml and no "
              f".pedacito/policy.toml in {root}; nothing to trust.")
        return 0

    # BUG-04: validate UTF-8 + TOML syntax BEFORE pinning either file as
    # trusted. A UTF-16 (PowerShell `Out-File -Encoding Unicode`) or broken
    # file is refused with exit code 2, never trusted.
    for path in (cfg_path, pol_path):
        if path is None:
            continue
        err = validate_utf8_toml(path)
        if err is not None:
            print(err, file=sys.stderr)
            return 2

    if not args.yes:
        for path in (cfg_path, pol_path):
            if path is None:
                continue
            print(f"{path}:\n")
            print(path.read_text(encoding="utf-8", errors="replace"))
            print()
        if cfg_path is not None:
            print(f"Settings that can run commands: {', '.join(EXEC_FIELDS)}.")
        try:
            ans = input("Trust these file(s) as written? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            ans = ""
        if ans not in ("y", "yes"):
            print("Not trusted.")
            return 1

    for path in (cfg_path, pol_path):
        if path is None:
            continue
        trust_project(path)
        print(f"Trusted {path} (until the file changes).")
    return 0


def _cmd_pkg(args) -> int:
    from dataclasses import asdict
    from . import packages as packages_mod, safety, security
    action = args.action
    root = getattr(args, "root", None)
    scope = getattr(args, "scope", "user")
    try:
        if action == "audit" and scope == "project":
            root = packages_mod._packages_root(
                "project", Path(root).expanduser() if root else Path.cwd())
        # `list`/`reload` keep scope=None when --scope is omitted: the package
        # module then reads the user store AND the current project store. An
        # explicit --scope keeps the old meaning of --root (the store itself
        # for user scope, the project root for project scope).
        if action in ("list", "reload"):
            root = Path(root).expanduser() if root else None
        if action == "install":
            result = packages_mod.install_package(
                args.source, scope=scope, root=root, trust=args.trust,
                dry_run=args.dry_run)
            payload = asdict(result)
            payload["path"] = result.path.as_posix()
        elif action == "uninstall":
            if args.dry_run:
                container = packages_mod._packages_root(scope, root)
                result = any(item.name == args.name for item in
                             packages_mod.list_packages(root=container))
                payload = {"removed": False, "would_remove": result,
                           "name": args.name}
            else:
                result = packages_mod.uninstall_package(
                    args.name, scope=scope, root=root)
                payload = {"removed": result, "name": args.name}
        elif action == "list":
            payload = []
            for item in packages_mod.list_packages(root=root, scope=scope):
                entry = asdict(item)
                entry["path"] = item.path.as_posix()
                payload.append(entry)
        elif action == "audit":
            report = packages_mod.audit_package(args.target, root=root)
            payload = asdict(report)
        else:
            payload = [asdict(item) | {"path": item.path.as_posix()}
                       for item in packages_mod.reload_packages(
                           root=root, scope=scope)]
        safe_payload = safety.redact(json.dumps(payload, default=str))
        if args.json:
            print(safe_payload)
        else:
            if action in ("list", "reload"):
                rows = payload
                if not rows:
                    print("No packages installed.")
                for row in rows:
                    where = (f" ({row['scope']})"
                             if row.get("scope") else "")
                    print(f"{row.get('name')} {row.get('version')} "
                          f"[{row.get('kind')}] "
                          f"{'trusted' if row.get('trusted') else 'untrusted'}"
                          f"{where}")
                starters = packages_mod.list_starter_packs()
                if starters:
                    print(i18n.t(
                        "cli.pkg.starter_packs",
                        names=", ".join(str(pack) for pack in starters)))
            elif action == "audit":
                print(f"{payload['name']} {payload['version']}: "
                      f"{payload['risk_level']} risk, "
                      f"{'trusted' if payload['trusted'] else 'untrusted'}")
                for warning in payload["warnings"]:
                    print(f"- {warning}")
            elif action == "uninstall":
                if args.dry_run:
                    print("Would remove package." if payload["would_remove"]
                          else "Package not installed.")
                else:
                    print("Package removed." if payload["removed"]
                          else "Package not installed.")
            else:
                print(f"{'Would install' if args.dry_run else 'Installed'} "
                      f"{payload['name']} {payload['version']} at "
                      f"{payload['path']}")
        return 0
    except (OSError, ValueError, security.SecurityError) as exc:
        print(safety.redact(str(exc)), file=sys.stderr)
        return 2


def _cmd_tests(args) -> int:
    """`pedacito tests`: the detected test command and, for given files, the
    tests a change to them can break."""
    from . import testsel
    root = _root(args)
    cfg = _light_config(args)
    cmd = testsel.detect_test_command(root, cfg)
    print(f"test command: {cmd or '(none detected; set test_command)'}")
    if args.files:
        idx = index_mod.Index.load(root)
        if idx is None:
            print("No index yet; run `pedacito index` first.")
            return 1
        rels = [idx.resolve_file(f) or f for f in args.files]
        picked = testsel.impacted_tests(idx, rels)
        if not picked:
            print("no linked tests found")
        for t, why in picked:
            print(f"  {t}  ({why})")
        narrowed, did = testsel.narrow_command(cmd, [t for t, _ in picked],
                                               changed=rels) \
            if cmd else ("", False)
        if cmd and did:
            print(f"narrowed: {narrowed}")
    return 0


def _bench_current_root(args) -> Path:
    """The project whose sibling `benchmarks/` folder is the default."""
    if getattr(args, "root", None):
        return Path(args.root).expanduser().resolve()
    return Path.cwd().resolve()


def _bench_result_ok(result) -> bool:
    return bool(result.rubric.ok and result.model_tests.ok)


def _bench_summary(result) -> str:
    """A clean scorecard for one finished benchmark run."""
    ok = _bench_result_ok(result)
    tokens = int(result.stats.get("total_tokens", 0) or 0)
    calls = int(result.stats.get("calls", 0) or 0)
    lines = [
        f"BENCHMARK: {result.benchmark_id} -- {result.title}",
        f"  profile: {result.profile}   model: {result.model or '(unset)'}",
        (f"  model tests: {result.model_tests.passed}/"
         f"{result.model_tests.total}"
         + ("" if result.model_tests.ran else " (none generated)")),
        (f"  holdout rubric: {result.rubric.passed}/"
         f"{result.rubric.total} checks"),
        (f"  tokens: {tokens:,}   calls: {calls}   "
         f"duration: {result.duration:.1f}s"),
        f"  project: {result.project_dir}",
        f"  report: {result.report_path}",
        f"  RESULT: {'PASS' if ok else 'FAIL'}",
    ]
    short = result.shortcomings
    if short:
        lines.append("  shortcomings:")
        lines += [f"    - {item}" for item in short[:8]]
        if len(short) > 8:
            lines.append(f"    - ... and {len(short) - 8} more")
    return "\n".join(lines)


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


def _cmd_bench_compare(args) -> int:
    """`pedacito bench compare BASELINE CURRENT`: the scorecard gate. Exit 0
    for a pass, 1 for a regression, 2 for an invalid or incomparable pair."""
    import json

    from . import evalrun

    paths = list(getattr(args, "bench_args", []) or [])
    if len(paths) != 2:
        print(i18n.t("cli.bench.compare.usage"), file=sys.stderr)
        return 2
    cards = []
    for path in paths:
        try:
            cards.append(json.loads(Path(path).read_text(encoding="utf-8"),
                                    parse_constant=_reject_nonfinite))
        except (OSError, ValueError) as e:
            print(i18n.t("cli.bench.compare.unreadable", path=path,
                         error=str(e)), file=sys.stderr)
            return 2
    notes: list[str] = []
    tolerance = 0.0 if getattr(args, "strict", False) \
        else float(getattr(args, "tolerance", 1.0))
    try:
        regressions, improvements = evalrun.compare_scorecards(
            cards[0], cards[1],
            max_prompt_growth=float(getattr(args, "max_prompt_growth", 0.0)),
            max_time_growth=float(getattr(args, "max_time_growth", 0.50)),
            pass_tolerance=tolerance,
            notes=notes)
    except evalrun.ScorecardError as e:
        print(i18n.t("cli.bench.compare.incomparable", message=str(e)),
              file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({
            "result": "regression" if regressions else "pass",
            "regressions": regressions, "improvements": improvements,
            "notes": notes,
        }, indent=2, ensure_ascii=False))
    else:
        print(evalrun.render_compare(regressions, improvements, notes))
    return 1 if regressions else 0


def _cmd_bench(args) -> int:
    """`pedacito bench`: run the built-in diagnostic benchmarks and holdout."""
    import json

    from . import benchmarks

    wanted_compare = str(args.benchmark or "").strip() == "compare"
    if wanted_compare:
        return _cmd_bench_compare(args)
    if getattr(args, "bench_args", None):
        print(i18n.t("cli.bench.extra_args"), file=sys.stderr)
        return 2

    if args.list:
        rows = benchmarks.list_benchmarks()
        if args.json:
            print(json.dumps({"benchmarks": rows}, indent=2,
                             ensure_ascii=False))
        else:
            for row in rows:
                print(f"{row['id']}  [{row['checks']} checks]  "
                      f"{row['category']}")
                print(f"  {row['title']}")
                print("  deliverables: " + ", ".join(row["deliverables"]))
        return 0

    if args.recent:
        cfg = _light_config(args)
        base = (Path(args.out_dir).expanduser() if args.out_dir else
                benchmarks.default_benchmarks_root(
                    cfg, current_root=_bench_current_root(args)))
        runs = benchmarks.recent_runs(base)
        if args.json:
            print(json.dumps({"base_dir": str(base), "recent": runs},
                             indent=2, ensure_ascii=False, default=str))
        elif not runs:
            print(f"No benchmark runs under {base}.")
        else:
            print(f"Recent benchmark runs under {base}:")
            for run in runs:
                stamp = str(run.get("started_at") or "")[:19]
                score = str(run.get("score") or "")
                print(f"  {stamp}  {run.get('benchmark_id', '')}  "
                      f"profile={run.get('profile', '')}  {score}")
                print(f"    report: {run.get('report_path', '')}")
        return 0

    cfg = _config(args)
    current_root = _bench_current_root(args)
    base = (Path(args.out_dir).expanduser() if args.out_dir else
            benchmarks.default_benchmarks_root(cfg, current_root=current_root))
    wanted = str(args.benchmark or "").strip()
    if wanted in ("", "all"):
        ids = list(benchmarks.BENCHMARKS)
    else:
        ids = [wanted]
    limit = max(1, int(getattr(args, "model_timeout", 180) or 180))
    holdout = max(1, int(getattr(args, "holdout_timeout", 180) or 180))

    def log(line: str) -> None:
        print(line, file=sys.stderr, flush=True)

    results = []
    for i, benchmark_id in enumerate(ids, 1):
        if len(ids) > 1:
            log(f"=== Benchmark {i}/{len(ids)}: {benchmark_id} ===")
        results.append(benchmarks.run_benchmark(
            profile=getattr(args, "profile", "") or "",
            benchmark_id=benchmark_id, base_dir=base, cfg=cfg,
            current_root=current_root,
            model_timeout=limit, holdout_timeout=holdout, log=log))

    if args.json:
        runs = []
        for result in results:
            data = result.to_dict(include_report=False)
            data["ok"] = _bench_result_ok(result)
            runs.append(data)
        if len(ids) == 1:
            print(json.dumps(runs[0], indent=2, ensure_ascii=False,
                             default=str))
        else:
            passed = sum(1 for row in runs if row["ok"])
            print(json.dumps({
                "benchmark": "all",
                "ok": passed == len(runs),
                "count": len(runs),
                "passed": passed,
                "failed": len(runs) - passed,
                "runs": runs,
            }, indent=2, ensure_ascii=False, default=str))
    else:
        for n, result in enumerate(results):
            if n:
                print()
            print(_bench_summary(result))
        if len(results) > 1:
            passed = sum(1 for r in results if _bench_result_ok(r))
            verdict = "PASS" if passed == len(results) else "FAIL"
            print(f"\nOVERALL: {passed}/{len(results)} benchmarks PASS "
                  f"({verdict})")

    if args.strict and not all(_bench_result_ok(r) for r in results):
        return 1
    return 0


def _cmd_webcheck(args) -> int:
    """`pedacito webcheck`: static cross-file contract checks for web
    projects (DOM ids, ESM behind classic scripts, duplicate globals,
    undeclared imports, undefined members). Findings go to stdout in the
    usual `rel:line: message` shape; the exit code gates on them."""
    from . import webcheck
    root = _root(args)
    files = [Path(f).as_posix() for f in args.files] if args.files else None
    found = webcheck.run(root, files=files)
    if not found:
        print("no web contract problems found (looked at every .html/.js "
              "outside node_modules and friends)")
        return 0
    for f in found:
        print(f)
    print(f"{len(found)} finding(s); re-run after fixing to confirm")
    return 1


def _cmd_domcheck(args) -> int:
    """`pedacito domcheck`: the headless DOM smoke check. Loads the entry
    page in headless Chromium (Playwright), proves the module graph mounts,
    and reports page errors, failed loads, and unbound controls. With
    --baseline it also diffs the mounted surface against an earlier
    --snapshot (the BUG-216 regression shape). Explicit invocation is the
    consent to run project code; the in-run gate needs verify_dom AND
    allow_shell. Exit: 0 clean, 1 error findings, 2 could not run."""
    from . import domcheck
    root = _root(args)
    cfg = _light_config(args)
    entry = args.entry or getattr(cfg, "dom_entry", "") or ""
    timeout = args.timeout or int(getattr(cfg, "dom_timeout", 45) or 45)
    baseline = None
    if args.baseline:
        baseline = domcheck.load_snapshot(args.baseline)
        if baseline is None:
            print(f"domcheck: cannot read baseline snapshot {args.baseline}",
                  file=sys.stderr)
            return 2
    res = domcheck.check(root, entry=entry, timeout=timeout, baseline=baseline)
    if res.error:
        print(f"domcheck: {res.error}", file=sys.stderr)
        return 2
    print(f"entry: {res.entry}")
    if args.snapshot:
        domcheck.save_snapshot(args.snapshot, res.snapshot or {})
        print(f"snapshot saved: {args.snapshot}")
    if baseline is not None and not any(
            f.kind == "mount_regression" for f in res.findings):
        print("domcheck: ok (unchanged vs baseline)")
    if not res.findings:
        print("no DOM problems found (page loaded, module graph mounted, "
              "controls bound)")
        return 0
    for f in res.findings:
        print(f)
    errs = sum(1 for f in res.findings if f.severity == "error")
    print(f"{len(res.findings)} finding(s), {errs} error(s); "
          "re-run after fixing to confirm")
    return 1 if errs else 0


_SKILL_ACTIONS = ("list", "show", "add", "create", "draft", "rm", "delete")


def _cmd_skills(args) -> int:
    """`pedacito skills`: list, show, add, draft or rm skills.

    list (default) prints every skill with its scope badge; show prints one
    skill's triggers and body; add writes a custom skill from flags; draft
    asks the active model to write one from a sentence; rm deletes a custom
    skill (built-ins are immutable). --global targets the user library."""
    from . import skills
    words = list(getattr(args, "words", []) or [])
    action = "list"
    if words and words[0].lower() in _SKILL_ACTIONS:
        action = words.pop(0).lower()
    name, prompt = "", ""
    if action in ("show", "add", "create", "rm", "delete"):
        if not words:
            print(f"Usage: pedacito skills {action} NAME [PROJECT]",
                  file=sys.stderr)
            return 2
        name = words.pop(0)
    elif action == "draft":
        # The prompt is one quoted argument (like NAME for the other actions);
        # any remaining words are the project path.
        prompt = words.pop(0).strip() if words else ""
        if not prompt:
            print('Usage: pedacito skills draft "what the skill should teach"',
                  file=sys.stderr)
            return 2
    # `pedacito skills PROJ` (no action) still lists that project's skills.
    args.paths = words or ["."]
    root = _root(args)
    scope = "user" if getattr(args, "use_global", False) else "project"
    cfg = _light_config(args)

    if action == "list":
        for row in skills.list_skills(root, cfg):
            print(f"{row['name']:<28} [{row['scope']:<7}] "
                  f"{row['description']}")
        return 0

    if action == "show":
        found = skills._scan(root, cfg)
        key = name.strip().lower()
        if key not in found:
            print(f"No skill named '{name}'. Available: "
                  f"{', '.join(sorted(found))}", file=sys.stderr)
            return 1
        info = found[key]
        print(f"{key}  [{skills._scope_of(info, root)}]")
        print(f"description: {info['description']}")
        print(f"triggers: {', '.join(info.get('triggers') or []) or '(none)'}")
        print(f"source: {info['source']}")
        print()
        print(info["body"].strip())
        return 0

    if action in ("add", "create"):
        triggers = [t.strip() for t in (args.triggers or "").split(",")
                    if t.strip()]
        try:
            path = skills.save_skill(
                root, name=name, description=args.description or "",
                triggers=triggers, body=args.body or "", scope=scope)
        except ValueError as e:
            print(f"skills add: {e}", file=sys.stderr)
            return 2
        print(f"Saved skill '{name}' ({scope}) -> {path}")
        return 0

    if action == "draft":
        try:
            model_cfg = _config(args)
        except ConfigError as e:
            print(f"skills draft needs a configured model: {e}",
                  file=sys.stderr)
            return 2
        client = LLMClient(model_cfg)
        try:
            draft = skills.draft_skill_with_llm(client, prompt)
            path = skills.save_skill(root, scope=scope, **draft)
        except (LLMError, ValueError) as e:
            print(f"skills draft: {e}", file=sys.stderr)
            return 1
        print(f"Drafted skill '{draft['name']}' ({scope}) -> {path}")
        print(f"  {draft['description']}")
        print(f"  triggers: {', '.join(draft['triggers'])}")
        return 0

    # rm / delete
    try:
        deleted = skills.delete_skill(root, name, scope=scope)
    except ValueError as e:
        print(f"skills rm: {e}", file=sys.stderr)
        return 2
    if deleted:
        print(f"Deleted skill '{name}' ({scope}).")
        return 0
    if name.strip().lower() in skills.BUILTIN_SKILLS:
        print(f"'{name}' is a built-in skill and cannot be deleted.",
              file=sys.stderr)
    else:
        print(f"No {scope} skill named '{name}' to delete.", file=sys.stderr)
    return 1


def _cmd_rename(args) -> int:
    """`pedacito rename <old> <new>`: the deterministic symbol rename.
    Zero LLM tokens: Python identifiers move through the real tokenizer,
    tree-sitter languages through their identifier nodes (so a string literal
    or comment that merely contains the old name survives), and every changed
    file passes the AST syntax gate BEFORE anything is written. --strings
    additionally moves whole-word occurrences inside string literals (test
    labels, docs); --include-labels moves only test-label strings; comments
    are never touched. Default is a dry-run diff preview; --apply writes,
    snapshotting the originals under .pedacito/backups/ so `pedacito restore`
    can undo the run."""
    from . import fileio, refactor
    root = _root(args)
    state = {"dir": None}

    def _snapshot_before_write(rel: str, path: Path):
        if state["dir"] is None:
            state["dir"] = workspace.new_backup_dir(root, unique=True)
        fileio.backup_copy(path, state["dir"] / rel)
        return None

    # BUG-02: `rename --apply` is a write. Plan mode (`permission_mode =
    # "plan"`), `approval_policy = "never"`, and trusted `[paths].deny` rules
    # must all block it BEFORE anything is written -- the deterministic rename
    # engine otherwise sailed straight past the policy engine that `ask
    # --apply` already honours.
    cfg = None
    if args.apply:
        try:
            cfg = load_config(root=root, explicit=getattr(args, "config", None),
                              profile=getattr(args, "profile", None),
                              require_hardware=False, warn_budgets=False,
                              upgrade_user_config=False)
        except ConfigError as e:
            print(f"rename refused: cannot load config to check policy: {e}",
                  file=sys.stderr)
            return 1
        from . import policy as policy_mod

        def _denied(target: str) -> str | None:
            try:
                d = policy_mod.enforce(cfg, "write", target, root=root)
            except Exception as e:
                return f"denied by policy (policy:error): policy evaluation error: {e}"
            if d is not None and d.decision == "deny":
                return f"denied by policy ({d.matched_rule}): {d.reason}"
            return None

        coarse = _denied(args.old)
        if coarse is not None:
            print(coarse, file=sys.stderr)
            return 1

        # Plan first (dry run) so `[paths].deny` can gate every candidate file
        # path before a single byte is written, not just the coarse target.
        plan = refactor.rename_symbol_across_project(
            root, args.old, args.new, scope_file=args.file or None,
            dry_run=True,
            include_strings=bool(getattr(args, "strings", False)),
            include_labels=bool(getattr(args, "include_labels", False)))
        if not plan["ok"]:
            print(f"rename refused: {plan.get('error', 'unknown failure')}",
                  file=sys.stderr)
            return 2
        for rel in plan.get("files_modified", []):
            denied = _denied(rel)
            if denied is not None:
                print(denied, file=sys.stderr)
                return 1

    if args.apply:
        # Record the exact pre-rename workspace so `pedacito undo` restores it
        # (a stale head would otherwise make Undo revert to before an earlier
        # task, losing the rename's own baseline).
        try:
            checkpoints_mod.ensure_pre_run_checkpoint(
                root, f"baseline before rename {args.old} -> {args.new}",
                mode="manual")
        except Exception as e:
            print(f"rename: pre-run checkpoint skipped: {e}", file=sys.stderr)

    res = refactor.rename_symbol_across_project(
        root, args.old, args.new, scope_file=args.file or None,
        dry_run=not args.apply,
        before_write=_snapshot_before_write if args.apply else None,
        include_strings=bool(getattr(args, "strings", False)),
        include_labels=bool(getattr(args, "include_labels", False)))
    if not res["ok"]:
        print(f"rename refused: {res.get('error', 'unknown failure')}",
              file=sys.stderr)
        return 2
    if not res["files_modified"]:
        print(f"no exact identifier `{args.old}` found in the "
              f"{'scoped' if args.file else 'project'} source; nothing "
              "renamed.")
        if res.get("skipped"):
            print("skipped: " + "; ".join(res["skipped"][:8]))
        return 0
    verb = "renamed" if args.apply else "would rename"
    strings_note = ""
    if getattr(args, "strings", False) and res.get("string_replacements"):
        strings_note = (f" ({res['string_replacements']} inside string "
                        "literals)")
    elif getattr(args, "include_labels", False) \
            and res.get("label_replacements"):
        strings_note = (f" ({res['label_replacements']} inside test-label "
                        "strings)")
    print(f"{verb} `{args.old}` -> `{args.new}`: "
          f"{res['total_replacements']}{strings_note} occurrence(s) in "
          f"{len(res['files_modified'])} file(s)")
    for rel in res["files_modified"]:
        print(f"  {rel}: {res['per_file'].get(rel, 0)} replacement(s)")
    for w in res.get("warnings", []):
        print(f"  warning: {w}")
    for s in res.get("skipped", [])[:8]:
        print(f"  not checked: {s}")
    if res.get("not_renamed"):
        listed = "; ".join(res["not_renamed"][:8])
        more = f", +{len(res['not_renamed']) - 8} more" \
            if len(res["not_renamed"]) > 8 else ""
        print(f"  not renamed (ambiguous or bound to another type): "
              f"{listed}{more}")
    if res.get("string_matches"):
        if getattr(args, "strings", False):
            print(f"  note: {len(res['string_matches'])} string literal(s) "
                  f"still name `{args.old}` (skipped files or non-whole-word "
                  "matches):")
        else:
            print(f"  note: {len(res['string_matches'])} string literal(s) "
                  f"still name `{args.old}` (test labels, docs); the rename "
                  "leaves strings untouched by default -- update them if "
                  "they name the API, or rerun with --include-labels (test "
                  "labels only) / --strings (all strings):")
        for sm in res["string_matches"][:8]:
            print(f"    {sm}")
    if not args.apply:
        for rel in res["files_modified"]:
            diff = res["diffs"].get(rel, "")
            if diff:
                print()
                print(diff.rstrip())
        print("\n(dry run: nothing written; add --apply to write)")
    else:
        # TECHNIQUES.md #26: applied files are re-indexed in place so the next
        # search does not answer from a stale symbol table. The CLI rename path
        # wrote the files and stopped, leaving the index naming the old
        # identifier until some later `ask` happened to refresh it (BUG-1015).
        # No model and no rebuild: one re-chunk per changed file.
        try:
            from . import index as index_mod
            from .config import Config
            idx = index_mod.Index.load(root)
            if idx is not None:
                cfg = Config()
                cfg.log_events = False
                cfg.log_sessions = False
                for rel in res["files_modified"]:
                    index_mod.reindex_file(idx, rel, cfg, save=False)
                idx.save()
                print(f"index refreshed in place: {len(res['files_modified'])} "
                      "file(s)")
        except Exception as e:                 # a stale index is not fatal
            print(f"index refresh skipped: {e}", file=sys.stderr)
        if state["dir"] is not None:
            print(f"\noriginals snapshotted under {state['dir']}; "
                  "`pedacito restore` undoes the rename.")
        try:
            checkpoints_mod.create_checkpoint(
                root, f"rename {args.old} -> {args.new}", mode="manual")
        except Exception as e:
            print(f"rename: post-run checkpoint skipped: {e}", file=sys.stderr)
        _rename_docs_advisory(root, args.old)
    return 0


def _codemod_fail(message: str, code: int = 1) -> int:
    """Print a codemod refusal on stderr and return its exit code."""
    print(i18n.t("cli.codemod.refused", error=message), file=sys.stderr)
    return code


def _print_codemod_result(result, recipe: str, *, applied: bool,
                          root: Path) -> int:
    """Print one codemod result as a bounded human report."""
    if not result.ok:
        return _codemod_fail(result.error or i18n.t("cli.codemod.unknown"))
    if not result.changed:
        detail = "; ".join(result.warnings) or i18n.t("cli.codemod.no_change")
        print(i18n.t("cli.codemod.noop", recipe=recipe, detail=detail))
        return 0
    header = ("cli.codemod.apply.header" if applied
              else "cli.codemod.preview.header")
    print(i18n.t(header, recipe=recipe, project=str(root)))
    print(i18n.t("cli.codemod.changed", count=len(result.changed),
                 files=", ".join(result.changed)))
    if result.warnings:
        print(i18n.t("cli.codemod.warnings",
                     warnings="; ".join(result.warnings)))
    for rel in result.changed:
        diff = result.diffs.get(rel, "")
        if diff:
            print()
            print(diff.rstrip())
    if not applied:
        print(i18n.t("cli.codemod.preview_note"))
    else:
        print(i18n.t("cli.codemod.apply_note"))
    return 0


def _cmd_codemod(args) -> int:
    """`pedacito codemod`: list, preview or apply a deterministic recipe.

    `preview` is the default action. It never writes: no index build, backup,
    checkpoint or source mutation happens. `apply` loads config, checks
    allow_write, policy and sensitive/protected paths for every file the
    preview would touch, snapshots through `codemod.apply`'s one atomic
    transaction, and refreshes an existing index in place (no model call).
    Recipe ids and files are validated by `pedacito.codemod` through
    `security.resolve_safe_path`; `--option KEY=VALUE` is parsed as data and
    never reaches a shell or subprocess.
    """
    from . import codemod as codemod_mod

    action = str(getattr(args, "codemod_action", "") or "preview").lower()
    root = _root(args)
    if action == "list":
        recipes = codemod_mod.list_recipes()
        print(i18n.t("cli.codemod.list.header", count=len(recipes)))
        for recipe in recipes:
            options = ", ".join(
                (o["name"] + "*") if o.get("required") else o["name"]
                for o in recipe.get("options") or ()) or i18n.t(
                    "cli.codemod.list.none")
            print(i18n.t(
                "cli.codemod.list.item", recipe=recipe["id"],
                status=recipe["status"], title=recipe["title"],
                symbol=recipe.get("symbol", "ignored"), options=options,
                languages=", ".join(recipe.get("languages") or ())))
        print(i18n.t("cli.codemod.list.hint"))
        return 0

    try:
        options = codemod_mod.parse_option_pairs(
            getattr(args, "option", None) or ())
    except ValueError as exc:
        print(i18n.t("cli.codemod.bad_option", error=str(exc)),
              file=sys.stderr)
        return 2
    recipe = str(getattr(args, "recipe", "") or "").strip()
    file = str(getattr(args, "file", "") or "").strip()
    if not recipe:
        print(i18n.t("cli.codemod.need_recipe"), file=sys.stderr)
        return 2
    if not file:
        print(i18n.t("cli.codemod.need_file"), file=sys.stderr)
        return 2
    try:
        cfg = _light_config(args)
    except ConfigError as exc:
        print(i18n.t("cli.config_error", message=str(exc)), file=sys.stderr)
        return 2
    index = None
    try:
        index = index_mod.Index.load(root)
    except Exception:
        index = None
    request = codemod_mod.CodemodRequest(
        recipe=recipe, file=file, symbol=str(getattr(args, "symbol", "") or ""),
        options=options)

    if action == "preview":
        result = codemod_mod.preview(root, request, index=index, cfg=cfg)
        return _print_codemod_result(result, recipe, applied=False, root=root)

    # `--allow-write` is the explicit CLI opt-in for this one apply, matching
    # `ask --apply`; safe mode still wins and keeps the command read-only.
    if (getattr(args, "allow_write", False)
            and not getattr(cfg, "safe_mode", False)):
        cfg.allow_write = True
        cfg.sources["allow_write"] = "--allow-write"
    if not getattr(cfg, "allow_write", False):
        return _codemod_fail(i18n.t("cli.codemod.denied_write"))
    ok, reason = workspace.check_maintenance_safe(
        root, action="codemod apply")
    if not ok:
        return _codemod_fail(reason)
    prepared = codemod_mod.preview(root, request, index=index, cfg=cfg)
    if not prepared.ok:
        return _print_codemod_result(prepared, recipe, applied=True, root=root)
    from . import policy as policy_mod
    from . import safety, security

    def _gate(rel: str, _path: Path) -> str | None:
        try:
            decision = policy_mod.enforce(cfg, "write", rel, root=root)
        except Exception as exc:
            return i18n.t("cli.codemod.policy_error", error=str(exc))
        if decision is not None and decision.decision == "deny":
            return i18n.t(
                "cli.codemod.policy_denied", rule=decision.matched_rule,
                reason=decision.reason)
        allowed, sensitive_error = security.check_sensitive_write(
            root, rel, action="codemod apply",
            policy=getattr(cfg, "policy", None))
        if not allowed:
            return sensitive_error
        return safety.is_protected(rel, cfg, write=True) or None

    for rel in prepared.changed:
        refusal = _gate(rel, root / rel)
        if refusal:
            return _codemod_fail(refusal)
    try:
        checkpoints_mod.ensure_pre_run_checkpoint(
            root, f"baseline before codemod {recipe}", mode="manual")
    except Exception as exc:
        print(i18n.t("cli.codemod.checkpoint_skipped", error=str(exc)),
              file=sys.stderr)
    result = codemod_mod.apply(
        root, request, index=index, cfg=cfg, before_write=_gate)
    code = _print_codemod_result(result, recipe, applied=True, root=root)
    if code != 0 or not result.changed:
        return code
    # A stale index would answer later searches from the pre-codemod source.
    # This is a local re-chunk of the changed files only: no model, no rebuild.
    try:
        live = index_mod.Index.load(root)
        if live is not None:
            refresh = Config()
            refresh.log_events = False
            refresh.log_sessions = False
            for rel in result.changed:
                if (root / rel).is_file():
                    index_mod.reindex_file(live, rel, refresh, save=False)
                else:
                    # move_file deletes its source; drop that entry instead
                    # of trying to re-index a path that no longer exists.
                    live.forget(rel)
            live.save()
            print(i18n.t("cli.codemod.index_refreshed",
                         count=len(result.changed)))
    except Exception as exc:                 # a stale index is not fatal
        print(i18n.t("cli.codemod.index_skipped", error=str(exc)),
              file=sys.stderr)
    try:
        checkpoints_mod.create_checkpoint(
            root, f"codemod {recipe}", mode="manual")
    except Exception as exc:
        print(i18n.t("cli.codemod.checkpoint_skipped", error=str(exc)),
              file=sys.stderr)
    return 0


def _rename_docs_advisory(root: Path, old: str) -> None:
    """One-line advisory when unindexed Markdown docs still name `old`.

    The deterministic rename covers indexed source; docs (.md) outside the
    index are not rewritten, so a leftover reference there is a silent break
    in the README/plan until someone reads it. Best-effort: never fatal."""
    if not old:
        return
    try:
        root = Path(root)
        if not root.is_dir():
            return
        hits: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in {".git", ".pedacito", ".venv", "venv",
                             "node_modules", "__pycache__"}
                and not d.startswith("."))
            for name in sorted(filenames):
                if not name.lower().endswith((".md", ".mdx")):
                    continue
                p = Path(dirpath) / name
                try:
                    if p.stat().st_size > 2_000_000:
                        continue
                    text = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if old in text:
                    hits.append(p.relative_to(root).as_posix())
        if hits:
            listed = ", ".join(hits[:4])
            more = f" (+{len(hits) - 4} more)" if len(hits) > 4 else ""
            print(f"note: unindexed docs still mention `{old}`: {listed}{more}",
                  file=sys.stderr)
    except Exception:
        pass


def _cmd_rpc(args, cfg, client, idx, root, locals_ref, run, save_checkpoint,
             elog, *, acp: bool = False) -> int:
    """`pedacito rpc` / `pedacito chat --rpc`: the bidirectional JSONL-RPC
    loop over stdio (protocol in `pedacito/rpc.py`). The project index, the
    model profiles and the session ledger stay warm between requests; every
    stdout byte is one JSON event and every human-facing line goes to stderr,
    so an editor or another agent can drive this process without parsing
    prose. Clients can `ask`, `steer` a running task at its next step
    boundary, answer `permission_request` events, `cancel` without killing
    the session, and switch profiles in place. `pedacito acp` calls this with
    ``acp=True`` so the Agent Client Protocol bridge drives the same engine
    wiring and only changes the wire format (see `pedacito/acp.py`)."""
    from . import explain as explain_mod
    from . import rpc as rpc_mod
    from . import security

    server_box: dict = {}

    def _tag():
        s = server_box.get("s")
        return s._tag_for(None) if s is not None else None

    real_stdout = getattr(args, "_protocol_out", None) or sys.stdout
    out = None if acp else rpc_mod.RpcOut(
        real_stdout, _tag,
        id_tag=lambda: (server_box["s"]._id_for(None)
                        if "s" in server_box else None))
    if out is not None:
        elog.tee = out
    sys.stdout = sys.stderr   # anything that forgets to say stderr still
                              # cannot corrupt the JSONL stream

    locked = {"done": False}

    def _ensure_lock():
        """Take the run lock the first time a request asks for writes, and
        keep it until the process exits (same lock `ask --apply` uses)."""
        if locked["done"]:
            return
        try:
            workspace.acquire_lock(root)
        except workspace.ProjectBusy as e:
            raise SystemExit(str(e)) from e
        locked["done"] = True
        _LOCKED.append(root)

    def _rpc_run(task, apply=False, refine=False, plan=None):
        s = server_box["s"]
        s.set_client(locals_ref["client"])
        cur = locals_ref["cfg"]
        # steer() pushes into the queue; the agent drains it at a step
        # boundary, which never rewrites sent history -> prompt cache safe
        cur._steer = s.steer_queue()
        try:
            return run(task, apply=apply, refine=refine, plan=plan)
        finally:
            cur.__dict__.pop("_steer", None)

    def _rpc_explain(question):
        server_box["s"].set_client(locals_ref["client"])
        return explain_mod.answer(locals_ref["agent"], question)

    def _rpc_consolidate():
        from . import memory
        res = memory.consolidate_session(root, locals_ref["cfg"])
        locals_ref["resume_context"] = memory.handoff_prompt(res["summary"],
                                                             root)
        return res

    def _rpc_status():
        cur = locals_ref["cfg"]
        c = locals_ref["client"]
        now = locals_ref["idx"]
        s = c.stats or {}
        roles = dict(cur.roles or {})
        out = {
            "profile": cur.active_profile or "(none)",
            "model": cur.model,
            "tier": cur.active_tier,
            "scout": (str(getattr(cur, "scout_profile", "") or "").strip()
                      or roles.get("scout") or "(none)"),
            "steps": cur.max_steps,
            "writes": "per request (ask params.apply)",
            "index": {"units": len(now.chunks), "files": len(now.files),
                      "code_files": len(now.code_files),
                      "reference_files": len(now.reference_files)},
            "session": {k: s.get(k) for k in
                        ("calls", "prompt_tokens", "completion_tokens",
                         "cached_tokens", "cost", "seconds")},
            "cache_hit": events_mod.cache_hit_ratio(s),
        }
        if hasattr(c, "telemetry"):
            t = c.telemetry()
            out["context_utilization_pct"] = t["context_utilization_pct"]
            out["context_bar"] = _ascii_bar(t["context_utilization_pct"])
            out["last_tok_per_s"] = t["last_tok_per_s"]
            out["avg_tok_per_s"] = t["avg_tok_per_s"]
        return out

    def _rpc_switch(ref, kind):
        if kind == "scout":
            cur = locals_ref["cfg"]
            if ref not in (cur.profiles or {}):
                have = ", ".join(sorted(cur.profiles or {})) or "none"
                raise ConfigError(f"unknown profile {ref!r}; available: {have}")
            # Gather routing reads `scout_profile` (roles.scout_client); a
            # roles entry would be inert. Clear the cached reachability
            # verdict so the next gather actually re-resolves the new one.
            cur.scout_profile = ref
            cur.__dict__.pop("_scout_clients", None)
            return f"scout -> profile {ref}"
        label = _switch_profile(args, locals_ref, ref, "profile")
        server_box["s"].set_client(locals_ref["client"])
        return label

    def _always_apply(category, key, setting_key):
        """The GUI's `_always_allow` behaviour, in-memory only: flip the
        matching knob on the LIVE config so this session stops asking; never
        persisted to the user's config file."""
        cur = locals_ref["cfg"]
        setting = setting_key or {
            security.CAT_WEB: "allow_fetch",
            security.CAT_SHELL: "allow_shell",
            security.CAT_PACKAGE_INSTALL: "auto_install_deps",
            security.CAT_TEST_EXECUTION: "enable_run_test_in_gather",
        }.get(category)
        if setting:
            try:
                setattr(cur, setting, True)
            except (TypeError, AttributeError):
                pass
        if category == security.CAT_WEB and key:
            hosts = tuple(getattr(cur, "fetch_allowed_hosts", ()) or ())
            if "*" not in hosts and key not in hosts:
                cur.fetch_allowed_hosts = hosts + (key,)

    timeout = (getattr(args, "permission_timeout", None)
               or rpc_mod.PERMISSION_TIMEOUT)
    server = rpc_mod.RpcServer(
        run=_rpc_run, explain=_rpc_explain, status=_rpc_status,
        switch=_rpc_switch, ensure_lock=_ensure_lock,
        save_checkpoint=save_checkpoint, always_apply=_always_apply,
        consolidate=_rpc_consolidate,
        permission_timeout=float(timeout), output=out, input_stream=sys.stdin,
        events=getattr(args, "events", "on") != "off")
    server_box["s"] = server
    server.set_client(client)
    server._cfg = locals_ref["cfg"]          # ACP session cloning fallback
    server._index = locals_ref["idx"]
    if acp:
        from . import acp as acp_mod

        def _acp_set_profile(ref):
            # ACP sessions are scoped: only this session's cloned cfg changes.
            from . import session_ctx as _sctx
            sess = _sctx.current_session()
            if sess is not None and sess.cfg is not None:
                profiles = getattr(sess.cfg, "profiles", {}) or {}
                if profiles and ref not in profiles:
                    have = ", ".join(sorted(profiles)) or "none"
                    raise ConfigError(
                        f"unknown profile {ref!r}; available: {have}")
                sess.cfg.active_profile = str(ref)
                return str(ref)
            return _rpc_switch(ref, "main")

        def _acp_set_execution_mode(mode):
            from . import session_ctx as _sctx
            sess = _sctx.current_session()
            cur = sess.cfg if sess is not None and sess.cfg is not None \
                else locals_ref["cfg"]
            cur.execution_mode = str(mode).strip().lower()
            return cur.execution_mode

        def _acp_set_images(images):
            from . import session_ctx as _sctx
            sess = _sctx.current_session()
            cur = sess.cfg if sess is not None and sess.cfg is not None \
                else locals_ref["cfg"]
            if images:
                cur._task_images = list(images)
            else:
                cur.__dict__.pop("_task_images", None)

        bridge = acp_mod.AcpServer(
            server, project_root=root, input_stream=sys.stdin,
            output_stream=real_stdout,
            set_profile=_acp_set_profile,
            set_execution_mode=_acp_set_execution_mode,
            on_images=_acp_set_images,
            base_cfg=locals_ref["cfg"])
        elog.tee = bridge.out
        print("pedacito acp: Agent Client Protocol (JSON-RPC 2.0) over "
              "stdin/stdout - Ctrl-D to exit.", file=sys.stderr)
        try:
            return bridge.serve()
        finally:
            elog.tee = None
            sys.stdout = real_stdout
    print("pedacito rpc: JSONL-RPC over stdin/stdout - one request per line "
          "({\"id\":1,\"method\":\"status\"}), Ctrl-D to exit.",
          file=sys.stderr)
    try:
        return server.serve()
    finally:
        elog.tee = None
        sys.stdout = real_stdout


def cmd_acp(args, cfg, client, idx, root, locals_ref, run, save_checkpoint,
            elog) -> int:
    """`pedacito acp`: the Agent Client Protocol bridge over the same warm
    engine as `pedacito rpc` (protocol in `pedacito/acp.py`)."""
    return _cmd_rpc(args, cfg, client, idx, root, locals_ref, run,
                    save_checkpoint, elog, acp=True)


def _configure_stdio() -> None:
    """Make stdout/stderr UTF-8 with replacement so non-ASCII output cannot
    raise UnicodeEncodeError on Windows code pages. Streams without
    `reconfigure` (StringIO harnesses) are skipped."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _cmd_import(args) -> int:
    """Preview or explicitly apply a safe importer plan."""
    root = Path(args.project).expanduser().resolve()
    try:
        plan = importers_mod.plan_import(root, args.source)
        if args.apply:
            result = importers_mod.apply_import(
                root, plan, overwrite=args.overwrite)
            payload = {"dry_run": False, "plan": importers_mod.plan_to_dict(plan),
                       "result": result}
        else:
            payload = {"dry_run": True,
                       "plan": importers_mod.plan_to_dict(plan)}
    except (OSError, ValueError, security.SecurityError) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if args.apply:
        print(f"Import from {args.source}:")
        for label in ("created", "overwritten", "skipped", "blocked"):
            for path in payload["result"][label]:
                print(f"  {label}: {path}")
        for warning in payload["result"]["warnings"]:
            print(f"  warning: {warning}")
    else:
        print(f"Import from {args.source} (dry run; no files written):")
        for item in plan.items:
            print(f"  {item.action}: {item.source_path} -> {item.target_path}")
            for warning in item.warnings:
                print(f"    warning: {warning}")
        for warning in plan.warnings:
            print(f"  warning: {warning}")
        print("Use --apply to write the previewed files.")
    return 0


_PROCESS_START = time.time()   # BUG-1007: "pre-existing" = red before this
_LOCKED: list = []        # project roots this process holds the run lock for


def main(argv=None) -> int:
    """Parse arguments and dispatch to the subcommand; returns the exit code."""
    real_stdout = sys.stdout
    try:
        return _main(argv)
    finally:
        sys.stdout = real_stdout     # `--jsonl` points it at stderr meanwhile
        while _LOCKED:
            workspace.release_lock(_LOCKED.pop())


def _preparse_lang(argv=None) -> str:
    """Resolve the active CLI language before `build_parser()` runs, so
    `pdc --lang es --help` and `pdc <subcmd> --lang es --help` print
    localized descriptions and help text."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    cli_lang = None
    i = 0
    while i < len(raw_argv):
        tok = str(raw_argv[i])
        if tok == "--lang" and i + 1 < len(raw_argv):
            cli_lang = raw_argv[i + 1]
            i += 2
            continue
        if tok.startswith("--lang="):
            cli_lang = tok.split("=", 1)[1]
        i += 1
    cfg_stub = None
    if cli_lang is None and not os.environ.get("PEDACITO_LANG") \
            and not os.environ.get("PEDACITO_LANGUAGE"):
        try:
            if USER_CONFIG.is_file():
                cfg_stub = load_config(root=None, require_hardware=False,
                                       warn_budgets=False,
                                       upgrade_user_config=False)
        except Exception:
            cfg_stub = None
    lang = i18n.detect_lang(cli_lang, cfg=cfg_stub)
    i18n.set_current_lang(lang)
    return lang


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
                        help=f"write a starter config to {USER_CONFIG}")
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

    p_rest = sub.add_parser("restore", help="undo an --apply run from its backup snapshot")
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

    p_undo = sub.add_parser(
        "undo", help="restore the state immediately before the last run")
    p_undo.add_argument("paths", nargs="*", default=["."],
                        help="the project (default: current directory)")
    p_undo.add_argument("--root", default=None)
    p_undo.add_argument("--list", action="store_true",
                        help="show the checkpoint tree instead")
    p_undo.add_argument("--force", action="store_true",
                        help="revert anyway even when the working tree changed "
                             "outside the run's own edits")

    p_cps = sub.add_parser(
        "checkpoints", help="list time-travel checkpoints (and the active head)")
    p_cps.add_argument("paths", nargs="*", default=["."],
                       help="the project (default: current directory)")
    p_cps.add_argument("--root", default=None)
    p_cps.add_argument("--limit", type=int, default=0,
                       help="show only the newest N checkpoints")
    p_cps.add_argument("--json", action="store_true",
                       help="print structured metadata")

    p_checkout = sub.add_parser(
        "checkout", help="restore the whole workspace or one file from a checkpoint")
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
    p_export.add_argument("--format", choices=("html", "md", "json"), default="md",
                          help=t("cli.export.help.format"))
    p_export.add_argument("--out", metavar="FILE",
                          help=t("cli.export.help.out"))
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
        help="create/list/remove an isolated git worktree for risky runs")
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
        "commit", help="review the staged diff and create a local git commit")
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
        "pr", help="draft and open a pull request with the GitHub CLI")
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

    p_diag = sub.add_parser(
        "diagnose", aliases=["diag"],
        help="run the project's detected linter/typechecker")
    p_diag.add_argument("path", nargs="?", default=None,
                        help="the project (default: current directory)")
    p_diag.add_argument("--root", default=None,
                        help="the project (default: current directory)")
    p_diag.add_argument("--file", default="",
                        help="restrict to one project-relative file")

    p_files = sub.add_parser("files", help="show which files would be indexed, and why")
    _add_common(p_files)

    p_cost = sub.add_parser("cost", help="estimate indexing cost without spending it")
    _add_common(p_cost)
    p_cost.add_argument("--tps", type=float, default=25.0, help="your tokens/sec")

    p_parsers = sub.add_parser(
        "parsers", help="tree-sitter parser tools (prefetch grammars for "
                        "offline/air-gapped use)")
    p_parsers_sub = p_parsers.add_subparsers(dest="parsers_action",
                                             required=True)
    p_prefetch = p_parsers_sub.add_parser(
        "prefetch", help="pre-warm the tree-sitter grammars and report "
                         "ok/failed per language")
    p_prefetch.add_argument("--languages", nargs="*", default=None,
                            metavar="LANG",
                            help="grammar names to fetch (default: the common "
                                 "set)")

    p_ask = sub.add_parser("ask", help=t("cli.cmd.ask"),
                           description=t("cli.cmd.ask_desc"))
    _add_common(p_ask)
    p_ask.add_argument("-t", "--task", required=True, help=t("cli.opt.task"))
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
    p_ask.add_argument("--verify-cmd", metavar="COMMAND", default=None,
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
    _add_background_flags(p_ask)

    p_explain = sub.add_parser(
        "explain", help=t("cli.cmd.explain"))
    _add_common(p_explain)
    p_explain.add_argument("-q", "--question", dest="question_opt", metavar="TEXT",
                           help="your question; omit for an interactive prompt")

    p_new = sub.add_parser(
        "new", help="start a project from scratch: plan, scaffold, build")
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
    p_new.add_argument("--auto-route", dest="auto_route", action="store_true",
                       help="(with --complex) route each task to the "
                            "best-matching specialist profile")
    p_new.add_argument("--no-auto-route", dest="no_auto_route",
                       action="store_true",
                       help="(with --complex) keep every task on the active "
                            "profile")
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

    p_auto = sub.add_parser(
        "auto", help="autonomous loop: plan a goal, then implement its tasks "
                     "one at a time in fresh contexts")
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
    p_chat.add_argument("--resume", action="store_true",
                        help="seed the first task with the newest chat "
                             "checkpoint")
    p_chat.add_argument("--rpc", action="store_true",
                        help="drive the session over stdin/stdout as "
                             "newline-delimited JSON (see `pedacito rpc`)")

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

    p_rpc = sub.add_parser(
        "rpc", help="interactive JSONL-RPC over stdio for editors and other "
                    "machine clients (index and profiles stay warm)")
    _add_common(p_rpc, paths_nargs="?")
    from .rpc import PERMISSION_TIMEOUT as _PT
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

    p_acp = sub.add_parser(
        "acp", help="Agent Client Protocol (JSON-RPC 2.0) over stdio for "
                    "editor/agent hosts; wraps the rpc engine")
    _add_common(p_acp, paths_nargs="?")
    from .rpc import PERMISSION_TIMEOUT as _PT_ACP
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
    p_daemon.set_defaults(apply=False, review=False, no_review=True,
                          refine=False, plan=False, no_plan=True,
                          resume=False, jsonl=False, rpc=False)

    p_agents = sub.add_parser(
        "agents", help="supervise live daemon/background sessions "
                       "(list, attach, steer, cancel, diff)")
    p_agents.add_argument("action", nargs="?", default="list",
                          choices=("list", "attach", "steer", "cancel", "diff"),
                          help="list (default), attach, steer, cancel or diff")
    p_agents.add_argument("session_id", nargs="?", default="",
                          help="the daemon session id (attach/steer/cancel/diff)")
    p_agents.add_argument("--message", metavar="TEXT", default="",
                          help="steering message (with steer)")
    p_agents.add_argument("--json", action="store_true",
                          help="print one JSON object")
    p_agents.set_defaults(apply=False, review=False, no_review=True,
                           refine=False, plan=False, no_plan=True,
                           resume=False, jsonl=False, rpc=False)

    p_sessions = sub.add_parser(
        "sessions", help="alias of `pedacito agents list` (live daemon "
                         "sessions)")
    p_sessions.add_argument("--json", action="store_true",
                            help="print one JSON object")
    p_sessions.set_defaults(apply=False, review=False, no_review=True,
                            refine=False, plan=False, no_plan=True,
                            resume=False, jsonl=False, rpc=False)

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

    p_cal = sub.add_parser(
        "calibrate", help="measure the configured model (tool choice, edit "
                          "format, honesty, long context, ...) and save a "
                          "model card that tunes the defaults")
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
                          choices=["scan", "show", "refresh", "pull", "serve"],
                          help="'scan' finds local servers and sets up "
                               "profiles; 'refresh' updates the cached "
                               "hosted model catalog; 'pull' downloads a "
                               "model (consent-gated); 'serve' starts a model "
                               "server (consent-gated); 'show' (default) "
                               "prints the active profile's snapshot and "
                               "auto-tuned numbers")
    p_models.add_argument("target", nargs="?", default="", metavar="MODEL",
                          help="model id (with pull/serve)")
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
                          help="with show/refresh/pull/serve: print structured JSON")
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
        "profile",
        help="show the hardware snapshot, speed probe and active auto-tune")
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
    p_profile.add_argument("--json", action="store_true",
                           help="print structured JSON (show/run)")
    p_profile.add_argument("--config", metavar="FILE")
    p_profile.add_argument("--profile", metavar="NAME")

    p_reset = sub.add_parser(
        "reset", help="wipe this project's Pedacito state (index, plans, "
                      "caches, sessions); code is untouched")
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

    p_prune = sub.add_parser(
        "prune", help="delete old sessions/backups/events, trim log.txt")
    p_prune.add_argument("paths", nargs="*", default=["."])
    p_prune.add_argument("--keep-sessions", type=int, default=None, metavar="N")
    p_prune.add_argument("--keep-backups", type=int, default=None, metavar="N")
    p_prune.add_argument("--dry-run", action="store_true")
    p_prune.add_argument("--root", default=None)
    p_prune.add_argument("--config", metavar="FILE")
    p_prune.add_argument("--profile", metavar="NAME")

    p_serve = sub.add_parser(
        "serve", help="start a background dev server (registered under "
                      ".pedacito/procs/)")
    p_serve.add_argument("command", nargs=argparse.REMAINDER,
                         help="the command to run; use `-- COMMAND...`")
    p_serve.add_argument("--name", default="",
                         help="registry name (default: derived from the command)")
    p_serve.add_argument("--wait", type=float, default=None,
                         help="seconds to wait for a printed URL")
    p_serve.add_argument("--root", default=None)
    p_serve.add_argument("--config", metavar="FILE")
    p_serve.add_argument("--profile", metavar="NAME")

    p_procs = sub.add_parser(
        "procs", help="list, show logs from, or stop background servers")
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

    p_lsp = sub.add_parser(
        "lsp", help="exact symbols/diagnostics through an optional language "
                    "server (allow_lsp)")
    p_lsp.add_argument("--file", required=True, help="project-relative file")
    p_lsp.add_argument("--op", default="definition",
                       choices=["definition", "references", "hover",
                                "diagnostics"])
    p_lsp.add_argument("--line", type=int, default=1)
    p_lsp.add_argument("--column", type=int, default=1)
    p_lsp.add_argument("--root", default=None)
    p_lsp.add_argument("--config", metavar="FILE")
    p_lsp.add_argument("--profile", metavar="NAME")

    p_mcp = sub.add_parser(
        "mcp", help="inspect named MCP servers ([mcp_servers.<name>]): "
                    "list the tools they expose and their trust flag")
    p_mcp.add_argument("action", nargs="?", default="list", choices=["list"])
    p_mcp.add_argument("--root", default=None)
    p_mcp.add_argument("--config", metavar="FILE")
    p_mcp.add_argument("--profile", metavar="NAME")

    p_mem = sub.add_parser(
        "memory", help="list, add or forget the facts Pedacito remembers")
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

    p_trust = sub.add_parser(
        "trust", help="approve this project's .pedacito.toml to run hooks, "
                      "MCP servers and verify commands")
    p_trust.add_argument("paths", nargs="*", default=["."])
    p_trust.add_argument("--yes", action="store_true")
    p_trust.add_argument("--root", default=None)
    p_trust.add_argument("--config", metavar="FILE")
    p_trust.add_argument("--profile", metavar="NAME")
    p_trust.add_argument("--package", metavar="NAME_OR_PATH",
                         help=t("cli.trust.package"))

    p_pkg = sub.add_parser("pkg", help=t("cli.cmd.pkg"))
    pkg_sub = p_pkg.add_subparsers(dest="action", required=True)
    p_pkg_install = pkg_sub.add_parser("install", help=t("cli.pkg.install"))
    p_pkg_install.add_argument("source")
    p_pkg_install.add_argument("--scope", choices=("user", "project"), default="user",
                               help=t("cli.pkg.opt.scope"))
    p_pkg_install.add_argument("--root", default=None,
                               help="explicit package container (project root for --scope project)")
    p_pkg_install.add_argument("--trust", action="store_true")
    p_pkg_install.add_argument("--dry-run", action="store_true",
                               help=t("cli.pkg.opt.dry_run"))
    p_pkg_install.add_argument("--json", action="store_true",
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

    p_import = sub.add_parser("import", help=t("cli.cmd.import"))
    p_import.add_argument("source", choices=importers_mod.IMPORTER_SOURCES)
    p_import.add_argument("project", nargs="?", default=".")
    p_import.add_argument("--apply", action="store_true",
                          help="write the previewed files (default: dry run)")
    p_import.add_argument("--overwrite", action="store_true",
                          help="replace existing target files (requires --apply)")
    p_import.add_argument("--json", action="store_true",
                          help="print the plan and result as JSON")

    p_tests = sub.add_parser(
        "tests", help="show the detected test command and the tests a change "
                      "to FILES can break")
    p_tests.add_argument("paths", nargs="*", default=["."])
    p_tests.add_argument("--files", nargs="*", default=[], metavar="FILE")
    p_tests.add_argument("--root", default=None)
    p_tests.add_argument("--config", metavar="FILE")
    p_tests.add_argument("--profile", metavar="NAME")

    p_web = sub.add_parser(
        "webcheck", help="static contract checks for a web project: DOM id "
                         "references, ESM syntax in classic scripts, duplicate "
                         "globals, undeclared imports, undefined members")
    p_web.add_argument("paths", nargs="*", default=["."])
    p_web.add_argument("--files", nargs="*", default=[], metavar="FILE")
    p_web.add_argument("--root", default=None)
    p_web.add_argument("--config", metavar="FILE")
    p_web.add_argument("--profile", metavar="NAME")

    p_dom = sub.add_parser(
        "domcheck", help="headless DOM smoke check: load the entry page in "
                         "Chromium, prove the module graph mounts, report "
                         "page errors, failed loads and unbound controls "
                         "(needs Playwright)")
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

    p_skills = sub.add_parser(
        "skills", help="list, show, add, draft or rm skills (built-in, user "
                       "and project)")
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

    p_rename = sub.add_parser(
        "rename", help="deterministic multi-file symbol rename via the AST "
                       "and the tokenizer (no LLM calls; comments are never "
                       "touched, strings only with --strings)")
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

    p_eval = sub.add_parser(
        "eval", help="score the harness on built-in fixture repos (locate "
                     "precision, edit success, tokens, cache hits)")
    p_eval.add_argument("--task", action="append", default=[], metavar="ID",
                        help="run only this task id; repeatable")
    p_eval.add_argument("--out", metavar="FILE", help="write the JSON report here")
    p_eval.add_argument("--baseline", metavar="FILE",
                        help="A/B gate: compare this run's metrics with an "
                             "earlier eval --out report; exit nonzero on a "
                             "regression")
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

    p_bench = sub.add_parser(
        "bench", help="run the built-in 6-project diagnostic benchmark suite "
                      "and holdout rubric")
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

    p_gui = sub.add_parser("gui", help=t("cli.cmd.gui"))
    p_gui.add_argument("project", nargs="?", default=None,
                       help="project folder to open at startup")
    p_gui.add_argument("--profile", metavar="NAME",
                       help="model profile for that project")
    p_gui.add_argument("--port", type=int, default=0)
    p_gui.add_argument("--no-open", dest="open_browser", action="store_false")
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

    return ap


_CODEMOD_ACTIONS = ("list", "preview", "apply")


def _default_codemod_action(argv: list[str]) -> list[str]:
    """Insert `preview` when the codemod action is omitted.

    `pedacito codemod add_import --file app.py` is the documented short form
    of `pedacito codemod preview add_import ...`; an explicit `list`,
    `preview` or `apply`, or a leading option such as `--help`, is left
    untouched so argparse reports its own error. Only the command-position
    token is considered, so a project directory or option value literally
    named `codemod` can never change another command's arguments.
    """
    i = 0
    while i < len(argv):
        token = argv[i]
        if token in ("--lang", "--config", "--profile"):
            i += 2
            continue
        if token.startswith(("--lang=", "--config=", "--profile=")):
            i += 1
            continue
        if token in ("--attach-daemon", "--safe-mode", "-h", "--help"):
            i += 1
            continue
        break
    if i >= len(argv) or argv[i] != "codemod":
        return argv
    if i + 1 < len(argv):
        nxt = argv[i + 1]
        if not nxt.startswith("-") and nxt not in _CODEMOD_ACTIONS:
            argv = argv[:i + 1] + ["preview"] + argv[i + 1:]
    # Python 3.11's argparse cannot bind a trailing optional positional
    # (`project`, nargs="?") after intermixed options (`--file`, `--option`).
    # Place `preview`/`apply` positionals before its known options so
    # `codemod preview RECIPE --file F --option K=V PROJECT` parses identically
    # across Python 3.11–3.14.
    if i + 1 < len(argv) and argv[i + 1] in ("preview", "apply"):
        value_opts = ("--file", "--symbol", "--option", "--root",
                      "--config", "--profile", "--lang")
        value_eq = tuple(opt + "=" for opt in value_opts)
        tail = argv[i + 2:]
        pos: list[str] = []
        opts: list[str] = []
        j = 0
        while j < len(tail):
            tok = tail[j]
            if tok == "--":
                opts.extend(tail[j:])
                break
            if tok in value_opts and j + 1 < len(tail):
                opts.extend(tail[j:j + 2])
                j += 2
                continue
            if tok.startswith(value_eq) or tok.startswith("-"):
                opts.append(tok)
                j += 1
                continue
            pos.append(tok)
            j += 1
        argv = argv[:i + 2] + pos + opts
    return argv


def _recipe_payload(recipe, *, prompt: bool = False) -> dict:
    data = {
        "name": recipe.name,
        "description": recipe.description,
        "mode": recipe.mode,
        "params": list(recipe.params),
        "source": recipe.source,
    }
    if prompt:
        data["prompt_template"] = recipe.prompt_template
    return data


def _recipe_variables(raw) -> dict[str, str]:
    from . import recipes as recipes_mod

    variables: dict[str, str] = {}
    for spec in raw or ():
        name, sep, value = str(spec or "").partition("=")
        name = name.strip()
        if not sep or not name:
            raise recipes_mod.RecipeError(
                f"--var must be K=V, got {spec!r}")
        variables[name] = value
    return variables


def _cmd_recipe(args) -> int:
    """`pdc recipe list|show|run --dry-run`: the offline recipe surface."""
    from . import recipes as recipes_mod

    action = str(getattr(args, "recipe_action", "list") or "list")
    try:
        root = _root(args)
        if action == "list":
            items = recipes_mod.list_recipes(root)
            if getattr(args, "json", False):
                print(json.dumps({
                    "ok": True,
                    "recipes": [_recipe_payload(r) for r in items],
                    "safe_mode": bool(getattr(args, "safe_mode", False)),
                }, ensure_ascii=False, indent=2))
                return 0
            print(i18n.t("cli.recipe.list.header", count=len(items)))
            for recipe in items:
                params = ", ".join(recipe.params) or "-"
                print(i18n.t(
                    "cli.recipe.list.item", name=recipe.name,
                    source=recipe.source, mode=recipe.mode,
                    description=recipe.description, params=params))
            return 0
        recipe = recipes_mod.get_recipe(str(getattr(args, "name", "")), root)
        if action == "show":
            if getattr(args, "json", False):
                print(json.dumps({
                    "ok": True,
                    "recipe": _recipe_payload(recipe, prompt=True),
                    "safe_mode": bool(getattr(args, "safe_mode", False)),
                }, ensure_ascii=False, indent=2))
                return 0
            print(i18n.t("cli.recipe.show.header", name=recipe.name,
                         source=recipe.source))
            print(i18n.t("cli.recipe.show.mode", mode=recipe.mode))
            print(i18n.t("cli.recipe.show.description",
                         description=recipe.description or "-"))
            print(i18n.t("cli.recipe.show.params",
                         params=", ".join(recipe.params) or "-"))
            print()
            print(recipe.prompt_template)
            return 0
        if action == "run":
            variables = _recipe_variables(getattr(args, "var", []))
            rendered = recipes_mod.render_recipe(recipe, variables)
            if getattr(args, "json", False):
                print(json.dumps({
                    "ok": True,
                    "dry_run": True,
                    "recipe": _recipe_payload(recipe),
                    "variables": variables,
                    "prompt": rendered,
                    "safe_mode": bool(getattr(args, "safe_mode", False)),
                }, ensure_ascii=False, indent=2))
            else:
                print(rendered)
            return 0
        print(i18n.t("cli.recipe.unknown_action", action=action),
              file=sys.stderr)
        return 2
    except recipes_mod.RecipeError as exc:
        print(i18n.t("cli.error", message=str(exc)), file=sys.stderr)
        return 2


def _prepare_recipe_run(args):
    """Render the recipe and rewrite `args` into an ordinary `ask` run."""
    from . import recipes as recipes_mod

    root = _root(args)
    recipe = recipes_mod.get_recipe(str(getattr(args, "name", "")), root)
    variables = _recipe_variables(getattr(args, "var", []))
    task = recipes_mod.render_recipe(recipe, variables)
    args.task = task
    args.paths = [str(root)]
    args.cmd = "ask"
    if recipe.mode == "plan":
        args.plan = True
        args.no_plan = False
    elif recipe.mode == "apply":
        args.apply = True
    return recipe, task


def _main(argv=None) -> int:
    _configure_stdio()
    active_lang = _preparse_lang(argv)
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser(lang=active_lang).parse_args(
        _default_codemod_action(raw_argv))
    if getattr(args, "lang", None):
        i18n.set_current_lang(args.lang)
    # `pdc doctor` is the documented alias of `pdc config --doctor`: map it
    # onto the config surface before path/config resolution so both share one
    # implementation (and one set of probes).
    if getattr(args, "cmd", "") == "doctor":
        args.cmd = "config"
        args.doctor = True
        args.check = True
        args.init = False
        args.path = None
        args.force = False
        args.setup = False
        args.reference = False
        args.upgrade = False
        args.dry_run = False
    if getattr(args, "safe_mode", False):
        print(i18n.t("cli.safe_mode.notice"), file=sys.stderr)
    # `pdc recipe list|show` (and any --dry-run) is offline; a real run
    # renders the prompt and continues through the ordinary ask pipeline, so
    # it picks up the same index, permissions, budget and JSON summary.
    if getattr(args, "cmd", "") == "recipe":
        from . import recipes as recipes_mod
        if getattr(args, "recipe_action", "") in ("list", "show") \
                or getattr(args, "dry_run", False):
            return _cmd_recipe(args)
        try:
            _prepare_recipe_run(args)
        except recipes_mod.RecipeError as exc:
            print(i18n.t("cli.error", message=str(exc)), file=sys.stderr)
            return 2
    ask_json = bool(getattr(args, "cmd", "") == "ask"
                    and getattr(args, "json", False))
    if ask_json and getattr(args, "jsonl", False):
        print("ERROR: --json and --jsonl are mutually exclusive: --json "
              "prints exactly one summary object at run end, --jsonl streams "
              "one event per line. Pick one.", file=sys.stderr)
        return 2
    # `ask --json` owns stdout for its single closing object. Point every
    # human line (indexing, progress, diffs, warnings) at stderr from the
    # start, reusing the same redirect the --jsonl path uses further down.
    json_stdout = sys.stdout
    if ask_json:
        # BUG-15: only an EXPLICIT --review is a conflict worth naming; the
        # `--json` contract already implies --no-review, and the config's
        # `review = true` stays silent because the caller never asked for the
        # page. stdout stays valid JSON, so the note goes to stderr.
        if getattr(args, "review", False):
            print("Note: --json disables interactive --review; omit --json "
                  "to open the review page.", file=sys.stderr)
        args.no_review = True
        args.review = False
        if hasattr(args, "review_plan"):
            args.review_plan = False
        sys.stdout = sys.stderr
    # R2-BUG-02: resolve the project target exactly once, before any config
    # or index work. An omitted optional positional (`rpc`/`acp`/`tui`) is
    # NOT the same as an explicit ".": with `--root A` the target is A, never
    # the caller's current directory. An explicit relative positional path is
    # resolved against `--root` too, so `pdc rpc --root A` run from B can
    # never index B's files into A's index.
    root_arg = getattr(args, "root", None)
    root_path = (Path(root_arg).expanduser().resolve()
                 if root_arg else None)
    if getattr(args, "cmd", "") == "tui":
        project = getattr(args, "project", None)
        if isinstance(project, (list, tuple)):
            project = next((str(p) for p in project if p), None)
        if not project:
            project = str(root_path) if root_path is not None else "."
        elif root_path is not None and not Path(str(project)).is_absolute():
            project = str((root_path / str(project)).resolve())
        args.project = str(project)
        args.paths = [args.project]
    elif hasattr(args, "paths"):
        # An optional positional (`rpc`/`acp`) parses as one string; every
        # consumer below expects a list of paths.
        paths = getattr(args, "paths", None)
        if isinstance(paths, str):
            paths = [paths]
        if paths is None:
            paths = [str(root_path)] if root_path is not None else ["."]
        elif root_path is not None:
            paths = [p if Path(str(p)).is_absolute()
                     else str((root_path / str(p)).resolve()) for p in paths]
        args.paths = paths

    # `pedacito rpc --describe` is a pure protocol-introspection command: no
    # model, config or index is needed (and none must be touched to print it).
    if args.cmd == "rpc" and getattr(args, "describe", False):
        from . import rpc as rpc_mod
        print(json.dumps(rpc_mod.describe(), indent=2))
        return 0

    # Recovery is a local journal operation: no config, model or index is
    # needed, and even the preview must work while another run holds the lock.
    if args.cmd == "recover":
        return _cmd_recover(args)

    # Imports are offline and read-only unless the caller explicitly opts in.
    if args.cmd == "import":
        return _cmd_import(args)

    # The daemon is loopback-only and needs no model/config/index to answer
    # `status`, `sessions` or `stop`: it must exit 0 cleanly offline.
    if args.cmd == "daemon":
        return _cmd_daemon(args)

    # `agents` / `sessions` supervise a live daemon over loopback and need no
    # model, config or index (offline == empty list / "daemon not running").
    if args.cmd in ("agents", "sessions"):
        if args.cmd == "sessions":
            args.action = "list"
            args.session_id = ""
        return _cmd_agents(args)

    # `acp` owns stdout for JSON-RPC 2.0. Point every human line at stderr
    # before config/index work starts, so not even setup chatter can corrupt
    # the protocol stream; `_cmd_rpc` recovers the real stream from `args`.
    if args.cmd == "acp":
        args._protocol_out = sys.stdout
        sys.stdout = sys.stderr

    # `config --setup` repairs a broken config, so it runs before _config().
    if args.cmd == "config" and getattr(args, "setup", False):
        try:
            interactive_setup(Path(args.path) if args.path else None,
                              force=args.force)
        except ConfigError as e:
            print(f"Setup failed: {e}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            print("\n" + i18n.t("cli.setup_cancelled"), file=sys.stderr)
            return 130
        return 0

    # The GUI loads config per project (and can create it), so it must start
    # even when no valid config exists yet.
    if args.cmd == "gui":
        from . import gui as gui_mod
        gui_mod.run(port=args.port, open_browser=args.open_browser,
                    project=args.project, profile=args.profile)
        return 0

    if args.cmd == "worktree":
        return _cmd_worktree(args)
    if args.cmd in ("diagnose", "diag"):
        return _cmd_diagnose(args)
    # `update` needs no model, index or vram budget -- and must work on a
    # machine with no config at all (the opt-out then comes from env/user cfg).
    if args.cmd == "update":
        return _cmd_update(args)
    # `deps` needs no model, index or vram -- and works with no config at all
    # (install-method detection is purely local).
    if args.cmd == "deps":
        return _cmd_deps(args)
    # `models` and `profile` read hardware/measurement state and must work on
    # a machine with no valid config (they only inspect the active profile).
    if args.cmd == "bundle":
        return _cmd_bundle(args)
    if args.cmd == "setup":
        return _cmd_setup(args)
    if args.cmd == "models":
        action = getattr(args, "action", "show")
        if action == "scan":
            return _cmd_models_scan(args)
        if action == "refresh":
            return _cmd_models_refresh(args)
        if action == "pull":
            return _cmd_models_pull(args)
        if action == "serve":
            return _cmd_models_serve(args)
        return _cmd_models_show(args)
    if args.cmd == "profile":
        return _cmd_profile(args)
    if args.cmd == "profiles":
        try:
            return _cmd_profiles(args, _light_config(args))
        except ConfigError as e:
            print(i18n.t("cli.config_error", message=str(e)), file=sys.stderr)
            return 2
    light = {"prune": _cmd_prune, "reset": _cmd_reset, "memory": _cmd_memory,
              "trust": _cmd_trust, "pkg": _cmd_pkg, "tests": _cmd_tests,
             "webcheck": _cmd_webcheck, "domcheck": _cmd_domcheck,
             "skills": _cmd_skills, "plan": _cmd_plan,
             "autopsy": _cmd_autopsy, "tools": _cmd_tools,
             "prompt": _cmd_prompt,
             "codemod": _cmd_codemod,
             "redteam": _cmd_redteam, "artifacts": _cmd_artifacts,
             "rename": _cmd_rename,
             "undo": _cmd_undo, "checkpoints": _cmd_checkpoints,
             "checkout": _cmd_checkout,
             "export": _cmd_export, "context": _cmd_context,
             "history": _cmd_history,
             "parsers": _cmd_parsers,
             "serve": _cmd_serve, "procs": _cmd_procs, "lsp": _cmd_lsp,
             "mcp": _cmd_mcp, "image": _cmd_image, "commit": _cmd_commit,
             "schedule": _cmd_schedule, "watch": _cmd_watch,
             "pr": _cmd_pr}
    if args.cmd in light:
        try:
            return light[args.cmd](args)
        except ConfigError as e:
            print(i18n.t("cli.config_error", message=str(e)), file=sys.stderr)
            return 2

    # `how` needs a model connection but no project, index or vram budget.
    if args.cmd == "how":
        from .how import HowError, run_cli as run_how
        try:
            return run_how(args)
        except (ConfigError, HowError) as e:
            print(f"How error: {e}", file=sys.stderr)
            return 2
        except LLMError as e:
            print(f"\nERROR: {e}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("\n" + i18n.t("cli.cancelled"), file=sys.stderr)
            return 130

    # `bench --list`/`--recent` need no model or vram; a real run loads the
    # full config (and therefore the server settings) inside _cmd_bench.
    if args.cmd == "bench":
        try:
            return _cmd_bench(args)
        except ConfigError as e:
            print(i18n.t("cli.config_error", message=str(e)), file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            print("\n" + i18n.t("cli.cancelled"), file=sys.stderr)
            return 130

    # `explain` never builds an index; check before touching config or server.
    if args.cmd == "explain":
        root = _root(args)
        if index_mod.Index.load(root) is None:
            print(
                f"\nNo index found for {root}.\n"
                "`pedacito explain` answers questions about an already-indexed\n"
                "project; it never builds an index itself.\n\n"
                "To use it:\n"
                "  1. navigate to a project you have indexed, or index this one\n"
                f"     with:  pedacito index {root}\n"
                f"  2. then run: pedacito explain {root} -q \"your question\"\n",
                file=sys.stderr)
            return 0

    # `config --upgrade` edits one file and needs no model, hardware or even a
    # parseable existing config (it validates and reports that itself). Run it
    # before `_config` so a missing --config/--path gets a helpful message
    # instead of the loader's "does not exist" error.
    if args.cmd == "config" and getattr(args, "upgrade", False):
        return _cmd_config(args, None)

    try:
        cfg = _config(args)
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2

    cfg._safe_mode_requested_apply = bool(
        getattr(cfg, "safe_mode", False) and getattr(args, "apply", False))
    if getattr(cfg, "safe_mode", False):
        # Safe mode is read-only everywhere: no edits, verification command,
        # DOM check or trajectory write can be turned back on by a subcommand.
        if hasattr(args, "apply"):
            args.apply = False
        if hasattr(args, "verify_cmd"):
            args.verify_cmd = None
        if hasattr(args, "verify_dom"):
            args.verify_dom = False
        if hasattr(args, "save_trajectory"):
            args.save_trajectory = False
        if hasattr(args, "no_review"):
            args.no_review = True
        if hasattr(args, "review"):
            args.review = False

    # `ask`/`auto`/`new --background` submit to the daemon and print the
    # session id immediately: no client, index build or model load here.
    if getattr(args, "background", False) and args.cmd in ("ask", "auto", "new"):
        return _submit_background(args, cfg)

    try:
        if args.cmd == "config":
            return _cmd_config(args, cfg)

        if args.cmd == "tui":
            from . import tui as tui_mod
            root = _root(args)
            try:
                cli_images = _load_cli_images(args)
            except (OSError, ValueError) as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 2
            if getattr(args, "no_think", False):
                cfg.disable_thinking = True
                cfg.sources["disable_thinking"] = "--no-think"
            if getattr(args, "apply", True):
                try:
                    workspace.acquire_lock(root)
                except workspace.ProjectBusy as e:
                    print(f"ERROR: {e}", file=sys.stderr)
                    return 2
                _LOCKED.append(root)
            headless = bool(getattr(args, "headless", False)) \
                or not sys.stdin.isatty()
            width = getattr(args, "width", None)
            height = getattr(args, "height", None)
            if width or height:
                session = tui_mod.TuiSession(
                    root, cfg, headless=headless, stdin=sys.stdin,
                    stdout=sys.stdout, apply=bool(getattr(args, "apply", True)),
                    initial_task=str(getattr(args, "task", "") or ""),
                    initial_images=cli_images,
                    width=width, height=height,
                    lang=getattr(args, "lang", None))
                return session.run()
            return tui_mod.run_tui(
                root, cfg, initial_task=str(getattr(args, "task", "") or ""),
                initial_images=cli_images,
                headless=headless, stdin=sys.stdin, stdout=sys.stdout,
                lang=getattr(args, "lang", None))

        if args.cmd == "calibrate":
            return _cmd_calibrate(args, cfg)

        if args.cmd == "eval":
            from . import evalrun
            return evalrun.run_cli(args, cfg)

        if args.cmd == "map":
            idx = _get_index(args, cfg, None, rebuild=False, summarise=False)
            if args.tier == "flat":
                text = idx.render()
            elif args.tier == "cards":
                text = idx.render_files(line_ranges=cfg.file_card_line_ranges)
            elif args.tier == "dirs":
                text = idx.render_dirs()
            elif args.tier == "ranked":
                budget = max(400, int(cfg.flat_map_token_budget))
                text = idx.render_ranked(cfg, args.task, budget)
                print(f"[tier: ranked; budget {budget}]", file=sys.stderr)
            else:
                text, tier = idx.map_for_prompt(cfg, task=args.task)
                print(f"[tier: {tier}]", file=sys.stderr)
            print(text)
            print(f"\n[{estimate_tokens(text):,} tokens in every prompt]", file=sys.stderr)
            return 0

        if args.cmd == "restore":
            root = _root(args)
            if not getattr(args, "list", False) \
                    and not getattr(args, "dry_run", False):
                ok, reason = workspace.check_maintenance_safe(
                    root, action="restore",
                    force=bool(getattr(args, "force", False)))
                if not ok:
                    print(f"ERROR: {reason}", file=sys.stderr)
                    return 2
            cp_target = getattr(args, "checkpoint", None) \
                or (getattr(args, "snapshot", None)
                    if str(getattr(args, "snapshot", None) or "").startswith("cp_")
                    else None)
            if cp_target:
                # A checkpoint id (cp_...) is accepted in addition to a backup
                # timestamp name.
                try:
                    cid = checkpoints_mod.resolve_id(root, cp_target)
                except checkpoints_mod.CheckpointError as e:
                    print(f"restore: {e}", file=sys.stderr)
                    return 2
                result = checkpoints_mod.restore_checkpoint(root, cid)
                for rel in result["restored"]:
                    print(f"  restored {rel}", file=sys.stderr)
                for rel in result["deleted"]:
                    print(f"  deleted  {rel}", file=sys.stderr)
                for rel in result.get("identical") or []:
                    print(f"  unchanged {rel} (already byte-identical on disk)",
                          file=sys.stderr)
                print(f"restored {result['files']} file(s) from checkpoint "
                      f"{cid}; head is now {cid}", file=sys.stderr)
                if result.get("safety_id"):
                    print(f"  safety snapshot: {result['safety_id']}",
                          file=sys.stderr)
                return 0
            snaps = workspace.list_backups(root)
            if not snaps:
                print(f"No backups under {root}/.pedacito/backups/", file=sys.stderr)
                return 1
            if args.list:
                for sdir in snaps:
                    files = [f for f in sdir.rglob("*") if f.is_file()]
                    print(f"  {sdir.name}   {len(files)} file(s): "
                          + ", ".join(f.relative_to(sdir).as_posix() for f in files[:4]))
                return 0
            chosen = next((s2 for s2 in snaps if s2.name == args.snapshot), None) \
                if args.snapshot else snaps[0]
            if chosen is None:
                print(f"No snapshot named {args.snapshot}. "
                      f"Try `pedacito restore --list`.", file=sys.stderr)
                return 1
            files = workspace.restore(root, chosen, dry_run=args.dry_run)
            verb = "would restore" if args.dry_run else "restored"
            for f in files:
                print(f"  {verb} {f}", file=sys.stderr)
            print(f"{verb} {len(files)} file(s) from {chosen.name}", file=sys.stderr)
            if getattr(args, "delete_created", False):
                gone = workspace.delete_created(root, chosen, dry_run=args.dry_run)
                dverb = "would delete" if args.dry_run else "deleted"
                for f in gone:
                    print(f"  {dverb} {f} (created by that run)", file=sys.stderr)
                print(f"{dverb} {len(gone)} created file(s)", file=sys.stderr)
            else:
                made = workspace.created_files(root, chosen)
                if made:
                    print(f"  that run also created {len(made)} file(s) "
                          f"({', '.join(made[:4])}); add --delete-created to "
                          "remove them", file=sys.stderr)
            return 0

        if args.cmd == "files":
            root = _root(args)
            # `files` is the documented first command; bootstrap the workspace
            # so there is a .pedacitoignore to edit.
            workspace.ensure(root, cfg.manage_gitignore, cfg.create_ignore_file)
            m = _matcher(args, root)
            exts = set(CODE_EXTS)
            if cfg.include_references:
                exts |= set(REFERENCE_EXTS)
            exts |= {e if e.startswith(".") else "." + e for e in cfg.extra_extensions}
            chosen = {f.resolve() for f in select(args.paths, root, m, exts)}
            code = ref = skip = 0
            pruned: dict[str, int] = {}
            for p in args.paths:
                pp = Path(p)
                for f in sorted(pp.rglob("*")) if pp.is_dir() else [pp]:
                    if not f.is_file():
                        continue
                    try:
                        rel = f.resolve().relative_to(root).as_posix()
                    except ValueError:
                        rel = f.name
                    if f.resolve() in chosen:
                        kind = "code " if f.suffix.lower() in CODE_EXTS else "ref  "
                        code, ref = code + (kind == "code "), ref + (kind == "ref  ")
                        print(f"  {kind} {rel}")
                        continue
                    skip += 1
                    # Collapse ignored directories to one line.
                    parts = rel.split("/")
                    top = next((("/".join(parts[: i + 1]))
                                for i in range(len(parts) - 1)
                                if m.excluded("/".join(parts[: i + 1]) + "/x")), None)
                    if top:
                        pruned[top] = pruned.get(top, 0) + 1
                        continue
                    why = ("ignored" if m.excluded(rel) else
                           f"extension {f.suffix or '(none)'} not indexed")
                    print(f"  skip  {rel}   [{why}]", file=sys.stderr)
            for d, n in sorted(pruned.items()):
                print(f"  skip  {d}/   [ignored directory, {n} file(s)]", file=sys.stderr)
            print(f"\n{code} code + {ref} reference indexed, {skip} skipped",
                  file=sys.stderr)
            return 0

        if args.cmd == "cost":
            idx = _get_index(args, cfg, None, rebuild=True, summarise=False)
            plan = index_mod.summary_plan(idx, cfg)
            calls = plan["unit_calls"] + plan["file_calls"]
            mins = calls * 80 / args.tps / 60
            flat_t = estimate_tokens(idx.render())
            cards_t = estimate_tokens(idx.render_files(line_ranges=cfg.file_card_line_ranges))
            dirs_t = estimate_tokens(idx.render_dirs())
            print(f"{plan['units']} units across {len(idx.files)} files "
                  f"({len(idx.code_files)} code, {len(idx.reference_files)} reference)")
            print(f"  eligible for a summary : {plan['eligible']}")
            print(f"  skipped, has docstring : {plan['skipped_documented']}")
            print(f"  skipped, is a method   : {plan['skipped_methods']}")
            print(f"  reference (never summ.): {plan['skipped_references']}")
            print(f"  LLM calls              : {plan['unit_calls']} units + "
                  f"{plan['file_calls']} files = {calls}")
            print(f"  first index @ {args.tps:.0f} tok/s : ~{mins:.0f} min (cached after)")
            print(f"\nmap size, flat  : {flat_t:,} tokens")
            print(f"map size, cards : {cards_t:,} tokens"
                  f"   <- used above {cfg.flat_map_token_budget:,}")
            print(f"map size, dirs  : {dirs_t:,} tokens"
                  f"   <- used when cards exceed "
                  f"{cfg.flat_map_token_budget * 2:,}")
            return 0

        if getattr(args, "replay", None):
            from . import replay as replay_mod
            try:
                client = replay_mod.Replayer(args.replay)
            except OSError as e:
                print(f"Cannot read the recording: {e}", file=sys.stderr)
                return 2
            client.cfg = cfg
            print(f"[replaying {args.replay}: no model server is used]",
                  file=sys.stderr)
        else:
            client = LLMClient(cfg)
            client.check()
            if getattr(args, "record", False):
                from . import replay as replay_mod
                rpath = replay_mod.record_path(_root(args))
                client = replay_mod.Recorder(client, rpath)
                print(f"[recording model responses to {rpath}]", file=sys.stderr)

        # `new` runs before indexing: the project directory usually does not
        # exist yet, and the skeleton gets its own in-memory index.
        if args.cmd == "new":
            from . import scaffold
            try:
                cli_images = _load_cli_images(args)
            except (OSError, ValueError) as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 2
            root = _new_project_path(args.project, cfg)
            spec = scaffold.load_spec(
                prompt=args.task, spec_file=args.spec,
                max_chars=cfg.max_spec_chars)
            _evict_other_local_servers(cfg)
            # One run-scoped collector covers refine + plan + skeleton +
            # implementation, so the closing line aggregates the whole build.
            events_mod.begin_run()
            if cli_images:
                cfg._task_images = cli_images
            try:
                if getattr(args, "refine", False):
                    spec.text = _refine_task_text(cfg, client, root, spec.text,
                                                  "new")
                _new_verify = (args.verify
                               if getattr(args, "verify", None) is not None
                               else cfg.auto_verify)
                if _new_verify and loop._task_named_tests(_new_verify):
                    # BUG-1006: same consent stamp as `auto` above.
                    cfg._tests_user_consent = True
                code = scaffold.run_new(
                    root, cfg, client, spec,
                    apply=args.apply, review=args.review,
                    plan_only=args.plan_only, force=args.force,
                    verbose=True, complex=args.complex,
                    verify=_new_verify,
                    repair_rounds=args.repair if getattr(args, "repair", None) is not None
                    else cfg.auto_repair_rounds,
                    max_tasks=args.max_tasks if getattr(args, "max_tasks", None) is not None
                    else cfg.auto_max_tasks,
                    max_minutes=args.max_minutes
                    if getattr(args, "max_minutes", None) is not None
                    else cfg.auto_max_minutes,
                    keep_going=args.keep_going,
                    design=bool(getattr(args, "design", False)),
                    no_complex=bool(getattr(args, "no_complex", False)),
                    auto_install=bool(getattr(args, "auto_install", False)
                                      or cfg.auto_install_deps),
                    log_command="command: " + " ".join(sys.argv))
            finally:
                if cli_images and hasattr(cfg, "_task_images"):
                    delattr(cfg, "_task_images")
                run_summary = events_mod.end_run()
            line = events_mod.run_line(run_summary)
            if line:
                print("\n" + line, file=sys.stderr)
            else:
                s = client.stats
                print(f"\n[{s['calls']} calls, "
                      f"{s['completion_tokens']} tokens out, "
                      f"{s['seconds']:.0f}s]", file=sys.stderr)
            return code

        if args.cmd == "index":
            root = _root(args)
            workspace.ensure(root, cfg.manage_gitignore, cfg.create_ignore_file)
            idx = index_mod.build(args.paths, cfg,
                                  client=None if args.no_summaries
                                  else roles_mod.client_for(cfg, "summarizer",
                                                            client),
                                  root=root, summarise=not args.no_summaries,
                                  matcher=_matcher(args, root),
                                  resummarise=args.resummarise)
            print(f"Indexed {len(idx.chunks)} units across {len(idx.files)} files "
                  f"({len(idx.code_files)} code, {len(idx.reference_files)} reference) "
                  f"-> {index_mod.state_dir(root)}", file=sys.stderr)
            return 0

        idx = _get_index(args, cfg, client, rebuild=getattr(args, "reindex", False))
        # Evict resident models on other local servers (e.g. Strata <-> Lemonade)
        # before loading this profile so they never fight for VRAM/RAM.
        if _evict_other_local_servers(cfg):
            cfg = _refit_after_evict(args, cfg)
            client = LLMClient(cfg)
        # Load the model here with a clear message rather than stalling
        # silently inside the first gather step.
        client.warmup()
        if args.cmd in ("ask", "chat", "auto", "rpc", "acp") \
                and cfg.refresh_summaries:
            index_mod.refresh_summaries(
                idx, roles_mod.client_for(cfg, "summarizer", client), cfg,
                limit=int(cfg.refresh_summaries))
        agent = Agent(idx, client, cfg)
        # Quiet release check on a daemon thread (pedacito.update): warms the
        # 24 h cache for `pdc update`; never blocks the task, silent when
        # offline or opted out.
        update_mod.check_for_update_async(cfg)
        from . import steering
        if args.cmd in ("ask", "chat") and steering.Steering.available() \
                and not getattr(args, "json", False):
            cfg._interactive = True
            cfg._ask_user = steering.terminal_question
        elog = events_mod.get(_root(args), cfg)
        if getattr(args, "jsonl", False):
            elog.tee = sys.stdout
            sys.stdout = sys.stderr
        events_mod.attach(client, elog)
        elog.emit("session_start", cmd=args.cmd, model=cfg.model,
                  tier=cfg.active_tier, pack=prompts_pack(cfg),
                  fingerprint=prompts_fingerprint(cfg))
        hooks_mod.fire(cfg, _root(args), "session_start", cmd=args.cmd) \
            if hooks_mod.has_hooks(cfg, "session_start", _root(args)) else None

        root = _root(args)
        from . import checkpoint
        resume_context = ""
        if args.cmd == "ask" and getattr(args, "continue_", False):
            cp = checkpoint.latest(root, "ask")
            if cp is None:
                print("No ask checkpoint to continue. Run `pedacito ask` "
                      "once first, or omit --continue.", file=sys.stderr)
                return 2
            resume_context = checkpoint.render(cp)
        elif args.cmd == "chat" and getattr(args, "resume", False):
            cp = checkpoint.latest(root, "chat")
            if cp is None:
                print("No chat checkpoint to resume.", file=sys.stderr)
                return 2
            resume_context = checkpoint.render(cp)
            print("\n" + resume_context, file=sys.stderr)
        if args.cmd in ("ask", "chat", "auto") and getattr(args, "apply", False):
            try:
                workspace.acquire_lock(root)
            except workspace.ProjectBusy as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 2
            _LOCKED.append(root)
        # Slash commands rebind these, so share them through a dict.
        locals_ref = {"cfg": cfg, "client": client, "agent": agent, "idx": idx,
                      "resume_context": resume_context}

        try:
            cli_images = _load_cli_images(args)
        except (OSError, ValueError) as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2

        if args.cmd in ("ask", "auto"):
            # --allow-tool: task-local, validated, and cleared after the run.
            forced = _allow_tool_names(args)
            if forced is None:
                return 2
            cfg._force_tools = forced

        if args.cmd == "explain":
            return _cmd_explain(args, client, agent, images=cli_images or None)

        def _run_task_inner(task: str, apply=None, refine=None, plan=None):
            """Execute one task end to end through the shared inner loop.
            `apply`/`refine`/`plan` override the command-line defaults (the
            `rpc` requests carry them per turn); None means "use the args"."""
            nonlocal idx, agent, cfg, client
            cfg, client, agent = locals_ref["cfg"], locals_ref["client"], locals_ref["agent"]
            idx = locals_ref["idx"]
            if refine:
                task = _refine_task_text(cfg, client, root, task, "ask")
            resume_context = locals_ref.get("resume_context", "")
            if resume_context:
                task = (resume_context + "\n\nNEW TASK\n" + task)
                locals_ref["resume_context"] = ""
            locals_ref["last_result"] = None
            want_apply = bool(args.apply) if apply is None else bool(apply)
            from . import plan as plan_mod
            if plan is None:
                want_plan = getattr(args, "plan", False) or (
                    not getattr(args, "no_plan", False)
                    and plan_mod.should_plan(task, idx, cfg))
            else:
                want_plan = bool(plan)
            if want_plan and not _wants_review(args, cfg):
                if cli_images:
                    cfg._task_images = list(cli_images)
                try:
                    code = plan_mod.run_planned(
                        root, cfg, client, idx, task, apply=want_apply,
                        confirm=_confirm_plan if getattr(args, "review_plan", False)
                        else None, strict=bool(getattr(args, "strict", False)))
                finally:
                    if cli_images and hasattr(cfg, "_task_images"):
                        delattr(cfg, "_task_images")
                fresh = index_mod.Index.load(root)
                if fresh is not None:
                    idx = fresh
                    agent.index = idx
                    locals_ref["idx"] = idx
                if isinstance(code, int):
                    # the planned path reports an exit code; give `rpc` a
                    # result-shaped object so its summary frame is uniform
                    from types import SimpleNamespace
                    tr = SimpleNamespace(reply=None, applied=False, results=[],
                                         steps=[], stats={}, tests_ok=None,
                                         ok=(code == 0), idx=idx)
                    locals_ref["last_result"] = tr
                    return tr
                return code
            tr = loop.run_task(root, cfg, client, agent, idx, task,
                               apply=want_apply, review=_wants_review(args, cfg),
                               images=cli_images or None)
            locals_ref["last_result"] = tr
            idx = tr.idx
            agent.index = idx
            locals_ref["idx"] = idx
            return tr

        def run(task: str, apply=None, refine=None, plan=None):
            """One task end to end, then the telemetry ribbon on stderr
            (config `show_telemetry`; suppressed in --jsonl / rpc modes)."""
            try:
                return _run_task_inner(task, apply=apply, refine=refine,
                                       plan=plan)
            finally:
                _print_telemetry_ribbon(args, locals_ref)
                _clear_forced_tools(locals_ref.get("cfg"))

        def save_checkpoint(task: str):
            """Persist what the last task actually said, for --continue/--resume."""
            tr = locals_ref.get("last_result")
            if tr is None:
                return
            msgs = getattr(agent, "_messages", None) or []
            checkpoint.save(
                root, args.cmd, task, msgs,
                getattr(tr, "reply", "") if tr is not None else "", cfg,
                extra={"steps": list(getattr(tr, "steps", []) or [])[:60],
                       "applied": bool(getattr(tr, "applied", False))})

        if args.cmd == "acp":
            # Agent Client Protocol bridge over the exact same warm engine.
            return cmd_acp(args, cfg, client, idx, root, locals_ref,
                           run, save_checkpoint, elog)
        if args.cmd == "rpc" or getattr(args, "rpc", False):
            # machine-client transport instead of the terminal REPL
            return _cmd_rpc(args, cfg, client, idx, root, locals_ref,
                            run, save_checkpoint, elog)

        if args.cmd == "auto" and _auto_mode_nudge(args, root):
            # The user accepted the nudge: run the very same prompt as a
            # single-pass Task. `auto --plan FILE` is a checklist path, not
            # the ask boolean, so reset the planning knobs before falling
            # through to the ask branch (a true one-pass run, no PLAN.md).
            args.cmd = "ask"
            args.task = str(args.task).strip()
            args.plan = False
            args.no_plan = True
            print("  [running as a single-pass Task (ask)]", file=sys.stderr)

        if args.cmd == "ask":
            json_mode = bool(getattr(args, "json", False))
            ask_task = args.task
            if getattr(args, "max_minutes", None) is not None:
                # BUG-218: a per-task wall-clock cap the caller can set
                # without editing config (0 = no limit).
                cfg.max_task_seconds = max(0, args.max_minutes) * 60
            if getattr(args, "verify_dom", False):
                cfg.verify_dom = True
                # BUG-1004: the flag is the user's per-run consent to load
                # this project's page in the headless browser (the docs sell
                # `ask --verify-dom` as standing alone); allow_shell stays the
                # boundary for gates armed by config or task text instead.
                cfg._dom_user_consent = True
            # --verify-cmd is an in-memory `auto_verify` override for this run
            # (source: --verify-cmd); no config file is written.
            verify_cmd = _ask_verify_command(args, cfg)
            if getattr(args, "save_trajectory", False):
                # One-run override; the config key itself is untouched.
                cfg._save_trajectory = True
                cfg.sources["record_trajectories"] = "--save-trajectory"
            if verify_cmd and loop._task_named_tests(verify_cmd):
                cfg._tests_user_consent = True
            if json_mode:
                # One run-scoped collector covers refine + the task, so turns/
                # elapsed/tokens are exactly this run's model calls.
                events_mod.begin_run()
            if getattr(args, "refine", False):
                ask_task = _refine_task_text(cfg, client, root, ask_task,
                                             "ask")
            run_summary: dict = {}
            snapshot = _ask_workspace_snapshot(root) if json_mode else None
            state = {"changed": None, "diff": "", "verify": None,
                     "verify_ran": False, "emitted": False}

            def _changes():
                """Applied file changes, from the edit results when the run
                applied them and from the pre-run workspace snapshot for the
                planned path (which returns no per-edit records)."""
                if state["changed"] is None:
                    snap_changed, snap_diff = _ask_diff_since(root, snapshot)
                    tr_now = locals_ref.get("last_result")
                    res_changed, res_diff = _ask_result_changes(
                        tr_now, bool(getattr(tr_now, "applied", False)))
                    state["changed"] = sorted(set(snap_changed)
                                              | set(res_changed))
                    state["diff"] = res_diff or snap_diff
                return state["changed"], state["diff"]

            def _finish(code, ok=None):
                """Emit the one --json object (once) and return the exit code;
                exit-code semantics stay exactly as they were."""
                if json_mode and not state["emitted"]:
                    state["emitted"] = True
                    try:
                        changed, diff = _changes()
                        tr_now = locals_ref.get("last_result")
                        if ok is None:
                            ok = _ask_task_ok(args, cfg, tr_now,
                                              state["verify"],
                                              state["verify_ran"])
                        payload = _ask_json_report(
                            cfg, run_summary, ok=ok, files_changed=changed,
                            diff=diff, verify_passed=state["verify"])
                        json_stdout.write(
                            json.dumps(payload, ensure_ascii=False) + "\n")
                        json_stdout.flush()
                    finally:
                        if snapshot is not None:
                            snapshot.cleanup()
                return code

            try:
                outcome = run(ask_task)
            except KeyboardInterrupt:
                if json_mode:
                    run_summary.update(events_mod.end_run())
                print("\nCancelled. Nothing further was applied; "
                      "`pedacito restore` undoes anything already written.",
                      file=sys.stderr)
                return _finish(130, ok=False)
            except LLMError:
                if json_mode:
                    run_summary.update(events_mod.end_run())
                elog.emit("exit", code=1)
                _finish(1, ok=False)
                raise
            else:
                if json_mode:
                    run_summary.update(events_mod.end_run())
            try:
                save_checkpoint(ask_task)
            except (OSError, ValueError):
                pass                 # checkpointing must not lose the task
            except KeyboardInterrupt:
                print("\nCancelled. Nothing further was applied; "
                      "`pedacito restore` undoes anything already written.",
                      file=sys.stderr)
                return _finish(130, ok=False)
            print("\n" + _usage_line(client), file=sys.stderr)
            from . import replay as replay_mod
            replay_mod.report(client)
            tr = locals_ref.get("last_result")
            if _safe_mode_policy_refusal(cfg, tr):
                print("SAFE MODE REFUSAL: the requested edit/apply was blocked "
                      "by policy; no changes were applied.", file=sys.stderr)
                elog.emit("exit", code=1)
                return _finish(1, ok=False)
            changed, diff = _changes() if snapshot is not None else ([], "")
            applied_work = bool(
                getattr(args, "apply", False)
                and (bool(changed) or getattr(tr, "applied", False)
                     or (isinstance(outcome, int) and outcome == 0)))
            state["verify"], state["verify_ran"] = _ask_verify_outcome(
                root, cfg, verify_cmd, tr, applied=applied_work)
            note = _red_verdict_note(args, tr)
            if note:
                print("\n" + note, file=sys.stderr)
            strict = (_strict_replay_error(args, client)
                      or _strict_task_error(args, tr))
            if strict:
                print(f"ERROR: {strict}", file=sys.stderr)
                elog.emit("exit", code=1)
                return _finish(1, ok=False)
            # BUG-212: reserve exit 0 for runs that landed work. An --apply
            # run whose every edit block failed used to exit 0 with only
            # [FAIL] lines as the signal; an autonomous caller had no cheap
            # verdict. An honest "No changes:" declaration still passes,
            # report-only tasks have no unaccepted edit clauses, and review
            # sign-off stays a human decision, not a CI failure.
            if tr is not None and not _wants_review(args, cfg):
                if getattr(tr, "ok", None) is False:
                    # BUG-313: the planned path can exit 1 with ZERO failed
                    # tasks when --strict rejects a task's edits/tests; the
                    # old "reported failed tasks" text contradicted the
                    # loop's own "[N done, 0 failed]" summary.
                    print("ERROR: the planned run did not finish cleanly "
                          "(failed tasks, or --strict rejected a task's "
                          "edits/tests)", file=sys.stderr)
                    elog.emit("exit", code=1)
                    return _finish(1, ok=False)
                if getattr(tr, "budget_hit", False):
                    # The task stopped because it exhausted its wall-clock or
                    # output-token budget (--max-minutes / max_task_seconds):
                    # say so plainly and exit non-zero -- a run that was cut
                    # short is not a clean finish even when some edits landed.
                    print("stopped: max-minutes (task budget exhausted)",
                          file=sys.stderr)
                    elog.emit("exit", code=1)
                    return _finish(1, ok=False)
                if (getattr(args, "apply", False)
                        and not getattr(tr, "applied", False)
                        and not loop._is_noop(getattr(tr, "reply", "") or "")):
                    results = getattr(tr, "results", []) or []
                    if results:
                        print(f"ERROR: NOTHING APPLIED: {len(results)}/"
                              f"{len(results)} edit block(s) failed; zero "
                              "files were changed", file=sys.stderr)
                        elog.emit("exit", code=1)
                        return _finish(1, ok=False)
                    if getattr(tr, "unaccepted", None):
                        print("ERROR: NOTHING APPLIED: no task clause was "
                              "addressed by an edit", file=sys.stderr)
                        elog.emit("exit", code=1)
                        return _finish(1, ok=False)
            elog.emit("exit", code=0)
            return _finish(0)

        if args.cmd == "auto":
            # One run-scoped collector covers refine + planning + every task
            # + post-run verification; the closing line aggregates the run.
            events_mod.begin_run()
            if cli_images:
                cfg._task_images = list(cli_images)
            try:
                code = _cmd_auto(args, cfg, client, idx, root)
            finally:
                _clear_forced_tools(cfg)
                if cli_images and hasattr(cfg, "_task_images"):
                    delattr(cfg, "_task_images")
                run_summary = events_mod.end_run()
            line = events_mod.run_line(run_summary)
            if line:
                print("\n" + line, file=sys.stderr)
            strict = _strict_replay_error(args, client)
            if strict:
                print(f"ERROR: {strict}", file=sys.stderr)
                return 1
            return code

        # chat: interactive loop with the index kept warm between tasks
        def banner():
            """One-line status shown at the start of a chat session."""
            bits = [f"model {cfg.model}"]
            if cfg.active_profile:
                bits.insert(0, f"profile {cfg.active_profile}")
            bits.append("writes ON" if args.apply else "dry run")
            return " | ".join(bits)

        print(f"Index is warm. {banner()}", file=sys.stderr)
        print("Type a task, or /help for commands.", file=sys.stderr)

        while True:
            try:
                task = input("\n> ").strip()
            except (EOFError, KeyboardInterrupt):
                print(file=sys.stderr)
                break
            if not task:
                continue
            if task.lower() in {"quit", "exit", "q"}:
                break
            if task.startswith("/"):
                if _chat_command(task, args, cfg, locals_ref) is False:
                    break
                cfg, client, agent = locals_ref["cfg"], locals_ref["client"], locals_ref["agent"]
                continue
            try:
                if steering.Steering.available() and cfg.allow_steering:
                    with steering.Steering() as steer:
                        locals_ref["cfg"]._steer = steer.queue
                        try:
                            run(task)
                        finally:
                            locals_ref["cfg"].__dict__.pop("_steer", None)
                else:
                    run(task)
                try:
                    save_checkpoint(task)
                except (OSError, ValueError):
                    pass                 # checkpointing must not end the session
            except KeyboardInterrupt:
                # Ctrl-C stops the current task, never the whole session.
                try:
                    locals_ref["client"].cancel()
                except Exception:
                    pass
                print("\n  [cancelled; the session is still open -- edits "
                      "already written can be undone with `pedacito restore`]",
                      file=sys.stderr)
            except LLMError as e:
                print(f"\nERROR: {e}", file=sys.stderr)
        if (sys.stdin.isatty() and sys.stdout.isatty()
                and bool(getattr(cfg, "show_update_reminder", True))):
            reminder = update_mod.active_dev_reminder(
                cfg, lang=getattr(cfg, "language", "en"))
            if reminder:
                print(reminder, file=sys.stderr)
        strict = _strict_replay_error(args, client)
        if strict:
            print(f"ERROR: {strict}", file=sys.stderr)
            return 1
        return 0

    except LLMError as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        try:
            workspace.log_event(_root(args), f"ERROR: {e}", "ERROR")
        except Exception:
            pass                       # no project root yet; nothing to log to
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
