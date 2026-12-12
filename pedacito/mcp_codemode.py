"""Opt-in sandboxed Python MCP Codemode (`mcp_code` gather action).

A restricted, AST-whitelisted, step-bounded tree-walking interpreter that lets a
model chain and filter several MCP tool calls in a single turn -- without ever
reaching Python's `exec`, `eval` or `compile`, and without exposing filesystem,
network, subprocess, imports or arbitrary attribute traversal.

Design contract (defense-in-depth, smallest possible surface):

* **AST whitelist only.** `validate_snippet` parses the snippet and rejects any
  node type outside a tiny whitelist (`Import`/`ImportFrom`, `ClassDef`,
  `Try`/`Raise`/`With`, `Delete`, `Global`/`Nonlocal`, every `async`/`yield`/
  `await` form, lambdas, walrus, `match`, starred unpacking, decorators, `@`,
  and `**` dict unpacking are all refused), plus any `Attribute` whose name
  starts with `_` (kills `__class__`/`__bases__`/`__subclasses__` gadgets),
  any `Name` starting with `__`, and calls to the classic escape hatch builtins
  (`eval`, `exec`, `compile`, `open`, `__import__`, `getattr`, `setattr`,
  `delattr`, `vars`, `globals`, `locals`, `dir`, `type`, `breakpoint`, `input`,
  `memoryview`, `object`, `super`).

* **Zero execution primitives.** The interpreter walks the AST directly; there
  is no code path that calls `exec`/`eval`/`compile`. Attribute access is only
  ever resolved through explicit per-type method allowlists (`str`, `list`,
  `dict`, `set`, `tuple`) and the two `mcp` methods -- never `getattr`.

* **Bounded budget.** `MAX_CODE_BYTES` (8192) on the source, a shared
  `MAX_LOOP_ITERS` (200) counter decremented by every loop iteration,
  comprehension element and `key=` invocation, `MAX_CALL_DEPTH` (4) on
  user-function recursion, a per-snippet `mcp.call` cap (from
  `cfg.mcp_codemode_max_calls`, 1..32), a `MAX_SEARCH_CALLS` (16) cap on
  `mcp.search`, a wall-clock `time.monotonic()` deadline (from
  `cfg.mcp_codemode_timeout`, 1..60) checked in loops, before every tool call,
  before materializing builtins, and inside a memoized serialization walker.
  Hard size guards reject huge exponentiation, shift, sequence repeat,
  string-width padding, `%`-formatting, and exponential DAG serialization.

* **MCP boundary.** Every `mcp.call(...)` inside a snippet routes through
  `call_fn`, which by default applies the same `PolicyEngine` +
  `SessionPermissionBroker` + `taint.mark_from_text()` + `safety.redact()` +
  `mcp.call_mcp_tool()` path as the `mcp_call` action (including the
  `enable_mcp` / configured-server check and the `taint:quarantined`
  fail-closed rule). The tools layer wires `call_fn` to the real
  `tool_mcp_call` for full parity, threading a per-call timeout that never
  outlives the snippet deadline.

* **Zero prompt-bloat when off.** This module is imported lazily (inside
  `tool_mcp_code`); `mcp_codemode = false` (the default) never imports it and
  never adds `mcp_code` to the gather schema or prompt.

Pure Python 3.11+ stdlib only. No Node, no cloud, no optional extras.
"""

from __future__ import annotations

import ast
import json
import operator
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_CODE_BYTES = 8_192
MAX_LOOP_ITERS = 200
MAX_CALL_DEPTH = 4
MAX_OUTPUT_CHARS = 16_000
MAX_SEARCH_CALLS = 16

# Hard size guards (defense-in-depth under the budget counters).
_MAX_INT_BITS = 100_000          # ints above ~30 KB are refused (backstop)
_MAX_SEQ_LEN = 250_000           # strings/lists/tuples/sets/dicts above this
_MAX_STR_LEN = _MAX_SEQ_LEN      # string-width / join / replace result cap
_MAX_POW_EXPONENT = 1_000        # float-exponent backstop
_MAX_POW_BITS = 4_096            # `2 ** 10000`-style integer exponentiation
_MAX_SHIFT_BITS = 1_024          # shift-amount cap
_MAX_SHIFT_RESULT_BITS = 4_096   # `a.bit_length() + b` for `<<`
_MAX_FORMAT_WIDTH = 1_000        # format-spec width/precision cap
_MAX_GRAPH_NODES = 5_000         # distinct containers in a serialized value
_MAX_GRAPH_DEPTH = 400           # nesting depth of a serialized value

_DIGIT_RUN_RE = re.compile(r"\d+")


class CodemodeSecurityError(ValueError):
    """Raised when a snippet violates AST, dunder, import, or budget rules."""


@dataclass(frozen=True)
class CodemodeResult:
    ok: bool
    output: str
    calls_made: int
    servers_touched: tuple[str, ...]
    error: str = ""
    elapsed_s: float = 0.0


# ---------------------------------------------------------------------------
# Forbidden / allowed surfaces
# ---------------------------------------------------------------------------

_FORBIDDEN_BUILTINS = frozenset({
    "eval", "exec", "compile", "open", "__import__", "getattr", "setattr",
    "delattr", "vars", "globals", "locals", "dir", "type", "breakpoint",
    "input", "memoryview", "object", "super",
})

# Names the interpreter owns: injecting an extra global that shadows one of
# these would break the sandbox's safety-critical `mcp` object, its bounded
# builtins, or the `result`/`print` output contract.
_RESERVED_GLOBALS = frozenset({
    "mcp", "json_loads", "json_dumps", "print", "result",
})

# Explicit per-type method allowlists. No `.format` / `.format_map` (attribute
# traversal gadgets), no `encode`/`decode`, nothing that touches the OS.
_STR_METHODS = frozenset({
    "lower", "upper", "strip", "lstrip", "rstrip", "split", "rsplit",
    "splitlines", "replace", "startswith", "endswith", "find", "rfind",
    "index", "rindex", "count", "join", "title", "capitalize", "swapcase",
    "casefold", "zfill", "center", "ljust", "rjust", "isalpha", "isdigit",
    "isalnum", "isspace", "islower", "isupper", "istitle", "isnumeric",
    "isdecimal", "isidentifier", "removeprefix", "removesuffix",
})
_LIST_METHODS = frozenset({
    "append", "extend", "insert", "remove", "pop", "clear", "index", "count",
    "sort", "reverse", "copy",
})
_DICT_METHODS = frozenset({
    "get", "keys", "values", "items", "pop", "setdefault", "update", "clear",
    "copy",
})
_SET_METHODS = frozenset({
    "add", "remove", "discard", "pop", "clear", "copy", "union", "intersection",
    "difference", "symmetric_difference", "issubset", "issuperset",
    "isdisjoint", "update", "intersection_update", "difference_update",
})
_TUPLE_METHODS = frozenset({"count", "index"})

