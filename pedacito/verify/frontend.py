from __future__ import annotations

import ast

import json

import re

from pathlib import Path

from .. import fileio

from .common import Finding, _file_suffix, _syntax_problem
# ------------------------------------------- JS lost-import gate (BUG-310)
# The Python static gate above has no JS analogue, so a hunk that deleted a
# file's `node:test` / `node:assert` imports while still calling describe /
# test / strictEqual passed "applied and verified" and only died at load time.
# This cheap, deterministic check compares the import bindings of the before
# and after buffers: a name that was imported, is no longer imported, and is
# still referenced (and not re-declared) in the after buffer is an undefined
# name the edit just introduced. No scope analysis, no subprocess.
_JS_EXTS = (".js", ".mjs", ".cjs", ".jsx")
_JS_NAMED_IMPORT_RE = re.compile(r"import\s*\{([^}]*)\}\s*from", re.S)
_JS_DEFAULT_IMPORT_RE = re.compile(
    r"import\s+([\w$]+)\s*(?:,\s*\{[^}]*\})?\s*from", re.S)
_JS_NS_IMPORT_RE = re.compile(r"import\s*\*\s*as\s+([\w$]+)\s+from", re.S)
_JS_NAMED_REQUIRE_RE = re.compile(
    r"(?:const|let|var)\s*\{([^}]*)\}\s*=\s*require\s*\(", re.S)
_JS_DEFAULT_REQUIRE_RE = re.compile(
    r"(?:const|let|var)\s+([\w$]+)\s*=\s*require\s*\(", re.S)


def _js_binding_names(part: str) -> list[str]:
    out = []
    for piece in (part or "").split(","):
        piece = piece.strip()
        if not piece:
            continue
        if piece.startswith("type "):
            piece = piece[5:].strip()
        if " as " in piece:
            piece = piece.split(" as ")[-1].strip()
        m = re.match(r"[\w$]+", piece)
        if m:
            out.append(m.group(0))
    return out


def _js_imported_names(text: str) -> set[str]:
    names: set[str] = set()
    for m in _JS_NAMED_IMPORT_RE.finditer(text or ""):
        names.update(_js_binding_names(m.group(1)))
    for m in _JS_DEFAULT_IMPORT_RE.finditer(text or ""):
        names.add(m.group(1))
    for m in _JS_NS_IMPORT_RE.finditer(text or ""):
        names.add(m.group(1))
    for m in _JS_NAMED_REQUIRE_RE.finditer(text or ""):
        names.update(_js_binding_names(m.group(1)))
    for m in _JS_DEFAULT_REQUIRE_RE.finditer(text or ""):
        names.add(m.group(1))
    return names


def check_static_js(results) -> list[Finding]:
    """New undefined names from a JS edit that dropped an import it still uses
    (BUG-310). Compares before/after import bindings; only names still used and
    not re-declared in the after buffer are reported."""
    out: list[Finding] = []
    for r in results or ():
        if not getattr(r, "ok", False) or not getattr(r, "file", ""):
            continue
        if not str(r.file).lower().endswith(_JS_EXTS):
            continue
        after = getattr(r, "after", None)
        before = getattr(r, "before", None)
        if after is None or before is None or before == after:
            continue
        lost = _js_imported_names(before) - _js_imported_names(after)
        if not lost:
            continue
        flagged = []
        for name in sorted(lost):
            use = re.search(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])",
                            after)
            if not use:
                continue
            if re.search(r"\b(?:function|class)\s+" + re.escape(name) + r"\b",
                         after) or re.search(
                r"\b(?:const|let|var)\s+" + re.escape(name) + r"\b", after):
                continue
            line = after.count("\n", 0, use.start()) + 1
            flagged.append((name, line))
        if not flagged:
            continue
        first_line = min(ln for _n, ln in flagged)
        out.append(Finding(
            "static", "error", r.file,
            "this edit removes import(s) whose names are still used, so they "
            "are now undefined at runtime (no linter or test process was "
            "run). Restore the import or remove the usage:\n"
            + "\n".join(f"- `{n}` (used near line {ln})"
                        for n, ln in flagged[:15]),
            line=first_line))
    return out


# ------------------------------------- JS undefined free identifiers (GUI-02/
# GUI-04). A generated JS module referencing a bare name with no binding in the
# file -- `dist.append(...)`, `images.forEach(...)` -- parses clean and throws
# `ReferenceError: <name> is not defined` the first time the line runs. This is
# a conservative single-file check: only ES modules are examined, `typeof x`
# operands are ignored, property names never count (they are not `identifier`
# nodes), and only tree-sitter scope analysis is trusted (no parser -> no
# finding). Host globals are honoured through the same list the frontend gate
# uses.
_JS_UNDEF_EXTS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts",
                  ".cts")
_JS_UNDEF_EXTRA_GLOBALS = frozenset({"__dirname", "__filename"})


def _js_free_references(root_node, spec_mod) -> list[tuple[str, int]]:
    """(name, line) for every identifier READ as a value in a JS/TS tree.

    Property names are `property_identifier`/`shorthand_property_identifier`
    nodes, never `identifier`, so they are excluded automatically. Declaration
    names, import specifiers, parameters and assignment targets are bindings
    (all present in the file's bound set), so collecting them here is harmless
    and lets the caller filter with one set membership test.

    R-102 / F-04: a few positions parse as a bare `identifier` yet are NOT value
    reads, and must never be flagged as unbound:
    - object-literal keys (`pair` key), member-access properties (`.prop`) and
      destructured property names (`pair_pattern` key, object/object_pattern
      shorthand) -- they name a slot, not a binding in this module;
    - import/export specifier names and namespace-export names -- they name an
      export of ANOTHER module (or the alias this module publishes), never a
      local read (`import { x as y }`, `export { x } from ...`, `export * as n`).
    The positional guards make this robust across tree-sitter grammar versions
    that spell a shorthand property as a plain `identifier`."""
    out: list[tuple[str, int]] = []
    for node in spec_mod._walk_ts(root_node):
        if node.type != "identifier":
            continue
        name = spec_mod._ts_text(node)
        if not name:
            continue
        parent = node.parent
        if parent is not None:
            pk = parent.type
            # `typeof x` never throws a ReferenceError, so its operand is not a
            # real read.
            if pk == "unary_expression":
                op = parent.child_by_field_name("operator")
                if op is not None and spec_mod._ts_text(op) == "typeof":
                    continue
            # Module-specifier names are not local value reads.
            if pk in ("import_specifier", "export_specifier",
                      "namespace_export"):
                continue
            # Member-access property: `obj.prop` -- only `obj` is a read.
            if pk == "member_expression" \
                    and node == parent.child_by_field_name("property"):
                continue
            # Object-literal key / destructured property name: `{ key: v }`,
            # `{ key: alias }` -- the key names a slot, the value/alias is read.
            if pk in ("pair", "pair_pattern") \
                    and node == parent.child_by_field_name("key"):
                continue
            # Shorthand property / pattern child (grammar variants that spell
            # `{ x }` / `const { x } = o` as a plain identifier): a property
            # position, never a free read.
            if pk in ("object", "object_pattern") \
                    and any(node == c for c in parent.named_children):
                continue
            # Method / class-field name is a property, not a read.
            if pk in ("method_definition", "public_field_definition") \
                    and node == parent.child_by_field_name("name"):
                continue
        out.append((name, node.start_point[0] + 1))
    return out


def _js_arrow_param_bindings(root_node, spec_mod) -> set[str]:
    """Binding names `_js_bound_names` can miss: a single unparenthesised
    arrow parameter (`i => ...`) sits directly on ``arrow_function``, not
    inside a ``formal_parameters`` node."""
    out: set[str] = set()
    for node in spec_mod._walk_ts(root_node):
        if node.type != "arrow_function":
            continue
        for child in node.named_children:
            if child.type == "identifier":
                out.add(spec_mod._ts_text(child))
    return out


