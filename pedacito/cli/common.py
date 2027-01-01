"""CLI implementation helpers, loaded only when a command is dispatched."""
# ruff: noqa: F401


from __future__ import annotations

import argparse
import fnmatch
import functools
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from .. import __version__
from .. import checkpoints as checkpoints_mod
from .. import config
from .. import config_editor
from .. import discovery
from .. import events as events_mod
from .. import fileio
from .. import hooks as hooks_mod
from .. import i18n
from .. import index as index_mod
from .. import importers as importers_mod
from .. import llm as llm_mod
from .. import loop
from .. import modelcard
from .. import profiles as profiles_mod
from .. import roles as roles_mod
from .. import security
from .. import update as update_mod
from .. import workspace
from ..agent import Agent
from ..config import (Config, ConfigError, REFERENCE_TEMPLATE, TEMPLATE,
                     USER_CONFIG, _ask, _guess_tier, apply_safe_mode,
                     auto_fit, cost_blind_warning, fill_default_prices,
                     find_project_config, interactive_setup,
                     is_placeholder_model, is_placeholder_profile,
                     is_project_config_path, load as load_config,
                     write_template)
from ..llm import CancelledError, LLMClient, LLMError, estimate_tokens
from ..select import CODE_EXTS, REFERENCE_EXTS, Matcher, is_venv_dir, select



_PROCESS_START = time.time()
_LOCKED: list = []
_CODEMOD_ACTIONS = ("list", "preview", "apply")

def _load_cli_images(args) -> list[dict]:
    """Load and validate any --image paths passed on the CLI."""
    paths = list(getattr(args, "image", None) or ())
    if not paths:
        return []
    from .. import imagegen
    if len(paths) > imagegen.MAX_IMAGE_ATTACHMENTS:
        raise ValueError(
            f"Too many --image attachments ({len(paths)}; max {imagegen.MAX_IMAGE_ATTACHMENTS})."
        )
    return [imagegen.load_image_attachment(p) for p in paths]


def _root(args) -> Path:
    """--root if given, otherwise inferred from the paths."""
    if getattr(args, "root", None):
        return Path(args.root).expanduser().resolve()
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
    from .. import imagegen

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
            data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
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


# Index inspection commands read the local index only; they never call a model.
_OFFLINE_INDEX_COMMANDS = frozenset({"map", "files", "cost"})


def _local_endpoint(cfg) -> bool:
    """Whether `cfg` targets a self-hosted (non-hosted) endpoint, for the
    Tier-0 auto-micro-calibration guard. Never raises."""
    try:
        from ..config import _endpoint_is_local
        return bool(_endpoint_is_local(
            str(getattr(cfg, "base_url", "") or ""),
            str(getattr(cfg, "provider", "") or "")))
    except Exception:
        return False


def _apply_cli_persona_overrides(cfg: Config, args, root_dir: Path | None = None) -> Config:
    """Apply --persona-pack and --agent-role/--persona CLI overrides cleanly."""
    from .. import personas as personas_mod

    pack_arg = getattr(args, "persona_pack", None)
    if pack_arg is not None:
        try:
            pack_id = personas_mod.validate_persona_pack_id(
                pack_arg, allow_default=True)
            if pack_id != personas_mod.DEFAULT_PACK_ID:
                personas_mod.load_persona_pack(pack_id)
        except personas_mod.PersonaPackError as exc:
            raise ConfigError(str(exc)) from exc
        cfg.persona_pack = pack_id
        cfg.picard_mode = (pack_id == "the_captain")
        cfg.sources = dict(getattr(cfg, "sources", {}) or {})
        cfg.sources["persona_pack"] = "--persona-pack"

    cmd_name = getattr(args, "cmd", "")
    explicit_role = str(
        getattr(args, "agent_role", None)
        or getattr(args, "persona", None)
        or ""
    ).strip()
    role_name = explicit_role or (
        str(getattr(cfg, "default_persona", "") or "").strip()
        if cmd_name in ("ask", "chat", "auto") else ""
    )
    allowed_cmds = ("ask", "chat", "auto", "explain", "plan")
    if role_name and (cmd_name in allowed_cmds or explicit_role):
        try:
            persona = personas_mod.load_persona(role_name, root_dir)
            cfg = personas_mod.apply_persona_to_config(
                cfg, persona, root=root_dir)
        except personas_mod.PersonaError as exc:
            raise ConfigError(str(exc)) from exc
    return cfg