_METHOD_ALLOWLIST = (
    (str, _STR_METHODS),
    (list, _LIST_METHODS),
    (dict, _DICT_METHODS),
    (set, _SET_METHODS),
    (tuple, _TUPLE_METHODS),
)

# Mutating container methods (may never be used as a `sorted`/`min`/`max` key).
_MUTATING_METHODS = frozenset({
    "append", "extend", "insert", "remove", "pop", "clear", "sort", "reverse",
    "update", "add", "discard", "setdefault",
    "intersection_update", "difference_update", "symmetric_difference_update",
})
# Methods that can GROW their receiver (re-checked for size after the call).
_GROWING_METHODS = frozenset({
    "append", "extend", "insert", "update", "add", "setdefault",
    "intersection_update", "difference_update", "symmetric_difference_update",
})

# Every attribute a snippet may touch: the `mcp` methods plus the union of the
# container method allowlists. Anything else (`.format`, `.format_map`,
# `.encode`, `.mro`, `.subclasses`, ...) is a traversal gadget and is refused
# statically, before the interpreter ever runs.
_ALLOWED_METHOD_NAMES = {"search", "call"}
for _typ, _methods in _METHOD_ALLOWLIST:
    _ALLOWED_METHOD_NAMES |= _methods

# Operator / marker nodes `ast.iter_child_nodes` will yield for our subset.
_ALLOWED_NODES = frozenset({
    ast.Module, ast.Expr, ast.Assign, ast.AugAssign, ast.AnnAssign,
    ast.If, ast.For, ast.While, ast.Break, ast.Continue,
    ast.FunctionDef, ast.Return, ast.Pass,
    ast.Constant, ast.Name, ast.List, ast.Tuple, ast.Dict, ast.Set,
    ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
    ast.comprehension, ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare,
    ast.Subscript, ast.Slice, ast.JoinedStr, ast.FormattedValue,
    ast.Call, ast.Attribute, ast.IfExp,
    ast.Load, ast.Store, ast.keyword, ast.arg, ast.arguments,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
    ast.LShift, ast.RShift, ast.BitOr, ast.BitXor, ast.BitAnd,
    ast.UAdd, ast.USub, ast.Not, ast.Invert,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.Is, ast.IsNot, ast.In, ast.NotIn, ast.And, ast.Or,
})


def _stringify(value: Any) -> str:
    """Best-effort str() for already-bounded scalars (server/tool names)."""
    try:
        return str(value)
    except Exception:
        return repr(value)


def _safe_json_loads(text: Any) -> Any:
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    if not isinstance(text, str):
        raise TypeError("json_loads expects a string")
    return json.loads(text)


def _clean_error(text: Any) -> str:
    """Redact and truncate an error string so a snippet's secrets can never
    leak through a reflected exception message."""
    from . import safety
    return safety.scrub(str(text or ""))[:500]


# ---------------------------------------------------------------------------
# AST validation
# ---------------------------------------------------------------------------

def _valid_target(node: ast.AST) -> bool:
    """A legal assignment/for/comprehension target (no Attribute/Starred)."""
    if isinstance(node, ast.Name):
        return True
    if isinstance(node, (ast.Tuple, ast.List)):
        return all(_valid_target(e) for e in node.elts)
    if isinstance(node, ast.Subscript):
        return True
    return False


def _validate_node(root: ast.AST) -> None:
    """Iteratively walk the AST and reject anything outside the whitelist."""
    stack: list[ast.AST] = [root]
    while stack:
        node = stack.pop()
        typ = type(node)
        if typ not in _ALLOWED_NODES:
            raise CodemodeSecurityError(f"forbidden construct: {typ.__name__}")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_") \
                    or node.attr not in _ALLOWED_METHOD_NAMES:
                raise CodemodeSecurityError(
                    f"forbidden attribute access `.{node.attr}`")
        if isinstance(node, ast.Name):
            if node.id.startswith("__") or node.id in _FORBIDDEN_BUILTINS:
                raise CodemodeSecurityError(f"name `{node.id}` is forbidden")
        if isinstance(node, ast.Call):
            for a in node.args:
                if isinstance(a, ast.Starred):
                    raise CodemodeSecurityError("*args unpacking is forbidden")
            for kw in node.keywords:
                if kw.arg is None:
                    raise CodemodeSecurityError("**kwargs unpacking is forbidden")
        if isinstance(node, ast.Dict):
            for k in node.keys:
                if k is None:
                    raise CodemodeSecurityError(
                        "dict `**` unpacking is forbidden")
        if isinstance(node, ast.FunctionDef):
            a = node.args
            if node.decorator_list:
                raise CodemodeSecurityError("function decorators are forbidden")
            if a.posonlyargs or a.kwonlyargs:
                raise CodemodeSecurityError(
                    "positional-only / keyword-only args are forbidden")
            if a.vararg is not None or a.kwarg is not None:
                raise CodemodeSecurityError("*args / **kwargs are forbidden")
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = ([node.target]
                       if isinstance(node, (ast.AugAssign, ast.AnnAssign))
                       else list(node.targets))
            for t in targets:
                if not _valid_target(t):
                    raise CodemodeSecurityError(
                        f"unsupported assignment target {type(t).__name__}")
        if isinstance(node, (ast.For, ast.comprehension)):
            if not _valid_target(node.target):
                raise CodemodeSecurityError(
                    "unsupported loop target "
                    f"{type(node.target).__name__}")
        if isinstance(node, ast.comprehension) and node.is_async:
            raise CodemodeSecurityError("async comprehensions are forbidden")
        stack.extend(ast.iter_child_nodes(node))


