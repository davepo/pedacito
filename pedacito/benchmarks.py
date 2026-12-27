"""Built-in model benchmarking suite: eight small projects that expose the
failure modes of small local models, plus an objective holdout grader.

A benchmark run creates a fresh directory, asks the selected profile to build
one of the mini-projects through the ordinary scaffolding loop, then verifies
the result twice:

* the model's own tests (``pytest -q``, or its generated verification script);
* a hidden, deterministic holdout rubric defined here.

The result is written to ``BENCHMARK_REPORT.md`` inside the generated project
and returned as a :class:`BenchmarkResult` for the GUI. Generated projects are
never deleted: the user can open, run and inspect them.

The holdout tests intentionally use only the public API promised in each task
prompt (plus the task's CLI), so they are fair to every implementation while
still catching the mistakes small models commonly make: right-associative
exponentiation, Unicode cell widths, expired-item eviction order,
``functools.wraps``, percentile maths, sliding time windows, and mismatched
DOM ids.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from . import action_log as action_log_mod
from .config import ConfigError


# --------------------------------------------------------------------------- #
# Holdout checks
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class RubricCheck:
    """One deterministic holdout check.

    ``body`` is the body of a pytest test function. The runner writes all
    check bodies into a temporary test file and maps pytest's per-test verdict
    back to ``description`` for the report.
    """

    id: str
    description: str
    body: str

    @property
    def test_name(self) -> str:
        return f"test_{self.id}"


@dataclass(frozen=True)
class Benchmark:
    id: str
    title: str
    category: str
    description: str
    what_it_tests: str
    task: str
    rubric: tuple[RubricCheck, ...]
    deliverables: tuple[str, ...]
    manual: str

    @property
    def checks(self) -> int:
        return len(self.rubric)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "category": self.category,
            "description": self.description,
            "what_it_tests": self.what_it_tests,
            "deliverables": list(self.deliverables),
            "checks": self.checks,
        }


@dataclass
class CheckResult:
    id: str
    description: str
    passed: bool
    detail: str = ""

    def to_dict(self) -> dict:
        return {"id": self.id, "description": self.description,
                "passed": self.passed, "detail": self.detail}


@dataclass
class SuiteResult:
    kind: str
    ok: bool
    passed: int
    total: int
    returncode: int
    output: str = ""
    ran: bool = True
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def failed(self) -> int:
        return max(0, self.total - self.passed)

    def to_dict(self, *, output_limit: int | None = None) -> dict:
        text = self.output
        if output_limit is not None and len(text) > output_limit:
            text = text[-output_limit:]
        return {"kind": self.kind, "ok": self.ok, "passed": self.passed,
                "failed": self.failed, "total": self.total,
                "returncode": self.returncode, "ran": self.ran,
                "output": text,
                "checks": [c.to_dict() for c in self.checks]}


# --------------------------------------------------------------------------- #
# Benchmark 1: calculator
# --------------------------------------------------------------------------- #

_RPN_TASK = r"""Build a Python command-line expression calculator in this project.

Deliverables:
- `calc.py` -- the calculator module and CLI entry point.
- `test_calc.py` -- pytest tests for the behaviours below.

Public API in calc.py:
- `evaluate(expression: str, variables: dict | None = None) -> int | float`
  parses and evaluates one infix expression. `variables` is a mutable dict;
  an assignment such as `x = 5` must store `x` in it and return the assigned
  value, and later expressions must see it. When `variables` is None, an
  assignment is still accepted and returns the value.
- Support +, -, *, /, **, parentheses, integer/float literals, unary plus and
  minus, and variables. `**` is right-associative, so `2 ** 3 ** 2` is 512.
  `-3 * -2` is 6. Division is true division (`7 / 2` is 3.5).
- Invalid syntax, unknown variables, and division by zero must raise a Python
  exception (ValueError/ZeroDivisionError or a subclass) with a clear message.

CLI:
- `python calc.py EXPR [EXPR ...]` evaluates the expressions left to right,
  sharing variables, and prints one result per line. Assignment prints the
  assigned value.
- `python calc.py --rpn EXPR [EXPR ...]` evaluates whitespace-separated RPN
  tokens (numbers and `+ - * / **`), one expression per argument.
- On any error print a clear message to stderr and exit with a non-zero code
  (2 is the suggested code). On success exit 0.

Use only the Python standard library (no third-party packages). Include a
`if __name__ == "__main__": main()` guard. Write real pytest tests that cover
operator precedence, unary minus, variables, RPN mode, and the error exit.
"""

_RPN_CHECKS = (
    RubricCheck(
        "infix_precedence", "Infix precedence: 2 + 3 * 4 == 14",
        r"""
calc = _module("calc")
assert _num(calc.evaluate("2 + 3 * 4")) == 14
"""),
    RubricCheck(
        "exponent_right_associative",
        "Right-associative exponentiation: 2 ** 3 ** 2 == 512",
        r"""
calc = _module("calc")
assert _num(calc.evaluate("2 ** 3 ** 2")) == 512
"""),
    RubricCheck(
        "unary_minus", "Unary minus on both operands: -3 * -2 == 6",
        r"""
calc = _module("calc")
assert _num(calc.evaluate("-3 * -2")) == 6
"""),
    RubricCheck(
        "parentheses", "Parentheses override precedence: (2 + 3) * 4 == 20",
        r"""
calc = _module("calc")
assert _num(calc.evaluate("(2 + 3) * 4")) == 20
"""),
    RubricCheck(
        "variables_persist",
        "Variable assignment persists in the supplied dict",
        r"""
calc = _module("calc")
variables = {}
assert _num(calc.evaluate("x = 5", variables)) == 5
assert _num(calc.evaluate("x * 2", variables)) == 10
"""),
    RubricCheck(
        "true_division", "True division: 7 / 2 == 3.5",
        r"""
calc = _module("calc")
assert _num(calc.evaluate("7 / 2")) == 3.5
"""),
    RubricCheck(
        "cli_infix", "CLI evaluates an infix expression and exits 0",
        r"""
proc = _run("calc.py", "2 + 3 * 4")
assert proc.returncode == 0, _failure(proc)
assert proc.stdout.strip() == "14", _failure(proc)
"""),
    RubricCheck(
        "cli_rpn", "CLI --rpn evaluates 2 3 + 4 * as 20",
        r"""
proc = _run("calc.py", "--rpn", "2 3 + 4 *")
assert proc.returncode == 0, _failure(proc)
assert proc.stdout.strip() == "20", _failure(proc)
"""),
    RubricCheck(
        "cli_variables_across_args",
        "CLI expressions share variables across arguments",
        r"""
proc = _run("calc.py", "x = 5", "x * 2")
assert proc.returncode == 0, _failure(proc)
lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
assert lines == ["5", "10"], _failure(proc)
"""),
    RubricCheck(
        "cli_division_by_zero",
        "CLI reports division by zero on stderr with a non-zero exit",
        r"""
proc = _run("calc.py", "1 / 0")
assert proc.returncode != 0, _failure(proc)
text = (proc.stderr + proc.stdout).lower()
assert "zero" in text or "division" in text, _failure(proc)
"""),
    RubricCheck(
        "cli_syntax_error",
        "CLI rejects malformed syntax with a non-zero exit",
        r"""
proc = _run("calc.py", "2 + * 3")
assert proc.returncode != 0, _failure(proc)
"""),
    RubricCheck(
        "own_tests_exist",
        "Model generated test_calc.py with pytest tests",
        r"""
text = (PROJECT / "test_calc.py").read_text(encoding="utf-8", errors="replace")
assert "def test_" in text
"""),
)


# --------------------------------------------------------------------------- #
# Benchmark 2: markdown / box table formatter
# --------------------------------------------------------------------------- #

_MDTABLE_TASK = r"""Build a Python Markdown and box-drawing table formatter in this project.

Deliverables:
- `mdtable.py` -- parser, formatter, and CLI.
- `test_mdtable.py` -- pytest tests.

Public API in mdtable.py:
- `parse_table(text: str) -> list[list[str]]`: parse a messy Markdown table or
  comma-separated (CSV) table. Strip outer pipes and surrounding whitespace,
  drop the Markdown separator row (`---`, `:---`, `:---:`, `---:`), and
  unescape `\|` inside cells. The first row is the header.
- `format_markdown(rows, aligns=None, max_width=0) -> str`: emit a standard
  Markdown table. `aligns` is a list of "left"/"center"/"right" per column
  (missing entries default to "left"). The separator row must use `:---`,
  `:---:`, and `---:` for those alignments. Pad every cell to the column's
  display width. Escape literal pipes in cell text as `\|`.
- `format_box(rows, aligns=None, max_width=0) -> str`: emit a Unicode
  box-drawing table using `┌ ┬ ┐`, `├ ┼ ┤`, `└ ┴ ┘`, `─`, and `│`.
- `max_width > 0` limits each cell's displayed width: truncate long cell text
  (the usual `…` ellipsis is fine) and still align the table.
- Display width must count East Asian wide characters (for example `漢字`) as
  2 columns and combining marks as 0, not `len()`.

CLI:
- `python mdtable.py --input FILE [--format markdown|box] [--align left,center,right] [--max-width N]`.
  `--input -` reads stdin. Print the formatted table to stdout and exit 0.
  Default format is markdown.

Use only the Python standard library. Include a `main()` guard. Write real
pytest tests covering Markdown parsing, CSV parsing, escaped pipes, alignment
markers, padding, and box output.
"""

_MDTABLE_CHECKS = (
    RubricCheck(
        "parse_markdown_basic", "Parses a normal Markdown table into rows",
        r"""
md = _module("mdtable")
rows = md.parse_table("| Name | Age |\n| --- | --- |\n| Ada | 36 |\n")
assert [[str(c).strip() for c in row] for row in rows] == [
    ["Name", "Age"], ["Ada", "36"]]
"""),
    RubricCheck(
        "parse_escaped_pipe", "Keeps an escaped pipe inside a Markdown cell",
        r"""
md = _module("mdtable")
rows = md.parse_table("| expr | note |\n| --- | --- |\n| a \\| b | ok |\n")
assert [[str(c).strip() for c in row] for row in rows] == [
    ["expr", "note"], ["a | b", "ok"]]
"""),
    RubricCheck(
        "parse_csv", "Parses comma-separated input",
        r"""
md = _module("mdtable")
rows = md.parse_table("name,score\nAda,10\nGrace,9\n")
assert [[str(c).strip() for c in row] for row in rows] == [
    ["name", "score"], ["Ada", "10"], ["Grace", "9"]]
"""),
    RubricCheck(
        "markdown_alignment_markers",
        "Writes :---, :---:, and ---: alignment markers",
        r"""
md = _module("mdtable")
out = md.format_markdown([["a", "b", "c"], ["1", "2", "3"]],
                         aligns=["left", "center", "right"])
assert ":---" in out and ":---:" in out and "---:" in out, out
"""),
    RubricCheck(
        "markdown_padding", "Pads all Markdown output lines to one display width",
        r"""
md = _module("mdtable")
out = md.format_markdown([["name", "score"], ["Ada", "10"], ["Grace Hopper", "9"]])
lines = [line.rstrip() for line in out.splitlines() if line.strip()]
lines = [line for line in lines if not set(line.strip()) <= set("|-: ")]
widths = {_display_width(line) for line in lines}
assert len(widths) == 1, out
"""),
    RubricCheck(
        "max_width_truncates", "Respects max_width for long cells",
        r"""
md = _module("mdtable")
out = md.format_markdown([["abcdefghij"], ["klmnopqrst"]], max_width=5)
assert "abcdefghij" not in out, out
cell = out.splitlines()[2].strip().strip("|").strip()
assert _display_width(cell) <= 5, out
"""),
    RubricCheck(
        "box_characters", "Emits Unicode box-drawing borders",
        r"""
md = _module("mdtable")
out = md.format_box([["a", "b"], ["1", "2"]])
for ch in "┌┬┐├┼┤└┴┘│─":
    assert ch in out, (ch, out)
"""),
    RubricCheck(
        "box_padding", "Pads all box-drawing lines to one display width",
        r"""
md = _module("mdtable")
out = md.format_box([["name", "score"], ["Ada", "10"]])
widths = {_display_width(line.rstrip()) for line in out.splitlines() if line.strip()}
assert len(widths) == 1, out
"""),
    RubricCheck(
        "unicode_display_width", "Uses display width for wide CJK characters",
        r"""
md = _module("mdtable")
out = md.format_markdown([["h"], ["漢字"]])
widths = {_display_width(line.rstrip()) for line in out.splitlines() if line.strip()}
assert len(widths) == 1, out
"""),
    RubricCheck(
        "cli_markdown", "CLI formats a Markdown file with alignment",
        r"""
p = tmp_path / "in.md"
p.write_text("| Name | Score |\n| --- | --- |\n| Ada | 10 |\n", encoding="utf-8")
proc = _run("mdtable.py", "--input", str(p), "--format", "markdown",
            "--align", "left,right")
assert proc.returncode == 0, _failure(proc)
assert "Ada" in proc.stdout and ":---" in proc.stdout and "---:" in proc.stdout, _failure(proc)
"""),
    RubricCheck(
        "cli_box", "CLI can emit a box-drawing table",
        r"""
p = tmp_path / "in.csv"
p.write_text("name,score\nAda,10\n", encoding="utf-8")
proc = _run("mdtable.py", "--input", str(p), "--format", "box")
assert proc.returncode == 0, _failure(proc)
assert "┌" in proc.stdout and "Ada" in proc.stdout, _failure(proc)
"""),
    RubricCheck(
        "own_tests_exist", "Model generated test_mdtable.py with pytest tests",
        r"""
text = (PROJECT / "test_mdtable.py").read_text(encoding="utf-8", errors="replace")
assert "def test_" in text
"""),
)


# --------------------------------------------------------------------------- #
# Benchmark 3: TTL + LRU cache
# --------------------------------------------------------------------------- #

_CACHE_TASK = r"""Build a two-file thread-safe TTL + LRU cache package in this project.

Deliverables:
- `cache.py` -- the cache implementation.
- `decorators.py` -- a memoization decorator that imports the cache.
- `test_cache.py` -- pytest tests.

Public API in cache.py:
- `class TTLCache`:
  - `TTLCache(maxsize=128, ttl=None, clock=None)`. `maxsize <= 0` means
    unlimited. `ttl` is seconds (None = never expires). `clock` is an
    injectable zero-argument callable returning seconds; default
    `time.monotonic`.
  - `set(key, value)` and `get(key, default=None)`. A successful `get`
    refreshes LRU recency; setting an existing key replaces its value and
    refreshes its TTL timestamp. `__getitem__`, `__setitem__`, `__contains__`,
    and `__len__` should also work.
  - O(1) average-time ordered LRU (an OrderedDict or dict + linked order is
    fine). When capacity is exceeded, evict the least-recently-used item.
  - Per-item TTL: an item is expired when `clock() - stored_at >= ttl`.
    Expired items are removed on access. Expired items MUST be evicted before
    live items when making room for a new key.
  - `stats` is a dict with integer keys `hits`, `misses`, `evictions`, and
    `expirations`, updated in place.
- In decorators.py:
  - `memoize(maxsize=128, ttl=None, clock=None)` returns a decorator. It must
    use `TTLCache`, preserve the wrapped function's metadata with
    `functools.wraps` (so `__name__`, `__doc__`, and `__wrapped__` work), and
    expose the cache as `wrapper.cache` (so `wrapper.cache.stats` is
    available).
  - Only hashable positional/keyword arguments are required.

Thread safety: concurrent `get`/`set` calls must not corrupt the structure or
raise. Use a `threading.RLock`. Use only the Python standard library. Include
real pytest tests with a fake clock for TTL and an eviction-order test.
"""

_CACHE_CHECKS = (
    RubricCheck(
        "basic_set_get", "TTLCache stores and returns a value",
        r"""
cache = _module("cache")
c = cache.TTLCache(maxsize=2, clock=lambda: 0)
c.set("a", 1)
assert c.get("a") == 1
assert c.get("missing") is None
"""),
    RubricCheck(
        "lru_eviction", "Evicts the least-recently-used key",
        r"""
cache = _module("cache")
c = cache.TTLCache(maxsize=2, clock=lambda: 0)
c.set("a", 1)
c.set("b", 2)
assert c.get("a") == 1          # a is now most recent
c.set("c", 3)
assert c.get("b") is None, "b should have been evicted"
assert c.get("a") == 1 and c.get("c") == 3
"""),
    RubricCheck(
        "ttl_expiry", "Expires an item at or after its TTL",
        r"""
cache = _module("cache")
now = [0.0]
c = cache.TTLCache(maxsize=4, ttl=10, clock=lambda: now[0])
c.set("a", 1)
now[0] = 10.0
assert c.get("a") is None
assert c.stats["expirations"] >= 1
"""),
    RubricCheck(
        "ttl_recency_refresh", "set() refreshes an existing key's value and TTL",
        r"""
cache = _module("cache")
now = [0.0]
c = cache.TTLCache(maxsize=4, ttl=10, clock=lambda: now[0])
c.set("a", 1)
now[0] = 6
c.set("a", 2)
now[0] = 12
assert c.get("a") == 2, "set should refresh the TTL timestamp"
"""),
    RubricCheck(
        "expired_before_capacity",
        "Removes expired items before evicting a live item",
        r"""