def _js_pattern_bindings(node, spec_mod) -> set[str]:
    """Every identifier a JS/TS binding-pattern node binds, recursively.

    Mirrors and extends ``spec._js_pattern_names`` for the binding shapes
    ``check_js_undefined`` must honour: a plain identifier, an object/array
    destructuring, a rest parameter, a default-value ``assignment_pattern``,
    a ``shorthand_property_identifier_pattern``, a ``pair_pattern``, and --
    crucially -- a ``lexical_declaration``/``variable_declaration`` a
    for-in/of `left` may wrap in some tree-sitter-javascript versions. Only
    identifier nodes count, so a name that merely appears inside a string
    literal or as a property is never bound."""
    if node is None:
        return set()
    k = node.type
    if k in ("identifier", "shorthand_property_identifier_pattern"):
        return {spec_mod._ts_text(node)}
    if k == "rest_pattern":
        return _js_pattern_bindings(
            node.named_children[0] if node.named_children else None, spec_mod)
    if k in ("assignment_pattern", "required_parameter", "optional_parameter",
             "object_assignment_pattern", "array_assignment_pattern"):
        target = node.child_by_field_name("pattern") \
            or node.child_by_field_name("left") \
            or (node.named_children[0] if node.named_children else None)
        return _js_pattern_bindings(target, spec_mod)
    if k == "pair_pattern":
        return _js_pattern_bindings(node.child_by_field_name("value"), spec_mod)
    if k in ("object_pattern", "array_pattern"):
        out: set[str] = set()
        for child in node.named_children:
            if child.type == "property_identifier":
                continue
            out |= _js_pattern_bindings(child, spec_mod)
        return out
    if k in ("lexical_declaration", "variable_declaration"):
        out = set()
        for child in node.named_children:
            if child.type == "variable_declarator":
                out |= _js_pattern_bindings(
                    child.child_by_field_name("name"), spec_mod)
        return out
    if k == "variable_declarator":
        return _js_pattern_bindings(
            node.child_by_field_name("name"), spec_mod)
    return set()


def _js_loop_bindings(root_node, spec_mod) -> set[str]:
    """Binding names `_js_bound_names` misses or under-covers (TUI-08 /
    P3-11):

    - the `left` of a ``for_in_statement`` (which tree-sitter-javascript uses
      for BOTH `for..in` and `for..of`): in the current grammar a `const`/`let`
      loop binding parses as a bare ``identifier`` (or a destructuring pattern)
      directly on the ``for_in_statement`` node -- not a ``variable_declarator``
      -- so the general bound-name walk never sees it and the loop variable is
      flagged as a free identifier;
    - destructured parameters with default values and computed keys, whose
      ``object_assignment_pattern`` / ``array_assignment_pattern`` nodes the
      shared pattern walker does not descend into, so a parameter like
      `{type = 'sine'}` leaked its name as a free identifier.

    It is unioned into the bound set, so anything it repeats is idempotent."""
    out: set[str] = set()
    for node in spec_mod._walk_ts(root_node):
        if node.type == "for_in_statement":
            out |= _js_pattern_bindings(
                node.child_by_field_name("left"), spec_mod)
        elif node.type in ("formal_parameters", "catch_clause"):
            for param in node.named_children:
                out |= _js_pattern_bindings(param, spec_mod)
    return out


def _js_is_strict_module(text: str, suffix: str) -> bool:
    """BUG-008: a file is strict when it is an ES module (`.mjs`, or any
    `import`/`export`) OR opens with a file-level `"use strict"` directive.
    A function-local `"use strict"` does not make the whole file strict, so
    only the directive prologue (the first statement, after leading comments
    and whitespace) counts."""
    if suffix == ".mjs" or re.search(r"(?m)^\s*(?:import|export)\b", text or ""):
        return True
    head = re.sub(r"\A(?:\s|//[^\n]*\n|/\*.*?\*/)*", "", text or "",
                  flags=re.DOTALL)
    return bool(re.match(r"[\"']use strict[\"']", head))


def _js_declared_bindings(root_node, spec_mod) -> set[str]:
    """Names the file REALLY declares: imports, `let`/`const`/`var`, function
    and class declarations, parameters, catch bindings, declared `for..in/of`
    loop variables, named function/class expression inner names, and
    `window`/`globalThis` property writes (which create a resolvable global).

    Unlike `spec._js_bound_names`, a bare assignment target (`x = 1`) is NOT a
    declaration: in strict mode it is an unbound WRITE that throws
    `ReferenceError`, so counting it as bound would hide the very bug the
    write check exists to catch (BUG-008)."""
    out: set[str] = set()
    for node in spec_mod._walk_ts(root_node):
        k = node.type
        if k == "import_statement":
            clause = next((c for c in node.named_children
                           if c.type == "import_clause"), None)
            for child in (clause.children if clause is not None else []):
                if child.type == "identifier":
                    out.add(spec_mod._ts_text(child))
                elif child.type == "named_imports":
                    for spec in child.named_children:
                        if spec.type != "import_specifier":
                            continue
                        alias = spec_mod._ts_text(
                            spec.child_by_field_name("alias"))
                        out.add(alias or spec_mod._ts_text(
                            spec.child_by_field_name("name")))
                elif child.type == "namespace_import":
                    ident = next((x for x in child.named_children
                                  if x.type == "identifier"), None)
                    out.add(spec_mod._ts_text(ident))
        elif k in ("formal_parameters", "catch_clause"):
            for param in node.named_children:
                out |= _js_pattern_bindings(param, spec_mod)
        elif k == "variable_declarator":
            out |= _js_pattern_bindings(
                node.child_by_field_name("name"), spec_mod)
        elif k in spec_mod._JS_DECL_NODES:
            out.add(spec_mod._ts_text(node.child_by_field_name("name")))
        elif k in ("function_expression", "generator_function", "function",
                   "class_expression", "class"):
            # A named function/class expression binds its own name inside its
            # body (`const f = function g() { g = 1; }`); assigning to it is a
            # TypeError, never an unbound ReferenceError.
            nm = node.child_by_field_name("name")
            if nm is not None:
                out.add(spec_mod._ts_text(nm))
        elif k == "for_in_statement":
            if node.child_by_field_name("kind") is not None:
                out |= _js_pattern_bindings(
                    node.child_by_field_name("left"), spec_mod)
        elif k in ("member_expression", "subscript_expression"):
            obj = spec_mod._ts_text(node.child_by_field_name("object"))
            if obj in ("window", "globalThis", "self", "global"):
                field = "property" if k == "member_expression" else "index"
                prop = node.child_by_field_name(field)
                if prop is not None and prop.type == "property_identifier":
                    out.add(spec_mod._ts_text(prop))
                elif (prop is not None and prop.type == "string"
                      and prop.text):
                    raw = prop.text.decode("utf-8", "replace").strip("'\"")
                    if re.fullmatch(r"[A-Za-z_$][\w$]*", raw):
                        out.add(raw)
    out |= _js_arrow_param_bindings(root_node, spec_mod)
    out.discard("")
    return out


def _js_write_targets(root_node, spec_mod) -> list[tuple[str, int]]:
    """(name, line) for every BARE-identifier write target: `x = ...`,
    `x += ...`, `x++` / `++x`, and a declaration-less `for (x in/of ...)`.

    Destructuring targets (`[a, b] = ...`, `({a} = ...)`), property writes
    (`obj.x = ...`) and object keys are never bare `identifier` left/argument
    nodes, so they are excluded by construction; a default parameter or
    destructuring default (`function f(x = 1)`, `[a = 1] = arr`) is an
    `assignment_pattern`, not an `assignment_expression`, and binds its name."""
    out: list[tuple[str, int]] = []
    for node in spec_mod._walk_ts(root_node):
        k = node.type
        if k in ("assignment_expression", "augmented_assignment_expression"):
            left = node.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                out.append((spec_mod._ts_text(left), node.start_point[0] + 1))
        elif k == "update_expression":
            arg = node.child_by_field_name("argument")
            if arg is not None and arg.type == "identifier":
                out.append((spec_mod._ts_text(arg), node.start_point[0] + 1))
        elif k == "for_in_statement":
            if node.child_by_field_name("kind") is None:
                left = node.child_by_field_name("left")
                if left is not None and left.type == "identifier":
                    out.append((spec_mod._ts_text(left),
                                node.start_point[0] + 1))
    return out


