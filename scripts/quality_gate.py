"""WP-4201B: Continuous quality gate runner (dead-code, perf, prompt-bloat).

Pure Python 3.11+ stdlib + existing pedacito dependencies.
Cross-platform (Linux, macOS, Windows); argv-only subprocesses (shell=False).

Usage:
    python scripts/quality_gate.py --all --multiplier 2.0
    python scripts/quality_gate.py --dead-code --json
    python scripts/quality_gate.py --perf --multiplier 1.5
    python scripts/quality_gate.py --prompt-bloat
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BUDGET_PATH = REPO_ROOT / "perf_budget.json"
DEFAULT_ALLOWLIST_PATH = REPO_ROOT / "scripts" / "dead_code_allowlist.json"

_REQUIRED_PERF_KEYS = (
    "cold_import_pedacito_ms",
    "cold_import_cli_ms",
    "index_fixture_50_files_ms",
    "gui_api_state_poll_ms",
    "session_store_query_ms",
    "session_fts_search_ms",
    "index_fts_query_ms",
    "index_incremental_file_ms",
    "gui_tab_switch_state_ms",
    "read_batch_overhead_ms",
    "lean_prompt_max_tokens",
    "standard_gather_prompt_max_tokens",
)

_VULTURE_LINE_RE = re.compile(
    r"^(?P<path>.+?):(?P<line>\d+):\s+unused\s+(?P<kind>function|class)\s+"
    r"'(?P<name>[A-Za-z_]\w*)'"
)

# WP-8204b: categorized allowlist schema (v2). The union of all sections is
# flattened back into the legacy 'modules'/'symbols' views for the sweep.
_ALLOWLIST_CATEGORIES = ("public_api", "dynamic_cli_entrypoint", "test_helper")
_ALLOWLIST_MODULE_KEY_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
_ALLOWLIST_SYMBOL_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_/]*\.py::[A-Za-z_]\w*")


def load_perf_budget(path: Path = DEFAULT_BUDGET_PATH) -> dict[str, Any]:
    """Load and validate perf_budget.json."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("perf_budget.json must have schema_version == 1")
    budgets = data.get("budgets")
    if not isinstance(budgets, dict):
        raise ValueError("perf_budget.json missing 'budgets' object")
    for key in _REQUIRED_PERF_KEYS:
        if key not in budgets or not isinstance(budgets[key], dict):
            raise ValueError(f"perf_budget.json missing budget entry: {key}")
    for key in (
        "cold_import_pedacito_ms",
        "cold_import_cli_ms",
        "index_fixture_50_files_ms",
        "gui_api_state_poll_ms",
        "session_store_query_ms",
        "session_fts_search_ms",
        "index_fts_query_ms",
        "index_incremental_file_ms",
        "gui_tab_switch_state_ms",
        "read_batch_overhead_ms",
    ):
        entry = budgets[key]
        if float(entry.get("max_ms", 0)) <= 0 or int(entry.get("median_of", 0)) < 1:
            raise ValueError(f"Invalid timing budget for {key}: {entry!r}")
    for key in ("lean_prompt_max_tokens", "standard_gather_prompt_max_tokens"):
        entry = budgets[key]
        if int(entry.get("max_tokens", 0)) <= 0:
            raise ValueError(f"Invalid token budget for {key}: {entry!r}")
    return data


def _allowlist_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """json object_pairs_hook that rejects duplicate keys within one object
    (plain json.loads would silently keep only the last occurrence)."""
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"dead_code_allowlist.json has duplicate key: {key!r}")
        out[key] = value
    return out


def _validate_allowlist_entries(
    modules: Any, symbols: Any, where: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate one allowlist section's 'modules'/'symbols' entry dicts."""
    if not isinstance(modules, dict) or not isinstance(symbols, dict):
        raise ValueError(f"{where} must define 'modules' and 'symbols' dicts")
    for key, reason in modules.items():
        if not isinstance(key, str) or not _ALLOWLIST_MODULE_KEY_RE.fullmatch(key):
            raise ValueError(f"{where} has invalid module key: {key!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"{where} module {key!r} needs a non-empty reason string")
    for key, reason in symbols.items():
        if not isinstance(key, str) or not _ALLOWLIST_SYMBOL_KEY_RE.fullmatch(key):
            raise ValueError(
                f"{where} has invalid symbol key: {key!r} (expected 'path/to/file.py::name')"
            )
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"{where} symbol {key!r} needs a non-empty reason string")
    return modules, symbols


def load_dead_code_allowlist(
    path: Path = DEFAULT_ALLOWLIST_PATH,
) -> dict[str, Any]:
    """Load and validate scripts/dead_code_allowlist.json.

    Schema v1 (legacy): flat top-level 'modules' and 'symbols' dicts, accepted
    unchanged for backwards compatibility. Schema v2 (WP-8204b): a 'categories'
    object with the required sections 'public_api', 'dynamic_cli_entrypoint'
    and 'test_helper', each holding optional 'modules'/'symbols' dicts with
    documented reasons and no entries duplicated across sections. For v2 the
    returned dict also exposes merged flat 'modules'/'symbols' views so
    existing consumers (check_dead_code, vulture bypass) keep working.
    """
    data = json.loads(
        Path(path).read_text(encoding="utf-8"),
        object_pairs_hook=_allowlist_object_pairs,
    )
    if not isinstance(data, dict):
        raise ValueError("dead_code_allowlist.json must be a JSON object")
    version = data.get("schema_version")
    if version == 1:
        modules = data.get("modules")
        symbols = data.get("symbols")
        if not isinstance(modules, dict) or not isinstance(symbols, dict):
            raise ValueError("dead_code_allowlist.json must define 'modules' and 'symbols' dicts")
        return data
    if version != 2:
        raise ValueError("dead_code_allowlist.json must have schema_version == 1 or 2")
    categories = data.get("categories")
    if not isinstance(categories, dict):
        raise ValueError("dead_code_allowlist.json schema v2 requires a 'categories' object")
    missing = [c for c in _ALLOWLIST_CATEGORIES if c not in categories]
    if missing:
        raise ValueError(
            f"dead_code_allowlist.json missing required categories: {', '.join(missing)}"
        )
    unknown = sorted(set(categories) - set(_ALLOWLIST_CATEGORIES))
    if unknown:
        raise ValueError(
            f"dead_code_allowlist.json has unknown categories: {', '.join(unknown)}"
        )
    flat_modules: dict[str, Any] = {}
    flat_symbols: dict[str, Any] = {}
    for cat in _ALLOWLIST_CATEGORIES:
        section = categories[cat]
        if not isinstance(section, dict):
            raise ValueError(f"dead_code_allowlist.json category {cat!r} must be an object")
        extra = sorted(set(section) - {"modules", "symbols"})
        if extra:
            raise ValueError(
                f"dead_code_allowlist.json category {cat!r} has unknown keys: {', '.join(extra)}"
            )
        modules, symbols = _validate_allowlist_entries(
            section.get("modules", {}), section.get("symbols", {}), f"category {cat!r}"
        )
        for key, reason in modules.items():
            if key in flat_modules:
                raise ValueError(f"module {key!r} is allowlisted in multiple categories")
            flat_modules[key] = reason
        for key, reason in symbols.items():
            if key in flat_symbols:
                raise ValueError(f"symbol {key!r} is allowlisted in multiple categories")
            flat_symbols[key] = reason
    return {**data, "modules": flat_modules, "symbols": flat_symbols}


def _resolve_import_module(
    cur_mod: str, level: int, module: str | None, is_pkg: bool
) -> str | None:
    if level == 0:
        return module
    parts = cur_mod.split(".") if is_pkg else cur_mod.split(".")[:-1]
    if level - 1 > len(parts):
        return None
    base = parts[: len(parts) - (level - 1)]
    return ".".join(base + module.split(".")) if module else ".".join(base)


def _dotted_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _pyproject_entry_targets(
    root: Path, mod_to_rel: dict[str, str] | None = None
) -> tuple[set[str], set[tuple[str, str]]]:
    """Read [project.scripts] module and symbol entrypoints from pyproject.toml."""
    entry_mods: set[str] = set()
    entry_syms: set[tuple[str, str]] = set()
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return entry_mods, entry_syms
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return entry_mods, entry_syms
    scripts = data.get("project", {}).get("scripts", {})
    if isinstance(scripts, dict):
        for target in scripts.values():
            if not isinstance(target, str) or ":" not in target:
                continue
            mod_name, _, attr = target.partition(":")
            mod_name = mod_name.strip()
            attr = attr.strip().split(".", 1)[0]
            if mod_name.startswith("pedacito"):
                entry_mods.add(mod_name)
                if attr:
                    rel = (mod_to_rel or {}).get(
                        mod_name, mod_name.replace(".", "/") + ".py"
                    )
                    entry_syms.add((rel, attr))
    return entry_mods, entry_syms


def _is_route_decorated(node: ast.AST) -> bool:
    decs = getattr(node, "decorator_list", ()) or ()
    for dec in decs:
        if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name):
            if dec.func.id in ("get", "post"):
                return True
    return False