def _validate_extra_globals(extra: dict[str, Any] | None) -> dict[str, Any]:
    """Validate an optional ``extra_globals`` map of read-only callables.

    Extra globals are an extension point for *read-only* callables (RLM's
    ``sub_query`` / ``map_chunks`` / ``chunk_text``): each name must be a plain
    identifier, non-dunder, not a forbidden builtin, not a reserved sandbox
    name, and each value must be callable. Nothing here weakens the AST
    allowlist, import/dunder/attribute guards, loop budget, timeout or output
    cap -- it only adds names to the interpreter's environment.
    """
    if not extra:
        return {}
    if not isinstance(extra, dict):
        raise CodemodeSecurityError("extra_globals must be a dict")
    out: dict[str, Any] = {}
    for name, value in extra.items():
        if not isinstance(name, str) or not name.isidentifier():
            raise CodemodeSecurityError(f"invalid extra global name {name!r}")
        if name.startswith("__") or name in _FORBIDDEN_BUILTINS:
            raise CodemodeSecurityError(f"forbidden extra global name `{name}`")
        if name in _RESERVED_GLOBALS:
            raise CodemodeSecurityError(
                f"extra global `{name}` shadows a reserved sandbox name")
        if not callable(value):
            raise CodemodeSecurityError(
                f"extra global `{name}` must be callable")
        out[name] = value
    return out


def validate_snippet(code: str) -> ast.Module:
    """Parse and validate `code` against the whitelist, returning the AST.

    Raises :class:`CodemodeSecurityError` for any forbidden construct, dunder
    access, import, oversized source, or syntax error. Never calls `exec`,
    `eval` or `compile` for execution -- `ast.parse` only builds a tree.
    """
    if not isinstance(code, str):
        raise CodemodeSecurityError("a codemode snippet must be a string")
    if len(code.encode("utf-8")) > MAX_CODE_BYTES:
        raise CodemodeSecurityError(
            f"snippet exceeds the {MAX_CODE_BYTES}-byte limit")
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        raise CodemodeSecurityError(f"invalid syntax: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        raise CodemodeSecurityError(f"invalid source: {exc}") from exc
    try:
        _validate_node(tree)
    except RecursionError as exc:
        raise CodemodeSecurityError("snippet is too deeply nested") from exc
    return tree


# ---------------------------------------------------------------------------
# Interpreter
# ---------------------------------------------------------------------------

class _ReturnSignal(Exception):
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value


class _BreakSignal(Exception):
    pass


class _ContinueSignal(Exception):
    pass


class _UserFunction:
    """A snippet-defined function: its AST plus the env it closed over."""

    __slots__ = ("node", "closure", "name")

    def __init__(self, node, closure, name):
        self.node = node
        self.closure = closure
        self.name = name


class _BoundMethod:
    """An allowlisted method bound to a concrete container (or `mcp`)."""

    __slots__ = ("obj", "name", "interp")

    def __init__(self, obj, name, interp):
        self.obj = obj
        self.name = name
        self.interp = interp

    def __call__(self, *args, **kwargs):
        if isinstance(self.obj, _MCP):
            return self.obj._dispatch(self.name, args, kwargs)
        return self.interp._call_method(self.obj, self.name, args, kwargs)


_BINOPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow, ast.LShift: operator.lshift,
    ast.RShift: operator.rshift, ast.BitOr: operator.or_,
    ast.BitXor: operator.xor, ast.BitAnd: operator.and_,
}
_UNOPS = {
    ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Not: operator.not_,
    ast.Invert: operator.invert,
}
_CMPOPS = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
    ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
    ast.Is: operator.is_, ast.IsNot: operator.is_not,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
}


class _MCP:
    """The `mcp` object: `.search(query, limit=4)` and `.call(server, tool,
    args=None)`. Every call funnels through the interpreter's gated call_fn."""

    def __init__(self, interp):
        self._interp = interp

    def _dispatch(self, name, args, kwargs):
        interp = self._interp
        if name == "search":
            interp._check_deadline()
            if interp.search_calls >= MAX_SEARCH_CALLS:
                raise CodemodeSecurityError(
                    f"mcp.search exceeded the {MAX_SEARCH_CALLS}-call cap")
            interp.search_calls += 1
            query = args[0] if len(args) >= 1 else kwargs.get("query", "")
            limit = args[1] if len(args) >= 2 else kwargs.get("limit", 4)
            try:
                limit = int(limit)
            except (TypeError, ValueError):
                limit = 4
            limit = max(1, min(32, limit))
            return interp.search_fn(interp.cfg, interp._str(query), limit)
        if name == "call":
            if len(args) >= 2:
                server, tool, call_args = (args[0], args[1],
                                           args[2] if len(args) > 2 else None)
            else:
                server = kwargs.get("server", "")
                tool = kwargs.get("tool", "")
                call_args = kwargs.get("args")
            return interp._mcp_call(interp._str(server), interp._str(tool),
                                    call_args)
        raise CodemodeSecurityError(f"unknown mcp method `{name}`")