def check_js_undefined(results) -> list[Finding]:
    """Flag a JS/ESM edit whose buffer references a bare identifier with no
    binding in the module and no host-global meaning (GUI-02 / GUI-04), and
    (BUG-008) a bare-identifier WRITE target (`x =`, `x +=`, `x++`, `++x`, a
    declaration-less `for (x in/of ...)`) that is never declared.

    Zero-false-positive by construction: a classic script (no `import`/
    `export`, not `.mjs`, no file-level `"use strict"`) is skipped because a
    sibling `<script>` may define the name in the page's global scope; a name
    bound anywhere in the file, a browser/Node global, or a `typeof` operand
    is never reported. The write check honours real declarations only -- a
    bare assignment target is not a binding in strict mode -- and exempts
    names already written unbound in a strict pre-edit baseline. Destructuring
    targets, property writes and object keys are never bare identifiers."""
    out: list[Finding] = []
    for r in results or ():
        if not getattr(r, "ok", False) or not getattr(r, "file", ""):
            continue
        suffix = _file_suffix(r.file)
        if suffix not in _JS_UNDEF_EXTS:
            continue
        after = getattr(r, "after", None)
        if after is None:
            continue
        is_module = suffix == ".mjs" or bool(
            re.search(r"(?m)^\s*(?:import|export)\b", after))
        is_strict = _js_is_strict_module(after, suffix)
        if not is_strict:
            continue
        try:
            from .. import spec as spec_mod
        except Exception:
            continue
        try:
            with spec_mod._ts_guard():
                root_node = spec_mod._ts_parse(after, suffix)
                if root_node is None:
                    continue
                bound = (spec_mod._js_bound_names(root_node)
                         | _js_arrow_param_bindings(root_node, spec_mod)
                         | _js_loop_bindings(root_node, spec_mod))
                refs = _js_free_references(root_node, spec_mod)
                declared = _js_declared_bindings(root_node, spec_mod)
                # R-102 / F-04: the shared bound-name walker misses destructured
                # fields with default values (`const { x = 0 } = o`) because it
                # does not descend into `object_assignment_pattern`. The declared
                # set uses the fuller pattern walker, so union it into the READ
                # bound set: a name this file really declares is never free.
                bound |= declared
                writes = _js_write_targets(root_node, spec_mod)
        except Exception:
            continue
        # READ check (unchanged): only ES modules; a free identifier with no
        # binding and no host-global meaning throws on first read.
        flagged: list[tuple[str, int]] = []
        if is_module:
            told: set[str] = set()
            for name, line in refs:
                if name in bound or name in told:
                    continue
                if spec_mod._js_is_host_name(name) or name in _JS_UNDEF_EXTRA_GLOBALS:
                    continue
                told.add(name)
                flagged.append((name, line))
        if flagged:
            first_line = min(ln for _n, ln in flagged)
            out.append(Finding(
                "static", "error", r.file,
                "this edit references identifier(s) with no binding in this "
                "module and no browser/Node global meaning, so the line throws "
                "`ReferenceError: <name> is not defined` at runtime (no linter "
                "or test process was run). Declare, import or remove each name:\n"
                + "\n".join(f"- `{n}` (used near line {ln})"
                            for n, ln in flagged[:15]),
                line=first_line))
        # WRITE check (BUG-008): a bare-identifier assignment target with no
        # real declaration throws `ReferenceError: <name> is not defined` in
        # strict mode / an ES module -- a `let`/`const`/`var`, parameter,
        # import or function/class binding must declare it first. A name
        # already written unbound in the pre-edit baseline is pre-existing,
        # not introduced by this edit, so it is exempt (only when the baseline
        # was itself strict; a sloppy baseline's globals do not carry over).
        exempt: set[str] = set()
        before = getattr(r, "before", None)
        if before and _js_is_strict_module(before, suffix):
            try:
                with spec_mod._ts_guard():
                    before_root = spec_mod._ts_parse(before, suffix)
                    if before_root is not None:
                        before_declared = _js_declared_bindings(
                            before_root, spec_mod)
                        for name, _ln in _js_write_targets(
                                before_root, spec_mod):
                            if name not in before_declared and \
                                    not spec_mod._js_is_host_name(name) and \
                                    name not in _JS_UNDEF_EXTRA_GLOBALS:
                                exempt.add(name)
            except Exception:
                exempt = set()
        wflagged: list[tuple[str, int]] = []
        wtold: set[str] = set()
        for name, line in writes:
            if name in declared or name in exempt or name in wtold:
                continue
            if spec_mod._js_is_host_name(name) or name in _JS_UNDEF_EXTRA_GLOBALS:
                continue
            wtold.add(name)
            wflagged.append((name, line))
        if wflagged:
            first_line = min(ln for _n, ln in wflagged)
            out.append(Finding(
                "static", "error", r.file,
                "this edit assigns to identifier(s) that are never declared "
                "in this module (no `let`/`const`/`var`, parameter, import or "
                "function/class binding), so in strict mode the line throws "
                "`ReferenceError: <name> is not defined` at runtime (no linter "
                "or test process was run). Declare each name before assigning "
                "to it:\n"
                + "\n".join(f"- `{n}` (assigned near line {ln})"
                            for n, ln in wflagged[:15]),
                line=first_line))
    return out


# ------------------------------- JS temporal-dead-zone self-shadow (P3-02)
# `const TOWERS = TOWERS;` (or `let x = x + 1;`) declares a binding and reads
# it inside its own initializer, which is a temporal-dead-zone ReferenceError
# the moment the line runs. This is a conservative AST check: only a bare
# `identifier` read of the declared name inside its own initializer -- one
# evaluated immediately (never inside a nested function/class body) and not a
# property-access base -- is flagged. Property names are `property_identifier`
# nodes and shorthand `{ x }` is a `shorthand_property_identifier`, so both
# are excluded automatically.
_JS_TDZ_SKIP_NODES = frozenset({
    "arrow_function", "function_expression", "function_declaration",
    "generator_function", "generator_function_declaration",
    "method_definition", "class", "class_declaration",
    "abstract_class_declaration",
})


def _js_tdz_self_shadows(root_node, spec_mod) -> list[tuple[str, int]]:
    """(name, line) for each const/let self-shadow in a JS/TS tree."""
    out: list[tuple[str, int]] = []
    for node in spec_mod._walk_ts(root_node):
        if node.type != "variable_declarator":
            continue
        name_node = node.child_by_field_name("name")
        if name_node is None or name_node.type != "identifier":
            continue
        name = spec_mod._ts_text(name_node)
        if not name:
            continue
        value = node.child_by_field_name("value")
        if value is None:
            continue
        # Walk the initializer WITHOUT descending into nested function/class
        # bodies: `const f = () => f()` is a valid recursive arrow (the body
        # runs after the binding is initialised), not a TDZ read.
        stack = [value]
        while stack:
            sub = stack.pop()
            if sub.type == "identifier" and spec_mod._ts_text(sub) == name:
                parent = sub.parent
                # `const obj = obj.x` / `const obj = obj[0]`: the name is the
                # base of a property access, not a direct free read.
                if parent is not None and parent.type in (
                        "member_expression", "subscript_expression"):
                    if parent.child_by_field_name("object") == sub:
                        continue
                out.append((name, node.start_point[0] + 1))
                break
            if sub.type in _JS_TDZ_SKIP_NODES:
                continue
            stack.extend(reversed(sub.named_children))
    return out


def check_js_tdz(results) -> list[Finding]:
    """P3-02: flag a const/let self-shadow that throws a temporal-dead-zone
    ReferenceError the moment the declaration is evaluated."""
    out: list[Finding] = []
    for r in results or ():
        if not getattr(r, "ok", False) or not getattr(r, "file", ""):
            continue
        suffix = _file_suffix(r.file)
        if suffix not in _JS_UNDEF_EXTS:
            continue
        after = getattr(r, "after", None)
        if after is None:
            continue
        try:
            from .. import spec as spec_mod
        except Exception:
            continue
        try:
            with spec_mod._ts_guard():
                root_node = spec_mod._ts_parse(after, suffix)
                if root_node is None:
                    continue
                hits = _js_tdz_self_shadows(root_node, spec_mod)
        except Exception:
            continue
        for name, line in hits:
            out.append(Finding(
                "tdz_self", "error", r.file,
                f"`const {name} = {name};` (or a `let` twin) reads its own "
                f"binding inside its initializer, which throws "
                f"`ReferenceError: Cannot access '{name}' before "
                f"initialization` at runtime (no linter or test process was "
                f"run). Rename one side of the declaration.",
                line=line))
    return out


# ------------------------------------------- empty JS test files (item 10)
# `node --test` exits 0 on a file that defines no test cases: a "test" file
# of helpers, constants or commented-out cases reads as a green suite while
# verifying nothing. Count real invocations only -- `function test(` is a
# helper declaration and `regex.test(` a method call, neither is a case.
_JS_TEST_EXTS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx")
_JS_TEST_CALL_RE = re.compile(
    r"(?<![\w$.])(?:test|it|describe|suite)"
    r"(?:\.(?:only|skip|todo|concurrent))*\s*\(")
_JS_TEST_DECL_RE = re.compile(r"\bfunction\s+(?:test|it|describe|suite)\s*\(")


def _is_js_test_file(rel: str) -> bool:
    """A JS/TS file named or placed like a test (`*.test.js`, `*.spec.ts`,
    or under a test/tests/__tests__ directory)."""
    low = str(rel or "").replace("\\", "/").lower()
    if not low.endswith(_JS_TEST_EXTS):
        return False
    base = low.rsplit("/", 1)[-1]
    stem = base.rsplit(".", 1)[0]
    if stem.endswith((".test", ".spec")):
        return True
    return any(p in ("test", "tests", "__tests__")
               for p in low.split("/")[:-1])