def _config(args) -> Config:
    """Load the Config from files/profile, then apply command-line overrides."""
    # `config` must be able to inspect a file that lacks the mandatory vram_gb.
    cmd = getattr(args, "cmd", "")
    # `index --no-summaries` is a purely local static build and `acp` must
    # answer initialize/session/new before any model is reachable, so neither
    # may demand vram_gb or a running server up front (DF-026, DF-015). A real
    # ACP prompt still builds an LLMClient and reaches the server on the turn.
    # `map`/`files`/`cost` only read the local index (DF-026).
    offline_static = (cmd == "acp"
                      or cmd in _OFFLINE_INDEX_COMMANDS
                      or (cmd == "index"
                          and getattr(args, "no_summaries", False)))
    root_dir = _root(args)
    explicit = getattr(args, "config", None)
    requested_profile = getattr(args, "profile", None)
    try:
        cfg = load_config(root=root_dir, explicit=explicit,
                          profile=requested_profile,
                          require_hardware=(cmd not in ("config", "tui")
                                            and not offline_static),
                          warn_budgets=not offline_static,
                          upgrade_user_config=not (
                              cmd == "config" and getattr(args, "reference", False)))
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
        cfg.sources["auto_route_specialties"] = (
            getattr(args, "auto_route_source", None) or "--auto-delegate")
    if getattr(args, "no_auto_route", False):
        cfg.auto_route_specialties = False
        cfg.sources["auto_route_specialties"] = (
            getattr(args, "no_auto_route_source", None) or "--no-auto-delegate")
    if getattr(args, "creative", False):
        cfg.creative_mode = True
        cfg.sources["creative_mode"] = "--creative"
    if getattr(args, "critic", False):
        cfg.critic_pass = True
        cfg.sources["critic_pass"] = "--critic"
    critic_profile = getattr(args, "critic_profile", None)
    if critic_profile:
        cfg.critic_profile = str(critic_profile).strip()
        cfg.sources["critic_profile"] = "--critic-profile"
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
    # `--sandbox-mode` applies BEFORE `apply_safe_mode` so that safe mode (which
    # pins `sandbox_mode = "read-only"` and `sandbox = true` in
    # `_SAFE_MODE_FORCED`) can never be weakened by `--safe-mode --sandbox-mode off`.
    sandbox_mode = getattr(args, "sandbox_mode", None)
    if sandbox_mode:
        cfg.sandbox_mode = str(sandbox_mode).strip().lower()
        # `--sandbox-mode off` is the legacy `sandbox = false` opt-out; any
        # other value re-enables the sandbox.
        cfg.sandbox = (cfg.sandbox_mode != "off")
        cfg.sources["sandbox_mode"] = "--sandbox-mode"
        cfg.sources["sandbox"] = "--sandbox-mode"
    if getattr(args, "safe_mode", False):
        apply_safe_mode(cfg)
    # A measured model card (`pedacito calibrate`) fills settings the user
    # left at their defaults; explicit values always win. Applied BEFORE
    # auto_fit so the fit sees the card's context window and speeds -- the
    # same order `pdc config --profile NAME --resolved` uses, so live runs
    # and the resolved display never disagree (ARCH-25).
    if getattr(args, "cmd", "") not in ("config", "calibrate"):
        modelcard.apply(cfg)
    # WP-9012 (ARCH-25 / Tier-0): automatically micro-calibrate the FIRST time
    # an unseen LOCAL model is loaded, on interactive model-run commands only.
    # Best-effort and tightly guarded -- an unreachable or mocked server makes
    # `auto_micro_calibrate` abstain (it returns None after failing its probes
    # in milliseconds), and every step is wrapped so it can never break a run.
    # The card is re-applied afterwards so auto_fit sees the measured speeds.
    cmd_name = getattr(args, "cmd", "")
    modality = str(getattr(cfg, "modality", "") or "").strip().lower()
    if (cmd_name in _MODEL_RUN_COMMANDS
            and cmd_name != "calibrate"
            and modality != "image"
            and not offline_static
            and bool(getattr(cfg, "auto_micro_calibrate", True))
            and _local_endpoint(cfg)):
        try:
            existing = modelcard.load(cfg)
        except Exception:
            existing = None
        if existing is None or existing.get("_needs_recalibrate"):
            model_name = str(getattr(cfg, "model", "") or "").strip()
            if model_name:
                print(f"[calibrating {model_name} (one-time micro-probe)...]",
                      file=sys.stderr)
            try:
                if modelcard.auto_micro_calibrate(cfg):
                    modelcard.apply(cfg)
            except Exception:
                pass
    # Fit token budgets to the server's real context window before any request;
    # `config` skips this so it reports the true sources. `tui` starts before
    # any model connection and fits lazily when its first task runs.
    if getattr(args, "cmd", "") not in ("config", "tui") and not offline_static:
        # BUG-013: only an actual model-run command may print the `[auto-fit]`
        # hardware banner. An explicit allowlist (rather than a denylist that
        # every new non-run command has to remember to join) keeps `diagnose`,
        # `how`, `checkpoints`, `codemod`, `plan --check` and friends quiet.
        _auto_fit_verbose = getattr(args, "cmd", "") in _MODEL_RUN_COMMANDS
        if not _auto_fit_verbose:
            auto_fit(cfg, verbose=False)
        else:
            # Suppress routine internal budget-reallocation jargon when
            # auto-fit resolves it cleanly (e.g. "max_gathered_chars: 24,000
            # -> 1,024 ... safety minimum"); keep genuine [config warning]
            # lines and actionable failures visible on stderr.
            import contextlib
            import io
            _fit_buf = io.StringIO()
            try:
                with contextlib.redirect_stderr(_fit_buf):
                    auto_fit(cfg, verbose=True)
            finally:
                for _line in _fit_buf.getvalue().splitlines():
                    if _line.startswith("[config warning]"):
                        print(_line, file=sys.stderr)
                    elif _line.startswith("[auto-fit]"):
                        _body = _line[len("[auto-fit]"):].strip()
                        _kept = [
                            _p.strip() for _p in _body.split("; ")
                            if re.search(
                                r"warning:|spill|exceed|does not fit|no room|"
                                r"failed|error|cannot", _p, re.IGNORECASE)
                        ]
                        if _kept:
                            print("[auto-fit] " + "; ".join(_kept),
                                  file=sys.stderr)
    cfg = _apply_cli_persona_overrides(cfg, args, _root(args))
    cfg._root = str(_root(args)) \
        if (getattr(args, "paths", None) or getattr(args, "project", None)) \
        else ""
    if (cmd in ("ask", "chat", "auto", "explain", "new", "goal")
            and not getattr(args, "json", False)
            and not getattr(args, "jsonl", False)
            and not getattr(args, "rpc", False)):
        _install_redacting_stdout(cfg)
    return cfg