class _Interp:
    def __init__(self, cfg, root, max_calls, timeout_s, call_fn, search_fn,
                 extra_globals=None):
        self.cfg = cfg
        self.root = root
        self.max_calls = max_calls
        self.timeout_s = timeout_s
        self.deadline = time.monotonic() + timeout_s
        self.call_fn = call_fn
        self.search_fn = search_fn
        self.calls_made = 0
        self.search_calls = 0
        self.servers_touched: set[str] = set()
        self.loop_iters = MAX_LOOP_ITERS
        self.call_depth = 0
        self._out = ""
        self.printed = False
        self._builtins = {
            "len": len, "int": int, "float": float, "bool": bool,
            "isinstance": isinstance, "round": round, "abs": abs,
            "str": self._builtin_str,
            "list": self._builtin_materialize(list),
            "tuple": self._builtin_materialize(tuple),
            "set": self._builtin_materialize(set),
            "dict": self._builtin_materialize(dict),
            "enumerate": self._builtin_materialize(enumerate),
            "zip": self._builtin_materialize(zip),
            "sum": self._builtin_materialize(sum),
            "any": self._builtin_materialize(any),
            "all": self._builtin_materialize(all),
            "sorted": self._builtin_sorting(sorted),
            "min": self._builtin_sorting(min),
            "max": self._builtin_sorting(max),
            "range": self._builtin_range,
        }
        self.env: dict[str, Any] = {
            "mcp": _MCP(self),
            "json_loads": _safe_json_loads,
            "json_dumps": self._json_dumps,
            "print": self._capture_print,
        }
        if extra_globals:
            self.env.update(extra_globals)

    # -- budget / safety guards ------------------------------------------------

    def _check_deadline(self):
        if time.monotonic() > self.deadline:
            raise CodemodeSecurityError(
                f"codemode exceeded its {self.timeout_s:g}s time budget")

    def _loop_iter(self):
        self.loop_iters -= 1
        if self.loop_iters < 0:
            raise CodemodeSecurityError(
                f"loop budget exceeded ({MAX_LOOP_ITERS} iterations)")
        self._check_deadline()

    @staticmethod
    def _check_size(value):
        if isinstance(value, int):
            if value.bit_length() > _MAX_INT_BITS:
                raise CodemodeSecurityError("integer result too large")
        elif isinstance(value, range):
            if len(value) > _MAX_SEQ_LEN:
                raise CodemodeSecurityError("range too large")
        elif isinstance(value, (str, bytes, list, tuple, set, dict)):
            if len(value) > _MAX_SEQ_LEN:
                raise CodemodeSecurityError(
                    f"{type(value).__name__} result too large")
        return value

    def _check_iterable(self, value):
        """Reject oversized lazy iterables before a C builtin consumes them."""
        if isinstance(value, range) and len(value) > _MAX_SEQ_LEN:
            raise CodemodeSecurityError("range too large")
        return value

    def _graph_budget(self, value):
        """Reject values whose str()/repr()/json.dumps()/== would explode.

        A memoized expanded-cost estimate (by object identity) catches
        shared-subtree DAGs like 25x `x = [x, x]` (which serialise to 2^25
        leaves) and deeply nested / over-wide containers, before the real
        serialization is attempted. Cycles contribute nothing, matching
        repr()'s `[...]`."""
        if not isinstance(value, (list, tuple, set, frozenset, dict)):
            return
        memo: dict[int, int] = {}

        def cost(obj, depth):
            if depth > _MAX_GRAPH_DEPTH:
                raise CodemodeSecurityError("value graph too deeply nested")
            if isinstance(obj, str):
                return len(obj) + 2
            if isinstance(obj, (bytes, bytearray)):
                return len(obj) * 4 + 2
            if obj is None or isinstance(obj, bool):
                return 4
            if isinstance(obj, (int, float)):
                return 22
            if isinstance(obj, (list, tuple, set, frozenset)):
                oid = id(obj)
                if oid in memo:
                    return memo[oid]
                memo[oid] = 0
                if len(memo) > _MAX_GRAPH_NODES:
                    raise CodemodeSecurityError(
                        "value graph has too many containers")
                total = 2
                for e in obj:
                    total += cost(e, depth + 1) + 2
                    if total > _MAX_SEQ_LEN:
                        break
                memo[oid] = total
                return total
            if isinstance(obj, dict):
                oid = id(obj)
                if oid in memo:
                    return memo[oid]
                memo[oid] = 0
                if len(memo) > _MAX_GRAPH_NODES:
                    raise CodemodeSecurityError(
                        "value graph has too many containers")
                total = 2
                for k, v in obj.items():
                    total += cost(k, depth + 1) + cost(v, depth + 1) + 4
                    if total > _MAX_SEQ_LEN:
                        break
                memo[oid] = total
                return total
            return 16

        self._check_deadline()
        if cost(value, 0) > _MAX_SEQ_LEN:
            raise CodemodeSecurityError("value graph too large to render")

    # -- wrapped builtins ------------------------------------------------------

    def _builtin_str(self, *args):
        self._check_deadline()
        value = args[0] if args else ""
        self._graph_budget(value)
        try:
            return str(value)
        except Exception:
            return repr(value)

    def _builtin_materialize(self, fn):
        def wrapper(*args, **kwargs):
            self._check_deadline()
            for a in args:
                self._check_iterable(a)
            return self._check_size(fn(*args, **kwargs))
        return wrapper

    def _builtin_sorting(self, fn):
        def wrapper(*args, **kwargs):
            self._check_deadline()
            for a in args:
                self._check_iterable(a)
                self._graph_budget(a)
            key = kwargs.get("key")
            if key is not None:
                kwargs["key"] = self._wrap_key(key)
            return self._check_size(fn(*args, **kwargs))
        return wrapper

    def _builtin_range(self, *args):
        self._check_deadline()
        r = range(*args)
        if len(r) > _MAX_SEQ_LEN:
            raise CodemodeSecurityError("range too large")
        return r

    # -- output ----------------------------------------------------------------

    def _emit(self, text: str) -> None:
        self.printed = True
        space = MAX_OUTPUT_CHARS - len(self._out)
        if space <= 0:
            return
        self._out += text[:space]

    def _capture_print(self, *args, sep=" ", end="\n"):
        self._check_deadline()
        sep = self._str(sep)[:MAX_OUTPUT_CHARS]
        pieces = []
        total = 0
        for a in args:
            s = self._str(a)
            pieces.append(s)
            total += len(s) + len(sep)
            if total >= MAX_OUTPUT_CHARS:
                break
        line = sep.join(pieces)
        if total > MAX_OUTPUT_CHARS:
            line = line[:MAX_OUTPUT_CHARS]
        self._emit(line + _stringify(end))

    def _str(self, value):
        self._check_deadline()
        self._graph_budget(value)
        try:
            return str(value)
        except Exception:
            return repr(value)

    def _json_dumps(self, value):
        self._check_deadline()
        self._graph_budget(value)
        return json.dumps(value, ensure_ascii=True)

    def render_output(self) -> str:
        from . import safety
        out = self._out
        if not out.strip() and "result" in self.env:
            out = self._str(self.env["result"])
        text = safety.scrub(out or "")
        if len(text) > MAX_OUTPUT_CHARS:
            text = text[:MAX_OUTPUT_CHARS] + "\n[... codemode output truncated]"
        return text

    # -- MCP -------------------------------------------------------------------

    def _mcp_call(self, server, tool, call_args):
        if not server or not tool:
            raise CodemodeSecurityError(
                "mcp.call needs a server name and a tool name")
        if call_args is None:
            args: dict = {}
        elif isinstance(call_args, dict):
            args = call_args
        else:
            raise CodemodeSecurityError(
                "mcp.call args must be a dict (or omitted)")
        self._check_deadline()
        if self.calls_made >= self.max_calls:
            raise CodemodeSecurityError(
                f"mcp.call exceeded the {self.max_calls}-call cap")
        self.calls_made += 1
        self.servers_touched.add(server)
        # The per-call timeout is whatever remains of the snippet's budget, so
        # a slow MCP tool cannot outlive `mcp_codemode_timeout`.
        remaining = max(1.0, self.deadline - time.monotonic())
        return self.call_fn(server, tool, args, remaining)

    # -- expressions -----------------------------------------------------------

    def eval(self, node):
        if node is None:
            return None
        return self._check_size(self._eval(node))

    def _eval(self, node):
        t = type(node)
        if t is ast.Constant:
            return node.value
        if t is ast.Name:
            return self._resolve_name(node.id)
        if t is ast.List:
            return [self.eval(e) for e in node.elts]
        if t is ast.Tuple:
            return tuple(self.eval(e) for e in node.elts)
        if t is ast.Dict:
            return {self.eval(k): self.eval(v)
                    for k, v in zip(node.keys, node.values)}
        if t is ast.Set:
            return {self.eval(e) for e in node.elts}
        if t is ast.ListComp:
            return self._comprehension(node, "list")
        if t is ast.SetComp:
            return self._comprehension(node, "set")
        if t is ast.DictComp:
            return self._comprehension(node, "dict")
        if t is ast.GeneratorExp:
            return self._comprehension(node, "gen")
        if t is ast.BoolOp:
            return self._boolop(node)
        if t is ast.BinOp:
            a = self.eval(node.left)
            b = self.eval(node.right)
            return self._apply_binop(node.op, a, b)
        if t is ast.UnaryOp:
            return self._apply_unop(node.op, self.eval(node.operand))
        if t is ast.Compare:
            return self._compare(node)
        if t is ast.IfExp:
            return (self.eval(node.body) if self.eval(node.test)
                    else self.eval(node.orelse))
        if t is ast.Subscript:
            return self._subscript(node)
        if t is ast.JoinedStr:
            return self._joinedstr(node)
        if t is ast.Attribute:
            return self._attribute(node)
        if t is ast.Call:
            return self._call(node)
        raise CodemodeSecurityError(
            f"unsupported expression {type(node).__name__}")

    def _resolve_name(self, name):
        if name in self.env:
            return self.env[name]
        if name in _FORBIDDEN_BUILTINS:
            raise CodemodeSecurityError(f"name `{name}` is forbidden")
        fn = self._builtins.get(name)
        if fn is not None:
            return fn
        raise NameError(f"name `{name}` is not defined")

    def _apply_binop(self, op, a, b):
        if isinstance(op, ast.Pow):
            if isinstance(a, int) and isinstance(b, int):
                if b >= 0:
                    base_bits = a.bit_length() if a else 1
                    if base_bits * b > _MAX_POW_BITS:
                        raise CodemodeSecurityError("exponent result too large")
                # b < 0 -> float result, bounded
            elif isinstance(b, (int, float)) and abs(b) > _MAX_POW_EXPONENT:
                raise CodemodeSecurityError(f"exponent {b!r} is too large")
        elif isinstance(op, (ast.LShift, ast.RShift)):
            if isinstance(b, int):
                if b < 0 or b > _MAX_SHIFT_BITS:
                    raise CodemodeSecurityError(
                        f"shift amount {b} is too large")
                if isinstance(op, ast.LShift) and isinstance(a, int):
                    a_bits = a.bit_length() if a else 1
                    if a_bits + b > _MAX_SHIFT_RESULT_BITS:
                        raise CodemodeSecurityError("shift result too large")
        elif isinstance(op, ast.Mult):
            self._guard_mult(a, b)
        elif isinstance(op, ast.Mod):
            if isinstance(a, (str, bytes)):
                raise CodemodeSecurityError(
                    "`%`-style string formatting is not allowed; use f-strings")
        fn = _BINOPS.get(type(op))
        if fn is None:
            raise CodemodeSecurityError(
                f"unsupported operator {type(op).__name__}")
        return self._check_size(fn(a, b))

    def _guard_mult(self, a, b):
        if isinstance(a, (str, bytes, list, tuple)) and isinstance(b, int):
            if b > 0 and len(a) * b > _MAX_SEQ_LEN:
                raise CodemodeSecurityError("sequence repeat result too large")
        elif isinstance(b, (str, bytes, list, tuple)) and isinstance(a, int):
            if a > 0 and len(b) * a > _MAX_SEQ_LEN:
                raise CodemodeSecurityError("sequence repeat result too large")
        elif isinstance(a, int) and isinstance(b, int):
            if a.bit_length() + b.bit_length() > _MAX_INT_BITS:
                raise CodemodeSecurityError(
                    "integer multiplication result too large")

    def _apply_unop(self, op, a):
        fn = _UNOPS.get(type(op))
        if fn is None:
            raise CodemodeSecurityError(
                f"unsupported unary operator {type(op).__name__}")
        return fn(a)

    def _compare(self, node):
        left = self.eval(node.left)
        for op, comparator in zip(node.ops, node.comparators):
            right = self.eval(comparator)
            if not isinstance(op, (ast.Is, ast.IsNot)):
                self._graph_budget(left)
                self._graph_budget(right)
            fn = _CMPOPS.get(type(op))
            if fn is None:
                raise CodemodeSecurityError(
                    f"unsupported comparison {type(op).__name__}")
            if not fn(left, right):
                return False
            left = right
        return True

    def _boolop(self, node):
        if isinstance(node.op, ast.And):
            result = True
            for v in node.values:
                result = self.eval(v)
                if not result:
                    return result
            return result
        result = False
        for v in node.values:
            result = self.eval(v)
            if result:
                return result
        return result

    def _subscript(self, node):
        obj = self.eval(node.value)
        if isinstance(node.slice, ast.Slice):
            key = slice(self.eval(node.slice.lower),
                        self.eval(node.slice.upper),
                        self.eval(node.slice.step))
        else:
            key = self.eval(node.slice)
        return obj[key]

    def _joinedstr(self, node):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            elif isinstance(v, ast.FormattedValue):
                parts.append(self._formatted(v))
            else:
                raise CodemodeSecurityError("unsupported f-string element")
        return "".join(parts)

    def _formatted(self, v):
        val = self.eval(v.value)
        if v.conversion == 115:      # !s
            val = self._str(val)
        elif v.conversion == 114:    # !r
            self._graph_budget(val)
            val = repr(val)
        elif v.conversion == 97:     # !a
            self._graph_budget(val)
            val = ascii(val)
        if v.format_spec is not None:
            spec = self._str(self.eval(v.format_spec))
            if spec:
                self._validate_format_spec(spec)
                val = format(val, spec)
        return self._str(val)

    def _validate_format_spec(self, spec):
        if len(spec) > 100:
            raise CodemodeSecurityError("format spec too long")
        for run in _DIGIT_RUN_RE.findall(spec):
            if int(run) > _MAX_FORMAT_WIDTH:
                raise CodemodeSecurityError(
                    "format width/precision too large")

    def _attribute(self, node):
        value = self.eval(node.value)
        attr = node.attr
        if isinstance(value, _MCP):
            if attr in ("search", "call"):
                return _BoundMethod(value, attr, self)
            raise CodemodeSecurityError(f"forbidden attribute `mcp.{attr}`")
        for typ, methods in _METHOD_ALLOWLIST:
            if isinstance(value, typ):
                if attr in methods:
                    return _BoundMethod(value, attr, self)
                raise CodemodeSecurityError(
                    f"forbidden method `.{attr}` on {typ.__name__}")
        raise CodemodeSecurityError(
            f"forbidden attribute `.{attr}` on {type(value).__name__}")

    # -- calls ----------------------------------------------------------------

    def _call(self, node):
        fn = self._eval_callable(node.func)
        args = [self.eval(a) for a in node.args]
        kwargs = {kw.arg: self.eval(kw.value) for kw in node.keywords}
        return self._invoke(fn, args, kwargs)

    def _eval_callable(self, node):
        if isinstance(node, ast.Name):
            return self._resolve_name(node.id)
        if isinstance(node, ast.Attribute):
            return self._attribute(node)
        raise CodemodeSecurityError("attempt to call a non-callable expression")

    def _invoke(self, fn, args, kwargs):
        if isinstance(fn, _UserFunction):
            return self._call_user(fn, args, kwargs)
        return fn(*args, **kwargs)

    def _wrap_key(self, key):
        if isinstance(key, _BoundMethod):
            if isinstance(key.obj, _MCP):
                raise CodemodeSecurityError(
                    "mcp.* may not be used as a sort key")
            if key.name in _MUTATING_METHODS:
                raise CodemodeSecurityError(
                    f"mutating method `.{key.name}` may not be used as a "
                    "sort key")

        def guarded(item):
            self._check_deadline()
            self._loop_iter()
            return self._check_size(self._invoke(key, [item], {}))

        return guarded

    def _call_user(self, fn, args, kwargs):
        node = fn.node
        arg_specs = list(node.args.args)
        defaults = list(node.args.defaults)
        n_args = len(arg_specs)
        n_defaults = len(defaults)
        arg_names = {a.arg for a in arg_specs}
        for k in kwargs:
            if k not in arg_names:
                raise CodemodeSecurityError(
                    f"{fn.name}() got an unexpected argument `{k}`")
        if len(args) > n_args:
            raise CodemodeSecurityError(
                f"{fn.name}() takes at most {n_args} arguments, got {len(args)}")
        # Budget the call BEFORE evaluating any default expression: a default
        # can itself recurse (`def f(x=f()): ...`).
        if self.call_depth >= MAX_CALL_DEPTH:
            raise CodemodeSecurityError(
                f"recursion depth exceeded ({MAX_CALL_DEPTH})")
        self.call_depth += 1
        caller_env = self.env
        try:
            self._check_deadline()
            bound: dict[str, Any] = {}
            # 1. positional args, in order.
            for i, a in enumerate(arg_specs):
                if i < len(args):
                    bound[a.arg] = args[i]
            # 2. keyword args (reject duplicates).
            for k, v in kwargs.items():
                if k in bound:
                    raise CodemodeSecurityError(
                        f"{fn.name}() got multiple values for `{k}`")
                bound[k] = v
            # 3. fill remaining parameters from defaults (in the closure env).
            self.env = fn.closure
            try:
                for i, a in enumerate(arg_specs):
                    if a.arg in bound:
                        continue
                    di = n_defaults - n_args + i
                    if di < 0:
                        raise CodemodeSecurityError(
                            f"{fn.name}() missing required argument `{a.arg}`")
                    bound[a.arg] = self.eval(defaults[di])
            finally:
                self.env = caller_env
            child = dict(fn.closure)
            child.update(bound)
            self.env = child
            try:
                try:
                    for stmt in node.body:
                        self.exec_stmt(stmt)
                except _ReturnSignal as r:
                    return r.value
                return None
            finally:
                self.env = caller_env
        finally:
            self.call_depth -= 1

    # -- method calls ----------------------------------------------------------

    def _call_method(self, obj, name, args, kwargs):
        self._check_deadline()
        if name in ("zfill", "center", "ljust", "rjust") and args:
            self._check_width(args[0])
        elif name == "join" and args:
            args = (self._guard_join(obj, args[0]),) + args[1:]
        elif name == "replace" and len(args) >= 2 and isinstance(obj, str):
            self._guard_replace(obj, args)
        elif name in ("extend", "update") and args:
            args = (self._guard_extend(obj, args[0]),) + args[1:]
        elif name == "sort":
            self._graph_budget(obj)
            key = kwargs.get("key")
            if key is not None:
                kwargs["key"] = self._wrap_key(key)
        result = getattr(obj, name)(*args, **kwargs)
        if name in _GROWING_METHODS:
            self._check_size(obj)
        return self._check_size(result)

    def _check_width(self, width):
        if isinstance(width, int) and not isinstance(width, bool) \
                and (width < 0 or width > _MAX_STR_LEN):
            raise CodemodeSecurityError(f"string width {width} is too large")

    def _guard_join(self, sep, items):
        sep_len = len(sep) if isinstance(sep, str) else 0
        try:
            n = len(items)
        except TypeError:
            n = None
        if n is not None:
            total = sum(len(it) for it in items if isinstance(it, str))
            if isinstance(sep, str):
                total += sep_len * max(0, n - 1)
            if total > _MAX_STR_LEN:
                raise CodemodeSecurityError("join result too large")
            return items
        # WP-9009: an unsized iterable (zip/enumerate/generator) is materialized
        # and measured incrementally, so an oversized stream is refused BEFORE
        # `str.join` allocates the whole result in RAM.
        materialized: list = []
        total = 0
        count = 0
        for it in items:
            materialized.append(it)
            count += 1
            if count > _MAX_SEQ_LEN:
                raise CodemodeSecurityError("join result too large")
            if isinstance(it, str):
                total += len(it)
            if count > 1:
                total += sep_len
            if total > _MAX_STR_LEN:
                raise CodemodeSecurityError("join result too large")
        return materialized

    def _guard_replace(self, s, args):
        old, new = args[0], args[1]
        if not isinstance(old, str) or not isinstance(new, str):
            return
        count = args[2] if len(args) > 2 else -1
        if old == "":
            n = len(s) + 1
        else:
            n = s.count(old)
        if isinstance(count, int) and count >= 0:
            # A negative count (e.g. -2) replaces ALL occurrences, like -1.
            n = min(n, count)
        delta = max(0, len(new) - len(old))
        if len(s) + n * delta > _MAX_STR_LEN:
            raise CodemodeSecurityError("replace result too large")

    def _guard_extend(self, obj, rhs):
        try:
            n = len(rhs)
        except TypeError:
            n = None
        if n is not None:
            if len(obj) + n > _MAX_SEQ_LEN:
                raise CodemodeSecurityError("container would grow too large")
            return rhs
        # WP-9009: an unsized iterable is materialized and counted incrementally
        # so an oversized stream is refused BEFORE `list.extend`/`dict.update`
        # allocates it all; the materialized list is what the method then sees.
        materialized: list = []
        base = len(obj)
        for it in rhs:
            materialized.append(it)
            if base + len(materialized) > _MAX_SEQ_LEN:
                raise CodemodeSecurityError("container would grow too large")
        return materialized

    # -- comprehension ---------------------------------------------------------

    def _eval_in(self, env, node):
        saved = self.env
        self.env = env
        try:
            return self.eval(node)
        finally:
            self.env = saved

    def _comprehension(self, node, kind):
        out: list[Any] = []

        def rec(gens, env):
            if not gens:
                if kind == "dict":
                    out.append((self._eval_in(env, node.key),
                                self._eval_in(env, node.value)))
                else:
                    out.append(self._eval_in(env, node.elt))
                return
            gen = gens[0]
            iter_val = self._eval_in(env, gen.iter)
            for item in iter(iter_val):
                self._loop_iter()
                child = dict(env)
                saved = self.env
                self.env = child
                try:
                    self._assign(gen.target, item)
                finally:
                    self.env = saved
                if all(self._eval_in(child, cond) for cond in gen.ifs):
                    rec(gens[1:], child)

        rec(node.generators, self.env)
        if kind == "list":
            return out
        if kind == "set":
            return set(out)
        if kind == "dict":
            return dict(out)
        return list(out)          # generator expression, materialized + bounded

    # -- statements ------------------------------------------------------------

    def run_module(self, module):
        for stmt in module.body:
            self.exec_stmt(stmt)

    def _run_block(self, stmts):
        for stmt in stmts:
            self.exec_stmt(stmt)

    def exec_stmt(self, node):
        self._check_deadline()
        t = type(node)
        if t is ast.Expr:
            self.eval(node.value)
        elif t is ast.Assign:
            value = self.eval(node.value)
            for target in node.targets:
                self._assign(target, value)
        elif t is ast.AnnAssign:
            value = self.eval(node.value) if node.value is not None else None
            self._assign(node.target, value)
        elif t is ast.AugAssign:
            current = self.eval(node.target)
            value = self.eval(node.value)
            result = self._apply_binop(node.op, current, value)
            self._check_size(result)
            self._assign(node.target, result)
        elif t is ast.If:
            self._run_block(node.body if self.eval(node.test) else node.orelse)
        elif t is ast.For:
            for item in iter(self.eval(node.iter)):
                self._loop_iter()
                self._assign(node.target, item)
                try:
                    self._run_block(node.body)
                except _BreakSignal:
                    break
                except _ContinueSignal:
                    continue
            else:
                self._run_block(node.orelse)
        elif t is ast.While:
            while self.eval(node.test):
                self._loop_iter()
                try:
                    self._run_block(node.body)
                except _BreakSignal:
                    break
                except _ContinueSignal:
                    continue
            else:
                self._run_block(node.orelse)
        elif t is ast.Break:
            raise _BreakSignal()
        elif t is ast.Continue:
            raise _ContinueSignal()
        elif t is ast.Return:
            raise _ReturnSignal(self.eval(node.value) if node.value is not None
                                else None)
        elif t is ast.FunctionDef:
            # Close over the LIVE env (by reference), so recursion and later
            # module-level bindings are visible; `_call_user` copies it fresh
            # per call.
            self.env[node.name] = _UserFunction(node, self.env, node.name)
        elif t is ast.Pass:
            pass
        else:
            raise CodemodeSecurityError(
                f"unsupported statement {type(node).__name__}")

    def _assign(self, target, value):
        t = type(target)
        if t is ast.Name:
            self.env[target.id] = value
        elif t in (ast.Tuple, ast.List):
            it = iter(value)
            for e in target.elts:
                self._assign(e, next(it))
        elif t is ast.Subscript:
            obj = self.eval(target.value)
            if isinstance(target.slice, ast.Slice):
                key = slice(self.eval(target.slice.lower),
                            self.eval(target.slice.upper),
                            self.eval(target.slice.step))
                if isinstance(obj, list) and isinstance(
                        value, (list, tuple, set)):
                    replaced = len(obj[key])
                    if len(obj) - replaced + len(value) > _MAX_SEQ_LEN:
                        raise CodemodeSecurityError(
                            "slice assignment would grow too large")
            else:
                key = self.eval(target.slice)
            obj[key] = value
            self._check_size(obj)
        else:
            raise CodemodeSecurityError(
                f"unsupported assignment target {type(target).__name__}")