def check_empty_js_tests(results) -> list[Finding]:
    """Warn on an edited JS/TS test file whose new content defines zero test
    cases: the runner reports 0 tests and passes, so the file verifies
    nothing. A warning, not an error -- naming conventions are heuristic."""
    out: list[Finding] = []
    for r in results or ():
        if not getattr(r, "ok", False) or not getattr(r, "file", ""):
            continue
        if not _is_js_test_file(r.file):
            continue
        after = getattr(r, "after", None)
        before = getattr(r, "before", None)
        if after is None or before == after:
            continue
        body = re.sub(r"/\*.*?\*/", " ", after, flags=re.S)
        body = re.sub(r"//[^\n]*", " ", body)
        body = _JS_TEST_DECL_RE.sub(" ", body)
        if _JS_TEST_CALL_RE.search(body):
            continue
        out.append(Finding(
            "empty_tests", "warn", r.file,
            "this test file defines no test cases (no `test(`/`it(`/"
            "`describe(`/`suite(` invocation): `node --test` reports 0 "
            "tests and exits 0, so it verifies nothing. Add real test "
            "cases for the behavior it names."))
    return out


# --------------------------------------- WP-8104: test assertion-count gate
# `node --test` and pytest both report a comment-only / empty test stub as
# passing (0 tests, exit 0). A test-named file with ZERO real assertions
# verifies nothing, so the deterministic gate rejects it before any runner
# is paid. Counting is mechanical: Python `assert` statements and assert*/
# fail/pytest.raises calls; JS assert(...)/expect(...)/t.equal(...)/.should.


def _is_py_test_file(rel: str) -> bool:
    """A Python file named like a test (`test_*.py` / `*_test.py`)."""
    low = str(rel or "").replace("\\", "/").lower()
    if not low.endswith(".py"):
        return False
    stem = low.rsplit("/", 1)[-1][:-3]
    return stem.startswith("test_") or stem.endswith("_test")


_PY_ASSERT_FALLBACK_RE = re.compile(r"(?m)^\s*assert\b")
_PY_ASSERT_ATTR_RE = re.compile(r"\.\s*(?:assert\w*|fail)\s*\(")
_PY_PYTEST_CALL_RE = re.compile(
    r"\bpytest\s*\.\s*(?:raises|warns|fail|deprecated_call)\s*\(")


def _py_assertion_count(text: str) -> int:
    """Real assertions in Python test source: `assert` statements plus
    unittest/mock `self.assert*`/`fail` calls and `pytest.raises`-style
    context managers. Comments and docstrings never count. Unparseable
    text falls back to the same shapes by regex (the syntax gate owns the
    parse error itself)."""
    body = text if isinstance(text, str) else ""
    try:
        tree = ast.parse(body)
    except (SyntaxError, ValueError, TypeError):
        return (len(_PY_ASSERT_FALLBACK_RE.findall(body))
                + len(_PY_ASSERT_ATTR_RE.findall(body))
                + len(_PY_PYTEST_CALL_RE.findall(body)))
    n = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            n += 1
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute):
                if fn.attr.startswith("assert") or fn.attr == "fail":
                    n += 1
                elif (isinstance(fn.value, ast.Name)
                        and fn.value.id == "pytest"
                        and fn.attr in ("raises", "warns", "fail",
                                        "deprecated_call")):
                    n += 1
    return n


_JS_ASSERT_CALL_RE = re.compile(
    r"(?<![\w$])(?:assert|expect)\s*(?:\.\s*[\w$]+\s*)?\(")
_JS_ASSERT_METHOD_RE = re.compile(
    r"\.\s*(?:ok|is|not|equal|notEqual|deepEqual|notDeepEqual|strictEqual"
    r"|notStrictEqual|deepStrictEqual|notDeepStrictEqual|throws|doesNotThrow"
    r"|rejects|doesNotReject|match|doesNotMatch|fail)\s*\(")
_JS_SHOULD_RE = re.compile(r"\.\s*should\s*[.(]")


def _js_assertion_count(text: str) -> int:
    """Real assertions in JS/TS test source (node:test, jest/vitest, chai,
    mocha): `assert(...)`/`assert.x(...)`, `expect(...)`, the node:test
    `t.equal(...)` family and chai `.should`. Comments are stripped first."""
    body = re.sub(r"/\*.*?\*/", " ", str(text or ""), flags=re.S)
    body = re.sub(r"//[^\n]*", " ", body)
    return (len(_JS_ASSERT_CALL_RE.findall(body))
            + len(_JS_ASSERT_METHOD_RE.findall(body))
            + len(_JS_SHOULD_RE.findall(body)))


def check_test_assertions(results, gather_edits=()) -> list[Finding]:
    """WP-8104: reject an edited test file whose new content carries zero
    real assertions -- the comment-only / empty stub `node --test` or pytest
    would report as passing. An error, not a warning: a test that asserts
    nothing is not a test. Files whose content did not change are skipped.

    `gather_edits` adds Result-shaped evidence for test files a gather-phase
    `write`/`append` (or any recorded workspace/shell mutation) created or
    modified: those land before the answer phase and produce no answer-phase
    Result, so a comment-only stub written during lookup used to bypass this
    gate entirely and `node --test` reported 1 pass / 0 assertions while the
    task exited green (CLI-10)."""
    out: list[Finding] = []
    for r in list(results or ()) + list(gather_edits or ()):
        if not getattr(r, "ok", False) or not getattr(r, "file", ""):
            continue
        after = getattr(r, "after", None)
        before = getattr(r, "before", None)
        if after is None or before == after:
            continue
        if _is_py_test_file(r.file):
            count = _py_assertion_count(after)
            runner = "pytest"
        elif _is_js_test_file(r.file):
            count = _js_assertion_count(after)
            runner = "node --test"
        else:
            continue
        if count:
            continue
        out.append(Finding(
            "empty_tests", "error", r.file,
            "this test file contains zero real assertions (comment-only or "
            "empty stub): the runner would report it as passing while it "
            f"verifies nothing. Add concrete assertions ({runner} counts "
            "`assert`/`self.assert*`/`pytest.raises` in Python and "
            "`assert(...)`/`expect(...)`/`t.equal(...)` in JS/TS)."))
    return out


# ------------------------- WP-8104: creation-order-aware frontend gate
# The frontend contract gate evaluates the FINAL applied state, but a plan
# creates files in order: `main.js` may import `./engine.js` that a later
# task (or the same scaffold) has not written yet. Such an import is PENDING,
# not a hard contract error. Likewise a "does not parse" violation is only
# this edit's breakage when the verified pre-edit buffer parsed cleanly (or
# the file is newly created) -- never the false "it did not parse before
# this edit either" reading.

_FE_LOC_RE = re.compile(
    r"(?:FrontendContractError|ContractError) in ([^:\n]+):(\d+):")
_FE_MISSING_IMPORT_RE = re.compile(
    r"(?:imports|re-exports) '([^']+)', but no such file exists")
_FE_MISSING_ASSET_RE = re.compile(
    r"references missing (?:script|stylesheet) asset '([^']+)'")
_FE_MISSING_PYMODULE_RE = re.compile(
    r"imports '([.\w]+)' from package '([\w.]+)', "
    r"but that module does not exist")
_JS_RESOLVE_EXTS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts",
                    ".cts")


def frontend_error_location(error: str) -> tuple[str, int]:
    """(file, 1-based line) a contract error names, or ("", 0)."""
    m = _FE_LOC_RE.search(str(error or ""))
    return (m.group(1).replace("\\", "/"), int(m.group(2))) if m else ("", 0)


# H5-08: a unit-test file (node:test / vitest / jest) is not a browser entry
# point, so the frontend/DOM contract gate must never reject it. Detection is
# by naming convention first, then by the file actually importing a test runner.
_TEST_RUNNER_IMPORT_RE = re.compile(
    r"""['"](?:node:test|node:assert(?::strict)?|vitest|jest|"""
    r"""@jest/globals|mocha|chai)['"]""")


def is_frontend_test_file(rel: str, text: str | None = None) -> bool:
    """True when `rel` is a unit-test file the frontend contract gate skips:
    a ``*.test.*`` / ``*.spec.*`` name, a ``test``/``tests``/``__tests__``
    directory, or a JS/TS file that imports a test runner (`node:test`,
    `vitest`, `jest`). `text` (the file's content) enables the import probe
    for files that do not follow the naming convention."""
    low = str(rel or "").replace("\\", "/").lower()
    if not low.endswith(_JS_TEST_EXTS):
        return False
    base = low.rsplit("/", 1)[-1]
    stem = base.rsplit(".", 1)[0]
    if stem.endswith((".test", ".spec")):
        return True
    if any(p in ("test", "tests", "__tests__") for p in low.split("/")[:-1]):
        return True
    return bool(text) and bool(_TEST_RUNNER_IMPORT_RE.search(text))