def _light_config(args) -> Config:
    """Config for commands that never talk to a model (no vram_gb needed)."""
    cfg = load_config(root=_root(args),
                      explicit=getattr(args, "config", None),
                      profile=getattr(args, "profile", None),
                      require_hardware=False, warn_budgets=False)
    if getattr(args, "safe_mode", False):
        apply_safe_mode(cfg)
    cfg = _apply_cli_persona_overrides(cfg, args, _root(args))
    return cfg


def _cancel_token(cfg) -> bool:
    """True when the run's cancellation token is set (a threading.Event, any
    object with `is_set()`, or a callable predicate, read off the config)."""
    source = getattr(cfg, "_cancel_event", None)
    if source is None:
        return False
    checker = getattr(source, "is_set", None)
    try:
        if callable(checker):
            return bool(checker())
        if callable(source):
            return bool(source())
        return bool(source)
    except Exception:
        return False


def _refresh(idx, args, cfg, root: Path, verbose: bool = True):
    """Bring a loaded index back in line with what is on disk.

    Files edited between sessions are re-chunked (fast, local); summaries
    survive by content hash, so only changed parts lose theirs.
    """
    def _cancel():
        """Raise when the run's Stop token is set (checked between files)."""
        if _cancel_token(cfg):
            raise CancelledError("refresh cancelled (Stop pressed)")

    # Propagate the run's Stop token into the index's incremental save so
    # `save_files` aborts a long batch write too.
    saved_cancel = getattr(idx, "cancel_event", None)
    idx.cancel_event = getattr(cfg, "_cancel_event", None)
    try:
        changed, missing = idx.stale()
        # stale() may refresh recorded [mtime, size] entries; persist ONLY those
        # (plus changed/missing/added) so the next run can skip the hashes
        # without rewriting every unchanged file in the repo.
        refreshed_stat_files = list(idx.refreshed_stat_files)
        for rel in missing:
            idx.forget(rel)
        for rel in changed:
            _cancel()
            idx = index_mod.reindex_file(idx, rel, cfg, save=False)

        # Files added since the last index. indexable_exts(cfg) normalises
        # extensionless `extra_extensions` (e.g. "Justfile" -> "justfile") exactly
        # like a clean build, so an incremental refresh never drops them.
        exts = index_mod.indexable_exts(cfg)
        root_resolved = Path(root).resolve()
        select_paths = _project_paths(args, root)
        on_disk = set()
        for f in select(select_paths, root, _matcher(args, root), exts):
            try:
                on_disk.add(f.resolve().relative_to(root_resolved).as_posix())
            except ValueError:
                on_disk.add(f.name)
        added = sorted(on_disk - set(idx.files))

        # WP-9101: files that still exist but are no longer selected (an ignore or
        # extension rule changed) must be dropped so the index matches a clean
        # rebuild. Check against the whole root so a subpath refresh (e.g. `ask
        # tests/foo.py`) never forgets files merely outside its requested scope.
        full_root = all(Path(p).resolve() == root_resolved for p in select_paths)
        still_selected = on_disk if full_root else set()
        if not full_root:
            for f in select([str(root)], root, _matcher(args, root), exts):
                try:
                    still_selected.add(f.resolve().relative_to(root_resolved).as_posix())
                except ValueError:
                    pass
        now_ignored = []
        for rel in sorted(set(idx.files) - still_selected):
            if (root / rel).exists():
                idx.forget(rel)
                now_ignored.append(rel)

        if verbose and (changed or missing or added or now_ignored):
            bits = []
            if changed:
                bits.append(f"{len(changed)} changed")
            if missing:
                bits.append(f"{len(missing)} removed")
            if added:
                bits.append(f"{len(added)} new")
            if now_ignored:
                bits.append(f"{len(now_ignored)} ignored")
            print(f"  index refreshed ({', '.join(bits)})", file=sys.stderr)

        # Splice new files in rather than rebuilding, which would discard every
        # cached summary.
        for rel in added:
            _cancel()
            idx = index_mod.reindex_file(idx, rel, cfg, save=False)
        if verbose and added:
            print("  new files need summaries: run `pedacito index` when convenient",
                  file=sys.stderr)

        if changed or missing or added or refreshed_stat_files or now_ignored:
            # WP-9101: incremental persistence -- rewrite only the files that
            # actually changed (plus stat-only refreshes), never the whole repo.
            idx.save_files(changed + missing + added + refreshed_stat_files
                           + now_ignored)
        return idx
    finally:
        idx.cancel_event = saved_cancel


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
        from .. import servers as servers_mod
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