# ---------------------------------------------------------------------------
# Default gated MCP call (policy + broker + taint + redact)
# ---------------------------------------------------------------------------

def _gated_call(cfg, root, server, tool, args, timeout):
    """The default `call_fn`: the same policy + permission-broker + taint +
    redaction + `mcp.call_mcp_tool` path the `mcp_call` action uses, including
    the `enable_mcp` / configured-server gate and the `taint:quarantined`
    fail-closed rule."""
    from . import mcp, policy, safety, security, taint
    sname = _stringify(server).strip()
    tname = _stringify(tool).strip()
    # MCP must be enabled and the server configured before anything runs.
    if not getattr(cfg, "enable_mcp", True):
        return "ERROR: MCP is disabled (config enable_mcp = false)."
    servers = mcp.named_servers(cfg)
    if sname not in servers:
        return (f"ERROR: MCP server '{sname[:100]}' is not configured "
                "(check [mcp_servers.<name>]).")
    spec = servers[sname]
    # Policy gate (fail closed).
    try:
        decision = policy.enforce(cfg, "mcp", f"{sname}/{tname}", root=root)
    except Exception as exc:
        return f"ERROR: denied by policy: policy evaluation error: {exc}"
    if decision is not None and decision.decision == "deny":
        return (f"ERROR: denied by policy ({decision.matched_rule}): "
                f"{decision.reason}")
    if decision is not None and decision.decision == "ask" \
            and decision.matched_rule == "taint:quarantined":
        # A quarantined turn may not auto-approve a mutating capability.
        if security.permission_broker_active():
            allowed, msg = security.request_permission(
                category=security.CAT_MCP_TOOL,
                action_summary=f"Approve quarantined mcp: {sname}/{tname}",
                detail=decision.reason,
                risk_level="high",
                reason=decision.reason,
                key=f"taint:mcp:{sname}/{tname}")
            if not allowed:
                return msg or security.MCP_DENIED_MESSAGE
        else:
            return (f"ERROR: denied by policy ({decision.matched_rule}): "
                    f"{decision.reason} (headless: a quarantined turn needs "
                    "explicit human approval)")
    try:
        risk = mcp.tool_risk(sname, tname, cfg)
    except Exception:
        risk = ""
    high_risk = risk == "high"
    if not spec.get("trusted") or high_risk:
        allowed, msg = security.request_permission(
            category=security.CAT_MCP_TOOL,
            action_summary=(f"Run destructive MCP tool {sname}.{tname}"
                            if high_risk else f"Run MCP tool {sname}.{tname}"),
            detail=json.dumps({"server": sname, "tool": tname,
                               "arguments": args}, ensure_ascii=True)[:4000],
            risk_level="high" if high_risk else "medium",
            reason=(f"MCP tool '{sname}.{tname}' is annotated destructive or "
                    "open-world" if high_risk
                    else f"MCP server '{sname}' is not marked trusted"),
            key=f"{sname}.{tname}:high" if high_risk else f"{sname}.{tname}",
            setting_key="enable_mcp")
        if not allowed:
            return security.MCP_DENIED_MESSAGE
    result = mcp.call_mcp_tool(cfg, sname, tname, args,
                               timeout=float(timeout))
    if not spec.get("trusted") and not _stringify(result).startswith("ERROR"):
        try:
            taint.mark_from_text("mcp_call", f"{sname}.{tname}", result)
        except Exception:
            pass
    return safety.scrub(result)


