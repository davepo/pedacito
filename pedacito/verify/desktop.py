from __future__ import annotations

import ast

import json

import re

import textwrap

from pathlib import Path

from .. import fileio

from ..edits import locate

from .common import Finding, _prose, _resolve
from .requirements import (_WORD_RE, check_coverage, clean_task_for_coverage)
# --------------------------------------- desktop GUI / game hazards
# A tkinter calculator or a pygame arcade ships import-time traps that hang
# or crash headless verification: a top-level mainloop() (pytest never
# returns), pack/grid mixed in one container (TclError at runtime), and a
# third-party GUI import that is not installed (collection fails). All three
# are cheap AST checks on the dry-applied buffer; only NEW hazards are
# reported, so a file that already had them stays editable.

_GUI_GAME_IMPORTS = frozenset({
    "PyQt5", "PyQt6", "PySide2", "PySide6", "customtkinter", "wx", "kivy",
    "pygame", "arcade",
})
_TRY_NODES = (ast.Try,) + ((ast.TryStar,) if hasattr(ast, "TryStar") else ())


def _is_main_guard(node) -> bool:
    """True for `if __name__ == "__main__":` (either operand order)."""
    if not isinstance(node, ast.If):
        return False
    t = node.test
    if not (isinstance(t, ast.Compare) and len(t.ops) == 1
            and isinstance(t.ops[0], ast.Eq)):
        return False
    for a, b in ((t.left, t.comparators[0]), (t.comparators[0], t.left)):
        if (isinstance(a, ast.Name) and a.id == "__name__"
                and isinstance(b, ast.Constant) and b.value == "__main__"):
            return True
    return False


def _toplevel_mainloops(tree) -> list[int]:
    """Lines of .mainloop() calls that run at import time: module-level
    statements outside any function/class definition and outside an
    `if __name__ == "__main__":` body. A call inside a def is fine -- it
    only runs when someone calls the def."""
    hits: list[int] = []

    def stmts(body, guarded):
        for s in body:
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef,
                              ast.ClassDef)):
                continue
            if isinstance(s, ast.If):
                stmts(s.body, guarded or _is_main_guard(s))
                stmts(s.orelse, guarded)      # the else runs at import
                continue
            if isinstance(s, _TRY_NODES):
                stmts(s.body, guarded)
                for h in s.handlers:
                    stmts(h.body, guarded)
                stmts(s.orelse, guarded)
                stmts(s.finalbody, guarded)
                continue
            if isinstance(s, (ast.With, ast.AsyncWith, ast.For,
                              ast.AsyncFor, ast.While)):
                stmts(s.body, guarded)
                stmts(getattr(s, "orelse", []), guarded)
                continue
            if guarded:
                continue
            for n in _walk_scope(s):
                if (isinstance(n, ast.Call)
                        and isinstance(n.func, ast.Attribute)
                        and n.func.attr == "mainloop"):
                    hits.append(n.lineno)

    stmts(tree.body, False)
    return hits


def _walk_scope(scope):
    """The nodes of one function/module scope (or one statement), without
    descending into nested function/class/lambda bodies or generator
    expressions -- those run later, not at import time."""
    todo = list(ast.iter_child_nodes(scope))
    while todo:
        n = todo.pop()
        yield n
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                          ast.ClassDef, ast.Lambda, ast.GeneratorExp)):
            continue
        todo.extend(ast.iter_child_nodes(n))


def _geometry_collisions(tree) -> list[tuple[int, str]]:
    """(line, message) where one scope manages widgets with BOTH pack and
    grid: the same widget variable calling both, or two children of the
    same parent container split between the managers. Either crashes with
    _tkinter.TclError at runtime."""
    out: list[tuple[int, str]] = []
    scopes = [tree] + [n for n in ast.walk(tree)
                       if isinstance(n, (ast.FunctionDef,
                                         ast.AsyncFunctionDef))]
    for scope in scopes:
        nodes = list(_walk_scope(scope))
        # widget variable -> parent variable, from `w = Widget(parent, ...)`
        parent: dict[str, str] = {}
        for n in nodes:
            if not (isinstance(n, ast.Assign)
                    and isinstance(n.value, ast.Call)):
                continue
            call = n.value
            fname = (call.func.attr if isinstance(call.func, ast.Attribute)
                     else call.func.id if isinstance(call.func, ast.Name)
                     else "")
            if (fname[:1].isupper() and call.args
                    and isinstance(call.args[0], ast.Name)):
                for t in n.targets:
                    if isinstance(t, ast.Name):
                        parent[t.id] = call.args[0].id
        # widget variable -> {manager: first line}
        mgr: dict[str, dict[str, int]] = {}
        for n in nodes:
            if (isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and n.func.attr in ("pack", "grid")
                    and isinstance(n.func.value, ast.Name)):
                mgr.setdefault(n.func.value.id, {}).setdefault(
                    n.func.attr, n.lineno)
        for var, used in sorted(mgr.items()):
            if "pack" in used and "grid" in used:
                out.append((max(used["pack"], used["grid"]), (
                    f"widget '{var}' calls both .pack() (line "
                    f"{used['pack']}) and .grid() (line {used['grid']}): "
                    "tkinter raises TclError -- one geometry manager per "
                    "widget.")))
        by_parent: dict[str, dict[str, tuple[str, int]]] = {}
        for var, used in mgr.items():
            p = parent.get(var)
            if not p:
                continue
            for method, line in used.items():
                by_parent.setdefault(p, {}).setdefault(method, (var, line))
        for p, used in sorted(by_parent.items()):
            if "pack" not in used or "grid" not in used:
                continue
            (v1, l1), (v2, l2) = used["pack"], used["grid"]
            if v1 == v2:
                continue        # the same-widget case already flagged it
            out.append((max(l1, l2), (
                f"children of '{p}' mix geometry managers: '{v1}' packs "
                f"(line {l1}), '{v2}' grids (line {l2}) -- TclError: cannot "
                "use grid inside a container already managed by pack. Pick "
                "ONE manager per container.")))
    return out