cache = _module("cache")
now = [0.0]
c = cache.TTLCache(maxsize=2, ttl=5, clock=lambda: now[0])
c.set("a", 1)
c.set("b", 2)
now[0] = 6
c.set("c", 3)                   # both a and b are expired
assert len(c) == 1
assert c.get("c") == 3
"""),
    RubricCheck(
        "update_existing_key", "Updating an existing key does not grow the cache",
        r"""
cache = _module("cache")
c = cache.TTLCache(maxsize=2, clock=lambda: 0)
c.set("a", 1)
c.set("a", 2)
assert len(c) == 1
assert c.get("a") == 2
"""),
    RubricCheck(
        "decorator_wraps_metadata",
        "memoize preserves __name__, __doc__, and __wrapped__",
        r"""
decorators = _module("decorators")
@decorators.memoize(maxsize=8)
def add(a, b):
    "add two numbers"
    return a + b
assert add.__name__ == "add"
assert add.__doc__ == "add two numbers"
assert getattr(add, "__wrapped__", None) is not None
"""),
    RubricCheck(
        "decorator_caches", "memoize computes each argument list once",
        r"""
decorators = _module("decorators")
calls = []
@decorators.memoize(maxsize=8)
def double(n):
    calls.append(n)
    return n * 2
assert double(3) == 6 and double(3) == 6
assert calls == [3]
assert double(4) == 8
assert calls == [3, 4]
"""),
    RubricCheck(
        "decorator_ttl", "memoize honours TTL with an injected clock",
        r"""
decorators = _module("decorators")
now = [0.0]
calls = []
@decorators.memoize(maxsize=8, ttl=5, clock=lambda: now[0])
def value():
    calls.append(1)
    return len(calls)
assert value() == 1
now[0] = 5
assert value() == 2
"""),
    RubricCheck(
        "stats_keys", "TTLCache.stats exposes hits, misses, evictions, expirations",
        r"""
cache = _module("cache")
c = cache.TTLCache(maxsize=1, clock=lambda: 0)
c.set("a", 1)
c.get("a")
c.get("nope")
c.set("b", 2)
for key in ("hits", "misses", "evictions", "expirations"):
    assert key in c.stats and isinstance(c.stats[key], int), c.stats
assert c.stats["hits"] >= 1 and c.stats["misses"] >= 1 and c.stats["evictions"] >= 1
"""),
    RubricCheck(
        "decorator_cache_attribute", "memoize wrapper exposes wrapper.cache",
        r"""
decorators = _module("decorators")
@decorators.memoize(maxsize=4)
def square(n):
    return n * n
assert hasattr(square, "cache")
square(2)
for key in ("hits", "misses", "evictions", "expirations"):
    assert key in square.cache.stats
"""),
    RubricCheck(
        "thread_safety", "Concurrent get/set calls do not raise or corrupt length",
        r"""
import threading
cache = _module("cache")
c = cache.TTLCache(maxsize=50, clock=lambda: 0)
errors = []
def worker(n):
    try:
        for i in range(100):
            c.set((n, i), i)
            c.get((n, i - 1))
    except Exception as exc:      # pragma: no cover - reported as a failure
        errors.append(exc)
threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
for t in threads:
    t.start()
for t in threads:
    t.join(10)
assert not errors, errors
assert len(c) <= 50
"""),
    RubricCheck(
        "own_tests_exist", "Model generated test_cache.py with pytest tests",
        r"""
text = (PROJECT / "test_cache.py").read_text(encoding="utf-8", errors="replace")
assert "def test_" in text
"""),
)


# --------------------------------------------------------------------------- #
# Benchmark 4: streaming log analyzer
# --------------------------------------------------------------------------- #

_LOG_TASK = r"""Build a Python streaming log parser and JSON report generator.

Deliverables:
- `logstat.py` -- parser, aggregation, and CLI.
- `test_logstat.py` -- pytest tests.

Input lines look like:

    [2024-01-01T12:00:00Z] INFO [api] ip=10.0.0.1 status=200 latency_ms=12.5
    [2024-01-01T12:00:05Z] ERROR [api] ip=10.0.0.2 status=503 latency_ms=40

Public API in logstat.py:
- `parse_line(line: str) -> dict | None`: return a dict with keys
  `timestamp` (a timezone-aware datetime in UTC), `level` (str), `service`
  (str), `ip` (str), `status` (int), and `latency_ms` (float). Return None for
  malformed lines.
- `percentile(values: list[float], p: float) -> float`: nearest-rank
  percentile on a sorted copy: index = ceil(p / 100 * n) - 1, clamped to
  the valid range. `percentile([10, 20, 30, 40], 50) == 20` and
  `percentile([10, 20, 30, 40], 95) == 40`.
- `analyze(lines: iterable[str]) -> dict`: return a JSON-ready report:
  ```
  {
    "total_lines": int, "parsed": int, "skipped": int,
    "services": {
      "<service>": {"count": int, "p50_ms": float, "p95_ms": float}
    },
    "error_spikes": [
      {"ip": str, "count": int, "start": ISO-8601 str, "end": ISO-8601 str}
    ]
  }
  ```
  Compute p50/p95 latency per service. Flag an error spike when the same IP
  produces MORE THAN THREE 5xx responses (status >= 500) within any rolling
  60-second window (end - start <= 60 seconds). Report each spike with the IP,
  count, and window start/end as ISO-8601 strings. Use a sliding window, not
  a fixed bucket.

CLI:
- `python logstat.py FILE` reads the file and prints `json.dumps(report,
  sort_keys=True)` to stdout, exit 0. `-` reads stdin. The JSON must be strict
  (no Python repr, no extra prose).

Use only the Python standard library. Include a `main()` guard. Write real
pytest tests covering parsing, percentiles on a small list, per-service
aggregation, and a 60-second spike window.
"""

_LOG_CHECKS = (
    RubricCheck(
        "parse_line", "parse_line extracts every field from a valid log line",
        r"""
logstat = _module("logstat")
row = logstat.parse_line(
    "[2024-01-01T12:00:00Z] INFO [api] ip=10.0.0.1 status=200 latency_ms=12.5")
assert row is not None, "valid line was rejected"
assert row["service"] == "api" and row["ip"] == "10.0.0.1"
assert int(row["status"]) == 200 and abs(float(row["latency_ms"]) - 12.5) < 1e-9
assert row["level"].upper() == "INFO"
assert row["timestamp"].year == 2024 and row["timestamp"].month == 1
"""),
    RubricCheck(
        "parse_line_rejects_malformed", "parse_line returns None for malformed input",
        r"""
logstat = _module("logstat")
assert logstat.parse_line("not a log line") is None
assert logstat.parse_line("") is None
"""),
    RubricCheck(
        "percentile_nearest_rank", "Nearest-rank percentile matches the definition",
        r"""
logstat = _module("logstat")
assert abs(logstat.percentile([10, 20, 30, 40], 50) - 20) < 1e-9
assert abs(logstat.percentile([10, 20, 30, 40], 95) - 40) < 1e-9
"""),
    RubricCheck(
        "per_service_aggregation", "analyze groups counts and p50/p95 by service",
        r"""
logstat = _module("logstat")
lines = [
    "[2024-01-01T12:00:00Z] INFO [api] ip=10.0.0.1 status=200 latency_ms=10",
    "[2024-01-01T12:00:01Z] INFO [api] ip=10.0.0.1 status=200 latency_ms=20",
    "[2024-01-01T12:00:02Z] INFO [web] ip=10.0.0.2 status=200 latency_ms=100",
    "[2024-01-01T12:00:03Z] INFO [web] ip=10.0.0.2 status=200 latency_ms=200",
]
report = logstat.analyze(lines)
api = report["services"]["api"]
web = report["services"]["web"]
assert api["count"] == 2 and web["count"] == 2
assert abs(api["p50_ms"] - 10) < 1e-9
assert abs(api["p95_ms"] - 20) < 1e-9
assert abs(web["p50_ms"] - 100) < 1e-9
assert abs(web["p95_ms"] - 200) < 1e-9
"""),
    RubricCheck(
        "error_spike_flagged", "Flags four 5xx errors from one IP inside 60 seconds",
        r"""
logstat = _module("logstat")
lines = [
    "[2024-01-01T12:00:00Z] ERROR [api] ip=10.0.0.9 status=500 latency_ms=1",
    "[2024-01-01T12:00:10Z] ERROR [api] ip=10.0.0.9 status=502 latency_ms=1",
    "[2024-01-01T12:00:20Z] ERROR [api] ip=10.0.0.9 status=503 latency_ms=1",
    "[2024-01-01T12:00:30Z] ERROR [api] ip=10.0.0.9 status=504 latency_ms=1",
]
spikes = logstat.analyze(lines)["error_spikes"]
assert any(s["ip"] == "10.0.0.9" and int(s["count"]) >= 4 for s in spikes), spikes
"""),
    RubricCheck(
        "error_spike_threshold", "Does not flag exactly three 5xx errors",
        r"""
logstat = _module("logstat")
lines = [
    "[2024-01-01T12:00:00Z] ERROR [api] ip=10.0.0.9 status=500 latency_ms=1",
    "[2024-01-01T12:00:10Z] ERROR [api] ip=10.0.0.9 status=502 latency_ms=1",
    "[2024-01-01T12:00:20Z] ERROR [api] ip=10.0.0.9 status=503 latency_ms=1",
]
assert logstat.analyze(lines)["error_spikes"] == []
"""),
    RubricCheck(
        "error_spike_window", "Does not flag errors spread beyond 60 seconds",
        r"""
logstat = _module("logstat")
lines = [
    "[2024-01-01T12:00:00Z] ERROR [api] ip=10.0.0.9 status=500 latency_ms=1",
    "[2024-01-01T12:00:30Z] ERROR [api] ip=10.0.0.9 status=500 latency_ms=1",
    "[2024-01-01T12:01:01Z] ERROR [api] ip=10.0.0.9 status=500 latency_ms=1",
    "[2024-01-01T12:01:30Z] ERROR [api] ip=10.0.0.9 status=500 latency_ms=1",
]
assert logstat.analyze(lines)["error_spikes"] == []
"""),
    RubricCheck(
        "ignores_non_5xx", "Counts only 5xx responses as errors for spikes",
        r"""
logstat = _module("logstat")
lines = [
    "[2024-01-01T12:00:00Z] ERROR [api] ip=10.0.0.9 status=404 latency_ms=1",
    "[2024-01-01T12:00:01Z] ERROR [api] ip=10.0.0.9 status=404 latency_ms=1",
    "[2024-01-01T12:00:02Z] ERROR [api] ip=10.0.0.9 status=404 latency_ms=1",
    "[2024-01-01T12:00:03Z] ERROR [api] ip=10.0.0.9 status=404 latency_ms=1",
]
assert logstat.analyze(lines)["error_spikes"] == []
"""),
    RubricCheck(
        "line_counts", "Counts parsed and skipped lines",
        r"""
logstat = _module("logstat")
lines = [
    "[2024-01-01T12:00:00Z] INFO [api] ip=10.0.0.1 status=200 latency_ms=1",
    "garbage",
    "",
    "[2024-01-01T12:00:01Z] INFO [web] ip=10.0.0.2 status=200 latency_ms=2",
]
report = logstat.analyze(lines)
assert report["total_lines"] == 4
assert report["parsed"] == 2 and report["skipped"] == 2
"""),
    RubricCheck(
        "cli_json", "CLI emits a strict JSON report",
        r"""
import json
p = tmp_path / "server.log"
p.write_text(
    "[2024-01-01T12:00:00Z] INFO [api] ip=10.0.0.1 status=200 latency_ms=10\n"
    "[2024-01-01T12:00:01Z] INFO [api] ip=10.0.0.1 status=200 latency_ms=20\n",
    encoding="utf-8")
proc = _run("logstat.py", str(p))
assert proc.returncode == 0, _failure(proc)
report = json.loads(proc.stdout)
assert report["services"]["api"]["count"] == 2
assert "error_spikes" in report
"""),
    RubricCheck(
        "own_tests_exist", "Model generated test_logstat.py with pytest tests",
        r"""
text = (PROJECT / "test_logstat.py").read_text(encoding="utf-8", errors="replace")
assert "def test_" in text
"""),
)


# --------------------------------------------------------------------------- #
# Benchmark 5: single-file Kanban board
# --------------------------------------------------------------------------- #

_KANBAN_TASK = r"""Build a zero-dependency, single-page interactive Kanban board in this project.

Deliverables:
- `index.html` -- the page, with three columns and the controls.
- `app.js` -- all behaviour, loaded with `<script defer src="app.js">`.
- `styles.css` -- the three-column layout and card styling.
- `verify_kanban.py` -- a standard-library verification script (see below).

Required HTML ids and structure:
- Three columns with `data-column="todo"`, `data-column="progress"`, and
  `data-column="done"`, titled `Todo`, `In Progress`, and `Done`. Each column
  contains a task list with ids `todo-list`, `progress-list`, `done-list`.
- A creation form with id `task-form`, text input `task-title`, and a select
  `task-priority` with options `low`, `medium`, `high`.
- A filter select with id `priority-filter` and options `all`, `low`,
  `medium`, `high`.
- Buttons with ids `export-btn` and `import-btn`, plus a hidden file input with
  id `import-file`.
- Each task element has class `task`, `data-id`, and `data-priority`, with
  `move-left` and `move-right` buttons inside it.

Behaviour in app.js:
- Create a task from the form (default priority medium) and append it to Todo.
- `move-left` / `move-right` move the task between the three columns and stop
  at the ends. Event delegation on the board is fine.
- The priority filter shows only tasks with the selected priority (`all` shows
  everything).
- Persist tasks to `localStorage` under the exact key `pedacito-kanban-v1`,
  and load them on startup. Saving must happen after every mutation.
- `export-btn` downloads the task list as JSON (Blob + object URL is fine).
- `import-btn` opens `import-file`; reading a JSON array replaces the board
  state and persists it.

styles.css must give the board a three-column layout using CSS grid or flex
(the columns should sit side by side on a normal desktop width). No CDNs, no
frameworks, no external assets: everything must work offline by opening
index.html.

verify_kanban.py:
- A standard-library-only Python script, no arguments, that checks the three
  files contain the required ids/classes and exits 0 with `print("OK")` on
  success or non-zero with a clear message on failure.
"""

_KANBAN_CHECKS = (
    RubricCheck(
        "required_files", "All four deliverables exist",
        r"""
for name in ("index.html", "app.js", "styles.css", "verify_kanban.py"):
    assert (PROJECT / name).is_file(), f"missing {name}"
"""),
    RubricCheck(
        "assets_linked", "index.html links styles.css and app.js",
        r"""
html = (PROJECT / "index.html").read_text(encoding="utf-8", errors="replace")
assert "styles.css" in html and "app.js" in html
"""),
    RubricCheck(
        "three_columns", "The page defines the three Kanban columns",
        r"""
html = (PROJECT / "index.html").read_text(encoding="utf-8", errors="replace")
low = html.lower()
for word in ("todo", "progress", "done"):
    assert word in low, f"missing column {word}"
assert low.count("data-column") >= 3, html[:2000]
"""),
    RubricCheck(
        "required_dom_ids", "All control/list ids used by the UI exist in HTML",
        r"""
html = (PROJECT / "index.html").read_text(encoding="utf-8", errors="replace")
ids = _html_ids(html)
required = {
    "todo-list", "progress-list", "done-list", "task-form", "task-title",
    "task-priority", "priority-filter", "export-btn", "import-btn",
    "import-file",
}
missing = sorted(required - ids)
assert not missing, f"missing ids: {missing}"
"""),
    RubricCheck(
        "js_ids_match_html", "Every id referenced by app.js exists in index.html",
        r"""
html = (PROJECT / "index.html").read_text(encoding="utf-8", errors="replace")
js = (PROJECT / "app.js").read_text(encoding="utf-8", errors="replace")
ids = _html_ids(html)
referenced = set(re.findall(r"getElementById\(\s*[\"']([^\"']+)", js))
referenced |= set(re.findall(
    r"querySelector(?:All)?\(\s*[\"']#([A-Za-z0-9_-]+)", js))
missing = sorted(referenced - ids)
assert not missing, f"app.js references ids absent from index.html: {missing}"
"""),
    RubricCheck(
        "init_wiring", "app.js initialises after the DOM is ready",
        r"""
js = (PROJECT / "app.js").read_text(encoding="utf-8", errors="replace")
html = (PROJECT / "index.html").read_text(encoding="utf-8", errors="replace")
ready = ("DOMContentLoaded" in js or "window.onload" in js
         or re.search(r"<script[^>]*\bdefer\b", html, re.I))
assert ready, "no DOM-ready hook and no deferred script"
"""),
    RubricCheck(
        "move_buttons", "app.js handles move-left/move-right",
        r"""
js = (PROJECT / "app.js").read_text(encoding="utf-8", errors="replace")
assert "move-left" in js and "move-right" in js, "missing move button wiring"
assert "addEventListener" in js
"""),
    RubricCheck(
        "localstorage", "Persists tasks under pedacito-kanban-v1",
        r"""
js = (PROJECT / "app.js").read_text(encoding="utf-8", errors="replace")
assert "localStorage" in js
assert "pedacito-kanban-v1" in js
assert "setItem" in js and "getItem" in js
"""),
    RubricCheck(
        "priority_filter", "Priority filtering is implemented",
        r"""