def _filter_test_file_errors(root, errors, results=None) -> list[str]:
    """Drop frontend-contract errors that belong to unit-test files (H5-08):
    the DOM/contract gate runs on browser entry points, never on a plain
    test file, whose `document`/arity findings are false positives or static
    concerns the separate static gate owns. The file's content is taken from
    `results` (already-applied buffers) or read from disk (bounded), so a
    test file that does not follow the naming convention is still skipped
    when it imports a test runner."""
    if not errors:
        return list(errors or ())
    by_rel: dict[str, str] = {}
    for r in results or ():
        rel = str(getattr(r, "file", "") or "").replace("\\", "/")
        text = getattr(r, "after", None)
        if rel and isinstance(text, str):
            by_rel.setdefault(rel, text)
    out: list[str] = []
    for e in errors:
        rel, _line = frontend_error_location(str(e))
        if not rel or not is_frontend_test_file(rel):
            out.append(str(e))
            continue
        text = by_rel.get(rel)
        if text is None:
            try:
                p = Path(root) / rel
                if p.is_file() and p.stat().st_size <= 2_000_000:
                    text = fileio.read_text(p)
            except (OSError, ValueError):
                text = None
        if is_frontend_test_file(rel, text=text):
            continue            # unit-test file: not a browser contract target
        out.append(str(e))
    return out


def format_frontend_violations(errors, limit: int = 5) -> list[str]:
    """Concrete `file:line: message` lines for CLI/GUI output -- never the
    opaque 'N violation(s)' count alone."""
    out: list[str] = []
    for e in list(errors or ())[:max(0, int(limit))]:
        text = str(e)
        rel, line = frontend_error_location(text)
        msg = _FE_LOC_RE.sub("", text, count=1).strip()
        out.append(f"{rel}:{line}: {msg[:160]}" if rel else text[:160])
    return out


def pre_edit_parse_baseline(results, rels=None) -> dict[str, bool]:
    """rel -> whether the VERIFIED pre-edit buffer parses cleanly. Uses the
    same validator family the frontend gate uses (node --check / tree-sitter
    for JS, ast.parse for Python). A creation (empty `before`) parses trivially:
    there was no file to be broken. Only ok results with a recorded `before`
    are entered; an absent entry means 'unknown' and never excuses an error.
    `rels`, when given, restricts the scan to those files (the parse check
    can spawn `node --check`, so only the files a parse error names pay)."""
    want = ({_norm_rel(r) for r in rels} if rels is not None else None)
    out: dict[str, bool] = {}
    for r in results or ():
        if not getattr(r, "ok", False) or not getattr(r, "file", ""):
            continue
        before = getattr(r, "before", None)
        if before is None:
            continue
        rel = str(r.file).replace("\\", "/")
        if want is not None and _norm_rel(rel) not in want:
            continue
        if before == "":
            out[rel] = True      # a creation: nothing existed to be broken
            continue
        try:
            if _file_suffix(rel) in _JS_TEST_EXTS:
                from .. import spec as spec_mod
                problem = spec_mod._fe_js_syntax_problem(rel, before)
                out[rel] = problem is None
            else:
                bad, _, _ = _syntax_problem(rel, before)
                out[rel] = not bad
        except Exception:
            bad, _, _ = _syntax_problem(rel, before)
            out[rel] = not bad
    return out


def _norm_rel(p: str) -> str:
    p = str(p or "").replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _pending_target(root, error: str, pending: set[str]) -> str:
    """The queued sibling a missing-import/asset error points at, or ''.
    `pending` holds normalized root-relative paths queued in the same
    plan/scaffold (creations that have not landed yet)."""
    text = str(error or "")
    rel, _line = frontend_error_location(text)
    if not rel:
        return ""
    import posixpath

    def hit(cand: str) -> str:
        cand = _norm_rel(posixpath.normpath(cand))
        return cand if cand.casefold() in pending else ""

    m = _FE_MISSING_IMPORT_RE.search(text)
    if m:
        spec = m.group(1)
        if not spec.startswith("."):
            return ""
        base = posixpath.dirname(rel)
        cand = posixpath.normpath(posixpath.join(base, spec))
        stems = [cand]
        if cand.lower().endswith(_JS_RESOLVE_EXTS):
            stems.append(cand.rsplit(".", 1)[0])
        for stem in stems:
            for target in [stem] + [stem + e for e in _JS_RESOLVE_EXTS] + [
                    stem + "/index" + e for e in _JS_RESOLVE_EXTS]:
                got = hit(target)
                if got:
                    return got
        return ""
    m = _FE_MISSING_ASSET_RE.search(text)
    if m:
        ref = m.group(1).split("?")[0].split("#")[0]
        if not ref or ref.startswith(("http://", "https://", "//")):
            return ""
        for cand in (posixpath.join(posixpath.dirname(rel), ref),
                     ref.lstrip("/")):
            got = hit(cand)
            if got:
                return got
        return ""
    m = _FE_MISSING_PYMODULE_RE.search(text)
    if m:
        dotted, pkg = m.group(1), m.group(2)
        module = (pkg + dotted).strip(".")
        path = module.replace(".", "/")
        for target in (path + ".py", path + "/__init__.py"):
            got = hit(target)
            if got:
                return got
    return ""


# BUG-009: the JS contract gate's arity range counts every plain parameter as
# required, so a call omitting an OPTIONAL trailing parameter (one guarded in
# the body, e.g. `if (Array.isArray(enemyProjectiles)) ...`) was rejected and
# rolled back working files. The gate seam here re-proves the real
# (min_arity, max_arity) from the definition before blocking such an error.
_JS_ARITY_ERROR_RE = re.compile(
    r"calls ([A-Za-z_$][\w$]*)\(\.\.\.\) with (\d+) argument\(s\) "
    r"imported from ([^,\n]+), where the function is defined as ")