def _default_call_fn(cfg, root):
    return lambda server, tool, args, timeout: _gated_call(
        cfg, root, server, tool, args, timeout)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def run_mcp_codemode(
    code: str,
    cfg,
    *,
    root: Path | None = None,
    max_calls: int | None = None,
    timeout_s: float | None = None,
    call_fn=None,
    search_fn=None,
    extra_globals: dict[str, Any] | None = None,
    rlm_ctx=None,
) -> CodemodeResult:
    """Validate and run one codemode snippet, returning a :class:`CodemodeResult`.

    The snippet is first AST-whitelisted by :func:`validate_snippet`, then
    interpreted step-by-step with bounded loops, recursion depth, tool calls
    and wall-clock time. ``call_fn`` (default: policy + broker + taint + redact
    gated ``mcp.call_mcp_tool``) receives ``(server, tool, args, timeout)``;
    ``search_fn`` (default: ``mcp.tool_search``) receives ``(cfg, query, limit)``.

    ``extra_globals`` (or the shorthand ``rlm_ctx``, which contributes its
    ``sub_query`` / ``map_chunks`` / ``chunk_text`` methods) adds read-only
    callables to the interpreter environment. Every name is validated by
    :func:`_validate_extra_globals`; nothing about the existing AST allowlist,
    import/dunder/attribute guards, loop budget, timeout or output cap is
    weakened when these are absent.
    """
    start = time.monotonic()
    try:
        tree = validate_snippet(code)
    except CodemodeSecurityError as exc:
        return CodemodeResult(ok=False, output="", calls_made=0,
                              servers_touched=(), error=_clean_error(exc),
                              elapsed_s=time.monotonic() - start)

    if max_calls is None:
        max_calls = int(getattr(cfg, "mcp_codemode_max_calls", 8) or 8)
    max_calls = max(1, min(32, int(max_calls)))
    if timeout_s is None:
        timeout_s = float(getattr(cfg, "mcp_codemode_timeout", 20) or 20)
    timeout_s = max(1.0, min(60.0, float(timeout_s)))
    if call_fn is None:
        call_fn = _default_call_fn(cfg, root)
    if search_fn is None:
        from . import mcp
        search_fn = mcp.tool_search

    merged: dict[str, Any] = dict(extra_globals) if extra_globals else {}
    if rlm_ctx is not None:
        for name in ("sub_query", "map_chunks", "chunk_text"):
            fn = getattr(rlm_ctx, name, None)
            if callable(fn):
                merged.setdefault(name, fn)
    validated_globals = _validate_extra_globals(merged)

    interp = _Interp(cfg, root, max_calls, timeout_s, call_fn, search_fn,
                     validated_globals)
    try:
        interp.run_module(tree)
    except CodemodeSecurityError as exc:
        return CodemodeResult(
            ok=False, output="", calls_made=interp.calls_made,
            servers_touched=tuple(sorted(interp.servers_touched)),
            error=_clean_error(exc), elapsed_s=time.monotonic() - start)
    except Exception as exc:  # runtime errors (NameError, TypeError, ...)
        return CodemodeResult(
            ok=False, output="", calls_made=interp.calls_made,
            servers_touched=tuple(sorted(interp.servers_touched)),
            error=_clean_error(f"{type(exc).__name__}: {exc}"),
            elapsed_s=time.monotonic() - start)

    return CodemodeResult(
        ok=True, output=interp.render_output(),
        calls_made=interp.calls_made,
        servers_touched=tuple(sorted(interp.servers_touched)),
        elapsed_s=time.monotonic() - start)