def _cli_task_context_preflight(args, cfg, client, task: str) -> tuple[bool, bool]:
    """Fail before index summarisation when the task alone cannot fit.

    Returns ``(proceed, summarise_ok)``: an impossible task raises ``LLMError``
    from the same W057 preflight used by each phase (zero wire POSTs), while a
    task that only fits with little/no headroom for the phase system/tools
    prompt defers index summaries so the real phase preflight decides without
    spending a summary POST first.
    """
    from ..loop.answer import preflight_context_budget

    text = str(task or "").strip()
    if not text:
        return True, True
    if int(getattr(cfg, "context_tokens", 0) or 0) <= 0:
        return True, True
    if not callable(getattr(client, "estimate_tokens", None)):
        return True, True
    if getattr(args, "cmd", "") == "auto":
        phase = "planning"
        requested = int(getattr(cfg, "max_tokens_plan", 0) or 0)
    elif str(getattr(args, "execution_mode", "") or "") == "interleaved":
        phase = "interleaved"
        requested = int(getattr(cfg, "max_tokens_answer", 0) or 0)
    elif bool(getattr(args, "creative", False)):
        phase = "answer"
        requested = int(getattr(cfg, "max_tokens_answer", 0) or 0)
    elif str(getattr(args, "execution_mode", "") or "") == "two_phase":
        phase = "gather"
        requested = int(getattr(cfg, "max_tokens_step", 0) or 0)
    else:
        phase = "answer"
        requested = int(getattr(cfg, "max_tokens_answer", 0) or 0)
    if requested <= 0:
        requested = 256
    messages = [{"role": "user", "content": text}]
    min_reply = min(max(1, requested), 256)
    preflight_context_budget(
        cfg, client, messages, requested, phase=phase, task=text,
        min_reply_tokens=min_reply, allow_shrink_reply=False)
    try:
        preflight_context_budget(
            cfg, client, messages, requested, phase=phase, task=text,
            extra_tokens=512, min_reply_tokens=min_reply,
            allow_shrink_reply=False)
        return True, True
    except LLMError:
        return True, False