_JS_FUNC_DEF_RE = re.compile(
    r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(")
_JS_IDENT_BOUNDARY = r"(?![\w$])"


def _js_skip_literal(text: str, i: int) -> int:
    """Index past the string/template literal or comment starting at ``i``
    (or ``i`` itself when none starts there). Keeps brace/paren scanners from
    counting punctuation inside literals."""
    n = len(text)
    ch = text[i]
    if ch in "'\"`":
        quote = ch
        i += 1
        while i < n:
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == quote:
                return i + 1
            i += 1
        return n
    if ch == "/" and i + 1 < n:
        if text[i + 1] == "/":
            j = text.find("\n", i)
            return n if j == -1 else j + 1
        if text[i + 1] == "*":
            j = text.find("*/", i + 2)
            return n if j == -1 else j + 2
    return i


def _js_matching(text: str, start: int, open_ch: str, close_ch: str) -> int:
    """Index just past the bracket matching ``text[start]`` (literal-aware),
    or -1 when unbalanced."""
    depth = 0
    i, n = start, len(text)
    while i < n:
        ch = text[i]
        if ch in "'\"`" or (ch == "/" and i + 1 < n
                            and text[i + 1] in "/*"):
            i = _js_skip_literal(text, i)
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return -1


def _js_split_params(params: str) -> list[str]:
    """Top-level comma split of a parameter list (nesting/literal aware)."""
    out: list[str] = []
    depth = 0
    cur: list[str] = []
    i, n = 0, len(params)
    while i < n:
        ch = params[i]
        if ch in "'\"`" or (ch == "/" and i + 1 < n
                            and params[i + 1] in "/*"):
            j = _js_skip_literal(params, i)
            cur.append(params[i:j])
            i = j
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    if "".join(cur).strip():
        out.append("".join(cur))
    return [p.strip() for p in out if p.strip()]


def _js_mask_literals_comments(text: str) -> str:
    """Blank out string/template literals and comments (length-preserving) so
    guard detection never reads ``if (b)`` inside a comment or string."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in "'\"`" or (ch == "/" and i + 1 < n and text[i + 1] in "/*"):
            j = _js_skip_literal(text, i)
            out.append(" " * (j - i))
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _js_param_optional_in_body(body: str, name: str) -> bool:
    """True when the function body guards ``name`` as optional: ``if (p)``,
    ``if (!p)``, ``if (p !== undefined)`` / ``== null`` (either order),
    ``typeof p``, ``Array.isArray(p)``, ``p &&`` / ``p ||`` / ``p ??`` or
    ``p?.`` (BUG-009)."""
    if not body or not name:
        return False
    body = _js_mask_literals_comments(body)
    n = re.escape(name)
    pat = (
        rf"(?<![\w$])if\s*\(\s*!?\s*{n}{_JS_IDENT_BOUNDARY}"
        rf"|(?<![\w$])typeof\s+{n}{_JS_IDENT_BOUNDARY}"
        rf"|Array\.isArray\(\s*{n}\s*\)"
        rf"|(?<![\w$]){n}\s*(?:&&|\|\||\?\?)"
        rf"|(?<![\w$]){n}\?\."
        rf"|(?<![\w$]){n}\s*(?:===|!==|==|!=)\s*(?:undefined|null)\b"
        rf"|(?:undefined|null)\s*(?:===|!==|==|!=)\s*{n}{_JS_IDENT_BOUNDARY}"
    )
    return re.search(pat, body) is not None


def _js_function_arity_range(source: str, name: str) -> tuple[int, int | None] | None:
    """``(min_arity, max_arity)`` proven from a JS function definition, or None
    when the shape cannot be proven (BUG-009). ``max_arity`` is None for a
    ``...rest`` tail (any number of arguments). A trailing parameter lowers
    ``min_arity`` when it has a ``= default``, is ``...rest``, is TS-optional
    (``p?``), or is guarded as optional in the body; a NON-trailing or
    unguarded required parameter still counts. Only a contiguous trailing
    run of optional parameters lowers the minimum -- a guarded middle
    parameter cannot be skipped by a shorter call."""
    if not source or not name:
        return None
    esc = re.escape(name)
    params_start = -1
    arrow = False
    m = None
    for fm in _JS_FUNC_DEF_RE.finditer(source):
        if fm.group(1) == name:
            m = fm
            params_start = fm.end() - 1      # the '(' itself
            break
    if m is None:
        am = re.search(
            rf"\b(?:const|let|var)\s+{esc}\s*=\s*(?:async\s*)?\(", source)
        if am:
            arrow = True
            params_start = am.end() - 1
    if params_start < 0:
        return None
    params_end = _js_matching(source, params_start, "(", ")")
    if params_end < 0:
        return None
    params = _js_split_params(source[params_start + 1:params_end - 1])
    # The block body (guard evidence). Expression-body arrows carry no block;
    # defaults/rest still prove optionality without one.
    body = ""
    k = params_end
    n = len(source)
    while k < n and source[k] in " \t\r\n":
        k += 1
    if arrow:
        if source[k:k + 2] == "=>":
            k += 2
            while k < n and source[k] in " \t\r\n":
                k += 1
    if k < n and source[k] == "{":
        end = _js_matching(source, k, "{", "}")
        if end > 0:
            body = source[k + 1:end - 1]
    flags: list[bool] = []
    has_rest = False
    for p in params:
        rest = p.startswith("...")
        if rest:
            has_rest = True
            p = p[3:].strip()
        # A top-level `= default` (not ==, =>, <=, >=, !=) marks optional.
        defaulted = False
        depth = 0
        i, pn = 0, len(p)
        name_end = pn
        while i < pn:
            ch = p[i]
            if ch in "'\"`" or (ch == "/" and i + 1 < pn
                                and p[i + 1] in "/*"):
                i = _js_skip_literal(p, i)
                continue
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            elif depth == 0 and ch == "=" and p[i:i + 2] not in ("==", "=>") \
                    and (i == 0 or p[i - 1] not in "=!<>"):
                defaulted = True
                name_end = i
                break
            elif depth == 0 and ch == ":" and not rest:
                name_end = i                 # TS type annotation
                break
            i += 1
        head = p[:name_end].strip()
        ts_optional = head.endswith("?")
        if ts_optional:
            head = head[:-1].strip()
        if head.startswith("{") or head.startswith("["):
            # Destructured parameter: no simple name to guard-check; only a
            # default (or rest) proves it optional.
            flags.append(defaulted or rest)
            continue
        if not re.fullmatch(r"[A-Za-z_$][\w$]*", head):
            return None                      # unknown shape: never guess
        optional = (defaulted or rest or ts_optional
                    or _js_param_optional_in_body(body, head))
        flags.append(optional)
    total = len(params)
    minimum = total
    while minimum > 0 and flags[minimum - 1]:
        minimum -= 1
    return (minimum, None if has_rest else total)


def _optional_arity_false_positive(root, error: str, results=None) -> bool:
    """True when a JS arity ContractError is provably a false positive: the
    call's argument count fits the definition's REAL (min, max) range once
    optional trailing parameters are honoured (BUG-009). Reads the target's
    applied buffer (or disk); never raises and never guesses -- an unprovable
    shape keeps the original error blocking."""
    try:
        m = _JS_ARITY_ERROR_RE.search(str(error or ""))
        if not m:
            return False
        name, argc, target = m.group(1), int(m.group(2)), m.group(3).strip()
        rel = _norm_rel(target)
        if not rel or ".." in rel.split("/"):
            return False
        source = None
        for r in results or ():
            if getattr(r, "ok", False) and _norm_rel(getattr(r, "file", "")) == rel:
                source = getattr(r, "after", None)
                break
        if source is None:
            path = Path(root) / rel
            if not path.is_file() or path.stat().st_size > 2_000_000:
                return False
            source = fileio.read_text(path)
        rng = _js_function_arity_range(str(source or ""), name)
        if rng is None:
            return False
        minimum, maximum = rng
        return minimum <= argc and (maximum is None or argc <= maximum)
    except Exception:
        return False


# B1: the contract gate evaluates the FINAL applied state, but a plan creates
# files in order. Two shapes are pending contracts, not breaches by this edit
# set, and must never roll back freshly created files:
#   A. an UNTOUCHED importer still names an export of a file this reply just
#      created -- the stale importer is a later task's work;
#   B. a newly created page references a local script/stylesheet asset that
#      has not landed yet (it may be queued in a later task even when
#      `pending_files` does not name it).
_FE_EXPORT_TARGET_RE = re.compile(
    r"(?:imports|re-exports)(?: the default export)?(?: '[^']*')? from "
    r"([^,\n]+), but ")


def _created_and_edited_files(results) -> tuple[set[str], set[str]]:
    """(created, edited) case-folded normalized rels from applied results. A
    creation is an ok result whose verified `before` was empty and whose
    `after` carries content; every ok result with a file counts as edited.
    An absent `before` is unknown, never a creation."""
    created: set[str] = set()
    edited: set[str] = set()
    for r in results or ():
        if not getattr(r, "ok", False) or not getattr(r, "file", ""):
            continue
        rel = _norm_rel(str(r.file))
        if not rel:
            continue
        edited.add(rel.casefold())
        if getattr(r, "before", None) == "" \
                and str(getattr(r, "after", "") or ""):
            created.add(rel.casefold())
    return created, edited


def _creation_contract_note(text: str, created: set[str],
                            edited: set[str]) -> str:
    """The pending-contract suffix for a B1 shape, or '' when the error is a
    real breach by this edit set (or unrelated to a creation). An import
    mismatch whose importer WAS edited here stays blocking: this reply owns
    both sides of that contract. A stale importer whose target was NOT newly
    created stays blocking too -- nothing about this edit set excuses it."""
    rel, _line = frontend_error_location(text)
    if not rel:
        return ""
    rel_key = _norm_rel(rel).casefold()
    m = _FE_EXPORT_TARGET_RE.search(text)
    if m:
        target = _norm_rel(m.group(1).strip())
        if target and rel_key not in edited \
                and target.casefold() in created:
            return (f" [pending contract: '{rel}' was not edited in this "
                    f"reply; '{target}' was just created, so the stale "
                    "import is a later task's work, not a breach by this "
                    "edit set]")
        return ""
    m = _FE_MISSING_ASSET_RE.search(text)
    if m and rel_key in created:
        ref = m.group(1)
        return (f" [pending contract: '{rel}' is newly created; the "
                f"referenced asset '{ref}' has not landed yet and may be "
                "created by a later task in this plan]")
    return ""


# B10: spec's JS bound-name walk misses a bare single-identifier arrow
# parameter (`btn => ...`), so `buttons.forEach(btn => btn.click())` was
# reported as `calls btn() but nothing in the project defines it` and the
# whole edit set rolled back. Re-prove the binding from the flagged file's
# applied buffer before blocking such an error.
_JS_UNDEF_CALL_RE = re.compile(
    r"calls ([A-Za-z_$][\w$]*)\(\) but nothing in the project defines it")
_JS_ARROW_GROUP_RE = re.compile(r"\(([^()]*)\)\s*=>")


def _arrow_param_false_positive(root, error: str, results=None) -> bool:
    """True when the name a 'calls X() but nothing defines it' error flags is
    really bound as an arrow-function parameter in the flagged file (`btn =>`,
    `async btn =>`, `(btn, idx) =>`, a destructured or defaulted param). Reads
    the applied buffer (or disk); tree-sitter first, a literal-blanked regex
    proof when the grammar is absent. Never raises and never guesses: an
    unprovable shape keeps the original error blocking."""
    try:
        m = _JS_UNDEF_CALL_RE.search(str(error or ""))
        if not m:
            return False
        name = m.group(1)
        rel = _norm_rel(frontend_error_location(str(error))[0])
        if not rel or ".." in rel.split("/"):
            return False
        suffix = _file_suffix(rel)
        if suffix not in _JS_TEST_EXTS:
            return False
        source = None
        for r in results or ():
            if getattr(r, "ok", False) \
                    and _norm_rel(getattr(r, "file", "")) == rel:
                source = getattr(r, "after", None)
                break
        if source is None:
            path = Path(root) / rel
            if not path.is_file() or path.stat().st_size > 2_000_000:
                return False
            source = fileio.read_text(path)
        source = str(source or "")
        if not source.strip():
            return False
        try:
            from .. import spec as spec_mod
            with spec_mod._ts_guard():
                root_node = spec_mod._ts_parse(source, suffix)
                if root_node is not None:
                    bound = (_js_arrow_param_bindings(root_node, spec_mod)
                             | _js_loop_bindings(root_node, spec_mod))
                    return name in bound
        except Exception:
            pass
        # Regex fallback: blank literals/comments so a string can never prove
        # a binding, then look for the name in an arrow parameter position.
        from .. import webcheck
        code = webcheck._js_code(source)
        if re.search(r"(?<![\w$.])(?:async\s+)?" + re.escape(name)
                     + r"\s*=>", code):
            return True
        for g in _JS_ARROW_GROUP_RE.finditer(code):
            for param in g.group(1).split(","):
                head = param.strip()
                if head.startswith("..."):
                    head = head[3:].strip()
                head = re.split(r"[=:]", head, maxsplit=1)[0].strip()
                if head == name:
                    return True
        return False
    except Exception:
        return False


def creation_aware_frontend_errors(root, errors, results=None,
                                   pending_files=()) -> tuple[list[str],
                                                              list[str]]:
    """(blocking, pending_notes) for frontend contract errors against the
    final applied state (WP-8104).

    - A 'does not parse' error whose VERIFIED pre-edit buffer also fails the
      same parse is pre-existing breakage, not this edit's: it moves to the
      notes. A file that parsed cleanly before (or is newly created) keeps
      the error as blocking -- the gate never claims 'it did not parse
      before this edit either' without verifying that claim.
    - A missing import/asset whose target is queued in the same plan or
      scaffold (`pending_files`) is pending, not a hard contract error.
    - An arity error whose call actually fits the definition's REAL range
      once optional trailing parameters (``= default``, ``...rest`` or a
      body guard like ``if (Array.isArray(p))``) are honoured is a false
      positive, not a contract breach (BUG-009). Too MANY arguments or an
      omitted REQUIRED parameter stay blocking.
    - B1: an export mismatch whose importer was NOT edited here but whose
      target this reply just created is a pending contract (the stale
      importer is a later task's work); a missing local asset referenced by
      a newly created page is pending too. Neither rolls back the creation.
    - B10: a 'calls X() but nothing in the project defines it' error whose
      X is provably an arrow-function parameter in the flagged file is a
      false positive (spec's bound-name walk misses bare arrow params).
    - Everything else stays blocking, unchanged.
    Never raises: a gate helper must not sink the task it cannot check."""
    blocking: list[str] = []
    notes: list[str] = []
    try:
        # H5-08: a unit-test file (node:test / vitest / jest) is never a
        # browser contract target -- drop its errors before any classification.
        errors = _filter_test_file_errors(root, errors, results)
        parse_rels = {frontend_error_location(str(e))[0]
                      for e in (errors or ()) if "does not parse" in str(e)}
        parse_rels.discard("")
        baseline = pre_edit_parse_baseline(results, rels=parse_rels)
        pending = {_norm_rel(f).casefold() for f in (pending_files or ())
                   if str(f or "").strip()}
        created, edited = _created_and_edited_files(results)
        for e in errors or ():
            text = str(e)
            rel, _line = frontend_error_location(text)
            if "does not parse" in text and rel and rel in baseline \
                    and not baseline[rel]:
                notes.append(text + " [pre-existing: the verified pre-edit "
                             "buffer does not parse either]")
                continue
            if pending:
                target = _pending_target(root, text, pending)
                if target:
                    notes.append(text + f" [pending: '{target}' is queued "
                                 "in this plan/scaffold]")
                    continue
            if "argument(s)" in text and _optional_arity_false_positive(
                    root, text, results):
                notes.append(text + " [optional trailing parameters: the "
                             "call fits the function's real arity range]")
                continue
            if created:
                suffix = _creation_contract_note(text, created, edited)
                if suffix:
                    notes.append(text + suffix)
                    continue
            if "nothing in the project defines it" in text \
                    and _arrow_param_false_positive(root, text, results):
                notes.append(text + " [arrow parameter: the called name is "
                             "bound as a callback parameter in this file]")
                continue
            blocking.append(text)
    except Exception:
        return list(errors or ()), []
    return blocking, notes


_PLAN_FILE_TOKEN_RE = re.compile(
    r"[\w.@/\\-]+\.(?:py|js|mjs|cjs|jsx|ts|tsx|mts|cts|html|htm|css|json)\b")


def queued_plan_files(texts) -> list[str]:
    """Path-like tokens mentioned in plan task lines / a scaffold goal: the
    files the same plan still queues. Used as `pending_files` so an import
    of a sibling a later task creates is pending, not a contract error."""
    out: list[str] = []
    for t in texts or ():
        for m in _PLAN_FILE_TOKEN_RE.finditer(str(t or "")):
            p = _norm_rel(m.group(0))
            if p and p not in out:
                out.append(p)
    return out[:200]


def save_failed_candidates(root, results, label: str = "gate",
                           reason: str = "") -> Path | None:
    """WP-8104: preserve failed candidate edits OUTSIDE the ratchet before a
    rollback, under `.pedacito/failed_candidates/<stamp>-<label>/<rel>`, so
    the rejected content stays inspectable without polluting the workspace.
    Writes each ok result's final `after` buffer plus a manifest.json.
    Bounded (40 files, 2 MB each) and never raises; returns the directory
    written, or None when there was nothing to save."""
    try:
        items = [r for r in (results or ())
                 if getattr(r, "ok", False) and getattr(r, "file", "")
                 and getattr(r, "after", None) is not None]
        if not items:
            return None
        import time
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(label or "gate"))[:40]
        base = Path(root) / ".pedacito" / "failed_candidates" / f"{stamp}-{safe}"
        n = 1
        while base.exists() and n < 100:
            base = base.with_name(f"{stamp}-{safe}-{n}")
            n += 1
        saved: list[str] = []
        for r in items[:40]:
            rel = _norm_rel(r.file)
            if not rel or ".." in rel.split("/"):
                continue
            text = str(r.after)
            if len(text) > 2_000_000:
                text = text[:2_000_000] + "\n... (truncated)\n"
            dest = base / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")
            saved.append(rel)
        if not saved:
            return None
        (base / "manifest.json").write_text(json.dumps({
            "label": str(label or "gate"),
            "reason": str(reason or "")[:500],
            "saved_at_utc": stamp,
            "files": saved,
        }, indent=2), encoding="utf-8")
        return base
    except Exception:
        return None


_CSS_SELECTOR_RE = re.compile(r"(?m)^([^/{}\n][^{}\n]*?)\s*\{")
_JS_EXPORT_NAME_RE = re.compile(
    r"\bexport\s+(?:const|let|var|function|class|async\s+function)\s+"
    r"([A-Za-z_$][\w$]*)")
_JS_CASE_RE = re.compile(r"\bcase\s+([^:\n]+?)\s*:")

_JS_FAMILY = (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".mts", ".cts")


def _dup_counts(items: list[str]) -> list[str]:
    """Items that occur more than once, in first-duplicate order."""
    dups: list[str] = []
    seen: set[str] = set()
    for it in items:
        if it in seen and it not in dups:
            dups.append(it)
        seen.add(it)
    return dups


def _duplicate_object_keys(text: str, suffix: str = ".js") -> list[str]:
    """Object-literal keys that repeat within the SAME `{...}` object literal.

    Scoped per-`object` AST node (CLI-06 / TUI-07): each ``object`` node's
    direct ``pair`` / ``shorthand_property_identifier`` children are checked
    in isolation, so keys never merge across sibling objects or separate
    functions, and a `Score: ` string literal is never read as a key (string
    fragments are not key nodes). The regex predecessor kept one ledger for
    the whole file and matched inside strings, flooding clean files with
    false-positive duplicate-key errors.

    Falls back to [] when tree-sitter is unavailable -- a heuristic warning
    must never invent a finding it cannot prove."""
    dups: list[str] = []
    try:
        from .. import spec as spec_mod
    except Exception:
        return dups
    try:
        with spec_mod._ts_guard():
            root_node = spec_mod._ts_parse(text, suffix)
            if root_node is None:
                return dups
            for obj in spec_mod._walk_ts(root_node):
                if obj.type != "object":
                    continue
                keys: list[str] = []
                for child in obj.named_children:
                    key = ""
                    if child.type == "pair":
                        knode = child.child_by_field_name("key")
                        if knode is not None and knode.type == "property_identifier":
                            key = spec_mod._ts_text(knode)
                        elif knode is not None and knode.type == "string":
                            key = spec_mod._ts_text(knode).strip("'\"`")
                    elif child.type == "shorthand_property_identifier":
                        key = spec_mod._ts_text(child)
                    if not key:
                        continue
                    if key in keys and key not in dups:
                        dups.append(key)
                    else:
                        keys.append(key)
    except Exception:
        return []
    return dups


def _duplicate_switch_cases_brace_fallback(text: str) -> list[str]:
    """Brace-depth switch-stack scanner used when tree-sitter is unavailable.

    Tracks each ``switch (...) {`` body as its own scope on a stack; a
    ``case`` label only counts toward the innermost switch whose body is at
    the current brace depth, so separate (or nested) switches never collide.
    Strings and comments are skipped so braces/keywords inside them cannot
    shift the depth. Conservative: an unprovable shape is simply not flagged."""
    dups: list[str] = []
    scopes: list[tuple[int, list[str]]] = []   # (switch body depth, labels)
    depth = 0
    pending_switch = False
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in "'\"`":                     # skip a string literal
            quote = ch
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            i = n if j == -1 else j + 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            i = n if j == -1 else j + 2
            continue
        if ch == "{":
            depth += 1
            if pending_switch:
                scopes.append((depth, []))
                pending_switch = False
            i += 1
            continue
        if ch == "}":
            if scopes and scopes[-1][0] == depth:
                for label in _dup_counts(scopes[-1][1]):
                    if label not in dups:
                        dups.append(label)
                scopes.pop()
            depth = max(0, depth - 1)
            i += 1
            continue
        if ch.isalpha() or ch in "_$":
            j = i
            while j < n and (text[j].isalnum() or text[j] in "_$"):
                j += 1
            word = text[i:j]
            if word == "switch":
                k = j
                while k < n and text[k] in " \t\r\n":
                    k += 1
                if k < n and text[k] == "(":
                    paren = 1
                    k += 1
                    while k < n and paren:
                        if text[k] == "(":
                            paren += 1
                        elif text[k] == ")":
                            paren -= 1
                        k += 1
                    while k < n and text[k] in " \t\r\n":
                        k += 1
                    if k < n and text[k] == "{":
                        pending_switch = True
                        i = k                # the body '{' opens next loop
                        continue
            elif word == "case" and scopes and depth == scopes[-1][0]:
                m = _JS_CASE_RE.match(text, i)
                if m:
                    label = m.group(1).strip()
                    if label:
                        scopes[-1][1].append(label)
                    i = m.end()
                    continue
            i = j
            continue
        i += 1
    return dups


def _duplicate_switch_cases(text: str, suffix: str = ".js") -> list[str]:
    """Case labels repeated within the SAME ``switch`` block (BUG-011).

    Two separate ``switch`` statements in one file may legitimately share
    labels (``applyPickup`` and ``drawPickup`` both handle ``case "shield"``);
    the old file-wide ledger flagged that as a duplicate. Scoping is per
    ``switch_statement`` AST node when tree-sitter is available, with a
    brace-depth switch-stack fallback otherwise. Labels are returned RAW
    (quotes kept) so ``case "1"`` never collides with ``case 1``; the caller
    strips quotes for display."""
    try:
        from .. import spec as spec_mod
    except Exception:
        spec_mod = None
    if spec_mod is not None:
        try:
            with spec_mod._ts_guard():
                root_node = spec_mod._ts_parse(text, suffix)
                if root_node is not None:
                    dups: list[str] = []
                    for node in spec_mod._walk_ts(root_node):
                        if node.type != "switch_statement":
                            continue
                        body = node.child_by_field_name("body")
                        if body is None:
                            continue
                        labels: list[str] = []
                        for case in body.named_children:
                            if case.type != "switch_case":
                                continue
                            val = case.child_by_field_name("value")
                            if val is None:
                                continue
                            label = spec_mod._ts_text(val).strip()
                            if label:
                                labels.append(label)
                        for label in _dup_counts(labels):
                            if label not in dups:
                                dups.append(label)
                    return dups
        except Exception:
            pass
    return _duplicate_switch_cases_brace_fallback(text)


def check_duplicate_css_js(results, root=None) -> list[Finding]:
    """Duplicate CSS selectors / JS `export` names / `case` labels / object
    keys in the edited text of `.css`/`.js`/`.mjs`/`.ts` files. A duplicate
    selector or export silently overrides the first declaration; a duplicate
    `case` label or object key is a bug. Returns warnings, never errors (the
    model gets one chance to de-duplicate before the frontend gate)."""
    out: list[Finding] = []
    for r in results or []:
        if not getattr(r, "ok", False):
            continue
        rel = str(getattr(r, "file", "") or "")
        ext = rel.lower().rpartition(".")[2]
        text = getattr(r, "after", "") or ""
        if not text:
            continue
        if ext == "css":
            sels = [m.group(1).strip() for m in _CSS_SELECTOR_RE.finditer(text)]
            for sel in _dup_counts(sels):
                out.append(Finding(
                    "duplicate", "warn", rel,
                    f"duplicate CSS selector '{sel}' in {rel}: the later rule "
                    "silently overrides the first"))
        elif f".{ext}" in _JS_FAMILY:
            for name in _dup_counts(_JS_EXPORT_NAME_RE.findall(text)):
                out.append(Finding(
                    "duplicate", "warn", rel,
                    f"duplicate JS export '{name}' in {rel}: a later `export "
                    "{name}` shadows the first and breaks importers"))
            # BUG-011: scoped per switch block -- separate switches sharing
            # labels never collide; quotes are stripped for display only.
            for label in _duplicate_switch_cases(text, suffix=f".{ext}"):
                shown = label.strip("'\"`")
                out.append(Finding(
                    "duplicate", "warn", rel,
                    f"duplicate switch case '{shown}' in {rel}: only the first "
                    "branch is ever reached"))
            for key in _duplicate_object_keys(text, suffix=f".{ext}"):
                out.append(Finding(
                    "duplicate", "warn", rel,
                    f"duplicate object key '{key}' in {rel}: the earlier value "
                    "is overwritten"))
    return out


# ------------------------------------------------- static-site build hijack
# A design task on a plain HTML/CSS workspace keeps getting "upgraded" into a
# Node project: the model creates package.json / tailwind.config.js /
# postcss.config.js, and the page then renders unstyled because nothing here
# runs a build. The prose rule (prompts.STATIC_SITE_RULES) alone did not stop
# it, so the apply path strips these creations deterministically -- unless
# the workspace already had a package.json before the task, or the task
# explicitly asks for npm/Node/Tailwind tooling.
BUILD_TOOL_BASENAMES = frozenset({
    "package.json",
    "tailwind.config.js", "tailwind.config.cjs", "tailwind.config.mjs",
    "tailwind.config.ts",
    "postcss.config.js", "postcss.config.cjs", "postcss.config.mjs",
    "postcss.config.ts",
})


def unrequested_build_creations(preexisting, task: str, rels) -> list[str]:
    """The subset of `rels` that are build-tool files this task may not
    CREATE: the workspace had no package.json before the turn (any depth)
    and the task text does not ask for npm/Node/Tailwind tooling. Edits to
    pre-existing files are never flagged -- only fresh creations. Returns
    the offending paths in their original spelling, deduplicated."""
    from .. import prompts
    if prompts.wants_build_tools(task):
        return []
    keys = {fileio.path_key(str(f)) for f in (preexisting or ())}
    if any(k.rsplit("/", 1)[-1] == "package.json" for k in keys):
        return []
    out: list[str] = []
    for rel in rels:
        key = fileio.path_key(str(rel))
        if key in keys:
            continue              # existed before the task: an edit, not a hijack
        if key.rsplit("/", 1)[-1] in BUILD_TOOL_BASENAMES:
            out.append(str(rel))
    return list(dict.fromkeys(out))
