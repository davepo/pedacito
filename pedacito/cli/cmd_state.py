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


def _cmd_trajectories(args) -> int:
    """`pedacito trajectories export`: redacted Pedacito-format JSONL."""
    from .. import trajectories
    action = str(getattr(args, "trajectories_action", "") or "export")
    if action != "export":
        print(f"trajectories: unknown action {action!r}", file=sys.stderr)
        return 2
    root = _root(args)
    if not root.is_dir():
        print(f"trajectories: no such project directory: {root}",
              file=sys.stderr)
        return 2
    fmt = str(getattr(args, "format", "jsonl") or "jsonl")
    out = getattr(args, "out", None)
    stdout_mode = str(out or "").strip() == "-"
    try:
        res = trajectories.export_jsonl(
            root, out_path=out, fmt=fmt, include_content=stdout_mode)
    except Exception as exc:
        print(f"trajectories export: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        summary = {k: v for k, v in res.items() if k != "content"}
        print(json.dumps(summary, indent=1, ensure_ascii=False))
    elif stdout_mode:
        sys.stdout.write(str(res.get("content") or ""))
    else:
        print(f"exported {res.get('count', 0)} trajectory record(s) -> "
              f"{res.get('path') or '(none)'} "
              f"({res.get('redacted', 0)} redacted, "
              f"{res.get('skipped', 0)} skipped)", file=sys.stderr)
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



# ---------------------------------------------------------------------------
# WP-9619 read-only usage command
# ---------------------------------------------------------------------------

_USAGE_SCOPES = ("session", "tree", "project", "campaign", "day")
_USAGE_BREAKDOWNS = {
    "session": "by_session", "sessions": "by_session",
    "root": "by_root", "tree": "by_root",
    "project": "by_project", "projects": "by_project",
    "campaign": "by_campaign", "campaigns": "by_campaign",
    "day": "by_day", "days": "by_day",
    "model": "by_model", "models": "by_model",
    "provider": "by_provider", "providers": "by_provider",
    "upstream": "by_upstream",
    "role": "by_role", "roles": "by_role",
    "attempt": "by_attempt", "attempts": "by_attempt",
}


def _usage_text(key: str, fallback: str, **kw) -> str:
    """Localized usage text with an English fallback (new keys not yet in catalogs)."""
    text = i18n.t(key, **kw)
    if text == key:
        try:
            return fallback.format(**kw)
        except Exception:
            return fallback
    return text


def _usage_money(micro) -> str:
    from decimal import Decimal
    if micro is None:
        return "unknown"
    d = Decimal(int(micro)) / Decimal(1_000_000)
    return f"${d:.6f}"


def _usage_evidence_label(ev: str) -> str:
    return {
        "exact": "confirmed",
        "defensible_upper_bound": "at least",
        "estimated": "at least (estimated)",
        "unknown": "unknown",
        "legacy_unverified": "legacy/unverified",
    }.get(str(ev or ""), "unknown")


def _usage_amount_source_label(source: str) -> str:
    return {
        "calculated_from_reported_usage": "calculated",
        "provider_reported": "reported",
        "provider_corrected": "provider-corrected",
        "invoice_matched": "invoice-matched",
        "pending": "pending",
        "usage_estimated": "at least (estimated)",
    }.get(str(source or ""), "unknown")


def _usage_mode_label(mode: str) -> str:
    if str(mode or "") in ("flat_rate_quota", "token_plan", "subscription"):
        return "flat-rate"
    if str(mode or "") == "local_gpu":
        return "local"
    return "calculated"


def _usage_validate_ident(name: str, value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if ("/" in text or "\\" in text or "\x00" in text
            or text.startswith(".") or ".." in text):
        raise ValueError(f"unsafe {name} identifier")
    return text


def _usage_authorized_billing_dir(root: Path) -> Path:
    from .. import session_ctx
    return session_ctx.authorized_billing_dir(root)


def _usage_find_ledger(root: Path, *, project_id: str = "",
                       root_task_id: str = "", field: str = "",
                       ident: str = ""):
    from .. import session_ctx, usage_reporting as ur
    try:
        return session_ctx.resolve_read_only_ledger(
            root, project_id=project_id, root_task_id=root_task_id)
    except ur.UsageAuthorizationError:
        if not (field and ident):
            raise
    real_dir = _usage_authorized_billing_dir(root)
    candidates = []
    for path in sorted(real_dir.glob("*.json")):
        try:
            real = path.resolve()
        except OSError:
            continue
        if not real.is_relative_to(real_dir) or not real.is_file():
            continue
        try:
            data = json.loads(real.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        entries = data.get("entries") or []
        if field == "session_id":
            if any(isinstance(e, dict) and str(e.get("session_id") or "") == ident
                   for e in entries):
                candidates.append((real.stat().st_mtime, real))
        elif field == "campaign_id":
            if (str(data.get("campaign_id") or "") == ident
                    or any(isinstance(e, dict)
                           and str(e.get("campaign_id") or "") == ident
                           for e in entries)):
                candidates.append((real.stat().st_mtime, real))
        elif field == "root_task_id":
            if (str(data.get("root_task_id") or "") == ident
                    or any(isinstance(e, dict)
                           and str(e.get("root_task_id") or "") == ident
                           for e in entries)):
                candidates.append((real.stat().st_mtime, real))
    if not candidates:
        raise ur.UsageAuthorizationError(
            "no authorized ledger found for the requested scope")
    candidates.sort()
    return session_ctx.read_only_ledger(candidates[-1][1])


def _usage_find_campaign_ledger(root: Path, ident: str):
    """Resolve a campaign identifier against authorized durable ledger state.

    Exact durable ``campaign_id`` matches win. A unique prefix over durable
    campaign identities (top-level or entry rows) is accepted so shortened
    campaign identifiers resolve without widening scope to ambiguous or
    unrelated campaigns. Only ledgers inside the authorized billing
    directory are considered; resolution never opens or exposes another
    campaign's entries.
    """
    from .. import session_ctx, usage_reporting as ur
    real_dir = _usage_authorized_billing_dir(root)
    by_campaign: dict[str, list[tuple[float, str, Path]]] = {}
    for path in sorted(real_dir.glob("*.json")):
        try:
            real = path.resolve()
        except OSError:
            continue
        if not real.is_relative_to(real_dir) or not real.is_file():
            continue
        try:
            data = json.loads(real.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        identities: set[str] = set()
        top = str(data.get("campaign_id") or "").strip()
        if top:
            identities.add(top)
        for entry in data.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            cid = str(entry.get("campaign_id") or "").strip()
            if cid:
                identities.add(cid)
        if not identities:
            continue
        try:
            mtime = float(real.stat().st_mtime)
        except OSError:
            continue
        for cid in identities:
            by_campaign.setdefault(cid, []).append((mtime, str(real), real))
    if ident in by_campaign:
        canonical = ident
    else:
        matches = sorted(cid for cid in by_campaign if cid.startswith(ident))
        if len(matches) != 1:
            raise ur.UsageAuthorizationError(
                "no authorized ledger found for the requested scope")
        canonical = matches[0]
    rows = by_campaign.get(canonical) or []
    if not rows:
        raise ur.UsageAuthorizationError(
            "no authorized ledger found for the requested scope")
    rows.sort(key=lambda item: (item[0], item[1]))
    return session_ctx.read_only_ledger(rows[-1][2]), canonical


def _usage_authorized_ledgers(root: Path) -> list:
    """Open every authorized ledger under this project's billing directory."""
    from .. import session_ctx, usage_reporting as ur
    real_dir = _usage_authorized_billing_dir(root)
    ledgers = []
    for path in sorted(real_dir.glob("*.json")):
        try:
            real = path.resolve()
            if not real.is_relative_to(real_dir) or not real.is_file():
                continue
            ledgers.append(session_ctx.read_only_ledger(real))
        except (OSError, ValueError, ur.UsageReportError):
            continue
        except Exception:
            continue
    if not ledgers:
        raise ur.UsageAuthorizationError("no billing ledger found")
    return ledgers


def _usage_latest_ledger(root: Path):
    from .. import usage_reporting as ur
    real_dir = _usage_authorized_billing_dir(root)
    rows = []
    for path in real_dir.glob("*.json"):
        try:
            real = path.resolve()
            if real.is_relative_to(real_dir) and real.is_file():
                rows.append((real.stat().st_mtime, real))
        except OSError:
            continue
    if not rows:
        raise ur.UsageAuthorizationError("no billing ledger found")
    rows.sort()
    from .. import session_ctx
    return session_ctx.read_only_ledger(rows[-1][1])


def _usage_parse_breakdowns(values) -> list[str]:
    out: list[str] = []
    for raw in values or ():
        for part in str(raw or "").split(","):
            name = part.strip().lower()
            if not name:
                continue
            if name == "all":
                for key in _USAGE_BREAKDOWNS.values():
                    if key not in out:
                        out.append(key)
                continue
            key = _USAGE_BREAKDOWNS.get(name)
            if key is None:
                raise ValueError(f"unknown breakdown {part.strip()!r}")
            if key not in out:
                out.append(key)
    return out


def _usage_known_cost_text(known: dict, cov: dict) -> str:
    """Evidence-aware known-cost label (WP-9619 F12).

    Never renders a confirmed zero when any attempt is missing/partial and
    never mislabels calculated-from-reported-usage evidence as reported.
    """
    settled = int(known.get("settled_attempts") or 0)
    known_micro = known.get("amount_micro_usd")
    missing = int(cov.get("missing") or 0)
    partial = int(cov.get("partial") or 0)
    incomplete = missing > 0 or partial > 0
    source = str(known.get("source") or known.get("amount_source") or "")
    source_label = _usage_amount_source_label(source)
    if known_micro is None:
        return "unknown [unknown]"
    try:
        micro = int(known_micro)
    except (TypeError, ValueError):
        return "unknown [unknown]"
    if incomplete:
        if settled == 0 and micro == 0:
            return ("unknown (no settled attempts; incomplete coverage; "
                    "pending exposure below)")
        return f"{_usage_money(micro)} [{source_label}] [at least]"
    if micro == 0 and settled == 0:
        return "unknown [unknown]"
    if micro == 0:
        return "$0.000000 [confirmed zero]"
    return f"{_usage_money(micro)} [{source_label}]"


def _usage_redact_legacy_view(view: dict) -> dict:
    """Scrub a legacy receipt view while preserving its compatibility keys."""
    from .. import session_ctx, usage_reporting as ur
    return session_ctx.scrub_usage_payload(ur._redact(view))


def _usage_render_human(report: dict, breakdowns: list[str]) -> str:
    lines: list[str] = []
    ident = report.get("identity") or {}
    query = ident.get("query") or {}
    lines.append(_usage_text(
        "cli.usage.header",
        "Usage report [{contract}] revision {revision} scope={scope} "
        "timezone={tz} freshness={freshness}",
        contract=report.get("contract", ""),
        revision=ident.get("ledger_revision"),
        scope=query.get("scope", ""),
        tz=ident.get("timezone_reporting", "UTC"),
        freshness=ident.get("freshness", "")))
    cov = report.get("coverage") or {}
    lines.append(_usage_text(
        "cli.usage.coverage",
        "Coverage: dispatched={dispatched} complete={complete} "
        "partial={partial} missing={missing} unattributed={unattributed} "
        "pre_dispatch_refusals_excluded={excluded}",
        dispatched=cov.get("dispatched_attempts", 0),
        complete=cov.get("complete", 0),
        partial=cov.get("partial", 0),
        missing=cov.get("missing", 0),
        unattributed=len((report.get("detail") or {}).get("unattributed") or []),
        excluded=cov.get("pre_dispatch_refusals_excluded", 0)))
    summary = report.get("summary") or {}
    cum = summary.get("cumulative") or {}
    ctx = summary.get("context") or {}
    lines.append(
        f"{_usage_text('cli.usage.context', 'Context occupancy')}: "
        + ("unknown" if ctx.get("occupancy_tokens") is None
           else f"{int(ctx.get('occupancy_tokens') or 0):,} "
                f"[{_usage_evidence_label(ctx.get('occupancy_evidence'))}]"))
    lines.append(
        f"{_usage_text('cli.usage.cumulative', 'Cumulative tokens')}: "
        f"{int(cum.get('prompt_tokens') or 0):,} in / "
        f"{int(cum.get('completion_tokens') or 0):,} out / "
        f"{int(cum.get('cached_tokens') or 0):,} cached / "
        f"{int(cum.get('cache_write_tokens') or 0):,} cache-write "
        f"[{_usage_evidence_label(cum.get('evidence'))}]")
    known = summary.get("known_cost") or {}
    cost_text = _usage_known_cost_text(known, cov)
    lines.append(f"{_usage_text('cli.usage.cost', 'Known cost')}: {cost_text}")
    pend = summary.get("pending_maximum_liability") or {}
    pend_micro = pend.get("amount_micro_usd")
    freshness = str(ident.get("freshness") or "")
    known_source = str(known.get("source")
                       or known.get("amount_source") or "")
    if (pend_micro is None or freshness == "corrupt"
            or known_source == "unknown"):
        pend_text = "unknown [unknown]"
    elif not pend_micro:
        if int(cov.get("missing") or 0) or int(cov.get("partial") or 0):
            pend_text = "$0.000000 [pending] [at least]"
        else:
            pend_text = "$0.000000 [confirmed zero]"
    else:
        pend_text = f"{_usage_money(pend_micro)} [pending]"
    lines.append(
        f"{_usage_text('cli.usage.pending', 'Pending maximum liability')}: "
        f"{pend_text}")
    lines.append(
        f"{_usage_text('cli.usage.flat_rate', 'Flat-rate quota')}: "
        f"{int((summary.get('flat_rate_quota') or {}).get('calls') or 0)} "
        "calls [flat-rate]")
    local = summary.get("local_usage") or {}
    lines.append(
        f"{_usage_text('cli.usage.local', 'Local usage')}: "
        f"{int(local.get('calls') or 0)} calls [local]")
    prov = summary.get("provisional") or {}
    lines.append(
        f"{_usage_text('cli.usage.provisional', 'Provisional')}: "
        f"{int(prov.get('partial_usage_attempts') or 0)} partial attempt(s) "
        "[provisional]")
    lines.append(
        f"{_usage_text('cli.usage.missing_receipts', 'Missing receipts')}: "
        f"{int(summary.get('missing_receipts') or 0)}")
    detail = report.get("detail") or {}
    corrections = list(detail.get("adjustments") or [])
    lines.append(_usage_text(
        "cli.usage.corrections", "Corrections: {count}", count=len(corrections)))
    headroom = report.get("headroom") or {}
    if headroom:
        lines.append(
            f"{_usage_text('cli.usage.headroom', 'Headroom')}: "
            f"{headroom.get('status', 'unknown')}"
            + (f" {_usage_money(headroom.get('amount_micro_usd'))} "
               f"[{_usage_evidence_label('exact' if headroom.get('guarantee') else 'estimated')}]"
               if headroom.get("amount_micro_usd") is not None else " [unknown]"))
    for warning in report.get("warnings") or []:
        lines.append(f"warning: {warning}")
    attempts = list(detail.get("attempts") or [])
    if attempts:
        lines.append(_usage_text("cli.usage.attempts", "Attempts:"))
        for row in attempts:
            row_tokens = row.get("tokens") or {}
            row_cost = row.get("cost") or {}
            mode = str(row.get("billing_mode") or "")
            money_ev = (row.get("money_evidence") or {})
            source = str(row_cost.get("amount_source")
                         or money_ev.get("amount_source") or "")
            if mode in ("flat_rate_quota", "token_plan", "subscription"):
                cost_desc = "flat-rate"
            elif mode == "local_gpu":
                cost_desc = "local"
            elif row_cost.get("actual_micro_usd") is not None:
                cost_desc = (f"{_usage_money(row_cost.get('actual_micro_usd'))} "
                             f"[{_usage_amount_source_label(source)}]")
            elif row_cost.get("retained_liability_micro_usd"):
                cost_desc = (f"{_usage_money(row_cost.get('retained_liability_micro_usd'))} "
                             "[pending]")
            else:
                cost_desc = "unknown"
            lines.append(
                "  - {eid} attempt={att} root={root} child={child} "
                "parent={parent} session={session} campaign={campaign} "
                "role={role} status={status} tokens={pin}/{cout} "
                "[{tev}] cost={cost} mode={mode}".format(
                    eid=row.get("entry_id", ""),
                    att=row.get("attempt_id", ""),
                    root=row.get("root_task_id", ""),
                    child=row.get("child_id", ""),
                    parent=row.get("parent_task_id", ""),
                    session=row.get("session_id", ""),
                    campaign=row.get("campaign_id", ""),
                    role=row.get("role", ""),
                    status=row.get("status", ""),
                    pin=int(row_tokens.get("prompt") or 0),
                    cout=int(row_tokens.get("completion") or 0),
                    tev=_usage_evidence_label(row.get("token_evidence")),
                    cost=cost_desc,
                    mode=_usage_mode_label(mode)))
    rollups = detail.get("rollups") or {}
    for key in breakdowns:
        bucket_map = rollups.get(key) or {}
        lines.append(f"{key}:")
        if not bucket_map:
            lines.append("  (none)")
            continue
        for name, row in sorted(bucket_map.items()):
            lines.append(
                f"  {name}: attempts={int(row.get('attempts') or 0)} "
                f"complete={int(row.get('complete') or 0)} "
                f"partial={int(row.get('partial') or 0)} "
                f"missing={int(row.get('missing') or 0)} "
                f"settled={_usage_money(row.get('settled_micro_usd'))} "
                f"pending={_usage_money(row.get('retained_liability_micro_usd'))}")
    own = detail.get("own") or {}
    inc = detail.get("inclusive") or {}
    lines.append(
        f"Own: attempts={int(own.get('attempts') or 0)} "
        f"settled={_usage_money(own.get('settled_micro_usd'))}; "
        f"Inclusive: attempts={int(inc.get('attempts') or 0)} "
        f"settled={_usage_money(inc.get('settled_micro_usd'))}")
    return "\n".join(lines)


def _usage_enrich_aggregate(report: dict, ledgers: list, query) -> dict:
    """Fill projection fields aggregate_usage omits and surface corruption."""
    ident = report.setdefault("identity", {})
    ident.setdefault("timezone_reporting", query.timezone)
    ident.setdefault("enforcement_timezone", "UTC")
    detail = report.setdefault("detail", {})
    rows = list(detail.get("attempts") or [])
    if "inclusive" not in detail:
        detail["inclusive"] = {
            "attempts": len(rows),
            "settled_micro_usd": sum(
                int((r.get("cost") or {}).get("actual_micro_usd") or 0)
                for r in rows),
        }
    if "own" not in detail:
        root = query.root_task_id
        own_rows = [
            r for r in rows
            if not r.get("parent_task_id")
            or (root and str(r.get("child_id") or "") == str(root))
        ]
        detail["own"] = {
            "attempts": len(own_rows),
            "settled_micro_usd": sum(
                int((r.get("cost") or {}).get("actual_micro_usd") or 0)
                for r in own_rows),
        }
    if "unattributed" not in detail:
        detail["unattributed"] = [
            r.get("entry_id") for r in rows
            if not r.get("project_id") and not r.get("session_id")
            and not r.get("actor")
        ]
    if any(str(getattr(led, "state_integrity", "ok")) == "corrupt"
           for led in ledgers):
        ident["freshness"] = "corrupt"
        warnings = list(report.get("warnings") or [])
        msg = ("ledger state is corrupt/unreadable: reported totals are "
               "unknown and durable files were never rewritten")
        if msg not in warnings:
            warnings.append(msg)
        report["warnings"] = warnings
    return report


def _cmd_usage(args) -> int:
    """`pedacito usage`: read-only evidence report (no config/model/index)."""
    from .. import usage_reporting as ur
    raw_paths = getattr(args, "paths", None) or []
    raw_pos = getattr(args, "root_path", None)
    raw_root = getattr(args, "root", None)
    if raw_root:
        root = Path(str(raw_root)).expanduser().resolve()
    elif raw_pos:
        root = Path(str(raw_pos)).expanduser().resolve()
    elif raw_paths:
        root = Path(str(raw_paths[0])).expanduser().resolve()
    else:
        root = Path.cwd().resolve()
    if not root.exists() or not root.is_dir():
        print(_usage_text("cli.usage.error", "usage: project root not found"),
              file=sys.stderr)
        return 2
    legacy = getattr(args, "legacy_receipt", None)
    if legacy:
        try:
            from .. import instance_paths
            receipts = (instance_paths.project_state_dir(root)
                        / "receipts").resolve()
            cand = Path(str(legacy)).expanduser()
            if not cand.is_absolute():
                cand = (root / cand)
            cand = cand.resolve()
            if not cand.is_relative_to(receipts) or not cand.is_file():
                raise ur.UsageAuthorizationError(
                    "legacy receipt path is outside the authorized receipts directory")
            data = json.loads(cand.read_text(encoding="utf-8"))
            view = _usage_redact_legacy_view(ur.legacy_receipt_view(data))
        except (ur.UsageReportError, OSError, ValueError) as exc:
            print(f"usage: {exc}", file=sys.stderr)
            return 2
        text = json.dumps(view, indent=2, sort_keys=True, default=str)
        out_path = getattr(args, "output", None)
        if out_path:
            try:
                Path(str(out_path)).expanduser().write_text(
                    text + "\n", encoding="utf-8")
            except OSError as exc:
                print(f"usage: could not write output: {exc}", file=sys.stderr)
                return 2
        else:
            print(text)
        return 0
    try:
        project_id = _usage_validate_ident(
            "project", getattr(args, "project_id", ""))
        session_id = _usage_validate_ident(
            "session", getattr(args, "session_id", ""))
        root_task_id = _usage_validate_ident(
            "tree", getattr(args, "root_task_id", ""))
        campaign_id = _usage_validate_ident(
            "campaign", getattr(args, "campaign_id", ""))
        scope = str(getattr(args, "scope", None) or "").strip().lower()
        if not scope:
            if getattr(args, "day", None):
                scope = "day"
            elif campaign_id:
                scope = "campaign"
            elif project_id:
                scope = "project"
            elif root_task_id:
                scope = "tree"
            else:
                scope = "session"
        if scope not in _USAGE_SCOPES:
            raise ValueError(f"invalid scope {scope!r}")
        day = getattr(args, "day", None)
        if day is not None:
            day = str(day).strip()
            if not day:
                day = None
        timezone = str(getattr(args, "timezone", None) or "UTC").strip()
        breakdowns = _usage_parse_breakdowns(
            getattr(args, "breakdown", None) or [])
        # WP-9619 F13: project/day reports span every authorized durable
        # ledger; session/tree/campaign keep single-ledger resolution.
        ledgers = None
        if scope in ("project", "day"):
            ledgers = _usage_authorized_ledgers(root)
        else:
            if project_id:
                ledger = _usage_find_ledger(root, project_id=project_id)
            elif root_task_id:
                ledger = _usage_find_ledger(
                    root, root_task_id=root_task_id,
                    field="root_task_id", ident=root_task_id)
            elif campaign_id:
                ledger, campaign_id = _usage_find_campaign_ledger(
                    root, campaign_id)
            elif session_id:
                ledger = _usage_find_ledger(
                    root, root_task_id=session_id,
                    field="session_id", ident=session_id)
            else:
                ledger = _usage_latest_ledger(root)
        query = ur.UsageQuery(
            project_id=project_id,
            root_task_id=root_task_id,
            session_id=session_id,
            campaign_id=campaign_id,
            scope=scope,
            timezone=timezone,
            day=day,
            breakdowns=tuple(breakdowns),
        )
        if scope in ("project", "day"):
            if len(ledgers) == 1:
                report = ur.project_usage(ledgers[0], query)
            else:
                report = _usage_enrich_aggregate(
                    ur.aggregate_usage(ledgers, query), ledgers, query)
        else:
            report = ur.project_usage(ledger, query)
        if getattr(args, "csv", False) and getattr(args, "json", False):
            raise ValueError("--json and --csv are mutually exclusive")
        if getattr(args, "csv", False):
            text = ur.export_usage_csv(report)
        else:
            from .. import session_ctx
            scrubbed = session_ctx.scrub_usage_payload(report)
            if getattr(args, "json", False):
                text = ur.export_usage_json(scrubbed)
            else:
                safe_report = json.loads(
                    ur.export_usage_json(scrubbed, indent=None))
                text = _usage_render_human(safe_report, breakdowns)
    except ur.UsageAuthorizationError as exc:
        print(f"usage: unauthorized: {exc}", file=sys.stderr)
        return 2
    except (ur.UsageReportError, ValueError, OSError) as exc:
        print(f"usage: {exc}", file=sys.stderr)
        return 2
    out_path = getattr(args, "output", None)
    if out_path:
        try:
            Path(str(out_path)).expanduser().write_text(
                text if text.endswith("\n") else text + "\n",
                encoding="utf-8")
        except OSError as exc:
            print(f"usage: could not write output: {exc}", file=sys.stderr)
            return 2
    else:
        print(text, end="" if text.endswith("\n") else "\n")
    return 0

# ---------------------------------------------------------------------------
# WP-9621 workstream B: `pedacito cutover` — owner-only session cutover chain
# controls wired to the frozen pedacito.session_cutover contract.
#
# Zero inference: status/preview/refresh never construct a model client, call
# a provider or touch the network.  Every mutation is owner-only and uses the
# core's expected-revision compare-and-swap.  With no chain enabled the legacy
# dispatch path is preserved untouched.
# ---------------------------------------------------------------------------

#: Exit code for "consequences shown, waiting for explicit owner confirm".
_CUTOVER_NEEDS_CONFIRMATION = 4


def _cutover_text(key: str, fallback: str, **kw) -> str:
    """Localized cutover text with an English fallback (keys not yet in
    catalogs resolve to the fallback until owner C adds them)."""
    return _usage_text(key, fallback, **kw)


def _cutover_root(args) -> Path:
    return _root(args)


def _cutover_config(args, root: Path):
    """Light config for cutover controls: never a model, index or server."""
    from ..config import ConfigError
    try:
        return _light_config(args)
    except ConfigError:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        raise ConfigError(str(exc)) from exc


def _cutover_load_policy(args) -> dict:
    """Read a wp9621.policy.v1 document from --policy (inline JSON or a file
    path).  Malformed input raises ValueError with a clear message."""
    src = str(getattr(args, "policy", None) or "").strip()
    if not src:
        raise ValueError("missing --policy (JSON file path or inline JSON "
                         "document)")
    data = None
    try:
        data = json.loads(src)
    except ValueError:
        data = None
    if data is None:
        cand = Path(src).expanduser()
        if not cand.is_absolute():
            cand = Path.cwd() / cand
        try:
            raw = cand.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(
                "policy is neither valid inline JSON nor a readable file: "
                f"{exc}") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"policy file is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("policy must be a JSON object (wp9621.policy.v1)")
    return data


def _cutover_authority(args, cfg=None) -> dict:
    """Owner authority with an authenticated actor id.  Caller-declared
    delegated/read-only/project-controlled postures are passed through so the
    frozen core rejects them (fail closed, never downgraded)."""
    from ..rpc import cutover_authority as _build
    ident_name = ""
    try:
        from .. import instance_paths
        ident_name = str(instance_paths.current_identity().name or "")
    except Exception:
        ident_name = ""
    params = {
        "actor": str(getattr(args, "actor", None) or "").strip(),
        "delegated": bool(getattr(args, "delegated", False)),
        "read_only": bool(getattr(args, "read_only", False)),
        "project_controlled": bool(getattr(args, "project_controlled", False)),
    }
    return _build(params, cfg, ident_name)


def _cutover_ledger(root: Path, *, mutate: bool, create: bool = False,
                    session_id: str = ""):
    """Resolve the canonical ledger for this command.

    WP9621-F08: an explicit ``--session`` selects only that session's own
    ledger/ref (validated SessionStore cutover-ref / lineage matching, the
    same isolation semantics as GUI/TUI); a fresh session never inherits
    another session's chain.  WP9621-F10: only ``save`` may create a new
    ledger - ``edit``/``disable``/``resume`` pass ``create=False`` so they
    never leave an orphan ledger file behind on a fresh root.
    """
    from ..rpc import _cutover_open_session_ledger
    return _cutover_open_session_ledger(root, session_id, mutate=mutate,
                                        create=create)


def _cutover_remember(root: Path, ledger, payload: dict,
                      session_id: str) -> None:
    """Persist the project-level ledger reference for default mutations so
    later billing-ledger mtimes cannot orphan the chain."""
    if session_id or ledger is None:
        return
    from ..rpc import _cutover_remember_project_ref
    _cutover_remember_project_ref(root, ledger, payload)


def _cutover_money(micro) -> str:
    if micro is None:
        return "?"
    try:
        return f"${int(micro) / 1_000_000:.6f}".rstrip("0").rstrip(".")
    except Exception:
        return str(micro)


def _cutover_status_lines(payload: dict, ledger=None) -> str:
    """Human rendering of a wp9621.status.v1 payload: current stage, exact
    counters with confidence, next trigger, reason, independent caps and
    resumable pause."""
    lines: list[str] = []
    if payload.get("no_chain_enabled"):
        lines.append(_cutover_text(
            "cli.cutover.status.no_chain",
            "No session cutover chain is enabled; the legacy dispatch path "
            "is in charge (zero inference)."))
        return "\n".join(lines)
    policy = payload.get("policy") or {}
    state = "enabled" if payload.get("policy_enabled") else "disabled"
    lines.append(_cutover_text(
        "cli.cutover.status.header",
        "Session cutover chain: {state} (policy revision {rev}, stage "
        "{stage}/{stage_rev})").format(
            state=state,
            rev=payload.get("policy_revision"),
            stage=payload.get("stage"),
            stage_rev=payload.get("stage_revision")))
    lines.append(_cutover_text(
        "cli.cutover.status.route",
        "Active route: {route} ({fingerprint})").format(
            route=payload.get("active_route") or "-",
            fingerprint=str(payload.get("active_route_fingerprint") or "-")[:24]))
    if policy.get("initial_route"):
        lines.append(_cutover_text(
            "cli.cutover.status.initial",
            "Initial route: {route}").format(route=policy.get("initial_route")))
    counters = payload.get("counters") or {}
    if counters:
        lines.append(_cutover_text("cli.cutover.status.counters", "Counters:"))
        for name, item in counters.items():
            value = item.get("value")
            evidence = str(item.get("evidence") or "")
            conf = ("exact" if evidence == "exact"
                    else "upper bound" if evidence == "defensible_upper_bound"
                    else evidence or "unknown")
            if item.get("unit") == "micro_usd":
                shown = _cutover_money(value)
            else:
                shown = "?" if value is None else str(value)
            reasons = item.get("blocking_reasons") or []
            suffix = f" [{', '.join(reasons)}]" if reasons else ""
            lines.append(f"  {name}: {shown} ({conf}){suffix}")
    trigger = payload.get("next_trigger")
    if trigger:
        lines.append(_cutover_text(
            "cli.cutover.status.next_trigger",
            "Next trigger: rule {rule} on {metric} {op} {threshold} -> "
            "{dest} (current {current}, evidence {evidence})").format(
                rule=trigger.get("rule_id"), metric=trigger.get("metric"),
                op=trigger.get("operator"), threshold=trigger.get("threshold"),
                dest=trigger.get("destination"),
                current=trigger.get("current_value"),
                evidence=trigger.get("evidence")))
    else:
        lines.append(_cutover_text(
            "cli.cutover.status.no_trigger",
            "Next trigger: none eligible yet."))
    pause = payload.get("pending_pause")
    if isinstance(pause, dict) and pause:
        lines.append(_cutover_text(
            "cli.cutover.status.pause",
            "Paused: {reason} — {message} (resumable: {resumable})").format(
                reason=pause.get("reason_code"),
                message=pause.get("message"),
                resumable=bool(pause.get("resumable"))))
        blocking = pause.get("blocking_reasons") or []
        if blocking:
            lines.append("  blocking: " + ", ".join(str(b) for b in blocking))
    decision = payload.get("last_decision")
    if isinstance(decision, dict) and decision:
        lines.append(_cutover_text(
            "cli.cutover.status.last_decision",
            "Last decision: {code} ({src} -> {dst}, max liability {liab})").format(
                code=decision.get("reason_code"),
                src=decision.get("source_route"),
                dst=decision.get("destination_route"),
                liab=_cutover_money(
                    decision.get("maximum_liability_micro_usd"))))
    if ledger is not None:
        caps = []
        try:
            caps.append(("max_cost_usd", ledger.max_cost_usd))
            caps.append(("daily_limit_usd", ledger.daily_limit_usd))
        except Exception:
            pass
        if caps:
            lines.append(_cutover_text(
                "cli.cutover.status.caps",
                "Independent caps (always enforced, even after cutover):"))
            for name, value in caps:
                lines.append(f"  {name}: {_cutover_money(int(float(value or 0) * 1_000_000))}")
    lines.append(_cutover_text(
        "cli.cutover.status.inference",
        "Inference calls: {n} (viewing/refresh is zero inference)").format(
            n=payload.get("inference_calls", 0)))
    return "\n".join(lines)


def _cutover_preview_lines(payload: dict) -> str:
    lines: list[str] = []
    if payload.get("ok"):
        lines.append(_cutover_text(
            "cli.cutover.preview.ok",
            "Policy preview: valid. Consequences:"))
    else:
        lines.append(_cutover_text(
            "cli.cutover.preview.invalid",
            "Policy preview: INVALID — no state was changed."))
    for err in payload.get("errors") or []:
        lines.append(f"  error [{err.get('code')}]: {err.get('message')}")
        for reason in err.get("reasons") or []:
            lines.append(f"    reason: {reason}")
    cons = payload.get("consequences") or {}
    if cons:
        lines.append(_cutover_text(
            "cli.cutover.preview.stages",
            "Initial stage {stage} on route {route}; rules advance stages "
            "monotonically:").format(
                stage=cons.get("initial_stage"),
                route=cons.get("initial_route")))
        for rule in cons.get("rules") or []:
            lines.append(
                f"  stage {rule.get('stage')}: {rule.get('metric')} "
                f"{rule.get('operator')} {rule.get('threshold')}"
                f"{(' (' + rule.get('mode') + ')') if rule.get('mode') else ''}"
                f" -> {rule.get('destination')}")
    for dest in payload.get("destinations") or []:
        prices = dest.get("prices") or {}
        lines.append(_cutover_text(
            "cli.cutover.preview.destination",
            "Destination {route}: {provider}/{model} @ {endpoint} "
            "(local: {local}, credential ready: {ready}, in ${pin}/Mtok, "
            "out ${pout}/Mtok, context {ctx}, max output {maxout})").format(
                route=dest.get("route"), provider=dest.get("provider"),
                model=dest.get("model"), endpoint=dest.get("endpoint"),
                local=dest.get("local"), ready=dest.get("credential_ready"),
                pin=prices.get("input_per_mtok"),
                pout=prices.get("output_per_mtok"),
                ctx=dest.get("context_tokens"),
                maxout=dest.get("max_output_tokens")))
    if cons.get("previously_incurred_spend_preserved"):
        lines.append(_cutover_text(
            "cli.cutover.preview.spend_preserved",
            "Previously incurred spend and liability are preserved."))
    if cons.get("hard_caps_preserved"):
        lines.append(_cutover_text(
            "cli.cutover.preview.caps_preserved",
            "Independent hard caps remain enforced on every destination."))
    lines.append(_cutover_text(
        "cli.cutover.preview.inference",
        "Inference calls: {n} (preview is zero inference)").format(
            n=payload.get("inference_calls", 0)))
    return "\n".join(lines)


def _cutover_emit(payload: dict, as_json: bool, human: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(human)


def _cutover_no_ledger_error(session_id: str):
    """Structured WP9621-F10 refusal for edit/disable/resume when no ledger
    exists: never create one (no orphan file), fail with ``stale_decision``."""
    from .. import session_cutover as sc
    details = {"no_ledger": True}
    if session_id:
        details["session_id"] = session_id
    return sc.CutoverStaleError(
        "no canonical cutover ledger exists for this session; save a policy "
        "first", details=details)


def _cutover_confirm(args, payload: dict) -> bool:
    """Explicit owner confirmation of shown consequences."""
    if bool(getattr(args, "yes", False)):
        return True
    if not sys.stdin.isatty():
        return False
    try:
        answer = input(_cutover_text(
            "cli.cutover.confirm.prompt",
            "Apply this cutover policy to the canonical ledger? [y/N] ")
        ).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in ("y", "yes")


def _cmd_cutover(args) -> int:
    """`pedacito cutover`: owner-only session cutover chain controls."""
    from .. import session_cutover as sc
    from ..config import ConfigError
    action = str(getattr(args, "action", "status") or "status").strip().lower()
    as_json = bool(getattr(args, "json", False))
    # WP9621-F08: --session scopes every ledger resolution to one session's
    # own canonical ledger; without it the legacy newest-ledger behavior is
    # preserved (a fresh session never inherits another session's chain).
    session = str(getattr(args, "session", None) or "").strip()
    root = _cutover_root(args)
    if not root.is_dir():
        print(_cutover_text("cli.cutover.error.root",
                            "cutover: project root not found: {root}",
                            root=str(root)), file=sys.stderr)
        return 2
    try:
        cfg = _cutover_config(args, root)
    except ConfigError as e:
        print(i18n.t("cli.config_error", message=str(e)), file=sys.stderr)
        return 2
    authority = _cutover_authority(args, cfg)
    try:
        if action == "status":
            ledger = _cutover_ledger(root, mutate=False, session_id=session)
            if ledger is None:
                payload = {
                    "schema": sc.STATUS_SCHEMA, "policy": None,
                    "policy_revision": 0, "stage": 0, "stage_revision": 0,
                    "policy_enabled": False, "no_chain_enabled": True,
                    "active_route": "", "active_route_fingerprint": "",
                    "source_revision": 0, "ledger_revision": 0,
                    "last_decision": None, "pending_pause": None,
                    "next_trigger": None, "remaining_rules": [],
                    "history_count": 0, "read_only": False,
                    "inference_calls": 0,
                }
            else:
                payload = sc.get_status(ledger, cfg, authority=authority)
            if session:
                # Observability: the client sees which session this status
                # was resolved for (never another session's chain).
                payload["session_id"] = session
            _cutover_emit(payload, as_json,
                          _cutover_status_lines(payload, ledger))
            return 0
        if action == "preview":
            policy = _cutover_load_policy(args)
            payload = sc.preview_policy(cfg, policy, authority=authority)
            _cutover_emit(payload, as_json, _cutover_preview_lines(payload))
            return 0 if payload.get("ok") else 1
        if action in ("save", "confirm"):
            policy = _cutover_load_policy(args)
            preview = sc.preview_policy(cfg, policy, authority=authority)
            if not preview.get("ok"):
                _cutover_emit(preview, as_json, _cutover_preview_lines(preview))
                return 1
            if not _cutover_confirm(args, preview):
                pending = {
                    "schema": sc.PREVIEW_SCHEMA, "ok": True,
                    "needs_confirmation": True, "state_changed": False,
                    "preview": preview, "inference_calls": 0,
                }
                _cutover_emit(
                    pending, as_json,
                    _cutover_preview_lines(preview) + "\n" + _cutover_text(
                        "cli.cutover.confirm.required",
                        "Consequences shown; nothing was saved. Re-run with "
                        "--yes (or `cutover confirm --yes`) to apply."))
                return _CUTOVER_NEEDS_CONFIRMATION
            expected = getattr(args, "expected_revision", None)
            if expected is None:
                expected = 0
            ledger = _cutover_ledger(root, mutate=True, create=True,
                                     session_id=session)
            payload = sc.save_policy(
                ledger, cfg, policy, expected_revision=int(expected),
                explicit_stage=getattr(args, "resulting_stage", None),
                authority=authority)
            _cutover_remember(root, ledger, payload, session)
            human = _cutover_text(
                "cli.cutover.save.ok",
                "Cutover policy saved: revision {rev}, stage {stage} on "
                "route {route}.").format(
                    rev=payload.get("policy_revision"),
                    stage=payload.get("stage"),
                    route=payload.get("active_route"))
            _cutover_emit(payload, as_json, human)
            return 0
        if action == "cancel":
            payload = {
                "ok": True, "cancelled": True, "state_changed": False,
                "note": "draft discarded; no ledger state was touched",
                "inference_calls": 0,
            }
            _cutover_emit(payload, as_json, _cutover_text(
                "cli.cutover.cancel.ok",
                "Cutover draft cancelled; no state changed and no inference "
                "was called."))
            return 0
        if action == "edit":
            policy = _cutover_load_policy(args)
            stage = getattr(args, "resulting_stage", None)
            if stage is None:
                raise sc.CutoverValidationError(
                    "edit requires an explicit --stage (the resulting stage)",
                    reasons=["resulting_stage_required"])
            expected = getattr(args, "expected_revision", None)
            if expected is None:
                raise sc.CutoverValidationError(
                    "edit requires --expected-revision (compare-and-swap)",
                    reasons=["expected_revision_required"])
            ledger = _cutover_ledger(root, mutate=True, create=False,
                                     session_id=session)
            if ledger is None:
                raise _cutover_no_ledger_error(session)
            preview = sc.preview_policy(cfg, policy, authority=authority)
            if not preview.get("ok"):
                _cutover_emit(preview, as_json,
                              _cutover_preview_lines(preview))
                return 1
            if not _cutover_confirm(args, preview):
                pending = {
                    "schema": sc.PREVIEW_SCHEMA, "ok": True,
                    "action": "edit", "needs_confirmation": True,
                    "state_changed": False,
                    "expected_revision": int(expected),
                    "resulting_stage": int(stage),
                    "preview": preview, "inference_calls": 0,
                }
                _cutover_emit(
                    pending, as_json,
                    _cutover_preview_lines(preview) + "\n" + _cutover_text(
                        "cli.cutover.confirm.required",
                        "Consequences shown; nothing was saved. Re-run with "
                        "--yes (or `cutover confirm --yes`) to apply."))
                return _CUTOVER_NEEDS_CONFIRMATION
            payload = sc.edit_policy(
                ledger, cfg, policy, expected_revision=int(expected),
                resulting_stage=int(stage), authority=authority)
            _cutover_remember(root, ledger, payload, session)
            human = _cutover_text(
                "cli.cutover.edit.ok",
                "Cutover policy edited: revision {rev}, resulting stage "
                "{stage} on route {route}.").format(
                    rev=payload.get("policy_revision"),
                    stage=payload.get("stage"),
                    route=payload.get("active_route"))
            _cutover_emit(payload, as_json, human)
            return 0
        if action == "disable":
            expected = getattr(args, "expected_revision", None)
            if expected is None:
                raise sc.CutoverValidationError(
                    "disable requires --expected-revision (compare-and-swap)",
                    reasons=["expected_revision_required"])
            ledger = _cutover_ledger(root, mutate=True, create=False,
                                     session_id=session)
            if ledger is None:
                raise _cutover_no_ledger_error(session)
            with ledger._locked_state(mutate=False) as state:
                routing = state.get("routing") if isinstance(state, dict) else None
                routing = routing if isinstance(routing, dict) else {}
                current_rev = int(routing.get("policy_revision") or 0)
                has_policy = isinstance(routing.get("policy"), dict)
            if int(expected) != current_rev:
                raise sc.CutoverStaleError(
                    f"stale policy revision: expected {int(expected)}, "
                    f"current {current_rev}",
                    details={"expected_revision": int(expected),
                             "current_revision": current_rev})
            if not has_policy:
                raise sc.CutoverStaleError("no cutover policy is configured")
            if not _cutover_confirm(args, None):
                pending = {
                    "schema": sc.PREVIEW_SCHEMA, "ok": True,
                    "action": "disable", "needs_confirmation": True,
                    "state_changed": False,
                    "expected_revision": int(expected),
                    "inference_calls": 0,
                }
                _cutover_emit(
                    pending, as_json,
                    _cutover_text(
                        "cli.cutover.confirm.required",
                        "Consequences shown; nothing was saved. Re-run with "
                        "--yes (or `cutover confirm --yes`) to apply."))
                return _CUTOVER_NEEDS_CONFIRMATION
            payload = sc.disable_policy(
                ledger, cfg, expected_revision=int(expected),
                authority=authority)
            _cutover_remember(root, ledger, payload, session)
            human = _cutover_text(
                "cli.cutover.disable.ok",
                "Cutover chain disabled at revision {rev}; history, "
                "liability and hard caps are preserved.").format(
                    rev=payload.get("policy_revision"))
            _cutover_emit(payload, as_json, human)
            return 0
        if action == "resume":
            ledger = _cutover_ledger(root, mutate=True, create=False,
                                     session_id=session)
            if ledger is None:
                raise _cutover_no_ledger_error(session)
            payload = sc.resume_cutover(
                ledger, cfg,
                expected_revision=getattr(args, "expected_revision", None),
                expected_stage_revision=getattr(
                    args, "expected_stage_revision", None),
                resume_stage=getattr(args, "resume_stage", None),
                authority=authority)
            _cutover_remember(root, ledger, payload, session)
            if payload.get("ok") and payload.get("resumed"):
                human = _cutover_text(
                    "cli.cutover.resume.ok",
                    "Cutover resumed: stage {stage} on route {route}.").format(
                        stage=payload.get("stage"),
                        route=payload.get("active_route"))
            else:
                human = _cutover_text(
                    "cli.cutover.resume.paused",
                    "Resume did not complete; still paused: {message}").format(
                        message=(payload.get("pending_pause") or {}).get(
                            "message") or "blocked")
            _cutover_emit(payload, as_json, human)
            return 0 if payload.get("ok") else 1
        raise sc.CutoverValidationError(
            f"unknown cutover action {action!r}", reasons=["unknown_action"])
    except sc.CutoverError as exc:
        payload = exc.to_dict()
        pause = getattr(exc, "pause", None)
        if isinstance(pause, dict) and pause:
            payload["pause"] = dict(pause)
        if as_json:
            print(json.dumps(payload, indent=2, sort_keys=True, default=str))
        else:
            print(f"cutover: {exc.message}", file=sys.stderr)
            for reason in exc.reasons:
                print(f"  reason: {reason}", file=sys.stderr)
            if isinstance(pause, dict) and pause.get("message"):
                print(f"  pause: {pause['message']}", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f"cutover: {exc}", file=sys.stderr)
        return 2


__all__ = ['_cmd_prune', '_reset_worktrees', '_reset_reindex', '_cmd_reset', '_cmd_checkpoints', '_cmd_export', '_context_task_paths', '_context_nested_instructions', '_cmd_context', '_cmd_history', '_cmd_checkout', '_cmd_undo', '_recover_root', '_recover_status_text', '_recover_candidate_reason', '_recover_code_reason', '_recover_journal_display', '_cmd_recover_list', '_cmd_recover', '_cmd_index_scope', '_cmd_usage', '_cmd_cutover']

_common.forward_handlers(globals(), __all__)