def _missing_gui_imports(tree, path, root=None,
                         task: str = "") -> list[tuple[int, str]]:
    """(line, library) for third-party GUI/game imports that are neither
    installed in this interpreter nor declared in the project's
    requirements.txt / pyproject.toml, and that the task did not ask for."""
    wanted: dict[str, int] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            names = [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
            names = [n.module]
        else:
            continue
        for name in names:
            top = name.split(".")[0]
            if top in _GUI_GAME_IMPORTS:
                wanted.setdefault(top, n.lineno)
    if not wanted:
        return []
    dirs = {Path(path or ".").parent}
    if root:
        dirs.add(Path(root))
    declared = ""
    for d in dirs:
        for name in ("requirements.txt", "pyproject.toml"):
            try:
                declared += (d / name).read_text(
                    encoding="utf-8").lower() + "\n"
            except OSError:
                pass
    task_l = (task or "").lower()
    out: list[tuple[int, str]] = []
    import importlib.util
    for lib, line in sorted(wanted.items(), key=lambda kv: kv[1]):
        if re.search(rf"\b{re.escape(lib.lower())}\b", task_l):
            continue                    # the user asked for this library
        if lib.lower() in declared:
            continue                    # the project intends to install it
        try:
            if importlib.util.find_spec(lib) is not None:
                continue
        except Exception:
            continue                    # uncertain: never flag on a maybe
        out.append((line, lib))
    return out


_TK_VAR_ATTRS = frozenset({"StringVar", "IntVar", "BooleanVar", "DoubleVar"})


def _handles_import_error(handler) -> bool:
    """True for `except ImportError:` / `except ModuleNotFoundError:` (also
    in a tuple, also a bare `except:` -- it catches ImportError too)."""
    t = handler.type
    if t is None:
        return True
    names = t.elts if isinstance(t, ast.Tuple) else [t]
    for n in names:
        if isinstance(n, ast.Name) and n.id in ("ImportError",
                                                "ModuleNotFoundError"):
            return True
        if isinstance(n, ast.Attribute) and n.attr in ("ImportError",
                                                       "ModuleNotFoundError"):
            return True
    return False


def _tk_none_aliases(tree) -> set[str]:
    """Names set to None inside an `except ImportError:` handler -- the
    headless fallback pattern (`try: import tkinter as tk ... except
    ImportError: tk = None`). On a box without libtk the name really is
    None at runtime, so every attribute access on it must be guarded."""
    aliases: set[str] = set()
    for n in ast.walk(tree):
        if not isinstance(n, _TRY_NODES):
            continue
        for h in n.handlers:
            if not _handles_import_error(h):
                continue
            for s in h.body:
                if not (isinstance(s, ast.Assign)
                        and isinstance(s.value, ast.Constant)
                        and s.value.value is None):
                    continue
                for t in s.targets:
                    if isinstance(t, ast.Name):
                        aliases.add(t.id)
    return aliases


def _tk_guard_state(test, aliases: set[str]):
    """What an `if` test proves about a tk alias: 'present' when the body
    only runs with the alias non-None (`if tk is not None:` / `if tk:`),
    'absent' when only the ELSE does (`if tk is None:`), None otherwise."""
    if isinstance(test, ast.Name) and test.id in aliases:
        return "present"
    if (isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
            and isinstance(test.operand, ast.Name)
            and test.operand.id in aliases):
        return "absent"
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1):
        return None
    op = test.ops[0]
    sides = (test.left, test.comparators[0])
    for a, b in (sides, sides[::-1]):
        if (isinstance(a, ast.Name) and a.id in aliases
                and isinstance(b, ast.Constant) and b.value is None):
            if isinstance(op, (ast.IsNot, ast.NotEq)):
                return "present"
            if isinstance(op, (ast.Is, ast.Eq)):
                return "absent"
    return None


def _tk_none_var_hazards(tree, aliases: set[str]) -> list[tuple[int, str, str]]:
    """(line, alias, attr) for tk.StringVar/IntVar/BooleanVar/DoubleVar calls
    inside __init__ that run unguarded even though the module sets the alias
    to None on ImportError -- headless verification crashes with
    AttributeError: 'NoneType' object has no attribute 'StringVar'."""
    out: list[tuple[int, str, str]] = []

    def expr(n, guarded):
        # Deferred bodies (lambda/generator) do not run during __init__.
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                          ast.ClassDef, ast.Lambda, ast.GeneratorExp)):
            return
        if isinstance(n, ast.IfExp):    # `tk.StringVar() if tk else holder`
            state = _tk_guard_state(n.test, aliases)
            expr(n.body, guarded or state == "present")
            expr(n.orelse, guarded or state == "absent")
            return
        if (isinstance(n, ast.Call) and not guarded
                and isinstance(n.func, ast.Attribute)
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id in aliases
                and n.func.attr in _TK_VAR_ATTRS):
            out.append((n.lineno, n.func.value.id, n.func.attr))
        for c in ast.iter_child_nodes(n):
            expr(c, guarded)

    def scan(body, guarded):
        for s in body:
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef,
                              ast.ClassDef)):
                continue        # runs later, not during __init__
            if isinstance(s, ast.If):
                state = _tk_guard_state(s.test, aliases)
                scan(s.body, guarded or state == "present")
                scan(s.orelse, guarded or state == "absent")
                continue
            if isinstance(s, _TRY_NODES):
                scan(s.body, guarded)
                for h in s.handlers:
                    scan(h.body, guarded)
                scan(s.orelse, guarded)
                scan(s.finalbody, guarded)
                continue
            if isinstance(s, (ast.With, ast.AsyncWith, ast.For,
                              ast.AsyncFor, ast.While)):
                scan(s.body, guarded)
                scan(getattr(s, "orelse", []), guarded)
                continue
            expr(s, guarded)

    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        for fn in cls.body:
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and fn.name == "__init__":
                scan(fn.body, False)
    return out