def _get_index(args, cfg, client, rebuild: bool, summarise: bool = True):
    """Load and refresh the project's index, or build it if none exists or
    `rebuild` is set."""
    root = _root(args)
    # WP-9101: auto-migrate a legacy JSON-era index or outdated
    # sessions/calibration state on open (idempotent, fast no-op when already
    # current). Best-effort: a migration failure must never abort the command.
    try:
        from .. import migrations as migrations_mod
        migrations_mod.detect_and_migrate_workspace(root, cfg, refresh_index=False)
    except Exception as exc:
        print(f"[warn] workspace migration skipped ({root}): {exc}",
              file=sys.stderr)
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


def _tree_sitter_report() -> str:
    """One `config --doctor` probe line: whether tree-sitter powers the exact
    syntax checks, and when it does not, why not. An unsafe tree-sitter
    (>=0.26, py-tree-sitter#472) silently disables the chunker and every
    edit then gets only regex-level syntax feedback -- the probe makes that
    degradation visible where the user can fix it."""
    from .. import chunker_ts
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
    from .. import env_resolve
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






def _allow_tool_names(args) -> tuple[str, ...] | None:
    """The validated `--allow-tool NAME` values (repeatable), or None after
    printing why one is not an action name."""
    from .. import tools as tools_mod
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


_ASSIGN_STDOUT_HINTS = (
    "password", "passwd", "secret", "token", "apikey", "api_key", "api-key",
    "auth_key", "auth-key", "access_key", "access-key", "private_key",
    "private-key", "credential", "api_secret", "api-secret", "access_token",
    "access-token", "auth_token", "auth-token", "client_secret",
    "client-secret", "authorization", "-----begin ",
)


def _scrub_cli_stdout(text: str, cfg=None) -> str:
    """Redact secret canaries identically to persisted logs."""
    raw = str(text or "")
    if not raw:
        return ""
    if cfg is not None and not getattr(cfg, "redact_secrets", True):
        return raw
    return loop.safe_text(raw, cfg)