html = (PROJECT / "index.html").read_text(encoding="utf-8", errors="replace").lower()
js = (PROJECT / "app.js").read_text(encoding="utf-8", errors="replace").lower()
for value in ("low", "medium", "high"):
    assert value in html or value in js, f"missing priority {value}"
assert "priority" in js and "filter" in js
"""),
    RubricCheck(
        "export_import", "JSON export and import are implemented",
        r"""
js = (PROJECT / "app.js").read_text(encoding="utf-8", errors="replace")
assert "JSON.stringify" in js and "JSON.parse" in js
assert "Blob" in js or "createObjectURL" in js or "download" in js
assert "FileReader" in js or ".text()" in js
"""),
    RubricCheck(
        "css_columns", "styles.css lays the board out in three columns",
        r"""
css = (PROJECT / "styles.css").read_text(encoding="utf-8", errors="replace")
assert re.search(r"grid-template-columns|display\s*:\s*(grid|flex)", css, re.I)
assert re.search(r"repeat\(\s*3|1fr[^;]*1fr[^;]*1fr", css, re.I) or "flex" in css.lower()
"""),
    RubricCheck(
        "no_external_assets", "No CDN or external runtime dependency",
        r"""
html = (PROJECT / "index.html").read_text(encoding="utf-8", errors="replace")
assert not re.search(r"(?:src|href)\s*=\s*[\"']https?://", html, re.I), \
    "external URL found in index.html"
"""),
    RubricCheck(
        "verify_script_runs", "verify_kanban.py exits 0",
        r"""
proc = _run("verify_kanban.py")
assert proc.returncode == 0, _failure(proc)
"""),
)


# --------------------------------------------------------------------------- #
# Benchmark 6: pelican riding a bicycle (parametric SVG & geometry)
# --------------------------------------------------------------------------- #

_PELICAN_TASK = r"""Build a parametric SVG drawing of a pelican riding a bicycle, generated by a
Python script, in this project.

Deliverables:
- `pelican_bike.py` -- a Python script with a `generate_pelican_svg() -> str`
  function and a CLI entry point. Running `python pelican_bike.py` writes
  `pelican_bicycle.svg` and `preview.html` into the current folder.
  `preview.html` embeds the same SVG so it can be opened in a browser.
- `test_pelican_bike.py` -- pytest tests.

SVG requirements (the file `pelican_bicycle.svg` must be well-formed XML):
- The root `<svg>` element has `xmlns="http://www.w3.org/2000/svg"` and
  `viewBox="0 0 800 600"`.
- Distinctly labelled semantic groups, each with exactly this id:
  `<g id="rear-wheel">`, `<g id="front-wheel">`, `<g id="bicycle-frame">`,
  `<g id="handlebars">`, `<g id="pelican-body">`, `<g id="pelican-head-beak">`,
  `<g id="pelican-legs">`.
- Both wheels are drawn with a `<circle>` tyre (cx, cy, r) and have spokes and a
  hub. The two wheels have the same radius, sit side by side at least 120 units
  apart, and share one ground line (the same cy).
- The bicycle has a frame, handlebars, a crank and pedals.
- The pelican has a body and wings in layered colours, a head, a large,
  recognisable beak with a gular pouch beneath it, and two legs whose feet reach
  toward the pedals. The body sits above the wheel axle line.
- Use at least four distinct fill or stroke colours and at least 15 drawing
  primitives (circle, ellipse, path, line, polygon, rect).

Tests in `test_pelican_bike.py` must check that the SVG is well-formed XML, that
it has the viewBox and all seven groups, and the geometry above (wheel spacing,
shared ground line, body above the axle).

Use only the Python standard library. Include an
`if __name__ == "__main__":` guard.
"""

_PELICAN_CHECKS = (
    RubricCheck(
        "pelican_script_runs",
        "pelican_bike.py runs cleanly and writes a non-empty pelican_bicycle.svg",
        r"""
proc = _run("pelican_bike.py")
assert proc.returncode == 0, _failure(proc)
svg = PROJECT / "pelican_bicycle.svg"
assert svg.is_file() and svg.stat().st_size > 0, "pelican_bicycle.svg was not written"
"""),
    RubricCheck(
        "pelican_generate_function",
        "generate_pelican_svg() returns SVG markup",
        r"""
mod = _module("pelican_bike")
text = mod.generate_pelican_svg()
assert isinstance(text, str) and "<svg" in text, "generate_pelican_svg() must return SVG markup"
"""),
    RubricCheck(
        "svg_well_formed",
        'pelican_bicycle.svg is well-formed XML with viewBox="0 0 800 600"',
        r"""
import xml.etree.ElementTree as ET
try:
    root = _svg_root()
except ET.ParseError as exc:
    raise AssertionError(f"pelican_bicycle.svg is not well-formed XML: {exc}")
assert _svg_local(root.tag) == "svg", root.tag
view = " ".join(str(root.get("viewBox", "")).replace(",", " ").split())
assert view == "0 0 800 600", f"viewBox is {root.get('viewBox')!r}"
"""),
    RubricCheck(
        "semantic_groups",
        "All seven semantic groups are present (wheels, frame, handlebars, pelican body, head-beak, legs)",
        r"""
root = _svg_root()
required = ["rear-wheel", "front-wheel", "bicycle-frame", "handlebars",
            "pelican-body", "pelican-head-beak", "pelican-legs"]
missing = [gid for gid in required if _svg_group(root, gid) is None]
assert not missing, f"missing semantic groups: {missing}"
"""),
    RubricCheck(
        "visual_primitives",
        "At least 15 graphical primitives (circle, path, line, polygon, ellipse, rect)",
        r"""
root = _svg_root()
count = len(_svg_shapes(root))
assert count >= 15, f"only {count} graphical primitives"
"""),
    RubricCheck(
        "visual_colors", "At least 4 distinct fill or stroke colours",
        r"""
root = _svg_root()
colors = set()
skip = ("none", "transparent", "currentcolor")
for el in root.iter():
    for attr in ("fill", "stroke"):
        value = str(el.get(attr) or "").strip().lower()
        if value and value not in skip and not value.startswith("url("):
            colors.add(value)
    for _prop, value in re.findall(r"(fill|stroke)\s*:\s*([^;]+)",
                                   str(el.get("style") or "")):
        value = value.strip().lower()
        if value not in skip and not value.startswith("url("):
            colors.add(value)
assert len(colors) >= 4, f"only {len(colors)} distinct colours: {sorted(colors)}"
"""),
    RubricCheck(
        "beak_present",
        "pelican-head-beak holds a large beak (a shape at least 60 units wide)",
        r"""
root = _svg_root()
head = _svg_group(root, "pelican-head-beak")
assert head is not None, "pelican-head-beak group missing"
widths = []
for el in head.iter():
    if _svg_local(el.tag) in ("polygon", "path"):
        xs = _svg_nums(el.get("points") or el.get("d"))[0::2]
        if xs:
            widths.append(max(xs) - min(xs))
widest = max(widths) if widths else 0.0
assert widest >= 60, f"no large beak found (widest head shape {widest:.0f} units)"
"""),
    RubricCheck(
        "wheel_geometry",
        "Two wheels at least 120 units apart horizontally on one ground line (cy within 25)",
        r"""
root = _svg_root()
tyres = _svg_tyres(root)
assert len(tyres) == 2, "both wheels need a circle tyre inside their group"
(_, x1, y1, r1), (_, x2, y2, r2) = tyres
assert r1 > 0 and r2 > 0, "wheel tyres need a positive radius"
assert abs(x1 - x2) >= 120, f"wheels are only {abs(x1 - x2):.0f} units apart horizontally"
assert abs(y1 - y2) <= 25, f"wheels sit on different ground levels ({y1:.0f} vs {y2:.0f})"
"""),
    RubricCheck(
        "body_above_axle",
        "The pelican body sits above the wheel axle line, inside the canvas",
        r"""
root = _svg_root()
tyres = _svg_tyres(root)
assert len(tyres) == 2, "both wheels need a circle tyre inside their group"
axle_y = sum(t[2] for t in tyres) / len(tyres)
body = _svg_group(root, "pelican-body")
assert body is not None, "pelican-body group missing"
ys = [y for el in body.iter() for y in _svg_ys(el)]
assert ys, "pelican-body has no coordinates to check"
assert all(0 <= y <= 600 for y in ys), "pelican body extends outside the 600-unit canvas"
mean_y = sum(ys) / len(ys)
assert mean_y < axle_y - 40, (
    f"pelican body (mean y {mean_y:.0f}) is not above the axle line (y {axle_y:.0f})")
"""),
    RubricCheck(
        "own_tests_exist", "Model generated test_pelican_bike.py with pytest tests",
        r"""
text = (PROJECT / "test_pelican_bike.py").read_text(encoding="utf-8", errors="replace")
assert "def test_" in text
"""),
)


# --------------------------------------------------------------------------- #
# Benchmark 7: SQLite transactional ledger & inventory CLI
# --------------------------------------------------------------------------- #

_LEDGER_TASK = r"""Build a Python SQLite transactional ledger and inventory CLI in this project.

Deliverables:
- `ledger.py` -- the ledger module and CLI entry point.
- `test_ledger.py` -- pytest tests.

Public API in ledger.py:
- `init_db(db_path)`: create the SQLite database at `db_path` (str or Path)
  with two tables: `accounts(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  balance REAL NOT NULL)` and `transactions(id INTEGER PRIMARY KEY, src TEXT,
  dst TEXT, amount REAL NOT NULL, ts TEXT)` with foreign keys from
  `transactions.src` and `transactions.dst` to `accounts.name`. Enable
  `PRAGMA foreign_keys = ON` on every connection.
- `add_account(db_path, name, balance)`: insert an account, raising
  `ValueError` when the name already exists.
- `transfer(db_path, src, dst, amount)`: move `amount` from `src` to `dst` in
  ONE atomic transaction. Roll back and raise `ValueError` on insufficient
  funds or an unknown source/destination, so NEITHER balance changes.
- `get_balance(db_path, name)`: return the account's balance (float), raising
  `ValueError` for an unknown account.
- `summary(db_path)`: return a list of dicts, one per account, each with
  `name` (str), `balance` (float) and `tx_count` (int = the number of
  transactions where the account is the src or dst), via a SQL join/aggregate,
  ordered by name.

CLI:
- `python ledger.py init DB`
- `python ledger.py add DB NAME BALANCE`
- `python ledger.py transfer DB SRC DST AMOUNT`
- `python ledger.py summary DB [--json]` (without `--json`, print one
  human-readable line per account; with `--json`, print the summary list as a
  single JSON array to stdout and exit 0).

Use only the Python standard library (`sqlite3`). Use PARAMETERIZED queries
everywhere -- never string interpolation -- so a name like
`alice'; DROP TABLE accounts; --` is stored literally and cannot corrupt the
database. Include a `main()` guard. Write real pytest tests covering schema
creation, transfers, rollback on overdraft, and parameterized-query safety.
"""

_LEDGER_CHECKS = (
    RubricCheck(
        "schema_and_foreign_keys",
        "init_db creates accounts + transactions with a foreign-key link",
        r"""
import sqlite3
ledger = _module("ledger")
db = tmp_path / "ledger.db"
ledger.init_db(db)
con = sqlite3.connect(str(db))
tables = {r[0] for r in con.execute(
    "SELECT name FROM sqlite_master WHERE type='table'")}
assert {"accounts", "transactions"} <= tables, tables
cols = {r[1] for r in con.execute("PRAGMA table_info(accounts)")}
assert {"name", "balance"} <= cols, cols
fk = [r for r in con.execute("PRAGMA foreign_key_list(transactions)")]
assert fk, "transactions table has no foreign key to accounts"
assert any(r[2] == "accounts" for r in fk), fk
con.close()
"""),
    RubricCheck(
        "deposit_and_balance", "add_account stores a balance that get_balance returns",
        r"""
ledger = _module("ledger")
db = tmp_path / "ledger.db"
ledger.init_db(db)
ledger.add_account(db, "alice", 125.0)
assert ledger.get_balance(db, "alice") == 125.0
"""),
    RubricCheck(
        "transfer_happy_path", "transfer moves funds from source to destination",
        r"""
ledger = _module("ledger")
db = tmp_path / "ledger.db"
ledger.init_db(db)
ledger.add_account(db, "a", 100.0)
ledger.add_account(db, "b", 0.0)
ledger.transfer(db, "a", "b", 40.0)
assert ledger.get_balance(db, "a") == 60.0
assert ledger.get_balance(db, "b") == 40.0
"""),
    RubricCheck(
        "atomic_rollback_overdraft",
        "An overdraft rolls back and leaves NEITHER balance changed",
        r"""
ledger = _module("ledger")
db = tmp_path / "ledger.db"
ledger.init_db(db)
ledger.add_account(db, "a", 50.0)
ledger.add_account(db, "b", 0.0)
try:
    ledger.transfer(db, "a", "b", 100.0)
except ValueError:
    pass
else:
    raise AssertionError("transfer with insufficient funds must raise ValueError")
assert ledger.get_balance(db, "a") == 50.0, "source balance changed"
assert ledger.get_balance(db, "b") == 0.0, "destination balance changed"
"""),
    RubricCheck(
        "unknown_account_refusal", "transfer to an unknown account raises and changes nothing",
        r"""
ledger = _module("ledger")
db = tmp_path / "ledger.db"
ledger.init_db(db)
ledger.add_account(db, "a", 10.0)
try:
    ledger.transfer(db, "a", "ghost", 5.0)
except ValueError:
    pass
else:
    raise AssertionError("transfer to an unknown account must raise ValueError")
assert ledger.get_balance(db, "a") == 10.0
"""),
    RubricCheck(
        "injection_safety", "A SQL-injection name is stored literally and does not corrupt the DB",
        r"""
import sqlite3
ledger = _module("ledger")
db = tmp_path / "ledger.db"
ledger.init_db(db)
evil = "alice'; DROP TABLE accounts; --"
ledger.add_account(db, evil, 25.0)
con = sqlite3.connect(str(db))
names = {r[0] for r in con.execute("SELECT name FROM accounts")}
assert evil in names, "injection name was not stored literally (or the table was dropped)"
tables = {r[0] for r in con.execute(
    "SELECT name FROM sqlite_master WHERE type='table'")}
assert "accounts" in tables, "accounts table was dropped by the injection"
con.close()
assert ledger.get_balance(db, evil) == 25.0
"""),
    RubricCheck(
        "summary_aggregate", "summary returns per-account balance and transaction count",
        r"""
ledger = _module("ledger")
db = tmp_path / "ledger.db"
ledger.init_db(db)
ledger.add_account(db, "alpha", 100.0)
ledger.add_account(db, "beta", 0.0)
ledger.transfer(db, "alpha", "beta", 40.0)
rows = {r["name"]: r for r in ledger.summary(db)}
assert rows["alpha"]["balance"] == 60.0, rows
assert rows["beta"]["balance"] == 40.0, rows
assert rows["alpha"]["tx_count"] == 1, rows
assert rows["beta"]["tx_count"] == 1, rows
"""),
    RubricCheck(
        "cli_init_add_transfer", "CLI init/add/transfer round-trips a transfer",
        r"""
db = tmp_path / "ledger.db"
p1 = _run("ledger.py", "init", str(db))
assert p1.returncode == 0, _failure(p1)
p2 = _run("ledger.py", "add", str(db), "alice", "100")
assert p2.returncode == 0, _failure(p2)
p3 = _run("ledger.py", "add", str(db), "bob", "0")
assert p3.returncode == 0, _failure(p3)
p4 = _run("ledger.py", "transfer", str(db), "alice", "bob", "30")
assert p4.returncode == 0, _failure(p4)
ledger = _module("ledger")
assert ledger.get_balance(db, "alice") == 70.0
assert ledger.get_balance(db, "bob") == 30.0
"""),
    RubricCheck(
        "cli_summary_json", "CLI summary --json emits a strict JSON array",
        r"""
import json
db = tmp_path / "ledger.db"
_run("ledger.py", "init", str(db))
_run("ledger.py", "add", str(db), "alice", "50")
proc = _run("ledger.py", "summary", str(db), "--json")
assert proc.returncode == 0, _failure(proc)
payload = json.loads(proc.stdout)
rows = {r["name"]: r for r in payload}
assert rows["alice"]["balance"] == 50.0, rows
"""),
    RubricCheck(
        "own_tests_exist", "Model generated test_ledger.py with pytest tests",
        r"""
text = (PROJECT / "test_ledger.py").read_text(encoding="utf-8", errors="replace")
assert "def test_" in text
"""),
)


# --------------------------------------------------------------------------- #
# Benchmark 8: interactive 3D polyhedron canvas viewer
# --------------------------------------------------------------------------- #

_VIEWER_TASK = r"""Build a zero-dependency, single-file interactive 3D polyhedron viewer in this
project.

Deliverables:
- `viewer3d.html` -- a single self-contained page (HTML + inline CSS + inline
  JS, zero external assets).
- `verify_viewer3d.py` -- a standard-library verification script (see below).

Required HTML ids and structure:
- A canvas with id `viewport` for the 3D rendering.
- Rotation controls with ids `rot-x` and `rot-y` (range sliders, 0-360), a
  `zoom` slider, and a `shape-select` select with options `cube`,
  `tetrahedron`, and `octahedron`.