def check_python_gui_hazards(path, content, *, task: str = "",
                             root=None) -> list[str]:
    """Static hazard notes for one Python file's text (`path` only locates
    the project's dependency manifests):

    - a .mainloop() that runs at import time -- it hangs pytest and every
      verification import indefinitely;
    - pack/grid mixed on one widget or one parent's children -- TclError;
    - a tk.StringVar/IntVar/BooleanVar/DoubleVar call in __init__ that is
      not guarded by `if tk is not None:` even though the module sets
      tk = None on ImportError -- AttributeError on headless boxes;
    - a third-party GUI/game import that is not installed, not declared in
      requirements.txt/pyproject.toml and not asked for by the task.

    Each note starts with `line N:`. A buffer that does not parse is left
    to the syntax gate. The optional `task`/`root` sharpen the import
    check (a requested or declared library is never flagged)."""
    text = content if isinstance(content, str) else ""
    if not text.strip():
        return []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, TypeError):
        return []
    out: list[str] = []
    for line in _toplevel_mainloops(tree):
        out.append(
            f"line {line}: top-level .mainloop() runs at import time and "
            "hangs pytest/verification indefinitely. Move it under "
            "if __name__ == \"__main__\": and expose a testable class "
            "(app.press(key) / game.step(dt)) headless tests can drive.")
    for line, msg in _geometry_collisions(tree):
        out.append(f"line {line}: {msg}")
    aliases = _tk_none_aliases(tree)
    if aliases:
        for line, name, attr in _tk_none_var_hazards(tree, aliases):
            out.append(
                f"line {line}: {name}.{attr}() runs in __init__ without an "
                f"`if {name} is not None:` guard, but this module sets "
                f"{name} = None on ImportError -- headless runs crash with "
                f"AttributeError: 'NoneType' object has no attribute "
                f"'{attr}'. Guard the call, or use a tiny .get()/.set() "
                f"holder when {name} is None.")
    for line, lib in _missing_gui_imports(tree, path, root=root, task=task):
        out.append(
            f"line {line}: imports '{lib}', which is not installed in this "
            "Python environment and not declared in requirements.txt/"
            "pyproject.toml. Prefer stdlib tkinter (tk.Canvas / styled "
            f"ttk) or a zero-build HTML5 <canvas> unless the task asks "
            f"for {lib}.")
    return out


def check_gui_hazards(results, root=None, task: str = "") -> list[Finding]:
    """Findings for NEW GUI/game hazards in the dry-applied Python buffers
    (check_python_gui_hazards): an import-time event loop or a pack/grid
    collision is an error (it hangs or crashes headless verification), an
    uninstalled third-party GUI import a warning nudging toward stdlib
    tkinter or browser Canvas. Hazards the file already had stay quiet,
    like the static gate."""
    out: list[Finding] = []
    for r in results or ():
        if not getattr(r, "ok", False):
            continue
        if not str(getattr(r, "file", "")).lower().endswith(".py"):
            continue
        after = getattr(r, "after", None)
        if after is None:
            continue
        before = getattr(r, "before", None) or ""
        path = (Path(root) / str(r.file)) if root else r.file
        old = {re.sub(r"^line \d+: ", "", m)
               for m in check_python_gui_hazards(path, before, task=task,
                                                 root=root)}
        for msg in check_python_gui_hazards(path, after, task=task,
                                            root=root):
            if re.sub(r"^line \d+: ", "", msg) in old:
                continue
            m = re.match(r"^line (\d+):", msg)
            severity = "warn" if "which is not installed" in msg else "error"
            out.append(Finding("gui_hazard", severity, r.file, msg,
                               line=int(m.group(1)) if m else 0))
    return out


# ------------------------------------------- README grounding (BUG-307)
# A generated README is a reference file, so no static/import gate reads it.
# One run shipped "# Pedacito" claiming "Tests are written in Jest" while
# package.json said `node --test` and the project was PulseForge-16. This cheap
# check compares an edited README against the project manifest: a title that
# shares nothing with the package name, or a test framework that contradicts
# scripts.test, is a warning (never an error -- prose is heuristic).
_RUNNER_WORDS = {
    "node": ("node --test", "node:test"),
    "jest": ("jest",),
    "mocha": ("mocha",),
    "vitest": ("vitest",),
    "pytest": ("pytest", "py.test"),
    "ava": ("ava",),
}