class _RedactingStdout:
    """Line/token-aware stdout wrapper redacting secret canaries (R6-NEW-06).

    Buffers incomplete lines when assignment/PEM markers are present and holds
    a trailing non-whitespace token during streaming flushes so split secret
    canaries cannot slip across chunk boundaries, while still flushing normal
    prompts (e.g. ``> ``) immediately.
    """

    def __init__(self, raw_stream, cfg=None) -> None:
        self._raw = raw_stream
        self._cfg = cfg
        self._buf = ""
        self._in_pem = False
        self._lock = threading.RLock()

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        text = str(s or "")
        if not text:
            return 0
        if self._cfg is not None and not getattr(self._cfg, "redact_secrets", True):
            with self._lock:
                if self._buf:
                    self._raw.write(self._buf)
                    self._buf = ""
                return self._raw.write(text)
        with self._lock:
            self._buf += text
            self._drain_complete_locked()
        return len(text)

    def _drain_complete_locked(self) -> None:
        while "\n" in self._buf:
            idx = self._buf.find("\n")
            line = self._buf[:idx + 1]
            if "-----BEGIN " in line and "-----END " not in line:
                self._in_pem = True
            if self._in_pem:
                end_pos = self._buf.find("-----END ")
                if end_pos == -1:
                    if len(self._buf) < 65_536:
                        return
                    self._in_pem = False
                else:
                    nl_after = self._buf.find("\n", end_pos)
                    if nl_after == -1:
                        if len(self._buf) < 65_536:
                            return
                        block = self._buf
                        self._buf = ""
                    else:
                        block = self._buf[:nl_after + 1]
                        self._buf = self._buf[nl_after + 1:]
                    self._in_pem = False
                    self._raw.write(_scrub_cli_stdout(block, self._cfg))
                    continue
            self._buf = self._buf[idx + 1:]
            self._raw.write(_scrub_cli_stdout(line, self._cfg))
        if len(self._buf) > 16_384 and not self._in_pem:
            split_at = self._buf.rfind(" ", 0, len(self._buf) - 512)
            if split_at <= 0:
                split_at = len(self._buf) - 512
            head = self._buf[:split_at]
            self._buf = self._buf[split_at:]
            self._raw.write(_scrub_cli_stdout(head, self._cfg))

    def flush(self) -> None:
        with self._lock:
            if (self._buf and not self._in_pem
                    and not any(h in self._buf.lower()
                                for h in _ASSIGN_STDOUT_HINTS)):
                # Flush everything up through the last whitespace so prompts
                # (`> `) and completed words stream immediately, while any
                # still-growing trailing token (potential split `sk-...`) waits
                # for whitespace, newline, or flush_final().
                last_ws = -1
                for idx in range(len(self._buf) - 1, -1, -1):
                    if self._buf[idx].isspace():
                        last_ws = idx
                        break
                if last_ws >= 0:
                    head = self._buf[:last_ws + 1]
                    self._buf = self._buf[last_ws + 1:]
                    self._raw.write(_scrub_cli_stdout(head, self._cfg))
            self._raw.flush()

    def flush_final(self) -> None:
        with self._lock:
            if self._buf:
                rest = self._buf
                self._buf = ""
                self._in_pem = False
                self._raw.write(_scrub_cli_stdout(rest, self._cfg))
            self._raw.flush()

    def __getattr__(self, name: str):
        return getattr(self._raw, name)


def _install_redacting_stdout(cfg=None) -> None:
    """Wrap `sys.stdout` with `_RedactingStdout` for plain-text CLI output."""
    if cfg is not None and not getattr(cfg, "redact_secrets", True):
        return
    cur = sys.stdout
    if isinstance(cur, _RedactingStdout):
        cur._cfg = cfg
        return
    sys.stdout = _RedactingStdout(cur, cfg)


def _flush_redacting_stdout() -> None:
    """Flush any buffered plain-text CLI stdout through redaction."""
    cur = sys.stdout
    fn = getattr(cur, "flush_final", None)
    if callable(fn):
        try:
            fn()
        except BrokenPipeError:
            raise
        except Exception:
            pass