def _run_vulture_optional(
    root: Path,
    pkg_dir: Path,
    allow_modules: set[str],
    allow_symbols: set[str],
    route_symbols: set[str],
) -> dict[str, Any]:
    """Invoke vulture if present on PATH (argv-only, shell=False)."""
    exe = shutil.which("vulture")
    if not exe:
        return {"available": False, "findings": []}
    proc = subprocess.run(
        [exe, "--min-confidence", "80", str(pkg_dir)],
        cwd=str(root),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    findings: list[dict[str, Any]] = []
    for raw_line in (proc.stdout or "").splitlines():
        m = _VULTURE_LINE_RE.match(raw_line.strip())
        if not m:
            continue
        raw_path = Path(m.group("path"))
        try:
            rel = (
                raw_path.resolve().relative_to(root.resolve()).as_posix()
                if raw_path.is_absolute()
                else raw_path.as_posix()
            )
        except ValueError:
            rel = raw_path.as_posix()
        name = m.group("name")
        sym_key = f"{rel}::{name}"
        mod_name = rel[:-3].replace("/", ".") if rel.endswith(".py") else rel
        if mod_name.endswith(".__init__"):
            mod_name = mod_name[: -len(".__init__")]
        if sym_key in allow_symbols or sym_key in route_symbols or mod_name in allow_modules:
            continue
        findings.append(
            {
                "file": rel,
                "line": int(m.group("line")),
                "kind": m.group("kind"),
                "name": name,
                "symbol": sym_key,
            }
        )
    return {"available": True, "returncode": proc.returncode, "findings": findings}


def check_dead_code(
    root: Path = REPO_ROOT,
    allowlist_path: Path | None = None,
    *,
    pkg_name: str = "pedacito",
    use_vulture: bool = True,
) -> dict[str, Any]:
    """AST module/function/class reachability sweep over `<root>/<pkg_name>/`."""
    root = Path(root).resolve()
    allow_path = Path(allowlist_path) if allowlist_path else (root / "scripts" / "dead_code_allowlist.json")
    allowlist = load_dead_code_allowlist(allow_path)
    allow_modules = set(allowlist.get("modules", {}).keys())
    allow_symbols = set(allowlist.get("symbols", {}).keys())
    categories = allowlist.get("categories")
    category_counts = (
        {
            cat: {
                "modules": len(sec.get("modules", {})),
                "symbols": len(sec.get("symbols", {})),
            }
            for cat, sec in categories.items()
        }
        if isinstance(categories, dict)
        else None
    )

    pkg_dir = root / pkg_name
    if not pkg_dir.is_dir():
        raise FileNotFoundError(f"Package directory not found: {pkg_dir.as_posix()}")

    # Bundled starter_extensions/ are dynamically loaded example payloads
    # (not part of the importable core graph), so they are not dead code.
    py_files = sorted(
        p for p in pkg_dir.rglob("*.py")
        if "__pycache__" not in p.parts
        and "starter_extensions"
        not in p.relative_to(pkg_dir).parts
    )
    mod_to_rel: dict[str, str] = {}
    rel_to_mod: dict[str, str] = {}
    trees: dict[str, ast.Module] = {}
    defs_by_rel: dict[str, dict[str, ast.AST]] = {}
    route_symbols: set[str] = set()
    static_all: dict[str, set[str]] = {}
    dynamic_all: set[str] = set()

    for p in py_files:
        rel = p.relative_to(root).as_posix()
        parts = p.relative_to(root).with_suffix("").parts
        is_pkg = p.name == "__init__.py"
        mod = ".".join(parts[:-1]) if is_pkg else ".".join(parts)
        mod_to_rel[mod] = rel
        rel_to_mod[rel] = mod
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=rel)
        trees[rel] = tree
        defs: dict[str, ast.AST] = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name.startswith("__") and node.name.endswith("__"):
                    continue
                defs[node.name] = node
                if _is_route_decorated(node):
                    route_symbols.add(f"{rel}::{node.name}")
            elif isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
            ):
                # WP-8205a: a literal __all__ pins the star-import surface;
                # a computed one (e.g. routes/_context.py) exports every
                # non-dunder global at runtime.
                if isinstance(node.value, (ast.List, ast.Tuple, ast.Set)) and all(
                    isinstance(e, ast.Constant) and isinstance(e.value, str)
                    for e in node.value.elts
                ):
                    static_all[rel] = {e.value for e in node.value.elts}
                    dynamic_all.discard(rel)
                else:
                    dynamic_all.add(rel)
                    static_all.pop(rel, None)
        defs_by_rel[rel] = defs

    # 1. Module reachability from package entrypoints + allowlisted modules
    entry_mods, entry_syms = _pyproject_entry_targets(root, mod_to_rel)
    mod_seeds = {pkg_name, f"{pkg_name}.__main__", f"{pkg_name}.cli"} | entry_mods | allow_modules
    mod_deps: dict[str, set[str]] = {}
    file_sym_imports: dict[str, dict[str, set[tuple[str, str]]]] = {}
    file_mod_aliases: dict[str, dict[str, set[str]]] = {}
    star_imports: dict[str, set[str]] = {}

    for p in py_files:
        rel = p.relative_to(root).as_posix()
        is_pkg = p.name == "__init__.py"
        cur_mod = rel_to_mod[rel]
        deps: set[str] = set()
        sym_map: dict[str, set[tuple[str, str]]] = {}
        mod_map: dict[str, set[str]] = {}
        for node in ast.walk(trees[rel]):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in mod_to_rel:
                        deps.add(alias.name)
                        if alias.asname:
                            mod_map.setdefault(alias.asname, set()).add(mod_to_rel[alias.name])
                        elif "." not in alias.name:
                            mod_map.setdefault(alias.name, set()).add(mod_to_rel[alias.name])
            elif isinstance(node, ast.ImportFrom):
                target_mod = _resolve_import_module(
                    cur_mod, node.level, node.module, is_pkg
                )
                if not target_mod or not (
                    target_mod == pkg_name or target_mod.startswith(pkg_name + ".")
                ):
                    continue
                if target_mod in mod_to_rel:
                    deps.add(target_mod)
                for alias in node.names:
                    local = alias.asname or alias.name
                    sub_mod = f"{target_mod}.{alias.name}"
                    if sub_mod in mod_to_rel:
                        deps.add(sub_mod)
                        mod_map.setdefault(local, set()).add(mod_to_rel[sub_mod])
                    elif target_mod in mod_to_rel:
                        trel = mod_to_rel[target_mod]
                        if alias.name == "*":
                            # Expanded after every file's direct imports are
                            # known (a star import re-exports imported symbols
                            # and module aliases too, not just local defs).
                            star_imports.setdefault(rel, set()).add(trel)
                        else:
                            sym_map.setdefault(local, set()).add((trel, alias.name))
            elif (
                isinstance(node, ast.Call)
                and (
                    (isinstance(node.func, ast.Attribute)
                     and node.func.attr == "import_module")
                    or (isinstance(node.func, ast.Name)
                        and node.func.id == "import_module")
                )
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                target = node.args[0].value
                if target.startswith("."):
                    level = len(target) - len(target.lstrip("."))
                    suffix = target[level:]
                    package_parts = cur_mod.split(".")[:-1]
                    if level > 1:
                        package_parts = package_parts[: -(level - 1)]
                    target = ".".join(package_parts + ([suffix] if suffix else []))
                if target in mod_to_rel:
                    deps.add(target)
        mod_deps[cur_mod] = deps
        file_sym_imports[rel] = sym_map
        file_mod_aliases[rel] = mod_map

    # WP-8205a: the package decomposition shares namespaces between modules in
    # three ways the flat import scan must model to stay accurate:
    #   * ``from .facade import *`` re-exports the facade's imported symbols
    #     and module aliases, not just its local definitions (the gui route
    #     modules pull their whole shared context from routes/_context.py);
    #   * ``globals().update(vars(mod))`` merges another module's public
    #     namespace wholesale (the CLI cmd modules share cli/common.py);
    #   * ``bind_routes(namespace)`` rebinds route-module functions into the
    #     host module's globals (modeled further below).
    ns_merges: dict[str, set[str]] = {}
    for rel, tree in trees.items():
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "update"
                and isinstance(node.func.value, ast.Call)
                and isinstance(node.func.value.func, ast.Name)
                and node.func.value.func.id == "globals"
            ):
                continue
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Name)
                    and sub.func.id == "vars"
                    and len(sub.args) == 1
                    and isinstance(sub.args[0], ast.Name)
                ):
                    for trel in file_mod_aliases.get(rel, {}).get(sub.args[0].id, ()):
                        ns_merges.setdefault(rel, set()).add(trel)

    def surface_names(trel: str, respect_all: bool) -> set[str]:
        """Names a star import (respect_all) or a vars() namespace merge
        copies out of module ``trel``."""
        names = set(defs_by_rel.get(trel, {}))
        names |= file_sym_imports.get(trel, {}).keys()
        names |= file_mod_aliases.get(trel, {}).keys()
        if respect_all:
            if trel in static_all:
                return set(static_all[trel])
            if trel not in dynamic_all:
                return {n for n in names if not n.startswith("_")}
        return {n for n in names if not n.startswith("__")}

    # Fixpoint: re-export chains and cycles settle once no map grows.
    changed = True
    while changed:
        changed = False
        for rel in sorted(set(star_imports) | set(ns_merges)):
            sym_map = file_sym_imports.setdefault(rel, {})
            mod_map = file_mod_aliases.setdefault(rel, {})
            sources = [(trel, True) for trel in sorted(star_imports.get(rel, ()))]
            sources += [(trel, False) for trel in sorted(ns_merges.get(rel, ()))]
            for trel, respect_all in sources:
                for name in surface_names(trel, respect_all):
                    add_syms = set(file_sym_imports.get(trel, {}).get(name, ()))
                    if name in defs_by_rel.get(trel, {}):
                        add_syms.add((trel, name))
                    if add_syms and not add_syms <= sym_map.get(name, set()):
                        sym_map.setdefault(name, set()).update(add_syms)
                        changed = True
                    add_mods = file_mod_aliases.get(trel, {}).get(name, set())
                    if add_mods and not add_mods <= mod_map.get(name, set()):
                        mod_map.setdefault(name, set()).update(add_mods)
                        changed = True

    def resolve_sym(
        rel: str, name: str, seen: set[tuple[str, str]] | None = None
    ) -> set[tuple[str, str]]:
        if seen is None:
            seen = set()
        if (rel, name) in seen:
            return set()
        seen.add((rel, name))
        out: set[tuple[str, str]] = set()
        if name in defs_by_rel.get(rel, {}):
            out.add((rel, name))
        for trel, tname in file_sym_imports.get(rel, {}).get(name, ()):
            out |= resolve_sym(trel, tname, seen)
        return out

    # ``bind_routes(namespace)`` (gui/routes/__init__.py) rebinds every
    # route-module function into the host module's globals. Therefore:
    #   (a) the host may reference route symbols it never imports statically;
    #   (b) route function bodies resolve free names against the host namespace
    #       (e.g. server.py's list_dir / plan_payload / shutdown_server);
    #   (c) relative imports inside those bodies resolve against the host's
    #       package (``from .. import trace_store`` in a rebound route handler
    #       means pedacito.trace_store, not pedacito.gui.trace_store).
    rebound_into: dict[str, str] = {}
    for rel, tree in trees.items():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            fname = (
                func.id if isinstance(func, ast.Name)
                else func.attr if isinstance(func, ast.Attribute)
                else None
            )
            if fname != "bind_routes":
                continue
            for mrel, mname in resolve_sym(rel, fname):
                if mname != "bind_routes":
                    continue
                m_mod = rel_to_mod[mrel]
                bound = sorted({
                    srel
                    for alias_rels in file_mod_aliases.get(mrel, {}).values()
                    for srel in alias_rels
                    if rel_to_mod[srel].startswith(m_mod + ".")
                })
                for srel in bound:
                    rebound_into[srel] = rel
                    host_sym = file_sym_imports.setdefault(rel, {})
                    host_mod_map = file_mod_aliases.setdefault(rel, {})
                    for name in defs_by_rel.get(srel, {}):
                        if not name.startswith("__"):
                            host_sym.setdefault(name, set()).add((srel, name))
                    for name, tgts in list(file_sym_imports.get(srel, {}).items()):
                        if not name.startswith("__"):
                            host_sym.setdefault(name, set()).update(tgts)
                    for name, mods in list(file_mod_aliases.get(srel, {}).items()):
                        if not name.startswith("__"):
                            host_mod_map.setdefault(name, set()).update(mods)

    for srel, host_rel in sorted(rebound_into.items()):
        host_mod = rel_to_mod[host_rel]
        host_is_pkg = host_rel.endswith("/__init__.py")
        deps = mod_deps.setdefault(rel_to_mod[srel], set())
        sym_map = file_sym_imports.setdefault(srel, {})
        mod_map = file_mod_aliases.setdefault(srel, {})
        for top in trees[srel].body:
            if not isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(top):
                if not (isinstance(node, ast.ImportFrom) and node.level > 0):
                    continue
                target_mod = _resolve_import_module(
                    host_mod, node.level, node.module, host_is_pkg
                )
                if not target_mod or not (
                    target_mod == pkg_name or target_mod.startswith(pkg_name + ".")
                ):
                    continue
                if target_mod in mod_to_rel:
                    deps.add(target_mod)
                for alias in node.names:
                    local = alias.asname or alias.name
                    sub_mod = f"{target_mod}.{alias.name}"
                    if sub_mod in mod_to_rel:
                        deps.add(sub_mod)
                        mod_map.setdefault(local, set()).add(mod_to_rel[sub_mod])
                    elif target_mod in mod_to_rel:
                        trel = mod_to_rel[target_mod]
                        if alias.name == "*":
                            for sname in defs_by_rel.get(trel, {}):
                                sym_map.setdefault(sname, set()).add((trel, sname))
                        else:
                            sym_map.setdefault(local, set()).add((trel, alias.name))

    reachable_mods: set[str] = set()
    mod_queue = [m for m in mod_seeds if m in mod_to_rel]
    while mod_queue:
        m = mod_queue.pop()
        if m in reachable_mods:
            continue
        reachable_mods.add(m)
        for nxt in mod_deps.get(m, ()):
            if nxt not in reachable_mods:
                mod_queue.append(nxt)
    # Importing a submodule always imports its parent packages first, so a
    # package whose children are imported directly (e.g. loop/phases, whose
    # __init__ stays import-light) is reachable too.
    for m in sorted(reachable_mods):
        parts = m.split(".")
        for i in range(1, len(parts)):
            ancestor = ".".join(parts[:i])
            if ancestor in mod_to_rel:
                reachable_mods.add(ancestor)

    unreachable_modules = [
        {"module": m, "file": mod_to_rel[m]}
        for m in sorted(set(mod_to_rel) - reachable_mods)
    ]

    # 2. Symbol (function / class) reachability across pedacito/
    def extract_edges(
        rel: str, nodes: list[ast.AST], contexts: list[str] | None = None
    ) -> set[tuple[str, str]]:
        """Reference edges out of ``nodes``. ``contexts`` lists the module
        namespaces the code resolves names against: its own file, plus the
        bind_routes host for rebound route functions."""
        edges: set[tuple[str, str]] = set()
        ctxs = contexts if contexts is not None else [rel]
        for n in nodes:
            for sub in ast.walk(n):
                if isinstance(sub, ast.Name) and not isinstance(sub.ctx, ast.Store):
                    for ctx in ctxs:
                        edges |= resolve_sym(ctx, sub.id)
                elif isinstance(sub, ast.Attribute):
                    matched = False
                    for ctx in ctxs:
                        mod_imp = file_mod_aliases.get(ctx, {})
                        if isinstance(sub.value, ast.Name) and sub.value.id in mod_imp:
                            matched = True
                            for trel in mod_imp[sub.value.id]:
                                edges |= resolve_sym(trel, sub.attr)
                    if not matched:
                        dn = _dotted_name(sub.value)
                        if dn and dn in mod_to_rel:
                            edges |= resolve_sym(mod_to_rel[dn], sub.attr)
                elif isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    if sub.value.isidentifier():
                        for ctx in ctxs:
                            if sub.value in defs_by_rel.get(ctx, {}):
                                edges.add((ctx, sub.value))
        return edges

    top_edges: dict[str, set[tuple[str, str]]] = {}
    def_edges: dict[tuple[str, str], set[tuple[str, str]]] = {}

    for p in py_files:
        rel = p.relative_to(root).as_posix()
        tree = trees[rel]
        contexts = [rel, rebound_into[rel]] if rel in rebound_into else None
        top_nodes: list[ast.AST] = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in defs_by_rel[rel]:
                    top_nodes.extend(node.decorator_list)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        top_nodes.extend(node.args.defaults)
                        top_nodes.extend(d for d in node.args.kw_defaults if d is not None)
                        # Signature annotations are real symbol references
                        # (e.g. a Protocol used only in a public signature).
                        sig: list[ast.AST] = [
                            a.annotation
                            for a in (
                                *node.args.posonlyargs,
                                *node.args.args,
                                *node.args.kwonlyargs,
                            )
                            if a.annotation is not None
                        ]
                        for extra in (node.args.vararg, node.args.kwarg):
                            if extra is not None and extra.annotation is not None:
                                sig.append(extra.annotation)
                        if node.returns is not None:
                            sig.append(node.returns)
                        body_nodes = list(node.body) + sig
                    else:
                        top_nodes.extend(node.bases)
                        top_nodes.extend(node.keywords)
                        body_nodes = list(node.body)
                    def_edges[(rel, node.name)] = extract_edges(
                        rel, body_nodes, contexts
                    )
            else:
                top_nodes.append(node)
        top_edges[rel] = extract_edges(rel, top_nodes)

    sym_queue: list[tuple[str, str]] = []
    for sym_key in entry_syms:
        # Follow facade re-exports: a console-script target may be defined in
        # a submodule and only re-exported by the entrypoint package.
        sym_queue.extend(resolve_sym(sym_key[0], sym_key[1]))
    default_cli = mod_to_rel.get(f"{pkg_name}.cli", f"{pkg_name}/cli.py")
    if "main" in defs_by_rel.get(default_cli, {}):
        sym_queue.append((default_cli, "main"))
    # Module-level statements run when reachable modules are imported
    for mod in reachable_mods:
        rel = mod_to_rel[mod]
        sym_queue.extend(top_edges.get(rel, ()))
    # Route-registered handlers (@get/@post) and allowlisted symbols
    for sym_key in route_symbols | allow_symbols:
        rel, _, name = sym_key.partition("::")
        if name in defs_by_rel.get(rel, {}):
            sym_queue.append((rel, name))

    reachable_syms: set[tuple[str, str]] = set()
    while sym_queue:
        item = sym_queue.pop()
        if item in reachable_syms:
            continue
        reachable_syms.add(item)
        for nxt in def_edges.get(item, ()):
            if nxt not in reachable_syms:
                sym_queue.append(nxt)

    unreachable_symbols: list[dict[str, Any]] = []
    for rel in sorted(defs_by_rel):
        for name, node in sorted(defs_by_rel[rel].items(), key=lambda kv: kv[1].lineno):
            if (rel, name) not in reachable_syms:
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                unreachable_symbols.append(
                    {
                        "file": rel,
                        "line": node.lineno,
                        "kind": kind,
                        "name": name,
                        "symbol": f"{rel}::{name}",
                    }
                )

    vulture_res = (
        _run_vulture_optional(root, pkg_dir, allow_modules, allow_symbols, route_symbols)
        if use_vulture
        else {"available": False, "findings": []}
    )

    ok = (
        not unreachable_modules
        and not unreachable_symbols
        and not vulture_res["findings"]
    )
    return {
        "ok": ok,
        "scanned_files": len(py_files),
        "allowlisted_modules": len(allow_modules),
        "allowlisted_symbols": len(allow_symbols),
        "allowlist_categories": category_counts,
        "unreachable_modules": unreachable_modules,
        "unreachable_symbols": unreachable_symbols,
        "vulture": vulture_res,
    }