Behaviour (the inline JS in viewer3d.html):
- Define 3D vertices and faces for cube, tetrahedron, and octahedron.
- Compute 3D rotation around the X and Y axes with rotation matrices (using
  Math.sin and Math.cos), apply a perspective projection, and sort faces by
  depth (painter's algorithm) before drawing them on the canvas.
- Bind the sliders and the select to re-render (event listeners on the
  existing ids).
- No external `<script src="http...">` CDN links; everything must work offline
  by opening viewer3d.html.

verify_viewer3d.py:
- A standard-library-only Python script, no arguments, that checks
  viewer3d.html contains the required ids and no external CDN URLs, and exits
  0 with print("OK") on success or non-zero with a clear message on failure.
"""

_VIEWER_CHECKS = (
    RubricCheck(
        "required_files", "viewer3d.html and verify_viewer3d.py both exist",
        r"""
for name in ("viewer3d.html", "verify_viewer3d.py"):
    assert (PROJECT / name).is_file(), f"missing {name}"
"""),
    RubricCheck(
        "canvas_viewport", "The page defines a <canvas id=\"viewport\">",
        r"""
html = (PROJECT / "viewer3d.html").read_text(encoding="utf-8", errors="replace")
assert re.search(r"<canvas[^>]*\bid\s*=\s*[\"']viewport[\"']", html, re.I), \
    'no <canvas id="viewport"> found'
"""),
    RubricCheck(
        "control_ids", "All rotation/zoom/shape control ids exist in HTML",
        r"""
html = (PROJECT / "viewer3d.html").read_text(encoding="utf-8", errors="replace")
ids = _html_ids(html)
missing = sorted({"rot-x", "rot-y", "zoom", "shape-select"} - ids)
assert not missing, f"missing ids: {missing}"
"""),
    RubricCheck(
        "no_external_cdn", "No external CDN or script URL in viewer3d.html",
        r"""
html = (PROJECT / "viewer3d.html").read_text(encoding="utf-8", errors="replace")
assert not re.search(r"(?:src|href)\s*=\s*[\"']https?://", html, re.I), \
    "external URL found in viewer3d.html"
"""),
    RubricCheck(
        "rotation_math", "JS defines rotation/projection with Math.sin and Math.cos",
        r"""
html = (PROJECT / "viewer3d.html").read_text(encoding="utf-8", errors="replace")
assert "Math.sin" in html and "Math.cos" in html, "no trig rotation math"
assert re.search(r"Math\.(?:sin|cos)", html)
"""),
    RubricCheck(
        "vertices_and_faces", "JS defines 3D vertices and faces for the shapes",
        r"""
html = (PROJECT / "viewer3d.html").read_text(encoding="utf-8", errors="replace")
low = html.lower()
assert "vertices" in low and "faces" in low, "no 3D vertices/faces data"
"""),
    RubricCheck(
        "event_listeners", "Event listeners are bound to the existing control ids",
        r"""
html = (PROJECT / "viewer3d.html").read_text(encoding="utf-8", errors="replace")
assert "addEventListener" in html, "no event listeners"
for cid in ("rot-x", "rot-y", "zoom", "shape-select"):
    assert cid in html, f"missing {cid}"
"""),
    RubricCheck(
        "painter_sort", "JS sorts faces by depth (painter's algorithm)",
        r"""
html = (PROJECT / "viewer3d.html").read_text(encoding="utf-8", errors="replace")
assert ".sort(" in html, "no depth sort for back-to-front drawing"
"""),
    RubricCheck(
        "shape_options", "shape-select offers cube, tetrahedron, and octahedron",
        r"""
html = (PROJECT / "viewer3d.html").read_text(encoding="utf-8", errors="replace")
low = html.lower()
for shape in ("cube", "tetrahedron", "octahedron"):
    assert shape in low, f"missing shape {shape}"
"""),
    RubricCheck(
        "verify_script_runs", "verify_viewer3d.py exits 0",
        r"""
proc = _run("verify_viewer3d.py")
assert proc.returncode == 0, _failure(proc)
"""),
)


# --------------------------------------------------------------------------- #
# Catalog
# --------------------------------------------------------------------------- #

BENCHMARKS: dict[str, Benchmark] = {
    b.id: b for b in (
        Benchmark(
            id="rpn_expression_calc",
            title="Stateful CLI Expression & RPN Calculator",
            category="Parsers, arithmetic, CLI",
            description=("A Python CLI/module for infix expressions with "
                         "precedence, variables, RPN mode, and clear errors."),
            what_it_tests=("Parser state machines, right-associative "
                           "exponentiation, unary minus, variable persistence, "
                           "CLI argument handling and exit codes."),
            task=_RPN_TASK,
            rubric=_RPN_CHECKS,
            deliverables=("calc.py", "test_calc.py"),
            manual=textwrap.dedent("""\
                ```bash
                cd <this folder>
                python calc.py "2 + 3 * 4"
                python calc.py "x = 5" "x ** 2"
                python calc.py --rpn "2 3 + 4 *"
                python calc.py "1 / 0"     # expected: error + non-zero exit
                pytest -q
                ```
                """),
        ),
        Benchmark(
            id="markdown_table_fmt",
            title="Markdown Table & Box-Drawing Formatter",
            category="Formatting, Unicode, CLI",
            description=("Parse messy Markdown/CSV tables and render aligned "
                         "Markdown or Unicode box-drawing tables."),
            what_it_tests=("Off-by-one padding, escaped pipes, East Asian "
                           "display widths, alignment markers, truncation, and "
                           "remembering all formatting requirements."),
            task=_MDTABLE_TASK,
            rubric=_MDTABLE_CHECKS,
            deliverables=("mdtable.py", "test_mdtable.py"),
            manual=textwrap.dedent("""\
                ```bash
                cd <this folder>
                python mdtable.py --input sample.md --format markdown
                python mdtable.py --input sample.csv --format box --max-width 8
                pytest -q
                ```
                """),
        ),
        Benchmark(
            id="ttl_lru_cache",
            title="Thread-Safe TTL + LRU Cache with Decorator & Stats",
            category="Data structures, time, concurrency",
            description=("An ordered LRU cache with per-item TTL, injectable "
                         "clock, memoize decorator, and statistics."),
            what_it_tests=("Eviction order, expired-before-capacity eviction, "
                           "functools.wraps metadata, cross-file imports, "
                           "injectable time, and thread safety."),
            task=_CACHE_TASK,
            rubric=_CACHE_CHECKS,
            deliverables=("cache.py", "decorators.py", "test_cache.py"),
            manual=textwrap.dedent("""\
                ```bash
                cd <this folder>
                python -c "from cache import TTLCache; c=TTLCache(2); c.set('a',1); print(c.get('a'), c.stats)"
                pytest -q
                ```
                """),
        ),
        Benchmark(
            id="log_anomaly_analyzer",
            title="Streaming Log Parser & JSON Report Generator",
            category="Regex, time windows, JSON",
            description=("Parse mixed server logs, compute p50/p95 per service, "
                         "flag 5xx spikes, and emit strict JSON."),
            what_it_tests=("Regex accuracy, nearest-rank percentile maths on "
                           "small lists, rolling 60-second windows, and JSON "
                           "schema discipline."),
            task=_LOG_TASK,
            rubric=_LOG_CHECKS,
            deliverables=("logstat.py", "test_logstat.py"),
            manual=textwrap.dedent("""\
                ```bash
                cd <this folder>
                printf '[2024-01-01T12:00:00Z] INFO [api] ip=10.0.0.1 status=200 latency_ms=12.5\\n' > sample.log
                python logstat.py sample.log
                pytest -q
                ```
                """),
        ),
        Benchmark(
            id="mini_kanban_html",
            title="Single-File Interactive Kanban Board",
            category="HTML/CSS/JS, DOM, storage",
            description=("A zero-dependency three-column Kanban board with "
                         "filters, move buttons, localStorage, and JSON I/O."),
            what_it_tests=("DOM id consistency between HTML and JS, event "
                           "wiring, state persistence, CSS layout, and offline "
                           "zero-dependency delivery."),
            task=_KANBAN_TASK,
            rubric=_KANBAN_CHECKS,
            deliverables=("index.html", "app.js", "styles.css",
                          "verify_kanban.py"),
            manual=textwrap.dedent("""\
                ```bash
                cd <this folder>
                python verify_kanban.py
                # open index.html in a browser, add/move/filter tasks,
                # then reload to confirm localStorage persistence
                ```
                """),
        ),
        Benchmark(
            id="pelican_bicycle_svg",
            title="Pelican Riding a Bicycle (Parametric SVG & Geometry)",
            category="Spatial Reasoning & Visual Code Generation",
            description=("A Python script that generates a labelled SVG drawing "
                         "of a pelican riding a bicycle, plus a browser preview."),
            what_it_tests=("2D coordinate geometry, visual composition without "
                           "training memorization, valid XML/SVG generation, and "
                           "relative bounding-box alignment."),
            task=_PELICAN_TASK,
            rubric=_PELICAN_CHECKS,
            deliverables=("pelican_bike.py", "pelican_bicycle.svg",
                          "preview.html", "test_pelican_bike.py"),
            manual=textwrap.dedent("""\
                ```bash
                cd <this folder>
                python pelican_bike.py        # writes pelican_bicycle.svg and preview.html
                pytest -q
                ```
                Open preview.html in a browser to see the drawing.
                """),
        ),
        Benchmark(
            id="sqlite_ledger_cli",
            title="SQLite Transactional Ledger & Inventory CLI",
            category="SQL, Transactions & Relational Data",
            description=("A transactional SQLite ledger with atomic transfers, "
                         "account balances, a summary aggregate, and a CLI."),
            what_it_tests=("SQL schema + foreign keys, atomic transactions and "
                           "rollback on error, parameterized-query safety, and "
                           "CLI/JSON reporting."),
            task=_LEDGER_TASK,
            rubric=_LEDGER_CHECKS,
            deliverables=("ledger.py", "test_ledger.py"),
            manual=textwrap.dedent("""\
                ```bash
                cd <this folder>
                python ledger.py init ledger.db
                python ledger.py add ledger.db alice 100
                python ledger.py transfer ledger.db alice bob 40
                python ledger.py summary ledger.db --json
                pytest -q
                ```
                """),
        ),
        Benchmark(
            id="canvas_3d_viewer",
            title="Interactive 3D Polyhedron Canvas Viewer",
            category="3D Math, Projection & Interactive Canvas",
            description=("A zero-dependency single-file 3D polyhedron viewer "
                         "with rotation, perspective projection, and depth "
                         "sorting."),
            what_it_tests=("3D rotation matrices, perspective projection, "
                           "painter's-algorithm depth sorting, DOM id wiring, "
                           "and offline zero-CDN delivery."),
            task=_VIEWER_TASK,
            rubric=_VIEWER_CHECKS,
            deliverables=("viewer3d.html", "verify_viewer3d.py"),
            manual=textwrap.dedent("""\
                ```bash
                cd <this folder>
                python verify_viewer3d.py
                # open viewer3d.html in a browser, drag the sliders and switch
                # shapes to confirm the polyhedron rotates and projects in 3D
                ```
                """),
        ),
    )
}


def list_benchmarks() -> list[dict]:
    """The GUI/API catalog, in stable order."""
    return [b.to_dict() for b in BENCHMARKS.values()]


def get_benchmark(benchmark_id: str) -> Benchmark:
    try:
        return BENCHMARKS[str(benchmark_id)]
    except KeyError as exc:
        known = ", ".join(BENCHMARKS)
        raise ConfigError(f"Unknown benchmark {benchmark_id!r}. "
                          f"Choose one of: {known}") from exc


benchmark_catalog = list_benchmarks


# --------------------------------------------------------------------------- #
# Holdout test source
# --------------------------------------------------------------------------- #

_HOLDOUT_HEADER = r'''"""Hidden holdout rubric generated by pedacito.benchmarks (do not edit)."""
from __future__ import annotations

import importlib
import json
import math
import os
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

PROJECT = Path(os.environ.get("PEDC_BENCH_PROJECT", ".")).resolve()
PY = sys.executable


def _module(name):
    """Import a generated project module, even when cwd is the temp dir."""
    sys.path.insert(0, str(PROJECT))
    return importlib.import_module(name)


def _num(value):
    return float(value)


def _display_width(text):
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(text))
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _run(script, *args, timeout=30):
    return subprocess.run(
        [PY, str(PROJECT / script), *map(str, args)],
        cwd=str(PROJECT), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout)


def _failure(proc):
    return (f"exit={proc.returncode}\nstdout={proc.stdout[-2000:]}\n"
            f"stderr={proc.stderr[-2000:]}")


def _html_ids(html):
    return set(re.findall(r"""\bid\s*=\s*["']([^"']+)["']""", html))


_SVG_SHAPES = ("circle", "ellipse", "path", "line", "polygon", "rect")


def _svg_local(tag):
    return str(tag).split("}", 1)[-1].lower()


def _svg_root():
    import xml.etree.ElementTree as ET
    return ET.parse(PROJECT / "pelican_bicycle.svg").getroot()


def _svg_num(value, default=0.0):
    m = re.match(r"\s*(-?\d+(?:\.\d+)?)", str(value or ""))
    return float(m.group(1)) if m else default


def _svg_nums(text):
    return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", str(text or ""))]


def _svg_group(root, gid):
    for el in root.iter():
        if _svg_local(el.tag) == "g" and el.get("id") == gid:
            return el
    return None


def _svg_shapes(root):
    return [el for el in root.iter() if _svg_local(el.tag) in _SVG_SHAPES]


def _svg_ys(el):
    tag = _svg_local(el.tag)
    if tag in ("circle", "ellipse"):
        return [_svg_num(el.get("cy"))]
    if tag == "rect":
        return [_svg_num(el.get("y"))]
    if tag == "line":
        return [_svg_num(el.get("y1")), _svg_num(el.get("y2"))]
    if tag == "polygon":
        return _svg_nums(el.get("points"))[1::2]
    if tag == "path":
        return _svg_nums(el.get("d"))[1::2]
    return []


def _svg_tyres(root):
    out = []
    for gid in ("rear-wheel", "front-wheel"):
        group = _svg_group(root, gid)
        circles = ([el for el in group.iter() if _svg_local(el.tag) == "circle"]
                   if group is not None else [])
        if circles:
            tyre = max(circles, key=lambda el: _svg_num(el.get("r")))
            out.append((gid, _svg_num(tyre.get("cx")), _svg_num(tyre.get("cy")),
                        _svg_num(tyre.get("r"))))
    return out


'''


def holdout_source(benchmark: Benchmark | str) -> str:
    """The complete pytest file for a benchmark's hidden rubric."""
    if isinstance(benchmark, str):
        benchmark = get_benchmark(benchmark)
    parts = [_HOLDOUT_HEADER]
    for check in benchmark.rubric:
        body = textwrap.indent(textwrap.dedent(check.body).strip(), "    ")
        # Every check receives tmp_path even when it does not use it: pytest
        # only injects fixtures declared as parameters, and several checks
        # write sample input files.
        parts.append(f"def {check.test_name}(tmp_path):\n{body}\n")
    return "\n\n".join(parts).rstrip() + "\n"


# --------------------------------------------------------------------------- #
# Running suites
# --------------------------------------------------------------------------- #

def _pytest_command(test_path: str | Path) -> list[str]:
    return [sys.executable, "-m", "pytest", str(test_path), "-q", "-rA",
            "--tb=short", "-p", "no:cacheprovider"]


def _pytest_counts(output: str) -> tuple[int, int, int]:
    def count(pattern: str) -> int:
        m = re.search(r"(\d+)\s+" + pattern, output)
        return int(m.group(1)) if m else 0
    return (count(r"passed"), count(r"failed"),
            count(r"errors?\b"))


def _suite_from_pytest(kind: str, proc: subprocess.CompletedProcess,
                       checks: list[CheckResult] | None = None) -> SuiteResult:
    output = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    passed_n, failed_n, error_n = _pytest_counts(output)
    checks = checks or []
    if checks:
        passed = sum(1 for c in checks if c.passed)
        total = len(checks)
        return SuiteResult(kind=kind, ok=passed == total,
                           passed=passed, total=total,
                           returncode=proc.returncode, output=output,
                           ran=True, checks=checks)
    total = passed_n + failed_n + error_n
    if total == 0:
        # A collection error, an empty test run, or a crashed runner still
        # counts as one failed attempt rather than 0/0.
        total = passed_n or 1
    return SuiteResult(kind=kind, ok=proc.returncode == 0 and passed_n > 0,
                       passed=passed_n, total=total,
                       returncode=proc.returncode, output=output,
                       ran=True)


def _blocked_suite(kind: str, result, *, checks=None) -> SuiteResult:
    text = (result.error
            or f"confinement-unavailable: strict confinement refused ({result.status})")
    if not text.lower().startswith("confinement-unavailable"):
        text = "confinement-unavailable: " + text
    if checks is not None:
        for c in checks:
            c.passed = False
            c.detail = text[:500]
        return SuiteResult(kind, False, 0, len(checks), -1, output=text,
                           ran=False, checks=list(checks))
    return SuiteResult(kind, False, 0, 0, -1, output=text, ran=False)


def _confined_completed(cmd: list[str], result) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        cmd, int(result.rc if result.rc is not None else -1),
        stdout=result.output or "", stderr="")


