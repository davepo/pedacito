# ruff: noqa: F405, F821
"""Cmd State CLI implementation."""

from __future__ import annotations

from datetime import datetime

from . import common as _common  # noqa: F401
from .common import *  # noqa: F401, F403
globals().update({key: value for key, value in vars(_common).items()
                  if not (key.startswith("__") and key.endswith("__"))})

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
    keep_e = args.keep_events if args.keep_events is not None \
        else cfg.keep_events
    removed = workspace.prune(root, keep_s, keep_b, keep_e,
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
    from .. import worktree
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
    from .. import processes, worktree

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
    # C4-L3: match the TUI's `/checkpoints` paging. An explicit --limit keeps
    # its N; otherwise the default is the last 10 with a --all hint.
    show_all = bool(getattr(args, "all", False))
    if show_all:
        limit = 0
    elif limit <= 0:
        limit = 10
    total = len(checkpoints_mod.list_checkpoints(root))
    print(checkpoints_mod.render_list(root, limit=limit))
    if not show_all and limit and total > limit:
        print(f"Showing the last {min(total, limit)} of {total} checkpoints. "
              f"Pass --all to list every checkpoint.")
    return 0


def _tree_legacy(root: Path | None, *, ascii_only: bool, as_json: bool) -> int:
    """Render legacy `.pedacito/sessions/*.md` logs when SessionStore is empty.

    BUG-005: right after `pdc new` the checkpoint tree and the markdown
    session logs already exist, but the SQLite SessionStore (`.pedacito/
    sessions.db`) is only created by the next `ask`/`chat` run. Reporting "no
    sessions recorded yet" then hid real history, so list the legacy logs
    (newest first) and the checkpoint count instead, and say plainly when
    branching history starts.
    """
    from .. import sessions as sessions_mod
    rows = [row for row in sessions_mod.timeline(root)
            if row.get("kind") == "session"]
    if not rows:
        print(f"tree: {i18n.t('cli.tree.empty')}", file=sys.stderr)
        return 0
    try:
        checkpoint_count = len(checkpoints_mod.list_checkpoints(root))
    except (OSError, ValueError, checkpoints_mod.CheckpointError):
        checkpoint_count = 0
    if as_json:
        payload = {
            "session_id": "",
            "project_root": str(root) if root is not None else "",
            "tree": "",
            "sessions": [],
            "count": 0,
            "legacy_sessions": [
                {"file": row.get("id", ""), "time": row.get("time", ""),
                 "task": row.get("title", ""), "detail": row.get("detail", "")}
                for row in rows
            ],
            "checkpoints": checkpoint_count,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    print(i18n.t("cli.tree.legacy.title", count=len(rows)))
    marker = "*" if ascii_only else "\u25cf"
    for row in rows[:sessions_mod.MAX_LIST]:
        print(i18n.t("cli.tree.legacy.entry", marker=marker,
                     name=row.get("id", ""), task=row.get("title", ""),
                     detail=row.get("detail", "")))
    if len(rows) > sessions_mod.MAX_LIST:
        print(i18n.t("cli.tree.legacy.more",
                     count=len(rows) - sessions_mod.MAX_LIST))
    if checkpoint_count:
        print(i18n.t("cli.tree.legacy.checkpoints", count=checkpoint_count))
    return 0


def _cmd_tree(args) -> int:
    """`pedacito tree`: render the branching session tree from SessionStore."""
    from .. import session_store
    root = _root(args)
    ascii_only = bool(getattr(args, "ascii", False))
    as_json = bool(getattr(args, "json", False))
    if root is None or not root.is_dir():
        root = None
    try:
        with session_store.SessionStore(root) as store:
            sid = getattr(args, "session_id", "") or ""
            if sid:
                record = store.get_session(sid)
                if record is None:
                    print(f"tree: {i18n.t('cli.tree.no_match', id=sid)}",
                          file=sys.stderr)
                    return 2
                target = record.session_id
            else:
                latest = store.latest_session()
                if latest is None:
                    # No SessionStore history yet: show the legacy markdown
                    # logs (and checkpoints) instead of a false empty state.
                    return _tree_legacy(root, ascii_only=ascii_only,
                                        as_json=as_json)
                target = latest.session_id
            tree_text = store.render_tree(target, ascii_only=ascii_only)
            if as_json:
                from dataclasses import asdict
                records = store.list_sessions(limit=100)
                payload = {
                    "session_id": target,
                    "project_root": str(root) if root is not None else "",
                    "tree": tree_text,
                    "sessions": [
                        {"session_id": rec.session_id, "title": rec.title,
                         "mode": rec.mode, "active_branch": rec.active_branch,
                         "head_turn_id": rec.head_turn_id,
                         "updated_at": rec.updated_at,
                         "branches": [b.branch_name for b in
                                      store.list_branches(rec.session_id)]}
                        for rec in records
                    ],
                    # Structured lineage beside the rendered ASCII tree, so
                    # machine clients do not have to parse it.
                    "branches": [asdict(b) for b in
                                 store.list_branches(target)],
                    "turns": [asdict(t) for t in store.list_turns(target)],
                    "count": len(records),
                }
                print(json.dumps(payload, indent=2, ensure_ascii=False))
            else:
                sys.stdout.write(tree_text)
                sys.stdout.write("\n")
    except Exception as exc:  # never let a read-only view crash the CLI
        print(f"tree: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_export(args) -> int:
    """`pedacito export`: one session log, redacted, as md, json or html.

    Resolves explicit ids/prefixes and `last` against the unified
    `SessionStore` (`sessions.db`) first, rendering its turn transcript with
    the same redaction and containment rules, then falls back to legacy
    `.pedacito/sessions/*.md` logs for pre-SessionStore records.
    """
    from .. import export as export_mod
    from .. import session_store
    root = _root(args)
    if not root.is_dir():
        print(f"export: no such project directory: {root}", file=sys.stderr)
        return 2
    out = getattr(args, "out", None)
    ref = getattr(args, "session", "last") or "last"
    fmt = getattr(args, "format", "md") or "md"
    include_artifacts = bool(getattr(args, "include_artifacts", False))

    def _store_record():
        try:
            with session_store.SessionStore(root, read_only=True) as store:
                if str(ref).strip().lower() in ("", "last"):
                    active = store.list_sessions(limit=1,
                                                 include_archived=False)
                    rec = active[0] if active else store.latest_session()
                else:
                    rec = store.get_session(str(ref).strip())
                if rec is None:
                    return None
                return rec, store.list_turns(rec.session_id)
        except Exception:
            return None

    def _export_store(rec, turns):
        if fmt not in export_mod.FORMATS:
            raise export_mod.ExportError(
                f"unknown format {fmt!r} (use html, md or json)")
        if include_artifacts and fmt == "md":
            raise export_mod.ExportError(
                "--include-artifacts needs --format html or json")
        stats: dict[str, int] = {}
        first_user = next((str(t.content) for t in turns
                           if str(t.role) == "user"), "")
        transcript = "\n\n".join(
            f"[{t.role}] {t.content}" for t in turns)
        doc = {
            "schema": export_mod.SCHEMA,
            "session": rec.session_id,
            "task": rec.title or first_user,
            "mode": rec.mode,
            "created_at": rec.created_at,
            "updated_at": rec.updated_at,
            "lookups": [],
            "response": transcript,
            "edits": [],
            "turns": [{
                "turn_id": t.turn_id,
                "session_id": t.session_id,
                "branch_name": t.branch_name,
                "parent_turn_id": t.parent_turn_id,
                "seq": t.seq,
                "role": t.role,
                "content": t.content,
                "model": t.model,
                "profile": t.profile,
                "checkpoint_id": t.checkpoint_id,
                "tokens_in": t.tokens_in,
                "tokens_out": t.tokens_out,
                "cost_usd": t.cost_usd,
                "created_at": t.created_at,
                "metadata": t.metadata,
            } for t in turns],
        }
        if fmt == "md":
            lines = [f"# {rec.session_id}", "",
                     f"**Task:** {doc['task']}", ""]
            for t in turns:
                lines.extend([f"## {str(t.role or 'turn').capitalize()}",
                              "", str(t.content or ""), ""])
            body = export_mod.scrub(
                "\n".join(lines).rstrip() + "\n", stats)
        else:
            if include_artifacts:
                doc["artifacts"] = export_mod._artifact_docs(root)
            doc = export_mod._scrubbed(doc, stats)
            if fmt == "json":
                body = json.dumps(doc, indent=2,
                                  ensure_ascii=False) + "\n"
            else:
                body = export_mod._html(doc)
        rel = None
        if out is not None:
            target, rel = export_mod._write(root, Path(out))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
        meta = {
            "format": fmt,
            "session": export_mod.scrub(rec.session_id),
            "bytes": len(body.encode("utf-8")),
            "path": rel,
            "redactions": {
                "redacted": stats.get("redacted", 0),
                "masked": stats.get("masked", 0),
            },
        }
        return body, meta

    try:
        stored = _store_record()
        if stored is not None:
            body, meta = _export_store(*stored)
        else:
            body, meta = export_mod.export_session(
                root, ref, fmt=fmt,
                out_path=Path(out) if out else None,
                include_artifacts=include_artifacts)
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


def _context_task_paths(root: Path, idx, task: str) -> list[str]:
    """Project-relative paths a task names, in index spelling when possible."""
    from .. import fileio as fileio_mod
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
    from .. import instructions as instructions_mod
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
    from .. import brief as brief_mod, instructions as instructions_mod
    from .. import memory as memory_mod, prompts as prompts_mod
    from .. import skills as skills_mod
    from .. import evidence_recipes as evidence_recipes_mod
    from ..export import scrub
    root = _root(args)
    if not root.is_dir():
        print(f"context: no such project directory: {root}", file=sys.stderr)
        return 2
    cfg = _light_config(args)
    # WP-8106: bind the project root so prompt-override provenance (project
    # .pedacito/prompts) is resolved for the report.
    cfg._root = str(root)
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
    ev_matched = [r["name"] for r in evidence_recipes_mod.select_recipes(root, task, cfg)] \
        if task else []
    ev_available = [r.name for r in evidence_recipes_mod.list_recipes(root)]
    profile = str(getattr(cfg, "prompt_profile", "standard") or "standard")
    # WP-8106: surface the effective prompt pack and any user override of a
    # prompt section, so the report shows which prompt-profile overrides are
    # actually in play (project/user override beats the builtin pack).
    prompt_pack = prompts_mod.pack_for(cfg)
    prompt_overrides = {
        name: prompts_mod.override_source(cfg, name)
        for name in ("gather", "answer", "edit_format")
    }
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
        "prompt_pack": prompt_pack,
        "prompt_overrides": prompt_overrides,
        "task": scrub(task),
        "brief": scrub(brief_text or ""),
        "map": {"tier": tier, "tokens": tokens["map"]},
        "instructions": {"file": instr_rel, "tokens": tokens["instructions"]},
        "nested_instructions": nested,
        "rules": {"file": ".pedacito/rules.md" if rules_text else "",
                  "tokens": tokens["rules"]},
        "skills": {"matched": matched, "available": available},
        "evidence_recipes": {"matched": ev_matched, "available": ev_available},
        "memory": {"tokens": tokens["memory"]},
        "tokens_total": sum(tokens.values()) + nested_tokens,
        "safe_mode": bool(getattr(cfg, "safe_mode", False)),
    }
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    print(f"Project: {report['project']}")
    print(f"Prompt profile: {profile} (pack: {prompt_pack})")
    active_overrides = {k: v for k, v in prompt_overrides.items() if v}
    if active_overrides:
        print("Prompt overrides: "
              + ", ".join(f"{k} <- {v}" for k, v in active_overrides.items()))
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


def _history_norm(text) -> str:
    return " ".join(str(text or "").split()).lower()


def _history_prompts_match(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 8 and long.startswith(short)


def _history_stamp_epoch(text) -> float | None:
    m = re.search(r"(\d{8})-(\d{6})", str(text or ""))
    if not m:
        return None
    try:
        return datetime.strptime(m.group(0), "%Y%m%d-%H%M%S").timestamp()
    except ValueError:
        return None


def _cmd_history(args) -> int:
    """`pedacito history`: SessionStore sessions, legacy logs, checkpoints and
    redacted usage totals as one newest-first timeline."""
    from .. import export as export_mod
    from .. import session_store
    from .. import sessions as sessions_mod
    root = _root(args)
    if not root.is_dir():
        print(f"history: no such project directory: {root}", file=sys.stderr)
        return 2
    query = str(getattr(args, "search", "") or "")
    rows = sessions_mod.timeline(root, limit=0, query="")
    totals = sessions_mod.usage_totals(root)
    store_calls = 0
    store_prompt = 0
    store_completion = 0
    store_cost = 0.0
    store_models: set[str] = set()
    store_rows: list[dict] = []
    # Fingerprints for deduping legacy markdown logs that mirror a SessionStore
    # session written by the same ask/chat run.
    store_sigs: list[dict] = []
    hit_ids: set[str] = set()
    try:
        with session_store.SessionStore(root, read_only=True) as store:
            if query.strip():
                try:
                    hit_ids = {
                        h.session_id for h in store.search(
                            query.strip(), limit=100_000,
                            include_archived=True)
                    }
                except Exception:
                    hit_ids = set()
            records = store.list_sessions(
                limit=1_000_000, include_archived=True)
            for rec in records:
                turns = store.list_turns(rec.session_id)
                first_user = next((str(t.content) for t in turns
                                   if str(t.role) == "user"), "")
                title = rec.title or first_user.strip().splitlines()[0] \
                    if (rec.title or first_user.strip()) else "(no title)"
                detail = (f"{rec.mode or 'session'}, "
                          f"{len(turns)} turn(s)"
                          + (" [archived]" if rec.archived else ""))
                row = {
                    "kind": "session",
                    "time": datetime.fromtimestamp(
                        float(rec.updated_at or 0)).strftime(
                            "%Y%m%d-%H%M%S"),
                    "id": rec.session_id,
                    "title": export_mod.scrub(str(title)),
                    "detail": detail,
                    "mode": rec.mode,
                    "turns": len(turns),
                    "archived": bool(rec.archived),
                    "pinned": bool(rec.pinned),
                }
                prompts = {
                    _history_norm(export_mod.scrub(str(x)))
                    for x in (rec.title, first_user, title) if str(x or "").strip()
                }
                stamps = []
                for raw_ts in (rec.created_at, rec.updated_at):
                    try:
                        ts = float(raw_ts or 0)
                    except (TypeError, ValueError):
                        ts = 0.0
                    if ts > 0:
                        stamps.append(ts)
                store_sigs.append({
                    "id": str(rec.session_id),
                    "prompts": prompts,
                    "stamps": stamps,
                })
                for t in turns:
                    store_prompt += int(t.tokens_in or 0)
                    store_completion += int(t.tokens_out or 0)
                    store_cost += float(t.cost_usd or 0.0)
                    if str(t.role) == "assistant":
                        store_calls += 1
                    if t.model:
                        store_models.add(export_mod.scrub(str(t.model)))
                store_rows.append(row)
    except Exception:
        pass

    def _legacy_is_dup(row: dict) -> bool:
        if row.get("kind") != "session":
            return False
        rid = str(row.get("id") or "")
        if not rid.endswith(".md"):
            return False
        text = ""
        try:
            p = sessions_mod._resolve(root, rid)
            if p is not None:
                text = sessions_mod._read_text(p)
        except (OSError, ValueError, AttributeError):
            text = ""
        seen_ids = set(re.findall(r"ses_[0-9a-fA-F]{6,}", rid + " " + text))
        if any(sig["id"] in seen_ids for sig in store_sigs):
            return True
        legacy_prompt = _history_norm(row.get("title"))
        if not legacy_prompt:
            legacy_prompt = _history_norm(
                export_mod.scrub(sessions_mod._task(text)))
        legacy_stamp = _history_stamp_epoch(
            f"{row.get('time') or ''} {rid}")
        for sig in store_sigs:
            if sig["id"] and sig["id"] in rid:
                return True
            prompt_ok = any(_history_prompts_match(legacy_prompt, p)
                            for p in sig["prompts"])
            if not prompt_ok:
                continue
            if legacy_stamp is None or not sig["stamps"]:
                # Same prompt with no usable timestamps on either side is a
                # mirror only when the id itself carried the session id above.
                continue
            if any(abs(legacy_stamp - ts) <= 300.0 for ts in sig["stamps"]):
                return True
        return False

    rows = [r for r in rows if not _legacy_is_dup(r)]
    rows.extend(store_rows)
    if query.strip():
        q = query.strip().lower()

        def _matches(row: dict) -> bool:
            hay = " ".join((str(row.get("kind") or ""),
                            str(row.get("id") or ""),
                            str(row.get("title") or ""),
                            str(row.get("detail") or ""))).lower()
            return q in hay or str(row.get("id") or "") in hit_ids

        rows = [r for r in rows if _matches(r)]
    rows.sort(
        key=lambda r: re.sub(r"\D", "", str(r.get("time") or ""))[:14]
        .ljust(14, "0"),
        reverse=True)
    limit = int(getattr(args, "limit", 0) or 0)
    if limit > 0:
        rows = rows[:limit]
    totals["calls"] = int(totals.get("calls") or 0) + store_calls
    totals["prompt_tokens"] = int(
        totals.get("prompt_tokens") or 0) + store_prompt
    totals["completion_tokens"] = int(
        totals.get("completion_tokens") or 0) + store_completion
    totals["cost"] = round(
        float(totals.get("cost") or 0.0) + store_cost, 6)
    totals["models"] = sorted(
        {str(m) for m in (totals.get("models") or [])} | store_models)
    if getattr(args, "json", False):
        print(json.dumps({"project": root.as_posix(), "timeline": rows,
                          "totals": totals,
                          "safe_mode": bool(getattr(args, "safe_mode", False))},
                         indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("No sessions or checkpoints recorded for this project.")
    for r in rows:
        print(f"{_history_local_time(r['time']):<25} {r['kind']:<10} "
              f"{r['id']:<28} "
              f"{r['title']}  [{r['detail']}]")
    print(f"\nLLM usage: {totals['calls']} call(s), "
          f"{totals['prompt_tokens']:,} prompt / "
          f"{totals['completion_tokens']:,} completion tokens, "
          f"cost ${totals['cost']:.4f}")
    return 0


def _history_local_time(value: str) -> str:
    """Format ISO checkpoint times and legacy session-file times locally."""
    text = str(value or "")
    parsed = None
    try:
        if len(text) >= 19 and text[4:5] == "-" and "T" in text:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        else:
            parsed = datetime.strptime(text, "%Y%m%d-%H%M%S")
    except ValueError:
        return text[:25]
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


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
    # BUG-001: parity with `_cmd_undo`. `restore_checkpoint` copies every file
    # in the snapshot and lists the byte-identical ones separately, so printing
    # `result["restored"]` verbatim (and the whole-snapshot `result["files"]`
    # total) reported a 2-file change in a 13-file project as 13 restored lines.
    # Only genuinely changed paths deserve a line; unchanged files fold into the
    # one-line summary.
    identical = set(result.get("identical") or [])
    restored = [rel for rel in result["restored"] if rel not in identical]
    for rel in restored:
        print(f"  restored {rel}", file=sys.stderr)
    for rel in result["deleted"]:
        print(f"  deleted  {rel}", file=sys.stderr)
    for rel in result["skipped"]:
        print(f"  skipped  {rel}", file=sys.stderr)
    summary = f"checkout: {len(restored)} file(s) restored"
    if identical:
        summary += f", {len(identical)} unchanged"
    summary += f" from {checkpoint_id}; head is now {checkpoint_id}"
    print(summary, file=sys.stderr)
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
    force = bool(getattr(args, "force", False))
    selective = bool(getattr(args, "selective", False))
    root_task_id = str(getattr(args, "root_task_id", "")
                       or getattr(args, "root_task", "") or "").strip()
    dry_run = bool(getattr(args, "dry_run", False))
    if root_task_id:
        result = checkpoints_mod.undo_root_task(
            root, root_task_id, force=force, selective=True, dry_run=dry_run)
    elif selective:
        result = checkpoints_mod.undo_last_run(root, force=force,
                                               selective=True,
                                               dry_run=dry_run)
    else:
        result = checkpoints_mod.undo_last_run(root, force=force,
                                               dry_run=dry_run)
    if not result.get("ok"):
        if root_task_id or result.get("clobber") or result.get("recoverable") or result.get(
                "code") in ("overlap_conflict", "staged_overlap",
                            "stale_checkpoint", "ambiguous_effect",
                            "git_head_moved", "unproven_ownership"):
            print(f"undo refused: {result.get('detail')}", file=sys.stderr)
            for conflict in result.get("conflicts") or []:
                if isinstance(conflict, dict) and conflict.get("path"):
                    print(f"  conflict: {conflict.get('path')} "
                          f"({conflict.get('code') or conflict.get('detail') or 'overlap'})",
                          file=sys.stderr)
            if result.get("hint"):
                print(f"  {result.get('hint')}", file=sys.stderr)
            return 1
        # Old workspaces only have .pedacito/backups/<stamp>/ snapshots.
        snapshots = workspace.list_backups(root)
        if not snapshots:
            print(f"undo: {result.get('detail') or 'nothing to undo.'}",
                  file=sys.stderr)
            return 1
        snapshot = snapshots[0]
        if dry_run:
            would = workspace.plan_restore(root, snapshot)
            for rel in would:
                print(f"  would restore {rel}", file=sys.stderr)
            print(f"undo preview: would restore {len(would)} file(s) from "
                  f"{snapshot.name}; no files modified", file=sys.stderr)
            return 0
        restored = workspace.restore(root, snapshot)
        for rel in restored:
            print(f"  restored {rel}", file=sys.stderr)
        print(f"undo: restored {len(restored)} file(s) from "
              f"{snapshot.name}", file=sys.stderr)
        return 0
    if result.get("dry_run"):
        identical = set(result.get("identical") or [])
        preview_restore = list(result.get("would_restore") or [])
        if not preview_restore:
            preview_restore = [r for r in (result.get("restored") or [])
                               if r not in identical]
        preview_delete = list(result.get("would_delete") or [])
        if not preview_delete:
            preview_delete = list(result.get("deleted") or [])
        if result.get("root_task_id"):
            print(f"undo preview: root task {result.get('root_task_id')!r} "
                  f"would revert {len(result.get('would_change') or [])} "
                  f"file(s) across {len(result.get('runs') or [])} run(s)",
                  file=sys.stderr)
        else:
            print(f"undo preview: would restore "
                  f"{len(preview_restore)} file(s), delete "
                  f"{len(preview_delete)} file(s); no files modified",
                  file=sys.stderr)
        for rel in preview_restore:
            print(f"  would restore {rel}", file=sys.stderr)
        for rel in preview_delete:
            print(f"  would delete  {rel}", file=sys.stderr)
        if result.get("preserved_external"):
            print("  preserved external file(s): "
                  + ", ".join(list(result["preserved_external"])[:5]),
                  file=sys.stderr)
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
    if result.get("root_task_id"):
        runs = list(result.get("runs") or [])
        print(f"  root task: {result.get('root_task_id')} "
              f"({len(runs)} run(s))", file=sys.stderr)
    if result.get("already_applied"):
        print("  already applied (not replayed): "
              + ", ".join(list(result["already_applied"])[:5]),
              file=sys.stderr)
    source = result.get("from_label") or "checkpoint"
    summary = (f"undo: back to {result['undone_to']} "
               f"(undid {source!r} [{result.get('from', '?')}]; "
               f"{len(restored)} file(s) restored")
    if identical:
        summary += f", {len(identical)} unchanged"
    summary += ")"
    print(summary, file=sys.stderr)
    if result.get("preserved_external"):
        preserved = list(result["preserved_external"])
        listed = ", ".join(preserved[:5])
        if len(preserved) > 5:
            listed += f" (+{len(preserved) - 5} more)"
        print(f"  preserved external file(s): {listed}", file=sys.stderr)
    if result.get("safety_id"):
        print(f"  dirty working-tree changes captured in safety snapshot: "
              f"{result['safety_id']}", file=sys.stderr)
    return 0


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
    from .. import journal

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
    from .. import journal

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



def _cmd_index_scope(args, root: Path) -> int:
    """`pdc index scope list|add|remove|init-defaults` (WP-9013).

    Manages `.pedacitoignore` and previews the index scope. `list` renders the
    folder tree with per-folder file counts, ignored status/reason and token
    weight estimates (built-in defaults apply even with no ignore file);
    `add`/`remove` edit rules; `init-defaults` writes the sane default
    exclusion preset. `--json` prints the structured payload. Offline: no
    model, config or index is needed.
    """
    from .. import select as select_mod
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        print(f"index scope: no such project directory: {root}",
              file=sys.stderr)
        return 2
    action = str(getattr(args, "scope_action", "")
                 or getattr(args, "action", "") or "list").strip().lower()
    as_json = bool(getattr(args, "json", False))
    patterns = list(getattr(args, "patterns", None) or [])

    if action == "list":
        depth = int(getattr(args, "depth", 3) or 3)
        try:
            data = select_mod.index_scope_tree(root, max_depth=depth)
        except (OSError, ValueError) as e:
            print(f"index scope: {e}", file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
            return 0
        rules = data["rules"][".pedacitoignore"]
        rule_lines = [ln.strip() for ln in rules
                      if ln.strip() and not ln.strip().startswith("#")]
        print(f"Index scope for {root}")
        if rule_lines:
            print("\n.pedacitoignore rules:")
            for ln in rule_lines:
                print(f"  {ln}")
        else:
            print("\n(no .pedacitoignore rules -- built-in defaults apply: "
                  ".git, .github, .gitlab, .venv, venv, node_modules, "
                  "__pycache__, dist, build, .pedacito, ...)")
        totals = data["totals"]
        print(f"\nFolder tree (depth {data['max_depth']}; "
              f"{totals['included_files']}/{totals['files']} file(s) "
              f"indexable, ~{totals['tokens']:,} tokens):")

        def render(node, indent):
            mark = " " if not node["ignored"] else "x"
            reason = ("" if node["reason"] == "included"
                      else f"  [{node['reason']}]")
            counts = (f"{node['included_files']}/{node['files']} files, "
                      f"~{node['tokens']:,} tok")
            name = node["path"] or "."
            print(f"{indent}[{mark}] {name}/  ({counts}){reason}")
            for child in node["children"]:
                render(child, indent + "  ")
            if node.get("truncated"):
                print(f"{indent}  ... (deeper folders counted, not shown)")
        render(data["tree"], "  ")
        print("\nLegend: [ ] included, [x] ignored. Opt back in with "
              "`pdc index scope add '!.github/workflows/'` or the GUI's "
              "Index Scope picker.")
        return 0

    if action in ("add", "remove"):
        if not patterns:
            print(f"index scope {action}: give at least one pattern "
                  "(gitignore syntax, e.g. 'dist/' or '!.github/').",
                  file=sys.stderr)
            return 2
        try:
            result = select_mod.update_pedacitoignore(
                root,
                add_ignores=patterns if action == "add" else (),
                remove_ignores=patterns if action == "remove" else ())
        except (OSError, ValueError) as e:
            print(f"index scope {action}: {e}", file=sys.stderr)
            return 2
        if as_json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        verb = "added" if action == "add" else "removed"
        changed = result["added"] if action == "add" else result["removed"]
        if changed:
            print(f"{verb}: {', '.join(changed)} -> {result['path']}")
        else:
            print("nothing to do (rules already in the desired state).")
        print("Run `pdc index PROJ` to apply the new scope to the index.")
        return 0

    if action in ("init-defaults", "init_defaults"):
        try:
            result = select_mod.update_pedacitoignore(root, preset="defaults")
        except (OSError, ValueError) as e:
            print(f"index scope init-defaults: {e}", file=sys.stderr)
            return 2
        if as_json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if result["added"]:
            print(f"added default exclusions: {', '.join(result['added'])} "
                  f"-> {result['path']}")
        else:
            print("default exclusions already present "
                  "(built-in defaults apply regardless).")
        return 0

    print(f"index scope: unknown action {action!r}; "
          "use list, add, remove or init-defaults.", file=sys.stderr)
    return 2


__all__ = ['_cmd_prune', '_reset_worktrees', '_reset_reindex', '_cmd_reset', '_cmd_checkpoints', '_cmd_export', '_context_task_paths', '_context_nested_instructions', '_cmd_context', '_cmd_history', '_cmd_checkout', '_cmd_undo', '_recover_root', '_recover_status_text', '_recover_candidate_reason', '_recover_code_reason', '_recover_journal_display', '_cmd_recover_list', '_cmd_recover', '_cmd_index_scope']

_common.forward_handlers(globals(), __all__)
