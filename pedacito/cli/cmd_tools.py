# ruff: noqa: F405, F821
"""Cmd Tools CLI implementation."""

from __future__ import annotations

from . import common as _common  # noqa: F401
from .common import *  # noqa: F401, F403
globals().update({key: value for key, value in vars(_common).items()
                  if not (key.startswith("__") and key.endswith("__"))})

def _cmd_autopsy(args) -> int:
    """`pedacito autopsy --last`: classify the last run from its typed events
    (read-only, no model call, no network call)."""
    from .. import autopsy as autopsy_mod

    root = _root(args)
    run_id = str(getattr(args, "run", None) or "last")
    result = autopsy_mod.autopsy(root, run_id)
    record = autopsy_mod.build_diagnostic_record(
        root, run_id, None, timeline_limit=40)
    if getattr(args, "json", False):
        print(json.dumps(record, ensure_ascii=False, indent=2, default=str))
        return 0
    print(i18n.t("cli.autopsy.header", run=run_id))
    print(i18n.t("cli.autopsy.category",
                 category=i18n.t(f"autopsy.category.{result.category}")))
    print("failure class: " + str(record.get("failure_class", "unknown")))
    for item in result.evidence:
        print("  " + autopsy_mod.render_evidence(item))
    if result.incomplete:
        print(i18n.t("cli.autopsy.incomplete"))
    print(i18n.t("cli.autopsy.next"))
    for code in result.next_steps:
        print("  - " + i18n.t(f"autopsy.next.{code}"))
    facts = record.get("observed_facts") or []
    if facts:
        print("observed:")
        for fact in facts[:8]:
            print("  - " + str(fact))
    next_check = record.get("next_read_only_check")
    if next_check:
        print("next read-only check: " + str(next_check))
    return 0


def _cmd_debug_report(args) -> int:
    """`pedacito debug-report`: a local, redacted, manually shared report.

    Local-only by default: 0 model calls and 0 network calls. `--no-model` is
    kept as a deprecated alias for `--local-only`. Hosted model assistance
    requires an explicit preview + one-use consent token + finite max-cost cap.
    `--out` is contained for relative paths and always passes the
    sensitive-write gate before an atomic write. Every report text (including
    a user-edited file via `--recheck-file`) passes `recheck_redaction` before
    print/save/export.
    """
    from .. import autopsy as autopsy_mod
    from .. import fileio, security

    root = _root(args)
    run_id = str(getattr(args, "run", None) or "last")
    try:
        cfg = _light_config(args)
    except ConfigError:
        cfg = None
    as_json = bool(getattr(args, "json", False))
    recheck_file = (getattr(args, "recheck_file", None)
                    or getattr(args, "recheck_edited", None))

    if recheck_file:
        raw = Path(str(recheck_file)).expanduser()
        try:
            if raw.is_absolute():
                source = raw.resolve()
            else:
                source = security.resolve_safe_path(root, raw)
            text = fileio.read_text(source)
        except (security.SecurityError, OSError, ValueError) as exc:
            print(i18n.t("cli.debug_report.refused", error=str(exc)),
                  file=sys.stderr)
            return 2
        recheck = autopsy_mod.recheck_redaction(text, root=root)
        if recheck.get("changed"):
            print("debug-report: redaction recheck scrubbed newly introduced "
                  "secret/private path material before export",
                  file=sys.stderr)
        cleaned = str(recheck.get("text") or "")
        out = getattr(args, "out", None)
        if out:
            wanted_suffix = ".json" if as_json else ".md"
            raw_out = Path(str(out)).expanduser()
            try:
                if raw_out.is_absolute():
                    target = raw_out.resolve()
                else:
                    target = security.resolve_safe_path(root, raw_out)
            except (security.SecurityError, OSError, ValueError) as exc:
                print(i18n.t("cli.debug_report.refused", error=str(exc)),
                      file=sys.stderr)
                return 2
            if target.suffix.lower() != wanted_suffix:
                print(i18n.t("cli.debug_report.bad_suffix",
                             suffix=wanted_suffix, path=str(target)),
                      file=sys.stderr)
                return 2
            try:
                root_resolved = Path(root).resolve()
                rel = (target.relative_to(root_resolved).as_posix()
                       if target.is_relative_to(root_resolved)
                       else str(target))
            except (OSError, ValueError):
                rel = str(target)
            allowed, message = security.check_sensitive_write(
                root, rel, action="write")
            if not allowed:
                print(message, file=sys.stderr)
                return 2
            if target.is_dir():
                print(i18n.t("cli.debug_report.out_is_dir",
                             path=str(target)), file=sys.stderr)
                return 2
            try:
                fileio.write(target, cleaned, fileio.TextStyle())
            except OSError as exc:
                print(i18n.t("cli.debug_report.write_error",
                             path=str(target), error=str(exc)),
                      file=sys.stderr)
                return 1
            print(i18n.t("cli.debug_report.written", path=str(target)),
                  file=sys.stderr)
        else:
            print(cleaned, end="")
        return 0

    if getattr(args, "hosted_preview", False):
        record = autopsy_mod.build_diagnostic_record(
            root, run_id, cfg, include_doctor=cfg is not None)
        preview = autopsy_mod.preview_hosted_assist(
            record, root=root, max_cost=getattr(args, "max_cost", None))
        print(json.dumps(preview, ensure_ascii=False, indent=2, default=str))
        return 0
    consent_token = getattr(args, "hosted_consent", None)
    if consent_token:
        if isinstance(consent_token, bool):
            consent_token = ""
        record = autopsy_mod.build_diagnostic_record(
            root, run_id, cfg, include_doctor=cfg is not None)
        result = autopsy_mod.run_hosted_assist(
            record, consent=True, preview_token=consent_token,
            max_cost=getattr(args, "max_cost", None), root=root, cfg=cfg)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0 if result.get("ok") else 2

    use_model = False
    if getattr(args, "use_model", False) and not getattr(args, "local_only",
                                                         False) \
            and not getattr(args, "no_model", False) \
            and consent_token:
        use_model = True
    report = autopsy_mod.generate_debug_report(
        root, cfg, run_id=run_id, use_model=use_model,
        hosted_consent=bool(consent_token), preview_token=consent_token,
        max_cost=getattr(args, "max_cost", None))
    out = getattr(args, "out", None)
    if out:
        wanted_suffix = ".json" if as_json else ".md"
        raw = Path(str(out)).expanduser()
        try:
            if raw.is_absolute():
                target = raw.resolve()
            else:
                target = security.resolve_safe_path(root, raw)
        except (security.SecurityError, OSError, ValueError) as exc:
            print(i18n.t("cli.debug_report.refused", error=str(exc)),
                  file=sys.stderr)
            return 2
        if target.suffix.lower() != wanted_suffix:
            print(i18n.t("cli.debug_report.bad_suffix",
                         suffix=wanted_suffix, path=str(target)),
                  file=sys.stderr)
            return 2
        try:
            root_resolved = Path(root).resolve()
            rel = (target.relative_to(root_resolved).as_posix()
                   if target.is_relative_to(root_resolved) else str(target))
        except (OSError, ValueError):
            rel = str(target)
        allowed, message = security.check_sensitive_write(
            root, rel, action="write")
        if not allowed:
            print(message, file=sys.stderr)
            return 2
        if target.is_dir():
            print(i18n.t("cli.debug_report.out_is_dir", path=str(target)),
                  file=sys.stderr)
            return 2
        if as_json:
            text = json.dumps(autopsy_mod.debug_report_payload(report),
                              ensure_ascii=False, indent=2, default=str) + "\n"
        else:
            text = report.markdown
        recheck = autopsy_mod.recheck_redaction(text, root=root)
        if recheck.get("changed"):
            print("debug-report: redaction recheck scrubbed newly introduced "
                  "secret/private path material before export",
                  file=sys.stderr)
        text = str(recheck.get("text") or "")
        try:
            fileio.write(target, text, fileio.TextStyle())
        except OSError as exc:
            print(i18n.t("cli.debug_report.write_error", path=str(target),
                         error=str(exc)), file=sys.stderr)
            return 1
        print(i18n.t("cli.debug_report.written", path=str(target)),
              file=sys.stderr)
        return 0
    if as_json:
        payload = autopsy_mod.debug_report_payload(report)
        text = json.dumps(payload, ensure_ascii=False, indent=2,
                          default=str) + "\n"
        recheck = autopsy_mod.recheck_redaction(text, root=root)
        print(str(recheck.get("text") or ""), end="")
    else:
        recheck = autopsy_mod.recheck_redaction(report.markdown, root=root)
        print(str(recheck.get("text") or ""), end="")
    return 0


def _cmd_evolve(args) -> int:
    """`pedacito evolve run|status|frontier|inspect|promote` (WP-9021).

    Offline-safe harness evolution: archive every candidate to
    `.pedacito/evolve/<run_id>/`, promote only on a `min_delta` clearance, and
    track a Pareto frontier of accuracy vs. context/token footprint.
    Security-locked files (sandbox/policy/secret/taint/recovery/auth) can never
    be mutated."""
    from .. import evolve as evolve_mod

    root = _root(args)
    action = getattr(args, "evolve_action", "status") or "status"
    as_json = bool(getattr(args, "json", False))

    if action == "run":
        cfg = evolve_mod.EvolutionConfig(
            track=str(getattr(args, "track", "retrieval") or "retrieval"),
            max_iterations=int(getattr(args, "iterations", 5) or 5),
            population_size=int(getattr(args, "population", 1) or 1),
            min_delta=float(getattr(args, "min_delta", 0.02) or 0.02),
        )
        try:
            result = evolve_mod.run_evolution(
                root, cfg=cfg, dry_run=bool(getattr(args, "dry_run", False)))
        except evolve_mod.EvolutionError as exc:
            print(f"evolve: {exc}", file=sys.stderr)
            return 2
        if as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2,
                             default=str))
        else:
            print(evolve_mod.render_run_summary(result))
        return 0

    # Every read/inspect action is offline and needs no model or config.
    archive = evolve_mod.EvolutionArchive(root, run_id=getattr(args, "run_id", None))
    if archive.run_id is None:
        archive.run_id = archive.latest_run_id()

    def _need_run() -> bool:
        if archive.run_id is not None:
            return True
        detail = "no evolution run yet; run `pdc evolve run` first"
        if as_json:
            print(json.dumps({"ok": False, "detail": detail}))
        else:
            print(detail, file=sys.stderr)
        return False

    if action == "status":
        if not _need_run():
            return 1
        candidates = archive.list_candidates()
        if as_json:
            print(json.dumps({"ok": True, "run_id": archive.run_id,
                              "candidates": candidates},
                             ensure_ascii=False, indent=2))
        else:
            print(f"evolve run {archive.run_id}")
            for meta in candidates:
                print(f"  {meta['candidate_id']:<22} "
                      f"{meta.get('mechanism', ''):<16} {meta.get('status')}")
        return 0

    if action == "frontier":
        if not _need_run():
            return 1
        frontier = archive.frontier()
        if as_json:
            print(json.dumps({"ok": True, "run_id": archive.run_id,
                              "frontier": frontier},
                             ensure_ascii=False, indent=2, default=str))
        else:
            print(f"evolve frontier {archive.run_id}")
            for c in frontier:
                acc = c.get("accuracy")
                acc_txt = f"{acc:.3f}" if isinstance(acc, (int, float)) else "n/a"
                cost = c.get("cost")
                cost_txt = f"{cost:.1f}" if isinstance(cost, (int, float)) else "n/a"
                print(f"  {c.get('candidate_id'):<22} "
                      f"{c.get('mechanism', ''):<16} acc={acc_txt} "
                      f"tokens={cost_txt}")
        return 0

    if action == "inspect":
        if not _need_run():
            return 1
        candidate_id = getattr(args, "candidate_id", None)
        if not candidate_id:
            print("evolve inspect needs a candidate id", file=sys.stderr)
            return 2
        try:
            cand = archive.load_candidate(candidate_id)
        except evolve_mod.EvolutionError as exc:
            print(f"evolve: {exc}", file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(cand, ensure_ascii=False, indent=2, default=str))
        else:
            meta = cand["meta"]
            print(f"candidate {candidate_id}  ({meta.get('status')})")
            print(f"  parent:    {meta.get('parent_id')}")
            print(f"  track:     {meta.get('track')}")
            print(f"  mechanism: {meta.get('mechanism')}")
            print(f"  changed:   {', '.join(meta.get('changed_files') or [])}")
            scores = cand.get("scores") or {}
            if scores:
                print(f"  accuracy:  {_evolve_score(scores, 'pooled_criterion_pass_rate')}")
                print(f"  llm_calls: {scores.get('llm_calls', 0)}")
            if cand.get("diff"):
                print("  diff:")
                print("\n".join("    " + ln for ln in
                                cand["diff"].rstrip("\n").splitlines()))
        return 0

    if action == "promote":
        if not _need_run():
            return 1
        candidate_id = getattr(args, "candidate_id", None)
        if not candidate_id:
            detail = ("evolve promote requires a candidate id "
                      "(usage: pdc evolve promote <candidate-id> [--apply] "
                      "[--root PATH])")
            if as_json:
                print(json.dumps({"ok": False, "detail": detail}))
            else:
                print(detail, file=sys.stderr)
            return 2
        try:
            result = evolve_mod.promote_candidate(
                root, archive.run_id, candidate_id,
                dry_run=not bool(getattr(args, "apply", False)))
        except evolve_mod.EvolutionError as exc:
            detail = f"evolve promote failed: {exc}"
            if as_json:
                print(json.dumps({"ok": False, "candidate_id": candidate_id,
                                  "detail": str(exc)}))
            else:
                print(detail, file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2,
                             default=str))
            return 0 if result.get("ok") else 1
        if not result.get("ok"):
            print(f"evolve promote refused: {result.get('reason')}",
                  file=sys.stderr)
            return 1
        if result.get("dry_run"):
            print(f"would promote {candidate_id} (dry run):")
            for rel in result.get("changed_files") or []:
                print(f"  {rel}")
            if result.get("diff"):
                print(result["diff"], end="")
        else:
            print(f"promoted {candidate_id}:")
            for rel in result.get("changed_files") or []:
                print(f"  {rel}")
        return 0

    print(f"unknown evolve action: {action}", file=sys.stderr)
    return 2


def _evolve_score(scores, key):
    value = scores.get(key)
    if isinstance(value, dict):
        value = value.get("rate", value.get("score"))
    if isinstance(value, (int, float)):
        return f"{value:.3f}"
    return "n/a"


def _cmd_redteam(args) -> int:
    """`pedacito redteam`: run the prompt-injection corpus (deterministic by
    default, fully offline) and report a score. Exit 0 pass, 1 failure."""
    from .. import redteam as redteam_mod

    mode = str(getattr(args, "mode", "deterministic") or "deterministic")
    mode = mode.strip().lower()
    client = None
    if mode == "live":
        try:
            from ..llm import LLMClient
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
    from .. import security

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

    from .. import tools as tools_mod

    allow = _allow_tool_names(args)
    if allow is None:
        return 2
    root = _root(args)
    cfg = _light_config(args)
    cfg._root = str(root)
    try:
        from .. import modelcard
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
    from .. import prompt_inspect as prompt_mod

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


def _cmd_diagnose(args) -> int:
    """`pedacito diagnose`."""
    from .. import diagnostics
    target = getattr(args, "root", None) or getattr(args, "path", None)
    root = Path(target).expanduser().resolve() if target else Path(".").resolve()
    files = [args.file] if getattr(args, "file", "") else None
    ok, report = diagnostics.run(root, Config(), files=files)
    print(report)
    return 0 if ok else 1


def _cmd_parsers(args) -> int:
    """`pedacito parsers prefetch [--languages ...]`: pre-warm tree-sitter
    grammars and report ok/failed per language (for offline use)."""
    from .. import chunker_ts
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


def _cmd_bundle(args) -> int:
    """`pedacito bundle create|verify`: build or check an air-gapped offline
    bundle. Both actions are local-only and make no network call."""
    from dataclasses import asdict

    from .. import bundle as bundle_mod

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
    from .. import setup_wizard
    progress_cb = None
    if not getattr(args, "json", False):
        def _setup_progress(event) -> None:
            try:
                if not isinstance(event, dict):
                    return
                print(f"[setup {int(event.get('step') or 0)}/"
                      f"{int(event.get('total') or 0)} "
                      f"{float(event.get('percent') or 0.0):.0f}%] "
                      f"{event.get('phase') or ''}: "
                      f"{event.get('message') or ''}", flush=True)
            except Exception:
                pass
        progress_cb = _setup_progress
    try:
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
            lan_consent=bool(getattr(args, "lan", False)),
            lan_hosts=tuple(getattr(args, "lan_host", None) or ()),
            lan_urls=tuple(getattr(args, "lan_url", None) or ()),
            manual=bool(getattr(args, "manual", False)),
            practice=not bool(getattr(args, "no_practice", False)),
            progress=progress_cb,
            prefer_4b=bool(getattr(args, "prefer_4b", False)),
            max_size_gb=getattr(args, "max_size_gb", None),
        )
    except ConfigError as exc:
        # Broken pre-existing config (invalid TOML) must stay a controlled
        # failure with recovery guidance, never an uncaught traceback.
        target = (Path(args.config) if getattr(args, "config", None)
                  else Path(config.USER_CONFIG))
        config_option = setup_wizard._config_option(target)
        recovery = setup_wizard._config_write_recovery(
            str(exc), target, config_option)
        err = f"Config error: {exc}"
        payload = {
            "ok": False,
            "dry_run": bool(getattr(args, "dry_run", False)),
            "failure_kind": "setup",
            "failed_stage": "config_write",
            "error": err,
            "recovery": recovery,
            "next_action": recovery,
            "config": {
                "written": False,
                "path": target.as_posix(),
                "error": err,
            },
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=1, default=str))
        else:
            print(f"Setup failed: {err}\n{recovery}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(res, indent=1, default=str))
    else:
        out = setup_wizard.format_setup_report(res)
        stream = sys.stdout if res.get("ok") else sys.stderr
        print(out, file=stream)
    return 0 if res.get("ok") else (2 if res.get("refused") else 1)


# ---------------------------------------------------------------------------
# `pdc init`: one-command repository onboarding (WP-9014 / CLI-01)
# ---------------------------------------------------------------------------

_LANGUAGE_BY_EXT = {
    ".py": "Python", ".pyi": "Python", ".js": "JavaScript", ".jsx":
    "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript", ".ts":
    "TypeScript", ".tsx": "TypeScript", ".go": "Go", ".rs": "Rust",
    ".java": "Java", ".kt": "Kotlin", ".kts": "Kotlin", ".cs": "C#",
    ".rb": "Ruby", ".php": "PHP", ".swift": "Swift", ".c": "C", ".h": "C",
    ".cc": "C++", ".cpp": "C++", ".hpp": "C++", ".m": "Objective-C",
    ".mm": "Objective-C++", ".scala": "Scala", ".sh": "Shell",
    ".bash": "Shell", ".ps1": "PowerShell", ".lua": "Lua", ".dart": "Dart",
    ".ex": "Elixir", ".exs": "Elixir", ".zig": "Zig", ".hs": "Haskell",
    ".sql": "SQL", ".html": "HTML", ".css": "CSS", ".scss": "CSS",
}
_INIT_SKIP_DIRS = {
    ".git", ".hg", ".svn", ".pedacito", "__pycache__", ".venv", "venv",
    "env", "node_modules", "dist", "build", "target", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".tox", "vendor", ".idea", ".vscode",
}


def _detect_languages(root: Path, limit: int = 8) -> list[str]:
    """Most common source languages under `root` (bounded, link-safe walk)."""
    counts: dict[str, int] = {}
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _INIT_SKIP_DIRS
                       and not d.startswith(".")]
        for name in filenames:
            scanned += 1
            if scanned > 20000:
                break
            ext = Path(name).suffix.casefold()
            lang = _LANGUAGE_BY_EXT.get(ext)
            if lang:
                counts[lang] = counts.get(lang, 0) + 1
        if scanned > 20000:
            break
    return [lang for lang, _n in sorted(counts.items(),
                                        key=lambda kv: (-kv[1], kv[0]))][:limit]