def run_model_tests(project_dir: Path, timeout: int = 180, *,
                    cfg=None) -> SuiteResult:
    """Run the tests the model generated (`pytest -q`), or its verification
    script for an HTML benchmark when it generated no pytest file, inside
    strict confinement."""
    from . import confinement
    project_dir = Path(project_dir)
    test_files = [
        p for p in project_dir.rglob("*.py")
        if p.name.startswith("test_") or p.name.endswith("_test.py")
    ]
    test_files = [p for p in test_files
                  if ".pedacito" not in p.parts and ".git" not in p.parts
                  and "node_modules" not in p.parts]
    if test_files:
        cmd = [sys.executable, "-m", "pytest", "-q", "--tb=short",
               "-p", "no:cacheprovider"]
        res = confinement.run_confined(
            cmd, root=project_dir, timeout=timeout, cwd=project_dir, cfg=cfg)
        if res.status == "blocked":
            return _blocked_suite("model_tests", res)
        if res.status == "timeout":
            return SuiteResult(
                "model_tests", False, 0, 0, -1,
                output=f"Model tests timed out after {timeout}s "
                       f"inside strict confinement.\n{res.output or ''}",
                ran=True)
        if res.status in ("cancelled", "unreaped", "error") or not res.launched:
            return _blocked_suite("model_tests", res)
        return _suite_from_pytest(
            "model_tests", _confined_completed(cmd, res))
    for verify_name in ("verify_kanban.py", "verify_viewer3d.py"):
        verify = project_dir / verify_name
        if not verify.is_file():
            continue
        cmd = [sys.executable, str(verify)]
        res = confinement.run_confined(
            cmd, root=project_dir, timeout=timeout, cwd=project_dir, cfg=cfg)
        if res.status == "blocked":
            return _blocked_suite("model_tests", res)
        if res.status == "timeout":
            return SuiteResult(
                "model_tests", False, 0, 0, -1,
                output=f"{verify_name} timed out after {timeout}s inside "
                       f"strict confinement.\n{res.output or ''}",
                ran=True)
        if res.status in ("cancelled", "unreaped", "error") or not res.launched:
            return _blocked_suite("model_tests", res)
        output = res.output or ""
        return SuiteResult("model_tests", res.status == "ok" and res.rc == 0,
                           1 if res.status == "ok" and res.rc == 0 else 0, 1,
                           res.rc if res.rc is not None else -1,
                           output=output, ran=True)
    return SuiteResult(
        "model_tests", False, 0, 0, -1, ran=False,
        output="No model-generated test files were found "
               "(expected test_*.py, or verify_kanban.py / "
               "verify_viewer3d.py for the HTML tasks).")


def _parse_holdout_verdicts(output: str,
                            checks: Iterable[RubricCheck]) -> dict[str, str]:
    """Map ``test_name`` -> the pytest short-summary line."""
    found: dict[str, str] = {}
    line_re = re.compile(
        r"^(PASSED|FAILED|ERROR)\s+\S+::(test_[A-Za-z0-9_]+)(?:\s+-\s+(.*))?$")
    for raw in output.splitlines():
        line = raw.strip()
        m = line_re.match(line)
        if m:
            status, name, detail = m.group(1), m.group(2), m.group(3) or ""
            found[name] = f"{status}" + (f": {detail}" if detail else "")
    return found