def _norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def check_doc_grounding(agent, results) -> list[Finding]:
    root = getattr(getattr(agent, "index", None), "root", None)
    if root is None:
        return []
    try:
        pkg = json.loads((Path(root) / "package.json").read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(pkg, dict):
        return []
    name = str(pkg.get("name") or "")
    scripts = pkg.get("scripts") or {}
    test_cmd = str(scripts.get("test") or "") if isinstance(scripts, dict) else ""
    actual = next((k for k, words in _RUNNER_WORDS.items()
                   if any(w in test_cmd for w in words)), "")
    out: list[Finding] = []
    for r in results or ():
        if not getattr(r, "ok", False):
            continue
        rel = str(getattr(r, "file", "") or "")
        if rel.rsplit("/", 1)[-1].lower() not in ("readme.md", "readme.rst",
                                                  "readme.txt", "readme"):
            continue
        after = getattr(r, "after", None)
        if not after:
            continue
        problems = []
        m = re.search(r"(?m)^#\s+(.+?)\s*$", after)
        if m and name:
            title = _norm_name(m.group(1))
            want = _norm_name(name)
            if title and want and want not in title and title not in want:
                problems.append(
                    f"the title '{m.group(1)}' does not match the package "
                    f"name '{name}'")
        if actual:
            low = after.lower()
            mentions_actual = any(w in low for w in _RUNNER_WORDS[actual])
            for other, words in _RUNNER_WORDS.items():
                if other == actual or mentions_actual:
                    continue
                if any(re.search(r"(?<![\w])" + re.escape(w) + r"(?![\w])",
                                 low) for w in words):
                    problems.append(
                        f"it names the '{other}' test framework but "
                        f"package.json scripts.test uses '{actual}' "
                        f"({test_cmd})")
                    break
        if problems:
            out.append(Finding(
                "grounding", "warn", rel,
                "the README contradicts the project manifest: "
                + "; ".join(problems)))
    return out


# ------------------------------------------------------------ placeholders
_PLACEHOLDER_RES = (
    re.compile(r"\braise\s+NotImplementedError\b"),
    re.compile(r"\bthrow\s+new\s+(?:NotImplemented|UnsupportedOperation)\w*"),
    re.compile(r"\btodo!\s*\(|\bunimplemented!\s*\("),
    re.compile(r"(?i)(?:#|//|/\*|--)\s*(?:TODO|FIXME|implement me|to be implemented)\b"),
    re.compile(r"(?m)^\s*\.\.\.\s*$"),
)
_PASS_RE = re.compile(r"(?m)^\s*pass\s*(?:#.*)?$")
_DEF_RE = re.compile(r"(?m)^\s*(?:async\s+)?(?:def|class)\s+[A-Za-z_]")
_STUB_OK_RE = re.compile(
    r"(?i)\b(stub|placeholder|skeleton|scaffold|todo|not implemented|"
    r"unimplemented|abstract|interface|protocol)\b")


_NOOP_FUNC_NAMES = frozenset(("noop", "_noop", "log_message"))


def _is_bare_pass_or_ellipsis(body: list) -> bool:
    if body and isinstance(body[0], ast.Expr) \
            and isinstance(getattr(body[0], "value", None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]                 # drop the docstring
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return True
    return (isinstance(stmt, ast.Expr)
            and isinstance(getattr(stmt, "value", None), ast.Constant)
            and stmt.value.value is Ellipsis)


def _pass_stub_count(text: str) -> int:
    """Bare `pass` / `...` bodies that are the WHOLE body of a definition.

    A `pass` is not automatically a stub: `BaseHTTPRequestHandler.log_message`
    is deliberately a no-op, empty `class MyError(Exception): pass` subclasses
    are valid, and `except OSError: pass` is best-effort cleanup. However, a
    top-level (module-scope) function whose entire body is `pass` or `...`
    (like a scaffolded `def get_wave_difficulty(wave): pass` left behind in a
    10-function module) is always an unfinished stub. Methods inside classes
    still use the >= 50% ratio so intentional no-op overrides like
    `Handler.log_message` beside real handlers are never flagged.
    """
    text = text or ""
    try:
        tree = ast.parse(textwrap.dedent(text))
    except (SyntaxError, ValueError):
        passes = len(_PASS_RE.findall(text))
        defs = len(_DEF_RE.findall(text))
        return passes if passes and passes * 2 >= max(1, defs) else 0
    top_stubs = 0
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in _NOOP_FUNC_NAMES:
                continue
            decs = [getattr(d, "id", "") or getattr(d, "attr", "")
                    for d in (node.decorator_list or ())]
            if "abstractmethod" in decs:
                continue
            if _is_bare_pass_or_ellipsis(list(node.body)):
                top_stubs += 1
    if top_stubs:
        return top_stubs
    defs = 0
    stubs = 0
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
            continue
        defs += 1
        if _is_bare_pass_or_ellipsis(list(node.body)):
            stubs += 1
    if stubs and stubs * 2 >= max(1, defs):
        return stubs
    return 0


def _count(text: str) -> int:
    text = text or ""
    return (sum(len(rx.findall(text)) for rx in _PLACEHOLDER_RES)
            + _pass_stub_count(text))


def check_placeholders(task: str, edits) -> list[Finding]:
    if _STUB_OK_RE.search(task or ""):
        return []
    out: list[Finding] = []
    for e in edits:
        added = _count(e.replace) - _count(e.search)
        if added > 0 and e.replace.strip():
            out.append(Finding(
                "placeholder", "error", e.file,
                f"the edit adds {added} placeholder(s) (TODO / "
                "NotImplementedError / bare `pass` / `...`) instead of "
                "working code; the task did not ask for a stub"))
    return out


# --------------------------------------------------------------- unread edits
def _ledger(agent) -> dict:
    return getattr(agent, "_read_spans", None) or {}


def check_unread(agent, edits, results) -> list[Finding]:
    """Edits to files (or line regions) the gather phase never read."""
    spans = _ledger(agent)
    if not spans and not getattr(agent, "read_any", False):
        # nothing was read at all: the answer-phase refusal logic owns that
        return []
    # A file this run CREATED during lookup (a `write` step) was never
    # "read", but the model authored every byte of it, so a later edit block
    # for it is not an unread guess. The run's backup dir records creations.
    created: set[str] = set()
    bdir = getattr(getattr(agent, "cfg", None), "_backup_dir", None)
    if bdir:
        try:
            created = {fileio.path_key(x) for x in
                       fileio.created_manifest(bdir).read_text(
                           encoding="utf-8").splitlines() if x.strip()}
        except OSError:
            created = set()
    out: list[Finding] = []
    root = agent.index.root
    seen_files: set[str] = set()
    for e in edits:
        rel = fileio.normalise_rel(e.file)
        key = fileio.path_key(rel)
        path = root / rel
        if not path.is_file():
            continue                      # a creation: nothing to have read
        if key in created:
            continue                      # created by this run's own write
        read = spans.get(key) or next(
            (v for k, v in spans.items() if k.endswith("/" + key)
             or key.endswith("/" + k)), None)
        if not read:
            if key not in seen_files:
                out.append(Finding(
                    "unread", "error", rel,
                    "this file was never `read` in the lookup phase, so the "
                    "edit's SEARCH text cannot have come from the file"))
                seen_files.add(key)
            continue
        # region check for quoted (non-anchored) edits
        if e.lines:
            a, b = e.lines
        elif e.search.strip():
            try:
                text, _style = fileio.read(path, errors="replace")
            except OSError:
                continue
            span = locate(text, e.search, agent.cfg)
            if span is None:
                continue
            a = text.count("\n", 0, span.start) + 1
            b = text.count("\n", 0, max(span.start, span.stop)) + 1
        else:
            continue
        covered = any(s <= a and b <= t for s, t in _merge(read))
        if not covered:
            overlap = any(not (t < a or s > b) for s, t in read)
            out.append(Finding(
                "unread", "warn" if overlap else "error", rel,
                f"lines {a}-{b} were not (fully) among the lines read "
                f"({_fmt(_merge(read))}); the edit may be a guess",
                line=a, lines=(a, b)))
    return out


def _merge(spans) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _fmt(spans) -> str:
    return ", ".join(f"{a}-{b}" for a, b in spans[:4]) or "none"


# ------------------------------------------------------------ stale references
_DEF_RES = (
    re.compile(r"(?m)^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)"),
    re.compile(r"(?m)^\s*(?:export\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"),
    re.compile(r"(?m)^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*"
               r"(?:async\s*)?(?:\([^)]*\)|[\w$]+)\s*=>"),
    re.compile(r"(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)"),
    re.compile(r"(?m)^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"),
    re.compile(r"(?m)^\s*(?:class|struct|interface|trait|enum)\s+([A-Za-z_]\w*)"),
)
_IGNORE_NAMES = {"main", "init", "new", "test", "setup", "run", "get", "set",
                 "self", "cls", "constructor", "toString", "__init__"}


def _defs(text: str) -> set[str]:
    names: set[str] = set()
    for rx in _DEF_RES:
        names.update(rx.findall(text or ""))
    return {n for n in names if len(n) > 2 and n not in _IGNORE_NAMES
            and not (n.startswith("__") and n.endswith("__"))}


def check_stale_references(agent, results) -> list[Finding]:
    """Definitions present before an edit and gone after it that other code
    still references (callers, importers, same-file uses)."""
    out: list[Finding] = []
    index = agent.index
    # what each file will contain once ALL of this reply's edits land: a
    # correct multi-file rename updates the callers in the same answer
    after_by_file = {r.file: (r.after or "") for r in results
                     if r.ok and r.file and r.after is not None}
    for r in results:
        if not r.ok or not r.file:
            continue
        before, after = r.before or "", r.after or ""
        if not before:
            continue
        gone = sorted(_defs(before) - _defs(after))
        if not gone:
            continue
        # files that could still use them: the file itself + importers + callers
        candidates = {r.file}
        try:
            candidates |= set(index.graph.dependents(r.file))
        except Exception:
            pass
        for name in gone[:6]:
            rx = re.compile(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])")
            # moved elsewhere and imported back in: not a loss
            if re.search(r"(?m)^\s*(?:from\s+\S+\s+import[^\n]*|import\s+[^\n]*|"
                         r"(?:const|let|var)[^\n]*require\([^\n]*|use\s+[^\n]*|"
                         r"import\s*\{[^\n]*)(?<![\w$])" + re.escape(name)
                         + r"(?![\w$])", after):
                continue
            hits: list[tuple[str, int]] = []
            for i, line in enumerate((after or "").splitlines(), 1):
                if rx.search(line):
                    hits.append((r.file, i))
                    break
            for f in sorted(candidates):
                if f == r.file:
                    continue
                if f in after_by_file:
                    lines = after_by_file[f].splitlines()
                else:
                    try:
                        lines = fileio.read_lines_cached(index.root / f)
                    except OSError:
                        continue
                for i, line in enumerate(lines, 1):
                    if rx.search(line):
                        hits.append((f, i))
                        break
            if hits:
                shown = ", ".join(f"{f}:{n}" for f, n in hits[:3])
                out.append(Finding(
                    "stale", "error", r.file,
                    f"`{name}` is defined in the original but not in the "
                    f"edited file, and is still referenced at {shown}; "
                    "update those references in the same answer (or keep "
                    "the definition)"))
    return out


def check_moved_imports(agent, results) -> list[Finding]:
    out: list[Finding] = []
    for r in results:
        for old in getattr(r, "renames_from", ()) or ():
            try:
                users = [f for f in agent.index.graph.importers_of(old)
                         if f != r.file]
            except Exception:
                users = []
            if users:
                out.append(Finding(
                    "import", "error", old,
                    f"moved to {r.file}, but still imported by "
                    f"{', '.join(users[:4])}; update those imports in the "
                    "same answer"))
    return out


# --------------------------------------------------------------- lost wiring
_JS_IMPORT_RE = re.compile(
    r"(?m)^[ \t]*import\s+(?:\{([^}]*)\}|([A-Za-z_$][\w$]*))\s+from\s+"
    r"['\"][^'\"]+['\"]")
# Same shape, but the module source is captured (group 3) so a check can tell
# WHICH file an import pulls a name from (BUG-214).
_JS_IMPORT_FROM_RE = re.compile(
    r"(?m)^[ \t]*import\s+(?:\{([^}]*)\}|([A-Za-z_$][\w$]*))\s+from\s+"
    r"['\"]([^'\"]+)['\"]")
_PY_IMPORT_RE = re.compile(r"(?m)^[ \t]*from\s+[.\w]+\s+import\s+([^\n]+)")
_REWRITE_RE = re.compile(
    r"\b(?:rewrite|re-?write|rebuild|recreate|overhaul)\b|"
    r"\breplace\s+(?:the\s+)?(?:whole|entire|full)\s+file\b|"
    r"\breplace\s+the\s+contents\b", re.IGNORECASE)


def _imported_names(text: str) -> set[str]:
    """Binding names introduced by ES-module or Python import lines."""
    names: set[str] = set()
    for m in _JS_IMPORT_RE.finditer(text or ""):
        if m.group(1) is not None:
            for part in m.group(1).split(","):
                part = re.split(r"\s+as\s+", part.strip())[-1].strip()
                if re.fullmatch(r"[A-Za-z_$][\w$]*", part):
                    names.add(part)
        elif m.group(2):
            names.add(m.group(2))
    for m in _PY_IMPORT_RE.finditer(text or ""):
        for part in m.group(1).split(","):
            part = re.split(r"\s+as\s+", part.strip().strip("()"))[-1].strip()
            if part and part != "*" and re.fullmatch(r"[A-Za-z_]\w*", part):
                names.add(part)
    return names


def _asks_file_rewrite(task: str, rel: str) -> bool:
    """True when the task names this file AND asks for a rewrite/replacement
    of it: the only sanctioned reason to drop its existing wiring."""
    low = (task or "").lower()
    name = (rel or "").rsplit("/", 1)[-1].lower()
    return bool(name and name in low and _REWRITE_RE.search(low))


# R-102 / F-03b: an EXPLICIT whole-file replacement instruction sanctions
# dropping the old export surface even when the task never names the file
# ("replace the whole file", "replace the entire contents"). The named-file
# rewrite path (`_asks_file_rewrite`) stays a warn; these generic, unambiguous
# whole-file instructions waive the dropped exports outright.
_WHOLE_FILE_REPLACE_RE = re.compile(
    r"\b(?:replace|rewrite|re-?write|rebuild|recreate)\s+"
    r"(?:the\s+|its\s+|this\s+)?(?:whole|entire|full)\s+"
    r"(?:file|contents?|module)\b|"
    r"\breplace\s+(?:the\s+|its\s+|this\s+)?contents?\b|"
    r"\b(?:start|build|write)\s+(?:the\s+file\s+|it\s+)?from\s+scratch\b",
    re.IGNORECASE)
# "Remove the old class stubs entirely" / "delete the legacy stubs": an
# explicit instruction to drop the old stub symbols. The optional adjective
# and the class/function qualifier are captured so the waiver can match the
# dropped names against the declarations they actually replace.
_REMOVE_STUBS_RE = re.compile(
    r"\b(?:remove|delete|drop|strip|clear|purge)\b[^.\n]{0,80}?"
    r"\b(?:old|legacy|obsolete|dead|unused|stale|existing)?\s*"
    r"(?P<qual>class\s+|function\s+)?stubs?\b",
    re.IGNORECASE)


def _waived_lost_exports(task: str, before: str, lost: set[str]) -> set[str]:
    """The dropped export names the task EXPLICITLY sanctions removing
    (R-102 / F-03b), so `check_lost_exports` does not block a sanctioned
    whole-file replacement:

    - a generic whole-file replacement/rewrite instruction ("replace the whole
      file", "replace the entire contents", "start from scratch") waives every
      dropped name -- the edit replaces the file the instruction targets;
    - "remove the old (class) stubs entirely" waives the dropped names that are
      class (or function) declarations in the replaced text -- exactly the old
      stubs the task asks to delete;
    - a named removal ("remove Ship", "delete the Ship class") waives that name.

    A named-file rewrite without these explicit shapes keeps its existing warn
    behaviour (`_asks_file_rewrite`); this helper only adds waivers."""
    if not lost:
        return set()
    text = task or ""
    if _WHOLE_FILE_REPLACE_RE.search(text):
        return set(lost)
    waived: set[str] = set()
    stub = _REMOVE_STUBS_RE.search(text)
    if stub:
        qual = (stub.group("qual") or "").lower()
        for name in lost:
            esc = re.escape(name)
            is_class = re.search(r"\bclass\s+" + esc + r"\b", before or "")
            is_func = re.search(r"\bfunction\s+" + esc + r"\b", before or "")
            if "class" in qual:
                if is_class:
                    waived.add(name)
            elif is_class or is_func:
                waived.add(name)
    # A named removal in the same clause: "remove Ship", "delete the Ship
    # class", "drop `Ship`". The verb must precede the name within one clause
    # (no sentence period between), so an unrelated "remove" elsewhere in the
    # task cannot waive a name it never targets.
    for name in lost:
        if name in waived:
            continue
        esc = re.escape(name)
        if re.search(r"\b(?:remove|delete|drop|strip|purge)\b[^.\n]{0,80}?"
                     r"\b" + esc + r"\b", text, re.IGNORECASE):
            waived.add(name)
    return waived


def check_lost_wiring(agent, results, task: str = "") -> list[Finding]:
    """A whole-file replacement that drops imported-and-called names still
    defined elsewhere in the project deletes working wiring (BUG-216): the
    removed helpers have no callers left to trip `check_stale_references`,
    and the new module graph validates in isolation while the page quietly
    loses its grid/transport/scope. Error by default; a warn when the task
    explicitly asks to rewrite that very file."""
    out: list[Finding] = []
    index = getattr(agent, "index", None)
    for r in results:
        if not r.ok or not r.file or not r.before:
            continue
        if not (r.message or "").startswith("replaced contents"):
            continue
        before, after = r.before, r.after or ""
        dropped: list[str] = []
        for name in sorted(_imported_names(before)):
            rx = re.compile(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])")
            # called/used in the original beyond its own import line?
            if not any(rx.search(ln) for ln in before.splitlines()
                       if not ln.lstrip().startswith(("import ", "from "))):
                continue
            if rx.search(after):
                continue          # still imported or defined: wiring kept
            try:
                still_defined = bool(index and index.find_symbol(name))
            except Exception:
                still_defined = False
            if still_defined:
                dropped.append(name)
        if not dropped:
            continue
        out.append(Finding(
            "lost_wiring",
            "warn" if _asks_file_rewrite(task, r.file) else "error",
            r.file,
            "the whole-file replacement dropped "
            + ", ".join(f"`{n}`" for n in dropped[:6])
            + ": imported and called in the original, still defined in the "
              "project, and absent from the new text. Keep the existing "
              "wiring unless the task asks to remove it"))
    return out


