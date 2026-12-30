# ruff: noqa: F405, F821
"""Cmd Ops CLI implementation."""

from __future__ import annotations

import contextlib
from importlib import import_module as _import_module

# Import the submodule directly (not `from . import common`) so loading
# cmd_ops first never hits the package __getattr__ lazy-runtime hook while the
# runtime itself is still importing cmd_ops.
from .common import *  # noqa: F401, F403
_common = _import_module(".common", __package__)
globals().update({key: value for key, value in vars(_common).items()
                  if not (key.startswith("__") and key.endswith("__"))})

def _cmd_instance(args) -> int:
    """Manage stored instances without changing this process's selection."""
    import json

    from .. import instance_ui, instances

    action, name = args.action, args.name
    try:
        active = instance_ui.current()
        directory = active.instances_dir
        if args.temporary and action != "create":
            raise instances.InstanceError("--temporary requires create")
        if action in ("status", "list") and name:
            raise instances.InstanceError(f"{action} takes no name")
        if action in ("inspect", "cleanup", "restart") and not name:
            raise instances.InstanceError(f"{action} requires an explicit name")

        def public(info):
            record = info.to_dict()
            record.pop("owner_token", None)
            record["active"] = info.name == active.name
            record["cleanup_protected"] = info.live or record["active"]
            return record

        runtime = instance_ui.runtime_status()
        result = {"active": {**active.to_dict(), "cleanup_protected": True, **runtime}}
        if action == "list":
            result["instances"] = [public(i) for i in instances.list_instances(
                instances_dir=directory)]
        elif action == "create":
            result["instance"] = public(instances.create_instance(
                name, temporary=args.temporary, instances_dir=directory))
        elif action == "inspect":
            result["instance"] = public(instances.inspect_instance(
                name, instances_dir=directory))
        elif action in ("cleanup", "restart"):
            if name == active.name:
                raise instances.InstanceError(f"active instance {name!r} is protected")
            info = instances.inspect_instance(name, instances_dir=directory)
            if not args.yes and (action == "cleanup" or info.temporary):
                raise instances.InstanceError(
                    f"{action} can delete {info.identity.root}; confirm with --yes")
            if action == "cleanup":
                result.update(instances.cleanup_instance(
                    name, instances_dir=directory).to_dict())
            else:
                result["instance"] = public(instances.restart_instance(
                    name, instances_dir=directory))
    except (instances.InstanceError, OSError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}))
        else:
            print(f"instance: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result))
        return 0
    print(f"Active: {active.name} ({active.kind}) · protected from cleanup here")
    print(f"Runtime: {instance_ui.runtime_label(runtime)}")
    if action == "status":
        print(f"Config: {active.user_config}\nState: {active.state_dir}"
              f"\nBrowser data: {active.browser_data_dir}")
    records = [result["instance"]] if "instance" in result else result.get("instances", [])
    for item in records:
        status = "cleanup protected" if item["cleanup_protected"] else "idle"
        print(f"{item['name']} ({item['kind']}, generation {item['generation']}) "
              f"· {status} · {item['root']}")
        for reason in item["live_reasons"]:
            print(f"  {reason}")
    for removed in result.get("removed", []):
        print(f"Removed: {removed}")
    return 0


def _cmd_worktree(args) -> int:
    """`pedacito worktree create|list|remove`."""
    from .. import worktree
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


def _workflow_root(args) -> Path:
    raw = getattr(args, "root", None)
    return Path(raw).expanduser().resolve() if raw else Path(".").resolve()


def _workflow_spec(root: Path, ref: str):
    from .. import workflow_dag
    path = workflow_dag.find_workflow_spec(root, ref)
    if path is None:
        print(i18n.t("cli.workflow.error.not_found", name=ref), file=sys.stderr)
        return None
    try:
        return workflow_dag.load_workflow_spec(path, root)
    except workflow_dag.WorkflowSpecError as exc:
        print(f"{i18n.t('cli.workflow.error.invalid')}: {exc}", file=sys.stderr)
        return None


def _print_workflow_run(run, json_out: bool) -> None:
    if json_out:
        print(json.dumps(run.to_dict(), indent=2, sort_keys=True))
        return
    print(i18n.t("cli.workflow.run.summary", run_id=run.run_id,
                 workflow=run.spec_name, status=run.status,
                 cost=run.total_cost_usd))
    for node_id, execution in run.nodes.items():
        line = (f"  {node_id:<20} {execution.status:<9} "
                f"attempts={execution.attempts} cost=${execution.cost_usd:.4f}")
        print(line)
        if execution.error:
            print(f"    {execution.error}", file=sys.stderr)


@contextlib.contextmanager
def _workflow_json_stdout(json_out: bool):
    """While a workflow ``run``/``resume`` executes with ``--json``, route any
    model/goal prose the runner prints to stderr so stdout stays exactly one
    JSON document (BUG-R1-12)."""
    if not json_out:
        yield
        return
    with contextlib.redirect_stdout(sys.stderr):
        yield


def _cmd_workflow(args) -> int:
    """`pedacito workflow list|validate|run|resume|status`."""
    from .. import personas, workflow_dag

    root = _workflow_root(args)
    action = str(getattr(args, "workflow_action", "") or "list")
    json_out = bool(getattr(args, "json", False))

    if action == "list":
        specs = workflow_dag.list_workflow_specs(root)
        persona_rows = ([item.to_dict() for item in personas.list_personas(root)]
                        if getattr(args, "personas", False) else None)
        if json_out:
            payload = {"workflows": [spec.to_dict() for spec in specs]}
            if persona_rows is not None:
                payload["personas"] = persona_rows
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0
        if not specs:
            print(i18n.t("cli.workflow.list.empty"))
        for spec in specs:
            print(f"{spec.name:<24} {len(spec.nodes):>3} nodes  "
                  f"{spec.description[:100]}")
        if persona_rows is not None:
            print(i18n.t("cli.workflow.list.personas"))
            for item in persona_rows:
                print(f"  {item['name']:<16} [{item['source']}] "
                      f"{item['description']}")
        return 0

    if action == "validate":
        results: dict[str, list[str]] = {}
        for ref in list(getattr(args, "target", []) or []):
            spec = _workflow_spec(root, ref)
            if spec is None:
                results[ref] = ["spec could not be loaded"]
                continue
            results[ref] = workflow_dag.validate_workflow_dag(spec, root=root)
        ok = all(not errors for errors in results.values())
        if json_out:
            print(json.dumps({"ok": ok, "results": results},
                             indent=2, sort_keys=True))
        else:
            for ref, errors in results.items():
                if errors:
                    print(f"{ref}: {i18n.t('cli.workflow.validate.invalid')}",
                          file=sys.stderr)
                    for error in errors:
                        print(f"  - {error}", file=sys.stderr)
                else:
                    print(f"{ref}: {i18n.t('cli.workflow.validate.ok')}")
        return 0 if ok else 1

    if action == "status":
        run_id = str(getattr(args, "run_id", "") or "")
        try:
            run = workflow_dag.workflow_status(root, run_id)
        except workflow_dag.WorkflowSpecError as exc:
            print(f"{i18n.t('cli.workflow.error.invalid')}: {exc}",
                  file=sys.stderr)
            return 2
        if run is None:
            print(i18n.t("cli.workflow.status.empty"), file=sys.stderr)
            return 1
        _print_workflow_run(run, json_out)
        return 0

    if action == "resume":
        run_id = str(getattr(args, "run_id", "") or "")
        try:
            existing = workflow_dag.load_workflow_run(root, run_id)
        except workflow_dag.WorkflowSpecError as exc:
            print(f"{i18n.t('cli.workflow.error.invalid')}: {exc}",
                  file=sys.stderr)
            return 2
        if existing is None:
            print(i18n.t("cli.workflow.error.run_not_found", run_id=run_id),
                  file=sys.stderr)
            return 1
        spec = _workflow_spec(root, existing.spec_name)
        if spec is None:
            return 2
        cfg = _light_config(args)
        try:
            with _workflow_json_stdout(json_out):
                run = workflow_dag.run_workflow(
                    spec, root, cfg, resume_run_id=run_id)
        except (workflow_dag.WorkflowSpecError, personas.PersonaError) as exc:
            print(f"{i18n.t('cli.workflow.error.invalid')}: {exc}",
                  file=sys.stderr)
            return 2
        except Exception as exc:
            print(f"{i18n.t('cli.workflow.error.run_failed')}: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        _print_workflow_run(run, json_out)
        return 0 if run.status == "done" else 1

    # action == "run"
    spec = _workflow_spec(root, str(getattr(args, "target", "") or ""))
    if spec is None:
        return 2
    overrides = {}
    if getattr(args, "max_cost", None) is not None:
        overrides["max_cost_usd"] = max(0.0, float(args.max_cost))
    if getattr(args, "max_minutes", None) is not None:
        overrides["max_minutes"] = max(0.0, float(args.max_minutes))
    if overrides:
        from dataclasses import replace
        spec = replace(spec, **overrides)
    errors = workflow_dag.validate_workflow_dag(spec, root=root)
    if errors:
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 2
    cfg = _light_config(args)
    try:
        with _workflow_json_stdout(json_out):
            run = workflow_dag.run_workflow(spec, root, cfg)
    except (workflow_dag.WorkflowSpecError, personas.PersonaError) as exc:
        print(f"{i18n.t('cli.workflow.error.invalid')}: {exc}",
              file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"{i18n.t('cli.workflow.error.run_failed')}: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    _print_workflow_run(run, json_out)
    return 0 if run.status == "done" else 1


def _audit_root(args) -> Path:
    raw = getattr(args, "root", None) or getattr(args, "project", None) or "."
    return Path(str(raw)).expanduser().resolve()


def _print_audit_findings(findings) -> None:
    if not findings:
        print("No security findings.")
        return
    for finding in findings:
        loc = f"{finding.file}:{finding.line}" if finding.line else finding.file
        print(f"{finding.finding_id} [{finding.severity}] "
              f"{finding.category} {loc}")
        print(f"    {finding.title}")
        if finding.evidence:
            print(f"    evidence: {finding.evidence}")


def _audit_client(args, cfg):
    """The ``LLMClient`` for a live ``pdc audit``, or ``None`` for `--offline`
    / no configured model.

    Construction is local and makes no network call; the live runner inside
    `security_audit` falls back to the deterministic scan (with a warning) when
    the server is unreachable or a node's model call fails."""
    if getattr(args, "offline", False):
        return None
    if not str(getattr(cfg, "model", "") or ""):
        return None
    try:
        return LLMClient(cfg)
    except Exception:
        return None


def _cmd_audit(args) -> int:
    """`pedacito audit [PROJECT] [--offline] [--fix ID ...]`: run the security
    review DAG (deterministic pre-scan by default, zero model calls with
    `--offline`) and, with `--fix`, apply selected findings inside an isolated
    git worktree (never the user's working tree)."""
    from .. import sandbox as sandbox_mod
    from .. import security_audit

    root = _audit_root(args)
    json_out = bool(getattr(args, "json", False))
    cfg = _light_config(args)
    fix_ids = list(getattr(args, "fix", None) or ())
    offline = bool(getattr(args, "offline", False))

    report = security_audit.run_security_audit(
        root, cfg, offline=offline,
        max_cost_usd=float(getattr(args, "max_cost", 1.0) or 1.0),
        max_minutes=float(getattr(args, "max_minutes", 15.0) or 15.0),
        client=_audit_client(args, cfg) if not offline else None)

    for warning in getattr(report, "warnings", ()) or ():
        print(f"audit: warning: {warning}", file=sys.stderr)

    min_severity = str(getattr(args, "severity", None) or "").strip().lower()
    findings = report.findings
    if min_severity and min_severity in security_audit.SEVERITY_LEVELS:
        floor = security_audit.SEVERITY_LEVELS.index(min_severity)
        findings = tuple(
            finding for finding in findings
            if security_audit.SEVERITY_LEVELS.index(finding.severity) <= floor)

    if fix_ids:
        try:
            result = security_audit.remediate_findings(root, cfg, report,
                                                       fix_ids)
        except sandbox_mod.SandboxRefused as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if json_out:
            print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
            return 0 if (not result.error and result.verified_green) else 1
        if result.error:
            print(f"audit --fix: {result.error}", file=sys.stderr)
            return 1
        print(f"Worktree: {result.worktree_path}")
        print(f"Branch:   {result.worktree_branch}")
        print(f"Changed:  {', '.join(result.files_changed) or '(none)'}")
        print("Verified: " + ("green" if result.verified_green
                              else "needs review"))
        if result.diff:
            print("Diff:")
            print(result.diff)
        return 0 if result.verified_green else 1

    if json_out:
        payload = report.to_dict()
        payload["findings"] = [finding.to_dict() for finding in findings]
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        _print_audit_findings(findings)
    return 0


def _workspace_root(args) -> Path:
    raw = getattr(args, "root", None)
    return Path(raw).expanduser().resolve() if raw else Path(".").resolve()


def _workspace_roots_to_dicts(ws) -> list[dict]:
    out = []
    for alias in sorted(ws.roots):
        root = ws.roots[alias]
        out.append({
            "alias": alias,
            "path": str(root.path),
            "package_name": root.package_name,
            "language": root.language,
            "policy_file": root.policy_file,
            "read_only": root.read_only,
        })
    return out


def _cmd_project(args) -> int:
    """`pedacito project [DIR] [--json]`: zero-config offline detection of the
    test runner, locally present fast checks, git status and running local
    inference servers (loopback probes only, no downloads)."""
    import json
    from .. import workspace
    raw = getattr(args, "root", None) or getattr(args, "project", None)
    if not raw:
        paths = getattr(args, "paths", None) or ["."]
        raw = paths[0] if isinstance(paths, (list, tuple)) else paths
    root = Path(str(raw or ".")).expanduser().resolve()
    if not root.is_dir():
        print(f"project: not a directory: {root}", file=sys.stderr)
        return 2
    detection = workspace.detect_project_environment(root)
    if getattr(args, "json", False):
        print(json.dumps(detection, ensure_ascii=False, indent=2, default=str))
        return 0
    tr = detection.get("test_runner") or {}
    git = detection.get("git") or {}
    print(f"Project: {detection.get('root') or root}")
    print(f"  test runner: {tr.get('name') or '(none detected)'}"
          + (f"  [{tr.get('command')}]" if tr.get("command") else ""))
    print(f"  linter: {detection.get('linter') or '(none locally present)'}")
    print(f"  type checker: {detection.get('type_checker') or '(none locally present)'}")
    if git.get("is_repo"):
        dirty = "dirty" if git.get("dirty") else "clean"
        ab = ""
        if git.get("ahead") is not None or git.get("behind") is not None:
            ab = f", ahead {git.get('ahead')}, behind {git.get('behind')}"
        print(f"  git: {git.get('branch') or '(detached)'} @ "
              f"{git.get('head') or '?'} ({dirty}{ab})")
    else:
        print("  git: not a repository")
    servers = detection.get("servers") or []
    if servers:
        print("  local inference servers:")
        for srv in servers:
            models = ", ".join(srv.get("models") or ()) or "(no models listed)"
            print(f"    - {srv.get('label')}: {srv.get('base_url')} "
                  f"({models})")
    else:
        print("  local inference servers: none answered on loopback")
    return 0


def _cmd_workspace(args) -> int:
    """`pedacito workspace init|list|status|index`."""
    from .. import multi_repo

    root = _workspace_root(args)
    action = str(getattr(args, "workspace_action", "") or "list")
    json_out = bool(getattr(args, "json", False))

    if action == "init":
        manifest = root / multi_repo.WORKSPACE_MANIFEST_FILE
        if manifest.exists() and not getattr(args, "force", False):
            print(i18n.t("cli.workspace.init.exists", path=str(manifest)),
                  file=sys.stderr)
            return 1
        manifest.parent.mkdir(parents=True, exist_ok=True)
        fileio.write(manifest, multi_repo.INIT_TEMPLATE)
        print(i18n.t("cli.workspace.init.wrote", path=str(manifest)))
        print(i18n.t("cli.workspace.init.trust_hint"))
        return 0

    cfg = _light_config(args)
    try:
        ws = multi_repo.MultiRepoWorkspace.discover(root, cfg)
    except multi_repo.MultiRepoError as exc:
        print(f"{i18n.t('cli.workspace.error')}: {exc}", file=sys.stderr)
        return 1

    if action == "list":
        if json_out:
            print(json.dumps({"roots": _workspace_roots_to_dicts(ws)},
                             indent=2, sort_keys=True))
            return 0
        if not ws.roots:
            print(i18n.t("cli.workspace.list.empty"))
            return 0
        for alias in sorted(ws.roots):
            r = ws.roots[alias]
            bits = [alias, str(r.path)]
            if r.package_name:
                bits.append(r.package_name)
            if r.language:
                bits.append(r.language)
            if r.read_only:
                bits.append("read-only")
            print("  " + "  ".join(bits))
        return 0

    if action == "status":
        rows = []
        for alias in sorted(ws.roots):
            r = ws.roots[alias]
            idx = index_mod.Index.load(r.path)
            if idx is None:
                rows.append({"alias": alias, "indexed": False,
                             "files": 0, "chunks": 0})
            else:
                rows.append({"alias": alias, "indexed": True,
                             "files": len(idx.files), "chunks": len(idx.chunks)})
        if json_out:
            print(json.dumps({"roots": rows}, indent=2, sort_keys=True))
            return 0
        for row in rows:
            if row["indexed"]:
                print(f"  {row['alias']:<16} indexed  {row['files']} files / "
                      f"{row['chunks']} chunks")
            else:
                print(f"  {row['alias']:<16} not indexed")
        return 0

    if action == "index":
        try:
            indexes = ws.index_all(summarise=False)
            rows = [{"alias": alias, "files": len(idx.files),
                     "chunks": len(idx.chunks)}
                    for alias, idx in sorted(indexes.items())]
            if json_out:
                print(json.dumps({"indexed": rows}, indent=2, sort_keys=True))
                return 0
            for row in rows:
                print(f"  {row['alias']:<16} {row['files']} files / "
                      f"{row['chunks']} chunks")
            return 0
        finally:
            ws.close()

    print(i18n.t("cli.workspace.error") + f": unknown action {action!r}",
          file=sys.stderr)
    return 2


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
    from .. import gitops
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
            root, message,
            allow_secrets=getattr(args, "allow_secrets", False),
            signoff=bool(getattr(args, "signoff", False)),
            gpg_sign=getattr(args, "gpg_sign", None))
    except gitops.GitOpsError as e:
        print(f"commit: {e}", file=sys.stderr)
        return 1
    sha = str(result.get("commit") or "")
    print(f"Committed {sha[:12]}: {result['message']}")
    print("Nothing was pushed; push the branch yourself when ready.")
    return 0


def _cmd_pr(args) -> int:
    """`pedacito pr`: draft (and with gh, open) a pull request; never pushes."""
    from .. import gitops
    if getattr(args, "watch", False):
        return _cmd_pr_watch(args)
    json_out = bool(getattr(args, "json", False))
    dry_run = bool(getattr(args, "dry_run", False))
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
        if not dry_run:
            if not getattr(args, "yes", False) \
                    and not _confirm_git_action(
                        "Open this pull request? [y/N] "):
                if json_out:
                    print(json.dumps({
                        "ok": False, "action": "pr", "cancelled": True,
                        "base": args.base, "title": title, "body": body,
                        "dry_run": False,
                    }, ensure_ascii=False))
                else:
                    print("Pull request cancelled.", file=sys.stderr)
                return 1
        if dry_run:
            payload = {
                "ok": True,
                "action": "pr",
                "base": args.base,
                "title": title,
                "body": body,
                "dry_run": True,
                "created": False,
            }
            if json_out:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(f"Base: {args.base}")
                print(f"Title: {title}")
                print("Body:")
                print(body)
                print("Dry run only: no pull request was created.",
                      file=sys.stderr)
            return 0
        result = gitops.create_pr(root, title, body, base=args.base,
                                  draft=getattr(args, "draft", False))
        if json_out:
            payload = {
                "ok": True,
                "action": "pr",
                "base": args.base,
                "title": title,
                "body": body,
                "dry_run": False,
                "created": True,
                "url": result.get("url") or "",
                "output": result.get("output") or "",
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
    except gitops.GitOpsError as e:
        if json_out:
            print(json.dumps({"ok": False, "action": "pr",
                              "error": str(e), "dry_run": dry_run},
                             ensure_ascii=False))
        else:
            print(f"pr: {e}", file=sys.stderr)
        return 1
    print(result.get("url") or result.get("output") or "Pull request created.")
    print("Pedacito did not push the branch; gh opened the PR from the "
          "branch as published.", file=sys.stderr)
    return 0


# --- CI and PR-watch workflows (WP-5201) ----------------------------------

def _ci_root(args) -> Path:
    """The project directory for `issue`/`review`/`fix-ci` (positional)."""
    raw = getattr(args, "project", None) or "."
    return Path(str(raw)).expanduser().resolve()


def _ci_sandbox_gate(args, *, writes: bool) -> bool:
    """Apply the D14 unattended gate before a CI workflow can write.

    The isolated worktree is git isolation, not an OS sandbox; an unattended
    fix that writes or runs commands still needs an active sandbox backend.
    Analysis-only and dry runs skip the gate.
    """
    if not writes:
        return True
    from .. import sandbox as sandbox_mod
    try:
        cfg = _light_config(args)
        sandbox_mod.enforce_unattended_gate(cfg, requires_sandbox=True)
    except sandbox_mod.SandboxRefused as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return False
    return True


def _print_ci_result(result: dict, *, json_out: bool) -> None:
    import json as _json
    if json_out:
        print(_json.dumps(result, ensure_ascii=False, default=str))
        return
    action = result.get("action") or "ci"
    if action == "issue-to-pr":
        issue = result.get("issue") or {}
        print(f"Issue #{issue.get('number') or issue.get('ref')}: "
              f"{issue.get('title') or ''}")
        if result.get("dry_run"):
            print("Dry run: no branch, model call or write.")
            print(result.get("task") or "")
            return
        if result.get("branch"):
            print(f"Branch: {result['branch']}")
        if result.get("draft"):
            print("Draft PR title: " + str(result["draft"].get("title") or ""))
        runner = result.get("runner") or {}
        if runner.get("skipped"):
            print("Task prepared only (--no-model).")
        elif result.get("ok"):
            print("Implementation task finished. Review the diff, run the "
                  "tests, then commit and push yourself.")
        else:
            print(f"Task failed: {result.get('error') or runner.get('error')}",
                  file=sys.stderr)
        return
    if action == "review-pr":
        target = result.get("pr") or "(branch against "\
            + str(result.get("base")) + ")"
        print(f"PR: {target}")
        print(f"Files: {len(result.get('files') or [])}  "
              f"+{result.get('added', 0)} / -{result.get('removed', 0)}")
        findings = result.get("secret_findings") or []
        if findings:
            print(f"Secret scan: {len(findings)} possible finding(s)")
        print()
        print(result.get("body") or "")
        if result.get("posted"):
            print("\nPosted as a PR comment (never approves or merges).")
        elif result.get("dry_run"):
            print("\nDry run: no comment was posted.")
        return
    if action == "fix-ci":
        print(f"CI source: {result.get('log_source')}")
        for key in ("proposal", "worktree", "branch"):
            if result.get(key):
                print(f"{key.capitalize()}: {result[key]}")
        if result.get("needs_worktree"):
            print("Re-run with --worktree to stage a bounded fix in an "
                  "isolated worktree.")
        elif result.get("worktree"):
            print("Fix staged locally. Pedacito never pushes; review and "
                  "publish it yourself.")
        return
    if action == "pr-watch":
        print(f"PR #{result.get('pr')}: {len(result.get('failures') or [])} "
              f"failed check(s), "
              f"{len(result.get('actionable_reviews') or [])} actionable "
              f"review(s) after {result.get('cycles', 0)} cycle(s)")
        for item in result.get("proposals") or []:
            if item.get("proposal"):
                print(f"  proposal: {item['proposal']}")
            if item.get("worktree"):
                print(f"  worktree: {item['worktree']}")
            if item.get("error"):
                print(f"  error: {item['error']}", file=sys.stderr)
        print("Nothing was pushed; review the proposal and push yourself.")
        return
    print(str(result))


# WP-9901B: the issue workflow CLI lives in cmd_issue; keep the historical
# cmd_ops._cmd_issue export as an exact alias so existing imports and the
# declarative registry stay truthful.
from .cmd_issue import _cmd_issue as _cmd_issue


def _cmd_review(args) -> int:
    """`pedacito review`: a redacted PR/branch review, with optional post."""
    from .. import ci_workflows
    json_out = bool(getattr(args, "json", False))
    runner = None if getattr(args, "no_model", False) else \
        ci_workflows._default_agent_runner
    try:
        result = ci_workflows.run_review_pr(
            _ci_root(args), base=str(getattr(args, "base", "main") or "main"),
            pr=getattr(args, "pr", None),
            post=bool(getattr(args, "post", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            json_out=json_out,
            no_model=bool(getattr(args, "no_model", False)),
            runner=runner)
    except ci_workflows.CiError as exc:
        print(f"review: {exc}", file=sys.stderr)
        return 1
    _print_ci_result(result, json_out=json_out)
    return 0


def _cmd_fix_ci(args) -> int:
    """`pedacito fix-ci`: diagnose failing CI and stage a bounded fix."""
    from .. import ci_workflows
    json_out = bool(getattr(args, "json", False))
    writes = (bool(getattr(args, "worktree", False))
              and not bool(getattr(args, "dry_run", False)))
    if writes and not _ci_sandbox_gate(args, writes=True):
        return 2
    try:
        result = ci_workflows.run_fix_ci(
            _ci_root(args),
            pr=getattr(args, "pr", None),
            run_id=getattr(args, "run_id", None),
            log_file=getattr(args, "log", None),
            worktree=bool(getattr(args, "worktree", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            json_out=json_out)
    except ci_workflows.CiError as exc:
        print(f"fix-ci: {exc}", file=sys.stderr)
        return 1
    _print_ci_result(result, json_out=json_out)
    return 0 if result.get("ok") else 1


def _cmd_pr_watch(args) -> int:
    """`pedacito pr --watch`: poll one PR and stage bounded fixes."""
    from .. import pr_watch
    json_out = bool(getattr(args, "json", False))
    if not bool(getattr(args, "dry_run", False)) \
            and not _ci_sandbox_gate(args, writes=True):
        return 2
    try:
        result = pr_watch.watch_pr(
            _root(args),
            pr=getattr(args, "pr", None),
            interval=float(getattr(args, "interval", 30.0) or 30.0),
            max_cycles=int(getattr(args, "max_cycles", 20) or 20),
            max_cost=float(getattr(args, "max_cost", 0.0) or 0.0),
            once=bool(getattr(args, "once", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            json_out=json_out)
    except (pr_watch.PrWatchError, pr_watch.ci.CiError) as exc:
        print(f"pr --watch: {exc}", file=sys.stderr)
        return 1
    _print_ci_result(result, json_out=json_out)
    return 0 if result.get("ok") else 1



def _cmd_daemon(args) -> int:
    """`pedacito daemon [start|stop|restart|status|sessions]` (loopback-only)."""
    from .. import daemon as daemon_mod

    action = str(getattr(args, "action", "status") or "status").lower()
    json_out = bool(getattr(args, "json", False))
    state_dir = getattr(args, "state_dir", None)
    restart_requested = action == "restart"
    previous_pid = None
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

    if action == "restart":
        info = daemon_mod.read_daemon_info(state_dir)
        if info is not None:
            previous_pid = info.get("pid")
            code, body = daemon_mod.daemon_request(
                "POST", "/v1/shutdown", {}, state_dir=state_dir, timeout=3.0)
            acknowledged = code in (200, 202) and bool(
                body.get("stopping") or body.get("ok"))
            deadline = time.time() + 6.0
            while time.time() < deadline:
                if daemon_mod.read_daemon_info(state_dir) is None:
                    break
                time.sleep(0.05)
            stopped = daemon_mod.read_daemon_info(state_dir) is None
            if not stopped and not acknowledged:
                if json_out:
                    print(json.dumps({
                        "ok": False, "running": True, "restarted": False,
                        "error": body.get("error") or "daemon did not stop",
                        "response": body,
                    }))
                else:
                    print(
                        "daemon restart failed: could not stop the running "
                        "daemon", file=sys.stderr)
                return 1
            if not stopped:
                # Acknowledged but the process/socket is still present: refuse
                # to start a second daemon or claim a clean restart.
                if json_out:
                    print(json.dumps({
                        "ok": False, "running": True, "restarted": False,
                        "error": "daemon did not stop in time",
                        "response": body,
                    }))
                else:
                    print("daemon restart failed: stop timed out",
                          file=sys.stderr)
                return 1
        action = "start"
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
    restart_prefix = {}
    if restart_requested:
        restart_prefix = {"restarted": True}
        if previous_pid is not None:
            restart_prefix["previous_pid"] = previous_pid
    port = int(getattr(args, "port", 0) or 0)
    channels_arg = getattr(args, "channels", None)
    cfg = (_light_config(args)
           if (channels_arg or getattr(args, "foreground", False)) else None)
    # WP-8106: `daemon_port` is a live runtime default -- when --port is not
    # given (0 = ephemeral), fall back to the config's daemon_port so the
    # setting actually selects the loopback port.
    if port == 0:
        if cfg is None:
            try:
                cfg = _light_config(args)
            except ConfigError:
                cfg = None
        if cfg is not None:
            port = int(getattr(cfg, "daemon_port", 0) or 0)
    if channels_arg and cfg is not None:
        # BUG-5109: say why a `--channels` selection is a no-op instead of
        # silently starting with an empty relay.
        warning = _channels_warning(cfg, channels_arg)
        if warning:
            print(f"warning: {warning}", file=sys.stderr)
    if not getattr(args, "foreground", False):
        import subprocess
        cmd = [sys.executable, "-m", "pedacito", "daemon", "start",
               "--foreground"]
        if port:
            cmd += ["--port", str(port)]
        if state_dir:
            cmd += ["--state-dir", str(state_dir)]
        if channels_arg:
            cmd += ["--channels", str(channels_arg)]
        from .. import instance_paths as _instance_paths
        kwargs: dict = {"shell": False, "stdin": subprocess.DEVNULL,
                        "stdout": subprocess.DEVNULL,
                        "stderr": subprocess.DEVNULL,
                        "env": _instance_paths.apply_identity_env(os.environ)}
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
                    print(json.dumps({"ok": True, "running": True,
                                      **restart_prefix, **info},
                                     default=str))
                else:
                    verb = ("daemon restarted" if restart_requested
                            else "daemon started")
                    print(f"{verb} at {info.get('url')} "
                          f"(pid {info.get('pid')})")
                return 0
            time.sleep(0.1)
        print("daemon start timed out; no discovery file appeared",
              file=sys.stderr)
        return 1

    if cfg is None:
        cfg = _light_config(args)
    relay_channels = _channels_for(args, cfg)
    server = daemon_mod.DaemonServer(port=port, state_dir=state_dir,
                                     runner=daemon_mod.run_task_in_session,
                                     channels=relay_channels)
    info = server.start()
    if json_out:
        payload = dict(info)
        payload.pop("token", None)
        if restart_requested:
            payload.update(restart_prefix)
        print(json.dumps(payload, default=str))
    else:
        verb = "daemon restarted" if restart_requested else "daemon listening"
        print(f"{verb} at {info['url']} (pid {info['pid']})")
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
    from .. import scheduler
    from .. import sandbox as sandbox_mod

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
        trig_mode = str(getattr(args, "trigger_mode", "") or "").strip() or None
        if getattr(args, "observe", False):
            trig_mode = "observe"
        if trig_mode is None:
            trig_mode = "active"   # explicit on-demand run-once
        try:
            outcome = scheduler.run_due(specs[0], cfg, datetime.now(),
                                        session_id=spec_id,
                                        trigger_mode=trig_mode)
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
    trig_mode = str(getattr(args, "trigger_mode", "") or "").strip() or None
    if getattr(args, "observe", False):
        trig_mode = "observe"
    try:
        result = scheduler.run_scheduler(
            cfg, poll_seconds=float(getattr(args, "poll_seconds", 15.0) or 15.0),
            trigger_mode=trig_mode)
    except KeyboardInterrupt:
        result = {"ran": 0}
    if json_out:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"Stopped after {result.get('ran', 0)} run(s).")
    return 0


def _cmd_watch(args) -> int:
    """`pedacito watch [PROJECT] --glob ... -t ...`: debounced file watcher."""
    from .. import sandbox as sandbox_mod
    from .. import watcher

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
    trig_mode = str(getattr(args, "trigger_mode", "") or "").strip() or None
    if getattr(args, "observe", False):
        trig_mode = "observe"
    try:
        if getattr(args, "once", False):
            result = watcher.watch_once(rule, cfg, wait=wait, mode=trig_mode)
        else:
            result = watcher.run_watcher(rule, cfg, mode=trig_mode)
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
    relay = ", ".join(str(c) for c in (ws.get("relay_channels") or []))
    if relay:
        lines.append(f"relay     {relay}")
    return "\n".join(lines)


def _cmd_agents(args) -> int:
    """`pedacito agents [list|attach|steer|cancel|diff] [SESSION_ID]` and its
    `pedacito sessions` alias: supervise live daemon/background sessions."""
    from .. import daemon as daemon_mod

    action = str(getattr(args, "action", "list") or "list").lower()
    sid = str(getattr(args, "session_id", "") or "").strip()
    json_out = bool(getattr(args, "json", False))
    state_dir = getattr(args, "state_dir", None)
    checked_dir = daemon_mod.state_dir_path(state_dir)

    def transport_error(payload):
        error = payload.get("error") or payload.get("detail") or "daemon request failed"
        if json_out:
            print(json.dumps({"ok": False, **payload, "error": error}, default=str))
        elif error == "daemon not running":
            print(f"daemon not running (state dir: {checked_dir})", file=sys.stderr)
        else:
            print(f"{action}: daemon request failed: {error}", file=sys.stderr)
        return 1

    if action == "list":
        info = daemon_mod.read_daemon_info(state_dir)
        if info is None:
            if json_out:
                out_obj: dict[str, Any] = {"sessions": []}
                if state_dir:
                    out_obj["state_dir"] = str(checked_dir)
                print(json.dumps(out_obj))
            else:
                print(f"daemon not running (state dir: {checked_dir})")
            return 0
        code, body = daemon_mod.daemon_request(
            "GET", "/v1/sessions", state_dir=state_dir, timeout=3.0)
        if code == 0:
            return transport_error(body)
        sessions = (body.get("sessions") or []) if code == 200 else []
        # `--channels` narrows the list to sessions using the named relay
        # channels (empty = show every live session).
        wanted = {n.strip().lower() for n in
                  str(getattr(args, "channels", "") or "").split(",")
                  if n.strip()}
        if wanted:
            sessions = [
                ws for ws in sessions
                if wanted & {str(c).lower() for c in (ws.get("relay_channels") or [])}
            ]
        if json_out:
            print(json.dumps({"sessions": sessions}, default=str))
            return 0 if code == 200 else 1
        if code != 200:
            print(f"daemon error: {body.get('error') or code}",
                  file=sys.stderr)
            return 1
        if not sessions:
            print(f"no active sessions (state dir: {checked_dir})")
            return 0
        for ws in sessions:
            branch = ws.get("worktree_branch") or ""
            task = str(ws.get("task") or "")[:40]
            extra = f" worktree={branch}" if branch else ""
            relay = ", ".join(str(c) for c in (ws.get("relay_channels") or []))
            rinfo = f" relay=[{relay}]" if relay else ""
            print(f"{ws.get('session_id')}  {ws.get('state')}  "
                  f"{ws.get('root')}{extra}{rinfo}  {task}")
        return 0
    resolved = None
    if not sid:
        # WP08: explicit identity OR an unambiguous workspace match.  A
        # daemon attach never silently falls back to a local session.
        if action not in ("attach", "status", "diff", "steer", "queue-next",
                          "pause", "resume", "cancel", "branch", "compare",
                          "retry", "revise-hunk", "update-criteria"):
            print(f"usage: pedacito agents {action} SESSION_ID", file=sys.stderr)
            return 2
        raw_root = (getattr(args, "root", None)
                    or getattr(args, "project", None))
        root_val = (Path(str(raw_root)).expanduser().resolve()
                    if raw_root else Path.cwd().resolve())
        code, resolved = daemon_mod.resolve_session(
            "", root=root_val, state_dir=state_dir,
            client_id=("cli" if action == "attach" else ""),
            timeout=3.0)
        if code == 0:
            return transport_error(resolved)
        if code != 200 or not resolved.get("session_id"):
            err = (resolved.get("error") or resolved.get("detail")
                   or f"could not resolve workspace {root_val}")
            if json_out:
                print(json.dumps(resolved, default=str))
            else:
                print(f"{action}: {err}", file=sys.stderr)
            return 1
        sid = str(resolved["session_id"])
        if action == "attach":
            if json_out:
                print(json.dumps(resolved, default=str))
            else:
                print(_session_summary(resolved))
            return 0
    code = 0
    body: dict = {}
    if action == "attach":
        attach_body: dict = {"session_id": sid, "client_id": "cli"}
        raw_root = (getattr(args, "root", None)
                    or getattr(args, "project", None))
        if raw_root:
            attach_body["root"] = str(Path(str(raw_root)).expanduser().resolve())
        code, body = daemon_mod.daemon_request(
            "POST", "/v1/sessions", attach_body, state_dir=state_dir,
            timeout=3.0)
    elif action == "diff":
        code, body = daemon_mod.daemon_request(
            "GET", f"/v1/sessions/{sid}/diff", state_dir=state_dir,
            timeout=3.0)
    else:
        from .. import control_ui
        try:
            if resolved and resolved.get("control"):
                code, body = 200, resolved
            else:
                code, body = control_ui.command_context(
                    sid, action, state_dir=state_dir)
            if code == 200 and action != "status":
                request = control_ui.command(
                    body["control"], action, getattr(args, "message", "") or "",
                    command_id=getattr(args, "command_id", ""))
                if getattr(args, "expected_version", ""):
                    request["expected_version"] = args.expected_version
                code, body = control_ui.remote(sid, request, state_dir=state_dir)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    if code == 0:
        return transport_error(body)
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
    elif action == "status" and body.get("control"):
        print(control_ui.describe(body["control"]))
    elif body.get("status"):
        print(f"{action} {sid}: {body['status']} · {body['detail']} "
              f"({body['command_id']})")
    elif body.get("ok"):
        print(f"{action} {sid}: ok")
    else:
        print(f"{action} {sid}: {body.get('error') or body.get('detail') or 'failed'}",
              file=sys.stderr)
    return 0 if code in (200, 202) else 1


def _sessions_root(args) -> Path:
    """The project root `pdc sessions` queries (offline, no index inference)."""
    raw = getattr(args, "project", None) or getattr(args, "root", None)
    return Path(str(raw)).expanduser().resolve() if raw else Path(".").resolve()


def _live_daemon_sessions(state_dir) -> list[dict]:
    """Live daemon sessions ([] when no daemon is running)."""
    from .. import daemon as daemon_mod
    if daemon_mod.read_daemon_info(state_dir) is None:
        return []
    code, body = daemon_mod.daemon_request(
        "GET", "/v1/sessions", state_dir=state_dir, timeout=3.0)
    if code != 200:
        return []
    return [s for s in (body.get("sessions") or []) if isinstance(s, dict)]


def _session_extra_fields(rec) -> dict:
    """Additive WP-9705 organization fields, safe on pre-v5 records too."""
    folder = str(getattr(rec, "folder_name", "") or "")
    if not folder:
        folder = str(getattr(rec, "folder", "") or "")
    raw_tags = getattr(rec, "tags", ()) or ()
    if isinstance(raw_tags, str):
        raw_tags = [raw_tags] if raw_tags.strip() else []
    try:
        tags = [str(t) for t in raw_tags if str(t).strip()]
    except TypeError:
        tags = []
    return {
        "folder": folder,
        "folder_name": folder,
        "tags": tags,
        "parent_session_id": str(getattr(rec, "parent_session_id", "") or ""),
        "worktree_path": str(getattr(rec, "worktree_path", "") or ""),
        "worktree_status": str(getattr(rec, "worktree_status", "") or ""),
        "status_badge": str(getattr(rec, "status_badge", "") or ""),
    }


def _session_dict(rec, live, stats=None) -> dict:
    """One unified session row: SessionStore record + live daemon state."""
    row = {
        "session_id": rec.session_id,
        "title": rec.title,
        "mode": rec.mode,
        "active_branch": rec.active_branch,
        "head_turn_id": rec.head_turn_id,
        "created_at": rec.created_at,
        "updated_at": rec.updated_at,
        "project_root": rec.project_root,
        "pinned": bool(rec.pinned),
        "archived": bool(rec.archived),
        "git_branch": rec.git_branch,
        "pr_url": rec.pr_url,
        "state": (live or {}).get("state") or "",
        "model": "",
        "turn_count": 0,
    }
    row.update(_session_extra_fields(rec))
    if isinstance(stats, dict):
        row["model"] = str(stats.get("model") or row.get("model") or "")
        try:
            row["turn_count"] = int(stats.get("turn_count") or 0)
        except (TypeError, ValueError):
            row["turn_count"] = 0
        for key in ("worktree_status", "status_badge"):
            if stats.get(key) and not row.get(key):
                row[key] = str(stats.get(key) or "")
    if live:
        row["worktree_branch"] = live.get("worktree_branch") or ""
        row["task"] = live.get("task") or ""
        row["error"] = live.get("error") or ""
    return row


def _live_only_dict(ws) -> dict:
    """A daemon session with no SessionStore record yet (still shown)."""
    return {
        "session_id": ws.get("session_id") or "",
        "title": str(ws.get("task") or "")[:200],
        "mode": "daemon",
        "active_branch": ws.get("worktree_branch") or "",
        "head_turn_id": None,
        "created_at": ws.get("created_at") or 0.0,
        "updated_at": ws.get("last_activity") or ws.get("created_at") or 0.0,
        "project_root": ws.get("project_root") or ws.get("root") or "",
        "pinned": False,
        "archived": False,
        "git_branch": ws.get("worktree_branch") or "",
        "pr_url": "",
        "state": ws.get("state") or "",
        "worktree_branch": ws.get("worktree_branch") or "",
        "task": ws.get("task") or "",
        "error": ws.get("error") or "",
        "folder": "",
        "folder_name": "",
        "tags": [],
        "parent_session_id": "",
        "worktree_path": "",
        "worktree_status": "",
        "status_badge": "",
        "model": "",
        "turn_count": 0,
    }


def _session_stats_map(store, session_ids) -> dict:
    """Best-effort per-session stats map; empty on older stores."""
    ids = [str(sid) for sid in session_ids if str(sid or "").strip()]
    fn = getattr(store, "session_stats", None)
    if not ids or not callable(fn):
        return {}
    try:
        result = fn(ids)
    except Exception:
        return {}
    return result if isinstance(result, dict) else {}


_STATUS_LABELS = (
    ("pinned", "Pinned"),
    ("needs_attention", "Needs Attention"),
    ("active", "Active"),
    ("archived", "Archived"),
)


def _needs_attention(row) -> bool:
    badge = str(row.get("status_badge") or "").strip().lower()
    if badge and badge not in ("ok", "none", "normal", "active"):
        return True
    wt_status = str(row.get("worktree_status") or "").strip().lower()
    if wt_status in ("dirty", "conflict", "error", "failed", "missing",
                     "needs_attention", "attention"):
        return True
    state = str(row.get("state") or "").strip().lower()
    return state in ("error", "failed", "waiting_permission",
                     "needs_attention")


def _group_session_rows(rows, group_by: str) -> list[dict]:
    """Group unified CLI rows by folder, project, status or tag."""
    group_by = str(group_by or "").strip().lower()
    buckets: dict[str, dict] = {}
    order: list[str] = []

    def add(key: str, label: str, row: dict) -> None:
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {"key": key, "label": label, "sessions": []}
            buckets[key] = bucket
            order.append(key)
        sessions = bucket["sessions"]
        sid = row.get("session_id")
        if all(item.get("session_id") != sid for item in sessions):
            sessions.append(row)

    if group_by == "project":
        for row in rows:
            key = str(row.get("project_root") or "")
            add(key, key or "(unknown project)", row)
        order.sort(key=lambda k: (k == "", k))
    elif group_by == "status":
        labels = dict(_STATUS_LABELS)
        for row in rows:
            if row.get("archived"):
                key = "archived"
            elif row.get("pinned"):
                key = "pinned"
            elif _needs_attention(row):
                key = "needs_attention"
            else:
                key = "active"
            add(key, labels[key], row)
        order[:] = [key for key, _ in _STATUS_LABELS if key in buckets]
    elif group_by == "tag":
        for row in rows:
            tags = [str(t).strip() for t in (row.get("tags") or [])
                    if str(t).strip()]
            if not tags:
                add("", "Untagged", row)
            else:
                for tag in tags:
                    add(tag, tag, row)
        order.sort(key=lambda k: (k == "", k.lower()))
    else:
        for row in rows:
            key = str(row.get("folder_name") or row.get("folder") or "")
            add(key, key or "Unfiled", row)
        order.sort(key=lambda k: (k == "", k.lower()))

    groups: list[dict] = []
    for key in order:
        bucket = buckets[key]
        bucket["count"] = len(bucket["sessions"])
        groups.append(bucket)
    return groups


def _matches_pr(pr_url: str, from_pr: str) -> bool:
    """`--from-pr URL_OR_NUM` is a substring match on the recorded `pr_url`."""
    if not from_pr:
        return True
    return from_pr in str(pr_url or "")


def _print_session_rows(rows, json_out: bool, *, checked_dir: str = "") -> None:
    if json_out:
        print(json.dumps({"sessions": rows}, default=str))
        return
    for r in rows:
        pin = "*" if r.get("pinned") else " "
        state = f" [{r.get('state')}]" if r.get("state") else ""
        arch = " (archived)" if r.get("archived") else ""
        branch = f" git={r.get('git_branch')}" if r.get("git_branch") else ""
        pr = f" pr={r.get('pr_url')}" if r.get("pr_url") else ""
        folder = r.get("folder_name") or r.get("folder") or ""
        folder_s = f" folder={folder}" if folder else ""
        tags = r.get("tags") or []
        tags_s = " tags=" + ",".join(str(t) for t in tags) if tags else ""
        model_s = f" model={r.get('model')}" if r.get("model") else ""
        badge = r.get("status_badge") or ""
        badge_s = f" badge={badge}" if badge else ""
        title = r.get("title") or "(untitled)"
        print(f"{pin}{r.get('session_id')}{state}  {title}  "
              f"({r.get('mode')}){branch}{pr}{arch}"
              f"{folder_s}{tags_s}{model_s}{badge_s}")


def _print_grouped_session_rows(groups: list[dict]) -> None:
    for index, group in enumerate(groups):
        if index:
            print()
        print(f"{group.get('label') or group.get('key') or '(unfiled)'} "
              f"({len(group.get('sessions') or [])})")
        _print_session_rows(group.get("sessions") or [], json_out=False)


def _cmd_sessions(args) -> int:
    """`pedacito sessions [list|search|rename|pin|unpin|archive|unarchive]`.

    The unified rich session picker/manager over `SessionStore`, enriched with
    live daemon state when a daemon is reachable. `pdc agents` stays the
    daemon-only supervision command; `pdc sessions --json` keeps returning
    ``{"sessions": [...]}`` for backwards compatibility."""
    from .. import session_store
    from .. import daemon as daemon_mod

    action = str(getattr(args, "action", "list") or "list").lower()
    json_out = bool(getattr(args, "json", False))
    state_dir = getattr(args, "state_dir", None)
    scope = str(getattr(args, "scope", "repo") or "repo").lower()
    branch_filter = str(getattr(args, "branch", "") or "").strip()
    from_pr = str(getattr(args, "from_pr", "") or "").strip()
    include_archived = bool(getattr(args, "archived", False))
    pinned_only = bool(getattr(args, "pinned", False))
    limit = max(1, int(getattr(args, "limit", 20) or 20))
    search_query = str(getattr(args, "search_query", "") or "").strip()
    target = str(getattr(args, "target", "") or "").strip()
    value = str(getattr(args, "value", "") or "").strip()
    raw_rest = getattr(args, "rest", None) or []
    if isinstance(raw_rest, str):
        raw_rest = [raw_rest]
    rest = [str(item) for item in raw_rest if str(item).strip()]
    folder_filter = getattr(args, "folder", None)
    folder_filter = (None if folder_filter is None
                     else str(folder_filter).strip())
    tag_filter = str(getattr(args, "tag", "") or "").strip()
    model_filter = str(getattr(args, "model", "") or "").strip()
    group_by = str(getattr(args, "group_by", "") or "").strip().lower()

    if search_query:
        action = "search"
        target = search_query

    if action == "prune-worktrees":
        from .. import worktree
        root = _sessions_root(args)
        dry_run = bool(getattr(args, "dry_run", False))
        force = bool(getattr(args, "force", False))
        try:
            res = worktree.prune_orphaned_worktrees(
                root, dry_run=dry_run, force=force, state_dir=state_dir)
        except worktree.WorktreeError as exc:
            if json_out:
                print(json.dumps({"ok": False, "error": str(exc)}))
            else:
                print(f"sessions prune-worktrees: {exc}", file=sys.stderr)
            return 1
        if json_out:
            print(json.dumps({
                "ok": True,
                "dry_run": res.dry_run,
                "removed": list(res.removed),
                "skipped_active": list(res.skipped_active),
                "skipped_dirty": list(res.skipped_dirty),
                "skipped_unsafe": list(res.skipped_unsafe),
            }))
            return 0
        prefix = ("prune-worktrees (dry run)" if res.dry_run
                  else "prune-worktrees")
        print(f"{prefix}: removed {len(res.removed)} worktree(s), "
              f"skipped {len(res.skipped_active)} active, "
              f"{len(res.skipped_dirty)} dirty, "
              f"{len(res.skipped_unsafe)} unsafe")
        return 0

    if action == "worktree":
        from .. import worktree
        root = _sessions_root(args)
        sub = str(target).strip().lower()
        wt_name = str(value).strip()
        if not sub or not wt_name:
            print("usage: pedacito sessions worktree "
                  "<diff|merge|cherry-pick|delete> NAME", file=sys.stderr)
            return 2
        if sub == "diff":
            try:
                res = worktree.diff_worktree(root, wt_name)
            except worktree.WorktreeError as exc:
                res = {"ok": False, "name": wt_name, "detail": str(exc)}
            if json_out:
                print(json.dumps(res, default=str))
            elif res.get("ok"):
                print(f"worktree {res.get('name')} [{res.get('branch')}] "
                      f"vs {res.get('base_branch')}: "
                      f"{len(res.get('files_changed') or [])} file(s), "
                      f"{len(res.get('commits') or [])} commit(s)")
                if res.get("diff"):
                    print(res.get("diff"))
            else:
                print(f"worktree diff: {res.get('detail') or 'failed'}",
                      file=sys.stderr)
            return 0 if res.get("ok") else 1
        if sub in ("merge", "cherry-pick"):
            target_branch = str(getattr(args, "target_branch", "") or "").strip()
            delete_after = bool(getattr(args, "delete_after", False))
            allow_secrets = bool(getattr(args, "allow_secrets", False))
            res = worktree.merge_worktree(
                root, wt_name, strategy=sub, target_branch=target_branch,
                delete_after=delete_after, allow_secrets=allow_secrets)
            if json_out:
                print(json.dumps({
                    "ok": res.ok,
                    "strategy": res.strategy,
                    "worktree_name": res.worktree_name,
                    "branch": res.branch,
                    "target_branch": res.target_branch,
                    "commits_applied": res.commits_applied,
                    "deleted_worktree": res.deleted_worktree,
                    "conflict_files": list(res.conflict_files),
                    "detail": res.detail,
                }))
            elif res.ok:
                print(f"{res.strategy} {res.worktree_name}: applied "
                      f"{res.commits_applied} commit(s) into "
                      f"{res.target_branch}")
                if res.deleted_worktree:
                    print("worktree and branch deleted (--delete-after)")
            else:
                print(f"worktree {res.strategy}: {res.detail}", file=sys.stderr)
                if res.conflict_files:
                    print("conflicts: " + ", ".join(res.conflict_files),
                          file=sys.stderr)
            return 0 if res.ok else 1
        if sub == "delete":
            force = bool(getattr(args, "force", False))
            keep_branch = bool(getattr(args, "keep_branch", False))
            ok, detail = worktree.delete_worktree_safe(
                root, wt_name, force=force,
                delete_branch=not keep_branch)
            if json_out:
                print(json.dumps({"ok": ok, "name": wt_name,
                                  "detail": detail}))
            elif ok:
                print(detail)
            else:
                print(f"worktree delete: {detail}", file=sys.stderr)
            return 0 if ok else 1
        print(f"unknown worktree subcommand: {sub}", file=sys.stderr)
        return 2

    if action == "gc":
        root = _sessions_root(args)
        cfg = _light_config(args)

        def _days(flag: str, attr: str, default: int) -> int:
            raw = getattr(args, flag, None)
            if raw is None:
                raw = getattr(cfg, attr, default)
            try:
                return max(0, int(raw))
            except (TypeError, ValueError):
                return default

        archive_days = _days("archive_days", "session_auto_archive_days", 30)
        tool_days = _days("tool_days", "session_tool_output_gc_days", 14)
        scratch_days = _days("scratch_days", "scratch_max_age_days", 7)
        dry_run = bool(getattr(args, "dry_run", False))
        apply_flag = bool(getattr(args, "apply", False))
        if dry_run and apply_flag:
            if json_out:
                print(json.dumps({"ok": False,
                                  "error": "choose --dry-run or --apply"}))
            else:
                print("sessions gc: choose --dry-run or --apply",
                      file=sys.stderr)
            return 2
        try:
            with session_store.SessionStore(root, read_only=dry_run) as store:
                report = store.gc(
                    auto_archive_days=archive_days,
                    tool_output_gc_days=tool_days,
                    scratch_max_age_days=scratch_days,
                    dry_run=dry_run)
        except Exception as exc:
            if json_out:
                print(json.dumps({"ok": False, "error":
                                  f"{type(exc).__name__}: {exc}"}))
            else:
                print(f"sessions gc: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
            return 1
        hygiene_report: dict | None = None
        hygiene_fn = getattr(session_store, "hygiene_cleanup", None)
        if callable(hygiene_fn):
            try:
                hygiene_report = hygiene_fn(
                    root, dry_run=dry_run, scratch_max_age_days=scratch_days)
            except Exception as exc:  # never break the existing gc report
                hygiene_report = {
                    "dry_run": dry_run,
                    "error": f"{type(exc).__name__}: {exc}",
                }
        if json_out:
            payload = {
                "ok": True,
                "dry_run": report.dry_run,
                "sessions_archived": report.sessions_archived,
                "tool_turns_pruned": report.tool_turns_pruned,
                "tool_bytes_freed": report.tool_bytes_freed,
                "scratch_files_removed": report.scratch_files_removed,
                "scratch_bytes_freed": report.scratch_bytes_freed,
                "archived_session_ids": list(report.archived_session_ids),
                "preserved_summaries": report.preserved_summaries,
            }
            if hygiene_report is not None:
                payload["hygiene_cleanup"] = hygiene_report
            print(json.dumps(payload, default=str))
            return 0
        prefix = "sessions gc (dry run)" if report.dry_run else "sessions gc"
        print(f"{prefix}: archived {report.sessions_archived} session(s), "
              f"pruned {report.tool_turns_pruned} tool turn(s) "
              f"({report.tool_bytes_freed} bytes), removed "
              f"{report.scratch_files_removed} scratch log(s) "
              f"({report.scratch_bytes_freed} bytes), preserved "
              f"{report.preserved_summaries} summary turn(s)")
        if hygiene_report is not None:
            if hygiene_report.get("error"):
                print(f"hygiene: {hygiene_report['error']}")
            else:
                verb = "would remove" if dry_run else "removed"
                print(f"hygiene: {verb} "
                      f"{hygiene_report.get('worktrees_removed', 0)} "
                      f"worktree(s), kept "
                      f"{hygiene_report.get('worktrees_kept', 0)}, "
                      f"{verb} "
                      f"{hygiene_report.get('artifacts_removed', 0)} "
                      f"artifact(s) "
                      f"({hygiene_report.get('bytes_freed', 0)} bytes)")
        return 0

    if action == "folder":
        sub = target.lower() or "list"
        root = _sessions_root(args)
        if sub == "list":
            folders: list[dict] = []
            try:
                with session_store.SessionStore(root, read_only=True) as store:
                    counts_fn = getattr(store, "folder_counts", None)
                    list_fn = getattr(store, "list_folders", None)
                    if callable(counts_fn):
                        raw = counts_fn() or []
                        for item in raw:
                            if isinstance(item, dict):
                                folders.append({
                                    "name": str(item.get("name") or ""),
                                    "count": int(item.get("count", 0) or 0),
                                })
                            else:
                                folders.append(
                                    {"name": str(item), "count": 0})
                    elif callable(list_fn):
                        for name in list_fn() or []:
                            folders.append({"name": str(name), "count": 0})
            except Exception as exc:
                if json_out:
                    print(json.dumps({"ok": False, "error":
                                      f"{type(exc).__name__}: {exc}"}))
                else:
                    print(f"sessions folder list: {type(exc).__name__}: "
                          f"{exc}", file=sys.stderr)
                return 1
            names = [item["name"] for item in folders]
            if json_out:
                print(json.dumps({
                    "ok": True,
                    "folders": folders,
                    "names": names,
                    "folder_names": names,
                    "count": len(folders),
                }, default=str))
                return 0
            if not folders:
                print("no folders")
                return 0
            for item in folders:
                print(f"  {item['name']} ({item['count']})")
            return 0

        if sub in ("set", "clear"):
            sid = value
            folder_name = " ".join(rest).strip() if sub == "set" else ""
            if not sid or (sub == "set" and not folder_name):
                print(f"usage: pedacito sessions folder {sub} SESSION_ID"
                      + (" NAME" if sub == "set" else ""), file=sys.stderr)
                return 2
            for store_root in session_store.discover_stores(root, scope="all"):
                try:
                    with session_store.SessionStore(store_root) as store:
                        rec = store.get_session(sid)
                        if rec is None:
                            continue
                        fn = getattr(store, "set_folder", None)
                        if not callable(fn):
                            msg = ("folder support requires a v5 SessionStore")
                            if json_out:
                                print(json.dumps({"ok": False,
                                                  "error": msg}))
                            else:
                                print(f"sessions folder: {msg}",
                                      file=sys.stderr)
                            return 1
                        result = fn(sid, folder_name)
                        if result is False:
                            raise RuntimeError("folder update failed")
                        fresh = (result if hasattr(result, "session_id")
                                 else store.get_session(sid))
                        if fresh is None:
                            raise RuntimeError("session not found")
                        if json_out:
                            print(json.dumps({
                                "ok": True,
                                "action": sub,
                                "folder": folder_name,
                                "session": _session_dict(fresh, {}),
                            }, default=str))
                        else:
                            shown = (folder_name if sub == "set"
                                     else "(cleared)")
                            print(f"folder {sub} {sid}: {shown}")
                        return 0
                except Exception as exc:
                    if json_out:
                        print(json.dumps({"ok": False, "error":
                                          f"{type(exc).__name__}: {exc}"}))
                    else:
                        print(f"sessions folder {sub}: "
                              f"{type(exc).__name__}: {exc}",
                              file=sys.stderr)
                    return 1
            if json_out:
                print(json.dumps({"ok": False,
                                  "error": f"no such session {sid!r}"}))
            else:
                print(f"no such session: {sid!r}", file=sys.stderr)
            return 1

        if sub not in ("create", "rename", "delete"):
            print("usage: pedacito sessions folder "
                  "<set|clear|list|create|rename|delete> ...",
                  file=sys.stderr)
            return 2
        full_name = " ".join([p for p in [value, *rest] if p]).strip()
        old_name = value
        new_name = " ".join(rest).strip()
        if sub == "create" and not full_name:
            print("usage: pedacito sessions folder create NAME",
                  file=sys.stderr)
            return 2
        if sub == "rename" and (not old_name or not new_name):
            print("usage: pedacito sessions folder rename OLD NEW",
                  file=sys.stderr)
            return 2
        if sub == "delete" and not full_name:
            print("usage: pedacito sessions folder delete NAME",
                  file=sys.stderr)
            return 2
        try:
            with session_store.SessionStore(root) as store:
                fn_name = {"create": "create_folder", "rename": "rename_folder",
                           "delete": "delete_folder"}[sub]
                fn = getattr(store, fn_name, None)
                if not callable(fn):
                    msg = "folder support requires a v5 SessionStore"
                    if json_out:
                        print(json.dumps({"ok": False, "error": msg}))
                    else:
                        print(f"sessions folder {sub}: {msg}",
                              file=sys.stderr)
                    return 1
                if sub == "create":
                    result = fn(full_name)
                    shown = full_name
                elif sub == "rename":
                    result = fn(old_name, new_name)
                    shown = new_name
                else:
                    result = fn(full_name)
                    shown = full_name
                ok = result is not False
                counts_fn = getattr(store, "folder_counts", None)
                folders = counts_fn() if callable(counts_fn) else []
        except Exception as exc:
            if json_out:
                print(json.dumps({"ok": False, "error":
                                  f"{type(exc).__name__}: {exc}"}))
            else:
                print(f"sessions folder {sub}: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
            return 1
        if json_out:
            payload = {"ok": ok, "action": sub, "folder": shown,
                       "folders": folders or []}
            if sub == "rename":
                payload["old_name"] = old_name
                payload["new_name"] = new_name
            print(json.dumps(payload, default=str))
            return 0 if ok else 1
        if not ok:
            print(f"folder {sub} {shown}: failed", file=sys.stderr)
            return 1
        print(f"folder {sub}: {shown}")
        return 0

    if action == "tag":
        sub = target.lower()
        if sub == "remove":
            sub = "rm"
        root = _sessions_root(args)
        if sub == "list":
            sid = value
            if not sid:
                print("usage: pedacito sessions tag list SESSION_ID",
                      file=sys.stderr)
                return 2
            for store_root in session_store.discover_stores(
                    root, scope="all"):
                try:
                    with session_store.SessionStore(
                            store_root, read_only=True) as store:
                        rec = store.get_session(sid)
                        if rec is None:
                            continue
                        tags = _session_extra_fields(rec)["tags"]
                        if json_out:
                            print(json.dumps({
                                "ok": True,
                                "session_id": sid,
                                "tags": tags,
                                "session": _session_dict(rec, {}),
                            }, default=str))
                        else:
                            print(f"{sid}: "
                                  + (", ".join(tags)
                                     if tags else "(no tags)"))
                        return 0
                except Exception:
                    continue
            if json_out:
                print(json.dumps({"ok": False,
                                  "error": f"no such session {sid!r}"}))
            else:
                print(f"no such session: {sid!r}", file=sys.stderr)
            return 1
        if sub not in ("add", "rm", "set"):
            print("usage: pedacito sessions tag <add|rm|list> "
                  "SESSION_ID [TAG...]", file=sys.stderr)
            return 2
        sid = value
        tags = [str(t).strip() for t in rest if str(t).strip()]
        if not sid or not tags:
            print(f"usage: pedacito sessions tag {sub} SESSION_ID TAG...",
                  file=sys.stderr)
            return 2
        method = {"add": "add_tags", "rm": "remove_tags",
                  "set": "set_tags"}[sub]
        for store_root in session_store.discover_stores(root, scope="all"):
            try:
                with session_store.SessionStore(store_root) as store:
                    rec = store.get_session(sid)
                    if rec is None:
                        continue
                    fn = getattr(store, method, None)
                    if not callable(fn):
                        msg = "tag support requires a v5 SessionStore"
                        if json_out:
                            print(json.dumps({"ok": False, "error": msg}))
                        else:
                            print(f"sessions tag {sub}: {msg}",
                                  file=sys.stderr)
                        return 1
                    result = fn(sid, tags)
                    if result is False:
                        raise RuntimeError("tag update failed")
                    fresh = (result if hasattr(result, "session_id")
                             else store.get_session(sid))
                    if fresh is None:
                        raise RuntimeError("session not found")
                    current = _session_extra_fields(fresh)["tags"]
                    if json_out:
                        print(json.dumps({
                            "ok": True,
                            "action": sub,
                            "session_id": sid,
                            "tags": current,
                            "session": _session_dict(fresh, {}),
                        }, default=str))
                    else:
                        print(f"tag {sub} {sid}: "
                              + (", ".join(current)
                                 if current else "(no tags)"))
                    return 0
            except Exception as exc:
                if json_out:
                    print(json.dumps({"ok": False, "error":
                                      f"{type(exc).__name__}: {exc}"}))
                else:
                    print(f"sessions tag {sub}: {type(exc).__name__}: {exc}",
                          file=sys.stderr)
                return 1
        if json_out:
            print(json.dumps({"ok": False,
                              "error": f"no such session {sid!r}"}))
        else:
            print(f"no such session: {sid!r}", file=sys.stderr)
        return 1

    if action == "bulk":
        sub = target.lower()
        root = _sessions_root(args)
        ids = [str(item).strip()
               for item in (getattr(args, "ids", None) or [])
               if str(item).strip()]
        if sub not in ("archive", "unarchive", "delete", "pin", "unpin"):
            print("usage: pedacito sessions bulk "
                  "<archive|unarchive|delete|pin|unpin> --ids ID...",
                  file=sys.stderr)
            return 2
        if not ids:
            print("usage: pedacito sessions bulk "
                  f"{sub} --ids ID...", file=sys.stderr)
            return 2
        results: list = []
        affected = 0
        for store_root in session_store.discover_stores(root, scope="all"):
            try:
                with session_store.SessionStore(store_root) as store:
                    present = [sid for sid in ids
                               if store.get_session(sid) is not None]
                    if not present:
                        continue
                    fn = getattr(store, "bulk_action", None)
                    if not callable(fn):
                        msg = "bulk support requires a v5 SessionStore"
                        if json_out:
                            print(json.dumps({"ok": False, "error": msg}))
                        else:
                            print(f"sessions bulk {sub}: {msg}",
                                  file=sys.stderr)
                        return 1
                    res = fn(present, sub) or {}
                    results.append(res)
                    if isinstance(res, dict):
                        if sub == "delete":
                            count = res.get("deleted",
                                            res.get("count", 0))
                        else:
                            count = res.get("updated",
                                            res.get("count",
                                                    res.get("deleted", 0)))
                        affected += int(count or 0)
            except Exception as exc:
                if json_out:
                    print(json.dumps({"ok": False, "error":
                                      f"{type(exc).__name__}: {exc}"}))
                else:
                    print(f"sessions bulk {sub}: {type(exc).__name__}: {exc}",
                          file=sys.stderr)
                return 1
        if json_out:
            print(json.dumps({"ok": True, "action": sub,
                              "affected": affected, "results": results},
                             default=str))
        else:
            print(f"bulk {sub}: {affected} session(s)")
        return 0

    # Mutating actions operate on the session found in the discovered stores.
    if action in ("rename", "pin", "unpin", "archive", "unarchive"):
        if not target:
            extra = " NEW_TITLE" if action == "rename" else ""
            print(f"usage: pedacito sessions {action} SESSION_ID{extra}",
                  file=sys.stderr)
            return 2
        roots = session_store.discover_stores(
            _sessions_root(args), scope="all")
        for root in roots:
            try:
                with session_store.SessionStore(root) as store:
                    rec = store.get_session(target)
                    if rec is None:
                        continue
                    if action == "rename":
                        updated = store.rename_session(rec.session_id,
                                                       value or rec.title)
                    elif action == "pin":
                        updated = store.set_pinned(rec.session_id, True)
                    elif action == "unpin":
                        updated = store.set_pinned(rec.session_id, False)
                    elif action == "archive":
                        updated = store.set_archived(rec.session_id, True)
                    else:
                        updated = store.set_archived(rec.session_id, False)
                    if updated is None:
                        break
                    if json_out:
                        print(json.dumps(
                            {"ok": True, "session": _session_dict(updated, {})},
                            default=str))
                    else:
                        print(f"{action} {updated.session_id}: {updated.title}")
                    return 0
            except Exception as exc:
                print(f"sessions {action}: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
                return 1
        if json_out:
            print(json.dumps({"ok": False, "error": f"no such session "
                                                   f"{target!r}"}))
        else:
            print(f"no such session: {target!r}", file=sys.stderr)
        return 1

    checked_dir = daemon_mod.state_dir_path(state_dir)
    live = _live_daemon_sessions(state_dir)
    live_by_id = {str(s.get("session_id") or ""): s for s in live}
    roots = session_store.discover_stores(_sessions_root(args), scope=scope)

    if action == "search":
        if not target:
            print("usage: pedacito sessions search QUERY", file=sys.stderr)
            return 2
        hits: list[dict] = []
        seen: set[tuple] = set()
        for root in roots:
            try:
                with session_store.SessionStore(root, read_only=True) as store:
                    search_kwargs = dict(
                        limit=limit, include_archived=include_archived,
                        git_branch=branch_filter)
                    if folder_filter is not None:
                        search_kwargs["folder"] = folder_filter
                    if tag_filter:
                        search_kwargs["tag"] = tag_filter
                    if model_filter:
                        search_kwargs["model"] = model_filter
                    try:
                        raw_hits = store.search(target, **search_kwargs)
                    except TypeError:
                        raw_hits = store.search(
                            target, limit=limit,
                            include_archived=include_archived,
                            git_branch=branch_filter)
                    stats_map = _session_stats_map(
                        store, [getattr(h, "session_id", "") for h in raw_hits])
                    for h in raw_hits:
                        if not _matches_pr(h.pr_url, from_pr):
                            continue
                        extra = _session_extra_fields(h)
                        if folder_filter is not None \
                                and extra["folder_name"] != folder_filter:
                            continue
                        if tag_filter and tag_filter not in extra["tags"]:
                            continue
                        if model_filter:
                            hit_model = str(
                                getattr(h, "model", "")
                                or (stats_map.get(h.session_id) or {})
                                .get("model") or "")
                            if hit_model != model_filter:
                                continue
                        key = (h.session_id, h.turn_id, h.role)
                        if key in seen:
                            continue
                        seen.add(key)
                        live_hit = live_by_id.get(h.session_id)
                        stats = stats_map.get(h.session_id) or {}
                        row = {
                            "session_id": h.session_id,
                            "title": h.title,
                            "mode": h.mode,
                            "project_root": h.project_root,
                            "git_branch": h.git_branch,
                            "pr_url": h.pr_url,
                            "pinned": h.pinned,
                            "archived": h.archived,
                            "updated_at": h.updated_at,
                            "turn_id": h.turn_id,
                            "role": h.role,
                            "snippet": h.snippet,
                            "rank": h.rank,
                            "state": (live_hit or {}).get("state") or "",
                            "folder": extra["folder"],
                            "folder_name": extra["folder_name"],
                            "tags": extra["tags"],
                            "parent_session_id": extra["parent_session_id"],
                            "worktree_path": extra["worktree_path"],
                            "worktree_status": extra["worktree_status"],
                            "status_badge": extra["status_badge"],
                            "model": str(getattr(h, "model", "")
                                         or stats.get("model") or ""),
                            "turn_count": int(stats.get("turn_count") or 0),
                        }
                        hits.append(row)
            except Exception:
                continue
        hits.sort(key=lambda d: (d.get("pinned", False),
                                 d.get("updated_at") or 0.0), reverse=True)
        if json_out:
            print(json.dumps({"sessions": hits}, default=str))
        else:
            for h in hits:
                print(f"{h['session_id']}  [{h['role']}]  {h['snippet']}")
        return 0

    # list
    rows: list[dict] = []
    seen_ids: set[str] = set()
    extra_filters = (folder_filter is not None or bool(tag_filter)
                     or bool(model_filter))
    for root in roots:
        try:
            with session_store.SessionStore(root, read_only=True) as store:
                list_kwargs = dict(
                    limit=limit, include_archived=include_archived,
                    pinned_only=pinned_only, git_branch=branch_filter)
                if folder_filter is not None:
                    list_kwargs["folder"] = folder_filter
                if tag_filter:
                    list_kwargs["tag"] = tag_filter
                if model_filter:
                    list_kwargs["model"] = model_filter
                fallback = False
                try:
                    records = store.list_sessions(**list_kwargs)
                except TypeError:
                    fallback = True
                    records = store.list_sessions(
                        limit=max(limit, 1000) if extra_filters else limit,
                        include_archived=include_archived,
                        pinned_only=pinned_only, git_branch=branch_filter)
                stats_map = _session_stats_map(
                    store, [getattr(r, "session_id", "") for r in records])
                for rec in records:
                    if not _matches_pr(rec.pr_url, from_pr):
                        continue
                    extra = _session_extra_fields(rec)
                    if folder_filter is not None \
                            and extra["folder_name"] != folder_filter:
                        continue
                    if tag_filter and tag_filter not in extra["tags"]:
                        continue
                    if model_filter:
                        stats = stats_map.get(rec.session_id) or {}
                        rec_model = str(getattr(rec, "model", "")
                                        or stats.get("model") or "")
                        if rec_model:
                            if rec_model != model_filter:
                                continue
                        elif fallback:
                            continue
                    if rec.session_id in seen_ids:
                        continue
                    seen_ids.add(rec.session_id)
                    rows.append(_session_dict(
                        rec, live_by_id.get(rec.session_id),
                        stats_map.get(rec.session_id)))
        except Exception:
            continue
    for ws in live:
        sid = str(ws.get("session_id") or "")
        if sid and sid not in seen_ids:
            if folder_filter is not None and folder_filter != "":
                continue
            if tag_filter or model_filter:
                continue
            seen_ids.add(sid)
            rows.append(_live_only_dict(ws))
    rows.sort(key=lambda r: (bool(r.get("pinned")), r.get("updated_at") or 0.0),
              reverse=True)
    rows = rows[:limit]
    groups = _group_session_rows(rows, group_by) if group_by else None

    if json_out:
        out_obj: dict = {"sessions": rows}
        if groups is not None:
            out_obj["groups"] = groups
            out_obj["group_by"] = group_by
        if state_dir:
            out_obj["state_dir"] = str(checked_dir)
        print(json.dumps(out_obj, default=str))
        return 0

    if daemon_mod.read_daemon_info(state_dir) is None:
        print(f"daemon not running (state dir: {checked_dir})")
    if groups is not None:
        _print_grouped_session_rows(groups)
    else:
        for r in rows:
            _print_session_rows([r], json_out=False)
    return 0


def _channels_warning(cfg, names) -> str:
    """BUG-5109: the one-line reason a `--channels` selection is inactive."""
    from .. import channels as channels_mod
    return channels_mod.selection_warning(cfg, names)


def _channels_for(args, cfg) -> list:
    """Resolve ``--channels`` to the configured relay-channel entries it selects.

    Returns the full `permission_relay_channels` list when the flag is absent,
    or the subset matched by the given names/kinds otherwise. The flag can only
    narrow to channels already present in the trust-gated config."""
    from .. import channels as channels_mod
    names = getattr(args, "channels", None)
    if not names:
        return list(getattr(cfg, "permission_relay_channels", None) or [])
    return channels_mod.select_channels(cfg, names)


def _submit_background(args, cfg) -> int:
    """`ask`/`auto`/`new --background`: submit the task to the loopback daemon
    (worktree-isolated by default), printing the session id immediately."""
    from .. import daemon as daemon_mod
    from .. import sandbox
    from .. import worktree

    json_out = bool(getattr(args, "json", False))
    relay_channels = _channels_for(args, cfg)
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
        from .. import instance_paths as _instance_paths
        kwargs: dict = {"shell": False, "stdin": subprocess.DEVNULL,
                        "stdout": subprocess.DEVNULL,
                        "stderr": subprocess.DEVNULL,
                        "env": _instance_paths.apply_identity_env(os.environ)}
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
         "background": True, "client_id": "cli",
         "channels": relay_channels})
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
    """`pedacito serve`: background dev-server launcher OR secure remote
    workspace. Dispatch to remote mode when a remote flag is present (or no
    positional command is given); otherwise keep the dev-server launcher 100%
    backwards-compatible."""
    command = [c for c in (getattr(args, "command", None) or []) if c != "--"]
    remote_flags = (
        getattr(args, "host", None) is not None
        or getattr(args, "port", None) is not None
        or bool(getattr(args, "allow_remote", False))
        or getattr(args, "tls_cert", None)
        or bool(getattr(args, "tls_self_signed", False)))
    if remote_flags or not command:
        from .. import remote_server
        cfg = _light_config(args)
        root = _root(args)
        # WP-8106: `remote_allow` is a live runtime default -- a persistent
        # `--allow-remote` from the (trust-gated) config. The TLS / insecure-
        # LAN gate in remote_server.validate_bind still applies unchanged.
        allow_remote = bool(getattr(args, "allow_remote", False)) \
            or bool(getattr(cfg, "remote_allow", False))
        kwargs = dict(
            host=getattr(args, "host", None) or "127.0.0.1",
            port=int(getattr(args, "port", None) or 0),
            allow_remote=allow_remote,
            tls_cert=getattr(args, "tls_cert", None),
            tls_key=getattr(args, "tls_key", None),
            tls_self_signed=bool(getattr(args, "tls_self_signed", False)),
            insecure_lan_http=bool(getattr(args, "insecure_lan_http", False)),
            remote_write=bool(getattr(args, "remote_write", False)),
            token_ttl_s=int(getattr(cfg, "remote_token_ttl_s", 3600) or 3600),
            read_only=bool(getattr(cfg, "remote_read_only", True)),
            root=str(root) if root is not None else None,
            profile=getattr(args, "profile", None) or None)
        if getattr(args, "qr_out", None):
            kwargs["qr_out"] = getattr(args, "qr_out")
        if getattr(args, "lang", None):
            kwargs["lang"] = getattr(args, "lang")
        try:
            return remote_server.run_remote(**kwargs)
        except OSError as e:
            # R9 §5.1: an unassignable bind address (e.g. an unreachable
            # non-loopback IP) must print a clean one-line error and exit 2,
            # never an unhandled traceback. Any LAN warning already printed
            # by run_remote/validate_bind stays intact.
            print(f"serve error: {e}", file=sys.stderr)
            return 2
    from .. import processes
    root = _root(args)
    cfg = _light_config(args)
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


def _cmd_connect(args) -> int:
    """`pedacito connect user@host:/project`: open an SSH tunnel to a remote
    workspace and (by default) the local browser at the tunneled port."""
    from .. import remote_connect
    return remote_connect.connect(
        getattr(args, "target", ""),
        port=getattr(args, "port", None),
        local_port=getattr(args, "local_port", None),
        browser=not bool(getattr(args, "no_browser", False)),
        dry_run=bool(getattr(args, "dry_run", False)))


def _cmd_remote(args) -> int:
    """`pedacito remote pair|devices|revoke`: manage a running remote
    workspace through its loopback-local management endpoints."""
    from .. import remote_connect
    action = str(getattr(args, "action", "pair") or "pair").strip().lower()
    base_url = (str(getattr(args, "url", None) or "").strip()
                or remote_connect.default_remote_url())
    json_out = bool(getattr(args, "json", False))

    def _emit(payload: dict, human: str) -> None:
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, indent=2,
                             default=str))
        else:
            print(human)

    try:
        if action == "pair":
            status, payload = remote_connect.remote_request(
                base_url, "POST", "/api/remote/pair-code",
                {"name": str(getattr(args, "name", "") or "")}
                if getattr(args, "name", "") else {})
            if status != 200 or not payload.get("ok"):
                detail = payload.get("detail") or f"HTTP {status}"
                print(f"remote pair failed: {detail}", file=sys.stderr)
                return 1
            qr_path_text = str(getattr(args, "qr_out", None) or "").strip()
            saved_path = ""
            if qr_path_text:
                try:
                    qr_path = Path(qr_path_text).expanduser()
                    qr_path.parent.mkdir(parents=True, exist_ok=True)
                    qr_path.write_text(payload.get("qr_svg") or "",
                                       encoding="utf-8")
                    saved_path = str(qr_path)
                except OSError as exc:
                    print(f"remote pair: could not write QR SVG to "
                          f"{qr_path_text}: {exc}", file=sys.stderr)
                    return 2
            lines = []
            lines.append(f"pairing code: {payload.get('code', '')}   "
                         f"(valid {payload.get('expires_in', 300)}s, "
                         "single use)")
            for entry in payload.get("addresses") or []:
                hostname = str(entry.get("hostname") or "")
                extra = f"  ({hostname})" \
                    if hostname and hostname != entry.get("address") else ""
                lines.append(f"  [{entry.get('kind', 'lan')}] "
                             f"{entry.get('url', '')}{extra}")
            lines.append(f"address: {payload.get('primary_url', '')}")
            lines.append("read-only: "
                         + ("yes" if payload.get("read_only", True) else "no"))
            guidance = (payload.get("tls") or {}).get("guidance") or ""
            if guidance:
                lines.append(f"TLS: {guidance}")
            if saved_path:
                lines.append(f"QR SVG saved: {saved_path}")
            _emit(payload, "\n".join(lines))
            return 0
        if action == "devices":
            status, payload = remote_connect.remote_request(
                base_url, "GET", "/api/remote/devices")
            if status != 200 or not payload.get("ok"):
                detail = payload.get("detail") or f"HTTP {status}"
                print(f"remote devices failed: {detail}", file=sys.stderr)
                return 1
            devices = payload.get("devices") or []
            if not devices:
                human = "No paired devices."
            else:
                lines = [f"Paired devices ({payload.get('active_count', 0)} "
                         "active):"]
                for dev in devices:
                    state = ("active" if dev.get("active")
                             else ("revoked" if dev.get("revoked")
                                   else "expired"))
                    ro = "read-only" if dev.get("read_only") else "read-write"
                    preset = str(dev.get("preset")
                                 or ("view_only" if dev.get("read_only", True)
                                     else "pause_approve"))
                    label = str(dev.get("preset_label") or "")
                    preset_txt = f"{preset} ({label})" if label else preset
                    grant_id = str(dev.get("grant_id") or "")
                    grant_exp = dev.get("grant_expires_at",
                                        dev.get("expires_at", 0))
                    caps = ",".join(str(c)
                                    for c in (dev.get("capabilities") or []))
                    lines.append(
                        f"  - {dev.get('id', '')}  {dev.get('name', '')}  "
                        f"[{state}, {ro}]  preset={preset_txt}"
                        f"  grant_id={grant_id or '-'}"
                        f"  grant_expires_at={grant_exp}"
                        f"  capabilities={caps or 'none'}"
                        f"  last_seen={dev.get('last_seen', 0)}"
                        f"  expires_at={dev.get('expires_at', 0)}")
                human = "\n".join(lines)
            _emit(payload, human)
            return 0
        if action == "grant":
            from .. import remote_server
            device_id = str(getattr(args, "device_id", None) or "").strip()
            raw_preset = getattr(args, "preset", None)
            preset = remote_server.normalize_grant_preset(raw_preset)
            if not device_id or not preset:
                print("remote grant needs DEVICE_ID and PRESET "
                      "(view_only, pause_approve, followup_approve)",
                      file=sys.stderr)
                return 2
            body: dict = {"device_id": device_id, "preset": preset}
            caps: list[str] = []
            for item in (getattr(args, "capability", None) or []):
                for part in str(item or "").split(","):
                    cap = part.strip()
                    if cap:
                        caps.append(cap)
            if caps:
                body["capabilities"] = caps
            project = str(getattr(args, "project", "") or "").strip()
            if project:
                body["project_id"] = project
            session = str(getattr(args, "session", "") or "").strip()
            if session:
                body["session_id"] = session
            ttl_s = getattr(args, "ttl_s", None)
            if ttl_s is not None:
                body["ttl_s"] = (int(ttl_s) if float(ttl_s).is_integer()
                                 else float(ttl_s))
            status, payload = remote_connect.remote_request(
                base_url, "POST", "/api/remote/grant-device", body)
            if status != 200 or not payload.get("ok"):
                detail = payload.get("detail") or f"HTTP {status}"
                print(f"remote grant failed: {detail}", file=sys.stderr)
                return 1
            device_out = payload.get("device") if isinstance(
                payload.get("device"), dict) else {}
            out_device_id = str(device_out.get("id")
                                or payload.get("device_id") or device_id)
            out_preset = str(payload.get("preset") or preset)
            out_label = str(payload.get("preset_label") or "")
            out_caps = payload.get("capabilities")
            if not isinstance(out_caps, list):
                out_caps = device_out.get("capabilities") or []
            out_exp = (payload.get("grant_expires_at")
                       or device_out.get("grant_expires_at") or 0)
            lines = [
                f"device: {out_device_id}",
                f"preset: {out_preset}"
                + (f" ({out_label})" if out_label else ""),
                f"capabilities: {', '.join(str(c) for c in out_caps) or 'none'}",
                f"expires_at: {out_exp}",
            ]
            if payload.get("grant_id"):
                lines.insert(2, f"grant_id: {payload.get('grant_id')}")
            if payload.get("project_id"):
                lines.append(f"project_id: {payload.get('project_id')}")
            if payload.get("session_id"):
                lines.append(f"session_id: {payload.get('session_id')}")
            _emit(payload, "\n".join(lines))
            return 0
        if action == "revoke":
            if bool(getattr(args, "all", False)):
                status, listing = remote_connect.remote_request(
                    base_url, "GET", "/api/remote/devices")
                if status != 200 or not listing.get("ok"):
                    detail = listing.get("detail") or f"HTTP {status}"
                    print(f"remote revoke failed: {detail}", file=sys.stderr)
                    return 1
                active = [dev for dev in (listing.get("devices") or [])
                          if dev.get("active")]
                revoked_ids: list[str] = []
                failed: list[str] = []
                for dev in active:
                    did = str(dev.get("id") or "")
                    if not did:
                        continue
                    st, res = remote_connect.remote_request(
                        base_url, "POST", "/api/remote/revoke-device",
                        {"device_id": did})
                    if st == 200 and res.get("ok"):
                        revoked_ids.append(did)
                    else:
                        failed.append(did)
                payload = {"ok": not failed, "revoked": revoked_ids,
                           "failed": failed}
                human = (f"Revoked {len(revoked_ids)} active device(s)."
                         if revoked_ids else "No active devices to revoke.")
                if failed:
                    human += f" Failed: {', '.join(failed)}"
                _emit(payload, human)
                return 0 if not failed else 1
            device_id = str(getattr(args, "device_id", None) or "").strip()
            if not device_id:
                print("remote revoke needs DEVICE_ID or --all", file=sys.stderr)
                return 2
            status, payload = remote_connect.remote_request(
                base_url, "POST", "/api/remote/revoke-device",
                {"device_id": device_id})
            if status != 200 or not payload.get("ok"):
                detail = payload.get("detail") or f"HTTP {status}"
                print(f"remote revoke failed: {detail}", file=sys.stderr)
                return 1
            _emit(payload, f"Revoked device {device_id}.")
            return 0
        print(f"unknown remote action: {action}", file=sys.stderr)
        return 2
    except remote_connect.ConnectError as exc:
        print(f"remote: {exc}", file=sys.stderr)
        return 2


def _cmd_security(args) -> int:
    """`pedacito security scan|diff|export|remediate`: defensive security."""
    import ipaddress
    import json

    from .. import security_lan, security_mode

    action = str(getattr(args, "security_action", "") or "scan").strip()
    json_out = bool(getattr(args, "json", False))

    def _emit_json(payload) -> None:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))

    def _collect_targets() -> list[str]:
        raw_targets: list[str] = []
        for attr in ("targets", "targets_opt", "cidr"):
            values = getattr(args, attr, None) or []
            if isinstance(values, str):
                values = [values]
            for value in values:
                if isinstance(value, str):
                    raw_targets.extend(
                        part.strip() for part in value.split(",")
                        if part.strip())
                elif value is not None:
                    raw_targets.append(str(value))
        deduped: list[str] = []
        for target in raw_targets:
            if target not in deduped:
                deduped.append(target)
        return deduped

    def _is_loopback_target(target: str) -> bool:
        low = str(target or "").strip().lower().rstrip(".")
        if low == "localhost":
            return True
        if "/" in low:
            try:
                net = ipaddress.ip_network(low, strict=False)
                loop4 = ipaddress.ip_network("127.0.0.0/8")
                loop6 = ipaddress.ip_network("::1/128")
                if net.version == 4:
                    return net.subnet_of(loop4)
                return net.subnet_of(loop6)
            except ValueError:
                return False
        try:
            ip = ipaddress.ip_address(low.strip("[]"))
            mapped = getattr(ip, "ipv4_mapped", None)
            if mapped is not None:
                return mapped.is_loopback
            return ip.is_loopback
        except ValueError:
            return False

    def _load_json_report(path: str):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as exc:
            return None, f"could not read report {path!r}: {exc}"
        if not isinstance(data, dict):
            return None, f"report {path!r} must be a JSON object"
        return data, ""

    def _load_report(*, allow_latest: bool = True):
        input_path = getattr(args, "input", None)
        if input_path:
            data, err = _load_json_report(str(input_path))
            if err:
                return None, err
            return data, ""
        baseline_path = getattr(args, "baseline", None)
        if baseline_path:
            data = security_lan.load_baseline(baseline_path)
            if data is None:
                return None, f"baseline not found or invalid: {baseline_path}"
            return data, ""
        if allow_latest:
            latest = security_lan.latest_report()
            if isinstance(latest, dict):
                return latest, ""
        data = security_lan.load_baseline()
        if data is not None:
            return data, ""
        return None, "no scan report available; run `pdc security scan` first"

    if action == "scan":
        targets = _collect_targets()
        confirm_scope = bool(getattr(args, "confirm_scope", False))
        offline = bool(getattr(args, "offline", False))
        local_flag = bool(getattr(args, "local", False))
        lan_flag = bool(getattr(args, "lan", False))
        save_flag = bool(getattr(args, "save_baseline", False))
        baseline_path = getattr(args, "baseline", None)
        all_loopback = bool(targets) and all(
            _is_loopback_target(t) for t in targets)
        use_lan = bool(targets) and not local_flag and (
            lan_flag or save_flag or baseline_path is not None or all_loopback)

        if use_lan:
            report = security_lan.scan_lan(
                targets, confirm_scope=confirm_scope, offline=offline)
            saved_path = ""
            if (report.get("ok") and not report.get("refused")
                    and (save_flag or baseline_path is not None)):
                try:
                    saved_path = security_lan.save_baseline(
                        report, baseline_path)
                    report["baseline_path"] = saved_path
                    report["baseline_saved"] = True
                except OSError as exc:
                    if json_out:
                        _emit_json(report)
                    else:
                        print(f"ERROR: could not save baseline: {exc}",
                              file=sys.stderr)
                    return 1
            if json_out:
                _emit_json(report)
            else:
                if not report.get("ok") and report.get("error"):
                    print(f"ERROR: {report.get('error')}", file=sys.stderr)
                print(security_lan.render_lan_text_report(report))
                if saved_path:
                    print(f"Baseline saved: {saved_path}")
            if report.get("refused"):
                return 2
            return 0 if report.get("ok") else 1

        # Preserve the existing local host scan path (zero network).
        if targets:
            try:
                security_mode.validate_scope(
                    targets, confirm_scope=confirm_scope)
            except security_mode.SecurityScopeError as exc:
                if json_out:
                    report = security_mode.run_local_security_scan(
                        targets=targets, confirm_scope=confirm_scope,
                        offline=offline)
                    _emit_json(report)
                else:
                    print(f"Refused: {exc}")
                return 2
        report = security_mode.run_local_security_scan(
            targets=targets or None,
            confirm_scope=confirm_scope,
            offline=offline,
            root=getattr(args, "root", None),
        )
        if json_out:
            _emit_json(report)
        else:
            if not report.get("ok") and report.get("error"):
                print(f"ERROR: {report.get('error')}", file=sys.stderr)
            print(security_mode.render_text_report(report))
        if report.get("refused"):
            return 2
        return 0 if report.get("ok") else 1

    if action == "diff":
        baseline_path = getattr(args, "baseline", None)
        old = security_lan.load_baseline(baseline_path)
        if baseline_path and old is None:
            if json_out:
                _emit_json({
                    "ok": False,
                    "error": f"baseline not found or invalid: {baseline_path}",
                })
            else:
                print(f"ERROR: baseline not found or invalid: {baseline_path}",
                      file=sys.stderr)
            return 1
        input_path = getattr(args, "input", None)
        targets = _collect_targets()
        new_report = None
        if input_path:
            new_report, err = _load_json_report(str(input_path))
            if err:
                if json_out:
                    _emit_json({"ok": False, "error": err})
                else:
                    print(f"ERROR: {err}", file=sys.stderr)
                return 1
        else:
            new_report = security_lan.latest_report()
            if new_report is None and targets:
                new_report = security_lan.scan_lan(
                    targets,
                    confirm_scope=bool(getattr(args, "confirm_scope", False)),
                    offline=bool(getattr(args, "offline", False)))
            elif new_report is None and isinstance(old, dict):
                scope = old.get("scope") or []
                if isinstance(scope, list) and scope:
                    new_report = security_lan.scan_lan(
                        scope,
                        confirm_scope=bool(
                            getattr(args, "confirm_scope", False)),
                        offline=bool(getattr(args, "offline", False)))
        if new_report is None:
            err = "no new scan report available for diff; run scan first"
            if json_out:
                _emit_json({"ok": False, "error": err})
            else:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        diff = security_lan.compute_diff(old or {}, new_report)
        if json_out:
            _emit_json(diff)
        else:
            print(security_lan.render_baseline_diff_text(diff))
        return 0

    if action == "export":
        consent = bool(getattr(args, "consent", False))
        report, err = _load_report(allow_latest=consent)
        if report is None:
            if not consent:
                result = security_lan.export_report(
                    {}, redacted=True, consent=False)
            else:
                if json_out:
                    _emit_json({"ok": False, "refused": False,
                                "written": False, "error": err})
                else:
                    print(f"ERROR: {err}", file=sys.stderr)
                return 1
        else:
            result = security_lan.export_report(
                report,
                redacted=True,
                consent=consent,
                out_path=getattr(args, "out", None),
                format=str(getattr(args, "format", "json") or "json"),
            )
        if json_out:
            _emit_json(result)
        else:
            if result.get("refused") or not result.get("ok"):
                print(f"Refused: {result.get('error') or 'export refused'}",
                      file=sys.stderr)
            elif result.get("written"):
                print(f"Wrote redacted export: {result.get('path')}")
            else:
                print(result.get("content", ""))
        if result.get("refused"):
            return 2
        return 0 if result.get("ok") else 1

    if action == "remediate":
        report, err = _load_report()
        if report is None:
            if json_out:
                _emit_json({"ok": False, "refused": False,
                            "error": err, "actions": []})
            else:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        plan = security_lan.build_remediation_plan(report)
        consent = bool(getattr(args, "consent", False))
        action_ids = getattr(args, "action_ids", None) or None
        if consent:
            result = security_lan.apply_remediation(
                plan, consent=True, executor=None, action_ids=action_ids)
            out = {
                **result,
                "actions": plan,
                "preview_only": True,
                "applied": [],
                "mutated": False,
            }
        else:
            out = {
                "ok": True,
                "refused": False,
                "preview_only": True,
                "applied": [],
                "mutated": False,
                "actions": plan,
                "network_calls": 0,
            }
        if json_out:
            _emit_json(out)
        else:
            print("Remediation preview (no changes applied):")
            if not plan:
                print("  no actions")
            for item in plan:
                print(
                    f"  [{item.get('severity')}] {item.get('title')} "
                    f"(id={item.get('id')})")
                print(
                    f"    {item.get('command_preview')} — requires explicit "
                    "consent; not applied")
        return 0

    print(f"unknown security action: {action}", file=sys.stderr)
    return 2


def _cmd_procs(args) -> int:
    """`pedacito procs`: list, show logs from, or stop background servers."""
    from .. import processes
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



__all__ = ['_cmd_instance', '_cmd_worktree', '_workflow_root', '_workflow_spec', '_print_workflow_run', '_cmd_workflow', '_cmd_project', '_cmd_security', '_workspace_root', '_workspace_roots_to_dicts', '_cmd_workspace', '_gitops_client', '_confirm_git_action', '_cmd_commit', '_cmd_pr', '_cmd_issue', '_cmd_review', '_cmd_fix_ci', '_cmd_pr_watch', '_cmd_daemon', '_cmd_schedule', '_cmd_watch', '_session_summary', '_cmd_agents', '_cmd_sessions', '_submit_background', '_cmd_serve', '_cmd_connect', '_cmd_remote', '_cmd_procs']

_common.forward_handlers(globals(), __all__)
