# ruff: noqa: F405, F821
"""`pdc extensions` CLI implementation (offline lifecycle + harness)."""

from __future__ import annotations

import json
import sys

from . import common as _common  # noqa: F401
from .common import *  # noqa: F401, F403

globals().update({key: value for key, value in vars(_common).items()
                  if not (key.startswith("__") and key.endswith("__"))})


def _extension_scope(args, default: str = "user") -> str:
    value = str(getattr(args, "scope", default) or default)
    return "" if value == "all" else value


def _extensions_manager(args, default_scope: str = "user"):
    from .. import extensions as ext
    scope = _extension_scope(args, default_scope)
    root = getattr(args, "root", None)
    if not scope:
        return None
    return ext.ExtensionManager(root, scope=scope)


def _print_extensions_payload(payload, args, human) -> None:
    from .. import safety
    if getattr(args, "json", False):
        print(safety.redact(json.dumps(payload, indent=2, default=str,
                                       sort_keys=True)))
    else:
        human(payload)


def _human_extensions_list(rows) -> None:
    if not rows:
        print("No extensions installed.")
        return
    for row in rows:
        scope = f" ({row.get('scope')})" if row.get("scope") else ""
        active = f" active={row.get('active_registrations', 0)}"
        print(f"{row.get('name')} {row.get('version')} "
              f"[{row.get('runtime')}] {row.get('status')}{active}{scope}")


def _human_extensions_discover(rows) -> None:
    if not rows:
        print("No extensions discovered.")
        return
    for row in rows:
        if row.get("ok"):
            bundled = " bundled" if row.get("bundled") else ""
            installed = " installed" if row.get("installed") else ""
            print(f"{row.get('name')} {row.get('version')} "
                  f"[{row.get('runtime')}] valid{bundled}{installed}")
        else:
            print(f"{row.get('name') or row.get('path')} INVALID: "
                  f"{row.get('error', 'malformed manifest')}")


def _human_extensions_info(payload) -> None:
    if isinstance(payload, dict):
        name = payload.get("name", "")
        version = payload.get("version", "")
        status = payload.get("status", "")
        print(f"{name} {version}: {status}".strip())
        if payload.get("unwound"):
            print("  unwound: " + ", ".join(str(x) for x in payload["unwound"]))
        if payload.get("error"):
            print("  error: " + str(payload["error"]), file=sys.stderr)


def _cmd_extensions(args) -> int:
    from .. import extensions as ext, safety, security
    action = str(getattr(args, "action", "") or "")
    try:
        if action == "test":
            result = ext.test_extension(args.path)
            if getattr(args, "json", False):
                print(safety.redact(json.dumps(result, indent=2,
                                               default=str, sort_keys=True)))
            else:
                print(f"{result.get('name') or args.path} "
                      f"{result.get('version')}: "
                      f"{'PASS' if result.get('ok') else 'FAIL'}")
                for check in result.get("checks", []):
                    mark = "ok" if check.get("ok") else "FAIL"
                    detail = f" — {check.get('detail')}" if check.get("detail") else ""
                    print(f"  [{mark}] {check.get('name')}{detail}")
                for error in result.get("errors", []):
                    print(f"ERROR: {error}", file=sys.stderr)
            return 0 if result.get("ok") else 1
        if action in ("list", "discover"):
            scope = _extension_scope(args, "all") or None
            root = getattr(args, "root", None)
            if action == "list":
                payload = ext.list_extensions(root=root, scope=scope)
                _print_extensions_payload(payload, args, _human_extensions_list)
            else:
                payload = ext.discover_extensions(root=root, scope=scope)
                _print_extensions_payload(payload, args,
                                          _human_extensions_discover)
            return 0
        if action == "install":
            mgr = _extensions_manager(args)
            payload = mgr.install(
                args.source, trust=bool(getattr(args, "trust", False)),
                dry_run=bool(getattr(args, "dry_run", False)))
            if getattr(args, "json", False):
                print(safety.redact(json.dumps(payload, indent=2,
                                               default=str, sort_keys=True)))
            else:
                verb = "Would install" if payload.get("dry_run") else "Installed"
                print(f"{verb} {payload.get('name')} {payload.get('version')} "
                      f"at {payload.get('path')}")
            return 0
        if action == "upgrade":
            mgr = _extensions_manager(args)
            payload = mgr.upgrade(args.source)
            _print_extensions_payload(payload, args, _human_extensions_info)
            return 0
        if action in ("enable", "disable", "rollback", "remove"):
            mgr = _extensions_manager(args)
            if action == "enable":
                payload = mgr.enable(args.name)
            elif action == "disable":
                payload = mgr.disable(args.name)
            elif action == "rollback":
                payload = mgr.rollback(args.name)
            else:
                removed = mgr.remove(args.name)
                if not removed:
                    print(f"ERROR: extension is not installed: {args.name}",
                          file=sys.stderr)
                    return 2
                payload = {"ok": True, "removed": True, "name": args.name}
            _print_extensions_payload(payload, args, _human_extensions_info)
            return 0
        if action == "export":
            mgr = _extensions_manager(args)
            out = getattr(args, "out", None)
            payload = mgr.export_workflow(args.name, path=out)
            if getattr(args, "json", False):
                print(safety.redact(json.dumps(payload, indent=2,
                                               default=str, sort_keys=True)))
            elif out:
                print(f"Exported sanitized workflow for {args.name} to {out}")
            else:
                print(safety.redact(json.dumps(payload, indent=2,
                                               default=str, sort_keys=True)))
            return 0
        print(f"ERROR: unknown extensions action: {action}", file=sys.stderr)
        return 2
    except ext.ExtensionCompatibilityError as exc:
        print(f"ERROR: incompatible extension: {safety.redact(str(exc))}",
              file=sys.stderr)
        return 2
    except (ext.ExtensionError, ext.ExtensionDeniedError, ValueError,
            OSError, security.SecurityError) as exc:
        print(f"ERROR: {safety.redact(str(exc))}", file=sys.stderr)
        return 2


__all__ = ["_cmd_extensions"]