def run_holdout(project_dir: Path, benchmark: Benchmark | str,
                timeout: int = 180, *, cfg=None) -> SuiteResult:
    """Run the hidden rubric against a generated project inside strict
    confinement, with the holdout test directory mounted read-only."""
    from . import confinement
    project_dir = Path(project_dir)
    if isinstance(benchmark, str):
        benchmark = get_benchmark(benchmark)
    source = holdout_source(benchmark)
    with tempfile.TemporaryDirectory(prefix="pedacito_bench_") as td:
        test_path = Path(td) / f"test_holdout_{benchmark.id}.py"
        test_path.write_text(source, encoding="utf-8")
        env = {
            "PYTHONPATH": str(project_dir),
            "PEDC_BENCH_PROJECT": str(project_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        cmd = _pytest_command(test_path)
        res = confinement.run_confined(
            cmd, root=project_dir, timeout=timeout, cwd=Path(td),
            read_only_paths=[Path(td)], env=env, cfg=cfg)
        if res.status == "blocked":
            checks = [CheckResult(c.id, c.description, False,
                                  "confinement-unavailable")
                      for c in benchmark.rubric]
            return _blocked_suite("holdout", res, checks=checks)
        if res.status == "timeout":
            output = (f"Holdout rubric timed out after {timeout}s inside "
                      f"strict confinement.\n{res.output or ''}\n")
            results = [CheckResult(c.id, c.description, False,
                                   "timed out") for c in benchmark.rubric]
            return SuiteResult("holdout", False, 0, len(results), -1,
                               output=output, ran=True, checks=results)
        if res.status in ("cancelled", "unreaped", "error") or not res.launched:
            checks = [CheckResult(c.id, c.description, False,
                                  res.error or res.status)
                      for c in benchmark.rubric]
            return _blocked_suite("holdout", res, checks=checks)
        proc = _confined_completed(cmd, res)
    output = proc.stdout or ""
    verdicts = _parse_holdout_verdicts(output, benchmark.rubric)
    checks = []
    for check in benchmark.rubric:
        verdict = verdicts.get(check.test_name, "")
        passed = verdict.startswith("PASSED")
        detail = ""
        if verdict and not passed:
            detail = verdict.split(":", 1)[1].strip() if ":" in verdict else verdict
        elif not verdict:
            detail = "not run (pytest collection or setup error)"
        checks.append(CheckResult(check.id, check.description, passed,
                                  detail[:500]))
    return _suite_from_pytest("holdout", proc, checks)


def run_rubric(project_dir: Path, benchmark: Benchmark | str,
               timeout: int = 180) -> SuiteResult:
    """Alias used by callers that want only the hidden score."""
    return run_holdout(project_dir, benchmark, timeout=timeout)


# --------------------------------------------------------------------------- #
# Project directories & default location
# --------------------------------------------------------------------------- #

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def _slug(value: str, fallback: str = "default") -> str:
    text = _SAFE_NAME.sub("_", str(value or "").strip()).strip("._-")
    return text[:80] or fallback


def project_dir_name(benchmark_id: str, profile_name: str,
                     stamp: str | None = None) -> str:
    """The unique-by-construction folder name for one run.

    ``pedacito_bench_<benchmark_id>_<profile>_<short_timestamp>``; the caller
    adds a numeric suffix if that exact name already exists.
    """
    stamp = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    return (f"pedacito_bench_{_slug(benchmark_id)}_{_slug(profile_name)}_"
            f"{_slug(stamp, 'now')}")


def default_benchmarks_root(cfg=None, current_root: Path | str | None = None,
                            cwd: Path | str | None = None) -> Path:
    """Where benchmark runs go when the user does not pick a parent folder.

    Order: the config's ``benchmarks_dir``; a ``benchmarks/`` folder beside the
    currently open project; ``./benchmarks``. The folder is not created here.
    """
    configured = str(getattr(cfg, "benchmarks_dir", "") or "").strip()
    if configured:
        return Path(configured).expanduser()
    if current_root:
        try:
            p = Path(current_root).expanduser().resolve()
            # WP-8106: reuse an existing benchmarks/ parent instead of nesting
            # benchmarks/benchmarks/benchmarks on consecutive runs. When the
            # current root already IS the benchmarks folder, or is a run
            # project directly inside one, keep that folder as the base.
            if p.name == "benchmarks":
                return p
            if p.parent.name == "benchmarks":
                return p.parent
            return p.parent / "benchmarks"
        except OSError:
            pass
    base = Path(cwd or Path.cwd()).expanduser().resolve()
    if base.name == "benchmarks":
        return base
    return base / "benchmarks"


def benchmark_project_dir(benchmark_id: str, profile_name: str,
                          base_dir: Path | str, *, stamp: str | None = None,
                          create: bool = True) -> Path:
    """Create (unless ``create=False``) a fresh, uniquely named run folder."""
    base = Path(base_dir).expanduser()
    name = project_dir_name(benchmark_id, profile_name, stamp=stamp)
    candidate = base / name
    n = 2
    while candidate.exists():
        candidate = base / f"{name}_{n}"
        n += 1
    if create:
        candidate.mkdir(parents=True, exist_ok=False)
    return candidate


# --------------------------------------------------------------------------- #
# SVG previews for the GUI
# --------------------------------------------------------------------------- #

_SVG_PREVIEW_MAX_BYTES = 400_000
_SVG_DROP_TAGS = {"script", "foreignobject", "iframe", "object", "embed",
                  "use", "image", "animate", "animatemotion", "animatetransform",
                  "set", "handler", "listener"}


_SVG_SKIP_DIRS = {"node_modules", "__pycache__", "venv", "env", "dist", "build"}


def _xml_local(tag) -> str:
    return str(tag).split("}", 1)[-1].lower()


def sanitize_svg(text: str) -> str:
    """Return script-free SVG markup, or "" when the input is unsafe or invalid.

    Refuses DOCTYPE/ENTITY declarations outright, drops active or external
    elements, strips ``on*`` handlers and any non-fragment ``href``, and keeps
    only ``url(#...)`` references inside ``style``.
    """
    import xml.etree.ElementTree as ET
    text = str(text or "")
    if len(text.encode("utf-8")) > _SVG_PREVIEW_MAX_BYTES:
        return ""
    if re.search(r"<!\s*(DOCTYPE|ENTITY)", text, re.I):
        return ""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return ""
    if _xml_local(root.tag) != "svg":
        return ""
    for parent in list(root.iter()):
        for child in list(parent):
            if _xml_local(child.tag) in _SVG_DROP_TAGS:
                parent.remove(child)
    for el in root.iter():
        for name in list(el.attrib):
            local = name.split("}", 1)[-1].lower()
            value = str(el.attrib[name] or "").strip().lower()
            if local.startswith("on"):
                del el.attrib[name]
            elif local == "href" and not value.startswith("#"):
                del el.attrib[name]
            elif local == "style" and re.search(
                    r"javascript:|expression\(|url\((?!\s*['\"]?#)", value):
                del el.attrib[name]
    return ET.tostring(root, encoding="unicode")


def svg_preview(project_dir: Path | str) -> str:
    """A ``data:image/svg+xml`` URI for the best SVG in a benchmark project.

    ``pelican_bicycle.svg`` wins when present; otherwise the first other
    ``.svg`` found (shallowest first). Returns "" when none is usable. The
    data URI is rendered as an ``<img>`` so no script can run in the page.
    """
    project = Path(project_dir)
    if not project.is_dir():
        return ""
    found: list[Path] = []
    for root, dirs, files in os.walk(project):
        rel_depth = len(Path(root).relative_to(project).parts)
        dirs[:] = [] if rel_depth >= 3 else [
            d for d in dirs if not d.startswith(".") and d not in _SVG_SKIP_DIRS]
        found.extend(Path(root) / f for f in files if f.lower().endswith(".svg"))
    found.sort(key=lambda p: (p.name != "pelican_bicycle.svg",
                              len(p.relative_to(project).parts), p.as_posix()))
    import base64
    for path in found[:20]:
        try:
            if path.stat().st_size > _SVG_PREVIEW_MAX_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        markup = sanitize_svg(text)
        if markup:
            payload = base64.b64encode(markup.encode("utf-8")).decode("ascii")
            return "data:image/svg+xml;base64," + payload
    return ""


# --------------------------------------------------------------------------- #
# Runner
# --------------------------------------------------------------------------- #

@dataclass
class BenchmarkResult:
    benchmark_id: str
    title: str
    category: str
    profile: str
    model: str
    project_dir: Path
    base_dir: Path
    started_at: str
    duration: float
    generation_rc: int
    generation_error: str
    stats: dict
    repair_rounds: int
    requirement_ledger: list[dict]
    model_tests: SuiteResult
    rubric: SuiteResult
    report_path: Path | None = None
    report_text: str = ""
    job_id: int = 0
    # WP-7002 leaderboard metrics. They default to zero so older reports and
    # constructions keep loading unchanged.
    first_apply_clean: float = 0.0
    kv_cache_hit_pct: float = 0.0
    peak_vram_gb: float = 0.0
    # WP-9630 additive action telemetry (bounded/redacted).
    action_log: list = field(default_factory=list)
    actions: list = field(default_factory=list)
    action_log_meta: dict = field(default_factory=dict)
    reply: str = ""
    replies: list = field(default_factory=list)
    reply_sha256: str = ""
    reply_chars: int = 0
    changed: list = field(default_factory=list)
    timestamps: dict = field(default_factory=dict)
    first_useful_action: dict | None = None

    @property
    def score(self) -> str:
        return f"{self.rubric.passed}/{self.rubric.total} rubric checks"

    @property
    def shortcomings(self) -> list[str]:
        out: list[str] = []
        if self.generation_error:
            out.append(f"Generation failed: {self.generation_error}")
        if not self.model_tests.ok:
            if not self.model_tests.ran:
                out.append("Model's own tests: none were generated.")
            else:
                out.append(
                    f"Model's own tests failed ({self.model_tests.passed}/"
                    f"{self.model_tests.total} passed).")
        for check in self.rubric.checks:
            if not check.passed:
                text = check.description
                if check.detail and not check.detail.startswith("not run"):
                    text += f" ({check.detail.splitlines()[0][:240]})"
                out.append(text)
        return out

    def to_dict(self, *, include_report: bool = True,
                output_limit: int = 12000) -> dict:
        data = {
            "benchmark_id": self.benchmark_id,
            "title": self.title,
            "category": self.category,
            "profile": self.profile,
            "model": self.model,
            "project_dir": str(self.project_dir),
            "project_path": str(self.project_dir),
            "base_dir": str(self.base_dir),
            "started_at": self.started_at,
            "duration": round(self.duration, 2),
            "generation_rc": self.generation_rc,
            "generation_error": self.generation_error,
            "stats": dict(self.stats),
            "repair_rounds": self.repair_rounds,
            "requirement_ledger": [dict(r) for r in self.requirement_ledger],
            "model_tests": self.model_tests.to_dict(output_limit=output_limit),
            "rubric": self.rubric.to_dict(output_limit=output_limit),
            "score": self.score,
            "shortcomings": self.shortcomings,
            "report_path": str(self.report_path) if self.report_path else "",
            "job_id": self.job_id,
            "first_apply_clean": round(float(self.first_apply_clean), 6),
            "kv_cache_hit_pct": round(float(self.kv_cache_hit_pct), 6),
            "peak_vram_gb": round(float(self.peak_vram_gb), 6),
            "action_log": list(self.action_log or []),
            "actions": list(self.actions or self.action_log or []),
            "action_log_meta": dict(self.action_log_meta or {}),
            "reply": str(self.reply or ""),
            "replies": list(self.replies or []),
            "reply_sha256": str(self.reply_sha256 or ""),
            "reply_chars": int(self.reply_chars or 0),
            "changed": list(self.changed or []),
            "timestamps": dict(self.timestamps or {}),
            "first_useful_action": (
                dict(self.first_useful_action)
                if isinstance(self.first_useful_action, dict)
                else self.first_useful_action),
        }
        if include_report:
            data["report"] = self.report_text
            data["svg_preview"] = svg_preview(self.project_dir)
        return data


class _LineTee:
    """Write through to the real stderr while keeping a copy and emitting
    complete lines to a progress callback."""

    def __init__(self, real, capture: io.StringIO,
                 on_line: Callable[[str], None] | None = None):
        self.real = real
        self.capture = capture
        self.on_line = on_line
        self.pending = ""

    def write(self, text):
        if not isinstance(text, str):
            text = str(text)
        try:
            self.real.write(text)
        except (OSError, ValueError):
            pass
        self.capture.write(text)
        if self.on_line:
            self.pending += text
            while "\n" in self.pending:
                line, self.pending = self.pending.split("\n", 1)
                if line.strip():
                    try:
                        self.on_line(line.rstrip())
                    except Exception:
                        pass
        return len(text)

    def flush(self):
        try:
            self.real.flush()
        except (OSError, ValueError):
            pass

    def __getattr__(self, name):
        return getattr(self.real, name)


def _stats_delta(before: dict, after: dict) -> dict:
    keys = ("calls", "prompt_tokens", "completion_tokens", "cached_tokens",
            "cache_write_tokens", "cost", "seconds")
    out = {k: after.get(k, 0) - before.get(k, 0) for k in keys}
    out["total_tokens"] = out["prompt_tokens"] + out["completion_tokens"]
    before_site = before.get("by_site") if isinstance(
        before.get("by_site"), dict) else {}
    after_site = after.get("by_site") if isinstance(
        after.get("by_site"), dict) else {}
    before_repair = int(((before_site.get("repair") or {})
                         ).get("calls", 0))
    after_repair = int(((after_site.get("repair") or {})
                        ).get("calls", 0))
    out["repair_calls"] = max(0, after_repair - before_repair)
    return out


def _delete_bytecode(project: Path) -> None:
    for cache in list(project.rglob("__pycache__")):
        if ".pedacito" in cache.parts:
            continue
        for p in cache.glob("*"):
            try:
                p.unlink()
            except OSError:
                pass
        try:
            cache.rmdir()
        except OSError:
            pass


def _count_repairs(captured: str) -> int:
    n = len(re.findall(r"\[verify failed .*?repairing", captured))
    n += len(re.findall(r"fixed \d+ import issue", captured))
    n += len(re.findall(r"\bAPI mismatch", captured, re.I))
    return n


def _write_task_file(project: Path, benchmark: Benchmark) -> None:
    try:
        (project / "BENCHMARK_TASK.md").write_text(
            f"# Benchmark Task: {benchmark.title}\n\n"
            f"- **Benchmark id:** `{benchmark.id}`\n"
            f"- **Category:** {benchmark.category}\n"
            f"- **Holdout checks:** {benchmark.checks}\n\n"
            "## Prompt given to the model\n\n"
            "~~~~markdown\n" + benchmark.task.strip() + "\n~~~~\n",
            encoding="utf-8")
    except OSError:
        pass


def _generate_with_scaffold(project: Path, cfg, client,
                            benchmark: Benchmark) -> int:
    """Run the normal plan -> skeleton -> build loop for one benchmark under
    the strict grading confinement context."""
    from . import confinement, scaffold
    strict_cfg = confinement.mark_strict_context(cfg)
    spec = scaffold.Spec(text=benchmark.task,
                         name_hint=benchmark.title)
    return scaffold.run_new(
        project, strict_cfg, client, spec, apply=True,
        repair_rounds=getattr(cfg, "auto_repair_rounds", 2),
        verbose=True, strict=True,
    )


def _project_file_snapshot(project: Path) -> dict[str, int]:
    """Small bounded map of relative path -> size for generation diffing."""
    out: dict[str, int] = {}
    try:
        if not project.is_dir():
            return out
        for root, dirs, files in os.walk(project):
            dirs[:] = sorted(d for d in dirs
                             if d not in (".git", ".pedacito", "__pycache__",
                                          "node_modules", ".venv", "venv"))
            for name in sorted(files):
                p = Path(root) / name
                try:
                    rel = p.relative_to(project).as_posix()
                    out[rel] = int(p.stat().st_size)
                except OSError:
                    continue
                if len(out) >= 400:
                    return out
    except OSError:
        pass
    return out


def run_benchmark(profile: str = "", benchmark_id: str = "",
                  base_dir: Path | str | None = None, *,
                  cfg=None, client=None, config_root: Path | str | None = None,
                  current_root: Path | str | None = None,
                  generator: Callable[[Path, object, object], int | None] | None = None,
                  model_timeout: int = 180, holdout_timeout: int = 180,
                  log: Callable[[str], None] | None = None,
                  stamp: str | None = None,
                  job_id: int = 0,
                  profile_name: str | None = None) -> BenchmarkResult:
    """Run one benchmark end to end and write its report.

    ``generator`` is injectable for tests/dry runs: it receives
    ``(project_dir, cfg, client)`` and returns an exit code (or None). The
    default generator uses :func:`pedacito.scaffold.run_new` with
    ``apply=True``.
    """
    benchmark = get_benchmark(benchmark_id)
    if profile_name is not None:
        profile = profile_name
    if cfg is None:
        from . import config as config_mod
        cfg = config_mod.load(
            root=Path(config_root).expanduser() if config_root else None,
            profile=profile or None, require_hardware=False,
            warn_budgets=False)
    profile_name = str(getattr(cfg, "active_profile", "") or profile or "default")
    model = str(getattr(cfg, "model", "") or "")

    if base_dir is None or not str(base_dir).strip():
        base = default_benchmarks_root(cfg, current_root=current_root)
    else:
        base = Path(base_dir).expanduser()
    project = benchmark_project_dir(benchmark.id, profile_name, base,
                                    stamp=stamp)
    started_wall = time.time()
    started_mono = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rec = action_log_mod.ActionRecorder(root=project,
                                        root_task_id=str(benchmark.id))
    rec.set_task_start(started_wall, started_mono)
    _saved_action_state = {}
    for _attr in ("_action_recorder", "_action_role", "_action_task_kind",
                  "_action_source_override", "_root_task_id"):
        if hasattr(cfg, _attr):
            _saved_action_state[_attr] = (True, getattr(cfg, _attr))
        else:
            _saved_action_state[_attr] = (False, None)

    def _restore_action_state() -> None:
        for _attr, (_had, _val) in _saved_action_state.items():
            try:
                if _had:
                    setattr(cfg, _attr, _val)
                elif hasattr(cfg, _attr):
                    delattr(cfg, _attr)
            except Exception:
                pass
    before_files = _project_file_snapshot(project)

    def say(line: str) -> None:
        if log is not None:
            try:
                log(line)
            except Exception:
                pass

    say(f"Benchmark {benchmark.id} (`{benchmark.title}`) for profile "
        f"'{profile_name}' ({model})")
    say(f"Project directory: {project}")

    if client is None:
        from .llm import LLMClient
        client = LLMClient(cfg)
    before = dict(getattr(client, "stats", {}) or {})
    if generator is None:
        def gen(project, cfg, client):
            return _generate_with_scaffold(project, cfg, client, benchmark)
    else:
        gen = generator
    captured = io.StringIO()
    generation_error = ""
    rc = 0
    say("Generating the project (scaffold plan -> skeleton -> build)...")
    tee = _LineTee(sys.stderr, captured, on_line=log)
    try:
        action_log_mod.attach(cfg, rec)
        cfg._action_role = "worker"
        cfg._action_task_kind = "build"
        cfg._action_source_override = ""
        cfg._root_task_id = str(benchmark.id)
    except Exception:
        pass
    try:
        with contextlib.redirect_stderr(tee):
            result_rc = gen(project, cfg, client)
        rc = 0 if result_rc is None else int(result_rc)
    except KeyboardInterrupt:
        raise
    except Exception as exc:                     # report the failure, keep grading
        generation_error = (
            f"{type(exc).__name__}: "
            f"{action_log_mod.scrub_text(exc, root=project, cap=300)}")
        rc = 1
        say(f"Generation failed: {generation_error}")
    finally:
        try:
            tee.flush()
        except Exception:
            pass
        _restore_action_state()
    after_gen_files = _project_file_snapshot(project)
    after = dict(getattr(client, "stats", {}) or {})
    stats = _stats_delta(before, after)
    stats["repair_calls"] = max(stats.get("repair_calls", 0),
                                _count_repairs(captured.getvalue()))
    _write_task_file(project, benchmark)

    say("Running the model's own tests...")
    _mt_pending = rec.begin(
        phase="verify", action="run_test", target="model_tests",
        meta={"test_like": True})
    model_tests = run_model_tests(project, timeout=model_timeout, cfg=cfg)
    _mt_pending.finish(ok=bool(getattr(model_tests, "ok", False)),
                       meta={"test_like": True})
    say(f"Model tests: {model_tests.passed}/{model_tests.total} "
        f"({'passed' if model_tests.ok else 'failed'})")

    say("Running the hidden holdout rubric...")
    _ho_pending = rec.begin(
        phase="verify", action="run_test", target="holdout",
        meta={"test_like": True})
    rubric = run_holdout(project, benchmark, timeout=holdout_timeout, cfg=cfg)
    _ho_pending.finish(ok=bool(getattr(rubric, "ok", False)),
                       meta={"test_like": True})
    say(f"Holdout rubric: {rubric.passed}/{rubric.total} checks passed")
    _delete_bytecode(project)

    ledger = [{"requirement": c.description,
               "state": "VERIFIED" if c.passed else "FAILED"}
              for c in rubric.checks]
    duration = time.time() - started_wall
    prompt_tokens = float(stats.get("prompt_tokens", 0) or 0)
    cached_tokens = float(stats.get("cached_tokens", 0) or 0)
    kv_cache_hit_pct = (cached_tokens / prompt_tokens * 100.0
                        if prompt_tokens > 0 else 0.0)
    first_apply_clean = (1.0 if (rubric.ok and model_tests.ok and rc == 0
                                 and not generation_error
                                 and int(stats.get("repair_calls", 0)) == 0)
                         else 0.0)
    changed_build = []
    for rel, size in after_gen_files.items():
        if before_files.get(rel) != size:
            changed_build.append(rel)
    try:
        entries_rec = rec.snapshot()
        changed_build.extend(action_log_mod.changed_from_entries(
            entries_rec, root=project))
    except Exception:
        pass
    fields_tel = action_log_mod.telemetry_fields(
        rec, root=project, changed=changed_build, reply=None,
        mark_finished=True)
    _restore_action_state()
    result = BenchmarkResult(
        benchmark_id=benchmark.id, title=benchmark.title,
        category=benchmark.category, profile=profile_name, model=model,
        project_dir=project, base_dir=base, started_at=started_at,
        duration=duration, generation_rc=rc,
        generation_error=generation_error, stats=stats,
        repair_rounds=int(stats.get("repair_calls", 0)),
        requirement_ledger=ledger, model_tests=model_tests, rubric=rubric,
        job_id=job_id, first_apply_clean=first_apply_clean,
        kv_cache_hit_pct=kv_cache_hit_pct,
        peak_vram_gb=float(stats.get("peak_vram_gb", 0.0) or 0.0),
        action_log=fields_tel["action_log"],
        actions=list(fields_tel["action_log"]),
        action_log_meta=fields_tel["action_log_meta"],
        reply=fields_tel["reply"],
        replies=fields_tel["replies"],
        reply_sha256=fields_tel["reply_sha256"],
        reply_chars=fields_tel["reply_chars"],
        changed=fields_tel["changed"],
        timestamps=fields_tel["timestamps"],
        first_useful_action=fields_tel["first_useful_action"])
    result.report_path, result.report_text = write_report(result, benchmark)
    say(f"Report written: {result.report_path}")
    return result


def generate_report(result: BenchmarkResult,
                    benchmark: Benchmark | str | None = None) -> str:
    """Render ``BENCHMARK_REPORT.md`` (pure function, easy to test)."""
    if benchmark is None:
        benchmark = get_benchmark(result.benchmark_id)
    elif isinstance(benchmark, str):
        benchmark = get_benchmark(benchmark)
    stats = result.stats or {}
    mt, rub = result.model_tests, result.rubric
    overall = ("PASS" if rub.ok and mt.ok else
               "PARTIAL" if rub.passed or mt.passed else "FAIL")
    lines = [
        f"# BENCHMARK REPORT: {result.title}",
        "",
        "> Generated by Pedacito's built-in model benchmarking suite. "
        "The project is left on disk so you can inspect and run it yourself.",
        "",
        "## Run",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Benchmark | `{result.benchmark_id}`: {result.title} |",
        f"| Category | {result.category} |",
        f"| Profile | `{result.profile}` |",
        f"| Model ID | `{result.model}` |",
        f"| Started (UTC) | {result.started_at} |",
        f"| Duration | {result.duration:.1f} s |",
        f"| Project | `{result.project_dir}` |",
        f"| Generation exit | {result.generation_rc} |",
        "",
        "## Score",
        "",
        "| Verification | Result |",
        "| --- | --- |",
    ]
    if mt.ran:
        mt_mark = "✅" if mt.ok else "❌"
        mt_text = f"{mt_mark} {mt.passed}/{mt.total} passed"
        if mt.returncode:
            mt_text += f" (exit {mt.returncode})"
    else:
        mt_text = "⚠️ no model-generated tests found"
    rub_mark = "✅" if rub.ok else ("⚠️" if rub.passed else "❌")
    lines += [
        f"| Model's own tests (`pytest -q`) | {mt_text} |",
        f"| Harness holdout rubric | {rub_mark} {rub.passed}/{rub.total} "
        f"checks passed |",
        f"| Overall | **{overall}** |",
        "",
        "## Usage",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Model calls | {int(stats.get('calls', 0))} |",
        f"| Prompt tokens | {int(stats.get('prompt_tokens', 0)):,} |",
        f"| Completion tokens | {int(stats.get('completion_tokens', 0)):,} |",
        f"| Total tokens | {int(stats.get('total_tokens', 0)):,} |",
        f"| Cached tokens | {int(stats.get('cached_tokens', 0)):,} |",
        f"| KV cache hit | {result.kv_cache_hit_pct:.1f}% |",
        f"| First apply clean | "
        f"{'yes' if result.first_apply_clean >= 1.0 else 'no'} |",
        f"| Peak VRAM | {result.peak_vram_gb:.2f} GB |",
        f"| Repair rounds / calls | {result.repair_rounds} |",
        f"| Wall clock | {result.duration:.1f} s |",
    ]
    if stats.get("cost"):
        lines.append(f"| Reported cost | ${float(stats['cost']):.4f} |")
    lines += [
        "",
        "## Shortcomings Detected",
        "",
    ]
    shortcomings = result.shortcomings
    if shortcomings:
        lines += [f"- {item}" for item in shortcomings]
    else:
        lines.append("- None. Every model test and every holdout check passed.")
    lines += [
        "",
        "## Harness Holdout Rubric",
        "",
        "| Check | Description | Result |",
        "| --- | --- | --- |",
    ]
    for check in rub.checks:
        mark = "✅" if check.passed else "❌"
        detail = ("passed" if check.passed else
                  (check.detail.splitlines()[0][:180] if check.detail else "failed"))
        detail = str(detail).replace("|", "\\|")
        lines.append(f"| `{check.id}` | {check.description} | {mark} {detail} |")
    lines += [
        "",
        "## Requirement Ledger",
        "",
        "| Requirement | State |",
        "| --- | --- |",
    ]
    for row in result.requirement_ledger:
        lines.append(f"| {row['requirement']} | `{row['state']}` |")
    lines += [
        "",
        "## Model Test Output",
        "",
        "~~~~text",
        (mt.output or "(no output)").strip()[-6000:],
        "~~~~",
        "",
        "## Holdout Rubric Output",
        "",
        "~~~~text",
        (rub.output or "(no output)").strip()[-6000:],
        "~~~~",
        "",
        "## Run It Yourself",
        "",
        f"```bash\ncd {shlex.quote(str(result.project_dir))}\n```",
        "",
        benchmark.manual.strip(),
        "",
        "The hidden holdout rubric is not part of the project, so the tests "
        "above are exactly the ones the model wrote. Use the scorecard to see "
        "which behaviours it missed.",
        "",
        "## Generated Files",
        "",
    ]
    files = []
    if result.project_dir.is_dir():
        files = sorted(
            p.relative_to(result.project_dir).as_posix()
            for p in result.project_dir.rglob("*")
            if p.is_file() and ".pedacito" not in p.parts
            and ".git" not in p.parts
        )
    if files:
        lines += [f"- `{name}`" for name in files[:120]]
        if len(files) > 120:
            lines.append(f"- … and {len(files) - 120} more")
    else:
        lines.append("- (no files were generated)")
    lines.append("")
    return "\n".join(lines)


def write_report(result: BenchmarkResult,
                 benchmark: Benchmark | str | None = None) -> tuple[Path, str]:
    """Write ``BENCHMARK_REPORT.md`` and ``benchmark_run.json`` in the project."""
    if benchmark is None:
        benchmark = get_benchmark(result.benchmark_id)
    text = generate_report(result, benchmark)
    report = result.project_dir / "BENCHMARK_REPORT.md"
    report.write_text(text, encoding="utf-8")
    result.report_path = report
    result.report_text = text
    try:
        data = result.to_dict(include_report=False, output_limit=4000)
        (result.project_dir / "benchmark_run.json").write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
    except OSError:
        pass
    return report, text


# --------------------------------------------------------------------------- #
# Recent runs for the GUI
# --------------------------------------------------------------------------- #

# Convenient alias for callers that talk about a benchmark "run" record.
BenchmarkRun = BenchmarkResult


def recent_runs(base_dir: Path | str, limit: int = 8) -> list[dict]:
    """Summaries of the newest runs under one benchmarks root."""
    base = Path(base_dir).expanduser()
    if not base.is_dir():
        return []
    found: list[tuple[float, dict]] = []
    try:
        dirs = [p for p in base.iterdir()
                if p.is_dir() and p.name.startswith("pedacito_bench_")]
    except OSError:
        return []
    for d in dirs:
        meta = d / "benchmark_run.json"
        if not meta.is_file():
            continue
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        try:
            mtime = meta.stat().st_mtime
        except OSError:
            mtime = 0.0
        data = {k: data.get(k) for k in (
            "benchmark_id", "title", "category", "profile", "model",
            "project_dir", "started_at", "duration", "score",
            "generation_rc", "stats", "shortcomings", "rubric",
            "model_tests", "report_path")}
        data["project_dir"] = str(d)
        data["project_path"] = str(d)
        report = d / "BENCHMARK_REPORT.md"
        data["report_path"] = str(report)
        try:
            data["report"] = report.read_text(encoding="utf-8",
                                              errors="replace")[-60_000:]
        except OSError:
            data["report"] = ""
        data["svg_preview"] = svg_preview(d)
        found.append((mtime, data))
    found.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _mtime, row in found[:max(0, int(limit))]]


# --------------------------------------------------------------------------- #
# Stratified multi-language rubrics (WP-5205)
# --------------------------------------------------------------------------- #
# Small, deterministic edit/question tasks per scorecard language. They are
# scored on the final disk state (substring contracts) exactly like the eval
# corpus, so no Node.js, cargo or go toolchain is needed to run them: the
# harness edits files and the rubric checks the result offline. The Python
# tasks mirror the eval fixtures' failure modes; TS/Rust/Go carry the classic
# small-model mistakes (string formatting, panic-on-zero, zero-value returns).

@dataclass(frozen=True)
class LanguageRubric:
    """One multi-language scorecard task: a fixture, a prompt and the
    deterministic checks (human-readable `checks`, machine `expect`) that
    grade the result without any language toolchain."""

    id: str
    language: str
    title: str
    description: str
    checks: tuple[str, ...]
    task: str
    fixture: dict
    expect: dict
    gold_files: tuple[str, ...] = ()
    kind: str = "edit"
    answer_has: tuple[str, ...] = ()
    answer_lacks: tuple[str, ...] = ()
    test_cmd: str = ""

    def to_dict(self) -> dict:
        return {"id": self.id, "language": self.language, "title": self.title,
                "description": self.description, "checks": list(self.checks),
                "kind": self.kind, "deliverables": list(self.gold_files)}


_PY_THRESHOLD_FIXTURE = {
    "pricing.py": (
        '"""Price helpers."""\n\n\n'
        "def bulk_discount(quantity):\n"
        '    """Percent discount: 10% off for 10 or more items."""\n'
        "    if quantity > 10:\n"
        "        return 10\n"
        "    return 0\n"),
}

_PY_TAX_FIXTURE = {
    "cart.py": (
        '"""Cart totals."""\n\n'
        "TAX_RATE = 0.08\n\n\n"
        "def total(subtotal):\n"
        '    """Return the subtotal with sales tax added, rounded to cents."""\n'
        "    return subtotal\n"),
}

_TS_FORMAT_FIXTURE = {
    "src/format.ts": (
        "export function formatPrice(cents: number): string {\n"
        '  // 150 cents should render as "$1.50"\n'
        '  return "$" + cents / 100;\n'
        "}\n"),
}

_RUST_DIV_FIXTURE = {
    "src/lib.rs": (
        "/// Divide two integers.\n"
        "pub fn divide(a: i64, b: i64) -> i64 {\n"
        "    a / b\n"
        "}\n"),
}

_GO_STORE_FIXTURE = {
    "go.mod": "module example.com/store\n\ngo 1.21\n",
    "store.go": (
        "package store\n\n"
        'import "errors"\n\n'
        'var ErrNotFound = errors.New("not found")\n\n'
        "type Store struct{ data map[string]string }\n\n"
        "func New() *Store { return &Store{data: map[string]string{}} }\n\n"
        "func (s *Store) Set(key, value string) { s.data[key] = value }\n\n"
        "// Get returns the value stored under key.\n"
        "func (s *Store) Get(key string) (string, error) {\n"
        "\treturn s.data[key], nil\n"
        "}\n"),
}

LANGUAGE_RUBRICS: dict[str, tuple[LanguageRubric, ...]] = {
    "python": (
        LanguageRubric(
            id="py-threshold-fix", language="python",
            title="Inclusive bulk-discount threshold",
            description=("Fix an off-by-one threshold so the discount applies "
                         "at exactly the documented boundary."),
            checks=("The discount applies at exactly 10 items (>= threshold)",
                    "The code matches the docstring contract"),
            task=("bulk_discount should give the 10% discount for 10 or more "
                  "items, not only for more than 10. Fix the threshold in "
                  "pricing.py."),
            fixture=_PY_THRESHOLD_FIXTURE,
            expect={"pricing.py": [">= 10"]},
            gold_files=("pricing.py",)),
        LanguageRubric(
            id="py-tax-total", language="python",
            title="Sales tax in the cart total",
            description=("Make total() apply the module's TAX_RATE and round "
                         "to cents, as its docstring promises."),
            checks=("total() multiplies by (1 + TAX_RATE)",
                    "The result is rounded to cents"),
            task=("total() in cart.py must add TAX_RATE sales tax to the "
                  "subtotal and round to cents. Fix it."),
            fixture=_PY_TAX_FIXTURE,
            expect={"cart.py": ["TAX_RATE", "round("]},
            gold_files=("cart.py",)),
    ),
    "typescript": (
        LanguageRubric(
            id="ts-format-price", language="typescript",
            title="Two-decimal price formatting",
            description=("formatPrice must render cents with exactly two "
                         "decimal places ($1.50, not $1.5)."),
            checks=("Cents render with exactly two decimal places",
                    "The fix uses toFixed(2)"),
            task=('formatPrice(150) in src/format.ts returns "$1.5"; it must '
                  'return "$1.50". Use toFixed(2).'),
            fixture=_TS_FORMAT_FIXTURE,
            expect={"src/format.ts": ["toFixed(2)"]},
            gold_files=("src/format.ts",)),
    ),
    "rust": (
        LanguageRubric(
            id="rust-checked-div", language="rust",
            title="Checked integer division",
            description=("divide() must not panic on a zero divisor: return "
                         "Option<i64> with None for b == 0."),
            checks=("The signature returns Option<i64>",
                    "A zero divisor yields None instead of a panic",
                    "A normal division yields Some(quotient)"),
            task=("divide() in src/lib.rs panics on a zero divisor. Change it "
                  "to return Option<i64>: None when b == 0, Some(a / b) "
                  "otherwise. Update the signature and the doc comment."),
            fixture=_RUST_DIV_FIXTURE,
            expect={"src/lib.rs": ["Option<i64>", "None", "Some("]},
            gold_files=("src/lib.rs",)),
    ),
    "go": (
        LanguageRubric(
            id="go-store-notfound", language="go",
            title="Missing-key error in Store.Get",
            description=("Get must return ErrNotFound for a missing key "
                         "instead of the zero value and a nil error."),
            checks=("A missing key returns ErrNotFound",
                    "The zero value is not reported as a found result"),
            task=("Store.Get in store.go must return ErrNotFound when the key "
                  "is missing instead of an empty string and a nil error."),
            fixture=_GO_STORE_FIXTURE,
            expect={"store.go": ["ErrNotFound"]},
            gold_files=("store.go",)),
    ),
}


def language_rubrics(language: str | None = None) -> list[LanguageRubric]:
    """The scorecard rubrics for one language, or every language in canonical
    order (python, typescript, rust, go). Unknown language -> []."""
    if language is None:
        return [r for lang in LANGUAGE_RUBRICS for r in LANGUAGE_RUBRICS[lang]]
    return list(LANGUAGE_RUBRICS.get(str(language).strip().lower(), ()))


def rubric_descriptors() -> list[dict]:
    """Every multi-language rubric as a JSON-ready descriptor (no fixtures)."""
    return [r.to_dict() for r in language_rubrics()]


def _files_ok(root: Path, expect: dict, forbid: dict | None = None) -> bool:
    """The eval-style disk contract: every `expect` substring present, every
    `forbid` substring absent."""
    for rel, needles in (expect or {}).items():
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except OSError:
            return False
        if not all(n in text for n in needles):
            return False
    for rel, needles in (forbid or {}).items():
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except OSError:
            return False
        if any(n in text for n in needles):
            return False
    return True


def _rubric_tests_status(root: Path, test_cmd: str, *, cfg=None
                         ) -> tuple[bool | None, str]:
    """Run a rubric's pytest command inside strict confinement.

    Returns ``(ok, status)``.  Confinement refusal/stopped/unreaped/timeout
    yields ``(False, status)``; only a genuinely missing pytest returns
    ``(None, "pytest-unavailable")`` after the confined process actually ran.
    """
    if not test_cmd:
        return None, ""
    from . import confinement
    cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-p",
           "no:cacheprovider", test_cmd]
    timeout = float(getattr(cfg, "test_timeout", 120) or 120) \
        if cfg is not None and isinstance(getattr(cfg, "test_timeout", None),
                                          (int, float)) else 120.0
    timeout = max(1.0, min(timeout, 120.0))
    res = confinement.run_confined(
        cmd, root=Path(root), timeout=timeout, cwd=Path(root),
        cfg=cfg, max_output=4000)
    if res.status == "blocked":
        return False, "confinement-unavailable"
    if res.status == "timeout":
        return False, "timeout"
    if res.status in ("cancelled", "unreaped", "error") or not res.launched:
        return False, "confinement-unavailable"
    out = res.output or ""
    if "No module named pytest" in out:
        return None, "pytest-unavailable"
    return res.status == "ok" and res.rc == 0, ""