_JS_RESULT_EXTS = (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".mts",
                   ".cts")
_JS_READER_EXTS = _JS_RESULT_EXTS + (".html", ".htm")
# CommonJS named surface: `exports.name =` / `module.exports.name =` and the
# keys of a `module.exports = { ... }` object literal.
_CJS_EXPORT_DOT_RE = re.compile(
    r"\b(?:module\.)?exports\.([A-Za-z_$][\w$]*)\s*=(?!=)")
_CJS_EXPORT_OBJ_RE = re.compile(r"\bmodule\.exports\s*=\s*\{")
# Classic-script globals: `window.name =` / `globalThis.name =` (dot or
# bracket spelling), the surface a page's other scripts read.
_WINDOW_ASSIGN_RE = re.compile(
    r"\b(?:window|globalThis)\.([A-Za-z_$][\w$]*)\s*=(?!=)"
    r"|\b(?:window|globalThis)\[\s*['\"]([A-Za-z_$][\w$]*)['\"]\s*\]\s*=(?!=)")
_REQUIRE_RE = re.compile(r"\brequire\(\s*['\"]([^'\"]+)['\"]\s*\)")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


def _cjs_exported_names(text: str) -> set[str]:
    """Names a CommonJS module puts on `module.exports` / `exports.x`."""
    from .. import webcheck
    text = webcheck._js_no_comments(text)
    names = {m.group(1) for m in _CJS_EXPORT_DOT_RE.finditer(text)}
    for m in _CJS_EXPORT_OBJ_RE.finditer(text):
        # Top-level keys of the object literal: walk the braces so a nested
        # value object does not donate its keys to the export surface.
        depth, i, n = 1, m.end(), len(text)
        seg_start = i
        segs: list[str] = []
        while i < n and depth:
            c = text[i]
            if c in "'\"`":
                i += 1
                while i < n and text[i] != c:
                    i += 2 if text[i] == "\\" else 1
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    segs.append(text[seg_start:i])
                    break
            elif c == "," and depth == 1:
                segs.append(text[seg_start:i])
                seg_start = i + 1
            i += 1
        for seg in segs:
            km = re.match(r"['\"]?([A-Za-z_$][\w$]*)['\"]?\s*(?::|$)",
                          seg.strip())
            if km:
                names.add(km.group(1))
    return names