_CLI_POLICY_FP: str | None = None


def _clear_cli_grants(cfg_obj=None, *, clear_session: bool = False) -> None:
    """W074: clear CLI run-scoped (or session-scoped) permission grants."""
    from .. import session_ctx
    sess = session_ctx.current_session()
    brokers: list = []
    if sess is not None and getattr(sess, "permission_broker", None) is not None:
        brokers.append(sess.permission_broker)
    disp = sys.modules.get("pedacito.cli.dispatch")
    if disp is not None:
        cb = getattr(disp, "_cli_broker", None)
        if cb is not None and cb not in brokers:
            brokers.append(cb)
    cur_handler = security.permission_handler()
    if cur_handler is not None and cur_handler not in brokers:
        brokers.append(cur_handler)
    for b in brokers:
        fn = getattr(
            b,
            "clear_session_grants" if clear_session else "clear_run_grants",
            None,
        )
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
        if clear_session:
            for attr in ("_session_allows", "_external_write_allows",
                         "_local_service_allows", "_run_allows"):
                s = getattr(b, attr, None)
                if isinstance(s, set):
                    s.clear()


def _revalidate_cli_policy_and_grants(cfg_obj=None) -> bool:
    """W074: expire CLI session grants whenever managed/project policy changes."""
    global _CLI_POLICY_FP
    from .. import policy as policy_mod
    from .. import session_ctx
    sess = session_ctx.current_session()
    eff_cfg = cfg_obj if cfg_obj is not None else getattr(sess, "cfg", None)
    root = (getattr(sess, "root", None)
            or getattr(eff_cfg, "_root", None) or None)
    if eff_cfg is None and root is None:
        return False
    fp = policy_mod.policy_fingerprint(eff_cfg, root)
    changed = False
    if _CLI_POLICY_FP is None:
        _CLI_POLICY_FP = fp
    elif fp != _CLI_POLICY_FP:
        _CLI_POLICY_FP = fp
        changed = True
    pol = getattr(sess, "policy", None) if sess is not None else None
    if pol is not None and hasattr(pol, "revalidate"):
        try:
            if pol.revalidate():
                changed = True
        except Exception:
            pass
    if changed:
        _clear_cli_grants(eff_cfg, clear_session=True)
    return changed


def _clear_forced_tools(cfg_obj) -> None:
    """Reset task-local `--allow-tool` overrides, flush redacted stdout, and clear run grants."""
    _flush_redacting_stdout()
    _clear_cli_grants(cfg_obj, clear_session=False)
    _revalidate_cli_policy_and_grants(cfg_obj)
    if cfg_obj is not None:
        cfg_obj._force_tools = ()


def _configure_stdio() -> None:
    """Make stdout/stderr UTF-8 with replacement so non-ASCII output cannot
    raise UnicodeEncodeError on Windows code pages. Streams without
    `reconfigure` (StringIO harnesses) are skipped."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _preparse_lang(argv=None) -> str:
    """Resolve the active CLI language before `build_parser()` runs, so
    `pdc --lang es --help` and `pdc <subcmd> --lang es --help` print
    localized descriptions and help text."""
    import tomllib

    from ..command_aliases import extract_cli_lang

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    cli_lang = extract_cli_lang(raw_argv)
    cfg_stub = None
    if cli_lang is None and not os.environ.get("PEDACITO_LANG") \
            and not os.environ.get("PEDACITO_LANGUAGE"):
        try:
            if USER_CONFIG.is_file():
                data = tomllib.loads(USER_CONFIG.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    raw_lang = data.get("language")
                    if not raw_lang and isinstance(data.get("universal"), dict):
                        raw_lang = data["universal"].get("language")
                    if isinstance(raw_lang, str) and raw_lang.strip():
                        cfg_stub = SimpleNamespace(language=raw_lang.strip())
        except Exception:
            cfg_stub = None
    lang = i18n.detect_lang(cli_lang, cfg=cfg_stub)
    i18n.set_current_lang(lang)
    return lang



_NON_MODEL_COMMANDS = frozenset({
    "restore", "checkpoints", "checkout", "undo", "history", "context",
    "export", "doctor", "pkg", "redteam", "artifacts", "agents", "schedule",
    "deps", "bundle", "tools", "autopsy", "prompt", "plan", "codemod",
    "import", "tests", "webcheck", "domcheck", "parsers", "models", "profile",
    "profiles", "skills", "memory", "trust", "prune", "reset", "worktree",
    "daemon", "recover", "lsp", "mcp", "procs", "serve", "update", "setup",
    "diagnose", "how",
})

# BUG-013: the commands that actually drive a model run and may therefore print
# the `[auto-fit]` hardware banner on stderr. Everything else stays quiet.
_MODEL_RUN_COMMANDS = frozenset({
    "ask", "chat", "auto", "new", "goal", "eval", "calibrate", "bench",
    "review",
})


SECRETISH = {"api_key"}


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


ASK_JSON_DIFF_LIMIT = 200_000


PLAN_STARTER = """# Plan