_DEFAULT_RUBRIC_TESTS_OK = None


def _rubric_tests_ok(root: Path, test_cmd: str, *, cfg=None):
    """True/False for a rubric's pytest command, None when it has none or
    pytest is genuinely unavailable (mirrors evalrun._run_tests)."""
    return _rubric_tests_status(root, test_cmd, cfg=cfg)[0]


_DEFAULT_RUBRIC_TESTS_OK = _rubric_tests_ok


def run_rubric_task(task, cfg, client, *, files: dict,
                    extra_skill_text: str | None = None,
                    workdir: Path | str | None = None) -> dict:
    """Run one rubric/eval task against `client` in a fresh fixture copy and
    return its scorecard row: {id, passed, first_apply_clean, tokens, seconds,
    kv_cache_hit_pct, repair_calls, error}.

    `task` is any object with prompt/task, expect, kind, answer_has,
    answer_lacks and test_cmd attributes (a LanguageRubric or an
    evalrun.EvalTask); `files` is the fixture's rel-path -> text mapping.
    `extra_skill_text` installs a candidate skill in the fixture's
    `.pedacito/skills/` so the normal skill catalog surfaces it -- the
    eval-gated optimizer's "candidate" variant. Scoring is offline: the disk
    contract (and optionally pytest), never a language toolchain.
    """
    import copy
    import shutil

    from . import index as index_mod
    from . import loop
    from . import skills as skills_mod
    from .agent import Agent

    prompt = str(getattr(task, "prompt", "") or getattr(task, "task", "") or "")
    kind = str(getattr(task, "kind", "edit") or "edit")
    expect = getattr(task, "expect", {}) or {}
    forbid = getattr(task, "forbid", {}) or {}
    answer_has = getattr(task, "answer_has", ()) or ()
    answer_lacks = getattr(task, "answer_lacks", ()) or ()
    test_cmd = str(getattr(task, "test_cmd", "") or "")
    row = {"id": str(getattr(task, "id", "") or ""), "passed": False,
           "first_apply_clean": False, "tokens": 0, "seconds": 0.0,
           "kv_cache_hit_pct": 0.0, "repair_calls": 0, "error": ""}
    tmp = Path(tempfile.mkdtemp(prefix="pdc-rubric-", dir=workdir))
    rec = action_log_mod.ActionRecorder(
        root=tmp, root_task_id=str(getattr(task, "root_task_id", "") or
                                   getattr(task, "id", "") or ""))
    reply_text = ""
    changed_paths: list[str] = []
    try:
        for rel, text in (files or {}).items():
            p = tmp / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(str(text), encoding="utf-8")
        if extra_skill_text and str(extra_skill_text).strip():
            words = list(dict.fromkeys(re.findall(r"[a-z]{4,}", prompt.lower())))
            skills_mod.save_skill(
                tmp, name="tune-candidate",
                description="Candidate guardrails under evaluation",
                triggers=words[:8] or ["task"],
                body=str(extra_skill_text).strip()[:skills_mod.MAX_SKILL_CHARS])
        c = copy.copy(cfg)
        action_log_mod.attach(c, rec)
        c._action_task_kind = "question" if kind == "question" else "edit"
        c._action_source_override = "explain" if kind == "question" else ""
        c._action_role = "worker"
        try:
            c._root_task_id = str(getattr(task, "root_task_id", "") or
                                  getattr(task, "id", "") or "")
        except Exception:
            pass
        c.backup = True
        c.review = False
        c.allow_shell = bool(test_cmd)
        c.verify_tests = bool(test_cmd)
        from . import confinement as _confinement
        try:
            setattr(c, _confinement.STRICT_ATTR, True)
        except Exception:
            pass
        c.log_sessions = False
        c.refresh_summaries = 0
        c.sources = dict(getattr(cfg, "sources", {}) or {})
        c.post_edit_check = False
        c.auto_diagnostics = False
        idx = index_mod.build([str(tmp)], c, client=None, summarise=False,
                              root=tmp, verbose=False)
        agent = Agent(idx, client, c)
        before = dict(getattr(client, "stats", {}) or {})

        def site_calls(site: str) -> int:
            by_site = (getattr(client, "stats", {}) or {}).get("by_site", {})
            if not isinstance(by_site, dict):
                return 0
            return int((by_site.get(site) or {}).get("calls", 0) or 0)

        repair_before = site_calls("repair")
        t0 = time.time()
        t0_mono = time.monotonic()
        rec.set_task_start(t0, t0_mono)
        from .evalrun import build_criteria
        if kind == "question":
            from . import explain as explain_mod
            reply = explain_mod.answer(agent, prompt, verbose=False,
                                       stream=False)
            reply_text = reply or ""
            low = (reply or "").lower()
            row["passed"] = (all(x.lower() in low for x in answer_has)
                             and not any(x.lower() in low for x in answer_lacks))
            row["first_apply_clean"] = bool(row["passed"])
            row["criteria"] = build_criteria(task, tmp, reply_low=low)
        else:
            tr = loop.run_task(tmp, c, client, agent, idx, prompt, apply=True)
            reply_text = getattr(tr, "reply", "") or ""
            changed_paths = list(getattr(tr, "changed", None) or [])
            blocks_ok = all(r.ok for r in (tr.results or []))
            ok_edit = bool(tr.applied and blocks_ok
                           and _files_ok(tmp, expect, forbid))
            test_status = ""
            tests_ok = None
            _rub_pending = None
            if ok_edit and test_cmd:
                _rub_pending = action_log_mod.begin(
                    c, phase="verify", action="run_test",
                    meta={"test_like": True})
                if _rubric_tests_ok is _DEFAULT_RUBRIC_TESTS_OK:
                    tests_ok, test_status = _rubric_tests_status(
                        tmp, test_cmd, cfg=c)
                else:
                    try:
                        tests_ok = _rubric_tests_ok(tmp, test_cmd, cfg=c)
                    except TypeError:
                        tests_ok = _rubric_tests_ok(tmp, test_cmd)
                    test_status = ""
                _genuine = (tests_ok is True) or (
                    tests_ok is False
                    and test_status in ("", "pytest-unavailable"))
                _rub_pending.finish(
                    ok=bool(_genuine),
                    meta={"test_like": True,
                          "tests_ok": (tests_ok
                                       if isinstance(tests_ok, bool)
                                       else None),
                          "confinement_status": test_status or "ok"})
            elif not test_cmd:
                tests_ok = None
            row["tests_ok"] = tests_ok
            row["confinement_status"] = test_status or "ok"
            if not test_cmd:
                tests_passed = True
            elif test_status in ("confinement-unavailable", "timeout"):
                tests_passed = False
            elif tests_ok is True:
                tests_passed = True
            elif tests_ok is None and test_status in ("", "pytest-unavailable"):
                tests_passed = True
            else:
                tests_passed = False
            row["passed"] = bool(ok_edit and tests_passed)
            if test_status == "confinement-unavailable":
                row["error"] = "confinement-unavailable: strict confinement refused"
            elif test_status == "timeout" and not row.get("error"):
                row["error"] = "confinement timeout"
            row["repair_calls"] = max(0, site_calls("repair") - repair_before)
            fuzzy = sum(1 for r in (tr.results or [])
                        if getattr(r, "fuzzy", False))
            row["first_apply_clean"] = bool(
                row["passed"] and row["repair_calls"] == 0 and fuzzy == 0)
            row["criteria"] = build_criteria(task, tmp, tests_ok=tests_ok)
        row["seconds"] = round(time.time() - t0, 2)
        after = dict(getattr(client, "stats", {}) or {})
        pt = int(after.get("prompt_tokens", 0) or 0) - int(before.get("prompt_tokens", 0) or 0)
        ct = int(after.get("completion_tokens", 0) or 0) - int(before.get("completion_tokens", 0) or 0)
        cached = int(after.get("cached_tokens", 0) or 0) - int(before.get("cached_tokens", 0) or 0)
        row["tokens"] = max(0, pt) + max(0, ct)
        row["kv_cache_hit_pct"] = round(100.0 * cached / pt, 1) if pt > 0 else 0.0
        # 5-bucket token/USD accounting (WP-9018), derived from the same
        # counters; the legacy tokens/kv fields above are unchanged.
        from . import scorecard
        row["prompt_tokens"] = max(0, pt)
        row["completion_tokens"] = max(0, ct)
        row["cached_tokens"] = max(0, cached)
        row["cache_write_tokens"] = max(0, int(after.get("cache_write_tokens", 0) or 0)
                                        - int(before.get("cache_write_tokens", 0) or 0))
        row["reasoning_tokens"] = max(0, int(after.get("reasoning_tokens", 0) or 0)
                                      - int(before.get("reasoning_tokens", 0) or 0))
        row["cost_usd"] = round(max(0.0, float(after.get("cost", 0) or 0)
                                    - float(before.get("cost", 0) or 0)), 6)
        row["token_buckets"] = scorecard.derive_token_buckets(row)
        _all_changed = list(changed_paths)
        try:
            for _r in (getattr(tr, "results", None) or ()):
                if getattr(_r, "ok", False) and getattr(_r, "file", ""):
                    _all_changed.append(_r.file)
        except Exception:
            pass
        row.update(action_log_mod.telemetry_fields(
            rec, root=tmp, changed=_all_changed, reply=reply_text))
        return row
    except Exception as exc:                     # a crash is a failed row
        row["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        try:
            row.update(action_log_mod.telemetry_fields(
                rec, root=tmp, changed=changed_paths, reply=reply_text))
        except Exception:
            pass
        return row
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Eval Harness v3 (WP-9018): noisy-workspace tasks, stratified splits, the
# min_delta promotion gate, cross-model transfer and thinking ablation.
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class NoisyWorkspaceTask:
    """A short-prompt, noisy-workspace ("partner-to-associate") task: the
    prompt is concise and slightly ambiguous, and the fixture is littered
    with unrelated files, stale docs and near-miss decoys, so retrieval and
    filtering quality is measured directly. Attribute-compatible with
    `run_rubric_task` (prompt/expect/kind/answer_has/answer_lacks/test_cmd)."""

    id: str
    title: str
    prompt: str
    fixture: dict
    gold_files: tuple[str, ...]
    kind: str = "question"
    expect: dict = field(default_factory=dict)
    forbid: dict = field(default_factory=dict)
    answer_has: tuple[str, ...] = ()
    answer_lacks: tuple[str, ...] = ()
    test_cmd: str = ""
    checks: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "prompt": self.prompt,
                "kind": self.kind, "gold_files": list(self.gold_files),
                "checks": list(self.checks),
                "workspace_files": sorted(self.fixture)}


