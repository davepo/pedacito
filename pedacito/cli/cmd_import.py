# ruff: noqa: F405, F821
"""CLI implementation for ``pdc import`` (WP-9904 safe dry-run imports)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .. import importers as importers_mod
from .. import security


def _print_import_preview(preview: dict) -> None:
    print(f"Import preview ({preview.get('summary', {}).get('total', 0)} "
          "item(s); dry run, no files written):")
    for item in preview.get("items") or []:
        print(f"  {item.get('status', '?'):<11} {item.get('kind', '?'):<11} "
              f"{item.get('source', '')} -> {item.get('target', '') or '-'}")
        for conflict in item.get("conflicts") or []:
            print(f"    conflict: {conflict}")
        for warning in item.get("warnings") or []:
            print(f"    warning: {warning}")
    for record in preview.get("refused_secrets") or []:
        print(f"  refused secret: {record.get('source')} "
              f"{record.get('field')}: {record.get('preview')}")
    for record in preview.get("refused_grants") or []:
        print(f"  refused grant: {record.get('source')} "
              f"{record.get('field')}={record.get('value')}")
    print("Use --apply to write the safe previewed files (an offline rollback "
          "snapshot is created first).")


def _cmd_import(args) -> int:
    """Preview or apply imports; new flow adds --dry-run/--apply/--rollback.

    Legacy invocations ``pdc import claude PROJECT [--apply]`` keep their
    original plan/result payload and behavior. New invocations accept any
    file/directory path or mapping-like source with ``--dry-run`` (default
    safe preview), ``--apply`` and ``--rollback [ID]``.
    """
    allow_suspicious = bool(
        getattr(args, "allow_suspicious_instructions", False))
    want_json = bool(getattr(args, "json", False))
    source = str(getattr(args, "source", "") or "").strip()
    project_raw = (getattr(args, "root", None)
                   or getattr(args, "project", ".") or ".")
    root = Path(str(project_raw)).expanduser().resolve()
    rollback_arg = getattr(args, "rollback", None)
    dry_run_flag = bool(getattr(args, "dry_run", False))
    apply_flag = bool(getattr(args, "apply", False))
    kind = str(getattr(args, "kind", "auto") or "auto")

    # `pdc import --rollback [ID]` (offline restore of the latest snapshot).
    if rollback_arg is not None:
        rid = None if str(rollback_arg).strip() in ("", "latest") \
            else str(rollback_arg).strip()
        try:
            result = importers_mod.rollback_import(root, rid)
        except (OSError, ValueError, security.SecurityError) as exc:
            result = {"ok": False, "rollback_id": rid or "",
                      "restored": [], "removed": [], "error": str(exc)}
        if want_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            if not result.get("ok"):
                print(f"Rollback failed: {result.get('error') or result}",
                      file=sys.stderr)
            else:
                if result.get("already_rolled_back"):
                    print(f"Rollback {result.get('rollback_id')} already "
                          "applied (no changes).")
                else:
                    print(f"Rollback {result.get('rollback_id')}:")
                    for path in result.get("restored") or []:
                        print(f"  restored: {path}")
                    for path in result.get("removed") or []:
                        print(f"  removed: {path}")
                for warning in result.get("warnings") or []:
                    print(f"  warning: {warning}")
        return 0 if result.get("ok") else 2

    legacy = (source in importers_mod.IMPORTER_SOURCES
              and kind == "auto" and not dry_run_flag)
    if legacy:
        try:
            plan = importers_mod.plan_import(
                root, source,
                allow_suspicious_instructions=allow_suspicious)
            if apply_flag:
                result = importers_mod.apply_import(
                    root, plan,
                    overwrite=bool(getattr(args, "overwrite", False)),
                    allow_suspicious_instructions=allow_suspicious)
                payload = {"dry_run": False,
                           "plan": importers_mod.plan_to_dict(plan),
                           "result": result}
            else:
                payload = {"dry_run": True,
                           "plan": importers_mod.plan_to_dict(plan)}
        except (OSError, ValueError, security.SecurityError) as exc:
            print(f"Import failed: {exc}", file=sys.stderr)
            return 2
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if apply_flag:
            print(f"Import from {source}:")
            for label in ("created", "overwritten", "skipped", "blocked"):
                for path in payload["result"][label]:
                    print(f"  {label}: {path}")
            for warning in payload["result"]["warnings"]:
                print(f"  warning: {warning}")
        else:
            print(f"Import from {source} (dry run; no files written):")
            for item in plan.items:
                print(f"  {item.action}: {item.source_path} -> "
                      f"{item.target_path}")
                for warning in item.warnings:
                    print(f"    warning: {warning}")
            for warning in plan.warnings:
                print(f"  warning: {warning}")
            print("Use --apply to write the previewed files.")
        return 0

    if not source:
        print("import: a source path, importer name or text is required",
              file=sys.stderr)
        return 2
    try:
        preview = importers_mod.preview_import(
            root, source, kind=kind,
            target_root=getattr(args, "target_root", None))
    except (OSError, ValueError, security.SecurityError) as exc:
        if want_json:
            print(json.dumps({"ok": False, "dry_run": True,
                              "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"Import preview failed: {exc}", file=sys.stderr)
        return 2
    if not preview.get("ok", True):
        if want_json:
            print(json.dumps(preview, ensure_ascii=False, indent=2))
        else:
            print(f"Import preview failed: {preview.get('error') or preview}",
                  file=sys.stderr)
        return 2
    if apply_flag:
        result = importers_mod.apply_import(
            root, preview,
            on_conflict=str(getattr(args, "on_conflict", "skip") or "skip"),
            overwrite=bool(getattr(args, "overwrite", False)))
        payload = {
            "ok": bool(result.get("ok")),
            "dry_run": False,
            "rollback_id": result.get("rollback_id", ""),
            "applied": result.get("applied", []),
            "skipped": result.get("skipped", []),
            "refused": result.get("refused", []),
            "warnings": result.get("warnings", []),
            "refused_secrets": result.get("refused_secrets", []),
            "refused_grants": result.get("refused_grants", []),
            "preview": preview,
            "result": result,
        }
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            if result.get("rollback_id"):
                print(f"Applied with rollback snapshot "
                      f"{result.get('rollback_id')}:")
            for label in ("applied", "skipped", "refused"):
                for path in result.get(label) or []:
                    print(f"  {label}: {path}")
            for warning in result.get("warnings") or []:
                print(f"  warning: {warning}")
            if result.get("rollback_id"):
                print(f"Rollback with: pdc import --rollback "
                      f"{result.get('rollback_id')}")
        return 0 if result.get("ok") else 1
    # Dry-run is the safe default for path/text imports.
    if want_json:
        print(json.dumps(preview, ensure_ascii=False, indent=2))
    else:
        _print_import_preview(preview)
    return 0


__all__ = ["_cmd_import"]