def _measure_cold_import_ms(root: Path, median_of: int) -> tuple[float, list[float]]:
    samples: list[float] = []
    for _ in range(median_of):
        t0 = time.perf_counter()
        subprocess.run(
            [sys.executable, "-c", "import pedacito"],
            cwd=str(root),
            shell=False,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        samples.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(samples), samples


def _measure_cold_import_cli_ms(root: Path, median_of: int) -> tuple[float, list[float]]:
    samples: list[float] = []
    for _ in range(median_of):
        t0 = time.perf_counter()
        subprocess.run(
            [sys.executable, "-c", "import pedacito.cli"],
            cwd=str(root),
            shell=False,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        samples.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(samples), samples


def _measure_index_fixture_ms(median_of: int) -> tuple[float, list[float]]:
    from pedacito import index as index_mod
    from pedacito.config import Config

    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False

    samples: list[float] = []
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        for run_idx in range(median_of):
            proj = base / f"fixture_{run_idx}"
            proj.mkdir(parents=True, exist_ok=True)
            for i in range(50):
                (proj / f"mod_{i:02d}.py").write_text(
                    f'"""Module {i}."""\n\n'
                    f"def fn_{i}(x: int) -> int:\n"
                    f"    return x + {i}\n\n"
                    f"class Worker_{i}:\n"
                    f"    def run(self, value: int) -> int:\n"
                    f"        return fn_{i}(value)\n",
                    encoding="utf-8",
                )
            t0 = time.perf_counter()
            index_mod.build([str(proj)], cfg, root=proj, summarise=False, verbose=False)
            samples.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(samples), samples


def _measure_gui_api_state_ms(median_of: int) -> tuple[float, list[float]]:
    from pedacito.gui import server as gui_server

    handler = gui_server.GET_ROUTES["/api/state"]
    samples: list[float] = []
    for _ in range(median_of):
        t0 = time.perf_counter()
        status, body = handler({})
        elapsed = (time.perf_counter() - t0) * 1000.0
        if status != 200 or not isinstance(body, dict):
            raise RuntimeError(f"/api/state returned unexpected response: {status}")
        samples.append(elapsed)
    return statistics.median(samples), samples


def _measure_session_store_query_ms(
    median_of: int,
) -> tuple[float, list[float]]:
    """Measure a 100-turn, five-branch SessionStore query/tree workload."""
    from pedacito.session_store import SessionStore

    samples: list[float] = []
    for run_idx in range(median_of):
        with tempfile.TemporaryDirectory(prefix="pdc-session-perf-") as td:
            project = Path(td) / f"project_{run_idx}"
            project.mkdir(parents=True)
            started = time.perf_counter()
            # Keep the SQLite connection lifetime inside the temporary
            # directory lifetime; this also releases WAL/SHM files on Windows.
            with SessionStore(project) as store:
                session = store.create_session(
                    title="quality-gate benchmark", mode="chat")
                root_turn = store.append_turn(
                    session.session_id, "user", "benchmark root",
                    branch_name="main")
                for turn_idx in range(19):
                    store.append_turn(
                        session.session_id, "assistant",
                        f"main turn {turn_idx}", branch_name="main")

                branches = ["main"]
                for branch_idx in range(1, 5):
                    branch_name = f"branch-{branch_idx}"
                    store.fork_branch(
                        session.session_id, branch_name,
                        from_turn_id=root_turn.turn_id,
                        summary=f"benchmark branch {branch_idx}")
                    branches.append(branch_name)
                    for turn_idx in range(20):
                        store.append_turn(
                            session.session_id, "assistant",
                            f"{branch_name} turn {turn_idx}",
                            branch_name=branch_name)

                # There are 20 main turns and 20 new turns on each of four
                # children: exactly 100 persisted turns across five branches.
                lineages = [
                    store.lineage(session.session_id, branch_name=name)
                    for name in branches
                ]
                rendered = store.render_tree(session.session_id)
                if (len(store.list_branches(session.session_id)) != 5
                        or sum(len(lineage) for lineage in lineages) < 100
                        or not rendered):
                    raise RuntimeError("SessionStore benchmark did not build its fixture")
            samples.append((time.perf_counter() - started) * 1000.0)
    return statistics.median(samples), samples


def _measure_session_fts_search_ms(
    median_of: int,
) -> tuple[float, list[float]]:
    """Measure median FTS5 search latency over a 100-turn, five-branch store."""
    from pedacito.session_store import SessionStore

    samples: list[float] = []
    with tempfile.TemporaryDirectory(prefix="pdc-fts-perf-") as td:
        project = Path(td) / "project"
        project.mkdir(parents=True)
        # Keep the SQLite connection lifetime inside the temporary directory
        # lifetime; this also releases WAL/SHM files cleanly on Windows.
        with SessionStore(project) as store:
            session = store.create_session(
                title="fts-search benchmark", mode="chat")
            root_turn = store.append_turn(
                session.session_id, "user", "benchmark root",
                branch_name="main")
            for turn_idx in range(19):
                store.append_turn(
                    session.session_id, "assistant",
                    f"main turn {turn_idx}", branch_name="main")

            for branch_idx in range(1, 5):
                branch_name = f"branch-{branch_idx}"
                store.fork_branch(
                    session.session_id, branch_name,
                    from_turn_id=root_turn.turn_id,
                    summary=f"benchmark branch {branch_idx}")
                for turn_idx in range(20):
                    store.append_turn(
                        session.session_id, "assistant",
                        f"{branch_name} turn {turn_idx}",
                        branch_name=branch_name)

            # 20 main turns plus 20 turns on each of four branches: exactly
            # 100 persisted turns across five branches.
            if len(store.list_branches(session.session_id)) != 5:
                raise RuntimeError("FTS benchmark did not build its fixture")

            for _ in range(median_of):
                started = time.perf_counter()
                hits = store.search("turn")
                samples.append((time.perf_counter() - started) * 1000.0)
                if not hits:
                    raise RuntimeError("FTS search returned no hits")
    return statistics.median(samples), samples


def _measure_index_fts_query_ms(
    median_of: int,
) -> tuple[float, list[float]]:
    """Measure median SQLite FTS5 query latency over a small index store."""
    from pedacito import index as index_mod
    from pedacito.config import Config
    from pedacito.index_store import IndexStore

    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False

    samples: list[float] = []
    with tempfile.TemporaryDirectory(prefix="pdc-index-fts-perf-") as td:
        proj = Path(td) / "project"
        proj.mkdir(parents=True)
        for i in range(40):
            (proj / f"mod_{i:02d}.py").write_text(
                f'"""Module {i}."""\n\n'
                f"def fn_{i}(x: int) -> int:\n"
                f"    return x + {i}\n\n"
                f"class Worker_{i}:\n"
                f"    def run(self, value: int) -> int:\n"
                f"        return fn_{i}(value)\n",
                encoding="utf-8",
            )
        index_mod.build([str(proj)], cfg, root=proj, summarise=False,
                        verbose=False)
        # Keep the SQLite connection lifetime inside the temporary directory
        # lifetime (releases WAL/SHM cleanly on Windows).
        with IndexStore(proj) as store:
            for _ in range(median_of):
                started = time.perf_counter()
                hits = store.search_fts("worker run")
                samples.append((time.perf_counter() - started) * 1000.0)
                if not hits:
                    raise RuntimeError("IndexStore FTS query returned no hits")
    return statistics.median(samples), samples


def _measure_index_incremental_file_ms(
    median_of: int,
) -> tuple[float, list[float]]:
    """Measure median single-file incremental AST reindex latency."""
    from pedacito import index as index_mod
    from pedacito.config import Config

    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False

    samples: list[float] = []
    with tempfile.TemporaryDirectory(prefix="pdc-index-incr-perf-") as td:
        proj = Path(td) / "project"
        proj.mkdir(parents=True)
        for i in range(30):
            (proj / f"mod_{i:02d}.py").write_text(
                f'"""Module {i}."""\n\n'
                f"def fn_{i}(x: int) -> int:\n"
                f"    return x + {i}\n",
                encoding="utf-8",
            )
        idx = index_mod.build([str(proj)], cfg, root=proj, summarise=False,
                              verbose=False)
        rel = "mod_00.py"
        for i in range(median_of):
            (proj / rel).write_text(
                f'"""Module 0 edited {i}."""\n\n'
                f"def fn_0(x: int) -> int:\n"
                f"    return x + {i}\n\n"
                f"def extra_{i}() -> None:\n"
                f"    return None\n",
                encoding="utf-8",
            )
            started = time.perf_counter()
            index_mod.reindex_file(idx, rel, cfg, save=False)
            samples.append((time.perf_counter() - started) * 1000.0)
    return statistics.median(samples), samples


def _measure_gui_tab_switch_state_ms(
    median_of: int,
) -> tuple[float, list[float]]:
    """Measure median latency of switching GUI tabs and polling a lite state.

    Opens three extra tabs in the shared `pedacito.gui.core.REGISTRY`, then
    times a `session_ctx.use_session(...)` switch plus `STATE.status(lite=True)`
    for each sample. The extra tabs are removed from `REGISTRY` afterwards.
    """
    from pedacito import session_ctx
    from pedacito.gui import core as gui_core

    registry = gui_core.REGISTRY
    state = gui_core.STATE
    tab_ids = [f"bench-tab-{i}" for i in range(3)]
    contexts: list = []
    created: list[str] = []
    try:
        for sid in tab_ids:
            registry.create_session(session_id=sid, title=f"benchmark {sid}")
            created.append(sid)
            contexts.append(session_ctx.SessionContext(session_id=sid))

        # Warm each tab's per-State caches (user config, global config, model
        # card, recents) so the timed samples measure steady-state poll
        # latency, not one-time disk loads.
        for ctx in contexts:
            with session_ctx.use_session(ctx):
                state.status(lite=True)

        samples: list[float] = []
        for run_idx in range(median_of):
            ctx = contexts[run_idx % len(contexts)]
            started = time.perf_counter()
            with session_ctx.use_session(ctx):
                body = state.status(lite=True)
            samples.append((time.perf_counter() - started) * 1000.0)
            if not isinstance(body, dict) or body.get("session_id") != ctx.session_id:
                raise RuntimeError(
                    "STATE.status(lite=True) returned unexpected payload")
    finally:
        for sid in created:
            registry.remove(sid)
    return statistics.median(samples), samples


def _measure_read_batch_overhead_ms(
    median_of: int,
) -> tuple[float, list[float], float, list[float]]:
    """Time four small read calls through the actual concurrent batch runner.

    A serial pass over the same fixture is reported alongside the batch
    latency, so the metric shows both bounded executor overhead and its
    comparison point.
    """
    from types import SimpleNamespace

    from pedacito.interleaved import ModelTurn, ToolCall, ToolOutcome, _Loop

    batch_samples: list[float] = []
    serial_samples: list[float] = []
    for run_idx in range(median_of):
        with tempfile.TemporaryDirectory(prefix="pdc-read-batch-perf-") as td:
            files = []
            for file_idx in range(4):
                path = Path(td) / f"read_{file_idx}.txt"
                path.write_text(f"small read fixture {file_idx}\n", encoding="utf-8")
                files.append(path)

            calls = [
                ToolCall(
                    f"read-{idx}", "read", {"file": str(path)})
                for idx, path in enumerate(files)
            ]

            class ReadRunner:
                turn = 1

                @staticmethod
                def run(call):
                    text = Path(call.arguments["file"]).read_text(
                        encoding="utf-8")
                    return ToolOutcome(text)

            runner = ReadRunner()
            serial_started = time.perf_counter()
            serial_results = [runner.run(call).text for call in calls]
            serial_samples.append(
                (time.perf_counter() - serial_started) * 1000.0)

            loop = object.__new__(_Loop)
            loop.result = SimpleNamespace(
                turns=1, tool_calls=0, summary="", gate_errors=[])
            loop.runner = runner
            loop.cfg = SimpleNamespace(
                max_read_batch_workers=4, max_task_seconds=0,
                max_no_progress_steps=0)
            loop.agent = None
            loop.cancel_event = None
            loop.ws = SimpleNamespace(revision=0)
            loop.seen = set()
            loop.text_nudges = 0
            loop.no_progress = 0
            loop.t0 = time.time()
            loop.emit = lambda *_args, **_kwargs: None
            records: list[dict[str, Any]] = []
            loop._append = records.append
            loop._progress_stop = lambda: ""
            loop._action_recorder = None
            loop._pending_calls = {}
            loop._action_reply_recorded = False
            loop._turn_window = None
            loop._economy = None
            loop._economy_tool_refusals = 0
            loop._file_state_history = {}
            loop._patch_fp_history = []
            loop._patch_oscillation_recoveries = 0
            loop._patch_oscillation_detected = False
            loop._ws_state_history = []
            loop._prose_turns = []
            loop._prose_fp_counts = {}
            loop._prose_loop_recoveries = 0
            loop._attempt_id = 1
            loop._total_schema_nudges = 0
            loop._user0 = ""
            loop._system = None

            batch_started = time.perf_counter()
            loop._run_calls(ModelTurn(tool_calls=calls), calls)
            batch_samples.append(
                (time.perf_counter() - batch_started) * 1000.0)
            if not records or records[-1]["results"] != serial_results:
                raise RuntimeError("read batch runner changed read results or order")

    return (
        statistics.median(batch_samples),
        batch_samples,
        statistics.median(serial_samples),
        serial_samples,
    )


def check_perf(
    root: Path = REPO_ROOT,
    budget_path: Path = DEFAULT_BUDGET_PATH,
    *,
    multiplier: float = 1.0,
) -> dict[str, Any]:
    """Run timing benchmarks against perf_budget.json scaled by multiplier."""
    if multiplier <= 0:
        raise ValueError("--multiplier must be positive")
    root = Path(root).resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    budgets = load_perf_budget(budget_path)["budgets"]

    import_cfg = budgets["cold_import_pedacito_ms"]
    import_med, import_samples = _measure_cold_import_ms(
        root, int(import_cfg["median_of"])
    )
    import_limit = float(import_cfg["max_ms"]) * multiplier

    cli_cfg = budgets["cold_import_cli_ms"]
    cli_med, cli_samples = _measure_cold_import_cli_ms(
        root, int(cli_cfg["median_of"])
    )
    cli_limit = float(cli_cfg["max_ms"]) * multiplier

    index_cfg = budgets["index_fixture_50_files_ms"]
    index_med, index_samples = _measure_index_fixture_ms(int(index_cfg["median_of"]))
    index_limit = float(index_cfg["max_ms"]) * multiplier

    state_cfg = budgets["gui_api_state_poll_ms"]
    state_med, state_samples = _measure_gui_api_state_ms(int(state_cfg["median_of"]))
    state_limit = float(state_cfg["max_ms"]) * multiplier

    session_cfg = budgets["session_store_query_ms"]
    session_med, session_samples = _measure_session_store_query_ms(
        int(session_cfg["median_of"]))
    session_limit = float(session_cfg["max_ms"]) * multiplier

    fts_cfg = budgets["session_fts_search_ms"]
    fts_med, fts_samples = _measure_session_fts_search_ms(
        int(fts_cfg["median_of"]))
    fts_limit = float(fts_cfg["max_ms"]) * multiplier

    idx_fts_cfg = budgets["index_fts_query_ms"]
    idx_fts_med, idx_fts_samples = _measure_index_fts_query_ms(
        int(idx_fts_cfg["median_of"]))
    idx_fts_limit = float(idx_fts_cfg["max_ms"]) * multiplier

    idx_incr_cfg = budgets["index_incremental_file_ms"]
    idx_incr_med, idx_incr_samples = _measure_index_incremental_file_ms(
        int(idx_incr_cfg["median_of"]))
    idx_incr_limit = float(idx_incr_cfg["max_ms"]) * multiplier

    tab_cfg = budgets["gui_tab_switch_state_ms"]
    tab_med, tab_samples = _measure_gui_tab_switch_state_ms(
        int(tab_cfg["median_of"]))
    tab_limit = float(tab_cfg["max_ms"]) * multiplier

    batch_cfg = budgets["read_batch_overhead_ms"]
    batch_med, batch_samples, serial_med, serial_samples = (
        _measure_read_batch_overhead_ms(int(batch_cfg["median_of"])))
    batch_limit = float(batch_cfg["max_ms"]) * multiplier

    metrics = {
        "cold_import_pedacito_ms": {
            "median_ms": round(import_med, 2),
            "samples_ms": [round(x, 2) for x in import_samples],
            "base_max_ms": float(import_cfg["max_ms"]),
            "scaled_max_ms": round(import_limit, 2),
            "ok": import_med <= import_limit,
        },
        "cold_import_cli_ms": {
            "median_ms": round(cli_med, 2),
            "samples_ms": [round(x, 2) for x in cli_samples],
            "base_max_ms": float(cli_cfg["max_ms"]),
            "scaled_max_ms": round(cli_limit, 2),
            "ok": cli_med <= cli_limit,
        },
        "index_fixture_50_files_ms": {
            "median_ms": round(index_med, 2),
            "samples_ms": [round(x, 2) for x in index_samples],
            "base_max_ms": float(index_cfg["max_ms"]),
            "scaled_max_ms": round(index_limit, 2),
            "ok": index_med <= index_limit,
        },
        "gui_api_state_poll_ms": {
            "median_ms": round(state_med, 3),
            "samples_ms": [round(x, 3) for x in state_samples],
            "base_max_ms": float(state_cfg["max_ms"]),
            "scaled_max_ms": round(state_limit, 2),
            "ok": state_med <= state_limit,
        },
        "session_store_query_ms": {
            "median_ms": round(session_med, 2),
            "samples_ms": [round(x, 2) for x in session_samples],
            "base_max_ms": float(session_cfg["max_ms"]),
            "scaled_max_ms": round(session_limit, 2),
            "ok": session_med <= session_limit,
        },
        "session_fts_search_ms": {
            "median_ms": round(fts_med, 2),
            "samples_ms": [round(x, 2) for x in fts_samples],
            "base_max_ms": float(fts_cfg["max_ms"]),
            "scaled_max_ms": round(fts_limit, 2),
            "ok": fts_med <= fts_limit,
        },
        "index_fts_query_ms": {
            "median_ms": round(idx_fts_med, 2),
            "samples_ms": [round(x, 2) for x in idx_fts_samples],
            "base_max_ms": float(idx_fts_cfg["max_ms"]),
            "scaled_max_ms": round(idx_fts_limit, 2),
            "ok": idx_fts_med <= idx_fts_limit,
        },
        "index_incremental_file_ms": {
            "median_ms": round(idx_incr_med, 2),
            "samples_ms": [round(x, 2) for x in idx_incr_samples],
            "base_max_ms": float(idx_incr_cfg["max_ms"]),
            "scaled_max_ms": round(idx_incr_limit, 2),
            "ok": idx_incr_med <= idx_incr_limit,
        },
        "gui_tab_switch_state_ms": {
            "median_ms": round(tab_med, 2),
            "samples_ms": [round(x, 2) for x in tab_samples],
            "base_max_ms": float(tab_cfg["max_ms"]),
            "scaled_max_ms": round(tab_limit, 2),
            "ok": tab_med <= tab_limit,
        },
        "read_batch_overhead_ms": {
            "median_ms": round(batch_med, 3),
            "samples_ms": [round(x, 3) for x in batch_samples],
            "serial_baseline_median_ms": round(serial_med, 3),
            "serial_baseline_samples_ms": [
                round(x, 3) for x in serial_samples
            ],
            "base_max_ms": float(batch_cfg["max_ms"]),
            "scaled_max_ms": round(batch_limit, 2),
            "ok": batch_med <= batch_limit,
        },
    }
    return {
        "ok": all(m["ok"] for m in metrics.values()),
        "multiplier": multiplier,
        "metrics": metrics,
    }


def check_prompt_bloat(
    root: Path = REPO_ROOT,
    budget_path: Path = DEFAULT_BUDGET_PATH,
) -> dict[str, Any]:
    """Verify lean (two-phase & interleaved) and standard gather prompt+schema tokens."""
    root = Path(root).resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    from pedacito import interleaved, prompts, tools
    from pedacito.agent import GATHER_BASE
    from pedacito.config import Config
    from pedacito.llm import estimate_tokens

    budgets = load_perf_budget(budget_path)["budgets"]
    lean_max = int(budgets["lean_prompt_max_tokens"]["max_tokens"])
    std_max = int(budgets["standard_gather_prompt_max_tokens"]["max_tokens"])

    cfg_lean = Config()
    cfg_lean.prompt_profile = "lean"
    cfg_lean.allow_write = True
    cfg_lean.allow_shell = True
    cfg_lean.log_events = False
    cfg_lean.log_sessions = False
    cfg_lean.use_project_rules = False

    lean_tp_sys = prompts.lean_gather_system(cfg_lean)
    lean_tp_schema = tools.schema_for(cfg_lean)
    lean_tp_tokens = estimate_tokens(lean_tp_sys) + estimate_tokens(
        json.dumps(lean_tp_schema)
    )

    lean_iv_sys = prompts.lean_interleaved_system(cfg_lean)
    lean_iv_schemas = interleaved.build_tool_schemas(cfg_lean)
    lean_iv_tokens = estimate_tokens(lean_iv_sys) + estimate_tokens(
        json.dumps(lean_iv_schemas)
    )

    cfg_std = Config()
    cfg_std.log_events = False
    cfg_std.log_sessions = False
    cfg_std.use_project_rules = False
    std_sys = prompts.gather_system(cfg_std, GATHER_BASE, tools.TOOL_HELP)
    std_schema = tools.schema_for(cfg_std)
    std_tokens = estimate_tokens(std_sys) + estimate_tokens(json.dumps(std_schema))

    checks = {
        "lean_twophase": {
            "tokens": lean_tp_tokens,
            "max_tokens": lean_max,
            "ok": lean_tp_tokens <= lean_max,
        },
        "lean_interleaved": {
            "tokens": lean_iv_tokens,
            "max_tokens": lean_max,
            "ok": lean_iv_tokens <= lean_max,
        },
        "standard_gather": {
            "tokens": std_tokens,
            "max_tokens": std_max,
            "ok": std_tokens <= std_max,
        },
    }
    return {
        "ok": all(c["ok"] for c in checks.values()),
        "checks": checks,
    }


def check_lazy_imports(root: Path = REPO_ROOT) -> dict[str, Any]:
    """Verify optional/heavy modules are not eagerly imported on cold startup."""
    forbidden = ("faster_whisper", "pedacito.voice", "pedacito.trace_store")
    targets = ("pedacito", "pedacito.cli")
    checks: dict[str, dict[str, Any]] = {}
    all_ok = True

    for mod in targets:
        code = (
            "import json, sys; "
            f"import {mod}; "
            f"loaded = [m for m in {list(forbidden)!r} if m in sys.modules]; "
            "print(json.dumps(loaded))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(root),
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            all_ok = False
            checks[mod] = {
                "ok": False,
                "loaded_forbidden": [],
                "error": (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip(),
            }
            continue
        try:
            loaded = json.loads(proc.stdout.strip().splitlines()[-1])
        except Exception as exc:
            all_ok = False
            checks[mod] = {
                "ok": False,
                "loaded_forbidden": [],
                "error": f"invalid probe output: {exc}",
            }
            continue
        ok = len(loaded) == 0
        if not ok:
            all_ok = False
        checks[mod] = {
            "ok": ok,
            "loaded_forbidden": loaded,
        }

    return {"ok": all_ok, "checks": checks}


def _print_human(results: dict[str, Any]) -> None:
    if "dead_code" in results:
        dc = results["dead_code"]
        status = "PASS" if dc["ok"] else "FAIL"
        print(
            f"[dead-code] {status} (scanned={dc['scanned_files']} files, "
            f"allowlisted_modules={dc['allowlisted_modules']}, "
            f"allowlisted_symbols={dc['allowlisted_symbols']})"
        )
        if dc.get("allowlist_categories"):
            breakdown = ", ".join(
                f"{cat}={counts['modules']}m/{counts['symbols']}s"
                for cat, counts in dc["allowlist_categories"].items()
            )
            print(f"  allowlist categories: {breakdown}")
        for mod in dc["unreachable_modules"]:
            print(f"  unreachable module: {mod['module']} ({mod['file']})")
        for sym in dc["unreachable_symbols"]:
            print(f"  unreachable {sym['kind']}: {sym['symbol']} (L{sym['line']})")
        for vf in dc["vulture"]["findings"]:
            print(f"  vulture unused {vf['kind']}: {vf['symbol']} (L{vf['line']})")

    if "perf" in results:
        pf = results["perf"]
        status = "PASS" if pf["ok"] else "FAIL"
        print(f"[perf] {status} (multiplier={pf['multiplier']}x)")
        for name, m in pf["metrics"].items():
            mark = "OK" if m["ok"] else "FAIL"
            print(
                f"  {name}: {m['median_ms']} ms <= {m['scaled_max_ms']} ms "
                f"(base {m['base_max_ms']} ms) [{mark}]"
            )

    if "prompt_bloat" in results:
        pb = results["prompt_bloat"]
        status = "PASS" if pb["ok"] else "FAIL"
        print(f"[prompt-bloat] {status}")
        for name, c in pb["checks"].items():
            mark = "OK" if c["ok"] else "FAIL"
            print(f"  {name}: {c['tokens']} <= {c['max_tokens']} tokens [{mark}]")

    if "lazy_imports" in results:
        li = results["lazy_imports"]
        status = "PASS" if li["ok"] else "FAIL"
        print(f"[lazy-imports] {status}")
        for name, c in li["checks"].items():
            mark = "OK" if c["ok"] else "FAIL"
            if c.get("error"):
                print(f"  {name}: error={c['error']} [{mark}]")
            else:
                print(f"  {name}: loaded_forbidden={c['loaded_forbidden']} [{mark}]")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Pedacito continuous quality gates (dead-code, perf, prompt-bloat)."
    )
    parser.add_argument("--dead-code", action="store_true", help="Run AST dead-code reachability sweep.")
    parser.add_argument("--perf", action="store_true", help="Run performance budget benchmarks.")
    parser.add_argument("--prompt-bloat", action="store_true", help="Run prompt-token bloat guards.")
    parser.add_argument("--lazy-imports", action="store_true", help="Run cold-import lazy-loading checks.")
    parser.add_argument("--all", action="store_true", help="Run all quality gates.")
    parser.add_argument(
        "--multiplier",
        type=float,
        default=1.0,
        help="Scale max_ms ceilings for slower CI runners (default: 1.0).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    run_all = args.all or not (
        args.dead_code or args.perf or args.prompt_bloat or args.lazy_imports
    )

    results: dict[str, Any] = {}
    if run_all or args.dead_code:
        results["dead_code"] = check_dead_code(REPO_ROOT, DEFAULT_ALLOWLIST_PATH)
    if run_all or args.perf:
        results["perf"] = check_perf(
            REPO_ROOT, DEFAULT_BUDGET_PATH, multiplier=args.multiplier
        )
    if run_all or args.prompt_bloat:
        results["prompt_bloat"] = check_prompt_bloat(REPO_ROOT, DEFAULT_BUDGET_PATH)
    if run_all or args.lazy_imports:
        results["lazy_imports"] = check_lazy_imports(REPO_ROOT)

    overall_ok = all(section["ok"] for section in results.values())
    payload = {"ok": overall_ok, "gates": results}

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        _print_human(results)
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