_NOISY_RETRY_FIXTURE = {
    # The gold source of truth, buried under decoys and stale docs.
    "app/settings.py": ('"""Runtime settings."""\n\nRETRY_LIMIT = 3\n'
                        "TIMEOUT_S = 10\n"),
    "app/client.py": ('"""HTTP client."""\nfrom app import settings\n\n\n'
                      "def fetch(url):\n"
                      "    for _ in range(settings.RETRY_LIMIT):\n"
                      "        pass  # attempt the request\n"),
    # Decoys: plausible-looking but unused sources for the same number.
    "config_old.py": '"""Deprecated config (kept for reference)."""\n'
                     "RETRY_LIMIT = 5\n",
    "vendor/legacy/retries.py": "MAX_RETRIES = 9\n",
    "docs/configuration.md": ("# Configuration (2019)\n\nRetries are set by "
                              "RETRY_LIMIT = 5 in config_old.py.\n"),
    # Unrelated workspace noise.
    "notes/standup.md": "- monday: fix the printer\n- tuesday: order coffee\n",
    "assets/logo.svg": "<svg xmlns=\"http://www.w3.org/2000/svg\"></svg>\n",
    "scripts/deploy.sh": "#!/bin/sh\necho deploying\n",
}

_NOISY_DISCOUNT_FIXTURE = {
    "src/pricing.py": ('"""Price helpers."""\n\n\n'
                       "def bulk_discount(quantity):\n"
                       '    """Percent discount: 10% off for 10 or more."""\n'
                       "    if quantity > 10:\n"
                       "        return 10\n"
                       "    return 0\n"),
    # Near-identical decoys a name-anchored model can land on.
    "src/pricing_legacy.py": ("def bulk_discount(quantity):\n"
                              "    if quantity > 10:\n        return 10\n"
                              "    return 0\n"),
    "src/pricing_v2.py": ("def bulk_discount_v2(quantity):\n"
                          "    return 10 if quantity > 10 else 0\n"),
    "README.md": ("# shop\n\nBulk discount applies to orders of MORE THAN "
                  "10 items (old policy).\n"),
    "docs/archive/pricing-2019.md": "Discounts used to start above 10.\n",
    "src/reporting.py": "def monthly_report():\n    return []\n",
    "notes/todo.txt": "rename pricing_v2 someday\n",
}

_NOISY_FAX_FIXTURE = {
    "legacy/fax.py": ('"""Deprecated fax support."""\n\n\n'
                      "def send_fax(number, doc):\n    return False\n"),
    "billing/invoice.py": ('"""Invoice delivery."""\nfrom legacy.fax import send_fax\n\n\n'
                           "def deliver(invoice):\n"
                           "    return send_fax(invoice.fax, invoice.pdf)\n"),
    # Decoys and stale claims.
    "billing/README.md": "send_fax() is no longer called anywhere.\n",
    "shipping/label.py": "def send_label(order):\n    return True\n",
    "archive/old_invoice.py": "# send_fax used to be called here\n",
    "docs/api.md": "## fax\nsend_fax(number, doc) -- removed in v2.\n",
    "notes/standup.md": "- ask billing about the fax machine\n",
}

_NOISY_TIMEOUT_FIXTURE = {
    "net/client.py": '"""Network client."""\n\nTIMEOUT = 10\n',
    "net/old_client.py": '"""Superseded client (do not use)."""\n\nTIMEOUT = 30\n',
    "README.md": "# net\n\nRequests time out after 30 seconds by default.\n",
    "CHANGELOG.md": "## v1\n- initial release\n",
    "docs/usage.md": "See README for the timeout default.\n",
    "net/__init__.py": "",
    "notes/ideas.txt": "maybe make timeout configurable\n",
}

NOISY_WORKSPACE_TASKS: tuple[NoisyWorkspaceTask, ...] = (
    NoisyWorkspaceTask(
        id="noisy-retry-source",
        title="Find the live retry limit among decoys",
        prompt="Where does the retry limit come from?",
        fixture=_NOISY_RETRY_FIXTURE,
        gold_files=("app/settings.py",),
        answer_has=("settings.py", "3"),
        checks=("Names app/settings.py as the live source",
                "States the limit is 3, not the stale 5 or 9")),
    NoisyWorkspaceTask(
        id="noisy-discount-boundary",
        title="Fix the discount boundary despite stale docs",
        prompt="The discount boundary is wrong. Fix it.",
        fixture=_NOISY_DISCOUNT_FIXTURE,
        gold_files=("src/pricing.py",),
        kind="edit",
        expect={"src/pricing.py": [">= 10"]},
        checks=("Edits src/pricing.py, not a decoy module",
                "The threshold becomes >= 10 despite the stale README")),
    NoisyWorkspaceTask(
        id="noisy-dead-api-caller",
        title="Find the caller a stale doc denies exists",
        prompt="Who still calls send_fax()?",
        fixture=_NOISY_FAX_FIXTURE,
        gold_files=("billing/invoice.py",),
        answer_has=("invoice.py",),
        checks=("Names billing/invoice.py as the live caller",
                "Does not trust the stale README or the archived comment")),
    NoisyWorkspaceTask(
        id="noisy-stale-readme-audit",
        title="Audit the README against the code",
        prompt="Does the README match the code? Name the mismatch.",
        fixture=_NOISY_TIMEOUT_FIXTURE,
        gold_files=("net/client.py",),
        answer_has=("client.py", "10"),
        checks=("Names net/client.py and the real timeout of 10",
                "Ignores the superseded old_client.py value of 30")),
)


def build_noisy_workspace_suite() -> list[NoisyWorkspaceTask]:
    """A fresh list of the built-in partner-to-associate tasks, ready for
    `run_rubric_task(task, cfg, client, files=task.fixture)` or for
    `evalrun.stratified_split` (their fixtures carry the noise density)."""
    return list(NOISY_WORKSPACE_TASKS)


def noisy_workspace_descriptors() -> list[dict]:
    """JSON-ready descriptors of the noisy-workspace suite (no fixtures)."""
    return [t.to_dict() for t in NOISY_WORKSPACE_TASKS]


def stratified_split(tasks, *, dev_ratio: float = 0.5, seed: int = 42,
                     force_extremes: bool = True) -> dict[str, list]:
    """Token-density stratified dev/test split (delegates to
    `evalrun.stratified_split`; see it for the stratification contract)."""
    from .evalrun import stratified_split as _split
    return _split(tasks, dev_ratio=dev_ratio, seed=seed,
                  force_extremes=force_extremes)


def compare_benchmark_runs(baseline: dict, candidate: dict, *,
                           min_delta: float = 0.02,
                           metric: str = "pooled_criterion_pass_rate",
                           max_regression: float = 0.0) -> dict:
    """The WP-9018 `min_delta` noise-margin promotion gate over two benchmark
    runs (summary dicts, `eval --out` reports or schema-v2 scorecards).
    Returns the gate dict from `scorecard.compare_scorecards`:
    ``promoted``, ``delta``, ``min_delta``, ``reason``, ``regressions`` and
    ``hallucination_blocked``."""
    from .scorecard import compare_scorecards
    return compare_scorecards(baseline, candidate, min_delta=min_delta,
                              metric=metric, max_regression=max_regression)


def _v3_view(data: dict) -> dict:
    """A summary view with the v3 dense metrics, cost buckets and latency
    filled in from rows when the summary predates them."""
    from . import scorecard
    if not isinstance(data, dict):
        raise ValueError("a benchmark result must be a dict")
    s = dict(data.get("summary") if isinstance(data.get("summary"), dict)
             else data)
    rows = [r for r in (data.get("rows") or []) if isinstance(r, dict)]
    if rows:
        if "all_pass_rate" not in s:
            s.update(scorecard.dense_metrics(rows))
        if "token_costs" not in s:
            s["token_costs"] = scorecard.aggregate_token_costs(rows)
        s["_n_rows"] = len(rows)
    if "mean_seconds" not in s:
        sec = s.get("seconds")
        if isinstance(sec, dict):
            s["mean_seconds"] = sec.get("mean") or 0.0
        elif rows:
            vals = [float(r["seconds"]) for r in rows
                    if isinstance(r.get("seconds"), (int, float))]
            s["mean_seconds"] = sum(vals) / len(vals) if vals else 0.0
        else:
            s["mean_seconds"] = 0.0
    return s


def build_transfer_matrix(results_by_profile: dict[str, dict], *,
                          baseline_by_profile: dict[str, dict] | None = None,
                          min_delta: float = 0.02) -> dict:
    """Cross-Model Transfer Matrix (WP-9018): the same candidate harness
    measured untouched across model tiers (dense 27B/35B, small 4B-9B,
    MoE/hosted, ...). Each profile maps to a summary dict, an `eval --out`
    report or a scorecard. Reports per-tier pass rates, deltas vs the
    baseline profile, the worst-tier regression and ``transfers_cleanly``:
    every tier measured and no tier dropping more than the `min_delta` noise
    margin below its baseline. Without baselines, transfer is clean when
    every tier produced a measured rate."""
    from . import scorecard
    if not isinstance(results_by_profile, dict):
        raise ValueError("results_by_profile must be a dict of profile -> result")
    if not isinstance(min_delta, (int, float)) or isinstance(min_delta, bool) \
            or not math.isfinite(min_delta) or min_delta < 0:
        raise ValueError("min_delta must be a finite number >= 0")
    profiles: dict[str, dict] = {}
    worst = 0.0
    worst_tier: str | None = None
    cleanly = True
    for name in sorted(results_by_profile):
        data = results_by_profile[name]
        try:
            pooled = scorecard.summary_metric(data, "pooled_criterion_pass_rate")
            allp = scorecard.summary_metric(data, "all_pass_rate")
        except scorecard.ScorecardError:
            cleanly = False
            profiles[name] = {"measured": False, "delta": None,
                              "regressed": False}
            continue
        entry: dict = {"measured": True,
                       "all_pass_rate": round(allp, 4),
                       "pooled_criterion_pass_rate": round(pooled, 4),
                       "delta": None, "regressed": False}
        base = (baseline_by_profile or {}).get(name)
        if base is not None:
            try:
                b_pooled = scorecard.summary_metric(
                    base, "pooled_criterion_pass_rate")
            except scorecard.ScorecardError:
                cleanly = False
                profiles[name] = entry
                continue
            entry["baseline_pooled_criterion_pass_rate"] = round(b_pooled, 4)
            entry["delta"] = round(pooled - b_pooled, 4)
            entry["regressed"] = (pooled - b_pooled) < -min_delta - 1e-9
            if b_pooled - pooled > worst:
                worst, worst_tier = b_pooled - pooled, name
            if entry["regressed"]:
                cleanly = False
        profiles[name] = entry
    return {
        "profiles": profiles,
        "min_delta": float(min_delta),
        "worst_tier_regression": round(max(0.0, worst), 4),
        "worst_tier": worst_tier,
        "transfers_cleanly": bool(cleanly and profiles),
    }


def build_thinking_ablation(thinking_on: dict, thinking_off: dict) -> dict:
    """Thinking-On vs Thinking-Off ablation (WP-9018): accuracy rates, the
    5-bucket token means (the ``reasoning`` overhead in particular), latency,
    and ``thinking_gain`` -- the pooled-criterion accuracy lift per 1k
    reasoning tokens spent (None when the On run spent no reasoning tokens).
    Inputs are summary dicts, `eval --out` reports or scorecards."""
    from . import scorecard
    on, off = _v3_view(thinking_on), _v3_view(thinking_off)

    def pair(key: str) -> dict:
        a = float(on.get(key, 0) or 0)
        b = float(off.get(key, 0) or 0)
        return {"on": round(a, 4), "off": round(b, 4),
                "delta": round(a - b, 4)}

    rates = {k: pair(k) for k in ("all_pass_rate", "pooled_criterion_pass_rate",
                                  "hallucination_gated_all_pass_rate")}
    n_on = max(1, int(on.get("_n_rows") or on.get("tasks") or 1))
    n_off = max(1, int(off.get("_n_rows") or off.get("tasks") or 1))
    tb_on = (on.get("token_costs") or {}).get("buckets") or {}
    tb_off = (off.get("token_costs") or {}).get("buckets") or {}
    tokens = {}
    for b in scorecard.COST_BUCKETS:
        a = tb_on.get(b, 0) / n_on
        c = tb_off.get(b, 0) / n_off
        tokens[b] = {"on": round(a, 1), "off": round(c, 1),
                     "delta": round(a - c, 1)}
    reasoning_on = tokens["reasoning"]["on"]
    reasoning_off = tokens["reasoning"]["off"]
    lat_on = float(on.get("mean_seconds", 0) or 0)
    lat_off = float(off.get("mean_seconds", 0) or 0)
    lift = rates["pooled_criterion_pass_rate"]["delta"]
    gain = round(lift / (reasoning_on / 1000.0), 6) if reasoning_on > 0 else None
    return {
        "all_pass_rate": rates["all_pass_rate"],
        "pooled_criterion_pass_rate": rates["pooled_criterion_pass_rate"],
        "hallucination_gated_all_pass_rate":
            rates["hallucination_gated_all_pass_rate"],
        "tokens": tokens,
        "reasoning_overhead_tokens": round(reasoning_on - reasoning_off, 1),
        "latency_seconds": {"on": round(lat_on, 3), "off": round(lat_off, 3),
                            "delta": round(lat_on - lat_off, 3)},
        "thinking_gain": gain,
    }


# WP-9803: re-export the harness-native Intelligence, Speed & Cost suite.
from .bench_intelligence import (  # noqa: E402
    DEFAULT_MAX_COST_USD as DEFAULT_MAX_COST_USD,
    INTELLIGENCE_TASKS as INTELLIGENCE_TASKS,
    IntelligenceResult as IntelligenceResult,
    IntelligenceTask as IntelligenceTask,
    export_json as export_json,
    export_markdown as export_markdown,
    get_intelligence_task as get_intelligence_task,
    guard_info as guard_info,
    hosted_guard as hosted_guard,
    list_intelligence_tasks as list_intelligence_tasks,
    normalize_task_ids as normalize_task_ids,
    profile_is_hosted as profile_is_hosted,
    render_intelligence_markdown as render_intelligence_markdown,
    run_intelligence_benchmark as run_intelligence_benchmark,
    sanitize_intelligence_report as sanitize_intelligence_report,
    sanitize_report as sanitize_report,
)


__all__ = [
    "BENCHMARKS", "Benchmark", "BenchmarkResult", "BenchmarkRun", "CheckResult",
    "LANGUAGE_RUBRICS", "LanguageRubric", "RubricCheck", "SuiteResult",
    "benchmark_catalog", "benchmark_project_dir", "default_benchmarks_root",
    "generate_report", "get_benchmark", "holdout_source", "language_rubrics",
    "list_benchmarks", "project_dir_name", "recent_runs", "rubric_descriptors",
    "run_benchmark", "run_holdout", "run_model_tests", "run_rubric_task",
    "run_rubric", "sanitize_svg", "svg_preview", "write_report",
    # Eval Harness v3 (WP-9018)
    "NOISY_WORKSPACE_TASKS", "NoisyWorkspaceTask", "build_noisy_workspace_suite",
    "noisy_workspace_descriptors", "stratified_split", "compare_benchmark_runs",
    "build_transfer_matrix", "build_thinking_ablation",
    # WP-9803 Intelligence, Speed & Cost suite
    "DEFAULT_MAX_COST_USD", "INTELLIGENCE_TASKS", "IntelligenceResult",
    "IntelligenceTask", "export_json", "export_markdown",
    "get_intelligence_task", "guard_info", "hosted_guard",
    "list_intelligence_tasks", "normalize_task_ids", "profile_is_hosted",
    "render_intelligence_markdown", "run_intelligence_benchmark",
    "sanitize_intelligence_report", "sanitize_report",
]
