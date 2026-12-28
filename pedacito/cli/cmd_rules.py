# ruff: noqa: F405, F821
"""CLI implementation for ``pdc recipes`` (WP-9904 project recipes) and
``pdc rules`` (rule-to-sensor promotion)."""

from __future__ import annotations

import json
import sys

# Import the submodule directly so loading before the runtime namespace is
# populated never hits the package lazy-runtime hook.
from .common import *  # noqa: F401, F403


def _cmd_recipes(args) -> int:
    """`pdc recipes list|show|promote|verify|retire`: rationale-preserving
    project recipes (offline, inspectable, versioned)."""
    from .. import evidence_recipes as er_mod
    from .. import skills as skills_mod

    action = str(getattr(args, "recipes_action", "") or "list").strip().lower()
    root = _root(args)
    want_json = bool(getattr(args, "json", False))
    try:
        cfg = _light_config(args)
    except TypeError:
        cfg = None
    try:
        if action == "list":
            summary = er_mod.evaluate_project_recipes(root, cfg=cfg)
            if want_json:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
                return 0 if summary.get("ok") else 2
            print(f"Project recipes: {summary.get('active', 0)} active, "
                  f"{summary.get('stale', 0)} stale, "
                  f"{summary.get('retired', 0)} retired")
            for recipe in summary.get("recipes") or []:
                status = recipe.get("status", "?")
                reason = recipe.get("stale_reason") or ""
                print(f"  {recipe.get('id')} v{recipe.get('version')} "
                      f"[{status}]"
                      + (f" -- {reason}" if reason else ""))
            return 0
        if action == "promote":
            problem = str(getattr(args, "problem", "") or "")
            fix = str(getattr(args, "fix", "") or "")
            rationale = str(
                getattr(args, "verification_rationale", "") or "")
            scope = list(getattr(args, "scope", []) or [])
            if len(scope) == 1:
                scope = scope[0]
            targets = list(getattr(args, "target_files", []) or [])
            prerequisites = list(getattr(args, "prerequisites", []) or [])
            recipe = er_mod.promote_project_recipe(
                root,
                problem=problem,
                fix=fix,
                verification_rationale=rationale,
                model_tier=str(getattr(args, "model_tier", "") or ""),
                model_version=str(getattr(args, "model_version", "") or ""),
                prerequisites=prerequisites,
                scope=scope,
                source_sha=str(getattr(args, "source_sha", "") or ""),
                rollback_ref=str(getattr(args, "rollback_ref", "") or ""),
                recipe_id=getattr(args, "recipe_id", None),
                target_files=targets or None,
            )
            if want_json:
                print(json.dumps(recipe, ensure_ascii=False, indent=2))
            else:
                print(f"Promoted project recipe {recipe['id']} "
                      f"v{recipe['version']} [active]")
            return 0
        rid = str(getattr(args, "recipe_id", "") or
                  getattr(args, "target", "") or "").strip()
        if action == "show":
            if not rid:
                print("recipes show: recipe id is required", file=sys.stderr)
                return 2
            recipe = er_mod.get_project_recipe(root, rid, cfg=cfg)
            if recipe is None:
                print(f"recipes show: unknown project recipe {rid!r}",
                      file=sys.stderr)
                return 2
            if want_json:
                print(json.dumps(recipe, ensure_ascii=False, indent=2))
            else:
                print(f"{recipe['id']} v{recipe['version']} "
                      f"[{recipe['status']}]")
                print(f"  problem: {recipe.get('problem')}")
                print(f"  fix: {recipe.get('fix')}")
                print("  verification: "
                      f"{recipe.get('verification_rationale')}")
                if recipe.get("stale_reason"):
                    print(f"  stale_reason: {recipe.get('stale_reason')}")
            return 0
        if action == "verify":
            if not rid:
                print("recipes verify: recipe id is required", file=sys.stderr)
                return 2
            recipe = er_mod.verify_project_recipe(root, rid, cfg=cfg)
            if want_json:
                print(json.dumps(recipe, ensure_ascii=False, indent=2))
            else:
                print(f"Verified project recipe {recipe['id']} "
                      f"v{recipe['version']} [active]")
            return 0
        if action in ("retire", "contradict"):
            if not rid:
                print("recipes retire: recipe id is required", file=sys.stderr)
                return 2
            recipe = er_mod.contradict_project_recipe(
                root, rid, str(getattr(args, "reason", "") or ""))
            if want_json:
                print(json.dumps(recipe, ensure_ascii=False, indent=2))
            else:
                print(f"Retired project recipe {recipe['id']} "
                      f"[{recipe['status']}]")
            return 0
        # Optional helper action: quiet suggestion preview for a task.
        if action == "suggest":
            task = str(getattr(args, "task", "") or "")
            picked = skills_mod.project_recipe_suggestions(
                root, task, cfg=cfg)
            rendered = er_mod.render_project_recipes(root, task, cfg=cfg)
            if want_json:
                print(json.dumps({"ok": True, "selected": picked,
                                  "rendered": rendered},
                                 ensure_ascii=False, indent=2))
            else:
                print(rendered or "(no matching active project recipes)")
            return 0
    except (er_mod.ProjectRecipeError, er_mod.RecipeError, OSError,
            ValueError) as exc:
        if want_json:
            print(json.dumps({"ok": False, "error": str(exc)},
                             ensure_ascii=False))
        else:
            print(f"recipes {action}: {exc}", file=sys.stderr)
        return 2
    print(f"recipes: unknown action {action!r}", file=sys.stderr)
    return 2