def _window_assigned_names(text: str) -> set[str]:
    """Globals a classic script assigns onto `window` / `globalThis`."""
    from .. import webcheck
    text = webcheck._js_no_comments(text)
    return {m.group(1) or m.group(2)
            for m in _WINDOW_ASSIGN_RE.finditer(text)}


def _lost_cjs_names(index, rel: str, base: str,
                    dropped: set[str]) -> set[str]:
    """Dropped CommonJS names that another project file still reads through
    its `require()` of this module (destructured, bound, or direct)."""
    lost: set[str] = set()
    for other in index.files:
        if other == rel or not other.lower().endswith(_JS_RESULT_EXTS):
            continue
        try:
            text = fileio.read_text(Path(index.root) / other)
        except OSError:
            continue
        if base not in text:
            continue
        for m in _REQUIRE_RE.finditer(text):
            if m.group(1).rsplit("/", 1)[-1] != base:
                continue
            pre = text[max(0, m.start() - 200):m.start()]
            dm = re.search(r"(?:const|let|var)\s*\{([^{}]*)\}\s*=\s*$", pre)
            if dm:
                for part in dm.group(1).split(","):
                    name = part.split(":")[0].strip()
                    if name in dropped:
                        lost.add(name)
            bm = re.search(
                r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*$", pre)
            if bm:
                bind = re.escape(bm.group(1))
                for name in dropped:
                    if re.search(r"\b" + bind + r"\s*\.\s*"
                                 + re.escape(name) + r"\b", text):
                        lost.add(name)
            post = text[m.end():m.end() + 120]
            pm = re.match(r"\s*\.\s*([A-Za-z_$][\w$]*)", post)
            if pm and pm.group(1) in dropped:
                lost.add(pm.group(1))
    return lost


def _lost_window_names(index, rel: str, dropped: set[str]) -> set[str]:
    """Dropped window globals that another project file still reads."""
    from .. import webcheck
    lost: set[str] = set()
    pats = {
        n: re.compile(r"\b(?:window|globalThis)\s*\.\s*" + re.escape(n)
                      + r"\b|\b(?:window|globalThis)\[\s*['\"]"
                      + re.escape(n) + r"['\"]\s*\]")
        for n in dropped}
    for other in index.files:
        if other == rel or not other.lower().endswith(_JS_READER_EXTS):
            continue
        try:
            text = fileio.read_text(Path(index.root) / other)
        except OSError:
            continue
        if not any(n in text for n in dropped):
            continue
        if other.lower().endswith((".html", ".htm")):
            text = _HTML_COMMENT_RE.sub("", text)
        else:
            text = webcheck._js_no_comments(text)
        for n, pat in pats.items():
            if n not in lost and pat.search(text):
                lost.add(n)
    return lost


def check_lost_exports(agent, results, task: str = "") -> list[Finding]:
    """A whole-file replacement that drops an export another project file still
    imports breaks the module graph (BUG-214): the new file validates on its
    own, but every importer fails to link at load (`does not provide an export
    named X`). `check_lost_wiring` only catches imported-and-CALLED names that
    live elsewhere; a file's OWN dropped exports have no such caller to trip
    it. Covers every whole-file shape (empty-SEARCH overwrite, a LINES range
    covering the file, a SEARCH quoting all of it) and all three export
    idioms: ESM `export`, CommonJS `module.exports`, and `window.*` globals.
    Error by default; warn when the task explicitly asks to rewrite that
    very file."""
    from .. import webcheck
    out: list[Finding] = []
    index = getattr(agent, "index", None)
    if index is None:
        return out
    for r in results:
        if not r.ok or not r.file or not r.before:
            continue
        whole = ((r.message or "").startswith("replaced contents")
                 or getattr(r, "whole_file", False))
        if not whole:
            continue
        if not r.file.lower().endswith(_JS_RESULT_EXTS):
            continue
        after = r.after or ""
        esm_dropped = (webcheck._js_exported_names(r.before)
                       - webcheck._js_exported_names(after))
        cjs_dropped = (_cjs_exported_names(r.before)
                       - _cjs_exported_names(after))
        win_dropped = (_window_assigned_names(r.before)
                       - _window_assigned_names(after))
        if not (esm_dropped or cjs_dropped or win_dropped):
            continue
        base = r.file.rsplit("/", 1)[-1]
        lost: set[str] = set()
        if esm_dropped:
            try:
                importers = index.importers_of(r.file)
            except Exception:
                importers = []
            for rel in importers:
                if rel == r.file:
                    continue
                try:
                    text = fileio.read_text(Path(index.root) / rel)
                except OSError:
                    continue
                for m in _JS_IMPORT_FROM_RE.finditer(text):
                    if m.group(3).rsplit("/", 1)[-1] != base:
                        continue    # the import points at a different module
                    names: set[str] = set()
                    if m.group(1) is not None:
                        for part in m.group(1).split(","):
                            part = re.split(r"\s+as\s+",
                                            part.strip())[-1].strip()
                            if re.fullmatch(r"[A-Za-z_$][\w$]*", part):
                                names.add(part)
                    elif m.group(2):
                        names.add(m.group(2))
                    lost |= esm_dropped & names
        if cjs_dropped:
            lost |= _lost_cjs_names(index, r.file, base, cjs_dropped)
        if win_dropped:
            lost |= _lost_window_names(index, r.file, win_dropped)
        # R-102 / F-03b: an explicit whole-file replacement or "remove the old
        # stubs" instruction sanctions dropping these exports; do not block it.
        lost -= _waived_lost_exports(task, r.before, lost)
        if not lost:
            continue
        out.append(Finding(
            "lost_exports",
            "warn" if _asks_file_rewrite(task, r.file) else "error",
            r.file,
            "the whole-file replacement dropped "
            + ", ".join(f"`{n}`" for n in sorted(lost)[:6])
            + ": still imported by other project files, which fail to link "
              "at load (`does not provide an export named ...`). Keep these "
              "exports unless the task asks to remove them"))
    return out


# --- duplicate CSS/JS lint (WP-8103) -----------------------------------------
# A lightweight deterministic pre-gate: duplicate CSS selectors, JS `export`
# identifiers, `switch` `case` labels and object-literal keys in an edited
# .css/.js/.mjs/.ts file. The regex is deliberately conservative -- it only
# flags exact, top-level repeats, never nested or computed keys.
def check_oversized_rewrite(agent, results, task: str = "") -> list[Finding]:
    """Context-pressure guard: on a small-window profile, a whole-file draft
    of a large file is how a context-pressed model deletes working wiring
    (the GLM-4.7-Flash Phase-5a shape). Refuse it BEFORE it lands -- error by
    default, warn only when the task explicitly asks to rewrite that very
    file -- and name the forms that fit a small window instead."""
    cfg = getattr(agent, "cfg", None)
    small = int(getattr(cfg, "small_context_tokens", 0) or 0)
    if small <= 0:
        return []
    window = int(getattr(cfg, "context_tokens", 0) or 0)
    if window <= 0 or window > small:
        return []
    cap = max(20, int(getattr(cfg, "max_whole_file_lines", 120) or 120))
    out: list[Finding] = []
    for r in results:
        if not r.ok or not r.file or not getattr(r, "whole_file", False):
            continue
        if getattr(r, "renames_from", ()):
            continue          # a rename moves real bytes, not a fresh draft
        lines = len((r.before or "").splitlines())
        if lines <= cap:
            continue
        # Creative/design bypass: a hand-authored page / stylesheet / doc, a
        # creative task, or a restructure/replace brief is restructured, not
        # "drafted from a partial read" -- a 150-line index.html that becomes a
        # 90-line layout is exactly the requested change. Do not refuse it on a
        # small-window profile (the 300-line page cap is dropped for these).
        from ..prompts import whole_rewrite_allowed
        if whole_rewrite_allowed(task, r.file):
            continue
        out.append(Finding(
            "oversized_rewrite",
            "warn" if _asks_file_rewrite(task, r.file) else "error",
            r.file,
            f"this reply replaces the WHOLE {lines}-line file, but the "
            f"profile's context window is small ({window:,} tokens) and the "
            f"whole-file ceiling is {cap} lines: a draft this size gets cut "
            "off mid-file and drops working wiring. Re-emit the change as "
            "small SEARCH/REPLACE blocks, a SYMBOL anchor with the full new "
            "definition, or successive append chunks -- never the whole "
            "file in one REPLACE"))
    return out
# ------------------------------------------------------------------ citations
_CITE_RES = (
    re.compile(r"(?<![\w/.-])([\w./\\-]+\.[A-Za-z]{1,5}):(\d+)"),
    re.compile(r"(?<![\w/.-])([\w./\\-]+\.[A-Za-z]{1,5})\s+(?:lines?|L)\s*(\d+)",
               re.IGNORECASE),
)

def check_citations(agent, reply: str) -> list[Finding]:
    """`file:line` claims in the reply about files that were never read (or
    lines outside what was read): the model is describing code it has not
    seen. An unresolvable path is reported too, rather than silently skipped."""
    spans = _ledger(agent)
    if not spans:
        return []
    out: list[Finding] = []
    seen: set[str] = set()
    for rx in _CITE_RES:
        for m in rx.finditer(_prose(reply)):
            name = m.group(1)
            rel = agent.index.resolve_file(name)
            if not rel:
                if name not in seen:
                    seen.add(name)
                    out.append(Finding(
                        "citation", "warn", name,
                        f"the reply cites {name}:{m.group(2)}, a file that does "
                        "not resolve in the project"))
                continue
            if rel in seen:
                continue
            seen.add(rel)
            key = fileio.path_key(rel)
            read = spans.get(key)
            line = int(m.group(2))
            if not read:
                out.append(Finding(
                    "citation", "warn", rel,
                    f"the reply cites line {line} of a file the lookup phase "
                    "never read", line=line))
            elif not any(s <= line <= t for s, t in read):
                out.append(Finding(
                    "citation", "warn", rel,
                    f"the reply cites line {line}, which was not among the "
                    "lines read", line=line))
    return out[:4]


# ------------------------------------------- shadow-mode prose verification
_SNAKE_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b")
_CAMEL_RE = re.compile(r"\b[a-z][a-z0-9]*[A-Z][A-Za-z0-9]*\b")


def check_ungrounded_identifiers(agent, reply: str, task: str) -> list[Finding]:
    """Identifier-shaped tokens (snake_case or camelCase) in the prose that
    resolve to nothing in the index and are not named in the task -- a signal
    of an invented symbol. Shadow only: findings are logged, never acted on."""
    index = getattr(agent, "index", None)
    if index is None:
        return []
    task_words = {w.lower() for w in _WORD_RE.findall(task or "")}
    out: list[Finding] = []
    seen: set[str] = set()
    for rx in (_SNAKE_RE, _CAMEL_RE):
        for w in rx.findall(_prose(reply)):
            low = w.lower()
            if low in seen or low in task_words:
                continue
            seen.add(low)
            if not index.find_symbol(w):
                out.append(Finding(
                    "identifier", "warn", "",
                    f"'{w}' looks like a symbol but is neither in the index "
                    "nor named in the task"))
    return out[:4]


def prose_shadow(agent, task: str, reply: str, edits=None,
                 read_only: bool = False) -> list[Finding]:
    """Shadow-mode prose verification (P1a): the checks run on a no-edit
    answer, and every finding is a `warn` that is logged for later labelling --
    never promoted to an error or fed to repair.

    ``read_only=True`` (an `explain`/`ask` run where edits are prohibited)
    skips the edit-implementation coverage check: a read-only answer that
    describes a change in prose is not a missing implementation, so the
    "emit the edit for it" warning is noise (B-06)."""
    findings: list[Finding] = []
    try:
        findings += _resolve("check_citations", check_citations)(agent, reply)
        findings += _resolve("check_ungrounded_identifiers",
                             check_ungrounded_identifiers)(agent, reply, task)
        if not read_only:
            findings += _resolve("check_coverage", check_coverage)(
                _resolve("clean_task_for_coverage", clean_task_for_coverage)(task),
                reply, edits or [])
    except Exception:
        pass
    for f in findings:
        f.severity = "warn"
    return findings