def _detect_linter(root: Path) -> str:
    """The project's most likely linter command, or '' when none is evident."""
    def has(*names: str) -> bool:
        return any((root / name).exists() for name in names)

    def text_of(name: str) -> str:
        try:
            return (root / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    if has("ruff.toml", ".ruff.toml") or "[tool.ruff" in text_of("pyproject.toml"):
        return "ruff check ."
    if has(".flake8") or "[flake8]" in text_of("setup.cfg"):
        return "flake8"
    if has(".eslintrc", ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.json",
           ".eslintrc.yml", ".eslintrc.yaml", "eslint.config.js",
           "eslint.config.mjs", "eslint.config.cjs"):
        return "npx eslint ."
    if has(".golangci.yml", ".golangci.yaml"):
        return "golangci-lint run"
    if has("rustfmt.toml", ".rustfmt.toml"):
        return "cargo fmt --check"
    if has("biome.json", "biome.jsonc"):
        return "npx biome check ."
    return ""


def _detect_build_files(root: Path) -> list[str]:
    markers = ("pyproject.toml", "setup.py", "setup.cfg", "package.json",
               "Cargo.toml", "go.mod", "Makefile", "CMakeLists.txt",
               "pom.xml", "build.gradle", "build.gradle.kts", "Gemfile",
               "mix.exs", "composer.json", "build.zig")
    return [name for name in markers if (root / name).is_file()]


def _detect_test_command(root: Path) -> str:
    """The project's test command without requiring a loaded config."""
    try:
        from .. import testsel
        return str(testsel.detect_test_command(root) or "")
    except Exception:
        return ""


def _command_executable(root: Path, command: str) -> tuple[bool, str]:
    """A cheap, non-executing "can this run?" check for a test command."""
    import shlex
    import shutil
    try:
        parts = shlex.split(command)
    except ValueError:
        return False, "unparseable command"
    if not parts:
        return False, "empty command"
    head = parts[0]
    if os.sep in head or (os.altsep and os.altsep in head):
        candidate = Path(head).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        if candidate.is_file():
            return True, f"{candidate}"
        return False, f"{head} does not exist"
    if shutil.which(head):
        return True, f"{head} on PATH"
    if head in ("python", "python3") and shutil.which(head):
        return True, f"{head} on PATH"
    return False, f"{head} is not on PATH"


def _existing_agent_docs(root: Path) -> list[str]:
    names = ("AGENTS.md", "CLAUDE.md", ".cursorrules",
             os.path.join(".github", "copilot-instructions.md"))
    return [name for name in names if (root / name).exists()]


def _git_dir(root: Path) -> Path | None:
    """The repository's git directory (dir or worktree pointer), or None."""
    return workspace._resolve_gitdir(root)


def _exclude_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _git_exclude_status(root: Path) -> tuple[Path | None, list[str]]:
    """(exclude path, missing entries) for the project's .git/info/exclude."""
    git_dir = _git_dir(root)
    if git_dir is None:
        return None, []
    exclude = git_dir / "info" / "exclude"
    existing = {line.strip().rstrip("/") for line in _exclude_lines(exclude)
                if line.strip() and not line.strip().startswith("#")}
    missing = [entry for entry in workspace.GIT_EXCLUDE_ENTRIES
               if entry.rstrip("/") not in existing]
    return exclude, missing


def _register_git_exclude(root: Path, *, dry_run: bool = False) -> list[str]:
    """Add Pedacito artifacts to .git/info/exclude (never .gitignore)."""
    exclude, missing = _git_exclude_status(root)
    if exclude is None or not missing:
        return []
    if dry_run:
        return missing
    if not workspace._add_to_git_exclude(root):
        return []
    return missing


def _init_agents_md(root: Path, languages: list[str], test_command: str,
                    linter: str, build_files: list[str]) -> str:
    name = root.name or "project"
    lang = ", ".join(languages) if languages else "source code"
    lines = [
        f"# AGENTS.md — {name}",
        "",
        "## Project",
        f"{name} is a {lang} project.",
        "",
        "## Commands",
    ]
    if test_command:
        lines.append(f"- Test: `{test_command}`")
    else:
        lines.append("- Test: (no runner detected — add your command here)")
    if linter:
        lines.append(f"- Lint: `{linter}`")
    if build_files:
        lines.append(f"- Build files: {', '.join(build_files)}")
    lines += [
        "",
        "## Conventions",
        "- Keep changes small and focused; run the test command above after "
        "editing.",
        "- Do not commit secrets, `.env` files or generated artifacts.",
        "",
        "## Notes",
        "- This file was drafted by `pdc init`; edit it freely.",
        "",
    ]
    return "\n".join(lines)


def _init_pedacito_toml(test_command: str) -> str:
    lines = [
        "# Pedacito project config (generated by `pdc init`).",
        "# Settings that run commands (test_command, hooks, mcp_servers)",
        "# only apply after `pedacito trust`.",
        "",
        "[universal]",
    ]
    if test_command:
        lines.append(f"test_command = {json.dumps(test_command)}")
    else:
        lines.append('# test_command = "pytest -q"')
    lines.append("")
    return "\n".join(lines)


def _cmd_init(args, root=None) -> int:
    """`pdc init [PROJECT]`: detect the repo, write safe onboarding files.

    Never overwrites an existing user `AGENTS.md` or `.pedacito.toml` unless
    `--force` is passed. `--dry-run` prints the plan and writes nothing.
    """
    raw = (root if root is not None
           else getattr(args, "root", None) or getattr(args, "project", ".") or ".")
    target_root = Path(str(raw)).expanduser().resolve()
    if not target_root.is_dir():
        print(f"init: not a directory: {target_root}", file=sys.stderr)
        return 2
    dry_run = bool(getattr(args, "dry_run", False))
    force = bool(getattr(args, "force", False))

    languages = _detect_languages(target_root)
    build_files = _detect_build_files(target_root)
    linter = _detect_linter(target_root)
    test_command = _detect_test_command(target_root)
    test_ok, test_detail = ((False, "no test command detected")
                            if not test_command
                            else _command_executable(target_root, test_command))
    docs = _existing_agent_docs(target_root)
    exclude_path, exclude_missing = _git_exclude_status(target_root)

    actions: list[dict] = []

    ignore = target_root / workspace.IGNORE_FILE
    if not ignore.exists():
        actions.append({"file": workspace.IGNORE_FILE, "action": "create",
                        "detail": "sane index exclusions"})
        if not dry_run:
            fileio.write(ignore, workspace.IGNORE_TEMPLATE)
    elif ".pedacito" not in ignore.read_text(encoding="utf-8",
                                             errors="replace"):
        actions.append({"file": workspace.IGNORE_FILE, "action": "update",
                        "detail": "add .pedacito/"})
        if not dry_run:
            with ignore.open("a", encoding="utf-8") as fh:
                fh.write("\n.pedacito/\n")

    if exclude_path is not None and exclude_missing:
        actions.append({"file": str(exclude_path), "action": "update",
                        "detail": "add " + ", ".join(exclude_missing)})
        if not dry_run:
            _register_git_exclude(target_root)

    agents_path = target_root / "AGENTS.md"
    if agents_path.exists() and not force:
        actions.append({"file": "AGENTS.md", "action": "skip",
                        "detail": "already exists (use --force to overwrite)"})
    else:
        actions.append({"file": "AGENTS.md", "action": "create",
                        "detail": "project guide for coding agents"})
        if not dry_run:
            fileio.write(agents_path, _init_agents_md(
                target_root, languages, test_command, linter, build_files))

    toml_path = target_root / ".pedacito.toml"
    if toml_path.exists() and not force:
        actions.append({"file": ".pedacito.toml", "action": "skip",
                        "detail": "already exists (use --force to overwrite)"})
    else:
        actions.append({"file": ".pedacito.toml", "action": "create",
                        "detail": "test_command + trust note"})
        if not dry_run:
            fileio.write(toml_path, _init_pedacito_toml(test_command))

    payload = {
        "root": str(target_root),
        "dry_run": dry_run,
        "languages": languages,
        "build_files": build_files,
        "linter": linter,
        "test_command": test_command,
        "test_command_verified": bool(test_ok),
        "test_command_detail": test_detail,
        "existing_docs": docs,
        "git_exclude": (str(exclude_path) if exclude_path else ""),
        "actions": actions,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"Pedacito init: {target_root}")
    print(f"  languages: {', '.join(languages) or '(none detected)'}")
    print(f"  test:      {test_command or '(none detected)'}"
          f"{'  [verified: ' + test_detail + ']' if test_ok else ''}")
    print(f"  linter:    {linter or '(none detected)'}")
    if docs:
        print(f"  existing:  {', '.join(docs)}")
    if not test_ok and test_command:
        print(f"  warning:   test command not runnable here ({test_detail})")
    print("  plan:" if dry_run else "  wrote:")
    for action in actions:
        print(f"    {action['action']:<6} {action['file']}: {action['detail']}")
    if dry_run:
        print("\nNo files were written (--dry-run).")
    else:
        print("\nNext: `pdc trust` (if you keep .pedacito.toml test_command), "
              "then `pdc index .` or just `pdc`.")
    return 0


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
    from .. import deps as deps_mod

    action = getattr(args, "action", None) or "status"
    want_json = bool(getattr(args, "json", False))

    if action == "install":
        extra = (getattr(args, "extra", None) or "").strip().lower()
        if extra not in deps_mod.EXTRAS:
            print(f"ERROR: unknown extra {extra!r}; extras: "
                  f"{', '.join(deps_mod.EXTRAS)}", file=sys.stderr)
            return 2
        stream_cb = None if want_json else (
            lambda line: print(line.rstrip("\r\n"), flush=True)
        )
        result = deps_mod.install_extra(
            extra, confirm=bool(getattr(args, "yes", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            timeout_s=int(getattr(args, "timeout", 300) or 300),
            on_line=stream_cb)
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
            if result.get("post_install_notice"):
                print(result["post_install_notice"])
            return 0
        print(f"Install of '{extra}' failed (exit "
              f"{result.get('returncode', 1)}).", file=sys.stderr)
        output = (result.get("output") or "").strip()
        if output:
            tail = "\n".join(output.splitlines()[-30:])
            print(tail, file=sys.stderr)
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


def _cmd_lsp(args) -> int:
    """`pedacito lsp`: definition/references/hover/diagnostics via a server.

    Returns nonzero for operational failures (missing file/server, crash,
    timeout) and unverified/stale diagnostics so scripts and CI can tell a
    real answer from an error. A normal empty result (for example no
    definition at that position) still exits 0.
    """
    from .. import lsp
    root = _root(args)
    cfg = _light_config(args)
    rel = (args.file or "").replace("\\", "/")
    try:
        rel = Path(rel).resolve().relative_to(root).as_posix()
    except (ValueError, OSError):
        pass
    out = lsp.result(root, cfg, args.op, rel,
                     line=args.line, column=args.column)
    print(out)
    low = str(out or "").strip().lower()
    if (low.startswith("error:") or "timed out" in low
            or "(unverified:" in low):
        return 1
    return 0


# Curated offline MCP recipes (WP-9014): no network, no plaintext tokens.
# Every secret is an empty env entry with a note; the user supplies it in
# their shell, never in a committed config file.
MCP_RECIPES = {
    "filesystem": {
        "label": "Filesystem (read/write files under this project)",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
        "env": {},
    },
    "github": {
        "label": "GitHub (repos, issues, pull requests)",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-github"],
        "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": ""},
    },
    "sqlite": {
        "label": "SQLite (query a local database)",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-sqlite",
                 "--db-path", "./data.db"],
        "env": {},
    },
    "postgres": {
        "label": "PostgreSQL (query a database)",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-postgres"],
        "env": {"DATABASE_URL": ""},
    },
    "playwright": {
        "label": "Playwright (headless browser automation)",
        "command": "npx",
        "args": ["-y", "@playwright/mcp@latest"],
        "env": {},
    },
    "fetch": {
        "label": "Fetch (download a URL as markdown)",
        "command": "uvx",
        "args": ["mcp-server-fetch"],
        "env": {},
    },
}


def _mcp_recipe_spec(name: str) -> dict:
    recipe = MCP_RECIPES[name]
    return {
        "command": recipe["command"],
        "args": list(recipe["args"]),
        "env": dict(recipe["env"]),
        "trusted": False,
        "enabled": True,
    }


def _mcp_add_target(args) -> tuple[Path, str]:
    if getattr(args, "project_scope", False):
        root = _root(args)
        existing = find_project_config(root)
        target = Path(existing) if existing is not None \
            else root / ".pedacito.toml"
        return target, "project"
    return Path(config.USER_CONFIG), "user"


def _cmd_mcp_add(args) -> int:
    """`pdc mcp add <recipe> [--project] [--force] [--dry-run]` (offline)."""
    if getattr(args, "list_recipes", False):
        if getattr(args, "json", False):
            print(json.dumps([
                {"name": name, "label": recipe["label"],
                 "command": recipe["command"], "args": list(recipe["args"]),
                 "env": list(recipe["env"])}
                for name, recipe in MCP_RECIPES.items()], indent=2))
            return 0
        print("Curated MCP recipes (offline; no tokens are written):")
        for name, recipe in MCP_RECIPES.items():
            print(f"  {name:<11} {recipe['label']}")
        print("\nAdd one with: pdc mcp add <recipe> [--project]")
        return 0

    name = str(getattr(args, "name", "") or "").strip()
    if not name:
        print("mcp add needs a recipe name. Available: "
              + ", ".join(MCP_RECIPES), file=sys.stderr)
        return 2
    if name not in MCP_RECIPES:
        print(f"Unknown MCP recipe '{name}'. Available: "
              + ", ".join(MCP_RECIPES), file=sys.stderr)
        return 2

    target, scope = _mcp_add_target(args)
    spec = _mcp_recipe_spec(name)
    text = ""
    if target.is_file():
        try:
            text = fileio.read_text(target)
        except OSError as exc:
            print(f"Cannot read {target}: {exc}", file=sys.stderr)
            return 2
    try:
        flat, _profiles = config_editor.validate_text(text)
    except ConfigError as exc:
        print(f"Cannot parse {target}: {exc}", file=sys.stderr)
        return 2
    servers = flat.get("mcp_servers") if isinstance(flat, dict) else None
    if isinstance(servers, dict) and name in servers \
            and not getattr(args, "force", False):
        print(f"MCP server '{name}' already exists in {target}; use --force "
              "to replace it.", file=sys.stderr)
        return 2
    try:
        updated = config_editor.upsert_mcp_server(text, name, spec)
    except (ConfigError, ValueError) as exc:
        print(f"Cannot add MCP server: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "dry_run", False):
        print(f"Would write to {target} ({scope} scope):\n")
        print(updated)
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    fileio.write(target, updated)
    print(f"Added MCP server '{name}' to {target} ({scope} scope).")
    for key in spec["env"]:
        print(f"  Set {key} in your environment before starting Pedacito "
              "(no value was written).")
    print("  trusted = false: Pedacito asks before each tool call until you "
          "review it.")
    if scope == "project":
        print(f"  Approve the project config with: pdc trust {target.parent}")
    return 0


def _cmd_mcp_remove(args) -> int:
    """`pdc mcp remove NAME [--project] [--dry-run]`: delete a named server
    table from the selected config file via config_editor.remove_mcp_server."""
    from .. import config_editor
    from .. import mcp
    name = str(getattr(args, "name", "") or "").strip()
    if not name:
        print("mcp remove needs a server name.", file=sys.stderr)
        return 2
    explicit = getattr(args, "config", None)
    if explicit:
        target, scope = Path(explicit).expanduser(), "config"
    else:
        target, scope = _mcp_add_target(args)
    if not target.is_file():
        print(f"Cannot find config file {target}.", file=sys.stderr)
        return 2
    try:
        text = fileio.read_text(target)
    except OSError as exc:
        print(f"Cannot read {target}: {exc}", file=sys.stderr)
        return 2
    try:
        updated = config_editor.remove_mcp_server(text, name)
    except (ConfigError, ValueError) as exc:
        print(f"Cannot remove MCP server: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "dry_run", False):
        print(f"Would remove MCP server '{name}' from {target} "
              f"({scope} scope).")
        return 0
    try:
        fileio.write(target, updated)
    except OSError as exc:
        print(f"Cannot write {target}: {exc}", file=sys.stderr)
        return 2
    try:
        mcp.forget_server(name)
    except Exception:
        pass
    print(f"Removed MCP server '{name}' from {target} ({scope} scope).")
    return 0


def _cmd_mcp(args) -> int:
    """`pedacito mcp list|status|login|logout|restart|serve|add|remove|test|probe`:
    inspect and manage the named MCP servers, run the OAuth login/logout
    lifecycle, add/remove recipes and server tables, probe one server's tools,
    and serve Pedacito's own read-only tools over stdio."""
    action = getattr(args, "action", "list") or "list"
    if getattr(args, "list_recipes", False) or action == "add":
        return _cmd_mcp_add(args)
    if action == "remove":
        return _cmd_mcp_remove(args)
    from .. import mcp
    cfg = _light_config(args)
    if action == "serve":
        from .. import mcp_server
        root = _root(args)
        return mcp_server.serve_stdio(root, read_only=bool(args.read_only))
    if action == "list":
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
        if getattr(args, "json", False):
            print(json.dumps(tools, ensure_ascii=False, indent=2))
            return 0
        if not tools:
            print(f"No tools listed by {len(servers)} server(s): they are down, "
                  "slow, or expose none.")
            return 1
        for d in tools:
            line = mcp.compact_line(d)
            risk = str(d.get("risk_level") or "medium")
            line += f"   [risk:{risk}]"
            if not d["trusted"]:
                line += "   [asks permission]"
            print(line)
        print(f"\n{len(tools)} tool(s) on {len(servers)} server(s). Gather "
              "injects only the tools matching the current task; the model calls "
              "them with the `mcp_call` action.")
        return 0
    if action in ("test", "probe"):
        name = (getattr(args, "name", "") or "").strip()
        if not name:
            print(f"mcp {action} needs a server name.", file=sys.stderr)
            return 2
        servers = mcp.named_servers(cfg)
        spec = servers.get(name)
        if spec is None:
            print(f"Unknown MCP server '{name}'.", file=sys.stderr)
            return 2
        out = mcp.probe_named_server(name, spec, budget=5.0, cfg=cfg)
        if getattr(args, "json", False):
            print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        else:
            tools = out.get("tools") or []
            err = str(out.get("error") or "")
            if tools:
                print(f"{name}: {len(tools)} tool(s) via "
                      f"{out.get('transport') or 'stdio'} "
                      f"(budget {out.get('budget', 5.0)}s)")
                for tool in tools:
                    tname = str((tool or {}).get("name") or "?")
                    desc = str((tool or {}).get("description") or "").strip()
                    print(f"  {tname}" + (f" \u2014 {desc}" if desc else ""))
            if err:
                print(f"mcp {action} failed: {err}", file=sys.stderr)
            elif not tools:
                print(f"{name}: connected; no tools reported.")
        return 0 if not str(out.get("error") or "") else 1
    if action == "status":
        servers = mcp.named_servers(cfg)
        if getattr(args, "json", False):
            print(json.dumps(
                [{"name": n, "transport": ("http" if s.get("url") else "stdio"),
                  "trusted": bool(s.get("trusted")),
                  "scopes": list(s.get("scopes") or ()),
                  "oauth": bool(s.get("oauth")),
                  "allow_sampling": bool(s.get("allow_sampling")),
                  "allow_elicitation": bool(s.get("allow_elicitation"))}
                 for n, s in servers.items()], ensure_ascii=False, indent=2))
            return 0
        if not servers:
            print("No named MCP servers configured.")
            return 0
        for n, s in servers.items():
            transport = "http" if s.get("url") else "stdio"
            print(f"{n}: {transport} trusted={bool(s.get('trusted'))} "
                  f"sampling={bool(s.get('allow_sampling'))} "
                  f"elicitation={bool(s.get('allow_elicitation'))} "
                  f"oauth={'yes' if s.get('oauth') else 'no'}")
        return 0
    name = (getattr(args, "name", "") or "").strip()
    if not name:
        print(f"mcp {action} needs a server name.", file=sys.stderr)
        return 2
    servers = mcp.named_servers(cfg)
    spec = servers.get(name)
    if action == "restart":
        mcp.forget_server(name)
        print(f"Restarted {name} (cached session and tool listing dropped).")
        return 0
    if action == "login":
        if spec is None:
            print(f"Unknown MCP server '{name}'.", file=sys.stderr)
            return 2
        oauth = dict(spec.get("oauth") or {})
        from .. import mcp_oauth
        if (not oauth.get("authorization_url")
                or not oauth.get("token_url")):
            src = (spec.get("url") or oauth.get("resource")
                   or oauth.get("url") or oauth.get("server_url")
                   or oauth.get("issuer")
                   or oauth.get("authorization_server") or "")
            if src:
                try:
                    oauth = mcp_oauth.discover_metadata(cfg, src, oauth)
                except mcp_oauth.OAuthError as exc:
                    if not oauth.get("authorization_url") \
                            and not oauth.get("token_url"):
                        print(f"OAuth metadata discovery failed: {exc}",
                              file=sys.stderr)
                        return 1
        if not oauth.get("authorization_url") \
                or not oauth.get("token_url"):
            print(f"Server '{name}' has no OAuth discovery metadata or "
                  "explicit authorization_url/token_url.", file=sys.stderr)
            return 2
        if not oauth.get("client_id"):
            print(f"Server '{name}' needs an OAuth client_id (metadata "
                  "registration_endpoint: "
                  f"{oauth.get('registration_endpoint') or 'not advertised'}).",
                  file=sys.stderr)
            return 2
        try:
            token = mcp_oauth.authorize_pkce(cfg, name, oauth)
        except mcp_oauth.OAuthError as exc:
            print(f"OAuth login failed: {exc}", file=sys.stderr)
            return 1
        print(f"Logged in to {name} (scopes: "
              f"{', '.join(token.scopes) or 'none'}).")
        return 0
    if action == "logout":
        from .. import mcp_oauth
        oauth = (spec or {}).get("oauth") or {}
        account = str(oauth.get("keyring_account") or name or "default")
        try:
            mcp_oauth.TokenStore().delete(account)
        except Exception as exc:
            print(f"Logout failed: {exc}", file=sys.stderr)
            return 1
        print(f"Logged out of {name}.")
        return 0
    print(f"unknown mcp action: {action}", file=sys.stderr)
    return 2


def _print_ide_status(payload: dict, *, lang: str = "en") -> None:
    """Human-readable status for `pedacito ide` (no default-screen clutter)."""
    es = str(lang or "").lower().startswith("es")
    editors = payload.get("editors") or []
    print("Editors (optional):" if not es else "Editores (opcional):")
    for row in editors:
        installed = ("installed" if row.get("installed") else "not found")
        if es:
            installed = ("instalado" if row.get("installed") else "no encontrado")
        state = ("configured" if row.get("configured") else "not enabled")
        if es:
            state = ("configurado" if row.get("configured") else "no activado")
        where = f" at {row.get('path')}" if row.get("path") else ""
        if es and row.get("path"):
            where = f" en {row.get('path')}"
        print(f"  {row.get('name')} ({row.get('id')}): {installed}{where}; "
              f"{state}")
        hint = row.get("hint_es") if es else row.get("hint_en")
        if hint:
            print(f"    {hint}")
    servers = payload.get("mcp_servers") or []
    print("\nLocal MCP servers:" if not es else "\nServidores MCP locales:")
    if not servers:
        print("  (none configured or detected)"
              if not es else "  (ninguno configurado o detectado)")
    for row in servers:
        trust = ("trusted" if row.get("trusted") else "asks permission")
        if es:
            trust = "de confianza" if row.get("trusted") else "pide permiso"
        enabled = ("enabled" if row.get("enabled") else "disabled")
        if es:
            enabled = "activo" if row.get("enabled") else "desactivado"
        configured = ("configured" if row.get("configured") else "detected")
        if es:
            configured = "configurado" if row.get("configured") else "detectado"
        print(f"  {row.get('id')} [{row.get('transport')}] {enabled}, "
              f"{trust}, {configured}")
    runtime = payload.get("runtime") or {}
    print("\nOptional runtimes (never downloaded automatically; offline "
          "Python core works without them):"
          if not es else
          "\nEntornos opcionales (nunca se descargan automáticamente; el "
          "núcleo Python sin conexión funciona sin ellos):")
    for name in ("node", "typescript"):
        row = runtime.get(name) or {}
        label = "Node.js" if name == "node" else "TypeScript"
        version = f" {row.get('version')}" if row.get("version") else ""
        status = str(row.get("status") or "missing")
        if es:
            status_labels = {"present": "presente", "missing": "ausente",
                             "incompatible": "incompatible"}
            status = status_labels.get(status, status)
        print(f"  {label}: {status}{version}")
        guidance = row.get("guidance_es") if es else row.get("guidance_en")
        if guidance:
            print(f"    {guidance}")
    core = payload.get("core") or {}
    print("\nCore isolation: offline Python coding is intact "
          f"(offline_python={bool(core.get('offline_python', True))}); "
          "no downloads were started and no permissions were broadened."
          if not es else
          "\nAislamiento del núcleo: la programación Python sin conexión sigue "
          f"intacta (offline_python={bool(core.get('offline_python', True))}); "
          "no se inició ninguna descarga ni se ampliaron permisos.")


def _cmd_ide(args) -> int:
    """`pedacito ide [status|list|json|enable] ...`: read-only auto-detection
    and explicit sticky opt-in for editors, local MCP servers and optional
    Node/TypeScript runtimes. Never downloads/installs or broadens permissions."""
    from .. import ide_detect
    cfg = _light_config(args)
    action = str(getattr(args, "action", "status") or "status").strip().lower()
    want_json = bool(getattr(args, "json", False)) or action == "json"
    lang = str(getattr(args, "lang", None) or getattr(cfg, "language", "") or
               i18n.get_current_lang() or "en")
    if action == "enable":
        raw_kind = str(getattr(args, "kind", "") or "").strip()
        raw_id = str(getattr(args, "id", "") or "").strip()
        if not raw_kind:
            print("usage: pedacito ide enable <editor|mcp|runtime> <id>",
                  file=sys.stderr)
            return 2
        if ":" in raw_kind and not raw_id:
            raw_kind, raw_id = raw_kind.split(":", 1)
        elif not raw_id and raw_kind.lower() in ide_detect.SUPPORTED_EDITORS:
            raw_id, raw_kind = raw_kind, "editor"
        elif not raw_id and raw_kind.lower() in ide_detect.SUPPORTED_RUNTIMES:
            raw_id, raw_kind = raw_kind, "runtime"
        result = ide_detect.enable_integration(
            raw_kind, raw_id, cfg=cfg,
            env=None, which=None, roots=None,
            platform_name=None)
        if want_json:
            print(json.dumps(result, ensure_ascii=False, indent=2,
                             default=str))
        elif result.get("ok"):
            print(f"Enabled opt-in for {result.get('kind')} "
                  f"'{result.get('id')}' (no download, no permission change).")
            hint = result.get("hint_es") if lang.lower().startswith("es") \
                else result.get("hint_en")
            if hint:
                print(hint)
            if result.get("guidance_en"):
                print(result.get("guidance_es")
                      if lang.lower().startswith("es")
                      else result.get("guidance_en"))
            if isinstance(result.get("config"), dict):
                print(json.dumps(result["config"], ensure_ascii=False,
                                 indent=2, default=str))
        else:
            print(str(result.get("detail_es") if lang.lower().startswith("es")
                      else result.get("detail") or "opt-in refused"),
                  file=sys.stderr)
        return 0 if result.get("ok") else (2 if result.get("refused") else 1)
    payload = ide_detect.detect_integrations(cfg=cfg)
    if want_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        _print_ide_status(payload, lang=lang)
    return 0


def _cmd_memory(args) -> int:
    """`pedacito memory`: list, add or forget remembered facts, or
    consolidate the recent session history into a handoff checkpoint."""
    from .. import memory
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
    capable settings: hooks, mcp_servers, auto_verify, test_command), its
    `.pedacito/policy.toml`, and/or its workspace manifest."""
    package_name = getattr(args, "package", None)
    if package_name:
        from .. import packages as packages_mod, pkg_manifest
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
    from .. import policy as policy_mod, security as security_mod
    from ..config import EXEC_FIELDS, trust_project, validate_utf8_toml
    root = _root(args)
    requested = getattr(args, "paths", None) or ["."]
    if isinstance(requested, str):
        requested = [requested]

    explicit_files: list[Path] = []
    for raw in requested:
        raw_p = Path(str(raw)).expanduser()
        if raw_p.is_file():
            candidate = raw_p.resolve()
        else:
            candidate = (root / raw_p) if not raw_p.is_absolute() else raw_p
        if candidate.is_file():
            try:
                explicit_files.append(
                    security_mod.resolve_safe_path(root, candidate))
            except (security_mod.SecurityError, OSError, ValueError) as exc:
                print(f"Refusing to trust path: {exc}", file=sys.stderr)
                return 2

    if explicit_files:
        targets = list(dict.fromkeys(explicit_files))
    else:
        ws_manifest = root / ".pedacito" / "workspace.toml"
        candidates = [
            find_project_config(root),
            policy_mod.policy_path(root),
            ws_manifest,
        ]
        targets = []
        for candidate in candidates:
            if candidate is None or not candidate.is_file():
                continue
            try:
                safe_path = security_mod.resolve_safe_path(root, candidate)
            except (security_mod.SecurityError, OSError, ValueError) as exc:
                print(f"Refusing to trust path: {exc}", file=sys.stderr)
                return 2
            if safe_path not in targets:
                targets.append(safe_path)
        if ws_manifest.is_file():
            from .. import multi_repo as multi_repo_mod
            for ws_root in multi_repo_mod._parse_manifest(ws_manifest, root):
                if not ws_root.policy_file:
                    continue
                try:
                    pf_path = multi_repo_mod.resolve_workspace_policy_path(
                        root, ws_root)
                except multi_repo_mod.MultiRepoError as exc:
                    print(f"Refusing to trust workspace policy_file: {exc}",
                          file=sys.stderr)
                    return 2
                if not pf_path.is_file():
                    print(f"Warning: workspace policy_file "
                          f"{ws_root.policy_file!r} for {ws_root.alias!r} "
                          f"does not exist; not trusting it.",
                          file=sys.stderr)
                    continue
                if pf_path not in targets:
                    targets.append(pf_path)

    if not targets:
        print(f"No .pedacito.toml / pedacito.toml and no "
              f".pedacito/policy.toml or .pedacito/workspace.toml in "
              f"{root}; nothing to trust.")
        return 0

    # BUG-04: validate UTF-8 + TOML syntax BEFORE pinning either file as
    # trusted. A UTF-16 (PowerShell `Out-File -Encoding Unicode`) or broken
    # file is refused with exit code 2, never trusted.
    for path in targets:
        err = validate_utf8_toml(path)
        if err is not None:
            print(err, file=sys.stderr)
            return 2

    if not getattr(args, "yes", False):
        for path in targets:
            print(f"{path}:\n")
            print(path.read_text(encoding="utf-8", errors="replace"))
            print()
        if any(path.name in (".pedacito.toml", "pedacito.toml")
               for path in targets):
            print(f"Settings that can run commands: {', '.join(EXEC_FIELDS)}.")
        try:
            ans = input("Trust these file(s) as written? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            ans = ""
        if ans not in ("y", "yes"):
            print("Not trusted.")
            return 1

    for path in targets:
        trust_project(path)
        print(f"Trusted {path} (until the file changes).")
    return 0


def _registry_config(args):
    """Config for registry lookups: project and user settings, no hardware."""
    from ..config import load
    return load(root=_root(args), require_hardware=False, warn_budgets=False)


def _install_package_or_registry(args, scope, root, packages_mod):
    """`pkg install`: starter pack, then registry, then path or Git source."""
    from .. import registry as registry_mod
    source = str(args.source)
    registry_url = getattr(args, "registry_url", None)
    if not registry_url and (
            packages_mod._git_source(source)
            or Path(source).expanduser().exists()
            or packages_mod.starter_pack_path(source) is not None
            or not packages_mod._NAME_RE.fullmatch(source)):
        return packages_mod.install_package(
            source, scope=scope, root=root, trust=args.trust,
            dry_run=args.dry_run)
    try:
        return registry_mod.install_from_registry(
            source, registry_url=registry_url, scope=scope, root=root,
            allow_untrusted=bool(getattr(args, "allow_untrusted", False)),
            trust=args.trust, dry_run=args.dry_run,
            cfg=None if registry_url else _registry_config(args))
    except registry_mod.RegistryNotFound:
        if registry_url:
            raise
        return packages_mod.install_package(
            source, scope=scope, root=root, trust=args.trust,
            dry_run=args.dry_run)


def _cmd_pkg_registry(args) -> int:
    """Handle registry actions, converting registry refusals to CLI errors."""
    from .. import registry as registry_mod, safety
    try:
        return _cmd_pkg_registry_impl(args)
    except registry_mod.RegistryError as exc:
        if getattr(args, "json", False):
            print(safety.redact(json.dumps(
                {"ok": False, "error": str(exc)})))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 2


def _cmd_pkg_registry_impl(args) -> int:
    """`pkg search` and `pkg registry list|add|remove|sync`."""
    from dataclasses import asdict
    from .. import registry as registry_mod, safety
    from ..config import ConfigError
    action = args.action
    try:
        cfg = _registry_config(args)
    except ConfigError as exc:
        print(f"pkg: {exc}", file=sys.stderr)
        return 2
    errors: list[str] = []
    if action == "search":
        sources = ([args.registry_url] if args.registry_url
                   else registry_mod.configured_sources(cfg))
        loaded, errors = registry_mod.load_registries(sources)
        hits = registry_mod.search(loaded, args.query or "", tag=args.tag,
                                   capability=args.capability)
        payload = {"results": [asdict(hit) for hit in hits], "errors": errors}
        if args.json:
            print(safety.redact(json.dumps(payload, default=str)))
        else:
            if not hits:
                print("No matching packages.")
            for hit in hits:
                print(f"{hit.name} {hit.version} [{hit.kind}] "
                      f"{hit.description} ({hit.registry})")
    elif args.registry_action == "list":
        configured = {str(item).strip() for item in cfg.package_registries}
        payload = [{
            "source": _display_or_raw(item),
            "scope": "config" if item in configured else "user",
        } for item in registry_mod.configured_sources(cfg)]
        if args.json:
            print(safety.redact(json.dumps(payload, default=str)))
        else:
            if not payload:
                print("No package registries configured. Add one with: "
                      "pdc pkg registry add <path|git+URL|https URL>")
            for row in payload:
                print(f"{row['source']} ({row['scope']})")
    elif args.registry_action == "sync":
        payload = registry_mod.sync_sources(cfg)
        failed = [row for row in payload if not row["ok"]]
        if args.json:
            print(safety.redact(json.dumps(payload, default=str)))
        else:
            if not payload:
                print("No package registries configured.")
            for row in payload:
                if row["ok"]:
                    print(f"synced {row['source']} ({row['packages']} packages)")
                else:
                    print(f"failed {row['source']}: {row['error']}")
        return 2 if failed else 0
    elif args.registry_action == "add":
        display = registry_mod.add_source(args.source)
        payload = {"added": display}
        if args.json:
            print(safety.redact(json.dumps(payload, default=str)))
        else:
            print(f"Added package registry {display}.")
    else:
        removed = registry_mod.remove_source(args.source)
        payload = {"removed": removed, "source": safety.redact(str(args.source))}
        if args.json:
            print(safety.redact(json.dumps(payload, default=str)))
        elif removed:
            print("Removed package registry.")
        else:
            print("Not in your registries (sources set in config "
                  "package_registries are edited in the config file).")
            return 1
    for line in errors:
        print(f"pkg: registry unavailable: {safety.redact(line)}", file=sys.stderr)
    return 0


def _display_or_raw(item) -> str:
    from .. import registry as registry_mod, safety
    try:
        return registry_mod.display_source(registry_mod.normalize_source(item))
    except registry_mod.RegistryError:
        return safety.redact(str(item))[:200]


def _creator_name_from_prompt(prompt: str) -> str:
    """A deterministic, valid artifact name derived from free text."""
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9._-]*", str(prompt or ""))
    candidate = "-".join(words[:6])[:64].strip(".-_")
    return candidate or "created-artifact"


def _cmd_create_skill(args) -> int:
    """`pedacito create-skill`: write, audit, evaluate and maybe reload one
    validated Creator Mode artifact. Validation errors exit 2 without a
    traceback; no model or config is required.
    """
    from dataclasses import asdict
    from .. import creator as creator_mod, safety, security

    kind = str(getattr(args, "kind", "skill") or "skill")
    scope = str(getattr(args, "scope", "project") or "project")
    prompt = str(getattr(args, "prompt", "") or "").strip()
    from_chat = bool(getattr(args, "from_chat", False))
    if from_chat and not prompt:
        stdin = getattr(sys, "stdin", None)
        if stdin is not None and not stdin.isatty():
            try:
                prompt = stdin.read(65_537).strip()
            except OSError as exc:
                print(safety.redact(f"could not read stdin: {exc}"),
                      file=sys.stderr)
                return 2
            if len(prompt) > 65_536:
                print("create-skill: piped prompt is larger than 64 KiB",
                      file=sys.stderr)
                return 2
        else:
            print("create-skill: --from-chat needs --prompt TEXT or piped "
                  "stdin (an interactive terminal cannot answer here)",
                  file=sys.stderr)
            return 2
    name = getattr(args, "name", None)
    if not name:
        if not prompt:
            print("create-skill: NAME is required", file=sys.stderr)
            return 2
        name = _creator_name_from_prompt(prompt)
    root = Path(getattr(args, "root", None) or Path.cwd())
    description = next((line.strip() for line in prompt.splitlines()
                        if line.strip()), f"Created {kind} {name}")
    body = prompt or description
    try:
        artifact = creator_mod.scaffold_artifact(
            root,
            kind=kind,
            name=str(name),
            description=description,
            body=body,
            scope=scope,
            dry_run=bool(getattr(args, "dry_run", False)),
        )
    except (creator_mod.CreatorError, ValueError, OSError,
            security.SecurityError) as exc:
        print(safety.redact(str(exc)), file=sys.stderr)
        return 2

    as_json = bool(getattr(args, "json", False))
    if as_json:
        payload = asdict(artifact)
        payload["target_path"] = artifact.target_path.as_posix()
        payload["package_dir"] = artifact.package_dir.as_posix()
        print(safety.redact(json.dumps(payload, default=str,
                                       ensure_ascii=False)))
        return 0
    verb = "Would create" if getattr(args, "dry_run", False) else "Created"
    print(f"{verb} {artifact.kind} {artifact.name} at "
          f"{artifact.target_path}")
    for relative in artifact.files_written:
        print(f"  {relative}")
    for warning in artifact.warnings:
        print("  ! " + safety.redact(warning))
    if artifact.requires_trust:
        print(f"  Next: pdc trust --package {artifact.name} (never "
              "auto-trusted or auto-executed)")
    elif artifact.reloaded:
        print("  Reloaded prompt-only package metadata.")
    return 0


def _cmd_pkg(args) -> int:
    from dataclasses import asdict
    from .. import packages as packages_mod, safety, security
    from ..config import ConfigError
    action = args.action
    if action in ("search", "registry"):
        return _cmd_pkg_registry(args)
    root = getattr(args, "root", None)
    scope = getattr(args, "scope", "user")
    try:
        if action == "eval":
            report = packages_mod.eval_package(
                args.target,
                root=Path(root).expanduser() if root else None,
                cfg=None if args.offline else _light_config(args),
                offline=bool(args.offline),
                task_ids=tuple(getattr(args, "tasks", ()) or ()))
            payload = asdict(report)
            if args.json:
                print(safety.redact(json.dumps(payload, default=str)))
            else:
                print(f"{report.package_name} {report.version} "
                      f"[{report.mode}]: {report.verdict}; "
                      f"prompt tokens {report.baseline_prompt_tokens} -> "
                      f"{report.package_prompt_tokens} "
                      f"({report.token_delta:+d}); triggers "
                      f"{report.trigger_hits}/{report.trigger_total}")
                for note in report.notes:
                    print(f"- {note}")
            return 0 if report.verdict != "fail" else 1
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
            result = _install_package_or_registry(args, scope, root, packages_mod)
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
    except (OSError, ValueError, security.SecurityError, ConfigError) as exc:
        print(safety.redact(str(exc)), file=sys.stderr)
        return 2


def _cmd_tests(args) -> int:
    """`pedacito tests`: the detected test command and, for given files, the
    tests a change to them can break."""
    from .. import testsel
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

    from .. import evalrun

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


def _cmd_bench_scorecard(args) -> int:
    """`pedacito bench --scorecard`: the stratified multi-language scorecard
    (WP-5205). --dry-run prints the tier/language plan offline without a
    model or any write; a real run measures the active model's tier across
    the selected languages' rubrics and writes --out (default scorecard.json).
    Exit 0 ok, 1 model error, 2 usage/selection/schema error."""
    import json

    from .. import scorecard

    if str(args.benchmark or "").strip() or getattr(args, "bench_args", None):
        print(i18n.t("cli.bench.scorecard.no_id"), file=sys.stderr)
        return 2
    try:
        tiers = scorecard.parse_selection(
            getattr(args, "tiers", ""), scorecard.SCORECARD_TIERS, "tier")
        languages = scorecard.parse_selection(
            getattr(args, "languages", ""), scorecard.SCORECARD_LANGUAGES,
            "language")
    except scorecard.ScorecardError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if getattr(args, "dry_run", False):
        cfg = _light_config(args)
        data = scorecard.plan_scorecard(
            tiers, languages, model=str(getattr(cfg, "model", "") or ""),
            active_tier=scorecard.scorecard_tier(cfg))
        print(i18n.t("cli.bench.scorecard.dry_run_note"), file=sys.stderr)
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            print(scorecard.render_scorecard_markdown(data), end="")
        return 0

    out = Path(getattr(args, "out", None) or "scorecard.json")
    try:
        cfg = _config(args)
        from .. import llm as llm_mod
        client = llm_mod.LLMClient(cfg)

        def log(line: str) -> None:
            print(line, file=sys.stderr, flush=True)

        data = scorecard.run_scorecard(cfg, client, tiers=tiers,
                                       languages=languages, log=log)
        scorecard.write_scorecard(out, data)
    except scorecard.ScorecardError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except LLMError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(scorecard.render_scorecard_markdown(data), end="")
    print(i18n.t("cli.bench.scorecard.written", path=out.as_posix()),
          file=sys.stderr)
    return 0


def _cmd_bench_submit(args) -> int:
    """`pedacito bench submit`: build, validate, redact and write one open
    leaderboard entry, or render a cross-harness comparison table."""
    import json

    from .. import leaderboard

    from_run = getattr(args, "from_run", None)
    imported = getattr(args, "import_harness", None)
    if bool(from_run) == bool(imported):
        print(i18n.t("cli.bench.submit.usage"), file=sys.stderr)
        return 2

    entries = []
    try:
        if imported:
            name, path = imported
            entries = [leaderboard.import_external_report(name, Path(path))]
        else:
            path = Path(str(from_run)).expanduser()
            try:
                payload = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                print(i18n.t("cli.bench.submit.unreadable", path=str(path),
                             error=str(exc)), file=sys.stderr)
                return 2
            entries = _entries_from_submit_payload(payload, args, leaderboard)
    except ValueError as exc:
        print(i18n.t("cli.bench.submit.invalid", errors=str(exc)),
              file=sys.stderr)
        return 2

    if not entries:
        print(i18n.t("cli.bench.submit.no_entries"), file=sys.stderr)
        return 2
    for entry in entries:
        ok, errors = leaderboard.validate_submission(entry.to_dict())
        if not ok:
            print(i18n.t("cli.bench.submit.invalid",
                         errors="; ".join(errors)), file=sys.stderr)
            return 2

    if getattr(args, "table", False):
        redacted_entries = []
        redacted_payloads = []
        try:
            for entry in entries:
                r_entry, r_payload, _text = leaderboard.redact_submission(entry)
                redacted_entries.append(r_entry)
                redacted_payloads.append(r_payload)
        except ValueError as exc:
            print(i18n.t("cli.bench.submit.secret", message=str(exc)),
                  file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(redacted_payloads, indent=2, ensure_ascii=False))
        else:
            print(leaderboard.render_leaderboard_table(redacted_entries))
        return 0

    if len(entries) != 1:
        print(i18n.t("cli.bench.submit.one_entry"), file=sys.stderr)
        return 2
    out = Path(getattr(args, "out", None) or "leaderboard_submission.json")
    try:
        written = leaderboard.write_submission(entries[0], out)
    except ValueError as exc:
        print(i18n.t("cli.bench.submit.secret", message=str(exc)),
              file=sys.stderr)
        return 2
    except OSError as exc:
        print(i18n.t("cli.bench.submit.unreadable", path=str(out),
                     error=str(exc)), file=sys.stderr)
        return 2
    if args.json:
        print(written.read_text(encoding="utf-8").rstrip("\n"))
    print(i18n.t("cli.bench.submit.written", path=written.as_posix()),
          file=sys.stderr)
    return 0


def _entries_from_submit_payload(payload, args, leaderboard):
    """Turn a stored BenchmarkResult, report, entry or entry list into entries."""
    from dataclasses import fields

    names = {field.name for field in fields(leaderboard.LeaderboardEntry)}

    def as_entry(data):
        if not isinstance(data, dict) or not names <= set(data):
            return None
        ok, _errors = leaderboard.validate_submission(data)
        return leaderboard.LeaderboardEntry(
            **{name: data[name] for name in names}) if ok else None

    if isinstance(payload, list):
        direct = [as_entry(item) for item in payload]
        if direct and all(item is not None for item in direct):
            return direct
        results = [item for item in payload if isinstance(item, dict)]
        return [_build_submit_entry(results, {}, args, leaderboard)]

    if not isinstance(payload, dict):
        raise ValueError("run file must contain a JSON object or array")

    for key in ("entries", "submissions", "leaderboard"):
        value = payload.get(key)
        if isinstance(value, list) and value:
            direct = [as_entry(item) for item in value]
            if direct and all(item is not None for item in direct):
                return direct

    direct = as_entry(payload)
    if direct is not None:
        return [direct]

    results = payload.get("results")
    if not isinstance(results, list):
        results = [payload]
    return [_build_submit_entry(results, payload, args, leaderboard)]


def _build_submit_entry(results, meta, args, leaderboard):
    model_id = (str(getattr(args, "model_id", "") or "").strip()
                or str(meta.get("model") or meta.get("model_id") or ""))
    harness = str(meta.get("harness") or "pedacito")
    return leaderboard.build_submission(
        [row for row in results if isinstance(row, dict)],
        model_id=model_id or "unknown",
        quantization=str(getattr(args, "quantization", "") or
                         meta.get("quantization") or ""),
        gpu_name=str(getattr(args, "gpu_name", "") or
                     meta.get("gpu_name") or ""),
        vram_gb=float(getattr(args, "vram_gb", 0.0) or
                      meta.get("vram_gb") or 0.0),
        harness=harness,
        harness_version=str(getattr(args, "harness_version", "") or
                            meta.get("harness_version") or ""),
        benchmark_suite=str(getattr(args, "benchmark_suite", "") or
                            meta.get("benchmark_suite") or
                            "pedacito-core"))


def _cmd_bench_economy(args) -> int:
    """`pedacito bench economy`: the offline WP-9306 economy benchmark
    readiness comparator (frozen manifest + seeded schedule + deterministic
    simulated arms + wp9306.report.v1).

    Strictly model-free: no config load, no model server, no live hosted run
    and no paid probe. Simulated arm labels can never establish historical
    results and simulated evidence always yields adoption_eligible=false."""
    import json

    from .. import economy_benchmark

    out_dir = str(getattr(args, "out_dir", "") or "").strip()
    try:
        result = economy_benchmark.economy_readiness(
            base_dir=Path(out_dir).expanduser() if out_dir else None,
            candidate_sha=str(getattr(args, "candidate_sha", "") or ""),
            baseline_identity=str(getattr(args, "baseline_identity", "") or ""),
            seed=economy_benchmark.DEFAULT_SEED,
            repetitions=economy_benchmark.DEFAULT_REPETITIONS,
            cap_usd=str(getattr(args, "cap_usd", "0") or "0"))
    except ValueError as exc:
        print(f"Economy benchmark manifest error: {exc}", file=sys.stderr)
        return 2
    report = result["report"]
    if getattr(args, "json", False):
        print(json.dumps({"manifest": result["manifest"],
                          "schedule_entries": result["schedule_entries"],
                          "trials": result["trials"],
                          "report": report,
                          "grading_isolation": result["grading_isolation"],
                          "exports": result["exports"]},
                         indent=2, ensure_ascii=False, default=str))
    else:
        print(economy_benchmark.render_report(report))
        print(f"\nschedule entries: {result['schedule_entries']}; "
              f"trials: {result['trials']}")
        for name, path in (result.get("exports") or {}).items():
            print(f"export[{name}]: {path}")
    print("\nOffline readiness only: simulated arms never establish "
          "historical results or enable adoption; live hosted comparisons "
          "remain unrun pending explicit authorization.", file=sys.stderr)
    viability = str(report.get("viability") or "")
    return 0 if viability in ("viable", "inconclusive") else 1


def _cmd_bench_intelligence(args) -> int:
    """`pedacito bench intelligence`: the offline-first real-world WP-9803
    Intelligence, Speed & Cost suite.

    Hosted profiles/endpoints refuse cleanly (exit 2, zero live calls) unless
    BOTH --allow-hosted and a finite --max-cost > 0 are passed. Local and
    loopback profiles run fully offline; exports are sanitized JSON/Markdown.
    """
    import json

    from .. import bench_intelligence, fileio, safety, security

    if getattr(args, "bench_args", None):
        print("`bench intelligence` takes options only; unexpected "
              f"positional arguments: {' '.join(map(str, args.bench_args))}",
              file=sys.stderr)
        return 2
    try:
        selected = bench_intelligence.normalize_task_ids(
            getattr(args, "tasks", None))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if getattr(args, "list", False):
        rows = bench_intelligence.list_intelligence_tasks()
        if args.json:
            print(json.dumps(bench_intelligence.sanitize_report(
                {"tasks": rows}), indent=2, ensure_ascii=False))
        else:
            for row in rows:
                print(f"{row['id']}  [{row['category']}]  {row['title']}")
                print(f"  {row['description']}")
        return 0
    current_root = _bench_current_root(args)
    out_dir = None
    if getattr(args, "out_dir", None):
        out_dir = Path(args.out_dir).expanduser()
        if out_dir.exists() and not out_dir.is_dir():
            print(f"--dir/--out-dir is not a directory: {out_dir}",
                  file=sys.stderr)
            return 2
    profile = str(getattr(args, "profile", "") or "").strip()
    allow_hosted = bool(getattr(args, "allow_hosted", False))
    max_cost = getattr(args, "max_cost", None)
    try:
        cfg = _light_config(args)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    # The shared --url/--model flags are normally applied by _config(); apply
    # them here without auto-probing a local model before the cold-load timer.
    if getattr(args, "url", None):
        cfg.base_url = args.url
        cfg.sources["base_url"] = "--url"
        # An explicit endpoint override must re-derive the local/hosted
        # classification: otherwise a hosted default profile keeps
        # active_tier="hosted" on a loopback --url (skipping local cold-load
        # warmup), and a local default profile could keep tier="small" on a
        # hosted --url.
        try:
            from ..config import _endpoint_is_local
            _local_override = bool(_endpoint_is_local(cfg.base_url, ""))
        except Exception:
            _local_override = False
        if _local_override:
            cfg.active_tier = ""
            cfg.tier = ""
            cfg._hosted_server = False
            cfg.provider = ""
        else:
            cfg.active_tier = "hosted"
            cfg._hosted_server = True
    if getattr(args, "model", None):
        cfg.model = args.model
        cfg.sources["model"] = "--model"
    if max_cost is not None:
        cfg.max_cost = max_cost
        cfg.sources["max_cost"] = "--max-cost"
    allowed, reason = bench_intelligence.hosted_guard(
        profile, cfg, allow_hosted, max_cost)
    if not allowed:
        print(f"Refused: {reason}", file=sys.stderr)
        return 2

    # Validate --export BEFORE creating a client or spending billable hosted
    # calls, so a malformed/unsafe target refuses with zero model calls.
    export_raw = getattr(args, "export", None)
    export_target = None
    export_fmt = ""
    if export_raw:
        raw_path = Path(str(export_raw)).expanduser()
        suffix = raw_path.suffix.lower()
        if suffix not in (".json", ".md"):
            print("--export path must end with .json or .md", file=sys.stderr)
            return 2
        try:
            ref_root = Path(current_root).resolve()
            if raw_path.is_absolute():
                export_target = raw_path.resolve()
            else:
                export_target = security.resolve_safe_path(ref_root, raw_path)
        except (security.SecurityError, OSError, ValueError) as exc:
            print(f"--export refused: {safety.redact(str(exc))}",
                  file=sys.stderr)
            return 2
        try:
            rel = (export_target.relative_to(ref_root).as_posix()
                   if export_target.is_relative_to(ref_root)
                   else str(export_target))
        except (OSError, ValueError):
            rel = str(export_target)
        allowed_write, message = security.check_sensitive_write(
            ref_root, rel, action="write")
        if not allowed_write:
            print(message, file=sys.stderr)
            return 2
        if export_target.is_dir():
            print(f"--export target is a directory: {export_target}",
                  file=sys.stderr)
            return 2
        export_fmt = "json" if suffix == ".json" else "md"

    from ..llm import LLMClient

    def log(line: str) -> None:
        print(line, file=sys.stderr, flush=True)

    try:
        client = LLMClient(cfg)
    except Exception as exc:
        print(f"Could not create model client: {safety.redact(str(exc))}",
              file=sys.stderr)
        return 2
    try:
        result = bench_intelligence.run_intelligence_benchmark(
            profile=profile, tasks=selected, cfg=cfg, root=current_root,
            client=client, allow_hosted=allow_hosted, max_cost=max_cost,
            log=log, out_dir=out_dir)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"Intelligence benchmark error: "
              f"{safety.redact(str(exc))}", file=sys.stderr)
        return 1
    if result.get("refused"):
        print(f"Refused: {result.get('detail') or result.get('guard', {}).get('reason', '')}",
              file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(bench_intelligence.sanitize_intelligence_report(result, "json"),
              end="")
    else:
        print(bench_intelligence.render_intelligence_markdown(result), end="")
    if export_target is not None:
        content = bench_intelligence.sanitize_intelligence_report(
            result, export_fmt)
        try:
            fileio.write(export_target, content, fileio.TextStyle())
        except OSError as exc:
            print(f"Could not write export: {safety.redact(str(exc))}",
                  file=sys.stderr)
            return 1
        print(f"Sanitized intelligence report written: {export_target}",
              file=sys.stderr)
    if getattr(args, "strict", False) and not result.get("ok"):
        return 1
    return 0


def _cmd_bench_cost(args) -> int:
    """`pedacito bench cost`: WP-9804 real-world vs advertised cost benchmark.

    Runs deterministic recorded/loopback fixtures with zero provider network
    calls. Hosted profiles require --allow-hosted AND a finite --max-cost > 0;
    refusal or an over-cap projection exits nonzero with 0 sends.
    """
    import json

    from .. import economy_benchmark, safety

    if getattr(args, "bench_args", None):
        print("`bench cost` takes options only; unexpected positional "
              f"arguments: {' '.join(map(str, args.bench_args))}",
              file=sys.stderr)
        return 2
    fmt = str(getattr(args, "format", "text") or "text").strip().lower()
    if fmt not in ("text", "json", "csv"):
        print("--format must be text, json or csv", file=sys.stderr)
        return 2
    profile = str(getattr(args, "profile", "") or "").strip()
    allow_hosted = bool(getattr(args, "allow_hosted", False))
    max_cost = getattr(args, "max_cost", None)
    fixture_arg = getattr(args, "fixture", None)
    try:
        fixtures = economy_benchmark.normalize_cost_fixtures(fixture_arg)
    except ValueError as exc:
        print(f"Cost benchmark fixture error: {exc}", file=sys.stderr)
        return 2
    try:
        cfg = _light_config(args)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "url", None):
        cfg.base_url = args.url
        cfg.sources["base_url"] = "--url"
        try:
            from ..config import _endpoint_is_local
            _local_override = bool(_endpoint_is_local(cfg.base_url, ""))
        except Exception:
            _local_override = False
        if _local_override:
            cfg.active_tier = ""
            cfg.tier = ""
            cfg._hosted_server = False
            cfg.provider = ""
        else:
            cfg.active_tier = "hosted"
            cfg._hosted_server = True
    if getattr(args, "model", None):
        cfg.model = args.model
        cfg.sources["model"] = "--model"
    if max_cost is not None:
        cfg.max_cost = max_cost
        cfg.sources["max_cost"] = "--max-cost"
    try:
        result = economy_benchmark.run_cost_benchmark(
            profile=profile, fixture=fixtures, cfg=cfg,
            allow_hosted=allow_hosted, max_cost=max_cost, persist=True)
    except ValueError as exc:
        print(f"Cost benchmark error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"Cost benchmark error: {safety.redact(str(exc))}",
              file=sys.stderr)
        return 1
    if result.get("refused"):
        detail = str(result.get("detail")
                     or (result.get("guard") or {}).get("reason") or "")
        print(f"Refused: {detail}", file=sys.stderr)
        print("sends: 0  live_calls: 0", file=sys.stderr)
        if fmt == "json":
            print(json.dumps(result, indent=2, ensure_ascii=False,
                             default=str))
        return 2
    export_raw = getattr(args, "export", None)
    export_target = None
    if export_raw:
        target = Path(str(export_raw)).expanduser()
        if target.exists() and target.is_dir():
            print(f"--export target is a directory: {target}",
                  file=sys.stderr)
            return 2
        export_target = target
    if export_target is not None:
        try:
            economy_benchmark.export_cost_report(
                result, export_target, fmt=fmt)
        except (OSError, ValueError) as exc:
            print(f"Could not write export: {safety.redact(str(exc))}",
                  file=sys.stderr)
            return 1
        print(f"Cost benchmark export written: {export_target}",
              file=sys.stderr)
        return 0
    if fmt == "json":
        print(economy_benchmark.render_cost_json(result))
    elif fmt == "csv":
        print(economy_benchmark.render_cost_csv(result), end="")
    else:
        print(economy_benchmark.render_cost_text(result))
    return 0


def _cmd_bench(args) -> int:
    """`pedacito bench`: run the built-in diagnostic benchmarks and holdout."""
    import json

    from .. import benchmarks

    # WP-9306 §5: `bench economy` is the offline economy benchmark-readiness
    # comparator. It exits through a model-free path BEFORE any normal bench
    # execution: no config load, no model server, no live runs. There is no
    # live-run switch here without separate authorization.
    if str(args.benchmark or "").strip() == "economy":
        return _cmd_bench_economy(args)
    if str(args.benchmark or "").strip() == "intelligence":
        return _cmd_bench_intelligence(args)
    if str(args.benchmark or "").strip() == "cost":
        return _cmd_bench_cost(args)
    wanted_compare = str(args.benchmark or "").strip() == "compare"
    if wanted_compare:
        return _cmd_bench_compare(args)
    if str(args.benchmark or "").strip() == "submit":
        return _cmd_bench_submit(args)
    if getattr(args, "scorecard", False):
        return _cmd_bench_scorecard(args)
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
    from .. import webcheck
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
    from .. import domcheck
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
        print("no DOM problems found (page loaded cleanly)")
        return 0
    for f in res.findings:
        print(f)
    errs = sum(1 for f in res.findings if f.severity == "error")
    print(f"{len(res.findings)} finding(s), {errs} error(s); "
          "re-run after fixing to confirm")
    return 1 if errs else 0


def _visual_cli_path(root, value):
    """Resolve a CLI visual-debug path safely against ``root``."""
    raw = str(value or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path
    try:
        from .. import security
        return security.resolve_safe_path(root, path)
    except Exception:
        return (Path(root) / path).resolve()


def _cmd_visual(args) -> int:
    """`pdc visual capture|replay`: on-demand visual debugging.

    `capture URL` captures one selected DOM element (selector, outerHTML
    excerpt, computed styles, bounding box, real viewport geometry, PNG
    screenshot, console/network errors) through the PolicyEngine and
    browser_eval_hosts gates, union-redacting everything before output/save.
    `replay CAPTURE_JSON` re-captures the saved step at the (optional)
    overridden viewport/selector and reports the before/after comparison, or
    compares a stored `--after` capture without launching a browser.
    """
    from .. import visual_debug as vd

    action = str(getattr(args, "visual_action", "") or "").strip().lower()
    root = _root(args)
    try:
        cfg = _light_config(args)
    except Exception:
        raise
    want_json = bool(getattr(args, "json", False))
    headless = getattr(args, "headless", None)
    viewport = None
    if getattr(args, "viewport", None):
        try:
            viewport = vd.parse_viewport(getattr(args, "viewport"))
        except ValueError as exc:
            msg = f"visual {action}: {exc}"
            print(msg, file=sys.stderr)
            if want_json:
                print(json.dumps({"ok": False, "error": msg,
                                  "detail": msg}, ensure_ascii=False))
            return 2

    if action == "capture":
        url = str(getattr(args, "url", "") or "").strip()
        selector_opt = getattr(args, "selector_opt", None)
        selector = (str(selector_opt) if selector_opt is not None
                    else str(getattr(args, "selector", "") or ""))
        out_value = getattr(args, "out", None)
        out_path = (_visual_cli_path(root, out_value)
                    if out_value else None)
        result = vd.capture_visual(
            url, selector=selector or None, viewport=viewport,
            actions=getattr(args, "actions", "") or "",
            wait=(getattr(args, "wait", None)
                  if getattr(args, "wait", None) is not None else 0.5),
            out_png=out_path,
            timeout=(getattr(args, "timeout", None)
                     if getattr(args, "timeout", None) is not None else 20),
            cfg=cfg, root=root, headless=headless)
        if not result.get("ok"):
            msg = str(result.get("error") or "visual capture failed")
            print(f"visual capture: {msg}", file=sys.stderr)
            if want_json:
                print(json.dumps({"ok": False, "error": msg, "detail": msg,
                                  "denied": bool(result.get("denied"))},
                                 ensure_ascii=False))
            return 2
        capture = dict(result.get("capture") or {})
        payload = {
            "ok": True,
            **capture,
            "capture": capture,
            "artifact": capture,
            "action": "capture",
            "redacted": bool(capture.get("redacted", True)),
        }
        saved = ""
        save_value = getattr(args, "save", None)
        if save_value:
            save_path = _visual_cli_path(root, save_value)
            try:
                save_path.parent.mkdir(parents=True, exist_ok=True)
                save_path.write_text(
                    json.dumps(capture, ensure_ascii=False, indent=2,
                               default=str) + "\n", encoding="utf-8")
            except OSError as exc:
                msg = f"visual capture: cannot save capture: {exc}"
                print(msg, file=sys.stderr)
                if want_json:
                    print(json.dumps({"ok": False, "error": msg}))
                return 2
            saved = str(save_path)
            payload["saved"] = saved
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2,
                             default=str))
            return 0
        print(f"visual capture: {capture.get('url', url)} "
              f"[{capture.get('selector') or 'body'}]")
        if capture.get("title"):
            print(f"  title: {capture['title']}")
        box = capture.get("bounding_box") or {}
        vp = capture.get("viewport") or {}
        print("  viewport: {vw}x{vh} bbox: x={x} y={y} w={w} h={h}".format(
            vw=vp.get("width"), vh=vp.get("height"), x=box.get("x"),
            y=box.get("y"), w=box.get("width"), h=box.get("height")))
        overflow = capture.get("overflow") or {}
        if overflow:
            print("  overflow: horizontal={h} vertical={v} amount={a} "
                  "clipped={c}".format(
                      h=overflow.get("horizontal"),
                      v=overflow.get("vertical"),
                      a=overflow.get("amount"),
                      c=overflow.get("clipped")))
        print(f"  console errors: {len(capture.get('console_errors') or [])} "
              f"network errors: {len(capture.get('network_errors') or [])}")
        shot_path = (capture.get("screenshot") or {}).get("path") or ""
        if shot_path:
            print(f"  screenshot: {shot_path}")
        print(f"  redacted: {bool(capture.get('redacted', True))}")
        if saved:
            print(f"  saved: {saved}")
        return 0

    if action == "replay":
        before_raw = getattr(args, "before", None)
        capture_file = getattr(args, "capture_json", None)
        before = None
        if before_raw:
            before_path = _visual_cli_path(root, before_raw)
            try:
                before = json.loads(
                    Path(before_path).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                msg = f"visual replay: cannot read --before: {exc}"
                print(msg, file=sys.stderr)
                if want_json:
                    print(json.dumps({"ok": False, "error": msg}))
                return 2
        elif capture_file:
            try:
                if str(capture_file) == "-":
                    text = sys.stdin.read() if sys.stdin is not None else ""
                else:
                    path = _visual_cli_path(root, capture_file)
                    text = Path(path).read_text(encoding="utf-8")
                before = json.loads(text)
            except (OSError, ValueError, AttributeError) as exc:
                msg = f"visual replay: cannot read capture JSON: {exc}"
                print(msg, file=sys.stderr)
                if want_json:
                    print(json.dumps({"ok": False, "error": msg}))
                return 2
        if before is None:
            msg = ("visual replay: capture JSON path (or --before FILE) is "
                   "required")
            print(msg, file=sys.stderr)
            if want_json:
                print(json.dumps({"ok": False, "error": msg}))
            return 2
        after = None
        after_value = getattr(args, "after", None)
        if after_value:
            after_path = _visual_cli_path(root, after_value)
            try:
                after = json.loads(
                    Path(after_path).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                msg = f"visual replay: cannot read --after: {exc}"
                print(msg, file=sys.stderr)
                if want_json:
                    print(json.dumps({"ok": False, "error": msg}))
                return 2
        out_value = getattr(args, "out", None)
        out_path = _visual_cli_path(root, out_value) if out_value else None
        action_override = getattr(args, "actions", "") or None
        result = vd.replay_visual_capture(
            before, after, cfg=cfg, root=root, viewport=viewport,
            selector=getattr(args, "selector", None),
            actions=action_override,
            wait=getattr(args, "wait", None),
            out_png=out_path,
            timeout=(getattr(args, "timeout", None)
                     if getattr(args, "timeout", None) is not None else 20),
            headless=headless)
        if not result.get("ok"):
            msg = str(result.get("error") or "visual replay failed")
            print(f"visual replay: {msg}", file=sys.stderr)
            if want_json:
                print(json.dumps({"ok": False, "error": msg, "detail": msg,
                                  "denied": bool(result.get("denied"))},
                                 ensure_ascii=False))
            return 2
        payload = dict(result)
        payload["ok"] = True
        payload["action"] = "replay"
        comp = payload.get("comparison") or {}
        changed_areas = []
        if (comp.get("geometry") or {}).get("changed"):
            changed_areas.append("geometry")
        if (comp.get("viewport") or {}).get("changed"):
            changed_areas.append("viewport")
        if comp.get("overflow_resolved"):
            changed_areas.append("overflow")
        for key in ("console_errors", "network_errors"):
            if (comp.get(key) or {}).get("changed"):
                changed_areas.append(key)
        if (comp.get("screenshots") or {}).get("changed"):
            changed_areas.append("screenshots")
        payload["changed_areas"] = changed_areas
        saved = ""
        save_value = getattr(args, "save", None)
        if save_value:
            save_path = _visual_cli_path(root, save_value)
            try:
                save_path.parent.mkdir(parents=True, exist_ok=True)
                save_path.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2,
                               default=str) + "\n", encoding="utf-8")
            except OSError as exc:
                msg = f"visual replay: cannot save comparison: {exc}"
                print(msg, file=sys.stderr)
                if want_json:
                    print(json.dumps({"ok": False, "error": msg}))
                return 2
            saved = str(save_path)
            payload["saved"] = saved
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2,
                             default=str))
            return 0
        print(f"visual replay: status={payload.get('status')} "
              f"resolved={str(bool(payload.get('resolved'))).lower()} "
              f"replayed={str(bool(payload.get('replayed'))).lower()}")
        print("  changed areas: " + (", ".join(changed_areas)
                                     if changed_areas else "none"))
        issues = payload.get("issues") or {}
        for label in ("before", "after"):
            items = issues.get(label) or []
            print(f"  issues {label}: "
                  + (", ".join(str(item) for item in items) or "none"))
        screenshots = payload.get("screenshots") or {}
        print("  screenshots changed: "
              + str(bool(screenshots.get("changed"))).lower())
        if saved:
            print(f"  saved: {saved}")
        return 0

    print(f"visual: unknown action {action!r}", file=sys.stderr)
    return 2


def _cmd_skills(args) -> int:
    """`pedacito skills`: list, show, add, draft, override or rm skills.

    list (default) prints every skill with its scope badge and WP-9802 gate
    status (Active / Compact variant / Gated (reason)); show prints one
    skill's triggers and body; add writes a custom skill from flags; draft
    asks the active model to write one from a sentence; override persists a
    per-profile enable/clear override strictly inside [profiles.<name>]; rm
    deletes a custom skill (built-ins are immutable). --global targets the
    user library."""
    from .. import skills
    words = list(getattr(args, "words", []) or [])
    action = "list"
    skill_actions = ("list", "show", "add", "create", "draft", "rm",
                     "delete", "doctor", "override")
    if words and words[0].lower() in skill_actions:
        action = words.pop(0).lower()
    name, prompt = "", ""
    if action in ("show", "add", "create", "rm", "delete", "override"):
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
    try:
        # Skills commands are read-mostly (override edits only the chosen
        # profile key): do not append the config-upgrade template as a side
        # effect of listing or overriding.
        cfg = load_config(
            root=root, explicit=getattr(args, "config", None),
            profile=getattr(args, "profile", None),
            require_hardware=False, warn_budgets=False,
            upgrade_user_config=False)
        if getattr(args, "safe_mode", False):
            from ..config import apply_safe_mode
            apply_safe_mode(cfg)
    except TypeError:
        cfg = _light_config(args)

    if action == "doctor":
        from dataclasses import asdict
        report = skills.skill_doctor(root, cfg)
        payload = asdict(report)
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(f"Skill doctor: {len(report.entries)} skills, "
                  f"{report.total_tokens} tokens (budget "
                  f"~{report.active_budget_tokens}).")
            for entry in report.entries:
                print(f"{entry.name} [{entry.scope}]: {entry.tokens} tokens; "
                      f"{entry.trigger_count} triggers; last "
                      f"{entry.last_triggered_at or 'never'}"
                      f"{'; warnings: ' + ', '.join(entry.warnings) if entry.warnings else ''}")
        return 0

    if action == "list":
        rows = skills.list_skills(root, cfg)
        if getattr(args, "json", False):
            print(json.dumps(rows, ensure_ascii=False))
            return 0
        for row in rows:
            if row.get("overridden"):
                status = "Active (override)"
            elif row.get("state") == "compact":
                status = "Compact variant"
            elif row.get("state") == "gated":
                status = f"Gated ({row.get('reason') or 'gated'})"
            else:
                status = "Active"
            print(f"{row['name']:<28} [{row['scope']:<7}] "
                  f"{status:<42} {row['description']}")
        return 0

    if action == "override":
        enable_flag = bool(getattr(args, "enable", False))
        clear_flag = bool(getattr(args, "clear", False))
        if enable_flag == clear_flag:
            print("skills override: pass exactly one of --enable or --clear",
                  file=sys.stderr)
            return 2
        profile_name = str(
            getattr(args, "profile", None)
            or getattr(cfg, "active_profile", "") or "").strip()
        if not profile_name:
            print("skills override: no active profile (pass --profile NAME)",
                  file=sys.stderr)
            return 2
        known_profiles = getattr(cfg, "profiles", None) or {}
        if isinstance(known_profiles, dict) and known_profiles \
                and profile_name not in known_profiles:
            print(f"skills override: unknown profile '{profile_name}'",
                  file=sys.stderr)
            return 2
        key = name.strip().lower()
        if key not in skills._scan(root, cfg):
            print(f"skills override: unknown skill '{name}'", file=sys.stderr)
            return 2
        from .. import config as config_mod
        if getattr(args, "use_global", False):
            target = Path(config_mod.USER_CONFIG)
        elif getattr(args, "config", None):
            target = Path(str(args.config))
        else:
            target = Path(str(getattr(cfg, "_config_path", "")
                              or config_mod.USER_CONFIG))
        try:
            saved = skills.set_profile_skill_override(
                target, profile_name, key, enable_flag)
        except (ValueError, OSError) as exc:
            print(f"skills override: {exc}", file=sys.stderr)
            return 2
        verb = "Enabled" if enable_flag else "Cleared"
        print(f"{verb} skill '{key}' override for profile "
              f"'{profile_name}' (persisted to {saved}).")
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
    from .. import fileio, refactor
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
        from .. import policy as policy_mod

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
        # task, losing the rename's own baseline). Fail closed (W059): a
        # mutating rename must not write without a verified recovery point.
        try:
            checkpoints_mod.acquire_pre_run_checkpoint(
                root, f"baseline before rename {args.old} -> {args.new}",
                mode="manual",
                enabled=bool(getattr(cfg, "checkpoints", True)),
                require=True)
        except checkpoints_mod.CheckpointRequiredError as e:
            print(f"rename refused: {e}", file=sys.stderr)
            return 2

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
            from .. import index as index_mod
            from ..config import Config
            idx = index_mod.Index.load(root)
            if idx is not None:
                cfg = Config()
                cfg.log_events = False
                cfg.log_sessions = False
                # WP-9101: batched reindex + single incremental save_files().
                index_mod.reindex_files(idx, res["files_modified"], cfg)
                print(f"index refreshed in place: {len(res['files_modified'])} "
                      "file(s)")
        except Exception as e:                 # a stale index is not fatal
            print(f"index refresh skipped: {e}", file=sys.stderr)
        if state["dir"] is not None:
            print(f"\noriginals snapshotted under {state['dir']}; "
                  "`pedacito restore` undoes the rename.")
        checkpoints_mod.record_checkpoint(
            root, f"rename {args.old} -> {args.new}", mode="manual",
            enabled=bool(getattr(cfg, "checkpoints", True)),
            prefix="rename: post-run checkpoint",
            on_error=lambda message: print(
                f"rename: post-run checkpoint skipped: {message}",
                file=sys.stderr))
        _rename_docs_advisory(root, args.old)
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
    from .. import codemod as codemod_mod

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
    from .. import policy as policy_mod
    from .. import safety, security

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
        checkpoints_mod.acquire_pre_run_checkpoint(
            root, f"baseline before codemod {recipe}", mode="manual",
            enabled=bool(getattr(cfg, "checkpoints", True)),
            require=True)
    except checkpoints_mod.CheckpointRequiredError as exc:
        return _codemod_fail(str(exc), code=2)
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
            # WP-9101: batched reindex + single incremental save_files().
            touched = []
            for rel in result.changed:
                if (root / rel).is_file():
                    index_mod.reindex_file(live, rel, refresh, save=False)
                    touched.append(rel)
                else:
                    # move_file deletes its source; drop that entry instead
                    # of trying to re-index a path that no longer exists.
                    live.forget(rel)
                    touched.append(rel)
            live.save_files(touched)
            print(i18n.t("cli.codemod.index_refreshed",
                         count=len(result.changed)))
    except Exception as exc:                 # a stale index is not fatal
        print(i18n.t("cli.codemod.index_skipped", error=str(exc)),
              file=sys.stderr)
    checkpoints_mod.record_checkpoint(
        root, f"codemod {recipe}", mode="manual",
        enabled=bool(getattr(cfg, "checkpoints", True)),
        prefix="codemod checkpoint",
        on_error=lambda message: print(
            i18n.t("cli.codemod.checkpoint_skipped", error=message),
            file=sys.stderr))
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
    from .. import explain as explain_mod
    from .. import rpc as rpc_mod
    from .. import security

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

    def _ensure_lock():
        """Busy-check the project run lock for a mutating request: acquire and
        release immediately so a conflict surfaces as a clean refusal on the
        dispatch thread. The real hold is in `_rpc_run`, scoped to the request
        (WP-9009: an idle RPC/ACP session must not squat `run.lock` forever)."""
        try:
            workspace.acquire_lock(root)
        except workspace.ProjectBusy as e:
            raise SystemExit(str(e)) from e
        try:
            workspace.release_lock(root)
        except (OSError, ValueError, RuntimeError):
            pass

    def _rpc_run(task, apply=False, refine=False, plan=None,
                 execution_mode="", loop=""):
        s = server_box["s"]
        s.set_client(locals_ref["client"])
        cur = locals_ref["cfg"]
        mode, mode_error = rpc_mod._resolve_loop_override(
            {"execution_mode": execution_mode, "loop": loop})
        if mode_error:
            raise ValueError(mode_error)
        _missing = object()
        saved_mode = getattr(cur, "execution_mode", _missing)
        sources = getattr(cur, "sources", None)
        saved_source = (sources.get("execution_mode", _missing)
                        if isinstance(sources, dict) else _missing)
        if mode:
            cur.execution_mode = mode
            try:
                if not isinstance(getattr(cur, "sources", None), dict):
                    cur.sources = {}
                cur.sources["execution_mode"] = "rpc ask"
            except (AttributeError, TypeError, ValueError):
                pass
        # steer() pushes into the queue; the agent drains it at a step
        # boundary, which never rewrites sent history -> prompt cache safe
        cur._steer = s.steer_queue()
        locked = False
        try:
            if apply:
                try:
                    workspace.acquire_lock(root)
                    locked = True
                except workspace.ProjectBusy as e:
                    # A cross-process race between the busy-check and the hold
                    # (another pedacito grabbed the lock): fail this request.
                    raise RuntimeError(str(e)) from e
            tr = run(task, apply=apply, refine=refine, plan=plan)
            decision = getattr(cur, "_last_loop_decision", None)
            if decision is not None:
                try:
                    setattr(tr, "_loop_decision", decision)
                except Exception:
                    pass
            return tr
        finally:
            cur.__dict__.pop("_steer", None)
            if mode:
                try:
                    if saved_mode is _missing:
                        cur.__dict__.pop("execution_mode", None)
                    else:
                        cur.execution_mode = saved_mode
                    cur_sources = getattr(cur, "sources", None)
                    if isinstance(cur_sources, dict):
                        if saved_source is _missing:
                            cur_sources.pop("execution_mode", None)
                        else:
                            cur_sources["execution_mode"] = saved_source
                except (AttributeError, TypeError, ValueError):
                    pass
            if locked:
                try:
                    workspace.release_lock(root)
                except (OSError, ValueError, RuntimeError):
                    pass

    def _rpc_explain(question):
        server_box["s"].set_client(locals_ref["client"])
        return explain_mod.answer(locals_ref["agent"], question)

    def _rpc_consolidate():
        from .. import memory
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
        try:
            from ..config import resolve_execution_mode
            resolved_mode = resolve_execution_mode(cur)
        except Exception:
            resolved_mode = str(
                getattr(cur, "execution_mode", "auto") or "auto")
        out = {
            "pid": os.getpid(),
            "profile": cur.active_profile or "(none)",
            "model": cur.model,
            "tier": cur.active_tier,
            "scout": (str(getattr(cur, "scout_profile", "") or "").strip()
                      or roles.get("scout") or "(none)"),
            "steps": cur.max_steps,
            "execution_mode": str(
                getattr(cur, "execution_mode", "auto") or "auto"),
            "resolved_execution_mode": resolved_mode,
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
        from .. import acp as acp_mod

        def _acp_set_profile(ref):
            # ACP sessions are scoped: only this session's cloned cfg changes.
            from .. import session_ctx as _sctx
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
            from .. import session_ctx as _sctx
            sess = _sctx.current_session()
            cur = sess.cfg if sess is not None and sess.cfg is not None \
                else locals_ref["cfg"]
            cur.execution_mode = str(mode).strip().lower()
            return cur.execution_mode

        def _acp_set_images(images):
            from .. import session_ctx as _sctx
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
            base_cfg=locals_ref["cfg"],
            get_last_result=lambda: locals_ref.get("last_result"))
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


def _cmd_import(args) -> int:
    """Preview or explicitly apply a safe importer plan."""
    root = Path(args.project).expanduser().resolve()
    allow_suspicious = bool(
        getattr(args, "allow_suspicious_instructions", False))
    try:
        plan = importers_mod.plan_import(
            root, args.source,
            allow_suspicious_instructions=allow_suspicious)
        if args.apply:
            result = importers_mod.apply_import(
                root, plan, overwrite=args.overwrite,
                allow_suspicious_instructions=allow_suspicious)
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




def _cmd_doctor_bundle(args, cfg) -> int:
    """`pdc doctor --bundle [OUT_ZIP]`: write the redacted support archive."""
    from .. import export as export_mod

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


_PLACEHOLDER_API_KEYS = frozenset((
    "lm-studio", "ollama", "not-needed", "none", "local", "dummy", "empty",
))


def _is_placeholder_api_key(value) -> bool:
    """CFG-03: True for the built-in dummy keys local servers expect.

    LM Studio/Ollama accept any bearer token, and Pedacito's own default is
    ``api_key = "lm-studio"``. Flagging those as an inline secret was pure
    noise on a file with no secret in it; a real inline key (``sk-...``,
    ``AIza...``) is still reported.
    """
    return str(value or "").strip().strip("\"'").lower() \
        in _PLACEHOLDER_API_KEYS


def _plaintext_key_lint(cfg) -> list[str]:
    """WP-8106: warnings for plaintext inline ``api_key`` values.

    A literal key written in the config file (top level or a profile) is a
    secret at rest; ``api_key_env`` (an environment variable) or
    ``api_key_keyring`` (the OS keyring) keep it out of the file. Returns one
    warning per inline key, naming where it lives. CFG-03: the known local
    placeholders (``lm-studio``, ``ollama``, ``not-needed``, ...) are not
    secrets and are skipped.
    """
    warns: list[str] = []
    recommend = ("use api_key_env = \"VAR\" (read from the environment) or "
                 "api_key_keyring instead of a literal api_key")
    src = (getattr(cfg, "sources", None) or {}).get("api_key", "default")
    if str(getattr(cfg, "api_key", "") or "") \
            and not src.startswith("env") and "keyring" not in src \
            and not _is_placeholder_api_key(cfg.api_key):
        warns.append("api_key is stored inline (plaintext) in the config; "
                     + recommend)
    for name, body in (getattr(cfg, "profiles", None) or {}).items():
        if isinstance(body, dict) and str(body.get("api_key") or "") \
                and not _is_placeholder_api_key(body.get("api_key")):
            warns.append(f"[profiles.{name}] api_key is stored inline "
                         "(plaintext); " + recommend)
    return warns


def _cmd_config_keys(args, cfg) -> int:
    """`pdc config --keys` / `pdc config keys`: list, test and delete named
    credential slots (F-04 / WP-9012). Never prints a secret value -- only
    ``Keyring``, ``Env: VAR`` or ``Missing`` plus the billing mode."""
    from .. import secrets_store

    paths = [str(p) for p in (getattr(args, "paths", None) or [])
             if str(p) not in (".", "")]
    if paths and paths[0] == "keys":
        paths = paths[1:]
    action = paths[0] if paths else "list"
    cred_id = paths[1] if len(paths) > 1 else ""

    credentials = getattr(cfg, "credentials", None) or {}

    if action in ("list", "ls"):
        rows = secrets_store.list_named_credentials(credentials)
        if not rows:
            print("No named credential slots configured.")
            print("Add [credentials.<id>] tables to your user config, or store")
            print("a key in Settings -> Providers & API Keys.")
            ref = str(getattr(cfg, "api_key_ref", "") or "").strip()
            if ref:
                print(f"  (the active profile references {ref!r}, which is "
                      "not defined in [credentials].)")
            return 0
        width = max(len(r["id"]) for r in rows)
        for r in rows:
            if r["kind"] == "keyring":
                status = "Keyring"
            elif r["kind"] == "env":
                status = f"Env: {r['env']}"
            elif r["kind"] == "missing_env":
                status = f"Env: {r['env']} (unset)"
            else:
                status = "Missing"
            label = f"  ({r['label']})" if r.get("label") else ""
            print(f"  {r['id']:<{width}}  {status:<22}  "
                  f"billing={r.get('billing_mode') or 'payg'}{label}")
        return 0

    if action in ("test", "check"):
        if not cred_id:
            print("ERROR: name a credential to test, e.g. "
                  "`pdc config keys test deepseek:coding_plan`", file=sys.stderr)
            return 2
        spec = credentials.get(cred_id)
        if not isinstance(spec, dict):
            print(f"ERROR: no credential named {cred_id!r} in the user config.",
                  file=sys.stderr)
            return 2
        try:
            key = secrets_store.resolve_named_credential(cred_id, spec)
        except secrets_store.SecretStoreError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if not key:
            print(f"{cred_id}: Missing (no keyring value and no env var set).")
            return 1
        print(f"{cred_id}: OK -- the credential resolves (value hidden).")
        return 0

    if action in ("rm", "delete", "remove"):
        if not cred_id:
            print("ERROR: name a credential to delete, e.g. "
                  "`pdc config keys rm deepseek:coding_plan`", file=sys.stderr)
            return 2
        try:
            secrets_store.delete_named_credential(cred_id)
        except secrets_store.SecretStoreError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(f"Deleted the keyring secret for {cred_id!r} "
              "(the [credentials.<id>] table, if any, stays in the user config).")
        return 0

    print(f"ERROR: unknown action {action!r} (list, test, rm)", file=sys.stderr)
    return 2


def _model_cards_path() -> Path:
    return Path(config.USER_CONFIG).parent / "model_cards.json"


def _config_candidates(root: Path) -> list[Path]:
    paths: list[Path] = []
    project = find_project_config(root)
    if project is not None:
        paths.append(Path(project))
    paths.append(Path(config.USER_CONFIG))
    return [p for i, p in enumerate(paths)
            if p not in paths[:i]]


def _find_context_pin(text: str) -> tuple[str, str] | None:
    """(scope, profile) where context_tokens currently lives, or None."""
    try:
        flat, profiles = config_editor.validate_text(text)
    except ConfigError:
        return None
    if not isinstance(flat, dict):
        return None
    if not isinstance(profiles, dict):
        profiles = flat.get("profiles")
    if isinstance(profiles, dict):
        for name, body in profiles.items():
            if isinstance(body, dict) and "context_tokens" in body:
                return "profile", str(name)
    if "context_tokens" in flat:
        return "universal", ""
    return None


def _remove_stale_context_pin(root: Path, cfg) -> tuple[bool, str]:
    for path in _config_candidates(root):
        if not path.is_file():
            continue
        try:
            text = fileio.read_text(path)
        except OSError:
            continue
        found = _find_context_pin(text)
        if found is None:
            continue
        scope, profile = found
        try:
            updated = config_editor.set_values(
                text, removes=["context_tokens"],
                profile=(profile if scope == "profile" else None))
            fileio.write(path, updated)
        except (OSError, ConfigError, ValueError) as exc:
            return False, f"{path}: {exc}"
        return True, f"removed the stale context_tokens pin from {path}"
    return False, "no config file still carries a context_tokens pin"


def _fix_model_cards(root: Path, cfg) -> tuple[bool, str]:
    path = _model_cards_path()
    if not path.is_file():
        return False, "no model_cards.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return False, str(exc)
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except ValueError:
        backup = path.with_suffix(path.suffix + ".corrupt")
        try:
            backup.write_text(raw, encoding="utf-8")
            path.unlink()
        except OSError as exc:
            return False, f"could not back up corrupt cards: {exc}"
        return True, f"moved corrupt model_cards.json to {backup}"
    keep: dict = {}
    dropped = 0
    for key, card in data.items():
        if not isinstance(card, dict):
            dropped += 1
            continue
        try:
            stale = bool(modelcard.card_meta(card).get("calibrated_stale"))
        except Exception:
            stale = False
        if stale:
            dropped += 1
        else:
            keep[key] = card
    if not dropped:
        return False, "no expired or corrupt cards"
    try:
        fileio.write(path, json.dumps(keep, indent=1))
    except OSError as exc:
        return False, f"could not rewrite model_cards.json: {exc}"
    return True, f"dropped {dropped} expired/corrupt card(s)"


def _remove_stale_run_lock(root: Path, cfg) -> tuple[bool, str]:
    path = workspace._lock_path(root)
    holder = workspace._read_lockfile(path)
    if holder is None:
        return False, "no run.lock"
    if not workspace._is_stale(holder, os.getpid()):
        return False, f"run.lock is held by a live pid {holder.get('pid')}"
    try:
        path.unlink()
    except OSError as exc:
        return False, f"could not remove {path}: {exc}"
    return True, f"removed orphaned run.lock (pid {holder.get('pid')})"


def _doctor_fix_entries(root: Path, cfg) -> list[dict]:
    entries: list[dict] = []
    # 1. stale explicit context_tokens pin below the calibrated card window.
    try:
        card = modelcard.load(cfg)
        card_ctx = int(((card or {}).get("choices") or {}).get(
            "context_tokens") or 0)
        pin = int(getattr(cfg, "context_tokens", 0) or 0)
        # B-05: compare against the active profile's OWN effective
        # context_tokens (the profile pin), not the global fallback (8192)
        # when the profile overrides it to e.g. 131072.
        active = getattr(cfg, "active_profile", "") or ""
        profile_body = (getattr(cfg, "profiles", None) or {}).get(active) or {}
        if isinstance(profile_body, dict) and profile_body.get("context_tokens"):
            try:
                pin = int(profile_body["context_tokens"])
            except (TypeError, ValueError):
                pass
        src = (getattr(cfg, "sources", None) or {}).get(
            "context_tokens", "default")
        from ..config import _is_explicit_limit
        if _is_explicit_limit(src) and card_ctx > 0 and pin < card_ctx:
            entries.append({
                "id": "context_pin", "status": "fixable",
                "detail": (f"context_tokens pin {pin:,} is below the model "
                           f"card window {card_ctx:,}"),
                "action": "remove the stale pin and let auto-fit size it",
            })
    except Exception:
        pass
    # 2. expired or corrupt model cards.
    cards_path = _model_cards_path()
    if cards_path.is_file():
        try:
            data = json.loads(cards_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not an object")
            stale = sum(1 for c in data.values()
                        if not isinstance(c, dict)
                        or modelcard.card_meta(c).get("calibrated_stale"))
            if stale:
                entries.append({
                    "id": "model_cards", "status": "fixable",
                    "detail": f"{stale} expired/corrupt model card(s)",
                    "action": "drop them; `pdc calibrate` can measure again",
                })
        except (OSError, ValueError):
            entries.append({
                "id": "model_cards", "status": "fixable",
                "detail": "model_cards.json is corrupt",
                "action": "back it up and start a clean card store",
            })
    # 3. an orphaned run.lock left by a dead pid.
    try:
        lock = workspace._lock_path(root)
        holder = workspace._read_lockfile(lock)
        if holder is not None and workspace._is_stale(holder, os.getpid()):
            entries.append({
                "id": "run_lock", "status": "fixable",
                "detail": f"stale run.lock for dead pid {holder.get('pid')}",
                "action": "remove the orphaned lock",
            })
    except Exception:
        pass
    # 4. .pedacito artifacts missing from .git/info/exclude.
    exclude, missing = _git_exclude_status(root)
    if exclude is not None and missing:
        entries.append({
            "id": "git_exclude", "status": "fixable",
            "detail": f"{exclude} is missing: " + ", ".join(missing),
            "action": "register Pedacito artifacts (never edits .gitignore)",
        })
    # 5. plaintext api_key lint — report only; migrating needs a keyring.
    try:
        lint = _plaintext_key_lint(cfg)
    except Exception:
        lint = []
    if lint:
        entries.append({
            "id": "plaintext_key", "status": "manual",
            "detail": "; ".join(lint),
            "action": ("replace api_key with api_key_env + `pdc config "
                       "--keys` (keyring); no secret is rewritten by --fix"),
        })
    return entries


def _apply_doctor_fix(entry_id: str, root: Path, cfg) -> tuple[bool, str]:
    if entry_id == "context_pin":
        return _remove_stale_context_pin(root, cfg)
    if entry_id == "model_cards":
        return _fix_model_cards(root, cfg)
    if entry_id == "run_lock":
        return _remove_stale_run_lock(root, cfg)
    if entry_id == "git_exclude":
        added = _register_git_exclude(root)
        return bool(added), ("added " + ", ".join(added) if added
                             else "nothing to add")
    return False, "no automatic repair"


def _cmd_doctor_fix(args, cfg) -> int:
    """`pdc doctor --fix [--dry-run]`: inspect and safely repair local state."""
    root = _root(args)
    dry_run = bool(getattr(args, "dry_run", False))
    entries = _doctor_fix_entries(root, cfg)
    results = []
    for entry in entries:
        item = dict(entry)
        if entry["status"] == "fixable" and not dry_run:
            ok, detail = _apply_doctor_fix(entry["id"], root, cfg)
            item["applied"] = bool(ok)
            item["result"] = detail
        else:
            item["applied"] = False
            item["result"] = ("manual: " + entry["action"]
                              if entry["status"] == "manual"
                              else "would fix: " + entry["action"])
        results.append(item)
    if getattr(args, "json", False):
        print(json.dumps({"root": str(root), "dry_run": dry_run,
                          "fixes": results}, ensure_ascii=False, indent=2))
        return 0
    if not results:
        print(f"pdc doctor --fix: {root} looks healthy; nothing to repair.")
        return 0
    print(f"pdc doctor --fix: {root}")
    if dry_run:
        print("  (dry run — no changes; re-run with --fix alone to apply)")
    for item in results:
        mark = ("applied" if item["applied"] else
                "manual " if item["status"] == "manual" else "fixable")
        print(f"  [{mark}] {item['id']}: {item['detail']}")
        print(f"    -> {item['result']}")
    return 0


def _print_arch_library_status() -> None:
    """`config --doctor`: the data-driven architecture library status (entry
    count, source path, and any load-time degradation)."""
    from .. import arch_defaults
    try:
        status = arch_defaults.library_status()
    except Exception:
        return
    entries = int(status.get("entries") or 0)
    path = str(status.get("path") or "")
    error = str(status.get("error") or "").strip()
    line = f"Model architecture library: {entries} entries ({path})"
    if error:
        line += f"; degraded: {error}"
    print(line)


def _print_model_drift(root, cfg, card=None) -> None:
    """`config --doctor`: passive model-drift scan over recent call telemetry.

    Surfaces repeated truncated/empty replies or a sustained prefill/decode
    slowdown against the calibrated card, without sending a single probe."""
    from .. import events as events_mod
    try:
        calls = events_mod.load(root)
        if card is None:
            card = modelcard.load(cfg)
        signals = modelcard.detect_card_drift(calls, card)
    except Exception:
        return
    if not signals:
        print("Model drift: none detected in recent call telemetry.")
        return
    print(f"Model drift: {len(signals)} signal(s) in recent telemetry:")
    for sig in signals:
        print(f"  - {sig.get('signal')}: {sig.get('detail')} "
              f"[suggest: {sig.get('suggest', 'recalibrate')}]")


def _config_normalize_targets(args, root: Path) -> list[Path]:
    explicit = getattr(args, "path", None) or getattr(args, "config", None)
    if explicit:
        return [Path(str(explicit))]
    project = find_project_config(root)
    out: list[Path] = []
    for path in _config_candidates(root):
        if project is not None and path == project:
            try:
                if not config.is_trusted(path):
                    continue
            except Exception:
                continue
        out.append(path)
    return out


def _normalize_mislabeled_image_profiles(root: Path, cfg, args=None) -> list[str]:
    """Rewrite non-image profiles mislabeled as image generators to
    `modality = "text"` (not merely removing `modality = "image"`).

    Uses the active endpoint's `/v1/models` metadata only: profiles on other
    endpoints are never probed or touched (C4-L1). The file is validated
    before an atomic write and the previous contents are kept as `.bak`."""
    from .. import imagegen
    targets = _config_normalize_targets(args or SimpleNamespace(), root)
    targets = [p for p in targets if p.is_file()]
    if not targets:
        return []
    try:
        key = llm_mod._api_key(cfg) or ""
    except Exception:
        key = ""
    headers = {"Authorization": f"Bearer {key}"} if key else None
    try:
        metadata = imagegen.fetch_server_models_metadata(
            str(getattr(cfg, "base_url", "") or ""),
            headers=headers, timeout=2.0)
    except Exception:
        metadata = {}
    if not metadata:
        return []
    active_url = discovery.normalize_url(getattr(cfg, "base_url", ""))
    active_name = str(getattr(cfg, "active_profile", "") or "")
    notes: list[str] = []
    for path in targets:
        try:
            text = fileio.read_text(path)
        except OSError:
            continue
        try:
            flat, profiles = config_editor.validate_text(text, str(path))
        except ConfigError:
            continue
        if not isinstance(profiles, dict):
            continue
        updated = text
        changed: list[str] = []
        for name, body in profiles.items():
            if not isinstance(body, dict):
                continue
            model = str(body.get("model") or flat.get("model") or "").strip()
            if not model:
                continue
            base = str(body.get("base_url") or flat.get("base_url") or "").strip()
            if not base and name == active_name:
                base = str(getattr(cfg, "base_url", "") or "")
            if not base or discovery.normalize_url(base) != active_url:
                continue
            meta = metadata.get(model)
            if meta is None:
                low = model.lower()
                for cand, value in metadata.items():
                    if str(cand).lower() == low:
                        meta = value
                        break
            if not isinstance(meta, dict) or not meta:
                continue
            labels = meta.get("labels")
            recipe = meta.get("recipe")
            meta_mod = imagegen.metadata_modality(labels=labels, recipe=recipe)
            if meta_mod is None and str(
                    meta.get("modality") or "").strip().lower() == "text":
                meta_mod = "text"
            if meta_mod != "text":
                continue
            current = str(body.get("modality") or "").strip().lower()
            if current == "text" or current not in ("", "image"):
                continue
            if not (current == "image"
                    or imagegen.name_suggests_image_model(model)):
                continue
            updated = config_editor.set_values(
                updated, {"modality": "text"}, profile=str(name))
            changed.append(str(name))
        if not changed:
            continue
        try:
            config_editor.validate_text(updated, str(path))
            backup = path.with_name(path.name + ".bak")
            backup.write_bytes(path.read_bytes())
            fileio.write(path, updated)
        except (OSError, ConfigError) as exc:
            notes.append(f"{path}: could not normalize image profile "
                         f"modalities: {exc}")
            continue
        notes.append(
            f"{path}: normalized mislabeled image profile(s) to "
            f"modality = \"text\": {', '.join(changed)}")
    return notes


def _preset_text(cfg, key: str, en: str, es: str = "", **kwargs) -> str:
    """i18n lookup with an EN/ES inline fallback for `config preset`."""
    lang = i18n.detect_lang(None, cfg)
    try:
        text = i18n.t(key, lang=lang, **kwargs)
    except Exception:
        text = key
    if text != key:
        return text
    template = es if lang == "es" and es else en
    try:
        return template.format(**kwargs) if kwargs else template
    except (KeyError, ValueError):
        return template


def _preset_label(cfg, preset: dict) -> str:
    pid = str(preset.get("id") or "")
    es_labels = {
        "read-only": "Solo lectura",
        "standard": "Código estándar",
        "full-dev": "Desarrollo completo + navegador",
        "custom": "Personalizado",
    }
    return _preset_text(
        cfg, str(preset.get("label_key") or ""),
        str(preset.get("label") or pid),
        es_labels.get(pid, str(preset.get("label") or pid)),
    )


def _preset_description(cfg, preset: dict) -> str:
    pid = str(preset.get("id") or "")
    es_desc = {
        "read-only": ("Solo lectura: sin escrituras de archivos, comandos de "
                      "shell, navegador, capturas ni subagentes."),
        "standard": ("Código estándar: escritura en el espacio de trabajo y "
                     "shell con aprobación por defecto; navegador, capturas y "
                     "subagentes desactivados."),
        "full-dev": ("Desarrollo completo + navegador: Código estándar más "
                     "navegador, capturas y subagentes."),
    }
    return _preset_text(
        cfg, str(preset.get("description_key") or ""),
        str(preset.get("description") or ""),
        es_desc.get(pid, str(preset.get("description") or "")),
    )


def _cmd_config_preset(args, cfg, rest: list[str]) -> int:
    """`pedacito config preset [read-only|standard|full-dev]` (WP-9900B)."""
    from ..config.schema import (
        CAPABILITY_PRESET_FIELDS,
        CAPABILITY_PRESET_IDS,
        CAPABILITY_PRESETS,
        capability_preset_state,
        normalize_capability_preset,
    )

    as_json = bool(getattr(args, "json", False))
    if len(rest) > 1:
        print(_preset_text(
            cfg, "cli.preset.usage",
            "Usage: pdc config preset [read-only|standard|full-dev]",
            "Uso: pdc config preset [read-only|standard|full-dev]"),
            file=sys.stderr)
        return 2
    if not rest:
        state = capability_preset_state(cfg)
        if as_json:
            print(json.dumps({
                "ok": True,
                "action": "show",
                "preset": state["id"],
                "label": state["label"],
                "custom": state["custom"],
                "fields": state["fields"],
                "resolved_fields": state["resolved_fields"],
                "sources": state["sources"],
                "presets": list(CAPABILITY_PRESET_IDS),
            }, ensure_ascii=False, indent=2))
            return 0
        preset = CAPABILITY_PRESETS.get(state["id"]) or {
            "id": "custom", "label": "Custom",
            "label_key": "settings.capability_preset.custom.label",
            "description": "Custom (manual capability overrides).",
            "description_key": "settings.capability_preset.custom.description",
        }
        label = _preset_label(cfg, preset)
        desc = _preset_description(cfg, preset)
        print(_preset_text(
            cfg, "cli.preset.header",
            "Capability preset: {label} ({id})",
            "Preset de capacidades: {label} ({id})",
            label=label, id=state["id"]))
        if desc:
            print("  " + desc)
        for key in CAPABILITY_PRESET_FIELDS:
            value = "true" if state["fields"][key] else "false"
            print(f"  {key} = {value}")
        print(_preset_text(
            cfg, "cli.preset.hint",
            "Apply with: pdc config preset <read-only|standard|full-dev>",
            "Aplica con: pdc config preset <read-only|standard|full-dev>"))
        return 0

    raw = rest[0]
    canonical = normalize_capability_preset(raw)
    if not canonical:
        available = ", ".join(CAPABILITY_PRESET_IDS)
        print(_preset_text(
            cfg, "cli.preset.unknown",
            "Unknown preset '{value}'. Choose one of: {available} "
            "(aliases: standard-coding, full-dev-browser).",
            "Preset desconocido '{value}'. Elige uno de: {available} "
            "(alias: standard-coding, full-dev-browser).",
            value=raw, available=available), file=sys.stderr)
        return 2
    try:
        from ..gui import settings_api
        path = settings_api.USER_CONFIG
        revision = (settings_api._file_revision(path)
                    if path.exists() else None)
        settings_api.apply_capability_preset(
            "user", canonical, expected_revision=revision)
        new_revision = settings_api._file_revision(path)
    except Exception as exc:
        print(_preset_text(
            cfg, "cli.preset.failed",
            "Could not apply preset: {error}",
            "No se pudo aplicar el preset: {error}", error=exc),
            file=sys.stderr)
        return 2
    preset = CAPABILITY_PRESETS[canonical]
    fields = dict(preset["fields"])
    if as_json:
        print(json.dumps({
            "ok": True,
            "action": "apply",
            "preset": canonical,
            "label": preset["label"],
            "fields": fields,
            "config_path": str(path),
            "revision": new_revision,
        }, ensure_ascii=False, indent=2))
        return 0
    label = _preset_label(cfg, preset)
    field_text = ", ".join(
        f"{key}={'true' if fields[key] else 'false'}"
        for key in CAPABILITY_PRESET_FIELDS)
    print(_preset_text(
        cfg, "cli.preset.applied",
        "Capability preset set to {label} ({id}): {fields}",
        "Preset de capacidades aplicado: {label} ({id}): {fields}",
        label=label, id=canonical, fields=field_text))
    return 0


def _cmd_config_enterprise(args, cfg, rest: list[str]) -> int:
    """`pdc config enterprise ...`: configure/validate enterprise providers,
    proxies/CA roots, managed ceilings and the encrypted headless credential
    store. Never prints secrets and never performs network I/O."""
    import copy as _copy
    from .. import config as config_mod
    from .. import config_editor
    from .. import fileio
    from .. import net as net_mod
    from .. import secrets_store
    from .. import transport_enterprise as te

    rest = [str(x) for x in (rest or []) if str(x)]
    action = ""
    subaction = ""
    if rest and rest[0] in ("configure", "config", "update", "set"):
        action = "configure"
        rest = rest[1:]
    elif rest and rest[0] in ("validate", "check", "status", "show"):
        action = "validate"
        rest = rest[1:]
    elif rest and rest[0] in (
            "credential", "credentials", "creds", "keys",
            "set-credential", "store-credential", "credential-set"):
        action = "credentials"
        if rest[0] in ("set-credential", "store-credential", "credential-set"):
            rest = ["set"] + rest[1:]
        rest = rest[1:]
        if rest:
            subaction = rest[0].lower()
            rest = rest[1:]
        if subaction in ("set", "put", "add", "store"):
            subaction = "set"
        elif subaction in ("rm", "delete", "remove", "del"):
            subaction = "delete"
        elif subaction in ("test", "check", "verify"):
            subaction = "test"
        elif subaction in ("list", "ls", ""):
            subaction = "list"
        else:
            print(f"ERROR: unknown credential action {subaction!r} "
                  "(list, set, delete, test)", file=sys.stderr)
            return 2
    has_set_secret = bool(
        getattr(args, "set_credential", False)
        or getattr(args, "secret_env", None)
        or getattr(args, "secret_stdin", False)
        or getattr(args, "credential_secret", None) is not None
        or getattr(args, "credential_id", None))
    if not action:
        if getattr(args, "enterprise_validate", False):
            action = "validate"
        elif has_set_secret:
            action = "credentials"
            subaction = "set"
        elif any(getattr(args, f, None) is not None for f in (
                "provider", "azure_openai_resource", "azure_openai_deployment",
                "azure_openai_api_version", "azure_openai_auth_mode",
                "aws_bedrock_region", "aws_bedrock_signing_hook",
                "vertex_project", "vertex_location", "vertex_token_expires_at",
                "ca_bundle_path", "http_proxy", "https_proxy", "proxy",
                "max_cost", "daily_max_cost", "strict_cost_budget",
                "credential_store_path", "credential_store_key_env",
                "enterprise_credential_ref")):
            action = "configure"
        else:
            action = "validate"

    def _provider_of(args_, cfg_) -> str:
        raw = getattr(args_, "provider", None) or getattr(cfg_, "provider", "")
        return te.canonical_provider(raw) or ""

    def _store_kwargs(cfg_) -> dict:
        path = getattr(args, "credential_store_path", None)
        if path is None:
            path = str(getattr(cfg_, "credential_store_path", "") or "") or None
        key_env = getattr(args, "credential_store_key_env", None)
        if key_env is None:
            key_env = str(getattr(
                cfg_, "credential_store_key_env", "") or
                secrets_store.ENCRYPTED_STORE_KEY_ENV)
        return {"path": path, "key_env": key_env, "cfg": cfg_}

    if action == "credentials":
        prov = _provider_of(args, cfg)
        if not prov:
            print("ERROR: --provider azure-openai|aws-bedrock|google-vertex "
                  "is required for enterprise credentials", file=sys.stderr)
            return 2
        cred_id = (rest[0] if rest else "") or str(
            getattr(args, "credential_id", "") or "") or "default"
        kw = _store_kwargs(cfg)
        try:
            if subaction == "list":
                names = secrets_store.list_enterprise_credentials(**kw)
                rows = [n for n in names if n.startswith(prov + ":") or n == prov]
                if getattr(args, "json", False):
                    print(json.dumps({"ok": True, "provider": prov,
                                      "credentials": rows}, indent=1))
                else:
                    if not rows:
                        print("No enterprise credentials stored for "
                              f"{prov}.")
                    for name in rows:
                        print(f"  {name}")
                return 0
            if subaction == "delete":
                deleted = secrets_store.delete_enterprise_credential(
                    prov, cred_id, **{k: v for k, v in kw.items()
                                      if k != "cfg"} | {"cfg": cfg})
                if getattr(args, "json", False):
                    print(json.dumps({"ok": True, "provider": prov,
                                      "credential_id": cred_id,
                                      "deleted": bool(deleted)}, indent=1))
                else:
                    print(
                        f"{'Deleted' if deleted else 'Not found'}: "
                        f"encrypted credential {prov}:{cred_id}")
                return 0 if deleted else 1
            if subaction == "test":
                try:
                    value = secrets_store.resolve_enterprise_credential(
                        prov, credential_id=cred_id, **kw)
                except secrets_store.SecretStoreError as exc:
                    print(f"ERROR: {exc}", file=sys.stderr)
                    return 1
                ok = bool(value)
                if getattr(args, "json", False):
                    print(json.dumps({"ok": ok, "provider": prov,
                                      "credential_id": cred_id}, indent=1))
                else:
                    print(f"{prov}:{cred_id}: "
                          f"{'OK (credential resolves)' if ok else 'Missing'}")
                return 0 if ok else 1
            # set
            secret = ""
            env_name = str(getattr(args, "secret_env", "") or "").strip()
            if env_name:
                secret = os.environ.get(env_name, "")
                if not secret:
                    print(f"ERROR: environment variable {env_name} is not set",
                          file=sys.stderr)
                    return 2
            elif getattr(args, "credential_secret", None) is not None:
                secret = str(args.credential_secret)
            elif getattr(args, "secret_stdin", False):
                secret = sys.stdin.read().strip("\r\n")
            else:
                try:
                    if not sys.stdin.isatty():
                        secret = sys.stdin.read().strip("\r\n")
                except Exception:
                    secret = ""
            if not secret:
                print("ERROR: no secret supplied; pass --secret-env VAR, "
                      "--secret-stdin, or pipe the secret on stdin",
                      file=sys.stderr)
                return 2
            ref = secrets_store.store_enterprise_credential(
                prov, cred_id, secret, **kw)
            if getattr(args, "json", False):
                print(json.dumps({"ok": True, "provider": prov,
                                  "credential_id": cred_id, "ref": ref,
                                  "path": str(secrets_store._default_store_path(
                                      kw.get("path"), cfg))}, indent=1))
            else:
                print(f"Stored encrypted credential for {prov}:{cred_id} "
                      f"({ref}); secret not displayed.")
            return 0
        except secrets_store.SecretStoreError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    if action == "configure":
        changes: dict = {}
        provider_arg = getattr(args, "provider", None)
        if provider_arg:
            prov = te.canonical_provider(provider_arg)
            if not prov:
                print(f"ERROR: unknown enterprise provider {provider_arg!r}",
                      file=sys.stderr)
                return 2
            changes["provider"] = prov
        field_map = (
            ("azure_openai_resource", "azure_openai_resource"),
            ("azure_openai_deployment", "azure_openai_deployment"),
            ("azure_openai_api_version", "azure_openai_api_version"),
            ("azure_openai_auth_mode", "azure_openai_auth_mode"),
            ("aws_bedrock_region", "aws_bedrock_region"),
            ("aws_bedrock_signing_hook", "aws_bedrock_signing_hook"),
            ("vertex_project", "vertex_project"),
            ("vertex_location", "vertex_location"),
            ("vertex_token_expires_at", "vertex_token_expires_at"),
            ("ca_bundle_path", "ca_bundle_path"),
            ("http_proxy", "http_proxy"),
            ("https_proxy", "https_proxy"),
            ("proxy", "proxy"),
            ("max_cost", "max_cost"),
            ("daily_max_cost", "daily_max_cost"),
            ("credential_store_path", "credential_store_path"),
            ("credential_store_key_env", "credential_store_key_env"),
            ("enterprise_credential_ref", "enterprise_credential_ref"),
        )
        for attr, key in field_map:
            val = getattr(args, attr, None)
            if val is not None:
                changes[key] = val
        if getattr(args, "strict_cost_budget", None):
            changes["strict_cost_budget"] = True
        # Validate auth mode/provider-specific values before writing.
        if "azure_openai_auth_mode" in changes:
            norm = str(changes["azure_openai_auth_mode"]).strip().lower()
            norm = {"aad": "aad", "bearer": "aad", "entra": "aad",
                    "azure-ad": "aad", "api-key": "api-key",
                    "apikey": "api-key", "key": "api-key"}.get(norm)
            if not norm:
                print("ERROR: --auth-mode must be api-key or aad",
                      file=sys.stderr)
                return 2
            changes["azure_openai_auth_mode"] = norm
        target = Path(getattr(args, "path", None) or getattr(
            args, "config", None) or config_mod.USER_CONFIG)
        try:
            text = target.read_text(encoding="utf-8-sig") if target.exists() else ""
            updated = config_editor.set_values(text, changes) if changes else text
            config_editor.validate_text(updated, str(target))
            if updated != text:
                fileio.write_bytes(target, updated.encode("utf-8"))
        except ConfigError as exc:
            print(f"Config error: {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"ERROR: could not write {target}: {exc}", file=sys.stderr)
            return 2
        payload = {"ok": True, "path": str(target), "changes": changes}
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=1, default=str))
        else:
            if changes:
                print(f"Updated enterprise settings in {target}: "
                      + ", ".join(sorted(changes)))
            else:
                print("No enterprise settings supplied; nothing changed.")
        return 0

    # action == validate
    eff = _copy.copy(cfg)
    for attr in (
            "azure_openai_resource", "azure_openai_deployment",
            "azure_openai_api_version", "azure_openai_auth_mode",
            "aws_bedrock_region", "aws_bedrock_signing_hook",
            "vertex_project", "vertex_location", "vertex_token_expires_at",
            "ca_bundle_path", "http_proxy", "https_proxy", "proxy",
            "max_cost", "daily_max_cost", "credential_store_path",
            "credential_store_key_env", "enterprise_credential_ref"):
        val = getattr(args, attr, None)
        if val is not None:
            setattr(eff, attr, val)
    if getattr(args, "strict_cost_budget", None):
        eff.strict_cost_budget = True
    if getattr(args, "provider", None):
        prov = te.canonical_provider(args.provider)
        if not prov:
            print(f"ERROR: unknown enterprise provider {args.provider!r}",
                  file=sys.stderr)
            return 2
        eff.provider = prov
    prov = te.canonical_provider(eff.provider)
    errors: list[str] = []
    missing: list[str] = []
    result: dict = {"ok": False, "provider": prov}
    if not prov:
        errors.append(
            "provider must be azure-openai, aws-bedrock or google-vertex")
    else:
        mapping = te.enterprise_deployment_mapping(eff, provider=prov)
        pricing = te.resolve_enterprise_pricing(eff, provider=prov)
        if prov == te.AZURE_OPENAI:
            has_resource = bool(
                str(getattr(eff, "azure_openai_resource", "") or "").strip()
                or str(getattr(eff, "azure_openai_endpoint", "") or "").strip()
                or str(getattr(eff, "base_url", "") or "").strip())
            if not has_resource:
                missing.append("azure_openai_resource")
            if not str(getattr(eff, "azure_openai_deployment", "") or
                       getattr(eff, "model", "") or "").strip():
                missing.append("azure_openai_deployment")
            mode = str(getattr(eff, "azure_openai_auth_mode", "api-key") or
                       "api-key").strip().lower()
            if mode not in ("api-key", "key", "aad", "bearer", "entra",
                            "azure-ad"):
                errors.append("azure_openai_auth_mode must be api-key or aad")
            if not str(getattr(eff, "azure_openai_api_version", "") or "").strip():
                missing.append("azure_openai_api_version")
        elif prov == te.AWS_BEDROCK:
            if not str(getattr(eff, "aws_bedrock_region", "") or
                       os.environ.get("AWS_REGION", "") or
                       os.environ.get("AWS_DEFAULT_REGION", "")).strip():
                missing.append("aws_bedrock_region")
            try:
                signer = te.resolve_bedrock_signer(eff)
                result["signing_hook"] = (
                    "custom" if signer is not None else "sigv4")
            except ValueError as exc:
                errors.append(str(exc))
        elif prov == te.GOOGLE_VERTEX:
            if not str(getattr(eff, "vertex_project", "") or "").strip():
                missing.append("vertex_project")
            if not str(getattr(eff, "vertex_location", "") or "").strip():
                missing.append("vertex_location")
            try:
                token_meta = te.vertex_validate_token(eff)
                result["token_metadata"] = token_meta
            except ValueError as exc:
                errors.append(str(exc))
        # Config-level transport validation (CA bundle, proxy URLs, budgets).
        try:
            ca = net_mod.validate_ca_bundle(getattr(eff, "ca_bundle_path", ""))
            result["ca_bundle_path"] = ca
        except Exception as exc:
            errors.append(str(exc))
        for field in ("http_proxy", "https_proxy", "proxy"):
            try:
                net_mod.validate_proxy_url(getattr(eff, field, ""),
                                           label=field)
            except Exception as exc:
                errors.append(str(exc))
        try:
            cred = secrets_store.resolve_provider_credential(eff, prov)
            result["credential_present"] = bool(cred)
        except secrets_store.SecretStoreError as exc:
            errors.append(str(exc))
            result["credential_present"] = False
        result["approved_hosts"] = list(
            te.enterprise_approved_hosts(prov, eff))
        result["mapping"] = mapping
        result["pricing"] = pricing
        result["service_tier"] = mapping.get("service_tier", "standard")
        result["cache_behavior"] = mapping.get("cache_behavior", {})
        result["retention"] = mapping.get("retention", {})
        result["max_cost"] = float(getattr(eff, "max_cost", 0.0) or 0.0)
        result["daily_max_cost"] = float(
            getattr(eff, "daily_max_cost", 0.0) or 0.0)
        result["strict_cost_budget"] = bool(
            getattr(eff, "strict_cost_budget", False))
        if getattr(eff, "credential_store_path", ""):
            try:
                st = secrets_store.EncryptedCredentialStore(
                    getattr(eff, "credential_store_path"),
                    key_env=str(getattr(
                        eff, "credential_store_key_env", "") or
                        secrets_store.ENCRYPTED_STORE_KEY_ENV),
                    cfg=eff).status()
                result["credential_store"] = st
                if st.get("corrupt"):
                    errors.append(str(st.get("error") or
                                      "credential store is corrupt"))
            except secrets_store.SecretStoreError as exc:
                errors.append(str(exc))
    # WP-91004: always surface the collected diagnostics -- including the
    # no-provider case -- so `config enterprise validate --json` never
    # drops the errors/missing keys (fail-closed payload contract).
    result["missing"] = missing
    result["errors"] = errors
    result["ok"] = not missing and not errors
    if getattr(args, "json", False):
        print(json.dumps(result, indent=1, default=str))
    else:
        print(f"Enterprise provider: {prov or '(not set)'}")
        if result.get("mapping"):
            m = result["mapping"]
            print(f"  endpoint: {m.get('endpoint', '')}")
            if m.get("deployment"):
                print(f"  deployment: {m['deployment']}")
            if m.get("region"):
                print(f"  region: {m['region']}")
            if m.get("location"):
                print(f"  location: {m['location']}")
        if result.get("approved_hosts"):
            print("  approved hosts: "
                  + ", ".join(result["approved_hosts"]))
        if "credential_present" in result:
            print("  credential: "
                  + ("present" if result["credential_present"] else "missing"))
        if result.get("pricing"):
            pr = result["pricing"]
            print(f"  pricing: {pr.get('price_status')} "
                  f"({pr.get('rate_source')}); direct discounts inherited: no")
        if result.get("credential_store"):
            st = result["credential_store"]
            print(f"  credential store: {st.get('path')} "
                  f"encrypted={st.get('encrypted')} corrupt={st.get('corrupt')}")
        if result.get("missing"):
            print("  missing: " + ", ".join(result["missing"]))
        for err in result.get("errors") or []:
            print(f"  ERROR: {err}", file=sys.stderr)
        print("  validation: " + ("OK" if result.get("ok") else "FAILED"))
    return 0 if result.get("ok") else 1


def _cmd_config(args, cfg) -> int:
    """`pedacito config`: write a starter (--init) or the reference template,
    else show each resolved setting and its origin; --check also tests the
    server connection and model, --doctor additionally probes which
    structured-output modes the server supports."""
    paths = [str(p) for p in (getattr(args, "paths", None) or [])]
    if paths and paths[0] == "preset":
        return _cmd_config_preset(args, cfg, paths[1:])
    # `pdc config --keys` / `pdc config keys`: named credential slots.
    if getattr(args, "keys", False) or (paths and paths[0] == "keys"):
        return _cmd_config_keys(args, cfg)
    # WP-91004 enterprise provider / transport / headless credential wiring.
    enterprise_path = bool(paths and paths[0] in (
        "enterprise", "enterprise-provider"))
    enterprise_flags = any(
        getattr(args, name, None) not in (None, False, "")
        for name in (
            "provider", "azure_openai_resource", "azure_openai_deployment",
            "azure_openai_api_version", "azure_openai_auth_mode",
            "aws_bedrock_region", "aws_bedrock_signing_hook",
            "vertex_project", "vertex_location", "vertex_token_expires_at",
            "ca_bundle_path", "http_proxy", "https_proxy", "proxy",
            "max_cost", "daily_max_cost", "strict_cost_budget",
            "credential_store_path", "credential_store_key_env",
            "credential_id", "secret_env", "secret_stdin",
            "credential_secret", "enterprise_credential_ref",
            "enterprise_validate", "set_credential", "enterprise"))
    if enterprise_path or enterprise_flags:
        rest = paths[1:] if enterprise_path else []
        return _cmd_config_enterprise(args, cfg, rest)
    if getattr(args, "bundle", None) is not None:
        return _cmd_doctor_bundle(args, cfg)
    if getattr(args, "fix", False):
        return _cmd_doctor_fix(args, cfg)
    if getattr(args, "doctor", False) and getattr(args, "json", False):
        # WP-9805A: `pdc doctor --json` emits the offline structured report
        # (including the shared diagnostic record) without connecting.
        from .. import doctor as doctor_mod
        try:
            report = doctor_mod.run_checks(cfg)
        except Exception as exc:
            print(json.dumps({
                "ok": False,
                "diagnostic_record": {
                    "schema": "pedacito.diagnostic-record/1",
                    "failure_class": "unknown",
                    "healthy": False,
                    "local_only": True,
                    "model_calls": 0,
                    "network_calls": 0,
                    "missing_info": [f"doctor check failed: "
                                     f"{type(exc).__name__}"],
                },
            }, ensure_ascii=False, indent=2))
            return 1
        config_error = getattr(args, "_config_error", "")
        if config_error:
            from .. import safety
            clean_error = safety.scrub(str(config_error))[:240]
            report["config_error"] = clean_error
            rec = report.get("diagnostic_record")
            if isinstance(rec, dict):
                rec["healthy"] = False
                rec["status"] = "unknown"
                rec["failure_class"] = rec.get("failure_class") or "unknown"
                rec["summary"] = ("unknown: config could not be loaded "
                                  "offline")
                missing = list(rec.get("missing_info") or [])
                missing.append("config could not be loaded; doctor ran "
                               "offline with an empty config")
                rec["missing_info"] = missing
            summary = report.get("summary")
            if isinstance(summary, dict):
                summary["healthy"] = False
        print(json.dumps(report, ensure_ascii=False, indent=2,
                         default=str))
        return 0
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
            print("Mandatory settings: base_url, model and vram_gb in your "
                  "profile table\n(setup names it after the model, e.g. "
                  "[profiles.qwen3-8b]).\n"
                  "The starter profile uses the explicit placeholder "
                  "REPLACE_WITH_MODEL_ID -- replace it with the exact model\n"
                  "id your server reports, or let setup detect one for you.\n"
                  "vram_gb is your GPU's total memory in whole GB (e.g. 8, "
                  "12, 24) on the machine\nrunning the model server; auto-fit "
                  "uses it to size the context window. Find yours with\n"
                  "`nvidia-smi` / `rocm-smi`, or run `pedacito config "
                  "--setup` to have it detected\nand written for you "
                  "(hosted APIs do not need vram_gb).\n"
                  "Everything else has a working default -- see\n"
                  "`pedacito config --reference` for the annotated full list.\n"
                  "Then: pedacito config --check\n"
                  "Or:   pedacito doctor   (bounded probe + live local-server "
                  "discovery + structured-output checks)", file=sys.stderr)
        return 0

    if getattr(args, "resolved", False):
        # WP-8106: `config --profile NAME --resolved` shows the post-auto-fit
        # token budgets and which layer won each one (explicit config vs the
        # model card vs auto-fit), so a stale pin or a card override is visible.
        from ..config import _is_explicit_limit
        card = (modelcard.apply(cfg) if getattr(cfg, "use_model_card", True)
                else modelcard.load(cfg))
        try:
            auto_fit(cfg, verbose=False)
        except ConfigError as exc:
            print(f"auto-fit could not run: {exc}", file=sys.stderr)
        name = cfg.active_profile or "(default)"
        print(f"Resolved token budgets (post auto-fit) for profile '{name}':")
        keys = ("context_tokens", "reserve_tokens", "request_max_tokens_cap",
                "max_tokens_step", "max_tokens_summary", "max_tokens_answer",
                "max_tokens_build", "max_tokens_plan",
                "flat_map_token_budget", "max_gathered_chars")
        width = max(len(k) for k in keys)
        card_choices = (card or {}).get("choices") or {}
        overridden = []
        for key in keys:
            value = getattr(cfg, key, 0)
            origin = cfg.sources.get(key, "default")
            if origin == "default":
                tag = "default"
            elif origin.startswith("model card"):
                tag = "model card"
            elif origin.startswith(("auto-fit", "auto-detected")):
                tag = "auto-fit"
            elif _is_explicit_limit(origin):
                tag = "explicit config"
                if key in card_choices:
                    overridden.append(key)
            else:
                tag = origin
            print(f"  {key:<{width}}  {value:>9,}   <- {tag}")
        if overridden:
            print("\nExplicit config values overriding the model card: "
                  + ", ".join(overridden))
        warn = modelcard.stale_context_pin_warning(
            cfg, int(card_choices.get("context_tokens") or 0))
        if warn:
            print("\n" + warn)

        # WP-8601/F-13: surface the resolved thinking capability alongside the
        # budgets so `config --resolved` (and `--profile NAME --resolved`) shows
        # the effective thinking_level / max_thinking_level and the mode, levels,
        # source and verified flag that the UI/TUI controls derive from.
        from .. import thinking as thinking_mod
        raw_model = str(getattr(cfg, "model", "") or "")
        clean_model, _ = thinking_mod.parse_inline_thinking(raw_model)
        spec = thinking_mod.resolve_thinking_spec(
            clean_model or raw_model,
            base_url=str(getattr(cfg, "base_url", "") or ""),
            provider=str(getattr(cfg, "provider", "") or ""),
            server_kind=str(getattr(cfg, "server_kind", "") or ""),
            model_card=card if isinstance(card, dict) else None,
            cfg=cfg,
        )
        print(f"\nThinking (resolved) for profile '{name}':")
        print(f"  thinking_level             "
              f"{str(getattr(cfg, 'thinking_level', 'default') or 'default')}")
        # C5-M2: a model with no thinking mode has no max level to show; the
        # config default ("high") read as if the model supported it.
        thinking_mode = str(spec.mode or "")
        max_level = ("N/A (non-thinking)" if thinking_mode == "none"
                     else str(getattr(cfg, 'max_thinking_level', 'high')
                              or 'high'))
        print(f"  max_thinking_level         {max_level}")
        print(f"  thinking_mode              {thinking_mode}")
        levels = ", ".join(spec.levels) if spec.levels else "(none)"
        print(f"  supported_thinking_levels  {levels}")
        print(f"  source                     {spec.source}")
        print(f"  verified                   {'yes' if spec.verified else 'no'}")

        # H5-02: `--resolved` must surface the resolved execution engine and
        # endpoint routing -- which engine actually runs, where the endpoint
        # lives, and whether auto-route may pick hosted profiles.
        from ..config import resolve_execution_mode
        mode = resolve_execution_mode(cfg)
        try:
            hosted = bool(roles_mod.profile_is_hosted(cfg, name))
        except Exception:
            hosted = False
        locality = "hosted" if hosted else "local"
        print(f"\nEngine & routing (resolved) for profile '{name}':")
        print(f"  execution_mode             {mode}")
        print(f"  endpoint_locality          {locality}")
        print(f"  auto_route_allow_hosted    "
              f"{bool(getattr(cfg, 'auto_route_allow_hosted', False))}")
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
        # WP-8106: this routine hint goes to stdout, not stderr, so a
        # PowerShell pipeline (`pdc config | ...`, 2>&1) does not raise a
        # false NativeCommandError on a successful, purely informational run.
        print("\nRun `pedacito config --check` for a quick connect + "
              "generation test, or `pedacito doctor` (`config --doctor`) "
              "for a bounded probe, live local-port scan and structured-"
              "output checks.")
        return 0

    if doctor:
        print("\n" + _environment_report(root, cfg))
        _print_arch_library_status()
        _print_model_drift(root, cfg, card)
        try:
            from .. import doctor as doctor_mod
            diag_report = doctor_mod.run_checks(cfg)
            diag = doctor_mod.diagnostic_record(diag_report)
            print("\nStructured diagnostic record:")
            print("  failure class: "
                  + str(diag.get("failure_class", "unknown")))
            print("  healthy: " + ("yes" if diag.get("healthy") else "no"))
            print("  next read-only check: "
                  + str(diag.get("next_read_only_check") or ""))
        except Exception:
            pass

    # WP-8106: security-hygiene lint -- flag plaintext inline api_key values
    # and recommend api_key_env / keyring so a secret never sits in the file.
    security_warnings = _plaintext_key_lint(cfg)
    if security_warnings:
        # The model card / resolved settings went to stdout (block-buffered
        # when piped) and the lint goes to stderr. Flush stdout first and start
        # the warnings on a fresh line, so `pdc config --check 2>&1` cannot
        # splice `[security]` onto the last card line (B11).
        print(file=sys.stdout)
        sys.stdout.flush()
        for warning in security_warnings:
            print(f"[security] {warning}", file=sys.stderr)

    # C4-L1: --check probes only the resolved endpoint (the explicit
    # --profile when one was given). It never walks cfg.profiles' other local
    # servers, so `--profile <hosted>` cannot wake a local daemon just to test
    # an unrelated profile.
    from .. import deps as _deps_mod
    _missing_deps = _deps_mod.missing_required_runtime_deps()
    if _missing_deps:
        print(_deps_mod.required_runtime_deps_message(_missing_deps),
              file=sys.stderr)
        return 2
    print(f"\nConnecting to {cfg.base_url} ...")
    # `pdc doctor` / `config --doctor`: bound the reachability probe so a
    # dead/blackholed endpoint fails fast with a crisp FAIL verdict and a scan
    # of standard local runtime ports instead of hanging or exiting silently.
    # Monkeypatched test clients (LLMClient != llm_mod.LLMClient) keep their
    # injected behavior with no real probe.
    real_client = LLMClient is getattr(llm_mod, "LLMClient", None)
    if doctor and real_client:
        from .. import doctor as _doctor_mod
        probe = _doctor_mod.probe_endpoint(
            cfg.base_url,
            timeout=_doctor_mod.ENDPOINT_PROBE_TIMEOUT,
            headers=_doctor_mod._probe_headers(cfg),
        )
        if probe.get("reachable") and (
                probe.get("auth_required")
                or probe.get("status") in (401, 403)):
            # Auth-gated configured endpoint (typically LM Studio on
            # localhost:1234 with a bad token). When another local server
            # (e.g. Lemonade :11434) is healthy this is a clean non-fatal
            # notice, not a FAIL wall; with no healthy alternative the normal
            # failing path below stays fatal.
            servers = _doctor_mod.discover_local_servers()
            notice = _doctor_mod.auth_gated_endpoint_notice(
                probe, servers, configured_url=cfg.base_url)
            if notice:
                sys.stdout.flush()
                print(notice, file=sys.stderr)
                print(
                    _doctor_mod.format_local_server_guide(
                        servers, configured_url=cfg.base_url, model=cfg.model,
                        vram_gb=getattr(cfg, "vram_gb", None) or 8),
                    file=sys.stderr,
                )
                return 0
        if not probe.get("reachable"):
            sys.stdout.flush()
            reason = str(probe.get("reason") or "unreachable")
            elapsed = float(probe.get("elapsed") or 0.0)
            print(
                f"FAIL: cannot reach model endpoint {cfg.base_url}: "
                f"{reason} (bounded probe {elapsed:.2f}s)",
                file=sys.stderr,
            )
            servers = _doctor_mod.discover_local_servers()
            print(
                _doctor_mod.format_local_server_guide(
                    servers, configured_url=cfg.base_url, model=cfg.model,
                    vram_gb=getattr(cfg, "vram_gb", None) or 8),
                file=sys.stderr,
            )
            return 1
    client = LLMClient(cfg)
    try:
        loaded = client.check(warn=False)
    except LLMError as e:
        sys.stdout.flush()
        detail = str(e)
        if doctor and ("401" in detail or "unauthorized" in detail.lower()
                       or "malformed lm studio api token" in detail.lower()):
            from .. import doctor as _doctor_mod
            servers = _doctor_mod.discover_local_servers()
            notice = _doctor_mod.auth_gated_endpoint_notice(
                {"auth_required": True, "status": 401,
                 "base_url": cfg.base_url},
                servers, configured_url=cfg.base_url)
            if notice:
                print(notice, file=sys.stderr)
                print(
                    _doctor_mod.format_local_server_guide(
                        servers, configured_url=cfg.base_url, model=cfg.model,
                        vram_gb=getattr(cfg, "vram_gb", None) or 8),
                    file=sys.stderr,
                )
                return 0
        print(f"FAIL: {e}", file=sys.stderr)
        if doctor:
            from .. import doctor as _doctor_mod
            servers = _doctor_mod.discover_local_servers()
            if servers:
                print(
                    _doctor_mod.format_local_server_guide(
                        servers, configured_url=cfg.base_url, model=cfg.model,
                        vram_gb=getattr(cfg, "vram_gb", None) or 8),
                    file=sys.stderr,
                )
        else:
            print("  Run `pdc doctor` to scan standard local runtime ports "
                  "and print a full diagnostic.", file=sys.stderr)
        return 1
    print(f"  reachable. Models available: {loaded}")
    try:
        for note in _normalize_mislabeled_image_profiles(root, cfg, args):
            print(f"  [config] {note}")
    except Exception:
        pass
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
    from .. import testsel
    tc = testsel.detect_test_command(_root(args), cfg)
    print(f"Test command detected: {tc or '(none)'}")
    from .. import sandbox
    state, detail = sandbox.status(cfg)
    print(f"Sandbox: {state} -- {detail}")
    print(_tree_sitter_report())
    # Prompt-cache doctor: resolve the mode from the provider table (the
    # setting wins), then send one 1.2k-token prompt twice and report whether
    # the second call hit a cache.
    from .. import providers
    mode = providers.cache_mode_for(cfg)
    cap = client.doctor_prompt_cache()
    print(f"\nPrompt cache: {mode} -- {cap}.")
    print("\nNext: `pedacito calibrate` measures tool choice, edit format, "
          "honesty and long-context retrieval, and saves a model card.")
    return 0


def _cmd_evidence(args) -> int:
    """`pdc evidence impact|failure|completion|recipes`: WP-9504 bounded
    evidence primitives and evidence recipes (offline, model-free)."""
    from .. import evidence as evidence_mod
    from .. import evidence_recipes as er_mod

    action = str(getattr(args, "evidence_action", "") or "").strip()
    root = _root(args)
    cfg = _light_config(args)
    variant = str(getattr(args, "variant", "auto") or "auto")
    chosen_variant = er_mod.resolve_variant(cfg, variant)
    lim = (er_mod.SMALL_LIMITS if chosen_variant == "small"
           else evidence_mod.DEFAULT_LIMITS)
    want_json = bool(getattr(args, "json", False))

    if action == "impact":
        target = str(getattr(args, "target", "") or "").strip()
        symbol = str(getattr(args, "symbol", "") or "").strip()
        if not target and not symbol:
            print("evidence impact: pass a target file or --symbol NAME",
                  file=sys.stderr)
            return 2
        idx = _get_index(args, cfg, None, rebuild=False, summarise=False)
        payload = evidence_mod.change_impact(
            root, target=target or None, symbol=symbol, index=idx, cfg=cfg,
            max_definitions=lim["max_definitions"],
            max_callers=lim["max_callers"],
            max_sites_per_caller=lim["max_sites_per_caller"],
            max_affected_files=lim["max_affected_files"],
            max_tests=lim["max_tests"],
        )
        if want_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(payload.get("summary") or "")
        return 0

    if action == "failure":
        log_path = str(getattr(args, "log", "") or "").strip()
        log_text = str(getattr(args, "log_text", "") or "")
        repro_key = str(getattr(args, "repro_key", "") or "").strip()
        if not log_path and not log_text.strip():
            print("evidence failure: pass a log path or --log-text",
                  file=sys.stderr)
            return 2
        payload = evidence_mod.failure_extraction(
            log_text=log_text if log_text else None,
            log_path=log_path if log_path else None,
            root=root, cfg=cfg, repro_key=repro_key,
            max_failures=lim["max_failures"],
            max_frames=lim["max_frames"],
            max_source_lines=lim["max_source_lines"],
        )
        if want_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(payload.get("summary") or "")
        return 0

    if action == "completion":
        task_text = str(getattr(args, "task", "") or "").strip()
        idx = _get_index(args, cfg, None, rebuild=False, summarise=False)
        payload = evidence_mod.completion_evidence(
            root, task=task_text, index=idx,
            max_requirements=lim["max_requirements"],
            max_diff_files=lim["max_diff_files"],
            max_checks=lim["max_checks"],
            max_obligations=lim["max_obligations"],
        )
        if want_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(payload.get("summary") or "")
        return 0

    if action == "recipes":
        op = str(getattr(args, "recipe_op", "list") or "list").strip()
        try:
            if op == "list":
                items = er_mod.list_recipes(root)
                if want_json:
                    print(json.dumps({
                        "ok": True,
                        "schema": er_mod.EVIDENCE_SCHEMA,
                        "variant": chosen_variant,
                        "recipes": [r.as_dict() for r in items],
                    }, indent=2, ensure_ascii=False))
                    return 0
                for rec in items:
                    print(f"{rec.name:<20} [{rec.source}] ({', '.join(rec.evidence_kinds)}) -- {rec.description}")
                return 0
            if op == "select":
                task_text = str(getattr(args, "task", "") or "").strip()
                picked = er_mod.select_recipes(root, task_text, cfg, variant=variant)
                block = er_mod.render_selected(root, task_text, cfg)
                if want_json:
                    print(json.dumps({
                        "ok": True,
                        "schema": er_mod.EVIDENCE_SCHEMA,
                        "variant": chosen_variant,
                        "selected": picked,
                        "rendered": block,
                    }, indent=2, ensure_ascii=False))
                else:
                    print(block or "(no matching evidence recipes)")
                return 0
            name = str(getattr(args, "name", "") or "").strip()
            if not name:
                print(f"evidence recipes {op}: recipe name is required",
                      file=sys.stderr)
                return 2
            rec = er_mod.get_recipe(name, root)
            if op == "show":
                if want_json:
                    print(json.dumps({
                        "ok": True,
                        "variant": chosen_variant,
                        "recipe": rec.as_dict(),
                        "limits": er_mod.recipe_limits(rec, variant=variant, cfg=cfg),
                    }, indent=2, ensure_ascii=False))
                else:
                    print(f"{rec.name} [{rec.source}|{rec.mode}|variant={chosen_variant}]")
                    print(f"  evidence: {', '.join(rec.evidence_kinds)}")
                    print(f"  params:   {', '.join(rec.params) or '-'}")
                    print(f"  triggers: {', '.join(rec.triggers) or '-'}")
                    print()
                    print(rec.small_body if chosen_variant == "small" else rec.body)
                return 0
            if op == "render":
                variables: dict[str, str] = {}
                for spec in getattr(args, "var", ()) or ():
                    k, sep, v = str(spec or "").partition("=")
                    k = k.strip()
                    if not sep or not k:
                        raise er_mod.RecipeError(f"--var must be K=V, got {spec!r}")
                    variables[k] = v
                rendered = er_mod.render_recipe(
                    rec, variables, variant=variant, cfg=cfg)
                if want_json:
                    print(json.dumps({
                        "ok": True,
                        "variant": chosen_variant,
                        "recipe": rec.as_dict(),
                        "rendered": rendered,
                    }, indent=2, ensure_ascii=False))
                else:
                    print(rendered)
                return 0
        except er_mod.RecipeError as exc:
            print(f"evidence recipes: {exc}", file=sys.stderr)
            return 2

    print(f"evidence: unknown action {action!r}", file=sys.stderr)
    return 2


__all__ = ['_cmd_autopsy', '_cmd_debug_report', '_cmd_redteam', '_cmd_artifacts', '_cmd_tools', '_cmd_prompt', '_cmd_diagnose', '_cmd_parsers', '_cmd_bundle', '_cmd_setup', '_cmd_init', '_cmd_update', '_cmd_deps', '_cmd_lsp', '_cmd_mcp', '_cmd_ide', '_print_ide_status', '_cmd_mcp_add', '_cmd_mcp_remove', '_cmd_memory', '_cmd_trust', '_cmd_pkg', '_cmd_create_skill', '_cmd_tests', '_bench_current_root', '_bench_result_ok', '_bench_summary', '_finite_fraction', '_reject_nonfinite', '_cmd_bench_compare', '_cmd_bench', '_cmd_webcheck', '_cmd_domcheck', '_cmd_visual', '_cmd_skills', '_cmd_evidence', '_cmd_rename', '_cmd_codemod', '_rename_docs_advisory', '_cmd_rpc', 'cmd_acp', '_cmd_import', '_default_codemod_action', '_cmd_doctor_bundle', '_cmd_doctor_fix', '_cmd_config']

_common.forward_handlers(globals(), __all__)