def _cmd_rules(args) -> int:
    """`pdc rules list|promote-sensor|sensors|run`: rule-to-sensor promotion
    and deterministic offline sensor execution."""
    from .. import sensor_promotion as sp_mod

    action = str(getattr(args, "rules_action", "") or "list").strip().lower()
    root = _root(args)
    want_json = bool(getattr(args, "json", False))
    if action in ("list", "candidates"):
        candidates = sp_mod.list_rule_candidates(root)
        if want_json:
            print(json.dumps({"ok": True, "candidates": candidates},
                             ensure_ascii=False, indent=2))
            return 0
        if not candidates:
            print("No recurring rules found in .pedacito/rules.md or "
                  "AGENTS.md.")
            return 0
        for cand in candidates:
            print(f"  {cand['id']} [{cand['source']}] "
                  f"({cand['suggested_kind']}) {cand['rule']}")
        return 0
    if action == "promote-sensor":
        rule_text = str(getattr(args, "rule_opt", "") or
                        getattr(args, "rule", "") or "").strip()
        if not rule_text:
            print("rules promote-sensor: rule text or candidate id is "
                  "required", file=sys.stderr)
            return 2
        # Allow passing a candidate id from `pdc rules list`.
        for cand in sp_mod.list_rule_candidates(root):
            if cand.get("id") == rule_text:
                rule_text = str(cand.get("rule") or rule_text)
                break
        kind = str(getattr(args, "kind", "pytest") or "pytest")
        scope = list(getattr(args, "scope", []) or [])
        result = sp_mod.promote_rule_to_sensor(
            root, rule_text, kind=kind,
            rule_id=getattr(args, "rule_id", None),
            command=getattr(args, "command", None),
            scope=scope,
            dry_run=bool(getattr(args, "dry_run", False)),
            remove_from_source=bool(
                getattr(args, "remove_from_source", False)),
        )
        if want_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif not result.get("ok"):
            print(f"rules promote-sensor: {result.get('error')}",
                  file=sys.stderr)
        else:
            label = "Preview" if result.get("dry_run") else "Promoted"
            print(f"{label} sensor {result.get('id')} "
                  f"({result.get('kind')}): {result.get('command')}")
            if result.get("test_file"):
                print(f"  test_file: {result.get('test_file')}")
            if result.get("config_file"):
                print(f"  config_file: {result.get('config_file')}")
            for warning in result.get("warnings") or []:
                print(f"  warning: {warning}")
        return 0 if result.get("ok") else 2
    if action == "sensors":
        sensors = sp_mod.list_sensors(root)
        if want_json:
            print(json.dumps({"ok": True, "sensors": sensors},
                             ensure_ascii=False, indent=2))
            return 0
        if not sensors:
            print("No promoted sensors registered.")
            return 0
        for sensor in sensors:
            print(f"  {sensor.get('id')} ({sensor.get('kind')}) "
                  f"[{sensor.get('status')}]: {sensor.get('command')}")
        return 0
    if action == "run":
        sensor_id = str(getattr(args, "sensor_id", "") or "").strip()
        if sensor_id:
            result = sp_mod.run_sensor(
                root, sensor_id,
                timeout=int(getattr(args, "timeout", 30) or 30))
        else:
            result = sp_mod.run_sensors(root)
        if want_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            rows = result.get("results") if "results" in result \
                else [result]
            for row in rows:
                print(f"  {row.get('sensor_id')}: {row.get('status')} -- "
                      f"{row.get('reason')}")
        return 0 if result.get("passed") else 1
    print(f"rules: unknown action {action!r}", file=sys.stderr)
    return 2


__all__ = ["_cmd_recipes", "_cmd_rules"]