Goal: describe the change in one or two lines.

- [ ] Read the files and tests this change touches.
- [ ] Implement the change in the smallest coherent step.
- [ ] Add or update the tests that prove the change.
- [ ] Run the tests and the project checks, then fix any regression.
"""


_PREFETCH_LANGUAGES = (
    "python", "javascript", "typescript", "tsx", "html", "css",
    "go", "rust", "json", "yaml",
)


_CONTEXT_PATH_RE = re.compile(
    r"(?<![\w./\\-])((?:[\w.-]+[/\\])*[\w.-]+\.[A-Za-z][A-Za-z0-9]{0,7})"
    r"(?![\w/\\-])")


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


_RECOVER_MAY_HAVE_MUTATED = frozenset({
    "restore_failed", "restore_partial", "terminal_not_durable",
})


_SKILL_ACTIONS = ("list", "show", "add", "create", "draft", "rm", "delete",
                  "doctor")


_SYNC_ORIGINALS: dict[str, object] = {}


def _sync_cli_overrides(target_globals: dict) -> None:
    package = sys.modules.get("pedacito.cli")
    if package is None:
        return
    names = ("LLMClient", "_get_index", "USER_CONFIG", "load_config",
             "auto_fit", "_ask", "_scan_hosted", "_scan_calibrate")
    pkg_vars = vars(package)
    for name in names:
        if name not in _SYNC_ORIGINALS and name in globals():
            _SYNC_ORIGINALS[name] = globals()[name]
        if name not in pkg_vars:
            continue
        pkg_val = pkg_vars[name]
        orig = _SYNC_ORIGINALS.get(name)
        for namespace in (globals(), target_globals):
            cur = namespace.get(name)
            # Only push package -> submodule when the package carries a real
            # override (not a stale copy of the default) OR the target hasn't
            # been monkeypatched directly on the submodule.
            if pkg_val is not orig or cur is orig or cur is None:
                namespace[name] = pkg_val


def forward_handlers(namespace: dict, names: list[str]) -> None:
    """Keep direct submodule handler calls compatible with CLI monkeypatches."""
    for name in names:
        handler = namespace[name]

        @functools.wraps(handler)
        def forwarded(*args, __handler=handler, **kwargs):
            _sync_cli_overrides(namespace)
            return __handler(*args, **kwargs)

        namespace[name] = forwarded



__all__ = ['_load_cli_images', '_root', '_new_project_path', '_project_paths', '_matcher', '_fallback_profile_for_tui', '_config', '_light_config', '_refresh', '_evict_other_local_servers', '_refit_after_evict', '_cli_task_context_preflight', '_get_index', '_tree_sitter_report', '_environment_report', '_allow_tool_names', '_clear_forced_tools', '_configure_stdio', '_preparse_lang', '_sync_cli_overrides', 'forward_handlers', '_scrub_cli_stdout', '_RedactingStdout', '_install_redacting_stdout', '_flush_redacting_stdout', '_clear_cli_grants', '_revalidate_cli_policy_and_grants']
